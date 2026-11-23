# SPDX-License-Identifier: GPL-3.0-or-later
"""HDRI Editor: paint studio lighting on a 2D equirectangular map and see it live in Blender's World.

Adds an "HDRI Editor" tab to the Shader Editor sidebar (World). How the pieces fit together:

1. Data: every light is an ``HDRIPinItem`` in ``scene.hdri_pins``; background, strengths, rotation,
   camera visibility are ``scene.hdri_*`` properties. HDRI scenes (``scene.hdri_presets``) store whole
   setups as JSON (``preset_capture`` / ``preset_apply``) and can switch at timeline markers.
2. World nodes: ``sync_world_nodes`` keeps the World node tree in step with that data. ``_rebuild``
   builds one framed node network per light (only when the structure changes); ``_update_values``
   pushes the values on every edit and frame change.
3. Software renderer: ``evaluate_hdri`` repeats the same maths in numpy. It drives the sidebar preview
   (``render_preview``), the EXR/HDR bake and, in the Octane version, the map Octane renders with.
4. UI: the modal 2D editor (``HDRI_OT_modal_editor`` + ``_draw_callback``), the sidebar panels, and a
   gapless preview drawn over two placeholder icons (``_draw_sidebar_preview``).

The Octane version (hdri_editor_octane) is generated from this file by tools/make_octane.py:
edit this file, then regenerate; never edit the generated one by hand.
"""

import math
import os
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

def addon_version():
    """Version string from blender_manifest.toml next to this file (the single source of truth)."""
    import tomllib
    try:
        with open(os.path.join(os.path.dirname(__file__), "blender_manifest.toml"), "rb") as f:
            return str(tomllib.load(f).get("version", ""))
    except (OSError, ValueError):
        return ""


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
    if not scene.hdri_show_rotation:
        return 0.0
    return (-scene.hdri_rotation[2] / TAU) % 1.0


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
#  WORLD NODE SYNC
# =============================================================================
def _new(tree, idname, name, loc, parent=None, **props):
    """Create a node with a name, location, parent frame (set first) and attribute values."""
    node = tree.nodes.new(idname)
    node.name = name
    if parent is not None:
        node.parent = parent   # every frame sits at (0, 0), so relative == absolute location
    node.location = loc
    for key, val in props.items():
        setattr(node, key, val)
    return node


def _math(tree, op, name, loc, parent=None):
    return _new(tree, 'ShaderNodeMath', name, loc, parent, operation=op)


def _vmath(tree, op, name, loc, parent=None):
    return _new(tree, 'ShaderNodeVectorMath', name, loc, parent, operation=op)


def _map_range(tree, name, loc, parent=None):
    node = _new(tree, 'ShaderNodeMapRange', name, loc, parent)
    node.clamp = True
    return node


def _frame(tree, name, label, color, parent=None, label_size=20):
    """Create a coloured, auto-shrinking NodeFrame at (0, 0) (so child locations stay absolute)."""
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


# ---- node graph layout --------------------------------------------------------
NODE_COL = 260.0      # horizontal grid step
NODE_ROW = 340.0      # vertical grid step (fits Map Range / unlinked vector inputs without overlap)
LIGHT_GAP = 320.0     # empty space between two light frames
SECTION_GAP = 140.0   # extra space between the sections inside a light frame
LIGHTS_X = -1300.0    # left edge of the light column
DIR_X = -3600.0       # left edge of the direction section

FRAME_COLORS = {
    "dir": (0.16, 0.24, 0.40), "base": (0.15, 0.32, 0.20), "light": (0.36, 0.27, 0.12),
    "muted": (0.22, 0.22, 0.22), "out": (0.30, 0.18, 0.38),
    "mask": (0.30, 0.24, 0.14), "tex": (0.18, 0.26, 0.30), "color": (0.32, 0.20, 0.16),
    "blend": (0.24, 0.24, 0.30),
}


def _uv_rows(pin):
    """Rows of the Texture / Gradient / Scrim section: 2 for the light's own UVs, +1 for gradient or scrim."""
    return (2 if (pin.image or pin.fill != 'SOLID') else 0) + (1 if pin.fill != 'SOLID' else 0)


def _light_rows(pin):
    """Grid rows used by one light frame: 3 for the mask, the texture/gradient rows, 2 for the colour."""
    return 3 + _uv_rows(pin) + 2


# ---- color ramps (gradients) ---------------------------------------------------
# Ramps live in the world tree (so Blender's own gradient widget edits them directly). A rebuild keeps
# them: each ramp node carries a key ("bg" or the light's uid) and is restored after the tree is rebuilt.
_PENDING_RAMPS = {}   # key -> snapshot, applied on the next rebuild (used by scenes / JSON import)


def ramp_snapshot(node):
    """ColorRamp of a node as plain data (interpolation, colour mode, stops) for storing in setups."""
    cr = node.color_ramp
    return {"interp": cr.interpolation, "mode": cr.color_mode,
            "stops": [[float(e.position), [float(c) for c in e.color]] for e in cr.elements]}


def ramp_restore(node, snap):
    """Rebuild a node's ColorRamp from ramp_snapshot() data (missing data -> black to white)."""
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


def _ramp_node(tree, name, key, loc, parent, saved, default):
    """ColorRamp node keyed by `key` ('bg' or a light's uid), restored from `saved` or a default."""
    node = _new(tree, 'ShaderNodeValToRGB', name, loc, parent)
    node["hdri_key"] = key
    ramp_restore(node, saved.get(key) or RAMP_DEFAULTS[default])
    return node


def find_ramp(scene, key):
    """The world ColorRamp node of the background ("bg") or of a light (its uid)."""
    world = scene.world
    if world is None or not world.use_nodes or world.node_tree is None:
        return None
    for n in world.node_tree.nodes:
        if n.bl_idname == 'ShaderNodeValToRGB' and n.get("hdri_key") == key:
            return n
    return None


def _light_label(pin, i):
    return f"Light {i + 1}: {pin.name}" + ("  (muted)" if pin.mute else "")


