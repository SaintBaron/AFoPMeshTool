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


_RANGE = {'b': (-128, 127), 'B': (0, 255), 'h': (-32768, 32767), 'H': (0, 65535)}
_STRUCT = {}


def pack_format(fmt, values):
    code, count, _size = LAYOUTS[fmt]
    values = list(values[:count]) + [0] * max(0, count - len(values))
    if code != 'f':
        low, high = _RANGE[code]
        values = [max(low, min(high, int(round(v)))) for v in values]
    st = _STRUCT.get((count, code))
    if st is None:
        import struct
        st = _STRUCT[(count, code)] = struct.Struct(f'<{count}{code}')
    return st.pack(*values)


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
    fast = _bone_weights_at_once(block, lod.vertex_count, stride, we, ie)
    if fast is not None:
        return fast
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


def most_influences(lod, raw_mesh_file):
    """The most lanes any vertex of the LOD uses: a lane counts when it has a weight or names a bone
    other than slot 0 (the header's 'most bone influences'). None when the mesh has no weight lanes
    or the rows can't be read at once."""
    try:
        import numpy as np
    except ImportError:
        return None
    mesh = lod.parent_mesh
    _pos, we, ie, _scale = _plan(mesh)
    if not we or not ie or not lod.vertex_count:
        return None
    stride = mesh.vertex_stride
    raw_mesh_file.seek(lod.vertex_data_offset_a)
    block = raw_mesh_file.read(lod.vertex_count * stride)
    n = lod.vertex_count
    if len(block) != n * stride:
        return None
    for e in list(we) + list(ie):
        code, count, size = LAYOUTS[e['format']]
        if e['offset'] is None or e['offset'] < 0 or e['offset'] + size > stride:
            return None
    R = np.frombuffer(block, np.uint8, n * stride).reshape(n, stride)

    def lanes(e):
        code, count, size = LAYOUTS[e['format']]
        return R[:, e['offset']:e['offset'] + size].copy().view(_NP_CODE[code]).reshape(n, count)
    W = np.concatenate([lanes(e) for e in we], axis=1)
    I = np.concatenate([lanes(e) for e in ie], axis=1)
    k = min(W.shape[1], I.shape[1])
    return int(((W[:, :k] > 0) | (I[:, :k] != 0)).sum(axis=1).max())


_NP_CODE = {'B': '<u1', 'b': '<i1', 'H': '<u2', 'h': '<i2', 'f': '<f4'}


def _bone_weights_at_once(block, n, stride, we, ie):
    """get_bone_weights' result read for all rows at once (each row's lanes are in the same places),
    combined per vertex exactly as row by row. None: read row by row (a lane outside its row - so
    the error is the same as always)."""
    try:
        import numpy as np
    except ImportError:
        return None
    if n <= 0:
        return []
    for e in list(we) + list(ie):
        code, count, size = LAYOUTS[e['format']]
        if e['offset'] is None or e['offset'] < 0 or e['offset'] + size > stride:
            return None
    R = np.frombuffer(block, np.uint8, n * stride).reshape(n, stride)

    def lanes(e):
        code, count, size = LAYOUTS[e['format']]
        return R[:, e['offset']:e['offset'] + size].copy().view(_NP_CODE[code]).reshape(n, count)
    if we:
        W = np.concatenate([lanes(e).astype(np.float64) / weight_scale(e['format']) for e in we], axis=1)
    if ie:
        I = np.concatenate([lanes(e).astype(np.int64) for e in ie], axis=1)
    out = []
    if not we:
        if ie and I.shape[1]:
            out = [{i: 1.0} for i in I[:, 0].tolist()]
        else:
            out = [{} for _ in range(n)]
        return out
    k = min(W.shape[1], I.shape[1]) if ie else 0
    for wr, ir in zip(W[:, :k].tolist(), (I[:, :k] if ie else np.zeros((n, 0), np.int64)).tolist()):
        combined = {}
        for w, i in zip(wr, ir):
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
    _cap_once = None                           # (the object's weight cap: the same for every vertex)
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
            if _cap_once is None:
                _cap_once = min(max_weights(mesh, obj), capacity_all) if we else 1
            cap = _cap_once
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


# ---- the whole row from the declaration (both streams) -------------------------------------------------
# Checked on every model of the game (amt_mmb_format_scan, Dec 2026: 98,210 meshes in 75,304 files): the
# declaration fills both rows exactly in all of them, the position is always stream 0's first element,
# and colour and UV sets come in set order. Normals are int8 x4 (format 61) or float x3 (6); tangents
# int8 x4 (61) or float x4 (5); colours u8 x4 (14); UVs int16 x2 (19) - divided by the mesh's divisor
# for that set (32767 or 4096) - or float x2 (8, divisor 0). The sizes the older code went by didn't
# say where an element is: ~8,250 game models (a tenth of the game: every "_lastlod", which has no
# tangent, older meshes with float UVs or several colour sets) had normals, UVs or colours read from
# the wrong bytes.
UV_FORMATS = (8, 19)


