"""animsys.py - the game's animation systems, read for importing and exporting clips. [AFoP Mesh Tool]

A model's graph object names its animation system (a prefab:AnimSys node: blue/animation/<name>.manimsys);
the game keeps it baked as baked_animsys/<same path>.manimsysbin, which the add-on's ffBV2 decoder turns
into text. What is taken from it (checked on all 220 of the game's systems, read by amt_animsys_scan):

  * the clips it plays, and how (commonObjects.animDatas): held as one pose at a point of the clip
    (IsPose / isPose, PoseTime as a fraction of the clip), only part of the clip (startCyclePos ..
    endCyclePos, fractions), backwards (IsReverse), mirrored (IsMirror), over a length of its own
    (IsOverrideAnimLength, animLength in seconds), and which root movements it takes as the creature's
    own (IsBlendAnchorRot / X / Y / Z, IsMarkerAnchor);
  * the skeleton's mirror table (each bone's mirrorBone, and isMirrorTranslate);
  * bones its own nodes set by copying another bone: a SetBoneRotate / SetBoneTranslate in local space
    fed straight by a GetBoneRotate / GetBoneTranslate in local space (the Na'vi bodies' bend bones take
    their upper arm's and thigh's local turn and offset this way). A node's inputs are numbered through
    its block's evalNodeLookup (input n is node evalNodeLookup[n] - 1 of the block).

Rules that do sums (slerps, constants turned into turns, conditions) are left out: only exact copies are
taken. Nothing here is written back.
"""
from __future__ import annotations

import hashlib
import os
import re

_CACHE = {}          # digest -> AnimSystem
_MODELS = {}         # (graph files, their dates and sizes) -> [(path, AnimSystem)]
_RE_SYS = re.compile(rb"[A-Za-z0-9_./\\ \-\[\]]+\.manimsys(?![a-z])", re.I)


def norm(p):
    return str(p or "").replace("\\", "/").lstrip("/").casefold()


def system_refs(data):
    """The .manimsys paths a graph object (binary or text) names, in order."""
    out = []
    for m in _RE_SYS.finditer(bytes(data)):
        s = m.group(0).decode("latin1", "replace").strip().strip('"').lstrip("F\"")
        s = s[s.rfind("\x00") + 1:] if "\x00" in s else s
        k = norm(s)
        if k and k not in [norm(x) for x in out]:
            out.append(s)
    return out


def baked_name(path):
    """blue/animation/x.manimsys -> baked_animsys/blue/animation/x.manimsysbin"""
    k = norm(path)
    if k.endswith(".manimsys"):
        k = k[:-len(".manimsys")]
    return "baked_animsys/" + k + ".manimsysbin"


class AnimSystem:
    """What one animation system says about its clips and skeleton."""

    def __init__(self, name=""):
        self.name = name
        self.skeleton_clips = []
        self.bones = []               # [name] in the system's skeleton order
        self.mirror = {}              # bone -> the bone it mirrors onto (only those that differ)
        self.mirror_translate = set()
        self.uses = {}                # clip game path (casefold) -> [use dicts]
        self.copies = []              # [(bone set, bone read, 'rot'|'trans')]

    def uses_of(self, clip):
        """How it plays the clip (by its game path; a path cut short at an inner top folder -
        'snowdrop/animation/x.anim' for a loose 'blue/baked/snowdrop/animation/x.anim' - matches too)."""
        k = norm(clip)
        hit = self.uses.get(k)
        if hit is None and k:
            by_name = getattr(self, "_by_name", None)
            if by_name is None or getattr(self, "_by_name_n", -1) != len(self.uses):
                by_name = {}
                for g in self.uses:
                    by_name.setdefault(g.rsplit("/", 1)[-1], []).append(g)
                self._by_name, self._by_name_n = by_name, len(self.uses)
            g = next((g for g in by_name.get(k.rsplit("/", 1)[-1], ()) if g.endswith("/" + k) or k.endswith("/" + g)), None)
            hit = self.uses[g] if g is not None else []
        return hit or []


def _blocks(text, sig):
    """The text of each `sig = { ... }` block (brace-matched)."""
    out = []
    pos = 0
    pat = sig + " = {"
    while True:
        a = text.find(pat, pos)
        if a < 0:
            return out
        i = text.index("{", a)
        depth = 0
        j = i
        n = len(text)
        while j < n:
            c = text[j]
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        out.append((a, text[i:j + 1]))
        pos = j + 1


