"""anim_io.py - Snowdrop .anim animations onto the add-on's armatures.

The format is Joss's own codec (upstream/formats/snowdrop_anim.py, from his AFOPWithAim add-on):
both containers (the pre-17 "delta" one and the v17+ block stream, single- or multi-block), the
static channels read from the file's own skip bitmap, and the clip's static pose for the bones it
doesn't animate. What it decodes is each bone's LOCAL transform per frame in the .mmb's own frame.

Putting that on an armature is AFOPWithAim's "mmb-bind" method: every bone is driven by its world-
space deformation, (posed world) x (rest world)^-1, worked out from the .mmb's own bind matrices -
so the per-bone roll Blender gives bones when it builds an armature never matters. The one thing
that ties the file's frame to the armature's is measured from the armature itself each time (the
bones' rest heads against the file's), so it holds whatever the importer did (this add-on mirrors
X) and an armature that has been moved, turned or scaled since.

Keys are written straight into the action's curves (one call per channel, not one per key), with
each rotation kept on the same side as the frame before so nothing spins the long way round.

    import_scene.afop_anim    File > Import > AFoP Animation (.anim), onto an armature
    amt.anim_bake_deform      bake the deformation into shape keys (glTF / FBX keep no dual quaternions)
    export_scene.afop_anim    File > Export > AFoP Animation (.anim): the armature's animation as a
                              new clip, in the delta container (upstream/formats/anim_writer.py)
"""
from __future__ import annotations

import math
import os
import re
import sys
import threading

import bpy
import numpy as np
from bpy_extras.io_utils import ExportHelper, ImportHelper

from .upstream.formats import snowdrop_anim as SA
from .upstream.formats import anim_writer as AW
from .upstream.formats import anim_blockwriter as BW
from . import animsys as AS


def _read_bytes(path):
    """A file's bytes (closed straight after)."""
    with open(path, "rb") as fh:
        return fh.read()


class AnimError(Exception):
    """Something the user can act on (the message is shown as it is)."""


def _pkg():
    return sys.modules[__package__]


# ---------------------------------------------------------------------- the clip
def read_clip(path=None, data=None, kinds=None):
    """-> (clip, {bone: {"rot": [(x, y, z, w)...], "trans": [(x, y, z)...]}}, {bone: 4x4 static local},
    note). Raises AnimError when there is nothing to put on an armature. kinds: only these kinds of
    curve decoded (("trans",) for a length check: the rotations are most of the work)."""
    try:
        if data is not None:
            clip = SA.AnimClip(bytes(data))
        else:
            clip = SA.anim_load(path)
    except Exception as e:
        raise AnimError("The .anim couldn't be read: %s" % e) from e
    und = getattr(clip, "undecoded_stream", None)
    if und:
        raise AnimError("This clip's data is laid out in a way the codec doesn't decode yet (%s)" % und)
    delta = bool(getattr(clip, "delta_container", False) or getattr(clip, "legacy_layout", False))
    base, note = {}, ""
    try:
        for name, ch in (SA.clip_static_pose(clip, space="mesh") or {}).items():
            M = np.eye(4)
            if "rot" in ch:
                M[:3, :3] = _quat_mat(ch["rot"])
            if "trans" in ch:
                M[:3, 3] = ch["trans"]
            sc = ch.get("scale")
            if sc is not None and max(abs(float(x) - 1.0) for x in sc) > 1e-4:
                M[:3, :3] = M[:3, :3] @ np.diag(np.asarray(sc, float))   # (a held scale)
            base[name] = M
    except Exception as e:  # noqa: BLE001
        base, note = {}, " (its pose for the bones it doesn't move couldn't be read: %s)" % e
    if getattr(clip, "is_rest_pose", False) or (getattr(clip, "ncurve", 0) == 0 and not delta):
        # Nothing moves -- but the clip may still hold a pose (grip, aim, prop poses): that comes in as
        # one frame. A clip with no stored pose either is a plain rest pose: nothing to put on.
        if not base:
            raise AnimError("This clip moves nothing: it is a rest pose (%d bone%s, %d frame%s)"
                            % (clip.nbones, "" if clip.nbones == 1 else "s", clip.nframes, "" if clip.nframes == 1 else "s"))
        return clip, {}, base, " (a held pose: it moves nothing, so it is one frame)" + note
    statics = None
    if not delta:
        need = SA.n_static_expected(clip)
        if need > 0:
            bmp = SA.skip_omit_set(clip)
            n_flag = sum(1 for v in clip.roti if v < 0x8000) + sum(1 for v in clip.trai if v < 0x8000)
            if bmp is None or n_flag - len(bmp) != clip.ncurve:
                # (rigs that also animate SCALE stream those curves too, so the rot/trans count can't
                # balance; the codec's scale-aware channel order covers them -- hand it over)
                if SA.build_order_bitmap(clip, multiblock_ok=True) is None:
                    raise AnimError("The clip's list of unchanging channels couldn't be read (an unexpected channel count)")
                bmp = None
            statics = bmp
        else:
            statics = set()
    try:
        anim = SA.anim_decode(clip, static_rotations=statics, space="mesh", kinds=kinds)
    except Exception as e:
        raise AnimError("The clip couldn't be decoded: %s" % e) from e
    return clip, anim, base, note


def _quat_mat(q):
    x, y, z, w = (float(c) for c in q)
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    x, y, z, w = x / n, y / n, z / n, w / n
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def _mat_quat(R):
    """3x3 -> (w, x, y, z) (Blender's order), from the nearest pure turn."""
    U, _s, Vt = np.linalg.svd(np.asarray(R, np.float64))
    R = U @ Vt
    if np.linalg.det(R) < 0:
        U[:, -1] = -U[:, -1]
        R = U @ Vt
    t = R[0, 0] + R[1, 1] + R[2, 2]
    if t > 0:
        s = math.sqrt(t + 1.0) * 2
        return (0.25 * s, (R[2, 1] - R[1, 2]) / s, (R[0, 2] - R[2, 0]) / s, (R[1, 0] - R[0, 1]) / s)
    i = int(np.argmax([R[0, 0], R[1, 1], R[2, 2]]))
    if i == 0:
        s = math.sqrt(1 + R[0, 0] - R[1, 1] - R[2, 2]) * 2
        return ((R[2, 1] - R[1, 2]) / s, 0.25 * s, (R[0, 1] + R[1, 0]) / s, (R[0, 2] + R[2, 0]) / s)
    if i == 1:
        s = math.sqrt(1 - R[0, 0] + R[1, 1] - R[2, 2]) * 2
        return ((R[0, 2] - R[2, 0]) / s, (R[0, 1] + R[1, 0]) / s, 0.25 * s, (R[1, 2] + R[2, 1]) / s)
    s = math.sqrt(1 - R[0, 0] - R[1, 1] + R[2, 2]) * 2
    return ((R[1, 0] - R[0, 1]) / s, (R[0, 2] + R[2, 0]) / s, (R[1, 2] + R[2, 1]) / s, 0.25 * s)


# ---------------------------------------------------------------------- the skeleton
def file_skeleton(arm):
    """The .mmb skeleton the armature was built from: (names, local 4x4s as the file has them,
    parent indexes). The model loaded in the add-on when it is this armature's; else the model file the
    armature was built from (kept on it at import), else the model of the armature's name in the game
    folder or the game (a scene saved and opened again, or another model loaded since); else None."""
    # the file kept on the armature comes first when it isn't the add-on's current model: two models
    # can share every bone name with other proportions (the male and female bodies), and the loaded
    # one would pass for this armature's
    kept = arm.get("amt_mmb") if hasattr(arm, "get") else None
    if kept:
        kp = bpy.path.abspath(str(kept))
        try:
            cur = bpy.path.abspath(bpy.context.scene.SWOMT.AssetPath)
        except Exception:                      # noqa: BLE001
            cur = ""
        if os.path.isfile(kp) and os.path.normcase(os.path.abspath(kp)) != os.path.normcase(os.path.abspath(cur or "")):
            sk = _skeleton_of(_parsed(kp), arm)
            if sk is not None:
                # (unless the loaded model has more of the armature's bones: this model exported
                # since under a new name, with bones added)
                have = {b.name for b in arm.data.bones}
                other = _skeleton_of(getattr(_pkg(), "asset", None), arm)
                if other is None or len(have & set(other[0])) <= len(have & set(sk[0])):
                    return sk
    a = getattr(_pkg(), "asset", None)
    sk = _skeleton_of(a, arm)
    if sk is not None:
        return sk
    for path in _model_files_for(arm):
        sk = _skeleton_of(_parsed(path), arm)
        if sk is not None:
            return sk
    return None


def _skeleton_of(a, arm):
    bones = getattr(a, "bones", None)
    if not bones:
        return None
    names = [b.name for b in bones]
    have = {b.name for b in arm.data.bones}
    if not have or len(have & set(names)) < 0.9 * len(have):
        return None
    mats = [np.array(b.matrix, np.float64) for b in bones]
    pars = [-1 if b.parent_index in (65535, -1) else int(b.parent_index) for b in bones]
    return names, mats, pars


_PARSED = {}


def _parsed(path):
    """A model file parsed (bones only are used), kept while the file is unchanged."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (os.path.normcase(os.path.abspath(path)), st.st_mtime_ns, st.st_size)
    if key not in _PARSED:
        try:
            from . import scene_sync as _ss
            with open(path, "rb") as fh:
                _PARSED[key] = _ss.parse_bytes(fh.read())
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {e}")
            _PARSED[key] = None
        while len(_PARSED) > 8:
            _PARSED.pop(next(iter(_PARSED)))
    return _PARSED[key]


def _model_files_for(arm):
    """Model files the armature could have been built from, best first: the one kept on it at import,
    the add-on's current model file, then <armature name>.mmb in the game folder or pulled from the game."""
    out = []
    kept = arm.get("amt_mmb") if hasattr(arm, "get") else None
    if kept:
        out.append(bpy.path.abspath(str(kept)))
    try:
        cur = bpy.path.abspath(bpy.context.scene.SWOMT.AssetPath)
        if cur:
            out.append(cur)
    except Exception:                          # noqa: BLE001
        pass
    stem = re.sub(r"\.\d{3}$", "", arm.name)     # (Blender's .001 on a second copy)
    try:
        from . import game_pull as GP
        if GP.ready():
            hits = [h for h in GP.search(stem + ".mmb", ext=".mmb", limit=20)
                    if os.path.basename(str(h[0] if isinstance(h, (tuple, list)) else h)).lower() == stem.lower() + ".mmb"]
            root = GP.out_root_for()
            for h in hits[:2]:
                rel = str(h[0] if isinstance(h, (tuple, list)) else h)
                p = GP.pull(rel, root) if root else None     # (the game folder's copy if it has one)
                if p and os.path.isfile(str(p)):
                    out.append(str(p))
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")
    seen, res = set(), []
    for p in out:
        k = os.path.normcase(os.path.abspath(p))
        if k not in seen and os.path.isfile(p):
            seen.add(k)
            res.append(p)
    return res


def file_worlds(mats, pars):
    out = [None] * len(mats)
    for i, m in enumerate(mats):
        p = pars[i]
        out[i] = m if p < 0 or p >= i else out[p] @ m
        if out[i] is None:                           # (a parent listed after its child: rare)
            out[i] = m
    return out


def fit_frame(arm, names, fw):
    """The 4x4 that takes the file's frame to the armature's own (measured: the bones' rest heads
    against the file's). Raises AnimError when the two don't match."""
    rows, want = [], []
    bones = arm.data.bones
    for n, W in zip(names, fw):
        b = bones.get(n)
        if b is not None:
            rows.append([*W[:3, 3], 1.0])
            want.append(tuple(b.head_local))
    if len(rows) < 4:
        raise AnimError("The armature and the model share too few bones to line the animation up")
    X, Y = np.array(rows), np.array(want)
    sol, *_ = np.linalg.lstsq(X, Y, rcond=None)
    C = np.eye(4)
    C[:3, :3] = sol[:3].T
    C[:3, 3] = sol[3]
    err = float(np.abs(X @ sol - Y).max())
    size = float(np.ptp(Y, 0).max()) or 1.0
    s = abs(np.linalg.det(C[:3, :3])) ** (1 / 3)
    if err > 1e-3 * size + 1e-4 or not (0.01 < s < 100):
        raise AnimError("The armature's rest pose isn't the model's (its bones were moved since import?): "
                        "re-import the model, then the animation")
    return C


# ---------------------------------------------------------------------- helper bones
# The game's rigs carry helper bones its clips never hold: bend and twist bones that spread a joint's
# turn over the skin around it (a banshee's feet, a Na'vi's thighs, shoulders, forearms and shins),
# drivers and muscle "expand" bones. The game moves them from the bones they belong to while it plays a
# clip; left where the skeleton puts them they stay behind when a joint turns, and the skin they hold
# tears. They are found by the skeleton's shape, never by their names (rigs name them every which way):
#   * a bone the clip lacks, with no clip bone below it, that carries skin (itself or below);
#   * lying ON a clip bone T (its head on the line from T's head to T's child, within 8% of its length)
#     and turned as T is (within 15 degrees, or mirrored) - helpers are made as copies of their bone:
#       - hanging from somewhere above T  -> it follows T: at T's joint a "bend" (T's swing, none of
#         its twist), further along a "twist" (T's twist in proportion to its place along T);
#       - hanging from T itself, along it -> "twistonly": the twist of T's child in proportion to its
#         place along T (a forearm's twist bones from the hand);
#   * hanging from a helper: only on that helper's bone (twist bones under a bend), else moves with it;
#   * off every line (drivers, expand bones) -> stays with its parent.
# The shares are the game's: its own recordings of the rig (clips recorded in the running game, which
# key these bones) give each twist bone's share of the twist as its place along the bone, the bend
# bones none of it, the drivers none.


