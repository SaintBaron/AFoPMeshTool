"""mgraph.py - reads, edits and writes .mgraphobject files for the AFoP Mesh Tool.

No Blender here: the panel and operators in __init__.py call into this. The file format work is done
by ffbv2.py (bundled next to this file), which reads an ffBV2 graph into its authored SJSON text
(and checks that edited text still compiles). Editing goes through ffbv2's GraphDoc (nodes, fields,
connections), so nothing is patched in place: names can change length, nodes can be added and
removed, and the file is rebuilt properly.

What it does:
  * GraphFile: one graph object - its nodes, fields, pins and constants, its settings
    (graphTypeSpecific), whole-file text editing, checks, and saving as SJSON text.
  * sync_model(): after an .mmb export, keeps every mesh node that shows that model in step with it -
    MeshName after a mesh rename, ModelFile after a file rename, the bounds after the geometry
    changed (rebased: the game's values moved by the change), nodes removed for a removed mesh and
    put back when the mesh is reverted.
  * add_mesh_node(): a node for a mesh the graph doesn't show yet, copied from one that it does.
  * set_textures(): textures the user picked for a mesh, each put in the right slot of its nodes -
    by matching the file name's ending (_d, _n, _m...) to the texture the slot has now, or to the
    slot's name in the shader (when the user pointed the tool at the .mshader files).

Graphs are always written as .mgraphobject files holding SJSON text (told apart from binary ones
by their contents, never by name): a text graph over itself, a binary one as '<name>_MOD.mgraphobject'
next to it (or in its place with 'Overwrite existing file'). A baked graph is edited as its
authored copy. Everything works on the files the user picks: nothing here looks for an extraction folder or any
other tool's files.
"""

import collections
import os
import re

try:
    from . import dest as DEST
    from . import ffbv2 as F
except ImportError:          # (tests import this file on its own)
    import dest as DEST
    import ffbv2 as F

MESH_TYPES = ("prefab:MeshSkinned", "prefab:MeshNormal")
GRAPH_EXT = ".mgraphobject"
_MOD_RE = re.compile(r"^(.*?)_MOD\d*$")

# Names for the fixed pins of mesh nodes (from ffbv2_assets.py, Pandora Paint: the game's own wiring
# and the rules that reproduce its data). Shader pins (9000+) show their number and value type.
FIXED_PINS = {
    "prefab:MeshNormal": {
        1: "World Prop Location", 2: "Translation", 3: "Rotation (Euler degrees, y-x-z)", 4: "Scale",
        1000: "Visible", 1001: "Cast Shadows", 1003: "Two Sided (likely)", 1010: "LOD Preset",
        1011: "Weather Mask", 1013: "Should Only Cast Shadows", 1014: "First Person",
        1021: "Raytracing Material",
    },
    "prefab:MeshSkinned": {
        0: "Visibility", 1: "Skeleton", 4: "Cast Shadows", 12: "LOD Preset", 14: "Weather Mask",
        16: "Should Only Cast Shadows", 17: "First Person", 23: "Raytracing Material",
    },
}

# what the unnamed fixed pins are seen to hold (spec 6.3; ffbv2_assets.FIXED_PIN_NOTES): shown with
# the pin number, so nobody mistakes a guess for a name
FIXED_PIN_NOTES = {
    "prefab:MeshNormal": {
        1002: "bool: foliage, moss, waterfalls", 1006: "bool: waterfalls, cliffs, level meshes",
        1009: "bool: moss, canopies, bark, shadow proxies", 1012: "float, rare (32000, 3200, -5)",
        1015: "bool: foliage, canopies", 1016: "bool: cliffs, rock", 1017: "bool: ash foliage, leaves",
        1018: "always false", 1020: "float 0 / 0.5 / 1, foliage", 1022: "bool, almost always true",
        1024: "always false", 1025: "always false",
    },
    "prefab:MeshSkinned": {
        2: "float3, (0, 1.5, 0) on hair / Kuru; not the bounds", 3: "float (0, 15, 5, 3, 10); not the bounds",
        5: "bool: gear, eyes, hair", 6: "bool: gear, hair, weapons", 11: "bool: gear",
        19: "bool: characters, gear, weapons", 24: "bool: gear, characters, weapons",
    },
}

# value types a constant can hold (the game's own), and what a new constant on a shader pin takes
VALUE_TYPES = ("bool", "float", "float2", "float3", "float4", "integer", "texture", "string", "LOD Preset")


# ---- small helpers ------------------------------------------------------------------------------
def norm(path):
    return (path or "").replace("\\", "/").strip().lower()


# Files the tool keeps a .bak of when it replaces them: a '<name>.<ext>.bak' opens as a <ext> file and
# stands for '<name>.<ext>' - its model, its game path, where its edits are written. The .bak itself is
# never written to.
BAK_TYPES = (".mmb", ".mgraphobject", ".mcompoundnode", ".anim", ".mreflex", ".juice", ".mcloth")


def real_of_bak(path):
    """'x.mgraphobject.bak' -> 'x.mgraphobject' (the file it is a backup of); any other path as it is."""
    p = path or ""
    if p.lower().endswith(".bak") and p[:-4].lower().endswith(BAK_TYPES):
        return p[:-4]
    return path



def strip_mod(stem):
    """'head_MOD' / 'head_MOD2' -> 'head'."""
    m = _MOD_RE.match(stem or "")
    return m.group(1) if m else (stem or "")


def mod_path(path, on=True):
    """The path with '_MOD' at the end of the file's name (before its ending), or without it:
    'x.juice' <-> 'x_MOD.juice'. A name that already has it isn't given a second."""
    d, base = os.path.split(path)
    stem, ext = os.path.splitext(base)
    if not stem:
        return path
    return os.path.join(d, strip_mod(stem) + ("_MOD" if on else "") + ext)


def same_game_file(a, b):
    """Whether two files on disk are the same file to the game: the same path from the game's
    folders, a _MOD at the end of the name aside. None when `a` isn't under a game folder at all."""
    ra, rb = DEST.game_path(mod_path(a, False)), DEST.game_path(mod_path(b, False))
    if not ra:
        return None
    return bool(rb) and ra.lower() == rb.lower()


def model_stem(path):
    """The model a path names, as the graph would: file stem without any _MOD suffix, lower case."""
    return strip_mod(os.path.splitext(os.path.basename(real_of_bak(path or "").replace("\\", "/")))[0]).lower()


def is_text_file(path):
    """A graph object written as readable SJSON text (the game has some, and edited graphs are
    written that way) rather than an ffBV2 binary. Told by the contents: both are .mgraphobject."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(4)
    except OSError:
        return False
    return not head.startswith(b"\xffBV2")



def text_path(path, overwrite=False):
    """Where a graph's edits are written - always a .mgraphobject holding SJSON text, in the graph's
    place (the replaced file kept once as .bak); a .bak's edits go to the file it backs up."""
    return real_of_bak(path)                   # (always in place now - a .bak's edits go to the file it backs up)


def working_path(path):
    """The file to open for a graph: the '<name>_MOD.mgraphobject' text graph next to a binary one
    when there is one (earlier edits live there), else the file itself."""
    # (older versions wrote edits to '<name>_MOD.mgraphobject' and opened that copy in its place; no
    # _MOD copies are made or picked up any more: the file itself is edited, its original kept as .bak)
    return path


def binary_of(path):
    """The game's binary graph a text graph was made from: '<name>.mgraphobject' next to a
    '<name>_MOD.mgraphobject', or the '.bak' a binary was kept as when it was overwritten. None if
    neither is there."""
    stem, ext = os.path.splitext(path)
    cands = [path + ".bak"]
    m = _MOD_RE.match(os.path.basename(stem))
    if m:
        cands.insert(0, os.path.join(os.path.dirname(path), m.group(1) + ext))
    for c in cands:
        if os.path.isfile(c) and not is_text_file(c):
            return c
    return None


def plain_bounds(points):
    """The 'plain' bounds of a mesh (its LOD0 vertices, game space): AABB, its centre, the farthest
    vertex from the centre, and the farthest AABB corner from the vertical axis. None for an empty
    or zeroed-out mesh."""
    P = [tuple(map(float, p)) for p in points or ()]
    if not P or all(abs(c) < 1e-12 for p in P for c in p):
        return None
    lo = [min(p[i] for p in P) for i in range(3)]
    hi = [max(p[i] for p in P) for i in range(3)]
    c = [(lo[i] + hi[i]) / 2 for i in range(3)]
    sphere = max(((p[0] - c[0]) ** 2 + (p[1] - c[1]) ** 2 + (p[2] - c[2]) ** 2) ** 0.5 for p in P)
    cyl = max((x * x + z * z) ** 0.5 for x in (lo[0], hi[0]) for z in (lo[2], hi[2]))
    return {"min": lo, "max": hi, "center": c, "sphere": sphere, "cylinder": cyl}


def is_float_word(t):
    """Whether number text compiles to a float: number kind is lexical (spec 3.4) - a '.', an
    exponent, inf / nan or -0 make a float; anything else is an int."""
    t = (t or "").strip().lower()
    return bool(re.search(r"[.e]|inf|nan", t)) or t == "-0"


def _f32(v):
    import struct
    return struct.unpack("<f", struct.pack("<f", float(v)))[0]


def f32_text(v):
    """A float as the game stores it (32-bit), printed as ffbv2 prints the floats it reads; a whole
    value gets '.0' so it stays a float when compiled (the game prints whole floats bare, which
    would compile as an int - spec 3.2 / 3.6)."""
    s = F._dw_g8(_f32(v))
    return s if is_float_word(s) else s + ".0"


def f32_vec(vals):
    """A float vector's words: '.0' added only when every component is whole (the tool's rule,
    spec 3.2: one non-whole component already makes the vector a float vector)."""
    words = [F._dw_g8(_f32(x)) for x in vals]
    return words if any(is_float_word(w) for w in words) else [w + ".0" for w in words]


def _f32_word(t):
    """Number text the user typed, as the stored float would read back (whole numbers and anything
    that isn't a plain float literal unchanged)."""
    if re.match(r"^[-+]?(\d+\.\d*|\.\d+|\d+(\.\d*)?[eE][-+]?\d+)$", t):
        return F._dw_g8(_f32(float(t)))
    return t


# ---- tree values <-> text -----------------------------------------------------------------------
def value_kind(v):
    """'file' / 'str' / 'bool' / 'num' / 'vec' / 'block' / 'word' for a tree value."""
    if v is None:
        return "none"
    if v[0] == "str":
        return "file" if v[2] == "F" else "str"
    if v[0] == "w":
        if v[1] in ("true", "false"):
            return "bool"
        try:
            float(v[1].lstrip("l"))
            return "num"
        except ValueError:
            return "word"
    if v[0] == "V":
        return "vec"
    return "block"


def value_text(v):
    """A tree value as one line of text for the panel."""
    k = value_kind(v)
    if k in ("file", "str"):
        return v[1]
    if k in ("bool", "num", "word"):
        return v[1]
    if k == "vec":
        return " ".join(v[1])
    if k == "block":
        n = len(v[1]) if isinstance(v[1], list) else 0
        return f"{{ {n} entr{'y' if n == 1 else 'ies'} }}"
    return ""


