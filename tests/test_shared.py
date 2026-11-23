# SPDX-License-Identifier: GPL-3.0-or-later
"""Features shared by both add-ons (run once per add-on: `-- cycles` or `-- octane`).

Preview, EXR / HDR bake against the software renderer, HDRI scenes (switching, keyframes, revert-free
storage, remove / duplicate, save handler), JSON export / import within one version, scrim behaviour.
Octane itself is not needed: the Octane version's shared code runs without it.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bpy  # noqa: E402
import numpy as np  # noqa: E402
from common import PREFIX, TMP, args, check, load, run  # noqa: E402

WHICH = args()[0]
P = PREFIX[WHICH]


def g(obj, name):
    return getattr(obj, P + name)


def s(obj, name, value):
    setattr(obj, P + name, value)


def pixels(path):
    img = bpy.data.images.load(path, check_existing=False)
    px = np.empty(img.size[0] * img.size[1] * 4, dtype=np.float32)
    img.pixels.foreach_get(px)
    return img.size, px.reshape(img.size[1], img.size[0], 4)[..., :3]


def main():
    m = load(WHICH)
    ops = getattr(bpy.ops, P[:-1])
    sc = bpy.context.scene
    sc.world = sc.world or bpy.data.worlds.new("World")
    tex = bpy.data.images.new("tex_test", 32, 16, alpha=True)
    for shape, image, fill in (('CIRCLE', None, 'SOLID'), ('RECT', None, 'GRADIENT'), ('CIRCLE', tex, 'SOLID'),
                               ('RECT', tex, 'SCRIM')):
        p = g(sc, "pins").add()
        p.name, p.shape, p.image, p.fill = shape, shape, image, fill
        p.u = 0.15 + 0.2 * len(g(sc, "pins"))
    s(sc, "bg_mode", 'GRADIENT')
    m.sync_world_nodes(sc, force=True)
    check(m.find_ramp(sc, "bg") is not None and m.find_ramp(sc, g(sc, "pins")[1].uid) is not None, "gradient ramps exist")

    # preview and bake follow the software renderer
    l, r, full = m.render_preview(sc)
    check(full.shape == (192, 384, 4) and l.shape == (192, 192, 4), "preview arrays")
    exr = os.path.join(TMP, "bake.exr")
    res = ops.bake('EXEC_DEFAULT', filepath=exr, resolution='1024')
    size, px = pixels(exr)
    ref = m.evaluate_hdri(np, sc, 1024, 512, 0, 512, m.eval_sources(np, sc, preview=False))
    check(res == {'FINISHED'} and tuple(size) == (1024, 512) and float(np.abs(px - ref).max()) < 1e-3,
          "EXR bake = software renderer")
    hdr = os.path.join(TMP, "bake.hdr")
    check(ops.bake('EXEC_DEFAULT', filepath=hdr, resolution='1024', file_format='HDR') == {'FINISHED'}
          and os.path.exists(hdr), "HDR bake written")

    # HDRI scenes: A (with keyframes) and B (scrim), switching restores everything
    pin1 = g(sc, "pins")[1]
    pin1.keyframe_insert("radius", frame=1)
    pin1.radius = 40.0
    pin1.keyframe_insert("radius", frame=20)
    sc.frame_set(1)
    ops.scene_add('EXEC_DEFAULT')
    check(g(sc, "scene_current") == 0 and len(g(sc, "presets")) == 1, "scene A created")
    snap_a = m.preset_capture(sc)
    ops.scene_add('EXEC_DEFAULT', empty=True)
    check(len(g(sc, "pins")) == 0 and g(sc, "scene_current") == 1, "empty scene B active")
    p = g(sc, "pins").add()
    p.name, p.shape, p.fill, p.scrim_x = "Scrim 1", 'RECT', 'SCRIM', 0.6
    s(sc, "active_preset_index", 0)
    check(g(sc, "scene_current") == 0, "clicking A switches to it")
    check(json.dumps(m.preset_capture(sc), sort_keys=True) == json.dumps(snap_a, sort_keys=True),
          "scene A restored exactly (lights, gradients, keyframes)")
    sc.frame_set(20)
    moving = [q for q in g(sc, "pins") if q.uid == snap_a["pins"][1]["uid"]][0]
    check(abs(moving.radius - 40.0) < 1e-3, "restored animation plays")
    sc.frame_set(1)
    s(sc, "active_preset_index", 1)
    check(len(g(sc, "pins")) == 1 and abs(g(sc, "pins")[0].scrim_x - 0.6) < 1e-6, "back to B (scrim kept)")

    # JSON within this version: export all, import opens the scene that was active
    path = os.path.join(TMP, "setup.json")
    check(ops.export_json('EXEC_DEFAULT', filepath=path, which='ALL') == {'FINISHED'}, "export all scenes")
    doc = json.load(open(path, encoding="utf-8"))
    check(doc["format"] == m.SETUP_FORMAT and len(doc["scenes"]) == 2 and doc["active"] == 1, "JSON content")
    check(doc["version"] == m.addon_version() and doc["version"].count(".") == 2, "JSON records the add-on version")
    n0 = len(g(sc, "presets"))
    ops.import_json('EXEC_DEFAULT', filepath=path)
    check(len(g(sc, "presets")) == n0 + 2 and g(sc, "scene_current") == n0 + 1, "import opens the active scene (B)")

    ops.scene_remove('EXEC_DEFAULT')
    check(0 <= g(sc, "scene_current") < len(g(sc, "presets")), "removing the current scene loads a neighbour")
    ops.scene_duplicate('EXEC_DEFAULT')
    check(g(sc, "presets")[g(sc, "scene_current")].name.endswith("copy"), "duplicate switches to the copy")
    s(sc, "strength", 2.5)
    m._on_save_pre()
    d = m.scene_data(g(sc, "presets")[g(sc, "scene_current")])
    check(abs(d["scene"]["hdri_strength"] - 2.5) < 1e-6, "saving stores the live setup (shared JSON keys)")

    # scrim: hotspot at the orange handle, nothing outside the area
    g(sc, "pins").clear()
    s(sc, "bg_mode", 'COLOR')
    s(sc, "base_color", (0, 0, 0, 1))
    for shape in ('RECT', 'CIRCLE'):
        g(sc, "pins").clear()
        p = g(sc, "pins").add()
        p.shape, p.u, p.v, p.radius, p.aspect, p.rotation = shape, 0.5, 0.5, 30, 1.5, 20
        p.falloff, p.fill, p.scrim_x, p.scrim_y = 0.0, 'SCRIM', 0.6, 0.3
        p.scrim_size, p.scrim_softness, p.scrim_base = 0.5, 0.9, 0.0
        m.sync_world_nodes(sc, force=True)
        su, sv = m.scrim_point(p)
        ox, oy = m.scrim_offset_from_uv(p, su, sv)
        check(abs(ox - 0.6) < 1e-3 and abs(oy - 0.3) < 1e-3, f"{shape}: handle round-trip ({ox:.4f}, {oy:.4f})")
        W, H = 720, 360
        lum = m.evaluate_hdri(np, sc, W, H, 0, H, m.eval_sources(np, sc, preview=False)).sum(axis=-1)
        yy, xx = np.unravel_index(np.argmax(lum), lum.shape)
        bu, bv = (xx + 0.5) / W, (yy + 0.5) / H
        check(abs(bu - su) < 0.02 and abs(bv - sv) < 0.03, f"{shape}: brightest point at the hotspot")
        p.fill = 'SOLID'
        solid = m.evaluate_hdri(np, sc, W, H, 0, H, m.eval_sources(np, sc, preview=False)).sum(axis=-1)
        p.fill = 'SCRIM'
        check(float(lum[solid <= 1e-6].max()) <= 1e-6, f"{shape}: no light outside the area")
        check(float(lum.max()) > 0.5 * float(solid.max()), f"{shape}: hotspot reaches full brightness")
    m.unregister()


run(main)
