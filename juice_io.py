"""juice_io.py - reading and editing a graph object's .juice (its GraphObjectExtraData). [AFoP Mesh Tool]

A binjuice file is NUL-separated tokens: 'binjuice', a number, 'include' + a .fruit path, then
'GraphObjectExtraData myExtraData {' and the body - 'key value' pairs and nested blocks ('Name {' or
'Name Id {'). Empty tokens are the layout of the text it was compiled from (a string's closing quote,
then one per line break or tab), and are kept exactly, so a file saved without changes is the same
bytes. A string token starts with '"' and the empty token after it stands for the closing quote.

The number after 'binjuice' is the size of the loaded data: 1128, plus per element 416 for a
PhysFileDescription, 432 a FragmentDescription, 80 an extension-data entry, 192 a ScatterCollider,
80 a ScatterColliderCollector, 208 a CoverVolume / WallComponent, 176 a GearCoverageDescription,
648 an InteractionDataDescription, 100 a RoomDataFileDescription, 120 a wall graph, 80 a shape
(exact for 22,687 of the game's 22,691 graph juices). Editing values never changes it: only adding
or removing elements would, and this editor changes values only.

What a juice says follows from the graph: the physics files its Collision nodes use (each entry is
a Collision node's physFilename and meshName), whether it holds capsules (scatter collider
collectors), runs on the server, and so on. A graph with no content of its own (a selector that
only picks other graphs) carries myIsValid FALSE. Gear and weapon graphs mostly carry the default:
the six flags FALSE and myIsValid TRUE.
"""
from __future__ import annotations

import os
import re

_NUM = re.compile(r"^-?\d+(\.\d+)?([eE][-+]?\d+)?$")

# the 321-byte default most gear and weapon graphs carry (six flags FALSE, myIsValid TRUE)
DEFAULT_GEAR = bytes.fromhex(
    "62696e6a75696365003131323800696e636c75646500736e6f7764726f702f6d6f64756c65732f636f72652f67726170"
    "686f626a6563742f67726170686f626a6563745f6578747261646174612e66727569740000000047726170684f626a65"
    "6374457874726144617461006d7945787472614461746100007b0000006d79497356616c696400545255450000006d79"
    "52756e47726170684f6e5365727665720046414c53450000006d79436f6e7461696e7343617073756c65730046414c53"
    "450000006d7953686f756c644c6f616453636174746572436f6c6c696465727346726f6d47726170684f626a65637400"
    "46414c53450000006d79436f6e7461696e734e61764d65736853696c686f7565747465730046414c53450000006d7943"
    "6f6e7461696e734d616e75616c4e61764c696e6b0046414c534500007d00000000")


class JuiceError(ValueError):
    pass


class Juice:
    def __init__(self, data):
        if not data.startswith(b"binjuice\x00"):
            raise JuiceError("not a binjuice file")
        self.toks = data.split(b"\x00")
        self._parse()

    # -- reading --------------------------------------------------------------------------------
    def _parse(self):
        """Every 'key value' pair: [(token index of the value, path, key, kind)]."""
        live = [i for i, t in enumerate(self.toks) if t != b""]
        tok = lambda k: self.toks[live[k]].decode("utf-8", "surrogateescape")
        self.number_at = live[1] if len(live) > 1 else None
        k = 2
        while k + 1 < len(live) and tok(k) == "include":
            k += 2
        self.root = ""
        if k + 2 < len(live) and tok(k + 2) == "{":
            self.root = tok(k) + " " + tok(k + 1)
            k += 3
        self.fields = []
        stack = []
        n = len(live)
        while k < n:
            t = tok(k)
            if t == "}":
                if stack:
                    stack.pop()
                k += 1
                continue
            if k + 1 < n and tok(k + 1) == "{":
                stack.append(t)
                k += 2
                continue
            if k + 2 < n and tok(k + 2) == "{":
                stack.append("%s %s" % (t, tok(k + 1)))
                k += 3
                continue
            if k + 1 < n:
                v = tok(k + 1)
                kind = ("bool" if v in ("TRUE", "FALSE") else "str" if v.startswith('"')
                        else "num" if _NUM.match(v) else "word")
                self.fields.append((live[k + 1], " / ".join(stack), t, kind))
                k += 2
            else:
                k += 1

    @property
    def number(self):
        try:
            return int(self.toks[self.number_at])
        except (TypeError, ValueError):
            return None

    def value(self, idx):
        v = self.toks[idx].decode("utf-8", "surrogateescape")
        return v[1:] if v.startswith('"') else v

    def items(self):
        """[(token index, path, key, shown value, kind)]"""
        return [(i, p, k, self.value(i), kind) for i, p, k, kind in self.fields]

    # -- editing --------------------------------------------------------------------------------
    def set(self, idx, text):
        """Change one value (a bool, number, string or word), keeping its kind."""
        kind = next((kd for i, _p, _k, kd in self.fields if i == idx), None)
        if kind is None:
            raise JuiceError("no such value")
        text = str(text).strip() if kind != "str" else str(text)
        if "\x00" in text:
            raise JuiceError("a value can't hold a NUL")
        if kind == "bool":
            up = text.upper()
            if up not in ("TRUE", "FALSE"):
                raise JuiceError("TRUE or FALSE")
            new = up
        elif kind == "num":
            if not _NUM.match(text):
                raise JuiceError("a number")
            new = text
        elif kind == "str":
            new = '"' + text
        else:
            if not text or any(c.isspace() for c in text) or text in ("{", "}"):
                raise JuiceError("one word")
            new = text
        self.toks[idx] = new.encode("utf-8", "surrogateescape")

    def data(self):
        return b"\x00".join(self.toks)


def read(path):
    with open(path, "rb") as fh:
        return Juice(fh.read())


def save(juice, path):
    """Writes it safely: the new bytes are read back as a juice first, the first replaced version is
    kept as .bak (an existing .bak is never overwritten), and the file is replaced in one step from a
    temporary file beside it, so a failure leaves the old file whole."""
    import shutil
    import tempfile
    data = juice.data()
    Juice(data)                                # (raises if what would be written doesn't read back)
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    if os.path.isfile(path) and not os.path.isfile(path + ".bak"):
        shutil.copy2(path, path + ".bak")
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return path