def _entries(block):
    """The top-level { ... } entries of a list block."""
    out, depth, st = [], 0, None
    for k, c in enumerate(block):
        if c == "{":
            depth += 1
            if depth == 2:
                st = k
        elif c == "}":
            if depth == 2:
                out.append(block[st:k + 1])
            depth -= 1
    return out


def _sibling_ints(text, at, sig):
    """The integer list `sig = { ... }` that sits beside the block starting at `at` (same parent: the
    same indentation, with no line of the parent's own indentation in between)."""
    line0 = text.rfind("\n", 0, at) + 1
    indent = text[line0:at]
    if indent.strip():
        return None
    parent_open = text.rfind("\n" + indent[:-1] + "{", 0, at) if indent else 0
    parent_close = text.rfind("\n" + indent[:-1] + "}", 0, at) if indent else 0
    lo = max(parent_open, parent_close, 0)
    k = text.rfind("\n" + indent + sig + " = {", lo, at)
    if k < 0:
        k = text.find("\n" + indent + sig + " = {", at)
        end = text.find("\n" + indent[:-1] + "}", at) if indent else len(text)
        if k < 0 or (end >= 0 and k > end):
            return None
    i = text.index("{", k)
    j = text.index("}", i)
    return _ints(text[i:j + 1])


def _ints(block):
    return [int(x) for x in re.findall(r"-?\d+", block)]


def _f(text, sig, cast=float, default=None):
    m = re.search(r"\b%s = ([^,\n]+)," % sig, text)
    if not m:
        return default
    v = m.group(1).strip()
    if cast is bool:
        return v == "true"
    try:
        return cast(v)
    except ValueError:
        return default


def parse_text(text, name=""):
    s = AnimSystem(name)
    m = re.search(r"skeletonAssets = \{(.*?)\n\t\t\},", text, re.S)
    s.skeleton_clips = sorted(set(re.findall(r'\bfilename = F"([^"]+)"', m.group(1)))) if m else []
    recs = re.findall(r'boneID = "([^"]+)",\s*isLODValid = (-?\d+),\s*isMirrorTranslate = (\w+),\s*mirrorBone = (-?\d+),'
                      r'\s*parent = (-?\d+),\s*type = (-?\d+),', text)
    s.bones = [r[0] for r in recs]
    for r in recs:
        mb = int(r[3])
        if 0 <= mb < len(recs) and recs[mb][0] != r[0]:
            s.mirror[r[0]] = recs[mb][0]
        if r[2] == "true":
            s.mirror_translate.add(r[0])
    index = {int(i): n for n, i in re.findall(r'\bid = "([^"]+)",\s*index = (\d+),', text)}
    # the clips and how they are played
    for ent in re.finditer(r"IsBlendAnchorRot = (\w+),\s*IsBlendAnchorX = (\w+),\s*IsBlendAnchorY = (\w+),\s*IsBlendAnchorZ = (\w+),"
                           r"\s*IsMarkerAnchor = (\w+),\s*IsPose = (\w+),\s*IsReverse = (\w+),.*?PoseTime = ([-\d.e]+),"
                           r"\s*animDatas = \{(.*?)\n\t\t\t\t\},", text, re.S):
        anchor = "".join(a for a, on in zip("RXYZ", ent.groups()[:4]) if on == "true") + ("M" if ent.group(5) == "true" else "")
        for sub in re.finditer(r"\{(.*?)\n\t\t\t\t\t\}", ent.group(9), re.S):
            t = sub.group(1)
            p = re.search(r'animation = F"([^"]*)"', t)
            if not p or not p.group(1):
                continue
            use = {"pose": ent.group(6) == "true" or bool(_f(t, "isPose", bool)),
                   "pose_time": float(ent.group(8)),
                   "reverse": ent.group(7) == "true",
                   "mirror": bool(_f(t, "IsMirror", bool)),
                   "own_length": bool(_f(t, "IsOverrideAnimLength", bool)),
                   "length": _f(t, "animLength", float, 0.0) or 0.0,
                   "start": _f(t, "startCyclePos", float, 0.0) or 0.0,
                   "end": _f(t, "endCyclePos", float, 1.0),
                   "anchor": anchor}
            if use["end"] is None:
                use["end"] = 1.0
            s.uses.setdefault(norm(p.group(1)), []).append(use)
    # bones set by copying another bone (local turn / local offset), block by block
    for _a, blk in _blocks(text, "serializedNodes"):
        if "SetBone" not in blk:
            continue
        ents = _entries(blk)
        lookup = _sibling_ints(text, _a, "evalNodeLookup")
        if not lookup:
            continue

        def node(ref):
            k = ref if 0 <= ref < len(lookup) else None
            i = lookup[k] - 1 if k is not None else -1
            return ents[i] if 0 <= i < len(ents) else None
        for e in ents:
            m_ = re.search(r'type = "MAN_AnimValueEvalSetBone(Rotate|Translate)<TransfSpaceLocal>"', e)
            if not m_:
                continue
            dst = index.get(_f(e, "boneIndex", int, -1))
            v = node(_f(e, "valueNode", int, -1))
            if dst is None or v is None:
                continue
            g = re.search(r'type = "MAN_AnimValueEvalGetBone(Rotate|Translate)<TransfSpaceLocal>"', v)
            if not g or g.group(1) != m_.group(1) or _f(v, "relativeToBoneIndex", int, -1) != -1:
                continue
            src = index.get(_f(v, "boneIndex", int, -1))
            if src and src != dst:
                rule = (dst, src, "rot" if m_.group(1) == "Rotate" else "trans")
                if rule not in s.copies:
                    s.copies.append(rule)
    return s


