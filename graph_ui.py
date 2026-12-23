"""Graph Objects - the AFoP Mesh Tool's .mgraphobject support (panel, operators, export hook).

A model is drawn in the game by the mesh nodes of one or more graph objects (.mgraphobject): each
node names the model (ModelFile), one mesh inside it (MeshName), its bounds, shaders and the
constants (textures, switches) wired into it. This keeps those graphs in step with the model and
lets the rest of them be edited:

  * Linked graphs: picked by the user (Select .mgraphobject; remembered per model). Each linked
    graph is updated on export: renamed meshes, a renamed model file, new bounds, nodes removed for
    removed meshes and put back for reverted ones. Nothing is searched for: the tool works on the
    files it is given.
  * Textures: pick a mesh's .dds files and each goes in the right slot of its nodes (by the file
    name's ending against the slot's texture, or the slot's name in the shader). Slots driven by
    the character's customisation are left alone.
  * Shaders (optional): point the tool at the .mshader files (or a folder of them) and shader pins
    show their names, and textures can also fill slots that have none yet.
  * Advanced editing: the graph's settings, every node's fields, the constants wired into its pins,
    wiring a new constant into a pin, duplicating and removing nodes, and the whole file as text in
    Blender's text editor.

Edited graphs are written as .mgraphobject files holding SJSON text (told apart from binary ones by
their contents): a text graph is overwritten in place (a .bak kept once); a binary one gets a
'<name>_MOD.mgraphobject' text copy next to it, as the tool does for .mmb files (from then on that
copy is what is opened and updated), or is replaced with 'Overwrite existing file' (its .bak kept).
The file work is mgraph.py (and ffbv2.py under it); this file is only Blender.
"""

import contextlib
import io
import collections
import os
import re
import sys

import bpy

from . import mgraph as MG

_cache = {}           # graph path (normalised) -> MG.GraphFile, with any unsaved edits
_originals = {}       # graph path -> MG.GraphFile of the file before this tool changed it
_mesh_counts = {}     # mesh name (lower) -> nodes in the active graph showing it
_last_log = []        # what the last update / edit did, for the panel
_filling = False      # (the panel's lists are being refilled: their update callbacks do nothing)
_FIELD_KINDS_EDITABLE = ("str", "file", "bool", "num", "vec", "word")


def _pkg():
    return sys.modules[__package__]


def _asset():
    return getattr(_pkg(), "asset", None)


def _key(path):
    return os.path.normcase(os.path.abspath(path or ""))


def _gs(context):
    return context.scene.amt_graph


_full_log = []      # (every line of the last update, per file - the panel shows the last few)

# Undo for the graph objects held in memory. Blender's undo restores the scene (the lists the panel
# shows), not the GraphFile objects behind them, so each edit is numbered in the scene (amt_graph.rev,
# which undo does restore) and the graphs' text at that number is kept here; after an undo or redo
# the graphs are put back to the text of the number the scene now holds.
_hist = {}          # rev -> {graph path: text}
_HIST_MAX = 48


def _snapshot():
    out = {}
    for path, gf in list(_cache.items()):
        try:
            out[path] = gf.text()
        except Exception:                      # noqa: BLE001
            pass
    return out


def _hist_base(context):
    """The graphs as they are, kept for the scene's current edit number if it has none yet."""
    try:
        rev = _gs(context).rev
    except Exception:                          # noqa: BLE001
        return
    have = _hist.setdefault(rev, {})
    for path, gf in list(_cache.items()):      # (a graph loaded since joins the number as it is now)
        if path not in have:
            try:
                have[path] = gf.text()
            except Exception:                  # noqa: BLE001
                pass


def note_edit(context):
    """After something changed a graph in memory: a new edit number, with the graphs' text kept."""
    try:
        gs = _gs(context)
        now = _snapshot()
        was = _hist.get(gs.rev) or {}
        if all(was.get(k) == v for k, v in now.items()):   # (nothing changed)
            return
        gs.rev += 1
        _hist[gs.rev] = now
        for k in sorted(_hist)[:-_HIST_MAX]:
            del _hist[k]
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] graph undo: {e}")


def after_undo(context):
    """After Ctrl+Z / redo: the graphs in memory follow the scene, and the panel's lists are refilled."""
    try:
        snap = _hist.get(_gs(context).rev)
        for path, text in (snap or {}).items():
            gf = _cache.get(path)
            if gf is not None and gf.text() != text:
                gf.set_text(text)
        refresh(context)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] graph undo: {e}")


def _edits(fn):
    """A property callback or an operator's execute that changes a graph in memory: numbered for undo."""
    import functools

    @functools.wraps(fn)
    def run(self, context):
        _hist_base(context)
        r = fn(self, context)
        if not _filling and (r is None or 'FINISHED' in r):
            note_edit(context)
        return r
    return run


capture = None      # (a list while the export check runs: every line said is kept in it too)


def _say(lines):
    global _last_log
    lines = list(lines)
    if capture is not None:
        capture.extend(lines)
    _full_log[:] = lines
    # the panel's few lines: failures and gaps first, so they're never pushed out by routine lines
    first = [l for l in lines if "not updated" in l or "INCOMPLETE" in l or "NOT TICKED" in l]
    _last_log = (first + [l for l in lines if l not in first])[:12]
    for l in lines:                            # (and all of it in the console)
        print("[AFoPMT] graph objects: " + l)


@contextlib.contextmanager
def _quiet():
    """The .mmb parser prints a lot; keep it out of the console while bounds are read."""
    with contextlib.redirect_stdout(io.StringIO()):
        yield


# ---- graph files ------------------------------------------------------------------------------------
def graph_file(path, reload=False):
    """The cached GraphFile for a path (opened on first use; a binary graph with a text
    '<name>_MOD.mgraphobject' next to it opens that copy)."""
    k = _key(MG.working_path(path))
    gf = _cache.get(k)
    if gf is not None and not reload and not gf.dirty and _stat_of(gf.path) != getattr(gf, "stat", None):
        reload = True                          # (changed on disk and nothing unsaved here: read it again)
    if gf is None or reload:
        gf = MG.GraphFile(path)
        _cache[k] = gf
    return gf


def _stat_of(p):
    try:
        st = os.stat(p)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def forget_graph(path):
    """Drop a graph's cached copy (its file was changed or put back behind the tool's back): the
    next use reads it from disk again."""
    for k in {_key(path), _key(MG.working_path(path))}:
        _cache.pop(k, None)


def original_of(path):
    """The graph as the game has it, to put back nodes from: the binary .mgraphobject an SJSON
    variant was made from (its authored copy), else the first version of the file opened this
    session. None if there is none."""
    base = MG.binary_of(path) or path
    k = _key(base)
    if k not in _originals and os.path.isfile(base):
        try:
            _originals[k] = MG.GraphFile(base, variant=False)
        except Exception:                      # noqa: BLE001
            return None
    return _originals.get(k)


def _status(gf):
    if gf.baked:
        return "baked in the game: its authored copy is edited, written as SJSON"
    return ""


def _saved(link, gf, out):
    """Points a link (and the cache) at the file a graph was written to."""
    if _key(out) != _key(link.path):
        _cache.pop(_key(link.path), None)
        link.path = out
    _cache[_key(out)] = gf


def active_link(context):
    gs = _gs(context)
    if 0 <= gs.link_index < len(gs.links):
        return gs.links[gs.link_index]
    return None


def active_graph(context):
    link = active_link(context)
    if link is None or not link.path or not os.path.isfile(link.path):
        return None
    try:
        return graph_file(link.path)
    except Exception as e:                     # noqa: BLE001
        link.status = f"can't open: {e}"
        return None


def unload_all(context, keep=()):
    """Loading a graph replaces what was loaded: everything not in `keep` is taken off the list
    (nothing on disk changes)."""
    gs = _gs(context)
    kept = {_key(p) for p in keep}
    for i in reversed(range(len(gs.links))):
        if _key(gs.links[i].path) not in kept:
            gs.links.remove(i)
    gs.link_index = min(gs.link_index, len(gs.links) - 1)


def link_graph(context, path):
    """Adds a graph to the linked list (once). -> the link."""
    gs = _gs(context)
    for i, l in enumerate(gs.links):
        if _key(l.path) == _key(path):
            gs.link_index = i
            return l
    path = MG.working_path(path)
    for i, l in enumerate(gs.links):
        if _key(l.path) == _key(path):
            gs.link_index = i
            return l
    was, _restoring[0] = _restoring[0], True
    gs.look_open = False                       # (a newly loaded graph object starts with its Look box folded)
    _here.add(_key(path))                      # (linked on this computer: see may_write)
    try:
        link = gs.links.add()
        link.path = path
        link.enabled = True
        try:
            gf = graph_file(path)
            link.status = _status(gf)
        except Exception as e:                 # noqa: BLE001
            link.status = f"can't open: {e}"
            link.enabled = False
    finally:
        _restoring[0] = was
    gs.link_index = len(gs.links) - 1
    return link


# ---- the graphs chosen for each model, remembered between sessions -------------------------------------------
_memory_path = [None]       # (resolved on the main thread: background threads never call into bpy)


def _memory_file():
    """The tool's settings file, in Blender's user config folder (never the add-on's own folder)."""
    import threading
    if _memory_path[0] is not None:
        return _memory_path[0]
    if threading.current_thread() is not threading.main_thread():
        d = os.path.join(os.path.expanduser("~"), ".afop_mesh_tool")      # (not resolved yet: no bpy here)
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, "afop_mesh_tool_graphs.json")
    try:
        d = bpy.utils.user_resource('CONFIG', create=True)
    except Exception:                          # noqa: BLE001
        d = os.path.join(os.path.expanduser("~"), ".afop_mesh_tool")
        os.makedirs(d, exist_ok=True)
    _memory_path[0] = os.path.join(d, "afop_mesh_tool_graphs.json")
    return _memory_path[0]


_memory_lock = None


def write_memory(mem):
    """Write the settings file in one step (temporary file, then moved over it), one writer at a time."""
    import json, tempfile, threading
    global _memory_lock
    if _memory_lock is None:
        _memory_lock = threading.Lock()
    path = _memory_file()
    with _memory_lock:
        d = os.path.dirname(path)
        fd, tmp = tempfile.mkstemp(prefix=".afop_settings.", suffix=".tmp", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(mem, fh, indent=1)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise


def _memory():
    import json
    try:
        with open(_memory_file(), encoding="utf-8") as fh:
            d = json.load(fh)
        return _sound(d) if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _sound(d):
    """The settings file as read, with anything of the wrong shape dropped (a file edited by hand,
    or cut short): every key is then what the rest of the tool takes it to be."""
    def strs(v):
        return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []
    for k in ("models", "off", "picked"):      # {model: [paths]}
        v = d.get(k)
        d[k] = {m: strs(p) for m, p in v.items() if isinstance(m, str)} if isinstance(v, dict) else {}
        if not d[k]:
            d.pop(k)
    if "shaders" in d:
        d["shaders"] = strs(d["shaders"])
    for k in ("shader_look", "game_pull"):     # {name: ...}
        if k in d and not isinstance(d[k], dict):
            d.pop(k)
    if isinstance(d.get("shader_look"), dict):
        d["shader_look"] = {sh: v for sh, v in d["shader_look"].items() if isinstance(sh, str) and isinstance(v, dict)}
    for k in ("last_dir", "last_texture_dir"):
        if k in d and not isinstance(d[k], str):
            d.pop(k)
    return d


def remember(model, paths, last_dir=None, off=None, **other):
    """Keeps which graph objects were chosen for a model (by its file name), and the folder last
    picked from, so the next time that model is loaded they are linked again. Other keys (the
    shaders, the last texture folder) are kept the same way."""
    d = _memory()
    models = d.setdefault("models", {})
    if model:
        models[model] = [p for p in dict.fromkeys(paths) if p]
        # (the graphs of the list that are switched off: they come back switched off)
        offs = d.setdefault("off", {})
        offs[model] = [p for p in dict.fromkeys(off or ()) if p in models[model]]
        if not offs[model]:
            offs.pop(model)
        # (which of them the user chose by hand - linked or ticked - rather than the tool on import:
        # only those are put back and ranked first next time; see _picked)
        was = {_key(p) for p in d.get("picked", {}).get(model, [])}
        pk = d.setdefault("picked", {})
        pk[model] = [p for p in models[model] if _key(p) in _picked or _key(p) in was]
        if not pk[model]:
            pk.pop(model)
    if last_dir:
        d["last_dir"] = last_dir
    d.update(other)
    try:
        write_memory(d)
    except OSError as e:
        print(f"[AFoPMT] graph objects: couldn't keep the choice ({e})")


def remembered(model, picked_only=False):
    """The graphs kept for a model; picked_only: just those the user chose by hand (a graph the
    tool linked on import is kept too, but isn't a choice: it doesn't outrank a better one later)."""
    mem = _memory()
    out = [p for p in mem.get("models", {}).get(model, []) if os.path.isfile(p)]
    if picked_only:
        pk = {_key(p) for p in mem.get("picked", {}).get(model, [])}
        out = [p for p in out if _key(p) in pk]
    return out


def remembered_off(model):
    return {_key(p) for p in _memory().get("off", {}).get(model, [])}


def _off(gs):
    return [l.path for l in gs.links if not l.enabled]


_restoring = [False]                           # (links being put back / made: not a choice to keep)
_here = set()                                  # (graphs linked or ticked on this computer this session)
_picked = set()                                # (of those, ones the user linked or ticked by hand)


def _remember_links(context):
    """Keeps the model's graph list in this computer's settings - only graphs chosen here (or
    already kept, or in the model's game folder): one that came in a shared .blend isn't made
    trusted by being kept."""
    gs = _gs(context)
    if gs.model and not _restoring[0]:
        keep, off = _kept(context, gs.model)
        remember(gs.model, keep, off=off)


def _kept(context, model):
    """(paths, off) of the links to keep for `model`: as _remember_links chooses them."""
    gs = _gs(context)
    roots = model_game_roots(context)
    mine = {_key(p) for p in _memory().get("models", {}).get(model, [])}
    keep = [l.path for l in gs.links
            if _key(l.path) in _here or _key(l.path) in mine or (roots and _in_roots(l.path, roots))]
    return keep, [p for p in _off(gs) if p in keep]


def may_write(context, link, roots=None):
    """Whether an export may change this linked graph: it is in the model's game folder (where the
    export writes anyway), or it was linked or ticked on this computer (kept in this computer's
    settings, not in the .blend). A graph outside the game folder that only came with a project
    someone shared isn't written until it is ticked here."""
    roots = model_game_roots(context) if roots is None else roots
    if roots and _in_roots(link.path, roots):
        return True
    k = _key(link.path)
    if k in _here:
        return True
    gs = _gs(context)
    mine = {_key(p) for p in _memory().get("models", {}).get(gs.model, [])}
    return k in mine and k not in remembered_off(gs.model)


def _on_enabled(self, context):
    """A graph ticked or unticked in the panel: kept for the next time this model is loaded."""
    if getattr(self, "enabled", False) and getattr(self, "path", "") and not _restoring[0]:
        _here.add(_key(self.path))             # (ticked here: exports may change it)
        _picked.add(_key(self.path))
        try:                                   # (a graph the import moved the link off, ticked again: kept so)
            mem = _memory()
            model = _gs(context).model or ""
            if _key(self.path) in set((mem.get("relinked") or {}).get(model, [])):
                kept = dict(mem.get("kept_stand_in") or {})
                kept[model] = sorted(set(kept.get(model, [])) | {_key(self.path)})
                remember(None, [], kept_stand_in=kept)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] graph objects: {e}")
    try:
        _remember_links(context)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] graph objects: {e}")


def load_shaders():
    """Points mgraph at the .mshader files / folders the user picked (remembered)."""
    mem = _memory()
    src = mem.get("shaders") or []
    if [s for s in src] != MG.SHADERS.sources:
        MG.SHADERS.set(src)
    look = mem.get("shader_look")
    MG.SHADER_LOOK.clear()
    if isinstance(look, dict):
        MG.SHADER_LOOK.update({str(k).lower(): {str(a).lower(): str(b) for a, b in v.items()} for k, v in look.items() if isinstance(v, dict)})
    return len(MG.SHADERS)


def save_shader_look(shader, values):
    """Keeps (values: {label: text}) or forgets (values None) the look saved for a shader, in the
    tool's settings file."""
    mem = _memory()
    look = mem.get("shader_look") if isinstance(mem.get("shader_look"), dict) else {}
    if values is None:
        look.pop(shader.lower(), None)
    else:
        look[shader.lower()] = {k.lower(): v for k, v in values.items()}
    mem["shader_look"] = look
    try:
        write_memory(mem)
    except OSError as e:
        print(f"[AFoPMT] {e}")
    load_shaders()


def mesh_nodes_of(gf, mesh_name, stems):
    return gf.mesh_nodes_named(stems, mesh_name)


def graph_models(gf):
    """The models a graph draws: [(stem, number of mesh nodes)], most nodes first."""
    c = collections.Counter(MG.model_stem(MG._sval(gf.node(i).get("ModelFile"))) for i in gf.mesh_nodes())
    c.pop("", None)
    return sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))


def stand_in_for(link, gf):
    """The model of this graph the loaded model was chosen to take the place of (still drawn by
    it), or None."""
    want = (link.stands_for or "").lower()
    return want if want and gf.nodes_for_model({want}) else None


def loaded_stems(context):
    """The names the loaded model goes by: its file's, and the game model it was made from."""
    gs = _gs(context)
    path = context.scene.SWOMT.AssetPath
    stem = MG.model_stem(path) if path else ""
    return {s for s in (stem, MG.strip_mod(stem), gs.model) if s}


def other_models(context, link):
    """For a linked graph that draws nothing of the loaded model: the models it does draw
    ([(stem, mesh nodes)]). [] when it draws this model, or can't be read."""
    try:
        gf = graph_file(link.path)
        stems = loaded_stems(context)
        if not stems or gf.nodes_for_model(stems):
            return []
        return graph_models(gf)
    except Exception:                          # noqa: BLE001
        return []


def auto_link(context, model_path):
    """A model was imported: its graph object is linked (see link_for_model). -> [lines]."""
    from . import features
    if not features.on("graph"):
        return []
    return link_for_model(context, model_path, at="import")


# ---- linking the graph the game reads ------------------------------------------------------------
def _in_roots(path, roots):
    """Inside one of the game folders - by the real location (links followed) and the platform's
    own letter-case rule, not by comparing lower-cased text."""
    from . import dest as DEST
    return DEST.inside_any(path, roots)


def model_game_roots(context, model_path=None):
    """The game folders (holding blue/, dlc1/...) the model sits in: where the game reads files."""
    try:
        from . import extras_ui
        return extras_ui.game_roots(model_path or context.scene.SWOMT.AssetPath)
    except Exception:                          # noqa: BLE001
        return []


def outside_game(context, link, roots=None):
    """Whether a linked graph is outside the game folder the model is in: the game never reads it
    (an extractor's output folder, Downloads...), so updating it changes nothing in game."""
    roots = model_game_roots(context) if roots is None else roots
    return bool(roots and link.path and not _in_roots(link.path, roots))


def _is_text_graph(path):
    try:
        with open(path, "rb") as fh:
            return fh.read(4)[1:4] != b"BV2"
    except OSError:
        return False


