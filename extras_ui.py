"""Materials from graph objects, banshee patterns and dangle physics (.mreflex).

The format readers and the material builder are the upstream tool's (refactor-dev v0.1.139, in
`upstream/`), used unchanged, on loose files the user points at: a graph object, and the game
folders it sits in (blue/, dlc1/...).
"""
import os
import struct

import bpy

from . import mgraph as MG
from .upstream.formats import mgraph as UM
from .upstream.formats import shader_schema
from .upstream.formats import mreflex as MR
from .upstream.formats.banshee_patterns import BansheePatternData, ColorPattern, PatternControl
from .upstream import materials as UMAT
from .upstream.materials.textures import _load_image, _build_dds, _mip_entries, _STF_DXGI, _BLOCK_BYTES, _BYTES_PER_PIXEL
from .upstream.materials.profiles import apply_banshee_pattern, restore_banshee_pattern


def _pkg():
    import sys
    return sys.modules[__package__]


# ---- loose game files --------------------------------------------------------------------------------
def game_roots(*paths):
    """Folders that hold the game's top folders (blue, dlc1...), worked out from files inside them."""
    out = []
    for p in paths:
        if not p:
            continue
        ap = os.path.abspath(p).replace("\\", "/")
        g = MG.game_path(ap)
        if g and ap.lower().endswith(g.lower()):
            r = ap[:len(ap) - len(g)].rstrip("/") or "/"
            if r not in out:
                out.append(r)
    return out


_dir_cache = {}


def _child(folder, name):
    """A folder entry by name, whatever its letter case."""
    direct = os.path.join(folder, name)
    if os.path.exists(direct):
        return direct
    try:
        names = _dir_cache.get(folder)
        if names is None:
            names = _dir_cache[folder] = {n.casefold(): n for n in os.listdir(folder)}
    except OSError:
        return None
    hit = names.get(name.casefold())
    return os.path.join(folder, hit) if hit else None


def disk_path(logical, roots, pull=True):
    """Where a game path ('blue/baked/...') sits on disk under one of the roots, or None. A file
    that isn't there is pulled from the game when that is set up (not with pull=False)."""
    parts = [p for p in str(logical).replace("\\", "/").split("/") if p]
    for root in roots:
        cur = root
        for part in parts:
            cur = _child(cur, part)
            if cur is None:
                break
        if cur is not None and os.path.isfile(cur):
            return cur
    # not among the loose files: from the game itself, if that is set up (game_ui)
    if pull and MG.GAME_PULL[0] is not None and parts:
        root = next((r for r in roots if r and os.path.isdir(r)), None)
        if root:
            try:
                p = MG.GAME_PULL[0](os.path.join(root, "blue", "x"), "/".join(parts))
            except Exception as ex:            # noqa: BLE001
                print(f"[AFoPMT] {ex}")
                p = None
            if p:
                _dir_cache.clear()
                return p
    return None


STF_HEADER = 76            # an STF texture's header is always 76 bytes (12 + a 16-entry mip table)
_BC1 = (71, 72)            # DXGI BC1 (unorm, sRGB)


def loose_texture_to_dds(data):
    """A loose game texture as a .dds Blender reads. The game's textures are STF files (often named
    .dds); a file that already is a DDS is returned as it is. The pixel data starts right after the
    76-byte header, as blocks of mips, smallest first, the full-size mip last - and is followed by a
    small trailer (8 to 20 bytes), so it is found counting from the header, never back from the end.
    The largest whole mip is taken (a file whose full-size mip is streamed elsewhere still gives its
    next one). BC1 textures are marked opaque: the game reads their colour only, and BC1's
    see-through texels are black in colour (Blender would otherwise make them holes)."""
    if data[:4] == b"DDS ":
        return data
    if data[:4] != b"STF\x02":
        raise ValueError("neither an STF nor a DDS texture")
    descriptor, entries = _mip_entries(data)
    dxgi = _STF_DXGI.get(descriptor & 0xFF)
    width = (descriptor >> 10) & 0x3FFF        # (bits 10-23; bit 24 is a flag, not part of the width)
    height = (descriptor >> 25) & 0x7FFF
    if dxgi is None or not (0 < width <= 16384 and 0 < height <= 16384):
        raise ValueError("unsupported STF texture (class %#04x)" % (descriptor & 0xFF))

    def need(level):
        w, h = max(width >> level, 1), max(height >> level, 1)
        if dxgi in _BLOCK_BYTES:
            return w, h, max((w + 3) // 4, 1) * max((h + 3) // 4, 1) * _BLOCK_BYTES[dxgi]
        return w, h, w * h * _BYTES_PER_PIXEL[dxgi]
    best = None
    off = STF_HEADER
    for k, (_mips, size) in enumerate(entries):
        level = sum(m for m, _s in entries[k + 1:])   # (the blocks after this one hold the larger mips)
        w, h, n = need(level)
        if off + n <= len(data) and n <= size:
            best = (w, h, off, n)
        off += size
    if best is None:
        raise ValueError("no whole mip found in the STF texture")
    w, h, start, n = best
    out = bytearray(_build_dds(w, h, dxgi, data[start:start + n]))
    if dxgi in _BC1:
        struct.pack_into("<I", out, 144, 3)    # (DX10 miscFlags2: DDS_ALPHA_MODE_OPAQUE)
    return bytes(out)


def dds_is_opaque(path):
    """True for a .dds this tool marked opaque (see loose_texture_to_dds)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(148)
    except OSError:
        return False
    return (len(head) == 148 and head[:4] == b"DDS " and head[84:88] == b"DX10"
            and struct.unpack_from("<I", head, 128)[0] in _BC1 and struct.unpack_from("<I", head, 144)[0] & 7 == 3)


def texture_cache_dir():
    base = os.path.dirname(bpy.data.filepath) if bpy.data.filepath else os.path.join(os.path.expanduser("~"), ".cache", "afop_mesh_tool")
    # (versioned: copies made before 0.1.122 were read from the wrong place in the file, and
    # Blender reuses an image by its path)
    return os.path.join(base, "afop_textures", "2")


def texture_for_blender(logical, roots):
    """A file Blender can load for a game texture path: the loose file itself when it is a real
    DDS, else a converted copy in the texture cache. None when the file isn't on disk."""
    src = disk_path(logical, roots)
    if src is None:
        return None
    with open(src, "rb") as fh:
        magic = fh.read(4)
    if magic == b"DDS ":
        return src
    dest = os.path.join(texture_cache_dir(), *[p for p in logical.replace("\\", "/").split("/") if p and p != ".."])
    if os.path.isfile(dest) and os.path.getmtime(dest) >= os.path.getmtime(src):
        return dest
    with open(src, "rb") as fh:
        out = loose_texture_to_dds(fh.read())
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest + ".tmp", "wb") as fh:
        fh.write(out)
    os.replace(dest + ".tmp", dest)
    return dest


