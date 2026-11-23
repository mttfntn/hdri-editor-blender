# SPDX-License-Identifier: GPL-3.0-or-later
"""Animated positions and all-scenes files across the two versions: keyframes survive, and an
import opens the scene that was active at export. Octane itself is not needed."""
import os, sys, json, importlib.util, tempfile, traceback
import bpy

HERE = tempfile.mkdtemp(prefix="hdri_editor_test_")   # output files
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
fails = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        fails.append(msg)


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def curves(scene):
    out = {}
    ad = scene.animation_data
    if ad and ad.action:
        for col in cyc._fcurve_collections(ad.action):
            for fc in col:
                out[(fc.data_path, fc.array_index)] = [(round(k.co[0]), round(k.co[1], 4)) for k in fc.keyframe_points]
    return out


try:
    cyc = load(os.path.join(ROOT, "hdri_editor", "__init__.py"), "hdri_editor"); cyc.register()
    octm = load(os.path.join(ROOT, "hdri_editor_octane", "__init__.py"), "hdri_editor_octane"); octm.register()
    sc = bpy.context.scene
    if sc.world is None:
        sc.world = bpy.data.worlds.new("W")

    # Cycles: two lights, first one animated with Key Light (u 0.2 @1 -> 0.8 @30), second static
    a = sc.hdri_pins.add(); a.name = "Moving"; a.u, a.v = 0.2, 0.6
    b = sc.hdri_pins.add(); b.name = "Static"; b.u, b.v = 0.7, 0.3
    cyc.sync_world_nodes(sc, force=True)
    sc.hdri_active_pin_index = 0
    sc.frame_set(1); bpy.ops.hdri.key_pin()
    sc.frame_set(30); a.u, a.v = 0.8, 0.45; bpy.ops.hdri.key_pin()
    sc.frame_set(15)
    want15 = (round(sc.hdri_pins[0].u, 4), round(sc.hdri_pins[0].v, 4))
    print("INFO cycles curves:", {k: v for k, v in curves(sc).items() if k[0].startswith("hdri_pins")})
    print("INFO cycles at frame 15:", want15, "static:", (sc.hdri_pins[1].u, sc.hdri_pins[1].v))

    path = os.path.join(HERE, "anim_cyc.json")
    bpy.ops.hdri.export_json('EXEC_DEFAULT', filepath=path)
    doc = json.load(open(path))
    pins = doc["scenes"][0]["data"]["pins"]
    print("INFO json u/v:", [(p["name"], p["u"], p["v"], bool(p.get("anim"))) for p in pins])

    bpy.ops.hdrio.import_json('EXEC_DEFAULT', filepath=path)
    oc = curves(sc)
    print("INFO octane curves:", {k: v for k, v in oc.items() if k[0].startswith("hdrio_pins")})
    got15 = (round(sc.hdrio_pins[0].u, 4), round(sc.hdrio_pins[0].v, 4))
    check(got15 == want15, f"animated light at frame 15: octane {got15} vs cycles {want15}")
    check(abs(sc.hdrio_pins[1].u - 0.7) < 1e-4 and abs(sc.hdrio_pins[1].v - 0.3) < 1e-4,
          f"static light: ({sc.hdrio_pins[1].u:.4f}, {sc.hdrio_pins[1].v:.4f}) want (0.7, 0.3)")
    for f, want in ((1, (0.2, 0.6)), (30, (0.8, 0.45))):
        sc.frame_set(f)
        got = (round(sc.hdrio_pins[0].u, 4), round(sc.hdrio_pins[0].v, 4))
        check(got == want, f"frame {f}: octane {got} want {want}")
        gotc = (round(sc.hdri_pins[0].u, 4), round(sc.hdri_pins[0].v, 4))
        check(gotc == want, f"frame {f}: cycles still {gotc} want {want}")

    # Export ALL with several scenes: which scene does the import show?
    sc.frame_set(1)
    bpy.ops.hdri.scene_add('EXEC_DEFAULT')                 # Cycles scene 1 = current setup
    sc.hdri_scene_current
    bpy.ops.hdri.scene_add('EXEC_DEFAULT', empty=True)     # scene 2
    c = sc.hdri_pins.add(); c.name = "Second"; c.u = 0.33; c.v = 0.77
    cyc.sync_world_nodes(sc)
    path2 = os.path.join(HERE, "all_cyc.json")
    bpy.ops.hdri.export_json('EXEC_DEFAULT', filepath=path2, which='ALL')
    bpy.ops.hdrio.import_json('EXEC_DEFAULT', filepath=path2)
    shown = [(p.name, round(p.u, 3), round(p.v, 3)) for p in sc.hdrio_pins]
    check(shown == [("Second", 0.33, 0.77)], f"ALL import opens the scene that was active: {shown}")
    # and the other way: Octane ALL export -> Cycles import opens Octane's active scene
    sc.hdrio_active_preset_index = len(sc.hdrio_presets) - 2     # click the imported first scene
    want = [(p.name, round(p.u, 3)) for p in sc.hdrio_pins]
    path3 = os.path.join(HERE, "all_oct.json")
    bpy.ops.hdrio.export_json('EXEC_DEFAULT', filepath=path3, which='ALL')
    bpy.ops.hdri.import_json('EXEC_DEFAULT', filepath=path3)
    got = [(p.name, round(p.u, 3)) for p in sc.hdri_pins]
    check(got == want, f"Octane ALL -> Cycles opens Octane's active scene: {got} want {want}")
except Exception:
    traceback.print_exc()
    fails.append("exception")
print("RESULT:", "OK" if not fails else f"{len(fails)} FAIL")
sys.stdout.flush()
if fails:
    sys.exit(1)
