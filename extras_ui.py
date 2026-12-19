"""Materials from graph objects, banshee patterns and dangle physics (.mreflex).

The format readers and the material builder are the upstream tool's (refactor-dev v0.1.139, in
`upstream/`), used unchanged, on loose files the user points at: a graph object, and the game
folders it sits in (blue/, dlc1/...).
"""
import os
import re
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


def texture_cache_path(logical):
    """Where a game texture's converted copy goes in the texture cache: the game path in lower case.
    The cache is this tool's own folder, so one spelling is used for every path (graph objects
    write 'Player/' and 'NPC/' where the game's file list has 'player/' and 'npc/'; a cache holding
    both spellings of a folder would leave every texture under it unconvertible). ValueError for a
    path that can't be a game path."""
    from . import dest as DEST
    cache = texture_cache_dir()
    try:
        parts = DEST.split_rel(str(logical).casefold())
    except DEST.BadPath as e:
        raise ValueError(str(e)) from None
    out = os.path.join(cache, *parts)
    if not DEST.inside(out, cache):
        raise ValueError(f"{logical} leads outside the texture cache")
    return out


def texture_for_blender(logical, roots):
    """A file Blender can load for a game texture path: the loose file itself when it is a real
    DDS, else a converted copy in the texture cache. None when the file isn't on disk; ValueError
    (with the reason) when it is but can't be converted."""
    src = disk_path(logical, roots)
    if src is None:
        return None
    with open(src, "rb") as fh:
        magic = fh.read(4)
    if magic == b"DDS ":
        return src
    dest = texture_cache_path(logical)
    if os.path.isfile(dest) and os.path.getmtime(dest) >= os.path.getmtime(src):
        return dest
    with open(src, "rb") as fh:
        out = loose_texture_to_dds(fh.read())
    from . import graph_ui
    graph_ui._write_replace(dest, out)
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


_ALPHA_TEST_ONLY = {}


def _alpha_test_only(shader_path, roots):
    """Whether this shader, as its source reads, only alpha-tests its colour alpha and is otherwise
    solid (shader_schema.deferred_solid_cutout). False when its source isn't to hand."""
    key = shader_path.replace("\\", "/").lstrip("/").casefold()
    hit = _ALPHA_TEST_ONLY.get(key)
    if hit is None:
        p = disk_path(shader_path, roots)
        if p is None:
            return False
        try:
            with open(p, "rb") as fh:
                hit = shader_schema.deferred_solid_cutout(fh.read())
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] shader {shader_path}: {e}")
            return False
        _ALPHA_TEST_ONLY[key] = hit
    return hit


_SHADER_OUTPUTS = {}


def _shader_outputs_from_text(text):
    """{"metal_source", "rough_source", "coat_source"} for a deferred shader, as its source reads them
    (shader_schema.output_source: ("constant", value), ("parameter", ...), ("channel", "R"...), ("base",
    "G") for roughness, ("computed", channels); coat None when the shader writes no clear coat). {} for
    another kind of shader."""
    t = text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)
    if not re.search(r"\bdeferred\s*=\s*true\b", t.split("\n", 1)[0]):
        return {}
    out = {}
    if _skin_from_source(t):
        out["skin_source"] = True
    for key, output, base in (("metal_source", "metalness", False), ("rough_source", "roughness", True),
                              ("coat_source", "clearCoat", False)):
        src = shader_schema.output_source(t, output, base_only=base)
        if src or key == "coat_source":
            out[key] = src
    return out


def _skin_from_source(t):
    """Whether a deferred shader is a skin shader as its source has it: its roughness starts from the
    third channel the normal texture unpacks to (UnpackNormalAndAO on Normal), and its ambient
    occlusion comes from the colour texture's alpha (the detail-normal step is handed Color's .w).
    Over the game's 660 deferred shaders that is exactly the Na'vi, player and human skin shaders
    (px_character_navi, _skin_player, _skin_player_arms, _skin_ash_body, _skin_human...): the
    normal texture's blue is their skin roughness, not occlusion."""
    i = t.find("main(")
    body = t[i:] if i >= 0 else t
    stmts = [s.strip() for s in body.split(";")]
    samp, unpacked, defs = {}, {}, {}
    detail_ao = None
    rough = None
    for s in stmts:
        m = re.match(r"float\d?\s+(\w+)\s*=\s*MR_Sample\((\w+)\s*,", s)
        if m:
            samp[m.group(1)] = m.group(2)
        m = re.match(r"UnpackNormalAndAO\((\w+),\s*(\w+),\s*(\w+)\)", s)
        if m:
            unpacked[m.group(3)] = samp.get(m.group(1))
        m = re.match(r"ApplyDetailNormal2?\((\w+),\s*(\w+),\s*(\w+),\s*([\w.]+)", s)
        if m:
            detail_ao = m.group(4)
        m = re.match(r"deferredOut\.roughness\s*=\s*(.+)$", s, re.DOTALL)
        if m and "deferredOut.roughness" not in m.group(1):
            rough = m.group(1)
            continue
        m = re.match(r"(?:float\d?\s+)?(\w+)\s*=\s*(.+)$", s, re.DOTALL)
        if m:
            defs[m.group(1)] = m.group(2)
    if rough is None or not detail_ao:
        return False
    m = re.fullmatch(r"(\w+)\.w", detail_ao)
    if not m or samp.get(m.group(1)) != "Color":
        return False
    need, seen = re.findall(r"\b[A-Za-z_]\w*\b", rough), set()
    while need:
        v = need.pop()
        if v in seen:
            continue
        seen.add(v)
        if v in defs:
            need += re.findall(r"\b[A-Za-z_]\w*\b", defs[v])
    return any(sampler == "Normal" and name in seen for name, sampler in unpacked.items())


def _shader_outputs(shader_path, roots):
    """_shader_outputs_from_text for a shader by its game path ({} when its source isn't to hand)."""
    key = shader_path.replace("\\", "/").lstrip("/").casefold()
    hit = _SHADER_OUTPUTS.get(key)
    if hit is None:
        p = disk_path(shader_path, roots)
        if p is None:
            return {}
        try:
            with open(p, "rb") as fh:
                hit = _shader_outputs_from_text(fh.read())
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] shader {shader_path}: {e}")
            return {}
        _SHADER_OUTPUTS[key] = hit
    return dict(hit)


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


_shader_role_cache = {}
_STANDARD_PINS = {101: ("d", "Color"), 102: ("n", "Normal"), 103: ("m", "Material")}


def _shader_roles(shader_path, roots):
    """{shader pin id: (role, field)} from the shader's own list of inputs (Color -> d, Normal -> n,
    Material -> m, anything else -> its field: DetailNormal, WrinkleMap...). When the shader file
    isn't on disk, the inputs every surface shader shares (101 colour, 102 normal, 103 material)."""
    key = (str(shader_path).replace("\\", "/").casefold(), tuple(roots))
    hit = _shader_role_cache.get(key)
    if hit is not None:
        return hit
    out = {}
    p = disk_path(shader_path, roots) if shader_path else None
    if p:
        try:
            with open(p, "rb") as fh:
                parsed = shader_schema.parse_shader_source(fh.read())
            for smp in parsed["samplers"]:
                if smp["pin_id"] is not None:
                    out[smp["pin_id"]] = (smp["role"] if smp["role"] in ("d", "n", "m") else "aux", smp["field"])
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] shader {shader_path}: {e}")
    if not out:
        out = dict(_STANDARD_PINS)
    _shader_role_cache[key] = out
    return out