def _rebuild(scene, tree):
    """Rebuild node structure (only when lights are added/removed or shape / base / camera mode changes).
    Layout, left to right: Direction | Base + one frame per light (stacked in chain order) | Output."""
    old_img = None
    saved = {}
    for n in tree.nodes:
        if n.bl_idname == 'ShaderNodeTexEnvironment' and n.image:
            old_img = n.image
        elif n.bl_idname == 'ShaderNodeValToRGB' and n.get("hdri_key"):
            saved[n["hdri_key"]] = ramp_snapshot(n)
    saved.update(_PENDING_RAMPS)
    _PENDING_RAMPS.clear()
    tree.nodes.clear()
    link = tree.links.new
    C, R = NODE_COL, NODE_ROW

    # ---- direction: world rotation (3 axes) -> optional blur jitter -> normalise
    fdir = _frame(tree, "HDRI_F_Dir", "Direction: Rotation & Blur", FRAME_COLORS["dir"])
    dx = DIR_X
    texco = _new(tree, 'ShaderNodeTexCoord', "HDRI_TexCoord", (dx, 0), fdir)
    mapping = _new(tree, 'ShaderNodeMapping', "HDRI_Map", (dx + C, 0), fdir, vector_type='TEXTURE')
    link(texco.outputs['Object'], mapping.inputs[0])
    noise = _new(tree, 'ShaderNodeTexWhiteNoise', "HDRI_Noise", (dx + 2 * C, -R), fdir, noise_dimensions='3D')
    link(mapping.outputs[0], noise.inputs['Vector'])
    nsub = _vmath(tree, 'SUBTRACT', "HDRI_NSub", (dx + 3 * C, -R), fdir)
    nsub.inputs[1].default_value = (0.5, 0.5, 0.5)
    link(noise.outputs['Color'], nsub.inputs[0])
    nscl = _vmath(tree, 'SCALE', "HDRI_NScale", (dx + 4 * C, -R), fdir)
    link(nsub.outputs[0], nscl.inputs[0])
    nadd = _vmath(tree, 'ADD', "HDRI_NAdd", (dx + 5 * C, 0), fdir)
    link(mapping.outputs[0], nadd.inputs[0])
    link(nscl.outputs[0], nadd.inputs[1])
    norm = _vmath(tree, 'NORMALIZE', "HDRI_Norm", (dx + 6 * C, 0), fdir)
    link(nadd.outputs[0], norm.inputs[0])

    # ---- base image / colour, with its own strength (independent from the lights)
    mode = scene.hdri_bg_mode
    fbase = _frame(tree, "HDRI_F_Base", {'IMAGE': "Base Image", 'GRADIENT': "Base Gradient"}.get(mode, "Base Color"),
                   FRAME_COLORS["base"])
    lx = LIGHTS_X
    bx = lx + (3 * C if mode == 'GRADIENT' else 0)   # x of the base colour node
    if mode == 'IMAGE':
        base = _new(tree, 'ShaderNodeTexEnvironment', "HDRI_Env", (lx, 0), fbase)
        link(norm.outputs[0], base.inputs['Vector'])
        if scene.hdri_image is None and old_img is not None:
            scene.hdri_image = old_img  # guarded by _SYNCING, no recursion
    elif mode == 'GRADIENT':
        # vertical gradient: elevation of the direction -> 0 at the bottom (nadir), 1 at the top (zenith)
        gsep = _new(tree, 'ShaderNodeSeparateXYZ', "HDRI_BGSep", (lx, 0), fbase)
        link(norm.outputs[0], gsep.inputs[0])
        gasin = _math(tree, 'ARCSINE', "HDRI_BGAsin", (lx + C, 0), fbase)
        link(gsep.outputs[2], gasin.inputs[0])
        gv = _math(tree, 'MULTIPLY_ADD', "HDRI_BGv", (lx + 2 * C, 0), fbase)
        gv.inputs[1].default_value = 1.0 / math.pi
        gv.inputs[2].default_value = 0.5
        link(gasin.outputs[0], gv.inputs[0])
        base = _ramp_node(tree, "HDRI_BGRamp", "bg", (bx, 0), fbase, saved, "bg")
        link(gv.outputs[0], base.inputs[0])
    else:
        base = _new(tree, 'ShaderNodeRGB', "HDRI_Base", (lx, 0), fbase)
    base_str = _new(tree, 'ShaderNodeMixRGB', "HDRI_BaseStr", (bx + 1.5 * C, 0), fbase, blend_type='MULTIPLY')
    base_str.inputs[0].default_value = 1.0
    link(base.outputs[0], base_str.inputs[1])

    prev = base_str
    top = -1.5 * R   # top of the first light frame
    # z-order: the FIRST light in the list is on top, so the chain starts from the last (bottom) light
    for i in reversed(range(len(scene.hdri_pins))):
        pin = scene.hdri_pins[i]
        p = f"HDRI_P{i}_"
        y = top
        rows = _light_rows(pin)

        def X(col):
            return lx + col * C

        crow = 3 + _uv_rows(pin)   # first row of the colour section

        def Y(row, crow=crow):
            gaps = (row >= 3) + (crow > 3 and row >= crow)
            return y - row * R - gaps * SECTION_GAP

        flight = _frame(tree, p + "frame", _light_label(pin, i),
                        FRAME_COLORS["muted" if pin.mute else "light"], label_size=24)
        fmask = _frame(tree, p + "f_mask", "Shape Mask", FRAME_COLORS["mask"], flight, 16)
        fcol = _frame(tree, p + "f_color", "Color & Brightness", FRAME_COLORS["color"], flight, 16)
        fblend = _frame(tree, p + "f_blend", "Blend", FRAME_COLORS["blend"], flight, 16)

        # light frame: dot products with centre / east / north of the light
        dotc = _vmath(tree, 'DOT_PRODUCT', p + "dotc", (X(0), Y(0)), fmask)
        dote = _vmath(tree, 'DOT_PRODUCT', p + "dote", (X(0), Y(1)), fmask)
        dotn = _vmath(tree, 'DOT_PRODUCT', p + "dotn", (X(0), Y(2)), fmask)
        for d in (dotc, dote, dotn):
            link(norm.outputs[0], d.inputs[0])

        if pin.shape == 'CIRCLE':
            # elliptical angular distance from the centre (aspect = 1 -> true circle)
            ang = _math(tree, 'ARCCOSINE', p + "ang", (X(1), Y(0)), fmask)
            link(dotc.outputs['Value'], ang.inputs[0])
            xs = _math(tree, 'DIVIDE', p + "xs", (X(1), Y(1)), fmask)
            link(dote.outputs['Value'], xs.inputs[0])
            comb1 = _new(tree, 'ShaderNodeCombineXYZ', p + "comb1", (X(2), Y(1)), fmask)
            link(xs.outputs[0], comb1.inputs[0])
            link(dotn.outputs['Value'], comb1.inputs[1])
            comb0 = _new(tree, 'ShaderNodeCombineXYZ', p + "comb0", (X(2), Y(2)), fmask)
            link(dote.outputs['Value'], comb0.inputs[0])
            link(dotn.outputs['Value'], comb0.inputs[1])
            len1 = _vmath(tree, 'LENGTH', p + "len1", (X(3), Y(1)), fmask)
            link(comb1.outputs[0], len1.inputs[0])
            len0 = _vmath(tree, 'LENGTH', p + "len0", (X(3), Y(2)), fmask)
            link(comb0.outputs[0], len0.inputs[0])
            den = _math(tree, 'MAXIMUM', p + "den", (X(4), Y(2)), fmask)
            link(len0.outputs['Value'], den.inputs[0])
            den.inputs[1].default_value = 1e-6
            ratio = _math(tree, 'DIVIDE', p + "ratio", (X(5), Y(1)), fmask)
            link(len1.outputs['Value'], ratio.inputs[0])
            link(den.outputs[0], ratio.inputs[1])
            ell = _math(tree, 'MULTIPLY', p + "ell", (X(6), Y(0)), fmask)
            link(ang.outputs[0], ell.inputs[0])
            link(ratio.outputs[0], ell.inputs[1])
            mr = _map_range(tree, p + "mr", (X(7), Y(0)), fmask)
            link(ell.outputs[0], mr.inputs[0])
            mask = mr.outputs[0]
        else:
            # flat rectangular panel seen from the centre of the sphere (true projection, straight edges)
            abs_e = _math(tree, 'ABSOLUTE', p + "abse", (X(1), Y(1)), fmask)
            link(dote.outputs['Value'], abs_e.inputs[0])
            abs_n = _math(tree, 'ABSOLUTE', p + "absn", (X(1), Y(2)), fmask)
            link(dotn.outputs['Value'], abs_n.inputs[0])
            a_w = _math(tree, 'ARCTAN2', p + "aw", (X(2), Y(1)), fmask)
            link(abs_e.outputs[0], a_w.inputs[0])
            link(dotc.outputs['Value'], a_w.inputs[1])
            a_h = _math(tree, 'ARCTAN2', p + "ah", (X(2), Y(2)), fmask)
            link(abs_n.outputs[0], a_h.inputs[0])
            link(dotc.outputs['Value'], a_h.inputs[1])
            mr_w = _map_range(tree, p + "mrw", (X(3), Y(1)), fmask)
            link(a_w.outputs[0], mr_w.inputs[0])
            mr_h = _map_range(tree, p + "mrh", (X(3), Y(2)), fmask)
            link(a_h.outputs[0], mr_h.inputs[0])
            both = _math(tree, 'MINIMUM', p + "min", (X(4), Y(1)), fmask)
            link(mr_w.outputs[0], both.inputs[0])
            link(mr_h.outputs[0], both.inputs[1])
            mask = both.outputs[0]

        # light UVs (0..1 across the light, equidistant for circles, flat for rectangles): used by the
        # optional texture and by the gradient / scrim fill
        tex = grad = None
        if pin.image or pin.fill != 'SOLID':
            ftex = _frame(tree, p + "f_tex", "Texture / Gradient / Scrim", FRAME_COLORS["tex"], flight, 16)
            if pin.shape == 'CIRCLE':
                tk = _math(tree, 'DIVIDE', p + "tk", (X(1), Y(3)), ftex)
                link(ang.outputs[0], tk.inputs[0])
                link(den.outputs[0], tk.inputs[1])
                tx = _math(tree, 'MULTIPLY', p + "tx", (X(2), Y(3)), ftex)
                link(dote.outputs['Value'], tx.inputs[0])
                link(tk.outputs[0], tx.inputs[1])
                ty = _math(tree, 'MULTIPLY', p + "ty", (X(2), Y(4)), ftex)
                link(dotn.outputs['Value'], ty.inputs[0])
                link(tk.outputs[0], ty.inputs[1])
            else:
                tz = _math(tree, 'MAXIMUM', p + "tz", (X(1), Y(3)), ftex)
                link(dotc.outputs['Value'], tz.inputs[0])
                tz.inputs[1].default_value = 1e-3
                tx = _math(tree, 'DIVIDE', p + "tx", (X(2), Y(3)), ftex)
                link(dote.outputs['Value'], tx.inputs[0])
                link(tz.outputs[0], tx.inputs[1])
                ty = _math(tree, 'DIVIDE', p + "ty", (X(2), Y(4)), ftex)
                link(dotn.outputs['Value'], ty.inputs[0])
                link(tz.outputs[0], ty.inputs[1])
            tu = _math(tree, 'MULTIPLY_ADD', p + "tu", (X(3), Y(3)), ftex)
            tu.inputs[2].default_value = 0.5
            link(tx.outputs[0], tu.inputs[0])
            tv = _math(tree, 'MULTIPLY_ADD', p + "tv", (X(3), Y(4)), ftex)
            tv.inputs[2].default_value = 0.5
            link(ty.outputs[0], tv.inputs[0])
            tuv = _new(tree, 'ShaderNodeCombineXYZ', p + "tuv", (X(4), Y(3)), ftex)
            link(tu.outputs[0], tuv.inputs[0])
            link(tv.outputs[0], tuv.inputs[1])
            if pin.image:
                tex = _new(tree, 'ShaderNodeTexImage', p + "tex", (X(5), Y(3)), ftex,
                           extension='EXTEND', interpolation='Linear')
                link(tuv.outputs[0], tex.inputs['Vector'])
                talpha = _math(tree, 'MULTIPLY', p + "ta", (X(6.3), Y(3)), ftex)   # texture alpha shapes the light
                link(mask, talpha.inputs[0])
                link(tex.outputs['Alpha'], talpha.inputs[1])
                mask = talpha.outputs[0]
            if pin.fill == 'GRADIENT':
                # gradient position: across (U), along (V) or out from the centre (radial)
                if pin.gradient_type == 'RADIAL':
                    gsub = _vmath(tree, 'SUBTRACT', p + "gsub", (X(1), Y(5)), ftex)
                    gsub.inputs[1].default_value = (0.5, 0.5, 0.0)
                    link(tuv.outputs[0], gsub.inputs[0])
                    glen = _vmath(tree, 'LENGTH', p + "glen", (X(2), Y(5)), ftex)
                    link(gsub.outputs[0], glen.inputs[0])
                    gmul = _math(tree, 'MULTIPLY', p + "gmul", (X(3), Y(5)), ftex)
                    gmul.inputs[1].default_value = 2.0
                    link(glen.outputs['Value'], gmul.inputs[0])
                    gpos = gmul.outputs[0]
                elif pin.gradient_type == 'VERTICAL':
                    gpos = tv.outputs[0]
                else:
                    gpos = tu.outputs[0]
                grad = _ramp_node(tree, p + "ramp", pin.uid, (X(4), Y(5)), ftex, saved, "light")
                link(gpos, grad.inputs[0])
                galpha = _math(tree, 'MULTIPLY', p + "ga", (X(6.3), Y(5)), ftex)   # gradient alpha shapes it too
                link(mask, galpha.inputs[0])
                link(grad.outputs['Alpha'], galpha.inputs[1])
                mask = galpha.outputs[0]
            elif pin.fill == 'SCRIM':
                # scrim: soft hotspot centred on the offset point; the light's area still cuts it off.
                # distance in units of the light's half-height (u corrected by the aspect -> round hotspot)
                ssub = _vmath(tree, 'SUBTRACT', p + "ssub", (X(1), Y(5)), ftex)
                link(tuv.outputs[0], ssub.inputs[0])
                smul = _vmath(tree, 'MULTIPLY', p + "smul", (X(2), Y(5)), ftex)
                link(ssub.outputs[0], smul.inputs[0])
                slen = _vmath(tree, 'LENGTH', p + "slen", (X(3), Y(5)), ftex)
                link(smul.outputs[0], slen.inputs[0])
                smr = _map_range(tree, p + "smr", (X(4.5), Y(5)), ftex)
                link(slen.outputs['Value'], smr.inputs[0])
                sm = _math(tree, 'MULTIPLY', p + "ss", (X(6.3), Y(5)), ftex)
                link(mask, sm.inputs[0])
                link(smr.outputs[0], sm.inputs[1])
                mask = sm.outputs[0]

        # mute switch (1 = on, 0 = muted)
        en = _math(tree, 'MULTIPLY', p + "en", (X(8.5), Y(0)), fblend)
        link(mask, en.inputs[0])
        mask = en.outputs[0]

        # light colour and brightness (tinted by the texture and the gradient colours)
        col = _new(tree, 'ShaderNodeRGB', p + "col", (X(0), Y(crow)), fcol)
        src = col.outputs[0]
        if tex:
            tcol = _new(tree, 'ShaderNodeMixRGB', p + "tcol", (X(1), Y(crow)), fcol, blend_type='MULTIPLY')
            tcol.inputs[0].default_value = 1.0
            link(tex.outputs['Color'], tcol.inputs[1])
            link(src, tcol.inputs[2])
            src = tcol.outputs[0]
        if grad:
            gcol = _new(tree, 'ShaderNodeMixRGB', p + "gcol", (X(2), Y(crow)), fcol, blend_type='MULTIPLY')
            gcol.inputs[0].default_value = 1.0
            link(grad.outputs['Color'], gcol.inputs[1])
            link(src, gcol.inputs[2])
            src = gcol.outputs[0]
        bri = _new(tree, 'ShaderNodeMixRGB', p + "bri", (X(3), Y(crow)), fcol, blend_type='MULTIPLY')
        bri.inputs[0].default_value = 1.0
        link(src, bri.inputs[1])

        # "Light" mode: dark colours ABSORB light. absorb amount = 1 - max(r, g, b) of the colour,
        # so a black light removes light under it, a white one removes nothing (and just adds).
        asep = _new(tree, 'ShaderNodeSeparateXYZ', p + "asep", (X(1), Y(crow + 1)), fcol)
        link(src, asep.inputs[0])
        mx1 = _math(tree, 'MAXIMUM', p + "amx1", (X(2), Y(crow + 1)), fcol)
        link(asep.outputs[0], mx1.inputs[0])
        link(asep.outputs[1], mx1.inputs[1])
        mx2 = _math(tree, 'MAXIMUM', p + "amx2", (X(3), Y(crow + 1)), fcol)
        link(mx1.outputs[0], mx2.inputs[0])
        link(asep.outputs[2], mx2.inputs[1])
        inv = _math(tree, 'MULTIPLY_ADD', p + "ainv", (X(4), Y(crow + 1)), fcol)
        inv.use_clamp = True
        inv.inputs[1].default_value = -1.0
        inv.inputs[2].default_value = 1.0
        link(mx2.outputs[0], inv.inputs[0])
        amode = _math(tree, 'MULTIPLY', p + "amode", (X(5), Y(crow + 1)), fcol)   # 1 in Light mode, 0 otherwise
        link(inv.outputs[0], amode.inputs[0])

        amask = _math(tree, 'MULTIPLY', p + "amask", (X(8.5), Y(1)), fblend)
        link(mask, amask.inputs[0])
        link(amode.outputs[0], amask.inputs[1])
        absorb = _new(tree, 'ShaderNodeMixRGB', p + "abs", (X(9.5), Y(0)), fblend, blend_type='MULTIPLY')
        absorb.inputs[2].default_value = (0.0, 0.0, 0.0, 1.0)
        link(amask.outputs[0], absorb.inputs[0])
        link(prev.outputs[0], absorb.inputs[1])

        comb = _new(tree, 'ShaderNodeMixRGB', p + "mix", (X(10.5), Y(0)), fblend, blend_type='ADD')
        link(mask, comb.inputs[0])
        link(absorb.outputs[0], comb.inputs[1])
        link(bri.outputs[0], comb.inputs[2])
        prev = comb
        top = Y(rows) - LIGHT_GAP

    # ---- output (next to the end of the light chain)
    fout = _frame(tree, "HDRI_F_Out", "World Output", FRAME_COLORS["out"])
    ox = lx + 12 * C
    oy = prev.location[1] if prev is not base_str else 0.0
    bg = _new(tree, 'ShaderNodeBackground', "HDRI_BG", (ox, oy), fout)
    out = _new(tree, 'ShaderNodeOutputWorld', "HDRI_Out", (ox + 2 * C, oy), fout)
    if scene.hdri_cam_mode == 'COLOR':
        # Light Path > Is Camera Ray drives a Mix Shader: camera sees a flat colour, everything else sees the HDRI
        lp = _new(tree, 'ShaderNodeLightPath', "HDRI_LightPath", (ox, oy + 1.6 * R), fout)
        cam_bg = _new(tree, 'ShaderNodeBackground', "HDRI_CamBG", (ox, oy - 0.7 * R), fout)
        mix = _new(tree, 'ShaderNodeMixShader', "HDRI_CamMix", (ox + C, oy), fout)
        link(lp.outputs['Is Camera Ray'], mix.inputs[0])
        link(bg.outputs[0], mix.inputs[1])
        link(cam_bg.outputs[0], mix.inputs[2])
        link(mix.outputs[0], out.inputs[0])
    else:
        link(bg.outputs[0], out.inputs[0])

    link(prev.outputs[0], bg.inputs['Color'])


