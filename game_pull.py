"""Pulling files straight out of the installed game, so nothing has to be exported by hand first.

How it is put together - and what is NOT in this add-on:

  * The archive's layout is read by sdf_archive.py (the reader shared with Pandora Paint).
  * The archive is encrypted. The decryption is done by the user's own Tsaheylu Extractor:
    the user points at the folder they installed it in, and its sdf_reader's two decryption
    functions are loaded from there at run time. Without that folder nothing here can read the
    game.
  * Oodle (the game's compressor) is decoded by pp_ooz: a small open-source library (MIT, the
    `oozextract` crate behind a C function; source in native/pp_ooz), bundled for Linux, Windows
    and macOS (native/<system>/). No oo2core DLL is ever loaded - not the game's, not the
    extractor's.

What it does: keeps a list of the game's files (built once per game version: slow, because the
extractor's Python decrypts the whole file table), and writes any of them - the exact game
bytes - into the user's folder of loose game files, at the path the game has it. A file that
is already there is never replaced.

No bpy in here (game_ui.py is the Blender side).
"""
from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import re
import sqlite3
import sys
import threading
import types

from . import sdf_archive

PACK_TOC = ("sdf", "pc", "data", "sdf.sdftoc")
BASE_PACK = "rogue"                    # the base game's archive set; DLC packs are dlc1, dlc2...
REQUIRED_READER_FILES = ("sdf_reader.py", "sdf_toc.py")   # (what makes a folder an extractor)
INDEX_VERSION = 1
PP_OOZ_ABI = 1


class PullError(RuntimeError):
    """Something the user can act on (shown as it is)."""


class Cancelled(PullError):
    """The user stopped it."""


# ---- settings: {"extractor": folder, "game": folder, "out": folder, "oodle": file or folder} -------
# (filled and saved by game_ui from the tool's settings file)
SETTINGS = {"extractor": "", "game": "", "out": "", "oodle": ""}
INDEX_DIR = [""]        # where the file list is kept (Blender's config folder)


# ---- folders ----------------------------------------------------------------------------------------
def _ci_path(base, *parts):
    """base/parts..., each part matched whatever its letter case (Linux, Proton prefixes)."""
    p = base
    for part in parts:
        exact = os.path.join(p, part)
        if os.path.exists(exact):
            p = exact
            continue
        try:
            match = next((n for n in os.listdir(p) if n.lower() == part.lower()), None)
        except OSError:
            return None
        if match is None:
            return None
        p = os.path.join(p, match)
    return p


def _pack_toc(folder):
    t = _ci_path(folder, *PACK_TOC)
    return t if t and os.path.isfile(t) else None


def game_packs(root):
    """[(pack, toc path)] of an install (<root>/<pack>/sdf/pc/data/sdf.sdftoc), base game first."""
    if not root or not os.path.isdir(root):
        return []
    own = _pack_toc(root)
    if own:
        return [(os.path.basename(os.path.normpath(root)), own)]
    out = []
    try:
        names = os.listdir(root)
    except OSError:
        return []
    for n in names:
        sub = os.path.join(root, n)
        toc = _pack_toc(sub) if os.path.isdir(sub) else None
        if toc:
            out.append((n, toc))
    out.sort(key=lambda t: (t[0].lower() != BASE_PACK, t[0].lower()))
    return out


def resolve_game_dir(d):
    """The install root for whatever folder in (or just above) the game was picked; '' if none."""
    if not d or not os.path.isdir(d):
        return ""
    cur = os.path.abspath(d)
    for _ in range(6):
        if game_packs(cur):
            if _pack_toc(cur):          # one pack folder: its parent, so that DLC packs come too
                parent = os.path.dirname(cur)
                if game_packs(parent) and not _pack_toc(parent):
                    return parent
            return cur
        nxt = os.path.dirname(cur)
        if nxt == cur:
            break
        cur = nxt
    try:
        for n in sorted(os.listdir(d)):
            c = os.path.join(d, n)
            if os.path.isdir(c) and game_packs(c) and not _pack_toc(c):
                return c
    except OSError:
        pass
    return ""


