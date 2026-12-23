"""The panel's optional sections, each switched on and off by the tickbox before its title.

A section switched off is folded away to its title row, and the work it does by itself stops:
  graph    - the model's graph object is linked on import and updated by an export. Off: an export
             writes the .mmb only, and says which meshes and textures the game then won't show.
  items    - Items: the graph objects an item uses, to add one or take one out.
  anim     - the Animations section lists the skeleton's animations when it is opened.
  physics  - Dangle physics (.mreflex).
Their own buttons and File menu entries still work when they are called. Model settings and
Materials and textures are always there: they have no tickbox.

The choice is kept in the tool's settings file, so it holds for every scene and after Blender is
restarted. Every section starts switched off. From 0.2.51 that goes for someone who used the tool
before as well, once (REV below): what they tick after that is kept."""
NAMES = ("graph", "items", "anim", "physics")
REV = 2                                        # (the settings file's choices are from this layout of sections)

LABELS = {
    "graph": ("Graph objects",
              "On: the model's graph object is linked when it is imported and updated by each export. "
              "Off: an export writes the .mmb only and never changes a graph object (it says which new "
              "meshes and textures the game then won't show)"),
    "items": ("Items", "Show the Items section: the graph objects an item (.blueitemtype) uses, to add one or take one out. "
                       "On: the items that use the loaded graph object are found when a model is imported"),
    "anim": ("Animations", "Show the Animations section: the skeleton's animations, listed when it is opened"),
    "physics": ("Dangle physics", "Show the Dangle physics section (.mreflex, experimental)"),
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
        mem = GU._memory()
    except Exception:                          # noqa: BLE001
        mem = {}
    got = mem.get("features") if isinstance(mem, dict) else None
    if isinstance(got, dict) and mem.get("features_rev") == REV:
        for n in NAMES:
            _state[n] = bool(got.get(n, False))
    else:                                      # (a first install, or choices from before 0.2.51: all off)
        for n in NAMES:
            _state[n] = False
        _save()
    return _state


def _save():
    GU = _gu()
    try:
        mem = GU._memory()
        mem = dict(mem) if isinstance(mem, dict) else {}
        mem["features"] = {n: bool(_state.get(n, False)) for n in NAMES}
        mem["features_rev"] = REV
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
        return bool(_load().get(name, False))
    except Exception:                          # noqa: BLE001
        return False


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
        if not value:
            return
        try:                                   # (ticked: the section opens - its arrow still closes it)
            import bpy as _b
            sw = _b.context.scene.SWOMT
            was_open = bool(getattr(sw, "sec_" + name, False))
            if not was_open:
                setattr(sw, "sec_" + name, True)
            if name == "anim" and was_open:    # (already open: opening it didn't list them)
                from . import anim_io
                anim_io.find_when_opened(_b.context)
        except Exception:                      # noqa: BLE001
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
