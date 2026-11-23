# Handover: HDRI Editor

Everything needed to maintain this project: what it is, how the code is organised, how to test, how to
release, and what was learned the hard way. For the user guide, see [README.md](README.md). A compact
version for AI assistants is in [AGENTS.md](AGENTS.md).

## What it is

Two Blender extensions that let you paint studio lighting on a 2D equirectangular map of the environment
(round / rectangular lights, falloff, blend modes, gradients, scrims, textures), keep several lighting
setups ("HDRI scenes") per .blend, switch them at timeline markers, animate them with changed-only
keyframing, exchange them as JSON and bake them to EXR / HDR.

| Extension | id | For | How the lighting reaches the renderer |
|---|---|---|---|
| HDRI Editor | `hdri_editor` | Cycles, EEVEE | Procedural World node network (one framed group per light) |
| HDRI Editor for Octane | `hdri_editor_octane` | Octane (OctaneBlender) | The add-on renders the map in numpy and feeds it to an Octane Texture Environment as an image |

Not a fork: there is no upstream project. License GPL-3.0-or-later, © 2026 Matteo Fontana.

## What you need

- **Blender 5.3** (the only supported version; the manifests say `5.3.0` to `5.4.0` exclusive).
- **Python 3.11+** on your computer, for the tools (they only use the standard library and run Blender).
- For the Octane tests: an **OctaneBlender** add-on folder (tested with 32.2). CI has no Octane.
- `gh` (GitHub CLI) only for repository settings; releases are made by CI.

## How the code is organized

