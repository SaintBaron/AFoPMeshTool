"""Check for Game: one list, before an export, of what won't work in game.

Two parts:
  * the export itself, run as a preview (every file put back afterwards): whatever it would warn
    about - meshes no graph object draws, textures it can't use, cloth, a model that doesn't read
    back - is what a real export would warn about, word for word;
  * a few looks at the scene for what the export quietly works around: vertices with no bone
    weights (pinned to one bone), weights on vertex groups that aren't bones (ignored), more weights
    on a vertex than its mesh stores (the lightest dropped), a textured mesh with no UV map, and
    textures that aren't on disk or are too big.
Problems (the game won't show it as it looks here) are listed first; notes (what the export will do
by itself) after them."""
import os
import tempfile
import textwrap
import time

import bpy

LAST = {}                                      # (the last check: shown in the panel)

_PROBLEM_WORDS = ("INCOMPLETE", "not updated", "SKIPPED", "won't", "couldn't", "can't", "failed",
                  "isn't on disk", "Graph objects are off", "not written", "Nothing was exported")
_SKIP_WORDS = ("PREVIEW ONLY", "Preview of exporting", "the export would write")


def _pkg():
    import sys
    return sys.modules[__package__]             # (the add-on's main module)


def _export_objects(asset):
    """The mesh objects an export takes: the model's, or every mesh in the scene with no model."""
    from . import scene_sync as SS
    if asset is not None:
        try:
            objs = list(SS._model_objects(asset))
        except Exception:                      # noqa: BLE001
            objs = []
    else:
        objs = [o for o in bpy.context.scene.objects if o.type == 'MESH']
    from . import export_include
    took = set(export_include.split(bpy.context, asset)[0])
    return [o for o in objs if o in took and len(o.data.vertices)]


def _base(name):
    import re
    nm = re.sub(r"\.\d{3}$", "", name)
    return re.sub(r"_LOD\d+$", "", nm)