_RO_GRAPHS = {}          # (file, its time and size) -> a GraphFile only read from: a graph isn't parsed again per use


def _graph_readonly(path):
    """A graph as it is on disk, for reading only - parsed once while the file stays the same."""
    p = MG.working_path(path)
    try:
        st = os.stat(p)
        k = (os.path.normcase(os.path.abspath(p)), st.st_mtime_ns, st.st_size)
    except OSError:
        return MG.GraphFile(path)
    g = _RO_GRAPHS.get(k)
    if g is None:
        g = MG.GraphFile(path)
        _RO_GRAPHS[k] = g
        while len(_RO_GRAPHS) > 24:
            _RO_GRAPHS.pop(next(iter(_RO_GRAPHS)))
    return g


def structural_materials(graph_path, roots):
    """What the graph object itself wires, read from its decoded nodes - no file names involved:
    {mesh name (casefold): {"shader", "d", "n", "m", "aux": {field: path}}}. A mesh drawn by several
    alternative nodes (the player body: its skin shader, whose colour/normal/material the game fills in
    from the character's customisation, beside a basic node wired to the body's own textures) takes
    its shader from the node with the most texture inputs wired, and its colour/normal/material from
    the node that has them as files; the textures on the shader's other inputs (a detail normal, a
    wrinkle map) stay on those inputs."""
    g = _graph_readonly(graph_path)
    nodes = {}
    for nid in g.ids():
        f = {a: b for a, b, *_ in g.fields(nid)}
        mesh = str(f.get("MeshName") or "").strip().strip('"')
        if not mesh:
            continue
        shader = str(f.get("ShaderFile") or "").strip().strip('"')
        roles = _shader_roles(shader, roots)
        consts, wired = {}, 0
        for pin, _nm, _src, _sp, _desc, val, vtype, _kind in g.pins(nid):
            sp = pin - 9000 if pin >= 9000 else pin
            if sp in roles:
                wired += 1
                if vtype == "texture" and val:
                    consts[sp] = str(val).strip().strip('"')
        nodes.setdefault(mesh.casefold(), []).append((wired, shader, roles, consts))
    out = {}
    for mesh, cands in nodes.items():
        primary = max(cands, key=lambda c: c[0])
        res = {"shader": primary[1], "d": None, "n": None, "m": None, "aux": {}}
        by_files = sorted(cands, key=lambda c: -sum(1 for sp in c[3] if c[2].get(sp, ("",))[0] in ("d", "n", "m")))
        for role in ("d", "n", "m"):
            for _w, _sh, roles, consts in [primary] + by_files:
                hit = next((path for sp, path in consts.items() if roles.get(sp, ("",))[0] == role), None)
                if hit:
                    res[role] = hit
                    break
        for sp, path in primary[3].items():
            r = primary[2].get(sp)
            if r and r[0] == "aux":
                res["aux"][r[1]] = path
        out[mesh] = res
    return out


def _model_own_textures(model_path):
    """{role: game path} of <model>_d/_n/_m.dds beside the model or in its textures folder."""
    out = {}
    try:
        mp = bpy.path.abspath(model_path or "")
        if not mp or not os.path.isfile(mp):
            return out
        stem = os.path.splitext(os.path.basename(mp))[0].casefold()
        folder = os.path.dirname(mp)
        for d in (folder, _child(folder, "textures")):
            if not d or not os.path.isdir(d):
                continue
            for f in os.listdir(d):
                low = f.casefold()
                for r in ("d", "n", "m"):
                    if low == "%s_%s.dds" % (stem, r) and r not in out:
                        out[r] = MG.game_path(os.path.join(d, f)) or os.path.join(d, f)
    except OSError:
        pass
    return out


def import_materials(context, graph_path, extra_roots=(), only=None):
    """Builds Blender materials for the loaded model's meshes from a graph object (or compound
    node) and the loose game files around it (only: just for these meshes).
    -> (number assigned, [lines]); import_materials.bound = the meshes it dressed."""
    import_materials.bound = set()
    _dir_cache.clear()                         # (folders listed by an earlier import may have new files now)
    P = _pkg()
    asset = P.asset
    if asset is None:
        raise ValueError("no model is loaded")
    # (the game's binary graph: for what only it can tell - meshes drawn from compound nodes. The
    # graph as it is now - edited, saved as text with the binary kept as .bak - is what is wired)
    data, used = binary_graph_bytes(graph_path)
    used = used or graph_path                  # (a text-only graph: itself is the source)
    roots = game_roots(used, graph_path, context.scene.SWOMT.AssetPath, *extra_roots)
    if not roots:
        raise ValueError("the graph object isn't inside a game folder (blue, dlc1...), so its textures can't be found")
    names = [m.name for m in asset.meshes if not m.name.casefold().endswith("_cloth_sim")]
    # What the graph object's own nodes wire - read from the graph as it is now, never from its
    # backup - is the authority for each mesh it has a node for: its shader, and which texture sits
    # on which of the shader's inputs (Color, Normal, Material, Detail Normal...).
    try:
        wired = structural_materials(graph_path, roots)
    except Exception as e:                     # noqa: BLE001
        wired = {}
        print(f"[AFoPMT] {os.path.basename(graph_path)}: its nodes couldn't be read for materials ({e})")
    if data is not None:
        compounds = _compound_sources(data, roots)
        role_pins, param_pins = _shader_pins(data, compounds, roots)
        bindings = UM.material_bindings(data, names, compound_sources=compounds,
                                        shader_role_pins=role_pins, shader_parameter_pins=param_pins)
    else:
        bindings = {}
    for nm in names:                           # (a mesh only the graph as it is now has: a new one, a text graph)
        w_ = wired.get(nm.casefold())
        if nm not in bindings and w_ and any(w_[r] for r in ("d", "n", "m")):
            bindings[nm] = {"d": None, "n": None, "m": None, "shader": w_["shader"], "aux": {}, "parameters": {}}
    if only is not None:
        bindings = {k: v for k, v in bindings.items() if k in only}
    if not bindings:
        raise ValueError(f"{os.path.basename(graph_path)} names no materials for this model's meshes")
    import_materials.bound = set(bindings)
    for name_, b_ in bindings.items():
        w_ = wired.get(name_.casefold())
        if not w_:
            continue
        if w_["shader"]:
            b_["shader"] = w_["shader"]
        for r in ("d", "n", "m"):
            # (a texture the graph's nodes wire now wins; one they don't show - wired in a way that
            # reading isn't made for, such as the banshee's skin - keeps what the game's binary
            # graph gives, never emptied by it: that left the banshee's body and head bare)
            if w_[r]:
                b_[r] = w_[r]
        if w_["aux"]:
            b_["aux"] = dict(w_["aux"])
    # A material the graph gives no colour (the player's body: the game puts the skin on at run time,
    # from the character's customisation) gets the model's own textures, when they sit beside it as
    # <model>_d / _n / _m (p_body_01_fp_m_d.dds next to p_body_01_fp_m.mmb, or in its textures folder).
    own = _model_own_textures(P.asset_path if hasattr(P, "asset_path") else context.scene.SWOMT.AssetPath)
    for b_ in bindings.values():
        if not b_.get("d") and own.get("d"):
            for r in ("d", "n", "m"):
                if own.get(r) and (r == "d" or not b_.get(r) or "flat_normal" in str(b_.get(r)).casefold()):
                    b_[r] = own[r]
    for b_ in bindings.values():               # (what its shader does with the colour texture's alpha, and
        if b_.get("shader"):                   # where its metal comes from)
            if _alpha_test_only(b_["shader"], roots):
                b_["alpha_test_only"] = True
            b_.update(_shader_outputs(b_["shader"], roots))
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
        was = found.get(key)
        if was is None:
            found[key] = cand
        else:                                  # (found again - e.g. a graph named like the model that
            # also names it inside: the better score counts, so it isn't outranked by graphs that
            # only name it inside; a file on disk is kept over a game name)
            score = max(was[0], cand[0])
            found[key] = (score, max(was[1], cand[1]), was[2] or path, was[3] or game_name)

    linked = _linked_graph(context)
    if linked and os.path.isfile(linked):
        add(linked, None, boost=10)
    pref = _preferred(model_path, ".mgraphobject")
    if pref:
        add(pref, None, boost=20)              # (chosen in the game browser: first)
    try:                                       # the graphs chosen for this model before
        from . import graph_ui
        for p in graph_ui.remembered(MG.model_stem(model_path), picked_only=True):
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
    p = MG.working_path(path)
    if not _may_name(p, stem):                 # (the model's name isn't in the file at all: no decoding)
        return False
    try:
        return bool(_graph_readonly(p).nodes_for_model({stem}))
    except Exception:                          # noqa: BLE001
        return False


