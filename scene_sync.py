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
import zlib
import os
import re
import contextlib
from struct import pack, unpack


def _read_bytes(path):
    """A file's bytes (closed straight after)."""
    with open(path, "rb") as fh:
        return fh.read()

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
    sk = parse_bytes(_read_bytes(path))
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


left_as_is = set()               # meshes the export under way leaves as the file has them (Include > Limit to)


def leave_as_is(asset, objs):
    """The meshes of the model that `objs` are, for the export under way: neither written nor removed."""
    gone = {o.name for o in objs}
    left_as_is.update(m.index for m in asset.meshes if lod_object_names(m) & gone)


def deleted_meshes(asset):
    """Meshes brought into the scene earlier whose objects are all gone now. -> [mesh index]."""
    bpy = _bpy()
    coll = _collection(asset)
    imported = set(coll.get(IMPORTED_KEY, [])) if coll is not None else set()
    out = []
    for m in asset.meshes:
        if m.name not in imported or m.zeroed_out_in_session or m.zeroed_out_in_mmb or m.index in left_as_is:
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
        # (LOD objects made by hand for one of the model's meshes - also past the LODs it has in the
        # file - are that mesh's LODs, not a new mesh: see standard_lods)
        known |= {f"{m.name}_LOD{li}" for li in range(1, 10)}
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


def restore_cloth_names(asset):
    """A cloth mesh keeps its name (the cloth file and the game find it by it, and by its _CLOTH_RENDER
    or _CLOTH_SIM ending). When its object was renamed in the scene and nothing is left under the
    mesh's own names, the object is given its name back, rather than the cloth mesh being taken for
    deleted and the object for a new mesh. -> [lines to warn with]."""
    bpy = _bpy()
    by_name = {m.name: m for m in asset.meshes}
    lines = []
    for o in _model_objects(asset):
        src = o.get(MESH_KEY)
        m = by_name.get(src) if src else None
        if m is None or not m.lods or not m.name.endswith(CLOTH_SUFFIXES) or o.get("amt_ignore"):
            continue
        own = lod_object_names(m)
        if o.name in own or any(bpy.data.objects.get(n) is not None for n in own):
            continue                           # (it has its name, or its own object is still there: this is a copy)
        was = o.name
        want = m.lods[0].blender_obj_name or f"{m.name}_LOD0"
        o.name = want
        if o.name != want:                     # (Blender gave it another name: something else holds this one)
            continue
        lines.append(f"cloth mesh '{m.name}' keeps its name: object '{was}' was named back to '{want}' "
                     "(a cloth mesh can't be renamed - its cloth file and the game find it by this name)")
    return lines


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
    data = _read_bytes(path)
    for index, _old, new in renames:
        data = rename_mesh_bytes(data, index, new)
    parse_bytes(data)                          # (must still read)
    with open(path, "wb") as f:
        f.write(data)


def auto_bone_slots(asset):
    """A bone slot for every vertex group that carries weight, names a bone of the skeleton and has no
    slot in its mesh yet (what 'Add Bone Slots from Vertex Groups' did by hand). -> [lines]."""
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
    a = uv_array(me, ui)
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
    data = bytearray(_read_bytes(path))
    sk = parse_bytes(data)
    for mi, sets in widened.items():
        if sk.version == 11:                   # (v11: each UV set's word after the LOD records is its divisor)
            o = sk.meshes[mi].lods[-1].start_offset + 40 + 8
            infl, n = o - 5, data[o]
        else:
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
    data = _read_bytes(path)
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


def mesh_of_object(obj, asset):
    """The model's mesh an object is a LOD of (by the name the exporter looks for), or None."""
    import re
    base = re.sub(r"\.\d{3}$", "", obj.name)
    for m in getattr(asset, "meshes", None) or []:
        for li, lod in enumerate(m.lods):
            if obj.name == (getattr(lod, "blender_obj_name", None) or f"{m.name}_LOD{li}"):
                return m
    for m in getattr(asset, "meshes", None) or []:
        if re.fullmatch(re.escape(m.name) + r"_LOD\d+", base):
            return m
    return None


def pin_bone(obj, asset):
    """The bone a vertex with no bone weight is weighted to: the object's parent bone, else the bone
    that carries most of the object's weight, else the skeleton's first - and always one the mesh
    has a slot for when it has slots at all (a weight on a bone without a slot isn't written, and
    the export stopped with 'no bone weights')."""
    names = [b.name for b in asset.bones]
    m = mesh_of_object(obj, asset)
    slots = [names[i] for i in (m.mesh_bones.keys() if m is not None and getattr(m, "mesh_bones", None) else []) if i < len(names)]
    allowed = set(slots) if slots else set(names)
    if obj.parent_type == 'BONE' and obj.parent_bone in allowed:
        return obj.parent_bone
    gname = {g.index: g.name for g in obj.vertex_groups}
    tot = {}
    for v in obj.data.vertices:
        for g in v.groups:
            n = gname.get(g.group)
            if g.weight > 0 and n in allowed:
                tot[n] = tot.get(n, 0.0) + g.weight
    if tot:
        return max(sorted(tot), key=lambda n: tot[n])
    if names[0] in allowed:
        return names[0]
    return slots[0]


def to_export_space(obj, asset):
    """Puts an object's (export copy of its) mesh into the model's space before it is written: an
    object as the importer placed it is unchanged; one moved, or made in Blender's world, lands
    where it is in the scene. Vertices with no bone weight are weighted to one bone (pin_bone) - a
    static object needs no rigging."""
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
    if asset is None or not asset.bones:
        return
    names = {b.name for b in asset.bones}
    # (a weight only counts on a group that names a bone: a vertex in a mask or selection group and
    # nothing else has no bone weight, and used to stop the export. When no group names a bone the
    # groups are numbered slots - the exporter's fallback - and any weight counts, as before.)
    bone_groups = {g.index for g in obj.vertex_groups if g.name in names}
    if bone_groups:
        unweighted = [v.index for v in me.vertices if not any(g.weight > 0 and g.group in bone_groups for g in v.groups)]
    else:
        unweighted = [v.index for v in me.vertices if not any(g.weight > 0 for g in v.groups)]
    if not unweighted:
        return
    bone = pin_bone(obj, asset)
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
            lines.append(f"{lod0.name}: not added - the model has no mesh to base a new one on (its meshes are all "
                         "cloth meshes, or removed). This object is in no exported file")
            continue
        T = asset.meshes[ti]
        name = mesh_name_for(base, [m.name for m in asset.meshes])
        data, idx = append_mesh(_read_bytes(mod_file), ti, name)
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
            new_mesh_lods[name] = set(lods)
            o0 = bpy.data.objects.get(f"{name}_LOD0") or lods.get(min(lods))
            d0 = next((d for o, d in restore if o is o0), o0.data)
            for li in range(len(nm.lods)):
                if li in lods:
                    continue
                # LODs the scene doesn't have (not reduced when the export drops them again: one LOD)
                tmp = make_lod_object(o0, d0, f"{name}_LOD{li}", li, lod_ratio(nm, li),
                                      reduce=not (LOD0_ONLY[0] and set(lods) == {0} and not name.endswith(CLOTH_SUFFIXES)))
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
            from . import decl_io as _dio
            if not _dio.influence_capacity(nm):
                used_groups = set()            # (the template's vertices carry no bone weights - a posed,
                # baked mesh: a corpse, a pose - and it has no bone table to add slots to; the new mesh
                # is written like it, without weights)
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
    """The material slots the object's faces use, in order (slots past its slot list left out)."""
    import numpy as np
    n = len(obj.material_slots)
    polys = obj.data.polygons
    if not len(polys):
        return []
    idx = np.empty(len(polys), np.int32)           # (read at once: this is asked of every mesh, often)
    polys.foreach_get("material_index", idx)
    return [int(i) for i in np.unique(idx) if i < max(n, 1)]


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



def split_materials(asset):
    """Before an export: every model object with faces of several materials keeps only its first
    material's faces (until the export ends), and each other material's faces become an object
    '<mesh>_<material>_LOD<n>' - exported into that mesh if the model has it, otherwise added as a new
    mesh. -> a handle for unsplit()."""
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


def _lod_map(lod_count, with_switch=None):
    """The 4 bytes before a mesh's LOD records: 8 half-bytes. The first seven say which LOD each of
    seven levels uses (the level's own, or the last the mesh has). The eighth is how many of the
    mesh's LODs have a switch value, 15 for none (v12+; every mesh of the 129 models checked with
    amt_mmb_coverage, Dec 2026). with_switch None: as a mesh whose every LOD after the first has one."""
    nl = max(lod_count, 1)
    n = [min(i, nl - 1) for i in range(8)]
    if with_switch is not None:
        n[7] = with_switch if with_switch else 15
    return bytes(n[i] | (n[i + 1] << 4) for i in range(0, 8, 2))


