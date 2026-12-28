"""The Blender side of game_pull: where the extractor and the game are, the file list, importing a
model straight from the game, and pulling the files a model needs (its graph objects, shaders,
compounds, textures, cloth) as they are asked for.
"""
import os

import bpy

from . import game_pull as GP
from . import graph_ui
from . import mgraph as MG

# ---- who owns the background work --------------------------------------------------------------------
# Turning the add-on off and on again loads this module afresh; a worker of the old one may still be
# finishing. The registry below lives as long as Blender does: each time the add-on is turned on is a
# generation, and a worker or timer of an earlier one does nothing more (no new work, no saving,
# no redraws) - and while one is still stopping, no new file list or graph read starts.
import sys as _sys
import types as _types
_REG = _sys.modules.get("_afop_mesh_tool_workers")
if _REG is None:
    _REG = _sys.modules["_afop_mesh_tool_workers"] = _types.ModuleType("_afop_mesh_tool_workers")
    _REG.gen, _REG.threads = 0, {}
_GEN = [0]                  # (this module's generation: set when registered)
_timers = []                # (the timers this generation registered, unregistered when turned off)


def current():
    """This generation is the add-on as it is now (registered, not turned off since)."""
    return _GEN[0] != 0 and _REG.gen == _GEN[0]


def _timer(fn, first_interval):
    """bpy.app.timers.register, owned by this generation: the call is dropped once it is over."""
    gen = _GEN[0]

    def run():
        if gen == 0 or _REG.gen != gen:
            return None
        return fn()
    _timers.append(run)
    try:
        bpy.app.timers.register(run, first_interval=first_interval)
    except Exception:                          # noqa: BLE001
        pass
    return run


def _own(name, t):
    """A worker of this generation, known to the registry (so a later one waits for it)."""
    t._afop_gen = _GEN[0]
    _REG.threads[name] = t
    return t


def _earlier_running():
    """A worker of an earlier generation still finishing, or None."""
    for name, t in list(_REG.threads.items()):
        if t.is_alive() and getattr(t, "_afop_gen", 0) != _GEN[0]:
            return name
    return None


# ---- settings in the tool's settings file ------------------------------------------------------------
def load_settings():
    mem = graph_ui._memory()
    saved = mem.get("game_pull") if isinstance(mem.get("game_pull"), dict) else {}
    for k in GP.SETTINGS:
        GP.SETTINGS[k] = str(saved.get(k) or "")
    GP.INDEX_DIR[0] = os.path.dirname(graph_ui._memory_file())


def save_settings():
    mem = graph_ui._memory()
    mem["game_pull"] = dict(GP.SETTINGS)
    try:
        graph_ui.write_memory(mem)
    except OSError as e:
        print(f"[AFoPMT] {e}")
    _forget_misses()


def _forget_misses():
    """Files looked for and not found may be there to pull now."""
    for k in [k for k, v in MG._game_file_cache.items() if v is None]:
        del MG._game_file_cache[k]
    _state[0] = None


_state = [None]
_state_last = [None]       # (the last state worked out: shown while it is worked out again)
_looked = [False]
_warm = {"thread": None}


def _bg():
    return bpy.app.background


def warm():
    """Works out where things stand (the settings, the game's archives, the file list, the graph
    links) on a thread of its own, so the panel never waits on the disk to draw: the first look
    after Blender starts reads files the system hasn't cached yet. Redraws when done."""
    if _bg():
        return
    t = _warm["thread"]
    if t is not None and t.is_alive():
        return
    import threading
    graph_ui._memory_file()                    # (resolved here, on the main thread: the thread uses it as is)

    def run():
        try:
            state()
            links_state()
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] game files: {e}")
    t = _own("warm", threading.Thread(target=run, name="afop-game-state", daemon=True))
    _warm["thread"] = t
    t.start()

    def done():
        if t.is_alive():
            return 0.1
        _redraw()
        return None
    _timer(done, 0.1)


def state_for_panel():
    """state() for drawing: never waits. None (or the last state) while it is being worked out."""
    if _state[0] is not None:
        return _state[0]
    if _bg():
        return state()
    warm()
    return _state_last[0]


def links_state_for_panel():
    if _links["state"] is not None or _bg():
        return links_state()
    warm()
    return None