# ---- materials from a graph object ---------------------------------------------------------------------
def _compound_sources(data, roots):
    out, pending, seen = {}, list(UM.referenced_compounds(data)), set()
    while pending:
        logical = pending.pop(0)
        if logical.casefold() in seen:
            continue
        seen.add(logical.casefold())
        p = disk_path(logical, roots)
        if p is None:
            continue
        try:
            with open(p, "rb") as fh:
                cd = fh.read()
            if cd[:4] == UM.MAGIC:
                out[logical] = cd
                pending.extend(UM.referenced_compounds(cd))
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {logical}: {e}")
    return out


def _shader_pins(data, compounds, roots):
    role, params = {}, {}
    seen = set()
    for src in (data, *compounds.values()):
        for _name, shader_path in UM.material_shader_pairs(src):
            key = shader_path.replace("\\", "/").lstrip("/").casefold()
            if key in seen:
                continue
            seen.add(key)
            p = disk_path(shader_path, roots)
            if p is None:
                continue
            try:
                with open(p, "rb") as fh:
                    parsed = shader_schema.parse_shader_source(fh.read())
            except Exception as e:             # noqa: BLE001
                print(f"[AFoPMT] shader {shader_path}: {e}")
                continue
            rp = {s["pin_id"]: (s["role"] if s["role"] in {"d", "n", "m"} else f"aux:{s['field']}")
                  for s in parsed["samplers"] if s["pin_id"] is not None}
            pp = {q["pin_id"]: q["field"] for q in parsed["parameters"]}
            role[key] = rp
            role.setdefault(os.path.basename(key), rp)
            if pp:
                params[key] = pp
                params.setdefault(os.path.basename(key), pp)
    return role, params


def binary_graph_bytes(path):
    """The bytes of a graph object as the game has it (binary). An SJSON-text variant made by this
    tool leads back to the binary file it was made from."""
    for cand in (path, MG.binary_of(path)):
        if cand and os.path.isfile(cand):
            with open(cand, "rb") as fh:
                d = fh.read()
            if d[:4] == UM.MAGIC:
                return d, cand
    return None, None


def import_materials(context, graph_path, extra_roots=(), only=None):
    """Builds Blender materials for the loaded model's meshes from a graph object (or compound
    node) and the loose game files around it (only: just for these meshes).
    -> (number assigned, [lines]); import_materials.bound = the meshes it dressed."""
    import_materials.bound = set()
    P = _pkg()
    asset = P.asset
    if asset is None:
        raise ValueError("no model is loaded")
    data, used = binary_graph_bytes(graph_path)
    if data is None:
        raise ValueError(f"{os.path.basename(graph_path)} isn't a binary graph object (the game's own file is needed to read materials from)")
    roots = game_roots(used, graph_path, context.scene.SWOMT.AssetPath, *extra_roots)
    if not roots:
        raise ValueError("the graph object isn't inside a game folder (blue, dlc1...), so its textures can't be found")
    names = [m.name for m in asset.meshes if not m.name.casefold().endswith("_cloth_sim")]
    compounds = _compound_sources(data, roots)
    role_pins, param_pins = _shader_pins(data, compounds, roots)
    bindings = UM.material_bindings(data, names, compound_sources=compounds,
                                    shader_role_pins=role_pins, shader_parameter_pins=param_pins)
    if only is not None:
        bindings = {k: v for k, v in bindings.items() if k in only}
    if not bindings:
        raise ValueError(f"{os.path.basename(used)} names no materials for this model's meshes")
    import_materials.bound = set(bindings)
    logical = {b.get(r) for b in bindings.values() for r in ("d", "n", "m", "a") if b.get(r)}
    logical.update(lp for b in bindings.values() for lp in UMAT.supported_auxiliary_paths(b))
    files, missing, failed = {}, [], []
    for lp in sorted(logical, key=str.casefold):
        try:
            f = texture_for_blender(lp, roots)
        except Exception as e:                 # noqa: BLE001
            failed.append(f"{os.path.basename(lp)} ({e})")
            continue
        if f is None:
            missing.append(lp)
        else:
            files[lp.casefold()] = f
    # the builder finds each mesh's object by the name noted at import
    renamed = []
    for m in asset.meshes:
        if m.lods and not m.lods[0].blender_obj_name and bpy.data.objects.get(f"{m.name}_LOD0") is not None:
            m.lods[0].blender_obj_name = f"{m.name}_LOD0"
            renamed.append(m)
    try:
        n = UMAT.assign_materials(asset, bindings, files, MG.game_path(used) or used, lod_index=0)
    finally:
        for m in renamed:
            m.lods[0].blender_obj_name = ""
    lines = [f"{n} material(s) built from {os.path.basename(used)}"]
    if missing:
        lines.append(f"{len(missing)} texture(s) not on disk: " + ", ".join(os.path.basename(x) for x in missing[:6]) + (" ..." if len(missing) > 6 else ""))
    if failed:
        lines.append(f"{len(failed)} texture(s) couldn't be read: " + ", ".join(failed[:4]))
    return n, lines


# ---- the model's own graph object, found without asking -----------------------------------------------
# (how the upstream tool picks one: by name first - the model's own name, then names that start
# alike, then names sharing words - and then by what is inside: the graph has to name this very
# model, and to hold textures)
import re as _re


def _stem(path):
    return os.path.splitext(os.path.basename(str(path).replace("\\", "/")))[0].casefold()


def _name_tokens(stem):
    return {t for t in _re.split(r"[^a-z0-9]+", stem.casefold()) if len(t) >= 2}


def graph_name_score(mesh_stem, graph_stem):
    """(3, 0) the same name, (2, 0) one starts with the other, (1, n) words in common - or None."""
    if graph_stem == mesh_stem:
        return 3, 0
    if graph_stem.startswith(mesh_stem) or mesh_stem.startswith(graph_stem):
        return 2, 0
    mt = {t for t in _name_tokens(mesh_stem) if len(t) >= 4}
    gt = {t for t in _name_tokens(graph_stem) if len(t) >= 4}
    exact = mt & gt
    partial = {(a, b) for a in mt for b in gt if a not in exact and b not in exact and (a in b or b in a)}
    aff = len(exact) * 4 + len(partial)
    mp = tuple(t for t in _re.split(r"[^a-z0-9]+", mesh_stem) if t)
    gp = tuple(t for t in _re.split(r"[^a-z0-9]+", graph_stem) if t)
    if not aff and len(mp) >= 3 and len(gp) >= 3 and mp[:2] == gp[:2] and any(c.isdigit() for c in mp[1]):
        aff = 2                                # (cus_03_gear / cus_03_mask: one model, sibling graphs)
    return (1, aff) if aff else None


def _family_reference(mesh_stem, graph_stem, refs):
    """base_01.mmb dressed by base.mgraphobject, which names base_bind.mmb."""
    m = _re.fullmatch(r"(.+)_\d+", mesh_stem)
    return bool(m and graph_stem == m.group(1) and any(_stem(r) == graph_stem + "_bind" for r in refs))


def _game():
    """(game_pull, game_ui) when reading from the game is set up, else (None, None)."""
    try:
        from . import game_pull as GP, game_ui
        if GP.ready() and not game_ui.building():
            return GP, game_ui
    except Exception:                          # noqa: BLE001
        pass
    return None, None


MAX_GRAPHS_LOOKED_AT = 24
MAX_GRAPHS_SEARCHED_INSIDE = 4000
_loose_graphs = {}
_found_graphs = {}


