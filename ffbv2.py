#!/usr/bin/env python3
# AFoP Mesh Tool copy of Pandora Paint's ffbv2.py (ffBV2 build as of 2026-12-13), changed only to run on
# Blender's Python 3.11 (one f-string). Keep in step with the Pandora Paint original.
"""ffbv2.py — Snowdrop ffBV2 reader / writer / editor (Avatar: Frontiers of Pandora). No dependencies.

What this file does:
  * read:   any ffBV2 binary -> its SJSON text (dw_load / dw_open / dw_document; `doc`)
  * write:  SJSON text -> ffBV2 binary, byte-exact (sj_compile; `compile`, `roundtrip`, `validate`)
  * unbake: a compiled graph -> its authored copy (graph_unbake; `unbake`)
  * edit:   graphs as a document (GraphDoc: add / connect / clone / remove / shader pins / check;
            `gnodes`, `gpins`, `gcheck`, `gclone`, `gexpose`), constant values in both halves of a
            compiled graph (`graphset`), layer containers (`layerunpack` / `layerpack` / `layeradd`),
            ids (`newid`, `combine`), text checks (`lint`).

The corpus scans, surveys and the constant-order research live in ffbv2_research.py, which imports
this file. The format itself is described in ffbv2_spec.md.

    python3 ffbv2.py help
"""

from __future__ import annotations

import zlib
import math
import argparse
import collections
import glob
import json
import os
import re
import struct
import sys
import time
from dataclasses import dataclass

MAGIC = b"\xffBV2\x10"


# ═══════════════════════════════════════════════════════════════════════════════════════════════
# 1. VARINT — low 2 bits of byte 0 = number of EXTRA bytes
# ═══════════════════════════════════════════════════════════════════════════════════════════════
def read_varint(buf, i):
    b = buf[i]
    extra = b & 3
    val = b >> 2
    for k in range(extra):
        val |= buf[i + 1 + k] << (6 + 8 * k)
    return val, 1 + extra


def read_varint4(buf, i):
    """As read_varint, but a "width 3" varint consumes a FOURTH byte carrying bits 22+.

    `byte0 & 3 == 2` announces three bytes and LIES. Proven byte-level on ban_screech's lastNodeId:
        bytes 32 7a 14 01  ->  3-byte read = 83875,  4-byte read = 1132451 = the DOCUMENT's value
    and confirmed again by the NEXT token then landing on a container, as `layers` requires.
    """
    b = buf[i]
    extra = b & 3
    val = b >> 2
    for k in range(extra):
        val |= buf[i + 1 + k] << (6 + 8 * k)
    w = 1 + extra
    if w == 3 and i + 3 < len(buf):
        val |= buf[i + 3] << 22
        w = 4
    return val, w


# ═══════════════════════════════════════════════════════════════════════════════════════════════
# 2. CONTAINER — the string pool IS the document
#
#    ★ ENTRY STREAM: each entry is  (len(string) << 1) | is_key.  39/39 exact.
#      It holds ONLY the length and a key/value flag. No nesting, no offsets, no types.
#
#    ★ THE POOL IS THE DOCUMENT, in depth-first order, first occurrence only.
#      Proven: 408 consecutive exact matches walking a document against its pool.
#
#    ★ THE POOL PAIRS KEYS WITH VALUES. A string-valued field's value sits at
#      pool[index_of(field) + 1].  79.1% vs a 0.4% control.
#      This also explains the long-standing "only even pool indices are referenced" parity:
#      field names and their string values ALTERNATE in the pool.
# ═══════════════════════════════════════════════════════════════════════════════════════════════
def _is_string_content(data, p, L):
    if p + L > len(data):
        return False
    if b"\x00" in data[p:p + L]:
        return False
    return p + L >= len(data) or data[p + L] == 0


class Container:
    __slots__ = ("prefix", "entry_start", "entry_values", "header_skip",
                 "strings", "table_raw", "footer", "geometry")

    def __init__(self, prefix, entry_start, entry_values, header_skip,
                 strings, table_raw, footer, geometry):
        self.prefix = prefix
        self.entry_start = entry_start
        self.entry_values = entry_values
        self.header_skip = header_skip
        self.strings = strings
        self.table_raw = table_raw
        self.footer = footer
        self.geometry = geometry

    @property
    def pool_size(self):
        return len(self.strings)

    def serialize(self) -> bytes:
        return self.prefix + self.table_raw + self.footer + self.geometry


def _segment_at(data, count, entry_start):
    j = entry_start
    vals = []
    try:
        for _ in range(count):
            v, w = read_varint(data, j)
            vals.append(v)
            j += w
    except IndexError:
        return None
    if j > len(data):
        return None
    estart = j
    best = None
    for P in range(0, 10):
        for H in range(0, 8):
            p = estart + P
            strings = []
            ok = True
            for v in vals[H:]:
                if v == 0:
                    # ★★★★★★★★★★★★★ **A ZERO-LENGTH ENTRY IS THE EMPTY STRING `""`. IT IS A POOL
                    #   MEMBER AND IT OCCUPIES AN INDEX.**
                    #
                    #   The old code advanced past the NUL and `continue`d **WITHOUT APPENDING**, so
                    #   the pool LOST the empty string and **EVERY INDEX AFTER IT SHIFTED BY ONE.**
                    #   That is why `'Dummy'` kept appearing at two different pool indices and why
                    #   key/value bindings looked scrambled.
                    #
                    #   ★ FOUND BY ACCOUNTING FOR **EVERY BYTE** OF A 159-BYTE FILE
                    #     (`t[6208,1024,128]_b[0].mbucket`). Its 7 entries decode as
                    #     `raw = (len << 1) | is_key`:
                    #
                    #         13 -> len  6, key  'matrix'
                    #          9 -> len  4, key  'name'
                    #         10 -> len  5, ---  'Dummy'
                    #         39 -> len 19, key  'perfCheckupSequence'
                    #        **0 -> len  0, ---  ''**          <- THE EMPTY STRING
                    #          9 -> len  4, key  'type'
                    #          7 -> len  3, key  'uid'
                    #
                    #     **H0 == 7. WE BUILT 6.** And the 7 leftover bytes were being handed back as
                    #     a "FOOTER" -- `70 65 00 75 69 64 00` = `"pe\0uid\0"` -- **WHICH IS JUST THE
                    #     TAIL OF THE STRING TABLE, CUT OFF MID-STRING.**
                    #
                    #   ★★★ `H0 == entries` IS THE ONE LAW THAT NEVER FAILED IN 617,769 FILES -- AND IT
                    #       HAS BEEN SAYING THE POOL IS SHORT BY ONE THIS WHOLE TIME.
                    strings.append("")
                    p += 1
                    continue
                L = v >> 1
                if not _is_string_content(data, p, L):
                    ok = False
                    break
                strings.append(data[p:p + L].decode("latin1"))
                p += L + 1
            # ★★★★★ A **LEADING ZERO ENTRY IS HEADER, NOT A MARKER.**
            #
            #   `_header.mbakedlevel`:  entry_values = [797515, 0, 33, 33, 19, ...]
            #                                           ^header  ^A LEADING ZERO
            #   The search picks H=1 (skipping 797515), and the NEXT entry -- a ZERO -- is then read
            #   as a LENGTH-0 MARKER, which maps to the EMPTY STRING at pool index 0. **EVERY
            #   SUBSEQUENT LOOKUP SHIFTS BY ONE.**
            #
            #       deref(0) = ''                  (should be `_bakeErrorsCount`)
            #       deref(2) = '_bakeErrorsCount'  (should be `_bakeIsFinalBake`)
            #
            #   Keys then dereference to TIMESTAMPS and FILE PATHS, `_iskey` fails, and the 22-key
            #   root SPLITS INTO {_bakeErrorsCount, _bakeIsFinalBake} + {_bakeTime}.
            #
            #   ★ AND THE TIE IS SILENT: H=1 and H=2 yield the SAME NUMBER OF STRINGS, so
            #     "maximise the pool" has no reason to prefer either -- **it just takes the first.**
            #     A metric that cannot distinguish the right answer from the wrong one is not
            #     selecting; it is guessing.
            #   ⚠ AND THE RULE MUST BE NARROW. A leading zero **CAN** be a legitimate marker: when
            #     H == 0 the table starts at entry 0 and a zero there is a real length-0 string.
            #     Forcing H up in those files took `.mshadergraph`'s mean shortfall from 30 to 54.
            #     **Only skip a zero that FOLLOWS an already-skipped header entry (H >= 1).**
            if H >= 1:
                H2 = H
                while H2 < len(vals) and vals[H2] == 0:
                    H2 += 1
                if H2 != H:
                    continue                    # this H is wrong; H2 gets its own pass
            if ok and strings and (best is None or len(strings) > len(best[2])):
                best = (P, H, strings, p, vals, estart)
    # ★★ AN EMPTY STRING POOL IS LEGAL. `best` was only ever set `if ok and strings`, so a document
    #    with NO STRINGS produced no candidate at ANY `entry_start`, and `parse()` raised
    #    "no valid entry-length segmentation".
    #
    #    **12,500 FILES IN THE CORPUS FAIL THIS WAY** -- `layerdata.mlayer` (31,012 files of that
    #    extension) is pure NUMERIC layer data; `.manimevent` likewise. They are not corrupt and
    #    they are not a different format. **The parser refused to believe a document can contain no
    #    strings.**
    #
    #    Same error as everything else: `p_eyeexpression` has strings, every test file had strings,
    #    so strings became MANDATORY. And `--verify` reported 1,858/1,858 = 100.00% throughout,
    #    because a file that cannot be parsed is never counted.
    if best is None and count == 0:
        return (0, 0, [], estart, vals, estart)
    return best


def parse(path_or_bytes) -> Container:
    data = (path_or_bytes if isinstance(path_or_bytes, (bytes, bytearray))
            else open(path_or_bytes, "rb").read())
    data = bytes(data)
    if data[:5] != MAGIC:
        raise ValueError("not an ffBV2 file (bad magic)")
    count, cw = read_varint(data, 5)
    # ★ TRY EVERY entry_start AND KEEP THE ONE THAT RECOVERS THE MOST STRINGS.
    #
    #   The old parser hardcoded entry_start by count-width ({1:[12,13], 2:[14], 3:[16]}) and took
    #   the FIRST candidate that produced a valid walk. For `wildlife_direhorse_saddle_movement`
    #   that is 14, which walks cleanly and yields 74 strings — but entry_start 13 yields 75,
    #   including the final `savecount`. The pool was silently one string short, and the tail then
    #   began INSIDE the string table (its first bytes were literally "savecoun...").
    #
    #   A walk that succeeds is not the same as a walk that is right. Maximise, don't short-circuit.
    # ★★ THE HEADER IS DETERMINISTIC: magic(5) + the COUNT varint + **FOUR MORE HEADER VARINTS**.
    #
    #      p_eyeexpression:  ff425632 10 | 68 | 30 00 35 01 ed 00 | entries...
    #                          magic     count      4 VARINTS        entry_start = 12
    #
    #   That rule agrees with the "try every offset, maximise the pool" search on **1,813/1,871
    #   files (96.9%)**. It is not universal (some headers carry more), so the search still runs --
    #   BUT FOR AN **EMPTY POOL THERE IS NOTHING TO MAXIMISE**, and the rule is the only source of
    #   truth. Without it, `entry_start` for those files was whatever the loop happened to try first.
    #
    #   ⚠ THIS WAS THE OPEN QUESTION -- "the offset cannot be derived, upload a file". It CAN be
    #     derived. The file confirmed it (`.manimevent`: rule 10, search 10 -- and the document is
    #     simply EMPTY: 13 bytes, 0 strings, 0 objects, 3 pad bytes).
    if count == 0:
        j = 5
        for _ in range(5):                      # the count, then four more
            _v, w = read_varint(data, j)
            j += w
        seg = _segment_at(data, count, j)
        if seg is not None:
            P, H, strings, walk_end, vals, estart = seg
            tstart = estart + P
            return Container(data[:tstart], j, vals, H, strings,
                             data[tstart:walk_end], b"", data[walk_end:])

    seg = None
    # ★★★★★★★★ **`H0` IS THE ENTRY COUNT -- AND `len(strings)` MUST EQUAL IT.**
    #
    #   The old rule was "keep whatever segmentation RECOVERS THE MOST STRINGS". That is a
    #   heuristic, and it silently preferred a parse that **DROPPED THE EMPTY STRING** (an `""`
    #   adds nothing to the score) -- shifting every pool index after it by one.
    #
    #   `H0 == entries` is the ONE LAW that survives all 617,769 files with ZERO failures.
    #   **SCORE AGAINST THE LAW, NOT AGAINST A HEURISTIC.**
    # ★★★★★★★★★ **`entry_start` MUST BE VARINT-ALIGNED.** The header is a run of whole varints
    #   starting at `len(MAGIC)`; the entry table begins where that run ends. An `entry_start` that
    #   lands MID-VARINT slices the header and reads a spurious leading `0` -- which, now that zeros
    #   are EMPTY STRINGS, still produces the right COUNT and therefore TIES with the correct parse.
    #
    #   `t[6208,1024,128]_b[0].mbucket`: the header is bytes 5..11 (`1c 20 00 a4 ad 00` -> five
    #   varints: 7, 8, 0, 41, 43). **`es = 10` IS NOT REACHABLE** -- it cuts the last varint in half.
    #   Accepting it produced `['', 'matrix', 'name', 'Dummy', 'perfCheckupSequence', '', 'type']`
    #   -- a phantom leading `''` and **`'uid'` FALLING OFF THE END.**
    aligned = set()
    _i = len(MAGIC)
    while _i <= len(data) and len(aligned) < 12:
        aligned.add(_i)
        try:
            _v, _w = read_varint(data, _i)
        except Exception:
            break
        if _w <= 0:
            break
        _i += _w

    entry_start = None
    for es in range(10, 20):
        if es not in aligned:
            continue                                     # ★ mid-varint: not a real boundary
        cand = _segment_at(data, count, es)
        if cand is None:
            continue
        exact = (len(cand[2]) == count)
        if seg is None:
            seg, entry_start = cand, es
            continue
        cur_exact = (len(seg[2]) == count)
        if exact and not cur_exact:
            seg, entry_start = cand, es                  # ★ an EXACT pool beats a bigger one
        elif exact == cur_exact and len(cand[2]) > len(seg[2]):
            seg, entry_start = cand, es
    if seg is None:
        raise ValueError("no valid entry-length segmentation")
    P, H, strings, walk_end, vals, estart = seg
    tstart = estart + P
    # ★ THE TAIL STARTS IMMEDIATELY AFTER THE STRING TABLE. THERE IS NO FOOTER.
    #
    #   The old parser consumed "all printable bytes after the table" as a footer. That is a
    #   heuristic, and it EATS THE TAIL whenever the tail's first bytes happen to be printable
    #   ASCII. `giveup.manimsubsys` begins with 0x62 — the letter 'b' — which is the FIRST BYTE of
    #   the first connection's varint. Swallowing it shifted every token in the file.
    #
    #   Symptom: the head varint decoded to 4412 instead of 1129624, and 1129624 >> 8 == 4412
    #   exactly — a whole byte had been shaved off the front. 47 of 226 files failed to decode
    #   their connections for this reason and NOT for any reason to do with the wiring format.
    #
    #   Measured: with the boundary corrected, 21 files fix at a 1-byte shift and 20 more at 3.
    return Container(data[:tstart], entry_start, vals, H, strings,
                     data[tstart:walk_end], b"", data[walk_end:])


# ═══════════════════════════════════════════════════════════════════════════════════════════════
# 3. TOKENS
#
#    ★ TAG = TYPE.  Every varint payload is `(value << 2) | tag`:
#         tag 0 -> INTEGER   (negatives stored as MAGNITUDE in records)
#         tag 1 -> compiler-internal; never document content. A reader ignores it.
#         tag 2 -> REFERENCE (index < pool_size => string; >= => node)
#         tag 3 -> REFERENCE, **or a BOOLEAN**: value 1 = true, 2 = false.
#                  Which one comes from the SCHEMA. A `true` is byte-identical to a ref to pool[1].
#
#    ⚠ THE WIDTH DOES NOT TELL YOU THE TYPE. The old rule ("2+ byte varint = reference") shredded
#      integers into phantom references — 3,746 `r` + 1,337 `R` tokens in one ground-truth file
#      were plain document integers, ZERO read correctly. It also manufactured the 256-million
#      "node ids" that faked a saturated id space.
#
#    ★ FLOATS have TWO FORMS.
#      (a) marker token, 5 bytes: float_bits = (u32(tok[1:5]) >> 2) | (tok[0] << 28)
#          The payload is SHIFTED LEFT BY TWO and the top nibble lives in the marker byte.
#          89% of tokenised floats, against 0.7% for the old "raw IEEE after the marker" reading.
#      (b) raw IEEE f32 arrays in packed regions (geometry, capsules, world coords >= 2.0).
#      A float token carries its SOURCE BYTES: packed regions contain SIGNALLING NaNs, and a
#      signalling NaN cannot survive a Python float (0x7fb2d61b -> 0x7ff2d61b). Re-emitting from
#      the value alone silently flipped a bit and broke byte-exactness.
# ═══════════════════════════════════════════════════════════════════════════════════════════════
@dataclass
class Tok:
    kind: str          # 'L' 1-byte | 'r' 2 | 'R' 3 | 'Q' 4 | 'F' float
    value: float
    off: int
    raw: bytes = None  # 'F' only — the exact source bytes


def float_bits_from_token(tok5: bytes) -> int:
    """★★★★★★★★★★★★ A FLOAT IS **RAW IEEE-754** AFTER THE `0x03` MARKER. NO BIT-SHUFFLING.

    The old decode was `((u >> 2) | (tok5[0] << 28))` -- it assumed a float carries the SAME 2-BIT
    TAG SHIFT as a varint. **IT DOES NOT.** The four bytes after `0x03` are a plain little-endian
    IEEE-754 float.

    ⚠⚠⚠ **AND THE BYTE-EXACT ROUND-TRIP NEVER NOTICED**, because `encode_tail` writes the SOURCE
         BYTES back verbatim for a float. **1,877/1,877 PASSED WHILE EVERY FLOAT IN THE FORMAT WAS
         DECODED TO GARBAGE.** The same blindness as the `0x03` opener collision.

    ★★★★★ **PROVEN BY THE FILENAME.** `t[6208,1024,128]_b[0].mbucket` -- a terrain bucket whose name
          IS its tile coordinate. Its `matrix` floats:

              03 0000803f  ->  old: 1.75      **-> 0x3f800000 = 1.0**      (scale)
              03 2e4fc245  ->  old: 3.5e-09   **-> 0x45c24f2e = 6217.6**   (~6208 !)
              03 e2988144  ->  old: 2.3e-09   **-> 0x448198e2 = 1036.8**   (~1024 !)
              03 09063943  ->  old: 1.5e-09   **-> 0x43390609 =  185.0**   (~128  !)

          **THE TRANSLATION MATCHES THE TILE COORDINATES IN THE FILENAME.** Three 1.0s for the scale.
          That is not a coincidence -- it is the ground truth the format hands you for free.

    ★ FOUND BY READING A 159-BYTE FILE. **THE SMALLEST INSTANCE OF A FORMAT IS ITS SPEC.**
    """
    return struct.unpack_from("<I", tok5, 1)[0]


def tokenize(tail: bytes, demote=None):
    """★★★★★★★★★★ **`0x03` IS BOTH THE FLOAT PREFIX *AND* THE VARINT FOR `null`.**

    `null` is object id 0, so its token is raw **3** -- and `3 >> 2 == 0`, which makes it an
    **OPENER**. The tokenizer reads `0x03` and greedily eats FIVE BYTES as a float. Sometimes that
    is right. Sometimes those five bytes are **`null` (AN OPENER) FOLLOWED BY FOUR MORE TOKENS.**

    ⚠⚠⚠ **THE CONTAINER ROUND-TRIPS BYTE-EXACTLY EITHER WAY.** `encode_tail` writes back the source
         bytes for a float, and `write_varint(3)` is the same single byte. **THE 1,877/1,877
         BYTE-EXACT ROUND-TRIP CANNOT SEE THIS BUG.** That is why it has passed for months while the
         object model sat at 10%.

    ★★★ FOUND BY DIFFERENTIAL ANALYSIS ACROSS THE CORPUS -- comparing files where the walk is
        PROVABLY CORRECT (C13 & C14 & C17) against files where it is not, and asking **WHERE DOES
        THE WALK FIRST GO WRONG?** The answer, in the top divergence signatures:

            50x   ('F', 'F', 0, 4, 50)      <- TWO FLOATS, then the next object opens
            19x   ('F', 'F', 0, 2, 10)      <- TWO FLOATS again

        **THE OBJECT IMMEDIATELY BEFORE THE FIRST SELF-REFERENCE ENDS IN TWO FLOAT TOKENS.**
        An object is `[opener][header]` -- **TWO TOKENS.** A misread float pair is a LOST OBJECT is
        an ID SHIFT is a SELF-REFERENCE. That is the entire C17 signature.

    ★ AND `g_p_vanity` SETTLES IT NUMERICALLY:
            header says **13** · floats ON -> **12** (short 1) · floats OFF -> **14** (over 1)
        **THE TRUTH IS IN BETWEEN. SOME 0x03 ARE FLOATS, SOME ARE OPENERS.**

    MEASURED, blanket ON vs blanket OFF (448 files):
                                C12        C17     self-refs   mean|err|
            floats ON        47/448     94/448      1,684        39.5
            floats OFF       32/448     54/448      1,443        36.7
        **BOTH ARE WRONG.** 46,912 float tokens across 125 files -- 36,396 inside DICTs (those are
        almost certainly REAL floats: node values) and 10,503 inside ARRAYS.

    -> **THE DISAMBIGUATION IS POSITIONAL**, exactly like the `raw 2` key/opener collision:
         * at an **OBJECT BOUNDARY** (the walk is expecting an opener) -> `0x03` is **`null`, an OPENER**
         * inside a **VALUE RUN** -> it is a **FLOAT**
       The tokenizer runs BEFORE the walk and cannot know which. **THE TOKEN STREAM MUST BECOME
       RE-INTERPRETABLE:** keep the 5 bytes, but let the walk SPLIT a float back into
       `null + varints` when it needs an opener there.
       ★ AND THE REFEREE IS FREE: `Graph.object_count()` -- the header's own count, on every file.
    """
    toks = []
    i, n = 0, len(tail)
    demote = demote or ()
    while i < n:
        b = tail[i]
        if b == 0x03 and i not in demote:
            if i + 5 > n:
                break
            raw = bytes(tail[i:i + 5])
            fv = struct.unpack("<f", struct.pack("<I", float_bits_from_token(raw)))[0]
            toks.append(Tok("F", fv, i, raw))
            i += 5
        else:
            v, w = read_varint4(tail, i)
            toks.append(Tok("LrRQ"[w - 1], v, i, bytes(tail[i:i + w])))
            i += w
    return toks


WIDTH = {"L": 1, "r": 2, "R": 3, "Q": 4}
VARINT_BITS = {1: 6, 2: 14, 3: 30, 4: 30}


class Graph:
    def __init__(self, data: bytes):
        self.data = data
        self.container = parse(data)
        self.strings = list(self.container.strings)
        self.pool_size = len(self.strings)
        self.tail = data[len(data) - len(self.container.geometry):]
        self.tokens = tokenize(self.tail)

    def retokenize(self, demote):
        """★ Re-read the tokens with the given BYTE OFFSETS demoted from float to `null`."""
        self.tokens = tokenize(self.tail, demote)
        self.ext = ""                            # ★ set by load(); the object-count offset needs it

    @property
    def nobj_hint(self):
        h = header(self.data)
        return h["nobj"] if h else 0

    def key_strings(self):
        E = list(self.container.entry_values[self.container.header_skip:])
        return [s for s, v in zip(self.strings, E) if v & 1]

    # ★★ A REFERENCE ADDRESSES THE *ENTRY* STREAM, AT DOUBLE INDEX.
    #
    #       string = pool[ entry_index ]   where   entry_index = (value >> 2) // 2
    #
    #   The entry stream contains MARKER entries (value 0) that consume an entry but produce no
    #   string, so the ENTRY index and the STRING index diverge. Mapping the token straight onto the
    #   string list scores 0.1%. Mapping it through the entry stream, at half the value, scores
    #   85.5% against a 1.0% control.
    #
    #   This is why so many references looked like "noderefs" (value >= pool_size): the value is
    #   TWICE an index, so it runs off the end of the string list by construction. There was never a
    #   saturated node-id space — just an index scaled by two.
    def _entry_to_string(self):
        """⚠⚠⚠ **AN UNRESOLVED CONTRADICTION. DO NOT "FIX" THIS WITHOUT READING THIS NOTE.**

        This map SKIPS zero-length entries (marking them `-1` -> the empty string). Since
        `_segment_at` now APPENDS `""` for every zero entry, **entry index and pool index ought to be
        THE SAME, and this map ought to be the IDENTITY.**

        ★ ON THE 159-BYTE FILE, IDENTITY IS **PROVABLY CORRECT**:
              pool `['matrix','name','Dummy','perfCheckupSequence', **''**, 'type','uid']`
              v=10 -> v//2 = 5 -> pool[5] = **'type'**   (the skipping map returns **''**)
              v=12 -> v//2 = 6 -> pool[6] = **'uid'**    (the skipping map returns **'type'**)
          And the skipping map's shift is EXACTLY why `_iskey` says FALSE for `'type'`, the key run
          **BREAKS AT 2**, and a dict whose header says **5 KEYS** decodes as
          `{'name': '', 'perfCheckupSequence': 'type'}`.

        ✗ **BUT CORPUS-WIDE, IDENTITY IS FIVE TIMES WORSE:**

                                              count✓   C17   FULLY
              deref SKIPS empties (this map)     941    165     157
              **deref IDENTITY**                 **189**   126     123

          (bounds-guarded; the collapse is not an IndexError.)

        ★★★★★ **BOTH FACTS ARE TRUE. THEREFORE THE MODEL OF `deref` IS INCOMPLETE** -- the `v // 2`
              indexing must NOT be uniform across files. **DO NOT SHIP THE IDENTITY MAP ON THE
              STRENGTH OF ONE FILE.** Find what makes `v // 2` mean something different elsewhere
              (candidates: `header_skip`, the `P` padding offset in `_segment_at`, or a second
              entry stream), and THEN both will agree.

        ⚠ AND NOTE: **THE OBJECT COUNT STILL MATCHED THE HEADER WITH THE DEREFERENCE SHIFTED.**
          C12 CANNOT catch this class of bug. Only reading a dict KEY BY KEY did.
        """
        if getattr(self, "_e2s", None) is None:
            e2s, si = {}, 0
            for ei, v in enumerate(self.container.entry_values[self.container.header_skip:]):
                if v == 0:
                    e2s[ei] = -1        # ★ a MARKER entry: zero length -> the EMPTY STRING
                    continue
                e2s[ei] = si
                si += 1
            self._e2s = e2s
        return self._e2s

    def object_count(self):
        """★★★★★★★★★★★★ THE OBJECT COUNT, FROM **THE ROOT POINTER IN THE FILE HEADER**.

            MAGIC(5) | H0 | H1 | H2 | H3 | H4 [| H5 | H6] | string table ...

        ★★★ **THE HEADER IS VARIABLE-LENGTH** -- 1,817 files have FIVE varints, 37 have SIX, 23 have
            SEVEN. Reading `H1` by POSITION is therefore fragile. **THE ROOT POINTER IS NOT AT A
            FIXED INDEX -- IT IS THE LAST NON-ZERO VARINT, AND ITS *VALUE* IDENTIFIES IT:**

                **root_ref == 4*N + 11**        <- 1,876 / 1,877  (99.9%)

            because an object reference is `raw = id*4 + 3` (tag3), the ids run `3 .. N+2`, and the
            ROOT IS THE LAST OBJECT. So the header literally stores a REFERENCE TO THE ROOT, and:

                **N = (root_ref - 11) // 4   =   THE OBJECT COUNT**

        ★★★★★ **THIS CONFIRMS THE OBJECT COUNT WITHOUT TOUCHING THE WALK.** Two header fields --
              `H1` and the root pointer -- agree with each other arithmetically. The old test
              (`root.nodesById`) was read THROUGH the walk and could never have proved this.

        ★ FOUND BY **READING THE SMALLEST FILES** (13 bytes, 159 bytes, 581 bytes). In a minimal file
          every header field is FORCED, and `4*H1 + 11` fell out of six rows of a table. Months of
          staring at 600-byte shader graphs never produced it.
          **THE SMALLEST INSTANCE OF A FORMAT IS ITS SPEC.**

        ⚠ ONE KNOWN EXCEPTION: `_header.mbakedlevel` (8.4 MB, 202,350 objects) --
          `[58574, 0, 199376, 0, 0, 1171684, 0]`. Its last non-zero varint is NOT `4*N + 11`
          (`1171684 & 3 == 0`, so it is not even a tag3 ref). **A DIFFERENT HEADER LAYOUT EXISTS FOR
          SOME LARGE DOCUMENTS. DO NOT ASSUME THIS LAW HOLDS AT SCALE UNTIL THE CORPUS SAYS SO.**
        """
        pre = self.container.prefix
        i = len(MAGIC)
        hs = []
        while i < self.container.entry_start and len(hs) < 8:
            v, w = read_varint(pre, i)
            hs.append(v)
            i += w
        if len(hs) < 2:
            return None
        nz = [x for x in hs[1:] if x]                 # H0 is the ENTRY count -- skip it
        if not nz:
            return None
        root_ref = nz[-1]                             # ★ the LAST NON-ZERO varint
        if root_ref >= 11 and (root_ref - 11) % 4 == 0:
            n = (root_ref - 11) // 4
        else:
            n = hs[1]                                 # fall back to H1 positionally
        return n + OBJECT_COUNT_OFFSET.get(self.ext, 0)

    def deref(self, v):
        """A reference value -> the pool string it names, or None.

        ★ A reference to a MARKER entry (length 0) is the EMPTY STRING. Skipping markers instead of
          mapping them made every such reference look like a "noderef" — the last stray `WeaponBone`
          error was a `""` that had been rendered as the node id -55.
        """
        si = self._entry_to_string().get(v // 2)
        if si is None:
            return None
        return "" if si < 0 else self.strings[si]

    # ═══════════════════════════════════════════════════════════════════════════════════════════
    # ★★★★★ THE DEREF SHIFT IS RESOLVED:  index = value >> 2   (NOT (value>>2)//2).
    # ═══════════════════════════════════════════════════════════════════════════════════════════
    #
    #   The doubled index `(v>>2)//2` in `deref()` above was a DOCUMENTED UNRESOLVED CONTRADICTION.
    #   The ROOT INVARIANT settles it: a REFERENCE is a tag-3 token; index = (value>>2). For each
    #   candidate, count files where EXACTLY ONE object is unreferenced (the root):
    #
    #       index = value>>2        -> 10 / 11 simple files   ★ CORRECT
    #       index = (value>>2)//2   ->  1 / 11
    #
    #   ⚠ `deref()` (the doubled-index map) is SUPERSEDED. It is kept only so existing callers do not
    #     silently change behaviour mid-refactor. New code uses `string_at` / `ref_target` below,
    #     which take a RAW token value and apply the resolved shift. A token's ROLE (key ref, value
    #     string, object ref, connection int, matrix float) is decided by the CODE TABLE's declared
    #     type, never by the token itself — the value space is shared and locally ambiguous by design.
    def string_at(self, value):
        """RAW token value -> the pool string it names, or None if it is not a pool reference.

        index = value >> 2 ; index in [0, pool_size) is a string ; index == pool_size is NULL.
        """
        idx = int(value) >> 2
        if idx == self.pool_size:
            return ""                                  # the reserved null slot
        if 0 <= idx < self.pool_size:
            return self.strings[idx]
        return None

    def ref_target(self, value):
        """RAW token value -> the OBJECT id it names, or None. Base = pool_size + 1."""
        return self.obj_index(value)

    # ═══════════════════════════════════════════════════════════════════════════════════════════
    # ★★★★★ THE OBJECT INDEX BASE IS `pool_size + 1`, NOT `pool_size`.  INDEX `pool_size` IS NULL.
    # ═══════════════════════════════════════════════════════════════════════════════════════════
    #
    # Found with THE ROOT INVARIANT — free, universal, and needing NO twin file:
    #
    #     ★ A document has ONE root. The root is the ONLY object that NOTHING references.
    #       -> EXACTLY ONE object must be unreferenced.
    #
    # Testing the base against that invariant on the ladder:
    #
    #     base = ps+1  -> exactly one unreferenced object on 8/12 files   ★ BEST
    #     base = ps-1  -> 6/12
    #     base = ps    -> 1/12                                            (what we had been using)
    #
    # ★ AND IT EXPLAINS THE "NONSENSE INTEGERS" that have haunted every dump. They were REFERENCES
    #   TO THE LAST OBJECT, misread because the base was one too low:
    #
    #       83B file: V=34 -> idx 8.  ps=5, nobj=3 -> objects at 6,7,8.  idx 8 = obj2 = THE LAST ★
    #       96B file: V=14 -> idx 3.  ps=2, nobj=1 -> object  at 3.      idx 3 = obj0            ★
    #
    #   The "spike at ps+nobj" I found and could not confirm as a sentinel was REAL — I simply had
    #   the wrong explanation for it. It is the last object, not a terminator.
    #
    # ⚠ THE INVARIANT DOES **NOT** HOLD FOR GRAPH OBJECTS, and that is a FINDING, not a failure:
    #       target_test_julia  nobj=773  -> 367 unreferenced    (~half)
    #       p_eyeexpression    nobj=12   -> 6 unreferenced
    #   In a GRAPH, nodes are addressed BY NODE ID through `nodesById = { 43 = {...}, ... }`, NOT by
    #   object reference. That is a SECOND addressing mechanism layered on the object table — which
    #   is exactly what "an .mgraphobject is a PREFAB" implies, and why graphs have behaved so
    #   differently from buckets and layers all along.
    #
    # GROUND TRUTH: the authored SJSON `.mlayer` (BINARY_layerdata.mlayer + TEXT_layerdata.mlayer,
    # same schema) says the document is `root { content, editorData, header { .., parent_uid, uid } }`
    # = FOUR dicts + TWO uids = 6 objects, and the binary's nobj is 6 with codes [0,0,22,22,0,0].
    OBJ_BASE_OFFSET = 1                       # ★ objects start at pool_size + 1

    def obj_base(self):
        return self.pool_size + self.OBJ_BASE_OFFSET

    def obj_index(self, v):
        """A token value -> the OBJECT id it names, or None if it is not an object reference.

        ⚠ `v` is the DECODED token value. An integer and a reference occupy the SAME value space —
          only the SLOT's declared type (from the code table, `code>>1`) distinguishes them. This
          returns a candidate; it does not claim the token IS a reference.
        """
        idx = int(v) >> 2
        n = idx - self.obj_base()
        return n if 0 <= n < self.nobj_hint else None

    def is_null_ref(self, v):
        """★ index == pool_size is the RESERVED NULL slot."""
        return (int(v) >> 2) == self.pool_size

    def unreferenced(self):
        """★ THE ROOT INVARIANT: the objects nothing points at. A simple document has EXACTLY ONE."""
        h = header(self.data)
        if not h:
            return None
        nobj = h["nobj"]
        region = len(self.tokens) - nobj
        seen = set()
        for t in self.tokens[:region]:
            if t.kind == "F":
                continue
            n = (int(t.value) >> 2) - self.obj_base()
            if 0 <= n < nobj:
                seen.add(n)
        return [k for k in range(nobj) if k not in seen]

    def tok_type(self, t):
        if t.kind == "F":
            return "float"
        tag = int(t.value) & 3
        v = int(t.value) >> 2
        if tag == 0:
            return "int"
        if tag == 1:
            return "tag1"
        if tag == 3 and v in (1, 2):
            return "bool_or_ref"
        # ★ A REFERENCE ADDRESSES THE ENTRY STREAM AT DOUBLE INDEX (see deref). The old test
        #   `v < pool_size` is meaningless: v is TWICE an index, so half of all valid references
        #   fail it by construction — which is precisely what manufactured the phantom "noderefs"
        #   and the fictitious saturated node-id space.
        return "strref" if self.deref(v) is not None else "noderef"

    def tok_value(self, t):
        if t.kind == "F":
            return t.value
        v = int(t.value) >> 2
        ty = self.tok_type(t)
        if ty == "strref":
            return self.deref(v)              # ★ entry stream, at half the value
        if ty == "noderef":
            return v - self.pool_size
        if ty == "int":
            # ★ NEGATIVES IN THE RECORD ARE TWO'S COMPLEMENT AT (payload_bits - 2).
            #   A 2-byte varint carries 14 payload bits; the tag takes 2, leaving 12. So
            #       lastId = -100  ->  v = 3996 = 2^12 - 100
            #   The old rule ("record negatives are stored as MAGNITUDE") only ever looked right
            #   because small |v| happens to survive it. It is wrong.
            bits = VARINT_BITS[WIDTH.get(t.kind, 1)] - 2
            half = 1 << (bits - 1)
            return v - (1 << bits) if v >= half else v
        return v

    # ── the wiring region ──────────────────────────────────────────────────────────────────────
    #    The head of the tail is a RAW VARINT ARRAY — `(value << 2) | tag` does NOT apply here.
    #    4 varints per connection: [srcNode, srcPin, dstNode, dstPin].
    #    NEGATIVES here are TWO'S COMPLEMENT at the varint's payload width (6/14/22/30 bits):
    #        dstPin = -101  ->  16283  =  2^14 - 101
    #    (In the RECORD stream negatives are MAGNITUDE instead. Two regions, two rules — which is
    #    why no single "negative encoding" ever fit.)
    #    A node id in a >= 3-byte varint carries a COMPANION varint, which is skipped.
    #    185/226 = 81.9% of files decode EVERY connection. Control: 1.3%.
    def _signed(self, t):
        bits = VARINT_BITS[WIDTH.get(t.kind, 1)]
        half = 1 << (bits - 1)
        v = int(t.value)
        return v - (1 << bits) if v >= half else v

    @staticmethod
    def _plausible(c):
        """A connection must name real nodes and real pins.

        ★ WITHOUT THIS THE OFFSET SEARCH IS USELESS. The array does not always start at token 0, but
        a decode at offset 0 ALWAYS succeeds MECHANICALLY — it just produces garbage. So the search
        returned the first offset that PARSED rather than the first that was CORRECT, and never
        tried offset 1. `fanlizard_idle` decodes perfectly at offset 1 and was scored as a failure.
        """
        src, sp, dst, dp = c
        # measured over all 396 ground-truth connections: src/dst are ALWAYS > 0 (0 of 792
        # violations) and pins lie in -108..128 (0 of 792 outside +/-500).
        return src > 0 and dst > 0 and abs(sp) <= 500 and abs(dp) <= 500

    def derive_nconns(self):
        """★ THE CONNECTION COUNT, FROM THE BINARY ALONE. Measured 150/150 = 100%.

        Connections ARE objects, and they are the LOWEST-numbered ones: 3, 4, 5, ...
        `root.connectionsById` names a LIST of references to them, so the list whose refs run
        CONSECUTIVELY FROM 3 is the connection list, and ITS LENGTH IS nconns.

        This removes the last external input to the decoder. `read_connections` no longer needs a
        count supplied from outside -- the file states it.
        """
        E = list(self.container.entry_values[self.container.header_skip:])
        ik = [bool(v & 1) for v in E][:len(self.strings)]
        keys = {self.strings[i] for i in range(len(self.strings)) if ik[i]}
        T = self.tokens

        def zero(t):
            return t.kind != "F" and int(t.value) == 0

        end = len(T)
        while end > 0 and zero(T[end - 1]):
            end -= 1
        best, i = 0, 0
        while i < end:
            if not zero(T[i]):
                i += 1
                continue
            j = i + 1
            if j >= end or zero(T[j]):
                i += 1
                continue
            k, names = j + 1, []
            while k < end and T[k].kind != "F" and (int(T[k].value) & 3) == 2:
                v = int(T[k].value) >> 2
                if v & 1:
                    break
                s = self.deref(v)
                if s is None or s not in keys:
                    break
                names.append(s)
                k += 1
            if names and k + len(names) <= end:            # a dict -- not the connection list
                i = k + len(names)
                continue
            k = j
            while k < end and not zero(T[k]):
                k += 1
            refs = [int(t.value) >> 2 for t in T[i:k]
                    if t.kind != "F" and (int(t.value) & 3) == 3 and (int(t.value) >> 2) >= 3]
            if refs and refs == list(range(3, 3 + len(refs))) and len(refs) > best:
                best = len(refs)
            i = k
        return best

    def read_connections(self, count=None, offset=None):
        if count is None:
            count = self.derive_nconns()          # ★ the file states it; no external input needed
        """-> [(src, srcPin, dst, dstPin), ...] or None. `count` is not self-describing."""
        T = self.tokens
        fallback = None
        for off in ([offset] if offset is not None else range(6)):
            out, k, bad = [], off, False
            for _ in range(count):
                vals = []
                for slot in range(4):
                    if k >= len(T) or T[k].kind == "F":
                        bad = True
                        break
                    vals.append(self._signed(T[k]))
                    k += 1
                    # ★ NO COMPANION SKIP. The "companion varint" of a wide node id is not a
                    #   separate token at all -- it is the 4th BYTE of the varint itself (see
                    #   read_varint4). Skipping it here double-consumes and shears the quads.
                if bad:
                    break
                out.append(tuple(vals))
            if not bad and len(out) == count:
                if all(self._plausible(c) for c in out):
                    return out            # a PLAUSIBLE decode wins outright
                if fallback is None:
                    fallback = out        # keep the first mechanical decode as a fallback
        return fallback


def load(path) -> Graph:
    return load_bytes(open(path, "rb").read(), path)


def load_bytes(_d, path=None) -> Graph:
    """load() from the file's bytes (path only names the extension)."""
    try:
        _g = Graph(_d)
    except ValueError:
        # SCATTER-FREEZING CONTAINER VARIANT: ffBV2 magic + 3 extension bytes before the standard
        # container fields (cf. .manimsysbin header_skip=2). Tokens parse from the stripped view;
        # g.data stays ORIGINAL so header() and the byte bar see the true file.
        _g = None
        for _sk in (3, 5, 1, 2, 4, 6, 7, 8, 10, 12):
            try:
                _g = Graph(_d[:5] + _d[5+_sk:])
                break
            except ValueError:
                continue
        if _g is None:
            raise
        _g.data = _d
    try:
        if path is not None: _g.ext = "." + str(path).rsplit(".", 1)[-1].lower()
    except Exception:
        pass
    return _g


# ═══════════════════════════════════════════════════════════════════════════════════════════════
# 5. SJSON — Snowdrop's config dialect (only needed for --learn / --grade)
# ═══════════════════════════════════════════════════════════════════════════════════════════════
_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[-\w.:/\\#\[\]]+|[{}=,]|\S')


def sjson_parse(text):
    toks = [t for t in _TOKEN.findall(text) if t.strip()]
    pos = [0]

    def val():
        t = toks[pos[0]]
        if t == "{":
            pos[0] += 1
            return block()
        pos[0] += 1
        if t.startswith('"'):
            return t[1:-1]
        parts = [t]
        while pos[0] < len(toks) and toks[pos[0]] not in "{},=":
            nx = toks[pos[0]]
            if nx.startswith('"') or _num(nx) is None:
                break
            parts.append(nx)
            pos[0] += 1
        if len(parts) > 1:
            return [_num(p) for p in parts]
        n = _num(t)
        return n if n is not None else (True if t == "true" else False if t == "false" else t)

    def block():
        d, arr, idx = {}, [], 1
        while pos[0] < len(toks) and toks[pos[0]] != "}":
            if toks[pos[0]] == ",":
                pos[0] += 1
                continue
            k = toks[pos[0]]
            if pos[0] + 1 < len(toks) and toks[pos[0] + 1] == "=":
                pos[0] += 2
                if k.startswith("[") and k.endswith("]"):
                    inner = k[1:-1]
                    if inner.isdigit():
                        idx = int(inner)
                    d[k] = val()
                    idx += 1
                else:
                    d[k] = val()
            else:
                v = val()
                d[f"[{idx}]"] = v
                arr.append(v)
                idx += 1
        pos[0] += 1
        return d if d else arr

    if toks and toks[0] == "{":
        pos[0] = 1
        return block()
    return block()


def _num(s):
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        return None



# ═══════════════════════════════════════════════════════════════════════════════════════════════
# 7b. ★★ THE OBJECT TABLE — THE GENERATIVE DECODER. ONE DECODER, NOT TWO.
#
#   The old `decode()` above is a HEURISTIC TILER, trained on a class CATALOGUE. It reads
#   `.manimsubsys` at 95.1% and **extracts ZERO NODES from `.mgraphobject`** -- the very format this
#   project exists for. Its eight "100%" metrics were all scoped to `.manimsubsys`, and that scope
#   was never stated. Two decoders is exactly how that blind spot survived: each was graded on the
#   corpus it happened to work on, and neither was ever checked against the other.
#
#   ★ THIS is the decoder. It is GENERATIVE -- it reads the object table straight out of the tail and
#     reconstructs the SJSON document. No catalogue, no training, no per-format special-casing.
#
#   THE GRAMMAR (all measured):
#       OBJECT := [OPENER] body                 an OPENER is a token whose VALUE is 0
#       DICT   := [OPENER][HEADER][keys][values]
#       ARRAY  := [OPENER][slot ...]
#       EMPTY  := [OPENER][0]                   -- only when nothing follows
#
#       ★ THE ONLY DELIMITER IN ffBV2 IS THE ZERO. Everything else is content.
#       ★ ANY NON-ZERO TOKEN IS A SLOT. It need not be a VALID reference -- only a VALUE.
#       ★ THE VALUE RUN IS NOT LIMITED TO len(keys). Read until the next opener.
#       ★ IN A RUN OF ZEROS, THE OPENER IS THE **LAST** ZERO.
#
#       ✗✗ FALSIFIED: "the EMPTY object is INTERNED -- ONE shared instance per file."
#          Measured over the .mgraphobject working set: files emit up to **1,865 EMPTY objects**,
#          of which up to **1,863 are REFERENCED**. Every `{}` in the document gets its OWN object.
#          The "law" was true of `p_eyeexpression` and `ca_rda` -- two tiny files with a single `{}`
#          each -- and was promoted to a rule of the FORMAT. It is not one.
#       ★ ids are depth-first POST-ORDER from 3 (0,1,2 = null/false/true). The ROOT is LAST.
# ═══════════════════════════════════════════════════════════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════════════════════════════════════
# ★★★★★★ ffBV2 CARRIES **MANY DOCUMENT TYPES**, EACH WITH ITS OWN ROOT.
#
#   `ROOT` below is GRAPH-SPECIFIC. For the **502,587 `.mbucket`**, **41,349 `.mlayer`** and
#   **7,980 `.msequence`** files in the corpus, NO ROOT IS EVER FOUND: `document()` returns None,
#   `nodes()` returns [], and **C12 / C13 / C15 CANNOT BE COMPUTED AT ALL.**
#
#   The report prints `C12 —` for `.mlayer`, and that was read as "not applicable."
#   **IT ACTUALLY MEANT: THE DECODER DOES NOT KNOW WHAT A LAYER DOCUMENT LOOKS LIKE.**
#   605,282 files, and it had been taught the shape of ONE of them.
#
#   ✗ FINDING THE ROOT STRUCTURALLY DOES NOT WORK: "an unreferenced dict with >=3 keys" locates the
#     known graph root in only **8%** of files -- because raw data misread as references makes the
#     root LOOK referenced. Same ref ambiguity, same circularity.
#
#   ★ SO: A SIGNATURE PER DOCUMENT TYPE. It is CHEAP -- **the AUTHORED TEXT FORM OF EACH TYPE STATES
#     ITS ROOT.** No reverse engineering. Read one file and add a line.
#
#   Each signature added unlocks C12/C13/C15 for tens of thousands of files.
# ═══════════════════════════════════════════════════════════════════════════════════════════════

# ★ THE GRAPH ROOT. `locComp`, `layers` and `graphTypeSpecific` are OPTIONAL.
#   ⚠ `locComp` was in this set as MANDATORY. `default_road`'s root is
#       {connectionsById, graphTypeSpecific, lastNodeId, layers, nodesById, savecount}
#     -- no `locComp` -- so NO ROOT WAS FOUND: `document()` returned None, `nodes()` returned [],
#     and C12/C13 could not even be computed. A key that is merely COMMON is not a key that is
#     REQUIRED.
# ★★★ THE PER-DOCUMENT-TYPE OBJECT-COUNT OFFSET. `objects == H1 + offset`, and on SOUND files the
#     offset is **100% CONSISTENT WITHIN EACH EXTENSION**. Default 0; only `.manimevent` differs.
# ✗✗✗ **DELETED: `OBJECT_COUNT_OFFSET = {".manimevent": -1}`**
#
#   That "per-format offset" was **NOT A PROPERTY OF THE FORMAT.** It was a FITTED PARAMETER that
#   calibrated away a REAL BUG -- and it made `.manimevent` look like the BEST-PARSED extension in
#   the corpus (68.6%), with 210/210 sound files sitting at exactly `objects == H1 - 1`.
#
#   **THE 13-BYTE FILE EXPOSED IT.** `nvi_rnf_cap_..._loop.manimevent`, the whole format, entire:
#
#       ff 42 56 32 10   MAGIC
#       00               H0 = 0    (0 entries)
#       04               H1 = **1**  -- ONE OBJECT
#       00               H2 = 0
#       08               H3 = 2
#       3c               H4 = **15 == 4*1 + 11**  -- the ROOT POINTER, N = 1
#       00 00 00         the tail: THREE tokens, all zero
#
#   **`[0][0]` IS `[opener][header=0]` -- AN EMPTY OBJECT.** The third zero is the pad.
#   The file contains **EXACTLY ONE OBJECT: AN EMPTY ROOT.** The header says so TWICE.
#   **AND THE TRAILING-PAD STRIPPER ATE IT**, leaving `end = 0` and ZERO objects.
#
#   ★★★★★ **DON'T FIT A PARAMETER TO A REGION YOU ALREADY KNOW.** Written in this document, and
#         broken by me, again. The offset hid the bug for the entire project.
OBJECT_COUNT_OFFSET = {}

ROOT = {"connectionsById", "lastNodeId", "nodesById", "savecount"}

# ★★ A BAKED FILE HAS **TWO** TOP-LEVEL DOCUMENTS: the authored graph (ROOT), and the compiled
#    RUNTIME BLOB that follows it. Both are document roots; NEITHER is referenced by anything.
#    Measured: this 20-key signature is present in 30/30 baked files, exactly once each.
BAKED_ROOT = {
    "ConstantNodesData", "ContainsImpulseCheckpoints", "ContainsPartialEvaluationCheckpoints",
    "ExecInfo", "FixedTypeNodeData", "FixedTypeNodeData_Count", "GroupsData", "HasImpulseData",
    "ImpulseDataStart", "ImpulseNodesData", "IsCellAware", "IsPassive", "IsStatic",
    "IsStaticMeshCompatible", "NeedsVariableUpdater", "NodesInfoData", "NumContextNodeDataSlots",
    "SpecialGroupsData", "_OptimizedState", "_OriginalState",
}


# ★ `.mlayer` -- read straight off the authored text form:
#      { content = { mapData, quadTreeHeader, zoneData },
#        editorData = { saveCount },
#        header = { aabbmax, aabbmin, configs, loadInGame, name, parent_uid } }
LAYER_ROOT = {"content", "editorData", "header"}

# ★ `.mbucket` -- 502,587 FILES, 83% OF THE CORPUS. Hand-read from `t[6208,1024,128]_b[0].mbucket`
#   (7 objects, 93 tail bytes):
#       { matrix = <4x4 transform>, name = "Dummy", type = "Dummy", uid = ..., perfCheckupSequence }
BUCKET_ROOT = {"matrix", "name", "type", "uid"}

# ★ `.msequence` -- 7,980 files. Identical signature in both sample files (obj 351 / obj 350):
#       { comments, components, endMarker, externalResources, interruptStates, length,
#         markers, matrix, rootFolder, startMarker, version }
SEQUENCE_ROOT = {"comments", "components", "endMarker", "length", "rootFolder",
                 "startMarker", "version"}

# ★ `.mbucket` VARIANT 2 -- the **LastLod** prop bucket. 129,250 buckets (26%) have NO `name` key,
#   so `BUCKET_ROOT` misses them entirely:
#       { constants, importance, lodPresetId, matrix, model,
#         parentEntityUid, shader, textures, type, uid }
#
#   ⚠ AND THESE ARE NOT "ROOTS" -- THEY ARE **BUCKET ENTRIES.** `t[-64,256,1664]_b[9]` holds THREE
#     identical dicts with these keys. A `.mbucket` is a SPATIAL BUCKET holding many prop instances.
#     The "root" found in the tiny 7-object bucket was simply ITS ONLY ENTRY.
#     -> C16 will pass, and `document()` will return the FIRST ENTRY, not the whole bucket.
#        **DO NOT MISTAKE "C16 GREEN" FOR "THE DOCUMENT IS UNDERSTOOD."**
BUCKET_LOD_ROOT = {"matrix", "model", "shader", "textures", "type", "uid"}

# ★ `.manimsysbin` -- 220 files, **273,277 orphans** (the highest per-file in the corpus).
#   C10 was already **100.0%** -- the parse was PERFECT. It simply had no root to check against, so
#   C12/C13/C15 were UNDEFINED and every object counted as an orphan.
#   Identical signature across both sample files:
ANIMSYS_ROOT = {"animations", "facialAnims", "groups", "skeleton", "skeletonAssets"}

# ★ `.mbakedlevel` -- 36 files, **480,475 orphans**. TWO sub-documents:
BAKEDLEVEL_ROOT = {"_bakeErrorsCount", "_bakeIsFinalBake", "_bakeTime", "numBuckets",
                   "numTiles", "tiles"}
LOADTIME_ROOT = {"defaultNavmeshStage", "navmesh", "uid", "useScattering", "vars"}

# ★ ADD MORE HERE. Each is ONE LINE.
#   STILL NEEDED: `.mcompoundnode`, `.mparticles`, `.mdialoguegraph`, `.mscript`, ...
#   Find one by dumping the object table and looking for the DICT whose keys are the FIRST STRINGS
#   IN THE POOL -- the pool is the document in PRE-ORDER, so **the root's keys come first.**
DOC_ROOTS = [ROOT, BAKED_ROOT, LAYER_ROOT, BUCKET_ROOT, BUCKET_LOD_ROOT, SEQUENCE_ROOT,
             ANIMSYS_ROOT, BAKEDLEVEL_ROOT, LOADTIME_ROOT]


def find_root(objs):
    """★ -> (id, dict) of the FIRST object matching ANY known document-root signature."""
    for n, (_a, _b, d) in enumerate(objs):
        if not d:
            continue
        ks = set(d)
        for sig in DOC_ROOTS:
            if sig <= ks:
                return 3 + n, d
    return None, None


def _is_baked(g):
    """A BAKED file: the constants table is interned as pool entry 0. 30/30 baked files."""
    return bool(g.strings) and g.strings[0] == "ConstantNodesData"


class ObjRef(int):
    def __repr__(self):
        return f"<obj {int(self)}>"


def keyset(g):
    # ★ THE ZERO ENTRIES ARE **EMPTY STRINGS**, NOT PADDING. They occupy a pool index, so they must
    #   occupy a key-flag index too -- otherwise the flags shift relative to the pool.
    E = list(g.container.entry_values[g.container.header_skip:])
    ik = [bool(v & 1) for v in E][:len(g.strings)]
    return {g.strings[i] for i in range(len(g.strings)) if ik[i]}


def _iskey(g, keys, t):
    if t.kind == "F" or (int(t.value) & 3) != 2:
        return False
    v = int(t.value) >> 2
    if v & 1:                                   # odd -> cannot name a string
        return False
    return g.deref(v) in keys


def _isref(t):
    return t.kind != "F" and (int(t.value) & 3) == 3 and (int(t.value) >> 2) >= 3


def _isnull(t):
    # ★ A NULL SLOT is a VALUE-0 token with tag 1 OR tag 3. Accepting only tag-3 left runs of
    #   `tag1 v=0` unclaimed -- and worse, the EMPTY rule then ate the FOLLOWING object's opener.
    #   ban_screech 299-303:  tag1:0  tag1:0  tag1:0  [0]  int:5(header)  AnchorBlendTimeRotate...
    #   Three nulls, then the dict's opener and header. Reading the nulls as tag-3-only lost the
    #   whole 41-token key run.
    if t.kind == "F" or (int(t.value) >> 2) != 0:
        return False
    return (int(t.value) & 3) in (1, 3)


def _parse_objects(g):
    """★★★★★★★★★★ **CONTEXT DECIDES WHETHER `0x03` IS A FLOAT OR A `null` OPENER.**

    Measured over files whose walk is PROVABLY CORRECT (C13 & C14 & C17 **and** the object count
    matches the FILE HEADER) -- where floats actually sit:

        DICT **value slot** (0 <= k < nkeys) ... 121   <- REAL floats
        ARRAY slot ..............................  15   <- REAL floats
        DICT **TRAILING** (past the value run) ..  51   <- **SWALLOWED OBJECTS**

    Every legitimate float is a TIME or a VALUE field -- `BlendOut`, `BlendIn`,
    `WeaponHandSwitchCyclePos`, `AnchorBlendTimeTranslate`, `value`, `TransferBlendTime` -- on
    `AnimationLogic:State` / `:Condition` / `:Transition` / `native:Constant`.

    ★★★ **A FLOAT IN A VALUE SLOT IS A FLOAT. A FLOAT *TRAILING* A DICT IS A SWALLOWED OBJECT.**
        Exactly where the corpus-wide divergence signature put them: `('F','F', 0, 4, 50)`, at
        `b-2, b-1` -- the last two tokens of the object BEFORE the first self-reference.
        An object is `[opener][header]` -- **TWO TOKENS.**

    No key list, no fitted parameter: the rule is POSITIONAL, and `nkeys` comes from the object's
    own header. **The referee is `g.object_count()` -- the FILE HEADER, on every file.**
    """
    target = None
    try:
        target = g.object_count()
    except Exception:
        target = None

    def walk_once():
        k = keyset(g)
        T0 = g.tokens
        n0 = g.derive_nconns()
        e0 = len(T0)
        while e0 > 0 and T0[e0 - 1].kind != "F" and int(T0[e0 - 1].value) == 12:
            e0 -= 1
        o0 = _walk(g, T0, k, e0, n0, target)
        nr = nconns_from_root(g, o0)
        if nr is not None and nr != n0:
            o0 = _walk(g, T0, k, e0, nr, target)
            n0 = nr
        return o0, n0, T0, e0

    best = None
    demote = set()
    for _round in range(8):
        o0, n0, T0, e0 = walk_once()
        score = abs(len(o0) - target) if target is not None else 0
        if best is None or score < best[0]:
            best = (score, set(demote))
        if target is None or len(o0) == target:
            break
        cand = []
        for a, b, d in o0:
            if not d:
                continue                          # an ARRAY slot may legitimately hold a float
            vs = a + 2 + len(d)                   # values start after [opener][header][keys]
            for j in range(vs + len(d), b):       # ★ strictly PAST the value run
                if T0[j].kind == "F":
                    cand.append(j)
        new = {T0[j].off for j in cand} - demote
        if not new:
            break
        demote |= new
        g.retokenize(demote)

    if best is not None and best[1] != demote:
        g.retokenize(best[1])

    keys = keyset(g)
    T = g.tokens
    nc = g.derive_nconns()

    # ★★★★★★★ **DO NOT STRIP TRAILING ZEROS.** An EMPTY OBJECT *IS* `[0][0]` -- two zeros -- and a
    #   stripper cannot tell it from padding. On the 13-byte minimal file the ENTIRE tail is
    #   `[0][0][0]`: the old stripper removed all three and built NOTHING, when the header said ONE.
    #   **THE HEADER KNOWS THE COUNT. STOP BY COUNT (see `_walk(target=...)`), NOT BY GUESSING.**
    #   Only the `0x0C` terminator is unambiguous padding.
    end = len(T)
    while end > 0 and T[end - 1].kind != "F" and int(T[end - 1].value) == 12:
        end -= 1

    # ★★ TWO PASSES, because the connection count is CHICKEN-AND-EGG:
    #    `nc` is needed DURING the parse (to skip the raw connection rows), but the ROOT -- which
    #    STATES the true count in `connectionsById` -- only exists AFTER it.
    #
    #    So: parse with the heuristic, ASK THE ROOT, and re-parse if it disagrees.
    #
    #    `derive_nconns()` is graded 20/20 (100%) -- against `.manimsubsys` LIGHT EXPORTS, the one
    #    corpus that HAS an oracle. On `.mgraphobject`, which has none, it agrees with the root only
    #    22/27 (81.5%). It carried a 100% badge into the format it was actually used on.
    #
    #    ★ THE ORACLE WAS IN THE FILE THE WHOLE TIME.
    objs = _walk(g, T, keys, end, nc, target)
    true_nc = nconns_from_root(g, objs)
    if true_nc is not None and true_nc != nc:
        objs = _walk(g, T, keys, end, true_nc, target)  # ★ the ROOT wins over the heuristic
        nc = true_nc
    _retype(objs, nc)
    return objs, nc


# ★★★ THE GRAPH'S OWN STRUCTURAL KEYS. These are the graph CONTAINER's schema, not node fields, so
#     they are NOT in `.fruit`. They are known from the document itself.
GRAPH_REF_KEYS = {"connectionsById", "nodesById", "layers", "locComp", "graphTypeSpecific",
                  "pins", "_pinTypes", "editorData", "variables", "variableMetaData"}
GRAPH_SCALAR_KEYS = {"lastNodeId", "savecount", "lastId", "id", "type", "name", "filename",
                     "comment", "path", "value", "valueType"}

FIELD_TYPES = {}                                # ★ field name -> 'ref' | 'scalar'
FIELD_LIST = {}                                 # ★ field name -> the LIST TYPE it is declared as
LIST_ELEM_IS_REF = {}                           # ★ list type  -> are its ELEMENTS references?


def load_schema(path):
    """★★ BIND THE `.fruit` TYPE SYSTEM. A field typed as a CLASS or LIST holds a REFERENCE;
    a PRIMITIVE or ENUM holds a SCALAR. **The binary does not encode this -- the reader has the
    schema.** Without it, `lastNodeId` -- the graph's own id counter -- was decoded as a POINTER.

    ⚠ The corpus-statistics approach ("do this key's values land inside the object table?") CANNOT
      replace it: it called `Rotation` (vec3f), `UID` (uid) and `Color` (color) REFERENCES, because
      their values are small numbers that happen to fall in range. **A scalar with a small value is
      indistinguishable from a reference without the type.** That is the whole reason `.fruit`
      exists, and the whole reason it is not optional.
    """
    import re
    src = open(path, errors="replace").read()
    blk = re.compile(r"^(class|list|enum|struct)\s+([A-Za-z_][\w:]*)[^\S\n]*\r?\n\s*\{(.*?)^\s*\}",
                     re.M | re.S)
    fld = re.compile(r"^([A-Za-z_][\w:]*)\s+([A-Za-z_]\w*)")
    classes, lists, fields = set(), set(), {}
    for kind, name, body in blk.findall(src):
        kind = kind.lower()
        if kind in ("class", "struct"):
            classes.add(name)
            fs = {}
            for line in body.splitlines():
                line = line.split("//")[0].split("<")[0].strip()
                m = fld.match(line) if line else None
                if m:
                    fs[m.group(2)] = m.group(1)
            fields[name] = fs
        elif kind == "list":
            lists.add(name)
    refs = classes | lists

    # ★★★ THE LIST ELEMENT TYPE -- the piece that was thrown away, and where EVERY remaining
    #     failure lives.
    #
    #         list AlertLevelList { AlertLevel }        <- THE ELEMENT TYPE
    #
    #     A field typed `AlertLevelList` points at an array whose SLOTS ARE `AlertLevel` -- a CLASS,
    #     therefore REFERENCES. A field typed as a float list points at an array of FLOATS.
    #
    #     ★ THE SLOTS INHERIT THEIR TYPE FROM THE LIST, THROUGH THE FIELD THAT NAMES THEM.
    #
    #     An ARRAY SLOT HAS NO KEY, so field types alone could never reach it: binding them moved
    #     24 of 104,377 forward references. THIS is the reach.
    LIST_ELEM_IS_REF.clear()
    for kind, name, body in blk.findall(src):
        if kind.lower() != "list":
            continue
        elem = None
        for line in body.splitlines():
            line = line.split("//")[0].split("<")[0].strip()
            if line:
                elem = line.split()[0]
                break
        if elem:
            LIST_ELEM_IS_REF[name] = elem in refs

    votes = {}
    lvotes = {}
    for fs in fields.values():
        for fname, ftype in fs.items():
            key = fname[2:] if fname.startswith("my") and len(fname) > 2 else fname
            votes.setdefault(key, set()).add(ftype in refs)
            if ftype in lists:
                lvotes.setdefault(key, set()).add(ftype)
    FIELD_TYPES.clear()
    for k, v in votes.items():
        if len(v) == 1:                         # ⚠ a name used BOTH ways stays UNTYPED, not guessed
            FIELD_TYPES[k] = "ref" if next(iter(v)) else "scalar"
    FIELD_LIST.clear()
    for k, v in lvotes.items():
        if len(v) == 1:                         # ⚠ same discipline: no guessing on conflicts
            FIELD_LIST[k] = next(iter(v))
    return len(FIELD_TYPES)


REGISTRY = {}                                   # ★ (node_type, field) -> 'ref' | 'scalar'


def key_is_ref(k, cls=None):
    """-> True (reference) / False (scalar) / None (unknown -- fall back to the range test)."""
    # ★ THE BOOTSTRAPPED REGISTRY FIRST -- it is keyed by (TYPE, FIELD), which is the ONLY key that
    #   is unique. A table keyed by FIELD NAME ALONE is meaningless: `myMetrics` in
    #   `MotionStateMetricsSpecialization` is a float list; `Metrics` in an animation graph is a
    #   dict of Adjusters. **DIFFERENT FIELDS, SAME NAME.**
    if cls is not None:
        t = REGISTRY.get((cls, k))
        if t is not None:
            return t == "ref"
    if k in GRAPH_REF_KEYS:
        return True
    if k in GRAPH_SCALAR_KEYS:
        return False
    t = FIELD_TYPES.get(k)
    return None if t is None else (t == "ref")


def _retype(objs, nc):
    """★★ A REFERENCE MUST RESOLVE. Anything else is an INTEGER.

    `tag3 v>=3` was treated as an OBJECT REFERENCE unconditionally. It is not. A `tag3` token holds
    a reference **only if the field's TYPE says so** -- and the binary does not encode the type,
    because the reader has the schema (`.fruit`).

    Without the schema, ONE case is still decidable with certainty and no guessing:

        ★ A REFERENCE WHOSE TARGET DOES NOT EXIST IS NOT A REFERENCE.

    Measured: `lastNodeId` -- **the graph's own id counter** -- was being decoded as a POINTER TO AN
    OBJECT in 58 dict values (20.7% in range). `EndTime` likewise. Meanwhile the true reference
    fields look exactly as they should: `Data` 8,125 values / 100.0% in range, `_pinTypes` 2,007 /
    100.0%, `pins` 702 / 99.3%, `locComp` 297 / 100.0%.

    ⚠ THIS DOES NOT FIX THE 43 AMBIGUOUS KEYS (50-99% in range). Those need `.fruit`. Do not pretend
      an out-of-range test is a type system.
    """
    hi = len(objs) + 2                          # the largest id that can exist
    for n, (a, b, d) in enumerate(objs):
        if not d or n < nc:
            continue
        for k, v in list(d.items()):
            if not isinstance(v, ObjRef):
                continue
            # ★ ASK THE SCHEMA -- but DEMOTE ONLY WHEN IT AND THE RANGE TEST AGREE.
            #
            # ⚠ MEASURED: demoting on the schema ALONE **REGRESSED C13 from 77/250 to 19/250**.
            #   Removing a reference orphans whatever it pointed at, and some demotions were wrong.
            #   The schema is right about the FIELD's declared type; it is not, on its own, enough
            #   to overrule a reference that actually resolves.
            #
            # ⚠⚠ AND THE SCHEMA CANNOT FIX THE REAL PROBLEM YET: **the forward references live in
            #    ARRAYS, and an array SLOT HAS NO KEY TO TYPE.** Binding field types moved 24 of
            #    104,377 forward refs in `.mgraphobject`.
            #
            #    ★ THE MISSING PIECE IS THE **LIST ELEMENT TYPE**:
            #          list AlertLevelList { AlertLevel }      <- the ELEMENT type
            #      A field typed `AlertLevelList` points at an array of `AlertLevel` -- a CLASS, so
            #      its slots are REFERENCES. A field typed as a float list holds FLOATS.
            #      **The slots inherit their type from the list, through the field that names them.**
            #      That is where the 104,377 forward refs are, and it is the next thing to build.
            cls = d.get("type") if isinstance(d.get("type"), str) else None
            # ★ ONLY THE REGISTRY'S VERDICT IS **EARNED** -- it was learned from PROVABLY-SOUND
            #   tables. `GRAPH_SCALAR_KEYS` is a HAND-WRITTEN GUESS, and demoting on it
            #   unconditionally dropped the sound-file count from 41 to 16. Trust what was measured;
            #   be conservative about what was assumed.
            learned = REGISTRY.get((cls, k)) if cls else None
            typed = key_is_ref(k, cls)
            resolves = 3 <= int(v) <= hi
            if learned == "scalar":
                d[k] = int(v)                   # ★ THE REGISTRY SAYS SCALAR -- learned from a
                                                #   PROVABLY-SOUND table. TRUST IT.
            elif not resolves:
                d[k] = int(v)                   # a pointer to a nonexistent object is an INTEGER
            elif typed is False and int(v) > len(objs):
                d[k] = int(v)                   # a GUESS says scalar AND it is implausible




# ═══════════════════════════════════════════════════════════════════════════════════════════════
# ★★★★★★ THE HEADER IS DERIVABLE — 3 OF ITS 4 VARINTS
#
#     ff 42 56 32 10 | count | hv0 hv1 hv2 hv3 | pool | tokens
#
#     count == len(strings)          25/25 exact
#     hv[0] == OBJECT COUNT          25/25 (already the walk's `target`)
#     hv[1] == ???                   0 in EVERY small file; 1,3,14,21,36 in eight large ones.
#                                    No fit against any structural count. **OPEN.**
#     hv[2] == tokens - objects      EXACT on every small file; -4/-5 on every large one and
#                                    NEVER anything else -> the tokenizer emits 4-5 tokens the
#                                    writer never counted (the pad).
#     hv[3] == 4 * objects + 11      ★ 25/25 EXACT. A BYTE SIZE: four bytes per object plus an
#                                    11-byte constant. **AN OBJECT-POINTER TABLE.**
#
#   hv[3] is FREE: derived from hv[0], never copied. It is also a SECOND, INDEPENDENT witness
#   to the object count — and it is the SAME table the post-root region holds (see below).
# ═══════════════════════════════════════════════════════════════════════════════════════════════
def header(data, _hv_variant=False):
    """★★★★★★ THE HEADER, UNIFIED. One layout, all arities, 617,528 files.

        h = header_varints(data), with LEADING ZEROS STRIPPED

        h[0]     == OBJECT COUNT                        612,532/612,532 (arity 4)
        h[1]     == count of code-table entries with the LOW BIT SET      99.977%
        h[2]     == TOKENS - OBJECTS   (the WRITER's token count)
        h[3:-1]  == ZEROS                               4,802/5,003 = 96%
        h[-1]    == 4 * OBJECT COUNT + 11               ★ LAW

    ★ ARITY IS NOT A LAYOUT. It is a proxy for SIZE: median file size is 1 KB at arity 4,
      84 KB at arity 5, 719 KB at arity 6. The bigger fields simply need more varints, and the
      middle is padded with zeros. There is ONE header, not three.

    ★★ THE LEADING ZERO. 21 files open with a zero-valued field, which SHIFTS every field after
       it -- and those 21 are exactly the files where `hv0` read as an object count of 0
       (_header.mbakedlevel, layerdata.mlayer, bakedterrain.mterrain). Strip it and they fall in
       line: _header.mbakedlevel -> nobj = 199,376, and 4*199376+11 = 797,515, which is precisely
       the leading entry the spec had already recorded for that file without knowing why.

    ★★★ h[2] IS A TOKENIZER ORACLE, AND IT SAYS WE ARE WRONG. `h[2] - (len(tokens) - nobj)` is
        NEGATIVE on 4,444 arity-5 files and POSITIVE ON NONE. We emit MORE tokens than the writer
        counted, never fewer -- a systematic OVER-tokenisation (the pad). The deltas are small and
        repeat (-4: 1,746 · -5: 941 · -17: 112 · -3: 107). This is a bounded defect list, not a
        mystery: the writer tells us the answer on every file.

    Returns dict(nobj, nflag, ntokens_writer, pad, size_field, raw, lead).
    """
    try:
        hv = header_varints(data)
    except ValueError:
        if _hv_variant:
            raise
        # SCATTER-FREEZING VARIANT: container parse fails on the raw bytes — retry stripped
        for _sk in (5, 3, 1, 2, 4, 6, 7, 8, 10, 12):
            try:
                _h2 = header(data[:5] + data[5+_sk:], _hv_variant=True)
            except Exception:
                continue
            if not _h2:
                continue
            if not _h2["size_ok"]:
                # the 4*nobj+11 LAW field may sit at ANY raw position (trailing zero pads observed)
                for _f in reversed(_h2["raw"]):
                    if _f > 11 and (_f - 11) % 4 == 0 and 0 < (_f - 11) // 4 <= len(data):
                        _h2 = dict(_h2); _h2["nobj"] = (_f - 11) // 4; _h2["size_ok"] = True
                        break
            if _h2["size_ok"] and 0 < _h2["nobj"] <= len(data):
                return _h2
        raise
    lead = 0
    while lead < len(hv) - 1 and hv[lead] == 0:
        lead += 1                                  # ★ a zero-valued FIRST field is a PREFIX
    h = hv[lead:]
    if not h:
        return None
    nobj = h[0]
    if nobj > len(data) and not _hv_variant:
        # SCATTER-FREEZING VARIANT: 3 extension bytes after the magic corrupt the varint stream.
        # Retry stripped; if still absurd, the SECOND field carries nobj (byte bar arbitrates).
        for _sk in (5, 3, 1, 2, 4, 6, 7, 8, 10, 12):
            try:
                _h2 = header(data[:5] + data[5+_sk:], _hv_variant=True)
            except Exception:
                continue
            if not _h2:
                continue
            if not _h2["size_ok"]:
                for _f in reversed(_h2["raw"]):
                    if _f > 11 and (_f - 11) % 4 == 0 and 0 < (_f - 11) // 4 <= len(data):
                        _h2 = dict(_h2); _h2["nobj"] = (_f - 11) // 4; _h2["size_ok"] = True
                        break
            if _h2["size_ok"] and 0 < _h2["nobj"] <= len(data):
                return _h2
        if len(h) > 1 and 0 < h[1] <= len(data):
            nobj = h[1]
    return {
        "nobj": nobj,
        "nflag": h[1] if len(h) > 1 else 0,        # == number of flagged (odd) code-table entries
        "ntokens_writer": (h[2] + nobj) if len(h) > 2 else None,
        "pad": h[3:-1],                            # zeros on 96% of arity>=5 files
        "size_field": h[-1],                       # == 4*nobj + 11
        "size_ok": h[-1] == 4 * nobj + 11,
        "raw": hv,
        "lead": lead,
    }


def header_varints(data):
    """★ EVERY header varint after the magic and the count. **PLAIN rule -- NOT read_varint4.**

    ⚠ THIS FUNCTION USED `read_varint4` AND WAS WRONG ON EVERY FILE WITH A WIDTH-3 HEADER VARINT.

    `read_varint4` promotes every width-3 varint to width-4. That is correct for a TOKEN in the
    tail (proven on ban_screech's lastNodeId) and WRONG here: in the header it swallows the next
    byte, so every field after a width-3 varint is SHIFTED.

        dlc2_nat_diorama_spires   5d 07 | ed f0 | 00 | 76 14 07 | 00 | de c3 03
          read_varint4 -> [15419, 0, 115997, 61687]    ends at 18, pool starts at 17.  MISALIGNED.
          plain        -> [15419, 0, 115997, 0, 61687] ends at 17 EXACTLY.  ★ FIVE FIELDS.

    ★★ THE HEADER IS VARIABLE-ARITY. Corpus (617,549 files, .manimsysbin excluded):
           arity 4 -> 612,532    arity 5 -> 4,833    arity 6 -> 170    arity 3 -> 14
       So a FIXED INDEX is meaningless across arities, and `hv3` is not a field name -- it is a
       POSITION. Fitting laws at a fixed index read 99.19%; fitting them per-arity reads 100%.

    ★★★ THE ACCEPTANCE TEST IS ALIGNMENT: the header is a run of whole varints ending EXACTLY on
        the pool. The plain rule lands on `entry_start` for **617,549 / 617,549** files.
    """
    if isinstance(data, Graph):
        data = data.data
    i = 5
    _count, w = read_varint(data, i)
    i += w
    out = []
    es = parse(data).entry_start
    while i < es:
        v, w = read_varint(data, i)          # ★ PLAIN: width = 1 + (byte & 3)
        i += w
        out.append(v)

    return out


def _walk(g, T, keys, end, nc, target=None):
    """★★★★★★★★ `target` -- **THE OBJECT COUNT, FROM THE FILE HEADER.**

    The walk used to find its own end by STRIPPING TRAILING ZEROS as padding. **THAT EATS A TRAILING
    EMPTY OBJECT**, because an empty object IS `[0][0]` -- two zeros -- and the stripper cannot tell
    it from pad. On the 13-byte minimal file the ENTIRE tail is `[0][0][0]`: the stripper removed all
    three and built NOTHING, when the header said ONE object.

    **THE HEADER KNOWS WHERE TO STOP. STOP BY COUNT, NOT BY GUESSING WHAT LOOKS LIKE PADDING.**
    """
    objs = []
    for c in range(nc):                         # the connection ROWS: objects 3 .. 3+nc-1
        objs.append((4 * c, 4 * c + 4, None))

    i = 4 * nc
    while i < end:
        if target is not None and len(objs) >= target:
            # ★★★★★★★★ THE CAP -- CORRECT IN PRINCIPLE, BUT **IT COMPROMISES C12 AS A METRIC.**
            #
            #   The header says there are N objects. Building MORE is definitely wrong, and this cap
            #   makes the 13-byte, 159-byte and `_headerstub` files parse CORRECTLY for the first
            #   time. **KEEP IT.**
            #
            #   ⚠⚠⚠ **BUT WITH A CAP, `len(objs) <= N` ALWAYS -- SO C12 CANNOT DETECT AN OVERSHOOT.**
            #        C12 collapses from "did we build the RIGHT objects" into "did we build ENOUGH".
            #        Measured:
            #                                  C12        C17     self-refs
            #            no cap             51/448     97/448      1,578
            #            **WITH CAP**      116/448     98/448      1,583
            #
            #        **C12 +65 IS CHEAP. C17 +1 IS THE HONEST NUMBER, AND IT IS ESSENTIALLY NOTHING.**
            #        The cap MASKS the overshoot; it does not FIX it. The walk still opens phantom
            #        objects inside data regions -- it just stops counting them.
            #
            #   ★★★ **DO NOT QUOTE C12 AS AN INDEPENDENT CHECK ANY MORE. IT IS PARTLY SELF-ENFORCED.**
            #       **C17 (no self-references) IS THE ONLY HONEST COUNT CHECK THAT REMAINS.**
            break
        start = i
        # ★★ EVERY OBJECT OPENS WITH A ZERO. Then:
        #
        #       DICT  := [0] [HEADER] [key x N] [value x N]      -- a header
        #       ARRAY := [0] [slot ...]                          -- NO HEADER
        #       EMPTY := [0]                                     -- nothing at all
        #
        #   Read off the KNOWN-CORRECT table of p_eyeexpression (C9 EXACT):
        #       id  9 DICT  [int:0][tag1:0][keys...]
        #       id 11 DICT  [int:0][tag3:0][keys...]
        #       id 14 ROOT  [int:0][tag3:1][keys...]
        #       id  6 ARR   [tag3:3][tag3:4][tag3:5]   <- 3 refs = 3 connections.
        #                                                 A header would leave only 2. THERE IS NONE.
        #
        #   ARRAYS HAVE NO HEADER; DICTS DO. Every "headerless lists" experiment half-worked because
        #   it was right for arrays and wrong for dicts, and I applied it to both.
        # ★ THE OPENER IS A TOKEN WHOSE **VALUE** IS 0 -- raw 0, 1, 2 or 3. All four decode to
        #   v = 0; only the TAG differs. ca_rda's CharacterNodeGraphSelector opens `raw 1`
        #   (tag1, v=0), and demanding `raw == 0` loses it.
        if not (T[i].kind != "F" and (int(T[i].value) >> 2) == 0):
            i += 1
            continue
        # ★ IN A RUN OF ZEROS, THE OPENER IS THE **LAST** ZERO.
        #   ca_rda:  0 [0]  1 [0]  2 [0]  3 ref:0(HEADER)  4,5 keys
        #            \_____ an EMPTY (2 tokens)  \_ the opener is token 2, the LAST zero.
        #   Starting the dict at token 0 swallows the EMPTY whole: 8 objects -> 7, C11 still green.
        #   Emit the leading zeros as an EMPTY and open at the last one.
        # ★★★★★★★ **THE OPENER TEST AND THE `raw=1` TENSION** -- the sharpest open problem.
        #
        #   An OPENER is defined by its DECODED value (`raw >> 2 == 0`), but this scan tests the RAW
        #   byte. `raw >> 2 == 0` is true for raw **0, 1, 2 AND 3**:
        #       raw=2 -> the documented **`raw 2` COLLISION**: a KEY-REF to pool entry 0
        #       raw=3 -> tag3 v=0: a NULL **VALUE**
        #       raw=1 -> tag1 v=0: **A ONE-KEY DICT HEADER** (the header IS the key count!)
        #
        #   MEASURED on `.mshadergraph` (200 files):
        #                            C13        C14     orphans   RIGHT LENGTH   mean |short|
        #     raw == 0 (current)    171/200    1/200       588       0/200          45.2
        #     raw >> 2 == 0           0/200  103/200     9,551       1/200          43.0
        #     raw in (0, 1)         113/200   66/200       872     **8/200**      **24.0**
        #
        #   ★ `raw in (0,1)` gives THE FIRST FILES EVER AT THE EXACT RIGHT LENGTH and **HALVES the
        #     shortfall** -- but it RED-LINES the guardrails (p_eyeexpression C12/C13 -> False),
        #     because in `.mgraphobject` a `raw=1` right after an opener IS a 1-key dict HEADER.
        #
        #   ★★ SO: **`raw=1` IS A HEADER WHEN IT DIRECTLY FOLLOWS AN OPENER, AND AN OPENER WHEN IT
        #      DOES NOT.** The disambiguation is POSITIONAL and this scan cannot see the difference.
        #      **THAT is the remaining bug.** Resolve it and the shortfall -- and with it the 60
        #      million forward refs -- goes away.
        #
        #   ⚠ A GUARDRAIL GOING RED MEANS IT DOES NOT SHIP. Not a trade. Reverted, and recorded.
        z = i
        while z + 1 < end and T[z].kind != "F" and int(T[z].value) == 0 \
                and T[z + 1].kind != "F" and int(T[z + 1].value) == 0:
            z += 1
        # ★★★★★ THE OPEN CONFLICT -- **HOW MANY OBJECTS IS A ZERO RUN?**
        #
        #   Emitting **ONE EMPTY PER ZERO** instead of one empty for the whole run:
        #                        C13       C14      C17    selfrefs  RIGHT LEN  |short|
        #     one per run      171/200    1/200    0/200      890      0/200      45.2
        #     ONE PER ZERO     172/200    6/200  **4/200**    830    **2/200**  **40.2**
        #
        #     `g_p_vanity`  C17 False -> **TRUE**, self-refs [9,12,13,14] -> **[]**   FIXED
        #     `p_eyeexpression` / `ca_rda`   C12 True -> **False**                    RED
        #
        #   ★★ A THREE-ZERO RUN MUST BECOME **TWO** OBJECTS IN `g_p_vanity` AND **ONE** IN
        #      `p_eyeexpression`. Both cannot be right. **THE RUN LENGTH ALONE DOES NOT DETERMINE
        #      THE ANSWER** -- something else disambiguates, and it is not yet known what.
        #      That is THE remaining bug. Guardrails red -> NOT SHIPPED.
        if z > i:                               # a zero RUN: [start .. z) is an EMPTY
            objs.append((start, z, {}))
            i = z
            start = z
        i += 1                                  # consume the opener
        if i >= end:
            break
        # ★★★★★★ **THE HEADER TOKEN *IS* THE KEY COUNT -- ITS RAW VALUE, UNSHIFTED.**
        #
        #     obj 8  -> 4 keys, header raw 4        obj 14 -> 7 keys, header raw 7
        #     obj 11 -> 3 keys, header raw 3        obj 7  -> 18 keys, header raw 18
        #                                  **13/13 EXACT.**
        #
        #   THE KEY RUN NEVER NEEDED TO BE GUESSED. IT IS WRITTEN DOWN. And guessing it is the bug,
        #   with two faces:
        #     `.mshadergraph`  tables SHORT by 8-77 objects   -> the run ran TOO FAR  (dicts MERGED)
        #     `.mbakedlevel`   the 22-key ROOT split into
        #                      {_bakeErrorsCount,_bakeIsFinalBake} + {_bakeTime}
        #                                                      -> stopped TOO EARLY  (dicts SPLIT)
        #
        #   `_iskey` asks "is this token's string used as a key SOMEWHERE?" -- which CANNOT work: a
        #   VALUE can be a key-string, and a key can be a string seen nowhere else.
        #
        # ⚠⚠ BUT FORCING IT UNCONDITIONALLY **REGRESSES THE GUARDRAIL.** Taking exactly `header`
        #    tokens as keys and skipping `_iskey` gives:
        #        `.mbakedlevel` root  ->  **22 keys. FIXED.**
        #        `.mshadergraph` mean shortfall  30.0 -> **63.3. WORSE.**
        #        `p_eyeexpression`  C12 None, C13 False  ->  **RED.**
        #    Because an ARRAY's second token is NOT a key count, and taking `nkeys` tokens from one
        #    MANUFACTURES A DICT THAT WAS NEVER THERE.
        #
        #    ★ A GUARDRAIL GOING RED MEANS THE CHANGE IS WRONG. REVERTED.
        #
        #    -> THE FIX IS TO USE THE HEADER **ONLY ONCE THE OBJECT IS KNOWN TO BE A DICT** -- i.e.
        #       decide DICT-vs-ARRAY first, THEN take exactly `header` keys. The dict/array decision
        #       currently DEPENDS on the key run, which is the circularity to break.
        #       BENCHES: `_header.mbakedlevel` (root MUST be 22 keys) AND `.mshadergraph`
        #       (C12 = a free exact oracle) AND the three guardrails. **ALL FOUR MUST BE GREEN.**
        #
        # a DICT?  -> [HEADER] [extra?] [keys] [values]
        #   ★ ca_rda's selector node carries ONE EXTRA TOKEN between the header and the key run --
        #     a tag-3 REFERENCE to another object (obj 7, the criteria dict). Without allowing it,
        #     the key run never starts and the parse falls through to the array branch, losing the
        #     node entirely.
        # ★ THE HEADER IS ALWAYS EXACTLY ONE TOKEN. Try offset 1 FIRST; fall back to offset 2 only
        #   when offset 1 yields NO keys.
        #   ⚠ "keep the LONGER key run" was WRONG, and the `raw 2` collision is why:
        #        token 2 = opener,  token 3 = ref:0 = THE HEADER
        #     but a tag-2 ref with value 0 dereferences to POOL ENTRY 0 -- `connectionsById` -- a
        #     legitimate key. Offset 1 then read the HEADER AS A KEY, produced a 3-key run
        #     [connectionsById, ExtraDataFile, myType], beat the correct 2-key run, and swallowed
        #     the EMPTY object before it. ca_rda: 8 objects -> 7, with C11 still passing.
        best = None
        for skip in (1, 2):
            k = i + skip
            names = []
            while k < end and _iskey(g, keys, T[k]):
                names.append(g.deref(int(T[k].value) >> 2))
                k += 1
            # ★★ THE `raw 2` COLLISION.
            #      raw byte 2 = an OBJECT OPENER            (tag 2, VALUE 0)
            #      raw byte 2 = a KEY-REF to POOL ENTRY 0   (key refs encode v = 2 x index)
            #    THE SAME BYTES. The format disambiguates POSITIONALLY; the parser cannot.
            #
            #    A key run consisting SOLELY of pool entry 0 is NOT a key run -- it is a misread
            #    header or slot. A real dict keyed only on `connectionsById` does not exist; the
            #    ROOT, which legitimately leads with it, has six more keys behind it.
            #
            #      ban_throw_off:  `DICT [31..35) keys ['connectionsById']`  -> +1 spurious object.
            #      **17 of 60 files were exactly +1, and this was why.**
            if len(names) == 1 and names[0] == g.strings[0]:
                names = []
                continue
            # ★★★★★★ **DICT IFF THE KEY RUN LENGTH EQUALS THE HEADER'S RAW VALUE.**
            #
            #   Two INDEPENDENT signals must agree:
            #     * the HEADER states the key count (its RAW value, unshifted)
            #     * `_iskey` finds a run of key-refs
            #
            #   MEASURED AGREEMENT: `.mshadergraph` **99.1%** · `.mgraphobject` 97.6% ·
            #   `.manimsubsys` 93.6%. And EVERY mismatch is NEGATIVE -- the header claims MORE keys
            #   than the run found -- with wild outliers (**-1,609,804**) that are simply ARRAYS,
            #   whose second token is a SLOT, not a count.
            #
            #   ★ THIS BREAKS THE CIRCULARITY. The dict/array decision no longer DEPENDS on the key
            #     run -- it depends on whether the run AGREES WITH THE HEADER. No guessing either way.
            #   ⚠⚠ AND THIS CHECK IS **INERT ON PURPOSE** -- it reads `T[i]`, THE OPENER (always 0),
            #      so `_hdr` is always 0 and it never fires.
            #
            #      Pointing it at `T[i+1]` (the actual header) MAKES IT FIRE -- **AND IT DESTROYS
            #      THE PARSE**:
            #          C10 91.0% -> 100.0%   (every token claimed)
            #          C13 171/200 -> **0/200** · C12 -> **None** (NO ROOT FOUND AT ALL)
            #          `_header.mbakedlevel` root **23 keys -> 22**
            #          p_eyeexpression / ca_rda -> **RED**
            #
            #      ★★ WHY: `skip == 1` MEANS THE KEYS START AT `i+1` -- i.e. **THERE IS NO HEADER**.
            #         The parser already supports BOTH layouts (headered and headerless). The
            #         `header raw == key count` law holds **99.1%** -- but ONLY FOR OBJECTS THAT
            #         HAVE A HEADER. Applying it to a HEADERLESS dict rejects it, it falls through
            #         to ARRAY, and the roots vanish.
            #
            #      -> The law is REAL. The check needs to know WHICH LAYOUT it is looking at FIRST --
            #         and that is the same circularity as everything else here. **LEFT INERT, and
            #         left documented, rather than deleted.**
            _hdr = int(T[i].value) if T[i].kind != "F" else -1
            if skip == 1 and names and len(names) != _hdr:
                names = []
                continue                        # (inert -- see above)
            if names and k + len(names) <= end:
                best = (len(names), names, k)
                break                           # ★ FIRST hit wins -- not the longest
        if best:
            _n, names, k = best
        else:
            names = []
        if not names:
            # ★ NO KEY RUN AT EITHER OFFSET -> maybe EMPTY. But the DICT CHECK MUST COME FIRST:
            #   the old order fired EMPTY on [opener][0] and never reached the offset-2 key run --
            #   losing a 32-token dict whose header sat at offset 2:
            #       233 [opener]  234 [0]  235 tag1:4 (HEADER)  236+ type, Events, GroupName...
            #   `npc_scorpion_charge_windup` and `npc_samson_takeoff` were the two largest interior
            #   spans in the corpus, and both were this.
            if T[i].kind != "F" and int(T[i].value) == 0:
                _peek = i + 1
                _slot = False
                if _peek < end:
                    t2 = T[_peek]
                    _slot = (_isnull(t2) or _isref(t2) or t2.kind == "F"
                             or ((int(t2.value) & 3) == 0 and int(t2.value) != 0)
                             or ((int(t2.value) & 3) == 2 and not ((int(t2.value) >> 2) & 1)))
                if not _slot:
                    objs.append((start, i + 1, {}))
                    i += 1
                    continue
        if names and k + len(names) <= end:
            # ⚠⚠⚠ THE VALUE RUN EXTENDS PAST `len(keys)` -- **AND THAT IS WRONG, BUT IT IS NOT
            #     SAFE TO SIMPLY STOP.**
            #
            #   ★ A DICT IS **EXACTLY `2 + 2N` TOKENS**: `[opener][header][key x N][value x N]`.
            #     Proven on a 605-byte file with ZERO FLOATS (`vx_fx_scale.mshadergraph`, header 29,
            #     walk 27, self-refs [24, 25]) -- `2 + 2N` is exact for EVERY dict in it (19, 21, 23,
            #     27, 29), and the run below OVERRUNS on 21, 23 and 29:
            #
            #         obj 21   5 keys  [78.. 90) correct -- but the run ate tok 90 (v=300), 91 (v=75)
            #         obj 23   2 keys  [96..102) correct -- but the run ate tok 102 (v=158), 103 (v=65)
            #
            #     **THE SWALLOWED PAIRS ARE `(300, 75)` AND `(158, 65)` -- NODE SCREEN POSITIONS.**
            #     They are the TWO MISSING OBJECTS: **27 + 2 = 29 = the header. The arithmetic closes.**
            #     The old opener test (`v == 0`) does not fire on `raw=1200` (`v=300`), so the run
            #     keeps eating. Where it stops correctly (obj 19), it is **BY LUCK** -- the next token
            #     happened to be `raw=1`.
            #
            #   ✗✗ **BUT ENFORCING `2 + 2N` ALONE MAKES THINGS WORSE** -- MEASURED, 448 files:
            #         C17  98 -> **94** · self-refs 1,583 -> **1,684** · fully-correct 96 -> **93**
            #      Cutting the dict short leaves the freed pairs **UNCLAIMED** -- no object is built
            #      there -- so the ids shift DIFFERENTLY rather than CORRECTLY. **HALF A FIX IS WORSE
            #      THAN NONE.** C17 is the arbiter and it went DOWN. **REVERTED.**
            #
            #   ★★★ THE BLOCKER, PRECISELY: **THE POSITION PAIR HAS NO OPENER.**
            #       Every object in this format begins with a small opener token (raw 0, 1 or 3 --
            #       measured over every object in that file). `raw=1200` and `raw=632` are NOT
            #       openers by any reading. **SO `[x][y]` IS AN OBJECT WITH NO OPENER, WHICH
            #       CONTRADICTS THE OBJECT GRAMMAR THIS PROJECT HAS RELIED ON THROUGHOUT.**
            #       **RESOLVE THAT AND BOTH FIXES LAND TOGETHER.** Until then the extension stays --
            #       it is wrong, but it is the LESS wrong of the two.
            j = k + len(names)
            while j < end:
                t = T[j]
                if t.kind != "F" and (int(t.value) >> 2) == 0:
                    break                       # a value-0 token opens the next object
                j += 1
            vals = []
            for n in range(len(names)):
                t = T[k + n]
                vals.append(ObjRef(int(t.value) >> 2) if _isref(t) else g.tok_value(t))
            d = dict(zip(names, vals))
            objs.append((start, max(j, k + len(names)), d))
            i = max(j, k + len(names))
            # ⚠⚠ DO NOT STOP AT THE ROOT.
            #    `break  # the ROOT is the LAST object` was here, and it was true of every PLAIN
            #    file and FALSE OF EVERY BAKED ONE.
            #
            #    A BAKED `.mgraphobject` holds **TWO TOP-LEVEL DOCUMENTS**: the authored graph, and
            #    a compiled RUNTIME BLOB that follows it --
            #
            #        [OPENER][HEADER] ContainsImpulseCheckpoints, ExecInfo, FixedTypeNodeData,
            #        GroupsData, HasImpulseData, ImpulseNodesData, IsCellAware, IsPassive, IsStatic,
            #        NodesInfoData, SpecialGroupsData, _OptimizedState, _OriginalState, ...
            #
            #    In `dlc2_nat_diorama_spires` that is **15,461 TOKENS AFTER THE ROOT** -- 11.8% of
            #    the file, and almost exactly the baked C10 gap. The parser walked up to the graph
            #    root and stopped, so the entire runtime document was dark: baked C11 and C13 both
            #    read 0/30 locally, and 29/19,870 across the corpus.
            #
            #    ⚠⚠ BUT REMOVING THE BREAK OUTRIGHT WAS ALSO WRONG, and it cost the PLAIN shape
            #       badly: a plain file's root IS last, and what follows it is the RAW TRAILING
            #       TYPE-CODE TABLE. Parsing that as objects produced THOUSANDS of orphans per file:
            #
            #                          C10        C11          C12          C13
            #         break always    91.4%    15/1,858    62/1,833   1,468/1,858
            #         never break    100.0%   264/1,858     9/1,833      23/1,858   <- C13 DESTROYED
            #
            #    ★ THE RULE IS NOT "NEVER STOP". IT IS:
            #         a PLAIN file's root IS last -- what follows is the RAW trailing table.
            #         a BAKED file's root is followed by a SECOND DOCUMENT (the runtime blob).
            #   ★★ RE-TESTED ON THE **FIXED** PARSER (pool shift fixed, `nc` fixed, nine document
            #      roots, header-consistency check) -- **AND THE DECISION HOLDS.** Never-breaking:
            #
            #                        C10       C11      C13      orphans   mean |short|
            #        break at root   91.0%    0/200   171/200       588       45.2
            #        NEVER break    100.0%    0/200     **0/200**  8,197      38.1
            #
            #      C10 hits 100% and **C13 IS DESTROYED**: every object built after the root is
            #      UNREFERENCED (38 new orphans per file), and the shortfall barely moves -- so they
            #      are NOT the missing objects either.
            #
            #      ★ Re-measuring an INHERITED DECISION on a FIXED parser is exactly right, and this
            #        time the old answer WON. That is not a wasted test -- it is the difference
            #        between knowing and assuming.
            if ROOT <= set(d) and not _is_baked(g):
                break                           # ★ ONLY at the ROOT, and only in a PLAIN file
            continue
        # an ARRAY: a sparse slot run.
        #   ★ THE BODY MAY START AT i OR AT i+1 -- some arrays carry a header, some do not.
        #     `ban_screech [460..520)` is [0][tag1 v=7][60 bare ints]: an OPENER, a HEADER, then the
        #     slots. Scanning from i hit the header, which is not a slot, and bailed instantly --
        #     losing all 60 tokens even after bare ints were allowed.
        #   ★ SLOTS MAY BE BARE INTEGERS. `ban_screech` [460..520) is an opener + header followed by
        #     60 plain ints -- SEQUENTIAL NODE IDS (1132036, 1132037, 1132038, ...). It is a
        #     legitimate object, and the old slot test (nulls / refs / int+ref pairs only) rejected
        #     it outright, losing 60 tokens.
        def _isstr(t):
            # ★ A STRING REFERENCE is a valid ARRAY SLOT. tag-2, EVEN value -> a pool string.
            #   `npc_navi_ground_mount_kuru [263..303)` is an opener followed by 38 tag-2 refs:
            #   C_hair_23, C_hair_24, C_hair_25, ... -- a LIST OF BONE NAMES, entirely invisible
            #   because the slot test only accepted tag-3 OBJECT refs.
            if t.kind == "F" or (int(t.value) & 3) != 2:
                return False
            v = int(t.value) >> 2
            return not (v & 1) and g.deref(v) is not None

        def _slots_from(j):
            # ★ ANY NON-ZERO TOKEN IS A SLOT. An array's element does not have to be a VALID
            #   reference -- it only has to be a VALUE.
            #   The raw regions (`npc_scorpion_gun_aim` [44..62)) hold tag-2 tokens pointing at pool
            #   entry 327,649 in a file whose pool has 104 strings. They are DATA. Refusing them as
            #   slots stalled the parse and left the whole region unclaimed.
            #   The array simply runs to the next ZERO -- which is the only real delimiter.
            k = j
            while k < end:
                t = T[k]
                if t.kind == "F":
                    k += 1
                    continue
                if int(t.value) == 0:
                    break                       # a ZERO opens the next object
                k += 1
            return k

        k0 = _slots_from(i)                     # headerless
        k1 = _slots_from(i + 1) if i + 1 < end else i    # with a header
        k = k0 if (k0 - i) >= (k1 - i - 1) and k0 > i else k1
        if k <= i + 1 and k0 == i:              # nothing to consume -- not an object
            i = start + 1
            continue
        objs.append((start, k, None))
        i = k
    return objs


def document(g):
    """★ -> the reconstructed SJSON document (dicts, lists, scalars). THE decode path."""
    objs, nc = _parse_objects(g)
    byid = {3 + n: o for n, o in enumerate(objs)}
    T = g.tokens
    root = next(((3 + n) for n, (_a, _b, d) in enumerate(objs) if d and ROOT <= set(d)), None)
    if root is None:
        return None

    def build(oid, seen):
        if oid in seen or oid not in byid:
            return None
        seen = seen | {oid}
        a, b, d = byid[oid]
        if d == {}:
            return {}
        if d:
            return {k: (build(int(v), seen) if isinstance(v, ObjRef) else v)
                    for k, v in d.items()}
        out = []
        for t in T[a:b]:
            if _isref(t):
                out.append(build(int(t.value) >> 2, seen))
            elif _isnull(t):
                out.append(None)
            elif t.kind == "F":
                out.append(t.value)
            elif (int(t.value) & 3) == 2 and not ((int(t.value) >> 2) & 1):
                out.append(g.deref(int(t.value) >> 2) or (int(t.value) >> 2))
            else:
                out.append(int(t.value) >> 2)
        return out

    return build(root, set())


def nodes(g):
    """-> the graph's nodes, from the reconstructed document. Works on EVERY shape.

    ⚠ Returns [] when the object table is INCOMPLETE -- `root.nodesById` then points past the end of
      the table and cannot resolve. **That is the correct behaviour**: the decoder is right exactly
      when the object table is, and `integrity()` tells you which files those are. It does NOT
      silently return a partial answer.
    """
    doc = document(g)
    if not doc:
        return []
    nb = doc.get("nodesById")
    if not isinstance(nb, list):
        return []
    return [n for n in nb if isinstance(n, dict) and n]


def nconns_from_root(g, objs):
    """★ THE FREE ORACLE FOR THE CONNECTION COUNT: `root.connectionsById` IS AN ARRAY, and its slot
    count IS the number of connections. The file states its own answer.

    ⚠ `derive_nconns()` is a HEURISTIC, and it was graded **20/20 (100%)** -- against `.manimsubsys`
      LIGHT EXPORTS. It was NEVER checked against `.mgraphobject`, which has no light export, and on
      that corpus it agrees with the root only **22/27 (81.5%)**, off by ±1:

          modular_temperate_cliff_h   derived 0   root says 1
          pr_msv_0189_a               derived 1   root says 0

      **A routine validated only where an oracle existed, then trusted where none did.** The oracle
      was in the file the whole time.
    """
    T = g.tokens
    _rid, root = find_root(objs)                # ★ ANY document root, not just the GRAPH's
    if not root:
        return None
    # ★★★ A DOCUMENT WITH NO `connectionsById` HAS **NO CONNECTIONS**. `nc` MUST BE 0.
    #
    #   `derive_nconns()` is a GRAPH heuristic, and it was running on documents that have no
    #   connections at all. In `t[6208,1024,128]_b[0].mbucket` it returned **4**, and the parser
    #   skipped the object's **4x4 TRANSFORM MATRIX** as four raw "connection quads":
    #
    #       id 3 ARR [0..4)   1.75,    0,    0,  ~0
    #       id 4 ARR [4..8)      0, 1.75,    0,  ~0     <- THE MATRIX
    #       id 5 ARR [8..12)     0,    0, 1.75,  ~0
    #       id 6 ARR [12..16)    0,    0,    0,   1
    #
    #   `.mbucket` is **502,587 files -- 83% OF THE CORPUS.** `.msequence` likewise has no
    #   connections. The connection-row skip has been silently corrupting all of them.
    if "connectionsById" not in root:
        return 0
    cb = root.get("connectionsById")
    if not isinstance(cb, ObjRef) or not (3 <= int(cb) < 3 + len(objs)):
        return None
    a, b, d = objs[int(cb) - 3]
    if d:
        return None                             # a dict, not the connection list
    return sum(1 for t in T[a:b] if _isref(t))
import os, sys, struct

WIDTH = {"L": 1, "r": 2, "R": 3, "Q": 4}


FFBV2_BUILD="2026-12-10-r228-linkbuild"

# ═══════════════════════════════════════════════════════════════════════════════════════════════
# DETERMINISTIC TYPECODE WALK (r85) — "PARSE, don't SEARCH", finally literal.
#
#   Source of the grammar: bv2_reader.py (hunter.exe jump tables + the paired Hunter .light
#   corpus), reconciled against this file's corpus-certified container/header laws:
#
#     body    = the WRITER's h[2] tokens, entities in id order, first id 3
#     trailer = nobj typecodes, one per entity (this file's "code table")
#     h[-1]   = (root_eid << 2) | 3  — the header stores a REFERENCE TO THE ROOT (4*nobj + 11)
#
#     typecode & ~1   shape
#        0   struct   [A][B] + A bare slots + B keys + B values
#        2   u32 (1)      4  i64 (2: lo, hi)      6  bool (1; value = anti-dedup ordinal)
#       10   float4      12  int4      14  float3      16  int3      18  float2      20  int2
#       22   guid '#'    24  guid '#&'   (4 words, printed w1 w0 w3 w2)
#     low bit = the flag h[1] counts.
#
#     value token (u = stored varint value):
#        u&3 == 0  int      sign-extend at the varint's payload width, then >> 2
#        u&3 == 1  float    bits = sign<<31 | ((q & 0x1FFFFFFF) + 0x30000000),  q = u >> 2; payload 0 = +/-0.0
#        u&3 == 2  string   pool[u >> 3], bit 2 = flag f
#        u&3 == 3  entity   eid = u >> 2;  0 = slot marker, 1 = true, 2 = false
#
#   varint: tag0 1B · tag1 2B · tag2 4B · tag3 = 0x03 + raw u32 (5B). ONE dialect in the tail.
#   The byte 0x03 therefore ONLY ever opens a 5-byte cell: there is no 1-byte `null` token
#   (a null/marker slot is u == 3, i.e. the byte 0x0C), so the float-vs-opener collision that
#   tokenize() documents does not arise here and nothing is searched.
#
#   STATUS: the grammar is certified on SYNTHETIC files only (authored under it, accepted by
#   header()/code_table()/graph_roundtrip). `walksurvey` is the corpus referee — it reports the
#   closure rate and every disagreement class. Nothing here replaces graph_segment until it has.
# ═══════════════════════════════════════════════════════════════════════════════════════════════
_DW_VEC = {2: 1, 10: 4, 12: 4, 14: 3, 16: 3, 18: 2, 20: 2}
_DW_FLOAT = {10, 14, 18}
_DW_FIXED = {2: 1, 4: 2, 6: 1, 8: 1, 10: 4, 12: 4, 14: 3, 16: 3, 18: 2, 20: 2, 22: 4, 24: 4, 26: 4}


class DWError(ValueError):
    def __init__(self, cls, detail=None):
        ValueError.__init__(self, f"{cls}: {detail}")
        self.cls = cls
        self.detail = detail


def dw_tokenize(tail, start=0, maxtok=None):
    """One dialect: (values, widths, offsets, end_offset, clean). `clean` is False when the
    stream ends inside a token."""
    U, W, O = [], [], []
    i, n = start, len(tail)
    ua, wa, oa = U.append, W.append, O.append
    unpack = struct.unpack_from
    while i < n:
        if maxtok is not None and len(U) >= maxtok:
            break
        b = tail[i]
        t = b & 3
        if t == 0:
            ua(b >> 2); wa(1); oa(i); i += 1
        elif t == 1:
            if i + 2 > n:
                return U, W, O, i, False
            ua((b | (tail[i + 1] << 8)) >> 2); wa(2); oa(i); i += 2
        elif t == 2:
            if i + 4 > n:
                return U, W, O, i, False
            ua(unpack("<I", tail, i)[0] >> 2); wa(4); oa(i); i += 4
        else:
            if i + 5 > n:
                return U, W, O, i, False
            ua(unpack("<I", tail, i + 1)[0]); wa(5); oa(i); i += 5
    return U, W, O, i, True


def _dw_signed(u, w):
    if w == 5:
        return u - (1 << 32) if u >= (1 << 31) else u
    bits = 6 if w == 1 else (14 if w == 2 else 30)
    return u - (1 << bits) if u >= (1 << (bits - 1)) else u


def dw_spans(U, nobj, nbody, widths=None):
    """Linear parse of the body by the trailer. Returns (codes, ends) — ends[k] is the body
    index one past entity k (eid = k + 3). Raises DWError; never guesses."""
    if nbody < 0 or nbody + nobj > len(U):
        raise DWError("short", (len(U), nbody, nobj))
    codes = U[nbody:nbody + nobj]
    ends = []
    i = 0
    for k, tc in enumerate(codes):
        base = tc & ~1
        if base == 0:
            if i + 2 > nbody:
                raise DWError("overrun", k)
            n = 2 + U[i] + 2 * U[i + 1]
        else:
            n = _DW_FIXED.get(base)
            if n is None:
                n = widths.get(base) if widths else None
                if n is None:
                    raise DWError("typecode", tc)
        i += n
        if i > nbody:
            raise DWError("overrun", k)
        ends.append(i)
    if i != nbody:
        raise DWError("unclaimed", nbody - i)
    return codes, ends


class _DWGraph:
    """A file in the PLAIN container shape (bv2_simple): no variants, nothing searched."""
    def __init__(self, data, simple):
        self.data = data
        self.simple = simple
        self.strings = [b.decode("latin1") for b in simple["pool"]]
        self.tail = b""
        self.container = None


def dw_load(path):
    """Read by the plain container laws when the file has that shape and its walk closes;
    otherwise fall back to the older variant-tolerant loader."""
    with open(path, "rb") as f:
        data = f.read()
    return dw_load_bytes(data, path)


def dw_load_bytes(data, path=None):
    """dw_load() from the file's bytes."""
    try:
        S = bv2_simple(data)
        dw_spans(S["U"], S["nent"], S["b"])
        return _DWGraph(data, S)
    except (ValueError, IndexError, struct.error):
        return load_bytes(data, path)


def dw_open(g, solve=True):
    """Locate the token stream and close the walk. Tries, in order, and reports which held:
         start  = tail offset 0, else the byte after each early NUL (deferred pool names and
                  inline text preambles sit at the tail start and are NOT tokens)
         body   = 'h2' (the header's writer count) else 'end' (trailer = the last nobj tokens)
       Unknown typecodes are SOLVED (width 1..8) only when exactly one assignment closes."""
    S = getattr(g, "simple", None)
    if S is not None:
        nobj, nbody = S["nent"], S["b"]
        codes, ends = dw_spans(S["U"], nobj, nbody)
        return {"h": {"nobj": nobj, "nflag": S["a"], "ntokens_writer": nbody + nobj,
                      "size_ok": False, "size_field": S["c"]},
                "nobj": nobj, "nbody": nbody, "U": S["U"], "W": S["W"], "O": None,
                "codes": codes, "ends": ends, "start": 0, "rule": "h2", "solved": {},
                "pad": S["extra"], "clean": True,
                "pad_zero": not any(S["U"][nbody + nobj:]), "plain": True,
                "root_ok": S["c"] == (((nobj + 2) << 2) | 3), "flag_ok":
                    S["a"] == sum(1 for x in codes if x & 1)}
    h = header(g.data)
    if not h or not h.get("nobj"):
        raise DWError("header", None)
    nobj = h["nobj"]
    h2 = (h["ntokens_writer"] - nobj) if h.get("ntokens_writer") is not None else None
    tail = g.tail
    starts = [0]
    lim = min(len(tail), 4096)
    j = tail.find(b"\0", 0, lim)
    while j != -1 and len(starts) < 48:
        starts.append(j + 1)
        j = tail.find(b"\0", j + 1, lim)
    first = None
    for s in starts:
        if s and len(tail) > (8 << 20):
            break
        U, W, O, end, clean = dw_tokenize(tail, s)
        for rule in ("h2", "end"):
            if rule == "h2":
                if h2 is None:
                    continue
                nbody = h2
            else:
                nbody = len(U) - nobj
                if nbody == h2:
                    continue
            solved = {}
            try:
                try:
                    codes, ends = dw_spans(U, nobj, nbody)
                except DWError as e:
                    if e.cls != "typecode" or not solve or nbody < 0 or nbody + nobj > len(U):
                        raise
                    unk = sorted({c & ~1 for c in U[nbody:nbody + nobj]
                                  if c & ~1 and (c & ~1) not in _DW_FIXED})
                    if not unk or len(unk) > 3 or any(c > 255 for c in unk):
                        raise
                    import itertools as _it
                    hits = []
                    for combo in _it.product(range(1, 9), repeat=len(unk)):
                        try:
                            dw_spans(U, nobj, nbody, dict(zip(unk, combo)))
                        except DWError:
                            continue
                        hits.append(combo)
                        if len(hits) > 1:
                            break
                    if len(hits) != 1:
                        raise DWError("typecode-ambiguous" if hits else "typecode", unk)
                    solved = dict(zip(unk, hits[0]))
                    codes, ends = dw_spans(U, nobj, nbody, solved)
            except DWError as e:
                if first is None:
                    first = e
                continue
            return {"h": h, "nobj": nobj, "nbody": nbody, "U": U, "W": W, "O": O,
                    "codes": codes, "ends": ends, "start": s, "rule": rule,
                    "solved": solved, "pad": len(U) - nbody - nobj, "clean": clean,
                    "pad_zero": not any(U[nbody + nobj:])}
    raise first or DWError("open", None)


def _dw_inline_bits(q):
    """inline float payload -> float32 bits.  Payload 0 is +/-0.0 (r94); the float whose bits
    are exactly 0x30000000 therefore cannot be inline and is a typecode-8 entity."""
    sign = ((q >> 29) & 1) << 31
    lo = q & 0x1FFFFFFF
    return sign if lo == 0 else sign | ((lo + 0x30000000) & 0x7FFFFFFF)


def _dw_vec_text(U, W, st, en, base):
    """Text of a vector entity (typecodes 10..20)."""
    if base in _DW_FLOAT:
        vs = [_dw_fmt_fbits(_dw_signed(U[j], W[j])) for j in range(st, en)]
        if all(_SJ_INT.match(v) for v in vs) and "-0" not in vs:
            vs = [v + ".0" for v in vs]
    else:
        vs = [str(_dw_signed(U[j], W[j])) for j in range(st, en)]
    return " ".join(vs)


def _dw_fmt_fbits(bits):
    """float32 bit pattern -> text.  Non-finite values keep every bit: inf, -inf, nan, -nan,
    and nan:XXXXXXXX for a NaN that is not the canonical quiet one."""
    bits &= 0xFFFFFFFF
    if bits & 0x7F800000 == 0x7F800000:
        if bits & 0x007FFFFF == 0:
            return "-inf" if bits >> 31 else "inf"
        if bits & 0x7FFFFFFF == 0x7FC00000:
            return "-nan" if bits >> 31 else "nan"
        return "nan:%08X" % bits
    return _dw_fmt_float(struct.unpack("<f", struct.pack("<I", bits))[0])


_SJ_NONFINITE = re.compile(r"^(-?inf|-?nan|nan:[0-9A-Fa-f]{8})$")


def _sj_fbits(word):
    """text float -> float32 bit pattern (inverse of _dw_fmt_fbits)."""
    if _SJ_NONFINITE.match(word):
        if word.startswith("nan:"):
            return int(word[4:], 16)
        neg = 0x80000000 if word[0] == "-" else 0
        return neg | (0x7F800000 if word.endswith("inf") else 0x7FC00000)
    return struct.unpack("<I", struct.pack("<f", float(word)))[0]


def _dw_g8(x):
    """The game's 8-digit float print. It is %.8g except for one quirk of its printer (r106,
    9,713 corpus words, no counter-example): when the exact value has at most 10 fractional
    digits (x*1024 is whole), the 9th significant digit is 5 and more digits follow, the
    printer treats it as an exact tie and rounds half to EVEN, so an even 8th digit stays
    (155.884765625 -> 155.88476, not 155.88477)."""
    s = "%.8g" % x
    if x != x or x in (float("inf"), float("-inf")) or x == 0:
        return s
    try:
        if not (x * 1024.0).is_integer():
            return s
    except OverflowError:
        return s
    import decimal as _d
    sign, digs, exp = _d.Decimal(x).as_tuple()
    digs = list(digs)
    while len(digs) > 1 and digs[-1] == 0:
        digs.pop(); exp += 1
    if len(digs) > 9 and digs[8] == 5 and digs[7] % 2 == 0:
        return "%.8g" % float(_d.Decimal((sign, tuple(digs[:8]), exp + len(digs) - 8)))
    return s


def _dw_fmt_float(x):
    if x != x:
        return "nan"
    if x in (float("inf"), float("-inf")):
        return "inf" if x > 0 else "-inf"
    tgt = struct.pack("<f", x)
    for prec in (8, 9):
        s = "%.*g" % (prec, x)   # r107: the r106 rule (_dw_g8) is NOT used; see spec
        try:
            if struct.pack("<f", float(s)) == tgt:
                return s
        except (OverflowError, ValueError):
            break
    return repr(x)


def _dw_str(s):
    q = "'" if ('"' in s and "'" not in s) else '"'
    out = []
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == q:
            out.append("\\" + q)
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")   # r104: carriage return is escaped too (14 corpus chunks)
        elif ch == "\x00":
            out.append("\\x00")
        else:
            # r102: the game writes every other byte RAW inside a string — control characters,
            # 0x7F and bytes that are not UTF-8 (kept here as surrogate escapes)
            out.append(ch)
    return q + "".join(out) + q


def dw_document(g, opened=None, file_prefix=True, sort_keys=True):
    """The whole document, from the root the header points at, as SJSON text.
    Layout, quoting, number format and key order follow the game's own text-form files
    (sjsoncheck: 115/115 reproduced). sort_keys=False keeps the STORED key order instead.
    file_prefix: True = F"..." where the string ref carries flag bit f (HYPOTHESIS, see
    walksurvey's file-key line); "slash" = the old stand-in; False = never."""
    d = opened or dw_open(g)
    U, W, codes, ends, nobj = d["U"], d["W"], d["codes"], d["ends"], d["nobj"]
    pool = g.strings
    npool = len(pool)
    notes = []

    def span(eid):
        k = eid - 3
        return (ends[k - 1] if k else 0), ends[k], codes[k]

    def guid(st, tc):
        w1, w0, w3, w2 = (_dw_signed(U[j], W[j]) & 0xFFFFFFFF for j in range(st, st + 4))
        return ("#&" if (tc & ~1) == 24 else "#") + "%08X%08X%08X%08X" % (w0, w1, w2, w3)

    def sref(u):
        ix = u >> 3
        if ix >= npool:
            notes.append(f"string ref {ix} out of pool ({npool})")
            return f"<str#{ix}>"
        s = _dw_text(pool[ix])
        if _SJ_GUID.match(s):
            return s
        if file_prefix == "slash":
            isfile = "/" in s
        else:
            isfile = bool(file_prefix) and bool((u >> 2) & 1)
        return ("F" if isfile else "") + _dw_str(s)

    out = []
    stack = set()

    def scalar(i):
        u = U[i]
        s = u & 3
        if s == 0:
            return str(_dw_signed(u, W[i]) >> 2)
        if s == 1:
            q = (_dw_signed(u, W[i]) & 0xFFFFFFFF) >> 2   # r95: float tokens sign-extend too
            bits = _dw_inline_bits(q)
            lx = _dw_fmt_fbits(bits)
            return lx + ".0" if _SJ_INT.match(lx) else lx
        if s == 2:
            return sref(u)
        eid = u >> 2
        if eid == 1:
            return "true"
        if eid == 2:
            return "false"
        if eid == 0:
            return "nil"
        return None

    def emit_tok(i, ind):
        r = scalar(i)
        if r is not None:
            out.append(r)
        else:
            emit_ent(U[i] >> 2, ind)

    def emit_ent(eid, ind):
        if not (3 <= eid < 3 + nobj):
            notes.append(f"entity ref E{eid} out of range")
            out.append(f"<E{eid}>")
            return
        if eid in stack:
            notes.append(f"cycle through E{eid}")
            out.append(f"<cycle E{eid}>")
            return
        st, en, tc = span(eid)
        base = tc & ~1
        if base in (22, 24):
            out.append(guid(st, tc))
            return
        if base == 6:
            out.append("l%d" % _dw_signed(U[st], W[st]))
            return
        if base == 8:
            lx = _dw_fmt_fbits(_dw_signed(U[st], W[st]))
            out.append(lx + ".0" if _SJ_INT.match(lx) and lx != "-0" else lx)
            return
        if base == 4:
            u64 = ((_dw_signed(U[st + 1], W[st + 1]) & 0xFFFFFFFF) << 32) | \
                  (_dw_signed(U[st], W[st]) & 0xFFFFFFFF)
            out.append("l" + str(u64 - (1 << 64) if u64 >= (1 << 63) else u64))
            return
        if base in _DW_VEC:
            out.append(_dw_vec_text(U, W, st, en, base))
            return
        if base == 26:                         # r94: second 4-float type, printed "q w x y z"
            out.append("q " + " ".join(_dw_fmt_fbits(_dw_signed(U[j], W[j]))
                                       for j in range(st, en)))
            return
        if base != 0:
            out.append("<t%d: %s>" % (tc, " ".join(str(U[j]) for j in range(st, en))))
            return
        a, b = U[st], U[st + 1]
        if a == 0 and b == 0:
            out.append("{}")
            return
        stack.add(eid)
        pad = "\t" * ind
        out.append("{\n")
        prev = -1
        for pos in range(a):
            i = st + 2 + pos
            if U[i] == 3:                      # E0: an empty slot
                continue
            out.append(pad)
            if pos != prev + 1:
                out.append("[%d] = " % pos)
            prev = pos
            emit_tok(i, ind + 1)
            out.append(",\n")
        k0 = st + 2 + a
        order = []
        ints = []
        for j in range(b):
            ki = k0 + j
            ku = U[ki]
            ks = ku & 3
            if ks == 2:
                ix = ku >> 3
                kn = _dw_text(pool[ix]) if ix < npool else f"<str#{ix}>"
                order.append((2, 0, kn, j))
            elif ks == 0:
                ints.append((_dw_signed(ku, W[ki]) >> 2, j))
            elif 3 <= (ku >> 2) < 3 + nobj and (span(ku >> 2)[2] & ~1) == 2:
                kst = span(ku >> 2)[0]              # r95: wide int key = typecode-2 entity
                ints.append((_dw_signed(U[kst], W[kst]), j))
            else:
                order.append((1, 0, "", j))
        ints.sort()
        for kint, j in ints:
            out.append(pad)
            if kint != prev + 1 or kint < 0:
                out.append("[%d] = " % kint)
            prev = kint
            emit_tok(k0 + b + j, ind + 1)
            out.append(",\n")
        if sort_keys:
            order.sort(key=lambda t: t[:3])
        for kind, kint, kn, j in order:
            ki, vi = k0 + j, k0 + b + j
            ku = U[ki]
            out.append(pad)
            if kind == 2:
                out.append(kn if _SJ_BARE_KEY.match(kn) else
                           "[" + (kn if _SJ_GUID.match(kn) else _dw_str(kn)) + "]")
            elif (ku & 3) == 3 and 3 <= (ku >> 2) < 3 + nobj and (span(ku >> 2)[2] & ~1) in (22, 24):
                kst, _, ktc = span(ku >> 2)
                out.append("[%s]" % guid(kst, ktc))
            else:
                out.append("[")
                emit_tok(ki, ind + 1)
                out.append("]")
            out.append(" = ")
            emit_tok(vi, ind + 1)
            out.append(",\n")
        out.append("\t" * (ind - 1) + "}")
        stack.discard(eid)

    h = d["h"]
    root = 3 + nobj - 1
    if h.get("size_ok") is False and h.get("size_field", 0) & 3 == 3:
        cand = h["size_field"] >> 2
        if 3 <= cand < 3 + nobj:
            root = cand
    import sys as _s
    _lim = _s.getrecursionlimit()
    _s.setrecursionlimit(max(_lim, 200000))
    try:
        emit_ent(root, 1)
    finally:
        _s.setrecursionlimit(_lim)
    out.append("\n")
    return "".join(out), notes



def _text_path(path):
    """Where a file's text form goes: beside it, '_text' added to its name, its own extension kept
    (x.mgraphobject -> x_text.mgraphobject). Never a .sjson file."""
    root, ext = os.path.splitext(str(path))
    return root + "_text" + (ext or ".txt")


def dw_decode(path, out=None):
    """`doc`: binary -> the SJSON document, by the deterministic walk. Returns the out path."""
    g = dw_load(path)
    d = dw_open(g)
    text, notes = dw_document(g, d)
    head = []
    if d["start"] or d["rule"] != "h2" or d["solved"] or d["pad"] or notes:
        head.append("// ffbv2 doc: start=%d body=%s pad=%d solved=%s" %
                    (d["start"], d["rule"], d["pad"], d["solved"] or "{}"))
        for n in notes[:20]:
            head.append("// note: " + n)
    if out is None:
        out = _text_path(path)
    with open(out, "w", encoding="utf-8", errors="surrogateescape", newline="\n") as f:
        f.write("\n".join(head) + ("\n" if head else "") + text)
    return out


# ═══════════════════════════════════════════════════════════════════════════════════════════════
# VALIDATOR (r87) — is the emitted document a PERFECT SJSON of this binary?
#
#   Four independent questions, each answered without trusting the emitter:
#     1 WALK      the deterministic walk closes on the file (else there is no document)
#     2 COMPLETE  every entity in the binary is reachable from the root, so nothing stored is
#                 missing from the text; and nothing stored is UNWRITABLE as SJSON (duplicate
#                 keys, non-finite floats, unknown typecodes, dangling refs, bad string bytes)
#     3 SYNTAX    the emitted text parses under a STRICT, separately written SJSON reader
#     4 FAITHFUL  the parsed text equals the binary's typed values, value for value and in order
#                 (floats compared by float32 bit pattern, not by print)
#   What this CANNOT establish: that the game accepts the text. `sjsoncheck` calibrates the
#   grammar against the game's own shipped text-form files; loading in-game is the only final test.
# ═══════════════════════════════════════════════════════════════════════════════════════════════
_SJ_BARE_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_SJ_INT = re.compile(r"^-?\d+$")
_SJ_FLOAT = re.compile(r"^(-?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?|-?inf|-?nan|nan:[0-9A-Fa-f]{8})$")
_SJ_GUID = re.compile(r"^#&?[0-9A-Fa-f]{32}$")
_SJ_LONG = re.compile(r"^l-?\d+$")


class SJError(ValueError):
    pass


def _dw_text(s):
    """Pool strings are held as latin-1 (byte-transparent). Text is UTF-8 when the bytes are."""
    if s.isascii():
        return s
    try:
        return s.encode("latin1").decode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return s


def sjson_strict(text):
    """Strict SJSON reader. Returns the root block ('S', [(key, node), ...]).
       key   None | ('k', name) | ('br', inner)        node  ('S', entries) | ('str', s, prefix)
                                                             | ('w', word) | ('V', [word, ...])
       Rejects: unterminated strings/blocks, raw control characters in strings, unknown escapes,
       stray '=' or tokens, text after the root. `//` and `/* */` comments are skipped."""
    n = len(text)
    toks = []
    i = 0
    line = 1
    while i < n:
        ch = text[i]
        if ch == "\n":
            toks.append(("nl", None, line)); line += 1; i += 1
        elif ch in " \t\r﻿":
            i += 1
        elif ch == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j == -1 else j
        elif ch == "/" and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j == -1:
                raise SJError(f"line {line}: unterminated comment")
            line += text.count("\n", i, j); i = j + 2
        elif ch in "{}=,":
            toks.append((ch, None, line)); i += 1
        elif ch == "[":
            j = text.find("]", i)
            if j == -1 or "\n" in text[i:j]:
                raise SJError(f"line {line}: unterminated [key]")
            toks.append(("br", text[i + 1:j].strip(), line)); i = j + 1
        elif ch in "\"'" or (ch.isalpha() and i + 1 < n and text[i + 1] in "\"'"):
            prefix = ""
            if ch not in "\"'":
                prefix = ch; i += 1
            qc = text[i]
            i += 1
            buf = []
            while True:
                if i >= n:
                    raise SJError(f"line {line}: unterminated string")
                c = text[i]
                if c == qc:
                    i += 1
                    break
                if c == "\\":
                    e = text[i + 1] if i + 1 < n else ""
                    m = {"\\": "\\", '"': '"', "'": "'", "n": "\n", "r": "\r", "t": "\t"}.get(e)
                    if e == "x" and re.match(r"[0-9a-fA-F]{2}", text[i + 2:i + 4]):
                        v = int(text[i + 2:i + 4], 16)
                        buf.append(chr(v) if v < 0x80 else chr(0xDC00 + v)); i += 4
                        continue
                    if m is None:
                        raise SJError(f"line {line}: unknown escape \\{e}")
                    buf.append(m); i += 2
                    continue
                if c == "\n" or c == "\x00":
                    raise SJError(f"line {line}: raw newline or NUL in string")
                buf.append(c); i += 1
            toks.append(("str", ("".join(buf), prefix), line))
        else:
            j = i
            while j < n and text[j] not in ' \t\r\n{}=,"[\'':
                j += 1
            if j == i:
                raise SJError(f"line {line}: unexpected {ch!r}")
            toks.append(("w", text[i:j], line)); i = j
    pos = [0]
    nt = len(toks)

    def skipnl():
        while pos[0] < nt and toks[pos[0]][0] == "nl":
            pos[0] += 1

    def value():
        k, v, ln = toks[pos[0]]
        if k == "{":
            pos[0] += 1
            return block(ln)
        if k == "str":
            pos[0] += 1
            return ("str", v[0], v[1])
        if k == "w":
            words = []
            while pos[0] < nt and toks[pos[0]][0] == "w":
                words.append(toks[pos[0]][1]); pos[0] += 1
            return ("w", words[0]) if len(words) == 1 else ("V", words)
        raise SJError(f"line {ln}: expected a value, found {k!r}")

    def block(ln0):
        entries = []
        while True:
            skipnl()
            if pos[0] >= nt:
                raise SJError(f"line {ln0}: block never closed")
            k, v, ln = toks[pos[0]]
            if k == "}":
                pos[0] += 1
                return ("S", entries)
            if k == ",":
                raise SJError(f"line {ln}: empty entry")
            key = None
            nxt = toks[pos[0] + 1][0] if pos[0] + 1 < nt else None
            if nxt == "=":
                if k == "w":
                    key = ("k", v)
                elif k == "str" and not v[1]:
                    key = ("k", v[0])
                elif k == "br":
                    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                        try:
                            key = ("k", sjson_strict("{" + v + ",}")[1][0][1][1])
                        except (SJError, IndexError):
                            raise SJError(f"line {ln}: bad quoted key")
                    else:
                        key = ("br", v)
                else:
                    raise SJError(f"line {ln}: {k!r} cannot be a key")
                pos[0] += 2
                if pos[0] >= nt:
                    raise SJError(f"line {ln}: key without a value")
            elif k == "br":
                raise SJError(f"line {ln}: [key] without '='")
            entries.append((key, value()))
            if pos[0] < nt and toks[pos[0]][0] == ",":
                pos[0] += 1
            elif pos[0] < nt and toks[pos[0]][0] not in ("nl", "}"):
                raise SJError(f"line {toks[pos[0]][2]}: entries must be separated")

    skipnl()
    if pos[0] >= nt or toks[pos[0]][0] != "{":
        raise SJError("document does not open with '{'")
    ln = toks[pos[0]][2]
    pos[0] += 1
    root = block(ln)
    skipnl()
    if pos[0] < nt:
        raise SJError(f"line {toks[pos[0]][2]}: text after the root block")
    return root


def dw_expect(g, d):
    """The binary's typed values, from the walk alone (no text involved).
       Returns (root_node, issues, info). Nodes:
         ('i', n) ('f', bits) ('b', bool) ('n',) ('g', text) ('s', text) ('v', 'i'|'f', [..])
         ('S', [(slots|None, node)], [(key, node)])   key: ('k', name) | ('i', n) | ('g', text)
       `issues` are reasons the file cannot be a perfect SJSON; `info` is counters."""
    from collections import Counter as _C
    U, W, codes, ends, nobj = d["U"], d["W"], d["codes"], d["ends"], d["nobj"]
    pool = g.strings
    npool = len(pool)
    issues = _C()
    info = _C()
    memo = {}
    onpath = set()
    nref = _C()

    def span(eid):
        k = eid - 3
        return (ends[k - 1] if k else 0), ends[k], codes[k]

    def guid(st, tc):
        w1, w0, w3, w2 = (_dw_signed(U[j], W[j]) & 0xFFFFFFFF for j in range(st, st + 4))
        return ("#&" if (tc & ~1) == 24 else "#") + "%08X%08X%08X%08X" % (w0, w1, w2, w3)

    def fnode(bits):
        bits &= 0xFFFFFFFF
        return ("f", bits)

    def string(u):
        ix = u >> 3
        if ix >= npool:
            issues["string_ref_out_of_pool"] += 1
            return ("s", None)
        s = pool[ix]
        info["string_refs"] += 1
        if (u >> 2) & 1:
            info["string_refs_flagged"] += 1
        if not s.isascii():
            info["non_ascii_strings"] += 1
            s = _dw_text(s)
            if any(0xDC80 <= ord(c) <= 0xDCFF for c in s):
                info["strings_with_non_utf8_bytes"] += 1
        if any(ord(c) < 0x20 and c not in "\n\r\t" for c in s):
            info["strings_with_control_chars"] += 1
        return ("s", s)

    def tok(i):
        u = U[i]
        s = u & 3
        if s == 0:
            return ("i", _dw_signed(u, W[i]) >> 2)
        if s == 1:
            q = (_dw_signed(u, W[i]) & 0xFFFFFFFF) >> 2   # r95: float tokens sign-extend too
            return fnode(_dw_inline_bits(q))
        if s == 2:
            return string(u)
        eid = u >> 2
        if eid == 1:
            return ("b", True)
        if eid == 2:
            return ("b", False)
        if eid == 0:
            return ("n",)
        return ent(eid)

    def ent(eid):
        if not (3 <= eid < 3 + nobj):
            issues["entity_ref_out_of_range"] += 1
            return ("x", "ref")
        nref[eid] += 1
        if eid in memo:
            return memo[eid]
        if eid in onpath:
            issues["reference_cycle"] += 1
            return ("x", "cycle")
        st, en, tc = span(eid)
        base = tc & ~1
        if base in (22, 24):
            r = ("g", guid(st, tc))
        elif base == 6:
            r = ("l", _dw_signed(U[st], W[st]))
        elif base == 8:
            r = fnode(_dw_signed(U[st], W[st]))
            info["float_entities"] += 1
        elif base == 4:
            u64 = ((_dw_signed(U[st + 1], W[st + 1]) & 0xFFFFFFFF) << 32) | \
                  (_dw_signed(U[st], W[st]) & 0xFFFFFFFF)
            r = ("l", u64 - (1 << 64) if u64 >= (1 << 63) else u64)
        elif base == 2:
            r = ("i", _dw_signed(U[st], W[st]))
        elif base in _DW_VEC:
            if base in _DW_FLOAT:
                r = ("v", "f", [fnode(_dw_signed(U[j], W[j]))[1] for j in range(st, en)])
            else:
                r = ("v", "i", [_dw_signed(U[j], W[j]) for j in range(st, en)])
        elif base == 26:
            r = ("v", "q", [_dw_signed(U[j], W[j]) & 0xFFFFFFFF for j in range(st, en)])
        elif base != 0:
            issues["unknown_typecode_%d" % tc] += 1
            r = ("x", "typecode")
        else:
            onpath.add(eid)
            a, b = U[st], U[st + 1]
            items = []
            prev = -1
            for p in range(a):
                i = st + 2 + p
                if U[i] == 3:
                    continue
                items.append((p if p != prev + 1 else None, tok(i)))
                prev = p
            if a and U[st + 2 + a - 1] == 3:
                issues["trailing_empty_slots"] += 1
            keyed = []
            seen = set()
            k0 = st + 2 + a
            names = []
            ints = []
            for j in range(b):
                ku = U[k0 + j]
                ks = ku & 3
                if ks == 2:
                    kn = string(ku)
                    key = ("k", kn[1])
                    names.append(kn[1] or "")
                elif ks == 0:
                    ints.append((_dw_signed(ku, W[k0 + j]) >> 2, j))
                    continue
                elif ks == 3 and 3 <= (ku >> 2) < 3 + nobj and (span(ku >> 2)[2] & ~1) == 2:
                    kst = span(ku >> 2)[0]
                    ints.append((_dw_signed(U[kst], W[kst]), j))
                    memo.setdefault(ku >> 2, ("i", _dw_signed(U[kst], W[kst])))
                    nref[ku >> 2] += 1
                    continue
                elif ks == 3 and 3 <= (ku >> 2) < 3 + nobj and (span(ku >> 2)[2] & ~1) in _DW_VEC:
                    kst, ken, ktc = span(ku >> 2)
                    key = ("vk", _dw_vec_text(U, W, kst, ken, ktc & ~1))
                    ent(ku >> 2)
                elif ks == 3 and 3 <= (ku >> 2) < 3 + nobj and (span(ku >> 2)[2] & ~1) in (22, 24):
                    kst, _, ktc = span(ku >> 2)
                    key = ("g", guid(kst, ktc))
                    memo.setdefault(ku >> 2, key)
                    nref[ku >> 2] += 1
                else:
                    issues["unwritable_key"] += 1
                    key = ("x", ku)
                if key in seen:
                    issues["duplicate_key"] += 1
                seen.add(key)
                keyed.append((key, tok(k0 + b + j)))
            ints.sort()
            for kint, j in ints:
                items.append((kint if (kint != prev + 1 or kint < 0) else None, tok(k0 + b + j)))
                prev = kint
            if len(names) > 1:
                info["structs_named"] += 1
                info["structs_keys_sorted"] += int(names == sorted(names))
            onpath.discard(eid)
            r = ("S", items, keyed)
        memo[eid] = r
        return r

    h = d["h"]
    root = 3 + nobj - 1
    if h.get("size_ok") is False and h.get("size_field", 0) & 3 == 3:
        cand = h["size_field"] >> 2
        if 3 <= cand < 3 + nobj:
            root = cand
    import sys as _s
    _lim = _s.getrecursionlimit()
    _s.setrecursionlimit(max(_lim, 200000))
    try:
        node = ent(root)
    finally:
        _s.setrecursionlimit(_lim)
    if node[0] != "S":
        issues["root_is_not_a_block"] += 1
    unreached = nobj - len(memo)
    if unreached:
        issues["entities_not_in_document"] += unreached
    info["entities"] = nobj
    info["entities_shared"] = sum(1 for e, c in nref.items() if c > 1 and codes[e - 3] & ~1 == 0)
    return node, issues, info


def _sj_num_ok(word, exp):
    if exp[0] == "i":
        return bool(_SJ_INT.match(word)) and int(word) == exp[1]
    if not (_SJ_INT.match(word) or _SJ_FLOAT.match(word)):
        return False
    if exp[0] == "f" and _SJ_INT.match(word) and word != "-0":
        return False
    try:
        return _sj_fbits(word) == exp[1]
    except (OverflowError, ValueError):
        return False


def dw_compare(exp, got, path="root", out=None, limit=20):
    """Value-for-value comparison of the binary's typed tree against the parsed text.
    Returns a list of mismatch descriptions (empty = faithful)."""
    out = [] if out is None else out
    stack = [(exp, got, path)]
    while stack and len(out) < limit:
        e, t, p = stack.pop()
        k = e[0]
        if k == "S":
            if t[0] != "S":
                out.append(f"{p}: block expected, text has {t[0]}")
                continue
            have = t[1]
            if len(e[1]) + len(e[2]) != len(have):
                out.append(f"{p}: {len(e[1]) + len(e[2])} entries stored, {len(have)} in text")
                continue
            for idx, ((wid, wn), (hk, hn)) in enumerate(zip(e[1], have)):
                if wid is None:
                    ok = hk is None
                    label = f"{p}[#{idx}]"
                else:
                    ok = hk is not None and hk[0] == "br" and hk[1] == str(wid)
                    label = f"{p}[{wid}]"
                if not ok:
                    out.append(f"{label}: slot differs (text has {hk!r})")
                    continue
                stack.append((wn, hn, label))
            textkeys = {}
            for hk, hn in have[len(e[1]):]:
                if hk is None or hk in textkeys:
                    out.append(f"{p}: unkeyed or repeated entry among the keys")
                    continue
                textkeys[hk] = hn
            for wk, wn in e[2]:
                if wk[0] == "k" and wk[1] is not None and _SJ_GUID.match(wk[1]):
                    hk, label = ("br", wk[1]), f"{p}[{wk[1]}]"
                elif wk[0] == "k":
                    hk, label = ("k", wk[1]), f"{p}.{wk[1]}"
                elif wk[0] in ("i", "g", "vk"):
                    hk, label = ("br", str(wk[1])), f"{p}[{wk[1]}]"
                else:
                    out.append(f"{p}: key cannot be written")
                    continue
                if hk not in textkeys:
                    out.append(f"{label}: key missing from text")
                    continue
                stack.append((wn, textkeys[hk], label))
        elif k == "s":
            if not ((t[0] == "str" and t[1] == e[1]) or
                    (t[0] == "w" and t[1] == e[1] and _SJ_GUID.match(t[1]))):
                out.append(f"{p}: string differs")
        elif k in ("i", "f"):
            if t[0] != "w" or not _sj_num_ok(t[1], e):
                out.append(f"{p}: number differs (text has {t!r})")
        elif k == "v":
            words = t[1] if t[0] == "V" else ([t[1]] if t[0] == "w" else None)
            okv = words is not None and len(words) == len(e[2])
            if e[1] == "q":
                okv = words is not None and len(words) == 5 and words[0] == "q" and all(
                    (_SJ_INT.match(w) or _SJ_FLOAT.match(w)) and _sj_fbits(w) == x
                    for w, x in zip(words[1:], e[2]))
            elif okv and e[1] == "f":
                okv = any(w == "-0" or not _SJ_INT.match(w) for w in words) and all(
                    (_SJ_INT.match(w) or _SJ_FLOAT.match(w)) and
                    _sj_fbits(w) == x
                    for w, x in zip(words, e[2]))
            elif okv:
                okv = all(_sj_num_ok(w, ("i", x)) for w, x in zip(words, e[2]))
            if not okv:
                out.append(f"{p}: vector differs")
        elif k == "l":
            if t != ("w", "l%d" % e[1]):
                out.append(f"{p}: 64-bit integer differs")
        elif k == "b":
            if t != ("w", "true" if e[1] else "false"):
                out.append(f"{p}: bool differs")
        elif k == "n":
            if t != ("w", "nil"):
                out.append(f"{p}: nil differs")
        elif k == "g":
            if t != ("w", e[1]):
                out.append(f"{p}: guid differs")
        else:
            out.append(f"{p}: not writable ({e[1]})")
    return out


def dw_validate(path, write=None):
    """Full verdict for one binary. Returns a dict; `perfect` is True only if all four stages
    pass. If `write` is given the SJSON is written there (even when not perfect)."""
    rep = {"file": str(path), "perfect": False, "stage": None, "issues": {}, "info": {},
           "mismatches": []}
    try:
        g = dw_load(path)
        d = dw_open(g)
    except DWError as e:
        rep["stage"] = "walk"; rep["issues"] = {"walk:" + e.cls: 1}
        return rep
    except Exception as e:
        rep["stage"] = "walk"; rep["issues"] = {"load:" + type(e).__name__: 1}
        return rep
    rep["info"].update({"stream_start": d["start"], "body_rule": d["rule"], "pad_tokens": d["pad"],
                        "solved_typecodes": {str(k): v for k, v in d["solved"].items()}})
    if d["solved"]:
        rep["issues"]["typecode_width_inferred"] = len(d["solved"])
    try:
        exp, issues, info = dw_expect(g, d)
    except RecursionError:
        rep["stage"] = "complete"; rep["issues"]["nesting_too_deep"] = 1
        return rep
    rep["info"].update(info)
    rep["issues"].update(issues)
    try:
        text, notes = dw_document(g, d)
    except Exception as e:
        rep["stage"] = "emit"; rep["issues"]["emit:" + type(e).__name__] = 1
        return rep
    if write:
        with open(write, "w", encoding="utf-8", errors="surrogateescape", newline="\n") as f:
            f.write(text)
    rep["info"]["sjson_bytes"] = len(text.encode("utf-8", "surrogateescape"))
    if rep["issues"]:
        rep["stage"] = "complete"
    try:
        tree = sjson_strict(text)
    except SJError as e:
        rep["stage"] = rep["stage"] or "syntax"
        rep["issues"]["syntax"] = 1
        rep["mismatches"] = [str(e)]
        return rep
    except RecursionError:
        rep["stage"] = rep["stage"] or "syntax"; rep["issues"]["nesting_too_deep"] = 1
        return rep
    if exp[0] == "S":
        mm = dw_compare(exp, tree)
        if mm:
            rep["stage"] = rep["stage"] or "faithful"
            rep["issues"]["text_differs_from_binary"] = len(mm)
            rep["mismatches"] = mm
    rep["perfect"] = not rep["issues"]
    return rep


def _sj_emit(node, ind, out):
    k = node[0]
    if k == "S":
        if not node[1]:
            out.append("{}")
            return
        pad = "\t" * ind
        out.append("{\n")
        for key, val in node[1]:
            out.append(pad)
            if key is not None:
                if key[0] == "br":
                    out.append("[" + key[1] + "]")
                else:
                    out.append(key[1] if _SJ_BARE_KEY.match(key[1]) else "[" + _dw_str(key[1]) + "]")
                out.append(" = ")
            _sj_emit(val, ind + 1, out)
            out.append(",\n")
        out.append("\t" * (ind - 1) + "}")
    elif k == "str":
        out.append(node[2] + _dw_str(node[1]))
    elif k == "V":
        out.append(" ".join(node[1]))
    else:
        out.append(node[1])


# ═══════════════════════════════════════════════════════════════════════════════════════════════
# COMPILER (r90) — SJSON text -> BV2 bytes, and the ROUND-TRIP GATE that measures it.
#
#   The target is  compile(doc(binary)) == binary,  byte for byte, for every file. Everything
#   the text does not state has to come from a WRITER LAW. Each law below is a HYPOTHESIS until
#   `rtsurvey` shows it holding on the corpus; the survey names every law that fails and how.
#
#     L1  one varint dialect everywhere (tag0 1B, tag1 2B, tag2 4B, tag3 0x03+u32), always the
#         narrowest form; signed quantities use the narrowest window that keeps the sign
#     L2  header = [nstr][nent][a][b][c]: a = odd typecodes, b = body tokens, c = (root<<2)|3
#     L3  entry = (byte_len << 1) | used-as-a-key;  every string NUL-terminated, "" included
#     L4  pool order = order of first use in the body
#     L5  entities in depth-first post-order, children in token order (bare, keys, values)
#     L6  sharing: identical entities stored once (tested as none / leaves only / all)
#     L7  `[n] =` entries are POSITIONAL (0-based) with one empty-slot marker per skipped slot
#     L8  number typing: `value` by its sibling valueType; otherwise a schema entry, else a
#         lexeme with '.'/'e' is a float and anything else an int.  (KNOWN INCOMPLETE: the
#         game prints whole floats as integers — rtsurvey reports this class separately and
#         harvests the per-key schema that closes it.)
#     L9  float 0 is the integer-zero token; typecodes are written even
# ═══════════════════════════════════════════════════════════════════════════════════════════════
class SJCompileError(ValueError):
    pass


ARRAY_FREE = 8       # r93: index n joins the positional part of length L iff n <= 8 or 3n <= 4L+2
                     # fewer than a third of the positional part's current length (242/242 blocks)


def _cw(u):
    """Every varint is written sign-safe: a value is given the narrowest form in which its top
    payload bit is clear (1B < 32, 2B < 8192, 4B < 2^29), whatever it means."""
    if u < 0x20:
        return bytes((u << 2,))
    if u < 0x2000:
        return struct.pack("<H", (u << 2) | 1)
    if u < 0x20000000:
        return struct.pack("<I", (u << 2) | 2)
    return b"\x03" + struct.pack("<I", u & 0xFFFFFFFF)


def _cw_len(u):
    """Pool-entry varints are the exception: plain narrowest unsigned form (1B < 64, 2B < 16384)."""
    if u < 0x40:
        return bytes((u << 2,))
    if u < 0x4000:
        return struct.pack("<H", (u << 2) | 1)
    if u < 0x40000000:
        return struct.pack("<I", (u << 2) | 2)
    return b"\x03" + struct.pack("<I", u & 0xFFFFFFFF)


def _cw_signed(x):
    """Narrowest varint whose sign-extended value is x (x is a signed 32-bit quantity)."""
    for bits in (6, 14, 30):
        if -(1 << (bits - 1)) <= x < (1 << (bits - 1)):
            u = x & ((1 << bits) - 1)
            if bits == 6:
                return bytes((u << 2,))
            if bits == 14:
                return struct.pack("<H", (u << 2) | 1)
            return struct.pack("<I", (u << 2) | 2)
    return b"\x03" + struct.pack("<I", x & 0xFFFFFFFF)


def _s32(u):
    u &= 0xFFFFFFFF
    return u - (1 << 32) if u >= (1 << 31) else u


def sj_compile(text, dedup="all", schema=None, types=None):
    """SJSON text -> (bytes, notes). `notes` counts everything the laws could not express."""
    from collections import Counter as _C
    tree = sjson_strict(text)
    notes = _C()
    ents = []                    # (typecode, [symbolic tokens])
    index = {}                   # dedup key -> entity index
    schema = schema or {}

    def add(tc, toks):
        key = (tc, tuple(toks))
        if dedup == "all" or (dedup == "leaf" and tc != 0):
            hit = index.get(key)
            if hit is not None:
                return ("ref", hit)
            index[key] = len(ents)
        ents.append([tc, toks])
        return ("ref", len(ents) - 1)

    def int_tok(i):
        v = i << 2
        if -(1 << 29) <= v < (1 << 29):
            return ("raw", _cw_signed(v))
        if -(1 << 31) <= v < (1 << 31):
            return ("raw", b"\x03" + struct.pack("<I", v & 0xFFFFFFFF))
        if -(1 << 31) <= i < (1 << 32):
            return add(2, [("raw", _cw_signed(_s32(i)))])
        notes["int_beyond_32_bits"] += 1
        return ("raw", _cw(0))

    def float_tok(word):
        bits = _sj_fbits(word)
        if bits & 0x7FFFFFFF == 0:
            return ("raw", _cw_signed(_s32(((bits >> 31) << 31) | 1)))
        q_lo = (bits & 0x7FFFFFFF) - 0x30000000
        if not (0 < q_lo < (1 << 29)):
            return add(8, [("raw", _cw_signed(_s32(bits)))])
        return ("raw", _cw_signed(_s32(((((bits >> 31) << 29) | q_lo) << 2) | 1)))

    tstack = [None]              # r128: field kinds of the enclosing block's type (compile --typed)

    def numtype(key, vtype, words):
        if any(w == "-0" or not _SJ_INT.match(w) for w in words):
            return "f"
        ts = tstack[-1]
        if ts is not None and key is not None:
            kd = ts.get(key)
            if kd:
                n = len(words)
                fk, ik = ("float", "int") if n == 1 else ("float%d" % n, "int%d" % n)
                if fk in kd and ik not in kd and not (n == 1 and "int64" in kd):
                    notes["whole number stored as float (game files only hold floats in this field)"] += 1
                    return "f"
        return "i"

    def guid_ent(word, as_key=False):
        amp = word.startswith("#&")
        hx = word[2:] if amp else word[1:]
        p = [int(hx[i:i + 8], 16) for i in range(0, 32, 8)]
        base = 24 if amp else 22
        toks = [("raw", _cw_signed(_s32(p[j]))) for j in (1, 0, 3, 2)]
        hit = index.get((base, tuple(toks))) if dedup != "none" else None
        if hit is None:
            hit = len(ents)
            ents.append([base, toks])
            index[(base, tuple(toks))] = hit
        if as_key:
            ents[hit][0] |= 1
        return ("ref", hit)

    def word(w, key, vtype):
        if w == "true":
            return ("raw", _cw((1 << 2) | 3))
        if w == "false":
            return ("raw", _cw((2 << 2) | 3))
        if w == "nil":
            return ("raw", _cw(3))
        if _SJ_INT.match(w) or _SJ_FLOAT.match(w):
            if numtype(key, vtype, [w]) == "f":
                return float_tok(w)
            return int_tok(int(w))
        if _SJ_LONG.match(w):
            n = int(w[1:])
            if -(1 << 31) <= n < (1 << 31):
                return add(6, [("raw", _cw_signed(n))])
            n &= 0xFFFFFFFFFFFFFFFF
            return add(4, [("raw", _cw_signed(_s32(n))), ("raw", _cw_signed(_s32(n >> 32)))])
        if _SJ_GUID.match(w):
            # r101: a lower-case guid is the same guid entity. Fields the game's text writes
            # lower-case are guid entities in every binary file (never a guid-shaped string).
            return guid_ent(w.upper())
        raise SJCompileError(f"cannot compile value word {w!r}")

    def vector(words, key, vtype):
        n = len(words)
        if n == 5 and words[0] == "q" and all(
                _SJ_INT.match(w) or _SJ_FLOAT.match(w) for w in words[1:]):
            return add(26, [("raw", _cw_signed(_s32(_sj_fbits(w)))) for w in words[1:]])
        if n not in (2, 3, 4) or not all(_SJ_INT.match(w) or _SJ_FLOAT.match(w) for w in words):
            raise SJCompileError(f"cannot compile value run {' '.join(words)[:60]!r}")
        if numtype(key, vtype, words) == "f":
            tc = {2: 18, 3: 14, 4: 10}[n]
            toks = [("raw", _cw_signed(_s32(_sj_fbits(w))))
                    for w in words]
        else:
            tc = {2: 20, 3: 16, 4: 12}[n]
            toks = [("raw", _cw_signed(int(w))) for w in words]
        return add(tc, toks)

    def value(node, key, vtype):
        k = node[0]
        if k == "S":
            if types is None:
                return block(node)
            ts = None
            for ek_, ev_ in node[1]:
                if ek_ == ("k", "type") and ev_[0] == "str":
                    t_ = types.get(ev_[1])
                    if t_ is not None and t_.get("n", 0) >= 3:
                        ts = t_["fields"]
                    break
            tstack.append(ts)
            try:
                return block(node)
            finally:
                tstack.pop()
        if k == "str":
            return ("str", sidx(node[1], False), 1 if node[2] == "F" else 0)
        if k == "V":
            return vector(node[1], key, vtype)
        return word(node[1], key, vtype)

    def block(node):
        entries = node[1]
        vtype = None
        for ek, ev in entries:
            if ek == ("k", "valueType") and ev[0] == "str":
                vtype = ev[1]
        bare, ikeys, named, numbered = [], [], [], []
        prev = -1
        for ek, ev in entries:
            if ek is None or (ek[0] == "br" and _SJ_INT.match(ek[1])):
                if named:
                    raise SJCompileError("numbered entry after a named one")
                n = prev + 1 if ek is None else _s32(int(ek[1]))
                numbered.append((n, ev))
                prev = n
            else:
                named.append((ek, ev))
        # r95: numbered entries are taken in ascending SIGNED order. Non-negative ones fill the
        # positional part while the array rule holds; the bare values are walked first, then
        # every integer key (negative ones included) with its value.
        numbered.sort(key=lambda t: t[0])
        L, split, slots = 0, False, []
        late = []
        for n, ev in numbered:
            if n >= 0 and not split and n >= L and (n <= ARRAY_FREE or 3 * n <= 4 * L + 2):
                slots.extend([None] * (n - L))
                slots.append(ev)
                L = n + 1
            else:
                if n >= 0:
                    split = True
                late.append((n, ev))
        for ev in slots:
            bare.append(("raw", _cw(3)) if ev is None else value(ev, None, None))
        for n, ev in late:
            kt = int_tok(n)
            if kt[0] == "ref":
                ents[kt[1]][0] |= 1
            ikeys.append((kt, value(ev, None, None)))
        # the writer WALKS keys in byte order (interning key, then value) and STORES them in
        # pool-index order
        def walk_key(e):
            ek = e[0]
            if ek is None:
                raise SJCompileError("unkeyed entry after a keyed one")
            if ek[0] == "k":
                return (2, 0, ek[1])
            if _SJ_INT.match(ek[1]):
                return (0, int(ek[1]), "")
            if _SJ_GUID.match(ek[1]):
                return (1, 0, ek[1].lstrip("#&").upper())
            ws = ek[1].split()
            if len(ws) in (2, 3, 4) and all(_SJ_INT.match(w) or _SJ_FLOAT.match(w) for w in ws):
                return (1, 1, tuple(float(w) for w in ws))     # r95: vector entity as a key
            raise SJCompileError(f"cannot compile key [{ek[1][:40]}]")
        pairs = []
        for ek, ev in sorted(named, key=walk_key):
            kind = walk_key((ek, ev))
            if kind[0] == 2:
                kt = ("str", sidx(kind[2], True), 0)
                rank = (1, kt[1])
            elif kind[0] == 0:
                kt = int_tok(kind[1])
                rank = (0, kind[1])
            elif kind[1] == 1:
                kt = vector(ek[1].split(), None, None)
                ents[kt[1]][0] |= 1
                rank = (0, kt[1])
            else:
                kt = guid_ent(ek[1].upper(), True)
                rank = (0, kt[1])
            pairs.append((rank, kt, value(ev, ek[1] if ek[0] == "k" else None, vtype)))
        # r95: ALL keys are stored in ascending order of their signed 32-bit token value
        def tokval(kt):
            if kt[0] == "str":
                return (kt[1] << 3) | 2
            if kt[0] == "ref":
                return ((kt[1] + 3) << 2) | 3
            raw = kt[1]
            t = raw[0] & 3
            if t == 0:
                return _dw_signed(raw[0] >> 2, 1)
            if t == 1:
                return _dw_signed(struct.unpack("<H", raw)[0] >> 2, 2)
            if t == 2:
                return _dw_signed(struct.unpack("<I", raw)[0] >> 2, 4)
            return _s32(struct.unpack("<I", raw[1:])[0])
        allk = [(tokval(kt), kt, v) for kt, v in ikeys] + [(tokval(t[1]), t[1], t[2]) for t in pairs]
        allk.sort(key=lambda t: t[0])
        return add(0, [("raw", _cw(len(bare))), ("raw", _cw(len(allk)))] + bare +
                   [t[1] for t in allk] + [t[2] for t in allk])

    pool, pidx = [], {}

    def sidx(s, iskey):
        i = pidx.get(s)
        if i is None:
            i = pidx[s] = len(pool)
            pool.append([s.encode("utf-8", "surrogateescape"), 0])
        if iskey:
            pool[i][1] = 1
        return i

    import sys as _s
    _lim = _s.getrecursionlimit()
    _s.setrecursionlimit(max(_lim, 200000))
    try:
        root = block(tree)
    finally:
        _s.setrecursionlimit(_lim)
    if root[1] != len(ents) - 1:
        notes["root_not_last"] += 1
    body = []
    ntok = 0
    for tc, toks in ents:
        for t in toks:
            ntok += 1
            if t[0] == "raw":
                body.append(t[1])
            elif t[0] == "ref":
                body.append(_cw(((t[1] + 3) << 2) | 3))
            else:
                body.append(_cw((t[1] << 3) | (t[2] << 2) | 2))
    out = bytearray(b"\xffBV2")
    out += _cw(4) + _cw_len(len(pool)) + _cw_len(len(ents))
    out += _cw_len(sum(1 for tc, _ in ents if tc & 1)) + _cw_len(ntok)
    out += _cw(((root[1] + 3) << 2) | 3)
    for b, f in pool:
        out += _cw_len((len(b) << 1) | f)
    for b, f in pool:
        out += b + b"\0"
    out += b"".join(body)
    out += b"".join(_cw(tc) for tc, _ in ents)
    return bytes(out), notes


def bv2_simple(data):
    """The container exactly as the laws say it is written (no variants). Raises ValueError
    if the file does not have that shape."""
    if data[:4] != b"\xffBV2":
        raise ValueError("magic")
    U, W, O, end, clean = dw_tokenize(data, 4, 6)
    if len(U) < 6:
        raise ValueError("header")
    ver, nstr, nent, a, b, c = U
    p = O[5] + W[5]
    EU, EW, EO, p2, clean = dw_tokenize(data, p, nstr)
    if len(EU) != nstr:
        raise ValueError("entries")
    p = p2
    pool = []
    for e in EU:
        L = e >> 1
        if p + L >= len(data) or data[p + L] != 0:
            raise ValueError("pool framing")
        pool.append(data[p:p + L]); p += L + 1
    TU, TW, TO, end, clean = dw_tokenize(data, p)
    if not clean or len(TU) < b + nent:
        raise ValueError("tail")
    return {"ver": ver, "nstr": nstr, "nent": nent, "a": a, "b": b, "c": c, "entries": EU,
            "pool": pool, "U": TU, "W": TW, "extra": len(TU) - b - nent,
            "header_bytes": bytes(data[4:O[5] + W[5]])}


def _rt_classify(orig, out):
    """Why two files differ, as a set of named classes."""
    from collections import Counter as _C
    c = _C()
    try:
        A = bv2_simple(orig)
    except (ValueError, IndexError, struct.error) as e:
        c["original_not_in_plain_container_shape:%s" % e] += 1
        return c
    B = bv2_simple(out)
    for f in ("ver", "nstr", "nent", "a", "b", "c"):
        if A[f] != B[f]:
            c["header_" + f] += 1
    if A["extra"]:
        c["tokens_after_trailer"] += 1
    if A["pool"] != B["pool"]:
        c["pool_order" if sorted(A["pool"]) == sorted(B["pool"]) else "pool_strings"] += 1
    elif A["entries"] != B["entries"]:
        c["key_flags"] += 1
    if A["nent"] != B["nent"]:
        c["entity_count_%s" % ("fewer" if B["nent"] < A["nent"] else "more")] += 1
        return c
    ca = A["U"][A["b"]:A["b"] + A["nent"]]
    cb = B["U"][B["b"]:B["b"] + B["nent"]]
    if ca != cb:
        if [x & ~1 for x in ca] == [x & ~1 for x in cb]:
            c["typecode_flag_bit"] += 1
        elif sorted(x & ~1 for x in ca) == sorted(x & ~1 for x in cb):
            c["entity_order"] += 1
        else:
            vec = {10: 12, 14: 16, 18: 20}
            if all(x & ~1 == y & ~1 or vec.get(x & ~1) == y or vec.get(y) == x & ~1
                   for x, y in zip(ca, cb)):
                c["number_type_vector"] += 1
            else:
                c["typecodes"] += 1
    if A["b"] != B["b"]:
        c["body_token_count"] += 1
        return c
    same_pool = A["pool"] == B["pool"]
    for i in range(A["b"]):
        ua, ub, wa, wb = A["U"][i], B["U"][i], A["W"][i], B["W"][i]
        if ua == ub and wa == wb:
            continue
        if ua == ub:
            c["tok_width_only"] += 1
        elif (ua & 3, ub & 3) in ((0, 1), (1, 0)):
            c["tok_number_type"] += 1
        elif ua & 3 == 2 and ub & 3 == 2:
            if same_pool and ua >> 3 == ub >> 3:
                c["tok_string_flag"] += 1
            else:
                c["tok_string_index"] += 1
        elif ua & 3 == 3 and ub & 3 == 3:
            c["tok_entity_ref"] += 1
        else:
            c["tok_other"] += 1
    if not c and orig != out:
        c["bytes_differ_unclassified"] += 1
    return c


def dw_roundtrip(path, schema=None, keep=None):
    """binary -> SJSON -> binary. Returns {'exact', 'dedup', 'classes', ...}."""
    rep = {"file": str(path), "exact": False, "dedup": None, "classes": {}, "notes": {}}
    orig = open(path, "rb").read()
    try:
        g = dw_load(path)
        d = dw_open(g)
        text, _n = dw_document(g, d)
    except DWError as e:
        rep["classes"] = {"walk:" + e.cls: 1}
        return rep
    except Exception as e:
        rep["classes"] = {"decode:" + type(e).__name__: 1}
        return rep
    if keep:
        with open(keep, "w", encoding="utf-8", errors="surrogateescape", newline="\n") as f:
            f.write(text)
    best = None
    for mode in ("all", "leaf", "none"):
        try:
            out, notes = sj_compile(text, dedup=mode, schema=schema)
        except (SJError, SJCompileError) as e:
            rep["classes"] = {"compile:" + str(e)[:60]: 1}
            return rep
        except RecursionError:
            rep["classes"] = {"compile:nesting": 1}
            return rep
        if out == orig:
            rep.update(exact=True, dedup=mode, notes=dict(notes))
            return rep
        cls = _rt_classify(orig, out)
        score = (sum(1 for k in cls if k.startswith("entity_count")), len(cls))
        if best is None or score < best[0]:
            best = (score, mode, cls, notes)
    rep.update(dedup=best[1], classes=dict(best[2]), notes=dict(best[3]))
    return rep



# =====================================================================================
# r100 — FORM SURVEY.  The same engine data exists as game-written TEXT (graphs, particles,
# layer containers) and as BV2.  Compare them two ways:
#   by field   for every field name, how the game WRITES it in text vs how BV2 STORES it
#   by object  blocks carrying `uid = #X` that exist in BOTH forms are compared value by value
# Objects are sampled by the last hex digit of the uid (same rule on both sides), so no
# shared state is needed between workers.
# =====================================================================================
def _form_f32(x):
    try:
        return struct.unpack("<I", struct.pack("<f", float(x)))[0]
    except (OverflowError, ValueError, struct.error):
        return None


def _form_text_value(node):
    """parse-tree node -> (class, comparable)"""
    k = node[0]
    if k == "S":
        ents = node[1]
        if not ents:
            return "empty", None
        return ("list" if all(e[0] is None for e in ents) else "block"), None
    if k == "str":
        return ("file" if node[2] == "F" else "string"), ("s", node[1])
    if k == "V":
        ws = node[1]
        if ws and ws[0] == "q":
            return "quat", ("v", tuple(_form_f32(w) for w in ws[1:]))
        whole = all(_SJ_INT.match(w) for w in ws)
        return ("vec%d_%s" % (len(ws), "whole" if whole else "frac")), \
            ("v", tuple(_form_f32(w) for w in ws))
    w = node[1]
    if w in ("true", "false"):
        return "bool", ("b", w == "true")
    if w == "nil":
        return "nil", None
    if _SJ_INT.match(w):
        return "int", ("n", _form_f32(w))
    if _SJ_FLOAT.match(w):
        return "float", ("n", _form_f32(w))
    if _SJ_LONG.match(w):
        return "int64", ("l", int(w[1:]))
    if _SJ_GUID.match(w):
        if w.upper() != w:
            return "guid_lowercase", ("g", w.lstrip("#&").upper())
        return ("ref" if w.startswith("#&") else "guid"), ("g", w.lstrip("#&"))
    return "other", None



# ---------------------------------------------------------------------------------------------
# r109  pairscan — are hash-like ids two 64-bit game hashes, and of what?
# ---------------------------------------------------------------------------------------------
_PS_CACHE = {}


def _ps_pair64(b):
    """the game's 64-bit hash (uid_rehash._hash8 generalised to any length): two interleaved
       32-bit LCG hashes over the even and the odd bytes."""
    r = _PS_CACHE.get(b)
    if r is not None:
        return r
    M = 0xFFFFFFFF
    le = lo = 0; par = 0
    for c in b:
        sc = (c - 256 if c >= 128 else c) & M
        if par: lo = (((sc ^ lo) * 0x343FD) + 0x269EC3) & M
        else: le = (((sc ^ le) * 0x343FD) + 0x269EC3) & M
        par ^= 1
    if len(_PS_CACHE) > 400000:
        _PS_CACHE.clear()
    r = _PS_CACHE[b] = (lo << 32) | le
    return r



# ---------------------------------------------------------------------------------------------
# r109  combscan — hash-like ids as uid_rehash._combine(a, b) of two other ids, corpus-wide
# ---------------------------------------------------------------------------------------------
def _cs_qswap(g):
    return g[7::-1] + g[:7:-1]


def id_combine(a_hex, b_hex):
    """The game's rule for a derived id: hash each input id, smaller input first."""
    def norm(h):
        h = h.strip().lstrip("#&")
        if len(h) != 32: raise ValueError("an id is 32 hex digits: %r" % h)
        return bytes.fromhex(h)
    a, b = sorted((norm(a_hex), norm(b_hex)))
    s = _ps_pair64(_cs_qswap(a)).to_bytes(8, "little") + _ps_pair64(_cs_qswap(b)).to_bytes(8, "little")
    return _cs_qswap(s).hex().upper()


def id_name_half(name, other_hex):
    """Id built from a name and an id, e.g. "Settings/" + owner id (layer groups)."""
    o = bytes.fromhex(other_hex.strip().lstrip("#&"))
    s = _ps_pair64(name.encode("utf-8")).to_bytes(8, "little") + _ps_pair64(_cs_qswap(o)).to_bytes(8, "little")
    return _cs_qswap(s).hex().upper()


def id_offset(id_hex, k=1):
    """the id baking gives a companion of an entity (its LastLod: k=1): the same id with k added
    to each 32-bit word of the second half."""
    g = bytes.fromhex(id_hex.strip().lstrip("#&"))
    a = (int.from_bytes(g[8:12], "big") + k) & 0xFFFFFFFF; b = (int.from_bytes(g[12:], "big") + k) & 0xFFFFFFFF
    return (g[:8] + a.to_bytes(4, "big") + b.to_bytes(4, "big")).hex().upper()


def id_new(n=1, user=None, when=None, start=1):
    """n fresh timestamped ids: user | unix time | count | random (the editor's layout)."""
    import secrets
    u = int(user, 16) if isinstance(user, str) else (user if user is not None else secrets.randbits(32))
    t = int(when if when is not None else time.time())
    return ["%08X%08X%08X%08X" % (u & 0xFFFFFFFF, t, (start + i) & 0x0FFFFFFF, secrets.randbits(32)) for i in range(n)]



# ---------------------------------------------------------------------------------------------
# r118  lint — check hand-written SJSON against what the game's own files store per field
# ---------------------------------------------------------------------------------------------
# field -> value kinds with counts, from semsurvey on the full corpus (614,157 files, r96).
_FIELD_SCHEMA_Z = "c-pjm+j84V&hEAI6n+3t70-v%uD{C1#Cww1V>`*3b>osH+U7(O^@~yx&(m)J-RKk96lG^$%&fKCK$B|r0S$ck5FD(l$M;Ebu$V0CMf=ho@xMIO%XcBQhN-7Dpyt@qDwL!C)=2am_P54^tqHZ}{f#L#dfqr2YRrcki=oDHXdK?x%XTwaPOE<`CyVN!-K^{7)BCWD%7ewUS*)7va<*({)zPA@{&!n};1T@GV>6#sYeRWk&kmm8|Hf+m9~AzdgL=7npGSFl^e}IxKi;QdRAxujVzqgBALem#G_Tvu`#8$eB0Zw+v#2PtBYsQyleQ1$uQGq$(c)q9qngdDpVb`xeLMY8ZH^Yx$*P^M>(%Dn|A80yp9AsmGK}*qj*jr1!YD4|G&*{mH<Qi#qD+$_I(lfD`TIDF!Y~mH$@?$}vII5a_i+&?<<Vn3uinRb5k=}Hv#gNv(fcIL<d2GqJj_uud0%8fAq3+0Sr~`ZVe~!@;m=|$<c|-dBuNe)R?}v=SvT{i^<?#Y^qL`n-@U08|HEH9jng75=&|sIX;Ov(e~~DN!@MX;ITB%>C-5og7bJ0(<Y6F&B?^)>FV(P=K~x4=BwicFvdqJh#~>`?I4{ei|J`DT34iWVyZ|VtX`IDna<r`H@3R8tK_CXCgfCR^XeXH(voM8*R1AGy#Q1q=!ly};(-3C~{6|rQS$Ht3;5Tolo4Q#(t|w3J?%{(ui~oiHoK6<+{?E^9x@p$`BWHVdu$WI?U_u`spPYQ2{664!f-fDr>wrF3^Y9<&LCDw3@$#2f^e<<Xn7YmS!@Ak7)PfBYc$J6hdGfPv)<;%H?~XtJD~Rqtf4sfFTTklweJE$VnCp@H365Cg5qp>{XU+0<HTku?o2;Lz&DYB_F&t3@QoPDw&A0I0FxEdOo9b$LP3ou3{D5W*eDI(g{Kd1`C)5z)S+sMpgT{aEURHV&i{r9a2?e+9rdqcLG?T+LOFe?sx}MBWn#BWm3O!mc`BW`8yn)0i?D{iMXr8u}T%El4f#lP=dV-Po*vzZjYO{gf^me;zEavm(*Xi+fd%T=|xjwyG&+z5tI3{|`?H=e0$bX2A>YunBi@lHfyj-rfoA&!NtesEIWQOk~dyU`F>!)Vcj{V9gfBW1t8~yAgj69zMg}+_hZXY)FW?ub~5vXQowK&9Xr;~X_M-rR_soe46-1jQ0=gA#(E8ZavKyCqF7w5~n<HbV_^Ww{DdOg`Z>-h+FjGhll#-6jb4E&VM$;mglys|Xutgq$txmlmgtL5yjUQ{>D243Po?$&7rzk_}dY@*4C)6(8H?5<%`ShjQBdmNQ{A$osh&&{&>Vj3NAw&b3!dem<>ll7+OHzy_k=A?M#Z&qD*e{){uqW2=&zwalWUr7+l`Q_W8;Gd@r%&6r|4Ud0Wz(46U;QcJq1~WBYs!m`_^q9OT_o-Sw!F;7x%(60+@0gd_xX)5AKEuE0GpR_#r--A0eG#;-D{-2^wg^X>_zg)J6l0%y4NLHV&i|qW(?!jv;itmWJ~hpc?Me?1%$YnK`_$Wcvk_yJM%pF~!9X0?@QxPSn*LLC@zP$vYn!`7R0R8~ljSZf&m?xvCy@F!S)0o&&eCvjM+TJ%8c6b3%V4sOID1*^1bc<&d~4?0MRf{W930`&%8BA22oLP9(4+L%p7Q_RQ~vLr@~6VWo>y!2k>dg{nmtz;rDPjqew%{jg>@t4N7*;53Ev&;cd=T;M{<_@rvAsIULUUEMBlbjgx=r&>~q*&7L)al4V*xrwpz_!uGbCDq`T_(X1lKLn$K1HERMK55BTsw(RDMKKI6m%>rd`GWgbgwKGBlv>hKyya*OYMD8|1%JYP;8=GBa6*nzXS*6Yd3Z3A1dc{0M=%OkICC)@evrhc4PKC`TCtIhuB3ToL)B}(_)<&V1WL93gVXPBkN-E}~1JF6R-9&A}#gO9DBrLA#RZ7RCX+)S2F>JW_JHY#2mu6@hR(eA0W-85hat>%+ywEzuqRtfXUKa+(L8Be2Rw`;kv?3RT&Q+=zZcfX+j?^XTuELLF}1*5(s_ONbNCp9hm)91-@S<QJRlqH&^>;xEAl~X$oyE7XE$@G9<G<vvht2ulwAz7x~+Y*Ybs!Ey9{?2|j_3U&@*NEF1AAdf3s>WK~C!bI1W>H=Jtk&y#R{af@*xf{3M<QkWzdM;se_S_hbv&=1mN+r49v@*!^QaUa&)mu6>8|;<o!s9XUw*l`KfS*D6nL(aCzDnhMaD*qgAdlZxH8fmtL1B8`8r#le(why0)7p=tnshJ#`Zvb;XH|jg9F?JhVKN0mY4s$ZRRj&H}#W!@P=VjdWHg))Q^W|vYuUoS7P#@AA^1&Ve1r`eibygFQs4LeOi{WaLa_j?(>0kueKYd41OD-oQzaPn^$U=Q7*q!<U9U-#+B-dr-{dI6>_l0!|%l>jk7eA7XH$G)ZnY1FMrnS2InzY_As;86-{QjXwp|sE$o?ohO#5k^<++GxM!~FmG87VnQtpGInIA?s%5KfFR<1#N4A;0T*K`|`CLM`Gg!;~9Prg?s{k9$CYy<ze_;}Zsr2#<9!98lxtvwM#VYN2oOxuXQNlNjaYxV5jz^0fQx8cVNcW>>xtS{ZgXCkx-P=GEl%uX7)CvBVm``L7i9wD-xtD}d?0*4qzOhb`gwjO}j?I1VnAn|Mb>N@%KeD~9moypVlZst4p#5HNp3wl+SK{tn^90t>w+YN<xuUEsz1eJ<#kY&U&Z^bs`C@`zRB@yy>}!dlRPTe$FKzin&YW9UlOOQ0R`M~qed#$`tYCrEQ*aRBb!kN_3zX{VkA3}aq{O%Cvg18|cd~^;mruhiL?eEnvu!;WCWTzwk>2)Ck3X{|e;_^0@Tc>e<Nm+i-orodZ_Y2yZ_dA*p2L5_5?oL2!GBBgduqk6(n?;XmA*<VdzDuHDy`yGTIFlB!r)a};j6S>H8;Xn&5iI?b0d1y$Vaal`S?{MABXqxtA;Ut)iB0`!+8HQ>S=&(zFnSwzmFiQ7^U~^a}aWOAW_}J#r{6<PoS=P^fvYQZR*L})YI|mmtXEZTQ1&S;`<A@lia~Ya)Jj}?^WjXe%-K3&_1zFC-dnR56zi4e8I2u1FVh>ST)^KRJ<{pI}tixeU`Qmh1J$RHyg0>-8UD_qP4#<qQ<DdF{8%3zws0Nt>eP){*K$ti+0oCuaWNaT|ep`U2}4n?FZkhhOE<Y|KaBR{EJU7f(dfg|7-9NJo)tX+^3oZKE34r-{+q`U48dyW<Jd@_O_&fr?)Wkw&dQH!rM~%TB5+$0<pSH;F(OKF&b)&hZ>Wi#&oDL8*0pl8jGREa-cB`h8l-PC>$E0aA<_Wp%Ds)MkpK_p|EF!!230W4U3K6Adiv*bB%5$D{#VkZnV%`JvHkWZNew{kZBAKx*DA;I{uR;j0x)Z9Y~iR!y&*T=QqX0V?cbQ;5lAK(XC%Ex6PKlNkNo_d-+Mt-joyj?Oo~nbsiSQAG<%BkGNW1Oy+I%C*JmIdAHuawI}_PBfxaATRbllpRdZ}uyx!}-2LZC`y-4BdB4rlG52_>dQ&YXs})`oh4%_WL_Tk^QfZs*dRld-V;p4cI*!~kkF{HT*#iMoa^JM?Y3*GD4|-Wn`68L@d_hpT)e6=M=_&w7XZct^sRLj!g}=dty;}3@;~TEv^OH2SNM}@-qJv0p6WmNbvTKM*og$)vK6?@;g;!L#(>_n+ZV)4oL5yOCxBafx?ta-}1^_XHQSeXE+k_DNgw9^-s0>TjKd+=9LI7}{wgo@nHDE~A5PkU}x=)hKt3^&n^`ju3&+#(yd~{z~I4MVsn(_z6MOlQ}ufXl?&SzHBAKx*kME)7+S&7qfc-w}b=h}ct;=#V20?KH1xqxG%H64n86zmQdgdCQiYSZzU1@6~y9kTCEK>-7#YMO%^cEHS>*N=}MFhq(FF7o0hM+y-sZTh1Hj0m9NmO|VclcUy~>IoKpFtRTp9quI^?Ilgy$~cAFYF01Cj{`)-SJmA!tbk_-f{TO88jS`&F{n&Bu}OglNgaCue1^DpDvKX&R(DcJnP`MeJR}3rXxRHIgsMn80DRU5)=V`;&Z>v)lV1+PXXqN$8xa5o)bc5YmycE#feDJRy{>}~)kGpC{lV_;o3Aft67W_ABObKAY;QMWfr-}}q1Dnv6v1k_L!m!cVdXkP0K?nhzb&5#Ohjux@}d#t>}-XSJXYN<)#jL`{ciZ9#m^1Ak)g?t9y^-SnH_}+#vBBx!ifVi!W&$&JlDgKCVI~Ka=TEdk+Mt&(L!smsB5|N8UG@E;?y6mQ;0cjUQV~`pOsuViFRtB3=9XlFJNFUAbiF#e+d$~-K-7VSd=re4d#X#)n+Y)Ww<m(oFhK~qO6;L;V*{C^(2Sg2+!(;OL(|GkQ+AP?!|$d&N^Kznx&lS47Pu-<G;|p0&)E8KMDTusb19V)(>M#4o*9;*Jt8TO2V|Kl>?JeFdUiS*(%j6v`di{$-vpwfKdm#&CD1)p5ridNq6W-9)6+1YtReE{IOEPE)Okb%JkTLp&d~Ljv!{5bCN>n|EarX;Szr}{v3!(;V5t@EXg<)5AgOhe!~McaCEiO_8?Pd)znKP@|%}$?Hq%$@U_l=Li|f$$o}|as^6a^U`s)QvmoyK*dV%bO!KtwBqWsEzIz=hUE>d999<0X;#eeRggZ_It&FpXkX}8@OiMAsMm;J@vRph0;Jw+{hqc;*-sy`FYJgwBE1<;vCP5lXDC=;LPijlZl7wSHeo83ao`f47QU`mg`6c%%*Ok$%Ud~`PfZs(<sWe6G`%ri4-jLzP-DB<vT|nO~R3A~1bZ<mLN@LW0GH?U^1t6GK-JF^wxWT8e@8O=$8+SK><P^5#^`W^p#*r~opb=3*lZSc^N7!zxG-=$@7Pz0@cD=?u8UZrmramt0eEI@^I0tAz)5_Tpl?WH6xfGCDu#fKqd(&NIm?<SDRuCmSdRk7$00{UAwdup~jmgU#Vj_6?C77w4>_J${mx{A&&^S@!_3mu4fLVaHMJG!rA2xx7=Eqte{{C-B=N3Dff)dUak-Gt@VJRn*!KRWVY$3!!n#Ur?0f2`&WFE?VA^3vf5#v$fuwXkc$^fW!B(a_$W-ZF3w=4~^Ql!H%EGvF5HU*eTnMiO$*VpS#2mEFKtX@p?J#JHg=Y%WqJG#MW8x^*rG2SrJx~>1KK&28*7L8U$lTSk}#y^x6`(AHKdm=xo$Oh3YQu<7qR@ZAtn8PiAep|vIV<|<K*i|EJUvqe)G&RPTWZ?r4eoLa#qMmke!Ook<M~{Gj&d|z%StsUZ=o@ZZ^?S3P&+udY_3s0kOKF~|q|?N>Zh?F?*&N<fxEZt8zlevC;iv@2LcWg(6t~>(Lyd?9F?glmKtr5`g)jaddj1}H{vP-Iy`8LnEd?I*67DQ;^?k0Em#yWAPYMgSd8FS?`DQtMSf-if2(`Vl0$OdMt>vb)H@sSO1^*A2d4A7bXSYIj9}4%$*l#6&!{IIcs8L~L)}akjUI61T>o`eS?xvb<@wzSHRISpne3L9KUqs~RMy1ZrNq4`I(A5a~!AIPJHBqT+kSn>CFhX9yVez`OL3~TND6iF+tSd+vYpcWXAD+ZoEfV=fTAad^Eeo5`w|c$VPUiK04ZOVV*ad|tnldl@F69o$U+nH+;L6N*57Jm_zL>6FI7I!ik<N00qZ3y^JtqV&;?^z4LB=pZbPox~fx4{93wtc=ilXp^bIfILe0tH#@grV_WPT^--}zF6S?Q#DY}TB$=QS*(u<1cDT^uUIbla}rryFT@eV27dnvF5T#10M|(K}chbW{r;RPGL-K2fa$RkgQhdhzA*w$fPCfbZWH6#lHK+Aq!K3nVJs%2B>+Fa`$Lcy)!B=U4GMQ1#h*@=KU399GBzZ-P4tn>U1ES-gBKpS-Som8HV|yg#x_yg;r%Jw1e=`)UHI6ud1bJ94sIy+d-5iR+L|>*}T(_I7c(e4Nvlk{JeklYuQG7y#qA+S*3RG${lwB3}pRkl!IZJQKY1^We%|M<$3SBeLJlXSHjD8736AHfwF<noW<7#M!{U?lksbv02bUG=*6{EUng7Ixb-q^qkbTDCpmW=qb-|cUHg{=hQe~)O3-iedn)^>(*-i_i*#y-sT<t;qyg9A5_GDV@zey-ySy+n7S^yMA&PG7n62#2r*6!xXMU&m<&&5q4{CnJWL?yz9ISvMI4aE`cp|sg!E6?TY|>Nz(h5T$S6+I@%L%g_3i)X%c*da9P%D}s1P#phdU{dN`n<_#}M!T;8+l|J?~PRyc1rBFYMimqr`HGpUZR~kt+{5am;oTjY^h02Pn<vMdg0N<xshS<whzcW-xyBV=a%~5*)b@f~MI5r%S-A6i*k_SieyIn~Wty{8BWp`i@=*oZXX&euD@io~rUA9_TDxlmlczvtXkm;^cweq~4A=1frWpM%d6o^5~pC!$FD>vf~Ggmu@I#E0oN2fs*rPI}=vv?bdzsH1<CM^*}@NN4SciUlHDa*8Z&xVfk9N6h;599xv)@K7+iZwIIciyd2)XO)YC3g;6?6>Ed>y(mBSeH1KNDl#<~{XNWt};9Oc(Bc1|B_O*1q06^fUcS4zhpXx{0iWb#w$s0_b5m(g#DKh7F_I0;iKWyifO28eG{SMB$)24cStfvHd=v6rXy=q#B(~0>m_<i~(FiQ%VNL`J+!)hyh0>6q<^3SY`<_WTn+6J8JtC#*!0}-65(oro?Y5gMh)a=SI8bmlWzd%TxvDkv+YUnLLlE)vwJ@_**oOe=BTJMv9`sqxp+vAOR2AlcvS>e#LzBF~K!>;0NbD!~>e$4VI`7TaN9(_*DD*X>|Rc|L7J9FFrtlQ@aoKp6)B4^@!fZvNZN!+o`kLGrZd<x5%8rmH~l$S;$XabmA=`9AC&2e+*|K-y8@f6URFwajI?vl5EyML5BitZ@KyPkAc`xdbw`Voe1j>BiaS204veW7H8&Zu|#T+bl$p>juRm;4^@BQ-|7P2ZF)cZs|2QtVRDuaf#iKZ75)24jdR&${o7TQW@bGxNj`yYmEnmCgE74Z+i9aUn5S^5KzxLbmu7*&Tj%b-|mnvwQ&qv}}H9wl3%KpYWjN(L5u|b+M8GKc3ijho50L+vuIi>F;yXES-JZRfo)7oO{X?@>pB|%NSnU{-dj_YR{KA*h95DkH_eG7P31@dR5#f4k`66&TP~xde-TPr|H#^3<&qF)MBUnn7(%{J&^2Od(qIiNDZ=}%_A)9@0=En`viA!Gh+u_0BnQ7?G#ecr}e59;0foFP<Y?^db_IUNMqT1aEsP@+249|_u=yP$BWGD?tLi|*)9h~z$g%Bx@j7?dnP<b++%3roBg@p8274E$QR#Kw_tNHmr>j!)qQH%Bc<*I^LmUJKycgsDP>93OTW2q3d%^(ZZY2t!;~8LNRjWqh0x0MW%uvhbsxcttLDn_TSp*AzPxDXwH72H3bd#Ys<NH}W@o#pJa#vU+PB|$s9*O$$p@tYsU*m8*dX`Gegi))1kNhHD5$-pU(D<@EImTzHQm>dWB9sL1ERX*TOfqY<Z1V%-&Mf-W&g>mB)5z0eA^lujHgE_SMNL_Sp$-DE4mf!ehGO|Yi6Bo%+vR$=GQUc1%^CJEGkYMb3Y1GpD0)!n{DficChnpq+Z`P>}cRnxR*qaEMw1wPg`@#B!fr_N(SRtI>LUKBP-b}I4&~aW`a~5;?%|d+UQL;z4nlmmIV8E!(p$egfJ)*w}km00al&=p3b*3!Z?8^Ze_sW<X#vQZXi&qT*CKhYcPOO_jdBLQXkV2o3X3d;GZc1`7>fGen%RZyL9zy2_dTInq6;6YITYt^A`{TE-oP5<p;>^wG6|-&=~YlVc@7?kN8{gujjw(jp-TI7_H31&`Wk=^|?Z5F&_vfW?Zz-4mCkndq|<rk)b)Mf7cvu7EQZ)uGTs(4oF%ZP?Ul|!&&1shQCdkGZj4E9;~mkfmkXMPpWko7Wn{~DJZNb$i1_RKUoPzqa+ayf;49WdI3COrIWTpQou(I*v^k&l*%9WYL2$^m+BA(ODzjAYmh~D;J3e29Tgz0F9(tqhhYj<hl-q4f>+Q2@V&{!)px*R{H!MP!yA)#b7xEojtl70=99BRSr-%B1PH!>0Ux>HzIK$2-iYV;PxJ>@7y*>{L+_{h`!jEd0RRC?kYtX18K5o^FH$8-C}-hG8Zy^{!v|PIaXBK4*6m{jui#DhWC4{R5yt^@2wGy`GJiG_@C;tR-u$}@FpD?UWI?3<5T=AReJHrC#^Q?nJsd^?)7$=muHrw}RkD9q?FJC*EwX(wL$cTwuw;jVg$`^G_3vs1?l|C~oU3c$P6{&8BKroKO#VJfy<u?9>kidU-}gqE#9K~l=$Pn(HIR4LuOvSerG5jTU+=iaF$y9;&d!iSv{6O%pW<LdLLIO1dA<5F`T0@Z-H8@o;zYUu#i;*+deKnP0@A|GTe(7aWR_esknaHhC-8dGcvr|=YW1R$s1=+#_|(nVse?KKtlJs3LdM`@A5h8}$6izuJ%FIc<RyR&dm-=ZPzxjTO&(N(U;PcbVVG51ptxZJ!7_Qm3&}?~PB+hc%p<9H1MErwJi-iUjf+z-|MyTBW=A*R8UA!}0SJIKC3sCYgH%T({|cU5(!1H?IotW1lI{)YW(1a*tdJ8$9<0)b%Mai+#Ctc%g|UL~$d-E9({c?sC53rbGx5Xi-TkVXObre#t^y$yzh2sQQxqzC{O)1}$SxS@wLYufVSErbBYh2x?Zk+8nCyIp_Q66U^}Kr(NW&v0b9D;=tJl9tOJU}sk$WxQ1`TQhDM<ir_R3mmO2&vON#x9ubHZHQTHvdZ#c4WNr9`tfS4~HT!YIz^<Z|3gDHBEqMH8~25g`TGdytSp)=WWz;t`Ls0|Cg@^-_|ZJvpfHPH_m9Yt0+L&N>pT1V{8|asrAsBLZEo&g1WUblG6S5nj#3-tqqZ;^ovB9w5Ph+@Aw;Mp=6J(M{dkDUc&*8WB(rv8cpe>R<q4dV{Jgw5PghHv5#%s_A?pW?gG`VE&yiR8ZQi?C-_Y)JRCkeM&tFmyg}CMnTOWJXY@<a(VTAV=pyxd`2r?KEC2<myctf1v}z;W2&j!1aBr$g1Ml5%HZLc%<!geenTVE4Xl#D^DS-xRSY#QP#U$4g)0)k<T~>;8l@?-kT}Pmjp0$cpC%8mQua~-jJX8!j+2-FiM0L|2&<iCFKsouM{3a@&69kbo*YAi9&41^*UP;%zQIO3Lf+b3bQhzB(9~uB*O(!}J#5yyClBvwx4{1cXwxbGMmXgNdfH0lH>AlH<1{T3Y!5yDZ-e0I723D-;MY9gE}7ENt8WRjuDSA5wM}Kc5k|qN*+L+R`eAD%&V}6?MfPQx;T0eOL6gd=RFlO0Z2j*#sBTq|ErtMKa-@p(7&aIl=!YUPQCSP!0;JB%p_0(i-c9o&Xb6DS^Rupgagm22jmF&csRQNjmDFoYyU(Qi&hJ2!sR2Wf`4KYvIN41E|BlKJ+0!--<Gp=Q)Qx5nvjYdB%9!be$P=h~DoNzgkNrA-!N<#gQkj7>u^;6gu=hv!j!)aAhjjAeq*eSqS4*T>lX-K_-4f&^6NuQy-ptJb9exJb0@}nle;8OEj-UrXRUpyg3xo`;6uL4DN<hv{J=6F`={YLUMXbpo;HErt?~a+THZlr-0*Ckwnt3W0C-)0qE$1)JoipM)=fE?*;c*MASjMoK=AR3T_%-3uukzjc7~(M80M5KWQX0nU3%RsvNmwTGh+f^R0MjWN7C{Mu+q%fuP}x&M*HP>R{FVZn(w_tb&a9{E_;=mPopM}-B&b5F(?9-HmK%0T31U}ERf|UWxw1GN`Bv2_k{+Vd21E4pc4?pq8Hz#57pkplswPp!s^Ks#0ID*fmF$6Uw2>q}2(xrY4_H+8n7kN3w@Oa<YNnIbUOSTjkojM94$a+s*r<^Cu$~a;<(ZLvBV3BXK<z6x6ec!heNP|7{BZftZlb+EiH`j&Jyq<u){@K)He0UlPlV5MyOxfSK~f&m83ei-1GK-cMRd8Brn)}tqXw0}4+UQ3kYPY#3rKd@IHY;Gm}uUBFiuCPKozidY+@-X{0$J}L*eWg8ScD<khxWM=d;PS8+wY?pcZ=-ErqzymD&0gt^6~{{0;{TZEJbcl-_UMJS`z~DX<mFB4G&GNJ<>d!z6k`%Ay&>4L;Tqq@w^~_S=(itI!(^*>Hd!isl4853uK~4W5@M$a1GsZ7m6B#+&0qvPaD(r(;^L?{g`Oof;iN^>~SY$p(4JE|*SqtO$90L{ZB$8`dQ7O&1*l_Fvk^L(&hGxm?0AUvK{6bKEZ7C0qYJ*!uTiD_o}y25*aTIvFFZxU|E-lCK3NAo8%>{;D_AXB7<_d*)*wHD<Fc80shj-!Y%uRt5slzJN^$+td?q4?J%lA5|G}Ag&ldXIw5NMS}`(jw>6-dI}JuPD2IPddGowoPX-_6*z0ikiqL9<cWfLpmG{K(qCH<Mi~@R^(O}c{D$o1mEoK4cS*E)pWusgDYG0Hm}R^<&ZEwcA4BuYsVQJ*N#5g~0X;({+FvE!UnSW`WxWM6=RqgP`ruTTND64iU<DIcFd`au*&ZH)8L27)#yfBdAg?_(%csLlbJ%g|T*5*BT(^Qu!jpjx{V>POgnr>jqX5+Uxh{4hEI{>QUG>odq}_MJJxLW1-feTB0&GqT*p7`~Gv<{L@&S_`H<3fh(xb?B@@%I%FmbP&UmLDE8V6DLw+PhOUcct{M?IgzAXU|PrQ;bgXfS*f=n3NCGqHtWwn|}z5(;~jr9kx!(p_nEMC2v8xNPaVcnsTOvj!Z!+|WxPCEB+DqSe)3f2yN@|EZ4teq%@Qsj;51Tv;#+*vZvJ4}&<6bOH9Od3vHb-=$5yY)`BC{P@>ICEvZt0BeaG-sVa($cUgF*oxs+4Ea_tEeU%?#%K@MGs!{(VMFBR43-vGYVNp8Xp35FW%F{1M>6c&0If6FFxg>&X;>R$7KWv7Pw!I`*)robZyJ8iNOMH1&Yc&1Z3pHnkL`oGL!_lUvcCFd%TRTJf|oZVa&MaXf=QJ529C@y;$xH#A4$4%*?zeG%1KHsvx^i-Fp8DkSOPLc0R0I>hGxK0li4y?A*pr-H_EFeadcBb4^A>nfKs$OgVBeECb3aRwamwPURtmJZFCRv0)W0-=0cY*>+=p@w*RcEmEd&1;s87;io*8|DbZ1W>O9ML973O7V81v+=9^tM7CGT*m_I2mymbX55!`shUi_x5_;bBpa~E+;Y@n~}Lf6w3uagF5V2GvEMIlS}hZRF7jih<%At$;7q6@*E#%#F053LD6MLx>V_I*YEKmN{16oox9GU|bMA`^ERM`d2_Kc3eUs>kz3PBLlrQOO$hv)fw$U*npeb0%b-X5F8Kz~U>N0XeXnA!6`Nvk*JL(2UO2(*dDNq}pCho-p+ly*8Mrf(F?_hfMsjSWCHC?WqgtD+suzDhi60wRf6uwD(OP9_{D#8%Gk3QQJO_iZTg@w<cMsgnwZPm8^-lNfTOu40$<)ALZnQcIEFzE_j-Z+?e6=cnahtP(d5_cNxD=%Xp+VVFj4RW=vHI&;jFeHBrkvi(VHZ!k#d1OUEx&Z5!*Hq&bRq!3oqZ8es{DIsF<Vgf!t$LCaFDZT4Ap={TL5H*eclL{}Q3DVBy!^UqQk7$$6->0)^6<Es@QYY3gA9d!X=QTJUj<i(O?lKWYY05F@=bg+#StMDI+t!wb|twn+-sGM_V@95_k9kf;t;J}KL{eQCT@M?+Kh;jjEd6e#XF~0lN+`_Rp^WYOMTX6d!`}2B%_Z^xqZ?;#UOW_96n1{49?ToKhMXaIS9VE%q2QdCW@M2{Bf2tn&2uOzaToS+08|Y4Xi9k@)Gu9OQUcqHTI<9waIh$(1*zJ;QI)*kr22EkZa3AXe2WEKouc3F{>hOg!hOBxbNgfEq{fKfcdn7S@x;o={yJ>>LpS9E6YaJ?LOTj83P<lIDQcCCR<>9GFi5ln2V#NzdZ6w(w?V&U1jP>}6D_2*D;+~u{-QN$H$b(NJD0V$pC3oT^A9S(p2d*&EyN6#xWc(;GNJP}$dL5(^VX?Tk2V@s8>b`Uz)NcL>q#sKw8lD>ufqO-u2-C*Jx`oocbRI(;h;^-KTho1Grqo&Znl}i8R|jf^e)vZH=#BdE8}*Yn>Zfni&)%q?zfr$<qkj2D{d-~rQJfENTLN#KOwk(`L-fYQ5WV&N-?$i}H!g<gjf)|A<6?;3xEP{0E{5ohiy?l^4j#X8(#CI`wDJ9My`bw2W;L<@^tCJajWh6#6Y!1m?~T*%jkE8Klh4ew48gsSvBMNvo2^CQ-woueo~p^CjQi_KSUXCZ;brIo;zFu!!C7DF4wAz3;e&1g1!_dFywio>dIx!QpZfZGMQXEf=(3}#|4K#deOB>;km?l4aaOJW9&G*F*V<dTz;t~}2c;k%&^Zsfq7{`OH|oZhHloX65J73o#?$ptd#fm+7$GnC#*xYFVmnxYVsiK*F4^8C`3EV`5Md4OE{lsl!&&u-fDbkjGL7;-0Tq|=(%}nf^HfhMmxgHziXsxU1<ByGAFDnb9&0M6!Qxjae7y0(kVOTF+s(_|NUU))mO*HxoO*n1iHFLfpoSee%<0-YD9<j>R%hSDk(@iD91TEa_x7BG&&OZx%`#G4q80E(^>joj&Cj2Yjl8SjB9ZSt{|ge>4?R`0L}N767!NfjLyhTBW9Dm&!{G3Iv;8&k3Piy_z&fbse>V&5mgteXC#m}rATRxKe@*4xcgbE<^?#blq0sS)$Lalt1~zo8Q1LP(^?xU@(C0phJd6*oehjon0kt1uSvCT6)qdGHfR_i}g>a{Y_k$K8NI=ONNZ`1qN6JA7_f?4YRTzAwPq3qpd>{Od+w}qwfcKw2-tLk=NdqyeYI!(B9HvOLTO{_0oCZa3e|&rXulr-Dh#K4j_HNV6n&mz2BY?xb{|;p>As@Bb1aN(o6%*`=KYMkO{)tY?KhOz$zCX}ODE<-uiM|rqN!Zg%7^q&NEC43uAHVM@Z2N<B?}OrgYQ90Vhc1l7wEyi1;#Ym}W@REMV=Sd2%D$3Z>+@s@1rv$YWRLVqnMtAzHmJ|dDbZyzKI22!UpL?|-M2op&@>IKEbNa!7$#fSQe!-S48gHNWlD>@wJgkoy)h#S#U~kjN+T}XCx<8c7e#+p>gsDOfQ<ww1?xqX;8fT^mI6P#c3k&0BUnJ$%}mP^`7Bb}!O#MwKs|pe(U+zd>de^R0#7gMK935qgU;!eu6d&Rhy=lhiTDIbGMG6C+GmhwuE~tdY;<hoyg#`y8@B{(H47FNsw$r~d5v}Q`y4b$;jEUWhzD#n5QkXj)dRf1RMFV))It2%o)lH2g}qz3!uk}N{QksAolppM1Z)pg_`StP+4<Ve&y=q)q#>C;clLZ!Et;QD`oSotU1q769AO&lm>lFya%#WZ(Q**dl^IhmZd#g?s9tPa%}Nx-9iYSK3aH@LUsXxBFv=A@M4;KMK3ABEN&&^1`~iQ%9Zp}Kttzz$VGw2Dj%UqEVS!BUD-^MAfN*6l%U8lOv9s%mayz)sk!%jfEl#k$8z%}05F_XP**&yKk2A7zBYFbFl1xnIo?eg!3C}x@q8%wHirZKm=fn}*JO6|n(!Gceo8+N7<UA_%a{oQBUP`1pE0*>gg_>6b8yU3jwUO1!y*9FXxz}c(#m8<2^%C&KlZEvY;c}}u2g7h2*qF~O=ABe?yI$%go~T~)14E!j?mSqUkF`EV%MnRN0%VHL7+v2!Q2E~U>rlYT3S|GEA!LxI!O7>TBaKoJ-rYVy8d^P7zKld2=79%BLYn4Q5s!p5qn=6Ur<k`PiErRhxX?B7A<yHn&oZfo@!*qtXgct$x%P;_2ABuYYd1jbOEWKautn6aQqg;xm2)YK9oG`QD<%tbQ2{2Ykw#9j8;$~?a)cBDM0SJpjU8Ij&SaJDLIk4|jPPnnzm9enc2^}PzacProE~4Bn{=Fzi)oxC59+VZ`?lsLAPK`GBWZ3tLhQ)B<k*)athx=US*z#C9h}+<#n<_kB*!E~Usp3Ud;b84@C$-%Zz^B_75T0b1?MTF{skB{D4;DYcS<T{>t4IrQA*=E_qje{@-ZFQY_q)Sr{V0!f(80M_{RPq!xsn1;2_Y`qrd(r=>WWL)-1qQbU?0ok?*4vF_Jke{A%ok#`m;oTZiA#`d$eBi{xs|Jw<iCz{^2Gz$lB^lGS890}9)PavWSPSHPZmz=WY5aWr6I+A;GrmRo4wPHX@jgAIN4NVwf41p}zhSj}~TIA)F%q+*knSRuDt;!4qIU?GorVuP^~1!U%EVG(*SNzV2%4Bu8A15OvZk>*Fq3=*!Mmgl5BW*F*Z>nTagqBauik9?1q61xSYw8$db2G(tm<40aC#i^$0c;w&7Zj~%bNul`WLSvAZL?nN;o*66Iy6{}BB$2Om0C^5I&XE!J0$JLFZi1`zLoMFY7tkaLWfl)g(P_F{LJW;pZo4r_H$==6uAgE`=iy+K4vRc6>xP*5d8BZ)c{*Hs2$ZiLzft}mlRWaJLYV>}13Lkbg|-Hmv5!p*1Yet;FNu2D>c<2I19;ks%OnF!Bkiuz=QL+Q8LWdR_{dgemGoC%WIe?QW9<!&Pm6`w`6VFFdfk*+aj>7I$vtXXRGr`R?ph#UdeFq8#W$ZstGk!=Z627*Nj5!)$c_5*#<P%F<Yw|TgIrVIJ~6lJ_6MZpKyGwTPPDBAn;4#j!eby!>ahP*^eevRiJGHhzX$I1ES~babT)dXK<b70ok4N?@Pw?8L>0ofs{T_Kq~YJ;1J7R+w}fInD57XMIB;E0e?SGa7Sm{r&9x}A;q-1z7M$220nwsdMZ9Z`$*%;}-_=}ZRrTMrt~oqzodkwomx|GQFe(O;1+xh)f|*_}7?jdg60$+J5z0;;faG~IB3Lh~q@WM@Gj5^g6~DC7mfQgXI=yd%J-YjaGeh{1Mo|+go)R&#D*S`Fb<#P4)GOe9)S`zvz3foAkw%hys7|<|s$!mmoW+ipR1`%(*o{e!0~a8<xdXgQFAozob=+cE&Z|cV@p3WdeB5vtoha@)y+6F7m$xamnvihc-vPUb@-Jn<SS_P^QJ7@lmJoM=yo~luH=?SzXfxc@j~dV8oRuI1&r*5)OfOnmW;wc&@q0{=W6xNZ{)Hrb&p;bcgSCJLI34(A#VJS^DU8WuD3BR(2XhS*#an)}x9Ac8O>OFqGQ#56E~i;CY{+rVa0ydP5?^ZF?wE}{#h6IGQv}Fv{|?oopCw&A`REjaDeh>PP93|$m55NNa9|Nxtz`0}x;#bbFgB2E*T`fiOifPbEQSdl+364Ulvfp2zT`FGiPOF#QUj=Ns|2IS-Ij#Nc2+mW1-nc`znmm%5SdzOe}{a*lAdHwcao|Fmlez|*r8^(+ja$!0BTh>W|H?mM4iErlV?P&S4(1Zpf0ko+s>2kc=jL2k6y6Z>3dh;W6~L8Y0)cV-A5Hw;?42pmy7$W??DhrWKQ6L=JZHL$Kyp$c8ekj%HcnN8gvf#O%q^s7`{b0dW&*Aq<nLJ4X~cD-Q3^cqPRypbogC+HKN@b5y<ZM3`b-CXN>se@p|94ax|j7HHP2n2B2C#iSa3;H@BBi4eHbJNd(>9LD!!=UEV1?iSX_wVIJ&x;k>!KK4sT&5&sDc^38XSV1Q8}OANvNCh7+$-2A1agFKVcS?H7gx0VhA5g<vU%mbFc`CCh;VJO2XnTHD(clhRWLu4Gc^i$}XsXe!ScB?oR?D7zaulU<Lc|jZ~N-8Bp1~oea%m`v)5{nu>T*$rWxQ*wyyForOAqy<5LRPbF-b`Lj0U&3yIEUc*i}y;yzo{Orw>3FatwX{&l%TTQgp4CFk^t=^?;2E2l@2OGT*YzNf&KR@iZZ7oH5)5Jo7f2<wv<(6B@44Lwze#q_oYE%ISBO56fc8mqDd*k%!taEKWUT=l3Twc9E>Vt4ds&1X*TC46;XHEl7f7u6ocAQ$?!wqezV5>7l`Iic|x$^7-pYl*#OKQ0$X?q1d~T!RgCKM@1%jVlVBOxwujl?p{Ew;%cqsWmM+bpGA#^t0pA6i^>wXwRlA#;tZjR^j54cO`$IuS)VSbhPhad=i4>$VDhJ;HBT8hN9s^CFPK-!9MK$}w0)0Jj2#he5f8fLrj{rv&Mz4|Qr~(63hLUXF!7PZw?qo);?TY;jBGk}L3>*%~KqpWpMkiJobVJOhBnszn{31<CI*wz^>&PX#JKOi_%p|2aU-^*l@yp&+Sl!gNp!Z7{l3f_p9}jvQ@6L*^pD0=A?8|ZAQH21W-5GU4%$HI}t^4HEk%BL&PBiYHRmZtDV(Nqmly2lWRh;h)^5x!4`e=ZuNdHRaJDyFgzkIHIOX}}kQiIW`o9$f3_u;R6f4+fW>zsoGNtBGvu<b+OiOxRN59<kS{(rnryL7~#==jg}NZ54|dFnOi(rEBxzrFq@18_J`Z~t`+27Yfo$?d;R!hkN0bZ-ntNqN#&Zf}x*!2kL$9k(~>uEx}tU3069{S@KG;;FEcmHo@|_TT%7|Gl61gset9dloBwpvUTEt?l0NW>O<NSgbt=TENI#d%U2M+|FB&TDD&;?}RU&S>ob-u=uhQU7{Hy1icb3kcqmG$p}UO3TKEifrc|E4PQkI9*n!s*Ee_fr^lbKBcC6KG-QlSM}-F$!7$rjY@6&pJKXL?Tt<w(;OYP`<nrn5)i+zxZgF5$lcf_3r!TWJ8ZPu3yL3uA^2KB_tnm3pWqIUFw>3Yi{1@N_2D?bTtWlr9a+Zta6sjjZ64R&Dx9b(Mb*lI})q?Wa=C@=sVpKpvWu-Z<>#;dUs#Y*?pk-P5q&J)lP#gCKAK1yMx9l(!cfNEy;zK)Tv6Va>M58X7T)~*?Ybd)XC=_@kx4EfgxnVs#$Q2sy=|hq=GpX!BUql$&vG8Q`xPj#R))$jSvF4XTddr-K-XQ($Gi2^sDJ^Lh4<uJZw%r<hZohoHGNv}hZW12-HG>4dzJ}0~xrc30)ce-~jd-9f8E8uf+OmN*f4N6!-Ogu+AK`F3ggDLbmqR!qpT|<jN$vKz`E@vxScI3uWrHxysTn?|ko}IHeqAmn0wcGyFM%aO+3gDwilcv)tJV;0sr|dCsts9U@Uu^v-{$m*v7~t-u5;1QG;%xPGdA8)6J2WVQ%3!^MjQXoU^Ufs+lRE|q5mepCHCUGHz1}3Uy7=hcFV|Nvn*UqRe2<krC*S+F+KDU+$MlNJ?I%0Flq<&ws*?6dSNuuIfuDQwz+;<;SMc6a*6PBIb-_aL*8zz0Ai9HsY2lWova)-+h_zg>+Rggb8^@9a<V$9HovNhP0M4jd@y`~_z5{<a>Iq}Dl3ze^Km7&bQX4HrKC}KDvI+Sv4$&f3O*`Iwen7ERInheJw4J7vL2i2fwqLP2%?7ecq=L1!nuJwm%;!tO=NP$Sy%z{_{ZorlupC#3!<pTw+CQr&Ly}~-5bga#HHLO+028DEU?ACOnzG6CkrV{65lI2XS-Q};18I>@EY}o-wwyWB^v<BPBaoKnkM<6F;DV(=y!=@w*2{WyU@8KnU5CAEW8w!;Sk#ji6T0k?X!$vREFv47_3TuCjDn&I^=gHd4`9Kx<{D`tsNl(U+=D;(vBqqxW)WZ;cRo$gocUPZ-rGRAPdOBW4?f_UYG$rK!;0-n!%{XoB)|VphH-+#;lwNh(e~kXp?;0B?mDVc=}Vm{!Z|n5SLayf6v%G_Jx?`xgYFNQJII7Y1g-_EB<jpHpx(28f34`O2huPs;+2Q?E3J4^z1!K(Rn_jB_<*ZBX5>8DB5r0&Da%!-DI7;lEA=>=vHFSsn*t>-dVFJg^&r1;n+S51uCH#VN#+Nid(Z#S))S8+NS%YRx3>9P{3?j2-WP1WiHbx8|I}?o3J%p6}hY0gV?b&z0WM8u93Z6KSIP0U~q80+N2Sws$v-K=c*ErCJHB>0JitXLjzF?m0zczbV>JRfV$(ZF>B*^$<>KdpNnJBTV_G#0NbUCJ;h&^&GLom$z89`-5DU<)-NXzL0#!eGZv>Ii=dYY>vQoA*e9eaANl)n5P_BeRV9`=8&E|`IVbZVVV=7riz7#YZwnEbK#9|e-FPL)g=xK!X=&V@No=1yEUkCNCX)xUNCVw5IS>u#R=*Qbh#^8JJbYYl>&@Y2l<>Xf9p5Dv4a(iXD;@(UShQ*IAK^a29+1%8-S?XcxPShpO3qFe@1TzqGzCMst44_~19}>NgBiWTX<mk5zd3xT@i%ZvOKFve+mY7zn+WbaN3wQ&?2(>4VI{l9sG|x*5P=nnWf`3ok-F`=f~|79B5w-%b^$!UMkD5|dXgD1L8z|>KKsfbu?NJ*V6^5A@i<W573(fATTm{%3i$}V8%>D-ikVO>h81xW#(<K>yT-vNPoYd5Ca|o!GlproukI@!ED%oelD7M5dk5cg1$Qx%E5S(SF;GT$@Qy93%7AFT!8uo1*=$gs40uvmxJEC3_v)paHQj{O4yB8KQC*<^`#bK%A{QBWRac!Vkh+;G+It0rbz?-gKrG_`pcdBAqp(mJBD$F^$$(KPDLM_DL=rQ_U=(v0Do8KInOu&7uvI2OBXW&A%md36x<DN>0Wu!>Xd<RHvN(!8^jcNEcI*$mdOVwOjj=fFy)vNK+DNnPtE6-X!Tz~L@{*^Dax@7%R5VmGQC@w6(hOZti)p%+aSsL%Oe!JSs!G<fw0pwVbdUJ5eXQ1G4w+LU$|Pk|=6_kx1Z<F`lM8~fuL!)B^WHU;gut%J({9wZ#hN-bb0h#z#}w69lIawwNV<u}cQZHiAu3%+1d_8?tZPhzo2((CvR<JpNO6mZ1<j{krWX7!f;V3NQ^cIa$!Y*iHMdEa1JG23>q5vwjrYVnIrrLygfP=Hm~d}L$~KCcH^DMCt0=2xxkn}WsA8sHFUR^&ps>#Q(kxlM^Pm9@%1as>M*(^IedEQy!J2B;hk~W39sge1ahE9%zq)pTuPu!BBU!QcCg@26F;%3r=wz%|azGIUVNf&X5h)Pn*GqBL1uMC2mg+^bZlUI{mvo02hHrnpG={nV#ZX}QjS#9Rsw(Re=G_XGAcq787s&Sn<uBz*%zECN?&aNaOUpd;2-7c>VffT1B;7?K0MYY9!8-WC$^PnZm55B+6ed|8bdaP8$0@!I=Rm2>zMW~$Ag=SvnY8kE5wdkOzka)w{(aC5lQFD?U+WqBc^%;O*Cl8z81Npez0n{S`MSiPQi;T?mO$ymzbf1U>`91iqIp{ht0Iz)yo$58Byx1N2*(!J`zX=7G`|QS8*e_G(3-twa1bF1JqZV21yc?T7ZR>-SC=zY*KwR{6*@SfyQsWM+1<eXtQg&kikY51SJNM`4nDxZfJv<CQ4Iw{p$7srpjj!C6extlMW2fiMcYIl&_&C&y~`pQggOjIKCnM<eqbHE>*tr2I0MC~I5Q08nigxn&R`NBL-A_3?j8T;N?aooxUqa;jT-}a@aODOQb24z$x%ua`%-lDf}T<ga@p}CY6XkUQU)E99&vEx0@VdVOOIRfOVPh`C1oEN$5s3-sZhq~!6+can};{cI|F>VoUSRCLFFPdOH<PKi)FS8)>=edJEu`$dB~|zOm*+{7wp<Wqs#i!`=QaHpZ4$=Yu+v4)ecW#`8}-d^JfRI!?%mSydXne8eX8@nV8h|w#b@`!YGpd8`vLZ<#J6VIgpk7&Md486<Ot8IcnEnFR*FpWtsw+o7p{^W3JKbVwlvGl`GPzIV@Ng^wov@mVHAYCDo3}T{<%J+2+3a6$F6pY1XT@8gh1;(&XkG7B&j(>?(?bbv&!z7UPC>AerrN1c`CUP_xDbpSc_mk9^p?Z}oZuMC7+y#dYdKr%(}fV&OR5&JhoB`U3wyLzsh#!KYa2QzpRW!yMAk9Xwb1=8d>~hcsPEN{RqIR=7-gBW4BsRV!FT@4hua)v5Mr_LUF9Ads|P0G%W{QCkP!CoNb8a|o!h4FPPSqgEQhCLlfa*9SnV$U)6;U>tuA$zcHV!(_!S8Dn1&K0OoOKCY&)(8DYczE^uNI$BULEji@PyA&<>i0#`!iOn<Gb#MWdW*5YJ#Qi)=!!p<}NXz{Zso!qKmG1@vIGi~g{`P>6-${T6gtV}zx9dv$&esdLotMU6v843lT*84R$7m{3Xh(dcrkU+ar3_)cnNFpMt=i;&DF<WH#SHxQ0A?cEYA~Oxbsxa%-$UwuPkyYoW@y@cse2@dLq^A$89aOo1m^w<Dp(`4qDlVnwjL!Bih9-06@Ka`ndhAsSsv`w_q%)C)z6V`xYg{t#GR~ndy=^X@Cp2s6ZluJ44r@mj@)hkK3Oj@1~vR7m>oaBlvf?~h|J_^c1zzEdrCTT0_EC)+}=+YGdy@yg)K)5Che9lg=J9swkdtFQp?{&EG*T`lfzum5OY-Aer7$B-!IJseVg7c?(6mfB(YwBbW1wA0MGcpTWI?ToBX^cjvPsZ-W9}3!a(c)+2FowJ)$CDwnGLT%;KRV1P4T*D2Peo4CG!p=j1|YI!fbLFBkZS9NGf5nZz2|Uve@Y^i+eJz@0}RJHZGM`3+`cz4SLu9v&8;EIqMVnnh{a=aiPX2cb|e_fU9fA)vddjOr^<fT^K9ae~Pd5`&3`z=X=hSrU0!r1qTHgv6G#@CFro2`~|D1<RvG%Nms}qB1nN=gpB+(t-p`;EE;Svgqm55F@xFpjTE?>#aO`Ksz+lua$eh^JPV}-P0eFQ-XtD-h9wO!2lS2s}RCybnq3)@lFW=BUy=!6C>u1r?V-iBUrssa4l6AvhHsK!})xMsrm->sD{eOnJESFVrB?)HAP1XwisQSCa}i|o6RbS21(RpHamr3LJag2{j1GVReep<WFTG-iXzZ?K6@hKMhphYbq;198&{bEr1UFD!zxDqfg?wJ+bwrFAko_g-nyx53Hx;=ZN8@z5NW8}q>2c1O7z$|KWQyUblbrrm{JQ-uHxN9U_WI7pfu=27(Ue2;-qGFMD{SnL2t+nqR4BA#2?pd#H`3<zB1Ie5)!yt9s}mA0c4Bx*TtbN;8mVuMN2T%e$;a~gMf=lGSWtg=XKx~Lp1K}SIQK$h}z`YC|z$cg2;W{Kv3)!fcrD4!ce>fD#{gpt!j2sHyT>l6G~F=g1On?{aFygMEQdU#P6C5#NQF!yZCvAL9Jw{^yV)WT6RVLvt6tnAaILx06Yv3$?Ok6lLk1YSIp)(X&=G+S}mYppZ1f*MdwB{!EXRaW@c{-f;=_9xo~YE)kh;xhu@zoBaR}bg1H@ZHB^lYdl#F-Pj9c5Jrhl`SLmowseSwqE}g%?#rgiBS*l_U@zCWRRv2WJiKwi_3Sn=#n8b4oKdatsWlTCN*!!T66+-L++$`sMi<dR7j8~L08gQMI-NP59v_#l1KpcMu3j3s+w)4rF3iv|I80x=J9)T1KB!hu-LcwpPlj)Mf+L+cPOQiKP<SP~6_ftBODJm^XuZ}W#0kA8JK*Z)?_lPSVc)7^}|3VZy9|-eFp^}<{41`%nfQ$_Tn3kk@(l6BNG_82(YK#h>%z7W-(G8<cpF%{vTWM4cVG-4sM_JivB`}ik6GlO|6*3yMwHOVT^!9uey7ba%f!9XEMuAKh$<UQ22jjI(&t56qupU*Bz0S5n8hIs+%7-C@in)Ra@O*TKQ*gX*)^i#gk+PE&#c<yW**ij31>@+$G3QJFd)zey>3vb(*vM0|1n(cMjFE`S40-o1$Ne|aHJ0U$nq<-@Nt^*%!A3Tf*7A})WszL(v9XhY;LC9<N^Nosq_CT5n~~)Kghb|SEhx1jv^lu@o@XMfkQv-P69aX+(k8%ZvWDWCKNW&a5k5@d<a%iV)Cl(r?c##cmBAmnLUpN%3wv}mA36~E8vH);{jeDvCTfd0P)c^4$Y`+g9Vuu4Z5JY90rW}QjKDy(lq?<P46S9@t}hxeaj5kys$6PZ+B93kn<?VU7+eDc#`4ycM$T&4%qOh@XpaN+>9Hv5GlnFrYFkdyAPx(x53s`O-?U}59O98&5v9=|t~|{Bl$>Tdrl^0W5VEhyVF2~Fg8sXwk~gcpfP7XM{Jge&{jl9AXkwXhF_Z){xcFKJ2}r|ur~aKE<EAGy#Pc^`!FDNyMf*@APC<;TSd{_6o9H~_GkDGVJGiZ2UKyxIw_RqTo&w3;TDb<gQs5Nm@1JTmN<%Q_4KX(CvF!#%0OElJXx4Kziac8r$a9uQ7a)wSlHQ%T-M`xf@+5s!6nGL<Q5_j=zEr;i@iIk!yAu<|$T$?Uv51|M2ihrQizkj<N-j)e$AEy@4Y;Foc^5eUE$`^kd=1iEoC<lV6J4ba6=qy=8Jn_5BUb__SD&5@>(h~GYKsl6i1j1zZi7Y$6AkcB$CZIN$O#ff-cpd30T@}Xg<3)mb7BjfQCu*>6q3U$LS;rnJvHsI*tY1X-F$B#^)^qYhbIG$mjz(^Kdh!A3?jW8`yDxM7Tp7{*W(@Q=K-&<I1W(CnR8JAECE)6E-0#gG|LL#uH00V->d&ZOG=a?#2H>$yh{?zZ*^*GUPdLLx$U}{tlA$;;^=N@O+;o=md5W{)<1MqR(fgdTLTpGL9g9Oy)j}OaXNUEN*#!6%}j!sj1lx*?p|BHlO89r6%y+S8O%%wNzr-!luE6=YZ!tpbHff8Z}MQ6?O;3F>zo>GudjLU?AhratovZc%$CgxN0DZlj@I8>jU`qDWJtV2G034nTJ{Yq%)76FU*v)+!-y-0t{0xF31MGV`+ts3Vjg&y*$xHa#g?8I`;tbAzGz7ZFF@}bp#Z+MUqaw}WE{VYa*u@G(EKv$kO=a!=*rZ~d-#7Y<NjW86^E2tF!r88T{YXyJ;6*>Z>l^2^j7TCTVv-r;K3awp2>t*PK$sm&Ws}mo0SVM!Ymaz9KP<h6@@Oym1n^c%E%6HqC1KTyvwpoGF+B;NUTvDrZd{6W|1twFXVDdhU2(DhJ>n`o);3+OWQOM?T~T{)GERiBJU5~8c|xj9VLY5Sj4GviUWJD-HoU*({liY<lIglTvGKk?9Vkcq6Ms@ZiAtJU_~9RF_NyoJ__PdIUWyPtgYcCC_29u63tcpY4~2=F}`b<Ulk7Y6?*(tK{zohe9Wk*EUKLHI|OmJdm+K+S>6>O#Gw&*0v5JnKnPxvW5h{!3JA;CAz#$ZQ*|K6z)6=Hs}vf+alN69-e3d@%|f0e)o2Epo<2B!T}FK1<^`NZ<Xy_+C?8WlM_O<2RQ&6a#4J$nVwMR<KAiuJJgh?np3J*L(p^DpyYF0nq<Z;Jo*(9}fjb%3U-E7lqz`Zvz|gMi-<CRD+cRbbi1OhcU|W~v?Zg`w>eqUgS@VPH0pb&X8lXpgZjUo{NebYy-CLk)y04d1her4pED2b-n$7W`$LsSTf$z5~fP*m$lr(oDm3PU$5)gNY$-o1}G}GRZ5Hw`WSe$u^Cp_RSSkV<h`S~#G#~%#bBlxOeIeMfWPTi~e=()RjQ|Bs?tSIec4l=f@wTMcH&D{tUKWqWfhC^t;t7601$n9;HkptS6@Q4e_Se0id`#{t@ArXDB<WZg~jNZE`IEDaL4t@k<Ux`OmB9f|#Pm-w|W0A?Df4vkm$rJ!Cm-M?407E+!xAP4qB`K(Wnv6MNP#Z44a0hu?A6wjHW+z6lEX`z4+BqPmgjl6rSLN%K25c2Jz7rf6$-|Qw)(N%=1f>D)!mi&5&{xnUZIlgR|KAlyL+t!L2m+7BeQ=))v=yE<#-lk8itdx}9)RloI`>6*4=$emR?kn3K?Af>pVobm-J_?|)4H_>S2rd7KOlk5;BmR9LugK+**7XD=2em}C*>gE*-*T+YVYo$hW9SZu}ge!BUIrPU-d}Pd&@HyW<AKU&%_6+J9nAKT+lBWt*!64Wu8b*@HpG4ZrvMPn_b9s*`Fd$6?7@DHsk*O1O?Ft_;<^DoCM~sqU3ZwYtq{;ikS>{L^Ua_&lzVsN5;C?IUQn39F9B3r^<3yZ&1UmyQrYjjjs86@&ffz;9)jfYU<o5L5aQ4r>KVol{L*&o|$jj(r;D{fFyIi1!R>HX)phXFz|d-7G#fWU_GQY+t`Ly?NlsJT^))vEym$Q*;eV|MW=$&lPxUpQnHOTNP!2Q1*mQNPe9Q(2UfWcIUKsVRVHw8)N@Ul3KkP%%^1g_!Ehq7xlNKu3j=S8ey#=ZxcA~L1q~A?hQhomc|NzU(MMxB*<`QiK?}j+5?{xGAV`^37liVYgro2pN>`jHe;TI<N4euoGbL%?+aZXkn*ZHS`~v@iMiAQ74~mU?Gs92~yVFE^mi5U{^n+fem?=)M5+fEBLSl+Ew3LmCa;o4XCNYC^>d%G_#3M8}N@*@(Y!eX`F}squ%$(MZb`XRK<c}r(9}KrZl}FF{f<SUA?e=~gB1a3R80<5NRE;p0d2u7T`^{{A|3Ia}?jf`=-RgwRT#qdQ-#;qIof)qYZGu_ucng<UGT%jRaZwl#Lowkbky&ZILXVGfV{X<CySx#hA~{HR6+va6`&x&+NM068QFlM5JDF`l{q?34IZ{M^%ec|ZdDacQuv@Ik?dpzMk$bYpNTByV&Mo3P-uB$bg~a1;5du9EHNd^kAO!bdh<A#W(HZ%f<<U6c1LM4TelzF+dfPm^=xPUJ05aQ|d~rq?hkAUWQGf-6lK?oJr7UF}@`mD-AL>yh!S+ZXbl(32fqA~=$c%0@>?H~Udt!1hK$KxBcN%ECfDo|sCPE4!JFf~N>eQjUsg>;r1{q|dxw~E;H_2Z69z28c$;Cz@f1mZmSVEE4#QAWgVxA6KQKX-1U}~0x!7Eu|Rj(ou=VFfFV&PFp_bm=O)vV5N4dFOTf{p@W9)e6XA79*_ekC>7%{o$){IN933}X-l4Bod)Z#~!o_ol62NZOdCu2tq`(t#;YaSxCv{oMVo@FNDH?LxxexWHP89*YcG(b=g<t&@CLdGArPRt9us|E*qr=85}GP@bGP@sv2vIxordsP&*og$(WwnBT2g&;l|L`i^**fX58xl{<Kmb{;ISB%L@)nsq*sBMHeBlhsafHx;;NM0s9Gjr)zMk{-D2I;$;K(Z4j$)3V=O=^Ysf43LNj1G=u7Ow2+=)pD$1lTw;pJ?{cAEKtEzgAv%eEDLty71=@m{<)LZcZzWs@DHAX1Rln8eUsQyU;s79Z!BgGrM8|tqWN<JTpp{vG%o?6XW~%6jVg`hDDTmM+m)m}7{2(adziY|1u8Bwu%ps*9&n>EoWhc!OTJ$a6^uMN+ALPGd25k<Bzm$z<FXP=P9kD+*T_V)4#pOQ#h3_V2pEv~23@2oQb?4>wt_~cL<UK6SLWmeXn^EsBncx6vn&ifr|=lsFugBZ6^t;}3lC8RT*J_JIx?Nyk!2^~;s);)265ze9EY!}Tq^q_79zcYMOonPGc4t1Q2;>VNFe$9G{go(i(D;8bL^Ff`D0)>;@Fhp0^>G*ue)=TAdxs4M{40EayJ!(yJ5rwYAVBNS1z^Y=!Vkzq*p!&)s%xMOzbR-jiz=@I!}VOQ~OW_V&Wti9pUOOT$qiJo3;cLZB_9jh~k6ONWls!O6#}4jK7@eOcE!^EhQ|7Lg@i=NLi8VMfA^wv#KnSzKfRGOp!Ie(8}l|jxmxWFGWF`yzR=<Ea9dHyVMClUc^SUJCAM(0^ko^%9QTVGF(IxUu5h^5;w{ltkbxzc&il7{2-44&-2%C4L8R%&GY_D%V~popmwF#()UF%A#@K>@@`r3?)uuQqPnB1%k@oh$4UBbx>_mg0p>x9uW0O~*1>!#7I?K*?0PP%3X*a`%EJ`A6|;)rwq;`MRwMwp=a(ng)NHvZ@QgX>+=0lZUR_Rgkpyck*~77G!JBs<xzP(pjj_w8p@B`8%|>!_7#TlHwp!>ivw2Nr2`zYHH+K-lVE;K^{;Z*XvL;Lll1^@j6uq5b0;Pf&hJD=`sK4mFE-{}Ms^&59BQeXet*!!LaMLL=4RRCyy#8&X(r-V!XNU(_sdxr`kns-Y{LJ1`otJvk@OBA>0z585#|t;R&;;vDDR);;zu2|Mp;#jirEz*2;!eHkKv$b~#BbnM17LHcIFhBQgN$YS0X0+3D3-bVp$CAi<h%%P<BlU_ao9NkWqvhmtp7_t=mJ(IQ94S84H#`l%o84Y-q+x9_XY*G3ho6#Fdl!K{HX&t;dT+g72WqssQCsZM511a8zksgl_vXp(Y)?uT=YtqsBb3=b!xMe$tU?vo!Nw{eQa?9oY(A@3Ume)2tZjC_=-AoXFYDF$<d1}Nkp1v1m}^;t4$)ErJSlc2QC>AqYIQzC5HIo5ye&{CLA`E@<^NpaTbT;!EnRbbNI@D!ZFNZD|Up<WSK&>Hsyp!3`PSbV3}XN63Qi<CI#Q~qU3G9U+f(7Myy~S5w8#6m3x-LY}OKY5f<<<`RJ4*%oJ$W{q0XO{=2AG##yV|;d3H`UXOAm2~eOWCo*^nWrKqkBp$X#7K_WjPR$yv*56Jg98}$;J^@8X-q$)?Ph>#4EaGg?{V~&pDm$$7fcuoxia`<X3(+?^Cg=b$)p3?<oQ^?R8C@7|`3}Bbie0Rmg;Bg(aGfM!pD30mf#hZ$LLdnb%U45IWuH)#5bMOs3VamePwZ?&DM&R={`AvjV$1HIZe~2BkP0rhGk6P;ss{HRFQ@<Lw^4zV%cThRNPk|D=w-yY$&z@yEYm;Y{pDE=k2#^ZCgvJz-Z=BzCLu@(I>yQ~E!5A2Y<HEzVJv4MbqP<ZX0<DtOSeyKZU9)&3m)-8dnr)35iurLNWU;jQ<d6;q+##d?wAJsXJscLJ04?}19o+__W(<t`C2T17CjsiCYUEPeG-PGIcWxZJQprhvqz64+!c5B_Sq^C(=TI>MX!iawg?Vz={W7bZ)+vK?uIHm81g{;uCj3_AKWwRB`pXl=WAVxg4ld@mLm#k67Cm72JByuD7r+0buME)o0<aa(gumLE`8~Y=$*m6Od;r=urMzpD@BuF(oT4V|MOn_w+vNxkD5MVhpGW?t--5YkxsRE_bE8`d@T<H9~FzMwNfehaQkr~X&vbnfK=5zKP91Xi%$bj1|<rmqIyIh9|4Uj3nei?Kyw5rM8=Hh-@mmG+LT$+ioz-iZ6UK(O6PhFA{#4C2zir7CXA7LYBAaJl;f(}e^q!$sHDa<>F=)xQ4{n(-M}PgkG<y_Amu-Ak))Yc8@Y}Z8-!Xsh4W(&YYqs(7i1IWH6QGFit#>XjmJJw0Wf#^_g-eC5}q_T{Q=KlmcFDf(K~Zxd3gmVW=ILS1`O&bC23Ojg#e6=O%Wiaej$Eiab7VZ-n<`h3armx!veCXrM~gWtrTGY3b<v5qFD2;5fsb5JGqgj?5NNURe9nik|hiKFaJtcl`@KZe~6v_=?a1Oj{(avQwjVUa@=;yO5&`3@vWelsU(Gi1csVt0C*krDVb<CdLsglG83wu6)Bru5>siJ7eH%H7JXm)Wr;^j+tUPw(8eHH=n%<ZJC$-1Ag>&4QB~%s()b@4^(X>}Ze@ETSBBDD-OICh=)IXH1+@?1g)Q%#en$!|B8{cw`j53mSjj{&z^cfCPzU{)l`Lq~j<RjGN`QCVi&vgTePU+rv<tcf+tLjDL?%X0wi#E(Fwc_yqq_ITEjv&Ioe(mWwh@IF`ZWYc=<Nbb<!8$c;|u}w=&}C~JgJdDy=VtZ>^gf{YxhwpB!5;$B|}*z$fVPdNs)?XyEF_+*>>Dd|Jvz8CrNdhj42;yMc(h}ld=S9Hq*U2z0u0Et3ijE*9q+)>-z#Bwvok;xhBB4V(E(F=ubYPA+9ksWQDHd!;SY~HYuwKv&P0|x7+$`M?^ZHKf0r(-pXR1i7SMT1%2S{YON5iE&xXe3ffDHgN3pd<)kH<vj&*F7`pqXKQ2At0sxCh7Q<(d?bekt07Mk4pQ|$WPg@fHFmE0v^BcIHAR&+*1IJ7d!XLr+c0BtJj0E;CC>Ook1Zl{FQ^1WSOqoncPYD8{b&dCS`q}VA{lMWzVT^n7WSC+9Up~N1^*FZ}w04AZdONvYLL_p10`-;HN-)kUA;F|S(kbYT`wDT$%(<=ssViMtp6Lm6r4>>H{`%Y)sB!1XTqX-Cy8aXpLG~Omofr^_WCL?@b}VTgRcV_z9TeB3VbaBuNj#V*M?vacE$1(nkK)R6*;2JHIdbM%yquZUK}Ht7l3F&igC}y1{E>EC2)ul*L4m9<Vhu^cIFnWVoo$VzX&!Uo>a;7RZBREXRDod$2zcRZXe8hA89T>nHY^RRQ7D{2Fl`CQr@ID%>=m8fqm-%8*Lr0Yg3VNAoz$3_8-s`;N?mgA%3u!@cXiDkCfe>Ai1$Ms0`T^(IV)SU>pPNAfUZ3i=~mJe5!<iwV*7)Fpf8DDOR8xpE9garse&a4ERbgGet2c<io`#=tf7Zd($G>xkIkZD@&|98Cy$bJy3E`PW!T!*@}nhgMG|P8PPPNO5CfKxmJXs7TA#U)T(9n;t_F15fu3a~{tRO(2Elt6=VIu=P`5)7tRaX?MvJ$XODc^yUIG2l^+tgY<C6IvBj+&tsljDoXcgPEcNmduH<zc8pYX^L)QR*1;$pAisRLQSNmm9eJj8hUdALbR;kQ)TjMP&gsQOJv8fh_{s;nw;K!(Y_;VjwT>=>w1tBtV?<1}#C>y_*|Z!{cLh&v+k`pg2FYs8cj84@d_=(w&_YY2E~yy8U5)|+uV<Zn3Ar|~ImY&s{y6hQYxy_vt<z?T9?<BS5+;*@m0$Y^uMN`lcC6?hh;Abl3({T@s8w;K(P-3-}o3M^a*Au!3lu*gHtBBYSyl9JIF?*qQ!oQYj1*~P00qsOuM_;r9=(T`p28843`lT?Meb;h6v);!6Tgk@nIxGMmq)NFXgJD3S^>LOOAuO1be=We1MkP`9M;Qq+<L=d7252S(Y)-hU=;&lr~ixKH#bd>2fKxtk9`b8wLJydpMrxY?Nipt7BV1>R3WsNA{X-^&F>ZLkYQ~g|Qh;kI=yT$w5Yt7!2A)wN%kGOiD^C?X&S?o`{DE!3&Ku>HZe3y4%S??a9umd?+s#D7LKU47wdGYkI%A%rRpcM>EaCQ4x&y;Z+2jwU=3f3~ZZ$PJ&PPDAhVKewU{9e3hh#RGS2<p~LFzb9^aV=$$?1f>PbfRxscDT0_m%PlqiEA;Jpv*_6CNwUr2ws1$a096fs|h>g)2&xlkkB!0K<N{fkuG4rEZFA_MINmxCMbt9M{QO~Z}C|cQ@lvL#LKX^E)~enDxm2SI8eoc=(AX)v|?$5T)mjj+AvBzI&0-#R5JiMDI`zUs7SQg3s%dxv|W~oF>M_=3CDG$9)6#06^*=xA3mxQpHRvx2^=b|z8?p&h=RX7LwY+A`?Z-l@NZ;ods{y>6S{WZvfIQb2#>%CdbV9GUW~%6UBN3&b!YQlVI$N+dZcRIP-#p4Apav#7=u+<oRzjPzo-oB{M>x3bmiGTIryoc(EGo$LzVCrMUZ&txOemqdZy<=+3^RtbUQs6H57_61A4>`ug$(lM(>%xk5jY=Nxs|t<+TW~Hyyo)Yet!?cMo?YB=@E8JrawkQxFH7Dbn80-17^IMq&wB!O+{qRtN!zwV^xCfW131b^B}^Yk8-BHx?iwR=;zPuhQeB)p~R-q@<crqN=*bkT?frRL*pa96=16jXGcy(18*R(kBufsT2b}7SMjF(>HD^EZFo_Q>yl32(;P){Juyyfvhyhf5Pq;mwfKA-XPmTha%$<;1&2m`&%Gw3qsS<Gi4B3q`gaTUawZ{4NXIX9ORKoa(U{MV<R9N<Z?74u#fYXzcmwQr$8Nsbp5?T<7mjxV*~hhlL9OT_cEUV*hX1Gf~SYs;G@*U*^!hrrLD#%$=`721ES~}Q6LQXF{4&QQs%l1;$>VB7v^07uCG5!0P_fUfy;lMXx`{P7&{7~>($qW0D*xvaTt+{$15gq1G^>H_jq+)tK35U)!>%G;jARn1BlLA$}GZqZ}Vmbegfpu!g)-^aAkzToP|QC*>YJs!$&}E5+nd++1BPcYfVNaraqsi-Jk#hgF|{h4dN(M6js~d6E7x|pF~%ZtEJ2`kqbTPM~ac2W?Yk1-Ry2Z!qkKv`iua2J1;J%!JL<dV@Z4(E47kD`G(o$g`wtKn#c+SB;HTMWk}}kS{M>=vEAZ3+$u@ru<_Bak*dHBF)fd#e9i5*FsS5uM~Hz}0^-H{SKz7rNGdQD1G#e^I4`x8mm4wAL6G_e`o|qioVoVX8$SKV=BICeTdnSW1*S5!L4iq-jlXq6eQu~3YI7}_oa;h>Dx`3+xdB6eT~9@oto8qHH8_Os3XUWEaozm4S~@OC;A&tmmKqI`)1$?1)`UF_EcgVkc`PpIDzDl28Q6SzWjd6y$b%LUq9T?ecGhtk%H|!ELs*+Y;s}E$9;^*zYv|C(UTROefN!21;Zu`h6oS}ENwwguPr%p3(HHi9gA*>;H-AQ?zRWNGY4Pa;pQ-%7wjY5LWhjcLONq%TAR9kJlo$)O>#1OFPNr1VtrW%0P`8IR_zu#I1uQ6B;;PRKbWK+Fww~;)>7q%`w4w<yH85|g)QX0dDxFJAPScE_yUL;{JsctNh(5DTi+Nrp3c9a<12?3#<oS}p21b8&WW@nuzd&D~1h+)PxHW>LeH}h)OD!$)j%oSCTyI7<1~D5n*Eo>(vYye@v@tc#*%br-qPnpr9U(&cD}lHx0RIA2xmG(wlvAg#-FSnZRyg75v-iq0SftqSR{#lko*6TsMHBf%5~_>OdZMoZgAUlIXW&=YC^n-Ak8qJ$1?WgvGWFp-!^raP5tM7>6MpSq^v%CqpUQRGm4>!cgLuY~kTGH+K$W9XL(Sg}(qi?ObA2Mv5mm^BdqhRs8pmAR>RwMSKnd<|b448Q`Z0y{cL@Gmw&y0E#R*?OHJe7Rf{gfNcpq1XAqWu4O~RCA`8|*DY73wN01{dRFo{tI_sQTu%Ha+a?2$UP4``PD|I%RoN9N5WlqpYnoY`-rODbj@T~Tld62RMvu2B_G=`W*M@NCIhp(-;OO{X5JEvO0C@0Kuh*)Bf+y`hlwZ~o|zs~kw0H4l!+-%GvJz2pV=Quuo@5uN5Wm>SvW5+hKg1HZ|!X1iU1X#{?#DYAg7m<Bk(^k?ar8!n2ihd`s5JwvuN)(?GQXB0^rUp3eFb!y^TT^LS-B9*Eh50eZ;Hieh5t~T;VBA`!IHYh!wbF{f2;{XgcfUSuGMQ2XA9v{;{Gv+Y-(Qp+T*%6`%YlGN8x^AaNDu3wyum+vT&h^QHAwP-w$zpXyY7IH~ayhnJm32g=EYZp=;xY^lUd24vEpQ>eF0dER_;TMx*I?_s!t6igAv7%(Y+g?M%B@Nbx<Y`1LT5yY3oZg#5$`m!uDehY5EBl=xmB{hOygcxA&5&?2j78>x*5;1;*>%#b{?fGi6p=or)*Aaf%Hl}{nAu#bkNw=$Y>*Zp&x5i{5MOw-Zv2cHQ6xOHB;UiQ{rcJJey(8)PiBHic&r6P`;t~XD!k>ATd5L%xAA8ybSdyF)(LD#6u?jy6kV*`aBuZg?Bnt<YExog85s?pseX<VOdRW(S6B*xv4EzWYyvNYPrt)k|M%15l_dp%w#fY8uq(1y7{5TCMNn+G^*Z`kV3BCGyGh`Y*;EQD(Wer`8Kn_^^0P9M|J$WmUz>IYqcit!=xXh`fMS;kAM51*tQ&;w&MiJrW+DHLvoPy#aeubmmyKE3U$d8y8}Pz>uU5nV5OrMH*4w{ih+-d&VZzNF?m$^#V!}C?Ytch-aOZ8%0Y^J?uT!^dj^Gz0S`B~`@G!Pt^vbD<scVK=1?^OlQ<E7X*YKdi3`$={}(B^=BFKg|FZPa_;r30cY-l+BLW@;>aJm)X`<2uCfRSrx=%Gj+`D?JeIQwyr&fdFNMbyunShA`W{|{CRo6)fF6E&pnhCIjAkDaDLkXW&FwQ`c-e62Q&0ZUU_k(x!6C{>b#ubshuVSK#=8HLQLgGHt*G^%2wD>wq@AVHnK*(Vu=4EM56Wy-dQzfIFLr2o~V);rEf?PBIS?N?f_spsnGFm9;qE(WriWpgQ2KUCbMpT4&12HPjaxF9Ch=f{JMr?!yL;{fZrT0r2Nvd}HlKp{UnJXAO6&CC<c5wGxnsHGLOLfiTdU=OmRTCn@1XJ9jKzvrbnji#1;3BP3V&t+w+dSel#Mb~Zg2!Gi!PPW<z6A^ia`y|11)iVyUSPifA3vrC)XP;%j4N(!RveHC56V|%HNr(fR|>F_vXe5=8j5f<FY<IxJhI8`riK<eL=qgidASoDo9`NLqpp<*%<D!89B679q>jaZh@XuVw=Vpjj5i_MnstOM)1+1$Dg>;A{}kK1j_OGtw6T<yP&BYc$_k^@ORK7_be1uT|3wCg*q-Blk$>+N`FlWwsxc4YJy>KI@gb#zV}ODg=0>?(Dn>MMVk*oVxMFfcj(jwN06FzTYI|(CVN4Bm{K0frhK{9764&)oxuYQ3=?;}qtD;o6TWcee@HF8<h>QL!K8xvm(N0xo7Eu+#`RJnBW3SvN`dlIEN$i1vnoSvRkwxd1wa0K<dpVcM$TATP7}dC5xf$!Vbzov3k;F^|;zGGd@*uRIBVSp$>O@$w4^r*sdcVUTCMt!{Tu<2WNdp73-up$=fSfwKw7thlSGrz~kp8f(%}88)VEUwte_#ACwFsC(K1umi;*zZhI3%gSR`1i8n^MCEVsui+iqbMQXRcDiQ=C#*M%Kn8RRk2vpVfiBS%Nk4I$^|I1N~xmAsR<J2hn;5bt$03K4MpvLCgn24(3};zLpl+$YU`C#26Hl4l{uz2CmzuwWb0elr@>kdIeXFsB~f03WV#f#SPm})Guh6bSF&J_ckgvvp;n`ioG>og#3ED5^4T$!Q^t2dh;~}6la)~tEprvt}vz8!;d&2@iplcs^41WzUO3F8c+Ut2F^la*%H$&%>$3+`SW68WjPN>epyXVWr2VlvTbx`GXLjU9C-wf4JwZ^$m})Ik<%U{N&_&b9XJ`pjmV(rg~afV6y41~1E{FNtY9LTW2A?%XSYyT<)W_U<hAxM+4gu&%L3nx^4Sz_#N_w^F(^LVFkL{0ng`pNZ~5<P-N->pJ5t+CLj~SAS5uwlPKI6G(lSK{DkH;+Y~Qpx=mZe*2w-`7niI`JzggFw_SXFE<Qob>UwPj?ad3RCIjolyhT++s)@v;CyJq0KL*4=cSVD~*L~LlpJBI)?C9fV4V{(m3_s!0jG03GB>KZ*AS(935Nc^T5)9LqWvJ$m&TCecAL6VVYY3f;FRut8mE!YU2{cF5e&-);7*bYu#+F&d1H$hyVrnJDy^@fWDS}9mflt?^j1G8PQH#4<F+UcDj;VS-<AGn@f1FwV9a2LASGLKiBId*aT;nMuM-r}Jkc>VR7&kc6m2gShA(td2PSYa(Gq9jv7nYcUEM|Q|*j;k;&d_q@Crm!07k=<#$M>ztQ3(H6uayOzdI$D4<^WiswV-SWQ8AbF(8bUsFH<gH1a|z=JP(TF8DwemuYH%i~kJlxVMfn!4>ViT}0l(wUB)dd!`YG5Dhzy)^0-$n&S)2E#t20WilCgv!cAtq$c7E6N6|Rkf-0h8oadl&+$<P@DlAw1fZkO|yz5@fY)Ma$5Lme&}k6UoxG5<$i<YTxhgyvgMh0hS&Ifhs(&okq#KTnnuV32?M4k_ILN~^etVb2aOYP9&iqG;8%N<0E$FIDrk?-L3^RVJ~>io&yyAvXOD=8gQk#So+rgyEyFZ-Db+LLA7x6B~eY2Dx&#{R;N&XWr)lYZH~8mqS|xd{>0vh3Uvq$1?2{o2uJuh-30*&dyTnshH8{w?)_$4t}y}&4TWJPZSlfqmqNgN5V&9n1m{_IH7)MU5UBRL1HuNLE-{%J#^B5Q~Ss916_T3>PkU-g;l6#RBS?RC~v(!K(7D*_{FB6J(a~Y&}VG#N4cFmR$UGt@%Qib=GjE*yAoJ7!}75)?NN~LzkG!OMpbBEa90yn2~SXWs}jt};;APu(&V7{tM8PzHDKIeDj9kralv537UqT<JHYt9;>zg@SJg=M498FF3qXOu59E}>OTkaXl3KqsjDk*otI00_JHR&ZSu-m+laFMEW+#~E50JO>UkFw`wf=Q+3&@$3J4yQ%qd>Ljxdq8LVc{Y$SWHiM4dI2h?Sp-EIl-+~9KKh}3&0c_yVdJX2X&IeIMyQZP1NS_UZF4!^-MG5a_O~UNeGB;nr*xL@`DJhX05^!-J|*r3Y|PjB0r$+n4d3a-X}|0ORS4-0l8ldW^6F5#l#NjMmqx})*tEXvi{$#9(dF66-nZ9_WG-VfM6?0-W1+)_fR3981B(9t^_^NQ#Q)VZvV66)<W-KxWV`l2%oWt+<5o(mTjxsZ-^J1s%v0hQAd;lD3V$P;QB1bN0~f+b=~PD!WMtO=vAL&NfDc?S_+y-s4O$So?zw0Gg^(ft-VD%593e$*I7IO_(*qJ@W6-r1(H<pn1jd7gBFnTuuDzHnD7AN<AhxGWB$`TpqpV~rmU9weErWBf>A)PbxKvkRhSrvqrnCZ4Y9@Qu3>T^Mf9%Y#INytVW&W~D!WzAwET6w{iv#y;FvHnq9~!!n4UiXD<;9iYJ}i#I?4exkMvrF76Cq$yuVp#HsSTRd3@|`W4?DFZV|;E=nEU|^+M%>dWB5NVXnmVK8sC}Heyfa+YBP?>T;$S$MQl^qYzTAXKJDbq7L@ep&zxU(ywMcQvp*I2mY~yACCS971Jk3n&B1zFIT0D)Wb=egnzK`#atf3CSJePA5b;JX{jN*$$=dhvcwc^S32lbS30^|sFCd{{VVoH*7ydeGDbJh>1(8Tf(5|^>CGPiiwTmo1$$jLN5*b9GKFoSc7r|*oGLn-+%}(3Mq<9eiB#sv|0jt3oK8A8noQ3f-tASMOWt`eI2n)UtLMpGr7qcJP9?W`@rL|;gyLq-ED}cAg(Kvo9stq^Dr`h!x<7Zhy+ch^CPhRvS@Kxq9v*!q+h}l4Y8EoKy8LKhas9taTo60;1RR;)Uw?8sJQVODuvLVXyp!_5@_3%h--0Cp(=mgDO7zMCaF<byu%6DZ>)*hz`m6~;+(~T9IA5(t*z9YMk7^|?0Gb)t2Ic;E&?D#)VX8KHdpM!zS+JNa0tkEVzO5t#I1^Pd80iRQ;`33XEY;5y!8jph11P#WYN6PsHsls3VLnPv)n<%4<Bw)2)TtQ$qNdP}Pf8Jv8JBwql5th1d$ueFlVhjC6=0IhJNIV#xw5=0RKXKz48R0`WLB!Nj`uP4vWLQ%9ww%Y0;6S-6TFvYMw~+KDJLo+7`yumPDLSa@1>E1&bbZ%6|feky+PhVGS(&q*IrJkrqXNfQ!i%-(YoEP*c1n3N@U{<$Jc4K=@KQc;oRkghpe_>ByshyHA_8fuwq*3B@X}p%_yy4;N0dG!)2D0%v%dijaa4tl@PLjbHVgE6m>)F@o@HnCFRXvV5xJv)PrjyfYisya<==4N^0<l!i{`QnZZlV|DzuYQU;1F1stR#W{w?~E}G9mmV6#EMxemfNixQhFFLS+>}lbcBS<G|l8ZrjU0)0Oqk!~Z0{Kc_W}P+&H)1ty9HABf_DV?AOgmDUbR8{4CZg*Y5nlO{p|^@FM*C1K0mG2B1(w7cvaWwrrWG2-p2`4oB(}fZz$v!W$d|C}<7hxwib@P4?%$rf2MXaq3r?y*jzA&zGOx_!_FjaMxp{z+y^tyIY0r!@D}~JBZpZ#rIi#fbrQu1M(H>(!I>%9cg?6LhgmRBBjT~YaVQ}*yQwvj&I7vn*pyG9oJ5;p6cq#P(hIx1g^n)peQ1ESYR$~Il<~JY5%@m^kw1f$gaXFKlhg<%|5Tr}Zu-w0(RxP+0M@a2_Dj>;Rx_qcH%wtf<k3&~b_tGdXe}uXgJ(1sA-+yfMk`U?Kj=%>|dLaLEaiQ9=ISZkIeHk8e_X}P{Rjiiwf>Y;xP9Z0eO)e?9#4CEP1gNkuE+kPF8eSC0NbKX}?7rMgY(ace1z>k<RH9Vvra4gH^@&ppv<TVmM%tofYc{}cI}=O&21lU>$2=D%KKSL&>?&c7&`Ru?3QZgfV~*RO>Z$xOP}R}>wa|zs5y7Q|LEM#TejIPi+EP)kfWd(6R0W-@pg0zU@2~7+?EsCD^Xmp*v6a@43N!J^l?0MMx=1@3Z0&bC`vpj_dIK2?r;vO!V=_o}yt(bN_NseEx?-45-|ebe8{A@U=#1J;ubC^bfbEMe`UY-S^}d*_3|`o{P{tx{&d`d})hvPR@Lht$-E%$tLFcJc^>Bf?=^tep<!^O^k@Tri+$Se7$Z=9=ZV4r&t7Krbo;=dd@g|QhAxnXJan*#>hko8KA!!hUC$IA^FD%zLRKj6O^3=?Ol~M)}+Mw)OP`Kd4B)AND*B*i~zvD`2ilzh(V!;w0B_1v>R-t3c$7gQ|84_U-x+1qo4zQ~q5*qGD+ZXoVF};>2V38O@rkY!6Lq@KE+SY-P8<NUB7L-#jRx0Y~SdawHqUxcy_LL1?FbqFJN^!0L8kD+BV7Rm3@~+eo`{VvTp5wMKbB$_j!AwrJd}TEmBc^ZP>)c*Zw^Pd5+OmZdLN&huSKO4-7_z`#2ER}EDrAJN;m=0Jws4TA31qFij`I%ZT=dSD_KPxBxjT48SzsMWE!3F|au<EXZX&IkYLGdDWMr*|P!KCnEYp9g<`O&uy_U)fID>GmQIkD07SC@FRsvhL;OGEaMo4S{@~G1ZAR&%Lc#OwW&zY;K%&6l%+-#I7QSw)cjM%(%4hfKYnW9gP24~=-+#u(Yo(1;oxWUOFbHLmQWmIub_|j{fFru9%@W9i_>^;NUuc9aLixeG>BakE8*D39kx}A}!YA&}}uC~sUvC=DCgblZ!=pPSYgo4=(pj>;$pm#h;R$0xVD%tofgKZ&Gg-pAI!5~>LwhJSw(<OsiRB&;dtStAkGclk_64+$ZA6Ki&sDomCS{5OrSY!lyWprIls}*K7pgJb_DO&MCWGqP$u9A%K_S)NuC8Hx7P=5=m#P2+1LF1F@CW5S|Q0y`x_(6;PNhz>LtK524MA;}hL(^9&a&D-vE!05}`KGjPGe3?Q#k<8lHJ6+vz}z|_n}U<zl0H#&kCZuHvf_c&t<O!5Z8cwsp}LL%!+@q1DBe_=megq3OpIGeo{wQ8H^*T!!9tAeXvpJK8fpKpwrgo`BiFI(^sks7kcH}9y1OKubo<^sJaN)}XEy#ETS+u+OBzYG<Noz?01za|VwL11v+0KkvL0fQAaHOF>U?On7}MnylSrHqZBm%t(G!3n<a+TPI&`7qQBrg_THFUUhd$?n^y3hl@A5%_8IC-S+D-doJPqzkK13YOoQJ7SHplx4u%()~Xtb*G3s!Jcm#g%ORoF_xm4A)ZuH8M%lf{xOqp#n~Jtq%4wn<A%a@XFUn48P!W`61-{2Gjmz>2W*@c7g(MAQ2A%U2T>jT$riVx#+ywHt1E&ZinY^I%Iuu)6a8a8=enZ%?BN^5gb2j`{Pqm@g0r1{`Map`c=(m1ha&9=CpU4=>|gjD61$9{!-YPa1G#Uha^>6<VGLp-Peq)GQQS?u4u0F3_B{150-l#et`88?PM=D1K+ABiRLtH`Yd*IOCG_h+^~&2S+rT<5GTYncfxg?_F48T%xaN+Mh#TVaJb%VEbx-ZxCBgxZR+b)1#c6l+iF#bF*GD;piw|ZWH`|XUcRinkj8UD}((dv&H#RQ}ykM{$n?dR$5Dl!=b*^0F+CgF{Wy>C^E7eITVAthrV7fEj0$7hT(EySXlF;{clw?=k(P0;c#F&-(B)?3C!>3h%&hNqpn5nMNIW6zoSp}9ewKW=+lh!*<YU{*+|Kwb8=Fy&xws~b$&N1&jsr$_2tT_9_%ljJqfHN*7eZ(v$Ot$6+AVshUPnG{;;5!1UgjtyFm@+l6`#2Gx>NS!a4KS0e}31#->XAnKuOqt?V)mrcLhN7`HxIe-pk+M_%pLxIQ_ykex6z)5Nq6nBiy^EB3XO$9X`ZRA-E(<n6$?%&EZ$3qsFjS*#K}QftcFJv@8%{JCLat#Ny$<6#9P0t@p>)Tfsa1y=Jww^~9Gt5f<bNP%^IYJd7dWoVevJY4rQKv=DBhlW3wR|rLn^%Le~;ImI1eB?S5{6$8KBmshYFp1kxsRJ@3ChO|fap{*R0Yl3*o&cyL$H#?ohXr20o_2<GVX$*$<$_v3exs!FzU2KZQCYT&Z?rBacf*HgNPn~UBX4JnuYwFo)MkCP%e*0KdP5)6h65Q|XGCX+F@mFXWXZBgx27%9(b;i~I9j9TkE<QZp%Mj#ex7PHhA8_3gDv%Xw5g@9MX{Iyi$>;8Ds7B1Gg%Fa_^BwB(#O{e;O;%#pzqV4{l*_UXkQcXEd3c@E@g3qflVcR%EB*4$?+t!gFOgmfKMEAl5-)jGR=p!NsuY+BmUq~eO^BLDlfm|8cr&P$ynk~m<_0oUWqCP#ZYR*NxMhhtM7B<-BM)8u$Pu}G<HOzWe!f_cZ`R?<Z$RBn}y0HDWT8I1(B(sF<BBem{3I1jL(F*bCk2mR*U4!pc@zv8KtQ!6l2tsIzCK>zPTuk2QCjDbYzL#BiQy85!HRj<`cp)`4$z8Fi^9t=M(Fd_R?un_SK{GIt;)+8kYhwe_m{F)Zew0sMNe)gB~E_M3^V#0^W*cm<&9A)bR8xDH&-9YG`%0US6Fs1@X(PFN@3)4YA|DVtvnI)=%#YtgI0g6_n{|nyhHa(9}DxT5sIUFU#_%<%-lJeI3;+5&$|83O~$6D=)%$pX3&8*Ecpi8^sP>yreqZJ&D}9{u*)`4nRlpwajAB@OgA!&T_{w%<wMlKJpy?_*InuIJ9k}2i7Mqh1#@9fB^=Ji@#_NMg?%7VXLC+BI6ESD~zd1ZT?8x7xgi+q;8N2&xPAR-oZc66>&CibxE9eMStXFZm%?_RMPtmU*vO?pDy;5g2UO7LJ}8ciS9r;^IXrU`RI<j91>Z~U$b~dY#%HQ;yA<Y3uLyKXP<z3g4(htm!O!l?&xd*uZ;GQF$=;Um>R$*!ApTd3eQJ*x*GdhnP&ZJ;fX6jus$oMCyi%j=ZNR?HAs4HyuN5Uw72`P-b@-<U{2H4ITO0c^Se^PSWR7jZ>qtL>A(tt)XZO2OimoBewk*>f~k*tHEleS92@F?H0ht8g%j12-G-PYu~dcT=hMx<O*g-vYQDW0n-FMugS_YR(ieEmquJ{GQsq&!+Ti72We1l262$VtQ1@=Lp}JtEUfPj}7C8w{4|E>Cd`95YyoguPCTkQb(R#0pkowA6Fu@be7lNigB)-wrEmmVX$$`v<IA4TAz#Rsjj8!90XVm@a;^dd6V!~OImm*!dSv+N^#Q>3$j|SVePRjsB9y|?Y8K`R7@EN%?yR<n5AO|(FjQ|_mynI+h<vsIqe$-AZy(4DODsyjS^v2{ci>@6SfuwO2WDnc^2#3%>mN9}$ic2zY!W{<hJJNIHg-)E|Y3i_>=>yYLaWtEl6RcPr!UnkT(0PwbHFP`To|=^OF_@K&!3^G);|?=4>b5+X+GR_?bjDd|>yJX+&;y=?mpx5AM+{7PoL7<1>U@~W%=_=+I)HN@mE9}i?>SvAE_3du56<!hdU~1hIYkVJKVM_~8Q}~vV^ON-1SxmyxyMd!-<7n=-MpM<ehD%A6E)XPD(gw^<PWn;`j#Jbm5aa$gX6whJzqdeYq4@CF$XZvk5`S{buC43?6#?)3%M)>*6F{If~CUak7SMP6_!w}3~wT4&Es73tbc#>n-|DxbRy~qADo|4D9-^+O01SWYbI0c0q0<bG2C^{kd!HZqj}|RrU^R6P4Po`!UZ3RIHu@n<bBA9B!GlTFV)+8oS~>y{1G`*fc&pXMv&&7S7GO~TYRS~o-LYRcDlZl%BJY7Jve;9NEhje<@qJ?7p^x#y<iljo{aqjSK?ae-e$fJZgb>63OvZ&JH?7Vc*6feD~syk1Ki&D<z_sPAY?CgK7xQyPK5Blx<`||kIx+rUj~H+hb?Q5VjiaMo9p$&DG28ve+oMGY{#q=-pSW`zaAkiuiQ0QL7CB!Hrt&K!5Amg;t!oEKKBGG6|Htyv%ng%-YME(UK%Lf5nnYafCMVzf@H*>9C_-nU*s?nL<7UqG*z`wQFyAdM6ulm)t0P#kGKO_O#8F$WO<F>{F%xcC&KLU@8gUGh2dXhVgu&^nUTmvWsl;M+lV<AL6ag-R}T&lY(v~o(K<5J+&ut@mvLfXU+!YpQIT8KrrD7={8gF~%%{hFU^Kucls>f0==6&_v9KzwNAmr&j>Ne>(#et$-g1)2jx#qh&&Q8rNJPq@6Hl$+H9f@()ODw}?#?SP5}?Q#Z|^shlV=<}7)V{e{f-fMnfoQDYK~iS+(@D1-d@F{Hj_01vNZ^YMbo}%r-LD{)|a=;j;P5$RctFQ(IXpDhDkKRgeFU4bTiGHPhTf=XHpQKL44|<TGPE(`_rhps_N?Iv4<&+s{RgfwAWlIrE&UdM0U}2hzPr?;UVvpNZl_e+q}<A32G)*>fa6TUveHM{39hF--G)P5pIeT`C~|vu_ON`BpYN4itU{I*LOvtJwV^gqiQP0@M?Rz+=rRk^1Wo$g^pO|l7$jNG(RxfZ(hhfdYBIJxlx^k!FQR_3e7JqbT#1#5yAIRZ#e4aQ<n{u^aeqQNRcF+Y`;1E>EFN&2oLYlu`SXEeB$+ZBHGxZFw2{EKfAf0*KGPK#bJn540~PqPeITeZC#Ju-xX1^xeM6+D9D$4TMe*|>{oancUtyxC>`*-E=ia(al8<mG%79qeElt(1%OE?{TMTNz}C6Ebk5~&%<SbiF7UWpoCNWjuCI^VpwJ(S<?=$M$I8J=h6T+Vi8zZAbpg7q<i)`Xs#wqlTV64t;mR<d#>)>Zk2M1`UWf&7W#rgH{0(83uu;YN0<6K;`>)x(4NWxjg`Hv`DO+|2vURqAB9047OAtOG7g)i_Cax%ED6{x&MDgB)8GjGrg8yjJWIN%Agne+mOV;Y6Lk4tud9kHp4ReHv9x6HBq-}1Zj+-c<xk}qqeXrF%b%pp>GNppO!@sxST-IX<psR`f34omjYB+Ftqf^j{3iEj=C@+OOVZ0^97B|@q_VVE*QLF0;8-+hntu;<>-UNcmdOk=^dfPu1NU-rL;Mpqc`D`|{*BELh1aY$Zf@gt4b;+PiH<y@rLm|tGP;GkiG^t?LAcDpVitK2%f;c;S*f!9}di%0yk6VdORJ+Pe+c@^8tuHP%t_)*zHBi&YGo6LppV|Hx6z#wFx|puiwLNKYx1EOmv+_~>-+;%Jm;yenv3i+Nx<`!?j*G=`)?kk&aSX&PRT_bpv;hG6;biyhH!u9HdwGhSgcW@msye}>v&j{AFMt$%c7LJT4?uOcWyVS}YB}f`HJT)t7b}cSI3Z%VK&!57k6PtUV(E-zJ3WEcgi~yqe9A<7VXz*<g5}&0K?y0P3}WC!gb4gIR8R7V^~boOCrtYPpVa)?Q{*>EEaAkk_D@6-Pj=3&IxsC*RD)=9{YK^<Y2aa<?5G}Weg6X9o&R;yAK`3y{dIkdeQXg@^cJ#rA}&Pe{WP-&J0r?cQD!0QWt{97Y(^yKygRtBBng?Fq!i$jZ!EF3Zy0-VHS7SG+Z9E?zb-#5195P4mnl>5aKeEeSXTp1Qkl2)PYCQ{Qvci}mK)SVou$0*M@RkF7~1$>)1cyifgkvc5cdAiThEOABN@mtd-T}{aw8nfcdJF<)<RgH60|mm3|kj3$b?DINFEX4_K5F_H7+LxaxBN>L-|b8ZoI>(I?0*D_iN8#OG8Fy(kICeVyq2X%ACqxv*3?OC;~dJfu`yoLX2mZ1OeiEKt*?SGUv5&<FRZvMG@ll<Mra=^91neHF(rMpk|XJ7gkVom`mZ6m)16y`#al!)_ZaOg4nyaKG~7{nE5_&8U3KkUylg`5nHQ2t7@5R-(+t8ioC)Npn$kz4`fO&?pTS+@LLppmC7wC(C2l+gH)A$G#Ge;>@*tnCgfR9R-dn>nn?H*I?aVN#~nyy6v}EON1A>DB|@ESy7lPe&l@Z){zHpi;+u>AK^QTb&~-ftt{6cnKye3YLX#JEo5*pIGU?4Pg@BgnF|X{Vkj|lV+OIAqyG1F)s{T$kcpAx9r&hw*cfi^9STj$*{ba=A*XMDXArE6X3``3a7G5`M_SWPzhBm^6g5%2g;!Q@k{A2vO*f`daCYpEO5_*s-nU~+Da(Jd$Gzku;m(fK+5=d0x4QR-H?x5~<KRfiBeS59B&%w>SU!WQg=S_+=58-Jrka83by;Z)neHPpNNhz=d<Tfkh_6EUnh8H7)y<zBw!FHGgH`}~fI-3Z>Y>jqYA@D+22n~B)X3cf@X~!THonqezuYr$69iM1^<9H7u{s^eP&yy)d)p`@#BifOUS|d^edQX1co<Tq|BW;=cbe5OfHE>5rVyftq!7L9k-fxh2#Vs9|8bxr&PdiB+n4p&v9+Migx*zm4g}at3y*4p6*xa&|EG-fiec282nQUtBG~0euYE(?4BEbGA*O>bvE+BHA7XENt7=^vYaPIpa7~mUUq8SR`h=tQuHpfm`=;25T$orzB)fbJF4Im?<T_hMqWP($jgqs!~hNl87d#IY!N*Ucz&U@@8!;KyNT&()y5QEZPl`YcCMERs@HXq^4&=((P4jkf0;*u8(Skt1@&egLbiZCBsl6x^UU`=6g#1c2O0!RTYvMU37TBO*e30MLP`yqKf&g)E-KE6ft{F4X9dDx0{952I*yG>*G-ok<3y*T|yw;M7L$*LMCI563t+VEjUok+~53N+qQW&SlMSOecsSt$UfYzIpi7(67PwaXpDxK-)rmGNXSfM!pmLf}1Uy++1TLzD<iSox-^D&rR6@Dn<XoS(#eVONWft1Cy2k_;|MjX(JNlY?Lk#+G(vF0k7-#d0M0lh0*QJ4MUrQzJm&8%MR^1s4bYO1uh#m8l!c-jXr2!ImqJW|Io(WWI@wb5dl?C^!k|5yE=D)$CL{k7FQd_A#C1iIbz({N60LVUHOXk1;MEV_ap8?^lm0dSRw<zp|7e6y+P>h3jQFoS0EIc+BbI^!cw`&n2hVokxH>*wA3&oU$%=F43U!z#*pN!7ZfuYMm`|CaCfna}@yW-PsL@?n9n26DI}K$0sLT>6c5owu6k%(DpgN8dvYa1a?Z?gM{tr*M}XdQQpL)D`u)1sT1oDndRT-l5z_G8dnR$-!!;BwTIc#Rat{*nc%4Cz-Z4dc7QPkCx^g86xV%ujq}xlE1Qk_S!}0JBQQqpeZ<)m+Bq|M7k<~WwYLI}bpau8#HVxu-0pI{Y9)*c^~BNI;n5vlw(4Wz82?MGb%n1BpDHb9(cSG9M___e6mQ#?qgRa8KL$^`+dp@otDEReJ^MMBN*de2l3clx$8gT)ow8P;Omco4t_@$XKda58rmWS{@H%2Nu$INqmgOPKYv%3X549SHG&#d}D~Cots>j_&JLUdCq+W7Juj5;|qvS^j-D+GDAGKrsi0aI7zC#fBK@uh|uoQp&dH~e(c_+CS3KrY@TW_LBp`iAfCz-NuV;-Mw=hK@EXSm#9;CeB@UDf?@2d4MGJ`?H|`u;uXLGZhuCj9y65dsPI+@m@YjgGNj?mf~%zpn3B#PROAX3f$|?E*#kuy!bclvbH-UXS!fRqV}~5a=b5J~}rX6K4e5D<$U;HwkJbX}ZbTh`Tgtc6nh$e}@K_?m>3SyAeB+?@`)>o&HMGTcc5gEUiA4RhgYbz`T?xhFr&NSY_`PqSJ-2%IW@cER5fEH<KlrL(+Ps?#9`}js!k+?qaPM$A!Ow<1R;h?|gJoR*v*l!hkoO*(_H?Y1)giA44q=l{;iHHO2=5imvvf_eo(w`)jwIa_@dGG?NEi=u02sX5Uj5W%~-s;HDnGtm^hVqWm(}YY|}Km4!~ON(3U3xPwcR4EzsYmz2$o+G!@)Y-|o>{(&0V;5EKQ@!Wd**V*NI>!En<+@Of4%-%tGcY>Es;i#iP9ozL0o%Wp0e7^wy!~54zdwRC|>w5Z0(jNOix69rB=q~RmH2JuzaF@qj=EI|(g?l{i8jpXJ5085kS0pWKWp4ff8gyj}n|kHnEfd-(ZyX~GQfP+Q{JwOR>bhw+LEth!s-AxR4ls{C$$N{)DxWfy&5)=zL+}3Ze!cz-LX?PHJNBSpapObzdNxZIb8uE<5H0v~L^Tk{cHT2%SC*zgqzI!d^|4t;lO;g;Y0>qL6)PH^Y*=UHyJOB60{%X9f2i({m=XtQ+^TqTaG7_G&v)g2fB4d0;euQ%6k`H~FWiHHUQ42+Q@m+s;@zH5qF*9n!3~NgpEKl{r7TijO|qN>#GV;_K7@M#@&-j)67Wp~;kwc%i*j~4Ne2;fhtBW^Ojny#89!D$dMMamU3tC=4ed7eyrPD$V>RfX0;JQiQN9({f<txDBZHcsUq>}sDluh<TKtKv`m5373=q*L=}pqf&aHTLkPodL?6*AbB;?6oRl_J=l(d=SY8t$YsC^<)pU1vy89dZ2j}mp@^Hh!JwSzY4dE6f~Qtsym33nNI_;6Tnv9b%ZpOM`Bakb>26d(JObsZL)2y|SxReK;%dIp%|H5Y5E9NGvfh$M9L3G6e-om@YBp}H2wtK-i?X^h&N(gAeGd&0@yMbLMn#+)I)id0KRZD~>mD^D^W?DAptv%ePi5!^R<vuMUa2|vr8O9llKRmCRDRp6>DY4`J}CbVq`jpV@WcZ);s8uktx{{b{w);a<!5;AEdnH)v>$nG8Uh?rW+5EG|n1VF%F$ci?EG&D|py25jiIS6*e4~pu9h-$)yWWc0L^@R?ekx8ZtywvkQ6tk&EB5F{G&Nwbt7gS}PHya^$W~iIEz1~e*(Ls3kY^UepKx<eZD8kA1mMDNg*oshs-^`8}3w;-pxE+BNN^;FkLC)lwpDv}55(Cwlt`CcdY8NlLl^u}(&k1@QHz=|SS8#BhC#)$MuYcBgNsRf>eU3YuNZG+|+x;l_1-BlCCq)W?6NeGDdkg~xcNpcsaIFVfFceDe_HDs3ghH;cZup9uayF|xYkN~Y84a6{{EYj>%*Dw)Y@EelquI(pj-aeKtJ;h~@O6(Zq;S%?BdIQc;8&N+>r7cY6nwz}zBGq_EPgb5gL~5-;coBOn|DyPz#!`ft!-(J%|e(}5$h_7ECIm_@S#lEwKt343R8yGX&k^B&i1!s5nNFk&Ph!@oZWuf`|M(}L*8Ce3i3F_l{20sqd0p&ZNGdzT&iRNB}JWRojllwt*hbJFYP|2j<|pW>R3E!FsA)3VU8%P$<vGYfe}M5D$fKLSXd165DPzXQv2XS8p7PCl@s&X;OVUy*YUZ4d);SEQOe+TWeQc-i4N>yN5j#)^zXLmo9PYggTOfCMF^jDGQXU~cy`zsNX1D8=%ATvM`)XDNy>y{q8}qBSO9>T2@tw+Sl_J$rMzB_kPtc>d8Jd=%Of($VNDqH3#d=K)L31oMW)_9Q0UW$YCkVC_LR7{8(SWC!<OJgG(?8uhNgJhC6N0zc`8G&m_5vs&C4JSJAN&D?1<_C#M$2+xYc+fjo6`jcx&Y#liwKJ;n$Rsj6NK2uDR5sy(bFbpmv-YjD<MBkN|LNfSyFVJhzQ>vP#-TH|ygIu67&7S4(Y@n-z_N01S2r)8XCb;(s+-T4xNGRAp!=V+X{f&V=H?lLqho*EnXOgtNo;`!$_CuVPOAIzSKxOOW59s+rNG0ijzxBAJ(nK1E(e2)xYe`Goqbm<Gm1#h(?P;&hhrN<W@(s`VY;NT}8aq>U@PGw6t@hnF%JELq!nZMM2OqI<x*x4sU(9PLOeh}Q#B1**F3Gf!oB2P%)6=o|Z;eEfrbCpoASSjVlB>Q&p#2tf}F?anRrkRd|aC7<MAoaN9n5-X`hI15?;0`4G=l*lRlxXDL5K5nki)uW3tCAB~hLX(5Gw$DqZ;7~0iI|}1VE^oJ6;;lJIj|lUZh^>H)_Xo&TX^?L$U2!chK`&cOTvoV`l%6RmI~ZWb(BX8s0-?t?76+)R$I^dcB%!vK1ZMsfvMMXb8*)J#GN8}n@{MOgXuDw|9%eE#B79a+Pte4oi)T|_Y7zO*KoMf#og<jb!pT0~g-_PJ3dwnS3ZcfWk=58~lkEd0V(2BZ!T$qF(vSN#A;t}lm^izj8LqNqi^lXoNs5}8;~mS`O=`3yB2QzL5`PdJ-};(La!;z*vAYuyZA1v3A=^f<^*~5;GAG1*Cy~tdaS8J+SW=>ae=7P1hXd5sZa^q&Fae3_2*i_2mY2fC;_9ecSLapI>XyDeXT2O{6aGWhuTtQWz36hgC!*B97dvM7+?g_>XciJYe@TR@4o>~z0sq9qOcmPxIm*Yx2skRS3lEztR>4C3`kY04zAQ?oQ88;0yAW;341(xkK7TuKaA%^3MlhzxY`ZZuuznrsy7W{|mU56h)(#HMl%2%2{N@{<2FwX8PCoy+q;-!%)*%o#pAFzvf8q!BRC2O1LPpQ4iVnUvvL7S`n!0Rqh7sBhBE1?CE;Huq_0>cL9Uo^NSv5Y=XL2%Ymv_&fA2~Q#{yX41Rn;xl5sIw;>zE<`d&<aAQXC5?;C{&5VUaU_YW`ekY;Cn--uT~+^G#vWK$XSIz`rdYS3F1m%W*4d-@zjNU*moMTP0<mIECOm^wW~jHw7pTyXqL8>TnjoOQe>kPIHmQV=i9<e5s>2Bi3gy2?)8FQ#~u2?-d-U!4UYw3cn(8XC=vFszzDfVc~1G<!X%m|K6(w0xhT}b-7c~>JwMI5oMV>C&0mMj=Exc<n-75q-RLNFZ`r2r^@6st`|0f)p&VaY6frUJshDeFTJDMvh_UtL`Yn*%AOxqJXPDi^D=xv`p*jXt^^Tiy*@h$7Wa5UM1|Zvh~ICxU15OmjL%iS3%qAV>5Gra%2T9$Jn<%0e0_xj>zl{R;jY%_q#=O95h$h-2KXHKOP7)J>f9v9d-?T(h+-C7^+oC9+u$ye!m{CjtUKh=++oPsV}?}UsRO52;b9!JVjgYDD=taDCIE<Yr<`0;Qy-&3Pyb+#%|{b`fW9ajRZp$*62PlSa=J^9-P9UEa!NY|&=||3&WLd1)8<mj>z&h|qwBX=o~f6aQj*Xm*%5Zp(ym9Hgud2tHn?|_&1mOO4u19A$0v*{_|Zx`T?~faJ;xEj*PdaGoGYa?78>mbp1$nsI7ZSycf=Kg!M_I0Ad+9{HAIEIpdW>n>r&<xuyx2|78oLUeXGqS;wYb&%KP5~Zl)6Bc_nQ0V48X_ML)NLK^Il|t-8c9L+eiKe>1JOH<bHgjK?k~L=A)Ie3_jd!lFfiOLXaFTa}QuEq-w2zrA6Y-_ixiE0CCWWqM`a5%j)-uZ9+oR=JKnl3DZPWi3)y;r7OJQoi^KcO1^J#NDEW{q_bKMtY)MwlNeA58oa~=--*nNkSMVH_kV>K^)By0@Zf-JKFKGjq3{p-d^bEuGB<Sb{5p2U5rD1k+6rK{K~{#&N~9I-eC=!Ssh$B>13j7f}Df{IWMx+`@i@YL?Tg<VmN<UOEL8}s&;I;E+0H!Ur`Xup6%<d>cf;+M>U3J=VYFZ^lE&UZ0_Z4)p-u+eP_S|sy=Vg#2=2>K;8uDjn)4=`QKZL6l87u8h{(7l^CHKT!OTd7F!nZ6ePlxWKl^HJF~4gdnYgjcjVKBBCyPR5Tn4!23J$V{8ehjXq{8|Mc4a>k%5SImk~+`C%WlXnEeV?-<JDuwX*a{1(S6Ha%%zB%11n@pra_`=N+kNL0mIYK8t-KA{hdPvsrvHUvpjk`u^lI)00UxD-%#V$Eq(!?!fh1y})Wkz=6vH9f)hrm;TkI6Tmfh3^p=8vpF4ZEPOU<7A*<ujiyeRU!*)9yWv9WGJq*W9;I$~rpmKf*42EJ$7<j^915%I*tGx1*2a@$&a&gVm$+481yG}Q@ivAc8zS7dIHPXXgp>Si-eh;xHP_+2(HT<A%vazT4Z_r}XB2SO<=7igKAsSQhT|*@a;xNrGr+A{H~WzZ?ee!nvvtM90!owWdaz?2PXma#NI94W#lZFIeY1Jd_uswkVQBoe3!6CWtO}-EqET?WwYp!x5vkW+8)19cNh*ZrvOn;wnGu5X5CThu>Qj|0kMUuvtOx0sYsbAv@SdHwALyMq5xpXCk<{kf^L!2ztG&>(z$~fHS2I1TpWQF_msyEiwG`-TI8C-gi(4d5<veRhT1?zY4MT0Y<8gUnz6)owkUY?}Jv{(1G|TfPYA>D6JAND&Wvs!kRSa&z*Bulp3X>NM`-Q4>(-PXw|L%ZIUU~0M>9s32WH&d|;A9%81N+7fu}vi?(snGTf9)(X*BIc>_>R1QA#)~`#gSB-V6MJ$^t1}`F>_V`3eMA-VZwQ(@F-c8esa>yYfyQ_S2a`ds$o@kJoz`Cs*X>W`sJ2|ro4;HeY#?rrK+nH2znaEXfblj9}=!~7=P?(bGR);IVyJzd{x`!H#pmOOIqdKTEW?(%;dFwIE>{f`)g%;>bi-Z?9_AE!&k9cpIwZ+UmI0Ll_0O58rmFyYpWKm6OV25eK&Jc(JF1{x7vsZMz5>o)BVlH8GK!ELMdpT=G=Ljtp-pXpoQGx0F=5`$Bj(w?&lv0s(nGAe%>45tbTv-<q9#BXS?9ShRT_`@6+jK`Z(ZfqVYZv=gIf?3zE{8O<glxk>=&ln7;3L&p@0(l@sPo^qw4C-ew|ZopMQ->T@>s7&<-XQ=}+Nj_hpO38|ZY$9AcuRv?$p&#`m>|J9shQl4Y#>u2!9uPRv6gJz5zqUIjh(}(rYZe{ot>(Vs&ENDNgMq}@jS?OV1iH40Z>q7^JOs;`N_hsh>heK`tLxH44-{zwxMDj~IC8z_7YU>Igxdjmxs$?KE?T8R%@kkB|FarO(i|G!WPqb1Aq*CLxmFMe)i$AozT6~@u>GO-Pi_5=mH%UzyVk*IXAhX5P?R>pmO|&l8SFx;D8zh^hnV|=!63HBWVc^3_nbAR^M1fV0W&4rL2@Mu65j0x!1EYO56?lo0vk~$qizApdNwcGs^6^RxFbkWjvAl`p-iKF0n&yiOCFNUngwLVyX=t~jhu;X<*4UK-@I7gBfCRt`=f2dntT1_h+5vA9f&$gNO3*s#==#9XPnU<UU|c;b0%g-_G`a;2!#hjG*fRBl@$e0K$$@3^1eFx1KU;**sSkdz<=b$wj29Gw$9N}LkfHtyi#WtaV_x3uwbKI>{Ow>Ap_&mqbK9F{aFOM}AysK630Vm@ihq(MKFlV2$HF3~g1R*^C4V_4CDR?7d>i%nBNqq%>0>HLaj^^IfNk>;Uyvxxz|zF=BhKas0Bg)kV`ej-d++NaeH>F}1TFhnC}9sjEsO}6^$aB|Q6RIlZ|;F2a4JTv<N>4iM8+0=iZqL!rV%wPCi|JXI^<_M#jVaqt|qK&9A&_BnQ~#hcSEpNgP*ES*SMosUirf8rAhac_Tdlr6ctntG~m&5;n<{C_@=n}J2vE6TFakR%&gzGUI}RsV<Ox+!Fb^74gdD<IBuCaYO{*fwUM+y!qA5_%`iSF4768OxoC4;7D540b#-zs7@P(THC-qMj-E8GjKDdcfWwJ}75i=4nSi3IzUdN%*X$$-Y@bA0Q6L58x!Qa#3^=1wc+4sa&-6k!)Brm@eN4=N(T`b>{apq4hD_4fZ$tq7xAorh8;^a&M47jaV}_MJ413VYFS7shV(*WpVV%_mOQ{_WfdN9`4NqgI+%1S1!w+b>CKXB6TTuYz0lSe)f722@IQ_#%dzftfd!iLmaNxRGNcEmd7ZvTudWGVp2>G8M@e_;4NiL}i2NA65h(j%|J}!rfZITR#B-`qFXSxPH!6dBb+TI}Wu<!yxVUmz@rH4UG^-1XkHb$X);0zpKFVw_G-5k!tE5?K@wD@(NRx=%BAEAc_t-5^A2TyyKEG#HkPcR79C@i*hHMHVLQ!-xHjM$wHubs7p0@#j88&;~VSr3ffPJ$@N!qa>B&_p-y2Ug3)y`Gtiazt6i*-3s%qNL<t%-gXLli2&bt0ek0q;;TIM8;ngQ>Hd7b!b=@Fo{px<R45pzvH6;WehNK5ZeidrbG7uB<#isNJ-NBaoq@~bkq|=2tcB{?);j-NjA#GDI)h}`y?C2)YU_bpKY<w?M=OZ2|T`&H3tI4_)o3_%V4?8(V#KJ`Kp8;W3yd<g5W(q0;3kun0OMm$ND8^l{Afp$T_iiiLKK5rD^+r64*RkzO-pSZ$@k-dcf<;vd&kTWsZ#r2E;_MHMg{p`Kn(+JCbN{W-o5HcWN6ih1~oSWuzxaSYLh6WoOKWi3mQpXm{2I85<sG+Qf}BdbK#J(Tt$Z)LPK<@{l9f4Qt_{!FC4Mp&YGsLIeTR{}HMsTe95Si$?9dXi3myK0+0NE*qC9D-CNU{rS06n|V(N7-A*1;*^as4RzP#?P_2L4U7mNQ415q6moFW`$9+->8DvE(*nQc#;7RwRk}v_9^lwLvIAuh7e758yE%}qpk_wNBkuRtuS-GpyPT|^1`G3ji*+<061=TV{HPHMKOzF7SXZf^4Mt_sBh<!T5I82tK-7KSQVMS3nETK)iQTvT(8OpcyC;ur2JLNIM+P^E271#3|B+ISo*}D94qCSmtu$o!b#uh;9Dyuk1j^h=k)}^;bn{lTFX>$4E}_b;;v(VixvX6d3T2e*kAm1|MvIe22rSB%kOaSO_oQUcBK3kT)DVxsmH{ty^*iF9^n+yqQe^M}p*NBU#B6to<bGb;coG>A(*-RYZj_v_t!BJ+X<dHK40{vFC9L%L_HuPeA*#ieKc-#oI6BekEcodMx&+H+#F9z9$8AX1XuLJ7t7X%hpFnxS^)%MBff#RK6b_z`E1Km$!&_Tk@xt;CPpqJy9~+$ej_1<vd=qYZpvt*5u#~Eq&s9SnpJ&mG`6;6zEq@%`N-8ngzLQL%GtyJJ+pn6Ojrg@%Q}8^hhZz}m*d@|U8gxRD;rZoee?6<uuh0PMnsW+WD@ncMm)BQq?AvpB?~~R{ny$gef_D(#r0FnCh6Pm1))lc!d*YjKg&|!K$q<fOu9iy8`9~R8*7D9jI^%vx*Y$#mF;qxHz{7fRHMucGHzJ!A*?l_4_C+N-z*KIOp0w%par$nQc8dBs$tymEIFA90Y_sw^vsW1Lm1BMKE_)}^bA2&&AN1kJkAPoEf00CCJn72HlR|x^6&{REpYHK&r)L+ps5kXg7oxKQ$~I^b)r!%Y&)TVuRGk<LrFNBm=3PR8mUR7`yvaB-27?=Y@_f_9?kax7)QA#qQeyK{5}_Dzo4ls<n#4FAVl}ac!j11kYcrb<+dmv=2azR{S_LjDSLo7|-=}OUalT)j4)5i|D+A~#tGV+;=2f5{L6^(rW*HEVov%c(Z{jnn4)}~_c}zu*>xC^$7t#c&tp?_tH85BZDTYT(79MSert8Hwdl>Jg)GNszKlfKo(A>G2KtHw1P*nGeluaqcm<tg5@Ta-{7v(k{R<>;uJ%_S=ME=+LM=|ZP9}#lW{1>W1lXv3ot(sMX%YRr0)?S3me4j>3dy1+Lo#;Ic;xT~8%^X~5Zfb21;Jx6IgLV81qHHeREn)fXWCa!!Dos_0R?$X7eH(3qK*NSmg<A(;2On0~O>h(D$V;~P9<KlVx>ymsQOo<xHQ-|}1-*?84>(7`LpK8wc&-Om@68ASKkf@<eaS0QNwgx)G1y+M)ZcjtwR!W4gx?HNX&?U8YNX`#!{j$i(-(|tvhmHnAy{ZaZV}wFxZ^tm2Iuq@;6ZN7D|v049OwOF$y3BFZkbzDVvc8@@qva+p;VmYoDv0y^Vbgn^BM_VPc~h|lkn-WK{WqbdF%)Y+qLGclNbe2O#F@@()|SqS)gEpfKaaZyfC&*EcuLh7&gk}(%R)l3|`=@bNO|&`JbR@9Bo9NWf2tS$E;Y^Xze{{p}%cL-!At-3Bf&>ApS!A?CFcqk%{?rm3uT%VQ~D|FIV*YdS=jq;9%KH@3#*DW@%7Tz+ABC`>!h(7)v?&wiMEP1xn(0+eu3*V>7>Wjhac#y3*07SPeG&9ZvfZ7xiY-7ZsghS4bSZ^Ke}<yVh6X%UR-Kw4I@(Z^sW-&hiz!cPSeop+E046pdG$iaKeXx7&l-Oc4S9WKfsjYl~=Fm>T#yPNo;1{r=sUxT0-6zn~OR*2dH0mgJe{rjq-Oz5n4~_O#z}cm_F(DD~6i#dX>E72l9X)91a3=W_eRgjfp;ib>4%O*=5LygEriBsC*LEI61k#1R=WHv9Upoo9?PcRg>1b~g+qSDwQ79Jt;eh6ikiFFBdJcq(7Nlu3JU*MY0EnroP)tJ62Uw@2rqOX}LC-Mi@WJ+wm;+8MbZvCp<4bqQ`{!^YFi^EI@?FrW?*?vcyfG8Zwgqc56j<f{-{A#ab0E(T9Efp9?U!({8<Q?0jOm^MCUekeP8=5VSreS$4OFc|?96yyNie2&-j>0&<;NZD^Lmsf`7ccf@%dwYX@>Gcv|<gHK6F~8%ev7M6Rma7-W!4NVk&p_dB@pknGMd{&~3mzqn((O>g8TP_K@d7nRY+k19fZ8rYR}gwv$5rt^3OqztxjOaO(Fx(0U4VzRZ66pT73hRVQv?(WSz}t`tpAqGDIPz3A$=8pA>91#GbCIVK}ismIn~h0moVX=+z*?-`E6(RBzF%F2ipIhY^Ob+xxbVH)g~rgJ0rDt`<*a4yWM^UqQ}Vw^V7_V*>?s@bWBF1LiOo_wr6wrj(42Mnr=~|wZnTfG~89Cit<&Rn(gFKHsMj)W@fDbnh2?X(C&5L6+L+xLk4(Q4Lnr#h~o|DU+iDes|ca<rVbx4+fcJf2b6ulA3F<oIFN}k3-x8)pxR07@#Y{YfRYCH`oNYK#O6Db;oV^oaFjBX0(NyeMbd7oW3f>!DY369-$4zDbP3dK^W;1i+JAr!W~VAs&MRt~_Gl<X{5$28(RN-i9+HsY@96xIdgm%y+-r5I!ntX8f%($B!fWzV(o&%6xW^QAC8ZS(mvKld1I+E(B6-iwhR`J!!cgeo?PXFzBBtxDMe#P{zl14Ve?-yY4#66N0zdJ1)#U37@#38qSh^sX!s+^YdHGN}_Tk>VSus2RqL{?<y*t02@8a}zHER{5NDrUhnHxt>_UAVe-_zbT$C1-cl*d4(l&5ki9_<`DsVS4qfftYGw_r5E$p5@uTC9*|Cltfq{gK(S5$RKf)uOG!oN#Sg&?)h<Pz9_8ekp`l%-mcSY2<+KZ8Zj1o9?$8o^Q^dN{%Ajj*IWtT>s*Xs(F0$+<gTwI4PN<znx1QNh<|SQ<*U@WAn;1RT=YY+`P`1*W>0*#=IFfZ!_j?Y;K#n+~3B{``q8g&F8tljhbWA&ipMlFHKYCS1mF>U6J{Hip-Bt)}wb;6{AfIOAwy}lsKSa*N`8Ujc)!}?`Fu1EmvU2{UW49tml$2<F-Vs;pr=Of#g;&m=;nbjr<kq_JSe}eZ&+OLDuX0x5zU(0MAoj?GnaAh*%sv59S$zYm4!J^FHO!Q?|+QivnR4A`CxRk-Gc3-j@Yc)DC}2(wbvB84g>%TRA;sR|VPRA#c*{UEri(h?8S7b*C%4fv`EpC%@!i&(iL25{rSLFhQpOc=hj$|0)gVOQHB0q9k_?5>=8GJ@#YI;emX$98;^lAJVEl?)45fVAR~Y6gl(1+<yAvSqKM<xvS3|TkBmjjq}^VL2SADm`#-JC};EjDEH{EC6FNqLW8sk8Pl+P6)|xc>^2O2a|kG}vf{YU?d}Ux$^|LX8U(mn6)Y2^Z`=Hden$-R&+gWkD`-IG_KTK#&NTU7dhFiL$ng;jJ|AaCQS0^f^W|EoN+>_)>AU<usR<pwY;l}1dvS|n%?<R8Xe3#lo*MnK5lbFWyp+gBzb<4ExfUnfok?}FrF)l<2gy827mxa8jbZWI7>lNeEZ%0wM8~d-kMPvg>PDYn)NXj$Bcs*D<{9z*d|1;o_as$CS>~f>)Bz5VEYb^?(h$T*la&OCd#pn>Vvo4BmbCXHJ(nBe&O)3laN0z*k%rYK7$34*-(MjWWGU>Nu5ga@Vz>Uhr(Ht{<$1-n*zndeiv7aX)AGhc`kS|tqiA5byJ$nYLr>d}e2i>liXM0k@~O=T)hM>Ch-$$1vx#vT(W-bJsiQQGG~uFOTrWR=rs^9~LC#eru@$ns_IHSrylior6t<kKeq+7l1GA92#%u<evFUe<Bw*)VY_Pa;Iv2J=X8NLB$7&^==VcQ7@m7irt(wGOamfd(iwMh8ReAcZ9VazC(lAM1?U=kgs<q}su#^0m<*Q%w`QV()11^Bm<`+{e$d8lyY8)lw$!PV6O{U&h_?WlVeew@WW`^9aOPbzd^;{&#?ZIWhnh_v3CQh~iOfT=wxEA$iR6{ee;B&f_olJcxHc@W-5hf=w!eWviVtdJieKZ{<ATIH=us;wyg%<LguqEU`#bk#9XJciDP<Q<ktz`#n`1e12HBS{f($2%2e~E(pxrwyB6y{NQeMec}({18a-XFe2Ha+(3vGIlk4R(i&iKE4oiWaltK=d^qZKYvCoo&;Nb7mZ)aGs1BqBpgc=QNXdDLs9(X=i}Z$Ro`Mu_F9r8`T-}vxvQ?a}0Fu12Wz5yxW1edp`H>W$({VEK*AoSmno4#@Hf>%38TvT~FItQsv23ueR%(=Zi0@W;Eb)V55-8OcaB-Rd9{@gf|;-8NGy$`v4@*S%q{A=l|m?c^G{Kpirm0s|9J2g<M*kSRI^EX%sJOZ|V?T8DcSShgY?w34;?48H6>wDu%6N>Gho<r>ej@tTYI1Q4j2HcLGfDZkDMs*crjw`1G@1Y{V5li}GcI`+(H=?$zx|AiX1xNz%EuK{aRGS96xu7ipPXI!};_FM0C__L1FCeHTgmwjTSylYRd1a>7@DFXd5b<JI`&ZxUzK|3@qZLqjkj05lz8(xhvx5XiLibJj9+4^vtXgbiPU0^6lCetMRGFOaEQ9~8qA9T1jK@_5|Vs^_ITvkQ?ewyTY!fA;YgY@8mZILq||$HIr;FyUZONO~^gimIHlE3k4UZ^3Pd+i@aUepz|ap*R+(rVbTXy5FKe;q<JZzIuqqbp5c1Sbzaph3KN5&D#0!9)!hBj#0d<#{}WA_iiMmJp>|oG9ntF6X1uh1i8kCF@`Xa{yLL;n#+sT-EzC;xAqHWT(r(6>WXN7KLytALS{oPLnUiD_-+nDvHiDn`zgqZ&f366Iv<1dJf6^#E`p;OqhWu&g;y^eC`x8)zE{X_FZb8cId9}7PeR)iXnnK9#9VzjAyRWUU^U3qxzxMf%!ZQhJ7{yQf`;W2b(JJNkE+&C$f_c4<^&;DBsiuypeBzR99(=y<qZEqB#_*Jtr8cTiF}Wnnz_Ov3HEAjj`N#b%(YLlqQib(n(J`K;yW)`eD?+MhNbvd-)_bzwUKhBDzSu~`iHfvLd@1(?}FmGex6i$nj^hsQ?39HYx%rOodsvK*O+WGY&IWN*%yzkmE|G+T<*Wd;oLFycs9pE15%6eSFm0^+&KR|kc}!g-aJA6|FWOCQlGgm&qH#wn~ew!rve@3=Jtgik5xI1*uR_lJ4X7a^WgwdzgTX4P5AKpG(m${Rs{`LLDb7cB=#46>8{&(P7`Y{T<Src9E27#Vd}5`(Hy7u;>Nh~o+=H|J+d#ofgc%xDCd9V5eNpKjd(~?QbUtcu!&J%K$4otjEOK$bEd`bbOs;b;P@90cpT_rlF$+&?WuB_SY^4R+dBU-*)BpIEz_cXGO!WyLCtyk)1GPN0oXfLQn0L*uK^sip9*<^iywDBMGOd0nR#iaN!dSM|KVNS^?h$%&hSRw17M4ne6wC1^#ccrL_lV9KX1g!4fzFRzr~s9Cw>+FQ9U9gBxCkh>|04%Zje0LqcU-)CHP}DT1w)x45Y{|ldeDvRx;o<*X51JJjV6bb$rfc3KynCF2`zu_8D%suJa{(`$Lp&Y7l-Y{1B~){09SBMtwnDHJ`kpRLvqHgHDZntjZBRl!MEE%rchvSk*HeZ5}jDS{OK`JM_r;pMTUG6Ix`YWHq4(<!ORS%9)?+@Mg%<Bl12yk+(^YlYe11;=>PB7b$O;P#||>KQQ-vg9P^yORMs+%*w#W5<diONp}VyU3;?Da0GP!_INT0IeYeAF9T?Md<(hVzL^mWCQalYU}HRVN~TKyJ-PNz$WhfFK?i7Hb1y%U;bboB*1R|Q0aZ3S(>8)`ajh3N4Hwekdrio@X$fRC>farG+pO|&yK#*(&E{oUjentdm8XRb;e7YVOByiBgpCKE_INTmzZ3P5I|3Uz(r^^sJ5=uk2MU=4cAO@B0`Bi8t2ZJToDni3n=3w~2^)(C5t}lfFq-FJ&))0PV0q1fV%2fVIpcd5nk6M9uNjGasbtmquBe_Ip+9Fq<laB^I4imaVT?UlEeZK>l!W)j+_#S&t^%(BGyU+E&wRWb@YmiG_QC@wM+amL9ao^#KU(t%BY6IYwwd=nj16I*Bh?J|c>NcF1&cr<L8&`;)3C?d7v}LiIVc^BX-xA9;{uy(ictPO4tOH^4^$?IysrTCM#8mw<Ha=fFzz6?K}OF+)s7Ut<GPu>x`@vGnb&=OoTsBV;N?OPK`Y1Z6A2YSD(F+uiJBe~)o74E03Nx{T6$>ttZ+!;dB%?NI7)anYX?Mu-bf^`Mft4GkE0;QvK$=WpAI@K0~tn=5(v$iT*=JkO3I`(F?32eyHkRiV2C5f7m76<G?a**{dEr68eQyBOO7CfvcY21FzBSr)KM!l4}a~4>b*`$*^d~8bj+-3@+OmYh-wwr3Kr=Px%~2Fu{DJSZI?`)+wCf_%tgmEZ5c}(?TJkM@qw{nx8ves+%E}vO`0xO)>K%;|53K7>6!qZ%56Na>L4Bdi`RbWARiJ`9>}F{>b8HJin^&~qogj4eR8!61!DDBH62+-)yF?E(L`g1#g*~>Q<-uy2f@|a@VwO_<bX!2HD6To?_;*HDKDr%*M>CBzS{$=`5DCb?UK)f&zRHUJ$*Y|ixm_K^SguVX58pQW{(;cnXF?w5P}mg5SohL7T0HtG51*?Im<+Dr4I$PMC}5-XG*Q2ylsrZ?J*||o4mm#Lgi}1m6Sh80tF-gc5(Z~@x`?2=6_<3`__kQLGP$L-jHJakYjZ44tA&Tc1SPzT4Y6Jv$nyi+ZBNWKgdboY<+#l+=R&7Iednxn2+}1+tm^ypitE~6NM{83k96c?3Crp&J<JNnS*Ejc=46={16Tel@XS_U1>=g9Y1fkf&W$wm`?NU=?fS8a!X`B9WKWAfLm`aZg-yi0}lMiY(^+<`!>jzr~5RwJNmc0!4Bso9~*4?a6ZN5dFg+3q2=aACQce@_c={zdR;j}WV&-ObJu8(!DxOCCjGyjv$E<=ExK-;AqQQ&Jd1q4yJ2A%8EpaXJtb)v*B+x>y@ilSKii?g?91ZWx24y&93iNnjtmEP6&RjN2*>gKSqwc~oq@6`Rmm5|ChN~Z_S5Zf`18wegr!)Kikt+EUahq@Bb2Ma?zfZQu!hA90fthWEEIPB@*9M$cRoLALf&L`jq1p23U(8EaV+8G4c&vidiRIEwr=bloVZs%pp>Gv6&_2F*!pXZL5|s4OqD+<9?3o28-EarAJ757+!-n5#u^^Sy(bZptoT2kc;WzH%s2cEj=rjQ5Niff`Q-4EiT*R*rUR`We5t2SPG&cRR8y;E^p`n0w)E^4;`Iw(nlA;hZ%zy%jx>Gfd1dU*<W+^+7s2*Hc!f+khC4YSDT{se8t_W@iy6`jY9$|DR4JV{3cuoZ2>*mJ9*tvR?)zbxDeK9?<SRb04UzoO?Od+0ENPufl^b!FERs{d?d}y*etJ+sS||<^czq;hb+NrsjK-KW$L*b|jX-hK41@sAOSe_5w|7D$F>Q566<ye)^fy&RNYymTf*#uj`t7QpV3%{BjwP8hA5MUXgfSx)Zj)uZGfE0T`gKl72pE@{icOW|)%%)#p!*xI5d@M1Y$;EfZl>&2LI^Re%4H_|lIYpw3u>|5K6O%M<VkoiFHV_`-3eK0?pVWm<}x=RSFgd4D77I~t#QS^JdQ?W67eFBALwfFL&ir?-(I-zT9Jsod4uwhLFGie=3|$rWrUOt+_yL4es}#ye@{-Cq!-yBD#K|>vakPtpkcW)E)kHhU}I8{LO+{-H$}dTTB?&cJBqkLIz1O^eXS%Yb1Y(ap41VU*~*hh{NU;J&JhW^STRJl(qBc|W6)R%ZcVI|`fbb#B^RcI1|L(G#M*w+Lq+;TV`)$|J`)-*zxu%eblCTVi&i^?ocf`meH5y2aj331ilYBf4~t2}&zoGT7`b~g$KwiBXy~Kq@{vw_1)1RelPq@D#0u`bgsc0ZBkB;edLd*E7!CY`I|f=-zm62gNHa$?t;$?7=N8vjAa1{h{@Q;qjre~QdH$=RVR^`~6=L$@NV{XltETL>TaY~*WJSMo<%dt)&RA*67t8X@^G4O8m6yKNkpBfqZrk<a)KVeI=-iUQlE~5;Ca@81kQ#o!*nM@Wv%WHiPiZ|f^aa+hwXGA>1J=xNFB$p)vG^13bpq%mMmMai7b>!uKf!JMF;}11N7M@qE7~5HEz1z{+AoU4UEt9D06U%zK|ZS!VdtM(>1l1yL~Kp)py>k(N}OW3`}|GdRLZ=r)rB%MtDr+qriYlU5Et7+{>k!jYe>hVl)3VY9*xo;p2)QxI{s`J$!d();CBl+1$#5nW=IO+R@~{Civrm@hGL~kbIoZ&Jx=HBZhh)xx*||IB})fb<zRaj0cS>xJxwyziiC)P6b4~tw}<+~R~hTV#lCy%(2bV7-0^Xq*l}MViWWlp0R?ln-td2HZh_L`=-4r_qWg;_;w4+7;oH}F9$m8ZMOJh;EA)GaW!+(TeH|6hA~N|jX1F2~g7b(^rv+EGeRrmUGi8?)o}n>dIBCt%yvieBm|Tu1$>rTBaEXmvNQrO`8L2R1;`kdzYy>3vA$&hx0!P|UxioV6R>Wphwv25)A>Q^iP!r@1#%y;54|92a54Ob>D@X6Gh*%SjbhCW-&+ChuM|K&-Lyg)0g(dEWLR6Cv!e-#B-d<m9j<Dqax^%HSraGg-l4Sts^?j!I1J|D$Y))NPp8eJQ0Ad$2B@Ch%YUVeMn0n-%wPP6Ic@+}kou-8IAy?DMlu^#(^HDI0GJT`<`C?BT(^KP7yC`m^V#s-Wr_PzL1ihEg*&F@YJH)BHs6xdop8B%I(oc}Ns-M8y=*ucCVhTT|d>rb=2nK21w%usn&vgkI>N+9(y<hB!dsfIhl$Fo~kM5UO1lM-eMA*ff!v%1UNG{R%`>zO{IR-+6*pNWbm)11JcfkBn`Em7XEA0>Nm++uS!b<rp0a+%wb)3Fsy{CyE8Pa;Q%e^5)5zi6glIpf|1&m=Y(reBs5_xQ;^F7u4dzf4kL_WAdy_Eb)u_b+otrgTlX=XmTbkD)kORF3k;Ly^zyc)9BeDgwG1Szm7&TpG%myt4ck*JP7jCTEdyanI8i6x}sYubGN`|YO@eKs;t_sQ}JxgYQEgcT%e3jEQeV;fHC!x-owHEJH*d;0$e_jJol"
_FIELD_SCHEMA = None


def field_schema():
    global _FIELD_SCHEMA
    if _FIELD_SCHEMA is None:
        import base64, zlib
        T = {}
        for line in zlib.decompress(base64.b85decode(_FIELD_SCHEMA_Z)).decode().split("\n"):
            k, kinds, exts = line.split("\t")
            T[k] = ({a.rsplit(":", 1)[0]: int(a.rsplit(":", 1)[1]) for a in kinds.split(",") if a},
                    exts.split(",") if exts else [])
        _FIELD_SCHEMA = T
    return _FIELD_SCHEMA


# values seen for enum-like fields on the full corpus (closeout r118): strings where the game
# stores a name, integers where it stores a number
_LINT_VALUES = {
    # r126: numbers follow the declaration order in afop.exe ("Off, Short, Medium, Long, Far";
    # "Main, FirstPerson, Backpack, Head, Grappling, Weapon, Ammo, Puppet")
    "farDistance": ({"Off", "Short", "Medium", "Long", "Far"}, {0, 1, 2, 3, 4}),
    "AnimSlot": ({"Main", "FirstPerson", "Backpack", "Head", "Grappling", "Weapon", "Ammo", "Puppet"},
                 {0, 1, 2, 3, 4, 5, 6, 7}),
    "indoorOutdoor": ({"IndoorOutdoor_IsOutdoor", "IndoorOutdoor_IsIndoorOutdoorBorder",
                       "IndoorOutdoor_IsDeepIndoor"}, {1, 2, 3}),
    "streamingGroup": ({"StreamingGroup_B", "StreamingGroup_C_NotIndoorStreaming",
                        "StreamingGroup_D"}, {0, 1, 2, 3}),
}


def sj_lint(text, ext=None, schema=None, target="binary", node_types=None, node_pins=None):
    """-> list of (severity, path, message). severity: 'fix' (will be stored differently from
    every game file), 'note' (unusual, but game files do it too / nothing to compare with)."""
    T = field_schema()
    tree = sjson_strict(text)
    out = []
    COLL = ("list", "block", "empty")

    def kinds_txt(K):
        return ", ".join("%s x%d" % kv for kv in sorted(K.items(), key=lambda x: -x[1])[:5])

    TXT = target == "text"         # a file the game reads as text (a layer cell): compare with game text
    TS = (schema or {}).get("text_types" if TXT else "types", {})
    ITEMS = {} if TXT else (schema or {}).get("items", {})
    TEXTF = (schema or {}).get("text_fields", {})
    ALLT = set((schema or {}).get("types", {})) | set((schema or {}).get("text_types", {}))

    def one(name, node, path, KO=None, label="game"):
        cls = _form_text_value(node)[0]
        if node[0] == "V" and cls.endswith("_whole") and "-0" in node[1]:
            cls = cls[:-5] + "frac"              # the compiler's rule: a -0 makes the vector float
        elif node[0] == "w" and node[1] == "-0":
            cls = "float"
        if TXT:                                          # text holds no int/float distinction
            if cls == "int": cls = "float"
            elif cls.endswith("_whole"): cls = cls[:-5] + "frac"
            if KO is None:
                if name not in TEXTF:
                    out.append(("note", path, "field name is not in any game text file"))
                return
        vs = _LINT_VALUES.get(name)
        if vs is not None:
            if node[0] == "str" and node[1] in vs[0]:
                return                                   # the game writes this name itself
            if node[0] == "str":
                out.append(("note", path, "value %r is not one the game uses here (%s)" % (node[1], ", ".join(sorted(vs[0])))))
            elif node[0] == "w" and _SJ_INT.match(node[1]) and int(node[1]) not in vs[1]:
                out.append(("note", path, "number %s is not one the game uses here (%s)" % (node[1], ", ".join(map(str, sorted(vs[1]))))))
        ent = T.get(name)
        if KO is not None:
            K = KO
        elif ent is None:
            if name not in TEXTF:
                out.append(("note", path, "field name is not in any game file"))
            return
        else:
            K, exts = ent
            if ext and exts and len(exts) < 6 and ext not in exts:
                out.append(("note", path, "field is not used in .%s files (seen in: %s)" % (ext, ", ".join(exts))))
        def fix(msg): out.append(("fix", path, msg + "  [" + label + ": " + kinds_txt(K) + "]"))
        if cls == "nil":
            return
        if cls in COLL:
            if not any(k in K for k in COLL): fix("game files never hold a block or list here")
            return
        if cls == "int":
            if "int" in K: return
            if "float" in K: fix("whole number is stored as an integer; game files always store a float here - write it with .0")
            elif "int64" in K: fix("game files store a 64-bit integer here - write l<number>")
            else: fix("game files never hold a number here")
        elif cls == "float":
            if "float" in K: return
            if "int" in K: fix("game files only ever hold integers here")
            else: fix("game files never hold a number here")
        elif cls == "int64":
            if "int64" in K: return
            fix("game files store a plain integer here - drop the l prefix" if "int" in K else "game files never hold a 64-bit integer here")
        elif cls == "string":
            if "string" in K: return
            fix('game files always mark this as a file reference - write F"..."' if "file" in K else "game files never hold a string here")
        elif cls == "file":
            if "file" in K: return
            fix('game files never mark this as a file reference - drop the F' if "string" in K else "game files never hold a string here")
        elif cls in ("guid", "guid_lowercase"):
            if "guid" in K: return
            fix("game files always use the #& form here" if "ref" in K else "game files never hold an id here")
        elif cls == "ref":
            if "ref" in K: return
            fix("game files always use the plain # form here" if "guid" in K else "game files never hold an id here")
        elif cls == "bool":
            if "bool" in K: return
            fix("game files never hold true/false here")
        elif cls == "quat":
            if "quat" in K: return
            fix("game files store four plain floats here - drop the q prefix" if "float4" in K else "game files never hold a quaternion here")
        elif cls.startswith("vec"):
            n = cls[3]; whole = cls.endswith("whole")
            ki, kf = "int" + n, "float" + n
            if n == "4" and "quat" in K and kf not in K and ki not in K:
                fix("game files store a quaternion here - write q w x y z"); return
            if whole:
                if ki in K: return
                if kf in K: fix("all-whole vector is stored as integers; game files always store floats here - write the numbers with .0")
                else: fix("game files never hold a %s-number vector here" % n)
            else:
                if kf in K: return
                fix("game files only hold integer vectors here" if ki in K else "game files never hold a %s-number vector here" % n)

    def walk(node, path, parent=None):
        if node[0] != "S":
            return
        ts = None; tname = None
        if TS:
            for key, val in node[1]:
                if key == ("k", "type") and val[0] == "str":
                    tname = val[1]; ts = TS.get(tname)
                    if ts is not None and ts["n"] < 3:
                        ts = None                # too few examples to compare fields with
                    break
        if TS and tname and ":" in tname and tname not in ALLT:
            out.append(("note", path or "(top)", "node type '%s' is not in any game file" % tname))
        # r129: connectionsById rows are "srcNode srcPin dstNode dstPin"; both nodes must exist
        cb = nb = None
        for key, val in node[1]:
            if key == ("k", "connectionsById"): cb = val
            elif key == ("k", "nodesById"): nb = val
        if cb is not None and nb is not None and cb[0] == "S" and nb[0] == "S":
            ids = {}; prev = -1
            for key, val in nb[1]:
                if key is None: n_ = prev + 1
                elif key[0] == "br" and _SJ_INT.match(key[1]): n_ = int(key[1])
                else: continue
                tn_ = None
                if val[0] == "S":
                    for k2, v2 in val[1]:
                        if k2 == ("k", "type") and v2[0] == "str":
                            tn_ = v2[1]; break
                ids[n_] = tn_; prev = n_
            for j, (key, val) in enumerate(cb[1]):
                if val[0] != "V" or len(val[1]) != 4 or not all(_SJ_INT.match(w) for w in val[1]):
                    out.append(("fix", "%s.connectionsById[%d]" % (path, j), "a connection is four whole numbers: source node, source pin, target node, target pin"))
                    continue
                for w, what, pin, side in ((val[1][0], "source", val[1][1], "out_pins"), (val[1][2], "target", val[1][3], "in_pins")):
                    if int(w) not in ids:
                        out.append(("fix", "%s.connectionsById[%d]" % (path, j), "connection %s: %s node %s is not in nodesById" % (" ".join(val[1]), what, w)))
                    elif node_pins is not None:
                        # r134: a table of the pins seen per node type; 99.99% of the
                        # connections in 796 sample graphs use a pin listed there
                        pe = node_pins.get(ids[int(w)] or "")
                        if pe is not None and int(pin) not in pe[side]:
                            out.append(("note", "%s.connectionsById[%d]" % (path, j),
                                        "connection %s: no game graph uses %s pin %s on a '%s' node (pins seen: %s)" % (
                                            " ".join(val[1]), "output" if side == "out_pins" else "input", pin, ids[int(w)],
                                            ", ".join(map(str, pe[side][:14])) + (" ..." if len(pe[side]) > 14 else ""))))
        present = set()
        for i, ent in enumerate(node[1]):
            key, val = ent[0], ent[1]
            if isinstance(key, tuple) and key and key[0] == "k":
                p = path + "." + key[1] if path else key[1]
                present.add(key[1])
                if ts is not None and key[1] in ts["fields"]:
                    one(key[1], val, p, ts["fields"][key[1]], "'%s' blocks" % tname)
                else:
                    if ts is not None and ts["n"] >= 20:
                        out.append(("note", p, "no '%s' block in the game has this field (%d blocks)" % (tname, ts["n"])))
                    one(key[1], val, p)
                walk(val, p, key[1])
            else:
                p = path + "[%d]" % i
                if key is None and parent is not None and parent in ITEMS:
                    one(parent, val, p, ITEMS[parent], "items of '%s'" % parent)
                walk(val, p, None)
        if ts is not None and ts["n"] >= 20:
            for f, kd in ts["fields"].items():
                if f not in present and sum(kd.values()) == ts["n"]:
                    out.append(("note", path or "(top)", "every '%s' block in the game has the field '%s' (%d blocks); it is missing here" % (tname, f, ts["n"])))
    walk(tree, "")
    try:
        bg_ = baked_graph(tree)
    except Exception:                                        # noqa: BLE001
        bg_ = None
    if bg_:
        for pth_, msg_ in bg_["bad"]:
            out.append(("fix", pth_, "baked graph: " + msg_))

    return out


# r136  baked graph objects (47 of 119 sample .mgraphobject): the form the game runs
#   ExecInfo row  = state, source node id | -1, -1, context slot | -1, pin count, one number per pin
#   pin number    = 65535 not connected | < len(ConstantNodesData): that constant | else a value slot
#   value slots   are numbered on from the constants without a gap; ImpulseDataStart = one past them
#   NodesInfoData = tag << 32 | byte offset; a row takes 12 + 2 * (numbers in the row) bytes;
#   ExecInfo.Size = the total; context slots are 0 .. NumContextNodeDataSlots - 1, each used once
def _bg_fields(node):
    return {k[1]: v for k, v in node[1] if isinstance(k, tuple) and k[0] == "k"} if node and node[0] == "S" else {}


def _bg_items(node):
    return [v for k, v in node[1] if k is None or (isinstance(k, tuple) and k[0] == "br")] if node and node[0] == "S" else []


def baked_graph(tree):
    """-> None for a graph with no baked form, else a dict with rows, constants, states and the
    list of (path, message) where the baked tables disagree with each other."""
    D = _bg_fields(tree)
    if "ExecInfo" not in D or "ConstantNodesData" not in D:
        return None
    bad = []
    E = D["ExecInfo"]; ED = _bg_fields(E)
    rows = []
    for r in _bg_items(E):
        it = _bg_items(r)
        if r[0] == "S" and it and all(x[0] == "w" and _SJ_INT.match(x[1]) for x in it):
            rows.append([int(x[1]) for x in it])
    consts = []
    for cn in _bg_items(D["ConstantNodesData"]):
        f = _bg_fields(cn); t = f.get("Type"); dv = f.get("Data")
        consts.append((t[1] if t and t[0] == "str" else "?",
                       dv[1] if dv and dv[0] in ("w", "str") else " ".join(dv[1]) if dv and dv[0] == "V" else "{...}"))
    states = []
    for st in _bg_items(ED.get("NodeStates") or ("S", [])):
        t = _bg_fields(st).get("type"); states.append(t[1] if t and t[0] == "str" else "?")

    def num(name, src=D):
        v = src.get(name)
        if v is None or v[0] != "w": return None
        try: return int(v[1].lstrip("l"))
        except ValueError: return None
    nc = len(consts); used = set(); ctx = []; off = 0; offs = []
    for k, r in enumerate(rows):
        pth = "ExecInfo[%d]" % k
        offs.append(off); off += 12 + 2 * len(r)
        if len(r) < 5:
            bad.append((pth, "a row has at least 5 numbers")); continue
        if not 0 <= r[0] < len(states):
            bad.append((pth, "first number %d is not an entry of ExecInfo.NodeStates (%d entries)" % (r[0], len(states))))
        if r[4] != len(r) - 5:
            bad.append((pth, "pin count %d, but %d pin numbers follow" % (r[4], len(r) - 5)))
        if r[3] != -1: ctx.append(r[3])
        for j, v in enumerate(r[5:]):
            if v == 65535 or 0 <= v < nc: continue
            if v < 0: bad.append((pth, "pin %d: %d is neither a constant, a value slot nor 65535" % (j, v)))
            else: used.add(v)
    if used and used != set(range(nc, nc + len(used))):
        bad.append(("ExecInfo", "value slots must run on from the %d constants without a gap (found %d..%d, %d distinct)"
                    % (nc, min(used), max(used), len(used))))
    ids_ = num("ImpulseDataStart")
    if ids_ is not None and ids_ != nc + len(used):
        bad.append(("ImpulseDataStart", "is %d; %d constants + %d value slots = %d" % (ids_, nc, len(used), nc + len(used))))
    slots = num("NumContextNodeDataSlots")
    if slots is not None and sorted(ctx) != list(range(slots)):
        bad.append(("NumContextNodeDataSlots", "is %d; the rows use context slots %s" % (slots, sorted(ctx)[:12])))
    size = num("Size", ED)
    if size is not None and size != off:
        bad.append(("ExecInfo.Size", "is %d; the rows take %d bytes (12 + 2 per number)" % (size, off)))
    info = []
    for v in _bg_items(D.get("NodesInfoData") or ("S", [])):
        try: info.append(int(v[1].lstrip("l")))
        except (ValueError, TypeError): info.append(None)
    if len(info) != len(rows):
        bad.append(("NodesInfoData", "%d entries for %d ExecInfo rows" % (len(info), len(rows))))
    else:
        for k, v in enumerate(info):
            if v is None or (v & 0xFFFFFFFF) != offs[k]:
                bad.append(("NodesInfoData[%d]" % k, "low 32 bits must be the byte offset of row %d (%d)" % (k, offs[k]))); break
    return {"rows": rows, "constants": consts, "states": states, "bad": bad, "slots": len(used)}


def graph_info(path, limit=400, pins=None):
    """`graphinfo`: is a graph object plain or baked; for a baked one, every constant and the rows
    and pins that read it (a constant is shared: changing it changes all of them)."""
    with open(path, "rb") as fh:
        head = fh.read(64)
    if b"\x00" in head:
        g = dw_load(path); text = dw_document(g, dw_open(g))[0]
    else:
        with open(path, encoding="utf-8", errors="surrogateescape") as fh:
            text = fh.read()
    tree = sjson_strict(text)
    bg = baked_graph(tree)
    D = _bg_fields(tree)
    if bg is None:
        nb = D.get("nodesById")
        print(f"{path}: plain graph ({len(nb[1]) if nb and nb[0] == 'S' else 0} nodes, no baked form) - "
              f"values, nodes and connections can all be edited")
        return None
    rows, consts, states = bg["rows"], bg["constants"], bg["states"]
    print(f"{path}: BAKED graph - the game runs ExecInfo ({len(rows)} rows, {len(consts)} constants, "
          f"{bg['slots']} value slots); _OriginalState is the authored copy")
    users = {}
    for k, r in enumerate(rows):
        for j, v in enumerate(r[5:]):
            if 0 <= v < len(consts): users.setdefault(v, []).append((k, j))
    print("constant  type                 value                     read by (row:pin, node type, source node id)")
    for i, (t, dv) in enumerate(consts[:limit]):
        us = users.get(i, [])
        desc = ", ".join("%d:%d %s%s" % (k, j, states[rows[k][0]] if rows[k][0] < len(states) else "?",
                                         " #%d" % rows[k][1] if rows[k][1] != -1 else "") for k, j in us[:4])
        print("  %5d   %-20s %-25s %d use%s%s" % (i, t[:20], str(dv)[:25], len(us), "" if len(us) == 1 else "s",
                                                  (": " + desc + (" ..." if len(us) > 4 else "")) if us else ""))
    if pins:
        # r139: the pin table learned by bakescan (node type [| shader | vertex shader] -> pin id -> position)
        with open(pins) as fh:
            PT = json.load(fh).get("types", {}); shrule_load(pins)
        NS = [_bg_fields(x) for x in _bg_items(_bg_fields(D["ExecInfo"]).get("NodeStates") or ("S", []))]
        nuse = {i: len(v) for i, v in users.items()}
        print("inputs by node (pin id from %s; '?' = position not in the table):" % os.path.basename(pins))
        for k, r in enumerate(rows):
            st = states[r[0]] if r[0] < len(states) else "?"
            s_ = NS[r[0]] if r[0] < len(NS) else {}
            inv = {v: p_ for p_, v in PT.get(st, {}).items()}
            for p_, v in _PINS3.get(st, {}).items(): inv.setdefault(v, p_)
            if "ShaderFile" in s_:
                a_ = s_.get("ShaderFile"); b_ = s_.get("VertexShaderFile")
                key = st + " | " + (a_[1].lower() if a_ and a_[0] == "str" else "") + " | " + (b_[1].lower() if b_ and b_[0] == "str" else "")
                for v, p_ in shader_pin_map(st, ((a_[1].lower() if a_ and a_[0] == "str" else ""), (b_[1].lower() if b_ and b_[0] == "str" else ""))).items(): inv.setdefault(v, p_)
                for p_, v in PT.get(key, {}).items(): inv.setdefault(v, p_)
            nm = s_.get("MeshName") or s_.get("meshName")
            cs = [(j, v) for j, v in enumerate(r[5:]) if 0 <= v < len(consts)]
            if not cs or (r[1] == -1 and not inv): continue
            print("  row %d  %s%s%s" % (k, st, " #%d" % r[1] if r[1] != -1 else " (added by the bake)", ' "%s"' % nm[1] if nm and nm[0] == "str" else ""))
            for j, v in cs[:80]:
                print("      pin %-6s = constant %-4d %-8s %s%s" % (inv.get(j, "?"), v, consts[v][0][:8], str(consts[v][1])[:60],
                                                                 "   (shared by %d pins)" % nuse[v] if nuse.get(v, 1) > 1 else ""))
    if bg["bad"]:
        print("the baked tables disagree with each other:")
        for pth, msg in bg["bad"][:40]:
            print("  [fix] %s: %s" % (pth, msg))
    else:
        print("baked tables are consistent with each other")
    return bg


def graph_unbake(path, out=None):
    """`unbake`: writes the authored copy (_OriginalState) of a baked graph object as a plain graph
    object - the form 4,981 game graph objects are stored in (no ExecInfo, no constants table)."""
    with open(path, "rb") as fh:
        head = fh.read(64)
    # r187: a BV2 file is recognised by its magic; a NUL in the first 64 bytes missed some binaries
    head = b"\x00" if head[1:4] == b"BV2" else head
    if b"\x00" in head:
        g = dw_load(path); text = dw_document(g, dw_open(g))[0]
    else:
        with open(path, encoding="utf-8", errors="surrogateescape", newline="") as fh:
            text = fh.read()
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    a = None; b = None
    for i, line in enumerate(lines):
        if a is None and line in ('\t["_OriginalState"] = {', "\t_OriginalState = {"):
            a = i
        elif a is not None and line == "\t},":
            b = i; break
    if a is None or b is None:
        if "\tExecInfo = {" in lines or '\t["ExecInfo"] = {' in lines:
            print(f"{path}: baked, but its _OriginalState could not be found - nothing written"); return None
        # r177: already plain - write its text form so it can be used as a text-form graph
        out = out or (os.path.splitext(path)[0] + ".plain" + os.path.splitext(path)[1])
        ptext = text if text.endswith(nl) else text + nl
        sjson_strict(ptext)
        with open(_text_path(out), "w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            fh.write(ptext)
        same = True
        if b"\x00" in head:
            orig = open(path, "rb").read(); same = False
            for mode in ("all", "leaf", "none"):
                data, n = sj_compile(ptext, dedup=mode)
                if data == orig:
                    same = True; break
        nul = b"\x00" in head
        print(f"{path}: already plain (not baked) - its text form is in {_text_path(out)}"
              f"{'; compiles back to the same bytes' if same and nul else ''}"
              f"{'' if same else '; WARNING: does not compile back to the same bytes'}")
        return _text_path(out)
    body = ["{"] + [l[1:] if l.startswith("\t") else l for l in lines[a + 1:b]] + ["}", ""]
    ptext = nl.join(body)
    data, n = sj_compile(ptext)
    out = out or (os.path.splitext(path)[0] + ".plain" + (os.path.splitext(path)[1] if b"\x00" in head else ".mgraphobject"))
    with open(out, "wb") as fh:
        fh.write(data)
    with open(_text_path(out), "w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
        fh.write(ptext)
    g2 = dw_load(out); back = dw_document(g2, dw_open(g2))[0]
    same = back.replace("\r\n", "\n").rstrip("\n") == ptext.replace("\r\n", "\n").rstrip("\n")
    print(f"{path}: authored copy written as a plain graph -> {out} ({len(data)} bytes; text in {_text_path(out)}); "
          f"reads back {'identical' if same else 'DIFFERENT - do not use'}")
    return out


_UB_PATH_RE = re.compile(r'(?<![\w"])F"([^"\n]+)"')   # r190: F must open the value (a string ending in F matched across fields)


def _cat_kind(v):
    if v is None: return "none"
    if v[0] == "str":
        pf = v[2] if len(v) > 2 else ""
        return "file" if pf == "F" else ("string" if not pf else "prefix:" + str(pf))
    if v[0] == "w":
        w = v[1]
        if w.startswith("#&"): return "id#&"
        if w.startswith("#"): return "id#"
        if w in ("true", "false"): return "bool"
        if _SJ_INT.match(w): return "int"
        if _SJ_FLOAT.match(w): return "float"
        return "word"
    if v[0] == "V": return "vec%d" % len(v[1])
    if v[0] == "S": return "block"
    return v[0]


def _cat_pinkey(n, t):
    if t == "internal:Compound":
        f_ = n.get("filename")
        if f_ and f_[0] == "str": return "compound:" + f_[1].lower()
    if t == "internal:TypeSelectByLabel":
        l_ = n.get("label")
        if l_ and l_[0] == "str": return "label:" + l_[1]
    return t


# ---------------------------------------------------------------------------------------------
# r191 graph editing: shader pin declarations, GraphDoc (add / connect / clone / check)
# ---------------------------------------------------------------------------------------------
# Mesh-type nodes number a shader's pins by rule (r191, 99.6% of 1.39M shader-pin uses in the
# corpus): pin = base + section + kind + pinId, with
#   base    9000 for mesh / material / particle nodes, 10000 for UI:Shader and UIPrefab:* nodes
#   section 0 for the pixel shader, 10000 for the vertex shader
#   kind    0 for a sampler (texture), 1000 for a value in `struct CustomData`
# e.g. px_character_gear `Detail Normal` sampler pinId 138 -> 9138, `Tint` pinId 106 -> 10106,
# vx_playershearing `Shearing` pinId 102 -> 20102, a vertex sampler pinId 175 -> 19175.
_SH_UI_TYPES = ("UI:Shader",)
_SH_VAL_RE = re.compile(r'^\s*(\w+)\s+(\w+)\s*<(.*)>\s*;')
_SH_SAMP_RE = re.compile(r'^\s*(MR_Sampler\w*)\s+(\w+)\s*:\s*\w+\s*(\{|<(.*)>\s*;)')


def _sh_attrs(a):
    a = re.sub(r'config\s*=\s*\{[^{}]*\}\s*,?', '', a)
    out = {}
    for m in re.finditer(r'(\w+)\s*=\s*("(?:[^"\\]|\\.)*"|[^,]+?)\s*(?:,|$)', a):
        v = m.group(2).strip()
        out[m.group(1)] = v[1:-1] if v.startswith('"') else v
    return out


def shader_pin_decls(text):
    """-> [{section, kind, type, name, label, default, pinId}] for every pin a .mshader declares."""
    out = []; depth = 0; section = None; pending = None; samp = None
    for line in text.split("\n"):
        st = line.strip()
        if depth == 0 and re.match(r'^[A-Za-z_]\w*$', st): pending = st
        if depth == 0 and st.startswith("{"): section = pending
        if samp is not None:
            m = re.match(r'^\s*texture\s*=\s*"([^"]*)"', line)
            if m: samp["default"] = m.group(1)
            if st.startswith("}"):
                at = _sh_attrs(st[st.find("<") + 1:st.rfind(">")]) if "<" in st else {}
                if "pinId" in at:
                    samp.update(label=at.get("label"), pinId=int(at["pinId"])); out.append(samp)
                samp = None
        else:
            m = _SH_SAMP_RE.match(line)
            if m:
                d = {"section": section, "kind": "sampler", "type": "texture", "name": m.group(2), "label": None, "default": None}
                if m.group(3) == "{": samp = d
                else:
                    at = _sh_attrs(m.group(4) or "")
                    if "pinId" in at: d.update(label=at.get("label"), pinId=int(at["pinId"])); out.append(d)
            else:
                m = _SH_VAL_RE.match(line)
                if m and "pinId" in m.group(3):
                    at = _sh_attrs(m.group(3))
                    try:
                        out.append({"section": section, "kind": "value", "type": m.group(1), "name": m.group(2),
                                    "label": at.get("label"), "default": at.get("default"), "pinId": int(at["pinId"])})
                    except ValueError:
                        pass
        depth += st.count("{") - st.count("}")
    return out


def _sh_valuetype(t):
    return {"float": "float", "float2": "float2", "float3": "float3", "float4": "float4", "int": "integer",
            "uint": "integer", "bool": "bool", "texture": "texture"}.get(t, t)


class GraphDoc:
    """An editable authored graph (the text form). Compiled files load as their authored copy.

    Ids are file-wide (nested group graphs share the counter); new nodes take lastNodeId + 1 and
    are appended with an explicit `[id]`, so the implicit `previous + 1` ids of the nodes already
    there never shift. Connection lines are kept in the file's order (by target pin)."""

    def __init__(self, text, path=None, compiled=False):
        self.path = path; self.compiled = compiled
        self.root = sjson_strict(text if text.endswith("\n") else text + "\n")
        self.shader_root = None

    @classmethod
    def load(cls, path):
        with open(path, "rb") as fh:
            raw = fh.read()
        return cls.from_bytes(raw, path)

    @classmethod
    def from_bytes(cls, raw, path=None):
        """a graph / BV2 document from its bytes (binary or text form); path is only remembered."""
        if raw[1:4] == b"BV2" or b"\x00" in raw[:64]:
            g = dw_load_bytes(raw, path); text = dw_document(g, dw_open(g))[0]
        else:
            text = raw.decode("utf-8", "surrogateescape")
        tree = sjson_strict(text if text.endswith("\n") else text + "\n")
        D = _bg_fields(tree)
        if "_OriginalState" in D:
            out = []; _sj_emit(D["_OriginalState"], 1, out)
            return cls("".join(out) + "\n", path, compiled=True)
        return cls(text, path)

    # -- text ---------------------------------------------------------------------------------
    def text(self):
        out = []; _sj_emit(self.root, 1, out); return "".join(out) + "\n"

    def canonical_ids(self):
        """writes a node's id as implicit (no `[id]`) where it is the previous id + 1, as the game's
        own files do. Ids do not change."""
        def walk(node, depth):
            if node is None or node[0] != "S" or depth > 12: return
            for k, v in node[1]:
                if k == ("k", "nodesById") and v and v[0] == "S":
                    prev = None; L = v[1]
                    for i, (kk, vv) in enumerate(L):
                        n = prev + 1 if kk is None and prev is not None else (int(kk[1]) if kk and kk[0] == "br" and _SJ_INT.match(kk[1]) else None)
                        if n is None: prev = None; continue
                        if kk is not None and prev is not None and n == prev + 1: L[i] = (None, vv)
                        prev = n
                        walk(vv, depth + 1)
                elif v and v[0] == "S":
                    walk(v, depth + 1)
        walk(self.root, 0)

    def save(self, path, canonical=True):
        if canonical: self.canonical_ids()
        t = self.text(); sjson_strict(t)
        with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            fh.write(t)
        return path

    # -- low level ----------------------------------------------------------------------------
    def _top(self, name):
        for k, v in self.root[1]:
            if k == ("k", name): return v
        return None

    def _set_top(self, name, val):
        L = self.root[1]
        for i, (k, v) in enumerate(L):
            if k == ("k", name): L[i] = (k, val); return
        L.append((("k", name), val)); L.sort(key=lambda kv: kv[0][1] if kv[0] else "")

    def _nodes_list(self):
        nb = self._top("nodesById"); return nb[1] if nb else []

    def _conns_list(self):
        cb = self._top("connectionsById")
        if cb is None:
            self._set_top("connectionsById", ("S", [])); cb = self._top("connectionsById")
        return cb[1]

    def _index(self):
        """id -> position in nodesById (top level). Kept between calls: every lookup used to read the
        whole list again, so drawing a big graph's panel took the square of its size. It is made
        again when the list is another one, its length changed, or a node was added or removed
        here (_gen); node() also checks the id it finds."""
        L = self._nodes_list()
        c = self.__dict__.get("_ix")
        if c is not None and c[0] is L and c[1] == len(L) and c[2] == self.__dict__.get("_gen", 0):
            return c[3]
        out = self._index_build(L)
        self._ix = (L, len(L), self.__dict__.get("_gen", 0), out)
        return out

    def _touch(self):
        self._gen = self.__dict__.get("_gen", 0) + 1

    def _index_build(self, L):
        out = {}; prev = -1
        for i, (k, v) in enumerate(L):
            if k is None: n = prev + 1
            elif k[0] == "br" and _SJ_INT.match(k[1]): n = int(k[1])
            else: continue
            out[n] = i; prev = n
        return out

    def all_ids(self):
        ids = []

        def walk(node, depth):
            if node is None or node[0] != "S" or depth > 12: return
            D = _bg_fields(node); nb = D.get("nodesById")
            if nb is not None and nb[0] == "S":
                for nid, n in _bk_nodes(nb).items():
                    ids.append(nid)
                    for f, v in n.items():
                        if v and v[0] == "S" and (f == "graph" or "nodesById" in _bg_fields(v)): walk(v, depth + 1)
            lc = D.get("locComp")
            if lc and lc[0] == "S":
                for _k, v_ in lc[1]:
                    if v_ and v_[0] == "S": walk(_bg_fields(v_).get("graph"), depth + 1)
        walk(self.root, 0)
        return ids

    def last_id(self):
        v = self._top("lastNodeId")
        try: return int(v[1])
        except (TypeError, ValueError, IndexError): return max(self.all_ids() or [0])

    def new_id(self):
        n = max([self.last_id()] + self.all_ids()) + 1
        self._set_top("lastNodeId", ("w", str(n)))
        return n

    def node(self, nid):
        i = self._index().get(nid)
        if i is None:
            return None
        L = self._nodes_list()
        k = L[i][0] if i < len(L) else ("?", "")
        if k is not None and k != ("br", str(nid)):   # (changed in a way the cache didn't see: read again)
            self._touch(); i = self._index().get(nid)
            if i is None:
                return None
        return _bg_fields(L[i][1])

    def type(self, nid):
        n = self.node(nid); return _bk_type(n) if n else None

    def ids(self):
        return sorted(self._index())

    def connections(self):
        out = []
        for _k, v in self._conns_list():
            if v and v[0] == "V" and len(v[1]) == 4:
                try: out.append(tuple(map(int, v[1])))
                except ValueError: pass
        return out

    def inputs(self, nid):
        return [(a, sp, dp) for a, sp, b, dp in self.connections() if b == nid]

    def outputs(self, nid):
        return [(sp, b, dp) for a, sp, b, dp in self.connections() if a == nid]

    # -- values -------------------------------------------------------------------------------
    @staticmethod
    def val(x, kind=None):
        """Python value -> tree value. kind 'file' makes a string an F"" path."""
        if isinstance(x, tuple) and x and x[0] in ("w", "str", "V", "S"): return x
        if isinstance(x, bool): return ("w", "true" if x else "false")
        if isinstance(x, int): return ("w", str(x))
        if isinstance(x, float): return ("w", GraphDoc._num(x))
        if isinstance(x, (list, tuple)): return ("V", [GraphDoc._num(float(q)) if not isinstance(q, str) else q for q in x])
        if isinstance(x, dict): return ("S", [(("k", k), GraphDoc.val(v)) for k, v in sorted(x.items())])
        if isinstance(x, str): return ("str", x, "F" if kind == "file" else "")
        raise TypeError(f"no SJSON form for {x!r}")

    @staticmethod
    def _num(f):
        if f == int(f) and abs(f) < 1e15: return str(int(f))
        r = repr(f); return r

    def set_field(self, nid, name, value, kind=None):
        self._fgen = self.__dict__.get("_fgen", 0) + 1     # (field values changed: indexes of them are stale)
        i = self._index()[nid]; k0, nd = self._nodes_list()[i]
        L = nd[1]; v = self.val(value, kind)
        for j, (k, _v) in enumerate(L):
            if k == ("k", name):
                if kind is None and _v and _v[0] == "str" and v[0] == "str": v = ("str", v[1], _v[2])
                L[j] = (k, v); return
        L.append((("k", name), v)); L.sort(key=lambda kv: kv[0][1] if kv[0] else "")

    # -- structure ----------------------------------------------------------------------------
    def add_node(self, type_, fields=None, kinds=None):
        nid = self.new_id(); kinds = kinds or {}
        items = [(("k", "type"), ("str", type_, ""))]
        for f, v in (fields or {}).items():
            items.append((("k", f), self.val(v, kinds.get(f))))
        items.sort(key=lambda kv: kv[0][1])
        self._nodes_list().append((("br", str(nid)), ("S", items)))
        self._touch()
        return nid

    def add_constant(self, value_type, value):
        kind = "file" if value_type == "texture" else None
        if isinstance(value, str) and value_type.startswith(("float", "integer")):
            value = ("V", value.split()) if " " in value.strip() else ("w", value.strip())
        if isinstance(value, str) and value_type == "bool": value = ("w", value)
        return self.add_node("native:Constant", {"value": value, "valueType": value_type}, {"value": kind})

    def connect(self, a, sp, b, dp):
        L = self._conns_list(); line = (None, ("V", [str(a), str(sp), str(b), str(dp)]))
        pos = len(L)
        for i, (_k, v) in enumerate(L):
            try:
                if int(v[1][3]) > dp: pos = i; break
            except (ValueError, IndexError, TypeError):
                continue
        L.insert(pos, line)

    def disconnect(self, a=None, sp=None, b=None, dp=None):
        L = self._conns_list(); keep = []; n = 0
        for kv in L:
            v = kv[1]
            try: c = tuple(map(int, v[1]))
            except (ValueError, TypeError): keep.append(kv); continue
            if all(w is None or w == x for w, x in zip((a, sp, b, dp), c)): n += 1
            else: keep.append(kv)
        L[:] = keep; return n

    def remove_node(self, nid, orphans=True):
        """removes a node and its connections; with orphans, also constants that fed only it."""
        feeders = [a for a, sp, dp in self.inputs(nid) if self.type(a) == "native:Constant"]
        self.disconnect(a=nid); self.disconnect(b=nid)
        L = self._nodes_list(); idx = self._index(); i = idx[nid]
        if i + 1 < len(L) and L[i + 1][0] is None:          # keep the next implicit id where it was
            L[i + 1] = (("br", str(nid + 1)), L[i + 1][1])
        del L[i]
        self._touch()
        removed = [nid]
        if orphans:
            for a in feeders:
                if a in self._index() and not self.outputs(a): removed += self.remove_node(a, False)
        return removed

    def clone(self, nid, constants=True, outputs=False):
        """copies a node. Constants feeding it are copied too (so they can be edited apart); every
        other input is wired from the same source. -> {old id: new id}."""
        import copy
        L = self._nodes_list(); idx = self._index()
        m = {}
        nn = self.new_id(); L.append((("br", str(nn)), copy.deepcopy(L[idx[nid]][1]))); m[nid] = nn; self._touch()
        for a, sp, dp in self.inputs(nid):
            src = a
            if constants and self.type(a) == "native:Constant":
                if a not in m:
                    na = self.new_id(); L.append((("br", str(na)), copy.deepcopy(L[self._index()[a]][1]))); m[a] = na; self._touch()
                src = m[a]
            self.connect(src, sp, nn, dp)
        if outputs:
            for sp, b, dp in self.outputs(nid): self.connect(nn, sp, b, dp)
        return m

    # -- shaders ------------------------------------------------------------------------------
    def _shader_text(self, rel):
        if not rel or not self.shader_root: return None
        cand = os.path.join(self.shader_root, rel)
        if os.path.exists(cand): return open(cand, encoding="utf-8", errors="replace").read()
        low = rel.replace("\\", "/").lower()
        if not hasattr(self, "_shidx"):
            self._shidx = {}
            for dp_, _d, fn in os.walk(self.shader_root):
                for f_ in fn:
                    if f_.lower().endswith(".mshader"):
                        q = os.path.join(dp_, f_); self._shidx[os.path.relpath(q, self.shader_root).replace("\\", "/").lower()] = q
        q = self._shidx.get(low)
        return open(q, encoding="utf-8", errors="replace").read() if q else None

    def shader_pins(self, nid):
        """-> {pin: decl} for the node's pixel and vertex shaders (decl adds 'shader', 'valueType')."""
        n = self.node(nid) or {}; t = _bk_type(n) or ""
        base = 10000 if (t in _SH_UI_TYPES or t.startswith("UIPrefab:")) else 9000
        out = {}
        for fld, sec in (("ShaderFile", 0), ("shader", 0), ("VertexShaderFile", 10000), ("vertexshader", 10000)):
            v = n.get(fld)
            if not v or v[0] != "str" or not v[1]: continue
            tx = self._shader_text(v[1])
            if tx is None: out[("missing", fld)] = {"shader": v[1]}; continue
            for d in shader_pin_decls(tx):
                if d["section"] not in ("pixel", "vertex"): continue
                off = base + (0 if d["section"] == "pixel" else 10000) + (0 if d["kind"] == "sampler" else 1000)
                out[off + d["pinId"]] = dict(d, shader=v[1], valueType=_sh_valuetype(d["type"]))
        return out

    def set_shader(self, nid, pixel=None, vertex=None, drop=False):
        """changes a mesh node's shaders. -> pins still wired that the new shaders do not declare
        (disconnected, and constants that fed only them removed, with drop)."""
        if pixel is not None: self.set_field(nid, "ShaderFile", pixel, "file")
        if vertex is not None: self.set_field(nid, "VertexShaderFile", vertex, "file")
        decl = self.shader_pins(nid)
        stale = [dp for a, sp, dp in self.inputs(nid) if dp >= 9000 and dp not in decl]
        if drop:
            for dp in stale:
                srcs = [a for a, sp, d in self.inputs(nid) if d == dp]
                self.disconnect(b=nid, dp=dp)
                for a in srcs:
                    if self.type(a) == "native:Constant" and not self.outputs(a): self.remove_node(a, False)
        return stale

    def expose_shader_pins(self, nid, pins=None):
        """adds a constant with the shader's default for each declared pin that nothing feeds."""
        have = {dp for a, sp, dp in self.inputs(nid)}; added = {}
        for pin, d in sorted((k, v) for k, v in self.shader_pins(nid).items() if isinstance(k, int)):
            if pin in have or (pins and pin not in pins) or d.get("default") is None: continue
            c = self.add_constant(d["valueType"], d["default"]); self.connect(c, 0, nid, pin); added[pin] = c
        return added

    # -- checks -------------------------------------------------------------------------------
    def check(self, catalog=None, known=None):
        """-> [(level, message)]: 'error' breaks the file, 'warn' is unusual for the game's own graphs."""
        R = []; ids = self.all_ids()
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup: R.append(("error", f"duplicate node ids {dup[:10]}"))
        if ids and self.last_id() < max(ids): R.append(("error", f"lastNodeId {self.last_id()} < highest id {max(ids)}"))
        top = set(self._index()); fed = {}
        for a, sp, b, dp in self.connections():
            for x in (a, b):
                if x not in top: R.append(("error", f"connection {a} {sp} {b} {dp}: node {x} is not in this graph"))
            fed.setdefault((b, dp), []).append(a)
        for (b, dp), srcs in fed.items():
            if len(srcs) > 1: R.append(("warn", f"node {b} pin {dp} has {len(srcs)} inputs {srcs}"))
        T = (catalog or {}).get("node_types", {})
        for nid in top:
            n = self.node(nid); t = _bk_type(n)
            sp_ = self.shader_pins(nid) if self.shader_root else {}
            for k in [k for k in sp_ if not isinstance(k, int)]:
                R.append(("warn", f"node {nid}: shader {sp_[k]['shader']} not found"))
            key = _cat_pinkey(n, t)
            for a, sp, dp in self.inputs(nid):
                if dp >= 9000 and sp_ and any(isinstance(k, int) for k in sp_):
                    d = sp_.get(dp)
                    if d is None:
                        R.append(("warn", f"node {nid} pin {dp}: not declared by its current shaders (in the game's files: a pin of an older shader version, probably ignored)"))
                    elif self.type(a) == "native:Constant":
                        vt = (self.node(a) or {}).get("valueType")
                        if vt and vt[0] == "str" and vt[1] != d["valueType"]:
                            R.append(("error", f"node {nid} pin {dp} ({d['label'] or d['name']}): constant {a} is {vt[1]}, the shader wants {d['valueType']}"))
                elif T and key in T and str(dp) not in T[key]["pins_in"]:
                    R.append(("warn", f"node {nid} ({key}) pin {dp}: never used as an input in the game's graphs"))
            if T and t in T:
                for f, v in n.items():
                    if f in ("type", "editorData"): continue
                    fs = T[t]["fields"].get(f)
                    if fs is None: R.append(("warn", f"node {nid} ({t}): field {f} never seen on this type"))
                    elif _cat_kind(v) not in fs["kinds"] and not ({_cat_kind(v)} <= {"int", "float"} and set(fs["kinds"]) & {"int", "float"}):
                        R.append(("warn", f"node {nid} ({t}): field {f} is {_cat_kind(v)}, the game uses {sorted(fs['kinds'])}"))
        if known is not None:
            for r_ in sorted(set(_UB_PATH_RE.findall(self.text()))):
                if r_.replace("\\", "/").lower() not in known: R.append(("warn", f"refers to {r_}, not in the extracted files"))
        return R


def _ge_known(root):
    known = set()
    for dp, _dn, fn in os.walk(root):
        rel = os.path.relpath(dp, root).replace("\\", "/").lower()
        for f_ in fn: known.add((rel + "/" + f_.lower()) if rel != "." else f_.lower())
    return known


# r138  bakescan — every baked file holds the authored graph and its compiled form; compare them
def _bk_val(v):
    if v is None: return None
    if v[0] == "w":
        try: return ("n", round(float(v[1].lstrip("l")), 5))
        except ValueError: return ("w", v[1])
    if v[0] == "str": return ("s", v[1].lower())
    if v[0] == "V":
        try: return ("v", tuple(round(float(x), 5) for x in v[1]))
        except ValueError: return ("v", tuple(v[1]))
    return ("b", repr(v)[:200])


def _bk_nodes(nb):
    out = {}; prev = -1
    for k, v in nb[1]:
        if k is None: n = prev + 1
        elif k[0] == "br" and _SJ_INT.match(k[1]): n = int(k[1])
        else: continue
        prev = n; out[n] = _bg_fields(v)
    return out


def _bk_type(n):
    t = n.get("type"); return t[1] if t and t[0] == "str" else None


def _bk_file(path):
    """-> None or the comparable parts of one baked file."""
    g = dw_load(path)
    tree = sjson_strict(dw_document(g, dw_open(g))[0])
    bg = baked_graph(tree)
    if bg is None: return None
    D = _bg_fields(tree); O = _bg_fields(D.get("_OriginalState") or ("S", []))
    N = _bk_nodes(O["nodesById"]) if O.get("nodesById", ("x",))[0] == "S" else {}
    cons = []; ctyp = []; exact = set()
    for cn in _bg_items(D["ConstantNodesData"]):
        f = _bg_fields(cn); cons.append(_bk_val(f.get("Data"))); t = f.get("Type"); ctyp.append(t[1] if t and t[0] == "str" else "?")
        exact.add(repr((f.get("Type"), f.get("Data"))))
    bg["exact_constants"] = len(exact)
    inc = {}
    cb = O.get("connectionsById")
    if cb and cb[0] == "S":
        for k, v in cb[1]:
            if v[0] == "V" and len(v[1]) == 4:
                try: a, sp, b, dp = map(int, v[1])
                except ValueError: continue
                inc.setdefault(b, {})[dp] = (a, sp)
    NS = [_bg_fields(x) for x in _bg_items(_bg_fields(D["ExecInfo"]).get("NodeStates") or ("S", []))]
    SG = []
    for r in _bg_items(D.get("SpecialGroupsData") or ("S", [])):
        try: SG.append([int(x[1]) for x in _bg_items(r)])
        except (ValueError, TypeError): SG.append(None)
    return D, bg, N, cons, ctyp, inc, NS, SG


def _bk_rows(bg, N, NS):
    """rows that carry the id of an authored node of the same type -> (row index, key)"""
    out = {}
    for k, r in enumerate(bg["rows"]):
        st = bg["states"][r[0]] if 0 <= r[0] < len(bg["states"]) else None
        if r[1] in N and _bk_type(N[r[1]]) == st and r[1] not in out:
            s_ = NS[r[0]]; cfg = None
            if "ShaderFile" in s_:
                a_ = s_.get("ShaderFile"); b_ = s_.get("VertexShaderFile")
                cfg = ((a_[1].lower() if a_ and a_[0] == "str" else ""), (b_[1].lower() if b_ and b_[0] == "str" else ""))
            out[r[1]] = (k, st, cfg)
    return out


# r141  twinscan — baked files whose authored graphs are (nearly) the same: what one authored
#        difference does to the compiled form
_TW_TAIL = re.compile(r'(_(?:[a-z]|[0-9]{1,3}|[a-z][0-9]|v[0-9]|[a-z]{2}))+$')


def _tw_kind(n):
    t = _bk_type(n) or "?"
    if t in ("internal:Compound", "internal:LocalCompound"):
        f = n.get("filename") or n.get("name")
        return "compound:" + (os.path.basename(f[1]).lower() if f and f[0] == "str" else "?")
    if t == "internal:TypeSelectByLabel":
        f = n.get("label")
        return "select:" + (f[1] if f and f[0] == "str" else "?")
    return t


def _tw_scopes(node, acc, depth=0):
    if node[0] != "S" or depth > 12: return
    D = _bg_fields(node)
    nb = D.get("nodesById"); cb = D.get("connectionsById")
    if nb is not None and nb[0] == "S":
        acc.append((_bk_nodes(nb), [tuple(v[1]) for k, v in (cb[1] if cb and cb[0] == "S" else []) if v[0] == "V"]))
    for k, v in node[1]:
        _tw_scopes(v, acc, depth + 1)


def _tw_key(path):
    import hashlib
    from collections import Counter
    try:
        got = _bk_file(path)
    except Exception:                                         # noqa: BLE001
        return None
    if got is None: return None
    D = got[0]
    acc = []; _tw_scopes(D.get("_OriginalState") or ("S", []), acc)
    h = hashlib.md5(); bag = Counter()
    for N, conns in acc:
        for nid in sorted(N):
            k = _tw_kind(N[nid]); h.update(("%d:%s;" % (nid, k)).encode("utf-8", "replace"))
            if k not in ("native:Constant", "internal:Comment"): bag[k] += 1
        for cn in sorted(conns): h.update((" ".join(cn) + ";").encode())
        h.update(b"|")
    hb = hashlib.md5(repr(sorted(bag.items())).encode("utf-8", "replace")).hexdigest()
    base = os.path.splitext(os.path.basename(path))[0].lower()
    stem = _TW_TAIL.sub("", base) or base
    return (path, h.hexdigest(), hb, os.path.dirname(path).lower() + "/" + stem + os.path.splitext(path)[1].lower())


def _tw_fields(n):
    return {k: repr(v) for k, v in n.items() if k not in ("editorData", "type")}


# r142  graphset — change the value of an authored constant in a baked graph, in both halves
#   rules used (twinscan, 1,481 same-wiring pairs): rows, pin kinds, slots and split do not depend
#   on values; a value matters only by being equal to another constant of the same type or not;
#   constants are numbered by the id of the first authored constant node that holds the value.
_GS_FLOATY = ("float", "float2", "float3", "float4")


def _gs_ftok(w):
    return w + ".0" if _SJ_INT.match(w) else w


def _gs_data(vnode, typ):
    """authored `value` -> the form it has in ConstantNodesData"""
    if typ in _GS_FLOATY:
        if vnode[0] == "w": return ("w", _gs_ftok(vnode[1]))
        if vnode[0] == "V":
            # r143: a float vector prints `.0` only when every component is whole (0.0 0.0 0.0, but 0.5 1 0)
            if all(_SJ_INT.match(x) for x in vnode[1]): return ("V", [x + ".0" for x in vnode[1]])
            return ("V", list(vnode[1]))
    return vnode


def _gs_find(node, name):
    for i, (k, v) in enumerate(node[1]):
        if k == ("k", name): return i
    return -1


def _gs_holders(orig):
    """(valueType, value) -> smallest id of an authored constant node holding it (all scopes)"""
    acc = []; _tw_scopes(orig, acc)
    h = {}
    for N, _c in acc:
        for nid, n in N.items():
            if _bk_type(n) == "native:Constant":
                vt = n.get("valueType")
                key = (vt[1] if vt and vt[0] == "str" else "?", _bk_val(_gs_data(n.get("value"), vt[1] if vt and vt[0] == "str" else "?") if n.get("value") is not None else None))
                if key not in h or nid < h[key]: h[key] = nid
    return h


def users_of(rows, nc):
    u = {}
    for k, r in enumerate(rows):
        for pos, x in enumerate(r[5:]):
            if x < nc: u.setdefault(x, set()).add((k, pos))
    return u


def _gs_set_authored(nbn, nid, newval):
    prev = -1
    for e_i, (k_, v_) in enumerate(nbn[1]):
        cur = prev + 1 if k_ is None else (int(k_[1]) if k_[0] == "br" and _SJ_INT.match(k_[1]) else None)
        if cur is None: continue
        prev = cur
        if cur == nid:
            vi = _gs_find(v_, "value")
            v_[1][vi] = (v_[1][vi][0], newval)
            return


def graph_set_tree(tree, edits, PT, renumber=False, byvalue=False):
    """edits: [(constant node id, new value node)]. Changes `tree` in place. -> list of
    (node id, outcome) where outcome starts with 'in place', 'merged', 'repointed', 'split' or 'not done:'."""
    res = []
    for nid, newval in edits:
        res.append((nid, _gs_one_edit(tree, nid, newval, PT, renumber, byvalue)))
    return res


def _gs_one_edit(tree, nid, newval, PT, renumber=False, byvalue=False):
    D = _bg_fields(tree)
    bg = baked_graph(tree)
    if bg is None: return "not done: not a baked graph"
    oi = _gs_find(tree, "_OriginalState")
    if oi < 0: return "not done: no _OriginalState"
    orig = tree[1][oi][1]
    O = _bg_fields(orig)
    nbn = O.get("nodesById")
    N = _bk_nodes(nbn)
    n = N.get(nid)
    if n is None or _bk_type(n) != "native:Constant": return "not done: node %s is not a top-level native:Constant" % nid
    vt = n.get("valueType"); typ = vt[1] if vt and vt[0] == "str" else "?"
    old = n.get("value")
    if old is None: return "not done: constant has no value"
    cons_nodes = _bg_items(D["ConstantNodesData"])
    ctyp = []; cval = []
    for cn in cons_nodes:
        f = _bg_fields(cn); t_ = f.get("Type"); ctyp.append(t_[1] if t_ and t_[0] == "str" else "?"); cval.append(_bk_val(f.get("Data")))
    nc = len(cons_nodes)
    rows = bg["rows"]
    NS = [_bg_fields(x) for x in _bg_items(_bg_fields(D["ExecInfo"]).get("NodeStates") or ("S", []))]
    byid = _bk_rows(bg, N, NS)
    pins = []; why = None
    cb = O.get("connectionsById")
    for k_, v_ in (cb[1] if cb and cb[0] == "S" else []):
        if v_[0] == "V" and len(v_[1]) == 4 and int(v_[1][0]) == nid:
            m_, dp = int(v_[1][2]), int(v_[1][3])
            if m_ not in byid: why = "its consumer has no row of its own"; break
            k, st, cfg = byid[m_]
            pos = shader_pin_pos(st, cfg, dp) if (cfg and dp >= 9000) else None
            if pos is None: pos = PT.get(st, {}).get(str(dp))
            if pos is None and cfg: pos = PT.get(st + " | " + cfg[0] + " | " + cfg[1], {}).get(str(dp))
            if pos is None: pos = setting_pin_pos(st, NS[rows[k][0]], dp)
            if pos is None: pos = _PINS3.get(st, {}).get(str(dp))
            if pos is None: pos = _PINS4.get(st + (" | " + cfg[0] + " | " + cfg[1] if (cfg and dp >= 9000) else ""), {}).get(str(dp))
            if pos is None: why = "its consumer's pin is not in the pin table"; break
            if 5 + pos >= len(rows[k]): why = "pin position outside the row"; break
            pins.append((k, pos))
    oldkey = (typ, _bk_val(_gs_data(old, typ)))
    newdata = _gs_data(newval, typ)
    newkey = (typ, _bk_val(newdata))
    if why is None and not pins: why = "the constant feeds nothing at top level"
    if why is None:
        idxs = {rows[k][5 + pos] for k, pos in pins}
        if len(idxs) != 1: return "not done: its pins hold different things"
        i = idxs.pop()
        if not (0 <= i < nc): return "not done: its pin holds a value slot, not a constant"
        if ctyp[i] != typ: return "not done: the constant at its pin has type %s, the node %s" % (ctyp[i], typ)
    else:
        # r143: no pin position. If this node is the only authored constant with its value, exactly one
        # baked constant holds that value and the new value is not there yet, the constant can only be this one.
        if not byvalue:
            return "not done: " + why + " (--by-value changes the one constant holding this value; 93 of 98 such replays matched the game)"
        same = [q for q in range(nc) if ctyp[q] == typ and cval[q] == oldkey[1]]
        n_hold = 0
        acc_ = []; _tw_scopes(orig, acc_)
        for N_, _c in acc_:
            for q_, n_ in N_.items():
                if _bk_type(n_) == "native:Constant":
                    vt_ = n_.get("valueType"); t2 = vt_[1] if vt_ and vt_[0] == "str" else "?"
                    if n_.get("value") is not None and (t2, _bk_val(_gs_data(n_.get("value"), t2))) == oldkey: n_hold += 1
        if len(same) == 1 and n_hold == 1 and not any(ctyp[q] == typ and cval[q] == newkey[1] for q in range(nc)):
            i = same[0]
            di = _gs_find(cons_nodes[i], "Data")
            cons_nodes[i][1][di] = (cons_nodes[i][1][di][0], newdata)
            _gs_set_authored(nbn, nid, newval)
            return "in place by value (constant %d; %s)" % (i, why)
        return "not done: " + why
    if newkey == (ctyp[i], cval[i]):
        if repr(_bg_fields(cons_nodes[i]).get("Data")) != repr(newdata) and users_of(rows, nc).get(i, set()) == set(pins):
            di = _gs_find(cons_nodes[i], "Data")
            cons_nodes[i][1][di] = (cons_nodes[i][1][di][0], newdata)
            _gs_set_authored(nbn, nid, newval)
            return "in place (constant %d, same value written differently)" % i
        return "not done: that is already its value"
    users = {}
    for k, r in enumerate(rows):
        for pos, x in enumerate(r[5:]):
            if x < nc: users.setdefault(x, set()).add((k, pos))
    j = None
    for q in range(nc):
        if q != i and ctyp[q] == typ and cval[q] == newkey[1]: j = q; break
    mine = set(pins)
    sole = users.get(i, set()) == mine
    if not (sole and j is None) and not renumber:
        return ("not done: needs renumbering - " + ("the value already exists as constant %d" % j if j is not None else
                "constant %d is shared with other pins" % i) + " (--renumber does it; 59 of 86 such replays matched the game)")
    # write the authored value first: holders are then computed for the edited graph
    _gs_set_authored(nbn, nid, newval)
    hold = _gs_holders(orig)
    order = [{"node": cons_nodes[q], "old": q, "key": (ctyp[q], cval[q])} for q in range(nc)]
    repoint = None

    def place(obj):
        h = hold.get(obj["key"])
        if obj in order: order.remove(obj)
        if h is None:
            order.append(obj); return
        for p_, o_ in enumerate(order):
            ho = hold.get(o_["key"])
            if ho is not None and ho > h:
                order.insert(p_, obj); return
        order.append(obj)

    if sole and j is None:
        di = _gs_find(cons_nodes[i], "Data")
        cons_nodes[i][1][di] = (cons_nodes[i][1][di][0], newdata)
        return "in place (constant %d)" % i
    if j is not None:
        repoint = order[j]
        if sole:
            dead = order[i]; order.remove(dead); what = "merged into constant %d (constant %d removed)" % (j, i)
        else:
            what = "repointed to constant %d (constant %d stays for its other pins)" % (j, i)
            if hold.get(order[i]["key"]) is not None: place(order[i])
        if hold.get(repoint["key"]) == nid: place(repoint)
    else:
        newc = ("S", [(("k", "Data"), newdata), (("k", "Type"), ("str", typ, ""))])
        fo = _bg_fields(cons_nodes[i])
        newc = ("S", [(k_, (newdata if k_ == ("k", "Data") else v_)) for k_, v_ in cons_nodes[i][1]])
        repoint = {"node": newc, "old": None, "key": newkey}
        keep = order[i]
        place(repoint)
        if hold.get(keep["key"]) is not None: place(keep)
        what = "split: new constant for this value (constant %d stays for its other pins)" % i
    nn = len(order)
    perm = {o_["old"]: q for q, o_ in enumerate(order) if o_["old"] is not None}
    tgt = order.index(repoint)
    delta = nn - nc
    # rewrite the rows
    ei = _gs_find(tree, "ExecInfo"); E = tree[1][ei][1]
    rk = 0
    for e_i, (k_, v_) in enumerate(E[1]):
        it = _bg_items(v_)
        if not (k_ is None and v_[0] == "S" and it and all(x[0] == "w" and _SJ_INT.match(x[1]) for x in it)): continue
        r = rows[rk]; out = list(r[:5])
        for pos, x in enumerate(r[5:]):
            if x == 65535: out.append(x)
            elif x < nc: out.append(tgt if (rk, pos) in mine else perm[x])
            else: out.append(x + delta)
        E[1][e_i] = (k_, ("S", [(None, ("w", str(x))) for x in out]))
        rk += 1
    ci = _gs_find(tree, "ConstantNodesData")
    tree[1][ci] = (tree[1][ci][0], ("S", [(None, o_["node"]) for o_ in order]))
    if delta:
        ii = _gs_find(tree, "ImpulseDataStart")
        if ii >= 0: tree[1][ii] = (tree[1][ii][0], ("w", str(int(tree[1][ii][1][1]) + delta)))
        si = _gs_find(tree, "SpecialGroupsData")
        if si >= 0:
            SG = tree[1][si][1]
            for e_i, (k_, v_) in enumerate(SG[1]):
                if v_[0] == "S":
                    SG[1][e_i] = (k_, ("S", [(kk, ("w", str(int(w_[1]) - delta)) if (w_[0] == "w" and _SJ_INT.match(w_[1]) and int(w_[1]) > 60000) else w_)
                                           for kk, w_ in v_[1]]))
    return what


def _gs_load(path):
    with open(path, "rb") as fh:
        head = fh.read(64)
    if b"\x00" in head:
        g = dw_load(path); return dw_document(g, dw_open(g))[0], True
    with open(path, encoding="utf-8", errors="surrogateescape", newline="") as fh:
        return fh.read(), False


def graph_set(path, assigns, pins, out=None, renumber=False, byvalue=False):
    """`graphset`: assigns = ["<constant node id>=<value>" | "<node id>:<pin id>=<value>", ...]"""
    if not os.path.isfile(pins):
        print(f"pin table {pins} not found - it is the second file `bakescan` writes (python3 ffbv2.py bakescan bv2_all.txt)"); return None
    text, isbin = _gs_load(path)
    tree = sjson_strict(text)
    with open(pins) as fh:
        PT = json.load(fh).get("types", {}); shrule_load(pins)
    D = _bg_fields(tree)
    if "ExecInfo" not in D:
        print(f"{path}: plain graph - edit the value in its _text copy and use `compile`; graphset is for baked graphs"); return None
    O = _bg_fields(D["_OriginalState"])
    conn = {}
    cb = O.get("connectionsById")
    for k_, v_ in (cb[1] if cb and cb[0] == "S" else []):
        if v_[0] == "V" and len(v_[1]) == 4: conn[(int(v_[1][2]), int(v_[1][3]))] = int(v_[1][0])
    edits = []
    for a in assigns:
        lhs, _, rhs = a.partition("=")
        if ":" in lhs:
            m_, dp = lhs.split(":"); src = conn.get((int(m_), int(dp)))
            if src is None:
                print(f"  {lhs}: no connection into pin {dp} of node {m_}"); continue
        else:
            src = int(lhs)
        v = sjson_strict("{\n\tv = %s,\n}\n" % rhs)[1][0][1]
        edits.append((src, v))
    res = graph_set_tree(tree, edits, PT, renumber, byvalue)
    for nid, what in res: print(f"  constant node {nid}: {what}")
    if not any(not w.startswith("not done") for _, w in res):
        print("nothing changed; no file written"); return None
    bg = baked_graph(tree)
    if bg["bad"]:
        print("  the result breaks the baked-table rules - not written:", bg["bad"][:3]); return None
    o_ = []; _sj_emit(tree, 1, o_); ntext = "".join(o_) + "\n"
    data, n = sj_compile(ntext)
    out = out or (os.path.splitext(path)[0] + ".edited" + (os.path.splitext(path)[1] if isbin else ".mgraphobject"))
    with open(out, "wb") as fh: fh.write(data)
    g2 = dw_load(out); back = dw_document(g2, dw_open(g2))[0]
    print(f"{path} -> {out} ({len(data)} bytes); reads back {'identical' if back.rstrip() == ntext.rstrip() else 'DIFFERENT - do not use'}; baked tables consistent")
    return out


def _gs_tables(tree):
    D = _bg_fields(tree); bg = baked_graph(tree)
    cons = [repr((_bg_fields(c).get("Type"), _bg_fields(c).get("Data"))) for c in _bg_items(D["ConstantNodesData"])]
    sg = repr(D.get("SpecialGroupsData"))
    return {"constants": cons, "rows": bg["rows"], "impulse": repr(D.get("ImpulseDataStart")), "groups": sg}


_GS_PT = {}


def _gs_init(pt):
    global _GS_PT
    _GS_PT = pt


def _gs_replay(arg):
    """twin replay: give A the constant values of its twin B with graphset, compare with B."""
    from collections import Counter
    pa, pb = arg
    c = Counter(); sample = None
    try:
        ta = sjson_strict(_gs_load(pa)[0]); tb = sjson_strict(_gs_load(pb)[0])
        NA = _bk_nodes(_bg_fields(_bg_fields(ta)["_OriginalState"])["nodesById"])
        NB = _bk_nodes(_bg_fields(_bg_fields(tb)["_OriginalState"])["nodesById"])
    except Exception:                                         # noqa: BLE001
        return None
    if set(NA) != set(NB): return None
    edits = []
    for i in sorted(NA):
        if _bk_type(NA[i]) == "native:Constant" and _bk_type(NB[i]) == "native:Constant":
            if repr(NA[i].get("valueType")) != repr(NB[i].get("valueType")): return None
            if _bk_val(NA[i].get("value")) != _bk_val(NB[i].get("value")) or (NA[i].get("value") or ("x",))[0] == "str" and repr(NA[i].get("value")) != repr(NB[i].get("value")):
                edits.append((i, NB[i].get("value")))
        elif _tw_fields(NA[i]) != _tw_fields(NB[i]) or _tw_kind(NA[i]) != _tw_kind(NB[i]):
            return None                                        # settings differ too: not a clean test
    if not edits or len(edits) > 40: return None
    want = _gs_tables(tb)
    if _gs_tables(ta)["rows"] is None: return None
    try:
        res = graph_set_tree(ta, edits, _GS_PT, True, True)
    except Exception as e:                                    # noqa: BLE001
        c[("replay", "error", repr(e)[:60])] += 1
        return c, None
    def kind_(w):
        if w.startswith("not done"): return "not done"
        if w.startswith("in place by value"): return "by-value"
        if w.startswith("in place"): return "in-place"
        return w.split(" ")[0].rstrip(":")
    kinds = sorted({kind_(w) for _, w in res})
    for _, w in res:
        c[("edit", kind_(w) if not w.startswith("not done") else re.sub(r"\d+", "N", w)[:80])] += 1
    if "not done" in kinds:
        c[("pair", "some edit could not be placed", "-")] += 1
        return c, None
    mix = "+".join(kinds)
    got = _gs_tables(ta)
    diff = [k for k in ("rows", "constants", "impulse", "groups") if got[k] != want[k]]
    c[("pair", mix, "identical to the twin" if not diff else "differs in: " + ", ".join(diff))] += 1
    if diff:
        if diff == ["constants"] and len(got["constants"]) == len(want["constants"]):
            sv = sorted(got["constants"]) == sorted(want["constants"])
            c[("constants differ", mix, "same set, other order" if sv else "other values (text form or rounding)")] += 1
            if not sv:
                for x, y in zip(got["constants"], want["constants"]):
                    if x != y: sample = [os.path.basename(pa), os.path.basename(pb), mix, x[:120], y[:120]]; break
        elif sample is None:
            sample = [os.path.basename(pa), os.path.basename(pb), mix, diff, len(got["constants"]), len(want["constants"]), got["groups"][-70:], want["groups"][-70:]]
    return c, sample


def graph_set_test(manifest, pins, workers=4, out="ffbv2_graphset_test.json", max_pairs=20000):
    if not os.path.isfile(pins):
        print(f"pin table {pins} not found - it is the second file `bakescan` writes (python3 ffbv2.py bakescan bv2_all.txt)"); return None
    """Checks graphset against the game's own files: every pair of baked files with the same wiring
    that differs only in constants is replayed (A + the values of B must give the tables of B)."""
    from collections import Counter, defaultdict
    from concurrent.futures import ProcessPoolExecutor
    t0 = time.time()
    with open(pins) as fh:
        PT = json.load(fh).get("types", {}); shrule_load(pins)
    paths = [l.strip() for l in open(manifest) if l.strip().lower().endswith((".mgraphobject", ".mparticles"))]
    by_topo = defaultdict(list)
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for n, r in enumerate(ex.map(_tw_key, paths, chunksize=32), 1):
            if n % 5000 == 0: print(f"  keys: {n}/{len(paths)}  [{round(time.time() - t0)}s]", flush=True)
            if r is not None: by_topo[r[1]].append(r[0])
    pairs = []
    for ps in by_topo.values():
        ps.sort()
        for i in range(len(ps) - 1):
            pairs.append((ps[i], ps[i + 1])); pairs.append((ps[i + 1], ps[i]))
            if i + 2 < len(ps): pairs.append((ps[i], ps[i + 2]))
    pairs = pairs[:max_pairs]
    tot = Counter(); samples = []; used = 0
    with ProcessPoolExecutor(max_workers=workers, initializer=_gs_init, initargs=(PT,)) as ex:
        for r in ex.map(_gs_replay, pairs, chunksize=8):
            if r is None: continue
            used += 1; tot.update(r[0])
            if r[1] is not None and len(samples) < 80: samples.append(r[1])
    rep = {"build": FFBV2_BUILD, "pairs_tried": len(pairs), "pairs_that_differ_only_in_constants": used, "seconds": round(time.time() - t0),
           "pairs": sorted([[k[1], k[2], v] for k, v in tot.items() if k[0] == "pair"], key=lambda q: -q[2]),
           "edits": sorted([[k[1], v] for k, v in tot.items() if k[0] == "edit"], key=lambda q: -q[1]),
           "constants_differ": sorted([[k[1], k[2], v] for k, v in tot.items() if k[0] == "constants differ"], key=lambda q: -q[2]),
           "errors": sorted([[k[2], v] for k, v in tot.items() if k[0] == "replay"], key=lambda q: -q[1]),
           "samples": samples}
    with open(out, "w") as fh:
        json.dump(rep, fh, indent=1)
    print(f"graphset test -> {out}: {used} pairs replayed, {rep['seconds']} s")
    simple = sum(r_[2] for r_ in rep["pairs"] if set(r_[0].split("+")) <= {"in-place", "by-value"})
    simple_ok = sum(r_[2] for r_ in rep["pairs"] if set(r_[0].split("+")) <= {"in-place", "by-value"} and r_[1].startswith("identical"))
    ren = sum(r_[2] for r_ in rep["pairs"] if not set(r_[0].split("+")) <= {"in-place", "by-value"} and r_[0] != "some edit could not be placed")
    ren_ok = sum(r_[2] for r_ in rep["pairs"] if not set(r_[0].split("+")) <= {"in-place", "by-value"} and r_[1].startswith("identical"))
    rep["summary"] = {"in-place pairs": simple, "identical": simple_ok, "pairs needing renumbering": ren, "identical ": ren_ok}
    with open(out, "w") as fh:
        json.dump(rep, fh, indent=1)
    print(f"  in-place edits only: {simple_ok} of {simple} pairs identical to the game's twin; with renumbering: {ren_ok} of {ren}")
    for row in rep["pairs"][:14]: print(f"  {row[2]:>6}  {row[0]:<28} {row[1]}")
    return rep


# r146  shader pins by rule (gapscan S): position in the row of a mesh node =
#   base + [pixel textures by MR_Texture index] [vertex textures] [pixel constants, declared order] [vertex constants]
_SHRULE = {}


def shrule_load(pins_path):
    """reads ffbv2_gapscan_shaders.json from the folder of the pin table, when it is there"""
    global _SHRULE
    p_ = os.path.join(os.path.dirname(os.path.abspath(pins_path)), "ffbv2_gapscan_shaders.json")
    if not os.path.isfile(p_): return False
    with open(p_) as fh:
        _SHRULE = json.load(fh)
    p4 = os.path.join(os.path.dirname(p_), "ffbv2_roundscan_pins.json")
    if os.path.isfile(p4):
        with open(p4) as fh:
            for k_, v_ in json.load(fh).get("types", {}).items(): _PINS4.setdefault(k_, {}).update(v_)
    p3 = os.path.join(os.path.dirname(p_), "ffbv2_closescan_pins.json")
    if os.path.isfile(p3):
        with open(p3) as fh:
            _PINS3.update(json.load(fh).get("types", {}))
    p2 = os.path.join(os.path.dirname(p_), "ffbv2_gapscan_pins2.json")
    if os.path.isfile(p2):
        with open(p2) as fh:
            _PINS2.update(json.load(fh).get("types", {}))
    return True


_PINS2 = {}
_PINS3 = {}
_PINS4 = {}


def setting_pin_pos(st, s_, dp):
    """row position of a pin that moves with a file-valued setting of its node (gapscan P)"""
    if not _PINS2: return None
    for f_, v_ in s_.items():
        if v_ and v_[0] == "str" and v_[1]:
            pos = _PINS2.get(st + " | " + f_ + "=" + v_[1].lower(), {}).get(str(dp))
            if pos is not None: return pos
    return None


def shader_pin_pos(st, cfg, dp):
    """row position of shader pin dp, or None when the rule has nothing to say"""
    if not _SHRULE or not cfg or dp < 9000: return None
    b = _SHRULE.get("base", {}).get(st); SH = _SHRULE.get("shaders", {})
    if b is None or cfg[0] not in SH or (cfg[1] and cfg[1] not in SH): return None
    d = SH[cfg[0]]["pins"]; v = SH[cfg[1]]["pins"] if cfg[1] else []
    pt = [x for x in d if x[3] is not None]; pc = [x[2] for x in d if x[3] is None]
    vt = sorted([x for x in v if x[3] is not None], key=lambda x: x[3]); vc = [x[2] for x in v if x[3] is None]
    if dp < 10000:
        for x in pt:
            if x[2] == dp - 9000: return b + x[3]
    elif dp < 19000:
        if dp - 10000 in pc: return b + len(pt) + len(vt) + pc.index(dp - 10000)
    elif dp < 20000:
        for i_, x in enumerate(vt):
            if x[2] == dp - 19000: return b + len(pt) + i_
    elif dp - 20000 in vc:
        return b + len(pt) + len(vt) + len(pc) + vc.index(dp - 20000)
    return None


def shader_pin_map(st, cfg):
    """position -> pin id for every declared pin of the two shaders"""
    out = {}
    if not _SHRULE or not cfg: return out
    SH = _SHRULE.get("shaders", {})
    for sh, offs in ((cfg[0], (9000, 10000)), (cfg[1], (19000, 20000))):
        for x in SH.get(sh, {}).get("pins", []):
            dp = x[2] + (offs[0] if x[3] is not None else offs[1]); pos = shader_pin_pos(st, cfg, dp)
            if pos is not None: out.setdefault(pos, str(dp))
    return out


_SHADER_PIN_RX = re.compile(r"(\w+)\s+(\w+)\s*(?::\s*\w+\s*)?<([^>]*)>")
def shader_interpolators(text):
    """r181: the CustomInterpolators a text .mshader declares, in declaration order: [(type, name, pinId, default, label)].
    A DrawParticles row reads one hlsl:<type> value per interpolator, in this order, at the end of its hlsl reads
    (291 of 305 DrawParticles nodes checked; the 14 others have one extra slot)."""
    m = re.search(r"struct CustomInterpolators \{(.*?)\};", text, re.S)
    out = []
    if m:
        for mm in _SHADER_PIN_RX.finditer(m.group(1)):
            at = mm.group(3)
            pid = re.search(r"pinId = (\d+)", at); dfl = re.search(r"default = ([^,>]*)", at); lab = re.search(r'label = "([^"]*)"', at)
            out.append((mm.group(1), mm.group(2), int(pid.group(1)) if pid else None,
                        dfl.group(1).strip() if dfl else None, lab.group(1) if lab else None))
    return out


# r160  foldscan — constant folding and value normalisation (the dominant constant-order gap), plus the exe registry
#   N  value normalisation: numbers parsed to float32 on both sides (authored `0` and baked `0.0`, `-0` and `0` agree),
#      so gradient / float-curve / matrix holders match their table entries instead of looking re-encoded
#   F  folding: TypeSelectByLabel nodes whose inputs are all constants (or folded) are evaluated; each table entry with
#      no holder is checked against the candidates; then the order is graded with folded results at the node's key
#   E3 exe: the label -> node type registry (TypeSelect resolution), parsed from the strings
#   E4 exe: every string mentioning SpecialGroup / GroupInfo, with context (filler)
import struct as _struct


def lint_cli(path, ext=None, out=None, limit=60, schema=None, target="binary", nodes=None):
    from collections import Counter
    if not os.path.isfile(path):
        print(f"lint: no such file: {path}\n"
              f"      give it an SJSON text file, e.g. one written by:  python3 ffbv2.py doc <binary> -o out_text.<ext>")
        return [("fix", "", "file not found")]
    text = open(path, encoding="utf-8", errors="surrogateescape").read()
    sch = None
    cands = [schema] if schema else ["ffbv2_schema.json", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffbv2_schema.json")]
    for sp in cands:
        if sp and os.path.isfile(sp):
            with open(sp) as fh:
                sch = json.load(fh)
            print(f"lint: per-type schema {sp} ({len(sch.get('types', {}))} block types)")
            break
    else:
        if schema: print(f"lint: schema file not found: {schema}")
        else: print("lint: no ffbv2_schema.json here - checking by field name only (run closeout to make it)")
    if target == "text" and not (sch or {}).get("text_types"):
        print("lint: --text needs an ffbv2_schema.json written by closeout r122 or later")
    nt = None
    npins = None
    for c_ in ("ffbv2_pins_seen.json", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffbv2_pins_seen.json")):
        if os.path.isfile(c_):
            with open(c_) as fh:
                seen_ = json.load(fh).get("types", {})
            npins = dict(npins or {})
            for t_, e_ in seen_.items():
                old_ = npins.get(t_) or {"in_pins": [], "out_pins": []}
                npins[t_] = {"in_pins": sorted(set(old_.get("in_pins", [])) | set(e_.get("in_pins", []))),
                             "out_pins": sorted(set(old_.get("out_pins", [])) | set(e_.get("out_pins", [])))}
            print(f"lint: pins seen in the game's graphs for {len(seen_)} node types from {c_}")
            break
    res = sj_lint(text, ext, sch, target, nt, npins)
    c = Counter(sev for sev, _, _ in res)
    print(f"{path}: {c.get('fix', 0)} to fix, {c.get('note', 0)} notes")
    by = Counter((sev, msg) for sev, _, msg in res)
    shown = 0
    for sev in ("fix", "note"):
        for (sv, msg), n in by.most_common():
            if sv != sev: continue
            first = next(p for s2, p, m2 in res if s2 == sev and m2 == msg)
            if shown < limit:
                print(f"  [{sev}] {first}" + (f"  (+{n - 1} more)" if n > 1 else "") + f"\n        {msg}")
                shown += 1
    if out:
        with open(out, "w") as fh:
            json.dump({"build": FFBV2_BUILD, "file": path, "counts": dict(c),
                       "findings": [list(r) for r in res[:20000]]}, fh, indent=1)
    return res



# ---------------------------------------------------------------------------------------------
# r120  text layer containers: unpack / pack / check
#   layerdata.mlayer (text form) = header document + NUL + cell documents back to back; the
#   header's content.quadTreeHeader lists each cell's byte offset and size. Editing a cell
#   changes its size, so the table has to be rebuilt: that is what `layerpack` does.
# ---------------------------------------------------------------------------------------------
class LayerError(ValueError):
    pass


def _ly_decode(b):
    try:
        return b.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return b.decode("latin1"), "latin1"


def _ly_child(node, name):
    if node is None or node[0] != "S":
        return None
    for k, v in node[1]:
        if k == ("k", name):
            return v
    return None


def layer_split(raw):
    """-> (header_bytes, [(cell_id, bytes)] in body order). Raises LayerError."""
    if raw[:4] == b"\xffBV2":
        raise LayerError("this is a binary (BV2) file, not a text layer")
    nul = raw.find(b"\x00")
    if raw[:1] != b"{" or nul < 0:
        raise LayerError("not a text layer container (no header + NUL)")
    head, body = raw[:nul], raw[nul + 1:]
    tree = sjson_strict(_ly_decode(head)[0])
    q = _ly_child(_ly_child(tree, "content"), "quadTreeHeader")
    if q is None or q[0] != "S":
        raise LayerError("header has no content.quadTreeHeader table")
    rows = []; prev = -1
    for k, v in q[1]:
        off, size = _ly_child(v, "offset"), _ly_child(v, "size")
        if off is None or size is None:
            raise LayerError("table entry without offset/size")
        cid = prev + 1 if k is None else int(k[1])
        rows.append((cid, int(off[1]), int(size[1]))); prev = cid
    rows.sort(key=lambda r: r[1])
    pos = 0; cells = []
    for cid, off, size in rows:
        if off != pos or off + size > len(body):
            raise LayerError("cells do not tile the body (cell %d at %d, expected %d)" % (cid, off, pos))
        cells.append((cid, body[off:off + size])); pos = off + size
    if pos != len(body):
        raise LayerError("%d bytes after the last cell" % (len(body) - pos))
    return head, cells


def layer_build(head, cells):
    """header bytes (its old table is replaced) + [(cell_id, bytes)] in body order -> file bytes."""
    text, enc = _ly_decode(head)
    tree = sjson_strict(text)
    content = _ly_child(tree, "content")
    q = _ly_child(content, "quadTreeHeader")
    if q is None or q[0] != "S":
        raise LayerError("header has no content.quadTreeHeader table")
    ids = [c for c, _ in cells]
    if len(set(ids)) != len(ids):
        raise LayerError("duplicate cell id")
    where = {}; pos = 0
    for cid, b in cells:
        where[cid] = (pos, len(b)); pos += len(b)
    ents = []; prev = -1
    for cid in sorted(where):
        off, size = where[cid]
        node = ("S", [(("k", "offset"), ("w", str(off))), (("k", "size"), ("w", str(size)))])
        ents.append((None if cid == prev + 1 else ("br", str(cid)), node)); prev = cid
    q[1][:] = ents
    o = []
    _sj_emit(tree, 1, o)
    return ("".join(o) + "\n").encode(enc) + b"\x00" + b"".join(b for _, b in cells)


def layer_unpack(path, outdir=None):
    raw = open(path, "rb").read()
    head, cells = layer_split(raw)
    outdir = outdir or (path + ".cells")
    os.makedirs(outdir, exist_ok=True)
    with open(os.path.join(outdir, "header.txt"), "wb") as fh:
        fh.write(head)
    for cid, b in cells:
        with open(os.path.join(outdir, "cell_%d.txt" % cid), "wb") as fh:
            fh.write(b + b"\n")
    with open(os.path.join(outdir, "order.txt"), "w") as fh:
        fh.write("".join("%d\n" % c for c, _ in cells))
    same = layer_build(head, cells) == raw
    print(f"{path}: header + {len(cells)} cells -> {outdir}/")
    print("  repacking these files unchanged gives the original " + ("byte for byte" if same else "with DIFFERENCES (see layercheck)"))
    return outdir


_LY_AABB_LINE = re.compile(rb"(\n\t*aabb(max|min) = )(\S+) (\S+) ([^\s,]+)")


def _ly_grow_bounds(head, cells):
    """r128: the header box only ever grows, to hold every top-level entity's sphere."""
    lo = [1e30] * 3; hi = [-1e30] * 3; n = 0
    for _, b in cells:
        t = "\n" + b.decode("latin1")[1:]
        for m in _CV_ENT.finditer(t):
            e = "\n" + m.group(1)
            mm = _CV_MAT.search(e)
            if not mm:
                continue
            try:
                p = [float(mm.group(i).split()[3]) for i in (1, 2, 3)]
                rr = _CV_RAD.search(e); r = float(rr.group(1)) if rr else 0.0
            except (ValueError, IndexError):
                continue
            n += 1
            for i in range(3):
                lo[i] = min(lo[i], p[i] - r); hi[i] = max(hi[i], p[i] + r)
    box = {}
    for m in _LY_AABB_LINE.finditer(head):
        try:
            box[m.group(2)] = [float(m.group(i)) for i in (3, 4, 5)]
        except ValueError:
            return head, None
    if not n or b"max" not in box or b"min" not in box:
        return head, None
    # the game's box is the meshes' own box, usually tighter than the spheres: only positions
    # (not the spheres) that fall outside force it to grow, and then by the sphere
    cur_lo, cur_hi = box[b"min"], box[b"max"]
    new_lo = list(cur_lo); new_hi = list(cur_hi); grew = False
    for _, b in cells:
        t = "\n" + b.decode("latin1")[1:]
        for m in _CV_ENT.finditer(t):
            e = "\n" + m.group(1)
            mm = _CV_MAT.search(e)
            if not mm:
                continue
            try:
                p = [float(mm.group(i).split()[3]) for i in (1, 2, 3)]
                rr = _CV_RAD.search(e); r = float(rr.group(1)) if rr else 0.0
            except (ValueError, IndexError):
                continue
            if any(p[i] < cur_lo[i] - 0.01 or p[i] > cur_hi[i] + 0.01 for i in range(3)):
                grew = True
                for i in range(3):
                    new_lo[i] = min(new_lo[i], p[i] - r); new_hi[i] = max(new_hi[i], p[i] + r)
    if not grew:
        return head, None
    def sub(m):
        v = new_hi if m.group(2) == b"max" else new_lo
        return m.group(1) + (" ".join(_dw_g8(struct.unpack("<f", struct.pack("<f", x))[0]) for x in v)).encode()
    return _LY_AABB_LINE.sub(sub, head), (cur_lo, cur_hi, new_lo, new_hi)


def layer_add(indir, entity_file, level=None):
    import math
    """put one entity block (text, as it stands inside a cell) into the cell its position and
    radius call for; makes the cell file if the layer has none there yet."""
    raw = open(entity_file, "rb").read().replace(b"\r\n", b"\n").strip()
    txt = raw.decode("latin1").rstrip(",").strip()
    if not (txt.startswith("{") and txt.endswith("}")):
        raise LayerError("the entity file must hold one { ... } block")
    lines = txt.split("\n")
    ind = min((len(l) - len(l.lstrip("\t")) for l in lines[1:-1] if l.strip()), default=2)
    body = ["\t\t" + l[ind:] if l.strip() else l for l in lines[1:-1]]
    ent = "\t{\n" + "\n".join(body) + "\n\t},"
    probe = "\n" + "\n".join(body)
    mm = _CV_MAT.search(probe)
    if not mm:
        raise LayerError("the entity has no matrix = { ... } with four rows of four numbers")
    x = float(mm.group(1).split()[3]); z = float(mm.group(3).split()[3])
    rr = _CV_RAD.search(probe)
    if level is None:
        tm = _CV_TYPE.search(probe)
        ty = tm.group(1) if tm else ""
        reff = float(rr.group(1)) if rr else 0.0
        rc = _fn_reach(probe) if probe.count("matrix = {") > 1 else None
        if rc and rc[6] > 0 and rc[4] > reff:
            reff = rc[4]
            print(f"  group reach {reff:g} (children are stored at world positions) decides the level")
        if reff > 0:
            level = cell_level_for(reff)
        elif "vertices = {" in probe and _fn_vfar(probe) > 0:
            level = cell_level_for(_fn_vfar(probe))
        elif ty in _CELL_L7_TYPES:
            level = 7
        elif ty == "GenericBoxEntity":           # r132: half the diagonal of the scaled unit box (860 of 882, never finer)
            rows_ = [[float(v) for v in mm.group(i).split()[:3]] for i in (1, 2, 3)]
            level = cell_level_for(0.5 * math.sqrt(sum(rows_[i][c] ** 2 for i in range(3) for c in range(3))))
        else:
            raise LayerError("a %r entity has no sphereRadius and its level depends on other files "
                             "(template, spline or sound data): give --level N, copied from a similar entity" % ty)
    sjson_strict("{\n" + ent + "\n}")                     # must parse
    cid = cell_of(x, z, level)
    fn = os.path.join(indir, "cell_%d.txt" % cid)
    if os.path.isfile(fn):
        old = open(fn, "rb").read().decode("latin1").replace("\r\n", "\n").rstrip()
        if not old.endswith("}"):
            raise LayerError(f"{fn} does not end with }}")
        new = old[:-1].rstrip() + "\n" + ent + "\n}\n"
        made = False
    else:
        new = "{\n" + ent + "\n}\n"; made = True
        with open(os.path.join(indir, "order.txt"), "a") as fh:
            fh.write("%d\n" % cid)
    with open(fn, "wb") as fh:
        fh.write(new.encode("latin1"))
    um = _FN_UID.search(probe)
    print(f"added entity {um.group(1).upper() if um else '(no uid)'} at x {x:g}, z {z:g} to cell {cid} (level {level})"
          + (" - new cell file" if made else "") + f"\n  now run:  python3 ffbv2.py layerpack {indir}")
    return cid


def layer_pack(indir, out=None, grow=True):
    head = open(os.path.join(indir, "header.txt"), "rb").read()
    have = {}
    for fn in os.listdir(indir):
        m = re.match(r"^cell_(\d+)\.txt$", fn)
        if m:
            b = open(os.path.join(indir, fn), "rb").read().replace(b"\r\n", b"\n").rstrip(b" \t\r\n")
            sjson_strict(_ly_decode(b)[0])                     # must parse; raises with line number
            have[int(m.group(1))] = b
    order = []
    op = os.path.join(indir, "order.txt")
    if os.path.isfile(op):
        order = [int(x) for x in open(op).read().split() if x.strip().isdigit()]
    seq = [c for c in order if c in have] + sorted(c for c in have if c not in order)
    if grow:
        head, g = _ly_grow_bounds(head, [(c, have[c]) for c in seq])
        if g:
            print("  header box grown to hold entities outside it: min %s -> %s, max %s -> %s" % (
                [round(v, 2) for v in g[0]], [round(v, 2) for v in g[2]], [round(v, 2) for v in g[1]], [round(v, 2) for v in g[3]]))
    data = layer_build(head.rstrip(b"\r\n") , [(c, have[c]) for c in seq])
    out = out or os.path.join(indir, "layerdata.mlayer")
    with open(out, "wb") as fh:
        fh.write(data)
    print(f"{out}: header + {len(seq)} cells, {len(data)} bytes")
    return out


def _ly_check_one(path):
    try:
        raw = open(path, "rb").read()
    except OSError:
        return "unreadable", path
    if raw[:4] == b"\xffBV2" or raw.find(b"\x00") < 0:
        return "not a text layer", path
    try:
        head, cells = layer_split(raw)
        again = layer_build(head, cells)
    except (LayerError, SJError, RecursionError, ValueError) as e:
        return "error: " + str(e)[:60], path
    if again == raw:
        ids = [c for c, _ in cells]
        return ("identical" if ids == sorted(ids) else "identical (cells not stored in id order)"), path
    n = next((i for i, (a, b) in enumerate(zip(again, raw)) if a != b), min(len(again), len(raw)))
    return "differs", [path, n, raw[max(0, n - 40):n + 40].decode("latin1"), again[max(0, n - 40):n + 40].decode("latin1")]


def layer_check(text_list, workers=4, out="ffbv2_layercheck.json"):
    from collections import Counter
    from concurrent.futures import ProcessPoolExecutor
    paths = [l.strip() for l in open(text_list) if l.strip()]
    c = Counter(); samples = {}
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for n, (kind, info) in enumerate(ex.map(_ly_check_one, paths, chunksize=32), 1):
            if n % 5000 == 0:
                print(f"  {n}/{len(paths)}  {dict(c.most_common(4))}", flush=True)
            c[kind] += 1
            if kind not in ("identical", "not a text layer"):
                sm = samples.setdefault(kind, [])
                if len(sm) < 15: sm.append(info)
    rep = {"build": FFBV2_BUILD, "files": len(paths), "results": dict(c.most_common()), "samples": samples}
    with open(out, "w") as fh:
        json.dump(rep, fh, indent=1)
    print(f"layercheck report -> {out}")
    for k, v in c.most_common(): print(f"  {k}: {v}")
    return rep



# ---------------------------------------------------------------------------------------------
# r121  layer cells are a quadtree: cellof / cellsurvey
#   root = [-16384, 16384) in x and z; level L has 4^L cells; ids are numbered level by level
#   (level L starts at (4^L - 1) / 3); inside a level the index is the Morton code of
#   (ix, iz) with x in the low bit. Measured on the 49.8 MB proxy-mesh layer: 4,280 / 4,281.
# ---------------------------------------------------------------------------------------------
_CELL_ROOT = 32768.0


def cell_level(cid):
    L = 0; start = 0
    while cid >= start + 4 ** L:
        start += 4 ** L; L += 1
    return L, cid - start


def cell_of(x, z, level=7):
    n = 1 << level
    size = _CELL_ROOT / n
    import math
    # a position exactly on a cell edge belongs to the lower cell: a cell covers (low, high]
    # r132: the game divides first and shifts after: x = 4.8e-38 is in the upper cell, x = 0 in
    # the lower one (all 103 position misses of the corpus were such tiny positive values)
    ix = min(n - 1, max(0, math.ceil(x / size) - 1 + n // 2))
    iz = min(n - 1, max(0, math.ceil(z / size) - 1 + n // 2))
    idx = 0
    for l in range(level - 1, -1, -1):
        idx = (idx << 2) | (((iz >> l) & 1) << 1) | ((ix >> l) & 1)
    return (4 ** level - 1) // 3 + idx


def cell_level_for(radius):
    """finest level whose cells are big enough for a sphere of this radius:
    radius <= cell size / 40 + 5.  The game never files an entity finer than this."""
    for L in range(7, 0, -1):
        if radius <= _CELL_ROOT / (1 << L) / 40 + 5:
            return L
    return 0


# r130: entity types with no sphereRadius that the game files at level 7 (finalscan sample:
# all of them for the first ten, 96-99.9% for the last five)
_CELL_L7_TYPES = frozenset(["Proxy Mesh", "CAP", "DynamicPropSlot", "Dummy", "PortalGroup", "LandmarkNPCSlot",
                            "NavmeshRegionSeedPoint", "BScriptEntity", "PropDecal", "Portal",
                            "DecalVT", "Waypoint", "Light", "WetVolume", "SpawnPoint"])


def cell_bounds(cid):
    L, idx = cell_level(cid)
    ix = iz = 0
    for l in range(L):
        q = (idx >> (2 * (L - 1 - l))) & 3
        ix = (ix << 1) | (q & 1); iz = (iz << 1) | (q >> 1)
    size = _CELL_ROOT / (1 << L)
    x0 = -_CELL_ROOT / 2 + ix * size; z0 = -_CELL_ROOT / 2 + iz * size
    return L, size, (x0, x0 + size), (z0, z0 + size)


_CV_ENT = re.compile(r"\n\t\{\n(.*?)\n\t\},?(?=\n)", re.S)
_CV_MAT = re.compile(r"\n\t\tmatrix = \{\n\t+([^\n]+),\n\t+([^\n]+),\n\t+([^\n]+),")
_CV_RAD = re.compile(r"\n\t\tsphereRadius = ([-+0-9.eE]+)")
_CV_TYPE = re.compile(r'\n\t\ttype = "([^"]*)"')
_FN_UID = re.compile(r"\n\t\tuid = #&?([0-9A-Fa-f]{32})")


_FN_ANYMAT = re.compile(r"\n(\t+)matrix = \{\n\t+([^\n]+),\n\t+([^\n]+),\n\t+([^\n]+),")
_FN_ANYRAD = re.compile(r"\n(\t+)sphereRadius = ([-+0-9.eE]+)")


def _fn_reach(e):
    """how far an entity's whole group reaches from its own origin, composing child positions
    up the nesting (children are written before their parent's matrix).
    -> (A: plain sum of offsets and radii, A in x,z only, B: offsets scaled by the parent), groups"""
    import math
    toks = [(m.start(), len(m.group(1)), "m", m) for m in _FN_ANYMAT.finditer(e)]
    toks += [(m.start(), len(m.group(1)), "r", m) for m in _FN_ANYRAD.finditer(e)]
    toks.sort(key=lambda t: t[0])
    pend = []; top = None
    for _, d, kind, m in toks:
        if kind == "m":
            try:
                rows = [[float(v) for v in m.group(i).split()[:4]] for i in (2, 3, 4)]
                t = (rows[0][3], rows[1][3], rows[2][3])
                sc = max(math.sqrt(sum(rw[c] ** 2 for rw in rows)) for c in range(3))
            except (ValueError, IndexError):
                continue
            RA = RX = RB = 0.0; n = 0
            while pend and pend[-1][0] > d:
                _, ct, cs, cA, cX, cB, cn = pend.pop()
                n += 1 + cn
                dist = math.sqrt(ct[0] ** 2 + ct[1] ** 2 + ct[2] ** 2)
                RA = max(RA, dist + cA); RX = max(RX, math.hypot(ct[0], ct[2]) + cX); RB = max(RB, sc * dist + cB)
            pend.append([d, t, sc, RA, RX, RB, n])
            if d == 2: top = pend[-1]
        else:
            try: r = float(m.group(2))
            except ValueError: continue
            for it in reversed(pend):
                if it[0] == d:
                    it[3] = max(it[3], r); it[4] = max(it[4], r); it[5] = max(it[5], r)
                    break
    if top is None:
        return None
    # r132: nested matrices read as WORLD positions: distance from the top entity + own radius
    tt = top[1]; W3 = WX = 0.0; nw = 0
    rad_at = {}
    for _, d, kind, m in toks:
        if kind == "r" and d > 2:
            try: rad_at[m.start()] = (d, float(m.group(2)))
            except ValueError: pass
    rpos = sorted(rad_at)
    import bisect
    for pos_, d, kind, m in toks:
        if kind != "m" or d <= 2:
            continue
        try:
            rows = [[float(v) for v in m.group(i).split()[:4]] for i in (2, 3, 4)]
        except (ValueError, IndexError):
            continue
        cr = 0.0
        j = bisect.bisect_right(rpos, pos_)
        if j < len(rpos) and rad_at[rpos[j]][0] == d and rpos[j] - pos_ < 2500:
            cr = rad_at[rpos[j]][1]
        dx, dy, dz = rows[0][3] - tt[0], rows[1][3] - tt[1], rows[2][3] - tt[2]
        W3 = max(W3, math.sqrt(dx * dx + dy * dy + dz * dz) + cr); WX = max(WX, math.hypot(dx, dz) + cr); nw += 1
    return round(top[3], 3), round(top[4], 3), round(top[5], 3), top[6], round(W3, 3), round(WX, 3), nw


_FN_VERTS = re.compile(r"\n(\t+)vertices = \{\n(.*?)\n\1\}", re.S)
_FN_PAIR = re.compile(r"^\t+(-?[\d.]+(?:e[-+]?\d+)?) (-?[\d.]+(?:e[-+]?\d+)?),?$", re.M)


def _fn_vfar(e):
    """farthest vertex (2-number rows of a `vertices` list) from the entity's own origin."""
    import math
    far = 0.0
    for vm in _FN_VERTS.finditer(e):
        for pm in _FN_PAIR.finditer(vm.group(2)):
            try: far = max(far, math.hypot(float(pm.group(1)), float(pm.group(2))))
            except ValueError: pass
    return far


_HELP = """ffbv2.py — read, write and edit Snowdrop ffBV2 files (Avatar: Frontiers of Pandora)
Binary <-> SJSON text, byte-exact on 617,562 / 617,562 corpus files; unbake of compiled graphs;
graph editing. The corpus scans and research tools are in ffbv2_research.py.

USAGE
  python3 ffbv2.py doc <file> [-o out_text.<ext>]
                                               binary -> the SJSON DOCUMENT by the deterministic
                                               typecode walk (no search). Exits 2 if the walk
                                               does not close; nothing is guessed.
  python3 ffbv2.py compile <text file> [-o out]
                                               SJSON text -> BV2 binary, by the writer laws.
  python3 ffbv2.py roundtrip <file> [-o keep_text.<ext>]
                                               binary -> SJSON -> binary; BYTE-EXACT or the named
                                               reasons it is not. Exit 0 only if byte-exact.
  python3 ffbv2.py layerunpack <layerdata.mlayer> [-d dir]
                                               text layer container -> header.txt, cell_<id>.txt,
                                               order.txt (edit the cells, add cells, then pack).
  python3 ffbv2.py layerpack <dir> [-o layerdata.mlayer]
                                               rebuild the container; the cell table (offsets and
                                               sizes) in the header is recomputed.
  python3 ffbv2.py layercheck <text_list> [--workers N] [-o report.json]
                                               unpack + pack of every text layer must give the
                                               file back byte for byte.
  python3 ffbv2.py cellof <x> <z> [--level N]     which layer cell holds a position (default level 7)
  python3 ffbv2.py cellof <cell_id>              the level and bounds of a cell
  python3 ffbv2.py cellof <x> <z> --radius <sphereRadius>     picks the level from the radius
  python3 ffbv2.py graphinfo <graph file or its _text copy> ... [--pins ffbv2_bakescan_pins.json]   plain or baked; constants of a baked graph and who reads them
  python3 ffbv2.py unbake <baked graph object> [-o out]   its authored copy as a plain graph object
  python3 ffbv2.py graphset <baked graph> <const node id>=<value> | <node id>:<pin id>=<value> ... [--pins table] [-o out]   value edit in both halves
  python3 ffbv2.py graphset --test <bin_manifest> [--pins table] [--workers N]   replay the game's own twins through graphset
  python3 ffbv2.py gcheck <graph> [--root <extraction folder>] [--catalog ffbv2_catalog.json]   checks a graph (ids, connections, shader pins and types, fields, files)
  python3 ffbv2.py gnodes <graph>   lists the nodes (type, model, mesh, shader, compound, constant value)
  python3 ffbv2.py gpins <graph> <node id> --root <extraction folder>   a mesh node's shader pins: type, label, default, what feeds it
  python3 ffbv2.py gclone <graph> <node id> [--set Field=Value ...] [--replace] [-o out]   copies a node (and the constants feeding it) under new ids; --replace removes the original
  python3 ffbv2.py gexpose <graph> <node id> --root <extraction folder> [-o out]   adds a default-valued constant for each unfed shader pin
  python3 ffbv2.py layeradd <unpacked layer dir> <entity text file> [--level N]
  python3 ffbv2.py compile <text file> --typed [--schema ffbv2_schema.json]
  python3 ffbv2.py lint <text file> [--text] [--ext mbucket] [--schema ffbv2_schema.json] [-o report.json]
      --text: the file stays text (a layer cell from layerunpack): compare with the game's text files.
                                               check hand-written SJSON before compiling: every
                                               named field's value kind against what the game's
                                               own files store for that field (4,265 fields).
  python3 ffbv2.py newid [-n N] [--user HEX8] [--start N]
                                               fresh timestamped ids (user|time|count|random).
  python3 ffbv2.py combine <idA> <idB>         the derived id the game builds from two ids.
  python3 ffbv2.py combine --name "Settings/" <id>
  python3 ffbv2.py combine --offset 1 <id>     the id of an entity's baked companion (LastLod = +1).
                                               the derived id built from a name and an id.
  python3 ffbv2.py validate <file> [-o out_text.<ext>]
                                               write the SJSON and prove it: walk closes, every
                                               stored entity is in the text, the text parses
                                               under a strict reader, and it equals the binary
                                               value for value. Exit 0 only if PERFECT.
  python3 ffbv2.py help                        this text
"""


if __name__ == '__main__':
    import sys as _sys
    if len(_sys.argv)>=2 and _sys.argv[1] in ('help','--help','-h'):
        print(_HELP); _sys.exit(0)
    if len(_sys.argv)>=3 and _sys.argv[1]=='doc':
        _args=_sys.argv[2:]
        _out=None
        if '-o' in _args:
            _i=_args.index('-o'); _out=_args[_i+1]; _args=_args[:_i]+_args[_i+2:]
        try:
            print(f'doc -> {dw_decode(_args[0], _out)}'); _sys.exit(0)
        except DWError as _e:
            print(f'doc: deterministic walk did not close ({_e}) — use `decode` for this file',
                  file=_sys.stderr); _sys.exit(2)
    if len(_sys.argv)>=3 and _sys.argv[1]=='validate':
        _args=_sys.argv[2:]
        _out=None
        if '-o' in _args:
            _i=_args.index('-o'); _out=_args[_i+1]; _args=_args[:_i]+_args[_i+2:]
        _r=dw_validate(_args[0], write=_out or _text_path(_args[0]))
        print(('PERFECT' if _r['perfect'] else 'NOT PERFECT (failed at: %s)'%_r['stage'])+'  '+_args[0])
        for _k,_v in _r['issues'].items(): print(f'  issue  {_k}: {_v}')
        for _m in _r['mismatches'][:20]: print(f'  detail {_m}')
        print('  info   '+', '.join(f'{_k}={_v}' for _k,_v in _r['info'].items()))
        if _r['stage']!='walk': print(f"  text   -> {_out or _text_path(_args[0])}")
        _sys.exit(0 if _r['perfect'] else 1)
    if len(_sys.argv)>=3 and _sys.argv[1]=='compile':
        _args=_sys.argv[2:]
        _out=None
        if '-o' in _args:
            _i=_args.index('-o'); _out=_args[_i+1]; _args=_args[:_i]+_args[_i+2:]
        _types=None
        if '--typed' in _args:
            _args.remove('--typed')
            _sp='ffbv2_schema.json'
            if '--schema' in _args:
                _i=_args.index('--schema'); _sp=_args[_i+1]; _args=_args[:_i]+_args[_i+2:]
            _types=json.load(open(_sp)).get('types',{})
            print(f'compile: number types from {_sp} ({len(_types)} block types)')
        _b,_n=sj_compile(open(_args[0],encoding='utf-8',errors='surrogateescape',newline='').read(), types=_types)
        _out=_out or (_args[0]+'.bv2')
        open(_out,'wb').write(_b)
        print(f'compile -> {_out} ({len(_b):,} bytes)'+(f'  notes: {dict(_n)}' if _n else '')); _sys.exit(0)
    if len(_sys.argv)>=3 and _sys.argv[1]=='roundtrip':
        _args=_sys.argv[2:]
        _out=None
        if '-o' in _args:
            _i=_args.index('-o'); _out=_args[_i+1]; _args=_args[:_i]+_args[_i+2:]
        _r=dw_roundtrip(_args[0], keep=_out)
        print(('BYTE-EXACT' if _r['exact'] else 'DIFFERS')+f"  {_args[0]}  (sharing rule: {_r['dedup']})")
        for _k,_v in _r['classes'].items(): print(f'  {_k}: {_v}')
        for _k,_v in _r['notes'].items(): print(f'  note {_k}: {_v}')
        _sys.exit(0 if _r['exact'] else 1)
    if len(_sys.argv)>=3 and _sys.argv[1] in ('layerunpack','layerpack','layercheck'):
        _a=_sys.argv[2:]; _kw={}; _p=[]
        _i=0
        while _i<len(_a):
            if _a[_i]=='-o': _kw['out']=_a[_i+1]; _i+=2
            elif _a[_i]=='-d': _kw['outdir']=_a[_i+1]; _i+=2
            elif _a[_i]=='--workers': _kw['workers']=int(_a[_i+1]); _i+=2
            else: _p.append(_a[_i]); _i+=1
        try:
            if _sys.argv[1]=='layerunpack': layer_unpack(_p[0], **_kw)
            elif _sys.argv[1]=='layerpack': layer_pack(_p[0], grow='--keep-bounds' not in _sys.argv, **_kw)
            else:
                print("ffbv2 build:", FFBV2_BUILD); layer_check(_p[0], **_kw)
        except (LayerError, SJError, OSError) as _e:
            print(f"{_sys.argv[1]}: {_e}"); _sys.exit(1)
        _sys.exit(0)
    if len(_sys.argv)>=4 and _sys.argv[1]=='layeradd':
        _a=_sys.argv[2:]; _lv=None
        if '--level' in _a:
            _j=_a.index('--level'); _lv=int(_a[_j+1]); del _a[_j:_j+2]
        try:
            layer_add(_a[0], _a[1], _lv)
        except (LayerError, SJError, OSError, ValueError) as _e:
            print(f"layeradd: {_e}"); _sys.exit(1)
        _sys.exit(0)
    if len(_sys.argv)>=3 and _sys.argv[1]=='cellof':
        _a=[x for x in _sys.argv[2:]]
        _lv=7
        if '--radius' in _a:
            _j=_a.index('--radius'); _lv=cell_level_for(float(_a[_j+1])); del _a[_j:_j+2]
        if '--level' in _a:
            _j=_a.index('--level'); _lv=int(_a[_j+1]); del _a[_j:_j+2]
        if len(_a)==1:
            _L,_sz,_bx,_bz=cell_bounds(int(_a[0]))
            print(f"cell {_a[0]}: level {_L}, size {_sz:g}, x {_bx[0]:g} .. {_bx[1]:g}, z {_bz[0]:g} .. {_bz[1]:g}")
        else:
            _c=cell_of(float(_a[0]), float(_a[1]), _lv)
            _L,_sz,_bx,_bz=cell_bounds(_c)
            print(f"{_c}   (level {_L}, size {_sz:g}, x {_bx[0]:g} .. {_bx[1]:g}, z {_bz[0]:g} .. {_bz[1]:g})")
        _sys.exit(0)
    if len(_sys.argv)>=3 and _sys.argv[1]=='lint':
        _a=_sys.argv[2:]; _kw={}; _p=[]
        _i=0
        while _i<len(_a):
            if _a[_i]=='-o': _kw['out']=_a[_i+1]; _i+=2
            elif _a[_i]=='--ext': _kw['ext']=_a[_i+1].lstrip('.').lower(); _i+=2
            elif _a[_i]=='--schema': _kw['schema']=_a[_i+1]; _i+=2
            elif _a[_i]=='--text': _kw['target']='text'; _i+=1
            else: _p.append(_a[_i]); _i+=1
        _r=lint_cli(_p[0], **_kw); _sys.exit(1 if any(x[0]=='fix' for x in _r) else 0)
    if len(_sys.argv)>=4 and _sys.argv[1]=='combine':
        if len(_sys.argv)>=5 and _sys.argv[2]=='--offset':
            print(id_offset(_sys.argv[4], int(_sys.argv[3])))
        elif len(_sys.argv)>=5 and _sys.argv[2]=='--name':
            print(id_name_half(_sys.argv[3], _sys.argv[4]))
        else:
            print(id_combine(_sys.argv[2], _sys.argv[3]))
        _sys.exit(0)
    if len(_sys.argv)>=2 and _sys.argv[1]=='newid':
        _a=_sys.argv[2:]; _kw={}
        _i=0
        while _i<len(_a):
            if _a[_i]=='-n': _kw['n']=int(_a[_i+1]); _i+=2
            elif _a[_i]=='--user': _kw['user']=_a[_i+1]; _i+=2
            elif _a[_i]=='--start': _kw['start']=int(_a[_i+1]); _i+=2
            else: _i+=1
        for _x in id_new(**_kw): print(_x)
        _sys.exit(0)
    if len(_sys.argv)>=3 and _sys.argv[1]=='graphinfo':
        print("ffbv2 build:", FFBV2_BUILD)
        _a=_sys.argv[2:]; _pt=None
        if '--pins' in _a:
            _i=_a.index('--pins'); _pt=_a[_i+1]; _a=_a[:_i]+_a[_i+2:]
        for _f in _a: graph_info(_f, pins=_pt)
        _sys.exit(0)
    if len(_sys.argv)>=3 and _sys.argv[1]=='unbake':
        _a=_sys.argv[2:]; _o=None
        if '-o' in _a:
            _i=_a.index('-o'); _o=_a[_i+1]; _a=_a[:_i]+_a[_i+2:]
        print("ffbv2 build:", FFBV2_BUILD)
        graph_unbake(_a[0], _o); _sys.exit(0)
    if len(_sys.argv)>=3 and _sys.argv[1]=='graphset':
        _a=_sys.argv[2:]; _o=None; _pt='ffbv2_bakescan_pins.json'; _test=False; _w=4; _ren=False; _byv=False
        _r=[]; _i=0
        while _i<len(_a):
            if _a[_i]=='-o': _o=_a[_i+1]; _i+=2
            elif _a[_i]=='--pins': _pt=_a[_i+1]; _i+=2
            elif _a[_i]=='--workers': _w=int(_a[_i+1]); _i+=2
            elif _a[_i]=='--test': _test=True; _i+=1
            elif _a[_i]=='--renumber': _ren=True; _i+=1
            elif _a[_i]=='--by-value': _byv=True; _i+=1
            else: _r.append(_a[_i]); _i+=1
        print("ffbv2 build:", FFBV2_BUILD)
        if _test: graph_set_test(_r[0], _pt, workers=_w, out=_o or 'ffbv2_graphset_test.json')
        else: graph_set(_r[0], _r[1:], _pt, _o, _ren, _byv)
        _sys.exit(0)
    if len(_sys.argv)>=3 and _sys.argv[1]=='gnodes':
        print("ffbv2 build:", FFBV2_BUILD)
        _g=GraphDoc.load(_sys.argv[2])
        if _g.compiled: print(f"{_sys.argv[2]}: compiled file - its authored copy")
        _show=('ModelFile','MeshName','MMAFile','ShaderFile','VertexShaderFile','filename','label','valueType','value','name')
        for _i in _g.ids():
            _n=_g.node(_i); _t=_bk_type(_n)
            _ex=[f"{k}={(_n[k][1] if _n[k][0] in ('str','w') else ' '.join(_n[k][1]) if _n[k][0]=='V' else '{..}')}" for k in _show if k in _n]
            print(f"  {_i:>6}  {_t:44} {'  '.join(_ex)[:160]}")
        _sys.exit(0)
    if len(_sys.argv)>=3 and _sys.argv[1] in ('gcheck','gpins','gclone','gexpose'):
        _cmd=_sys.argv[1]; _a=_sys.argv[2:]; _kw={'root':None,'catalog':None,'out':None,'set':[]}; _p=[]
        _i=0
        while _i<len(_a):
            if _a[_i]=='-o': _kw['out']=_a[_i+1]; _i+=2
            elif _a[_i]=='--root': _kw['root']=_a[_i+1]; _i+=2
            elif _a[_i]=='--catalog': _kw['catalog']=_a[_i+1]; _i+=2
            elif _a[_i]=='--set': _kw['set'].append(_a[_i+1]); _i+=2
            elif _a[_i]=='--replace': _kw['replace']=True; _i+=1
            else: _p.append(_a[_i]); _i+=1
        print("ffbv2 build:", FFBV2_BUILD)
        _g=GraphDoc.load(_p[0]); _g.shader_root=_kw['root']
        if _g.compiled: print(f"{_p[0]}: compiled file - working on its authored copy")
        if _cmd=='gcheck':
            _cat=None
            if _kw['catalog']:
                import gzip as _gz
                _op=_gz.open if _kw['catalog'].endswith('.gz') else open
                _cat=json.load(_op(_kw['catalog'],'rt'))
            _res=_g.check(_cat, _ge_known(_kw['root']) if _kw['root'] else None)
            for _lv,_m in _res: print(f"  {_lv:5} {_m}")
            print(f"gcheck: {sum(1 for r in _res if r[0]=='error')} errors, {sum(1 for r in _res if r[0]=='warn')} warnings")
            _sys.exit(1 if any(r[0]=='error' for r in _res) else 0)
        _nid=int(_p[1])
        if _cmd=='gpins':
            _fed={dp:(a,sp) for a,sp,dp in _g.inputs(_nid)}
            _sp=_g.shader_pins(_nid)
            print(f"node {_nid} {_g.type(_nid)}")
            for _pin in sorted(set([k for k in _sp if isinstance(k,int)])|set(_fed)):
                _d=_sp.get(_pin); _f=_fed.get(_pin)
                _src=(f"<- {_f[0]}:{_f[1]} ({_g.type(_f[0])})" if _f else "(unconnected)")
                _desc=(f"{_d['valueType']:8} {(_d['label'] or _d['name'])!s:28} default {_d['default']}" if _d else ("fixed pin" if _pin<9000 else "NOT DECLARED by the shaders"))
                print(f"  {_pin:>6}  {_desc:64} {_src}")
            for k in [k for k in _sp if not isinstance(k,int)]: print(f"  shader not found: {_sp[k]['shader']} (give --root <extraction folder>)")
            _sys.exit(0)
        if _cmd=='gclone':
            _m=_g.clone(_nid)
            _new=_m[_nid]
            for _sv in _kw['set']:
                _f,_v=_sv.split('=',1)
                _old=(_g.node(_new) or {}).get(_f)
                _g.set_field(_new,_f,_v, 'file' if (_old and _old[0]=='str' and len(_old)>2 and _old[2]=='F') else None)
            print(f"cloned {_nid} -> {_new} with {len(_m)-1} constants copied: {_m}")
            if _kw.get('replace'):
                for _sp,_b,_dp in _g.outputs(_nid): _g.connect(_new,_sp,_b,_dp)
                print(f"replaced: removed {_g.remove_node(_nid)} (the original and the constants that fed only it)")
        if _cmd=='gexpose':
            _add=_g.expose_shader_pins(_nid)
            print(f"node {_nid}: {len(_add)} shader pins given a constant with the shader default: {_add}")
        _out=_kw['out'] or (os.path.splitext(_p[0])[0]+'.edited'+os.path.splitext(_p[0])[1])
        _g.save(_out); print(f"-> {_out} (text form)")
        _res=_g.check(None,None)
        for _lv,_m in _res: print(f"  {_lv:5} {_m}")
        _sys.exit(0)
    print(_HELP); _sys.exit(0 if len(_sys.argv) < 2 else 2)
