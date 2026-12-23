"""Pulling files straight out of the installed game, so nothing has to be exported by hand first.

How it is put together - and what is NOT in this add-on:

  * The archive's layout is read by sdf_archive.py (the reader shared with Pandora Paint).
  * The archive is encrypted. The decryption is done by the user's own Tsaheylu Extractor:
    the user points at the folder they installed it in, and its sdf_reader's two decryption
    functions are loaded from there at run time. Without that folder nothing here can read the
    game.
  * Oodle (the game's compressor) is decoded by pp_ooz: a small open-source library (MIT, the
    `oozextract` crate behind a C function; licences in native/LICENSE.txt), bundled for Linux, Windows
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
import struct
import sys
import threading
import time
import types

from . import sdf_archive

PACK_TOC = ("sdf", "pc", "data", "sdf.sdftoc")
BASE_PACK = "rogue"                    # the base game's archive set; DLC packs are dlc1, dlc2...
REQUIRED_READER_FILES = ("sdf_reader.py", "sdf_toc.py")   # (what makes a folder an extractor)
INDEX_VERSION = 2                              # (2: every pack's files kept, winners worked out from them)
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
    folder (it ships Linux, Windows and macOS builds)."""
    here = os.path.dirname(os.path.abspath(__file__))
    out = []
    user = SETTINGS.get("oodle") or ""
    if user and os.path.isfile(user):
        out.append(user)
    roots = [user if os.path.isdir(user) else "", os.path.join(here, "native", native_dir_name()),
             os.path.join(here, "native")]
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
                "and macOS; for anything else, point 'Oodle "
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
        except Exception as e:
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


# ---- which graph objects draw which models ---------------------------------------------------------
# A model's graph object is found by its name first. Many aren't named like their model (a prop's
# graph is often named for the item: an assault rifle drawn by "..._assault_rifle_interactable"), so
# every graph object of the game is read once, in the background, and the models each one names are
# kept in a small file of their own - beside the file list, never inside it, so pulling files goes
# on while it is read. It belongs to one file list: a new list (the game updated) means reading again.
LINKS_VERSION = 6                              # (3: animations' skeletons too; 4: and their frame counts; 5: and the items; 6: with their names)
_MMB_REF = re.compile(rb"[A-Za-z0-9_\-\[\]\(\) ./\\]{1,240}?\.mmb(?![A-Za-z0-9_])", re.I)
_COMPOUND_REF = re.compile(rb"[A-Za-z0-9_\-\[\]\(\) ./\\]{1,240}?\.mcompoundnode(?![A-Za-z0-9_])", re.I)
SOURCE_EXTS = (".mgraphobject", ".mcompoundnode")   # (what can dress a model: graph objects and compound nodes)
ANIM_EXT = ".anim"                                  # (and the animations: which skeleton each one is for)
PATTERN_EXT = ".mbansheepatterndata"                # (the banshee patterns: kept whole, they're small)


def anim_frames(data):
    """The frame count a clip's header gives (the u32 at offset 16 in every layout), or 0."""
    try:
        n = struct.unpack_from("<I", data, 16)[0]
    except struct.error:
        return 0
    return n if 0 < n < 10000000 else 0


def anim_bones(data):
    """The bone names an .anim holds (its skeleton), read the way the add-on's codec does. [] when
    it can't be read."""
    try:
        from .upstream.formats import snowdrop_anim
        return snowdrop_anim.clip_names(data)
    except Exception:                          # noqa: BLE001
        return []


def links_path():
    return os.path.join(INDEX_DIR[0] or os.path.expanduser("~"), "afop_mesh_tool_graph_links.sqlite")


def _list_stamp():
    """What the graph links were read from: the file list's archive sets and their versions."""
    try:
        con = _db()
        try:
            rows = sorted(con.execute("SELECT pack, toc_id, version FROM packs").fetchall())
        finally:
            con.close()
    except sqlite3.Error:
        return ""
    return json.dumps(rows) if rows else ""


def links_state():
    """{"ready": the links belong to the file list as it is, "graphs": how many were read}."""
    out = {"ready": False, "graphs": 0}
    if not os.path.isfile(links_path()) or not os.path.isfile(index_path()):
        return out
    try:
        con = sqlite3.connect(links_path(), timeout=5)
        try:
            meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        finally:
            con.close()
    except sqlite3.Error:
        return out
    out["graphs"] = int(meta.get("graphs") or 0)
    out["ready"] = meta.get("version") == str(LINKS_VERSION) and meta.get("stamp") == _list_stamp() != ""
    return out


_PATH_CHARS = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-[]() ./\\"
_PATH_SET = frozenset(_PATH_CHARS)
_WORD_SET = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
_NOT_PATH = bytes(range(256)).translate(None, _PATH_CHARS)


def find_paths(data, ext, low=None):
    """Every path in `data` that ends in `ext` (lower case, with its dot), as written. The same
    finds as the patterns _MMB_REF / _COMPOUND_REF, but searched for by their ending, so about 70
    times faster: the run of path characters before the ending (at most 240), never reaching back
    into the path found before it. `low`: data.lower(), if it is already made."""
    if not data:
        return []
    low = data.lower() if low is None else low
    out, n, prev, pos = [], len(ext), 0, low.find(ext)
    while pos >= 0:
        end = pos + n
        if end < len(low) and low[end] in _WORD_SET:        # (".mmbx" doesn't end a path: the run goes on)
            pos = low.find(ext, pos + 1)
            continue
        lo = max(prev, pos - 240)
        seg = low[lo:pos]
        if len(seg.translate(None, _NOT_PATH)) == len(seg):
            start = lo                                      # (all path characters)
        else:
            i = len(seg)
            while i > 0 and seg[i - 1] in _PATH_SET:
                i -= 1
            start = lo + i
        if start < pos:
            out.append(data[start:end])
            prev = end
            pos = low.find(ext, end)
        else:
            pos = low.find(ext, pos + 1)
    return out


def _refs(data, ext, low=None):
    out = set()
    for raw in find_paths(data, ext, low):
        p = raw.decode("latin-1").replace("\\", "/").strip().lstrip("./ ").lower()
        if p:
            out.add((p.rsplit("/", 1)[-1][:-len(ext)], p))
    return out