def runtime_bones(clip_names, rig_bones, skinned=None):
    """The game's run-time skeleton for this rig, when its clips show it, else None. The game's own
    recordings of a rig (clips recorded in the running game) hold every bone the game moves - the
    helper bones too - and nothing it doesn't: a bone none of the rig's clips holds is not moved by
    the game's animation (it rides on its parent). rig_bones: every bone the rig's clips hold
    (game_pull.rig_bones_for_skeleton). Known only when they hold skinned bones beyond the clip's."""
    extra = set(rig_bones or ()) - set(clip_names)
    if skinned is not None:
        extra &= set(skinned)
    return set(rig_bones) if len(extra) >= 2 else None


def helper_bones(names, pars, clip_names, fw_rest=None, skinned=None, runtime=None):
    """{index: (source index, kind, twist share, axis bone)} for the skeleton's helper bones the clip
    doesn't hold, found by the skeleton's shape (see above). fw_rest: the bones' rest world matrices
    (required: without them nothing is found). skinned: names of bones that carry skin (None: all).
    runtime: the game's run-time skeleton when known (runtime_bones): only its bones can be helpers."""
    if fw_rest is None:
        return {}
    n = len(names)
    have = set(clip_names)
    if runtime:
        skinned = set(runtime) & (set(skinned) if skinned is not None else set(names))
    inclip = [x in have for x in names]
    kids = {}
    for i, p in enumerate(pars):
        if 0 <= p < n and p != i:
            kids.setdefault(p, []).append(i)
    clip_below = [False] * n
    skin_below = [skinned is None or names[i] in skinned for i in range(n)]
    for i in range(n - 1, -1, -1):
        p = pars[i]
        if 0 <= p < n and p != i:
            if inclip[i] or clip_below[i]:
                clip_below[p] = True
            if skin_below[i]:
                skin_below[p] = True

    def ancestors(i):
        out, p, guard = [], pars[i], 0
        while 0 <= p < n and guard < n:
            out.append(p)
            p = pars[p] if pars[p] != p else -1
            guard += 1
        return out
    head = [np.asarray(m)[:3, 3] for m in fw_rest]
    anc_sets = {t: set(ancestors(t)) for t in range(n) if inclip[t]}
    clip_anc = [-1] * n                        # (each bone's nearest ancestor the clip holds)
    for i in range(n):
        q = pars[i]
        while 0 <= q < n and not inclip[q] and q != pars[q]:
            q = pars[q]
        clip_anc[i] = q if 0 <= q < n and inclip[q] else -1
    segs = []
    for t in range(n):
        if not inclip[t]:
            continue
        for c in kids.get(t, ()):
            if inclip[c]:
                d = head[c] - head[t]
                L = float(np.linalg.norm(d))
                if L > 1e-4:
                    segs.append((t, c, d / L, L))

    def turn(a, b):
        R = np.asarray(fw_rest[a])[:3, :3].T @ np.asarray(fw_rest[b])[:3, :3]
        return math.degrees(math.acos(max(-1.0, min(1.0, (float(np.trace(R)) - 1) / 2))))
    found, out = {}, {}
    for i in range(n):
        if inclip[i] or clip_below[i] or not skin_below[i]:
            continue
        p = pars[i]
        A = set(ancestors(i))
        best = None
        for t, c, u, L in segs:
            if p in found and t != found[p][3]:
                continue                       # (under a helper: only that helper's bone)
            if t not in A and clip_anc[i] not in anc_sets[t]:
                continue                       # (a bone it hangs beside: one below its own clip bone)
            al = turn(i, t)
            if 15.0 < al < 165.0:
                continue                       # (a helper is turned as its bone is, or mirrored)
            v = head[i] - head[t]
            s_ = float(v @ u)
            perp = float(np.linalg.norm(v - s_ * u))
            tt = s_ / L
            if -0.02 <= tt <= 1.02 and perp <= max(0.08 * L, 0.005):
                # (when several clip bones meet at a point: the one turned like the helper)
                score = perp / L + min(al, 180.0 - al) / 360.0
                if best is None or score < best[0]:
                    best = (score, t, c, tt)
        if best is not None:
            _sc, t, c, tt = best
            if t in A:
                if tt <= 0.02:
                    continue                   # (on its own bone's joint: rigid with it is right)
                if tt >= 0.98 and c not in A and turn(i, c) < turn(i, t):   # (at the child's joint, turned as the child: its bend)
                    found[i] = (c, "bend", 0.5, c)
                else:
                    found[i] = (c, "twistonly", tt, t)
            else:
                found[i] = (t, "bend" if tt <= 0.02 else "twist", tt, t)
            continue
        # (off every line - driver and "expand" bones: they stay with their parent. The game's own
        # recordings have them there: 0.2 degrees from it on the banshee.)
    # shares: a twist bone takes the twist in proportion to where it sits along its bone - what the
    # game's recordings show (a Na'vi forearm's five at 0.2..1.0 of the way to the hand take 0.20,
    # 0.39, 0.59, 0.80, 1.00 of its twist; the thigh's at 0.25/0.5/0.75 take 0.26/0.53/0.83); a bend
    # bone takes its bone's swing and none of its twist (the recordings: 0.00)
    for i, (t, kind, tt, ax) in found.items():
        if kind in ("twist", "twistonly"):
            out[i] = (t, kind, max(0.0, min(1.0, float(tt))), ax)
        else:
            out[i] = (t, "bend", 0.0, ax)
    return out


def _twist_axis(t, names, pars, fw_rest, helpers):
    """The target bone's length direction (to its first child that isn't a helper), in the world."""
    head = fw_rest[t][:3, 3]
    for j in range(t + 1, len(names)):
        if pars[j] == t and j not in helpers:
            d = fw_rest[j][:3, 3] - head
            n = float(np.linalg.norm(d))
            if n > 1e-6:
                return d / n
    a = fw_rest[t][:3, 0]
    return a / (np.linalg.norm(a) or 1.0)


def _quat_of(R):
    w, x, y, z = _mat_quat(R)
    return np.array([w, x, y, z])


def _quat_to_m(q):
    w, x, y, z = q
    return _quat_mat((x, y, z, w))


def _slerp(a, b, t):
    if float(a @ b) < 0:
        b = -b
    d = min(1.0, float(a @ b))
    if d > 0.9995:
        q = a + t * (b - a)
        return q / np.linalg.norm(q)
    th = math.acos(d)
    return (math.sin((1 - t) * th) * a + math.sin(t * th) * b) / math.sin(th)


def pose_helpers(fw, fw_rest, pars, helpers, axes, inv_rest=None):
    """Moves the helper bones in `fw` (world matrices for one frame, the clip's bones already
    placed) from their targets: a bend bone takes its target's swing and half its twist, twist bones
    a share of the twist by where they sit along it, drivers and expand bones a quarter of the way
    from their parent to their target. Their children follow. (The shares were chosen by how little
    they stretch the banshee's skin over its clips: the game's own values aren't in its files.)"""
    for i in sorted(helpers):
        t, kind, share, ax = helpers[i]
        p = pars[i]
        Dt = fw[t] @ (inv_rest[t] if inv_rest is not None else np.linalg.inv(fw_rest[t]))
        Dp = (fw[p] @ (inv_rest[p] if inv_rest is not None else np.linalg.inv(fw_rest[p]))) if p >= 0 else np.eye(4)
        Rp, Rt = Dp[:3, :3], Dt[:3, :3]
        head = fw_rest[i][:3, 3]
        if isinstance(share, tuple):
            w_ = share[1]
            q = _slerp(_quat_of(Rp), _quat_of(Rt), w_)
            R = _quat_to_m(q)
            pos = (1 - w_) * (Dp @ np.append(head, 1))[:3] + w_ * (Dt @ np.append(head, 1))[:3]
        else:
            rel = _quat_of(Rp.T @ Rt)                      # (the target's turn, past the helper's parent)
            a = axes[ax]
            proj = float(rel[1:] @ a)
            tw = np.array([rel[0], *(proj * a)])
            nt = float(np.linalg.norm(tw))
            tw = tw / nt if nt > 1e-9 else np.array([1.0, 0, 0, 0])
            sw = _quat_mul(rel, _quat_conj(tw))               # rel = swing * twist
            part = _slerp(np.array([1.0, 0, 0, 0]), tw, share)
            if kind == "twistonly":                   # (only the twist: the bone stays on its parent)
                R = Rp @ _quat_to_m(part)
                pos = (Dp @ np.append(head, 1))[:3]
            else:
                R = Rp @ _quat_to_m(_quat_mul(sw, part))
                pos = (Dt @ np.append(head, 1))[:3]
        M = np.eye(4)
        M[:3, :3] = R @ fw_rest[i][:3, :3]
        M[:3, 3] = pos
        fw[i] = M
    return fw


def _quat_mul(a, b):
    w1, x1, y1, z1 = a
    w2, x2, y2, z2 = b
    return np.array([w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2, w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
                     w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2, w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2])


def _quat_conj(q):
    return np.array([q[0], -q[1], -q[2], -q[3]])


# ---------------------------------------------------------------------- binding
# ---------------------------------------------------------------------- does a clip fit a skeleton?
# Creatures share bone names (C_spine_01, L_F_upperLeg...), so names alone put one creature's clips on
# another. A clip carries each bone's offset from its parent; made for this skeleton, those are this
# skeleton's own bone lengths. Over the game's clips: 76-98% of the shared bones within 2% on clips
# made for the model, 0-2% on clips made for another creature.
FIT_TOL = 0.02
FIT_MIN = 0.5


def _with_trans(m, bind_local):
    out = np.array(m, float)
    out[:3, 3] = np.asarray(bind_local)[:3, 3]
    return out


def clip_lengths(clip, anim, base):
    """{bone: length of its offset from its parent} as the clip has it (its first frame)."""
    out = {}
    for n in getattr(clip, "names", None) or list(set(anim) | set(base)):
        a = anim.get(n) or {}
        if "trans" in a and len(a["trans"]):
            out[n] = float(np.linalg.norm(np.asarray(a["trans"][0], float)))
        elif n in base:
            out[n] = float(np.linalg.norm(np.asarray(base[n])[:3, 3]))
    return out


def skeleton_lengths(names, mats):
    return {n: float(np.linalg.norm(np.asarray(m)[:3, 3])) for n, m in zip(names, mats)}


def clip_fit(model_lengths, lengths):
    """(share of the shared bones whose length matches within 2%, how many were compared). Bones
    shorter than 1 cm (at their parent's joint) say nothing and aren't compared."""
    ok = tot = 0
    for n, lc in lengths.items():
        lm = model_lengths.get(n)
        if lm is None or lm < 0.01:
            continue
        tot += 1
        if abs(lc - lm) <= FIT_TOL * lm:
            ok += 1
    return (ok / tot if tot else 1.0), tot


def fits(model_lengths, lengths):
    f, n = clip_fit(model_lengths, lengths)
    return n < 8 or f >= FIT_MIN


_fit_cache = {}
_FIT_DISK = {"data": None, "dirty": False}
_FIT_LOCK = threading.RLock()                 # (the fits are worked out in the background search too)


def _fit_path():
    try:
        from . import game_pull as GP
        base = GP.INDEX_DIR[0] or os.path.expanduser("~")
    except Exception:                          # noqa: BLE001
        base = os.path.expanduser("~")
    return os.path.join(base, "afop_mesh_tool_clip_fits.json")


_GAME_VER = {"at": 0.0, "v": ""}


def _game_version():
    """A short tag for the game's file list as built (changes when it's rebuilt after an update)."""
    import time as _t
    if _t.time() - _GAME_VER["at"] > 30:
        v = ""
        try:
            from . import game_pull as GP
            import hashlib
            st = GP._list_stamp()
            v = hashlib.blake2b(st.encode(), digest_size=6).hexdigest() if st else ""
        except Exception:                      # noqa: BLE001
            v = ""
        _GAME_VER.update(at=_t.time(), v=v)
    return _GAME_VER["v"]


def _fit_disk():
    with _FIT_LOCK:
        return _fit_disk_locked()


def _fit_disk_locked():
    if _FIT_DISK["data"] is None:
        import json
        try:
            with open(_fit_path(), encoding="utf-8") as fh:
                _FIT_DISK["data"] = json.load(fh) or {}
        except (OSError, ValueError):
            _FIT_DISK["data"] = {}
    return _FIT_DISK["data"]


def _save_fits():
    with _FIT_LOCK:
        _save_fits_locked()


def _save_fits_locked():
    if not _FIT_DISK["dirty"]:
        return
    import json
    try:
        os.makedirs(os.path.dirname(_fit_path()), exist_ok=True)
        tmp = _fit_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(dict(_FIT_DISK["data"] or {}), fh)
        os.replace(tmp, _fit_path())
        _FIT_DISK["dirty"] = False
    except OSError:
        pass