DISK_VERSION = 1


def _disk_dir():
    try:
        from . import game_pull as GP
        base = GP.INDEX_DIR[0] or os.path.expanduser("~")
    except Exception:                          # noqa: BLE001
        base = os.path.expanduser("~")
    return os.path.join(base, "afop_mesh_tool_animsys")


def _to_json(s):
    return {"v": DISK_VERSION, "name": s.name, "skeleton_clips": list(s.skeleton_clips), "bones": list(s.bones),
            "mirror": dict(s.mirror), "mirror_translate": sorted(s.mirror_translate), "uses": s.uses,
            "copies": [list(c) for c in s.copies]}


def _from_json(d):
    s = AnimSystem(d.get("name", ""))
    s.skeleton_clips = list(d.get("skeleton_clips") or [])
    s.bones = list(d.get("bones") or [])
    s.mirror = dict(d.get("mirror") or {})
    s.mirror_translate = set(d.get("mirror_translate") or [])
    s.uses = {k: [dict(u) for u in v] for k, v in (d.get("uses") or {}).items()}
    s.copies = [tuple(c) for c in d.get("copies") or []]
    return s


def parse(data, name=""):
    """An AnimSystem from a .manimsysbin's bytes - decoded once per content, ever: what was read is
    kept on disk (beside the add-on's file list), so a system is only decoded the first time it's met."""
    k = hashlib.blake2b(bytes(data), digest_size=20).digest()
    hit = _CACHE.get(k)
    if hit is None:
        import json
        path = os.path.join(_disk_dir(), k.hex() + ".json")
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
            if d.get("v") == DISK_VERSION:
                hit = _from_json(d)
        except (OSError, ValueError, TypeError, AttributeError):
            hit = None
        if hit is None:
            from . import ffbv2 as F
            g = F.dw_load_bytes(bytes(data), name)
            text = F.dw_document(g, F.dw_open(g))[0]
            hit = parse_text(text, name)
            try:
                os.makedirs(_disk_dir(), exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(_to_json(hit), fh)
                os.replace(tmp, path)
            except (OSError, TypeError, ValueError):
                pass
        if len(_CACHE) > 8:
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[k] = hit
    return hit


# ---- where a model's system comes from ------------------------------------------------------------------
def _read_game_file(rel, roots):
    """A game file's bytes: loose under one of the roots, else from the game (not pulled to disk)."""
    try:
        from . import extras_ui as EX
        p = EX.disk_path(rel, roots, pull=False)
        if p:
            with open(p, "rb") as fh:
                return fh.read()
        GP, _gui = EX._game()
        if GP is not None:
            return GP.read(rel)
    except Exception:                          # noqa: BLE001
        return None
    return None


def model_systems(context, graphs=None):
    """[(.manimsys path, AnimSystem)] for the loaded model: the systems its graph objects name (the
    linked ones, else `graphs`). Never raises."""
    try:
        from . import graph_ui as GU
        paths = list(graphs or [])
        if not paths:
            paths = [l.path for l in GU._gs(context).links if l.enabled and os.path.isfile(l.path)]
        model = context.scene.SWOMT.AssetPath
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] animation systems: {e}")
        return []
    return systems_for(paths, model)