def _scene_checks(asset):
    """-> (problems, notes) from the scene alone."""
    from . import scene_sync as SS
    M = _pkg()
    problems, notes = [], []
    objs = _export_objects(asset)
    by_obj_mesh = {}
    if asset is not None:
        for m in asset.meshes:
            if m.lods:
                by_obj_mesh[m.lods[0].blender_obj_name or f"{m.name}_LOD0"] = m
    rigid = []
    import re
    for o in objs:
        if re.search(r"_LOD[1-9]\d*(\.\d{3})?$", o.name):
            continue                           # (other LODs follow LOD0)
        name = _base(o.name)
        arm = SS.export_armature(asset, o)
        bones = []
        if asset is not None and getattr(asset, "bones", None):
            bones = [b.name for b in asset.bones]
        elif arm is not None:
            bones = [b.name for b in arm.data.bones]
        me = o.data
        if bones:
            bone_set = set(bones)
            gname = {g.index: g.name for g in o.vertex_groups}
            not_bones = set()
            none_ = 0
            mesh = by_obj_mesh.get(o.name)
            cap = None
            if mesh is not None:
                rewrite = bpy.context.scene.SWOMT.export_weights or len(me.vertices) != mesh.lods[0].vertex_count
                if rewrite:
                    try:
                        cap = M._max_weights_for_mesh(mesh)
                    except Exception:          # noqa: BLE001
                        cap = None
            over = 0
            for v in me.vertices:
                n = 0
                for g in v.groups:
                    if g.weight <= 0:
                        continue
                    gn = gname.get(g.group)
                    if gn in bone_set:
                        n += 1
                    elif gn is not None:
                        not_bones.add(gn)
                if n == 0:
                    none_ += 1
                elif cap is not None and n > cap:
                    over += 1
            try:
                pin = SS.pin_bone(o, asset) if asset is not None and getattr(asset, "bones", None) else bones[0]
            except Exception:                  # noqa: BLE001
                pin = o.parent_bone if (o.parent_type == 'BONE' and o.parent_bone in bone_set) else bones[0]
            if none_ and none_ < len(me.vertices):
                problems.append(f"{name}: {none_} of {len(me.vertices)} vertices have no bone weights - the export "
                                f"pins them to '{pin}', so they won't bend with the rest of the mesh")
            elif none_:
                rigid.append((name, pin))
            if not_bones:
                shown = sorted(not_bones)
                notes.append(f"{name}: weights on {', '.join(repr(x) for x in shown[:4])}"
                             f"{' ...' if len(shown) > 4 else ''} are ignored - the skeleton has no bone of that name")
            if over:
                notes.append(f"{name}: {over} vertices have more bone weights than this mesh stores ({cap}) - "
                             f"the lightest are dropped")
        images = []
        for slot in o.material_slots:
            mat = slot.material
            if mat is None or not mat.node_tree:
                continue
            for n in mat.node_tree.nodes:
                if n.type == 'TEX_IMAGE' and n.image is not None and n.image not in images:
                    images.append(n.image)
        m0 = by_obj_mesh.get(o.name)
        game_has_none = m0 is not None and not getattr(m0, "uv_count", 1)
        if images and not me.uv_layers and not game_has_none:
            # (a mesh the game's own file stores with no UV map is drawn untextured there too: not a
            # problem - only a new mesh, or one the game gives a UV map, needs one)
            problems.append(f"{name}: it has a texture but no UV map - in game the texture can't be placed "
                            f"(the export gives it an empty UV map)")
        for im in images:
            if im.packed_file is not None or im.source not in ('FILE', 'SEQUENCE', 'TILED'):
                continue
            path = bpy.path.abspath(im.filepath)
            if im.get("afop_asset_path"):      # (a game texture the import loaded: the game has it)
                continue
            if not path or not os.path.isfile(path):
                problems.append(f"{name}: texture '{im.name}' isn't on disk ({path or 'no file'}) - it can't be "
                                f"written for the game")
                continue
            try:
                from . import graph_ui as GU
                w, h = im.size[:]
                big = GU._image_too_big(path, w, h) if w and h else None
            except Exception:                  # noqa: BLE001
                big = None
            if big:
                problems.append(f"{name}: {big}")
    if rigid and any(r[0] for r in rigid):
        weighted = len(objs) - len(rigid)
        if weighted > 0:                       # (a skinned model with some meshes on one bone)
            for name, pin in rigid:
                notes.append(f"{name} has no bone weights: it moves rigidly with '{pin}'")
    return problems, notes


def _export_target(context):
    """Where an export would go now (the panel's Export), or a scratch file for a model made from the
    scene."""
    M = _pkg()
    sw = context.scene.SWOMT
    if M.asset is not None and sw.AssetPath:
        try:
            return M._export_path(sw.AssetPath, sw.overwrite_existing), False
        except Exception:                      # noqa: BLE001
            pass
    d = tempfile.mkdtemp(prefix="amt_check_")
    return os.path.join(d, "check.mmb"), True


_GAP = None


def _game_gap(t, context):
    """'<graph>: INCOMPLETE - mesh 'X' is in the model but no node of the graph draws it' where the
    game's own files have the same gap - its own version of that graph object doesn't draw X either,
    and X is one of the game model's meshes (a graph object that draws only some of a model's meshes,
    as a rider's or a quest's does): -> a note for it, else None."""
    import re
    m = re.match(r"^(.+?\.mgraphobject): INCOMPLETE - mesh '(.+?)' is in the model but no node of the graph draws it", t)
    if not m:
        return None
    gname, mesh = m.group(1), m.group(2)
    from . import graph_ui as GU
    M = _pkg()
    try:
        path = next(l.path for l in GU._gs(context).links if os.path.basename(l.path) == gname)
    except StopIteration:
        return None
    try:
        src = M._real_of_bak(context.scene.SWOMT.AssetPath or "")
        orig_model = src + ".bak" if os.path.isfile(src + ".bak") else src
        if mesh not in set(GU.model_mesh_names(orig_model)):
            return None                        # (a mesh the game's model doesn't have: a real gap)
        # (the game's own version: the .bak the tool keeps before it first writes a graph object,
        # else the file itself, never written by the tool)
        orig_graph = path + ".bak" if os.path.isfile(path + ".bak") else path
        gf = GU.MG.GraphFile(orig_graph)
        stems = {GU.MG.model_stem(src)}
        if GU.mesh_nodes_of(gf, mesh, stems):
            return None                        # (the game's own graph draws it: lost since - a problem)
    except Exception:                          # noqa: BLE001
        return None
    return f"{gname} doesn't draw '{mesh}' - nor does the game's own version of it (it draws only some of the model)"