_may_cache = {}


def _may_name(path, stem):
    """False when `stem` appears nowhere in the file (any letter case): then no mesh node of it can
    name that model - a node's model is its file name, and binary and text graphs both keep file
    names as plain text (checked on all 1,702 graph objects of a game sample). True otherwise, or
    when the file can't be read (the full check then decides)."""
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size, stem.lower())
        hit = _may_cache.get(key)
        if hit is None:
            with open(path, "rb") as fh:
                hit = stem.lower().encode("utf-8", "ignore") in fh.read().lower()
            if len(_may_cache) > 20000:
                _may_cache.clear()
            _may_cache[key] = hit
        return hit
    except OSError:
        return True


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


def _declared_defaults(shader_refs, near):
    """The textures the game's shaders declare as their own defaults (what a slot shows when a graph
    gives it nothing of its own - default grey, a flat normal...), read from the shader files."""
    out = set()
    for ref in shader_refs:
        if not ref:
            continue
        try:
            decls = MG.SHADERS.decls(ref)
            if decls is None and near:
                p = MG.find_game_file(near, ref)
                if p:
                    MG.SHADERS.files[os.path.basename(MG.norm(ref))] = p
                    MG.SHADERS._decls.pop(os.path.basename(MG.norm(ref)), None)
                    decls = MG.SHADERS.decls(ref)
        except Exception:                      # noqa: BLE001
            decls = None
        for d in decls or ():
            if d.get("kind") == "sampler" and d.get("default"):
                out.add(_norm_game(d["default"]))
    return out


def _mesh_materials(asset, mesh_name):
    mesh = next((m for m in asset.meshes if m.name == mesh_name), None)
    obj = None
    if mesh is not None and mesh.lods:
        obj = bpy.data.objects.get(mesh.lods[0].blender_obj_name or f"{mesh_name}_LOD0")
    obj = obj or bpy.data.objects.get(f"{mesh_name}_LOD0")
    if obj is None or obj.type != "MESH":
        return []
    return [s.material for s in obj.material_slots if s.material is not None]


def _stand_ins(asset, meshes, near):
    """Of these meshes, those a graph dressed with nothing of their own -> (stand-ins, missing):
    stand-ins - their colour texture is one the game's shaders declare as a default (the shader file
    says so), or a tiny image of one flat colour (the image says so); missing - the colour texture it
    names isn't on disk or in the game. Never judged by a texture's name. A mesh with no colour texture
    at all is neither (some shaders take their colour from values, not a texture)."""
    mats = {nm: _mesh_materials(asset, nm) for nm in meshes}
    shaders = {str(m.get("afop_shader") or "") for ms in mats.values() for m in ms}
    defaults = _declared_defaults(shaders, near)
    stand, missing = set(), set()
    for nm, ms in mats.items():
        colours = [(m, _norm_game(m.get("afop_diffuse") or m.get("afop_diffuse_named") or "")) for m in ms]
        colours = [(m, c) for m, c in colours if c]
        if not colours:
            continue
        kinds = []
        for m, c in colours:
            if _colour_missing(m):
                kinds.append("missing")
            elif c in defaults or _flat_colour_image(m, c):
                kinds.append("stand")
            else:
                kinds.append(None)
        if all(kinds):
            (stand if "stand" in kinds else missing).add(nm)
    return stand, missing


def _colour_missing(mat):
    """The graph names a colour texture for it that isn't on disk or in the game: nothing was loaded
    (the material has the name, but no texture took its place)."""
    return bool(mat.get("afop_diffuse_named")) and not mat.get("afop_diffuse")


def _image_dims(im):
    """An image's size without loading it: from its DDS file's header; else Blender's, only when the
    image is loaded already. None when it can't be told for free."""
    try:
        path = bpy.path.abspath(im.filepath)
        with open(path, "rb") as fh:
            head = fh.read(20)
        if head[:4] == b"DDS ":
            import struct
            h, w = struct.unpack_from("<II", head, 12)
            return w, h
    except (OSError, ValueError):
        pass
    try:
        return tuple(im.size) if im.has_data else None
    except Exception:                          # noqa: BLE001
        return None


def _flat_colour_image(mat, colour_path):
    """Whether the colour texture a material got is a small image of one flat colour - an engine
    stand-in (default grey, white...), with nothing of the model in it. Judged on the image itself."""
    if not mat.node_tree:
        return False
    base = os.path.basename(colour_path).casefold()
    for n in mat.node_tree.nodes:
        im = getattr(n, "image", None) if n.type == "TEX_IMAGE" else None
        if im is None or os.path.basename(bpy.path.abspath(im.filepath)).casefold() != base:
            continue
        try:
            dims = _image_dims(im)
            if not dims or not (0 < dims[0] <= 64 and 0 < dims[1] <= 64):
                return False                   # (a stand-in is tiny; a model's own textures aren't loaded to tell)
            px = list(im.pixels[:])
        except Exception:                      # noqa: BLE001
            return False
        if not px:
            return False
        for ch in range(3):
            vals = px[ch::4]
            if max(vals) - min(vals) > 0.02:
                return False
        return True
    return False