def write_root_bones(path, mesh_indices=None, force=False, fill_none=False):
    """A skinned mesh's root bone made what the game's files hold: the bone slot that carries the most
    weight over its first LOD (270 of the 270 skinned meshes that have one, in the 129 models checked
    with amt_mmb_coverage, Dec 2026; the rest hold 65535, none, and keep it). It is a slot of the
    mesh, not a bone of the skeleton - as each cluster's primary bone is. Over the whole game the
    rule holds for all but 17 of some 7,000 skinned meshes (six of those hold the slot less 256), so
    a root bone that is still a slot carrying weight is left as it is: it is only replaced when it
    names no slot or a slot with no weight (a mesh skinned afresh, or moved to another model's file),
    or with force (a version that had none). mesh_indices None: every mesh. v13 (1 byte) and v15+
    (2 bytes). -> names of the meshes changed."""
    P = _pkg()
    data = bytearray(_read_bytes(path))
    with contextlib.redirect_stdout(io.StringIO()):
        sk = parse_bytes(data)
    if sk.version not in (13, 15, 16, 17):
        return []
    w = 1 if sk.version == 13 else 2
    merged = P.get_merged_mmb(path)
    changed = []
    for m in sk.meshes:
        if (mesh_indices is not None and m.index not in mesh_indices) or not m.mesh_bones or not m.lods or not m.lods[0].vertex_count:
            continue
        at = m.lods[0].start_offset - 6 - w        # (root, LOD info byte, LOD count, 4-byte map, then the records)
        old = int.from_bytes(data[at:at + w], "little")
        if old == (1 << (8 * w)) - 1 and not fill_none:
            continue                             # (fill_none: a version whose every skinned mesh has one)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                raw = m.extract_mesh_file(merged)
                W = m.lods[0].get_bone_weights(raw)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] root bone of {m.name}: {e}")
            continue
        tot = {}
        for iw in W or ():
            for slot, wt in iw.items():
                tot[slot] = tot.get(slot, 0.0) + wt
        if not tot:
            continue
        best = max(tot.values())
        top = min(sl for sl, v in tot.items() if v >= best * (1 - 1e-9))
        if not force and old < len(m.mesh_bones) and tot.get(old, 0.0) > 0:
            continue
        if top != old and 0 <= top < len(m.mesh_bones) and top < (1 << (8 * w)) - 1:
            data[at:at + w] = int(top).to_bytes(w, "little")
            changed.append(m.name)
    if changed:
        with open(path, "wb") as fh:
            fh.write(data)
    return changed