def _classify(line, problems, notes, context=None):
    t = " ".join(str(line).split())
    if not t or any(w in t for w in _SKIP_WORDS) or t.startswith("Graph objects: "):
        return                                 # ('Graph objects: ...' repeats the lines themselves)
    if t.startswith("Error: "):
        t = t[7:]
    if context is not None and "INCOMPLETE" in t:
        same = _game_gap(t, context)
        if same is not None:
            if same not in notes:
                notes.append(same)
            return
    if any(w in t for w in _PROBLEM_WORDS):
        if t not in problems:
            problems.append(t)
    else:
        if t.startswith("NOTE - "):
            t = t[7:]
        if t not in notes:
            notes.append(t)


def run(context):
    """The check. -> LAST (also kept for the panel)."""
    M = _pkg()
    from . import graph_ui as GU
    # (the export leaves edit mode; the check returns to it, on the same object)
    was_mode = context.mode
    was_active = context.view_layer.objects.active
    if was_mode != 'OBJECT' and was_active is not None:
        try:
            bpy.ops.object.mode_set(mode='OBJECT')   # (edits made in edit mode are what's checked)
        except Exception:                      # noqa: BLE001
            pass
    try:
        return _run(context, M, GU)
    finally:
        if was_mode == 'EDIT_MESH' and was_active is not None and was_active.name in bpy.data.objects:
            try:
                context.view_layer.objects.active = was_active
                bpy.ops.object.mode_set(mode='EDIT')
            except Exception:                  # noqa: BLE001
                pass


def _run(context, M, GU):
    problems, notes = _scene_checks(M.asset)
    target, scratch = _export_target(context)
    prev_log, prev_full = list(GU._last_log), list(GU._full_log)
    prev_preview = dict(M._last_preview)
    GU.capture = []
    M._check_capture = []
    files = None
    try:
        try:
            r = bpy.ops.export_scene.afop_mmb(filepath=target, preview_only=True)
        except RuntimeError as e:              # (an export that reports an error raises it here)
            r = {'CANCELLED'}
            for ln in str(e).splitlines():
                _classify(ln, problems, notes)
        if r == {'FINISHED'} and M._last_preview.get("summary"):
            sm = M._last_preview["summary"]
            parts = [f"{len(sm[k])} {k}" for k in ("new", "replaced", "removed") if sm.get(k)]
            files = ", ".join(parts) or "no files"
        for ln in GU.capture:
            _classify(ln, problems, notes, context)
        for level, msg in M._check_capture:
            t = " ".join(str(msg).split())
            if t.startswith("Graph objects: "):
                continue                       # (the graph lines again, gathered into one report)
            if level in ("ERROR", "WARNING"):
                if t and "INCOMPLETE" in t and _game_gap(t, context) is not None:
                    continue
                if t and t not in problems and not any(w in t for w in _SKIP_WORDS):
                    problems.append(t)
            else:
                _classify(msg, problems, notes, context)
    finally:
        GU.capture = None
        M._check_capture = None
        GU._last_log, GU._full_log[:] = prev_log, prev_full
        M._last_preview.clear()
        M._last_preview.update(prev_preview)
        if scratch:
            try:
                import shutil
                shutil.rmtree(os.path.dirname(target), ignore_errors=True)
            except Exception:                  # noqa: BLE001
                pass
    LAST.clear()
    LAST.update(when=time.time(), target=None if scratch else target, problems=problems, notes=notes,
                files=files, exported_ok=(files is not None))
    print("[AFoPMT] check for game: " + (f"{len(problems)} problem(s)" if problems else "ready"))
    for p in problems:
        print("[AFoPMT]   PROBLEM " + p)
    for n in notes:
        print("[AFoPMT]   note    " + n)
    return LAST


