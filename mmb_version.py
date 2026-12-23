"""Writing a model as another .mmb version (v12-v17; v11 only as itself).

The game ships every version from v11 to v17 side by side and reads each file's version from its own
header, so a model can be written in any of them. Only the header differs between versions; the LOD
data (vertices, second stream, indices, cluster sections) is the same bytes in all of them and is kept
as it is, moved by however much the header grew or shrank.

What each version's header holds (amt_mmb_format_scan / amt_mmb_fields_scan / amt_mmb_coverage, Dec 2026):

  file          v15+: a word after the header size (ties the model to its baked ray-tracing data)
  mesh          flag byte: 1 and 2 the cloth flags (v16+), 4 = a LOD after the first has a switch
                value. v11 keeps it one byte later (after a 0 byte), then a 2-byte element count;
                v12+: the flag byte, a 1-byte count and a 0 byte
                root bone: none in v11/v12; 1 byte in v13/v14; 2 bytes in v15+ (skinned meshes only):
                the bone SLOT with the most weight over the first LOD, or all ones for none
                LOD map (4 bytes): which LOD each of 7 levels uses, then (v12+) how many LODs have a
                switch value, 15 for none
                LOD info byte: v13 skinned meshes, v14+ always; cluster records (type 2) v16+ only
                LOD record: v11 has a word after the vertex count (its first vertex: the vertex
                offset in vertices), and 8 bytes after the records (the first UV set's texel
                density, then the most bone influences per vertex)
                UV words: v11: each set's divisor; v12+: each set's texel density
                colour values (one per colour set): v16+ only; divisor table: v12+
                the word after the totals: v17 only

Fields a version has that the source doesn't are worked out as the game's files have them (UV
density, colour values, most influences, flag bit 4) or set to the value most game files carry
(root bone 0, the v17 word 0, a new file word). Fields the target doesn't have are dropped, and said.
"""
import struct
import zlib

VERSIONS = (17, 16, 15, 14, 13, 12)        # (what a model can be written as; v11 only as itself)
LATEST = 17

# element (semantic, format) pairs each version's game models use - one outside these is allowed,
# but said: no game model of that version has it
_SEEN = {
    11: {(0, 11), (2, 14), (3, 15), (7, 19), (4, 61), (5, 61), (7, 8)},
    12: {(0, 11), (2, 14), (3, 15), (7, 19), (4, 6), (4, 61), (5, 61), (7, 8)},
    13: {(0, 11), (2, 14), (3, 15), (3, 18), (7, 19), (5, 5), (0, 6), (4, 6), (3, 60), (4, 61), (5, 61), (7, 8)},
    14: {(0, 11), (2, 14), (3, 15), (7, 19), (4, 61), (5, 61), (7, 8)},
    15: {(0, 11), (2, 14), (8, 14), (3, 15), (7, 19), (5, 5), (0, 6), (4, 6), (3, 60), (4, 61), (5, 61), (7, 8)},
}
_SEEN[16] = _SEEN[15] | _SEEN[13] | {(2, 11), (1, 6)}
_SEEN[17] = _SEEN[16] | {(2, 19)}
_NAMES = {0: "positions", 1: "element type 1", 2: "skin weights", 3: "bone indices", 4: "normals", 5: "tangents",
          7: "UVs", 8: "colours"}
_SIZE = {5: 16, 6: 12, 8: 8, 11: 8, 14: 4, 15: 4, 18: 4, 19: 4, 60: 8, 61: 4}


class VersionError(ValueError):
    pass


class _R:
    def __init__(self, d):
        self.d, self.p = d, 0

    def take(self, n):
        if self.p + n > len(self.d):
            raise VersionError("the file ends inside its header")
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return struct.unpack("<H", self.take(2))[0]

    def u32(self):
        return struct.unpack("<I", self.take(4))[0]


