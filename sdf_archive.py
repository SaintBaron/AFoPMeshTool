"""
sdf_archive.py - a reader for Avatar: Frontiers of Pandora's Snowdrop SDF v41
archives (sdf.sdftoc + sdf-X-NNNN.sdfdata): lists every file in the game and extracts any of them,
byte-identical to the game's own data.

Structure derived from Tsaheylu Extractor's sdf_toc.py and sdf_reader.py (MIT, (c) 2026
JasperZebra), whose TOC layout was ported from the open-source Galanthus unpacker. Shared with
Pandora Paint (the same file). The archive's encryption is undone
by the user's own Tsaheylu Extractor (its sdf_reader functions, handed in as `cipher`), and Oodle
by whatever decoder is handed in (the bundled pp_ooz) - nothing here loads a DLL. Fixed on the way:

  * Stored pages of encrypted files are left alone. The game encrypts the Oodle output, and a
    64 KiB page that compression doesn't shrink is stored as plain bytes; the extractor (<= 1.06)
    decrypted those too, turning everything after the first 64 KiB of such a file into noise.
  * Data files are found whatever their capitalisation (Linux), localised ones preferring en-US.
  * A data file that ends early, page sizes that don't add up or a page that decodes to the wrong
    size are errors with the file's name in them - never silently wrong bytes.
  * Data files stay open per thread between extractions; nothing touches sys.path or prints.

Layout (from the Snowdrop engine):
  sdf.sdftoc file table = encrypted, then zlib -> the asset trie
  a file's data         = its slices in the .sdfdata files; a compressed slice is 64 KiB pages,
                          each Oodle (Mermaid / Selkie in this game) or stored as is
  an encrypted slice    = each compressed page (or the whole unpaged slice) is its own
                          encrypted stream; stored pages are not encrypted
"""
from __future__ import annotations

import logging
import os
import sys
import re
import struct
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import List, Optional

log = logging.getLogger("pandorapaint.sdf")

PAGE = 0x10000
# What one game file may decode to before anything is allocated for it. The largest files the
# game has are textures of a few hundred MB; a size past this comes from a damaged file table.
MAX_FILE_BYTES = 1 << 31

# ============================================================================ TOC structure
MAGIC_WEST = 0x54534557                  # 'WEST' little-endian
TAG_MASSIVE = 0x006576697373616D         # 'massive\0'
TAG_UBISOFT = 0x0074666F73696275         # 'ubisoft\0'
TAG_SIZE = 0x30                          # 8 + 32 + 8
SIGNATURE_SIZE = 0x140                   # 320-byte Snowdrop signature
SUPPORTED_VERSION = 41

# DataSliceIndexSettings hashes -> name (the ones the game writes)
SETTING_HASHES = {
    0x353CFA07: "IndexRangeSizeForPartCLocalizedAudio",
    0x7E54C40B: "IndexRangeSizeForDlc",
    0x66D1031A: "StartIndexAlwaysResident",
    0xDA9609CF: "EndIndexAlwaysResident",
    0x07CDE36F: "StartIndexPartA",
    0xDC42F4E5: "EndIndexPartA",
    0x9243CB90: "StartIndexPartB",
    0xE2CF6B76: "EndIndexPartB",
    0xF8C55AE0: "StartIndexPartCLocalizedAudio",
    0x14C9D726: "EndIndexPartCLocalizedAudio",
    0xF319E8CE: "StartIndexDlc",
    0xE01C7E59: "EndIndexDlc",
    0x8253DE68: "StartIndexUnk4000",
    0x926D8FB8: "EndIndexUnk4999",
    0x986CE4C8: "MaxIndex",
}


class SdfError(ValueError):
    """The archive (or a file in it) can't be read as it should."""


# (the game has about 4 million files: without a __dict__ each, the list takes far less memory)
_SLOTS = {"slots": True} if sys.version_info >= (3, 10) else {}


@dataclass(**_SLOTS)
class DataSlice:
    decompressed_size: int
    compressed_size: int
    is_compressed: bool
    is_oodle: bool
    is_encrypted: bool
    offset: int
    index: int                           # which .sdfdata file
    page_sizes: Optional[List[int]] = None   # stored size of each 64 KiB page (0 = 65536)


@dataclass(**_SLOTS)
class Asset:
    name: str
    hash: int
    dds_index: int                       # texture-header slot, -1 for none
    unk: int
    data_slices: List[DataSlice] = field(default_factory=list)


