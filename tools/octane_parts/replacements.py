# Targeted replacements applied by tools/make_octane.py after renaming (hdri_ -> hdrio_ etc.).
# Each entry is (text in the renamed base add-on, text in the Octane add-on). The generator asserts
# that every "old" text exists, so a base change that breaks an entry is reported, not skipped.
# Pure data: no code runs here.

REPLACEMENTS = [
    # ---- 3. handlers
    ('''    _follow_markers(scene, rendering=True)
    sync_world_nodes(scene)''',
     '''    _follow_markers(scene, rendering=True)
    sync_world_nodes(scene)
    try:
        map_final_sync(scene)   # never render with a live / outdated map
    except Exception as ex:
        print("HDRI Editor for Octane: map for render failed:", ex)'''),
    ('''    _STATE.update(running=False, handle=None, area=None, hover=None)
    for sc in bpy.data.scenes:
        if sc.world and len(sc.hdrio_pins):
            sync_world_nodes(sc)
    request_preview(force=True)''',
     '''    _STATE.update(running=False, handle=None, area=None, hover=None)
    _MAP.update(key=None, final=False, job=None)   # the map image is not saved: rebuild it
    for sc in bpy.data.scenes:
        if sc.world and len(sc.hdrio_pins):
            sync_world_nodes(sc)
    request_preview(force=True)'''),
    ('''    """depsgraph_update_post handler: gradients are edited directly on the World's ColorRamp nodes,
    so World / node-tree edits refresh the preview."""
    if depsgraph is None:
        return
    for upd in depsgraph.updates:
        if isinstance(upd.id, (bpy.types.World, bpy.types.ShaderNodeTree)):
            request_preview()
            return''',
     '''    """depsgraph_update_post handler: World / node-tree edits (gradient ramps) request a new map.
    The map timer compares the setup with the last map it made, so its own map uploads (which also
    tag the World) cost nothing."""
    if depsgraph is None:
        return
    for upd in depsgraph.updates:
        if isinstance(upd.id, (bpy.types.World, bpy.types.ShaderNodeTree)):
            request_map()
            return'''),
    # ---- 4. JSON / scenes: keys identical to the Cycles add-on ("hdri_*")
    ('''def preset_capture(scene):
    """The whole live setup as a JSON-friendly dict (background, lights, gradients, keyframes)."""''',
     '''def _canon(key):
    """Scene field name as stored in setups: same as the Cycles add-on, so setups work in both."""
    return "hdri_" + key[len("hdrio_"):] if key.startswith("hdrio_") else key


def _decanon(key):
    return "hdrio_" + key[len("hdri_"):] if key.startswith("hdri_") else key


def preset_capture(scene):
    """The whole live setup as a JSON-friendly dict (background, lights, gradients, keyframes)."""'''),
    ('''    return {"scene": sd, "pins": pins, "active": scene.hdrio_active_pin_index}''',
     '''    return {"scene": {_canon(k): v for k, v in sd.items()}, "pins": pins,
            "active": scene.hdrio_active_pin_index}'''),
    ('''    clear_all_pin_anim(scene)
    sd = dict(data.get("scene", {}))''',
     '''    clear_all_pin_anim(scene)
    sd = {_decanon(k): v for k, v in data.get("scene", {}).items()}'''),
    ('''    refs = [data.get("scene", {}).get("hdrio_image")] + [p.get("image") for p in data.get("pins", [])]''',
     '''    refs = [data.get("scene", {}).get("hdri_image")] + [p.get("image") for p in data.get("pins", [])]'''),
    ('''                   [s.get("data", {}).get("scene", {}).get("hdrio_image")]''',
     '''                   [s.get("data", {}).get("scene", {}).get("hdri_image")]'''),
    # ---- 5. bake: rotation + blur like the Octane map
    ('''    bl_description = ("Bake the current setup into an equirectangular .exr / .hdr image you can use anywhere. "
                      "World rotation and blur are not baked (set them where you use the image)")''',
     '''    bl_description = "Bake the current setup into an equirectangular .exr / .hdr image you can use anywhere"'''),
    ('''    use_as_background: BoolProperty(
        name="Use as Background", default=False,''',
     '''    include_world: BoolProperty(
        name="Include Rotation & Blur", default=True,
        description="Bake the world rotation and blur into the image (exactly what Octane renders)")
    use_as_background: BoolProperty(
        name="Use as Background", default=False,'''),
    ('''        src = eval_sources(np, scene, preview=False)
        out = np.ones((H, W, 4), dtype=np.float32)
        step = max(1, (1 << 20) // W)   # about a million pixels per chunk
        wm = context.window_manager
        wm.progress_begin(0, H)
        try:
            for r0 in range(0, H, step):
                r1 = min(H, r0 + step)
                out[r0:r1, :, :3] = evaluate_hdri(np, scene, W, H, r0, r1, src)
                wm.progress_update(r1)
        finally:
            wm.progress_end()''',
     '''        src = eval_sources(np, scene, preview=False)
        out = np.ones((H, W, 4), dtype=np.float32)
        step = max(1, (1 << 20) // W)   # about a million pixels per chunk
        rot = world_rotation(scene) if self.include_world else None
        wm = context.window_manager
        wm.progress_begin(0, H)
        try:
            for r0 in range(0, H, step):
                r1 = min(H, r0 + step)
                out[r0:r1, :, :3] = evaluate_hdri(np, scene, W, H, r0, r1, src, rot=rot)
                wm.progress_update(r1)
        finally:
            wm.progress_end()
        if self.include_world:
            out[..., :3] = blur_map(np, out[..., :3], scene.hdrio_blur)'''),
    # ---- 6. operators: rebuild / refresh map / import from the Cycles add-on
    ('''class HDRIO_OT_rebuild(bpy.types.Operator):
    bl_idname = "hdrio.rebuild"
    bl_label = "Rebuild World Nodes"

    def execute(self, context):
        sync_world_nodes(context.scene, force=True)
        return {'FINISHED'}''',
     '''class HDRIO_OT_rebuild(bpy.types.Operator):
    bl_idname = "hdrio.rebuild"
    bl_label = "Rebuild Octane World"
    bl_description = "Recreate the add-on's Octane world nodes and the map"

    def execute(self, context):
        if not octane_available():
            self.report({'ERROR'}, "The Octane add-on is not enabled")
            return {'CANCELLED'}
        sync_world_nodes(context.scene, force=True)
        return {'FINISHED'}


class HDRIO_OT_refresh_map(bpy.types.Operator):
    bl_idname = "hdrio.refresh_map"
    bl_label = "Refresh Octane Map"
    bl_description = "Render the HDRI map again at full resolution and send it to Octane"

    def execute(self, context):
        if not octane_available():
            self.report({'ERROR'}, "The Octane add-on is not enabled")
            return {'CANCELLED'}
        _MAP.update(final=False, job=None)
        map_final_sync(context.scene)
        return {'FINISHED'}


_CYCLES_PROPS = ("pins", "presets", "active_pin_index", "image", "use_env", "bg_mode", "base_color",
                 "base_strength", "lights_strength", "strength", "blur", "rotation", "cam_mode", "cam_color")


class _CyclesData:
    """Makes the Cycles HDRI Editor's saved data readable as scene.hdri_* .
    Blender keeps an add-on's data in the .blend even when that add-on is off, but only shows it through
    registered properties: if the Cycles version is not enabled, identical definitions (copied from this
    add-on's own) are registered for the duration of the import, then removed again (data untouched)."""

    def __enter__(self):
        self.added = []
        S = bpy.types.Scene
        if "hdri_pins" in S.bl_rna.properties:
            return self   # the Cycles add-on is enabled
        for k in _CYCLES_PROPS:
            src = getattr(S, "hdrio_" + k, None)
            if src is None or not hasattr(src, "function"):
                continue
            kw = {key: val for key, val in src.keywords.items() if key not in ("update", "get", "set")}
            setattr(S, "hdri_" + k, src.function(**kw))
            self.added.append("hdri_" + k)
        return self

    def __exit__(self, *exc):
        for k in self.added:
            try:
                delattr(bpy.types.Scene, k)
            except Exception:
                pass
        return False


def _ref(img):
    return {"name": img.name, "path": img.filepath} if img is not None else None


def cycles_live_setup(scene):
    """The live setup of the Cycles HDRI Editor in this scene, as setup data (call inside _CyclesData)."""
    pins_src = getattr(scene, "hdri_pins", None)
    if pins_src is None:
        return None
    ramps = {}
    if scene.world and scene.world.node_tree:
        for n in scene.world.node_tree.nodes:
            if n.bl_idname == 'ShaderNodeValToRGB' and n.get("hdri_key"):
                ramps[n["hdri_key"]] = ramp_snapshot(n)
    pins = []
    for item in pins_src:
        pd = {k: _plain(getattr(item, k)) for k in PIN_FIELDS if hasattr(item, k)}
        pd["image"] = _ref(getattr(item, "image", None))
        if pd.get("uid") in ramps:
            pd["ramp"] = ramps[pd["uid"]]
        pins.append(pd)
    sd = {}
    for k in SCENE_FIELDS:
        ck = _canon(k)
        if hasattr(scene, ck):
            sd[ck] = _plain(getattr(scene, ck))
    if getattr(scene, "hdri_use_env", False):
        sd["hdri_bg_mode"] = 'IMAGE'
    sd["hdri_image"] = _ref(getattr(scene, "hdri_image", None))
    if "bg" in ramps:
        sd["bg_ramp"] = ramps["bg"]
    return {"scene": sd, "pins": pins, "active": int(getattr(scene, "hdri_active_pin_index", 0))}


class HDRIO_OT_import_cycles(bpy.types.Operator):
    bl_idname = "hdrio.import_cycles"
    bl_label = "Import from Cycles HDRI Editor"
    bl_description = ("Bring the setup (and the stored HDRI scenes) made with the Cycles / EEVEE version of "
                      "the HDRI Editor in this file into the Octane version (the Cycles version may be off)")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        import json
        scene = context.scene
        found = []
        with _CyclesData():
            live = cycles_live_setup(scene)
            if live is not None and live["pins"]:
                found.append(("Cycles setup", live))
            for item in getattr(scene, "hdri_presets", None) or []:
                try:
                    found.append(("Cycles: " + item.name, json.loads(item.data) if item.data else empty_setup()))
                except ValueError:
                    continue
        if not found:
            self.report({'WARNING'}, "No Cycles HDRI Editor setup found in this scene")
            return {'CANCELLED'}
        first = None
        for name, data in found:
            idx = add_scene_item(scene, name, data)
            first = idx if first is None else first
        switch_to_scene(scene, first)
        self.report({'INFO'}, f"Imported {len(found)} Cycles HDRI Editor setup(s) as HDRI scenes")
        return {'FINISHED'}'''),
    # ---- 7. UI: camera panel (Octane has its own alpha), Octane map panel
    ('''        layout.prop(scene.render, "film_transparent")''',
     '''        layout.label(text="Transparent background: Octane kernel > Alpha channel", icon='INFO')'''),
    ('''class HDRIO_PT_output(_HDRIPanel, bpy.types.Panel):''',
     '''class HDRIO_PT_octane(_HDRIPanel, bpy.types.Panel):
    bl_label = "Octane Map"
    bl_parent_id = "HDRIO_PT_node_panel"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        if not octane_available():
            layout.label(text="The Octane add-on is not enabled", icon='ERROR')
            return
        w, h = _MAP["size"]
        layout.label(text=_MAP["status"] or "Waiting for the first map",
                     icon='CHECKMARK' if _MAP["final"] else 'TIME')
        col = layout.column(align=True)
        col.prop(scene, "hdrio_map_res", text="Final")
        col.prop(scene, "hdrio_map_live_res", text="While Editing")
        if w:
            layout.label(text=f"Current map: {w} x {h}")
        row = layout.row(align=True)
        row.operator("hdrio.refresh_map", icon='FILE_REFRESH', text="Refresh")
        row.operator("hdrio.rebuild", icon='NODETREE', text="Rebuild World")
        layout.operator("hdrio.import_cycles", icon='IMPORT')


class HDRIO_PT_output(_HDRIPanel, bpy.types.Panel):'''),
    ('''    HDRIO_PT_node_panel, HDRIO_PT_scenes, HDRIO_PT_background, HDRIO_PT_camera, HDRIO_PT_lights,''',
     '''    HDRIO_PT_node_panel, HDRIO_PT_scenes, HDRIO_PT_octane, HDRIO_PT_background, HDRIO_PT_camera,
    HDRIO_PT_lights,'''),
    ('''    HDRIO_OT_add_pin, HDRIO_OT_remove_pin, HDRIO_OT_rebuild,''',
     '''    HDRIO_OT_add_pin, HDRIO_OT_remove_pin, HDRIO_OT_rebuild, HDRIO_OT_refresh_map, HDRIO_OT_import_cycles,'''),
    ('''    S.hdrio_presets = CollectionProperty(type=HDRIOPresetItem)''',
     '''    S.hdrio_map_res = EnumProperty(
        name="Map Resolution", description="Resolution of the HDRI map Octane renders with",
        items=[('1024', "1K  (1024 x 512)", ""), ('2048', "2K  (2048 x 1024)", ""),
               ('4096', "4K  (4096 x 2048)", ""), ('8192', "8K  (8192 x 4096)", "")],
        default='2048', update=lambda self, ctx: request_map(force=True))
    S.hdrio_map_live_res = EnumProperty(
        name="Live Resolution", description="Quick map sent to Octane while you are editing",
        items=[('512', "512 x 256", ""), ('1024', "1024 x 512", ""), ('2048', "2048 x 1024", "")],
        default='1024', update=lambda self, ctx: request_map(force=True))
    S.hdrio_presets = CollectionProperty(type=HDRIOPresetItem)'''),
    ('''"hdrio_canvas_w", "hdrio_key_only_changed",''',
     '''"hdrio_canvas_w", "hdrio_key_only_changed", "hdrio_map_res", "hdrio_map_live_res",'''),
    # ---- 8. timers / state cleanup on unregister
    ('''    if _PREVIEW["ui_handle"] is not None:
        try:''',
     '''    for fn in (_map_timer,):
        try:
            if bpy.app.timers.is_registered(fn):
                bpy.app.timers.unregister(fn)
        except Exception:
            pass
    _MAP.update(timer=False, dirty=False, key=None, final=False, job=None, status="", size=(0, 0))
    if _PREVIEW["ui_handle"] is not None:
        try:'''),
]