def state():
    if _state[0] is None:
        if not _looked[0]:                     # once a session: what can be found without asking
            _looked[0] = True
            try:
                if GP.detect():
                    save_settings()
            except Exception as e:             # noqa: BLE001
                print(f"[AFoPMT] game files: {e}")
        st = GP.state()
        _state[0] = _state_last[0] = st
        return st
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
            p, before = GP.pull_info(rel, root)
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
                if a.type in ('VIEW_3D', 'PROPERTIES'):
                    a.tag_redraw()
    except Exception:                          # noqa: BLE001
        pass


def _build_worker():
    def prog(text, frac):
        _build["text"], _build["frac"] = text, max(0.0, min(1.0, frac))
    try:
        gen = _GEN[0]
        res = GP.run_job("index", prog, cancel=lambda: _build["stop"] or _REG.gen != gen)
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
    if not current():                          # (turned off meanwhile: nothing more is started)
        return
    _forget_misses()
    _links["state"] = None
    if done and done[0] and not bpy.app.background:   # (a new list: its graph objects are read next)
        _timer(lambda: (start_links(), None)[1], 0.5)
    _redraw()


def _build_timer():
    if building():
        _redraw()
        return 0.25
    _build_finish()
    return None


def start_build(wait=False):
    """Starts reading the file list. wait=True (no window: tests, scripts) reads it here and now."""
    if not current():
        return False
    if _earlier_running() in ("build", "links"):
        _build.update(ok=False, note="The add-on's last run is still stopping: try again in a moment")
        return False
    if building():
        return False
    import threading
    import time
    _build.update(stop=False, text="Starting", frac=0.0, done=None, note="", began=time.monotonic())
    t = _own("build", threading.Thread(target=_build_worker, name="afop-file-list", daemon=True))
    _build["thread"] = t
    t.start()
    if wait:
        t.join()
        _build_finish()
    else:
        _timer(_build_timer, 0.25)
    return True


def stop_build(wait=False):
    _build["stop"] = True
    t = _build["thread"]
    if wait and t is not None:
        t.join(20)


def _stop_all(seconds=10.0):
    """Turning off: every worker of this generation told to stop, then waited for together (at
    most `seconds` in all). -> the names of any still running (they stop at their next check and
    publish nothing)."""
    import time
    _build["stop"] = _links["stop"] = True
    end = time.monotonic() + seconds
    left = []
    for name, t in list(_REG.threads.items()):
        if getattr(t, "_afop_gen", 0) != _GEN[0]:
            continue
        t.join(max(0.0, end - time.monotonic()))
        if t.is_alive():
            left.append(name)
    ended = [job for job in ("index", "links") if GP._procs.get(job) is not None]
    if left and ended:                         # (a build's own process: ended, then its thread let finish)
        for job in ended:
            GP.stop_job(job, 0.5)
        for name, t in list(_REG.threads.items()):
            if name in left:
                t.join(2.0)
        left = [n for n in left if _REG.threads.get(n) is not None and _REG.threads[n].is_alive()]
    return left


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
        if not start_build(wait=bpy.app.background):
            self.report({'INFO'}, _build["note"] or "The file list is already being built")
            return {'CANCELLED'}
        if bpy.app.background:
            self.report({'INFO'} if _build["ok"] else {'ERROR'}, _build["note"])
            return {'FINISHED'} if _build["ok"] else {'CANCELLED'}
        return {'FINISHED'}


# ---- the graph links: which graph objects draw which models (read after the file list) -----------
_links = {"thread": None, "stop": False, "text": "", "frac": 0.0, "done": None, "note": "", "ok": True,
          "state": None, "asked": False}


def links_reading():
    t = _links["thread"]
    return t is not None and t.is_alive()


def links_state():
    if _links["state"] is None:
        try:
            _links["state"] = GP.links_state()
        except Exception:                      # noqa: BLE001
            _links["state"] = {"ready": False, "graphs": 0}
    return _links["state"]


