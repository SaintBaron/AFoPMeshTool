"""Stream-0 vertex rows read and written from the mesh's own vertex declaration.

Ported from the upstream tool (refactor-dev v0.1.139: formats/mmb.py and mesh_pipeline/exporter.py).
The older code here guessed the layout of positions, weights and bone indices from the row size
(with byte probes to tell the 32-byte variants apart); the declaration in the mesh header says
exactly what each row holds, so every layout the game uses is handled the same way and bytes the
tool doesn't mean to change are carried over from the source row.

Each entry point falls back to the older per-size code when a declaration can't be used (a format
not in the table, or the v11 header), so nothing that worked before stops working.
"""
import math
from struct import pack, unpack

import bpy

# format -> (struct code, components, bytes); exact on 93,603 game meshes (mmb_scan3)
LAYOUTS = {
    5: ('f', 4, 16), 6: ('f', 3, 12), 8: ('f', 2, 8),
    11: ('h', 4, 8), 14: ('B', 4, 4), 15: ('B', 4, 4),
    18: ('H', 2, 4), 19: ('h', 2, 4), 60: ('H', 4, 8),
    61: ('b', 4, 4),
}


class Unsupported(ValueError):
    """The declaration can't drive this mesh: the caller uses the older code."""


def _pkg():
    import sys
    return sys.modules[__package__]


def parse_declaration(raw_values):
    offsets = {0: 0, 1: 0}
    known = {0: True, 1: True}
    out = []
    for value in raw_values:
        stream = (value >> 31) & 1
        fmt = value & 0xFFFF
        layout = LAYOUTS.get(fmt)
        out.append({'stream': stream, 'set': (value >> 24) & 0x7F, 'semantic': (value >> 16) & 0xFF,
                    'format': fmt, 'offset': offsets[stream] if known[stream] else None,
                    'size': layout[2] if layout else None})
        if layout is None:
            known[stream] = False
        elif known[stream]:
            offsets[stream] += layout[2]
    return out


def read_format(buffer, offset, fmt):
    code, count, size = LAYOUTS[fmt]
    if offset is None or offset < 0 or offset + size > len(buffer):
        raise ValueError(f"vertex format {fmt} is outside its row")
    return list(unpack(f'<{count}{code}', buffer[offset:offset + size]))


def pack_format(fmt, values):
    code, count, _size = LAYOUTS[fmt]
    values = list(values[:count]) + [0] * max(0, count - len(values))
    if code != 'f':
        low, high = {'b': (-128, 127), 'B': (0, 255), 'h': (-32768, 32767), 'H': (0, 65535)}[code]
        values = [max(low, min(high, int(round(v)))) for v in values]
    return pack(f'<{count}{code}', *values)


def weight_scale(fmt):
    if fmt == 14:
        return 255
    if fmt in (11, 19):
        return 32767
    raise Unsupported(f"unsupported BLENDWEIGHT format {fmt}")


# ---- on the mesh ------------------------------------------------------------------------------------
def vertex_elements(mesh):
    el = getattr(mesh, "_amt_elements", None)
    if el is None:
        el = mesh._amt_elements = parse_declaration(getattr(mesh, "vertex_decl_raw", None) or [])
    return el


def elements(mesh, semantic, stream=None):
    return [e for e in vertex_elements(mesh) if e['semantic'] == semantic and (stream is None or e['stream'] == stream)]


def influence_capacity(mesh):
    w, i = elements(mesh, 2, 0), elements(mesh, 3, 0)
    if any(e['format'] not in LAYOUTS for e in w + i):
        raise Unsupported("skinning format not in the table")
    icap = sum(LAYOUTS[e['format']][1] for e in i)
    if not w:
        return 1 if icap else 0
    return min(sum(LAYOUTS[e['format']][1] for e in w), icap)


