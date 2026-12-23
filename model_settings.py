"""Model settings: what a model's header says about each mesh, shown from the loaded file, and the
values an export can be told to write instead of working them out.

Shown for the selected mesh (read from the model file, never from the scene):
  LODs and their sizes, plain or in clusters; the root bone (the bone slot with the most weight);
  the most bone influences a vertex has; which LOD each of the game's seven detail levels uses;
  the LOD switch values; the ray-tracing LOD offset (v17: how many LODs past the baked data's own
  start the game's ray-tracing data is made from); the flag byte (LODs have switch values, cloth
  simulation mesh, cloth render mesh, and bit 16, whose meaning isn't known); each UV set's range
  and density.

Set on the mesh's LOD0 object. Each field is filled from the model file when the model is loaded
(fill), so what the panel shows is what the file holds; only a field the user changed (noted in the
object's "amt_user") is written by apply() at the end of an export - the rest is worked out as before:
  amt_root_bone    a bone's name: the mesh's root bone is that bone's slot
  amt_rt_offset    0-3 (v17)
  amt_flag16       on / off (not in the panel: left as the model has it unless set from Python)
  amt_plain        the mesh is written with plain LODs: its cluster data is removed
  amt_lod_levels   seven digits, the LOD of each detail level ("0123333")
"""
import contextlib
import io
import os
from struct import pack, unpack

_cache = {}                                    # path -> (mtime, size, settings)
pending_rt = []                                # [[mesh name, offset]] set on a model not yet written as v17

KEEP = "KEEP"
_filling = [False]                             # (fill() is writing the fields: not the user's change)
_filled = [None]                               # (path, mtime, size) the fields were last filled from
_FIELDS = {"root": "amt_root_bone", "levels": "amt_lod_levels", "rt": "amt_rt_offset", "f16": "amt_flag16"}


def _touched(key):
    def update(self, _context):
        if _filling[0]:
            return
        have = [k for k in (self.get("amt_user") or "").split(",") if k]
        if key not in have:
            self["amt_user"] = ",".join(have + [key])
    return update


def _user(o, key):
    return key in (o.get("amt_user") or "").split(",")


def _val(o, key):
    """A field's value if the user set it, else what 'not set' is for it ('' or KEEP)."""
    unset = KEEP if key in ("rt", "f16") else ""
    if o is None or not _user(o, key):
        return unset
    v = getattr(o, _FIELDS[key], unset)
    return v.strip() if isinstance(v, str) and key in ("root", "levels") else v


def fill(asset, path, force=False):
    """Fills each mesh's fields from the model file (those the user didn't set). -> meshes filled."""
    info = read(path) if (asset is not None and path) else None
    if not info:
        return 0
    try:
        st = os.stat(path)
        key = (path, st.st_mtime, st.st_size, id(asset))
    except OSError:
        return 0
    if key == _filled[0] and not force:
        return 0
    n = 0
    _filling[0] = True
    try:
        for m in asset.meshes:
            o, d = lod0_object(m), info["meshes"].get(m.name)
            if o is None or d is None:
                continue
            want = {"root": d["root"] or "", "levels": d["levels"],
                    "rt": str(d["rt"]) if d["rt"] in (0, 1, 2, 3) else KEEP,
                    "f16": "ON" if d["flag"] & 16 else "OFF"}
            for k, v in want.items():
                if not _user(o, k) and getattr(o, _FIELDS[k], None) != v:
                    setattr(o, _FIELDS[k], v)
            n += 1
    finally:
        _filling[0] = False
    _filled[0] = key
    return n


def _fill_soon(asset, path):
    """From the panel's draw (which may not write): fill the fields in a moment, once per loaded
    model and file state."""
    try:
        st = os.stat(path)
    except OSError:
        return
    key = (path, st.st_mtime, st.st_size, id(asset))
    if _filled[0] is not None and _filled[0][:4] == key:
        return
    import bpy

    def go():
        try:
            fill(asset, path, force=True)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] model settings not filled: {e}")
        _filled[0] = key
        return None
    _filled[0] = key + ("soon",)               # (asked once: the timer fills it)
    bpy.app.timers.register(go, first_interval=0.05)


