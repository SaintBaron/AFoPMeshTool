"""Writing Snowdrop .anim files: the block-stream container (v17-v19), the one the game uses for most
clips and the only one that carries scale. [AFoP Mesh Tool]

The layout below was worked out from 432 of the game's block-stream clips (every multi-block, single-
block and held-pose clip in the samples) and checked by taking each apart and putting it back together
with every size, offset, pad and checksum recomputed: all 432 come back byte for byte (split/join here).

  "ANIM"  u32 version
  9 x u32 from offset 8: fps (f32), duration (f32) = (frames - 1) / fps, frames, an allocation figure
     (within a few bytes of where PART starts; not checked), 2, 5, 2, bones, bytes of NAME
  TYPE  a byte per bone (4 = joint, 5 = a transform/group node)
  PRNT  s16 parent per bone          TRAI / ROTI / SCAI  u16 per bone: a channel the stream carries
     has the rank among the streamed channels of its kind; any other has 0x8000 | its rank among the
     others (scale: 0xFFFF when it is held at rest; every bone 0xFFFF when the rig has no scale)
  pool (starts right after SCAI; offsets in it are from pool + 20, "R"):
     u32 size, u32 size (bytes after the first u32), u32 FNV-1a 32 of the pool from byte 12 to its end,
     0xAC10AC10, 5, (blocks << 16) | bones, 0x07030304, 0x10000 | 0x100 with scale | 7 multi-block,
     frames, fps (f32)
     6 x u16: where its sections start (R-relative), 0xFFFF for one that is empty:
       0 frame table   u32 first frame of each block, then 0xFFFFFFFF          (multi-block only)
       1 directory     4 x u32 a block: bits a frame, types at, params at, bits at (R-relative);
                       a block where nothing moves has 0 bits and 0xFFFFFFFF for "bits at";
                       one block with 0xFFFFFFFF for "params at" (single-block: no params)
       2 omit bitmap   a bit per channel (bone * channels-per-bone + 0 rot / 1 trans / 2 scale),
       3 present bitmap  MSB first in little-endian u32 words: present and omitted = held at the bone's
                       rest (bind); present only = held at a 12-byte record of the static section;
                       neither = in the stream
       4 static        3 x f32 per present-only channel, in channel order
       5 envelope      6 x f32 per stream curve: minimum x,y,z, range x,y,z
     then each block: a type byte per curve, pad to 2, 6 bytes per curve, pad to 4, the bitstream
     (frame by frame, curve by curve, x y z, most significant bit first); a block where nothing
     moves pads to 4 after its params. Single-block: the types, pad to 4, the bitstream. 15 zero bytes.
     Curve types: 0 = constant, 1-17 = 3-19 bits a component, 18 = raw big-endian float.
     Multi-block value = min + (lo/255 + q/(2^bits-1) * span/255) * range with params lo[3], span[3]
     (a constant block: three u16, min + u/65535 * range); single-block value = min + q/(2^bits-1) * range.
     Blocks: one for up to 31 frames, else max(2, (frames-1) // 16) of as even a size as they go.
  NAME  bone names, NUL-terminated    PART / EVCH  as in the delta container

Channel components ("internal"): rotation (c0, c1, c2) = the cast quaternion's (y, -z, -x) with w >= 0
(w is not stored), translation = cast cm (-y, z, x) / 100 (metres), scale = the mesh-space x, y, z.
"""
from __future__ import annotations

import struct

import numpy as np

CHUNKS = ("PRNT", "TRAI", "ROTI", "SCAI")
FF32 = 0xFFFFFFFF
TYPE_TO_BITS = [0] + [t + 2 for t in range(1, 18)] + [32]
POOL_W3, POOL_W4, POOL_W6 = 0xAC10AC10, 5, 0x07030304
TRAILER = 15
# The largest error a component may have once stored (rotation: quaternion components, ~0.0006 deg;
# translation: metres, 0.02 mm; scale: a factor).
TOLERANCE = {"rot": 5e-6, "trans": 2e-5, "scale": 1e-5}
KINDS = ("rot", "trans", "scale")


class BlockWriteError(ValueError):
    pass


def fnv1a(b):
    h = 0x811C9DC5
    for x in b:
        h = ((h ^ x) * 0x01000193) & 0xFFFFFFFF
    return h