def _relink_from_stand_in(context, stand_graphs, real_graphs):
    """The graph linked for Update is one that gives this model only stand-in textures, while another
    dresses it for real: that one is linked and switched on instead, the stand-in switched off.
    -> a line, or None."""
    try:
        from . import graph_ui as GUI_
        gs = GUI_._gs(context)
        key = GUI_._key
        stand = {key(p) for p in stand_graphs} | {key(MG.working_path(p)) for p in stand_graphs}
        on = [l for l in gs.links if l.enabled]
        if not on or not all(key(l.path) in stand for l in on) or not real_graphs:
            return None
        model = gs.model or ""
        mem = GUI_._memory()
        if stand & set((mem.get("kept_stand_in") or {}).get(model, [])):
            return None                        # (switched back to it by the user before: their choice)
        best = max(real_graphs, key=lambda t: t[0])[1]
        GUI_._restoring[0] = True
        try:
            for l in gs.links:
                if key(l.path) in stand:
                    l.enabled = False
            link = GUI_.link_graph(context, best)
            link.enabled = True
        finally:
            GUI_._restoring[0] = False
        GUI_._remember_links(context)
        moved = dict(mem.get("relinked") or {})
        moved[model] = sorted(set(moved.get(model, [])) | stand)
        GUI_.remember(None, [], relinked=moved)
        return (f"{', '.join(sorted(os.path.basename(p) for p in stand_graphs))} only gives this model default "
                f"textures or ones the game doesn't have, so {os.path.basename(best)} is linked for Update instead "
                f"(switch it back in the graph list if you meant to use it)")
    except Exception as e:                     # noqa: BLE001
        return f"graph link left as it was ({e})"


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
    why_not = []
    names = {m.name for m in asset.meshes if not m.name.casefold().endswith("_cloth_sim")}
    stand_graphs, real_graphs, stand_meshes = [], [], {}
    relink_ok = set()
    pending = set()                            # (meshes a stand-in graph dressed, nothing real yet)
    looked = 0
    stand_count = {}                           # (mesh: how many graphs gave it only stand-ins)
    settled_all = set()                        # (kept with stand-ins: no graph had better)
    for cand in graphs[:6]:
        if stand_graphs and not (left and pending & left) and real_graphs and looked >= 2:
            break                              # (every stand-in mesh is dressed for real: done)
        looked += 1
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
            else:                              # (said only if no graph object gives it materials)
                why_not.append(f"{os.path.basename(path)}: {e}")
            continue
        except Exception as e:                 # noqa: BLE001
            lines.append(f"{os.path.basename(path)}: {e}")
            continue
        total += n
        lines += ls
        bound = set(import_materials.bound)
        # a graph that gives any of this model's meshes only stand-ins (a quest prototype dressing it in
        # default grey, say) isn't trusted for any of them: they stay open for the next graph. A graph
        # the user has edited (kept in its text form) is theirs and always trusted.
        try:
            edited = bool(MG.binary_of(path))    # (edited here: the game's original kept beside it)
        except Exception:                      # noqa: BLE001
            edited = False
        positive, missing_ = _stand_ins(asset, bound, path) if bound and not edited else (set(), set())
        stand = positive | missing_
        if positive and len(positive) * 2 > len(bound):
            relink_ok.add(path)                # (shown to give stand-ins: the link may move off it)
        if stand and len(stand) * 2 > len(bound):
            # most of what it dresses: a stand-in graph, trusted for none of its meshes
            stand_graphs.append(path)
            stand_meshes[path] = set(stand)
            pending |= set(stand)
            kept = set()
            for nm in stand:
                stand_count[nm] = stand_count.get(nm, 0) + 1
            # (given only stand-ins by two graphs: that's how the game draws it - kept as it is)
            settled = {nm for nm in stand if stand_count[nm] >= 2}
            pending -= settled
            kept |= settled
            settled_all |= settled
        else:
            # (a real graph that gives one mesh among several a stand-in - a tiny eye texture that is one
            # colour, say - is taken as it is: no other graphs are pulled in to look for better)
            kept = bound
            pending -= kept
            if kept:
                real_graphs.append((len(kept), path))
        if n:
            used.append(path)
        left = (names if left is None else left) - kept
        if not left:
            break
    for sg in stand_graphs:                    # (said only when another graph dressed them for real)
        fixed = sorted(nm for nm in stand_meshes.get(sg, ()) if (left is None or nm not in left) and nm not in settled_all)
        if fixed:
            lines.append(f"{os.path.basename(sg)} gives {', '.join(fixed)} only default textures or ones the game "
                         f"doesn't have: dressed from another graph object instead")
    if stand_graphs and real_graphs and set(stand_graphs) <= relink_ok:
        line = _relink_from_stand_in(context, stand_graphs, real_graphs)
        if line:
            lines.append(line)
    if stand_graphs:                           # (the graphs that dressed it for real come first below)
        used = [p for p in used if p not in stand_graphs] + [p for p in used if p in stand_graphs]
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
                _pattern_note["text"] = line
        except Exception as e:                 # noqa: BLE001
            lines.append(f"banshee pattern not applied: {e}")
    if not total and not lines:
        lines.append(("%s is this tool's text form of a graph with no game original beside it: it is loaded for "
                      "Update, but materials can't be read from it" % text_only[0]) if text_only
                     else ("no materials: " + why_not[0]) if why_not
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
    filter_glob: bpy.props.StringProperty(default="*.mgraphobject;*.mcompoundnode;*.mgraphobject.bak;*.mcompoundnode.bak",
                                          options={'HIDDEN'})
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
def _norm_game(path):
    """A game path in one form for comparing: forward slashes, no leading slash, any letter case."""
    p = str(path or "").replace("\\", "/").strip()
    if p and os.path.isabs(p):
        p = MG.game_path(p) or p
    return p.lstrip("/").casefold()


def _material_coat(mat):
    """The pattern-coat texture a material was imported with (its game path, compared form), or ''."""
    return _norm_game(mat.get("afop_banshee_original_pattern_coat") or mat.get("afop_pattern_coat") or "")


def _skin_materials(asset=None):
    """The loaded model's materials a coat pattern goes on: those imported with a pattern-coat texture
    (read from the materials, never from mesh or model names)."""
    asset = _pkg().asset if asset is None else asset
    if asset is None:
        return []
    out, seen = [], set()
    for mesh in asset.meshes:
        if not mesh.lods:
            continue
        obj = bpy.data.objects.get(mesh.lods[0].blender_obj_name or f"{mesh.name}_LOD0")
        if obj is None or obj.type != "MESH":
            continue
        for slot in obj.material_slots:
            mat = slot.material
            if mat is None or mat.as_pointer() in seen or not _material_coat(mat):
                continue
            seen.add(mat.as_pointer())
            out.append(mat)
    return out


def is_banshee(asset=None):
    """Whether the loaded model takes banshee patterns: it has materials with a pattern-coat texture."""
    return bool(_skin_materials(asset))


def _coat_thumb(logical, roots):
    """A coat texture as a small list of pixel values for comparing (16 x 16, RGBA), or None. Kept in
    the texture cache between sessions (by the texture's game path and its file's size and time), so
    a texture is only ever loaded once for this."""
    k = (_norm_game(logical), tuple(roots or ()))
    if k in _THUMBS:
        return _THUMBS[k]
    out = None
    try:
        src = disk_path(logical, roots) if roots else None
        stamp = None
        if src:
            st = os.stat(src)
            stamp = "%s|%d|%d" % (_norm_game(logical), st.st_size, int(st.st_mtime))
            out = _thumb_store().get(stamp)
        if out is None and src:
            tex = texture_for_blender(logical, roots)
            if tex:
                im = _load_image(tex, logical, non_color=True)
                c = im.copy()
                c.scale(16, 16)
                out = [round(v, 4) for v in c.pixels[:]]
                bpy.data.images.remove(c)
                store = _thumb_store()
                store[stamp] = out
                _trim_thumbs(store)
                _save_thumbs_soon()
    except Exception:                          # noqa: BLE001
        out = None
    _THUMBS[k] = out
    return out


_THUMBS = {}
_THUMB_FILE = {"data": None}


def _thumb_path():
    return os.path.join(texture_cache_dir(), "coat_thumbs.json")


def _thumb_store():
    if _THUMB_FILE["data"] is None:
        import json
        try:
            with open(_thumb_path(), encoding="utf-8") as fh:
                got = json.load(fh) or {}
        except (OSError, ValueError):
            got = {}
        # a few entries per texture - its newest copies' (earlier versions kept one per copy, which
        # grew with every re-pull): older ones dropped, and the file written again smaller
        _THUMB_FILE["data"] = got
        if _trim_thumbs(got):
            _save_thumbs()
    return _THUMB_FILE["data"]


THUMBS_PER_TEXTURE = 4


def _trim_thumbs(store):
    """Keeps the newest few entries of each texture (a copy in each of a few pulled folders), drops
    the rest. -> whether any was dropped."""
    by = {}
    for k in store:
        parts = k.split("|")
        try:
            when = int(parts[-1])
        except (ValueError, IndexError):
            when = 0
        by.setdefault(parts[0], []).append((when, k))
    gone = 0
    for lst in by.values():
        lst.sort(reverse=True)
        for _w, k in lst[THUMBS_PER_TEXTURE:]:
            store.pop(k, None)
            gone += 1
    return gone > 0


def _save_thumbs_soon():
    """Written once after the work that made them (an import's pattern matching makes several)."""
    try:
        if not bpy.app.timers.is_registered(_save_thumbs_timer):
            bpy.app.timers.register(_save_thumbs_timer, first_interval=0.5)
    except Exception:                          # noqa: BLE001
        _save_thumbs()


def _save_thumbs_timer():
    _save_thumbs()
    return None


def _save_thumbs():
    import json
    try:
        os.makedirs(os.path.dirname(_thumb_path()), exist_ok=True)
        tmp = _thumb_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_THUMB_FILE["data"] or {}, fh)
        os.replace(tmp, _thumb_path())
    except OSError:
        pass