def _plan(mesh):
    """Checks the stream-0 declaration and returns (position, weight elements, index elements,
    weight scale). Raises Unsupported when it can't drive reading or writing."""
    stride = mesh.vertex_stride
    el0 = [e for e in vertex_elements(mesh) if e['stream'] == 0]
    if not el0:
        raise Unsupported("no declaration")
    for e in el0:
        layout = LAYOUTS.get(e['format'])
        if layout is None or e['offset'] is None or e['offset'] + layout[2] > stride:
            raise Unsupported(f"semantic {e['semantic']} format {e['format']} not usable")
    if sum(LAYOUTS[e['format']][2] for e in el0) != stride:
        raise Unsupported("declaration doesn't fill the row")
    pos = elements(mesh, 0, 0)
    if len(pos) != 1 or pos[0]['format'] not in (5, 6, 11):
        raise Unsupported("position element not usable")
    key = lambda e: (e['set'], e['offset'])
    we = sorted(elements(mesh, 2, 0), key=key)
    ie = sorted(elements(mesh, 3, 0), key=key)
    scale = None
    if we:
        scales = {weight_scale(e['format']) for e in we}
        if len(scales) != 1:
            raise Unsupported("mixed weight formats")
        scale = scales.pop()
        if not ie:
            raise Unsupported("weights without bone indices")
    if any(e['format'] not in (15, 18, 60) for e in ie):
        raise Unsupported("bone index format not usable")
    return pos[0], we, ie, scale


def get_bone_weights(lod, raw_mesh_file):
    mesh = lod.parent_mesh
    _pos, we, ie, _scale = _plan(mesh)
    stride = mesh.vertex_stride
    raw_mesh_file.seek(lod.vertex_data_offset_a)
    block = raw_mesh_file.read(lod.vertex_count * stride)
    if len(block) != lod.vertex_count * stride:
        raise Unsupported("vertex block is short")
    out = []
    for vi in range(lod.vertex_count):
        row = vi * stride
        weights, indices = [], []
        for e in we:
            s = weight_scale(e['format'])
            weights.extend(v / s for v in read_format(block, row + e['offset'], e['format']))
        for e in ie:
            indices.extend(int(v) for v in read_format(block, row + e['offset'], e['format']))
        combined = {}
        if not we:
            if indices:
                combined[indices[0]] = 1.0
        else:
            for w, i in zip(weights, indices):
                if w > 0.0:
                    combined[i] = combined.get(i, 0.0) + w
        out.append(combined)
    return out


def max_weights(mesh, obj=None):
    """Influences per vertex to write: what the declaration holds, capped by what the source model
    used (noted on the object at import; e.g. the banshee declares eight lanes and uses six)."""
    cap = influence_capacity(mesh)
    if obj is not None:
        lim = obj.get("mmb_source_influence_limit")
        if isinstance(lim, int) and lim > 0:
            return min(cap, lim)
    return cap


def _source_rows(mesh, lod_index, stride):
    """The LOD's stream-0 rows as the source file has them. Counts and offsets are read from the
    file itself: the model in memory may already describe what this export wrote for another LOD."""
    SWOMT = bpy.context.scene.SWOMT
    lod = mesh.lods[lod_index]
    fo = getattr(lod, "lod_field_offset", 0)
    with open(SWOMT.AssetPath, 'rb') as f:
        data = f.read()
    try:
        count = unpack('<I', data[lod.start_offset:lod.start_offset + 4])[0]
        data_offset = unpack('<I', data[lod.data_offset_file_pos:lod.data_offset_file_pos + 4])[0]
        voa = unpack('<I', data[lod.start_offset + fo + 12:lod.start_offset + fo + 16])[0]
        higher = sum(unpack('<I', data[mesh.lods[li].data_offset_file_pos + 4:mesh.lods[li].data_offset_file_pos + 8])[0]
                     for li in range(lod_index + 1, len(mesh.lods)))
    except Exception as e:                     # noqa: BLE001
        raise Unsupported(f"source rows not readable: {e}")
    start = data_offset + voa - higher
    end = start + count * stride
    if start < 0 or end > len(data) or count > 50_000_000:
        raise Unsupported("source rows are outside the file")
    block = data[start:end]
    return [block[i * stride:(i + 1) * stride] for i in range(count)]