def _quat_mats(Q):
    """_quat_mat for every row of `Q` (n, 4: x y z w) at once -> (n, 3, 3), the same arithmetic."""
    Q = np.asarray(Q, np.float64).reshape(-1, 4)
    x, y, z, w = Q[:, 0], Q[:, 1], Q[:, 2], Q[:, 3]
    n = np.sqrt(x * x + y * y + z * z + w * w)
    n = np.where(n == 0, 1.0, n)
    x, y, z, w = x / n, y / n, z / n, w / n
    R = np.empty((len(Q), 3, 3))
    R[:, 0, 0] = 1 - 2 * (y * y + z * z)
    R[:, 0, 1] = 2 * (x * y - z * w)
    R[:, 0, 2] = 2 * (x * z + y * w)
    R[:, 1, 0] = 2 * (x * y + z * w)
    R[:, 1, 1] = 1 - 2 * (x * x + z * z)
    R[:, 1, 2] = 2 * (y * z - x * w)
    R[:, 2, 0] = 2 * (x * z - y * w)
    R[:, 2, 1] = 2 * (y * z + x * w)
    R[:, 2, 2] = 1 - 2 * (x * x + y * y)
    return R


def _diags(S):
    """(n, 3) -> (n, 3, 3) diagonal matrices."""
    D = np.zeros((len(S), 3, 3))
    D[:, 0, 0], D[:, 1, 1], D[:, 2, 2] = S[:, 0], S[:, 1], S[:, 2]
    return D


def _mat_quats(Rs):
    """_mat_quat for every matrix of `Rs` (n, 3, 3) at once -> (n, 4: w x y z): the same arithmetic,
    and the same choice of formula for each."""
    Rs = np.asarray(Rs, np.float64)
    out = np.empty((len(Rs), 4))
    if not len(Rs):
        return out
    U, _s, Vt = np.linalg.svd(Rs)
    R = U @ Vt
    neg = np.linalg.det(R) < 0
    if neg.any():
        U = U.copy()
        U[neg, :, -1] = -U[neg, :, -1]
        R[neg] = U[neg] @ Vt[neg]
    r00, r11, r22 = R[:, 0, 0], R[:, 1, 1], R[:, 2, 2]
    t = r00 + r11 + r22
    big = np.argmax(np.stack([r00, r11, r22], 1), axis=1)
    pos = t > 0
    m = pos
    Rm = R[m]
    s = np.sqrt(t[m] + 1.0) * 2
    out[m] = np.stack([0.25 * s, (Rm[:, 2, 1] - Rm[:, 1, 2]) / s, (Rm[:, 0, 2] - Rm[:, 2, 0]) / s,
                       (Rm[:, 1, 0] - Rm[:, 0, 1]) / s], 1)
    m = ~pos & (big == 0)
    Rm = R[m]
    s = np.sqrt(1 + Rm[:, 0, 0] - Rm[:, 1, 1] - Rm[:, 2, 2]) * 2
    out[m] = np.stack([(Rm[:, 2, 1] - Rm[:, 1, 2]) / s, 0.25 * s, (Rm[:, 0, 1] + Rm[:, 1, 0]) / s,
                       (Rm[:, 0, 2] + Rm[:, 2, 0]) / s], 1)
    m = ~pos & (big == 1)
    Rm = R[m]
    s = np.sqrt(1 - Rm[:, 0, 0] + Rm[:, 1, 1] - Rm[:, 2, 2]) * 2
    out[m] = np.stack([(Rm[:, 0, 2] - Rm[:, 2, 0]) / s, (Rm[:, 0, 1] + Rm[:, 1, 0]) / s, 0.25 * s,
                       (Rm[:, 1, 2] + Rm[:, 2, 1]) / s], 1)
    m = ~pos & (big == 2)
    Rm = R[m]
    s = np.sqrt(1 - Rm[:, 0, 0] - Rm[:, 1, 1] + Rm[:, 2, 2]) * 2
    out[m] = np.stack([(Rm[:, 1, 0] - Rm[:, 0, 1]) / s, (Rm[:, 0, 2] + Rm[:, 2, 0]) / s,
                       (Rm[:, 1, 2] + Rm[:, 2, 1]) / s, 0.25 * s], 1)
    return out


def _played_use(context, path, game_name, as_played, systems, way=None):
    """How the model's animation systems play this clip, when it is to be imported that way:
    -> (use or None, note). way: one of the clip's different ways (its index in AS.distinct_uses), -1 as
    stored, None the panel's choice (the one way the game plays it, if it plays it only one way)."""
    try:
        from . import mgraph as MG
        key = game_name or (MG.game_path(path) if path else None)
    except Exception:                          # noqa: BLE001
        key = game_name
    if not key or not systems:
        return None, ""
    uses = AS.uses_for(systems, key)
    if not uses:
        return None, ""
    if way is not None:
        if way < 0:
            return None, ""
        ways = AS.distinct_uses(uses)
        if way >= len(ways):
            return None, ""
        u, words = ways[way]
        return (u if words != "as it is" else None), " (played as the game does: %s)" % words
    if as_played is None:
        as_played = bool(getattr(context.scene, "amt_anim_as_played", True))
    one = AS.one_use(uses)
    if one is None:
        ways = sorted({AS.describe(u) or "as it is" for u in uses})
        return None, " (the game plays it %d ways - %s - so it is imported as stored)" % (len(ways), "; ".join(ways)[:160])
    how = AS.describe(dict(one, own_length=False))
    if not how:
        return None, ""
    if not as_played:
        return None, " (the game plays it %s; imported as stored)" % how
    return one, " (as the game plays it: %s)" % how


def mirror_pairs_by_shape(names, pars, fw_rest, tol=None):
    """Each bone's mirror bone, from the rest skeleton's own shape (no names): the plane the skeleton is
    symmetric across (of the three axes, the one whose reflection lands the joints back on joints), then,
    parents first, each bone paired with the child of its parent's mirror whose rest position is its
    reflection. A bone with no such bone mirrors onto itself. -> ({index: index}, axis, centre)."""
    P = np.array([W[:3, 3] for W in fw_rest], np.float64)
    n = len(P)
    if n < 2:
        return {}, None, None
    span = float(np.ptp(P, axis=0).max()) or 1.0
    tol = tol if tol is not None else max(0.002, 0.005 * span)
    best = None
    for ax in range(3):
        c = float(np.median(P[:, ax]))
        R = P.copy()
        R[:, ax] = 2 * c - R[:, ax]
        d = np.sqrt(((R[:, None, :] - P[None, :, :]) ** 2).sum(-1)).min(axis=1)
        score = float(np.median(d)) + float(np.mean(d < tol) < 0.5)
        lateral = float(np.ptp(P[:, ax]))          # (a plane every joint sits on says nothing)
        if lateral < 1e-6:
            continue
        if best is None or score < best[0]:
            best = (score, ax, c)
    if best is None:
        return {}, None, None
    _s, ax, c = best
    R = P.copy()
    R[:, ax] = 2 * c - R[:, ax]
    kids = {}
    for i, p in enumerate(pars):
        kids.setdefault(p if 0 <= p < n else -1, []).append(i)
    # (each bone's whole branch: how many bones and where they sit on average - tells apart bones that
    # share a joint, an ankle and the driver bone on it)
    cnt = np.ones(n)
    tot = P.copy()
    for i in range(n - 1, -1, -1):
        p = pars[i]
        if 0 <= p < i:
            cnt[p] += cnt[i]
            tot[p] += tot[i]
    Q = tot / cnt[:, None]
    RQ = Q.copy()
    RQ[:, ax] = 2 * c - RQ[:, ax]
    mp = {}
    for i in range(n):                             # (parents come before their children)
        p = pars[i] if 0 <= pars[i] < n else -1
        cands = kids.get(mp.get(p, p) if p >= 0 else -1, [])
        if not cands:
            mp[i] = i
            continue
        d = np.linalg.norm(P[cands] - R[i], axis=1)
        cost = d + np.linalg.norm(Q[cands] - RQ[i], axis=1) + tol * (cnt[cands] != cnt[i])
        k = int(np.argmin(np.where(d <= tol, cost, np.inf)))
        mp[i] = cands[k] if float(d[k]) <= tol else i
    # (a branch whose first bone is a little off its twin at rest - an antenna's root - still pairs below
    # it: an unpaired bone takes the bone anywhere at its reflection with a branch of the same size)
    for i in range(n):
        if mp[i] != i or abs(float(P[i, ax] - c)) <= tol:
            continue
        d = np.linalg.norm(P - R[i], axis=1) + np.linalg.norm(Q - RQ[i], axis=1)
        d[cnt != cnt[i]] = np.inf
        d[i] = np.inf
        j = int(np.argmin(d))
        if float(np.linalg.norm(P[j] - R[i])) <= tol and mp[j] == j:
            dj = np.linalg.norm(P - R[j], axis=1) + np.linalg.norm(Q - RQ[j], axis=1)
            dj[cnt != cnt[j]] = np.inf
            dj[j] = np.inf
            if int(np.argmin(dj)) == i:
                mp[i], mp[j] = j, i
    for i, j in list(mp.items()):                  # (only pairs that agree both ways)
        if mp.get(j) != i:
            mp[i] = i
    return {i: j for i, j in mp.items() if j != i}, ax, c


def _mirror_plane(systems, names, fw_rest, pars=None):
    """The model's mirror (a 4x4 reflection, its own inverse) and bone map: the animation systems'
    mirror tables where they pair bones, else the skeleton's own symmetry (mirror_pairs_by_shape). The
    plane is the one the pairs sit across at rest. None when nothing pairs."""
    n2i = {n: i for i, n in enumerate(names)}
    mp = {}
    if pars is not None:
        mp, _ax, _c = mirror_pairs_by_shape(names, pars, fw_rest)
    for _p, s in systems:
        for a, b in s.mirror.items():
            if a in n2i and b in n2i:
                mp[n2i[a]] = n2i[b]
    pairs = [(a, b) for a, b in mp.items() if a < b]
    if not pairs:
        return None, {}
    vs = [fw_rest[a][:3, 3] - fw_rest[b][:3, 3] for a, b in pairs]
    ref = max(vs, key=lambda v: float(np.linalg.norm(v)))
    acc = sum((v if float(v @ ref) >= 0 else -v) for v in vs)
    nrm = float(np.linalg.norm(acc))
    if nrm < 1e-9:
        return None, {}
    nv = acc / nrm
    c = np.mean([0.5 * (fw_rest[a][:3, 3] + fw_rest[b][:3, 3]) for a, b in pairs], axis=0)
    S = np.eye(4)
    S[:3, :3] -= 2.0 * np.outer(nv, nv)
    S[:3, 3] = 2.0 * float(c @ nv) * nv
    return S, mp


