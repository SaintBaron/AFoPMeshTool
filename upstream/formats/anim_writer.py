"""Writing Snowdrop .anim files: the delta container (v10-v19). [AFoP Mesh Tool]

The layout, worked out from 161 delta clips of the game (and checked by rewriting each byte for byte):

  "ANIM"  u32 version
  15 x u32 header (from offset 8):
     0 fps (f32)            1 duration (f32) = (frames - 1) / fps     2 frames
     3 loaded size (an allocation figure: file length + 12, or + 12 + 3 x bones for the newer
       exporter - both occur for the same version and encoding, so the game does not check it
       exactly; we write the larger)
     4 translation encoding  0 = 12-byte float x,y,z metres, 1 = 8-byte packed
     5 rotation encoding     0 = full (8-byte s16 quaternion before v17, 16-byte float from v17),
                             1 = 8-byte 20-bit smallest-three, 2 = 6-byte smallest-three
     6 scale encoding        (no scale data in any clip)
     7 bones   8 animated translations   9 animated rotations   10 animated scales (0)
     11 static translations   12 static rotations   13 static scales (0)   14 bytes of NAME
  then sections, each a 4-byte tag and its payload, no padding:
     TYPE  a byte per bone (4 = joint, 5 = a transform/group node: main_Grp, output_Grp...)
     PRNT  s16 parent per bone (-1 = a root)
     DTRA  static translation records       DROT  static rotation records      DSCA  (empty)
     TRAI  u16 per bone: 0x8000|index into DTRA (static), else index into the TRAD tracks
     TRAD  animated translation records, frame-major: [frame][animated bone]
     ROTI  as TRAI, for rotations            ROTD  as TRAD
     SCAI  u16 per bone, all 0xFFFF          SCAD  (empty)
     NAME  bone names, each NUL-terminated
     PART  IK effector / anchor lists ("00000000 IKEF 00000000 IKEA 00000000" when empty; v18+
           writes just "00000000"); some clips nest a whole sub-clip here (a rider's puppet)
     EVCH  (v13+) event channels: u32 count (0), u32 length + the clip's game path (NUL-ended),
           then (v15+) u32 0 - or, with events, the channels and their curves
  Static and animated indices are given out in bone order.

Records:
  6-byte rotation: three u16; bit 15 of the first two = the omitted (largest) component's index
    (x, y, z, w = 0-3), low 15 bits = (value * 32767 / sqrt2) + 16384; the omitted one is the
    positive root. Bit 15 of the third is 0.
  8-byte translation: s16 a, b, c, d; cast cm = (c, -a, b) * 100/32767 * 2^(d & 15), the exponent
    being the smallest that keeps every value in 16 bits. (d's upper bits are not read.)
"""
from __future__ import annotations

import math
import struct

SECTIONS = ("TYPE", "PRNT", "DTRA", "DROT", "DSCA", "TRAI", "TRAD", "ROTI", "ROTD", "SCAI", "SCAD", "NAME")
_SC6 = math.sqrt(2.0) / 32767.0
_TK = 100.0 / 32767.0


class AnimWriteError(ValueError):
    pass


def record_sizes(version, tr_enc, rot_enc):
    tr = {0: 12, 1: 8}.get(tr_enc)
    rot = {0: 8 if version < 17 else 16, 1: 8, 2: 6}.get(rot_enc)
    if tr is None or rot is None:
        raise AnimWriteError("unknown encoding (translation %s, rotation %s)" % (tr_enc, rot_enc))
    return tr, rot


