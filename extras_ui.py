"""Materials from graph objects, banshee patterns and dangle physics (.mreflex).

The format readers and the material builder are the upstream tool's (refactor-dev v0.1.139, in
`upstream/`), used unchanged, on loose files the user points at: a graph object, and the game
folders it sits in (blue/, dlc1/...).
"""
import os
import struct

import bpy

from . import mgraph as MG
from .upstream.formats import mgraph as UM
from .upstream.formats import shader_schema
from .upstream.formats import mreflex as MR
from .upstream.formats.banshee_patterns import BansheePatternData, ColorPattern, PatternControl
from .upstream import materials as UMAT
from .upstream.materials.textures import _load_image, _build_dds, _mip_entries, _STF_DXGI, _BLOCK_BYTES, _BYTES_PER_PIXEL
from .upstream.materials.profiles import apply_banshee_pattern, restore_banshee_pattern


def _pkg():
    import sys
    return sys.modules[__package__]


# ---- loose game files --------------------------------------------------------------------------------
def game_roots(*paths):
    """Folders that hold the game's top folders (blue, dlc1...), worked out from files inside them."""
    out = []
    for p in paths:
        if not p:
            continue
        ap = os.path.abspath(p).replace("\\", "/")
        g = MG.game_path(ap)
        if g and ap.lower().endswith(g.lower()):
            r = ap[:len(ap) - len(g)].rstrip("/") or "/"
            if r not in out:
                out.append(r)
    return out


_dir_cache = {}


def _child(folder, name):
    """A folder entry by name, whatever its letter case."""
    direct = os.path.join(folder, name)
    if os.path.exists(direct):
        return direct
    try:
        names = _dir_cache.get(folder)
        if names is None:
            names = _dir_cache[folder] = {n.casefold(): n for n in os.listdir(folder)}
    except OSError:
        return None
    hit = names.get(name.casefold())
    return os.path.join(folder, hit) if hit else None


def disk_path(logical, roots):
    """Where a game path ('blue/baked/...') sits on disk under one of the roots, or None."""
    parts = [p for p in str(logical).replace("\\", "/").split("/") if p]
    for root in roots:
        cur = root
        for part in parts:
            cur = _child(cur, part)
            if cur is None:
                break
        if cur is not None and os.path.isfile(cur):
            return cur
    # not among the loose files: from the game itself, if that is set up (game_ui)
    if MG.GAME_PULL[0] is not None and parts:
        root = next((r for r in roots if r and os.path.isdir(r)), None)
        if root:
            try:
                p = MG.GAME_PULL[0](os.path.join(root, "blue", "x"), "/".join(parts))
            except Exception as ex:            # noqa: BLE001
                print(f"[AFoPMT] {ex}")
                p = None
            if p:
                _dir_cache.clear()
                return p
    return None


def loose_texture_to_dds(data):
    """A loose game texture as a .dds Blender reads. The game's textures are STF files (often named
    .dds); a file that already is a DDS is returned as it is. The top mip is taken: the mip table
    gives each block's size, and the blocks sit at the end of the file, smallest first."""
    if data[:4] == b"DDS ":
        return data
    if data[:4] != b"STF\x02":
        raise ValueError("neither an STF nor a DDS texture")
    descriptor, entries = _mip_entries(data)
    dxgi = _STF_DXGI.get(descriptor & 0xFF)
    width = (descriptor >> 10) & 0x7FFF
    height = (descriptor >> 25) & 0x7FFF
    if dxgi is None or not (0 < width <= 16384 and 0 < height <= 16384):
        raise ValueError("unsupported STF texture")
    header = 12 + 4 * len(entries)

    def need(level):
        w, h = max(width >> level, 1), max(height >> level, 1)
        if dxgi in _BLOCK_BYTES:
            return w, h, max((w + 3) // 4, 1) * max((h + 3) // 4, 1) * _BLOCK_BYTES[dxgi]
        return w, h, w * h * _BYTES_PER_PIXEL[dxgi]
    # blocks sit at the end of the file, smallest mips first: walk back from the end. The last block
    # starts with the largest mip; a file cut short gives the largest mip that is whole.
    end = len(data)
    level = 0
    for mips, size in reversed(entries):
        start = end - size
        w, h, n = need(level)
        if start >= header and n <= size:
            return _build_dds(w, h, dxgi, data[start:start + n])
        level += mips
        end = start
    raise ValueError("no whole mip found in the STF texture")


def texture_cache_dir():
    base = os.path.dirname(bpy.data.filepath) if bpy.data.filepath else os.path.join(os.path.expanduser("~"), ".cache", "afop_mesh_tool")
    return os.path.join(base, "afop_textures")


def texture_for_blender(logical, roots):
    """A file Blender can load for a game texture path: the loose file itself when it is a real
    DDS, else a converted copy in the texture cache. None when the file isn't on disk."""
    src = disk_path(logical, roots)
    if src is None:
        return None
    with open(src, "rb") as fh:
        magic = fh.read(4)
    if magic == b"DDS ":
        return src
    dest = os.path.join(texture_cache_dir(), *[p for p in logical.replace("\\", "/").split("/") if p and p != ".."])
    if os.path.isfile(dest) and os.path.getmtime(dest) >= os.path.getmtime(src):
        return dest
    with open(src, "rb") as fh:
        out = loose_texture_to_dds(fh.read())
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest + ".tmp", "wb") as fh:
        fh.write(out)
    os.replace(dest + ".tmp", dest)
    return dest


