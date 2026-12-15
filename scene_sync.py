"""scene_sync.py - the model follows the Blender scene.

On Export All LODs:
  * a mesh whose objects have been deleted from the scene is removed from the model (zeroed out, as
    Remove Mesh does - the game's mesh slots stay, empty);
  * a mesh object added to the scene becomes a NEW mesh of the model, written after the game's own
    meshes - the game's meshes are never overwritten for it. Its name is the object's name; nothing
    has to be named like the game's meshes.

A mesh object with several materials becomes several meshes, as the game has them (one mesh, and one
graph node per pass, per material): the faces of its first material stay that mesh; the faces of each
other material go to a mesh named '<mesh>_<material>' - written into that mesh if the model has it
already, otherwise added as a new one. Nothing needs to be imported first: when the scene has no
model collection or armature, every mesh object in the scene is the model's.

A new mesh starts as a byte copy of the model mesh closest to it (the "template": same skinning,
bone slots and vertex format), so every header field the tool doesn't understand is a valid one.
The copy is placed where the game keeps that kind of data - its header after the last mesh header,
its smallest LOD at the end of the always-loaded header section, its other LODs at the end of the
streamed LOD data, its meshlet blocks (lod_info_type 2) at the end of the file - and every absolute
offset after an insertion is moved. Then the normal exporter writes the object's geometry into it,
and its bounds in the mesh header are measured from what was written.

The 48 bytes after a mesh's name are its bounds over all LODs, in game space (checked on the game's
files): AABB min (3), AABB max (3), farthest vertex from the origin, AABB centre (3), farthest vertex
from the centre, farthest vertex from the vertical axis through the centre.
"""

import io
import math
import os
import re
import contextlib
from struct import pack, unpack

CLOTH_SUFFIXES = ("_CLOTH_RENDER", "_CLOTH_SIM")


def _pkg():
    import sys
    return sys.modules[__package__]


def parse_bytes(data):
    """A SkeletalMeshAsset parsed from .mmb bytes (its prints kept quiet)."""
    sk = _pkg().SkeletalMeshAsset()
    with contextlib.redirect_stdout(io.StringIO()):
        sk.parse(io.BytesIO(bytes(data)))
    return sk


# ---- bytes: append a mesh --------------------------------------------------------------------------
def append_mesh(data, template_index, new_name):
    """.mmb bytes with a copy of mesh `template_index` added as a new last mesh named `new_name`.
    -> (new bytes, index of the new mesh)."""
    data = bytes(data)
    sk = parse_bytes(data)
    T = sk.meshes[template_index]
    size = unpack("<I", data[4:8])[0]
    hdr_end = sk.meshes[-1].header_end
    lods = [l for m in sk.meshes for l in m.lods]
    prim_end = max(l.data_offset + l.data_size for l in lods)
    eof = len(data)
    lit2 = [m for m in sk.meshes if m.lod_info_type == 2]

    # the new header: the template's, with the new name
    name_b = new_name.encode("utf-8")
    if len(name_b) > 0xFFFF:
        raise ValueError("mesh name too long")
    head = data[T.name_offset:T.header_end]
    new_head = pack("<H", len(name_b)) + name_b + head[2 + T.name_length:]
    nd = len(name_b) - T.name_length

    # copies of the template's LOD blocks (and meshlet blocks)
    add_hdr = bytearray()
    add_str = bytearray()
    add_sec = bytearray()
    where = {}
    for l in sorted(T.lods, key=lambda l: l.data_offset):     # (in the template's own order on disk)
        blk = data[l.data_offset:l.data_offset + l.data_size]
        if l.data_offset < size:
            where[l.index] = ("hdr", len(add_hdr))
            add_hdr += blk
        else:
            where[l.index] = ("str", len(add_str))
            add_str += blk
    sec = {}
    if T.lod_info_type == 2:
        for l in T.lods:
            fp = l.data_offset_file_pos
            a, n = unpack("<II", data[fp + 32:fp + 40])
            if a and n:
                sec[l.index] = len(add_sec)
                add_sec += data[a:a + n]

    d1, d2, d3 = len(new_head), len(add_hdr), len(add_str)

    def moved(o):
        if o < hdr_end:
            return o
        if o < size:
            return o + d1
        if o < prim_end:
            return o + d1 + d2
        return o + d1 + d2 + d3

    out = bytearray(data[:hdr_end] + new_head + data[hdr_end:size] + add_hdr
                    + data[size:prim_end] + add_str + data[prim_end:] + add_sec)
    out[4:8] = pack("<I", size + d1 + d2)
    mc = sk.mesh_count_offset
    out[mc:mc + 4] = pack("<I", unpack("<I", data[mc:mc + 4])[0] + 1)
    for m in sk.meshes:
        for l in m.lods:
            fp = l.data_offset_file_pos                 # (header fields: before hdr_end, not moved)
            out[fp:fp + 4] = pack("<I", moved(unpack("<I", data[fp:fp + 4])[0]))
            if m in lit2:
                a = unpack("<I", data[fp + 32:fp + 36])[0]
                if a:
                    out[fp + 32:fp + 36] = pack("<I", moved(a))
    # the new mesh's own offsets
    for l in T.lods:
        nfp = hdr_end + (l.data_offset_file_pos - T.name_offset) + nd
        kind, off = where[l.index]
        base = (size + d1) if kind == "hdr" else (prim_end + d1 + d2)
        out[nfp:nfp + 4] = pack("<I", base + off)
        if l.index in sec:
            out[nfp + 32:nfp + 36] = pack("<I", eof + d1 + d2 + d3 + sec[l.index])
    return bytes(out), len(sk.meshes)


# ---- bounds in the mesh header -----------------------------------------------------------------------------
def measure_bounds(points):
    """The 12 floats the mesh header keeps (see the module docstring), or None."""
    P = [tuple(map(float, p)) for p in points or ()]
    if not P:
        return None
    lo = [min(p[i] for p in P) for i in range(3)]
    hi = [max(p[i] for p in P) for i in range(3)]
    c = [(lo[i] + hi[i]) / 2 for i in range(3)]
    r0 = max(math.sqrt(p[0] ** 2 + p[1] ** 2 + p[2] ** 2) for p in P)
    rc = max(math.dist(p, c) for p in P)
    rxz = max(math.hypot(p[0] - c[0], p[2] - c[2]) for p in P)
    return lo + hi + [r0] + c + [rc, rxz]


def mesh_points(path, mesh_index):
    """Every LOD's vertex positions of one mesh of an .mmb file (game space)."""
    P = _pkg()
    with contextlib.redirect_stdout(io.StringIO()):
        sk = P.SkeletalMeshAsset()
        with open(path, "rb") as fh:
            sk.parse(fh)
        merged = P.get_merged_mmb(path)
        m = sk.meshes[mesh_index]
        raw = m.extract_mesh_file(merged)
        pts = []
        for l in m.lods:
            if l.vertex_count:
                pts += l.get_vertex_positions(raw)
    return sk, pts


def write_bounds(path, mesh_index):
    """Measures a mesh's bounds from its geometry in the file and writes them into its header.
    -> the 12 floats, or None (no geometry)."""
    sk, pts = mesh_points(path, mesh_index)
    b = measure_bounds(pts)
    if b is None:
        return None
    m = sk.meshes[mesh_index]
    at = m.name_offset + 2 + m.name_length
    with open(path, "r+b") as fh:
        fh.seek(at)
        fh.write(pack("<12f", *b))
    return b


def read_bounds(path, mesh_index):
    sk = parse_bytes(open(path, "rb").read())
    m = sk.meshes[mesh_index]
    at = m.name_offset + 2 + m.name_length
    with open(path, "rb") as fh:
        fh.seek(at)
        return list(unpack("<12f", fh.read(48)))


# ---- choosing a template and a name ---------------------------------------------------------------------
def mesh_name_for(obj_name, taken):
    """A new mesh's name from its object's name: without Blender's '.001' and a '_LODn' ending, made
    unique among the model's meshes."""
    base = re.sub(r"\.\d{3}$", "", obj_name)
    base = re.sub(r"_LOD\d+$", "", base) or "mesh"
    # the model's names are plain ASCII: any other letter read back as different bytes, so the object
    # no longer matched its mesh and was added again on every export
    base = "".join(c if 32 <= ord(c) < 127 else "_" for c in base).strip() or "mesh"
    name, i = base, 1
    low = {t.lower() for t in taken}
    while name.lower() in low:
        i += 1
        name = f"{base}_{i}"
    return name


def pick_template(sk, vertex_group_names, skinned):
    """The model mesh a new one is copied from: not cloth, a removed one only when there is no other; for a skinned object the
    mesh whose bone slots cover most of its vertex groups (then the most bone slots); for an
    unskinned one a mesh without bone slots if there is one. Meshes whose data sits in the usual
    places (not lod_info_type 2) are preferred. -> mesh index, or None."""
    names = {b.name: i for i, b in enumerate(sk.bones)}
    want = {names[n] for n in vertex_group_names if n in names}
    best = None
    for m in sk.meshes:
        if m.name.endswith(CLOTH_SUFFIXES) or not m.lods:
            continue
        # a mesh being removed (its object was deleted) still gives the new one its format: deleting
        # the game's meshes and adding one's own in their place is the usual way to replace a model
        live = not (getattr(m, "zeroed_out_in_session", False) or getattr(m, "zeroed_out_in_mmb", False))
        slots = set(m.mesh_bones)
        if skinned:
            key = (live, len(want & slots), m.lod_info_type != 2, len(slots), -m.index)
        else:
            key = (live, 0 if slots else 1, m.lod_info_type != 2, -len(slots), -m.index)
        if best is None or key > best[0]:
            best = (key, m.index)
    return best[1] if best else None


# ---- the Blender side ------------------------------------------------------------------------------------
# new mesh name -> the name of the model mesh it was copied from (for the graph objects: the new mesh's
# nodes are copies of that mesh's nodes, which suit its vertex format, skinning and shaders)
added_templates = {}
IMPORTED_KEY = "amt_imported_meshes"


def _bpy():
    import bpy
    return bpy


MODEL_KEY = "amt_model"


def record_import(collection, mesh_name, model=None):
    """Remembers (in the .blend, on the model's collection) that a mesh was brought into the scene,
    so deleting all its objects later means 'remove it from the model'; and which model the
    collection is (so it is still found after the user renames it)."""
    try:
        if model:
            collection[MODEL_KEY] = model
        have = list(collection.get(IMPORTED_KEY, []))
        if mesh_name not in have:
            have.append(mesh_name)
            collection[IMPORTED_KEY] = have
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] couldn't record the import of {mesh_name}: {e}")


def model_collection(asset, guess=False):
    """The model's collection in the scene: the one marked for this model, else the one holding its
    armature, else the one named like it, else the only marked one; with `guess` (exports with
    nothing imported), else the collection most of the scene's mesh objects are in. None if none."""
    bpy = _bpy()
    if asset is None:
        return None
    marked = [c for c in bpy.data.collections if c.get(MODEL_KEY)]
    for c in marked:
        if c.get(MODEL_KEY) == asset.name:
            return c
    arm = bpy.data.objects.get(asset.name)
    if arm is not None and arm.users_collection and arm.users_collection[0] is not bpy.context.scene.collection:
        return arm.users_collection[0]
    c = bpy.data.collections.get(asset.name)
    if c is not None:
        return c
    if len(marked) == 1:
        return marked[0]
    if not guess or arm is not None:
        return None
    import collections as _c
    cnt = _c.Counter(o.users_collection[0] for o in bpy.context.scene.objects
                     if o.type == 'MESH' and o.users_collection
                     and o.users_collection[0] is not bpy.context.scene.collection)
    return cnt.most_common(1)[0][0] if cnt else None


_collection = model_collection


def _model_in_scene(asset):
    """Whether any of the model's own LOD objects is in the scene (it was imported)."""
    bpy = _bpy()
    return any(bpy.data.objects.get(n) is not None for m in asset.meshes for n in lod_object_names(m))


def output_stem(asset):
    """The file name an export is written under: the model collection's name (without Blender's
    '.001'), or None when there is no collection."""
    c = model_collection(asset, guess=not _model_in_scene(asset))
    if c is None:
        return None
    name = re.sub(r"\.\d{3}$", "", c.name).strip()
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    return name or None


def follow_collection_name(asset, new_stem):
    """After an export under a new name: the armature and the collection's mark take the new name,
    so the reloaded model (named after its file) still finds them."""
    bpy = _bpy()
    c = model_collection(asset, guess=True)
    arm = bpy.data.objects.get(asset.name)
    if arm is not None and arm.name != new_stem:
        other = bpy.data.objects.get(new_stem)
        if other is not None and other is not arm:
            other.name = new_stem + "_old"
        arm.name = new_stem
        if arm.data is not None:
            arm.data.name = new_stem
    if c is not None:
        c[MODEL_KEY] = new_stem


def lod_object_names(mesh):
    out = set()
    for li, lod in enumerate(mesh.lods):
        out.add(f"{mesh.name}_LOD{li}")
        if lod.blender_obj_name:
            out.add(lod.blender_obj_name)
    return out


def deleted_meshes(asset):
    """Meshes brought into the scene earlier whose objects are all gone now. -> [mesh index]."""
    bpy = _bpy()
    coll = _collection(asset)
    imported = set(coll.get(IMPORTED_KEY, [])) if coll is not None else set()
    out = []
    for m in asset.meshes:
        if m.name not in imported or m.zeroed_out_in_session or m.zeroed_out_in_mmb:
            continue
        if not any(bpy.data.objects.get(n) is not None for n in lod_object_names(m)):
            out.append(m.index)
    return out


