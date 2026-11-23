# SPDX-License-Identifier: GPL-3.0-or-later
"""Inside Blender: run a fixed, broad set of setups through one add-on file and save what it produces.

Usage (normally started by tests/compare_behaviour.py):
    blender -b --python tests/fingerprint.py -- <add-on .py file> <cycles|octane> <output .npz>

For each setup it records the sidebar preview, the full software map with rotation (and, for the Octane
version, render_map), the World node graph (node types, labels, links, every input value) and the
stored setup data (preset_capture with light ids normalised). compare_behaviour.py diffs two outputs.
"""
import importlib.util
import json
import math
import random
import sys

import bpy
import numpy as np

path, which, out = sys.argv[sys.argv.index("--") + 1:][:3]
P = "hdri_" if which == "cycles" else "hdrio_"
spec = importlib.util.spec_from_file_location("hdri_fp", path)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.register()
try:
    import addon_utils
    have_octane = which == "octane" and addon_utils.enable("octane", default_set=True) is not None
except Exception:
    have_octane = False

sc = bpy.context.scene
sc.world = sc.world or bpy.data.worlds.new("World")
tex = bpy.data.images.new("fp_tex", 16, 8, alpha=True, float_buffer=True)
tex.pixels.foreach_set(np.random.default_rng(1).random(16 * 8 * 4).astype(np.float32))
bg_img = bpy.data.images.new("fp_bg", 64, 32, float_buffer=True)
bg_img.pixels.foreach_set(np.random.default_rng(2).random(64 * 32 * 4).astype(np.float32))


def value(v):
    if isinstance(v, (bool, int, str)) or v is None:
        return v
    if isinstance(v, float):
        return round(v, 6)
    try:
        return [round(float(x), 6) for x in v]
    except TypeError:
        return str(v)


def graph():
    t = sc.world.node_tree
    nodes = []
    for n in sorted(t.nodes, key=lambda n: n.name):
        ins = []
        for s in n.inputs:
            ins.append([s.identifier, value(getattr(s, "default_value", None)) if not s.is_linked else "linked"])
        props = {k: value(getattr(n, k)) for k in ("operation", "blend_type", "interpolation_type", "clamp", "label")
                 if hasattr(n, k)}
        nodes.append([n.name, n.bl_idname, props, ins])
    links = sorted([l.from_node.name, l.from_socket.identifier, l.to_node.name, l.to_socket.identifier] for l in t.links)
    return {"nodes": nodes, "links": links}


def capture():
    d = m.preset_capture(sc)
    uids = {p["uid"]: f"uid{i}" for i, p in enumerate(d["pins"])}
    txt = json.dumps(d, sort_keys=True)
    for u, r in uids.items():
        txt = txt.replace(u, r)
    return txt


rng = random.Random(7)
results = {}
graphs = {}
for case in range(14):
    pins = getattr(sc, P + "pins")
    pins.clear()
    setattr(sc, P + "bg_mode", ('COLOR', 'GRADIENT', 'IMAGE')[case % 3])
    setattr(sc, P + "image", bg_img)
    setattr(sc, P + "base_color", (rng.random(), rng.random(), rng.random(), 1.0))
    setattr(sc, P + "base_strength", 0.3 + rng.random())
    setattr(sc, P + "lights_strength", 0.5 + rng.random())
    setattr(sc, P + "strength", 0.5 + rng.random())
    setattr(sc, P + "rotation", (0.0, 0.0, math.radians(rng.choice([0, 0, 37, -120, 200]))))
    setattr(sc, P + "cam_mode", ('VISIBLE', 'COLOR')[case % 2])
    setattr(sc, P + "show_rotation", case % 4 != 3)
    for k in range(1 + case % 4):
        p = pins.add()
        p.name = f"L{k}"
        p.shape = rng.choice(['CIRCLE', 'RECT'])
        p.blend_mode = rng.choice(['LIGHT', 'ADD', 'MIX', 'MULTIPLY', 'SUBTRACT'])
        p.fill = rng.choice(['SOLID', 'GRADIENT', 'SCRIM'])
        p.gradient_type = rng.choice(['HORIZONTAL', 'VERTICAL', 'RADIAL'])
        p.u, p.v = rng.random(), 0.15 + 0.7 * rng.random()
        p.radius, p.aspect, p.rotation = 5 + 40 * rng.random(), 0.4 + 2 * rng.random(), rng.uniform(-90, 90)
        p.falloff = rng.random()
        p.falloff_mode = rng.choice(['FROM_EDGE', 'OUTSIDE', 'CENTERED'])
        p.falloff_curve = rng.choice(['LINEAR', 'SMOOTH', 'SMOOTHER'])
        p.intensity = 0.5 + 6 * rng.random()
        p.color = (rng.random(), rng.random(), rng.random())
        p.scrim_x, p.scrim_y = rng.uniform(-1, 1), rng.uniform(-1, 1)
        p.scrim_size, p.scrim_softness, p.scrim_base = 0.2 + rng.random(), rng.random(), 0.2 * rng.random()
        p.mute = rng.random() < 0.15
        if rng.random() < 0.3:
            p.image = tex
    m.sync_world_nodes(sc, force=True)
    l, r, full = m.render_preview(sc)
    src = m.eval_sources(np, sc, preview=False)
    mp = m.evaluate_hdri(np, sc, 256, 128, 0, 128, src, rot=m.world_rotation(sc))
    results[f"c{case}_preview"] = full
    results[f"c{case}_map"] = mp
    if which == "octane":
        results[f"c{case}_render_map"] = m.render_map(sc, 256)
    if which == "cycles" or have_octane:
        g = json.dumps(graph())
        for i, pin in enumerate(getattr(sc, P + "pins")):   # light ids are random: normalise them
            g = g.replace(pin.uid, f"uid{i}")
        g = json.loads(g)
        g["nodes"].sort(key=lambda n: n[0])   # sort again: the original order followed the random ids
        graphs[f"c{case}"] = g
    graphs[f"c{case}_capture"] = capture()

np.savez_compressed(out, **results)
with open(out + ".json", "w", encoding="utf-8") as f:
    json.dump(graphs, f, sort_keys=True)
print("FINGERPRINT", which, len(results), "arrays", len(graphs), "graphs/captures", "octane" if have_octane else "")
