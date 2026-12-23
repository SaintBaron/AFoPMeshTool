"""item_ui.py - the Items section: the graph objects an item uses. [AFoP Mesh Tool]

Open an item (.blueitemtype). The section shows the graph objects it uses as a list, with a remove
button on each and a button to add one. (Where they are kept - an entry of a mapping file, with a
fixed number of places - is item_map.py's business and isn't shown.)

With the section switched on, importing a model finds the items that use its graph object (from
the read of the game's files, else from the mapping files among the loose files): the one item is
opened, several are listed to choose from; there is a search of the game's items by name too.

What is typed or picked is kept in the scene (so Ctrl+Z undoes it) and written to the mapping file
only by Save, which reads the file again, applies the changes and keeps the first replaced version as
.bak.
"""
from __future__ import annotations

import os
import time

import bpy

from . import game_pull as GP
from . import graph_ui
from . import item_map as IM
from . import mgraph as MG

MAX_RESULTS = 30
_maps = {}          # path -> (mtime, size, ItemMap)
_found = {}         # what shows the loaded graph object, worked out once per graph and read of the game
_shared = {}        # entry -> how many items use it
_filling = False
_typing = [0]
_line = [""]        # what following the loaded graph object last did, until a report takes it


def _st(context):
    return context.scene.amt_items


def get_map(path):
    """The mapping file at `path`, read once per version of the file."""
    path = bpy.path.abspath(path) if path else ""
    if not path or not os.path.isfile(path):
        return None
    st = os.stat(path)
    hit = _maps.get(path)
    if hit and hit[:2] == (st.st_mtime_ns, st.st_size):
        return hit[2]
    try:
        m = IM.read(path)
    except (OSError, IM.ItemMapError):
        return None
    _maps[path] = (st.st_mtime_ns, st.st_size, m)
    return m


def _edit_of(st, entry, label):
    key = entry + "|" + label
    return next((e for e in st.edits if e.name == key), None)


def slot_values(context):
    """[(label, graph in the file, graph as it will be saved)] for the chosen entry."""
    st = _st(context)
    m = get_map(st.map_path)
    out = []
    for label, was in (m.slots(st.entry) if m else []):
        e = _edit_of(st, st.entry, label)
        out.append((label, was, e.value if e is not None else was))
    return out


def fill(context):
    """The slot rows of the chosen entry, from the file and the changes not saved yet."""
    global _filling
    st = _st(context)
    _filling = True
    try:
        st.slots.clear()
        for label, _was, now in slot_values(context):
            it = st.slots.add()
            it.name = label
            it.value = now
    finally:
        _filling = False


def after_undo(context):
    """After Ctrl+Z or redo: the scene's changes are what stands; the rows are made from the file and
    those changes again, and a change the file already holds (it was saved, then undone) is let go."""
    global _filling
    st = _st(context)
    if not st.map_path or not (st.entry or st.edits):
        return
    m = get_map(st.map_path)
    if m is not None:
        _filling = True
        try:
            for i in reversed(range(len(st.edits))):
                entry, _sep, label = st.edits[i].name.partition("|")
                if entry in m.by_name and dict(m.slots(entry)).get(label) == st.edits[i].value:
                    st.edits.remove(i)
        finally:
            _filling = False
    fill(context)


def _on_entry(self, context):
    if not _filling:
        fill(context)


def _on_slot(self, context):
    """A graph typed into a slot: kept as a change of that entry (taken back if it is what the file has)."""
    if _filling:
        return
    st = _st(context)
    m = get_map(st.map_path)
    if m is None or not st.entry:
        return
    value = self.value.strip().replace("\\", "/")
    was = dict(m.slots(st.entry)).get(self.name)
    e = _edit_of(st, st.entry, self.name)
    if value == was:
        if e is not None:
            st.edits.remove(list(st.edits).index(e))
        return
    if e is None:
        e = st.edits.add()
        e.name = st.entry + "|" + self.name
    e.value = value


