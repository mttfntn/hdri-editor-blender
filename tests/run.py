# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the test suites in headless Blender, each in an isolated scratch profile.

Usage:
    python tests/run.py [--blender PATH] [--octane DIR] [--only NAME]
    python tests/run.py --script FILE [-- extra args]      run one script (used by compare_behaviour.py)

--octane DIR   an OctaneBlender add-on folder (the one named "octane"). It is COPIED into each scratch
               profile, so the tests that need Octane run too; without it they report SKIP.
--only NAME    run only the suites whose name contains NAME.

Blender is started with --factory-startup and every BLENDER_USER_* path points at a temporary folder,
so the real preferences, add-ons and open sessions are never read or modified. The exit code is 1 when
any suite fails.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# (script, arguments): suites that work for both add-ons run once per add-on
SUITES = [
    ("test_cycles.py", []),
    ("test_shared.py", ["cycles"]),
    ("test_shared.py", ["octane"]),
    ("test_keys.py", ["cycles"]),
    ("test_keys.py", ["octane"]),
    ("test_markers_spin.py", ["cycles"]),
    ("test_markers_spin.py", ["octane"]),
    ("test_json_full.py", []),
    ("test_json_anim.py", []),
    ("test_octane_world.py", []),
]


def find_blender():
    """Return a Blender executable from $BLENDER, PATH or the default Windows install."""
    candidates = [
        os.environ.get("BLENDER"),
        shutil.which("blender"),
        r"C:\Program Files\Blender Foundation\Blender 5.3\blender.exe",
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    sys.exit("Blender not found: pass --blender or set $BLENDER")


def run_script(blender, script, extra=(), octane=None, quiet=False):
    """Run one script in a fresh scratch profile. Returns (exit code, output)."""
    profile = tempfile.mkdtemp(prefix="hdri_blender_profile_")
    env = dict(os.environ)
    env["BLENDER_USER_RESOURCES"] = profile
    for sub in ("CONFIG", "SCRIPTS", "DATAFILES", "EXTENSIONS"):
        env[f"BLENDER_USER_{sub}"] = os.path.join(profile, sub.lower())
    if octane:
        shutil.copytree(octane, os.path.join(profile, "scripts", "addons", "octane"),
                        ignore=shutil.ignore_patterns("__pycache__"))
    cmd = [blender, "-b", "--factory-startup", "--python-exit-code", "1",
           "--python", os.path.abspath(script), "--", *extra]
    try:
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        return p.returncode, p.stdout + p.stderr
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--blender", default=None)
    ap.add_argument("--octane", default=None, help="OctaneBlender add-on folder to copy into the profiles")
    ap.add_argument("--only", default=None)
    ap.add_argument("--script", default=None)
    args, extra = ap.parse_known_args()
    if extra and extra[0] == "--":
        extra = extra[1:]
    blender = args.blender or find_blender()
    if args.octane and not os.path.isfile(os.path.join(args.octane, "__init__.py")):
        sys.exit(f"--octane: {args.octane} is not an add-on folder")

    if args.script:
        code, out = run_script(blender, args.script, extra, args.octane)
        print(out)
        return code

    failed = []
    for script, sargs in SUITES:
        label = " ".join([script] + sargs)
        if args.only and args.only not in label:
            continue
        t = time.time()
        code, out = run_script(blender, os.path.join(HERE, script), sargs, args.octane)
        lines = [l for l in out.splitlines() if l.startswith(("PASS ", "FAIL ", "SKIP ", "RESULT"))]
        n_pass = sum(l.startswith("PASS ") for l in lines)
        skipped = any(l.startswith("SKIP ") for l in lines)
        status = "SKIP" if skipped and code == 0 and n_pass == 0 else ("ok" if code == 0 else "FAILED")
        print(f"{label:34s} {status:6s} {n_pass:3d} checks  {time.time() - t:5.1f}s")
        if code != 0:
            failed.append(label)
            print("\n".join("    " + l for l in out.splitlines()[-60:]))
        for l in lines:
            if l.startswith(("FAIL ", "SKIP ")):
                print("    " + l)
    print("ALL SUITES PASSED" if not failed else f"FAILED: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
