"""item_map.py - which graph objects an item shows. [AFoP Mesh Tool]

An item (.blueitemtype, a text file) doesn't name its graph objects itself. It names an entry of a
mapping file ('myGraphObjectMapping ... = <entry name> <id>'), and the mapping files it includes
(blue/gameplay/item/blueitem_graphobj_mapping_*.juice, binjuice) hold the entries. An entry is one of:

    GearSimpleObjectMapping   <name> { myGraph "<graph>" }
    GearComposedObjectMapping <name> { myMale "<graph>"  myFemale "<graph>" }
    GearLayeredObjectMapping  <name> { myBase { myMale myFemale }  myLayer { myMale myFemale } }

so an item can draw up to four graph objects: a base and a layer worn over it, each for the male and
the female body. A slot the game leaves empty holds an empty string.

This module reads a mapping file's entries and changes the graph in a slot (or empties it). That is a
change of values only: the file's layout, its other tokens and the size number in its header stay as
they are (the number is the size of the loaded data, which a longer or shorter path doesn't change).
Turning one kind of entry into another (giving a layer to an entry that has none) would add elements
and so change that number; that is not done here. No bpy.
"""
from __future__ import annotations

import os
import re

from . import dest as DEST
from . import juice_io

KINDS = {"GearSimpleObjectMapping": "one graph", "GearComposedObjectMapping": "male and female",
         "GearLayeredObjectMapping": "a base and a layer, male and female"}
_WORDS = {"myGraph": "Graph", "myMale": "Male", "myFemale": "Female", "myBase": "Base", "myLayer": "Layer"}
GAME_TOPS = DEST.GAME_TOPS
game_path = DEST.game_path                     # ('blue/graph objects/gear/x.mgraphobject' for a file on disk)
game_root = DEST.game_root                     # (the folder that holds blue/, dlc1/... for a file in one)
MAP_WORD = "graphobj_mapping"                  # (in the name of every mapping file: blueitem_graphobj_mapping_gear.juice)
ITEM_EXT = ".blueitemtype"


class ItemMapError(ValueError):
    pass


class ItemMap:
    """A mapping file. .entries: [{"kind", "name", "uid", "slots": [(label, token index)]}], in file order."""

    def __init__(self, data, path=""):
        if not data.startswith(b"binjuice\x00"):
            raise ItemMapError("not a binjuice file")
        self.path = path
        self.toks = data.split(b"\x00")
        self._parse()

    def _parse(self):
        live = [i for i, t in enumerate(self.toks) if t != b""]
        tok = lambda k: self.toks[live[k]].decode("utf-8", "surrogateescape")  # noqa: E731
        n = len(live)
        self.entries = []
        cur, stack, k = None, [], 2
        while k < n:
            t = tok(k)
            if t == "include":
                k += 2
                continue
            if t == "}":
                if stack:
                    stack.pop()
                    if not stack:
                        cur = None
                k += 1
                continue
            # a block: 'Type Name [< uid X >] {' at the top, 'key [< uid X >] {' inside one
            j = k + (2 if not stack else 1)
            uid = ""
            if j + 3 < n and tok(j) == "<" and tok(j + 1) == "uid" and tok(j + 3) == ">":
                uid = tok(j + 2)
                j += 4
            if j < n and tok(j) == "{":
                if not stack:
                    cur = {"kind": t, "name": tok(k + 1), "uid": uid, "slots": []}
                    self.entries.append(cur)
                    stack.append(t)
                else:
                    stack.append(t)
                k = j + 1
                continue
            if cur is not None and k + 1 < n:
                v = tok(k + 1)
                if v.startswith('"') and t in ("myGraph", "myMale", "myFemale"):
                    where = [_WORDS.get(s, s) for s in stack[1:]] + [_WORDS[t]]
                    label = " ".join(where)
                    cur["slots"].append((label[:1].upper() + label[1:].lower() if len(where) > 1 else label, live[k + 1]))
                k += 2
                continue
            k += 1
        self.by_name = {e["name"]: e for e in self.entries}

    def value(self, idx):
        return self.toks[idx].decode("utf-8", "surrogateescape")[1:]

    def slots(self, name):
        """[(label, graph path or '')] of an entry."""
        e = self.by_name.get(name)
        return [(lab, self.value(i)) for lab, i in e["slots"]] if e else []

    def set(self, name, label, graph):
        """Put a graph object in a slot of an entry ('' empties it). The path is the game's:
        'blue/graph objects/gear/x.mgraphobject'."""
        e = self.by_name.get(name)
        idx = next((i for lab, i in e["slots"] if lab == label), None) if e else None
        if idx is None:
            raise ItemMapError(f"{name} has no slot '{label}'")
        self.toks[idx] = ('"' + clean_graph(graph)).encode("utf-8", "surrogateescape")

    def data(self):
        return b"\x00".join(self.toks)


