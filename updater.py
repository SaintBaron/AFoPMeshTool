"""Updating the add-on: whole releases from SaintBaron's GitHub, installed as one piece.

The check and the download look only at GitHub Releases (never a branch: a branch moves, and can
carry an older or a different line of the add-on), and only when Blender's "Allow Online Access" is
on. A release is installed only when every check passes:

  - the release is newer than the installed add-on;
  - the downloaded zip has the size and SHA-256 GitHub reports for it;
  - the zip holds one add-on folder whose release_manifest.json names the same version as the
    release, and lists every file in the zip with its SHA-256 - no file missing, none extra, none
    different;
  - every Python file in it compiles; no path in it escapes its folder.

It is unpacked beside the installed add-on (a hidden folder Blender doesn't load), then the installed
folder is set aside as the previous version and the new one moved into its place. If that move
fails, the previous version is put straight back. The previous version is kept, so it can be
restored from the panel. Where the move can't happen while Blender runs (Windows can hold a loaded
library), the release stays unpacked and is moved in at the next start, before anything of the
add-on is loaded.

Nothing here touches Blender data from a background thread: the threads only talk to the network
and the file system; the panel reads their results.
"""
import hashlib
import io
import json
import os
import re
import shutil
import threading
import time
import sys
import urllib.error
import urllib.request
import zipfile

REPO = "SaintBaron/AFoPMeshTool"
RELEASES_API = "https://api.github.com/repos/%s/releases/latest" % REPO
RELEASES_PAGE = "https://github.com/%s/releases" % REPO
ASSET_RE = re.compile(r"^AFoPMeshTool-v(\d+)\.(\d+)\.(\d+)\.zip$")
MANIFEST = "release_manifest.json"
MAX_ZIP = 256 * 1024 * 1024
STAGE_PREFIX = ".AFoPMeshTool-staging-"
PREVIOUS = ".AFoPMeshTool-previous"
PENDING = ".AFoPMeshTool-pending.json"

# what the panel shows; written by the worker threads, read on the main thread
state = {"status": None, "error": None, "latest": None, "busy": False, "done": None}
_lock = threading.Lock()


def _set(**kw):
    with _lock:
        state.update(kw)


def install_dir():
    return os.path.dirname(os.path.abspath(__file__))


def addons_dir():
    return os.path.dirname(install_dir())


def online_allowed():
    """Blender's "Allow Online Access" preference (main thread only). True outside Blender."""
    try:
        import bpy
        return bool(bpy.app.online_access)
    except Exception:                          # noqa: BLE001
        return True


# (the fetch itself, run as its own program: Blender's Python making secure connections from a
# background thread can bring Blender down - in Steam's runtime it did - so the thread only waits)
_FETCH = r"""
import sys, urllib.request
url, accept, limit = sys.argv[1], sys.argv[2], int(sys.argv[3])
req = urllib.request.Request(url, headers={"User-Agent": "AFoPMeshTool-updater", "Accept": accept})
with urllib.request.urlopen(req, timeout=30) as r:
    data = r.read(limit + 1)
sys.stdout.buffer.write(data)
"""


def _python():
    """A Python to run the fetch with: Blender's own (sys.executable is it inside Blender, else it is
    in Blender's python folder: sys.prefix), or None."""
    cands = [sys.executable or ""]
    v = "%d.%d" % sys.version_info[:2]
    for d in (os.path.join(sys.prefix, "bin"), sys.prefix):
        cands += [os.path.join(d, n) for n in ("python" + v, "python%d" % sys.version_info[0], "python",
                                                "python.exe", "python%s.exe" % v.replace(".", ""))]
    for exe in cands:
        if exe and os.path.isfile(exe) and os.path.basename(exe).lower().startswith("python"):
            return exe
    return None


def _get_here(url, limit, accept):
    req = urllib.request.Request(url, headers={"User-Agent": "AFoPMeshTool-updater", "Accept": accept})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read(limit + 1)