def graphs_drawing_model(context, model_path):
    """Every graph object that draws this model (names its .mmb), wherever it is: loose files in
    the game folder the model sits in and beside the model, the graphs chosen for it before, and -
    when "From the game" is set up - the game's own (from its index of which graphs draw which
    model). Best first: on disk in the game folder before elsewhere before still in the game;
    edited (text) graphs - someone's mod for this model - before the game's binary ones; ones chosen
    before; then by name. -> [(path or None, game name or None)]"""
    from . import extras_ui
    stem = MG.model_stem(model_path)
    roots = model_game_roots(context, model_path)
    mem = {_key(p) for p in remembered(stem, picked_only=True)}
    try:
        GP, _gui = extras_ui._game()
    except Exception:                          # noqa: BLE001
        GP = None
    drawing = set()
    if GP is not None:
        try:
            drawing = {n.replace("\\", "/").casefold() for n in GP.graphs_drawing(stem)}
        except Exception:                      # noqa: BLE001
            drawing = set()
    try:
        cands = extras_ui.graph_candidates(context, model_path)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] graph objects: not looked for: {e}")
        cands = []
    paths = {_key(c[2]) for c in cands if c[2]}
    try:                                       # (beside the model, whatever their names: searched inside)
        for e in os.scandir(os.path.dirname(os.path.abspath(model_path))):
            if e.is_file() and e.name.casefold().endswith(".mgraphobject") and _key(e.path) not in paths:
                cands.append((0, 0, e.path, None))
                paths.add(_key(e.path))
    except OSError:
        pass
    # (the graphs that draw it in the game's index, even when their names look nothing like it)
    for n in sorted(drawing):
        p = extras_ui.disk_path(n, roots, pull=False) if roots else None
        if (p and _key(p) in paths) or any((c[3] or "").replace("\\", "/").casefold() == n for c in cands):
            continue
        cands.append((0, 0, p, n))
    out, seen = [], set()
    for sc, aff, path, gname in cands:
        if path and path.lower().endswith(".bak"):
            continue
        key = ((MG.game_path(path) if path else gname) or "").replace("\\", "/").casefold() or _key(path)
        if key in seen:
            continue
        if path and os.path.isfile(path):
            draws = graph_names_model_fast(path, stem)
            where = 2 if (roots and _in_roots(path, roots)) else 1
        elif gname:
            draws = gname.replace("\\", "/").casefold() in drawing
            if not draws and GP is not None:
                try:
                    data = GP.read(gname)
                    draws = bool(data) and mentions_model(data.lower(), stem)
                except Exception:              # noqa: BLE001
                    draws = False
            where, path = 0, None
        else:
            continue
        if not draws:
            continue
        seen.add(key)
        # (an edited graph - someone's mod - first, then one the user chose by hand, then the best
        # named - in the game folder or still in the game alike, before copies elsewhere; being on
        # disk already only settles ties: a graph pulled earlier, or linked by the tool before,
        # isn't the better for it)
        rank = (int(bool(path) and _is_text_graph(path)), int(bool(path) and _key(path) in mem), int(where != 1), sc, aff, where)
        out.append((rank, path, gname))
    out.sort(key=lambda t: t[0], reverse=True)
    return [(p, g) for _r, p, g in out]


def _pull_graph(context, model_path, gname):
    """A game graph that isn't on disk yet: pulled into the game folder the model sits in."""
    try:
        from . import extras_ui
        _GP, gui = extras_ui._game()
        if gui is None:
            return None
        roots = model_game_roots(context, model_path)
        near = os.path.join(roots[0], "blue", "x") if roots else model_path
        p = gui.pull_hook(near, gname)
        return p if p and os.path.isfile(p) else None
    except Exception:                          # noqa: BLE001
        return None



def link_for_model(context, model_path=None, at="export"):
    """Links this model's graph object, without being asked - on import and before every export:
      1. links left from another model are put away (they stay remembered for it);
      2. a linked graph whose file is gone (the .blend came from another PC) is linked again from
         the same game path in this game folder, when it is there;
      3. when no graph the game reads is linked and switched on - none at all, or only ones outside
         the game folder (an extractor's output, a download) - the best graph that draws this model
         is linked and switched on (see graphs_drawing_model; one still in the game is pulled into
         the game folder), others that draw it listed switched off; outside ones switched off.
    A graph the user switched off stays off; one linked on purpose for another model (a stand-in)
    inside the game folder is kept. -> [lines]"""
    gs = _gs(context)
    model_path = model_path or context.scene.SWOMT.AssetPath
    if not model_path:
        return []
    stem = MG.model_stem(model_path)
    roots = model_game_roots(context, model_path)
    lines = []
    # 1. another model's links
    if len(gs.links) and gs.model and gs.model.casefold() != stem.casefold():
        mine = [l for l in gs.links if (l.stands_for or "").casefold() == stem.casefold()
                or (os.path.isfile(l.path) and graph_names_model_fast(l.path, stem))]
        if not mine:
            try:
                _remember_links(context)
            except Exception:                  # noqa: BLE001
                pass
            _restoring[0] = True
            try:
                old = gs.model
                gs.links.clear()
                gs.link_index = 0
            finally:
                _restoring[0] = False
            lines.append(f"graph objects of {old} put away")
    gs.model = stem
    # 2. files that are gone
    for l in list(gs.links):
        if l.path and not os.path.isfile(l.path) and roots:
            rel = MG.game_path(l.path)
            try:
                from . import extras_ui
                there = extras_ui.disk_path(rel, roots, pull=False) if rel else None
            except Exception:                  # noqa: BLE001
                there = None
            if there and os.path.isfile(there):
                _cache.pop(_key(l.path), None)
                lines.append(f"{os.path.basename(l.path)}: its file is gone, linked from the game folder instead")
                l.path = there
    # 3. the graph the game reads
    on = [l for l in gs.links if l.enabled and os.path.isfile(l.path)]
    if roots and any(not outside_game(context, l, roots) for l in on):
        return lines
    if not roots and on:
        return lines                           # (a model outside any game folder: its links as they are)
    if len(gs.links) and not any(l.enabled for l in gs.links):
        return lines                           # (all switched off by the user: their choice)
    # (paths, not the link items: adding a link moves the list, and old items would point at freed memory)
    outside = [l.path for l in gs.links if l.enabled and (not os.path.isfile(l.path) or outside_game(context, l, roots))]
    stands = next((l.stands_for for l in gs.links if l.enabled and l.stands_for and l.path in outside), "")
    off = remembered_off(stem)
    found = [(p, g) for p, g in graphs_drawing_model(context, model_path)
             if not (p and (_key(p) in off or _key(MG.working_path(p)) in off))]
    best, mention = None, None
    for p, g in found:
        if not p:
            p = _pull_graph(context, model_path, g)
            if not p:
                continue
        if roots and not _in_roots(p, roots) and outside:
            continue                           # (another copy the game won't read: no better)
        # (a graph whose mesh nodes draw this model is chosen over one that only mentions it -
        # in a compound, a note, a longer name; the latter only when there's nothing better)
        if names_model(p, stem):
            best = p
            break
        mention = mention or p
    best = best or mention
    if not best:
        for op in outside:
            where = f" (in {roots[0]})" if roots else ""
            lines.append(f"{_base(op)} is outside the game folder, so the game won't read it. "
                         f"Load the graph the game uses for this item{where}, or use Copy into Game Folder")
        return lines
    me = _key(link_graph(context, best).path)
    extra = 0
    for p, _g in found:
        if p and _key(p) != me and extra < 3 and (not roots or _in_roots(p, roots)):
            link_graph(context, p)
            extra += 1
    out_keys = {_key(op) for op in outside}
    others = {_key(p) for p, _g in found if p} - {me}
    _restoring[0] = True                       # (set below in one go, then remembered)
    try:
        for l in gs.links:                     # (fetched afresh)
            k = _key(l.path)
            if k == me:
                if not l.enabled and not l.status.startswith("can't open"):
                    l.enabled = True
                if stands and not l.stands_for:
                    try:
                        if graph_file(l.path).nodes_for_model({stands}):
                            l.stands_for = stands
                    except Exception:          # noqa: BLE001
                        pass
            elif k in out_keys or k in others:
                l.enabled = False
    finally:
        _restoring[0] = False
    idx = next((i for i, l in enumerate(gs.links) if _key(l.path) == me), 0)
    _remember_links(context)
    for op in outside:
        if _key(op) != me:
            lines.append(f"{_base(op)} is outside the game folder (the game won't read it): switched off")
    verb = "loaded" if at == "import" else "linked and updated"
    lines.append(f"graph object {verb}: {_base(best)}"
                 + (f" (+{extra} more that draw this model, switched off)" if extra else ""))
    gs.link_index = idx                        # (refreshes the panel)
    return lines


def _base(p):
    return os.path.basename(str(p).replace("\\", "/"))


def game_links(context, model_path=None):
    """(Before an export: link_for_model - not when graph objects are switched off.)"""
    from . import features
    if not features.on("graph"):
        return []
    return link_for_model(context, model_path, at="export")


# ---- the graph's .juice ------------------------------------------------------------------------------
def juice_game_path(gf):
    """The game path of the .juice a graph names (graphTypeSpecific's ExtraDataFile), or ""."""
    try:
        for name, text, _kind in gf.settings():
            if name == "ExtraDataFile":
                return str(text).strip().strip('"').lstrip("F").strip('"').replace("\\", "/")
    except Exception:                          # noqa: BLE001
        pass
    return ""


def find_juice(context, gf, pull=True):
    """The juice file on disk: loose in the game folder the model is in (or beside the graph), else
    pulled from the game into it when "From the game" is set up. -> path or None."""
    rel = juice_game_path(gf)
    if not rel:
        return None
    from . import extras_ui
    roots = model_game_roots(context) or (extras_ui.game_roots(gf.path) if getattr(gf, "path", "") else [])
    p = extras_ui.disk_path(rel, roots, pull=False) if roots else None
    if p and os.path.isfile(p):
        return p
    near = os.path.join(os.path.dirname(getattr(gf, "path", "") or ""), os.path.basename(rel))
    if os.path.isfile(near):
        return near
    if pull:
        try:
            _GP, gui = extras_ui._game()
            if gui is not None:
                base = os.path.join(roots[0], "blue", "x") if roots else (getattr(gf, "path", "") or "")
                got = gui.pull_hook(base, rel)
                if got and os.path.isfile(got):
                    return got
        except Exception:                      # noqa: BLE001
            pass
    return None


def _refill_juice(context):
    global _filling
    gs = _gs(context)
    j = _juice["doc"]
    _filling = True
    try:
        gs.juice_fields.clear()
        if j is None:
            return
        for idx, path, key, val, kind in j.items():
            it = gs.juice_fields.add()
            it.idx, it.path, it.key, it.kind = idx, path, key, kind
            it.value = val
            it.flag = val == "TRUE"
    finally:
        _filling = False


def load_juice(context, gf):
    from . import juice_io
    gs = _gs(context)
    p = find_juice(context, gf)
    if not p:
        rel = juice_game_path(gf)
        raise ValueError(f"{os.path.basename(rel) or 'The graph names no juice'}"
                         + (" isn't in the game folder (and 'From the game' can't pull it)" if rel else ""))
    _juice["path"], _juice["doc"] = p, juice_io.read(p)
    _juice["graph"], _juice["rel"], _juice["stamp"] = _graph_key(gf), juice_game_path(gf).casefold(), _file_stamp(p)
    gs.juice_file, gs.juice_dirty, gs.juice_note = p, False, ""
    _refill_juice(context)
    return p


def _graph_key(gf):
    p = getattr(gf, "path", "") or ""
    return os.path.normcase(os.path.realpath(p)) if p else ""


def _file_stamp(p):
    """What a file was when read: its size and SHA-256 (a same-size edit is still seen)."""
    import hashlib
    try:
        with open(p, "rb") as fh:
            b = fh.read()
        return (len(b), hashlib.sha256(b).hexdigest())
    except OSError:
        return None


def juice_belongs(gf):
    """Whether the juice in the editor is the one this graph names (same graph file, same game path)."""
    return (_juice.get("doc") is not None and gf is not None and _juice.get("graph") == _graph_key(gf)
            and _juice.get("rel") == juice_game_path(gf).casefold())


def save_juice(context):
    """Writes the edited juice where it was read from (the game folder; the old file kept as .bak).
    A juice read from outside the game folder is written to its game path in the game folder."""
    from . import juice_io
    gs = _gs(context)
    j, p = _juice["doc"], _juice["path"]
    if j is None or not p:
        raise ValueError("No juice loaded")
    gf = active_graph(context)
    if not juice_belongs(gf):
        raise ValueError("The juice in the editor was loaded for another graph object: load this graph's juice "
                         "first (nothing was written)")
    if os.path.isfile(p) and _juice.get("stamp") and _file_stamp(p) != _juice["stamp"]:
        raise ValueError("%s changed on disk since it was loaded: reload it (nothing was written)" % os.path.basename(p))
    p = MG.real_of_bak(p)                      # (a .bak is never written: the file it backs up is)
    roots = model_game_roots(context)
    rel = MG.game_path(p)
    if roots and rel and not _in_roots(p, roots):
        from . import dest as DEST
        p = DEST.resolve(roots[0], rel)            # (BadPath: said, nothing written)
    juice_io.save(j, p)
    _juice["path"], _juice["stamp"] = p, _file_stamp(p)
    gs.juice_file, gs.juice_dirty = p, False
    return p


class AMTJuiceLoad(bpy.types.Operator):
    """Read the graph object's .juice (its extra data: the physics files its collisions use, and its flags) so its values can be changed"""
    bl_idname = "amt.juice_load"
    bl_label = "Load Juice"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        gf = active_graph(context)
        if gf is None:
            self.report({'ERROR'}, "Load a graph object first.")
            return {'CANCELLED'}
        try:
            p = load_juice(context, gf)
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        self.report({'INFO'}, f"Juice loaded: {os.path.basename(p)}")
        return {'FINISHED'}


class AMTJuiceSave(bpy.types.Operator):
    """Write the changed juice into the game folder (the old file is kept as .bak)"""
    bl_idname = "amt.juice_save"
    bl_label = "Save Juice"

    def execute(self, context):
        try:
            p = save_juice(context)
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        self.report({'INFO'}, f"Juice saved: {p}")
        return {'FINISHED'}


def draw_juice(lay, context, gf):
    gs = _gs(context)
    rel = juice_game_path(gf)
    jb = lay.box()
    r = jb.row()
    r.prop(gs, "juice_open", text="", icon='TRIA_DOWN' if gs.juice_open else 'TRIA_RIGHT', emboss=False)
    r.label(text="Juice: " + (os.path.basename(rel) if rel else "(none named)"), icon="FILE_CACHE")
    if not gs.juice_open:
        return
    if not rel:
        jb.label(text="This graph object names no .juice (ExtraDataFile).")
        return
    loaded = juice_belongs(gf)
    if not loaded and _juice.get("doc") is not None and gs.juice_dirty:
        jb.label(text="Unsaved changes to another graph's juice (%s) are kept, not written here"
                 % os.path.basename(_juice.get("path") or ""), icon="INFO")
    r = jb.row(align=True)
    r.operator("amt.juice_load", text="Reload" if loaded else "Load", icon="FILE_REFRESH" if loaded else "IMPORT")
    if loaded:
        r.operator("amt.juice_save", text="Save" + (" *" if gs.juice_dirty else ""), icon="FILE_TICK")
    if gs.juice_note:
        jb.label(text=gs.juice_note[:120], icon="ERROR")
    if not loaded:
        jb.label(text="Reads it from the game folder (or the game) to change its values.")
        return
    j = _juice["doc"]
    jb.label(text=("Loaded from: " + gs.juice_file)[-70:])
    jb.label(text=f"{j.root}  (size {j.number})")
    col = jb.column(align=True)
    last = None
    for it in gs.juice_fields:
        if it.path != last:
            last = it.path
            if it.path:
                col.label(text=it.path, icon="DOT")
        rr = col.row(align=True)
        if it.kind == "bool":
            rr.prop(it, "flag", text=it.key)
        else:
            rr.prop(it, "value", text=it.key)


def copy_into_game(context, link):
    """Puts an outside graph into the game folder at its game path (blue/graph objects/...) and
    links that copy instead. A file already there is kept as .bak. -> the new path."""
    import shutil
    roots = model_game_roots(context)
    rel = MG.game_path(link.path)
    if not roots or not rel:
        raise ValueError("the graph's game path or the model's game folder isn't known")
    from . import dest as DEST
    dest = DEST.resolve(roots[0], rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.isfile(dest):
        shutil.copy2(dest, dest + ".bak")
    shutil.copy2(link.path, dest)
    _cache.pop(_key(link.path), None)
    link.path = dest
    link.enabled = True
    _remember_links(context)
    refresh(context)
    return dest


def models_named(gf):
    """The model files a graph's mesh nodes name (file names, sorted)."""
    out = set()
    for nid in gf.mesh_nodes():
        mf = MG._sval(gf.node(nid).get("ModelFile"))
        if mf:
            out.add(os.path.basename(mf.replace("\\", "/")))
    return sorted(out)


def names_model(path, stem):
    try:
        return bool(graph_file(path).nodes_for_model({stem}))
    except Exception:                          # noqa: BLE001
        return False


# ---- the model's meshes, read from its file -----------------------------------------------------------
class UnreadableGeometry(ValueError):
    """A mesh says it has vertices but they can't be read. Never the same as an empty mesh: a graph
    must not lose a mesh's nodes because its file couldn't be read."""
    def __init__(self, path, mesh, lod, count, err):
        self.path, self.mesh, self.lod, self.count, self.err = path, mesh, lod, count, err
        super().__init__("%s: mesh %s LOD%d says it has %d vertices but they can't be read (%s); nothing was "
                         "changed in the graph objects" % (os.path.basename(path), mesh, lod, count, err))


_states = {}                # (path, content hash) -> model_state result; a few kept
_state_reads = [0]          # (how many times a model was actually decoded: tests count it)


def model_state(path):
    """[(name, plain bounds or None)] for each mesh of an .mmb file, LOD0 positions in game space.
    None means the mesh is empty or zeroed out on purpose; a mesh whose vertices can't be read raises
    UnreadableGeometry (with the mesh, the LOD and the reader's error) instead.
    Decoded once per content: an Update asks for it from several places (the changes, each graph's
    bounds, textures, the gap check). Keyed by the file's bytes, not its name or date, so a file
    rewritten in place is read afresh. Each caller gets its own copy."""
    import copy
    import hashlib
    with open(path, "rb") as fh:
        data = fh.read()
    key = (os.path.normcase(os.path.abspath(path)), hashlib.blake2b(data, digest_size=20).digest())
    hit = _states.get(key)
    if hit is None:
        hit = _model_state(path)
        if len(_states) >= 8:
            _states.pop(next(iter(_states)))
        _states[key] = hit
    return copy.deepcopy(hit)


def model_mesh_names(path):
    """The names of an .mmb's meshes, from its header alone (any file name: a .bak too)."""
    P = _pkg()
    with _quiet():
        with open(path, "rb") as fh:
            sk = P.SkeletalMeshAsset()
            sk.parse(fh)
    return [m.name for m in sk.meshes]


def _model_state(path):
    _state_reads[0] += 1
    P = _pkg()
    out = []
    with _quiet():
        with open(path, "rb") as fh:
            sk = P.SkeletalMeshAsset()
            sk.parse(fh)
        merged = P.get_merged_mmb(path)
        for m in sk.meshes:
            b = None
            if m.lods and m.lods[0].vertex_count:
                n = m.lods[0].vertex_count
                try:
                    raw = m.extract_mesh_file(merged)
                    pts = m.lods[0].get_vertex_positions(raw)
                except Exception as e:         # noqa: BLE001
                    raise UnreadableGeometry(path, m.name, 0, n, "%s: %s" % (type(e).__name__, e))
                if pts is None or len(pts) != n:
                    raise UnreadableGeometry(path, m.name, 0, n, "read %d" % (0 if pts is None else len(pts)))
                b = MG.plain_bounds(pts)
            out.append((m.name, b))
    return out


def before_export(context, src_path):
    """What the model was before an export (call before the .mmb is written: with 'Overwrite
    existing file' the file is gone after). -> a snapshot for after_export, or None."""
    gs = _gs(context)
    from . import features
    if not features.on("graph"):               # (graph objects switched off: nothing is updated, but
        try:                                   # the export says what the game then won't show)
            was = model_state(src_path) if src_path and os.path.isfile(src_path) else []
        except Exception:                      # noqa: BLE001
            was = []
        return {"path": src_path, "meshes": was, "off": True}
    if not src_path or not os.path.isfile(src_path):
        return None
    if not any(l.enabled for l in gs.links):   # (switched on, but no graph object is loaded - or every
        try:                                   # one is unticked: the same goes unsaid otherwise)
            was = model_state(src_path)
        except Exception:                      # noqa: BLE001
            was = []
        return {"path": src_path, "meshes": was, "off": True, "none": True}
    try:
        return {"path": src_path, "meshes": model_state(src_path)}
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] graph objects: couldn't read {src_path}: {e}")
        return None


