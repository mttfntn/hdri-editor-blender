# SPDX-License-Identifier: GPL-3.0-or-later
"""Install the built zips as extensions (in a scratch profile) and check they work together.

Usage:
    python tests/run.py --script tests/smoke_install.py -- dist/hdri_editor-X.zip dist/hdri_editor_octane-X.zip

Installs each zip with Blender's own extension installer into the user repository, enables it, then
adds lights in both add-ons, syncs the World, renders the previews and bakes a small HDRI with each.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import addon_utils  # noqa: E402
import bpy  # noqa: E402
from common import TMP, args, check, run  # noqa: E402


def main():
    zips = [os.path.abspath(z) for z in args()]
    check(len(zips) == 2 and all(os.path.isfile(z) for z in zips), f"two zips given: {zips}")
    for z in zips:
        res = bpy.ops.extensions.package_install_files(filepath=z, repo="user_default", enable_on_install=True)
        check(res == {'FINISHED'}, f"installed {os.path.basename(z)}")
    enabled = {m for m in bpy.context.preferences.addons.keys() if m.startswith("bl_ext.")}
    check({"bl_ext.user_default.hdri_editor", "bl_ext.user_default.hdri_editor_octane"} <= enabled,
          f"both extensions enabled: {sorted(enabled)}")
    mods = {name: sys.modules[f"bl_ext.user_default.{name}"] for name in ("hdri_editor", "hdri_editor_octane")}
    check(mods["hdri_editor"].addon_version() == mods["hdri_editor_octane"].addon_version() != "",
          f"version read from the installed manifests: {mods['hdri_editor'].addon_version()}")

    sc = bpy.context.scene
    sc.world = sc.world or bpy.data.worlds.new("World")
    for name, prefix, ops in (("hdri_editor", "hdri_", bpy.ops.hdri), ("hdri_editor_octane", "hdrio_", bpy.ops.hdrio)):
        m = mods[name]
        ops.add_pin()
        pins = getattr(sc, prefix + "pins")
        check(len(pins) == 1, f"{name}: Add Light works")
        pins[0].fill = 'SCRIM'
        m.sync_world_nodes(sc, force=True)
        l, r, full = m.render_preview(sc)
        check(full.shape == (192, 384, 4) and float(full[..., :3].max()) > 0.0, f"{name}: preview renders")
        out = os.path.join(TMP, f"{name}.exr")
        check(ops.bake('EXEC_DEFAULT', filepath=out, resolution='1024') == {'FINISHED'} and os.path.isfile(out),
              f"{name}: bake writes an EXR")
    check(sc.world.node_tree.nodes.get("HDRI_BG") is not None, "Cycles version built its World nodes")
    for name in ("hdri_editor", "hdri_editor_octane"):
        addon_utils.disable(f"bl_ext.user_default.{name}", default_set=True)
    check(not hasattr(bpy.types.Scene, "hdri_pins") or "hdri_pins" not in bpy.types.Scene.bl_rna.properties,
          "disabling unregisters cleanly")


run(main)