def parse_value(text, like=None, value_type=None):
    """Text from the panel -> a tree value of the same kind as `like` (or for a constant of
    `value_type`). Raises ValueError with a message for text that doesn't fit."""
    raw = (text or "").replace("\r", "").replace("\n", "")
    t = raw.strip()
    k = value_kind(like) if like is not None else None
    if value_type:
        k = {"bool": "bool", "texture": "file", "string": "str", "LOD Preset": "str"}.get(
            value_type, "vec" if value_type in ("float2", "float3", "float4") else "num")
        want = {"float2": 2, "float3": 3, "float4": 4}.get(value_type)
    else:
        want = len(like[1]) if k == "vec" else None
    # float or int: by the constant's value type, else by what the field holds now (a float field
    # stays a float even when the new value is whole: '1' -> '1.0')
    if value_type:
        as_float = value_type in ("float", "float2", "float3", "float4") or None
        if value_type == "integer":
            as_float = False
    elif like is not None and like[0] == "w":
        as_float = is_float_word(like[1])
    elif like is not None and like[0] == "V":
        as_float = any(is_float_word(x) for x in like[1])
    else:
        as_float = None
    if k == "block":
        raise ValueError("a block can only be changed in the text editor (Edit as Text)")
    if k == "bool":
        low = t.lower()
        if low in ("true", "1", "yes", "on"):
            return ("w", "true")
        if low in ("false", "0", "no", "off"):
            return ("w", "false")
        raise ValueError(f"'{t}' is not true or false")
    if k == "num":
        try:
            float(t)
        except ValueError:
            raise ValueError(f"'{t}' is not a number")
        if value_type == "integer" and not re.match(r"^-?\d+$", t):
            raise ValueError(f"'{t}' is not a whole number")
        if as_float:
            return ("w", f32_text(float(t)))
        return ("w", _f32_word(t))
    if k == "vec":
        parts = [p for p in re.split(r"[\s,]+", t) if p]
        try:
            [float(p) for p in parts]
        except ValueError:
            raise ValueError(f"'{t}' is not a list of numbers")
        if want and len(parts) != want:
            raise ValueError(f"needs {want} numbers, got {len(parts)}")
        if not parts:
            raise ValueError("needs at least one number")
        if as_float or (as_float is None and any(is_float_word(p) for p in parts)):
            return ("V", f32_vec([float(p) for p in parts]))
        if any(not re.match(r"^-?\d+$", p) for p in parts):     # an int vector given decimals
            return ("V", f32_vec([float(p) for p in parts]))
        return ("V", parts)
    if k == "file":
        return ("str", t.replace("\\", "/"), "F")
    if k == "word":
        return ("w", t)
    # a string keeps its spaces: the game's own values can start with one (" Characters Gear")
    return ("str", raw, like[2] if like is not None and like[0] == "str" else "")


def _vec(v):
    if v and v[0] == "V":
        try:
            return [float(x) for x in v[1]]
        except ValueError:
            return None
    return None


def _num(v):
    if v and v[0] == "w":
        try:
            return float(v[1])
        except ValueError:
            return None
    if v and v[0] == "V" and len(v[1]) == 1:
        try:
            return float(v[1][0])
        except ValueError:
            return None
    return None


def _sval(v):
    return v[1] if v and v[0] in ("str", "w") else None