def _changes(was, now_path, a):
    now = model_state(now_path)
    changes = []
    try:
        from . import scene_sync
        templates = scene_sync.added_templates
    except Exception:                          # noqa: BLE001
        templates = {}
    # meshes this export took out of the model (their objects are gone from the scene): their nodes
    # go, and the meshes after them are matched without them
    try:
        dropped = set(scene_sync.last_dropped)
    except Exception:                          # noqa: BLE001
        dropped = set()
    was_all = was
    was = [w for w in was_all if w[0] not in dropped]
    was_at = [k for k, w in enumerate(was_all) if w[0] not in dropped]
    for w in was_all:
        if w[0] in dropped:
            changes.append(MG.MeshChange(len(now), w[0], w[0], True, w[1], None))
    for i, (now_name, now_b) in enumerate(now):
        if i >= len(was):                      # a mesh added from the scene
            changes.append(MG.MeshChange(i, now_name, now_name, False, None, now_b, added=True,
                                         template=templates.get(now_name)))
            continue
        was_name, was_b = was[i]
        k = was_at[i]
        m = a.meshes[k] if a is not None and k < len(a.meshes) else None
        removed = bool(m and (m.zeroed_out_in_session or m.zeroed_out_in_mmb)) or (now_b is None and was_b is not None)
        changes.append(MG.MeshChange(i, was_name, now_name, removed, was_b, now_b, restored=not removed))
    return changes


def update_linked(context, was_path, was_meshes, now_path, report=None):
    """Brings every enabled linked graph in step with the model now at `now_path` (it was
    `was_path`, with `was_meshes`), saves the ones that changed, and points the links at what was
    written. -> [lines]."""
    gs = _gs(context)
    sw = context.scene.SWOMT
    a = _asset()
    _placed.clear()                            # (a new update: textures placed are counted afresh)
    old_stem = MG.model_stem(was_path)
    new_stem = MG.model_stem(now_path)
    base_stem = MG.strip_mod(old_stem)
    try:
        changes = _changes(was_meshes, now_path, a)
    except Exception as e:                     # noqa: BLE001
        lines = [f"Graph objects not updated: couldn't read {os.path.basename(now_path)} ({e})"]
        _say(lines)
        return lines
    lines = []
    roots_now = model_game_roots(context)
    skipped = set()
    for link in gs.links:
        if not link.enabled or not os.path.isfile(link.path):
            continue
        name = os.path.basename(link.path)
        if not may_write(context, link, roots_now):
            skipped.add(_key(link.path))
            link.status = "skipped: came with the project"
            lines.append(f"{name}: SKIPPED - it came with the project and is outside the model's game "
                         "folder. Untick and tick it in the graph list to let exports change it")
            continue
        try:
            gf = graph_file(link.path)
            load_shaders()
            for ch in changes:                 # a new mesh: which texture kinds its material has
                if ch.added:
                    o, sl = _mesh_material(ch.now_name)
                    files, _p = material_textures(o or bpy.data.objects.get(f"{ch.now_name}_LOD0"), sl)
                    ch.roles = tuple(r or MG._tsplit(f)[1] for f, r in files)
                    try:
                        from . import scene_sync
                        ch.template = scene_sync.split_parent.get(ch.now_name) or ch.template
                    except Exception:          # noqa: BLE001
                        pass
            # a graph that shows another model (picked to stand in for this one, e.g. for a model made
            # from scratch): the model it shows most is the one replaced
            # ...or, for any model, the one of the graph's models the user chose it to stand in for
            # (a graph can draw several models: only that one's nodes are pointed at this model)
            g_old, retarget = old_stem, False
            if not gf.nodes_for_model({old_stem, new_stem, base_stem}):
                other = stand_in_for(link, gf) or (MG.main_model(gf) if made_from_scratch(now_path)
                                                    and len(graph_models(gf)) == 1 else None)
                if other:
                    g_old, retarget = other, True
            rel = MG.game_path(now_path)
            rel = (rel.rsplit("/", 1)[0] + "/" + new_stem + ".mmb") if rel and "/" in rel else None
            log = MG.sync_model(gf, g_old, new_stem, changes, new_model_rel=rel, original=original_of(link.path),
                                original_stems=(base_stem,),
                                old_model_rel=None if retarget else MG.game_path(was_path))
            if retarget:
                log.insert(0, f"this graph showed '{g_old}': pointed at '{new_stem}'")
            failed = []                        # (a step that didn't finish: this graph isn't saved half-done)
            try:
                from . import scene_sync
                state = model_state(now_path)
                made = set(scene_sync.created_meshes(a)) | set(_parts())
                # ...and any mesh that is in the scene with a textured material and that no node of
                # the graph draws: the texture says it is meant to be seen. (A game mesh this graph
                # leaves to another graph comes in with no material, so it is left alone.)
                made |= _textured_unshown(gf, {g_old, old_stem, new_stem, base_stem}, state)
                log += MG.reconcile(gf, {g_old, new_stem, base_stem}, state,
                                    add=[n for n, b in state if (n in made or retarget) and b is not None],
                                    remove_unknown=retarget or made_from_scratch(now_path),
                                    bones=[b.name for b in a.bones] if a is not None else None,
                                    original=original_of(link.path), original_stems=(base_stem, old_stem, g_old),
                                    model_file=rel)
                if retarget:
                    for n, b in state:
                        if b is not None:
                            for nid in mesh_nodes_of(gf, n, {new_stem}):
                                MG.set_plain_bounds(gf, nid, b)
            except Exception as e:             # noqa: BLE001
                failed.append(f"not reconciled with the model ({e})")
            try:                               # replaced meshes: the new geometry's own box
                from . import scene_sync
                for ch in changes:
                    if ch.now_name in scene_sync.changed_bounds and ch.now_bounds and not ch.removed:
                        for nid in mesh_nodes_of(gf, ch.now_name, {g_old, old_stem, new_stem, base_stem}):
                            if MG.set_plain_bounds(gf, nid, ch.now_bounds):
                                log.append(f"node {nid} ({ch.now_name}): bounds set from its new geometry")
            except Exception as e:             # noqa: BLE001
                failed.append(f"bounds not set ({e})")
            # (sync_model can't put back a node for a mesh the game's graph never had: reconcile made it)
            # (the per-mesh "add one" hint named a button that is gone; what is really missing is listed
            # as INCOMPLETE below)
            log = [l for l in log if "no node for it was found to put back" not in l]
            try:                               # by what the files hold, whatever this export did or
                _reshaped.clear()              # didn't do: a node whose box is another shape's
                # (the game's own graph, never edited, with a mesh this export left as it was: its boxes
                # are the game's - some are larger than the mesh on purpose, hair say - and stay)
                game_own = not MG.is_text_file(link.path)
                was_b = {nm: bb for nm, bb in (was_meshes or [])}
                for n, b in model_state(now_path):
                    if b is None or not _in_scene(n):
                        continue
                    if game_own and n in was_b and was_b[n] == b:
                        continue
                    for nid in mesh_nodes_of(gf, n, {g_old, old_stem, new_stem, base_stem}):
                        if bounds_far(gf, nid, b):
                            _reshaped.add(n)
                            if MG.set_plain_bounds(gf, nid, b):
                                log.append(f"node {nid} ({n}): its box was another shape's - set from the mesh the model holds")
            except Exception as e:             # noqa: BLE001
                failed.append(f"bounds not checked ({e})")
            log += textures_from_materials(context, gf, link.path, {g_old, old_stem, new_stem, base_stem}, now_path)
            # the model's cloth and dangle-physics files, named on nodes of their own
            try:
                kinds = tuple(k for k, on in (("cloth", gs.follow_cloth), ("reflex", gs.follow_reflex)) if on)
                if kinds:
                    log += MG.sync_companions(gf, {g_old, old_stem, base_stem}, new_stem, now_path, kinds=kinds,
                                              need_file=gs.companion_need_file)
            except Exception as e:             # noqa: BLE001
                failed.append(f"cloth / physics nodes not checked ({e})")
            if failed:                         # (its edits so far are dropped: the file stays as it is)
                gf.reload()
                link.status = "not updated: " + failed[0]
                lines.append(f"{name}: not updated - " + "; ".join(failed) + " (the file is unchanged)")
                continue
            if not gf.dirty:
                lines.append(f"{name}: already up to date")
                lines += [f"{name}: {l}" for l in log]
                _fill_files(gs, gf) if _key(link.path) == _key(getattr(active_link(context), "path", "")) else None
                continue
            out = gf.save(overwrite=sw.overwrite_existing)
            _saved(link, gf, out)
            link.status = f"updated ({len(log)} change{'s' if len(log) != 1 else ''})"
            lines.append(f"{name} -> {os.path.basename(out)}: " + "; ".join(log[:6])
                         + (f" (+{len(log) - 6} more)" if len(log) > 6 else ""))
        except Exception as e:                 # noqa: BLE001
            link.status = f"not updated: {e}"
            lines.append(f"{name}: not updated - {e}")
    # every drawn mesh of the model must have a node, and every texture on the scene's materials
    # must be on one: said loudly when not, rather than left for the game to show
    try:
        for link in gs.links:
            if link.enabled and os.path.isfile(link.path) and _key(link.path) not in skipped:
                gfc = graph_file(link.path)
                nm = os.path.basename(link.path)
                mine = gfc.nodes_for_model({old_stem, new_stem, base_stem})
                other = MG.main_model(gfc)
                if not mine and other and not made_from_scratch(now_path):
                    # a graph of another model, loaded for a game model: nothing of it is this model's
                    drawn = graph_models(gfc)
                    what = f"'{other}'" if len(drawn) == 1 else f"{len(drawn)} other models ('{other}'...)"
                    lines.append(f"{nm}: INCOMPLETE - this graph object draws {what}, not '{new_stem}': nothing in it "
                                 "was changed. Load this model's own graph object - or, to have this graph draw this "
                                 "model instead, press 'Use in place of ...' under its name and Save again")
                    continue
                # (a mesh the model had before this export and that this graph never drew is how
                # the files came - another graph may draw it: a note, not this export's problem)
                had = {n for n, _b in (was_meshes or [])}
                left = []
                for gap in graph_gaps(gfc, {old_stem, new_stem, base_stem}, now_path):
                    m = re.match(r"mesh '(.+)' is in the model but no node of the graph draws it$", gap)
                    if m and m.group(1) in had:
                        left.append(m.group(1))
                    else:
                        lines.append(f"{nm}: INCOMPLETE - {gap}")
                if left:
                    lines.append(f"{nm}: as before this export, it has no node for " + ", ".join(left[:6])
                                 + (f" (+{len(left) - 6} more)" if len(left) > 6 else "")
                                 + " (to have this graph draw one, give it a material with a texture)")
                lines += [f"{nm}: {l}" for l in _skeleton_notes(gfc, mine, {old_stem, new_stem, base_stem})]
        lines += _unticked_note(gs, changes, {old_stem, new_stem, base_stem})
        lines += _other_graphs_note(gs, {old_stem, new_stem, base_stem})
    except Exception as e:                     # noqa: BLE001
        lines.append(f"graph check not run: {e}")
    gs.model = new_stem
    _remember_links(context)
    _say(lines)
    refresh(context)
    if report and lines:
        # (a graph that couldn't be updated is an error - an export then isn't kept, so model and graph
        # never part ways; a graph that is updated but still lacks something is a warning)
        failed_any = any("not updated" in l for l in lines)
        flag = ("INCOMPLETE", "not updated", "SKIPPED", "NOT TICKED")
        bad = failed_any or any(f in l for l in lines for f in (flag[0], flag[2], flag[3]))
        if bad:
            lines = [l for l in lines if any(f in l for f in flag)] + [l for l in lines if not any(f in l for f in flag)]
        report({'ERROR'} if failed_any else {'WARNING'} if bad else {'INFO'}, "Graph objects: " + " | ".join(lines)[:400])
    return lines


def _skeleton_notes(gf, nodes, stems):
    """After an export that changed the skeleton: bones the graph still names though they were
    removed, and a model whose meshes are posed by a skeleton that isn't its own (the wearer's, a
    shared one): bones added or moved in this model only count if that skeleton has them too."""
    out = []
    try:
        from . import scene_sync
        removed, changed = list(scene_sync.last_removed_bones), list(scene_sync.last_skeleton_change)
    except Exception:                          # noqa: BLE001
        return out
    if removed:
        text = gf.text()
        named = [b for b in removed if ('"' + b + '"') in text]
        if named:
            out.append("INCOMPLETE - the graph still names bone(s) removed from the model's skeleton ("
                       + ", ".join(named[:5]) + (" ..." if len(named) > 5 else "")
                       + "): a Skeleton node's bone list or a node's bounds bone. Put the bone back, or take the name out under More")
    if changed and nodes:
        src = set()
        for nid in nodes:
            if gf.type(nid) != "prefab:MeshSkinned":
                continue
            feed = [a for a, _sp, dp in gf.doc.inputs(nid) if dp == 1]
            if not feed:
                continue
            a = feed[0]
            mma = MG._sval(gf.node(a).get("MMAFile")) if gf.node(a).get("MMAFile") else ""
            if gf.type(a) == "prefab:Skeleton" and MG.model_stem(mma) in {s.lower() for s in stems}:
                continue
            src.add(gf.label(a) if not mma else f"{gf.type(a).split(':')[-1]}: {os.path.basename(mma)}")
        if src:
            out.append("NOTE - the skeleton changed (" + ", ".join(changed) + "), but this model's meshes are posed by "
                       + "; ".join(sorted(src)[:3]) + ", not by the model's own skeleton: a bone added or moved here only "
                       "takes effect if that skeleton has it too")
    return out


def _unticked_note(gs, changes, stems):
    """Linked graph objects that aren't ticked are left alone by an export. When a mesh they draw was
    renamed or removed, or the model has a new mesh, they are now out of step with the model: said
    as a warning, with what to do."""
    changes = [ch for ch in changes if ch.added or ch.removed or ch.was_name != ch.now_name]
    if not changes:                            # (shapes only: no graph is out of step, none is opened)
        return []
    by_what = {}
    for l in gs.links:
        if l.enabled or not os.path.isfile(l.path):
            continue
        try:
            gf = graph_file(l.path)
            if not gf.nodes_for_model(stems):
                continue
            what = []
            for ch in changes:
                if ch.added:
                    if not gf.mesh_nodes_named(stems, ch.now_name):
                        what.append(f"doesn't draw the new mesh '{ch.now_name}'")
                elif ch.removed:
                    if gf.mesh_nodes_named(stems, ch.was_name):
                        what.append(f"still draws the removed mesh '{ch.was_name}'")
                elif ch.was_name != ch.now_name and gf.mesh_nodes_named(stems, ch.was_name):
                    what.append(f"still draws '{ch.was_name}', now named '{ch.now_name}'")
        except Exception:                      # noqa: BLE001 (a graph that can't be read is said elsewhere)
            continue
        if what:
            txt = "; ".join(what[:3]) + (f" (and {len(what) - 3} more)" if len(what) > 3 else "")
            by_what.setdefault(txt, []).append(os.path.basename(l.path))
    out = []
    for txt, names in by_what.items():         # (graphs with the same gap share a line)
        one = len(names) == 1
        out.append(", ".join(names[:3]) + (f" (+{len(names) - 3} more)" if len(names) > 3 else "")
                   + f": NOT TICKED, so left as {'it was' if one else 'they were'} - {'it' if one else 'each'} {txt}. "
                   f"Tick {'it' if one else 'them'} under Graph object and export again if {'it' if one else 'they'} should follow")
    return out


def _other_graphs_note(gs, stems):
    """Other graph objects beside the loaded one that draw the same model (670 of the game's 2,259
    models are drawn by several: _cin, _codex, _character... variants): they are not updated."""
    linked = {os.path.normcase(os.path.abspath(l.path)) for l in gs.links}
    found = []
    for folder in {os.path.dirname(os.path.abspath(l.path)) for l in gs.links if l.enabled}:
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for f in names:
            p = os.path.join(folder, f)
            if not f.lower().endswith(".mgraphobject") or os.path.normcase(p) in linked:
                continue
            if any(graph_names_model_fast(p, s) for s in stems if s):
                found.append(f)
    if not found:
        return []
    return [f"NOTE - {len(found)} other graph object(s) in this folder draw this model too and were left as they are: "
            + ", ".join(found[:4]) + (" ..." if len(found) > 4 else "")
            + ". Load each and press Save if it should follow"]


def _textured_unshown(gf, stems, state):
    """Names of the model's meshes that have geometry, are in the scene, carry a material with at
    least one image texture, and have no node in the graph."""
    out = set()
    for n, b in state:
        if b is None or not _in_scene(n) or mesh_nodes_of(gf, n, stems):
            continue
        try:
            obj, slot = _mesh_material(n)
            obj = obj or bpy.data.objects.get(f"{n}_LOD0")
            files, _problems = material_textures(obj, slot)
        except Exception:                      # noqa: BLE001
            files = []
        if files:
            out.add(n)
    return out


def graph_gaps(gf, stems, model_path):
    """What a graph still lacks for the model at `model_path` and the scene's materials:
    a drawn mesh of the model with no node, or an image texture of a material on the model's objects
    that no node of the graph points at. -> [lines] (empty: complete)."""
    out = []
    try:
        state = model_state(model_path)
    except Exception as e:                     # noqa: BLE001
        return [f"couldn't read {os.path.basename(model_path)} to check ({e})"]
    wanted = set(stems) | {MG.main_model(gf)} if not any(gf.nodes_for_model(set(stems))) else set(stems)
    for n, b in state:
        if b is not None and _in_scene(n) and not n.endswith(("_CLOTH_SIM", "_SIMULATION")) and not mesh_nodes_of(gf, n, wanted):
            out.append(f"mesh '{n}' is in the model but no node of the graph draws it")
    def tex_stems(nids):
        out_ = set()
        for nid in nids:
            for a, _sp, dp in gf.doc.inputs(nid):
                if MG.is_texture_pin(dp):
                    v = MG._sval(gf.node(a).get("value")) or ""
                    out_.add(os.path.splitext(os.path.basename(v.replace("\\", "/")))[0].lower())
        return out_
    used = tex_stems(gf.mesh_nodes())
    try:
        from . import scene_sync
        objs = scene_sync._model_objects(_asset()) if _asset() is not None else []
    except Exception:                          # noqa: BLE001
        objs = []
    told = set()
    for o in objs:
        if o.get("amt_ignore") or re.search(r"_LOD[1-9]\d*(\.\d{3})?$", o.name):
            continue
        try:
            from . import scene_sync
            slots = scene_sync._used_slots(o)
        except Exception:                      # noqa: BLE001
            slots = [None]
        # (an object that is one mesh of the model with nodes of its own: its textures must be on those
        # nodes - another mesh using a file of the same name doesn't count)
        mesh_name = re.sub(r"_LOD0(\.\d{3})?$", "", o.name)
        own = mesh_nodes_of(gf, mesh_name, wanted) if len(slots) <= 1 else []
        used_here = tex_stems(own) if own else used
        for sl in slots:
            files, _p = material_textures(o, sl)
            mat = o.material_slots[sl].material.name if sl is not None and sl < len(o.material_slots) and o.material_slots[sl].material else "?"
            for f, _role in files:
                stem = os.path.splitext(os.path.basename(f))[0].lower()
                if stem not in used_here and (mat, stem) not in told:
                    told.add((mat, stem))
                    more = (" - the object has several materials: use Export, which makes each "
                            "material's faces a mesh of the model with a node of its own") if len(slots) > 1 else ""
                    out.append(f"texture '{os.path.basename(f)}' of material '{mat}' (object '{o.name}') is on no node{more}")
    return out


