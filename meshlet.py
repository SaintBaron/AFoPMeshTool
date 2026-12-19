"""Cluster ("meshlet") data of .mmb meshes whose lod_info_type is 2: reading and building.

One section per LOD, after all the primary LOD data of the file:

    info records     16 bytes x count   u32 vertex offset | count << 23
                                        u32 triangle offset | count << 23
                                        3 x int16 anchor (x, y, z; worth 256 position steps each)
                                        float16 Q, the position scale (the same for a whole LOD)
    culling records  16 bytes x count   u32 sphere centre (3 x signed 10 bits, x Q)
                                        u32 bone slot (skinned) / cone apex (not skinned)
                                        u32 cone axis (not skinned)
                                        u32 radius (10 bits, x 2Q) | cone cutoff << 10 | flags << 20
    vertices         8 + rest of the first vertex stream, per cluster vertex:
                     int16 x, y, z, shift; position = ((xyz << shift) + anchor * 256) * Q / (2^23 - 1)
    second stream    the vertex's second-stream bytes (normal, tangent, UVs, colours), copied
    triangles        u32 per triangle: three 10-bit indices into the cluster's own vertices

At most 64 vertices and 64 triangles per cluster. The LOD record's 28 extra bytes are seven u32:
f0 a base, f1 count, f2 = f0 + 32 * count, f3 = f2 + vertex bytes, f4 = f3 + second-stream bytes,
f5 the section's file offset, f6 its size.

The layout was worked out by Joss from the game's shader source (v0.1.75 of his branch of this
add-on); it is checked here against 250 sections dumped from the game's files (mmb_scan, Dec 2026):
positions decode to the LOD's own vertices to 0.015% of the model's size in all 250, every cluster
vertex's extra bytes are a LOD vertex's, and the stored spheres hold their clusters' vertices.
No Blender imports: usable on its own.

mmb_scan3 (Dec 2026, every 12th of the game's 73,308 models: 7,362 sections, 848,000 clusters):
  * every section's four regions have exactly these sizes; a mesh with float positions keeps 8-byte
    int16 cluster positions and copies what follows its 12-byte position (113 sections);
  * Q is the LOD's largest coordinate (as a float16) in all 7,249 sections measured, one per LOD;
  * skinned clusters: flags 5, the second word a bone slot of the mesh, third word and cone bits 0
    (1,341 sections, no exception); their spheres are 1.8x to 3.4x the tight one (1st to 99th
    percentile of 266 clusters, median 2.5x) - no rule found, so the widest is written;
  * static clusters: flags 7 (48%), 21 (39%) or 5 (2.5%, with words two and three 0); their
    spheres are tight (stored radius / farthest vertex: 1.00 to 1.04);
  * flags 7 = sphere + back-face cone: third word the cone axis, minus the mean of the unit
    triangle normals (900 of 900 clusters); cone bits sqrt(1 - d^2), d the least agreement of a
    triangle normal with that mean (within 0.004); the second word is a float >= 0 (0 on 7.5%)
    that follows meshoptimizer's apex distance (0.85 correlation, median ratio 0.97) but not
    exactly from any centre that can be rebuilt from the cluster (160 clusters read whole): cones
    are not written;
  * flags 21 = sphere + box: see culling_record().
mmb_scan4: a section mixes flags 7 and 21 freely (cone where the normals agree, box otherwise).
Static clusters are written with flags 21, which only gives up the back-face test."""

import struct

import numpy as np

MAX_VERTS = 64
MAX_TRIS = 64
Q23 = 8388607.0                      # 2^23 - 1
FLAG_FRUSTUM, FLAG_BACKFACE, FLAG_OCCLUSION, FLAG_BOX = 1, 2, 4, 16


# ---- splitting a LOD into clusters -----------------------------------------------------------------

def _morton_order(centroids):
    c = np.asarray(centroids, float)
    mn = c.min(0)
    rng = np.maximum(c.max(0) - mn, 1e-9)
    q = np.clip(((c - mn) / rng * 1023.0).astype(np.int64), 0, 1023)

    def part(n):
        n = n & 0x3FF
        n = (n | (n << 16)) & 0x30000FF
        n = (n | (n << 8)) & 0x300F00F
        n = (n | (n << 4)) & 0x30C30C3
        n = (n | (n << 2)) & 0x9249249
        return n
    return np.argsort(part(q[:, 0]) | (part(q[:, 1]) << 1) | (part(q[:, 2]) << 2), kind="stable")


