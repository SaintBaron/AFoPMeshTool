"""
snowdrop_anim.py — Snowdrop (Snowdrop) .anim animation codec.

(From Joss's own AFOPWithAim add-on, unchanged here; AFoP Mesh Tool's anim_io.py puts what it decodes
onto the add-on's armatures.)

Extracted verbatim from the validated embedded codec in the Snowdrop Mesh Tool addon. Single-block and
multi-block .anim decoder, self-contained (struct + math; numpy optional). 'mesh' space output
matches the MMB bind convention (bind pose round-trips: translation exact, rotation ~1e-3 from cast
quantization). Rotation decode validated 161/161 bones on the banshee.

This module is the authoritative .anim codec; __init__.py imports from here rather than embedding it.
"""

# Single-block + multi-block .anim decoder. Self-contained (struct + math).
# 'mesh' space output matches the mmb b.matrix convention exactly (bind pose
# round-trips: translation exact, rotation ~1e-3 from cast quantization).
import struct


import math

# numpy is optional; only used to return convenient arrays if present
try:
    import numpy as _np
except Exception:
    _np = None

# type byte -> number of bits per component in the bitstream
TYPE_TO_BITS = [0] + [t + 2 for t in range(1, 18)] + [32]   # index == type byte
assert TYPE_TO_BITS[0] == 0 and TYPE_TO_BITS[1] == 3 and TYPE_TO_BITS[18] == 32

# internal->mesh axis matrix (verified): A = diag(-1,1,1) @ [[0,1,0],[0,0,1],[1,0,0]]
_A = ((0.0, -1.0, 0.0),
      (0.0, 0.0, 1.0),
      (1.0, 0.0, 0.0))


# --------------------------------------------------------------------------- #
#  small math helpers (no numpy dependency)                                   #
# --------------------------------------------------------------------------- #
def _quat_to_mat(x, y, z, w):
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    x, y, z, w = x / n, y / n, z / n, w / n
    return ((1 - 2 * (y * y + z * z), 2 * (x * y - z * w),     2 * (x * z + y * w)),
            (2 * (x * y + z * w),     1 - 2 * (x * x + z * z), 2 * (y * z - x * w)),
            (2 * (x * z - y * w),     2 * (y * z + x * w),     1 - 2 * (x * x + y * y)))


def _matmul(a, b):
    # (sum() over each row's three products, as before - Python 3.12+ adds floats with a compensated
    # sum, so the additions aren't written out - but without a generator per entry)
    a0, a1, a2 = a
    (b00, b01, b02), (b10, b11, b12), (b20, b21, b22) = b
    return ((sum((a0[0] * b00, a0[1] * b10, a0[2] * b20)), sum((a0[0] * b01, a0[1] * b11, a0[2] * b21)),
             sum((a0[0] * b02, a0[1] * b12, a0[2] * b22))),
            (sum((a1[0] * b00, a1[1] * b10, a1[2] * b20)), sum((a1[0] * b01, a1[1] * b11, a1[2] * b21)),
             sum((a1[0] * b02, a1[1] * b12, a1[2] * b22))),
            (sum((a2[0] * b00, a2[1] * b10, a2[2] * b20)), sum((a2[0] * b01, a2[1] * b11, a2[2] * b21)),
             sum((a2[0] * b02, a2[1] * b12, a2[2] * b22))))


def _transpose(m):
    return ((m[0][0], m[1][0], m[2][0]), (m[0][1], m[1][1], m[2][1]), (m[0][2], m[1][2], m[2][2]))


def _mat_to_quat(m):
    t = m[0][0] + m[1][1] + m[2][2]
    if t > 0:
        s = math.sqrt(t + 1.0) * 2
        w = 0.25 * s
        x = (m[2][1] - m[1][2]) / s
        y = (m[0][2] - m[2][0]) / s
        z = (m[1][0] - m[0][1]) / s
    else:
        d = (m[0][0], m[1][1], m[2][2]); i = d.index(max(d))
        if i == 0:
            s = math.sqrt(1 + m[0][0] - m[1][1] - m[2][2]) * 2
            w = (m[2][1] - m[1][2]) / s; x = 0.25 * s
            y = (m[0][1] + m[1][0]) / s; z = (m[0][2] + m[2][0]) / s
        elif i == 1:
            s = math.sqrt(1 - m[0][0] + m[1][1] - m[2][2]) * 2
            w = (m[0][2] - m[2][0]) / s; x = (m[0][1] + m[1][0]) / s
            y = 0.25 * s; z = (m[1][2] + m[2][1]) / s
        else:
            s = math.sqrt(1 - m[0][0] - m[1][1] + m[2][2]) * 2
            w = (m[1][0] - m[0][1]) / s; x = (m[0][2] + m[2][0]) / s
            y = (m[1][2] + m[2][1]) / s; z = 0.25 * s
    if w < 0:
        x, y, z, w = -x, -y, -z, -w
    return (x, y, z, w)


def _quat_mul(a, b):
    """Hamilton product of two (x, y, z, w) quaternions -> (x, y, z, w)."""
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz)


_A_T = _transpose(_A)


def cast_rotation_to_mesh(qx, qy, qz, qw):
    """Cast-space local quaternion -> mesh local quaternion (x, y, z, w)."""
    r = _quat_to_mat(qx, qy, qz, qw)
    return _mat_to_quat(_matmul(_matmul(_A, r), _A_T))


def cast_translation_to_mesh(tx, ty, tz):
    """Cast-space local translation (cm) -> mesh local translation (m)."""
    return (-0.01 * ty, 0.01 * tz, 0.01 * tx)


# --------------------------------------------------------------------------- #
#  v13 / pre-17 "delta container" quaternion + translation decode             #
#  Fully reverse-engineered and validated to ~1e-9 vs the .cast ground truth  #
#  (see SNOWDROP_ANIM_V13_HANDOVER.md). DROT (static) and ROTD (animated key-  #
#  frames) share this 6-byte smallest-three layout; DTRA is the 8-byte trans. #
# --------------------------------------------------------------------------- #
_DC_SC = math.sqrt(2.0) / 32767.0          # 15-bit value scale: range +-1/sqrt(2)
# Conjugation quaternion n = quaternion of N = -M (M is the improper game->cast
# basis map; conjugation by improper M equals conjugation by the proper rotation
# N = -M, so q_cast = n (x) q_game (x) conj(n)).
_DC_N = (-0.5, -0.5, 0.5, 0.5)


def _dc_qmul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz)


def dc_decode_quat(rec6):
    """Decode a 6-byte DROT/ROTD smallest-three record to a GAME-space (x,y,z,w) quat.

    3 x 16-bit little-endian slots; the 2-bit selector (omitted/largest component index)
    is bit15 of slots 0 and 1; each slot's low 15 bits are a value mapped by
    (v-16384)*sqrt(2)/32767 into [-1/sqrt2, 1/sqrt2]; the omitted component is the
    positive root of 1 - sum(stored^2)."""
    s = struct.unpack("<3H", rec6)
    sel = ((s[0] >> 15) & 1) | (((s[1] >> 15) & 1) << 1)
    comps = [((s[i] & 0x7FFF) - 16384) * _DC_SC for i in range(3)]
    q = [0.0, 0.0, 0.0, 0.0]
    j = 0
    for pos in range(4):
        if pos == sel:
            continue
        q[pos] = comps[j]
        j += 1
    rem = 1.0 - sum(c * c for c in comps)
    q[sel] = math.sqrt(rem) if rem > 0.0 else 0.0
    return tuple(q)


def dc_decode_quat8(rec8):
    """Decode an 8-byte DROT/ROTD record (the v10-v12 delta container) to a GAME-space (x,y,z,w) quat:
    four little-endian s16, each /16384 (identity is (0, 0, 0, 16384)). The same quaternion, in the
    same order and frame, as the 6-byte smallest-three record of v13 (static bones shared by a v12 and
    a v13 clip of one rig agree to 1e-4); stored whole instead. [AFoP Mesh Tool, from the game scan]"""
    x, y, z, w = struct.unpack("<4h", rec8)
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    return (x / n, y / n, z / n, w / n)


_DC_P20 = (1 << 20) - 1
_DC_P20_SC = math.sqrt(2.0) / _DC_P20


def dc_decode_quat8p(rec8):
    """Decode an 8-byte DROT/ROTD record of the v17+ delta container to a GAME-space (x,y,z,w) quat:
    a 20-bit smallest-three. Read the record as v = byte0 << 56 | (bytes 1..7 as a little-endian u56);
    then, from the low bit: bits 0-19 = the first kept component, 20-21 = 0, 22-23 = the index of the
    omitted (largest) component, 24-43 = the second kept component, 44-63 = the third. Kept components
    fill the other three slots in order (first, second, third) = (slot b, slot c, slot a) of the slots
    a<b<c left after removing the omitted one; each is (u - (2^20-1)/2) * sqrt2 / (2^20-1), and the
    omitted one is the positive root. Same quaternion and frame as the v13 6-byte record (static bones
    of v17/v19 clips match the static pose of block-stream clips of the same rig to 1e-4 deg).
    [AFoP Mesh Tool, from the game scan]"""
    v = (rec8[0] << 56) | int.from_bytes(rec8[1:8], "little")
    sel = (v >> 22) & 3
    c = [((v >> 44) & _DC_P20), ((v >> 24) & _DC_P20), (v & _DC_P20)]
    a, b, cc = [p for p in range(4) if p != sel]
    q = [0.0, 0.0, 0.0, 0.0]
    q[b] = (c[0] - _DC_P20 / 2.0) * _DC_P20_SC
    q[cc] = (c[1] - _DC_P20 / 2.0) * _DC_P20_SC
    q[a] = (c[2] - _DC_P20 / 2.0) * _DC_P20_SC
    rem = 1.0 - q[0] * q[0] - q[1] * q[1] - q[2] * q[2] - q[3] * q[3]
    q[sel] = math.sqrt(rem) if rem > 0.0 else 0.0
    return tuple(q)


def dc_decode_quatf(rec16):
    """Decode a 16-byte DROT/ROTD record (v17-v19 delta container): float32 (x, y, z, w), GAME space,
    same frame as the packed records (static bones match a block-stream clip of the rig exactly).
    [AFoP Mesh Tool, from the game scan]"""
    x, y, z, w = struct.unpack("<4f", rec16)
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    return (x / n, y / n, z / n, w / n)


def dc_decode_transf_cast(rec12):
    """Decode a 12-byte DTRA/TRAD record (v17+ delta container): float32 (x, y, z) in metres, game
    frame -> CAST-space cm, by the same axis mapping as the packed record: (z, -x, y) * 100.
    [AFoP Mesh Tool, from the game scan]"""
    x, y, z = struct.unpack("<3f", rec12)
    return (z * 100.0, -x * 100.0, y * 100.0)


def dc_quat_to_cast(qg):
    """GAME-space quat -> CAST-space quat via conjugation by n (= -M rotation)."""
    return _dc_qmul(_dc_qmul(_DC_N, qg), (-_DC_N[0], -_DC_N[1], -_DC_N[2], _DC_N[3]))


def cast_quat_to_game(qc):
    """The inverse of dc_quat_to_cast: CAST-space quat -> GAME-space. [AFoP Mesh Tool]"""
    ni = (-_DC_N[0], -_DC_N[1], -_DC_N[2], _DC_N[3])
    return _dc_qmul(_dc_qmul(ni, qc), _DC_N)


def mesh_rotation_to_cast(qx, qy, qz, qw):
    """The inverse of cast_rotation_to_mesh: mesh local quaternion -> cast-space. [AFoP Mesh Tool]"""
    r = _quat_to_mat(qx, qy, qz, qw)
    return _mat_to_quat(_matmul(_matmul(_transpose(_A), r), _A))


def mesh_translation_to_cast(mx, my, mz):
    """The inverse of cast_translation_to_mesh: mesh local translation (m) -> cast-space (cm)."""
    return (100.0 * mz, -100.0 * mx, 100.0 * my)


def dc_decode_trans_cast(rec8):
    """Decode an 8-byte DTRA record to CAST-space cm translation.

    4 x s16 (a, b, c, d): position is (c, -a, b) * 100/32767, and the LOW NIBBLE of the 4th
    value is a power-of-2 scale exponent -- cast = (c, -a, b) * (100/32767) * 2**(d & 0xF). The
    exponent lets the 15-bit position fit large world-space offsets: skeleton bones carry exp 0
    (1x), root/pelvis/weapon-mount bones exp 1 (2x), and world-anchor/camera bones exp 2 (4x).
    Validated to ~1e-4 cm against the .cast on v13 (p_dflt_*) and v18 (fpp_bow_*). This replaces
    the earlier name-based "*ToWorld_Target -> 2x" heuristic, which both over-applied (v13 anchors
    that are really 1x) and under-applied (v18 anchors that are 4x)."""
    a, b, c, d = struct.unpack("<4h", rec8)
    k = (100.0 / 32767.0) * (1 << (d & 0xF))
    return (c * k, -a * k, b * k)


def _dc_slerp(q0, q1, t):
    """Shortest-arc slerp between two (x,y,z,w) quats."""
    dot = sum(q0[i] * q1[i] for i in range(4))
    if dot < 0.0:
        q1 = tuple(-v for v in q1)
        dot = -dot
    if dot > 0.9995:
        out = tuple(q0[i] + t * (q1[i] - q0[i]) for i in range(4))
    else:
        th0 = math.acos(max(-1.0, min(1.0, dot)))
        th = th0 * t
        s0 = math.sin(th0 - th) / math.sin(th0)
        s1 = math.sin(th) / math.sin(th0)
        out = tuple(s0 * q0[i] + s1 * q1[i] for i in range(4))
    n = math.sqrt(sum(v * v for v in out)) or 1.0
    return tuple(v / n for v in out)


# --------------------------------------------------------------------------- #
#  bitstream reader (MSB-first within a big-endian 40-bit window)             #
# --------------------------------------------------------------------------- #
def _read_bits(data, bit_pos, nbits):
    if nbits == 0:
        return 0
    byte = bit_pos >> 3
    window = int.from_bytes(data[byte:byte + 5].ljust(5, b"\x00"), "big")
    return (window >> (40 - nbits - (bit_pos & 7))) & ((1 << nbits) - 1)


