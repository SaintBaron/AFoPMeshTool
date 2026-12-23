"""What each .mmb version holds in the game's own files, and a check of an exported model against it.

From amt_mmb_catalogue over the whole game (21 Dec 2026): 75,303 models, 98,205 meshes - v11 114
models, v12 137, v13 560, v14 53, v15 689, v16 10,132, v17 63,618. The vertex elements each version
has are in mmb_version._SEEN; this holds the rest. What only some versions have:

  LOD info type   0 (plain LODs) everywhere; 2 (clusters) in v16 and v17 only; 1 on 8 skinned v13
                  meshes and nowhere else
  cloth flags     bits 1 and 2: v16 and v17 only. Bit 4 (LODs have switch values): v12 on - v11 has
                  it one byte earlier
  colour sets     v15 on (7 meshes in v15; common from v16)
  file ID         v15 on; never zero in v15 or v17 (231 v16 development models have 0)
  root bone       not stored in v11 and v12; one byte in v13; two bytes from v14. "None" on 2 v13 and
                  64 v16 meshes only: every skinned v14, v15 and v17 mesh names a bone slot
  gap fill        FA 7F from v12 on; FF in v11, 6 v12 and 735 v16 development meshes; 00 on 27 v16
                  meshes. v13, v14, v15 and v17 have FA 7F and nothing else
  skin weights    4 per vertex up to v14; 8 and 12 from v15; a 2-weight layout (format 19) in v17 only
  UV sets         up to 2 in v11, up to 3 from v12
  LOD counts      skinned: at most 4 (5 on 9 v13 meshes); rigid: at most 5 in v17 (7 in v11, v14, v16)
  ray tracing     the word after the totals is v17's; skinned meshes hold 0 (1 on 26), never 2 or 3
  clusters        rigid clusters cull with flags 7 or 21 (5 too in v16, never in v17); skinned with 5

One LOD (every version, 63,811 meshes): the LOD's data is in the header, its stream offsets count
from 0, its switch value is 0 (4 terrain meshes apart) and its map is 000000f0 (00000000 on 105).
Cloth render meshes never have one LOD; cloth simulation meshes always do. A skinned mesh in
clusters has one LOD on 23 v16 meshes and 1 v17 mesh: rare, but the game ships it.

fix(path) -> everything that has one right answer is put right, with a line saying what was done:
gaps filled FA 7F; a root bone where the version always has one; a LOD info type the version doesn't
have written as plain LODs; flag bits the version doesn't have cleared; a skinned mesh's ray-tracing
LOD offset held to 1; a file ID of 0 replaced.
check(path) -> what is left, each line with what to do about it.
"""
import contextlib
import io
import zlib
from struct import pack, unpack

# version -> what its meshes have, game-wide
LIT = {11: {0}, 12: {0}, 13: {0, 1}, 14: {0}, 15: {0}, 16: {0, 2}, 17: {0, 2}}
FLAG_BITS = {11: 0, 12: 4, 13: 4 | 16, 14: 4, 15: 4 | 16, 16: 1 | 2 | 4, 17: 1 | 2 | 4 | 16}
MAX_LODS_ANY = (7, 5)      # (the most in any version: the LOD map has seven levels, and every version shares it,
                           # so a count another version has isn't called wrong in this one)
MAX_UV = {11: 2, 12: 3, 13: 3, 14: 3, 15: 3, 16: 3, 17: 3}
MAX_COLOUR = {11: 0, 12: 0, 13: 0, 14: 0, 15: 4, 16: 4, 17: 4}
FILL_ONLY_FA7F = (13, 14, 15, 17)          # (versions whose gaps are FA 7F and nothing else)
ROOT_ALWAYS = (15, 17)                     # (versions whose every skinned mesh names a bone slot; v14 too,
                                           # but its root bone's width is told by guesswork: left alone)


def check(path):
    """-> [lines]: what the model at `path` still has that none of the game's models of its version
    has, after fix(): each with what to do about it."""
    from . import mmb_version as MV
    with open(path, "rb") as fh:
        d = fh.read()
    try:
        h = MV.parse(d)
    except Exception as e:                     # noqa: BLE001
        return [f"the exported model couldn't be read back to check it ({e}): import it again before using it"]
    v = h["version"]
    if v not in LIT:
        return []
    out = []
    for m in h["meshes"]:
        name = m["name"].decode("latin-1")
        skinned = bool(m["slots"])
        el = MV._elements(m)
        n = len(m["lods"])
        if not n:
            continue
        if m["lit"] not in LIT[v]:
            out.append(f"'{name}' has LOD info type {m['lit']}, which no v{v} model has. Tick Plain LODs for it in "
                       "Model settings and export again")
        if n > MAX_LODS_ANY[1 if skinned else 0]:
            out.append(f"'{name}' has {n} LODs; no {'skinned' if skinned else 'rigid'} mesh in the game has more than "
                       f"{MAX_LODS_ANY[1 if skinned else 0]}. Delete its highest _LOD objects, or change the mesh with "
                       "Export LOD0 only on so it is written with one")
        uv = sum(1 for e in el if e["sem"] == 7)
        if uv > MAX_UV[v]:
            out.append(f"'{name}' has {uv} UV sets in its vertex layout; v{v} models hold {MAX_UV[v]} at most. Start "
                       "from a game model whose mesh has the UV sets you need")
        col = sum(1 for e in el if e["sem"] == 8)
        if col > MAX_COLOUR[v]:
            out.append(f"'{name}' has {col} colour sets in its vertex layout; v{v} models hold {MAX_COLOUR[v]} at most. "
                       "Start from a game model whose mesh has the colour sets you need")
        if skinned and v in ROOT_ALWAYS and m["root"] is not None and m["root"] >= len(m["slots"]):
            out.append(f"'{name}' has no root bone and none could be worked out (it has no bone weights). Paint weights "
                       "on it, or pick its Root bone in Model settings, and export again")
        up = name.upper()
        if up.endswith("_CLOTH_RENDER") and n == 1:
            out.append(f"'{name}' is a cloth render mesh with one LOD; in the game they always have more. Import the "
                       "game's model (or your .bak) so the mesh has its LODs, and export from that")
        if up.endswith("_CLOTH_SIM") and n != 1:
            out.append(f"'{name}' is a cloth simulation mesh with {n} LODs; in the game they always have one. Delete "
                       "its _LOD1 and higher objects and export again")
        if n == 1 and m["lods"][0]["vc"]:
            ic, first, voa, vob, fbo, off = m["lods"][0]["rest"]
            if voa != 0 or off >= h["size"]:
                out.append(f"'{name}' has one LOD that isn't laid out as the game lays one out. Move a vertex of it a "
                           "hair and export again: the mesh is then written afresh")
        elif n > 1:                             # (the last LOD in the header; the rest all in it, or all after it)
            where = ["h" if L["rest"][5] < h["size"] else "a" for L in m["lods"] if L["data_size"]]
            if where and (where[-1] != "h" or len(set(where[:-1])) > 1):
                out.append(f"'{name}' has its LOD data placed as no game model has it (this file was written by "
                           "another tool, or an old version of this one). Import the game's copy of the model, make "
                           "your changes there and export")
    return out


