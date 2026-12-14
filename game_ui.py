"""The Blender side of game_pull: where the extractor and the game are, the file list, importing a
model straight from the game, and pulling the files a model needs (its graph objects, shaders,
compounds, textures, cloth) as they are asked for.
"""
import os

import bpy

from . import game_pull as GP
from . import graph_ui
from . import mgraph as MG


# ---- settings in the tool's settings file ------------------------------------------------------------
def load_settings():
    mem = graph_ui._memory()
    saved = mem.get("game_pull") if isinstance(mem.get("game_pull"), dict) else {}
    for k in GP.SETTINGS:
        GP.SETTINGS[k] = str(saved.get(k) or "")
    GP.INDEX_DIR[0] = os.path.dirname(graph_ui._memory_file())


def save_settings():
    import json
    mem = graph_ui._memory()
    mem["game_pull"] = dict(GP.SETTINGS)
    try:
        with open(graph_ui._memory_file(), "w", encoding="utf-8") as fh:
            json.dump(mem, fh, indent=1)
    except OSError as e:
        print(f"[AFoPMT] {e}")
    _forget_misses()


def _forget_misses():
    """Files looked for and not found may be there to pull now."""
    for k in [k for k, v in MG._game_file_cache.items() if v is None]:
        del MG._game_file_cache[k]
    _state[0] = None


_state = [None]


_looked = [False]


def state():
    if _state[0] is None:
        if not _looked[0]:                     # once a session: what can be found without asking
            _looked[0] = True
            try:
                if GP.detect():
                    save_settings()
            except Exception as e:             # noqa: BLE001
                print(f"[AFoPMT] game files: {e}")
        _state[0] = GP.state()
    return _state[0]


# ---- the hook: a game file that isn't on disk is pulled from the game -------------------------------
_pulled = []        # what was pulled this session (shown in the panel)
_errors = []


def pull_hook(near, rel):
    """Called when the tool looks for a game file (by its game path) and it isn't among the loose
    files: pulls it from the game into the folder of loose files `near` sits in (else the folder
    in the settings). -> path or None. Never raises."""
    try:
        if not GP.ready() or building():       # (not while the list is being rewritten)
            return None
        root = GP.out_root_for(near)
        if not root:
            return None
        p = GP.pull(rel, root)
        if p and p not in _pulled and not _was_there.get(p):
            _pulled.append(p)
        return p
    except GP.PullError as e:
        if str(e) not in _errors:
            _errors.append(str(e))
            print(f"[AFoPMT] game files: {e}")
        return None
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] game files: {rel}: {e}")
        return None


_was_there = {}


def pull_many(rels, root):
    """-> ([paths], [lines])"""
    got, lines = [], []
    for rel in rels:
        try:
            before = GP._existing(root, rel)
            p = GP.pull(rel, root)
            if p:
                got.append(p)
                if before:
                    _was_there[p] = True
                elif p not in _pulled:
                    _pulled.append(p)
            else:
                lines.append(f"{rel}: not in the game")
        except GP.PullError as e:
            lines.append(str(e))
    return got, lines