# ---- reading a delta clip into its parts (for rewriting) ----------------------------------------
def split_delta(data):
    """A delta clip -> {"version", "header" (15 ints, the floats as their bits), "sections" {tag:
    payload}, "part", "evch" (None when absent)}. Raises AnimWriteError when it isn't one."""
    if data[:4] != b"ANIM" or len(data) < 72:
        raise AnimWriteError("not an .anim file")
    version = struct.unpack_from("<I", data, 4)[0]
    h = list(struct.unpack_from("<15I", data, 8))
    N, nf = h[7], h[2]
    tr, rot = record_sizes(version, h[4], h[5])
    size = {"TYPE": N, "PRNT": 2 * N, "DTRA": tr * h[11], "DROT": rot * h[12], "DSCA": 0, "TRAI": 2 * N,
            "TRAD": tr * h[8] * nf, "ROTI": 2 * N, "ROTD": rot * h[9] * nf, "SCAI": 2 * N, "SCAD": 0, "NAME": h[14]}
    o, secs = 68, {}
    for t in SECTIONS:
        if data[o:o + 4] != t.encode():
            raise AnimWriteError("expected %s at 0x%x" % (t, o))
        secs[t] = data[o + 4:o + 4 + size[t]]
        o += 4 + size[t]
    if data[o:o + 4] != b"PART":
        raise AnimWriteError("expected PART at 0x%x" % o)
    rest = data[o + 4:]
    e = _evch_at(rest)
    return {"version": version, "header": h, "sections": secs,
            "part": rest if e < 0 else rest[:e], "evch": None if e < 0 else rest[e + 4:]}


def _evch_at(rest):
    """Where EVCH starts after PART: the last 'EVCH' whose payload begins as one (a nested sub-clip
    in PART can hold its own)."""
    i = rest.rfind(b"EVCH")
    while i >= 0:
        if len(rest) >= i + 12:
            n = struct.unpack_from("<I", rest, i + 4)[0]
            if n < 4096:
                return i
        i = rest.rfind(b"EVCH", 0, i)
    return -1


def join_delta(parts):
    """The inverse of split_delta: the same bytes."""
    out = bytearray(b"ANIM" + struct.pack("<I", parts["version"]) + struct.pack("<15I", *parts["header"]))
    for t in SECTIONS:
        out += t.encode() + parts["sections"][t]
    out += b"PART" + parts["part"]
    if parts.get("evch") is not None:
        out += b"EVCH" + parts["evch"]
    return bytes(out)


# ---- encoding records ---------------------------------------------------------------------------
def enc_quat6(q):
    """GAME-space (x, y, z, w) -> the 6-byte smallest-three record (see the module notes)."""
    x, y, z, w = q
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    q = [x / n, y / n, z / n, w / n]
    sel = max(range(4), key=lambda i: abs(q[i]))
    if q[sel] < 0.0:
        q = [-c for c in q]
    v = [max(0, min(32767, int(round(c / _SC6)) + 16384)) for i, c in enumerate(q) if i != sel]
    v[0] |= (sel & 1) << 15
    v[1] |= ((sel >> 1) & 1) << 15
    return struct.pack("<3H", *v)


def enc_trans8(t_cast):
    """CAST-space cm (x, y, z) -> the 8-byte packed record: (a, b, c) = (-y, z, x) / k with the
    smallest exponent that keeps them in 16 bits."""
    x, y, z = t_cast
    raw = (-y, z, x)
    e = 0
    while e < 15 and any(abs(int(round(v / (_TK * (1 << e))))) > 32767 for v in raw):
        e += 1
    k = _TK * (1 << e)
    a, b, c = (max(-32767, min(32767, int(round(v / k)))) for v in raw)
    return struct.pack("<4h", a, b, c, e)


def enc_quatf(q):
    x, y, z, w = q
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    return struct.pack("<4f", x / n, y / n, z / n, w / n)


def enc_transf(t_cast):
    """CAST-space cm -> 12-byte float game metres (x, y, z) = (-y, z, x) / 100."""
    x, y, z = t_cast
    return struct.pack("<3f", -y / 100.0, z / 100.0, x / 100.0)