# ---- materials from a graph object ---------------------------------------------------------------------
def _compound_sources(data, roots):
    out, pending, seen = {}, list(UM.referenced_compounds(data)), set()
    while pending:
        logical = pending.pop(0)
        if logical.casefold() in seen:
            continue
        seen.add(logical.casefold())
        p = disk_path(logical, roots)
        if p is None:
            continue
        try:
            with open(p, "rb") as fh:
                cd = fh.read()
            if cd[:4] == UM.MAGIC:
                out[logical] = cd
                pending.extend(UM.referenced_compounds(cd))
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {logical}: {e}")
    return out


def _shader_pins(data, compounds, roots):
    role, params = {}, {}
    seen = set()
    for src in (data, *compounds.values()):
        for _name, shader_path in UM.material_shader_pairs(src):
            key = shader_path.replace("\\", "/").lstrip("/").casefold()
            if key in seen:
                continue
            seen.add(key)
            p = disk_path(shader_path, roots)
            if p is None:
                continue
            try:
                with open(p, "rb") as fh:
                    parsed = shader_schema.parse_shader_source(fh.read())
            except Exception as e:             # noqa: BLE001
                print(f"[AFoPMT] shader {shader_path}: {e}")
                continue
            rp = {s["pin_id"]: (s["role"] if s["role"] in {"d", "n", "m"} else f"aux:{s['field']}")
                  for s in parsed["samplers"] if s["pin_id"] is not None}
            pp = {q["pin_id"]: q["field"] for q in parsed["parameters"]}
            role[key] = rp
            role.setdefault(os.path.basename(key), rp)
            if pp:
                params[key] = pp
                params.setdefault(os.path.basename(key), pp)
    return role, params


def binary_graph_bytes(path):
    """The bytes of a graph object as the game has it (binary). An SJSON-text variant made by this
    tool leads back to the binary file it was made from."""
    for cand in (path, MG.binary_of(path)):
        if cand and os.path.isfile(cand):
            with open(cand, "rb") as fh:
                d = fh.read()
            if d[:4] == UM.MAGIC:
                return d, cand
    return None, None