def parse(d):
    """The header as fields (every byte of it), and where the header's fields end."""
    r = _R(d)
    if r.take(3) != b"MMB":
        raise VersionError("not an .mmb")
    v = r.u8()
    h = {"version": v, "size": r.u32(), "word": r.take(4) if v >= 15 else None}
    nb = r.u32()
    bones = []
    for _ in range(nb):
        n = r.u16()
        bones.append(struct.pack("<H", n) + r.take(n) + r.take(64) + r.take(2))
    h["bones"] = bones
    h["meshes"] = []
    for _ in range(r.u32()):
        m = {}
        n = r.u16()
        m["name"] = r.take(n)
        m["block48"] = r.take(48)
        m["flag"] = r.u8()
        if v == 11:
            m["v11_x"] = r.u8()
            xc = r.u16()
        else:
            xc = r.u8()
            m["after_xc"] = r.u8()
        m["decl"] = list(struct.unpack("<%dI" % xc, r.take(4 * xc)))
        uc = r.u16()
        m["slots"] = [r.take(66) for _ in range(uc)]
        m["root"] = None
        if uc > 0 and v not in (11, 12):
            if v in (13, 14):
                p = d[r.p:r.p + 8]
                one = len(p) >= 3 and p[1] in (0, 2) and 1 <= p[2] <= 8
                two = len(p) >= 4 and p[2] in (0, 2) and 1 <= p[3] <= 8
                w = 2 if (v == 14 and two and not one) else 1
                m["root"] = int.from_bytes(r.take(w), "little")
            else:
                m["root"] = r.u16()
            m["lit"] = r.u8()
        elif v in (11, 12, 13):
            m["lit"] = 0
        else:
            m["lit"] = r.u8()
        lc = r.u8()
        m["lodmap"] = r.take(4)
        m["lods"] = []
        for _ in range(lc):
            L = {"vc": r.u32()}
            if v == 11:
                L["v11_word"] = r.u32()
            L["rest"] = list(struct.unpack("<6I", r.take(24)))     # ic, first index, voa, vob, fbo, data_offset
            L["data_size"] = r.u32()
            L["switch"] = r.take(4)
            if m["lit"] == 2:
                L["cl"] = list(struct.unpack("<7I", r.take(28)))
            m["lods"].append(L)
        if v == 11:
            m["v11_tail"] = r.take(8)
        un = r.u8()
        m["uv_words"] = [r.take(4) for _ in range(un)]
        m["colours"] = []
        if v == 11:
            m["infl"] = None
            m["divisors"] = list(m["uv_words"])      # (v11: each UV set's word is its divisor)
        elif v in (16, 17):
            m["colours"] = [r.take(4) for _ in range(r.u8())]
            m["infl"] = r.take(4)
            m["divisors"] = [r.take(4) for _ in range(r.u8())]
        else:
            m["infl"] = r.take(4)
            m["divisors"] = [r.take(4) for _ in range(r.u8())]
        m["vs"], m["ns"] = r.u16(), r.u16()
        m["post"] = r.take(20 if v == 17 else 16)
        h["meshes"].append(m)
    h["fields_end"] = r.p
    return h


def _f(b):
    return struct.unpack("<f", b)[0]


# ---------------------------------------------------------------------- what the source lacks
def _elements(m):
    off = {0: 0, 1: 0}
    out = []
    for x in m["decl"]:
        st, sett, sem, fmt = (x >> 31) & 1, (x >> 24) & 0x7F, (x >> 16) & 0xFF, x & 0xFFFF
        out.append({"stream": st, "set": sett, "sem": sem, "fmt": fmt, "off": off[st]})
        off[st] += _SIZE.get(fmt, 0)
    return out


