# HDRI Editor

[![Blender](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmttfntn%2Fhdri-editor-blender%2Fmain%2Fhdri_editor%2Fblender_manifest.toml&query=%24.blender_version_min&label=Blender&color=E87D0D&logo=blender&logoColor=white)](https://www.blender.org/download/)
[![Release](https://img.shields.io/github/v/release/mttfntn/hdri-editor-blender)](https://github.com/mttfntn/hdri-editor-blender/releases/latest)
[![HDRI Editor download](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmttfntn%2Fhdri-editor-blender%2Fbadges%2Fsize.json&query=%24.hdri_editor&label=HDRI%20Editor%20zip&color=blue)](https://github.com/mttfntn/hdri-editor-blender/releases/latest)
[![HDRI Editor for Octane download](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmttfntn%2Fhdri-editor-blender%2Fbadges%2Fsize.json&query=%24.hdri_editor_octane&label=Octane%20zip&color=blue)](https://github.com/mttfntn/hdri-editor-blender/releases/latest)
[![Tests](https://github.com/mttfntn/hdri-editor-blender/actions/workflows/ci.yml/badge.svg)](https://github.com/mttfntn/hdri-editor-blender/actions/workflows/ci.yml)
[![License](https://img.shields.io/github/license/mttfntn/hdri-editor-blender)](LICENSE)
[![Language](https://img.shields.io/github/languages/top/mttfntn/hdri-editor-blender)](https://github.com/mttfntn/hdri-editor-blender)

Paint studio lighting on a flat 2D map of the environment and see it live in Blender, a bit like KeyShot's HDRI editor or HDR Light Studio. Place round or rectangular lights, soft scrims and gradients, keep several lighting setups ("HDRI scenes") in one .blend, switch them at timeline markers, animate them, and bake the result to an HDRI image.

It comes as two Blender extensions with the **same tools and the same interface**. Only how the lighting reaches the renderer differs:

| | **HDRI Editor** | **HDRI Editor for Octane** |
|---|---|---|
| Release zip | `hdri_editor-<version>.zip` | `hdri_editor_octane-<version>.zip` |
| Renderer | Cycles and EEVEE | Octane (needs the OctaneBlender add-on) |
| Sidebar tab | **HDRI Editor** | **HDRI Editor for Octane** |
| How it works | Builds a node network in the World: every light is procedural, so the result is sharp at any resolution | Renders the HDRI map itself and gives it to Octane as an image (see [Octane version](#octane-version)) |

Supports **Blender 5.3**. Everything in this file applies to both extensions unless a section is marked **Cycles only** or **Octane only**.

---

## Contents
1. [Installation](#installation)
2. [Quick start](#quick-start)
3. [The sidebar panel](#the-sidebar-panel)
4. [The 2D editor](#the-2d-editor)
5. [Light settings](#light-settings)
6. [Gradients, scrims and textures](#gradients-scrims-and-textures)
7. [HDRI scenes](#hdri-scenes)
8. [Animation](#animation)
9. [Export / import JSON](#export--import-json)
10. [Bake to an HDRI image](#bake-to-an-hdri-image)
11. [Octane version](#octane-version)
12. [Tips and troubleshooting](#tips-and-troubleshooting)

---

## Installation

1. Download the zip you need from the [latest release](https://github.com/mttfntn/hdri-editor-blender/releases/latest):
   - `hdri_editor-<version>.zip` for Cycles / EEVEE;
   - `hdri_editor_octane-<version>.zip` for Octane. The **OctaneBlender** add-on must be installed and enabled too.
2. In Blender: **Edit › Preferences › Get Extensions**, then the **⌄** menu (top right) › **Install from Disk…**, and pick the zip.
3. Check that it is enabled in **Get Extensions** (the version is shown there).

**Upgrading from the old single-file version** (`hdri_editor_pro.py` or `hdri_editor_octane.py` in **Preferences › Add-ons**): disable and remove it first, then restart Blender, then install the zip. Both register the same settings, so they must not run together. Your lighting saved in .blend files is kept: the extensions read the same data.

**Both extensions can be enabled at the same time.** Use **one per World**, though: the Cycles version rebuilds the World node tree whenever it updates, which would delete the Octane version's nodes in that World.

**Requirements**
- Blender 5.3.
- For HDRI Editor for Octane: OctaneBlender (tested with OctaneBlender 32.2 on Blender 5.3).

---

## Quick start

1. Open a **Shader Editor** and set it to **World** (the drop-down at the top left of the editor).
2. Press **N** to open the sidebar and click the **HDRI Editor** tab (**HDRI Editor for Octane** for the Octane version).
3. Click **Open 2D Editor**. The map of the whole environment appears over the node editor.
4. **Ctrl + left-click** on the map to add a light. Drag it to move it, and use the mouse wheel with Shift / Ctrl / Alt to change its size, brightness and softness.
5. Press **Esc** or **right-click** to leave the 2D editor. Your lights stay, and you can keep editing them in the sidebar.

The map works like an equirectangular HDRI:
- **left/right** is all the way around you (360°);
- **bottom/top** goes from straight down to straight up;
- the horizontal middle line is the **horizon**.

---

## The sidebar panel

Every section is a sub-panel you can **collapse** by clicking its title.

| Panel | What it holds |
|---|---|
| **HDRI Editor** (top) | **Open 2D Editor**, and the **Preview**: a small map of the lighting. **Live** updates it while you edit; turn it off and use the ↻ button to update it only when you want. The arrow next to "Preview" hides it. |
| **HDRI Scenes** | Your stored lighting setups (see [HDRI scenes](#hdri-scenes)), with **Revert**, **Import** and **Export**. |
| **Octane Map** *(Octane only)* | Map status, resolutions, **Refresh**, **Rebuild World**, **Import from Cycles HDRI Editor** (see [Octane version](#octane-version)). |
| **Background** | **Color**, **Gradient** (bottom → top ramp) or **Image** (an HDRI or any image). Below that: **Base Strength** (background only), **Lights Strength** (all lights), **Overall Strength** (everything), **Blur**, **Rotation** (X / Y / Z; rotates the whole HDRI, background and lights together) and **Show Rotation in Editor**. |
| **Camera Visibility** | **Same as Lighting**, or **Solid Color**: the camera sees a flat colour while reflections and lighting still use the HDRI. In the Cycles version this panel also has **Transparent** (film transparency). In Octane, use the kernel's Alpha channel instead. |
| **Lights** | The list of lights. **The top of the list is in front.** Buttons: **+** add, **−** remove, image icon (add a light from image files), **▲ ▼** move in front of or behind other lights. Click the eye icon to mute a light, double-click to rename. |
| **Active Light** | Settings of the selected light, with its own sub-panels: **Color & Brightness**, **Fill & Texture**, **Falloff**, **Position**, **Animation** (see [Light settings](#light-settings)). |
| **Bake & Export** | **Bake HDRI Image…**, **Export / Import JSON**, and **Rebuild World Nodes** (Cycles) / **Rebuild Octane World** (Octane). |

---

## The 2D editor

Click **Open 2D Editor** in the sidebar. The editor's controls are also listed at its bottom-left corner.

**Mouse**

| Action | Control |
|---|---|
| Select / move a light | **Left-click / drag** its round handle |
| Add a light | **Ctrl + left-click** on the map |
| Zoom the map | **Mouse wheel** |
| Pan the map | **Middle-mouse drag** |
| Fit the map to the editor | **Home** |
| Light radius | **Shift + wheel** |
| Light brightness | **Ctrl + wheel** |
| Light falloff (softness) | **Alt + wheel** |
| Scrim hotspot | **Drag the orange dot** · **Shift + wheel** on it changes the hotspot size |
| Leave the editor | **Esc** or **right-click** |

**Keys** (they act on the selected light)

| Key | Action |
|---|---|
| **S** | Scale the radius: move the mouse, then **left-click / Enter** to confirm or **right-click / Esc** to cancel |
| **B** | Brightness (confirm / cancel the same way) |
| **F** | Falloff |
| **R** | Rotate around the light's own centre |
| **C** | Pick the colour |
| **T** | Switch between circle and rectangle |
| **M** | Mute / unmute |
| **]** / **[** | Bring forward / send backward (front = top of the list) |
| **X** / **Delete** | Delete the light |
| **I** | Add a textured light from image files, at the mouse position |
| **Z** | Spin the whole HDRI around the vertical axis: move the mouse, **left-click / Enter** to confirm, **right-click / Esc** to cancel. Auto-keying keys it. |

The selected light is outlined in **blue**. Muted lights show only a grey outline.

The 2D editor shows the HDRI's **Z rotation** (the spin): everything slides sideways and wraps around, while the lights keep their own positions. **X / Y tilts** aren't shown there (a note in the corner reminds you); the sidebar preview shows the full rotation. Turn this off with **Background → Show Rotation in Editor**.

---

## Light settings

Select a light in the **Lights** list (or click it in the 2D editor). Its settings are in **Active Light**:

- **Mute.** Turns the light off without deleting it.
- **Circular / Rectangular.**
  - **Circular:** a round or elliptical spot, with a true angular size on the sphere.
  - **Rectangular:** a flat panel seen from the centre, with straight edges (like a softbox).
- **Blend.** How the light combines with what's behind it:

  | Mode | Effect |
  |---|---|
  | **Light** (default) | Adds light. Dark colours *absorb* light, so a black light works like a flag and darkens what's under it. |
  | **Add** | Only adds light (black adds nothing). |
  | **Mix** | Blends towards the light's colour. |
  | **Multiply** | Multiplies what's below it. |
  | **Subtract** | Removes light. |

- **Radius, Aspect Ratio, Rotation.**
  - **Radius:** angular size in degrees (half the height).
  - **Aspect Ratio:** width ÷ height (1 = circle / square).
  - **Rotation:** spins the light around its own centre.
- **Color & Brightness.** The light's colour and intensity. Brightness can go well above 1 for strong lights.
- **Fill & Texture.** Solid, Gradient or Scrim, and an optional texture image (see below).
- **Falloff.** The soft edge:
  - **Falloff:** 0 = hard edge, 1 = maximum softness.
  - **Mode:**
    - **From Edge:** the softness grows inward, so the light keeps its size;
    - **Outside Edge:** the solid core keeps its size and the softness grows outward;
    - **Centered:** the softness is centred on the edge.
  - **Curve:** Linear, Smooth or Smoother ramp.
- **Position.** Exact **Azimuth** (−180…180°) and **Elevation** (−90…90°). This is the same as dragging the light in the 2D editor.
- **Animation.** See [Animation](#animation).

---

## Gradients, scrims and textures

Choose the fill in **Active Light → Fill & Texture**.

**Gradient**
- **Direction:**
  - **Horizontal:** across the light, left to right;
  - **Vertical:** along the light, bottom to top;
  - **Radial:** from the centre to the edge.

  The direction turns with the light's rotation.
- **The ramp.** Edit it with Blender's normal colour-ramp widget:
  - its **colours** tint the light;
  - its **alpha** fades the light, so an alpha of 0 means no light there.
- **Background gradient.** The background has its own gradient in **Background → Gradient**, running from straight down (left of the ramp) to straight up (right of the ramp).

**Scrim:** a lamp behind a diffuser panel
- **Inside and outside the panel.** The light's circle or rectangle is the panel, and nothing outside it gets any light. Inside, there's a soft **hotspot** you can move anywhere.
- **Offset X / Y:** where the hotspot is. 0 = centre, ±1 = the panel's edge, and it can go a little past the edge. It follows the light's rotation.
- **Hotspot Size:** 1 = half the panel's height. The hotspot stays round even on a wide panel.
- **Softness:** 0 = a hard disc, 1 = it fades out all the way from its centre.
- **Base Level:** how much light the rest of the panel keeps, away from the hotspot.
- **In the 2D editor:** the selected scrim shows an **orange dot** at the hotspot. Drag it to move the hotspot, and use Shift + wheel on it for the size. The scrim's fade itself shows in the sidebar preview and the render, not in the 2D editor.

**Texture**
- **Applying it.** Any image can be projected onto a light (**Texture** in Fill & Texture). Its colours tint the light and its alpha shapes it.
- **Adding textured lights.** The image button in the Lights list (or **I** in the 2D editor) adds one textured rectangular light per image file, with the image's aspect ratio.

---

## HDRI scenes

HDRI scenes are complete lighting setups stored in the .blend, like KeyShot's environments. Each one holds:
- the background and all its settings;
- the camera visibility;
- all the lights, with their gradients and keyframes.

**How it works**
- **Switching:** click a scene in the list to load it. The setup you were editing is first saved into its own scene automatically, so you never lose changes by switching.
- **Saving:** when you save the .blend, the current setup is stored into its scene.
- **Revert** throws away the changes made since the scene was last stored (a switch or a file save).

**Buttons**

| Button | Action |
|---|---|
| **+** | New scene, starting from a copy of the current setup |
| **−** | Delete the selected scene. If it was the current one, the neighbouring scene is loaded. |
| Duplicate | Copy the selected scene and switch to the copy |
| New (page icon) | New **empty** scene (no lights, default background) |
| **Revert** | Undo the changes to the current scene |
| **Import / Export** | JSON files (see below) |

Double-click a scene to rename it. The globe icon marks the scene you are editing now.

Each scene keeps its own **rotation**, strengths, blur and colours, including their keyframes, so one scene can stay still while another spins.

### Switching scenes at timeline markers

Link HDRI scenes to **timeline markers** to change the lighting during an animation, with a hard cut at each marker.

1. Select a scene in the list.
2. Move the playhead to the frame where that scene should start.
3. Click **+** next to the marker field. This adds a marker named after the scene at that frame and links it. To link a marker that already exists, pick it in the marker field instead.

During playback, scrubbing and rendering, each frame uses the scene of the **last linked marker at or before it**. Frames before the first marker use the first marker's scene. Moving a marker in the timeline moves the switch with it.

- **Switch Scenes at Markers** (in the same box) turns this on or off.
- **A scene without a marker stays put while you work**, so you can move the playhead to place its marker. Renders always follow the markers.
- The list shows each scene's marker. A red **(missing)** label means its marker was deleted, and that scene is then skipped.
- JSON exports and imports keep the marker links (by marker name).

---

## Animation

Most light settings can be keyframed: position, size, aspect, rotation, falloff, brightness, colour, and the scrim offset, size, softness and base level.

**Active Light → Animation**
- **Key Light.** Inserts keyframes for the selected light at the current frame.
- **Only Changed** (on by default). Key Light only keys the settings you actually changed:
  - an animated setting is keyed if its value differs from what its curve gives at this frame;
  - a setting that isn't animated yet is keyed if it changed since the last time you pressed Key Light. Its old value is then also keyed at that earlier frame, so the earlier frames keep it.
  - colour channels are checked one by one.

  Turn **Only Changed** off to key every setting.
- **The first Key Light** on a light with no animation inserts nothing. It just records the starting values (the status bar tells you). Go to another frame, change something, and press Key Light again.
- **Unkey Frame.** Deletes this light's keys at the current frame.
- **Clear All Keyframes.** Removes all of the light's animation and its recorded starting values.

**Auto-keying in the 2D editor.** With Blender's **auto-keying** (the record button in the timeline) on, edits made in the 2D editor are keyed automatically, following the same Only Changed rule.

HDRI scenes and JSON files keep the light keyframes.

---

## Export / import JSON

Use this to move lighting setups between projects, or between the Cycles and Octane versions.

- **Export.**
  - Writes a `.json` file with either the **Current Setup** or **All HDRI Scenes**.
  - Image paths are saved as **absolute paths**.
  - With All HDRI Scenes, the file also records which scene you were working on.
- **Import.**
  - Adds the file's scenes to the list and opens the one that was active when the file was exported (the first one for older files).
  - If some images can't be found, it lists them.
- **Both versions read and write the same format,** so a setup exported from the Cycles version opens in the Octane version and the other way around. Every setting carries over: background, strengths, blur, rotation, camera, every light setting, gradients, scrims, textures and keyframes.
- **Images aren't stored inside the JSON.** On another computer, the texture and HDRI files must be at the same paths, or you'll need to reassign them.
- **Octane-only settings** (map resolutions) aren't in the JSON. They belong to each .blend.

---

## Bake to an HDRI image

**Bake & Export → Bake HDRI Image…** saves the lighting as an equirectangular image you can use in any renderer or program.

- **Resolution:** 1K, 2K, 4K or 8K (2:1, e.g. 4096 × 2048).
- **Format:** **OpenEXR** (`.exr`, 32-bit float, best quality) or **Radiance** (`.hdr`).
- **Use as Background:** afterwards, switches the setup to an Image background with the baked map. The lights stay, so mute them if you don't want them doubled.
- **Include Rotation & Blur** *(Octane only, on by default):* bakes the world rotation and blur into the image, so it's exactly what Octane renders.
  - **In the Cycles version,** rotation and blur are **not** baked. Set them where you use the image.

The baked image also appears in Blender's image list.

---

## Octane version

Octane can't run Blender's shader nodes, so HDRI Editor for Octane **renders the HDRI map itself** and hands it to Octane as an image, the way KeyShot and HDR Light Studio do. Cycles isn't involved.

1. The extension computes the equirectangular map from your lights on the CPU. It uses the same maths as the sidebar preview and the bake.
2. The map is stored in a Blender image called **"HDRI Editor for Octane map"**.
3. In the World it builds one framed chain, set as the active Octane World Output:

   **Spherical projection → RGB image (the map) → Texture environment → World Output**

   Your existing World nodes are left alone. The lights are **not** nodes: they're inside the map. If you use gradients, their colour ramps sit in a separate frame, "HDRI Editor gradients".
4. **While you edit,** a quick low-resolution map is sent first. About half a second after you stop, the full-resolution map is computed in small slices (Blender never freezes) and sent to Octane.

**Octane Map panel**
- **Status:** "Octane map up to date", or the refinement progress.
- **Final:** the resolution Octane renders with (1K, **2K** default, 4K, 8K). Use 4K–8K for small, sharp lights.
- **While Editing:** the quick map sent during edits (512, **1024** default, 2048).
- **Refresh:** recompute and resend the map now.
- **Rebuild World:** recreate the add-on's Octane nodes, for example if you deleted them.
- **Import from Cycles HDRI Editor:** brings the setup and the HDRI scenes made with the Cycles version in this .blend into the Octane version, as new HDRI scenes. This works even when HDRI Editor (the Cycles version) is disabled.

**Good to know**
- **Overall Strength** sets the Texture environment's **Power**, so it's instant and needs no new map.
- **Rotation** and **Blur** are built into the map. Blur is a clean blur (in Cycles it's a noisy blur that clears with samples).
- **Solid Color** camera visibility uses Octane's **Visible Environment** input.
- **Renders** (F12 and animation frames) always use the full-resolution map, computed just before the frame renders.
- **The map isn't saved in the .blend.** It's recomputed automatically when the file is opened.
- **The nodes appear the first time something changes** (adding or editing a light) or when you press **Rebuild World**. They're placed to the right of your existing World nodes, so press **Home** in the Shader Editor to find them.
- **A harmless console message.** Octane may print an `active_output_name` error when the World Output node is created. It comes from Octane's own add-on and has no effect.

---

## Tips and troubleshooting

- **The panel doesn't show.** The Shader Editor must be set to **World**, and the World must exist (Scene properties → World).
- **The preview is huge or misplaced.** You're probably running an old copy: remove it, restart Blender and install the zip from the latest release. The preview resizes itself to the sidebar width a moment after the panel opens or the sidebar changes size.
- **Things feel slow.**
  - Turn off **Live** in the preview, and collapse sub-panels you don't use.
  - In the Octane version, lower **While Editing** to 512.
- **Lights look wrong after importing a JSON.** Check which HDRI scene is open. The import opens the scene that was active when the file was exported.
- **A JSON file can't find its images.** The images aren't inside the JSON: place them at the same paths, or reassign them with the Texture / Image fields.
- **Octane doesn't update.** Check the **Octane Map** status, then press **Refresh**. If the nodes are missing, press **Rebuild World**.
- **Keep both extensions in one Blender if you like,** but give each World only one of them.

---

## Contributing

Bug reports, ideas and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). Security problems: [SECURITY.md](SECURITY.md), not public issues.

How the code is organised, how to run the tests and how to make a release: [HANDOVER.md](HANDOVER.md) (for people) and [AGENTS.md](AGENTS.md) (for AI assistants).

## License

GPL-3.0-or-later, see [LICENSE](LICENSE). © 2026 Matteo Fontana.
