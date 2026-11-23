# SPDX-License-Identifier: GPL-3.0-or-later
"""The Octane version with OctaneBlender: world graph wiring, live-then-final map equal to the software
renderer, rotation / blur in the map, Power-only strength, camera colour, render handler, JSON with the
Cycles version, Import from Cycles (add-on on and off), bake. Reports SKIP without OctaneBlender."""
import os, sys, json, math, importlib.util, tempfile, traceback, time
import bpy, addon_utils
import numpy as np

HERE = tempfile.mkdtemp(prefix="hdri_editor_test_")   # output files
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OCT = os.path.join(ROOT, "hdri_editor_octane", "__init__.py")
CYC = os.path.join(ROOT, "hdri_editor", "__init__.py")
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


def run_map(m):
    """Drive the map timer to completion (no waiting for the settle delay)."""
    for _ in range(100000):
        r = m._map_timer()
        if r is None:
            return
    raise RuntimeError("map timer never finished")


def map_pixels(m):
    img = bpy.data.images[m.MAP_IMAGE]
    w, h = img.size
    px = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(px)
    return px.reshape(h, w, 4)[..., :3]


try:
    try:
        have = addon_utils.enable("octane", default_set=True) is not None
    except Exception:
        have = False
    if not have:
        print("SKIP Octane world tests: OctaneBlender not available (run tests/run.py --octane DIR)")
        print("RESULT: OK")
        sys.stdout.flush()
        sys.exit(0)
    check(True, "Octane add-on enabled")
    cyc = load(CYC, "hdri_editor"); cyc.register()
    m = load(OCT, "hdri_editor_octane"); m.register()
    check(True, "Cycles and Octane HDRI Editors registered side by side")
    m.MAP_SETTLE = 0.0

    sc = bpy.context.scene
    if sc.world is None:
        sc.world = bpy.data.worlds.new("World")

    # ---- a setup made with the Cycles version (to import later)
    p = sc.hdri_pins.add(); p.name = "CycKey"; p.shape = 'RECT'; p.fill = 'SCRIM'; p.scrim_x = 0.4; p.u = 0.3
    p = sc.hdri_pins.add(); p.name = "CycFill"; p.fill = 'GRADIENT'; p.gradient_type = 'RADIAL'; p.blend_mode = 'MIX'
    sc.hdri_bg_mode = 'GRADIENT'
    cyc.sync_world_nodes(sc, force=True)
    cyc_json = os.path.join(HERE, "cycles_setup.json")
    bpy.ops.hdri.export_json('EXEC_DEFAULT', filepath=cyc_json)

    # ---- Octane setup
    img_tex = bpy.data.images.new("tex_test", 32, 16, alpha=True, float_buffer=True)
    sc.hdrio_map_res = '1024'
    sc.hdrio_map_live_res = '512'
    for name, shape, u, v, fill in (("Key", 'CIRCLE', 0.3, 0.6, 'SOLID'), ("Strip", 'RECT', 0.6, 0.55, 'SCRIM'),
                                     ("Glow", 'CIRCLE', 0.8, 0.4, 'GRADIENT')):
        q = sc.hdrio_pins.add(); q.name, q.shape, q.u, q.v, q.fill = name, shape, u, v, fill
    sc.hdrio_pins[1].scrim_x = 0.5
    sc.hdrio_pins[0].image = img_tex
    sc.hdrio_bg_mode = 'GRADIENT'
    m.sync_world_nodes(sc, force=True)
    t = sc.world.node_tree
    out, env, mp, sph = (t.nodes.get(m.OCT_PREFIX + k) for k in ("Out", "Env", "Map", "Spherical"))
    check(all(n is not None for n in (out, env, mp, sph)), "Octane nodes created")
    check(env.outputs[0].links and env.outputs[0].links[0].to_socket == out.inputs["Environment"]
          and mp.outputs[0].links[0].to_node == env and sph.outputs[0].links[0].to_node == mp,
          "Spherical -> RGB image -> Texture environment -> World Output (Environment)")
    check(mp.image is not None and mp.image.name == m.MAP_IMAGE, "map image assigned to the Octane image node")
    check(m.find_ramp(sc, "bg") is not None and m.find_ramp(sc, sc.hdrio_pins[2].uid) is not None,
          "gradient ramps live in the world tree")
    check(any(n.bl_idname == 'ShaderNodeOutputWorld' for n in t.nodes), "existing Cycles world nodes kept")

    sizes = []
    orig_write = m.write_map
    def spy(scene, col):
        sizes.append(col.shape[1])
        orig_write(scene, col)
    m.write_map = spy
    run_map(m)
    check(sizes == [512, 1024], f"live map first, then final resolution: {sizes}")
    ref = m.render_map(sc, 1024)
    px = map_pixels(m)
    check(px.shape == (512, 1024, 3) and float(np.abs(px - ref).max()) < 1e-4, "final map pixels = evaluator")

    # overall strength only changes the Power socket, no new map
    sizes.clear()
    sc.hdrio_strength = 2.5
    run_map(m)
    check(sizes == [] and abs(env.inputs["Power"].default_value - 2.5) < 1e-6, "strength -> Power only (no map)")

    # rotation: 90 degrees around Z = map shifted by a quarter turn
    base_map = m.render_map(sc, 1024)
    sc.hdrio_rotation = (0.0, 0.0, math.radians(90.0))
    rot_map = m.render_map(sc, 1024)
    err = float(np.abs(rot_map - np.roll(base_map, -256, axis=1)).max())
    check(err < 1e-3, f"world rotation baked into the map (Z 90 = quarter shift, err {err:.2e})")
    sc.hdrio_rotation = (0.0, 0.0, 0.0)

    # blur keeps the energy and softens peaks
    sc.hdrio_blur = 8.0
    blurred = m.render_map(sc, 1024)
    sc.hdrio_blur = 0.0
    wts = np.cos(((np.arange(512) + 0.5) / 512 - 0.5) * math.pi)[:, None, None]
    e0, e1 = float((base_map * wts).sum()), float((blurred * wts).sum())
    check(abs(e1 - e0) / e0 < 0.03 and blurred.max() < base_map.max(), f"blur keeps energy ({e1 / e0:.3f}) and softens")

    # gradient edited in the ramp widget -> new map
    sizes.clear()
    m.find_ramp(sc, "bg").color_ramp.elements[0].color = (0.4, 0.0, 0.0, 1.0)
    m.request_map()
    run_map(m)
    check(sizes, "ramp edit triggers a new map")

    # camera sees a solid colour via Octane's Visible Environment
    sc.hdrio_cam_mode = 'COLOR'
    sc.hdrio_cam_color = (0.2, 0.3, 0.4, 1.0)
    t = sc.world.node_tree
    out = t.nodes.get(m.OCT_PREFIX + "Out")
    cam = t.nodes.get(m.OCT_PREFIX + "CamColor")
    check(out.inputs["Visible Environment"].is_linked and cam is not None
          and abs(tuple(cam.a_value)[2] - 0.4) < 1e-5, "camera colour -> Visible Environment")
    sc.hdrio_cam_mode = 'VISIBLE'
    check(not sc.world.node_tree.nodes.get(m.OCT_PREFIX + "Out").inputs["Visible Environment"].is_linked,
          "camera colour off again")

    # render handler makes the final map synchronously
    sc.hdrio_pins[0].radius = 33.0
    m._on_render_pre(sc)
    check(m._MAP["final"] and map_pixels(m).shape == (512, 1024, 3)
          and float(np.abs(map_pixels(m) - m.render_map(sc, 1024)).max()) < 1e-4, "render_pre: final map, up to date")

    # scenes + JSON interchange with the Cycles version
    bpy.ops.hdrio.scene_add('EXEC_DEFAULT')
    bpy.ops.hdrio.import_json('EXEC_DEFAULT', filepath=cyc_json)
    names = [q.name for q in sc.hdrio_pins]
    check(names == ["CycKey", "CycFill"] and sc.hdrio_bg_mode == 'GRADIENT' and sc.hdrio_pins[0].fill == 'SCRIM'
          and abs(sc.hdrio_pins[0].scrim_x - 0.4) < 1e-6, f"JSON from the Cycles version loads: {names}")
    oct_json = os.path.join(HERE, "octane_setup.json")
    bpy.ops.hdrio.export_json('EXEC_DEFAULT', filepath=oct_json)
    doc = json.load(open(oct_json))
    check("hdri_bg_mode" in doc["scenes"][0]["data"]["scene"], "Octane export uses the shared JSON keys")
    bpy.ops.hdri.import_json('EXEC_DEFAULT', filepath=oct_json)
    check([q.name for q in sc.hdri_pins] == ["CycKey", "CycFill"], "Cycles version reads the Octane export")
    sc.hdrio_active_preset_index = 0
    check([q.name for q in sc.hdrio_pins] == ["Key", "Strip", "Glow"], "switch back to the first Octane scene")

    # import straight from the Cycles add-on data in the scene
    n_before = len(sc.hdrio_presets)
    bpy.ops.hdrio.import_cycles('EXEC_DEFAULT')
    check(len(sc.hdrio_presets) > n_before and [q.name for q in sc.hdrio_pins] == ["CycKey", "CycFill"]
          and sc.hdrio_pins[1].blend_mode == 'MIX' and sc.hdrio_pins[1].gradient_type == 'RADIAL',
          "Import from Cycles HDRI Editor (enums, scrim, gradient)")
    m.sync_world_nodes(sc, force=True)
    check(m.find_ramp(sc, sc.hdrio_pins[1].uid) is not None, "imported gradient ramp present")

    # same import with the Cycles add-on switched OFF (its data is still saved in the scene)
    cyc.unregister()
    check("hdri_pins" not in bpy.types.Scene.bl_rna.properties, "Cycles add-on now off")
    sc.hdrio_active_preset_index = 0
    n_before = len(sc.hdrio_presets)
    res = bpy.ops.hdrio.import_cycles('EXEC_DEFAULT')
    check(res == {'FINISHED'} and len(sc.hdrio_presets) > n_before
          and [q.name for q in sc.hdrio_pins] == ["CycKey", "CycFill"] and sc.hdrio_pins[0].fill == 'SCRIM',
          "Import from Cycles works with the Cycles add-on disabled")
    check("hdri_pins" not in bpy.types.Scene.bl_rna.properties, "temporary definitions removed again")

    # bake (rotation + blur included)
    bake = os.path.join(HERE, "oct_bake.exr")
    sc.hdrio_rotation = (0, 0, math.radians(45))
    res = bpy.ops.hdrio.bake('EXEC_DEFAULT', filepath=bake, resolution='1024')
    img = bpy.data.images.load(bake, check_existing=False)
    bp = np.empty(1024 * 512 * 4, dtype=np.float32); img.pixels.foreach_get(bp)
    bp = bp.reshape(512, 1024, 4)[..., :3]
    ref = m.render_map(sc, 1024) * sc.hdrio_strength
    check(res == {'FINISHED'} and float(np.abs(bp - ref).max()) < 1e-3, "bake = Octane map x strength")

    m.unregister()
    check(True, "unregistered cleanly")
except Exception:
    traceback.print_exc()
    fails.append("exception")
print("RESULT:", "OK" if not fails else f"{len(fails)} FAIL")
sys.stdout.flush()
if fails:
    sys.exit(1)