def loose_graphs(root):
    """Every graph object among the loose game files under `root`: the game keeps them in
    <top folder>/graph objects/. (Listed once a session per folder; Reload scripts forgets.)"""
    try:
        tops = [e.path for e in os.scandir(root) if e.is_dir() and e.name.lower() in MG.GAME_TOPS]
    except OSError:
        tops = []
    homes = [g for g in (_child(top, "graph objects") for top in tops) if g and os.path.isdir(g)]
    # (listed again when a graph folder changed: a graph copied in while Blender is open is seen)
    stamp = []
    for g in homes:
        try:
            stamp.append((g, os.stat(g).st_mtime_ns))
            stamp += [(e.path, e.stat().st_mtime_ns) for e in os.scandir(g) if e.is_dir()]
        except OSError:
            pass
    hit = _loose_graphs.get(root)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    got = []
    for g in homes:
        for dp, _dn, fns in os.walk(g):
            got += [os.path.join(dp, f) for f in fns if f.casefold().endswith(".mgraphobject")]
    _loose_graphs[root] = (stamp, got)
    return got


_loose_compounds = {}
PREFERRED_SOURCE = [None]   # (model path, graph object or compound node) chosen in the game browser for one import


def _preferred(model_path, ext):
    p = PREFERRED_SOURCE[0]
    if p and p[0] == os.path.normcase(os.path.abspath(model_path)) and p[1].lower().endswith(ext):
        return p[1]
    return None


def loose_compounds(root):
    """Every compound node among the loose game files under `root`: the game keeps them in
    <top folder>/nodes/compounds/ (listed again when a folder there changed)."""
    try:
        tops = [e.path for e in os.scandir(root) if e.is_dir() and e.name.lower() in MG.GAME_TOPS]
    except OSError:
        tops = []
    homes = []
    for top in tops:
        n = _child(top, "nodes")
        c = _child(n, "compounds") if n and os.path.isdir(n) else None
        if c and os.path.isdir(c):
            homes.append(c)
    stamp = []
    for g in homes:
        try:
            stamp.append((g, os.stat(g).st_mtime_ns))
            stamp += [(e.path, e.stat().st_mtime_ns) for e in os.scandir(g) if e.is_dir()]
        except OSError:
            pass
    hit = _loose_compounds.get(root)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    got = []
    for g in homes:
        for dp, _dn, fns in os.walk(g):
            got += [os.path.join(dp, f) for f in fns if f.casefold().endswith(".mcompoundnode")]
    _loose_compounds[root] = (stamp, got)
    return got


def compound_candidates(context, model_path):
    """Compound nodes that may draw this model (props often sit in a prefab compound, not in a graph
    object of their own), best first: [(score, affinity, where, game name)] as graph_candidates.
    Found by what they draw (once the game's graph objects and compounds have been read), by name
    among the loose files, and by name in the game's list. Each still has to name the model inside."""
    mesh_stem = _stem(model_path)
    mt = {t for t in _name_tokens(mesh_stem) if len(t) >= 4}
    found = {}

    def add(path, game_name, boost=0):
        st = _stem(game_name or path)
        gt = {t for t in _name_tokens(st) if len(t) >= 4}
        aff = len(mt & gt) * 4 + len({(a, b) for a in mt for b in gt if a != b and (a in b or b in a)})
        sc = 3 if st == mesh_stem else 2 if (st.startswith(mesh_stem) or mesh_stem.startswith(st)) else 1 if aff else 0
        if not sc and not boost:
            return
        key = (game_name or MG.game_path(path) or os.path.abspath(path)).replace("\\", "/").casefold()
        cand = (sc + boost, aff, path, game_name)
        if key not in found or (found[key][2] is None and path) or cand[0] > found[key][0]:
            found[key] = cand

    roots = game_roots(model_path, context.scene.SWOMT.AssetPath)
    pref = _preferred(model_path, ".mcompoundnode")
    if pref:
        add(pref, None, boost=20)              # (chosen in the game browser: first)
    loose = []
    for root in roots:
        loose += loose_compounds(root)
    for p in loose:
        add(p, None)
    # (whatever they are called: a loose compound that names the model inside - not for a whole
    #  unpacked game, where the links read from the game do this)
    if len(loose) <= MAX_GRAPHS_SEARCHED_INSIDE:
        needle = mesh_stem.encode("latin-1", "replace")
        for p in loose:
            try:
                with open(p, "rb") as fh:
                    if needle in fh.read().lower():
                        add(p, None, boost=4)
            except OSError:
                pass
    GP, _gui = _game()
    if GP is not None:
        try:
            for n in GP.compounds_drawing(mesh_stem):
                add(disk_path(n, roots, pull=False), n, boost=6)
        except Exception:                      # noqa: BLE001
            pass
        asked = [mesh_stem] + sorted(mt, key=len, reverse=True)[:2]
        for text in asked:
            try:
                names = GP.search(text, ".mcompoundnode", 40)
            except Exception:                  # noqa: BLE001
                names = []
            for n in names:
                add(disk_path(n, roots, pull=False), n)
    return sorted(found.values(), key=lambda c: (-c[0], -c[1], (c[3] or c[2] or "").casefold()))


def _compound_parent(context, model_path, compound_cand, compound_data):
    """A graph object that places this compound (it often gives the compound its textures as inputs):
    -> (score, affinity, where, game name) or None. From the game's links first, then among the model's
    own graph candidates."""
    game_name = compound_cand[3] or MG.game_path(compound_cand[2]) or ""
    key = game_name.replace("\\", "/").lstrip("/").casefold()
    tail = key.rsplit("/", 1)[-1]
    roots = game_roots(model_path, context.scene.SWOMT.AssetPath)
    GP, _gui = _game()
    if GP is not None and key:
        try:
            for g in GP.users_of_compound(key):
                if g.lower().endswith(".mgraphobject"):
                    return (0, 0, disk_path(g, roots, pull=False), g)
        except Exception:                      # noqa: BLE001
            pass
    for cand in graph_candidates(context, model_path)[:MAX_GRAPHS_LOOKED_AT]:
        try:
            data = _candidate_bytes(cand)
            if not data:
                continue
            refs = {r.replace("\\", "/").lstrip("/").casefold() for r in UM.referenced_compounds(data)}
            if key in refs or any(r.rsplit("/", 1)[-1] == tail for r in refs):
                return cand
        except Exception:                      # noqa: BLE001
            continue
    return None