# ---- textures from the meshes' Blender materials ---------------------------------------------------------
# the file-name ending a texture stands for, by the material input it feeds
_SOCKET_ROLES = (("base color", "d"), ("color", "d"), ("normal", "n"), ("roughness", "m"), ("metallic", "m"),
                 ("specular", "m"), ("alpha", "a"), ("emission", "e"), ("height", "h"), ("displacement", "h"))


def _image_role(node, depth=0):
    """What an image texture node feeds: a Principled BSDF input, a Normal Map, a Displacement...
    followed through up to three nodes. -> a file-name ending ('d', 'n'...) or None."""
    if depth > 3:
        return None
    for out in node.outputs:
        for link in out.links:
            to, sock = link.to_node, link.to_socket.name.lower()
            if to.type in ('NORMAL_MAP',):
                return "n"
            if to.type in ('DISPLACEMENT', 'BUMP'):
                return "h" if to.type == 'DISPLACEMENT' else "n"
            if to.type.startswith('BSDF') or to.type in ('EMISSION', 'OUTPUT_MATERIAL'):
                for key, role in _SOCKET_ROLES:
                    if sock.startswith(key):
                        return role
                continue
            r = _image_role(to, depth + 1)
            if r:
                return r
    return None


def _built_for(mat, obj):
    """Whether a material built from a graph is on the mesh it was built for (its own object)."""
    mesh = re.sub(r"_LOD\d+(\.\d+)?$", "", obj.name).casefold()
    tag = mat.get("afop_built_for")
    if tag:
        return str(tag).casefold() == mesh
    name = re.sub(r"\.\d{3}$", "", mat.name).casefold()     # (built before the tag: AFOP_<model>_<mesh>)
    return name.endswith("_" + mesh) or not name.startswith("afop_")


def _material_in(obj, slot_index=None):
    """The material one of an object's slots holds - `slot_index`, else the first its faces use."""
    slots = list(getattr(obj, "material_slots", [])) if obj is not None else []
    if slot_index is None and slots:
        lowest = None
        if obj.type == 'MESH' and len(obj.data.polygons):
            import numpy as np                 # (the lowest slot any face uses, read at once)
            idx = np.empty(len(obj.data.polygons), np.int32)
            obj.data.polygons.foreach_get("material_index", idx)
            lowest = int(idx.min())
        slot_index = lowest if lowest is not None and lowest < len(slots) else 0
    return slots[slot_index].material if slots and slot_index is not None and slot_index < len(slots) else None


def built_source_mesh(obj, slot_index=None):
    """The mesh a material built from the graph was built for, when it is on another mesh's object
    (a new mesh given the head's material...); else None."""
    mat = _material_in(obj, slot_index)
    if obj is None or mat is None or not mat.get("afop_material_source") or not mat.get("afop_built_for"):
        return None
    return None if _built_for(mat, obj) else str(mat.get("afop_built_for"))


def material_textures(obj, slot_index=None, own_only=False):
    """The image textures of one of an object's materials - `slot_index`, else the first material its
    faces use (each other material is a mesh of its own): [(file path, role or None)], [problems].
    own_only: of a material built from the graph, only the images the user put in since, wherever it is."""
    out, problems = [], []
    if obj is None:
        return out, problems
    mat0 = _material_in(obj, slot_index)
    for mat in ([mat0] if mat0 is not None else []):
        if mat.node_tree is None:
            continue
        # a material built from the game's graph (Materials > Build) shows the game's own textures:
        # those are what the graph already holds, so only images the user put in since count - on the
        # mesh it was built for. On another mesh (a new mesh given the head's material, a material
        # swapped from one mesh to another) its game textures are the user's choice, and count
        built = bool(mat.get("afop_material_source")) and (own_only or _built_for(mat, obj))
        for n in mat.node_tree.nodes:
            if n.type != 'TEX_IMAGE' or n.image is None:
                continue
            img = n.image
            if built and img.get("afop_asset_path"):
                continue
            path = bpy.path.abspath(img.filepath_raw or img.filepath or "")
            if not path or img.packed_file is not None and not os.path.isfile(path):
                problems.append(f"{obj.name}: image '{img.name}' has no file on disk")
                continue
            role = _image_role(n)
            if not path.lower().endswith((".dds", ".png", ".jpg", ".jpeg", ".tga", ".bmp", ".tif", ".tiff")):
                dds = _dds_beside(path)
                if dds is None:
                    problems.append(f"{obj.name}: {os.path.basename(path)} isn't a .dds or an image the tool converts (and there's no "
                                    f"{os.path.splitext(os.path.basename(path))[0]}.dds next to it)")
                    continue
                path = dds
            if not os.path.isfile(path):
                problems.append(f"{obj.name}: {path} doesn't exist")
                continue
            if path not in [p for p, _r in out]:
                out.append((path, role))
    return out, problems


NON_COLOUR = ("n", "nrm", "normal", "m", "mat", "material", "h", "height", "disp", "mask", "msk", "r", "regions", "ao", "a", "alpha", "o")


def is_colour(path, role=None):
    """Whether a texture holds colour (sRGB-encoded) rather than data (normals, material, masks...)."""
    k = role or MG._tsplit(path)[1]
    return k not in NON_COLOUR


def texture_gain():
    """The export option 'Converted texture brightness' (1 = as the image is)."""
    try:
        return max(0.05, min(4.0, float(bpy.context.scene.SWOMT.texture_brightness)))
    except Exception:                          # noqa: BLE001
        return 1.0


def _dds_gain(h):
    """The brightness a .dds of this tool was written with (noted in the header's unused bytes)."""
    import struct
    return struct.unpack("<f", h[36:40])[0] if h[32:36] == b"AFOP" else 1.0


def _apply_gain(c, gain, np):
    """sRGB-encoded colour values scaled in light (as the game's lighting sees them)."""
    lin = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4) * gain
    lin = np.clip(lin, 0.0, 1.0)
    return np.where(lin <= 0.0031308, lin * 12.92, 1.055 * lin ** (1 / 2.4) - 0.055)


# The largest image converted for the game (16384 x 16384 is 4 GB as the floats Blender hands
# over, held two or three times while it is converted). The game's own textures are 8192 at most.
MAX_IMAGE_PIXELS = 8192 * 8192


def _image_too_big(path, w, h):
    """None, or why an image isn't converted (said in the console with its name and the limit)."""
    if w * h > MAX_IMAGE_PIXELS:
        why = ("%s is %d x %d: past the %d pixels an image converted for the game can have "
               "(8192 x 8192). Make it smaller first." % (os.path.basename(path), w, h, MAX_IMAGE_PIXELS))
        print("[AFoPMT] " + why)
        return why
    return None


def image_to_dds(path, dest_dir, srgb=True):
    """A texture the game can't be relied on to read (.png, .tga, .jpg...) as a .dds next to the
    model: uncompressed RGBA8, one mip, DX10 header - the plain loose-file form the game's own
    loose .dds files take (single mip, DX10). Read through Blender, so any format it opens works.
    Colour textures are marked sRGB (PNG colours are sRGB-encoded; marked as plain numbers the game
    shows them washed out), data textures (normal, material, masks) are not.
    -> the .dds path, or None."""
    import struct
    try:
        import numpy as np
    except ImportError:
        np = None
    stem = os.path.splitext(os.path.basename(path))[0]
    out = os.path.join(dest_dir, stem + ".dds")
    fmt = 29 if srgb else 28                   # R8G8B8A8_UNORM_SRGB for colour, _UNORM for data
    gain = texture_gain() if (srgb and np is not None) else 1.0
    # Only a .dds this tool wrote (it carries the AFOP mark) is ever replaced. One somebody else made
    # with the same name is left alone; the conversion goes into game_dds/ beside it, same file name
    # (so its role suffix, _d, _n..., still reads), and the graph names that one.
    if os.path.isfile(out) and not _dds_is_ours(out):
        out = os.path.join(dest_dir, GAME_DDS, stem + ".dds")
    try:
        if os.path.isfile(out) and _dds_is_ours(out) and os.path.getmtime(out) >= os.path.getmtime(path):
            with open(out, "rb") as fh:
                h = fh.read(132)
            if h[84:88] == b"DX10" and struct.unpack("<I", h[128:132])[0] == fmt and abs(_dds_gain(h) - gain) < 1e-4:
                return out                     # (already converted, and not older than the image)
        if os.path.isfile(out) and not _dds_is_ours(out):
            return None                        # (not ours even in game_dds/: never overwritten)
    except OSError:
        pass
    img = None
    try:
        img = bpy.data.images.load(path, check_existing=False)
        w, h = img.size
        if not w or not h or _image_too_big(path, w, h):
            return None
        n = w * h * 4
        if np is not None:
            px = np.empty(n, dtype=np.float32)
            img.pixels.foreach_get(px)
            px = np.clip(px, 0.0, 1.0, out=px).reshape(h, w, 4)
            if abs(gain - 1.0) > 1e-4:
                px[..., :3] = _apply_gain(px[..., :3], gain, np)
            px = (px * 255.0 + 0.5).astype(np.uint8)[::-1]
            body = px.tobytes()
        else:
            fl = list(img.pixels)
            rows = [bytes(int(max(0.0, min(1.0, v)) * 255 + 0.5) for v in fl[y * w * 4:(y + 1) * w * 4])
                    for y in range(h)]
            body = b"".join(reversed(rows))
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] couldn't convert {path}: {e}")
        return None
    finally:
        if img is not None:
            bpy.data.images.remove(img)
    head = struct.pack("<4s7I4sf36x", b"DDS ", 124, 0x100F, h, w, w * 4, 0, 1, b"AFOP", gain)
    pf = struct.pack("<2I4s5I", 32, 0x4, b"DX10", 0, 0, 0, 0, 0)
    caps = struct.pack("<5I", 0x1000, 0, 0, 0, 0)
    dx10 = struct.pack("<5I", fmt, 3, 0, 1, 0)  # 2D, 1 element
    try:
        _write_replace(out, head + pf + caps + dx10 + body)
    except OSError as e:
        print(f"[AFoPMT] couldn't write {out}: {e}")
        return None
    return out


GAME_DDS = "game_dds"


def _dds_is_ours(path):
    """Whether a .dds is one this tool wrote (the AFOP mark in the header's unused bytes)."""
    try:
        with open(path, "rb") as fh:
            h = fh.read(40)
        return h[:4] == b"DDS " and h[32:36] == b"AFOP"
    except OSError:
        return False


def _write_replace(out, data):
    """Write a file in one step: to a temporary file beside it, then moved over it."""
    import tempfile
    d = os.path.dirname(os.path.abspath(out))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(out) + ".", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, out)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


GAME_PNG = "game_png"
_PNG_TAG = b"tEXtafop\0linear"


def _png_is_game_copy(path):
    """Whether a .png is one this tool wrote for the game (it carries a marker)."""
    try:
        with open(path, "rb") as fh:
            return _PNG_TAG in fh.read(256)
    except OSError:
        return False


def _png_gain(path):
    import re as _re
    try:
        with open(path, "rb") as fh:
            m = _re.search(rb"afop\0linear g=([0-9.]+)", fh.read(256))
        return float(m.group(1)) if m else 1.0
    except (OSError, ValueError):
        return 1.0


def png_for_game(path, dest_dir):
    """A colour .png as the game needs it. The game reads a .png's numbers as plain light levels,
    not as sRGB colour, so an ordinary .png shows pale and washed out. This writes a copy whose
    numbers are the light levels (in dest_dir/game_png, same file name) and leaves the original
    alone. -> the copy's path, or None."""
    import struct, zlib
    try:
        import numpy as np
    except ImportError:
        return None
    if _png_is_game_copy(path):
        return path
    gain = texture_gain()
    out_dir = os.path.join(dest_dir, GAME_PNG)
    out = os.path.join(out_dir, os.path.basename(path))
    try:
        if os.path.isfile(out) and _png_is_game_copy(out) and os.path.getmtime(out) >= os.path.getmtime(path) \
                and abs(_png_gain(out) - gain) < 1e-4:
            return out
    except OSError:
        pass
    img = None
    try:
        img = bpy.data.images.load(path, check_existing=False)
        w, h = img.size
        if not w or not h or _image_too_big(path, w, h):
            return None
        px = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(px)
        px = np.clip(px, 0.0, 1.0, out=px).reshape(h, w, 4)[::-1]
        c = px[..., :3]
        lin = np.clip(np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4) * gain, 0.0, 1.0)
        px = np.concatenate([lin, px[..., 3:]], axis=2)
        b = (px * 255.0 + 0.5).astype(np.uint8)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] couldn't convert {path}: {e}")
        return None
    finally:
        if img is not None:
            bpy.data.images.remove(img)
    raw = np.zeros((h, w * 4 + 1), dtype=np.uint8)
    raw[:, 1:] = b.reshape(h, w * 4)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    try:
        os.makedirs(out_dir, exist_ok=True)
        _write_replace(out, b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">2I5B", w, h, 8, 6, 0, 0, 0))
                       + chunk(b"tEXt", b"afop\0linear g=%.4f" % gain) + chunk(b"IDAT", zlib.compress(raw.tobytes(), 6))
                       + chunk(b"IEND", b""))
    except OSError as e:
        print(f"[AFoPMT] couldn't write {out}: {e}")
        return None
    return out


def game_image(path, dest_dir, colour):
    """The file the graph should name for an image: a .dds as it is, a colour .png as its game copy
    (png_for_game), a data .png as it is, anything else as a .dds. -> path or None."""
    low = path.lower()
    if low.endswith(".dds"):
        return path
    try:
        to_dds = bool(bpy.context.scene.SWOMT.textures_to_dds)
    except Exception:                          # noqa: BLE001
        to_dds = True
    if low.endswith(".png") and not to_dds:
        if not colour:
            return path
        return png_for_game(path, dest_dir) or image_to_dds(path, dest_dir, srgb=True) or _dds_beside(path)
    return image_to_dds(path, dest_dir, srgb=colour) or _dds_beside(path)


def _place_beside_model(path, model_path, gf, nodes, lines, mesh_name):
    """A texture that isn't under a game folder: copied next to the exported model, and named by the
    model's own game folder (where the game loads the model from, so the texture loads from there
    too). -> its game path, or None."""
    import shutil
    folder = None
    g = MG.game_path(model_path)
    if g:
        folder = g.rsplit("/", 1)[0]
    else:
        mf = MG._sval(gf.node(nodes[0]).get("ModelFile")) if nodes else ""
        if mf and "/" in mf:
            folder = mf.replace("\\", "/").rsplit("/", 1)[0]
    if not folder:
        lines.append(f"{mesh_name}: {os.path.basename(path)} isn't under a game folder and the model's folder "
                     "isn't known: not used")
        return None
    parent = os.path.basename(os.path.dirname(os.path.abspath(path)))
    sub = GAME_PNG if parent == GAME_PNG and _png_is_game_copy(path) else \
        GAME_DDS if parent == GAME_DDS and _dds_is_ours(path) else ""
    dest = os.path.join(os.path.dirname(model_path), sub, os.path.basename(path))
    if sub:
        folder = folder + "/" + sub
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.abspath(dest) != os.path.abspath(path):
            key = os.path.normcase(os.path.abspath(dest))
            src = os.path.normcase(os.path.abspath(path))
            same = os.path.isfile(dest) and _same_bytes(dest, path)
            if key in _placed and _placed[key] != src and not same:
                lines.append(f"{mesh_name}: {os.path.basename(path)} not used - a different {os.path.basename(path)} "
                             f"(from {os.path.dirname(_placed[key])}) was already put next to the model in this update; "
                             "rename one of them")
                return None
            if not same:
                if os.path.isfile(dest) and not os.path.isfile(dest + ".bak"):
                    shutil.copy2(dest, dest + ".bak")
                shutil.copy2(path, dest)
                lines.append(f"{mesh_name}: {os.path.basename(path)} copied next to the model")
            _placed[key] = src
    except OSError as e:
        lines.append(f"{mesh_name}: couldn't copy {os.path.basename(path)} next to the model ({e})")
        return None
    return folder + "/" + os.path.basename(path)


_placed = {}                                   # (destination -> source, for this update: same-name clashes)


def _same_bytes(a, b):
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                x, y = fa.read(1 << 20), fb.read(1 << 20)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return False


def _dds_beside(path):
    d, b = os.path.split(path)
    stem = os.path.splitext(b)[0].lower()
    try:
        for f in os.listdir(d or "."):
            if f.lower() == stem + ".dds":
                return os.path.join(d, f)
    except OSError:
        pass
    return None


def _is_fresh_geometry(name):
    """A mesh whose geometry isn't the game's any more (replaced this export, or new): textures
    the old model had for its own UV layout don't fit it."""
    try:
        from . import scene_sync
        if name in _reshaped or name in _parts():      # (a material's faces are never the game's mesh)
            return True
        return (name in scene_sync.changed_bounds or name in scene_sync.added_templates
                or name in scene_sync.split_parent or name in scene_sync.created_meshes(_asset()))
    except Exception:                          # noqa: BLE001
        return False


def _mesh_material(name):
    """(object, material slot) a mesh's textures come from, or (None, None). Worked out from the
    scene as it is now:
      * the mesh's own LOD0 object, with the first material its faces use (slot None) - during an
        export a material's faces are an object of their own, and after one the scene shows each
        mesh as its own object;
      * else (no export yet: one object with several materials) the object and slot of the material
        this mesh is the faces of.
    (Up to v0.1.84 the slot number noted at the last export was used afterwards on the object read
    back from the model, which has one material in slot 0: a part mesh then got no textures.)"""
    try:
        from . import scene_sync
        a = _asset()
        cands = [f"{name}_LOD0"]
        for m in (a.meshes if a is not None else []):
            if m.name == name and m.lods and m.lods[0].blender_obj_name:
                cands.insert(0, m.lods[0].blender_obj_name)
        for on in cands:
            o = bpy.data.objects.get(on)
            if o is not None and o.type == 'MESH' and len(o.data.polygons):
                return o, None
        part = scene_sync.material_parts(a).get(name)
        if part and part[1] and bpy.data.objects.get(part[1]) is not None:
            return bpy.data.objects.get(part[1]), part[2]
        on, slot = scene_sync.mesh_materials.get(name, (None, None))
        o = bpy.data.objects.get(on) if on else None
        if o is not None and (slot is None or slot < len(o.material_slots)):
            return o, slot
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")
    return None, None


def _parts():
    """{part mesh: (base mesh, object name, slot)}: see scene_sync.material_parts."""
    try:
        from . import scene_sync
        return scene_sync.material_parts(_asset())
    except Exception:                          # noqa: BLE001
        return {}


def _in_scene(name):
    """Does the scene hold this mesh of the model: an object of its own, or a material's faces?"""
    if bpy.data.objects.get(f"{name}_LOD0") is not None or name in _parts():
        return True
    a = _asset()
    for m in (a.meshes if a is not None else []):
        if m.name == name and m.lods and m.lods[0].blender_obj_name and bpy.data.objects.get(m.lods[0].blender_obj_name) is not None:
            return True
    return False