def bind(context, arm, path=None, data=None, start=None, set_range=True, match_fps=True, name=None,
         game_name=None, as_played=None, systems=None, way=None):
    """Decode a clip and key it onto `arm`. -> status line. Raises AnimError.
    game_name: the clip's game path (for one read from the game). The model's animation systems
    (`systems`, else read from its graph objects) say how the game plays the clip - as a pose, only
    part of it, backwards, mirrored - which is how it is keyed unless as_played is False (None: the
    panel's setting); and which bones they set by copying another bone (posed so here too)."""
    clip, anim, base, note = read_clip(path, data)
    if systems is None:
        systems = AS.model_systems(context)
    use, play_note = _played_use(context, path, game_name, as_played, systems, way)
    sk = file_skeleton(arm)
    if sk is None:
        raise AnimError("Import the model this animation is for first (its skeleton is read from the .mmb): "
                        "the armature '%s' isn't the model loaded in the add-on" % arm.name)
    names, mats, pars = sk
    pbones = arm.pose.bones
    held = not anim                                   # (a held pose: one frame from the stored pose)
    moving = anim or base
    have = [n for n in moving if n in pbones and n in names]
    if len(have) < max(1, (len(moving) + 1) // 2):   # (a few shared names - Marker, Root... - don't make it the same rig)
        raise AnimError("Only %d of the clip's %d %s bones %s in '%s' (it %s %s...): it is for another skeleton"
                        % (len(have), len(moving), "posed" if held else "moving", "is" if len(have) == 1 else "are",
                           arm.name, "poses" if held else "moves", ", ".join([n for n in moving if n not in pbones][:3])))
    # (checked first: a model the clip isn't for - a static prop's placeholder bones - is said to be
    # another skeleton, not a moved rest pose)
    fw_rest = file_worlds(mats, pars)
    C = fit_frame(arm, names, fw_rest)
    Ci = np.linalg.inv(C)
    nf = 1 if held else int(clip.nframes)
    if use is not None and not held:            # (the frames the game plays, in its order)
        idx = AS.frames_played(nf, use)
        if idx and idx != list(range(nf)):
            anim = {n: {k: ([v[i] for i in idx] if isinstance(v, (list, tuple)) and len(v) >= nf else v)
                        for k, v in ch.items()} for n, ch in anim.items()}
            nf = len(idx)
    note = play_note + note
    n2i = {n: i for i, n in enumerate(names)}
    fit, n_fit = clip_fit(skeleton_lengths(names, mats), clip_lengths(clip, anim, base))
    other_proportions = n_fit >= 8 and fit < FIT_MIN
    if other_proportions:
        # Made for a skeleton of other proportions (another creature with the same bone names): its
        # turns are played, with this model's own bone lengths - its offsets would pull the mesh
        # apart. The top bone keeps its movement (where the creature goes).
        top = {n for n in anim if n in n2i and (pars[n2i[n]] < 0 or names[pars[n2i[n]]] not in anim)}
        anim = {n: ({k: v for k, v in ch.items() if k != "trans"} if n not in top else ch) for n, ch in anim.items()}
        base = {n: (_with_trans(m, mats[n2i[n]]) if n in n2i else m) for n, m in base.items()}
        note += (" (made for another creature: only %d%% of its bones' lengths match this model's, so it can't "
                 "look right on it; it plays with this model's own bone lengths)" % round(100 * fit))
    inv_rest = [np.linalg.inv(W) for W in fw_rest]
    driven = [n for n in names if n in pbones and (n in anim or n in base)]
    # each bone's local per frame, in the file's frame (animated, else the clip's static pose, else the bind)
    loc_static = [base.get(n, mats[i]) for i, n in enumerate(names)]
    rest_local = {b.name: np.array(b.matrix_local) for b in arm.data.bones}
    cnames = getattr(clip, "names", None) or list(set(anim) | set(base))
    skin = skinned_bones(arm)
    try:                                       # (the rig's clips, when the game's files have been read)
        from . import game_pull as _GP
        rig_all = _GP.rig_bones_for_skeleton(set(names))
    except Exception:                          # noqa: BLE001
        rig_all = set()
    helpers = helper_bones(names, pars, cnames, fw_rest, skin, runtime_bones(cnames, rig_all, skin))
    # bones the animation system sets by copying another's local turn / offset: posed that way (the
    # game's own rule), not as helpers
    copies = {}
    for _p, s_ in systems:
        for dst, src, kind in s_.copies:
            if dst in n2i and src in n2i and dst not in anim:
                copies.setdefault(n2i[dst], []).append((n2i[src], kind))
    for i in copies:
        helpers.pop(i, None)
    axes = {ax: _twist_axis(ax, names, pars, fw_rest, helpers) for _t, _k, _s, ax in helpers.values()}
    helper_under = [False] * len(names)
    for i, p in enumerate(pars):
        helper_under[i] = 0 <= p < i and (p in helpers or helper_under[p])
    driven = driven + [names[i] for i in sorted(helpers) if names[i] in pbones and names[i] not in driven]
    driven = driven + [names[i] for i in sorted(copies) if names[i] in pbones and names[i] not in driven]
    held_scale = [None] * len(names)                   # (the clip's held scale, per bone, where it isn't 1)
    for i, n in enumerate(names):
        if n in base:
            hs = np.linalg.norm(np.asarray(base[n])[:3, :3], axis=0)
            if float(np.abs(hs - 1.0).max()) > 1e-4:
                held_scale[i] = hs
    # Every frame of a bone at once (and a frame's bones in order, parents first): the same sums as
    # one frame at a time, without paying for thousands of tiny steps - a long clip on a big rig
    # took tens of seconds of them.
    nb = len(names)
    FW = np.empty((nf, nb, 4, 4))
    _locals = {}

    def local_of(i):
        """Bone i's local transform on every frame (nf, 4, 4), or one 4x4 when it doesn't move."""
        if i in _locals:
            return _locals[i]
        n = names[i]
        ch = anim.get(n)
        if not ch:
            _locals[i] = np.asarray(loc_static[i], np.float64)
            return _locals[i]
        L = np.repeat(np.asarray(loc_static[i], np.float64)[None], nf, axis=0)
        if "rot" in ch:
            L[:, :3, :3] = _quat_mats(np.asarray(ch["rot"][:nf], np.float64))
        elif n not in base:
            L[:, :3, :3] = mats[i][:3, :3]
        if "trans" in ch:
            L[:, :3, 3] = np.asarray(ch["trans"][:nf], np.float64).reshape(nf, 3)
        elif n not in base:
            L[:, :3, 3] = mats[i][:3, 3]
        if "scale" in ch:                          # (scale, along the bone's own axes)
            L[:, :3, :3] = L[:, :3, :3] @ _diags(np.asarray(ch["scale"][:nf], np.float64).reshape(nf, 3))
        elif "rot" in ch and held_scale[i] is not None:
            L[:, :3, :3] = L[:, :3, :3] @ np.diag(held_scale[i])   # (a held scale under a moving turn)
        _locals[i] = L
        return L
    for i, n in enumerate(names):
        L = local_of(i)
        if i in copies:                                # (the system's copy: another bone's local turn / offset)
            L = np.repeat(L[None], nf, axis=0) if L.ndim == 2 else L.copy()
            for src, kind in copies[i]:
                Ls = local_of(src)
                Ls = np.broadcast_to(Ls, (nf, 4, 4)) if Ls.ndim == 2 else Ls
                if kind == "rot":
                    L[:, :3, :3] = Ls[:, :3, :3]
                else:
                    L[:, :3, 3] = Ls[:, :3, 3]
        p = pars[i]
        FW[:, i] = L if p < 0 or p >= i else FW[:, p] @ L
    if use is not None and use.get("mirror"):          # (played mirrored: each bone takes its mirror bone's
        S, mp = _mirror_plane(systems, names, fw_rest, pars)   # movement, reflected across the model's middle)
        if S is None:
            note += " (the game plays it mirrored, but no bones of this skeleton pair up: not mirrored)"
        else:
            D = FW @ np.stack(inv_rest)[None]           # (each bone's movement from its rest)
            FW = np.einsum("ij,fbjk,kl->fbil", S, D[:, [mp.get(i, i) for i in range(nb)]], S) @ np.stack(fw_rest)[None]
            # (a bone takes its mirror bone's movement: the mirror bones of the moved ones are keyed too)
            moved = set(driven) | {names[mp[n2i[n]]] for n in driven if n2i.get(n) in mp}
            driven = [n for n in names if n in pbones and n in moved]
    if helpers:                                        # (the rig's helper bones, from the bones they follow)
        for fi in range(nf):
            fw = list(FW[fi])
            pose_helpers(fw, fw_rest, pars, helpers, axes, inv_rest=inv_rest)
            for i in helpers:
                FW[fi, i] = fw[i]
        for i in range(nb):                            # (and anything under them)
            if i not in helpers and helper_under[i]:
                FW[:, i] = FW[:, pars[i]] @ loc_static[i]
    bind.last = (FW, C)                                # (for checks: every bone's world, every frame)
    pose_world = {}
    for n in pbones.keys():
        i = n2i.get(n)
        if i is None or n not in rest_local:
            continue
        G = C @ FW[:, i] @ inv_rest[i] @ Ci            # (the bone's deformation, in the armature's frame)
        pose_world[n] = G @ rest_local[n]
    keys = {}
    for n in driven:
        pb = pbones[n]
        if pb.parent is not None and pb.parent.name in pose_world:
            rest_rel = np.linalg.inv(rest_local[pb.parent.name]) @ rest_local[n]
            ppw = pose_world[pb.parent.name]
        else:
            rest_rel = rest_local[n]
            ppw = np.eye(4)
        basis = np.linalg.inv(ppw @ rest_rel) @ pose_world[n]
        R3 = basis[:, :3, :3]
        sc = np.linalg.norm(R3, axis=1)                # (scale: the length of each axis; 1 for most bones)
        sc = np.where(sc > 1e-9, sc, 1.0)
        keys[n] = (_mat_quats(R3 / sc[:, None, :]), basis[:, :3, 3].copy(), sc)
    # write the keys
    f0 = int(context.scene.frame_current if start is None else start)
    act = bpy.data.actions.new(name or os.path.splitext(os.path.basename(path or "clip.anim"))[0])
    new_curve = _curves(arm, act)
    frames = np.arange(f0, f0 + nf, dtype=np.float64)
    for n in driven:
        pb = pbones[n]
        pb.rotation_mode = 'QUATERNION'
        Q = np.array(keys[n][0], np.float64)
        for k in range(1, len(Q)):                    # (same side as the frame before: no long-way-round spins)
            if float(Q[k] @ Q[k - 1]) < 0:
                Q[k] = -Q[k]
        T = np.array(keys[n][1], np.float64)
        Sc = np.array(keys[n][2], np.float64)
        # (both channels of every moved bone: a channel the clip doesn't animate still holds the clip's
        # static value, which isn't the bind - left unkeyed, Blender showed the bind instead: a banshee's
        # lower legs turned wrong by the clip's held turn, 9 cm off at the foot)
        want_rot = want_loc = True
        want_scale = bool(len(Sc)) and float(np.abs(Sc - 1.0).max()) > 1e-4    # (only bones that change size)
        for path_, arr, ok in ((pb.path_from_id("rotation_quaternion"), Q, want_rot),     # (Blender's own paths:
                               (pb.path_from_id("location"), T, want_loc),                # names with quotes
                               (pb.path_from_id("scale"), Sc, want_scale)):               # or backslashes too)
            if not ok:
                continue
            for k in range(arr.shape[1]):
                fc = new_curve(path_, k, n)
                fc.keyframe_points.add(nf)
                co = np.empty(2 * nf)
                co[0::2], co[1::2] = frames, arr[:, k]
                fc.keyframe_points.foreach_set("co", co)
                fc.keyframe_points.foreach_set("interpolation", [_LINEAR] * nf)   # (the game steps frame by frame)
                fc.update()
    sc = context.scene
    if match_fps:
        fps = float(getattr(clip, "fps", 30.0) or 30.0)
        sc.render.fps, sc.render.fps_base = int(round(fps)), (round(fps) / fps if fps else 1.0)
    if set_range:                              # (playback ends on the clip's last frame)
        sc.frame_start, sc.frame_end = f0, f0 + nf - 1
        if sc.use_preview_range:               # (a preview range, when on, is what plays: it follows too)
            sc.frame_preview_start, sc.frame_preview_end = f0, f0 + nf - 1
        if not (f0 <= sc.frame_current <= f0 + nf - 1):
            sc.frame_set(f0)
    kind = "legacy layout" if getattr(clip, "legacy_layout", False) else "delta" if getattr(clip, "delta_container", False) else (
        "single-block" if getattr(clip, "single_block", False) else "multi-block")
    return ("%s: %d bones keyed over %d frames (%d-%d, %.0f fps; .anim v%d, %s)%s"
            % (act.name, len(driven), nf, f0, f0 + nf - 1, float(getattr(clip, "fps", 30.0) or 30.0),
               clip.version, kind, note))


def _enum_value(struct, prop, ident):
    """An enum item's integer, from Blender's own definition (never a hard-coded number)."""
    return struct.bl_rna.properties[prop].enum_items[ident].value


_LINEAR = _enum_value(bpy.types.Keyframe, "interpolation", "LINEAR")


def _curves(arm, act):
    """F-curve maker for `act` on `arm`: (data_path, index, group) -> F-curve, in the action's layered
    form (a slot assigned to the armature, its channel bag)."""
    ad = arm.animation_data or arm.animation_data_create()
    ad.action = act
    from bpy_extras import anim_utils
    slot = ad.action_slot
    if slot is None:
        slot = act.slots.new(id_type='OBJECT', name=arm.name)
        ad.action_slot = slot
    bag = anim_utils.action_ensure_channelbag_for_slot(act, slot)
    return lambda path, index, group: bag.fcurves.new(path, index=index, group_name=group)


def target_armature(context, name=""):
    """The armature to put a clip on: the named one, the active one (or the active mesh's), else
    the only one in the scene."""
    if name and name != "__active__":
        ob = bpy.data.objects.get(name)
        if ob is not None and ob.type == 'ARMATURE':
            return ob
    ob = context.active_object
    if ob is not None and ob.type == 'ARMATURE':
        return ob
    if ob is not None and ob.type == 'MESH':
        if ob.parent is not None and ob.parent.type == 'ARMATURE':
            return ob.parent
        for m in ob.modifiers:
            if m.type == 'ARMATURE' and m.object is not None:
                return m.object
    arms = [o for o in context.scene.objects if o.type == 'ARMATURE']
    return arms[0] if len(arms) == 1 else None


def set_preserve_volume(arm, on=True):
    """Dual-quaternion skinning on the meshes the armature drives (Blender's 'Preserve Volume') -
    how the game skins the Banshee's meshes (its cast files say SkinningMethod="quaternion"), so
    high turns (the claws) don't collapse as linear blending makes them."""
    n = 0
    for ob in bpy.data.objects:
        if ob.type != 'MESH':
            continue
        for m in ob.modifiers:
            if m.type == 'ARMATURE' and m.object is arm:
                m.use_deform_preserve_volume = bool(on)
                n += 1
    return n


_ARM_ITEMS = []                                 # (kept alive: Blender holds on to the menu's strings)


def _arm_items(_self, context):
    items = [("__active__", "Active armature", "The active armature, or the active mesh's")]
    scene = getattr(context, "scene", None) if context is not None else None
    if scene is not None:                       # (Blender can ask with no context)
        for o in sorted((o for o in scene.objects if o.type == 'ARMATURE'), key=lambda o: o.name):
            items.append((o.name, o.name, "Put the animation on %s" % o.name))
    _ARM_ITEMS[:] = items
    return _ARM_ITEMS


# ---------------------------------------------------------------------- operators
class AMTImportAnim(bpy.types.Operator, ImportHelper):
    """Import an Avatar: Frontiers of Pandora animation (.anim) onto an armature imported from the
    model it is for: its bones are keyed frame by frame"""
    bl_idname = "import_scene.afop_anim"
    bl_label = "Import AFoP Animation"
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = ".anim"
    filter_glob: bpy.props.StringProperty(default="*.anim;*.anim.bak", options={'HIDDEN'})
    armature: bpy.props.EnumProperty(name="Armature", items=_arm_items,
                                     description="The armature to put it on (imported from the model the animation is for)")
    start: bpy.props.IntProperty(name="Start frame", default=1, min=-100000, max=100000)
    set_range: bpy.props.BoolProperty(name="Set the scene's frames to the clip", default=True)
    match_fps: bpy.props.BoolProperty(name="Use the clip's frame rate", default=True,
                                      description="Set the scene's frame rate to the clip's, so it plays at the game's speed")
    preserve_volume: bpy.props.BoolProperty(
        name="Dual-quaternion skinning", default=True,
        description="Turn on Preserve Volume on the meshes the armature drives - how the game skins them, so "
                    "high turns don't collapse. (glTF / FBX keep only linear skinning: see Bake Deform for Export)")

    def draw(self, context):
        for p in ("armature", "start", "set_range", "match_fps", "preserve_volume"):
            self.layout.prop(self, p)

    def execute(self, context):
        arm = target_armature(context, self.armature)
        if arm is None:
            self.report({'ERROR'}, "Choose an armature: select it (or one of its meshes) first, or pick it in the options.")
            return {'CANCELLED'}
        if context.object is not None and context.object.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        try:
            line = bind(context, arm, path=self.filepath, start=self.start, set_range=self.set_range,
                        match_fps=self.match_fps)
        except AnimError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        if self.preserve_volume:
            set_preserve_volume(arm, True)
        if hasattr(context.scene.SWOMT, "anim_status"):
            context.scene.SWOMT.anim_status = line[:200]
        print("[AFoPMT] " + line)
        self.report({'INFO'}, line)
        return {'FINISHED'}


class AMTBakeDeform(bpy.types.Operator):
    """Bake the armature's deformation (dual-quaternion included) into one shape key per frame, so it
    survives glTF / FBX export, which keep only linear skinning. Run it on a copy of the mesh"""
    bl_idname = "amt.anim_bake_deform"
    bl_label = "Bake Deform for Export (Shape Keys)"
    bl_options = {'REGISTER', 'UNDO'}

    keep_armature: bpy.props.BoolProperty(
        name="Keep the Armature modifier", default=False,
        description="Off (recommended): the modifier is switched off afterwards, so the shape keys are the "
                    "only deformation - otherwise the mesh deforms twice")

    def execute(self, context):
        sc = context.scene
        targets = [o for o in context.selected_objects if o.type == 'MESH'] or \
                  ([context.active_object] if context.active_object is not None and context.active_object.type == 'MESH' else [])
        if not targets:
            self.report({'ERROR'}, "Select the mesh(es) to bake.")
            return {'CANCELLED'}
        f0, f1 = sc.frame_start, sc.frame_end
        if f1 - f0 + 1 > 600:
            self.report({'ERROR'}, "The scene has %d frames: that is a lot of shape keys. Shorten the range first." % (f1 - f0 + 1))
            return {'CANCELLED'}
        saved, saved_sub = sc.frame_current, sc.frame_subframe
        baked, failed = 0, []
        try:
            for ob in targets:
                mod = next((m for m in ob.modifiers if m.type == 'ARMATURE'), None)
                if mod is None:
                    continue
                why = bake_object(context, ob, f0, f1)
                if why:
                    failed.append("%s: %s" % (ob.name, why))
                    continue
                if not self.keep_armature:             # (only once every frame is baked)
                    mod.show_viewport = mod.show_render = False
                baked += 1
        finally:
            sc.frame_set(saved, subframe=saved_sub)
        if failed:
            self.report({'WARNING'} if baked else {'ERROR'},
                        "Not baked (nothing changed on them): " + "; ".join(failed))
        if baked:
            self.report({'INFO'}, "Baked %d mesh(es) over frames %d-%d." % (baked, f0, f1))
        return {'FINISHED'} if baked else {'CANCELLED'}


def _topology(me):
    ev = np.empty(len(me.edges) * 2, np.int32)
    me.edges.foreach_get("vertices", ev)
    return len(me.vertices), ev


def bake_object(context, ob, f0, f1):
    """One shape key per frame from the evaluated mesh, only if every frame's evaluated mesh is the
    original one vertex for vertex (same vertices, same edges between them - a modifier that adds,
    removes or reorders vertices would make the keys meaningless). On any failure the keys made here
    (and a Basis made here) are removed. -> None, or why it wasn't baked."""
    sc = context.scene
    nv, edges = _topology(ob.data)
    made_basis = ob.data.shape_keys is None
    made = []
    try:
        if made_basis:
            made.append(ob.shape_key_add(name="Basis", from_mix=False).name)
        for f in range(f0, f1 + 1):
            sc.frame_set(f)
            dg = context.evaluated_depsgraph_get()
            ev = ob.evaluated_get(dg)
            me = ev.to_mesh()
            try:
                n2, e2 = _topology(me)
                if n2 != nv or len(e2) != len(edges) or not np.array_equal(e2, edges):
                    raise ValueError("at frame %d the deformed mesh isn't the original vertex for vertex (%d vertices, "
                                     "%d here): a modifier changes its geometry - apply or remove it first" % (f, nv, n2))
                co = np.empty(nv * 3, np.float32)
                me.vertices.foreach_get("co", co)
            finally:
                ev.to_mesh_clear()
            key = ob.shape_key_add(name="frame_%04d" % f, from_mix=False)
            made.append(key.name)
            key.data.foreach_set("co", co)
            key.value = 0.0
            for g, v in ((f - 1, 0.0), (f, 1.0), (f + 1, 0.0)):
                key.value = v
                key.keyframe_insert("value", frame=g)
        return None
    except Exception as e:                     # noqa: BLE001
        _remove_keys(ob, made)
        return str(e)


def _fcurve_owners(act):
    """(collection, F-curve) pairs of an action (its layers' strips' channel bags)."""
    return [(cb.fcurves, fc) for l in act.layers for st in l.strips for cb in st.channelbags for fc in cb.fcurves]


def _remove_keys(ob, names):
    """Take away shape keys made by a bake that didn't finish (and their animation)."""
    sk = ob.data.shape_keys
    if sk is None:
        return
    paths = {sk.key_blocks[n].path_from_id("value") for n in names if n in sk.key_blocks}
    ad = sk.animation_data
    if ad and ad.action:
        for coll, fc in _fcurve_owners(ad.action):
            if fc.data_path in paths:
                coll.remove(fc)
    for n in reversed(names):                  # (Basis last: it must go after the others)
        sk = ob.data.shape_keys
        kb = sk.key_blocks.get(n) if sk else None
        if kb is not None:
            ob.shape_key_remove(kb)


# ---------------------------------------------------------------------- export
def clip_types(data):
    """{bone: type code} from a clip's TYPE section (either container); {} when it has none."""
    try:
        names = list(SA.clip_names(data))
    except Exception:                          # noqa: BLE001
        return {}
    raw = None
    try:
        raw = AW.split_delta(data)["sections"]["TYPE"]
    except Exception:                          # noqa: BLE001
        try:
            raw = BW.split_block(data)["types"]
        except Exception:                      # noqa: BLE001
            raw = None
    if not raw or len(raw) != len(names):
        return {}
    return {n: raw[i] for i, n in enumerate(names)}


def _carry_over(path):
    """(version, PART, EVCH) of the clip a new one replaces, so its IK lists and events stay: from
    the end of any .anim (both containers end PART [EVCH]). None when there is nothing to keep."""
    try:
        with open(path, "rb") as fh:
            d = fh.read()
    except OSError:
        return None
    if d[:4] != b"ANIM":
        return None
    v = int.from_bytes(d[4:8], "little")
    try:
        parts = AW.split_delta(d)
        return v, parts["part"], parts["evch"]
    except AW.AnimWriteError:
        pass
    try:                                       # (the block stream: the tail right after the names)
        tail = BW.split_block(d)["tail"]
        if tail[:4] == b"PART":
            rest = tail[4:]
            e = AW._evch_at(rest)
            return v, (rest if e < 0 else rest[:e]), (None if e < 0 else rest[e + 4:])
    except BW.BlockWriteError:
        pass
    i = d.rfind(b"PART")
    if i < 0:
        return None
    rest = d[i + 4:]
    e = AW._evch_at(rest)
    return v, (rest if e < 0 else rest[:e]), (None if e < 0 else rest[e + 4:])


def skinned_bones(arm):
    """Names of the bones that carry skin on the armature's meshes."""
    out = set()
    for o in bpy.data.objects:
        if o.type != 'MESH' or not any(m.type == 'ARMATURE' and m.object == arm for m in o.modifiers):
            continue
        idx = {g.index: g.name for g in o.vertex_groups}
        seen = set()
        for v in o.data.vertices:
            for g in v.groups:
                if g.weight > 0.0:
                    seen.add(g.group)
            if len(seen) == len(idx):
                break
        out.update(idx[k] for k in seen if k in idx)
    return out


def game_bone_set(context, names):
    """The bones the game's clips for this skeleton hold: from the game's list of animations (when
    "From the game" has read them), else from the clips listed for it on disk. -> (set, where) or
    (None, "")."""
    bones = set(names)
    try:
        from . import extras_ui
        GP, _gui = extras_ui._game()
    except Exception:                          # noqa: BLE001
        GP = None
    if GP is not None:
        try:
            got = GP.rig_bones_for_skeleton(bones)
            if got:
                return got & bones, "the game's clips for this skeleton"
        except Exception:                      # noqa: BLE001
            pass
    got = set()
    try:
        for it in context.scene.amt_anims:
            if not it.game and os.path.isfile(it.path):
                got |= set(_loose_clip_bones(it.path))
    except Exception:                          # noqa: BLE001
        pass
    if got & bones:
        return got & bones, "the clips for this skeleton on disk"
    return None, ""


def game_bone_types(context, names, most=4):
    """{bone: type code} as the game's own clips for this skeleton store them (a few of the best
    matches from the game's list of animations, then the clips listed for it on disk); {} when none
    can be read. A bone keeps the first code found."""
    want, out = set(names), {}

    def take(data):
        for n, t in clip_types(data).items():
            if n in want:
                out.setdefault(n, t)

    try:
        from . import extras_ui
        GP, _gui = extras_ui._game()
    except Exception:                          # noqa: BLE001
        GP = None
    if GP is not None:
        try:
            for row in GP.anims_for_skeleton(want)[:most]:
                data = GP.read(row[0])
                if data:
                    take(data)
        except Exception:                      # noqa: BLE001
            pass
    if len(out) < len(want):
        try:
            got = 0
            for it in context.scene.amt_anims:
                if got >= most:
                    break
                if not it.game and os.path.isfile(it.path):
                    with open(it.path, "rb") as fh:
                        take(fh.read())
                    got += 1
        except Exception:                      # noqa: BLE001
            pass
    return out


def check_clip_names(names):
    """Bone names a clip can hold: the format stores them as Latin-1, so each must be representable
    and they must stay different from each other once stored. Raises AnimError naming the problem."""
    bad = [n for n in names if not _latin1_ok(n)]
    if bad:
        raise AnimError("These bone names can't be stored in a clip (the format holds Latin-1 only): %s"
                        % ", ".join(repr(n) for n in bad[:6]))
    seen = {}
    for n in names:
        k = n.encode("latin1")
        if k in seen:
            raise AnimError("Two bones would get the same name in the clip: %r and %r" % (seen[k], n))
        seen[k] = n
    if any("\0" in n for n in names):
        raise AnimError("A bone name holds a NUL character")


def _latin1_ok(n):
    try:
        n.encode("latin1")
        return True
    except UnicodeEncodeError:
        return False


def publish_bytes(filepath, data):
    """Replace a file safely: the first replaced version is kept as .bak (the game's own file, when that
    is what was there; an existing .bak is never overwritten), the new bytes go to a temporary file
    beside it and are moved over it in one step, so a failure leaves the old file whole."""
    import shutil
    import tempfile
    d = os.path.dirname(os.path.abspath(filepath)) or "."
    if os.path.isfile(filepath) and not os.path.isfile(filepath + ".bak"):
        try:
            shutil.copy2(filepath, filepath + ".bak")
        except OSError as e:
            raise AnimError("Couldn't keep a .bak of %s (%s): nothing was written" % (os.path.basename(filepath), e))
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(filepath) + ".", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, filepath)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