def find_material_compounds(context, model_path):
    """The compound nodes that draw this model and have textures (theirs, or given them by the graph
    object that places them): [(compound candidate, parent graph candidate or None)], best first."""
    rel = (MG.game_path(model_path) or "").replace("\\", "/").casefold()
    mesh_stem = _stem(model_path)
    roots = game_roots(model_path, context.scene.SWOMT.AssetPath)
    out = []
    for cand in compound_candidates(context, model_path)[:MAX_GRAPHS_LOOKED_AT]:
        try:
            data = _candidate_bytes(cand)
            if not data:
                continue
            refs = {r.replace("\\", "/").lstrip("/").casefold() for r in UM.referenced_meshes(data)}
            if not ((rel in refs) if rel else any(_stem(r) == mesh_stem for r in refs)):
                continue
            parent = _compound_parent(context, model_path, cand, data)
            rich = len({t["path"].casefold() for t in UM.texture_pool(data)})
            if not rich and parent is not None:
                pdata = _candidate_bytes(parent)
                rich = len({t["path"].casefold() for t in UM.texture_pool(pdata or b"")}) if pdata else 0
            if not rich and roots:
                rich = len({t["path"].casefold() for cd in _compound_sources(data, roots).values()
                            for t in UM.texture_pool(cd)})
            if not rich:
                continue
            out.append((cand, parent))
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {cand[3] or cand[2]}: {e}")
    return out


def graph_candidates(context, model_path):
    """Graph objects that may dress this model, best first: [(score, affinity, where, game name)]
    - `where` a file on disk, or None with the game's name for it (not pulled yet)."""
    mesh_stem = _stem(model_path)
    found = {}

    def add(path, game_name, boost=0):
        sc = graph_name_score(mesh_stem, _stem(game_name or path))
        if sc is None and not boost:
            return
        key = (game_name or MG.game_path(path) or os.path.abspath(path)).replace("\\", "/").casefold()
        cand = ((sc[0] if sc else 0) + boost, sc[1] if sc else 0, path, game_name)
        if key not in found or (found[key][2] is None and path):
            found[key] = cand

    linked = _linked_graph(context)
    if linked and os.path.isfile(linked):
        add(linked, None, boost=10)
    pref = _preferred(model_path, ".mgraphobject")
    if pref:
        add(pref, None, boost=20)              # (chosen in the game browser: first)
    try:                                       # the graphs chosen for this model before
        from . import graph_ui
        for p in graph_ui.remembered(MG.model_stem(model_path)):
            add(p, None, boost=8)
    except Exception:                          # noqa: BLE001
        pass
    # loose files: beside the model, and the game's graph folders (<top>/graph objects/...) of the
    # folder of loose files the model sits in
    try:
        for e in os.scandir(os.path.dirname(os.path.abspath(model_path))):
            if e.is_file() and e.name.casefold().endswith(".mgraphobject"):
                add(e.path, None)
    except OSError:
        pass
    loose = []
    for root in game_roots(model_path, context.scene.SWOMT.AssetPath):
        loose += loose_graphs(root)
    for p in loose:
        add(p, None)
    # a model exported under a name of its own: its graph kept the old name, but names the model
    # inside (a plain search of the files; not for a whole unpacked game)
    if len(loose) <= MAX_GRAPHS_SEARCHED_INSIDE:
        try:
            from . import graph_ui
            for p in loose:
                if graph_ui.graph_names_model_fast(p, mesh_stem):
                    add(p, None, boost=4)
        except Exception:                      # noqa: BLE001
            pass
    # the game's own list
    GP, _gui = _game()
    if GP is not None:
        roots = game_roots(model_path, context.scene.SWOMT.AssetPath)
        asked = [mesh_stem]
        parts = mesh_stem.split("_")
        for cut in (1, 2):                     # base_01 -> base: a graph named like the family
            if len(parts) - cut >= 2:
                asked.append("_".join(parts[:-cut]))
        asked += sorted((t for t in _name_tokens(mesh_stem) if len(t) >= 4), key=len, reverse=True)[:2]
        for text in asked:
            try:
                names = GP.search(text, ".mgraphobject", 60)
            except Exception:                  # noqa: BLE001
                names = []
            for n in names:
                add(disk_path(n, roots, pull=False), n)
        # the graph objects that name this model inside, whatever they are called (read once from
        # the game, in the background: see game_pull.build_links)
        try:
            for n in GP.graphs_drawing(mesh_stem):
                add(disk_path(n, roots, pull=False), n, boost=6)
        except Exception:                      # noqa: BLE001
            pass
    model_dir = (MG.game_path(model_path) or "").rsplit("/", 1)[0].casefold()

    def order(c):
        name = (c[3] or MG.game_path(c[2]) or "").replace("\\", "/").casefold()
        return (-c[0], -c[1], not (model_dir and name.startswith(model_dir)), name)
    return sorted(found.values(), key=order)


def _names_model_now(path, stem):
    """Whether the graph file as it is now (this tool's edited text form included, which the
    binary it was made from doesn't show) has mesh nodes for this model."""
    try:
        return bool(MG.GraphFile(MG.working_path(path)).nodes_for_model({stem}))
    except Exception:                          # noqa: BLE001
        return False


def _candidate_bytes(cand):
    """A candidate's bytes as the game has them (binary), read from disk or straight from the game."""
    _sc, _aff, path, game_name = cand
    if path:
        return binary_graph_bytes(path)[0]
    GP, _gui = _game()
    if GP is None:
        return None
    d = GP.read(game_name)
    return d if d and d[:4] == UM.MAGIC else None


def find_material_graphs(context, model_path):
    """The graph objects that dress this model: the best one first, then others that name the same
    model (a model drawn by several graphs gets each mesh from the graph that has it).
    -> [candidate]"""
    import time
    try:
        key = (os.path.abspath(model_path), os.path.getmtime(model_path), _linked_graph(context) or "")
    except OSError:
        key = None
    hit = _found_graphs.get(key)
    if hit is not None and time.monotonic() - hit[0] < 3:       # (asked twice by one import)
        return list(hit[1])
    rel = (MG.game_path(model_path) or "").replace("\\", "/").casefold()
    mesh_stem = _stem(model_path)
    roots = game_roots(model_path, context.scene.SWOMT.AssetPath)
    scored = []
    for cand in graph_candidates(context, model_path)[:MAX_GRAPHS_LOOKED_AT]:
        try:
            data = _candidate_bytes(cand)
            if not data:
                # a graph that only exists in this tool's text form (a mod shipped as text, a hat
                # from Pandora Paint's Hat Studio): it can be loaded and updated, though materials
                # can't be read from it
                if cand[2] and _names_model_now(cand[2], mesh_stem):
                    scored.append((cand[0] * 10000 + 5000, cand))
                continue
            refs = {r.replace("\\", "/").lstrip("/").casefold() for r in UM.referenced_meshes(data)}
            exact = (rel in refs) if rel else any(_stem(r) == mesh_stem for r in refs)
            if not exact and cand[2] and _names_model_now(cand[2], mesh_stem):
                exact = True                   # (the tool's edited form of the graph names it)
            family = _family_reference(mesh_stem, _stem(cand[3] or cand[2]), refs)
            if not (exact or family) or (cand[0] == 1 and not exact):
                continue
            rich = len({t["path"].casefold() for t in UM.texture_pool(data)})
            if not rich:
                croots = roots or game_roots(cand[2]) if cand[2] else roots
                rich = len({t["path"].casefold() for cd in _compound_sources(data, croots).values()
                            for t in UM.texture_pool(cd)}) if croots else 0
            if not rich:
                continue
            scored.append((cand[0] * 10000 + int(exact) * 5000 + int(family) * 2500 + cand[1] * 100 + min(rich, 99), cand))
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {cand[3] or cand[2]}: {e}")
    scored.sort(key=lambda t: -t[0])
    _found_graphs.clear()
    if key is not None:
        _found_graphs[key] = (time.monotonic(), [c for _s, c in scored])
    return [c for _s, c in scored]