def _set_falloff_range(mr, outer, inner, gap, curve):
    """Map Range: value == outer -> 0, value == inner -> 1 (inner < outer), clamped."""
    inner = min(inner, outer - gap)
    mr.inputs[1].default_value = outer
    mr.inputs[2].default_value = inner
    mr.inputs[3].default_value = 0.0
    mr.inputs[4].default_value = 1.0
    interp = CURVE_TO_INTERP.get(curve, 'LINEAR')
    if mr.interpolation_type != interp:
        mr.interpolation_type = interp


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


def _update_values(scene, tree):
    """Cheap in-place update of all node values (runs while dragging / on every frame change)."""
    nodes = tree.nodes
    bg = nodes.get("HDRI_BG")
    if bg:
        bg.inputs[1].default_value = scene.hdri_strength
    cam = nodes.get("HDRI_CamBG")
    if cam:
        cam.inputs[0].default_value = tuple(scene.hdri_cam_color)
    m = nodes.get("HDRI_Map")
    if m:
        m.inputs[2].default_value = (0.0, 0.0, scene.hdri_rotation[2])   # spin only (no tilt)
    n = nodes.get("HDRI_NScale")
    if n:
        n.inputs[3].default_value = 2.0 * math.radians(scene.hdri_blur)
    env = nodes.get("HDRI_Env")
    if env and env.image != scene.hdri_image:
        env.image = scene.hdri_image
    base = nodes.get("HDRI_Base")
    if base:
        base.outputs[0].default_value = tuple(scene.hdri_base_color)
    bs = nodes.get("HDRI_BaseStr")
    if bs:
        k = scene.hdri_base_strength
        bs.inputs[2].default_value = (k, k, k, 1.0)

    for i, pin in enumerate(scene.hdri_pins):
        p = f"HDRI_P{i}_"
        k = pin.intensity * scene.hdri_lights_strength
        fr = nodes.get(p + "frame")
        if fr:
            label = _light_label(pin, i)
            if fr.label != label:
                fr.label = label
                fr.color = FRAME_COLORS["muted" if pin.mute else "light"]
        n = nodes.get(p + "col")
        if n:
            n.outputs[0].default_value = (pin.color[0], pin.color[1], pin.color[2], 1.0)
        n = nodes.get(p + "bri")
        if n:
            n.inputs[2].default_value = (k, k, k, 1.0)
        n = nodes.get(p + "en")
        if n:
            n.inputs[1].default_value = 0.0 if pin.mute else 1.0
        tex = nodes.get(p + "tex")
        if tex and tex.image != pin.image:
            tex.image = pin.image
        mul_u, mul_v = light_uv_scale(pin)
        n = nodes.get(p + "tu")
        if n:
            n.inputs[1].default_value = mul_u
        n = nodes.get(p + "tv")
        if n:
            n.inputs[1].default_value = mul_v
        n = nodes.get(p + "ssub")
        if n:
            n.inputs[1].default_value = (0.5 + 0.5 * pin.scrim_x, 0.5 + 0.5 * pin.scrim_y, 0.0)
        n = nodes.get(p + "smul")
        if n:
            n.inputs[1].default_value = (2.0 * pin.aspect, 2.0, 0.0)
        n = nodes.get(p + "smr")
        if n:
            outer, inner = scrim_range(pin)
            n.inputs[1].default_value = outer
            n.inputs[2].default_value = inner
            n.inputs[3].default_value = pin.scrim_base
            n.inputs[4].default_value = 1.0
            interp = CURVE_TO_INTERP.get(pin.falloff_curve, 'LINEAR')
            if n.interpolation_type != interp:
                n.interpolation_type = interp
        n = nodes.get(p + "amode")
        if n:
            n.inputs[1].default_value = 1.0 if pin.blend_mode == 'LIGHT' else 0.0
        n = nodes.get(p + "mix")
        mode_type = 'ADD' if pin.blend_mode == 'LIGHT' else pin.blend_mode
        if n and n.blend_type != mode_type:
            n.blend_type = mode_type

        _, _, c, e, nn = pin_frame(pin)
        for suffix, vec in (("dotc", c), ("dote", e), ("dotn", nn)):
            n = nodes.get(p + suffix)
            if n:
                n.inputs[1].default_value = vec
        inner_s, outer_s = falloff_scales(pin)

        if pin.shape == 'CIRCLE':
            n = nodes.get(p + "xs")
            if n:
                n.inputs[1].default_value = pin.aspect
            mr = nodes.get(p + "mr")
            if mr:
                r = pin.radius
                _set_falloff_range(mr, math.radians(min(180.0, r * outer_s)),
                                   math.radians(r * inner_s), 1e-4, pin.falloff_curve)
        else:
            hw = pin.radius * pin.aspect
            hh = pin.radius
            lim = MAX_RECT_ANGLE
            mr = nodes.get(p + "mrw")
            if mr:
                _set_falloff_range(mr, math.radians(min(lim, hw * outer_s)),
                                   math.radians(min(lim, hw * inner_s)), 1e-4, pin.falloff_curve)
            mr = nodes.get(p + "mrh")
            if mr:
                _set_falloff_range(mr, math.radians(min(lim, hh * outer_s)),
                                   math.radians(min(lim, hh * inner_s)), 1e-4, pin.falloff_curve)