def problems(context):
    """What Save would refuse, per changed slot: [(entry, label, why)]."""
    st = _st(context)
    m = get_map(st.map_path)
    out = []
    if m is None:
        return out
    for e in st.edits:
        entry, _sep, label = e.name.partition("|")
        try:
            if label not in dict(m.slots(entry)):
                raise IM.ItemMapError(f"{entry} has no slot '{label}'")
            IM.clean_graph(e.value)
        except IM.ItemMapError as ex:
            out.append((entry, label, str(ex)))
    return out


class AMTItemSlot(bpy.types.PropertyGroup):
    value: bpy.props.StringProperty(name="Graph object", update=_on_slot,
                                    description="The graph object this slot shows, as the game names it (blue/graph objects/...). Empty: nothing")


class AMTItemEdit(bpy.types.PropertyGroup):
    value: bpy.props.StringProperty()


class AMTItemName(bpy.types.PropertyGroup):
    title: bpy.props.StringProperty()          # (an item's name in the game; `name` is its file)


class AMTItemSettings(bpy.types.PropertyGroup):
    search: bpy.props.StringProperty(name="Find item", update=_on_search, options={'TEXTEDIT_UPDATE'},
                                     description="Words of an item's name in the game or of its file name, e.g. 'chestguard' or 'torso dlc2'")
    results: bpy.props.CollectionProperty(type=AMTItemName)
    map_path: bpy.props.StringProperty(name="Mapping file")
    item_name: bpy.props.StringProperty()
    item_title: bpy.props.StringProperty()
    for_graph: bpy.props.StringProperty(description="The graph object that was loaded when the section last looked")
    entry: bpy.props.StringProperty(name="Entry", update=_on_entry, description="The entry of the mapping file: an item names one of these")
    names: bpy.props.CollectionProperty(type=AMTItemName)
    slots: bpy.props.CollectionProperty(type=AMTItemSlot)
    edits: bpy.props.CollectionProperty(type=AMTItemEdit)
    message: bpy.props.StringProperty()


def _load_map(context, path, entry=""):
    global _filling
    st = _st(context)
    m = get_map(path)
    if m is None:
        return False
    path = os.path.abspath(path)
    same = os.path.normcase(os.path.abspath(bpy.path.abspath(st.map_path or ""))) == os.path.normcase(path)
    _filling = True
    try:
        st.map_path = path
        if not same:
            st.edits.clear()
        st.names.clear()
        for e in m.entries:
            st.names.add().name = e["name"]
        st.entry = entry if entry in m.by_name else (st.entry if (same and st.entry in m.by_name) else "")
    finally:
        _filling = False
    fill(context)
    return True


def open_map(context, path, entry=""):
    """Opens a mapping file in the section (at `entry`). -> (level, message): 'ERROR' opened nothing."""
    st = _st(context)
    if st.edits and get_map(st.map_path) is None:
        st.edits.clear()                       # (changes to a file that is gone or unreadable: nothing to save them to)
    if st.edits and st.map_path and os.path.normcase(os.path.abspath(bpy.path.abspath(st.map_path))) != os.path.normcase(os.path.abspath(path)):
        n = len(st.edits)                      # (changes to another file would be dropped without a word)
        return 'ERROR', (f"{os.path.basename(st.map_path)} has {n} change{'' if n == 1 else 's'} that {'is' if n == 1 else 'are'}n't saved: "
                         "save or discard them first")
    if not _load_map(context, path, entry):
        return 'ERROR', f"{os.path.basename(path)} isn't a mapping file this tool can read"
    st.item_name, st.item_title = "", ""
    st.message = ""
    if entry and st.entry != entry:
        st.message = f"{os.path.basename(path)} has no entry {entry}"
        return 'WARNING', st.message
    if not len(st.names):
        return 'WARNING', f"{os.path.basename(path)} holds no graph object entries"
    return 'INFO', f"{os.path.basename(path)}: {len(st.names)} entries"