def auto_materials(context, model_path=None):
    """Dress the loaded model without being told which graph object to use: finds the graph(s)
    that name this model - the linked one, loose files near the model, the game itself when that
    is set up - and builds the materials, textures and all. -> (number of materials, [lines])."""
    total, lines = _auto_materials(context, model_path or bpy.path.abspath(context.scene.SWOMT.AssetPath))
    auto_materials.last = (total, lines)
    return total, lines


auto_materials.last = (0, [])


PLACEHOLDER_PREFIXES = ("sd_gn_default_", "sd_flat_normal")


def placeholder_note(model_path):
    """When every material the import built for this model has only Snowdrop's placeholder textures
    for colour (default grey and the like): a line saying that's how the game draws it, so a grey
    model isn't taken for a failed import. None otherwise."""
    stem = os.path.splitext(os.path.basename(model_path or ""))[0].casefold()
    mats = {s.material for o in bpy.data.objects if o.type == 'MESH' for s in o.material_slots
            if s.material is not None and s.material.get("afop_material_source")}
    mats = [m for m in mats if stem and stem in m.name.casefold()] or list(mats)
    if not mats:
        return None
    diffuse = [os.path.basename(str(m.get("afop_diffuse") or m.get("afop_diffuse_named") or "")).casefold() for m in mats]
    if not all(d.startswith(PLACEHOLDER_PREFIXES) for d in diffuse):
        return None
    src = sorted({os.path.basename(str(m.get("afop_material_source"))) for m in mats})
    return ("%s gives it only the game's placeholder textures (default grey): that is how the game draws "
            "it - the model has no textures of its own" % ", ".join(src))


def _auto_materials(context, model_path):
    asset = _pkg().asset
    if asset is None or not model_path:
        return 0, ["no model is loaded"]
    graphs = find_material_graphs(context, model_path)
    compounds = None
    if _preferred(model_path, ".mcompoundnode"):   # (a compound chosen in the game browser comes first)
        graphs = []
    if not graphs:
        compounds = find_material_compounds(context, model_path)
        if not compounds:
            GP, _gui = _game()
            return 0, ["no graph object or compound node for this model was found" +
                       (" near it or in the game" if GP is not None else
                        " near it (set up 'From the game' to have it found there, or use Materials > Build)")]
    _GP, gui = _game()
    roots = game_roots(model_path, context.scene.SWOMT.AssetPath)
    total, lines, left = 0, [], None
    used = []
    text_only = []
    names = {m.name for m in asset.meshes if not m.name.casefold().endswith("_cloth_sim")}
    for cand in graphs[:6]:
        path = cand[2]
        if not path and gui is not None:       # (kept with the loose files, like the model itself)
            near = os.path.join(roots[0], "blue", "x") if roots else model_path
            path = gui.pull_hook(near, cand[3])
        if not path:
            continue
        try:
            n, ls = import_materials(context, path, extra_roots=(model_path,), only=left)
        except ValueError as e:
            if "isn't a binary graph object" in str(e):
                text_only.append(os.path.basename(path))
            continue
        except Exception as e:                 # noqa: BLE001
            lines.append(f"{os.path.basename(path)}: {e}")
            continue
        total += n
        lines += ls
        if n:
            used.append(path)
        left = (names if left is None else left) - import_materials.bound
        if not left:
            break
    # meshes no graph object dressed: a compound node that draws them (a prop's prefab, say), with
    # its textures read through the graph object that places it when there is one
    if left is None or left:
        if compounds is None:
            compounds = find_material_compounds(context, model_path)
        for cand, parent in compounds[:6]:
            src = parent or cand
            path = src[2]
            if not path and gui is not None:
                near = os.path.join(roots[0], "blue", "x") if roots else model_path
                path = gui.pull_hook(near, src[3])
            if not path:
                continue
            try:
                n, ls = import_materials(context, path, extra_roots=(model_path,), only=left)
            except Exception as e:             # noqa: BLE001
                lines.append(f"{os.path.basename(path)}: {e}")
                continue
            if n:
                cname = os.path.basename(cand[3] or cand[2] or "")
                ls = [l + (f" (through the compound node {cname})" if parent is not None and i == 0 else "")
                      for i, l in enumerate(ls)]
            total += n
            lines += ls
            if n:
                used.append(path)
            left = (names if left is None else left) - import_materials.bound
            if not left:
                break
    if total:
        note = placeholder_note(model_path)
        if note:
            lines.append(note)
    if total and used:
        try:                                   # (a banshee shows the pattern its graph object names)
            n, line = apply_graph_pattern(used, model_path)
            if line:
                lines.append(line)
        except Exception as e:                 # noqa: BLE001
            lines.append(f"banshee pattern not applied: {e}")
    if not total and not lines:
        lines.append(("%s is this tool's text form of a graph with no game original beside it: it is loaded for "
                      "Update, but materials can't be read from it" % text_only[0]) if text_only
                     else "the model's graph object names no materials for its meshes")
    return total, lines


def _linked_graph(context):
    try:
        from . import graph_ui
        link = graph_ui.active_link(context)
        return link.path if link is not None else ""
    except Exception:                          # noqa: BLE001
        return ""


class AMTAutoMaterials(bpy.types.Operator):
    """Find this model's graph object - the linked one, the loose game files, the game itself when 'From the game' is set up - and build its materials and textures"""
    bl_idname = "amt.auto_materials"
    bl_label = "Find and Load Materials"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _pkg().asset is not None

    def execute(self, context):
        _found_graphs.clear()                  # (asked for: looked for afresh)
        _loose_graphs.clear()
        _dir_cache.clear()
        try:
            n, lines = auto_materials(context)
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, str(e)[:300])
            return {'CANCELLED'}
        print("[AFoPMT] " + " | ".join(lines))
        self.report({'INFO'} if n else {'WARNING'}, " | ".join(lines)[:400])
        return {'FINISHED'}


class AMTImportMaterials(bpy.types.Operator):
    """Build Blender materials for the loaded model from a graph object and the game's loose texture files"""
    bl_idname = "amt.import_materials"
    bl_label = "Materials from Graph Object"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.mgraphobject;*.mcompoundnode", options={'HIDDEN'})
    pick: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return _pkg().asset is not None

    def invoke(self, context, event):
        linked = _linked_graph(context)
        if linked and not self.pick:
            self.filepath = linked
            return self.execute(context)
        src = context.scene.SWOMT.AssetPath
        if src:
            self.filepath = os.path.dirname(src) + os.sep
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            n, lines = import_materials(context, bpy.path.abspath(self.filepath))
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, str(e)[:300])
            return {'CANCELLED'}
        print("[AFoPMT] " + " | ".join(lines))
        self.report({'INFO'} if n else {'WARNING'}, " | ".join(lines)[:400])
        return {'FINISHED'}


# ---- banshee patterns -----------------------------------------------------------------------------
def is_banshee(asset=None):
    asset = _pkg().asset if asset is None else asset
    if asset is None:
        return False
    return "banshee" in str(asset.name).casefold() or any("banshee" in m.name.casefold() for m in asset.meshes)


