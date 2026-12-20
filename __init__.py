# Original author: AlexPo
bl_info = {
    "name": "AFoP Mesh Tool",
    "author": "JasperZebra, J-Lyt, SaintBaron",
    "location": "Scene Properties > AFoP Mesh Tool Panel",
    "version": (0, 2, 45),
    "blender": (5, 0, 0),
    "description": "Imports skeletal meshes from AFoP .mmb files. Supports versions 11-17.",
    "category": "Import-Export"
    }

import shutil
import os
_DEBUG = bool(os.environ.get("AFOPMT_DEBUG"))      # (per-mesh reading details in the console)
import json

# A release downloaded by the updater that couldn't be moved into place while Blender ran (Windows can
# hold a loaded library) is moved in now, before anything else of the add-on loads. Once it has
# moved, this old code must not carry on loading the new files, so it stops here; the next start
# loads the new release.
try:
    from . import updater as _updater
    _moved, _msg = _updater.finish_pending()
except ImportError:
    _updater, _moved, _msg = None, False, None
if _msg:
    print("[AFoPMT] " + _msg)
if _moved:
    raise ImportError(_msg)

import bpy
import bmesh
from struct import unpack, pack
import numpy as np
import math
from mathutils import Matrix, Euler, Vector
from pathlib import Path
import io
import re

# Data files a complete install carries (no longer downloaded one by one: a missing one means the
# install is incomplete, and the cure is the whole release zip)
_LOD_CFG_FILENAME = "lod_presets.cfg"
_MMB_JSON_FILENAME = "mmb_lod_presets.json"
_MCLOTH_PY_FILENAME = "mcloth.py"
_REQUIRED_FILES = (_LOD_CFG_FILENAME, _MMB_JSON_FILENAME, _MCLOTH_PY_FILENAME, "graph_ui.py", "mgraph.py", "ffbv2.py",
                   "scene_sync.py", "meshlet.py", "anim_io.py", "juice_io.py", "game_pull.py", "game_ui.py",
                   "sdf_archive.py", "extras_ui.py", "decl_io.py", "cloth_export.py", "updater.py", "features.py", "preflight.py")
_missing_files = []

def _extras_loaded(context):
    try:
        from . import extras_ui
        extras_ui.on_asset_loaded(context)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")


_BAK_TYPES = (".mmb", ".mgraphobject", ".mcompoundnode", ".anim", ".mreflex", ".juice", ".mcloth")


def _real_of_bak(path):
    """'x.mmb.bak' -> 'x.mmb': a .bak the tool kept opens as the file it backs up and stands for it
    (its name, where its export goes); the .bak itself is never written. Any other path as it is.
    (Same rule as mgraph.real_of_bak.)"""
    p = path or ""
    if p.lower().endswith(".bak") and p[:-4].lower().endswith(_BAK_TYPES):
        return p[:-4]
    return path


def _backup(path):
    """Before a file is replaced: its first replaced version is kept as '<name>.bak' (the game's own
    file, when that is what was there). A .bak that exists is never overwritten."""
    try:
        if path and os.path.isfile(path) and not os.path.isfile(path + ".bak"):
            shutil.copy2(path, path + ".bak")
            return path + ".bak"
    except OSError as e:
        print(f"[AFoPMT] couldn't keep a .bak of {path}: {e}")
    return None


def _mod_file_output(src_path: str, overwrite: bool = True) -> str:
    """Exports replace the loaded file (its first replaced version kept as .bak; see _backup). No
    _MOD copies are made any more."""
    return src_path



_export_target = None   # set by File > Export: the file the user chose


def _export_path(src_path: str, overwrite: bool = False) -> str:
    """Where an export goes: <model collection's name>.mmb next to the loaded file when the collection
    has been renamed (the loaded file is never touched then); otherwise as before - a _MOD copy, or
    the loaded file itself with 'Overwrite existing file'."""
    if _export_target:
        return _export_target
    src_path = _real_of_bak(src_path)   # (a .bak opened: its export goes to the file it backs up)
    try:
        from . import scene_sync
        stem = scene_sync.output_stem(asset)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")
        stem = None
    base = _strip_mod_suffix(Path(src_path).stem)
    if stem and stem.lower() != base.lower():
        return str(Path(src_path).parent / (stem + '.mmb'))
    return _mod_file_output(src_path, overwrite=overwrite)


def _follow_collection(out_path):
    """After an export under the collection's name: the armature takes that name too, so the model
    (reloaded and named after its file) still finds it."""
    try:
        from . import scene_sync
        stem = _strip_mod_suffix(Path(out_path).stem)
        if asset is not None and stem.lower() != (asset.name or "").lower():
            scene_sync.follow_collection_name(asset, stem)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")


def _check_data_files():
    """Note any file a complete install carries that is missing (the panel asks for the full zip)."""
    plugin_dir = os.path.dirname(os.path.abspath(__file__))
    _missing_files[:] = [f for f in _REQUIRED_FILES if not os.path.isfile(os.path.join(plugin_dir, f))]
    if _missing_files:
        print("[AFoPMT] this install is missing %s: install the whole release zip again" % ", ".join(_missing_files))

# .mcloth reader/writer (no bpy). Package import with a path
# fallback for single-file installs and headless runs; _check_data_files
# reports mcloth.py as missing (cloth export is disabled until the full zip is installed again).
# NOTE: do NOT pre-assign `mcloth = None` before the relative import - the
# `from . import` mechanism would bind the existing package attribute without
# importing the submodule.
try:
    from . import mcloth
except ImportError:
    try:
        import importlib.util as _ilu
        _mc_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), _MCLOTH_PY_FILENAME)
        _mc_spec = _ilu.spec_from_file_location("afop_mcloth", _mc_path)
        mcloth = _ilu.module_from_spec(_mc_spec)
        _mc_spec.loader.exec_module(mcloth)
    except Exception as _mc_err:
        mcloth = None
        print(f"[AFoPMT] mcloth.py not available ({_mc_err}) - "
              f"cloth export support disabled until Blender is restarted.")

# --- UV encoding: binary divisor table ---
# Each UV set stores its dequantization divisor as a float32.
#
# Known values:
#   0.0     -> float32   : (8 bytes/vert, unquantized)
#   4095.0  -> compact   : (uint16 % 4096) / 4095
#   4096.0  -> wide      : signed int16 / 4096
#   32767.0 -> int16_norm: signed int16 / 32767
#
# A block is only accepted as a divisor table when every entry matches one of
# these values, so genuine hashes are never mistaken for divisors.
_UV_KNOWN_DIVISORS = (0.0, 4095.0, 4096.0, 32767.0)

def _uv_divisor_candidates(raw4_list):
    """Decode a list of 4-byte chunks to float32 divisors, or return None if any
    value is not a recognised divisor (i.e. the block is not a divisor table)."""
    out = []
    for _b in raw4_list:
        if len(_b) != 4:
            return None
        _v = unpack('<f', _b)[0]
        if _v not in _UV_KNOWN_DIVISORS:
            return None
        out.append(_v)
    return out

def _encoding_from_divisor(div):
    """Map a divisor float to an encoding name, or None if not a usable divisor."""
    if div == 0.0:
        return 'float32'
    if div == 4096.0:
        return 'wide'
    if div == 32767.0:
        return 'int16_norm'
    if div == 4095.0:
        return 'compact'
    return None

def _resolve_uv_encoding(divisor, probe_plausible_f32, compact_ok):
    """Returns the encoding for one UV set: 'float32', 'wide', 'compact', or 'int16_norm'.
    Divisor table is authoritative; float32 is double-checked via byte probe to guard
    against a stray entry producing NaN geometry. Falls back to probe + magnitude
    heuristic when no table is present."""
    if divisor is not None:
        _enc = _encoding_from_divisor(divisor)
        if _enc == 'float32':
            return 'float32' if probe_plausible_f32 else 'int16_norm'
        if _enc is not None:
            return _enc
    if probe_plausible_f32:
        return 'float32'
    return 'compact' if compact_ok else 'int16_norm'


class ByteReader:
    @staticmethod
    def int8(f):
        b = f.read(1)
        i = unpack('<b', b)[0]
        return i
    @staticmethod
    def bool(f):
        b = f.read(1)
        i = unpack('<b', b)[0]
        if i == 0:
            return False
        elif i == 1:
            return True
        else:
            raise Exception("Byte at {v} wasn't a boolean".format(v=f.tell()))
    @staticmethod
    def uint8(f):
        b = f.read(1)
        i = unpack('<B', b)[0]
        return i
    @staticmethod
    def int16(f):
        return unpack('<h', f.read(2))[0]
    @staticmethod
    def uint16(f):
        b = f.read(2)
        i = unpack('<H', b)[0]
        return i
    @staticmethod
    def hash(f):
        b = f.read(8)
        return b
    @staticmethod
    def guid(f):
        return f.read(16)
    @staticmethod
    def int32(f):
        b = f.read(4)
        i = unpack('<i',b)[0]
        return i
    @staticmethod
    def uint32(f):
        b = f.read(4)
        i = unpack('<I',b)[0]
        return i
    @staticmethod
    def uint64(f):
        b = f.read(8)
        i = unpack('<Q',b)[0]
        return i
    @staticmethod
    def int64(f):
        b = f.read(8)
        i = unpack('<q', b)[0]
        return i
    @staticmethod
    def string(f,length):
        b = f.read(length)
        return "".join(chr(x) for x in b)
    @staticmethod
    def name(f):
        return br.string(f,br.uint16(f))
    @staticmethod
    def path(f):
        b = f.read(4)
        length = unpack('<i', b)[0]
        b = f.read(length)
        return "".join(chr(x) for x in b)
    @staticmethod
    def hashtext(f):
        b = f.read(4)
        length = unpack('<i', b)[0]
        f.seek(4,1)
        b = f.read(length)
        return "".join(chr(x) for x in b)
    @staticmethod
    def float(f):
        b = f.read(4)
        fl = unpack('<f',b)[0]
        return fl
    @staticmethod
    def vector3(f):
        b = f.read(12)
        return unpack('<fff', b)
    @staticmethod
    def dvector3(f):
        #double vector 3
        b = f.read(24)
        return unpack('<ddd', b)
    @staticmethod
    def vector4(f):
        b = f.read(16)
        return unpack('<ffff', b)
    @staticmethod
    def int16_norm(f):
        i = unpack('<H', f.read(2))[0]
        v = i ^ 2**15
        v -= 2**15
        v /= 2**15 - 1
        return v
    @staticmethod
    def uv_unorm_u(f):
        return (unpack('<H', f.read(2))[0] % 4096) / 4095.0
    @staticmethod
    def uv_unorm_v(f):
        return (unpack('<H', f.read(2))[0] % 4096) / 4095.0
    @staticmethod
    def uint16_norm(f):
        int16 = unpack('<H', f.read(2))[0]
        return int16 / 2 ** 16
    @staticmethod
    def uint8_norm(f):
        uint8 = unpack('<B', f.read(1))[0]
        maxint = (2 ** 8)-1
        return uint8 / maxint
    @staticmethod
    def int8_norm(f):
        int8 = unpack('<B', f.read(1))[0]
        v = int8 ^ 2**7
        v -= 2**7
        v /= 2**7 -1
        return v
    @staticmethod
    def X10Y10Z10W2_normalized(f):
        i = unpack('<I', f.read(4))[0]  # get 32bits of data

        x = i >> 0
        x = ((x & 0x3FF) ^ 512) - 512

        y = i >> 10
        y = ((y & 0x3FF) ^ 512) - 512

        z = i >> 20
        z = ((z & 0x3FF) ^ 512) - 512

        w = i >> 30
        w = w & 0x1

        vectorLength = math.sqrt(x ** 2 + y ** 2 + z ** 2)
        # # print(x,y,z)
        if vectorLength != 0:
            x /= vectorLength
            y /= vectorLength
            z /= vectorLength
        return [x, y, z, w]
    @staticmethod
    def matrix_4x4(f):
        # 16 floats stored column by column: row r holds every fourth one, starting at r
        # (read at once - a model has one per bone per mesh)
        v = unpack('<16f', f.read(64))
        return Matrix((v[0::4], v[1::4], v[2::4], v[3::4]))
class BytePacker:
    @staticmethod
    def int8(v):
        return pack('<b', v)
    @staticmethod
    def uint8(v):
        return pack('<B', v)
    @staticmethod
    def uint8_norm(v):
        if 0.0 <= v <= 1.0:
            i = max(0, min(int(v * ((2 ** 8)-1)), 255))
        else:
            raise Exception("Couldn't normalize value as uint8Norm, "
                            "it wasn't between 0.0 and 1.0. Unknown max value."
                            +str(v))
        return pack('<B', i)
    @staticmethod
    def int16(v):
        return pack('<h', v)
    @staticmethod
    def uint16(v):
        return pack('<H', v)
    @staticmethod
    def int16_norm(v):
        # print(v)
        if -1.0 <= v <= 1.0:
            # if v >= 0:
            #     v = int(abs(v) * (2 ** 15))
            # else:
            #     v = 2 ** 16 - int(abs(v) * (2 ** 15))
            # the game's scale: 1.0 is 32767 (9,246 of its UV sets end exactly there; mmb_scan5)
            v = max(min(int(round(v * 32767)), 32767), -32767)
        else:
            raise Exception("Couldn't normalize value as int16Norm, it wasn't between -1.0 and 1.0. Unknown max value.")
        return pack('<h', v)
    @staticmethod
    def uv_unorm_u(v):
        return pack('<H', max(0, min(4095, int(round(v * 4095)))))
    @staticmethod
    def uv_unorm_v(v):
        return pack('<H', max(0, min(4095, int(round(v * 4095)))))
    @staticmethod
    def uint16_norm(v):
        if 0.0 < v < 1.0:
            i = v * (2 ** 16) - 1
            i = int(i)
        else:
            raise Exception("Couldn't normalize value as uint16Norm, it wasn't between -1.0 and 1.0. Unknown max value.")
        return pack('<H', i)
    @staticmethod
    def float16(v):
        f32 = np.float32(v)
        f16 = f32.astype(np.float16)
        b16 = f16.tobytes()
        return b16
    @staticmethod
    def int32(v):
        return pack('<i', v)
    @staticmethod
    def uint32(v):
        return pack('<I', v)
    @staticmethod
    def uint64(v):
        return pack('<Q', v)
    @staticmethod
    def int64(v):
        return pack('<q', v)
    @staticmethod
    def float(v):
        return pack('<f', v)
    @staticmethod
    def X10Y10Z10W2(x,y,z,w):
        if x >= 0:
            x = int(abs(x) * 2 ** 9)
        else:
            x = 2**10 - int(abs(x) * 2 ** 9)
        if y >= 0:
            y = int(abs(y) * 2 ** 9)
        else:
            y = 2**10 - int(abs(y) * 2 ** 9)
        if z >= 0:
            z = int(abs(z) * 2 ** 9)
        else:
            z = 2**10 - int(abs(z) * 2 ** 9)


        w = int(w)


        x = (abs(x) & 0x3FF)
        y = (abs(y) & 0x3FF) << 10
        z = (abs(z) & 0x3FF) << 20
        w = (abs(w) & 0x3) << 30

        v = x | y | z | w
        return pack("<I", v)

br = ByteReader
bp = BytePacker

def CopyFile(read,write,offset,size,buffer_size=500000):
    read.seek(offset)
    chunks = size // buffer_size
    for o in range(chunks):
        write.write(read.read(buffer_size))
    write.write(read.read(size%buffer_size))
def get_merged_mmb(mmb):
    files = []
    if str(mmb).lower().endswith(("mmb", ".mmb.bak")):     # (a .bak the tool kept is a whole .mmb too)
        files.append(mmb)
    else:
        i = 0
        while True:
            current_file = f"{str(mmb)[:-1]}{i}"
            if os.path.isfile(current_file):
                files.append(current_file)
                i += 1
            else:
                break

    f = io.BytesIO()
    for file_dir in files:
        with open(file_dir, 'rb') as file:
            f.write(file.read())
    return f

class Asset:
    def __init__(self):
        self.magic = ""
        self.version = 0
        self.size = 0
    def parse(self,f):
        self.magic = br.string(f,3)
        self.version = br.uint8(f)
        self.size = br.uint32(f)
        if self.version >= 15:
            f.seek(4, 1)  # 4-byte header skip for v15+

class SkeletalMeshAsset(Asset):
    class Mesh:
        class LOD:
            def __init__(self, parent_mesh,index):
                self.start_offset = 0
                self.parent_mesh:SkeletalMeshAsset.Mesh = parent_mesh
                self.index = index
                self.vertex_count = 0
                self.index_count = 0
                self.size_a = 0
                self.vertex_data_offset_a = 0
                self.vertex_data_offset_b = 0
                self.face_block_offset = 0
                self.data_offset = 0
                self.data_size = 0
                self.data_offset_file_pos = 0   # file position of the data_offset uint32 field
                self.blender_obj_name = ""  # set at import time; used by exporter to find the object
                self.is_header_lod = False
                self.vertex_end_bytes = None
                self.normals_end_bytes = None
                self.faces_end_bytes = None
                self.data_start = 0  # offset within mesh_file BytesIO where this LOD's block begins
                self.lod_unk = 0  # v11 only: unknown uint32
                # exported vc when _write_mod_file used the cloth slot-preserving layout
                self.exported_slot_identity = 0
                # appended slot -> mmb_vertex_order source, from the export-time
                # vertex set (includes seam-split duplicates the Blender mesh lacks)
                self.exported_append_sources = {}
                # sim budget reuse: orphaned slots rewritten with new geometry
                self.exported_sim_reused = set()
                # sim slots whose position changed vs source (a sim MOVE)
                self.exported_sim_moved = set()
                # sim slots whose constraints are rebuilt, and whether the sim grew past its budget
                self.exported_sim_rebuilt = set()
                self.exported_sim_grown = False
                # sim tri slots present in the CURRENT mesh (excl. phantoms)
                self.exported_sim_valid_tris = None
                # first appended slot index (== original vc) of the last slot export
                self.exported_append_base = 0

            @property
            def lod_field_offset(self):
                """Extra byte offset applied to every LOD header field after vc. v11 has an extra uint32"""
                return 4 if self.parent_mesh.parent_sk_mesh.version == 11 else 0

            def parse(self, f):
                self.start_offset = f.tell()
                self.vertex_count = br.uint32(f)
                if self.parent_mesh.parent_sk_mesh.version == 11:
                    self.lod_unk = br.uint32(f)
                self.index_count = br.uint32(f)
                self.size_a = br.uint32(f)  # seems to be face_block_offset divided by 2
                self.vertex_data_offset_a = br.uint32(f)
                self.vertex_data_offset_b = br.uint32(f)
                self.face_block_offset = br.uint32(f)
                self.data_offset_file_pos = f.tell()
                self.data_offset = br.uint32(f)
                self.data_size = br.uint32(f)
                br.float(f)                     # (the LOD's screen size: not used here)
                if self.data_offset < self.parent_mesh.parent_sk_mesh.size:
                    self.is_header_lod = True
                    if _DEBUG:
                        print("Lod ", self.index, "is in header.")

            def write(self, f):
                f.seek(self.start_offset)
                f.write(bp.uint32(self.vertex_count))
                if self.parent_mesh.parent_sk_mesh.version == 11:
                    f.write(bp.uint32(self.lod_unk))
                f.write(bp.uint32(self.index_count))
                f.write(bp.uint32(int(self.face_block_offset / 2)))
                f.write(bp.uint32(self.vertex_data_offset_a))
                f.write(bp.uint32(self.vertex_data_offset_b))
                f.write(bp.uint32(self.face_block_offset))
                f.write(bp.uint32(self.data_offset))
                f.write(bp.uint32(self.data_size))


            def _rows(self, raw_mesh_file, offset, stride):
                """The LOD's vertex rows (vertex_count x stride bytes) from `offset`, or None when the
                file is shorter (then the per-value readers run, and fail as they always have)."""
                n = self.vertex_count
                buf = raw_mesh_file.getbuffer() if hasattr(raw_mesh_file, "getbuffer") else None
                if buf is None or n <= 0 or stride <= 0 or offset < 0 or offset + n * stride > len(buf):
                    return None
                return np.frombuffer(buf, np.uint8, n * stride, offset).reshape(n, stride)

            def get_vertex_positions(self, raw_mesh_file):
                # (all at once where the rows are all there: the same numbers as one value at a time)
                mesh = self.parent_mesh
                R = self._rows(raw_mesh_file, self.vertex_data_offset_a, mesh.vertex_stride)
                if R is not None and mesh.position_type == 0 and mesh.vertex_stride >= 8:
                    raw = R[:, :8].copy().view("<u2").astype(np.int64)
                    xyz = ((raw[:, :3] ^ 2 ** 15) - 2 ** 15) / (2 ** 15 - 1)
                    w = ((raw[:, 3] ^ 2 ** 15) - 2 ** 15).astype(np.float64)    # (br.int16: signed)
                    return list(map(tuple, (xyz * w[:, None]).tolist()))
                if R is not None and mesh.position_type == 1 and mesh.vertex_stride >= 12:
                    return list(map(tuple, R[:, :12].copy().view("<f4").astype(np.float64).tolist()))
                if R is not None and mesh.position_type not in (0, 1):
                    return [(0.0, 0.0, 0.0)] * self.vertex_count
                vertices = []
                mesh = self.parent_mesh
                stride = mesh.vertex_stride
                f = raw_mesh_file
                f.seek(self.vertex_data_offset_a)
                pos = (0.0,0.0,0.0)
                for v in range(self.vertex_count):
                    stride_start = f.tell()
                    if mesh.position_type == 0:
                        x = br.int16_norm(f)
                        y = br.int16_norm(f)
                        z = br.int16_norm(f)
                        w = br.int16(f)
                        pos = (x*w,y*w,z*w)
                    elif mesh.position_type == 1:
                        x = br.float(f)
                        y = br.float(f)
                        z = br.float(f)
                        pos = (x,y,z)
                    f.seek(stride_start + stride)
                    vertices.append(pos)
                return vertices

            def get_bone_weights(self, raw_mesh_file):
                bone_weights = []
                stride = self.parent_mesh.vertex_stride
                f = raw_mesh_file
                # Detect stride-32 layout
                stride32_layout = None
                if stride == 32 and self.vertex_count > 0:
                    n_slots = len(self.parent_mesh.mesh_bones)
                    f.seek(self.vertex_data_offset_a + 8)
                    peek = f.read(24)
                    w8_u16 = [unpack('<H', peek[i * 2:i * 2 + 2])[0] for i in range(8)]
                    if sum(w8_u16) == 32767:
                        stride32_layout = 'A'
                    else:
                        c12_idx = list(peek[12:24])
                        if n_slots <= 256 and all(0 <= x < n_slots for x in c12_idx):
                            stride32_layout = 'C'
                        else:
                            stride32_layout = 'B'

                f.seek(self.vertex_data_offset_a)
                for v in range(self.vertex_count):
                    iw = {}
                    stride_start = f.tell()
                    if stride == 12:
                        # 4x uint8 bone slot indices, no weight bytes - Weight 1.0 on first index
                        f.seek(8, 1)
                        indices = [br.uint8(f) for _ in range(4)]
                        iw[indices[0]] = 1.0
                    elif stride == 16:
                        if self.parent_mesh.position_type == 1:
                            # Float XYZ position (12b) + 1x uint8 bone slot index + 3b padding.
                            # Same as stride=12 (weight 1.0 on first index) but with float positions.
                            f.seek(12, 1)
                            index = br.uint8(f)
                            iw[index] = 1.0
                        else:
                            # Int16 position (8b) + 4x uint8_norm weights + 4x uint8 indices
                            f.seek(8, 1)
                            weight_count = 4
                            weights = []
                            for w in range(weight_count):
                                weight = br.uint8_norm(f)
                                if weight > 0.0:
                                    weights.append(weight)
                            for i in range(weight_count):
                                if i < len(weights):
                                    iw[br.uint8(f)] = weights[i]
                                else:
                                    f.seek(1, 1)
                    elif stride == 20:
                        pos_skip = 12 if self.parent_mesh.position_type == 1 else 8
                        f.seek(pos_skip, 1)
                        remaining = stride - pos_skip
                        index_count = 4
                        weight_count = (remaining - index_count) // 2
                        weights = [br.uint16(f) / 32767.0 for _ in range(weight_count)]
                        indices = [br.uint8(f) for _ in range(index_count)]
                        for i in range(weight_count):
                            if weights[i] > 0.0:
                                iw[indices[i]] = weights[i]
                    elif stride == 32:
                        f.seek(8, 1)
                        if stride32_layout == 'A':
                            # Layout A: 8x uint16 weights, 8x uint8 indices
                            w8 = [br.uint16(f) / 32767.0 for _ in range(8)]
                            idx8 = [br.uint8(f) for _ in range(8)]
                            for i in range(8):
                                if w8[i] > 0.0:
                                    iw[idx8[i]] = iw.get(idx8[i], 0.0) + w8[i]
                        elif stride32_layout == 'C':
                            # Layout C: 12x uint8 weights, 12x uint8 indices
                            w12 = [br.uint8(f) for _ in range(12)]
                            idx12 = [br.uint8(f) for _ in range(12)]
                            for i in range(12):
                                wt = w12[i] / 255.0
                                if wt > 0.0:
                                    iw[idx12[i]] = iw.get(idx12[i], 0.0) + wt
                        else:
                            # Layout B: 6x uint8 weights, pad2, 6x uint16 indices, pad4
                            weights = [br.uint8_norm(f) for _ in range(6)]
                            f.seek(2, 1)  # skip 2 padding bytes
                            indices = [br.uint16(f) for _ in range(6)]
                            for i in range(6):
                                if weights[i] > 0.0:
                                    iw[indices[i]] = iw.get(indices[i], 0.0) + weights[i]
                    elif stride == 36:
                        f.seek(12, 1)
                        weights = [br.uint16(f) / 32767.0 for _ in range(8)]
                        indices = [br.uint8(f) for _ in range(8)]
                        for i in range(8):
                            if weights[i] > 0.0:
                                iw[indices[i]] = weights[i]
                    elif stride == 40:
                        f.seek(8, 1)
                        weights = [br.uint16(f) / 32767.0 for _ in range(8)]
                        indices = [br.uint16(f) for _ in range(8)]
                        for i in range(8):
                            if weights[i] > 0.0:
                                iw[indices[i]] = weights[i]
                    elif stride == 44:
                        pos_skip = 12 if self.parent_mesh.position_type == 1 else 8
                        f.seek(pos_skip, 1)
                        weight_count = 12
                        weights = [br.uint8_norm(f) for _ in range(weight_count)]
                        indices = [br.uint16(f) for _ in range(weight_count)]
                        for i in range(weight_count):
                            if weights[i] > 0.0:
                                iw[indices[i]] = weights[i]
                    else:
                        pos_length = 12 if self.parent_mesh.position_type == 1 else 8
                        f.seek(pos_length, 1)
                        weight_count = int((stride - pos_length) / 2)
                        weights = []
                        for w in range(weight_count):
                            weight = br.uint8_norm(f)
                            if weight > 0.0:
                                weights.append(weight)
                        for i in range(weight_count):
                            if i < len(weights):
                                iw[br.uint8(f)] = weights[i]
                            else:
                                f.seek(1, 1)
                    f.seek(stride_start + stride)
                    bone_weights.append(iw)
                return bone_weights

            def get_triangles(self,raw_mesh_file):
                """
                Seeks to Lod.face_block_offset and reads all triangle indices.
                :param raw_mesh_file: file that is exported by SkeletalMeshAsset.Mesh.extract_mesh_file()
                :return: a List of Tuples containing 3 vertex indices to form a triangle.
                """
                tris = []
                f = raw_mesh_file
                f.seek(self.face_block_offset)
                use_uint32 = False
                if self.index_count > 0:
                    # Detect uint32 indices
                    if self.size_a == self.face_block_offset // 4 and self.size_a != self.face_block_offset // 2:
                        use_uint32 = True
                    else:
                        peek_bytes = f.read(16)
                        f.seek(self.face_block_offset)
                        if len(peek_bytes) >= 16:
                            import struct as _struct
                            hi_words = [_struct.unpack('<H', peek_bytes[i:i + 2])[0]
                                        for i in range(2, 16, 4)]
                            use_uint32 = all(v == 0 for v in hi_words)
                n_tri = int(self.index_count/3)
                buf = raw_mesh_file.getbuffer() if hasattr(raw_mesh_file, "getbuffer") else None
                size = 4 if use_uint32 else 2
                if buf is not None and n_tri > 0 and self.face_block_offset + n_tri * 3 * size <= len(buf):
                    T = np.frombuffer(buf, "<u4" if use_uint32 else "<u2", n_tri * 3, self.face_block_offset)
                    return list(map(tuple, T.reshape(n_tri, 3).tolist()))
                for i in range(n_tri):
                    if use_uint32:
                        f1 = br.uint32(f)
                        f2 = br.uint32(f)
                        f3 = br.uint32(f)
                    else:
                        f1 = br.uint16(f)
                        f2 = br.uint16(f)
                        f3 = br.uint16(f)
                    tris.append((f1,f2,f3))
                return tris


            def get_normals(self,raw_mesh_file):
                normals = []
                stride = self.parent_mesh.normals_stride
                color_in_normals = getattr(self.parent_mesh, 'color_in_normals', True)
                color_count = self.parent_mesh.color_count if color_in_normals else 0
                f = raw_mesh_file
                f.seek(self.vertex_data_offset_b)
                v = Vector((0.0,0.0,1.0))
                self._all_w_zero = True # If all w values are zero, the normals store non-surface data (e.g. VAT).
                self._tangent_space = False # Normals stored in tangent space: x axis non-negative across all verts.
                _raw_x_min = 1.0
                # (all the values at once where the rows are all there; each normal still made and
                # normalised by mathutils, as before)
                nt = self.parent_mesh.normal_type
                R = self._rows(raw_mesh_file, self.vertex_data_offset_b, stride)
                c0 = 4 * color_count
                if R is not None and nt == 0 and stride >= c0 + 4:
                    b = R[:, c0:c0 + 4].astype(np.int64)
                    xyz = ((b[:, :3] ^ 2 ** 7) - 2 ** 7) / (2 ** 7 - 1)
                    w = b[:, 3]                         # (br.int8 - signed)
                    w = np.where(w > 127, w - 256, w)
                    rx = xyz[:, 0]
                    _raw_x_min = min(1.0, float(rx.min()))
                    self._all_w_zero = not bool((w != 0).any())
                    X, Y, Z = ((rx * -1) * w).tolist(), (xyz[:, 1] * w).tolist(), (xyz[:, 2] * w).tolist()
                    for x, y, z in zip(X, Y, Z):
                        v = Vector((x, y, z)).normalized()
                        v.negate()
                        normals.append(v)
                    if _raw_x_min > -0.05:
                        self._tangent_space = True
                    return normals
                if R is not None and nt == 1 and stride >= c0 + 12:
                    F = R[:, c0:c0 + 12].copy().view("<f4").astype(np.float64)
                    self._all_w_zero = False
                    _raw_x_min = min(1.0, float(F[:, 0].min()))
                    for x, y, z in zip((F[:, 0] * -1).tolist(), F[:, 1].tolist(), F[:, 2].tolist()):
                        normals.append(Vector((x, y, z)).normalized())
                    if _raw_x_min > -0.05:
                        self._tangent_space = True
                    return normals
                for i in range(self.vertex_count):
                    stride_start = f.tell()
                    if self.parent_mesh.normal_type == 0:
                        # Layout: color(4*cc) | tangent(4) | normal(4) | UV(4*uv_count)
                        f.seek(4 * color_count, 1)  # skip color (0 bytes if no color)
                        raw_x = br.int8_norm(f)
                        if raw_x < _raw_x_min:
                            _raw_x_min = raw_x
                        x = raw_x * -1
                        y = br.int8_norm(f)
                        z = br.int8_norm(f)
                        w = br.int8(f)
                        if w != 0:
                            self._all_w_zero = False
                        v = Vector((x*w, y*w, z*w)).normalized()
                        v.negate()  # TODO not sure about this
                    elif self.parent_mesh.normal_type == 1:
                        # Layout: color(4*cc) | normal(12f) | tangent(12f) | sign(4f) | UV
                        f.seek(4 * color_count, 1)  # skip colors before float normal (0 bytes if no color)
                        self._all_w_zero = False
                        raw_x = br.float(f)
                        if raw_x < _raw_x_min:
                            _raw_x_min = raw_x
                        x = raw_x * -1
                        y = br.float(f)
                        z = br.float(f)
                        v = Vector((x,y,z)).normalized()
                    f.seek(stride_start + stride)
                    normals.append(v)
                # If raw x never goes below -0.05, the x axis is non-negative i.e. tangent-space encoding.
                # Cannot decode to object-space normals without the tangent basis; fall back to computed.
                if _raw_x_min > -0.05:
                    self._tangent_space = True
                return normals

            def get_uvs(self,raw_mesh_file, index=0):
                """
                Seeks to Lod.vertex_data_offset_b and reads all UV data.
                :param raw_mesh_file: file that is exported by SkeletalMeshAsset.Mesh.extract_mesh_file()
                :return: a List of Tuples containing 2 floats as UV coordinates.
                """
                uvs = []
                stride = self.parent_mesh.normals_stride
                color_in_normals = getattr(self.parent_mesh, 'color_in_normals', True)
                color_count = self.parent_mesh.color_count if color_in_normals else 0
                normal_type = self.parent_mesh.normal_type
                f = raw_mesh_file
                f.seek(self.vertex_data_offset_b)

                # --- UV encoding detection ---
                # Per-set encoding comes from the binary divisor table (uv_divisors).
                # Falls back to float32 probe then compact/int16_norm when mesh has no table.
                _divs = getattr(self.parent_mesh, 'uv_divisors', None)

                # Normal block before the UV region
                #  normal_type 0 :  8 bytes (tangent(4)+normal(4))
                #  normal_type 1 : 28 bytes (float normal(12)+tangent(12)+sign(4))
                #  Float32 UV sets are 8 bytes wide, so field offsets accumulate variable widths.
                if normal_type == 0:
                    _normal_block_size = 8
                else:
                    _normal_block_size = 12 + 12 + 4
                _color_prefix = 4 * color_count

                # UV sets are packed at the END of the normals stride. When the
                # divisor table is present, anchor the start offset from the stride
                # end (stride - total_uv_bytes) so meshes with non-standard normal
                # block sizes land correctly. Without a table, use the forward guess.
                _cur_off = _color_prefix + _normal_block_size
                if _divs:
                    _nuv = max(1, self.parent_mesh.uv_count)
                    _total_uv_bytes = sum(8 if d == 0.0 else 4 for d in _divs[:_nuv])
                    _cur_off = max(_cur_off, stride - _total_uv_bytes)
                _uv_field_off = _cur_off
                _target_enc = 'int16_norm'
                start_pos = f.tell()
                # (the whole vertex block read once, every field taken from it as arrays: the same values
                # as reading vertex by vertex, without a seek and a read per value)
                import numpy as _np
                _n = self.vertex_count
                _blk = [f.read(_n * stride) if _n > 0 else b""]

                def _bytes_to(end):
                    # (a field past the stride reads on into the bytes that follow - the next vertex's, or
                    # after the last vertex whatever the file holds next - exactly as a read there would)
                    if len(_blk[0]) < end:
                        f.seek(start_pos)
                        _blk[0] = f.read(end)
                        if len(_blk[0]) < end:
                            _blk[0] = _blk[0] + bytes(end - len(_blk[0]))
                    return _np.frombuffer(_blk[0], dtype=_np.uint8)

                def _field(off, dt):
                    w = _np.dtype(dt).itemsize
                    allb = _bytes_to(max(_n * stride, (_n - 1) * stride + off + w))
                    if off + w <= stride:
                        return allb[:_n * stride].reshape(_n, stride)[:, off:off + w].copy().view(dt).reshape(_n)
                    idx = _np.arange(_n)[:, None] * stride + off + _np.arange(w)[None, :]
                    return allb[idx].copy().view(dt).reshape(_n)
                for _ui in range(index + 1):
                    _div = _divs[_ui] if (_divs is not None and _ui < len(_divs)) else None
                    _plausible_f32 = False
                    _compact_ok = True
                    if _n > 0:
                        with _np.errstate(invalid='ignore', over='ignore'):   # (a probe: bytes that may not be floats)
                            _fv = _field(_cur_off, '<f4').astype(_np.float64)
                        _ok = (_fv == _fv) & ((_fv == 0.0) | ((_np.abs(_fv) > 1e-4) & (_np.abs(_fv) < 500)))
                        _pl = int(_ok.sum())
                        if _div is None:
                            # Both axes must be small for compact; large values
                            # on either axis rule it out (% 4096 would shred them).
                            _ru = _field(_cur_off, '<i2').astype(_np.int32)
                            _rv = _field(_cur_off + 2, '<i2').astype(_np.int32)
                            if bool(((_np.abs(_ru) > 8191) | (_np.abs(_rv) > 8191)).any()):
                                _compact_ok = False
                        _plausible_f32 = (_pl / _n) > 0.90
                    _enc = _resolve_uv_encoding(_div, _plausible_f32, _compact_ok)
                    _uv_field_off = _cur_off
                    _target_enc = _enc
                    _cur_off += 8 if _enc == 'float32' else 4
                f.seek(start_pos)

                _is_float32 = (_target_enc == 'float32')
                use_wide = (_target_enc == 'wide')
                use_compact = (_target_enc == 'compact')

                if _n > 0:
                    if _is_float32:
                        _u = _field(_uv_field_off, '<f4').astype(_np.float64)
                        _v = _field(_uv_field_off + 4, '<f4').astype(_np.float64)
                    elif use_wide:
                        _u = _field(_uv_field_off, '<i2').astype(_np.float64) / 4096.0
                        _v = _field(_uv_field_off + 2, '<i2').astype(_np.float64) / 4096.0
                    elif use_compact:
                        _u = (_field(_uv_field_off, '<u2').astype(_np.int64) % 4096) / 4095.0
                        _v = (_field(_uv_field_off + 2, '<u2').astype(_np.int64) % 4096) / 4095.0
                    else:
                        _u = _field(_uv_field_off, '<i2').astype(_np.float64) / (2 ** 15 - 1)
                        _v = _field(_uv_field_off + 2, '<i2').astype(_np.float64) / (2 ** 15 - 1)
                    uvs = list(zip(_u.tolist(), _v.tolist()))
                f.seek(start_pos + _n * stride)

                # Record which encoding was used for this UV set so callers can report it without re-running detection.
                if _is_float32:
                    _encoding_name = 'Float32'
                elif use_wide:
                    _encoding_name = 'Wide'
                elif use_compact:
                    _encoding_name = 'Compact'
                else:
                    _encoding_name = 'Int16'
                if not hasattr(self, 'last_uv_encodings'):
                    self.last_uv_encodings = {}
                self.last_uv_encodings[index] = _encoding_name

                return uvs

            def get_color(self,raw_mesh_file, index=0):
                """
                Seeks to Lod.vertex_data_offset_b and reads all Color data.
                :param raw_mesh_file: file that is exported by SkeletalMeshAsset.Mesh.extract_mesh_file()
                :return: a List of Tuples containing 4 floats as RGBA coordinates.
                """

                # If color is not present in the normals stride, return white.
                if not getattr(self.parent_mesh, 'color_in_normals', True):
                    return [(1.0, 1.0, 1.0, 1.0)] * self.vertex_count

                colors = []
                stride = self.parent_mesh.normals_stride
                normal_type = self.parent_mesh.normal_type
                f = raw_mesh_file
                f.seek(self.vertex_data_offset_b)
                # color(4*cc) | normal | ... : this set's 4 bytes of each vertex, read as one block
                import numpy as _np
                _n = self.vertex_count
                if _n > 0:
                    _off = index * 4 if normal_type in (0, 1) else 0
                    _blk = f.read(_n * stride)
                    if len(_blk) < _n * stride:
                        _blk = _blk + bytes(_n * stride - len(_blk))
                    _rows = _np.frombuffer(_blk, dtype=_np.uint8).reshape(_n, stride)
                    _c = _rows[:, _off:_off + 4].astype(_np.float64) / ((2 ** 8) - 1)
                    colors = [tuple(r) for r in _c.tolist()]
                return colors

            def write_vertex_position(self,file,pos=(0.0,0.0,0.0),scale=None):
                """
                Writes a single vertex position into file at the current position and skips to the end of stride.
                :param file: file to write on
                :param pos: (x,y,z) world-space position in the same units get_vertex_positions returns.
                :param scale: the per-vertex w value read from the original file.
                              For position_type 0: world = int16_norm(raw) * w,
                              so the inverse is raw = round(world / w * 32767), packed as int16.
                              If None or 0, the vertex is skipped (zero-displacement override).
                :return:
                """
                f = file
                x = pos[0]
                y = pos[1]
                z = pos[2]
                stride = self.parent_mesh.vertex_stride
                stride_start = f.tell()
                if self.parent_mesh.position_type == 0:
                    if scale is None or scale == 0:
                        f.seek(stride_start + stride)
                        return
                    # Auto-expand scale if vertex exceeds original bounds (e.g. after scaling up)
                    max_abs = max(abs(x), abs(y), abs(z))
                    if max_abs >= abs(scale):
                        scale = min(32767, int(max_abs) + 1)
                    f.write(bp.int16_norm(max(-1.0, min(1.0, x / scale))))
                    f.write(bp.int16_norm(max(-1.0, min(1.0, y / scale))))
                    f.write(bp.int16_norm(max(-1.0, min(1.0, z / scale))))
                    f.write(bp.int16(scale))
                elif self.parent_mesh.position_type == 1:
                    f.write(bp.float(x))
                    f.write(bp.float(y))
                    f.write(bp.float(z))
                f.seek(stride_start + stride)

        def __init__(self,parent_sk_mesh, index=0):
            self.parent_sk_mesh:SkeletalMeshAsset = parent_sk_mesh
            self.index = index
            self.name = ""
            self.name_offset = 0        # byte offset of the uint16 length prefix in the source file
            self.name_length = 0        # original byte count of the name field (from the uint16 prefix)
            self.pending_rename_new = ""  # staged mesh rename — applied to _MOD copy on next export
            self.zeroed_out_in_session = False # True if mesh was zeroed out this session
            self.zeroed_out_in_mmb = False     # True if mesh was zeroed out in the mmb
            self.lod_count = 0
            self.lod_info_type = 0
            self.lods = []
            self.vertex_stride = 0
            self.normals_stride = 0
            self.mesh_bones = {}
            self.mesh_bone_file_offsets = []  # file offset of each slot's 2-byte skeleton index field
            self.pending_bone_remaps = {}     # Applied on export
            self.pending_bone_additions = []  # Appended to bone table on export
            self.u_count_offset = 0           # file offset of the 2-byte u_count field
            self.bone_table_end_offset = 0    # file offset immediately after the last bone slot
            self.color_count = 0
            self.uv_count = 0
            self.normal_type = 0 # 0:int8_norm 1:floats
            self.color_in_normals = True # False when color_count not in normals stride
            self.position_type = 0 # 0:int16_norm 1:floats
            self.mesh_file = None  # BytesIO of reversed ordered LOD mesh data (used by create_mesh_file)
        def parse(self, f):
            version = self.parent_sk_mesh.version

            self.name_offset = f.tell()
            _nlen = unpack('<H', f.read(2))[0]
            self.name_length = _nlen
            self.name = br.string(f, _nlen).rstrip('\x00')
            f.seek(48, 1)  # some kind of matrix
            f.seek(1, 1)
            if version == 11:
                f.seek(1, 1) # skip x_count
                _xc = br.uint16(f)
                # (v11's declaration is the same kind as later versions': it fills both rows of every
                # v11 model in the game - amt_mmb_format_scan, Dec 2026)
                self.vertex_decl_raw = list(unpack('<%dI' % _xc, f.read(4 * _xc)))
            else:
                x_count = br.uint8(f)
                f.seek(1, 1)
                # the vertex declaration (one uint32 per element): kept for decl_io
                self.vertex_decl_raw = list(unpack('<%dI' % x_count, f.read(4 * x_count)))
            self.u_count_offset = f.tell()
            u_count = br.uint16(f)
            for b in range(u_count):
                matrix = br.matrix_4x4(f)
                offset = f.tell()
                bone_index = br.uint16(f)
                self.mesh_bone_file_offsets.append(offset)
                self.mesh_bones[bone_index] = matrix
            self.bone_table_end_offset = f.tell()

            # --- Pre-LOD section ---
            # root_bone_index: present only when u_count > 0, and absent for v12 entirely.
            # lod_info_type: present for v14,v15/v16/v17 always; absent for v11/v12/v13.
            #   v11/v12:        no root_bone_index, no lod_info_type
            #   v13, u>0:       root_bone_index[1]  lod_info_type[1]
            #   v13, u==0:      (no root_bone_index, no lod_info_type)
            #   v14, u>0:       root_bone_index[1]  lod_info_type[1]
            #   v14, u==0:      lod_info_type[1]
            #   v15/16/17, u>0: root_bone_index[2]  lod_info_type[1]
            #   v15/16/17, u==0: lod_info_type[1]
            if u_count > 0 and version not in (11, 12):
                if version in (13, 14):
                    # v13/v14: 1-byte root_bone_index - but two v14 game files
                    # (vh_turret_anti_air_weapon_01, vh_turret_flame_weapon_01) carry a 2-byte one,
                    # which read as "no LODs" and then as garbage. Told apart by what follows:
                    # lod_info_type (0/2), a LOD count of 1-8 and the 4-byte LOD map's first byte.
                    _at = f.tell()
                    _p = f.read(8)
                    f.seek(_at)
                    _one = len(_p) >= 3 and _p[1] in (0, 2) and 1 <= _p[2] <= 8
                    _two = len(_p) >= 4 and _p[2] in (0, 2) and 1 <= _p[3] <= 8
                    f.seek(2 if (version == 14 and _two and not _one) else 1, 1)
                else:             # v15, v16, v17
                    f.seek(2, 1)  # v15+: 2-byte root_bone_index
                lod_info_type = br.uint8(f)
            else:
                if version in (11, 12, 13):
                    lod_info_type = 0  # v11/v12/v13 have no lod_info_type byte
                else:                  # v14, v15, v16, v17 with u_count == 0
                    lod_info_type = br.uint8(f)

            self.lod_info_type = lod_info_type
            self.lod_count = br.uint8(f)
            f.seek(4, 1)  # unknown 4 bytes before LOD list

            # --- LOD list ---
            # v11: Each LOD is 40 bytes.
            # v12-v17: Each LOD is 36 bytes.
            # lod_info_type == 2: 28 extra bytes per LOD (v15/v16/v17).
            #   These hold a second per-LOD data block table (meshlet-style GPU data
            #   stored after all primary LOD blocks) as 7 uint32s:
            #     [0] cumulative offset of this LOD's block within the mesh's
            #         reverse-ordered second-section data (like voa's base)
            #     [1] meshlet descriptor count (32 bytes each)
            #     [2..4] cumulative end offsets of descriptor/vertex/normal sub-blocks
            #     [5] ABSOLUTE file offset of this LOD's second block
            #     [6] size of this LOD's second block
            #   Field [5] is the only absolute offset and must be shifted whenever
            #   bytes are inserted/removed anywhere before it in the file.
            for l in range(self.lod_count):
                lod = self.LOD(self, l)
                lod.parse(f)
                if lod_info_type == 2:
                    f.seek(28, 1)
                self.lods.append(lod)

            # --- Tail section: UV hashes, color hashes, strides ---
            # UV hashes are 4 bytes each on all versions.
            #
            # v11 layout: unk(4)  unk(4)  uv_count  uv_hashes  vs  ns (no color_count)
            # v12/v13/v15 layout: uv_count  uv_hashes  unk[4]  color_count  color_hashes
            # v16/v17 layout: uv_count  uv_hashes  color_count  color_hashes  unk[4]  count_c  c_data
            if version == 11:
                f.seek(8,1) # skip unk

            self.uv_count = br.uint8(f)
            _uv_words = [f.read(4) for _ in range(self.uv_count)]

            # uv_divisors: divisor table read from file (see _UV_KNOWN_DIVISORS).
            # count_c/color_count is the authoritative UV set count when all entries
            # are valid divisors -- the header uv_count can undercount (e.g. some meshes have uv_count=1 in
            # the header but count_c=2 with valid divisors for both UV sets).
            self.uv_divisors = None
            if version == 11:
                self.color_count = 0 # v11 does not store color_count; always 0
                # (v11 has no divisor table: its one word per UV set is the set's divisor - 32767,
                # 4096, or 0 for a float set, on every v11 model in the game: amt_mmb_fields_scan)
                self.uv_divisors = _uv_divisor_candidates(_uv_words)
            elif version in (16, 17):
                self.color_count = br.uint8(f)
                f.seek(4 * self.color_count, 1)
                f.seek(4, 1) # unk after color (v16/v17)
                count_c = br.uint8(f)
                _div_raw = [f.read(4) for _ in range(count_c)]
                _candidates = _uv_divisor_candidates(_div_raw)
                if _candidates is not None:
                    self.uv_divisors = _candidates
                    self.uv_count = count_c
            else:
                f.seek(4, 1) # unk before color (v12/v13/v15)
                self.color_count = br.uint8(f)
                _div_raw = [f.read(4) for _ in range(self.color_count)]
                _candidates = _uv_divisor_candidates(_div_raw)
                if _candidates is not None:
                    self.uv_divisors = _candidates
                    self.uv_count = self.color_count

            self.vertex_stride = br.uint16(f)
            self.normals_stride = br.uint16(f)

            # --- Color-in-normals detection ---
            # color_count is declared in the header but may not be present in the
            # normals stride (e.g. meshes store color_count=1 in the header
            # but allocate no color bytes in the normals block).
            # Detection: if the normals stride is large enough to hold the normal
            # block, all UV sets and color, then color IS in the normals stride.
            _nb_with_color = self.normals_stride - 4 * self.color_count - 4 * self.uv_count
            _nb_without_color = self.normals_stride - 4 * self.uv_count
            self.color_in_normals = (_nb_with_color >= 8)
            # --- Normal type detection ---
            # normals_base = normals_stride - 4*uv_count - 4*color_count
            # normals_base > 8 -> normal_type 1 or 2 (float normals)
            # normals_base <= 8 -> normal_type 0 (int8_norm, 4-byte block)
            # normal_type 1: float normal(12) + tangent(12) + sign(4) = 28 bytes
            _normals_base = self.normals_stride - 4 * self.uv_count - 4 * self.color_count
            if _normals_base >= 28:
                self.normal_type = 1  # float normal(12) + tangent(12) + sign(4) = 28 bytes fixed
            else:
                self.normal_type = 0  # int8_norm normal(4) + tangent(4) = 8 bytes fixed
            # Layout for both types: color(4*cc) first, then normal block, then UV(4*uv)

            # --- Position type detection ---
            # Uses the same normals_base formula:
            #   normals_base == 28 -> float positions (3 × float32, 12 bytes)
            #   normals_base == 12 -> int16 positions (4 × int16 x/y/z/scale, 8 bytes)
            #   other              -> default to int16
            # Override: vertex_stride in (32,40) is always int16;
            #           vertex_stride in (28,36) is always float.
            # stride=44 is NOT overridden — some (e.g. gear upperbody) are float (nb=28)
            #   while others (e.g. head, nb=8) are correctly int16 via the formula.
            if self.vertex_stride in (32, 40):
                self.position_type = 0  # int16
            elif self.vertex_stride in (28, 36):
                self.position_type = 1  # float
            elif self.vertex_stride == 12:
                self.position_type = 1 if u_count == 0 else 0
            elif _normals_base >= 28:
                self.position_type = 1  # float
            else:
                self.position_type = 0  # int16

            if _DEBUG:
              print(f'\nName = {self.name}'
                  f'\nVertex Stride: {self.vertex_stride}'
                  f'\nNormals Stride: {self.normals_stride}'
                  f'\nUV Count: {self.uv_count}'
                  f'\nColor Count: {self.color_count}'
                  f'\nNormal Type: {self.normal_type}')

            # --- Post-stride skip ---
            # v17 has 4 extra bytes here compared to other versions
            if version == 17:
                f.seek(20, 1)
            else:
                f.seek(16, 1)
            self.header_end = f.tell()   # end of this mesh's header (scene_sync appends meshes here)
        def extract_mesh_file(self,f):
            """
            Creates a file gathering the raw data of all Lods the Mesh.
            :param f: combined mmb file that contains the header and data.
            :return: Path to the extracted raw_mesh file.
            """
            extract_file = io.BytesIO()
            for lod in reversed(self.lods):
                # print(f'Copy at {lod.data_offset} size {lod.data_size}')
                CopyFile(f, extract_file, lod.data_offset, lod.data_size)
            # print(f'Total size: {sum(lod.data_size for lod in self.lods)}')
            return extract_file

    class Bone:
        def __init__(self,f):
            self.name = br.name(f)
            self.matrix = br.matrix_4x4(f)
            self.parent_index = br.uint16(f)

    def __init__(self):
        super().__init__()
        self.name = ""
        self.bone_count = 0
        self.bones = []
        self.mesh_count = 0
        self.meshes = []
        self.pending_file_rename_old = ""  # staged file rename — applied on next export
        self.pending_file_rename_new = ""
    def parse(self,f):
        _at = f.tell()
        _head = f.read(4)
        f.seek(_at)
        if not _head:
            raise Exception("This .mmb file is empty: the game has some of these (1,234 of them), with nothing to import.")
        if _head == b"PHYS":
            raise Exception("This .mmb is a physics proxy mesh (it starts 'PHYS'), not a model: a different format "
                            "the game keeps under the same extension (the 'proxymesh_phys' files). It can't be imported.")
        if _head[:3] != b"MMB":
            raise Exception("This file isn't an .mmb model (it doesn't start 'MMB').")
        super().parse(f)
        if self.version not in (11, 12, 13, 14, 15, 16, 17):
            raise Exception(f'Unsupported .mmb version: {self.version}. Supported versions: 11, 12, 13, 15, 16, 17.')
        self.bone_count = br.uint32(f)
        for b in range(self.bone_count):
            self.bones.append(self.Bone(f))
        self.mesh_count_offset = f.tell()
        self.mesh_count = br.uint32(f)
        for m in range(self.mesh_count):
            mesh = self.Mesh(self, index=m)
            mesh.parse(f)
            self.meshes.append(mesh)

    def clear(self):
        self.bones = []
        self.meshes = []


class BlenderMeshImporter:
    @staticmethod
    def find_or_create_collection(name):
        index = bpy.data.collections.find(name)
        if index != -1:
            return bpy.data.collections[index]
        else:
            collection = bpy.data.collections.new(name)
            bpy.context.scene.collection.children.link(collection)
            return collection


    @staticmethod
    def import_mesh(file, skeletal_mesh:SkeletalMeshAsset, mesh:SkeletalMeshAsset.Mesh, lod_index = 0):
        # Extract raw mesh file
        raw_mesh_file = mesh.extract_mesh_file(file)

        # Create Mesh and Object
        obj_name = f'{mesh.name}_LOD{lod_index}'
        obj_data = bpy.data.meshes.new(obj_name)
        obj = bpy.data.objects.new(obj_name, obj_data)
        collection = BMI.find_or_create_collection(skeletal_mesh.name)
        collection.objects.link(obj)
        try:
            from . import scene_sync as _ss
            _ss.record_import(collection, mesh.name, skeletal_mesh.name)
        except Exception as _e:                # noqa: BLE001
            print(f"[AFoPMT] {_e}")

        # Create BMesh
        bm = bmesh.new()
        bm.from_mesh(obj_data)

        lod = mesh.lods[lod_index]
        lod.blender_obj_name = obj.name  # record actual Blender name (may differ from obj_name if Blender de-duped it)

        # Get any extra bytes between the end of vertex/normal data and the next block.
        # These are preserved on export to maintain correct vob/fb offsets.
        real_vert_size = lod.vertex_count * mesh.vertex_stride
        real_normal_size = lod.vertex_count * mesh.normals_stride
        vert_extra = (lod.vertex_data_offset_b - lod.vertex_data_offset_a) - real_vert_size
        normal_extra = (lod.face_block_offset - lod.vertex_data_offset_b) - real_normal_size
        if vert_extra > 0:
            raw_mesh_file.seek(lod.vertex_data_offset_a + real_vert_size)
            lod.vertex_end_bytes = raw_mesh_file.read(vert_extra)
        else:
            lod.vertex_end_bytes = b''
        if normal_extra > 0:
            raw_mesh_file.seek(lod.vertex_data_offset_b + real_normal_size)
            lod.normals_end_bytes = raw_mesh_file.read(normal_extra)
        else:
            lod.normals_end_bytes = b''

        # Import vertices (all at once: the positions as BMesh would have stored them)
        verts = lod.get_vertex_positions(raw_mesh_file)
        P = np.array(verts, np.float64).reshape(-1, 3)
        P[:, 0] *= -1
        obj_data.vertices.add(len(P))
        obj_data.vertices.foreach_set("co", P.astype(np.float32).ravel())
        bm.free()
        # Import triangles. Skipped as before: degenerate ones (a repeated vertex - exported cloth sim
        # meshes have them: retargeted phantom slots can collapse) and repeats of a triangle already
        # made (some meshes store intentional duplicates). Worked out for all triangles at once; the
        # faces are still made by BMesh, in the same order, so edges and windings are the same.
        T = np.array(lod.get_triangles(raw_mesh_file), np.int64).reshape(-1, 3)
        if len(T) and (T.min() < 0 or T.max() >= len(P)):
            bad = int(T[(T < 0) | (T >= len(P))][0])
            raise IndexError("BMElemSeq[index]: index %d out of range" % bad)
        ok = (T[:, 0] != T[:, 1]) & (T[:, 1] != T[:, 2]) & (T[:, 0] != T[:, 2])
        rows = np.nonzero(ok)[0]
        if len(rows):
            _u, first = np.unique(np.sort(T[rows], axis=1), axis=0, return_index=True)
            rows = rows[np.sort(first)]
        # The faces are written straight into the mesh as arrays, laid out exactly as BMesh lays them
        # out (it made them one by one before): for triangle (a, b, c) its new edges in the order (c,a),
        # (a,b), (b,c) - an edge already made is reused - and, flipped (the *-1 on x flips the mesh's
        # normals), its corners a, c, b on the edges (a,c), (c,b), (b,a); every face flat.
        F = T[rows]
        if len(F):
            a_, b_, c_ = F[:, 0], F[:, 1], F[:, 2]
            cand = np.stack([np.stack([c_, a_], 1), np.stack([a_, b_], 1), np.stack([b_, c_], 1)], 1).reshape(-1, 2)
            nv = np.int64(len(P))
            keyv = np.minimum(cand[:, 0], cand[:, 1]) * nv + np.maximum(cand[:, 0], cand[:, 1])
            uk, first, inv = np.unique(keyv, return_index=True, return_inverse=True)
            order = np.argsort(first, kind="stable")          # (edges in the order they were first made)
            rank = np.empty(len(uk), np.int64)
            rank[order] = np.arange(len(uk))
            edge_of = rank[inv.reshape(-1)].reshape(-1, 3)    # per face: e(c,a), e(a,b), e(b,c)
            E = cand[first[order]]
            obj_data.edges.add(len(E))
            obj_data.edges.foreach_set("vertices", E.astype(np.int32).ravel())
            obj_data.loops.add(3 * len(F))
            obj_data.loops.foreach_set("vertex_index", np.stack([a_, c_, b_], 1).astype(np.int32).ravel())
            obj_data.loops.foreach_set("edge_index", np.stack([edge_of[:, 0], edge_of[:, 2], edge_of[:, 1]], 1).astype(np.int32).ravel())
            obj_data.polygons.add(len(F))
            obj_data.polygons.foreach_set("loop_start", np.arange(0, 3 * len(F), 3, dtype=np.int32))
            obj_data.polygons.foreach_set("use_smooth", np.zeros(len(F), bool))
        for _sel in (".select_vert", ".select_edge", ".select_poly"):     # (adding elements makes empty
            _a = obj_data.attributes.get(_sel)                             # selection layers; BMesh made none)
            if _a is not None:
                obj_data.attributes.remove(_a)
        obj_data.update()

        # Store original MMB vertex index as a named int attribute.
        # This survives separate/join operations and vertex reordering, allowing
        # write_normals to look up the correct original tangent/nw for each vertex
        # without relying on raw-position matching.
        orig_idx_attr = obj_data.attributes.new(name="mmb_vertex_order", type='INT', domain='POINT')
        orig_idx_attr.data.foreach_set("value", np.arange(len(obj_data.vertices), dtype=np.int32))

        # Import UVs (each corner takes its vertex's UV)
        uv_centred_flags = []
        if mesh.uv_count:
            corner_v = np.empty(len(obj_data.loops), np.int32)
            obj_data.loops.foreach_get("vertex_index", corner_v)
        for uv_index in range(mesh.uv_count):
            uvs = lod.get_uvs(raw_mesh_file,uv_index)
            uv_layer = obj_data.uv_layers.new(name=f'UVMap_{uv_index}')
            UV = np.array([(u[0], u[1]) for u in uvs], np.float64).reshape(-1, 2)
            # Detect UV convention
            v_min, v_max = (float(UV[:, 1].min()), float(UV[:, 1].max())) if len(UV) else (0.0, 0.0)
            centred_v = v_max > 0 and v_min < 0 and abs(v_min + v_max) < 0.15 and v_max < 0.6
            centred_u = False # Imported raw; game maps [-1,1] directly to texture width
            uv_centred_flags.append((centred_u, centred_v))
            cu = UV[corner_v, 0]
            cv = UV[corner_v, 1] + 0.5 if centred_v else UV[corner_v, 1] * -1 + 1
            uv_layer.data.foreach_set("uv", np.column_stack([cu, cv]).astype(np.float32).ravel())
        obj_data.update()

        if mesh.uv_count > 0:
            _enc_map = getattr(lod, 'last_uv_encodings', {})
            _enc_list = '/'.join(_enc_map.get(i, '?') for i in range(mesh.uv_count))
            print(f'UV Encoding: {mesh.uv_count} ({_enc_list})')

        # Store per-UV-layer centred flags as mesh attributes so export can
        # reverse the correct transform without re-detecting from Blender values.
        for uv_index, (centred_u, centred_v) in enumerate(uv_centred_flags):
            if centred_u:
                cu_attr = obj_data.attributes.get(f'mmb_uv{uv_index}_centred_u') or \
                          obj_data.attributes.new(name=f'mmb_uv{uv_index}_centred_u', type='INT', domain='POINT')
                cu_attr.data.foreach_set("value", np.ones(len(cu_attr.data), np.int32))
            if centred_v:
                cv_attr = obj_data.attributes.get(f'mmb_uv{uv_index}_centred_v') or \
                          obj_data.attributes.new(name=f'mmb_uv{uv_index}_centred_v', type='INT', domain='POINT')
                cv_attr.data.foreach_set("value", np.ones(len(cv_attr.data), np.int32))
            elif uv_index < len(obj_data.uv_layers):
                # Not centred, but the exporter, finding no flag, would take Blender V values that
                # straddle 0 around 0.5 for centred ones (UVs tiling over several units, as a 4096 set
                # can: pr_bbt_0020_a) and shift them: the "not centred" is noted for it too.
                from . import scene_sync as _ss
                _bv = _ss.uv_array(obj_data, uv_index)[1::2]
                if len(_bv) and float(_bv.min()) < -0.05 and abs((float(_bv.min()) + float(_bv.max())) / 2.0 - 0.5) < 0.15:
                    cv_attr = obj_data.attributes.get(f'mmb_uv{uv_index}_centred_v') or \
                              obj_data.attributes.new(name=f'mmb_uv{uv_index}_centred_v', type='INT', domain='POINT')
                    cv_attr.data.foreach_set("value", np.zeros(len(cv_attr.data), np.int32))

        # Import Colors
        # Written directly to obj_data.attributes (POINT domain, FLOAT_COLOR type) rather
        # than via a BMesh float_color layer, because the BMesh vertex-layer -> to_mesh
        # round-trip corrupts float_color values, causing them to appear white in the viewport.
        for color_index in range(mesh.color_count):
            colors = lod.get_color(raw_mesh_file, color_index)
            attr_name = f"Color_{color_index}"
            attr = obj_data.attributes.new(name=attr_name, type='FLOAT_COLOR', domain='POINT')
            attr.data.foreach_set("color", np.array([tuple(c) for c in colors], np.float32).reshape(-1, 4).ravel())

        # Import Normals
        # Some VAT meshes store animation-texture lookup data in the normals stream
        # rather than actual surface normals (e.g. geckofish: all ny=0, nz=0).
        # Detect degenerate normals (all pointing the same direction) and fall back to computing normals.
        # Faces must be smooth-shaded for custom split normals to actually render smooth
        # (flat-shaded faces ignore per-vertex normals, giving harsh per-facet lighting).
        obj_data.polygons.foreach_set("use_smooth", np.ones(len(obj_data.polygons), bool))
        computed_normals = lod.get_normals(raw_mesh_file)
        degenerate = False
        if computed_normals:
            first = computed_normals[0]
            sample = computed_normals[1:min(len(computed_normals), 256)]

            all_w_zero = getattr(lod, '_all_w_zero', False)
            all_same_dir = all(abs(n.dot(first)) > 0.999 for n in sample)
            zero_count = sum(1 for n in computed_normals if n.length < 0.1)
            mostly_zero = zero_count > len(computed_normals) * 0.5

            # Compare normals in file against the meshes own face normals.
            # Create a temporary mesh and measure the average dot between each stored normal and the face it belongs to.
            # Valid normals should match with their faces (avg_dot typically between 0.4 and 0.9).
            import bmesh as _bmesh
            bm_check = _bmesh.new()
            bm_check.from_mesh(obj_data)
            bm_check.faces.ensure_lookup_table()
            dot_sum = 0.0
            dot_count = 0
            for face in bm_check.faces:
                face.normal_update()
                fn = face.normal
                for loop in face.loops:
                    vi = loop.vert.index
                    if vi < len(computed_normals):
                        sn = computed_normals[vi]
                        if sn.length > 0.1:
                            dot_sum += fn.dot(sn)
                            dot_count += 1
                    if dot_count >= 4096:
                        break
                if dot_count >= 4096:
                    break
            bm_check.free()
            avg_dot = (dot_sum / dot_count) if dot_count > 0 else 0.0
            # Stored normals that don't match with face normals (avg_dot < 0.1)
            # or normals that point consistently opposite to faces (avg_dot < -0.1) are degenerate.
            bad_correlation = abs(avg_dot) < 0.1

            degenerate = all_w_zero or all_same_dir or mostly_zero or bad_correlation

            if not degenerate:
                print(f"[AFoPMT] {obj.name}: Importing normals from file")
                obj_data.normals_split_custom_set_from_vertices(computed_normals)
            else:
                reasons = []
                if all_w_zero: reasons.append("All w=0 (e.g. VAT Data)")
                if all_same_dir: reasons.append("All Same Direction")
                if mostly_zero: reasons.append(f"Mostly Zero ({zero_count}/{len(computed_normals)})")
                if bad_correlation: reasons.append(f"No Face Correlation (avg_dot={avg_dot:.3f})")
                print(f"[AFoPMT] {obj.name}: Degenerate Normals Detected ({', '.join(reasons)}) - Computing Normals")

        if degenerate:
            BME._compute_normals_for_object(obj)

        # Import Bone Weights
        weights = lod.get_bone_weights(raw_mesh_file)
        mesh_bones = list(mesh.mesh_bones.keys())
        # Only create vertex groups for bones this mesh references
        for real_bone_index in mesh_bones:
            if real_bone_index < len(skeletal_mesh.bones):
                bone_name = skeletal_mesh.bones[real_bone_index].name
                if obj.vertex_groups.get(bone_name) is None:
                    obj.vertex_groups.new(name=bone_name)

        # (added in rounds - each vertex's first bone, then its second... - and within a round every
        # vertex with the same bone and weight in one call: the same weights, each vertex's bones in
        # the same order, without a call per vertex and bone)
        names_of = [skeletal_mesh.bones[r].name if r < len(skeletal_mesh.bones) else None for r in mesh_bones]
        rounds = []
        for v_index in range(lod.vertex_count):
            k = 0
            for bone_index, wt in weights[v_index].items():
                if bone_index < len(mesh_bones):
                    if names_of[bone_index] is None:      # (a slot past the skeleton's bones, as before)
                        raise IndexError("list index out of range")
                    if k == len(rounds):
                        rounds.append({})
                    rounds[k].setdefault((names_of[bone_index], wt), []).append(v_index)
                    k += 1
        groups = obj.vertex_groups
        for batch in rounds:
            for (bone_name, wt), idx in batch.items():
                groups[bone_name].add(idx, wt, "ADD")
        # what was just written, per vertex in Blender's order (group, weight as stored), for the
        # import's fingerprint - checked against Blender's own copy before it is used (_imported_weights)
        per_vertex = [[] for _ in range(lod.vertex_count)]
        gi = {g.name: g.index for g in groups}
        for batch in rounds:
            for (bone_name, wt), idx in batch.items():
                e = (gi[bone_name], float(np.float32(min(max(wt, 0.0), 1.0))))
                for v in idx:
                    per_vertex[v].append(e)
        _IMPORTED_WEIGHTS[obj.name_full] = per_vertex
        return obj

    @staticmethod
    def find_or_create_skeleton(skeletal_mesh:SkeletalMeshAsset):
        # (the model's armature in this scene - never just any object that has the model's name)
        from . import scene_sync as _ss
        arm = _ss.model_armature(skeletal_mesh, bpy.context.scene)
        return arm if arm is not None else BMI.import_skeleton(skeletal_mesh)

    @staticmethod
    def import_skeleton(skeletal_mesh:SkeletalMeshAsset):
        _armature = bpy.data.armatures.new(skeletal_mesh.name)
        _obj = bpy.data.objects.new(skeletal_mesh.name, _armature)
        collection = BMI.find_or_create_collection(skeletal_mesh.name)
        collection.objects.link(_obj)
        bpy.context.view_layer.objects.active = _obj
        bpy.ops.object.mode_set(mode='EDIT')
        for i,b in enumerate(skeletal_mesh.bones):
            bone = _armature.edit_bones.new(b.name)
            parent_index = b.parent_index
            if b.parent_index == 65535:
                parent_index = -1
            bone.parent = _armature.edit_bones[parent_index] if parent_index != -1 else None
            bone.tail = Vector([0.0,0.0,0.1])
            parent_matrix = Matrix()
            if bone.parent:
                parent_matrix = bone.parent.matrix
            bone.matrix = parent_matrix @ b.matrix
        scale_matrix = Matrix().Scale(-1.0, 4, Vector((1.0, 0.0, 0.0)))
        _armature.transform(scale_matrix)
        bpy.ops.object.mode_set(mode='OBJECT')
        return _obj
    @staticmethod
    def parent_obj_to_armature(obj, armature, mesh):
        # (the armature remembers the model file it was built from: animations read its skeleton
        # from there when another model is the one loaded in the add-on - anim_io.file_skeleton)
        try:
            p = bpy.path.abspath(bpy.context.scene.SWOMT.AssetPath)
            if p and os.path.isfile(p) and armature is not None:
                armature["amt_mmb"] = p
        except Exception:
            pass
        # Skip the armature modifier for meshes with no bone slots.
        if not mesh.mesh_bones:
            obj.parent = armature
            return
        obj.modifiers.new(name='Armature', type='ARMATURE')
        obj.modifiers['Armature'].object = armature
        obj.parent = armature
    @staticmethod
    def rotate_model(obj,armature):
        # armature.rotation_euler[0] = math.radians(90)
        # bpy.ops.object.transform_apply(rotation = True)
        rot = Euler(map(math.radians,(90,0,0)),'XYZ')
        mat = rot.to_matrix().to_4x4()
        armature.matrix_world = mat
        bpy.ops.object.transform_apply(rotation=True)

class BlenderMeshExporter:
    @staticmethod
    def _compute_normals_for_object(obj):
        """
        Compute smooth angle-weighted normals for obj and store them as custom split normals.
        Merge vertices by distance, compute angle-weighted face normals on the merged mesh, then transfer
        them back to the original (possibly split) vertex layout.
        """
        obj_data = obj.data
        merge_dist = 1e-4

        bm_weld = bmesh.new()
        bm_weld.from_mesh(obj_data)
        bmesh.ops.remove_doubles(bm_weld, verts=bm_weld.verts, dist=merge_dist)
        bm_weld.faces.ensure_lookup_table()
        bm_weld.verts.ensure_lookup_table()

        weld_normals = [Vector((0.0, 0.0, 0.0)) for _ in range(len(bm_weld.verts))]
        for face in bm_weld.faces:
            face.normal_update()
            for loop in face.loops:
                angle = loop.calc_angle()
                weld_normals[loop.vert.index] += face.normal * angle

        def _key(co):
            return (round(co.x, 4), round(co.y, 4), round(co.z, 4))

        pos_to_normal = {}
        for wv in bm_weld.verts:
            n = weld_normals[wv.index]
            length = n.length
            pos_to_normal[_key(wv.co)] = n / length if length > 1e-8 else Vector((0.0, 0.0, 1.0))

        bm_weld.free()

        bm_orig = bmesh.new()
        bm_orig.from_mesh(obj_data)
        bm_orig.verts.ensure_lookup_table()

        smooth_normals = []
        for ov in bm_orig.verts:
            smooth_normals.append(pos_to_normal.get(_key(ov.co), Vector((0.0, 0.0, 1.0))))

        bm_orig.free()

        obj_data.normals_split_custom_set_from_vertices(smooth_normals)
        obj_data.update()

    @staticmethod
    def find_object_by_name(name=""):
        # (an object that is exactly what was read from the model is left out of an export)
        try:
            from . import scene_sync as _ss
            if name in _ss.export_skip:
                return None
        except Exception:
            pass
        obj = bpy.data.objects.get(name, None)
        # (only a mesh object of this scene that isn't set aside: an Empty or another scene's object
        # with the same name is never exported as the model's mesh)
        if obj is None or obj.type != 'MESH' or obj.get("amt_ignore"):
            return None
        sc = getattr(bpy.context, "scene", None)
        if sc is not None and sc.objects.get(obj.name) is None:
            return None
        return obj

    @staticmethod
    def _bake_parent_inverse(obj):
        # If obj has a non-identity parent inverse matrix, bake it into the duplicate mesh's
        # vertex positions and reset it to identity so the exporter reads
        # coordinates in the correct space regardless of how the object was
        # parented or re-parented in Blender.
        if obj is None or obj.type != 'MESH':
            return
        pi = obj.matrix_parent_inverse
        is_identity = all(
            abs(pi[i][j] - (1.0 if i == j else 0.0)) < 1e-6
            for i in range(4) for j in range(4)
        )
        if is_identity:
            return
        # Apply parent inverse into vertex positions
        for v in obj.data.vertices:
            v.co = pi @ v.co
        obj.data.update()

    @staticmethod
    def _triangulate_object(obj, compute_normals=False, split_seams=False):
        """
        Temporarily modifies obj.data to apply seam split, parent inverse, and triangulation.
        new_from_object is evaluated and then restores the original obj.data so mesh in Blender is untouched.
        """
        import bpy as _bpy
        import bmesh as _bmesh

        original_data = obj.data

        # Copy of the mesh data for seam split, parent inverse, and triangulation
        temp_data = original_data.copy()
        obj.data = temp_data
        try:
            bm = _bmesh.new()
            bm.from_mesh(obj.data)
            bm.edges.ensure_lookup_table()
            bm.verts.ensure_lookup_table()

            seam_edges = [e for e in bm.edges if e.seam]
            if seam_edges:
                print("[AFoPMT] seam_edges: True")
                _bmesh.ops.split_edges(bm, edges=seam_edges)
                bm.to_mesh(obj.data)
                obj.data.update()
            bm.free()

            BME._bake_parent_inverse(obj)

            mod = obj.modifiers.new(name="_tri_export", type='TRIANGULATE')
            mod.keep_custom_normals = True
            mod.quad_method = 'BEAUTY'
            mod.ngon_method = 'BEAUTY'

            dg = _bpy.context.evaluated_depsgraph_get()
            eval_obj = obj.evaluated_get(dg)
            # (every data layer kept: inactive UV maps, colours, weights and the vertex-order marks the
            # writer reads)
            me = _bpy.data.meshes.new_from_object(eval_obj, preserve_all_data_layers=True, depsgraph=dg)
        finally:
            # Always: the temporary modifier off the object, its own mesh back, the copy removed
            m_ = obj.modifiers.get("_tri_export")
            if m_ is not None:
                obj.modifiers.remove(m_)
            obj.data = original_data
            _bpy.data.meshes.remove(temp_data)

        # Replace with original_data
        obj.data = me
        obj.data.update()

        if compute_normals:
            print("[AFoPMT] compute_normals: True")
            BME._compute_normals_for_object(obj)

    @staticmethod
    def _write_mod_file(edited_lod_index_per_mesh: dict, out_path: str, src_path: str = None):
        """
        For each mesh/LOD pair in edited_lod_index_per_mesh, the vertex, normal,
        and face data are rewritten from the current Blender mesh. All other LODs
        and the full file header are copied verbatim from the source file.

        If the new data fits within the original block it is written in-place.
        If the new data is larger, the file is restructured: bytes are inserted at
        the end of the edited LOD's block, and all affected offsets are updated.

        :param edited_lod_index_per_mesh: dict mapping mesh_index -> lod_index to rewrite.
               A value of -1 means copy all LODs verbatim (no Blender mesh needed).
        :param out_path: destination file path to write.
        :param src_path: file to copy unedited data from. Defaults to SWOMT.AssetPath.
               ExportAllLODs passes the partially-written mod file here so each LOD
               level accumulates on top of the previous one.
        """
        SWOMT = bpy.context.scene.SWOMT
        if src_path is None:
            src_path = SWOMT.AssetPath

        with open(src_path, 'rb') as src:
            file_data = bytearray(src.read())

        # Sync lod.data_offset values from the source file (_MOD or original).
        for m in asset.meshes:
            for lod in m.lods:
                fp = lod.data_offset_file_pos
                lod.data_offset = unpack('<I', file_data[fp:fp+4])[0]

        # Read asset.size (bytes 4-8) - boundary between header and streaming sections
        asset_size = unpack('<I', file_data[4:8])[0]

        for mesh_index, lod_index in edited_lod_index_per_mesh.items():
            if lod_index < 0:
                continue
            mesh = asset.meshes[mesh_index]
            if lod_index >= len(mesh.lods):
                continue
            lod = mesh.lods[lod_index]

            obj = BME.find_object_by_name(_lod_obj_name(mesh, lod_index))
            if obj is None:
                continue
            if len(obj.data.vertices) == 0:
                continue  # zero-vert mesh - auto-zero section will zero positions in file_data

            new_vert_count  = len(obj.data.vertices)
            new_index_count = len(obj.data.polygons) * 3

            # --- Slot-preserving layout for cloth render AND sim meshes ---
            # The cloth runtime keys to the original vertex numbering: renumbering
            # shreds the cloth in-game even with a fully consistent .mcloth.
            # So every vertex keeps its ORIGINAL index slot - deleted vertices remain
            # as face-less orphans copied verbatim.
            # RENDER: new vertices are appended after the original slots.
            # SIM: growing the sim counts crashes the engine (count-tied state we
            # cannot see), so new sim verts REUSE orphaned slots and new tris
            # reuse phantom tri slots - the sim BUDGET is the vanilla counts.
            _is_cloth_render = mesh.name.endswith('_CLOTH_RENDER')
            _is_cloth_sim = mesh.name.endswith('_CLOTH_SIM')
            slot_map = None # blender vertex index -> final slot index
            slot_final_vc = new_vert_count
            lod.exported_append_sources = {}
            lod.exported_append_base = 0
            lod.exported_sim_reused = set()
            lod.exported_sim_moved = set()
            lod.exported_sim_valid_tris = None
            lod.exported_sim_rebuilt = set()
            lod.exported_sim_grown = False
            if _is_cloth_render or _is_cloth_sim:
                _orig_vc_file = unpack('<I', file_data[lod.start_offset:lod.start_offset + 4])[0]
                if _orig_vc_file > 0:
                    _attr = obj.data.attributes.get('mmb_vertex_order')
                    # mmb_vertex_order values are valid slot claims only
                    # when they refer to THIS LOD's original numbering.
                    # Generated LODs carry LOD0 indices (mmb_lod_source) and from-scratch replacements
                    # have no attribute: all their vertices are appended instead,
                    # after the full set of orphaned original slots.
                    _can_claim = (_attr is not None
                                  and obj.get('mmb_lod_source', lod_index) == lod_index)
                    slot_map = {}
                    _claimed = set()
                    _extras = []
                    for _vi in range(new_vert_count):
                        _ov = _attr.data[_vi].value if _can_claim else -1
                        if 0 <= _ov < _orig_vc_file and _ov not in _claimed:
                            slot_map[_vi] = _ov
                            _claimed.add(_ov)
                        else:
                            _extras.append(_vi)
                    if _is_cloth_sim and _extras:
                        # Budget reuse: assign new verts to orphaned slots,
                        # FREE (simulating) slots first so new geometry
                        # simulates where possible. When there are not enough
                        # orphans, append ALL extras; mixing reused slots with
                        # appended slots would require both rewrite modes at
                        # once and leave the reused-slot constraints stale.
                        _orphans = [s for s in range(_orig_vc_file) if s not in _claimed]
                        if len(_extras) <= len(_orphans):
                            _free_flags = _sim_free_slot_flags(
                                _orig_vc_file, mesh.name)
                            _orphans.sort(
                                key=lambda s: (not _free_flags[s])
                                if _free_flags else 0)
                            for _k, _vi in enumerate(_extras):
                                _slot = _orphans[_k]
                                slot_map[_vi] = _slot
                                lod.exported_sim_reused.add(_slot)
                            slot_final_vc = _orig_vc_file
                        else:
                            for _k, _vi in enumerate(_extras):
                                slot_map[_vi] = _orig_vc_file + _k
                            slot_final_vc = _orig_vc_file + len(_extras)
                            lod.exported_sim_grown = True
                            logger.warning(
                                "%s: SIM vertex budget exceeded; using corrected "
                                "count-growth path (%d -> %d vertices)",
                                mesh.name, _orig_vc_file, slot_final_vc)
                    else:
                        for _k, _vi in enumerate(_extras):
                            _slot = _orig_vc_file + _k
                            slot_map[_vi] = _slot
                            # Record each appended slot's source vertex for the
                            # .mcloth row synthesis. Built here, from the EXPORT-time
                            # vertex set: seam splitting may have appended duplicate
                            # vertices that the restored Blender mesh doesn't have.
                            if _attr is not None:
                                lod.exported_append_sources[_slot] = _attr.data[_vi].value
                        slot_final_vc = _orig_vc_file + len(_extras)
                    lod.exported_append_base = _orig_vc_file

            # The preserve-bytes path below copies a normals block sized for the
            # original count, so rebuild whenever this LOD's count changed.
            # Slot mode also rebuilds: rows are written into slot order.
            export_normals = (SWOMT.export_normals or new_vert_count != lod.vertex_count or slot_map is not None)

            # Build new data blocks
            verts_buf = io.BytesIO()
            BME.write_vertices(verts_buf, mesh, lod_index)

            norms_buf = io.BytesIO()
            if export_normals:
                BME.write_normals(norms_buf, mesh, lod_index)
            else:
                # Preserve the original normals bytes from the source file unchanged.
                orig_higher_size = sum(
                    mesh.lods[li].data_size
                    for li in range(lod_index + 1, len(mesh.lods))
                )
                with open(_source_mmb_path(SWOMT), 'rb') as orig_src:
                    orig_file_data = orig_src.read()
                orig_data_offset = unpack('<I', orig_file_data[lod.data_offset_file_pos:lod.data_offset_file_pos + 4])[0]
                file_vob_orig = unpack('<I', orig_file_data[lod.start_offset + lod.lod_field_offset + 16:lod.start_offset + lod.lod_field_offset + 20])[0]
                file_fb_orig = unpack('<I', orig_file_data[lod.start_offset + lod.lod_field_offset + 20:lod.start_offset + lod.lod_field_offset + 24])[0]
                orig_intra_vob = file_vob_orig - orig_higher_size
                orig_intra_fb  = file_fb_orig  - orig_higher_size
                orig_normals_size = orig_intra_fb - orig_intra_vob
                orig_abs_vob = orig_data_offset + orig_intra_vob
                norms_buf.write(orig_file_data[orig_abs_vob:orig_abs_vob + orig_normals_size])

            faces_buf = io.BytesIO()
            # Detect uint32 indices
            orig_sa_pre = unpack('<I', file_data[lod.start_offset + lod.lod_field_offset + 8: lod.start_offset + lod.lod_field_offset + 12])[0]
            orig_fb_pre = unpack('<I', file_data[lod.start_offset + lod.lod_field_offset + 20: lod.start_offset + lod.lod_field_offset + 24])[0]
            orig_uses_uint32_pre = (
                orig_fb_pre > 0 and orig_sa_pre * 4 == orig_fb_pre)
            use_uint32_faces = orig_uses_uint32_pre or slot_final_vc > 65535
            BME.write_triangles(faces_buf, mesh, lod_index, force_uint32=use_uint32_faces)

            vd = verts_buf.getvalue()
            nd = norms_buf.getvalue()
            fd = faces_buf.getvalue()

            if slot_map is not None:
                # Write the Blender-order rows into original-slot order.
                # Unclaimed slots (deleted vertices) keep their original bytes.
                _orig_vc_file = unpack('<I', file_data[lod.start_offset:lod.start_offset + 4])[0]
                _higher = sum(mesh.lods[li].data_size
                              for li in range(lod_index + 1, len(mesh.lods)))
                _abs_voa = lod.data_offset + (lod.vertex_data_offset_a - _higher)
                _abs_vob = lod.data_offset + (lod.vertex_data_offset_b - _higher)
                vs = mesh.vertex_stride
                ns = mesh.normals_stride

                _vd_out = bytearray(slot_final_vc * vs)
                _vd_out[:_orig_vc_file * vs] = file_data[_abs_voa:_abs_voa + _orig_vc_file * vs]
                _nd_out = bytearray(slot_final_vc * ns)
                _nd_out[:_orig_vc_file * ns] = file_data[_abs_vob:_abs_vob + _orig_vc_file * ns]
                for _vi, _slot in slot_map.items():
                    _vd_out[_slot * vs:(_slot + 1) * vs] = vd[_vi * vs:(_vi + 1) * vs]
                    _nd_out[_slot * ns:(_slot + 1) * ns] = nd[_vi * ns:(_vi + 1) * ns]
                # Record sim slots whose POSITION changed vs the source here,
                # where the exact source/export slot mapping is still known;
                # the mcloth layer cannot reconstruct that provenance later.
                _position_elements = mesh.elements(semantic=0, stream=0)
                if _is_cloth_sim and len(_position_elements) == 1:
                    _position = _position_elements[0]
                    _po = _position['offset']
                    _pf = _position['format']
                    def _decode_position(_row):
                        _raw = _read_vertex_format(_row, _po, _pf)
                        if _pf == 11:
                            return tuple(_raw[i] / 32767.0 * _raw[3]
                                         for i in range(3))
                        return tuple(_raw[:3])
                    for _slot in slot_map.values():
                        if _slot >= _orig_vc_file or _slot in lod.exported_sim_reused:
                            continue
                        _o = _abs_voa + _slot * vs
                        _op = _decode_position(file_data[_o:_o + vs])
                        _np = _decode_position(
                            _vd_out[_slot * vs:(_slot + 1) * vs])
                        if ((_np[0]-_op[0])**2 + (_np[1]-_op[1])**2
                                + (_np[2]-_op[2])**2) > 2.5e-9:  # 0.05mm
                            lod.exported_sim_moved.add(_slot)
                vd = bytes(_vd_out)
                nd = bytes(_nd_out)

                _isz = 4 if use_uint32_faces else 2
                _ifmt = '<I' if use_uint32_faces else '<H'
                if _is_cloth_sim:
                    # Kept triangles retain their original slots. In budget
                    # reuse mode, new faces consume phantom slots. When the
                    # vertex domain grows, new faces append after the original
                    # triangle domain and the mcloth per-triangle tables grow
                    # with them.
                    _orig_ic = unpack('<I', file_data[lod.start_offset + lod.lod_field_offset + 4:lod.start_offset + lod.lod_field_offset + 8])[0]
                    _abs_fb0 = lod.data_offset + (lod.face_block_offset - _higher)
                    _orig_face_bytes = bytearray(file_data[_abs_fb0:_abs_fb0 + _orig_ic * _isz])
                    _orig_tri_slots = {}
                    for _t in range(_orig_ic // 3):
                        _tv = tuple(sorted(unpack(_ifmt, _orig_face_bytes[(_t * 3 + _j) * _isz:(_t * 3 + _j + 1) * _isz])[0]
                                           for _j in range(3)))
                        _orig_tri_slots.setdefault(_tv, []).append(_t)
                    _matched_tris = set()
                    _new_tris = []
                    for _p in obj.data.polygons:
                        _pv = list(_p.vertices)
                        for _fi in range(1, len(_pv) - 1):
                            _sv = (slot_map[_pv[0]], slot_map[_pv[_fi]], slot_map[_pv[_fi + 1]])
                            _key = tuple(sorted(_sv))
                            _cand = _orig_tri_slots.get(_key)
                            if _cand:
                                _t = _cand.pop()
                                _matched_tris.add(_t) # kept original tri
                                # A tri whose slot key coincides with a
                                # DELETED tri keeps that tri's ORIGINAL
                                # winding bytes - arbitrary for the new
                                # geometry. Refresh the winding from the
                                # Blender face when it touches a reused slot.
                                if any(v in lod.exported_sim_reused
                                       for v in _sv):
                                    _orig_face_bytes[
                                        _t * 3 * _isz:(_t + 1) * 3 * _isz] = (
                                        pack(_ifmt, _sv[0])
                                        + pack(_ifmt, _sv[2])
                                        + pack(_ifmt, _sv[1]))
                            else:
                                _new_tris.append(_sv)
                    _written_tris = set()
                    _appended_face_bytes = bytearray()
                    if lod.exported_sim_grown:
                        # Growth appends replacement faces, so unmatched
                        # original face slots would otherwise remain live and
                        # overlap the edited topology. Preserve the slot/count
                        # contract but make those obsolete slots genuinely
                        # inert. Record their boundary vertices so mcloth can
                        # replace stale constraints nearby.
                        _deleted_slots = sorted(
                            t for tl in _orig_tri_slots.values() for t in tl)
                        for _t in _deleted_slots:
                            _tv = [unpack(_ifmt, _orig_face_bytes[
                                (_t*3+_j)*_isz:(_t*3+_j+1)*_isz])[0]
                                for _j in range(3)]
                            lod.exported_sim_rebuilt.update(_tv)
                            _orig_face_bytes[
                                _t * 3 * _isz:(_t + 1) * 3 * _isz] = (
                                pack(_ifmt, _tv[0]) * 3)
                        if _deleted_slots:
                            logger.info(
                                "%s: inactivated %d replaced SIM triangle "
                                "slot(s); recooking %d boundary vertices",
                                mesh.name, len(_deleted_slots),
                                len(lod.exported_sim_rebuilt))
                    if _new_tris:
                        if lod.exported_sim_grown:
                            _base_t = _orig_ic // 3
                            for _k, _sv in enumerate(_new_tris):
                                # engine winding (v0, v2, v1)
                                _appended_face_bytes += (
                                    pack(_ifmt, _sv[0])
                                    + pack(_ifmt, _sv[2])
                                    + pack(_ifmt, _sv[1]))
                                _written_tris.add(_base_t + _k)
                        else:
                            _phantoms = [t for tl in _orig_tri_slots.values()
                                         for t in tl]
                            _phantoms.sort()
                            if len(_new_tris) > len(_phantoms):
                                raise ValueError(
                                    f"'{mesh.name}' sim triangle budget exceeded: "
                                    f"{len(_new_tris)} new triangles but only "
                                    f"{len(_phantoms)} deleted slot(s) to reuse "
                                    f"(vanilla budget {_orig_ic // 3}). Delete "
                                    f"{len(_new_tris) - len(_phantoms)} more "
                                    "sim faces first, or exceed the vertex "
                                    "budget to use full topology growth.")
                            for _sv, _t in zip(_new_tris, _phantoms):
                                _orig_face_bytes[
                                    _t * 3 * _isz:(_t + 1) * 3 * _isz] = (
                                    pack(_ifmt, _sv[0])
                                    + pack(_ifmt, _sv[2])
                                    + pack(_ifmt, _sv[1]))
                                _written_tris.add(_t)
                    # Leftover phantom tris referencing a REUSED or MOVED slot
                    # can stretch from their old neighborhood to the slot's
                    # new position.  Besides producing visible/collision
                    # slivers, growth-mode cooking can turn those edges into
                    # real constraints.  Retarget each problematic reference
                    # to a stable surviving original slot nearest its SOURCE
                    # position, keeping the phantom local and inert.
                    _problem_slots = (set(lod.exported_sim_reused)
                                      | set(lod.exported_sim_moved))
                    if _problem_slots and len(_position_elements) == 1:
                        _leftover = {t for tl in _orig_tri_slots.values()
                                     for t in tl} - _written_tris
                        _surv = sorted(set(_claimed) - _problem_slots)
                        def _fpos(s):
                            _start = _abs_voa + s * vs
                            return _decode_position(
                                file_data[_start:_start + vs])
                        _spos = {s: _fpos(s) for s in _surv}
                        _near = {}
                        for s in _problem_slots:
                            p = _fpos(s)
                            _near[s] = min(
                                _surv, key=lambda u: (
                                    (p[0]-_spos[u][0])**2
                                    + (p[1]-_spos[u][1])**2
                                    + (p[2]-_spos[u][2])**2)) \
                                if _surv else s
                        _retg = 0
                        for _t in _leftover:
                            _tv = [unpack(_ifmt, _orig_face_bytes[
                                (_t*3+_j)*_isz:(_t*3+_j+1)*_isz])[0]
                                for _j in range(3)]
                            if any(v in _problem_slots for v in _tv):
                                for _j in range(3):
                                    _orig_face_bytes[
                                        (_t*3+_j)*_isz:(_t*3+_j+1)*_isz] = \
                                        pack(_ifmt, _near.get(_tv[_j],
                                                              _tv[_j]))
                                _retg += 1
                        if _retg:
                            logger.debug(
                                "%s: %d leftover phantom triangle(s) retargeted "
                                "off reused/moved slots",
                                mesh.name, _retg)
                    fd = bytes(_orig_face_bytes) + bytes(_appended_face_bytes)
                    new_index_count = len(fd) // _isz
                    # Tris that exist in the CURRENT sim mesh (kept originals +
                    # rewritten slots). Leftover phantoms are excluded: render
                    # rows referencing them must be re-attached or released.
                    lod.exported_sim_valid_tris = _matched_tris | _written_tris
                else:
                    # Render: remap face indices from Blender to slot numbering.
                    _fd_out = bytearray(len(fd))
                    for _o in range(0, len(fd), _isz):
                        _bvi = unpack(_ifmt, fd[_o:_o + _isz])[0]
                        _fd_out[_o:_o + _isz] = pack(_ifmt, slot_map[_bvi])
                    fd = bytes(_fd_out)

                new_vert_count = slot_final_vc

            if lod.vertex_end_bytes:
                vd += lod.vertex_end_bytes
            if export_normals and lod.normals_end_bytes:
                nd += lod.normals_end_bytes
            if lod.faces_end_bytes:
                fd += lod.faces_end_bytes

            # Signal the .mcloth rewriter to keep every row (identity mapping)
            lod.exported_slot_identity = (slot_final_vc if slot_map is not None else 0)

            # higher_size: sum of data_size for LODs with index -> lod_index in this mesh.
            higher_size = sum(
                mesh.lods[li].data_size
                for li in range(lod_index + 1, len(mesh.lods))
            )

            # Intra-block positions (relative to lod.data_offset).
            # These are preserved from the original and must NOT be included in new_data_size.
            intra_voa = lod.vertex_data_offset_a - higher_size

            # New intra-block positions based on actual buffer sizes.
            new_intra_vob = intra_voa + len(vd)
            new_intra_fb  = new_intra_vob + len(nd)

            # new_data_size is the only writable region (vd+nd+fd), excluding the preserved prefix bytes.
            file_lod_data_size = unpack('<I', file_data[lod.start_offset + lod.lod_field_offset + 28:lod.start_offset + lod.lod_field_offset + 32])[0]
            orig_data_size   = file_lod_data_size - intra_voa  # writable region in source

            # Preserve any trailing bytes after face data (e.g. fa7f sentinel padding).
            if orig_uses_uint32_pre:
                # Must use ORIGINAL vd/nd/fd sizes to correctly locate trailing bytes.
                orig_vc = unpack('<I', file_data[lod.start_offset:lod.start_offset + 4])[0]
                orig_ic = unpack('<I', file_data[lod.start_offset + lod.lod_field_offset + 4:lod.start_offset + lod.lod_field_offset + 8])[0]
                orig_sa = unpack('<I', file_data[lod.start_offset + lod.lod_field_offset + 8:lod.start_offset + lod.lod_field_offset + 12])[0]
                orig_fb_hdr = unpack('<I', file_data[lod.start_offset + lod.lod_field_offset + 20:lod.start_offset + lod.lod_field_offset + 24])[0]
                orig_idx_size = 4 if (orig_fb_hdr > 0 and orig_sa == orig_fb_hdr // 4) else 2
                orig_vd_size = orig_vc * mesh.vertex_stride
                orig_nd_size = orig_vc * mesh.normals_stride
                orig_fd_size = orig_ic * orig_idx_size
            else:
                orig_vc = unpack('<I', file_data[lod.start_offset:lod.start_offset + 4])[0]
                orig_ic = unpack('<I', file_data[lod.start_offset + lod.lod_field_offset + 4:lod.start_offset + lod.lod_field_offset + 8])[0]
                orig_vd_size = orig_vc * mesh.vertex_stride
                orig_nd_size = orig_vc * mesh.normals_stride
                orig_fd_size = orig_ic * 2 # uint16 indices
            orig_trailing_size = orig_data_size - orig_vd_size - orig_nd_size - orig_fd_size
            if orig_trailing_size > 0:
                trailing_abs = lod.data_offset + intra_voa + orig_vd_size + orig_nd_size + orig_fd_size
                trailing_bytes = bytes(file_data[trailing_abs:trailing_abs + orig_trailing_size])
            else:
                trailing_bytes = b''
                orig_trailing_size = 0

            new_data_size    = len(vd) + len(nd) + len(fd) + len(trailing_bytes)
            delta = new_data_size - orig_data_size  # bytes added (negative = shrink)

            # Absolute positions in file_data
            abs_voa     = lod.data_offset + intra_voa
            new_abs_vob = lod.data_offset + new_intra_vob
            new_abs_fb  = lod.data_offset + new_intra_fb
            # Insertion point is at the end of the full block (including prefix)
            insert_at   = lod.data_offset + file_lod_data_size

            if delta > 0:
                # Growing: insert delta bytes into file_data at insert_at
                file_data[insert_at:insert_at] = b'\x00' * delta
            elif delta < 0:
                # Shrinking: remove the freed bytes from file_data
                shrink_start = lod.data_offset + intra_voa + new_data_size
                del file_data[shrink_start:insert_at]

            if delta != 0:
                # Update data_offset for every LOD in every mesh whose block starts after the insertion point
                for other_mesh in asset.meshes:
                    for other_lod in other_mesh.lods:
                        if other_lod.data_offset > lod.data_offset:
                            fp = other_lod.data_offset_file_pos
                            old_val = unpack('<I', file_data[fp:fp+4])[0]
                            file_data[fp:fp+4] = pack('<I', old_val + delta)

                # Update asset.size if the edited LOD lives in the header section
                if lod.data_offset < asset_size:
                    asset_size += delta
                    file_data[4:8] = pack('<I', asset_size)

                # Update voa/vob/fb AND size_a for lower-indexed LODs in this mesh.
                # size_a must stay fb//2 (fb//4 for uint32 indices) or the mesh
                # corrupts in-game.
                for li in range(0, lod_index):
                    other_lod = mesh.lods[li]
                    so = other_lod.start_offset
                    fo = other_lod.lod_field_offset
                    old_fb = unpack('<I', file_data[so + fo + 20:so + fo + 24])[0]
                    old_sa = unpack('<I', file_data[so + fo + 8:so + fo + 12])[0]
                    for field_off in (12, 16, 20):  # voa, vob, fb
                        old = unpack('<I', file_data[so + fo + field_off:so + fo + field_off + 4])[0]
                        file_data[so + fo + field_off:so + fo + field_off + 4] = pack('<I', old + delta)
                    other_uses_uint32 = (old_fb > 0 and old_sa == old_fb // 4)
                    new_sa = (old_fb + delta) // 4 if other_uses_uint32 else (old_fb + delta) // 2
                    file_data[so + fo + 8:so + fo + 12] = pack('<I', new_sa)

                # Shift the second-section ABSOLUTE offsets - field [5] of the 28
                # extra LOD header bytes (see the LOD list notes in Mesh.parse),
                # located at data_offset field + 32. Those blocks live after all
                # primary LOD blocks, so resizing any LOD moves them. '>=' matters:
                # the first block starts exactly at insert_at when LOD0 grows.
                for other_mesh in asset.meshes:
                    if getattr(other_mesh, 'lod_info_type', 0) != 2:
                        continue
                    for other_lod in other_mesh.lods:
                        sp = other_lod.data_offset_file_pos + 32
                        old_val = unpack('<I', file_data[sp:sp + 4])[0]
                        if old_val >= insert_at:
                            file_data[sp:sp + 4] = pack('<I', old_val + delta)

            # Write the new vertex/normal/face data at their correct positions.
            abs_voa     = lod.data_offset + intra_voa
            new_abs_vob = lod.data_offset + new_intra_vob
            new_abs_fb  = lod.data_offset + new_intra_fb

            file_data[abs_voa    :abs_voa     + len(vd)] = vd
            file_data[new_abs_vob:new_abs_vob + len(nd)] = nd
            file_data[new_abs_fb :new_abs_fb  + len(fd)] = fd
            if trailing_bytes:
                trail_abs = new_abs_fb + len(fd)
                file_data[trail_abs:trail_abs + len(trailing_bytes)] = trailing_bytes

            # Patch the edited LOD's own header fields.
            so = lod.start_offset
            fo = lod.lod_field_offset
            new_vob_for_header = higher_size + new_intra_vob
            new_fb_for_header  = higher_size + new_intra_fb
            # data_size in the header = intra_voa (prefix) + writable region
            new_file_data_size = intra_voa + new_data_size
            # size_a: fb//2 for uint16, fb//4 for uint32.
            # Use uint32 if original mesh used it OR if vert count exceeds uint16 range.
            use_uint32_faces = orig_uses_uint32_pre or new_vert_count > 65535
            new_size_a = new_fb_for_header // 4 if use_uint32_faces else new_fb_for_header // 2
            file_data[so + 0: so + 4] = pack('<I', new_vert_count)
            file_data[so + fo + 4: so + fo + 8] = pack('<I', new_index_count)
            file_data[so + fo + 8: so + fo + 12] = pack('<I', new_size_a)  # size_a
            # voa (so+fo+12) is unchanged
            file_data[so + fo + 16: so + fo + 20] = pack('<I', new_vob_for_header)  # vob
            file_data[so + fo + 20: so + fo + 24] = pack('<I', new_fb_for_header)  # fb
            # data_offset (so+fo+24) is unchanged for the edited LOD itself
            file_data[so + fo + 28: so + fo + 32] = pack('<I', new_file_data_size)  # data_size

            # Update the in-memory LOD so re-import in the same session uses correct values.
            lod.vertex_count         = new_vert_count
            lod.index_count          = new_index_count
            lod.vertex_data_offset_b = new_vob_for_header
            lod.face_block_offset    = new_fb_for_header
            lod.data_size            = new_file_data_size

            # For other LODs: update data_offset and reversed-buffer offsets
            if delta != 0:
                for other_mesh in asset.meshes:
                    for other_lod in other_mesh.lods:
                        if other_lod.data_offset > lod.data_offset:
                            # Read the patched value from file_data
                            fp = other_lod.data_offset_file_pos
                            other_lod.data_offset = unpack('<I', file_data[fp:fp+4])[0]

                for li in range(0, lod_index):
                    other_lod = mesh.lods[li]
                    other_lod_so = other_lod.start_offset
                    other_lod_fo = other_lod.lod_field_offset
                    other_lod.vertex_data_offset_a = unpack('<I', file_data[other_lod_so + other_lod_fo + 12:other_lod_so + other_lod_fo + 16])[0]
                    other_lod.vertex_data_offset_b = unpack('<I', file_data[other_lod_so + other_lod_fo + 16:other_lod_so + other_lod_fo + 20])[0]
                    other_lod.face_block_offset = unpack('<I', file_data[other_lod_so + other_lod_fo + 20:other_lod_so + other_lod_fo + 24])[0]

        with open(out_path, 'wb') as out:
            out.write(file_data)


    @staticmethod
    def _apply_header_patches(file_path: str, mesh, skeletal_mesh: SkeletalMeshAsset, operator=None):
        """
        Apply all staged header-level patches to an already-written mod file:
        bone remaps, bone additions, mesh rename, and zero-out.
        """
        # --- Bone remaps ---
        if mesh.pending_bone_remaps:
            with open(file_path, 'rb+') as f:
                mesh_bones_list = list(mesh.mesh_bones.items())
                for slot_idx, (new_skel_idx, new_matrix) in mesh.pending_bone_remaps.items():
                    if slot_idx < len(mesh.mesh_bone_file_offsets):
                        index_offset = mesh.mesh_bone_file_offsets[slot_idx]
                        matrix_offset = index_offset - 64
                        f.seek(matrix_offset)
                        f.write(pack('<16f', *new_matrix))
                        f.seek(index_offset)
                        f.write(pack('<H', new_skel_idx))
            new_mesh_bones = {}
            for slot_idx, (old_skel_idx, matrix) in enumerate(mesh_bones_list):
                remap = mesh.pending_bone_remaps.get(slot_idx)
                if remap is not None:
                    new_skel_idx, new_matrix = remap
                    new_mesh_bones[new_skel_idx] = new_matrix
                else:
                    new_mesh_bones[old_skel_idx] = matrix
            mesh.mesh_bones = new_mesh_bones
            mesh.pending_bone_remaps = {}

        # Bone additions
        if mesh.pending_bone_additions:
            n = len(mesh.pending_bone_additions)
            insert_at = mesh.bone_table_end_offset
            inserted_bytes = n * 66  # 64-byte matrix + 2-byte index per slot

            new_slot_bytes = b''
            for new_skel_idx, new_matrix in mesh.pending_bone_additions:
                new_slot_bytes += pack('<16f', *new_matrix)
                new_slot_bytes += pack('<H', new_skel_idx)

            with open(file_path, 'rb') as f:
                file_data = bytearray(f.read())
            file_data[insert_at:insert_at] = new_slot_bytes

            old_u = unpack('<H', file_data[mesh.u_count_offset:mesh.u_count_offset + 2])[0]
            file_data[mesh.u_count_offset:mesh.u_count_offset + 2] = pack('<H', old_u + n)

            # The bone table lives in the header section - grow asset.size to match.
            old_asset_size = unpack('<I', file_data[4:8])[0]
            file_data[4:8] = pack('<I', old_asset_size + inserted_bytes)

            for other_mesh in skeletal_mesh.meshes:
                for lod in other_mesh.lods:
                    if lod.data_offset_file_pos > insert_at:
                        field_pos = lod.data_offset_file_pos + inserted_bytes
                    else:
                        field_pos = lod.data_offset_file_pos
                    old_val = unpack('<I', file_data[field_pos:field_pos + 4])[0]
                    if old_val > 0:
                        file_data[field_pos:field_pos + 4] = pack('<I', old_val + inserted_bytes)
                    # Shift the second-section absolute offset (field [5], data_offset field
                    # + 32; see Mesh.parse) too.
                    if getattr(other_mesh, 'lod_info_type', 0) == 2:
                        sp = field_pos + 32
                        sec2_val = unpack('<I', file_data[sp:sp + 4])[0]
                        if sec2_val > 0:
                            file_data[sp:sp + 4] = pack('<I', sec2_val + inserted_bytes)
                    lod.data_offset += inserted_bytes
                    lod.data_offset_file_pos = field_pos

            with open(file_path, 'wb') as f:
                f.write(file_data)

            for i in range(len(mesh.mesh_bone_file_offsets)):
                if mesh.mesh_bone_file_offsets[i] >= insert_at:
                    mesh.mesh_bone_file_offsets[i] += inserted_bytes
            for si, (new_skel_idx, new_matrix) in enumerate(mesh.pending_bone_additions):
                new_index_offset = insert_at + si * 66 + 64
                mesh.mesh_bone_file_offsets.append(new_index_offset)
                mesh.mesh_bones[new_skel_idx] = new_matrix
            mesh.bone_table_end_offset = insert_at + inserted_bytes
            mesh.pending_bone_additions = []

        # Zero out all LODs
        if mesh.zeroed_out_in_session:
            with open(file_path, 'rb+') as f:
                for lod in mesh.lods:
                    for v in range(lod.vertex_count):
                        f.seek(lod.data_offset + v * mesh.vertex_stride)
                        lod.write_vertex_position(f, pos=(0.0, 0.0, 0.0), scale=None if mesh.position_type == 1 else 1)

        # Mesh name rename
        if mesh.pending_rename_new:
            padded = (mesh.pending_rename_new.encode('utf-8')
                      + b'\x00' * (mesh.name_length - len(mesh.pending_rename_new)))
            try:
                with open(file_path, 'rb+') as f:
                    f.seek(mesh.name_offset + 2)
                    f.write(padded)
            except Exception as e:
                if operator:
                    operator.report({'ERROR'}, f"Failed to patch mesh name in mod file: {e}")

    @staticmethod
    def normalize_weights(raw_weights, max_bones):
        """
        Normalize so the weights sum to 1.0.
        Normalize before encoding to ensure encode_weights_u8/u16 only need to correct the rounding error.
        """
        if len(raw_weights) > max_bones:       # more than the layout holds: the heaviest are kept (in
            keep = sorted(range(len(raw_weights)), key=lambda i: -raw_weights[i][1])[:max_bones]
            sw = [raw_weights[i] for i in sorted(keep)]   # their order), not the first vertex groups
        else:
            sw = raw_weights
        total = sum(w for _, w in sw)
        if total <= 0.0:
            return sw
        inv = 1.0 / total
        return [(s, w * inv) for s, w in sw]

    @staticmethod
    def encode_weights_scaled(sw, scale):
        """
        Encode (slot, weight) pairs as integers summing exactly to `scale`, each within one unit of
        its ideal value (largest remainder: floor every weight, then hand the units left over to the
        largest fractions, ties to the earlier entry). Weights are normalised first.
        """
        if not sw:
            return []
        ws = [max(0.0, float(w)) for _, w in sw]
        total = sum(ws)
        if total <= 0.0:
            return [(s, scale if i == 0 else 0) for i, (s, _w) in enumerate(sw)]
        ideal = [w * scale / total for w in ws]
        base = [int(x) for x in ideal]
        left = scale - sum(base)
        order = sorted(range(len(ideal)), key=lambda i: (-(ideal[i] - base[i]), i))
        for i in order[:left]:
            base[i] += 1
        return [(s, base[i]) for i, (s, _w) in enumerate(sw)]

    @staticmethod
    def encode_weights_u8(sw):
        """uint8 weights summing exactly to 255 (see encode_weights_scaled)."""
        return BlenderMeshExporter.encode_weights_scaled(sw, 255)

    @staticmethod
    def encode_weights_u16(sw):
        """uint16 weights summing exactly to 32767 (see encode_weights_scaled)."""
        return BlenderMeshExporter.encode_weights_scaled(sw, 32767)

    @staticmethod
    def convert_coordinate(co):
        return Vector((co[0] * -1, co[1], co[2]))

    @staticmethod
    def write_vertices(file, mesh:SkeletalMeshAsset.Mesh, lod_index=0):
        f = file
        obj = BME.find_object_by_name(_lod_obj_name(mesh, lod_index))
        lod: SkeletalMeshAsset.Mesh.LOD = mesh.lods[lod_index]
        if obj:
            data = obj.data
            bm = bmesh.new()
            bm.from_mesh(data)
            bm.verts.ensure_lookup_table()
            stride = mesh.vertex_stride
            pos_length = 8 if mesh.position_type == 0 else 12
            mesh_bones = list(mesh.mesh_bones.keys())  # skeleton bone indices in mesh-slot order

            # Map: bone name -> mesh slot index
            name_to_mesh_slot = {}
            for slot, skel_idx in enumerate(mesh_bones):
                if skel_idx < len(asset.bones):
                    name_to_mesh_slot[asset.bones[skel_idx].name] = slot

            # Map: Blender vertex group index -> mesh slot index (matched by bone name)
            vgroup_to_mesh_slot = {}
            for vg in obj.vertex_groups:
                if vg.name in name_to_mesh_slot:
                    vgroup_to_mesh_slot[vg.index] = name_to_mesh_slot[vg.name]

            # Fallback: if no vertex groups matched by name (e.g. bone names differ between
            # models), attempt to match by the numeric suffix of the group name against the
            # mesh-slot index, then fall back to treating the group index itself as the mesh
            # slot.  This prevents weights from being silently dropped on export.
            if not vgroup_to_mesh_slot and obj.vertex_groups:
                print(f"[AFoPMT] WARNING: No vertex groups on '{obj.name}' matched bone names "
                      f"in mesh '{mesh.name}'. Attempting index-based fallback mapping.")
                import re as _re
                for vg in obj.vertex_groups:
                    # Try to parse a trailing integer from the group name (e.g. "Bone_7" -> 7)
                    m = _re.search(r'(\d+)$', vg.name)
                    if m:
                        slot = int(m.group(1))
                    else:
                        slot = vg.index
                    if slot < len(mesh_bones):
                        vgroup_to_mesh_slot[vg.index] = slot
                if vgroup_to_mesh_slot:
                    print(f"[AFoPMT] Index-based fallback produced {len(vgroup_to_mesh_slot)} "
                          f"group mappings for '{obj.name}'.")
                else:
                    print(f"[AFoPMT] ERROR: Index-based fallback also failed for '{obj.name}'. "
                          f"Weights will be zero. Check that vertex group names match skeleton "
                          f"bone names or contain a bone index suffix.")

            # For int16 positions, read per-vertex w scale from the original source file.
            # Always read from SWOMT.AssetPath using the original data_offset from the
            # file header. lod.data_offset may have been corrupted in-memory by a prior
            # mesh export in the same _write_mod_file call (ExportAllLODs exports all
            # meshes at a given LOD level in one call).
            SWOMT = bpy.context.scene.SWOMT
            src_path = SWOMT.AssetPath
            with open(src_path, 'rb') as _f:
                _f.seek(lod.data_offset_file_pos)
                orig_data_offset = unpack('<I', _f.read(4))[0]

            if mesh.position_type == 0:
                original_w = []
                higher_size_w = sum(
                    mesh.lods[li].data_size
                    for li in range(lod_index + 1, len(mesh.lods))
                )
                intra_voa_w = lod.vertex_data_offset_a - higher_size_w
                abs_voa_w_read = orig_data_offset + intra_voa_w
                with open(src_path, 'rb') as src:
                    src.seek(abs_voa_w_read + 6)  # skip x,y,z int16s to reach w
                    for _ in range(lod.vertex_count):
                        original_w.append(unpack('<h', src.read(2))[0])
                        src.seek(stride - 2, 1)
                if len(data.vertices) != lod.vertex_count:
                    # Replacement mesh: derive a scale from the new mesh's actual
                    # extents so every coordinate fits in [-scale, scale] without
                    # overflow or silent skipping.  Averaging the original w values
                    # is unreliable when the replacement is a different size/position.
                    if data.vertices:
                        max_coord = max(
                            max(abs(v.co.x), abs(v.co.y), abs(v.co.z))
                            for v in data.vertices
                        )
                    else:
                        max_coord = 1.0
                    fallback_scale = max(1, int(max_coord) + 1)
                    original_w = [fallback_scale] * len(data.vertices)
            else:
                original_w = [None] * len(data.vertices)

            # Read original weight+index bytes per vertex when THIS LOD's vert count
            # is unchanged (they are indexed by vertex index) and export_weights is unchecked.
            export_weights = (bpy.context.scene.SWOMT.export_weights
                              or len(data.vertices) != lod.vertex_count)
            weight_bytes_per_vert = stride - pos_length

            # Compute abs_voa once for weight reading (use orig_data_offset from file)
            higher_size_w = sum(
                mesh.lods[li].data_size
                for li in range(lod_index + 1, len(mesh.lods))
            )
            intra_voa_w = lod.vertex_data_offset_a - higher_size_w
            abs_voa_w   = orig_data_offset + intra_voa_w

            orig_weight_bytes = None
            # Per-vertex data needed when export_weights=True and stride=32
            orig_stride32_data = None
            # Per-vertex original index bytes for packed-uint8 strides (stride=16 int16, else-branch)
            # Used to preserve the original bone index in zero-weight padding slots, which the
            # game may use as secondary bone references independent of weight.
            orig_index_bytes = None
            # Detect stride=32 layout variant
            stride32_use_u16 = stride == 32 and len(mesh.mesh_bones) > 256

            # Layout C: 12x uint8 weights, 12x uint8 indices.
            stride32_layout_c = False
            if stride == 32 and not stride32_use_u16 and lod.vertex_count > 0:
                _n_slots = len(mesh.mesh_bones)
                with open(src_path, 'rb') as _src_lc:
                    _src_lc.seek(abs_voa_w + pos_length)
                    _peek24 = _src_lc.read(24)
                _a_w_check = unpack('<8H', _peek24[:16])
                if sum(_a_w_check) != 32767:
                    _c_i_check = list(_peek24[12:24])
                    if _n_slots <= 256 and all(0 <= x < _n_slots for x in _c_i_check):
                        stride32_layout_c = True

            if not export_weights and weight_bytes_per_vert > 0:
                orig_weight_bytes = []
                with open(src_path, 'rb') as src:
                    for vi in range(lod.vertex_count):
                        src.seek(abs_voa_w + vi * stride + pos_length)
                        orig_weight_bytes.append(src.read(weight_bytes_per_vert))
            elif export_weights:
                # Read the original weight/index data from the source file for stride=32
                # meshes, where the layout variant (A/B/C) and active slot count must be
                # preserved. Other strides always write weights sorted by descending weight.
                if stride == 32 and lod.vertex_count > 0:
                    orig_stride32_data = []
                    with open(src_path, 'rb') as src:
                        for vi in range(lod.vertex_count):
                            src.seek(abs_voa_w + vi * stride + pos_length)
                            if stride32_use_u16:
                                # Layout B
                                all_w = list(src.read(6))
                                src.seek(2, 1) # skip 2 padding bytes
                                all_i = list(unpack('<6H', src.read(12)))
                            elif stride32_layout_c:
                                # Layout C
                                all_w = list(src.read(12))
                                all_i = list(src.read(12))
                            else:
                                # Layout A
                                all_w = unpack('<8H', src.read(16))
                                all_i = list(src.read(8))
                            orig_stride32_data.append((all_w, all_i))
                elif stride not in (12, 20, 32, 36, 40, 44) and lod.vertex_count > 0:
                    # Packed uint8 strides (stride=16 int16, stride=24, and any other else-branch
                    # strides): read the original index bytes so zero-weight padding slots can
                    # preserve the original bone index rather than being zeroed out.
                    wc_idx = int(weight_bytes_per_vert / 2)
                    orig_index_bytes = []
                    with open(src_path, 'rb') as src:
                        for vi in range(lod.vertex_count):
                            src.seek(abs_voa_w + vi * stride + pos_length + wc_idx)
                            orig_index_bytes.append(src.read(wc_idx))

            for vi, v in enumerate(bm.verts):
                stride_start = f.tell()

                # Write position
                lod.write_vertex_position(
                    f,
                    pos=BME.convert_coordinate(v.co),
                    scale=original_w[vi],
                )
                f.seek(stride_start + pos_length)

                # Write bone weights - use original bytes if vert count is unchanged
                if orig_weight_bytes is not None:
                    f.write(orig_weight_bytes[vi])
                    f.seek(stride_start + stride)
                    continue

                # Gather bone weights
                raw_weights = []
                if weight_bytes_per_vert > 0:
                    vertex = data.vertices[v.index]
                    for vge in vertex.groups:
                        slot = vgroup_to_mesh_slot.get(vge.group)
                        if slot is not None and vge.weight > 0.0:
                            raw_weights.append((slot, vge.weight))
                    raw_weights.sort(key=lambda x: x[1], reverse=True)

                    if not raw_weights:
                        raise ValueError(
                            f"'{mesh.name}' LOD{lod_index} has vertices with no bone weights. "
                            f"Assign bone weights to all vertices before exporting."
                        )

                # Write bone weights
                #
                # *** If a new `elif stride == N:` is added to the branch below, or an
                # existing stride's index width (bp.uint8 vs bp.uint16) is changed,
                # update '_UINT8_INDEX_LIMITED_STRIDES/_UINT16_NON_LIMITED_STRIDES' to match.
                # Otherwise, the 256-slot-reuse logic in Add Bone Slots will stop catching meshes that need it. ***
                if weight_bytes_per_vert == 0:
                    pass
                elif stride == 12:
                    # 4x uint8 bone slot indices, no weight bytes - Weight 1.0 on first index
                    for _ in range(4):
                        f.write(bp.uint8(max(raw_weights, key=lambda t: t[1])[0] if raw_weights else 0))

                elif stride == 16:
                    if pos_length == 12:
                        # Float XYZ position (12b) + 1x uint8 bone slot index + 3b padding.
                        # Same as stride=12 (weight 1.0 on first index) but with float positions.
                        slot = max(raw_weights, key=lambda t: t[1])[0] if raw_weights else 0   # (the heaviest)
                        f.write(bp.uint8(slot))
                        f.write(b'\x00\x00\x00')  # 3 padding bytes
                    else:
                        # Int16 position (8b) + 4x uint8_norm weights + 4x uint8 indices
                        wc = 4
                        sw = BME.normalize_weights(raw_weights, wc)
                        enc = BME.encode_weights_u8(sw)
                        for i in range(wc):
                            f.write(bp.uint8(enc[i][1] if i < len(enc) else 0))
                        orig_idx = orig_index_bytes[vi] if (orig_index_bytes is not None and vi < len(orig_index_bytes)) else None
                        for i in range(wc):
                            if i < len(enc):
                                f.write(bp.uint8(enc[i][0]))
                            else:
                                f.write(bp.uint8(orig_idx[i] if orig_idx is not None else 0))

                elif stride == 20:
                    max_bones = 4
                    sw = BME.normalize_weights(raw_weights, max_bones)
                    enc = BME.encode_weights_u16(sw)
                    for _, e in enc:
                        f.write(bp.uint16(e))
                    for _ in range(max_bones - len(enc)):
                        f.write(bp.uint16(0))
                    for s, _ in enc:
                        f.write(bp.uint8(s))
                    for _ in range(max_bones - len(enc)):
                        f.write(bp.uint8(0))

                elif stride == 32:
                    vert_count_matches = len(data.vertices) == lod.vertex_count
                    if orig_stride32_data is not None and vert_count_matches and vi < len(orig_stride32_data):
                        orig_all_w, orig_all_i = orig_stride32_data[vi]
                        if stride32_use_u16:
                            # Layout B
                            remaining = {s: w for s, w in BME.normalize_weights(raw_weights, 6)}
                            # fill zero-weight slots with any added-bone weights that original indices don't cover.
                            all_i = list(orig_all_i)
                            extra = sorted(remaining.keys() - set(all_i),
                                           key=lambda s: remaining[s], reverse=True)
                            for k in range(6):
                                if all_i[k] not in remaining and extra:
                                    all_i[k] = extra.pop(0)
                            # Pre-encode all 6 weights as a batch to fix rounding sum
                            ordered = [(all_i[k], remaining.pop(all_i[k], 0.0)) for k in range(6)]
                            enc = BME.encode_weights_u8(ordered)
                            for _, e in enc:
                                f.write(bp.uint8(e))
                            f.write(b'\x00\x00') # 2 padding bytes
                            # Write 6 uint16 indices
                            for idx in all_i:
                                f.write(bp.uint16(idx))
                        elif stride32_layout_c:
                            # Layout C
                            remaining = {s: w for s, w in BME.normalize_weights(raw_weights, 12)}
                            all_i = list(orig_all_i)
                            extra = sorted(remaining.keys() - set(all_i),
                                           key=lambda s: remaining[s], reverse=True)
                            for k in range(12):
                                if all_i[k] not in remaining and extra:
                                    all_i[k] = extra.pop(0)
                            # Pre-encode all 12 weights as a batch to fix rounding sum
                            ordered = [(all_i[k], remaining.pop(all_i[k], 0.0)) for k in range(12)]
                            enc = BME.encode_weights_u8(ordered)
                            for _, e in enc:
                                f.write(bp.uint8(e))
                            for bone in all_i:
                                f.write(bp.uint8(bone))
                        else:
                            # Layout A
                            weight_slots = range(8) if sum(orig_all_w) == 32767 else range(4)
                            remaining = {s: w for s, w in BME.normalize_weights(raw_weights, len(weight_slots))}
                            # Inject added-bone weights into zero-weight positions.
                            all_i = list(orig_all_i)
                            empty_slots = [k for k in weight_slots if orig_all_w[k] == 0]
                            extra = sorted(remaining.keys() - set(all_i),
                                           key=lambda s: remaining[s], reverse=True)
                            for k in empty_slots:
                                if not extra:
                                    break
                                all_i[k] = extra.pop(0)
                            # Pre-encode active weight slots as a batch to fix rounding sum
                            ordered = [(all_i[slot], remaining.pop(all_i[slot], 0.0)) for slot in weight_slots]
                            enc = BME.encode_weights_u16(ordered)
                            for _, e in enc:
                                f.write(bp.uint16(e))
                            for slot in range(len(weight_slots), 8):
                                f.write(bp.uint16(orig_all_w[slot]))
                            for bone in all_i:
                                f.write(bp.uint8(bone))
                    else:
                        # Vert count changed: write by weight desc
                        if stride32_use_u16:
                            # Layout B
                            sw = BME.normalize_weights(raw_weights, 6)
                            enc = BME.encode_weights_u8(sw)
                            for _, e in enc:
                                f.write(bp.uint8(e))
                            for _ in range(6 - len(enc)):
                                f.write(bp.uint8(0))
                            f.write(b'\x00\x00')
                            for s, _ in sw[:6]:
                                f.write(bp.uint16(s))
                            for _ in range(6 - min(len(sw), 6)):
                                f.write(bp.uint16(0))
                        elif stride32_layout_c:
                            # Layout C
                            sw = BME.normalize_weights(raw_weights, 12)
                            enc = BME.encode_weights_u8(sw)
                            for _, e in enc:
                                f.write(bp.uint8(e))
                            for _ in range(12 - len(enc)):
                                f.write(bp.uint8(0))
                            for s, _ in sw:
                                f.write(bp.uint8(s))
                            for _ in range(12 - len(sw)):
                                f.write(bp.uint8(0))
                        else:
                            # Layout A
                            sw = BME.normalize_weights(raw_weights, 8)
                            enc = BME.encode_weights_u16(sw)
                            for _, e in enc:
                                f.write(bp.uint16(e))
                            for _ in range(8 - len(enc)):
                                f.write(bp.uint16(0))
                            for s, _ in sw:
                                f.write(bp.uint8(s))
                            for _ in range(8 - len(sw)):
                                f.write(bp.uint8(0))

                elif stride == 36:
                    max_bones = 8
                    sw = BME.normalize_weights(raw_weights, max_bones)
                    enc = BME.encode_weights_u16(sw)
                    for _, e in enc:
                        f.write(bp.uint16(e))
                    for _ in range(max_bones - len(enc)):
                        f.write(bp.uint16(0))
                    for s, _ in sw:
                        f.write(bp.uint8(s))
                    for _ in range(max_bones - len(sw)):
                        f.write(bp.uint8(0))

                elif stride == 40:
                    max_bones = 8
                    sw = BME.normalize_weights(raw_weights, max_bones)
                    enc = BME.encode_weights_u16(sw)
                    for _, e in enc:
                        f.write(bp.uint16(e))
                    for _ in range(max_bones - len(enc)):
                        f.write(bp.uint16(0))
                    for s, _ in sw:
                        f.write(bp.uint16(s))
                    for _ in range(max_bones - len(sw)):
                        f.write(bp.uint16(0))

                elif stride == 44:
                    max_bones = 12
                    sw = BME.normalize_weights(raw_weights, max_bones)
                    enc = BME.encode_weights_u8(sw)
                    for i in range(max_bones):
                        f.write(bp.uint8(enc[i][1] if i < len(enc) else 0))
                    for i in range(max_bones):
                        f.write(bp.uint16(enc[i][0] if i < len(enc) else 0))

                else:
                    wc = int((stride - pos_length) / 2)
                    sw = BME.normalize_weights(raw_weights, wc)
                    enc = BME.encode_weights_u8(sw)
                    for i in range(wc):
                        f.write(bp.uint8(enc[i][1] if i < len(enc) else 0))
                    orig_idx = orig_index_bytes[vi] if (orig_index_bytes is not None and vi < len(orig_index_bytes)) else None
                    for i in range(wc):
                        if i < len(enc):
                            f.write(bp.uint8(enc[i][0]))
                        else:
                            f.write(bp.uint8(orig_idx[i] if orig_idx is not None else 0))

                # Advance to next vertex slot
                f.seek(stride_start + stride)
            bm.free()



    @staticmethod
    def write_normals(file, mesh:SkeletalMeshAsset.Mesh, lod_index=0):
        f = file
        obj = BME.find_object_by_name(_lod_obj_name(mesh, lod_index))
        lod: SkeletalMeshAsset.Mesh.LOD = mesh.lods[lod_index]

        # Per-vertex preservation data (colors/UVs/trailing/tangents) must be read from the
        # LOD whose numbering mmb_vertex_order refers to - generated LODs carry LOD0 indices (mmb_lod_source).
        # Vertex colors in particular hold the cloth driven-mask, so a wrong source scrambles it.
        pres_li = lod_index
        if obj is not None:
            _src = obj.get('mmb_lod_source', lod_index)
            if isinstance(_src, int) and 0 <= _src < len(mesh.lods):
                pres_li = _src
        pres_lod = mesh.lods[pres_li]
        # The file's rows are 'this object's vertices' only while the file still holds, for that LOD,
        # what the object was read from. After an export rewrote the LOD (other vertices, another
        # order), vertex numbers and the order noted at import point at other vertices' rows: taking
        # colours, tangents or spare bytes from them scrambled them a little more with each export.
        # Then everything is written from the object, as for new geometry.
        _rows_ok = False
        if obj is not None:
            try:
                from . import decl_io as _dio
                _rows_ok = _dio._rows_are_the_objects(obj, mesh, pres_li)
            except Exception as _e:
                print(f"[AFoPMT] {_e}")
        if obj:
            data = obj.data

            # Save custom split normals before calc_tangents() - it resets loop normals
            # to geometry-derived values, discarding any custom normals on the mesh.
            saved_loop_normals = None
            if data.has_custom_normals:
                saved_loop_normals = [l.normal.copy() for l in data.loops]

            bm = bmesh.new()
            bm.from_mesh(data)
            bm.verts.ensure_lookup_table()
            bm.faces.ensure_lookup_table()
            data.loops.data.calc_tangents()

            # Restore custom normals after calc_tangents() reset them
            if saved_loop_normals is not None:
                data.normals_split_custom_set(saved_loop_normals)

            # Gather per-vertex normal, tangent, bitangent-sign, and UV data from loops
            NTB = [(Vector((1.0, 0.0, 0.0)), Vector((0.0, 1.0, 0.0)), 1.0)] * len(data.vertices)
            all_uvs = [[(0.0, 0.0)] * len(data.vertices) for _ in range(mesh.uv_count)]

            # Detect UV Convention
            uv_centred_u = []
            uv_centred_v = []
            for ui in range(mesh.uv_count):
                # Prefer attributes
                cu_attr = data.attributes.get(f'mmb_uv{ui}_centred_u')
                cv_attr = data.attributes.get(f'mmb_uv{ui}_centred_v')
                if cu_attr is not None:
                    uv_centred_u.append(bool(cu_attr.data[0].value))
                elif ui < len(data.uv_layers):
                    uv_centred_u.append(False)
                else:
                    uv_centred_u.append(False)
                if cv_attr is not None:
                    uv_centred_v.append(bool(cv_attr.data[0].value))
                elif ui < len(data.uv_layers):
                    from . import scene_sync as _ss
                    v_vals = _ss.uv_array(data, ui)[1::2]
                    v_min, v_max = float(v_vals.min()), float(v_vals.max())
                    uv_centred_v.append(v_min < -0.05 and abs((v_min + v_max) / 2.0 - 0.5) < 0.15)
                else:
                    uv_centred_v.append(False)

            # For vertices shared between faces with different UVs (seams), average all loop UV values
            # (summed in loop order, as one loop at a time did: the same floats to the last bit)
            import numpy as _np
            _lv = _np.empty(len(data.loops), _np.int64)
            data.loops.foreach_get("vertex_index", _lv)
            for ui in range(mesh.uv_count):
                if ui >= len(data.uv_layers):
                    continue
                from . import scene_sync as _ss
                uva = _ss.uv_array(data, ui).astype(_np.float64)
                us = uva[0::2]
                vs_ = (uva[1::2] - 0.5) if uv_centred_v[ui] else (1 - uva[1::2])
                nv = len(data.vertices)
                su = _np.zeros(nv); sv = _np.zeros(nv); cnt = _np.zeros(nv, _np.int64)
                _np.add.at(su, _lv, us)
                _np.add.at(sv, _lv, vs_)
                _np.add.at(cnt, _lv, 1)
                seen = _np.nonzero(cnt)[0]
                au, av = (su[seen] / cnt[seen]).tolist(), (sv[seen] / cnt[seen]).tolist()
                row = all_uvs[ui]
                for k, vi in enumerate(seen.tolist()):
                    row[vi] = (au[k], av[k])

            for l in data.loops:
                flip = -1.0 if l.bitangent_sign == -1 else 1.0
                NTB[l.vertex_index] = (l.normal, l.tangent, flip)

            SWOMT = bpy.context.scene.SWOMT
            export_uvs = SWOMT.export_uvs or len(data.vertices) != lod.vertex_count or not _rows_ok

            from . import decl_io as _dio1
            if _dio1.layout(mesh) is not None:
                # (every element where the mesh's vertex declaration puts it)
                _dio1.write_second_stream(f, mesh, lod, pres_li, data, bm, NTB, all_uvs, export_uvs, _rows_ok,
                                          bpy.context.scene.SWOMT.export_vertex_colors)
            elif mesh.normal_type == 0:
                # int8_norm format:
                #   4 bytes: normal as (x, y, z) int8_norm + w int8 sign (always -1)
                #   4 bytes: tangent packed as X10Y10Z10W2
                #   color_count * 4 bytes: vertex colors as uint8_norm RGBA
                #   uv_count * 4 bytes: UVs as pairs of int16_norm

                # Read original nw and tangent bytes from source for all vertices.
                SWOMT = bpy.context.scene.SWOMT
                # Always read nw and tangent bytes from the original asset file.
                vert_count_unchanged = len(data.vertices) == lod.vertex_count and _rows_ok
                with open(SWOMT.AssetPath, 'rb') as orig_src:
                    orig_file_bytes = orig_src.read()
                # Higher-LOD data sizes must come from the ORIGINAL file too:
                # in-memory sizes already reflect earlier passes of a multi-LOD
                # export, which would corrupt the preservation read offsets.
                higher_size = sum(
                    unpack('<I', orig_file_bytes[
                        mesh.lods[li].start_offset + mesh.lods[li].lod_field_offset + 28:
                        mesh.lods[li].start_offset + mesh.lods[li].lod_field_offset + 32])[0]
                    for li in range(pres_li + 1, len(mesh.lods))
                )
                orig_do  = unpack('<I', orig_file_bytes[pres_lod.data_offset_file_pos:pres_lod.data_offset_file_pos+4])[0]
                orig_vob = unpack('<I', orig_file_bytes[pres_lod.start_offset + pres_lod.lod_field_offset + 16:pres_lod.start_offset + pres_lod.lod_field_offset + 20])[0]
                orig_voa = unpack('<I', orig_file_bytes[pres_lod.start_offset + pres_lod.lod_field_offset + 12:pres_lod.start_offset + pres_lod.lod_field_offset + 16])[0]
                abs_vob_src = orig_do + (orig_vob - higher_size)
                abs_voa_src = orig_do + (orig_voa - higher_size)
                orig_vc_src = unpack('<I', orig_file_bytes[pres_lod.start_offset:pres_lod.start_offset+4])[0]
                ns = mesh.normals_stride
                vs = mesh.vertex_stride

                # Read all original nw, tangent, and color bytes.
                orig_nw       = []
                orig_tangents = []
                orig_colors   = []  # list of raw 4*color_count byte chunks per vertex
                orig_uvs      = []  # list of raw 4*uv_count byte chunks per vertex
                orig_trailing = []  # any extra bytes after color+normal+tangent+UVs

                # color(4*cc) | normal(4) | tangent(4) | UV (per-set, variable width)
                color_count = mesh.color_count if getattr(mesh, 'color_in_normals', True) else 0
                _normal_block = 8  # tangent(4) + normal(4)
                _color_prefix = 4 * color_count

                # Detect per-UV-set encoding from the original file bytes.
                # _uv_is_float32[ui] : 8-byte float pair
                # _uv_wide[ui]       : signed int16/4096, no modulo, native range ~[-8,8]
                # _uv_compact[ui]    : uv_unorm; else int16_norm.
                _uv_is_float32 = []
                _uv_wide = []
                _uv_compact = []
                _uv_u_divisor = []
                _uv_v_divisor = []
                _uv_field_offs = []
                _cur = _color_prefix + _normal_block
                _exp_divs = getattr(mesh, 'uv_divisors', None)
                for _ui in range(mesh.uv_count):
                    _div = _exp_divs[_ui] if (_exp_divs is not None and _ui < len(_exp_divs)) else None
                    _plausible = 0
                    _compact_ok = True
                    if orig_vc_src > 0:
                        for _ni in range(orig_vc_src):
                            _o = abs_vob_src + _ni * ns + _cur
                            _fv = unpack('<f', orig_file_bytes[_o:_o + 4])[0]
                            if _fv == _fv and (_fv == 0.0 or 1e-4 < abs(_fv) < 500):
                                _plausible += 1
                            if _div is None:
                                _rs = unpack('<h', orig_file_bytes[_o:_o + 2])[0]
                                if abs(_rs) > 8191:
                                    _compact_ok = False
                        _plausible_f32 = (_plausible / orig_vc_src) > 0.90
                    else:
                        _plausible_f32 = False
                    _enc = _resolve_uv_encoding(_div, _plausible_f32, _compact_ok)
                    _uv_field_offs.append(_cur)
                    _is_f32 = (_enc == 'float32')
                    _uv_is_float32.append(_is_f32)
                    if _is_f32:
                        _uv_wide.append(False); _uv_compact.append(False)
                        _uv_u_divisor.append(1.0); _uv_v_divisor.append(1.0)
                        _cur += 8
                    elif _enc == 'wide':
                        _uv_wide.append(True); _uv_compact.append(False)
                        _uv_u_divisor.append(4096.0); _uv_v_divisor.append(4096.0)
                        _cur += 4
                    else:
                        _uv_wide.append(False)
                        _uv_u_divisor.append(1.0); _uv_v_divisor.append(1.0)
                        _uv_compact.append(_enc == 'compact')
                        _cur += 4
                _total_uv_bytes = _cur - (_color_prefix + _normal_block)
                uv_off_in_stride = _color_prefix + _normal_block
                written_per_vert = _color_prefix + _normal_block + _total_uv_bytes
                trailing_per_vert = ns - written_per_vert
                for ni in range(orig_vc_src):
                    off = abs_vob_src + ni * ns
                    normal_off = off + _color_prefix
                    tangent_off = normal_off + 4
                    uv_off = tangent_off + 4
                    orig_nw.append(unpack('<b', orig_file_bytes[normal_off + 3:normal_off + 4])[0])
                    orig_tangents.append(orig_file_bytes[tangent_off:tangent_off + 4])
                    if color_count > 0:
                        orig_colors.append(orig_file_bytes[off:off + 4 * color_count])
                    if mesh.uv_count > 0:
                        orig_uvs.append(orig_file_bytes[uv_off:uv_off + _total_uv_bytes])
                    if trailing_per_vert > 0:
                        trail_off = off + written_per_vert
                        orig_trailing.append(orig_file_bytes[trail_off:trail_off + trailing_per_vert])

                if not _rows_ok:
                    orig_colors, orig_uvs, orig_trailing = [], [], []
                # Build per-vertex source index using mmb_vertex_order attribute if present
                orig_idx_attr = data.attributes.get("mmb_vertex_order")
                if orig_idx_attr is not None:
                    orig_idx_for_vi = {vi: orig_idx_attr.data[vi].value
                                       for vi in range(len(data.vertices))}
                else:
                    orig_idx_for_vi = None

                # Build position -> source index map as fallback for meshes
                orig_pos_to_ni = {}
                if orig_idx_for_vi is None:
                    for ni in range(orig_vc_src):
                        pos_key = orig_file_bytes[abs_voa_src + ni*vs : abs_voa_src + ni*vs + 6]
                        if pos_key not in orig_pos_to_ni:
                            orig_pos_to_ni[pos_key] = ni

                for vi, v in enumerate(data.vertices):
                    normal  = NTB[v.index][0]
                    tangent = NTB[v.index][1]
                    flip    = NTB[v.index][2]

                    # Determine source vertex index for nw/tangent lookup
                    if orig_idx_for_vi is not None:
                        # Use stored original index directly (survives separate/join)
                        orig_vi = orig_idx_for_vi.get(vi, vi)
                        src_vi = min(orig_vi, orig_vc_src - 1)
                    else:
                        # Fallback
                        src_vi = min(vi, orig_vc_src - 1)

                    read_orig_nw = vert_count_unchanged

                    # Layout: color(4*color_count) | normal(4) | tangent(4) | UV(4*uv_count)

                    # Write vertex color: preserve original bytes unless Export Vertex Colors is on.
                    if color_count > 0:
                        if SWOMT.export_vertex_colors or not _rows_ok:
                            for ci in range(color_count):
                                layer = bm.verts.layers.float_color.get(f"Color_{ci}")
                                if layer is not None:
                                    vertex_color = bm.verts[v.index][layer]
                                    for c in vertex_color:
                                        f.write(bp.uint8_norm(c))
                                elif orig_colors and src_vi < len(orig_colors):
                                    # Preserve original bytes verbatim
                                    f.write(orig_colors[src_vi][ci * 4:ci * 4 + 4])
                                else:
                                    f.write(b'\x00' * 4)
                        elif orig_colors and src_vi < len(orig_colors):
                            # Preserve original bytes verbatim
                            f.write(orig_colors[src_vi])
                        else:
                            # No source - write zeros
                            f.write(b'\x00' * (4 * color_count))

                    # Write normal as int8 (scale to [-127,127], flip x)
                    def clamp_i8(val):
                        return max(-127, min(127, int(round(val * 127))))
                    f.write(bp.int8(clamp_i8(normal[0] * -1)))
                    f.write(bp.int8(clamp_i8(normal[1])))
                    f.write(bp.int8(clamp_i8(normal[2])))
                    nw_val = orig_nw[src_vi] if read_orig_nw else -1
                    f.write(bp.int8(nw_val))

                    # Write tangent: the original's bytes only while the mesh still has the
                    # original's vertices; new or re-cut geometry gets the tangent Blender computed
                    # (it used to get the old model's tangents by vertex number - noise the game
                    # shaded normal maps with)
                    if orig_tangents and vert_count_unchanged:
                        f.write(orig_tangents[src_vi])
                    else:
                        # The tangent is four int8 like the normal: x, y, z (x mirrored) and the
                        # handedness as +127 / -127. (Checked on the game's files, mmb_scan Dec 2026:
                        # this slot holds unit int8 vectors along dP/du whose 4th byte is +-127.
                        # Up to v0.1.76 a 10:10:10:2 packing was written here, which the game read
                        # as a meaningless tangent on any mesh whose vertex count had changed.)
                        f.write(bp.int8(clamp_i8(tangent[0] * -1)))
                        f.write(bp.int8(clamp_i8(tangent[1])))
                        f.write(bp.int8(clamp_i8(tangent[2])))
                        f.write(bp.int8(127 if flip >= 0 else -127))

                    # Write UVs
                    if mesh.uv_count > 0:
                        if export_uvs:
                            for ui in range(mesh.uv_count):
                                u, v_uv = all_uvs[ui][v.index]
                                if _uv_is_float32[ui]:
                                    f.write(bp.float(u))
                                    f.write(bp.float(v_uv))
                                elif _uv_wide[ui]:
                                    # signed int16 = round(u * 4096), no folding/clamping
                                    # to [0,1] since wide encoding represents the full
                                    # tiled value directly.
                                    _u_raw = max(-32767, min(32767, int(round(u * _uv_u_divisor[ui]))))
                                    _v_raw = max(-32767, min(32767, int(round(v_uv * _uv_v_divisor[ui]))))
                                    f.write(pack('<h', _u_raw))
                                    f.write(pack('<h', _v_raw))
                                elif _uv_compact[ui]:
                                    f.write(bp.uv_unorm_u(max(0.0, min(1.0, u))))
                                    f.write(bp.uv_unorm_v(max(0.0, min(1.0, v_uv))))
                                else:
                                    f.write(bp.int16_norm(max(-1.0, min(1.0, u))))
                                    f.write(bp.int16_norm(max(-1.0, min(1.0, v_uv))))
                        elif orig_uvs and src_vi < len(orig_uvs):
                            f.write(orig_uvs[src_vi])
                        else:
                            f.write(b'\x00' * _total_uv_bytes)

                    # Preserve any trailing bytes
                    if orig_trailing and src_vi < len(orig_trailing):
                        f.write(orig_trailing[src_vi])
                    elif trailing_per_vert > 0:
                        f.write(b'\x00' * trailing_per_vert)

            else:
                # float format (normal_type == 1 or 2).
                # normal_type 1: color(4*cc) | normal(12f) | tangent(12f) | sign(4f) | UV(4*uv)
                SWOMT = bpy.context.scene.SWOMT
                vert_count_unchanged = len(data.vertices) == lod.vertex_count and _rows_ok
                with open(SWOMT.AssetPath, 'rb') as orig_src:
                    orig_file_bytes = orig_src.read()
                # Higher-LOD data sizes must come from the ORIGINAL file too:
                # in-memory sizes already reflect earlier passes of a multi-LOD
                # export, which would corrupt the preservation read offsets.
                higher_size = sum(
                    unpack('<I', orig_file_bytes[
                        mesh.lods[li].start_offset + mesh.lods[li].lod_field_offset + 28:
                        mesh.lods[li].start_offset + mesh.lods[li].lod_field_offset + 32])[0]
                    for li in range(pres_li + 1, len(mesh.lods))
                )
                orig_do  = unpack('<I', orig_file_bytes[pres_lod.data_offset_file_pos:pres_lod.data_offset_file_pos+4])[0]
                orig_vob = unpack('<I', orig_file_bytes[pres_lod.start_offset+pres_lod.lod_field_offset+16:pres_lod.start_offset+pres_lod.lod_field_offset+20])[0]
                abs_vob_src = orig_do + (orig_vob - higher_size)
                orig_vc_src = unpack('<I', orig_file_bytes[pres_lod.start_offset:pres_lod.start_offset+4])[0]
                ns = mesh.normals_stride

                orig_colors = []
                orig_uvs    = []
                orig_trailing = []
                # color(4*cc) | normal(12) | tangent(12) | sign(4) | UV
                color_count = mesh.color_count if getattr(mesh, 'color_in_normals', True) else 0
                color_off_in_stride = 0
                uv_off_in_stride    = 4 * color_count + 12 + 12 + 4
                # Per-set encoding from the binary divisor table (this float-normal
                # path stores every UV set as a 4-byte int form).
                _uv_wide = []
                _uv_compact = []
                _uv_u_divisor = []
                _uv_v_divisor = []
                _exp_divs = getattr(mesh, 'uv_divisors', None)
                for _ui in range(mesh.uv_count):
                    _off0 = uv_off_in_stride + _ui * 4
                    _div = _exp_divs[_ui] if (_exp_divs is not None and _ui < len(_exp_divs)) else None
                    _compact_ok = True
                    if _div is None:
                        for _ni in range(orig_vc_src):
                            _off = abs_vob_src + _ni * ns + _off0
                            _rs = unpack('<h', orig_file_bytes[_off:_off + 2])[0]
                            if abs(_rs) > 8191:
                                _compact_ok = False
                                break
                    # 4-byte fixed stride here, so a float32 divisor cannot widen the
                    # layout; fall back to int16_norm in that (unseen) case.
                    _enc = _resolve_uv_encoding(_div, False, _compact_ok)
                    if _enc == 'wide':
                        _uv_wide.append(True); _uv_compact.append(False)
                        _uv_u_divisor.append(4096.0); _uv_v_divisor.append(4096.0)
                    else:
                        _uv_wide.append(False)
                        _uv_u_divisor.append(1.0); _uv_v_divisor.append(1.0)
                        _uv_compact.append(_enc == 'compact')
                written_per_vert = uv_off_in_stride + 4 * mesh.uv_count
                trailing_per_vert = ns - written_per_vert
                for ni in range(orig_vc_src):
                    off = abs_vob_src + ni * ns
                    if color_count > 0:
                        orig_colors.append(orig_file_bytes[off + color_off_in_stride:off + color_off_in_stride + 4 * color_count])
                    if mesh.uv_count > 0:
                        orig_uvs.append(orig_file_bytes[off + uv_off_in_stride:off + uv_off_in_stride + 4 * mesh.uv_count])
                    if trailing_per_vert > 0:
                        trail_off = off + written_per_vert
                        orig_trailing.append(orig_file_bytes[trail_off:trail_off + trailing_per_vert])

                if not _rows_ok:
                    orig_colors, orig_uvs, orig_trailing = [], [], []
                orig_idx_attr = data.attributes.get("mmb_vertex_order")
                orig_idx_for_vi = ({vi: orig_idx_attr.data[vi].value for vi in range(len(data.vertices))}
                                   if orig_idx_attr is not None else None)

                for vi, v in enumerate(data.vertices):
                    normal  = NTB[v.index][0]
                    tangent = NTB[v.index][1]
                    v_flip  = NTB[v.index][2]
                    src_vi  = min(orig_idx_for_vi.get(vi, vi) if orig_idx_for_vi else vi, orig_vc_src - 1)

                    # Colors first
                    if color_count > 0:
                        if SWOMT.export_vertex_colors or not _rows_ok:
                            for ci in range(color_count):
                                layer = bm.verts.layers.float_color.get(f"Color_{ci}")
                                if layer is not None:
                                    vertex_color = bm.verts[v.index][layer]
                                    for c in vertex_color:
                                        f.write(bp.uint8_norm(c))
                                elif orig_colors and src_vi < len(orig_colors):
                                    f.write(orig_colors[src_vi][ci * 4:ci * 4 + 4])
                                else:
                                    f.write(b'\x00' * 4)
                        elif orig_colors and src_vi < len(orig_colors):
                            f.write(orig_colors[src_vi])
                        else:
                            f.write(b'\x00' * (4 * color_count))

                    f.write(bp.float(normal[0] * -1))
                    f.write(bp.float(normal[1]))
                    f.write(bp.float(normal[2]))
                    f.write(bp.float(tangent[0] * -1))
                    f.write(bp.float(tangent[1]))
                    f.write(bp.float(tangent[2]))
                    f.write(bp.float(v_flip))

                    # UVs
                    if mesh.uv_count > 0:
                        if export_uvs:
                            for ui in range(mesh.uv_count):
                                u, v_uv = all_uvs[ui][v.index]
                                if _uv_wide[ui]:
                                    _u_raw = max(-32767, min(32767, int(round(u * _uv_u_divisor[ui]))))
                                    _v_raw = max(-32767, min(32767, int(round(v_uv * _uv_v_divisor[ui]))))
                                    f.write(pack('<h', _u_raw))
                                    f.write(pack('<h', _v_raw))
                                elif _uv_compact[ui]:
                                    f.write(bp.uv_unorm_u(max(0.0, min(1.0, u))))
                                    f.write(bp.uv_unorm_v(max(0.0, min(1.0, v_uv))))
                                else:
                                    f.write(bp.int16_norm(max(-1.0, min(1.0, u))))
                                    f.write(bp.int16_norm(max(-1.0, min(1.0, v_uv))))
                        elif orig_uvs and src_vi < len(orig_uvs):
                            f.write(orig_uvs[src_vi])
                        else:
                            f.write(b'\x00' * (4 * mesh.uv_count))

                    # Preserve any trailing bytes
                    if orig_trailing and src_vi < len(orig_trailing):
                        f.write(orig_trailing[src_vi])
                    elif trailing_per_vert > 0:
                        f.write(b'\x00' * trailing_per_vert)

            bm.free()


    @staticmethod
    def write_triangles(file, mesh:SkeletalMeshAsset.Mesh, lod_index=0, force_uint32=False):
        f = file
        obj = BME.find_object_by_name(_lod_obj_name(mesh, lod_index))
        if obj:
            data = obj.data
            use_uint32 = force_uint32 or len(data.vertices) > 65535
            bm = bmesh.new()
            bm.from_mesh(data)
            bm.verts.ensure_lookup_table()
            bm.faces.ensure_lookup_table()
            for p in data.polygons:
                if use_uint32:
                    f.write(bp.uint32(p.vertices[0]))
                    f.write(bp.uint32(p.vertices[2]))
                    f.write(bp.uint32(p.vertices[1]))
                else:
                    f.write(bp.uint16(p.vertices[0]))
                    f.write(bp.uint16(p.vertices[2]))
                    f.write(bp.uint16(p.vertices[1]))
            bm.free()


asset : SkeletalMeshAsset = None
BMI = BlenderMeshImporter
BME = BlenderMeshExporter

# A mesh the model holds with no geometry (removed: every vertex at the origin) is imported as an
# object with no vertices (see scene_sync.empty_if_zeroed), by every import path.
_import_mesh_as_stored = BlenderMeshImporter.import_mesh


_IMPORTED_WEIGHTS = {}      # (object name -> its weights as the import wrote them: see _imported_weights)


def _imported_weights(obj):
    """[(vertex, group, weight rounded to 5 places)] for the weights above 0, as reading every
    vertex's groups back gives them (scene_sync.fingerprint) - from what the import wrote, once a
    spread of vertices read back from Blender agrees with it; else None (read them all back)."""
    per_vertex = _IMPORTED_WEIGHTS.pop(obj.name_full, None)
    me = obj.data
    if per_vertex is None or len(per_vertex) != len(me.vertices):
        return None
    n = len(per_vertex)
    for vi in sorted(set(range(0, n, max(1, n // 2000))) | {n - 1} if n else set()):
        got = [(g.group, round(g.weight, 5)) for g in me.vertices[vi].groups if g.weight > 0]
        want = [(gi, round(w, 5)) for gi, w in per_vertex[vi] if w > 0]
        if got != want:
            return None
    return [(vi, gi, round(w, 5)) for vi, row in enumerate(per_vertex) for gi, w in row if w > 0]


def _import_mesh(file, skeletal_mesh, mesh, lod_index=0):
    obj = _import_mesh_as_stored(file, skeletal_mesh=skeletal_mesh, mesh=mesh, lod_index=lod_index)
    try:
        from . import scene_sync as _ss
        _ss.empty_if_zeroed(obj, mesh)
        obj[_ss.MESH_KEY] = mesh.name
        w_list = _imported_weights(obj)
        # how many influences the source vertices use (the declaration may hold more lanes than the
        # game uses for this model): new and generated geometry keeps to it
        if mesh.mesh_bones and len(obj.vertex_groups):
            if w_list is not None:
                _cnt = {}
                for vi, _g, _w in w_list:
                    _cnt[vi] = _cnt.get(vi, 0) + 1
                _most = max(_cnt.values(), default=0)
            else:
                _most = max((sum(1 for g in v.groups if g.weight > 0.0) for v in obj.data.vertices), default=0)
            if _most:
                obj["mmb_source_influence_limit"] = int(_most)
        _ss.mark_imported(obj, file.getvalue(), mesh.lods[lod_index], weights=w_list)
    except Exception as _e:
        print(f"[AFoPMT] {_e}")
    return obj


BlenderMeshImporter.import_mesh = staticmethod(_import_mesh)


_import_skeleton_as_stored = BlenderMeshImporter.import_skeleton


def _import_skeleton(skeletal_mesh):
    arm = _import_skeleton_as_stored(skeletal_mesh)
    try:
        from . import scene_sync as _ss
        _ss.record_bones(arm)                  # (what each bone was when read: see scene_sync.sync_skeleton)
    except Exception as _e:
        print(f"[AFoPMT] {_e}")
    return arm


BlenderMeshImporter.import_skeleton = staticmethod(_import_skeleton)

_MOD_SUFFIX_RE = re.compile(r'^(.*?)(_MOD\d*)$')

def _strip_mod_suffix(stem):
    """'head_MOD' -> 'head', 'head_MOD1' -> 'head', 'head' -> 'head' (no change)."""
    m = _MOD_SUFFIX_RE.match(stem)
    return m.group(1) if m else stem

_asset_source = None        # (the file the loaded model was read from, normalised; None: no model)
_load_error = None          # ((normalised path, message) of the last model that failed to load)


def _norm(path):
    return os.path.normcase(os.path.abspath(path)) if path else ""


def _read_model(path, name=None):
    """Parse a model fully into new state (nothing global changes here). Raises on any failure."""
    with open(path, 'rb') as file:
        sk_mesh = SkeletalMeshAsset()
        sk_mesh.parse(file)
    sk_mesh.name = name or Path(_real_of_bak(path)).stem   # (x.mmb.bak is the model x)
    _check_sizes(sk_mesh, path)
    _check_vert_pos_mmb(sk_mesh, path)
    return sk_mesh


def _check_sizes(sk_mesh, path):
    """Before anything is decoded: every LOD's counts and data must fit in the file. A damaged
    header (a count of billions) stops here, with the model, mesh and field named, instead of
    asking for gigabytes of memory while the mesh is read."""
    have = os.path.getsize(path)
    who = os.path.basename(path)
    for m in sk_mesh.meshes:
        for l in m.lods:
            where = f"{who}: mesh {m.index} ({m.name}) LOD {l.index}"
            if l.data_offset + l.data_size > have and l.data_size:
                raise ValueError(f"{where}: its data ({l.data_size:,} bytes at {l.data_offset:,}) runs past "
                                 f"the end of the file ({have:,} bytes) - a damaged or cut-short model")
            if l.vertex_count * max(1, m.vertex_stride) > have:
                raise ValueError(f"{where}: {l.vertex_count:,} vertices of {m.vertex_stride} bytes can't be in a "
                                 f"file of {have:,} bytes - a damaged model")
            if l.index_count * 2 > have:
                raise ValueError(f"{where}: {l.index_count:,} indices can't be in a file of {have:,} bytes - a damaged model")


def _commit_model(sk_mesh, path):
    """The model and the file it came from become current together."""
    global asset, _asset_source, _load_error
    asset, _asset_source, _load_error = sk_mesh, _norm(path), None


def _scene_path(scene):
    try:
        return scene.SWOMT.AssetPath or ""
    except Exception:                          # noqa: BLE001
        return ""


def ensure_asset(context):
    """Make the loaded model the one the given scene names (after a scene switch, undo or reload).
    -> None, or why it can't be (the model is then cleared, so nothing works on the wrong one)."""
    global asset, _asset_source, _load_error
    path = _scene_path(context.scene)
    if not path:                               # (this scene names no model: one loaded for another scene isn't its)
        asset, _asset_source = None, None
        return None
    if asset is not None and _asset_source == _norm(path):
        return None
    if not os.path.isfile(path):
        asset, _asset_source = None, None
        return "this scene's model %s isn't there any more" % os.path.basename(path)
    try:
        _commit_model(_read_model(path), path)
        return None
    except Exception as e:                     # noqa: BLE001
        asset, _asset_source, _load_error = None, None, (_norm(path), str(e))
        return "this scene's model %s can't be read: %s" % (os.path.basename(path), e)


@bpy.app.handlers.persistent
def _on_load_post(filepath, *args, **kwargs):
    """After a .blend loads: the model of the scene that is open (not whichever scene comes first). An
    unreadable model leaves none loaded, with the reason printed."""
    global asset, _asset_source
    asset, _asset_source = None, None
    try:
        scene = bpy.context.scene
        path = _scene_path(scene) if scene is not None else ""
        if path and os.path.isfile(path):
            full_stem = Path(_real_of_bak(path)).stem     # (x.mmb.bak is the model x)
            bare_stem = _strip_mod_suffix(full_stem)
            # (AssetPath may be an exported '_MOD'; the armature in the .blend kept the bare name)
            name = bare_stem if bare_stem != full_stem and bpy.data.objects.get(bare_stem) is not None else full_stem
            try:
                _commit_model(_read_model(path, name), path)
                print(f"[AFoPMT] Loaded '{asset.name}' from '{path}'")
            except Exception as e:             # noqa: BLE001
                global _load_error
                _load_error = (_norm(path), str(e))
                print(f"[AFoPMT] Failed to load '{path}': {e}")
    except Exception as e:
        print(f"[AFoPMT] _on_load_post error: {e}")
    try:
        graph_ui.refresh(bpy.context)
    except Exception as e:
        print(f"[AFoPMT] graph objects: {e}")

def _resolve_asset_name(new_path, old_asset):
    """
    Name a newly-parsed asset for `new_path`.

    If the new filename is just the loaded asset's name plus a '_MOD' suffix, and the armature
    for that asset still exists - keep the loaded asset's name so it still matches the exisitng armature.

    Otherwise, derive the name from the path.
    """
    new_stem = Path(_real_of_bak(new_path)).stem
    if (old_asset is not None and old_asset.name
            and _strip_mod_suffix(new_stem) == old_asset.name
            and bpy.data.objects.get(old_asset.name) is not None):
        return old_asset.name
    return new_stem


def _auto_load_mmb(self, context):
    path = self.AssetPath
    if not path or not os.path.isfile(path):
        return
    global _load_error
    try:
        sk_mesh = _read_model(path, _resolve_asset_name(path, asset))
    except Exception as e:                     # (the model loaded before stays, with its own path)
        _load_error = (_norm(path), str(e))
        print(f"MMB auto-load failed: {e}")
        return
    _commit_model(sk_mesh, path)
    try:
        graph_ui.on_asset_loaded(context); _extras_loaded(context)
    except Exception as e:
        print(f"[AFoPMT] graph objects: {e}")

def _vert_count_changed():
    """Return True if any imported LOD Blender object has a different vert count than the MMB."""
    if asset is None:
        return False
    for m in asset.meshes:
        for li, lod in enumerate(m.lods):
            if lod.vertex_count == 0:
                continue
            obj_name = lod.blender_obj_name or f"{m.name}_LOD{li}"
            obj = bpy.data.objects.get(obj_name)
            if obj is not None and len(obj.data.vertices) != 0 and len(obj.data.vertices) != lod.vertex_count:
                return True
    return False

def _check_vert_pos_mmb(sk_mesh, path: str):
    """
    Read LOD0 vertex positions for each mesh directly from the MMB file. (We assume that LODs 1-3 are zeroed)
    If all positions for LOD0 are zero, zeroed_out_in_mmb = True
    """
    try:
        merged = get_merged_mmb(path)
    except Exception as e:
        print(f"[AFoPMT] _check_vert_pos_mmb: could not open '{path}': {e}")
        return

    for mesh in sk_mesh.meshes:
        if not mesh.lods:
            continue
        lod = mesh.lods[0]
        if lod.vertex_count == 0:
            continue
        # a mesh with vertices and no faces in any LOD was removed (how the upstream tool removes one)
        _pop = [l for l in mesh.lods if l.vertex_count > 0]
        if _pop and all(l.index_count == 0 for l in _pop):
            mesh.zeroed_out_in_mmb = True
            continue
        try:
            raw = mesh.extract_mesh_file(merged)
            positions = lod.get_vertex_positions(raw)
            is_zeroed = all(
                abs(x) < 1e-6 and abs(y) < 1e-6 and abs(z) < 1e-6
                for x, y, z in positions
            )
        except Exception as e:
            print(f"[AFoPMT] _check_vert_pos_mmb: error reading '{mesh.name}': {e}")
            continue

        mesh.zeroed_out_in_mmb = is_zeroed

def _on_compute_normals_on_export_update(self, context):
    """Auto-enable export_normals when compute_normals_on_export is checked."""
    if self.compute_normals_on_export:
        self.export_normals = True

def _on_export_normals_update(self, context):
    """Auto-uncheck compute_normals_on_export, export_vertex_colors and export_uvs when export_normals is unchecked."""
    if not self.export_normals:
        if self.compute_normals_on_export:
            self.compute_normals_on_export = False
        if self.export_vertex_colors:
            self.export_vertex_colors = False
        if self.export_uvs:
            self.export_uvs = False

def _on_export_vertex_colors_update(self, context):
    """Auto-enable export_normals when export_vertex_colors is checked."""
    if self.export_vertex_colors:
        self.export_normals = True

def _on_export_uvs_update(self, context):
    """Auto-enable export_normals when export_uvs is checked."""
    if self.export_uvs:
        self.export_normals = True

def _get_export_normals(self):
    if _vert_count_changed():
        return True
    return self.get("export_normals", True)

def _set_export_normals(self, value):
    if _vert_count_changed():
        return
    old = self.get("export_normals", True)
    self["export_normals"] = value
    if old != value:
        _on_export_normals_update(self, None)

def _get_export_weights(self):
    if _vert_count_changed():
        return True
    return self.get("export_weights", True)

def _set_export_weights(self, value):
    if not _vert_count_changed():
        self["export_weights"] = value

def _get_export_uvs(self):
    if _vert_count_changed():
        return True
    return self.get("export_uvs", True)

def _set_export_uvs(self, value):
    if _vert_count_changed():
        return
    old = self.get("export_uvs", True)
    self["export_uvs"] = value
    if old != value:
        _on_export_uvs_update(self, None)

class SWOMTSettings(bpy.types.PropertyGroup):
    AssetPath: bpy.props.StringProperty(name="Asset Path", update=_auto_load_mmb)
    export_unchanged: bpy.props.BoolProperty(
        name="Write unchanged meshes too",
        default=False,
        description="An export leaves alone every mesh whose object is exactly what the model file holds (it stays byte for byte as it is in the file). On: those are written again from the scene as well",
    )
    scene_follows_export: bpy.props.BoolProperty(
        name="Scene shows the export", default=True,
        description="After an export, replace the exported objects with what the model now holds (read back "
                    "from the file), so the scene matches the .mmb and its graph objects. The objects as they "
                    "were are kept, hidden, in a '(before export)' collection")
    # (no longer a choice: every export replaces the file and keeps a .bak of what it replaced)
    overwrite_existing: bpy.props.BoolProperty(
        name="Overwrite existing file", options={'HIDDEN'},
        get=lambda self: True, set=lambda self, value: None,
    )
    texture_brightness: bpy.props.FloatProperty(
        name="Converted texture brightness", default=1.0, min=0.1, max=2.0, soft_min=0.4, soft_max=1.2, precision=2,
        description="Colour textures the tool converts for the game (PNG, JPG... to .dds or a game .png) are "
                    "written this much brighter or darker, measured in light. 1 = as the image is. The game "
                    "lights a pure white texture very brightly; 0.8 or so brings a drawing on white down. "
                    "Your own image files are never changed, and .dds files you made yourself are used as they are")
    textures_to_dds: bpy.props.BoolProperty(
        name="Convert PNG / JPG textures to .dds",
        description="Textures in your materials that aren't .dds (PNG, JPG, TGA...) are written as .dds files "
                    "and the graph object points at those. Off: PNGs stay PNGs (colour ones through a copy in "
                    "a game_png folder, converted so the game doesn't show them pale); other formats are still "
                    "written as .dds",
        default=True)
    force_cloth_recook: bpy.props.BoolProperty(
        name="Force cloth recook", default=False,
        description="Make a small change that alters no geometry in every cloth piece of the .mcloth, so "
                    "the game throws away its cached cloth mapping and builds it again")
    sec_graph: bpy.props.BoolProperty(name="Graph objects", default=False)
    sec_anim: bpy.props.BoolProperty(name="Animations", default=False,
                                     update=lambda self, context: _anim_section_opened(self, context))
    sec_materials: bpy.props.BoolProperty(name="Materials", default=False)
    export_more_open: bpy.props.BoolProperty(name="More options", default=False,
                                             description="The export's other options")
    keep_original_names: bpy.props.BoolProperty(
        name="Write new files as _MOD", default=True,
        description="On (the default): every file the export would replace (the model, its graph objects, cloth, "
                    "reflex...) is written as <name>_MOD next to it, the original keeps its name and nothing is made "
                    "into a .bak. Off: the export's files take the original names and each original is kept once as "
                    "<name>.bak. What the files hold is the same either way: names inside graph objects are not "
                    "changed")
    export_version: bpy.props.EnumProperty(
        name="Write as", items=lambda self, context: _export_version_items(),
        description="The .mmb version the model is written in. The game reads every version from v11 to "
                    "v17; the latest is the default for every export, whatever version the model was")
    sec_tools: bpy.props.BoolProperty(name="Tools", default=False)
    sec_physics: bpy.props.BoolProperty(name="Dangle physics", default=False)
    sec_config: bpy.props.BoolProperty(name="Game config", default=False)
    sec_game: bpy.props.BoolProperty(name="Game files", default=False)
    pose_as_rest: bpy.props.BoolProperty(
        name="Export pose as rest pose", default=False,
        description="Write the armature's current pose into the exported model as its new rest pose")
    mesh_expanded: bpy.props.BoolVectorProperty(size=32, default=tuple([False]*32))
    bone_slots_expanded: bpy.props.BoolVectorProperty(size=32, default=tuple([False]*32))
    compute_normals_on_export: bpy.props.BoolProperty(
        name="Compute Normals on Export",
        default=False,
        description="Recompute normals on export.",
        update=_on_compute_normals_on_export_update,
    )
    export_normals: bpy.props.BoolProperty(
        name="Export Normals",
        description="Write normals into the exported file. When unchecked, the original normals from the .mmb are preserved. Automatically forced on when vert count has changed.",
        get=_get_export_normals,
        set=_set_export_normals,
    )
    export_weights: bpy.props.BoolProperty(
        name="Export Weights",
        description="Write bone weights into the exported file. When unchecked, the original weights from the .mmb are preserved. Automatically forced on when vert count has changed.",
        get=_get_export_weights,
        set=_set_export_weights,
    )
    export_vertex_colors: bpy.props.BoolProperty(
        name="Export Vertex Colors",
        default=False,
        description="Write vertex colors from Blender into the exported file. When unchecked, the original vertex colors from the .mmb are preserved.",
        update=_on_export_vertex_colors_update,
    )
    cloth_donor_radius: bpy.props.FloatProperty(
        name="Cloth Donor Radius",
        default=0.05,
        min=0.001,
        soft_max=0.5,
        precision=3,
        subtype='DISTANCE',
        description="Verts added to a '_CLOTH_RENDER' mesh inherit cloth behavior from the nearest original vertex within this distance.",
    )
    export_uvs: bpy.props.BoolProperty(
        name="Export UVs",
        description="Write UV coordinates from Blender into the exported file. When unchecked, the original UVs from the .mmb are preserved. Automatically forced on when vert count has changed.",
        get=_get_export_uvs,
        set=_set_export_uvs,
    )
    export_options_expanded: bpy.props.BoolProperty(
        name="Export Options",
        default=True,
    )
    force_lod0_mmb_override: bpy.props.StringProperty(
        name="MMB Filename",
        description="Original .mmb filename to look up in mmb_lod_presets.json",
        default="",
    )
    force_lod0_output_path: bpy.props.StringProperty(
        name="Force LOD0 Output Path",
        default="",
    )
    force_lod0_cfg_path: bpy.props.StringProperty(
        name="LOD Presets CFG",
        description="Path to an existing lod_presets.cfg to update. Leave empty to generate a new one alongside the asset.",
        default="",
        subtype="FILE_PATH",
    )

def _force_lod0_generate_cfg(mmb_name: str, asset_dir: str, cfg_override: str = "", operator=None) -> str:
    """
    Look up mmb_name in mmb_lod_presets.json, find its preset names,
    then write a modified lod_presets.cfg into asset_dir (or update cfg_override)
    with those presets having manualLodPixelSteps = {1, 1, 1}.
    Returns a status message string.
    """
    import re as _re
    plugin_dir = os.path.dirname(os.path.abspath(__file__))
    json_path = os.path.join(plugin_dir, "mmb_lod_presets.json")
    cfg_path = cfg_override if cfg_override else os.path.join(plugin_dir, "lod_presets.cfg")
    out_path = cfg_override if cfg_override else os.path.join(asset_dir, "lod_presets.cfg")

    if not os.path.isfile(json_path):
        return "mmb_lod_presets.json not found in plugin folder."
    if not os.path.isfile(cfg_path):
        return "lod_presets.cfg not found in plugin folder."

    with open(json_path, 'r', encoding='utf-8') as f:
        db = json.load(f)

    # Match any JSON entry whose mmb name is contained within the asset filename.
    mmb_stem = os.path.splitext(mmb_name.strip())[0].lower()
    matches = [e for e in db if os.path.splitext(e['mmb'])[0].lower() in mmb_stem]
    if not matches:
        return f"'{mmb_name}' not found in mmb_lod_presets.json."
    if len(matches) > 1:
        return f"Multiple entries matched '{mmb_name}' - please specify the exact filename."

    target_presets = set(p.strip().lower() for p in matches[0].get('lod_presets', []))
    if not target_presets:
        return f"No LOD presets listed for '{mmb_name}'."

    with open(cfg_path, 'r', encoding='utf-8') as f:
        cfg_text = f.read()

    def replace_steps(block: str) -> str:
        """Replace manualLodPixelSteps values with 1, 1, 1 in a preset block."""
        return _re.sub(
            r'(manualLodPixelSteps\s*=\s*\{)[^}]*(\})',
            r'\g<1>\n\t\t\t1,\n\t\t\t1,\n\t\t\t1,\n\t\t\2',
            block,
        )

    # Match each preset block - one level of nesting for manualLodPixelSteps {}
    block_pattern = _re.compile(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', _re.DOTALL)

    patched = 0
    def patch_block(m):
        nonlocal patched
        block = m.group(0)
        name_match = _re.search(r'name\s*=\s*"([^"]*)"', block)
        if name_match and name_match.group(1).strip().lower() in target_presets:
            patched += 1
            return replace_steps(block)
        return block

    new_cfg = block_pattern.sub(patch_block, cfg_text)

    with open(out_path, 'w', encoding='utf-8') as f:
        f.write(new_cfg)

    return f"Patched {patched} preset(s) for '{mmb_name}' -> lod_presets.cfg updated."

class ForceLOD0(bpy.types.Operator):
    """Generate a lod_presets.cfg that forces LOD0 for this mesh's presets"""
    bl_idname  = 'object.force_lod0'
    bl_label   = 'Force LOD0'
    bl_options = {'REGISTER'}

    needs_override: bpy.props.BoolProperty(default=False, options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return asset is not None

    def invoke(self, context, event):
        SWOMT = context.scene.SWOMT
        mmb_name = os.path.basename(SWOMT.AssetPath) if SWOMT.AssetPath else ''
        plugin_dir = os.path.dirname(os.path.abspath(__file__))
        json_path  = os.path.join(plugin_dir, "mmb_lod_presets.json")
        found = False
        if mmb_name and os.path.isfile(json_path):
            with open(json_path, 'r', encoding='utf-8') as f:
                db = json.load(f)
            mmb_stem = os.path.splitext(mmb_name)[0].lower()
            matches = [e for e in db if os.path.splitext(e['mmb'])[0].lower() in mmb_stem]
            found = len(matches) == 1

        if found:
            self.needs_override = False
            return self.execute(context)
        else:
            self.needs_override = True
            SWOMT.force_lod0_mmb_override = mmb_name # fill with current mmb filename
            return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        layout = self.layout
        SWOMT = context.scene.SWOMT
        mmb_name = os.path.basename(SWOMT.AssetPath) if SWOMT.AssetPath else ''
        if mmb_name:
            layout.label(text=f"'{mmb_name}' was not found in mmb_lod_presets.json.")
        else:
            layout.label(text="No .mmb file loaded.")
        layout.label(text="Enter the original .mmb filename to look up:")
        layout.prop(SWOMT, "force_lod0_mmb_override", text="")

    def execute(self, context):
        SWOMT = context.scene.SWOMT
        if self.needs_override:
            mmb_name = SWOMT.force_lod0_mmb_override.strip()
        else:
            mmb_name = os.path.basename(SWOMT.AssetPath) if SWOMT.AssetPath else ''

        if not mmb_name:
            self.report({'ERROR'}, "No .mmb filename provided.")
            return {'CANCELLED'}

        asset_dir = os.path.dirname(SWOMT.AssetPath) if SWOMT.AssetPath else ''
        if not asset_dir:
            self.report({'ERROR'}, "No asset path loaded.")
            return {'CANCELLED'}

        cfg_override = SWOMT.force_lod0_cfg_path.strip()
        msg = _force_lod0_generate_cfg(mmb_name, asset_dir, cfg_override=cfg_override, operator=self)
        if msg.startswith("Patched"):
            SWOMT.force_lod0_output_path = cfg_override if cfg_override else os.path.join(asset_dir, "lod_presets.cfg")
            self.report({'INFO'}, msg)
        else:
            SWOMT.force_lod0_output_path = ""
            self.report({'ERROR'}, msg)
            return {'CANCELLED'}
        return {'FINISHED'}


# OPERATORS #

class BrowseLodPresetsCfg(bpy.types.Operator):
    """Select an existing lod_presets.cfg to update"""
    bl_idname = "object.browse_lod_presets_cfg"
    bl_label  = "Select lod_presets.cfg"

    filepath:    bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.cfg", options={'HIDDEN'})

    def invoke(self, context, event):
        current = context.scene.SWOMT.force_lod0_cfg_path
        if current:
            self.filepath = current
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        context.scene.SWOMT.force_lod0_cfg_path = self.filepath
        return {'FINISHED'}

class ClearLodPresetsCfg(bpy.types.Operator):
    """Clear the selected lod_presets.cfg"""
    bl_idname = "object.clear_lod_presets_cfg"
    bl_label  = "Clear lod_presets.cfg selection"

    def execute(self, context):
        context.scene.SWOMT.force_lod0_cfg_path = ""
        return {'FINISHED'}



def _max_weights_for_mesh(mesh):
    """Max bone influences per vertex that the mesh's vertex stride can store.
    Mirrors the per-stride weight layouts in get_bone_weights/write_vertices."""
    stride = mesh.vertex_stride
    pos_length = 12 if mesh.position_type == 1 else 8
    if stride == 12:
        return 1   # 4x uint8 index, weight 1.0 on first index
    if stride == 16:
        return 1 if mesh.position_type == 1 else 2  # float pos: single index; int16 pos: 2 weights
    if stride == 20:
        return 2 if mesh.position_type == 1 else 4
    if stride == 32:
        # Layout B (>256 bone slots) holds 6; layout A holds 8 (C holds 12 but 8 is a safe cap).
        return 6 if len(mesh.mesh_bones) > 256 else 8
    if stride in (36, 40):
        return 8
    if stride == 44:
        return 12
    return max(1, (stride - pos_length) // 2)  # packed uint8 weight+index pairs

def _limit_vertex_weights(obj, limit):
    """Keep the highest vertex-group weights per vertex, removing the lowest and
    normalizing the remaining. Returns the number of vertices that were trimmed."""
    trimmed = 0
    for v in obj.data.vertices:
        entries = [(g.group, g.weight) for g in v.groups]
        if len(entries) <= limit:
            continue
        entries.sort(key=lambda e: e[1], reverse=True)
        for gi, _w in entries[limit:]:
            obj.vertex_groups[gi].remove([v.index])
        keep = entries[:limit]
        total = sum(w for _gi, w in keep)
        if total > 0:
            for gi, w in keep:
                obj.vertex_groups[gi].add([v.index], w / total, 'REPLACE')
        trimmed += 1
    return trimmed


# --- .mcloth support ---
# Format documentation and the pure reader/writer live in mcloth.py.
# Below is only the Blender-side layer that collects vertex mappings from the
# scene and drives mcloth.rewrite() after an mmb export.

import logging
logger = logging.getLogger("afop_mesh_tool")
_lod_temps = []            # LOD objects an export made from LOD0, removed when it is over
_baseline_file = [None]    # copy of the model as it was before the export in progress (cloth models)


def _cloth_baseline(src_path):
    """Sets (a path) or clears (None) the pre-export copy of the model."""
    old = _baseline_file[0]
    _baseline_file[0] = None
    if old:
        try:
            os.remove(old)
        except OSError:
            pass
    if src_path and os.path.isfile(src_path):
        import tempfile
        fd, tmp = tempfile.mkstemp(suffix=".mmb", prefix="afop_before_")
        os.close(fd)
        shutil.copyfile(src_path, tmp)
        _baseline_file[0] = tmp


def _source_mmb_path(settings):
    """The model an export copies from (upstream keeps a separate source path; here it is the loaded one)."""
    return settings.AssetPath


def _read_vertex_format(buffer, offset, vertex_format):
    from . import decl_io
    return decl_io.read_format(buffer, offset, vertex_format)



class GenerateLODs(bpy.types.Operator):
    """Generate LOD meshes by decimating the imported LOD0 mesh"""
    bl_idname = 'object.generate_lods'
    bl_label = 'Generate LODs'
    bl_options = {'REGISTER', 'UNDO'}

    mesh_index: bpy.props.IntProperty(options={'HIDDEN'})
    ratio_lod1: bpy.props.FloatProperty(
        name="LOD1 Ratio", default=0.5, min=0.01, max=1.0,
        description="Decimate ratio for LOD1, relative to LOD0")
    ratio_lod2: bpy.props.FloatProperty(
        name="LOD2 Ratio", default=0.25, min=0.01, max=1.0,
        description="Decimate ratio for LOD2, relative to LOD0")
    ratio_lod3: bpy.props.FloatProperty(
        name="LOD3 Ratio", default=0.125, min=0.01, max=1.0,
        description="Decimate ratio for LOD3, relative to LOD0")
    replace_existing: bpy.props.BoolProperty(
        name="Replace Existing LOD Objects", default=True,
        description="Replace LOD 1-3 objects already in the scene")

    @classmethod
    def poll(cls, context):
        return asset is not None

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout
        mesh = asset.meshes[self.mesh_index]
        layout.label(text=f"Generate LODs for '{mesh.name}' from LOD0")
        layout.label(text=f"Max weights per vertex: {_max_weights_for_mesh(mesh)} (vertex stride {mesh.vertex_stride})")
        for li in range(1, min(len(mesh.lods), 4)):
            layout.prop(self, f"ratio_lod{li}")
        layout.prop(self, "replace_existing")

    def execute(self, context):
        if bpy.context.active_object and bpy.context.active_object.mode == 'EDIT':
            for window in bpy.context.window_manager.windows:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        with bpy.context.temp_override(window=window, area=area):
                            bpy.ops.object.mode_set(mode='OBJECT')
                        break

        mesh = asset.meshes[self.mesh_index]
        if len(mesh.lods) < 2:
            self.report({'ERROR'}, f"'{mesh.name}' has no LOD1+ entries in the MMB.")
            return {'CANCELLED'}

        lod0 = mesh.lods[0]
        lod0_obj = BME.find_object_by_name(lod0.blender_obj_name or f"{mesh.name}_LOD0")
        if lod0_obj is None or len(lod0_obj.data.vertices) == 0:
            self.report({'ERROR'}, f"Import '{mesh.name}' LOD0 first.")
            return {'CANCELLED'}

        # Place generated LODs in the same collection as LOD0
        if lod0_obj.users_collection:
            collection = lod0_obj.users_collection[0]
        else:
            collection = context.scene.collection

        max_w = _max_weights_for_mesh(mesh)
        ratios = {1: self.ratio_lod1, 2: self.ratio_lod2, 3: self.ratio_lod3}
        created, skipped = [], []

        for li in range(1, min(len(mesh.lods), 4)):
            lod = mesh.lods[li]
            target_name = f"{mesh.name}_LOD{li}"

            existing = bpy.data.objects.get(lod.blender_obj_name) if lod.blender_obj_name else None
            if existing is None:
                existing = bpy.data.objects.get(target_name)
            if existing is not None:
                if not self.replace_existing:
                    skipped.append(target_name)
                    continue
                old_data = existing.data
                bpy.data.objects.remove(existing, do_unlink=True)
                if old_data is not None and old_data.users == 0:
                    bpy.data.meshes.remove(old_data)

            # Duplicate LOD0: obj.copy() keeps the parent, matrix_parent_inverse,
            # modifiers (incl. Armature) and vertex groups.
            new_obj = lod0_obj.copy()
            collection.objects.link(new_obj)

            # Strip every other modifier so only the decimate modifier is baked.
            # (A visible armature modifier would bake the current pose, and hiding it via show_viewport
            # would instead make the depsgraph return the original un-modified mesh.)
            #
            # Strip BEFORE creating the decimate modifier - as removing collection items
            # invalidates modifier references.
            #
            # Armature modifiers are re-created after the bake.
            arm_mods = [(m.name, m.object) for m in new_obj.modifiers
                        if m.type == 'ARMATURE']
            for m in list(new_obj.modifiers):
                new_obj.modifiers.remove(m)

            dec = new_obj.modifiers.new(name="_gen_lod_decimate", type='DECIMATE')
            dec.decimate_type = 'COLLAPSE'
            dec.ratio = ratios[li]
            dec.use_collapse_triangulate = True
            try:
                dg = context.evaluated_depsgraph_get()
                eval_obj = new_obj.evaluated_get(dg)
                # preserve_all_data_layers keeps vertex groups, UVs, colors and the
                # mmb_vertex_order attribute through the decimate.
                new_data = bpy.data.meshes.new_from_object(
                    eval_obj, preserve_all_data_layers=True, depsgraph=dg)
            finally:
                dec = new_obj.modifiers.get("_gen_lod_decimate")
                if dec is not None:
                    new_obj.modifiers.remove(dec)
                for m_name, m_target in arm_mods:
                    am = new_obj.modifiers.new(name=m_name, type='ARMATURE')
                    am.object = m_target

            new_obj.data = new_data
            new_obj.name = target_name
            new_obj.data.name = target_name

            # Generated LODs carry LOD0 original indices in mmb_vertex_order;
            # consumers (e.g. the .mcloth rewriter) pick their source data by this.
            new_obj["mmb_lod_source"] = 0

            trimmed = _limit_vertex_weights(new_obj, max_w)
            lod.blender_obj_name = new_obj.name
            created.append((li, len(new_data.vertices), trimmed))

        if not created and skipped:
            self.report({'WARNING'},
                f"Failed to generate - objects already exist: {', '.join(skipped)}. "
                f"Enable 'Replace Existing LOD Objects' to overwrite them.")
            return {'CANCELLED'}

        parts = ', '.join(f"LOD{li} ({vc} verts, {tr} trimmed)" for li, vc, tr in created)
        msg = f"Generated {len(created)} LOD(s) for '{mesh.name}' [max {max_w} weights/vert]: {parts}"
        if skipped:
            msg += f" | Skipped existing: {', '.join(skipped)}"
        self.report({'INFO'}, msg)
        return {'FINISHED'}

def _lod_obj_name(mesh, lod_index):
    """The object a mesh LOD was imported as (Blender may have given it a suffix), else its usual name."""
    try:
        return mesh.lods[lod_index].blender_obj_name or f"{mesh.name}_LOD{lod_index}"
    except (IndexError, AttributeError):
        return f"{mesh.name}_LOD{lod_index}"


_HELD = " (removed meshes)"


def _held_collection(asset):
    """Where removed meshes' objects wait (not in any scene; kept by a fake user so nothing is lost)."""
    name = (asset.name or "model") + _HELD
    c = bpy.data.collections.get(name)
    if c is None:
        c = bpy.data.collections.new(name)
        c.use_fake_user = True
    return c


class RemoveMesh(bpy.types.Operator):
    """Take this mesh out of the model: its objects leave this scene (kept, not deleted - Revert puts them back) and the export writes the mesh as removed"""
    bl_idname = "object.remove_mesh"
    bl_label = "Remove Mesh"
    bl_options = {'REGISTER', 'UNDO'}

    mesh_index: bpy.props.IntProperty()

    @classmethod
    def poll(cls, context):
        return asset is not None

    def execute(self, context):
        from . import scene_sync
        if not 0 <= self.mesh_index < len(asset.meshes):
            self.report({'ERROR'}, "No such mesh in the model")
            return {'CANCELLED'}
        mesh = asset.meshes[self.mesh_index]
        held = _held_collection(asset)
        here = {context.scene.collection, *context.scene.collection.children_recursive}   # (this scene's only)
        moved = 0
        for li in range(len(mesh.lods)):
            obj = bpy.data.objects.get(_lod_obj_name(mesh, li))
            if not scene_sync.is_model_object(obj, asset, context.scene):
                continue                       # (a namesake, or not in this scene: left alone)
            obj["amt_removed_from"] = [("" if c is context.scene.collection else c.name)
                                       for c in obj.users_collection if c in here]
            obj["amt_ignore"] = True
            for c in list(obj.users_collection):
                if c in here:
                    c.objects.unlink(obj)
            if held.objects.get(obj.name) is None:
                held.objects.link(obj)
            moved += 1
        mesh.zeroed_out_in_session = True
        self.report({'INFO'}, f"'{mesh.name}' removed from the model ({moved} object(s) set aside, not deleted: "
                              "Revert Mesh puts them back)")
        return {'FINISHED'}


class RevertMesh(bpy.types.Operator):
    """Put back a mesh taken out with Remove Mesh: its objects return to the collections they were in"""
    bl_idname = "object.revert_mesh"
    bl_label = "Revert Mesh"
    bl_options = {'REGISTER', 'UNDO'}

    mesh_index: bpy.props.IntProperty()

    @classmethod
    def poll(cls, context):
        return asset is not None

    def execute(self, context):
        if not 0 <= self.mesh_index < len(asset.meshes):
            self.report({'ERROR'}, "No such mesh in the model")
            return {'CANCELLED'}
        mesh = asset.meshes[self.mesh_index]
        if not mesh.zeroed_out_in_session:
            self.report({'WARNING'}, "Mesh was not removed in this session.")
            return {'CANCELLED'}
        held = bpy.data.collections.get((asset.name or "model") + _HELD)
        back = 0
        for li in range(len(mesh.lods)):
            obj = bpy.data.objects.get(_lod_obj_name(mesh, li))
            if obj is None or held is None or held.objects.get(obj.name) is None:
                continue
            for cname in obj.get("amt_removed_from", []) or []:
                c = bpy.data.collections.get(cname) if cname else context.scene.collection
                if c is not None and c.objects.get(obj.name) is None:
                    c.objects.link(obj)
            if all(c is held for c in obj.users_collection):
                context.scene.collection.objects.link(obj)
            held.objects.unlink(obj)
            for k in ("amt_removed_from", "amt_ignore"):
                if k in obj:
                    del obj[k]
            back += 1
        mesh.zeroed_out_in_session = False
        self.report({'INFO'}, f"'{mesh.name}' is back in the model ({back} object(s) put back)")
        return {'FINISHED'}

def _scale_uvs_uv_items(self, context):
    """Populate UV set enum from the mesh's uv_count."""
    if asset is None:
        return []
    try:
        mesh = asset.meshes[self.mesh_index]
    except (IndexError, AttributeError):
        return []
    return [(str(i), f"UVMap_{i}", f"UV set {i}") for i in range(mesh.uv_count)]

_uv_linking = [False]     # (one axis following the other must not set the first one again)


def _scale_u_update(self, context):
    # (Blender 5: an operator's properties are set as attributes - self["..."] writes elsewhere)
    if self.link and not _uv_linking[0]:
        _uv_linking[0] = True
        try:
            self.scale_v = self.scale_u
        finally:
            _uv_linking[0] = False


def _scale_v_update(self, context):
    if self.link and not _uv_linking[0]:
        _uv_linking[0] = True
        try:
            self.scale_u = self.scale_v
        finally:
            _uv_linking[0] = False

class ScaleUVs(bpy.types.Operator):
    """Scale a UV layer on all imported LODs of this mesh"""
    bl_idname = "object.scale_uvs"
    bl_label = "Scale UVs"
    bl_options = {'REGISTER', 'UNDO'}

    mesh_index: bpy.props.IntProperty()
    uv_set: bpy.props.EnumProperty(
        name="UV Set",
        description="Which UV map to scale",
        items=_scale_uvs_uv_items,
    )
    scale_u: bpy.props.FloatProperty(name="Scale U", default=1.0, min=0.001, max=1000.0, step=100, update=_scale_u_update)
    scale_v: bpy.props.FloatProperty(name="Scale V", default=1.0, min=0.001, max=1000.0, step=100, update=_scale_v_update)
    link: bpy.props.BoolProperty(name="Link", default=True, description="Link Scale U and Scale V together")
    pivot_u: bpy.props.FloatProperty(name="Pivot U", default=0.0, step=100, description="U coordinate to scale from")
    pivot_v: bpy.props.FloatProperty(name="Pivot V", default=1.0, step=100, description="V coordinate to scale from")

    @classmethod
    def poll(cls, context):
        return asset is not None

    def invoke(self, context, event):
        self.scale_u = 1.0
        self.scale_v = 1.0
        self.link = True
        self.pivot_u = 0.0
        self.pivot_v = 1.0
        context.window.cursor_warp(context.window.width // 2, context.window.height // 2)
        return context.window_manager.invoke_props_dialog(self, width=260)

    def draw(self, context):
        mesh = asset.meshes[self.mesh_index]
        layout = self.layout
        layout.label(text=f"Mesh: {mesh.name}")
        if mesh.uv_count > 1:
            layout.prop(self, "uv_set")
        row = layout.row(align=True)
        row.prop(self, "scale_u")
        row.prop(self, "link", text="", icon='LINKED' if self.link else 'UNLINKED')
        row.prop(self, "scale_v")
        pivot_row = layout.row(align=True)
        pivot_row.prop(self, "pivot_u")
        pivot_row.prop(self, "pivot_v")

    def execute(self, context):
        # Exit edit mode first - UV data changes on obj.data are not reflected while the object is being edited.
        if context.active_object and context.active_object.mode == 'EDIT':
            bpy.ops.object.mode_set(mode='OBJECT')

        mesh = asset.meshes[self.mesh_index]
        uv_index = int(self.uv_set) if self.uv_set else 0
        layer_name = f"UVMap_{uv_index}"
        affected = 0
        seen_data = set() # guard against LODs that share the same mesh data block
        for li, lod in enumerate(mesh.lods):
            obj_name = lod.blender_obj_name if lod.blender_obj_name else f"{mesh.name}_LOD{li}"
            obj = bpy.data.objects.get(obj_name)
            if obj is None or obj.type != 'MESH':
                continue
            if obj.data.name in seen_data:
                continue
            seen_data.add(obj.data.name)
            uv_layer = obj.data.uv_layers.get(layer_name)
            if uv_layer is None:
                continue
            # Scale from the chosen pivot: new = pivot + (uv - pivot) * scale (linked: one value for both)
            pu, pv = self.pivot_u, self.pivot_v
            su = self.scale_u
            sv = su if self.link else self.scale_v
            import numpy as _np
            if hasattr(uv_layer, "uv"):        # (Blender 4+: the per-corner vectors; .data is going away)
                coll, attr = uv_layer.uv, "vector"
            else:
                coll, attr = uv_layer.data, "uv"
            a = _np.empty(len(coll) * 2, _np.float32)
            coll.foreach_get(attr, a)
            a[0::2] = pu + (a[0::2] - pu) * su
            a[1::2] = pv + (a[1::2] - pv) * sv
            coll.foreach_set(attr, a)
            obj.data.update()
            affected += 1
        if affected == 0:
            self.report({'WARNING'}, f"No imported LODs found for '{mesh.name}' with UV layer '{layer_name}'")
        else:
            self.report({'INFO'}, f"Scaled {layer_name} by ({self.scale_u}, {self.scale_v}) from pivot ({self.pivot_u}, {self.pivot_v}) on {affected} LOD(s) of '{mesh.name}'")
        return {'FINISHED'}


class RenameMesh(bpy.types.Operator):
    """Rename a mesh and patch its name in the .mmb file in place"""
    bl_idname = "object.rename_mesh"
    bl_label = "Rename Mesh"

    mesh_index: bpy.props.IntProperty()

    @classmethod
    def poll(cls, context):
        return asset is not None

    def invoke(self, context, event):
        old_name = asset.meshes[self.mesh_index].name
        # Re-register a Scene property with maxlen set to the original name length.
        # Blender enforces maxlen natively in the text widget — this is the only
        # reliable way to hard-lock the input length dynamically.
        bpy.types.Scene.mmb_rename_input = bpy.props.StringProperty(
            name="New Name",
            maxlen=len(old_name),
        )
        context.scene.mmb_rename_input = old_name
        # Center the dialog on screen
        context.window.cursor_warp(context.window.width // 2, context.window.height // 2)
        return context.window_manager.invoke_props_dialog(self, width=380)

    def draw(self, context):
        mesh = asset.meshes[self.mesh_index]
        layout = self.layout
        layout.label(text=f"Original: {mesh.name}")
        layout.label(text=f"Max length: {len(mesh.name)} characters")
        layout.prop(context.scene, "mmb_rename_input", text="New Name")

    def execute(self, context):
        mesh = asset.meshes[self.mesh_index]
        old_name = mesh.name
        new_name = context.scene.mmb_rename_input.strip()

        if len(new_name) == 0:
            self.report({'ERROR'}, "Name cannot be empty.")
            return {'CANCELLED'}

        if len(new_name) > len(old_name):
            self.report({'ERROR'}, f"Name too long. Max {len(old_name)} characters.")
            return {'CANCELLED'}

        # Stage the rename — original .mmb is never touched.
        # The patch is written to the _MOD copy when the user exports a LOD.
        mesh.pending_rename_new = new_name
        mesh.name = new_name

        # Rename any already-imported Blender objects so Export can still find them
        for li, lod in enumerate(mesh.lods):
            old_obj_name = lod.blender_obj_name if lod.blender_obj_name else f"{old_name}_LOD{li}"
            new_obj_name = f"{new_name}_LOD{li}"
            obj = bpy.data.objects.get(old_obj_name)
            if obj is not None:
                obj.name = new_obj_name
                if obj.data is not None:
                    obj.data.name = new_obj_name
                lod.blender_obj_name = obj.name  # use obj.name in case Blender de-duped it

        # the graph objects showing this mesh need the new name too: ask for them if none is linked
        if not graph_ui.has_links(context):
            graph_ui.prompt_select(context, f"Select the .mgraphobject that shows '{old_name}' so it "
                                            f"gets the new name on export (or Cancel).")
        return {'FINISHED'}


def _compute_inv_bind_from_skeleton(bone_name):
    """
    Compute the inverse bind matrix for a bone from the currently loaded skeleton.
    """
    if asset is None:
        return None
    bone_idx = next((i for i, b in enumerate(asset.bones) if b.name == bone_name), None)
    if bone_idx is None:
        return None

    SWOMT = bpy.context.scene.SWOMT
    src_path = SWOMT.AssetPath
    if not os.path.isfile(src_path):
        return None

    try:
        with open(src_path, 'rb') as f:
            data = f.read()

        pos = 0
        version = data[3]
        pos += 8
        if version >= 15:
            pos += 4
        bone_count = unpack('<I', data[pos:pos+4])[0]
        pos += 4

        # Read all file_local matrices and parent indices
        file_locals = []
        parents = []
        for i in range(bone_count):
            nlen = unpack('<H', data[pos:pos+2])[0]; pos += 2
            pos += nlen  # skip name
            raw = unpack('<16f', data[pos:pos+64]); pos += 64
            parent_idx = unpack('<H', data[pos:pos+2])[0]; pos += 2
            m = Matrix([
                [raw[0], raw[4], raw[8],  raw[12]],
                [raw[1], raw[5], raw[9],  raw[13]],
                [raw[2], raw[6], raw[10], raw[14]],
                [raw[3], raw[7], raw[11], raw[15]],
            ])
            file_locals.append(m)
            parents.append(parent_idx)

        # Get file_world for target bone
        file_world_cache = [None] * bone_count
        def get_fw(i):
            if file_world_cache[i] is not None:
                return file_world_cache[i]
            if parents[i] == 65535:
                file_world_cache[i] = file_locals[i]
            else:
                file_world_cache[i] = get_fw(parents[i]) @ file_locals[i]
            return file_world_cache[i]

        fw = get_fw(bone_idx)
        try:
            inv_bind = fw.inverted()
        except ValueError:
            return None

        return tuple(inv_bind[r][c] for c in range(4) for r in range(4))

    except Exception:
        return None


def _read_donor_matrix(donor_path, target_bone_name, mesh_name):
    """
    Search a donor MMB file for a mesh bone slot that maps to target_bone_name
    """
    try:
        donor_mmb = get_merged_mmb(donor_path)
        f = donor_mmb
        f.seek(0)
        br.string(f, 3)
        version = br.uint8(f)
        f.seek(4, 1)
        if version >= 15:
            f.seek(4, 1)

        bone_count = br.uint32(f)
        donor_bone_index = None
        for i in range(bone_count):
            nlen = unpack('<H', f.read(2))[0]
            name = br.string(f, nlen)
            f.seek(64, 1)
            f.seek(2, 1)
            if name == target_bone_name:
                donor_bone_index = i

        if donor_bone_index is None:
            return None

        mesh_count = br.uint32(f)
        fallback_matrix = None
        for mi in range(mesh_count):
            nlen = unpack('<H', f.read(2))[0]
            dname = br.string(f, nlen).rstrip('\x00')
            f.seek(48, 1); f.seek(1, 1)
            x_count = br.uint8(f); f.seek(1, 1); f.seek(4 * x_count, 1)
            u_count = br.uint16(f)
            slots = []
            for b in range(u_count):
                mat = unpack('<16f', f.read(64))
                idx = br.uint16(f)
                slots.append((idx, mat))
            for idx, mat in slots:
                if idx == donor_bone_index:
                    if dname == mesh_name:
                        return mat
                    if fallback_matrix is None:
                        fallback_matrix = mat
            if version not in (11, 12, 13, 14, 15, 16, 17):
                break
            if u_count > 0 and version != 12:
                f.seek(1 if version in (13, 14) else 2, 1)
                lod_info_type = br.uint8(f)
            else:
                lod_info_type = 0 if version in (12, 13) else br.uint8(f)
            lod_count = br.uint8(f); f.seek(4, 1)
            for _ in range(lod_count):
                f.seek(36, 1)
                if lod_info_type == 2:
                    f.seek(28, 1)
            uv_count = br.uint8(f); f.seek(4 * uv_count, 1)
            if version in (16, 17):
                color_count = br.uint8(f); f.seek(4 * color_count, 1)
                f.seek(4, 1); count_c = br.uint8(f); f.seek(4 * count_c, 1)
            else:
                f.seek(4, 1); color_count = br.uint8(f); f.seek(4 * color_count, 1)
            f.seek(4, 1)
            f.seek(20 if version == 17 else 16, 1)
        return fallback_matrix
    except Exception as e:
        print(f"[AFoPMT] Donor Matrix Error: {e}")
        return None


def _bone_search_cb(self, context, edit_text):
    """filters skeleton bone names by typed text"""
    if asset is None:
        return []
    edit_lower = edit_text.lower()
    return [
        b.name
        for b in asset.bones
        if edit_lower in b.name.lower()
    ]


# Vertex strides whose bone-slot index is written as a single byte on export,
# with no fallback - can only address 256 mesh-bone-table slots.
#
# *** If these sets aren't updated for new or changes in strides, the "ubyte format requires 0 <= number <= 255" error
# will be thrown. ***
#
# Stride 32 is included here even though one of its three layouts (Layout C) is uint8-indexed.
# (write_vertices already self-detects and switches stride 32 to a uint16-index layout)
_UINT8_INDEX_LIMITED_STRIDES = {12, 16, 20, 36}
_UINT16_NON_LIMITED_STRIDES = {32, 40, 44}

def _mesh_is_uint8_index_limited(mesh):
    """True if this mesh's vertex format caps bone-slot indices at 255."""
    stride = getattr(mesh, "vertex_stride", None)
    if not stride or stride <= 0:
        return False
    if stride in _UINT8_INDEX_LIMITED_STRIDES:
        return True
    if stride in _UINT16_NON_LIMITED_STRIDES:
        return False
    # Unrecognized strides fall into 'write_vertices' 'else' uint8 branch.
    return True

def _scan_mesh_used_bone_slots(mesh):
    """
    Scan the `mesh` in the currently loaded asset and return the set of
    mesh-bone-table slot indices that have non-zero weight on any vertex, across
    all LODs.

    Callers adding several bones to the same mesh should call this once and reuse the result via
    _find_unused_mesh_bone_slot's `used` parameter, rather than re-scanning per bone.

    Returns None on any read error.
    """
    try:
        SWOMT = bpy.context.scene.SWOMT
        src_path = SWOMT.AssetPath
        used = set()
        with open(src_path, 'rb') as f:
            raw_mesh_file = mesh.extract_mesh_file(f)
        for lod in mesh.lods:
            if lod.vertex_count == 0:
                continue
            for iw in lod.get_bone_weights(raw_mesh_file):
                used.update(s for s, w in iw.items() if w > 0.0)
        return used
    except Exception as e:
        print(f"[AFoPMT] _scan_mesh_used_bone_slots error: {e}")
        return None


def _find_unused_mesh_bone_slot(mesh, used=None):
    """
    Return the lowest mesh-bone-table slot with zero weight on every vertex - i.e. one
    that can be reused for a new bone without touching existing weights. Slots already pending a remap
    in this session (mesh.pending_bone_remaps) are excluded, even if they have zero weights.

    `used` is the result of _scan_mesh_used_bone_slots(mesh). It is passed when adding
    several bones to the same mesh at the same time, so the file scan only happens once.

    Returns None if no free slot exists, or the scan failed.
    """
    n_slots = len(mesh.mesh_bones)
    if n_slots == 0:
        return None
    if used is None:
        used = _scan_mesh_used_bone_slots(mesh)
        if used is None:
            return None
    else:
        used = set(used)
    used.update(mesh.pending_bone_remaps.keys())
    for slot in range(n_slots):
        if slot not in used:
            return slot
    return None


def _add_or_reuse_mesh_bone_slot(mesh, new_skel_idx, new_matrix, used_slots_cache=None):
    """
    Add a new bone to `mesh`'s bone table, reusing an unused slot instead of
    appending past the uint8 limit when the mesh's vertex stride is limited.

    `used_slots_cache`: pass a dict when adding several bones to the same mesh at once -
    keyed by `id(mesh)`, so the weight scan only happens once per mesh instead of per bone.

    Returns (status, info):
      'appended' - added as a new slot at the end; info=None
      'reused'   - remapped an unused slot; info=slot_index
      'full'     - no free slot available (256-slot limit)
    """
    n_slots = len(mesh.mesh_bones)
    if _mesh_is_uint8_index_limited(mesh) and n_slots >= 256:
        used = None
        if used_slots_cache is not None:
            cache_key = id(mesh)
            if cache_key in used_slots_cache:
                used = used_slots_cache[cache_key]
                if used is None:
                    return 'full', None # If a bone failed to scan - treat as "full"
            else:
                used = _scan_mesh_used_bone_slots(mesh)
                used_slots_cache[cache_key] = used # Failed (None) are also cached
                if used is None:
                    return 'full', None
        free_slot = _find_unused_mesh_bone_slot(mesh, used=used)
        if free_slot is None:
            return 'full', None
        mesh.pending_bone_remaps[free_slot] = (new_skel_idx, new_matrix)
        new_mesh_bones = {}
        for slot_i, (skel_idx, matrix) in enumerate(mesh.mesh_bones.items()):
            if slot_i == free_slot:
                new_mesh_bones[new_skel_idx] = new_matrix
            else:
                new_mesh_bones[skel_idx] = matrix
        mesh.mesh_bones = new_mesh_bones
        return 'reused', free_slot

    mesh.pending_bone_additions.append((new_skel_idx, new_matrix))
    mesh.mesh_bones[new_skel_idx] = new_matrix
    return 'appended', None


class RemapMeshBone(bpy.types.Operator):
    """Remap a mesh bone slot to a different bone"""
    bl_idname = "object.remap_mesh_bone"
    bl_label = "Remap Bone Slot"

    mesh_index: bpy.props.IntProperty()
    slot_index: bpy.props.IntProperty()

    new_bone_name: bpy.props.StringProperty(
        name="New Bone",
        description="Skeleton bone to remap this slot to",
        search=_bone_search_cb,
        search_options={'SORT'},
    )
    use_auto: bpy.props.BoolProperty(
        name="Auto",
        description="Derive the inverse bind matrix from the loaded skeleton (Recommended). Uncheck to select a donor MMB file instead.",
        default=True,
    )
    donor_path: bpy.props.StringProperty(
        name="Donor MMB",
        description="An MMB file whose mesh already references the new bone",
        subtype="FILE_PATH",
    )

    @classmethod
    def poll(cls, context):
        return asset is not None

    def invoke(self, context, event):
        mesh = asset.meshes[self.mesh_index]
        mesh_bones_list = list(mesh.mesh_bones.keys())
        current_skel_idx = mesh_bones_list[self.slot_index]
        self.new_bone_name = asset.bones[current_skel_idx].name if current_skel_idx < len(asset.bones) else ""
        self.use_auto = True
        self.donor_path = ""
        context.window.cursor_warp(context.window.width // 2, context.window.height // 2)
        return context.window_manager.invoke_props_dialog(self, width=450)

    def draw(self, context):
        mesh = asset.meshes[self.mesh_index]
        mesh_bones_list = list(mesh.mesh_bones.keys())
        current_skel_idx = mesh_bones_list[self.slot_index]
        current_name = asset.bones[current_skel_idx].name if current_skel_idx < len(asset.bones) else str(current_skel_idx)
        layout = self.layout
        layout.label(text=f"Mesh: {mesh.name}   Slot: {self.slot_index}   Current: {current_name}")
        layout.separator()
        layout.prop(self, "new_bone_name", text="New Bone", icon="BONE_DATA")
        layout.separator()
        layout.prop(self, "use_auto")
        if not self.use_auto:
            layout.label(text="Donor MMB - an MMB file whose mesh already uses the new bone:", icon="FILE")
            layout.prop(self, "donor_path", text="")

    def execute(self, context):
        mesh = asset.meshes[self.mesh_index]
        new_name = self.new_bone_name.strip()

        if not new_name:
            self.report({'ERROR'}, "Bone name cannot be empty")
            return {'CANCELLED'}

        new_skel_idx = next((i for i, b in enumerate(asset.bones) if b.name == new_name), None)
        if new_skel_idx is None:
            self.report({'ERROR'}, f"Bone '{new_name}' not found in skeleton")
            return {'CANCELLED'}

        mesh_bones_list = list(mesh.mesh_bones.keys())
        if self.slot_index >= len(mesh_bones_list):
            self.report({'ERROR'}, "Slot index out of range")
            return {'CANCELLED'}

        old_skel_idx = mesh_bones_list[self.slot_index]
        old_name = asset.bones[old_skel_idx].name if old_skel_idx < len(asset.bones) else str(old_skel_idx)

        if old_skel_idx == new_skel_idx:
            self.report({'INFO'}, "Slot already maps to that bone")
            return {'FINISHED'}

        if new_skel_idx in mesh_bones_list:
            self.report({'ERROR'}, f"Slot already has '{new_name}' at position {mesh_bones_list.index(new_skel_idx)}")
            return {'CANCELLED'}

        # Get the inverse bind matrix
        # Auto: derive directly from the loaded skeleton (Recommended).
        # Manual: read from a donor MMB file.
        if self.use_auto:
            new_matrix = _compute_inv_bind_from_skeleton(new_name)
            if new_matrix is None:
                self.report({'ERROR'},
                    f"Could not derive inv_bind for '{new_name}' from the loaded skeleton. "
                    f"Uncheck Auto and supply a donor MMB instead.")
                return {'CANCELLED'}
        else:
            donor_path = self.donor_path.strip()
            if not donor_path or not os.path.isfile(donor_path):
                self.report({'ERROR'}, "Please select a valid donor MMB file.")
                return {'CANCELLED'}
            new_matrix = _read_donor_matrix(donor_path, new_name, mesh.name)
            if new_matrix is None:
                self.report({'ERROR'},
                    f"Donor file found but '{new_name}' is not referenced by any mesh in it. "
                    f"Choose a donor MMB whose mesh already uses that bone.")
                return {'CANCELLED'}

        # Stage both the skeleton index AND the matrix for export
        mesh.pending_bone_remaps[self.slot_index] = (new_skel_idx, new_matrix)

        # Update mesh.mesh_bones
        new_mesh_bones = {}
        for slot_i, (skel_idx, matrix) in enumerate(mesh.mesh_bones.items()):
            if slot_i == self.slot_index:
                new_mesh_bones[new_skel_idx] = new_matrix
            else:
                new_mesh_bones[skel_idx] = matrix
        mesh.mesh_bones = new_mesh_bones

        # Rename the vertex group on any already-imported objects
        for li, lod in enumerate(mesh.lods):
            obj_name = lod.blender_obj_name if lod.blender_obj_name else f"{mesh.name}_LOD{li}"
            obj = bpy.data.objects.get(obj_name)
            if obj is not None:
                vg = obj.vertex_groups.get(old_name)
                if vg is not None:
                    vg.name = new_name

        source = "skeleton" if self.use_auto else "donor MMB"
        self.report({'INFO'}, f"Slot {self.slot_index}: '{old_name}' to '{new_name}' via {source} (will patch on export)")
        return {'FINISHED'}

class AddMeshBone(bpy.types.Operator):
    """Add a new bone slot to this mesh's bone table"""
    bl_idname = "object.add_mesh_bone"
    bl_label = "Add Bone Slot"

    mesh_index: bpy.props.IntProperty()

    new_bone_name: bpy.props.StringProperty(
        name="New Bone",
        description="Bone to add as a new slot",
        search=_bone_search_cb,
        search_options={'SORT'},
    )
    use_auto: bpy.props.BoolProperty(
        name="Auto",
        description="Derive the inverse bind matrix from the loaded skeleton (Recommended). Uncheck to select a donor MMB file instead.",
        default=True,
    )
    donor_path: bpy.props.StringProperty(
        name="Donor MMB",
        description="An MMB file whose mesh already references the new bone",
        subtype="FILE_PATH",
    )

    @classmethod
    def poll(cls, context):
        return asset is not None

    def invoke(self, context, event):
        self.new_bone_name = ""
        self.use_auto = True
        self.donor_path = ""
        context.window.cursor_warp(context.window.width // 2, context.window.height // 2)
        return context.window_manager.invoke_props_dialog(self, width=450)

    def draw(self, context):
        mesh = asset.meshes[self.mesh_index]
        layout = self.layout
        layout.label(text=f"Mesh: {mesh.name}   Current slots: {len(mesh.mesh_bones)}")
        layout.separator()
        layout.prop(self, "new_bone_name", text="New Bone", icon="BONE_DATA")
        layout.separator()
        layout.prop(self, "use_auto")
        if not self.use_auto:
            layout.label(text="Donor MMB - an MMB file whose mesh already uses the new bone:", icon="FILE")
            layout.prop(self, "donor_path", text="")

    def execute(self, context):
        mesh = asset.meshes[self.mesh_index]
        new_name = self.new_bone_name.strip()

        if not new_name:
            self.report({'ERROR'}, "Bone name cannot be empty.")
            return {'CANCELLED'}

        new_skel_idx = next((i for i, b in enumerate(asset.bones) if b.name == new_name), None)
        if new_skel_idx is None:
            self.report({'ERROR'}, f"Bone '{new_name}' not found in skeleton.")
            return {'CANCELLED'}

        if new_skel_idx in mesh.mesh_bones:
            self.report({'ERROR'}, f"'{new_name}' is already in this mesh's bone table.")
            return {'CANCELLED'}

        # Check it's not already staged for addition
        if any(idx == new_skel_idx for idx, _ in mesh.pending_bone_additions):
            self.report({'ERROR'}, f"'{new_name}' is already staged for addition.")
            return {'CANCELLED'}

        # Get the inverse bind matrix.
        # Auto: derive directly from the loaded skeleton (Recommended).
        # Manual: read from a donor MMB file.
        if self.use_auto:
            new_matrix = _compute_inv_bind_from_skeleton(new_name)
            if new_matrix is None:
                self.report({'ERROR'},
                    f"Could not derive inv_bind for '{new_name}' from the loaded skeleton. "
                    f"Uncheck Auto and supply a donor MMB instead.")
                return {'CANCELLED'}
        else:
            donor_path = self.donor_path.strip()
            if not donor_path or not os.path.isfile(donor_path):
                self.report({'ERROR'}, "Please select a valid donor MMB file.")
                return {'CANCELLED'}
            new_matrix = _read_donor_matrix(donor_path, new_name, mesh.name)
            if new_matrix is None:
                self.report({'ERROR'},
                    f"Donor file found but '{new_name}' is not referenced by any mesh in it. "
                    f"Choose a donor MMB whose mesh already uses that bone.")
                return {'CANCELLED'}

        # Stage the addition - reuses an unused slot in place if this mesh's vertex is uint8 limited.
        status, info = _add_or_reuse_mesh_bone_slot(mesh, new_skel_idx, new_matrix)
        if status == 'full':
            self.report({'ERROR'},
                f"'{mesh.name}' uses a vertex stride limited to 256 bone slots (uint8) and has "
                f"no un-weighted slot to reuse.")
            return {'CANCELLED'}

        # Create the vertex group on any already-imported Blender objects
        for li, lod in enumerate(mesh.lods):
            obj_name = lod.blender_obj_name if lod.blender_obj_name else f"{mesh.name}_LOD{li}"
            obj = bpy.data.objects.get(obj_name)
            if obj is not None and obj.vertex_groups.get(new_name) is None:
                obj.vertex_groups.new(name=new_name)

        source = "skeleton" if self.use_auto else "donor MMB"
        if status == 'reused':
            self.report({'INFO'},
                f"'{new_name}' staged via {source}, reusing unused slot {info} (will patch on export)")
        else:
            self.report({'INFO'}, f"'{new_name}' staged for addition via {source} (will patch on export)")
        return {'FINISHED'}

def _read_donor_skeleton(donor_path: str):
    """
    Parse a donor .mmb file and return a list of (name, mat_raw, matrix, parent_idx).

    mat_raw - the original 16 floats exactly as stored in the file.
              Used directly for the bone_blob write so no re-encoding is needed.
    matrix  - a Blender Matrix built via the same br.matrix_4x4 convention
              (m[r][c] = mat_raw[c*4+r]) for use in world-matrix accumulation.
    """
    try:
        with open(donor_path, 'rb') as f:
            data = f.read()
        pos = 0
        version = data[3]
        pos += 8
        if version >= 15:
            pos += 4
        bone_count = unpack('<I', data[pos:pos+4])[0]
        pos += 4
        bones = []
        for i in range(bone_count):
            nlen = unpack('<H', data[pos:pos+2])[0]; pos += 2
            name = data[pos:pos+nlen].decode('ascii', errors='replace'); pos += nlen
            mat_raw = unpack('<16f', data[pos:pos+64]); pos += 64
            parent_idx = unpack('<H', data[pos:pos+2])[0]; pos += 2
            # Build Matrix using br.matrix_4x4 convention: m[r][c] = mat_raw[c*4+r].
            # br.matrix_4x4 reads floats and groups them so that the i-th outer loop
            # feeds each row-list in column order - i.e. the file is stored column-first.
            m = Matrix([
                [mat_raw[0], mat_raw[4], mat_raw[8],  mat_raw[12]],
                [mat_raw[1], mat_raw[5], mat_raw[9],  mat_raw[13]],
                [mat_raw[2], mat_raw[6], mat_raw[10], mat_raw[14]],
                [mat_raw[3], mat_raw[7], mat_raw[11], mat_raw[15]],
            ])
            bones.append((name, mat_raw, m, parent_idx))
        return bones
    except Exception as e:
        print(f"[AFoPMT] _read_donor_skeleton error: {e}")
        return None

def _resolve_selected_donor_bones(donor_bones, selected_names):
    """
    From the full donor bone list, keep only `selected_names` plus whatever parents
    each one needs to stay connected.

    Returns (orig_idx, name, mat_raw, matrix, parent_idx) elements, in order from the donor.
    orig_idx is the bone's index in the original unfiltered list - callers must use it
    (not the filtered list's position) when matching against parent_idx, since both
    are original-list indices and filtering changes a bone's position but not its index.
    """
    name_set = set(selected_names)
    keep = set()
    for d_idx, (name, mat_raw, matrix, pidx) in enumerate(donor_bones):
        if name not in name_set:
            continue
        # Walk up the parent chain, adding every parent along the way.
        cur = d_idx
        while cur is not None and cur not in keep:
            keep.add(cur)
            _, _, _, cur_pidx = donor_bones[cur]
            if cur_pidx == 65535 or cur_pidx >= len(donor_bones):
                cur = None
            else:
                cur = cur_pidx
    return [(i,) + donor_bones[i] for i in sorted(keep)]

# Cache at module-level (fixes search issue)
_donor_bone_names_cache = []

# Avoids re-parsing the donor file in execute() right after invoke() already did.
_donor_bones_cache = (None, None)

def _get_cached_donor_bones(donor_path):
    """Return donor_bones for `donor_path`, parsing new, if not already cached."""
    global _donor_bones_cache
    cached_path, cached_bones = _donor_bones_cache
    if cached_path == donor_path and cached_bones is not None:
        return cached_bones
    donor_bones = _read_donor_skeleton(donor_path)
    _donor_bones_cache = (donor_path, donor_bones)
    return donor_bones

def _donor_bone_search_cb(self, context, edit_text):
    """
    Search for the comma-separated bone_names field.

    Filters on the text after the last comma, returning a selected bone name
    and leaving the field empty for the next one.
    """
    if not _donor_bone_names_cache:
        return []
    prefix = ""
    tail = edit_text
    if "," in edit_text:
        prefix, tail = edit_text.rsplit(",", 1)
        prefix = prefix.strip(" ,") + ", "
    tail_lower = tail.strip().lower()
    already = {n.strip().lower() for n in edit_text.split(",") if n.strip()}
    results = []
    for name in _donor_bone_names_cache:
        if tail_lower in name.lower() and name.lower() not in already:
            results.append(f"{prefix}{name}, ")
    return results

def _do_merge_skeletons(context, operator, src_filepath, donor_bones, mode_label):
    """
    Called by MergeSkeletonsPickBones.

    donor_bones is a list of (orig_idx, name, mat_raw, matrix, parent_idx) elements.
    orig_idx must be used for all donor-indexing here (not the list's own position as it may be filtered).
    """
    SWOMT = context.scene.SWOMT
    src_path = SWOMT.AssetPath

    # Index map for the host skeleton
    host_names = {b.name: i for i, b in enumerate(asset.bones)}

    # Collect only bones that are new (not already in the host)
    new_bones = [(orig_idx, name, mat_raw, matrix, pidx)
                 for orig_idx, name, mat_raw, matrix, pidx in donor_bones
                 if name not in host_names]

    if not new_bones:
        operator.report({'INFO'}, f"No new bones to merge ({mode_label}) - already in the loaded skeleton.")
        return {'FINISHED'}

    # Data to insert into the file:
    # - Each bone: uint16 name_len | name bytes | 16 floats (64 bytes) | uint16 parent_idx
    # - Parent indices must be remapped to the combined skeleton's indices.
    # - donor_index -> combined_index, keyed by each bone's ORIGINAL donor index so it
    #   lines up with parent_idx regardless of any filtering.

    # Map: donor bone index -> combined index (host bones first, then appended from donor)
    donor_to_combined = {}
    for orig_idx, name, mat_raw, matrix, pidx in donor_bones:
        if name in host_names:
            donor_to_combined[orig_idx] = host_names[name]

    new_start = len(asset.bones)
    for ni, (orig_idx, name, mat_raw, matrix, pidx) in enumerate(new_bones):
        donor_to_combined[orig_idx] = new_start + ni

    # Build bone data
    bone_blob = bytearray()
    for orig_idx, name, mat_raw, matrix, pidx in new_bones:
        # Name
        name_bytes = name.encode('ascii', errors='replace')
        bone_blob += pack('<H', len(name_bytes))
        bone_blob += name_bytes
        # Matrix - write the original raw bytes verbatim.
        # mat_raw is the 16 floats exactly as they appear in the donor file,
        # which is already in the correct column-first file format that br.matrix_4x4 reads.
        bone_blob += pack('<16f', *mat_raw)
        # Parent index - remap donor index to combined skeleton index
        if pidx == 65535:
            combined_pidx = 65535
        else:
            combined_pidx = donor_to_combined.get(pidx, 65535)
        bone_blob += pack('<H', combined_pidx)

    # Patch the .mmb file:
    # - Increment bone_count (uint32 at a known offset)
    # - Insert bone_blob immediately after the last existing bone

    mod_file = _export_path(src_path, overwrite=SWOMT.overwrite_existing)
    _backup(mod_file)

    with open(src_path, 'rb') as f:
        file_data = bytearray(f.read())

    version = file_data[3]
    skel_count_offset = 8
    if version >= 15:
        skel_count_offset += 4

    old_bone_count = unpack('<I', file_data[skel_count_offset:skel_count_offset+4])[0]
    new_bone_count = old_bone_count + len(new_bones)
    file_data[skel_count_offset:skel_count_offset+4] = pack('<I', new_bone_count)

    # Walk past existing bones to find the insertion point (start of mesh section)
    pos = skel_count_offset + 4
    for _ in range(old_bone_count):
        nlen = unpack('<H', file_data[pos:pos+2])[0]; pos += 2
        pos += nlen + 64 + 2 # name + matrix + parent_idx

    # pos is now at uint32 mesh_count - insert bone_blob here
    insert_at = pos
    file_data[insert_at:insert_at] = bone_blob

    inserted = len(bone_blob)

    # Update asset.size header field (bytes 4..8) - it covers the header section.
    # Skeleton is always in the header, so bump it.
    old_asset_size = unpack('<I', file_data[4:8])[0]
    file_data[4:8] = pack('<I', old_asset_size + inserted)

    # All data_offset fields in all mesh LODs must be incremented by `inserted`
    # because the skeleton has grown (it lives before the mesh data in the header).
    # We need to patch these fields in the file_data we are building.
    # We do NOT have the in-memory asset offsets updated yet, so we must re-walk
    # the mesh section in the modified file_data to find and patch them.
    #
    # Patch: scan mesh table starting after the new bone data.
    mesh_pos = insert_at + inserted # points to uint32 mesh_count
    mesh_count_val = unpack('<I', file_data[mesh_pos:mesh_pos+4])[0]
    mp = mesh_pos + 4

    for mi_scan in range(mesh_count_val):
        nlen = unpack('<H', file_data[mp:mp+2])[0]; mp += 2
        mp += nlen # mesh name
        mp += 48 + 1 # matrix + flag
        # version-specific x_count skip
        if version == 11:
            mp += 1 # skip x_count (uint8 in v11 too but parsed differently)
            x_count = unpack('<H', file_data[mp:mp+2])[0]; mp += 2
            mp += 4 * x_count
        else:
            x_count = file_data[mp]; mp += 1
            mp += 1 + 4 * x_count
        u_count = unpack('<H', file_data[mp:mp+2])[0]; mp += 2
        for _ in range(u_count):
            mp += 64 # matrix
            mp += 2 # skeleton index
        # Pre-LOD bytes
        if u_count > 0 and version not in (11, 12):
            mp += 1 if version in (13, 14) else 2 # root_bone_index
            lod_info_type = file_data[mp]; mp += 1
        else:
            if version in (11, 12, 13):
                lod_info_type = 0
            else:
                lod_info_type = file_data[mp]; mp += 1
        lod_count_scan = file_data[mp]; mp += 1
        mp += 4 # unknown 4 bytes
        lod_field_size = 40 if version == 11 else 36
        for li_scan in range(lod_count_scan):
            lod_start = mp
            # data_offset field is at byte offset 24 within the 36-byte LOD header
            # (or 28 in v11 due to the extra uint32)
            lod_fo = 4 if version == 11 else 0 # lod_field_offset
            do_field = lod_start + 4 + lod_fo + 20 # start+vc(4)+lod_fo+ic(4)+sa(4)+voa(4)+vob(4)
            old_do = unpack('<I', file_data[do_field:do_field+4])[0]
            file_data[do_field:do_field+4] = pack('<I', old_do + inserted)
            # Shift the second-section absolute offset (field [5], data_offset field + 32;
            # see Mesh.parse) too.
            if lod_info_type == 2:
                sp = do_field + 32
                sec2_val = unpack('<I', file_data[sp:sp+4])[0]
                if sec2_val > 0:
                    file_data[sp:sp+4] = pack('<I', sec2_val + inserted)
            # Also update the in-memory lod.data_offset_file_pos value - we patch the file
            # positions here, and will sync asset afterwards.
            mp += lod_field_size
            if lod_info_type == 2:
                mp += 28
        # Tail section - skip to next mesh
        uv_count_scan = file_data[mp]; mp += 1
        mp += 4 * uv_count_scan
        if version == 11:
            pass # no color_count in v11
        elif version in (16, 17):
            cc = file_data[mp]; mp += 1
            mp += 4 * cc + 4
            count_c = file_data[mp]; mp += 1
            mp += 4 * count_c
        else:
            mp += 4 # unk
            cc = file_data[mp]; mp += 1
            mp += 4 * cc
        mp += 4 # vs + ns (uint16 each)
        mp += 20 if version == 17 else 16 # post-stride skip

    # Write the patched file
    with open(mod_file, 'wb') as f:
        f.write(file_data)

    # Update in-memory asset.bones so the rest of the session works correctly
    for orig_idx, name, mat_raw, matrix, pidx in new_bones:
        if pidx == 65535:
            combined_pidx = 65535
        else:
            combined_pidx = donor_to_combined.get(pidx, 65535)
        new_b = SkeletalMeshAsset.Bone.__new__(SkeletalMeshAsset.Bone)
        new_b.name = name
        new_b.matrix = matrix
        new_b.parent_index = combined_pidx
        asset.bones.append(new_b)
    asset.bone_count = len(asset.bones)

    # Sync lod.data_offset values in memory (they were bumped in the file)
    for m_mem in asset.meshes:
        for lod_mem in m_mem.lods:
            lod_mem.data_offset += inserted
            lod_mem.data_offset_file_pos += inserted
            lod_mem.start_offset += inserted

    # Rebuild the Blender armature from the merged skeleton
    arm_obj = bpy.data.objects.get(asset.name)
    if arm_obj is not None and arm_obj.type == 'ARMATURE':
        # Collect names of every mesh object currently parented to the armature so we can re-parent them afterwards.
        child_meshes = [obj for obj in arm_obj.children if obj.type == 'MESH']

        # Remove the old armature object and data entirely.
        old_arm_data = arm_obj.data
        bpy.data.objects.remove(arm_obj, do_unlink=True)
        bpy.data.armatures.remove(old_arm_data)

        # Re-import the skeleton. import_skeleton reads asset.bones (already updated
        # to include the new bones) and builds a new correctly-transformed
        # armature via the exact same path as a normal LOD import.
        new_arm_obj = BMI.import_skeleton(asset)

        # import_skeleton only applies the X-flip. rotate_model applies the 90deg X
        # rotation that brings the armature into the correct viewport orientation.
        # (called here explicitly: the import needs it)
        dummy = child_meshes[0] if child_meshes else new_arm_obj
        BMI.rotate_model(dummy, new_arm_obj)

        # Restore armature modifiers and parenting on all child meshes.
        # Reset matrix_parent_inverse to 'identity' so the mesh sits correctly
        # relative to the rebuilt armature (same as the original import).
        for mesh_obj in child_meshes:
            mesh_obj.parent = new_arm_obj
            mesh_obj.matrix_parent_inverse = Matrix.Identity(4)
            arm_mod = mesh_obj.modifiers.get('Armature')
            if arm_mod is not None:
                arm_mod.object = new_arm_obj

    _follow_collection(mod_file)

    SWOMT.AssetPath = mod_file
    operator.report({'INFO'},
        f"Merged {len(new_bones)} new bone(s) ({mode_label}) from '{os.path.basename(src_filepath)}' "
        f"into '{os.path.basename(mod_file)}'. "
        f"Skeleton now has {len(asset.bones)} bones.")
    return {'FINISHED'}

def _all_donor_bones_field_text():
    """The bone_names field text representing 'every donor bone selected'."""
    if not _donor_bone_names_cache:
        return ""
    return ", ".join(_donor_bone_names_cache) + ", "

def _select_all_update_cb(self, context):
    """Fills or clears bone_names when the 'Select All' checkbox changes."""
    self.bone_names = _all_donor_bones_field_text() if self.select_all else ""

class MergeSkeletonsPickBones(bpy.types.Operator):
    """Choose which donor bones to merge (shown after selecting the donor .mmb)"""
    bl_idname = "object.merge_skeletons_pick_bones"
    bl_label = "Choose Bones to Merge"
    bl_options = {'REGISTER'}

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")

    select_all: bpy.props.BoolProperty(
        name="Select All",
        description="Merge every bone in the donor skeleton. Un-check to select specific bone names.",
        default=True,
        update=_select_all_update_cb,
    )
    bone_names: bpy.props.StringProperty(
        name="Bones",
        description="Comma-separated list of donor bone names to merge.",
        search=_donor_bone_search_cb,
    )

    @classmethod
    def poll(cls, context):
        return asset is not None

    def invoke(self, context, event):
        global _donor_bone_names_cache
        donor_bones = _get_cached_donor_bones(self.filepath)
        if donor_bones is None:
            self.report({'ERROR'}, "Failed to read donor .mmb skeleton.")
            return {'CANCELLED'}
        _donor_bone_names_cache = [name for name, mat_raw, matrix, pidx in donor_bones]
        # Default to 'Select All'.
        self.select_all = True
        self.bone_names = _all_donor_bones_field_text()
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        layout = self.layout
        layout.label(text=f"Donor: {os.path.basename(self.filepath)}", icon="FILE")
        layout.label(text=f"{len(_donor_bone_names_cache)} bone(s) available in donor skeleton.")
        layout.separator()
        layout.prop(self, "select_all")
        col = layout.column()
        col.enabled = not self.select_all
        col.prop(self, "bone_names", text="")
        layout.label(text="Parents required to keep the skeleton connected are added automatically.")

    def execute(self, context):
        donor_bones = _get_cached_donor_bones(self.filepath)
        if donor_bones is None:
            self.report({'ERROR'}, "Failed to read donor .mmb skeleton.")
            return {'CANCELLED'}

        requested = [n.strip() for n in self.bone_names.split(",") if n.strip()]
        if not requested:
            self.report({'ERROR'}, "Enter at least one bone name to merge, or check 'Select All'.")
            return {'CANCELLED'}

        donor_names = {name for name, mat_raw, matrix, pidx in donor_bones}
        unknown = [n for n in requested if n not in donor_names]
        if unknown:
            self.report({'ERROR'}, f"Bone(s) not found in donor skeleton: {', '.join(unknown)}")
            return {'CANCELLED'}

        filtered_bones = _resolve_selected_donor_bones(donor_bones, requested)
        mode_label = "all bones" if self.select_all else "selected bones"
        return _do_merge_skeletons(context, self, self.filepath, filtered_bones, mode_label)

class MergeSkeletons(bpy.types.Operator):
    """Merge bones from a donor .mmb skeleton into the currently-loaded asset skeleton."""

    # New donor bones are appended to the skeleton (via a _MOD copy) and to asset.bones
    # in memory. The armature is rebuilt so Add/Remap Bone can reference them immediately.

    bl_idname = "object.merge_skeletons"
    bl_label = "Merge Skeleton"
    bl_options = {'REGISTER'}

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.mmb;*.mmb.bak", options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return asset is not None

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        if not self.filepath or not os.path.isfile(self.filepath):
            self.report({'ERROR'}, "Please select a valid .mmb file.")
            return {'CANCELLED'}

        # Hand off to the bone-picker dialog; it reads the donor file itself and
        # performs the merge once the user confirms which bones to include.
        bpy.ops.object.merge_skeletons_pick_bones('INVOKE_DEFAULT', filepath=self.filepath)
        return {'FINISHED'}

class AddBonesFromVertexGroups(bpy.types.Operator):
    """Add a bone slot for every vertex group to this mesh's bone table"""

    # Scan the imported mesh objects for this asset entry and add a bone slot for every
    # vertex group whose name matches a skeleton bone but is not yet in the bone table.
    # Inverse bind matrices are derived automatically from the loaded skeleton.

    bl_idname = "object.add_bones_from_vertex_groups"
    bl_label = "Add Bone Slots from Vertex Groups"
    bl_options = {'REGISTER'}

    mesh_index: bpy.props.IntProperty()

    @classmethod
    def poll(cls, context):
        return asset is not None

    def execute(self, context):
        mesh = asset.meshes[self.mesh_index]

        # Build a set of skeleton bone names for lookup
        skel_name_to_idx = {b.name: i for i, b in enumerate(asset.bones)}

        # Build the set of skeleton indices already in this mesh's bone table
        # (including any pending additions not yet written to file)
        existing_skel_indices = set(mesh.mesh_bones.keys())
        existing_skel_indices.update(idx for idx, _ in mesh.pending_bone_additions)

        # Collect vertex group names from all imported LOD objects for this mesh
        vg_names = set()
        for li, lod in enumerate(mesh.lods):
            obj_name = lod.blender_obj_name if lod.blender_obj_name else f"{mesh.name}_LOD{li}"
            obj = bpy.data.objects.get(obj_name)
            if obj is not None and obj.type == 'MESH':
                for vg in obj.vertex_groups:
                    vg_names.add(vg.name)

        if not vg_names:
            self.report({'WARNING'}, "No vertex groups found on any imported LOD for this mesh.")
            return {'CANCELLED'}

        added = []
        reused_slots = []
        skipped_no_bone = []
        skipped_already = []
        skipped_full = []
        # All bones here target the same mesh, so the used-slots scan only runs once.
        used_slots_cache = {}

        for vg_name in sorted(vg_names):
            skel_idx = skel_name_to_idx.get(vg_name)
            if skel_idx is None:
                skipped_no_bone.append(vg_name)
                continue
            if skel_idx in existing_skel_indices:
                skipped_already.append(vg_name)
                continue

            inv_bind = _compute_inv_bind_from_skeleton(vg_name)
            if inv_bind is None:
                self.report({'WARNING'}, f"Could not compute inv_bind for '{vg_name}' - skipping.")
                continue

            status, info = _add_or_reuse_mesh_bone_slot(mesh, skel_idx, inv_bind, used_slots_cache=used_slots_cache)
            if status == 'full':
                skipped_full.append(vg_name)
                continue
            existing_skel_indices.add(skel_idx)
            added.append(vg_name)
            if status == 'reused':
                reused_slots.append((vg_name, info))

        if added:
            msg = f"Added {len(added)} bone slot(s): {', '.join(added)}"
            if reused_slots:
                msg += f". {len(reused_slots)} reused an existing unused slot"
            self.report({'INFO'}, msg)
        elif skipped_already and not skipped_no_bone and not skipped_full:
            self.report({'INFO'}, "All vertex groups are already in the bone table.")
        else:
            self.report({'WARNING'},
                f"No new slots added. "
                f"{len(skipped_already)} already present, "
                f"{len(skipped_full)} blocked (mesh's bone slots are full and have no "
                f"unused slot to reuse), "
                f"{len(skipped_no_bone)} not in skeleton: {', '.join(skipped_no_bone[:5])}"
                + (" ..." if len(skipped_no_bone) > 5 else ""))

        return {'FINISHED'}



def _restore_export_swaps(original_data, lod_fill):
    """Undo the export's preparation: each object's own mesh back (the triangulated copy removed),
    the LOD objects made from LOD0 removed."""
    from . import scene_sync
    for _n, (obj, orig) in list(original_data.items()):
        try:
            made = obj.data
            obj.data = orig
            if made is not orig and made.users == 0:
                bpy.data.meshes.remove(made)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {e}")
    for t, lod in lod_fill:
        try:
            lod.blender_obj_name = ""
            scene_sync.remove_temp(t)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {e}")
    original_data.clear()
    del lod_fill[:]


_EXPORT_VERSION_ITEMS = {}


def _export_version_items():
    """v17 (the latest, first: the default) down to v12; v11 too when the loaded model is v11 (only a
    v11 model is written as v11). Kept referenced: Blender reads the list after this returns."""
    v11 = asset is not None and getattr(asset, "version", 0) == 11
    key = bool(v11)
    if key not in _EXPORT_VERSION_ITEMS:
        from . import mmb_version as _MV
        items = [(str(v), "v%d%s" % (v, " (latest)" if v == _MV.LATEST else ""),
                  "Write the model as an .mmb v%d" % v, i) for i, v in enumerate(_MV.VERSIONS)]
        if v11:
            items.append(("11", "v11", "Write the model as an .mmb v11, as it is", len(items)))
        _EXPORT_VERSION_ITEMS[key] = items
    return _EXPORT_VERSION_ITEMS[key]


def _write_version(context, path, rep):
    """The exported model rewritten as the version chosen to write (Write as): only its header
    changes. Cluster data, which only v16+ holds, is dropped first for an older version. -> lines."""
    from . import mmb_version as MV
    from . import scene_sync
    try:
        want = int(context.scene.SWOMT.export_version or MV.LATEST)
    except (TypeError, ValueError):
        want = MV.LATEST
    have = MV.file_version(path)
    if have is None or have == want:
        return []
    lines = []
    if want < 16:
        plain = scene_sync.drop_cluster_data(path)
        if plain:
            lines.append(f"{len(plain)} mesh(es) made plain LOD meshes (cluster data needs v16+)")
    notes = MV.convert_file(path, want)
    lines.insert(0, f"written as v{want} (it was v{have})" + (": " + "; ".join(notes) if notes else ""))
    return lines


class ExportAllLODs:
    """The export itself: what File > Export > AFoP Model runs (ExportAFoPModel, the one way to export).
    Not an operator of its own."""

    def _export_scene(self, context):
        # one mesh per material (see scene_sync): split first, put back when everything is written;
        # then the scene is replaced by what the model now holds
        from . import scene_sync
        # the skeleton is the scene armature's (bones added, deleted, moved): first, so that the
        # meshes are written against it
        try:
            _p = context.scene.SWOMT.AssetPath
            if _p and os.path.isfile(_p):
                _backup(_p)
                _sk_lines = scene_sync.sync_skeleton(asset, _p)
                if _sk_lines:
                    print("[AFoPMT] " + " | ".join(_sk_lines))
                    self._rep.report({'INFO'}, " | ".join(_sk_lines)[:400])
        except Exception as e:
            import traceback; traceback.print_exc()
            self._rep.report({'WARNING'}, f"The skeleton couldn't be brought in line with the armature: {e}")
        handle = scene_sync.split_materials(asset)
        written = []
        result = {'CANCELLED'}
        try:
            scene_sync.export_skip.clear()
            if not context.scene.SWOMT.export_unchanged:
                try:
                    scene_sync.export_skip.update(scene_sync.unchanged_objects(asset, context.scene.SWOMT.AssetPath))
                except Exception as e:
                    print(f"[AFoPMT] {e}")
                # (unchanged, but its other LODs in the file still hold an older model - a file exported
                # before LODs followed LOD0: written again, its LODs made from its LOD0)
                try:
                    for _mi in scene_sync.stale_lods_in_file(asset, bpy.path.abspath(context.scene.SWOMT.AssetPath)):
                        _m = asset.meshes[_mi]
                        _n = _m.lods[0].blender_obj_name or f"{_m.name}_LOD0"
                        if _n in scene_sync.export_skip:
                            scene_sync.export_skip.discard(_n)
                            print(f"[AFoPMT] {_m.name}: its other LODs in the file aren't its LOD0's - they're made again from it")
                except Exception as e:
                    print(f"[AFoPMT] LODs not checked: {e}")
                if scene_sync.export_skip:
                    print(f"[AFoPMT] {len(scene_sync.export_skip)} object(s) unchanged since they were read from the model: left as they are in the file")
            # the empty object of a removed mesh is not geometry to write: the mesh stays as it is
            # (given vertices, the object is an ordinary changed object again)
            for _m in asset.meshes:
                if (_m.zeroed_out_in_mmb or _m.zeroed_out_in_session) and _m.lods:
                    _o = bpy.data.objects.get(_m.lods[0].blender_obj_name or f"{_m.name}_LOD0")
                    if _o is not None and _o.type == 'MESH' and len(_o.data.vertices) == 0:
                        scene_sync.export_skip.add(_o.name)
            try:
                result = self._execute(context)
            finally:
                _cloth_baseline(None)
                for _t, _l in _lod_temps:
                    try:
                        _l.blender_obj_name = ""
                    except Exception:
                        pass
                    scene_sync.remove_temp(_t)
                del _lod_temps[:]
            if result == {'FINISHED'}:
                written = scene_sync.collect_written(asset)
        finally:
            scene_sync.export_skip.clear()
            scene_sync.unsplit(handle)
        # (the scene is what the model is made from: an export never changes it - only notes on the
        # objects that they are now what the file holds)
        # (noted on the objects only once the export is checked and kept: see ExportAFoPModel.execute -
        # an export that is undone must not leave objects marked as matching the file)
        self._marks = (asset, written) if result == {'FINISHED'} and written else None
        return result

    def _execute(self, context):
        if bpy.context.active_object and bpy.context.active_object.mode == 'EDIT':
            for window in bpy.context.window_manager.windows:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        with bpy.context.temp_override(window=window, area=area):
                            bpy.ops.object.mode_set(mode='OBJECT')
                        break

        SWOMT = context.scene.SWOMT
        src_path = SWOMT.AssetPath
        # (exporting under a new name works on a copy of the loaded model at that name: src_path is
        # the copy, for reading the model's bytes; `ident` is the model it came from, for finding
        # its graph objects and cloth)
        ident = getattr(self, "_orig_src", None) or src_path
        mod_file = _export_path(src_path, overwrite=SWOMT.overwrite_existing)
        # (the model before this export, for what it keeps per LOD: the LOD switch scales)
        _before = []
        _id_ref = []
        _have_original = False
        try:
            from . import scene_sync as _ss0
            _before = _ss0.original_models(bpy.path.abspath(ident), keep_equal=True)
            # (the game's own copy only: a .bak can itself be an edited model - see original_models)
            _id_ref = list(_before)
            _have_original = bool(_id_ref)
            _before = list(_before)
            if os.path.isfile(bpy.path.abspath(src_path)):
                _before.append(_ss0._read_bytes(bpy.path.abspath(src_path)))
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] the model before export not read: {e}")
        _backup(mod_file)
        try:                                   # (the graph updated is one the game reads)
            _gl = graph_ui.game_links(context, ident)
            if _gl:
                graph_ui._say(_gl)
                for _ln in _gl:
                    print("[AFoPMT]", _ln)
        except Exception as _e:                # noqa: BLE001
            print(f"[AFoPMT] graph objects: {_e}")
        graph_snapshot = graph_ui.before_export(context, src_path)
        if graph_snapshot and ident != src_path:
            graph_snapshot["path"] = ident     # (the graphs name the model it came from)
        # The cloth file's rows are worked out against the model as it was before this export. The
        # export replaces that file, so a copy is kept for the duration (cloth models only).
        _cloth_baseline(src_path if any(m.name.endswith('_CLOTH_RENDER') for m in asset.meshes) else None)

        # The model follows the scene: meshes whose objects were deleted are removed (zeroed out, as
        # Remove Mesh does); mesh objects added to the scene become new meshes (after the LOD export).
        from . import scene_sync
        scene_lines = []
        # an object renamed in the scene renames its mesh (rather than: old mesh removed, new one added)
        renames = []
        try:
            renames = scene_sync.take_scene_renames(asset)
            scene_lines += [f"mesh '{was}' renamed '{now}' (its object was renamed)" for _i, was, now in renames]
        except Exception:
            import traceback; traceback.print_exc()
        for _mi in scene_sync.deleted_meshes(asset):
            asset.meshes[_mi].zeroed_out_in_session = True
            scene_lines.append(f"mesh '{asset.meshes[_mi].name}' is no longer in the scene")
        # an object emptied of its geometry: its mesh stays in the model, drawing nothing
        for _m in asset.meshes:
            if _m.zeroed_out_in_session or _m.zeroed_out_in_mmb or not _m.lods:
                continue
            _o = bpy.data.objects.get(_m.lods[0].blender_obj_name or f"{_m.name}_LOD0")
            if _o is not None and _o.type == 'MESH' and len(_o.data.vertices) == 0 and _m.lods[0].vertex_count:
                _m.zeroed_out_in_session = True
                scene_sync.export_skip.add(_o.name)
                scene_lines.append(f"mesh '{_m.name}' emptied (its object has no geometry): kept, drawing nothing")
        new_groups = scene_sync.new_objects(asset)
        # weights on bones a mesh has no slot for: the slots are added
        try:
            scene_lines += scene_sync.auto_bone_slots(asset)
        except Exception as e:
            import traceback; traceback.print_exc()
            self._rep.report({'WARNING'}, f"Bone slots not checked: {e}")

        # Bake parent inverse and triangulate every LOD object that exists in the scene.
        # Baking must happen before triangulation so vertex positions are correct.
        original_data = {}  # obj_name -> (obj, original_data)
        # A mesh whose LOD0 was replaced (another vertex count) but whose other LODs aren't in the
        # scene: those LODs get the LOD0 geometry - otherwise the game keeps showing the old model
        # at those distances.
        replaced = set()
        for m in asset.meshes:
            if m.lods:
                o0 = BME.find_object_by_name(m.lods[0].blender_obj_name or f"{m.name}_LOD0")
                if o0 is not None and o0.type == 'MESH' and len(o0.data.vertices) != m.lods[0].vertex_count:
                    replaced.add(m.index)
                # a mesh that drew nothing and has geometry again: its other LODs are made from it
                elif o0 is not None and o0.type == 'MESH' and len(o0.data.vertices) and m.zeroed_out_in_mmb:
                    replaced.add(m.index)
        lod_fill = []
        try:                                   # (a failure here puts back every mesh swapped so far)
            for m in asset.meshes:
                for li, lod in enumerate(m.lods):
                    lod_obj_name = lod.blender_obj_name or f"{m.name}_LOD{li}"
                    tri_obj = BME.find_object_by_name(lod_obj_name)
                    if tri_obj:
                        original_data[lod_obj_name] = (tri_obj, tri_obj.data)
                        BME._triangulate_object(tri_obj,
                                                compute_normals=context.scene.SWOMT.compute_normals_on_export)
                        scene_sync.to_export_space(tri_obj, asset)
            # UVs past what the mesh's UV scale holds: the mesh goes on the wide scale, all its LODs with it
            widened = {}
            if SWOMT.export_uvs:
                try:
                    widened, _uvl = scene_sync.widen_uv_sets(asset)
                    scene_lines += _uvl
                    replaced |= set(widened)
                except Exception as e:
                    import traceback; traceback.print_exc()
                    self._rep.report({'WARNING'}, f"UV ranges not checked: {e}")
            # ...also when the file's LOD0 is already the new geometry but its other LODs are still the
            # old model's (an earlier export): told by their extents not matching the LOD0 object's
            try:
                replaced |= scene_sync.stale_lod_meshes(asset, src_path)
            except Exception as e:
                print(f"[AFoPMT] {e}")
            for mi in replaced:
                m = asset.meshes[mi]
                o0 = BME.find_object_by_name(m.lods[0].blender_obj_name or f"{m.name}_LOD0")
                if o0 is None:
                    continue
                for li in range(1, len(m.lods)):
                    if BME.find_object_by_name(m.lods[li].blender_obj_name or f"{m.name}_LOD{li}") is None:
                        d0 = next((d for n_, (o_, d) in original_data.items() if o_ is o0), o0.data)
                        t = scene_sync.make_lod_object(o0, d0, f"{m.name}_LOD{li}", li)
                        was_ = t.data
                        BME._triangulate_object(t, compute_normals=context.scene.SWOMT.compute_normals_on_export)
                        if t.data is not was_ and was_.users == 0:
                            bpy.data.meshes.remove(was_)
                        scene_sync.to_export_space(t, asset)
                        m.lods[li].blender_obj_name = t.name
                        lod_fill.append((t, m.lods[li]))
        except BaseException:
            _restore_export_swaps(original_data, lod_fill)
            raise
        if lod_fill:
            scene_lines.append("LODs made from LOD0 for " + ", ".join(sorted({f"{l.parent_mesh.name} LOD{l.index}" for t, l in lod_fill}))
                               + " (no such LOD in the scene)")

        # Export each LOD level in order (0 -> 3). After the first pass has
        # written mod_file, subsequent passes read from it so each LOD level
        # accumulates on top of the previous one.
        exported_any = False
        exported_meshes = set()
        current_src = None  # None -> _write_mod_file reads SWOMT.AssetPath
        try:
            for lod_n in range(4):
                edited = {}
                for m in asset.meshes:
                    if len(m.lods) <= lod_n:
                        continue
                    lod = m.lods[lod_n]
                    obj_name = lod.blender_obj_name or f"{m.name}_LOD{lod_n}"
                    obj = BME.find_object_by_name(obj_name)
                    if obj is None:
                        continue
                    edited[m.index] = lod_n
                    exported_meshes.add(m.index)
                if not edited:
                    continue
                try:
                    BME._write_mod_file(edited_lod_index_per_mesh=edited, out_path=mod_file,
                                        src_path=current_src)
                    exported_any = True
                    current_src = mod_file
                except Exception as e:
                    self._rep.report({'ERROR'}, f"Export LOD{lod_n} failed: {e}")
                    return {'CANCELLED'}
        finally:
            # (the LOD objects made here stay until the paired .mcloth is written: its rows for those
            # LODs are worked out from them. ExportAllLODs.execute removes them)
            _lod_temps.extend(lod_fill)
            # Always restore every object's original mesh data so the user's mesh is untouched
            for obj_name, (obj, orig_data) in original_data.items():
                export_data = obj.data
                obj.data = orig_data
                if export_data != orig_data:
                    bpy.data.meshes.remove(export_data)

        if not exported_any:
            if not (scene_lines or new_groups or scene_sync.export_skip):
                self._rep.report({'WARNING'}, "No LOD objects found in scene to export.")
                return {'CANCELLED'}
            # nothing in the scene differs from the model: the file is written as it is
            BME._write_mod_file(edited_lod_index_per_mesh={}, out_path=mod_file)

        # Apply header-level patches once after all LODs are written
        for mesh in asset.meshes:
            BME._apply_header_patches(mod_file, mesh, asset, operator=self._rep)

        if widened:
            try:
                scene_sync.write_uv_divisors(mod_file, widened)
            except Exception as e:
                import traceback; traceback.print_exc()
                self._rep.report({'ERROR'}, f"UV scale not written: {e}")
        # New mesh objects -> new meshes of the model
        if new_groups:
            try:
                scene_lines += scene_sync.add_new_meshes(context, mod_file, operator=self._rep)
            except Exception as e:
                import traceback; traceback.print_exc()
                self._rep.report({'ERROR'}, f"Adding new meshes failed: {e}")
        try:
            scene_sync.finish_created(asset, mod_file)
            scene_lines += scene_sync.refresh_changed(asset, mod_file, exported_meshes)
        except Exception as e:
            print(f"[AFoPMT] {e}")
        try:
            scene_sync.write_totals(mod_file, set(exported_meshes))
        except Exception as e:
            print(f"[AFoPMT] header totals: {e}")
        try:
            scene_sync.write_colour_values(mod_file, set(exported_meshes))
        except Exception as e:
            print(f"[AFoPMT] header colour values: {e}")
        try:
            _sw_idx = set(exported_meshes) | {m.index for m in asset.meshes
                                              if m.name in scene_sync.created_meshes(asset) or m.name in scene_sync.added_templates}
            _sw = scene_sync.write_lod_switch_values(mod_file, _sw_idx, _before)
            if _sw:
                scene_lines.append(f"LOD switch values follow the new size of {len(_sw)} mesh(es)")
        except Exception as e:
            print(f"[AFoPMT] LOD switch values: {e}")
        # Cluster data describes the geometry (and carries a copy of the skin weights the game
        # deforms with), so it is rebuilt for every mesh that was written. If that fails, or the
        # setting is off, those meshes are made plain LOD meshes instead (old behaviour).
        # removed meshes keep their slot but lose their faces (as the upstream tool now removes them)
        try:
            # (a mesh removed by an older version still has its collapsed faces: it is made faceless
            # when this export writes something anyway - an export of an untouched scene stays a copy)
            _wrote = bool(exported_any or scene_lines or new_groups)
            gone = scene_sync.make_faceless(mod_file, [m.index for m in asset.meshes
                                                       if m.zeroed_out_in_session or (m.zeroed_out_in_mmb and _wrote)])
            if gone:
                scene_lines.append(f"{len(gone)} removed mesh(es) made faceless")
        except Exception as e:
            import traceback; traceback.print_exc()
            self._rep.report({'WARNING'}, f"Removed meshes keep their (collapsed) faces: {e}")
        try:
            wide = scene_sync.fix_index_width(mod_file, tight=set(exported_meshes))
            if wide:
                scene_lines.append(f"{len(wide)} mesh(es): LOD data re-laid on the game's alignment")
        except Exception as e:
            import traceback; traceback.print_exc()
            self._rep.report({'WARNING'}, f"LOD data layout not checked: {e}")
        try:
            idx = set(exported_meshes) | {m.index for m in asset.meshes
                                          if m.name in scene_sync.created_meshes(asset) or m.name in scene_sync.added_templates}
            done = False
            if True:
                try:
                    rebuilt, plain = scene_sync.rebuild_cluster_data(mod_file, idx)
                    done = True
                    if rebuilt:
                        scene_lines.append(f"cluster data rebuilt for {len(rebuilt)} mesh(es)")
                    if plain:
                        scene_lines.append(f"{len(plain)} mesh(es) written as plain LOD meshes")
                except Exception as e:
                    import traceback; traceback.print_exc()
                    self._rep.report({'WARNING'}, f"Cluster data not rebuilt ({e}); writing plain LOD meshes instead")
            if not done:
                plain = scene_sync.drop_cluster_data(mod_file, idx)
                if plain:
                    scene_lines.append(f"{len(plain)} mesh(es) written as plain LOD meshes (their old cluster data removed)")
        except Exception as e:
            import traceback; traceback.print_exc()
            self._rep.report({'WARNING'}, f"Cluster data not updated: {e}")
        if scene_lines:
            print("[AFoPMT] " + " | ".join(scene_lines))
            self._rep.report({'INFO'}, " | ".join(scene_lines)[:400])

        # Rewrite the paired .mcloth (if any) so the cloth vertex mapping matches this export
        try:
            _cloth_written = any(asset.meshes[i].name.endswith(('_CLOTH_RENDER', '_CLOTH_SIM'))
                                 for i in exported_meshes if i < len(asset.meshes))
            _src_cloth = None
            if not _cloth_written and not SWOMT.force_cloth_recook:
                from .upstream.formats import mcloth as _mc
                _src_cloth = _mc.source_path(ident)
            _dst_cloth = os.path.splitext(mod_file)[0] + '.mcloth'
            if _src_cloth:
                # no cloth mesh was written: the cloth file is the model's own, byte for byte
                if os.path.normcase(os.path.abspath(_dst_cloth)) != os.path.normcase(os.path.abspath(_src_cloth)):
                    _backup(_dst_cloth)
                    shutil.copyfile(_src_cloth, _dst_cloth)
            else:
                _backup(_dst_cloth)
                _export_mcloth_for_asset(mod_file, operator=self._rep)
        except Exception as e:
            import traceback; traceback.print_exc()
            self._rep.report({'ERROR'}, f"The model was written, but its .mcloth was NOT updated ({e}): the cloth "
                                   f"will not match the model until that is fixed")

        if renames:
            try:
                scene_sync.write_renames(mod_file, renames)
            except Exception as e:
                import traceback; traceback.print_exc()
                self._rep.report({'ERROR'}, f"Mesh rename not written: {e}")

        # Apply staged file rename
        if asset.pending_file_rename_new:
            new_file = str(Path(mod_file).parent / (asset.pending_file_rename_new + '.mmb'))
            try:
                os.replace(mod_file, new_file)
                _mc_out = os.path.splitext(mod_file)[0] + '.mcloth'
                if os.path.isfile(_mc_out):
                    os.replace(_mc_out, os.path.splitext(new_file)[0] + '.mcloth')
            except Exception as e:
                self._rep.report({'ERROR'}, f"Failed to rename mod file: {e}")
                return {'FINISHED'}
            self._drop_deleted(new_file)
            try:
                for _ln in _write_version(context, new_file, self._rep):
                    self._rep.report({'INFO'}, _ln[:400])
                _id = scene_sync.write_file_id(new_file, _id_ref, have_original=_have_original)
                if _id:
                    self._rep.report({'INFO'}, ("New file ID %s (was %s): its shape changed, so the game no longer pairs it "
                                                 "with the baked lighting data made for the original" if _have_original else
                                                 "New file ID %s (was %s): without the game's copy to compare with (From the "
                                                 "game) an edited model can't be told from the game's own, so it always gets "
                                                 "an ID of its own and the game doesn't pair it with the original's baked "
                                                 "lighting data") % (_id[1], _id[0]))
            except Exception as e:
                self._rep.report({'ERROR'}, f"The export's last step (version, file ID) failed: {e}")
                return {'CANCELLED'}
            graph_ui.after_export(context, graph_snapshot, new_file, self._rep)
            del scene_sync.last_dropped[:]
            del scene_sync.last_removed_bones[:]
            del scene_sync.last_skeleton_change[:]
            SWOMT.AssetPath = new_file
            self._rep.report({'INFO'}, f"Exported -> {os.path.basename(new_file)}")
        else:
            self._drop_deleted(mod_file)
            try:
                for _ln in _write_version(context, mod_file, self._rep):
                    self._rep.report({'INFO'}, _ln[:400])
                _id = scene_sync.write_file_id(mod_file, _id_ref, have_original=_have_original)
                if _id:
                    self._rep.report({'INFO'}, ("New file ID %s (was %s): its shape changed, so the game no longer pairs it "
                                                 "with the baked lighting data made for the original" if _have_original else
                                                 "New file ID %s (was %s): without the game's copy to compare with (From the "
                                                 "game) an edited model can't be told from the game's own, so it always gets "
                                                 "an ID of its own and the game doesn't pair it with the original's baked "
                                                 "lighting data") % (_id[1], _id[0]))
            except Exception as e:
                self._rep.report({'ERROR'}, f"The export's last step (version, file ID) failed: {e}")
                return {'CANCELLED'}
            graph_ui.after_export(context, graph_snapshot, mod_file, self._rep)
            del scene_sync.last_dropped[:]
            del scene_sync.last_removed_bones[:]
            del scene_sync.last_skeleton_change[:]
            _follow_collection(mod_file)
            SWOMT.AssetPath = mod_file

        return {'FINISHED'}

    def _drop_deleted(self, path):
        """The model holds the scene's meshes and no others (see scene_sync.drop_deleted)."""
        from . import scene_sync
        try:
            lines = scene_sync.drop_deleted(asset, path)
            if lines:
                print("[AFoPMT] " + " | ".join(lines))
                self._rep.report({'INFO'}, " | ".join(lines)[:400])
        except Exception as e:
            import traceback; traceback.print_exc()
            self._rep.report({'WARNING'}, f"Meshes deleted from the scene stay in the model as empty meshes: {e}")

# FILE > IMPORT / EXPORT #
from bpy_extras.io_utils import ImportHelper, ExportHelper


class ImportAFoPModel(bpy.types.Operator, ImportHelper):
    """Import an Avatar: Frontiers of Pandora model (.mmb): loads it and brings its meshes into the scene"""
    bl_idname = "import_scene.afop_mmb"
    bl_label = "Import AFoP Model"
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = ".mmb"
    filter_glob: bpy.props.StringProperty(default="*.mmb;*.mmb.bak", options={'HIDDEN'})
    materials: bpy.props.BoolProperty(
        name="Load materials and textures", default=True, options={'SKIP_SAVE'},
        description="After importing, find the model's graph object - the linked one, the loose game files "
                    "near the model, the game itself when 'From the game' is set up - and build its "
                    "materials, with their textures (what Find and Load Materials does)")

    link_graph: bpy.props.BoolProperty(
        name="Load its graph object", default=True,
        description="After importing, find the model's graph object and load it in the Graph Objects "
                    "section, ready for Update (when no graph is loaded for this model already). Nothing "
                    "is written until you press Update or export")

    def draw(self, context):
        self.layout.prop(self, "materials")
        from . import features
        if features.on("graph"):
            self.layout.prop(self, "link_graph")
        else:
            self.layout.label(text="Graph objects are off: none is linked", icon="NODETREE")

    def execute(self, context):
        # LOD0 of every mesh comes in (a removed mesh as an empty object); the other LODs are the
        # tool's business: an export makes them from LOD0 where they have to follow
        if not os.path.isfile(self.filepath):
            self.report({'ERROR'}, "No .mmb selected.")
            return {'CANCELLED'}
        prev = context.scene.SWOMT.AssetPath
        context.scene.SWOMT.AssetPath = self.filepath
        if asset is None or _asset_source != _norm(self.filepath):
            why = _load_error[1] if _load_error and _load_error[0] == _norm(self.filepath) else "it isn't a model this tool can read"
            if prev and _norm(prev) != _norm(self.filepath):
                context.scene.SWOMT.AssetPath = prev   # (the model loaded before, with its own path, stays current)
            self.report({'ERROR'}, f"Couldn't read {os.path.basename(self.filepath)} ({why}): nothing was imported.")
            return {'CANCELLED'}
        try:                                   # (every model is written as the latest version unless chosen otherwise)
            from . import mmb_version as _MVi
            context.scene.SWOMT.export_version = str(_MVi.LATEST)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] export version not reset: {e}")
        from . import scene_sync
        n = scene_sync.import_missing_lod0(context)
        msg = f"{asset.name}: {n} mesh(es) brought into the scene" if n else f"{asset.name}: every mesh is already in the scene"
        from . import features
        if self.link_graph and features.on("graph"):
            try:
                from . import graph_ui
                _gl = graph_ui.auto_link(context, self.filepath)
                if _gl:
                    msg += " | " + " | ".join(_gl)
            except Exception as e:
                print(f"[AFoPMT] graph object not loaded: {e}")
        try:                                   # (its animations are listed when the Animations section is
            from . import anim_io              # opened - not here: importing a model does nothing with them)
            anim_io.anims_for_new_model(context)
        except Exception as e:
            print(f"[AFoPMT] animation list not cleared: {e}")
        if self.materials:
            try:
                from . import extras_ui
                extras_ui._found_graphs.clear()   # (looked for afresh, as Find and Load Materials does:
                extras_ui._dir_cache.clear()      # nothing an earlier look found or missed is reused)
                _n, _lines = extras_ui.auto_materials(context, self.filepath)
                msg += " | " + " | ".join(_lines)
                print("[AFoPMT] " + " | ".join(_lines))
            except Exception as e:
                import traceback
                traceback.print_exc()
                msg += f" | materials not built: {e}"
        self.report({'INFO'}, msg[:400])
        return {'FINISHED'}


def _anim_section_opened(props, context):
    """The Animations section opened: this skeleton's animations are found (once per model)."""
    from . import features
    if getattr(props, "sec_anim", False) and features.on("anim"):
        try:
            from . import anim_io
            anim_io.find_when_opened(context)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] animations not looked for: {e}")


class ExportAFoPModel(bpy.types.Operator, ExportHelper, ExportAllLODs):
    """Export the scene as an Avatar: Frontiers of Pandora model (.mmb). Works with or without a model
    loaded: with one, it is the base (its meshes, skeleton and formats); without, the model is built
    from the scene"""
    bl_idname = "export_scene.afop_mmb"
    bl_label = "Export AFoP Model"
    bl_options = {'REGISTER'}

    filename_ext = ".mmb"
    filter_glob: bpy.props.StringProperty(default="*.mmb", options={'HIDDEN'})

    # (not in the dialog: the pre-export Check runs the export this way - every file listed, then put back)
    preview_only: bpy.props.BoolProperty(
        name="Preview files only", options={'HIDDEN', 'SKIP_SAVE'},
        description="Run the export to list every file it would make, replace or remove, then put every "
                    "file back as it was")
    @classmethod
    def poll(cls, context):
        return any(o.type == 'MESH' for o in context.scene.objects)

    def draw(self, context):
        SWOMT = context.scene.SWOMT
        layout = self.layout
        from . import features
        if asset is None:
            layout.label(text="No model loaded: one is built from the scene.", icon="INFO")
        else:
            layout.label(text=f"Model: {asset.name}", icon="MESH_DATA")
            if SWOMT.keep_original_names:
                layout.label(text="Written as <name>_MOD; the original")
                layout.label(text="keeps its name (More options)")
            else:
                layout.label(text="The file is replaced; what it replaces")
                layout.label(text="is kept once as <name>.bak")
        if features.on("graph"):
            if graph_ui.has_links(context):
                layout.label(text="Its graph object is updated too.", icon="NODETREE")
            else:
                try:
                    from . import extras_ui
                    _gp = extras_ui._game()[0]
                except Exception:              # noqa: BLE001
                    _gp = None
                if _gp is None:
                    layout.label(text="No graph object linked: only the .mmb is written.", icon="NODETREE")
        else:
            layout.label(text="Graph objects are off: only the .mmb is written.", icon="NODETREE")
        layout.prop(SWOMT, "export_version")
        head = layout.row()
        head.prop(SWOMT, "export_more_open", text="More options",
                  icon='TRIA_DOWN' if SWOMT.export_more_open else 'TRIA_RIGHT', emboss=False)
        if not SWOMT.export_more_open:
            return
        box = layout.box()
        box.prop(SWOMT, "keep_original_names")
        box.prop(SWOMT, "compute_normals_on_export")
        forced = _vert_count_changed()
        for prop_name in ("export_normals", "export_weights", "export_uvs"):
            prop_row = box.row()
            prop_row.enabled = not forced
            prop_row.prop(SWOMT, prop_name)
            if forced:
                prop_row.label(text="", icon='LOCKED')
        box.prop(SWOMT, "export_vertex_colors")
        box.prop(SWOMT, "export_unchanged")
        if asset is not None and asset.bones:
            box.prop(SWOMT, "pose_as_rest")
        if asset and any(m.name.endswith('_CLOTH_RENDER') for m in asset.meshes):
            box.prop(SWOMT, "cloth_donor_radius")
            box.prop(SWOMT, "force_cloth_recook")
        box.prop(SWOMT, "textures_to_dds")
        box.prop(SWOMT, "texture_brightness")

    def invoke(self, context, event):
        from . import scene_sync
        ensure_asset(context)
        stem = (scene_sync.output_stem(asset) if asset is not None else None)
        if not stem:
            colls = [o.users_collection[0].name for o in context.scene.objects
                     if o.type == 'MESH' and o.users_collection and o.users_collection[0] is not context.scene.collection]
            stem = colls[0] if colls else (Path(bpy.data.filepath).stem if bpy.data.filepath else "model")
        src = context.scene.SWOMT.AssetPath
        folder = os.path.dirname(src) if src and os.path.isfile(src) else (os.path.dirname(bpy.data.filepath) or os.path.expanduser("~"))
        self.filepath = os.path.join(folder, stem + ".mmb")
        if asset is not None and src and os.path.isfile(src):
            # the same file the panel's Export writes: the loaded file with 'Overwrite existing
            # file', else its _MOD copy (or the collection's name when it was renamed)
            self.filepath = _export_path(src, context.scene.SWOMT.overwrite_existing)
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        import tempfile
        from . import scene_sync
        if not any(o.type == 'MESH' for o in context.scene.objects):
            self.report({'ERROR'}, "The scene has no mesh object to export.")
            return {'CANCELLED'}
        _why = ensure_asset(context)           # (the model this scene names, not one loaded for another)
        if _why and "can't be read" in _why:
            self.report({'ERROR'}, f"Not exported: {_why}.")
            return {'CANCELLED'}
        try:
            _src = context.scene.SWOMT.AssetPath
            if asset is not None and (not _src or not os.path.isfile(_src)):
                # the model file the scene was loaded from is gone: the scene still is the model
                self.report({'WARNING'}, f"{os.path.basename(_src) or 'The model file'} is no longer on disk: "
                                         "the model is built from the scene")
                globals()["asset"] = None
            if asset is None:
                scene_sync.prepare_without_model(context, tempfile.mkdtemp(prefix="afop_base_"))
        except ValueError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        if _real_of_bak(self.filepath) != self.filepath:
            self.report({'ERROR'}, f"Not exported: {os.path.basename(self.filepath)} is a backup the tool keeps, and is "
                                   f"never written. Export to {os.path.basename(_real_of_bak(self.filepath))} instead.")
            return {'CANCELLED'}
        target = bpy.path.ensure_ext(self.filepath, ".mmb")
        self._preview = bool(self.preview_only)
        return _export_transaction(self, context, target)


def _draw_export_preview(layout):
    """The last 'Preview files only' export: what it would write, by kind."""
    if not _last_preview:
        return
    sm = _last_preview["summary"]
    b = layout.box()
    r = b.row()
    r.label(text=f"Export preview: {os.path.basename(_last_preview['target'])} (nothing written)", icon="HIDE_OFF")
    r.operator("object.afop_dismiss_preview", text="", icon="X")
    icons = {"new": "ADD", "replaced": "FILE_REFRESH", "removed": "TRASH", "unchanged": "CHECKMARK"}
    for k in ("new", "replaced", "removed", "unchanged"):
        files = sm.get(k) or []
        if not files:
            continue
        b.label(text=f"{len(files)} {k}", icon=icons[k])
        if k != "unchanged":
            col = b.column(align=True)
            for p in files[:8]:
                col.label(text="    " + (os.path.basename(os.path.dirname(p)) + "/" + os.path.basename(p)))
            if len(files) > 8:
                col.label(text=f"    ... and {len(files) - 8} more (all in the console)")


class DismissExportPreview(bpy.types.Operator):
    """Hide the export preview"""
    bl_idname = "object.afop_dismiss_preview"
    bl_label = "Dismiss Preview"

    def execute(self, context):
        _last_preview.clear()
        return {'FINISHED'}


def _draw_unfinished_exports(layout):
    """An export Blender didn't finish (it closed or crashed part-way): its files, and the choice."""
    try:
        from . import txn as TX
        left = TX.pending(_journal_root())
    except Exception:                          # noqa: BLE001
        return
    import time as _t
    for j in left[:3]:
        b = layout.box()
        b.alert = True
        b.label(text=f"An export didn't finish ({j['label']}, {_t.strftime('%d %b %H:%M', _t.localtime(j['started']))})",
                icon="ERROR")
        b.label(text=f"{len(j['files'])} file(s) were changed before it stopped:")
        for p in j["files"][:5]:
            b.label(text="   " + os.path.basename(p))
        if len(j["files"]) > 5:
            b.label(text=f"   ... and {len(j['files']) - 5} more")
        r = b.row(align=True)
        op = r.operator("object.afop_finish_export", text="Put them back", icon="LOOP_BACK")
        op.jid, op.restore = j["id"], True
        op = r.operator("object.afop_finish_export", text="Keep them", icon="CHECKMARK")
        op.jid, op.restore = j["id"], False


class FinishUnfinishedExport(bpy.types.Operator):
    """An export that didn't finish: put back every file it had changed (as before it started), or keep them as they are"""
    bl_idname = "object.afop_finish_export"
    bl_label = "Finish Interrupted Export"
    jid: bpy.props.StringProperty(options={'HIDDEN'})
    restore: bpy.props.BoolProperty(default=True, options={'HIDDEN'})

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        from . import txn as TX
        j = next((x for x in TX.pending(_journal_root()) if x["id"] == self.jid), None)
        if j is None:
            return {'CANCELLED'}
        bad = TX.recover(_journal_root(), self.jid, restore=self.restore)
        if bad:
            self.report({'ERROR'}, "Couldn't put back: " + ", ".join(os.path.basename(b) for b in bad[:4]))
            return {'CANCELLED'}
        for p in j["files"]:
            if p.lower().endswith(".mgraphobject"):
                graph_ui.forget_graph(p)
        global _asset_source
        _asset_source = None
        ensure_asset(context)
        self.report({'INFO'}, f"{len(j['files'])} file(s) put back as they were" if self.restore
                    else "The interrupted export's files are kept as they are")
        return {'FINISHED'}


def _journal_root():
    """Where unfinished exports' journals live (Blender's user config folder)."""
    return os.path.join(os.path.dirname(graph_ui._memory_file()), "afop_export_journal")


def _journal_include(target):
    """The export's own folder is watched even inside the temp folder (whose scratch files the journal
    leaves out): a model kept there is still put back on failure, and written as _MOD when asked."""
    import tempfile
    d = os.path.dirname(os.path.abspath(target))
    tmp = os.path.abspath(tempfile.gettempdir())
    if os.path.normcase(d) == os.path.normcase(tmp):
        return []
    out = [d]
    try:
        root = _GP_out_root(target)
        if root and os.path.normcase(os.path.abspath(root)) != os.path.normcase(tmp):
            out.append(root)
    except Exception:                          # noqa: BLE001
        pass
    return out


def _GP_out_root(target):
    d = os.path.dirname(os.path.abspath(target))
    while d and d != os.path.dirname(d):       # (the loose-file tree the model sits in: blue/, dlc1/...)
        if os.path.basename(d).lower() in ("blue", "snowdrop", "dlc1", "dlc2", "dlc3", "rogue"):
            return os.path.dirname(d)
        d = os.path.dirname(d)
    return None


def _journal_exclude():
    import tempfile
    out = [tempfile.gettempdir(), _journal_root(), os.path.dirname(graph_ui._memory_file())]
    try:
        from . import game_pull as _GP
        if _GP.INDEX_DIR[0]:
            out.append(_GP.INDEX_DIR[0])
    except Exception:                          # noqa: BLE001
        pass
    return out


class _Reporter:
    """Passes an operator's reports on to Blender, keeping the errors: an export that reported an
    error isn't kept."""
    def __init__(self, op, errors, report=None):
        self.op, self.errors = op, errors
        self._report = report or op.report

    def report(self, level, msg):
        if 'ERROR' in level:
            self.errors.append(msg)
        return self._report(level, msg)


def _capturing(report):
    """An operator's report that also gives every report to Check for Game while it runs (Blender's
    own report can't be replaced on the operator)."""
    def rep(level, msg):
        if _check_capture is not None:
            _check_capture.append((sorted(level)[0] if level else "INFO", msg))
        return report(level, msg)
    return rep


_check_capture = None


def _validate_export(touched, model_path):
    """The export's outputs, read again from disk as the game's files: the model (every mesh's
    positions), each graph object and cloth file it wrote. -> None, or what is wrong."""
    try:
        _read_model(model_path)
        graph_ui.model_state(model_path)
    except Exception as e:                     # noqa: BLE001
        return f"the exported model doesn't read back ({e})"
    for p in touched:
        if not os.path.isfile(p) or p.lower().endswith((".bak", ".tmp")):
            continue
        low = p.lower()
        try:
            if low.endswith(".mgraphobject"):
                from . import mgraph as _MG
                _MG.GraphFile(p)
            elif low.endswith(".mcloth"):
                from .upstream.formats import mcloth as _mc
                with open(p, "rb") as fh:
                    d = fh.read()
                _mc.parse_streams(d)
                _mc.parse_blocks(d)
        except Exception as e:                 # noqa: BLE001
            return f"{os.path.basename(p)} doesn't read back ({e})"
    return None


def _mod_name(path):
    """<stem>_MOD<ext> (a file already named _MOD: itself)."""
    stem, ext = os.path.splitext(path)
    if _MOD_SUFFIX_RE.match(os.path.basename(stem)):
        return path
    return stem + "_MOD" + ext


def _apply_mod_names(t, context):
    """'Write new files as _MOD': every file the finished export replaced goes to <name>_MOD and gets its
    original back; files it removed are put back; the .bak copies it made are removed. A file already
    named _MOD is the mod itself and keeps what was written. Runs inside the export's transaction, so
    an error puts everything back. -> {original path: _MOD path}."""
    sm = t.summary()
    backups = {e["path"]: e["backup"] for e in t.entries}
    moved = {}
    for p in sm["replaced"]:
        if p.lower().endswith(".bak"):
            continue
        q = _mod_name(p)
        if q == p:
            continue
        with open(p, "rb") as fh:
            new = fh.read()
        with open(q, "wb") as fh:
            fh.write(new)
        shutil.copyfile(backups[p], p)
        moved[p] = q
    for p in sm["removed"]:
        if backups.get(p) and not p.lower().endswith(".bak"):
            shutil.copyfile(backups[p], p)
    for p in sm["new"]:
        if p.lower().endswith(".bak"):
            os.remove(p)
    sw = context.scene.SWOMT
    cur = _norm(sw.AssetPath)
    for p, q in moved.items():
        if _norm(p) == cur:
            sw.AssetPath = q                   # (the model loaded from now on is the _MOD one)
            break
    return moved


def _export_transaction(op, context, target):
    """An export, all or nothing. Every file it changes (the model, its cloth, graph objects,
    textures, .bak copies) is noted in a journal first; the export is kept only if it finished,
    reported no error, and its files read back. Otherwise every file is put back as it was.
    Exporting under another name copies the loaded model there and exports that copy in place: the
    loaded model's file is never written."""
    global _export_target
    from . import txn as TX
    from . import scene_sync
    sw = context.scene.SWOMT
    left = TX.pending(_journal_root())
    if left:
        _capturing(op.report)({'ERROR'}, "An earlier export didn't finish: restore or keep its files in the panel "
                             "(AFoP Mesh Tool, top) before exporting again.")
        return {'CANCELLED'}
    prev_path = sw.AssetPath
    errors = []
    real_report = _capturing(op.report)
    op._rep = _Reporter(op, errors, real_report)   # (the export reports through this: errors kept, all seen by the check)
    op._orig_src, op._marks = None, None
    preview = bool(getattr(op, "_preview", False))
    t = TX.Transaction(_journal_root(), ("preview " if preview else "export ") + os.path.basename(target),
                       exclude=_journal_exclude(), include=_journal_include(target))
    t._links = _links_snapshot(context)        # (the graph list as it was: put back if the export is undone)
    t._staged = _staged_state(asset)           # (what the tools staged: put back if the model is read again)
    r = {'CANCELLED'}
    _export_target = target
    if _real_of_bak(target) != target:
        real_report({'ERROR'}, f"Not exported: {os.path.basename(target)} is a backup the tool keeps, and is never "
                             f"written. Export to {os.path.basename(_real_of_bak(target))} instead.")
        return {'CANCELLED'}
    target_was = os.path.isfile(target)        # (a file there before: the export replaces it and keeps a .bak)
    bak_was = os.path.isfile(target + ".bak")
    graph_ui.export_target_was[0] = target_was
    try:
        with t:
            src = sw.AssetPath
            if asset is not None and src and os.path.isfile(src) and _norm(src) != _norm(target):
                _backup(target)                # (a file already there: its first version kept, as always)
                shutil.copyfile(src, target)   # (the loaded model's bytes: everything read so far still fits)
                sw["AssetPath"] = target       # (no reload: the same model, at the new name)
                globals()["_asset_source"] = _norm(target)
                op._orig_src = src
            r = op._export_scene(context)
            if r == {'FINISHED'} and sw.pose_as_rest:
                if ExportPosedBoneMatrices.poll(context):
                    _export_target = sw.AssetPath           # (onto the file just written)
                    bpy.ops.object.export_posed_bone_matrices()
                else:
                    real_report({'WARNING'}, "Pose not written: the model's armature isn't in the scene")
            why = None
            if r == {'FINISHED'} and errors:
                why = errors[0]
            elif r == {'FINISHED'}:
                why = _validate_export(t.touched(), sw.AssetPath)
            elif not errors:
                why = "the export stopped"
            else:
                why = errors[0]
            if r == {'FINISHED'} and why is None and preview:
                sm = t.summary()
                if sw.keep_original_names:     # (what 'Write new files as _MOD' would make of it)
                    rep_ = [p for p in sm["replaced"] if not p.lower().endswith(".bak")]
                    sm["new"] = [p for p in sm["new"] if not p.lower().endswith(".bak")] + \
                        [_mod_name(p) for p in rep_ if _mod_name(p) != p]
                    sm["replaced"] = [p for p in rep_ if _mod_name(p) == p]
                    sm["unchanged"] = sm["unchanged"] + sm["removed"]
                    sm["removed"] = []
                touched = t.touched()
                bad = t.rollback()
                _after_undo(context, t, prev_path, touched)
                _last_preview.clear()
                _last_preview.update(target=target, summary=sm, failed=bad, when=__import__("time").time())
                if graph_ui._last_log:          # (what the graph update would do - not done)
                    graph_ui._last_log = ["PREVIEW ONLY - nothing below was written:"] + graph_ui._last_log[:11]
                _report_files(sm, None, heading="the export would write")
                parts = [f"{len(sm[k])} {k}" for k in ("new", "replaced", "removed", "unchanged") if sm[k]]
                if bad:
                    real_report({'ERROR'}, f"Preview: {len(bad)} file(s) couldn't be put back - restore them "
                                           "from the panel")
                else:
                    real_report({'INFO'}, f"Preview of exporting {os.path.basename(target)}: "
                                          + (", ".join(parts) or "no files") + ". Nothing was written "
                                          "(the list is in the panel and the console)")
                return {'FINISHED'}
            if r == {'FINISHED'} and why is None and sw.keep_original_names:
                try:
                    _moved = _apply_mod_names(t, context)
                    if _moved:
                        print("[AFoPMT] written as _MOD: " + ", ".join(os.path.basename(q) for q in _moved.values()))
                except Exception as e:         # noqa: BLE001
                    import traceback
                    traceback.print_exc()
                    why = f"the _MOD files couldn't be written ({e})"
            if r == {'FINISHED'} and why is None:
                if not target_was and not bak_was and os.path.isfile(target + ".bak"):
                    try:                       # (a new file replaces nothing: no .bak of the export's own
                        os.remove(target + ".bak")   # first step - a model built from the scene, a copy)
                    except OSError as e:
                        print(f"[AFoPMT] {e}")
                _report_files(t.summary(), real_report)
                t.commit()
                if op._marks:
                    try:
                        scene_sync.mark_exported(op._marks[0], sw.AssetPath, op._marks[1])
                    except Exception as e:     # noqa: BLE001
                        print(f"[AFoPMT] {e}")
                return r
            _undo_export(context, t, prev_path, why, real_report)
            return {'CANCELLED'}
    except Exception as e:                     # noqa: BLE001
        import traceback
        traceback.print_exc()
        if not t.closed:
            _undo_export(context, t, prev_path, str(e), real_report)
        else:                                  # (the journal already put the files back)
            _after_undo(context, t, prev_path)
            real_report({'ERROR'}, f"Nothing was exported: {e}. Every file is as it was before.")
        return {'CANCELLED'}
    finally:
        _export_target = None


_last_preview = {}          # (the last "Preview files only" run: shown in the panel)


def _links_snapshot(context):
    """The graph list (each link's file, tick, status and stand-in) and the model it is for."""
    try:
        gs = graph_ui._gs(context)
        return {"model": gs.model, "index": gs.link_index,
                "links": [(l.path, l.enabled, l.status, l.stands_for) for l in gs.links]}
    except Exception:                          # noqa: BLE001
        return None


def _links_restore(context, snap):
    if not snap:
        return
    try:
        gs = graph_ui._gs(context)
        was, graph_ui._restoring[0] = graph_ui._restoring[0], True
        try:
            gs.links.clear()
            for path, enabled, status, stands in snap["links"]:
                l = gs.links.add()
                l.path, l.enabled, l.status, l.stands_for = path, enabled, status, stands
            gs.model = snap["model"]
            gs.link_index = min(snap["index"], max(0, len(gs.links) - 1))
        finally:
            graph_ui._restoring[0] = was
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] graph list not put back: {e}")


def _report_files(sm, report, heading="export wrote"):
    """Every file the export wrote, by what happened to it: in the console in full, counted in the
    report."""
    parts = [f"{len(sm[k])} {k}" for k in ("new", "replaced", "unchanged", "removed") if sm[k]]
    if not parts:
        return
    print(f"[AFoPMT] {heading}:")
    for k in ("new", "replaced", "removed", "unchanged"):
        for p in sm[k]:
            print(f"    {k:9} {p}")
    if report is None:
        return
    try:
        report({'INFO'}, "Files: " + ", ".join(parts) + " (each one listed in the console)")
    except Exception:                          # noqa: BLE001
        pass


def _undo_export(context, t, prev_path, why, report):
    touched = t.touched()
    bad = t.rollback()
    _after_undo(context, t, prev_path, touched)
    if bad:
        report({'ERROR'}, f"Export undone ({why}), but {len(bad)} file(s) couldn't be put back: "
                          + ", ".join(os.path.basename(b) for b in bad[:4]) + " - restore them from the panel")
    else:
        report({'ERROR'}, f"Nothing was exported: {why}. Every file is as it was before "
                          f"({len(touched)} file(s) put back).")


_STAGED_MESH = ("pending_rename_new", "zeroed_out_in_session", "pending_bone_remaps", "pending_bone_additions")


def _staged_state(a):
    """What the panel's tools staged on the loaded model for the next export (a mesh renamed or
    removed, bone slots added or pointed elsewhere, the file renamed) - kept only in memory."""
    if a is None:
        return None
    import copy
    meshes = []
    for m in a.meshes:
        d = {k: copy.deepcopy(getattr(m, k, None)) for k in _STAGED_MESH}
        if getattr(m, "pending_bone_remaps", None) or getattr(m, "pending_bone_additions", None):
            d["mesh_bones"] = copy.deepcopy(m.mesh_bones)
        if getattr(m, "pending_rename_new", ""):   # (a staged rename also renamed the mesh)
            d["name"] = m.name
        # (which objects in the scene are its LODs: an object whose name isn't '<mesh>_LOD<n>' - a
        # '.001' Blender added - would otherwise be taken for a mesh deleted from the scene)
        d["_lod_objects"] = [l.blender_obj_name for l in m.lods]
        meshes.append((m.name, d))
    return {"meshes": meshes,
            "file": (getattr(a, "pending_file_rename_old", ""), getattr(a, "pending_file_rename_new", ""))}


def _restage(a, st):
    """Puts staged changes back on the model read again after a preview or an undone export (the
    same file, put back as it was: the same meshes in the same order)."""
    if a is None or not st or len(a.meshes) != len(st["meshes"]):
        return False
    for m, (_nm, d) in zip(a.meshes, st["meshes"]):
        for k, v in d.items():
            if k == "_lod_objects":
                for lod, n in zip(m.lods, v):
                    lod.blender_obj_name = n
            else:
                setattr(m, k, v)
    a.pending_file_rename_old, a.pending_file_rename_new = st["file"]
    return True


def _after_undo(context, t, prev_path, touched=None):
    """After the files are put back: the model loaded again from its (restored) file, and graph
    objects the export had changed in memory read again from disk. What the tools had staged for
    the next export is put back on it."""
    global _asset_source
    for p in touched or t.touched():
        if p.lower().endswith(".mgraphobject"):
            try:
                graph_ui.forget_graph(p)
            except Exception:                  # noqa: BLE001
                pass
    try:
        context.scene.SWOMT["AssetPath"] = prev_path or ""
        _asset_source = None
        ensure_asset(context)
        if getattr(t, "_staged", None) is not None and not _restage(asset, t._staged):
            print("[AFoPMT] the changes staged for the next export couldn't be put back on the model")
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")
    _links_restore(context, getattr(t, "_links", None))


def _menu_import(self, context):
    self.layout.operator(ImportAFoPModel.bl_idname, text="AFoP Model (.mmb)")


def _menu_export(self, context):
    self.layout.operator(ExportAFoPModel.bl_idname, text="AFoP Model (.mmb)")


def _draw_check(layout, context):
    try:
        from . import preflight
        preflight.draw(layout, context)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] {e}")


def _graph_note(context):
    """The graph section's title says what is linked, so it needn't be opened to know."""
    try:
        from . import features
        if not features.on("graph"):
            return ""
        gs = graph_ui._gs(context)
        on = [l for l in gs.links if l.enabled]
        if not on:
            return ""
        return ": " + os.path.basename(on[0].path) + (f" (+{len(on) - 1})" if len(on) > 1 else "")
    except Exception:                          # noqa: BLE001
        return ""


# PANELS #
class SWOMTPanel(bpy.types.Panel):
    """Everything of the AFoP Mesh Tool in one panel (Scene properties), in sections"""
    bl_label = "AFoP Mesh Tool"
    bl_idname = "OBJECT_PT_swomtpanel"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"

    @staticmethod
    def _section(layout, settings, prop, title, icon, feature=None, needs_model=False, note=""):
        """A titled box that opens and closes. `feature`: the tickbox before the title switches the
        section (and the work it does by itself) on and off - off, only the title row is shown.
        `needs_model`: with no model loaded it stays closed and says so.
        -> the box to draw in, or None while it is closed."""
        from . import features
        box = layout.box()
        row = box.row(align=False)
        on = True
        if feature:
            on = features.on(feature)
            row.prop(bpy.context.window_manager, "amt_feat_" + feature, text="")
        waiting = needs_model and asset is None
        head = row.row()
        head.active = on and not waiting
        is_open = getattr(settings, prop) and on and not waiting
        if on and not waiting:
            head.prop(settings, prop, text="", icon='TRIA_DOWN' if is_open else 'TRIA_RIGHT', emboss=False)
        head.label(text=title + (note if on else "") + ("  (import a model first)" if on and waiting else ""), icon=icon)
        return box if is_open else None

    def draw(self, context):
        SWOMT = context.scene.SWOMT
        layout = self.layout
        _draw_unfinished_exports(layout)
        _draw_export_preview(layout)

        # ---- model ---------------------------------------------------------------------------------
        box = layout.box()
        if asset is None:
            box.label(text="No model loaded", icon="MESH_DATA")
            if any(o.type == 'MESH' for o in context.scene.objects):
                ex = box.row()
                ex.operator(ExportAFoPModel.bl_idname, text="Export the Scene as a Model (.mmb)...", icon="EXPORT")
                _draw_check(box, context)
        else:
            box.label(text=f"Model: {asset.name}", icon="MESH_DATA")
            n_gone = sum(1 for m in asset.meshes if m.zeroed_out_in_mmb or m.zeroed_out_in_session)
            box.label(text=f"{len(asset.meshes)} meshes" + (f" ({n_gone} removed)" if n_gone else "")
                      + (f", {len(asset.bones)} bones" if asset.bones else ""))
            _src = SWOMT.AssetPath
            if _src and _real_of_bak(_src) != _src:
                box.label(text=f"Opened from its backup: Export writes {os.path.basename(_real_of_bak(_src))}",
                          icon="FILE_BACKUP")
            ex = box.row()
            ex.scale_y = 1.3
            ex.operator(ExportAFoPModel.bl_idname, text="Export Model (.mmb)...", icon="EXPORT")
            box.label(text="Writes the scene over the model; the first original is kept as .bak.")
            _draw_check(box, context)
            if _vert_count_changed():
                box.label(text="Vertex counts changed: transfer weights from the original mesh", icon='INFO')
        # loading a model: a file, or straight from the game
        try:
            from . import game_ui
            game_ui.draw_load(box, context)
        except Exception as e:
            box.label(text=f"Game files: {e}"[:120], icon="ERROR")

        # ---- graph objects ---------------------------------------------------------------------------
        sec = SWOMTPanel._section(layout, SWOMT, "sec_graph", "Graph object (.mgraphobject)", "NODETREE",
                                  feature="graph", note=_graph_note(context))
        if sec is not None:
            try:
                graph_ui.draw_graph_section(sec, context)
            except Exception as e:
                sec.label(text=f"Graph section: {e}"[:120], icon="ERROR")

        # ---- animations ------------------------------------------------------------------------------
        sec = SWOMTPanel._section(layout, SWOMT, "sec_anim", "Animations (.anim)", "ACTION", feature="anim", needs_model=True)
        if sec is not None:
            try:
                from . import anim_io
                anim_io.draw_anim_section(sec, context)
            except Exception as e:
                sec.label(text=f"Animations: {e}"[:120], icon="ERROR")

        # ---- materials -------------------------------------------------------------------------------
        sec = SWOMTPanel._section(layout, SWOMT, "sec_materials", "Materials and textures", "MATERIAL")
        if sec is not None:
            try:
                from . import extras_ui
                extras_ui.draw_materials(sec, context)
            except Exception as e:
                sec.label(text=f"Materials: {e}"[:120], icon="ERROR")

        # ---- mesh and skeleton tools -----------------------------------------------------------------
        sec = SWOMTPanel._section(layout, SWOMT, "sec_tools", "Mesh and skeleton tools", "TOOL_SETTINGS", feature="tools")
        if sec is not None:
            row = sec.row(align=True)
            row.operator("object.compute_normals", text="Compute Normals", icon="NORMALS_FACE")
            row.operator("object.clear_custom_normals", text="Clear Normals", icon="REMOVE")
            if asset is not None and asset.bones:
                sec.operator("object.merge_skeletons", text="Add bones from another .mmb...", icon="BONE_DATA")

        # ---- dangle physics --------------------------------------------------------------------------
        sec = SWOMTPanel._section(layout, SWOMT, "sec_physics", "Dangle physics (.mreflex, experimental)", "PHYSICS",
                                  feature="physics", needs_model=True)
        if sec is not None:
            try:
                from . import extras_ui
                extras_ui.draw_physics(sec, context)
            except Exception as e:
                sec.label(text=f"Dangle physics: {e}"[:120], icon="ERROR")

        # ---- game config: force LOD0 -----------------------------------------------------------------
        sec = SWOMTPanel._section(layout, SWOMT, "sec_config", "Game config (force LOD0)", "PREFERENCES",
                                  feature="config", needs_model=True)
        if sec is not None:
            if asset is None:
                sec.label(text="Import a model first.", icon="INFO")
            else:
                force_row = sec.row(align=True)
                cfg_selected = bool(SWOMT.force_lod0_cfg_path.strip())
                btn_text = "Update lod_presets.cfg" if cfg_selected else "Generate lod_presets.cfg"
                force_row.operator("object.force_lod0", text=btn_text, icon='FILE_NEW')
                force_row.operator("object.browse_lod_presets_cfg", text="", icon='FILEBROWSER')
                if cfg_selected:
                    force_row.operator("object.clear_lod_presets_cfg", text="", icon='REMOVE')
                if SWOMT.force_lod0_output_path:
                    if cfg_selected:
                        sec.label(text="Updated: " + SWOMT.force_lod0_output_path, icon='INFO')
                    else:
                        sec.label(text="Place the generated file at:", icon='INFO')
                        sec.label(text=r"...\AFOP\rogue\modules\core\graphobject\lod_presets.cfg")

        # ---- the add-on ------------------------------------------------------------------------------
        _draw_updates(layout)


class ComputeNormals(bpy.types.Operator):
    """Compute normals for the selected mesh object (Original normals are preserved on export)"""
    bl_idname = "object.compute_normals"
    bl_label = "Compute Normals"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (
                obj is not None and
                obj.type == 'MESH' and
                obj.select_get()
        )

    def execute(self, context):
        obj = context.active_object
        BME._compute_normals_for_object(obj)
        self.report({'INFO'}, f"Computed normals for {obj.name}.")
        return {'FINISHED'}

class ClearNormals(bpy.types.Operator):
    """Clear normals for the selected mesh object (Original normals are preserved on export)"""
    bl_idname = "object.clear_custom_normals"
    bl_label = "Clear Normals"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (
                obj is not None and
                obj.type == 'MESH' and
                obj.select_get() and
                obj.data.has_custom_normals
        )

    def execute(self, context):
        bpy.ops.mesh.customdata_custom_splitnormals_clear()
        return {'FINISHED'}

def _draw_updates(layout):
    """The add-on's version, its updates (whole releases from SaintBaron's GitHub) and any missing file."""
    U = _updater
    col = layout.column(align=True)
    row = col.row(align=True)
    row.label(text="Version {}.{}.{}".format(*bl_info["version"]))
    if _missing_files:
        b = col.box()
        b.label(text="This install is incomplete: install the whole release zip again", icon="ERROR")
        b.label(text="Missing: " + ", ".join(_missing_files[:4]) + (" ..." if len(_missing_files) > 4 else ""))
    if U is None:
        return
    st = U.state
    if st["busy"]:
        row.label(text="working...", icon="SORTTIME")
    elif not U.online_allowed():
        row.label(text="online access is off", icon="INFO")
        row.operator("object.check_for_updates", text="", icon="FILE_REFRESH")
    elif st["error"]:
        row.label(text="update check failed", icon="ERROR")
        row.operator("object.check_for_updates", text="", icon="FILE_REFRESH")
    elif st["status"] == "available":
        row.label(text="v%d.%d.%d available" % tuple(st["latest"]["version"]), icon="INFO")
        row.operator("object.apply_update", text="Update", icon="IMPORT")
    elif st["status"] == "up_to_date":
        lv = st["latest"]["version"] if st.get("latest") else None
        row.label(text="up to date" if lv == tuple(bl_info["version"]) else
                  "newer than the latest release (v%d.%d.%d)" % tuple(lv), icon="CHECKMARK")
        row.operator("object.check_for_updates", text="", icon="FILE_REFRESH")
    elif st["status"] == "none":
        row.label(text="no release published yet", icon="INFO")
        row.operator("object.check_for_updates", text="", icon="FILE_REFRESH")
    elif st["status"] in ("installed", "pending"):
        row.label(text="restart Blender", icon="FILE_REFRESH")
    else:
        row.operator("object.check_for_updates", text="Check for updates", icon="FILE_REFRESH")
    for msg, icon in ((st.get("done"), "CHECKMARK"), (st.get("error") if st.get("status") != "available" else None, "ERROR")):
        if msg and (icon == "CHECKMARK" or "not installed" in msg):
            for k in range(0, len(msg), 70):
                col.label(text=msg[k:k + 70], icon=icon if k == 0 else "BLANK1")
    pv = U.previous_version()
    if pv and not st["busy"]:
        col.operator("object.restore_previous_version", text="Restore v%d.%d.%d (kept from before the update)" % pv,
                     icon="LOOP_BACK")


def _updater_poll():
    """Main-thread timer while the updater works: redraws the panel, then stops itself."""
    wm = getattr(bpy.context, "window_manager", None)
    for w in (wm.windows if wm else ()):
        for a in w.screen.areas:
            if a.type == 'PROPERTIES':
                a.tag_redraw()
    return 0.5 if (_updater and _updater.state["busy"]) else None


def _watch_updater():
    if not bpy.app.timers.is_registered(_updater_poll):
        bpy.app.timers.register(_updater_poll, first_interval=0.5)


class CheckForUpdates(bpy.types.Operator):
    """Ask SaintBaron's GitHub for the latest release of the add-on (only with Blender's online access on)"""
    bl_idname = "object.check_for_updates"
    bl_label = "Check for Updates"

    def execute(self, context):
        if _updater is None:
            self.report({'ERROR'}, "updater.py is missing: install the whole release zip again")
            return {'CANCELLED'}
        if not _updater.online_allowed():
            self.report({'WARNING'}, "Online access is off (Preferences > System > Network): no update check")
            return {'CANCELLED'}
        _updater.check_async(bl_info["version"])
        _watch_updater()
        self.report({'INFO'}, "Checking for updates...")
        return {'FINISHED'}


class ApplyUpdate(bpy.types.Operator):
    """Download the latest release and install it as one piece, if every check passes (its size, its SHA-256, every file against its manifest). The installed version is kept and can be restored"""
    bl_idname = "object.apply_update"
    bl_label = "Update Now"

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        if _updater is None or not _updater.state.get("latest") or _updater.state.get("status") != "available":
            self.report({'ERROR'}, "No newer release to install: check for updates first")
            return {'CANCELLED'}
        if not _updater.online_allowed():
            self.report({'WARNING'}, "Online access is off (Preferences > System > Network)")
            return {'CANCELLED'}
        _updater.install_async(_updater.state["latest"])
        _watch_updater()
        self.report({'INFO'}, "Downloading v%d.%d.%d..." % tuple(_updater.state["latest"]["version"]))
        return {'FINISHED'}


class RestorePreviousVersion(bpy.types.Operator):
    """Put back the version that was installed before the last update (the current one is kept in its place)"""
    bl_idname = "object.restore_previous_version"
    bl_label = "Restore Previous Version"

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        ok, why = _updater.restore_previous() if _updater else (False, "updater.py is missing")
        if not ok:
            self.report({'ERROR'}, "Couldn't restore: %s" % why)
            return {'CANCELLED'}
        _updater.state.update(status="installed", done="The previous version is back in place: restart Blender to use it.")
        self.report({'INFO'}, "Previous version restored: restart Blender")
        return {'FINISHED'}


class ExportPosedBoneMatrices(bpy.types.Operator):
    """Export the armature's current pose. Use this after posing the armature in 'Pose Mode'."""
    bl_idname = "object.export_posed_bone_matrices"
    bl_label = "Export Pose as New Rest Pose"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        if asset is None:
            return False
        arm_obj = bpy.data.objects.get(asset.name)
        return arm_obj is not None and arm_obj.type == 'ARMATURE'

    def execute(self, context):
        SWOMT = context.scene.SWOMT
        src_path = SWOMT.AssetPath
        arm_obj = bpy.data.objects.get(asset.name)

        if arm_obj is None or arm_obj.type != 'ARMATURE':
            self.report({'ERROR'}, "Armature object not found in scene.")
            return {'CANCELLED'}

        # Build pose_bone armature-local matrices for every bone.
        arm_pose_local = {} # bone_name -> Matrix (armature-local)
        for pb in arm_obj.pose.bones:
            arm_pose_local[pb.name] = pb.matrix.copy()

        S = Matrix.Scale(-1.0, 4, Vector((1.0, 0.0, 0.0))) # diag(-1,1,1,1)

        def pose_to_file_world(pose_mat):
            """Convert pose_bone.matrix (Blender armature-local) to MMB file-space world matrix."""
            return S @ pose_mat

        # Determine which bones are actually posed (differ from rest pose).
        POSE_EPSILON = 1e-4

        def _is_posed(pb):
            """Return True if this bone's pose differs from its rest."""
            rest_al = pb.bone.matrix_local
            pose_al = pb.matrix
            for r in range(4):
                for c in range(4):
                    if abs(pose_al[r][c] - rest_al[r][c]) > POSE_EPSILON:
                        return True
            return False

        posed_bones = {pb.name for pb in arm_obj.pose.bones if _is_posed(pb)}

        # Patch skeleton section in a copy of the file bytes.
        mod_file = _export_path(src_path, overwrite=SWOMT.overwrite_existing)
        _backup(mod_file)

        with open(src_path, 'rb') as f:
            file_data = bytearray(f.read())

        patched_skel = 0
        # Re-walk skeleton section to get file offsets (not stored on asset.bones)
        pos = 0
        version = file_data[3]
        pos += 8
        if version >= 15:
            pos += 4

        bone_count = unpack('<I', bytes(file_data[pos:pos+4]))[0]
        pos += 4

        bone_mat_offsets = [] # file offset of each bone's 64-byte matrix
        bone_parents = []
        for i in range(bone_count):
            nlen = unpack('<H', bytes(file_data[pos:pos+2]))[0]
            pos += 2
            pos += nlen  # skip name
            bone_mat_offsets.append(pos)
            pos += 64  # matrix
            parent_idx = unpack('<H', bytes(file_data[pos:pos+2]))[0]
            bone_parents.append(parent_idx)
            pos += 2

        # Build bone name -> index map
        bone_name_to_idx = {b.name: i for i, b in enumerate(asset.bones)}

        # Build file_world for every bone.
        orig_file_local = {}
        _pos2 = 0
        _pos2 += 8
        if file_data[3] >= 15:
            _pos2 += 4
        _bc2 = unpack('<I', bytes(file_data[_pos2:_pos2+4]))[0]
        _pos2 += 4
        for _i in range(_bc2):
            _nlen = unpack('<H', bytes(file_data[_pos2:_pos2+2]))[0]
            _pos2 += 2
            _bname = bytes(file_data[_pos2:_pos2+_nlen]).decode('ascii', errors='replace')
            _pos2 += _nlen
            _raw = unpack('<16f', bytes(file_data[_pos2:_pos2+64]))
            _pos2 += 64
            _pos2 += 2
            orig_file_local[_bname] = Matrix([
                [_raw[0], _raw[4], _raw[8],  _raw[12]],
                [_raw[1], _raw[5], _raw[9],  _raw[13]],
                [_raw[2], _raw[6], _raw[10], _raw[14]],
                [_raw[3], _raw[7], _raw[11], _raw[15]],
            ])

        orig_file_world = {}
        for _i, _b in enumerate(asset.bones):
            _pidx = bone_parents[_i]
            if _pidx == 65535:
                orig_file_world[_b.name] = orig_file_local.get(_b.name, Matrix.Identity(4))
            else:
                _pname = asset.bones[_pidx].name
                orig_file_world[_b.name] = orig_file_world.get(_pname, Matrix.Identity(4)) @ orig_file_local.get(_b.name, Matrix.Identity(4))

        file_world = {}
        for pb in arm_obj.pose.bones:
            if pb.name in posed_bones:
                file_world[pb.name] = pose_to_file_world(pb.matrix)
            else:
                file_world[pb.name] = orig_file_world.get(pb.name, pose_to_file_world(pb.matrix))

        for bone_name, fw in file_world.items():
            # Only write bones that were actually posed
            if bone_name not in posed_bones:
                continue
            bi = bone_name_to_idx.get(bone_name)
            if bi is None:
                continue
            parent_idx = bone_parents[bi]
            if parent_idx == 65535:
                parent_fw = Matrix.Identity(4)
            else:
                parent_bone_name = asset.bones[parent_idx].name
                parent_fw = file_world.get(parent_bone_name, Matrix.Identity(4))

            try:
                new_local = parent_fw.inverted() @ fw
            except ValueError:
                continue

            # The translation delta in file_local must be negated relative to the original.
            orig_local = orig_file_local.get(bone_name)
            if orig_local is not None:
                orig_trans = orig_local.col[3].copy()
                new_trans  = new_local.col[3].copy()
                delta = new_trans - orig_trans
                new_local.col[3] = orig_trans - delta

            # Write new local matrix (row-major 4x4 floats) to file_data
            flat = [new_local[r][c] for c in range(4) for r in range(4)]
            offset = bone_mat_offsets[bi]
            file_data[offset:offset+64] = pack('<16f', *flat)
            patched_skel += 1

        # Patch mesh bone slot (inv_bind) matrices.
        # inv_bind = file_world_matrix.inverted()
        patched_slots = 0
        for mi, mesh in enumerate(asset.meshes):
            mesh_bones_list = list(mesh.mesh_bones.keys())
            for slot_idx, skel_idx in enumerate(mesh_bones_list):
                if skel_idx >= len(asset.bones):
                    continue
                bone_name = asset.bones[skel_idx].name
                # Only update inv_bind for bones that were actually posed
                if bone_name not in posed_bones:
                    continue
                fw = file_world.get(bone_name)
                if fw is None:
                    continue
                try:
                    new_inv_bind = fw.inverted()
                except ValueError:
                    self.report({'WARNING'}, f"Could not invert matrix for bone '{bone_name}' - skipping.")
                    continue
                flat = tuple(new_inv_bind[r][c] for c in range(4) for r in range(4))
                mesh.pending_bone_remaps[slot_idx] = (skel_idx, flat)
                patched_slots += 1

        if patched_skel == 0 and patched_slots == 0:
            self.report({'WARNING'}, "No bones were updated. Was the armature posed?")
            return {'CANCELLED'}

        # Write the skeleton-patched file_data to disk first
        with open(mod_file, 'wb') as f:
            f.write(file_data)

        # Then apply mesh inv_bind patches via the existing header-patch path.
        # _apply_header_patches writes bone remaps directly into the file on disk.
        for mesh in asset.meshes:
            BME._apply_header_patches(mod_file, mesh, asset, operator=self)

        _follow_collection(mod_file)

        SWOMT.AssetPath = mod_file
        self.report({'INFO'},
            f"Pose exported: {patched_skel} skeleton bone(s) ({len(posed_bones)} posed), "
            f"{patched_slots} inv_bind slot(s) -> {os.path.basename(mod_file)}")
        return {'FINISHED'}


try:
    from . import graph_ui   # .mgraphobject support (Graph Objects panel; mgraph.py + ffbv2.py)
except Exception as _graph_err:  # (files missing after an update: fetched on the next start)
    print(f"[AFoPMT] graph object support not available ({_graph_err}) - restart Blender after the "
          f"missing files download.")

    class _NoGraphs:
        """Stands in for graph_ui when its files are missing: every hook does nothing."""
        def __getattr__(self, name):
            return lambda *a, **k: None
    graph_ui = _NoGraphs()

# (one way in and one way out: File > Import / Export > AFoP Model. The older load / import-LOD /
# export-LOD operators are not registered)
classes=[SWOMTSettings,
         BrowseLodPresetsCfg,
         ClearLodPresetsCfg,
         ComputeNormals,
         ClearNormals,
         ForceLOD0,
         RemapMeshBone,
         AddMeshBone,
         MergeSkeletons,
         MergeSkeletonsPickBones,
         AddBonesFromVertexGroups,
         CheckForUpdates,
         ApplyUpdate,
         RestorePreviousVersion,
         FinishUnfinishedExport, DismissExportPreview,
         SWOMTPanel,
         GenerateLODs,
         ScaleUVs,
         RenameMesh,
         ExportPosedBoneMatrices,
         RemoveMesh,
         RevertMesh]

# Cloth: upstream's newer .mcloth code (cloth_export.py) in place of the older functions above
def _sim_free_slot_flags(orig_vc, sim_name=None):
    from . import cloth_export
    return cloth_export._sim_free_slot_flags(orig_vc, sim_name)


def _export_mcloth_for_asset(out_mmb_path, operator=None):
    from . import cloth_export
    return cloth_export._export_mcloth_for_asset(out_mmb_path, operator=operator)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    for c in (ImportAFoPModel, ExportAFoPModel):
        bpy.utils.register_class(c)
    bpy.types.TOPBAR_MT_file_import.append(_menu_import)
    bpy.types.TOPBAR_MT_file_export.append(_menu_export)
    try:
        from . import anim_io
        anim_io.register()
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] animations: {e}")
    try:
        from . import decl_io
        decl_io.install()
    except Exception as e:
        print(f"[AFoPMT] declaration-driven vertex code not installed: {e}")
    graph_ui.register()
    try:
        from . import extras_ui
        extras_ui.register()
    except Exception as e:
        print(f"[AFoPMT] materials / dangle physics not available: {e}")
    try:
        from . import game_ui
        game_ui.register()
    except Exception as e:
        print(f"[AFoPMT] pulling files from the game not available: {e}")
    bpy.types.Scene.SWOMT = bpy.props.PointerProperty(type=SWOMTSettings)
    try:
        from . import features
        features.register()
    except Exception as e:
        print(f"[AFoPMT] section tickboxes not available: {e}")
    try:
        from . import preflight
        preflight.register()
    except Exception as e:
        print(f"[AFoPMT] Check for Game not available: {e}")
    if _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load_post)
    # Note any missing file (no downloads), then check for a newer release only if Blender may go online
    _check_data_files()
    if _updater is not None and _updater.online_allowed():
        _updater.check_async(bl_info["version"])

def unregister():
    if bpy.app.timers.is_registered(_updater_poll):
        bpy.app.timers.unregister(_updater_poll)
    try:
        from . import features
        features.unregister()
    except Exception:                          # noqa: BLE001
        pass
    try:
        from . import preflight
        preflight.unregister()
    except Exception:                          # noqa: BLE001
        pass
    try:
        from . import anim_io
        anim_io.unregister()
    except Exception:                          # noqa: BLE001
        pass
    bpy.types.TOPBAR_MT_file_import.remove(_menu_import)
    bpy.types.TOPBAR_MT_file_export.remove(_menu_export)
    for c in (ImportAFoPModel, ExportAFoPModel):
        bpy.utils.unregister_class(c)
    try:
        from . import game_ui
        game_ui.unregister()
    except Exception as e:
        print(f"[AFoPMT] {e}")
    try:
        from . import extras_ui
        extras_ui.unregister()
    except Exception as e:
        print(f"[AFoPMT] {e}")
    graph_ui.unregister()
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
    if hasattr(bpy.types.Scene, "SWOMT"):      # (the scene property goes before its property group)
        del bpy.types.Scene.SWOMT
    for c in reversed(classes):
        bpy.utils.unregister_class(c)

if __name__ == "__main__":
    register()