def _lod_arrays(d, m, L, base):
    """(positions, triangles, element reader) for one LOD, or None. `base`: the LOD's offset of its
    block within the mesh's chain (the record's offsets count from the chain's start)."""
    import numpy as np
    vc = L["vc"]
    ic, _first, voa, vob, fbo, at = L["rest"]
    if not vc or not ic:
        return None
    vs, ns = m["vs"], m["ns"]
    a0 = at + (voa - base)
    a1 = at + (vob - base)
    a2 = at + (fbo - base)
    isz = 4 if (_first * 4 == fbo and fbo) else 2
    if a0 + vc * vs > len(d) or a1 + vc * ns > len(d) or a2 + ic * isz > len(d):
        return None
    R0 = np.frombuffer(d, np.uint8, vc * vs, a0).reshape(vc, vs)
    R1 = np.frombuffer(d, np.uint8, vc * ns, a1).reshape(vc, ns) if ns else None
    T = np.frombuffer(d, "<u4" if isz == 4 else "<u2", ic, a2).astype(np.int64).reshape(-1, 3)

    def field(e):
        R = R0 if e["stream"] == 0 else R1
        code = {5: "<f4", 6: "<f4", 8: "<f4", 11: "<i2", 14: "<u1", 15: "<u1", 18: "<u2", 19: "<i2", 60: "<u2", 61: "<i1"}[e["fmt"]]
        n = _SIZE[e["fmt"]] // np.dtype(code).itemsize
        return R[:, e["off"]:e["off"] + _SIZE[e["fmt"]]].copy().view(code).reshape(vc, n)
    el = _elements(m)
    pe = [e for e in el if e["sem"] == 0]
    if not pe:
        return None
    P = field(pe[0]).astype(float)
    P = P[:, :3] / 32767.0 * P[:, 3:4] if pe[0]["fmt"] == 11 else P[:, :3]
    if T.size and T.max() >= vc:
        return None
    return P, T, field


def _chain_bases(m):
    base, out = 0, {}
    for i in range(len(m["lods"]) - 1, -1, -1):
        out[i] = base
        base += m["lods"][i]["data_size"]
    return out


def _uv_density(d, m):
    """Each UV set's texel density as the header holds it from v12 on (scene_sync._uv_density's rule)."""
    import numpy as np
    out = []
    if not m["lods"]:
        return out
    got = _lod_arrays(d, m, m["lods"][0], _chain_bases(m)[0])
    sets = [e for e in _elements(m) if e["sem"] == 7]
    for k, e in enumerate(sets):
        try:
            if got is None:
                raise ValueError
            P, T, field = got
            U = field(e).astype(float)
            dv = _f(m["divisors"][k]) if k < len(m["divisors"]) else 0.0
            if e["fmt"] != 8:
                U = U / (dv or 32767.0)
            a, b, c = P[T[:, 0]], P[T[:, 1]], P[T[:, 2]]
            ua, ub, uc = U[T[:, 0]], U[T[:, 1]], U[T[:, 2]]
            e1, e2, s1, s2 = b - a, c - a, ub - ua, uc - ua
            det = s1[:, 0] * s2[:, 1] - s2[:, 0] * s1[:, 1]
            area = 0.5 * np.linalg.norm(np.cross(e1, e2), axis=1)
            ok = (np.abs(det) > 1e-14) & (area > 1e-14)
            if not ok.any():
                raise ValueError
            pu = (e1[ok] * s2[ok, 1:2] - e2[ok] * s1[ok, 1:2]) / det[ok, None]
            pv = (e2[ok] * s1[ok, 0:1] - e1[ok] * s2[ok, 0:1]) / det[ok, None]
            mx = np.maximum((pu * pu).sum(1), (pv * pv).sum(1))
            out.append(struct.pack("<f", float(np.sqrt((mx * area[ok]).sum() / area[ok].sum()))))
        except Exception:                      # noqa: BLE001
            out.append(struct.pack("<f", 0.0))
    return out