def _rows_are_the_objects(obj, mesh, lod_index):
    """Whether the file's rows for this LOD are still the ones the object was read from (see
    scene_sync.mark_imported: the object carries its LOD's signature from then)."""
    try:
        from . import scene_sync as S
        mark = obj.get(S.PRINT_KEY)
        if not mark or obj.get(S.EXPORTED_KEY):
            return False
        buf = _pkg().get_merged_mmb(bpy.context.scene.SWOMT.AssetPath).getvalue()
        return str(mark).split("/")[-1] == S._lod_signature(buf, mesh.lods[lod_index])
    except Exception:                          # noqa: BLE001
        return False


def write_vertices(file, mesh, lod_index=0):
    """Writes the LOD's stream-0 rows from the scene object. Raises Unsupported (before anything is
    written) when the declaration can't drive it."""
    P = _pkg()
    BME = P.BME
    obj = BME.find_object_by_name(mesh.name + f"_LOD{lod_index}")
    if not obj:
        return
    position, we, ie, wscale = _plan(mesh)
    lod = mesh.lods[lod_index]
    data = obj.data
    stride = mesh.vertex_stride
    wcap = sum(LAYOUTS[e['format']][1] for e in we)
    capacity_all = influence_capacity(mesh)

    mesh_bones = list(mesh.mesh_bones.keys())
    name_to_slot = {}
    for slot, si in enumerate(mesh_bones):
        if si < len(P.asset.bones):
            name_to_slot[P.asset.bones[si].name] = slot
    vg_slot = {g.index: name_to_slot[g.name] for g in obj.vertex_groups if g.name in name_to_slot}
    if not vg_slot and obj.vertex_groups:
        import re
        print(f"[AFoPMT] WARNING: No vertex groups on '{obj.name}' matched bone names in mesh '{mesh.name}'. "
              f"Attempting index-based fallback mapping.")
        for g in obj.vertex_groups:
            m = re.search(r'(\d+)$', g.name)
            slot = int(m.group(1)) if m else g.index
            if slot < len(mesh_bones):
                vg_slot[g.index] = slot

    src_li = obj.get('mmb_lod_source', lod_index)
    if not isinstance(src_li, int) or not 0 <= src_li < len(mesh.lods):
        src_li = lod_index
    # Source rows only carry over bytes this writer doesn't set (unused index lanes, a fourth float).
    # When they can't be read - the source LOD was already rewritten with another size in this
    # export, or the model is being built from the scene - rows start empty instead.
    try:
        rows = _source_rows(mesh, src_li, stride)
    except (Unsupported, OSError, ValueError):
        rows = []
    order = data.attributes.get("mmb_vertex_order")
    # A source row is 'the same vertex' only while the file still holds, for that LOD, the bytes this
    # object was read from. After an export has rewritten the LOD (other vertices, another order) the
    # object's vertex numbers and the order noted at import say nothing about the file's rows: taking
    # them anyway mixed other vertices' position scales and spare bytes in, differently each export.
    if rows and not _rows_are_the_objects(obj, mesh, src_li):
        rows, order = [], None
    n_src = len(rows)
    rewrite_weights = (bpy.context.scene.SWOMT.export_weights or len(data.vertices) != lod.vertex_count
                       or not rows)
    # (a from-scratch replacement has no attribute: index i is not 'the same vertex' then)
    by_index = order is None and len(data.vertices) == n_src and src_li == lod_index

    out = []
    for vi, v in enumerate(data.vertices):
        si = None
        if order is not None:
            c = order.data[vi].value
            if 0 <= c < n_src:
                si = c
        elif by_index and vi < n_src:
            si = vi
        row = bytearray(rows[si]) if si is not None else bytearray(stride)

        co = BME.convert_coordinate(v.co)
        if not all(math.isfinite(c) for c in co):
            raise ValueError(f"'{mesh.name}' vertex {vi} has a non-finite position")
        pf, po = position['format'], position['offset']
        if pf == 11:
            sscale = read_format(row, po, pf)[3] if si is not None else None
            mx = max(abs(c) for c in co)
            scale = sscale if (sscale and mx <= abs(sscale)) else max(1, int(math.ceil(mx)))
            if abs(scale) > 32767:
                raise ValueError(f"'{mesh.name}' vertex {vi} is beyond what int16 positions hold")
            enc = [int(round(c / scale * 32767)) for c in co] + [scale]
        elif pf == 6:
            enc = list(co)
        else:
            enc = list(co) + [read_format(row, po, pf)[3] if si is not None else 1.0]
        pk = pack_format(pf, enc)
        row[po:po + len(pk)] = pk

        if rewrite_weights and ie:
            raw = [(vg_slot[g.group], g.weight) for g in v.groups if g.group in vg_slot and g.weight > 0.0]
            raw.sort(key=lambda p: p[1], reverse=True)
            if not raw:
                raise Exception(
                    f"'{mesh.name}' LOD{lod_index} has vertices with no bone weights. "
                    f"Assign bone weights to all vertices before exporting.")
            cap = max_weights(mesh, obj) if we else 1
            cap = min(cap, capacity_all) if we else 1
            norm = BME.normalize_weights(raw, cap)
            if wscale == 255:
                pairs = BME.encode_weights_u8(norm)
            elif wscale == 32767:
                pairs = BME.encode_weights_u16(norm)
            else:
                pairs = [(norm[0][0], 1)]
            idx = [p[0] for p in pairs]
            for e in ie:
                n = LAYOUTS[e['format']][1]
                existing = read_format(row, e['offset'], e['format'])
                rep, idx = idx[:n], idx[n:]
                existing[:len(rep)] = rep
                lim = 255 if e['format'] == 15 else 65535
                if any(x < 0 or x > lim for x in existing):
                    raise ValueError(f"'{mesh.name}': bone slot {max(existing)} doesn't fit this mesh's "
                                     f"bone index format (vertex {vi})")
                pk = pack_format(e['format'], existing)
                row[e['offset']:e['offset'] + len(pk)] = pk
            if we:
                ws = [p[1] for p in pairs]
                ws.extend([0] * (wcap - len(ws)))
                cur = 0
                for e in we:
                    n = LAYOUTS[e['format']][1]
                    pk = pack_format(e['format'], ws[cur:cur + n])
                    cur += n
                    row[e['offset']:e['offset'] + len(pk)] = pk
        out.append(bytes(row))
    file.write(b"".join(out))