def _model_objects(asset):
    """Mesh objects of the model in the scene: in its collection (or one inside it) or parented to its
    armature."""
    bpy = _bpy()
    coll = _collection(asset)
    arm = bpy.data.objects.get(asset.name)
    seen = []
    if coll is not None:
        for o in coll.all_objects:
            if o.type == 'MESH' and o not in seen:
                seen.append(o)
    if arm is not None:
        for o in arm.children_recursive:
            if o.type == 'MESH' and o not in seen:
                seen.append(o)
    scene_objs = set(bpy.context.scene.objects)
    if coll is None and arm is None:           # nothing imported: every mesh object in the scene
        return [o for o in bpy.context.scene.objects if o.type == 'MESH']
    return [o for o in seen if o in scene_objs]


def new_objects(asset):
    """Mesh objects of the model that aren't any of its meshes' LOD objects, grouped into new meshes:
    'Hat' (or 'Hat_LOD0') with an optional 'Hat_LOD1'... -> [(base name, {lod: object})]."""
    known = set()
    for m in asset.meshes:
        known |= lod_object_names(m)
    groups = {}
    for o in _model_objects(asset):
        if o.name in known or o.name.endswith(CLOTH_SUFFIXES) or o.get("amt_ignore"):
            continue
        if not len(o.data.vertices):           # (an empty object is no geometry: not a mesh to add)
            continue
        nm = re.sub(r"\.\d{3}$", "", o.name)
        mm = re.match(r"^(.*)_LOD(\d+)$", nm)
        base, li = (mm.group(1), int(mm.group(2))) if mm else (nm, 0)
        groups.setdefault(base, {}).setdefault(li, o)
    return [(b, g) for b, g in groups.items() if g]


MESH_KEY = "amt_mesh"            # on an object read from the model: the mesh it was read from


def take_scene_renames(asset):
    """Objects read from a mesh of the model that now carry another name, with nothing left in the
    scene under the mesh's own names: the mesh is renamed after the object. The mesh takes the new
    name in memory (so the export writes the object as that mesh); write_renames puts it in the
    file afterwards. -> [(mesh index, old name, new name)]."""
    bpy = _bpy()
    by_name = {m.name: m for m in asset.meshes}
    known = set()
    for m in asset.meshes:
        known |= lod_object_names(m)
    taken = set(by_name)
    out = []
    for o in _model_objects(asset):
        src = o.get(MESH_KEY)
        if not src or o.name in known or o.get("amt_ignore"):
            continue
        m = by_name.get(src)
        if m is None or not m.lods or m.name.endswith(CLOTH_SUFFIXES) or any(r[0] == m.index for r in out):
            continue
        if any(bpy.data.objects.get(n) is not None for n in lod_object_names(m)):
            continue                           # the mesh's own object is still there: this one is a copy
        nm = re.sub(r"\.\d{3}$", "", o.name)
        mm = re.match(r"^(.*)_LOD(\d+)$", nm)
        base, li = (mm.group(1), int(mm.group(2))) if mm else (nm, 0)
        if li != 0 or not base or base in taken or base.endswith(CLOTH_SUFFIXES):
            continue
        try:
            base.encode("ascii")
        except UnicodeEncodeError:
            continue
        old = m.name
        taken.add(base)
        out.append((m.index, old, base))
        m.name = base
        if o.name != f"{base}_LOD0" and bpy.data.objects.get(f"{base}_LOD0") is None:
            o.name = f"{base}_LOD0"            # (what the scene shows after the export anyway)
        m.lods[0].blender_obj_name = o.name
        o[MESH_KEY] = base
        coll = _collection(asset)
        if coll is not None:
            coll[IMPORTED_KEY] = [base if n == old else n for n in coll.get(IMPORTED_KEY, [])]
    return out


def rename_mesh_bytes(data, index, new_name):
    """.mmb bytes with mesh `index` renamed (any length: everything after the name moves)."""
    data = bytes(data)
    sk = parse_bytes(data)
    m = sk.meshes[index]
    nb = new_name.encode("ascii")
    p = m.name_offset
    nd = len(nb) - m.name_length
    out = bytearray(data[:p] + pack("<H", len(nb)) + nb + data[p + 2 + m.name_length:])
    out[4:8] = pack("<I", unpack("<I", data[4:8])[0] + nd)
    for mm in sk.meshes:
        for l in mm.lods:
            fp = l.data_offset_file_pos
            nfp = fp + (nd if fp > p else 0)
            out[nfp:nfp + 4] = pack("<I", unpack("<I", data[fp:fp + 4])[0] + nd)
            if mm.lod_info_type == 2:
                a = unpack("<I", data[fp + 32:fp + 36])[0]
                if a:
                    out[nfp + 32:nfp + 36] = pack("<I", a + nd)
    return bytes(out)


def write_renames(path, renames):
    data = open(path, "rb").read()
    for index, _old, new in renames:
        data = rename_mesh_bytes(data, index, new)
    parse_bytes(data)                          # (must still read)
    with open(path, "wb") as f:
        f.write(data)


def auto_bone_slots(asset):
    """A bone slot for every vertex group that carries weight, names a bone of the skeleton and has no
    slot in its mesh yet (what 'Add Bone Slots from Vertex Groups' did by hand). -> [lines]."""
    bpy = _bpy()
    P = _pkg()
    skel = {b.name: i for i, b in enumerate(asset.bones)}
    lines = []
    for m in asset.meshes:
        if not m.mesh_bones or m.zeroed_out_in_session or m.name.endswith(CLOTH_SUFFIXES):
            continue
        used = []
        for li, lod in enumerate(m.lods):
            o = P.BME.find_object_by_name(lod.blender_obj_name or f"{m.name}_LOD{li}")
            if o is None or o.type != 'MESH' or not len(o.vertex_groups):
                continue
            idx = {g.group for v in o.data.vertices for g in v.groups if g.weight > 0}
            used += [g.name for g in o.vertex_groups if g.index in idx and g.name not in used]
        added, full, unknown = [], [], []
        cache = {}
        for name in used:
            si = skel.get(name)
            if si is None:
                unknown.append(name)
                continue
            if si in m.mesh_bones:
                continue
            inv = P._compute_inv_bind_from_skeleton(name)
            if inv is None:
                unknown.append(name)
                continue
            status, _info = P._add_or_reuse_mesh_bone_slot(m, si, inv, used_slots_cache=cache)
            (full if status == 'full' else added).append(name)
        if added:
            lines.append(f"'{m.name}': bone slot(s) added for " + ", ".join(added))
        if full:
            lines.append(f"'{m.name}': NO ROOM for bone slot(s) " + ", ".join(full) + " (256 in use): those weights are not written")
        if unknown:
            lines.append(f"'{m.name}': weights on " + ", ".join(unknown[:6]) + (" ..." if len(unknown) > 6 else "")
                         + " ignored: not bones of this model (Add bones from another .mmb brings bones in)")
    return lines


# ---- UVs that don't fit the mesh's UV encoding -------------------------------------------------------
# A UV set stored as int16 with divisor 32767 holds -1..1; the same two int16 with divisor 4096 hold
# -8..8 (the game has both, told apart by the divisor in the mesh header). UVs outside the range used
# to be clamped silently on export (the old 'Scale UVs' button was the way to squeeze them in).
UV_WIDE = 4096.0
UV_WIDE_REACH = 32767 / 4096.0


def _uv_reach(mesh, obj, ui):
    """Largest |u| or |v| (as stored in the file) of UV layer `ui` of an object."""
    import numpy as np
    me = obj.data
    if ui >= len(me.uv_layers) or not len(me.loops):
        return 0.0
    a = np.empty(len(me.loops) * 2, np.float32)
    me.uv_layers[ui].data.foreach_get("uv", a)
    u, v = a[0::2], a[1::2]
    cv = me.attributes.get(f"mmb_uv{ui}_centred_v")
    centred = bool(cv.data[0].value) if cv is not None and len(cv.data) else \
        bool(v.min() < -0.05 and abs((v.min() + v.max()) / 2.0 - 0.5) < 0.15)
    fv = (v - 0.5) if centred else (1.0 - v)
    return float(max(np.abs(u).max(), np.abs(fv).max()))


def uv_fit(mesh, objs):
    """What the UV sets of a mesh need for these objects to be stored whole.
    -> ([UV sets to store on the wide scale], [lines about sets that can't be stored whole])."""
    divs = getattr(mesh, "uv_divisors", None)
    widen, lines = [], []
    if not divs:
        return widen, lines
    for ui in range(min(mesh.uv_count, len(divs))):
        reach = max([_uv_reach(mesh, o, ui) for o in objs] or [0.0])
        if divs[ui] == 32767.0 and reach > 1.0 + 1e-4:
            widen.append(ui)
            if reach > UV_WIDE_REACH:
                lines.append(f"'{mesh.name}': UV set {ui} reaches {reach:.1f}; the format holds 8, so UVs beyond that are CLAMPED (move those islands nearer 0-1)")
        elif divs[ui] == 4096.0 and reach > UV_WIDE_REACH:
            lines.append(f"'{mesh.name}': UV set {ui} reaches {reach:.1f}; the format holds 8, so UVs beyond that are CLAMPED (move those islands nearer 0-1)")
        elif divs[ui] == 4095.0 and reach > 1.0 + 1e-4:
            lines.append(f"'{mesh.name}': UV set {ui} is a 0-1 only set in this mesh and its UVs reach {reach:.1f}: CLAMPED (keep them inside 0-1)")
    return widen, lines


def widen_uv_sets(asset):
    """Before an export: meshes whose scene objects have UVs past -1..1 in a set stored on the 32767
    scale are switched to the wide scale in memory (the writer then encodes with it). Every LOD of
    such a mesh has to be written. -> ({mesh index: [UV sets]}, [lines])."""
    P = _pkg()
    out, lines = {}, []
    for m in asset.meshes:
        if not m.lods or m.zeroed_out_in_session or m.name.endswith(CLOTH_SUFFIXES):
            continue
        objs = [o for o in (P.BME.find_object_by_name(l.blender_obj_name or f"{m.name}_LOD{li}")
                            for li, l in enumerate(m.lods)) if o is not None and o.type == 'MESH' and len(o.data.vertices)]
        if not objs or P.BME.find_object_by_name(m.lods[0].blender_obj_name or f"{m.name}_LOD0") not in objs:
            continue
        widen, ls = uv_fit(m, objs)
        lines += ls
        if widen:
            for ui in widen:
                m.uv_divisors[ui] = UV_WIDE
            out[m.index] = widen
            lines.append(f"'{m.name}': UV set(s) {', '.join(map(str, widen))} go past 0-1 (tiling): stored on the wide scale (-8..8)")
    return out, lines


def write_uv_divisors(path, widened):
    """Puts the wide divisor in the headers of {mesh index: [UV sets]}."""
    if not widened:
        return
    data = bytearray(open(path, "rb").read())
    sk = parse_bytes(data)
    for mi, sets in widened.items():
        f = _tail_fields(data, sk, sk.meshes[mi])
        if f is None:
            raise ValueError("this model version's header isn't known well enough to change a UV scale")
        infl = f[0]
        n = data[infl + 4]
        for ui in sets:
            at = infl + 5 + 4 * ui
            if ui >= n or unpack("<f", data[at:at + 4])[0] not in (32767.0, UV_WIDE):
                raise ValueError(f"no UV scale found for set {ui} of '{sk.meshes[mi].name}'")
            data[at:at + 4] = pack("<f", UV_WIDE)
    with open(path, "wb") as fh:
        fh.write(data)


def _sync_offsets(asset, path):
    data = open(path, "rb").read()
    for m in asset.meshes:
        for lod in m.lods:
            fp = lod.data_offset_file_pos
            lod.data_offset = unpack("<I", data[fp:fp + 4])[0]


def _IMPORT_FRAME():
    """Where the importer puts a model in Blender: its armature turned 90 degrees about X (the game's
    y up = Blender's z up). The exporter reads coordinates in that frame, so everything is taken
    from the scene as it is seen, through this frame."""
    import math
    from mathutils import Matrix
    return Matrix.Rotation(math.radians(90), 4, 'X')


def _to_armature_space(obj, arm):
    """The exporter reads object-local coordinates (after baking the parent inverse), as the model's
    own imported objects have them. A new object is put in the same space: through its world matrix
    into the armature's - or, with no armature in the scene, into the space the importer would have
    given it (the armature it makes is turned 90 degrees about X: game y up = Blender z up)."""
    pi = obj.matrix_parent_inverse
    # (relative to the armature as it stands now: a model whose armature was moved or turned as a
    # whole is still the same model, not one whose meshes have left their skeleton)
    # (an armature made in Blender, for a model built from the scene, stands in Blender's world
    # like the meshes do: its bones are written from the same frame, see scene_bones)
    imported = arm is not None and arm.type == 'ARMATURE' and "amt_bones_as_imported" in arm
    frame = arm.matrix_world if imported else _IMPORT_FRAME()
    M = frame.inverted() @ obj.matrix_world @ pi.inverted()
    obj.data.transform(M)
    obj.data.update()


