"""What an export takes from the scene: the dialog's Include group (Limit to, as Blender's own FBX export
has it). The objects left out are put out of the exporter's sight for as long as it runs - renamed and
marked as not part of the model - and are always put back."""
import re

import bpy

HELD = "amt_left_out"            # on an object while an export runs without it: the name it has
_LOD = re.compile(r"_LOD\d+(?:\.\d{3})?$")
_CLOTH = re.compile(r"_CLOTH_(?:RENDER|SIM)$")


def limited(sw):
    return bool(sw.export_selected or sw.export_visible or sw.export_active_collection)


def _group(name):
    """What is chosen together: a mesh's LOD objects, and a cloth mesh with what simulates it."""
    return _CLOTH.sub("", _LOD.sub("", name))


def split(context, asset):
    """-> (mesh objects the export takes, those left out). A mesh is taken when any of its objects is
    within every limit that is on."""
    from . import scene_sync as SS
    objs = SS._model_objects(asset) if asset is not None else \
        [o for o in context.scene.objects if o.type == 'MESH']
    objs = [o for o in objs if not o.get("amt_ignore")]
    sw = context.scene.SWOMT
    if not limited(sw):
        return objs, []
    vl = context.view_layer
    here = set(vl.objects)
    active = set(vl.active_layer_collection.collection.all_objects) if sw.export_active_collection else None

    def within(o):
        if sw.export_selected and not (o in here and o.select_get(view_layer=vl)):
            return False
        if sw.export_visible and not (o in here and o.visible_get(view_layer=vl)):
            return False
        return active is None or o in active
    groups = {_group(o.name) for o in objs if within(o)}
    return [o for o in objs if _group(o.name) in groups], [o for o in objs if _group(o.name) not in groups]


def names(objs):
    """The meshes of `objs`, by name: each once, whatever LOD objects it has."""
    return sorted({_LOD.sub("", o.name) for o in objs})


def hold(objs):
    """Takes `objs` out of the exporter's sight. release() puts them back."""
    for i, o in enumerate(objs):
        o[HELD] = o.name
        o["amt_ignore"] = True
        o.name = f"amt_left_out_{i}"


def release():
    """Every object an export left out has its name back (also after one that never finished)."""
    for o in [o for o in bpy.data.objects if HELD in o]:
        was = o[HELD]
        del o[HELD]
        if "amt_ignore" in o:
            del o["amt_ignore"]
        o.name = was


class Before:
    """The scene and the model it works from, as they are before an export of only some of its meshes:
    that export makes a file of its own, and the scene goes on being the whole model it was."""

    def __init__(self, context, M):
        from types import SimpleNamespace
        self.M, sw = M, context.scene.SWOMT
        self.path = sw.AssetPath
        self.data = self._read()
        self.t = SimpleNamespace(touched=lambda: [], _staged=M._staged_state(M.asset), _links=M._links_snapshot(context))
        ids = [context.scene, *bpy.data.collections, *(o for o in bpy.data.objects if o.type in {'MESH', 'ARMATURE'})]
        self.props = [(i, {k: self._plain(i[k]) for k in i.keys() if k.startswith("amt_") or k.startswith("afop")}) for i in ids]
        self.graphs = {}                       # the scene's graph objects, and their .bak, as the files are now
        try:
            GU = M.graph_ui
            for link in GU._gs(context).links:
                for g in {link.path, GU.MG.working_path(link.path)}:
                    for q in (g, g + ".bak"):
                        self.graphs[q] = self._bytes(q)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {e}")
        self.names = [(i, i.name) for i in ids if not isinstance(i, bpy.types.Scene)]
        self.names += [(o.data, o.data.name) for o in bpy.data.objects if o.type == 'ARMATURE']

    @staticmethod
    def _plain(v):
        return v.to_dict() if hasattr(v, "to_dict") else v.to_list() if hasattr(v, "to_list") else v

    @staticmethod
    def _bytes(path):
        try:
            with open(bpy.path.abspath(path), "rb") as f:
                return f.read()
        except (OSError, ValueError):
            return None

    def _read(self):
        return self._bytes(self.path) or b""

    def _graphs_back(self):
        """The scene's graph objects are for the whole model: what the export made of them for the
        part is taken back (written as _MOD, the part's copies are files of their own and stay).
        -> the files put back."""
        import os
        back = []
        for q, was in self.graphs.items():
            if self._bytes(q) == was:
                continue
            try:
                if was is None:
                    os.remove(bpy.path.abspath(q))
                else:
                    with open(bpy.path.abspath(q), "wb") as f:
                        f.write(was)
                if not q.endswith(".bak"):
                    back.append(os.path.basename(q))
            except OSError as e:
                print(f"[AFoPMT] {e}")
        return back

    def restore(self, context):
        """-> the graph objects put back as they were ([] for none), or None when the export replaced
        the model's own file: the scene's model is then that file."""
        if self.path and self._read() != self.data:
            return None
        back = self._graphs_back()
        for i, d in self.props:
            for k in [k for k in i.keys() if (k.startswith("amt_") or k.startswith("afop")) and k not in d]:
                if k != HELD:
                    try:
                        del i[k]
                    except (KeyError, TypeError):
                        pass                   # (a setting of the add-on's own, not a note)
            for k, v in d.items():
                if k in i and self._plain(i[k]) == v:
                    continue
                try:
                    i[k] = v
                except TypeError:
                    pass
        for i, n in self.names:
            if i.name != n:
                i.name = n
        try:                                   # (graph objects the export changed in memory: read again from disk)
            for link in self.M.graph_ui._gs(context).links:
                self.M.graph_ui.forget_graph(link.path)
        except Exception as e:                 # noqa: BLE001
            print(f"[AFoPMT] {e}")
        self.M._after_undo(context, self.t, self.path)
        return back


def draw(group, context, asset, opt):
    """The dialog's Include group."""
    sw = context.scene.SWOMT
    group.use_property_split = True            # (as the FBX export lays its own out)
    group.use_property_decorate = False
    col = group.column(heading="Limit to")
    col.prop(sw, "export_selected")
    col.prop(sw, "export_visible")
    col.prop(sw, "export_active_collection")
    opt(group.column(), "export_armature", asset is not None and bool(asset.bones))
    if not limited(sw):
        return
    took, left = split(context, asset)
    a, b = names(took), names(left)
    col = group.column(align=True)
    opt(col, "export_left_out", asset is not None and bool(b), text="Left out")
    if not a:
        col.label(text="Nothing within these limits to export", icon="ERROR")
        return
    col.label(text=f"{len(a)} of {len(a) + len(b)} meshes exported", icon="INFO")
    for n in b[:6]:
        col.label(text=n, icon="REMOVE")
    if len(b) > 6:
        col.label(text=f"... and {len(b) - 6} more left out")
    if b and asset is not None and sw.export_left_out == 'REMOVE' and not sw.keep_original_names:
        col.label(text="Under the same name, the model loses these", icon="ERROR")