@dataclass
class TocHeader:
    magic: int
    version: int
    file_table_decompressed_size: int    # 0x08
    file_table_compressed_size: int      # 0x0C
    first_data_slice_index: int          # 0x10
    data_slice_count: int                # 0x14  (MaxIndex + 1: the per-slice tables' length)
    data_file_count: int                 # 0x18  the texture-header SLOT count (152 bytes each)
    dds_count: int                       # 0x1C  15 in every archive; meaning unknown
    unk1: int
    unk2: int
    unk3: int
    unk4: int


@dataclass
class TocFile:
    header: TocHeader
    settings: dict
    locales: List[str]
    data_file_sizes: List[int]
    data_file_hashes: List[int]
    file_table_offset: int
    file_table_compressed: bytes
    has_sign: bool
    flag2_isencrypted: int
    preamble_end: int                    # start of the texture-header block


def _is_tag(buf, off):
    if off < 0 or off + TAG_SIZE > len(buf):
        return False
    return (struct.unpack_from("<Q", buf, off)[0] == TAG_MASSIVE
            and struct.unpack_from("<Q", buf, off + 40)[0] == TAG_UBISOFT)


def find_end_tag(buf):
    """Offset of the trailing 'massive'..'ubisoft' tag (the end of the file table)."""
    i = buf.rfind(b"massive\x00")
    while i >= 0:
        if _is_tag(buf, i):
            return i
        i = buf.rfind(b"massive\x00", 0, i)
    raise SdfError("no end tag: not a complete sdf.sdftoc")


def parse_toc(buf):
    """The sdf.sdftoc's header and preamble, and where its (encrypted) file table is."""
    if len(buf) < 0x60 + TAG_SIZE:
        raise SdfError("too short for an sdf.sdftoc (%d bytes)" % len(buf))
    magic, version = struct.unpack_from("<II", buf, 0)
    if magic != MAGIC_WEST:
        raise SdfError("not an sdf.sdftoc (magic 0x%08x, expected 'WEST')" % magic)
    if version != SUPPORTED_VERSION:
        log.warning("sdf.sdftoc version %d; this reader is made for %d", version, SUPPORTED_VERSION)
    vals = struct.unpack_from("<6i4I", buf, 8)
    h = TocHeader(magic, version, *vals)
    pos = 0x30
    if not _is_tag(buf, pos):
        raise SdfError("start tag not found at 0x30")
    pos += TAG_SIZE
    has_sign, flag2 = buf[pos] != 0, buf[pos + 1]
    pos += 2
    if has_sign:
        pos += SIGNATURE_SIZE
    settings = {}
    while pos + 8 <= len(buf):  # (hash, value) pairs while the hash is one the game writes
        hsh, val = struct.unpack_from("<Ii", buf, pos)
        name = SETTING_HASHES.get(hsh)
        if name is None:
            break
        settings[name] = val
        pos += 8
        if name == "MaxIndex":
            break
    locales = []
    for _ in range(10):  # 10 x 6-byte names (empty in this game)
        locales.append(buf[pos:pos + 6].split(b"\x00", 1)[0].decode("ascii", "replace"))
        pos += 6
    n = h.data_slice_count
    if n < 0 or pos + n * (4 + TAG_SIZE + 8) > len(buf):
        raise SdfError("per-slice tables run past the end of the file (%d slices)" % n)
    sizes = list(struct.unpack_from("<%dI" % n, buf, pos))
    pos += 4 * n
    pos += TAG_SIZE * n                    # one 'massive' tag per slice
    hashes = list(struct.unpack_from("<%dQ" % n, buf, pos))
    pos += 8 * n
    end = find_end_tag(buf)
    ft_off = end - h.file_table_compressed_size
    if ft_off < pos:
        raise SdfError("the file table overlaps the preamble: an unknown layout")
    return TocFile(h, settings, locales, sizes, hashes, ft_off, bytes(buf[ft_off:end]), has_sign,
                   flag2, pos)