def import_materials(context, graph_path, extra_roots=()):
    """Builds Blender materials for the loaded model's meshes from a graph object (or compound
    node) and the loose game files around it. -> (number assigned, [lines])."""
    P = _pkg()
    asset = P.asset
    if asset is None:
        raise ValueError("no model is loaded")
    data, used = binary_graph_bytes(graph_path)
    if data is None:
        raise ValueError(f"{os.path.basename(graph_path)} isn't a binary graph object (the game's own file is needed to read materials from)")
    roots = game_roots(used, graph_path, context.scene.SWOMT.AssetPath, *extra_roots)
    if not roots:
        raise ValueError("the graph object isn't inside a game folder (blue, dlc1...), so its textures can't be found")
    names = [m.name for m in asset.meshes if not m.name.casefold().endswith("_cloth_sim")]
    compounds = _compound_sources(data, roots)
    role_pins, param_pins = _shader_pins(data, compounds, roots)
    bindings = UM.material_bindings(data, names, compound_sources=compounds,
                                    shader_role_pins=role_pins, shader_parameter_pins=param_pins)
    if not bindings:
        raise ValueError(f"{os.path.basename(used)} names no materials for this model's meshes")
    logical = {b.get(r) for b in bindings.values() for r in ("d", "n", "m", "a") if b.get(r)}
    logical.update(lp for b in bindings.values() for lp in UMAT.supported_auxiliary_paths(b))
    files, missing, failed = {}, [], []
    for lp in sorted(logical, key=str.casefold):
        try:
            f = texture_for_blender(lp, roots)
        except Exception as e:                 # noqa: BLE001
            failed.append(f"{os.path.basename(lp)} ({e})")
            continue
        if f is None:
            missing.append(lp)
        else:
            files[lp.casefold()] = f
    # the builder finds each mesh's object by the name noted at import
    renamed = []
    for m in asset.meshes:
        if m.lods and not m.lods[0].blender_obj_name and bpy.data.objects.get(f"{m.name}_LOD0") is not None:
            m.lods[0].blender_obj_name = f"{m.name}_LOD0"
            renamed.append(m)
    try:
        n = UMAT.assign_materials(asset, bindings, files, MG.game_path(used) or used, lod_index=0)
    finally:
        for m in renamed:
            m.lods[0].blender_obj_name = ""
    lines = [f"{n} material(s) built from {os.path.basename(used)}"]
    if missing:
        lines.append(f"{len(missing)} texture(s) not on disk: " + ", ".join(os.path.basename(x) for x in missing[:6]) + (" ..." if len(missing) > 6 else ""))
    if failed:
        lines.append(f"{len(failed)} texture(s) couldn't be read: " + ", ".join(failed[:4]))
    return n, lines


def _linked_graph(context):
    try:
        from . import graph_ui
        link = graph_ui.active_link(context)
        return link.path if link is not None else ""
    except Exception:                          # noqa: BLE001
        return ""


class AMTImportMaterials(bpy.types.Operator):
    """Build Blender materials for the loaded model from a graph object and the game's loose texture files"""
    bl_idname = "amt.import_materials"
    bl_label = "Materials from Graph Object"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.mgraphobject;*.mcompoundnode", options={'HIDDEN'})
    pick: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return _pkg().asset is not None

    def invoke(self, context, event):
        linked = _linked_graph(context)
        if linked and not self.pick:
            self.filepath = linked
            return self.execute(context)
        src = context.scene.SWOMT.AssetPath
        if src:
            self.filepath = os.path.dirname(src) + os.sep
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            n, lines = import_materials(context, bpy.path.abspath(self.filepath))
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, str(e)[:300])
            return {'CANCELLED'}
        print("[AFoPMT] " + " | ".join(lines))
        self.report({'INFO'} if n else {'WARNING'}, " | ".join(lines)[:400])
        return {'FINISHED'}


# ---- banshee patterns -----------------------------------------------------------------------------
def is_banshee(asset=None):
    asset = _pkg().asset if asset is None else asset
    if asset is None:
        return False
    return "banshee" in str(asset.name).casefold() or any("banshee" in m.name.casefold() for m in asset.meshes)


def _part_materials(part):
    out, seen = [], set()
    for mesh in _pkg().asset.meshes:
        name = mesh.name.casefold()
        if not (("head" in name) if part == "head" else ("body" in name or "weakpoint" in name)) or not mesh.lods:
            continue
        obj = bpy.data.objects.get(mesh.lods[0].blender_obj_name or f"{mesh.name}_LOD0")
        if obj is None or obj.type != "MESH":
            continue
        for slot in obj.material_slots:
            mat = slot.material
            if mat is None or mat.as_pointer() in seen:
                continue
            if not os.path.basename(str(mat.get("afop_shader", ""))).casefold().startswith("px_wildlife_skin"):
                continue
            seen.add(mat.as_pointer())
            out.append(mat)
    return out