def sync_world_nodes(scene, force=False):
    """Bring the World node tree in step with the add-on's data. Rebuilds the node network only
    when its structure changes (signature of background mode, camera mode, light shapes, fills,
    textures, uids), then always pushes the current values. Re-entrant calls are ignored."""
    global _SYNCING
    request_preview()
    if _SYNCING or scene is None:
        return
    world = scene.world
    if world is None:
        return
    _SYNCING = True
    try:
        if not world.use_nodes:
            world.use_nodes = True
        tree = world.node_tree
        if scene.hdri_use_env:   # files from v7 and older: the old "Base Image" checkbox
            scene.hdri_use_env = False
            scene.hdri_bg_mode = 'IMAGE'
        for pin in scene.hdri_pins:
            if not pin.uid:
                pin.uid = new_uid()
        sig = (f"{scene.hdri_bg_mode}|{scene.hdri_cam_mode}|"
               + ",".join(p.shape + ("T" if p.image else "") + (p.gradient_type if p.fill == 'GRADIENT' else "") + ("S" if p.fill == 'SCRIM' else "")
                          + ":" + p.uid for p in scene.hdri_pins))
        if force or tree.get("hdri_sig") != sig or tree.nodes.get("HDRI_BG") is None:
            _rebuild(scene, tree)
            tree["hdri_sig"] = sig
        _update_values(scene, tree)
    finally:
        _SYNCING = False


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
    if scene.hdri_bg_mode == 'IMAGE' and scene.hdri_image:
        try:
            src["base"] = (_base_image_array(np, scene.hdri_image, size[1], size[0]) if preview
                           else image_array(np, scene.hdri_image))
        except Exception:
            src["base"] = None
    elif scene.hdri_bg_mode == 'GRADIENT':
        src["bg_lut"] = _ramp_lut(np, find_ramp(scene, "bg"))
    for i, pin in enumerate(scene.hdri_pins):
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
    z = scene.hdri_rotation[2]   # only the spin around the vertical axis is used (no X / Y tilt)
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
        base[:] = tuple(scene.hdri_base_color)[:3]
    col = base * scene.hdri_base_strength

    pins = scene.hdri_pins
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
        k = pin.intensity * scene.hdri_lights_strength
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

    return np.maximum(col * (scene.hdri_strength if apply_strength else 1.0), 0.0)


def render_preview(scene):
    """Minimal preview of the lit map -> (left half, right half, full) RGBA float display arrays."""
    import numpy as np
    W, H = PREVIEW_W, PREVIEW_H
    col = evaluate_hdri(np, scene, W, H, 0, H, eval_sources(np, scene, preview=True),
                        rot=world_rotation(scene) if scene.hdri_show_rotation else None)
    disp = (1.0 - np.exp(-col)) ** (1.0 / 2.2)   # simple tone map + gamma for display
    full = np.ones((H, W, 4), dtype=np.float32)
    full[..., :3] = np.clip(disp, 0.0, 1.0)
    half = W // 2
    return np.ascontiguousarray(full[:, :half]), np.ascontiguousarray(full[:, half:]), full


def _apply_preview(left, right, full):
    """Store a new preview map: the full array feeds the GPU overlay; the two icons get the
    magenta placeholder (or the real halves when the overlay is unavailable)."""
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
    """Upload an (H, W, 4) float array as a GPU texture (half float when possible)."""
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
    """GPU texture of the latest preview map, re-uploaded only after it changed."""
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
    """Sidebar draw handler: paint the preview map over its two placeholder icons in one piece.
    The slot is found by reading key-coloured pixels back (cached between redraws, re-checked
    every SLOT_RECHECK seconds or when the layout may have moved)."""
    if _PREVIEW["overlay_failed"] or len(_PREVIEW["items"]) != 2:
        return
    ctx = bpy.context
    space, region = ctx.space_data, ctx.region
    if (region is None or getattr(space, "tree_type", "") != 'ShaderNodeTree'
            or ctx.scene is None or not ctx.scene.hdri_show_preview):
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
    """Tag every Node Editor area of every window for redraw."""
    try:
        for win in bpy.context.window_manager.windows:
            for area in win.screen.areas:
                if area.type == 'NODE_EDITOR':
                    area.tag_redraw()
    except Exception:
        pass


def _preview_timer():
    """Timer callback: render the sidebar preview once for all requests made since the last run."""
    _PREVIEW["timer"] = False
    if not _PREVIEW["dirty"]:
        return None
    _PREVIEW["dirty"] = False
    forced, _PREVIEW["force"] = _PREVIEW["force"], False
    scene = bpy.context.scene
    if scene is None:
        return None
    if (len(_PREVIEW["items"]) == 2 and scene.hdri_show_preview
            and (scene.hdri_preview_live or forced)):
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
_LEGACY_ACTIONS = "fcurves" in bpy.types.Action.bl_rna.properties   # False on Blender 5 (layered actions)


def _fcurve_collections(action):
    """FCurve collections of an action (works with legacy and layered/slotted actions)."""
    if _LEGACY_ACTIONS:
        return [action.fcurves]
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
    """Light index from an F-curve path such as 'hdri_pins[3].radius' (None for other paths)."""
    prefix = "hdri_pins["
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
                    fc.data_path = f"hdri_pins[{n - 1}]" + dp[dp.index("]") + 1:]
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
                    fc.data_path = f"hdri_pins[{new_index(n)}]" + dp[dp.index("]") + 1:]
    except Exception:
        pass


def move_pin_to(scene, src, dst):
    """Reorder lights (index 0 = front). Returns True if something moved."""
    n = len(scene.hdri_pins)
    if not (0 <= src < n and 0 <= dst < n):
        return False
    if src != dst:
        _remap_pin_anim(scene, src, dst)
        scene.hdri_pins.move(src, dst)
    scene.hdri_active_pin_index = dst
    sync_world_nodes(scene)
    return src != dst


def remove_pin(scene, idx):
    """Delete a light, its keyframes (later lights' keyframes are re-indexed), and update the World."""
    if 0 <= idx < len(scene.hdri_pins):
        _remove_pin_anim(scene, idx)
        scene.hdri_pins.remove(idx)
        scene.hdri_active_pin_index = max(0, idx - 1)
        sync_world_nodes(scene)


ANIM_PROPS = ("u", "v", "radius", "aspect", "rotation", "falloff", "intensity", "color",
              "scrim_x", "scrim_y", "scrim_size", "scrim_softness", "scrim_base")


KEY_BASE = "hdri_key_base"   # per light: {prop: [frame, value, ...]} = values when last keyed / recorded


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
            key_light(scene, pin, props, only_changed=scene.hdri_key_only_changed, key_new=True)
    except Exception:
        pass


def _redraw_editors():
    """Redraw the Node Editors while the 2D editor is open (used after frame changes)."""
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
    for i, item in enumerate(scene.hdri_presets):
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
    if scene is None or not scene.hdri_use_markers:
        return
    cur = scene.hdri_scene_current
    if not rendering and 0 <= cur < len(scene.hdri_presets):
        own = scene.hdri_presets[cur].marker
        if not own or scene.timeline_markers.get(own) is None:
            return
    idx = scene_for_frame(scene, scene.frame_current)
    if idx is not None and idx != scene.hdri_scene_current:
        switch_to_scene(scene, idx)


# Animation does not call property update callbacks, so push values into the nodes on every frame change
@persistent
def _on_frame_change(scene, depsgraph=None):
    """frame_change_post handler: follow timeline markers, then push animated values into the
    World (animation does not call property update callbacks)."""
    _follow_markers(scene)
    sync_world_nodes(scene)
    _redraw_editors()


@persistent
def _on_render_pre(scene, depsgraph=None):
    """render_pre handler: renders always follow the markers and use up-to-date World values."""
    _follow_markers(scene, rendering=True)
    sync_world_nodes(scene)


@persistent
def _on_load_post(*args):
    """load_post handler: close a 2D editor left from the previous file and resync every scene."""
    if _STATE["handle"] is not None:
        try:
            bpy.types.SpaceNodeEditor.draw_handler_remove(_STATE["handle"], 'WINDOW')
        except Exception:
            pass
    _STATE.update(running=False, handle=None, area=None, hover=None)
    for sc in bpy.data.scenes:
        if sc.world and len(sc.hdri_pins):
            sync_world_nodes(sc)
    request_preview(force=True)


@persistent
def _on_save_pre(*args):
    """save_pre handler: store each scene's live setup into its current HDRI scene before saving."""
    for sc in bpy.data.scenes:   # the live setup is part of its HDRI scene in the saved file
        try:
            store_current_scene(sc)
        except Exception:
            pass


@persistent
def _on_depsgraph_update(scene, depsgraph=None):
    """depsgraph_update_post handler: gradients are edited directly on the World's ColorRamp nodes,
    so World / node-tree edits refresh the preview."""
    if depsgraph is None:
        return
    for upd in depsgraph.updates:
        if isinstance(upd.id, (bpy.types.World, bpy.types.ShaderNodeTree)):
            request_preview()
            return


def on_update(self, context):
    """Update callback shared by the add-on's properties: resync the World of the current scene."""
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


class HDRIPinItem(bpy.types.PropertyGroup):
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
# The live setup (scene.hdri_pins + background settings) always belongs to the "current" HDRI scene.
# Clicking another scene in the list stores the live setup into the current one and loads the other.
class HDRIPresetItem(bpy.types.PropertyGroup):
    name: StringProperty(name="Name", default="Scene")
    data: StringProperty(name="Data", description="JSON snapshot of the setup", options={'HIDDEN'})
    marker: StringProperty(
        name="Marker", description="Timeline marker that switches to this HDRI scene during playback and "
                                   "rendering (it stays active until the next linked marker)")