# ---- hooking in ------------------------------------------------------------------------------------
_installed = False
stats = {"decl_read": 0, "legacy_read": 0, "decl_write": 0, "legacy_write": 0}


def install():
    """Puts the declaration-driven reader and writer in front of the older ones."""
    global _installed
    if _installed:
        return
    P = _pkg()
    LOD = P.SkeletalMeshAsset.Mesh.LOD
    legacy_read = LOD.get_bone_weights
    legacy_write = P.BlenderMeshExporter.write_vertices
    legacy_max = P._max_weights_for_mesh

    def read(self, raw_mesh_file):
        try:
            out = get_bone_weights(self, raw_mesh_file)
            stats["decl_read"] += 1
            return out
        except Unsupported:
            stats["legacy_read"] += 1
            return legacy_read(self, raw_mesh_file)

    def write(file, mesh, lod_index=0):
        try:
            _plan(mesh)
        except Unsupported as e:
            stats["legacy_write"] += 1
            print(f"[AFoPMT] '{mesh.name}': written with the older per-size vertex code ({e})")
            return legacy_write(file, mesh, lod_index)
        stats["decl_write"] += 1
        return write_vertices(file, mesh, lod_index)

    def most(mesh):
        try:
            _plan(mesh)
            return influence_capacity(mesh) or legacy_max(mesh)
        except Unsupported:
            return legacy_max(mesh)

    Mesh = P.SkeletalMeshAsset.Mesh
    Mesh.vertex_elements = property(vertex_elements)
    Mesh.elements = lambda self, semantic, stream=None, semantic_set=None: [
        e for e in vertex_elements(self) if e['semantic'] == semantic
        and (stream is None or e['stream'] == stream) and (semantic_set is None or e['set'] == semantic_set)]
    Mesh.influence_capacity = influence_capacity
    LOD.get_bone_weights = read
    P.BlenderMeshExporter.write_vertices = staticmethod(write)
    P._max_weights_for_mesh = most
    P.decl_legacy = {"read": legacy_read, "write": legacy_write, "max": legacy_max}
    _installed = True