class AMTBansheeApply(bpy.types.Operator):
    """Apply a banshee colour pattern (a banshee_pattern_data file from the game's loose files) to the imported body and head materials"""
    bl_idname = "amt.banshee_apply"
    bl_label = "Apply Banshee Pattern"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")

    @classmethod
    def poll(cls, context):
        return is_banshee()

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        path = bpy.path.abspath(self.filepath)
        try:
            with open(path, "rb") as fh:
                manifest = BansheePatternData.loads(fh.read())
            roots = game_roots(path, context.scene.SWOMT.AssetPath)
            if not roots:
                raise LookupError("the pattern file isn't inside a game folder (blue, dlc1...)")
            members = manifest.member_paths()
            applied = compatible = 0
            for part in ("body", "head"):
                cp, kp, tp = members.get((part, "color")), members.get((part, "control")), members.get((part, "coat"))
                if not cp or not kp or not tp:
                    raise LookupError(f"{part} pattern data is incomplete")
                found = {x: disk_path(x, roots) for x in (cp, kp)}
                for x, f in found.items():
                    if f is None:
                        raise LookupError(f"{os.path.basename(x)} isn't on disk")
                with open(found[cp], "rb") as fh:
                    color = ColorPattern.loads(fh.read())
                with open(found[kp], "rb") as fh:
                    control = PatternControl.loads(fh.read())
                tex = texture_for_blender(tp, roots)
                if tex is None:
                    raise LookupError(f"{os.path.basename(tp)} isn't on disk")
                image = _load_image(tex, tp, non_color=True)
                colors = tuple(color.rgb(i) for i in range(10))
                mats = _part_materials(part)
                compatible += len(mats)
                for mat in mats:
                    if apply_banshee_pattern(mat, image, colors, control, tp):
                        mat["afop_banshee_pattern"] = MG.game_path(path) or path
                        applied += 1
            if not applied:
                raise LookupError("the imported banshee materials lack the nodes patterns need" if compatible
                                  else "no imported banshee body or head material found (build the materials first)")
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, f"Pattern not applied: {e}"[:300])
            return {'CANCELLED'}
        self.report({'INFO'}, f"Applied {manifest.name} to {applied} material(s)")
        return {'FINISHED'}


class AMTBansheeRemove(bpy.types.Operator):
    """Put the banshee materials back as they were imported"""
    bl_idname = "amt.banshee_remove"
    bl_label = "Remove Banshee Pattern"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return is_banshee()

    def execute(self, context):
        n, seen = 0, set()
        for part in ("body", "head"):
            for mat in _part_materials(part):
                if mat.as_pointer() in seen:
                    continue
                seen.add(mat.as_pointer())
                if restore_banshee_pattern(mat):
                    n += 1
        if not n:
            self.report({'WARNING'}, "No applied banshee pattern found")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Original pattern restored on {n} material(s)")
        return {'FINISHED'}


# ---- dangle physics (.mreflex) ----------------------------------------------------------------------
class AMTReflexNode(bpy.types.PropertyGroup):
    record_index: bpy.props.IntProperty()
    node_id: bpy.props.StringProperty()
    parent_id: bpy.props.StringProperty()
    bone_name: bpy.props.StringProperty()
    gravity: bpy.props.FloatProperty(
        name="Gravity", precision=4, soft_min=0.0, soft_max=98.0,
        description="Strength of the constant downward acceleration. At zero, displaced sections may remain raised")
    weight: bpy.props.FloatProperty(
        name="Force Response", precision=4, soft_min=0.0, soft_max=1.0,
        description="How strongly wind and other outside forces move the node. Zero prevents movement; one is the most")
    spring: bpy.props.FloatProperty(
        name="Stiffness", precision=5, soft_min=0.0, soft_max=10.0,
        description="How strongly the node resists bending and returns to rest. Very low values can cause twitching")
    damping: bpy.props.FloatProperty(
        name="Motion Retention", precision=5, soft_min=0.0, soft_max=1.0,
        description="How much movement is kept. Lower values damp movement more")
    limit_1: bpy.props.FloatProperty(name="Limit 1", subtype='ANGLE', precision=2)
    limit_2: bpy.props.FloatProperty(name="Limit 2", subtype='ANGLE', precision=2)
    limit_3: bpy.props.FloatProperty(name="Limit 3", subtype='ANGLE', precision=2)
    limit_4: bpy.props.FloatProperty(name="Limit 4", subtype='ANGLE', precision=2)


class AMTExtras(bpy.types.PropertyGroup):
    reflex_path: bpy.props.StringProperty(name="Dangle physics file")
    reflex_status: bpy.props.StringProperty()
    reflex_nodes: bpy.props.CollectionProperty(type=AMTReflexNode)
    reflex_index: bpy.props.IntProperty()
    reflex_open: bpy.props.BoolProperty(name="Dangle Physics", default=False)