def export_armature(asset, obj=None):
    """The armature whose space the model's coordinates are in: the model's own, else the armature
    the object hangs from, else None (Blender's z-up world, turned into the game's y-up)."""
    bpy = _bpy()
    arm = bpy.data.objects.get(asset.name) if asset is not None else None
    if arm is not None and arm.type == 'ARMATURE':
        return arm
    p = obj.parent if obj is not None else None
    while p is not None:
        if p.type == 'ARMATURE':
            return p
        p = p.parent
    return None


_auto_groups = []      # (object, vertex group) added for an export, removed when it ends


def to_export_space(obj, asset):
    """Puts an object's (export copy of its) mesh into the model's space before it is written: an
    object as the importer placed it is unchanged; one moved, or made in Blender's world, lands
    where it is in the scene. Vertices with no bone weight are weighted to the bone the object hangs
    from (its parent bone, else the skeleton's first bone) - a static object needs no rigging."""
    arm = export_armature(asset, obj)
    _to_armature_space(obj, arm)
    me = obj.data
    if not me.uv_layers:                           # (the exporter's tangents need a UV map)
        me.uv_layers.new(name="UVMap")
    if not obj.name.endswith(CLOTH_SUFFIXES):     # (cloth keeps its vertex numbering)
        split_uv_seams(me)
        if len(me.uv_layers) == 1:                 # a second UV set, as the game's meshes have it: a copy
            src = me.uv_layers[0]
            dst = me.uv_layers.new(name="UVMap_copy")
            if dst is not None:
                n = len(me.loops)
                buf = [0.0] * (2 * n)
                src.data.foreach_get("uv", buf)
                dst.data.foreach_set("uv", buf)
    unweighted = [v.index for v in me.vertices if not any(g.weight > 0 for g in v.groups)]
    if not unweighted or asset is None or not asset.bones:
        return
    names = {b.name for b in asset.bones}
    bone = obj.parent_bone if obj.parent_type == 'BONE' and obj.parent_bone in names else asset.bones[0].name
    vg = obj.vertex_groups.get(bone)
    if vg is None:
        vg = obj.vertex_groups.new(name=bone)
        _auto_groups.append((obj, vg.name))
    vg.add(unweighted, 1.0, 'REPLACE')


def split_uv_seams(me, eps=1e-5):
    """The model stores one UV per vertex; Blender stores one per face corner. A vertex where UV
    islands meet must become one vertex per island, or every triangle along the border stretches
    across the texture. Splits the (export copy of the) mesh along every edge whose two faces give
    its vertices different UVs, in any UV set. -> edges split."""
    import bmesh
    if not me.uv_layers or not me.polygons:
        return 0
    bm = bmesh.new()
    bm.from_mesh(me)
    layers = list(bm.loops.layers.uv.values())
    cut = []
    for e in bm.edges:
        if len(e.link_loops) != 2:
            continue
        l1, l2 = e.link_loops
        # loops on the two faces at each end of the edge
        a1, b1 = (l1, l1.link_loop_next)
        a2, b2 = (l2.link_loop_next, l2) if l2.vert is not l1.vert else (l2, l2.link_loop_next)
        for lay in layers:
            if (a1[lay].uv - a2[lay].uv).length > eps or (b1[lay].uv - b2[lay].uv).length > eps:
                cut.append(e)
                break
    if cut:
        bmesh.ops.split_edges(bm, edges=cut)
        bm.to_mesh(me)
        me.update()
    bm.free()
    return len(cut)


def clear_auto_groups():
    for o, name in _auto_groups:
        try:
            vg = o.vertex_groups.get(name)
            if vg is not None:
                o.vertex_groups.remove(vg)
        except ReferenceError:
            pass
    _auto_groups.clear()


def add_new_meshes(context, mod_file, operator=None):
    """Adds every new mesh object of the scene to the exported model file as a new mesh (see the
    module docstring). -> [lines]."""
    bpy = _bpy()
    P = _pkg()
    asset = P.asset
    BME = P.BME
    groups = new_objects(asset)
    if not groups:
        return []
    sw = context.scene.SWOMT
    keep_path = sw.get("AssetPath", "")
    lines = []
    for base, lods in groups:
        lod0 = lods.get(0) or lods[min(lods)]
        vgs = [vg.name for vg in lod0.vertex_groups]
        ti = pick_template(asset, vgs, skinned=bool(vgs))
        parent = next((m for m in asset.meshes if m.name == split_parent.get(base)), None)
        if parent is not None and parent.lods and not parent.name.endswith(CLOTH_SUFFIXES) \
                and not (parent.zeroed_out_in_session or parent.zeroed_out_in_mmb):
            ti = parent.index                   # a second material's mesh: copied from its own mesh
        if ti is None:
            lines.append(f"{lod0.name}: not added - the model has no mesh to base a new one on")
            continue
        T = asset.meshes[ti]
        name = mesh_name_for(base, [m.name for m in asset.meshes])
        data, idx = append_mesh(open(mod_file, "rb").read(), ti, name)
        with open(mod_file, "wb") as fh:
            fh.write(data)
        nm = parse_bytes(data).meshes[idx]
        nm.parent_sk_mesh = asset
        asset.meshes.append(nm)
        asset.mesh_count = len(asset.meshes)
        _sync_offsets(asset, mod_file)

        # objects named as the exporter looks for them: <name>_LOD<n>
        made, restore = [], []
        try:
            for li in range(len(nm.lods)):
                src = lods.get(li)
                want = f"{name}_LOD{li}"
                if src is not None:
                    if src.name != want:
                        if bpy.data.objects.get(want) is not None:
                            bpy.data.objects.get(want).name = want + "_old"
                        src.name = want
                    restore.append((src, src.data))
                    BME._triangulate_object(src, compute_normals=sw.compute_normals_on_export)
                    to_export_space(src, asset)
                    if not src.data.uv_layers:       # (the exporter's tangents need a UV map)
                        src.data.uv_layers.new(name="UVMap")
                        lines.append(f"{lod0.name}: has no UV map - written with empty UVs")
                    nm.lods[li].blender_obj_name = src.name
            o0 = bpy.data.objects.get(f"{name}_LOD0") or lods.get(min(lods))
            d0 = next((d for o, d in restore if o is o0), o0.data)
            for li in range(len(nm.lods)):
                if li in lods:
                    continue
                tmp = make_lod_object(o0, d0, f"{name}_LOD{li}", li)   # LODs the scene doesn't have
                made.append(tmp)
                was = tmp.data
                BME._triangulate_object(tmp, compute_normals=sw.compute_normals_on_export)
                if tmp.data is not was and was.users == 0:
                    bpy.data.meshes.remove(was)
                to_export_space(tmp, asset)
                if not tmp.data.uv_layers:
                    tmp.data.uv_layers.new(name="UVMap")

            # bone slots for vertex groups the template doesn't have
            sw["AssetPath"] = mod_file
            skel = {b.name: i for i, b in enumerate(asset.bones)}
            cache = {}
            o0 = bpy.data.objects.get(f"{name}_LOD0") or lod0
            used_groups = {o0.vertex_groups[g.group].name for v in o0.data.vertices for g in v.groups
                           if g.weight > 0 and g.group < len(o0.vertex_groups)}
            for vg in [g.name for g in o0.vertex_groups if g.name in used_groups]:
                si = skel.get(vg)
                if si is None or si in nm.mesh_bones:
                    continue
                inv = P._compute_inv_bind_from_skeleton(vg)
                if inv is not None:
                    P._add_or_reuse_mesh_bone_slot(nm, si, inv, used_slots_cache=cache)

            wide_uv, uv_lines = uv_fit(nm, [o0])
            for ui in wide_uv:
                nm.uv_divisors[ui] = UV_WIDE
            for li in range(len(nm.lods)):
                BME._write_mod_file(edited_lod_index_per_mesh={idx: li}, out_path=mod_file, src_path=mod_file)
            BME._apply_header_patches(mod_file, nm, asset, operator=operator)
            _sync_offsets(asset, mod_file)
            if wide_uv:
                write_uv_divisors(mod_file, {idx: wide_uv})
                uv_lines.append(f"'{nm.name}': UVs go past 0-1 (tiling): stored on the wide scale (-8..8)")
            for ln in uv_lines:
                print("[AFoPMT] " + ln)
            write_bounds(mod_file, idx)
            write_stats(mod_file, idx)
        finally:
            sw["AssetPath"] = keep_path
            for t in made:
                remove_temp(t)
            for o, d in restore:
                td = o.data
                o.data = d
                if td is not d and td.users == 0:
                    bpy.data.meshes.remove(td)
        coll = _collection(asset)
        if coll is not None:
            record_import(coll, name, asset.name)
        mark_created(name)
        added_templates[name] = T.name
        if base in mesh_materials and base != name:
            mesh_materials[name] = mesh_materials.pop(base)
        if base in split_parent and base != name:
            split_parent[name] = split_parent.pop(base)
        if name in split_parent:
            _remember_split_part(asset, name, split_parent[name])
        lines.append(f"added mesh '{name}' (from {lod0.name}, copied from '{T.name}' for its format"
                     + (f", {len(nm.lods) - len(lods)} LOD(s) made from it" if len(nm.lods) > len(lods) else "")
                     + ")")
    return lines


# ---- several materials on one object -> one mesh per material -----------------------------------------------
mesh_materials = {}   # mesh name -> (object name, material slot index): the material a mesh's textures come from
split_parent = {}     # '<mesh>_<material>' mesh -> the mesh it was split from


def _used_slots(obj):
    n = len(obj.material_slots)
    return sorted({p.material_index for p in obj.data.polygons if p.material_index < max(n, 1)})


def _keep_faces(me, slot):
    import bmesh
    bm = bmesh.new()
    bm.from_mesh(me)
    bmesh.ops.delete(bm, geom=[f for f in bm.faces if f.material_index != slot], context='FACES')
    bmesh.ops.delete(bm, geom=[v for v in bm.verts if not v.link_faces], context='VERTS')
    bm.to_mesh(me)
    bm.free()
    me.update()


def _safe(name):
    return re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_") or "mat"


def material_parts(asset):
    """Meshes of the model that are one material's faces of a scene object with several materials,
    worked out from the scene as it is now (no split needed): {part mesh name: (base mesh name,
    object name, material slot)}. Parts remembered from earlier exports (a material renamed since)
    are included with object and slot None."""
    out = {}
    if asset is None:
        return out
    for o in _model_objects(asset):
        if o.get("amt_ignore") or o.get("amt_split_from") or o.name.endswith(CLOTH_SUFFIXES):
            continue
        nm = re.sub(r"\.\d{3}$", "", o.name)
        mm = re.match(r"^(.*)_LOD(\d+)$", nm)
        base, li = (mm.group(1), int(mm.group(2))) if mm else (nm, 0)
        if li != 0:
            continue
        used = _used_slots(o)
        for k in used[1:]:
            mat = o.material_slots[k].material if k < len(o.material_slots) else None
            out[f"{base}_{_safe(mat.name if mat else f'material{k}')}"] = (base, o.name, k)
    for part, base in list(split_parent.items()) + _split_parts(asset):
        out.setdefault(part, (base, None, None))
    return out


def needs_full_export(asset, mesh_index, lod_index):
    """Why writing one LOD of one mesh wouldn't leave the model as the scene shows it - then the whole
    model is exported instead - or None. One LOD alone is right only for an edit of that LOD: same
    mesh, one material, nothing added to or deleted from the scene."""
    bpy = _bpy()
    m = asset.meshes[mesh_index]
    lod = m.lods[lod_index]
    o = bpy.data.objects.get(lod.blender_obj_name or f"{m.name}_LOD{lod_index}")
    if o is not None and o.type == 'MESH':
        if len(_used_slots(o)) > 1:
            return f"'{o.name}' has faces of {len(_used_slots(o))} materials (each becomes a mesh of the model)"
        if len(o.data.vertices) != lod.vertex_count and len(m.lods) > 1 and any(
                bpy.data.objects.get(l.blender_obj_name or f"{m.name}_LOD{i}") is None for i, l in enumerate(m.lods) if i != lod_index):
            return f"'{o.name}' is new geometry for '{m.name}' (its other LODs have to follow)"
    try:
        new = [b for b, _g in new_objects(asset)]
        if new:
            return "the scene has objects the model doesn't have yet (" + ", ".join(new[:3]) + ")"
        gone = [asset.meshes[i].name for i in deleted_meshes(asset) if i != mesh_index]
        if gone:
            return "meshes were deleted from the scene (" + ", ".join(gone[:3]) + ")"
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")
    return None


