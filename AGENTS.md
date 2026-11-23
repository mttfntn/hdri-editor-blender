# AGENTS.md: HDRI Editor

Two Blender 5.3 extensions from one source: **HDRI Editor** (`hdri_editor`, Cycles/EEVEE, World node network)
and **HDRI Editor for Octane** (`hdri_editor_octane`, numpy-rendered map fed to OctaneBlender). Paint lights on
a 2D equirect map; HDRI scenes (JSON) switchable at timeline markers; changed-only keyframing; JSON exchange;
EXR/HDR bake. No dependencies beyond Blender. Not a fork. Human docs: HANDOVER.md. User guide: README.md.

## Commands

```
python tests/run.py                          # 10 suites, 154 checks (+3 SKIP without Octane); must pass
python tests/run.py --octane "<OctaneBlender add-on folder>"     # 183 checks, includes test_octane_world.py
python tests/run.py --only <name>            # subset
python tests/compare_behaviour.py --ref <commit> [--octane DIR]  # old vs working tree; expect SAME BEHAVIOUR
python tools/make_octane.py                  # regenerate hdri_editor_octane/__init__.py (after ANY base edit)
python tools/make_octane.py --check          # CI: fails when stale
python tools/build.py                        # dist/hdri_editor-<v>.zip + dist/hdri_editor_octane-<v>.zip, validated
python tests/run.py --script tests/smoke_install.py -- dist/hdri_editor-<v>.zip dist/hdri_editor_octane-<v>.zip
```
Blender lookup: `--blender`, `$BLENDER`, `PATH`, `C:\Program Files\Blender Foundation\Blender 5.3\blender.exe`.
`tests/run.py` = `blender -b --factory-startup` + temp `BLENDER_USER_*` dirs; `--octane` copies the add-on into
the temp profile. Never test in the user's running Blender or real profile.

## Architecture

- Source of truth: `hdri_editor/__init__.py`. Generated: `hdri_editor_octane/__init__.py` (rename `hdri_`→`hdrio_`,
  `hdri.`→`hdrio.`, `HDRI_`→`HDRIO_`; JSON format id `hdri_editor_pro_setup` kept; "WORLD NODE SYNC" section
  replaced by `tools/octane_parts/world.py` with `@@GRAB name@@` copies; then `tools/octane_parts/replacements.py`
  pairs, each asserted to exist).
- Data: `HDRIPinItem` in `scene.hdri_pins` (u/v map position, radius deg, aspect, rotation, falloff, colour,
  intensity, blend, fill SOLID/GRADIENT/SCRIM, scrim_*, image, uid). Scene `hdri_*` settings. Update callbacks →
  `on_update` → `sync_world_nodes`.
- Cycles world: `sync_world_nodes` → structure signature → `_rebuild` (frames per light, chain bottom→top light)
  only on change → `_update_values` always. Ramps = ShaderNodeValToRGB with custom prop `hdri_key` ("bg"/uid).
- `evaluate_hdri(np, scene, W, H, row0, row1, src, rot=None, apply_strength=True)`: numpy twin of the nodes;
  `rot` = rows of inverse Z-spin matrix (`world_rotation`). Used by preview, bake, Octane map.
- Preview: placeholder icons + GPU read-back of magenta (`_locate_preview_slot`), overlay drawn in view space,
  slot cached (`SLOT_RECHECK`), icon scale fitted iteratively (`_fit_icon_scale`, bounded by `_scale_limits`).
- 2D editor: `HDRI_OT_modal_editor` + `_draw_callback`; spin shown via `_ViewPin` (u + `view_spin`), mouse →
  light via `_unspin`. Keys: S B F R C T M [ ] X I Z, Home; scrim handle drag.
- Scenes: `preset_capture`/`preset_apply` (lights, ramps, light keys, world-setting keys in `data["scene"]["anim"]`),
  `switch_to_scene`, `_follow_markers` (frame_change_post; render_pre with rendering=True).
- Keying: `key_light` (changed-only, per-channel; custom prop `hdri_key_base` holds last keyed values).
- Octane: `build_octane_world` (Spherical → RGBImage(map) → TextureEnvironment → active World Output; camera
  colour via Visible Environment); `request_map`/`_map_timer` (live res now, final after `MAP_SETTLE` in
  `MAP_BUDGET` slices); `write_map` → `world.update_tag()`; `map_final_sync` in render_pre; `_canon` keys hdri_*.

## Rules and pitfalls

- Edit only the base; regenerate; fix `octane_parts` entries when the generator reports missing text.
- Both manifests must have the same `version` (one tag releases both zips).
- New bpy classes → `classes`; new scene props → `_SCENE_PROPS` (+ `SCENE_FIELDS`/`PIN_FIELDS`/`ANIM_PROPS` if setup data).
- Property / operator names are used as strings in the UI: Python-name searches miss them.
- Never call `scene.frame_set` from handlers (recursion): use `_eval_anim`.
- Blender 5: layered actions (`_fcurve_collections`); disabled add-ons' data hidden from `scene["..."]`
  (`_CyclesData` re-registers definitions temporarily).
- No docstrings on Operator/Panel/UIList classes (tooltips); `#` comments.
- Rotation is spin-only: use `hdri_rotation[2]`; X/Y are ignored everywhere.
- Legacy single-file add-ons register the same props: users must remove them first.
- OctaneBlender prints harmless `active_output_name` tracebacks when a World Output node is created.
- LICENSE lives at the repo root only; `tools/build.py` copies it into both zips. HANDOVER/AGENTS not shipped.

## Verification used for v1.0.0

- Baseline: commit 96382dc (markers + spin), all scratch suites green on Blender 5.3.0 + OctaneBlender 32.2.
- AST scan: removed `has_pin_anim` and the Octane copy of `CURVE_TO_INTERP` (unreferenced). Instrumented every
  `except Exception: pass`: only `_fcurve_collections` fired (357×/run, AttributeError); fixed with a one-time
  API check → 0 swallowed; benchmark unchanged (~90 ms apply, 0.7 ms capture).
- `compare_behaviour.py --ref 96382dc --octane`: Cycles 28 arrays + 28 graphs/setups identical; Octane 42
  arrays + 28 identical, only the intended label rename.
- `tools/build.py`: both zips validate; `smoke_install.py`: both installed together in a scratch profile work.

## Release checklist

1. Same `version` in both manifests. 2. `python tests/run.py --octane <dir>` passes; commit; push `main`; CI green.
3. `git tag -a vX.Y.Z -m "notes"`; `git push origin vX.Y.Z`. 4. CI: test → `make_octane --check` → build → fetch tag →
tag == manifest version → `gh release create` (both zips, title "HDRI Editor vX.Y.Z", tag message as notes) →
force-push `size.json` to branch `badges`. 5. Check release page and badges.

## Git

- `origin` = https://github.com/mttfntn/hdri-editor-blender (public), branch `main`. Branch `badges` = CI-written
  `size.json` only; don't delete. History before the move: the deleted repo mttfntn/hdri-editor (single files).
- CI `.github/workflows/ci.yml`: one ubuntu job, Blender 5.3.0 tarball sha256-pinned, official mirrors with
  retries, cached; no artifacts uploaded (shared quota).
- Small commits stating how they were verified; Co-Authored-By trailer when an AI wrote them.