def bounds_far(gf, nid, b):
    """Is a node's box that of another shape than the mesh the model holds now (`b`, plain bounds)?
    Size or centre off by more than 15% of the mesh's size - the game's own boxes are within 2% of
    the plain one on nine nodes in ten, so this is a replaced mesh, not a rounding matter."""
    if not b:
        return False
    n = gf.node(nid)
    lo, hi = MG._vec(n.get("AABBMin")), MG._vec(n.get("AABBMax"))
    size = max(b["max"][i] - b["min"][i] for i in range(3)) or 1.0
    if lo and hi and len(lo) == 3 and len(hi) == 3:
        return any(abs((hi[i] - lo[i]) - (b["max"][i] - b["min"][i])) > 0.15 * size
                   or abs((hi[i] + lo[i]) / 2 - b["center"][i]) > 0.15 * size for i in range(3))
    c, r = MG._vec(n.get("center")), MG._num(n.get("radius"))
    if c and len(c) == 3 and r:
        return abs(r - b["sphere"]) > 0.15 * max(b["sphere"], 1e-9) or any(abs(c[i] - b["center"][i]) > 0.15 * size for i in range(3))
    return False


_reshaped = set()     # meshes whose node boxes were another shape's at the last update (see bounds_far)


def _mesh_object(a, mesh):
    for li, lod in enumerate(mesh.lods[:1]):
        for nm in (lod.blender_obj_name, f"{mesh.name}_LOD{li}"):
            o = bpy.data.objects.get(nm) if nm else None
            if o is not None:
                return o
    return None


def textures_from_materials(context, gf, link_path, stems, model_path):
    """Puts the image textures of each mesh's Blender material (LOD0 object) into the slots of the
    mesh's nodes. -> [lines]."""
    lines = []
    try:
        names = [n for n, _b in model_state(model_path)]
    except Exception:                          # noqa: BLE001
        return lines
    a = _asset()
    by_name = {m.name: m for m in (a.meshes if a is not None else [])}
    for name in names:
        m = by_name.get(name)
        obj, slot = _mesh_material(name)
        if obj is None:
            obj = _mesh_object(a, m) if m is not None else bpy.data.objects.get(f"{name}_LOD0")
        nodes = mesh_nodes_of(gf, name, stems)
        src = built_source_mesh(obj, slot)
        copied = None
        if src and nodes and src.casefold() != name.casefold():
            copied = copy_texture_pins(gf, nodes, mesh_nodes_of(gf, src, stems))
            if copied is not None:
                if copied:
                    lines.append(f"{name}: textures as {src}'s, whose material it has - " + "; ".join(copied)[:240])
        files, problems = material_textures(obj, slot, own_only=copied is not None)
        lines += problems
        if not files:
            continue
        # an image whose role can't be told (not plugged into a known input, no _d/_n... ending) is
        # the colour when nothing else is
        kinds = [r or (MG._tsplit(p_)[1] if MG._tsplit(p_)[1] in MG.SUFFIX_WORDS else None) for p_, r in files]
        if "d" not in kinds and None in kinds:
            i = kinds.index(None)
            files[i] = (files[i][0], "d")
        if not nodes:
            continue
        paths, roles = [], {}
        for p, role in files:
            if not p.lower().endswith(".dds"):
                d = game_image(p, os.path.dirname(p) if MG.game_path(p, link_path) else os.path.dirname(model_path),
                               is_colour(p, role))
                if d is None:
                    lines.append(f"{name}: couldn't make a game copy of {os.path.basename(p)}: not used")
                    continue
                if d != p:
                    if not role and MG._tsplit(p)[1] in MG.SUFFIX_WORDS:
                        role = MG._tsplit(p)[1]
                    sub_ = os.path.basename(os.path.dirname(d))
                    where = sub_ + "/" if sub_ in (GAME_PNG, GAME_DDS) else ""
                    lines.append(f"{name}: {os.path.basename(p)} written for the game as {where}{os.path.basename(d)}")
                p = d
            g = MG.game_path(p, link_path) or _place_beside_model(p, model_path, gf, nodes, lines, name)
            if g is None:
                continue
            paths.append(g)
            if role:
                roles[g] = role
        if paths:
            fresh = _is_fresh_geometry(name)
            old = MG.own_texture_pins(gf, nodes, keep_bases={MG._tsplit(p_)[0] for p_ in paths}) if fresh else {}
            colour = {g_ for g_ in paths if is_colour(g_, roles.get(g_))}
            had = {n_: {MG.norm(p_[5]) for p_ in gf.pins(n_) if p_[7] == "file" or p_[6] == "texture"} for n_ in nodes}
            log, left = MG.set_textures(gf, nodes, paths, roles=roles, override_links=True)
            # a node that has just taken the material's colour texture shows it as it is: the look
            # values the game set for its own texture (overlay, detail, fuzz) go to the shader's
            # defaults - once; after that they are the user's to set (the panel's Look box)
            newly = [n_ for n_ in nodes if any(MG.norm(c_) in {MG.norm(p_[5]) for p_ in gf.pins(n_)} and MG.norm(c_) not in had[n_]
                                               for c_ in colour)]
            if newly:
                try:
                    lines += [f"{name}: " + l for l in MG.look_defaults(gf, newly)]
                except Exception as e:         # noqa: BLE001
                    lines.append(f"{name}: look values not set ({e})")
            if old:
                cleared = MG.clear_unset(gf, old, set(paths))
                if cleared:
                    lines.append(f"{name}: the old model's own maps replaced by the game's neutral ones: " + ", ".join(cleared)[:200])
            changed = [l for l in log if l.startswith("node")]
            if changed:
                lines.append(f"{name}: textures from its material - " + "; ".join(c.split(": ", 1)[0].split(" ", 2)[-1] + " " + c.split(": ", 1)[1] for c in changed)[:240])
            lines += [l for l in log if not l.startswith("node")]
            lines += [f"{name}: {os.path.basename(f)} (from its material) fits no slot" for f in left]
    return lines


def copy_texture_pins(gf, nodes, src_nodes):
    """Gives each node the textures of a node of `src_nodes` with the same shader, pin for pin (a
    constant as a constant of its own, a link to the same source), and empties a texture pin the source
    leaves empty. -> [changes], or None when no source node has the same shader (nothing changed)."""
    def shader(nid):
        return MG.norm(MG._sval(gf.node(nid).get("ShaderFile")) or "")
    pairs = []
    for nid in nodes:
        s_ = next((sn for sn in src_nodes if shader(sn) == shader(nid) and sn != nid), None)
        if s_ is None:
            return None
        pairs.append((nid, s_))
    log = []
    for nid, sn in pairs:
        have = {p_[0]: p_ for p_ in gf.pins(nid) if MG.is_texture_pin(p_[0]) and (p_[6] == "texture" or p_[7] == "link")}
        want = {p_[0]: p_ for p_ in gf.pins(sn) if MG.is_texture_pin(p_[0]) and (p_[6] == "texture" or p_[7] == "link")}
        for pin, w in sorted(want.items()):
            h = have.get(pin)
            if w[7] == "link":
                if h is not None and h[7] == "link" and (h[2], h[3]) == (w[2], w[3]):
                    continue
                gf.unwire(nid, pin)
                gf.doc.connect(w[2], w[3], nid, int(pin))
                gf.dirty = True
                log.append(f"node {nid} {pin}: from node {w[2]}")
            else:
                if h is not None and h[7] != "link" and MG.norm(h[5]) == MG.norm(w[5]):
                    continue
                gf.wire_constant(nid, pin, w[6] or "texture", w[5])
                log.append(f"node {nid} {pin}: {os.path.basename(str(w[5]))}")
        for pin in sorted(set(have) - set(want)):
            gf.unwire(nid, pin)
            log.append(f"node {nid} {pin}: emptied, as on node {sn}")
    return log


def after_export(context, snapshot, out_path, operator=None):
    """Called by the export operators once the .mmb (and any rename) is written."""
    if not snapshot or not out_path or not os.path.isfile(out_path):
        return []
    if snapshot.get("off"):
        lines = graph_off_report(snapshot, out_path)
        if lines:
            _say(lines)
            rep = getattr(operator, "report", None)
            if rep is not None:
                for ln in lines:               # (one each: every line says what to do about it)
                    try:
                        rep({'WARNING'}, ln[:600])
                    except Exception:          # noqa: BLE001
                        pass
        return lines
    return update_linked(context, snapshot["path"], snapshot["meshes"], out_path,
                         report=getattr(operator, "report", None))


export_target_was = [True]                     # (the export's file was there before it: set by the export)


def graph_off_report(snapshot, out_path):
    """An export with graph objects switched off changed no graph object. What the game then won't
    show, named one by one - nothing when there is none (meshes kept under their names, with the
    textures they came with, are drawn by the game as before):
      * meshes whose names the original model didn't have: no node of a graph object draws them;
      * meshes whose material now has textures the user put in: the graph keeps the game's own.
    The original is the first .bak (kept by the first export over the game's file), else the file as
    it was before this export. -> [lines]."""
    try:
        now = [n for n, b in model_state(out_path) if b is not None]
    except Exception as e:                     # noqa: BLE001
        return [f"graph objects are off: couldn't read {os.path.basename(out_path)} back ({e})"]
    orig = None
    src = snapshot.get("path") or ""
    if os.path.basename(src) == ".amt_base.mmb" or made_from_scratch():
        src = ""                               # (built from the scene: no game model behind it)
    same = bool(src) and os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(out_path))
    cands = []
    if export_target_was[0]:                   # (replaced: its first version is the original)
        cands.append(out_path + ".bak")
    if src and not same:                       # (written under a new name: the model it came from)
        cands += [src + ".bak", src]
    for cand in cands:
        if os.path.isfile(cand):
            try:
                orig = set(model_mesh_names(cand))
                break
            except Exception:                  # noqa: BLE001
                pass
    if orig is None and export_target_was[0] and snapshot.get("path") == src:
        orig = {n for n, _b in (snapshot.get("meshes") or [])}
    lines = []
    none = bool(snapshot.get("none"))
    why = "No graph object is loaded" if none else "Graph objects are off"
    todo = ("load the model's graph object under Graph object and export again" if none else
            "tick Graph objects, load the model's graph object and export again")
    if not orig:
        lines.append(f"{why}: this model has no original, so the game draws none of it "
                     f"until a graph object names it ({todo})")
        return lines
    new = [n for n in now if n not in orig]
    if new:
        lines.append(f"{why}, so these meshes won't show in game (no graph object has "
                     "them under these names): " + ", ".join(new) + f". To have them drawn, {todo}")
    # what a graph object holds about the model's own meshes and this export left as it was:
    # the size each mesh is culled by, and nodes for meshes that are gone
    was = {n: b for n, b in (snapshot.get("meshes") or [])}
    try:
        state = dict(model_state(out_path))
    except Exception:                          # noqa: BLE001
        state = {}
    grown = [n for n in now if n in was and _bounds_moved(was[n], state.get(n))]
    if grown:
        lines.append(f"{why}, so the size the game hides these meshes by is still the old one (they can "
                     "vanish near the screen's edge or at a distance): " + ", ".join(grown)
                     + f". To have it updated, {todo}")
    gone = [n for n, b in was.items() if b is not None and state and n not in state]
    if gone:
        lines.append(f"{why}, so any graph object that draws these meshes still has their nodes, for meshes "
                     "the model no longer has: " + ", ".join(gone) + f". To have the nodes removed, {todo}")
    tex = []
    for n in now:
        if n in new:
            continue
        o, sl = _mesh_material(n)
        if o is None:
            o = bpy.data.objects.get(f"{n}_LOD0")
        if o is None:
            continue
        files, _p = material_textures(o, sl)
        if files:
            tex.append(f"{n}: " + ", ".join(os.path.basename(f) for f, _r in files))
    if tex:
        lines.append(f"{why}, so these textures won't be used (the game keeps the ones "
                     "its graph object names): " + "; ".join(tex) + f". To have them used, {todo}")
    return lines


def _bounds_moved(was, now):
    """Did a mesh's bounds grow or move enough for a graph object's copy of them to matter?
    (Shrinking a little or moving a vertex doesn't: over 2% of its size, or 1 mm, does.)"""
    if not was or not now:
        return False
    tol = max(0.001, 0.02 * float(was.get("sphere") or 0.0))
    return any(abs(a - b) > tol for k in ("min", "max") for a, b in zip(was[k], now[k]))


def on_asset_loaded(context):
    """A model was loaded. Linked graphs that name it stay linked (an export's _MOD copy of the model
    is the same model); for another model, the graphs picked for it before are linked again."""
    from . import features
    if not features.on("graph"):
        return
    try:
        sw = context.scene.SWOMT
        gs = _gs(context)
    except Exception:                          # noqa: BLE001
        return
    path = sw.AssetPath
    if not path or not os.path.isfile(path):
        return
    stem = MG.model_stem(path)
    had = [l.path for l in gs.links]
    if gs.model != stem:
        for i in reversed(range(len(gs.links))):
            if not names_model(gs.links[i].path, stem):
                gs.links.remove(i)
        gs.model = stem
    if not len(gs.links):
        off = remembered_off(stem)
        _restoring[0] = True
        try:
            for p in remembered(stem, picked_only=True):
                link = link_graph(context, p)
                if link.enabled and _key(p) in off:
                    link.enabled = False
        finally:
            _restoring[0] = False
    if [l.path for l in gs.links] != had:      # (a new set of links: the first one is active)
        gs.link_index = 0 if len(gs.links) else -1
    else:
        gs.link_index = min(max(gs.link_index, 0), len(gs.links) - 1)
    refresh(context)




def has_links(context):
    gs = getattr(context.scene, "amt_graph", None)
    return bool(gs and any(l.enabled for l in gs.links))


# ---- the panel's lists ----------------------------------------------------------------------------------
def refresh(context):
    """Refills the node list, the active node's fields and pins, and the settings."""
    global _filling
    _hist_base(context)
    load_shaders()
    gs = _gs(context)
    gf = active_graph(context)
    _filling = True
    try:
        keep = gs.nodes[gs.node_index].node_id if 0 <= gs.node_index < len(gs.nodes) else None
        gs.nodes.clear()
        gs.look.clear()
        gs.files.clear()
        gs.fields.clear()
        gs.pins.clear()
        gs.settings.clear()
        _mesh_counts.clear()
        if gf is None:
            gs.node_index = -1
            return
        a = _asset()
        stems = set()
        if a is not None:
            stems.add(MG.model_stem(context.scene.SWOMT.AssetPath))
        for nid in gf.ids():
            it = gs.nodes.add()
            it.node_id = nid
            it.label = gf.label(nid)
            it.is_mesh = gf.is_mesh(nid)
        for nid in gf.nodes_for_model(stems):
            nm = (MG._sval(gf.node(nid).get("MeshName")) or "").lower()
            _mesh_counts[nm] = _mesh_counts.get(nm, 0) + 1
        idx = next((i for i, it in enumerate(gs.nodes) if it.node_id == keep), None)
        if idx is None:
            idx = next((i for i, it in enumerate(gs.nodes) if it.is_mesh), 0 if len(gs.nodes) else -1)
        gs.node_index = idx
        for name, text, kind in gf.settings():
            it = gs.settings.add()
            it.name, it.kind = name, kind
            it.value = text
        _fill_node(gs, gf)
        _fill_look(gs, gf, stems)
        _fill_files(gs, gf)
    finally:
        _filling = False
    _tell_items(context)


def _fill_look(gs, gf, stems=()):
    """The Look box: every mesh node's constant shader values, by the shader's names."""
    gs.look.clear()
    try:
        nodes = gf.nodes_for_model(stems) if stems else []
        for nid in nodes or gf.mesh_nodes():
            mesh = MG._sval(gf.node(nid).get("MeshName")) or f"node {nid}"
            for pin, label, text, _vt, _cid, default, shader in MG.look_pins(gf, nid):
                it = gs.look.add()
                it.name, it.mesh, it.node_id, it.pin, it.default = label, mesh, nid, pin, default or ""
                it.shader = shader
                it.value = text
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] graph objects: look values: {e}")


def _fill_node(gs, gf):
    gs.fields.clear()
    gs.pins.clear()
    if not (0 <= gs.node_index < len(gs.nodes)):
        return
    nid = gs.nodes[gs.node_index].node_id
    for name, text, kind in gf.fields(nid):
        it = gs.fields.add()
        it.name, it.kind, it.node_id = name, kind, nid
        it.value = text
    for pin, pname, src, sp, slabel, text, vt, kind in gf.pins(nid):
        it = gs.pins.add()
        it.name, it.pin, it.node_id, it.source, it.source_label = pname, pin, nid, src, slabel
        it.value_type, it.kind = vt, kind
        it.value = text


def _apply(context, item, target):
    """An edited row: write it into the graph (or put the old text back and say why)."""
    global _filling
    if _filling:
        return
    gs = _gs(context)
    gf = active_graph(context)
    if gf is None:
        return
    try:
        if target == "setting":
            gf.set_setting(item.name, item.value)
        elif target == "pin":
            gf.set_constant(item.source, item.value)
        else:
            gf.set_field(item.node_id, item.name, item.value)
        gs.message = ""
    except ValueError as e:
        gs.message = f"{item.name}: {e}"
    # show what is stored now (normalised numbers, or the old value after an error)
    _filling = True
    try:
        if target == "setting":
            item.value = dict((n, t) for n, t, k in gf.settings()).get(item.name, item.value)
        elif target == "pin":
            item.value = MG.value_text(gf.node(item.source).get("value"))
        else:
            item.value = MG.value_text(gf.node(item.node_id).get(item.name))
            if 0 <= gs.node_index < len(gs.nodes):
                gs.nodes[gs.node_index].label = gf.label(item.node_id)
    finally:
        _filling = False


@_edits
def _on_field(self, context):
    _apply(context, self, "field")


@_edits
def _on_pin(self, context):
    _apply(context, self, "pin")


@_edits
def _on_setting(self, context):
    _apply(context, self, "setting")


def _on_link_index(self, context):
    if not _filling:
        refresh(context)


def _tell_items(context):
    """The Items section follows the loaded graph object: told whenever it may have changed."""
    try:
        from . import item_ui
        item_ui.follow_graph(context)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] items not told of the graph object: {e}")


def _on_node_index(self, context):
    global _filling
    if _filling:
        return
    gf = active_graph(context)
    if gf is not None:
        _filling = True
        try:
            _fill_node(_gs(context), gf)
        finally:
            _filling = False


# ---- properties ----------------------------------------------------------------------------------------------
class AMTGraphLink(bpy.types.PropertyGroup):
    path: bpy.props.StringProperty(name="Graph Object", subtype="FILE_PATH")
    enabled: bpy.props.BoolProperty(name="Update on Export", default=True, update=_on_enabled,
                                    description="Keep this graph in step with the model when exporting")
    status: bpy.props.StringProperty()
    stands_for: bpy.props.StringProperty(
        description="For a graph that draws another model: the one of its models (file name without "
                    ".mmb) that the loaded model takes the place of on Save")


class AMTGraphNode(bpy.types.PropertyGroup):
    node_id: bpy.props.IntProperty()
    label: bpy.props.StringProperty()
    is_mesh: bpy.props.BoolProperty()


class AMTGraphField(bpy.types.PropertyGroup):
    value: bpy.props.StringProperty(update=_on_field)
    kind: bpy.props.StringProperty()
    node_id: bpy.props.IntProperty()


class AMTGraphSetting(bpy.types.PropertyGroup):
    value: bpy.props.StringProperty(update=_on_setting)
    kind: bpy.props.StringProperty()