def open_item(context, path):
    """Opens an item file in the section: its entry, in its mapping file (looked for among the loose
    files, then pulled from the game). -> (level, message)."""
    st = _st(context)
    try:
        info = IM.read_item(path)
    except OSError as e:
        return 'ERROR', f"Couldn't read {os.path.basename(path)}: {e}"
    if not info["entry"]:
        return 'ERROR', f"{info['name']} names no graph object entry (it has no myGraphObjectMapping line): it shows no graph object of its own"
    found, _tried = IM.find_map(path, info)
    if found is None:                          # (not among the loose files: from the game)
        known = GP.entry_map(info["entry"]) if not info["maps"] else None
        for rel in info["maps"] or ([known] if known else []):
            found = pull(rel, path)
            if found:
                break
    if found is None and st.map_path and get_map(st.map_path) is not None and info["entry"] in get_map(st.map_path).by_name:
        found = bpy.path.abspath(st.map_path)  # (the mapping file already open holds it)
    if found is None:
        where = info["maps"][0] if info["maps"] else "a blueitem_graphobj_mapping_*.juice"
        return 'ERROR', (f"{info['name']} uses the entry {info['entry']}, but its mapping file ({where}) isn't on disk "
                         "beside the game's folders: extract it, or open the mapping file itself")
    level, msg = open_map(context, found, info["entry"])
    if level != 'ERROR':
        st.item_name, st.item_title = info["name"], info["title"]
    return (level, msg) if level != 'INFO' else ('INFO', f"{info['name']}: {st.entry}")


def pull(rel, near=None):
    """A game file among the loose files (pulled from the game when it isn't there). -> path or None."""
    try:
        from . import game_ui
        return game_ui.pull_hook(near, rel)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] item graph objects: {rel}: {e}")
        return None


def loaded_graph(context):
    """The game path of the graph object loaded in the Graph object section (a _MOD copy counts as
    the graph it is a copy of), or ''."""
    try:
        link = graph_ui.active_link(context)
        if link is None:
            return ""
        rel = IM.game_path(bpy.path.abspath(link.path)) or ""
    except Exception:                          # noqa: BLE001
        return ""
    if not rel:
        return ""
    d, _sep, base = rel.rpartition("/")
    stem, ext = os.path.splitext(base)
    return (d + "/" if d else "") + MG.strip_mod(stem) + ext


def _loose_maps(near):
    """The mapping files among the loose files `near` sits in."""
    root = GP.out_root_for(near) if near else (GP.SETTINGS.get("out") or "")
    out = []
    if root and os.path.isdir(root):
        for top in IM.GAME_TOPS:
            d = os.path.join(root, top, "gameplay", "item")
            try:
                out += [os.path.join(d, f) for f in sorted(os.listdir(d)) if IM.MAP_WORD in f.lower() and f.lower().endswith(".juice")]
            except OSError:
                pass
    return out