def _links_worker():
    def prog(text, frac):
        _links["text"], _links["frac"] = text, max(0.0, min(1.0, frac))
    try:
        gen = _GEN[0]
        res = GP.run_job("links", prog, cancel=lambda: _links["stop"] or _REG.gen != gen,
                         publish_ok=lambda: _REG.gen == gen)
        _links["done"] = (True, f"{res['graphs']:,} graph objects and compound nodes known"
                                + (f" ({res['reused']:,} unchanged, not read again)" if res.get("reused") else "")
                                + ": a model's materials are found whichever one draws it"
                                + (f" ({res['unread']:,} unreadable)" if res["unread"] else ""))
    except (GP.Cancelled, GP.PullError) as e:
        _links["done"] = (False, str(e))
    except Exception as e:                     # noqa: BLE001
        import traceback
        traceback.print_exc()
        _links["done"] = (False, f"The graph objects couldn't be read: {e}")


def _links_finish():
    done = _links["done"]
    _links["thread"], _links["done"], _links["state"] = None, None, None
    if not current():
        return
    if done:
        _links["ok"], _links["note"] = done
        print(f"[AFoPMT] {done[1]}")
    try:
        from . import extras_ui
        extras_ui._found_graphs.clear()       # (graphs found before may now be found better)
    except Exception:                          # noqa: BLE001
        pass
    _redraw()


def _links_timer():
    if links_reading():
        _redraw()
        return 0.5
    _links_finish()
    return None


def start_links(wait=False):
    """Reads the game's graph objects for the models they name, in the background (wait=True: here
    and now). Not while the file list is being built."""
    if not current():
        return False
    if _earlier_running() in ("build", "links"):
        _links.update(ok=False, note="The add-on's last run is still stopping: try again in a moment")
        return False
    if links_reading() or building():
        return False
    import threading
    import time
    _links.update(stop=False, text="Starting", frac=0.0, done=None, note="", asked=True, began=time.monotonic())
    t = _own("links", threading.Thread(target=_links_worker, name="afop-graph-links", daemon=True))
    _links["thread"] = t
    t.start()
    if wait:
        t.join()
        _links_finish()
    else:
        _timer(_links_timer, 0.5)
    return True


def stop_links(wait=False):
    _links["stop"] = True
    t = _links["thread"]
    if wait and t is not None:
        t.join(20)


def _maybe_start_links():
    """Once a session, when the file list is ready and the graph objects haven't been read for it:
    start reading them (a timer, not from inside a panel's drawing)."""
    if _links["asked"] or bpy.app.background:
        return
    _links["asked"] = True

    def later():
        try:
            if GP.ready() and state()["ready"] and not links_state()["ready"]:
                start_links()
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] graph objects not read: {e}")
        return None
    _timer(later, 1.0)


class AMTGameLinks(bpy.types.Operator):
    """Read every graph object of the game (a few minutes, in the background) to note which models each one draws - so a model whose graph object is named differently still gets its materials and textures"""
    bl_idname = "amt.game_links"
    bl_label = "Read Graph Objects"

    def execute(self, context):
        if not start_links(wait=bpy.app.background):
            self.report({'INFO'}, _links["note"] if _earlier_running() else "Already reading, or the file list is being built")
            return {'CANCELLED'}
        if bpy.app.background:
            self.report({'INFO'} if _links["ok"] else {'ERROR'}, _links["note"])
        return {'FINISHED'}


class AMTGameLinksStop(bpy.types.Operator):
    """Stop reading the graph objects (they are read from the start next time)"""
    bl_idname = "amt.game_links_stop"
    bl_label = "Stop"

    def execute(self, context):
        stop_links()
        return {'FINISHED'}


class AMTGameIndexStop(bpy.types.Operator):
    """Stop reading the file list. Archive sets already read are kept, so building again carries on from there"""
    bl_idname = "amt.game_index_stop"
    bl_label = "Stop"

    def execute(self, context):
        stop_build()
        return {'FINISHED'}


def graphs_for_model(rel, limit=12):
    """Graph objects the game has that draw the model: those that name it inside (once the graph
    objects have been read), then those whose name has the model's in it."""
    stem = os.path.splitext(os.path.basename(rel))[0].lower()
    out = list(GP.graphs_drawing(stem))
    out += [n for n in GP.search(stem, ".mgraphobject", 40)
            if stem in os.path.basename(n).lower() and n not in out]
    return out[:limit]