SCALE_EPS = 1e-5      # (a bone whose scale stays within this of 1 has none)


def export_clip(context, arm, filepath, frame_start=None, frame_end=None, fps=None, keep_events=True, game_path=None,
                skip_helpers=True, container="AUTO"):
    """The armature's animation over a frame range, as a new .anim: every bone of the .mmb skeleton the
    armature was built from but the rig's helper bones (the game moves those itself), each one's local
    transform in the file's frame - the inverse of bind(), so a clip imported and exported again comes
    back as it was (to the format's precision).
    container: "DELTA" (6-byte rotations, packed translations; no scale), "BLOCK" (the block stream, as
    most of the game's clips: rotation, translation and scale) or "AUTO" (the block stream when a bone
    is scaled, else the delta container). -> status line. Raises AnimError."""
    if str(filepath or "").lower().endswith(".anim.bak"):
        raise AnimError("%s is a backup the tool keeps, and is never written: export to %s instead"
                        % (os.path.basename(filepath), os.path.basename(filepath)[:-4]))
    sk = file_skeleton(arm)
    if sk is None:
        raise AnimError("Import the model the animation is for first (its skeleton is read from the .mmb): "
                        "the armature '%s' isn't the model loaded in the add-on" % arm.name)
    names, mats, pars = sk
    for i, p in enumerate(pars):
        if p >= i:
            raise AnimError("The model's skeleton lists bone %s before its parent: it can't be written as a clip" % names[i])
    fw_rest = file_worlds(mats, pars)
    C = fit_frame(arm, names, fw_rest)
    Ci = np.linalg.inv(C)
    sc = context.scene
    f0 = int(sc.frame_start if frame_start is None else frame_start)
    f1 = int(sc.frame_end if frame_end is None else frame_end)
    if f1 < f0:
        raise AnimError("The frame range is empty")
    if f1 - f0 + 1 > 20000:
        raise AnimError("That is %d frames: too long for one clip" % (f1 - f0 + 1))
    fps = float(fps or (sc.render.fps / (sc.render.fps_base or 1.0)))
    rest_inv = {b.name: np.linalg.inv(np.array(b.matrix_local)) for b in arm.data.bones}   # (once, not per frame)
    pbones = arm.pose.bones
    rot = {i: [] for i in range(len(names))}
    tr = {i: [] for i in range(len(names))}
    scl = {i: [] for i in range(len(names))}
    saved, saved_sub = sc.frame_current, sc.frame_subframe
    try:
        for f in range(f0, f1 + 1):
            sc.frame_set(f)
            fw = [None] * len(names)
            for i, n in enumerate(names):
                pb = pbones.get(n)
                if pb is not None and n in rest_inv:
                    G = Ci @ (np.array(pb.matrix) @ rest_inv[n]) @ C
                    fw[i] = G @ fw_rest[i]
                else:                          # (a bone the armature lacks: its bind, under its parent)
                    fw[i] = mats[i] if pars[i] < 0 else fw[pars[i]] @ mats[i]
            inv_par = {}                       # (each parent's inverse once a frame, however many children)
            for i in range(len(names)):
                if pars[i] < 0:
                    L = fw[i]
                else:
                    pi = inv_par.get(pars[i])
                    if pi is None:
                        pi = inv_par[pars[i]] = np.linalg.inv(fw[pars[i]])
                    L = pi @ fw[i]
                w, x, y, z = _mat_quat(L[:3, :3])       # (the turn; the scale is along the bone's own axes)
                rot[i].append(SA.mesh_rotation_to_cast(x, y, z, w))
                tr[i].append(SA.mesh_translation_to_cast(*L[:3, 3]))
                scl[i].append(tuple(float(v) for v in np.linalg.norm(L[:3, :3], axis=0)))
    finally:
        sc.frame_set(saved, subframe=saved_sub)
    container = (container or "AUTO").upper()
    if container not in ("AUTO", "DELTA", "BLOCK"):
        raise AnimError("Unknown container %r" % container)
    scaled = sorted(i for i, v in scl.items() if v and float(np.abs(np.asarray(v) - 1.0).max()) > SCALE_EPS)
    block = container == "BLOCK" or (container == "AUTO" and bool(scaled))
    version, part, evch = (19 if block else 17), None, None
    old = _carry_over(filepath) if keep_events and os.path.isfile(filepath) else None
    carried = False
    if old and block and old[0] >= 17:                  # (the block stream: v17-v19, PART/EVCH as they are)
        version, part, evch, carried = min(old[0], 19), old[1], old[2], True
    elif old and not block and old[0] >= 13:
        version, part, evch, carried = min(old[0], 19), old[1], old[2], True
    if game_path is None:
        try:
            from . import mgraph as MG
            game_path = MG.game_path(filepath) or ""
        except Exception:                      # noqa: BLE001
            game_path = ""
        if not game_path:
            game_path = "blue/baked/snowdrop/animation/" + os.path.basename(filepath)
    # The bones to write: those the game's own clips for this skeleton hold. The rest (bend, twist and
    # driver bones, attachment targets...) are the game's to move, so its clips leave them out; that
    # is read from the game's clips, never guessed from names. Over a clip, that clip's own set.
    game_set, set_from = None, ""
    if os.path.isfile(filepath):
        try:
            with open(filepath, "rb") as fh:
                game_set, set_from = set(SA.clip_names(fh.read())), "the clip it replaces"
        except Exception:                      # noqa: BLE001
            game_set = None
    if game_set is None and skip_helpers:
        game_set, set_from = game_bone_set(context, names)
    helpers = {i: True for i, nm in enumerate(names) if game_set is not None and nm not in game_set}
    changed = True
    while changed:                                 # (a helper with an ordinary bone under it stays)
        changed = False
        for i, p in enumerate(pars):
            if p in helpers and i not in helpers:
                helpers.pop(p, None)
                changed = True
    keep = [i for i in range(len(names)) if i not in helpers]
    new_of = {i: k for k, i in enumerate(keep)}
    out_names = [names[i] for i in keep]
    check_clip_names(out_names)
    out_pars = [new_of.get(pars[i], -1) if pars[i] >= 0 else -1 for i in keep]
    # each bone's type code (a joint, a group node): the clip replaced says, else the game's own clips
    # for this skeleton - never guessed from a name
    codes = game_bone_types(context, out_names)
    if os.path.isfile(filepath):
        try:
            with open(filepath, "rb") as fh:
                codes.update(clip_types(fh.read()))
        except OSError:
            pass
    out_types = [int(codes.get(n, 4)) & 0xFF for n in out_names]
    if block:
        rest_r, rest_t = {}, {}
        for i in keep:                                 # (a channel that holds the bind is left to the game's rest)
            w, x, y, z = _mat_quat(mats[i][:3, :3])
            rest_r[new_of[i]] = SA.mesh_rotation_to_cast(x, y, z, w)
            rest_t[new_of[i]] = SA.mesh_translation_to_cast(*mats[i][:3, 3])
        try:
            data = BW.write_block_clip(out_names, out_pars, {new_of[i]: rot[i] for i in keep},
                                       {new_of[i]: tr[i] for i in keep}, {new_of[i]: scl[i] for i in keep},
                                       fps=fps, game_path=game_path, version=version, part=part, evch=evch,
                                       rest_rot=rest_r, rest_trans=rest_t, types=out_types)
        except BW.BlockWriteError as e:
            raise AnimError("Not written: %s" % e)
    else:
        data = AW.write_clip(out_names, out_pars,
                             {new_of[i]: [SA.cast_quat_to_game(q) for q in rot[i]] for i in keep},
                             {new_of[i]: tr[i] for i in keep},
                             fps=fps, game_path=game_path, version=version, part=part, evch=evch, types=out_types)
    # read the new clip back before anything on disk changes: its bones, in order, and its length
    try:
        clip = SA.AnimClip(data)
        back = list(SA.clip_names(data))
    except Exception as e:                     # noqa: BLE001
        raise AnimError("The clip came out unreadable (%s): nothing was written" % e)
    if back != out_names or clip.nframes != f1 - f0 + 1:
        raise AnimError("The clip didn't read back as written (bones or frames differ): nothing was written")
    publish_bytes(filepath, data)
    play_notes = []
    try:                                       # (how the model's animation system plays the clip written over)
        play_notes = AS.export_notes(AS.uses_for(AS.model_systems(context), game_path), f1 - f0 + 1, fps)
    except Exception:                          # noqa: BLE001
        play_notes = []
    moving = (clip.ncurve if block else clip.n_anim_rot + clip.n_anim_trans)
    if helpers:
        set_note = "; %d bone(s) the game's clips leave out (from %s) left to the game" % (len(names) - len(keep), set_from)
    elif game_set is None and skip_helpers:
        set_note = "; every bone written (no game clip for this skeleton to say which the game moves itself)"
    else:
        set_note = ""
    if block:
        scale_note = ("; scale kept on %d bone(s)" % len([i for i in scaled if i in new_of])) if scaled else ""
    else:
        scale_note = ("; scale on %d bone(s) not written (the delta container has none: choose the block stream)"
                      % len([i for i in scaled if i in new_of])) if scaled else ""
    if old and not carried and keep_events:
        scale_note += "; the replaced clip's events not kept (its v%d format doesn't carry over)" % old[0]
    return ("%s: %d bones over %d frames (%d-%d, %.0f fps) written as .anim v%d, %s (%d moving channels)%s%s%s%s"
            % (os.path.basename(filepath), len(keep), f1 - f0 + 1, f0, f1, fps, version,
               "block stream" if block else "delta container", moving, set_note, scale_note,
               "; the replaced clip's events and IK lists kept" if carried else "",
               "".join("; NOTE - " + n for n in play_notes)))