def entries_for_graph(context):
    """What shows the loaded graph object: {"graph": its game path, "rows": [(entry, slot, mapping
    file: a game path, or a file on disk)], "source": 'game' | 'loose' | '', "items": {entry: how many
    items name it}}. From the read of the game's files when there is one, else from the mapping files
    among the loose files. Worked out once per graph object, read of the game and state of the loose
    mapping files (the panel asks on every redraw); the loose files are looked at once a second."""
    graph = loaded_graph(context)
    out = {"graph": graph, "rows": [], "source": "", "items": {}, "by_item": []}
    if not graph:
        return out
    try:
        stamp = os.path.getmtime(GP.links_path()) if os.path.isfile(GP.links_path()) else 0
    except OSError:
        stamp = 0
    near = bpy.path.abspath(context.scene.SWOMT.AssetPath) if context.scene.SWOMT.AssetPath else None
    now = time.monotonic()
    if _found.get("near") == (near, graph) and now - _found.get("at", 0.0) < 1.0:
        return _found["value"]
    loose = _loose_maps(near)
    try:
        key = (graph, stamp, tuple((p, os.path.getmtime(p)) for p in loose))
    except OSError:                            # (a file taken away between the listing and the look)
        return out
    if _found.get("key") == key:
        _found["at"], _found["near"] = now, (near, graph)
        return _found["value"]
    rows = GP.entries_showing(graph) if GP.ready() else None
    if rows is not None:
        out["rows"], out["source"] = rows, "game"
    low = GP.norm(graph)
    for p in loose:                            # (the loose files are what the game loads: they say it last)
        m = get_map(p)
        if m is None:
            continue
        rel = IM.game_path(p) or p
        mine = [(e["name"], lab, p) for e in m.entries for lab, g in m.slots(e["name"]) if GP.norm(g) == low]
        out["rows"] = [r for r in out["rows"] if GP.norm(r[2]) != GP.norm(rel)] + mine
        out["source"] = out["source"] or "loose"
    if out["source"] == "game":
        out["items"] = GP.item_counts([r[0] for r in out["rows"]])
        out["by_item"] = GP.items_using([r[0] for r in out["rows"]])
    _found.update(key=key, value=out, at=now, near=(near, graph))
    return out


def open_entry(context, entry, where):
    """Opens a mapping entry: `where` is its mapping file, on disk or a game path (pulled). -> (level, message)."""
    path = where if os.path.isfile(where) else pull(where, bpy.path.abspath(context.scene.SWOMT.AssetPath) if context.scene.SWOMT.AssetPath else None)
    if not path:
        return 'ERROR', f"{os.path.basename(where)} isn't among the loose files and couldn't be pulled from the game"
    return open_map(context, path, entry)


def holds_graph(context, graph=None):
    """Whether the open item uses the loaded graph object (True when none is loaded or none is open)."""
    st = _st(context)
    graph = loaded_graph(context) if graph is None else graph
    if not graph or not st.entry:
        return True
    low = GP.norm(graph)
    return any(GP.norm(s.value) == low for s in st.slots)


def follow_graph(context):
    """_follow(), with what it did kept for the import's report (take_line)."""
    line = _follow(context)
    if line:
        _line[0] = line
    return line


def take_line():
    """What following the graph object last did (for a report), once."""
    line, _line[0] = _line[0], ""
    return line


def _follow(context):
    """(the section is switched on) Called when the loaded graph object may have changed: a model
    was imported, another graph object was chosen, loaded or taken out. When it did change:
      - an open item that uses the new graph object too (the other body's graph of the same item)
        stays open;
      - an open item with changes not saved yet stays open (the section says it isn't for this graph);
      - otherwise the open item is closed, and the one item that uses the new graph object is
        opened - with several, none is picked: the section lists them to choose from.
    -> a line for the report, or ''."""
    global _filling
    from . import features
    if not features.on("items"):
        return ""
    st = _st(context)
    graph = loaded_graph(context)
    if graph == st.for_graph:
        return ""
    st.for_graph = graph
    if st.edits or (st.entry and holds_graph(context, graph)):
        return ""
    if st.entry:                               # (for another graph object: closed, to choose again)
        _filling = True
        try:
            st.entry, st.item_name, st.item_title, st.message = "", "", "", ""
            st.slots.clear()
        finally:
            _filling = False
    if not graph:
        return ""
    found = entries_for_graph(context)
    if not found["rows"]:
        return ""
    base = os.path.basename(found["graph"])
    if len(found["by_item"]) == 1:
        item = found["by_item"][0][0]
        near = bpy.path.abspath(context.scene.SWOMT.AssetPath) if context.scene.SWOMT.AssetPath else None
        path = pull(item, near)
        if path and open_item(context, path)[0] != 'ERROR':
            return f"item opened: {st.item_name}"
    entries = list(dict.fromkeys(r[0] for r in found["rows"]))
    if not found["by_item"] and len(entries) == 1:     # (no read of the game's items: the one list that has it)
        entry, _slot, where = found["rows"][0]
        if open_entry(context, entry, where)[0] != 'ERROR':
            return f"item graph objects opened: {entry}"
        return ""
    if found["by_item"]:
        return f"{len(found['by_item'])} items use {base}: choose one under Items"
    return f"{len(entries)} lists hold {base}: choose one under Items"