class AMTGameImport(bpy.types.Operator):
    """Pull this model from the game into your folder of loose game files (with its cloth file and its graph objects) and import it, with its materials and textures"""
    bl_idname = "amt.game_import"
    bl_label = "Import From Game"
    bl_options = {'REGISTER', 'UNDO'}

    name: bpy.props.StringProperty()
    source: bpy.props.StringProperty(description="A graph object or compound node to take the materials from")

    def execute(self, context):
        root = GP.SETTINGS.get("out") or ""
        if not root or not os.path.isdir(root):
            self.report({'ERROR'}, "Choose the folder pulled files go into first.")
            return {'CANCELLED'}
        rel = self.name
        want = [rel, os.path.splitext(rel)[0] + ".mcloth"] + graphs_for_model(rel) + ([self.source] if self.source else [])
        got, lines = pull_many(want, root)
        model = next((p for p in got if p.lower().endswith(".mmb")), None)
        if model is None:
            self.report({'ERROR'}, "; ".join(lines) or "The model couldn't be read from the game.")
            return {'CANCELLED'}
        from . import extras_ui
        extras_ui.auto_materials.last = (0, [])
        src = next((p for p in got if self.source and GP.norm(p).endswith(GP.norm(self.source))), None)
        extras_ui.PREFERRED_SOURCE[0] = (os.path.normcase(os.path.abspath(model)), src) if src else None
        from . import _import_asked
        _import_asked[0] = False
        try:
            r = bpy.ops.import_scene.afop_mmb(filepath=model)
        finally:
            extras_ui.PREFERRED_SOURCE[0] = None
        if _import_asked[0]:                   # (already in the scene: the box that opened decides)
            _import_asked[0] = False
            context.scene.amt_game.last = f"{os.path.basename(model)} is already in the scene: choose what to do in the box that opened"
            self.report({'INFO'}, context.scene.amt_game.last)
            return {'FINISHED'}
        gs = context.scene.amt_game
        n_mat, mat_lines = extras_ui.auto_materials.last
        gs.last = (f"{os.path.basename(model)} imported; " + (mat_lines[0] if mat_lines else "no materials"))
        if len(mat_lines) > 1:
            print("[AFoPMT] " + " | ".join(mat_lines))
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


class AMTGameImportAnim(bpy.types.Operator):
    """Pull this animation from the game and put it on the selected armature (or the selected mesh's):
    import the model it is for first"""
    bl_idname = "amt.game_import_anim"
    bl_label = "Import Animation From Game"
    bl_options = {'REGISTER', 'UNDO'}

    name: bpy.props.StringProperty()
    way: bpy.props.IntProperty(default=-2, options={'SKIP_SAVE'})   # (-2: as the panel says; -1: as stored; n: that way)

    def execute(self, context):
        from . import anim_io
        arm = anim_io.target_armature(context)
        if arm is None:
            self.report({'ERROR'}, "Select the armature to put it on (or one of its meshes): import the model it is for first.")
            return {'CANCELLED'}
        try:
            data = GP.read(self.name)
        except GP.PullError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        if data is None:
            self.report({'ERROR'}, "Not in the game.")
            return {'CANCELLED'}
        root = GP.SETTINGS.get("out") or ""
        if root and os.path.isdir(root):          # (kept with the loose files, as everything pulled is)
            pull_many([self.name], root)
        if context.object is not None and context.object.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        try:
            line = anim_io.bind(context, arm, data=data, start=context.scene.frame_start,
                                name=os.path.splitext(os.path.basename(self.name))[0], game_name=self.name,
                                way=None if self.way == -2 else self.way)
        except anim_io.AnimError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        anim_io.set_preserve_volume(arm, True)
        context.scene.amt_game.last = line[:200]
        self.report({'INFO'}, line)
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
    ext = {"MMB": ".mmb", "GRAPH": ".mgraphobject", "COMPOUND": ".mcompoundnode", "ANIM": ".anim", "ITEM": ".blueitemtype", "ANY": None}[gs.kind]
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
    _timer(later, 0.12)


class AMTGameResult(bpy.types.PropertyGroup):
    pass            # (name: the game path)