# ---- operators --------------------------------------------------------------------------------------
class AMTGameFolder(bpy.types.Operator):
    """Choose a folder"""
    bl_idname = "amt.game_folder"
    bl_label = "Choose Folder"

    kind: bpy.props.EnumProperty(items=[
        ("extractor", "Tsaheylu Extractor", "The folder you installed Tsaheylu Extractor in. Its reader is used to read the game's archives; "
                                            "nothing of it is copied"),
        ("game", "Game", "Where Avatar: Frontiers of Pandora is installed"),
        ("out", "Loose game files", "The folder pulled files go into, laid out as the game has them (blue/...). "
                                    "Your folder of exported game files, if you have one"),
        ("oodle", "Oodle decoder", "Only if the bundled Oodle decoder doesn't load on this system: a folder that has the pp_ooz library")])
    directory: bpy.props.StringProperty(subtype='DIR_PATH')
    clear: bpy.props.BoolProperty(default=False, options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return {
            "extractor": "The folder you installed Tsaheylu Extractor in. Its reader is used to read the game's archives; nothing of it is copied",
            "game": "Where Avatar: Frontiers of Pandora is installed",
            "out": "The folder pulled files go into, laid out as the game has them (blue/...): your folder of exported game files, if you have one",
            "oodle": "Only if the bundled Oodle decoder doesn't load on this system: a folder that has the pp_ooz library"}[properties.kind]

    def invoke(self, context, event):
        if self.clear:
            return self.execute(context)
        cur = GP.SETTINGS.get(self.kind) or ""
        if cur and os.path.isdir(cur):
            self.directory = cur + os.sep
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        d = "" if self.clear else os.path.normpath(bpy.path.abspath(self.directory)) if self.directory else ""
        if self.kind == "extractor" and d:
            r = GP.resolve_extractor_dir(d)
            if not r:
                self.report({'ERROR'}, "That isn't a Tsaheylu Extractor folder (sdf_reader.py and sdf_toc.py should be in it).")
                return {'CANCELLED'}
            d = r
            if not GP.resolve_game_dir(GP.SETTINGS.get("game") or ""):
                g = GP.extractor_game_dir(r)
                if g:
                    GP.SETTINGS["game"] = g
        elif self.kind == "game" and d:
            r = GP.resolve_game_dir(d)
            if not r:
                self.report({'ERROR'}, "The game's archives aren't in that folder (it should have rogue/sdf/pc/data in it).")
                return {'CANCELLED'}
            d = r
        GP.SETTINGS[self.kind] = d
        save_settings()
        return {'FINISHED'}


class AMTGameDetect(bpy.types.Operator):
    """Look for your Tsaheylu Extractor and the game in the usual places: Pandora Paint's own setup if it is installed, Desktop / Downloads / Documents, Steam and Ubisoft Connect libraries"""
    bl_idname = "amt.game_detect"
    bl_label = "Find Automatically"

    def execute(self, context):
        got = GP.detect()
        save_settings()
        if got:
            self.report({'INFO'}, "Found: " + ", ".join(f"{k} ({v})" for k, v in got.items()))
        else:
            st = GP.state()
            self.report({'INFO'} if st["extractor"] and st["game"] else {'WARNING'},
                        "Nothing new was found" + ("" if st["extractor"] else ": choose your Tsaheylu Extractor folder"))
        return {'FINISHED'}


# ---- building the file list: on a thread of its own, so Blender stays usable ----------------------
_build = {"thread": None, "stop": False, "text": "", "frac": 0.0, "done": None, "note": "", "ok": True}


def building():
    t = _build["thread"]
    return t is not None and t.is_alive()


def _redraw():
    try:
        for w in bpy.context.window_manager.windows:
            for a in w.screen.areas:
                if a.type == 'VIEW_3D':
                    a.tag_redraw()
    except Exception:                          # noqa: BLE001
        pass


def _build_worker():
    def prog(text, frac):
        _build["text"], _build["frac"] = text, max(0.0, min(1.0, frac))
    try:
        res = GP.build_index(prog, cancel=lambda: _build["stop"])
        _build["done"] = (True, f"{res['files']:,} game files listed, from {res['packs']} archive set(s)")
    except GP.Cancelled as e:
        _build["done"] = (False, str(e))
    except GP.PullError as e:
        _build["done"] = (False, str(e))
    except Exception as e:                     # noqa: BLE001
        import traceback
        traceback.print_exc()
        _build["done"] = (False, f"The file list couldn't be built: {e}")


def _build_finish():
    """On Blender's own thread, once the worker is done: the panel shows the outcome."""
    done = _build["done"]
    _build["thread"], _build["done"] = None, None
    if done:
        _build["ok"], _build["note"] = done
        print(f"[AFoPMT] {done[1]}")
    _forget_misses()
    _redraw()


def _build_timer():
    if building():
        _redraw()
        return 0.25
    _build_finish()
    return None


def start_build(wait=False):
    """Starts reading the file list. wait=True (no window: tests, scripts) reads it here and now."""
    if building():
        return False
    _build.update(stop=False, text="Starting", frac=0.0, done=None, note="")
    import threading
    t = threading.Thread(target=_build_worker, name="afop-file-list", daemon=True)
    _build["thread"] = t
    t.start()
    if wait:
        t.join()
        _build_finish()
    else:
        bpy.app.timers.register(_build_timer, first_interval=0.25)
    return True


def stop_build(wait=False):
    _build["stop"] = True
    t = _build["thread"]
    if wait and t is not None:
        t.join(20)


class AMTGameIndex(bpy.types.Operator):
    """Read the list of the game's files through your Tsaheylu Extractor. Takes a few minutes, in the background: you can keep working, and stop it. Needed once, and again after a game update"""
    bl_idname = "amt.game_index"
    bl_label = "Build File List"

    def execute(self, context):
        if building():
            self.report({'INFO'}, "The file list is already being built")
            return {'CANCELLED'}
        try:                                   # (what can be said straight away is)
            GP.load_cipher(GP.resolve_extractor_dir(GP.SETTINGS.get("extractor") or ""))
        except GP.PullError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        start_build(wait=bpy.app.background)
        if bpy.app.background:
            self.report({'INFO'} if _build["ok"] else {'ERROR'}, _build["note"])
            return {'FINISHED'} if _build["ok"] else {'CANCELLED'}
        return {'FINISHED'}


class AMTGameIndexStop(bpy.types.Operator):
    """Stop reading the file list. Archive sets already read are kept, so building again carries on from there"""
    bl_idname = "amt.game_index_stop"
    bl_label = "Stop"

    def execute(self, context):
        stop_build()
        return {'FINISHED'}


def graphs_for_model(rel, limit=12):
    """Graph objects the game has whose name has the model's in it."""
    stem = os.path.splitext(os.path.basename(rel))[0].lower()
    return [n for n in GP.search(stem, ".mgraphobject", 40)
            if stem in os.path.basename(n).lower()][:limit]


class AMTGameImport(bpy.types.Operator):
    """Pull this model from the game into your folder of loose game files (with its cloth file and the graph objects named after it) and import it"""
    bl_idname = "amt.game_import"
    bl_label = "Import From Game"

    name: bpy.props.StringProperty()

    def execute(self, context):
        root = GP.SETTINGS.get("out") or ""
        if not root or not os.path.isdir(root):
            self.report({'ERROR'}, "Choose the folder pulled files go into first.")
            return {'CANCELLED'}
        rel = self.name
        want = [rel, os.path.splitext(rel)[0] + ".mcloth"] + graphs_for_model(rel)
        got, lines = pull_many(want, root)
        model = next((p for p in got if p.lower().endswith(".mmb")), None)
        if model is None:
            self.report({'ERROR'}, "; ".join(lines) or "The model couldn't be read from the game.")
            return {'CANCELLED'}
        r = bpy.ops.import_scene.afop_mmb(filepath=model)
        graphs = [p for p in got if p.lower().endswith(".mgraphobject")]
        gs = context.scene.amt_game
        gs.last = (f"{os.path.basename(model)} imported; {len(graphs)} graph object(s) pulled"
                   + (": " + ", ".join(os.path.basename(g) for g in graphs[:3]) + (" ..." if len(graphs) > 3 else "") if graphs else ""))
        self.report({'INFO'}, gs.last)
        return r


class AMTGamePull(bpy.types.Operator):
    """Pull this file from the game into your folder of loose game files (the exact game bytes)"""
    bl_idname = "amt.game_pull"
    bl_label = "Pull From Game"

    name: bpy.props.StringProperty()

    def execute(self, context):
        root = GP.SETTINGS.get("out") or ""
        if not root or not os.path.isdir(root):
            self.report({'ERROR'}, "Choose the folder pulled files go into first.")
            return {'CANCELLED'}
        got, lines = pull_many([self.name], root)
        if not got:
            self.report({'ERROR'}, "; ".join(lines) or "Not in the game.")
            return {'CANCELLED'}
        context.scene.amt_game.last = f"{got[0]}"
        self.report({'INFO'}, f"Pulled to {got[0]}")
        return {'FINISHED'}


# ---- the search list ----------------------------------------------------------------------------------
MAX_RESULTS = 80
_typing = [0]


def _apply_search(gs):
    gs.results.clear()
    gs.more = False
    text = gs.search.strip()
    if not text or not GP.ready() or building():
        return
    ext = {"MMB": ".mmb", "GRAPH": ".mgraphobject", "ANY": None}[gs.kind]
    found = GP.search(text, ext, MAX_RESULTS + 1)
    gs.more = len(found) > MAX_RESULTS
    for n in found[:MAX_RESULTS]:
        it = gs.results.add()
        it.name = n
    gs.result_index = 0


def _on_search(self, context):
    """The list is filled a moment after the typing stops, not on every letter."""
    _typing[0] += 1
    mine = _typing[0]
    if bpy.app.background:
        return _apply_search(self)
    scene = self.id_data

    def later():
        if mine == _typing[0]:
            try:
                _apply_search(scene.amt_game)
                _redraw()
            except ReferenceError:             # (the scene is gone)
                pass
        return None
    bpy.app.timers.register(later, first_interval=0.12)


class AMTGameResult(bpy.types.PropertyGroup):
    pass            # (name: the game path)


class AMTGameSettings(bpy.types.PropertyGroup):
    search: bpy.props.StringProperty(name="Find", update=_on_search, options={'TEXTEDIT_UPDATE'},
                                     description="Words of a game file's name or path, e.g. 'banshee bridle'")
    kind: bpy.props.EnumProperty(name="Kind", update=_on_search, default="MMB", items=[
        ("MMB", "Models", "Models (.mmb): Import pulls one and loads it"),
        ("GRAPH", "Graph objects", "Graph objects (.mgraphobject)"),
        ("ANY", "Any file", "Every game file")])
    results: bpy.props.CollectionProperty(type=AMTGameResult)
    result_index: bpy.props.IntProperty()
    more: bpy.props.BoolProperty()
    setup_open: bpy.props.BoolProperty(default=False)
    last: bpy.props.StringProperty()


class AMT_UL_game(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        low = item.name.lower()
        row = layout.row(align=True)
        row.label(text=os.path.basename(item.name), icon="MESH_DATA" if low.endswith(".mmb") else "FILE")
        sub = row.row()
        sub.alignment = 'RIGHT'
        if low.endswith(".mmb"):
            sub.operator("amt.game_import", text="Import", icon="IMPORT").name = item.name
        else:
            sub.operator("amt.game_pull", text="Pull", icon="IMPORT").name = item.name


def _short(p, n=46):
    return p if len(p) <= n else "..." + p[-(n - 3):]


def draw_game(lay, context):
    gs = context.scene.amt_game
    st = state()
    need_setup = not st["ready"]
    box = lay.box()
    r = box.row()
    r.prop(gs, "setup_open", text="", icon='TRIA_DOWN' if (gs.setup_open or need_setup) else 'TRIA_RIGHT', emboss=False)
    r.label(text="Set up" + ("" if st["ready"] else ": " + st["why"]), icon="CHECKMARK" if st["ready"] else "ERROR")
    if gs.setup_open or need_setup:
        col = box.column(align=True)
        for kind, title, val in (("extractor", "Tsaheylu Extractor", st["extractor"]),
                                 ("game", "Game", st["game"]),
                                 ("out", "Pull files into", GP.SETTINGS.get("out") or "")):
            r = col.row(align=True)
            r.label(text=f"{title}: {_short(val) if val else 'not set'}", icon="CHECKMARK" if val else "DOT")
            r.operator("amt.game_folder", text="", icon="FILE_FOLDER").kind = kind
        if not st["oodle"] or GP.SETTINGS.get("oodle"):
            r = col.row(align=True)
            r.label(text="Oodle decoder: " + (_short(st["oodle"]) if st["oodle"] else "none for this system"),
                    icon="CHECKMARK" if st["oodle"] else "ERROR")
            r.operator("amt.game_folder", text="", icon="FILE_FOLDER").kind = "oodle"
        if not (st["extractor"] and st["packs"] and st["oodle"]):
            box.operator("amt.game_detect", icon="VIEWZOOM")
        if building():
            r = box.row(align=True)
            if hasattr(r, "progress"):
                r.progress(factor=_build["frac"], text="%s  %d%%" % (_build["text"], int(_build["frac"] * 100)))
            else:
                r.label(text="%s  %d%%" % (_build["text"], int(_build["frac"] * 100)), icon="TIME")
            r.operator("amt.game_index_stop", text="", icon="CANCEL")
            box.label(text="You can keep working while this runs.", icon="INFO")
        elif st["extractor"] and st["packs"]:
            r = box.row()
            txt = ("Build file list (a few minutes)" if not st["indexed"]
                   else "Build file list again" if st["stale"] else f"File list: {st['files']:,} files")
            r.operator("amt.game_index", text=txt, icon="FILE_REFRESH")
    if _build["note"] and not building():
        box.label(text=_short(_build["note"], 64), icon="CHECKMARK" if _build["ok"] else "ERROR")
    if not st["ready"] or building():
        return
    r = lay.row(align=True)
    r.prop(gs, "search", text="", icon="VIEWZOOM")
    r.prop(gs, "kind", text="")
    if len(gs.results):
        lay.template_list("AMT_UL_game", "", gs, "results", gs, "result_index", rows=min(8, max(3, len(gs.results))))
        if 0 <= gs.result_index < len(gs.results):
            lay.label(text=_short(gs.results[gs.result_index].name, 60), icon="FILE_FOLDER")
        if gs.more:
            lay.label(text=f"The first {MAX_RESULTS} are shown: add a word to narrow it down.", icon="INFO")
    elif gs.search.strip():
        lay.label(text="No game file has those words in its path.", icon="INFO")
    if gs.last:
        lay.label(text=_short(gs.last, 64), icon="INFO")
    if _pulled:
        lay.label(text=f"{len(_pulled)} file(s) pulled from the game this session", icon="IMPORT")
    for e in _errors[-2:]:
        lay.label(text=_short(e, 70), icon="ERROR")


classes = (AMTGameResult, AMTGameSettings, AMTGameFolder, AMTGameDetect, AMTGameIndex, AMTGameIndexStop, AMTGameImport, AMTGamePull, AMT_UL_game)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.amt_game = bpy.props.PointerProperty(type=AMTGameSettings)
    try:
        load_settings()
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] game files: {e}")
    MG.GAME_PULL[0] = pull_hook


def unregister():
    stop_build(wait=True)
    MG.GAME_PULL[0] = None
    try:
        del bpy.types.Scene.amt_game
    except Exception:                          # noqa: BLE001
        pass
    for c in reversed(classes):
        try:
            bpy.utils.unregister_class(c)
        except Exception:                      # noqa: BLE001
            pass