def model_refs(data, low=None):
    """The model files a graph object's (or compound node's) bytes name: {(file stem, path as
    written, lower case)}."""
    return _refs(data, b".mmb", low)


def compound_refs(data, low=None):
    """The compound nodes a graph object's (or compound node's) bytes name: {(stem, path)}."""
    return _refs(data, b".mcompoundnode", low)


# ---- how long things took last time (to make the progress bars move evenly) ---------------------------
def _timing_path():
    return os.path.join(INDEX_DIR[0] or os.path.expanduser("~"), "afop_mesh_tool_timing.json")


def load_timing():
    try:
        with open(_timing_path(), encoding="utf-8") as f:
            d = json.load(f)
        return {k: float(v) for k, v in d.items() if isinstance(v, (int, float)) and v > 0}
    except (OSError, ValueError, AttributeError):
        return {}


def save_timing(**rates):
    d = load_timing()
    for k, v in rates.items():
        if v and v > 0:
            d[k] = (d[k] * 0.3 + v * 0.7) if k in d else v     # (mostly the latest run)
    try:
        os.makedirs(os.path.dirname(_timing_path()), exist_ok=True)
        with open(_timing_path(), "w", encoding="utf-8") as f:
            json.dump(d, f)
    except OSError:
        pass


def _workers():
    return max(2, min(8, (os.cpu_count() or 4)))


def _sig(pack, slices, ident=""):
    """What says a file is unchanged since it was last read: where it is, its sizes, and which
    version of its archive set's file table it came from (a game update can write a file anew in
    the same place at the same size)."""
    return pack + "|" + ident + "|" + slices