def _colour_values(d, m):
    """Each colour set's header value (v16+): LOD0's area-weighted mean colour, top byte its triangle
    density (scene_sync.write_colour_values' rule)."""
    import numpy as np
    sets = [e for e in _elements(m) if e["sem"] == 8]
    if not sets or not m["lods"]:
        return []
    got = _lod_arrays(d, m, m["lods"][0], _chain_bases(m)[0])
    if got is None:
        return [bytes(4)] * len(sets)
    P, T, field = got
    area = 0.5 * np.linalg.norm(np.cross(P[T[:, 1]] - P[T[:, 0]], P[T[:, 2]] - P[T[:, 0]]), axis=1)
    w = np.zeros(len(P))
    for i in range(3):
        np.add.at(w, T[:, i], area / 3.0)
    tot = w.sum()
    if tot <= 0:
        return [bytes(4)] * len(sets)
    dens = min(255, int(np.floor(255.0 * len(T) / (2.0 * tot) + 0.5)))
    out = []
    for e in sets:
        C = field(e).astype(float)
        mean = (C[:, :3] * w[:, None]).sum(0) / tot
        out.append(bytes(max(0, min(255, int(round(x)))) for x in mean) + bytes([dens]))
    return out


def _most_influences(d, m):
    import numpy as np
    el = _elements(m)
    we = [e for e in el if e["sem"] == 2]
    if not m["slots"] or not we:
        return struct.pack("<I", 1 if m["slots"] else 0)
    most = 1
    bases = _chain_bases(m)
    for i, L in enumerate(m["lods"]):
        got = _lod_arrays(d, m, L, bases[i])
        if got is None:
            continue
        W = np.concatenate([got[2](e) for e in we], 1)
        most = max(most, int((W > 0).sum(1).max()) if len(W) else 1)
    return struct.pack("<I", most)


# ---------------------------------------------------------------------- writing
def can_write(h, target):
    """None, or why the model can't be written as `target`."""
    v = h["version"]
    if target == v:
        return None
    if target == 11:
        return "v11 has fields whose meaning isn't known: only a v11 model is written as v11"
    if target not in VERSIONS:
        return "v%d isn't a version the game has" % target
    for m in h["meshes"]:
        name = m["name"].decode("latin-1")
        if m["lit"] == 2 and target < 16:
            return "'%s' has cluster data, which only v16+ holds (it is made a plain LOD mesh first)" % name
        if target in (13, 14) and m["slots"] and (m["root"] or 0) > 255:
            return "'%s' has root bone %d, past what v%d's 1-byte root bone holds" % (name, m["root"], target)
    return None


