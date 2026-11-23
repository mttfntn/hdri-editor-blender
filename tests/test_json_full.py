# SPDX-License-Identifier: GPL-3.0-or-later
"""Every light and scene setting survives JSON export / import in all four directions
(Cycles <-> Octane version, and each version with itself). Octane itself is not needed."""
import os, sys, math, importlib.util, tempfile, traceback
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


PIN_VALUES = [   # two lights, every setting away from its default
    dict(name="KeyLight", shape='RECT', blend_mode='MIX', mute=True, u=0.137, v=0.712, radius=27.5, aspect=1.85,
         rotation=33.0, falloff=0.61, falloff_mode='CENTERED', falloff_curve='SMOOTHER', intensity=7.25,
         color=(0.9, 0.4, 0.2), fill='SCRIM', gradient_type='RADIAL', scrim_x=0.45, scrim_y=-0.3,
         scrim_size=1.3, scrim_softness=0.55, scrim_base=0.2),
    dict(name="RimLight", shape='CIRCLE', blend_mode='SUBTRACT', mute=False, u=0.861, v=0.244, radius=9.0,
         aspect=0.6, rotation=-70.0, falloff=0.12, falloff_mode='OUTSIDE', falloff_curve='SMOOTH', intensity=0.8,
         color=(0.1, 0.5, 1.0), fill='GRADIENT', gradient_type='HORIZONTAL', scrim_x=0.0, scrim_y=0.0,
         scrim_size=0.8, scrim_softness=0.8, scrim_base=0.05),
]
SCENE_VALUES = dict(bg_mode='GRADIENT', base_color=(0.2, 0.1, 0.05, 1.0), base_strength=0.7, lights_strength=1.6,
                    strength=2.2, blur=3.5, rotation=(0.1, 0.2, 1.3), cam_mode='COLOR', cam_color=(0.3, 0.6, 0.9, 1.0))


def setup(scene, pre, sync):
    pins = getattr(scene, pre + "pins")
    pins.clear()
    for vals in PIN_VALUES:
        p = pins.add()
        for k, v in vals.items():
            setattr(p, k, v)
    for k, v in SCENE_VALUES.items():
        setattr(scene, pre + k, v)
    setattr(scene, pre + "active_pin_index", 1)
    sync(scene, force=True)


def same(a, b):
    if isinstance(a, str) or isinstance(b, str) or isinstance(a, bool):
        return a == b
    if hasattr(a, "__len__"):
        return len(a) == len(b) and all(abs(x - y) < 1e-4 for x, y in zip(a, b))
    return abs(a - b) < 1e-4


def compare(scene, pre, label):
    pins = getattr(scene, pre + "pins")
    check(len(pins) == len(PIN_VALUES), f"{label}: {len(pins)} lights")
    bad = []
    for i, vals in enumerate(PIN_VALUES):
        if i >= len(pins):
            break
        for k, v in vals.items():
            got = getattr(pins[i], k)
            got = tuple(got) if hasattr(got, "__len__") and not isinstance(got, str) else got
            if not same(got, v):
                bad.append(f"light{i}.{k}={got!r} (want {v!r})")
    for k, v in SCENE_VALUES.items():
        got = getattr(scene, pre + k)
        got = tuple(got) if hasattr(got, "__len__") and not isinstance(got, str) else got
        if not same(got, v):
            bad.append(f"{k}={got!r} (want {v!r})")
    if getattr(scene, pre + "active_pin_index") != 1:
        bad.append("active light")
    check(not bad, f"{label}: every parameter restored" + ("" if not bad else "  LOST: " + "; ".join(bad)))


try:
    cyc = load(os.path.join(ROOT, "hdri_editor", "__init__.py"), "hdri_editor"); cyc.register()
    octm = load(os.path.join(ROOT, "hdri_editor_octane", "__init__.py"), "hdri_editor_octane"); octm.register()
    sc = bpy.context.scene
    if sc.world is None:
        sc.world = bpy.data.worlds.new("W")

    # Cycles -> JSON -> Octane
    setup(sc, "hdri_", cyc.sync_world_nodes)
    compare(sc, "hdri_", "Cycles setup itself")
    path = os.path.join(HERE, "full_cyc.json")
    bpy.ops.hdri.export_json('EXEC_DEFAULT', filepath=path)
    bpy.ops.hdrio.import_json('EXEC_DEFAULT', filepath=path)
    compare(sc, "hdrio_", "Cycles -> Octane")

    # Octane -> JSON -> Cycles
    sc.hdri_pins.clear()
    setup(sc, "hdrio_", octm.sync_world_nodes)
    path2 = os.path.join(HERE, "full_oct.json")
    bpy.ops.hdrio.export_json('EXEC_DEFAULT', filepath=path2)
    bpy.ops.hdri.import_json('EXEC_DEFAULT', filepath=path2)
    compare(sc, "hdri_", "Octane -> Cycles")

    # each version with itself
    bpy.ops.hdri.import_json('EXEC_DEFAULT', filepath=path)
    compare(sc, "hdri_", "Cycles -> Cycles")
    bpy.ops.hdrio.import_json('EXEC_DEFAULT', filepath=path2)
    compare(sc, "hdrio_", "Octane -> Octane")
except Exception:
    traceback.print_exc()
    fails.append("exception")
print("RESULT:", "OK" if not fails else f"{len(fails)} FAIL")
sys.stdout.flush()
if fails:
    sys.exit(1)