def layout(mesh):
    """{'position', 'normal', 'tangent', 'colours' [by set], 'uvs' [by set]} from the declaration, or
    None when it can't describe both rows (no declaration, a format not in the table, rows not
    filled): then the older code reads the mesh as before."""
    cached = getattr(mesh, "_amt_layout", False)
    if cached is not False:
        return cached
    out = None
    try:
        el = vertex_elements(mesh)
        ok = bool(el) and all(e['format'] in LAYOUTS and e['offset'] is not None for e in el)
        if ok:
            for st, stride in ((0, mesh.vertex_stride), (1, mesh.normals_stride)):
                if sum(LAYOUTS[e['format']][2] for e in el if e['stream'] == st) != stride:
                    ok = False
        pos = [e for e in el if e['semantic'] == 0 and e['stream'] == 0]
        nrm = [e for e in el if e['semantic'] == 4 and e['stream'] == 1]
        tan = [e for e in el if e['semantic'] == 5 and e['stream'] == 1]
        col = sorted((e for e in el if e['semantic'] == 8 and e['stream'] == 1), key=lambda e: e['set'])
        uvs = sorted((e for e in el if e['semantic'] == 7 and e['stream'] == 1), key=lambda e: e['set'])
        if ok and len(pos) == 1 and pos[0]['format'] in (5, 6, 11) and pos[0]['offset'] == 0 \
                and len(nrm) <= 1 and all(e['format'] in (6, 61) for e in nrm) \
                and len(tan) <= 1 and all(e['format'] in (5, 61) for e in tan) \
                and all(e['format'] == 14 for e in col) and all(e['format'] in UV_FORMATS for e in uvs):
            out = {'position': pos[0], 'normal': nrm[0] if nrm else None, 'tangent': tan[0] if tan else None,
                   'colours': col, 'uvs': uvs}
    except Exception:                          # noqa: BLE001
        out = None
    try:
        mesh._amt_layout = out
    except AttributeError:
        pass
    return out


def apply_layout(mesh):
    """After a mesh header is read: the counts and types the rest of the tool goes by, taken from the
    declaration (position type, normal type, colour sets, UV sets) instead of guessed from sizes."""
    mesh._amt_layout = False
    mesh._amt_elements = None
    L = layout(mesh)
    if L is None:
        return False
    mesh.position_type = 0 if L['position']['format'] == 11 else 1
    if L['normal'] is not None:
        mesh.normal_type = 0 if L['normal']['format'] == 61 else 1
    mesh.color_count = len(L['colours'])
    mesh.color_in_normals = bool(L['colours'])
    mesh.uv_count = len(L['uvs'])
    return True


def uv_divisor(mesh, set_index):
    divs = getattr(mesh, 'uv_divisors', None)
    return divs[set_index] if divs is not None and set_index < len(divs) else None


def uv_encoding(mesh, set_index, rows=None):
    """'float32', 'wide' (int16 / 4096) or 'int16_norm' (int16 / 32767) for one UV set: from its format
    and divisor. A mesh with no divisor for the set (v11, a handful of others) falls back to the older
    probe of the values themselves ('compact' or 'int16_norm'). `rows`: (n, stride) uint8 array."""
    import numpy as np
    e = layout(mesh)['uvs'][set_index]
    if e['format'] == 8:
        return 'float32'
    d = uv_divisor(mesh, set_index)
    if d == 4096.0:
        return 'wide'
    if d == 32767.0:
        return 'int16_norm'
    if rows is not None and len(rows):
        v = rows[:, e['offset']:e['offset'] + 4].copy().view('<i2').astype(np.int32)
        if not bool((np.abs(v) > 8191).any()):
            return 'compact'
    return 'int16_norm'


def _rows1(lod, raw_mesh_file):
    import numpy as np
    stride = lod.parent_mesh.normals_stride
    n = lod.vertex_count
    raw_mesh_file.seek(lod.vertex_data_offset_b)
    b = raw_mesh_file.read(n * stride)
    if len(b) < n * stride:
        b += bytes(n * stride - len(b))
    return np.frombuffer(b, np.uint8).reshape(n, stride) if n else np.zeros((0, stride), np.uint8)


def _lanes(R, e):
    code, count, size = LAYOUTS[e['format']]
    return R[:, e['offset']:e['offset'] + size].copy().view(_NP_CODE[code]).reshape(len(R), count)