# ---- writing a new clip -------------------------------------------------------------------------
def write_clip(names, parents, rot, trans, fps=30.0, game_path="", version=17, types=None,
               rot_enc=2, tr_enc=1, part=None, evch=None):
    """A new delta clip.
      names, parents: the bones (parents as indices, -1 for roots; a parent comes before its child)
      rot:   {bone index: [GAME-space (x,y,z,w) per frame]}   (a bone missing = identity)
      trans: {bone index: [CAST-space cm (x,y,z) per frame]}  (a bone missing = 0)
      A channel whose every frame encodes the same as its first is written static.
      part / evch: payloads to carry over (a clip's IK lists and events); by default the empty ones.
    -> bytes"""
    N = len(names)
    if len(parents) != N or N == 0 or N > 0x7FFF:
        raise AnimWriteError("bones and parents don't match")
    for i, p in enumerate(parents):
        if p >= i:
            raise AnimWriteError("bone %d (%s) comes before its parent" % (i, names[i]))
    nf = max([len(v) for v in list(rot.values()) + list(trans.values())] + [1])
    er = {2: enc_quat6, 0: enc_quatf}.get(rot_enc)
    et = {1: enc_trans8, 0: enc_transf}.get(tr_enc)
    if er is None or et is None or (rot_enc == 0 and version < 17):
        raise AnimWriteError("this writer makes 6-byte or float rotations and packed or float translations")

    def frames(src, i, ident):
        v = list(src.get(i) or [ident])
        if len(v) < nf:
            v += [v[-1]] * (nf - len(v))
        return v

    def split(src, ident, enc):
        statics, tracks, index = [], [], []
        for i in range(N):
            recs = [enc(x) for x in frames(src, i, ident)]
            if all(r == recs[0] for r in recs):
                index.append(0x8000 | len(statics))
                statics.append(recs[0])
            else:
                index.append(len(tracks))
                tracks.append(recs)
        if len(statics) > 0x7FFF:
            raise AnimWriteError("too many bones")
        body = b"".join(t[f] for f in range(nf) for t in tracks)
        return statics, tracks, index, body

    rs, rt, ri, rbody = split(rot, (0.0, 0.0, 0.0, 1.0), er)
    ts, tt, ti, tbody = split(trans, (0.0, 0.0, 0.0), et)
    nf_out = nf
    name_blob = b"".join(n.encode("latin1", "replace") + b"\0" for n in names)
    if types is None:
        types = [4] * N                        # (a joint; the caller gives the game's own codes when it has them)
    if part is None:
        part = b"\0\0\0\0IKEF\0\0\0\0IKEA\0\0\0\0" if version < 18 else b"\0\0\0\0"
    if evch is None and version >= 13:
        p = (game_path or "").replace("\\", "/").encode("latin1", "replace") + b"\0"
        evch = struct.pack("<II", 0, len(p)) + p + (b"\0\0\0\0" if version >= 15 else b"")
    tr_size, rot_size = record_sizes(version, tr_enc, rot_enc)
    secs = {
        "TYPE": bytes(types),
        "PRNT": struct.pack("<%dh" % N, *parents),
        "DTRA": b"".join(ts), "DROT": b"".join(rs), "DSCA": b"",
        "TRAI": struct.pack("<%dH" % N, *ti), "TRAD": tbody,
        "ROTI": struct.pack("<%dH" % N, *ri), "ROTD": rbody,
        "SCAI": struct.pack("<%dH" % N, *([0xFFFF] * N)), "SCAD": b"",
        "NAME": name_blob,
    }
    f32 = lambda v: struct.unpack("<I", struct.pack("<f", v))[0]
    h = [f32(fps), f32((nf_out - 1) / fps if fps else 0.0), nf_out, 0, tr_enc, rot_enc, tr_enc,
         N, len(tt), len(rt), 0, len(ts), len(rs), 0, len(name_blob)]
    parts = {"version": version, "header": h, "sections": secs, "part": part, "evch": evch}
    data = join_delta(parts)
    h[3] = len(data) + 12 + (3 * N if version >= 17 else 0)
    parts["header"] = h
    return join_delta(parts)