def clean_graph(graph):
    """A slot's graph object as it is written ('' for none), or ItemMapError saying what is wrong."""
    graph = (graph or "").strip().replace("\\", "/")
    if graph and not graph.lower().endswith(".mgraphobject"):
        raise ItemMapError("a slot holds a .mgraphobject (or nothing)")
    if graph and graph.split("/", 1)[0].lower() not in GAME_TOPS:
        raise ItemMapError("the path has to start at a game folder (blue/..., dlc1/...): that is how the game finds the file")
    if "\x00" in graph or '"' in graph:
        raise ItemMapError("not a path")
    return graph


def read(path):
    with open(path, "rb") as fh:
        return ItemMap(fh.read(), path)


def save(m, path=None):
    """Writes it as juice_io.save does: read back first, the first replaced version kept as .bak,
    replaced in one step."""
    ItemMap(m.data())
    return juice_io.save(m, path or m.path)


_MAPLINE = re.compile(r"^[ \t]*myGraphObjectMapping\b[^\n]*\s=[ \t]*(\S+)", re.M)   # ('... < uid=X > = <entry> <id>')
_INCLUDE = re.compile(r'^\s*include\s+"?([^"\r\n]+?)"?\s*$', re.M)


_TITLE = re.compile(r'^[ \t]*myUIName\b[^\n]*?\btext = \\"((?:[^"\\\n]|\\.)*?)\\"', re.M)


def item_title(data):
    """The name the game shows for an item ("Hamarun's Legendary Chestguard"), from its myUIName
    line, or '' when it has none."""
    m = _TITLE.search(data.decode("utf-8", "replace"))
    return m.group(1).replace('\\"', '"').strip() if m else ""


def item_entry(data):
    """The mapping entry an item file's bytes name, or ''."""
    m = _MAPLINE.search(data.decode("utf-8", "replace"))
    return m.group(1) if m else ""


def graphs_of(data):
    """A mapping file's bytes -> [(graph path as written, entry, slot)] for every slot that holds one."""
    m = ItemMap(data)
    return [(g, e["name"], lab) for e in m.entries for lab, g in m.slots(e["name"]) if g]


def read_item(path):
    """An item file -> {"name": the item's name, "entry": the mapping entry it names or '',
    "title": the name the game shows for it, "maps": [the mapping files it includes, as game paths]}."""
    with open(path, "rb") as fh:
        data = fh.read()
    text = data.decode("utf-8", "replace")
    m = _MAPLINE.search(text)
    maps = [p.strip() for p in _INCLUDE.findall(text) if MAP_WORD in p.lower()]
    return {"name": os.path.splitext(os.path.basename(path))[0], "title": item_title(data), "entry": m.group(1) if m else "", "maps": maps}


def find_map(item_path, info=None):
    """The mapping file on disk that holds the item's entry: its included mapping files, looked for
    under the game folder the item is in. -> (path or None, [where it looked])."""
    info = info or read_item(item_path)
    root = game_root(item_path)
    tried = []
    if not root:
        return None, tried
    hit = None
    for rel in info["maps"]:
        p = os.path.join(root, rel.replace("/", os.sep))
        tried.append(p)
        if not os.path.isfile(p):
            continue
        try:
            if info["entry"] and info["entry"] in read(p).by_name:
                return p, tried
        except (OSError, ItemMapError):
            continue
        hit = hit or p
    return hit, tried