def build_links(progress=None, cancel=None, workers=None, publish_ok=None):
    """Reads every graph object and compound node of the game and notes the models (and compound
    nodes) each one names. Files that haven't changed since the last read (same place in the same
    archive, same sizes) aren't read again: their finds are carried over. Read in the order they lie
    on disk, on a few threads. Written to a new file that replaces the old one at the end, so a stop
    or a crash leaves the old one whole. progress(text, fraction): the fraction counts bytes read.
    publish_ok() -> False at the end (the add-on was turned off, a newer run started): nothing is
    published. Nor when the file list changed while it was read.
    -> {"graphs", "links", "unread", "reused"}."""
    import concurrent.futures
    import tempfile
    progress = progress or (lambda text, frac: None)
    workers = workers or _workers()
    stamp = _list_stamp()
    if not stamp:
        raise PullError("There is no file list yet: build it first")
    con = _db()
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'names'").fetchone():
            _write_names(con)
        rows = []
        idents = dict(con.execute("SELECT pack, toc_id FROM packs"))
        for ext in SOURCE_EXTS + (ANIM_EXT,):
            rows += con.execute("SELECT e.name, e.pack, e.dds_index, e.slices FROM names n JOIN files f ON f.low = n.low "
                                "JOIN entries e ON e.low = f.low AND e.pack = f.pack WHERE n.ext = ?", (ext,)).fetchall()
    finally:
        con.close()
    total = len(rows)
    # what the last read found, for the files that haven't changed
    old = {}
    old_has_anims = True
    old_path = links_path()
    if os.path.isfile(old_path):
        try:
            oc = sqlite3.connect(old_path, timeout=5)
            try:
                if (oc.execute("SELECT 1 FROM sqlite_master WHERE name = 'seen'").fetchone()
                        and dict(oc.execute("SELECT key, value FROM meta").fetchall()).get("version") in ("2", "3", "4", "5", str(LINKS_VERSION))):
                    # (a version 2 or 3 read has the same graph rows: its graphs are reused; its
                    # animations are read again when it has no frame counts for them)
                    old = dict(oc.execute("SELECT name, sig FROM seen WHERE ok = 1"))
                    cols = [r[1] for r in oc.execute("PRAGMA table_info(anims)")]
                    if "frames" not in cols:
                        old = {k: v for k, v in old.items() if not k.lower().endswith(ANIM_EXT)}
                        old_has_anims = False
            finally:
                oc.close()
        except sqlite3.Error:
            old = {}
    keep = [r for r in rows if old.get(r[0]) == _sig(r[1], r[3], idents.get(r[1], ""))]
    todo = [r for r in rows if old.get(r[0]) != _sig(r[1], r[3], idents.get(r[1], ""))]

    def place(r):                              # (archive, data file, offset: the order on disk)
        try:
            first = json.loads(r[3])[0]
            return (r[1], first[6], first[5])
        except (ValueError, IndexError, TypeError):
            return (r[1], 0, 0)

    def size(r):
        try:
            return sum(x[1] for x in json.loads(r[3])) or 1
        except (ValueError, TypeError):
            return 1
    todo.sort(key=place)
    sizes = [size(r) for r in todo]
    all_bytes = float(sum(sizes)) or 1.0
    try:                                       # (the one name every run used to share)
        os.remove(links_path() + ".new")
    except OSError:
        pass
    d = os.path.dirname(links_path())          # (and what a run that was ended outright left behind)
    try:
        for f in os.listdir(d):
            fp = os.path.join(d, f)
            if f.startswith(".afop_links-") and f.endswith(".new") and time.time() - os.path.getmtime(fp) > 6 * 3600:
                os.remove(fp)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=".afop_links-", suffix=".new", dir=os.path.dirname(links_path()))
    os.close(fd)
    out = sqlite3.connect(tmp)
    out.execute("PRAGMA synchronous=OFF")
    out.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    out.execute("CREATE TABLE links (stem TEXT, model TEXT, graph TEXT)")         # (graph: or compound node)
    out.execute("CREATE TABLE uses (graph TEXT, compound TEXT)")               # (which compounds a source uses)
    out.execute("CREATE TABLE seen (name TEXT PRIMARY KEY, sig TEXT, ok INTEGER)")   # (what was read, from where)
    out.execute("CREATE TABLE rigs (id INTEGER PRIMARY KEY, names TEXT UNIQUE)")   # (a skeleton: bone names, one per line)
    out.execute("CREATE TABLE anims (name TEXT PRIMARY KEY, rig INTEGER, frames INTEGER)")   # (an animation, its skeleton, its length)
    rig_ids = {}

    def rig_id(names):
        key = "\n".join(names)
        rid = rig_ids.get(key)
        if rid is None:
            rid = rig_ids[key] = len(rig_ids) + 1
            out.execute("INSERT INTO rigs VALUES (?, ?)", (rid, key))
        return rid

    def one(row):
        name, pack, dds_index, slices = row
        t = sdf_archive
        sl = json.loads(slices)
        asset = t.Asset(name=name, hash=0, dds_index=dds_index, unk=0, data_slices=[
            t.DataSlice(decompressed_size=x[0], compressed_size=x[1], is_compressed=bool(x[2]),
                        is_oodle=bool(x[3]), is_encrypted=bool(x[4]), offset=x[5], index=x[6],
                        page_sizes=x[7]) for x in sl])
        try:
            data = _archive(pack).extract(asset)
            if name.lower().endswith(ANIM_EXT):
                bones = anim_bones(data)
                return name, ("anim", bones, anim_frames(data)) if bones else None
            low = data.lower()
            return name, (model_refs(data, low), compound_refs(data, low))
        except Exception:                      # noqa: BLE001 (one unreadable graph doesn't stop the rest)
            return name, None
    done, links, unread, batch = 0, 0, 0, []
    n_anim_rows = sum(1 for r in rows if r[0].lower().endswith(ANIM_EXT))
    anim_unread = [0]
    began = time.monotonic()
    try:
        # carried over: copied straight from the last read
        if keep:
            out.execute("ATTACH DATABASE ? AS old", (old_path,))
            out.execute("CREATE TEMP TABLE keep (name TEXT PRIMARY KEY)")
            out.executemany("INSERT INTO temp.keep VALUES (?)", [(r[0],) for r in keep])
            out.execute("INSERT INTO links SELECT l.stem, l.model, l.graph FROM old.links l JOIN temp.keep k ON k.name = l.graph")
            out.execute("INSERT INTO uses SELECT u.graph, u.compound FROM old.uses u JOIN temp.keep k ON k.name = u.graph")
            for aname, rnames, fr in (out.execute("SELECT a.name, r.names, a.frames FROM old.anims a JOIN old.rigs r ON r.id = a.rig "
                                                  "JOIN temp.keep k ON k.name = a.name").fetchall() if old_has_anims else []):
                out.execute("INSERT OR REPLACE INTO anims VALUES (?, ?, ?)", (aname, rig_id(rnames.split("\n")), fr))
            out.executemany("INSERT INTO seen VALUES (?, ?, 1)", [(r[0], _sig(r[1], r[3], idents.get(r[1], ""))) for r in keep])
            out.commit()
            out.execute("DETACH DATABASE old")
            links = out.execute("SELECT COUNT(*) FROM links").fetchone()[0]
        if keep and not todo:
            progress("Nothing in the game's graph objects changed since they were last read", 1.0)
        read_bytes, last = 0, 0.0
        step = max(32, workers * 16)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for i in range(0, len(todo), step):
                if cancel and cancel():
                    raise Cancelled("Stopped: the graph objects are read again next time")
                uses, seen = [], []
                for k, (name, refs) in enumerate(ex.map(one, todo[i:i + step])):
                    done += 1
                    read_bytes += sizes[i + k]
                    r = todo[i + k]
                    seen.append((name, _sig(r[1], r[3], idents.get(r[1], "")), 0 if refs is None else 1))
                    if refs is None:
                        if name.lower().endswith(ANIM_EXT):
                            anim_unread[0] += 1
                        else:
                            unread += 1
                        continue
                    if refs[0] == "anim":
                        out.execute("INSERT OR REPLACE INTO anims VALUES (?, ?, ?)", (name, rig_id(refs[1]), refs[2]))
                        continue
                    for stem, model in refs[0]:
                        batch.append((stem, model, name))
                    for _stem, comp in refs[1]:
                        uses.append((name, comp))
                if batch:
                    out.executemany("INSERT INTO links VALUES (?, ?, ?)", batch)
                    links += len(batch)
                    batch = []
                if uses:
                    out.executemany("INSERT INTO uses VALUES (?, ?)", uses)
                out.executemany("INSERT OR REPLACE INTO seen VALUES (?, ?, ?)", seen)
                now = time.monotonic()
                if now - last >= 0.1 or done == len(todo):
                    last = now
                    progress("Reading the game's graph objects, compound nodes and animations (%s of %s%s)"
                             % (format(done, ","), format(len(todo), ","),
                                ", %s unchanged" % format(len(keep), ",") if keep else ""),
                             0.98 * read_bytes / all_bytes)
        # the banshee patterns (small text files): kept here so an import never has to read them
        progress("Reading the banshee patterns", 0.985)
        store_patterns(out, cancel)
        progress("Reading the items and their graph objects", 0.988)
        n_items = store_items(out, cancel)
        progress("Saving what was found", 0.99)
        out.execute("CREATE INDEX links_stem ON links (stem)")
        out.execute("CREATE INDEX uses_compound ON uses (compound)")
        n_anims = out.execute("SELECT COUNT(*) FROM anims").fetchone()[0]
        out.executemany("INSERT INTO meta VALUES (?, ?)", [("version", str(LINKS_VERSION)), ("stamp", stamp),
                                                           ("graphs", str(total - n_anim_rows - unread)), ("unread", str(unread)),
                                                           ("anims", str(n_anims)), ("items", str(n_items))])
        out.commit()
        out.close()
        if cancel and cancel():
            raise Cancelled("Stopped: the graph objects are read again next time")
        if publish_ok is not None and not publish_ok():
            raise Cancelled("A newer run took over: this one's finds weren't kept")
        if _list_stamp() != stamp:
            raise PullError("The file list changed while the graph objects were read: read them again")
        os.replace(tmp, links_path())
        progress("Done", 1.0)
    except BaseException:
        try:
            out.close()
        except Exception:                      # noqa: BLE001
            pass
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    if todo and all_bytes > 1e6:
        save_timing(links=(time.monotonic() - began) / all_bytes)
    return {"graphs": total - n_anim_rows - unread, "links": links, "unread": unread, "reused": len(keep),
            "anims": n_anims, "anims_unread": anim_unread[0]}


# ---- running a build in a process of its own ----------------------------------------------------------
CHILD = [True]              # (False: builds run in this process, on the calling thread)
WORKER = [None]             # (the worker script: index_worker.py beside this file unless set - tests)
_procs = {}                 # (job -> the process running it, for stop_job)