PIN_FIELDS = ("name", "shape", "blend_mode", "mute", "u", "v", "radius", "aspect", "rotation",
              "falloff", "falloff_mode", "falloff_curve", "intensity", "color", "fill", "gradient_type", "uid",
              "scrim_x", "scrim_y", "scrim_size", "scrim_softness", "scrim_base")
SCENE_FIELDS = ("hdri_bg_mode", "hdri_base_color", "hdri_base_strength", "hdri_lights_strength",
                "hdri_strength", "hdri_blur", "hdri_rotation", "hdri_cam_mode", "hdri_cam_color")
SCENE_DEFAULTS = {"hdri_bg_mode": 'COLOR', "hdri_base_color": [0.01, 0.01, 0.01, 1.0], "hdri_base_strength": 1.0,
                  "hdri_lights_strength": 1.0, "hdri_strength": 1.0, "hdri_blur": 0.0,
                  "hdri_rotation": [0.0, 0.0, 0.0], "hdri_cam_mode": 'VISIBLE', "hdri_cam_color": [0.0, 0.0, 0.0, 1.0]}
SETUP_FORMAT = "hdri_editor_pro_setup"

_SCENE_GUARD = False   # True while the add-on itself changes the list selection (no switching)


def _plain(value):
    """A property value as JSON-friendly data (vectors and colours become lists of floats)."""
    if isinstance(value, (str, bool, int, float)):
        return value
    return [float(x) for x in value]


def _image_ref(img):
    """Image as {name, path} for setups; the image gets a fake user so the .blend keeps it."""
    if img is None:
        return None
    img.use_fake_user = True   # keep images that only a stored scene uses when the file is saved
    return {"name": img.name, "path": img.filepath}


def _image_from_ref(ref):
    """Image of an {name, path} reference: by name, else loaded from the path, else None."""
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
    """The scene action's F-curve for data_path / index, or None."""
    ad = scene.animation_data
    if not ad or not ad.action:
        return None
    for col in _fcurve_collections(ad.action):
        for fc in col:
            if fc.data_path == data_path and fc.array_index == index:
                return fc
    return None


PREFIX = "hdri_"   # scene property prefix (stored without it in setups, so both add-on versions read them)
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
    """Recreate the keyframes of the setup's world settings (rotation, strengths, ...)."""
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
                    if i is None or i >= len(scene.hdri_pins) or "]." not in path:
                        continue
                    owner, prop = scene.hdri_pins[i], path[path.index("].") + 2:]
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
    """Recreate the keyframes of light i from setup data."""
    pin = scene.hdri_pins[i]
    for ent in entries:
        prop, idx = ent.get("prop"), int(ent.get("index", 0))
        if prop not in ANIM_PROPS:
            continue
        _restore_keys(scene, pin, prop, idx, prop == "color", ent.get("keys", []), f"hdri_pins[{i}].{prop}")


def preset_capture(scene):
    """The whole live setup as a JSON-friendly dict (background, lights, gradients, keyframes)."""
    anim = _capture_anim(scene)
    sd = {k: _plain(getattr(scene, k)) for k in SCENE_FIELDS}
    sd["hdri_image"] = _image_ref(scene.hdri_image)
    scene_anim = _capture_scene_anim(scene)
    if scene_anim:
        sd["anim"] = scene_anim
    bg = find_ramp(scene, "bg")
    if bg:
        sd["bg_ramp"] = ramp_snapshot(bg)
    pins = []
    for i, pin in enumerate(scene.hdri_pins):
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
    return {"scene": sd, "pins": pins, "active": scene.hdri_active_pin_index}


def preset_apply(scene, data):
    """Replace the live setup with a stored one (one node rebuild at the end, not one per property)."""
    global _SYNCING
    clear_all_pin_anim(scene)
    sd = dict(data.get("scene", {}))
    if "hdri_bg_mode" not in sd and "hdri_use_env" in sd:   # stored by v8.0
        sd["hdri_bg_mode"] = 'IMAGE' if sd["hdri_use_env"] else 'COLOR'
    has_anim = False
    _SYNCING = True
    try:
        for k in SCENE_FIELDS:
            if k in sd:
                try:
                    setattr(scene, k, sd[k])
                except (TypeError, ValueError):
                    pass
        scene.hdri_image = _image_from_ref(sd.get("hdri_image"))
        if sd.get("bg_ramp"):
            _PENDING_RAMPS["bg"] = sd["bg_ramp"]
        scene.hdri_pins.clear()
        uids = set()
        for pd in data.get("pins", []):
            pin = scene.hdri_pins.add()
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
        scene.hdri_active_pin_index = max(0, min(len(scene.hdri_pins) - 1, int(data.get("active", 0))))
    finally:
        _SYNCING = False
    sync_world_nodes(scene, force=True)
    request_preview(force=True)


def empty_setup():
    return {"scene": dict(SCENE_DEFAULTS), "pins": [], "active": 0}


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
    """Setup data of an HDRI scene item (empty setup when blank, None when the JSON is corrupt)."""
    import json
    try:
        return json.loads(item.data) if item.data else empty_setup()
    except ValueError:
        return None


def store_current_scene(scene):
    """Write the live setup into the current HDRI scene."""
    import json
    cur = scene.hdri_scene_current
    if 0 <= cur < len(scene.hdri_presets):
        scene.hdri_presets[cur].data = json.dumps(preset_capture(scene))


def select_scene_item(scene, idx):
    """Move the list highlight without switching setups."""
    global _SCENE_GUARD
    _SCENE_GUARD = True
    try:
        scene.hdri_active_preset_index = idx
    finally:
        _SCENE_GUARD = False


def add_scene_item(scene, name, data):
    """Append an HDRI scene with a unique name and the given setup data; returns its index."""
    import json
    item = scene.hdri_presets.add()
    names = {s.name for s in scene.hdri_presets if s != item}
    base, k = name or "Scene", 2
    item.name = base
    while item.name in names:
        item.name = f"{base} {k}"
        k += 1
    item.data = json.dumps(data)
    return len(scene.hdri_presets) - 1


def switch_to_scene(scene, idx):
    """Store the live setup in the current HDRI scene, then load scene idx."""
    if not (0 <= idx < len(scene.hdri_presets)) or idx == scene.hdri_scene_current:
        return False
    data = scene_data(scene.hdri_presets[idx])
    if data is None:
        return False
    if 0 <= scene.hdri_scene_current < len(scene.hdri_presets):
        store_current_scene(scene)
    elif len(scene.hdri_pins):
        # live setup that belongs to no scene yet: keep it instead of throwing it away
        add_scene_item(scene, "Unsaved Setup", preset_capture(scene))
    preset_apply(scene, data)
    scene.hdri_scene_current = idx
    select_scene_item(scene, idx)
    return True


def _on_scene_select(self, context):
    """Update callback of the scene list selection: clicking a scene switches to it."""
    if not _SCENE_GUARD:
        switch_to_scene(self, self.hdri_active_preset_index)


def _absolute_image_paths(data):
    """Image paths made absolute, so an exported setup still finds its images from another .blend."""
    refs = [data.get("scene", {}).get("hdri_image")] + [p.get("image") for p in data.get("pins", [])]
    for ref in refs:
        if ref and ref.get("path"):
            ref["path"] = bpy.path.abspath(ref["path"])
    return data


def canvas_rect(scene):
    """(x, y, width, height) of the 2D editor's map in region pixels (always 2:1)."""
    w = float(scene.hdri_canvas_w)
    return float(scene.hdri_canvas_x), float(scene.hdri_canvas_y), w, w * 0.5


def fit_canvas(scene, region):
    """Size and centre the 2D editor's map to fit the region with a margin."""
    w = max(100.0, min(float(region.width - 40), float(region.height - 40) * 2.0))
    scene.hdri_canvas_w = w
    scene.hdri_canvas_x = (region.width - w) * 0.5
    scene.hdri_canvas_y = (region.height - w * 0.5) * 0.5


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
    """Clip a polygon to the rectangle x0..x1, y0..y1 (Sutherland-Hodgman, one edge at a time)."""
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
    """Clip a segment to the rectangle (Liang-Barsky); None when it lies outside."""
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
    """Triangles and outline of a round light, drawn as vertical strips (exact on the sphere)."""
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
    """2D editor draw handler: map background (image / gradient, shifted by the spin), grid,
    light shapes with falloff, handles, the scrim hotspot handle, border and key hints."""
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
    if scene.hdri_bg_mode == 'IMAGE' and scene.hdri_image:
        _draw_image(scene.hdri_image, cx, cy, cw, ch, spin)
    elif scene.hdri_bg_mode == 'GRADIENT':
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

    pins = scene.hdri_pins
    active = scene.hdri_active_pin_index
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
        _text(cx + 10, cy + ch - 22, f"HDRI rotation: {math.degrees(scene.hdri_rotation[2]):.1f}\u00b0", 14,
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
    """The WINDOW region of an area (where the 2D editor draws), or None."""
    for r in area.regions:
        if r.type == 'WINDOW':
            return r
    return None


def _in_window_region(area, region, mx_abs, my_abs):
    """True when the mouse is over the window region and not over the sidebar, header or toolbar."""
    if not (region.x <= mx_abs < region.x + region.width and region.y <= my_abs < region.y + region.height):
        return False
    for r in area.regions:  # ignore sidebar / header / toolbar overlapping the window region
        if r.type != 'WINDOW' and r.width > 1 and r.height > 1:
            if r.x <= mx_abs < r.x + r.width and r.y <= my_abs < r.y + r.height:
                return False
    return True


class HDRI_OT_color_picker(bpy.types.Operator):
    bl_idname = "hdri.color_picker"
    bl_label = "Pick Light Color"

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=250)

    def draw(self, context):
        idx = context.scene.hdri_active_pin_index
        if 0 <= idx < len(context.scene.hdri_pins):
            self.layout.prop(context.scene.hdri_pins[idx], "color", text="")

    def execute(self, context):
        return {'FINISHED'}