class AMTGraphPin(bpy.types.PropertyGroup):
    value: bpy.props.StringProperty(update=_on_pin)
    kind: bpy.props.StringProperty()
    node_id: bpy.props.IntProperty()
    pin: bpy.props.IntProperty()
    source: bpy.props.IntProperty()
    source_label: bpy.props.StringProperty()
    value_type: bpy.props.StringProperty()


@_edits
def _on_look(self, context):
    """A look value edited in the panel: into the loaded graph (written by Save)."""
    global _filling
    if _filling:
        return
    gs = _gs(context)
    gf = active_graph(context)
    if gf is None:
        return
    try:
        MG.set_look_value(gf, self.node_id, self.pin, self.value)
        gs.message = ""
    except ValueError as e:
        gs.message = f"{self.name}: {e}"
    _filling = True
    try:
        now = {p[0]: p[2] for p in MG.look_pins(gf, self.node_id)}
        if self.pin in now:
            self.value = now[self.pin]
    finally:
        _filling = False


class AMTGraphLook(bpy.types.PropertyGroup):
    value: bpy.props.StringProperty(update=_on_look, description="This value in the loaded graph object. Save writes it")
    mesh: bpy.props.StringProperty()
    node_id: bpy.props.IntProperty()
    pin: bpy.props.IntProperty()
    default: bpy.props.StringProperty()
    shader: bpy.props.StringProperty()


@_edits
def _on_file(self, context):
    """A Cloth / Reflex / Skeleton file edited in the panel: into the loaded graph (Save writes it)."""
    global _filling
    if _filling:
        return
    gs = _gs(context)
    gf = active_graph(context)
    if gf is None:
        return
    path = self.path.strip().replace("\\", "/")
    want = MG.COMPANIONS[gf.type(self.node_id)][2] if gf.type(self.node_id) in MG.COMPANIONS else ""
    if gf.readonly:
        gs.message = f"{os.path.basename(gf.path)} can't be changed: {gf.readonly}"
    elif not path.lower().endswith(want):
        gs.message = f"{MG.COMPANION_LABEL.get(self.kind, self.kind)}: the file has to be a {want} (a game path, e.g. blue/baked/...)"
    else:
        try:
            gp = MG.game_path(path) if os.path.isabs(path) else None     # (a file picked on disk)
            MG.set_companion(gf, self.node_id, gp or path)
            gs.message = ""
        except Exception as e:                 # noqa: BLE001
            gs.message = str(e)
    _filling = True
    try:
        now = {c[0]: c[3] for c in MG.companions(gf)}
        if self.node_id in now:
            self.path = now[self.node_id]
    finally:
        _filling = False


def _fill_files(gs, gf):
    """The 'Cloth, physics and skeleton' box: the files the graph's Cloth, Reflex and Skeleton nodes name."""
    global _filling
    was = _filling
    _filling = True
    try:
        gs.files.clear()
        if gf is None:
            return
        for nid, kind, _field, path, _an in MG.companions(gf):
            it = gs.files.add()
            it.node_id, it.kind = nid, kind
            it.path = path
    finally:
        _filling = was


def model_companion(context, kind):
    """The loaded model's own file of this kind, as a game path (and whether it is on disk):
    its .mcloth / .mreflex beside it, or the model itself for the skeleton. -> (path or None, bool)"""
    path = bpy.path.abspath(context.scene.SWOMT.AssetPath or "")
    if not path:
        return None, False
    stem = os.path.splitext(os.path.basename(path))[0]
    here = os.path.dirname(path)
    if kind == "skeleton":
        names = [os.path.basename(path)]
    elif kind == "cloth":
        names = [stem + ".mcloth"]
    else:
        names = [stem + ".mreflex", stem + "_reflex.mreflex"]
    try:
        on_disk = {f.lower(): f for f in os.listdir(here)}
    except OSError:
        on_disk = {}
    name = next((on_disk[n.lower()] for n in names if n.lower() in on_disk), None)
    rel = MG.game_path(os.path.join(here, name or names[0]))
    return rel, name is not None


class AMTGraphFile(bpy.types.PropertyGroup):
    path: bpy.props.StringProperty(update=_on_file, description="The file this node names, as the game loads it (blue/baked/...). Save writes it")
    node_id: bpy.props.IntProperty()
    kind: bpy.props.StringProperty()


class AMTGraphFound(bpy.types.PropertyGroup):
    path: bpy.props.StringProperty()
    folder: bpy.props.StringProperty()
    for_model: bpy.props.BoolProperty()


_juice = {"path": None, "doc": None}          # (the loaded juice: its file and its tokens)


def _on_juice_value(self, context):
    """A juice value edited in the panel: into the loaded juice (or put back, saying why)."""
    if _filling or _juice["doc"] is None:
        return
    j = _juice["doc"]
    new = ("TRUE" if self.flag else "FALSE") if self.kind == "bool" else self.value
    try:
        j.set(self.idx, new)
        _gs(context).juice_dirty = True
        _gs(context).juice_note = ""
    except Exception as e:                     # noqa: BLE001
        _gs(context).juice_note = f"{self.key}: {e}"
        _refill_juice(context)


class AMTJuiceField(bpy.types.PropertyGroup):
    idx: bpy.props.IntProperty()
    path: bpy.props.StringProperty()
    key: bpy.props.StringProperty()
    kind: bpy.props.StringProperty()
    value: bpy.props.StringProperty(update=_on_juice_value)
    flag: bpy.props.BoolProperty(update=_on_juice_value)


class AMTGraphSettings(bpy.types.PropertyGroup):
    links: bpy.props.CollectionProperty(type=AMTGraphLink)
    rev: bpy.props.IntProperty(default=0, description="Edit number of the graph objects in memory (for undo)")
    link_index: bpy.props.IntProperty(default=-1, update=_on_link_index)
    model: bpy.props.StringProperty(description="The model the linked graphs are for")
    nodes: bpy.props.CollectionProperty(type=AMTGraphNode)
    node_index: bpy.props.IntProperty(default=-1, update=_on_node_index)
    fields: bpy.props.CollectionProperty(type=AMTGraphField)
    pins: bpy.props.CollectionProperty(type=AMTGraphPin)
    settings: bpy.props.CollectionProperty(type=AMTGraphSetting)
    message: bpy.props.StringProperty()
    found: bpy.props.CollectionProperty(type=AMTGraphFound)
    found_index: bpy.props.IntProperty(default=-1)
    found_root: bpy.props.StringProperty()
    found_note: bpy.props.StringProperty()
    browse_folder: bpy.props.StringProperty(name="Look in", description="Folder the browser looks in (empty: the game folder the model sits in)")
    browse_all: bpy.props.BoolProperty(name="All graphs", default=False,
                                       description="List every graph object under the folder, not only the ones that name the loaded model")
    browser_open: bpy.props.BoolProperty(default=False)
    look: bpy.props.CollectionProperty(type=AMTGraphLook)
    models_open: bpy.props.BoolProperty(default=True, description="The model files the loaded graph object draws: add one, or take one out")
    files: bpy.props.CollectionProperty(type=AMTGraphFile)
    files_open: bpy.props.BoolProperty(default=False, description="The cloth, dangle-physics and skeleton files the loaded graph object names")
    juice_open: bpy.props.BoolProperty(default=False, description="The graph object's .juice: its physics files and flags")
    juice_fields: bpy.props.CollectionProperty(type=AMTJuiceField)
    juice_file: bpy.props.StringProperty()
    juice_dirty: bpy.props.BoolProperty()
    juice_note: bpy.props.StringProperty()
    follow_cloth: bpy.props.BoolProperty(
        name="Cloth follows the model", default=True,
        description="On Save, when the model's file name changed (or this model takes another's place in the graph), "
                    "point the graph's Cloth node at this model's .mcloth")
    follow_reflex: bpy.props.BoolProperty(
        name="Dangle physics follows the model", default=True,
        description="On Save, when the model's file name changed (or this model takes another's place in the graph), "
                    "point the graph's Reflex node at this model's .mreflex")
    companion_need_file: bpy.props.BoolProperty(
        name="Only when the file is there", default=True,
        description="Point a Cloth or Reflex node at the model's file only if that file is beside the model on disk. "
                    "Off: point it at the name the file would have, there or not")
    look_open: bpy.props.BoolProperty(default=False, description="Each mesh's shader values in the loaded graph object: colour overlay, detail, fuzz...")
    more_open: bpy.props.BoolProperty(default=False, description="Find a graph by its model, shader names, and editing the graph by hand")
    settings_expanded: bpy.props.BoolProperty(default=False)
    nodes_expanded: bpy.props.BoolProperty(default=True)
    advanced: bpy.props.BoolProperty(default=False, description="Edit the graph by hand: its settings, nodes, pins and text")


# ---- lists -----------------------------------------------------------------------------------------------------------
class AMT_UL_graph_links(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "enabled", text="")
        gf = _cache.get(_key(item.path))
        name = os.path.basename(item.path) or "(no file)"
        if gf is not None and gf.dirty:
            name += "  *"
        row.label(text=name, icon="NODETREE" if not item.status.startswith(("read only", "can't", "not updated"))
                  else "ERROR")


class AMT_UL_graph_nodes(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=f"{item.node_id}  {item.label}", icon="MESH_DATA" if item.is_mesh else "NODE")

    def filter_items(self, context, data, propname):
        items = getattr(data, propname)
        flt = [self.bitflag_filter_item] * len(items)
        if self.filter_name:
            f = self.filter_name.lower()
            flt = [self.bitflag_filter_item if (f in it.label.lower() or f == str(it.node_id)) else 0 for it in items]
        return flt, []


# ---- operators ---------------------------------------------------------------------------------------------------------
class _GraphOp:
    @classmethod
    def poll(cls, context):
        return active_graph(context) is not None


class AMTGraphAdd(bpy.types.Operator):
    """Load the model's .mgraphobject file(s), binary or SJSON text, by picking them in a file
    browser. Loading reads them and writes nothing: Save (or an export) writes. Pick several for
    variants (a, b, _cin...)"""
    bl_idname = "amt.graph_add"
    bl_label = "Load .mgraphobject"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    directory: bpy.props.StringProperty(subtype="DIR_PATH")
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement)
    filter_glob: bpy.props.StringProperty(default="*.mgraphobject;*.mgraphobject.bak", options={'HIDDEN'})
    why: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        sw = context.scene.SWOMT
        stem = MG.model_stem(sw.AssetPath) if sw.AssetPath else ""
        start = _memory().get("last_dir") or (os.path.dirname(sw.AssetPath) if sw.AssetPath else "")
        if start and os.path.isdir(start):
            self.filepath = os.path.join(start, (stem + MG.GRAPH_EXT) if stem else "")
        if self.why:
            self.report({'INFO'}, self.why)
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        picked = []
        if self.files and self.directory:
            picked = [os.path.join(self.directory, f.name) for f in self.files if f.name]
        if not picked and self.filepath:
            picked = [self.filepath]
        picked = [p for p in picked if os.path.isfile(p) and MG.real_of_bak(p).lower().endswith(MG.GRAPH_EXT)]
        if not picked:
            self.report({'ERROR'}, "No .mgraphobject selected.")
            return {'CANCELLED'}
        sw = context.scene.SWOMT
        gs = _gs(context)
        stem = MG.model_stem(sw.AssetPath) if sw.AssetPath else ""
        if stem:
            gs.model = stem
        problems = []
        unload_all(context, keep=picked)
        for p in picked:
            _picked.add(_key(p))
            link = link_graph(context, p)
            name = os.path.basename(p)
            if link.status:
                problems.append(f"{name}: {link.status}")
            elif stem and not names_model(p, stem):
                try:
                    named = models_named(graph_file(p))
                except Exception:              # noqa: BLE001
                    named = []
                if not named:
                    problems.append(f"{name} has no mesh nodes: nothing in it to update")
                elif made_from_scratch():
                    problems.append(f"{name} showed {', '.join(named[:3])}: pointed at {stem}.mmb (a model made here)")
                else:
                    problems.append(f"{name} doesn't name {stem}.mmb (it names {', '.join(named[:3])})"
                                    ": linked for editing, but updates won't change it")
        _k, _o = _kept(context, stem)
        remember(stem, _k, last_dir=os.path.dirname(picked[0]), off=_o)
        refresh(context)
        msg = f"Loaded {len(picked)} graph object(s). Nothing is written until Save or an export."
        if problems:
            self.report({'WARNING'}, (" | ".join(problems) + " | " + msg)[:400])
        else:
            self.report({'INFO'}, msg)
        return {'FINISHED'}


# ---- finding graph objects: a browser over the game folders ---------------------------------------------------
_scan_cache = {}           # (path, mtime, size) -> lower-case bytes digest of the model names it holds


def mentions_model(data_lower, stem):
    """Whether (lower-case) graph bytes name '<stem>.mmb' as a whole file name: 'cat.mmb' is not a
    mention of 'at.mmb' (the name mustn't follow a letter or '_' - a path's '/', a quote or a binary
    string's length byte may come before it)."""
    import re
    pat = rb"(?<![a-z_])" + re.escape((stem.lower() + ".mmb").encode("utf-8", "ignore")) + rb"(?![a-z0-9_])"
    return re.search(pat, data_lower) is not None


def graph_names_model_fast(path, stem):
    """Whether a graph file mentions '<stem>.mmb' - a plain byte search (binary and text graphs both
    hold the model path as text), so thousands of files can be gone through quickly."""
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size, stem)
        hit = _scan_cache.get(key)
        if hit is None:
            with open(path, "rb") as fh:
                data = fh.read().lower()
            if len(_scan_cache) > 50000:       # (bounded: a long session's searches don't pile up)
                _scan_cache.clear()
            hit = _scan_cache[key] = mentions_model(data, stem)
        return hit
    except OSError:
        return False


def browse_root(context):
    """Where the browser looks: the folder the user set, else the game folder the model sits in
    (the one holding blue/, dlc1/...), else the model's own folder."""
    gs = _gs(context)
    if gs.browse_folder and os.path.isdir(bpy.path.abspath(gs.browse_folder)):
        return bpy.path.abspath(gs.browse_folder)
    src = context.scene.SWOMT.AssetPath
    if src:
        g = MG.game_path(src)
        ap = os.path.abspath(src).replace("\\", "/")
        if g and ap.lower().endswith(g.lower()):
            root = ap[:len(ap) - len(g)].rstrip("/")
            if os.path.isdir(root):
                return root
        return os.path.dirname(src)
    return ""


def scan_graphs(context):
    """Fills the browser's list from the files under the browse folder. -> (listed, looked at)."""
    gs = _gs(context)
    root = browse_root(context)
    src = context.scene.SWOMT.AssetPath
    stem = MG.strip_mod(MG.model_stem(src)) if src else ""
    gs.found.clear()
    gs.found_index = -1
    rows, seen = [], 0
    if root:
        for dp, dn, fn in os.walk(root):
            dn[:] = [d for d in dn if not d.startswith(".")]
            for f in fn:
                if not f.lower().endswith(MG.GRAPH_EXT):
                    continue
                seen += 1
                full = os.path.join(dp, f)
                match = bool(stem) and graph_names_model_fast(full, stem)
                if match or gs.browse_all or not stem:
                    rows.append((not match, f.lower(), full, match))
    rows.sort()
    for _nm, _f, full, match in rows[:5000]:
        it = gs.found.add()
        it.name = os.path.basename(full)
        it.path = full
        it.folder = os.path.relpath(os.path.dirname(full), root).replace("\\", "/")
        it.for_model = match
    gs.found_root = root
    gs.found_note = (f"{len(gs.found)} of {seen} graph object(s)" + (f" name {stem}.mmb" if stem and not gs.browse_all else " listed")
                     + (" (first 5000 shown)" if len(rows) > 5000 else "")) if root else "Import a model or choose a folder first"
    if len(gs.found):
        gs.found_index = 0
    return len(gs.found), seen


class AMT_UL_graph_found(bpy.types.UIList):
    bl_idname = "AMT_UL_graph_found"

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.label(text=item.name, icon="CHECKMARK" if item.for_model else "FILE")
        sub = row.row()
        sub.enabled = False
        sub.label(text=item.folder)


class AMTGraphScan(bpy.types.Operator):
    """Look through the game folder for graph objects: the ones that name the loaded model (or all of them)"""
    bl_idname = "amt.graph_scan"
    bl_label = "Find Graph Objects"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        n, seen = scan_graphs(context)
        gs = _gs(context)
        self.report({'INFO'} if n else {'WARNING'}, gs.found_note + (f" under {gs.found_root}" if gs.found_root else ""))
        return {'FINISHED'}


class AMTGraphBrowseFolder(bpy.types.Operator):
    """Choose the folder the browser looks in (the game folder holding blue/, dlc1/... is the default)"""
    bl_idname = "amt.graph_browse_folder"
    bl_label = "Folder to Look In"

    directory: bpy.props.StringProperty(subtype="DIR_PATH")

    def invoke(self, context, event):
        root = browse_root(context)
        if root:
            self.directory = root
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        _gs(context).browse_folder = self.directory
        scan_graphs(context)
        return {'FINISHED'}


class AMTGraphLoadFound(bpy.types.Operator):
    """Load the graph object selected in the browser. It is read, not written: Save (or an export) writes"""
    bl_idname = "amt.graph_load_found"
    bl_label = "Load Selected"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        gs = _gs(context)
        return 0 <= gs.found_index < len(gs.found)

    def execute(self, context):
        gs = _gs(context)
        it = gs.found[gs.found_index]
        if not os.path.isfile(it.path):
            self.report({'ERROR'}, f"{it.name} is no longer there")
            return {'CANCELLED'}
        sw = context.scene.SWOMT
        stem = MG.model_stem(sw.AssetPath) if sw.AssetPath else ""
        if stem:
            gs.model = stem
        unload_all(context, keep=[it.path])
        _picked.add(_key(it.path))
        link = link_graph(context, it.path)
        _k, _o = _kept(context, stem)
        remember(stem, _k, last_dir=os.path.dirname(it.path), off=_o)
        refresh(context)
        if link.status and link.status.startswith(("can't", "read only", "not")):
            self.report({'WARNING'}, f"{it.name}: {link.status}")
        else:
            self.report({'INFO'}, f"Loaded {it.name}. Nothing is written until Save or an export.")
        return {'FINISHED'}


class AMTGraphUnlink(bpy.types.Operator):
    """Stop updating this graph object (the file is left as it is)"""
    bl_idname = "amt.graph_unlink"
    bl_label = "Unlink Graph Object"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return active_link(context) is not None

    def execute(self, context):
        gs = _gs(context)
        gf = _cache.get(_key(gs.links[gs.link_index].path))
        if gf is not None and gf.dirty:
            self.report({'WARNING'}, "Its unsaved edits were dropped.")
        _cache.pop(_key(gs.links[gs.link_index].path), None)
        gs.links.remove(gs.link_index)
        gs.link_index = min(gs.link_index, len(gs.links) - 1)
        _remember_links(context)
        refresh(context)
        return {'FINISHED'}


class AMTGraphUseGame(bpy.types.Operator):
    """Link the graph object the game reads for this model: one in the game folder the model is in that draws it (an edited one first). A linked copy outside the game folder is switched off"""
    bl_idname = "amt.graph_use_game"
    bl_label = "Use the Game's Graph"
    bl_options = {'REGISTER', 'UNDO'}

    @_edits
    def execute(self, context):
        lines = game_links(context)
        if not lines:
            self.report({'INFO'}, "A graph the game reads is already linked")
            return {'FINISHED'}
        _say(lines)
        found = any("linked and updated" in ln for ln in lines)
        self.report({'INFO'} if found else {'WARNING'},
                    lines[-1].replace(" and updated", "") if found else
                    "No graph in the game folder draws this model. Load the one the game uses for the item, or use Copy into Game Folder")
        return {'FINISHED'}