def _apply_search(st):
    st.results.clear()
    text = st.search.strip()
    if not text or not GP.ready():
        return
    # (by the name the game shows, then by file name)
    names = list(dict.fromkeys(GP.items_titled(text, MAX_RESULTS) + GP.search(text, IM.ITEM_EXT, MAX_RESULTS)))[:MAX_RESULTS]
    titles = GP.item_titles(names)
    for n in names:
        it = st.results.add()
        it.name, it.title = n, titles.get(n, "")


def _on_search(self, context):
    """The list is filled a moment after the typing stops, as the game files' search is."""
    _typing[0] += 1
    mine = _typing[0]
    if bpy.app.background:
        return _apply_search(self)
    scene = self.id_data
    from . import game_ui

    def later():
        if mine == _typing[0]:
            try:
                _apply_search(scene.amt_items)
                game_ui._redraw()
            except ReferenceError:             # (the scene is gone)
                pass
        return None
    game_ui._timer(later, 0.12)


class AMTItemOpen(bpy.types.Operator):
    """Pick an item (.blueitemtype) to see the graph objects it shows, or a mapping file
    (blueitem_graphobj_mapping_*.juice) to pick an entry yourself"""
    bl_idname = "amt.item_open"
    bl_label = "Open Item or Mapping File"
    bl_options = {'REGISTER', 'UNDO'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default="*.blueitemtype;*.juice", options={'HIDDEN'})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        path = bpy.path.abspath(self.filepath)
        if not os.path.isfile(path):
            self.report({'ERROR'}, "Pick a .blueitemtype or a mapping .juice")
            return {'CANCELLED'}
        level, msg = open_map(context, path) if path.lower().endswith(".juice") else open_item(context, path)
        self.report({level}, msg)
        return {'CANCELLED'} if level == 'ERROR' else {'FINISHED'}


class AMTItemOpenGame(bpy.types.Operator):
    """Open this item, or this entry of a mapping file, from the game: the files are pulled into your
    folder of loose game files"""
    bl_idname = "amt.item_open_game"
    bl_label = "Open Item From Game"
    bl_options = {'REGISTER', 'UNDO'}
    name: bpy.props.StringProperty(description="An item's or a mapping file's game path, or a mapping file on disk")
    entry: bpy.props.StringProperty()

    def execute(self, context):
        try:                                   # (asked for from the game files' search: the section is switched on and opened)
            from . import features
            features.set_on("items", True)
            context.scene.SWOMT.sec_items = True
        except Exception:                      # noqa: BLE001
            pass
        if self.entry or self.name.lower().endswith(".juice"):
            level, msg = open_entry(context, self.entry, self.name)
        else:
            near = bpy.path.abspath(context.scene.SWOMT.AssetPath) if context.scene.SWOMT.AssetPath else None
            path = pull(self.name, near)
            if not path:
                self.report({'ERROR'}, f"{os.path.basename(self.name)} couldn't be pulled from the game (is 'From the game' set up?)")
                return {'CANCELLED'}
            level, msg = open_item(context, path)
        self.report({level}, msg)
        return {'CANCELLED'} if level == 'ERROR' else {'FINISHED'}