def _part_materials(part):
    out, seen = [], set()
    for mesh in _pkg().asset.meshes:
        name = mesh.name.casefold()
        if not (("head" in name) if part == "head" else ("body" in name or "weakpoint" in name)) or not mesh.lods:
            continue
        obj = bpy.data.objects.get(mesh.lods[0].blender_obj_name or f"{mesh.name}_LOD0")
        if obj is None or obj.type != "MESH":
            continue
        for slot in obj.material_slots:
            mat = slot.material
            if mat is None or mat.as_pointer() in seen:
                continue
            if not os.path.basename(str(mat.get("afop_shader", ""))).casefold().startswith("px_wildlife_skin"):
                continue
            seen.add(mat.as_pointer())
            out.append(mat)
    return out


PATTERN_EXT = ".mbansheepatterndata"


def pattern_files(context, near=None):
    """The banshee patterns there are to choose from: [(game path, where on disk or None)], from the
    loose game files around the loaded model and from the game's file list when that is set up."""
    return pattern_files_for(game_roots(near or bpy.path.abspath(context.scene.SWOMT.AssetPath)))


def _pattern_label(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    if stem.casefold().startswith("banshee_pattern_data_"):
        stem = stem[len("banshee_pattern_data_"):]
    return stem.replace("_", " ").strip().title() or os.path.basename(path)


_pattern_items = {"key": None, "items": [("__none__", "No patterns found", "")]}


def _pattern_enum(self, context):
    """(kept between draws: listing the patterns is not done on every redraw)"""
    try:
        key = (bpy.path.abspath(context.scene.SWOMT.AssetPath), _game()[0] is not None)
    except Exception:                          # noqa: BLE001
        key = None
    if key != _pattern_items["key"]:
        items = [(p, _pattern_label(p), p) for p, _disk in pattern_files(context)]
        _pattern_items["key"], _pattern_items["items"] = key, items or [("__none__", "No patterns found", "")]
    return _pattern_items["items"]


def apply_pattern_members(members, roots, label):
    """Applies a pattern - {(part, role): game path} for the body and head colour pattern, pattern
    control and coat texture - to the loaded banshee's materials; pieces not on disk are pulled
    from the game when that is set up. -> number of materials changed."""
    applied = compatible = 0
    for part in ("body", "head"):
        cp, kp, tp = members.get((part, "color")), members.get((part, "control")), members.get((part, "coat"))
        if not cp or not kp or not tp:
            raise LookupError(f"{part} pattern data is incomplete")
        found = {x: disk_path(x, roots) for x in (cp, kp)}
        for x, f in found.items():
            if f is None:
                raise LookupError(f"{os.path.basename(x)} isn't on disk or in the game")
        with open(found[cp], "rb") as fh:
            color = ColorPattern.loads(fh.read())
        with open(found[kp], "rb") as fh:
            control = PatternControl.loads(fh.read())
        tex = texture_for_blender(tp, roots)
        if tex is None:
            raise LookupError(f"{os.path.basename(tp)} isn't on disk or in the game")
        image = _load_image(tex, tp, non_color=True)
        colors = tuple(color.rgb(i) for i in range(10))
        mats = _part_materials(part)
        compatible += len(mats)
        for mat in mats:
            if apply_banshee_pattern(mat, image, colors, control, tp):
                mat["afop_banshee_pattern"] = label
                applied += 1
    if not applied:
        raise LookupError("the imported banshee materials lack the nodes patterns need" if compatible
                          else "no imported banshee body or head material found (build the materials first)")
    return applied


def _uid_paths(roots):
    """{(role, UID): [game path]} for the colour patterns and pattern controls the game's banshee
    patterns point at (read from the patterns themselves, pulled when not on disk)."""
    out = {}
    for path, disk in pattern_files_for(roots):
        p = disk or disk_path(path, roots)
        if not p:
            continue
        try:
            with open(p, "rb") as fh:
                m = BansheePatternData.loads(fh.read())
        except (OSError, ValueError):
            continue
        paths = m.member_paths()
        for (part, role), uid in m.reference_targets().items():
            if paths.get((part, role)):
                out.setdefault((role, uid.upper()), []).append(paths[(part, role)])
    return out


_uid_files = {}      # (role, UID) -> game path, for colour patterns / pattern controls read this session


def _member_by_uid(role, uid, roots):
    """A colour pattern ('color') or pattern control ('control') found by the UID inside it - for one
    no banshee pattern file points at: the game's files of that kind are read (pulled when not on
    disk) until it is found; what was read is kept for the session."""
    if not uid:
        return None
    hit = _uid_files.get((role, uid))
    if hit:
        return hit
    ext, parser = (".mcolorpattern", ColorPattern) if role == "color" else (".mpatterncontrol", PatternControl)
    names = {}
    for root in roots:
        for dp, _dn, fns in os.walk(root):
            for f in fns:
                if f.casefold().endswith(ext):
                    p = os.path.join(dp, f)
                    names.setdefault((MG.game_path(p) or p).casefold(), (MG.game_path(p) or p, p))
    GP, _gui = _game()
    if GP is not None:
        try:
            for n in GP.names_with_ext(ext):
                names.setdefault(n.casefold(), (n, None))
        except Exception:                      # noqa: BLE001
            pass
    seen = {p for (r, _u), p in _uid_files.items() if r == role}
    for game_name, disk in sorted(names.values()):
        if game_name in seen:
            continue
        p = disk or disk_path(game_name, roots)
        if not p:
            continue
        try:
            with open(p, "rb") as fh:
                got = parser.loads(fh.read()).uid.upper()
        except (OSError, ValueError):
            continue
        _uid_files[(role, got)] = game_name
        if got == uid:
            return game_name
    return None


def pattern_files_for(roots):
    found = {}
    for root in roots:
        for dp, _dn, fns in os.walk(root):
            for f in fns:
                if f.casefold().endswith(PATTERN_EXT):
                    p = os.path.join(dp, f)
                    found.setdefault((MG.game_path(p) or p).casefold(), (MG.game_path(p) or p, p))
    GP, _gui = _game()
    if GP is not None:
        try:
            for n in GP.names_with_ext(PATTERN_EXT):
                found.setdefault(n.casefold(), (n, None))
        except Exception:                      # noqa: BLE001
            pass
    return sorted(found.values(), key=lambda t: os.path.basename(t[0]).casefold())


def apply_graph_pattern(graph_paths, model_path):
    """The pattern a banshee's graph object names (by UID, for its body and head) applied on import,
    as the game shows that banshee. -> (materials changed, line) or (0, None)."""
    if not is_banshee():
        return 0, None
    roots = game_roots(model_path, *graph_paths)
    for gp in graph_paths:
        try:
            data = binary_graph_bytes(gp)[0]
        except Exception:                      # noqa: BLE001
            continue
        if not data:
            continue
        detected = UM.banshee_pattern_bindings(data)
        if not detected:
            continue
        uids = _uid_paths(roots)
        members = {}
        for part, v in detected.items():
            members[(part, "coat")] = v.get("coat")
            for role in ("color", "control"):
                uid = str(v.get(role + "_uid") or "").upper()
                got = uids.get((role, uid)) or ([p] if (p := _member_by_uid(role, uid, roots)) else None)
                if got:
                    members[(part, role)] = got[0]
        try:
            n = apply_pattern_members(members, roots, MG.game_path(gp) or gp)
        except Exception as e:                 # noqa: BLE001
            return 0, f"the pattern {os.path.basename(gp)} names couldn't be applied: {e}"
        return n, f"banshee pattern applied from what {os.path.basename(gp)} names ({n} material(s))"
    return 0, None


class AMTBansheeApply(bpy.types.Operator):
    """Apply a banshee colour pattern to the imported body and head materials: one of the game's (pulled when it isn't among your loose files), or a banshee_pattern_data file you pick"""
    bl_idname = "amt.banshee_apply"
    bl_label = "Apply Banshee Pattern"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    pattern: bpy.props.StringProperty(description="A pattern's game path (from the list)")

    @classmethod
    def poll(cls, context):
        return is_banshee()

    def invoke(self, context, event):
        if self.pattern:
            return self.execute(context)
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            model = bpy.path.abspath(context.scene.SWOMT.AssetPath)
            if self.pattern:
                roots = game_roots(model)
                path = disk_path(self.pattern, roots) if roots else None
                if path is None:
                    raise LookupError(f"{os.path.basename(self.pattern)} isn't on disk or in the game")
            else:
                path = bpy.path.abspath(self.filepath)
                roots = game_roots(path, model)
            with open(path, "rb") as fh:
                manifest = BansheePatternData.loads(fh.read())
            if not roots:
                raise LookupError("the pattern file isn't inside a game folder (blue, dlc1...)")
            applied = apply_pattern_members(manifest.member_paths(), roots, MG.game_path(path) or path)
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, f"Pattern not applied: {e}"[:300])
            return {'CANCELLED'}
        self.report({'INFO'}, f"Applied {manifest.name} to {applied} material(s)")
        return {'FINISHED'}


