"""Where a file derived from a game path is written (S3). One set of rules for every write whose
destination comes from a reference - a graph's companion, a juice, a pulled game file, a converted
texture - rather than from a file the user picked:

  * the game path must be a plain relative path: no '..', no drive or leading '/', nothing
    Windows can't store. A bad one is refused, never quietly renamed (two different names must
    not become one file);
  * folders already on disk are followed whatever their letter case, and two folders that differ
    only by case are refused as ambiguous;
  * the result, with links followed, must be inside the root it was asked for: a folder link
    pointing elsewhere doesn't carry a write out of the game folder.

A file the user picks themselves (an export target, a graph they link) isn't resolved here: that
choice is theirs. No Blender here: usable from worker threads and tests."""
from __future__ import annotations

import os
import re

_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_DEVICES = {"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)} | {"LPT%d" % i for i in range(1, 10)}


GAME_TOPS = ("blue", "snowdrop", "dlc1", "dlc2", "dlc3", "rogue")     # (the folders the game's paths start with)


def game_path(path):
    """The path the game loads a file by ('blue/...'), from where it sits on disk: from its top
    folder (one of GAME_TOPS) down. None when the file isn't under one."""
    parts = os.path.abspath(path).replace("\\", "/").split("/")
    for i in range(len(parts) - 1, -1, -1):
        if parts[i].lower() in GAME_TOPS:
            return "/".join(parts[i:])
    return None


def game_root(path):
    """The folder of loose game files a file sits in (the one that holds blue/, dlc1/...), or None."""
    rel = game_path(path)
    if not rel:
        return None
    full = os.path.abspath(path).replace("\\", "/")
    return os.path.normpath(full[:len(full) - len(rel)].rstrip("/") or "/")


class BadPath(ValueError):
    """A game path that can't be written as a file under the game folder."""


def split_rel(rel):
    """A game path's parts, or BadPath saying what is wrong with it."""
    s = str(rel or "").replace("\\", "/")
    if not s.strip("/"):
        raise BadPath("an empty game path")
    if s.startswith("/") or re.match(r"^[A-Za-z]:", s):
        raise BadPath("%s isn't a game path (it starts at a drive or the top of the disk)" % rel)
    parts = [p for p in s.split("/") if p not in ("", ".")]
    for p in parts:
        if p == "..":
            raise BadPath("%s reaches out of the game folder ('..')" % rel)
        if _BAD_CHARS.search(p):
            raise BadPath("%s has a character a file name can't hold" % rel)
        if p != p.rstrip(". "):
            raise BadPath("%s has a name ending in a dot or space" % rel)
        if p.split(".")[0].upper() in _DEVICES:
            raise BadPath("%s uses a name Windows keeps for devices (%s)" % (rel, p))
    return parts


def _real(p):
    return os.path.normcase(os.path.realpath(p))


def inside(path, root):
    """Whether `path` (links followed) is `root` or under it."""
    r, p = _real(root), _real(path)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def inside_any(path, roots):
    return any(r and inside(path, r) for r in roots)


def _child(folder, part):
    """`part` in `folder`, matched in any letter case; BadPath when two entries differ only by case."""
    exact = os.path.join(folder, part)
    try:
        names = os.listdir(folder)
    except OSError:
        return exact
    hits = [n for n in names if n.casefold() == part.casefold()]
    if part in hits:
        if len(hits) > 1:
            raise BadPath("%s holds %s in more than one letter case: which one is meant isn't clear"
                          % (folder, part))
        return exact
    if len(hits) > 1:
        raise BadPath("%s holds %s in more than one letter case: which one is meant isn't clear" % (folder, part))
    return os.path.join(folder, hits[0]) if hits else exact


def resolve(root, rel):
    """Where game path `rel` is written under `root`: existing folders (and the file) followed in
    any letter case. BadPath when the path is bad, ambiguous, or leads outside `root`."""
    if not root:
        raise BadPath("no game folder to write %s into" % rel)
    cur = root
    for part in split_rel(rel):
        cur = _child(cur, part)
    if not inside(cur, root):
        raise BadPath("%s leads outside %s (a folder link points elsewhere): not written there" % (rel, root))
    return cur