class AMTItemAdd(bpy.types.Operator):
    """Add a graph object to the item: pick its .mgraphobject (inside the game folder). It takes the
    first free place the item has"""
    bl_idname = "amt.item_add"
    bl_label = "Add Graph Object"
    bl_options = {'REGISTER', 'UNDO'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default="*.mgraphobject", options={'HIDDEN'})

    def invoke(self, context, event):
        st = _st(context)
        root = GP.out_root_for(bpy.path.abspath(st.map_path)) if st.map_path else None
        if root:                               # (start with the gear graph objects)
            d = os.path.join(root, "blue", "graph objects", "gear")
            if os.path.isdir(d):
                self.filepath = d + os.sep
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        st = _st(context)
        path = bpy.path.abspath(self.filepath)
        if not os.path.isfile(path):
            return {'CANCELLED'}
        rel = IM.game_path(path)
        if not rel:
            self.report({'ERROR'}, f"{os.path.basename(path)} isn't inside a game folder (blue, dlc1...): the game finds a graph object by its path from there")
            return {'CANCELLED'}
        if any(GP.norm(s.value) == GP.norm(rel) for s in st.slots):
            self.report({'WARNING'}, f"{os.path.basename(rel)} is already in the list")
            return {'CANCELLED'}
        row = next((s for s in st.slots if not s.value.strip()), None)
        if row is None:
            n = len(st.slots)
            self.report({'ERROR'}, f"This item has room for {n} graph object{'' if n == 1 else 's'} and all are used: remove one first")
            return {'CANCELLED'}
        row.value = rel
        self.report({'INFO'}, f"{os.path.basename(rel)} added ({row.name.lower()})")
        return {'FINISHED'}


class AMTItemClose(bpy.types.Operator):
    """Close this item, to find or open another"""
    bl_idname = "amt.item_close"
    bl_label = "Close Item"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        global _filling
        st = _st(context)
        if st.edits:
            self.report({'ERROR'}, "Save or discard the changes first")
            return {'CANCELLED'}
        _filling = True
        try:
            st.entry, st.item_name, st.item_title, st.message = "", "", "", ""
            st.slots.clear()
        finally:
            _filling = False
        return {'FINISHED'}


class AMTItemClear(bpy.types.Operator):
    """Remove this graph object from the item"""
    bl_idname = "amt.item_clear"
    bl_label = "Remove Graph Object"
    bl_options = {'REGISTER', 'UNDO'}
    slot: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        row = next((s for s in _st(context).slots if s.name == self.slot), None)
        if row is None:
            return {'CANCELLED'}
        row.value = ""
        return {'FINISHED'}


class AMTItemRevert(bpy.types.Operator):
    """Drop every change that isn't saved yet: the slots show what the file holds"""
    bl_idname = "amt.item_revert"
    bl_label = "Discard Changes"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        _st(context).edits.clear()
        fill(context)
        return {'FINISHED'}


def save_changes(context, dest=None):
    """Writes the changes: over the mapping file that is open (the first replaced version kept as
    .bak), or to `dest`, a copy that then becomes the file the section works on - the one that was
    open is left as it was. -> (level, message)."""
    global _filling
    st = _st(context)
    src = bpy.path.abspath(st.map_path)
    dest = os.path.abspath(dest) if dest else src
    if not st.edits and os.path.normcase(dest) == os.path.normcase(src):
        return 'WARNING', "Nothing to save"
    try:
        m = IM.read(src)                       # (the file as it is now, not as it was when it was opened)
        done = []
        for e in st.edits:
            entry, _sep, label = e.name.partition("|")
            m.set(entry, label, e.value)
            done.append(f"{entry} / {label}: {os.path.basename(e.value) or 'nothing'}")
        IM.save(m, dest)
    except (OSError, ValueError) as ex:
        return 'ERROR', f"Not saved: {ex}"
    _maps.pop(src, None)
    _maps.pop(dest, None)
    _filling = True
    try:
        st.map_path = dest
        st.edits.clear()
    finally:
        _filling = False
    fill(context)
    print("[AFoPMT] items: " + dest + " saved | " + " | ".join(done))
    msg = f"{os.path.basename(dest)} saved: {len(done)} change{'' if len(done) == 1 else 's'}"
    note = graph_ui.moved_note(src, dest)      # (the game finds this file by its path)
    return ('WARNING', msg + note) if note else ('INFO', msg)


