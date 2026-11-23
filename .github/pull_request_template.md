## What this changes

<!-- What does the pull request do, and why? Link the issue it fixes, e.g. "Fixes #12". -->

## How it was tested

- [ ] `python tests/run.py` passes in an isolated Blender 5.3 (see CONTRIBUTING.md)
- [ ] `python tests/run.py --octane <OctaneBlender folder>` passes, if the Octane version can be affected
- [ ] `python tools/make_octane.py` was run after editing `hdri_editor/__init__.py` (CI checks it)
- [ ] For a bug fix: a new test that fails without the fix
- [ ] Behaviour compared with `python tests/compare_behaviour.py --ref <commit>`, every difference explained
- [ ] Tried by hand in Blender if it changes what users see

## Checklist

- [ ] Only `hdri_editor/__init__.py` and `tools/octane_parts/` edited by hand, not the generated Octane file
- [ ] Comments match the code
- [ ] README updated if users will notice the change
