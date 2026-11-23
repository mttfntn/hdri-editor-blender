# SPDX-License-Identifier: GPL-3.0-or-later
"""Build both installable extension zips into dist/ and validate them.

Usage:
    python tools/build.py [--blender PATH]

1. Checks that hdri_editor_octane/__init__.py matches a fresh generation (tools/make_octane.py --check)
   and that both manifests carry the same version (one release tag ships both zips).
2. For each package (hdri_editor, hdri_editor_octane): copies it plus the repo's LICENSE into a temporary
   folder (so the license ships in the zip without a second copy in git), then runs Blender's own builder
   and validator:
       blender --command extension build      (writes dist/<id>-<version>.zip)
       blender --command extension validate
Prints the zip paths. Exits non-zero if any step fails.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from run import find_blender  # noqa: E402

PACKAGES = ("hdri_editor", "hdri_editor_octane")


def manifest(pkg):
    with open(os.path.join(ROOT, pkg, "blender_manifest.toml"), "rb") as f:
        return tomllib.load(f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--blender", default=None)
    args = ap.parse_args()
    blender = args.blender or find_blender()

    subprocess.check_call([sys.executable, os.path.join(ROOT, "tools", "make_octane.py"), "--check"])
    versions = {pkg: manifest(pkg)["version"] for pkg in PACKAGES}
    if len(set(versions.values())) != 1:
        sys.exit(f"manifest versions differ: {versions}")

    dist = os.path.join(ROOT, "dist")
    os.makedirs(dist, exist_ok=True)
    zips = []
    for pkg in PACKAGES:
        m = manifest(pkg)
        zip_path = os.path.join(dist, f"{m['id']}-{m['version']}.zip")
        if os.path.exists(zip_path):
            os.remove(zip_path)
        with tempfile.TemporaryDirectory(prefix="hdri_build_") as tmp:
            src = os.path.join(tmp, pkg)
            shutil.copytree(os.path.join(ROOT, pkg), src, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.copy(os.path.join(ROOT, "LICENSE"), os.path.join(src, "LICENSE"))
            subprocess.check_call([blender, "--factory-startup", "--command", "extension", "build",
                                   "--source-dir", src, "--output-dir", dist])
        if not os.path.isfile(zip_path):
            sys.exit(f"expected {zip_path} after the build")
        subprocess.check_call([blender, "--factory-startup", "--command", "extension", "validate", zip_path])
        zips.append(zip_path)
    for z in zips:
        print(z)


if __name__ == "__main__":
    main()