class HDRI_OT_modal_editor(bpy.types.Operator):
    bl_idname = "node.hdri_modal_editor"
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
            if not scene.hdri_canvas_init or off_screen:   # first time only: otherwise keep position + size
                fit_canvas(scene, region)
                scene.hdri_canvas_init = True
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
        for i, pin in enumerate(scene.hdri_pins):   # generous grab radius; topmost light wins
            u = _ViewPin(pin, spin).u
            if math.hypot(cx + u * cw - mx, cy + pin.v * ch - my) <= 18.0:
                return i
        return None

    def _scrim_hit(self, scene, mx, my):
        idx = scene.hdri_active_pin_index
        if not (0 <= idx < len(scene.hdri_pins)) or scene.hdri_pins[idx].fill != 'SCRIM':
            return False
        hx, hy = scrim_handle_px(_ViewPin(scene.hdri_pins[idx], view_spin(scene)), *canvas_rect(scene))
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
        pins = scene.hdri_pins
        idx = scene.hdri_active_pin_index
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
                scene.hdri_canvas_x = self.pan_start[2] + (mx - self.pan_start[0])
                scene.hdri_canvas_y = self.pan_start[3] + (my - self.pan_start[1])
            elif etype == 'MIDDLEMOUSE' and event.value == 'RELEASE':
                self.panning = False
            return {'RUNNING_MODAL'}

        # ---- Z: spin the whole HDRI (world rotation around the vertical axis) ---
        if self.state == 'SPIN':
            if etype == 'MOUSEMOVE':
                # dragging right moves everything right
                scene.hdri_rotation = (0.0, 0.0, self.start_val - (mx - self.start_x) / cw * TAU)
            elif etype in {'LEFTMOUSE', 'RET', 'NUMPAD_ENTER'} and pressed:
                try:
                    if scene.tool_settings.use_keyframe_insert_auto:
                        scene.keyframe_insert(data_path="hdri_rotation", index=2)
                except Exception:
                    pass
                self.state = 'DRAG'
                _STATE["spinning"] = False
            elif etype in {'RIGHTMOUSE', 'ESC'} and pressed:
                scene.hdri_rotation = (0.0, 0.0, self.start_val)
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
                scene.hdri_active_pin_index = hit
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
                scene.hdri_canvas_x = mx - (mx - cx) * k
                scene.hdri_canvas_y = my - (my - cy) * k
                scene.hdri_canvas_w = new_w
            return {'RUNNING_MODAL'}

        # ---- hotkeys ---------------------------------------------------------
        if pressed and not (event.ctrl or event.alt or event.oskey):
            if etype == 'HOME':
                fit_canvas(scene, region)
                return {'RUNNING_MODAL'}
            if etype == 'Z':
                self.state = 'SPIN'
                self.start_x = mx
                self.start_val = scene.hdri_rotation[2]
                _STATE["spinning"] = True
                return {'RUNNING_MODAL'}
            if etype == 'I':   # add a textured light where the mouse is
                bpy.ops.hdri.add_image_light(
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
                    bpy.ops.hdri.color_picker('INVOKE_DEFAULT')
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
class HDRI_UL_pin_list(bpy.types.UIList):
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


class HDRI_OT_add_pin(bpy.types.Operator):
    bl_idname = "hdri.add_pin"
    bl_label = "Add Light"

    def execute(self, context):
        scene = context.scene
        pin = scene.hdri_pins.add()
        pin.name = f"Light {len(scene.hdri_pins)}"
        move_pin_to(scene, len(scene.hdri_pins) - 1, 0)   # new lights start in front
        return {'FINISHED'}


class HDRI_OT_remove_pin(bpy.types.Operator):
    bl_idname = "hdri.remove_pin"
    bl_label = "Remove Light"

    def execute(self, context):
        remove_pin(context.scene, context.scene.hdri_active_pin_index)
        return {'FINISHED'}


class HDRI_OT_move_pin(bpy.types.Operator):
    bl_idname = "hdri.move_pin"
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
        idx = scene.hdri_active_pin_index
        last = len(scene.hdri_pins) - 1
        dst = {'UP': idx - 1, 'DOWN': idx + 1, 'TOP': 0, 'BOTTOM': last}[self.direction]
        move_pin_to(scene, idx, max(0, min(last, dst)))
        return {'FINISHED'}


class HDRI_OT_rebuild(bpy.types.Operator):
    bl_idname = "hdri.rebuild"
    bl_label = "Rebuild World Nodes"

    def execute(self, context):
        sync_world_nodes(context.scene, force=True)
        return {'FINISHED'}


class HDRI_OT_refresh_preview(bpy.types.Operator):
    bl_idname = "hdri.refresh_preview"
    bl_label = "Refresh Preview"
    bl_description = "Update the preview once (useful when Live is off)"

    def execute(self, context):
        request_preview(force=True)
        return {'FINISHED'}


class HDRI_OT_add_image_light(bpy.types.Operator):
    bl_idname = "hdri.add_image_light"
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
            pin = scene.hdri_pins.add()
            pin.name = os.path.splitext(os.path.basename(path))[0]
            w, h = img.size[0], img.size[1]
            pin.aspect = max(0.1, min(10.0, w / h)) if w and h else 1.0
            pin.image = img
            pin.shape = 'RECT'
            pin.u = min(1.0, self.u + 0.12 * k)
            pin.v = self.v
            move_pin_to(scene, len(scene.hdri_pins) - 1, 0)
            added += 1
        sync_world_nodes(scene)
        if added:
            self.report({'INFO'}, f"Added {added} textured light(s)")
        return {'FINISHED'} if added else {'CANCELLED'}


class HDRI_OT_key_pin(bpy.types.Operator):
    bl_idname = "hdri.key_pin"
    bl_label = "Keyframe Light"
    bl_description = ("Insert keyframes for the light at the current frame. With 'Only Changed', only the "
                      "properties you changed are keyed")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        idx = scene.hdri_active_pin_index
        if not (0 <= idx < len(scene.hdri_pins)):
            return {'CANCELLED'}
        pin = scene.hdri_pins[idx]
        first = pin.get(KEY_BASE) is None
        n = key_light(scene, pin, only_changed=scene.hdri_key_only_changed)
        if n:
            self.report({'INFO'}, f"Inserted {n} keyframe(s) on '{pin.name}'")
        elif first:
            self.report({'INFO'}, f"Starting values of '{pin.name}' recorded at frame {scene.frame_current}: "
                                  "change something on another frame and key again")
        else:
            self.report({'INFO'}, "Nothing changed: no keyframes inserted")
        return {'FINISHED'}


class HDRI_OT_unkey_pin(bpy.types.Operator):
    bl_idname = "hdri.unkey_pin"
    bl_label = "Delete Keyframes at Frame"
    bl_description = "Delete this light's keyframes at the current frame only"

    def execute(self, context):
        scene = context.scene
        idx = scene.hdri_active_pin_index
        if not (0 <= idx < len(scene.hdri_pins)):
            return {'CANCELLED'}
        pin = scene.hdri_pins[idx]
        for prop in ANIM_PROPS:
            try:
                pin.keyframe_delete(data_path=prop)
            except Exception:
                pass
        return {'FINISHED'}


class HDRI_OT_clear_pin_keys(bpy.types.Operator):
    bl_idname = "hdri.clear_pin_keys"
    bl_label = "Clear All Keyframes"
    bl_description = "Remove every keyframe of the active light (all frames, all properties)"

    def execute(self, context):
        scene = context.scene
        idx = scene.hdri_active_pin_index
        if not (0 <= idx < len(scene.hdri_pins)):
            return {'CANCELLED'}
        n = clear_pin_keys(scene, idx)
        pin = scene.hdri_pins[idx]
        if pin.get(KEY_BASE) is not None:
            del pin[KEY_BASE]   # start over: the next Key Light records fresh starting values
        sync_world_nodes(scene)
        self.report({'INFO'}, f"Removed {n} animation curve(s) from '{scene.hdri_pins[idx].name}'")
        return {'FINISHED'}


class HDRI_UL_preset_list(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        current = index == data.hdri_scene_current
        row = layout.row(align=True)
        row.prop(item, "name", text="", emboss=False, icon='WORLD' if current else 'SCENE_DATA')
        if current:
            n = len(data.hdri_pins)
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


class HDRI_OT_scene_add(bpy.types.Operator):
    bl_idname = "hdri.scene_add"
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
            idx = add_scene_item(scene, f"Scene {len(scene.hdri_presets) + 1}", empty_setup())
            preset_apply(scene, empty_setup())
        else:
            idx = add_scene_item(scene, f"Scene {len(scene.hdri_presets) + 1}", preset_capture(scene))
        scene.hdri_scene_current = idx
        select_scene_item(scene, idx)
        return {'FINISHED'}


class HDRI_OT_scene_remove(bpy.types.Operator):
    bl_idname = "hdri.scene_remove"
    bl_label = "Delete HDRI Scene"
    bl_description = "Delete the selected HDRI scene"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return 0 <= context.scene.hdri_active_preset_index < len(context.scene.hdri_presets)

    def execute(self, context):
        scene = context.scene
        idx = scene.hdri_active_preset_index
        cur = scene.hdri_scene_current
        scene.hdri_presets.remove(idx)
        nxt = max(0, idx - 1)
        if idx == cur:
            scene.hdri_scene_current = -1
            if len(scene.hdri_presets):
                preset_apply(scene, scene_data(scene.hdri_presets[nxt]) or empty_setup())
                scene.hdri_scene_current = nxt
        elif idx < cur:
            scene.hdri_scene_current = cur - 1
        select_scene_item(scene, nxt if len(scene.hdri_presets) else 0)
        return {'FINISHED'}


class HDRI_OT_scene_duplicate(bpy.types.Operator):
    bl_idname = "hdri.scene_duplicate"
    bl_label = "Duplicate HDRI Scene"
    bl_description = "Copy the selected HDRI scene and switch to the copy"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return 0 <= context.scene.hdri_active_preset_index < len(context.scene.hdri_presets)

    def execute(self, context):
        scene = context.scene
        store_current_scene(scene)
        src = scene.hdri_presets[scene.hdri_active_preset_index]
        idx = add_scene_item(scene, src.name + " copy", scene_data(src) or empty_setup())
        switch_to_scene(scene, idx)
        return {'FINISHED'}


class HDRI_OT_scene_marker(bpy.types.Operator):
    bl_idname = "hdri.scene_marker"
    bl_label = "Add Marker for HDRI Scene"
    bl_description = ("Add a timeline marker at the current frame and link the selected HDRI scene to it: "
                      "from that frame on, playback and renders switch to this scene")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return 0 <= context.scene.hdri_active_preset_index < len(context.scene.hdri_presets)

    def execute(self, context):
        scene = context.scene
        item = scene.hdri_presets[scene.hdri_active_preset_index]
        names = {m.name for m in scene.timeline_markers}
        name, k = item.name, 2
        while name in names:
            name = f"{item.name} {k}"
            k += 1
        mk = scene.timeline_markers.new(name, frame=scene.frame_current)
        item.marker = mk.name
        scene.hdri_use_markers = True
        self.report({'INFO'}, f"'{item.name}' starts at frame {mk.frame} (marker '{mk.name}')")
        return {'FINISHED'}


class HDRI_OT_scene_revert(bpy.types.Operator):
    bl_idname = "hdri.scene_revert"
    bl_label = "Revert HDRI Scene"
    bl_description = "Throw away the changes made since this HDRI scene was last stored (switch or file save)"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return 0 <= context.scene.hdri_scene_current < len(context.scene.hdri_presets)

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        scene = context.scene
        data = scene_data(scene.hdri_presets[scene.hdri_scene_current])
        if data is None:
            return {'CANCELLED'}
        preset_apply(scene, data)
        return {'FINISHED'}


class HDRI_OT_export_json(bpy.types.Operator):
    bl_idname = "hdri.export_json"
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
        cur = scene.hdri_scene_current
        name = scene.hdri_presets[cur].name if 0 <= cur < len(scene.hdri_presets) else "hdri_setup"
        self.filepath = bpy.path.clean_name(name) + ".json"
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        import json
        scene = context.scene
        path = bpy.path.ensure_ext(bpy.path.abspath(self.filepath), ".json")
        store_current_scene(scene)
        cur = scene.hdri_scene_current
        active = 0   # the scene you are working on: the import opens this one
        if self.which == 'ALL' and len(scene.hdri_presets):
            scenes = [{"name": s.name, "marker": s.marker, "data": scene_data(s) or empty_setup()}
                      for s in scene.hdri_presets]
            active = cur if 0 <= cur < len(scenes) else 0
        else:
            name = scene.hdri_presets[cur].name if 0 <= cur < len(scene.hdri_presets) else "Setup"
            scenes = [{"name": name, "data": preset_capture(scene)}]
        for s in scenes:
            _absolute_image_paths(s["data"])
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"format": SETUP_FORMAT, "version": addon_version(), "active": active,
                           "scenes": scenes}, f, indent=1)
        except OSError as ex:
            self.report({'ERROR'}, f"Could not write {path}: {ex}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Exported {len(scenes)} HDRI scene(s) to {path}")
        return {'FINISHED'}