class AMTItemSave(bpy.types.Operator):
    """Write the changes over the mapping file that is open (the first replaced version is kept as
    .bak). Every item that uses a changed list changes with it"""
    bl_idname = "amt.item_save"
    bl_label = "Save Item Changes"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        level, msg = save_changes(context)
        self.report({level}, msg)
        return {'FINISHED'} if level == 'INFO' else {'CANCELLED'}


class AMTItemSaveAs(graph_ui.SaveAsMod, bpy.types.Operator):
    """Write the changes to a file you choose and go on working on that copy. The file that was
    open is left as it is"""
    bl_idname = "amt.item_save_as"
    bl_label = "Save Item Changes As"
    bl_options = {'REGISTER', 'UNDO'}
    filter_glob: bpy.props.StringProperty(default="*.juice", options={'HIDDEN'})
    ending = ".juice"

    def usual(self, context):
        return bpy.path.abspath(_st(context).map_path)

    def execute(self, context):
        path = self.chosen()
        if not path:
            self.report({'ERROR'}, "Give the file a name")
            return {'CANCELLED'}
        level, msg = save_changes(context, path)
        self.report({level}, msg)
        return {'CANCELLED'} if level == 'ERROR' else {'FINISHED'}


def items_sharing(entry):
    """How many of the game's items use this list (looked up once per entry)."""
    if entry not in _shared:
        _shared[entry] = GP.item_counts([entry]).get(entry, 0) if GP.ready() else 0
    return _shared[entry]


def _item_row(lay, title, rel):
    """One item to choose: a button with its name in the game, its file name under it."""
    stem = os.path.splitext(os.path.basename(rel))[0]
    col = lay.column(align=True)
    col.operator("amt.item_open_game", text=(title or stem)[-56:], icon="OUTLINER_OB_GROUP_INSTANCE").name = rel
    if title:
        sub = col.row()
        sub.enabled = False
        sub.label(text="      " + stem[-52:])


def _draw_finders(lay, context):
    """No item is open: the items that use the loaded graph object, the search of the game's items,
    and the button to open a file - each a way to choose the item to edit."""
    st = _st(context)
    found = entries_for_graph(context)
    lay.label(text="Choose an item to edit its graph objects:", icon="RESTRICT_SELECT_OFF")
    if found["by_item"]:                       # (the items themselves: name in the game, then file name)
        bx = lay.box()
        bx.label(text="Items that use %s:" % os.path.basename(found["graph"])[-36:], icon="NODETREE")
        for item, _entry, title in found["by_item"][:12]:
            _item_row(bx, title, item)
        if len(found["by_item"]) > 12:
            bx.label(text="... and %d more: search for the item below." % (len(found["by_item"]) - 12))
    elif found["rows"]:                        # (no read of the game's items: the lists that hold it, by their names)
        bx = lay.box()
        bx.label(text="Lists that hold %s:" % os.path.basename(found["graph"])[-36:], icon="NODETREE")
        seen = set()
        for entry, _slot, where in found["rows"]:
            if entry in seen:
                continue
            seen.add(entry)
            op = bx.operator("amt.item_open_game", text=entry[-56:], icon="LINKED")
            op.name, op.entry = where, entry
            if len(seen) >= 8:
                break
    if GP.ready():
        lay.prop(st, "search", text="", icon="VIEWZOOM")
        for it in st.results[:MAX_RESULTS]:
            _item_row(lay, it.title, it.name)
        if st.search.strip() and not len(st.results):
            lay.label(text="No item of the game has those words in its name.", icon="INFO")
    lay.operator("amt.item_open", text="Open item file...", icon="FILE_FOLDER")