def _weighted_bones(asset, mmb_path):
    P = _pkg()
    out = set()
    try:
        merged = P.get_merged_mmb(mmb_path)
    except Exception:                          # noqa: BLE001
        return out
    for mesh in asset.meshes:
        if not mesh.lods or not mesh.lods[0].vertex_count or not mesh.mesh_bones:
            continue
        slots = list(mesh.mesh_bones.keys())
        try:
            raw = mesh.extract_mesh_file(merged)
            for vw in mesh.lods[0].get_bone_weights(raw):
                for slot, w in vw.items():
                    if w > 0.0 and 0 <= slot < len(slots):
                        out.add(slots[slot])
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] weights of {mesh.name}: {e}")
    return out


def load_reflex(context, path):
    """Reads a .mreflex into the panel's list. -> True if it was read."""
    ex = context.scene.amt_extras
    asset = _pkg().asset
    ex.reflex_nodes.clear()
    ex.reflex_index = 0
    ex.reflex_path = path or ""
    if not path or not os.path.isfile(path):
        ex.reflex_status = "No .mreflex next to the model"
        return False
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        nodes = MR.read_dangle_nodes(data)
        matches = {}
        if nodes and asset is not None:
            import contextlib
            import io
            anchors = MR.read_transform_anchors(data, nodes)
            with contextlib.redirect_stdout(io.StringIO()):
                weighted = _weighted_bones(asset, context.scene.SWOMT.AssetPath)
            bones = [MR.BoneCandidate(index=i, name=b.name, parent_index=b.parent_index,
                                      reflex_matrix=MR.reflect_x_basis(tuple(float(b.matrix[r][c]) for r in range(4) for c in range(4))))
                     for i, b in enumerate(asset.bones)]
            matches = MR.match_dangle_nodes(nodes, bones, weighted, anchors=anchors)
        for node in nodes:
            it = ex.reflex_nodes.add()
            it.record_index = node.record_index
            it.node_id = f"{node.node_id:08X}"
            it.parent_id = f"{node.parent_id:08X}"
            m = matches.get(node.record_index)
            it.bone_name = m.bone_name if m is not None else ""
            it.name = it.bone_name or f"node {it.node_id}"
            it.gravity, it.weight, it.spring, it.damping = node.gravity, node.weight, node.spring, node.damping
            it.limit_1, it.limit_2, it.limit_3, it.limit_4 = node.limits
        ex.reflex_status = (f"{len(nodes)} dangle node(s), {len(matches)} matched to bones" if nodes
                            else "Valid .mreflex with no dangle nodes")
        return True
    except Exception as e:                     # noqa: BLE001
        ex.reflex_status = f"Couldn't read it: {e}"[:200]
        return False


def on_asset_loaded(context):
    """A model was loaded: its paired .mreflex (same name, next to it) is read if there is one."""
    try:
        src = context.scene.SWOMT.AssetPath
        load_reflex(context, MR.paired_mreflex_path(src) if src else "")
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] dangle physics: {e}")


class AMTReflexOpen(bpy.types.Operator):
    """Pick the .mreflex (dangle bone physics) that goes with the loaded model"""
    bl_idname = "amt.reflex_open"
    bl_label = "Select .mreflex"

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.mreflex", options={'HIDDEN'})

    def invoke(self, context, event):
        cur = context.scene.amt_extras.reflex_path or context.scene.SWOMT.AssetPath
        if cur:
            self.filepath = cur if cur.lower().endswith(".mreflex") else os.path.dirname(cur) + os.sep
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        if not load_reflex(context, bpy.path.abspath(self.filepath)):
            self.report({'ERROR'}, context.scene.amt_extras.reflex_status)
            return {'CANCELLED'}
        return {'FINISHED'}


class AMTReflexReload(bpy.types.Operator):
    """Throw away the edits and read the .mreflex again"""
    bl_idname = "amt.reflex_reload"
    bl_label = "Reload"

    def execute(self, context):
        load_reflex(context, context.scene.amt_extras.reflex_path)
        return {'FINISHED'}