def read_normals(lod, raw_mesh_file):
    """get_normals() from the declaration: the same vectors and flags the older code made, read from
    where the normal really is."""
    import numpy as np
    from mathutils import Vector
    L = layout(lod.parent_mesh)
    e = L['normal']
    if e is None:
        lod._all_w_zero, lod._tangent_space = False, False
        return [Vector((0.0, 0.0, 1.0))] * lod.vertex_count
    R = _rows1(lod, raw_mesh_file)
    out = []
    if e['format'] == 61:
        b = _lanes(R, e).astype(np.int64)
        xyz = b[:, :3] / 127.0
        w = b[:, 3]
        lod._all_w_zero = not bool((w != 0).any())
        rx_min = float(xyz[:, 0].min()) if len(xyz) else 1.0
        for x, y, z in zip((-xyz[:, 0] * w).tolist(), (xyz[:, 1] * w).tolist(), (xyz[:, 2] * w).tolist()):
            v = Vector((x, y, z)).normalized()
            v.negate()
            out.append(v)
    else:
        F = _lanes(R, e).astype(np.float64)
        lod._all_w_zero = False
        rx_min = float(F[:, 0].min()) if len(F) else 1.0
        for x, y, z in zip((-F[:, 0]).tolist(), F[:, 1].tolist(), F[:, 2].tolist()):
            out.append(Vector((x, y, z)).normalized())
    lod._tangent_space = min(1.0, rx_min) > -0.05
    return out


def read_uvs(lod, raw_mesh_file, index=0):
    import numpy as np
    L = layout(lod.parent_mesh)
    if index >= len(L['uvs']):
        return [(0.0, 0.0)] * lod.vertex_count
    e = L['uvs'][index]
    R = _rows1(lod, raw_mesh_file)
    enc = uv_encoding(lod.parent_mesh, index, R)
    if enc == 'float32':
        V = _lanes(R, e).astype(np.float64)
    elif enc == 'wide':
        V = _lanes(R, e).astype(np.float64) / 4096.0
    elif enc == 'compact':
        V = (R[:, e['offset']:e['offset'] + 4].copy().view('<u2').astype(np.int64) % 4096) / 4095.0
    else:
        V = _lanes(R, e).astype(np.float64) / 32767.0
    if not hasattr(lod, 'last_uv_encodings'):
        lod.last_uv_encodings = {}
    lod.last_uv_encodings[index] = {'float32': 'Float32', 'wide': 'Wide', 'compact': 'Compact'}.get(enc, 'Int16')
    return list(zip(V[:, 0].tolist(), V[:, 1].tolist())) if len(V) else []


def read_colours(lod, raw_mesh_file, index=0):
    L = layout(lod.parent_mesh)
    if index >= len(L['colours']):
        return [(1.0, 1.0, 1.0, 1.0)] * lod.vertex_count
    R = _rows1(lod, raw_mesh_file)
    C = R[:, L['colours'][index]['offset']:L['colours'][index]['offset'] + 4].astype(float) / 255.0
    return [tuple(r) for r in C.tolist()]


def _source_rows1(mesh, lod_index, stride):
    """The LOD's second-stream rows as the source file has them (as _source_rows, for stream 1)."""
    SWOMT = bpy.context.scene.SWOMT
    lod = mesh.lods[lod_index]
    fo = getattr(lod, "lod_field_offset", 0)
    with open(SWOMT.AssetPath, 'rb') as f:
        data = f.read()
    try:
        count = unpack('<I', data[lod.start_offset:lod.start_offset + 4])[0]
        data_offset = unpack('<I', data[lod.data_offset_file_pos:lod.data_offset_file_pos + 4])[0]
        vob = unpack('<I', data[lod.start_offset + fo + 16:lod.start_offset + fo + 20])[0]
        higher = sum(unpack('<I', data[mesh.lods[li].data_offset_file_pos + 4:mesh.lods[li].data_offset_file_pos + 8])[0]
                     for li in range(lod_index + 1, len(mesh.lods)))
    except Exception as e:                     # noqa: BLE001
        raise Unsupported(f"source rows not readable: {e}")
    start = data_offset + vob - higher
    end = start + count * stride
    if start < 0 or end > len(data) or count > 50_000_000:
        raise Unsupported("source rows are outside the file")
    block = data[start:end]
    return [block[i * stride:(i + 1) * stride] for i in range(count)]