def build_meshlets(positions, triangles, max_verts=MAX_VERTS, max_tris=MAX_TRIS):
    """-> [(vertex indices of the LOD, triangles as indices into that list)]. Grows each cluster
    along shared vertices first, then carries on with the nearest unused triangle (Z-order of the
    triangle centres) until it holds 64 vertices or 64 triangles. Every triangle lands in exactly
    one cluster, in the winding it came in.

    The triangles next to a cluster are taken newest first: those round the last triangle's third
    vertex, last to first, then its second's, then its first's, then the triangle before... Kept as
    one cursor per vertex visited (not a copy of its triangle list each time), and a triangle once
    used is stepped over for good (each vertex's list links every used triangle to the nearest
    unused one before it), so a vertex shared by thousands of triangles - a fan's hub - costs no
    more than any other. The clusters are the same as walking full copies."""
    P = np.asarray(positions, dtype=np.float64)
    T = np.asarray(triangles, dtype=np.int64).reshape(-1, 3)
    M = len(T)
    if M == 0:
        return []
    Tl = T.reshape(-1).tolist()                # (triangle ti's corners: Tl[3*ti:3*ti+3])
    order = _morton_order((P[T[:, 0]] + P[T[:, 1]] + P[T[:, 2]]) / 3.0).tolist()
    # each vertex's triangles, in triangle order (a triangle naming a vertex twice is there twice),
    # as one flat list: vertex v's run is flat[lo[v]:hi[v]]
    flat_v = T.reshape(-1)
    srt = np.argsort(flat_v, kind="stable")
    tri_of = (srt // 3).tolist()
    where = np.empty(3 * M, np.int64)
    where[srt] = np.arange(3 * M)
    sv = flat_v[srt]
    first = np.ones(3 * M, bool)
    first[1:] = sv[1:] != sv[:-1]
    starts = np.nonzero(first)[0]
    ends = np.append(starts[1:], 3 * M)
    nv = int(sv[-1]) + 1
    lo_a = np.zeros(nv, np.int64)
    hi_a = np.zeros(nv, np.int64)
    lo_a[sv[starts]] = starts
    hi_a[sv[starts]] = ends - 1                # (the last index of the run)
    lo, top = lo_a.tolist(), hi_a.tolist()
    run_lo = np.repeat(starts, ends - starts)
    w3 = where.reshape(-1, 3)
    kill_to = np.where(w3 - 1 >= run_lo[w3], w3 - 1, -1)     # (a used corner links to the one before it in its run)
    c_at, c_to = w3.reshape(-1).tolist(), kill_to.reshape(-1).tolist()
    link = list(range(3 * M))                 # (alive: itself; used: towards the unused one before it, -1 none)

    used = bytearray(M)
    ptr = 0
    left = M
    out = []
    while left > 0:
        while ptr < M and used[order[ptr]]:
            ptr += 1
        if ptr >= M:
            break
        mverts = {}
        mtris = []
        f_lo, f_at = [], []                    # (the frontier: per vertex visited, its run's start and the next index to look at)

        def attach(ti):
            k = 3 * ti
            a, b, c = Tl[k], Tl[k + 1], Tl[k + 2]
            if a not in mverts:
                mverts[a] = len(mverts)
            if b not in mverts:
                mverts[b] = len(mverts)
            if c not in mverts:
                mverts[c] = len(mverts)
            mtris.append(ti)
            used[ti] = 1
            link[c_at[k]] = c_to[k]
            link[c_at[k + 1]] = c_to[k + 1]
            link[c_at[k + 2]] = c_to[k + 2]
            f_lo.extend((lo[a], lo[b], lo[c]))
            f_at.extend((top[a], top[b], top[c]))

        attach(order[ptr])
        left -= 1
        while len(mtris) < max_tris and len(mverts) < max_verts:
            added = False
            while f_lo:
                j = f_at[-1]
                if j >= 0 and link[j] != j:    # (stepped over: used triangles, to the nearest unused one)
                    r = j
                    while r >= 0 and link[r] != r:
                        r = link[r]
                    while j >= 0 and link[j] != j:
                        nxt = link[j]
                        link[j] = r
                        j = nxt
                    j = r
                if j < f_lo[-1]:
                    f_lo.pop()
                    f_at.pop()
                    continue
                f_at[-1] = j - 1
                ti = tri_of[j]
                k = 3 * ti
                a, b, c = Tl[k], Tl[k + 1], Tl[k + 2]
                extra = (a not in mverts) + (b not in mverts and b != a) + (c not in mverts and c != a and c != b)
                if len(mverts) + extra > max_verts:
                    continue
                attach(ti)
                left -= 1
                added = True
                break
            if added:
                continue
            while ptr < M and used[order[ptr]]:
                ptr += 1
            if ptr >= M:
                break
            ti = order[ptr]
            if len(mverts) + sum(1 for v in set(Tl[3 * ti:3 * ti + 3]) if v not in mverts) > max_verts:
                break
            attach(ti)
            left -= 1
        out.append((list(mverts), [(mverts[Tl[3 * ti]], mverts[Tl[3 * ti + 1]], mverts[Tl[3 * ti + 2]]) for ti in mtris]))
    return out


# ---- positions ---------------------------------------------------------------------------------------

def global_q(P):
    """The position scale of a LOD: a float16 just above its largest coordinate, so every anchor
    fits its int16."""
    P = np.asarray(P, float)
    maxc = float(np.abs(P).max()) if len(P) else 1.0
    q = float(np.float16(min(max(maxc * (Q23 / 8388352.0) * 1.0001, 6.1e-5), 65504.0)))
    if not (q > 0.0) or q != q or q == float("inf"):
        q = 65504.0
    while maxc * (Q23 / q) > 8388352.0 and q < 65504.0:
        q = float(np.float16(q * 1.0009))
    return q


def encode_positions(Pm, Q):
    """-> (int16 (n, 4): x, y, z, shift; anchor (3,) int16) for one cluster's vertices."""
    V = np.asarray(Pm, np.float64) * (Q23 / Q)
    anchor = np.clip(np.round((V.min(0) + V.max(0)) * 0.5 / 256.0), -32768, 32767).astype(np.int64)
    d = V - anchor[None, :] * 256.0
    shift = np.zeros(len(d), np.int64)
    for _ in range(31):
        over = np.abs(np.round(d / (2.0 ** shift)[:, None])).max(1) > 32767.0
        if not over.any():
            break
        shift[over] += 1
    out = np.zeros((len(d), 4), np.int16)
    out[:, :3] = np.clip(np.round(d / (2.0 ** shift)[:, None]), -32768, 32767).astype(np.int16)
    out[:, 3] = shift.astype(np.int16)
    return out, anchor


def decode_positions(xyzw, anchor, Q):
    a = np.asarray(xyzw, np.int64)
    s = (a[:, 3] & 31)[:, None]
    return ((a[:, :3] << s) + np.asarray(anchor, np.int64)[None, :] * 256) * (Q / Q23)


# ---- culling ------------------------------------------------------------------------------------------

def _snorm(v, bits):
    m = (1 << (bits - 1)) - 1
    return int(round(max(-1.0, min(1.0, v)) * m)) & ((1 << bits) - 1)


def _from_snorm(v, bits):
    m = (1 << (bits - 1)) - 1
    v &= (1 << bits) - 1
    if v >> (bits - 1):
        v -= 1 << bits
    return max(v / m, -1.0)


SKINNED_SPHERE = 4.0      # the game's skinned clusters store spheres 1.9x to 4.0x the tight one: about
                          # 2x where every vertex is on one bone, about 3x and more where the primary
                          # bone holds little of the weight (758 clusters of two game models; best
                          # fit 2.2 + 1.95 * (1 - mean primary weight), 6.6% off). No exact rule from
                          # the mesh's own data, so the widest seen is written: a sphere that is too
                          # big only culls less. The bone is the slot with the most weight in the
                          # cluster (758 of 758).


def culling_record(Pm, Q, bone=0, skinned=False):
    """Skinned: a sphere (widened, see SKINNED_SPHERE) and the bone slot it moves with, flags 5.
    Static: a sphere and a box - flags 21, the third word the box's half-sizes about the sphere's
    centre as three 10-bit fractions of Q. That is how the game stores every static cluster it
    gives no back-face cone (332,552 clusters in mmb_scan3; in mmb_scan4 the stored half-sizes are
    the cluster's own, to within the centre's rounding, on 160 clusters read whole). The second
    word of such a cluster holds leftovers in the game's files (one value through a section, often
    another on its first cluster) and is written 0."""
    Pm = np.asarray(Pm, float)
    c = (Pm.min(0) + Pm.max(0)) * 0.5
    cw = [_snorm(c[k] / Q, 10) for k in range(3)]
    cq = np.array([_from_snorm(w, 10) for w in cw]) * Q       # the centre as the game will read it
    radius = float(np.linalg.norm(Pm - cq, axis=1).max())
    if skinned:
        radius *= SKINNED_SPHERE
    rw = min(1023, int(np.ceil(radius / (2.0 * Q) * 1023.0 + 1e-6)))
    px = cw[0] | (cw[1] << 10) | (cw[2] << 20)
    if skinned:
        return struct.pack("<4I", px, int(bone) & 0xFFFFFFFF, 0, rw | ((FLAG_FRUSTUM | FLAG_OCCLUSION) << 20))
    half = np.abs(Pm - cq).max(0)
    hz = [min(1023, int(np.ceil(half[k] / Q * 1023.0 + 1e-6))) for k in range(3)]
    return struct.pack("<4I", px, 0, hz[0] | (hz[1] << 10) | (hz[2] << 20),
                       rw | ((FLAG_FRUSTUM | FLAG_OCCLUSION | FLAG_BOX) << 20))


def read_culling(rec, Q):
    px, py, pz, pw = struct.unpack("<4I", rec)
    return {"centre": [_from_snorm(px >> (10 * k), 10) * Q for k in range(3)],
            "box": [((pz >> (10 * k)) & 0x3FF) / 1023.0 * Q for k in range(3)],
            "radius": (pw & 0x3FF) / 1023.0 * 2.0 * Q, "cone": (pw >> 10) & 0x3FF,
            "flags": (pw >> 20) & 0x3FF, "y": py, "z": pz}


# ---- a whole section ---------------------------------------------------------------------------------

def encode_section(positions, triangles, stream0, vs, stream1, ns, pos_size=8, vertex_bone=None):
    """Builds one LOD's section.
      positions   (n, 3) as the game reads them from the first stream
      triangles   (m, 3) LOD vertex indices
      stream0/vs  the LOD's first vertex stream and its stride; what follows the position
                  (`pos_size` bytes) in each vertex is copied onto each cluster vertex
      stream1/ns  the second stream and its stride (ns 0: none)
      vertex_bone per vertex, the mesh bone slot it is weighted to most (skinned), else None
    -> {"section": bytes, "count", "verts", "tris", "pos_stride", "ns"}"""
    P = np.asarray(positions, np.float64).reshape(-1, 3)
    meshlets = build_meshlets(P, triangles)
    Q = global_q(P)
    qh = int(np.float16(Q).view(np.uint16))
    pay = max(0, vs - pos_size)
    s0 = np.frombuffer(bytes(stream0), np.uint8).reshape(-1, vs) if vs else None
    s1 = np.frombuffer(bytes(stream1), np.uint8).reshape(-1, ns) if ns else None
    recs = bytearray()
    culls = bytearray()
    posb = []
    nrmb = []
    idxb = []
    voff = toff = 0
    for vlist, ltris in meshlets:
        vl = np.asarray(vlist, np.int64)
        xyzw, anchor = encode_positions(P[vl], Q)
        blk = np.zeros((len(vl), 8 + pay), np.uint8)
        blk[:, :8] = xyzw.astype("<i2").view(np.uint8).reshape(-1, 8)
        if pay:
            blk[:, 8:] = s0[vl, pos_size:]
        posb.append(blk.tobytes())
        if ns:
            nrmb.append(s1[vl].tobytes())
        lt = np.asarray(ltris, np.uint32).reshape(-1, 3)
        idxb.append((lt[:, 0] | (lt[:, 1] << 10) | (lt[:, 2] << 20)).astype("<u4").tobytes())
        x = (voff & 0x7FFFFF) | (len(vl) << 23)
        y = (toff & 0x7FFFFF) | (len(ltris) << 23)
        recs += struct.pack("<2I3hH", x, y, int(anchor[0]), int(anchor[1]), int(anchor[2]), qh)
        bone = 0
        if vertex_bone is not None:
            b = np.asarray(vertex_bone, np.int64)[vl]
            b = b[b >= 0]
            if len(b):
                bone = int(np.bincount(b).argmax())
        # the sphere is built round the positions the game will decode, not the ones passed in
        culls += culling_record(decode_positions(xyzw, anchor, Q), Q, bone, skinned=vertex_bone is not None)
        voff += len(vl)
        toff += len(ltris)
    if voff > 0x7FFFFF or toff > 0x7FFFFF:
        raise ValueError("too many cluster vertices or triangles for one LOD")
    section = bytes(recs) + bytes(culls) + b"".join(posb) + b"".join(nrmb) + b"".join(idxb)
    order = np.concatenate([np.asarray(v, np.int64) for v, _t in meshlets]) if meshlets else np.zeros(0, np.int64)
    return {"section": section, "count": len(meshlets), "verts": voff, "tris": toff,
            "pos_stride": 8 + pay, "ns": ns, "q": Q, "order": order}


def descriptor(enc, file_offset, base=0):
    """The seven u32 of a LOD record that place `enc` at `file_offset` (f0 = `base`)."""
    f2 = base + enc["count"] * 32
    f3 = f2 + enc["verts"] * enc["pos_stride"]
    f4 = f3 + enc["verts"] * enc["ns"]
    return struct.pack("<7I", base, enc["count"], f2, f3, f4, int(file_offset), len(enc["section"]))


EMPTY_DESCRIPTOR = struct.pack("<7I", 0, 0, 0, 0, 0, 0, 0)


def decode_section(block, desc, vs, pos_size=8):
    """Reads a section back. `desc`: its seven u32. -> {"positions" (cluster vertices, in order),
    "payload" [bytes per cluster vertex], "second" [bytes], "triangles" [(a, b, c) cluster-vertex
    indices over the whole section], "clusters" [{"verts", "tris", "q", "cull"}]}."""
    f0, n, f2, f3, f4, _f5, size = desc
    block = bytes(block)
    pos_at, nrm_at, idx_at = f2 - f0, f3 - f0, f4 - f0
    ps = 8 + max(0, vs - pos_size)
    P = []
    pay = []
    tris = []
    clusters = []
    total = 0
    for i in range(n):
        x, y, ax, ay, az, qh = struct.unpack("<2I3hH", block[i * 16:i * 16 + 16])
        Q = float(np.array([qh], np.uint16).view(np.float16)[0])
        vo, vc, to, tc = x & 0x7FFFFF, x >> 23, y & 0x7FFFFF, y >> 23
        raw = np.frombuffer(block[pos_at + vo * ps:pos_at + (vo + vc) * ps], np.uint8).reshape(vc, ps)
        xyzw = raw[:, :8].copy().view("<i2").reshape(vc, 4)
        P.append(decode_positions(xyzw, (ax, ay, az), Q))
        pay += [raw[k, 8:].tobytes() for k in range(vc)]
        w = np.frombuffer(block[idx_at + to * 4:idx_at + (to + tc) * 4], "<u4")
        tris += [(vo + int(v & 0x3FF), vo + int((v >> 10) & 0x3FF), vo + int((v >> 20) & 0x3FF)) for v in w]
        clusters.append({"verts": vc, "tris": tc, "q": Q, "first_vert": vo,
                         "cull": read_culling(block[n * 16 + i * 16:n * 16 + i * 16 + 16], Q)})
        total += vc
    ns = (idx_at - nrm_at) // total if total else 0
    second = [block[nrm_at + k * ns:nrm_at + (k + 1) * ns] for k in range(total)] if ns else []
    return {"positions": np.concatenate(P) if P else np.zeros((0, 3)), "payload": pay,
            "second": second, "triangles": tris, "clusters": clusters, "ns": ns}


def check_section(enc, positions, triangles, tol, stream0=None, vs=0, stream1=None, ns=0, pos_size=8,
                  vertex_bone=None, bone_count=None):
    """Raises ValueError unless `enc` decodes to the same triangles (as positions) within `tol`.
    Given the source streams (as passed to encode_section), every byte copied from them is checked
    too, in cluster vertex order: what follows the position in the first stream, and the whole of the
    second. Given vertex_bone (skinned), each cluster's bone slot is worked out again and checked,
    and kept below bone_count when that is given. The message names the cluster, stream and field."""
    n = enc["count"]
    f2 = n * 32
    f3 = f2 + enc["verts"] * enc["pos_stride"]
    f4 = f3 + enc["verts"] * enc["ns"]
    dec = decode_section(enc["section"], (0, n, f2, f3, f4, 0, len(enc["section"])), enc["pos_stride"])
    if len(enc["section"]) != f4 + enc["tris"] * 4:
        raise ValueError("cluster section size is off")
    P = np.asarray(positions, float).reshape(-1, 3)
    T = np.asarray(triangles, np.int64).reshape(-1, 3)
    if len(dec["triangles"]) != len(T):
        raise ValueError("cluster triangles: %d, LOD triangles: %d" % (len(dec["triangles"]), len(T)))
    if any(c["verts"] > MAX_VERTS or c["tris"] > MAX_TRIS or not c["tris"] for c in dec["clusters"]):
        raise ValueError("a cluster is over its limits")
    order = enc["order"]
    err = float(np.abs(dec["positions"] - P[order]).max()) if len(order) else 0.0
    if err > tol:
        raise ValueError("cluster positions are %.6g off (allowed %.6g)" % (err, tol))
    back = order[np.asarray(dec["triangles"], np.int64)]

    def rows(a):
        return sorted(map(tuple, np.asarray(a).tolist()))
    if rows(back) != rows(T):
        raise ValueError("cluster triangles aren't the LOD's triangles")
    for c in dec["clusters"]:
        pts = dec["positions"][c["first_vert"]:c["first_vert"] + c["verts"]]
        if np.linalg.norm(pts - np.asarray(c["cull"]["centre"]), axis=1).max() > c["cull"]["radius"] * 1.0005 + 1e-9:
            raise ValueError("a cluster's sphere doesn't hold its vertices")
        if c["cull"]["flags"] & FLAG_BOX and (np.abs(pts - np.asarray(c["cull"]["centre"])).max(0) > np.asarray(c["cull"]["box"]) * 1.0005 + 1e-9).any():
            raise ValueError("a cluster's box doesn't hold its vertices")
    if stream0 is not None or stream1 is not None or vertex_bone is not None:
        _check_copied(enc, dec, stream0, vs, stream1, ns, pos_size, vertex_bone, bone_count)
    return dec


def _check_copied(enc, dec, stream0, vs, stream1, ns, pos_size, vertex_bone, bone_count):
    order = np.asarray(enc["order"], np.int64)
    pay = max(0, vs - pos_size)
    where = []                                   # (cluster of each cluster vertex)
    for i, c in enumerate(dec["clusters"]):
        where += [i] * c["verts"]

    def first_bad(got, want, stride):
        bad = np.nonzero((got != want).any(1))[0]
        if not len(bad):
            return None
        k = int(bad[0])
        b = int(np.nonzero(got[k] != want[k])[0][0])
        return k, b
    if stream0 is not None and pay:
        s0 = np.frombuffer(bytes(stream0), np.uint8).reshape(-1, vs)
        got = np.frombuffer(b"".join(dec["payload"]), np.uint8).reshape(-1, pay)
        hit = first_bad(got, s0[order, pos_size:], pay)
        if hit:
            k, b = hit
            raise ValueError("cluster %d, first stream: vertex %d (LOD vertex %d) byte %d after the position "
                             "isn't the source's" % (where[k], k, int(order[k]), b))
    if stream1 is not None and ns:
        if enc["ns"] != ns or dec["ns"] != ns:
            raise ValueError("second stream: %d bytes a vertex, the source has %d" % (dec["ns"], ns))
        s1 = np.frombuffer(bytes(stream1), np.uint8).reshape(-1, ns)
        got = np.frombuffer(b"".join(dec["second"]), np.uint8).reshape(-1, ns)
        hit = first_bad(got, s1[order], ns)
        if hit:
            k, b = hit
            raise ValueError("cluster %d, second stream: vertex %d (LOD vertex %d) byte %d isn't the source's"
                             % (where[k], k, int(order[k]), b))
    skinned = vertex_bone is not None
    vb = np.asarray(vertex_bone, np.int64) if skinned else None
    for i, c in enumerate(dec["clusters"]):
        cu = c["cull"]
        if skinned:
            b = vb[order[c["first_vert"]:c["first_vert"] + c["verts"]]]
            b = b[b >= 0]
            want = int(np.bincount(b).argmax()) if len(b) else 0
            if cu["y"] != want:
                raise ValueError("cluster %d, culling record: bone slot %d, the cluster's vertices are "
                                 "mostly on slot %d" % (i, cu["y"], want))
            if bone_count is not None and not 0 <= cu["y"] < max(1, int(bone_count)):
                raise ValueError("cluster %d, culling record: bone slot %d, the mesh has %d"
                                 % (i, cu["y"], bone_count))
            if cu["z"] != 0 or cu["flags"] != (FLAG_FRUSTUM | FLAG_OCCLUSION):
                raise ValueError("cluster %d, culling record: a skinned cluster's third word or flags are off" % i)
        else:
            if cu["y"] != 0 or cu["flags"] != (FLAG_FRUSTUM | FLAG_OCCLUSION | FLAG_BOX):
                raise ValueError("cluster %d, culling record: a static cluster's second word or flags are off" % i)