def write_lod_maps(path, mesh_indices):
    """Keeps the LOD map of the given meshes in step with their LODs and switch values, changing as
    little as it can. The game's files (75,303 models, Dec 2026) hold more than one form:
      - the seven levels are usually each level's own LOD, but 627 meshes point levels elsewhere
        (two levels on the first LOD, say): what a mesh has is kept while it still fits its LODs;
      - the eighth half-byte is 15 for no switch values or their count, or - an older form - simply
        the last LOD: the older form is kept where a mesh has it.
    v12+ only (a v11 mesh's map has no count). -> names of the meshes changed."""
    data = bytearray(_read_bytes(path))
    with contextlib.redirect_stdout(io.StringIO()):
        sk = parse_bytes(data)
    if sk.version < 12:
        return []
    changed = []
    for m in sk.meshes:
        if m.index not in mesh_indices or not m.lods:
            continue
        at = m.lods[0].start_offset - 4
        n = sum(1 for l in m.lods if unpack("<f", data[_switch_at(sk, l):_switch_at(sk, l) + 4])[0] > 0)
        old = bytes(data[at:at + 4])
        have = [(old[i // 2] >> (4 * (i % 2))) & 15 for i in range(8)]
        last = len(m.lods) - 1
        nib = [min(i, last) for i in range(7)]
        if max(have[:7]) == last and all(a <= b for a, b in zip(have, have[1:7])):
            nib = have[:7]                         # (the mesh's own levels: they still fit its LODs)
        eighth = n if n else 15
        if have[7] == min(7, last) and have[7] != 15:
            eighth = have[7]                       # (the older form: the last LOD)
        nib.append(eighth)
        want = bytes(nib[i] | (nib[i + 1] << 4) for i in range(0, 8, 2))
        if old != want:
            data[at:at + 4] = want
            changed.append(m.name)
    if changed:
        with open(path, "wb") as fh:
            fh.write(data)
    return changed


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
    """File offsets of a mesh header's 'most influences' word and its four totals words (v11-v17),
    or None."""
    v = sk.version
    if v not in (11, 12, 13, 14, 15, 16, 17) or not mesh.lods:
        return None
    if v == 11:                                 # (40-byte LOD records, then 8 bytes: a word, the most influences)
        o = mesh.lods[-1].start_offset + 40
        infl = o + 4
        o += 8
        uvc = data[o]; o += 1 + 4 * uvc
        return infl, o + 4                      # (the strides, then the totals)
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
    data = bytearray(_read_bytes(path))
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
                # (the game counts a lane that has a weight OR still names a bone - a weight that
                # rounded to 0 when packed keeps its bone: exact on 4,330 of its 4,335 skinned meshes)
                lanes = None
                try:
                    from . import decl_io
                    lanes = decl_io.most_influences(l, raw)
                except Exception:              # noqa: BLE001
                    lanes = None
                if lanes is not None:
                    most = max(most, lanes)
                    continue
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


def colour_values_at(data, sk, mesh):
    """File offset of a v16/v17 mesh header's colour-set values (one u32 each) and their count, or None."""
    if sk.version not in (16, 17) or not mesh.lods:
        return None
    o = mesh.lods[-1].start_offset + 36 + (28 if mesh.lod_info_type == 2 else 0)
    o += 1 + 4 * data[o]
    return o + 1, data[o]


def write_colour_values(path, mesh_indices):
    """Each colour set's value in the mesh header made what the game's files hold: the mean colour
    of LOD0 weighted by triangle area, per channel (exact, to within rounding, on all 24,165 colour
    sets in the game: amt_mmb_format_scan, Dec 2026); its top byte LOD0's triangle density (see
    below; amt_mmb_fields_scan). Only values more than 1 off are rewritten (a mesh written with its
    colours and triangles as they were keeps its bytes). -> names of the meshes changed."""
    P = _pkg()
    data = bytearray(_read_bytes(path))
    changed = []
    with contextlib.redirect_stdout(io.StringIO()):
        sk = parse_bytes(data)
        merged = P.get_merged_mmb(path)
    for m in sk.meshes:
        if m.index not in mesh_indices:
            continue
        at = colour_values_at(data, sk, m)
        l = m.lods[0] if m.lods else None
        if at is None or not at[1] or l is None or not l.vertex_count or not l.index_count:
            continue
        with contextlib.redirect_stdout(io.StringIO()):
            raw = m.extract_mesh_file(merged)
            pts = l.get_vertex_positions(raw)
            tris = l.get_triangles(raw)
        area = [0.0] * len(pts)
        for a, b, c in tris:
            if max(a, b, c) >= len(pts):
                continue
            u = [pts[b][i] - pts[a][i] for i in range(3)]
            v = [pts[c][i] - pts[a][i] for i in range(3)]
            x = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
            t = 0.5 * math.sqrt(x[0] ** 2 + x[1] ** 2 + x[2] ** 2) / 3.0
            area[a] += t
            area[b] += t
            area[c] += t
        total = sum(area)
        if total <= 0:
            continue
        # the top byte: LOD0's triangle density - min(255, 255 x triangles / (2 x area)), rounded (exact
        # on 24,159 of the game's 24,165 colour sets; the other 6 lie within 0.01 of a rounding edge)
        density = min(255, int(math.floor(255.0 * len(tris) / (2.0 * total) + 0.5)))
        for ci in range(at[1]):
            with contextlib.redirect_stdout(io.StringIO()):
                cols = l.get_color(raw, ci)
            mean = [sum(col[k] * 255.0 * w for col, w in zip(cols, area)) / total for k in range(3)]
            o = at[0] + 4 * ci
            old = data[o:o + 4]
            if max(abs(mean[k] - old[k]) for k in range(3)) <= 1.0 and abs(density - old[3]) <= 1:
                continue
            data[o:o + 4] = bytes(max(0, min(255, int(round(x)))) for x in mean) + bytes([density])
            if m.name not in changed:
                changed.append(m.name)
    if changed:
        with open(path, "wb") as fh:
            fh.write(data)
    return changed


def _sphere_of(S):
    """The smallest sphere through all of the 1-4 points S: (centre, radius squared)."""
    import numpy as np
    S = np.asarray(S, float)
    if len(S) == 1:
        return S[0], 0.0
    a = S[0]
    U = S[1:] - a
    G = U @ U.T
    b = 0.5 * (U * U).sum(1)
    try:
        lam = np.linalg.solve(G, b)
    except np.linalg.LinAlgError:
        lam = np.linalg.lstsq(G, b, rcond=None)[0]
    c = a + lam @ U
    return c, float(((S - c) ** 2).sum(1).max())


def _welzl(P, R=()):
    if not len(P) or len(R) == 4:
        return _sphere_of(list(R)) if R else (None, -1.0)
    c, r2 = _welzl(P[:-1], R)
    if r2 >= 0 and ((P[-1] - c) ** 2).sum() <= r2 * (1 + 1e-12) + 1e-18:
        return c, r2
    return _welzl(P[:-1], tuple(R) + (P[-1],))


def min_sphere_radius(points):
    """Radius of the smallest sphere around the points: grown from a few of them, each time adding the
    one farthest outside, until none is (exact)."""
    import numpy as np
    P = np.asarray(points, float).reshape(-1, 3)
    if not len(P):
        return 0.0
    i0 = int(np.argmax(((P - P.mean(0)) ** 2).sum(1)))
    i1 = int(np.argmax(((P - P[i0]) ** 2).sum(1)))
    S = [P[i0], P[i1]]
    r2 = 0.0
    for _ in range(200):
        Q = np.array(S)
        np.random.default_rng(len(S)).shuffle(Q)
        c, r2 = _welzl(list(Q))
        d2 = ((P - c) ** 2).sum(1)
        j = int(np.argmax(d2))
        if d2[j] <= r2 * (1 + 1e-9) + 1e-15:
            break
        S.append(P[j])
    return math.sqrt(max(r2, 0.0))


def _switch_at(sk, lod):
    """File offset of a LOD record's switch value (its last float)."""
    return lod.start_offset + (36 if sk.version == 11 else 32)


def _flag_at(m):
    """File offset of a mesh header's flag byte (after its name and the 48-byte bounds block)."""
    return m.name_offset + 2 + m.name_length + 48


def file_lod_scales(data, exclude=()):
    """The model's own value for each LOD (k >= 1): every mesh that has LOD switch values holds
    value_k = scale_k / (radius of the smallest sphere around its LOD0) - one scale per LOD for the
    whole file (within 0.1% on 93.6% and 1% on 99.8% of the game's files: amt_mmb_twins_scan, Dec
    2026). Taken as the median over the meshes. -> {k: scale}."""
    out = {}
    with contextlib.redirect_stdout(io.StringIO()):
        sk = parse_bytes(bytearray(data))
    merged = io.BytesIO(bytes(data))
    vals = {}
    for m in sk.meshes:
        if m.index in exclude or sk.version < 12 or not (data[_flag_at(m)] & 4) or len(m.lods) < 2 or not m.lods[0].vertex_count:
            continue
        with contextlib.redirect_stdout(io.StringIO()):
            raw = m.extract_mesh_file(merged)
            r = min_sphere_radius(m.lods[0].get_vertex_positions(raw))
        if r <= 0:
            continue
        for k in range(1, len(m.lods)):
            v = unpack("<f", data[_switch_at(sk, m.lods[k]):_switch_at(sk, m.lods[k]) + 4])[0]
            if v > 0:
                vals.setdefault(k, []).append(v * r)
    for k, v in vals.items():
        v.sort()
        out[k] = v[len(v) // 2]
    return out


def write_lod_switch_values(path, mesh_indices, originals=()):
    """The LOD switch values of the given meshes made the game's rule for this model: the model's
    scale for each LOD over the mesh's own LOD0 sphere (file_lod_scales). The scales come from the
    first of `originals` (bytes: the game's copy, the source) that has them, else from this file's
    other meshes. A mesh changes only where it has switch values already - or is new in a model whose
    every multi-LOD mesh has them - and where its value moves more than 0.5% (a mesh written as it was
    keeps its bytes). LODs past the model's own get the last step's ratio again. Flag bit 4 follows:
    set exactly when a LOD after the first has a value (every v12+ game model). -> names changed."""
    P = _pkg()
    data = bytearray(_read_bytes(path))
    with contextlib.redirect_stdout(io.StringIO()):
        sk = parse_bytes(data)
    if sk.version < 12:
        return []
    scales = {}
    for b in originals:
        try:
            scales = file_lod_scales(b)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] LOD scales of the original not read: {e}")
            scales = {}
        if scales:
            break
    multi = [m for m in sk.meshes if len(m.lods) > 1]
    every = bool(multi) and all(data[_flag_at(m)] & 4 for m in multi if m.index not in mesh_indices)
    if not scales:
        try:                                   # (this file's other meshes, the edited ones left out)
            scales = file_lod_scales(bytes(data), exclude=set(mesh_indices))
        except Exception:                      # noqa: BLE001
            scales = {}
    if not scales:
        return []
    ks = sorted(scales)
    merged = P.get_merged_mmb(path)
    changed = []
    for m in sk.meshes:
        if m.index not in mesh_indices or len(m.lods) < 2 or not m.lods[0].vertex_count:
            continue
        fa = _flag_at(m)
        has = bool(data[fa] & 4)
        if not has and not every:
            continue
        with contextlib.redirect_stdout(io.StringIO()):
            raw = m.extract_mesh_file(merged)
            r = min_sphere_radius(m.lods[0].get_vertex_positions(raw))
        if r <= 0:
            continue
        moved = False
        for k in range(1, len(m.lods)):
            if k in scales:
                a = scales[k]
            elif k > ks[-1] and len(ks) >= 2 and scales[ks[-2]] > 0:
                a = scales[ks[-1]] * (scales[ks[-1]] / scales[ks[-2]]) ** (k - ks[-1])
            elif k > ks[-1]:
                a = scales[ks[-1]] * 2.0 ** (k - ks[-1])
            else:
                continue
            o = _switch_at(sk, m.lods[k])
            old = unpack("<f", data[o:o + 4])[0]
            new = a / r
            if old > 0 and abs(new / old - 1.0) <= 0.005:
                continue
            data[o:o + 4] = pack("<f", new)
            moved = True
        want = 4 if any(unpack("<f", data[_switch_at(sk, l):_switch_at(sk, l) + 4])[0] != 0 for l in m.lods[1:]) else 0
        if (data[fa] & 4) != want:
            data[fa] = (data[fa] & ~4 & 0xFF) | want
            moved = True
        if moved:
            changed.append(m.name)
    if changed:
        with open(path, "wb") as fh:
            fh.write(data)
    return changed


def write_totals(path, mesh_indices=None):
    """The header's vertex, index and data totals of the given meshes (all when None) set to the sums
    over their LODs, wherever they differ: whatever rewrote the LODs, the totals follow. -> names fixed."""
    data = bytearray(_read_bytes(path))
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


UV_EDGE_MIN = 0.001        # a triangle with a UV edge this short or shorter isn't measured


def _uv_density(m, raw):
    """Per UV set, the header's float: world units per UV unit. For each of LOD0's triangles, the
    largest of its three edges' (length in the world / length in UV space); a triangle with a UV
    edge of 0.001 or less is left out; then the area-weighted RMS over the rest. Found against the
    game's files in Dec 2026 (amt_mmb_coverage): within 0.1% on 76% of UV sets and within 1% on 98%
    (what is left is the rounding of the stored UVs moving an edge across the 0.001 line), where the
    measure used before - the larger of |dP/du| and |dP/dv| - reached 22% and 58%. 0.0 where a set
    can't be measured (the game writes 1 there: the caller keeps what the file has)."""
    out = []
    l = m.lods[0]
    if not l.vertex_count:
        return out
    P = l.get_vertex_positions(raw)
    T = l.get_triangles(raw)
    for ui in range(m.uv_count):
        try:
            UV = l.get_uvs(raw, ui)
            num = den = 0.0
            for a, b, c in T:
                pa, pb, pc = P[a], P[b], P[c]
                ua, ub, uc = UV[a], UV[b], UV[c]
                best = 0.0
                for (p, q, u, v) in ((pa, pb, ua, ub), (pb, pc, ub, uc), (pc, pa, uc, ua)):
                    lu = math.hypot(v[0] - u[0], v[1] - u[1])
                    if lu <= UV_EDGE_MIN:
                        best = -1.0
                        break
                    r = math.sqrt((q[0] - p[0]) ** 2 + (q[1] - p[1]) ** 2 + (q[2] - p[2]) ** 2) / lu
                    if r > best:
                        best = r
                if best <= 0.0:
                    continue
                e1 = [pb[i] - pa[i] for i in range(3)]
                e2 = [pc[i] - pa[i] for i in range(3)]
                x = (e1[1] * e2[2] - e1[2] * e2[1], e1[2] * e2[0] - e1[0] * e2[2], e1[0] * e2[1] - e1[1] * e2[0])
                area = 0.5 * math.sqrt(x[0] ** 2 + x[1] ** 2 + x[2] ** 2)
                if area <= 0.0:
                    continue
                num += best * best * area
                den += area
            out.append(math.sqrt(num / den) if den > 0 else 0.0)
        except Exception:                      # noqa: BLE001
            out.append(0.0)
    return out


LOD_RATIOS = (1.0, 0.5, 0.25, 0.12)
LOD_MIN_FACES = 250        # smaller meshes keep the LOD0 geometry at every LOD


LOD0_ONLY = [False]         # (set by an export that writes one LOD a mesh: a new mesh's LODs are dropped
                            # again, so add_new_meshes doesn't reduce them - see drop_lods)
new_mesh_lods = {}          # new mesh name -> the LODs its objects gave (add_new_meshes)
unchanged_at_start = [None] # the objects an export found unchanged when it began (None: couldn't tell)
stale_unskipped = set()     # objects unchanged, written anyway: their file's other LODs are an older model's


def lod_ratio(mesh, li):
    """How much of LOD0's triangles LOD `li` keeps: what the model's own LODs keep (its index counts,
    as the file holds them), or 50%, 25%, 12% where the model doesn't say."""
    try:
        ic = [l.index_count for l in mesh.lods]
        # (only where its LODs do get smaller one after the other: a file whose LODs hold another
        # model, or equal LODs, says nothing about how far to reduce)
        if ic[0] > 0 and len(ic) > 1 and all(0 < b < a for a, b in zip(ic, ic[1:])):
            if li < len(ic):
                return max(0.02, ic[li] / ic[0])
            return max(0.02, ic[-1] / ic[0] * 0.5 ** (li - len(ic) + 1))     # (a LOD past the model's: half again)
    except Exception:                          # noqa: BLE001
        pass
    return LOD_RATIOS[min(li, len(LOD_RATIOS) - 1)]


def make_lod_object(src_obj, src_data, name, li, ratio=None, reduce=True):
    """An object for a LOD the scene doesn't have: the LOD0 object's geometry (`src_data`, as the
    user has it), reduced with Blender's Decimate for LODs 1+ when it has enough faces to be worth
    it - to `ratio` of its faces (see lod_ratio), or 50%, 25%, 12%. UVs, materials and vertex groups
    come through. -> the object (temporary)."""
    bpy = _bpy()
    t = src_obj.copy()
    t.data = src_data.copy()
    t.name = name
    if li:
        t["mmb_lod_source"] = 0                # its vertex order attribute counts in LOD0's numbering
    for c in (src_obj.users_collection or [bpy.context.scene.collection]):
        c.objects.link(t)
    if ratio is None:
        ratio = LOD_RATIOS[min(li, len(LOD_RATIOS) - 1)]
    if reduce and ratio < 1.0 and len(t.data.polygons) >= LOD_MIN_FACES:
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
    sk = parse_bytes(_read_bytes(path))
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


def fingerprint(obj, weights=None):
    """A digest of everything of an object's mesh an export writes: positions, faces and their
    material numbers, UVs, colours, custom normals, weights. `weights`: the weights list as below,
    when the caller already has it (the import, which has just written them)."""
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
    # (face material numbers and seams read from their attribute arrays - every element read one by one
    # through the old per-element properties was most of a mesh's fingerprint time; the same values)
    def grab_attr(name, domain, kind, seq, prop, n, dtype):
        at = me.attributes.get(name)
        if at is None:
            h.update(np.zeros(n, dtype).tobytes())             # (no layer: every element 0 / off)
            return
        if at.domain != domain or at.data_type != kind or len(at.data) != n:
            grab(seq, prop, n, dtype)
            return
        a = np.empty(n, dtype)
        if n:
            at.data.foreach_get("value", a)
        h.update(a.tobytes())
    grab_attr("material_index", "FACE", "INT", me.polygons, "material_index", len(me.polygons), np.int32)
    grab(me.edges, "vertices", len(me.edges) * 2, np.int32)          # (seams: the export splits along them)
    grab_attr("uv_seam", "EDGE", "BOOLEAN", me.edges, "use_seam", len(me.edges), np.bool_)
    for uv in me.uv_layers:
        h.update(uv.name.encode())
        h.update(uv_array(me, uv).tobytes())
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
    w = weights
    if w is None:
        w = []
        for v in me.vertices:
            for g in v.groups:
                if g.weight > 0:
                    w.append((v.index, g.group, round(g.weight, 5)))
    h.update(repr(w).encode())
    # an object moved, turned or scaled in Object mode - or its parent moved - is a changed object
    # (its mesh data isn't): the whole world transform counts
    try:
        mw = [round(x, 6) for row in obj.matrix_world for x in row]
        h.update(repr(mw).encode())
    except Exception:                          # noqa: BLE001
        pass
    # the modifiers the export evaluates (their kind and whether they're on)
    h.update(repr([m.type for m in obj.modifiers if m.show_viewport or m.show_render]).encode())   # (switched on)
    return h.hexdigest()


_MARK_WEIGHTS = {}          # (object -> the weights list its mark was made with, for refresh_marks)


def refresh_marks(objs):
    """Imports mark a mesh before it is parented to its armature, given its armature modifier and
    turned with the model: all part of what the mark covers. Called once that is done, so a model
    imported and exported untouched is left byte for byte as it is (from 0.1.140 to 0.2.4 every
    imported mesh looked changed and was written again)."""
    for o in objs:
        try:
            old = o.get(PRINT_KEY)
            if not old or "/" not in old:
                continue
            o[PRINT_KEY] = fingerprint(o, _MARK_WEIGHTS.pop(o.name_full, None)) + "/" + old.split("/", 1)[1]
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {e}")


def mark_imported(obj, buf, lod, weights=None):
    """Called when an object is read from the model: notes its mesh data and its LOD's bytes."""
    try:
        obj[PRINT_KEY] = fingerprint(obj, weights) + "/" + _lod_signature(buf, lod)
        if weights is not None:
            _MARK_WEIGHTS[obj.name_full] = weights
        if EXPORTED_KEY in obj:
            del obj[EXPORTED_KEY]
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")


EXPORTED_KEY = "amt_as_exported"   # on an object: its mark is from an export (the file's rows are in the export's order, not the object's)


def resign(asset, path, mesh_indices, names):
    """After an export re-laid the data of meshes it didn't otherwise write (their other LODs were
    taken out): the objects in `names`, unchanged when the export began, are noted against the bytes
    the file now holds for their LOD0, so the next export still finds them unchanged."""
    bpy = _bpy()
    buf = None
    for mi in mesh_indices:
        if mi >= len(asset.meshes) or not asset.meshes[mi].lods:
            continue
        lod = asset.meshes[mi].lods[0]
        o = bpy.data.objects.get(lod.blender_obj_name or f"{asset.meshes[mi].name}_LOD0")
        if o is None or o.name not in names or not o.get(PRINT_KEY):
            continue
        try:
            if buf is None:
                buf = _pkg().get_merged_mmb(path).getvalue()
            o[PRINT_KEY] = o[PRINT_KEY].split("/", 1)[0] + "/" + _lod_signature(buf, lod)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {e}")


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
    sk = parse_bytes(_read_bytes(path))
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


def uv_array(me, layer):
    """A UV map's per-corner values as one float32 array (u, v, u, v, ...), read the way Blender 4+
    keeps them (.uv vectors; the old .data access is going away). `layer`: index or the layer."""
    import numpy as np
    uv = me.uv_layers[layer] if isinstance(layer, int) else layer
    n = len(me.loops)
    a = np.empty(n * 2, np.float32)
    if n:
        if hasattr(uv, "uv"):
            uv.uv.foreach_get("vector", a)
        else:
            uv.data.foreach_get("uv", a)
    return a


def geometry_modifiers(obj):
    """The object's switched-on modifiers that can change the geometry an export writes (anything but
    the Armature modifier, which only poses it)."""
    return [m for m in obj.modifiers if m.type != 'ARMATURE' and (m.show_viewport or m.show_render)]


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
            if geometry_modifiers(o):          # (what they make can't be told unchanged: always written)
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


def model_armature(asset, scene=None):
    """The armature of this model in the scene: an armature object (not any object of the model's
    name - an Empty or a mesh called that is someone else's) holding the model's bones. None if
    there is none."""
    bpy = _bpy()
    scene = scene or bpy.context.scene
    want = {b.name for b in getattr(asset, "bones", ())}
    best = None
    for o in scene.objects:
        if o.type != 'ARMATURE' or o.get("amt_ignore"):   # (not a copy brought in to take from)
            continue
        if not (o.name == asset.name or o.name.startswith(asset.name + ".")):
            continue
        have = {b.name for b in o.data.bones}
        if want and not want <= have:
            continue
        if o.name == asset.name:
            return o
        best = best or o
    return best


def is_model_object(o, asset, scene=None):
    """Whether an object is this model's mesh in the scene: a mesh object in it, attached to the
    model's armature (its parent, or what its Armature modifier deforms with) - or, for a model with
    no bones, simply a mesh in the scene."""
    bpy = _bpy()
    scene = scene or bpy.context.scene
    if o is None or o.type != 'MESH' or scene.objects.get(o.name) is None:
        return False
    if not getattr(asset, "bones", None):
        return True
    arm = model_armature(asset, scene)
    if arm is None:
        return False
    return o.parent is arm or any(m.type == 'ARMATURE' and m.object is arm for m in o.modifiers)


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
    arm_new = model_armature(asset, context.scene) is None
    last, n, made = None, 0, []
    for m in asset.meshes:
        if not m.lods or not m.lods[0].vertex_count:
            continue
        # (only this model's own mesh in this scene counts: an Empty, another scene's object or another
        # model's mesh with the same name doesn't stop it coming in - it comes in beside, renamed)
        if any(is_model_object(bpy.data.objects.get(nm), asset, context.scene)
               for nm in (m.lods[0].blender_obj_name, f"{m.name}_LOD0") if nm):
            continue
        if merged is None:
            merged = P.get_merged_mmb(path)
            armature = P.BMI.find_or_create_skeleton(asset)
        with contextlib.redirect_stdout(io.StringIO()):
            obj = P.BMI.import_mesh(merged, skeletal_mesh=asset, mesh=m, lod_index=0)
        P.BMI.parent_obj_to_armature(obj, armature, m)
        last = obj
        made.append(obj)
        n += 1
    if arm_new and last is not None:
        P.BMI.rotate_model(last, armature)
    refresh_marks(made)
    return n


def _own_object(m, asset, scene):
    bpy = _bpy()
    for nm in (m.lods[0].blender_obj_name, f"{m.name}_LOD0"):
        o = bpy.data.objects.get(nm) if nm else None
        if o is not None and not o.get("amt_ignore") and is_model_object(o, asset, scene):
            return o
    return None


def all_in_scene(context):
    """Whether every mesh of the loaded model has its object in the scene already (so importing the
    model again has nothing to bring in)."""
    asset = _pkg().asset
    if asset is None:
        return False
    ms = [m for m in asset.meshes if m.lods and m.lods[0].vertex_count]
    return bool(ms) and all(_own_object(m, asset, context.scene) is not None for m in ms)


def remove_model_objects(context):
    """Takes the loaded model's mesh objects out of the scene (its armature stays), so the model can
    be brought in again as its file has it. The copies kept to take from stay. -> how many."""
    bpy = _bpy()
    asset = _pkg().asset
    gone = [o for o in list(context.scene.objects)
            if o.type == 'MESH' and not o.get("amt_ignore") and is_model_object(o, asset, context.scene)]
    for o in gone:
        me = o.data
        bpy.data.objects.remove(o, do_unlink=True)
        if me is not None and me.users == 0:
            bpy.data.meshes.remove(me)
    return len(gone)


def import_reference(context):
    """The loaded model brought in a second time, whole, as the file has it: its own collection and
    its own armature (Blender names them <model>.001, .002...), its meshes (LOD0) attached to that
    armature (<mesh>_LOD0.001...). It is a copy to take from - weights to transfer back onto a mesh
    that was replaced, a shape to compare with - and not the model: every object of it is marked to
    be left out of what the tool does (exports, Model settings, graph objects).
    -> [the mesh objects]."""
    bpy = _bpy()
    P = _pkg()
    asset = P.asset
    path = context.scene.SWOMT.AssetPath
    if asset is None or not path or not os.path.isfile(path):
        return []
    merged = P.get_merged_mmb(path)
    own_arm = model_armature(asset, context.scene)
    home = model_collection(asset)
    had = list(home.get(IMPORTED_KEY, [])) if home is not None else None
    coll = bpy.data.collections.new(asset.name)          # (the name is taken: Blender adds .001)
    context.scene.collection.children.link(coll)

    def move(o):
        for c in list(o.users_collection):
            c.objects.unlink(o)
        coll.objects.link(o)

    arm = None
    if getattr(asset, "bones", None):
        arm = P.BMI.import_skeleton(asset)                # (a new armature: <model>.001)
        arm["amt_ignore"] = True
        move(arm)
        if own_arm is not None:
            arm.matrix_world = own_arm.matrix_world.copy()
    made = []
    for m in asset.meshes:
        if not m.lods or not m.lods[0].vertex_count:
            continue
        keep = m.lods[0].blender_obj_name      # (the model's own object stays the one the export reads)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                obj = P.BMI.import_mesh(merged, skeletal_mesh=asset, mesh=m, lod_index=0)
        finally:
            m.lods[0].blender_obj_name = keep
        obj["amt_ignore"] = True
        if PRINT_KEY in obj:
            del obj[PRINT_KEY]
        _MARK_WEIGHTS.pop(obj.name_full, None)
        move(obj)
        if arm is not None:
            P.BMI.parent_obj_to_armature(obj, arm, m)
        made.append(obj)
    if arm is not None and own_arm is None and made:
        P.BMI.rotate_model(made[-1], arm)
    if home is not None and had is not None:   # (what the model's collection remembers is as it was)
        home[IMPORTED_KEY] = had
    return made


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


# Whether a mesh's lower LODs still hold an older model. The game's own LODs can't tell it alone: over
# every model in the game (amt_mmb_format_scan, Dec 2026: 48,623 LODs) 223 LODs in 118 models sit far
# from their LOD0 and 187 models have a lower LOD with more triangles than LOD0 - hand-made LODs (grass
# cards spread out at a distance, decals and glass with a few triangles). So a LOD is taken as left
# over only by how it relates to LOD0 NOW against how it related to the LOD0 it was made with: the
# file's own LOD0 (a LOD0 replaced in Blender) or the original model's (a file exported before LODs
# followed LOD0). A LOD that fit its LOD0 (median distance from its vertices to LOD0's nearest one)
# and now sits STALE_SHAPE or more of LOD0's size away, STALE_RISE more than it did, is left over.
# (The torso swapped by an older version: its LODs 1-3 sat 0.0% from the original top, 7.5-9% from
# the new one.)
STALE_SHAPE = 0.05
STALE_RISE = 0.04


def _shape_to(points, kd, size):
    """Median distance from `points` to the nearest point of `kd` (a balanced KDTree), / `size`."""
    if not points:
        return 0.0
    ds = sorted(kd.find(q)[2] for q in points)
    return ds[len(ds) // 2] / (size or 1.0)


def _kd(points):
    from mathutils import kdtree
    kd = kdtree.KDTree(len(points))
    for i, q in enumerate(points):
        kd.insert(q, i)
    kd.balance()
    return kd


def _plausible(points):
    return bool(points) and max(abs(c) for q in points for c in q) <= 1000


def _left_over(now, before):
    return now >= STALE_SHAPE and now >= before + STALE_RISE


def original_models(path, keep_equal=False):
    """The model a file was made from, as candidate bytes: the game's own copy of it (From the game:
    the same game path, else the game models with its file name, up to 8) - only when it differs from
    the file (keep_equal: also when it is the same, the file then being the original itself). A .bak
    is never taken for the original: it may itself be an edited model (an earlier export of one keeps
    that edited model as the .bak). -> [bytes]."""
    out = []
    try:
        cur = _read_bytes(path)
    except OSError:
        return out
    try:
        from . import game_pull as GP
        if GP.ready():
            root = GP.out_root_for(path)
            rel = os.path.relpath(os.path.abspath(path), root).replace(os.sep, "/") if root else None
            if rel:                            # (a <name>_MOD file is the game's <name>)
                rel = re.sub(r"_MOD(\d+)?(\.mmb)$", r"\2", rel, flags=re.IGNORECASE)
            hit = GP.read(rel) if rel and not rel.startswith("..") else None
            if hit is None:
                base = "/" + re.sub(r"_mod(\d+)?(\.mmb)$", r"\2", os.path.basename(path).lower())
                names = [n for n in GP.names_with_ext(".mmb") if ("/" + n.lower()).endswith(base)]
                if 1 <= len(names) <= 8:
                    out += [b for b in (GP.read(n) for n in names) if b]
            else:
                out.append(hit)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] the game's copy of {os.path.basename(path)} not read: {e}")
    return [b for b in out if b and (keep_equal or b != cur)]


def shape_changed(path, originals):
    """Whether the model at `path` draws another shape than the first of `originals` (bytes): a mesh
    added, gone, or with other positions at any LOD (to 0.1 mm)."""
    if not originals:
        return True
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            new = parse_bytes(bytearray(_read_bytes(path)))
            old = parse_bytes(bytearray(originals[0]))
        nb, ob = io.BytesIO(_read_bytes(path)), io.BytesIO(bytes(originals[0]))

        def shapes(sk, buf):
            out = {}
            for m in sk.meshes:
                with contextlib.redirect_stdout(io.StringIO()):
                    raw = m.extract_mesh_file(buf)
                    out[m.name] = [tuple(round(c, 4) for p in (l.get_vertex_positions(raw) if l.vertex_count else []) for c in p)
                                   for l in m.lods]
            return out
        return shapes(new, nb) != shapes(old, ob)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] shape not compared: {e}")
        return True


def write_file_id(path, originals, have_original=True):
    """A model whose shape changed gets a new file ID (bytes 8-11, v15+): the game pairs a model with
    its baked ray-tracing data (baked_raytracing/bvh/.../<model path>.mbvh) by that ID - each holds
    its model's ID at byte 8 (475 of 475 paired: amt_mmb_twins_scan) - and data made from another
    shape must not be paired with it. The new ID is made from the file's contents (the same shape
    exported again gets the same ID), and is never 0 or the original's ID. The original is the first of
    `originals` (the game's copy); a model with that shape keeps its
    ID. Without the game's copy (have_original False) nothing tells a model edited before -
    by hand, another tool, an older version - from the game's own: its ID may be the original's while
    its shape isn't. So it always gets an ID made from its contents. -> (old ID, new ID) when it
    changed, else None."""
    data = bytearray(_read_bytes(path))
    if data[:3] != b"MMB" or data[3] < 15 or len(data) < 12:
        return None
    if have_original and not shape_changed(path, list(originals)[:1]):
        return None
    orig = bytes(originals[0][8:12]) if originals and len(originals[0]) >= 12 and originals[0][3] >= 15 else None
    old = bytes(data[8:12])
    h = zlib.crc32(bytes(data[:8]) + bytes(4) + bytes(data[12:])) & 0xFFFFFFFF
    # (with an original, never its ID; without one, the ID before export may be one this tool made
    # from these same contents, which it keeps - so the same shape exported again keeps its ID)
    while h == 0 or (have_original and pack("<I", h) == orig):
        h = (h * 2654435761 + 1) & 0xFFFFFFFF
    new = pack("<I", h)
    if new == old:
        return None
    data[8:12] = new
    with open(path, "wb") as fh:
        fh.write(data)
    return old.hex(), new.hex()


def _mesh_points(data_io, m):
    raw = m.extract_mesh_file(data_io)
    return [l.get_vertex_positions(raw) if l.vertex_count else [] for l in m.lods]


def stale_lods_in_file(asset, path, originals=None):
    """Meshes whose lower LODs in the file are the original model's while its LOD0 is another: a file
    exported before LODs followed LOD0, with a replaced LOD0 and the old model's LODs. Told against
    the original (original_models): a lower LOD that fit the original's LOD0 and is far from the
    file's (see _left_over). With no original to compare with, nothing is changed. -> {mesh index}."""
    P = _pkg()
    out = set()
    cands = original_models(path) if originals is None else originals
    if not cands:
        return out
    with contextlib.redirect_stdout(io.StringIO()):
        cur_io = P.get_merged_mmb(path)
        origs = []
        for b in cands:
            try:
                origs.append((parse_bytes(b), io.BytesIO(b)))
            except Exception:                  # noqa: BLE001
                continue
    for m in asset.meshes:
        if len(m.lods) < 2 or m.zeroed_out_in_mmb or m.name.endswith(CLOTH_SUFFIXES) or not m.lods[0].vertex_count:
            continue
        with contextlib.redirect_stdout(io.StringIO()):
            cur = _mesh_points(cur_io, m)
        if not _plausible(cur[0]):
            continue
        size = max(_dims(cur[0])[0]) or 1.0
        kd = None
        for sk, o_io in origs:
            om = next((x for x in sk.meshes if x.name == m.name and len(x.lods) == len(m.lods)), None)
            if om is None or not om.lods[0].vertex_count:
                continue
            with contextlib.redirect_stdout(io.StringIO()):
                orig = _mesh_points(o_io, om)
            if not _plausible(orig[0]) or orig[0] == cur[0]:
                continue                       # (LOD0 as the original's: its LODs are its own)
            osize = max(_dims(orig[0])[0]) or 1.0
            okd = _kd(orig[0])
            for li in range(1, len(m.lods)):
                if not cur[li] or not _plausible(cur[li]):
                    continue
                if kd is None:
                    kd = _kd(cur[0])
                if _left_over(_shape_to(cur[li], kd, size), _shape_to(cur[li], okd, osize)):
                    out.add(m.index)
                    break
            if m.index in out:
                break
    return out


def stale_lod_meshes(asset, path):
    """Meshes with a LOD0 object in the scene changed from the file's (already in export space) and
    other LODs that aren't in the scene: those LODs, made for the file's LOD0, are left over when they
    no longer fit the new LOD0 (_left_over: far from it, and much farther than from the file's
    LOD0). -> {mesh index}."""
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
        new0 = [tuple(v.co) for v in o0.data.vertices]
        size = max(_dims(new0)[0]) or 1.0
        kd = _kd(new0)
        with contextlib.redirect_stdout(io.StringIO()):
            if merged is None:
                merged = P.get_merged_mmb(path)
            pts = _mesh_points(merged, m)
        if not _plausible(pts[0]):
            continue
        fsize = max(_dims(pts[0])[0]) or 1.0
        fkd = _kd(pts[0])
        for li in missing:
            if not pts[li] or not _plausible(pts[li]):
                continue
            if _left_over(_shape_to(pts[li], kd, size), _shape_to(pts[li], fkd, fsize)):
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
    data = bytearray(_read_bytes(path))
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


def lod_layout_problems(data, sk=None, tight=None):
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
            # (and with the smallest gaps that do it: every model in the game, amt_mmb_format_scan Dec
            # 2026 - an export that left a LOD longer than its data, the rest holding stale indices,
            # was laid out again)
            if tight is None or m.index not in tight:
                continue                       # (the gap lengths: only for meshes this export wrote)
            vend = l.vertex_data_offset_a + l.vertex_count * vs
            iend = l.face_block_offset + l.index_count * w
            if ns and l.vertex_data_offset_b - vend != (-vend) % ns:
                out.append((m.name, l.index, "gap before the second stream"))
            if vs and l.vertex_data_offset_a + l.data_size - iend != (-iend) % vs:
                out.append((m.name, l.index, "gap after the indices"))
    return out


def fix_index_width(path, force=(), tight=()):
    """One index width per mesh, and every LOD's data laid out as the game lays it out.

    Width: the game reads a mesh's index width from a flag in its header (the word before the vertex
    total; 0 with 16-bit LODs and 1 with 32-bit ones on all 93,358 game meshes, never mixed), so a
    mesh whose LOD0 went past 65,535 vertices while its smaller LODs stayed 16-bit has every LOD
    widened to 32-bit and the flag set. `force`: mesh indices to widen regardless.
    Layout: see lod_layout_problems(); a mesh that breaks it is re-laid.
    -> [names of the meshes rewritten]."""
    data = bytearray(_read_bytes(path))
    sk = parse_bytes(data)
    widen = {}
    for m in sk.meshes:
        w = {l.index: _index_width(l) for l in m.lods}
        if (4 in w.values() or m.index in set(force)) and 2 in w.values():
            widen[m.index] = {li for li, x in w.items() if x == 2}
    bad = {n for n, _l, _w in lod_layout_problems(data, sk, set(tight))}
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

    # (the padding the file already uses: the game's u16 0x7FFA, or 0xFF in its development files)
    pad = PAD
    for m in sk.meshes:
        for l in m.lods:
            g0 = l.data_offset + l.vertex_count * m.vertex_stride
            g1 = l.data_offset + (l.vertex_data_offset_b - l.vertex_data_offset_a)
            if l.data_size and g1 > g0:
                if set(data[g0:g1]) == {0xFF}:
                    pad = b"\xff\xff"
                break
        else:
            continue
        break

    def fill(n):
        return (pad * (n // 2 + 1))[:n]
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
            p = l.start_offset + (4 if sk.version == 11 else 0)    # (v11 records have a word after the vertex count)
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
    left = [x for x in lod_layout_problems(out, check, set(todo)) if x[0] in {sk.meshes[i].name for i in todo}]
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
    data = bytearray(_read_bytes(path))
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
                ML.check_section(enc, Pn, T, max(float(np.abs(Pn).max()), 1e-6) * 2e-4,
                                 stream0=s0, vs=m.vertex_stride, stream1=s1, ns=m.normals_stride,
                                 pos_size=12 if m.position_type == 1 else 8, vertex_bone=bone,
                                 bone_count=len(m.mesh_bones) if raw is not None else None)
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


def _file_pad(data, sk):
    """What the file fills its LOD data gaps with: the game's u16 0x7FFA, or 0xFF (its development
    files) - read from the first gap it has, before a second stream or after the indices."""
    for m in sk.meshes:
        for l in m.lods:
            if not l.data_size:
                continue
            w = _index_width(l) or 2
            g0 = l.data_offset + l.vertex_count * m.vertex_stride
            g1 = l.data_offset + (l.vertex_data_offset_b - l.vertex_data_offset_a)
            e0 = l.data_offset + (l.face_block_offset - l.vertex_data_offset_a) + l.index_count * w
            e1 = l.data_offset + l.data_size
            for a, b in ((g0, g1), (e0, e1)):
                if 0 < b - a <= 64:
                    return b"\xff\xff" if set(data[a:b]) == {0xFF} else PAD
    return PAD


def lod_streams(data, m, l):
    """A LOD as set_lods takes it: (vertex count, index count, first stream, second stream, index
    bytes, index width)."""
    _P, _T, s0, s1 = lod_raw(data, m, l)
    w = _index_width(l) or 2
    bi = l.data_offset + (l.face_block_offset - l.vertex_data_offset_a)
    return l.vertex_count, l.index_count, s0, s1, bytes(data[bi:bi + l.index_count * w]), w


def set_lods(path, mesh_index, streams):
    """Writes one mesh's LODs anew: `streams` is its LODs from the first, each as lod_streams() gives
    one (LODs the mesh keeps: read from the file; new ones: from wherever they were encoded). LOD
    records are added or removed to fit, the LODs' data laid out as the game lays it out, and what
    hangs on the LOD count follows.

    The layout (every model in the game, amt_mmb_catalogue Dec 2026): a mesh's LOD data is one chain,
    smallest LOD first, each LOD's three stream offsets counted along it, every stream starting on a
    multiple of its stride, the gaps filled as the file fills them. In the file the mesh's last LOD
    sits inside the header; the others all inside it too when they are small (64 KB together), else
    all after it. One LOD: map 00 00 00 F0 (v11: all 0), flag bit 4 clear, ray-tracing LOD offset 0.
    Cluster data of the LODs kept stays; a new LOD has none until rebuild_cluster_data makes it.
    The result is read back and compared before anything is written. -> the mesh's name."""
    data = bytearray(_read_bytes(path))
    with contextlib.redirect_stdout(io.StringIO()):
        sk = parse_bytes(data)
    m = sk.meshes[mesh_index]
    n, k = len(m.lods), len(streams)
    if not n or not 1 <= k <= 7:
        raise ValueError(f"{m.name}: a mesh has 1 to 7 LODs")
    v11 = 4 if sk.version == 11 else 0          # (v11 records have a word after the vertex count)
    rec = (40 if v11 else 36) + (28 if m.lod_info_type == 2 else 0)
    vs, ns = m.vertex_stride, m.normals_stride
    size = unpack("<I", data[4:8])[0]
    blocks = sorted((l.data_offset, l.data_size, mm.index, l.index) for mm in sk.meshes for l in mm.lods if l.data_size)
    if not blocks:
        raise ValueError("the model has no LOD data")
    hdr_end = blocks[0][0]
    pos = hdr_end
    for a, sz, _mi, _li in blocks:               # (the LOD data must tile: nothing between the blocks)
        if a != pos or (a < size < a + sz):
            raise ValueError("the model's LOD data isn't laid out block after block")
        pos = a + sz
    secs = _sec_blocks(data, sk)
    for a, sz, _mi, _li in secs:
        if a != pos:
            raise ValueError("the model's cluster data isn't laid out block after block")
        pos = a + sz
    if pos != len(data):
        raise ValueError("the model has bytes after its last block")
    # ---- the chain: smallest LOD first
    wide = any(st[5] == 4 for st in streams) or any(st[0] > 65535 for st in streams)
    fill = _file_pad(data, sk)
    lay = {}                                     # LOD -> (block, A, B, C, width)
    run = 0
    for j in range(k - 1, -1, -1):
        vc, ic, s0, s1, idx, w = streams[j]
        if len(s0) != vc * vs or len(s1) != vc * ns or len(idx) != ic * w:
            raise ValueError(f"{m.name}: LOD{j}'s data doesn't fit its counts")
        if wide and w == 2:                      # (one index width a mesh: see fix_index_width)
            idx = pack("<%dI" % ic, *unpack("<%dH" % ic, idx))
            w = 4
        g1 = (-(run + len(s0))) % ns if ns else 0
        b_off = run + len(s0) + g1
        c_off = b_off + len(s1)
        if c_off % w:
            raise ValueError(f"{m.name}: LOD{j}'s streams don't end on an index boundary")
        blk = s0 + (fill * (g1 // 2 + 1))[:g1] + s1 + idx
        g2 = (-(run + len(blk))) % vs if vs else 0
        blk += (fill * (g2 // 2 + 1))[:g2]
        lay[j] = (blk, run, b_off, c_off, w)
        run += len(blk)
    # ---- where the blocks go: the mesh's last LOD in the header, the rest as the mesh has them
    # (the game keeps a mesh wholly in the header while its LODs before the last come to about 64 KB:
    # the largest such mesh in 234 models has 64,968 bytes there, the smallest split one 64,680)
    all_hdr = k == 1 or sum(len(lay[j][0]) for j in range(k - 1)) <= 65536
    in_hdr, out_hdr, seen_h, seen_a = [], [], False, False
    for a, sz, mi, li in blocks:
        if mi == mesh_index:
            if a < size and not seen_h:
                in_hdr.append(None)
                seen_h = True
            elif a >= size and not seen_a:
                out_hdr.append(None)
                seen_a = True
            continue
        (in_hdr if a < size else out_hdr).append((mi, li, bytes(data[a:a + sz])))
    if not seen_h:
        in_hdr.append(None)
    if not seen_a:
        out_hdr.append(None)
    mine_h = list(range(k - 1, -1, -1)) if all_hdr else [k - 1]
    mine_a = [] if all_hdr else list(range(k - 2, -1, -1))
    delta = (k - n) * rec
    at_of, body, pos = {}, bytearray(), hdr_end + delta
    for region, own in ((in_hdr, mine_h), (out_hdr, mine_a)):
        for it in region:
            for mi, li, b in ([(mesh_index, j, lay[j][0]) for j in own] if it is None else [it]):
                at_of[(mi, li)] = pos
                body += b
                pos += len(b)
        if region is in_hdr:
            new_size = pos
    sec_at = {}
    for a, sz, mi, li in secs:
        if mi == mesh_index and li >= k:
            continue
        sec_at[(mi, li)] = pos
        body += data[a:a + sz]
        pos += sz
    # ---- the header
    head = bytearray(data[:hdr_end])
    for mm in sk.meshes:
        for l in mm.lods:
            key = (mm.index, l.index)
            if key in at_of and mm.index != mesh_index:
                head[l.start_offset + v11 + 24:l.start_offset + v11 + 28] = pack("<I", at_of[key])
            if key in sec_at:
                head[l.start_offset + v11 + 56:l.start_offset + v11 + 60] = pack("<I", sec_at[key])
    p0 = m.lods[0].start_offset
    recs = bytearray()
    for j in range(k):
        blk, a_off, b_off, c_off, w = lay[j]
        vc, ic = streams[j][0], streams[j][1]
        if j < n:
            r_ = bytearray(head[m.lods[j].start_offset:m.lods[j].start_offset + rec])
        else:
            r_ = bytearray(rec)                  # (a new LOD: no switch value, no cluster data yet)
        r_[0:4] = pack("<I", vc)
        if v11:
            r_[4:8] = pack("<I", a_off // vs if vs else 0)     # (its first vertex: the vertex offset, in vertices)
        r_[v11 + 4:v11 + 32] = pack("<7I", ic, c_off // w, a_off, b_off, c_off, at_of[(mesh_index, j)], len(blk))
        recs += r_
    fa = _flag_at(m)
    tf = _tail_fields(data, sk, m)
    if tf:
        head[tf[1]:tf[1] + 16] = pack("<4I", 1 if wide else 0, sum(st[0] for st in streams), sum(st[1] for st in streams),
                                      sum(len(lay[j][0]) for j in range(k)))
        if sk.version == 17:
            wv = unpack("<I", head[tf[1] + 16:tf[1] + 20])[0]
            head[tf[1] + 16:tf[1] + 20] = pack("<I", 0 if k == 1 else min(wv, k - 1))
    head[p0 - 5] = k
    if k == 1:
        head[p0 - 4:p0] = bytes(4) if v11 else _lod_map(1, 0)
        head[fa] = head[fa] & ~4 & 0xFF
    elif k != n:                                 # (each level its own LOD; the count follows in write_lod_maps)
        head[p0 - 4:p0] = _lod_map(k) if (v11 or head[fa] & 4) else _lod_map(k, 0)
    head[4:8] = pack("<I", new_size)
    out = head[:p0] + recs + head[p0 + n * rec:] + body
    with contextlib.redirect_stdout(io.StringIO()):
        check = parse_bytes(out)
    if [x.name for x in check.meshes] != [x.name for x in sk.meshes] or len(check.meshes[mesh_index].lods) != k:
        raise ValueError("the LODs didn't read back: file left as it was")
    for mm, c in zip(sk.meshes, check.meshes):
        if mm.index == mesh_index:
            for j, l in enumerate(c.lods):
                got = lod_streams(out, c, l)
                want_idx = lay[j][0][lay[j][3] - lay[j][1]:lay[j][3] - lay[j][1] + got[1] * got[5]]
                if got[:4] != tuple(streams[j][:4]) or got[4] != want_idx:
                    raise ValueError(f"{mm.name}: LOD{j} didn't read back the same: file left as it was")
        else:
            for l, q in zip(mm.lods, c.lods):
                if bytes(data[l.data_offset:l.data_offset + l.data_size]) != bytes(out[q.data_offset:q.data_offset + q.data_size]):
                    raise ValueError(f"{mm.name}: its LOD data moved wrongly: file left as it was")
    bad = [x for x in lod_layout_problems(out, check, {mesh_index}) if x[0] == m.name]
    if bad:
        raise ValueError(f"the LOD layout isn't the game's ({bad[:2]}): file left as it was")
    with open(path, "wb") as fh:
        fh.write(out)
    try:                                         # (a mesh's bounds hold every LOD's vertices)
        write_bounds(path, mesh_index)
    except Exception as e:                       # noqa: BLE001
        print(f"[AFoPMT] bounds of {m.name} not re-measured: {e}")
    return m.name


STANDARD_LODS = 4            # LOD0 to LOD3: what a mesh with LODs has (16,251 of v17's 19,827 rigid ones)


def refresh_mesh(asset, path, index):
    """The loaded model's mesh `index` made what the file now holds (its LOD records changed)."""
    with contextlib.redirect_stdout(io.StringIO()):
        nm = parse_bytes(_read_bytes(path)).meshes[index]
    old = asset.meshes[index]
    nm.parent_sk_mesh = asset
    for a, b in zip(nm.lods, old.lods):
        a.blender_obj_name = getattr(b, "blender_obj_name", None)
    for k in ("zeroed_out_in_session", "zeroed_out_in_mmb"):
        if hasattr(old, k):
            setattr(nm, k, getattr(old, k))
    asset.meshes[index] = nm
    _sync_offsets(asset, path)
    return nm


def encode_lod(mod_file, asset, index, obj):
    """A LOD's data as the exporter writes `obj` (triangulated, in export space) for mesh `index`:
    written as the mesh's first LOD into a scratch copy of the file, and read from there - the
    exporter's own encoding, in the mesh's own vertex layout. -> streams for set_lods()."""
    import shutil
    P = _pkg()
    sw = _bpy().context.scene.SWOMT
    scratch = mod_file + ".amt_lod"
    keep_path = sw.get("AssetPath", "")
    m = asset.meshes[index]
    keep_name = m.lods[0].blender_obj_name
    shutil.copyfile(mod_file, scratch)
    try:
        m.lods[0].blender_obj_name = obj.name
        sw["AssetPath"] = scratch
        with contextlib.redirect_stdout(io.StringIO()):
            P.BME._write_mod_file(edited_lod_index_per_mesh={index: 0}, out_path=scratch, src_path=scratch)
        data = _read_bytes(scratch)
        with contextlib.redirect_stdout(io.StringIO()):
            sk = parse_bytes(data)
        return lod_streams(data, sk.meshes[index], sk.meshes[index].lods[0])
    finally:
        sw["AssetPath"] = keep_path
        m.lods[0].blender_obj_name = keep_name
        _sync_offsets(asset, mod_file)
        for f in (scratch, scratch + ".bak"):
            try:
                os.remove(f)
            except OSError:
                pass


def standard_lods(mod_file, asset, index, compute_normals=False):
    """Mesh `index` written with LOD0 to LOD3 (STANDARD_LODS): LODs past the fourth are taken out;
    LODs it lacks are added - from the scene's <mesh>_LOD<n> object where there is one, else made from
    its LOD0 object with Decimate (50%, 25%, 12%; a small mesh keeps the LOD0 geometry). -> a line, or
    None when it has four already."""
    bpy = _bpy()
    P = _pkg()
    m = refresh_mesh(asset, mod_file, index)
    n = len(m.lods)
    if n == STANDARD_LODS or not m.lods or not m.lods[0].data_size:
        return None
    if n > STANDARD_LODS:
        drop_lods(mod_file, [index], keep=STANDARD_LODS)
        refresh_mesh(asset, mod_file, index)
        return f"'{m.name}': written with LOD0 to LOD3 (it had {n} LODs)"
    o0 = bpy.data.objects.get(m.lods[0].blender_obj_name or f"{m.name}_LOD0")
    if o0 is None or o0.type != 'MESH' or not len(o0.data.vertices):
        return None
    data = _read_bytes(mod_file)
    streams = [lod_streams(data, m, l) for l in m.lods]
    made, by_hand = 0, 0
    for li in range(n, STANDARD_LODS):
        hand = bpy.data.objects.get(f"{m.name}_LOD{li}")
        if hand is not None and (hand.type != 'MESH' or not len(hand.data.vertices)):
            hand = None
        t = make_lod_object(hand or o0, (hand or o0).data, f"{m.name}_LOD{li}_amt", li if hand is None else 0,
                            None if hand is not None else lod_ratio(m, li))
        try:
            was = t.data
            P.BME._triangulate_object(t, compute_normals=compute_normals)
            if t.data is not was and was.users == 0:
                bpy.data.meshes.remove(was)
            to_export_space(t, asset)
            if not t.data.uv_layers:
                t.data.uv_layers.new(name="UVMap")
            st = encode_lod(mod_file, asset, index, t)
        finally:
            remove_temp(t)
        if hand is None and (st[0] > streams[-1][0] or st[1] > streams[-1][1]):
            st = streams[-1]                   # (it didn't come out smaller - thin or scattered geometry: the LOD before it again)
        streams.append(st)
        made += hand is None
        by_hand += hand is not None
    set_lods(mod_file, index, streams)
    refresh_mesh(asset, mod_file, index)
    return (f"'{m.name}': written with LOD0 to LOD3 (it had {n}: "
            + ", ".join(x for x in (f"{made} made from its LOD0" if made else "", f"{by_hand} from the scene's LOD objects" if by_hand else "") if x) + ")")


def drop_lods(path, mesh_indices, keep=1):
    """The given meshes written with their first `keep` LODs only (see set_lods): one LOD, shown at
    every distance, or the standard four of a mesh that has more. Cloth meshes should not be given
    (their .mcloth has rows per LOD). -> [names of the meshes changed]."""
    done = []
    for mi in sorted(set(mesh_indices or ())):
        data = _read_bytes(path)
        with contextlib.redirect_stdout(io.StringIO()):
            sk = parse_bytes(data)
        if not 0 <= mi < len(sk.meshes):
            continue
        m = sk.meshes[mi]
        if len(m.lods) <= keep or not m.lods[0].data_size:
            continue
        done.append(set_lods(path, mi, [lod_streams(data, m, l) for l in m.lods[:keep]]))
    return done


def drop_cluster_data(path, mesh_indices=None):
    """Makes type-2 meshes plain (type 0): their 28 extra bytes per LOD record and their cluster
    blocks are removed, every offset after a removal moved. `mesh_indices`: which meshes (None =
    all). When the file's cluster blocks don't tile the end of the file (their offsets are out of
    step), every type-2 mesh is made plain and the whole cluster section dropped - nothing in it
    can be trusted. -> [names of the meshes made plain]."""
    data = bytearray(_read_bytes(path))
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
    data = _read_bytes(path)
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
        # (what was cut before o - also the first part of a cut that runs across o: the end of the
        # file's first part, when a dropped mesh's LOD data there is followed directly by its clusters)
        return o - sum(min(b, o) - a for a, b in merged if a < o)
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


def _cloth_names(path, sk):
    """The meshes a cloth model can't lose: its cloth meshes, and whatever else its .mcloth names."""
    out = {m.name for m in sk.meshes if m.name.endswith(CLOTH_SUFFIXES)}
    if not out:
        return out
    from . import mcloth as MC
    src = MC.source_path(path)
    if src:
        try:
            blob = _read_bytes(src)
            out |= {m.name for m in sk.meshes if m.name.encode("latin-1", "replace") + b"\0" in blob}
        except OSError:
            pass
    return out


def drop_deleted(asset, path):
    """After an export: every mesh that was in the scene and has no object there any more is taken
    out of the model file (a mesh whose object is still there, empty, stays as a mesh that draws
    nothing). A cloth model keeps its cloth meshes, and any other its .mcloth names. -> [lines]."""
    bpy = _bpy()
    del last_dropped[:]
    coll = _collection(asset)
    imported = set(coll.get(IMPORTED_KEY, [])) if coll is not None else set()
    if not imported or not os.path.isfile(path):
        return []
    data = _read_bytes(path)
    sk = parse_bytes(data)
    held = _cloth_names(path, sk)              # (the .mcloth finds its meshes by name: those stay)
    extra = {m.name: lod_object_names(m) for m in asset.meshes}
    kept = {asset.meshes[i].name for i in left_as_is if i < len(asset.meshes)}
    gone = []
    for m in sk.meshes:
        if m.name not in imported or m.name in kept or m.name in held:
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