def is_extractor_dir(d):
    return bool(d) and all(os.path.isfile(os.path.join(d, f)) for f in REQUIRED_READER_FILES)


def resolve_extractor_dir(d):
    """The folder holding the extractor's reader for whatever was picked: that folder, one inside
    it, or the one it is in; '' if none."""
    if not d or not os.path.isdir(d):
        return ""
    if is_extractor_dir(d):
        return d
    parent = os.path.dirname(os.path.abspath(d))
    if is_extractor_dir(parent):
        return parent
    try:
        for n in sorted(os.listdir(d)):
            c = os.path.join(d, n)
            if os.path.isdir(c):
                if is_extractor_dir(c):
                    return c
                try:
                    for m in sorted(os.listdir(c)):
                        cc = os.path.join(c, m)
                        if os.path.isdir(cc) and is_extractor_dir(cc):
                            return cc
                except OSError:
                    pass
    except OSError:
        pass
    return ""


def extractor_game_dir(extractor):
    """The game folder the extractor itself is set up with (its settings.json), or ''."""
    try:
        with open(os.path.join(extractor, "settings.json"), encoding="utf-8") as f:
            data = json.load(f)
        return resolve_game_dir(str(data.get("afop_dir") or "")) if isinstance(data, dict) else ""
    except (OSError, ValueError):
        return ""


# ---- finding things without being told (as Pandora Paint does) ---------------------------------------
def _home(*parts):
    return os.path.join(os.path.expanduser("~"), *parts)


