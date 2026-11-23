bl_info = {
    "name": "Real-Time HDRI Editor Pro (Octane)",
    "author": "Your Name",
    "version": (1, 3),
    "blender": (5, 1, 0),
    "location": "Shader Editor (World) > Sidebar (N) > HDRI Octane",
    "description": "Paint light spots on a 2D equirectangular map and see them live in the Octane world",
    "category": "Lighting",
}

import math
import time
import bpy
import bpy.utils.previews
import gpu
from bpy.app.handlers import persistent
from gpu_extras.batch import batch_for_shader
from bpy.props import (
    BoolProperty, CollectionProperty, EnumProperty, FloatProperty,
    FloatVectorProperty, IntProperty, PointerProperty, StringProperty,
)

TAU = math.pi * 2.0
HALF_PI = math.pi * 0.5
MAX_RECT_ANGLE = 89.9  # rectangles are flat (gnomonic) panels, so they stay below 90 degrees

# Convention (identical to Blender's Environment Texture):
#   u = 0.5 - atan2(dir.y, dir.x) / 2pi      (0..1 across the map)
#   v = asin(dir.z) / pi + 0.5               (0..1 bottom to top)

_STATE = {"running": False, "handle": None, "area": None, "hover": None}
_SYNCING = False

CURVE_TO_INTERP = {'LINEAR': 'LINEAR', 'SMOOTH': 'SMOOTHSTEP', 'SMOOTHER': 'SMOOTHERSTEP'}


def falloff_scales(pin):
    """(inner_scale, outer_scale): the light is 100% inside inner, 0% outside outer."""
    f = pin.falloff
    mode = pin.falloff_mode
    if mode == 'OUTSIDE':
        return 1.0, 1.0 + f
    if mode == 'CENTERED':
        return 1.0 - f * 0.5, 1.0 + f * 0.5
    return 1.0 - f, 1.0  # FROM_EDGE


def pin_frame(pin):
    """Local frame of a light on the sphere: (lat0, az0, centre, east', north').
    east'/north' are already rotated by the light's own rotation."""
    lat0 = (pin.v - 0.5) * math.pi
    az0 = (0.5 - pin.u) * TAU
    ca, sa, cl, sl = math.cos(az0), math.sin(az0), math.cos(lat0), math.sin(lat0)
    c = (cl * ca, cl * sa, sl)
    e = (-sa, ca, 0.0)
    n = (-sl * ca, -sl * sa, cl)
    rot = -math.radians(pin.rotation)  # positive rotation = counter-clockwise in the 2D map
    cr, sr = math.cos(rot), math.sin(rot)
    e2 = tuple(cr * e[i] + sr * n[i] for i in range(3))
    n2 = tuple(-sr * e[i] + cr * n[i] for i in range(3))
    return lat0, az0, c, e2, n2


def view_spin(scene):
    """Horizontal shift (fraction of the map) that shows the world's Z rotation in the 2D editor."""
    if not scene.hdrio_show_rotation:
        return 0.0
    return (-scene.hdrio_rotation[2] / TAU) % 1.0


def _unspin(view_u, spin):
    """Map position under the mouse -> the light's own u (the spin is only a view)."""
    return view_u if spin == 0.0 else (view_u - spin) % 1.0


class _ViewPin:
    """A light as the 2D editor shows it with the world spin: same light, u shifted."""
    __slots__ = ("_pin", "u")

    def __init__(self, pin, spin):
        self._pin = pin
        self.u = (pin.u + spin) % 1.0 if spin else pin.u

    def __getattr__(self, name):
        return getattr(self._pin, name)


def rect_half_angles(pin, radius_deg):
    hh = min(MAX_RECT_ANGLE, radius_deg)
    hw = min(MAX_RECT_ANGLE, radius_deg * pin.aspect)
    return math.radians(hw), math.radians(hh)


# =============================================================================
#  OCTANE WORLD + LIVE HDRI MAP
# =============================================================================
# Octane does not run Blender's shader nodes, so the add-on renders the HDRI map itself (the same numpy
# maths as the preview and the bake, see evaluate_hdri) into a float image that the Octane world uses:
#     Spherical projection -> RGB image (the map) -> Texture environment -> World Output (Environment)
# While you edit, a fast low-resolution map is sent; once nothing changes for a moment the final
# resolution is computed in small slices (Blender never freezes) and sent once.
def _new(tree, idname, name, loc, parent=None, **props):
    node = tree.nodes.new(idname)
    node.name = name
    if parent is not None:
        node.parent = parent   # every frame sits at (0, 0), so relative == absolute location
    node.location = loc
    for key, val in props.items():
        setattr(node, key, val)
    return node


def _frame(tree, name, label, color, parent=None, label_size=20):
    fr = tree.nodes.new('NodeFrame')
    fr.name = name
    fr.label = label
    fr.use_custom_color = True
    fr.color = color
    fr.label_size = label_size
    fr.shrink = True
    if parent is not None:
        fr.parent = parent
    fr.location = (0.0, 0.0)
    return fr


FRAME_COLORS = {"out": (0.30, 0.18, 0.38), "ramps": (0.15, 0.32, 0.20)}
OCT_PREFIX = "HDRIO_Oct"
MAP_IMAGE = "HDRI Editor Map (Octane)"


def octane_available():
    """True when the Octane add-on is enabled (its node classes are registered)."""
    try:
        return bpy.types.Node.bl_rna_get_subclass_py("OctaneTextureEnvironment") is not None
    except Exception:
        return False


# ---- color ramps (gradients) ---------------------------------------------------
# Ramps live in the world tree (Blender's gradient widget edits them directly; Octane ignores these
# unconnected nodes). Each one carries a key: "bg" or the light's uid.
_PENDING_RAMPS = {}   # key -> snapshot, applied on the next sync (used by scenes / JSON import)


def ramp_snapshot(node):
    cr = node.color_ramp
    return {"interp": cr.interpolation, "mode": cr.color_mode,
            "stops": [[float(e.position), [float(c) for c in e.color]] for e in cr.elements]}


def ramp_restore(node, snap):
    cr = node.color_ramp
    stops = sorted(snap.get("stops") or [[0.0, [0, 0, 0, 1]], [1.0, [1, 1, 1, 1]]], key=lambda s: s[0])
    try:
        cr.color_mode = snap.get("mode", 'RGB')
        cr.interpolation = snap.get("interp", 'LINEAR')
    except TypeError:
        pass
    while len(cr.elements) > 1:
        cr.elements.remove(cr.elements[-1])
    cr.elements[0].position = stops[0][0]
    cr.elements[0].color = stops[0][1]
    for pos, col in stops[1:]:
        cr.elements.new(pos).color = col


RAMP_DEFAULTS = {
    "bg": {"stops": [[0.0, [0.02, 0.02, 0.02, 1.0]], [0.5, [0.18, 0.18, 0.2, 1.0]], [1.0, [0.6, 0.65, 0.75, 1.0]]]},
    "light": {"stops": [[0.0, [1.0, 1.0, 1.0, 1.0]], [1.0, [1.0, 1.0, 1.0, 0.0]]]},
}


def find_ramp(scene, key):
    """The ColorRamp node of the background ("bg") or of a light (its uid)."""
    world = scene.world if scene else None
    if world is None or not world.use_nodes or world.node_tree is None:
        return None
    for n in world.node_tree.nodes:
        if n.bl_idname == 'ShaderNodeValToRGB' and n.get("hdrio_key") == key:
            return n
    return None


def _ensure_ramp(scene, key, default):
    node = find_ramp(scene, key)
    if node is None:
        tree = scene.world.node_tree
        fr = tree.nodes.get(OCT_PREFIX + "Ramps") or _frame(tree, OCT_PREFIX + "Ramps",
                                                            "HDRI Editor gradients", FRAME_COLORS["ramps"])
        count = sum(1 for n in tree.nodes if n.get("hdrio_key"))
        node = _new(tree, 'ShaderNodeValToRGB', OCT_PREFIX + "Ramp_" + key, (0.0, -700.0 - 300.0 * count), fr)
        node.label = "Background gradient" if key == "bg" else "Light gradient"
        node["hdrio_key"] = key
        ramp_restore(node, RAMP_DEFAULTS[default])
    return node


def _sync_ramps(scene):
    """Create the ramps the setup needs, apply pending ones, drop ramps of deleted lights."""
    tree = scene.world.node_tree
    if scene.hdrio_bg_mode == 'GRADIENT':
        _ensure_ramp(scene, "bg", "bg")
    for pin in scene.hdrio_pins:
        if pin.fill == 'GRADIENT':
            node = _ensure_ramp(scene, pin.uid, "light")
            node.label = f"Gradient: {pin.name}"
    for key, snap in list(_PENDING_RAMPS.items()):
        ramp_restore(_ensure_ramp(scene, key, "bg" if key == "bg" else "light"), snap)
    _PENDING_RAMPS.clear()
    keep = {"bg"} | {p.uid for p in scene.hdrio_pins}
    for n in [n for n in tree.nodes if n.get("hdrio_key") and n["hdrio_key"] not in keep]:
        tree.nodes.remove(n)


def light_uv_scale(pin):
    """Multipliers turning the light's local coordinates into 0..1 UVs (texture / gradient)."""
    if pin.shape == 'CIRCLE':
        r = max(1e-4, math.radians(pin.radius))
        return -0.5 / max(1e-4, r * pin.aspect), 0.5 / r
    aw, ah = rect_half_angles(pin, pin.radius)
    return -0.5 / max(1e-4, math.tan(aw)), 0.5 / max(1e-4, math.tan(ah))


def scrim_range(pin):
    """(outer, inner) hotspot distances: full light inside inner, base level beyond outer."""
    outer = pin.scrim_size
    return outer, min(outer * (1.0 - pin.scrim_softness), outer - 1e-4)


def _dir_to_uv(d):
    az = math.atan2(d[1], d[0])
    lat = math.asin(max(-1.0, min(1.0, d[2])))
    return (0.5 - az / TAU) % 1.0, lat / math.pi + 0.5


def scrim_point(pin):
    """Map (u, v) of a scrim light's hotspot centre (inverse of the light's UV projection)."""
    _, _, c, e, n = pin_frame(pin)
    mul_u, mul_v = light_uv_scale(pin)
    x, y = 0.5 * pin.scrim_x / mul_u, 0.5 * pin.scrim_y / mul_v
    if pin.shape == 'RECT':
        d = tuple(c[k] + x * e[k] + y * n[k] for k in range(3))   # flat panel (gnomonic)
        ln = math.sqrt(_dot(d, d))
        d = tuple(q / ln for q in d)
    else:
        rho = math.hypot(x, y)   # equidistant: angular distance from the centre
        if rho < 1e-9:
            d = c
        else:
            sr = math.sin(rho) / rho
            d = tuple(math.cos(rho) * c[k] + sr * (x * e[k] + y * n[k]) for k in range(3))
    return _dir_to_uv(d)


def scrim_offset_from_uv(pin, u, v):
    """Scrim offset (x, y) that puts the hotspot at map position (u, v)."""
    az, lat = (0.5 - u) * TAU, (v - 0.5) * math.pi
    cl = math.cos(lat)
    d = (cl * math.cos(az), cl * math.sin(az), math.sin(lat))
    _, _, c, e, n = pin_frame(pin)
    dc, de, dn = _dot(d, c), _dot(d, e), _dot(d, n)
    if pin.shape == 'RECT':
        tz = max(dc, 1e-3)
        x, y = de / tz, dn / tz
    else:
        kk = math.acos(max(-1.0, min(1.0, dc))) / max(math.hypot(de, dn), 1e-9)
        x, y = de * kk, dn * kk
    mul_u, mul_v = light_uv_scale(pin)
    return (max(-1.5, min(1.5, 2.0 * x * mul_u)), max(-1.5, min(1.5, 2.0 * y * mul_v)))


# ---- Octane world graph --------------------------------------------------------
def map_image():
    img = bpy.data.images.get(MAP_IMAGE)
    if img is None:
        img = bpy.data.images.new(MAP_IMAGE, 1024, 512, alpha=False, float_buffer=True)
    return img


def build_octane_world(scene):
    """(Re)create the add-on's Octane nodes in the world. Other nodes are left alone."""
    tree = scene.world.node_tree
    for n in [n for n in tree.nodes if n.name.startswith(OCT_PREFIX) and not n.get("hdrio_key")
              and n.name != OCT_PREFIX + "Ramps"]:
        tree.nodes.remove(n)
    others = [n for n in tree.nodes if not n.name.startswith(OCT_PREFIX) and n.bl_idname != 'NodeFrame']
    x = max((n.location[0] for n in others), default=0.0) + 500.0
    fr = _frame(tree, OCT_PREFIX + "Frame", "HDRI Editor (Octane)", FRAME_COLORS["out"], label_size=24)
    sph = _new(tree, "OctaneSpherical", OCT_PREFIX + "Spherical", (x, -220.0), fr)
    img = _new(tree, "OctaneRGBImage", OCT_PREFIX + "Map", (x + 300.0, 0.0), fr)
    env = _new(tree, "OctaneTextureEnvironment", OCT_PREFIX + "Env", (x + 650.0, 0.0), fr)
    out = _new(tree, "OctaneEditorWorldOutputNode", OCT_PREFIX + "Out", (x + 1000.0, 0.0), fr)
    link = tree.links.new
    link(sph.outputs[0], img.inputs["Projection"])
    link(img.outputs[0], env.inputs["Texture"])
    link(env.outputs[0], out.inputs["Environment"])
    img.image = map_image()
    img.label = "HDRI Editor map"
    if "Legacy gamma" in img.inputs:
        img.inputs["Legacy gamma"].default_value = 1.0   # the map is linear HDR data
    if scene.hdrio_cam_mode == 'COLOR':
        # camera rays see a flat colour (Octane's Visible Environment); lighting still uses the map
        col = _new(tree, "OctaneRGBColor", OCT_PREFIX + "CamColor", (x + 300.0, -450.0), fr)
        venv = _new(tree, "OctaneTextureEnvironment", OCT_PREFIX + "CamEnv", (x + 650.0, -450.0), fr)
        link(col.outputs[0], venv.inputs["Texture"])
        link(venv.outputs[0], out.inputs["Visible Environment"])
    for n in tree.nodes:   # ours is the active Octane world output (only touched when it must change:
        if n.bl_idname == "OctaneEditorWorldOutputNode" and n.active != (n == out):   # Octane's callback
            try:                                                                       # for it is noisy)
                n.active = (n == out)
            except Exception:
                pass
    tree["hdrio_oct_sig"] = scene.hdrio_cam_mode


def update_octane_values(scene, tree):
    """Cheap per-change values: overall strength (Power) and the camera colour."""
    env = tree.nodes.get(OCT_PREFIX + "Env")
    if env is not None and "Power" in env.inputs:
        if abs(env.inputs["Power"].default_value - scene.hdrio_strength) > 1e-7:
            env.inputs["Power"].default_value = scene.hdrio_strength
    col = tree.nodes.get(OCT_PREFIX + "CamColor")
    if col is not None:
        want = tuple(scene.hdrio_cam_color)[:3]
        try:
            if tuple(col.a_value)[:3] != want:
                col.a_value = want
        except Exception:
            pass
    img = tree.nodes.get(OCT_PREFIX + "Map")
    if img is not None and img.image != map_image():
        img.image = map_image()


def sync_world_nodes(scene, force=False):
    global _SYNCING
    request_preview()
    if _SYNCING or scene is None:
        return
    _SYNCING = True
    try:
        if scene.hdrio_use_env:   # files from v7 and older: the old "Base Image" checkbox
            scene.hdrio_use_env = False
            scene.hdrio_bg_mode = 'IMAGE'
        for pin in scene.hdrio_pins:
            if not pin.uid:
                pin.uid = new_uid()
        world = scene.world
        if world is not None:
            if not world.use_nodes:
                world.use_nodes = True
            _sync_ramps(scene)
            if octane_available():
                tree = world.node_tree
                if (force or tree.get("hdrio_oct_sig") != scene.hdrio_cam_mode
                        or tree.nodes.get(OCT_PREFIX + "Env") is None):
                    build_octane_world(scene)
                update_octane_values(scene, tree)
    finally:
        _SYNCING = False
    request_map(force)


# ---- live map --------------------------------------------------------------------
MAP_SETTLE = 0.4      # seconds without changes before the final-resolution map is made
MAP_BUDGET = 0.03     # seconds of final-map work per timer tick (keeps Blender responsive)
MAP_SCENE_FIELDS = ("hdrio_bg_mode", "hdrio_base_color", "hdrio_base_strength", "hdrio_lights_strength",
                    "hdrio_blur", "hdrio_rotation")
_MAP = {"timer": False, "dirty": False, "changed": 0.0, "key": None, "final": False, "job": None,
        "status": "", "size": (0, 0)}


def _map_key(scene):
    """Everything the map depends on (not the overall strength / camera colour: those are node values)."""
    import json
    d = {k: _plain(getattr(scene, k)) for k in MAP_SCENE_FIELDS}
    d["img"] = scene.hdrio_image.name if (scene.hdrio_image and scene.hdrio_bg_mode == 'IMAGE') else ""
    d["pins"] = [dict({k: _plain(getattr(p, k)) for k in PIN_FIELDS}, img=p.image.name if p.image else "")
                 for p in scene.hdrio_pins]
    d["ramps"] = {n["hdrio_key"]: ramp_snapshot(n) for n in (scene.world.node_tree.nodes if scene.world
                                                              and scene.world.node_tree else [])
                  if n.bl_idname == 'ShaderNodeValToRGB' and n.get("hdrio_key")}
    d["res"] = scene.hdrio_map_res
    return json.dumps(d, sort_keys=True)