def split_materials(asset):
    """Before an export: every model object with faces of several materials keeps only its first
    material's faces (until the export ends), and each other material's faces become an object
    '<mesh>_<material>_LOD<n>' - exported into that mesh if the model has it, otherwise added as a new
    mesh. -> a handle for unsplit()."""
    bpy = _bpy()
    mesh_materials.clear()
    known = {}
    for m in asset.meshes:
        for li, lod in enumerate(m.lods):
            known[f"{m.name}_LOD{li}"] = (m.name, li)
            if lod.blender_obj_name:
                known[lod.blender_obj_name] = (m.name, li)
    temps, restores = [], []
    for o in _model_objects(asset):
        if o.name.endswith(CLOTH_SUFFIXES) or o.get("amt_ignore") or o.get("amt_split_from"):
            continue
        if o.name in known:
            base, li = known[o.name]
        else:
            nm = re.sub(r"\.\d{3}$", "", o.name)
            mm = re.match(r"^(.*)_LOD(\d+)$", nm)
            base, li = (mm.group(1), int(mm.group(2))) if mm else (nm, 0)
        used = _used_slots(o)
        if li == 0:
            mesh_materials[base] = (o.name, used[0] if used else None)
        if len(used) <= 1:
            continue
        mesh_names = {m.name for m in asset.meshes}
        wanted = {}
        for k in used[1:]:
            mat = o.material_slots[k].material if k < len(o.material_slots) else None
            wanted[k] = f"{base}_{_safe(mat.name if mat else f'material{k}')}"
        # a material renamed since its mesh was made: that mesh is reused rather than a new one added
        spare = [n for n, b in _split_parts(asset) if b == base and n in mesh_names and n not in wanted.values()]
        for k in used[1:]:
            if wanted[k] not in mesh_names and spare:
                wanted[k] = spare.pop(0)
        for k in used[1:]:
            part = wanted[k]
            t = o.copy()
            t.data = o.data.copy()
            _keep_faces(t.data, k)
            t.name = f"{part}_LOD{li}"
            t["amt_split_from"] = o.name
            for c in o.users_collection:
                c.objects.link(t)
            temps.append(t)
            split_parent[part] = base
            if li == 0:
                mesh_materials[part] = (t.name, k)
        restores.append((o, o.data))
        o.data = o.data.copy()
        _keep_faces(o.data, used[0])
    return temps, restores


def unsplit(handle):
    """Undoes split_materials: the split objects go, every object gets its own mesh back (and loses
    any vertex group the export added)."""
    bpy = _bpy()
    temps, restores = handle
    clear_auto_groups()
    for t in temps:
        try:
            d = t.data
            bpy.data.objects.remove(t, do_unlink=True)
            if d is not None and d.users == 0:
                bpy.data.meshes.remove(d)
        except ReferenceError:
            pass
    for o, d in restores:
        try:
            cur = o.data
            o.data = d
            if cur is not d and cur.users == 0:
                bpy.data.meshes.remove(cur)
        except ReferenceError:
            pass


# ---- writing a model with no model file loaded -----------------------------------------------------------------
# The mesh header, as decoded from the game's files (v16):
#   name; 48 bytes of bounds; a flag byte (4 on most gear); the vertex layout - a count, a 0 byte, then
#   per element (format, 0, usage, stream<<7 | usage index); the bone slots (inverse bind matrix, column
#   major, + skeleton index); the root bone (u16); lod_info_type; LOD count; the LOD used at each of 8
#   quality levels (a nibble each); the LOD records; per UV set a float (a texel-density hint; its
#   formula is unknown, 1.0 is in the game's range); colour sets; the most bone influences any vertex
#   has; the UV divisor (32767); the two strides; then 0, total vertices, total indices, total LOD data
#   bytes (over all LODs).
# The layout written is the game's 16 + 12 byte one (teeth, eyes, many props): int16 positions with a
# scale, 4 uint8 weights + 4 uint8 bone slots; normal, tangent and one UV set in the second stream.
_LAYOUT_16_12 = bytes.fromhex("0b000000" "0e000200" "0f000300" "3d000480" "3d000580" "13000780")


def _lod_map(lod_count):
    n = [min(i, max(lod_count, 1) - 1) for i in range(8)]
    return bytes(n[i] | (n[i + 1] << 4) for i in range(0, 8, 2))


def _mat16(m):
    return pack("<16f", *[m[r][c] for c in range(4) for r in range(4)])