def _thumb_diff(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / max(1, len(a))


def _assign_parts(coats, roots):
    """{material: 'body' | 'head'} for the loaded model's pattern materials, given a pattern's body and
    head coat textures: a material whose own coat is one of them takes that part; otherwise the part
    whose coat image looks most like the material's own coat (the game's shared coat sets are painted
    for the same layout as each banshee's own). Names play no part."""
    mats = _skin_materials()
    want = {part: _norm_game(c) for part, c in coats.items() if c}
    out, rest = {}, []
    for m in mats:
        hit = next((part for part, c in want.items() if c == _material_coat(m)), None)
        if hit:
            out[m] = hit
        else:
            rest.append(m)
    if rest and len(want) == 2:
        thumbs = {part: _coat_thumb(coats[part], roots) for part in want}
        if all(thumbs.values()):
            for m in rest:
                own = _coat_thumb(_material_coat(m), roots)
                if own:
                    out[m] = min(thumbs, key=lambda part: _thumb_diff(own, thumbs[part]))
    return out


def _coat_set_distance(body_coat, head_coat, roots):
    """How unlike a coat set (body, head) the loaded model's own coats look - lower is closer; None
    when the images can't be read."""
    tb, th = _coat_thumb(body_coat, roots), _coat_thumb(head_coat, roots)
    if not tb or not th:
        return None
    ds = []
    for m in _skin_materials():
        own = _coat_thumb(_material_coat(m), roots)
        if own:
            ds.append(min(_thumb_diff(own, tb), _thumb_diff(own, th)))
    return sum(ds) / len(ds) if ds else None


_PATTERNS = {"key": None, "list": []}


def _patterns(roots):
    """[(game path, BansheePatternData)] for the game's banshee patterns, read once per set of roots
    (pulled when not on disk)."""
    key = tuple(roots or ())
    if _PATTERNS["key"] != key:
        out = []
        GP, _gui = _game()
        kept = None
        if GP is not None:
            try:
                kept = {k.casefold(): v for k, v in (GP.pattern_texts() or {}).items()}
            except Exception:                  # noqa: BLE001
                kept = None
        for path, disk in pattern_files_for(roots):
            data = None
            try:
                if disk:
                    with open(disk, "rb") as fh:
                        data = fh.read()
                elif kept and path.casefold() in kept:
                    data = kept[path.casefold()]   # (kept when the graph objects were read: no game read)
                elif GP is not None:
                    data = GP.read(path)       # (read where it is: not pulled onto disk just to be looked at)
                else:
                    p = disk_path(path, roots)
                    if p:
                        with open(p, "rb") as fh:
                            data = fh.read()
                if data:
                    out.append((path, BansheePatternData.loads(data)))
            except Exception:                  # noqa: BLE001
                continue
        _PATTERNS["key"], _PATTERNS["list"] = key, out
    return _PATTERNS["list"]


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


_NONE_ID, _FILE_ID = "__none__", "__file__"
_pattern_items = {"key": None, "items": []}
_pattern_note = {"text": ""}
_pattern_busy = [False]


def _applied_pattern():
    """The pattern on the loaded model's materials now (as the dropdown shows it), or ''."""
    for m in _skin_materials():
        v = str(m.get("afop_banshee_pattern") or "")
        if v:
            return v
    return ""


# ---- pattern swatches: each pattern in the dropdown shows its colours (body's 10 over head's 10).
# Made from the pattern's colour files, read a few at a time after the dropdown first lists them
# (they may be in the game, not on disk), and kept in the texture cache so they show at once after.
_SWATCH = {"pcoll": None, "icons": {}, "store": None, "todo": [], "tried": set(), "gen": 0, "roots": ()}
SWATCHES_PER_TICK = 6


def _swatch_path():
    return os.path.join(texture_cache_dir(), "pattern_swatches.json")


def _swatch_store():
    if _SWATCH["store"] is None:
        import json
        try:
            with open(_swatch_path(), encoding="utf-8") as fh:
                _SWATCH["store"] = json.load(fh) or {}
        except (OSError, ValueError):
            _SWATCH["store"] = {}
    return _SWATCH["store"]


def _save_swatches():
    import json
    try:
        os.makedirs(os.path.dirname(_swatch_path()), exist_ok=True)
        tmp = _swatch_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_SWATCH["store"] or {}, fh)
        os.replace(tmp, _swatch_path())
    except OSError:
        pass