class HDRI_OT_import_json(bpy.types.Operator):
    bl_idname = "hdri.import_json"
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
            scene.hdri_presets[idx].marker = s.get("marker", "") or ""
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


class HDRI_OT_bake(bpy.types.Operator):
    bl_idname = "hdri.bake"
    bl_label = "Bake HDRI"
    bl_description = ("Bake the current setup into an equirectangular .exr / .hdr image you can use anywhere. "
                      "World rotation and blur are not baked (set them where you use the image)")

    filepath: StringProperty(subtype='FILE_PATH')
    filter_glob: StringProperty(default="*.exr;*.hdr", options={'HIDDEN'})
    resolution: EnumProperty(name="Resolution", items=BAKE_SIZES, default='4096')
    file_format: EnumProperty(name="Format",
                              items=[('OPEN_EXR', "OpenEXR (.exr)", "32-bit float, best quality"),
                                     ('HDR', "Radiance (.hdr)", "Widely supported HDR format")],
                              default='OPEN_EXR')
    use_as_background: BoolProperty(
        name="Use as Background", default=False,
        description="After baking, switch this setup to Image background with the baked map "
                    "(the lights stay, so turn them off if you want to avoid doubling them)")

    def invoke(self, context, event):
        cur = context.scene.hdri_scene_current
        presets = context.scene.hdri_presets
        name = presets[cur].name if 0 <= cur < len(presets) else "hdri_bake"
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
        wm = context.window_manager
        wm.progress_begin(0, H)
        try:
            for r0 in range(0, H, step):
                r1 = min(H, r0 + step)
                out[r0:r1, :, :3] = evaluate_hdri(np, scene, W, H, r0, r1, src)
                wm.progress_update(r1)
        finally:
            wm.progress_end()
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
            scene.hdri_image = img
            scene.hdri_bg_mode = 'IMAGE'
        self.report({'INFO'}, f"Baked {W} x {H} HDRI to {path}")
        return {'FINISHED'}


# ---- panels: one collapsible sub-panel per topic --------------------------------
class _HDRIPanel:
    bl_space_type = 'NODE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "HDRI Editor"

    @classmethod
    def poll(cls, context):
        return getattr(context.space_data, "tree_type", "") == 'ShaderNodeTree' and context.scene.world


class _HDRILightPanel(_HDRIPanel):
    bl_parent_id = "HDRI_PT_light"

    @classmethod
    def poll(cls, context):
        scene = context.scene
        return super().poll(context) and 0 <= scene.hdri_active_pin_index < len(scene.hdri_pins)

    @staticmethod
    def pin(context):
        return context.scene.hdri_pins[context.scene.hdri_active_pin_index]


class HDRI_PT_node_panel(_HDRIPanel, bpy.types.Panel):
    bl_label = "HDRI Editor"
    bl_idname = "HDRI_PT_node_panel"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        layout.operator("node.hdri_modal_editor", text="Open 2D Editor", icon='WINDOW')

        col = layout.column()
        row = col.row(align=True)
        row.prop(scene, "hdri_show_preview", text="Preview", emboss=False,
                 icon='TRIA_DOWN' if scene.hdri_show_preview else 'TRIA_RIGHT')
        if scene.hdri_show_preview:
            if not scene.hdri_preview_live:
                row.operator("hdri.refresh_preview", text="", icon='FILE_REFRESH')
            row.prop(scene, "hdri_preview_live", text="Live", toggle=True)
        if scene.hdri_show_preview:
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


class HDRI_PT_scenes(_HDRIPanel, bpy.types.Panel):
    bl_label = "HDRI Scenes"
    bl_parent_id = "HDRI_PT_node_panel"

    def draw_header(self, context):
        self.layout.label(icon='SCENE_DATA')

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        row = layout.row()
        row.template_list("HDRI_UL_preset_list", "", scene, "hdri_presets",
                          scene, "hdri_active_preset_index", rows=3)
        side = row.column(align=True)
        side.operator("hdri.scene_add", icon='ADD', text="")
        side.operator("hdri.scene_remove", icon='REMOVE', text="")
        side.separator()
        side.operator("hdri.scene_duplicate", icon='DUPLICATE', text="")
        side.operator("hdri.scene_add", icon='FILE_NEW', text="").empty = True
        row = layout.row(align=True)
        row.operator("hdri.scene_revert", icon='LOOP_BACK', text="Revert")
        row.operator("hdri.import_json", icon='IMPORT', text="Import")
        row.operator("hdri.export_json", icon='EXPORT', text="Export")
        if not len(scene.hdri_presets):
            layout.label(text="Click + to store this setup as a scene", icon='INFO')
            return
        idx = scene.hdri_active_preset_index
        if 0 <= idx < len(scene.hdri_presets):
            box = layout.box()
            box.prop(scene, "hdri_use_markers")
            sub = box.column()
            sub.active = scene.hdri_use_markers
            row = sub.row(align=True)
            row.prop_search(scene.hdri_presets[idx], "marker", scene, "timeline_markers", text="", icon='MARKER_HLT')
            row.operator("hdri.scene_marker", icon='ADD', text="")


class HDRI_PT_background(_HDRIPanel, bpy.types.Panel):
    bl_label = "Background"
    bl_parent_id = "HDRI_PT_node_panel"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        layout.row().prop(scene, "hdri_bg_mode", expand=True)
        if scene.hdri_bg_mode == 'IMAGE':
            layout.template_ID(scene, "hdri_image", open="image.open")
        elif scene.hdri_bg_mode == 'GRADIENT':
            ramp = find_ramp(scene, "bg")
            if ramp:
                layout.label(text="Bottom (nadir)  →  Top (zenith)")
                layout.template_color_ramp(ramp, "color_ramp", expand=True)
            else:
                layout.operator("hdri.rebuild", icon='FILE_REFRESH', text="Create Gradient")
        else:
            layout.prop(scene, "hdri_base_color")
        col = layout.column(align=True)
        col.prop(scene, "hdri_base_strength")
        col.prop(scene, "hdri_lights_strength")
        col.prop(scene, "hdri_strength")
        layout.prop(scene, "hdri_blur")
        layout.prop(scene, "hdri_rotation", index=2, text="Rotation")
        layout.prop(scene, "hdri_show_rotation")


class HDRI_PT_camera(_HDRIPanel, bpy.types.Panel):
    bl_label = "Camera Visibility"
    bl_parent_id = "HDRI_PT_node_panel"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        layout.label(text="Light Path > Is Camera Ray")
        layout.prop(scene, "hdri_cam_mode", expand=True)
        if scene.hdri_cam_mode == 'COLOR':
            layout.prop(scene, "hdri_cam_color", text="Camera Sees")
        layout.prop(scene.render, "film_transparent")


class HDRI_PT_lights(_HDRIPanel, bpy.types.Panel):
    bl_label = "Lights"
    bl_parent_id = "HDRI_PT_node_panel"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        row = layout.row()
        row.template_list("HDRI_UL_pin_list", "", scene, "hdri_pins", scene, "hdri_active_pin_index", rows=5)
        col = row.column(align=True)
        col.operator("hdri.add_pin", icon='ADD', text="")
        col.operator("hdri.remove_pin", icon='REMOVE', text="")
        col.separator()
        col.operator("hdri.add_image_light", icon='IMAGE_DATA', text="")
        col.separator()
        col.operator("hdri.move_pin", icon='TRIA_UP', text="").direction = 'UP'
        col.operator("hdri.move_pin", icon='TRIA_DOWN', text="").direction = 'DOWN'


