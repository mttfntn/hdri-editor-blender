# SPDX-License-Identifier: GPL-3.0-or-later
"""Changed-only keyframing (key_light / Key Light / auto-key), once per add-on: `-- cycles` or `-- octane`."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bpy  # noqa: E402
from common import PREFIX, args, check, load, run  # noqa: E402

WHICH = args()[0]
P = PREFIX[WHICH]


def main():
    m = load(WHICH)
    ops = getattr(bpy.ops, P[:-1])
    sc = bpy.context.scene
    sc.world = sc.world or bpy.data.worlds.new("World")

    def curves():
        out = {}
        ad = sc.animation_data
        if ad and ad.action:
            for col in m._fcurve_collections(ad.action):
                for fc in col:
                    out[(fc.data_path, fc.array_index)] = sorted(round(k.co[0]) for k in fc.keyframe_points)
        return out

    pins = getattr(sc, P + "pins")
    pin = pins.add()
    pin.name = "Key"
    m.sync_world_nodes(sc, force=True)
    setattr(sc, P + "active_pin_index", 0)
    path = P + "pins[0]."

    sc.frame_set(1)
    ops.key_pin()
    check(curves() == {}, "first Key Light on an unanimated light inserts nothing (records start values)")

    sc.frame_set(20)
    pin.radius, pin.u = 40.0, 0.7
    ops.key_pin()
    c = curves()
    check(set(c) == {(path + "radius", 0), (path + "u", 0)}, f"only changed settings keyed: {sorted(c)}")
    check(c.get((path + "radius", 0)) == [1, 20], "radius keyed at frame 1 (old value) and 20 (new)")
    sc.frame_set(1)
    check(abs(pin.radius - 15.0) < 1e-4 and abs(pin.u - 0.5) < 1e-4, "frame 1 keeps the old values")
    sc.frame_set(20)
    check(abs(pin.radius - 40.0) < 1e-4, "frame 20 has the new radius")

    sc.frame_set(30)
    pin.radius = 10.0
    ops.key_pin()
    c = curves()
    check(c[(path + "radius", 0)] == [1, 20, 30] and c[(path + "u", 0)] == [1, 20],
          "animated but unchanged u gets no new key; changed radius does")

    sc.frame_set(40)
    pin.color[1] = 0.2
    ops.key_pin()
    c = curves()
    check((path + "color", 1) in c and (path + "color", 0) not in c and (path + "color", 2) not in c,
          "only the changed colour channel is keyed")
    check(c[(path + "color", 1)] == [30, 40], "its old value is kept at the previous key frame")

    sc.frame_set(50)
    ops.key_pin()
    check(curves() == c, "Key Light with nothing changed inserts nothing")

    setattr(sc, P + "key_only_changed", False)
    ops.key_pin()
    c2 = curves()
    check(all(50 in v for v in c2.values()) and len(c2) == len(m.ANIM_PROPS) + 2,
          f"Only Changed off: every setting keyed ({len(c2)} curves)")
    setattr(sc, P + "key_only_changed", True)

    # auto-key from the 2D editor on a new light with no recorded values
    p2 = pins.add()
    p2.name = "Fill"
    sc.tool_settings.use_keyframe_insert_auto = True
    sc.frame_set(5)
    p2.fill, p2.scrim_x = 'SCRIM', 0.4
    m._autokey(sc, p2, ('scrim_x', 'scrim_y'))
    check((P + "pins[1].scrim_x", 0) in curves(), "auto-key keys the edited value on a fresh light")
    sc.frame_set(15)
    p2.scrim_x = 0.9
    m._autokey(sc, p2, ('scrim_x', 'scrim_y'))
    check(curves()[(P + "pins[1].scrim_x", 0)] == [5, 15], "auto-key adds the second key")

    setattr(sc, P + "active_pin_index", 0)
    ops.clear_pin_keys()
    check(pin.get(m.KEY_BASE) is None and not any(k[0].startswith(path) for k in curves()),
          "Clear All Keyframes removes the curves and the recorded start values")
    m.unregister()


run(main)
