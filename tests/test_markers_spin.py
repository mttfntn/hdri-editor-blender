# SPDX-License-Identifier: GPL-3.0-or-later
"""HDRI scenes switched at timeline markers, and the HDRI spin (Z rotation), once per add-on:
`-- cycles` or `-- octane`. The Octane render-at-marker check runs only when OctaneBlender is present."""
import os, sys, math, json, importlib.util, tempfile, traceback
import bpy
import numpy as np

HERE = tempfile.mkdtemp(prefix="hdri_editor_test_")   # output files
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WHICH = sys.argv[sys.argv.index("--") + 1]
P = "hdri_" if WHICH == "cycles" else "hdrio_"
FILE = {"cycles": "hdri_editor", "octane": "hdri_editor_octane"}[WHICH]
fails = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + f"[{WHICH}] " + msg)
    if not cond:
        fails.append(msg)


def g(obj, name):
    return getattr(obj, P + name)


try:
    have_octane = False
    if WHICH == "octane":
        import addon_utils
        try:
            have_octane = addon_utils.enable("octane", default_set=True) is not None
        except Exception:
            have_octane = False
    spec = importlib.util.spec_from_file_location(FILE, os.path.join(ROOT, FILE, "__init__.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); m.register()
    ops = getattr(bpy.ops, P[:-1])
    if WHICH == "octane":
        m.MAP_SETTLE = 0.0
    sc = bpy.context.scene
    if sc.world is None:
        sc.world = bpy.data.worlds.new("World")
    sc.frame_start, sc.frame_end = 1, 100

    # scene A: one light keyed u 0.1 @1 -> 0.4 @40, rotation Z keyed 0 @1 -> 90 @40
    pins = g(sc, "pins")
    a = pins.add(); a.name = "A_light"; a.u, a.v = 0.1, 0.6
    m.sync_world_nodes(sc, force=True)
    sc.frame_set(1)
    a.keyframe_insert("u", frame=1)
    setattr(sc, P + "rotation", (0.0, 0.0, 0.0)); sc.keyframe_insert(P + "rotation", index=2, frame=1)
    a.u = 0.4; a.keyframe_insert("u", frame=40)
    setattr(sc, P + "rotation", (0.0, 0.0, math.radians(90))); sc.keyframe_insert(P + "rotation", index=2, frame=40)
    sc.frame_set(1)
    ops.scene_add('EXEC_DEFAULT')                     # scene 0 = A
    setattr(sc, P + "active_preset_index", 0)
    ops.scene_marker('EXEC_DEFAULT')                  # marker for A at frame 1
    check(g(sc, "presets")[0].marker in sc.timeline_markers and sc.timeline_markers[g(sc, "presets")[0].marker].frame == 1,
          "Add Marker links scene A to a marker at frame 1")

    # scene B: static light at u 0.7, static rotation 30 deg
    ops.scene_add('EXEC_DEFAULT', empty=True)         # scene 1 = B (current)
    b = g(sc, "pins").add(); b.name = "B_light"; b.u, b.v = 0.7, 0.4
    setattr(sc, P + "rotation", (0.0, 0.0, math.radians(30)))
    m.sync_world_nodes(sc)
    sc.frame_set(50)
    ops.scene_marker('EXEC_DEFAULT')                  # marker for B at frame 50
    check(g(sc, "use_markers"), "switching at markers is on")

    def state():
        ps = g(sc, "pins")
        return (ps[0].name if len(ps) else None, round(ps[0].u, 4) if len(ps) else None,
                round(math.degrees(g(sc, "rotation")[2]), 3), g(sc, "scene_current"))

    sc.frame_set(60)
    s60 = state()
    check(s60[0] == "B_light" and s60[1] == 0.7 and s60[2] == 30.0 and s60[3] == 1, f"frame 60 -> scene B {s60}")
    sc.frame_set(20)
    s20 = state()
    want_u = round(0.1 + (0.4 - 0.1) * 0.0, 4)
    check(s20[0] == "A_light" and s20[3] == 0, f"frame 20 -> scene A {s20}")
    fc = m._find_fcurve(sc, P + "pins[0].u", 0)
    check(fc is not None and abs(s20[1] - round(fc.evaluate(20), 4)) < 1e-4, f"scene A light animated at frame 20 ({s20[1]})")
    rf = m._find_fcurve(sc, P + "rotation", 2)
    check(rf is not None and abs(math.radians(s20[2]) - rf.evaluate(20)) < 1e-4, "scene A rotation animated (per scene)")
    sc.frame_set(70)
    check(m._find_fcurve(sc, P + "rotation", 2) is None and state()[2] == 30.0,
          "scene B has its own static rotation (A's rotation keys gone while B is on)")
    sc.frame_set(1)
    check(state()[0] == "A_light" and state()[1] == 0.1 and state()[2] == 0.0, "frame 1 -> A at its first keys")

    # edits made in a scene survive switching away and back
    sc.frame_set(55)
    g(sc, "pins")[0].v = 0.25
    sc.frame_set(10)
    sc.frame_set(55)
    check(abs(g(sc, "pins")[0].v - 0.25) < 1e-6, "edit in scene B kept after switching away and back")

    # before the first marker -> first marker's scene; missing marker ignored; switch off
    mk_a = sc.timeline_markers[g(sc, "presets")[0].marker]
    mk_a.frame = 10
    sc.frame_set(3)
    check(state()[0] == "A_light", "before the first marker -> that marker's scene")
    sc.timeline_markers.remove(sc.timeline_markers[g(sc, "presets")[1].marker])
    sc.frame_set(80)
    check(state()[0] == "A_light", "scene whose marker was deleted is ignored")
    setattr(sc, P + "use_markers", False)
    setattr(sc, P + "active_preset_index", 1)          # manual switch to B
    sc.frame_set(20)
    check(state()[0] == "B_light", "with switching off, frame changes keep the chosen scene")
    setattr(sc, P + "use_markers", True)

    # JSON keeps the marker links
    path = os.path.join(HERE, f"markers_{WHICH}.json")
    ops.export_json('EXEC_DEFAULT', filepath=path, which='ALL')
    doc = json.load(open(path))
    check([s.get("marker") for s in doc["scenes"]][0] == g(sc, "presets")[0].marker, "JSON export stores marker links")
    n0 = len(g(sc, "presets"))
    ops.import_json('EXEC_DEFAULT', filepath=path, switch=False)
    check(g(sc, "presets")[n0].marker == g(sc, "presets")[0].marker, "JSON import restores marker links")

    # spin: the 2D editor's shifted light is exactly where the rotated map puts it
    setattr(sc, P + "use_markers", False)
    for th in (37.0, -120.0):
        setattr(sc, P + "rotation", (0.0, 0.0, math.radians(th)))
        spin = m.view_spin(sc)
        pin = g(sc, "pins")[0]
        pin.v, pin.radius, pin.mute = 0.5, 6.0, False
        vp = m._ViewPin(pin, spin)
        W, H = 1440, 720
        img = m.evaluate_hdri(np, sc, W, H, 0, H, m.eval_sources(np, sc, preview=False), rot=m.world_rotation(sc))
        lum = img.sum(axis=-1)
        yy, xx = np.unravel_index(np.argmax(lum), lum.shape)
        bu = (xx + 0.5) / W
        du = min(abs(bu - vp.u), 1 - abs(bu - vp.u))
        check(du < 0.004, f"Z {th}: 2D editor shows the light at u={vp.u:.4f}, rotated map peak at {bu:.4f}")
        check(abs(m._unspin(vp.u, spin) - pin.u) < 1e-9 or abs(abs(m._unspin(vp.u, spin) - pin.u) - 1) < 1e-9,
              "mouse position -> light position undoes the spin")
    # leftover X / Y values (old files) are ignored: only the spin counts
    setattr(sc, P + "rotation", (0.0, 0.0, math.radians(50)))
    clean = m.evaluate_hdri(np, sc, 720, 360, 0, 360, m.eval_sources(np, sc, preview=False), rot=m.world_rotation(sc))
    setattr(sc, P + "rotation", (math.radians(40), math.radians(-25), math.radians(50)))
    tilted = m.evaluate_hdri(np, sc, 720, 360, 0, 360, m.eval_sources(np, sc, preview=False), rot=m.world_rotation(sc))
    check(float(np.abs(clean - tilted).max()) < 1e-6, "X / Y rotation values are ignored (spin only)")
    if WHICH == "cycles":
        mp = sc.world.node_tree.nodes.get("HDRI_Map")
        check(mp is not None and abs(mp.inputs[2].default_value[0]) < 1e-9 and abs(mp.inputs[2].default_value[1]) < 1e-9
              and abs(mp.inputs[2].default_value[2] - math.radians(50)) < 1e-6, "Cycles Mapping node gets only Z")
    setattr(sc, P + "show_rotation", False)
    check(m.view_spin(sc) == 0.0, "Show Rotation off -> no spin in the editor")
    setattr(sc, P + "show_rotation", True)
    l, r, full = m.render_preview(sc)
    check(full.shape == (192, 384, 4), "preview renders with rotation")

    if WHICH == "octane" and not have_octane:
        print("SKIP [octane] render at a marker with the final Octane map (OctaneBlender not available)")
    if WHICH == "octane" and have_octane:   # a render at a marker gets that scene's final map
        setattr(sc, P + "use_markers", True)
        mk = sc.timeline_markers.new("B2", frame=90)
        g(sc, "presets")[1].marker = mk.name
        sc.frame_current = 95
        m._on_render_pre(sc)
        check(state()[0] == "B_light" and m._MAP["final"], "render_pre: marker scene + final Octane map")
        px = np.empty(len(bpy.data.images[m.MAP_IMAGE].pixels), dtype=np.float32)
        bpy.data.images[m.MAP_IMAGE].pixels.foreach_get(px)
        w, h = bpy.data.images[m.MAP_IMAGE].size
        ref = m.render_map(sc, w)
        check(float(np.abs(px.reshape(h, w, 4)[..., :3] - ref).max()) < 1e-4, "Octane map = scene B (rotation included)")
    m.unregister()
except Exception:
    traceback.print_exc()
    fails.append("exception")
print("RESULT:", "OK" if not fails else f"{len(fails)} FAIL")
sys.stdout.flush()
if fails:
    sys.exit(1)