class AMTGameSettings(bpy.types.PropertyGroup):
    search: bpy.props.StringProperty(name="Find", update=_on_search, options={'TEXTEDIT_UPDATE'},
                                     description="Words of a game file's name or path, e.g. 'banshee bridle'")
    kind: bpy.props.EnumProperty(name="Kind", update=_on_search, default="MMB", items=[
        ("MMB", "Models", "Models (.mmb): Import pulls one and loads it"),
        ("GRAPH", "Graph objects", "Graph objects (.mgraphobject): choose one to see the models it draws"),
        ("COMPOUND", "Compound nodes", "Compound nodes (.mcompoundnode), where many props are drawn: choose one to see its models"),
        ("ANIM", "Animations", "Animations (.anim): Import puts one on the selected armature (import its model first)"),
        ("ITEM", "Items", "Items (.blueitemtype): Open shows the graph objects one shows, in the Items section"),
        ("ANY", "Any file", "Every game file")])
    results: bpy.props.CollectionProperty(type=AMTGameResult)
    result_index: bpy.props.IntProperty()
    more: bpy.props.BoolProperty()
    setup_open: bpy.props.BoolProperty(default=False)
    last: bpy.props.StringProperty()


SOURCE_KINDS = (".mgraphobject", ".mcompoundnode")
_models_of = {}


def models_of_source(name):
    """The models a graph object or compound node draws (its own mesh nodes, and those of the
    compounds it places), as the game's list names them: ([game path], why none). Read once."""
    hit = _models_of.get(name.lower())
    if hit is not None:
        return hit
    try:
        from .upstream.formats import mgraph as UM
        data = GP.read(name)
        if not data or data[:4] != UM.MAGIC:
            res = ([], "Not a graph file the tool can read")
        else:
            refs = list(UM.referenced_meshes(data))
            for comp in UM.referenced_compounds(data)[:24]:
                try:
                    cd = GP.read(comp)
                    if cd and cd[:4] == UM.MAGIC:
                        refs += UM.referenced_meshes(cd)
                except GP.PullError:
                    pass
            out = []
            for r in refs:
                hit_ = GP.find(r)
                if hit_ and hit_[0] not in out:
                    out.append(hit_[0])
            res = (out, None if out else "It names no model the game has")
    except GP.PullError as e:
        res = ([], str(e))
    if len(_models_of) > 200:
        _models_of.clear()
    _models_of[name.lower()] = res
    return res