class AMTGraphCopyIntoGame(bpy.types.Operator):
    """Copy this graph object into the game folder the model is in, at the game's own path for it (blue/graph objects/...), and update that copy from now on. A file already there is kept as .bak"""
    bl_idname = "amt.graph_copy_into_game"
    bl_label = "Copy into Game Folder"

    index: bpy.props.IntProperty()

    def execute(self, context):
        gs = _gs(context)
        if not (0 <= self.index < len(gs.links)):
            return {'CANCELLED'}
        try:
            dest = copy_into_game(context, gs.links[self.index])
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, f"Not copied: {e}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Copied into the game folder: {dest}")
        return {'FINISHED'}


class AMTGraphStandIn(bpy.types.Operator):
    """Have this graph object draw the loaded model in place of this one of its models: on Save, that model's mesh nodes are pointed at the loaded model (nodes for its meshes added, nodes for meshes it doesn't have removed). The graph's other models are left as they are"""
    bl_idname = "amt.graph_stand_in"
    bl_label = "Use This Graph for the Loaded Model"
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty()
    model: bpy.props.StringProperty()

    @_edits
    def execute(self, context):
        gs = _gs(context)
        if not (0 <= self.index < len(gs.links)):
            return {'CANCELLED'}
        link = gs.links[self.index]
        link.stands_for = self.model.lower()
        if self.model:
            link.enabled = True
            self.report({'INFO'}, f"On Save, {os.path.basename(link.path)} will draw the loaded model in place of '{self.model}'")
        return {'FINISHED'}


class AMTGraphFileUse(_GraphOp, bpy.types.Operator):
    """Point this node at the loaded model's own file: its .mcloth or .mreflex beside it, or the model itself for the skeleton. Save writes it"""
    bl_idname = "amt.graph_file_use"
    bl_label = "Use the Loaded Model's File"
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty()

    @_edits
    def execute(self, context):
        gs = _gs(context)
        if not (0 <= self.index < len(gs.files)):
            return {'CANCELLED'}
        it = gs.files[self.index]
        rel, there = model_companion(context, it.kind)
        if not rel:
            self.report({'ERROR'}, "The loaded model isn't in a game folder (blue/...), so its file has no game path.")
            return {'CANCELLED'}
        if not there and gs.companion_need_file:
            self.report({'ERROR'}, f"The model has no {os.path.basename(rel)} beside it. (Untick 'Only when the file is there' to name it anyway.)")
            return {'CANCELLED'}
        it.path = rel
        return {'FINISHED'}


class AMTGraphReload(_GraphOp, bpy.types.Operator):
    """Read the graph object from its file again (drops unsaved edits)"""
    bl_idname = "amt.graph_reload"
    bl_label = "Reload"
    bl_options = {'REGISTER', 'UNDO'}

    @_edits
    def execute(self, context):
        link = active_link(context)
        try:
            gf = graph_file(link.path, reload=True)
            link.status = _status(gf)
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        refresh(context)
        return {'FINISHED'}


class SaveAsMod:
    """A Save as for a file the game finds by its folder and name: the file browser opens where the
    file usually is, under its own name, with '_MOD' at the end when that is ticked (as the export's
    'Write new files as _MOD' is set). The folder and the name can be changed there. An operator that
    uses this gives `usual(context)`, the open file's path, and `ending`."""
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    check_existing: bpy.props.BoolProperty(default=True, options={'HIDDEN'})
    mod: bpy.props.BoolProperty(name="_MOD at the end of the name", default=True,
                                description="Name the saved file <name>_MOD, and leave the file that is open as it is")
    ending = ""

    def invoke(self, context, event):
        self.mod = bool(context.scene.SWOMT.keep_original_names)
        self.filepath = MG.mod_path(self.usual(context), self.mod)
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def check(self, context):                  # (ticking _MOD in the file browser renames the file there)
        want = MG.mod_path(self.filepath, self.mod) if os.path.basename(self.filepath) else self.filepath
        if want != self.filepath:
            self.filepath = want
            return True
        return False

    def draw(self, context):
        self.layout.prop(self, "mod")
        self.layout.label(text="Opens where the file usually is.")

    def chosen(self):
        """The file to write, with its ending; None when no name was given."""
        path = bpy.path.abspath(self.filepath)
        if not os.path.basename(path) or os.path.isdir(path):
            return None
        return path if path.lower().endswith(self.ending) else path + self.ending


def moved_note(src, dest):
    """What to tell someone who saved a file the game finds by its path somewhere else: '' when the
    game would find the copy as it found the original (a _MOD at the end of the name aside)."""
    if MG.same_game_file(src, dest) is False:
        return f". The game loads this file as {MG.game_path(MG.mod_path(src, False))}: keep that folder and name where your mod's files go"
    return ""


class AMTGraphSaveAs(_GraphOp, SaveAsMod, bpy.types.Operator):
    """Write the loaded graph object, with its changes, to a file you choose, and go on working on
    that copy. The one that was loaded is left as it is"""
    bl_idname = "amt.graph_save_as"
    bl_label = "Save Graph Object As"
    bl_options = {'REGISTER', 'UNDO'}
    filter_glob: bpy.props.StringProperty(default="*.mgraphobject", options={'HIDDEN'})
    ending = MG.GRAPH_EXT

    def usual(self, context):
        return MG.real_of_bak(bpy.path.abspath(active_link(context).path))

    def execute(self, context):
        link = active_link(context)
        gf = active_graph(context)
        dest = self.chosen()
        if not dest:
            self.report({'ERROR'}, "Give the file a name")
            return {'CANCELLED'}
        src = bpy.path.abspath(link.path)
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            out = gf.save(path=dest, overwrite=True)
        except (OSError, ValueError) as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        _saved(link, gf, out)
        link.status = "saved"
        _remember_links(context)
        refresh(context)
        note = moved_note(src, out)
        _say([f"Saved as {out}"])
        self.report({'WARNING'} if note else {'INFO'}, f"{os.path.basename(out)} saved" + note)
        return {'FINISHED'}


class AMTGraphSave(_GraphOp, bpy.types.Operator):
    """Write the graph as a .mgraphobject holding SJSON text: over a text graph, else a _MOD copy
    next to the binary one (or in its place with 'Overwrite existing file', a .bak kept)"""
    bl_idname = "amt.graph_save"
    bl_label = "Save SJSON"

    def execute(self, context):
        link = active_link(context)
        gf = active_graph(context)
        try:
            out = gf.save(overwrite=context.scene.SWOMT.overwrite_existing)
        except ValueError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        _saved(link, gf, out)
        link.status = "saved"
        _remember_links(context)
        warns = [m for lvl, m in gf.check() if lvl == "warn"]
        _say([f"Saved {os.path.basename(out)}"] + [f"warning: {w}" for w in warns[:6]])
        refresh(context)
        self.report({'INFO'}, f"Saved {os.path.basename(out)}" + (f" ({len(warns)} warning(s))" if warns else ""))
        return {'FINISHED'}


class AMTGraphCheck(_GraphOp, bpy.types.Operator):
    """Check the graph for anything that would break it, or that the game's own graphs never do"""
    bl_idname = "amt.graph_check"
    bl_label = "Check Graph"

    def execute(self, context):
        res = active_graph(context).check()
        _say([f"{lvl}: {m}" for lvl, m in res] or ["No problems found."])
        errs = sum(1 for lvl, _m in res if lvl == "error")
        self.report({'ERROR'} if errs else {'INFO'}, f"{errs} error(s), {len(res) - errs} warning(s)")
        return {'FINISHED'}


def made_from_scratch(path=None):
    """Whether the loaded model was built by this tool from the scene (every mesh with geometry is
    one it made) rather than being a game model. Only then is a graph that shows another model
    pointed at this one."""
    try:
        from . import scene_sync
        a = _asset()
        if a is None:
            return False
        made = scene_sync.created_meshes(a)
        live = [m.name for m in a.meshes if not (m.zeroed_out_in_session or m.zeroed_out_in_mmb)]
        return bool(made) and bool(live) and all(n in made for n in live)
    except Exception:                          # noqa: BLE001
        return False


def update_now(context, report=None):
    """Updates every enabled linked graph from the model file as it is now (compared with the
    original it was made from) and writes them. -> lines, or None when no model is loaded."""
    path = context.scene.SWOMT.AssetPath
    if not path or not os.path.isfile(path):
        return None
    stem, ext = os.path.splitext(path)
    base = os.path.join(os.path.dirname(path), MG.strip_mod(os.path.basename(stem)) + ext)
    was_path = base if os.path.isfile(base) else path
    was = model_state(was_path)
    return update_linked(context, was_path, was, path, report=report)


class AMTGraphSync(_GraphOp, bpy.types.Operator):
    """Save the loaded graph object(s): with a model loaded, each ticked graph object is first brought
    in step with the model's file (model and mesh names, bounds, nodes for added and removed meshes,
    textures from the materials), then written with the changes made here. The replaced file is kept
    as .bak. (An export does this by itself)"""
    bl_idname = "amt.graph_sync"
    bl_label = "Save Graph Object"

    def execute(self, context):
        try:
            lines = update_now(context, report=self.report)
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, f"Couldn't read the model: {e}")
            return {'CANCELLED'}
        link = active_link(context)
        gf = active_graph(context)
        if gf is not None and gf.dirty:        # (no model loaded, or a graph object that isn't ticked: its own changes)
            try:
                out = gf.save(overwrite=context.scene.SWOMT.overwrite_existing)
            except ValueError as e:
                self.report({'ERROR'}, str(e))
                return {'CANCELLED'}
            _saved(link, gf, out)
            link.status = "saved"
            _remember_links(context)
            _say([f"Saved {os.path.basename(out)}"])
            refresh(context)
            if not lines:
                self.report({'INFO'}, f"Saved {os.path.basename(out)}")
        elif not lines:
            self.report({'INFO'}, "Nothing to save: the graph object is as its file has it")
        return {'FINISHED'}


class AMTGraphNodeDuplicate(_GraphOp, bpy.types.Operator):
    """Copy the selected node (with copies of the constants feeding it)"""
    bl_idname = "amt.graph_node_duplicate"
    bl_label = "Duplicate Node"
    bl_options = {'REGISTER', 'UNDO'}

    @_edits
    def execute(self, context):
        gs = _gs(context)
        gf = active_graph(context)
        if not (0 <= gs.node_index < len(gs.nodes)):
            return {'CANCELLED'}
        old = gs.nodes[gs.node_index].node_id
        try:
            new = gf.duplicate(old)
        except ValueError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        refresh(context)
        _select(gs, new)
        _say([f"Node {new}: copy of node {old}"])
        return {'FINISHED'}


class AMTGraphNodeRemove(_GraphOp, bpy.types.Operator):
    """Remove the selected node, its connections, and constants only it used"""
    bl_idname = "amt.graph_node_remove"
    bl_label = "Remove Node"
    bl_options = {'REGISTER', 'UNDO'}

    @_edits
    def execute(self, context):
        gs = _gs(context)
        gf = active_graph(context)
        if not (0 <= gs.node_index < len(gs.nodes)):
            return {'CANCELLED'}
        nid = gs.nodes[gs.node_index].node_id
        try:
            gone = gf.remove(nid)
        except ValueError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        _say([f"Removed node {nid}" + (f" and constant(s) {gone[1:]}" if len(gone) > 1 else "")])
        refresh(context)
        return {'FINISHED'}


_model_rows = {}


def model_rows(context, gf):
    """The model files this graph names: [(path as written, mesh nodes, other nodes, is the loaded
    model)], the loaded model first, then those it draws, then those it only names."""
    stems = {MG.model_stem(context.scene.SWOMT.AssetPath)} if _asset() is not None else set()
    # (the panel asks on every redraw: the graph's nodes are gone through once per state of the graph)
    d = gf.doc
    key = (id(d), d.__dict__.get("_gen", 0), d.__dict__.get("_fgen", 0), len(d._nodes_list()), tuple(sorted(stems)))
    if _model_rows.get("key") == key:
        return _model_rows["rows"]
    rows = []
    for _k, d in MG.models_named(gf).items():
        rows.append((d["path"], len(d["mesh"]), len(d["other"]), MG.model_stem(d["path"]) in stems))
    rows.sort(key=lambda r: (not r[3], r[1] == 0, os.path.basename(r[0]).lower()))
    _model_rows.update(key=key, rows=rows)
    return rows


class AMTGraphModelAdd(_GraphOp, bpy.types.Operator):
    """Have this graph object draw another model too: pick its .mmb (inside the game folder). Each of
    its meshes gets a mesh node, copied from one the graph already has, so it starts with that node's
    shader, textures and skeleton. Save or an export writes the file"""
    bl_idname = "amt.graph_model_add"
    bl_label = "Add Model to Graph"
    bl_options = {'REGISTER', 'UNDO'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default="*.mmb;*.mmb.bak", options={'HIDDEN'})

    def invoke(self, context, event):
        if not self.filepath:
            try:
                self.filepath = os.path.dirname(bpy.path.abspath(context.scene.SWOMT.AssetPath)) + os.sep
            except Exception:                  # noqa: BLE001
                pass
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    @_edits
    def execute(self, context):
        gf = active_graph(context)
        path = bpy.path.abspath(self.filepath)
        if not os.path.isfile(path):
            self.report({'ERROR'}, "Pick a .mmb file")
            return {'CANCELLED'}
        rel = MG.game_path(path)
        if not rel:
            self.report({'ERROR'}, f"{os.path.basename(path)} isn't inside a game folder (blue, dlc1, snowdrop...): the game "
                                   "finds a model by its path from there, so put it there first")
            return {'CANCELLED'}
        try:
            meshes = model_state(path)
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, f"{os.path.basename(path)} can't be read: {e}"[:300])
            return {'CANCELLED'}
        stems = {MG.model_stem(context.scene.SWOMT.AssetPath)} if _asset() is not None else set()
        try:
            new, lines = MG.add_model(gf, rel, meshes, prefer_stems=stems)
        except ValueError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        if not new:
            self.report({'WARNING'}, lines[0] if lines else "Nothing added")
            return {'CANCELLED'}
        _say(lines)
        refresh(context)
        self.report({'INFO'}, lines[0])
        return {'FINISHED'}


class AMTGraphModelRemove(_GraphOp, bpy.types.Operator):
    """Take this model out of the graph object: its mesh nodes, the nodes that name it, and the nodes
    that feed only those. Anything another model or node still uses is kept. Update or an export
    writes the file"""
    bl_idname = "amt.graph_model_remove"
    bl_label = "Remove Model from Graph"
    bl_options = {'REGISTER', 'UNDO'}
    model: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=460)

    def draw(self, context):
        gf = active_graph(context)
        ids, kept = MG.plan_remove_model(gf, self.model)
        lay = self.layout
        lay.label(text=os.path.basename(self.model), icon="MESH_DATA")
        n_mesh = sum(1 for i in ids if gf.is_mesh(i))
        lay.label(text=f"Removes {n_mesh} mesh node(s) and {len(ids) - n_mesh} node(s) only they use.")
        if kept:
            lay.label(text=f"Keeps {len(kept)} node(s) that something else still uses:", icon="INFO")
            for _i, why in kept[:4]:
                lay.label(text=why[:90])
        if not ids:
            lay.label(text="Nothing can be removed: other nodes depend on everything that names it.", icon="ERROR")

    @_edits
    def execute(self, context):
        gf = active_graph(context)
        try:
            removed, kept = MG.remove_model(gf, self.model)
        except ValueError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        name = os.path.basename(self.model)
        if not removed:
            self.report({'WARNING'}, f"{name}: nothing removed - other nodes depend on everything that names it")
            return {'CANCELLED'}
        lines = [f"Removed {name} from the graph: {len(removed)} node(s)"]
        lines += [f"kept node {i}: {why}" for i, why in kept[:6]]
        _say(lines)
        refresh(context)
        self.report({'INFO'}, lines[0] + (f"; {len(kept)} kept (still used)" if kept else ""))
        return {'FINISHED'}


def draw_models(lay, context, gf):
    """The Models box of the Graph object section: the model files the graph draws, a button to add
    one and a button on each to take it out. (The loaded model's own mesh nodes follow the scene.)"""
    gs = _gs(context)
    bx = lay.box()
    rows = model_rows(context, gf) if gf is not None else []
    r = bx.row()
    r.prop(gs, "models_open", text="", icon='TRIA_DOWN' if gs.models_open else 'TRIA_RIGHT', emboss=False)
    r.label(text="Models in this graph (%d)" % len(rows), icon="MESH_DATA")
    if not gs.models_open:
        return
    if gf is None:
        bx.label(text="Load a graph object to add or remove its models.", icon="INFO")
        return
    link = active_link(context)
    if link is not None and len(gs.links) > 1:  # (several graphs loaded: which one this box changes)
        bx.label(text="Of " + os.path.basename(link.path)[-46:], icon="NODETREE")
    if link is not None and not link.enabled:
        bx.label(text="This graph isn't ticked: Save and exports won't write it.", icon="ERROR")
    for path, n_mesh, n_other, mine in rows:
        r = bx.row(align=True)
        r.label(text=os.path.basename(path)[-44:], icon="CHECKMARK" if mine else "DOT")
        rr = r.row(align=True)
        rr.alignment = 'RIGHT'
        what = ("%d mesh node%s" % (n_mesh, "" if n_mesh == 1 else "s")) if n_mesh else "named by %d node%s" % (n_other, "" if n_other == 1 else "s")
        rr.label(text=("loaded model, " if mine else "") + what)
        if mine:
            r.label(text="", icon="BLANK1")    # (its nodes follow the scene: nothing to remove here)
        else:
            r.operator("amt.graph_model_remove", text="", icon="X").model = path
    if not rows:
        bx.label(text="This graph draws no model yet.", icon="INFO")
    bx.operator("amt.graph_model_add", text="Add model...", icon="ADD")
    if gf.dirty:
        bx.label(text="Changed: Save writes it to the file.", icon="INFO")


def _select(gs, nid):
    for i, it in enumerate(gs.nodes):
        if it.node_id == nid:
            gs.node_index = i
            return True
    return False


class AMTGraphNodeSelect(_GraphOp, bpy.types.Operator):
    """Select this node in the list"""
    bl_idname = "amt.graph_node_select"
    bl_label = "Go to Node"
    bl_options = {'REGISTER', 'UNDO'}

    node_id: bpy.props.IntProperty()

    def execute(self, context):
        if not _select(_gs(context), self.node_id):
            self.report({'WARNING'}, f"Node {self.node_id} is not in this graph's top level.")
        return {'FINISHED'}


class AMTGraphUnwire(_GraphOp, bpy.types.Operator):
    """Disconnect this pin (a constant left feeding nothing is removed)"""
    bl_idname = "amt.graph_unwire"
    bl_label = "Disconnect Pin"
    bl_options = {'REGISTER', 'UNDO'}

    node_id: bpy.props.IntProperty()
    pin: bpy.props.IntProperty()

    @_edits
    def execute(self, context):
        try:
            active_graph(context).unwire(self.node_id, self.pin)
        except ValueError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        _say([f"Node {self.node_id}: pin {self.pin} disconnected"])
        refresh(context)
        return {'FINISHED'}


class AMTGraphLookSave(_GraphOp, bpy.types.Operator):
    """Keep this mesh's values as the defaults for its shader: every mesh with this shader gets them when it first takes your texture, and from its Defaults button"""
    bl_idname = "amt.graph_look_save"
    bl_label = "Save For Shader"

    node_id: bpy.props.IntProperty()
    forget: bpy.props.BoolProperty(default=False)

    def execute(self, context):
        pins = MG.look_pins(active_graph(context), self.node_id)
        if not pins:
            self.report({'ERROR'}, "This mesh's shader wasn't found.")
            return {'CANCELLED'}
        shader = pins[0][6]
        if self.forget:
            save_shader_look(shader, None)
            _say([f"{shader}: saved look forgotten"])
        else:
            save_shader_look(shader, {label: text for _p, label, text, *_r in pins})
            _say([f"{shader}: these {len(pins)} values are now its defaults"])
        return {'FINISHED'}