class AMTExportAnim(bpy.types.Operator, ExportHelper):
    """Write the armature's animation as a .anim for the game (rotation, translation and, in the block stream, scale): every bone of the model's skeleton, each frame of the range"""
    bl_idname = "export_scene.afop_anim"
    bl_label = "Export AFoP Animation"
    bl_options = {'REGISTER'}

    filename_ext = ".anim"
    filter_glob: bpy.props.StringProperty(default="*.anim", options={'HIDDEN'})
    armature: bpy.props.EnumProperty(name="Armature", items=_arm_items,
                                     description="The armature whose animation is written (the model's)")
    use_scene_range: bpy.props.BoolProperty(name="Scene frame range", default=True,
                                            description="The scene's start to end frame; off: the frames below")
    frame_start: bpy.props.IntProperty(name="Start", default=1)
    frame_end: bpy.props.IntProperty(name="End", default=30)
    skip_helpers: bpy.props.BoolProperty(
        name="Only the bones the game's clips hold", default=True,
        description="Write only the bones the game's own clips for this skeleton hold (read from the game's list of animations, "
                    "or the clips for it on disk); the others - bend, twist and driver bones, attachment targets - are the game's "
                    "to move. Over an existing clip, that clip's own set is kept")
    keep_events: bpy.props.BoolProperty(
        name="Keep the replaced clip's events", default=True,
        description="When the file already exists: keep its events and IK lists (footsteps, sounds...) and its "
                    "format version. The old file is kept as .bak")
    container: bpy.props.EnumProperty(
        name="Format", default='AUTO',
        items=(('AUTO', "Automatic", "The block stream when a bone is scaled, else the delta container"),
               ('BLOCK', "Block stream", "As most of the game's clips: rotation, translation and scale"),
               ('DELTA', "Delta container", "Rotation and translation only (no scale)")),
        description="Which of the game's two clip layouts to write")

    def execute(self, context):
        arm = target_armature(context, self.armature)
        if arm is None:
            self.report({'ERROR'}, "No armature: import the model first.")
            return {'CANCELLED'}
        try:
            line = export_clip(context, arm, self.filepath,
                               None if self.use_scene_range else self.frame_start,
                               None if self.use_scene_range else self.frame_end,
                               keep_events=self.keep_events, skip_helpers=self.skip_helpers,
                               container=self.container)
        except AnimError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        except AW.AnimWriteError as e:
            self.report({'ERROR'}, "Not written: %s" % e)
            return {'CANCELLED'}
        print("[AFoPMT] " + line)
        self.report({'INFO'}, line)
        return {'FINISHED'}


# ---------------------------------------------------------------------- the model's animations
_loose_names = {}                              # path -> (mtime, size, bone names)
MAX_LOOSE_CLIPS = 4000


def _loose_clip_frames(path):
    """The clip's frame count from its header (the u32 at offset 16 in every layout), or 0."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(20)
        n = int.from_bytes(head[16:20], "little") if len(head) == 20 else 0
        return n if 0 < n < 10000000 else 0
    except OSError:
        return 0


def _loose_clip_bones(path):
    try:
        st = os.stat(path)
    except OSError:
        return []
    hit = _loose_names.get(path)
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    try:
        with open(path, "rb") as fh:
            names = SA.clip_names(fh.read())
    except Exception:                          # noqa: BLE001
        names = []
    _loose_names[path] = (st.st_mtime_ns, st.st_size, names)
    return names


def _loose_clips(model_path):
    """.anim files on disk near the model: its own folder and the game folder's animation folders.
    (Reads no Blender data.)"""
    out, seen = [], set()
    dirs = [os.path.dirname(os.path.abspath(model_path))] if model_path else []
    try:
        from . import extras_ui
        for root in extras_ui.game_roots(model_path) if model_path else []:
            for top in os.listdir(root):
                d = os.path.join(root, top, "baked", "snowdrop", "animation")
                if os.path.isdir(d):
                    dirs.append(d)
    except Exception:                          # noqa: BLE001
        pass
    for di, d in enumerate(dirs):
        for dp, _dn, fs in os.walk(d):
            if di == 0 and dp != d:
                break                          # (the model's own folder: not its subfolders)
            for f in fs:
                if f.lower().endswith(".anim"):
                    p = os.path.join(dp, f)
                    k = os.path.normcase(os.path.abspath(p))
                    if k not in seen:
                        seen.add(k)
                        out.append(p)
                if len(out) >= MAX_LOOSE_CLIPS:
                    return out
    return out


def MG_game_key(path, game):
    """A listed clip's game path (casefold): its name when in the game, else where it sits on disk."""
    if game:
        return path.replace("\\", "/").casefold()
    try:
        from . import mgraph as MG
        return (MG.game_path(path) or os.path.abspath(path)).replace("\\", "/").casefold()
    except Exception:                          # noqa: BLE001
        return os.path.abspath(path).replace("\\", "/").casefold()


class _Stopped(Exception):
    """(the search for animations was stopped)"""


def _anim_snapshot(context, arm):
    """(main thread) What the search for animations needs from Blender, as plain values."""
    sc = context.scene
    sk = file_skeleton(arm)
    try:
        from . import graph_ui as GU
        graphs = [l.path for l in GU._gs(context).links if l.enabled and os.path.isfile(l.path)]
    except Exception:                          # noqa: BLE001
        graphs = []
    try:
        from . import extras_ui
        GP, _gui = extras_ui._game()
    except Exception:                          # noqa: BLE001
        GP = None
    return {"arm": arm.name, "bones": frozenset(b.name for b in arm.data.bones),
            "mlen": skeleton_lengths(sk[0], sk[1]) if sk else {},
            "show_all": bool(getattr(sc, "amt_anim_all", False)),
            "model": sc.SWOMT.AssetPath, "graphs": graphs, "GP": GP, "key": _list_key(context)}