| Path | What it is |
|---|---|
| `hdri_editor/__init__.py` | **The source.** The whole Cycles / EEVEE extension (one module, ~3700 lines). |
| `hdri_editor/blender_manifest.toml` | Its manifest: id, version, Blender range, permission `files`. |
| `hdri_editor_octane/__init__.py` | **Generated** from the source by `tools/make_octane.py`. Never edit by hand. |
| `hdri_editor_octane/blender_manifest.toml` | Its manifest (hand-written). Version must equal the other one. |
| `tools/make_octane.py` | Generator of the Octane version; `--check` fails when the committed file is stale. |
| `tools/octane_parts/world.py` | Octane world graph + live map pipeline, spliced in place of the Cycles node builder. |
| `tools/octane_parts/replacements.py` | Targeted `(old, new)` text replacements applied by the generator (pure data). |
| `tools/build.py` | Builds and validates both zips into `dist/` (LICENSE copied in). |
| `tests/run.py` | Runs every suite in headless Blender with a throwaway profile. |
| `tests/common.py` | Shared helpers for the suites (load an add-on from the repo, check, exit code). |
| `tests/test_*.py` | The suites (see [How to run the tests](#how-to-run-the-tests)). |
| `tests/fingerprint.py`, `tests/compare_behaviour.py` | Behaviour comparison between a commit and the working tree. |
| `tests/smoke_install.py` | Installs the built zips as extensions in a scratch profile and uses them. |
| `.github/workflows/ci.yml` | CI: tests, build, and the release on a version tag. |
| `.github/ISSUE_TEMPLATE/`, `.github/pull_request_template.md`, `CONTRIBUTING.md`, `SECURITY.md` | Public repository files. |
| `README.md` | User guide. `HANDOVER.md` / `AGENTS.md`: this documentation (not shipped in the zips). |

## How the main feature works

Inside `hdri_editor/__init__.py` (names below are the Cycles ones; the Octane version uses `hdrio_` /
`HDRIO_` / `hdrio.`):

1. **Data.** Each light is an `HDRIPinItem` in `scene.hdri_pins`: map position `u` / `v` (0..1, the same
   convention as Blender's Environment Texture), radius in degrees, aspect, rotation, falloff, colour,
   brightness, blend mode, fill (Solid / Gradient / Scrim) and texture. Background and world settings are
   `scene.hdri_*` properties. Every property's update callback calls `on_update` → `sync_world_nodes`.
2. **World nodes (Cycles).** `sync_world_nodes` computes a signature of the structure (background mode,
   camera mode, each light's shape / texture / fill / uid). Only when it changes does `_rebuild` clear the
   tree and build it again: a direction section (rotation, blur jitter), the base, then one framed group per
   light chained from the bottom light to the top one, then the output. `_update_values` pushes all values
   on every edit and on every frame change (animation does not call update callbacks).
3. **Gradients** are ColorRamp nodes in the World tree, tagged with a custom property `hdri_key` ("bg" or the
   light's `uid`), so a rebuild restores them and Blender's own ramp widget edits them.
4. **Software renderer.** `evaluate_hdri` repeats the node maths in numpy (masks, falloff, blend modes,
   textures, gradients, scrims, rotation). It drives the sidebar preview (`render_preview`), the bake, and
   in the Octane version the map Octane renders with. Tests compare it with the nodes' behaviour and the bake.
5. **Sidebar preview.** Two placeholder icons reserve a 2:1 slot; `_draw_sidebar_preview` finds them by
   reading magenta pixels back from the GPU and paints the whole map over them in one piece (no seam).
   `_fit_icon_scale` sizes the icons so the slot is 2:1; the slot position is cached in view space.
6. **2D editor.** `HDRI_OT_modal_editor` handles the mouse / keys; `_draw_callback` draws the map, light
   shapes (`pin_shapes`: exact outlines on the sphere, clipped and wrapped at the seam) and handles. The Z
   spin is shown by drawing each light through `_ViewPin` (u shifted), never by moving the lights.
7. **HDRI scenes.** `preset_capture` / `preset_apply` turn the live setup into JSON-friendly data (lights,
   ramps, keyframes of lights and of the world settings) and back. Clicking a scene stores the current one
   first (`switch_to_scene`). `_follow_markers` (frame change and render handlers) switches at markers.
8. **Keyframing.** `key_light` keys only changed values; the values at the last key are kept on the light as
   the custom property `hdri_key_base` so a first key also keys the old value at the earlier frame.

**Octane version.** `tools/make_octane.py` renames everything (so both extensions can be enabled together),
replaces the "WORLD NODE SYNC" section with `tools/octane_parts/world.py`, then applies
`replacements.py`. The map pipeline: `request_map` → `_map_timer` renders a live map at once, and after
`MAP_SETTLE` seconds without changes the final map in `MAP_BUDGET`-second slices, then `write_map` fills the
float image "HDRI Editor for Octane map" and calls `world.update_tag()`, which makes OctaneBlender re-upload
the pixel buffer. `render_pre` computes the final map synchronously. JSON keys are written as `hdri_*`
(`_canon`), so setups are interchangeable between the two extensions.

## How to make a change

1. Edit **`hdri_editor/__init__.py`** (never the generated Octane file).
2. Regenerate the Octane version: `python tools/make_octane.py`. If it stops with "text not found", your
   change touched text that `tools/octane_parts/replacements.py` (or `world.py`) patches: update that entry
   to the new text, then regenerate. The message shows the text it looked for.
3. Octane-only changes go into `tools/octane_parts/`.
4. Run the tests (below), with `--octane` when the change can affect the Octane version.
5. For behaviour changes, run the comparison and explain every difference.
6. New Blender classes must be added to `classes`; new scene properties to `_SCENE_PROPS` (so `unregister`
   removes them) and, if they belong to a setup, to `SCENE_FIELDS` / `PIN_FIELDS`.

## How to run the tests

From the repository root:

```
python tests/run.py                       # all suites; Octane-only checks report SKIP
python tests/run.py --octane "<path to the OctaneBlender add-on folder named octane>"
python tests/run.py --only markers        # suites whose name contains "markers"
```

Blender is found from `--blender`, `$BLENDER`, `PATH`, then `C:\Program Files\Blender Foundation\Blender 5.3\blender.exe`.
Every suite runs `blender -b --factory-startup` with all `BLENDER_USER_*` folders in a temporary profile, so
your preferences, add-ons and open Blender are never used. `--octane` **copies** the Octane folder into that
profile (about 100 MB, a couple of seconds); the original is only read.

Expected result on Blender 5.3.0: 10 suites pass; **154 checks** without Octane (with 3 SKIP lines) and
**183 checks** with `--octane`.

| Suite | Covers |
|---|---|
| `test_cycles.py` | Cycles node network: frames, no overlapping nodes, gradients, scrim nodes, spin-only Mapping node |
| `test_shared.py` (×2) | Preview, EXR / HDR bake = software renderer, HDRI scenes with keyframes, JSON in one version, scrim behaviour |
| `test_keys.py` (×2) | Changed-only keyframing and auto-key |
| `test_markers_spin.py` (×2) | Scene switching at markers, per-scene rotation keys, the 2D editor spin matches the rotated map |
| `test_json_full.py`, `test_json_anim.py` | Every setting and animated position across the two extensions; all-scenes files |
| `test_octane_world.py` | With OctaneBlender: world wiring, live-then-final map, Power-only strength, camera colour, Import from Cycles |

Install check of the built zips: `python tools/build.py`, then
`python tests/run.py --script tests/smoke_install.py -- dist/hdri_editor-<v>.zip dist/hdri_editor_octane-<v>.zip`.

### Comparing behaviour with the previous version

```
python tests/compare_behaviour.py --ref <commit> [--octane DIR]
```

Runs 14 varied setups through each add-on at `<commit>` and in the working tree (separate scratch profiles)
and compares previews, software maps, Octane maps, node graphs (every input value) and stored setups.
Light ids are random, so they are normalised. Intended renames are listed in `KNOWN_RENAMES` and printed when
used. "SAME BEHAVIOUR" means no difference at all.

## How to make a release

1. Set the same `version` in **both** manifests (`tools/build.py` refuses different versions).
2. `python tests/run.py --octane <dir>` passes; commit; push `main`; wait for CI to be green.
3. Create an annotated tag whose message is the release notes, and push it:
   `git tag -a vX.Y.Z -m "notes"` then `git push origin vX.Y.Z`.
4. CI (one job): tests → `make_octane.py --check` → build both zips → fetch the tag → check the tag equals the
   manifest version → `gh release create` with both zips, titled "HDRI Editor vX.Y.Z", notes from the tag →
   writes the zip sizes to `size.json` on the `badges` branch (the download-size badges read it).
5. Check the release page and the badges (shields.io caches for a few minutes).

## Bringing in updates from the original project

Not applicable: this is not a fork.

## Things to know

- **Never edit `hdri_editor_octane/__init__.py`.** CI runs `make_octane.py --check` and fails if it differs.
- **The `badges` branch** holds only `size.json`, written by the release job. Don't delete it (the
  download-size badges would break); it is force-pushed on each release.
- **No workflow artifacts** are uploaded: the account's artifact storage is shared and fills up. The release
  is published from the test job itself.
- **CI has no Octane** (it is not freely downloadable): the Octane world tests only run locally with
  `--octane`. Run them before every release.
- **Blender 5 actions are layered.** `_fcurve_collections` walks layers → strips → channelbags; the legacy
  `action.fcurves` exists only on older Blender (checked once in `_LEGACY_ACTIONS`).
- **Add-on data from a disabled add-on** is not visible as `scene["hdri_pins"]` in Blender 5; the Octane
  "Import from Cycles" registers identical property definitions for the duration of the import (`_CyclesData`).
- **Properties and operators are referenced by strings** (`layout.prop(scene, "hdri_...")`, `"hdri.bake"`):
  a usage search on Python names misses them.
- **`frame_set` must not be called from the frame-change handler** (recursion); `preset_apply` uses
  `_eval_anim` to apply the current frame's animated values instead.
- **Marker switching while editing:** an HDRI scene without a linked marker stays put so you can move the
  playhead to place its marker; renders (`render_pre`) always follow the markers.
- **Legacy single-file installs** (`hdri_editor_pro.py`, `hdri_editor_octane.py` in `scripts/addons`) register
  the same scene properties: they must be removed before installing the extensions.
- **Octane console noise:** OctaneBlender prints `active_output_name` tracebacks when an Octane World Output
  node is created in a World tree. It comes from OctaneBlender and has no effect.
- **No docstrings on Operator / Panel / UIList classes** (Blender shows them as tooltips): use `#` comments.

## Known limits

- **Octane rendering is not tested automatically.** The tests check the world graph and that the map pixels are
  exact, but no Octane render (it needs a licensed Octane server). Check the Octane viewport by hand before a release.
- The Octane map has a finite resolution (2K default, up to 8K); the Cycles version is procedural.
- Rotation is a spin around the vertical axis only (X / Y tilts were removed; old values are ignored).
- Scene changes at markers are hard cuts (no crossfade).
- The 2D editor draws lights as flat shapes; their falloff, gradients and scrim fades show in the preview.
- The sidebar preview relies on a GPU pixel read-back; if that fails it falls back to two icons with a small gap.
- JSON setups store image paths, not the images.
- Blender 5.3 only.
