# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the behaviour of the current add-ons with an earlier commit.

Usage:
    python tests/compare_behaviour.py [--ref COMMIT] [--octane DIR] [--blender PATH]

For each add-on (Cycles and Octane version) the file at COMMIT (default: HEAD) and the file in the working
tree both run tests/fingerprint.py, each in its own scratch profile. Every array (preview, software map,
Octane map) must match within 1e-5; node graphs and stored setups must be identical. Differences are
printed in full, so you can decide whether each one is intended. Exit code 1 on any difference.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from run import find_blender, run_script  # noqa: E402

# current path, and older paths the same file had in history
# Intended renames (old text -> new text) applied to the OLD fingerprint before comparing; each use is printed.
KNOWN_RENAMES = {
    "HDRI Editor (Octane)": "HDRI Editor for Octane",            # node frame label, renamed for v1.0.0
    "HDRI Editor Map (Octane)": "HDRI Editor for Octane map",    # map image name, renamed for v1.0.0
}

FILES = {"cycles": ["hdri_editor/__init__.py", "hdri_editor_pro.py"],
         "octane": ["hdri_editor_octane/__init__.py", "hdri_editor_octane.py"]}


def old_source(ref, which):
    for rel in FILES[which]:
        p = subprocess.run(["git", "show", f"{ref}:{rel}"], cwd=ROOT, capture_output=True)
        if p.returncode == 0:
            return p.stdout
    sys.exit(f"{which}: not found at {ref}")


def fingerprint(blender, path, which, octane, tmp, tag):
    out = os.path.join(tmp, f"{which}_{tag}")
    code, log = run_script(blender, os.path.join(HERE, "fingerprint.py"), [path, which, out], octane)
    if code != 0 or "FINGERPRINT" not in log:
        print(log[-3000:])
        sys.exit(f"fingerprint failed for {which} {tag}")
    print("   ", [l for l in log.splitlines() if l.startswith("FINGERPRINT")][0], f"({tag})")
    with np.load(out + ".npz") as z:
        arrays = {k: z[k] for k in z.files}
    with open(out + ".json", encoding="utf-8") as f:
        return arrays, json.load(f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ref", default="HEAD")
    ap.add_argument("--octane", default=None)
    ap.add_argument("--blender", default=None)
    args = ap.parse_args()
    blender = args.blender or find_blender()
    diffs = 0
    with tempfile.TemporaryDirectory(prefix="hdri_compare_") as tmp:
        for which in ("cycles", "octane"):
            print(f"== {which}: {args.ref} vs working tree")
            old_path = os.path.join(tmp, f"old_{which}.py")
            with open(old_path, "wb") as f:
                f.write(old_source(args.ref, which))
            new_path = os.path.join(ROOT, FILES[which][0])
            a_arr, a_js = fingerprint(blender, old_path, which, args.octane, tmp, "old")
            b_arr, b_js = fingerprint(blender, new_path, which, args.octane, tmp, "new")
            text = json.dumps(a_js)
            for old, new in KNOWN_RENAMES.items():
                if old in text:
                    print(f"   (intended rename applied to the old version: {old!r} -> {new!r}, {text.count(old)}x)")
                    text = text.replace(old, new)
            a_js = json.loads(text)
            for k in sorted(set(list(a_arr)) | set(list(b_arr))):
                if k not in list(a_arr) or k not in list(b_arr):
                    print(f"   DIFF {k}: only in {'new' if k in list(b_arr) else 'old'}")
                    diffs += 1
                    continue
                d = float(np.abs(a_arr[k] - b_arr[k]).max())
                if d > 1e-5:
                    print(f"   DIFF {k}: max abs difference {d:.3g}")
                    diffs += 1
            for k in sorted(set(a_js) | set(b_js)):
                if a_js.get(k) != b_js.get(k):
                    diffs += 1
                    print(f"   DIFF {k}:")
                    a, b = a_js.get(k), b_js.get(k)
                    if isinstance(a, dict) and isinstance(b, dict):
                        for part in ("nodes", "links"):
                            sa = {json.dumps(x) for x in a.get(part, [])}
                            sb = {json.dumps(x) for x in b.get(part, [])}
                            for x in sorted(sa - sb)[:8]:
                                print("      old:", x[:200])
                            for x in sorted(sb - sa)[:8]:
                                print("      new:", x[:200])
                    else:
                        print("      old:", str(a)[:300])
                        print("      new:", str(b)[:300])
            print(f"   {len(list(a_arr))} arrays and {len(a_js)} graphs/captures compared")
    print("SAME BEHAVIOUR" if not diffs else f"{diffs} DIFFERENCES")
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main())