class AMT_UL_game(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        low = item.name.lower()
        row = layout.row(align=True)
        row.label(text=os.path.basename(item.name), icon="MESH_DATA" if low.endswith(".mmb") else
                  "ACTION" if low.endswith(".anim") else "FILE")
        sub = row.row()
        sub.alignment = 'RIGHT'
        if low.endswith(".mmb"):
            sub.operator("amt.game_import", text="Import", icon="IMPORT").name = item.name
        elif low.endswith(".anim"):
            sub.operator("amt.game_import_anim", text="Import", icon="IMPORT").name = item.name
        elif low.endswith(".blueitemtype"):
            sub.operator("amt.item_open_game", text="Open", icon="FORWARD").name = item.name
        else:
            sub.operator("amt.game_pull", text="Pull", icon="IMPORT").name = item.name


def _clock(secs):
    secs = max(0, int(secs))
    return "%d:%02d" % (secs // 60, secs % 60) if secs < 3600 else "%d:%02d:%02d" % (secs // 3600, secs // 60 % 60, secs % 60)


def bar_text(state, lead=""):
    """'<lead>NN%  (elapsed, about M:SS left)': the time left once there's enough to go on (a few
    seconds in, and some way along)."""
    import time
    frac = state.get("frac") or 0.0
    secs = time.monotonic() - state.get("began", time.monotonic())
    txt = "%s%d%%  (%s" % (lead, int(frac * 100), _clock(secs))
    if secs >= 5 and 0.02 <= frac < 1:
        txt += ", about %s left" % _clock(secs * (1 - frac) / frac)
    return txt + ")"


def _short(p, n=46):
    return p if len(p) <= n else "..." + p[-(n - 3):]


def draw_game(lay, context):
    gs = context.scene.amt_game
    st = state_for_panel()
    box = lay.box()
    r = box.row()
    if st is None:                             # (worked out on a thread: the panel doesn't wait)
        r.label(text="From the game: looking for the game...", icon="TIME")
        return
    r.prop(gs, "setup_open", text="", icon='TRIA_DOWN' if gs.setup_open else 'TRIA_RIGHT', emboss=False)
    r.label(text="From the game (Tsaheylu Extractor)" + ("" if st["ready"] else ": " + st["why"]),
            icon="CHECKMARK" if st["ready"] else "ERROR")
    if gs.setup_open:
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
    # (shown with the set-up closed too: what is running, and the one thing left to do)
    if gs.setup_open or building() or not st["ready"]:
        if building():
            r = box.row(align=True)
            if hasattr(r, "progress"):
                r.progress(factor=_build["frac"], text=bar_text(_build))
            else:
                r.label(text=bar_text(_build), icon="TIME")
            r.operator("amt.game_index_stop", text="", icon="CANCEL")
            box.label(text=_short(_build["text"], 64), icon="TIME")       # (what it is doing right now)
            box.label(text="You can keep working while this runs.", icon="INFO")
        elif st["extractor"] and st["packs"]:
            r = box.row()
            txt = ("Build file list (a few minutes)" if not st["indexed"]
                   else "Finish building the file list" if st.get("unfinished")
                   else "Build file list again" if st["stale"] else f"File list: {st['files']:,} files")
            r.operator("amt.game_index", text=txt, icon="FILE_REFRESH")
    if _build["note"] and not building():
        box.label(text=_short(_build["note"], 64), icon="CHECKMARK" if _build["ok"] else "ERROR")
    if not st["ready"] or building():
        return
    # the graph links: read once per file list, in the background
    if links_reading():
        r = box.row(align=True)
        if hasattr(r, "progress"):
            r.progress(factor=_links["frac"], text=bar_text(_links, "Graph objects: "))
        else:
            r.label(text=bar_text(_links, "Graph objects: "), icon="TIME")
        r.operator("amt.game_links_stop", text="", icon="CANCEL")
        box.label(text=_short(_links["text"], 64), icon="TIME")
    elif (links_state_for_panel() or {"ready": True})["ready"] is False:
        _maybe_start_links()
        r = box.row()
        r.operator("amt.game_links", text="Read graph objects (finds every model's materials)", icon="FILE_REFRESH")
        if _links["note"]:
            box.label(text=_short(_links["note"], 64), icon="CHECKMARK" if _links["ok"] else "ERROR")
    r = box.row(align=True)
    r.prop(gs, "search", text="", icon="VIEWZOOM")
    r.prop(gs, "kind", text="")
    lay = box
    if len(gs.results):
        lay.template_list("AMT_UL_game", "", gs, "results", gs, "result_index", rows=min(8, max(3, len(gs.results))))
        if 0 <= gs.result_index < len(gs.results):
            sel = gs.results[gs.result_index].name
            lay.label(text=_short(sel, 60), icon="FILE_FOLDER")
            if sel.lower().endswith(SOURCE_KINDS):
                models, why = models_of_source(sel)
                box = lay.box()
                if models:
                    box.label(text=f"Draws {len(models)} model(s) - import one with this file's materials:", icon="MESH_DATA")
                    for m in models[:12]:
                        r = box.row(align=True)
                        r.label(text=_short(os.path.basename(m), 40))
                        op = r.operator("amt.game_import", text="Import", icon="IMPORT")
                        op.name, op.source = m, sel
                    if len(models) > 12:
                        box.label(text=f"... and {len(models) - 12} more")
                else:
                    box.label(text=why or "It draws no model", icon="INFO")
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


classes = (AMTGameResult, AMTGameSettings, AMTGameFolder, AMTGameDetect, AMTGameIndex, AMTGameIndexStop, AMTGameLinks, AMTGameLinksStop, AMTGameImport, AMTGamePull, AMTGameImportAnim, AMT_UL_game)


def register():
    _REG.gen += 1
    _GEN[0] = _REG.gen
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.amt_game = bpy.props.PointerProperty(type=AMTGameSettings)
    try:
        load_settings()
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] game files: {e}")
    MG.GAME_PULL[0] = pull_hook
    warm()                                     # (so the panel has it before it is first looked at)


def unregister():
    gen = _GEN[0]
    if _REG.gen == gen:
        _REG.gen += 1                          # (this generation is over: its timers and workers do nothing more)
    for fn in _timers:
        try:
            if bpy.app.timers.is_registered(fn):
                bpy.app.timers.unregister(fn)
        except Exception:                      # noqa: BLE001
            pass
    _timers.clear()
    _GEN[0] = gen                              # (kept: the workers' own checks compare against it)
    left = _stop_all(10.0)
    if left:
        print("[AFoPMT] still stopping in the background: " + ", ".join(left) + " (nothing of theirs is kept)")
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
