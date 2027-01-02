# AFoP Mesh Tool

A Blender add-on for modding the models of *Avatar: Frontiers of Pandora*. Import a game model (`.mmb`), change it in Blender, and export it back in a form the game loads, along with the files that go with it.

Based on [SWOutlawsMeshTool](https://github.com/AlexP0/SWOutlawsMeshTool) by [AlexP0](https://github.com/AlexP0). By JasperZebra, J-Lyt and SaintBaron.

## What it does

- **Imports models** with their skeleton, weights, UVs, materials and textures.
- **Exports models** the game reads: edited meshes, new meshes, removed meshes, renamed meshes, changed skeletons.
- **Keeps the graph object in step.** The `.mgraphobject` that tells the game how to draw the model is updated with every export: mesh names, bounds, textures.
- **Reads straight from the game**, so nothing has to be extracted by hand first (needs Tsaheylu Extractor).
- **Edits which models an item shows** (`.blueitemtype`).
- **Imports and exports animations** (`.anim`).
- **Edits dangle physics** (`.mreflex`, experimental).
- **Updates itself** from this repository's releases.

## Install

Needs Blender 5.0 or newer.

1. Download the latest `AFoPMeshTool-vX.Y.Z.zip` from [Releases](https://github.com/SaintBaron/AFoPMeshTool/releases). Don't unzip it.
2. In Blender: **Edit > Preferences > Add-ons**, the arrow in the top-right corner, **Install from Disk...**, and pick the zip.
3. Tick **AFoP Mesh Tool** if it isn't ticked already.

The panel is in the **Scene** tab of the Properties editor (the cone and spheres icon), under **AFoP Mesh Tool**.

**Updates:** the bottom row of the panel shows the installed version and offers a newer release when there is one. It only checks when Blender's *Allow Online Access* preference is on. The previous version is kept and can be restored from the same row.

## Quick start

1. **File > Import > AFoP Model (.mmb)** and pick a model. Its meshes, armature, materials and textures come into the scene.
2. Edit it as you would any Blender model.
3. **File > Export > AFoP Model (.mmb)**.

That's the whole loop. The scene is the model: whatever is in the model's collection when you export is what gets written.

## Editing a model

| You do this in Blender | The export does this |
|---|---|
| Edit a mesh (move, sculpt, replace its geometry) | Writes the new geometry, normals, tangents, weights and UVs |
| Add a mesh object to the model's collection, or parent it to the armature | Adds it to the model as a new mesh |
| Delete a mesh object | Removes that mesh from the model |
| Delete all of a mesh's geometry but keep the object | Keeps the mesh in the model, drawing nothing |
| Rename an object | Renames the mesh |
| Give one object several materials | Writes one mesh per material, as the game has them |
| Add, remove, move or re-parent bones | Rewrites the skeleton, and every mesh follows |
| Rename the collection | Writes the model under the new file name |

Meshes you didn't touch are left byte for byte as they are in the file.

You don't need a game model to start from: with nothing imported, the export builds a new model from the meshes and armature in the scene.

### Replacing a mesh and keeping its weights

If you swap a mesh's geometry for another model's and need the original weights back, import the same model again. The tool asks what you want:

- **Import as a new copy** brings in a whole second copy (`<model>.001`, with its own armature) to transfer weights from. It isn't part of the model and exports leave it out. Delete it when you're done.
- **Replace the existing one** removes the model's meshes from the scene and imports them fresh from the file.

## Exporting

The export dialog has a few options; the defaults are the safe ones.

- **Write new files as _MOD** (on): every file the export would replace is written as `<name>_MOD` instead, so your originals are untouched. Turn it off to write under the original names; you can then choose whether the original is kept once as `.bak`.
- **Include > Limit to**: export only the **Selected Objects**, the **Visible Objects** or the **Active Collection**. With more than one ticked, a mesh has to meet them all. The dialog lists what is left out. *Left out* decides what becomes of those meshes: **Not in the file** (the exported model has only what you chose; your scene keeps everything) or **As in the original** (they stay in the model as its file has them). Turn **Armature** off to leave the model's skeleton as it is.
- **Export LOD0 only** (on): each mesh is written with a single level of detail, which the game shows at every distance. Turn it off to have LOD1 to LOD3 made from your LOD0.
- **Write as**: the `.mmb` version to write. The latest is the default.

If an export fails part-way, every file it touched is put back.

## The panel

Sections with a tickbox can be switched off if you don't use them.

**Model settings**
One box per mesh, showing its LOD count and the settings the game reads from the model. Anything that needs filling in is flagged. Also holds *Add bones from another .mmb*.

**Materials and textures**
*Find and load materials* rebuilds the model's Blender materials from its graph object and textures. For banshees, a pattern dropdown applies a `banshee_pattern_data` file.

**Graph object (.mgraphobject)**
The graph object is what the game uses to draw a model. Load one (the tool finds the model's own when it can) and every export keeps it in step with the model. From here you can also:
- add or remove a model in the graph;
- change shader values per mesh in the **Look** box;
- **Save** or **Save as...** without exporting the model.

Textures on your Blender materials are written into the graph on export. PNG and JPG images are converted to the game's `.dds` for you.

**Items (.blueitemtype)**
Lists the graph objects an item uses, so you can add one or take one out. Items are found from the loaded graph object or by searching by their in-game name. **Save** or **Save as...** writes the change.

**Animations (.anim)**
Lists the animations made for the loaded skeleton and imports the one you pick onto the armature. You can also import an `.anim` file directly, and export an action as a new `.anim`.

**Dangle physics (.mreflex, experimental)**
Edits the gravity, stiffness and limits of a model's dangling parts.

## Reading from the game

Point the tool at your Tsaheylu Extractor folder and it reads files directly from your installed game. It looks for the extractor and the game by itself when Blender starts.

Once it is set up:
- search for a model by name in the panel and press **Import**; it is pulled with its cloth and graph objects and loaded;
- anything a model needs later (shaders, textures, animations) is pulled when it's asked for;
- any other game file can be found and pulled too.

Pulled files are exact copies of the game's, placed at their game path. A file already in your folder is never replaced. Without the extractor, the tool works on loose files you've extracted yourself.

## Good to know

- **Undo works.** Each import and each panel action is one Ctrl+Z step.
- **Objects are exported as you see them**: modifiers and shape keys are applied, and an object moved or scaled in Object mode is written where it is.
- **Reference objects**: give any object the custom property `amt_ignore` and the tool leaves it out of everything.
- **Backups open as what they back up**: a `.mmb.bak` can be imported like the model it came from.
- **Supported models**: `.mmb` versions 11 to 17.

## Problems

- *The panel isn't there*: check the add-on is ticked in Preferences, and look in the **Scene** tab of the Properties editor.
- *"No update available" when you expected one*: updates come from this repository's Releases only, and only when *Allow Online Access* is on.
- *A model imports without textures*: its graph object or textures weren't found. Set up *Reading from the game*, or put the extracted files at their game paths (the folders from `blue/` down), then press *Find and load materials*.
- *The game doesn't show your change*: with **Write new files as _MOD** on, the files are written beside the originals under a new name. The game loads the original names.

For anything else, open an [issue](https://github.com/SaintBaron/AFoPMeshTool/issues) with the model's name and what you did.