def systems_for(paths, model):
    """[(.manimsys path, AnimSystem)] the graph objects at `paths` name, for the model at `model`.
    Reads no Blender data (it can run in the background). Never raises."""
    try:
        from . import extras_ui as EX
        roots = []
        for p in paths:
            for r in EX.game_roots(p, model):
                if r not in roots:
                    roots.append(r)
        try:
            sig = tuple((os.path.normcase(os.path.abspath(p)), os.path.getmtime(p), os.path.getsize(p)) for p in paths)
        except OSError:
            sig = None
        hit = _MODELS.get(sig) if sig else None
        if hit is not None:
            return list(hit)
        refs = []
        for p in paths:
            try:
                data, _used = EX.binary_graph_bytes(p)
                if data is None:
                    with open(p, "rb") as fh:
                        data = fh.read()
            except OSError:
                continue
            for r in system_refs(data):
                if norm(r) not in [norm(x) for x in refs]:
                    refs.append(r)
        out = []
        for r in refs:
            data = _read_game_file(baked_name(r), roots)
            if data:
                try:
                    out.append((r, parse(data, baked_name(r))))
                except Exception as e:         # noqa: BLE001
                    print(f"[AFoPMT] animation system {r}: not read ({e})")
        if sig and (out or not refs):          # (one read per set of graphs, unless the system wasn't there)
            if len(_MODELS) > 16:
                _MODELS.clear()
            _MODELS[sig] = list(out)
        return out
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] animation systems: {e}")
        return []


def uses_for(systems, clip):
    """Every way the model's systems play a clip (by game path)."""
    return [u for _p, s in systems for u in s.uses_of(clip)]


def describe(use):
    """'a pose at 50%', 'backwards', 'from 20% to 90%', 'mirrored', 'over 2.5 s' - or ''."""
    bits = []
    if use["pose"]:
        bits.append("a pose at %d%%" % round(100 * use["pose_time"]))
    if use["start"] > 0 or use["end"] < 1:
        bits.append("from %d%% to %d%%" % (round(100 * use["start"]), round(100 * use["end"])))
    if use["reverse"]:
        bits.append("backwards")
    if use["mirror"]:
        bits.append("mirrored")
    if use["own_length"] and use["length"] > 0:
        bits.append("over %.2f s" % use["length"])
    return ", ".join(bits)


def one_use(uses):
    """The way a clip is played when every use agrees on it (else None: import it as stored)."""
    if not uses:
        return None
    sig = lambda u: (u["pose"], round(u["pose_time"], 4) if u["pose"] else 0, round(u["start"], 4), round(u["end"], 4),
                     u["reverse"], u["mirror"])
    first = sig(uses[0])
    return uses[0] if all(sig(u) == first for u in uses) else None


def _use_sig(u):
    return (u["pose"], round(u["pose_time"], 4) if u["pose"] else 0, round(u["start"], 4), round(u["end"], 4),
            u["reverse"], u["mirror"])


def distinct_uses(uses):
    """[(use, words)] for each different way the clip is played, in the order the systems list them
    ('as it is' for the plain way)."""
    out, seen = [], set()
    for u in uses:
        k = _use_sig(u)
        if k in seen:
            continue
        seen.add(k)
        out.append((u, describe(dict(u, own_length=False)) or "as it is"))
    return out


def frames_played(nf, use):
    """The clip's frame indices in the order the game plays them (pose: one frame)."""
    if nf <= 0:
        return []
    last = nf - 1
    if use.get("pose"):
        return [min(last, max(0, int(round(use["pose_time"] * last))))]
    a = min(last, max(0, int(round(use.get("start", 0.0) * last))))
    b = min(last, max(a, int(round(use.get("end", 1.0) * last))))
    idx = list(range(a, b + 1))
    return idx[::-1] if use.get("reverse") else idx


def export_notes(uses, nf, fps):
    """What to know about a clip written over one the model's systems play: -> [lines]."""
    out = []
    for u in uses:
        if u["pose"]:
            k = frames_played(nf, u)[0]
            line = "the game holds it as one pose: frame %d of the %d written (%d%%)" % (k + 1, nf, round(100 * u["pose_time"]))
        elif u["start"] > 0 or u["end"] < 1:
            idx = frames_played(nf, dict(u, reverse=False))
            line = "the game plays only frames %d-%d of the %d written%s" % (idx[0] + 1, idx[-1] + 1, nf,
                                                                            ", backwards" if u["reverse"] else "")
        elif u["reverse"]:
            line = "the game plays it backwards"
        else:
            line = ""
        if u["mirror"]:
            line = (line + ", " if line else "") + "the game plays it mirrored"
        if u["own_length"] and u["length"] > 0 and fps:
            if abs(u["length"] - (nf - 1) / fps) > 0.5 / fps:
                line = (line + ", " if line else "") + "the game stretches it to %.2f s (it is %.2f s)" % (u["length"], (nf - 1) / fps)
        if line and line not in out:
            out.append(line)
    return out