def swatch_pixels(body, head, size=32):
    """A swatch's RGBA floats (rows bottom first, as Blender's are): the body's colours as stripes over
    the top two-thirds, the head's below. body/head: lists of 0xRRGGBB."""
    def rgb(v):
        return (((v >> 16) & 0xFF) / 255.0, ((v >> 8) & 0xFF) / 255.0, (v & 0xFF) / 255.0)
    split = size // 3                          # (rows below this: the head's colours)
    px = []
    for y in range(size):
        row = head if y < split else body
        for x in range(size):
            c = rgb(row[min(len(row) - 1, x * len(row) // size)]) if row else (0.5, 0.5, 0.5)
            px.extend((c[0], c[1], c[2], 1.0))
    return px


def _swatch_icon(path):
    """The dropdown icon (an icon number) for a pattern, or None while its colours aren't known yet
    (then it is queued to be read)."""
    k = path.casefold()
    if k in _SWATCH["icons"]:
        return _SWATCH["icons"][k]
    got = _swatch_store().get(k)
    if not got:
        if k not in _SWATCH["tried"] and path not in _SWATCH["todo"]:
            _SWATCH["todo"].append(path)
            try:
                if not bpy.app.timers.is_registered(_swatch_tick):
                    bpy.app.timers.register(_swatch_tick, first_interval=0.05)
            except Exception:                  # noqa: BLE001
                pass
        return None
    try:
        from bpy.utils import previews   # (not "import bpy.utils.previews": that makes bpy local to the function)
        if _SWATCH["pcoll"] is None:
            _SWATCH["pcoll"] = previews.new()
        pc = _SWATCH["pcoll"]
        prev = pc.get(k) or pc.new(k)
        px = swatch_pixels(got[0], got[1])
        prev.image_size = (32, 32)
        prev.image_pixels_float = px
        prev.icon_size = (32, 32)
        prev.icon_pixels_float = px
        icon = prev.icon_id or None
    except Exception:                          # noqa: BLE001
        icon = None
    _SWATCH["icons"][k] = icon
    return icon


def _member_bytes(path, roots):
    """A pattern member file's bytes: from disk near the model, else read from the game (not pulled)."""
    p = disk_path(path, roots, pull=False) if roots else None
    if p:
        with open(p, "rb") as fh:
            return fh.read()
    GP, _gui = _game()
    if GP is not None:
        return GP.read(path)
    return None


def pattern_colours(m, roots):
    """A pattern's [body colours, head colours] (10 each, 0xRRGGBB), or None."""
    members = m.member_paths()
    out = []
    for part in ("body", "head"):
        cp = members.get((part, "color"))
        data = _member_bytes(cp, roots) if cp else None
        if not data:
            return None
        cpat = ColorPattern.loads(data)
        out.append([int(v) & 0xFFFFFF for v in cpat.colors])
    return out


def _swatch_tick():
    """Reads a few queued patterns' colours; the dropdown is listed again when any were found."""
    todo = _SWATCH["todo"]
    if not todo:
        return None
    batch, todo[:] = todo[:SWATCHES_PER_TICK], todo[SWATCHES_PER_TICK:]
    made = 0
    try:
        pats = dict(_patterns(_SWATCH["roots"]))
    except Exception:                          # noqa: BLE001
        pats = {}
    store = _swatch_store()
    for path in batch:
        _SWATCH["tried"].add(path.casefold())
        m = pats.get(path)
        if m is None:
            continue
        try:
            got = pattern_colours(m, _SWATCH["roots"])
        except Exception:                      # noqa: BLE001
            got = None
        if got:
            store[path.casefold()] = got
            made += 1
    if made:
        _save_swatches()
        _SWATCH["gen"] += 1
        _pattern_items["key"] = None           # (listed again, with the new swatches)
        try:
            for w in bpy.context.window_manager.windows:
                for a in w.screen.areas:
                    if a.type == 'VIEW_3D':
                        a.tag_redraw()
        except Exception:                      # noqa: BLE001
            pass
    return 0.05 if todo else None


def remove_swatches():
    try:
        if bpy.app.timers.is_registered(_swatch_tick):
            bpy.app.timers.unregister(_swatch_tick)
    except Exception:                          # noqa: BLE001
        pass
    try:
        from bpy.utils import previews
        if _SWATCH["pcoll"] is not None:
            previews.remove(_SWATCH["pcoll"])
    except Exception:                          # noqa: BLE001
        pass
    _SWATCH.update(pcoll=None, icons={}, todo=[], tried=set())


def _pattern_enum(self, context):
    """The dropdown: 'as imported', the game's patterns, the one applied now when it isn't among
    them (a file picked from elsewhere), and 'Load pattern file...'. (Kept between draws: listing the
    patterns is not done on every redraw.)"""
    try:
        key = (bpy.path.abspath(context.scene.SWOMT.AssetPath), _game()[0] is not None, _applied_pattern(),
               _SWATCH["gen"])
    except Exception:                          # noqa: BLE001
        key = None
    if key != _pattern_items["key"] or not _pattern_items["items"]:
        items = [(_NONE_ID, "As imported (no pattern)", "Take the pattern off: the materials as the import built them",
                  "LOOP_BACK", 0)]
        listed = set()
        try:
            _SWATCH["roots"] = tuple(game_roots(bpy.path.abspath(context.scene.SWOMT.AssetPath)) or ())
        except Exception:                      # noqa: BLE001
            _SWATCH["roots"] = ()
        for i, (p, _disk) in enumerate(pattern_files(context)):
            icon = _swatch_icon(p)
            items.append((p, _pattern_label(p), p, icon if icon else "BRUSH_DATA", i + 1))
            listed.add(p.casefold())
        now = key[2] if key else ""
        if now and now.casefold() not in listed:
            items.append((now, _pattern_label(now), now, "BRUSH_DATA", len(items)))
        items.append((_FILE_ID, "Load pattern file...", "Pick a banshee_pattern_data file and apply it",
                      "FILE_FOLDER", 100000))
        # (the lists given before are kept a while: Blender may still hold their text while a menu is open)
        _pattern_items.setdefault("kept", []).append(_pattern_items.get("items"))
        del _pattern_items["kept"][:-16]
        _pattern_items["key"], _pattern_items["items"] = key, items
    return _pattern_items["items"]


def _pattern_get(self):
    items = _pattern_enum(self, bpy.context)
    now = _applied_pattern().casefold()
    for it in items:
        if now and it[0].casefold() == now:
            return it[4]
    return 0


def _pattern_set(self, value):
    if _pattern_busy[0]:
        return
    items = _pattern_enum(self, bpy.context)
    ident = next((it[0] for it in items if it[4] == value), None)
    if ident is None or (ident.casefold() == _applied_pattern().casefold() and ident != _FILE_ID):
        return
    _pattern_busy[0] = True
    try:
        try:
            if ident != _FILE_ID:
                _PATTERN_CHOSEN[_chosen_key(bpy.path.abspath(bpy.context.scene.SWOMT.AssetPath))] = ident
        except Exception:                      # noqa: BLE001
            pass
        if ident == _NONE_ID:
            n = remove_patterns()
            _say_pattern(f"pattern taken off {n} material(s)" if n else "no pattern was applied")
        elif ident == _FILE_ID:
            bpy.app.timers.register(_open_pattern_file, first_interval=0.01)
        else:
            try:
                n, name = apply_pattern_path(bpy.context, pattern=ident)
                _say_pattern(f"{name} applied to {n} material(s)")
            except Exception as e:             # noqa: BLE001
                _say_pattern(f"pattern not applied: {e}")
    finally:
        _pattern_busy[0] = False
        _pattern_items["key"] = None


def _say_pattern(text):
    _pattern_note["text"] = text
    print("[AFoPMT] banshee pattern: " + text)
    try:
        for w in bpy.context.window_manager.windows:
            for a in w.screen.areas:
                a.tag_redraw()
    except Exception:                          # noqa: BLE001
        pass


def _open_pattern_file():
    """(from the dropdown: the file browser opens once the dropdown has closed)"""
    try:
        win = bpy.context.window_manager.windows[0]
        with bpy.context.temp_override(window=win):
            bpy.ops.amt.banshee_apply('INVOKE_DEFAULT', pattern="")
    except Exception as e:                     # noqa: BLE001
        _say_pattern(f"the file browser couldn't open: {e}")
    return None


def remove_patterns():
    """Puts every patterned material back as it was imported. -> number of materials."""
    n = 0
    for mat in _skin_materials():
        if restore_banshee_pattern(mat):
            n += 1
    _pattern_items["key"] = None
    return n


def apply_pattern_path(context, pattern=None, filepath=None):
    """Applies one banshee pattern: a game path from the list (pulled when not on disk), or a pattern
    file picked on disk. -> (materials changed, the pattern's name)."""
    model = bpy.path.abspath(context.scene.SWOMT.AssetPath)
    if pattern:
        roots = game_roots(model)
        path = disk_path(pattern, roots) if roots else None
        if path is None:
            raise LookupError(f"{os.path.basename(pattern)} isn't on disk or in the game")
    else:
        path = bpy.path.abspath(filepath or "")
        roots = game_roots(path, model)
    with open(path, "rb") as fh:
        manifest = BansheePatternData.loads(fh.read())
    if not roots:
        raise LookupError("the pattern file isn't inside a game folder (blue, dlc1...)")
    n = apply_pattern_members(manifest.member_paths(), roots, MG.game_path(path) or path)
    _pattern_items["key"] = None
    return n, manifest.name


def apply_pattern_members(members, roots, label):
    """Applies a pattern - {(part, role): game path} for the body and head colour pattern, pattern
    control and coat texture - to the loaded banshee's materials; pieces not on disk are pulled
    from the game when that is set up. -> number of materials changed."""
    applied = compatible = 0
    ready = {}                                 # (every piece of both parts found and read before any
    for part in ("body", "head"):              # material changes: a pattern missing a file leaves none half done)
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
        ready[part] = (color, control, tex, tp)
    parts_of = _assign_parts({part: members.get((part, "coat")) for part in ("body", "head")}, roots)
    for part in ("body", "head"):
        color, control, tex, tp = ready[part]
        image = _load_image(tex, tp, non_color=True)
        colors = tuple(color.rgb(i) for i in range(10))
        mats = [m for m, pt in parts_of.items() if pt == part]
        compatible += len(mats)
        for mat in mats:
            if apply_banshee_pattern(mat, image, colors, control, tp):
                mat["afop_banshee_pattern"] = label
                applied += 1
    if not applied:
        raise LookupError("the imported materials lack the nodes patterns need" if compatible
                          else "no imported material has this pattern's coat textures (build the materials first)")
    return applied


def _uid_paths(roots):
    """{(role, UID): [game path]} for the colour patterns and pattern controls the game's banshee
    patterns point at (read from the patterns themselves, pulled when not on disk)."""
    out = {}
    for _path, m in _patterns(roots):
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
    for root in _pattern_homes(roots):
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


def _pattern_homes(roots):
    """Where the game keeps its pattern files (banshee patterns, colour patterns, pattern
    controls): <top folder>/gameplay/vanity/juice, the only place the game has any. Looking there
    and not through the whole game folder (millions of files) keeps the panel quick."""
    from . import game_pull as GPm
    out = []
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        tops = [root] if os.path.basename(os.path.normpath(root)).lower() in MG.GAME_TOPS else []
        if not tops:
            try:
                tops = [os.path.join(root, n) for n in os.listdir(root) if n.lower() in MG.GAME_TOPS]
            except OSError:
                tops = []
        for t in tops:
            h = GPm._ci_path(t, "gameplay", "vanity", "juice")
            if h and os.path.isdir(h) and h not in out:
                out.append(h)
    return out


def pattern_files_for(roots):
    found = {}
    for root in _pattern_homes(roots):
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


_PATTERN_CHOSEN = {}                            # (model file, compared form) -> the pattern picked for it


def _chosen_key(model_path):
    return os.path.normcase(os.path.abspath(model_path or ""))


_PATTERN_TRIES = 24                             # (patterns tried on import before giving up)


def apply_graph_pattern(graph_paths, model_path):
    """The pattern a banshee's graph object names (by UID, for its body and head) applied on import,
    as the game shows that banshee. -> (materials changed, line) or (0, None)."""
    if not is_banshee():
        return 0, None
    chosen = _PATTERN_CHOSEN.get(_chosen_key(model_path))
    if chosen == _NONE_ID:
        return 0, "banshee pattern left off, as chosen"
    if chosen:
        try:
            n, name = apply_pattern_path(bpy.context, pattern=chosen)
            return n, f"banshee pattern {name} applied again, as chosen ({n} material(s))"
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] the pattern chosen before ({chosen}) couldn't be applied again: {e}")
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
    # None names one (a ridden banshee's comes from its rider at run time): show one of the game's
    # patterns made for this model's own coat textures, the first by name, rather than the bare base
    coats = {_material_coat(m) for m in _skin_materials()}
    pats = [(p, m) for p, m in _patterns(roots) if m.body_coat and m.head_coat]
    fits = [(p, m) for p, m in pats if _norm_game(m.body_coat) in coats and _norm_game(m.head_coat) in coats]
    how = "made for its coat textures"
    if not fits and pats:
        # the game's patterns carry shared coat sets of their own: the set that looks most like this
        # model's own coats
        sets = {}
        for p, m in pats:
            sets.setdefault((_norm_game(m.body_coat), _norm_game(m.head_coat)), []).append((p, m))
        scored = []
        for (bc, hc), members_ in sets.items():
            d = _coat_set_distance(members_[0][1].body_coat, members_[0][1].head_coat, roots)
            if d is not None:
                scored.append((d, bc, members_))
        if scored:
            scored.sort(key=lambda t: (t[0], t[1]))
            fits = scored[0][2]
            how = "on the coat set that looks most like its own"
            later = [pm for t in scored[1:] for pm in t[2]]   # (the next sets, if none of these can be shown)
        else:
            later = []
    else:
        later = []
    if not fits:
        return 0, ("no banshee pattern applied: its graph objects name none, and none of the game's patterns "
                   "could be matched to its coat textures - pick one under the materials")
    # the first that can be shown: a pattern whose pieces this game lacks (a DLC's, say) is passed over
    first_err = None
    for i, (path, m) in enumerate((fits + later)[:_PATTERN_TRIES]):
        try:
            n = apply_pattern_members(m.member_paths(), roots, path)
        except Exception as e:                 # noqa: BLE001
            if first_err is None:
                first_err = f"banshee pattern {_pattern_label(path)} couldn't be applied: {e}"
            continue
        if i == 0:
            why = (f"the first of the {len(fits)} {how}" if len(fits) > 1 else f"the one {how}")
        else:
            why = f"the first {how} whose files are all in the game ({i} skipped for missing files)"
        return n, (f"banshee pattern {_pattern_label(path)} shown ({n} material(s)): its graph objects name none (the game "
                   f"sets it at run time), so it's " + why + " - pick another under the materials")
    return 0, first_err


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
            n, name = apply_pattern_path(context, pattern=self.pattern or None,
                                         filepath=None if self.pattern else self.filepath)
        except Exception as e:                 # noqa: BLE001
            _say_pattern(f"pattern not applied: {e}")
            self.report({'ERROR'}, f"Pattern not applied: {e}"[:300])
            return {'CANCELLED'}
        _say_pattern(f"{name} applied to {n} material(s)")
        try:
            _PATTERN_CHOSEN[_chosen_key(bpy.path.abspath(context.scene.SWOMT.AssetPath))] = (
                self.pattern or MG.game_path(bpy.path.abspath(self.filepath)) or "")
        except Exception:                      # noqa: BLE001
            pass
        self.report({'INFO'}, f"Applied {name} to {n} material(s)")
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
        n = remove_patterns()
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
    """A model was loaded: its paired .mreflex (same name, next to it) is read if there is one
    (when Dangle physics is switched on)."""
    from . import features
    if not features.on("physics"):
        return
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
    filter_glob: bpy.props.StringProperty(default="*.mreflex;*.mreflex.bak", options={'HIDDEN'})

    def invoke(self, context, event):
        cur = context.scene.amt_extras.reflex_path or context.scene.SWOMT.AssetPath
        if cur:
            self.filepath = cur if cur.lower().endswith((".mreflex", ".mreflex.bak")) else os.path.dirname(cur) + os.sep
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


def reflex_owner_path(context):
    """The loaded model's own .mreflex (its name, beside it), whether or not it exists."""
    try:
        src = context.scene.SWOMT.AssetPath
    except Exception:                          # noqa: BLE001
        src = ""
    return os.path.splitext(src)[0] + ".mreflex" if src else ""


def reflex_inherited(context):
    """Whether the .mreflex shown is another model's (a _MOD model reading its base model's file):
    saving over it changes that model's physics too."""
    ex = context.scene.amt_extras
    own = reflex_owner_path(context)
    return bool(ex.reflex_path and own) and os.path.normcase(os.path.abspath(ex.reflex_path)) != os.path.normcase(os.path.abspath(own))


class AMTReflexSave(bpy.types.Operator):
    """Write the edited values into the .mreflex shown, replacing it (its first version kept as .bak); or, for one the model shares with its base model, as the model's own file. Everything else in the file is kept byte for byte"""
    bl_idname = "amt.reflex_save"
    bl_label = "Save Dangle Physics"
    as_own: bpy.props.BoolProperty(
        name="As this model's own file", default=False,
        description="Write <model name>.mreflex beside the model, leaving the shared file as it is")

    def invoke(self, context, event):
        if reflex_inherited(context) and not self.as_own:   # (over another model's file: said, and asked)
            return context.window_manager.invoke_confirm(self, event)
        return self.execute(context)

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
            # the file shown, replaced in place (its first version kept as .bak); or the model's own file
            dest = reflex_owner_path(context) if self.as_own and reflex_owner_path(context) else MG.real_of_bak(src)
            # (a .bak opened is never written: its edits go to the file it backs up)
            if os.path.isfile(dest) and not os.path.isfile(dest + ".bak"):
                import shutil
                shutil.copy2(dest, dest + ".bak")
            import tempfile
            fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(dest) + ".", suffix=".tmp",
                                       dir=os.path.dirname(os.path.abspath(dest)))
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(out)
                os.replace(tmp, dest)
            except BaseException:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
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
        col.prop(context.scene, "amt_banshee_pattern", text="Pattern")
        if _pattern_note["text"]:
            col.label(text=_pattern_note["text"][:120], icon="INFO")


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
        if reflex_inherited(context):          # (the base model's file: where Save writes is said plainly)
            own = os.path.basename(reflex_owner_path(context))
            layout.label(text=f"{os.path.basename(ex.reflex_path)} belongs to another model too", icon="INFO")
            row.operator("amt.reflex_save", text=f"Save as {own}", icon="EXPORT").as_own = True
            layout.operator("amt.reflex_save", text=f"Save over {os.path.basename(ex.reflex_path)} (shared)",
                            icon="ERROR").as_own = False
        else:
            row.operator("amt.reflex_save", text=f"Save {os.path.basename(ex.reflex_path)}", icon="EXPORT")



classes = (AMTReflexNode, AMTExtras, AMTAutoMaterials, AMTImportMaterials, AMTBansheeApply, AMTBansheeRemove,
           AMTReflexOpen, AMTReflexReload, AMTReflexSave, AMT_UL_reflex)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.amt_extras = bpy.props.PointerProperty(type=AMTExtras)
    bpy.types.Scene.amt_banshee_pattern = bpy.props.EnumProperty(
        name="Pattern", items=_pattern_enum, get=_pattern_get, set=_pattern_set,
        description="The banshee colour pattern on the materials: choosing one applies it, 'As imported' takes it "
                    "off, 'Load pattern file...' applies one you pick")


def unregister():
    remove_swatches()
    try:                                       # (coat thumbnails waiting to be written: written now)
        if bpy.app.timers.is_registered(_save_thumbs_timer):
            bpy.app.timers.unregister(_save_thumbs_timer)
            _save_thumbs()
    except Exception:                          # noqa: BLE001
        pass
    del bpy.types.Scene.amt_extras
    try:
        del bpy.types.Scene.amt_banshee_pattern
    except AttributeError:
        pass
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
    _dir_cache.clear()