def draw_item_section(lay, context):
    """An item's graph objects as a list: a remove button on each, a button to add one, Save."""
    st = _st(context)
    m = get_map(st.map_path) if st.map_path else None
    e = m.by_name.get(st.entry) if m is not None else None
    if e is None:
        _draw_finders(lay, context)
        if m is not None and not st.item_name:  # (a mapping file opened by itself: which of its entries)
            lay.prop_search(st, "entry", st, "names", text="", icon="LINKED")
        if st.message:
            lay.label(text=st.message[:100], icon="ERROR")
        return
    bx = lay.box()
    r = bx.row(align=True)
    n_used = len([x for x in st.slots if x.value.strip()])
    r.label(text=(st.item_title or st.item_name or st.entry)[-50:] + "  (%d)" % n_used, icon="OUTLINER_OB_GROUP_INSTANCE")
    c = r.row(align=True)
    c.enabled = not st.edits
    c.operator("amt.item_close", text="", icon="PANEL_CLOSE")
    if st.item_title and st.item_name:          # (the file, under the name the game shows)
        sub = bx.row()
        sub.enabled = False
        sub.label(text="      " + st.item_name[-52:])
    if not holds_graph(context):               # (kept open for its unsaved changes, or opened by hand)
        bx.label(text="Not an item of %s." % os.path.basename(loaded_graph(context))[-40:], icon="INFO")
    files = {lab: was for lab, was, _now in slot_values(context)}
    used = [row for row in st.slots if row.value.strip()]
    for row in used:
        r = bx.row(align=True)
        changed = row.value.strip().replace("\\", "/") != files.get(row.name, "")
        r.label(text=os.path.basename(row.value)[-44:], icon="DOT" if changed else "NODETREE")
        rr = r.row(align=True)
        rr.alignment = 'RIGHT'
        rr.label(text=row.name.lower())
        r.operator("amt.item_clear", text="", icon="X").slot = row.name
    if not used:
        bx.label(text="It shows no graph object.", icon="INFO")
    a = bx.row()
    a.enabled = len(used) < len(st.slots)
    a.operator("amt.item_add", text="Add graph object..." if a.enabled else "Add graph object (all %d places used)" % len(st.slots), icon="ADD")
    bad = problems(context)
    for _entry, label, why in bad[:3]:
        bx.label(text=f"{label}: {why}"[:110], icon="ERROR")
    r = bx.row(align=True)                     # (always there: Save for changes, Save as for a copy, changed or not)
    s_ = r.row(align=True)
    s_.enabled = bool(st.edits) and not bad
    s_.operator("amt.item_save", text="Save (%d change%s)" % (len(st.edits), "" if len(st.edits) == 1 else "s") if st.edits else "Save", icon="FILE_TICK")
    a_ = r.row(align=True)
    a_.enabled = not bad
    a_.operator("amt.item_save_as", text="Save as...", icon="EXPORT")
    if st.edits:
        r.operator("amt.item_revert", text="", icon="LOOP_BACK")
        where = bpy.path.abspath(st.map_path).replace("\\", "/")
        sub = bx.row()                         # (where Save writes, before it does)
        sub.enabled = False
        sub.label(text="Save overwrites " + ("..." + where[-44:] if len(where) > 47 else where))
        n_items = items_sharing(st.entry)
        if n_items > 1:
            bx.label(text="%d items share this list: all of them change." % n_items, icon="INFO")


classes = (AMTItemSlot, AMTItemEdit, AMTItemName, AMTItemSettings, AMTItemOpen, AMTItemOpenGame, AMTItemAdd, AMTItemClose, AMTItemClear, AMTItemRevert, AMTItemSave, AMTItemSaveAs)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.amt_items = bpy.props.PointerProperty(type=AMTItemSettings)


def unregister():
    del bpy.types.Scene.amt_items
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
    _maps.clear()
    _found.clear()
    _shared.clear()