class AMT_OT_check_export(bpy.types.Operator):
    """Run the export as a preview and look over the scene: lists what won't work in game - meshes
    no graph object draws, textures it can't use, vertices with no bone weights - before anything is
    written. Nothing is written"""
    bl_idname = "amt.check_export"
    bl_label = "Check for Game"

    @classmethod
    def poll(cls, context):
        return any(o.type == 'MESH' for o in context.scene.objects)

    def execute(self, context):
        try:
            context.window.cursor_set('WAIT')  # (it takes as long as an export)
        except Exception:                      # noqa: BLE001
            pass
        try:
            res = run(context)
        except Exception as e:                 # noqa: BLE001
            import traceback
            traceback.print_exc()
            self.report({'ERROR'}, f"The check couldn't run: {e}")
            return {'CANCELLED'}
        finally:
            try:
                context.window.cursor_set('DEFAULT')
            except Exception:                  # noqa: BLE001
                pass
        n = len(res["problems"])
        self.report({'WARNING'} if n else {'INFO'},
                    f"Check for game: {n} problem(s) - listed in the panel" if n else
                    "Check for game: nothing found that won't work in game")
        return {'FINISHED'}


class AMT_OT_check_dismiss(bpy.types.Operator):
    """Hide the check's list"""
    bl_idname = "amt.check_dismiss"
    bl_label = "Dismiss Check"

    def execute(self, context):
        LAST.clear()
        return {'FINISHED'}


def _wrap(col, text, width, icon='NONE', first_icon=True):
    lines = textwrap.wrap(text, width) or [""]
    for i, ln in enumerate(lines):
        col.label(text=ln if i == 0 else "    " + ln, icon=icon if (i == 0 and first_icon) else 'BLANK1')


def draw(layout, context):
    """The panel's top box: the button, and the last check's list."""
    row = layout.row()
    row.operator(AMT_OT_check_export.bl_idname, text="Check for Game", icon="VIEWZOOM")
    if not LAST:
        return
    width = 40
    try:
        width = max(28, int((context.region.width - 50) / 7))
    except Exception:                          # noqa: BLE001
        pass
    b = layout.box()
    head = b.row()
    probs, notes = LAST.get("problems") or [], LAST.get("notes") or []
    age = time.strftime("%H:%M", time.localtime(LAST.get("when", time.time())))
    if probs:
        head.label(text=f"{len(probs)} problem(s) for the game (checked {age})", icon="ERROR")
    else:
        head.label(text=f"Ready for the game (checked {age})", icon="CHECKMARK")
    head.operator(AMT_OT_check_dismiss.bl_idname, text="", icon="X")
    col = b.column(align=True)
    for p in probs[:8]:
        _wrap(col, p, width, icon="DOT")
    if len(probs) > 8:
        col.label(text=f"... and {len(probs) - 8} more (all in the console)")
    if LAST.get("files"):
        col.label(text=f"An export would write: {LAST['files']}", icon="FILE")
    if notes:
        wm = context.window_manager
        r = b.row()
        r.prop(wm, "amt_check_notes", text=f"{len(notes)} note(s): what the export does by itself",
               icon='TRIA_DOWN' if wm.amt_check_notes else 'TRIA_RIGHT', emboss=False)
        if wm.amt_check_notes:
            c2 = b.column(align=True)
            for n in notes[:12]:
                _wrap(c2, n, width, icon="INFO")
            if len(notes) > 12:
                c2.label(text=f"... and {len(notes) - 12} more (all in the console)")


_classes = (AMT_OT_check_export, AMT_OT_check_dismiss)


def register():
    for c in _classes:
        bpy.utils.register_class(c)
    bpy.types.WindowManager.amt_check_notes = bpy.props.BoolProperty(name="Notes", default=False)


def unregister():
    for c in reversed(_classes):
        try:
            bpy.utils.unregister_class(c)
        except Exception:                      # noqa: BLE001
            pass
    try:
        del bpy.types.WindowManager.amt_check_notes
    except Exception:                          # noqa: BLE001
        pass
    LAST.clear()