def _anim_search(snap, progress=None, stop=None):
    """The clips for the snapshot's skeleton: the game's own (from the file list's index, when "From
    the game" is set up and its graph objects and animations have been read) and .anim files on disk
    near the model. Reads no Blender data, so it runs in the background; progress(fraction, text) is
    told how far it is, and it stops (raising _Stopped) once `stop` is set.
    -> (rows, hidden): rows (path, shared, total, game, frames, fit, played, ways, how), in list order."""
    def tick(frac, text):
        if stop is not None and stop.is_set():
            raise _Stopped()
        if progress is not None:
            progress(min(max(frac, 0.0), 1.0), text)

    bones, mlen, show_all, GP = snap["bones"], snap["mlen"], snap["show_all"], snap["GP"]
    arm_name = snap["arm"]
    tick(0.0, "Reading the model's animation systems")
    need = max(3, int(0.25 * len(bones) + 0.999))
    found, keys = [], set()
    hidden = [0]
    systems = AS.systems_for(snap["graphs"], snap["model"]) if snap["graphs"] else []
    played = {}                                # (game path, casefold -> [uses]) of the model's systems
    for _p, s_ in systems:
        for k, us in s_.uses.items():
            played.setdefault(k, []).extend(us)

    played_by_name = {}                        # (file name -> the system's paths with it: matched by name first)
    for g in played:
        played_by_name.setdefault(g.rsplit("/", 1)[-1], []).append(g)

    def uses_of(key):
        k = key.replace("\\", "/").casefold()
        hit = played.get(k)
        if hit is None:
            g = next((g for g in played_by_name.get(k.rsplit("/", 1)[-1], ())
                      if g.endswith("/" + k) or k.endswith("/" + g)), None)
            hit = played[g] if g is not None else None
        return hit

    import hashlib as _hl
    _shape = _hl.blake2b(repr(sorted((n, round(v, 5)) for n, v in mlen.items())).encode(), digest_size=10).hexdigest()

    def fit_of(key, get_data):
        """The clip's fit (0..1) to this skeleton, -1 when it can't be told; cached per skeleton, and
        on disk (by the clip and the skeleton's bone lengths) so it is worked out once, ever."""
        ck = (arm_name, len(mlen), key)
        if ck not in _fit_cache:
            # (a game clip is told apart by the file list's version too: after a game update it is
            # looked at again; a loose file's key holds its time already)
            dk = "%s|%s|%s" % (key, _shape, _game_version() if key and key[0] == "rig" else "")
            stored = _fit_disk().get(dk)
            if stored is not None:
                _fit_cache[ck] = float(stored)
                return _fit_cache[ck]
            try:
                clip, anim, base, _note = read_clip(data=get_data(), kinds=("trans",))
                f, n = clip_fit(mlen, clip_lengths(clip, anim, base))
                _fit_cache[ck] = f if n >= 8 else 1.0
            except Exception:                  # noqa: BLE001
                _fit_cache[ck] = -1.0
            if _fit_cache[ck] >= 0:            # (a clip that couldn't be read is tried again another time)
                _fit_disk()[dk] = _fit_cache[ck]
                _FIT_DISK["dirty"] = True
        return _fit_cache[ck]
    if GP is not None:
        tick(0.04, "Reading the game's list of animations")
        try:
            rows = GP.anims_for_skeleton(bones)
            rig_fit, first = {}, {}
            for row in rows:                   # (one clip read per rig: its bone lengths against the model's)
                rid = row[4] if len(row) > 4 else None
                if rid is not None and rid not in first:
                    first[rid] = row
            for i, (rid, row) in enumerate(first.items()):
                tick(0.08 + 0.42 * i / max(len(first), 1),
                     "Measuring the game's clips against this skeleton (%d of %d)" % (i + 1, len(first)))
                if mlen and row[1] < 0.98 * row[2]:
                    rig_fit[rid] = fit_of(("rig", row[0]), lambda n=row[0]: GP.read(n))
                else:
                    rig_fit[rid] = 1.0         # (every bone of the clip is the model's: its own rig)
            for row in rows:
                name, shared, total = row[:3]
                frames = row[3] if len(row) > 3 else 0
                f = rig_fit.get(row[4] if len(row) > 4 else None, 1.0)
                if 0 <= f < FIT_MIN and not show_all:
                    hidden[0] += 1
                    continue
                k = name.replace("\\", "/").casefold()
                if k not in keys:
                    keys.add(k)
                    found.append((name, shared, total, True, frames, f))
        except _Stopped:
            raise
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] animations: the game's list wasn't read: {e}")
    tick(0.5, "Looking for .anim files near the model")
    loose = _loose_clips(snap["model"])
    for li, p in enumerate(loose):
        tick(0.52 + 0.46 * li / max(len(loose), 1), "Checking .anim files (%d of %d)" % (li + 1, len(loose)))
        try:
            from . import mgraph as MG
            k = (MG.game_path(p) or os.path.abspath(p)).replace("\\", "/").casefold()
        except Exception:                      # noqa: BLE001
            k = os.path.abspath(p).casefold()
        names = set(_loose_clip_bones(p))
        shared = len(names & bones)
        if not names or shared < need or shared < 0.5 * len(names):
            continue
        # a loose copy of a game clip: the copy on disk is used (game_path stops at the innermost top
        # folder, so 'blue/baked/snowdrop/animation/x.anim' on disk reads 'snowdrop/animation/x.anim')
        for it in list(found):
            g = it[0].replace("\\", "/").casefold()
            if it[3] and (g == k or g.endswith("/" + k) or k.endswith("/" + g)):
                found.remove(it)
        if any((not it[3]) and os.path.abspath(it[0]).casefold() == os.path.abspath(p).casefold() for it in found):
            continue
        f = 1.0
        if mlen and shared < 0.98 * len(names):
            try:
                st = os.stat(p)
                f = fit_of(("file", p, st.st_mtime_ns), lambda p=p: _read_bytes(p))
            except OSError:
                f = -1.0
        if 0 <= f < FIT_MIN and not show_all:
            hidden[0] += 1
            continue
        keys.add(k)
        found.append((p, shared, len(names), False, _loose_clip_frames(p), f))
    if GP is not None and played:              # (the system's clips the list didn't find by their bones)
        have = {(MG_game_key(t[0], t[3])) for t in found}
        have_by_name = {}
        for h in have:
            have_by_name.setdefault(h.rsplit("/", 1)[-1], []).append(h)
        for k in played:
            if k.endswith(".anim") and k not in have and not any(
                    h.endswith("/" + k) or k.endswith("/" + h) for h in have_by_name.get(k.rsplit("/", 1)[-1], ())):
                found.append((k, 0, 0, True, 0, 1.0))
    tick(0.99, "Sorting the list")
    _save_fits()                               # (the fits worked out now, kept for next time)
    marks = {t[0]: uses_of(MG_game_key(t[0], t[3])) for t in found}
    found.sort(key=lambda t: (not marks.get(t[0]), -t[1] / max(t[2], 1), -t[1], os.path.basename(t[0]).lower()))
    out = []
    for path, shared, total, game, frames, f in found:
        us = marks.get(path)
        ways, how = 0, ""
        if us:
            dist = AS.distinct_uses(us)
            ways = len(dist)
            how = "; ".join(w for _u, w in dist) if len(dist) > 1 else (AS.describe(us[0]) if dist else "")
        out.append((path, shared, total, game, int(frames or 0), float(f), bool(us), ways, how))
    return out, hidden[0]


def _anim_apply(context, snap, rows, hidden):
    """(main thread) Fills the panel's list with the search's rows. -> how many."""
    sc = context.scene
    items = sc.amt_anims
    items.clear()
    for path, shared, total, game, frames, f, played, ways, how in rows:
        it = items.add()
        it.path, it.label, it.shared, it.total, it.game = path, os.path.splitext(os.path.basename(path))[0], shared, total, game
        it.frames = frames
        it.fit = f
        it.played = played
        if played:
            it.ways = ways
            it.how = how
    sc.amt_anim_index = 0 if len(items) else -1
    sc.amt_anim_hidden = hidden
    sc.amt_anim_for = snap["arm"]
    return len(items)


def find_anims(context, arm=None):
    """Fills the panel's animation list with the clips for the armature's skeleton, there and then
    (the panel finds them in the background instead: find_anims_async). -> number found."""
    _discard_job()
    sc = context.scene
    arm = arm or target_armature(context)
    if arm is None:
        sc.amt_anims.clear()
        return 0
    snap = _anim_snapshot(context, arm)
    rows, hidden = _anim_search(snap)
    return _anim_apply(context, snap, rows, hidden)


class AMTAnimItem(bpy.types.PropertyGroup):
    path: bpy.props.StringProperty()          # (a file on disk, or the game's name for it)
    label: bpy.props.StringProperty()
    shared: bpy.props.IntProperty()
    total: bpy.props.IntProperty()
    frames: bpy.props.IntProperty()            # (0: not known - read before 0.1.134)
    fit: bpy.props.FloatProperty(default=1.0)  # (share of bone lengths matching the model's; -1: not told)
    game: bpy.props.BoolProperty()             # (still in the game: pulled when imported)
    played: bpy.props.BoolProperty()           # (played by the model's animation system)
    how: bpy.props.StringProperty()            # (how the system plays it, when not simply as it is)
    ways: bpy.props.IntProperty()              # (how many different ways it plays it)