def build_base(mesh_name, bones, slots, version=16):
    """A minimal .mmb: the skeleton `bones` [(name, local 4x4 Matrix in game space, parent index or
    65535)], and one mesh `mesh_name` of one LOD (a single triangle) skinned to skeleton indices
    `slots`. Every other mesh of an export is copied from this one and given its geometry by the
    exporter. -> bytes."""
    from mathutils import Matrix
    worlds = []
    for i, (nm, loc, par) in enumerate(bones):
        worlds.append(loc if par == 65535 else worlds[par] @ loc)
    head = bytearray()
    head += pack("<I", len(bones))
    for nm, loc, par in bones:
        b = nm.encode("utf-8")
        head += pack("<H", len(b)) + b + _mat16(loc) + pack("<H", par)
    head += pack("<I", 1)
    nb = mesh_name.encode("utf-8")
    m = bytearray(pack("<H", len(nb)) + nb + bytes(48) + b"\x04")
    m += bytes([len(_LAYOUT_16_12) // 4, 0]) + _LAYOUT_16_12
    m += pack("<H", len(slots))
    for si in slots:
        try:
            inv = worlds[si].inverted()
        except ValueError:
            inv = Matrix.Identity(4)
        m += _mat16(inv) + pack("<H", si)
    if slots and version >= 15:
        m += pack("<H", 0)
    elif slots and version in (13, 14):
        m += b"\x00"
    NL = 4                                      # LODs, as the game's gear and props have
    m += b"\x00" + bytes([NL]) + _lod_map(NL)   # lod_info_type 0
    vc, ic, vs, ns = 3, 3, 16, 12
    lod_at = len(m)
    m += bytes(36 * NL)                         # the LOD records, filled below
    m += b"\x01" + pack("<f", 1.0) + b"\x00" + pack("<I", 1) + b"\x01" + pack("<f", 32767.0)
    m += pack("<HH", vs, ns)
    vdata = (pack("<hhhh", 0, 0, 0, 1) + bytes([255, 0, 0, 0]) + bytes(4)) * vc
    ndata = bytes(ns * vc)
    fdata = pack("<HHH", 0, 1, 2)
    blob = vdata + ndata + fdata
    m += pack("<IIII", 0, vc * NL, ic * NL, len(blob) * NL)
    pre = 8 + (4 if version >= 15 else 0)
    hdr_end = pre + len(head) + len(m)
    fbo = len(vdata) + len(ndata)
    size = hdr_end + len(blob)                  # the smallest LOD is in the always-loaded section...
    for li in range(NL):                        # ...the others streamed after it: LOD2, LOD1, LOD0
        off = hdr_end if li == NL - 1 else size + (NL - 2 - li) * len(blob)
        # (the last float - a per-LOD switch value - is 0 in many game models: the graph's LOD preset decides)
        # stream offsets run through the mesh's LOD data as one piece, smallest LOD first
        cb = (NL - 1 - li) * len(blob)
        m[lod_at + 36 * li:lod_at + 36 * (li + 1)] = pack("<IIIIIIIIf", vc, ic, (cb + fbo) // 2, cb, cb + len(vdata),
                                                          cb + fbo, off, len(blob), 0.0)
    data = blob * NL
    stamp = 0
    for x in mesh_name.encode("utf-8"):         # (a stamp the game's files carry; its meaning is unknown)
        stamp = ((x - 256 if x > 127 else x) ^ stamp) * 0x343FD + 0x269EC3 & 0xFFFFFFFF
    out = b"MMB" + bytes([version]) + pack("<I", size) + (pack("<I", stamp) if version >= 15 else b"")
    return bytes(out + head + m + data)


def _tail_fields(data, sk, mesh):
    """File offsets of a mesh header's 'most influences' word and its four totals words (v12-v17),
    or None."""
    v = sk.version
    if v not in (12, 13, 14, 15, 16, 17) or not mesh.lods:
        return None
    o = mesh.lods[-1].start_offset + 36 + (28 if mesh.lod_info_type == 2 else 0)
    uvc = data[o]; o += 1 + 4 * uvc
    if v in (16, 17):
        cc = data[o]; o += 1 + 4 * cc
        infl = o; o += 4
        c2 = data[o]; o += 1 + 4 * c2
    else:
        infl = o; o += 4
        cc = data[o]; o += 1 + 4 * cc
    o += 4                                      # strides
    return infl, o


def write_stats(path, mesh_index):
    """Updates a mesh header's totals (vertices, indices, LOD data bytes over all LODs) and its most
    bone influences per vertex from what the file holds now."""
    P = _pkg()
    data = bytearray(open(path, "rb").read())
    with contextlib.redirect_stdout(io.StringIO()):
        sk = parse_bytes(data)
        m = sk.meshes[mesh_index]
        f = _tail_fields(data, sk, m)
        if f is None:
            return
        merged = P.get_merged_mmb(path)
        raw = m.extract_mesh_file(merged)
        most = 1
        for l in m.lods:
            if l.vertex_count and m.mesh_bones:
                for iw in l.get_bone_weights(raw):
                    most = max(most, sum(1 for w in iw.values() if w > 0))
        dens = _uv_density(m, raw)
    infl, post = f
    uv_at = m.lods[-1].start_offset + 36 + (28 if m.lod_info_type == 2 else 0)
    for ui, v in enumerate(dens[:data[uv_at]]):
        if v:
            data[uv_at + 1 + 4 * ui:uv_at + 5 + 4 * ui] = pack("<f", v)
    data[infl:infl + 4] = pack("<I", most)
    wide = 1 if any(_index_width(l) == 4 for l in m.lods) else 0     # the game reads index width here
    data[post:post + 16] = pack("<IIII", wide, sum(l.vertex_count for l in m.lods),
                                sum(l.index_count for l in m.lods), sum(l.data_size for l in m.lods))
    with open(path, "wb") as fh:
        fh.write(data)


def write_totals(path, mesh_indices=None):
    """The header's vertex, index and data totals of the given meshes (all when None) set to the sums
    over their LODs, wherever they differ: whatever rewrote the LODs, the totals follow. -> names fixed."""
    data = bytearray(open(path, "rb").read())
    sk = parse_bytes(data)
    fixed = []
    for m in sk.meshes:
        if mesh_indices is not None and m.index not in mesh_indices:
            continue
        f = _tail_fields(data, sk, m)
        if f is None or not m.lods:
            continue
        post = f[1]
        wide, tv, ti, td = unpack("<IIII", data[post:post + 16])
        want = (sum(l.vertex_count for l in m.lods), sum(l.index_count for l in m.lods), sum(l.data_size for l in m.lods))
        if (tv, ti, td) != want:
            data[post:post + 16] = pack("<IIII", wide, *want)
            fixed.append(m.name)
    if fixed:
        with open(path, "wb") as fh:
            fh.write(data)
    return fixed


def _uv_density(m, raw):
    """Per UV set, an estimate of the header's texel-density float: the area-weighted mean over LOD0's
    triangles of sqrt(triangle area / its UV area) (world units per UV unit). On 533 game meshes
    (mmb_scan, Dec 2026) the stored value is never below sqrt(total area / total UV area) and is
    within 6% of this estimate at the median (10th-90th percentile: 1.00x to 1.46x); the game's
    exact formula isn't known. Sets the game leaves at 1.0 (a third of them) are a default."""
    out = []
    l = m.lods[0]
    if not l.vertex_count:
        return out
    P = l.get_vertex_positions(raw)
    T = l.get_triangles(raw)

    def a3(a, b, c):
        u = [b[i] - a[i] for i in range(3)]
        v = [c[i] - a[i] for i in range(3)]
        x = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
        return 0.5 * math.sqrt(x[0] ** 2 + x[1] ** 2 + x[2] ** 2)
    A = [a3(P[a], P[b], P[c]) for a, b, c in T]
    sA = sum(A)
    for ui in range(m.uv_count):
        try:
            UV = l.get_uvs(raw, ui)
            U = [0.5 * abs((UV[b][0] - UV[a][0]) * (UV[c][1] - UV[a][1]) - (UV[c][0] - UV[a][0]) * (UV[b][1] - UV[a][1]))
                 for a, b, c in T]
            w = sum(math.sqrt(x / y) * x for x, y in zip(A, U) if x > 1e-12 and y > 1e-12)
            out.append(w / sA if sA > 0 and w > 0 else 0.0)
        except Exception:                      # noqa: BLE001
            out.append(0.0)
    return out


LOD_RATIOS = (1.0, 0.5, 0.25, 0.12)
LOD_MIN_FACES = 250        # smaller meshes keep the LOD0 geometry at every LOD


def make_lod_object(src_obj, src_data, name, li):
    """An object for a LOD the scene doesn't have: the LOD0 object's geometry (`src_data`, as the
    user has it), reduced with Blender's Decimate for LODs 1+ (to 50%, 25%, 12%) when it has enough
    faces to be worth it. UVs, materials and vertex groups come through. -> the object (temporary)."""
    bpy = _bpy()
    t = src_obj.copy()
    t.data = src_data.copy()
    t.name = name
    if li:
        t["mmb_lod_source"] = 0                # its vertex order attribute counts in LOD0's numbering
    for c in (src_obj.users_collection or [bpy.context.scene.collection]):
        c.objects.link(t)
    ratio = LOD_RATIOS[min(li, len(LOD_RATIOS) - 1)]
    if ratio < 1.0 and len(t.data.polygons) >= LOD_MIN_FACES:
        try:
            for md in list(t.modifiers):
                t.modifiers.remove(md)
            split_uv_seams(t.data)             # so reducing doesn't pull triangles across UV islands
            dec = t.modifiers.new(name="_amt_lod", type='DECIMATE')
            dec.ratio = ratio
            dg = bpy.context.evaluated_depsgraph_get()
            new = bpy.data.meshes.new_from_object(t.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
            old = t.data
            t.modifiers.remove(dec)
            t.data = new
            bpy.data.meshes.remove(old)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] LOD{li} of {src_obj.name} not reduced: {e}")
    return t


def remove_temp(t):
    bpy = _bpy()
    try:
        d = t.data
        bpy.data.objects.remove(t, do_unlink=True)
        if d is not None and d.users == 0:
            bpy.data.meshes.remove(d)
    except ReferenceError:
        pass


def scene_bones(arm):
    """The skeleton from an armature, in game space: [(name, local Matrix, parent index)]. The
    importer builds armatures in the game's space mirrored on X; this mirrors back. With no armature,
    one root bone."""
    from mathutils import Matrix
    if arm is None:
        return [("root", Matrix.Identity(4), 65535)]
    S = Matrix.Scale(-1.0, 4, (1.0, 0.0, 0.0))
    F = _IMPORT_FRAME().inverted() @ arm.matrix_world
    names = [b.name for b in arm.data.bones]
    out = []
    for b in arm.data.bones:
        w = S @ F @ b.matrix_local @ S
        if b.parent is not None:
            pw = S @ F @ b.parent.matrix_local @ S
            loc = pw.inverted() @ w
            par = names.index(b.parent.name)
        else:
            loc, par = w, 65535
        out.append((b.name, loc, par))
    return out


def prepare_without_model(context, folder):
    """No model file loaded: builds a base model from the scene (its armature, or one root bone),
    with its first mesh object as the first mesh, and loads it as the model to export from. The base
    is written to `folder/.amt_base.mmb` (the export reads from it). -> the base's path, or raises
    ValueError."""
    bpy = _bpy()
    P = _pkg()
    objs = sorted((o for o in context.scene.objects if o.type == 'MESH' and not o.get("amt_ignore")
                   and not o.name.endswith(CLOTH_SUFFIXES) and len(o.data.vertices)), key=lambda o: o.name)
    if not objs:
        raise ValueError("the scene has no mesh object to export")
    arms = [o for o in context.scene.objects if o.type == 'ARMATURE']
    arm = next((o.parent for o in objs if o.parent is not None and o.parent.type == 'ARMATURE'), None) \
        or (arms[0] if arms else None)
    bones = scene_bones(arm)
    first = objs[0]
    base_name = mesh_name_for(first.name, [])
    names = [b[0] for b in bones]
    slots = [names.index(vg.name) for vg in first.vertex_groups if vg.name in names][:255] or [0]
    data = build_base(base_name, bones, slots)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, ".amt_base.mmb")
    with open(path, "wb") as fh:
        fh.write(data)
    sk = parse_bytes(data)
    sk.name = (arm.name if arm is not None else base_name)
    P.asset = sk
    context.scene.SWOMT["AssetPath"] = path
    want = f"{base_name}_LOD0"
    if first.name != want:
        if bpy.data.objects.get(want) is not None:
            bpy.data.objects.get(want).name = want + "_old"
        first.name = want
    sk.meshes[0].lods[0].blender_obj_name = first.name
    _pending_created.add(base_name)
    return path


# ---- meshes this tool made: their header bounds and totals are kept up to date ----------------------------
# (only theirs: for the game's own meshes the header values stay as the game wrote them)
CREATED_KEY = "amt_created_meshes"
_pending_created = set()


def mark_created(name):
    _pending_created.add(name)


def _created_store(asset, guess=False):
    """Where the list of meshes this tool made is kept: the model's collection - or, for a model
    whose objects sit straight in the scene with no collection of their own, the scene."""
    c = model_collection(asset, guess=guess)
    if c is not None or asset is None:
        return c
    sc = _bpy().context.scene
    return sc if (guess or sc.get(MODEL_KEY) == asset.name) else None


def created_meshes(asset):
    c = _created_store(asset)
    have = set(c.get(CREATED_KEY, [])) if c is not None else set()
    return have | _pending_created


def finish_created(asset, path):
    """After an export: bounds and totals measured for every mesh this tool made, and the list kept
    on the model's collection."""
    names = created_meshes(asset)
    sk = parse_bytes(open(path, "rb").read())
    for i, m in enumerate(sk.meshes):
        if m.name in names:
            try:
                write_bounds(path, i)
                write_stats(path, i)
            except Exception as e:             # noqa: BLE001
                print(f"[AFoPMT] header values for {m.name}: {e}")
    c = _created_store(asset, guess=bool(names))
    if c is not None:
        if names and (not c.get(MODEL_KEY) or c is _bpy().context.scene):
            c[MODEL_KEY] = asset.name
        c[CREATED_KEY] = sorted(names & {m.name for m in sk.meshes})
    _pending_created.clear()


# ---- meshes whose geometry no longer fits their header bounds ---------------------------------------------
changed_bounds = set()   # names of meshes re-measured in the last export (their graph nodes get the new box)


def refresh_changed(asset, path, mesh_indices):
    """After an export: a game mesh exported this time whose header bounds no longer hold its
    geometry (it was replaced, not just tweaked) gets bounds and totals measured from what was
    written - stale bounds make the game cull or clip it. Meshes whose positions don't read as
    plausible (a decode problem) are left alone. -> [lines]."""
    changed_bounds.clear()
    lines = []
    for i in sorted(mesh_indices):
        try:
            sk, pts = mesh_points(path, i)
        except Exception:                      # noqa: BLE001
            continue
        if not pts or max(abs(c) for p in pts for c in p) > 1000:
            continue
        b = measure_bounds(pts)
        old = read_bounds(path, i)
        size = max(b[3 + k] - b[k] for k in range(3)) or 1.0
        if max(abs(b[k] - old[k]) for k in range(6)) <= 0.01 * size + 1e-3:
            continue
        write_bounds(path, i)
        write_stats(path, i)
        changed_bounds.add(sk.meshes[i].name)
        lines.append(f"'{sk.meshes[i].name}': bounds re-measured (its geometry no longer fit the old ones)")
    return lines


# ---- after an export: the scene shows what the model now holds -------------------------------------------
BACKUP_SUFFIX = " (before export)"


def collect_written(asset_now, only=None):
    """Before the export's temporary split objects are removed: which mesh LODs the scene had objects
    for (they were written), and the material each mesh's faces had. -> [(mesh, lod, material)]."""
    bpy = _bpy()
    out = []
    if asset_now is None:
        return out
    for m in asset_now.meshes:
        if only is not None and m.name not in only:
            continue
        on, slot = mesh_materials.get(m.name, (None, None))
        src = bpy.data.objects.get(on) if on else None
        mat = None
        if src is not None and slot is not None and slot < len(src.material_slots):
            mat = src.material_slots[slot].material
        for li in range(len(m.lods)):
            o = bpy.data.objects.get(f"{m.name}_LOD{li}")
            if o is None or o.type != 'MESH' or o.get("amt_ignore") or o.name in export_skip:
                continue
            if mat is None and len(o.material_slots):
                used = _used_slots(o)
                k = used[0] if used else 0
                mat = o.material_slots[k].material if k < len(o.material_slots) else None
            out.append((m.name, li, mat))
    return out


EMPTY_KEY = "amt_empty_mesh"
PRINT_KEY = "amt_as_imported"      # on an object: what its mesh data and its LOD in the file were at import
export_skip = set()                # object names left out of the export under way (unchanged since import)


def _lod_signature(buf, lod):
    import zlib
    a = lod.data_offset
    return "%d:%d:%d:%08x" % (lod.vertex_count, lod.index_count, lod.data_size,
                              zlib.crc32(bytes(buf[a:a + lod.data_size])) & 0xFFFFFFFF)


def fingerprint(obj):
    """A digest of everything of an object's mesh an export writes: positions, faces and their
    material numbers, UVs, colours, custom normals, weights."""
    import hashlib
    import numpy as np
    me = obj.data
    h = hashlib.sha1()

    def grab(seq, attr, n, dtype):
        a = np.empty(n, dtype)
        if n:
            seq.foreach_get(attr, a)
        h.update(a.tobytes())
    grab(me.vertices, "co", len(me.vertices) * 3, np.float32)
    grab(me.loops, "vertex_index", len(me.loops), np.int32)
    grab(me.polygons, "loop_total", len(me.polygons), np.int32)
    grab(me.polygons, "material_index", len(me.polygons), np.int32)
    for uv in me.uv_layers:
        h.update(uv.name.encode())
        grab(uv.data, "uv", len(uv.data) * 2, np.float32)
    for ca in getattr(me, "color_attributes", []):
        h.update(ca.name.encode())
        try:
            grab(ca.data, "color", len(ca.data) * 4, np.float32)
        except Exception:                      # noqa: BLE001
            pass
    try:
        if getattr(me, "has_custom_normals", False):
            grab(me.corner_normals, "vector", len(me.corner_normals) * 3, np.float32)
    except Exception:                          # noqa: BLE001
        pass
    names = [vg.name for vg in obj.vertex_groups]
    h.update("|".join(names).encode())
    w = []
    for v in me.vertices:
        for g in v.groups:
            if g.weight > 0:
                w.append((v.index, g.group, round(g.weight, 5)))
    h.update(repr(w).encode())
    # an object moved, turned or scaled in Object mode is a changed object (its mesh data isn't)
    try:
        mb = [round(x, 6) for row in obj.matrix_basis for x in row]
        if any(abs(x - y) > 1e-6 for x, y in zip(mb, (1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1))):
            h.update(repr(mb).encode())
    except Exception:                          # noqa: BLE001
        pass
    return h.hexdigest()


def mark_imported(obj, buf, lod):
    """Called when an object is read from the model: notes its mesh data and its LOD's bytes."""
    try:
        obj[PRINT_KEY] = fingerprint(obj) + "/" + _lod_signature(buf, lod)
        if EXPORTED_KEY in obj:
            del obj[EXPORTED_KEY]
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")


EXPORTED_KEY = "amt_as_exported"   # on an object: its mark is from an export (the file's rows are in the export's order, not the object's)


def mark_exported(asset, path, written):
    """After an export: every object that was written whole into one mesh LOD is noted as being what
    the file now holds, so the next export of an untouched scene has nothing to write for it and
    leaves the file byte for byte as it is. (An object with several materials is several meshes: it
    is written again each time.) -> number marked."""
    bpy = _bpy()
    P = _pkg()
    if not written or not os.path.isfile(path):
        return 0
    buf = P.get_merged_mmb(path).getvalue()
    sk = parse_bytes(open(path, "rb").read())
    by = {m.name: m for m in sk.meshes}
    n = 0
    for name, li, _mat in written:
        m = by.get(name)
        o = bpy.data.objects.get(f"{name}_LOD{li}")
        if m is None or o is None or o.type != 'MESH' or li >= len(m.lods) or o.get("amt_ignore") or o.get("amt_split_from"):
            continue
        if len(_used_slots(o)) > 1 or not len(o.data.vertices):
            continue
        try:
            o[PRINT_KEY] = fingerprint(o) + "/" + _lod_signature(buf, m.lods[li])
            o[EXPORTED_KEY] = True
            o[MESH_KEY] = name
            n += 1
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {e}")
    return n


def unchanged_objects(asset, path):
    """Names of the model's LOD objects that are exactly what was read from the model, with the file
    still holding the same bytes for that LOD: an export has nothing to write for them, so they are
    left alone and their meshes stay byte for byte as they are."""
    bpy = _bpy()
    P = _pkg()
    if asset is None or not path or not os.path.isfile(path):
        return set()
    buf = None
    same, seen = set(), 0
    for m in asset.meshes:
        for li, lod in enumerate(m.lods):
            o = bpy.data.objects.get(lod.blender_obj_name or f"{m.name}_LOD{li}")
            if o is None or o.type != 'MESH' or o.get("amt_ignore"):
                continue
            seen += 1
            mark = o.get(PRINT_KEY)
            if not mark or o.get("amt_split_from") or len(_used_slots(o)) > 1:
                continue
            if buf is None:
                buf = P.get_merged_mmb(path).getvalue()
            try:
                if mark == fingerprint(o) + "/" + _lod_signature(buf, lod):
                    same.add(o.name)
            except Exception as e:             # noqa: BLE001
                print(f"[AFoPMT] {e}")
    return same


def empty_if_zeroed(obj, mesh=None):
    """A mesh whose geometry the model holds as nothing (every vertex at the origin: removed from the
    model) comes into the scene as an object with no vertices, named and parented like any other
    mesh: it shows in the outliner, exports as 'still removed', and gets its geometry back the
    moment it is given some. -> True if the object was emptied."""
    try:
        me = obj.data
        faceless = mesh is not None and getattr(mesh, "zeroed_out_in_mmb", False) and not len(me.polygons)
        if not len(me.vertices) or (not faceless and any(abs(c) > 1e-9 for v in me.vertices for c in v.co)):
            return False
        import bmesh
        bm = bmesh.new()
        bm.to_mesh(me)
        bm.free()
        me.update()
        obj[EMPTY_KEY] = True
        return True
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")
        return False


def import_missing_lod0(context):
    """Brings LOD0 of every mesh of the loaded model that has no object in the scene yet into it, so
    the scene shows the whole model (a removed mesh as an empty object). -> number brought in."""
    bpy = _bpy()
    P = _pkg()
    asset = P.asset
    path = context.scene.SWOMT.AssetPath
    if asset is None or not path or not os.path.isfile(path):
        return 0
    merged = None
    armature = None
    arm_new = bpy.data.objects.find(asset.name) == -1
    last, n = None, 0
    for m in asset.meshes:
        if not m.lods or not m.lods[0].vertex_count:
            continue
        if any(bpy.data.objects.get(nm) is not None for nm in (m.lods[0].blender_obj_name, f"{m.name}_LOD0") if nm):
            continue
        if merged is None:
            merged = P.get_merged_mmb(path)
            armature = P.BMI.find_or_create_skeleton(asset)
        with contextlib.redirect_stdout(io.StringIO()):
            obj = P.BMI.import_mesh(merged, skeletal_mesh=asset, mesh=m, lod_index=0)
        P.BMI.parent_obj_to_armature(obj, armature, m)
        last = obj
        n += 1
    if arm_new and last is not None:
        P.BMI.rotate_model(last, armature)
    return n


def refresh_scene(context, written):
    """Replaces the scene's objects for the written mesh LODs with what the exported model now holds,
    read back from the file - triangles, split UV seams, one object per material/mesh - each with its
    material. The objects as they were before are kept, hidden and left out of exports, in a
    '<model> (before export)' collection (only the last export's). -> [lines]."""
    bpy = _bpy()
    P = _pkg()
    asset = P.asset
    path = context.scene.SWOMT.AssetPath
    if asset is None or not written or not path or not os.path.isfile(path):
        return []
    by_name = {m.name: m for m in asset.meshes}
    # the backup collection: emptied, then this export's originals go in
    bname = asset.name + BACKUP_SUFFIX
    back = bpy.data.collections.get(bname)
    if back is None:
        back = bpy.data.collections.new(bname)
        context.scene.collection.children.link(back)
    for o in list(back.objects):
        d = o.data
        bpy.data.objects.remove(o, do_unlink=True)
        if d is not None and getattr(d, "users", 1) == 0 and isinstance(d, bpy.types.Mesh):
            bpy.data.meshes.remove(d)
    try:
        lc = context.view_layer.layer_collection.children.get(bname)
        if lc is not None:
            lc.exclude = True
    except Exception:                          # noqa: BLE001
        pass
    merged = P.get_merged_mmb(path)
    arm_new = bpy.data.objects.find(asset.name) == -1
    armature = P.BMI.find_or_create_skeleton(asset)
    done = 0
    last = None
    for name, li, mat in written:
        m = by_name.get(name)
        if m is None or li >= len(m.lods) or m.zeroed_out_in_mmb:
            continue
        old = bpy.data.objects.get(f"{name}_LOD{li}")
        if old is not None:
            old.name = f"{name}_LOD{li}{BACKUP_SUFFIX}"
            old["amt_ignore"] = True
            for c in list(old.users_collection):
                c.objects.unlink(old)
            back.objects.link(old)
        with contextlib.redirect_stdout(io.StringIO()):
            obj = P.BMI.import_mesh(merged, skeletal_mesh=asset, mesh=m, lod_index=li)
        P.BMI.parent_obj_to_armature(obj, armature, m)
        if mat is not None:
            obj.data.materials.append(mat)
        last = obj
        done += 1
    if arm_new and last is not None:
        P.BMI.rotate_model(last, armature)
    more = 0
    try:                                       # the rest of the model: every mesh shows, LOD0
        more = import_missing_lod0(context)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")
    return [f"the scene now shows the exported model ({done} object(s) read back"
            + (f", {more} other mesh(es) brought in" if more else "")
            + f"; the objects as they were are in '{bname}', hidden)"] if (done or more) else []


SPLIT_KEY = "amt_split_parts"


def _split_parts(asset):
    c = model_collection(asset)
    return [tuple(x.split("|", 1)) for x in (c.get(SPLIT_KEY, []) if c is not None else []) if "|" in x]


def _remember_split_part(asset, mesh, base):
    c = model_collection(asset)
    if c is None:
        return
    have = [x for x in c.get(SPLIT_KEY, []) if not x.startswith(mesh + "|")]
    c[SPLIT_KEY] = have + [f"{mesh}|{base}"]


def _dims(points):
    lo = [min(p[i] for p in points) for i in range(3)]
    hi = [max(p[i] for p in points) for i in range(3)]
    return [hi[i] - lo[i] for i in range(3)], [abs((hi[i] + lo[i]) / 2) for i in range(3)]


# How far another LOD's size or centre may be from LOD0's (as a share of LOD0's largest dimension)
# before it is taken for a different model left behind by an old export. The game's own LODs differ
# from LOD0 by up to 0.71 on the sample models (parts dropped at a distance; 6 of 45 meshes are past
# 0.15, the old limit, which had their LODs thrown away on any small edit), so only a gross mismatch
# counts.
STALE_LOD = 1.0


def stale_lod_meshes(asset, path):
    """Meshes with a LOD0 object in the scene (already in export space) and other LODs that aren't in
    the scene and whose geometry in the file doesn't match that object's extents (size or centre off
    by more than its whole size, STALE_LOD): those LODs still hold another model. -> {mesh index}."""
    bpy = _bpy()
    P = _pkg()
    out = set()
    merged = None
    for m in asset.meshes:
        if len(m.lods) < 2 or m.zeroed_out_in_session or m.zeroed_out_in_mmb or m.name.endswith(CLOTH_SUFFIXES):
            continue
        o0 = bpy.data.objects.get(m.lods[0].blender_obj_name or f"{m.name}_LOD0")
        if o0 is None or o0.type != 'MESH' or not len(o0.data.vertices):
            continue
        if o0.name in export_skip:             # exactly what the file holds: its LODs are the file's own
            continue
        missing = [li for li in range(1, len(m.lods))
                   if bpy.data.objects.get(m.lods[li].blender_obj_name or f"{m.name}_LOD{li}") is None]
        if not missing:
            continue
        d0, c0 = _dims([tuple(v.co) for v in o0.data.vertices])
        size = max(d0) or 1.0
        with contextlib.redirect_stdout(io.StringIO()):
            if merged is None:
                merged = P.get_merged_mmb(path)
            raw = m.extract_mesh_file(merged)
            for li in missing:
                l = m.lods[li]
                if not l.vertex_count:
                    continue
                pts = l.get_vertex_positions(raw)
                if not pts or max(abs(c) for p in pts for c in p) > 1000:
                    continue
                d, c = _dims(pts)
                if max(abs(d[i] - d0[i]) for i in range(3)) > STALE_LOD * size or max(abs(c[i] - c0[i]) for i in range(3)) > STALE_LOD * size:
                    out.add(m.index)
                    break
    return out


# ---- the second per-LOD GPU blocks (lod_info_type 2) ---------------------------------------------------------
# A type-2 mesh carries, per LOD, a second copy of its geometry cut into clusters (cluster records,
# re-ordered vertices, 10-bit packed triangles), stored after all the ordinary LOD data. Nothing here
# can rebuild those clusters (their records aren't decoded), so after a mesh's geometry is written
# they still describe the OLD geometry - the game then draws or culls with clusters that don't match.
# The game's files also have plain meshes (type 0: the ordinary LOD buffers only) next to type-2 ones
# in the same model (the head's eyeEdge), so a changed mesh is made a plain one.
def _sec_blocks(data, sk):
    out = []
    for m in sk.meshes:
        if m.lod_info_type != 2:
            continue
        for l in m.lods:
            a, n = unpack("<II", data[l.start_offset + 56:l.start_offset + 64])
            if n:
                out.append((a, n, m.index, l.index))
    return sorted(out)


def make_faceless(path, mesh_indices):
    """A removed mesh draws nothing: every LOD's index count is set to 0 (the index bytes stay where
    they are, unused) and the header totals follow. Its vertices are at the origin already; without
    faces the game has nothing to rasterise or cull. -> names of the meshes changed."""
    data = bytearray(open(path, "rb").read())
    sk = parse_bytes(data)
    done = []
    for mi in sorted(set(mesh_indices)):
        if not 0 <= mi < len(sk.meshes):
            continue
        m = sk.meshes[mi]
        fo = 4 if sk.version == 11 else 0
        if not any(l.index_count for l in m.lods):
            continue
        try:                                   # (only while its geometry is still nothing)
            if any(abs(c) > 1e-9 for q in mesh_points(path, mi)[1] for c in q):
                continue
        except Exception:                      # noqa: BLE001
            continue
        for l in m.lods:
            data[l.start_offset + fo + 4:l.start_offset + fo + 8] = pack("<I", 0)
        f = _tail_fields(data, sk, m)
        if f is not None:
            post = f[1]
            wide, tv, _ti, td = unpack("<IIII", data[post:post + 16])
            data[post:post + 16] = pack("<IIII", wide, tv, 0, td)
        done.append(m.name)
    if done:
        chk = parse_bytes(data)
        if any(l.index_count for mi in mesh_indices if 0 <= mi < len(chk.meshes) for l in chk.meshes[mi].lods):
            raise ValueError("face removal didn't read back")
        with open(path, "wb") as fh:
            fh.write(data)
    return done


def _index_width(l):
    """Bytes per index of a LOD's triangles: 4, 2, or None when it has none."""
    fb, sa = l.face_block_offset, l.size_a
    if not l.index_count or not fb:
        return None
    if sa * 4 == fb and sa * 2 != fb:
        return 4
    return 2


PAD = b"\xfa\x7f"                               # what the game fills LOD data gaps with (u16 0x7FFA)


def lod_layout_problems(data, sk=None):
    """How each LOD's data must sit in its mesh's buffer (the LOD records' three offsets A, B, C run
    on through the mesh's LODs, smallest LOD first): the first stream starts at a multiple of its
    stride, the second stream at a multiple of its stride, the indices at a multiple of their width,
    and the LOD ends where the next one's first stream can start - the game addresses each stream
    by element number (offset / stride; the record even stores C / width), so a stream that starts
    between elements is read from the wrong place. Gaps are filled with 0x7FFA. (Holds for every
    LOD of the game models checked, with the smallest gaps that do it.) -> [(mesh, lod, what)]."""
    sk = sk or parse_bytes(data)
    out = []
    for m in sk.meshes:
        vs, ns = m.vertex_stride, m.normals_stride
        for l in m.lods:
            if not l.data_size:
                continue
            w = _index_width(l) or 2
            if vs and l.vertex_data_offset_a % vs:
                out.append((m.name, l.index, "first stream"))
            if ns and l.vertex_data_offset_b % ns:
                out.append((m.name, l.index, "second stream"))
            if l.face_block_offset % w:
                out.append((m.name, l.index, "indices"))
            if vs and (l.vertex_data_offset_a + l.data_size) % vs:
                out.append((m.name, l.index, "end"))
    return out


def fix_index_width(path, force=()):
    """One index width per mesh, and every LOD's data laid out as the game lays it out.

    Width: the game reads a mesh's index width from a flag in its header (the word before the vertex
    total; 0 with 16-bit LODs and 1 with 32-bit ones on all 93,358 game meshes, never mixed), so a
    mesh whose LOD0 went past 65,535 vertices while its smaller LODs stayed 16-bit has every LOD
    widened to 32-bit and the flag set. `force`: mesh indices to widen regardless.
    Layout: see lod_layout_problems(); a mesh that breaks it is re-laid.
    -> [names of the meshes rewritten]."""
    data = bytearray(open(path, "rb").read())
    sk = parse_bytes(data)
    widen = {}
    for m in sk.meshes:
        w = {l.index: _index_width(l) for l in m.lods}
        if (4 in w.values() or m.index in set(force)) and 2 in w.values():
            widen[m.index] = {li for li, x in w.items() if x == 2}
    bad = {n for n, _l, _w in lod_layout_problems(data, sk)}
    todo = set(widen) | {m.index for m in sk.meshes if m.name in bad}
    flag_on = {}
    for m in sk.meshes:
        f = _tail_fields(data, sk, m)
        if f and (m.index in widen or any(_index_width(l) == 4 for l in m.lods)):
            flag_on[m.index] = f[1]
    if not todo:
        changed = False
        for mi, post in flag_on.items():
            if unpack("<I", data[post:post + 4])[0] != 1:
                data[post:post + 4] = pack("<I", 1)
                changed = True
        if changed:
            with open(path, "wb") as fh:
                fh.write(data)
        return []
    size = unpack("<I", data[4:8])[0]
    blocks = sorted((l.data_offset, l.data_size, m.index, l.index)
                    for m in sk.meshes for l in m.lods if l.data_size > 0)
    start = blocks[0][0]
    at = start
    for a, n, _mi, _li in blocks:
        if a != at:
            raise ValueError("LOD data doesn't run on end to end; left as it was")
        at += n
    end = at

    def fill(n):
        return (PAD * (n // 2 + 1))[:n]
    new_block, rec = {}, {}
    for m in sk.meshes:
        if m.index not in todo:
            continue
        vs, ns = m.vertex_stride, m.normals_stride
        ext = 0
        for l in reversed(m.lods):                           # smallest LOD first
            if not l.data_size:
                continue
            blk = bytes(data[l.data_offset:l.data_offset + l.data_size])
            w = _index_width(l) or 2
            vc, ic = l.vertex_count, l.index_count
            b_ = l.vertex_data_offset_b - l.vertex_data_offset_a
            c_ = l.face_block_offset - l.vertex_data_offset_a
            s0, s1, idx = blk[:vc * vs], blk[b_:b_ + vc * ns], blk[c_:c_ + ic * w]
            if len(s0) != vc * vs or len(s1) != vc * ns or len(idx) != ic * w:
                raise ValueError("a LOD's data is shorter than its counts; left as it was")
            if m.index in widen and l.index in widen[m.index]:
                idx = pack("<%dI" % ic, *unpack("<%dH" % ic, idx))
                w = 4
            body = bytearray(fill((-ext) % vs) if vs else b"")   # (only if the LOD before left it off)
            lead = len(body)
            body += s0
            if ns:
                body += fill((-(ext + len(body))) % ns)
            nb = len(body)
            body += s1
            body += fill((-(ext + len(body))) % w)
            nc = len(body)
            body += idx
            if vs:
                body += fill((-(ext + len(body))) % vs)
            if lead:
                raise ValueError("a LOD can't start on a vertex; left as it was")
            new_block[(m.index, l.index)] = bytes(body)
            rec[(m.index, l.index)] = ((ext + nc) // w, ext, ext + nb, ext + nc, len(body))
            ext += len(body)
    out = bytearray(data[:start])
    new_off, grow_hdr = {}, 0
    for a, n, mi, li in blocks:
        blk = new_block.get((mi, li), bytes(data[a:a + n]))
        if a < size:
            grow_hdr += len(blk) - n
        new_off[(mi, li)] = len(out)
        out += blk
    grow = len(out) - end
    out += data[end:]
    out[4:8] = pack("<I", size + grow_hdr)
    for m in sk.meshes:
        for l in m.lods:
            p = l.start_offset
            k = (m.index, l.index)
            if k in new_off:
                out[p + 24:p + 28] = pack("<I", new_off[k])
            if k in rec:
                out[p + 8:p + 24] = pack("<4I", *rec[k][:4])
                out[p + 28:p + 32] = pack("<I", rec[k][4])
            if m.lod_info_type == 2:
                f5 = unpack("<I", out[p + 56:p + 60])[0]
                if f5:
                    out[p + 56:p + 60] = pack("<I", f5 + grow)
    check = parse_bytes(out)
    for m in check.meshes:
        post = _tail_fields(out, check, m)
        if m.index in todo and post:
            wide = 1 if any(_index_width(l) == 4 for l in m.lods) else 0
            out[post[1]:post[1] + 16] = pack("<IIII", wide, sum(l.vertex_count for l in m.lods),
                                             sum(l.index_count for l in m.lods), sum(l.data_size for l in m.lods))
        elif m.index in flag_on:
            out[flag_on[m.index]:flag_on[m.index] + 4] = pack("<I", 1)
    left = [x for x in lod_layout_problems(out, check) if x[0] in {sk.meshes[i].name for i in todo}]
    if left or any(_index_width(l) == 2 for m in check.meshes if m.index in widen for l in m.lods):
        raise ValueError("re-laying the LOD data didn't take (%s): file left as it was" % (left[:2],))
    with open(path, "wb") as fh:
        fh.write(out)
    return [sk.meshes[mi].name for mi in sorted(todo)]


def lod_raw(data, m, l):
    """A LOD as the file stores it -> (positions (n, 3) numpy, triangles (t, 3) numpy, first-stream
    bytes, second-stream bytes)."""
    import numpy as np
    vs, ns, vc, ic = m.vertex_stride, m.normals_stride, l.vertex_count, l.index_count
    base = l.data_offset
    s0 = bytes(data[base:base + vc * vs])
    b1 = base + (l.vertex_data_offset_b - l.vertex_data_offset_a)
    s1 = bytes(data[b1:b1 + vc * ns])
    bi = base + (l.face_block_offset - l.vertex_data_offset_a)
    w = _index_width(l) or 2
    if len(s0) != vc * vs or len(s1) != vc * ns or bi + ic * w > len(data):
        raise ValueError("LOD data runs past the end of the file")
    if m.position_type == 1:                     # three floats
        P = np.frombuffer(s0, np.uint8).reshape(vc, vs)[:, :12].copy().view("<f4").reshape(vc, 3).astype(np.float64)
    else:                                        # int16 x, y, z and the scale they share
        a = np.frombuffer(s0, np.uint8).reshape(vc, vs)[:, :8].copy().view("<i2").reshape(vc, 4).astype(np.float64)
        P = a[:, :3] / 32767.0 * a[:, 3:4]
    T = np.frombuffer(bytes(data[bi:bi + ic * w]), "<u4" if w == 4 else "<u2").astype(np.int64)
    T = T[:len(T) // 3 * 3].reshape(-1, 3)
    if len(T) and T.max() >= vc:
        raise ValueError("a triangle points past the LOD's vertices")
    return P, T, s0, s1


def rebuild_cluster_data(path, mesh_indices=None):
    """Rebuilds the cluster data (see meshlet.py) of type-2 meshes from the LOD data now in the file,
    so the game draws - and skins - what was exported. `mesh_indices`: which meshes (None = every
    type-2 mesh); the others' sections are kept as they are and only moved. When the file's sections
    don't tile the end of the file (offsets out of step), every type-2 mesh is rebuilt. Each rebuilt
    section is read back and compared with the LOD before anything is written. Meshes with an
    empty LOD are made plain instead (the game has no clustered mesh with one). -> (rebuilt mesh names, plain mesh names)."""
    import numpy as np
    from . import meshlet as ML
    P_ = _pkg()
    data = bytearray(open(path, "rb").read())
    sk = parse_bytes(data)
    t2 = [m for m in sk.meshes if m.lod_info_type == 2 and m.lods]
    if not t2:
        return [], []
    prim_end = max(l.data_offset + l.data_size for m in sk.meshes for l in m.lods)
    blocks = _sec_blocks(data, sk)
    pos, tiles = prim_end, True
    for a, n, _mi, _li in blocks:
        if a != pos:
            tiles = False
            break
        pos = a + n
    tiles = tiles and (pos == len(data) or not blocks)
    asked = set(mesh_indices or ())
    for m in t2:                                 # sections that no longer count the LOD's triangles
        for l in m.lods:
            f = unpack("<7I", data[l.start_offset + 36:l.start_offset + 64])
            if (f[6] - (f[4] - f[0])) // 4 != l.index_count // 3 or (f[6] and not l.vertex_count):
                asked.add(m.index)
    want = t2 if (mesh_indices is None or not tiles) else [m for m in t2 if m.index in asked]
    if not want:
        return [], []
    # (the game has no clustered mesh with an empty LOD: 0 of 28,000 - such a mesh is made plain)
    can = [m for m in want if m.position_type in (0, 1) and sk.version >= 15
           and all(l.vertex_count and l.index_count for l in m.lods)]
    cannot = [m for m in want if m not in can]
    can_set, cannot_set = {m.index for m in can}, {m.index for m in cannot}
    old = {(mi, li): (a, n) for a, n, mi, li in blocks}
    built = {}
    with contextlib.redirect_stdout(io.StringIO()):
        merged = P_.get_merged_mmb(path) if can else None
        for m in can:
            raw = m.extract_mesh_file(merged) if m.mesh_bones else None
            base = 0
            for l in reversed(m.lods):                       # smallest LOD first, as the bases run
                if not l.vertex_count or not l.index_count:
                    built[(m.index, l.index)] = (None, 0)
                    continue
                Pn, T, s0, s1 = lod_raw(data, m, l)
                bone = None
                if raw is not None:
                    bone = np.full(l.vertex_count, -1, np.int64)
                    for vi, iw in enumerate(l.get_bone_weights(raw)):
                        if iw:
                            bone[vi] = max(iw, key=iw.get)
                enc = ML.encode_section(Pn, T, s0, m.vertex_stride, s1, m.normals_stride,
                                        pos_size=12 if m.position_type == 1 else 8, vertex_bone=bone)
                ML.check_section(enc, Pn, T, max(float(np.abs(Pn).max()), 1e-6) * 2e-4)
                built[(m.index, l.index)] = (enc, base)
                base += len(enc["section"])
    keys = [(m.index, l.index) for m in t2 for l in m.lods]
    keys.sort(key=lambda k: (old[k][0] if (tiles and k in old) else 1 << 62, k[0], -k[1]))
    region = bytearray()
    lods = {(m.index, l.index): l for m in t2 for l in m.lods}
    for k in keys:
        dp = lods[k].start_offset + 36
        if k[0] in can_set:
            enc, base = built[k]
            if enc is None:
                data[dp:dp + 28] = ML.EMPTY_DESCRIPTOR
            else:
                data[dp:dp + 28] = ML.descriptor(enc, prim_end + len(region), base)
                region += enc["section"]
        elif k[0] in cannot_set or not tiles:
            data[dp:dp + 28] = ML.EMPTY_DESCRIPTOR
        elif k in old:
            a, n = old[k]
            data[dp + 20:dp + 24] = pack("<I", prim_end + len(region))
            region += data[a:a + n]
    out = data[:prim_end] + region
    check = parse_bytes(out)
    if [(m.name, [(l.vertex_count, l.data_size) for l in m.lods]) for m in check.meshes] != \
            [(m.name, [(l.vertex_count, l.data_size) for l in m.lods]) for m in sk.meshes]:
        raise ValueError("the rebuilt file didn't read back the same: file left as it was")
    at = prim_end
    for a, n, _mi, _li in _sec_blocks(out, check):
        if a != at:
            raise ValueError("the rebuilt cluster sections don't tile: file left as it was")
        at += n
    if at != len(out):
        raise ValueError("the rebuilt cluster sections don't end the file: file left as it was")
    with open(path, "wb") as fh:
        fh.write(out)
    plain = drop_cluster_data(path, cannot_set) if cannot_set else []
    return [m.name for m in can], plain


def drop_cluster_data(path, mesh_indices=None):
    """Makes type-2 meshes plain (type 0): their 28 extra bytes per LOD record and their cluster
    blocks are removed, every offset after a removal moved. `mesh_indices`: which meshes (None =
    all). When the file's cluster blocks don't tile the end of the file (their offsets are out of
    step), every type-2 mesh is made plain and the whole cluster section dropped - nothing in it
    can be trusted. -> [names of the meshes made plain]."""
    data = bytearray(open(path, "rb").read())
    sk = parse_bytes(data)
    t2 = [m for m in sk.meshes if m.lod_info_type == 2 and m.lods]
    if not t2:
        return []
    size = unpack("<I", data[4:8])[0]
    prim_end = max(l.data_offset + l.data_size for m in sk.meshes for l in m.lods)
    blocks = _sec_blocks(data, sk)
    pos, tiles = prim_end, True
    for a, n, _mi, _li in blocks:
        if a != pos:
            tiles = False
            break
        pos = a + n
    tiles = tiles and (pos == len(data) or not blocks)
    targets = t2 if (mesh_indices is None or not tiles) else [m for m in t2 if m.index in set(mesh_indices)]
    if not targets:
        return []
    tset = {m.index for m in targets}
    cuts = []
    for m in targets:
        for l in m.lods:
            cuts.append((l.start_offset + 36, 28))
    if tiles:
        cuts += [(a, n) for a, n, mi, _li in blocks if mi in tset]
    else:
        cuts.append((prim_end, len(data) - prim_end))
    cuts.sort()

    def moved(o):
        return o - sum(n for a, n in cuts if a < o)

    hdr_cut = sum(n for a, n in cuts if a < size)
    data[4:8] = pack("<I", size - hdr_cut)
    for m in sk.meshes:
        for l in m.lods:
            fp = l.start_offset + 24
            data[fp:fp + 4] = pack("<I", moved(unpack("<I", data[fp:fp + 4])[0]))
            if m.lod_info_type == 2 and m.index not in tset:
                sp = l.start_offset + 56
                a = unpack("<I", data[sp:sp + 4])[0]
                if a:
                    data[sp:sp + 4] = pack("<I", moved(a))
    for m in targets:
        data[m.lods[0].start_offset - 6] = 0
    out = bytearray()
    at = 0
    for a, n in cuts:
        out += data[at:a]
        at = a + n
    out += data[at:]
    check = parse_bytes(out)                    # must still read, with the same meshes and LOD sizes
    if [(m.name, [(l.vertex_count, l.data_size) for l in m.lods]) for m in check.meshes] != \
            [(m.name, [(l.vertex_count, l.data_size) for l in m.lods]) for m in sk.meshes]:
        raise ValueError("making the meshes plain didn't read back the same: file left as it was")
    with open(path, "wb") as fh:
        fh.write(out)
    return [m.name for m in targets]


# ---- the skeleton follows the scene's armature -------------------------------------------------------------
# Blender's bones don't hold everything a model's bones do (no scale, their own roll rule), so an
# armature can't simply be written out as the skeleton: untouched bones would come out changed. So
# each bone's Blender matrix is noted when the armature is built from a model (BONES_KEY), and on
# export a bone is rewritten only if it has moved since - by how it moved, applied to what the file
# holds. Bones added to the armature are added, bones deleted from it are removed.
BONES_KEY = "amt_bones_as_imported"
last_removed_bones = []     # bones the last export took out of the model (the graph may name them)
last_skeleton_change = []   # what the last export changed in the skeleton (lines), [] when nothing


def record_bones(arm):
    try:
        arm[BONES_KEY] = {b.name: [float(x) for row in b.matrix_local for x in row] for b in arm.data.bones}
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")


def _bone_table(data):
    """-> (offset of the bone count, offset after the last bone, [(name, raw 64 bytes, parent)])."""
    pos = 8 + (4 if data[3] >= 15 else 0)
    start = pos
    n = unpack("<I", data[pos:pos + 4])[0]
    pos += 4
    out = []
    for _ in range(n):
        nl = unpack("<H", data[pos:pos + 2])[0]
        name = bytes(data[pos + 2:pos + 2 + nl]).decode("ascii", "replace").rstrip("\x00")
        pos += 2 + nl
        out.append((name, bytes(data[pos:pos + 64]), unpack("<H", data[pos + 64:pos + 66])[0]))
        pos += 66
    return start, pos, out


def _m_from16(raw):
    from mathutils import Matrix
    v = unpack("<16f", raw)
    return Matrix([[v[c * 4 + r] for c in range(4)] for r in range(4)])


def sync_skeleton(asset, path):
    """Makes the model file's skeleton the scene armature's: bones added to the armature are added,
    bones deleted from it removed, moved or reparented bones rewritten (see above), and every mesh's
    bone slots follow (index, and the bind matrix of a bone that moved, so the mesh stays where it
    is). Written to `path` in place; the loaded model is brought up to date. -> [lines]."""
    from mathutils import Matrix
    del last_removed_bones[:]
    del last_skeleton_change[:]
    arm = export_armature(asset)
    if arm is None or arm.type != 'ARMATURE' or not len(arm.data.bones) or not os.path.isfile(path):
        return []
    data = open(path, "rb").read()
    version = data[3]
    start, end, table = _bone_table(data)
    old_names = [t[0] for t in table]
    if len(set(old_names)) != len(old_names) or not old_names:
        return []
    oi = {n: i for i, n in enumerate(old_names)}
    sb = {b.name: b for b in arm.data.bones}
    if len(sb) != len(arm.data.bones):
        return []
    rec = arm.get(BONES_KEY)
    rec = {k: list(v) for k, v in rec.items()} if rec is not None else {}
    S = Matrix.Scale(-1.0, 4, (1.0, 0.0, 0.0))
    lines = []

    old_local = [_m_from16(t[1]) for t in table]
    old_world = {}

    def ow(i):
        if i not in old_world:
            p = table[i][2]
            old_world[i] = old_local[i] if p == 65535 or p >= len(table) or p == i else ow(p) @ old_local[i]
        return old_world[i]
    for i in range(len(table)):
        ow(i)

    removed = [n for n in old_names if n not in sb]
    # a removed bone a mesh still has a slot for: the slot goes to the nearest bone above it that is
    # kept and has no slot in that mesh yet; where there is none, the bone stays
    sk = parse_bytes(data)
    slot_to = {}                               # (mesh index, old skeleton index) -> kept bone name

    def slots_of(m, buf):
        return [unpack("<H", buf[o:o + 2])[0] for o in m.mesh_bone_file_offsets]
    keep_anyway = set()
    if removed:
        gone = set(removed)
        for mi, m in enumerate(sk.meshes):
            have = slots_of(m, data)
            taken = {old_names[s] for s in have if s < len(old_names) and old_names[s] not in gone}
            for s in have:
                if s >= len(old_names) or old_names[s] not in gone:
                    continue
                p, target = table[s][2], None
                seen = set()
                while p != 65535 and p < len(table) and p not in seen:
                    seen.add(p)
                    if old_names[p] not in gone and old_names[p] not in taken:
                        target = old_names[p]
                        break
                    p = table[p][2]
                if target is None:
                    keep_anyway.add(old_names[s])
                else:
                    taken.add(target)
                    slot_to[(mi, s)] = target
        if keep_anyway:
            # (a kept bone's parents are kept too)
            for n in list(keep_anyway):
                p = table[oi[n]][2]
                while p != 65535 and p < len(table) and old_names[p] in gone and old_names[p] not in keep_anyway:
                    keep_anyway.add(old_names[p])
                    p = table[p][2]
            slot_to = {k: v for k, v in slot_to.items()}
            lines.append("bone(s) deleted from the armature but kept in the model, because a mesh is still "
                         "skinned to them and has no free bone above to take their place: "
                         + ", ".join(sorted(keep_anyway)[:6]) + (" ..." if len(keep_anyway) > 6 else ""))
    removed = [n for n in removed if n not in keep_anyway]
    gone = set(removed)

    kept = [n for n in old_names if n not in gone]
    depth = {}

    def dp(b):
        if b.name not in depth:
            depth[b.name] = 0 if b.parent is None else dp(b.parent) + 1
        return depth[b.name]
    added = sorted((b.name for b in arm.data.bones if b.name not in oi), key=lambda n: dp(sb[n]))
    new_names = kept + added
    ni = {n: i for i, n in enumerate(new_names)}

    def parent_name(n):
        if n in oi:                            # (under a bone kept though deleted: it stays there)
            op = table[oi[n]][2]
            if op != 65535 and op < len(table) and old_names[op] in keep_anyway:
                return old_names[op]
        if n in sb:
            return sb[n].parent.name if sb[n].parent is not None else None
        p = table[oi[n]][2]                    # (a bone kept though deleted: its parent in the file)
        return old_names[p] if p != 65535 and p < len(table) else None

    def close(a, b):
        return max(abs(a[r][c] - b[r][c]) for r in range(4) for c in range(4)) < 1e-6
    new_world, moved = {}, set()

    def nw(n):
        if n in new_world:
            return new_world[n]
        if n in oi:
            w = old_world[oi[n]]
            if n in sb and n in rec and len(rec[n]) == 16:
                bi = Matrix([rec[n][r * 4:r * 4 + 4] for r in range(4)])
                bn = sb[n].matrix_local
                if not close(bi, bn):
                    try:
                        w = (S @ (bn @ bi.inverted()) @ S) @ w
                        moved.add(n)
                    except ValueError:
                        pass
        else:
            w = S @ sb[n].matrix_local @ S
        new_world[n] = w
        return w
    for n in new_names:
        nw(n)
    reparented = set()
    blob = bytearray(pack("<I", len(new_names)))
    for n in new_names:
        pn = parent_name(n)
        if pn is not None and pn not in ni:    # (its parent was removed: the nearest kept bone above)
            p = table[oi[pn]][2] if pn in oi else 65535
            pn = None
            while p != 65535 and p < len(table):
                if old_names[p] in ni:
                    pn = old_names[p]
                    break
                p = table[p][2]
        raw = None
        if n in oi:
            op = table[oi[n]][2]
            opn = old_names[op] if op != 65535 and op < len(table) else None
            if opn != pn:
                reparented.add(n)
            elif n not in moved and (pn is None or pn not in moved):
                raw = table[oi[n]][1]
        if raw is None:
            loc = nw(n) if pn is None else nw(pn).inverted() @ nw(n)
            raw = _mat16(loc)
        nb = n.encode("ascii", "replace")
        blob += pack("<H", len(nb)) + nb + raw + pack("<H", ni[pn] if pn is not None else 65535)
    if not (removed or added or moved or reparented):
        return lines

    nd = len(blob) - (end - start)
    out = bytearray(data[:start] + bytes(blob) + data[end:])
    out[4:8] = pack("<I", unpack("<I", data[4:8])[0] + nd)
    for mm in sk.meshes:
        for l in mm.lods:
            fp = l.data_offset_file_pos
            out[fp + nd:fp + nd + 4] = pack("<I", unpack("<I", data[fp:fp + 4])[0] + nd)
            if mm.lod_info_type == 2:
                a = unpack("<I", data[fp + 32:fp + 36])[0]
                if a:
                    out[fp + nd + 32:fp + nd + 36] = pack("<I", a + nd)
    # the meshes' bone slots
    rebound = 0
    for mi, m in enumerate(sk.meshes):
        for o in m.mesh_bone_file_offsets:
            s = unpack("<H", data[o:o + 2])[0]
            if s >= len(old_names):
                continue
            was = old_names[s]
            now = slot_to.get((mi, s), was) if was in gone else was
            if now not in ni:
                continue
            out[o + nd:o + nd + 2] = pack("<H", ni[now])
            if now != was or now in moved:
                try:
                    inv = nw(now).inverted() @ old_world[s] @ _m_from16(data[o - 64:o])
                    out[o + nd - 64:o + nd] = _mat16(inv)
                    rebound += 1
                except ValueError:
                    pass
    # (the number after a mesh's slots is one of its slots, not a bone of the skeleton - on the sample
    # models it is past the skeleton's sense but always within the slots - and slots keep their places)
    sk2 = parse_bytes(bytes(out))              # (must still read, with the same meshes)
    if [m.name for m in sk2.meshes] != [m.name for m in sk.meshes] or [b.name for b in sk2.bones] != new_names:
        raise ValueError("the rewritten skeleton didn't read back as written; nothing was changed")
    with open(path, "wb") as f:
        f.write(out)
    # the loaded model: bones, and everything that says where something is in the file
    asset.bones = sk2.bones
    asset.bone_count = len(sk2.bones)
    for k, v in sk2.__dict__.items():
        if isinstance(v, int) and not isinstance(v, bool) and ("offset" in k or k == "size"):
            setattr(asset, k, v)
    for m, m2 in zip(asset.meshes, sk2.meshes):
        for k, v in m2.__dict__.items():
            if "offset" in k or k in ("mesh_bones",):
                setattr(m, k, v)
        for l, l2 in zip(m.lods, m2.lods):
            for k, v in l2.__dict__.items():
                if isinstance(v, int) and not isinstance(v, bool) and ("offset" in k or k.endswith("_pos")):
                    setattr(l, k, v)
    record_bones(arm)
    bits = []
    if added:
        bits.append(f"{len(added)} added ({', '.join(added[:4])}{' ...' if len(added) > 4 else ''})")
    if removed:
        bits.append(f"{len(removed)} removed ({', '.join(removed[:4])}{' ...' if len(removed) > 4 else ''})")
    if moved:
        bits.append(f"{len(moved)} moved")
    if reparented:
        bits.append(f"{len(reparented)} given another parent")
    lines.append("skeleton follows the armature: " + ", ".join(bits)
                 + (f"; {rebound} mesh bone slot(s) re-bound" if rebound else ""))
    last_removed_bones.extend(removed)
    last_skeleton_change.extend(bits)
    return lines


# ---- meshes whose objects are gone from the scene are gone from the model -----------------------------------
def drop_meshes_bytes(data, indices):
    """.mmb bytes without the meshes `indices`: their headers, and their LOD and cluster blocks where no
    other mesh's data lies in them. Everything after moves up; the other meshes are untouched."""
    data = bytes(data)
    sk = parse_bytes(data)
    indices = sorted(set(i for i in indices if 0 <= i < len(sk.meshes)))
    if not indices:
        return data
    if len(indices) >= len(sk.meshes):
        raise ValueError("a model needs at least one mesh")
    size = unpack("<I", data[4:8])[0]

    def blocks(m):
        out = []
        for l in m.lods:
            if l.data_size:
                out.append((l.data_offset, l.data_offset + l.data_size))
            if m.lod_info_type == 2:
                a, n = unpack("<II", data[l.data_offset_file_pos + 32:l.data_offset_file_pos + 40])
                if a and n:
                    out.append((a, a + n))
        return out
    kept_blocks = [b for m in sk.meshes if m.index not in indices for b in blocks(m)]
    cuts = []
    for i in indices:
        m = sk.meshes[i]
        cuts.append((m.name_offset, m.header_end))
        for a, b in blocks(m):
            if b <= len(data) and not any(a < kb and ka < b for ka, kb in kept_blocks):
                cuts.append((a, b))
    cuts.sort()
    merged = []
    for a, b in cuts:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))

    def moved(o):
        return o - sum(b - a for a, b in merged if b <= o)
    out = bytearray()
    pos = 0
    for a, b in merged:
        out += data[pos:a]
        pos = b
    out += data[pos:]
    out[4:8] = pack("<I", moved(size))
    mc = sk.mesh_count_offset
    out[mc:mc + 4] = pack("<I", len(sk.meshes) - len(indices))
    for m in sk.meshes:
        if m.index in indices:
            continue
        for l in m.lods:
            fp = l.data_offset_file_pos
            nfp = moved(fp)
            out[nfp:nfp + 4] = pack("<I", moved(unpack("<I", data[fp:fp + 4])[0]))
            if m.lod_info_type == 2:
                a = unpack("<I", data[fp + 32:fp + 36])[0]
                if a:
                    out[nfp + 32:nfp + 36] = pack("<I", moved(a))
    sk2 = parse_bytes(bytes(out))
    if [m.name for m in sk2.meshes] != [m.name for m in sk.meshes if m.index not in indices]:
        raise ValueError("the model didn't read back right without the meshes")
    return bytes(out)


last_dropped = []      # names of the meshes the last export took out of the model


def drop_deleted(asset, path):
    """After an export: every mesh that was in the scene and has no object there any more is taken
    out of the model file (a mesh whose object is still there, empty, stays as a mesh that draws
    nothing). Cloth models keep them (their .mcloth counts on the meshes). -> [lines]."""
    bpy = _bpy()
    del last_dropped[:]
    coll = _collection(asset)
    imported = set(coll.get(IMPORTED_KEY, [])) if coll is not None else set()
    if not imported or not os.path.isfile(path):
        return []
    data = open(path, "rb").read()
    sk = parse_bytes(data)
    if any(m.name.endswith(CLOTH_SUFFIXES) for m in sk.meshes):
        return []
    extra = {m.name: lod_object_names(m) for m in asset.meshes}
    gone = []
    for m in sk.meshes:
        if m.name not in imported:
            continue
        names = lod_object_names(m) | extra.get(m.name, set())
        if not any(bpy.data.objects.get(n) is not None for n in names):
            gone.append(m.index)
    if not gone or len(gone) >= len(sk.meshes):
        return []
    out = drop_meshes_bytes(data, gone)
    with open(path, "wb") as f:
        f.write(out)
    names = [sk.meshes[i].name for i in gone]
    last_dropped.extend(names)
    if coll is not None:
        coll[IMPORTED_KEY] = [n for n in coll.get(IMPORTED_KEY, []) if n not in names]
    return [f"{len(names)} mesh(es) no longer in the scene taken out of the model: " + ", ".join(names[:5])
            + (" ..." if len(names) > 5 else "")]