def _names(names):
    return ", ".join("'%s'" % n for n in names[:3]) + (" and %d more" % (len(names) - 3) if len(names) > 3 else "")


def fix(path):
    """Puts right what has one right answer for the file's version (see the module's notes). Only
    what is wrong is touched: a game model of that version comes out byte for byte. -> [lines]."""
    from . import scene_sync as SS
    lines = []
    data = bytearray(SS._read_bytes(path))
    with contextlib.redirect_stdout(io.StringIO()):
        sk = SS.parse_bytes(data)
    v = sk.version
    if v not in LIT:
        return lines
    head = False
    plain, bits, rt = [], [], []
    for m in sk.meshes:
        if not m.lods:
            continue
        # a LOD info type the version doesn't have (v13's type 1): its records are a plain mesh's
        if m.lod_info_type not in LIT[v] and m.lod_info_type != 2:
            data[m.lods[0].start_offset - 6] = 0
            plain.append(m.name)
            head = True
        if v >= 12:                              # flag bits no model of the version has
            fa = SS._flag_at(m)
            extra = data[fa] & ~FLAG_BITS[v] & 0xFF
            if extra:
                data[fa] &= FLAG_BITS[v]
                bits.append(m.name)
                head = True
        if v == 17 and m.mesh_bones:             # a skinned mesh's ray-tracing LOD offset: 0 or 1
            tf = SS._tail_fields(data, sk, m)
            if tf and unpack("<I", data[tf[1] + 16:tf[1] + 20])[0] > 1:
                data[tf[1] + 16:tf[1] + 20] = pack("<I", 1)
                rt.append(m.name)
                head = True
    if v in (15, 17) and bytes(data[8:12]) == bytes(4):      # a file ID of 0 (v16 development models have it)
        hh = zlib.crc32(bytes(data[:8]) + bytes(4) + bytes(data[12:])) & 0xFFFFFFFF
        data[8:12] = pack("<I", hh or 1)
        lines.append(f"file ID was 0: given {bytes(data[8:12]).hex()} (every v{v} model has one)")
        head = True
    if plain:
        lines.append(f"{_names(plain)}: written with plain LODs (their LOD info type isn't one v{v} models have)")
    if bits:
        lines.append(f"{_names(bits)}: flag bits cleared that no v{v} model has")
    if rt:
        lines.append(f"{_names(rt)}: ray-tracing LOD offset set to 1 (skinned meshes hold 0 or 1)")
    if head:
        with open(path, "wb") as fh:
            fh.write(data)
    if v in FILL_ONLY_FA7F:
        n = 0
        for m in sk.meshes:
            vs, ns = m.vertex_stride, m.normals_stride
            for l in m.lods:
                if not l.data_size:
                    continue
                w = SS._index_width(l) or 2
                vend = l.vertex_count * vs
                b_ = l.vertex_data_offset_b - l.vertex_data_offset_a
                iend = (l.face_block_offset - l.vertex_data_offset_a) + l.index_count * w
                for a, e in ((vend, b_), (iend, l.data_size)):
                    if 0 < e - a <= max(vs, ns, 64) and l.data_offset + e <= len(data):
                        want = (SS.PAD * ((e - a) // 2 + 1))[:e - a]
                        have = bytes(data[l.data_offset + a:l.data_offset + e])
                        # (only a gap that is filler - all FF or all 00 - is refilled: never data)
                        if have != want and set(have) in ({0xFF}, {0}):
                            data[l.data_offset + a:l.data_offset + e] = want
                            n += 1
        if n:
            with open(path, "wb") as fh:
                fh.write(data)
            lines.append(f"{n} gap(s) in the LOD data filled as v{v} models fill them (FA 7F)")
    if v in ROOT_ALWAYS:
        try:
            got = SS.write_root_bones(path, fill_none=True)
            if got:
                lines.append(f"{len(got)} mesh(es) given a root bone (every skinned v{v} mesh has one)")
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] root bones: {e}")
    return lines
