# SPDX-License-Identifier: GPL-3.0-or-later
"""Cycles / EEVEE version only: the World node network built by _rebuild / _update_values.

Checks that every light gets its own frame, that no two nodes overlap (approximate node sizes), that
gradient ramps survive rebuilds and reorders, that scrims and the spin-only rotation reach the nodes.
"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bpy  # noqa: E402
from common import check, load, run  # noqa: E402

SIZES = {'ShaderNodeMapRange': (140, 300), 'ShaderNodeVectorMath': (140, 230), 'ShaderNodeMath': (140, 180),
         'ShaderNodeMixRGB': (140, 200), 'ShaderNodeRGB': (140, 260), 'ShaderNodeTexImage': (240, 290),
         'ShaderNodeTexEnvironment': (240, 290), 'ShaderNodeMapping': (140, 400), 'ShaderNodeTexCoord': (140, 240),
         'ShaderNodeLightPath': (140, 400), 'ShaderNodeCombineXYZ': (140, 160), 'ShaderNodeSeparateXYZ': (140, 160),
         'ShaderNodeValToRGB': (240, 260)}


def overlaps(tree):
    boxes = []
    for n in tree.nodes:
        if n.bl_idname == 'NodeFrame':
            continue
        w, h = SIZES.get(n.bl_idname, (140, 150))
        x, y = n.location_absolute
        boxes.append((n.name, x, y - h, x + w, y))
    return [(a[0], b[0]) for k, a in enumerate(boxes) for b in boxes[k + 1:]
            if a[1] < b[3] and b[1] < a[3] and a[2] < b[4] and b[2] < a[4]]


def main():
    m = load("cycles")
    sc = bpy.context.scene
    sc.world = sc.world or bpy.data.worlds.new("World")
    img = bpy.data.images.new("tex_test", 32, 16, alpha=True)
    for shape, image in (('CIRCLE', None), ('RECT', None), ('CIRCLE', img), ('RECT', img)):
        p = sc.hdri_pins.add()
        p.name, p.shape, p.image = shape, shape, image
    sc.hdri_cam_mode = 'COLOR'
    m.sync_world_nodes(sc, force=True)
    t = sc.world.node_tree

    for i in range(4):
        fr = t.nodes.get(f"HDRI_P{i}_frame")
        kids = [n for n in t.nodes if n.name.startswith(f"HDRI_P{i}_") and n.bl_idname != 'NodeFrame']

        def top(n):
            while n.parent:
                n = n.parent
            return n
        check(fr is not None and kids and all(top(n) == fr for n in kids), f"light {i}: nodes inside its frame")
    check(not overlaps(t), f"no overlapping nodes  {overlaps(t)[:6]}")
    check(t.nodes["HDRI_Out"].inputs[0].is_linked and t.nodes.get("HDRI_CamMix") is not None,
          "camera colour: Light Path mix in front of the World Output")

    # gradients: ramps exist, survive a rebuild and follow their light through a reorder
    sc.hdri_bg_mode = 'GRADIENT'
    for i, gt in ((0, 'RADIAL'), (1, 'VERTICAL'), (3, 'HORIZONTAL')):
        sc.hdri_pins[i].fill = 'GRADIENT'
        sc.hdri_pins[i].gradient_type = gt
    t = sc.world.node_tree
    check(m.find_ramp(sc, "bg") is not None and t.nodes.get("HDRI_BGRamp") is not None, "background ramp node")
    check(all(m.find_ramp(sc, sc.hdri_pins[i].uid) for i in (0, 1, 3)), "light ramp nodes")
    check(not overlaps(t), f"no overlapping nodes with gradients  {overlaps(t)[:6]}")
    m.find_ramp(sc, "bg").color_ramp.elements[0].color = (0.3, 0.1, 0.0, 1.0)
    m.find_ramp(sc, sc.hdri_pins[0].uid).color_ramp.elements.new(0.5).color = (1, 0, 0, 1)
    uid0 = sc.hdri_pins[0].uid
    m.move_pin_to(sc, 0, 2)
    m.sync_world_nodes(sc, force=True)
    check(abs(m.find_ramp(sc, "bg").color_ramp.elements[0].color[0] - 0.3) < 1e-4, "background ramp kept on rebuild")
    check(len(m.find_ramp(sc, uid0).color_ramp.elements) == 3, "light ramp follows its light after a reorder")

    # label follows the light's name without a rebuild
    sc.hdri_pins[0].name = "Renamed"
    check("Renamed" in sc.world.node_tree.nodes["HDRI_P0_frame"].label, "frame label follows the light name")

    # scrim nodes for both shapes
    for shape in ('RECT', 'CIRCLE'):
        sc.hdri_pins.clear()
        p = sc.hdri_pins.add()
        p.shape, p.fill, p.scrim_x, p.scrim_y = shape, 'SCRIM', 0.6, 0.3
        m.sync_world_nodes(sc, force=True)
        t = sc.world.node_tree
        check(t.nodes.get("HDRI_P0_smr") is not None, f"{shape}: scrim nodes built")
        check(not overlaps(t), f"{shape}: no overlapping nodes  {overlaps(t)[:4]}")

    # rotation is spin-only: the Mapping node gets Z, never X / Y
    sc.hdri_rotation = (math.radians(40), math.radians(-25), math.radians(50))
    mp = sc.world.node_tree.nodes.get("HDRI_Map")
    rot = tuple(mp.inputs[2].default_value)
    check(abs(rot[0]) < 1e-9 and abs(rot[1]) < 1e-9 and abs(rot[2] - math.radians(50)) < 1e-6,
          f"Mapping node gets only the Z spin {rot}")
    m.unregister()


run(main)