def write_second_stream(f, mesh, lod, pres_li, data, bm, NTB, all_uvs, export_uvs, rows_ok, export_colours):
    """The LOD's second-stream rows, each element where the declaration puts it. Bytes this writer
    doesn't set (another element, a spare lane) come from the vertex's source row while the file
    still holds what the object was read from, else are 0."""
    import numpy as np
    L = layout(mesh)
    ns = mesh.normals_stride
    try:
        rows = _source_rows1(mesh, pres_li, ns) if rows_ok else []
    except (Unsupported, OSError, ValueError):
        rows = []
    n_src = len(rows)
    same_count = rows_ok and len(data.vertices) == lod.vertex_count
    attr = data.attributes.get("mmb_vertex_order")
    order = [attr.data[i].value for i in range(len(data.vertices))] if attr is not None else None
    src_arr = np.frombuffer(b"".join(rows), np.uint8).reshape(n_src, ns) if n_src else None
    encs = [uv_encoding(mesh, i, src_arr) for i in range(len(L['uvs']))]
    col_layers = [bm.verts.layers.float_color.get(f"Color_{e['set']}") for e in L['colours']]
    # (a vertex no face uses has no loop to take a normal or UVs from: its source row keeps them)
    lv = np.empty(len(data.loops), np.int64)
    data.loops.foreach_get("vertex_index", lv)
    in_face = np.zeros(len(data.vertices), bool)
    in_face[lv] = True

    def i8(v):
        return max(-127, min(127, int(round(v * 127))))
    out = []
    for vi, v in enumerate(data.vertices):
        si = order[vi] if order is not None else vi
        si = si if (0 <= si < n_src) else None
        row = bytearray(rows[si]) if si is not None else bytearray(ns)
        normal, tangent, flip = NTB[v.index]
        if si is not None and not in_face[v.index]:
            out.append(bytes(row))
            continue
        for ci, e in enumerate(L['colours']):
            if export_colours or si is None:
                layer = col_layers[ci]
                if layer is not None:
                    c = bm.verts[v.index][layer]
                    row[e['offset']:e['offset'] + 4] = bytes(max(0, min(255, int(x * 255))) for x in c[:4])
        e = L['normal']
        if e is not None:
            if e['format'] == 61:
                w = unpack('<b', bytes(row[e['offset'] + 3:e['offset'] + 4]))[0] if (same_count and si is not None) else -1
                row[e['offset']:e['offset'] + 4] = pack_format(61, [i8(-normal[0]), i8(normal[1]), i8(normal[2]), w])
            else:
                row[e['offset']:e['offset'] + 12] = pack_format(6, [-normal[0], normal[1], normal[2]])
        e = L['tangent']
        if e is not None:
            if e['format'] == 61:
                if not (same_count and si is not None):
                    row[e['offset']:e['offset'] + 4] = pack_format(
                        61, [i8(-tangent[0]), i8(tangent[1]), i8(tangent[2]), 127 if flip >= 0 else -127])
            else:
                row[e['offset']:e['offset'] + 16] = pack_format(5, [-tangent[0], tangent[1], tangent[2], flip])
        if export_uvs or si is None:
            for ui, e in enumerate(L['uvs']):
                if ui >= len(all_uvs):
                    continue
                u, w_ = all_uvs[ui][v.index]
                enc = encs[ui]
                if enc == 'float32':
                    b = pack_format(8, [u, w_])
                elif enc == 'wide':
                    b = pack_format(19, [max(-32767, min(32767, round(u * 4096.0))), max(-32767, min(32767, round(w_ * 4096.0)))])
                elif enc == 'compact':
                    b = pack('<HH', max(0, min(4095, int(round(max(0.0, min(1.0, u)) * 4095)))),
                             max(0, min(4095, int(round(max(0.0, min(1.0, w_)) * 4095)))))
                else:
                    b = pack_format(19, [round(max(-1.0, min(1.0, u)) * 32767), round(max(-1.0, min(1.0, w_)) * 32767)])
                row[e['offset']:e['offset'] + len(b)] = b
        out.append(bytes(row))
    f.write(b"".join(out))
    stats["decl_write1"] = stats.get("decl_write1", 0) + 1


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

    legacy_normals, legacy_uvs, legacy_colours, legacy_parse = LOD.get_normals, LOD.get_uvs, LOD.get_color, \
        P.SkeletalMeshAsset.Mesh.parse

    def parse(self, f):
        r = legacy_parse(self, f)
        apply_layout(self)
        return r

    def normals(self, raw_mesh_file):
        if layout(self.parent_mesh) is None:
            return legacy_normals(self, raw_mesh_file)
        return read_normals(self, raw_mesh_file)

    def uvs(self, raw_mesh_file, index=0):
        if layout(self.parent_mesh) is None:
            return legacy_uvs(self, raw_mesh_file, index)
        return read_uvs(self, raw_mesh_file, index)

    def colours(self, raw_mesh_file, index=0):
        if layout(self.parent_mesh) is None:
            return legacy_colours(self, raw_mesh_file, index)
        return read_colours(self, raw_mesh_file, index)

    Mesh = P.SkeletalMeshAsset.Mesh
    Mesh.parse = parse
    LOD.get_normals, LOD.get_uvs, LOD.get_color = normals, uvs, colours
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
