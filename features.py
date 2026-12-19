"""The panel's optional sections, each switched on and off by the tickbox before its title.

A section switched off is folded away to its title row, and the work it does by itself stops:
  graph    - the model's graph object is linked on import and updated by an export. Off: an export
             writes the .mmb only, and says which meshes and textures the game then won't show.
  anim     - the Animations section lists the skeleton's animations when it is opened.
  physics  - Dangle physics (.mreflex).
  tools    - Mesh and skeleton tools.
  config   - Game config (force LOD0).
Their own buttons and File menu entries still work when they are called.

The choice is kept in the tool's settings file, so it holds for every scene and after Blender is
restarted. A first install starts with the simple set (graph objects on, the rest off); someone who
used the tool before (the settings file is already there) starts with everything on, as before."""
import os

NAMES = ("graph", "anim", "physics", "tools", "config")
OFF_WHEN_NEW = ("anim", "physics", "tools", "config")

LABELS = {
    "graph": ("Graph objects",
              "On: the model's graph object is linked when it is imported and updated by each export. "
              "Off: an export writes the .mmb only and never changes a graph object (it says which new "
              "meshes and textures the game then won't show)"),
    "anim": ("Animations", "Show the Animations section: the skeleton's animations, listed when it is opened"),
    "physics": ("Dangle physics", "Show the Dangle physics section (.mreflex, experimental)"),
    "tools": ("Mesh and skeleton tools", "Show the Mesh and skeleton tools section"),
    "config": ("Game config", "Show the Game config section (force LOD0)"),
}

_state = {}                                    # (read once from the settings file)


def _gu():
    from . import graph_ui
    return graph_ui


def _load():
    if _state:
        return _state
    GU = _gu()
    try:
        existed = os.path.isfile(GU._memory_file())
        mem = GU._memory()
    except Exception:                          # noqa: BLE001
        existed, mem = True, {}
    got = mem.get("features") if isinstance(mem, dict) else None
    if isinstance(got, dict):
        for n in NAMES:
            _state[n] = bool(got.get(n, True))
    else:
        for n in NAMES:
            _state[n] = existed or n not in OFF_WHEN_NEW
        _save()
    return _state


def _save():
    GU = _gu()
    try:
        mem = GU._memory()
        mem = dict(mem) if isinstance(mem, dict) else {}
        mem["features"] = {n: bool(_state.get(n, True)) for n in NAMES}
        GU.write_memory(mem)
        try:
            GU._memory_cache.clear()
        except Exception:                      # noqa: BLE001
            pass
    except Exception as e:                     # noqa: BLE001
        print(f"[AFoPMT] the sections switched on and off couldn't be saved: {e}")


def on(name):
    """Is this optional part switched on?"""
    try:
        return bool(_load().get(name, True))
    except Exception:                          # noqa: BLE001
        return True


def set_on(name, value):
    _load()
    _state[name] = bool(value)
    _save()


def forget():
    """Read the settings file again next time (another settings file in use, or it was changed)."""
    _state.clear()


def _prop(name):
    import bpy

    def get(self):
        return on(name)

    def set_(self, value):
        set_on(name, value)
        if name == "anim" and value:           # (switched on with the section already open: list them)
            try:
                import bpy as _b
                sw = _b.context.scene.SWOMT
                if getattr(sw, "sec_anim", False):
                    from . import anim_io
                    anim_io.find_when_opened(_b.context)
            except Exception:                  # noqa: BLE001
                pass
    label, desc = LABELS[name]
    return bpy.props.BoolProperty(name=label, description=desc, get=get, set=set_)


def register():
    import bpy
    for n in NAMES:
        setattr(bpy.types.WindowManager, "amt_feat_" + n, _prop(n))


def unregister():
    import bpy
    for n in NAMES:
        try:
            delattr(bpy.types.WindowManager, "amt_feat_" + n)
        except Exception:                      # noqa: BLE001
            pass
    _state.clear()