class AMTGraphLookDefaults(_GraphOp, bpy.types.Operator):
    """Set this mesh's look to the defaults: what you saved for its shader, or else no colour overlay, no detail, no fuzz. Save writes it"""
    bl_idname = "amt.graph_look_defaults"
    bl_label = "Shader Defaults"
    bl_options = {'REGISTER', 'UNDO'}

    node_id: bpy.props.IntProperty()

    @_edits
    def execute(self, context):
        lines = MG.look_defaults(active_graph(context), [self.node_id])
        _say(lines or [f"Node {self.node_id}: already at the defaults"])
        refresh(context)
        return {'FINISHED'}


class AMTGraphWire(_GraphOp, bpy.types.Operator):
    """Feed a pin of the selected node from a new constant (replaces what feeds it now)"""
    bl_idname = "amt.graph_wire"
    bl_label = "Wire a Constant"
    bl_options = {'REGISTER', 'UNDO'}

    pin: bpy.props.IntProperty(name="Pin", default=0, min=0,
                               description="The pin's number (shader pins are 9000 and up: 9101 is usually the first texture)")
    value_type: bpy.props.EnumProperty(name="Type", items=[(v, v, "") for v in MG.VALUE_TYPES], default="bool")
    value: bpy.props.StringProperty(name="Value", default="true")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=420)

    @_edits
    def execute(self, context):
        gs = _gs(context)
        gf = active_graph(context)
        if not (0 <= gs.node_index < len(gs.nodes)):
            return {'CANCELLED'}
        nid = gs.nodes[gs.node_index].node_id
        try:
            cid = gf.wire_constant(nid, self.pin, self.value_type, self.value)
        except ValueError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        _say([f"Node {nid}: pin {self.pin} fed by new constant {cid} ({self.value_type} {self.value})"])
        refresh(context)
        return {'FINISHED'}



class AMTGraphShaders(bpy.types.Operator):
    """Point the tool at the game's .mshader files (pick files, or a folder to search). Optional:
    shader pins then show their names, and textures can fill slots that have none yet. Remembered"""
    bl_idname = "amt.graph_shaders"
    bl_label = "Shaders..."
    bl_options = {'REGISTER', 'UNDO'}

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    directory: bpy.props.StringProperty(subtype="DIR_PATH")
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement)
    filter_glob: bpy.props.StringProperty(default="*.mshader", options={'HIDDEN'})

    def invoke(self, context, event):
        src = _memory().get("shaders") or []
        start = next((os.path.dirname(p) if os.path.isfile(p) else p for p in src if os.path.exists(p)), "")
        if start:
            self.directory = start
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    @_edits
    def execute(self, context):
        picked = [os.path.join(self.directory, f.name) for f in self.files if f.name] if self.directory else []
        picked = [p for p in picked if os.path.isfile(p) and p.lower().endswith(".mshader")]
        if not picked and self.directory and os.path.isdir(self.directory):
            picked = [self.directory.rstrip("/\\") or self.directory]
        if not picked:
            self.report({'ERROR'}, "Pick .mshader files, or open a folder of them and press the button.")
            return {'CANCELLED'}
        n = MG.SHADERS.set(picked)
        remember(None, [], shaders=picked)
        refresh(context)
        missing = []
        gf = active_graph(context)
        if gf is not None:
            missing = MG.missing_shaders(gf, gf.mesh_nodes())
        self.report({'WARNING'} if not n or missing else {'INFO'},
                    f"{n} shader file(s) found." + (f" Not among them: {', '.join(missing[:6])}" if missing else ""))
        return {'FINISHED'}


class AMTGraphShadersClear(bpy.types.Operator):
    """Forget the shader files"""
    bl_idname = "amt.graph_shaders_clear"
    bl_label = "Forget Shaders"
    bl_options = {'REGISTER', 'UNDO'}

    @_edits
    def execute(self, context):
        MG.SHADERS.set([])
        remember(None, [], shaders=[])
        refresh(context)
        return {'FINISHED'}





def _text_name(path):
    return os.path.basename(path) + " (SJSON)"


class AMTGraphEditText(_GraphOp, bpy.types.Operator):
    """Open the whole graph as SJSON text in Blender's text editor (Apply Text writes it back)"""
    bl_idname = "amt.graph_edit_text"
    bl_label = "Edit as Text"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        link = active_link(context)
        gf = active_graph(context)
        name = _text_name(link.path)
        txt = bpy.data.texts.get(name) or bpy.data.texts.new(name)
        txt.from_string(gf.text())
        shown = False
        for area in getattr(context.screen, "areas", []):
            if area.type == 'TEXT_EDITOR':
                area.spaces.active.text = txt
                shown = True
                break
        self.report({'INFO'}, f"'{name}' is in the text editor" + ("" if shown else
                    " (open a Text Editor area to see it)") + "; Apply Text writes it back.")
        return {'FINISHED'}


class AMTGraphApplyText(_GraphOp, bpy.types.Operator):
    """Replace the graph with the edited text (checked first; Save Graph writes the file)"""
    bl_idname = "amt.graph_apply_text"
    bl_label = "Apply Text"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        link = active_link(context)
        return link is not None and bpy.data.texts.get(_text_name(link.path)) is not None

    @_edits
    def execute(self, context):
        link = active_link(context)
        gf = active_graph(context)
        txt = bpy.data.texts.get(_text_name(link.path))
        try:
            gf.set_text(txt.as_string())
        except ValueError as e:
            self.report({'ERROR'}, str(e)[:300])
            return {'CANCELLED'}
        errs = [m for lvl, m in gf.check() if lvl == "error"]
        _say(["Text applied."] + [f"error: {m}" for m in errs[:8]])
        refresh(context)
        self.report({'WARNING'} if errs else {'INFO'},
                    f"Applied, but {len(errs)} error(s) must be fixed before saving" if errs else "Text applied.")
        return {'FINISHED'}


# ---- panel ----------------------------------------------------------------------------------------------------------------
def draw_graph_section(lay, context):
    """The graph object part of the AFoP panel: load one, Save or Save as. Everything else is under More."""
    gs = _gs(context)
    load_shaders()
    link = active_link(context)
    gf = active_graph(context) if link is not None else None

    row = lay.row(align=True)
    row.scale_y = 1.3
    row.operator("amt.graph_add", text="Load .mgraphobject..." if link is None else "Load another...", icon="FILEBROWSER")
    if link is not None:
        row.operator("amt.graph_unlink", text="", icon="X")
    if link is None:
        lay.label(text="No graph object loaded.", icon="INFO")
    else:
        many = len(gs.links) > 1
        roots = model_game_roots(context)
        for i, l in enumerate(gs.links):
            r = lay.row(align=True)
            if many or not l.enabled:          # (several graphs draw this model: which ones Update writes)
                r.prop(l, "enabled", text="")
            r.label(text=os.path.basename(l.path), icon="NODETREE")
            if l.enabled and outside_game(context, l, roots):
                # (updating a copy the game never reads changes nothing in game)
                bx = lay.box()
                bx.label(text="Outside the game folder: the game won't read this copy.", icon="ERROR")
                bx.label(text=os.path.dirname(l.path)[-60:])
                rr = bx.row(align=True)
                rr.operator("amt.graph_use_game", text="Use the Game's Graph", icon="VIEWZOOM")
                rr.operator("amt.graph_copy_into_game", text="Copy into Game Folder", icon="DUPLICATE").index = i
            others = other_models(context, l)
            if not others:
                continue
            # a graph of another model: said here, with the way to use it for this one anyway
            bx = lay.box()
            chosen = (l.stands_for or "").lower()
            if chosen and any(m == chosen for m, _n in others):
                r = bx.row(align=True)
                r.label(text=f"Save will draw this model in place of '{chosen}'", icon="CHECKMARK")
                op = r.operator("amt.graph_stand_in", text="", icon="X")
                op.index, op.model = i, ""
            elif len(others) == 1 and made_from_scratch():
                # (a model built in the scene has no graph of its own: the one loaded is the one meant)
                bx.label(text=f"Save will draw this model in place of '{others[0][0]}'", icon="CHECKMARK")
            else:
                bx.label(text="This graph draws another model, not the loaded one.", icon="ERROR")
                if len(others) > 1:
                    bx.label(text="It draws several: pick the one this model replaces.")
                for m, n in others[:8]:
                    op = bx.operator("amt.graph_stand_in", text=f"Use in place of {m} ({n} mesh node{'s' if n != 1 else ''})")
                    op.index, op.model = i, m
        if link.status and link.status.startswith(("read only", "can't", "not")):
            lay.label(text=link.status, icon="ERROR")
    row = lay.row(align=True)
    row.scale_y = 1.3
    row.enabled = link is not None and gf is not None
    row.operator("amt.graph_sync", text="Save", icon="FILE_TICK")
    row.operator("amt.graph_save_as", text="Save as...", icon="EXPORT")
    if gs.message:
        lay.label(text=gs.message, icon="ERROR")
    elif link is not None and _last_log:
        lay.label(text=_last_log[-1][:110], icon="CHECKMARK")

    # the models the graph draws: add one, take one out
    try:
        draw_models(lay, context, gf if link is not None else None)
    except Exception as e:                     # noqa: BLE001
        lay.label(text=f"Models: {e}"[:120], icon="ERROR")

    # each mesh's look: its shader values in the graph
    if link is not None and gf is not None:
        lb = lay.box()
        r = lb.row()
        r.prop(gs, "look_open", text="", icon='TRIA_DOWN' if gs.look_open else 'TRIA_RIGHT', emboss=False)
        r.label(text="Look (shader values per mesh)", icon="SHADING_RENDERED")
        if gs.look_open:
            if not len(gs.look):
                miss = MG.missing_shaders(gf, gf.mesh_nodes())
                lb.label(text=("Shader not found: " + ", ".join(miss[:2])) if miss else "No values to set.", icon="INFO")
            last = None
            col = None
            for it in gs.look:
                if it.node_id != last:
                    last = it.node_id
                    mbx = lb.box()
                    mbx.label(text=it.mesh[-44:], icon="MESH_DATA")
                    saved = it.shader in MG.SHADER_LOOK
                    mbx.label(text=it.shader + (" (your defaults saved)" if saved else ""), icon="SHADING_TEXTURE")
                    r = mbx.row(align=True)
                    r.operator("amt.graph_look_defaults", text="Defaults", icon="LOOP_BACK").node_id = it.node_id
                    op = r.operator("amt.graph_look_save", text="Save for shader", icon="FILE_TICK")
                    op.node_id, op.forget = it.node_id, False
                    if saved:
                        op = r.operator("amt.graph_look_save", text="", icon="X")
                        op.node_id, op.forget = it.node_id, True
                    col = mbx.column(align=True)
                r = col.row(align=True)
                r.prop(it, "value", text=it.name)
            if gf.dirty:
                lb.label(text="Changed: Save writes it to the file.", icon="INFO")

    # the files that go with the model: cloth, dangle physics, skeleton
    if link is not None and gf is not None:
        fb = lay.box()
        r = fb.row()
        r.prop(gs, "files_open", text="", icon='TRIA_DOWN' if gs.files_open else 'TRIA_RIGHT', emboss=False)
        r.label(text="Cloth, physics and skeleton (%d)" % len(gs.files), icon="MOD_CLOTH")
        if gs.files_open:
            if not len(gs.files):
                fb.label(text="This graph names no cloth, physics or skeleton file.", icon="INFO")
            for i, it in enumerate(gs.files):
                col = fb.column(align=True)
                col.label(text=MG.COMPANION_LABEL.get(it.kind, it.kind) + f" (node {it.node_id})",
                          icon={"cloth": "MOD_CLOTH", "reflex": "PHYSICS", "skeleton": "ARMATURE_DATA"}.get(it.kind, "DOT"))
                r = col.row(align=True)
                r.prop(it, "path", text="")
                r.operator("amt.graph_file_use", text="", icon="IMPORT").index = i
            col = fb.column(align=True)
            col.prop(gs, "follow_cloth")
            col.prop(gs, "follow_reflex")
            r = col.row()
            r.enabled = gs.follow_cloth or gs.follow_reflex
            r.prop(gs, "companion_need_file")
            if gf.dirty:
                fb.label(text="Changed: Save writes it to the file.", icon="INFO")

    # the graph's .juice (its extra data: physics files and flags)
    if link is not None and gf is not None:
        try:
            draw_juice(lay, context, gf)
        except Exception as e:                 # noqa: BLE001
            lay.label(text=f"Juice: {e}"[:120], icon="ERROR")

    # everything else
    mb = lay.box()
    r = mb.row()
    r.prop(gs, "more_open", text="", icon='TRIA_DOWN' if gs.more_open else 'TRIA_RIGHT', emboss=False)
    r.label(text="More")
    if not gs.more_open:
        return
    lay = mb
    try:
        lay.prop(context.scene.SWOMT, "textures_to_dds")
        lay.prop(context.scene.SWOMT, "texture_brightness")
    except Exception:                          # noqa: BLE001
        pass

    # find a graph by the model it names
    fb = lay.box()
    r = fb.row()
    r.prop(gs, "browser_open", text="", icon='TRIA_DOWN' if gs.browser_open else 'TRIA_RIGHT', emboss=False)
    r.label(text="Find the model's graph objects", icon="VIEWZOOM")
    if gs.browser_open:
        root = browse_root(context)
        r = fb.row(align=True)
        r.label(text=("Looking in: " + (root if len(root) < 46 else "..." + root[-43:])) if root else "No folder yet: import a model, or choose one")
        r.operator("amt.graph_browse_folder", text="", icon="FILE_FOLDER")
        r = fb.row(align=True)
        r.operator("amt.graph_scan", text="Find", icon="VIEWZOOM")
        r.prop(gs, "browse_all", toggle=True)
        if gs.found_note:
            fb.label(text=gs.found_note, icon="INFO")
        if len(gs.found):
            fb.template_list("AMT_UL_graph_found", "", gs, "found", gs, "found_index", rows=5)
            fb.operator("amt.graph_load_found", text="Load selected", icon="IMPORT")
    if link is None or gf is None:
        return

    # shader names (optional) and what the last update did
    row = lay.row(align=True)
    n = len(MG.SHADERS)
    row.operator("amt.graph_shaders", text=f"Shaders ({n} found)" if n else "Shaders... (optional)", icon="SHADING_TEXTURE")
    if n:
        row.operator("amt.graph_shaders_clear", text="", icon="X")
        miss = MG.missing_shaders(gf, gf.mesh_nodes())
        if miss:
            lay.label(text="Not found: " + ", ".join(miss[:4]) + (" ..." if len(miss) > 4 else ""), icon="ERROR")
    if _last_log:
        box = lay.box()
        box.label(text="Last change", icon="INFO")
        for line in _last_log[-8:]:
            box.label(text=line[:120])

    # advanced: editing by hand
    box = lay.box()
    r = box.row()
    r.prop(gs, "advanced", text="", icon='TRIA_DOWN' if gs.advanced else 'TRIA_RIGHT', emboss=False)
    r.label(text="Advanced editing" + ("  (unsaved changes)" if gf.dirty else ""))
    if not gs.advanced:
        return
    row = box.row(align=True)
    row.operator("amt.graph_save", text="Save" + (" *" if gf.dirty else ""), icon="FILE_TICK")
    row.operator("amt.graph_reload", text="", icon="FILE_REFRESH")
    row.operator("amt.graph_check", text="", icon="CHECKMARK")
    row = box.row(align=True)
    row.operator("amt.graph_edit_text", icon="TEXT")
    row.operator("amt.graph_apply_text", icon="IMPORT")

    # the graph's own settings
    sb = box.box()
    r = sb.row()
    r.prop(gs, "settings_expanded", text="", icon='TRIA_DOWN' if gs.settings_expanded else 'TRIA_RIGHT', emboss=False)
    r.label(text="Graph Settings")
    if gs.settings_expanded:
        col = sb.column(align=True)
        for it in gs.settings:
            rr = col.row(align=True)
            if it.kind in _FIELD_KINDS_EDITABLE:
                rr.prop(it, "value", text=it.name)
            else:
                rr.label(text=f"{it.name}: {it.value}  (edit as text)")

    # nodes
    nb = box.box()
    r = nb.row()
    r.prop(gs, "nodes_expanded", text="", icon='TRIA_DOWN' if gs.nodes_expanded else 'TRIA_RIGHT', emboss=False)
    r.label(text=f"Nodes ({len(gs.nodes)})")
    if not gs.nodes_expanded:
        return
    nb.template_list("AMT_UL_graph_nodes", "", gs, "nodes", gs, "node_index", rows=5)
    if not (0 <= gs.node_index < len(gs.nodes)):
        return
    node = gs.nodes[gs.node_index]
    r = nb.row(align=True)
    r.operator("amt.graph_node_duplicate", icon="DUPLICATE")
    r.operator("amt.graph_node_remove", icon="X")
    r.operator("amt.graph_wire", icon="LINKED")
    col = nb.column(align=True)
    col.label(text=f"Node {node.node_id}: {gf.type(node.node_id)}", icon="NODE")
    for i, it in enumerate(gs.fields):
        rr = col.row(align=True)
        if it.kind in _FIELD_KINDS_EDITABLE:
            rr.prop(it, "value", text=it.name)
        else:
            rr.label(text=f"{it.name}: {it.value}  (edit as text)")
    if len(gs.pins):
        col.separator()
        col.label(text="Inputs", icon="FORWARD")
        for i, it in enumerate(gs.pins):
            rr = col.row(align=True)
            if it.kind == "link":
                rr.label(text=f"{it.pin}  {it.name}")
                op = rr.operator("amt.graph_node_select", text=it.source_label[:40], icon="RIGHTARROW_THIN")
                op.node_id = it.source
            else:
                rr.prop(it, "value", text=f"{it.pin}  {it.name} ({it.value_type})")
            op = rr.operator("amt.graph_unwire", text="", icon="UNLINKED")
            op.node_id, op.pin = it.node_id, it.pin



classes = (AMTJuiceField, AMTGraphLink, AMTGraphNode, AMTGraphField, AMTGraphSetting, AMTGraphPin, AMTGraphLook, AMTGraphFile, AMTGraphFound, AMTGraphSettings,
           AMTGraphLookDefaults, AMTGraphLookSave,
           AMT_UL_graph_links, AMT_UL_graph_nodes, AMT_UL_graph_found,
           AMTGraphScan, AMTGraphBrowseFolder, AMTGraphLoadFound,
           AMTGraphAdd, AMTGraphUnlink, AMTGraphUseGame, AMTGraphCopyIntoGame, AMTJuiceLoad, AMTJuiceSave, AMTGraphStandIn, AMTGraphFileUse, AMTGraphReload, AMTGraphSave, AMTGraphSaveAs, AMTGraphCheck, AMTGraphSync,
           AMTGraphNodeDuplicate, AMTGraphNodeRemove, AMTGraphNodeSelect, AMTGraphUnwire, AMTGraphWire,
           AMTGraphModelRemove, AMTGraphModelAdd,
           AMTGraphShaders, AMTGraphShadersClear, 
           AMTGraphEditText, AMTGraphApplyText)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.amt_graph = bpy.props.PointerProperty(type=AMTGraphSettings)


def unregister():
    del bpy.types.Scene.amt_graph
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
    _cache.clear()
    _originals.clear()
    _model_rows.clear()