def _al(x, n):
    return (x + n - 1) // n * n


def block_sizes(nframes):
    """Frames in each block, as the game's exporter splits a clip."""
    if nframes <= 31:
        return [max(nframes, 1)]
    nb = max(2, (nframes - 1) // 16)
    q, r = divmod(nframes, nb)
    return [q + 1] * r + [q] * (nb - r)


# ---- taking a clip apart and putting it back (the layout, proven byte for byte) -----------------
def split_block(d):
    """A block-stream clip -> its parts (dict). Raises BlockWriteError when it isn't one."""
    if d[:4] != b"ANIM" or len(d) < 64:
        raise BlockWriteError("not an .anim file")
    ver = struct.unpack_from("<I", d, 4)[0]
    hdr = list(struct.unpack_from("<9I", d, 8))
    N, namesize = hdr[7], hdr[8]
    o = 44
    types = None
    if d[o:o + 4] == b"TYPE":
        types = bytes(d[o + 4:o + 4 + N])
        o += 4 + N
    arr = {}
    for t in CHUNKS:
        if d[o:o + 4] != t.encode():
            raise BlockWriteError("expected %s at 0x%x" % (t, o))
        arr[t] = bytes(d[o + 4:o + 4 + 2 * N])
        o += 4 + 2 * N
    pool = o
    R = pool + 20
    if pool + 52 > len(d):
        raise BlockWriteError("cut short")
    u = struct.unpack_from("<10I", d, pool)
    end = pool + 4 + u[0]
    if u[0] != u[1] or end + 4 > len(d) or d[end:end + 4] != b"NAME" or (u[5] & 0xFFFF) != N:
        raise BlockWriteError("not a block-stream clip")
    sub = list(struct.unpack_from("<6H", d, pool + 40))
    nb = u[5] >> 16

    def sec(i):
        s = sub[i]
        if s == 0xFFFF:
            return b""
        nxt = next((t for t in sub[i + 1:] if t != 0xFFFF), None)
        return bytes(d[R + s:R + nxt])

    env0 = sub[5]
    if env0 == 0xFFFF:
        raise BlockWriteError("no envelope section")
    P = {"version": ver, "hdr": hdr, "types": types, "arr": arr, "words": list(u[3:10]),
         "frame_table": sec(0), "dirs_raw": sec(1), "omit": sec(2), "present": sec(3), "static": sec(4),
         "names": bytes(d[end:end + 4 + namesize]), "tail": bytes(d[end + 4 + namesize:])}
    raw = P["dirs_raw"]
    dirs = [struct.unpack_from("<4I", raw, 16 * i) for i in range(len(raw) // 16)]
    if not dirs or all(t == FF32 for (_s, t, _q, _b) in dirs):
        P["kind"] = "empty"
        P["after_env"] = bytes(d[R + env0:end])
        return P
    if sub[0] == 0xFFFF:                                   # single-block
        s, t, q, b = dirs[0]
        if len(dirs) != 1 or q != FF32 or (t - env0) % 24:
            raise BlockWriteError("odd single-block directory")
        nc = (t - env0) // 24
        bs = (s * u[8] + 7) // 8
        P.update(kind="single", env=bytes(d[R + env0:R + t]), stride=s, btypes=bytes(d[R + t:R + t + nc]),
                 filler=bytes(d[R + t + nc:R + b]), bits=bytes(d[R + b:R + b + bs]), trailer=bytes(d[R + b + bs:end]))
        return P
    ft = struct.unpack_from("<%dI" % (len(P["frame_table"]) // 4), P["frame_table"])
    if not ft or ft[-1] != FF32 or len(ft) != nb + 1:
        raise BlockWriteError("odd frame table")
    fb = list(ft[:-1]) + [u[8]]
    t0 = dirs[0][1]
    if (t0 - env0) % 24:
        raise BlockWriteError("odd envelope")
    nc = (t0 - env0) // 24
    blocks = []
    for i, (s, t, q, b) in enumerate(dirs):
        nxt = dirs[i + 1][1] if i + 1 < len(dirs) else None
        blk = {"stride": s, "types": bytes(d[R + t:R + t + nc]), "tpad": bytes(d[R + t + nc:R + q]),
               "param": bytes(d[R + q:R + q + 6 * nc])}
        if b == FF32:
            stop = R + nxt if nxt is not None else end - TRAILER
            blk.update(ppad=bytes(d[R + q + 6 * nc:stop]), bits=None)
        else:
            bs = (s * (fb[i + 1] - fb[i]) + 7) // 8
            blk.update(ppad=bytes(d[R + q + 6 * nc:R + b]), bits=bytes(d[R + b:R + b + bs]))
        blocks.append(blk)
    P.update(kind="multi", frame_starts=list(ft[:-1]), env=bytes(d[R + env0:R + t0]), blocks=blocks,
             trailer=bytes(d[end - TRAILER:end]))
    return P


def join_block(P):
    """The inverse of split_block, with every size, offset, pad and the checksum worked out again."""
    out = bytearray(b"ANIM" + struct.pack("<I", P["version"]) + struct.pack("<9I", *P["hdr"]))
    if P.get("types") is not None:
        out += b"TYPE" + P["types"]
    for t in CHUNKS:
        out += t.encode() + P["arr"][t]
    body = bytearray()                 # from R + 32 (pool + 52)

    def rel():
        return 32 + len(body)

    def pad(raw, n):                   # (the clip's own pad bytes when they fit, else zeros)
        return raw if raw is not None and len(raw) == n else bytes(n)

    sub = [0xFFFF] * 6
    kind = P["kind"]
    dir_at = None
    if kind == "multi":
        nb = len(P["blocks"])
        sub[0] = rel()
        body += struct.pack("<%dI" % (nb + 1), *(list(P["frame_starts"]) + [FF32]))
        sub[1] = dir_at = rel()
        body += bytes(16 * nb)
    elif kind == "single":
        sub[1] = dir_at = rel()
        body += bytes(16)
    else:
        for i, sname in ((0, "frame_table"), (1, "dirs_raw")):
            if P[sname]:
                sub[i] = rel()
                body += P[sname]
    for i, sname in ((2, "omit"), (3, "present"), (4, "static")):
        if P[sname]:
            sub[i] = rel()
            body += P[sname]
    sub[5] = rel()
    if kind == "empty":
        body += P["after_env"]
    elif kind == "single":
        body += P["env"]
        nc = len(P["btypes"])
        t = rel()
        body += P["btypes"]
        body += pad(P.get("filler"), _al(t + nc, 4) - t - nc)
        b = rel()
        body += P["bits"] + pad(P.get("trailer"), TRAILER)
        struct.pack_into("<4I", body, dir_at - 32, P["stride"], t, FF32, b)
    else:
        body += P["env"]
        dirs = []
        for blk in P["blocks"]:
            nc = len(blk["types"])
            t = rel()
            body += blk["types"]
            body += pad(blk.get("tpad"), _al(t + nc, 2) - t - nc)
            q = rel()
            body += blk["param"]
            body += pad(blk.get("ppad"), _al(rel(), 4) - rel())
            if blk["bits"] is None:
                dirs.append((0, t, q, FF32))
            else:
                b = rel()
                body += blk["bits"]
                dirs.append((blk["stride"], t, q, b))
        body += pad(P.get("trailer"), TRAILER)
        for i, dd in enumerate(dirs):
            struct.pack_into("<4I", body, dir_at - 32 + 16 * i, *dd)
    if max(x for x in sub if x != 0xFFFF) >= 0xFFFF:
        raise BlockWriteError("the clip's tables are too large (too many frames or bones for one clip)")
    head = bytearray(52)
    struct.pack_into("<7I", head, 12, *P["words"])
    struct.pack_into("<6H", head, 40, *sub)
    poolb = head + body
    size = len(poolb) - 4
    struct.pack_into("<2I", poolb, 0, size, size)
    struct.pack_into("<I", poolb, 8, fnv1a(bytes(poolb[12:])))
    out += poolb
    out += P["names"] + P["tail"]
    return bytes(out)


# ---- encoding values ------------------------------------------------------------------------------
def rot_internal(q):
    """Cast-space (x, y, z, w) -> the stored (c0, c1, c2) (w >= 0, not stored)."""
    q = np.asarray(q, np.float64).reshape(-1, 4)
    n = np.linalg.norm(q, axis=1)
    n[n == 0] = 1.0
    q = q / n[:, None]
    q = np.where(q[:, 3:4] < 0, -q, q)
    return np.stack([q[:, 1], -q[:, 2], -q[:, 0]], axis=1)


def trans_internal(t_cm):
    """Cast-space cm (x, y, z) -> stored metres (c0, c1, c2) = (-y, z, x) / 100."""
    t = np.asarray(t_cm, np.float64).reshape(-1, 3)
    return np.stack([-t[:, 1], t[:, 2], t[:, 0]], axis=1) / 100.0


def _f32(x):
    return np.asarray(x, np.float64).astype(np.float32).astype(np.float64)


def _envelope(v):
    """v (F, 3) -> f32 (vmin, span) that holds every value."""
    lo = _f32(v.min(axis=0))
    lo = np.where(lo > v.min(axis=0), np.nextafter(lo.astype(np.float32), np.float32(-np.inf)).astype(np.float64), lo)
    span = _f32(v.max(axis=0) - lo)
    short = lo + span < v.max(axis=0)
    span = np.where(short, np.nextafter(span.astype(np.float32), np.float32(np.inf)).astype(np.float64), span)
    # (a range of nothing on two axes with a minimum of exactly 1 reads, to the add-on's reader, as the
    # game's placeholder curve: give those a range too small to matter)
    if (np.abs(span) < 1e-6).sum() >= 2 and np.any(np.abs(lo - 1.0) < 1e-4):
        span = np.where(np.abs(span) < 1e-6, 1e-5, span)
    return lo, span


def _err(back, v, rot):
    """The largest error of stored values against the wanted ones; for a rotation, of the whole
    quaternion (its w is worked out from x, y, z, so it is the part that suffers near a half turn)."""
    if not rot:
        return float(np.abs(back - v).max())
    wb = np.sqrt(np.clip(1.0 - (back * back).sum(axis=1), 0.0, None))
    wv = np.sqrt(np.clip(1.0 - (v * v).sum(axis=1), 0.0, None))
    return float(max(np.abs(back - v).max(), np.abs(wb - wv).max()))


FLAT = 5e-3      # (the add-on's reader takes a single-block raw curve that moves less than this for padding)


def _quant_block(v, lo, span, tol, multi, rot=False):
    """One curve's frames in one block -> (type, param bytes (multi), codes (F, 3) or raw f32 bits, bits)."""
    rng = np.where(span > 0, span, 1.0)
    tnorm = np.where(span > 0, np.clip((v - lo) / rng, 0.0, 1.0), 0.0)     # (F, 3) in [0, 1]
    still = bool(np.all(v.max(axis=0) - v.min(axis=0) == 0))
    if multi:
        if still:
            u16 = np.clip(np.round(tnorm.mean(axis=0) * 65535.0), 0, 65535)
            back = np.repeat((lo + u16 / 65535.0 * span)[None], v.shape[0], axis=0)
            if _err(back, v, rot) <= tol:
                return 0, struct.pack("<3H", *(int(x) for x in u16)), None, 0
        rmin = np.clip(np.floor(tnorm.min(axis=0) * 255.0), 0, 255)
        rmax = np.clip(np.ceil(tnorm.max(axis=0) * 255.0), 0, 255)
        rr = np.maximum(rmax - rmin, 1)
        rmin = np.minimum(rmin, 255 - rr)
        a, w = rmin / 255.0, rr / 255.0
        par = struct.pack("<6B", *(int(x) for x in rmin), *(int(x) for x in rr))
    else:
        if still and _err(np.repeat(lo[None], v.shape[0], axis=0), v, rot) <= tol:
            return 0, b"", None, 0
        a, w = np.zeros(3), np.ones(3)
        par = b""
    tt = np.clip((tnorm - a) / w, 0.0, 1.0)
    best = None
    # (start near the bits the range needs: half a step within the tolerance)
    need = float((w * span).max()) / (2.0 * tol)
    first = int(min(19, max(3, np.ceil(np.log2(need + 1.0)) - 1))) if need > 0 else 3
    for bits in range(first, 20):
        den = (1 << bits) - 1
        q = np.round(tt * den)
        e = _err(lo + (a + q / den * w) * span, v, rot)
        if e <= tol:
            return bits - 2, par, q.astype(np.uint32), bits
        best = (e, q)
    raw = v.astype(np.float32)
    raw_ok = multi or float((v.max(axis=0) - v.min(axis=0)).max()) > FLAT
    if raw_ok and _err(raw.astype(np.float64), v, rot) < best[0]:
        return 18, par, raw.view(np.uint32), 32
    return 17, par, best[1].astype(np.uint32), 19


def _pack_bits(fields, F):
    """fields: [(codes (F, 3) uint32, bits)] in stream order -> (stride, bytes): frame by frame, MSB first."""
    stride = sum(3 * b for _c, b in fields)
    if stride == 0:
        return 0, b""
    M = np.zeros((F, stride), np.uint8)
    p = 0
    for codes, b in fields:
        if b == 0:
            continue
        sh = np.arange(b - 1, -1, -1, dtype=np.uint64)
        for j in range(3):
            M[:, p:p + b] = (codes[:, j:j + 1].astype(np.uint64) >> sh[None]) & 1
            p += b
    return stride, np.packbits(M.reshape(-1)).tobytes()


def write_block_clip(names, parents, rot, trans, scale=None, fps=30.0, game_path="", version=19, types=None,
                     part=None, evch=None, rest_rot=None, rest_trans=None, tolerance=None):
    """A new block-stream clip.
      names, parents: the bones (parents as indices, -1 for roots; a parent comes before its child)
      rot:   {bone index: [CAST-space (x, y, z, w) per frame]}   (a bone missing = identity)
      trans: {bone index: [CAST-space cm (x, y, z) per frame]}   (a bone missing = 0)
      scale: {bone index: [mesh-space (x, y, z) factors per frame]} (a bone missing = 1)
      rest_rot / rest_trans: the bones' bind (same spaces): a channel that holds its bind throughout is
        left to the game's rest (as its own clips do), any other is stored. Without them every rotation
        and translation is stored. A scale of 1 throughout is always left to the rest.
      part / evch: payloads to carry over (a clip's IK lists and events); by default the empty ones.
    -> bytes"""
    N = len(names)
    if len(parents) != N or N == 0 or N > 0x7FFF:
        raise BlockWriteError("bones and parents don't match")
    for i, p in enumerate(parents):
        if p >= i:
            raise BlockWriteError("bone %d (%s) comes before its parent" % (i, names[i]))
    if not (0.0 < float(fps) < 1000.0):
        raise BlockWriteError("frame rate %r" % fps)
    scale = scale or {}
    tol = dict(TOLERANCE, **(tolerance or {}))
    nf = max([len(v) for v in list(rot.values()) + list(trans.values()) + list(scale.values())] + [1])

    def frames(src, i, ident, conv):
        v = list(src.get(i) or [ident])
        if len(v) < nf:
            v += [v[-1]] * (nf - len(v))
        return conv(v[:nf])

    chans = {}                       # (bone, kind) -> (F, 3) internal, for the ones the stream carries
    for i in range(N):
        r = frames(rot, i, (0.0, 0.0, 0.0, 1.0), rot_internal)
        t = frames(trans, i, (0.0, 0.0, 0.0), trans_internal)
        s = frames(scale, i, (1.0, 1.0, 1.0), lambda v: np.asarray(v, np.float64).reshape(-1, 3))
        for kind, v, rest in (("rot", r, None if rest_rot is None or i not in rest_rot else rot_internal([rest_rot[i]])[0]),
                              ("trans", t, None if rest_trans is None or i not in rest_trans else trans_internal([rest_trans[i]])[0]),
                              ("scale", s, np.ones(3))):
            if not np.all(np.isfinite(v)):
                raise BlockWriteError("bone %s has a %s that isn't a number" % (names[i], kind))
            if rest is None or np.abs(v - rest[None]).max() > tol[kind] * 0.5:
                chans[(i, kind)] = v        # (else held at the rest: left to the game)
    cpb = 3 if any(k == "scale" for (_i, k) in chans) else 2
    if not chans:                    # (a clip that moves nothing still streams one curve)
        chans[(0, "rot")] = frames(rot, 0, (0.0, 0.0, 0.0, 1.0), rot_internal)
    order = [ch for _g, ch in sorted((cpb * b + KINDS.index(k), (b, k)) for (b, k) in chans)]   # (channel order)
    nc = len(order)

    # flags and bitmaps
    flags = {}
    for k in KINDS:
        a = []
        ns = no = 0
        for i in range(N):
            if (i, k) in chans:
                a.append(ns)
                ns += 1
            elif k == "scale":
                a.append(0xFFFF)
            else:
                a.append(0x8000 | no)
                no += 1
        if ns > 0x7FFF or no > 0x7FFF:
            raise BlockWriteError("too many bones")
        flags[k] = a
    nbits = cpb * N
    words = (nbits + 31) // 32
    om = np.zeros(words * 32, np.uint8)
    for i in range(N):
        for ci, k in enumerate(KINDS[:cpb]):
            if (i, k) not in chans:
                om[cpb * i + ci] = 1
    bitmap = np.packbits(om).reshape(-1, 4)[:, ::-1].tobytes()   # (MSB-first bits in little-endian words)

    # envelope and blocks
    sizes = block_sizes(nf)
    multi = len(sizes) > 1
    env = bytearray()
    envs = []
    for ch in order:
        lo, span = _envelope(chans[ch])
        envs.append((lo, span))
        env += struct.pack("<6f", *lo, *span)
    starts = [0]
    for s in sizes[:-1]:
        starts.append(starts[-1] + s)
    blocks = []
    for bi, (f0, fn) in enumerate(zip(starts, sizes)):
        tbytes, params, fields = bytearray(), bytearray(), []
        for ch, (lo, span) in zip(order, envs):
            v = chans[ch][f0:f0 + fn]
            t, par, codes, bits = _quant_block(v, lo, span, tol[ch[1]], multi, ch[1] == "rot")
            tbytes.append(t)
            params += par
            if bits:
                fields.append((codes, bits))
        stride, bits = _pack_bits(fields, fn)
        blocks.append({"stride": stride, "types": bytes(tbytes), "param": bytes(params),
                       "bits": bits if (stride or not multi) else None})

    # parts
    name_blob = b"".join(n.encode("latin1") + b"\0" for n in names)
    if types is None:
        types = [4] * N                        # (a joint; the caller gives the game's own codes when it has them)
    if part is None:
        part = b"\0\0\0\0IKEF\0\0\0\0IKEA\0\0\0\0" if version < 18 else b"\0\0\0\0"
    if evch is None:
        pth = (game_path or "").replace("\\", "/").encode("latin1", "replace") + b"\0"
        evch = struct.pack("<II", 0, len(pth)) + pth + b"\0\0\0\0"
    f32b = lambda x: struct.unpack("<I", struct.pack("<f", x))[0]
    flag7 = 0x10000 | (0x100 if cpb == 3 else 0) | (7 if multi else 0)
    P = {"version": int(version),
         "hdr": [f32b(fps), f32b((nf - 1) / fps), nf, 0, 2, 5, 2, N, len(name_blob)],
         "types": bytes(types),
         "arr": {"PRNT": struct.pack("<%dh" % N, *parents), "TRAI": struct.pack("<%dH" % N, *flags["trans"]),
                 "ROTI": struct.pack("<%dH" % N, *flags["rot"]), "SCAI": struct.pack("<%dH" % N, *flags["scale"])},
         "words": [POOL_W3, POOL_W4, (len(sizes) << 16) | N, POOL_W6, flag7, nf, f32b(fps)],
         "frame_table": b"", "dirs_raw": b"", "omit": bitmap, "present": bitmap, "static": b"",
         "names": b"NAME" + name_blob, "tail": b"PART" + part + b"EVCH" + evch}
    if multi:
        P.update(kind="multi", frame_starts=starts, env=bytes(env),
                 blocks=[dict(b, tpad=None, ppad=None) for b in blocks], trailer=None)
    else:
        b = blocks[0]
        P.update(kind="single", env=bytes(env), stride=b["stride"], btypes=b["types"], filler=None,
                 bits=b["bits"] or b"", trailer=None)
    data = join_block(P)
    P["hdr"][3] = data.find(b"PART", len(data) - len(P["tail"]))
    return join_block(P)