def pandora_paint_settings():
    """Pandora Paint's own setup, if it is installed here: {"extractor", "game", "oodle"} (only the
    folders - read from its config.json, nothing is written to it)."""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or _home("AppData", "Roaming")
    elif sys.platform == "darwin":
        base = _home("Library", "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or _home(".config")
    d = os.path.join(base, "PandoraPaint")
    try:
        with open(os.path.join(d, ".config_location"), encoding="utf-8") as f:
            loc = f.read().strip()
        if loc and os.path.isdir(loc):
            d = loc
    except OSError:
        pass
    try:
        with open(os.path.join(d, "config.json"), encoding="utf-8") as f:
            src = json.load(f).get("source") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    return {"extractor": str(src.get("extractor_dir") or ""), "game": str(src.get("game_dir") or ""),
            "oodle": str(src.get("oodle_path") or "")}


def _listdir(d):
    try:
        return sorted(os.listdir(d)) if d else []
    except OSError:
        return []


def find_extractor_dirs():
    """Tsaheylu Extractor folders in the usual places (Desktop, Downloads, Documents, home, one
    folder deep), Pandora Paint's first."""
    cands = [pandora_paint_settings().get("extractor", "")]
    roots = [_home("Desktop"), _home("Downloads"), _home("Documents"), _home()]
    if os.name == "nt":
        roots += [os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", "")]
    for r in list(roots):
        roots += [os.path.join(r, n) for n in _listdir(r) if n.lower() in ("modding", "mods", "avatar", "tools", "afop")]
    for r in roots:
        for n in _listdir(r):
            if "tsaheylu" in n.lower():
                cands.append(os.path.join(r, n))
    out = []
    for c in cands:
        r = resolve_extractor_dir(c) if c else ""
        if r and r not in out:
            out.append(r)
    return out


def _steam_libraries():
    if os.name == "nt":
        roots = [os.path.join(os.environ.get(v, ""), "Steam") for v in ("ProgramFiles(x86)", "ProgramFiles")]
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
                roots.insert(0, winreg.QueryValueEx(k, "SteamPath")[0])
        except OSError:
            pass
    elif sys.platform == "darwin":
        roots = [_home("Library", "Application Support", "Steam")]
    else:
        roots = [_home(".local", "share", "Steam"), _home(".steam", "steam"), _home(".steam", "root"),
                 _home(".var", "app", "com.valvesoftware.Steam", ".local", "share", "Steam")]
    libs = []
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        libs.append(root)
        try:
            with open(os.path.join(root, "steamapps", "libraryfolders.vdf"), encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        libs += [m.replace("\\\\", "\\") for m in re.findall(r'"path"\s+"([^"]+)"', text)]
    seen, out = set(), []
    for p in libs:
        k = os.path.normcase(os.path.realpath(p))
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def find_game_dirs():
    """Installs of the game: Pandora Paint's, the extractors' own, then Steam libraries, Ubisoft
    Connect (and its Proton / Wine prefixes) and Heroic / Epic."""
    import glob
    cands = [pandora_paint_settings().get("game", "")]
    cands += [extractor_game_dir(e) for e in find_extractor_dirs()]
    libs = _steam_libraries()
    parents = [os.path.join(lib, "steamapps", "common") for lib in libs]
    rel = ("Ubisoft", "Ubisoft Game Launcher", "games")
    if os.name == "nt":
        parents += [os.path.join(os.environ.get("ProgramFiles(x86)", ""), *rel),
                    os.path.join(os.environ.get("ProgramFiles", ""), "Epic Games")]
    else:
        pfx = ["drive_c", "Program Files (x86)", *rel]
        parents += glob.glob(_home(".wine", *pfx)) + glob.glob(_home("Games", "*", *pfx)) + [_home("Games", "Heroic")]
        for lib in libs:
            parents += glob.glob(os.path.join(lib, "steamapps", "compatdata", "*", "pfx", *pfx))
    for par in parents:
        names = _listdir(par)
        names.sort(key=lambda n: not any(k in n.lower() for k in ("avatar", "pandora", "afop")))
        cands += [os.path.join(par, n) for n in names]
    out = []
    for c in cands:
        r = resolve_game_dir(c) if c else ""
        if r and r not in out:
            out.append(r)
    return out


def find_pp_ooz_dirs():
    """Folders with the pp_ooz library for this system: a Pandora Paint install in the usual places."""
    out = []
    pp = pandora_paint_settings().get("oodle", "")
    roots = [_home("Desktop"), _home("Downloads"), _home("Documents"), _home()]
    for r in list(roots):
        roots += [os.path.join(r, n) for n in _listdir(r) if n.lower() in ("modding", "mods", "avatar", "tools", "afop")]
    cands = [os.path.dirname(pp) if os.path.isfile(pp) else pp]
    for r in roots:
        for n in _listdir(r):
            if "pandorapaint" in n.lower().replace(" ", "").replace("_", "").replace("-", ""):
                p = os.path.join(r, n)
                cands += [p] + [os.path.join(p, m) for m in _listdir(p) if os.path.isdir(os.path.join(p, m))]
    for c in cands:
        if c and any(os.path.isfile(os.path.join(c, n)) for n in _pp_ooz_names()) and c not in out:
            out.append(c)
    return out


def detect():
    """Fills in whatever isn't set from what can be found (Pandora Paint's setup, the usual
    folders, the game launchers' libraries). -> the settings that were filled: {key: folder}."""
    got = {}
    if not resolve_extractor_dir(SETTINGS.get("extractor") or ""):
        e = find_extractor_dirs()
        if e:
            got["extractor"] = e[0]
    if not resolve_game_dir(SETTINGS.get("game") or ""):
        ex = got.get("extractor") or resolve_extractor_dir(SETTINGS.get("extractor") or "")
        g = extractor_game_dir(ex) if ex else ""
        if not g:
            found = find_game_dirs()
            g = found[0] if found else ""
        if g:
            got["game"] = g
    if not pp_ooz_candidates():
        o = find_pp_ooz_dirs()
        if o:
            got["oodle"] = o[0]
    SETTINGS.update(got)
    return got


# ---- Oodle: pp_ooz ----------------------------------------------------------------------------------
def _pp_ooz_names():
    if os.name == "nt":
        return ("pp_ooz.dll",)
    return ("libpp_ooz.dylib",) if sys.platform == "darwin" else ("libpp_ooz.so",)


def native_dir_name():
    """The add-on's native/ sub-folder for this system: linux-x86_64, linux-aarch64,
    windows-x86_64, windows-arm64 or macos-universal2 (Intel and Apple silicon in one file)."""
    import platform
    m = platform.machine().lower()
    arm = m in ("arm64", "aarch64")
    if sys.platform == "darwin":
        return "macos-universal2"
    if os.name == "nt":
        return "windows-arm64" if arm else "windows-x86_64"
    return "linux-aarch64" if arm else "linux-x86_64"


def pp_ooz_candidates():
    """Where pp_ooz can be: the file or folder the user pointed at, the add-on's own native/<system>
    folder (it ships Linux, Windows and macOS builds), then a local `cargo build --release` of
    native/pp_ooz."""
    here = os.path.dirname(os.path.abspath(__file__))
    out = []
    user = SETTINGS.get("oodle") or ""
    if user and os.path.isfile(user):
        out.append(user)
    roots = [user if os.path.isdir(user) else "", os.path.join(here, "native", native_dir_name()),
             os.path.join(here, "native"), os.path.join(here, "native", "pp_ooz", "target", "release")]
    for r in roots:
        for n in _pp_ooz_names():
            c = os.path.join(r, n) if r else ""
            if c and os.path.isfile(c) and c not in out:
                out.append(c)
    return out


class PpOoz:
    """pp_ooz: decodes every Oodle LZ codec, never writes outside the output buffer, returns an
    error code instead of crashing on bad data, and may be called from several threads."""

    _ERRORS = {-1: "bad arguments", -2: "data didn't decode", -3: "decoded to the wrong size",
               -4: "decoder error"}

    def __init__(self, path=None):
        cands = [path] if path else pp_ooz_candidates()
        if not cands:
            raise PullError(
                "No Oodle decoder for this system (%s). The add-on ships pp_ooz for Linux, Windows "
                "and macOS; for anything else build native/pp_ooz with cargo, or point 'Oodle "
                "decoder' at a folder that has %s." % (native_dir_name(), _pp_ooz_names()[0]))
        errs = []
        for c in cands:
            try:
                lib = ctypes.CDLL(c)
                abi = lib.pp_ooz_abi
                abi.restype = ctypes.c_uint32
                if abi() != PP_OOZ_ABI:
                    raise OSError("ABI %d, expected %d" % (abi(), PP_OOZ_ABI))
                fn = lib.pp_ooz_decompress
            except (OSError, AttributeError) as e:
                errs.append("%s: %s" % (c, e))
                continue
            fn.restype = ctypes.c_int64
            fn.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
            self._fn = fn
            self.path = c
            self.label = "pp_ooz (%s)" % c
            return
        raise PullError("The Oodle decoder (pp_ooz) didn't load: " + "; ".join(errs))

    def decompress(self, src, out_size):
        src = bytes(src)
        ob = ctypes.create_string_buffer(out_size)
        r = self._fn(src, len(src), ob, out_size)
        if r != out_size:
            raise ValueError("pp_ooz: %s (%d bytes expected)"
                             % (self._ERRORS.get(r, "returned %d" % r), out_size))
        return ob.raw


class _NoOodle:
    label = "none"

    def __init__(self, why):
        self.why = why

    def decompress(self, src, out_size):
        raise PullError(self.why)


# ---- the extractor's decryption, loaded from the user's folder ------------------------------------
def _import_module(name, folder):
    """`folder`/`name`.py imported on its own, under a name of its own (so an extractor module can
    never stand in for one of Blender's or the add-on's)."""
    spec = importlib.util.spec_from_file_location("tsaheylu_" + name, os.path.join(folder, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod            # (dataclasses look their module up in sys.modules)
    saved_path = list(sys.path)
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    finally:
        sys.path[:] = saved_path            # (a module that puts its folder on sys.path is undone)
    return mod


class ExtractorCipher:
    """The archive's decryption: the user's Tsaheylu Extractor's own functions. Nothing of it is
    copied; the values it works with never leave its code."""

    def __init__(self, rdr, folder):
        self._rdr = rdr
        self.label = "Tsaheylu Extractor (%s)" % folder
        # (its set-up is the same for every stream: worked out once, not per 64 KiB page -
        # memoised on the loaded module itself)
        ks = getattr(rdr, "_be910", None)
        if ks is not None and not getattr(ks, "_amt_cached", False):
            memo = {}

            def cached(seed, _f=ks):
                if seed not in memo:
                    memo[seed] = _f(seed)
                return memo[seed]

            cached._amt_cached = True
            rdr._be910 = cached

    def decrypt_file_table(self, ct, progress=None):
        return self._rdr.decrypt_file_table(ct, progress=progress)

    def decrypt_stream(self, ct):
        return self._rdr._des_cfb_decrypt_page(ct)


_readers = {}
_readers_lock = threading.Lock()


def load_cipher(folder):
    """The cipher of the extractor in `folder` (loaded once)."""
    if not is_extractor_dir(folder):
        raise PullError("No Tsaheylu Extractor was found in %s (its sdf_reader.py and sdf_toc.py "
                        "should be there)." % (folder or "the folder given"))
    key = os.path.normcase(os.path.realpath(folder))
    with _readers_lock:
        if key in _readers:
            return _readers[key]
        names = ("frozen_paths", "sdf_toc", "sdf_reader")
        saved_mods = {n: sys.modules.get(n) for n in names}
        saved_path = list(sys.path)
        try:
            # sdf_reader asks frozen_paths where "the tool" lives and imports sdf_toc from there
            fp = types.ModuleType("frozen_paths")
            fp.IS_FROZEN, fp.TOOL_DIR = False, folder
            sys.modules["frozen_paths"] = fp
            sys.modules["sdf_toc"] = _import_module("sdf_toc", folder)
            rdr = _import_module("sdf_reader", folder)
            for attr in ("decrypt_file_table", "_des_cfb_decrypt_page"):
                if not callable(getattr(rdr, attr, None)):
                    raise PullError("This Tsaheylu Extractor version's reader isn't supported "
                                    "(sdf_reader.%s is missing)." % attr)
        except PullError:
            raise
        except Exception as e:              # noqa: BLE001
            raise PullError("The extractor's archive reader didn't load: %s" % e) from e
        finally:
            sys.path[:] = saved_path
            for n, m in saved_mods.items():
                if m is None:
                    sys.modules.pop(n, None)
                else:
                    sys.modules[n] = m
        c = ExtractorCipher(rdr, folder)
        _readers[key] = c
        return c


# ---- the file list --------------------------------------------------------------------------------
def norm(rel):
    return re.sub(r"/+", "/", str(rel).replace("\\", "/")).strip("/").lower()


def index_path():
    return os.path.join(INDEX_DIR[0] or os.path.expanduser("~"), "afop_mesh_tool_game_files.sqlite")


def toc_id(toc_path):
    st = os.stat(toc_path)
    return "%d:%d" % (st.st_size, st.st_mtime_ns)


def _db():
    con = sqlite3.connect(index_path(), timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS packs (pack TEXT PRIMARY KEY, toc TEXT, toc_id TEXT, "
                "version INTEGER, dds BLOB)")
    con.execute("CREATE TABLE IF NOT EXISTS files (low TEXT PRIMARY KEY, name TEXT, pack TEXT, "
                "dds_index INTEGER, slices TEXT)")
    return con


def game_dir():
    g = resolve_game_dir(SETTINGS.get("game") or "")
    if not g:
        g = extractor_game_dir(resolve_extractor_dir(SETTINGS.get("extractor") or ""))
    return g


def state():
    """Where things stand, for the panel: {"extractor", "game", "packs", "indexed", "stale",
    "files", "oodle", "ready", "why"}."""
    ex = resolve_extractor_dir(SETTINGS.get("extractor") or "")
    g = game_dir()
    packs = game_packs(g)
    out = {"extractor": ex, "game": g, "packs": [p for p, _t in packs], "indexed": [], "stale": [],
           "files": 0, "oodle": "", "ready": False, "why": ""}
    try:
        out["oodle"] = PpOoz().path
    except PullError:
        out["oodle"] = ""
    if os.path.isfile(index_path()):
        try:
            con = _db()
            have = {r[0]: (r[1], r[2]) for r in con.execute("SELECT pack, toc_id, version FROM packs")}
            out["files"] = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            con.close()
            for p, toc in packs:
                if p in have and have[p] == (toc_id(toc), INDEX_VERSION):
                    out["indexed"].append(p)
                else:
                    out["stale"].append(p)
        except (sqlite3.Error, OSError):
            out["stale"] = [p for p, _t in packs]
    else:
        out["stale"] = [p for p, _t in packs]
    if not ex:
        out["why"] = "Point at your Tsaheylu Extractor folder"
    elif not packs:
        out["why"] = "Point at the game's folder"
    elif out["stale"]:
        out["why"] = ("Build the file list" if not out["indexed"]
                      else "The game changed: build the file list again")
    else:
        out["ready"] = True
    return out


def build_index(progress=None, cancel=None):
    """Reads every pack's file table (decrypted by the extractor) into the file list. Slow - a few
    minutes - and only needed again after a game update. progress(text, fraction of the whole job);
    cancel() -> True stops it (Cancelled is raised; archive sets already read stay in the list, so
    the next build carries on from there). Safe to run on a thread of its own.
    -> {"packs": n, "files": n}"""
    ex = resolve_extractor_dir(SETTINGS.get("extractor") or "")
    cipher = load_cipher(ex)
    packs = game_packs(game_dir())
    if not packs:
        raise PullError("The game's archives weren't found. Point 'Game folder' at the install "
                        "(the folder that has rogue/ in it).")
    os.makedirs(os.path.dirname(index_path()), exist_ok=True)
    con = _db()
    total = 0

    def check():
        if cancel is not None and cancel():
            raise Cancelled("Stopped. What was read so far is kept.")
    try:
        for k, (pack, toc) in enumerate(packs):
            check()
            ident = toc_id(toc)
            row = con.execute("SELECT toc_id, version FROM packs WHERE pack = ?", (pack,)).fetchone()
            if row == (ident, INDEX_VERSION):
                continue
            arc = sdf_archive.SdfArchive(toc, _NoOodle("no Oodle needed for the list"), cipher=cipher)

            def cb(text, lo, hi, k=k):
                def f(done, tot, _sample=None):
                    check()
                    if progress:
                        part = lo + (hi - lo) * (done / tot if tot else 0.0)
                        progress(text, (k + part) / len(packs))
                return f
            arc.load(progress=cb("Reading the %s file table (1 of 2)" % pack, 0.0, 0.6),
                     parse_progress=cb("Reading the %s file table (2 of 2)" % pack, 0.6, 0.9))
            check()
            if progress:
                progress("Saving the %s file list" % pack, (k + 0.9) / len(packs))
            con.execute("DELETE FROM files WHERE pack = ?", (pack,))
            rows = []
            for a in arc.assets:
                sl = [[s.decompressed_size, s.compressed_size, int(s.is_compressed), int(s.is_oodle),
                       int(s.is_encrypted), s.offset, s.index, s.page_sizes] for s in a.data_slices]
                rows.append((norm(a.name), a.name, pack, a.dds_index, json.dumps(sl, separators=(",", ":"))))
            # (a DLC pack's file replaces the base game's of the same name: packs come base first)
            con.executemany("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?)", rows)
            con.execute("INSERT OR REPLACE INTO packs VALUES (?, ?, ?, ?, ?)",
                        (pack, toc, ident, INDEX_VERSION, sqlite3.Binary(bytes(arc.dds_block))))
            con.commit()
            total += len(rows)
        if total or not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'names'").fetchone():
            if progress:
                progress("Sorting the names for the search", 0.99)
            _write_names(con)
        n = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    finally:
        con.close()
    _archives.clear()
    return {"packs": len(packs), "files": n, "added": total}


def find(rel):
    """The game's file at this game path (any letter case): (name, pack, dds_index, slices) or
    None. None too when there is no file list."""
    if not os.path.isfile(index_path()):
        return None
    try:
        con = _db()
        row = con.execute("SELECT name, pack, dds_index, slices FROM files WHERE low = ?", (norm(rel),)).fetchone()
        con.close()
    except sqlite3.Error:
        return None
    return (row[0], row[1], row[2], json.loads(row[3])) if row else None


# ---- searching the file list -------------------------------------------------------------------------
# The names are kept apart from the bulky per-file data, in a small table (shortest first). One kind
# of file (models, graph objects) is held in memory as one block of text that is searched in one
# go; "any file" - about 4 million paths, hundreds of MB as text - is searched in the small table.
_names = {"stamp": None, "blobs": {}}


def _ext_of(low):
    base = low.rsplit("/", 1)[-1]
    return "." + base.rsplit(".", 1)[-1] if "." in base else ""


def _write_names(con):
    """The small table of names the search reads: (path in lower case, its extension), shortest
    first. Made when the file list is built - and once, for a list built by an older version."""
    con.execute("DROP TABLE IF EXISTS names")
    con.execute("CREATE TABLE names (low TEXT, ext TEXT)")
    con.create_function("amt_ext", 1, _ext_of, deterministic=True)
    # (sorted by the database, on disk: the game has about 4 million files)
    con.execute("INSERT INTO names SELECT low, amt_ext(low) FROM files ORDER BY length(low), low")
    con.execute("CREATE INDEX names_ext ON names (ext)")
    con.commit()


def _names_blob(ext):
    """Every path of this kind (all of them for None) as one text, a line each, shortest first."""
    p = index_path()
    st = os.stat(p)
    stamp = (st.st_mtime_ns, st.st_size)
    if _names["stamp"] != stamp:
        _names["stamp"], _names["blobs"] = stamp, {}
    blob = _names["blobs"].get(ext)
    if blob is None:
        con = _db()
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'names'").fetchone():
                _write_names(con)
                st = os.stat(p)
                _names["stamp"] = (st.st_mtime_ns, st.st_size)
            q = ("SELECT low FROM names WHERE ext = ? ORDER BY rowid", (ext,))
            blob = "\n" + "\n".join(r[0] for r in con.execute(*q)) + "\n"
        finally:
            con.close()
        _names["blobs"][ext] = blob
    return blob


def _search_all(words, limit):
    """Every kind of file: in the small table of names, on disk (shortest first, stopping at the
    limit)."""
    con = _db()
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'names'").fetchone():
            _write_names(con)
        q = "SELECT f.name FROM (SELECT low FROM names WHERE %s ORDER BY rowid LIMIT ?) n JOIN files f ON f.low = n.low" % \
            " AND ".join(["instr(low, ?) > 0"] * len(words))
        return [r[0] for r in con.execute(q, list(words) + [int(limit)])]
    finally:
        con.close()


def search(text, ext=None, limit=60):
    """Game paths containing every word of `text` (and ending in `ext`), shortest first."""
    if not os.path.isfile(index_path()):
        return []
    words = sorted({w for w in norm(text).split() if w}, key=len, reverse=True)
    if not words:
        return []
    try:
        if not ext:
            return _search_all(words, limit)
        blob = _names_blob(ext.lower())
        if len(words) > 1:                       # start from the rarest word: fewest lines to look at
            words.sort(key=blob.count)
        first, rest = words[0], words[1:]
        lows, at = [], 0
        while len(lows) < limit:
            at = blob.find(first, at)
            if at < 0:
                break
            a = blob.rfind("\n", 0, at) + 1
            b = blob.find("\n", at)
            line = blob[a:b]
            if all(w in line for w in rest):
                lows.append(line)
            at = b
        if not lows:
            return []
        con = _db()
        try:
            names = dict(con.execute("SELECT low, name FROM files WHERE low IN (%s)" % ",".join("?" * len(lows)), lows))
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return []
    return [names[n] for n in lows if n in names]


# ---- pulling ---------------------------------------------------------------------------------------
_archives = {}
_archives_lock = threading.Lock()


def _archive(pack):
    with _archives_lock:
        if pack in _archives:
            return _archives[pack]
        con = _db()
        row = con.execute("SELECT toc, toc_id, dds FROM packs WHERE pack = ?", (pack,)).fetchone()
        con.close()
        if row is None or not os.path.isfile(row[0]):
            raise PullError("The %s archive isn't where the file list has it. Build the file list again." % pack)
        if toc_id(row[0]) != row[1]:
            raise PullError("The game was updated since the file list was built. Build it again.")
        cipher = load_cipher(resolve_extractor_dir(SETTINGS.get("extractor") or ""))
        try:
            oodle = PpOoz()
        except PullError as e:
            oodle = _NoOodle(str(e))
        arc = sdf_archive.SdfArchive(row[0], oodle, cipher=cipher)
        arc.dds_block = bytes(row[2] or b"")     # (extract() needs the texture headers, not the list)
        _archives[pack] = arc
        return arc


def read(rel):
    """The exact bytes of a game file, or None if the game has no such file."""
    hit = find(rel)
    if hit is None:
        return None
    name, pack, dds_index, slices = hit
    t = sdf_archive
    asset = t.Asset(name=name, hash=0, dds_index=dds_index, unk=0, data_slices=[
        t.DataSlice(decompressed_size=s[0], compressed_size=s[1], is_compressed=bool(s[2]),
                    is_oodle=bool(s[3]), is_encrypted=bool(s[4]), offset=s[5], index=s[6],
                    page_sizes=s[7]) for s in slices])
    try:
        return _archive(pack).extract(asset)
    except (sdf_archive.SdfError, ValueError, OSError) as e:
        raise PullError("%s couldn't be read from the game: %s" % (name, e)) from e


def safe_rel(name):
    """A game path as a path under a folder: no '..', no drive, no absolute."""
    parts = [p for p in str(name).replace("\\", "/").split("/") if p and p not in (".", "..")]
    parts = [re.sub(r'[<>:"|?*\x00-\x1f]', "_", p) for p in parts]
    return os.path.join(*parts) if parts else ""


def _existing(root, rel):
    """root/rel if it is there in any letter case, else None."""
    p = _ci_path(root, *[x for x in rel.replace("\\", "/").split("/") if x])
    return p if p and os.path.isfile(p) else None


def pull(rel, out_root):
    """Makes the game file `rel` be under `out_root` at its game path, and returns where it is; the
    game's bytes exactly. A file already there (any letter case) is left as it is. None if the game
    has no such file or nothing is set up."""
    if not out_root:
        return None
    have = _existing(out_root, rel)
    if have:
        return have
    hit = find(rel)
    if hit is None:
        return None
    data = read(rel)
    if data is None:
        return None
    sub = safe_rel(hit[0])
    if not sub:
        return None
    # (into the folders that are there already, whatever their letter case)
    cur = out_root
    parts = sub.split(os.sep)
    for part in parts[:-1]:
        nxt = _ci_path(cur, part)
        cur = nxt if nxt and os.path.isdir(nxt) else os.path.join(cur, part)
    os.makedirs(cur, exist_ok=True)
    dest = os.path.join(cur, parts[-1])
    tmp = dest + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, dest)
    return dest


def ready():
    """Cheap: whether pulling can work at all right now (settings there and a file list)."""
    return bool(SETTINGS.get("extractor")) and os.path.isfile(index_path())


def out_root_for(near=None):
    """The folder of loose game files to pull into: the one `near` (a file in it) sits in, else
    the one in the settings."""
    if near:
        d = os.path.dirname(os.path.abspath(near))
        while d and d != os.path.dirname(d):
            if os.path.basename(d).lower() in ("blue", "snowdrop", "dlc1", "dlc2", "dlc3", "rogue"):
                return os.path.dirname(d)
            d = os.path.dirname(d)
    return SETTINGS.get("out") or ""