def parse_asset_table(table, is_signed, version, progress=None):
    """Every Asset in the (decrypted, inflated) file table: a trie of name pieces, walked
    depth-first in the order the game lays it out. progress(done, total, sample) - done/total are
    byte offsets into the table (the furthest read so far), sample the last file's name."""
    assets = []
    buf = table
    unpack_from = struct.unpack_from
    v29 = version >= 0x29
    count_mask = 15 if v29 else 7
    flag_shift = 4 if v29 else 3
    enc_shift = 7 if v29 else 6
    total = len(buf) or 1
    hi = node = 0
    last_emit = 0.0
    last_name = None
    stack = [(0, "")]
    push, pop = stack.append, stack.pop
    visits, most = 0, 4 * len(buf) + 16      # (a tree visits each byte about once as a node:
    try:                                     # far more means its jumps go round in a circle)
        while stack:
            pos, name = pop()
            visits += 1
            if visits > most:
                raise SdfError("the file table's branches loop back on themselves: a damaged table")
            if progress is not None:
                node += 1
                if pos > hi:
                    hi = pos
                if (node & 0xFFF) == 0:
                    now = time.monotonic()
                    if now - last_emit >= 0.03:
                        progress(hi, total, last_name)
                        last_emit = now
                        time.sleep(0)  # (lets the window breathe while a worker parses)
            idc = buf[pos]
            pos += 1
            if idc == 0:
                raise SdfError("null id in the file table at 0x%x" % (pos - 1))
            if idc <= 0x1F:  # a piece of the name
                seg = buf[pos:pos + idc]
                pos += idc
                nul = seg.find(b"\x00")
                if nul != -1:
                    seg = seg[:nul]
                push((pos, name + seg.decode("latin1")))
                continue
            if idc < 65 or idc > 90:  # a branch: the jump target is walked second
                p_next = unpack_from("<I", buf, pos)[0]
                if p_next >= len(buf):
                    raise SdfError("a branch of the file table points past its end (0x%x)" % p_next)
                push((p_next, name))
                push((pos + 4, name))
                continue
            var = idc - 65
            count = var & count_mask
            flags = var >> flag_shift
            if count <= 0:
                continue
            hsh = unpack_from("<I", buf, pos)[0]
            packed = buf[pos + 4]
            pos += 5
            dds_size = packed & 3
            if dds_size:
                dds_index = int.from_bytes(buf[pos:pos + dds_size], "little")
                pos += dds_size
            else:
                dds_index = -1
            asset = Asset(name, hsh, dds_index, packed >> 2)
            slices = asset.data_slices
            for _ in range(count):
                saf = buf[pos]
                pos += 1
                is_compressed = (saf >> 5) & 1 == 1
                is_encrypted = (saf >> enc_shift) & 1 == 1
                no_page_size = v29 and (saf >> 6) & 1 == 1
                dsz_size = (saf & 3) + 1
                dsz = int.from_bytes(buf[pos:pos + dsz_size], "little")
                pos += dsz_size
                if is_compressed:
                    csize = dsz_size
                    if v29:
                        csize = buf[pos + 1]  # (after an unknown byte, always 2)
                        pos += 2
                    csz = int.from_bytes(buf[pos:pos + csize], "little")
                    pos += csize
                else:
                    csz = dsz
                off_size = (saf >> 2) & 7
                offset = int.from_bytes(buf[pos:pos + off_size], "little")
                pos += off_size
                index = unpack_from("<H", buf, pos)[0]
                pos += 2
                page_sizes = None
                if is_compressed:
                    pages = (dsz + 0xFFFF) >> 16
                    if pages > 1 and not no_page_size:
                        page_sizes = list(unpack_from("<%dH" % pages, buf, pos))
                        pos += 2 * pages
                    else:
                        page_sizes = [csz]
                if is_signed:
                    pos += 4
                slices.append(DataSlice(dsz, csz, is_compressed, v29 or (saf >> 7) & 1 == 1,
                                        is_encrypted, offset, index, page_sizes))
            assets.append(asset)
            last_name = name
            if flags:
                pos += 1 + 2 * buf[pos]
    except (IndexError, struct.error) as e:
        raise SdfError("the file table ends in the middle of an entry (%s)" % e) from None
    if progress is not None:
        progress(total, total, last_name)
    return assets


# ============================================================================ decryption
# The archive's encryption is
# undone by a `cipher` the caller hands in - the user's own Tsaheylu Extractor (its
# sdf_reader's functions, loaded at run time by game_source.Reader). What it needs:
#
#   cipher.decrypt_file_table(ct, progress=None) -> the inflated asset trie
#   cipher.decrypt_stream(ct)                    -> one decrypted stream (a page, or an
#                                                   unpaged slice), still Oodle-compressed
#
# A file that isn't encrypted needs no cipher at all.


class NoCipher:
    """Stands in when no cipher was given: anything encrypted is a clear error."""

    label = "none"

    def decrypt_file_table(self, ct, progress=None):
        raise SdfError("the archive's file list is encrypted, and no decryption was given "
                       "(the tool uses Tsaheylu Extractor's)")

    def decrypt_stream(self, ct):
        raise SdfError("this file is encrypted, and no decryption was given "
                       "(the tool uses Tsaheylu Extractor's)")