def run_job(job, progress=None, cancel=None, publish_ok=None):
    """build_index ("index") or build_links ("links") in a process of its own (index_worker.py,
    with the same Python), so the work doesn't compete with Blender for its interpreter: the window
    stays responsive, and stopping it is immediate. The same results and errors as calling them
    here; runs here instead when no process can be started. cancel() is polled; publish_ok() is
    asked before the graph links replace the old ones."""
    import subprocess
    progress = progress or (lambda text, frac: None)
    worker = WORKER[0] or os.path.join(os.path.dirname(os.path.abspath(__file__)), "index_worker.py")
    exe = sys.executable
    if not CHILD[0] or not exe or not os.path.isfile(exe) or not os.path.isfile(worker):
        return _run_here(job, progress, cancel, publish_ok)
    try:
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen([exe, worker], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1, **kw)
    except OSError:
        return _run_here(job, progress, cancel, publish_ok)
    _procs[job] = proc
    err_lines = []
    threading.Thread(target=lambda: err_lines.extend(proc.stderr), daemon=True).start()
    result = [None]

    def tell(line):
        try:
            proc.stdin.write(line + "\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            pass
    try:
        tell(json.dumps({"job": job, "settings": dict(SETTINGS), "index_dir": INDEX_DIR[0]}))
        stopped = [False]

        def watch():                           # (cancel() polled while the child works)
            while proc.poll() is None:
                if cancel is not None and not stopped[0] and cancel():
                    stopped[0] = True
                    tell("stop")
                time.sleep(0.05)
        threading.Thread(target=watch, daemon=True).start()
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "p" in msg:
                progress(msg["p"], msg.get("f", 0.0))
            elif msg.get("ask") == "publish":
                ok = (publish_ok() if publish_ok is not None else True) and not (cancel and cancel())
                tell("yes" if ok else "no")
            elif "done" in msg:
                result[0] = msg["done"]
            elif "error" in msg:
                kind = msg.get("kind")
                if kind == "Cancelled":
                    raise Cancelled(msg["error"])
                if kind == "PullError":
                    raise PullError(msg["error"])
                if msg.get("trace"):
                    sys.stderr.write(msg["trace"])
                raise PullError(msg["error"])
        proc.wait()
        if result[0] is None:
            if cancel is not None and cancel():
                raise Cancelled("Stopped. What was read so far is kept.")
            raise PullError("The %s build stopped unexpectedly%s" % (
                "file list" if job == "index" else "graph object",
                (": " + "".join(err_lines)[-300:].strip()) if err_lines else ""))
        return result[0]
    finally:
        try:
            proc.stdin.close()
        except Exception:                      # noqa: BLE001
            pass
        if proc.poll() is None:
            try:
                proc.wait(5)
            except Exception:                  # noqa: BLE001
                proc.kill()
        _procs.pop(job, None)


def _run_here(job, progress, cancel, publish_ok):
    if job == "index":
        return build_index(progress, cancel=cancel)
    return build_links(progress, cancel=cancel, publish_ok=publish_ok)


def stop_job(job, wait=0.0):
    """Ends a build's process outright (turning the add-on off): what it saved so far stays
    consistent - each archive set is saved whole, and the graph links only ever replace the old
    ones complete."""
    proc = _procs.get(job)
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.stdin.write("stop\n")
        proc.stdin.flush()
    except (OSError, ValueError):
        pass
    try:
        proc.wait(wait)
    except Exception:                          # noqa: BLE001
        proc.kill()


def hits_with_ext(ext):
    """Every game file of this kind as find() gives one: [(name, pack, dds_index, slices)], from one
    query (reading thousands of small files doesn't open the list once per file)."""
    if not os.path.isfile(index_path()):
        return []
    con = _db()
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'names'").fetchone():
            _write_names(con)
        rows = con.execute("SELECT e.name, e.pack, e.dds_index, e.slices FROM names n JOIN files f ON f.low = n.low "
                           "JOIN entries e ON e.low = f.low AND e.pack = f.pack WHERE n.ext = ?", (ext.lower(),)).fetchall()
    finally:
        con.close()
    return [(r[0], r[1], r[2], json.loads(r[3])) for r in rows]


def names_with_ext(ext):
    """Every game path of this kind (e.g. '.mbansheepatterndata'), as the list has it."""
    if not os.path.isfile(index_path()):
        return []
    con = _db()
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'names'").fetchone():
            _write_names(con)
        return [r[0] for r in con.execute("SELECT f.name FROM names n JOIN files f ON f.low = n.low WHERE n.ext = ?",
                                          (ext.lower(),))]
    finally:
        con.close()


def _links_query(sql, args):
    if not os.path.isfile(links_path()):
        return []
    try:
        con = sqlite3.connect(links_path(), timeout=5)
        try:
            return [r[0] for r in con.execute(sql, args)]
        finally:
            con.close()
    except sqlite3.Error:
        return []


_rigs_cache = {}


def anims_for_skeleton(bones, min_share=0.5):
    """The game's animations for a skeleton (as read by build_links): [(game path, shared bones,
    the clip's bones, frames, rig id)], best first. A clip is for it when at least half its bones are this
    skeleton's, and they are a fair part of the skeleton (a one-bone camera clip that happens to
    name 'Marker' isn't). [] when the animations haven't been read."""
    p = links_path()
    if not os.path.isfile(p):
        return []
    try:
        st = os.stat(p)
        stamp = (p, st.st_mtime_ns, st.st_size)
        hit = _rigs_cache.get("rigs")
        if not hit or hit[0] != stamp:
            con = sqlite3.connect(p, timeout=5)
            try:
                if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'anims'").fetchone():
                    return []
                rigs = {rid: frozenset(n.split("\n")) for rid, n in con.execute("SELECT id, names FROM rigs")}
                by_rig = {}
                cols = [r[1] for r in con.execute("PRAGMA table_info(anims)")]
                q = "SELECT name, rig, frames FROM anims" if "frames" in cols else "SELECT name, rig, 0 FROM anims"
                for name, rid, fr in con.execute(q):
                    by_rig.setdefault(rid, []).append((name, fr or 0))
            finally:
                con.close()
            hit = _rigs_cache["rigs"] = (stamp, rigs, by_rig)
    except sqlite3.Error:
        return []
    _key, rigs, by_rig = hit
    want = set(bones)
    need = max(3, int(0.25 * len(want) + 0.999))
    out = []
    for rid, names in rigs.items():
        shared = len(names & want)
        if shared >= need and shared >= min_share * len(names):
            for n, fr in by_rig.get(rid, []):
                out.append((n, shared, len(names), fr, rid))
    out.sort(key=lambda t: (-t[1] / max(t[2], 1), -t[1], t[0].lower()))
    return out


def rig_bones_for_skeleton(bones):
    """Every bone the game's clips for this skeleton hold (the clips anims_for_skeleton finds), or an
    empty set when the animations haven't been read."""
    rows = anims_for_skeleton(bones)
    if not rows:
        return set()
    _key, rigs, by_rig = _rigs_cache["rigs"]
    want = {r[0] for r in rows}
    out = set()
    for rid, names in rigs.items():
        if any(n in want for n, _fr in by_rig.get(rid, [])):
            out |= names
    return out


def store_patterns(out, cancel=None):
    """(part of reading the graph objects) The game's banshee patterns, kept whole in the links file
    being written - they're small - so an import never reads them. -> how many were kept."""
    out.execute("CREATE TABLE IF NOT EXISTS patterns (name TEXT PRIMARY KEY, text BLOB)")
    n = 0
    try:
        for pname in names_with_ext(PATTERN_EXT):
            if cancel and cancel():
                break
            try:
                pdata = read_hit(find(pname))
            except Exception:                  # noqa: BLE001
                pdata = None
            if pdata:
                out.execute("INSERT OR REPLACE INTO patterns VALUES (?, ?)", (pname, pdata))
                n += 1
    except Exception as e:                     # noqa: BLE001
        print("[AFoPMT] banshee patterns not kept with the graph links: %s" % e)
    return n


def store_items(out, cancel=None):
    """(part of reading the graph objects) Which graph objects the game's items show: every mapping
    file's entries (a graph object in each slot) and the entry each item names. Small files, read
    whole each time. -> how many items name an entry."""
    from . import item_map as IM
    out.execute("CREATE TABLE IF NOT EXISTS item_slots (graph TEXT, entry TEXT, slot TEXT, map TEXT)")
    out.execute("CREATE TABLE IF NOT EXISTS items (item TEXT PRIMARY KEY, entry TEXT, title TEXT)")
    n = 0
    try:
        for mname in names_with_ext(".juice"):
            if IM.MAP_WORD not in mname.lower():
                continue
            if cancel and cancel():
                return n
            try:
                rows = IM.graphs_of(read_hit(find(mname)) or b"")
            except Exception:                  # noqa: BLE001 (one unreadable file doesn't stop the rest)
                continue
            out.executemany("INSERT INTO item_slots VALUES (?, ?, ?, ?)", [(norm(g), e, lab, mname) for g, e, lab in rows])
        found = []
        for k, hit in enumerate(hits_with_ext(IM.ITEM_EXT)):
            if k % 64 == 0 and cancel and cancel():
                return n
            try:
                data = read_hit(hit) or b""
                entry = IM.item_entry(data)
            except Exception:                  # noqa: BLE001
                entry = ""
            if entry:
                found.append((hit[0], entry, IM.item_title(data)))
        out.executemany("INSERT OR REPLACE INTO items VALUES (?, ?, ?)", found)
        n = len(found)
        out.execute("CREATE INDEX IF NOT EXISTS item_slots_graph ON item_slots (graph)")
        out.execute("CREATE INDEX IF NOT EXISTS items_entry ON items (entry)")
    except Exception as e:                     # noqa: BLE001
        print("[AFoPMT] items not kept with the graph links: %s" % e)
    return n


def _links_rows(sql, args=()):
    """Whole rows from the graph links file; None when it isn't there or has no such table."""
    if not os.path.isfile(links_path()):
        return None
    try:
        con = sqlite3.connect(links_path(), timeout=5)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None


def entries_showing(graph):
    """The mapping entries that show this graph object (its game path): [(entry, slot, mapping file)],
    as read by build_links; None when the items haven't been read."""
    rows = _links_rows("SELECT entry, slot, map FROM item_slots WHERE graph = ? ORDER BY entry, slot", (norm(graph),))
    return None if rows is None else [tuple(r) for r in rows]


def entry_map(entry):
    """The mapping file that holds this entry (its game path), or None."""
    rows = _links_rows("SELECT map FROM item_slots WHERE entry = ? LIMIT 1", (entry,))
    return rows[0][0] if rows else None


def items_using(entries):
    """The items that name any of these mapping entries: [(item's game path, entry, the name the game
    shows for it)], by that name."""
    entries = list(dict.fromkeys(entries))
    if not entries:
        return []
    rows = _links_rows("SELECT item, entry, title FROM items WHERE entry IN (%s)" % ",".join("?" * len(entries)), entries)
    return sorted((tuple(r) for r in rows or []), key=lambda r: ((r[2] or "~").lower(), r[0].rsplit("/", 1)[-1].lower()))


def item_titles(items):
    """{item's game path: the name the game shows for it} for the items that have one."""
    items = list(dict.fromkeys(items))
    if not items:
        return {}
    rows = _links_rows("SELECT item, title FROM items WHERE item IN (%s)" % ",".join("?" * len(items)), items)
    return {r[0]: r[1] for r in rows or [] if r[1]}


def items_titled(text, limit=30):
    """Game paths of the items whose shown name has every word of `text` (shortest name first)."""
    words = [w for w in str(text).lower().split() if w]
    if not words:
        return []
    sql = "SELECT item FROM items WHERE " + " AND ".join("lower(title) LIKE ? ESCAPE '!'" for _ in words) + " ORDER BY length(title), title LIMIT ?"
    like = ["%" + w.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%" for w in words]
    return [r[0] for r in _links_rows(sql, like + [int(limit)]) or []]


def item_counts(entries):
    """{entry: how many items name it}, for several entries in one look."""
    entries = list(dict.fromkeys(entries))
    if not entries:
        return {}
    rows = _links_rows("SELECT entry, COUNT(*) FROM items WHERE entry IN (%s) GROUP BY entry" % ",".join("?" * len(entries)), entries)
    return dict(rows or [])


def pattern_texts():
    """{game path: bytes} of the game's banshee patterns as the last read of the graph objects kept
    them, or None when that read didn't keep them (an older one)."""
    if not os.path.isfile(links_path()):
        return None
    try:
        con = sqlite3.connect(links_path(), timeout=5)
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'patterns'").fetchone():
                return None
            return {n: bytes(t) for n, t in con.execute("SELECT name, text FROM patterns")}
        finally:
            con.close()
    except sqlite3.Error:
        return None


def graphs_drawing(stem):
    """Game paths of the graph objects that name the model `stem` (file name without .mmb), as read
    by build_links; [] when they haven't been read."""
    return sorted({g for g in _links_query("SELECT graph FROM links WHERE stem = ?", (str(stem).lower(),))
                   if g.lower().endswith(".mgraphobject")})


def compounds_drawing(stem):
    """Game paths of the compound nodes that name the model `stem` (as read by build_links)."""
    return sorted({g for g in _links_query("SELECT graph FROM links WHERE stem = ?", (str(stem).lower(),))
                   if g.lower().endswith(".mcompoundnode")})


def users_of_compound(path):
    """Game paths of the graph objects (and compound nodes) that use this compound node: the paths
    sources write differ from the list's (case, a leading folder), so they are matched by the end."""
    low = norm(path).lower()
    tail = low.rsplit("/", 1)[-1]
    rows = _links_query("SELECT graph || char(0) || compound FROM uses WHERE compound LIKE ?", ("%" + tail,))
    out = set()
    for r in rows:
        g, c = r.split("\0", 1)
        if low.endswith(c) or c.endswith(low) or c == tail:
            out.add(g)
    return sorted(out)


def _same_place(a, b):
    return bool(a and b) and os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def toc_id(toc_path):
    st = os.stat(toc_path)
    return "%d:%d" % (st.st_size, st.st_mtime_ns)


SCHEMA = "2"


def _db():
    """The file list. Every pack's files are kept (`entries`: one row per pack and path, with the
    pack's place in the load order); `files` is the winner of each path - the file the game uses,
    from the last pack in load order that has it. Kept apart so that a DLC that stops shipping a
    file gives the base game's back, and a build stopped part-way is still consistent."""
    con = sqlite3.connect(index_path(), timeout=30)
    cols = [r[1] for r in con.execute("PRAGMA table_info(meta)")]
    if cols and "name" not in cols:            # (the notes of a list from before)
        con.execute("DROP TABLE meta")
    con.execute("CREATE TABLE IF NOT EXISTS meta (name TEXT UNIQUE, value TEXT)")
    if _meta_get(con, "schema") != SCHEMA:     # (a list from before: started afresh, once)
        for t in ("files", "packs", "entries", "names"):
            con.execute("DROP TABLE IF EXISTS %s" % t)
        con.execute("DELETE FROM meta")
        _meta(con, "schema", SCHEMA)
        con.commit()
    con.execute("CREATE TABLE IF NOT EXISTS packs (pack TEXT UNIQUE, toc TEXT, toc_id TEXT, "
                "version INTEGER, dds BLOB, rank INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS entries (low TEXT, pack TEXT, name TEXT, rank INTEGER, "
                "dds_index INTEGER, slices TEXT, UNIQUE (low, pack))")
    con.execute("CREATE INDEX IF NOT EXISTS entries_pack ON entries (pack)")
    con.execute("CREATE TABLE IF NOT EXISTS files (low TEXT UNIQUE, pack TEXT, name TEXT)")
    return con


def _rewin(con, keys_sql, args=()):
    """Work out again which pack wins each of these paths (the highest in load order that has it).
    keys_sql: a SELECT of `low` values."""
    con.execute("DROP TABLE IF EXISTS temp.aff")
    con.execute("CREATE TEMP TABLE aff (low TEXT UNIQUE)")
    con.execute("INSERT OR IGNORE INTO temp.aff " + keys_sql, args)
    con.execute("DELETE FROM files WHERE low IN (SELECT low FROM temp.aff)")
    con.execute("INSERT INTO files SELECT low, pack, name FROM (SELECT e.low, e.pack, e.name, ROW_NUMBER() OVER "
                "(PARTITION BY e.low ORDER BY e.rank DESC) AS rn FROM entries e "
                "WHERE e.low IN (SELECT low FROM temp.aff)) WHERE rn = 1")
    con.execute("DROP TABLE temp.aff")


def _meta(con, name, value=None):
    """Sets (or, with None, clears) one of the file list's notes."""
    if value is None:
        con.execute("DELETE FROM meta WHERE name = ?", (name,))
    else:
        con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (name, str(value)))


def _meta_get(con, name):
    row = con.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
    return row[0] if row else None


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
    moved = set()
    # (where the decoder is: found, not loaded - a library is only loaded when a file is decoded)
    out["oodle"] = (pp_ooz_candidates() or [""])[0]
    if os.path.isfile(index_path()):
        try:
            con = _db()
            have = {r[0]: (r[1], r[2]) for r in con.execute("SELECT pack, toc_id, version FROM packs")}
            where = {r[0]: r[1] for r in con.execute("SELECT pack, toc FROM packs")}
            unfinished = _meta_get(con, "names_stale") is not None
            # (the count noted when the list was built: counting a large list reads all of it,
            # which takes a second or two the first time after the computer starts)
            out["files"] = int(_meta_get(con, "files") or 0)
            con.close()
            for p, toc in packs:
                # (an install moved since: same archives, another place - the list is brought up to
                # date by building it again, which then only notes the new places)
                if p in have and have[p] == (toc_id(toc), INDEX_VERSION) and _same_place(where.get(p), toc):
                    out["indexed"].append(p)
                else:
                    if p in have and have[p] == (toc_id(toc), INDEX_VERSION):
                        moved.add(p)
                    out["stale"].append(p)
            if unfinished and not out["stale"]:
                out["stale"] = [p for p, _t in packs][:1]
                out["unfinished"] = True
            # (a pack the list has that the game no longer does: the list is out of date too)
            out["stale"] += [p for p in have if p not in {q for q, _t in packs}] if packs else []
        except (sqlite3.Error, OSError):
            out["stale"] = [p for p, _t in packs]
    else:
        out["stale"] = [p for p, _t in packs]
    if not ex:
        out["why"] = "Point at your Tsaheylu Extractor folder"
    elif not packs:
        out["why"] = "Point at the game's folder"
    elif out["stale"]:
        out["why"] = ("The last build stopped part-way: finish it" if out.get("unfinished")
                      else "The game moved: build the file list again (quick: nothing is read again)"
                      if moved and set(out["stale"]) <= moved
                      else "Build the file list" if not out["indexed"] and not moved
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
    try:
        con = _db()
        con.execute("SELECT COUNT(*) FROM packs").fetchone()
    except sqlite3.DatabaseError:              # (a damaged list - a crash, a full disk: started afresh)
        try:
            con.close()
        except Exception:                      # noqa: BLE001
            pass
        os.remove(index_path())
        _names["stamp"], _names["blobs"] = None, {}
        con = _db()
    con.execute("PRAGMA synchronous = OFF")      # (a list cut short is simply built again)
    con.execute("PRAGMA cache_size = -200000")
    total = 0

    def check():
        if cancel is not None and cancel():
            raise Cancelled("Stopped. What was read so far is kept.")
    rank = {p: k for k, (p, _t) in enumerate(packs)}       # (load order: later packs win)
    try:
        # packs that are gone (a DLC uninstalled): their files are no longer the game's - and what
        # they had replaced is the game's again (every pack's files are kept, so it is there)
        have = {p for p, _t in packs}
        gone = [r[0] for r in con.execute("SELECT pack FROM packs") if r[0] not in have]
        for p in gone:
            _meta(con, "names_stale", 1)
            con.execute("DROP TABLE IF EXISTS temp.oldk")
            con.execute("CREATE TEMP TABLE oldk AS SELECT low FROM entries WHERE pack = ?", (p,))
            con.execute("DELETE FROM entries WHERE pack = ?", (p,))
            con.execute("DELETE FROM packs WHERE pack = ?", (p,))
            _rewin(con, "SELECT low FROM temp.oldk")
            con.commit()
        # packs read before and unchanged: only where they are (a moved install) and their place in
        # the load order (a DLC added before them) are brought up to date - nothing is read again
        todo = []
        for pack, toc in packs:
            row = con.execute("SELECT toc_id, version, toc, rank FROM packs WHERE pack = ?", (pack,)).fetchone()
            if not row or row[:2] != (toc_id(toc), INDEX_VERSION):
                todo.append(pack)              # (only packs that changed are read: no others with them)
                continue
            if not _same_place(row[2], toc):
                con.execute("UPDATE packs SET toc = ? WHERE pack = ?", (toc, pack))
                _archives.clear()
            if row[3] != rank[pack]:
                con.execute("UPDATE packs SET rank = ? WHERE pack = ?", (rank[pack], pack))
                con.execute("UPDATE entries SET rank = ? WHERE pack = ?", (rank[pack], pack))
                _rewin(con, "SELECT low FROM entries WHERE pack = ?", (pack,))
            con.commit()
        tsize = {p: max(1, os.path.getsize(t)) for p, t in packs if p in todo}
        rates = load_timing()                  # (seconds per byte of file table, per step)
        ph = {"decrypt": rates.get("decrypt", 2.0e-7), "parse": rates.get("parse", 1.0e-7),
              "save": rates.get("save", 1.0e-7)}
        per_file_names = rates.get("names", 4.0e-6)
        spent = {"decrypt": 0.0, "parse": 0.0, "save": 0.0}
        read_bytes = [0]

        # (the names sorted at the end are all the list's files: as many as now, or what the packs
        # being read will hold - files per byte of file table, from last time, refined as packs are read)
        have_files = int(_meta_get(con, "files") or 0)
        fpb = [rates.get("files_per_byte", 0.04)]
        est_files = [max(have_files, fpb[0] * sum(tsize.values()))]

        shown = {"last": 0.0, "floor": 0.0, "base": 0.0}

        def rebase(next_pack):
            """After the estimate changes (a pack measured): carry on from where the bar is, the rest
            of it spread over what is left by the new estimate - so it never goes back."""
            shown["floor"] = shown["last"]
            shown["base"] = _raw(next_pack, "decrypt", 0.0) if next_pack else _raw(None, None, 0.0)

        def frac_at(pack, step, inner):
            raw = _raw(pack, step, inner)
            base, floor = shown["base"], shown["floor"]
            f = floor + (1.0 - floor) * (raw - base) / (1.0 - base) if base < 1.0 else raw
            f = min(0.999, max(shown["last"], f))
            shown["last"] = f
            return f

        def _raw(pack, step, inner):
            """The share of the whole job done by the current estimate: earlier packs, then this
            pack's steps so far."""
            per = sum(ph.values())
            names_secs = per_file_names * est_files[0]
            whole = sum(tsize.values()) * per + names_secs
            before = sum(tsize[p] for p in todo[:todo.index(pack)]) * per if pack else sum(tsize.values()) * per
            if pack:
                order = ("decrypt", "parse", "save")
                k = order.index(step)
                before += tsize[pack] * (sum(ph[o] for o in order[:k]) + ph[step] * max(0.0, min(1.0, inner)))
            else:
                before += names_secs * inner
            return min(0.999, before / whole) if whole else 0.0
        for k, (pack, toc) in enumerate(packs):
            check()
            if pack not in todo:
                continue
            ident = toc_id(toc)
            arc = sdf_archive.SdfArchive(toc, _NoOodle("no Oodle needed for the list"), cipher=cipher)
            clock = {"decrypt": time.monotonic(), "parse": None}

            def cb(text, step, pack=pack):
                def f(done, tot, _sample=None):
                    check()
                    if step == "parse" and clock["parse"] is None:
                        clock["parse"] = time.monotonic()
                    if progress:
                        progress(text, frac_at(pack, step, done / tot if tot else 0.0))
                return f
            n = len(todo)
            i = todo.index(pack) + 1
            arc.load(progress=cb("Decrypting the %s file table (archive set %d of %d)" % (pack, i, n), "decrypt"),
                     parse_progress=cb("Reading the %s file table (archive set %d of %d)" % (pack, i, n), "parse"))
            t_loaded = time.monotonic()
            if clock["parse"] is None:
                clock["parse"] = t_loaded
            check()
            if progress:
                progress("Saving the %s file list" % pack, frac_at(pack, "save", 0.0))
            # (this pack's files replace its old ones; which pack wins each path is worked out after,
            # in the same step - a build stopped between packs leaves a consistent list. Saved a
            # batch at a time, each asset let go of as it is saved: the game has about 4 million files)
            _meta(con, "names_stale", 1)
            con.execute("DROP TABLE IF EXISTS temp.oldk")
            con.execute("CREATE TEMP TABLE oldk AS SELECT low FROM entries WHERE pack = ?", (pack,))
            con.execute("DELETE FROM entries WHERE pack = ?", (pack,))
            assets, arc.assets = arc.assets, []
            count, step = len(assets), 20000
            assets.reverse()
            done = 0
            while assets:
                check()
                rows = []
                for _ in range(min(step, len(assets))):
                    a = assets.pop()
                    sl = [[s.decompressed_size, s.compressed_size, int(s.is_compressed), int(s.is_oodle),
                           int(s.is_encrypted), s.offset, s.index, s.page_sizes] for s in a.data_slices]
                    rows.append((norm(a.name), pack, a.name, rank[pack], a.dds_index, json.dumps(sl, separators=(",", ":"))))
                con.executemany("INSERT OR REPLACE INTO entries VALUES (?, ?, ?, ?, ?, ?)", rows)
                done += len(rows)
                if progress:
                    progress("Saving the %s file list (%s of %s files)" % (pack, format(done, ","), format(count, ",")),
                             frac_at(pack, "save", done / max(1, count)))
            if progress:
                progress("Working out which archive set wins each of the %s files" % pack, frac_at(pack, "save", 1.0))
            _rewin(con, "SELECT low FROM temp.oldk UNION SELECT low FROM entries WHERE pack = ?", (pack,))
            con.execute("INSERT OR REPLACE INTO packs VALUES (?, ?, ?, ?, ?, ?)",
                        (pack, toc, ident, INDEX_VERSION, sqlite3.Binary(bytes(arc.dds_block)), rank[pack]))
            con.commit()                       # (the pack's files and the winners together, or neither)
            total += count
            # (what this pack took: the rest of the run, and the next one, are measured by it)
            t_saved = time.monotonic()
            spent["decrypt"] += clock["parse"] - clock["decrypt"]
            spent["parse"] += t_loaded - clock["parse"]
            spent["save"] += t_saved - t_loaded
            read_bytes[0] += tsize[pack]
            for step_ in ph:
                if spent[step_] > 0:
                    ph[step_] = spent[step_] / read_bytes[0]
            if read_bytes[0]:
                fpb[0] = total / read_bytes[0]
                est_files[0] = max(have_files, fpb[0] * sum(tsize.values()))
            later = todo[todo.index(pack) + 1:]
            rebase(later[0] if later else None)
        stale = _meta_get(con, "names_stale") is not None
        if total or gone or stale or not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'names'").fetchone():
            if progress:
                progress("Sorting the names for the search (the last step)", frac_at(None, None, 0.0))
            t_names = time.monotonic()
            _write_names(con)
            if total:
                nfiles = con.execute("SELECT COUNT(*) FROM names").fetchone()[0]
                if nfiles:
                    per_file_names = (time.monotonic() - t_names) / nfiles
        if read_bytes[0] > 1e5:
            save_timing(names=per_file_names, files_per_byte=fpb[0], **{k_: spent[k_] / read_bytes[0] for k_ in spent if spent[k_] > 0})
        n = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        _meta(con, "files", n)                 # (the panel shows it)
        _meta(con, "names_stale")              # (finished: the search is this list's)
        con.commit()
        if progress:
            progress("Done", 1.0)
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
        row = con.execute("SELECT e.name, e.pack, e.dds_index, e.slices FROM files f JOIN entries e "
                          "ON e.low = f.low AND e.pack = f.pack WHERE f.low = ?", (norm(rel),)).fetchone()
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
            # (judged on the start of the list, not counted through all of it: which word leads
            # changes only the time taken - the lines found, and their order, are the same)
            sample = blob[:1 << 20]
            words.sort(key=lambda w: (sample.count(w), -len(w)))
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
            names = dict(con.execute("SELECT f.low, e.name FROM files f JOIN entries e ON e.low = f.low AND e.pack = f.pack "
                                     "WHERE f.low IN (%s)" % ",".join("?" * len(lows)), lows))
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
    return read_hit(find(rel))


def read_hit(hit):
    """The bytes of a file the list has, from its row as find() gives it (None: None)."""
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


_WIN_DEVICES = {"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)} | {"LPT%d" % i for i in range(1, 10)}



def _existing(root, rel):
    """root/rel if it is there in any letter case, else None."""
    p = _ci_path(root, *[x for x in rel.replace("\\", "/").split("/") if x])
    return p if p and os.path.isfile(p) else None


def pull(rel, out_root):
    """Makes the game file `rel` be under `out_root` at its game path, and returns where it is; the
    game's bytes exactly. A file already there (any letter case) is left as it is. None if the game
    has no such file or nothing is set up."""
    return pull_info(rel, out_root)[0]


def pull_info(rel, out_root):
    """pull(), and whether the file was there already: -> (path or None, was there)."""
    if not out_root:
        return None, False
    have = _existing(out_root, rel)
    if have:
        return have, True
    hit = find(rel)
    if hit is None:
        return None, False
    data = read_hit(hit)
    if data is None:
        return None, False
    # (into the folders that are there already, whatever their letter case; a name that can't be a
    # file there is refused, never renamed onto another file)
    from . import dest as DEST
    try:
        dest = DEST.resolve(out_root, hit[0])
    except DEST.BadPath as e:
        raise PullError("%s isn't pulled: %s" % (hit[0], e)) from None
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.isfile(dest):                   # (there now - pulled meanwhile, or put there: left as it is)
        return dest, True
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(dest) + ".", suffix=".part", dir=os.path.dirname(dest))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if os.path.isfile(dest):               # (the same, just before the file goes in)
            os.remove(tmp)
            return dest, True
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return dest, False


def ready():
    """Cheap: whether pulling can work at all right now (settings there and a file list)."""
    return bool(SETTINGS.get("extractor")) and os.path.isfile(index_path())


def out_root_for(near=None):
    """The folder of loose game files to pull into: the one `near` (a file in it) sits in, else
    the one in the settings."""
    if near:
        from . import dest as DEST
        root = DEST.game_root(os.path.dirname(os.path.abspath(near)))
        if root:
            return root
    return SETTINGS.get("out") or ""