class AMTBansheeRemove(bpy.types.Operator):
    """Put the banshee materials back as they were imported"""
    bl_idname = "amt.banshee_remove"
    bl_label = "Remove Banshee Pattern"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return is_banshee()

    def execute(self, context):
        n, seen = 0, set()
        for part in ("body", "head"):
            for mat in _part_materials(part):
                if mat.as_pointer() in seen:
                    continue
                seen.add(mat.as_pointer())
                if restore_banshee_pattern(mat):
                    n += 1
        if not n:
            self.report({'WARNING'}, "No applied banshee pattern found")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Original pattern restored on {n} material(s)")
        return {'FINISHED'}


# ---- dangle physics (.mreflex) ----------------------------------------------------------------------
class AMTReflexNode(bpy.types.PropertyGroup):
    record_index: bpy.props.IntProperty()
    node_id: bpy.props.StringProperty()
    parent_id: bpy.props.StringProperty()
    bone_name: bpy.props.StringProperty()
    gravity: bpy.props.FloatProperty(
        name="Gravity", precision=4, soft_min=0.0, soft_max=98.0,
        description="Strength of the constant downward acceleration. At zero, displaced sections may remain raised")
    weight: bpy.props.FloatProperty(
        name="Force Response", precision=4, soft_min=0.0, soft_max=1.0,
        description="How strongly wind and other outside forces move the node. Zero prevents movement; one is the most")
    spring: bpy.props.FloatProperty(
        name="Stiffness", precision=5, soft_min=0.0, soft_max=10.0,
        description="How strongly the node resists bending and returns to rest. Very low values can cause twitching")
    damping: bpy.props.FloatProperty(
        name="Motion Retention", precision=5, soft_min=0.0, soft_max=1.0,
        description="How much movement is kept. Lower values damp movement more")
    limit_1: bpy.props.FloatProperty(name="Limit 1", subtype='ANGLE', precision=2)
    limit_2: bpy.props.FloatProperty(name="Limit 2", subtype='ANGLE', precision=2)
    limit_3: bpy.props.FloatProperty(name="Limit 3", subtype='ANGLE', precision=2)
    limit_4: bpy.props.FloatProperty(name="Limit 4", subtype='ANGLE', precision=2)


class AMTExtras(bpy.types.PropertyGroup):
    reflex_path: bpy.props.StringProperty(name="Dangle physics file")
    reflex_status: bpy.props.StringProperty()
    reflex_nodes: bpy.props.CollectionProperty(type=AMTReflexNode)
    reflex_index: bpy.props.IntProperty()
    reflex_open: bpy.props.BoolProperty(name="Dangle Physics", default=False)


def _weighted_bones(asset, mmb_path):
    P = _pkg()
    out = set()
    try:
        merged = P.get_merged_mmb(mmb_path)
    except Exception:                          # noqa: BLE001
        return out
    for mesh in asset.meshes:
        if not mesh.lods or not mesh.lods[0].vertex_count or not mesh.mesh_bones:
            continue
        slots = list(mesh.mesh_bones.keys())
        try:
            raw = mesh.extract_mesh_file(merged)
            for vw in mesh.lods[0].get_bone_weights(raw):
                for slot, w in vw.items():
                    if w > 0.0 and 0 <= slot < len(slots):
                        out.add(slots[slot])
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] weights of {mesh.name}: {e}")
    return out


def load_reflex(context, path):
    """Reads a .mreflex into the panel's list. -> True if it was read."""
    ex = context.scene.amt_extras
    asset = _pkg().asset
    ex.reflex_nodes.clear()
    ex.reflex_index = 0
    ex.reflex_path = path or ""
    if not path or not os.path.isfile(path):
        ex.reflex_status = "No .mreflex next to the model"
        return False
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        nodes = MR.read_dangle_nodes(data)
        matches = {}
        if nodes and asset is not None:
            import contextlib
            import io
            anchors = MR.read_transform_anchors(data, nodes)
            with contextlib.redirect_stdout(io.StringIO()):
                weighted = _weighted_bones(asset, context.scene.SWOMT.AssetPath)
            bones = [MR.BoneCandidate(index=i, name=b.name, parent_index=b.parent_index,
                                      reflex_matrix=MR.reflect_x_basis(tuple(float(b.matrix[r][c]) for r in range(4) for c in range(4))))
                     for i, b in enumerate(asset.bones)]
            matches = MR.match_dangle_nodes(nodes, bones, weighted, anchors=anchors)
        for node in nodes:
            it = ex.reflex_nodes.add()
            it.record_index = node.record_index
            it.node_id = f"{node.node_id:08X}"
            it.parent_id = f"{node.parent_id:08X}"
            m = matches.get(node.record_index)
            it.bone_name = m.bone_name if m is not None else ""
            it.name = it.bone_name or f"node {it.node_id}"
            it.gravity, it.weight, it.spring, it.damping = node.gravity, node.weight, node.spring, node.damping
            it.limit_1, it.limit_2, it.limit_3, it.limit_4 = node.limits
        ex.reflex_status = (f"{len(nodes)} dangle node(s), {len(matches)} matched to bones" if nodes
                            else "Valid .mreflex with no dangle nodes")
        return True
    except Exception as e:                     # noqa: BLE001
        ex.reflex_status = f"Couldn't read it: {e}"[:200]
        return False