class HDRI_PT_light(_HDRIPanel, bpy.types.Panel):
    bl_label = "Active Light"
    bl_idname = "HDRI_PT_light"
    bl_parent_id = "HDRI_PT_node_panel"

    @classmethod
    def poll(cls, context):
        scene = context.scene
        return super().poll(context) and 0 <= scene.hdri_active_pin_index < len(scene.hdri_pins)

    def draw_header(self, context):
        pin = context.scene.hdri_pins[context.scene.hdri_active_pin_index]
        self.layout.label(text=pin.name, icon='LIGHT_AREA' if pin.shape == 'RECT' else 'LIGHT_POINT')

    def draw(self, context):
        layout = self.layout
        pin = context.scene.hdri_pins[context.scene.hdri_active_pin_index]
        layout.prop(pin, "mute", toggle=True, icon='HIDE_ON' if pin.mute else 'HIDE_OFF',
                    text="Muted" if pin.mute else "Mute")
        layout.row().prop(pin, "shape", expand=True)
        layout.prop(pin, "blend_mode", text="Blend")
        col = layout.column(align=True)
        col.prop(pin, "radius", slider=True)
        col.prop(pin, "aspect", slider=True)
        col.prop(pin, "rotation", slider=True)


class HDRI_PT_light_color(_HDRILightPanel, bpy.types.Panel):
    bl_label = "Color & Brightness"

    def draw(self, context):
        pin = self.pin(context)
        self.layout.prop(pin, "color", text="")
        self.layout.prop(pin, "intensity")


class HDRI_PT_light_fill(_HDRILightPanel, bpy.types.Panel):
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
                layout.operator("hdri.rebuild", icon='FILE_REFRESH', text="Create Gradient")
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


class HDRI_PT_light_falloff(_HDRILightPanel, bpy.types.Panel):
    bl_label = "Falloff"

    def draw(self, context):
        pin = self.pin(context)
        self.layout.prop(pin, "falloff", slider=True)
        self.layout.prop(pin, "falloff_mode", text="Mode")
        self.layout.prop(pin, "falloff_curve", text="Curve")


class HDRI_PT_light_transform(_HDRILightPanel, bpy.types.Panel):
    bl_label = "Position"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        pin = self.pin(context)
        col = self.layout.column(align=True)
        col.prop(pin, "azimuth")
        col.prop(pin, "elevation")


class HDRI_PT_light_anim(_HDRILightPanel, bpy.types.Panel):
    bl_label = "Animation"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        row = layout.row(align=True)
        row.operator("hdri.key_pin", icon='KEYFRAME_HLT', text="Key Light")
        row.operator("hdri.unkey_pin", icon='KEYFRAME', text="Unkey Frame")
        layout.prop(context.scene, "hdri_key_only_changed")
        layout.operator("hdri.clear_pin_keys", icon='TRASH', text="Clear All Keyframes")


class HDRI_PT_output(_HDRIPanel, bpy.types.Panel):
    bl_label = "Bake & Export"
    bl_parent_id = "HDRI_PT_node_panel"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        layout.operator("hdri.bake", icon='RENDER_STILL', text="Bake HDRI Image...")
        row = layout.row(align=True)
        row.operator("hdri.export_json", icon='EXPORT', text="Export JSON")
        row.operator("hdri.import_json", icon='IMPORT', text="Import JSON")
        layout.operator("hdri.rebuild", icon='FILE_REFRESH')


# =============================================================================
#  REGISTER
# =============================================================================
classes = (
    HDRIPinItem, HDRIPresetItem, HDRI_UL_pin_list, HDRI_UL_preset_list,
    HDRI_OT_scene_add, HDRI_OT_scene_remove, HDRI_OT_scene_duplicate, HDRI_OT_scene_revert, HDRI_OT_scene_marker,
    HDRI_OT_export_json, HDRI_OT_import_json, HDRI_OT_bake,
    HDRI_OT_add_pin, HDRI_OT_remove_pin, HDRI_OT_rebuild, HDRI_OT_color_picker, HDRI_OT_move_pin,
    HDRI_OT_refresh_preview, HDRI_OT_add_image_light, HDRI_OT_key_pin, HDRI_OT_unkey_pin,
    HDRI_OT_clear_pin_keys, HDRI_OT_modal_editor,
    HDRI_PT_node_panel, HDRI_PT_scenes, HDRI_PT_background, HDRI_PT_camera, HDRI_PT_lights,
    HDRI_PT_light, HDRI_PT_light_color, HDRI_PT_light_fill, HDRI_PT_light_falloff,
    HDRI_PT_light_transform, HDRI_PT_light_anim, HDRI_PT_output,
)

_SCENE_PROPS = (
    "hdri_use_env", "hdri_bg_mode", "hdri_image", "hdri_base_color", "hdri_strength", "hdri_base_strength",
    "hdri_lights_strength", "hdri_show_preview", "hdri_preview_live", "hdri_blur", "hdri_rotation", "hdri_canvas_init", "hdri_cam_mode",
    "hdri_cam_color", "hdri_pins", "hdri_active_pin_index", "hdri_canvas_x", "hdri_canvas_y",
    "hdri_canvas_w", "hdri_key_only_changed", "hdri_presets", "hdri_active_preset_index", "hdri_scene_current",
    "hdri_show_rotation", "hdri_use_markers",
)

_HANDLERS = (
    ("frame_change_post", _on_frame_change),
    ("render_pre", _on_render_pre),
    ("load_post", _on_load_post),
    ("save_pre", _on_save_pre),
    ("depsgraph_update_post", _on_depsgraph_update),
)


def register():
    """Register classes, the preview icons, the sidebar draw handler, app handlers and scene properties."""
    _STATE.update(running=False, handle=None, area=None, hover=None)
    for cls in classes:
        bpy.utils.register_class(cls)
    _PREVIEW["pcoll"] = bpy.utils.previews.new()
    _PREVIEW["items"] = [_PREVIEW["pcoll"].new("hdri_editor_preview_west"),
                         _PREVIEW["pcoll"].new("hdri_editor_preview_east")]
    _PREVIEW["ui_handle"] = bpy.types.SpaceNodeEditor.draw_handler_add(
        _draw_sidebar_preview, (), 'UI', 'POST_PIXEL')
    for name, fn in _HANDLERS:
        lst = getattr(bpy.app.handlers, name)
        if fn not in lst:
            lst.append(fn)
    S = bpy.types.Scene
    S.hdri_use_env = BoolProperty(name="Base Image (legacy)", default=False, options={'HIDDEN'})
    S.hdri_bg_mode = EnumProperty(
        name="Background",
        items=[('COLOR', "Color", "Flat background color"),
               ('GRADIENT', "Gradient", "Vertical gradient from the bottom (nadir) to the top (zenith)"),
               ('IMAGE', "Image", "An HDRI / image as background")],
        default='COLOR', update=on_update)
    S.hdri_image = PointerProperty(name="HDRI Image", type=bpy.types.Image, update=on_update)
    S.hdri_base_color = FloatVectorProperty(name="Base Color", subtype='COLOR', default=(0.01, 0.01, 0.01, 1.0),
                                            size=4, min=0.0, max=1.0, update=on_update)
    S.hdri_strength = FloatProperty(name="Overall Strength", description="Multiplies base image and lights together",
                                    default=1.0, min=0.0, soft_max=10.0, update=on_update)
    S.hdri_base_strength = FloatProperty(name="Base Strength", description="Strength of the base image / colour only",
                                         default=1.0, min=0.0, soft_max=10.0, update=on_update)
    S.hdri_lights_strength = FloatProperty(name="Lights Strength", description="Multiplies every light's brightness",
                                           default=1.0, min=0.0, soft_max=10.0, update=on_update)
    S.hdri_blur = FloatProperty(
        name="Blur", description=("Blurs the whole HDRI (base image and lights) by jittering the lookup direction. "
                                  "Degrees; the result is noisy until enough render samples accumulate"),
        default=0.0, min=0.0, max=90.0, precision=2, update=on_update)
    S.hdri_rotation = FloatVectorProperty(
        name="Rotation", description="Spin the whole HDRI (base image and lights) around the vertical axis "
                                     "(only Z is used)",
        subtype='EULER', unit='ROTATION', size=3, default=(0.0, 0.0, 0.0), update=on_update)
    S.hdri_canvas_init = BoolProperty(default=False)
    S.hdri_show_rotation = BoolProperty(
        name="Show Rotation in Editor", default=True,
        description="Show the HDRI rotation in the 2D editor (Z spin) and in the preview",
        update=_on_show_rotation)
    S.hdri_use_markers = BoolProperty(
        name="Switch Scenes at Markers", default=True,
        description="During playback and rendering, switch to the HDRI scene linked to the last marker reached")
    S.hdri_key_only_changed = BoolProperty(
        name="Only Changed", default=True,
        description="Key Light (and auto-key in the 2D editor) only key the properties whose value changed")
    S.hdri_show_preview = BoolProperty(name="Show Preview", default=True,
                                       update=lambda self, ctx: request_preview(force=True))
    S.hdri_preview_live = BoolProperty(
        name="Live Preview", description="Update the preview while you edit. Turn off to freeze it "
                                         "(use the refresh button to update it once)",
        default=True, update=lambda self, ctx: request_preview(force=True))
    S.hdri_cam_mode = EnumProperty(
        name="Camera Sees",
        items=[('VISIBLE', "Same as Lighting", "Camera sees the HDRI (no Light Path mix)"),
               ('COLOR', "Solid Color", "Camera rays see a flat colour; lighting still comes from the HDRI")],
        default='VISIBLE', update=on_update)
    S.hdri_cam_color = FloatVectorProperty(name="Camera Color", subtype='COLOR', default=(0.0, 0.0, 0.0, 1.0),
                                           size=4, min=0.0, max=1.0, update=on_update)
    S.hdri_pins = CollectionProperty(type=HDRIPinItem)
    S.hdri_active_pin_index = IntProperty(default=0)
    S.hdri_canvas_x = FloatProperty(default=100.0)
    S.hdri_canvas_y = FloatProperty(default=100.0)
    S.hdri_canvas_w = FloatProperty(name="Canvas Size", default=800.0, min=100.0, max=8000.0)
    S.hdri_presets = CollectionProperty(type=HDRIPresetItem)
    S.hdri_active_preset_index = IntProperty(default=0, update=_on_scene_select)
    S.hdri_scene_current = IntProperty(default=-1, options={'HIDDEN'})
    request_preview()


def unregister():
    """Undo register(): handlers, previews, classes and scene properties (saved data is kept)."""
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