def _get(url, limit, accept=None):
    accept = accept or "application/octet-stream"
    exe = _python() if threading.current_thread() is not threading.main_thread() else None
    if exe:
        import subprocess
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        p = subprocess.run([exe, "-I", "-c", _FETCH, url, accept, str(limit)], capture_output=True, timeout=90, **kw)
        if p.returncode != 0:
            err = (p.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            last = err[-1] if err else "exit %d" % p.returncode
            if "HTTP Error 404" in last:
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
            raise OSError(last[-200:])
        data = p.stdout
    elif threading.current_thread() is not threading.main_thread():
        # (going online from a thread inside Blender's own process can bring Blender down: no check
        # rather than that)
        raise OSError("couldn't go online safely: Blender's Python wasn't found next to Blender")
    else:
        data = _get_here(url, limit, accept)
    if len(data) > limit:
        raise ValueError("%s is larger than %d bytes" % (url, limit))
    return data


def parse_release(info):
    """GitHub's latest-release JSON -> {"version", "tag", "url", "size", "sha256", "page"} or raise."""
    tag = str(info.get("tag_name") or "")
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", tag)
    if not m:
        raise ValueError("the latest release's tag %r isn't a version (vX.Y.Z)" % tag)
    ver = tuple(int(x) for x in m.groups())
    for a in info.get("assets") or []:
        am = ASSET_RE.match(str(a.get("name") or ""))
        if am and tuple(int(x) for x in am.groups()) == ver:
            dg = str(a.get("digest") or "")
            if not dg.startswith("sha256:"):
                raise ValueError("GitHub gives no SHA-256 for %s" % a.get("name"))
            return {"version": ver, "tag": tag, "url": a.get("browser_download_url"), "size": int(a.get("size") or 0),
                    "sha256": dg.split(":", 1)[1].lower(), "page": info.get("html_url") or RELEASES_PAGE}
    raise ValueError("release %s has no AFoPMeshTool-v%d.%d.%d.zip" % ((tag,) + ver))


def fetch_latest():
    return parse_release(json.loads(_get(RELEASES_API, 4 * 1024 * 1024, "application/vnd.github+json").decode("utf-8")))


def check_async(local_version):
    """Start a background check (call only when online_allowed())."""
    if state["busy"]:
        return
    _set(busy=True, status=None, error=None)

    def run():
        try:
            rel = fetch_latest()
            if rel["version"] > tuple(local_version):
                _set(status="available", latest=rel)
            else:
                _set(status="up_to_date", latest=rel)
        except urllib.error.HTTPError as e:     # (404: no release published yet)
            _set(status="none" if e.code == 404 else None, error=None if e.code == 404 else "GitHub said %s" % e.code)
        except Exception as e:                  # noqa: BLE001
            _set(error=str(e) or type(e).__name__)
        finally:
            _set(busy=False)
    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------------- checking a release zip
def _safe_name(n):
    return not (n.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", n) or ".." in n.replace("\\", "/").split("/"))


def verify_zip(data, expect_version, expect_sha256=None, expect_size=None):
    """Check a release zip completely. -> (top folder name, manifest) or raise ValueError."""
    if expect_size and len(data) != expect_size:
        raise ValueError("download is %d bytes, GitHub says %d" % (len(data), expect_size))
    if expect_sha256 and hashlib.sha256(data).hexdigest() != expect_sha256:
        raise ValueError("download's SHA-256 doesn't match GitHub's")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise ValueError("not a zip: %s" % e)
    names = [i.filename for i in z.infolist() if not i.is_dir()]
    if not names or not all(_safe_name(n) for n in names):
        raise ValueError("zip holds a path outside its folder")
    tops = {n.split("/", 1)[0] for n in names}
    if len(tops) != 1:
        raise ValueError("zip should hold one folder, holds %s" % sorted(tops))
    top = tops.pop()
    try:
        man = json.loads(z.read(top + "/" + MANIFEST).decode("utf-8"))
    except KeyError:
        raise ValueError("zip has no %s" % MANIFEST)
    if tuple(man.get("version") or ()) != tuple(expect_version):
        raise ValueError("zip is version %s, the release says %s" % (man.get("version"), list(expect_version)))
    files = man.get("files") or {}
    inside = {n[len(top) + 1:] for n in names} - {MANIFEST}
    if set(files) != inside:
        miss, extra = sorted(set(files) - inside), sorted(inside - set(files))
        raise ValueError("zip doesn't match its manifest (missing %s, extra %s)" % (miss[:5], extra[:5]))
    for rel, h in files.items():
        b = z.read(top + "/" + rel)
        if hashlib.sha256(b).hexdigest() != h:
            raise ValueError("%s doesn't match its manifest" % rel)
        if rel.endswith(".py"):
            try:
                compile(b, rel, "exec")
            except SyntaxError as e:
                raise ValueError("%s doesn't compile: %s" % (rel, e))
    if "__init__.py" not in files:
        raise ValueError("zip has no __init__.py")
    m = re.search(rb'"version"\s*:\s*\((\d+),\s*(\d+),\s*(\d+)\)', z.read(top + "/__init__.py"))
    if not m or tuple(int(x) for x in m.groups()) != tuple(expect_version):
        raise ValueError("the add-on in the zip doesn't say version %s" % list(expect_version))
    return top, man


def stage(data, top, version, parent=None):
    """Unpack into a hidden folder beside the installed add-on. -> its path."""
    parent = parent or addons_dir()
    dst = os.path.join(parent, STAGE_PREFIX + "%d.%d.%d" % tuple(version))
    shutil.rmtree(dst, ignore_errors=True)
    tmp = dst + ".part"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    z = zipfile.ZipFile(io.BytesIO(data))
    for i in z.infolist():
        if i.is_dir():
            continue
        rel = i.filename[len(top) + 1:]
        out = os.path.join(tmp, *rel.split("/"))
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "wb") as fh:
            fh.write(z.read(i))
        if (i.external_attr >> 16) & 0o111:
            os.chmod(out, 0o755)
    os.replace(tmp, dst)
    return dst


def swap(staged, target=None):
    """Move the installed folder aside as the previous version and the staged one into its place.
    Puts the installed one back if the second move fails. -> (True, None) or (False, reason)."""
    target = target or install_dir()
    prev = os.path.join(os.path.dirname(target), PREVIOUS)
    old = prev + ".old"
    try:
        if os.path.isdir(prev):
            shutil.rmtree(old, ignore_errors=True)
            os.replace(prev, old)              # (the one before is only dropped once the new one is in)
        os.replace(target, prev)
    except OSError as e:
        if os.path.isdir(old) and not os.path.isdir(prev):
            os.replace(old, prev)
        return False, str(e)
    try:
        os.replace(staged, target)
    except OSError as e:
        os.replace(prev, target)               # (put the installed version straight back)
        if os.path.isdir(old):
            os.replace(old, prev)
        return False, str(e)
    shutil.rmtree(old, ignore_errors=True)
    return True, None


def repoint(target, prev):
    """After a swap while Blender runs: the running add-on keeps importing from the kept previous copy
    (its own code) until the restart, so a module it loads later can't come from the new release."""
    t = os.path.normcase(os.path.abspath(target))
    for name, mod in list(sys.modules.items()):
        path = getattr(mod, "__path__", None)
        if not path:
            continue
        new = []
        for p_ in list(path):
            a = os.path.normcase(os.path.abspath(p_))
            new.append(os.path.join(prev, os.path.relpath(p_, target)) if a == t or a.startswith(t + os.sep) else p_)
        try:
            mod.__path__[:] = new
        except TypeError:
            pass


def _pending_path(parent=None):
    return os.path.join(parent or addons_dir(), PENDING)


def finish_pending(target=None):
    """At start-up, before the rest of the add-on loads: move in a release that couldn't be moved in
    while Blender ran. -> (moved, message or None)."""
    target = target or install_dir()
    pp = _pending_path(os.path.dirname(target))
    if not os.path.isfile(pp):
        return False, None
    try:
        with open(pp) as fh:
            info = json.load(fh)
        staged = info["staged"]
        if os.path.dirname(os.path.abspath(staged)) != os.path.dirname(target) or not os.path.isdir(staged):
            raise ValueError("staged release missing")
        ok, why = swap(staged, target)
    except Exception as e:                      # noqa: BLE001
        ok, why = False, str(e)
    try:
        os.remove(pp)
    except OSError:
        pass
    if ok:
        return True, "AFoP Mesh Tool %s was moved into place: restart Blender once more to load it" % info.get("version")
    return False, "AFoP Mesh Tool: the downloaded release couldn't be moved into place (%s); the installed version is unchanged" % why


def install_async(rel):
    """Download, check, unpack and move in a release (rel from fetch_latest), in the background."""
    if state["busy"]:
        return
    _set(busy=True, error=None, done=None)

    def run():
        try:
            data = _get(rel["url"], MAX_ZIP)
            top, _man = verify_zip(data, rel["version"], rel["sha256"], rel["size"])
            staged = stage(data, top, rel["version"])
            target = install_dir()
            ok, why = swap(staged, target)
            v = "%d.%d.%d" % tuple(rel["version"])
            if ok:
                repoint(target, os.path.join(os.path.dirname(target), PREVIOUS))
                _set(done="Updated to %s: restart Blender to use it. The version before is kept and can be restored." % v,
                     status="installed")
            else:
                with open(_pending_path(), "w") as fh:
                    json.dump({"staged": staged, "version": v, "when": time.time()}, fh)
                _set(done="%s is downloaded and checked; it moves into place when Blender next starts (%s). "
                          "Restart Blender twice to use it." % (v, why), status="pending")
        except Exception as e:                  # noqa: BLE001
            _set(error="Update not installed: %s. Nothing was changed." % (str(e) or type(e).__name__))
        finally:
            _set(busy=False)
    threading.Thread(target=run, daemon=True).start()


def previous_version(parent=None):
    """The kept previous version's number, or None."""
    p = os.path.join(parent or addons_dir(), PREVIOUS, "__init__.py")
    try:
        with open(p, encoding="utf-8", errors="ignore") as fh:
            m = re.search(r'"version"\s*:\s*\((\d+),\s*(\d+),\s*(\d+)\)', fh.read(8192))
        return tuple(int(x) for x in m.groups()) if m else None
    except OSError:
        return None


def restore_previous(target=None):
    """Swap the kept previous version back in (the current one becomes the kept one)."""
    target = target or install_dir()
    prev = os.path.join(os.path.dirname(target), PREVIOUS)
    if not os.path.isdir(prev):
        return False, "no previous version kept"
    back = prev + ".back"
    shutil.rmtree(back, ignore_errors=True)
    try:
        os.replace(prev, back)
    except OSError as e:
        return False, str(e)
    ok, why = swap(back, target)
    if ok:
        repoint(target, prev)
    else:
        try:
            os.replace(back, prev)
        except OSError:
            pass
    return ok, why


# ---------------------------------------------------------------------- building a release
def write_manifest(folder, version):
    """Release tooling: list every file of the add-on folder with its SHA-256 (run when building)."""
    files = {}
    for r, ds, fs in os.walk(folder):
        ds[:] = [d for d in ds if d != "__pycache__" and not d.startswith(".")]
        for f in fs:
            if f == MANIFEST or f.endswith((".pyc", ".bak")):
                continue
            p = os.path.join(r, f)
            with open(p, "rb") as fh:
                files[os.path.relpath(p, folder).replace(os.sep, "/")] = hashlib.sha256(fh.read()).hexdigest()
    with open(os.path.join(folder, MANIFEST), "w") as fh:
        json.dump({"version": list(version), "files": dict(sorted(files.items()))}, fh, indent=1)
    return files
