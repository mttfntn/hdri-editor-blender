# Octane world section, spliced into the generated add-on by tools/make_octane.py in place of the
# Cycles node builder. @@GRAB name@@ is replaced by that function / constant copied from the base
# (after renaming), so shared helpers are never duplicated by hand. Not importable on its own.
# =============================================================================
#  OCTANE WORLD + LIVE HDRI MAP
# =============================================================================
# Octane does not run Blender's shader nodes, so the add-on renders the HDRI map itself (the same numpy
# maths as the preview and the bake, see evaluate_hdri) into a float image that the Octane world uses:
#     Spherical projection -> RGB image (the map) -> Texture environment -> World Output (Environment)
# While you edit, a fast low-resolution map is sent; once nothing changes for a moment the final
# resolution is computed in small slices (Blender never freezes) and sent once.
@@GRAB _new@@


@@GRAB _frame@@


FRAME_COLORS = {"out": (0.30, 0.18, 0.38), "ramps": (0.15, 0.32, 0.20)}
OCT_PREFIX = "HDRIO_Oct"
MAP_IMAGE = "HDRI Editor for Octane map"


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


@@GRAB ramp_snapshot@@


@@GRAB ramp_restore@@


@@GRAB RAMP_DEFAULTS@@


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
    """The ColorRamp node for `key`, created in the World tree's gradients frame when missing."""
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


@@GRAB light_uv_scale@@


@@GRAB scrim_range@@


@@GRAB _dir_to_uv@@


@@GRAB scrim_point@@


@@GRAB scrim_offset_from_uv@@


# ---- Octane world graph --------------------------------------------------------
def map_image():
    """The float image Octane renders with (created at 1024 x 512 when missing)."""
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
    fr = _frame(tree, OCT_PREFIX + "Frame", "HDRI Editor for Octane", FRAME_COLORS["out"], label_size=24)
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
    """Octane version of the sync: keep ramps in step, (re)build the Octane world graph when
    missing or when the camera mode changes, push Power / camera colour, then request a map."""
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
    """Ask for a new map soon (coalesced); force=True also discards the last map's key."""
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
    """Map pipeline timer. After a change: a quick live-resolution map at once; after MAP_SETTLE
    seconds without changes: the final map in MAP_BUDGET-second slices, then one upload."""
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
        print("HDRI Editor for Octane: map update failed:", ex)
    _MAP["timer"] = False
    return None


