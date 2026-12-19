"""All-or-nothing file changes for an operation (an export): a journal on disk.

Before an operation first changes a file, the file's original bytes are copied into the journal (or
its absence is noted), and the journal is written to disk before the change goes ahead. Then:

  commit()    - the operation's files stay as written; the journal is deleted.
  rollback()  - every file it changed gets its original bytes back, every file it made is removed,
                most recent first; the journal is deleted.

If Blender stops mid-operation, the journal stays on disk: pending() lists it and recover() restores
the files (or keeps them as they are). This is not the user's .bak (the first-version copy the tool
keeps beside a file): that is a file like any other here, made or left alone with the rest.

Changes are seen as they happen: while watch() is active, opening a file to write (any of w a x +),
os.replace / os.rename / os.remove / os.unlink and shutil's copies note the file first. Only the
thread that started the watch is watched (the file-list builder and other background work are
not part of an export), and folders given as `exclude` (temporary files, the journal itself, the
tool's settings and file lists) are never noted.
"""
import builtins
import io
import json
import os
import shutil
import threading
import time
import uuid

JOURNAL = "journal.json"


def _norm(p):
    return os.path.normcase(os.path.abspath(os.fspath(p)))


class Transaction:
    def __init__(self, root, label, exclude=(), include=()):
        self.root = root
        self.id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
        self.dir = os.path.join(root, self.id)
        self.label = label
        self.entries = []                      # [{"path", "backup" (or None: the file didn't exist)}]
        self._seen = set()
        self._exclude = [_norm(x) for x in exclude if x] + [_norm(self.dir)]
        self._include = [_norm(x) for x in include if x]     # (folders watched even inside an excluded one)
        self._thread = None
        self._saved = None
        self.closed = False
        os.makedirs(self.dir)
        self._write_journal()

    # ---- the journal
    def _write_journal(self):
        tmp = os.path.join(self.dir, JOURNAL + ".tmp")
        with _real_open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"label": self.label, "started": time.time(), "entries": self.entries}, fh)
            fh.flush()
            os.fsync(fh.fileno())
        _real_replace(tmp, os.path.join(self.dir, JOURNAL))

    def _excluded(self, n):
        if n == _norm(self.dir) or n.startswith(_norm(self.dir) + os.sep):
            return True
        if any(n.startswith(x + os.sep) for x in self._include):
            return False
        return any(n == x or n.startswith(x + os.sep) for x in self._exclude)

    def record(self, path):
        """Note a file before it is first changed (its original bytes, or that it didn't exist)."""
        if self.closed:
            return
        n = _norm(path)
        if n in self._seen or self._excluded(n):
            return
        self._seen.add(n)
        backup = None
        if os.path.isfile(n):
            backup = os.path.join(self.dir, "%04d" % len(self.entries))
            _real_copyfile(n, backup)
        elif os.path.exists(n):
            return                             # (a folder: not a file to put back)
        self.entries.append({"path": n, "backup": backup})
        self._write_journal()

    def summary(self):
        """What the operation did to each file it touched, before it is committed:
        {"new": [...], "replaced": [...], "unchanged": [...], "removed": [...]} (temporary files that
        came and went are left out)."""
        out = {"new": [], "replaced": [], "unchanged": [], "removed": []}
        for e in self.entries:
            p, b = e["path"], e["backup"]
            now = os.path.isfile(p)
            if b is None:
                if now:
                    out["new"].append(p)
                continue
            if not now:
                out["removed"].append(p)
                continue
            try:
                same = os.path.getsize(p) == os.path.getsize(b) and _same(p, b)
            except OSError:
                same = False
            out["unchanged" if same else "replaced"].append(p)
        return out

    def touched(self):
        return [e["path"] for e in self.entries]

    # ---- the end of the operation
    def commit(self):
        self.unwatch()
        self.closed = True
        shutil.rmtree(self.dir, ignore_errors=True)

    def rollback(self):
        """Put every file back as it was. -> [paths that couldn't be put back] (empty: all of them)."""
        self.unwatch()
        self.closed = True
        bad = restore_entries(self.entries)
        if not bad:
            shutil.rmtree(self.dir, ignore_errors=True)
        return bad

    # ---- watching
    def watch(self):
        """Note files as the operation changes them (this thread only), until unwatch()."""
        if self._saved is not None:
            return self
        self._thread = threading.current_thread()
        t = self

        def mine():
            return threading.current_thread() is t._thread and not t.closed

        def w_open(file, mode="r", *a, **k):
            if mine() and isinstance(file, (str, bytes, os.PathLike)) and any(c in mode for c in "wax+"):
                t.record(file)
            return _real_open(file, mode, *a, **k)

        _WR = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

        def w_osopen(path, flags, *a, **k):    # (tempfile.mkstemp's files too: made here, so removed on rollback)
            if mine() and flags & _WR and isinstance(path, (str, bytes, os.PathLike)):
                t.record(path)
            return _real_osopen(path, flags, *a, **k)

        def w_replace(src, dst, *a, **k):
            if mine():
                t.record(dst)
                t.record(src)
            return _real_replace(src, dst, *a, **k)

        def w_rename(src, dst, *a, **k):
            if mine():
                t.record(dst)
                t.record(src)
            return _real_rename(src, dst, *a, **k)

        def w_remove(path, *a, **k):
            if mine():
                t.record(path)
            return _real_remove(path, *a, **k)

        def w_copy(fn):
            def c(src, dst, *a, **k):
                if mine():
                    d = os.path.join(dst, os.path.basename(src)) if os.path.isdir(dst) else dst
                    t.record(d)
                return fn(src, dst, *a, **k)
            return c

        self._saved = (builtins.open, io.open, os.replace, os.rename, os.remove, os.unlink,
                       shutil.copyfile, shutil.copy, shutil.copy2, os.open)
        builtins.open = io.open = w_open
        os.open = w_osopen
        os.replace, os.rename = w_replace, w_rename
        os.remove = os.unlink = w_remove
        shutil.copyfile, shutil.copy, shutil.copy2 = w_copy(_real_copyfile), w_copy(_real_copy), w_copy(_real_copy2)
        return self

    def unwatch(self):
        if self._saved is None:
            return
        (builtins.open, io.open, os.replace, os.rename, os.remove, os.unlink,
         shutil.copyfile, shutil.copy, shutil.copy2, os.open) = self._saved
        self._saved = None

    def __enter__(self):
        return self.watch()

    def __exit__(self, et, ev, tb):
        if not self.closed:                    # (an exception leaves the operation undone)
            self.rollback()
        return False