class AMTReflexSave(bpy.types.Operator):
    """Write the edited values: over the file with 'Overwrite existing file' (last export's choice), else as a _MOD copy. Everything else in the file is kept byte for byte"""
    bl_idname = "amt.reflex_save"
    bl_label = "Save Dangle Physics"

    @classmethod
    def poll(cls, context):
        ex = context.scene.amt_extras
        return bool(ex.reflex_path) and len(ex.reflex_nodes) > 0

    def execute(self, context):
        ex = context.scene.amt_extras
        src = ex.reflex_path
        try:
            updates = [MR.DangleNodeUpdate(record_index=it.record_index, node_id=int(it.node_id, 16),
                                           gravity=it.gravity, weight=it.weight, spring=it.spring, damping=it.damping,
                                           limits=(it.limit_1, it.limit_2, it.limit_3, it.limit_4))
                       for it in ex.reflex_nodes]
            with open(src, "rb") as fh:
                out = MR.rewrite_dangle_nodes(fh.read(), updates)
            dest = src                         # replaced in place; its first replaced version kept as .bak
            if os.path.isfile(dest) and not os.path.isfile(dest + ".bak"):
                import shutil
                shutil.copy2(dest, dest + ".bak")
            with open(dest + ".tmp", "wb") as fh:
                fh.write(out)
            os.replace(dest + ".tmp", dest)
        except Exception as e:                 # noqa: BLE001
            self.report({'ERROR'}, f"Not saved: {e}"[:300])
            return {'CANCELLED'}
        load_reflex(context, dest)
        self.report({'INFO'}, f"Dangle physics written: {os.path.basename(dest)}")
        return {'FINISHED'}


class AMT_UL_reflex(bpy.types.UIList):
    bl_idname = "AMT_UL_reflex"

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=item.bone_name or f"node {item.node_id} (bone not identified)",
                     icon="BONE_DATA" if item.bone_name else "QUESTION")


def draw_materials(layout, context):
    """Materials part of the AFoP panel."""
    asset = _pkg().asset
    if asset is None:
        layout.label(text="Import a model first.", icon="INFO")
        return
    linked = _linked_graph(context)
    row = layout.row(align=True)
    row.scale_y = 1.2
    row.operator("amt.import_materials", icon="NODE_MATERIAL",
                 text=f"Build from {os.path.basename(linked)}" if linked else "Build from a graph object...")
    if linked:
        row.operator("amt.import_materials", text="", icon="FILE_FOLDER").pick = True
    layout.label(text="Textures are read from the loose game files around the graph.")
    if is_banshee(asset):
        row = layout.row(align=True)
        row.operator("amt.banshee_apply", text="Apply Banshee Pattern...", icon="BRUSH_DATA")
        row.operator("amt.banshee_remove", text="", icon="LOOP_BACK")


def draw_physics(layout, context):
    """Dangle physics (.mreflex) part of the AFoP panel."""
    if _pkg().asset is None:
        layout.label(text="Import a model first.", icon="INFO")
        return
    ex = context.scene.amt_extras
    row = layout.row(align=True)
    row.label(text=os.path.basename(ex.reflex_path) if ex.reflex_path else "(no .mreflex)")
    row.operator("amt.reflex_open", text="", icon="FILE_FOLDER")
    if ex.reflex_status:
        layout.label(text=ex.reflex_status, icon="ERROR" if "ouldn't" in ex.reflex_status else "INFO")
    if len(ex.reflex_nodes):
        layout.template_list("AMT_UL_reflex", "", ex, "reflex_nodes", ex, "reflex_index", rows=4)
        node = ex.reflex_nodes[min(max(ex.reflex_index, 0), len(ex.reflex_nodes) - 1)]
        nb = layout.box()
        nb.label(text=f"Record {node.record_index}   Node {node.node_id}   Parent {node.parent_id}")
        for f in ("gravity", "weight", "spring", "damping"):
            nb.prop(node, f)
        col = nb.column(align=True)
        col.label(text="Angular Limits")
        for f in ("limit_1", "limit_2", "limit_3", "limit_4"):
            col.prop(node, f)
        row = layout.row(align=True)
        row.operator("amt.reflex_reload", icon="FILE_REFRESH")
        row.operator("amt.reflex_save", icon="EXPORT")


class AMT_PT_extras:
    """(not a panel any more: materials and dangle physics are sections of the one AFoP panel)"""
    @staticmethod
    def draw(self, context):
        draw_materials(self.layout, context)
        draw_physics(self.layout, context)


classes = (AMTReflexNode, AMTExtras, AMTImportMaterials, AMTBansheeApply, AMTBansheeRemove,
           AMTReflexOpen, AMTReflexReload, AMTReflexSave, AMT_UL_reflex)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.amt_extras = bpy.props.PointerProperty(type=AMTExtras)


def unregister():
    del bpy.types.Scene.amt_extras
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
    _dir_cache.clear()