class AMT_UL_anims(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        sp = layout.split(factor=0.62, align=True)
        sp.label(text=item.label + ("  (other proportions)" if 0 <= item.fit < FIT_MIN else "")
                 + (("  - " + item.how) if item.how else ""),
                 icon='ACTION' if item.played else ('WORLD' if item.game else 'FILE'))
        r = sp.split(factor=0.42, align=True)
        r.label(text=("%d f" % item.frames) if item.frames else "- f")
        r.label(text=("%d/%d bones" % (item.shared, item.total)) if item.total else "its system's")

    def filter_items(self, context, data, propname):
        items = getattr(data, propname)
        sc = context.scene
        own = self.filter_name.lower()
        flags = [self.bitflag_filter_item if anim_shown(it, sc) and (not own or own in it.label.lower()) else 0
                 for it in items]
        return flags, anim_order(items, sc)


# ---- the panel's filters (what's shown and in what order: the list itself is left as found) ----
SOURCES = (("ALL", "All", "Clips from the game and files on disk"),
           ("SYSTEM", "Its system", "Only the clips the model's animation system plays (named by its graph object)"),
           ("GAME", "Game", "Only clips still in the game (pulled when imported)"),
           ("DISK", "On disk", "Only .anim files on disk"))
SORTS = (("BEST", "Best match", "The clips that fit this skeleton best first"),
         ("NAME", "Name", "By name"),
         ("LONGEST", "Longest", "Most frames first"),
         ("SHORTEST", "Shortest", "Fewest frames first"))


def _words(text):
    """(words that must all be there, words that mustn't): 'walk -stop' -> (['walk'], ['stop'])."""
    want, avoid = [], []
    for w in (text or "").lower().split():
        if w.startswith("-") and len(w) > 1:
            avoid.append(w[1:])
        elif w != "-":
            want.append(w)
    return want, avoid


def anim_shown(it, sc):
    """Whether the panel's filters let this clip through: the search words (in its name or its
    game path), where it is, and its length."""
    want, avoid = _words(getattr(sc, "amt_anim_search", ""))
    if want or avoid:
        hay = (it.label + " " + it.path.replace("\\", "/")).lower()
        if any(w not in hay for w in want) or any(w in hay for w in avoid):
            return False
    src = getattr(sc, "amt_anim_source", "ALL")
    if (src == "GAME" and not it.game) or (src == "DISK" and it.game) or (src == "SYSTEM" and not it.played):
        return False
    lo, hi = getattr(sc, "amt_anim_min_frames", 0), getattr(sc, "amt_anim_max_frames", 0)
    if (lo and it.frames and it.frames < lo) or (hi and it.frames and it.frames > hi):
        return False                           # (a clip whose length isn't known isn't hidden by it)
    return True


def anim_order(items, sc):
    """UIList order (each item's new position) for the chosen sort; [] keeps the found order (best
    match first)."""
    how = getattr(sc, "amt_anim_sort", "BEST")
    if how == "BEST" or not len(items):
        return []
    idx = list(range(len(items)))
    if how == "NAME":
        idx.sort(key=lambda i: items[i].label.lower())
    elif how == "LONGEST":
        idx.sort(key=lambda i: (-items[i].frames, items[i].label.lower()))
    else:
        idx.sort(key=lambda i: (items[i].frames <= 0, items[i].frames, items[i].label.lower()))
    order = [0] * len(idx)
    for pos, i in enumerate(idx):
        order[i] = pos
    return order


def anims_shown_count(sc):
    return sum(1 for it in sc.amt_anims if anim_shown(it, sc))


class AMTAnimFind(bpy.types.Operator):
    """Find the animations for this model's skeleton: the game's own (once "From the game" has read the game's graph objects and animations) and .anim files near the model"""
    bl_idname = "amt.anim_find"
    bl_label = "Find Animations"

    def invoke(self, context, _event):
        if target_armature(context) is None:
            self.report({'ERROR'}, "Import the model first")
            return {'CANCELLED'}
        find_anims_async(context, restart=True)
        return {'FINISHED'}

    def execute(self, context):
        n = find_anims(context)
        _LIST["for"] = _list_key(context)
        self.report({'INFO'}, "%d animation(s) for this skeleton" % n if target_armature(context) else "Import the model first")
        return {'FINISHED'}


class AMTAnimFindStop(bpy.types.Operator):
    """Stop finding this skeleton's animations"""
    bl_idname = "amt.anim_find_stop"
    bl_label = "Stop"

    def execute(self, context):
        job = _LIST.get("job")
        if job is not None:
            job["stop"].set()
        return {'FINISHED'}


class AMTAnimImportItem(bpy.types.Operator):
    """Put the selected animation on the model's armature (a clip still in the game is pulled first)"""
    bl_idname = "amt.anim_import_item"
    bl_label = "Import Animation"
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty(default=-1)
    way: bpy.props.IntProperty(default=-2, options={'SKIP_SAVE'})   # (-2: as the panel says; -1: as stored; n: that way)

    def execute(self, context):
        sc = context.scene
        i = self.index if self.index >= 0 else sc.amt_anim_index
        if not (0 <= i < len(sc.amt_anims)):
            self.report({'ERROR'}, "Pick an animation in the list.")
            return {'CANCELLED'}
        it = sc.amt_anims[i]
        if self.index < 0 and not anim_shown(it, sc):
            self.report({'ERROR'}, "The selected animation is hidden by the filter: pick one in the list.")
            return {'CANCELLED'}
        way = None if self.way == -2 else self.way
        if it.game:
            return bpy.ops.amt.game_import_anim(name=it.path, way=self.way)
        arm = target_armature(context, sc.amt_anim_for)
        if arm is None:
            self.report({'ERROR'}, "No armature: import the model first.")
            return {'CANCELLED'}
        try:
            line = bind(context, arm, path=it.path, start=sc.frame_start, way=way)
        except AnimError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        set_preserve_volume(arm, True)
        self.report({'INFO'}, line)
        return {'FINISHED'}


_LIST = {"for": None, "busy": False, "job": None, "stopped": None}   # (the model whose animations the list holds;
                                              # the search running in the background; a model whose search was stopped)


def anims_for_new_model(context):
    """A model was imported: the last one's animation list is put away. The new one's is found when
    the Animations section is opened (or Find Animations is pressed) - importing a model doesn't."""
    _discard_job(wait=0.0)                     # (a search for the last model's: dropped)
    try:
        context.scene.amt_anims.clear()
    except Exception:                          # noqa: BLE001
        pass
    _LIST.update({"for": None, "stopped": None})


def _list_key(context):
    return bpy.path.abspath(context.scene.SWOMT.AssetPath or "")


def find_when_opened(context):
    """The Animations section was opened: its list is found in the background, when it isn't yet
    (and its search wasn't stopped for this model)."""
    if _LIST["busy"] or target_armature(context) is None:
        return
    key = _list_key(context)
    if _LIST["for"] == key or len(context.scene.amt_anims) or _LIST["stopped"] == key:
        return
    find_anims_async(context)


def _redraw():
    try:
        for w in bpy.context.window_manager.windows:
            for a in w.screen.areas:
                a.tag_redraw()
    except Exception:                          # noqa: BLE001
        pass


def find_anims_async(context, arm=None, restart=False):
    """Starts finding the skeleton's animations in a background thread; Blender stays usable and the
    panel shows a progress bar, and the list is filled when it's done. A search already running is
    left to finish (restart: it is dropped and a new one started). -> whether one was started."""
    if _LIST["busy"]:
        if not restart:
            return False
        _discard_job()
    arm = arm or target_armature(context)
    if arm is None:
        return False
    snap = _anim_snapshot(context, arm)
    job = {"snap": snap, "stop": threading.Event(), "progress": (0.0, "Starting"), "result": None,
           "error": None, "done": False, "discard": False}

    def run():
        try:
            job["result"] = _anim_search(snap, progress=lambda f, t: job.__setitem__("progress", (f, t)),
                                         stop=job["stop"])
        except _Stopped:
            job["error"] = _Stopped()
        except Exception as e:                 # noqa: BLE001
            job["error"] = e
        finally:
            job["done"] = True

    _LIST.update(busy=True, job=job, stopped=None)
    job["thread"] = threading.Thread(target=run, name="AFoPMT animations", daemon=True)
    job["thread"].start()
    if not bpy.app.timers.is_registered(_poll_find):
        bpy.app.timers.register(_poll_find, first_interval=0.1)
    _redraw()
    return True


def _discard_job(wait=10.0):
    """Stops the background search, if one is running, and drops what it found."""
    job = _LIST.get("job")
    if job is None:
        return
    job["discard"] = True
    job["stop"].set()
    t = job.get("thread")
    if t is not None and t.is_alive():
        t.join(wait)
    _LIST.update(busy=False, job=None)
    _redraw()


def anim_progress():
    """(fraction, text) of the background search, or None when none is running."""
    job = _LIST.get("job")
    return job["progress"] if job is not None else None


def _poll_find():
    """(timer) Keeps the progress bar moving; fills the list once the background search is done."""
    job = _LIST.get("job")
    if job is None:
        _LIST["busy"] = False
        return None
    _redraw()
    if not job["done"]:
        return 0.1
    _LIST.update(busy=False, job=None)
    if job["discard"]:
        return None
    snap, err = job["snap"], job["error"]
    try:
        ctx = bpy.context
        if isinstance(err, _Stopped):
            _LIST["stopped"] = snap["key"]     # (not started again by itself for this model: Find is there)
            print("[AFoPMT] finding animations stopped")
        elif err is not None:
            print(f"[AFoPMT] animations not looked for: {err}")
            _LIST["for"] = snap["key"]         # (not tried again on every redraw: Find Animations is there)
        elif _list_key(ctx) != snap["key"] or target_armature(ctx, snap["arm"]) is None:
            pass                               # (another model since: its own search starts when the section is drawn)
        else:
            n = _anim_apply(ctx, snap, *job["result"])
            _LIST["for"] = snap["key"]
            print(f"[AFoPMT] {n} animation(s) for this skeleton")
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] animations not listed: {e}")
    _redraw()
    return None



def draw_anim_section(lay, context):
    sc = context.scene
    arm = target_armature(context)
    if arm is None:
        lay.label(text="Import a model first: its animations are listed here.", icon='INFO')
        lay.operator("import_scene.afop_anim", text="Import an .anim File...", icon='IMPORT')
        return
    prog = anim_progress()
    if prog is not None:
        r = lay.row(align=True)
        r.progress(factor=prog[0], type='BAR', text=prog[1] + "...")
        r.operator("amt.anim_find_stop", text="", icon='CANCEL')
        if not len(sc.amt_anims):
            return
    elif _LIST["for"] != _list_key(context) and not len(sc.amt_anims):
        # (found when the section is opened, or on asking - never as a side effect of importing a model
        # with the section already open)
        if _LIST["stopped"] == _list_key(context):
            lay.label(text="Finding the animations was stopped.", icon='INFO')
        lay.operator("amt.anim_find", text="Find this skeleton's animations", icon='VIEWZOOM')
        return
    row = lay.row(align=True)
    row.label(text=f"Skeleton: {arm.name} ({len(arm.data.bones)} bones)", icon='ARMATURE_DATA')
    row.operator("amt.anim_find", text="", icon='FILE_REFRESH')
    if len(sc.amt_anims):
        f = lay.column(align=True)
        f.prop(sc, "amt_anim_search", text="", icon='VIEWZOOM')
        fr = f.row(align=True)
        fr.prop(sc, "amt_anim_source", expand=True)
        fr2 = f.row(align=True)
        fr2.prop(sc, "amt_anim_sort", text="")
        fr2.prop(sc, "amt_anim_min_frames", text="Min f")
        fr2.prop(sc, "amt_anim_max_frames", text="Max f")
        hd = lay.split(factor=0.62, align=True)
        hd.label(text="    Animation")
        hr = hd.split(factor=0.42, align=True)
        hr.label(text="Frames")
        hr.label(text="Bones")
        lay.template_list("AMT_UL_anims", "", sc, "amt_anims", sc, "amt_anim_index", rows=5)
        shown = anims_shown_count(sc)
        if shown != len(sc.amt_anims):
            r = lay.row(align=True)
            r.label(text="Showing %d of %d" % (shown, len(sc.amt_anims)), icon='FILTER')
            r.operator("amt.anim_filter_clear", text="", icon='X')
        r = lay.row(align=True)
        r.operator("amt.anim_import_item", text="Import Selected", icon='IMPORT')
        r.prop(sc, "amt_anim_as_played", text="", icon='ACTION')
        sel = sc.amt_anims[sc.amt_anim_index] if 0 <= sc.amt_anim_index < len(sc.amt_anims) else None
        if sel is not None and sel.ways > 1:   # (a clip its system plays several ways: pick one)
            box = lay.column(align=True)
            box.label(text="The game plays it %d ways - import it:" % sel.ways, icon='ACTION')
            for k, words in enumerate(sel.how.split("; ")[:6]):
                op = box.operator("amt.anim_import_item", text=words[:60])
                op.way = k
    else:
        lay.label(text="No animations found for this skeleton yet.", icon='INFO')
    hid = getattr(sc, "amt_anim_hidden", 0)
    if hid or getattr(sc, "amt_anim_all", False):
        r = lay.row()
        r.prop(sc, "amt_anim_all", text="Also clips for skeletons of other proportions (%d)" % hid if hid else
               "Also clips for skeletons of other proportions")
        try:
            from . import extras_ui
            GP, _gui = extras_ui._game()
        except Exception:                      # noqa: BLE001
            GP = None
        if GP is None:
            lay.label(text="Set up 'From the game' to list the game's own.")
    r = lay.row(align=True)
    r.operator("import_scene.afop_anim", text="Import File...", icon='FILEBROWSER')
    r.operator("export_scene.afop_anim", text="Export...", icon='EXPORT')


def _menu_export(self, _context):
    self.layout.operator(AMTExportAnim.bl_idname, text="AFoP Animation (.anim)")


def _menu_import(self, _context):
    self.layout.operator(AMTImportAnim.bl_idname, text="AFoP Animation (.anim)")


def _menu_bake(self, _context):
    self.layout.operator(AMTBakeDeform.bl_idname)


class AMTAnimFilterClear(bpy.types.Operator):
    """Clear the animation filters: show every clip found"""
    bl_idname = "amt.anim_filter_clear"
    bl_label = "Clear Filters"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        sc = context.scene
        sc.amt_anim_search, sc.amt_anim_source = "", "ALL"
        sc.amt_anim_min_frames = sc.amt_anim_max_frames = 0
        return {'FINISHED'}


classes = (AMTImportAnim, AMTBakeDeform, AMTExportAnim, AMTAnimItem, AMT_UL_anims, AMTAnimFind, AMTAnimFindStop,
           AMTAnimImportItem, AMTAnimFilterClear)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.amt_anims = bpy.props.CollectionProperty(type=AMTAnimItem)
    bpy.types.Scene.amt_anim_as_played = bpy.props.BoolProperty(
        name="As the game plays it", default=True,
        description="Import a clip the way the model's animation system plays it: as a pose, only part of it, "
                    "backwards or mirrored (the list says how). Off: every frame, as stored")
    bpy.types.Scene.amt_anim_index = bpy.props.IntProperty(default=-1)
    bpy.types.Scene.amt_anim_for = bpy.props.StringProperty()
    bpy.types.Scene.amt_anim_hidden = bpy.props.IntProperty()
    bpy.types.Scene.amt_anim_all = bpy.props.BoolProperty(
        name="Also clips for skeletons of other proportions", default=False,
        update=lambda self, context: (find_anims_async(context, restart=True), None)[1],
        description="Also list clips made for another creature that shares this skeleton's bone names but not its "
                    "proportions (its bone lengths differ). They play with this model's own bone lengths")
    bpy.types.Scene.amt_anim_search = bpy.props.StringProperty(
        name="Filter", options={'TEXTEDIT_UPDATE'},
        description="Show only clips whose name or game path has all these words; -word hides clips with it "
                    "(e.g. 'walk -stop')")
    bpy.types.Scene.amt_anim_source = bpy.props.EnumProperty(name="Source", items=SOURCES, default="ALL")
    bpy.types.Scene.amt_anim_sort = bpy.props.EnumProperty(name="Sort", items=SORTS, default="BEST")
    bpy.types.Scene.amt_anim_min_frames = bpy.props.IntProperty(
        name="Min frames", min=0, default=0, description="Hide clips shorter than this (0: no limit)")
    bpy.types.Scene.amt_anim_max_frames = bpy.props.IntProperty(
        name="Max frames", min=0, default=0, description="Hide clips longer than this (0: no limit)")
    bpy.types.TOPBAR_MT_file_import.append(_menu_import)
    bpy.types.TOPBAR_MT_file_export.append(_menu_export)
    if hasattr(bpy.types, "VIEW3D_MT_object_animation"):
        bpy.types.VIEW3D_MT_object_animation.append(_menu_bake)


def unregister():
    _discard_job(wait=2.0)
    if bpy.app.timers.is_registered(_poll_find):
        bpy.app.timers.unregister(_poll_find)
    for menu, fn in (("TOPBAR_MT_file_import", _menu_import), ("TOPBAR_MT_file_export", _menu_export),
                     ("VIEW3D_MT_object_animation", _menu_bake)):
        try:
            getattr(bpy.types, menu).remove(fn)
        except Exception:  # noqa: BLE001
            pass
    for prop in ("amt_anim_as_played", "amt_anims", "amt_anim_index", "amt_anim_for", "amt_anim_hidden", "amt_anim_all", "amt_anim_search",
                 "amt_anim_source", "amt_anim_sort", "amt_anim_min_frames", "amt_anim_max_frames"):
        if hasattr(bpy.types.Scene, prop):
            delattr(bpy.types.Scene, prop)
    for c in reversed(classes):
        try:
            bpy.utils.unregister_class(c)
        except RuntimeError:
            pass