def on_asset_loaded(context):
    """A model was loaded: its paired .mreflex (same name, next to it) is read if there is one."""
    try:
        src = context.scene.SWOMT.AssetPath
        load_reflex(context, MR.paired_mreflex_path(src) if src else "")
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] dangle physics: {e}")


class AMTReflexOpen(bpy.types.Operator):
    """Pick the .mreflex (dangle bone physics) that goes with the loaded model"""
    bl_idname = "amt.reflex_open"
    bl_label = "Select .mreflex"

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.mreflex", options={'HIDDEN'})

    def invoke(self, context, event):
        cur = context.scene.amt_extras.reflex_path or context.scene.SWOMT.AssetPath
        if cur:
            self.filepath = cur if cur.lower().endswith(".mreflex") else os.path.dirname(cur) + os.sep
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        if not load_reflex(context, bpy.path.abspath(self.filepath)):
            self.report({'ERROR'}, context.scene.amt_extras.reflex_status)
            return {'CANCELLED'}
        return {'FINISHED'}


class AMTReflexReload(bpy.types.Operator):
    """Throw away the edits and read the .mreflex again"""
    bl_idname = "amt.reflex_reload"
    bl_label = "Reload"

    def execute(self, context):
        load_reflex(context, context.scene.amt_extras.reflex_path)
        return {'FINISHED'}


class AMTReflexSave(bpy.types.Operator):
    """Write the edited values: over the file with 'Overwrite existing file' (last export's choice), else as a _MOD copy. Everything else in the file is kept byte for byte"""
    bl_idname = "amt.reflex_save"
    bl_label = "Save Dangle Physics"

    @classmethod
    def poll(cls, context):
        ex = context.scene.amt_extras
        return bool(ex.reflex_path) and len(ex.reflex_nodes) > 0

    def execute(self, context):
        ex = context.scene.amt_extras
        src = ex.reflex_path
        try:
            updates = [MR.DangleNodeUpdate(record_index=it.record_index, node_id=int(it.node_id, 16),
                                           gravity=it.gravity, weight=it.weight, spring=it.spring, damping=it.damping,
                                           limits=(it.limit_1, it.limit_2, it.limit_3, it.limit_4))
                       for it in ex.reflex_nodes]
            with open(src, "rb") as fh:
                out = MR.rewrite_dangle_nodes(fh.read(), updates)
            dest = src                         # replaced in place; its first replaced version kept as .bak
            if os.path.isfile(dest) and not os.path.isfile(dest + ".bak"):
                import shutil
                shutil.copy2(dest, dest + ".bak")
            with open(dest + ".tmp", "wb") as fh:
                fh.write(out)
            os.replace(dest + ".tmp", dest)
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, f"Not saved: {e}"[:300])
            return {'CANCELLED'}
        load_reflex(context, dest)
        self.report({'INFO'}, f"Dangle physics written: {os.path.basename(dest)}")
        return {'FINISHED'}


class AMT_UL_reflex(bpy.types.UIList):
    bl_idname = "AMT_UL_reflex"

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=item.bone_name or f"node {item.node_id} (bone not identified)",
                     icon="BONE_DATA" if item.bone_name else "QUESTION")


def draw_materials(layout, context):
    """Materials part of the AFoP panel."""
    asset = _pkg().asset
    if asset is None:
        layout.label(text="Import a model first.", icon="INFO")
        return
    linked = _linked_graph(context)
    row = layout.row(align=True)
    row.scale_y = 1.2
    row.operator("amt.auto_materials", icon="VIEWZOOM", text="Find and load materials")
    row = layout.row(align=True)
    row.operator("amt.import_materials", icon="NODE_MATERIAL",
                 text=f"Build from {os.path.basename(linked)}" if linked else "Build from a graph object...")
    if linked:
        row.operator("amt.import_materials", text="", icon="FILE_FOLDER").pick = True
    layout.label(text="Textures: the loose game files, else pulled from the game.")
    if is_banshee(asset):
        col = layout.column(align=True)
        row = col.row(align=True)
        row.prop(context.scene, "amt_banshee_pattern", text="")
        sub = row.row(align=True)
        sub.enabled = context.scene.amt_banshee_pattern != "__none__"
        op = sub.operator("amt.banshee_apply", text="Apply", icon="BRUSH_DATA")
        op.pattern = context.scene.amt_banshee_pattern if sub.enabled else ""
        row = col.row(align=True)
        row.operator("amt.banshee_apply", text="Pattern file...", icon="FILE_FOLDER").pattern = ""
        row.operator("amt.banshee_remove", text="Remove", icon="LOOP_BACK")


def draw_physics(layout, context):
    """Dangle physics (.mreflex) part of the AFoP panel."""
    if _pkg().asset is None:
        layout.label(text="Import a model first.", icon="INFO")
        return
    ex = context.scene.amt_extras
    row = layout.row(align=True)
    row.label(text=os.path.basename(ex.reflex_path) if ex.reflex_path else "(no .mreflex)")
    row.operator("amt.reflex_open", text="", icon="FILE_FOLDER")
    if ex.reflex_status:
        layout.label(text=ex.reflex_status, icon="ERROR" if "ouldn't" in ex.reflex_status else "INFO")
    if len(ex.reflex_nodes):
        layout.template_list("AMT_UL_reflex", "", ex, "reflex_nodes", ex, "reflex_index", rows=4)
        node = ex.reflex_nodes[min(max(ex.reflex_index, 0), len(ex.reflex_nodes) - 1)]
        nb = layout.box()
        nb.label(text=f"Record {node.record_index}   Node {node.node_id}   Parent {node.parent_id}")
        for f in ("gravity", "weight", "spring", "damping"):
            nb.prop(node, f)
        col = nb.column(align=True)
        col.label(text="Angular Limits")
        for f in ("limit_1", "limit_2", "limit_3", "limit_4"):
            col.prop(node, f)
        row = layout.row(align=True)
        row.operator("amt.reflex_reload", icon="FILE_REFRESH")
        row.operator("amt.reflex_save", icon="EXPORT")


class AMT_PT_extras:
    """(not a panel any more: materials and dangle physics are sections of the one AFoP panel)"""
    @staticmethod
    def draw(self, context):
        draw_materials(self.layout, context)
        draw_physics(self.layout, context)


classes = (AMTReflexNode, AMTExtras, AMTAutoMaterials, AMTImportMaterials, AMTBansheeApply, AMTBansheeRemove,
           AMTReflexOpen, AMTReflexReload, AMTReflexSave, AMT_UL_reflex)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.amt_extras = bpy.props.PointerProperty(type=AMTExtras)
    bpy.types.Scene.amt_banshee_pattern = bpy.props.EnumProperty(
        name="Pattern", items=_pattern_enum,
        description="The game's banshee colour patterns (and any among your loose game files)")


def unregister():
    del bpy.types.Scene.amt_extras
    try:
        del bpy.types.Scene.amt_banshee_pattern
    except AttributeError:
        pass
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
    _dir_cache.clear()