# --------------------------------------------------------------------------- #
#  container                                                                  #
# --------------------------------------------------------------------------- #
class AnimClip(object):
    """Parsed .anim header + block directory + envelope + raw stream bytes."""

    def __init__(self, data):
        self.data = data
        self._parse()

    # -- chunk helpers ------------------------------------------------------ #
    def _find(self, tag, start=0):
        i = self.data.find(tag, start)
        if i < 0:
            raise ValueError("chunk %r not found" % tag)
        return i

    def _parse(self):
        d = self.data
        self.undecoded_stream = None
        if d[:4] != b"ANIM":
            # magic 0x4d494e41 little-endian == b"ANIM"
            pass
        (self.version,) = struct.unpack_from("<I", d, 4)
        _fps = struct.unpack_from("<f", d, 8)[0] if len(d) >= 12 else 30.0
        self.fps = _fps if 1.0 <= _fps <= 240.0 else 30.0      # (the header's frame rate)
        # Chunk order is PRNT, TRAI, ROTI, SCAI, NAME; each is a 4-byte tag + nbones*2
        # payload, so they are evenly spaced. PRNT/TRAI are early (before any dense
        # bitstream) so find() locates them correctly, making nbones reliable. ROTI/SCAI
        # can be PRECEDED by a false tag match -- the bytes "ROTI"/"SCAI" sometimes appear
        # inside the TRAI/ROTI payload or the bitstream on short clips -- so we locate them
        # at the predicted strided offset and only fall back to find() if the tag isn't
        # there. (Naive find() desynced these short clips entirely.)
        prnt = self._find(b"PRNT")
        trai = self._find(b"TRAI", prnt + 4)

        # Container detection by STRUCTURE, not the version field. The pre-17-style "delta" container
        # places DTRA/DROT/DSCA chunks between PRNT and TRAI; the v17+ "block-stream" container has
        # TRAI directly after PRNT. Crucially the delta container is NOT exclusive to version<=13 --
        # some version-17 files use it too (e.g. tiny single-bone 'Marker' rig clips), so we must key
        # on chunk presence, not self.version. (This was the pr_msv "v17 held" mystery.)
        dtra = d.find(b"DTRA", prnt + 4)
        if 0 <= dtra < trai:
            self._parse_delta_container(prnt, dtra, trai)
            return
        if d.find(b"TRFO", prnt + 4, trai) >= 0:
            self._parse_legacy(prnt, trai)
            return

        self.nbones = (trai - (prnt + 4)) // 2
        N = self.nbones
        stride = 4 + N * 2

        def _locate(tag, expected, search_from):
            if 0 <= expected and expected + 4 <= len(d) and d[expected:expected + 4] == tag:
                return expected
            return self._find(tag, search_from)

        roti = _locate(b"ROTI", trai + stride, trai + 4)
        self._scai = _locate(b"SCAI", trai + 2 * stride, roti + 4)

        self.parent = list(struct.unpack_from("<%dh" % N, d, prnt + 4))
        self.trai = list(struct.unpack_from("<%dH" % N, d, trai + 4))
        self.roti = list(struct.unpack_from("<%dH" % N, d, roti + 4))

        # names (NAME order == skeleton DFS preorder).
        # The literal bytes "NAME" can occur inside the dense block bitstream, which on long
        # cinematic clips is the bulk of the file -- so the FIRST "NAME" after SCAI is sometimes a
        # FALSE match and decodes the names as binary garbage (e.g. dancefight_02_tukari: a false
        # NAME 1810 bytes before the real one made the name-walk read junk and mis-key every bone).
        # The real names block is exactly `namesize` bytes (header field @40) holding N
        # nul-terminated strings, so the genuine NAME chunk is the first occurrence whose N-name
        # walk consumes 0 < consumed <= namesize with an all-zero (padding) tail. Fall back to the
        # first occurrence when nothing qualifies, preserving behavior on clips whose @40 field is
        # not a names size (e.g. the pre-17 delta-family headers).
        namesize = struct.unpack_from("<I", d, 40)[0] if len(d) >= 44 else 0
        name_off = None
        scan = self._scai + 4
        while True:
            j = d.find(b"NAME", scan)
            if j < 0:
                break
            scan = j + 4
            pp = j + 4
            try:
                for _ in range(N):
                    pp = d.index(b"\x00", pp) + 1
            except ValueError:
                continue
            consumed = pp - (j + 4)
            if namesize > 0 and 0 < consumed <= namesize and not any(d[pp:j + 4 + namesize]):
                name_off = j
                break
        if name_off is None:
            name_off = self._find(b"NAME", self._scai + 4)
        self._name_off = name_off          # (the audit uses this one: "NAME" can occur by chance in a bitstream)
        p = name_off + 4
        names = []
        for _ in range(N):
            e = d.index(b"\x00", p)
            names.append(d[p:e].decode("latin1"))
            p = e + 1
        self.names = names
        self.name_to_index = {n: i for i, n in enumerate(names)}

        # number of animated channels in the stream; if zero the clip is an
        # all-static rest/bind pose (every TRAI/ROTI has the 0x8000 static bit).
        self.n_anim_rot = sum(1 for v in self.roti if v < 0x8000)
        self.n_anim_trans = sum(1 for v in self.trai if v < 0x8000)
        self.is_rest_pose = (self.n_anim_rot == 0 and self.n_anim_trans == 0)

        # nframes always lives at the fixed header slot (pool + 32).
        scai = self._scai
        pool = scai + 4 + N * 2
        (self.nframes,) = struct.unpack_from("<I", d, pool + 32)
        self._pool = pool

        if not self.is_rest_pose and self._all_blocks_empty(pool):
            # Flagged as animated, but every block is EMPTY (stride 0, no type/param/bitstream: the
            # 0xFFFFFFFF offsets) -- the channels never move, and their one value is in the static
            # pool like any other static channel. So it is a held pose. [AFoP Mesh Tool, game scan]
            self.is_rest_pose = True
            self.empty_blocks = True

        if self.is_rest_pose:
            # No compressed block stream. The pose is held as static values; the
            # importer's imported rig (from the .mmb) already carries this bind
            # pose, so no animated channels are produced. _parse_static_pose()
            # can recover the stored values on demand.
            self.single_block = False
            self.ncurve = 0
            self.blocks = []
            self.frame_bounds = [0, max(self.nframes, 1)]
            self.envelope_off = None
            self.base = None
            self._audit_coverage()
            return

        if self._is_single_block(pool):
            self._parse_single_block(pool)
        else:
            self.single_block = False
            self._parse_blocks()

        self._audit_coverage()

    def _all_blocks_empty(self, pool):
        """True when the clip's block stream holds no data at all: a single block whose header has
        stride 0 and no type array, or a block directory whose every entry is (0, -1, -1, -1)."""
        d = self.data
        if pool + 68 > len(d):
            return False
        u = struct.unpack_from("<17I", d, pool)
        nblk = struct.unpack_from("<H", d, pool + 22)[0]
        if nblk == 1 and u[13] == 0 and u[14] == 0xFFFFFFFF and u[16] == 0xFFFFFFFF:
            return True
        n = min((len(d) - pool) // 4, 0x8000)
        w = struct.unpack_from("<%dI" % n, d, pool)
        term = next((i for i, v in enumerate(w) if v == 0xFFFFFFFF), None)
        if term is None or nblk == 0:
            return False
        ents = w[term + 1:term + 1 + 4 * nblk]
        if len(ents) < 4 * nblk:
            return False
        return all(ents[k] == 0 and ents[k + 1] == ents[k + 2] == ents[k + 3] == 0xFFFFFFFF
                   for k in range(0, 4 * nblk, 4))

    # -- byte-coverage audit ------------------------------------------------ #
    def _audit_coverage(self):
        """Account for every byte in the file. Builds the set of regions the parser
        understands and records any unexplained run longer than the alignment-padding
        threshold in self.coverage_warnings (does NOT raise -- loading still succeeds).

        Purpose: surface unknown structure (new chunks, format variants) immediately
        instead of silently ignoring it, the way the TYPE chunk and PART/EVCH tail went
        unnoticed until audited. Anything flagged here is something we don't yet model."""
        d = self.data
        N = len(d)
        self.coverage_warnings = []
        nb = self.nbones
        spans = []  # (start, end, label)
        spans.append((0, 8, "magic+version"))
        spans.append((8, 44, "header (fps,duration,nframes,tail_off,counts,nbones,namesize)"))
        # optional TYPE chunk at 44
        if d[44:48] == b"TYPE":
            spans.append((44, 48, "TYPE tag"))
            spans.append((48, 48 + nb, "TYPE per-bone codes"))
        # flag chunks PRNT/TRAI/ROTI/SCAI: locate each tag, cover tag+payload
        prev_end = 0
        for tag in (b"PRNT", b"TRAI", b"ROTI", b"SCAI"):
            i = d.find(tag, 44)
            if i >= 0:
                spans.append((i, i + 4 + nb * 2, tag.decode()))
        # animation pool: directory + envelope + blocks (only if not rest)
        if not getattr(self, "is_rest_pose", False) and getattr(self, "ncurve", 0):
            pool = self._pool
            if self.single_block:
                # Single-block layout: directory(pool..env), envelope, type array, bitstream.
                # No PARAM array; stride (_sb_stride) is in BITS/frame.
                if self.envelope_off is not None:
                    spans.append((pool, self.envelope_off, "sb directory"))
                    spans.append((self.envelope_off,
                                  self.envelope_off + self.ncurve * 24, "sb envelope"))
                spans.append((self._sb_type_off,
                              max(self._sb_type_off + self.ncurve, self.base or 0), "sb type array (+filler)"))
                bs_bytes = (self._sb_stride * self.nframes + 7) // 8
                spans.append((self.base, self.base + bs_bytes, "sb bitstream"))
            else:
                if self.envelope_off is not None:
                    spans.append((pool, self.envelope_off, "block directory"))
                    spans.append((self.envelope_off,
                                  self.envelope_off + self.ncurve * 24, "envelope"))
                for bi, blk in enumerate(self.blocks):
                    stride, toff, poff, boff = blk
                    f0, f1 = self.frame_bounds[bi], self.frame_bounds[bi + 1]
                    nfb = f1 - f0
                    bs_bytes = (stride * nfb + 7) // 8   # multi-block stride is BITS/frame
                    spans.append((toff, toff + self.ncurve, "blk%d type" % bi))
                    spans.append((poff, poff + self.ncurve * 6, "blk%d param" % bi))
                    spans.append((boff, boff + bs_bytes, "blk%d bitstream" % bi))
        # NAME + names
        nm = getattr(self, "_name_off", None)
        if nm is None:
            nm = d.find(b"NAME", self._scai + 4)
        if getattr(self, "is_rest_pose", False) and nm > self._scai:
            # a clip that moves nothing keeps its held pose in the pool: header, channel bitmaps and
            # the static records (read by read_static_pose) -- the whole span up to NAME
            spans.append((self._scai + 4 + nb * 2, nm, "static pose pool"))
        if nm >= 0:
            # names block: tag + the null-terminated names up to namesize
            namesize = struct.unpack_from("<I", d, 40)[0] if N > 44 else 0
            spans.append((nm, nm + 4, "NAME tag"))
            spans.append((nm + 4, nm + 4 + max(namesize, 0), "bone names"))
        # tail: PART / EVCH (event + IK-binding); model as one opaque-but-known region
        part = d.find(b"PART", nm + 4 if nm >= 0 else 0)
        if part >= 0:
            spans.append((part, N, "PART/EVCH tail (events + IK binding)"))

        # merge spans and find gaps
        spans = [s for s in spans if s[0] < s[1] and s[0] >= 0 and s[1] <= N]
        spans.sort()
        covered = [False] * (N + 1)
        for st, en, _lbl in spans:
            for k in range(st, min(en, N)):
                covered[k] = True
        PAD_THRESHOLD = 16   # runs of <=16 bytes are treated as alignment padding
        run_start = None
        for k in range(N + 1):
            is_gap = (k < N and not covered[k])
            if is_gap and run_start is None:
                run_start = k
            elif not is_gap and run_start is not None:
                length = k - run_start
                chunk = d[run_start:k]
                filler = length <= 64 and (not any(chunk) or set(chunk) <= {0x7F, 0xFA})
                if not filler:    # (zero runs, and the 7F FA filler some encoders write, up to 64 bytes are padding)
                    # a non-trivial unexplained run, or any NON-zero run (zeros = padding)
                    if length > PAD_THRESHOLD or (length <= PAD_THRESHOLD and any(chunk)):
                        # ignore small all-zero padding; flag everything else
                        if not (length <= PAD_THRESHOLD and not any(chunk)):
                            self.coverage_warnings.append(
                                "unexplained %d bytes at 0x%x: %s"
                                % (length, run_start, chunk[:24].hex(" ")))
                run_start = None

    # -- single-block ("short clip") path ----------------------------------- #
    def _is_single_block(self, pool):
        """A single-block clip has a valid TYPE array under the +20 sub-header
        formula AND its per-curve frame-bit total equals the stored stride u[13]
        (== Sum framebits). Multi-block clips fail both tests.

        The header curve count (u16-u14-1) can undercount by one when the type array ends in
        a trailing entry the stride still includes (the single-block analogue of the multi-block
        2-byte PARAM pad), so accept if EITHER that count or count+1 makes the bit sum equal the
        stride -- matching _parse_single_block's own ncurve resolution. Without this, valid
        single-block clips (e.g. chi_flinch_*: hdr=39 sums to 1503, but the real 40 curves sum to
        the stride 1515) were misrouted to the multi-block path and failed to decode."""
        d = self.data
        u = struct.unpack_from("<20I", d, pool)
        base_nc = u[16] - u[14] - 1
        if base_nc <= 0 or base_nc > 5000:
            return False
        type_off = pool + u[14] + 20

        def cum_for(nc):
            if nc <= 0 or type_off + nc > len(d):
                return None
            if any(d[type_off + k] > 18 for k in range(nc)):
                return None
            tot = 0
            for k in range(nc):
                b = TYPE_TO_BITS[d[type_off + k]]
                tot += 0 if b == 0 else (96 if b == 32 else b * 3)
            return tot

        # (and it can OVERcount by one or two when the type array is followed by filler bytes --
        # 0x7F / 0xFA after the real entries, e.g. fpp_st_flinch_foliage_r_01: 33 real of 35)
        for nc in (base_nc, base_nc + 1, base_nc - 1, base_nc - 2):
            c = cum_for(nc)
            if c is not None and c == u[13]:
                return True
        return False

    def _parse_single_block(self, pool):
        """Single-block layout: sub-headers relative to pool+20.
            env_off  = (u[12]>>16)+20    type_off = u[14]+20
            base     = u[16]+20  (bitstream base, == type_off+ncurve+1)
            ncurve   = u[16]-u[14]-1     stride = u[13] bits/frame  nframes = u[8]
        Frame-major: curve ci at bitpos = cum(ci) + frame*stride; cum accumulates
        per-curve frame bits (const 0, f32 96, quantized bits*3). Simple dequant
        (no recMin/recRange sub-range; there is no PARAM array)."""
        d = self.data
        u = struct.unpack_from("<20I", d, pool)
        self.single_block = True
        self.blocks = []
        self.envelope_off = pool + (u[12] >> 16) + 20
        self._sb_type_off = pool + u[14] + 20
        self.base = pool + u[16] + 20                 # bitstream base (byte offset)
        self._sb_stride = u[13]                        # frame stride in bits
        self.nframes = u[8]
        self.fps = 30.0
        self.frame_bounds = [0, self.nframes]

        # ncurve: the header's u16-u14-1 is almost always the curve count, but on some clips
        # the type array is one byte longer (the field undercounts by one -- the single-block
        # analogue of the multi-block 2-byte PARAM pad). The STRIDE (u13 = total frame bits)
        # is reliable, so pick whichever of {hdr, hdr+1} makes the per-curve frame-bit sum
        # equal the stride. Try the header value first so a trailing type-0 (0-bit const)
        # curve doesn't cause a spurious +1.
        # ncurve: single-block carries EVERY animated-flagged channel inline -- the static ones as
        # 0-bit type-0 "const" curves, not omitted -- so the true ncurve is the flagged-channel count
        # (n_anim_rot + n_anim_trans). The header's u16-u14-1 undercounts when the type array ends in
        # type-0 entries (0 bits -> the stride can't disambiguate), which made the importer see a
        # phantom omission and hunt for a skip bitmap single-block doesn't have. Prefer the flagged
        # count, then the header value, then +1; accept the first whose type array sums to the stride.
        def _fb(t):
            bb = TYPE_TO_BITS[t]
            return 0 if bb == 0 else (96 if bb == 32 else bb * 3)

        hdr_ncurve = u[16] - u[14] - 1
        flagged = getattr(self, "n_anim_rot", 0) + getattr(self, "n_anim_trans", 0)
        # Some single-block clips DO omit channels via the per-channel skip bitmap (the same one
        # multi-block uses) and pad the type array with trailing 0-bit entries. For those the true
        # curve count is (flagged - omitted): preferring `flagged` would treat the padding as real
        # const curves, leave the omission undetected, and shift the whole curve->bone walk by one
        # at the first omitted channel (cascading garbage -- e.g. creature rigs where C_neck/C_jaw
        # is omitted). Count the bitmap omissions and try (flagged - n_skip) FIRST; the stride-sum
        # check below rejects it if the bitmap was mislocated, falling back to the old preference.
        _raw = _read_skip_bitmap(self)
        n_skip = len(_raw) if _raw else 0
        cand = []
        if n_skip > 0:
            cand.append(flagged - n_skip)
        cand += [flagged, hdr_ncurve, hdr_ncurve + 1]
        chosen = None
        for nc in cand:
            if nc <= 0 or self._sb_type_off + nc > len(d):
                continue
            types = [d[self._sb_type_off + k] for k in range(nc)]
            if any(t > 18 for t in types):
                continue
            if sum(_fb(t) for t in types) == self._sb_stride:
                chosen = nc
                break
        if chosen is None:
            chosen = hdr_ncurve
        self.ncurve = chosen
        self._sb_bits = [TYPE_TO_BITS[d[self._sb_type_off + k]] for k in range(self.ncurve)]
        cum = [0]
        for b in self._sb_bits:
            cum.append(cum[-1] + (0 if b == 0 else (96 if b == 32 else b * 3)))
        self._sb_cum = cum
        assert cum[-1] == self._sb_stride, "framebit total %d != stride %d" % (cum[-1], self._sb_stride)

    def _decode_curve_single(self, ci):
        d = self.data
        vmin, span = self.envelope(ci)
        b = self._sb_bits[ci]
        stride = self._sb_stride
        base_bits = self.base * 8 + self._sb_cum[ci]
        F = self.nframes
        out = [[0.0, 0.0, 0.0] for _ in range(F)]
        if b == 0:                                     # constant
            for f in range(F):
                out[f] = [vmin[0], vmin[1], vmin[2]]
            return out
        if b == 32:                                    # raw big-endian f32
            for f in range(F):
                bp = base_bits + f * stride
                for j in range(3):
                    uu = _read_bits(d, bp + j * 32, 32)
                    out[f][j] = struct.unpack(">f", struct.pack(">I", uu))[0]
            return out
        denom = (1 << b) - 1                           # quantized, simple model
        for f in range(F):
            bp = base_bits + f * stride
            for j in range(3):
                uu = _read_bits(d, bp + j * b, b)
                out[f][j] = vmin[j] + (uu / denom) * span[j]
        return out

    def is_degenerate_rot_curve(self, ci):
        """True if a single-block rotation curve's stored data is FLAT (all frames within
        a tiny epsilon) AND pinned at the envelope minimum. Verified against hunter.exe:
        such slots are NOT live animation -- the engine ignores them and uses the bone's
        rest rotation. The detector was validated across every rotation curve of
        ban_fly_normal_01: it fires on exactly the 1 static-local bone (C_tail_01), with
        ZERO false positives on the 160 genuinely-animated rotation curves and ZERO misses.
        The zero-false-positive property is the safety invariant -- it can never corrupt a
        bone that has real stream animation."""
        if not getattr(self, "single_block", False):
            return False
        if self._sb_bits[ci] != 32:
            return False
        d = self.data
        stride = self._sb_stride
        base_bits = self.base * 8 + self._sb_cum[ci]
        F = self.nframes
        cols = [[], [], []]
        for f in range(F):
            bp = base_bits + f * stride
            for j in range(3):
                uu = _read_bits(d, bp + j * 32, 32)
                v = struct.unpack(">f", struct.pack(">I", uu))[0]
                # A non-finite bit pattern (NaN/inf) is not "flat" and must not pass the
                # range test below (NaN comparisons are always False, which would falsely
                # qualify the curve). Reject immediately.
                if v != v or v == float("inf") or v == float("-inf"):
                    return False
                cols[j].append(v)
        # flat across frames? (range metric; threshold chosen well below the smallest
        # genuinely-animated rotation range of 0.011, with margin: C_tail_01 = 0.0027)
        for j in range(3):
            lo, hi = min(cols[j]), max(cols[j])
            if (hi - lo) > 5.0e-3:
                return False
        # pinned at envelope min (the padding signature)?
        vmin, _span = self.envelope(ci)
        return all(abs(cols[j][0] - vmin[j]) < 5.0e-3 for j in range(3))

    def _parse_legacy(self, prnt, trai):
        """The pre-v10 layout (v5/v7/v8; 16 clips in the game, all for the old 'Marker/Hips/Spine'
        test rig). [AFoP Mesh Tool, from the game scan]
          PRNT  N s16 parents, then a 'TRFO' bind pose: 48 bytes a bone, three float groups each
                stored in REVERSE order -- (pad, z, y, x) translation in metres, (w, z, y, x)
                rotation, then scale (always 1);
          TRAI/ROTI  0xFFFF = static (the TRFO value), else a track index;
          TRAD  float (x, y, z) metres, ROTD  s16 (x, y, z, w) / 16384 -- frame-major tracks
                (index + frame * n_animated), in the same game frame as the v10+ records.
        Checked from inside the files: every animated track passes through its bone's TRFO value
        (rotations to 0.008 deg, translations exactly), and the rotations sit in the same frame
        as the v10+ clips of the rig."""
        d = self.data
        roti = d.find(b"ROTI", trai + 4)
        rotd = d.find(b"ROTD", roti + 4)
        trad = d.find(b"TRAD", trai + 4)
        scai = d.find(b"SCAI", rotd + 4)
        N = (rotd - (roti + 4)) // 2 if 0 <= roti < rotd else 0
        self.nbones = N
        self.parent = list(struct.unpack_from("<%dh" % N, d, prnt + 4)) if N else []
        self.trai = list(struct.unpack_from("<%dH" % N, d, trai + 4)) if N else []
        self.roti = list(struct.unpack_from("<%dH" % N, d, roti + 4)) if N else []
        name = d.find(b"NAME", rotd + 4)
        names = []
        p = name + 4
        for _ in range(N if name >= 0 else 0):
            e = d.index(b"\x00", p)
            names.append(d[p:e].decode("latin1"))
            p = e + 1
        self.names = names
        self.name_to_index = {n: i for i, n in enumerate(names)}
        self.n_anim_rot = sum(1 for v in self.roti if v != 0xFFFF)
        self.n_anim_trans = sum(1 for v in self.trai if v != 0xFFFF)
        self.nframes = max(1, struct.unpack_from("<I", d, 16)[0]) if len(d) >= 20 else 1
        fps = struct.unpack_from("<f", d, 8)[0] if len(d) >= 12 else 30.0
        self.fps = fps if 1.0 <= fps <= 240.0 else 30.0
        self.delta_container = False
        self.legacy_layout = True
        self.coverage_warnings = []
        tf = prnt + 4 + 2 * N
        self._trfo = tf + 4 if d[tf:tf + 4] == b"TRFO" else -1
        self._trad, self._rotd = trad, rotd
        nf = self.nframes
        ok = (self._trfo > 0 and self._trfo + 48 * N <= len(d) and trad > 0 and scai > rotd
              and (rotd - (roti + 4)) == 2 * N
              and (scai - (rotd + 4)) == 8 * self.n_anim_rot * nf
              and (roti - (trad + 4)) == 12 * self.n_anim_trans * nf)
        if not ok:
            self.is_rest_pose = False
            self._mark_undecoded("legacy pre-v10 layout (v%s) with unexpected section sizes -- held at bind"
                                 % self.version)
            return
        self.is_rest_pose = (self.n_anim_rot == 0 and self.n_anim_trans == 0)
        self._nkeyframes = nf

    def _decode_legacy(self, space="mesh", static_only=False):
        """Per-bone animation of a pre-v10 clip (see _parse_legacy), every bone, every frame
        (static channels repeat their TRFO value). static_only: just the TRFO pose."""
        d = self.data
        nf = 1 if static_only else self.nframes
        na_r, na_t = self.n_anim_rot, self.n_anim_trans

        def conv_rot(qg):
            if space == "internal":
                return qg
            qc = dc_quat_to_cast(qg)
            return qc if space == "cast" else cast_rotation_to_mesh(*qc)

        def conv_trans(tg):
            tc = (tg[2] * 100.0, -tg[0] * 100.0, tg[1] * 100.0)     # (game m -> cast cm, as the float records)
            return tc if space in ("internal", "cast") else cast_translation_to_mesh(*tc)

        out = {}
        for i, n in enumerate(self.names):
            b = struct.unpack_from("<12f", d, self._trfo + 48 * i)
            slot = {}
            if static_only or self.roti[i] == 0xFFFF:
                if not static_only or self.roti[i] == 0xFFFF:
                    q = (b[7], b[6], b[5], b[4])
                    m = math.sqrt(sum(v * v for v in q)) or 1.0
                    slot["rot"] = [conv_rot(tuple(v / m for v in q))] * nf
            else:
                r = []
                for f in range(nf):
                    x, y, z, w = struct.unpack_from("<4h", d, self._rotd + 4 + 8 * (self.roti[i] + f * na_r))
                    m = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
                    r.append(conv_rot((x / m, y / m, z / m, w / m)))
                slot["rot"] = r
            if static_only or self.trai[i] == 0xFFFF:
                if not static_only or self.trai[i] == 0xFFFF:
                    slot["trans"] = [conv_trans((b[3], b[2], b[1]))] * nf
            else:
                slot["trans"] = [conv_trans(struct.unpack_from("<3f", d, self._trad + 4 + 12 * (self.trai[i] + f * na_t)))
                                 for f in range(nf)]
            if slot:
                out[n] = slot
        return out

    def _mark_undecoded(self, reason):
        """A NON-rest clip whose compressed stream uses a layout we don't decode yet (the tiny
        stride-0 const-block weapon clips, or a short clip whose pool desynced). Load it as a valid
        object with NO animated stream so callers succeed (the importer holds every channel at the
        .mmb bind) instead of crashing. Records the reason in coverage_warnings and on
        self.undecoded_stream so the importer/scanner can surface it rather than silently mislead."""
        self.single_block = False
        self.ncurve = 0
        self.blocks = []
        self.envelope_off = None
        self.base = None
        self.frame_bounds = [0, 1]                  # treat as a single held pose
        self.undecoded_stream = reason
        if not hasattr(self, "coverage_warnings") or self.coverage_warnings is None:
            self.coverage_warnings = []
        self.coverage_warnings.append("undecoded stream: " + reason)
        return

    def _parse_delta_container(self, prnt, dtra, trai):
        """Pre-17-style delta/keyframe container: TYPE/PRNT/DTRA/DROT/DSCA/TRAI/TRAD/ROTI/ROTD/
        SCAI/SCAD/NAME. Used by all version<=13 clips and by some version-17 files (detection is by
        chunk structure, not version). The compressed block-stream decode does not apply; instead the
        skeleton + per-channel flags (which reuse the 0x8000 static-bit convention) are read here.

        Fully-static clips are rest poses and are fully handled: there are no keyframes, so nothing
        needs the not-yet-validated DROT/DTRA value conventions -- the importer just leaves bones at
        the .mmb bind, exactly as for a v17 rest pose. Clips that DO carry animated channels are kept
        in the graceful held state, since decoding their DROT/ROTD/DTRA values correctly needs the
        component order/sign convention pinned against a .cast (see SNOWDROP_ANIM_V13_HANDOVER.md)."""
        d = self.data
        N = (dtra - (prnt + 4)) // 2          # PRNT payload (u16 parents) ends where DTRA begins
        self.nbones = N
        self.parent = list(struct.unpack_from("<%dh" % N, d, prnt + 4))

        drot = d.find(b"DROT", dtra + 4)
        trad = d.find(b"TRAD", trai + 4)
        roti = d.find(b"ROTI", trai + 4)
        rotd = d.find(b"ROTD", roti + 4)
        scai = d.find(b"SCAI", rotd + 4)
        name = d.find(b"NAME", scai + 4)
        self._scai = scai
        # chunk offsets (point at the 4-byte tag; payload starts +4) for the decoder
        self._dtra = dtra
        self._drot = drot
        self._trad = trad if (0 <= trad < roti) else -1
        self._rotd = rotd
        self.trai = list(struct.unpack_from("<%dH" % N, d, trai + 4))
        self.roti = list(struct.unpack_from("<%dH" % N, d, roti + 4))

        p = name + 4
        names = []
        for _ in range(N):
            e = d.index(b"\x00", p)
            names.append(d[p:e].decode("latin1"))
            p = e + 1
        self.names = names
        self.name_to_index = {n: i for i, n in enumerate(names)}

        self.n_anim_rot = sum(1 for v in self.roti if v < 0x8000)
        self.n_anim_trans = sum(1 for v in self.trai if v < 0x8000)
        self.is_rest_pose = (self.n_anim_rot == 0 and self.n_anim_trans == 0)

        # The delta container has no block stream we decode; these keep the object shape uniform.
        self.single_block = False
        self.ncurve = 0
        self.blocks = []
        self.envelope_off = None
        self.base = None
        self.nframes = 1
        self.frame_bounds = [0, 1]
        self._pool = None
        self.delta_container = True
        if not hasattr(self, "coverage_warnings") or self.coverage_warnings is None:
            self.coverage_warnings = []

        # (a fully static clip still stores its pose in DROT/DTRA -- grip/aim/prop poses -- so the
        # record sizes are measured for it too; if they can't be, it stays a plain rest pose)
        self._parse_delta_records(d, drot, dtra, rotd, scai)
        if self.is_rest_pose and self.undecoded_stream:
            self.undecoded_stream = None
            self.coverage_warnings = [w for w in self.coverage_warnings if "rotation records" not in w
                                      and "translation records" not in w]
            self._static_unreadable = True
            self.delta_container = True

    def _parse_delta_records(self, d, drot, dtra, rotd, scai):
        # Rotation record size: v13 uses a 6-byte smallest-three record (DROT/ROTD); v10-v12 and
        # some v17+ delta containers use 8-byte records (two encodings, told apart below). DSCA follows DROT, so the per-record size is derivable. If it
        # isn't 6, hold the clip rather than emit garbage from the 6-byte decode.
        dsca = d.find(b"DSCA", drot + 4)
        n_static_rot = self.nbones - self.n_anim_rot
        rot_rec = ((dsca - (drot + 4)) // n_static_rot) if (dsca > drot and n_static_rot > 0) else 6
        # (with every rotation animated there is no DROT to measure: ROTD over the header's frame
        # count says the record size instead)
        hdr_frames = struct.unpack_from("<I", d, 16)[0] if len(d) >= 20 else 0
        rotd_len = scai - (rotd + 4)
        if self.n_anim_rot and hdr_frames and rotd_len % (self.n_anim_rot * hdr_frames) == 0:
            by_rotd = rotd_len // (self.n_anim_rot * hdr_frames)
            if by_rotd in (6, 8, 16) and (n_static_rot == 0 or by_rotd == rot_rec):
                rot_rec = by_rotd
        self._rot_rec = rot_rec
        self._rot_dec = "s6" if rot_rec == 6 else None
        if rot_rec == 8:
            # Two 8-byte encodings: v10-v12 store whole s16 quaternions (every record a unit vector
            # at 16384); v17+ delta clips store a 20-bit smallest-three (dc_decode_quat8p), whose
            # three kept components always lie inside the unit ball. Tell them apart by the data.
            span = d[drot + 4:dsca] + d[rotd + 4:scai]
            span = span[:len(span) // 8 * 8]
            step = 8 * max(1, len(span) // 8 // 400)
            recs = [span[k:k + 8] for k in range(0, len(span), step)]
            def s16_ok(r):
                x, y, z, w = struct.unpack("<4h", r)
                return abs(math.sqrt(x * x + y * y + z * z + w * w) - 16384.0) < 200.0
            def p20_ok(r):
                v = (r[0] << 56) | int.from_bytes(r[1:8], "little")
                if (v >> 20) & 3:
                    return False
                cs = [(((v >> o) & _DC_P20) - _DC_P20 / 2.0) * _DC_P20_SC for o in (0, 24, 44)]
                return sum(c * c for c in cs) <= 1.0 + 1e-5
            if recs and all(s16_ok(r) for r in recs):
                self._rot_dec = "s16"
            elif recs and all(p20_ok(r) for r in recs):
                self._rot_dec = "p20"
            else:
                self._mark_undecoded("delta container with 8-byte rotation records in neither known "
                                     "encoding (v%s) -- holding at bind" % getattr(self, "version", "?"))
                self.delta_container = False
                return
        if rot_rec == 16:
            # (v17-v19: whole float32 (x, y, z, w) quaternions, same frame as the packed records)
            span = d[drot + 4:dsca] + d[rotd + 4:scai]
            n = len(span) // 16
            ok = n > 0 and all(abs(math.sqrt(sum(v * v for v in struct.unpack_from("<4f", span, 16 * k))) - 1.0) < 1e-3
                               for k in range(0, n, max(1, n // 400)))
            if not ok:
                self._mark_undecoded("delta container with 16-byte rotation records that aren't unit "
                                     "float quaternions (v%s) -- holding at bind" % getattr(self, "version", "?"))
                self.delta_container = False
                return
            self._rot_dec = "f32"
        if rot_rec not in (6, 8, 16):
            self._mark_undecoded(
                "delta container with %d-byte rotation records (v%s) -- an unknown rotation "
                "encoding; holding at bind" % (rot_rec, getattr(self, "version", "?")))
            self.delta_container = False     # don't route to the 6-byte v13 decoder
            return

        # Translation record size, measured the same way: 8 (packed s16 + exponent nibble) or 12
        # (v17+: float32 x, y, z in metres, game frame).
        n_static_t = self.nbones - self.n_anim_trans
        tr_rec = 8
        if n_static_t > 0 and drot > dtra:
            tr_rec = (drot - (dtra + 4)) // n_static_t
        elif self.n_anim_trans and hdr_frames and self._trad >= 0:
            tl = d.find(b"ROTI", self._trad + 4) - (self._trad + 4)
            if tl % (self.n_anim_trans * hdr_frames) == 0:
                tr_rec = tl // (self.n_anim_trans * hdr_frames)
        if tr_rec not in (8, 12):
            self._mark_undecoded("delta container with %d-byte translation records (v%s) -- an unknown "
                                 "translation encoding; holding at bind" % (tr_rec, getattr(self, "version", "?")))
            self.delta_container = False
            return
        self._tr_rec = tr_rec

        # Has animated channels with the validated 6-byte v13 encoding (DROT/ROTD/DTRA/TRAD all
        # reverse-engineered and validated vs the .cast). anim_decode() routes here.
        nkf = 0
        if self.n_anim_rot > 0:
            nrotd = (scai - (rotd + 4)) // rot_rec
            nkf = nrotd // self.n_anim_rot if self.n_anim_rot else 0
        elif self.n_anim_trans > 0 and self._trad >= 0:
            # (translation-only clips: TRAD says the keyframe count)
            tl = d.find(b"ROTI", self._trad + 4) - (self._trad + 4)
            nkf = tl // (tr_rec * self.n_anim_trans) if tl > 0 else 0
        self._nkeyframes = max(1, nkf)
        self.nframes = self._nkeyframes
        self.frame_bounds = [0, self._nkeyframes - 1]

    def _decode_delta_container(self, space="mesh"):
        """Decode a v13/pre-17 delta-container clip to per-bone animation.

        A delta container stores a FULL pose for every bone (constant translation via DTRA,
        plus a rotation that is constant via DROT for static bones or a 2-keyframe track via
        ROTD for animated bones) -- it is not a delta on the .mmb bind, so every bone's pose is
        emitted. Returns {bone_name: {"rot":[...per frame...], "trans":[...per frame...]}} with
        nkeyframes-length lists (constant channels repeat their value). Fully validated against
        the .cast to ~1e-9 (rotations) / ~1e-5 cm (translations); see the handover doc.

        Translation scale is read per-record from the DTRA exponent nibble (see
        dc_decode_trans_cast) -- world-anchor/weapon-mount bones are handled by that, not by name.
        """
        d = self.data
        nkf = getattr(self, "_nkeyframes", 1)
        rotd, drot, dtra = self._rotd, self._drot, self._dtra
        rr = getattr(self, "_rot_rec", 6)               # (6: v13 smallest-three; 8: v10-v12 s16 / v17+ 20-bit)
        dq = {"s16": dc_decode_quat8, "p20": dc_decode_quat8p,
              "f32": dc_decode_quatf}.get(getattr(self, "_rot_dec", "s6"), dc_decode_quat)
        tr = getattr(self, "_tr_rec", 8)
        dt = dc_decode_trans_cast if tr == 8 else dc_decode_transf_cast

        def conv_rot(qg):
            if space == "internal":
                return qg
            qc = dc_quat_to_cast(qg)
            return qc if space == "cast" else cast_rotation_to_mesh(*qc)

        def conv_trans(tc):
            if space == "internal" or space == "cast":
                return tc
            return cast_translation_to_mesh(*tc)

        result = {}
        for i in range(self.nbones):
            name = self.names[i]
            slot = result.setdefault(name, {})
            # rotation: static -> constant DROT; animated -> per-keyframe ROTD
            if self.roti[i] >= 0x8000:
                idx = self.roti[i] & 0x7FFF
                q = conv_rot(dq(d[drot + 4 + rr * idx: drot + 4 + rr * idx + rr]))
                slot["rot"] = [q] * nkf
            else:
                idx = self.roti[i] & 0x7FFF
                frames = []
                for f in range(nkf):
                    o = rotd + 4 + rr * (idx + f * self.n_anim_rot)
                    frames.append(conv_rot(dq(d[o:o + rr])))
                slot["rot"] = frames
            # translation: animated -> TRAD keyframe track (8-byte DTRA records, blocked by
            # keyframe, stride = n_anim_trans); static -> constant DTRA (indexed via TRAI&0x7FFF).
            if self.trai[i] < 0x8000 and self.n_anim_trans > 0 and getattr(self, "_trad", -1) >= 0:
                tidx = self.trai[i] & 0x7FFF
                tframes = []
                for f in range(nkf):
                    o = self._trad + 4 + tr * (tidx + f * self.n_anim_trans)
                    tframes.append(conv_trans(dt(d[o:o + tr])))
                slot["trans"] = tframes
            else:
                # static translation indexes DTRA via TRAI&0x7FFF (the packed static-translation
                # table), exactly as static rotation indexes DROT via ROTI&0x7FFF -- NOT the direct
                # bone index (which only coincides when the mapping happens to be identity).
                ti = self.trai[i] & 0x7FFF
                tc = dt(d[dtra + 4 + tr * ti: dtra + 4 + tr * ti + tr])
                slot["trans"] = [conv_trans(tc)] * nkf
        return result

    def _parse_blocks(self):
        """Locate block-region base, frame table, per-block directory, envelope."""
        d = self.data
        # The block region begins right after the SCAI payload. BASE is the file
        # offset that per-block directory entries are relative to. Empirically the
        # directory's type_off + BASE lands on the byte after the envelope table;
        # we locate the frame-table terminator and read groups of 4 u32, then fix
        # BASE so the first block's TYPE array directly follows the envelope.
        scai = self._scai
        pool = scai + 4 + self.nbones * 2          # first pool byte (header start)

        # Scan for the 0xFFFFFFFF frame-table terminator, then read all block dirs. A fixed
        # 0x400-byte window only holds the directory groups when the clip has few blocks
        # (~<=51); long cinematic clips have hundreds of blocks, pushing the dir groups past
        # the window. So size the read dynamically (cap at file end / a generous bound).
        win = d[pool:min(len(d), pool + 0x20000)]
        u32 = struct.unpack_from("<%dI" % (len(win) // 4), win, 0)
        term = next((i for i, v in enumerate(u32) if v == 0xFFFFFFFF), None)
        if term is None:
            # No frame-table terminator in the block region. Seen on very short clips whose
            # SCAI/pool desynced and on the tiny stride-0 const-block weapon clips. We can't
            # locate the stream, so load as a non-crashing "no decodable stream" clip.
            return self._mark_undecoded("no 0xFFFFFFFF frame-table terminator")

        # frame-start table = increasing run that ends at the terminator. Parsed leniently;
        # the directory walk below is authoritative for the block count (see note).
        frames = []
        for v in u32[:term]:
            if not frames:
                if v == 0:
                    frames = [0]
            elif frames[-1] < v < (1 << 24):
                frames.append(v)
            elif v == frames[-1]:
                frames.append(v)  # tolerate a repeated (held/single-frame) block start

        # per-block directory groups of 4 u32, after any run of 0xFFFFFFFF
        # terminators (single-frame clips pad with several).
        j = term
        while j < len(u32) and u32[j] == 0xFFFFFFFF:
            j += 1
        dir_u32 = u32[j:]
        raw_dirs = []
        i = 0
        while i + 4 <= len(dir_u32):
            stride, toff, poff, boff = dir_u32[i:i + 4]
            # Stop when values stop looking like a directory entry. NOTE: stride==0 is VALID -- a
            # stride-0 block is a CONST block (all curves type-0, no bitstream) that carries
            # 0xFFFFFFFF in the boff slot. Mixed clips (the tiny weapon/prop animations) interleave
            # const and animated blocks, so breaking on stride==0 lost the entire directory.
            if stride > 1_000_000 or toff >= len(d) or poff >= len(d) or poff <= toff:
                break
            if raw_dirs and toff <= raw_dirs[-1][1]:
                break
            raw_dirs.append((stride, toff, poff, boff))
            i += 4

        # The directory walk is self-validating (offsets strictly increasing), so its length is the
        # authoritative block count, capped by the frame-start run when that run is shorter.
        nblocks = len(raw_dirs)
        if not raw_dirs:
            return self._mark_undecoded("no block directory entries found")
        if frames and len(frames) <= nblocks:
            nblocks = len(frames)
            raw_dirs = raw_dirs[:nblocks]

        # ncurve from the first ANIMATED block (stride>0 with a real boff): ncurve = (boff-poff)/6,
        # validated by the type-array span (poff-toff is ncurve or ncurve+1, poff even). Block 0 may
        # be a CONST block whose boff slot is 0xFFFFFFFF, so deriving ncurve from it gives garbage --
        # that was the IndexError/ValueError on every mixed clip whose first block was const.
        ncurve = None
        for (s, t, p, b) in raw_dirs:
            if s > 0 and b != 0xFFFFFFFF and b > p:
                nc = (b - p) // 6
                if nc > 0 and (p - t) in (nc, nc + 1) and not (p & 1):
                    ncurve = nc
                    break
        if ncurve is None:
            # all-const clip (no animated block to size from): a const block's PARAM array (6 bytes a
            # curve) runs up to the next block's TYPE array, so consecutive const blocks give the
            # count -- the same type-span check as above. [AFoP Mesh Tool, from the game scan]
            for (s0, t0, p0, b0), (_s1, t1, _p1, _b1) in zip(raw_dirs, raw_dirs[1:]):
                nc = (t1 - p0) // 6
                if nc > 0 and (t1 - p0) % 6 in (0, 2) and (p0 - t0) in (nc, nc + 1):
                    ncurve = nc
                    break
        if ncurve is None:
            # (a single const block: every flagged channel is present)
            ncurve = self.n_anim_rot + self.n_anim_trans
        if ncurve <= 0:
            return self._mark_undecoded("could not determine ncurve (no animated block, no flagged channels)")
        self.ncurve = ncurve

        # CONST blocks carry 0xFFFFFFFF in the boff slot (no bitstream). Normalize it to the byte
        # after their PARAM array (poff + ncurve*6) so the block list is uniform; the decoder then
        # reads zero frame-bits and each curve resolves to its per-block recMin -- the held value.
        raw_dirs = [(s, t, p, (p + ncurve * 6 if b == 0xFFFFFFFF else b)) for (s, t, p, b) in raw_dirs]

        # BASE: absolute(type) = toff0 + BASE, and the envelope ends where TYPE begins
        # envelope_abs_end = type_abs = toff0 + BASE; envelope length = ncurve*24
        # We anchor BASE by requiring the per-block TYPE arrays to be self-consistent
        # (stride == sum of 3*bits). Search a tight BASE range around pool.
        def _block_stride_ok(base, dir_idx):
            stride_d, toff_d = raw_dirs[dir_idx][0], raw_dirs[dir_idx][1]
            ta = toff_d + base
            if ta < 0 or ta + ncurve > len(d):
                return False
            # stride must equal sum(3*bits) over the block's TYPE array. Reject any base whose TYPE
            # array contains an out-of-range byte (>18): such bytes were being treated as 0-bit
            # padding, which let a WRONG base pass the check by luck (observed on atl_fpp -- a base
            # 46 bytes off aligned block-0 to [17, <garbage=0 bits>], summing to 57 with a NaN
            # envelope). Requiring every type byte valid pins the base to the real one.
            tot = 0
            for k in range(ncurve):
                tb = d[ta + k]
                if tb >= len(TYPE_TO_BITS):
                    return False
                tot += 3 * TYPE_TO_BITS[tb]
            return tot == stride_d

        def stride_ok(base):
            # Validate the stride==sum(3*bits) invariant for ALL blocks, not just block 0.
            # A base that satisfies only block 0 can be tens of bytes off and desync every
            # later block's type array (observed: aer_relax_roar_02 and the whole "BE" character
            # cluster -- a wrong base made block 0 align by luck while blocks 1+ read garbage,
            # which also fooled the envelope-endianness heuristic into picking BE). Requiring
            # all blocks anchors the base uniquely.
            return all(_block_stride_ok(base, k) for k in range(len(raw_dirs)))

        def env_aligned(base):
            # the envelope is f32 entries ending at the TYPE array, so its start
            # (type_abs - ncurve*24) must be 4-byte aligned. This disambiguates
            # the occasional case where two adjacent bases both satisfy the
            # stride invariant (observed on v18 clips).
            return ((raw_dirs[0][1] + base - ncurve * 24) % 4) == 0

        # Pool-anchored base (PRIMARY): the per-curve envelope table begins exactly at the end of the
        # static pool, so envelope_off == base_ss + S[-1] (verified invariant, 600/600 working
        # multi-block clips). The generic stride search below is UNDER-DETERMINED for all-const
        # (stride-0) clips: every base landing on the zero-filled type arrays satisfies stride_ok, so
        # it picks the LOWEST and mislocates the envelope into the pool -- then the BE-flip heuristic
        # "rescues" the garbage into a plausible-but-wrong envelope (the knife_shot3 1-bone clip: env
        # read 9 bytes early, decoded out of its own vmin/span range on every frame). Anchor to the
        # pool end when the layout is available and it satisfies the per-block stride invariant; this
        # is a no-op on the working corpus (the search already lands there) and pins the degenerate
        # all-const clips that the search cannot.
        base = None
        _lay = _static_pool_layout(self)
        if _lay is not None and len(_lay[1]) >= 1:
            _bss, _S = _lay
            _cand = _bss + _S[-1] + ncurve * 24 - raw_dirs[0][1]
            if stride_ok(_cand):
                base = _cand
        if base is None:
            for cand in range(pool - 64, pool + 4096):
                if stride_ok(cand) and env_aligned(cand):
                    base = cand
                    break
        if base is None:                       # all-blocks + alignment failed; try all-blocks only
            for cand in range(pool - 64, pool + 4096):
                if stride_ok(cand):
                    base = cand
                    break
        if base is None:
            # No base satisfies EVERY block. Fall back to the base that satisfies the MOST
            # blocks (and is env-aligned if possible), rather than block-0-only which can pick a
            # badly-desynced base. This keeps clips with one odd block working while still
            # rejecting the block-0-only traps.
            best_cand = None
            for cand in range(pool - 64, pool + 4096):
                ta0 = raw_dirs[0][1] + cand
                if ta0 < 0 or ta0 + ncurve > len(d):
                    continue
                nok = sum(1 for k in range(len(raw_dirs)) if _block_stride_ok(cand, k))
                if nok == 0:
                    continue
                score = (nok, 1 if env_aligned(cand) else 0)
                if best_cand is None or score > best_cand[0]:
                    best_cand = (score, cand)
            if best_cand is not None:
                base = best_cand[1]
        if base is None:
            return self._mark_undecoded("could not resolve block BASE offset")
        self.base = base

        self.frame_starts = list(frames)
        # nframes is a header scalar at u32 index 8 from the pool base (verified on
        # v18 and v19 clips). The frame-start table lists only block starts, so the
        # final block length is not otherwise derivable without it.
        (nframes,) = struct.unpack_from("<I", d, pool + 32)
        self.nframes = nframes
        (fps,) = struct.unpack_from("<f", d, pool + 36)   # header idx 9 (f32)
        self.fps = fps if 1.0 <= fps <= 240.0 else 30.0
        self.frame_bounds = frames + [nframes]

        self.envelope_off = raw_dirs[0][1] + base - ncurve * 24
        self.blocks = [(s, t + base, p + base, b + base) for (s, t, p, b) in raw_dirs]

        # Envelope endianness differs by format generation: some clips (observed: v17
        # multi-block) store the per-curve (vmin,span) f32 records BIG-endian and use the
        # quantized path for type-18, while others (v18/v19) store them LITTLE-endian and use
        # raw big-endian f32 for type-18. Reading the wrong endianness yields astronomical
        # envelopes (1e30+) that blow translations to garbage while rotations survive (they do
        # not depend on the envelope). Detect once, robustly, by counting how many curves give
        # a sane envelope each way and picking the winner. This is self-calibrating, so it does
        # not hardcode a version rule and cannot regress clips that are already correct.
        self._env_be = False
        self._type18_raw_f32 = True
        try:
            d0 = self.data

            def _sane(fmt):
                ok = 0
                for ci in range(ncurve):
                    vals = struct.unpack_from(fmt, d0, self.envelope_off + 24 * ci)
                    if all(v == v and abs(v) < 1e4 for v in vals):
                        ok += 1
                return ok

            le_ok = _sane("<6f")
            be_ok = _sane(">6f")
            # Only flip to big-endian if LE is genuinely broken AND BE is genuinely good. With
            # the block BASE resolved correctly (all-blocks invariant), LE envelopes are sane on
            # every clip seen; the earlier "BE" diagnoses were a wrong base making LE look like
            # garbage. So require BE to clearly dominate a failing LE before trusting it -- this
            # keeps a safety net for a truly big-endian clip without mis-firing on good LE ones.
            if be_ok > le_ok and le_ok < 0.5 * ncurve and be_ok > 0.9 * ncurve:
                self._env_be = True
                self._type18_raw_f32 = False
            # Envelope-location guard. On every correctly-parsed multi-block clip the per-curve
            # (vmin,span) table sits immediately before block-0's TYPE array, so envelope_off =
            # toff0 - ncurve*24 lands on a table that is ~100% finite/in-range floats. A class of
            # large multi-block clips (observed: chi_fly_drop_loop_01, v19, 375 bones / 9 blocks --
            # the ~9.5% block-garbage corpus class) places the envelope a few bytes off this formula
            # (chi_fly: +2; the formula points at 00 00 pad bytes), so it decodes to astronomical
            # values (rot_max up to 1e77) and would import as garbage.
            #
            # SOLVED format / NOT-YET-SOLVED offset: the envelope IS the same f32 LE (vmin,span)
            # records as working clips -- at the correct offset (chi_fly +2 = 7755) 108/174 rot
            # bones decode <1e-2 (median 3e-3) against the .cast, confirming format + the +2. But
            # the offset cannot be recovered by a sanity search: the tight-sanity test (vmin in
            # [-1,1], span in [0,2]) is a 24-PERIODIC PLATEAU (every offset 7755+-24k reads a valid
            # window of records and scores ~100%), so a search picks a wrong plateau member and
            # emits garbage. The true +2 has no structural explanation from one sample (the envelope
            # region is 6190 bytes, not a clean 258*24=6192). So: HOLD at bind when the formula
            # offset is not sane, rather than guess. Pinning the +2 rule needs a 2nd class sample
            # (large multi-block v19, formula-offset sanity <50%) -- see handover sec 13.
            if max(le_ok, be_ok) < 0.5 * ncurve:
                return self._mark_undecoded(
                    "multi-block envelope not at toff0-ncurve*24 (only %d/%d curves sane); offset "
                    "variant (chi_fly class, +2) not structurally pinned -- holding at bind"
                    % (max(le_ok, be_ok), ncurve))
        except Exception:
            pass

    # -- per-curve envelope ------------------------------------------------- #
    def envelope(self, ci):
        o = self.envelope_off + 24 * ci
        fmt = ">6f" if getattr(self, "_env_be", False) else "<6f"
        vals = struct.unpack_from(fmt, self.data, o)
        return vals[:3], vals[3:6]            # (vmin, span)

    # -- decode one stream curve across all frames (internal space) --------- #
    def decode_curve(self, ci):
        if getattr(self, "single_block", False):
            return self._decode_curve_single(ci)
        d = self.data
        vmin, span = self.envelope(ci)
        out = [[0.0, 0.0, 0.0] for _ in range(self.nframes)]
        for bi, (stride, toff, poff, boff) in enumerate(self.blocks):
            f0, f1 = self.frame_bounds[bi], self.frame_bounds[bi + 1]
            t = d[toff + ci]
            bits = TYPE_TO_BITS[t] if t < len(TYPE_TO_BITS) else 0
            # curve bit offset within a frame for this block
            cob = 0
            for k in range(ci):
                tk = d[toff + k]
                cob += 3 * (TYPE_TO_BITS[tk] if tk < len(TYPE_TO_BITS) else 0)
            o = poff + 6 * ci
            if bits == 0:                                   # constant per block
                u16 = struct.unpack_from("<3H", d, o)
                for j in range(3):
                    v = vmin[j] + u16[j] / 65535.0 * span[j]
                    for f in range(f0, f1):
                        out[f][j] = v
            elif bits == 32 and getattr(self, "_type18_raw_f32", True):  # raw f32 (big-endian)
                bb = boff * 8
                for f in range(f1 - f0):
                    for j in range(3):
                        u = _read_bits(d, bb + f * stride + cob + j * 32, 32)
                        out[f0 + f][j] = struct.unpack(">f", struct.pack(">I", u))[0]
            else:                                           # quantized (incl. type-18 when not raw f32)
                bb = boff * 8
                rec = struct.unpack_from("<6B", d, o)
                rmin, rrng = rec[:3], rec[3:6]
                denom = (1 << bits) - 1
                for f in range(f1 - f0):
                    for j in range(3):
                        u = _read_bits(d, bb + f * stride + cob + j * bits, bits)
                        tt = u / denom
                        out[f0 + f][j] = vmin[j] + (rmin[j] / 255.0 + tt * rrng[j] / 255.0) * span[j]
        return out


# --------------------------------------------------------------------------- #
#  curve order + static-rotation handling                                     #
# --------------------------------------------------------------------------- #
def _normalize_omit(omit):
    """Accept either a set of bone indices (rotation-only omission, ver-19) or a
    set of (bone_index, 'rot'|'trans') tuples (per-channel omission, ver-18) and
    return a set of (bone, channel) tuples."""
    out = set()
    for e in (omit or ()):
        if isinstance(e, tuple):
            out.add(e)
        else:
            out.add((e, "rot"))      # legacy: bare index means rotation omitted
    return out


def build_order(clip, static_rotations):
    """Legacy stream order: NAME-walk emitting [rot if animated & not omitted][trans if animated &
    not omitted]. This is the corpus-validated path; do not add the bitmap/scale logic here (it
    desynced multi-block clips). The bitmap-driven order is a separate last-resort helper used by
    anim_decode only when skip_omit_set AND detect_static_rotations both fail to align."""
    omit = _normalize_omit(static_rotations)
    order = []
    for i in range(clip.nbones):
        if clip.roti[i] < 0x8000 and (i, "rot") not in omit:
            order.append((i, "rot"))
        if clip.trai[i] < 0x8000 and (i, "trans") not in omit:
            order.append((i, "trans"))
    return order


def build_order_bitmap(clip, multiblock_ok=False):
    """Stream order read straight from the omit/present bitmaps over ALL cpb channels
    (3b+{rot,trans,scale}); includes ANIMATED SCALE channels (cpb=3). Returns the order, or None if
    the pool can't be located or the result doesn't match ncurve. LAST RESORT: only for clips the
    legacy walk + detector can't align (single-block cpb=3 rigs that stream scale, e.g.
    hex_idle_active_turn_lt45: 157 rot + 32 trans + 2 scale = 191). SINGLE-BLOCK + cpb>=3 only:
    multi-block cpb=3 creatures (ikran/direhorse/banshee variants) desync on TRANSLATION through this
    path (their per-block trans layout differs), so they stay on the pristine legacy walk."""
    if not getattr(clip, "single_block", False) and not multiblock_ok:
        return None
    cpb = _channels_per_bone(clip)
    if cpb is None or cpb < 3:
        return None
    lay = _static_pool_layout(clip)
    if lay is None or len(lay[1]) < 4:
        return None
    base_ss, S = lay
    d = clip.data
    omit_off = base_ss + S[-4]
    pres_off = base_ss + S[-3]

    def _animated(ch):
        wo = omit_off + (ch >> 5) * 4
        wp = pres_off + (ch >> 5) * 4
        if wo + 4 > len(d) or wp + 4 > len(d):
            return False
        m = 1 << (31 - (ch & 31))
        if struct.unpack_from("<I", d, wo)[0] & m:
            return False
        if struct.unpack_from("<I", d, wp)[0] & m:
            return False
        return True

    kinds = ("rot", "trans", "scale")[:cpb]
    order = []
    for i in range(clip.nbones):
        for off, k in enumerate(kinds):
            if _animated(cpb * i + off):
                order.append((i, k))
    if not (0 < len(order) <= clip.ncurve):
        return None
    # Trailing stream curves beyond the bitmap-counted channels must be PADDING (all-zero envelope);
    # otherwise the bitmap under-counted real channels and the order must not be trusted.
    for ci in range(len(order), clip.ncurve):
        vmin, span = clip.envelope(ci)
        if any(abs(v) > 1e-9 for v in vmin) or any(abs(x) > 1e-9 for x in span):
            return None
    return order


def _read_skip_bitmap(clip):
    """Raw read of the per-channel stream-skip set: the flagged (bone,'rot'|'trans') channels absent
    from the stream, or None if it can't be located. No ncurve dependency / no self-validation --
    callers apply their own checks. Factored out so the single-block loader can size ncurve.

    Two code paths, by block mode:
      * SINGLE-BLOCK: the cpb-derived omit|present read (validated to ~1e-13 vs .cast on chi/hex,
        and confirmed against the hunter.exe rotation-decoder Frida capture). cpb (2 or 3) comes from
        the bitmap byte length; channel index = cpb*bone.
      * MULTI-BLOCK: the pristine sub-section-3 read at channel 2*bone that scored the corpus baseline
        (0d445886: 18,197 cast_pass). The cpb/omit|present reinterpretation is NOT applied here -- it
        regressed multi-block clips (their per-block stream layout differs), so multi-block is left
        byte-for-byte on the validated path."""
    d = clip.data
    if getattr(clip, "single_block", False):
        lay = _static_pool_layout(clip)
        if lay is None:
            return None
        base_ss, S = lay
        if len(S) < 4:
            return None
        omit_off = base_ss + S[-4]          # OMIT bitmap   (set -> identity, no stream curve)
        pres_off = base_ss + S[-3]          # PRESENT bitmap(set & !omit -> static const, no curve)
        bm_bytes = S[-3] - S[-4]            # one bitmap's byte length
        if bm_bytes <= 0 or clip.nbones <= 0:
            return None
        cpb = _channels_per_bone(clip)      # single source of truth (handles word-padded cpb>3)
        if cpb is None:
            return None
        min_bytes = (clip.nbones * cpb + 7) // 8
        if bm_bytes < min_bytes or omit_off < base_ss or pres_off + bm_bytes > len(d):
            return None

        def setbit(off, idx):
            w = off + (idx >> 5) * 4
            if w + 4 > len(d):
                return False
            return bool(struct.unpack_from("<I", d, w)[0] & (1 << (31 - (idx & 31))))

        omit = set()
        for i in range(clip.nbones):
            if clip.roti[i] < 0x8000 and (setbit(omit_off, cpb * i) or setbit(pres_off, cpb * i)):
                omit.add((i, "rot"))
            if clip.trai[i] < 0x8000 and (setbit(omit_off, cpb * i + 1) or setbit(pres_off, cpb * i + 1)):
                omit.add((i, "trans"))
        return omit

    # ---- multi-block: PRISTINE path (sub-section 3 at 2*bone) ----
    scai = getattr(clip, "_scai", None)
    if scai is None:
        return None
    header = scai + 4 + clip.nbones * 2
    try:
        offs = struct.unpack_from("<6H", d, header + 40)
    except struct.error:
        return None
    base_ss = header + 20
    skip_off = base_ss + offs[3]
    skip_len = offs[4] - offs[3]
    min_bytes = (clip.nbones * 2 + 7) // 8
    if skip_len < min_bytes or skip_off < base_ss or skip_off + skip_len > len(d):
        return None
    nwords = skip_len // 4
    words = struct.unpack_from("<%dI" % nwords, d, skip_off)

    def skipped(idx):
        w = idx >> 5
        return bool(words[w] & (1 << (31 - (idx & 31)))) if w < nwords else False

    omit = set()
    for i in range(clip.nbones):
        if clip.roti[i] < 0x8000 and skipped(2 * i):
            omit.add((i, "rot"))
        if clip.trai[i] < 0x8000 and skipped(2 * i + 1):
            omit.add((i, "trans"))
    return omit


def skip_omit_set(clip):
    """Read the per-channel SKIP BITMAP directly from the file and return the exact
    set of omitted (bone, channel) tuples -- no heuristic, no cast needed.

    This is the authoritative drop set. Confirmed by disassembly of hunter.exe: the
    decoder (sub @0x1405a40ea) tests, for each channel in the interleaved per-bone
    order, a bit in a u32 bitmap; bit==1 -> the channel is SKIPPED (emit rest, no
    stream curve). The bitmap lives in the block header's sub-section table.

    Layout (relative to the pool/header start = byte after the SCAI payload):
      - sub-section offset table: six u16 at header+40, values are offsets from
        base_ss = header+20.
      - sub-section index 3 is the skip bitmap (a fixed 108-byte = 864-bit region).
      - channel index = 2*bone + (0 for 'rot', 1 for 'trans'); 848 channels for 424 bones.
      - word = u32 (little-endian) at (idx>>5); bit = 1 << (31 - (idx & 31))  [MSB-first].

    Returns a set of (bone_index, 'rot'|'trans') for channels that are animated-flagged
    (roti/trai < 0x8000) but have their skip bit set, i.e. dropped from the stream.
    Falls back to None if the bitmap can't be located (caller should then use the
    heuristic path).
    """
    # Both single- and multi-block clips carry the per-channel skip bitmap in sub-section 3 (an
    # earlier assumption that single-block clips never omit was wrong: e.g. fpp_ar_st_recoil_noise_01
    # flags 14 channels, streams 11, and skips 3 constant rotations via this very bitmap -- decoding
    # with the bitmap omit set matches the .cast to ~1e-15). So read it uniformly; the result is
    # self-validated against ncurve below before being trusted.
    omit = _read_skip_bitmap(clip)
    if omit is None:
        # No usable skip table -> a clip that omits nothing needs the empty set; one that does omit
        # must fall back to the heuristic (signalled by None).
        return set() if n_static_expected(clip) <= 0 else None
    # Self-validate: the channels left after omission must equal the stream curve count. If the
    # bitmap we read isn't actually the skip table (wrong count), don't trust it -- signal fallback
    # (or the empty set when nothing is omitted) instead of returning a desynced mapping.
    n_flag = (sum(1 for v in clip.roti if v < 0x8000) +
              sum(1 for v in clip.trai if v < 0x8000))
    if (n_flag - len(omit)) != clip.ncurve:
        return set() if n_static_expected(clip) <= 0 else None
    return omit


def n_static_expected(clip):
    """How many animated-flagged channels are omitted from the stream. For
    ver-19 these are all rotations; for ver-18 they are a mix of rotation and
    translation channels (the encoder drops constant channels of either kind)."""
    n_rot_flag = sum(1 for v in clip.roti if v < 0x8000)
    n_trans = sum(1 for v in clip.trai if v < 0x8000)
    return (n_rot_flag + n_trans) - clip.ncurve


def detect_static_rotations(clip, bind_translation_cm=None):
    """Recover the per-clip static-rotation bone set, cast-free.

    Strategy: translations are never unexpectedly dropped, so the stream's
    translation curves map 1:1 (in NAME order) onto bones with TRAI<0x8000.
    Walk NAME order with a stream cursor; whenever a bone with an animated
    rotation is reached, the rotation slot is "static" iff skipping it keeps the
    subsequent translation anchors aligned. Alignment is judged by whether each
    translation curve's decoded range brackets the bone's bind translation
    (bind always lies within [vmin, vmax] for a correctly matched translation).

    If `bind_translation_cm` (dict name->(tx,ty,tz) in cm, cast space) is not
    supplied, falls back to a topological heuristic and finally raises if the
    count cannot be made to match n_static_expected(clip).
    """
    need = n_static_expected(clip)
    if need <= 0:
        return set()

    # envelope range per stream curve (lazy)
    def trange_cm(ci):
        vmin, span = clip.envelope(ci)
        # translation internal comp2 -> cast tx (sign +), comp0 -> ty (sign -)
        lo = [min(vmin[j], vmin[j] + span[j]) for j in range(3)]
        hi = [max(vmin[j], vmin[j] + span[j]) for j in range(3)]
        # return cast (tx,ty,tz) bounds in cm
        txlo, txhi = lo[2] * 100, hi[2] * 100
        tylo, tyhi = -hi[0] * 100, -lo[0] * 100
        tzlo, tzhi = lo[1] * 100, hi[1] * 100
        return (txlo, txhi), (tylo, tyhi), (tzlo, tzhi)

    def trans_anchor_ok(ci, bone):
        if bind_translation_cm is None:
            return True
        b = bind_translation_cm.get(clip.names[bone])
        if b is None:
            return True
        (txl, txh), (tyl, tyh), (tzl, tzh) = trange_cm(ci)
        tol = 1.0  # cm slack for quantization
        return (txl - tol <= b[0] <= txh + tol and
                tyl - tol <= b[1] <= tyh + tol and
                tzl - tol <= b[2] <= tzh + tol)

    static = set()
    cursor = 0
    for i in range(clip.nbones):
        has_rot = clip.roti[i] < 0x8000
        has_trans = clip.trai[i] < 0x8000
        if has_rot and len(static) < need:
            # Decide if this rotation is present. If the bone also has a
            # translation, test: with rotation present, the translation should
            # land at cursor+1 and anchor-check; if not, the rotation is static.
            keep_ok = True
            if has_trans and bind_translation_cm is not None:
                keep_ok = trans_anchor_ok(cursor + 1, i)
                skip_ok = trans_anchor_ok(cursor, i)
                if (not keep_ok) and skip_ok:
                    static.add(i)
                    cursor += 1            # only the translation is consumed
                    continue
            cursor += 1                    # rotation present
        if has_trans:
            cursor += 1

    if len(static) != need:
        # could not disambiguate fully; signal caller to provide explicit set
        raise ValueError(
            "static-rotation auto-detect found %d of %d; supply static_rotations "
            "explicitly or pass bind_translation_cm" % (len(static), need))
    return static


# --------------------------------------------------------------------------- #
#  top-level API                                                              #
# --------------------------------------------------------------------------- #
def clip_names(data):
    """The bone names a clip holds (its skeleton), without parsing the rest of it: about 50 times
    faster than AnimClip(data).names, for listing which skeleton each of the game's clips is for.
    Reads the names the same way AnimClip does; the rare layouts it doesn't handle itself (the
    pre-v10 one, anything unexpected) go through AnimClip."""
    d = data
    try:
        prnt = d.find(b"PRNT")
        trai = d.find(b"TRAI", prnt + 4) if prnt >= 0 else -1
        if prnt < 0 or trai < 0:
            raise ValueError
        dtra = d.find(b"DTRA", prnt + 4)
        if 0 <= dtra < trai:
            # delta: the header says how many bones; NAME follows SCAD
            n = (dtra - (prnt + 4)) // 2
            roti = d.find(b"ROTI", trai + 4)
            rotd = d.find(b"ROTD", roti + 4)
            scai = d.find(b"SCAI", rotd + 4)
            j = d.find(b"NAME", scai + 4)
            if min(roti, rotd, scai) < 0:
                raise ValueError
            if j < 0 or n <= 0:
                raise ValueError
            p, out = j + 4, []
            for _ in range(n):
                e = d.index(b"\x00", p)
                out.append(d[p:e].decode("latin1"))
                p = e + 1
            return out
        if d.find(b"TRFO", prnt + 4, trai) >= 0:
            raise ValueError
        n = (trai - (prnt + 4)) // 2
        stride = 4 + n * 2
        roti = trai + stride
        if d[roti:roti + 4] != b"ROTI":
            roti = d.find(b"ROTI", trai + 4)
        scai = trai + 2 * stride
        if d[scai:scai + 4] != b"SCAI":
            scai = d.find(b"SCAI", roti + 4)
        if roti < 0 or scai < 0:
            raise ValueError
        namesize = struct.unpack_from("<I", d, 40)[0] if len(d) >= 44 else 0
        name_off, scan = None, scai + 4
        while True:
            j = d.find(b"NAME", scan)
            if j < 0:
                break
            scan = j + 4
            pp = j + 4
            try:
                for _ in range(n):
                    pp = d.index(b"\x00", pp) + 1
            except ValueError:
                continue
            if namesize > 0 and 0 < pp - (j + 4) <= namesize and not any(d[pp:j + 4 + namesize]):
                name_off = j
                break
        if name_off is None:
            name_off = d.find(b"NAME", scai + 4)
            if name_off < 0:
                raise ValueError
        p, out = name_off + 4, []
        for _ in range(n):
            e = d.index(b"\x00", p)
            out.append(d[p:e].decode("latin1"))
            p = e + 1
        return out
    except (ValueError, struct.error, IndexError):
        return list(AnimClip(data).names)


def anim_load(path):
    with open(path, "rb") as fh:
        return AnimClip(fh.read())


def anim_peek_version(path):
    """Cheaply read the .anim format version (u32 at offset 4, after the 'ANIM' magic) without
    a full parse. Returns the int version, or None if the file isn't a readable .anim header.
    Used by the UI to show a debug note under the file selector."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
        if len(head) < 8 or head[:4] != b"ANIM":
            return None
        return struct.unpack_from("<I", head, 4)[0]
    except Exception:
        return None


def _static_pool_layout(clip):
    """Locate the pool sub-section table. Returns (base_ss, S) where base_ss is the absolute byte
    offset the sub-offsets are measured from (pool+20) and S is the sentinel-stripped list of u16
    offsets, or None. The trailing entries of S delimit (end-relative, robust to the leading
    0xFFFF sentinel seen on all-static base poses):
        const pool = [base_ss+S[-2], base_ss+S[-1])   12-byte f32 records
        bitmapA    = [base_ss+S[-3], base_ss+S[-2])   constant-curve ("has a record") candidates
        bitmapB    = [base_ss+S[-4], base_ss+S[-3])   hard-skip / pure-rest (no record)
    """
    d = clip.data
    pool = getattr(clip, "_pool", None)
    if pool is None:
        return None
    try:
        sub = list(struct.unpack_from("<6H", d, pool + 40))
    except struct.error:
        return None
    if sub and sub[0] == 0xFFFF:
        sub = sub[1:]
    if len(sub) < 2:
        return None
    return pool + 20, sub


def _static_const_region(clip):
    """Locate the static-constant section. Returns (const_off, const_end) absolute byte offsets,
    or None. VERIFIED (ban_walk_fw_01/ban_ground_idle_01/wl_banshee_01 + .cast): section =
    [base_ss+S[-2], base_ss+S[-1]) (12-byte f32 records)."""
    info = _static_pool_layout(clip)
    if info is None:
        return None
    base_ss, S = info
    const_off = base_ss + S[-2]
    const_end = base_ss + S[-1]
    if const_off < 0 or const_end > len(clip.data) or const_end <= const_off:
        return None
    return const_off, const_end


def _bitmap_bit_msb(buf, g):
    """Read bit g from an MSB-first u32 (LE-word) bitmap -- the engine's layout, identical to the
    skip-bitmap (bitmapB) convention proven for the dynamic drop set."""
    w = g >> 5
    o = w * 4
    if o + 4 > len(buf):
        return 0
    return (struct.unpack_from("<I", buf, o)[0] >> (31 - (g & 31))) & 1


def _channels_per_bone(clip):
    """Channels per bone (2=rot,trans or 3=rot,trans,scale). Returns None if the pool layout
    can't be located.

    The byte length of the omit/present bitmap gives only an UPPER BOUND on cpb, never the value:
    the bitmaps are word(4-byte)-aligned, so a cpb=2 bitmap padded to the next word can have the
    SAME byte length as a cpb=3 one. (B*8)//nbones therefore over-reads -- it is 3 for nbones=20
    (cpb=2 needs 40 bits -> 5 bytes -> padded to 8; cpb=3 needs 60 bits -> 8 bytes) and for
    nbones=9 (cpb=2: 18->3->4 bytes; cpb=3: 27->4 bytes), and is far higher on tiny rigs
    (nbones=1 -> 32, nbones=7 -> 4). So the byte count CANNOT decide 2-vs-3; reading it as cpb=3
    when the truth is 2 indexes the static pool at 3*bone and shifts every record onto the wrong
    channel (the nap_*/rl_fpp recoil mis-translation bug).

    Disambiguate by STRUCTURE instead, WITHOUT ncurve (the single-block loader calls this before
    ncurve is sized): under cpb=3 the channel indices span [0, 3*nbones), so the top third
    [2*nbones, 3*nbones) carries omit/present bits only if a real 3rd (scale) channel exists. If
    nothing is set there, there is no scale channel and cpb is 2. This subsumes the old cpb>3
    word-padding probe and additionally fixes the cpb==3-ambiguous case the byte shortcut missed."""
    info = _static_pool_layout(clip)
    if info is None or len(info[1]) < 4 or clip.nbones <= 0:
        return None
    base_ss, S = info
    bm_bytes = S[-3] - S[-4]
    if bm_bytes <= 0:
        return None
    cpb_max = (bm_bytes * 8) // clip.nbones      # upper bound only (word-padding inflates this)
    if cpb_max < 2:
        return None
    if cpb_max < 3:
        return 2                                  # bitmap too small for a 3rd channel -> cpb=2
    d = clip.data
    omit_off = base_ss + S[-4]
    pres_off = base_ss + S[-3]

    def _b(off, idx):
        w = off + (idx >> 5) * 4
        if w + 4 > len(d):
            return False
        return bool(struct.unpack_from("<I", d, w)[0] & (1 << (31 - (idx & 31))))

    n = clip.nbones
    for idx in range(2 * n, 3 * n):
        if _b(omit_off, idx) or _b(pres_off, idx):
            return 3
    return 2


def static_present_set(clip):
    """Return the EXACT set of (bone_index, 'rot'|'trans'|'scale') channels that carry a 12-byte
    constant record in the static-constant pool -- read DIRECTLY from the container, cast-free.

    THE OMISSION PREDICATE (verified EXACT vs .cast; confirmed by a Frida capture of hunter.exe's
    rotation decoder @ base+0x5a2c20):
        channel g = 3*bone + (0 rot / 1 trans / 2 scale)   [global interleaved counter, 3/bone]
        has a record  <=>  bitmapA[g] is set AND bitmapB[g] is clear
    where, end-relative to the pool sub-table:
        bitmapB = [base_ss+S[-4], base_ss+S[-3])   OMIT bitmap; set => identity/rest, no record
        bitmapA = [base_ss+S[-3], base_ss+S[-2])   PRESENT bitmap; set & !omit => constant record
    Bits are MSB-first within LE u32 words. Records are stored in ASCENDING g order, so SCALE
    records are interleaved between rot/trans records and MUST be counted to index rotations right
    (reading bit 3*bone reproduced the captured 86-bone omit + 145-bone static split exactly, and
    the static rotations decoded 145/145 vs hex_idle_active_turn_lt45.cast, max err 3.7e-8).

    Returns None if the layout can't be located (caller falls back to the safe no-op).
    """
    info = _static_pool_layout(clip)
    if info is None or len(info[1]) < 4:
        return None
    base_ss, S = info
    cpb = _channels_per_bone(clip)
    if cpb is None:
        return None
    d = clip.data
    N = clip.nbones
    bB = d[base_ss + S[-4]:base_ss + S[-3]]   # OMIT bitmap
    bA = d[base_ss + S[-3]:base_ss + S[-2]]   # PRESENT bitmap
    kinds = ((0, "rot"), (1, "trans"), (2, "scale"))[:cpb]
    present = set()
    for bone in range(N):
        for chan, kind in kinds:
            g = cpb * bone + chan
            if _bitmap_bit_msb(bA, g) and not _bitmap_bit_msb(bB, g):
                present.add((bone, kind))
    return present


def clip_static_pose(clip, space="mesh"):
    """The clip's stored pose for the bones it doesn't move, in either container:
    {bone: {"rot": (x,y,z,w), "trans": (x,y,z)}}. For a clip that moves nothing this is the whole
    pose it holds (grip, aim and prop poses are stored this way). {} when there is none to read.
    [AFoP Mesh Tool]"""
    if getattr(clip, "legacy_layout", False):
        if getattr(clip, "undecoded_stream", None):
            return {}
        return {n: {k: v[0] for k, v in sl.items()} for n, sl in clip._decode_legacy(space=space, static_only=True).items()}
    if getattr(clip, "_static_unreadable", False):
        return {}
    if getattr(clip, "delta_container", False):
        if getattr(clip, "undecoded_stream", None):
            return {}
        full = clip._decode_delta_container(space=space)
        out = {}
        for i, n in enumerate(clip.names):
            sl = full.get(n) or {}
            rec = {}
            if clip.roti[i] >= 0x8000 and sl.get("rot"):
                rec["rot"] = sl["rot"][0]
            if clip.trai[i] >= 0x8000 and sl.get("trans"):
                rec["trans"] = sl["trans"][0]
            if rec:
                out[n] = rec
        return out
    return read_static_pose(clip, space=space) or {}


def read_static_pose(clip, space="mesh", present_channels=None):
    """Recover the per-bone STATIC (un-animated) pose stored in the pool's static-constant section.

    The engine poses every bone from these constants; bones a clip does not animate (teeth, the
    procedural twist/driver bones that drive the back-leg flaps, all the *_End leaves, ...) take
    their local transform from here, NOT from the .mmb bind rest -- the two differ by up to ~30deg,
    which is what deforms those parts if they're left at bind.

    Returns {bone_name: {"rot": (x,y,z,w), "trans": (x,y,z)}} for the bones that have a stored
    record, in the requested `space` ("mesh" default, "cast", or "internal").

    RECORD FORMAT (VERIFIED vs ban_walk_fw_01.cast, exact on the leading bones):
      - 12-byte records = 3x little-endian f32 = internal components (c0,c1,c2).
      - Emitted in interleaved per-bone channel order (NAME order; for each bone its static ROT
        record then its static TRANS record), i.e. build_order over the STATIC channels.
      - Rotation: cast quat xyz = (-c2, c0, -c1), w = sqrt(1-|xyz|^2); then cast_rotation_to_mesh.
      - Translation: cast cm (tx,ty,tz) = (c2*100, -c0*100, c1*100); then cast_translation_to_mesh.

    OMISSION (SOLVED -- exact, cast-free): the section has fewer records than static channels because
    pure-rest channels (identity rot / zero trans, and a handful of constant animation-flagged ones)
    are omitted. Which channels have a record is read directly from the container via
    static_present_set(clip): channel g=2*bone+(0 rot/1 trans) has a record iff bitmapA[g] set AND
    bitmapB[g] clear (the two sub-sections before the const pool; matches hunter.exe @0x1405a4090).
    Verified EXACT on ban_walk_fw_01 / ban_ground_idle_01 / wl_banshee_01.

    `present_channels`: optional explicit set of (bone_index, 'rot'|'trans') overriding the in-file
    resolution. When None (default) the set is resolved from the bitmaps. Records are assigned to the
    present channels in ascending global-channel order. If the resolved/supplied count disagrees with
    the record count, returns {} (safe no-op) rather than emit a desynced pose.
    """
    reg = _static_const_region(clip)
    if reg is None:
        return {}
    const_off, const_end = reg
    nrec = (const_end - const_off) // 12
    d = clip.data
    N = clip.nbones

    if present_channels is None:
        # Resolve the present-set DIRECTLY from the container's bitmaps (exact, cast-free, general).
        present_channels = static_present_set(clip)
        if present_channels is None:
            # No bitmaps locatable. Safe fallback: only the no-omission case can be read blind.
            static_chans = [(i, k) for i in range(N)
                            for k in (("rot",) if clip.roti[i] >= 0x8000 else ())
                            + (("trans",) if clip.trai[i] >= 0x8000 else ())]
            if nrec == len(static_chans):
                present_channels = set(static_chans)
            else:
                return {}

    # Records are stored in ASCENDING global-channel order (g = 3*bone + 0/1/2 for rot/trans/scale).
    # Order the present channels the same way so record ri maps to the correct channel. Scale records
    # are interleaved and MUST be ordered/counted here even though most rigs leave scale at 1.0.
    _ord = {"rot": 0, "trans": 1, "scale": 2}
    present = sorted(present_channels, key=lambda bk: 3 * bk[0] + _ord[bk[1]])
    if len(present) != nrec:
        # supplied/!resolved map disagrees with the record count; refuse rather than desync
        return {}

    out = {}
    for ri, (bone, kind) in enumerate(present):
        c0, c1, c2 = struct.unpack_from("<3f", d, const_off + ri * 12)
        name = clip.names[bone]
        slot = out.setdefault(name, {})
        if kind == "rot":
            qx, qy, qz = -c2, c0, -c1
            s = 1.0 - (qx * qx + qy * qy + qz * qz)
            qw = math.sqrt(s) if s > 0.0 else 0.0
            if space == "internal":
                slot["rot"] = (c0, c1, c2)
            elif space == "cast":
                slot["rot"] = (qx, qy, qz, qw)
            else:
                slot["rot"] = cast_rotation_to_mesh(qx, qy, qz, qw)
        elif kind == "scale":
            # Scale record consumes a pool slot; emit raw components (internal). Most rigs store 1.0;
            # left untransformed since the cast scale convention isn't needed for the rot/trans fix.
            slot["scale"] = (c0, c1, c2)
        else:
            tx, ty, tz = c2 * 100.0, -c0 * 100.0, c1 * 100.0
            if space == "internal":
                slot["trans"] = (c0, c1, c2)
            elif space == "cast":
                slot["trans"] = (tx, ty, tz)
            else:
                slot["trans"] = cast_translation_to_mesh(tx, ty, tz)
    return out


def align_static_records(clip, ref_rot_cast=None, ref_trans_cm=None, skip_cost=0.4):
    """Offline helper: recover the present-channel set for a static-constant section that has
    omissions, by DP-aligning the 12-byte records to a reference pose (e.g. the .cast or the .mmb
    bind). Returns a set of (bone_index, 'rot'|'trans') suitable for read_static_pose's
    `present_channels`. This is the offline counterpart to detect_drops_dp for the static pool.

    `ref_rot_cast`:  {bone_name: (x,y,z,w)} reference rotations in CAST space.
    `ref_trans_cm`:  {bone_name: (tx,ty,tz)} reference translations in cast cm.
    Channels with no reference entry are scored neutrally. The aligner skips
    (#channels - #records) channels at `skip_cost` each; lower skip_cost keeps more channels.
    """
    reg = _static_const_region(clip)
    if reg is None:
        return set()
    const_off, const_end = reg
    nrec = (const_end - const_off) // 12
    d = clip.data
    N = clip.nbones
    recs = [struct.unpack_from("<3f", d, const_off + r * 12) for r in range(nrec)]
    chans = []
    for i in range(N):
        if clip.roti[i] >= 0x8000:
            chans.append((i, "rot"))
        if clip.trai[i] >= 0x8000:
            chans.append((i, "trans"))

    def _qd(a, b):
        dd = abs(sum(x * y for x, y in zip(a, b)))
        dd = min(1.0, max(-1.0, dd))
        return math.degrees(2 * math.acos(dd))

    def cost(r, ch):
        bone, kind = ch
        name = clip.names[bone]
        c0, c1, c2 = recs[r]
        if kind == "rot":
            ref = (ref_rot_cast or {}).get(name)
            if ref is None:
                return 2.0
            qx, qy, qz = -c2, c0, -c1
            s = 1.0 - (qx * qx + qy * qy + qz * qz)
            qw = math.sqrt(s) if s > 0.0 else 0.0
            return min(_qd((qx, qy, qz, qw), ref), 180.0) / 30.0
        ref = (ref_trans_cm or {}).get(name)
        if ref is None:
            return 2.0
        got = (c2 * 100.0, -c0 * 100.0, c1 * 100.0)
        return min(math.sqrt(sum((a - b) ** 2 for a, b in zip(got, ref))), 50.0) / 5.0

    def can_skip(ch):
        # A channel is omitted from the section ONLY when its value is identity (rotation) or zero
        # (translation) -- verified: every omitted channel in ban_walk is identity/zero. Forbidding
        # the skip of a non-identity channel removes the soft-cost aligner's bad local skips.
        bone, kind = ch
        name = clip.names[bone]
        if kind == "rot":
            ref = (ref_rot_cast or {}).get(name)
            return ref is None or abs(abs(ref[3]) - 1.0) < 5.0e-3
        ref = (ref_trans_cm or {}).get(name)
        return ref is None or (abs(ref[0]) + abs(ref[1]) + abs(ref[2])) < 5.0e-2

    K = len(chans)
    R = nrec
    INF = float("inf")
    dp = [[INF] * (R + 1) for _ in range(K + 1)]
    bk = [[None] * (R + 1) for _ in range(K + 1)]
    dp[0][0] = 0.0
    for ci in range(K):
        skippable = can_skip(chans[ci])
        for r in range(R + 1):
            cur = dp[ci][r]
            if cur == INF:
                continue
            if skippable and cur + skip_cost < dp[ci + 1][r]:
                dp[ci + 1][r] = cur + skip_cost
                bk[ci + 1][r] = (r, 0)
            if r < R:
                cc = cur + cost(r, chans[ci])
                if cc < dp[ci + 1][r + 1]:
                    dp[ci + 1][r + 1] = cc
                    bk[ci + 1][r + 1] = (r, 1)
    ci, r = K, R
    present = set()
    while ci > 0:
        pr, act = bk[ci][r]
        if act == 1:
            present.add(chans[ci - 1])
        ci -= 1
        r = pr
    return present


def _is_sentinel_envelope(clip, ci):
    """Placeholder/sentinel curve -> the engine holds the bone at its rest pose. Marked by a degenerate
    envelope: >=2 axes have zero span and a vmin component pinned at exactly 1.0 (out of range for a
    normalized 0..1 envelope min). The observed literal sentinel is vmin=(0.1,1.0,1.0) span=(0.9,0,0);
    decoding it yields a garbage constant (internal ~(.,1,1) -> cast (100,-10,100)). The bone's true value
    is its rest/.mmb bind (the .cast holds these bones constant). .anim-intrinsic -- needs no bind or cast.
    Generalises the is_degenerate_rot_curve idea to the envelope layer and covers TRANS as well as ROT."""
    try:
        vmin, span = clip.envelope(ci)
    except Exception:
        return False
    zero = sum(1 for j in range(3) if abs(span[j]) < 1e-6)
    pinned = any(abs(vmin[j] - 1.0) < 1e-4 for j in range(3))
    return zero >= 2 and pinned


def anim_decode(clip, static_rotations=None, bind_translation_cm=None, space="mesh",
                rest_rotations=None, compose_rest=False, fill_static=True, kinds=None):
    """Decode a clip to per-bone animation.

    Returns {bone_name: {"rot": [(x,y,z,w)...], "trans": [(x,y,z)...]}}.
    `space` is "mesh" (Blender-ready) or "cast" (cm / cast quaternion) or
    "internal" (raw decoded components, debugging).
    Bones absent from the result simply have no animated channel (leave at bind).

    VERIFIED vs hunter.exe (Frida r8 capture, ban_fly_normal_01): the single-block
    decode reproduces the engine's actual LOCAL bone rotations to ~1e-6 for all animated
    bones, INCLUDING the central axis (spine/neck/head/tail). The decoded rotations are
    Blender-native local pose rotations and are emitted directly. An earlier theory that
    ver-19 stored a DELTA needing `rest ∘ delta` composition was a FALSE premise -- it
    came from comparing decoded local rotations against the .cast's COMPOSED-pose
    representation. Composition is therefore OFF by default (`compose_rest=False`); do not
    re-enable it without re-verifying against engine output.

    `rest_rotations` (optional, bone_name -> cast-space x,y,z,w) and `compose_rest` exist ONLY for
    the legacy/debug `rest ∘ delta` composition (default OFF -- it was a false premise; see above).
    Degenerate padding slots are no longer filled from a table here: the curve is simply dropped so
    the importer leaves the bone at its skeleton (.mmb) bind, which is the rest the engine uses.

    `static_rotations` is the per-clip omission set: a set of bone indices
    (rotation omission, ver-19) or (bone, channel) tuples (ver-18 mixed). Build
    it offline once with the snowdrop_offline_extract tool and ship it in a per-clip
    table; the runtime importer passes it here and never needs the .cast.

    For an all-static rest/bind pose (`clip.is_rest_pose`) there is no animated
    stream, so this returns `{}`: applied to the imported rig every bone keeps
    its bind transform, which *is* the rest pose. Use `read_static_pose()` to
    recover the stored static values explicitly.
    """
    def _static_fill(result):
        # Additive: fill non-flagged rotation bones (STATIC const-pool record, or OMIT->identity) and
        # non-flagged static translations. Runs even when the animated stream can't be aligned, so the
        # un-driven bones (back-leg flaps etc.) get their correct stored pose instead of holding at
        # .mmb bind. Channel = cpb*bone; validated vs the Frida hunter.exe capture and the .cast.
        #
        # SINGLE-BLOCK ONLY: the const-pool layout/convention is validated for single-block clips
        # (chi, ban_fly; the back-leg-flap banshee clips are single-block). On multi-block clips the
        # pool can mislocate, and since un-animated bones already equal their .mmb bind in the cast,
        # holding at bind (pristine) is correct there. Filling multi-block overwrote correct bind
        # poses and regressed the corpus, so leave multi-block bones at bind.
        if not fill_static or getattr(clip, "delta_container", False) or space not in ("mesh", "cast"):
            return result
        if not getattr(clip, "single_block", False):
            return result
        F = max(int(getattr(clip, "nframes", 1)), 1)
        ident = (0.0, 0.0, 0.0, 1.0) if space == "cast" else cast_rotation_to_mesh(0.0, 0.0, 0.0, 1.0)
        sp = read_static_pose(clip, space=space)
        present = static_present_set(clip) or set()
        pres_rot = {b for (b, k) in present if k == "rot"}
        for b in range(clip.nbones):
            if clip.roti[b] < 0x8000:
                continue
            name = clip.names[b]
            slot = result.setdefault(name, {})
            if "rot" in slot:
                continue
            srot = sp.get(name, {}).get("rot")
            if srot is not None:
                slot["rot"] = [srot] * F
            # else: an omitted/absent static rotation is HELD AT REST -- leave it unset so the importer
            # applies the bone's .mmb bind (its true rest). Emitting identity here was wrong for bones
            # whose rest is non-identity (e.g. bow C_gripArrow_*, C_handle_*): it flipped them to identity
            # in-engine and failed the cast. Mirrors the degenerate-rot-curve and placeholder-trans rules.
        for b in range(clip.nbones):
            if clip.trai[b] < 0x8000:
                continue
            strans = sp.get(clip.names[b], {}).get("trans")
            if strans is not None:
                result.setdefault(clip.names[b], {}).setdefault("trans", [strans] * F)
        return result

    if clip.is_rest_pose:
        return {}
    if getattr(clip, "legacy_layout", False) and not getattr(clip, "undecoded_stream", None):
        return clip._decode_legacy(space=space)       # (pre-v10 layout; every bone, like the delta path)
    if getattr(clip, "undecoded_stream", None):
        # Stream layout the codec can't decode yet (e.g. v10/v12 8-byte rotation records); the
        # importer holds every channel at the .mmb bind rather than emitting garbage.
        return {}
    if getattr(clip, "delta_container", False):
        # v13 / pre-17 delta container: separate decode path (smallest-three DROT/ROTD + DTRA),
        # validated to ~1e-9 vs the .cast. Static bones are left at bind, as in the v17 path.
        return clip._decode_delta_container(space=space)
    if static_rotations is None:
        # Pristine preference: the file's skip bitmap (skip_omit_set) when it validates to ncurve,
        # else the cast-free detector. Both feed the LEGACY rot/trans build_order -- the corpus-
        # validated path. Only if BOTH fail to align do we try the bitmap-driven order (which adds
        # animated scale channels) as a last resort, so single-block cpb=3 rigs (hex) decode while
        # the many multi-block clips keep their validated alignment.
        static_rotations = skip_omit_set(clip)
        n_flag = (sum(1 for v in clip.roti if v < 0x8000) +
                  sum(1 for v in clip.trai if v < 0x8000))
        if static_rotations is None or (n_flag - len(static_rotations)) != clip.ncurve:
            try:
                static_rotations = detect_static_rotations(clip, bind_translation_cm)
            except ValueError:
                static_rotations = None
    cpb = _channels_per_bone(clip)
    is_cpb3 = cpb == 3
    legacy = build_order(clip, static_rotations) if static_rotations is not None else None
    order = legacy
    if is_cpb3:
        # cpb=3 rigs (creatures/props) stream SCALE channels. The legacy rot/trans name-walk ignores the
        # scale slot and mis-maps curves to bones even when its length coincidentally equals ncurve
        # (hyp_flinch SB: 89r+27t==116, true 85r+17t+12s; hyp_generic_gallop MB: 87r+33t==120, true
        # 87r+21t+12s). The bitmap-driven order reads the real per-channel layout (validated 0-bad rot &
        # trans vs .cast on BOTH the single-block and multi-block clip). Override the legacy order ONLY
        # when the bitmap order DIFFERS from it -- a no-op on cpb=3 clips without animated scale, so
        # currently-passing clips cannot regress. NOTE: multi-block support is NEW; an older note flagged
        # ikran/direhorse/banshee multi-block variants desyncing on TRANSLATION through this path, so
        # multi-block cpb=3 MUST be corpus-validated for pass->MISMATCH before promotion.
        bm = build_order_bitmap(clip, multiblock_ok=True)
        if bm is not None and bm != legacy:
            order = bm
    if order is None or (not is_cpb3 and len(order) != clip.ncurve):
        # legacy alignment unavailable -> last resort: bitmap-driven order (incl. animated scale).
        bm = build_order_bitmap(clip, multiblock_ok=True)
        if bm is not None:
            order = bm
    if order is None or len(order) > clip.ncurve or (not is_cpb3 and len(order) != clip.ncurve):
        # nothing aligns the stream -> emit only the alignment-independent static/omit pose.
        return _static_fill({})

    result = {}
    for ci, (bone, kind) in enumerate(order):
        if kinds is not None and kind not in kinds:
            continue                           # (only some kinds of curve asked for: e.g. a length check)
        name = clip.names[bone]
        slot = result.setdefault(name, {})
        if kind != "scale" and _is_sentinel_envelope(clip, ci):
            # Placeholder/sentinel curve -> leave the bone unset so the importer applies its .mmb bind
            # (its true rest). Decoding the sentinel envelope produces garbage (e.g. (100,-10,100)).
            continue
        if kind == "rot":
            # A handful of bones are flagged animated but their single-block rotation
            # slot is a degenerate (flat, pinned-at-vmin) padding curve carrying no
            # animation; the engine uses the bone's rest rotation instead. Detect this
            # generically (zero false positives, verified vs engine) and emit the rest.
            # If the slot is degenerate but we have no known rest value (e.g. a creature
            # not in the table), emit the IDENTITY rotation rather than the meaningless
            # decoded padding -- that leaves the bone at its rig bind pose, which is the
            # safe, visually-correct default (never worse than decoding padding).
            if clip.is_degenerate_rot_curve(ci):
                # Flat padding slot -- not live animation. The engine ignores the stored value and
                # uses the bone's REST rotation. Emit nothing so the importer leaves the bone at its
                # skeleton (.mmb) bind, the real rest we already have, instead of a hardcoded
                # per-creature value. The detector has zero false positives (validated vs engine),
                # so this never drops a genuinely-animated curve.
                continue
            comps = clip.decode_curve(ci)           # list of [c0,c1,c2] per frame
            # Garbage guard. The three stored components are the quaternion's x, y, z with w implied
            # (w = sqrt(1 - x^2 - y^2 - z^2), never negative) -- not smallest-three -- so each may be
            # anything up to 1: a joint turned more than ~106 degrees from its parent has one above
            # 0.8 (a thanator's back knee bends to ~122 degrees as a single-axis hinge, 0.877). The
            # old guard dropped every component past 0.8, which held knees, ankles and toes of many
            # creatures at their bind (3,410 curves in 454 of 1,072 clips checked). A curve that is
            # really not a rotation (rare multi-block type-18 raw-f32 slots whose bits aren't a
            # quaternion) has non-finite values or |xyz| past 1: only that is skipped, so the
            # importer leaves the bone at its .mmb bind rather than emitting a quaternion that flings.
            if any((c != c or c in (float("inf"), float("-inf"))) or (fr[0] * fr[0] + fr[1] * fr[1] + fr[2] * fr[2]) > 1.0404
                   for fr in comps for c in fr):
                continue
            seq = []
            rest_q = (rest_rotations.get(name) if (rest_rotations and compose_rest) else None)
            for c0, c1, c2 in comps:
                qx, qy, qz = -c2, c0, -c1
                s = 1.0 - (qx * qx + qy * qy + qz * qz)
                qw = math.sqrt(s) if s > 0.0 else 0.0
                if rest_q is not None:                 # ver-19: rest ∘ delta (cast space)
                    qx, qy, qz, qw = _quat_mul(rest_q, (qx, qy, qz, qw))
                if space == "internal":
                    seq.append((c0, c1, c2))
                elif space == "cast":
                    seq.append((qx, qy, qz, qw))
                else:
                    seq.append(cast_rotation_to_mesh(qx, qy, qz, qw))
            slot["rot"] = seq
        elif kind == "scale":
            # Animated scale (rigs whose pool flag 0x100 is set: three channels a bone). Its three
            # components lie on the same axes as the translation's - a tetrapteron's feather folds by
            # scaling down the component its child's offset runs along - so in mesh space they are
            # (c0, c1, c2) as they are (translation: cast (c2, -c0, c1) cm -> mesh (c0, c1, c2) m),
            # and in cast space (c2, c0, c1), unsigned. [AFoP Mesh Tool, from the game's clips]
            comps = clip.decode_curve(ci)
            if space == "cast":
                slot["scale"] = [(c2, c0, c1) for c0, c1, c2 in comps]
            else:
                slot["scale"] = [(c0, c1, c2) for c0, c1, c2 in comps]
        else:
            comps = clip.decode_curve(ci)           # list of [c0,c1,c2] per frame
            seq = []
            for c0, c1, c2 in comps:
                tx, ty, tz = c2 * 100.0, -c0 * 100.0, c1 * 100.0   # cast cm
                if space == "internal":
                    seq.append((c0, c1, c2))
                elif space == "cast":
                    seq.append((tx, ty, tz))
                else:
                    seq.append(cast_translation_to_mesh(tx, ty, tz))
            slot["trans"] = seq
    return _static_fill(result)

# --- cast-free drop-set detector (DP alignment over NAME-walk slots) -------- #
def detect_drops_dp(clip, bind_rot_int, bind_trans_int, tol=0.03,
                    BIG=1.0e4, SOFT_W=4.0, ROT_W=1.0, DROP=0.35,
                    TRANS_REWARD=0.15, ROTMAG=2.0):
    """Resolve which animated-flagged channels are absent from the stream.

    Walks the NAME-order candidate slots (rot before trans per bone) and aligns
    the `ncurve` stream curves onto them via dynamic programming, dropping
    exactly (#candidates - ncurve) slots. Translations are a hard anchor (a
    present translation's envelope must bracket the bone's bind translation);
    rotations use a soft continuous distance. `bind_*_int` map bone index ->
    internal-space (3,) bind components. Returns (dropped_set, order_list)."""
    slots = []
    for i in range(clip.nbones):
        if clip.roti[i] < 0x8000:
            slots.append((i, "rot"))
        if clip.trai[i] < 0x8000:
            slots.append((i, "trans"))
    K = len(slots); n = clip.ncurve; D = K - n
    if D < 0:
        raise ValueError("more stream curves than flagged channels")
    lohi = []
    for ci in range(n):
        vmin, span = clip.envelope(ci)
        lo = [min(vmin[j], vmin[j] + span[j]) for j in range(3)]
        hi = [max(vmin[j], vmin[j] + span[j]) for j in range(3)]
        lohi.append((lo, hi, max(abs(x) for x in lo + hi)))

    def dist_outside(lo, hi, b):
        s = 0.0
        for j in range(3):
            if b[j] < lo[j] - tol:
                s += (lo[j] - tol) - b[j]
            elif b[j] > hi[j] + tol:
                s += b[j] - (hi[j] + tol)
        return s

    def fill_cost(ci, si):
        bone, ch = slots[si]; lo, hi, mag = lohi[ci]
        if ch == "trans":
            b = bind_trans_int.get(bone)
            if b is None:
                return SOFT_W
            # reward a translation curve that brackets its bone's bind translation,
            # so strong translation anchors lock the alignment harder
            return -TRANS_REWARD if dist_outside(lo, hi, b) <= 0.0 else BIG
        # rotation slot: a unit-quaternion component can't exceed ~1, so an
        # envelope reaching well past that is really a translation -> forbid here
        base = SOFT_W if (bind_rot_int.get(bone) is None) else ROT_W * dist_outside(lo, hi, bind_rot_int[bone])
        if mag > ROTMAG:
            base += BIG
        return base

    INF = float("inf")
    dp = [[INF] * (n + 1) for _ in range(K + 1)]
    bk = [[None] * (n + 1) for _ in range(K + 1)]
    dp[0][0] = 0.0
    for i in range(K):
        row = dp[i]; nrow = dp[i + 1]
        for j in range(n + 1):
            cur = row[j]
            if cur == INF:
                continue
            if (i - j) < D:                       # drop slot i
                c = cur + DROP
                if c < nrow[j]:
                    nrow[j] = c; bk[i + 1][j] = (j, 0)
            if j < n:                              # fill slot i with curve j
                c = cur + fill_cost(j, i)
                if c < dp[i + 1][j + 1]:
                    dp[i + 1][j + 1] = c; bk[i + 1][j + 1] = (j, 1)
    i, j = K, n
    dropped = set(); order = [None] * n
    while i > 0:
        pj, act = bk[i][j]
        if act == 0:
            dropped.add(slots[i - 1])
        else:
            order[j - 1] = slots[i - 1]
        i -= 1; j = pj
    return dropped, order