def inflate_file_table(cipher, ct, progress=None):
    """The sdf.sdftoc's file table: decrypted by `cipher`, inflated (zlib) - the asset trie."""
    try:
        return cipher.decrypt_file_table(ct, progress)
    except zlib.error as e:
        raise SdfError("the file table didn't decrypt to zlib data (%s): an unknown archive, or "
                       "the wrong decryption" % e) from None


def page_layout(decompressed_size, page_sizes):
    """[(stored size, decompressed size)] for each page of a compressed slice. A page whose two
    sizes match was stored as is (compression didn't shrink it): not Oodle, and not encrypted."""
    if not page_sizes or len(page_sizes) <= 1:
        csz = page_sizes[0] if page_sizes else 0
        return [(csz, decompressed_size)]
    out, rem = [], decompressed_size
    for psz in page_sizes:
        dsz = min(PAGE, rem)
        out.append((psz or PAGE, dsz))  # (a u16 page size of 0: a full stored 64 KiB page)
        rem -= dsz
    return out



# ============================================================================ the archive
STF_STRIDE = 152   # texture-header slot: [u32 length <= 148][STF or DDS header][padding]
_DATA_RX = re.compile(r"^sdf-([a-z])-(\d{4})(?:-(.+))?\.sdfdata$", re.IGNORECASE)