# ---- one graph object ---------------------------------------------------------------------------
class GraphFile:
    """A graph object opened for editing, from a binary .mgraphobject (an authored or a baked one: a
    baked graph is edited as its authored copy) or a text one, and always written as a
    .mgraphobject holding SJSON text (see text_path)."""

    def __init__(self, path, variant=True):
        self.path = working_path(path) if variant else path
        self.dirty = False
        self.reload()

    # -- loading / saving ---------------------------------------------------------------------------
    def reload(self):
        with open(self.path, "rb") as fh:
            raw = fh.read()
        self.raw = raw
        self.source_form = "binary" if raw[1:4] == b"BV2" else "text"
        doc = F.GraphDoc.from_bytes(raw, self.path)
        self.baked = bool(doc.compiled)        # (its authored copy is what is edited and written)
        self.readonly = None
        self.out = text_path(self.path)
        self.doc = doc
        self.dirty = False
        self._shipped = self._id_state()       # (what the file came with: the game's own files can have these)
        self._remember(self.path, raw)

    def _remember(self, path, data):
        """What a file held when this graph last read or wrote it (its SHA-256), and its stat."""
        import hashlib
        if not hasattr(self, "_seen"):
            self._seen = {}
        self._seen[os.path.normcase(os.path.abspath(path))] = hashlib.sha256(data).hexdigest()
        try:
            st = os.stat(path)
            self.stat = (st.st_mtime_ns, st.st_size)
        except OSError:
            self.stat = None

    def changed_on_disk(self, path=None):
        """Whether a file this graph read or wrote holds something else now (another editor, a tool,
        a restore). A file it never saw isn't 'changed'."""
        import hashlib
        p = os.path.normcase(os.path.abspath(path or self.path))
        known = getattr(self, "_seen", {}).get(p)
        if known is None or not os.path.isfile(p):
            return False
        with open(p, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest() != known

    def data(self):
        """The SJSON text as it would be written now (bytes)."""
        self.doc.canonical_ids()
        return self.doc.text().encode("utf-8", "surrogateescape")

    def validate_text(self, text):
        """Raises ValueError if the text won't parse or won't compile to a graph."""
        try:
            F.sjson_strict(text if text.endswith("\n") else text + "\n")
        except Exception as e:                 # noqa: BLE001
            raise ValueError(f"the text doesn't parse: {e}")
        try:
            F.sj_compile(text)
        except Exception as e:                 # noqa: BLE001
            raise ValueError(f"the text parses but won't compile to a graph: {e}")

    def save(self, path=None, backup=True, overwrite=False):
        """Writes the graph as SJSON text to `path` (default: text_path - over a text graph, else a
        _MOD copy, or over the binary with `overwrite`) after checking it. A '.bak' of a file about to
        be overwritten is kept once (an older .bak is never replaced). -> the path written. Raises
        ValueError if the graph has errors."""
        errors = [m for lvl, m in self.check() if lvl == "error"]
        if errors:
            raise ValueError("not saved, the graph has errors: " + "; ".join(errors[:4]))
        data = self.data()
        self.validate_text(data.decode("utf-8", "surrogateescape"))
        path = path or text_path(self.path, overwrite)
        if self.changed_on_disk(path):
            raise ValueError(f"not saved: {os.path.basename(path)} was changed on disk since it was read "
                             "(by another editor or tool). Reload it, then make the change again - nothing "
                             "was overwritten")
        if backup and os.path.isfile(path) and not os.path.isfile(path + ".bak"):
            with open(path, "rb") as fh:
                old = fh.read()
            with open(path + ".bak", "wb") as fh:
                fh.write(old)
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        self.path = self.out = path
        self.raw = data
        self.source_form = "text"
        self.dirty = False
        self._remember(path, data)
        return path

    # -- text ---------------------------------------------------------------------------------------
    def text(self):
        return self.doc.text()

    def set_text(self, text):
        """Replaces the whole graph with edited SJSON text. Raises ValueError (with the parser's
        message) if it doesn't parse or doesn't compile."""
        try:
            doc = F.GraphDoc(text)
        except Exception as e:                 # noqa: BLE001
            raise ValueError(f"the text doesn't parse: {e}")
        self.validate_text(doc.text())
        self.doc = doc
        self.dirty = True

    def _id_state(self):
        """-> (ids used more than once, whether the id counter is behind the highest id)."""
        try:
            ids = self.doc.all_ids()
            seen, dup = set(), set()
            for i in ids:
                (dup if i in seen else seen).add(i)
            return frozenset(dup), bool(ids) and self.doc.last_id() < max(ids)
        except Exception:                      # noqa: BLE001
            return frozenset(), False

    def check(self):
        """[(level, message)]: 'error' would break the file, 'warn' is unusual for the game.
        Some of the game's own graphs come with an id used in two of their nested graphs, or with an
        id counter behind their highest id. The game loads them, so what a file came with is a
        warning; only what an edit added is an error."""
        was_dup, was_low = getattr(self, "_shipped", (frozenset(), False))
        now_dup, _low = self._id_state()
        out = []
        for lvl, msg in self.doc.check():
            if lvl == "error" and msg.startswith("duplicate node ids"):
                new = sorted(now_dup - was_dup)
                if new:
                    out.append(("error", "duplicate node ids %s" % new[:10]))
                if now_dup & was_dup:
                    out.append(("warn", "as the file came: %d node id(s) used in more than one of its nested graphs" % len(now_dup & was_dup)))
            elif lvl == "error" and msg.startswith("lastNodeId") and was_low:
                out.append(("warn", "as the file came: " + msg))
            else:
                out.append((lvl, msg))
        return out

    # -- reading --------------------------------------------------------------------------------------
    def ids(self):
        return self.doc.ids()

    def node(self, nid):
        return self.doc.node(nid) or {}

    def type(self, nid):
        return self.doc.type(nid) or ""

    def is_mesh(self, nid):
        return self.type(nid) in MESH_TYPES

    def _mesh_index(self):
        """The mesh nodes, in id order, by model and by (model, mesh name): built once per revision
        of the graph (a node added or removed, or a field set), not walked again for every lookup."""
        d = self.doc
        try:
            sig = (d.__dict__.get("_gen", 0), d.__dict__.get("_fgen", 0), len(d._nodes_list()))
        except Exception:                      # noqa: BLE001 (a document without these: no index kept)
            sig = None
        c = self.__dict__.get("_mix")
        if sig is not None and c is not None and c[0] is d and c[1] == sig:
            return c[2]
        meshes, by_model, by_name = [], {}, {}
        for i in self.ids():
            if not self.is_mesh(i):
                continue
            n = self.node(i)
            st = model_stem(_sval(n.get("ModelFile")))
            meshes.append(i)
            by_model.setdefault(st, []).append(i)
            by_name.setdefault((st, _sval(n.get("MeshName")) or ""), []).append(i)
        ix = (meshes, by_model, by_name)
        if sig is not None:
            self._mix = (d, sig, ix)
        return ix

    def mesh_nodes(self):
        return list(self._mesh_index()[0])

    def nodes_for_model(self, stems):
        """Mesh nodes whose ModelFile is one of these models (stems as model_stem gives them)."""
        stems = {s.lower() for s in stems if s}
        by_model = self._mesh_index()[1]
        hits = [i for s in stems for i in by_model.get(s, ())]
        return sorted(set(hits)) if len(stems) > 1 else hits

    def mesh_nodes_named(self, stems, mesh_name):
        """Mesh nodes of these models drawing the mesh `mesh_name`, in id order."""
        by_name = self._mesh_index()[2]
        hits = [i for s in {s.lower() for s in stems if s} for i in by_name.get((s, mesh_name), ())]
        return sorted(set(hits))

    def label(self, nid):
        """A short description of a node for the node list."""
        n = self.node(nid)
        t = self.type(nid)
        short = t.split(":")[-1] if t else "?"
        if t in MESH_TYPES:
            return f"{short}: {_sval(n.get('MeshName')) or '?'}"
        if t == "native:Constant":
            v = n.get("value")
            vt = _sval(n.get("valueType")) or "?"
            txt = value_text(v)
            if value_kind(v) == "file":
                txt = os.path.basename(txt)
            return f"Constant {vt}: {txt}"[:80]
        for f in ("label", "name", "MeshName", "MMAFile", "filename"):
            if n.get(f) and value_kind(n.get(f)) in ("str", "file"):
                v = _sval(n.get(f))
                return f"{short}: {os.path.basename(v) if '/' in v else v}"[:80]
        return short

    def fields(self, nid):
        """[(name, text, kind)] of a node's own fields (not 'type')."""
        out = []
        for name, v in sorted(self.node(nid).items()):
            if name == "type":
                continue
            out.append((name, value_text(v), value_kind(v)))
        return out

    def pin_name(self, nid, pin):
        """A pin's name: the shader's label for a shader pin (when its .mshader is known), the game's
        wiring's name for a fixed pin, else its number."""
        pin = int(pin)
        if pin >= 9000:
            d = shader_slots(self, nid).get(pin)
            if d:
                return d.get("label") or d.get("name") or f"pin {pin}"
        name = FIXED_PINS.get(self.type(nid), {}).get(pin)
        if name:
            return name
        note = FIXED_PIN_NOTES.get(self.type(nid), {}).get(pin)
        return f"pin {pin} (unnamed: {note})" if note else f"pin {pin}"

    def pins(self, nid):
        """[(pin, name, source id, source pin, source description, constant value text, value type,
        kind)] for every wired input of a node, by pin. A constant's value can be edited in place."""
        out = []
        for a, sp, dp in sorted(self.doc.inputs(nid), key=lambda x: x[2]):
            src = self.node(a)
            st = self.type(a)
            if st == "native:Constant":
                v = src.get("value")
                out.append((dp, self.pin_name(nid, dp), a, sp, "Constant",
                            value_text(v), _sval(src.get("valueType")) or "", value_kind(v)))
            else:
                desc = self.label(a)
                if st == "native:GearInputs_Inside" and sp in GEAR_INPUTS:
                    desc = f"Gear input {sp}: {GEAR_INPUTS[sp]}"
                out.append((dp, self.pin_name(nid, dp), a, sp, desc, "", "", "link"))
        return out

    def settings(self):
        """[(name, text, kind)] of graphTypeSpecific - the graph's own settings (type, LOD preset...)."""
        g = self.doc._top("graphTypeSpecific")
        if not g or g[0] != "S":
            return []
        return [(k[1], value_text(v), value_kind(v)) for k, v in g[1] if k and k[0] == "k"]

    # -- editing --------------------------------------------------------------------------------------
    def _edit(self):
        if self.readonly:
            raise ValueError(self.readonly)
        self.dirty = True

    def set_field(self, nid, name, text):
        """Sets a node field from panel text, keeping its kind (a path stays a file path...)."""
        n = self.node(nid)
        if name not in n:
            raise ValueError(f"node {nid} has no field {name}")
        like = n[name]
        if self.type(nid) == "native:Constant" and name == "value":
            v = parse_value(text, like, _sval(n.get("valueType")))
        else:
            v = parse_value(text, like)
        self._edit()
        self.doc.set_field(nid, name, v)

    def set_setting(self, name, text):
        g = self.doc._top("graphTypeSpecific")
        if not g or g[0] != "S":
            raise ValueError("the graph has no graphTypeSpecific block")
        for i, (k, v) in enumerate(g[1]):
            if k == ("k", name):
                nv = parse_value(text, v)
                self._edit()
                g[1][i] = (k, nv)
                return
        raise ValueError(f"no setting {name}")

    def set_constant(self, cid, text):
        if self.type(cid) != "native:Constant":
            raise ValueError(f"node {cid} is not a constant")
        self.set_field(cid, "value", text)

    def duplicate(self, nid):
        """A copy of a node (with copies of the constants feeding it, so they can be changed apart;
        other inputs come from the same nodes). -> the new id."""
        self._edit()
        return self.doc.clone(nid, constants=True, outputs=False)[nid]

    def remove(self, nid):
        """Removes a node, its connections, and constants that fed only it. -> [ids removed]."""
        self._edit()
        return self.doc.remove_node(nid, orphans=True)

    def wire_constant(self, nid, pin, value_type, text):
        """Feeds a pin from a new constant (replacing what fed it). -> the constant's id."""
        v = parse_value(text, value_type=value_type)
        self._edit()
        self.unwire(nid, pin)
        cid = self.doc.add_node("native:Constant", {"value": v, "valueType": value_type})
        self.doc.connect(cid, 0, nid, int(pin))
        return cid

    def unwire(self, nid, pin):
        """Disconnects a pin; a constant left feeding nothing is removed. -> count disconnected."""
        self._edit()
        srcs = [a for a, _sp, dp in self.doc.inputs(nid) if dp == int(pin)]
        n = self.doc.disconnect(b=nid, dp=int(pin))
        for a in srcs:
            if self.type(a) == "native:Constant" and not self.doc.outputs(a) and a in self.doc._index():
                self.doc.remove_node(a, False)
        return n


# ---- shaders the user pointed the tool at ------------------------------------------------------------
class ShaderIndex:
    """.mshader files the user picked (files, or folders searched for them), found by file name: a
    mesh node's ShaderFile 'blue/shaders/PX_Basic.mshader' is the picked 'px_basic.mshader' wherever
    it is. Only names and pin declarations are read from them."""

    def __init__(self):
        self.files = {}
        self.sources = []
        self._decls = {}

    def set(self, paths=()):
        self.files.clear()
        self._decls.clear()
        self.sources = [p for p in paths if p and os.path.exists(p)]
        for p in self.sources:
            if os.path.isdir(p):
                for dp, _dn, fn in os.walk(p):
                    for f in fn:
                        if f.lower().endswith(".mshader"):
                            self.files.setdefault(f.lower(), os.path.join(dp, f))
            elif p.lower().endswith(".mshader"):
                self.files[os.path.basename(p).lower()] = p
        return len(self.files)

    def __len__(self):
        return len(self.files)

    def decls(self, ref):
        """The pins a shader declares ([decl] as ffbv2.shader_pin_decls gives them), or None."""
        k = os.path.basename(norm(ref))
        if not k:
            return None
        if k not in self._decls:
            p = self.files.get(k)
            d = None
            if p:
                try:
                    with open(p, encoding="utf-8", errors="replace") as fh:
                        d = F.shader_pin_decls(fh.read())
                except OSError:
                    d = None
            self._decls[k] = d
        return self._decls[k]


SHADERS = ShaderIndex()


def shader_slots(gf, nid, shaders=None):
    """{pin: decl} for a mesh node's shader pins, numbered by the game's rule (9000 + 10000 for the
    vertex shader + 1000 for a value rather than a texture + the shader's pinId; 99.6% of the game's
    1.39M shader-pin uses). Empty when the shaders aren't known."""
    shaders = shaders or SHADERS
    n = gf.node(nid)
    t = gf.type(nid)
    base = 10000 if (t in F._SH_UI_TYPES or t.startswith("UIPrefab:")) else 9000
    out = {}
    for field in ("ShaderFile", "shader", "VertexShaderFile", "vertexshader"):
        ref = _sval(n.get(field))
        decls = shaders.decls(ref) if ref else None
        if ref and decls is None:              # not among the picked shaders: the game folder the graph is in
            p = find_game_file(gf.path, ref)
            if p:
                shaders.files[os.path.basename(norm(ref))] = p
                shaders._decls.pop(os.path.basename(norm(ref)), None)
                decls = shaders.decls(ref)
        for d in decls or ():
            if d.get("section") not in ("pixel", "vertex"):
                continue
            off = base + (0 if d["section"] == "pixel" else 10000) + (0 if d["kind"] == "sampler" else 1000)
            out[off + d["pinId"]] = dict(d, shader=ref, valueType=F._sh_valuetype(d["type"]))
    return out


_game_file_cache = {}
# set by game_ui: fn(near, game path) -> path or None. Pulls a game file that isn't among the loose
# files out of the game (through the user's Tsaheylu Extractor), into the folder `near` sits in.
GAME_PULL = [None]


def find_game_file(near, rel):
    """A game file by its game path ('blue/shaders/x.mshader'), looked for under the game folder
    that `near` (a file in it, e.g. the graph) sits in - whatever the letter case on disk. -> path
    or None."""
    key = (os.path.dirname(near or ""), norm(rel))
    if key in _game_file_cache:
        return _game_file_cache[key]
    out = None
    parts = [x for x in (rel or "").replace("\\", "/").split("/") if x]
    d = os.path.dirname(os.path.abspath(near)) if near else ""
    roots = []
    while d and d != os.path.dirname(d):
        if os.path.basename(d).lower() in GAME_TOPS:
            roots.append(os.path.dirname(d))
        d = os.path.dirname(d)
    for root in roots:
        cur = root
        for part in parts:
            nxt = os.path.join(cur, part)
            if not os.path.exists(nxt):
                try:
                    hit = next((f for f in os.listdir(cur) if f.lower() == part.lower()), None)
                except OSError:
                    hit = None
                nxt = os.path.join(cur, hit) if hit else None
            cur = nxt
            if cur is None:
                break
        if cur and os.path.isfile(cur):
            out = cur
            break
    if out is None and GAME_PULL[0] is not None and near:
        try:
            out = GAME_PULL[0](near, "/".join(parts))
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {e}")
    _game_file_cache[key] = out
    return out


# Shader values that change how a mesh looks beyond its textures. When a node first takes its colour
# texture from the user's material, the ones known to restyle the game's own texture are set so the
# new texture shows as it is; after that they are the user's (the panel's Look box).
#
# From a scan of the game's 3,197 .mshader files (2,376 declare pins, 3,611 different value names):
#   overlays - "Color Overlay" (269 shaders), "Tint" (136), "Overlay" (53), "Base Color Overlay" (44)...
#     are blended over the colour texture with Overlay / OverlayNoMask, where mid grey changes nothing
#     (their usual default: 0.5, or 0.50288647 = sRGB 188); the game's graphs set their own (0.86 on
#     the hunting spear: any texture comes out pale). A few shaders multiply instead (default 1 1 1),
#     or use the name for something else: the value set is the shader's own default when that is a
#     grey, and nothing when it is a colour or a single number.
#   detail - "Detail Strength" (167 shaders; default 1 on 130 of them, so the shader's default is not
#     "off"), "Detail Intensity" (84), "Detail Normal Strength" (39): how much of the detail normal map
#     (the old model's wood grain, say) shows. Off is 0.
#   "Fuzz Amount" (45 shaders): a cloth sheen. Off is 0.
LOOK_OVERLAY = ("color overlay", "colour overlay", "tint", "overlay", "base color overlay", "overlay color", "coloroverlay")
LOOK_OFF = ("detail strength", "detail intensity", "detail normal strength", "fuzz amount")

# what the user saved as a shader's own look: {shader file name, lower case: {label, lower case: text}}
# (kept by graph_ui in the tool's settings file; used before the rules above)
SHADER_LOOK = {}


def neutral_value(label, default_text):
    """The value of a look pin that leaves a texture as it is (see above), or None when it isn't one
    of those. -> [floats] (fewer than the pin has: the rest, a colour's alpha, is kept)."""
    lab = (label or "").strip().lower()
    if lab in LOOK_OFF:
        return [0.0]
    if lab in LOOK_OVERLAY:
        try:
            d = [float(x) for x in str(default_text).split()] if default_text not in (None, "") else []
        except ValueError:
            d = []
        if len(d) == 1:
            return None                        # (a strength, not a colour)
        if len(d) >= 3 and max(d[:3]) - min(d[:3]) > 1e-4:
            return None                        # (the shader's default is a colour of its own: left alone)
        if len(d) >= 3:
            return d[:3]                       # (the shader's own grey: 0.5 where it overlays, 1 where it multiplies)
        return [0.5, 0.5, 0.5]
    return None


def look_pins(gf, nid, shaders=None):
    """A mesh node's shader values that are plain constants (so they can be edited):
    [(pin, label, text, value type, constant id, the shader's default text or None, shader file name)],
    by pin."""
    slots = shader_slots(gf, nid, shaders)
    out = []
    if not slots:
        return out
    for p in gf.pins(nid):
        d = slots.get(p[0])
        if d is None or d.get("kind") == "sampler" or p[4] != "Constant":
            continue
        out.append((p[0], d.get("label") or d.get("name") or f"pin {p[0]}", p[5], p[6] or d.get("valueType") or "",
                    p[2], d.get("default"), os.path.basename(norm(d.get("shader") or ""))))
    return out


def set_look_value(gf, nid, pin, text):
    """Sets a constant shader value of one node (a constant other nodes use too is left to them: this
    node gets its own). -> the constant's id."""
    for p in gf.pins(nid):
        if p[0] == int(pin) and p[4] == "Constant":
            if len(gf.doc.outputs(p[2])) > 1:
                return gf.wire_constant(nid, pin, p[6], text)
            gf.set_constant(p[2], text)
            return p[2]
    raise ValueError(f"pin {pin} of node {nid} isn't fed by a constant")


def look_defaults(gf, nids, shaders=None):
    """Sets these nodes' look values: to what the user saved for the node's shader (SHADER_LOOK), else
    to the value that leaves a texture as it is (neutral_value); other values are not touched. Needs
    the node's .mshader (found in the graph's game folder or among the picked shaders); without it
    nothing is changed and the lines say so. -> [lines]."""
    lines = []
    for nid in nids:
        if not shader_slots(gf, nid, shaders):
            ref = _sval(gf.node(nid).get("ShaderFile")) or _sval(gf.node(nid).get("shader")) or "its shader"
            lines.append(f"node {nid}: {os.path.basename(ref)} wasn't found, so its look values (Color Overlay "
                         "can lighten or tint the texture) are left as the game set them")
            continue
        for pin, label, text, _vt, _cid, default, shader in look_pins(gf, nid, shaders):
            saved = SHADER_LOOK.get(shader, {}).get(label.strip().lower())
            try:
                cur = [float(x) for x in text.split()]
                want = [float(x) for x in saved.split()] if saved else neutral_value(label, default)
            except ValueError:
                continue
            if not want or len(want) > len(cur):
                continue
            new = want + cur[len(want):]
            if all(abs(a - b) < 1e-6 for a, b in zip(cur, new)):
                continue
            set_look_value(gf, nid, pin, " ".join(f32_text(x) for x in new))
            lines.append(f"node {nid}: {label} {' '.join(f'{x:g}' for x in cur)} -> {' '.join(f'{x:g}' for x in new)} "
                         + (f"(saved for {shader})" if saved else "(leaves the texture as it is)"))
    return lines


def missing_shaders(gf, nids, shaders=None):
    """Shader files these nodes name that the user hasn't pointed the tool at."""
    shaders = shaders or SHADERS
    out = []
    for nid in nids:
        for field in ("ShaderFile", "VertexShaderFile"):
            ref = _sval(gf.node(nid).get(field))
            if ref and shaders.decls(ref) is None and os.path.basename(ref) not in out:
                out.append(os.path.basename(ref))
    return out


# ---- textures --------------------------------------------------------------------------------------------
GAME_TOPS = DEST.GAME_TOPS
TEXTURE_EXTS = (".dds", ".png", ".tga")


def is_texture_pin(pin):
    pin = int(pin)
    return 9000 <= pin < 10000 or 19000 <= pin < 20000


def game_path(path, graph_path=None):
    """The path the game loads a file by ('blue/...'), from where it sits on disk: from its top
    folder (blue, snowdrop, dlc1-3, rogue) down. None when the file isn't under one (a path that
    doesn't start with one of those folders is nowhere the game looks)."""
    return DEST.game_path(real_of_bak(path))


def _tstem(path):
    b = os.path.basename(norm(path))
    for e in TEXTURE_EXTS:
        if b.endswith(e):
            return b[:-len(e)]
    return b


def _tsplit(path):
    """'blue/x/p_mouth_01_n.dds' -> ('p_mouth_01', 'n')"""
    st = _tstem(path)
    base, _, suf = st.rpartition("_")
    return (base, suf) if base else (st, "")


# words in a shader slot's name that go with a file-name ending (for slots with no texture yet)
SUFFIX_WORDS = {
    "d": ("color", "colour", "diffuse", "albedo", "base"), "diff": ("color", "colour", "diffuse", "albedo"),
    "diffuse": ("color", "colour", "diffuse", "albedo"), "albedo": ("color", "colour", "albedo"),
    "c": ("color", "colour"), "col": ("color", "colour"), "color": ("color", "colour"),
    "n": ("normal",), "nrm": ("normal",), "normal": ("normal",),
    "m": ("material",), "mat": ("material",), "material": ("material",),
    "h": ("height",), "height": ("height",), "disp": ("height", "displacement"),
    "mask": ("mask",), "msk": ("mask",), "r": ("region",), "regions": ("region",),
    "e": ("emiss", "biolum", "glow"), "em": ("emiss", "biolum", "glow"), "emissive": ("emiss", "biolum", "glow"),
    "a": ("alpha", "opacity"), "alpha": ("alpha", "opacity"), "o": ("opacity", "alpha"), "ao": ("occlusion",),
}


def texture_slots(gf, nid, shaders=None):
    """[{pin, label, path, source, cid}] for a mesh node's texture slots: those wired (a texture
    constant, or a link from another node, e.g. the character's customisation) and, when the shader
    is known, those it declares with nothing wired (the shader's default texture applies)."""
    decl = shader_slots(gf, nid, shaders)
    wired = {}
    for a, sp, dp in gf.doc.inputs(nid):
        if not is_texture_pin(dp):
            continue
        n = gf.node(a)
        if gf.type(a) == "native:Constant":
            v = n.get("value")
            wired[dp] = {"source": "constant", "cid": a, "path": _sval(v) if value_kind(v) == "file" else None}
        else:
            wired[dp] = {"source": "link", "cid": a, "path": None, "from": gf.label(a)}
    pins = sorted(set(wired) | {p for p, d in decl.items() if d.get("kind") == "sampler"})
    out = []
    for p in pins:
        d = decl.get(p) or {}
        w = wired.get(p) or {"source": "none", "cid": None, "path": None}
        out.append(dict(w, pin=p, label=d.get("label") or d.get("name") or f"pin {p}", default=d.get("default")))
    return out


def _label_score(label, words):
    """How well a shader slot's name fits a file ending's words: 3 the plain slot ('Color',
    'Normal', 'Normal Texture', 'Base Color'), 1 a named variant ('Sarentu Scar Normal'), 0.5 a
    detail slot, 0 no fit."""
    l = (label or "").lower().strip()
    if not words or l.startswith("pin "):
        return 0
    if l in words or any(l in (w + " texture", w + " map", "base " + w) for w in words):
        return 3
    if any(w in l for w in words):
        return 0.5 if "detail" in l else 1
    return 0


def _tail2(path):
    st = _tstem(path).split("_")
    return "_".join(st[-2:]) if len(st) > 2 else None


# when a node's shader isn't known: the texture pins nearly every character / prop shader in the game
# declares first (Color 101, Normal 102, Material 103 - px_basic, the gear, face, teeth, eye shaders)
DEFAULT_PIN_ROLES = {9101: "d", 9102: "n", 9103: "m"}


# a shader's one all-purpose texture slot (240 of the game's shaders call their first texture just
# "Texture"): it takes a colour texture when no slot is named for colour
PLAIN_TEXTURE_LABELS = ("texture", "main texture", "tex", "ui texture", "uitexture")
COLOUR_ROLES = ("d", "diff", "diffuse", "albedo", "c", "col", "color", "colour", "base", "basecolor", "bc")


def _fit_score(slot, role, words):
    sc = _label_score(slot["label"], words)
    if sc == 0 and role in COLOUR_ROLES and (slot["label"] or "").strip().lower() in PLAIN_TEXTURE_LABELS:
        sc = 0.75
    if sc == 0 and slot["label"].startswith("pin ") and DEFAULT_PIN_ROLES.get(slot["pin"]) == role:
        sc = 2
    return sc


def plan_textures(slots, files, roles=None, override_links=False):
    """Which slot each picked file goes in. In order:
      * the slot whose texture has the same name (a texture remade under its own name), or the same
        last two parts ('..._workbench_m');
      * a slot whose texture has the same ending (_d, _n, _m...). With the shader known, the slot
        whose name fits the ending best ('Normal' before 'Sarentu Scar Normal' before 'Detail Normal');
        then the slot whose texture belongs to the mesh's main set (p_mouth_01_n rather than a shared
        detail normal); then the lowest pin;
      * a slot with nothing wired that the shader names for the ending ('Color' for _d).
    Slots set by another node (a link: e.g. the character's customisation) are left alone, and a
    file whose proper slot is one of them isn't put elsewhere instead - unless `override_links`
    (textures the user attached to the mesh's own material): then the file takes that slot, the
    link replaced by the texture. Without the shader, a file isn't put in a slot outside the mesh's
    main set when the node has such linked slots.
    -> ({pin: file}, [files not placed], [notes])."""
    main = collections.Counter(_tsplit(s["path"])[0] for s in slots if s["path"])
    main_base = main.most_common(1)[0][0] if main and main.most_common(1)[0][1] > 1 else None
    known = any(not s["label"].startswith("pin ") for s in slots)
    links = [s for s in slots if s["source"] == "link"]
    taken = {}
    left = []
    notes = []

    def first_pass(f):
        return 0 if any(s["path"] and (_tstem(s["path"]) == _tstem(f) or (_tail2(f) and _tail2(s["path"]) == _tail2(f)))
                        for s in slots) else 1

    roles = roles or {}
    for f in sorted(files, key=first_pass):
        stem = _tstem(f)
        base, suf = _tsplit(f)
        if roles.get(f):                      # the role it plays in its Blender material decides; the
            suf = roles[f]                    # file's ending only when it isn't plugged into anything known
        words = SUFFIX_WORDS.get(suf, ())
        if override_links and words:
            cand = [s for s in slots if s["pin"] not in taken and s["source"] != "none"
                    and (s["source"] == "link" or (s["path"] and _tsplit(s["path"])[1] == suf)
                         or _fit_score(s, suf, words) >= 1)]
            cand.sort(key=lambda s: (-_fit_score(s, suf, words),
                                     0 if s["path"] and _tsplit(s["path"])[1] == suf else 1,
                                     0 if main_base and s["path"] and _tsplit(s["path"])[0] == main_base else 1,
                                     s["pin"]))
            cand = [s for s in cand if _fit_score(s, suf, words) >= 1 or (s["path"] and _tsplit(s["path"])[1] == suf)]
            if cand:
                taken[cand[0]["pin"]] = f
                continue
        free = [s for s in slots if s["pin"] not in taken and s["source"] != "link"]
        hit = [s for s in free if s["path"] and _tstem(s["path"]) == stem]
        if not hit and _tail2(f):
            hit = [s for s in free if s["path"] and _tail2(s["path"]) == _tail2(f)]
        why = None
        if not hit and suf:
            same = [s for s in free if s["path"] and _tsplit(s["path"])[1] == suf]
            best_c = max((_label_score(s["label"], words) for s in same), default=0)
            best_l = max(((_label_score(s["label"], words), s) for s in links), default=(0, None), key=lambda x: x[0])
            if best_l[0] >= 3 and best_l[0] > best_c:
                why = (f"'{best_l[1]['label']}' is set by {best_l[1].get('from', 'another node')} "
                       "(e.g. the character's customisation), left alone")
            elif known and words and same and best_c == 0:
                why = f"no slot for '_{suf}' here (slots: {', '.join(s['label'] for s in free)})"
            else:
                same.sort(key=lambda s: (-_label_score(s["label"], words),
                                         0 if main_base and _tsplit(s["path"])[0] == main_base else 1, s["pin"]))
                if same and not known and links and not (main_base and _tsplit(same[0]["path"])[0] == main_base):
                    why = "point the tool at this mesh's .mshader files to place it (the node's other slots are set elsewhere)"
                else:
                    hit = same[:1]
        if not hit and not why and words:
            cand = [s for s in free if s["source"] == "none" and _label_score(s["label"], words) >= 1]
            hit = sorted(cand, key=lambda s: (-_label_score(s["label"], words), s["pin"]))[:1]
        if hit:
            taken[hit[0]["pin"]] = f
        else:
            left.append(f)
            if why:
                notes.append(f"{os.path.basename(f)}: {why}")
    return taken, left, notes


def _slot_fits(slot, role):
    words = SUFFIX_WORDS.get(role, ())
    if slot["source"] == "link":
        return False
    if slot["path"] and _tsplit(slot["path"])[1] == role:
        return True
    return _label_score(slot["label"], words) >= 1


def template_for_roles(gf, by_name, roles, prefer=None, shaders=None):
    """The node to copy for a new mesh whose material has textures for these roles: the mesh whose
    shader has the most slots for them (a texture kind the shader has no slot for would do nothing),
    then the preferred mesh, then the one drawn in the fewest passes. -> node id or None."""
    best = None
    for name, nids in by_name.items():
        if not nids:
            continue
        slots = texture_slots(gf, nids[0], shaders)
        fit = sum(1 for r in set(roles) if any(_slot_fits(sl, r) for sl in slots))
        key = (fit, name == prefer, -len(nids))
        if best is None or key > best[0]:
            best = (key, nids[0])
    return best[1] if best else None


def own_texture_pins(gf, nids, keep_bases=(), shaders=None):
    """{(node, pin): path} of the texture slots holding the mesh's own set (its main texture base:
    e.g. the old spear's _n and _m), not shared detail maps - the maps made for the old geometry's
    UVs. Bases in `keep_bases` (the user's own files) are left out."""
    out = {}
    for nid in nids:
        slots = texture_slots(gf, nid, shaders)
        bases = collections.Counter(_tsplit(s["path"])[0] for s in slots if s["path"] and s["source"] == "constant")
        if not bases:
            continue
        main, n = bases.most_common(1)[0]
        if n < 2 or main in keep_bases:
            continue
        for s in slots:
            if s["source"] == "constant" and s["path"] and _tsplit(s["path"])[0] == main:
                out[(nid, s["pin"])] = s["path"]
    return out


# What the game's own graphs put on a slot that has no map of its own (graph_scan, Dec 2026: across
# 10,381 models drawn as several meshes these two files stand in on thousands of nodes, on the
# shaders this tool copies - px_basic, px_character_gear_simple... - a slot is very rarely left open)
NEUTRAL_MAPS = {"n": "snowdrop/baked/snowdrop/dev/assets/textures/flat/sd_flat_normal_128_n.dds",
                "m": "snowdrop/baked/sd_gn_default_rough_plastic_m.dds"}


def clear_unset(gf, pins, now_paths):
    """Takes the old model's own maps off those slots that weren't given one of `now_paths`: a
    normal or material slot gets the game's neutral map (flat normal, plain rough material), as the
    game's own graphs do; any other is disconnected (the shader's default then applies).
    -> ['pin label', ...]."""
    done = []
    for (nid, pin), path in pins.items():
        cur = [a for a, sp, dp in gf.doc.inputs(nid) if dp == pin]
        if not cur:
            continue
        v = _sval(gf.node(cur[0]).get("value")) if gf.type(cur[0]) == "native:Constant" else None
        if v in now_paths:
            continue
        neutral = NEUTRAL_MAPS.get(_tsplit(path)[1])
        if neutral and v == neutral:
            continue
        if neutral:
            gf.wire_constant(nid, pin, "texture", neutral)
            done.append(f"{pin} {os.path.basename(path)} -> {os.path.basename(neutral)}")
        else:
            gf.unwire(nid, pin)
            done.append(f"{pin} {os.path.basename(path)}")
    return done


def set_textures(gf, nids, files, shaders=None, roles=None, override_links=False):
    """Puts the picked textures (game paths) into the slots of these nodes (every node of one mesh).
    A texture constant used only by these nodes is changed in place; one shared with other meshes is
    replaced on these nodes by a new constant; an empty slot gets one. -> (log lines, files placed
    nowhere)."""
    log = []
    placed = set()
    notes_all = []
    plans = {}
    for nid in nids:                           # (every pin's wish first, then the changes)
        slots = texture_slots(gf, nid, shaders)
        plan, _left, notes = plan_textures(slots, files, roles, override_links)
        notes_all += [n for n in notes if n not in notes_all]
        plans[nid] = (slots, plan)
    want = {(nid, pin): norm(f) for nid, (_sl, plan) in plans.items() for pin, f in plan.items()}
    for nid in nids:
        slots, plan = plans[nid]
        by_pin = {s["pin"]: s for s in slots}
        for pin, f in sorted(plan.items()):
            s = by_pin[pin]
            placed.add(f)
            if s["source"] == "constant" and s["path"] and norm(s["path"]) == norm(f):
                continue
            # (in place only when every pin the constant feeds - on any node - asks for this same file)
            if s["source"] == "constant" and all(want.get((b, dp)) == norm(f) for _sp, b, dp in gf.doc.outputs(s["cid"])):
                gf.set_field(s["cid"], "value", f)
            else:
                gf.wire_constant(nid, pin, "texture", f)
            log.append(f"node {nid} {pin} {s['label']}: {os.path.basename(f)}"
                       + (f" (was set by {s.get('from', 'another node')})" if s["source"] == "link" else ""))
    left = [f for f in files if f not in placed]
    return log + [n for n in notes_all if any(n.startswith(os.path.basename(f) + ":") for f in left)], left


# ---- keeping graphs in step with an exported model ------------------------------------------------
class MeshChange:
    """One mesh of a model, before and after an export (matched by its index in the file)."""

    def __init__(self, index, was_name, now_name, removed, was_bounds, now_bounds, restored=False,
                 added=False, template=None):
        self.index = index
        self.added = added                # a new mesh of the model (from a new object in the scene)
        self.template = template          # the model mesh it was copied from (its nodes are copied)
        self.roles = ()                   # texture roles its material has ('d', 'n'...): its nodes are
                                          # copied from a mesh whose shader has slots for them
        self.was_name = was_name
        self.now_name = now_name
        self.removed = removed            # zeroed out now: its nodes go
        self.restored = restored          # zeroed out before, not now: its nodes come back
        self.was_bounds = was_bounds
        self.now_bounds = now_bounds


def rebase_bounds(gf, nid, was, now, log=None):
    """Moves a mesh node's bounds by the change in the mesh: AABB and centre move by (now - was),
    radius and CylinderRadius scale by now / was. The game's own values stay where the mesh didn't
    change (they aren't always the plain mesh box). -> True if anything changed."""
    if not was or not now:
        return False
    n = gf.node(nid)
    changed = False
    shift_lo = [now["min"][i] - was["min"][i] for i in range(3)]
    shift_hi = [now["max"][i] - was["max"][i] for i in range(3)]
    shift_c = [now["center"][i] - was["center"][i] for i in range(3)]
    for field, shift in (("AABBMin", shift_lo), ("AABBMax", shift_hi), ("center", shift_c)):
        cur = _vec(n.get(field))
        if cur and len(cur) == 3 and any(abs(s) > 1e-7 for s in shift):
            gf.doc.set_field(nid, field, ("V", f32_vec([cur[i] + shift[i] for i in range(3)])))
            changed = True
    for field, key in (("radius", "sphere"), ("CylinderRadius", "cylinder")):
        cur = _num(n.get(field))
        if cur is not None and was[key] > 1e-9 and abs(now[key] - was[key]) > 1e-7:
            gf.doc.set_field(nid, field, ("w", f32_text(cur * now[key] / was[key])))
            changed = True
    if changed:
        gf.dirty = True
    return changed


def _copy_nodes_from(gf, src_gf, nid):
    """Copies node `nid` from another graph (an earlier version of this one) into gf with the
    constants that feed it; its other inputs are wired from the same ids where gf has them.
    -> the new id, or None."""
    import copy
    L = src_gf.doc._nodes_list()
    idx = src_gf.doc._index()
    if nid not in idx:
        return None
    gl = gf.doc._nodes_list()
    new = gf.doc.new_id()
    gl.append((("br", str(new)), copy.deepcopy(L[idx[nid]][1])))
    getattr(gf.doc, "_touch", lambda: None)()
    have = set(gf.doc._index())
    for a, sp, dp in src_gf.doc.inputs(nid):
        if src_gf.type(a) == "native:Constant":
            na = gf.doc.new_id()
            gl.append((("br", str(na)), copy.deepcopy(L[src_gf.doc._index()[a]][1])))
            getattr(gf.doc, "_touch", lambda: None)()
            gf.doc.connect(na, sp, new, dp)
        elif a in have and gf.type(a) == src_gf.type(a):
            gf.doc.connect(a, sp, new, dp)
    # ...and what it fed (a Cloth node, a pass...): each edge again, to the same node and pin, where
    # that node is still there and the pin isn't fed by something else now (never a substitute)
    skipped = []
    for sp, b, dp in src_gf.doc.outputs(nid):
        if b in have and gf.type(b) == src_gf.type(b):
            if any(d == dp for _a, _s, d in gf.doc.inputs(b)):
                skipped.append((b, dp))
                continue
            gf.doc.connect(new, sp, b, dp)
    gf.last_skipped_outputs = skipped
    gf.dirty = True
    return new


def roles_fit(gf, nid, roles, shaders=None):
    """How many of these texture kinds a node's shader has a slot for."""
    slots = texture_slots(gf, nid, shaders)
    return sum(1 for r in set(roles) if any(_slot_fits(sl, r) for sl in slots))


def _nodes_from_original(gf, original, stems, model_file=None, mesh=None):
    """Copies, from the graph as first opened, the nodes of the model's mesh that is drawn in the
    fewest passes; their ModelFile is set to the model's file now. -> [new ids] ([] if none)."""
    if original is None:
        return []
    src = original.nodes_for_model({s.lower() for s in stems if s})
    if not src:
        return []
    count = collections.Counter(_sval(original.node(i).get("MeshName")) for i in src)
    tname = mesh if mesh in count else min(count, key=lambda n: (count[n], [_sval(original.node(i).get("MeshName")) for i in src].index(n)))
    new = []
    for oid in src:
        if _sval(original.node(oid).get("MeshName")) != tname:
            continue
        nid = _copy_nodes_from(gf, original, oid)
        if nid is None:
            continue
        if model_file:
            v = gf.node(nid).get("ModelFile")
            if v and v[0] == "str":
                gf.doc.set_field(nid, "ModelFile", ("str", model_file, v[2] if len(v) > 2 else ""))
        new.append(nid)
    return new


def model_refs(gf, stems, old_model_rel=None, new_model_rel=None):
    """Which model paths of the graph are this model's: with its game path known, only that path
    (and the new one) - another folder's model of the same name is another model. Without it, the
    paths with these stems; if they are in several folders, only the one most mesh nodes draw.
    -> (set of normalised paths, note or None)."""
    stems = {s.lower() for s in stems if s}
    found = collections.Counter()
    for nid in gf.ids():
        for _f, v in gf.node(nid).items():
            if v and v[0] == "str" and v[1].lower().endswith(".mmb") and model_stem(v[1]) in stems:
                found[norm(v[1])] += 2 if gf.type(nid) in MESH_TYPES else 1
    known = {norm(x) for x in (old_model_rel, new_model_rel) if x}
    if old_model_rel and norm(old_model_rel) in found:  # (the graph names this very file: only it, then)
        return {p for p in found if p in known} | known, None
    if len({p.rsplit("/", 1)[0] for p in found}) <= 1:
        return set(found) | known, None
    main = found.most_common(1)[0][0]
    others = sorted(p for p in found if p != main)
    return {main} | known, ("NOTE - this graph also names a model of the same name elsewhere (%s): left as it is"
                            % ", ".join(others[:3]))


def _repoint(gf, nid, refs, path, log):
    """Point a node's model fields that name one of `refs` at `path`."""
    for field, v in list(gf.node(nid).items()):
        if v and v[0] == "str" and v[1].lower().endswith(".mmb") and norm(v[1]) in refs and norm(v[1]) != norm(path):
            # (the game's paths ignore letter case: the same file named in other case is left as it is)
            gf.doc.set_field(nid, field, ("str", path, v[2]))
            gf.dirty = True
            log.append(f"node {nid}: {field} -> {path}")


def sync_model(gf, old_stem, new_stem, changes, new_model_rel=None, original=None, original_stems=(),
               old_model_rel=None):
    """Brings every node of graph `gf` that shows model `old_stem` (or already `new_stem`) in step
    with an export: see the module docstring. `changes`: [MeshChange]. `original`: the graph as it
    was before any session edits (a GraphFile), to put back the nodes of a reverted mesh; its nodes
    are the ones showing `original_stems` (the model's names back then) as well as these.
    `old_model_rel`: the model's game path before the export - references are matched by it, so a
    model of the same name in another folder is never taken for this one.
    -> [lines saying what changed] ([] when nothing did)."""
    if gf.readonly:
        return [f"{os.path.basename(gf.path)} not changed: {gf.readonly}"]
    log = []
    stems = {old_stem.lower(), new_stem.lower()}
    refs, note = model_refs(gf, stems | {x.lower() for x in original_stems if x}, old_model_rel, new_model_rel)
    if note:
        log.append(note)
    nodes = [i for i in gf.nodes_for_model(stems) if norm(_sval(gf.node(i).get("ModelFile"))) in refs]
    by_name = {}
    for nid in nodes:
        by_name.setdefault(_sval(gf.node(nid).get("MeshName")) or "", []).append(nid)

    # the model file renamed: every reference to it (mesh nodes' ModelFile, the Skeleton node's
    # MMAFile - most skinned meshes take their skeleton from their own model - and any other field)
    if new_stem.lower() != old_stem.lower() or new_model_rel:
        for nid in gf.ids():
            for field, v in list(gf.node(nid).items()):
                if not (v and v[0] == "str" and v[1].lower().endswith(".mmb")):
                    continue
                if model_stem(v[1]) not in stems or norm(v[1]) not in refs:
                    continue
                if new_model_rel and model_stem(new_model_rel) == new_stem.lower():
                    path = new_model_rel
                else:
                    base = v[1].replace("\\", "/").rsplit("/", 1)
                    path = (base[0] + "/" if len(base) == 2 else "") + new_stem + ".mmb"
                if norm(path) != norm(v[1]):          # (letter case alone: the same file to the game)
                    gf.doc.set_field(nid, field, ("str", path, v[2]))
                    gf.dirty = True
                    log.append(f"node {nid}: {field} -> {path}")

    # the model's file as the nodes name it now (for nodes brought back from the original graph)
    model_file = new_model_rel
    if not model_file:
        for nid in nodes:
            v = _sval(gf.node(nid).get("ModelFile"))
            if v:
                model_file = v
                break
    if not model_file and original is not None:
        for oid in original.nodes_for_model(stems | {x.lower() for x in original_stems}):
            v = _sval(original.node(oid).get("ModelFile"))
            if v:
                base = v.replace("\\", "/").rsplit("/", 1)
                model_file = (base[0] + "/" if len(base) == 2 else "") + new_stem + ".mmb"
                break
    # new meshes first, removed ones last: a new mesh's node is copied from another mesh's, and
    # 'delete the game's meshes, add my own' would otherwise leave nothing to copy from
    for ch in sorted(changes, key=lambda c: bool(c.removed)):
        # (the nodes named as the mesh was - all names resolved before any rename, so swapping two
        # meshes' names can't merge them; the new name's nodes only if none has the old one, for a
        # node already renamed by an earlier export)
        mine = list(by_name.get(ch.was_name, [])) or (list(by_name.get(ch.now_name, [])) if ch.now_name != ch.was_name else [])
        if ch.removed:
            for nid in mine:
                gone = gf.remove(nid)
                log.append(f"mesh {ch.was_name}: removed node {nid}"
                           + (f" (and {len(gone) - 1} constant(s) only it used)" if len(gone) > 1 else ""))
            continue
        if ch.added:
            if not mine:
                tpl = (by_name.get(ch.template or "") or [None])[0]
                if ch.roles and nodes:
                    tpl = template_for_roles(gf, by_name, ch.roles, prefer=ch.template) or tpl
                # the nodes left in the graph have no slot for the material's textures (the meshes
                # that had one were deleted earlier): a mesh of the graph as first opened may
                if ch.roles and original is not None:
                    fit = roles_fit(gf, tpl, ch.roles) if tpl is not None else -1
                    ostems = stems | {x.lower() for x in original_stems}
                    obn = {}
                    for oid in original.nodes_for_model(ostems):
                        obn.setdefault(_sval(original.node(oid).get("MeshName")) or "", []).append(oid)
                    otpl = template_for_roles(original, obn, ch.roles) if obn else None
                    if otpl is not None and roles_fit(original, otpl, ch.roles) > max(fit, 0):
                        oname = _sval(original.node(otpl).get("MeshName"))
                        back = _nodes_from_original(gf, original, ostems, model_file, mesh=oname)
                        if back:
                            for nid in back:
                                gf.doc.set_field(nid, "MeshName", ("str", ch.now_name, ""))
                                set_plain_bounds(gf, nid, ch.now_bounds)
                            by_name[ch.now_name] = back
                            log.append(f"new mesh node{'s' if len(back) > 1 else ''} {', '.join(map(str, back))}: {ch.now_name}, "
                                       f"made from '{oname}' of the graph as first opened (the nodes left had no slot for its textures)")
                            continue
                try:
                    new, msg = add_mesh_node(gf, stems, ch.now_name, ch.now_bounds, template=tpl, original=original,
                                             original_stems=original_stems, model_file=model_file)
                    by_name[ch.now_name] = new
                    log.append(f"new mesh {msg}")
                except ValueError as e:
                    log.append(f"new mesh {ch.now_name}: no node added ({e})")
            continue
        if ch.restored and not mine and original is not None:
            back = [i for i in original.nodes_for_model(stems | {x.lower() for x in original_stems})
                    if _sval(original.node(i).get("MeshName")) in (ch.was_name, ch.now_name)]
            for oid in back:
                new = _copy_nodes_from(gf, original, oid)
                if new is not None:
                    mine.append(new)
                    log.append(f"mesh {ch.now_name}: node {new} put back (was node {oid})")
                    if model_file:             # (the model's file as it is now, not the original's)
                        _repoint(gf, new, refs | {norm(_sval(original.node(oid).get("ModelFile")))}, model_file, log)
                    for b, dp in getattr(gf, "last_skipped_outputs", []):
                        log.append(f"NOTE - node {new}: its link into node {b} ({dp}) wasn't put back - that input "
                                   "is fed by another node now")
            if not back:
                log.append(f"mesh {ch.now_name}: shown again in the model, but no node for it was found to "
                           "put back - add one with 'Add to graph'")
        if ch.now_name != ch.was_name:
            for nid in mine:
                gf.doc.set_field(nid, "MeshName", ("str", ch.now_name, ""))
                gf.dirty = True
                log.append(f"node {nid}: MeshName {ch.was_name} -> {ch.now_name}")
        for nid in mine:
            if rebase_bounds(gf, nid, ch.was_bounds, ch.now_bounds):
                log.append(f"node {nid} ({ch.now_name}): bounds updated")
    _follow_elsewhere(gf, stems, refs, changes, old_stem, new_stem, new_model_rel, log)
    return log


def models_named(gf):
    """Every model file the graph's top-level nodes name -> {normalised path: {"path": as written,
    "mesh": [mesh node ids], "other": [ids of other nodes naming it: a skeleton, a collision join...]}}."""
    out = {}
    for nid in gf.ids():
        mesh = gf.type(nid) in MESH_TYPES
        for f, v in gf.node(nid).items():
            if not (v and v[0] == "str" and v[1].lower().endswith(".mmb")):
                continue
            d = out.setdefault(norm(v[1]), {"path": v[1], "mesh": [], "other": []})
            key = "mesh" if (mesh and f == "ModelFile") else "other"
            if nid not in d[key]:
                d[key].append(nid)
    return out


def add_model(gf, model_rel, meshes, prefer_stems=()):
    """Has the graph draw another model: a mesh node for each of its meshes that has geometry and no
    node yet, copied from a mesh node the graph already has (one of `prefer_stems`' - the loaded
    model's - when there is one), so it starts with that node's shader, textures and skeleton, with
    this model's file, the mesh's name and its own bounds. `meshes`: [(name, plain bounds or None)].
    -> ([new node ids], [lines])."""
    nodes = gf.mesh_nodes()
    if not nodes:
        raise ValueError("this graph has no mesh node to copy from")
    key = norm(model_rel)
    have = {_sval(gf.node(i).get("MeshName")) for i in nodes if norm(_sval(gf.node(i).get("ModelFile"))) == key}
    mine = gf.nodes_for_model(prefer_stems) if prefer_stems else []
    pool = mine or nodes
    # the node of a mesh drawn in the fewest passes: a plain one
    count = collections.Counter((norm(_sval(gf.node(i).get("ModelFile"))), _sval(gf.node(i).get("MeshName"))) for i in pool)
    tpl = min(pool, key=lambda i: (count[(norm(_sval(gf.node(i).get("ModelFile"))), _sval(gf.node(i).get("MeshName")))], pool.index(i)))
    flag = (gf.node(tpl).get("ModelFile") or ("str", "", ""))[2]
    new, skipped = [], 0
    for name, bounds in meshes:
        if not bounds or name in have:
            skipped += 1
            continue
        nid = gf.duplicate(tpl)
        gf.doc.set_field(nid, "ModelFile", ("str", model_rel, flag))
        gf.doc.set_field(nid, "MeshName", ("str", name, ""))
        set_plain_bounds(gf, nid, bounds)
        have.add(name)
        new.append(nid)
    base = os.path.basename(model_rel)
    if not new:
        return [], [f"{base}: nothing added - the graph already draws its meshes" if have else f"{base}: nothing added - it has no mesh with geometry"]
    tname = _sval(gf.node(tpl).get("MeshName")) or f"node {tpl}"
    return new, [f"Added {base} to the graph: {len(new)} mesh node(s), copied from '{tname}' (its shader, textures and skeleton: "
                 "change them under More > Advanced editing if this model needs its own)"]


def _interface(gf, nid):
    """A node that is the graph's own way in or out: never removed with a model."""
    short = (gf.type(nid) or "").split(":")[-1]
    return short.startswith("GraphObject") or short.endswith(("Inputs", "Outputs"))


def plan_remove_model(gf, path):
    """What taking a model out of the graph removes: its mesh nodes, the other nodes that name it
    (its skeleton, collision joins), and every node that feeds only those (their constants, a
    material or transform made just for them). A node that anything else in the graph still uses is
    kept, so the other models lose nothing.
    -> ([ids to remove], [(id, why it is kept)])."""
    d = models_named(gf).get(norm(path))
    if not d:
        return [], []
    outs = {i: set() for i in gf.ids()}        # (who each node feeds, from one pass over the connections)
    for a, _sp, b, _dp in gf.doc.connections():
        if a in outs:
            outs[a].add(b)
    gone = set(d["mesh"])
    # (another model's mesh node can name this model in a field of its own: it is that model's, and stays)
    naming = [i for i in d["other"] if i not in gone and not gf.is_mesh(i)]
    changed = True
    while changed:
        changed = False
        for i in naming:                       # (a node about this model that nothing else uses)
            if i not in gone and outs[i] <= gone:
                gone.add(i)
                changed = True
        for i, to in outs.items():             # (a node that feeds only what is going)
            if i in gone or not to or not to <= gone or _interface(gf, i):
                continue
            gone.add(i)
            changed = True
    kept = []
    for i in naming:
        if i not in gone:
            users = sorted(outs[i] - gone)
            kept.append((i, f"{gf.label(i)} names this model but still feeds {len(users)} other node(s) "
                            f"(first: {gf.label(users[0])})"))
    return sorted(gone), kept


def remove_model(gf, path):
    """Takes a model out of the graph (see plan_remove_model). -> ([ids removed], [(id, why kept)])."""
    ids, kept = plan_remove_model(gf, path)
    removed = []
    for i in ids:
        if i in gf.doc._index():
            removed += gf.remove(i)
    return sorted(set(removed)), kept


COLL_JOIN = "SkinnedMeshCollJoin"      # (joins a physics shape to a mesh of a model: modelFile + meshName)


def _nested_nodes(root):
    """The nodes of the graphs inside a graph (a Group node's own graph, the graph of a local
    compound): yields (where, the node's own list of (key, value)), which can be changed in place."""
    def walk(node, depth, where):
        if node is None or node[0] != "S" or depth > 12:
            return
        D = F._bg_fields(node)
        nb = D.get("nodesById")
        if nb is not None and nb[0] == "S":
            for _k, v in nb[1]:
                if not (v and v[0] == "S"):
                    continue
                if depth > 0:
                    yield where, v[1]
                for k2, val in v[1]:
                    f = k2[1] if (k2 and k2[0] == "k") else None
                    if f and val and val[0] == "S" and (f == "graph" or "nodesById" in F._bg_fields(val)):
                        yield from walk(val, depth + 1, "a group")
        lc = D.get("locComp")
        if lc and lc[0] == "S":
            for _k, v_ in lc[1]:
                if v_ and v_[0] == "S":
                    yield from walk(F._bg_fields(v_).get("graph"), depth + 1, "a local compound")
    yield from walk(root, 0, "")


def _follow_elsewhere(gf, stems, refs, changes, old_stem, new_stem, new_model_rel, log):
    """The places a model and its meshes are named outside the top-level mesh nodes (from the scan of
    the game's 22,750 graph objects): mesh nodes inside a group or a local compound (about 45 graphs),
    the mesh a SkinnedMeshCollJoin joins its physics shape to (131 graphs), and the model named as
    the graph's custom LOD mesh (9 graphs). A rename follows there too; a removed mesh that is still
    named there is said, not removed (those nodes aren't the tool's to take out)."""
    renaming = new_stem.lower() != old_stem.lower() or bool(new_model_rel)
    names = {ch.was_name: ch for ch in changes if not ch.added and (ch.removed or ch.now_name != ch.was_name)}
    if not renaming and not names:             # (an export that changes no name: nothing to look for)
        return

    def new_path(old):
        if new_model_rel and model_stem(new_model_rel) == new_stem.lower():
            return new_model_rel
        base = old.replace("\\", "/").rsplit("/", 1)
        return (base[0] + "/" if len(base) == 2 else "") + new_stem + ".mmb"

    refs = set(refs) | ({norm(new_path(r)) for r in refs} if renaming else set())

    def is_ours(v):
        return bool(v and v[0] == "str" and v[1].lower().endswith(".mmb") and model_stem(v[1]) in stems and norm(v[1]) in refs)
    touched = False

    def follow(L, model_field, mesh_field, what):
        """One node's list: its model path on a rename, and the mesh it names."""
        nonlocal touched
        D = {k[1]: (j, v) for j, (k, v) in enumerate(L) if k and k[0] == "k"}
        ours = False
        for f, (j, v) in list(D.items()):
            if not is_ours(v):
                continue
            if model_field is None or f == model_field:
                ours = True
            if renaming:
                path = new_path(v[1])
                if norm(path) != norm(v[1]):
                    L[j] = (("k", f), ("str", path, v[2]))
                    touched = True
                    log.append(f"{what}: {f} -> {path}")
        if not (ours and mesh_field and mesh_field in D):
            return
        j, v = D[mesh_field]
        ch = names.get(v[1]) if (v and v[0] == "str") else None
        if ch is None:
            return
        if ch.removed:
            log.append(f"NOTE - {what} still names the removed mesh '{ch.was_name}' ({mesh_field}): take it out under More > Advanced editing if it shouldn't")
        else:
            L[j] = (("k", mesh_field), ("str", ch.now_name, v[2]))
            touched = True
            log.append(f"{what}: {mesh_field} {ch.was_name} -> {ch.now_name}")

    # top level: the collision joins (mesh nodes are done above; other .mmb fields by the rename)
    for nid in gf.ids():
        if gf.type(nid).split(":")[-1] == COLL_JOIN:
            i = gf.doc._index()[nid]
            follow(gf.doc._nodes_list()[i][1][1], "modelFile", "meshName", f"node {nid} ({COLL_JOIN})")
    # inside groups and local compounds
    for where, L in _nested_nodes(gf.doc.root):
        t = next((v[1] for k, v in L if k == ("k", "type") and v and v[0] == "str"), "")
        short = t.split(":")[-1] or "node"
        if t in MESH_TYPES:
            follow(L, "ModelFile", "MeshName", f"a {short} node inside {where}")
        elif short == COLL_JOIN:
            follow(L, "modelFile", "meshName", f"a {short} node inside {where}")
        elif renaming:
            follow(L, None, None, f"a {short} node inside {where}")
    # the graph's own settings (its custom LOD mesh)
    if renaming:
        def settle(v, where):
            nonlocal touched
            if not (v and v[0] == "S"):
                return
            for j, (k, x) in enumerate(v[1]):
                kn = k[1] if (k and k[0] == "k") else "?"
                if is_ours(x):
                    path = new_path(x[1])
                    if norm(path) != norm(x[1]):
                        v[1][j] = (k, ("str", path, x[2]))
                        touched = True
                        log.append(f"graph setting {where}{kn} -> {path}")
                elif x and x[0] == "S":
                    settle(x, f"{where}{kn}.")
        settle(gf.doc._top("graphTypeSpecific"), "")
    if touched:
        gf.dirty = True
        gf.doc._fgen = gf.doc.__dict__.get("_fgen", 0) + 1


# ---- the files that go with a model: its cloth, its dangle physics, its skeleton ---------------------------------
# A graph names them on nodes of their own, which the model's mesh nodes take their pose from:
#   prefab:Cloth     filename   = .../<model>.mcloth          assetName = <model>
#   prefab:Reflex    reflexFile = .../<model>[_reflex].mreflex  assetName = <model>[_reflex]
#   prefab:Skeleton  MMAFile    = .../<model>.mmb   (renamed with the model by sync_model)
# (prefab:AnimSys names a .manimsys: the rig's animations, not the model's - never touched.)
COMPANIONS = {"prefab:Cloth": ("cloth", "filename", ".mcloth"),
              "prefab:Reflex": ("reflex", "reflexFile", ".mreflex"),
              "prefab:Skeleton": ("skeleton", "MMAFile", ".mmb")}
COMPANION_LABEL = {"cloth": "Cloth", "reflex": "Dangle physics", "skeleton": "Skeleton"}


def companions(gf):
    """[(node id, kind, field, path, assetName or None)] for the graph's Cloth, Reflex and
    Skeleton nodes."""
    out = []
    for nid in gf.ids():
        c = COMPANIONS.get(gf.type(nid))
        if not c:
            continue
        n = gf.node(nid)
        v = n.get(c[1])
        an = n.get("assetName")
        out.append((nid, c[0], c[1], _sval(v) or "", _sval(an) if an else None))
    return out


def _file_stem(path):
    return os.path.splitext(os.path.basename(str(path).replace("\\", "/")))[0].lower()


def companion_of(path, kind, stems):
    """Which of these models (stems) a Cloth / Reflex file is the companion of: the model's own
    name, or - dangle physics - the name with _reflex. -> the stem, or None. (Exact names only: a
    graph that draws model and model_low has a cloth file for each.)"""
    base = _file_stem(path)
    for s in sorted((s.lower() for s in stems if s), key=len, reverse=True):
        if base == s or (kind == "reflex" and base == s + "_reflex"):
            return s
    return None


def set_companion(gf, nid, path):
    """Points a Cloth / Reflex / Skeleton node at this file (a game path), its assetName following
    the file's name. -> True when something changed."""
    c = COMPANIONS.get(gf.type(nid))
    if not c or gf.readonly:
        return False
    n = gf.node(nid)
    path = str(path).replace("\\", "/").strip()
    changed = False
    v = n.get(c[1])
    if v and v[0] == "str" and v[1] != path:
        gf.doc.set_field(nid, c[1], ("str", path, v[2]))
        changed = True
    an = n.get("assetName")
    want = os.path.splitext(os.path.basename(path))[0]
    if an and an[0] == "str" and want and an[1].lower() != want.lower():
        gf.doc.set_field(nid, "assetName", ("str", want, an[2]))
        changed = True
    if changed:
        gf.dirty = True
    return changed


def sync_companions(gf, stems, new_stem, model_path, kinds=("cloth", "reflex"), need_file=True):
    """After the model's file was renamed (or this model took another's place in the graph): the
    Cloth and Reflex nodes that named the old model's files are pointed at this model's - the
    same kind of file, named after it, beside it. `stems`: the names the nodes' model went by.
    need_file: only when that file is there on disk. -> [lines]."""
    log = []
    here = os.path.dirname(os.path.abspath(model_path))
    rel = game_path(model_path)
    rel_dir = rel.rsplit("/", 1)[0] if rel and "/" in rel else None
    try:
        on_disk = {f.lower(): f for f in os.listdir(here)}
    except OSError:
        on_disk = {}
    for nid, kind, _field, path, _an in companions(gf):
        if kind not in kinds or not path:
            continue
        old = companion_of(path, kind, stems)
        if old is None:
            continue
        if old == new_stem.lower():            # (same name: only a model that moved folder takes it along)
            cur_dir = path.replace("\\", "/").rsplit("/", 1)[0] if "/" in path.replace("\\", "/") else None
            if not rel_dir or cur_dir is None or norm(cur_dir) == norm(rel_dir):
                continue
        tail = _file_stem(path)[len(old):]                       # ("" or "_reflex")
        ext = os.path.splitext(path)[1]
        name = new_stem + tail + ext
        label = COMPANION_LABEL[kind]
        real = on_disk.get(name.lower())
        if real is None and kind == "reflex":                    # (either way of naming it)
            alt = new_stem + ("" if tail else "_reflex") + ext
            real = on_disk.get(alt.lower())
            name = alt if real else name
        if real is None and need_file:
            log.append(f"NOTE - node {nid} ({label}) still names {os.path.basename(path)}: this model has no "
                       f"{name} beside it. Put one there, or set the file under 'Cloth, physics and skeleton'")
            continue
        base = path.replace("\\", "/").rsplit("/", 1)
        new_path = (rel_dir + "/" if rel_dir else (base[0] + "/" if len(base) == 2 else "")) + (real or name)
        if set_companion(gf, nid, new_path):
            log.append(f"node {nid} ({label}): {os.path.basename(path)} -> {new_path}")
    return log


def main_model(gf):
    """The model most of a graph's mesh nodes show (its stem), or None."""
    c = collections.Counter(model_stem(_sval(gf.node(i).get("ModelFile"))) for i in gf.mesh_nodes())
    c.pop("", None)
    return c.most_common(1)[0][0] if c else None


# What native:GearInputs_Inside hands a piece of gear, by output (from every gear graph of the game:
# where each output goes, and the shader's own name for the pin it feeds). The game sets these per
# item at run time; they are never edited.
GEAR_INPUTS = {
    100: "skeleton", 132: "skeleton (second)", 138: "skeleton (third)",
    135: "skeleton input", 136: "skeleton input", 137: "skeleton input",
    150: "visibility switch", 151: "visibility switch (first person)",
    152: "Dirt Amount", 153: "Dirt Roughness", 154: "WaterHeightDynamic", 155: "WaterHeightRaw",
    156: "WetnessAmount", 158: "Stain Intensity", 159: "Stain Color", 160: "Stain Roughness",
    161: "Stain Style", 164: "Stain Style", 162: "physics setting (Reflex 305)", 163: "physics setting (Reflex 303)",
    178: "customisation data",
}

_BONE_NAME = re.compile(r"^[CLR]_[A-Za-z0-9_]+$")
CLOTH_MESH_PINS = range(1000, 3000)       # a Cloth node's simulation (1000+) and render (2000+) meshes


def _short(gf, nid):
    t = gf.type(nid)
    return t.split(":")[-1] if t else "?"


def hand_on_outputs(gf, nid, heirs, handed=None):
    """A mesh node about to be removed may feed other nodes: collision joins, mesh collectors (weak
    points), arrays, groups (in the game's graphs: about 1,300 such links). Each of those inputs is
    handed to a node of a mesh that stays - a different one for each input of the same node while
    there are enough - so the collector is not left with a hole. A Cloth node's meshes are not
    handed on (its cloth file is for the meshes it had): see drop_orphan_cloth. -> [lines]."""
    log = []
    handed = handed if handed is not None else {}
    for sp, b, dp in list(gf.doc.outputs(nid)):
        kind = _short(gf, b)
        if kind == "Cloth":
            continue
        used = handed.setdefault(b, set())
        already = {a for a, _sp, _dp in gf.doc.inputs(b)}
        heir = next((h for h in heirs if h not in used and h not in already and h != nid), None)
        if heir is None:
            log.append(f"node {b} ({kind}) pin {dp}: took the removed mesh node {nid}, and no other mesh is "
                       f"left to take its place there")
            continue
        gf._edit()
        gf.doc.disconnect(a=nid, sp=sp, b=b, dp=dp)
        gf.doc.connect(heir, sp, b, dp)
        used.add(heir)
        log.append(f"node {b} ({kind}) pin {dp}: now takes mesh node {heir} "
                   f"({_sval(gf.node(heir).get('MeshName')) or '?'}) in place of the removed {nid}")
    return log


def drop_orphan_cloth(gf, only=None):
    """A Cloth node none of whose meshes is left (they were removed with the model's old meshes)
    simulates nothing, and its cloth file is for meshes that are gone: it is removed. What took
    the cloth's skeleton from it is given the skeleton the cloth itself took (pin 9). A Cloth node
    that kept some of its meshes is left alone, with a line saying which it lost. `only`: the Cloth
    nodes that lost a mesh in this operation (others - already there, maybe another model's - are
    never touched). -> [lines]."""
    log = []
    for nid in list(gf.ids()):
        if _short(gf, nid) != "Cloth":
            continue
        if only is not None and nid not in only:
            continue
        ins = list(gf.doc.inputs(nid))
        meshes = [(a, dp) for a, _sp, dp in ins if dp in CLOTH_MESH_PINS]
        if meshes:
            pairs = {dp % 1000 for _a, dp in meshes}
            lone = [k for k in pairs if not ({1000 + k, 2000 + k} <= {dp for _a, dp in meshes})]
            if lone:
                log.append(f"node {nid} (Cloth): {len(lone)} of its cloth pieces lost its render or its "
                           f"simulation mesh - check the cloth in game")
            continue
        skel = next(((a, sp) for a, sp, dp in ins if dp == 9), None)
        gf._edit()
        for sp, b, dp in list(gf.doc.outputs(nid)):
            gf.doc.disconnect(a=nid, sp=sp, b=b, dp=dp)
            if skel is not None:
                gf.doc.connect(skel[0], skel[1], b, dp)
                log.append(f"node {b} ({_short(gf, b)}) pin {dp}: takes its skeleton straight from node {skel[0]} "
                           f"now, not through the removed cloth")
        name = _sval(gf.node(nid).get("filename")) or ""
        gf.remove(nid)
        log.append(f"node {nid} (Cloth{': ' + os.path.basename(name) if name else ''}): none of its meshes is in "
                   f"the model any more, so it is removed")
    return log


def bone_references(gf):
    """Bones a graph's nodes name: [(node id, node kind, where, bone name)]. From the kinds of node
    seen in the game's gear graphs: a bone selector's name pin, the bones a TransformSkeleton moves,
    and any field whose name says bone (RuntimeBoundsOverrideBone, myBoneToAttachTo...). These are
    never edited here - reconcile() says when the model has no such bone."""
    out = []

    def walk(v, where):
        # a tagged value tree: find ('k', 'BoneName') keys and the string beside them
        if isinstance(v, tuple) and len(v) >= 2 and v[0] == "S" and isinstance(v[1], list):
            for item in v[1]:
                if isinstance(item, tuple) and len(item) == 2:
                    key, val = item
                    kname = key[1] if isinstance(key, tuple) and len(key) > 1 and key[0] == "k" else None
                    if kname and "bone" in str(kname).lower() and value_kind(val) == "str":
                        b = _sval(val)
                        if b and _BONE_NAME.match(b):
                            out.append((nid, short, f"{where}.{kname}", b))
                    else:
                        walk(val, where)
        elif isinstance(v, list):
            for x in v:
                walk(x, where)

    for nid in gf.ids():
        t = gf.type(nid)
        short = t.split(":")[-1] if t else "?"
        node = gf.node(nid)
        for fname, v in node.items():
            if fname == "type":
                continue
            if "bone" in fname.lower() and value_kind(v) == "str":
                b = _sval(v)
                if b and _BONE_NAME.match(b):
                    out.append((nid, short, fname, b))
            elif isinstance(v, tuple) and v and v[0] == "S":
                walk(v, fname)
        if "BoneSelector" in short or short in ("Compound", "LocalCompound", "TypeSelectByLabel"):
            for a, _sp, dp in gf.doc.inputs(nid):
                if gf.type(a) == "native:Constant":
                    src = gf.node(a)
                    if value_kind(src.get("value")) == "str":
                        b = _sval(src.get("value"))
                        if b and _BONE_NAME.match(b):
                            out.append((nid, short, f"pin {dp}", b))
    return out


def reconcile(gf, stems, meshes, add=(), remove_unknown=False, bones=None, original=None, original_stems=(),
              model_file=None):
    """After sync_model, makes the graph's nodes for the model agree with what the model holds.
    `meshes`: [(name, bounds or None)] as the model file has them now.
      * a mesh in `add` (meshes this tool made) that has geometry and no node gets nodes, copied from
        another mesh of the model in the graph, with its own bounds;
      * with `remove_unknown` (a graph pointed at another model, or a model made from scratch): nodes
        naming a mesh the model doesn't have, or one with no geometry, are removed - after the
        additions, so there is something to copy from;
      * `bones` (the model's bone names): a RuntimeBoundsOverrideBone naming a bone the model doesn't
        have is cleared.
    -> [lines]."""
    log = []
    have = {n: b for n, b in meshes}
    nodes = gf.nodes_for_model(stems)
    by_name = {}
    for nid in nodes:
        by_name.setdefault(_sval(gf.node(nid).get("MeshName")) or "", []).append(nid)
    for name in add:
        if name in by_name or have.get(name) is None or (not nodes and original is None):
            continue
        try:
            good = [n for n in by_name if have.get(n) is not None]
            tpl = by_name[good[0]][0] if good else None
            if not model_file:
                model_file = next((_sval(gf.node(i).get("ModelFile")) for i in gf.nodes_for_model(stems)
                                   if _sval(gf.node(i).get("ModelFile"))), None)
            new, msg = add_mesh_node(gf, stems, name, have[name], template=tpl, original=original,
                                     original_stems=original_stems, model_file=model_file)
            by_name[name] = new
            log.append(f"new mesh {msg}")
        except ValueError as e:
            log.append(f"mesh {name}: no node added ({e})")
    if remove_unknown:
        handed = {}
        fed_cloth = set()                      # (Cloth nodes that lose a mesh here: the only ones looked at after)
        for name, nids in list(by_name.items()):
            if have.get(name) is not None:
                continue
            if not any(have.get(n) is not None for n in by_name if n != name):
                log.append(f"mesh {name}: not in the model, but its node is the only one for the model: kept")
                continue
            for nid in nids:
                fed_cloth |= {b for _sp, b, _dp in gf.doc.outputs(nid) if _short(gf, b) == "Cloth"}
                log += hand_on_outputs(gf, nid, [i for n, ids in by_name.items() if n != name and have.get(n) is not None
                                                 for i in ids], handed)
                gf.remove(nid)
                log.append(f"mesh {name}: not in the model{'' if name in have else ' any more'}, node {nid} removed")
            del by_name[name]
        log += drop_orphan_cloth(gf, only=fed_cloth)
    if bones is not None:
        low = {b.lower() for b in bones}
        for nid in gf.nodes_for_model(stems):
            v = _sval(gf.node(nid).get("RuntimeBoundsOverrideBone"))
            if v and v.lower() not in low:
                gf.doc.set_field(nid, "RuntimeBoundsOverrideBone", ("str", "", ""))
                gf.dirty = True
                log.append(f"node {nid}: RuntimeBoundsOverrideBone '{v}' isn't a bone of the model: cleared")
        # (only where this model is all the graph draws: in a graph of several models the bone may
        # be another model's)
        alone = set(gf.mesh_nodes()) <= set(gf.nodes_for_model(stems))
        lacking = {}
        for nid, kind, where, bone in (bone_references(gf) if alone else ()):
            if bone.lower() not in low and kind != "MeshSkinned":
                names = lacking.setdefault((nid, kind), [])
                if bone not in names:
                    names.append(bone)
        for (nid, kind), names in lacking.items():   # (one line a node: a Skeleton node can list dozens)
            shown = ", ".join(f"'{b}'" for b in names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
            log.append(f"node {nid} ({kind}) names the bone{'s' if len(names) > 1 else ''} {shown}, which the "
                       f"model doesn't have: what it does with {'them' if len(names) > 1 else 'it'} (a locator, a "
                       f"collision shape, a bone moved by the game) won't work")
    return log


def set_plain_bounds(gf, nid, b):
    """Writes a mesh's own bounds into a new node: MeshSkinned AABBMin / AABBMax / center / radius
    (only fields the node has); CylinderRadius is kept from the node it was copied from. The corpus scan (21,442 graphs): the plain
    mesh box is the game's own value for 77.6% of skinned nodes (89.1% within 2%), better than
    copying a sibling's and moving it (67.0% / 85.4%). -> True if anything was written."""
    if not b:
        return False
    n = gf.node(nid)
    done = False
    for field, val in (("AABBMin", b["min"]), ("AABBMax", b["max"]), ("center", b["center"])):
        if field in n:
            gf.doc.set_field(nid, field, ("V", f32_vec(val)))
            done = True
    was_r = _num(n.get("radius"))
    if "radius" in n:
        gf.doc.set_field(nid, "radius", ("w", f32_text(b["sphere"])))
        done = True
    # CylinderRadius follows no geometry rule in the game's graphs (on MeshNormal its usual values,
    # 15 and 5, look set by hand): the copied node's value stays, scaled with the radius where the
    # node has one.
    cr = _num(n.get("CylinderRadius"))
    if cr is not None and was_r and b["sphere"]:
        gf.doc.set_field(nid, "CylinderRadius", ("w", f32_text(cr * b["sphere"] / was_r)))
        done = True
    gf.dirty = gf.dirty or done
    return done




def add_mesh_node(gf, stems, mesh_name, mesh_bounds, bounds_of=None, template=None, original=None,
                  original_stems=(), model_file=None):
    """Shows a mesh of the model that the graph doesn't: copies every node of another mesh of the
    same model (the mesh of `template`, else of the first node; a mesh drawn in several passes has a
    node per pass), each with its own constants, named for this mesh, with this mesh's own bounds.
    -> ([new ids], message)."""
    nodes = gf.nodes_for_model(stems)
    if not nodes:
        # every node of the model is gone (its meshes were all deleted or replaced): the graph as it
        # was first opened still has them to copy from
        back = _nodes_from_original(gf, original, set(stems) | {x.lower() for x in original_stems}, model_file)
        if not back:
            raise ValueError("the graph has no node for this model to copy from")
        for nid in back:
            gf.doc.set_field(nid, "MeshName", ("str", mesh_name, ""))
            set_plain_bounds(gf, nid, mesh_bounds)
        return back, (f"node{'s' if len(back) > 1 else ''} {', '.join(map(str, back))}: {mesh_name}, made from the "
                      "graph as it was first opened (it had no node left for the model)")
    if template is None or template not in nodes:
        # the mesh drawn in the fewest passes (a plain one rather than e.g. the head's three), first
        count = collections.Counter(_sval(gf.node(i).get("MeshName")) for i in nodes)
        template = min(nodes, key=lambda i: (count[_sval(gf.node(i).get("MeshName"))], nodes.index(i)))
    tname = _sval(gf.node(template).get("MeshName"))
    group = [i for i in nodes if _sval(gf.node(i).get("MeshName")) == tname]
    new = []
    for t in group:
        nid = gf.duplicate(t)
        gf.doc.set_field(nid, "MeshName", ("str", mesh_name, ""))
        set_plain_bounds(gf, nid, mesh_bounds)
        new.append(nid)
    return new, (f"node{'s' if len(new) > 1 else ''} {', '.join(map(str, new))}: {mesh_name}, copied from "
                 f"{tname} ({len(group)} node{'s' if len(group) > 1 else ''})"
                 + ("" if mesh_bounds else " - its bounds kept (the mesh has no geometry)"))