_real_open = builtins.open
_real_osopen = os.open
_real_replace = os.replace
_real_rename = os.rename
_real_remove = os.remove
_real_copyfile = shutil.copyfile
_real_copy = shutil.copy
_real_copy2 = shutil.copy2


def _same(a, b):
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            x, y = fa.read(1 << 20), fb.read(1 << 20)
            if x != y:
                return False
            if not x:
                return True


def restore_entries(entries):
    """Most recent first: original bytes back, files the operation made removed."""
    bad = []
    for e in reversed(entries):
        p, b = e["path"], e.get("backup")
        try:
            if b:
                d = os.path.dirname(p)
                os.makedirs(d, exist_ok=True)
                tmp = p + ".afop-restore"
                _real_copyfile(b, tmp)
                _real_replace(tmp, p)
            elif os.path.isfile(p):
                _real_remove(p)
        except OSError:
            bad.append(p)
    return bad


def pending(root):
    """Journals left by operations that didn't finish: [{"id", "label", "started", "files", "dir"}]."""
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for n in names:
        j = os.path.join(root, n, JOURNAL)
        try:
            with _real_open(j, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        out.append({"id": n, "label": d.get("label", ""), "started": d.get("started", 0),
                    "files": [e["path"] for e in d.get("entries", [])], "dir": os.path.join(root, n),
                    "entries": d.get("entries", [])})
    return out


def recover(root, jid, restore=True):
    """Finish an interrupted operation: put its files back (restore) or keep them as they are.
    -> [paths that couldn't be put back]."""
    for p in pending(root):
        if p["id"] == jid:
            bad = restore_entries(p["entries"]) if restore else []
            if not bad:
                shutil.rmtree(p["dir"], ignore_errors=True)
            return bad
    return []