class SdfArchive:
    """One installed pack: its sdf.sdftoc and the sdf-X-NNNN.sdfdata files beside it.

    `oodle` is any object with decompress(src_bytes, out_size) -> bytes (pp_ooz, say); `cipher`
    undoes the encryption (see "decryption" above: the user's Tsaheylu Extractor). load() reads
    the file table; extract() is thread-safe."""

    def __init__(self, toc_path, oodle=None, cipher=None, cache_dir=None):
        self.toc_path = toc_path
        self.data_dir = os.path.dirname(os.path.abspath(toc_path))
        self.oodle = oodle
        self.cipher = cipher if cipher is not None else NoCipher()
        self.cache_dir = cache_dir  # (kept for callers; nothing is cached on disk here)
        self.assets = []
        self.header = None
        self.dds_block = b""
        self._files = None          # (letter, index) -> path, the data files that are installed
        self._files_lock = threading.Lock()
        self._local = threading.local()

    # ---- the listing ----------------------------------------------------------------------------
    def load(self, progress=None, parse_progress=None):
        """Read the file table. progress(done, total, sample) during the decryption (sample is
        None), parse_progress(done, total, sample) while the trie is walked."""
        with open(self.toc_path, "rb") as f:
            buf = f.read()
        tf = parse_toc(buf)
        table = inflate_file_table(
            self.cipher, tf.file_table_compressed,
            progress=(lambda d, t: progress(d, t, None)) if progress else None)
        if len(table) != tf.header.file_table_decompressed_size:
            log.warning("%s: file table is %d bytes, the header says %d", self.toc_path,
                        len(table), tf.header.file_table_decompressed_size)
        self.assets = parse_asset_table(table, tf.has_sign, tf.header.version,
                                        progress=parse_progress)
        self.header = tf.header
        self.dds_block = buf[tf.preamble_end:tf.file_table_offset]
        return self

    # ---- texture headers --------------------------------------------------------------------
    def _texture_header(self, dds_index):
        """The header the game puts in front of a texture's data: slot `dds_index` of the TOC's
        texture-header table (an STF descriptor or a DDS header). b'' for none."""
        if dds_index is None or dds_index < 0:
            return b""
        off = dds_index * STF_STRIDE
        if off + 8 > len(self.dds_block):
            return b""
        ln = struct.unpack_from("<I", self.dds_block, off)[0]
        if not 0 < ln <= STF_STRIDE - 4:
            return b""
        hdr = self.dds_block[off + 4:off + 4 + ln]
        return hdr if hdr[:4] in (b"STF\x02", b"DDS ") else b""

    # ---- data files --------------------------------------------------------------------------
    def _data_files(self):
        if self._files is None:
            with self._files_lock:
                if self._files is None:
                    found, pref = {}, {}
                    try:
                        names = sorted(os.listdir(self.data_dir))
                    except OSError:
                        names = []
                    for n in names:
                        m = _DATA_RX.match(n)
                        if not m:
                            continue
                        key = (m.group(1).upper(), int(m.group(2)))
                        loc = (m.group(3) or "").lower()
                        # the plain name first, then en-US, then the first locale in name order
                        rank = 0 if not loc else 1 if loc == "en-us" else 2
                        if key not in found or rank < pref[key]:
                            found[key], pref[key] = os.path.join(self.data_dir, n), rank
                    self._files = found
        return self._files

    def _blob(self, idx):
        """The path of data file `idx` (0-999 A, 1000-1999 B, ...)."""
        letter = chr(ord("A") + idx // 1000)
        path = self._data_files().get((letter, idx))
        if path is None:
            self._files = None  # (installed since the listing? look once more)
            path = self._data_files().get((letter, idx))
        if path is None:
            raise FileNotFoundError(
                "data file sdf-%s-%04d.sdfdata isn't in %s - that part of the game isn't "
                "installed, so this file can't be read" % (letter, idx, self.data_dir))
        return path

    def _read(self, idx, offset, size):
        handles = getattr(self._local, "handles", None)
        if handles is None:
            handles = self._local.handles = {}
        f = handles.get(idx)
        if f is None:
            if len(handles) >= 8:  # (a few open per thread; the oldest goes)
                handles.pop(next(iter(handles))).close()
            f = handles[idx] = open(self._blob(idx), "rb")   # noqa: SIM115 (kept open: a small cache, closed as it fills)
        have = os.fstat(f.fileno()).st_size
        if size < 0 or offset < 0 or offset + size > have:   # (checked before anything is read)
            raise SdfError("%s holds %d bytes; the file list wants %d at offset %d"
                           % (os.path.basename(f.name), have, size, offset))
        f.seek(offset)
        data = f.read(size)
        if len(data) != size:
            raise SdfError("%s ends early: %d of %d bytes at offset %d"
                           % (os.path.basename(f.name), len(data), size, offset))
        return data

    def close(self):
        """Close this thread's open data files (others close when their threads end)."""
        for f in (getattr(self._local, "handles", None) or {}).values():
            f.close()
        self._local.handles = {}

    # ---- extraction ----------------------------------------------------------------------------
    def _decompress(self, data, size, what):
        if self.oodle is None:
            raise SdfError("%s is compressed and no Oodle decoder was given" % what)
        out = self.oodle.decompress(data, size)
        if len(out) != size:
            raise SdfError("%s: a page decoded to %d bytes, not %d" % (what, len(out), size))
        return out

    def extract(self, asset):
        """The file's bytes as the game has them: its texture header (if any), then every slice
        decrypted and decompressed. Thread-safe."""
        parts = []
        hdr = self._texture_header(getattr(asset, "dds_index", -1))
        if hdr:
            parts.append(hdr)
        name = getattr(asset, "name", "?")
        whole = sum(max(0, s.decompressed_size) for s in asset.data_slices)
        if whole > MAX_FILE_BYTES:
            raise SdfError("%s would be %d bytes, past the %d a game file can be: a damaged file list"
                           % (name, whole, MAX_FILE_BYTES))
        for s in asset.data_slices:
            comp = self._read(s.index, s.offset, s.compressed_size)
            if not s.is_compressed:
                if len(comp) < s.decompressed_size:   # (a short file read as whole would be wrong bytes)
                    raise SdfError("%s: a stored slice holds %d bytes, the file list says %d"
                                   % (name, len(comp), s.decompressed_size))
                if s.is_encrypted:
                    comp = self.cipher.decrypt_stream(comp)
                    if len(comp) < s.decompressed_size:
                        raise SdfError("%s: a stored slice decrypted to %d bytes, not %d"
                                       % (name, len(comp), s.decompressed_size))
                parts.append(comp[:s.decompressed_size])
                continue
            layout = page_layout(s.decompressed_size, s.page_sizes)
            if len(layout) > 1 and sum(p for p, _d in layout) != len(comp):
                raise SdfError("%s: its pages add up to %d bytes, the slice is %d"
                               % (name, sum(p for p, _d in layout), len(comp)))
            if len(layout) == 1:  # one page: Oodle (decrypted first), unless it was stored
                page = self.cipher.decrypt_stream(comp) if s.is_encrypted else comp
                try:
                    parts.append(self._decompress(page, s.decompressed_size, name))
                except (SdfError, ValueError, OSError):
                    if len(comp) != s.decompressed_size:
                        raise
                    parts.append(bytes(comp))  # stored as is: never compressed, never encrypted
                continue
            out, pos = bytearray(), 0
            for psz, dsz in layout:
                page = comp[pos:pos + psz]
                pos += psz
                if psz == dsz:
                    out += page          # stored as is: never compressed, never encrypted
                    continue
                if s.is_encrypted:
                    page = self.cipher.decrypt_stream(page)
                out += self._decompress(page, dsz, name)
            if len(out) != s.decompressed_size:
                raise SdfError("%s: its pages decoded to %d bytes, the file list says %d"
                               % (name, len(out), s.decompressed_size))
            parts.append(bytes(out))
        return b"".join(parts)

