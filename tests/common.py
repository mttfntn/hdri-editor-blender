# SPDX-License-Identifier: GPL-3.0-or-later
"""Helpers shared by the test scripts (they run inside Blender, started by tests/run.py).

load(which)        import an add-on package ('cycles' -> hdri_editor, 'octane' -> hdri_editor_octane)
                   straight from the repository, register it, and return the module.
check(cond, msg)   print PASS / FAIL and remember failures.
finish()           print the RESULT line and exit with code 1 if anything failed.
octane_enabled()   enable OctaneBlender when tests/run.py copied it into the scratch profile.
"""
import importlib.util
import os
import sys
import tempfile
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGES = {"cycles": "hdri_editor", "octane": "hdri_editor_octane"}
PREFIX = {"cycles": "hdri_", "octane": "hdrio_"}
FAILS = []
TMP = tempfile.mkdtemp(prefix="hdri_editor_test_")


def load(which, name=None):
    path = os.path.join(ROOT, PACKAGES[which], "__init__.py")
    spec = importlib.util.spec_from_file_location(name or PACKAGES[which], path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.register()
    return mod


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)
    return cond


def octane_enabled():
    """True when OctaneBlender could be enabled (it is only present with tests/run.py --octane)."""
    import addon_utils
    try:
        return addon_utils.enable("octane", default_set=True) is not None
    except Exception:
        return False


def run(main):
    """Run a test's main(), turning an exception into a failure, then finish()."""
    try:
        main()
    except Exception:
        traceback.print_exc()
        FAILS.append("exception")
    finish()


def finish():
    print("RESULT:", "OK" if not FAILS else f"{len(FAILS)} FAIL")
    sys.stdout.flush()
    if FAILS:
        sys.exit(1)


def args():
    """Arguments after '--' on the Blender command line."""
    return sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