def _ss():
    from . import scene_sync
    return scene_sync


def _root_at(sk, m):
    """(file offset, width) of a mesh's root bone, or None (no slots, or a version without one)."""
    if not m.mesh_bones or not m.lods or sk.version not in (13, 15, 16, 17):
        return None
    w = 1 if sk.version == 13 else 2
    return m.lods[0].start_offset - 6 - w, w


def read(path):
    """-> {'version', 'bones', 'file_id', 'meshes': {name: {...}}} from the model file, or None."""
    SS = _ss()
    try:
        st = os.stat(path)
    except OSError:
        return None
    hit = _cache.get(path)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    try:
        data = SS._read_bytes(path)
        with contextlib.redirect_stdout(io.StringIO()):
            sk = SS.parse_bytes(data)
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] model settings not read: {e}")
        return None
    out = {"version": sk.version, "bones": len(sk.bones), "meshes": {},
           "file_id": bytes(data[8:12]).hex() if sk.version >= 15 else ""}
    for m in sk.meshes:
        if not m.lods:
            continue
        p = m.lods[0].start_offset
        d = {"lods": [(l.vertex_count, l.index_count // 3) for l in m.lods],
             "kind": {0: "plain", 2: "clusters"}.get(m.lod_info_type, "type %d" % m.lod_info_type),
             "skinned": bool(m.mesh_bones), "root": None, "root_none": False, "influences": None,
             "rt": None, "uv": []}
        mp = bytes(data[p - 4:p])
        d["levels"] = "".join(str((mp[i // 2] >> (4 * (i % 2))) & 15) for i in range(7))
        d["switch"] = [unpack("<f", data[SS._switch_at(sk, l):SS._switch_at(sk, l) + 4])[0] for l in m.lods]
        d["flag"] = data[SS._flag_at(m)] if sk.version >= 12 else 0
        ra = _root_at(sk, m)
        if ra:
            v = int.from_bytes(data[ra[0]:ra[0] + ra[1]], "little")
            slots = list(m.mesh_bones.keys())
            if v == (1 << (8 * ra[1])) - 1:
                d["root_none"] = True
            elif v < len(slots) and slots[v] < len(sk.bones):
                d["root"] = sk.bones[slots[v]].name
        tf = SS._tail_fields(data, sk, m)
        if tf:
            d["influences"] = unpack("<I", data[tf[0]:tf[0] + 4])[0]
            if sk.version == 17:
                d["rt"] = unpack("<I", data[tf[1] + 16:tf[1] + 20])[0]
        out["meshes"][m.name] = d
    _cache.clear()
    _cache[path] = (st.st_mtime, st.st_size, out)
    return out




def lod0_object(mesh):
    import bpy
    if mesh is None or not mesh.lods:
        return None
    return bpy.data.objects.get(mesh.lods[0].blender_obj_name or f"{mesh.name}_LOD0")


def levels_problem(text, lod_count):
    """What is wrong with a 'LOD levels' value, or '' (seven digits, each a LOD of the mesh, none
    lower than the one before, the first 0 - as every mesh in the game has them)."""
    t = text.strip()
    if not t:
        return ""
    if len(t) != 7 or not t.isdigit():
        return "seven digits, one per detail level"
    n = [int(c) for c in t]
    if n[0] != 0 or any(b < a for a, b in zip(n, n[1:])):
        return "starts at 0 and never goes back to a lower LOD"
    if max(n) > max(lod_count, 1) - 1:
        return "the mesh has no LOD %d" % max(n)
    return ""


def apply(path, asset):
    """Writes the values set on the meshes' LOD0 objects into the exported file. -> [lines]."""
    import bpy
    SS = _ss()
    lines = []
    pending_rt.clear()
    objs, by_index = {}, {}
    for m in asset.meshes:                      # (by its place in the model: an export may rename a mesh)
        o = lod0_object(m)
        if o is not None:
            by_index[m.index] = o
    for o in bpy.data.objects:                  # (new meshes: the object is named <mesh>_LOD0)
        if o.type == 'MESH' and o.name.endswith("_LOD0"):
            objs.setdefault(o.name[:-5], o)
    if not any(_is_set(o) for o in list(objs.values()) + list(by_index.values())):
        return lines

    def obj_of(m):
        return by_index.get(m.index) if m.index in by_index else objs.get(m.name)
    with contextlib.redirect_stdout(io.StringIO()):
        sk = SS.parse_bytes(SS._read_bytes(path))
    plain = [m.index for m in sk.meshes if obj_of(m) is not None and getattr(obj_of(m), "amt_plain", False)
             and m.lod_info_type == 2]
    if plain:
        try:
            done = SS.drop_cluster_data(path, plain)
            if done:
                lines.append(f"{len(done)} mesh(es) written with plain LODs (set in Model settings)")
        except Exception as e:                 # noqa: BLE001
            lines.append(f"plain LODs not written: {e}")
    data = bytearray(SS._read_bytes(path))
    with contextlib.redirect_stdout(io.StringIO()):
        sk = SS.parse_bytes(data)
    changed = False
    for m in sk.meshes:
        o = obj_of(m)
        if o is None or not m.lods:
            continue
        want = _val(o, "root")
        ra = _root_at(sk, m)
        if want and ra:
            slots = list(m.mesh_bones.keys())
            slot = next((i for i, b in enumerate(slots) if b < len(sk.bones) and sk.bones[b].name == want), None)
            if slot is None:
                lines.append(f"'{m.name}': root bone '{want}' isn't one of the mesh's bones - left as worked out")
            elif int.from_bytes(data[ra[0]:ra[0] + ra[1]], "little") != slot and slot < (1 << (8 * ra[1])) - 1:
                data[ra[0]:ra[0] + ra[1]] = int(slot).to_bytes(ra[1], "little")
                lines.append(f"'{m.name}': root bone set to {want}")
                changed = True
        rt = _val(o, "rt")
        tf = SS._tail_fields(data, sk, m)
        if len(m.lods) < 2:
            rt = KEEP                            # (one LOD: there is no LOD further on - the panel greys it out)
        # (a skinned mesh holds 0 or 1: no skinned mesh in the game has more)
        if rt != KEEP and sk.version != 17:      # (an older model, written as v17 afterwards: see apply_late)
            pending_rt.append([m.name, min(int(rt), 1 if m.mesh_bones else 3)])
        if rt != KEEP and tf and sk.version == 17:
            v = min(int(rt), 1 if m.mesh_bones else 3)
            if unpack("<I", data[tf[1] + 16:tf[1] + 20])[0] != v:
                data[tf[1] + 16:tf[1] + 20] = pack("<I", v)
                lines.append(f"'{m.name}': ray-tracing LOD offset set to {v}")
                changed = True
        f16 = _val(o, "f16")
        if f16 != KEEP and sk.version >= 12:
            fa = SS._flag_at(m)
            v = (data[fa] & ~16 & 0xFF) | (16 if f16 == "ON" else 0)
            if v != data[fa]:
                data[fa] = v
                lines.append(f"'{m.name}': flag bit 16 switched {'on' if f16 == 'ON' else 'off'}")
                changed = True
        lv = _val(o, "levels")
        if lv and sk.version >= 12:
            why = levels_problem(lv, len(m.lods))
            if why:
                lines.append(f"'{m.name}': LOD levels '{lv}' not written ({why})")
            else:
                p = m.lods[0].start_offset - 4
                old = bytes(data[p:p + 4])
                n = [int(c) for c in lv] + [(old[3] >> 4) & 15]
                new = bytes(n[i] | (n[i + 1] << 4) for i in range(0, 8, 2))
                if new != old:
                    data[p:p + 4] = new
                    lines.append(f"'{m.name}': LOD levels set to {lv}")
                    changed = True
    if changed:
        with open(path, "wb") as fh:
            fh.write(data)
    return lines


def renamed(renames):
    """The export renamed meshes ([(index, old, new)]) after apply(): what is waiting follows."""
    for _i, old, new in renames or ():
        for row in pending_rt:
            if row[0] == old:
                row[0] = new


def apply_late(path):
    """After the export has written the model as its final version: the ray-tracing LOD offsets set
    for meshes of a model that wasn't v17 until then. -> [lines]."""
    SS = _ss()
    lines = []
    if not pending_rt:
        return lines
    todo = {n: v for n, v in pending_rt}
    pending_rt.clear()
    data = bytearray(SS._read_bytes(path))
    with contextlib.redirect_stdout(io.StringIO()):
        sk = SS.parse_bytes(data)
    if sk.version != 17:
        return lines
    for m in sk.meshes:
        tf = SS._tail_fields(data, sk, m) if m.name in todo and m.lods else None
        if tf and unpack("<I", data[tf[1] + 16:tf[1] + 20])[0] != todo[m.name]:
            data[tf[1] + 16:tf[1] + 20] = pack("<I", todo[m.name])
            lines.append(f"'{m.name}': ray-tracing LOD offset set to {todo[m.name]}")
    if lines:
        with open(path, "wb") as fh:
            fh.write(data)
    return lines


def _is_set(o):
    return bool(_val(o, "root") or _val(o, "rt") != KEEP or _val(o, "f16") != KEEP
                or getattr(o, "amt_plain", False) or _val(o, "levels"))


# ---------------------------------------------------------------------------------------------- the panel


def _hand_lods(mesh):
    """Does the scene have a <mesh>_LOD1..3 object for the mesh (LODs made by hand)?"""
    import bpy
    return any(bpy.data.objects.get(f"{mesh.name}_LOD{li}") is not None for li in range(1, 4))


def _needs(o0, d, skinned, arm, lods_out):
    """What has to be completed for a mesh before it exports right, and has no default. -> [text]"""
    out = []
    if skinned and arm is not None:
        bones = arm.data.bones
        rb = _val(o0, "root")
        if not any(g.name in bones for g in o0.vertex_groups):
            if not rb:
                out.append("No bone weights: paint weights or pick a Root bone")
        elif rb and rb not in o0.vertex_groups:
            out.append("No weights on " + rb + ": pick another Root bone")
    if lods_out > 1:
        why = levels_problem(_val(o0, "levels"), lods_out)
        if why:
            out.append("Detail levels: " + why)
    return out


def _mesh_rows(asset, sw):
    """Every mesh the export will write, as the scene stands now - the model's own (also one whose
    object was renamed: the mesh is renamed after it), and new ones:
    -> [(name shown, LOD0 object, the model's mesh or None, cloth, LODs it will be written with,
         note)], [names of the model's meshes with no object: removed on export]"""
    import re
    ss = _ss()
    rows, gone, used = [], [], set()
    moved = {}                                  # the model's mesh name -> its object under a new name
    try:
        for o in ss._model_objects(asset):
            src = o.get(ss.MESH_KEY)
            if src and not o.get("amt_ignore") and len(o.data.vertices):
                base = re.sub(r"_LOD\d+$", "", re.sub(r"\.\d{3}$", "", o.name))
                if base != src and not re.search(r"_LOD[1-9]$", re.sub(r"\.\d{3}$", "", o.name)):
                    moved.setdefault(src, (o, base))
    except Exception:                          # noqa: BLE001
        pass
    for m in asset.meshes:
        o0, shown, note = lod0_object(m), m.name, ""
        if o0 is None and m.name in moved:
            o0, base = moved[m.name]
            shown, note = base, "renamed from " + m.name
        if o0 is None or o0.type != 'MESH':     # (something else under the mesh's name isn't the mesh)
            gone.append(m.name)
            continue
        used.add(o0.name)
        if not len(o0.data.vertices):          # (a mesh the model holds as removed: nothing to set)
            continue
        cloth = m.name.upper().endswith(("_CLOTH_SIM", "_CLOTH_RENDER"))
        if cloth:
            n = max(1, len(m.lods))
        else:
            n = 4 if (_hand_lods(m) or not sw.export_lod0_only) else 1
        rows.append((shown, o0, m, cloth, n, note))
    try:
        new = ss.new_objects(asset)
    except Exception:                          # noqa: BLE001
        new = []
    for base, g in new:
        o0 = g.get(0) or g[min(g)]
        if o0.name in used:
            continue
        rows.append((base, o0, None, False, 4 if (len(g) > 1 or not sw.export_lod0_only) else 1, "new mesh"))
    return rows, gone


def draw(lay, context, asset, path):
    """The Model settings section: one box per mesh the export will write, its values filled from the
    model file and changed in place - nothing to select first. A mesh with something left to complete
    (no default for it) is marked; what can't be used for a mesh is greyed out."""
    sw = context.scene.SWOMT
    wm = context.window_manager
    info = read(path) if (asset is not None and path) else None
    if info:
        _fill_soon(asset, path)
    if asset is None:
        lay.box().label(text="Import a model to see its settings.", icon="INFO")
    else:
        arm = None
        try:
            arm = _ss().model_armature(asset, context.scene)
        except Exception:                      # noqa: BLE001
            pass
        rows, gone = _mesh_rows(asset, sw)
        model_skinned = bool(info and any(d["skinned"] for d in info["meshes"].values()))
        todo = 0
        head = lay.row()
        head.prop(wm, "amt_ms_more", text="Show more settings")
        for name, o0, m, cloth, lods_out, note in rows:
            d = (info or {}).get("meshes", {}).get(m.name) if m is not None else None
            skinned = d["skinned"] if d is not None else bool(model_skinned or o0.vertex_groups)
            needs = _needs(o0, d, skinned, arm, lods_out)
            todo += bool(needs)
            box = lay.box()
            top = box.row(align=True)
            top.prop(o0, "amt_ms_fold", text="", emboss=False,
                     icon='TRIA_RIGHT' if o0.amt_ms_fold else 'TRIA_DOWN')
            top.alert = bool(needs)
            top.label(text=name + (f"  ({note})" if note else ""), icon="ERROR" if needs else "MESH_DATA")
            tag = top.row()                     # how many LODs the mesh has in the model (a new mesh: will have)
            tag.alignment = 'RIGHT'
            tag.label(text="LODs: %d" % (len(d["lods"]) if d is not None and d["lods"] else lods_out))
            for why in needs:                   # (shown folded too: it has to be seen)
                r = box.row()
                r.alert = True
                r.label(text=why, icon="ERROR")
            if o0.amt_ms_fold:
                continue
            s = box.column(align=True)
            r = s.row(align=True)               # root bone: skinned meshes only
            r.enabled = bool(skinned and arm is not None)
            if arm is not None:
                r.prop_search(o0, "amt_root_bone", arm.data, "bones", text="Root bone")
            else:
                r.prop(o0, "amt_root_bone", text="Root bone")
            if lods_out > 1:                    # (one LOD: every detail level uses it - nothing to set)
                s.prop(o0, "amt_lod_levels", text="Detail levels")
            if wm.amt_ms_more:
                r = s.row(align=True)           # ray-tracing LOD offset: past the first LOD only
                r.enabled = lods_out > 1
                r.prop(o0, "amt_rt_offset", text="Ray-tracing LOD")
                if r.enabled and skinned and _val(o0, "rt") in ("2", "3"):
                    s.label(text="Skinned meshes hold 0 or 1: 1 will be written", icon="INFO")
                # (flag bit 16 isn't offered: 7 of the game's 98,205 meshes have it and nothing says what
                # it does - it is left as the model has it, and off for a new mesh)
                r = s.row(align=True)           # plain LODs: only a mesh with cluster data has any to drop
                r.enabled = bool(not cloth and (d is None or d["kind"] == "clusters"
                                                or getattr(o0, "amt_plain", False)))
                r.prop(o0, "amt_plain")
        if not rows:
            lay.box().label(text="The model has no mesh objects in the scene.", icon="INFO")
        if todo:
            r = head.row()
            r.alert = True
            r.label(text=f"{todo} mesh{'es' if todo != 1 else ''} to complete", icon="ERROR")
        if gone:
            lay.label(text="Not in the scene, removed on export: " + ", ".join(gone[:4])
                      + (f" (+{len(gone) - 4} more)" if len(gone) > 4 else ""), icon="INFO")
    # the mesh and skeleton tools
    obj = context.active_object
    t = lay.column(align=True)
    row = t.row(align=True)
    row.enabled = bool(obj is not None and obj.type == 'MESH')
    row.operator("object.compute_normals", text="Compute Normals", icon="NORMALS_FACE")
    row.operator("object.clear_custom_normals", text="Clear Normals", icon="REMOVE")
    row = t.row(align=True)
    row.enabled = bool(asset is not None and asset.bones)
    row.operator("object.merge_skeletons", text="Add bones from another .mmb...", icon="BONE_DATA")


def register():
    import bpy
    O = bpy.types.Object
    O.amt_root_bone = bpy.props.StringProperty(
        name="Root bone", description="The mesh's root bone in the exported model. Empty: the bone that carries "
                                      "the most weight, as in the game's own models",
        update=_touched("root"))
    O.amt_lod_levels = bpy.props.StringProperty(
        name="Detail levels", description="Which LOD each of the game's seven detail levels uses, as seven digits "
                                          "(0123333: each level its own LOD, then the last). Empty: worked out from "
                                          "the mesh's LODs", update=_touched("levels"))
    O.amt_rt_offset = bpy.props.EnumProperty(
        name="Ray-tracing LOD offset",
        description="v17 models: how many LODs further on the game's ray-tracing data is made from",
        items=[(KEEP, "Auto", "Worked out by the export (0 for a new mesh, or one written with one LOD)"),
               ("0", "0", ""), ("1", "1", ""), ("2", "2", ""), ("3", "3", "")], default=KEEP,
        update=_touched("rt"))
    O.amt_flag16 = bpy.props.EnumProperty(
        name="Flag bit 16",
        description="A flag seven of the game's meshes have. What it does isn't known: here to try it in game",
        items=[(KEEP, "Auto", "Left as the model has it (off for a new mesh)"), ("ON", "On", ""), ("OFF", "Off", "")],
        default=KEEP, update=_touched("f16"))
    O.amt_plain = bpy.props.BoolProperty(
        name="Plain LODs (no cluster data)",
        description="Write this mesh without the cluster data static meshes usually have: the game then draws "
                    "its LODs whole. For meshes the cluster data gives trouble with", default=False)


    bpy.types.Object.amt_ms_fold = bpy.props.BoolProperty(
        name="Fold", description="Fold this mesh's settings away", default=False)
    bpy.types.WindowManager.amt_ms_more = bpy.props.BoolProperty(
        name="Show more settings", description="Also show the settings few models need: ray-tracing LOD and plain LODs", default=False)


def unregister():
    import bpy
    try:
        del bpy.types.WindowManager.amt_ms_more
    except Exception:                          # noqa: BLE001
        pass
    _filled[0] = None
    for n in ("amt_root_bone", "amt_lod_levels", "amt_rt_offset", "amt_flag16", "amt_plain", "amt_ms_fold"):
        try:
            delattr(bpy.types.Object, n)
        except Exception:                      # noqa: BLE001
            pass
    _cache.clear()