def convert(d, target):
    """The model `d` written as version `target`. -> (bytes, [notes]). Raises VersionError."""
    d = bytes(d)
    h = parse(d)
    v = h["version"]
    if target == v:
        return d, []
    why = can_write(h, target)
    if why:
        raise VersionError(why)
    notes = []
    out = bytearray(b"MMB" + bytes([target]) + bytes(4))
    if target >= 15:
        if h["word"] is not None:
            out += h["word"]
        else:
            out += struct.pack("<I", (zlib.crc32(d) or 1) & 0xFFFFFFFF)
            notes.append("a file word made for it (v%d has none)" % v)
    elif h["word"] is not None:
        notes.append("its file word dropped (v%d has none)" % target)
    out += struct.pack("<I", len(h["bones"])) + b"".join(h["bones"])
    out += struct.pack("<I", len(h["meshes"]))
    lod_at = []                                 # (where each LOD record's data offset and cluster offset went)
    dropped = set()
    unseen = set()
    for m in h["meshes"]:
        name = m["name"]
        out += struct.pack("<H", len(name)) + name + m["block48"]
        flag = m["flag"]
        if target < 16 and flag & 3:
            flag &= ~3 & 0xFF
            dropped.add("cloth flags (cloth needs v16+)")
        sw_nonzero = any(_f(L["switch"]) != 0 for L in m["lods"][1:])
        flag = (flag | 4) if sw_nonzero else (flag & ~4 & 0xFF)
        out.append(flag)
        out += bytes([len(m["decl"]), 0]) + struct.pack("<%dI" % len(m["decl"]), *m["decl"])
        for e in _elements(m):
            if (e["sem"], e["fmt"]) not in _SEEN.get(target, set()):
                unseen.add("%s in format %d" % (_NAMES.get(e["sem"], "element %d" % e["sem"]), e["fmt"]))
        out += struct.pack("<H", len(m["slots"])) + b"".join(m["slots"])
        lit = m["lit"]
        if m["slots"] and target not in (11, 12):
            root = m["root"]
            if root is None:
                root = 0
                if not any("root bone" in n for n in notes):
                    notes.append("skinned meshes given root bone 0 (v%d has none)" % v)
            out += bytes([root]) if target in (13, 14) else struct.pack("<H", root)
            out.append(lit)
        elif target in (12, 13):
            if lit:
                raise VersionError("LOD info type %d can't be written in v%d" % (lit, target))
        else:
            out.append(lit)
        if m["slots"] and target == 12 and m["root"] is not None:
            dropped.add("root bones (v12 has none)")
        out += bytes([len(m["lods"])]) + m["lodmap"]
        for L in m["lods"]:
            out += struct.pack("<I", L["vc"])
            p = len(out)
            out += struct.pack("<6I", *L["rest"]) + struct.pack("<I", L["data_size"]) + L["switch"]
            cl = None
            if lit == 2:
                cl = len(out)
                out += struct.pack("<7I", *L["cl"])
            lod_at.append((p + 20, cl))
        if target >= 16:
            cols = m["colours"] if v >= 16 else _colour_values(d, m)
            if v < 16 and cols:
                if not any("colour values" in n for n in notes):
                    notes.append("colour values worked out (v%d has none)" % v)
        elif m["colours"]:
            cols = []
            dropped.add("colour values (v16+ only)")
        else:
            cols = []
        uvw = m["uv_words"] if v != 11 else _uv_density(d, m)
        if v == 11 and uvw and not any("UV densit" in n for n in notes):
            notes.append("UV densities worked out (v11 holds UV scales there)")
        out += bytes([len(uvw)]) + b"".join(uvw)
        infl = m["infl"] if m["infl"] is not None else _most_influences(d, m)
        if target >= 16:
            out += bytes([len(cols)]) + b"".join(cols) + infl
        else:
            out += infl
        out += bytes([len(m["divisors"])]) + b"".join(m["divisors"])
        out += struct.pack("<HH", m["vs"], m["ns"])
        post = m["post"][:16]
        if target == 17:
            post += m["post"][16:20] if v == 17 else bytes(4)
        elif v == 17 and m["post"][16:20] != bytes(4):
            dropped.add("the v17 word")
        out += post
    if v == 11:
        dropped.add("v11's own words (each LOD's word, the 8 bytes after the LODs, the byte after the bounds)")
    delta = len(out) - h["fields_end"]
    out += d[h["fields_end"]:]
    struct.pack_into("<I", out, 4, h["size"] + delta)
    for (p, cl) in lod_at:
        o = struct.unpack_from("<I", out, p)[0]
        struct.pack_into("<I", out, p, o + delta)
        if cl is not None:
            a = struct.unpack_from("<I", out, cl + 20)[0]
            if a:
                struct.pack_into("<I", out, cl + 20, a + delta)
    for x in sorted(dropped):
        notes.append("dropped: " + x)
    for x in sorted(unseen):
        notes.append("no v%d model in the game has %s: it may not load" % (target, x))
    check = parse(bytes(out))
    if check["version"] != target or len(check["meshes"]) != len(h["meshes"]):
        raise VersionError("the v%d file doesn't read back" % target)
    return bytes(out), notes


def convert_file(path, target):
    """Rewrites the model at `path` as version `target`. -> [notes] ([] when it already is)."""
    with open(path, "rb") as fh:
        d = fh.read()
    new, notes = convert(d, target)
    if new != d:
        with open(path, "wb") as fh:
            fh.write(new)
    return notes


def file_version(path):
    with open(path, "rb") as fh:
        b = fh.read(4)
    return b[3] if b[:3] == b"MMB" else None