def blur_map(np, col, degrees):
    """Gaussian-like blur of an equirect map (3 box passes); horizontal width grows 1/cos(latitude)."""
    if degrees <= 1e-4:
        return col
    H, W = col.shape[0], col.shape[1]
    sigma_v = degrees / 180.0 * H * 0.6
    lat = ((np.arange(H) + 0.5) / H - 0.5) * math.pi
    out = col.astype(np.float32, copy=True)

    def box_radius(sigma):
        return max(0, int(round((math.sqrt(12.0 * sigma * sigma / 3.0 + 1.0) - 1.0) * 0.5)))

    rv = box_radius(sigma_v)
    if rv > 0:   # vertical, clamped at the poles
        for _ in range(3):
            pad = np.pad(out, ((rv + 1, rv), (0, 0), (0, 0)), mode='edge')
            cs = np.cumsum(pad, axis=0)
            out = (cs[2 * rv + 1:] - cs[:-(2 * rv + 1)]) / (2 * rv + 1)
    for y in range(H):   # horizontal, wrapping around the seam
        rh = min(W // 2 - 1, box_radius(sigma_v / max(math.cos(lat[y]), 1e-3)))
        if rh <= 0:
            continue
        row = out[y]
        for _ in range(3):
            pad = np.concatenate((row[-(rh + 1):], row, row[:rh]), axis=0)
            cs = np.cumsum(pad, axis=0)
            row = (cs[2 * rh + 1:] - cs[:-(2 * rh + 1)]) / (2 * rh + 1)
        out[y] = row
    return out


def render_map(scene, W, src=None):
    """The world map Octane uses: linear RGB, world rotation and blur included, overall strength not."""
    import numpy as np
    H = W // 2
    if src is None:
        src = eval_sources(np, scene, preview=False)
    col = evaluate_hdri(np, scene, W, H, 0, H, src, rot=world_rotation(scene), apply_strength=False)
    return blur_map(np, col, scene.hdrio_blur)


def write_map(scene, col):
    """Put the map into the image and tell Octane to re-upload it."""
    import numpy as np
    H, W = col.shape[0], col.shape[1]
    img = map_image()
    if tuple(img.size) != (W, H):
        img.scale(W, H)
    out = np.ones((H, W, 4), dtype=np.float32)
    out[..., :3] = col
    img.pixels.foreach_set(out.ravel())
    img.update()
    _MAP["size"] = (W, H)
    world = scene.world
    if world is not None and world.node_tree is not None:
        node = world.node_tree.nodes.get(OCT_PREFIX + "Map")
        if node is not None:
            try:
                node.need_reload = True   # hint; Octane re-reads pixel buffers on every world sync anyway
            except Exception:
                pass
        world.update_tag()
    _redraw_all_node_editors()


def map_final_sync(scene):
    """Final-resolution map right now (renders: F12 / animation frames)."""
    if scene is None or scene.world is None or not octane_available():
        return
    key = _map_key(scene)
    if key == _MAP["key"] and _MAP["final"]:
        return
    write_map(scene, render_map(scene, int(scene.hdrio_map_res)))
    _MAP.update(key=key, final=True, job=None, dirty=False, status="Octane map up to date")


def request_map(force=False):
    if force:
        _MAP["key"] = None
    _MAP["dirty"] = True
    _MAP["changed"] = time.monotonic()
    if not _MAP["timer"]:
        _MAP["timer"] = True
        try:
            bpy.app.timers.register(_map_timer, first_interval=0.02)
        except Exception:
            _MAP["timer"] = False


def _map_timer():
    import numpy as np
    scene = bpy.context.scene
    if scene is None or scene.world is None or not octane_available():
        _MAP["timer"] = False
        return None
    final_w = int(scene.hdrio_map_res)
    try:
        if _MAP["dirty"]:
            _MAP["dirty"] = False
            key = _map_key(scene)
            if key != _MAP["key"]:
                _MAP.update(key=key, job=None)
                live_w = min(int(scene.hdrio_map_live_res), final_w)
                write_map(scene, render_map(scene, live_w))
                _MAP["final"] = live_w >= final_w
                _MAP["status"] = ("Octane map up to date" if _MAP["final"]
                                  else f"Live map {live_w} x {live_w // 2}, refining...")
                request_preview()   # gradients edited in the ramp widget change the preview too
            return 0.05
        if not _MAP["final"]:
            if time.monotonic() - _MAP["changed"] < MAP_SETTLE:
                return 0.05
            job = _MAP["job"]
            if job is None:
                H = final_w // 2
                job = {"W": final_w, "H": H, "row": 0, "src": eval_sources(np, scene, preview=False),
                       "buf": np.empty((H, final_w, 3), dtype=np.float32), "rows": max(1, 2 ** 18 // final_w)}
                _MAP["job"] = job
            t0 = time.monotonic()
            rot = world_rotation(scene)
            while job["row"] < job["H"] and time.monotonic() - t0 < MAP_BUDGET:
                r0 = job["row"]
                r1 = min(job["H"], r0 + job["rows"])
                job["buf"][r0:r1] = evaluate_hdri(np, scene, job["W"], job["H"], r0, r1, job["src"],
                                                  rot=rot, apply_strength=False)
                job["row"] = r1
            _MAP["status"] = f"Refining Octane map... {100 * job['row'] // job['H']}%"
            _redraw_all_node_editors()
            if job["row"] >= job["H"]:
                write_map(scene, blur_map(np, job["buf"], scene.hdrio_blur))
                _MAP.update(final=True, job=None, status="Octane map up to date")
            return 0.0
    except Exception as ex:
        _MAP.update(job=None, final=True, status=f"Map error: {str(ex)[:60]}")
        print("HDRI Editor (Octane): map update failed:", ex)
    _MAP["timer"] = False
    return None


# =============================================================================
#  SIDEBAR PREVIEW (read-only miniature of the 2D map)
# =============================================================================
# The map is 2:1 but Blender draws icons in square slots (with a few pixels of padding around each one).
# Two square icons side by side reserve a 2:1 slot in the panel; they are filled with a key colour and
# a draw handler on the sidebar finds them on screen and paints the whole map over both in one piece,
# so there is no seam in the middle. If that ever fails, the icons fall back to showing the two halves.
PREVIEW_W, PREVIEW_H = 384, 192
_PREVIEW = {"pcoll": None, "items": [], "width": 0, "dirty": False, "timer": False, "error": "",
            "img_cache": {}, "tex": {}, "force": False,
            "full": None, "gpu_tex": None, "tex_dirty": False, "overlay_failed": False,
            "ui_handle": None, "key_arr": None, "icon_scale": {}, "drawn_scale": {}, "last_meas": {},
            "slot_cache": {}, "panel_drawn": {}, "guess": {}}


def _curve_np(t, curve):
    if curve == 'SMOOTH':
        return t * t * (3.0 - 2.0 * t)
    if curve == 'SMOOTHER':
        return t * t * t * (t * (t * 6.0 - 15.0) + 10.0)
    return t


def _soft_np(np, v, outer, inner, curve):
    inner = min(inner, outer - 1e-4)
    return _curve_np(np.clip((v - outer) / (inner - outer), 0.0, 1.0), curve)


def _base_image_array(np, img, H, W=PREVIEW_W):
    """Down-sampled (H, W, 3) copy of the base image, cached (one entry per size)."""
    w, h = img.size[0], img.size[1]
    if w == 0 or h == 0:
        return None
    key = (img.name, w, h, img.filepath, H, W)
    cache = _PREVIEW["img_cache"]
    if key in cache:
        return cache[key]
    buf = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(buf)
    buf = buf.reshape(h, w, 4)
    iy = ((np.arange(H) + 0.5) / H * h).astype(int)
    ix = ((np.arange(W) + 0.5) / W * w).astype(int)
    arr = buf[iy][:, ix, :3].copy()
    if len(cache) > 4:
        cache.clear()
    cache[key] = arr
    return arr


def _texture_array(np, img):
    """RGBA copy of a light texture, decimated to <= 256 px, cached."""
    w, h = img.size[0], img.size[1]
    if w == 0 or h == 0:
        return None
    key = (img.name, w, h, img.filepath)
    cache = _PREVIEW["tex"]
    if key in cache:
        return cache[key]
    buf = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(buf)
    buf = buf.reshape(h, w, 4)
    arr = buf[::max(1, h // 256), ::max(1, w // 256)].copy()
    if len(cache) > 16:
        cache.clear()
    cache[key] = arr
    return arr


def _ramp_lut(np, node, n=256):
    """(n, 4) table of a ColorRamp, so whole arrays can be looked up at once."""
    if node is None:
        return None
    return np.array([tuple(node.color_ramp.evaluate(k / (n - 1))) for k in range(n)], dtype=np.float32)


def _lut(np, lut, t):
    t = np.nan_to_num(t, nan=0.0)
    idx = np.clip((t * (len(lut) - 1) + 0.5).astype(np.int32), 0, len(lut) - 1)
    return lut[idx]


def _sample(np, arr, u, v, wrap_u=False, bilinear=False):
    """Sample an (h, w, c) image at UVs (0..1, v up). Clamped (EXTEND), or wrapped around in u."""
    h, w = arr.shape[0], arr.shape[1]
    u = np.nan_to_num(u, nan=0.0)
    v = np.nan_to_num(v, nan=0.0)

    def ix_of(i):
        return np.mod(i, w) if wrap_u else np.clip(i, 0, w - 1)

    if not bilinear:
        ix = ix_of(np.floor(u * w).astype(np.int64))
        iy = np.clip(np.floor(v * h).astype(np.int64), 0, h - 1)
        return arr[iy, ix]
    x = u * w - 0.5
    y = v * h - 0.5
    x0 = np.floor(x).astype(np.int64)
    y0 = np.floor(y).astype(np.int64)
    fx = (x - x0)[..., None]
    fy = (y - y0)[..., None]
    xa, xb = ix_of(x0), ix_of(x0 + 1)
    ya, yb = np.clip(y0, 0, h - 1), np.clip(y0 + 1, 0, h - 1)
    top = arr[ya, xa] * (1 - fx) + arr[ya, xb] * fx
    bot = arr[yb, xa] * (1 - fx) + arr[yb, xb] * fx
    return top * (1 - fy) + bot * fy


def image_array(np, img):
    """Full-resolution (h, w, 4) float copy of an image (not cached: used by the bake)."""
    w, h = img.size[0], img.size[1]
    if w == 0 or h == 0:
        return None
    buf = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(buf)
    return buf.reshape(h, w, 4)


def eval_sources(np, scene, preview, size=(PREVIEW_W, PREVIEW_H)):
    """Everything the evaluator reads from images / ramps, gathered once per render.
    preview = fast low-res copies (base image pre-sampled at `size`), else full-res bilinear."""
    src = {"base": None, "bg_lut": None, "tex": {}, "lut": {}, "bilinear": not preview}
    if scene.hdrio_bg_mode == 'IMAGE' and scene.hdrio_image:
        try:
            src["base"] = (_base_image_array(np, scene.hdrio_image, size[1], size[0]) if preview
                           else image_array(np, scene.hdrio_image))
        except Exception:
            src["base"] = None
    elif scene.hdrio_bg_mode == 'GRADIENT':
        src["bg_lut"] = _ramp_lut(np, find_ramp(scene, "bg"))
    for i, pin in enumerate(scene.hdrio_pins):
        if pin.image:
            try:
                src["tex"][i] = _texture_array(np, pin.image) if preview else image_array(np, pin.image)
            except Exception:
                pass
        if pin.fill == 'GRADIENT':
            src["lut"][i] = _ramp_lut(np, find_ramp(scene, pin.uid))
    return src


def world_rotation(scene):
    """Rows of the matrix that turns a map direction into the lookup direction (inverse world rotation,
    like the Mapping node in Texture mode), or None when there is no rotation."""
    from mathutils import Euler
    z = scene.hdrio_rotation[2]   # only the spin around the vertical axis is used (no X / Y tilt)
    if abs(z) < 1e-9:
        return None
    m = Euler((0.0, 0.0, z), 'XYZ').to_matrix().transposed()
    return [tuple(m[i]) for i in range(3)]


def evaluate_hdri(np, scene, W, H, row0, row1, src, rot=None, apply_strength=True):
    """The HDRI maths: linear RGB (rows, W, 3) of the equirectangular map for pixel rows row0..row1
    (row 0 = bottom). rot = rows of the inverse world rotation (None = the unrotated editing view)."""
    u = (np.arange(W) + 0.5) / W
    v = (np.arange(row0, row1) + 0.5) / H
    AZ, LAT = np.meshgrid((0.5 - u) * TAU, (v - 0.5) * math.pi)
    cl = np.cos(LAT)
    X, Y, Z = cl * np.cos(AZ), cl * np.sin(AZ), np.sin(LAT)
    if rot is not None:   # each map pixel looks up the rotated direction
        X, Y, Z = (rot[0][0] * X + rot[0][1] * Y + rot[0][2] * Z,
                   rot[1][0] * X + rot[1][1] * Y + rot[1][2] * Z,
                   rot[2][0] * X + rot[2][1] * Y + rot[2][2] * Z)
        U = 0.5 - np.arctan2(Y, X) / TAU
        V = np.arcsin(np.clip(Z, -1.0, 1.0)) / math.pi + 0.5
    else:
        U = V = None
    rows = row1 - row0

    if src["base"] is not None:
        if U is None:
            U, V = np.meshgrid(u, v)
        base = _sample(np, src["base"], U % 1.0, V, wrap_u=True, bilinear=src["bilinear"])[..., :3]
    elif src["bg_lut"] is not None:
        if V is None:
            base = np.broadcast_to(_lut(np, src["bg_lut"], v)[:, None, :3], (rows, W, 3))
        else:
            base = _lut(np, src["bg_lut"], V)[..., :3]
    else:
        base = np.empty((rows, W, 3), dtype=np.float32)
        base[:] = tuple(scene.hdrio_base_color)[:3]
    col = base * scene.hdrio_base_strength

    pins = scene.hdrio_pins
    for i in reversed(range(len(pins))):   # last in list = bottom, first = top
        pin = pins[i]
        if pin.mute:
            continue
        _, _, c, e, n = pin_frame(pin)
        dc = X * c[0] + Y * c[1] + Z * c[2]
        de = X * e[0] + Y * e[1] + Z * e[2]
        dn = X * n[0] + Y * n[1] + Z * n[2]
        inner_s, outer_s = falloff_scales(pin)
        if pin.shape == 'CIRCLE':
            ang = np.arccos(np.clip(dc, -1.0, 1.0))
            ratio = np.hypot(de / pin.aspect, dn) / np.maximum(np.hypot(de, dn), 1e-6)
            ell = ang * ratio
            r = pin.radius
            outer = math.radians(min(180.0, r * outer_s))
            mask = _soft_np(np, ell, outer, math.radians(r * inner_s), pin.falloff_curve)
        else:
            a_w = np.arctan2(np.abs(de), dc)
            a_h = np.arctan2(np.abs(dn), dc)
            hw, hh, lim = pin.radius * pin.aspect, pin.radius, MAX_RECT_ANGLE
            mw = _soft_np(np, a_w, math.radians(min(lim, hw * outer_s)),
                          math.radians(min(lim, hw * inner_s)), pin.falloff_curve)
            mh = _soft_np(np, a_h, math.radians(min(lim, hh * outer_s)),
                          math.radians(min(lim, hh * inner_s)), pin.falloff_curve)
            mask = np.minimum(mw, mh)
        eff = np.array(tuple(pin.color)[:3], dtype=np.float32)
        tarr, lut = src["tex"].get(i), src["lut"].get(i)
        scrim = pin.fill == 'SCRIM'
        if tarr is not None or lut is not None or scrim:
            mul_u, mul_v = light_uv_scale(pin)
            if pin.shape == 'CIRCLE':
                kk = ang / np.maximum(np.hypot(de, dn), 1e-6)
                tu, tv = 0.5 + de * kk * mul_u, 0.5 + dn * kk * mul_v
            else:
                tz = np.maximum(dc, 1e-3)
                tu, tv = 0.5 + (de / tz) * mul_u, 0.5 + (dn / tz) * mul_v
            if tarr is not None:
                samp = _sample(np, tarr, tu, tv, bilinear=src["bilinear"])
                mask = mask * samp[..., 3]
                eff = samp[..., :3] * eff
            if lut is not None:
                if pin.gradient_type == 'RADIAL':
                    t = 2.0 * np.hypot(tu - 0.5, tv - 0.5)
                elif pin.gradient_type == 'VERTICAL':
                    t = tv
                else:
                    t = tu
                g = _lut(np, lut, t)
                mask = mask * g[..., 3]
                eff = g[..., :3] * eff
            if scrim:
                d = np.hypot((tu - 0.5 - 0.5 * pin.scrim_x) * 2.0 * pin.aspect, (tv - 0.5 - 0.5 * pin.scrim_y) * 2.0)
                outer, inner = scrim_range(pin)
                hot = _soft_np(np, d, outer, inner, pin.falloff_curve)
                mask = mask * (pin.scrim_base + (1.0 - pin.scrim_base) * hot)
        k = pin.intensity * scene.hdrio_lights_strength
        b = eff * k
        m = mask[..., None]
        mode = pin.blend_mode
        if mode == 'LIGHT':
            absorb = 1.0 - np.minimum(1.0, np.max(eff, axis=-1))
            if np.ndim(absorb) == 2:
                absorb = absorb[..., None]
            col = col * (1.0 - m * absorb) + b * m
        elif mode == 'MIX':
            col = col + (b - col) * m
        elif mode == 'MULTIPLY':
            col = col * (1.0 - m + m * b)
        elif mode == 'SUBTRACT':
            col = col - b * m
        else:
            col = col + b * m

    return np.maximum(col * (scene.hdrio_strength if apply_strength else 1.0), 0.0)


def render_preview(scene):
    """Minimal preview of the lit map -> (left half, right half, full) RGBA float display arrays."""
    import numpy as np
    W, H = PREVIEW_W, PREVIEW_H
    col = evaluate_hdri(np, scene, W, H, 0, H, eval_sources(np, scene, preview=True),
                        rot=world_rotation(scene) if scene.hdrio_show_rotation else None)
    disp = (1.0 - np.exp(-col)) ** (1.0 / 2.2)   # simple tone map + gamma for display
    full = np.ones((H, W, 4), dtype=np.float32)
    full[..., :3] = np.clip(disp, 0.0, 1.0)
    half = W // 2
    return np.ascontiguousarray(full[:, :half]), np.ascontiguousarray(full[:, half:]), full


def _apply_preview(left, right, full):
    import numpy as np
    size = (PREVIEW_W // 2, PREVIEW_H)
    _PREVIEW["full"] = full
    _PREVIEW["tex_dirty"] = True
    if not _PREVIEW["overlay_failed"]:
        # placeholders only: the sidebar draw handler paints the real map over them
        if _PREVIEW["key_arr"] is None:
            key = np.empty((PREVIEW_H, PREVIEW_W // 2, 4), dtype=np.float32)
            key[:] = PREVIEW_KEY
            _PREVIEW["key_arr"] = key
        left = right = _PREVIEW["key_arr"]
    for item, arr in zip(_PREVIEW["items"], (left, right)):
        flat = arr.ravel()
        item.icon_size = size
        try:
            item.icon_pixels_float.foreach_set(flat)
        except Exception:
            item.icon_pixels_float = flat.tolist()
        item.image_size = size
        try:
            item.image_pixels_float.foreach_set(flat)
        except Exception:
            item.image_pixels_float = flat.tolist()


PREVIEW_KEY = (1.0, 0.0, 1.0, 1.0)   # pure magenta marks the reserved slot in the sidebar


def _key_runs(px, min_len):
    """(start, end) index pairs of runs of key-coloured pixels in a 1D (N, 4) uint8 array."""
    import numpy as np
    hit = (px[:, 0] > 200) & (px[:, 1] < 60) & (px[:, 2] > 200)
    edges = np.diff(np.concatenate(([0], hit.astype(np.int8), [0])))
    starts, ends = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)
    return [(int(s), int(e)) for s, e in zip(starts, ends) if e - s >= min_len]


def _read_pixels(fb, x, y, w, h):
    import numpy as np
    buf = fb.read_color(x, y, w, h, 4, 0, 'UBYTE')
    return np.asarray(buf.to_list(), dtype=np.uint8).reshape(-1, 4)


def _locate_preview_slot(region):
    """Find the two key-coloured icon squares in the sidebar -> (x0, y0, x1, y1) region pixels, or None."""
    fb = gpu.state.active_framebuffer_get()
    W, H = region.width, region.height
    for fx in (0.25, 0.2, 0.3, 0.15):
        col = _read_pixels(fb, int(W * fx), 0, 1, H)
        runs = _key_runs(col, 20)
        if runs:
            break
    else:
        return None
    ys, ye = max(runs, key=lambda r: r[1] - r[0])
    row = _read_pixels(fb, 0, (ys + ye) // 2, W, 1)
    runs = _key_runs(row, 20)
    if len(runs) != 2:
        return None
    return runs[0], runs[1], (ys, ye)


def _scale_limits(guess):
    """Safe range for the icon scale around the estimate from the sidebar width and UI scale."""
    return guess * 0.4, guess * 2.5


def _fit_icon_scale(region, button_w, button_h):
    """The row stretches the two icon buttons to the panel width, but their height comes from the icon
    scale. Learn the scale that makes each button square, so the 2:1 map fills the whole row.
    Returns True once the size has settled."""
    key = region.as_pointer()
    scale = _PREVIEW["drawn_scale"].get(key)
    if not scale or button_h <= 0:
        return True
    # panels animate when they change size (content is clipped meanwhile): only trust a measurement
    # that repeats on two redraws in a row
    meas = (round(scale, 4), round(button_w), round(button_h))
    if _PREVIEW["last_meas"].get(key) != meas:
        _PREVIEW["last_meas"][key] = meas
        bpy.app.timers.register(lambda: (_redraw_all_node_editors(), None)[1], first_interval=0.05)
        return False
    # target: buttons just under square (button_w - 10 .. button_w - 3 px). Height grows less than
    # linearly with the scale, so step by the measured ratio from below; if it overshoots (the icon is
    # then limited by the width and the height can't be measured) step back down gently
    if button_h >= button_w - 2.0:
        ideal = scale * 0.94
    elif button_h < button_w - 10.0:
        ideal = scale * (button_w - 6.0) / button_h
    else:
        return True   # in the target band: done
    lo, hi = _scale_limits(_PREVIEW["guess"].get(key, scale))
    ideal = max(lo, min(hi, ideal))   # whatever was measured, the preview can never grow out of hand
    if abs(ideal - scale) <= 1e-3:
        return True
    _PREVIEW["icon_scale"][key] = ideal
    bpy.app.timers.register(lambda: (_redraw_all_node_editors(), None)[1], first_interval=0.01)
    return False


def _gpu_texture(arr):
    flat = arr.ravel()
    try:
        buf = gpu.types.Buffer('FLOAT', flat.size, flat)
    except Exception:
        buf = gpu.types.Buffer('FLOAT', flat.size, flat.tolist())
    h, w = arr.shape[0], arr.shape[1]
    try:
        return gpu.types.GPUTexture((w, h), format='RGBA16F', data=buf)
    except Exception:
        return gpu.types.GPUTexture((w, h), format='RGBA32F', data=buf)


def _preview_gpu_texture():
    full = _PREVIEW["full"]
    if full is None:
        return None
    if _PREVIEW["tex_dirty"] or _PREVIEW["gpu_tex"] is None:
        _PREVIEW["gpu_tex"], _PREVIEW["tex_dirty"] = _gpu_texture(full), False
    return _PREVIEW["gpu_tex"]


SLOT_RECHECK = 0.5   # seconds between GPU read-backs once the preview slot is known


def _find_preview_slot(region, key):
    """Locate the key-coloured squares (GPU read-back) -> slot dict in view space, or None."""
    found = _locate_preview_slot(region)
    if found is None:
        return None
    (l0, l1), (r0, r1), (ys, ye) = found
    # the square size comes from its width: scrolling can cut the squares at the top or bottom of the
    # sidebar, never at the sides
    side = float(l1 - l0)
    top_cut, bottom_cut = ye >= region.height - 1, ys <= 0
    if top_cut and not bottom_cut:
        yc = ys + side * 0.5
    elif bottom_cut and not top_cut:
        yc = ye - side * 0.5
    else:
        yc = (ys + ye) * 0.5
    settled = _fit_icon_scale(region, (r0 + r1 - l0 - l1) * 0.5, side + 8.0)
    return {"l0": l0, "r1": r1, "side": side, "vy": region.view2d.region_to_view(0, yc)[1],
            "settled": settled}


def _draw_sidebar_preview():
    if _PREVIEW["overlay_failed"] or len(_PREVIEW["items"]) != 2:
        return
    ctx = bpy.context
    space, region = ctx.space_data, ctx.region
    if (region is None or getattr(space, "tree_type", "") != 'ShaderNodeTree'
            or ctx.scene is None or not ctx.scene.hdrio_show_preview):
        return
    key = region.as_pointer()
    if not _PREVIEW["panel_drawn"].pop(key, False):
        return   # the preview row was not drawn in this redraw (panel collapsed, other tab...)
    try:
        sig = (region.width, round(_PREVIEW["drawn_scale"].get(key, 0.0), 4))
        now = time.monotonic()
        slot = _PREVIEW["slot_cache"].get(key)
        if slot is None or slot["sig"] != sig or not slot["settled"] or now - slot["t"] > SLOT_RECHECK:
            slot = _find_preview_slot(region, key)
            if slot is None:
                _PREVIEW["slot_cache"].pop(key, None)
                return
            slot.update(sig=sig, t=now, verify=False)
            _PREVIEW["slot_cache"][key] = slot
        elif not slot["verify"]:
            # drawn from the cache: re-measure once things go quiet, in case the panels moved
            # meanwhile (they slide when a tab opens or panels expand)
            slot["verify"] = True
            bpy.app.timers.register(lambda: (_redraw_all_node_editors(), None)[1],
                                    first_interval=SLOT_RECHECK + 0.05)
        tex = _preview_gpu_texture()
        if tex is None:
            return
        # cover both key squares edge to edge; never taller than the buttons (no overlap with the next panel)
        l0, r1 = slot["l0"], slot["r1"]
        h = min((r1 - l0) * 0.5, slot["side"] + 8.0)
        w = h * 2.0
        x0 = (l0 + r1) * 0.5 - h
        y0 = region.view2d.view_to_region(0, slot["vy"], clip=False)[1] - h * 0.5
        shader = gpu.shader.from_builtin('IMAGE')
        batch = batch_for_shader(
            shader, 'TRI_FAN',
            {"pos": ((x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)),
             "texCoord": ((0, 0), (1, 0), (1, 1), (0, 1))})
        shader.bind()
        shader.uniform_sampler("image", tex)
        batch.draw(shader)
    except Exception as ex:
        # GPU read-back not available here: show the two halves in the icons instead (small gap)
        print("HDRI Editor: seamless preview disabled:", ex)
        _PREVIEW["overlay_failed"] = True
        request_preview(force=True)


def _redraw_all_node_editors():
    try:
        for win in bpy.context.window_manager.windows:
            for area in win.screen.areas:
                if area.type == 'NODE_EDITOR':
                    area.tag_redraw()
    except Exception:
        pass


def _preview_timer():
    _PREVIEW["timer"] = False
    if not _PREVIEW["dirty"]:
        return None
    _PREVIEW["dirty"] = False
    forced, _PREVIEW["force"] = _PREVIEW["force"], False
    scene = bpy.context.scene
    if scene is None:
        return None
    if (len(_PREVIEW["items"]) == 2 and scene.hdrio_show_preview
            and (scene.hdrio_preview_live or forced)):
        try:
            _apply_preview(*render_preview(scene))
            _PREVIEW["error"] = ""
        except Exception as ex:
            _PREVIEW["error"] = str(ex)[:80]
    _redraw_all_node_editors()
    return None


def request_preview(force=False):
    """Coalesced: the miniature is recomputed at most every ~50 ms. force = even when Live is off."""
    if force:
        _PREVIEW["force"] = True
    _PREVIEW["dirty"] = True
    if not _PREVIEW["timer"]:
        _PREVIEW["timer"] = True
        try:
            bpy.app.timers.register(_preview_timer, first_interval=0.05)
        except Exception:
            _PREVIEW["timer"] = False


# ---- animation helpers ------------------------------------------------------
def _fcurve_collections(action):
    """FCurve collections of an action (works with legacy and layered/slotted actions)."""
    try:
        return [action.fcurves]
    except Exception:
        pass
    cols = []
    try:
        for layer in action.layers:
            for strip in layer.strips:
                for bag in strip.channelbags:
                    cols.append(bag.fcurves)
    except Exception:
        pass
    return cols


def _pin_index(data_path):
    prefix = "hdrio_pins["
    if not data_path.startswith(prefix):
        return None
    try:
        return int(data_path[len(prefix):data_path.index("]")])
    except ValueError:
        return None


def clear_pin_keys(scene, idx):
    """Delete every keyframe / F-curve of one light."""
    removed = 0
    try:
        ad = scene.animation_data
        if not ad or not ad.action:
            return 0
        for col in _fcurve_collections(ad.action):
            for fc in [f for f in col if _pin_index(f.data_path) == idx]:
                col.remove(fc)
                removed += 1
    except Exception:
        pass
    return removed


def _remove_pin_anim(scene, idx):
    """Drop the keyframes of a removed light and shift the paths of the lights after it."""
    clear_pin_keys(scene, idx)
    try:
        ad = scene.animation_data
        if not ad or not ad.action:
            return
        for col in _fcurve_collections(ad.action):
            for fc in list(col):
                n = _pin_index(fc.data_path)
                if n is not None and n > idx:
                    dp = fc.data_path
                    fc.data_path = f"hdrio_pins[{n - 1}]" + dp[dp.index("]") + 1:]
    except Exception:
        pass


def _remap_pin_anim(scene, src, dst):
    """Keep keyframes attached to their light when it moves from list index src to dst."""
    def new_index(n):
        if n == src:
            return dst
        if src < dst and src < n <= dst:
            return n - 1
        if dst < src and dst <= n < src:
            return n + 1
        return n
    try:
        ad = scene.animation_data
        if not ad or not ad.action:
            return
        for col in _fcurve_collections(ad.action):
            for fc in list(col):
                n = _pin_index(fc.data_path)
                if n is not None and new_index(n) != n:
                    dp = fc.data_path
                    fc.data_path = f"hdrio_pins[{new_index(n)}]" + dp[dp.index("]") + 1:]
    except Exception:
        pass


def move_pin_to(scene, src, dst):
    """Reorder lights (index 0 = front). Returns True if something moved."""
    n = len(scene.hdrio_pins)
    if not (0 <= src < n and 0 <= dst < n):
        return False
    if src != dst:
        _remap_pin_anim(scene, src, dst)
        scene.hdrio_pins.move(src, dst)
    scene.hdrio_active_pin_index = dst
    sync_world_nodes(scene)
    return src != dst


def remove_pin(scene, idx):
    if 0 <= idx < len(scene.hdrio_pins):
        _remove_pin_anim(scene, idx)
        scene.hdrio_pins.remove(idx)
        scene.hdrio_active_pin_index = max(0, idx - 1)
        sync_world_nodes(scene)


ANIM_PROPS = ("u", "v", "radius", "aspect", "rotation", "falloff", "intensity", "color",
              "scrim_x", "scrim_y", "scrim_size", "scrim_softness", "scrim_base")


KEY_BASE = "hdrio_key_base"   # per light: {prop: [frame, value, ...]} = values when last keyed / recorded


def _prop_values(pin, prop):
    v = getattr(pin, prop)
    return [float(x) for x in v] if prop == "color" else [float(v)]


def _same(a, b):
    return abs(a - b) <= 1e-5 * max(1.0, abs(a), abs(b))


def key_light(scene, pin, props=ANIM_PROPS, only_changed=True, key_new=False):
    """Insert keyframes for a light at the current frame -> number of keyframes inserted.
    only_changed: skip properties whose value has not changed:
      - animated property: compared with what its curve gives at this frame;
      - not animated yet: compared with its value when the light was last keyed. If it changed, that old
        value is keyed at that earlier frame too, so the frames before keep it.
    key_new: an unanimated property without a recorded value is keyed anyway (auto-key while editing)."""
    frame = scene.frame_current
    path = pin.path_from_id()
    raw = pin.get(KEY_BASE)
    base = raw.to_dict() if raw is not None else {}
    inserted = 0
    for prop in props:
        vals = _prop_values(pin, prop)
        vec = prop == "color"
        for idx, val in enumerate(vals):
            fc = _find_fcurve(scene, f"{path}.{prop}", idx if vec else 0)
            old = base.get(prop)
            if only_changed:
                if fc is not None:
                    if _same(fc.evaluate(frame), val):
                        continue
                elif old is not None and len(old) > idx + 1:
                    if _same(old[idx + 1], val):
                        continue
                elif not key_new:
                    continue
            pin.keyframe_insert(data_path=prop, index=idx if vec else -1, frame=frame)
            inserted += 1
            if fc is None and old is not None and len(old) > idx + 1 and not _same(old[0], frame):
                # first key of this property: keep its earlier value at the frame it was recorded
                fc = _find_fcurve(scene, f"{path}.{prop}", idx if vec else 0)
                if fc is not None:
                    fc.keyframe_points.insert(old[0], old[idx + 1])
                    inserted += 1
    for prop in props:   # these values are the new reference
        base[prop] = [float(frame)] + _prop_values(pin, prop)
    pin[KEY_BASE] = base
    return inserted


def _autokey(scene, pin, props):
    """Keyframe edits made in the 2D editor when Blender's auto-key (record) button is on."""
    try:
        if scene.tool_settings.use_keyframe_insert_auto:
            key_light(scene, pin, props, only_changed=scene.hdrio_key_only_changed, key_new=True)
    except Exception:
        pass


def _redraw_editors():
    if not _STATE["running"]:
        return
    try:
        for win in bpy.context.window_manager.windows:
            for area in win.screen.areas:
                if area.type == 'NODE_EDITOR':
                    area.tag_redraw()
    except Exception:
        pass


def scene_for_frame(scene, frame):
    """Index of the HDRI scene whose marker is the last one at or before `frame` (before the first
    marker: the first marker's scene), or None when no HDRI scene is linked to an existing marker."""
    best = first = None
    for i, item in enumerate(scene.hdrio_presets):
        mk = scene.timeline_markers.get(item.marker) if item.marker else None
        if mk is None:
            continue
        if mk.frame <= frame and (best is None or mk.frame > best[0]):
            best = (mk.frame, i)
        if first is None or mk.frame < first[0]:
            first = (mk.frame, i)
    pick = best or first
    return pick[1] if pick else None


def _on_show_rotation(self, context):
    request_preview(force=True)
    _redraw_editors()


def _follow_markers(scene, rendering=False):
    """Switch to the HDRI scene of the current timeline marker (hard cut). While you work, a scene that
    is not linked to a marker yet stays put (so you can move the playhead to place its marker);
    renders always follow the markers."""
    if scene is None or not scene.hdrio_use_markers:
        return
    cur = scene.hdrio_scene_current
    if not rendering and 0 <= cur < len(scene.hdrio_presets):
        own = scene.hdrio_presets[cur].marker
        if not own or scene.timeline_markers.get(own) is None:
            return
    idx = scene_for_frame(scene, scene.frame_current)
    if idx is not None and idx != scene.hdrio_scene_current:
        switch_to_scene(scene, idx)


# Animation does not call property update callbacks, so push values into the nodes on every frame change
@persistent
def _on_frame_change(scene, depsgraph=None):
    _follow_markers(scene)
    sync_world_nodes(scene)
    _redraw_editors()


@persistent
def _on_render_pre(scene, depsgraph=None):
    _follow_markers(scene, rendering=True)
    sync_world_nodes(scene)
    try:
        map_final_sync(scene)   # never render with a live / outdated map
    except Exception as ex:
        print("HDRI Editor (Octane): map for render failed:", ex)


@persistent
def _on_load_post(*args):
    if _STATE["handle"] is not None:
        try:
            bpy.types.SpaceNodeEditor.draw_handler_remove(_STATE["handle"], 'WINDOW')
        except Exception:
            pass
    _STATE.update(running=False, handle=None, area=None, hover=None)
    _MAP.update(key=None, final=False, job=None)   # the map image is not saved: rebuild it
    for sc in bpy.data.scenes:
        if sc.world and len(sc.hdrio_pins):
            sync_world_nodes(sc)
    request_preview(force=True)


@persistent
def _on_save_pre(*args):
    for sc in bpy.data.scenes:   # the live setup is part of its HDRI scene in the saved file
        try:
            store_current_scene(sc)
        except Exception:
            pass


@persistent
def _on_depsgraph_update(scene, depsgraph=None):
    # gradients are edited directly on the world ColorRamp nodes: the map timer compares the setup
    # with the last map it made, so its own map uploads (which also tag the world) cost nothing
    if depsgraph is None:
        return
    for upd in depsgraph.updates:
        if isinstance(upd.id, (bpy.types.World, bpy.types.ShaderNodeTree)):
            request_map()
            return


def on_update(self, context):
    sync_world_nodes(bpy.context.scene)


# =============================================================================
#  PROPERTIES
# =============================================================================
def _get_az(self):
    return (0.5 - self.u) * 360.0


def _set_az(self, value):
    self.u = max(0.0, min(1.0, 0.5 - value / 360.0))


def _get_el(self):
    return (self.v - 0.5) * 180.0


def _set_el(self, value):
    self.v = max(0.0, min(1.0, value / 180.0 + 0.5))


class HDRIOPinItem(bpy.types.PropertyGroup):
    name: StringProperty(name="Name", default="Light", update=on_update)
    shape: EnumProperty(
        name="Shape",
        items=[('CIRCLE', "Circular", "Round / elliptical spot (true angular size on the sphere)"),
               ('RECT', "Rectangular", "Flat rectangular panel seen from the centre (true projection)")],
        default='CIRCLE', update=on_update)
    blend_mode: EnumProperty(
        name="Blend Mode",
        items=[('LIGHT', "Light", "Adds light. Black or dark colors absorb light instead (a black light "
                                  "darkens what is under it, like a flag)"),
               ('ADD', "Add", "Only adds light on top (a black light adds nothing)"),
               ('MIX', "Mix", "Blends towards the light's color. A black light darkens"),
               ('MULTIPLY', "Multiply", "Multiplies what is below. Dark colors darken, brightness above 1 brightens"),
               ('SUBTRACT', "Subtract", "Removes light")],
        default='LIGHT', update=on_update)
    mute: BoolProperty(name="Mute", description="Disable this light without deleting it", default=False,
                       update=on_update)
    image: PointerProperty(
        name="Texture", type=bpy.types.Image, update=on_update,
        description="Image projected onto the light (alpha shapes the light, color tints it)")
    u: FloatProperty(name="U", default=0.5, min=0.0, max=1.0, update=on_update)
    v: FloatProperty(name="V", default=0.6, min=0.0, max=1.0, update=on_update)
    azimuth: FloatProperty(name="Azimuth", default=0.0, min=-180.0, max=180.0, precision=3,
                           get=_get_az, set=_set_az)
    elevation: FloatProperty(name="Elevation", default=0.0, min=-90.0, max=90.0, precision=3,
                             get=_get_el, set=_set_el)
    radius: FloatProperty(
        name="Radius", description="Angular radius in degrees (vertical half-size)",
        default=15.0, min=0.5, max=180.0, precision=2, update=on_update)
    aspect: FloatProperty(
        name="Aspect Ratio", description="Width / height. 1 = circle (or square), >1 = wider, <1 = taller",
        default=1.0, min=0.1, max=10.0, precision=3, update=on_update)
    rotation: FloatProperty(
        name="Rotation", description="Spin of the light around its own centre (counter-clockwise in the 2D map)",
        default=0.0, min=-180.0, max=180.0, precision=2, update=on_update)
    falloff: FloatProperty(
        name="Falloff", description="Width of the soft edge (0 = hard edge, 1 = maximum)",
        default=0.35, min=0.0, max=1.0, precision=3, step=1, update=on_update)
    falloff_mode: EnumProperty(
        name="Falloff Mode",
        items=[('FROM_EDGE', "From Edge", "Soft edge grows inward from the edge; size stays the same"),
               ('OUTSIDE', "Outside Edge", "Solid core keeps its size; soft edge grows outward"),
               ('CENTERED', "Centered", "Soft edge is centred on the edge")],
        default='FROM_EDGE', update=on_update)
    falloff_curve: EnumProperty(
        name="Falloff Curve",
        items=[('LINEAR', "Linear", "Straight ramp"),
               ('SMOOTH', "Smooth", "Smoothstep ramp"),
               ('SMOOTHER', "Smoother", "Smootherstep ramp")],
        default='LINEAR', update=on_update)
    intensity: FloatProperty(name="Brightness", default=3.0, min=0.0, max=10000.0,
                             soft_max=100.0, precision=3, update=on_update)
    color: FloatVectorProperty(name="Color", subtype='COLOR', default=(1.0, 1.0, 1.0),
                               min=0.0, max=1.0, update=on_update)
    fill: EnumProperty(
        name="Fill",
        items=[('SOLID', "Solid", "Uniform color over the whole light"),
               ('GRADIENT', "Gradient", "Color ramp across the light (its alpha fades the light)"),
               ('SCRIM', "Scrim", "Soft hotspot offset inside the light's area (like a lamp behind a "
                                  "diffuser panel). Nothing outside the area")],
        default='SOLID', update=on_update)
    scrim_x: FloatProperty(
        name="Offset X", description="Hotspot position across the light: 0 = centre, -1 / 1 = left / right edge",
        default=0.0, min=-1.5, max=1.5, precision=3, step=1, update=on_update)
    scrim_y: FloatProperty(
        name="Offset Y", description="Hotspot position along the light: 0 = centre, -1 / 1 = bottom / top edge",
        default=0.0, min=-1.5, max=1.5, precision=3, step=1, update=on_update)
    scrim_size: FloatProperty(
        name="Hotspot Size", description="Radius of the hotspot (1 = half the height of the light)",
        default=0.8, min=0.05, max=4.0, precision=3, step=1, update=on_update)
    scrim_softness: FloatProperty(
        name="Softness", description="0 = hard disc, 1 = fades out all the way from the hotspot centre",
        default=0.8, min=0.0, max=1.0, precision=3, step=1, update=on_update)
    scrim_base: FloatProperty(
        name="Base Level", description="Light left on the rest of the panel, away from the hotspot",
        default=0.05, min=0.0, max=1.0, precision=3, step=1, update=on_update)
    gradient_type: EnumProperty(
        name="Gradient",
        items=[('HORIZONTAL', "Horizontal", "Ramp runs across the light (left to right, follows its rotation)"),
               ('VERTICAL', "Vertical", "Ramp runs along the light (bottom to top, follows its rotation)"),
               ('RADIAL', "Radial", "Ramp runs from the centre (0) to the edge (1)")],
        default='VERTICAL', update=on_update)
    uid: StringProperty(options={'HIDDEN'})   # stable id (keeps the light's gradient through reorders)


def new_uid():
    import uuid
    return uuid.uuid4().hex[:12]


# =============================================================================
#  HDRI SCENES (complete light setups stored inside the .blend, KeyShot style)
# =============================================================================
# The live setup (scene.hdrio_pins + background settings) always belongs to the "current" HDRI scene.
# Clicking another scene in the list stores the live setup into the current one and loads the other.
class HDRIOPresetItem(bpy.types.PropertyGroup):
    name: StringProperty(name="Name", default="Scene")
    data: StringProperty(name="Data", description="JSON snapshot of the setup", options={'HIDDEN'})
    marker: StringProperty(
        name="Marker", description="Timeline marker that switches to this HDRI scene during playback and "
                                   "rendering (it stays active until the next linked marker)")


PIN_FIELDS = ("name", "shape", "blend_mode", "mute", "u", "v", "radius", "aspect", "rotation",
              "falloff", "falloff_mode", "falloff_curve", "intensity", "color", "fill", "gradient_type", "uid",
              "scrim_x", "scrim_y", "scrim_size", "scrim_softness", "scrim_base")
SCENE_FIELDS = ("hdrio_bg_mode", "hdrio_base_color", "hdrio_base_strength", "hdrio_lights_strength",
                "hdrio_strength", "hdrio_blur", "hdrio_rotation", "hdrio_cam_mode", "hdrio_cam_color")
SCENE_DEFAULTS = {"hdrio_bg_mode": 'COLOR', "hdrio_base_color": [0.01, 0.01, 0.01, 1.0], "hdrio_base_strength": 1.0,
                  "hdrio_lights_strength": 1.0, "hdrio_strength": 1.0, "hdrio_blur": 0.0,
                  "hdrio_rotation": [0.0, 0.0, 0.0], "hdrio_cam_mode": 'VISIBLE', "hdrio_cam_color": [0.0, 0.0, 0.0, 1.0]}
SETUP_FORMAT = "hdri_editor_pro_setup"

_SCENE_GUARD = False   # True while the add-on itself changes the list selection (no switching)


def _plain(value):
    if isinstance(value, (str, bool, int, float)):
        return value
    return [float(x) for x in value]


def _image_ref(img):
    if img is None:
        return None
    img.use_fake_user = True   # keep images that only a stored scene uses when the file is saved
    return {"name": img.name, "path": img.filepath}


def _image_from_ref(ref):
    if not ref:
        return None
    img = bpy.data.images.get(ref.get("name", ""))
    if img is None and ref.get("path"):
        try:
            img = bpy.data.images.load(bpy.path.abspath(ref["path"]), check_existing=True)
        except RuntimeError:
            img = None
    return img


def _capture_anim(scene):
    """{light index: [{prop, index, keys}]} of every keyframed light property."""
    out = {}
    try:
        ad = scene.animation_data
        if not ad or not ad.action:
            return out
        for col in _fcurve_collections(ad.action):
            for fc in col:
                i = _pin_index(fc.data_path)
                if i is None or "]." not in fc.data_path:
                    continue
                prop = fc.data_path[fc.data_path.index("].") + 2:]
                keys = [[kp.co[0], kp.co[1], kp.interpolation, kp.easing, kp.handle_left_type,
                         kp.handle_right_type, kp.handle_left[0], kp.handle_left[1],
                         kp.handle_right[0], kp.handle_right[1]] for kp in fc.keyframe_points]
                out.setdefault(i, []).append({"prop": prop, "index": fc.array_index, "keys": keys})
    except Exception:
        pass
    return out


def _find_fcurve(scene, data_path, index):
    ad = scene.animation_data
    if not ad or not ad.action:
        return None
    for col in _fcurve_collections(ad.action):
        for fc in col:
            if fc.data_path == data_path and fc.array_index == index:
                return fc
    return None


PREFIX = "hdrio_"   # scene property prefix (stored without it in setups, so both add-on versions read them)
SCENE_ANIM_FIELDS = ("base_color", "base_strength", "lights_strength", "strength", "blur", "rotation", "cam_color")


def _scene_anim_props():
    return {PREFIX + k for k in SCENE_ANIM_FIELDS}


def _capture_scene_anim(scene):
    """Keyframes of the background / world settings of this setup: [{prop, index, keys}]."""
    out = []
    try:
        ad = scene.animation_data
        if not ad or not ad.action:
            return out
        wanted = _scene_anim_props()
        for col in _fcurve_collections(ad.action):
            for fc in col:
                if fc.data_path in wanted:
                    keys = [[kp.co[0], kp.co[1], kp.interpolation, kp.easing, kp.handle_left_type,
                             kp.handle_right_type, kp.handle_left[0], kp.handle_left[1],
                             kp.handle_right[0], kp.handle_right[1]] for kp in fc.keyframe_points]
                    out.append({"prop": fc.data_path[len(PREFIX):], "index": fc.array_index, "keys": keys})
    except Exception:
        pass
    return out


def _restore_keys(scene, owner, prop, idx, vec, keys, path):
    """Recreate keyframes [frame, value, interpolation, ...] of owner.prop on the scene's action."""
    for k in keys:
        if vec:
            getattr(owner, prop)[idx] = k[1]
        else:
            setattr(owner, prop, k[1])
        owner.keyframe_insert(data_path=prop, index=idx if vec else -1, frame=k[0])
    fc = _find_fcurve(scene, path, idx if vec else 0)
    if fc is None:
        return
    by_frame = {round(kp.co[0], 4): kp for kp in fc.keyframe_points}
    for k in keys:
        kp = by_frame.get(round(k[0], 4))
        if kp is None or len(k) < 10:
            continue
        try:
            kp.interpolation, kp.easing = k[2], k[3]
            kp.handle_left_type, kp.handle_right_type = k[4], k[5]
            kp.handle_left = (k[6], k[7])
            kp.handle_right = (k[8], k[9])
        except (TypeError, ValueError):
            pass


def _restore_scene_anim(scene, entries):
    for ent in entries:
        name, idx = ent.get("prop"), int(ent.get("index", 0))
        if name not in SCENE_ANIM_FIELDS:
            continue
        prop = PREFIX + name
        vec = name in ("base_color", "rotation", "cam_color")
        _restore_keys(scene, scene, prop, idx, vec, ent.get("keys", []), prop)


def _eval_anim(scene):
    """Put this frame's animated values into the lights / settings (what a frame change does), without
    calling frame_set (not allowed while Blender is already changing frames)."""
    ad = scene.animation_data
    if not ad or not ad.action:
        return
    frame = scene.frame_current
    wanted = _scene_anim_props()
    for col in _fcurve_collections(ad.action):
        for fc in col:
            path = fc.data_path
            try:
                if path in wanted:
                    owner, prop = scene, path
                else:
                    i = _pin_index(path)
                    if i is None or i >= len(scene.hdrio_pins) or "]." not in path:
                        continue
                    owner, prop = scene.hdrio_pins[i], path[path.index("].") + 2:]
                    if prop not in ANIM_PROPS:
                        continue
                value = fc.evaluate(frame)
                cur = getattr(owner, prop)
                if hasattr(cur, "__len__"):
                    cur[fc.array_index] = value
                else:
                    setattr(owner, prop, value)
            except Exception:
                pass


def _restore_anim(scene, i, entries):
    pin = scene.hdrio_pins[i]
    for ent in entries:
        prop, idx = ent.get("prop"), int(ent.get("index", 0))
        if prop not in ANIM_PROPS:
            continue
        _restore_keys(scene, pin, prop, idx, prop == "color", ent.get("keys", []), f"hdrio_pins[{i}].{prop}")


def _canon(key):
    """Scene field name as stored in setups: same as the Cycles add-on, so setups work in both."""
    return "hdri_" + key[len("hdrio_"):] if key.startswith("hdrio_") else key


def _decanon(key):
    return "hdrio_" + key[len("hdri_"):] if key.startswith("hdri_") else key


def preset_capture(scene):
    """The whole live setup as a JSON-friendly dict (background, lights, gradients, keyframes)."""
    anim = _capture_anim(scene)
    sd = {k: _plain(getattr(scene, k)) for k in SCENE_FIELDS}
    sd["hdrio_image"] = _image_ref(scene.hdrio_image)
    scene_anim = _capture_scene_anim(scene)
    if scene_anim:
        sd["anim"] = scene_anim
    bg = find_ramp(scene, "bg")
    if bg:
        sd["bg_ramp"] = ramp_snapshot(bg)
    pins = []
    for i, pin in enumerate(scene.hdrio_pins):
        if not pin.uid:
            pin.uid = new_uid()
        pd = {k: _plain(getattr(pin, k)) for k in PIN_FIELDS}
        pd["image"] = _image_ref(pin.image)
        ramp = find_ramp(scene, pin.uid)
        if ramp:
            pd["ramp"] = ramp_snapshot(ramp)
        if i in anim:
            pd["anim"] = anim[i]
        pins.append(pd)
    return {"scene": {_canon(k): v for k, v in sd.items()}, "pins": pins,
            "active": scene.hdrio_active_pin_index}


def preset_apply(scene, data):
    """Replace the live setup with a stored one (one node rebuild at the end, not one per property)."""
    global _SYNCING
    clear_all_pin_anim(scene)
    sd = {_decanon(k): v for k, v in data.get("scene", {}).items()}
    if "hdrio_bg_mode" not in sd and "hdrio_use_env" in sd:   # stored by v8.0
        sd["hdrio_bg_mode"] = 'IMAGE' if sd["hdrio_use_env"] else 'COLOR'
    has_anim = False
    _SYNCING = True
    try:
        for k in SCENE_FIELDS:
            if k in sd:
                try:
                    setattr(scene, k, sd[k])
                except (TypeError, ValueError):
                    pass
        scene.hdrio_image = _image_from_ref(sd.get("hdrio_image"))
        if sd.get("bg_ramp"):
            _PENDING_RAMPS["bg"] = sd["bg_ramp"]
        scene.hdrio_pins.clear()
        uids = set()
        for pd in data.get("pins", []):
            pin = scene.hdrio_pins.add()
            for k in PIN_FIELDS:
                if k in pd:
                    try:
                        setattr(pin, k, pd[k])
                    except (TypeError, ValueError):
                        pass
            if not pin.uid or pin.uid in uids:
                pin.uid = new_uid()
            uids.add(pin.uid)
            pin.image = _image_from_ref(pd.get("image"))
            if pd.get("ramp"):
                _PENDING_RAMPS[pin.uid] = pd["ramp"]
        for i, pd in enumerate(data.get("pins", [])):
            if pd.get("anim"):
                has_anim = True
                _restore_anim(scene, i, pd["anim"])
        if sd.get("anim"):
            has_anim = True
            _restore_scene_anim(scene, sd["anim"])
        if has_anim:
            _eval_anim(scene)   # animated values of the current frame
        scene.hdrio_active_pin_index = max(0, min(len(scene.hdrio_pins) - 1, int(data.get("active", 0))))
    finally:
        _SYNCING = False
    sync_world_nodes(scene, force=True)
    request_preview(force=True)


def empty_setup():
    return {"scene": dict(SCENE_DEFAULTS), "pins": [], "active": 0}


def has_pin_anim(scene):
    try:
        ad = scene.animation_data
        if not ad or not ad.action:
            return False
        return any(_pin_index(fc.data_path) is not None
                   for col in _fcurve_collections(ad.action) for fc in col)
    except Exception:
        return False


def clear_all_pin_anim(scene):
    """Delete the F-curves of every light and of the setup's world settings (before another setup is loaded)."""
    try:
        ad = scene.animation_data
        if not ad or not ad.action:
            return
        wanted = _scene_anim_props()
        for col in _fcurve_collections(ad.action):
            for fc in [f for f in col if _pin_index(f.data_path) is not None or f.data_path in wanted]:
                col.remove(fc)
    except Exception:
        pass


def scene_data(item):
    import json
    try:
        return json.loads(item.data) if item.data else empty_setup()
    except ValueError:
        return None


def store_current_scene(scene):
    """Write the live setup into the current HDRI scene."""
    import json
    cur = scene.hdrio_scene_current
    if 0 <= cur < len(scene.hdrio_presets):
        scene.hdrio_presets[cur].data = json.dumps(preset_capture(scene))


def select_scene_item(scene, idx):
    """Move the list highlight without switching setups."""
    global _SCENE_GUARD
    _SCENE_GUARD = True
    try:
        scene.hdrio_active_preset_index = idx
    finally:
        _SCENE_GUARD = False


def add_scene_item(scene, name, data):
    import json
    item = scene.hdrio_presets.add()
    names = {s.name for s in scene.hdrio_presets if s != item}
    base, k = name or "Scene", 2
    item.name = base
    while item.name in names:
        item.name = f"{base} {k}"
        k += 1
    item.data = json.dumps(data)
    return len(scene.hdrio_presets) - 1


def switch_to_scene(scene, idx):
    """Store the live setup in the current HDRI scene, then load scene idx."""
    if not (0 <= idx < len(scene.hdrio_presets)) or idx == scene.hdrio_scene_current:
        return False
    data = scene_data(scene.hdrio_presets[idx])
    if data is None:
        return False
    if 0 <= scene.hdrio_scene_current < len(scene.hdrio_presets):
        store_current_scene(scene)
    elif len(scene.hdrio_pins):
        # live setup that belongs to no scene yet: keep it instead of throwing it away
        add_scene_item(scene, "Unsaved Setup", preset_capture(scene))
    preset_apply(scene, data)
    scene.hdrio_scene_current = idx
    select_scene_item(scene, idx)
    return True


def _on_scene_select(self, context):
    if not _SCENE_GUARD:
        switch_to_scene(self, self.hdrio_active_preset_index)


def _absolute_image_paths(data):
    """Image paths made absolute, so an exported setup still finds its images from another .blend."""
    refs = [data.get("scene", {}).get("hdri_image")] + [p.get("image") for p in data.get("pins", [])]
    for ref in refs:
        if ref and ref.get("path"):
            ref["path"] = bpy.path.abspath(ref["path"])
    return data


def canvas_rect(scene):
    w = float(scene.hdrio_canvas_w)
    return float(scene.hdrio_canvas_x), float(scene.hdrio_canvas_y), w, w * 0.5


def fit_canvas(scene, region):
    w = max(100.0, min(float(region.width - 40), float(region.height - 40) * 2.0))
    scene.hdrio_canvas_w = w
    scene.hdrio_canvas_x = (region.width - w) * 0.5
    scene.hdrio_canvas_y = (region.height - w * 0.5) * 0.5


# =============================================================================
#  2D GEOMETRY (shapes on the sphere -> equirectangular map)
# =============================================================================
def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _wrap_pi(a):
    return (a + math.pi) % TAU - math.pi


def cap_strips(lat0, r, n=48):
    """Exact outline of a spherical cap in lon/lat space.
    Returns list of (d_az, lat_lo, lat_hi) or None per sample."""
    A = math.sin(lat0)
    B0 = math.cos(lat0)
    c = math.cos(r)
    if abs(lat0) + r >= HALF_PI - 1e-9:
        dmax = math.pi
    else:
        dmax = math.asin(min(1.0, math.sin(r) / max(B0, 1e-9)))
    out = []
    for k in range(n + 1):
        t = -1.0 + 2.0 * k / n
        d = dmax * math.sin(t * HALF_PI)  # cluster samples near the steep ends
        B = B0 * math.cos(d)
        R = math.hypot(A, B)
        if R < 1e-12:
            out.append((d, -HALF_PI, HALF_PI) if c <= 0 else None)
            continue
        ratio = c / R
        if ratio > 1.0 + 1e-9:
            out.append(None)
            continue
        if ratio < -1.0:
            out.append((d, -HALF_PI, HALF_PI))
            continue
        ratio = min(1.0, ratio)
        theta = math.atan2(B, A)
        s = math.asin(ratio)
        cands = []
        for psi in (s, math.pi - s):
            phi = (psi - theta + math.pi) % TAU - math.pi
            if abs(phi) <= HALF_PI + 1e-9:
                cands.append(phi)
        if A >= c:
            cands.append(HALF_PI)
        if -A >= c:
            cands.append(-HALF_PI)
        if not cands:
            out.append(None)
            continue
        out.append((d, max(-HALF_PI, min(cands)), min(HALF_PI, max(cands))))
    return out


def ellipse_points(lat0, r, aspect, rot=0.0, n=96):
    """Boundary of the elliptical light as (daz, lat) pairs, daz relative to the light's longitude.
    Matches the node maths: e = rho * hypot(x'/aspect, y') <= r, rot = frame rotation (radians)."""
    sl0, cl0 = math.sin(lat0), math.cos(lat0)
    pts = []
    for k in range(n):
        th = TAU * k / n
        s, c = math.sin(th + rot), math.cos(th + rot)
        rho = min(math.pi, r / math.sqrt(s * s / (aspect * aspect) + c * c))
        sr, cr = math.sin(rho), math.cos(rho)
        sb, cb = math.sin(th), math.cos(th)  # real bearing from north (towards east)
        lat = math.asin(max(-1.0, min(1.0, sl0 * cr + cl0 * sr * cb)))
        daz = math.atan2(sb * sr * cl0, cr - sl0 * math.sin(lat))
        pts.append((daz, lat))
    return pts


def rect_points(c, e, n, aw, ah, az0, per_edge=24):
    """Boundary of the flat rectangular panel as (daz, lat) pairs."""
    tw, th = math.tan(aw), math.tan(ah)
    corners = [(-tw, -th), (tw, -th), (tw, th), (-tw, th)]
    pts = []
    for i in range(4):
        a, b = corners[i], corners[(i + 1) % 4]
        for k in range(per_edge):
            t = k / per_edge
            X, Y = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
            v = (c[0] + X * e[0] + Y * n[0], c[1] + X * e[1] + Y * n[1], c[2] + X * e[2] + Y * n[2])
            ln = math.sqrt(_dot(v, v))
            pts.append((_wrap_pi(math.atan2(v[1], v[0]) - az0), math.asin(max(-1.0, min(1.0, v[2] / ln)))))
    return pts


def pole_inside(pin, radius_deg, c, e, n):
    """+1 / -1 if the shape contains the north / south pole, else 0."""
    for sign in (1.0, -1.0):
        p = (0.0, 0.0, sign)
        z, x, y = _dot(p, c), _dot(p, e), _dot(p, n)
        if pin.shape == 'RECT':
            aw, ah = rect_half_angles(pin, radius_deg)
            if z > 1e-9 and abs(x / z) <= math.tan(aw) and abs(y / z) <= math.tan(ah):
                return int(sign)
        else:
            ang = math.acos(max(-1.0, min(1.0, z)))
            s0 = math.hypot(x, y)
            ev = ang * math.hypot(x / pin.aspect, y) / max(s0, 1e-9) if s0 > 1e-9 else 0.0
            if ev <= math.radians(radius_deg):
                return int(sign)
    return 0


def clip_poly(poly, x0, y0, x1, y1):
    for axis, bound, keep_greater in ((0, x0, True), (0, x1, False), (1, y0, True), (1, y1, False)):
        if not poly:
            return []
        res = []
        prev = poly[-1]
        for cur in poly:
            cin = (cur[axis] >= bound) if keep_greater else (cur[axis] <= bound)
            pin_ = (prev[axis] >= bound) if keep_greater else (prev[axis] <= bound)
            if cin != pin_:
                t = (bound - prev[axis]) / (cur[axis] - prev[axis])
                res.append((prev[0] + (cur[0] - prev[0]) * t, prev[1] + (cur[1] - prev[1]) * t))
            if cin:
                res.append(cur)
            prev = cur
        poly = res
    return poly


def clip_seg(p, q, x0, y0, x1, y1):
    dx, dy = q[0] - p[0], q[1] - p[1]
    t0, t1 = 0.0, 1.0
    for pp, qq in ((-dx, p[0] - x0), (dx, x1 - p[0]), (-dy, p[1] - y0), (dy, y1 - p[1])):
        if pp == 0:
            if qq < 0:
                return None
        else:
            r = qq / pp
            if pp < 0:
                if r > t1:
                    return None
                t0 = max(t0, r)
            else:
                if r < t0:
                    return None
                t1 = min(t1, r)
    return (p[0] + t0 * dx, p[1] + t0 * dy), (p[0] + t1 * dx, p[1] + t1 * dy)


def _fan(tris, poly):
    for j in range(1, len(poly) - 1):
        tris.extend((poly[0], poly[j], poly[j + 1]))


def _emit_closed(pts, pin, geom, tris, lines):
    """Fill a closed boundary that does not contain a pole (fan from the light centre)."""
    cx, cy, cw, ch = geom
    x0, y0, x1, y1 = cx, cy, cx + cw, cy + ch
    uv = [(pin.u - d / TAU, l / math.pi + 0.5) for d, l in pts]
    umin, umax = min(p[0] for p in uv), max(p[0] for p in uv)
    n = len(uv)
    for k in (-1, 0, 1):
        if umax + k < 0.0 or umin + k > 1.0:
            continue
        P = [(cx + (u + k) * cw, cy + v * ch) for u, v in uv]
        C = (cx + (pin.u + k) * cw, cy + pin.v * ch)
        for j in range(n):
            a, b = P[j], P[(j + 1) % n]
            _fan(tris, clip_poly([C, a, b], x0, y0, x1, y1))
            seg = clip_seg(a, b, x0, y0, x1, y1)
            if seg:
                lines.extend(seg)


def _emit_pole(pts, sign, pin, geom, tris, lines):
    """Fill a boundary that encloses a pole: area between the curve and the map edge."""
    cx, cy, cw, ch = geom
    x0, y0, x1, y1 = cx, cy, cx + cw, cy + ch
    pts = sorted(pts, key=lambda p: p[0])
    pts = pts + [(pts[0][0] + TAU, pts[0][1])]
    lp = sign * HALF_PI

    def M(d, lat, k):
        return (cx + (pin.u - d / TAU + k) * cw, cy + (lat / math.pi + 0.5) * ch)

    us = [pin.u - p[0] / TAU for p in pts]
    umin, umax = min(us), max(us)
    for k in (-1, 0, 1):
        if umax + k < 0.0 or umin + k > 1.0:
            continue
        for a, b in zip(pts[:-1], pts[1:]):
            A, B = M(a[0], a[1], k), M(b[0], b[1], k)
            Ap, Bp = M(a[0], lp, k), M(b[0], lp, k)
            _fan(tris, clip_poly([A, B, Bp], x0, y0, x1, y1))
            _fan(tris, clip_poly([A, Bp, Ap], x0, y0, x1, y1))
            seg = clip_seg(A, B, x0, y0, x1, y1)
            if seg:
                lines.extend(seg)


def pin_shapes(pin, cx, cy, cw, ch, radius_deg=None):
    """(triangle verts, line verts) in region pixels for the pin at the given radius,
    clipped to the map and wrapped at the seam."""
    if radius_deg is None:
        radius_deg = pin.radius
    radius_deg = max(0.0, min(180.0, radius_deg))
    tris, lines = [], []
    geom = (cx, cy, cw, ch)
    lat0, az0, c, e, n = pin_frame(pin)

    if pin.shape == 'RECT':
        aw, ah = rect_half_angles(pin, radius_deg)
        if aw <= 1e-6 or ah <= 1e-6:
            return tris, lines
        pts = rect_points(c, e, n, aw, ah, az0)
        sign = pole_inside(pin, radius_deg, c, e, n)
    else:
        r = math.radians(radius_deg)
        if r <= 1e-6:
            return tris, lines
        if abs(pin.aspect - 1.0) <= 1e-4:
            return _circle_strips(pin, lat0, r, geom)
        pts = ellipse_points(lat0, r, pin.aspect, -math.radians(pin.rotation))
        sign = pole_inside(pin, radius_deg, c, e, n)

    if sign:
        _emit_pole(pts, sign, pin, geom, tris, lines)
    else:
        _emit_closed(pts, pin, geom, tris, lines)
    return tris, lines


def _circle_strips(pin, lat0, r, geom):
    tris, lines = [], []
    cx, cy, cw, ch = geom
    x0, y0, x1, y1 = cx, cy, cx + cw, cy + ch
    samples = cap_strips(lat0, r)
    valid = [s for s in samples if s is not None]
    if not valid:
        return tris, lines
    us = [pin.u - s[0] / TAU for s in valid]
    umin, umax = min(us), max(us)

    def P(s, lat, k):
        return (cx + (pin.u - s[0] / TAU + k) * cw, cy + (lat / math.pi + 0.5) * ch)

    eps = 1e-6
    for k in (-1, 0, 1):
        if umax + k < 0.0 or umin + k > 1.0:
            continue
        for a, b in zip(samples[:-1], samples[1:]):
            if a is None or b is None:
                continue
            l0, l1 = P(a, a[1], k), P(b, b[1], k)
            h0, h1 = P(a, a[2], k), P(b, b[2], k)
            _fan(tris, clip_poly([l0, l1, h1], x0, y0, x1, y1))
            _fan(tris, clip_poly([l0, h1, h0], x0, y0, x1, y1))
            if a[1] > -HALF_PI + eps and b[1] > -HALF_PI + eps:
                seg = clip_seg(l0, l1, x0, y0, x1, y1)
                if seg:
                    lines.extend(seg)
            if a[2] < HALF_PI - eps and b[2] < HALF_PI - eps:
                seg = clip_seg(h0, h1, x0, y0, x1, y1)
                if seg:
                    lines.extend(seg)
    return tris, lines


# =============================================================================
#  DRAWING
# =============================================================================
def _uniform_shader():
    try:
        return gpu.shader.from_builtin('UNIFORM_COLOR')
    except Exception:
        return gpu.shader.from_builtin('2D_UNIFORM_COLOR')


def _draw_prim(shader, prim, verts, color):
    if not verts:
        return
    batch = batch_for_shader(shader, prim, {"pos": verts})
    shader.bind()
    shader.uniform_float("color", color)
    batch.draw(shader)


def _disc_tris(x, y, r, n=24):
    pts = [(x + math.cos(TAU * k / n) * r, y + math.sin(TAU * k / n) * r) for k in range(n)]
    verts = []
    for k in range(n):
        verts.extend(((x, y), pts[k], pts[(k + 1) % n]))
    return verts, pts


def _ring_lines(pts):
    verts = []
    for k in range(len(pts)):
        verts.extend((pts[k], pts[(k + 1) % len(pts)]))
    return verts


def _draw_image(img, x, y, w, h, spin=0.0):
    """Draw an equirect image; spin shifts it sideways (wrapping around the seam)."""
    try:
        shader = gpu.shader.from_builtin('IMAGE')
        tex = gpu.texture.from_image(img)
        # (screen u0, screen u1, image u0, image u1): image u -> screen (u + spin) % 1
        parts = [(0.0, 1.0, 0.0, 1.0)] if spin <= 1e-6 else [(spin, 1.0, 0.0, 1.0 - spin),
                                                             (0.0, spin, 1.0 - spin, 1.0)]
        for s0, s1, t0, t1 in parts:
            x0, x1 = x + s0 * w, x + s1 * w
            batch = batch_for_shader(
                shader, 'TRI_FAN',
                {"pos": ((x0, y), (x1, y), (x1, y + h), (x0, y + h)),
                 "texCoord": ((t0, 0), (t1, 0), (t1, 1), (t0, 1))})
            shader.bind()
            shader.uniform_sampler("image", tex)
            batch.draw(shader)
    except Exception:
        pass


def _text(x, y, text, size=12, color=(1, 1, 1, 0.85)):
    try:
        import blf
        try:
            blf.size(0, size)
        except TypeError:
            blf.size(0, size, 72)
        blf.color(0, *color)
        blf.position(0, x, y, 0)
        blf.draw(0, text)
    except Exception:
        pass


def _line_width(w):
    try:
        gpu.state.line_width_set(w)
    except Exception:
        pass


def _display_color(pin):
    r, g, b = pin.color[0], pin.color[1], pin.color[2]
    if r + g + b < 0.05:      # black lights (mix / multiply) would be invisible
        return (0.35, 0.35, 0.38)
    return (r, g, b)


def scrim_handle_px(pin, cx, cy, cw, ch):
    """Region pixels of the scrim handle, on the same side of the seam as the light."""
    su, sv = scrim_point(pin)
    if su - pin.u > 0.5:
        su -= 1.0
    elif pin.u - su > 0.5:
        su += 1.0
    return cx + su * cw, cy + sv * ch


def _draw_callback():
    ctx = bpy.context
    area = ctx.area
    if area is None or area.as_pointer() != _STATE["area"]:
        return
    scene = ctx.scene
    cx, cy, cw, ch = canvas_rect(scene)
    spin = view_spin(scene)   # the world's Z rotation, shown as a sideways shift of everything
    shader = _uniform_shader()
    gpu.state.blend_set('ALPHA')

    # map background
    _draw_prim(shader, 'TRIS',
               [(cx, cy), (cx + cw, cy), (cx + cw, cy + ch), (cx, cy), (cx + cw, cy + ch), (cx, cy + ch)],
               (0.04, 0.04, 0.05, 1.0))
    if scene.hdrio_bg_mode == 'IMAGE' and scene.hdrio_image:
        _draw_image(scene.hdrio_image, cx, cy, cw, ch, spin)
    elif scene.hdrio_bg_mode == 'GRADIENT':
        ramp = find_ramp(scene, "bg")
        if ramp:
            n = 48
            for k in range(n):
                c = ramp.color_ramp.evaluate((k + 0.5) / n)
                y0, y1 = cy + ch * k / n, cy + ch * (k + 1) / n
                disp = tuple(min(1.0, max(0.0, c[j])) ** (1.0 / 2.2) for j in range(3))
                _draw_prim(shader, 'TRIS', [(cx, y0), (cx + cw, y0), (cx + cw, y1), (cx, y0), (cx + cw, y1), (cx, y1)],
                           (*disp, 1.0))

    # lon / lat grid every 30 deg
    grid = []
    for i in range(1, 12):
        gx = cx + cw * i / 12.0
        grid.extend(((gx, cy), (gx, cy + ch)))
    for j in range(1, 6):
        gy = cy + ch * j / 6.0
        grid.extend(((cx, gy), (cx + cw, gy)))
    _draw_prim(shader, 'LINES', grid, (1, 1, 1, 0.08))
    _draw_prim(shader, 'LINES', [(cx, cy + ch * 0.5), (cx + cw, cy + ch * 0.5)], (1, 1, 1, 0.22))

    pins = scene.hdrio_pins
    active = scene.hdrio_active_pin_index
    hover = _STATE.get("hover")
    order = list(reversed(range(len(pins))))   # first in list = on top, so it is drawn last

    # shapes first (so handles always sit on top)
    for i in order:
        pin = _ViewPin(pins[i], spin)
        is_active = (i == active)
        inner_s, outer_s = falloff_scales(pin)
        t_out, l_out = pin_shapes(pin, cx, cy, cw, ch, pin.radius * outer_s)
        if pin.mute:   # muted: only a faint gray outline
            _line_width(2.0 if is_active else 1.0)
            _draw_prim(shader, 'LINES', l_out, (0.25, 0.6, 1.0, 0.6) if is_active else (0.6, 0.6, 0.6, 0.35))
            _line_width(1.0)
            continue
        col = _display_color(pin)
        _draw_prim(shader, 'TRIS', t_out, (*col, 0.28 if is_active else 0.14))
        has_falloff = pin.falloff > 1e-4 and inner_s < outer_s - 1e-6
        if has_falloff:
            t_in, l_in = pin_shapes(pin, cx, cy, cw, ch, pin.radius * inner_s)
            _draw_prim(shader, 'TRIS', t_in, (*col, 0.45 if is_active else 0.25))
        _line_width(2.0 if is_active else 1.0)
        _draw_prim(shader, 'LINES', l_out, (0.25, 0.6, 1.0, 1.0) if is_active else (1, 1, 1, 0.7))
        if has_falloff:
            _line_width(1.0)
            _draw_prim(shader, 'LINES', l_in, (0.25, 0.6, 1.0, 0.55) if is_active else (1, 1, 1, 0.3))
        _line_width(1.0)

    # circular handles
    for i in order:
        pin = _ViewPin(pins[i], spin)
        is_active = (i == active)
        px, py = cx + pin.u * cw, cy + pin.v * ch
        rad = 9.0 if (is_active or i == hover) else 7.0
        fill, ring = _disc_tris(px, py, rad)
        _draw_prim(shader, 'TRIS', _disc_tris(px, py, rad + 1.5)[0], (0, 0, 0, 0.75))
        _draw_prim(shader, 'TRIS', fill, (0.1, 0.55, 1.0, 1.0) if is_active
                   else ((0.4, 0.4, 0.4, 1.0) if pin.mute else (0.88, 0.88, 0.88, 1.0)))
        _line_width(1.5)
        _draw_prim(shader, 'LINES', _ring_lines(ring), (1, 1, 1, 1.0))
        _line_width(1.0)
        if is_active or i == hover:
            _text(px + 14, py + 10, f"{pin.name}{' (muted)' if pin.mute else ''}  "
                  f"{pin.radius:.1f}\u00b0  x{pin.intensity:.2f}", 12)

    # scrim hotspot of the active light (orange diamond, drag it to move the hotspot)
    if 0 <= active < len(pins) and pins[active].fill == 'SCRIM':
        pin = _ViewPin(pins[active], spin)
        hx, hy = scrim_handle_px(pin, cx, cy, cw, ch)
        _line_width(1.0)
        _draw_prim(shader, 'LINES', [(cx + pin.u * cw, cy + pin.v * ch), (hx, hy)], (1.0, 0.55, 0.2, 0.6))
        for r, col in ((8.5, (0, 0, 0, 0.8)), (6.5, (1.0, 0.5, 0.15, 1.0))):
            _draw_prim(shader, 'TRIS', [(hx, hy - r), (hx + r, hy), (hx, hy + r),
                                        (hx, hy - r), (hx, hy + r), (hx - r, hy)], col)

    # map border
    _draw_prim(shader, 'LINES',
               [(cx, cy), (cx + cw, cy), (cx + cw, cy), (cx + cw, cy + ch),
                (cx + cw, cy + ch), (cx, cy + ch), (cx, cy + ch), (cx, cy)], (1, 1, 1, 0.5))

    # hints pinned to the editor corner
    _text(14, 50, "Wheel: zoom   MMB drag: pan   Home: fit view   Ctrl+LMB: add light   I: light from image   Esc/RMB: exit")
    _text(14, 32, "Shift+Wheel: radius   Ctrl+Wheel: brightness   Alt+Wheel: falloff")
    _text(14, 14, "S: radius   B: brightness   F: falloff   C: color   R: rotate   T: circle/rect   X: delete")
    _text(14, 68, "M: mute   ]: bring forward   [: send backward   (top of the list = front)")
    _text(14, 86, "Scrim: drag the orange dot to move the hotspot   Shift+Wheel on it: hotspot size")
    _text(14, 104, "Z: spin the whole HDRI (move the mouse, click to confirm, right-click to cancel)")
    if _STATE.get("spinning"):
        _text(cx + 10, cy + ch - 22, f"HDRI rotation: {math.degrees(scene.hdrio_rotation[2]):.1f}\u00b0", 14,
              (1.0, 0.8, 0.3, 1.0))
    gpu.state.blend_set('NONE')


# =============================================================================
#  MODAL EDITOR
# =============================================================================
WHEEL_UP = {'WHEELUPMOUSE', 'WHEELINMOUSE'}
WHEEL_DOWN = {'WHEELDOWNMOUSE', 'WHEELOUTMOUSE'}
TOOL_STATES = {'SCALE', 'INTENSITY', 'FALLOFF', 'ROTATE'}
TOOL_KEYS = {'SCALE': 'radius', 'INTENSITY': 'intensity', 'FALLOFF': 'falloff', 'ROTATE': 'rotation'}


def _window_region(area):
    for r in area.regions:
        if r.type == 'WINDOW':
            return r
    return None


def _in_window_region(area, region, mx_abs, my_abs):
    if not (region.x <= mx_abs < region.x + region.width and region.y <= my_abs < region.y + region.height):
        return False
    for r in area.regions:  # ignore sidebar / header / toolbar overlapping the window region
        if r.type != 'WINDOW' and r.width > 1 and r.height > 1:
            if r.x <= mx_abs < r.x + r.width and r.y <= my_abs < r.y + r.height:
                return False
    return True


class HDRIO_OT_color_picker(bpy.types.Operator):
    bl_idname = "hdrio.color_picker"
    bl_label = "Pick Light Color"

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=250)

    def draw(self, context):
        idx = context.scene.hdrio_active_pin_index
        if 0 <= idx < len(context.scene.hdrio_pins):
            self.layout.prop(context.scene.hdrio_pins[idx], "color", text="")

    def execute(self, context):
        return {'FINISHED'}


class HDRIO_OT_modal_editor(bpy.types.Operator):
    bl_idname = "node.hdrio_modal_editor"
    bl_label = "HDRI Editor"

    def invoke(self, context, event):
        if context.area is None or context.area.type != 'NODE_EDITOR':
            self.report({'WARNING'}, "Must be run from the Shader Editor")
            return {'CANCELLED'}
        if _STATE["running"]:
            self.report({'INFO'}, "HDRI editor is already open (Esc to close)")
            return {'CANCELLED'}
        if context.scene.world is None:
            self.report({'WARNING'}, "Scene has no World")
            return {'CANCELLED'}

        self.state = 'DRAG'
        self.dragging = None
        self.drag_scrim = False
        self.panning = False
        self.pan_start = (0.0, 0.0, 0.0, 0.0)
        self.start_x = 0.0
        self.start_val = 0.0
        self.pivot = (0.0, 0.0)
        self.start_angle = 0.0

        scene = context.scene
        region = _window_region(context.area)
        if region:
            cx, cy, cw, ch = canvas_rect(scene)
            off_screen = (cx + cw < 40 or cx > region.width - 40 or cy + ch < 40 or cy > region.height - 40)
            if not scene.hdrio_canvas_init or off_screen:   # first time only: otherwise keep position + size
                fit_canvas(scene, region)
                scene.hdrio_canvas_init = True
        sync_world_nodes(scene)

        _STATE.update(running=True, area=context.area.as_pointer(), hover=None)
        _STATE["handle"] = bpy.types.SpaceNodeEditor.draw_handler_add(
            _draw_callback, (), 'WINDOW', 'POST_PIXEL')
        context.window_manager.modal_handler_add(self)
        context.area.tag_redraw()
        return {'RUNNING_MODAL'}

    def _cleanup(self, context):
        if _STATE["handle"] is not None:
            try:
                bpy.types.SpaceNodeEditor.draw_handler_remove(_STATE["handle"], 'WINDOW')
            except Exception:
                pass
        _STATE.update(running=False, handle=None, area=None, hover=None, spinning=False)
        if context.area:
            context.area.tag_redraw()

    def cancel(self, context):
        self._cleanup(context)

    def _hit(self, scene, mx, my):
        cx, cy, cw, ch = canvas_rect(scene)
        spin = view_spin(scene)
        for i, pin in enumerate(scene.hdrio_pins):   # generous grab radius; topmost light wins
            u = _ViewPin(pin, spin).u
            if math.hypot(cx + u * cw - mx, cy + pin.v * ch - my) <= 18.0:
                return i
        return None

    def _scrim_hit(self, scene, mx, my):
        idx = scene.hdrio_active_pin_index
        if not (0 <= idx < len(scene.hdrio_pins)) or scene.hdrio_pins[idx].fill != 'SCRIM':
            return False
        hx, hy = scrim_handle_px(_ViewPin(scene.hdrio_pins[idx], view_spin(scene)), *canvas_rect(scene))
        return math.hypot(hx - mx, hy - my) <= 10.0

    def _start_tool(self, state, pin, mx, my, cx, cy, cw, ch):
        self.state = state
        self.start_x = mx
        self.start_val = getattr(pin, TOOL_KEYS[state])
        if state == 'ROTATE':
            self.pivot = (cx + _ViewPin(pin, view_spin(bpy.context.scene)).u * cw, cy + pin.v * ch)
            self.start_angle = math.atan2(my - self.pivot[1], mx - self.pivot[0])

    def modal(self, context, event):
        area = context.area
        if area is None or area.type != 'NODE_EDITOR' or not _STATE["running"]:
            self._cleanup(context)
            return {'CANCELLED'}
        region = _window_region(area)
        if region is None:
            self._cleanup(context)
            return {'CANCELLED'}

        area.tag_redraw()
        scene = context.scene
        pins = scene.hdrio_pins
        idx = scene.hdrio_active_pin_index
        has_pin = 0 <= idx < len(pins)
        cx, cy, cw, ch = canvas_rect(scene)
        spin = view_spin(scene)
        etype = event.type
        pressed = event.value == 'PRESS'

        # mouse in WINDOW-region pixels (same space the overlay is drawn in)
        mx = event.mouse_x - region.x
        my = event.mouse_y - region.y
        inside = _in_window_region(area, region, event.mouse_x, event.mouse_y)
        on_canvas = inside and cx <= mx <= cx + cw and cy <= my <= cy + ch

        # ---- panning the map -------------------------------------------------
        if self.panning:
            if etype == 'MOUSEMOVE':
                scene.hdrio_canvas_x = self.pan_start[2] + (mx - self.pan_start[0])
                scene.hdrio_canvas_y = self.pan_start[3] + (my - self.pan_start[1])
            elif etype == 'MIDDLEMOUSE' and event.value == 'RELEASE':
                self.panning = False
            return {'RUNNING_MODAL'}

        # ---- Z: spin the whole HDRI (world rotation around the vertical axis) ---
        if self.state == 'SPIN':
            if etype == 'MOUSEMOVE':
                # dragging right moves everything right
                scene.hdrio_rotation = (0.0, 0.0, self.start_val - (mx - self.start_x) / cw * TAU)
            elif etype in {'LEFTMOUSE', 'RET', 'NUMPAD_ENTER'} and pressed:
                try:
                    if scene.tool_settings.use_keyframe_insert_auto:
                        scene.keyframe_insert(data_path="hdrio_rotation", index=2)
                except Exception:
                    pass
                self.state = 'DRAG'
                _STATE["spinning"] = False
            elif etype in {'RIGHTMOUSE', 'ESC'} and pressed:
                scene.hdrio_rotation = (0.0, 0.0, self.start_val)
                self.state = 'DRAG'
                _STATE["spinning"] = False
            return {'RUNNING_MODAL'}

        # ---- tool states (S radius / B brightness / F falloff / R rotate) ------
        if self.state in TOOL_STATES:
            if not has_pin:
                self.state = 'DRAG'
                return {'RUNNING_MODAL'}
            pin = pins[idx]
            if etype == 'MOUSEMOVE':
                dx = mx - self.start_x
                if self.state == 'SCALE':
                    pin.radius = max(0.5, min(180.0, self.start_val * 2.0 ** (dx / 200.0)))
                elif self.state == 'FALLOFF':
                    pin.falloff = max(0.0, min(1.0, self.start_val + dx / 400.0))
                elif self.state == 'ROTATE':
                    a = math.atan2(my - self.pivot[1], mx - self.pivot[0])
                    pin.rotation = _wrap_pi(math.radians(self.start_val) + (a - self.start_angle)) * 180.0 / math.pi
                else:
                    pin.intensity = max(0.0, self.start_val + dx * 0.02 * max(1.0, self.start_val))
            elif etype in {'LEFTMOUSE', 'RET', 'NUMPAD_ENTER'} and pressed:
                _autokey(scene, pin, (TOOL_KEYS[self.state],))
                self.state = 'DRAG'
            elif etype in {'RIGHTMOUSE', 'ESC'} and pressed:
                setattr(pin, TOOL_KEYS[self.state], self.start_val)
                self.state = 'DRAG'
            return {'RUNNING_MODAL'}

        # ---- dragging the scrim hotspot ---------------------------------------
        if self.drag_scrim:
            if etype == 'MOUSEMOVE' and has_pin:
                pin = pins[idx]
                pin.scrim_x, pin.scrim_y = scrim_offset_from_uv(_ViewPin(pin, spin), (mx - cx) / cw % 1.0,
                                                                max(0.0, min(1.0, (my - cy) / ch)))
            elif etype == 'LEFTMOUSE' and event.value == 'RELEASE':
                if has_pin:
                    _autokey(scene, pins[idx], ('scrim_x', 'scrim_y'))
                self.drag_scrim = False
            elif etype == 'ESC' and pressed:
                self.drag_scrim = False
            return {'RUNNING_MODAL'}

        # ---- dragging a light ------------------------------------------------
        if self.dragging is not None:
            if etype == 'MOUSEMOVE':
                if self.dragging < len(pins):
                    pin = pins[self.dragging]
                    pin.u = _unspin(max(0.0, min(1.0, (mx - cx) / cw)), spin)
                    pin.v = max(0.0, min(1.0, (my - cy) / ch))
            elif etype == 'LEFTMOUSE' and event.value == 'RELEASE':
                if self.dragging < len(pins):
                    _autokey(scene, pins[self.dragging], ('u', 'v'))
                self.dragging = None
            elif etype == 'ESC' and pressed:
                self.dragging = None
            return {'RUNNING_MODAL'}

        # ---- exit / pass-through ---------------------------------------------
        if etype == 'ESC' and pressed:
            self._cleanup(context)
            return {'FINISHED'}

        _STATE["hover"] = self._hit(scene, mx, my) if inside else None

        if not inside:
            return {'PASS_THROUGH'}  # sidebar, header, other areas keep working
        if etype == 'RIGHTMOUSE' and pressed:
            self._cleanup(context)
            return {'FINISHED'}

        # ---- start panning ---------------------------------------------------
        if etype == 'MIDDLEMOUSE' and pressed:
            self.panning = True
            self.pan_start = (mx, my, cx, cy)
            return {'RUNNING_MODAL'}

        # ---- click: select / drag / add --------------------------------------
        if etype == 'LEFTMOUSE' and pressed:
            if self._scrim_hit(scene, mx, my):
                self.drag_scrim = True
                return {'RUNNING_MODAL'}
            hit = self._hit(scene, mx, my)
            if hit is not None:
                scene.hdrio_active_pin_index = hit
                self.dragging = hit
                return {'RUNNING_MODAL'}
            if on_canvas and event.ctrl:
                new_pin = pins.add()
                new_pin.name = f"Light {len(pins)}"
                new_pin.u = _unspin((mx - cx) / cw, spin)
                new_pin.v = (my - cy) / ch
                move_pin_to(scene, len(pins) - 1, 0)   # new lights start in front
                self.dragging = 0
                return {'RUNNING_MODAL'}
            if on_canvas:
                return {'RUNNING_MODAL'}  # swallow stray clicks on the map
            return {'PASS_THROUGH'}

        # ---- wheel: zoom / radius / brightness / falloff ---------------------
        if etype in WHEEL_UP or etype in WHEEL_DOWN:
            up = etype in WHEEL_UP
            f = 1.1 if up else 1 / 1.1
            if has_pin and event.shift and self._scrim_hit(scene, mx, my):
                pin = pins[idx]
                pin.scrim_size = max(0.05, min(4.0, pin.scrim_size * f))
                _autokey(scene, pin, ('scrim_size',))
            elif has_pin and event.shift:
                pin = pins[idx]
                pin.radius = max(0.5, min(180.0, pin.radius * f))
                _autokey(scene, pin, ('radius',))
            elif has_pin and event.ctrl:
                pin = pins[idx]
                pin.intensity = max(0.0, pin.intensity * f if pin.intensity > 0.01 else 0.1)
                _autokey(scene, pin, ('intensity',))
            elif has_pin and event.alt:
                pin = pins[idx]
                pin.falloff = max(0.0, min(1.0, pin.falloff + (0.01 if up else -0.01)))
                _autokey(scene, pin, ('falloff',))
            else:  # zoom the map around the cursor
                new_w = max(100.0, min(8000.0, cw * f))
                k = new_w / cw
                scene.hdrio_canvas_x = mx - (mx - cx) * k
                scene.hdrio_canvas_y = my - (my - cy) * k
                scene.hdrio_canvas_w = new_w
            return {'RUNNING_MODAL'}

        # ---- hotkeys ---------------------------------------------------------
        if pressed and not (event.ctrl or event.alt or event.oskey):
            if etype == 'HOME':
                fit_canvas(scene, region)
                return {'RUNNING_MODAL'}
            if etype == 'Z':
                self.state = 'SPIN'
                self.start_x = mx
                self.start_val = scene.hdrio_rotation[2]
                _STATE["spinning"] = True
                return {'RUNNING_MODAL'}
            if etype == 'I':   # add a textured light where the mouse is
                bpy.ops.hdrio.add_image_light(
                    'INVOKE_DEFAULT',
                    u=_unspin(max(0.0, min(1.0, (mx - cx) / cw)), spin) if on_canvas else 0.5,
                    v=max(0.0, min(1.0, (my - cy) / ch)) if on_canvas else 0.6)
                return {'RUNNING_MODAL'}
            if has_pin:
                pin = pins[idx]
                tool = {'S': 'SCALE', 'B': 'INTENSITY', 'F': 'FALLOFF', 'R': 'ROTATE'}.get(etype)
                if tool:
                    self._start_tool(tool, pin, mx, my, cx, cy, cw, ch)
                    return {'RUNNING_MODAL'}
                if etype == 'C':
                    bpy.ops.hdrio.color_picker('INVOKE_DEFAULT')
                    return {'RUNNING_MODAL'}
                if etype == 'T':
                    pin.shape = 'RECT' if pin.shape == 'CIRCLE' else 'CIRCLE'
                    return {'RUNNING_MODAL'}
                if etype == 'M':
                    pin.mute = not pin.mute
                    return {'RUNNING_MODAL'}
                if etype == 'RIGHT_BRACKET':
                    move_pin_to(scene, idx, idx - 1)
                    return {'RUNNING_MODAL'}
                if etype == 'LEFT_BRACKET':
                    move_pin_to(scene, idx, idx + 1)
                    return {'RUNNING_MODAL'}
                if etype in {'X', 'DEL', 'BACK_SPACE'}:
                    remove_pin(scene, idx)
                    return {'RUNNING_MODAL'}

        return {'PASS_THROUGH'}


# =============================================================================
#  UI
# =============================================================================
class HDRIO_UL_pin_list(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.active = not item.mute
        icon = 'MESH_CIRCLE' if item.shape == 'CIRCLE' else 'MESH_PLANE'
        if item.fill == 'GRADIENT':
            icon = 'MOD_MASK' if item.shape == 'RECT' else 'SHADING_RENDERED'
        elif item.fill == 'SCRIM':
            icon = 'LIGHT_SPOT'
        row.prop(item, "name", text="", emboss=False, icon=icon)
        row.prop(item, "mute", text="", emboss=False, icon='HIDE_ON' if item.mute else 'HIDE_OFF')


class HDRIO_OT_add_pin(bpy.types.Operator):
    bl_idname = "hdrio.add_pin"
    bl_label = "Add Light"

    def execute(self, context):
        scene = context.scene
        pin = scene.hdrio_pins.add()
        pin.name = f"Light {len(scene.hdrio_pins)}"
        move_pin_to(scene, len(scene.hdrio_pins) - 1, 0)   # new lights start in front
        return {'FINISHED'}


class HDRIO_OT_remove_pin(bpy.types.Operator):
    bl_idname = "hdrio.remove_pin"
    bl_label = "Remove Light"

    def execute(self, context):
        remove_pin(context.scene, context.scene.hdrio_active_pin_index)
        return {'FINISHED'}


class HDRIO_OT_move_pin(bpy.types.Operator):
    bl_idname = "hdrio.move_pin"
    bl_label = "Move Light"
    bl_description = "Change the stacking order of the active light (top of the list = in front)"

    direction: EnumProperty(items=[('UP', "Bring Forward", ""), ('DOWN', "Send Backward", ""),
                                   ('TOP', "To Front", ""), ('BOTTOM', "To Back", "")])

    @classmethod
    def description(cls, context, properties):
        return {'UP': "Bring the active light one step forward (up in the list)",
                'DOWN': "Send the active light one step backward (down in the list)",
                'TOP': "Bring the active light to the front",
                'BOTTOM': "Send the active light to the back"}.get(properties.direction, "")

    def execute(self, context):
        scene = context.scene
        idx = scene.hdrio_active_pin_index
        last = len(scene.hdrio_pins) - 1
        dst = {'UP': idx - 1, 'DOWN': idx + 1, 'TOP': 0, 'BOTTOM': last}[self.direction]
        move_pin_to(scene, idx, max(0, min(last, dst)))
        return {'FINISHED'}


class HDRIO_OT_rebuild(bpy.types.Operator):
    bl_idname = "hdrio.rebuild"
    bl_label = "Rebuild Octane World"
    bl_description = "Recreate the add-on's Octane world nodes and the map"

    def execute(self, context):
        if not octane_available():
            self.report({'ERROR'}, "The Octane add-on is not enabled")
            return {'CANCELLED'}
        sync_world_nodes(context.scene, force=True)
        return {'FINISHED'}


class HDRIO_OT_refresh_map(bpy.types.Operator):
    bl_idname = "hdrio.refresh_map"
    bl_label = "Refresh Octane Map"
    bl_description = "Render the HDRI map again at full resolution and send it to Octane"

    def execute(self, context):
        if not octane_available():
            self.report({'ERROR'}, "The Octane add-on is not enabled")
            return {'CANCELLED'}
        _MAP.update(final=False, job=None)
        map_final_sync(context.scene)
        return {'FINISHED'}


_CYCLES_PROPS = ("pins", "presets", "active_pin_index", "image", "use_env", "bg_mode", "base_color",
                 "base_strength", "lights_strength", "strength", "blur", "rotation", "cam_mode", "cam_color")


class _CyclesData:
    """Makes the Cycles HDRI Editor's saved data readable as scene.hdri_* .
    Blender keeps an add-on's data in the .blend even when that add-on is off, but only shows it through
    registered properties: if the Cycles version is not enabled, identical definitions (copied from this
    add-on's own) are registered for the duration of the import, then removed again (data untouched)."""

    def __enter__(self):
        self.added = []
        S = bpy.types.Scene
        if "hdri_pins" in S.bl_rna.properties:
            return self   # the Cycles add-on is enabled
        for k in _CYCLES_PROPS:
            src = getattr(S, "hdrio_" + k, None)
            if src is None or not hasattr(src, "function"):
                continue
            kw = {key: val for key, val in src.keywords.items() if key not in ("update", "get", "set")}
            setattr(S, "hdri_" + k, src.function(**kw))
            self.added.append("hdri_" + k)
        return self

    def __exit__(self, *exc):
        for k in self.added:
            try:
                delattr(bpy.types.Scene, k)
            except Exception:
                pass
        return False


def _ref(img):
    return {"name": img.name, "path": img.filepath} if img is not None else None


def cycles_live_setup(scene):
    """The live setup of the Cycles HDRI Editor in this scene, as setup data (call inside _CyclesData)."""
    pins_src = getattr(scene, "hdri_pins", None)
    if pins_src is None:
        return None
    ramps = {}
    if scene.world and scene.world.node_tree:
        for n in scene.world.node_tree.nodes:
            if n.bl_idname == 'ShaderNodeValToRGB' and n.get("hdri_key"):
                ramps[n["hdri_key"]] = ramp_snapshot(n)
    pins = []
    for item in pins_src:
        pd = {k: _plain(getattr(item, k)) for k in PIN_FIELDS if hasattr(item, k)}
        pd["image"] = _ref(getattr(item, "image", None))
        if pd.get("uid") in ramps:
            pd["ramp"] = ramps[pd["uid"]]
        pins.append(pd)
    sd = {}
    for k in SCENE_FIELDS:
        ck = _canon(k)
        if hasattr(scene, ck):
            sd[ck] = _plain(getattr(scene, ck))
    if getattr(scene, "hdri_use_env", False):
        sd["hdri_bg_mode"] = 'IMAGE'
    sd["hdri_image"] = _ref(getattr(scene, "hdri_image", None))
    if "bg" in ramps:
        sd["bg_ramp"] = ramps["bg"]
    return {"scene": sd, "pins": pins, "active": int(getattr(scene, "hdri_active_pin_index", 0))}


class HDRIO_OT_import_cycles(bpy.types.Operator):
    bl_idname = "hdrio.import_cycles"
    bl_label = "Import from Cycles HDRI Editor"
    bl_description = ("Bring the setup (and the stored HDRI scenes) made with the Cycles / EEVEE version of "
                      "the HDRI Editor in this file into the Octane version (the Cycles version may be off)")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        import json
        scene = context.scene
        found = []
        with _CyclesData():
            live = cycles_live_setup(scene)
            if live is not None and live["pins"]:
                found.append(("Cycles setup", live))
            for item in getattr(scene, "hdri_presets", None) or []:
                try:
                    found.append(("Cycles: " + item.name, json.loads(item.data) if item.data else empty_setup()))
                except ValueError:
                    continue
        if not found:
            self.report({'WARNING'}, "No Cycles HDRI Editor setup found in this scene")
            return {'CANCELLED'}
        first = None
        for name, data in found:
            idx = add_scene_item(scene, name, data)
            first = idx if first is None else first
        switch_to_scene(scene, first)
        self.report({'INFO'}, f"Imported {len(found)} Cycles HDRI Editor setup(s) as HDRI scenes")
        return {'FINISHED'}


class HDRIO_OT_refresh_preview(bpy.types.Operator):
    bl_idname = "hdrio.refresh_preview"
    bl_label = "Refresh Preview"
    bl_description = "Update the preview once (useful when Live is off)"

    def execute(self, context):
        request_preview(force=True)
        return {'FINISHED'}


class HDRIO_OT_add_image_light(bpy.types.Operator):
    bl_idname = "hdrio.add_image_light"
    bl_label = "Add Light from Image"
    bl_description = "Pick one or more image files; each becomes a textured light"
    bl_options = {'REGISTER', 'UNDO'}

    directory: StringProperty(subtype='DIR_PATH')
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    filepath: StringProperty(subtype='FILE_PATH')
    filter_image: BoolProperty(default=True, options={'HIDDEN', 'SKIP_SAVE'})
    filter_folder: BoolProperty(default=True, options={'HIDDEN', 'SKIP_SAVE'})
    u: FloatProperty(default=0.5, options={'HIDDEN', 'SKIP_SAVE'})
    v: FloatProperty(default=0.6, options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        import os
        scene = context.scene
        paths = [os.path.join(self.directory, f.name) for f in self.files]
        if not paths and self.filepath:
            paths = [self.filepath]
        added = 0
        for k, path in enumerate(paths):
            try:
                img = bpy.data.images.load(path, check_existing=True)
            except RuntimeError:
                self.report({'WARNING'}, f"Could not load {os.path.basename(path)}")
                continue
            pin = scene.hdrio_pins.add()
            pin.name = os.path.splitext(os.path.basename(path))[0]
            w, h = img.size[0], img.size[1]
            pin.aspect = max(0.1, min(10.0, w / h)) if w and h else 1.0
            pin.image = img
            pin.shape = 'RECT'
            pin.u = min(1.0, self.u + 0.12 * k)
            pin.v = self.v
            move_pin_to(scene, len(scene.hdrio_pins) - 1, 0)
            added += 1
        sync_world_nodes(scene)
        if added:
            self.report({'INFO'}, f"Added {added} textured light(s)")
        return {'FINISHED'} if added else {'CANCELLED'}


class HDRIO_OT_key_pin(bpy.types.Operator):
    bl_idname = "hdrio.key_pin"
    bl_label = "Keyframe Light"
    bl_description = ("Insert keyframes for the light at the current frame. With 'Only Changed', only the "
                      "properties you changed are keyed")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        idx = scene.hdrio_active_pin_index
        if not (0 <= idx < len(scene.hdrio_pins)):
            return {'CANCELLED'}
        pin = scene.hdrio_pins[idx]
        first = pin.get(KEY_BASE) is None
        n = key_light(scene, pin, only_changed=scene.hdrio_key_only_changed)
        if n:
            self.report({'INFO'}, f"Inserted {n} keyframe(s) on '{pin.name}'")
        elif first:
            self.report({'INFO'}, f"Starting values of '{pin.name}' recorded at frame {scene.frame_current}: "
                                  "change something on another frame and key again")
        else:
            self.report({'INFO'}, "Nothing changed: no keyframes inserted")
        return {'FINISHED'}


class HDRIO_OT_unkey_pin(bpy.types.Operator):
    bl_idname = "hdrio.unkey_pin"
    bl_label = "Delete Keyframes at Frame"
    bl_description = "Delete this light's keyframes at the current frame only"

    def execute(self, context):
        scene = context.scene
        idx = scene.hdrio_active_pin_index
        if not (0 <= idx < len(scene.hdrio_pins)):
            return {'CANCELLED'}
        pin = scene.hdrio_pins[idx]
        for prop in ANIM_PROPS:
            try:
                pin.keyframe_delete(data_path=prop)
            except Exception:
                pass
        return {'FINISHED'}


class HDRIO_OT_clear_pin_keys(bpy.types.Operator):
    bl_idname = "hdrio.clear_pin_keys"
    bl_label = "Clear All Keyframes"
    bl_description = "Remove every keyframe of the active light (all frames, all properties)"

    def execute(self, context):
        scene = context.scene
        idx = scene.hdrio_active_pin_index
        if not (0 <= idx < len(scene.hdrio_pins)):
            return {'CANCELLED'}
        n = clear_pin_keys(scene, idx)
        pin = scene.hdrio_pins[idx]
        if pin.get(KEY_BASE) is not None:
            del pin[KEY_BASE]   # start over: the next Key Light records fresh starting values
        sync_world_nodes(scene)
        self.report({'INFO'}, f"Removed {n} animation curve(s) from '{scene.hdrio_pins[idx].name}'")
        return {'FINISHED'}


class HDRIO_UL_preset_list(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        current = index == data.hdrio_scene_current
        row = layout.row(align=True)
        row.prop(item, "name", text="", emboss=False, icon='WORLD' if current else 'SCENE_DATA')
        if current:
            n = len(data.hdrio_pins)
        else:
            d = scene_data(item)
            n = len(d.get("pins", [])) if d else 0
        if item.marker:
            mk = context.scene.timeline_markers.get(item.marker)
            sub = row.row()
            sub.alert = mk is None
            sub.label(text=item.marker if mk else f"{item.marker} (missing)",
                      icon='MARKER_HLT' if mk else 'ERROR')
        sub = row.row()
        sub.active = False
        sub.label(text=f"{n} light{'s' if n != 1 else ''}")


class HDRIO_OT_scene_add(bpy.types.Operator):
    bl_idname = "hdrio.scene_add"
    bl_label = "New HDRI Scene"
    bl_options = {'REGISTER', 'UNDO'}

    empty: BoolProperty(name="Empty", default=False, options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return ("New empty HDRI scene (no lights, default background)" if properties.empty
                else "New HDRI scene starting from a copy of the current setup")

    def execute(self, context):
        scene = context.scene
        store_current_scene(scene)
        if self.empty:
            idx = add_scene_item(scene, f"Scene {len(scene.hdrio_presets) + 1}", empty_setup())
            preset_apply(scene, empty_setup())
        else:
            idx = add_scene_item(scene, f"Scene {len(scene.hdrio_presets) + 1}", preset_capture(scene))
        scene.hdrio_scene_current = idx
        select_scene_item(scene, idx)
        return {'FINISHED'}


class HDRIO_OT_scene_remove(bpy.types.Operator):
    bl_idname = "hdrio.scene_remove"
    bl_label = "Delete HDRI Scene"
    bl_description = "Delete the selected HDRI scene"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return 0 <= context.scene.hdrio_active_preset_index < len(context.scene.hdrio_presets)

    def execute(self, context):
        scene = context.scene
        idx = scene.hdrio_active_preset_index
        cur = scene.hdrio_scene_current
        scene.hdrio_presets.remove(idx)
        nxt = max(0, idx - 1)
        if idx == cur:
            scene.hdrio_scene_current = -1
            if len(scene.hdrio_presets):
                preset_apply(scene, scene_data(scene.hdrio_presets[nxt]) or empty_setup())
                scene.hdrio_scene_current = nxt
        elif idx < cur:
            scene.hdrio_scene_current = cur - 1
        select_scene_item(scene, nxt if len(scene.hdrio_presets) else 0)
        return {'FINISHED'}


class HDRIO_OT_scene_duplicate(bpy.types.Operator):
    bl_idname = "hdrio.scene_duplicate"
    bl_label = "Duplicate HDRI Scene"
    bl_description = "Copy the selected HDRI scene and switch to the copy"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return 0 <= context.scene.hdrio_active_preset_index < len(context.scene.hdrio_presets)

    def execute(self, context):
        scene = context.scene
        store_current_scene(scene)
        src = scene.hdrio_presets[scene.hdrio_active_preset_index]
        idx = add_scene_item(scene, src.name + " copy", scene_data(src) or empty_setup())
        switch_to_scene(scene, idx)
        return {'FINISHED'}


class HDRIO_OT_scene_marker(bpy.types.Operator):
    bl_idname = "hdrio.scene_marker"
    bl_label = "Add Marker for HDRI Scene"
    bl_description = ("Add a timeline marker at the current frame and link the selected HDRI scene to it: "
                      "from that frame on, playback and renders switch to this scene")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return 0 <= context.scene.hdrio_active_preset_index < len(context.scene.hdrio_presets)

    def execute(self, context):
        scene = context.scene
        item = scene.hdrio_presets[scene.hdrio_active_preset_index]
        names = {m.name for m in scene.timeline_markers}
        name, k = item.name, 2
        while name in names:
            name = f"{item.name} {k}"
            k += 1
        mk = scene.timeline_markers.new(name, frame=scene.frame_current)
        item.marker = mk.name
        scene.hdrio_use_markers = True
        self.report({'INFO'}, f"'{item.name}' starts at frame {mk.frame} (marker '{mk.name}')")
        return {'FINISHED'}


class HDRIO_OT_scene_revert(bpy.types.Operator):
    bl_idname = "hdrio.scene_revert"
    bl_label = "Revert HDRI Scene"
    bl_description = "Throw away the changes made since this HDRI scene was last stored (switch or file save)"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return 0 <= context.scene.hdrio_scene_current < len(context.scene.hdrio_presets)

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        scene = context.scene
        data = scene_data(scene.hdrio_presets[scene.hdrio_scene_current])
        if data is None:
            return {'CANCELLED'}
        preset_apply(scene, data)
        return {'FINISHED'}


class HDRIO_OT_export_json(bpy.types.Operator):
    bl_idname = "hdrio.export_json"
    bl_label = "Export Light Setup"
    bl_description = "Save the light setup as a .json file you can import in any other project"

    filepath: StringProperty(subtype='FILE_PATH')
    filter_glob: StringProperty(default="*.json", options={'HIDDEN'})
    which: EnumProperty(name="Export",
                        items=[('CURRENT', "Current Setup", "Only the setup you are editing now"),
                               ('ALL', "All HDRI Scenes", "Every HDRI scene of this file")],
                        default='CURRENT')

    def invoke(self, context, event):
        scene = context.scene
        cur = scene.hdrio_scene_current
        name = scene.hdrio_presets[cur].name if 0 <= cur < len(scene.hdrio_presets) else "hdrio_setup"
        self.filepath = bpy.path.clean_name(name) + ".json"
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        import json
        scene = context.scene
        path = bpy.path.ensure_ext(bpy.path.abspath(self.filepath), ".json")
        store_current_scene(scene)
        cur = scene.hdrio_scene_current
        active = 0   # the scene you are working on: the import opens this one
        if self.which == 'ALL' and len(scene.hdrio_presets):
            scenes = [{"name": s.name, "marker": s.marker, "data": scene_data(s) or empty_setup()}
                      for s in scene.hdrio_presets]
            active = cur if 0 <= cur < len(scenes) else 0
        else:
            name = scene.hdrio_presets[cur].name if 0 <= cur < len(scene.hdrio_presets) else "Setup"
            scenes = [{"name": name, "data": preset_capture(scene)}]
        for s in scenes:
            _absolute_image_paths(s["data"])
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"format": SETUP_FORMAT, "version": list(bl_info["version"]), "active": active,
                           "scenes": scenes}, f, indent=1)
        except OSError as ex:
            self.report({'ERROR'}, f"Could not write {path}: {ex}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Exported {len(scenes)} HDRI scene(s) to {path}")
        return {'FINISHED'}


class HDRIO_OT_import_json(bpy.types.Operator):
    bl_idname = "hdrio.import_json"
    bl_label = "Import Light Setup"
    bl_description = "Add the HDRI scenes of an exported .json file to this file"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: StringProperty(subtype='FILE_PATH')
    filter_glob: StringProperty(default="*.json", options={'HIDDEN'})
    switch: BoolProperty(name="Switch to Imported", default=True,
                         description="Load the (first) imported HDRI scene right away")

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        import json
        import os
        scene = context.scene
        try:
            with open(bpy.path.abspath(self.filepath), encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError) as ex:
            self.report({'ERROR'}, f"Could not read the file: {ex}")
            return {'CANCELLED'}
        if isinstance(doc, dict) and "scenes" in doc:
            scenes = doc["scenes"]
        elif isinstance(doc, dict) and "pins" in doc:   # a bare setup
            scenes = [{"name": os.path.splitext(os.path.basename(self.filepath))[0], "data": doc}]
        else:
            self.report({'ERROR'}, "This is not an HDRI Editor light setup")
            return {'CANCELLED'}
        first = None
        for s in scenes:
            idx = add_scene_item(scene, s.get("name", "Imported"), s.get("data", empty_setup()))
            scene.hdrio_presets[idx].marker = s.get("marker", "") or ""
            first = idx if first is None else first
        if first is None:
            return {'CANCELLED'}
        if self.switch:   # open the scene that was being edited when the file was exported
            active = doc.get("active", 0) if isinstance(doc, dict) else 0
            active = active if isinstance(active, int) and 0 <= active < len(scenes) else 0
            switch_to_scene(scene, first + active)
        missing = [r.get("name") for s in scenes for r in
                   [s.get("data", {}).get("scene", {}).get("hdri_image")]
                   + [p.get("image") for p in s.get("data", {}).get("pins", [])]
                   if r and _image_from_ref(r) is None]
        if missing:
            self.report({'WARNING'}, "Images not found: " + ", ".join(sorted(set(missing))))
        else:
            self.report({'INFO'}, f"Imported {len(scenes)} HDRI scene(s)")
        return {'FINISHED'}


BAKE_SIZES = [('1024', "1K  (1024 x 512)", ""), ('2048', "2K  (2048 x 1024)", ""),
              ('4096', "4K  (4096 x 2048)", ""), ('8192', "8K  (8192 x 4096)", "")]


class HDRIO_OT_bake(bpy.types.Operator):
    bl_idname = "hdrio.bake"
    bl_label = "Bake HDRI"
    bl_description = "Bake the current setup into an equirectangular .exr / .hdr image you can use anywhere"

    filepath: StringProperty(subtype='FILE_PATH')
    filter_glob: StringProperty(default="*.exr;*.hdr", options={'HIDDEN'})
    resolution: EnumProperty(name="Resolution", items=BAKE_SIZES, default='4096')
    file_format: EnumProperty(name="Format",
                              items=[('OPEN_EXR', "OpenEXR (.exr)", "32-bit float, best quality"),
                                     ('HDR', "Radiance (.hdr)", "Widely supported HDR format")],
                              default='OPEN_EXR')
    include_world: BoolProperty(
        name="Include Rotation & Blur", default=True,
        description="Bake the world rotation and blur into the image (exactly what Octane renders)")
    use_as_background: BoolProperty(
        name="Use as Background", default=False,
        description="After baking, switch this setup to Image background with the baked map "
                    "(the lights stay, so turn them off if you want to avoid doubling them)")

    def invoke(self, context, event):
        cur = context.scene.hdrio_scene_current
        presets = context.scene.hdrio_presets
        name = presets[cur].name if 0 <= cur < len(presets) else "hdrio_bake"
        self.filepath = bpy.path.clean_name(name) + ".exr"
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        import os
        import numpy as np
        scene = context.scene
        ext = ".exr" if self.file_format == 'OPEN_EXR' else ".hdr"
        path = bpy.path.abspath(self.filepath)
        path = os.path.splitext(path)[0] + ext if path.lower().endswith((".exr", ".hdr")) else path + ext
        W = int(self.resolution)
        H = W // 2
        sync_world_nodes(scene)   # ramps must exist before they are read
        src = eval_sources(np, scene, preview=False)
        out = np.ones((H, W, 4), dtype=np.float32)
        step = max(1, (1 << 20) // W)   # about a million pixels per chunk
        rot = world_rotation(scene) if self.include_world else None
        wm = context.window_manager
        wm.progress_begin(0, H)
        try:
            for r0 in range(0, H, step):
                r1 = min(H, r0 + step)
                out[r0:r1, :, :3] = evaluate_hdri(np, scene, W, H, r0, r1, src, rot=rot)
                wm.progress_update(r1)
        finally:
            wm.progress_end()
        if self.include_world:
            out[..., :3] = blur_map(np, out[..., :3], scene.hdrio_blur)
        name = os.path.splitext(os.path.basename(path))[0]
        img = bpy.data.images.get(name)
        if img is not None and (tuple(img.size) != (W, H) or not img.is_float or img.source != 'GENERATED'):
            img.name = name + "_old"
            img = None
        if img is None:
            img = bpy.data.images.new(name, W, H, alpha=False, float_buffer=True)
        img.pixels.foreach_set(out.ravel())
        img.filepath_raw = path
        img.file_format = self.file_format
        try:
            img.save()
        except RuntimeError as ex:
            self.report({'ERROR'}, f"Could not save {path}: {ex}")
            return {'CANCELLED'}
        if self.use_as_background:
            scene.hdrio_image = img
            scene.hdrio_bg_mode = 'IMAGE'
        self.report({'INFO'}, f"Baked {W} x {H} HDRI to {path}")
        return {'FINISHED'}


# ---- panels: one collapsible sub-panel per topic --------------------------------
class _HDRIPanel:
    bl_space_type = 'NODE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "HDRI Octane"

    @classmethod
    def poll(cls, context):
        return getattr(context.space_data, "tree_type", "") == 'ShaderNodeTree' and context.scene.world


class _HDRILightPanel(_HDRIPanel):
    bl_parent_id = "HDRIO_PT_light"

    @classmethod
    def poll(cls, context):
        scene = context.scene
        return super().poll(context) and 0 <= scene.hdrio_active_pin_index < len(scene.hdrio_pins)

    @staticmethod
    def pin(context):
        return context.scene.hdrio_pins[context.scene.hdrio_active_pin_index]


class HDRIO_PT_node_panel(_HDRIPanel, bpy.types.Panel):
    bl_label = "HDRI Editor (Octane)"
    bl_idname = "HDRIO_PT_node_panel"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        layout.operator("node.hdrio_modal_editor", text="Open 2D Editor", icon='WINDOW')

        col = layout.column()
        row = col.row(align=True)
        row.prop(scene, "hdrio_show_preview", text="Preview", emboss=False,
                 icon='TRIA_DOWN' if scene.hdrio_show_preview else 'TRIA_RIGHT')
        if scene.hdrio_show_preview:
            if not scene.hdrio_preview_live:
                row.operator("hdrio.refresh_preview", text="", icon='FILE_REFRESH')
            row.prop(scene, "hdrio_preview_live", text="Live", toggle=True)
        if scene.hdrio_show_preview:
            items = _PREVIEW["items"]
            if _PREVIEW["error"]:
                col.label(text="Preview unavailable: " + _PREVIEW["error"], icon='ERROR')
            elif len(items) == 2 and items[0].icon_id and items[1].icon_id:
                # two square slots side by side = full 2:1 map. The first guess comes from the UI scale,
                # then the sidebar draw handler measures the buttons and corrects it (see _fit_icon_scale)
                key = context.region.as_pointer()
                sysprefs = context.preferences.system
                unit_px = 20.0 * (sysprefs.dpi / 72.0) * sysprefs.ui_scale
                guess = max(2.0, min(20.0, (context.region.width / unit_px - 2.0) / 2.0))
                _PREVIEW["guess"][key] = guess
                lo, hi = _scale_limits(guess)
                scale = max(lo, min(hi, _PREVIEW["icon_scale"].get(key, guess)))
                _PREVIEW["drawn_scale"][key] = scale
                _PREVIEW["panel_drawn"][key] = True
                row = col.row(align=True)
                row.template_icon(icon_value=items[0].icon_id, scale=scale)
                row.template_icon(icon_value=items[1].icon_id, scale=scale)
            else:
                col.label(text="Preview loading...")


class HDRIO_PT_scenes(_HDRIPanel, bpy.types.Panel):
    bl_label = "HDRI Scenes"
    bl_parent_id = "HDRIO_PT_node_panel"

    def draw_header(self, context):
        self.layout.label(icon='SCENE_DATA')

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        row = layout.row()
        row.template_list("HDRIO_UL_preset_list", "", scene, "hdrio_presets",
                          scene, "hdrio_active_preset_index", rows=3)
        side = row.column(align=True)
        side.operator("hdrio.scene_add", icon='ADD', text="")
        side.operator("hdrio.scene_remove", icon='REMOVE', text="")
        side.separator()
        side.operator("hdrio.scene_duplicate", icon='DUPLICATE', text="")
        side.operator("hdrio.scene_add", icon='FILE_NEW', text="").empty = True
        row = layout.row(align=True)
        row.operator("hdrio.scene_revert", icon='LOOP_BACK', text="Revert")
        row.operator("hdrio.import_json", icon='IMPORT', text="Import")
        row.operator("hdrio.export_json", icon='EXPORT', text="Export")
        if not len(scene.hdrio_presets):
            layout.label(text="Click + to store this setup as a scene", icon='INFO')
            return
        idx = scene.hdrio_active_preset_index
        if 0 <= idx < len(scene.hdrio_presets):
            box = layout.box()
            box.prop(scene, "hdrio_use_markers")
            sub = box.column()
            sub.active = scene.hdrio_use_markers
            row = sub.row(align=True)
            row.prop_search(scene.hdrio_presets[idx], "marker", scene, "timeline_markers", text="", icon='MARKER_HLT')
            row.operator("hdrio.scene_marker", icon='ADD', text="")


class HDRIO_PT_background(_HDRIPanel, bpy.types.Panel):
    bl_label = "Background"
    bl_parent_id = "HDRIO_PT_node_panel"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        layout.row().prop(scene, "hdrio_bg_mode", expand=True)
        if scene.hdrio_bg_mode == 'IMAGE':
            layout.template_ID(scene, "hdrio_image", open="image.open")
        elif scene.hdrio_bg_mode == 'GRADIENT':
            ramp = find_ramp(scene, "bg")
            if ramp:
                layout.label(text="Bottom (nadir)  →  Top (zenith)")
                layout.template_color_ramp(ramp, "color_ramp", expand=True)
            else:
                layout.operator("hdrio.rebuild", icon='FILE_REFRESH', text="Create Gradient")
        else:
            layout.prop(scene, "hdrio_base_color")
        col = layout.column(align=True)
        col.prop(scene, "hdrio_base_strength")
        col.prop(scene, "hdrio_lights_strength")
        col.prop(scene, "hdrio_strength")
        layout.prop(scene, "hdrio_blur")
        layout.prop(scene, "hdrio_rotation", index=2, text="Rotation")
        layout.prop(scene, "hdrio_show_rotation")


class HDRIO_PT_camera(_HDRIPanel, bpy.types.Panel):
    bl_label = "Camera Visibility"
    bl_parent_id = "HDRIO_PT_node_panel"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        layout.label(text="Light Path > Is Camera Ray")
        layout.prop(scene, "hdrio_cam_mode", expand=True)
        if scene.hdrio_cam_mode == 'COLOR':
            layout.prop(scene, "hdrio_cam_color", text="Camera Sees")
        layout.label(text="Transparent background: Octane kernel > Alpha channel", icon='INFO')


class HDRIO_PT_lights(_HDRIPanel, bpy.types.Panel):
    bl_label = "Lights"
    bl_parent_id = "HDRIO_PT_node_panel"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        row = layout.row()
        row.template_list("HDRIO_UL_pin_list", "", scene, "hdrio_pins", scene, "hdrio_active_pin_index", rows=5)
        col = row.column(align=True)
        col.operator("hdrio.add_pin", icon='ADD', text="")
        col.operator("hdrio.remove_pin", icon='REMOVE', text="")
        col.separator()
        col.operator("hdrio.add_image_light", icon='IMAGE_DATA', text="")
        col.separator()
        col.operator("hdrio.move_pin", icon='TRIA_UP', text="").direction = 'UP'
        col.operator("hdrio.move_pin", icon='TRIA_DOWN', text="").direction = 'DOWN'


class HDRIO_PT_light(_HDRIPanel, bpy.types.Panel):
    bl_label = "Active Light"
    bl_idname = "HDRIO_PT_light"
    bl_parent_id = "HDRIO_PT_node_panel"

    @classmethod
    def poll(cls, context):
        scene = context.scene
        return super().poll(context) and 0 <= scene.hdrio_active_pin_index < len(scene.hdrio_pins)

    def draw_header(self, context):
        pin = context.scene.hdrio_pins[context.scene.hdrio_active_pin_index]
        self.layout.label(text=pin.name, icon='LIGHT_AREA' if pin.shape == 'RECT' else 'LIGHT_POINT')

    def draw(self, context):
        layout = self.layout
        pin = context.scene.hdrio_pins[context.scene.hdrio_active_pin_index]
        layout.prop(pin, "mute", toggle=True, icon='HIDE_ON' if pin.mute else 'HIDE_OFF',
                    text="Muted" if pin.mute else "Mute")
        layout.row().prop(pin, "shape", expand=True)
        layout.prop(pin, "blend_mode", text="Blend")
        col = layout.column(align=True)
        col.prop(pin, "radius", slider=True)
        col.prop(pin, "aspect", slider=True)
        col.prop(pin, "rotation", slider=True)


class HDRIO_PT_light_color(_HDRILightPanel, bpy.types.Panel):
    bl_label = "Color & Brightness"

    def draw(self, context):
        pin = self.pin(context)
        self.layout.prop(pin, "color", text="")
        self.layout.prop(pin, "intensity")


class HDRIO_PT_light_fill(_HDRILightPanel, bpy.types.Panel):
    bl_label = "Fill & Texture"

    def draw(self, context):
        layout = self.layout
        pin = self.pin(context)
        layout.row().prop(pin, "fill", expand=True)
        if pin.fill == 'GRADIENT':
            layout.prop(pin, "gradient_type", text="Direction")
            ramp = find_ramp(context.scene, pin.uid)
            if ramp:
                layout.template_color_ramp(ramp, "color_ramp", expand=True)
                layout.label(text="Ramp alpha fades the light", icon='INFO')
            else:
                layout.operator("hdrio.rebuild", icon='FILE_REFRESH', text="Create Gradient")
        elif pin.fill == 'SCRIM':
            col = layout.column(align=True)
            col.prop(pin, "scrim_x", slider=True)
            col.prop(pin, "scrim_y", slider=True)
            col = layout.column(align=True)
            col.prop(pin, "scrim_size")
            col.prop(pin, "scrim_softness", slider=True)
            col.prop(pin, "scrim_base", slider=True)
            layout.label(text="2D editor: drag the orange dot", icon='INFO')
        layout.label(text="Texture")
        layout.template_ID(pin, "image", open="image.open")


class HDRIO_PT_light_falloff(_HDRILightPanel, bpy.types.Panel):
    bl_label = "Falloff"

    def draw(self, context):
        pin = self.pin(context)
        self.layout.prop(pin, "falloff", slider=True)
        self.layout.prop(pin, "falloff_mode", text="Mode")
        self.layout.prop(pin, "falloff_curve", text="Curve")


class HDRIO_PT_light_transform(_HDRILightPanel, bpy.types.Panel):
    bl_label = "Position"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        pin = self.pin(context)
        col = self.layout.column(align=True)
        col.prop(pin, "azimuth")
        col.prop(pin, "elevation")


class HDRIO_PT_light_anim(_HDRILightPanel, bpy.types.Panel):
    bl_label = "Animation"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        row = layout.row(align=True)
        row.operator("hdrio.key_pin", icon='KEYFRAME_HLT', text="Key Light")
        row.operator("hdrio.unkey_pin", icon='KEYFRAME', text="Unkey Frame")
        layout.prop(context.scene, "hdrio_key_only_changed")
        layout.operator("hdrio.clear_pin_keys", icon='TRASH', text="Clear All Keyframes")


class HDRIO_PT_octane(_HDRIPanel, bpy.types.Panel):
    bl_label = "Octane Map"
    bl_parent_id = "HDRIO_PT_node_panel"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        if not octane_available():
            layout.label(text="The Octane add-on is not enabled", icon='ERROR')
            return
        w, h = _MAP["size"]
        layout.label(text=_MAP["status"] or "Waiting for the first map",
                     icon='CHECKMARK' if _MAP["final"] else 'TIME')
        col = layout.column(align=True)
        col.prop(scene, "hdrio_map_res", text="Final")
        col.prop(scene, "hdrio_map_live_res", text="While Editing")
        if w:
            layout.label(text=f"Current map: {w} x {h}")
        row = layout.row(align=True)
        row.operator("hdrio.refresh_map", icon='FILE_REFRESH', text="Refresh")
        row.operator("hdrio.rebuild", icon='NODETREE', text="Rebuild World")
        layout.operator("hdrio.import_cycles", icon='IMPORT')


class HDRIO_PT_output(_HDRIPanel, bpy.types.Panel):
    bl_label = "Bake & Export"
    bl_parent_id = "HDRIO_PT_node_panel"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        layout.operator("hdrio.bake", icon='RENDER_STILL', text="Bake HDRI Image...")
        row = layout.row(align=True)
        row.operator("hdrio.export_json", icon='EXPORT', text="Export JSON")
        row.operator("hdrio.import_json", icon='IMPORT', text="Import JSON")
        layout.operator("hdrio.rebuild", icon='FILE_REFRESH')


# =============================================================================
#  REGISTER
# =============================================================================
classes = (
    HDRIOPinItem, HDRIOPresetItem, HDRIO_UL_pin_list, HDRIO_UL_preset_list,
    HDRIO_OT_scene_add, HDRIO_OT_scene_remove, HDRIO_OT_scene_duplicate, HDRIO_OT_scene_revert, HDRIO_OT_scene_marker,
    HDRIO_OT_export_json, HDRIO_OT_import_json, HDRIO_OT_bake,
    HDRIO_OT_add_pin, HDRIO_OT_remove_pin, HDRIO_OT_rebuild, HDRIO_OT_refresh_map, HDRIO_OT_import_cycles, HDRIO_OT_color_picker, HDRIO_OT_move_pin,
    HDRIO_OT_refresh_preview, HDRIO_OT_add_image_light, HDRIO_OT_key_pin, HDRIO_OT_unkey_pin,
    HDRIO_OT_clear_pin_keys, HDRIO_OT_modal_editor,
    HDRIO_PT_node_panel, HDRIO_PT_scenes, HDRIO_PT_octane, HDRIO_PT_background, HDRIO_PT_camera,
    HDRIO_PT_lights,
    HDRIO_PT_light, HDRIO_PT_light_color, HDRIO_PT_light_fill, HDRIO_PT_light_falloff,
    HDRIO_PT_light_transform, HDRIO_PT_light_anim, HDRIO_PT_output,
)

_SCENE_PROPS = (
    "hdrio_use_env", "hdrio_bg_mode", "hdrio_image", "hdrio_base_color", "hdrio_strength", "hdrio_base_strength",
    "hdrio_lights_strength", "hdrio_show_preview", "hdrio_preview_live", "hdrio_blur", "hdrio_rotation", "hdrio_canvas_init", "hdrio_cam_mode",
    "hdrio_cam_color", "hdrio_pins", "hdrio_active_pin_index", "hdrio_canvas_x", "hdrio_canvas_y",
    "hdrio_canvas_w", "hdrio_key_only_changed", "hdrio_map_res", "hdrio_map_live_res", "hdrio_presets", "hdrio_active_preset_index", "hdrio_scene_current",
    "hdrio_show_rotation", "hdrio_use_markers",
)

_HANDLERS = (
    ("frame_change_post", _on_frame_change),
    ("render_pre", _on_render_pre),
    ("load_post", _on_load_post),
    ("save_pre", _on_save_pre),
    ("depsgraph_update_post", _on_depsgraph_update),
)


def register():
    _STATE.update(running=False, handle=None, area=None, hover=None)
    for cls in classes:
        bpy.utils.register_class(cls)
    _PREVIEW["pcoll"] = bpy.utils.previews.new()
    _PREVIEW["items"] = [_PREVIEW["pcoll"].new("hdrio_editor_preview_west"),
                         _PREVIEW["pcoll"].new("hdrio_editor_preview_east")]
    _PREVIEW["ui_handle"] = bpy.types.SpaceNodeEditor.draw_handler_add(
        _draw_sidebar_preview, (), 'UI', 'POST_PIXEL')
    for name, fn in _HANDLERS:
        lst = getattr(bpy.app.handlers, name)
        if fn not in lst:
            lst.append(fn)
    S = bpy.types.Scene
    S.hdrio_use_env = BoolProperty(name="Base Image (legacy)", default=False, options={'HIDDEN'})
    S.hdrio_bg_mode = EnumProperty(
        name="Background",
        items=[('COLOR', "Color", "Flat background color"),
               ('GRADIENT', "Gradient", "Vertical gradient from the bottom (nadir) to the top (zenith)"),
               ('IMAGE', "Image", "An HDRI / image as background")],
        default='COLOR', update=on_update)
    S.hdrio_image = PointerProperty(name="HDRI Image", type=bpy.types.Image, update=on_update)
    S.hdrio_base_color = FloatVectorProperty(name="Base Color", subtype='COLOR', default=(0.01, 0.01, 0.01, 1.0),
                                            size=4, min=0.0, max=1.0, update=on_update)
    S.hdrio_strength = FloatProperty(name="Overall Strength", description="Multiplies base image and lights together",
                                    default=1.0, min=0.0, soft_max=10.0, update=on_update)
    S.hdrio_base_strength = FloatProperty(name="Base Strength", description="Strength of the base image / colour only",
                                         default=1.0, min=0.0, soft_max=10.0, update=on_update)
    S.hdrio_lights_strength = FloatProperty(name="Lights Strength", description="Multiplies every light's brightness",
                                           default=1.0, min=0.0, soft_max=10.0, update=on_update)
    S.hdrio_blur = FloatProperty(
        name="Blur", description=("Blurs the whole HDRI (base image and lights) by jittering the lookup direction. "
                                  "Degrees; the result is noisy until enough render samples accumulate"),
        default=0.0, min=0.0, max=90.0, precision=2, update=on_update)
    S.hdrio_rotation = FloatVectorProperty(
        name="Rotation", description="Spin the whole HDRI (base image and lights) around the vertical axis "
                                     "(only Z is used)",
        subtype='EULER', unit='ROTATION', size=3, default=(0.0, 0.0, 0.0), update=on_update)
    S.hdrio_canvas_init = BoolProperty(default=False)
    S.hdrio_show_rotation = BoolProperty(
        name="Show Rotation in Editor", default=True,
        description="Show the HDRI rotation in the 2D editor (Z spin) and in the preview",
        update=_on_show_rotation)
    S.hdrio_use_markers = BoolProperty(
        name="Switch Scenes at Markers", default=True,
        description="During playback and rendering, switch to the HDRI scene linked to the last marker reached")
    S.hdrio_key_only_changed = BoolProperty(
        name="Only Changed", default=True,
        description="Key Light (and auto-key in the 2D editor) only key the properties whose value changed")
    S.hdrio_show_preview = BoolProperty(name="Show Preview", default=True,
                                       update=lambda self, ctx: request_preview(force=True))
    S.hdrio_preview_live = BoolProperty(
        name="Live Preview", description="Update the preview while you edit. Turn off to freeze it "
                                         "(use the refresh button to update it once)",
        default=True, update=lambda self, ctx: request_preview(force=True))
    S.hdrio_cam_mode = EnumProperty(
        name="Camera Sees",
        items=[('VISIBLE', "Same as Lighting", "Camera sees the HDRI (no Light Path mix)"),
               ('COLOR', "Solid Color", "Camera rays see a flat colour; lighting still comes from the HDRI")],
        default='VISIBLE', update=on_update)
    S.hdrio_cam_color = FloatVectorProperty(name="Camera Color", subtype='COLOR', default=(0.0, 0.0, 0.0, 1.0),
                                           size=4, min=0.0, max=1.0, update=on_update)
    S.hdrio_pins = CollectionProperty(type=HDRIOPinItem)
    S.hdrio_active_pin_index = IntProperty(default=0)
    S.hdrio_canvas_x = FloatProperty(default=100.0)
    S.hdrio_canvas_y = FloatProperty(default=100.0)
    S.hdrio_canvas_w = FloatProperty(name="Canvas Size", default=800.0, min=100.0, max=8000.0)
    S.hdrio_map_res = EnumProperty(
        name="Map Resolution", description="Resolution of the HDRI map Octane renders with",
        items=[('1024', "1K  (1024 x 512)", ""), ('2048', "2K  (2048 x 1024)", ""),
               ('4096', "4K  (4096 x 2048)", ""), ('8192', "8K  (8192 x 4096)", "")],
        default='2048', update=lambda self, ctx: request_map(force=True))
    S.hdrio_map_live_res = EnumProperty(
        name="Live Resolution", description="Quick map sent to Octane while you are editing",
        items=[('512', "512 x 256", ""), ('1024', "1024 x 512", ""), ('2048', "2048 x 1024", "")],
        default='1024', update=lambda self, ctx: request_map(force=True))
    S.hdrio_presets = CollectionProperty(type=HDRIOPresetItem)
    S.hdrio_active_preset_index = IntProperty(default=0, update=_on_scene_select)
    S.hdrio_scene_current = IntProperty(default=-1, options={'HIDDEN'})
    request_preview()


def unregister():
    if _STATE["handle"] is not None:
        try:
            bpy.types.SpaceNodeEditor.draw_handler_remove(_STATE["handle"], 'WINDOW')
        except Exception:
            pass
    _STATE.update(running=False, handle=None, area=None, hover=None)
    for name, fn in _HANDLERS:
        lst = getattr(bpy.app.handlers, name)
        if fn in lst:
            lst.remove(fn)
    for fn in (_map_timer,):
        try:
            if bpy.app.timers.is_registered(fn):
                bpy.app.timers.unregister(fn)
        except Exception:
            pass
    _MAP.update(timer=False, dirty=False, key=None, final=False, job=None, status="", size=(0, 0))
    if _PREVIEW["ui_handle"] is not None:
        try:
            bpy.types.SpaceNodeEditor.draw_handler_remove(_PREVIEW["ui_handle"], 'UI')
        except Exception:
            pass
    if _PREVIEW["pcoll"] is not None:
        bpy.utils.previews.remove(_PREVIEW["pcoll"])
    _PREVIEW.update(pcoll=None, items=[], dirty=False, img_cache={}, error="",
                    full=None, gpu_tex=None, tex_dirty=False, overlay_failed=False, ui_handle=None,
                    icon_scale={}, drawn_scale={}, last_meas={}, slot_cache={}, panel_drawn={}, guess={})
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    for name in _SCENE_PROPS:
        if hasattr(bpy.types.Scene, name):
            delattr(bpy.types.Scene, name)


if __name__ == "__main__":
    register()
