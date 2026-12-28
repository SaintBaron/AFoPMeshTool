Based on the work by [AlexP0](https://github.com/AlexP0) for [SWOutlawsMeshTool](https://github.com/AlexP0/SWOutlawsMeshTool)

**Installation**
1. Click the green '<> Code' button and then 'Download ZIP'
2. In Blender, Go to 'Edit > Preferences'
3. Go to Add-ons
4. Click the little downward arrow top-right corner
5. Install from Disk...
6. Select the .zip file you downloaded.

**Usage**
1. Find the 'AFoP Mesh Tool' panel in the Scene Properties tab (the little cone and spheres)
2. Select an .mmb asset
3. Click Load
4. Click Import on the mesh you want
5. Make changes to your mesh
6. With the mesh selected, Click Export

**Import and export from Blender's File menu**

*File > Import > AFoP Model (.mmb)* loads a model and brings LOD0 of every mesh into the scene. *File > Export > AFoP Model (.mmb)* writes the scene as a model, suggesting the collection's name for the file. These are the only way in and the only way out: there are no other import or export operators.

Export only needs something in the scene - a model file doesn't have to be loaded:
- **With a model loaded**, it is the base: its skeleton, vertex formats and the meshes you didn't touch.
- **With none loaded**, the model is built from the scene, laid out as the game's own models are - four LODs per mesh, the smallest in the always-loaded part of the file and the others streamed after it (LOD2, LOD1, LOD0), with the LOD records' stream offsets running through them as the game's do: the skeleton from the scene's armature (or one root bone if there isn't one), every mesh object a mesh (one per material), in the game's own 16 + 12-byte vertex layout (int16 positions, 4 weights per vertex, normal, tangent, one UV set). Vertices with no weights are weighted to the bone the object hangs from, or the first bone, so static objects need no rigging. Header bounds, totals and the most influences per vertex are measured from the written geometry. The per-UV-set float in the mesh header is estimated from the geometry (the area-weighted mean of sqrt(triangle area / UV area); within 6% of the game's value at the median over 533 of its meshes). The 4-byte stamp after the header size is different in nearly every game file (370 distinct values in 378 files), so it's an identifier rather than something computed from the model; a stamp of our own is written.
- Objects are taken as they are seen in the scene: Blender's z-up becomes the game's y-up, and an object moved or rotated in Blender is exported where it is.

**The output file is named by the collection**

The exported `.mmb` takes the name of the model's collection in Blender. Rename the collection (e.g. `p_head_01_f` -> `my_head`) and the next export writes `my_head.mmb` next to the loaded file - the loaded file isn't touched - and the armature and the linked graph objects follow the new name. While the collection keeps the model's own name, exports go where they always did (a `_MOD` copy, or over the file with *Overwrite existing file*). The old *Rename MMB File* button is gone, and names are no longer limited to the old name's length.

**The model follows the scene (Export)**

- **Nothing has to be imported.** Load the model file (it's the base: skeleton and vertex formats come from it), put mesh objects in the scene, and export - *Export* is available whenever the scene has a mesh object. With no model collection or armature in the scene, every mesh object in the scene is the model's, Blender's z-up space is turned into the game's y-up, and the file is named by the collection the objects are in. The model's own meshes you haven't imported are kept as they are.
- **Several materials on one object = several meshes**, as the game has them (one mesh, with its own graph nodes, per material). The faces of the object's first material are its mesh; the faces of each other material become a mesh named `<mesh>_<material>` (e.g. `eyelashes_Glitter`) - added the first time, written into that mesh after. It's copied from its own mesh, so its format and skinning match, and in every linked graph it gets its own nodes (copies of the parent mesh's, or of the mesh whose shader suits its textures) with **its material's** textures. Your Blender objects aren't changed: the split exists only while exporting. Remove the second material and its mesh is removed on the next export.

- **Delete a mesh's object** from the scene and the mesh is taken out of the model on the next export: its header and its data go, the other meshes move up, and its graph nodes go with it. **Empty an object** (delete all its geometry, keep the object) and its mesh stays in the model, drawing nothing - for a mesh other game files still expect to find. Give the object geometry again and it is a mesh again, with its other LODs made from it. Only meshes that were in the scene count. Models with cloth keep deleted meshes as empty ones, because their `.mcloth` counts on them.
- **Add a mesh object** to the model (in its collection, or parented to its armature) and it becomes a **new mesh** of the model - written after the game's meshes, which are never overwritten for it. Nothing has to be named like the game's meshes: the new mesh takes the object's name (without `.001` or `_LODn`), and the object is renamed `<name>_LOD0` so later exports know it.
  - It's built on the model mesh closest to it (same skinning, most of its vertex groups among that mesh's bone slots), so its vertex format and header are the game's own; bone slots are added for vertex groups that mesh lacks.
  - LODs: `<name>_LOD1`, `_LOD2`... objects are used if you make them; otherwise every LOD gets the LOD0 geometry.
  - Its bounds in the mesh header are measured from the written geometry (the 48 bytes after a mesh's name: AABB, centre, and three radii, over all LODs).
  - An object with the custom property `amt_ignore` is left out (reference meshes and the like). An object with no UV map is written with empty UVs.
- Single-LOD *Export* doesn't add or remove meshes; *Export* does.
- **Export LOD0 only** (export options, on by default). Every mesh of the model is written with one LOD, its LOD0, which the game shows at every distance; the file holds no LOD1 to LOD3, so it is smaller. Cloth meshes keep their LODs. Off: a mesh you changed or added is written with LOD0 to LOD3, the lower ones made from your LOD0 with Blender's Decimate (to the share of triangles the model's own LOD keeps, or half the LOD before; meshes under 250 faces keep the LOD0 geometry), and meshes you didn't touch keep the LODs they have. `<mesh>_LOD1` to `_LOD3` objects you made yourself are written either way.
- **The scene is the authority.** The model is made from the scene and the export never changes the scene: no objects are replaced, added or copied, and nothing is read back from the file. What is in the model's collection is what the model holds - its meshes (one per material of each object) and its skeleton.
- **The skeleton is the armature's.** Add a bone to the armature and it is added to the model (after the others, under its parent); delete one and it is removed; move one or give it another parent and it is rewritten. Every mesh's bone slots follow: the index, and for a bone that moved the bind matrix, so the mesh sits at rest where it did. A deleted bone that a mesh is still skinned to hands its slot to the nearest kept bone above it; if that bone already has a slot in the mesh, the deleted bone is kept and the export says so. Blender's bones can't hold everything a model's bones do (no scale, their own roll), so each bone is noted as it was read and only bones that changed since are rewritten - by how they changed. An armature imported with an older version has no such notes: added, deleted and reparented bones are still followed, moved ones aren't until the model is imported again.
- **Cluster data is rebuilt.** Many game meshes (`lod_info_type` 2) carry, per LOD, a second copy of their geometry cut into GPU clusters of up to 64 vertices and 64 triangles, stored after the ordinary LOD data; the game draws from it, and each cluster vertex carries its own copy of the skin weights. After an export every mesh that was written (and any whose cluster data no longer counts its triangles) gets that data rebuilt from the LOD data now in the file: clusters, re-quantised positions, copied vertex bytes, culling data (static meshes: a sphere and a box, the form the game uses for clusters without a back-face cone; skinned meshes: the bone slot and a sphere 4 times the tight one, the most the game's own were seen to allow), and the LOD records' seven offsets. Each rebuilt section is read back and compared with its LOD before the file is written; untouched meshes keep the game's own sections byte for byte. If the file's sections are out of step, all of them are rebuilt. The format is in `meshlet.py` (from Joss's v0.1.75 branch, checked against 250 sections of the game's files). If a rebuild fails, or a mesh has an empty LOD (the game has no clustered mesh with one), those meshes are written as plain LOD meshes without cluster data instead; there is no setting for this.
- **Tangents.** A mesh whose vertex count changed gets the tangents Blender computes from its UVs, written as the game stores them: four int8 (x, y, z, and the handedness as +127 or -127) after the normal. Earlier versions copied the old model's tangent bytes by vertex number onto new geometry.
- **One import, one export.** *File > Import > AFoP Model* loads a model and brings LOD0 of every mesh into the scene; a mesh the model holds with no geometry comes in as an object with no vertices. *File > Export > AFoP Model* writes the scene. The older operators (load, import one LOD, import all LODs, export one LOD, export all LODs) are gone.
- **Overwrite existing file** decides where every export goes: ticked, the loaded model and the linked graph objects are overwritten (a graph's first overwrite keeps a `.bak`); unticked, `_MOD` copies are written and the originals are left alone. File > Export opens on the same file name.
- **No mesh list and no per-mesh tools in the panel.** The scene is the model: what is in the model's collection is what gets exported. Rename an object and its mesh is renamed (any length); delete it and the mesh is taken out of the model; add one and a mesh is added. Weight a mesh to a bone it has no slot for and the slot is added on export. Other LODs are made from LOD0. UVs are scaled in Blender's UV editor. The one skeleton tool left is *Add bones from another .mmb*, for bones the model doesn't have.
- **Changed objects are written whole** (positions, normals, weights, UVs): *Export Normals / Weights / UVs* are on by default and are only there to switch one off. Objects that are exactly what was read from the model are not written at all; with nothing changed, the export is an exact copy of the file.
- **No `_MOD` copies.** Every export replaces the file it is for - the model, its `.mcloth`, the loaded graph objects, the `.mreflex` - and the first version it replaces is kept once as `<name>.bak` (a later export never overwrites a `.bak`, so it stays the file you started from). *Overwrite existing file* is gone. A collection renamed in Blender, or another name typed in the export dialog, still writes a new file. Old `_MOD` graph copies are no longer opened in place of the graph they were made from: load them directly if you want them.
- **One panel.** *AFoP Mesh Tool* in Scene properties holds everything, in sections that open and close: the model, model settings (with the mesh and skeleton tools), materials and textures, graph objects, animations, dangle physics, and the version row.
- **Graph object: load one, press Update.** The section is two buttons: *Load .mgraphobject...* (reads the file, writes nothing; loading another replaces it) and *Update* (writes it; every model export does too). A closed *More* box holds the rest: *Find* (lists the graph objects under the game folder that name the loaded model), shader names, the last change log and editing the graph by hand.
- **From the upstream tool (refactor-dev v0.1.139)**, working on loose files:
  - *Materials*: **a model is imported with its materials and textures** (*Load materials and textures* in the import dialog, on by default; **Find and load materials** in the panel does it again). The model's graph object is found the way upstream finds it - by name (the model's own name, then names that start alike, then names sharing words), then by what is inside: it has to name this very model and hold textures - among the linked graph, the loose game files (`<top folder>/graph objects/`), and the game itself when *From the game* is set up; a model drawn by several graphs gets each mesh from the graph that has it. Textures that aren't among the loose files are pulled from the game. The same graph object is **loaded in the Graph Objects section** (*Load its graph object* in the import dialog, on by default), ready for Update; when several graphs draw the model the best is loaded and the others are listed switched off. Nothing is written until Update or an export. A graph that draws **another** model is said so under its name, with **Use in place of <model>**: on Update that model's mesh nodes are pointed at the loaded model (a graph that draws several models asks which one; the others are left as they are). **Cloth, physics and skeleton** (a box under the loaded graph): a graph names the model's `.mcloth` on a `prefab:Cloth` node, its `.mreflex` on a `prefab:Reflex` node and its skeleton's model on a `prefab:Skeleton` node. The box lists them, each file editable (a game path) with a button to use the loaded model's own file. On Update, when the model's file name changed or the model takes another's place in the graph, the Cloth and Reflex nodes that named the old model's files (exactly `<model>.mcloth`, `<model>.mreflex` or `<model>_reflex.mreflex`) are pointed at this model's, asset name included - *Cloth follows the model*, *Dangle physics follows the model*, and *Only when the file is there* (on: a node is left alone, with a note, when the model has no such file beside it). A `prefab:AnimSys` node's `.manimsys` belongs to the rig and is never touched. **Build from <graph>** builds from a graph you choose, using upstream's shader profiles. Textures are looked up by their game path in the game folders the graph sits in (blue/, dlc1/...); the game's STF textures are converted to a .dds in an `afop_textures` folder next to the .blend (nothing is written into the game folders). A built material's own game textures are left alone on export; an image you swap in is picked up as before.
  - *Banshee patterns*: with a banshee loaded, **Apply Banshee Pattern...** takes a `banshee_pattern_data_*` file from the loose game files.
  - *Dangle physics*: the model's `.mreflex` (same name, next to it) is read on import; gravity, force response, stiffness, motion retention and angular limits of each dangle node can be edited and saved (a `_MOD` copy, or over the file with *Overwrite existing file*). Experimental upstream too.
  - *Vertex rows from the declaration*: positions, weights and bone indices are read and written from the mesh's own vertex declaration instead of being guessed from the row size (older code remains as a fallback).
  - *Removed meshes are faceless*: every LOD's index count is 0, so nothing is drawn; a mesh removed by the upstream tool is recognised too.
  - *Export pose as rest pose* is an option in the export dialog.
  - *Cloth*: the paired `.mcloth` is rewritten with upstream's newer cloth code. It reads both mapping layouts the game uses (the older code found no cloth rows at all in two of the game's three cloth presets) and every cloth piece of a file (the older code handled only the first); a sim mesh may grow past its original vertex count; *Force cloth recook* is in the export dialog. On top of upstream: cloth stored as int16 positions and packed int8 normals (the game's real cloth) is decoded too - upstream skipped the sim section and the rows of added vertices there. Rows computed from that decoding match the game's own stored rows (exactly on the presets, within half a quantisation step for positions on the skelsuit). An export that changes no cloth mesh copies the `.mcloth` byte for byte, and editing one cloth piece leaves the others byte for byte. If the cloth file can't be rewritten the model is still written and the export says so in an error.
- **Import and export are in File > Import / Export > AFoP Model (.mmb), not in the panel.** The export file dialog carries *Overwrite existing file* (ticking it moves the file name between the `_MOD` copy and the loaded file; picking the loaded file by hand counts as ticking it) and the export options. The panel keeps the tools that aren't import or export: normals, pose as rest pose, bones from another model, the LOD preset file, and the graph objects.
- **UVs past 0-1 are stored whole.** A UV set stored on the 32767 scale holds -1..1; UVs beyond that used to be clamped at 1 without a word (the old *Scale UVs* button existed to squeeze them in). Now such a mesh is switched to the game's wide scale (-8..8, same bytes per vertex, 1/4096 steps) with all its LODs. Beyond 8, or in a 0-1-only set, the export says what was clamped.
- **Graph updates go by what the files and the scene hold, not by what the last export did.** A mesh of the model that is one material's faces of a scene object gets a node if the graph has none - also when the model already had that mesh from an earlier export and the graph is a fresh copy of the game's. A node whose box is another shape's than the mesh the model holds (size or centre off by more than 15%) gets the mesh's own box, and the old model's own normal and material maps are replaced by the game's neutral ones (`sd_flat_normal_128_n.dds`, `sd_gn_default_rough_plastic_m.dds`) - what the game's own graphs put on a slot with no map of its own. This holds for **Link & Update** and **Update Now** as well as for exports.
- **Graph check.** After every graph update the tool checks that each drawn mesh of the model has a node and that every image texture on the scene's materials is on a node. Anything missing is reported as a warning starting with `INCOMPLETE`.
- **LOD data layout.** Inside a mesh's buffer every stream starts on one of its own elements: the first stream at a multiple of its stride, the second at a multiple of its stride, the indices at a multiple of their width, and each LOD ends where the next one's first stream can start; the gaps hold `0x7FFA`. The game addresses streams by element number, so a stream that starts between elements is read from the wrong place. After every export any mesh that breaks this is re-laid (exports of earlier versions could break it for added and resized meshes).
- **Index width.** The game reads a mesh's index width from one flag in its header. A mesh with a LOD over 65,535 vertices has every LOD widened to 32-bit indices and the flag set.
- **UV islands are kept apart.** The model stores one UV per vertex, Blender one per face corner. On export, vertices are split wherever UV islands meet (in any UV set), whether or not those edges are marked as seams - otherwise triangles along island borders stretch across the texture. A mesh with one UV set gets a copy of it as the second set, as the game's meshes have.
- **Replaced meshes drop the old model's maps.** When a replaced or new mesh gets textures from its material, the slots still holding the old model's own maps (e.g. the old `_n` and `_m`, made for the old UVs) are cleared, so the shader's neutral defaults apply instead of the old maps laid over the new UVs. Shared detail maps stay.
- **Bounds follow replaced geometry.** A mesh whose header bounds no longer hold its geometry after an export has them re-measured (model header, totals, and its nodes' `AABBMin` / `AABBMax` / `center` / `radius` in the linked graphs) - stale bounds make the game cull or clip it. Unchanged game meshes keep the game's values.

**Graph objects (.mgraphobject)**

A model is drawn in the game by the mesh nodes of its graph objects: each node names the model (`ModelFile`), one mesh in it (`MeshName`), its bounds, its shaders and the textures and values wired into it. You point the tool at the files; it does the rest.

*When the file is written* - the `.mgraphobject` on disk is updated and written at three moments: when you link it (**Link & Update .mgraphobject...**), when you press **Update Now (writes <file>)**, and on every export. The button shows the file it writes.

*What you point it at*
1. **The graph objects** - load the .mmb, click **Link & Update .mgraphobject...** in the *Graph Objects* sub-panel and pick the graph object(s) that use the model (several at once for variants: a, b, _cin...). Binary or SJSON text, both `.mgraphobject`: the tool tells them apart by their contents. Remembered per model.
2. **Textures** - in a mesh's row, the texture button: pick that mesh's `.dds` or `.png` files (PNGs are written as `.dds` unless the convert option is off, see below). Each goes in the right slot of the mesh's nodes, in every linked graph:
   - by the end of the file name against the texture the slot has now (`_d` colour, `_n` normal, `_m` material, `_h` height...), or a same-named texture (`..._workbench_m` goes where `..._workbench_m` was);
   - several slots with the same ending: the one belonging to the mesh's own set (`p_mouth_01_n` rather than a shared detail normal), then the plain slot before a variant (*Normal* before *Sarentu Scar Normal* before *Detail Normal*);
   - a slot set by another node (the character's customisation on heads and bodies) is taken over when one of your textures belongs there - the customisation input is replaced by your texture;
   - files that fit no slot are listed.
   The files must sit at the game path they will load from - anywhere on disk, as long as the folders from `blue/` (or `snowdrop/`, `dlc1/`...) down are the game's path. That path is what's written into the graph.
3. **Shaders (optional)** - **Shaders...** : pick the `.mshader` files, or a folder of them. Shader pins then show their names (*Color*, *Detail Tiling*...) instead of numbers, textures can fill slots that have no texture yet, and placing is surer. Remembered.

*What it does by itself*
- **Textures from your materials**: on every export, the image textures in each mesh's Blender material (its LOD0 object) go into the slots of that mesh's nodes - by the input they feed (Base Color, a Normal Map, Roughness / Metallic, Alpha, Emission, Height) or by the end of their file name. They replace whatever the slot had, including the character's customisation input on heads and bodies. `.dds` files are used as they are. With **Convert PNG / JPG textures to .dds** on (an export option, on by default; also under More in the graph section, since Update follows it), any other image Blender opens (`.png`, `.jpg`, `.tga`...) is written as a `.dds` - uncompressed RGBA8, one mip, DX10 header, marked sRGB for colour textures (so they aren't shown washed out) and plain for normal / material / mask textures - next to it if it's under a game folder, otherwise next to the model, and the graph names the `.dds`. With it off, a `.png` stays a `.png`: the game reads a `.png`'s numbers as light levels rather than sRGB colour, so an ordinary colour one shows pale, and the tool writes a converted copy, same file name, in a `game_png` folder that the graph names instead (your own `.png` is never changed; ship the folder with the mod); data `.png` files are used as they are; other formats are still written as `.dds`. A texture under a game folder path (`.../blue/...`) is named by that path; one anywhere else is copied next to the exported model and named by the model's game folder, so it loads from where the model does. Meshes without image textures keep the graph's.
- **Look values: defaults first, then yours.** Besides its textures, a mesh node carries shader values that change how it looks. When a node first takes its colour texture from your material - a new node, or a game node whose texture you replaced - the ones known to restyle the game's own texture are set so yours shows as it is. That happens once: afterwards the values are yours. The rules come from a scan of all 3,197 of the game's shaders and go by what a value is, whatever shader it is on (618 shaders have at least one):
  - *Overlays* - Color Overlay, Tint, Overlay, Base Color Overlay, Overlay Color: blended over the colour texture, where mid grey changes nothing and lighter lightens (the game sets 0.86 on the hunting spear, which makes any texture pale). Set to the shader's own grey default (0.5 on nearly all; 1 on the few that multiply instead); a colour's alpha is kept. Left alone where the shader's default is a colour or a single number.
  - *Detail* - Detail Strength, Detail Intensity, Detail Normal Strength: how much of the detail normal map (the old model's wood grain, say) shows. Set to 0 (the shader's default is 1 on most shaders, so that isn't used).
  - *Fuzz Amount*: a cloth sheen. Set to 0.
- **The Look box** in the graph section lists every mesh's shader values that are plain numbers, by the shader's names, under the mesh and its shader. Type a new value and press **Update** to write it. **Defaults** sets the mesh's look values as above. **Save for shader** keeps the mesh's values - all of them - as that shader's defaults: from then on every mesh with that shader gets them when it first takes your texture, and from its Defaults button, in any model and any .blend (they are kept in the tool's settings file, `afop_mesh_tool_graphs.json` in Blender's config folder; the X forgets them). Values driven by other nodes (dirt, wetness, stains) aren't listed. The names come from the node's `.mshader`, found by itself in the game folder the graph sits in (`blue/shaders/...`, any letter case) or among the shaders you picked; without it the box says which shader is missing and nothing is changed.
- **Converted texture brightness** (an export option, also under More): colour textures the tool converts are written this much brighter or darker, measured in light; 1 is the image as it is. No shader value darkens white - an overlay leaves white white - and the game lights a pure white texture very brightly, so this is the way to bring a drawing on white down (try 0.8). Changing it rewrites the converted file on the next Update or export; your own images and any `.dds` you made yourself are never changed.
- **From the game (Tsaheylu Extractor).** Point the tool at your own Tsaheylu Extractor folder and it reads files straight out of the installed game, so nothing has to be exported by hand first. This is the same arrangement Pandora Paint uses - the same archive reader file, the same way of loading the extractor's reader, the same `pp_ooz` - and the tool looks for the extractor and the game by itself when Blender starts, in the background: Pandora Paint's own setup if it is installed, then Desktop / Downloads / Documents and Steam / Ubisoft Connect libraries (**Find automatically** looks again). In the panel's top box, open *From the game* to check or choose the extractor folder and the game folder, choose the folder pulled files go into (your folder of loose game files, laid out `blue/...`), then **Build file list** - a few minutes, once, and again after a game update. It runs in the background with a progress bar: you can keep working, and stop it (what was read is kept, and building again carries on from there). After that:
  - type words of a model's name, press **Import**: the model is pulled with its `.mcloth` and the graph objects named after it, and loaded;
  - whatever a model then needs and isn't among your loose files is pulled when it is asked for - the graph's shaders (pin names, the Look box), compound nodes, the textures of its materials;
  - any game file can be found and pulled (*Any file*).
  Pulled files are the game's exact bytes at their game path. A file already in your folder is never replaced.
- **How the game is read.** The game's archives are read with your Tsaheylu Extractor's own reader, loaded from the folder you point at (`sdf_reader.py`), and without that folder the game can't be read. The archive layout is read by `sdf_archive.py` (the reader Pandora Paint uses; MIT, derived from Tsaheylu Extractor's). Oodle is decoded by `pp_ooz`, a small open-source library (MIT; a C function around the `oozextract` crate, MIT; licences in `native/LICENSE.txt`) - bundled for every system Blender runs on: `native/linux-x86_64`, `native/linux-aarch64`, `native/windows-x86_64`, `native/windows-arm64` and `native/macos-universal2` (Intel and Apple silicon in one file, macOS 11+), all built from one source, which is kept with the tool's source rather than in the release. The tool loads the one for the system it is on. No `oo2core` DLL is ever loaded. On macOS, if the system refuses to load a library that came in a downloaded zip, clear the download mark once: `xattr -dr com.apple.quarantine <the add-on's folder>`.
- **Other models and other graphs.** The export says so when: the loaded graph object draws another model and nothing of this one (nothing in it is changed); other graph objects in the same folder draw this model too and were not updated (670 of the game's 2,259 models are drawn by several: `_cin`, `_codex`, `_character`... variants); the graph still names a bone that was removed from the skeleton; or the skeleton changed but the model's meshes are posed by a skeleton that isn't the model's own (the wearer's, a shared one). A shader whose only texture slot is just called *Texture* takes a colour texture there.
- **Replacing a model outright.** Delete every one of the game's meshes and add your own in the same export: the new meshes take their format from the meshes being removed, and their graph nodes are copied before the old nodes go. If the graph has no node left for the model (an earlier export removed them all), or none whose shader has a slot for your textures, the node is made from the graph as it was first opened.
- **Repeated exports settle.** An object written whole into one mesh is noted as being what the file now holds, so exporting an untouched scene again leaves the file byte for byte as it is. Once a mesh has been rewritten, its rows in the file are in the export's order, not the object's: colours, tangents, UVs and position scales are then written from the object rather than carried over by vertex number from rows that belong to other vertices.
- **What counts as a change.** Moving, turning or scaling an object in Object mode changes its mesh in the model, like an edit of its vertices does. Moving the model's armature as a whole changes nothing: meshes are measured against it. Modifiers and shape keys are written as the object shows them. Hidden objects are exported. Mesh names are plain ASCII (any other letter becomes `_`). If the model file is no longer on disk, the model is built from the scene.
- **New meshes** (see above) get nodes in every linked graph: copies of the nodes of the mesh whose shader has slots for the textures its material has (a texture kind the shader has no slot for would do nothing), with the mesh's own bounds.
- On every export, each linked graph (checkbox ticked) is updated and saved:
  - **Renamed meshes**: `MeshName` follows, on every node of that mesh.
  - **Renamed model file** (a renamed collection): every reference follows (`ModelFile`, and the Skeleton node's `MMAFile`, usually the model itself).
  - **Changed geometry**: the bounds (`AABBMin`, `AABBMax`, `center`, `radius`, `CylinderRadius`) move with the change in the mesh, so the game's own values stay where nothing changed.
  - **Removed meshes**: their nodes go, with constants only they used. **Reverted meshes**: their nodes come back from the original graph.
- **[+]** in a mesh's row shows a mesh the graph doesn't: its own nodes from the game's graph if it had any, otherwise copies of a single-pass mesh's nodes with the mesh's own bounds (`CylinderRadius` is copied and scaled, as it follows no geometry rule in the game's graphs). **[n]** removes them.

*Every change to the model is covered*
- **Model file**: name and, when the model sits under a game folder (`.../blue/...`), its folder too - `ModelFile` and the Skeleton node's `MMAFile` are the path the game will load it from.
- **Meshes**: renamed, removed, reverted, added (new objects, extra materials), geometry replaced (bounds re-measured).
- **Bones**: a `RuntimeBoundsOverrideBone` naming a bone the model doesn't have is cleared.
- **A model made from scratch** has no graph of its own: link any game graph of the right kind (a prop's, a weapon's...) and it is pointed at your model - its nodes become your meshes (copied from one of its own, so the shader and wiring are the game's), nodes for meshes your model doesn't have are removed, and bounds, textures and paths are set. A game model is never repointed this way; a graph that doesn't name it is left alone.

*The simple settings*
- **Overwrite existing file** (the tool's existing option) decides where graphs go. Off: a binary graph gets a `<name>_MOD.mgraphobject` SJSON-text copy next to it (from then on that copy is what's opened and updated). The game loads the original name, so rename the copy into place for the game to use it. On: the graph is replaced by its SJSON text under its own name (the binary kept as `.bak`). A graph that is already text is always written over itself (a `.bak` kept the first time). No `.sjson` files are ever made.
- The checkbox by each linked graph: untick to leave that graph alone on export.

*Advanced editing* (collapsed): the graph's settings, every node's fields and the constants wired into its pins, Duplicate / Remove Node, Wire a Constant, Disconnect Pin, Edit as Text / Apply Text, Check, Update from Model, Save, Reload. Pins show the shader's names (with shaders picked) or the fixed-pin names from the game's wiring; pins nobody has named yet show what they're seen to hold (`pin 5 (unnamed: bool: gear, eyes, hair)`). A whole number typed into a float field is written `1.0` (and `1 1 1` in a float vector as `1.0 1.0 1.0`), because the game's compiler decides float or int from how the number is written.

Names are no longer limited to the old name's length in graph objects, file names or new meshes. Renaming an existing mesh inside the .mmb still is, because that name is patched in place.

Graph files are read and written by `ffbv2.py` (the ffBV2 reader/compiler from Pandora Paint), which reads the game's graph objects into their authored SJSON (an unedited one compiles back to the game's exact bytes) and checks that edited text still compiles. The tool works on loose files: the ones you pick, and - for shader names, compound pins and the graph finder - the game folder a picked file sits in. Files that aren't there can be pulled from the installed game (see *From the game*).

## Bones named by other nodes (0.1.119)

Gear graph objects hold bone names outside their mesh nodes: bone selectors (for locators and cloth
collision shapes), the bones a `TransformSkeleton` moves, braid capsules. They are never edited.
When a graph draws only your model and one of them names a bone the model's skeleton doesn't have,
**Update** now says so, node by node, so a from-scratch model that dropped a bone doesn't silently
lose an attachment point or a collision shape.

## What the whole-game graph scan settled (0.1.120)

A scan of all 22,750 graph objects (730 kinds of node) checked what a mesh node is wired to:

- **Out of a mesh node.** About 1,300 links leave mesh nodes: into collision joins
  (`SkinnedMeshCollJoin`, `MeshCollJoin`), weak-point `MeshCollector`s, `ArrayCreate`, groups - and
  into `Cloth` nodes (pins 1000+ simulation mesh, 2000+ render mesh). When **Update** removes a mesh
  node, each of those inputs is now handed to a node of a mesh that stays (a different one for each
  input of the same collector while there are enough), and the log says so; when none is left to take
  its place the log says that instead.
- **Cloth.** A `Cloth` node none of whose meshes is left is removed with them (its cloth file is for
  meshes that are gone); whatever took its skeleton from the cloth takes it from the cloth's own
  skeleton input. A `Cloth` node that keeps only one of a simulation / render pair is kept and
  reported. A model that keeps its cloth meshes is untouched.
- **Into a mesh node.** Pins 0 (Visibility), 4 (Cast Shadows), 14 (Weather Mask), 16 (Should Only
  Cast Shadows) and 17 (First Person) are where the game switches meshes: fed by `Not` / `And`,
  compounds such as *third person visibility* and *torso_gear_visibility*, and - in gear - by
  `GearInputs_Inside`. New nodes are copies of an existing node of the model, so they keep all of it.
- **`GearInputs_Inside`** (in 2,587 graphs) hands gear its skeleton (output 100, to mesh pin 1 and
  Reflex pin 2), the Skeleton node's input (135-137), two switches (150, 151), the per-item shader
  values (152-158, 160, 161, 164, into shader pins) and two Reflex settings (162, 163). It is never
  edited.
- **Textures.** 45,337 texture pins hold a fixed file; 2,508 are fed by a node instead (gear and
  weapon customisation, paint, camo). Those are left to the game unless you choose to override them.
- **Bone names** also sit in compound and selector inputs and in braid nodes; all are checked by the
  bone warning above.

### Gear inputs, by name (0.1.121)

In a mesh node's pin list a link from `GearInputs_Inside` now says what it carries, from the shader's
own name for the pin it feeds across the game's gear graphs: *Dirt Amount*, *Dirt Roughness*,
*WaterHeightDynamic*, *WaterHeightRaw*, *WetnessAmount*, *Stain Intensity / Color / Roughness /
Style*, the skeleton, and the two visibility switches. The game sets them per item while it runs.

## Game textures read from the right place (0.1.122)

A game texture (an STF file, usually named `.dds`) is a 76-byte header, then its mips in blocks -
smallest first, each block the size its mip table gives (rounded up to 16 bytes) - then a trailer
of 8 to 20 bytes. Earlier versions counted the full-size mip back from the end of the file, so the
trailer shifted every large texture by a few bytes and it imported as coloured noise. The full-size
mip is now counted forward from the header; checked on 80 game textures, each of which now lines up
exactly with the half-size mip stored before it. Converted copies go to a new folder
(`afop_textures/2`), so the broken ones made before are not reused - re-import to get clean
textures. BC1 textures are marked opaque, as the game treats them: BC1's see-through texels are
black in colour and only appeared as holes in Blender.

## Importing a model that is already in the scene (0.2.84)

Importing a model whose meshes are all in the scene already used to do nothing ("every mesh is
already in the scene"). It now asks, in a small box:

- **Import as a new copy**: a whole second copy of the model as the file has it - its own
  collection and its own armature (`<model>.001`), its meshes attached to that armature
  (`<mesh>_LOD0.001`). It is there to take from - weights to transfer back onto a mesh you
  replaced, a shape to compare with. It isn't the model: exports, Model settings and graph objects
  leave it out. Delete it when you're done.
- **Replace the existing one**: the model's meshes in the scene are removed and imported again
  from the file. Changes to them that weren't exported are lost.

A model with only some of its meshes in the scene still just has the missing ones brought in.

## Fixes from a last scan (0.2.82)

- **Items, undo after Save**: Ctrl+Z after saving no longer offers the saved change for saving
  again; the list follows the file and the changes that are really left.
- **Items, a mapping file that is gone**: changes to a mapping file that was moved or deleted no
  longer stop another item being opened.
- A mapping file taken away while the panel draws no longer raises an error.
- One unused function removed. The loop-function lint warnings were read through: none is a fault.

## The Look box starts folded (0.2.81)

In the Graph object section, **Look (shader values per mesh)** is folded by default, and folded
again each time the section is opened or a graph object is loaded. Once opened by hand it stays
open while you work.

## Graph object: Save in place of Update; Items: Save and Save as always there (0.2.80)

- **Graph object** has **Save** and **Save as...**, and no Update button. Save does what Update did
  and more: with a model loaded, each ticked graph object is first brought in step with the model's
  file (names, bounds, nodes for added and removed meshes, textures), then written with the changes
  made in the section. With no model loaded, or for a graph object that isn't ticked, it writes the
  changes made in the section. The panel's texts say Save where they said Update.
- **Items** shows **Save** and **Save as...** whenever an item is open. Save is for changes;
  Save as... works with nothing changed too, to put a copy (with _MOD, where you choose) to work on.

## Save as, with _MOD, for graph objects and items alike (0.2.79)

Both sections now load any file of their kind, let it be changed, and save it where you choose:

- **Graph object:** *Load .mgraphobject...* takes any graph object, with or without a model in the
  scene. Under Update there are **Save** (the graph object's own changes, to the file that is
  loaded) and **Save as...**.
- **Items:** *Open item file...* takes any .blueitemtype (or a mapping file). With changes waiting
  there are **Save** and **Save as...**.

**Save as...** is the same in both. The file browser opens where the file usually is, under its own
name with **_MOD** at the end. A tickbox there, *_MOD at the end of the name*, takes it off or puts
it back (it starts as the export's 'Write new files as _MOD' is set). The folder and the name can
be changed freely. The file that was open is left as it is, and the section goes on working on the
saved copy.

The game finds these files by their folder and name. Saved under another folder or another name
(a _MOD at the end aside), the report says which path the game loads.

## Items: choose where the edited file is saved (0.2.78)

With changes waiting, the Items section has **Save** and **Save as...**, and a line under them that
says which file Save overwrites.

- **Save** writes over the file that is open; the first replaced version is kept as .bak.
- **Save as...** opens a file browser at the open file's folder and name. The changes go to the
  file you choose and the open one is left as it was; the section then works on the saved copy.

The game finds this file by its folder and name (blue/gameplay/item/...). Saved under another one,
the report says which path the game loads, so the copy can be put there in your mod's folder.

## The section is called Items, and follows the loaded graph object (0.2.77)

**Item graph objects** is now **Items (.blueitemtype)**, named like the other sections.

It follows the graph object that is loaded: when a model is imported, or another graph object is
chosen, loaded or taken out,

- an open item that uses the new graph object too stays open (the other body's graph object of the
  same item);
- an open item with changes not saved yet stays open, and says it isn't an item of that graph;
- otherwise the open item is closed, and the items that use the new graph object are offered
  (the only one is opened by itself).

## Items are chosen by their name in the game (0.2.76)

- Each item to choose is a button with the name the game shows for it ("Hamarun's Legendary
  Chestguard") and its file name under it (item_gear_base_torso_dlc2_003). The open item's row
  shows both too.
- With no item open, the section starts with **Choose an item to edit its graph objects:**, then
  the items that use the loaded graph object, the search, and Open item file.
- The search finds items by words of their name in the game as well as of their file name.

The names are read with the game's graph objects; that read is done again once by itself after this
update (only the items are new work).

## An open item is never swapped for another list (0.2.75)

A graph object can be in more than one list: the torso base is in a plain male/female list and in
the layered one the DLC2 chestguard uses. Importing a model opened the first of them by name - the
plain one, with no layer parts - and did so even over an item that was already open.

- An import now opens an item only when exactly one item uses the model's graph object. With
  several, none is picked: the section lists the items by name, and the import report says so.
- An item or list that is open is never replaced by an import.
- The list of what uses the loaded graph object shows the items themselves (by their names), not
  the lists' internal names.
- The open item's row shows how many graph objects it has.

## Item graph objects is a plain list (0.2.74)

An open item now shows only its name and the graph objects it uses, one per row, with a remove
button on each and **Add graph object...** below. The mapping file, the entry picker and the text
fields are gone from the view. The small word after each name (male, female, base female, layer
male...) says which body or layer that graph object is for.

An item has a fixed number of places (one, two or four): Add fills the first free one and says so
when all are used. Save appears once something changed; the close button on the item's row goes back
to the search and the list of items that use the loaded graph object.

## Fixes from a scan of the new sections (0.2.73)

- Taking a model out of a graph object could also take a mesh node of another model, if that node
  named the removed model in one of its own fields and fed nothing. Such a node now stays.
- Opening another mapping file dropped unsaved item changes without a word. It is now refused until
  they are saved or discarded.
- Faster: working out what a model's removal takes (one pass over the graph's connections, where it
  was one per node); the Item graph objects and Models boxes no longer read files or go through
  the graph's nodes on every redraw; an export that changes no mesh or file name no longer opens the
  unticked graph objects or walks the nested graphs; the game's items are read with one look at the
  file list.
- Removed: two settings nothing used, and a leftover always-true test in the export.

## Items found from the loaded graph object and by search (0.2.72)

The **Item graph objects** section now finds its entries itself:

- **Shown by:** with a graph object loaded, the section lists the mapping entries that show it,
  each with the slot it is in and how many items name the entry, and a button to open it.
- **On import:** with the section switched on, importing a model opens the first entry that shows
  its graph object (as the Graph object section loads the graph). An entry with unsaved changes
  is left alone.
- **Search:** a field in the section finds the game's items (.blueitemtype) by name; the search of
  the game's files ('From the game') has **Items** as a kind too, with an Open button.
- A mapping file or item that isn't among your loose files is pulled from the game.

Which entries show which graph objects, and which items name which entry, is read with the game's
graph objects (the read after the file list is built). A read from an earlier version is done again
once by itself; only the items are new, so it is quick. Without 'From the game', the mapping files
among your loose files are used.

Inside: the four places that worked out a file's game folder now share one (dest.game_path,
dest.game_root), and the section's search, pulling and saving go through the same helpers as the
game files' search and the graph object's juice.

## Item graph objects: which graph objects an item shows (0.2.71)

A new section, **Item graph objects (.blueitemtype)**, below Graph object. An item doesn't name its
graph objects itself: it names an entry of a mapping file (blueitem_graphobj_mapping_*.juice), and
the entry holds them - one graph, or one each for the male and the female body, or a base and a
layer worn over it for each. That is why an item can show more than one model.

- **Open item or mapping file...** takes a .blueitemtype (its entry is found and picked, its mapping
  file looked for beside the game's folders) or a mapping file (pick the entry yourself).
- Each slot shows its graph object. The folder button puts another .mgraphobject in the slot; the
  **X** takes it out, and the item then shows nothing there.
- **Save mapping file** writes the changes (the first replaced version is kept as .bak). Until
  then nothing is written and Ctrl+Z undoes each step.

A change reaches every item that names the same entry. An entry without a layer can't be given one
here, and a layer can't be dropped as a whole; its two slots can be emptied.

Also: an export now leaves Sculpt and the paint modes first (as it did Edit mode), so what was
sculpted is on the mesh that is written.

## Add or remove a model in a graph object (0.2.70)

Under **Graph object**, below Update, the **Models in this graph** box lists the model files the
loaded graph object draws. The loaded model is first and marked: its mesh nodes follow the scene on
Update and on export, so there is nothing to do for it here.

- **Add model...** picks an .mmb inside the game folder. Each of its meshes gets a mesh node, copied
  from one the graph already has, so it starts with that node's shader, textures and skeleton.
- The **X** on another model takes it out: its mesh nodes, the nodes that name it (its skeleton,
  collision joins) and every node that feeds only those. A node anything else still uses is kept,
  so the other models lose nothing; a dialog says what will go and what will stay first.

Nothing is written until Update or an export, and Ctrl+Z undoes each step. This box replaces the
per-node Mesh nodes box of 0.2.66 to 0.2.69; single nodes are still edited under More > Advanced
editing.

## Renames reach nested nodes and collision joins; cloth meshes keep their names (0.2.68)

From the scan of the game's 22,750 graph objects and the export trials:

- A renamed mesh or model file is now followed in the mesh nodes inside a group or a local compound,
  in the mesh a SkinnedMeshCollJoin joins its physics shape to, and in the graph's custom LOD mesh
  setting. A removed mesh that is still named in one of those places is said in a note; the node is
  left for you to take out.
- A cloth mesh keeps its name. If its object was renamed in the scene, the export gives the object
  its name back and warns, where before the cloth mesh was taken for deleted.
- A new mesh that can't be added (a model whose meshes are all cloth) is now a warning that says the
  object is in no exported file, not a line in the log.

## A warning for linked graph objects that aren't ticked (0.2.67)

An export updates only the graph objects that are ticked under **Graph object**. When a mesh was
renamed or removed, or the model has a new mesh, a linked graph that isn't ticked is now out of step
with the model. The export says so in a warning that names those graphs and what each still draws or
lacks; tick them and export again if they should follow. A change to a mesh's shape alone gives no
such warning.

## Game graphs with repeated node ids can be saved (0.2.65)

About 120 of the game's own graph objects (many turrets, AMP suits and the dragon) come with a node
id used in two of their nested graphs, or with an id counter behind their highest id. The game loads
them as they are, but the tool treated them as broken and refused to save them, which stopped the
whole export of their models. What a file came with is now a warning; only a repeated id that an
edit made stops a save.

## Export options in groups, an option for the .bak, LOD counts per mesh (0.2.64)

- **The export's options are all shown, in groups** (Files, Geometry, Mesh Data, Armature, Cloth, Textures), the way Blender's own exporters lay theirs out. The "More options" fold is gone. Each group can still be folded by its title.
- **Keep the overwritten file as .bak** (Files group, on by default) is a new option. It applies when Write new files as _MOD is off: on, each file the export replaces is first kept once as `<name>.bak`, as before; off, the files are simply overwritten and nothing is kept (a .bak from an earlier export is left alone). With _MOD on it is greyed out, because nothing is overwritten. A line under the three settings says which of the three will happen.
- **Each mesh's box in Model settings shows "LODs: n"**, the LODs the mesh has in the model, in place of "LOD0 only" / "4 LODs". The model-wide "This model has n LODs" line is gone.
- The model box no longer has the "Export: File > Export..." and "The first original is kept as .bak." lines.
- An object of another kind that happens to carry a mesh's LOD0 name (an empty, say) no longer breaks the Model settings panel.

## Flag bit 16 is no longer offered (0.2.63)

Model settings no longer has a "Flag bit 16" setting. Seven of the game's 98,205 meshes have the bit (in three models, one each in v13, v15 and v17), and scans of the models, the graph objects that draw them, the files that place them and their ray-tracing bakes found nothing that says what it does. The export decides by itself, as before: a mesh keeps the bit as its model has it, and a new mesh is written without it. Earlier entries that mention the setting describe versions before this one.

## Undo, the Scene tab, and sections that open when ticked (0.2.62)

- **Ctrl+Z takes back one action at a time.** Importing a model from the game's files was not an undo step of its own, so one Ctrl+Z took it back together with the import before it. It is now its own step, as are the other buttons that change the scene: loading, unlinking and reloading a graph object, the node buttons (duplicate, remove, disconnect, apply text, shader defaults), opening a dangle physics or juice file, adding bones from another model, dismissing an export preview, clearing the animation filters.
- **Graph object edits follow undo and redo.** A graph object being edited is held outside the scene, which undo doesn't reach; its edits (the buttons and the values typed into rows) are now numbered in the scene and put back to match after Ctrl+Z or redo. The loaded model also follows: undo an import and the model before it is the loaded one again.
- **Not undoable:** anything written to disk (an export, Save, Update .mgraphobject Now, the model copy that Add bones from another .mmb writes). Ctrl+Z takes the scene back, not the files.
- **The first import no longer takes you off the Scene tab.** In a scene with no active object, Blender jumps to the tab last clicked (Object, by default) as soon as there is one. The import now keeps the Properties editor on the Scene tab if it was there.
- **Ticking a section opens it.** Its arrow still closes it.
- **Model settings says how many LODs the model has** ("This model has 4 LODs", or a range when its meshes differ), above the boxes.
- Model settings' fields are filled as part of the import, so they belong to the import's undo step.

## Model settings: a box per mesh (0.2.61)

- **Nothing to select.** Model settings shows a box for every mesh the export will write, each with its own Root bone (and Detail levels when it will have more than one LOD). **Show more settings** adds Ray-tracing LOD and Plain LODs to every box. A box folds away with the arrow by its name.
- **What has to be completed is marked in red**, on the mesh and as a count at the top: a mesh in a skinned model with no bone weights and no Root bone picked, a Root bone the mesh has no weights on, and Detail levels that can't be used. Everything else has a default and is left alone.
- **The boxes follow the scene.** A new mesh gets a box marked "new mesh"; a renamed object keeps its mesh's values and shows "renamed from"; a deleted mesh is listed as removed on export; and each box says how the mesh will be written ("LOD0 only" or "4 LODs"), which changes with Export LOD0 only and with LOD objects you make by hand.

## LOD0 only for the whole model, simpler Model settings (0.2.60)

- **Export LOD0 only** replaces Export all LODs. It is on by default, sits in the export options under the format version, and now does what it says for the whole model: every mesh is written with its LOD0 alone. Before, only meshes you had changed lost their other LODs, so exporting an untouched model gave a file the same size as the original with every LOD still in it. Earlier entries below that mention "Export all LODs" describe the old option (on = this one off).
- **A file exported under a new name gets _MOD too** when "Write new files as _MOD" is on. Before, only files that replaced an existing one did.
- **Model settings shows one set of fields**, filled from the model file when it is loaded: Root bone and Detail levels, with Ray-tracing LOD, Flag bit 16 and Plain LODs under **More**. The separate read-out (LOD sizes, switch values, flags, format line) is gone. Only a field you change is written on export; the rest is worked out as before. Detail levels is shown only for a mesh that will be written with more than one LOD.
- **A section that is switched off no longer has its title greyed**: it looked as if it couldn't be ticked.
- A second export of an untouched scene leaves the file byte for byte as the first one wrote it, as before.

## Unused code removed (0.2.59)

Operators that no longer had a button anywhere are gone: Rename Mesh, Remove Mesh, Revert Mesh, Scale UVs, Add Mesh Bone, Remap Mesh Bone, Add Bones From Vertex Groups, the separate banshee pattern Remove (the dropdown does it), and the graph object's Add Mesh Node, Remove Mesh Nodes and Textures operators (the export does all three). With them went the helpers only they used, five panel settings nothing read, and a handful of unused functions and constants. Meshes are renamed and removed by renaming or deleting their objects; older entries below that mention these tools describe versions before this one.

## Exports with and without a graph object (0.2.58)

- **Graph object switched on but none loaded said nothing.** A new mesh was written into the model with no word that the game wouldn't draw it. It now warns the same way as with the section off, and says to load the model's graph object.
- **With the section off, two more things are now said:** a mesh that grew or moved (the graph object still holds its old size, so the game can hide it too early), and a mesh taken out of the model (a graph object that draws it still has its nodes). Each warning ends with what to do.
- **A graph object loaded for a tweak no longer warns about meshes it never drew.** Many game models have meshes their graph object leaves to another one; that came up as an INCOMPLETE warning on every export. It is now a plain note, and the warning is kept for meshes this export added or renamed.
- **Exports written as _MOD now say so in the report**, with the file names, and that the game loads a file under its original name.

## Fixes and clean-up from a last scan (0.2.57)

- **A LOD object made by hand for a mesh you hadn't otherwise touched was ignored.** The mesh counted as unchanged, so it was skipped, and nothing said so. Adding `<mesh>_LOD1`, `_LOD2` or `_LOD3` now gets the mesh written, with LOD0 to LOD3.
- **Ray-tracing LOD on a skinned mesh was reported twice** when set to 2 or 3 (written, then corrected to 1). It is held to 1 where it is written, and said once.
- **Ray-tracing LOD is not written for a mesh with one LOD**, matching the greyed-out setting: there is no LOD further on for it to point at.
- **LODs past LOD3 are no longer made only to be taken out again** for a mesh that is written with four.
- **Removed:** the old Generate LODs operator. It had no button left, only worked on LODs the file already had, and the export now makes LODs itself. Four tables in the version rules that nothing read any more are gone too.

## LOD0 to LOD3, and greyed-out settings (0.2.56)

**A mesh written with LODs has LOD0 to LOD3.** Four is the game's standard: 16,251 of v17's 19,827 rigid multi-LOD meshes and nearly every skinned one. So with **Export all LODs** on, a mesh you changed, replaced or added always comes out with four:

- **Fewer in the file** (one, after a one-LOD export; or a model's own two or three): the missing LODs are added. Each is made from your LOD0 with Decimate, half the triangles of the LOD before it where the model doesn't say; a LOD that doesn't come out smaller (thin or scattered geometry) repeats the one before.
- **More in the file** (a few old meshes have five to seven): LOD4 and up are taken out.
- **LODs made by hand** count without the option: put `<mesh>_LOD1`, `_LOD2` or `_LOD3` objects in the scene and the mesh is written with four, yours used as they are and the rest made. `_LOD4` and higher are not written, and the export says so.

This also lifts the limit 0.2.52 described: a mesh that was written with one LOD gets its LODs back by switching Export all LODs on.

New LODs are placed as the game places them. A mesh's LODs before its last sit inside the header when they come to 64 KB or less, and after it otherwise; that rule puts 85 of 87 game models' LODs back exactly where the game has them. Cluster data and switch values are made for the new LODs. Cloth meshes keep the LODs they have, and meshes you didn't touch are left alone.

**Greyed out where it can't be used**, instead of hidden or left live:

- **Model settings:** Root bone on a mesh that isn't skinned; Detail levels and Ray-tracing LOD on a mesh that will be written with one LOD; Plain LODs on a mesh with no cluster data, and on cloth; the normals tools with no mesh selected; Add bones on a model without a skeleton.
- **Export dialog:** Export weights on a model with no skeleton; Pose as rest pose without bones; the cloth options without a cloth mesh; the texture options with Graph objects off.

## Fewer warnings: put right where there is one answer, a next step where there isn't (0.2.55)

0.2.54 warned about everything an exported model had that the game's models of its version don't. Most of that is now handled for you, and what is left says what to do.

**Now put right by the export** (each with a line saying so), on top of gap fill and root bones:

- **A LOD info type the version doesn't have** (v13's type 1): the mesh is written with plain LODs.
- **Flag bits the version doesn't have:** cleared.
- **A ray-tracing LOD offset over 1 on a skinned mesh:** written as 1. Model settings says so when you pick 2 or 3 for one.
- **A file ID of 0:** given an ID made from the file's contents.

**No longer reported**

- **LOD counts that another version has.** Every version shares the same seven-level LOD map, so a rigid mesh with 7 LODs (as v11, v14 and v16 have) isn't called wrong in v17. Only more than 7 LODs (5 on a skinned mesh) is.
- **Skin weight counts.** The vertex layout decides them and it comes from the model.

**Still reported, each with what to do**

- **No root bone could be worked out** (the mesh has no weights): paint weights or pick its Root bone in Model settings.
- **A cloth render mesh with one LOD:** import the game's model, or your `.bak`, so the mesh has its LODs.
- **A cloth simulation mesh with more than one LOD:** delete its `_LOD1` and higher objects.
- **More UV or colour sets than the version holds:** start from a game model whose mesh has the sets you need.
- **One LOD not laid out as the game lays one out:** move a vertex of it a hair and export again, so it is written afresh.
- **LOD data placed as no game model has it** (a file from another tool or an old version): import the game's copy and make your changes there.

## Exports held against what each version ships (0.2.54)

A scan of every model in the game (75,303 models, 98,205 meshes) catalogued what each .mmb version, v11 to v17, actually holds. The export now uses it: once a model is written, it is compared with the game's own models of that version.

**Put right automatically**

- **Gaps in the LOD data are filled `FA 7F`.** v13, v14, v15 and v17 models have nothing else; `FF` and `00` fill only exists in v11, v12 and v16 development files. A model that came from one of those and is written as v17 used to keep the old fill.
- **Every skinned mesh gets a root bone.** In v15 and v17 every skinned mesh names one; "none" only exists on 64 v16 meshes and 2 v13 ones. A mesh that had none is given the bone with the most weight.

**Reported as a warning** ("Not as the game's models"), because there is no single right answer:

- a LOD info type the version doesn't have (clusters need v16 or v17; type 1 exists on 8 v13 meshes only)
- flag bits the version doesn't have (the cloth flags need v16 or v17)
- more LODs than any mesh of the version has (skinned: 4; rigid: 5 in v17)
- more than 3 UV sets or 4 colour sets; a skin weight count the version doesn't use
- a cloth render mesh with one LOD, or a cloth simulation mesh with more than one
- a ray-tracing LOD offset over 1 on a skinned mesh
- LOD data placed otherwise than the game places it (a mesh's last LOD inside the header; one LOD always inside it, its offsets counted from 0)
- a file ID of 0

The game's own models pass all of it and come out byte for byte (150 checked, every version). The scan also confirmed the one-LOD layout this tool writes on all 63,811 one-LOD meshes in the game: data in the header, offsets from 0, map `000000f0`.

One thing it showed that is worth knowing: a skinned mesh with cluster data and one LOD is rare (23 meshes in v16, 1 in v17), though the game does ship it. If such a mesh gives trouble in game, tick **Plain LODs** for it in Model settings.

## Fixes from walking through whole exports (0.2.53)

Found by exporting models the way they are used: every model version, skinned and not, a mesh replaced outright, two materials, a mesh past 65,535 vertices, a cloth model, a model from scratch, new names, the `.bak`, the `.blend` saved and reopened.

- **v11 models kept the old model's LODs.** A changed mesh of a v11 model was meant to be written with one LOD, but the step that removes the others only knew v12 and later, so nothing was removed and nothing was made: the game's old LODs stayed and would have shown from a distance. One LOD is now written for v11 too.
- **v11 models with Export all LODs on had the wrong totals** (vertices, indices, data size) in their header once written as the latest version. The totals are now kept for v11 as for every other version.
- **Ray-tracing LOD (Model settings) wasn't written for a model older than v17**, because the value was applied before the model became v17. It is now applied afterwards.
- **"Export unchanged meshes too" could strip LODs from meshes you never touched.** With it on, a game mesh whose own LODs differ from its LOD0 (a door that loses its fittings with distance) was taken for one whose LODs were left over from an older model, and was given one LOD, or had its LODs made again. An object that is exactly what the file holds now keeps its file's LODs, unless the check against the original says they really are left over.
- **A one-LOD mesh's gaps are filled as the rest of its file fills them**: `FF` in the game's development files, `FA 7F` otherwise.

Checked: 16 journeys with a new user's defaults (file left untouched by a second export, reopened `.blend`, deleted, added and emptied meshes, hand-made LODs kept); every version v11 to v17, skinned and not, with one LOD and with all LODs; the one-LOD writer on 111 game models, where the byte coverage tool finds nothing new that is wrong; the regression suite.

## Fixes from checking 0.2.51 (0.2.52)

- **A mesh changed and renamed in the same export** is found by its place in the model, so it still gets one LOD and the values set for it in Model settings.
- **LODs the export makes are always reduced.** With Export all LODs off, the LODs made for cloth meshes, and for a mesh that has some of its LODs in the scene, came out as full copies of LOD0. Only a new mesh's LODs that are about to be removed again are left unreduced.
- **Export all LODs on a mesh that has one LOD** now says so: the option fills the LODs the loaded model has, and a mesh written with one LOD has no others to fill. To get them back, import a model whose mesh has them (the game's, or your `.bak`).
- **If the other LODs can't be removed**, the warning says what that means (the old model shows from a distance) and what to do (switch on Export all LODs and export again).
- **Model settings:** warns when the root bone you picked has no weights on the mesh; the ray-tracing setting is shown for v17 models only, and Plain LODs only for a mesh that has cluster data; the panel's lines are short enough not to be cut off.

Checked with the scene's sections all off, on a cloth model (the changed cloth mesh keeps its LODs, the `.mcloth` still reads), a model made from scratch (one LOD, or four with the option on), and a model with its graph object linked.

## One LOD by default, Model settings, a simpler panel (0.2.51)

**Exports write one LOD unless you ask for more.** A mesh you changed, replaced or added is now written with a single LOD: your LOD0. The game shows it at every distance, so nothing has to be done to stop the old model appearing from far away. The file is laid out the way the game's own one-LOD meshes are: the LOD's data inside the header, its stream offsets counted from 0, LOD map `00 00 00 F0`, the switch-value flag clear, bounds measured from that LOD alone. Checked on 43 game models with the byte coverage tool: nothing reads as wrong. Not yet tried in game.

- **Export all LODs** (Model settings, off by default) keeps the model's LODs. Each one not in the scene is made from your LOD0 with Decimate, to the share of triangles the model's own LOD keeps; 50%, 25% and 12% where the model doesn't say. With it on, a mesh that was only tweaked gets its other LODs made again too, where before they stayed the game's.
- LOD objects you made yourself are written as they are, whichever way the option is set. Meshes you didn't touch keep their LODs, and cloth meshes always keep theirs (the `.mcloth` has rows for each LOD).

**Model settings** is a new section under the model. For the selected mesh it shows what the model file holds: its LODs and their sizes, plain or in clusters, the root bone, the most bone influences, which LOD each of the game's seven detail levels uses, the LOD switch values, the ray-tracing LOD offset (v17) and the flag byte. Under that are the values an export can be told to write instead of working them out. They are kept on the mesh's LOD0 object, and left empty an export does what it did before:

- **Root bone:** a bone of the mesh. Empty: the bone with the most weight.
- **Detail levels:** seven digits, the LOD of each detail level (`0123333`).
- **Ray-tracing LOD:** 0 to 3, for v17 models.
- **Flag bit 16:** on or off. Seven of the game's meshes have it and nothing in the game's files says what it does; it is here so it can be tried in game.
- **Plain LODs:** the mesh is written without cluster data.

**The panel**

- The order is now: the model, Model settings, Materials and textures, Graph object, Animations, Dangle physics.
- **Mesh and skeleton tools** are inside Model settings.
- **Game config (force LOD0) is gone**, with its two data files. It changed a file the whole game shares; a one-LOD mesh does the same for one model only.
- The model box no longer has Import and Export buttons: both are in File > Import / Export > AFoP Model (.mmb). From the game is still there.
- Model settings and Materials and textures have no tickbox. Graph objects, Animations and Dangle physics do, and **all three now start switched off, once, for everyone**, including people who had them on. Tick the ones you use and they stay on. With Graph objects off an export writes the .mmb only.

## Exports no longer stopped by "no bone weights" (0.2.50)

An export could stop with "has vertices with no bone weights" when it didn't need to:

- A vertex in a vertex group that isn't a bone (a mask or a selection group) and in no bone's group
  counted as weighted, so it was never given a bone - and then the writer found it had none.
- A vertex with no weight at all was given the skeleton's first bone. Gear and weapons usually have
  no slot for that bone, so the weight wasn't written and the export stopped.

Such vertices now go to a bone the mesh has a slot for: the object's parent bone, else the bone that
carries most of the object's weight. The check before export names that bone.

## UV density and influence count as the game computes them (0.2.49)

Two header values an export recomputes now follow the game's own rules, found by testing candidates against all 75,303 game models:

- **UV density** (world units per UV unit, one per UV set). For each triangle of the first LOD the game takes the largest of its three edges' world length divided by UV length, leaves out any triangle with a UV edge of 0.001 or less, and takes the area-weighted RMS. This matches the game's value within 0.1% on 76% of UV sets and within 1% on 98%; the measure used before reached 22% and 58%.
- **Most influences per vertex.** A lane counts when it has a weight or still names a bone, not only when it has a weight.

## Root bone and LOD map are only touched when they have to be (0.2.48)

The same review run over the whole game (75,303 models) showed that the two rules 0.2.47 wrote on every export have exceptions in the game's own files:

- **LOD map.** 627 meshes point their seven levels somewhere other than each level's own LOD, and some keep an older form of the last half-byte. An export now keeps a mesh's own levels while they still fit its LODs, keeps the older form where a mesh has it, and otherwise writes the number of LODs with a switch value as before.
- **Root bone.** 17 skinned meshes hold a root bone that isn't the most-weighted slot. An export now leaves a root bone alone while it is still a slot that carries weight, and only replaces it when it names no slot or one without weight: a mesh skinned afresh or moved onto another model's file.

## Root bone and LOD map follow the game's rules on export (0.2.47)

A byte-by-byte review of the model format (129 game models, every byte classified and the computed ones recomputed) found two header fields the export left as they were:

- **Root bone.** A skinned mesh's root bone is the bone slot that carries the most weight over its first LOD. It is a slot of the mesh, not a bone of the skeleton. An export now sets it from the mesh's weights, so a mesh re-weighted or swapped onto another model's file no longer keeps the old one. A mesh whose file says "none" keeps that. Writing a v11 or v12 model as a newer version works the root bone out instead of writing 0.
- **LOD map.** The last half-byte of the four bytes before the LOD records is the number of LODs that have a switch value (15 for none). It is written to match the switch values of each exported mesh.

A game model exported without changes is still byte for byte the same.

## Each armature animates with its own model's skeleton (0.2.46)

With two models in a scene that share their bone names but not their proportions (the male and female bodies), an animation put on the one imported first was posed with the skeleton of the one loaded last, so its bones sat at the other body's lengths. An armature's own model file (kept on it since 0.2.45) now comes first. The loaded model is still used when it has more of the armature's bones: the same model exported since with bones added.

## Animations go on a model's armature whatever model is loaded (0.2.45)

Importing an animation read the armature's skeleton from the model loaded in the add-on, so it failed ("the armature 'wl_banshee_01' isn't the model loaded in the add-on") when another model had been imported since, or the scene had been saved and opened again. An armature now keeps the model file it was built from and its skeleton is read from there. An armature made by an earlier version has no file kept: its model is found by the armature's name in the game folder, or pulled from the game.

## Release holds only what the add-on runs (0.2.44)

The release zip no longer carries files the add-on never loads: the whole-game scan scripts (`amt_sweep.py`, `amt_truth.py`) and the clip-format specification only they use, the Oodle decoder's Rust source and build script, and a `.gitignore`. They stay with the tool's source. The decoder libraries themselves are unchanged, with their licences in `native/LICENSE.txt`.

## The import no longer sticks to its own earlier pick; Solid view no longer glossy (0.2.43)

**A graph the tool linked by itself isn't kept as your choice.** On import the tool links the graph object that draws the model, and it kept that graph in this computer's settings as if you had picked it. On every later import of the model it was put back first and nothing re-ranked it. So once p_body_01_m had been given the developers' mesh preview graph (`px_basic`, which takes metalness from the mask texture), it kept it, whatever the fixes in later versions. Now only graphs you linked or ticked by hand are put back and come first. The rest are ranked again on each import: an edited (text) graph first, then the one you chose, then the best named for the model. Having been pulled from the game earlier no longer counts in its favour. Graphs kept by earlier versions count as the tool's picks, so a graph you had chosen by hand may need choosing again once.

**Solid view.** Solid view never reads a material's nodes: it lights the texture with the material's *Viewport Display* values, and Blender's default roughness of 0.4 made every model look glossy there. Materials now carry the shader's own metal and roughness where it fixes them, and otherwise not metal and fairly rough (0.7). For the real material, use Material Preview (Z).

## Player skin built as the game's skin shader has it (0.2.42)

The player's body and arms shaders (`px_character_skin_player`, `_skin_player_arms`) and `px_character_skin_ash_body` were built like an ordinary surface: roughness from the mask texture's green, and the normal texture's blue multiplied into the colour as shading. Their source says otherwise, as for the Na'vi skin shaders the tool already knew: the normal texture's blue is the skin's roughness, the shading is the colour texture's alpha, and the mask's red sets how much light passes into the skin. The tool now tells a skin shader by its own source (roughness from the normal texture's third channel, shading from the colour's alpha), which over the game's deferred shaders picks out exactly the Na'vi, player and human skin shaders, and builds those three as Na'vi skin. Shaders with a profile of their own keep it.

## Player body no longer metallic; a .bak is never taken for the original (0.2.41)

**p_body_01_m and models like it get their own graph again.** When several graph objects draw a model, the import ranks them, and a graph found more than one way (by its name and by naming the model inside) only kept the first score it was given. So the body graph `playeradult_visualpreview_body_male_01` lost to the developers' mesh preview graph, which draws the body with the general `px_basic` shader. That shader reads metalness from the red channel of the body's `_m` texture, which turned the skin metallic. A graph found again now keeps its best score, so the body's own graph wins: the player skin shader, with Metallic at 0 and the body textures that graph uses. This came in with the ranking boosts; earlier versions, which go by name alone, already picked the body graph. The banshee's head, wings and weak point now come from `wildlife_banshee` rather than its DLC variant, for the same reason.

**A .bak is never taken for the original.** The file ID and the rebuilding of swapped LODs compare an export with the game's own copy only (From the game; a `<name>_MOD` model is matched with the game's `<name>`). A `.bak` can itself hold an edited model, so it is no longer consulted for either. Without the game's copy, the model gets an ID of its own and its LODs are left as they are.

## New files as _MOD by default; a file ID of its own unless the game's copy shows otherwise (0.2.40)

**New files are written as `_MOD` by default.** The export's **Write new files as _MOD** option is now on unless you switch it off. Every file an export would replace - the model, its graph objects, cloth, reflex and so on - is written as `<name>_MOD` next to the original, which keeps its name and bytes, and no `.bak` is made. Names inside graph objects aren't changed. Switch it off to have the new files take the original names, with each original kept once as `.bak`. A `<name>_MOD` model is still matched with the game's `<name>`.

**Preview files only is gone from the export dialog.** With new files written as `_MOD`, an export doesn't touch the originals, and it lists the files it wrote. The pre-export Check still runs the export that way, putting every file back afterwards.

**The file ID is decided against the game's own copy only.** 0.2.38 gave a model a new ID only when it could see the shape had changed from an original, and counted a `.bak` as one. But a `.bak` can itself be an edited model: an earlier export of a model edited before - by hand, with another tool or an older version of this one - keeps that edited model as the `.bak`. Such a model kept the original's ID while its shape wasn't the original's, and the game paired it with the original's baked lighting data. Now, with the game's copy to compare with (From the game), an unchanged shape keeps its ID and a changed one gets a new one. Without it, the export always gives the model an ID made from its contents and says why. The same model exported again keeps that ID.

## Edited models get a new file ID (0.2.38)

**A model whose shape changed gets a new file ID.** Every model from v15 on has a 4-byte ID near its start. The game pairs each model with its baked ray-tracing data by that ID: each `.mbvh` under `baked_raytracing/bvh/` holds its model's ID. An edited model that kept the original's ID was paired with data made for the original shape, and a torso edited that way didn't load until it was renamed. Now an export that changes a model's shape writes a new ID, so the game no longer pairs it with the original's data. The new ID is made from the file's contents, so the same shape exported again keeps the same ID. It is never 0 and never the original's ID. A model exported with its shape as it was keeps its ID, and its baked data. The export says when it gives a model a new ID.

## New files as _MOD, if you prefer (0.2.37)

**Write new files as _MOD (off by default).** In the export's More options. On, every file the export would replace (the model, its graph objects, cloth, reflex and so on) is written as `<name>_MOD` next to the original instead. The original keeps its name and its bytes, and no `.bak` is made. The model loaded afterwards is the `_MOD` one, and exporting it again writes it in place. What the files hold is the same either way: names inside graph objects aren't changed. Off, the new files take the original names and each original is kept once as `.bak`, as before.

## Any .mmb version, every vertex element where the model says it is, materials as each shader has them (0.2.36)

**Models read from their own vertex layout.** Each mesh in an .mmb lists what its vertex rows hold and in what format. Until now the add-on mostly worked that out from the size of a row, and that guess was wrong for about 8,250 of the game's 75,304 models:

- every `_lastlod` model (no tangent), where the UVs came out as noise;
- older models with float UVs, float normals or several colour sets;
- a few gear models with float positions, read as integers;
- models with an empty UV table, read with no UVs at all.

Positions, normals, tangents, colours and UVs are now read and written where the mesh's own layout puts them. That layout fills every vertex row of every model in the game. Models the guess already read correctly import and export exactly as before.

**Swapped models' other LODs.** A file whose LOD0 was replaced by an older version of the tool, while LODs 1 to 3 kept the original model, has those LODs made again from LOD0 on export. This happens when the original is there to compare with: the game's own copy (From the game). A `.bak` isn't used, as it may hold an edited model. LODs that fitted the original's LOD0 but are far from the new one are the ones rebuilt. With no original to hand, the LODs are left as they are. The game has hand-made LODs, such as grass cards and decals, that no rule on geometry alone can tell apart from stale ones. Swapping LOD0 in Blender works as before.

**Metal, roughness and clear coat as each shader has them.** Materials read each shader's source to see where these come from:

- **Metal:**
  - a fixed value, such as 0 on the Na'vi skin shaders, which made skin look like metal;
  - a material parameter, such as `myMetalness` on cloth;
  - the mask channel the shader really reads;
  - when the shader works metal out from something other than red, Metallic is left unconnected.
- **Roughness:**
  - the channel the shader takes it from: green for vegetation (it was red), red for wildlife and fur (it was green), blue for the player's arms (it was green);
  - or the value it fixes it at.
- **Clear coat:** not taken from a mask channel the shader's coat never reads, as on human skin.

Checked over all 448 deferred shaders with a mask texture: none is wired against its shader now.

**Write as: any .mmb version, the latest by default.** The export has a **Write as** choice, v17 (the latest) to v12. It is v17 for every export unless you pick another, whatever version the model was. The game reads every version side by side. Only the header changes between versions; the vertex, index and cluster data are kept as they are. Fields the chosen version has and the model doesn't are worked out the way the game's files have them: UV densities, colour values, the most bone influences per vertex. Fields it doesn't have are dropped, and the export says which:

- cluster data, colour values and cloth flags exist only from v16 on;
- the root bone of a skinned mesh doesn't exist before v13;
- the file word exists only from v15 on.

A v11 model can also be written as v11, unchanged; no other model can, because some of v11's own fields aren't understood.

**LOD switch values follow the mesh's size.** Each mesh's switch value for a LOD is one number for the whole model, divided by the radius of the smallest sphere around the mesh's LOD0. That holds on 99.8% of the game's files to within 1%. A mesh exported at a new size gets values that follow it, so it changes LOD in step with the rest of the model. The model's numbers come from the game's copy (From the game) or the file before export. Meshes exported as they were keep their bytes, and meshes that never had switch values are left without them.

**Smaller fixes**
- **v11 models with wide UVs** came out with scrambled UVs on export. In v11 the word after each LOD list is the UV set's scale, and it is now read as one.
- **v11 models' LOD layout:** re-laying a v11 model's LOD data always failed, which left stale index bytes in the file. v11's longer LOD records are now allowed for.
- **UVs that tile across several units** (some 4096-scaled sets) were shifted by half a unit on export. They no longer are.
- **The space after a LOD's indices.** An export that left a LOD's block longer than its data (old indices in the tail) now lays the block out as the game does.
- **Colour values in the mesh header.** The value stored for each colour set is the area-weighted mean colour of LOD0. It now follows when the colours are painted.
- **Physics proxy meshes:** the game has 2,576 of these and 1,234 empty files that share the .mmb extension. Importing one now says what it is.

## Textures no longer refused by the texture cache (0.2.35)

**Characters losing their textures.** Some models came in with bare grey materials, the player's Na'vi body among them. The status line said their textures were "not on disk" when they were there. The textures were refused while being converted into the add-on's texture cache. Graph objects spell some folders `Player/` and `NPC/` where the game's file list has `player/` and `npc/`, and caches written by older versions held both spellings of those folders. Once a cache had both, the add-on refused to choose between them, and every texture under them failed. The search then moved on to other graph objects, so a model could also end up dressed from the wrong one.

The texture cache is the add-on's own folder, so it now files every converted texture under its game path in lower case. Two spellings can't arise, and a cache that already has them is no longer a problem. A texture that can't be converted is now reported with the reason, under "couldn't be read", not as "not on disk".

## Skin no longer looks like static (0.2.34)

**Solid skin.** Na'vi bodies and heads (and some creature skins and gear) looked grainy, like TV static. Their shader keeps ambient occlusion in the colour texture's alpha, and the materials used that alpha as see-through, so Blender dithered the skin. The game doesn't do that. These shaders only use the colour alpha to cut pixels away below a threshold; the surface itself is solid.

Each material now reads its shader's source to see what the colour alpha is for. When it is only that cut-away test, the material looks at the alpha itself:

- **Mostly in-between values with next to nothing fully see-through:** that's shading. The surface is drawn solid.
- **All or nothing:** a cut-out (eyelashes, decals, the banshee's feathers). It is drawn as a hard edge, with no dithered fringe.

Shaders whose colour alpha really is opacity (glass, wings and the like) are drawn as before. Materials already in a scene change when they're built again: import the model again, or press **Find and load materials**.

**Materials on every import.** Importing a model builds its materials, the same as **Find and load materials**. It also looks for the graph object afresh, so an earlier search in the session can't make it miss one. **Load materials and textures** in the import options is ticked again each time, rather than staying unticked once you've unticked it.

## Animations found in the background (0.2.33)

Opening the **Animations** section no longer freezes Blender while it finds the skeleton's animations. The search runs in the background and the section shows a progress bar, saying what it's doing: reading the model's animation systems, measuring the game's clips against the skeleton, then checking the .anim files near the model. Blender stays usable meanwhile, and the list fills in when it's done.

- **Stop** (the button beside the bar) stops the search. The section then offers **Find this skeleton's animations** rather than starting again by itself.
- **Find** (the refresh button) also searches in the background, with the current list shown until the new one is ready.
- Ticking **Also clips for skeletons of other proportions** lists them again the same way.
- Importing another model, or turning the add-on off, drops a search that's still running.

The list it finds is the same as before.

## Lint fixes (0.2.32)

- **Pattern swatches now fill in by themselves.** Opening the pattern dropdown queues each pattern's colours to be read in the background, and the swatch appears once they're read. A coding slip stopped that background reading from ever starting, so swatches only showed for patterns read some other way. Closing the add-on now also stops the background reading properly.
- **Tidy-ups from a ruff pass:** unused variables, imports and stale comments removed, files closed straight after use, and a repeated error handler removed. Nothing else changes.

## Leaner code, current Blender API (0.2.31)

- **New meshes on posed models export again.** Some models are posed, baked meshes with no bone weights stored: the banshee corpse, the wild banshee idle and natural poses, and some saddle and head-neck pieces. Adding a new mesh to one of them failed with "Adding new meshes failed: unpack requires a buffer". The export tried to add bone slots to a table those models don't have. It no longer does, and the new mesh is written as a posed mesh like the rest.
- **Current Blender node and material settings.** Materials are built with Blender's Mix node in colour mode in place of the legacy MixRGB node. The renderer is set with the current surface render setting, and the material and animation code no longer carries fallbacks for Blender versions before 5.0. Every material on every test model, including patterned banshees, builds node for node as before.
- **Files are closed as soon as they're read.** Some model files were left open until Python tidied up.
- **Faster export steps:** UV seams are averaged in one pass over the mesh, the lowest material slot is found in one read, vertex formats are packed with cached layouts, and bone matrices are read in one go. Exports write the same bytes as before.
- **About 1,400 lines of unused code removed:** old import and export paths, panels and helpers that nothing called any more.

## Fixes from a bug scan (0.2.30)

- **Staged changes now survive a preview.** Rename Mesh, Remove Mesh and the bone-slot tools stage their changes on the loaded model until the next export. A "Preview files only" export, a Check for Game, or an export that failed and was undone read the model again and dropped them, so the next export left them out. They're now put back on the model afterwards. The model's link to its objects is kept too, so an object Blender had renamed (with a `.001`) is no longer taken for a mesh deleted from the scene.
- **Check for Game shows the export's refusals.** "An earlier export didn't finish" used to go only to Blender's own report, and the check came back empty. Every report of the export now reaches the check.
- **Check for Game from edit mode** returns to edit mode afterwards. It checks the edits made there.
- **Check for Game shows the wait cursor:** it takes as long as an export.
- **Material slots are read at once:** which material slots each mesh's faces use is read in one go rather than face by face. An export asks this several times per mesh.

## Check for Game, pattern swatches (0.2.29)

**Check for Game** (in the top box, under Export) lists everything that won't work in game, before anything is written. It runs the export as a preview, putting every file back afterwards, so it warns about exactly what a real export would. It also looks over the scene for what the export quietly works around.

**Problems** are what the game won't show as it looks in Blender:

- **Meshes not drawn:** meshes no graph object draws, including new meshes when Graph objects is off.
- **Textures:** textures that aren't on disk, are too big, or sit on a mesh with no UV map.
- **Vertices with no bone weights:** the export pins them to one bone, so they won't bend with the rest of the mesh.
- **Anything else the export would warn about or stop for.**

**Notes** are what the export does by itself:

- weights on vertex groups that aren't bones (ignored);
- more weights on a vertex than its mesh stores (the lightest dropped);
- the files an export would write.

When a graph object draws only some of a model's meshes, the way the game's own rider and quest graph objects do, that's a note, not a problem, as long as the game's version of it leaves the same meshes out. The list stays in the panel until dismissed, and all of it goes to the console. If nothing is wrong it says "Ready for the game".

**Weights:** a vertex with more bone weights than its mesh's layout stores now keeps its heaviest ones. It used to keep the first ones in vertex-group order, which could drop the heaviest. On the layouts that hold a single bone per vertex, the heaviest bone is used, not the first group. Vertices within the limit are written exactly as before.

**Banshee pattern swatches:** each pattern in the dropdown shows its colours, the body's ten as stripes above the head's ten. They're read from the pattern's colour files a few at a time after the dropdown first lists the patterns, without pulling the files onto disk, and kept in the texture cache, so later sessions show them at once. A pattern shows the plain icon until its swatch is ready, or if its colour files aren't in the game.

## Fixes from a last sweep of every model (0.2.28)

Every model was pulled from the game, exported untouched and imported again. There were no errors, the models stayed byte for byte, and nothing was left behind. Two fixes came out of it, and one cause of slow imports:

- **An untouched export no longer rewrites a graph object over letter case alone.** The game's graph objects name paths like `.../Saddle/g_m_banshee_Saddle_01.mmb`, and the pulled copy's path is all lower case. The export used to "correct" that, turning the game's binary graph into the tool's text form for nothing. The game's paths ignore case, so the same file named in another case is now left as it is.
- **The game's own boxes on an untouched mesh are left alone.** Some of the game's boxes are larger than their mesh on purpose (hair, say). The export took these for "another shape's box" and replaced them. Now, while a graph object is still the game's own and the export didn't change the mesh, its boxes stay. A box the tool wrote that is wrong is still repaired, and a mesh you change still gets its new box.
- **The banshee's coat-thumbnail store no longer grows without end.** It kept a new entry each time a coat texture was pulled again, and was written out whole after every thumbnail: 5 MB here after many runs, a second or more on each banshee import. It now keeps the newest few copies of each texture and trims an old store when it reads it. It is written once after an import's pattern matching, not after each thumbnail. A repeat banshee import reuses the thumbnails and writes nothing.

## Backups open as what they back up (0.2.27)

The .bak files the tool keeps when it replaces a file can now be opened like the file itself:

- **Model:** `x.mmb.bak` (File > Import > AFoP Model).
- **Graph object:** `x.mgraphobject.bak` (Load .mgraphobject..., and Materials from Graph Object). `x.mcompoundnode.bak` also opens through Materials from Graph Object.
- **Animation:** `x.anim.bak` (File > Import > AFoP Animation).
- **Dangle physics:** `x.mreflex.bak` (Select .mreflex).

A backup stands for the file it backs up. Opening `wl_banshee_01.mmb.bak` loads the model `wl_banshee_01`, finds its graph objects by that name, and builds its materials. Its export goes to `wl_banshee_01.mmb`, and the panel says so ("Opened from its backup: Export writes wl_banshee_01.mmb"). So to go back to the game's original and start again, open the .bak and export.

**A .bak is never written.** An Update of a graph object opened from its .bak writes the graph object it backs up, and the graph list then shows that file. The same goes for saving dangle physics opened from a .bak. An export aimed at a .bak, whether a model or a clip, is refused with the file to use instead.

## Simple first: section tickboxes, an Export button (0.2.26)

**Start simple.** Import a model, change it, and press **Export Model (.mmb)...** in the panel's top box. That's all an export needs. The button opens the same File > Export dialog, which now shows only what will be written. The rest of its options are under **More options**. With no model loaded but meshes in the scene, the same box offers **Export the Scene as a Model (.mmb)...**.

**Switch on more when you need it.** Each optional section has a tickbox before its title:

- **Graph objects:** link the model's graph object on import and update it on export.
- **Animations**
- **Mesh and skeleton tools**
- **Dangle physics**
- **Game config**

Unticked, a section folds away to its title row and stops doing its own work. Animations aren't looked for, and no paired .mreflex is read on import. Its buttons and File menu entries still work if you use them. Your choice is kept in the tool's settings file, so it holds for every scene and after Blender restarts.

- **New installs** start with Graph objects on and the rest off. If you used the tool before, everything stays on, as it was.
- **The Graph objects header** names the linked graph object. Sections that need a model stay closed, marked "(import a model first)", until one is loaded.

**Graph objects off: the .mmb only.** Import links no graph object, though meshes still get their materials and textures in Blender. Export writes the .mmb (and its first .bak) and never changes a graph object. It then names what the game won't show, and only if there is something:

- **New meshes:** meshes whose names the original model doesn't have (for example "Picket"). The game's graph object has no node to draw them. The original is the model's first .bak, or the model it came from when exporting under a new name.
- **Changed textures:** textures you put in a mesh's material, for example "Banshee_Head: stripe_d.png". The game keeps the textures its graph object names.
- **A model made from scratch:** the game draws none of it until a graph object names it.

If you only change the existing meshes, there is no warning, because the game draws them as before.

**Also:**

- **No stray .bak:** an export to a file that wasn't there before (a model made from scratch, or a new name) no longer leaves a .bak of its own first step.
- **Quieter console:** the per-mesh reading details (`Lod 0 is in header`, `Vertex Stride`...) appear only with the environment variable `AFOPMT_DEBUG` set. The numpy "invalid value encountered in cast" warning is gone: it came from a check that reads bytes that may not be floats.

## Fixes from checking the usual trouble spots (0.2.25)

- **Banshee pattern on import:** if the first fitting pattern is missing a file in your game (a DLC's, say), the next one is shown instead of none. The note says how many were skipped.
- **Patterns never half applied:** a pattern's files for both body and head are found before any material changes. A pattern missing one (picked on import or from the dropdown) leaves the materials as they were.
- **Update check never goes online inside Blender:** it looks harder for Blender's own Python to run the check in, and if none is found it skips the check with a message. Going online from inside Blender's process is what brought Blender down before.
- **Why there are no materials:** when a model's graph object can't give it materials (say it isn't inside a game folder, so its textures can't be found), the import now says why. It used to say only "names no materials".
- **No .sjson files:** the `ffbv2.py` command-line tools (doc, unbake, validate, layer unpack/pack), which Blender never runs, no longer write .sjson files. Text copies keep the file's own extension, with `_text` added to the name (x_text.mgraphobject); unpacked layers use .txt.

## Checked against what it says (0.2.24)

Every feature these notes describe since 0.2.6 was run again against what they say, on 0.2.23's code.
Two small changes came out of it:

- The build's pattern step is its own part of the build now (no change to what it keeps: all 84 of the game's banshee patterns, read back byte for byte, and it stops when the build is stopped).
- The note after an import no longer says "the first of the 1" when only one pattern fits the coat set.

## Fixes from a bug scan (0.2.23)

- A model imported with the Animations section open no longer finds its animations straight after: they are found when the section is opened, or with its "Find this skeleton's animations" button.
- A game clip's fit to a skeleton, kept on disk since 0.2.22, is looked at again after the game is updated (the file list's version is part of what it's kept under), and a clip that couldn't be read isn't kept as unreadable.
- The banshee pattern list keeps the lists it gave before for a while, so Blender never draws from one that was freed while the menu is open.

## Textures checked against 0.2.5, imports about 40% faster (0.2.22)

Textures:
- Every material of 45 models (every texture node, where each came from, whether it loads) is the same as 0.2.5 gave.
- A graph object the user has edited (its game original kept beside it as .bak) is never judged a stand-in: it is their mod.
- A graph that gives one mesh among several a stand-in (a tiny one-colour eye texture) is a real graph and taken as it is; only graphs giving stand-ins for most of their meshes are passed over. No other graphs are pulled into the game folder to look, so later imports rank graphs as before (a reimport after an export came back with two meshes dressed from another graph).
- Textures the game doesn't have make the next graph dress those meshes, but no longer move the link for Update; only a graph shown to give the shaders' defaults or one-colour stand-ins does.
- A graph the user switches back on after the import moved the link off it stays linked from then on.
- The banshee pattern picked in the list (or "As imported") is put back when the materials are built again.
- The one-colour check reads an image's size from its file instead of loading every colour texture during the import.

Speed (the same results, value for value, on 89 models and 45 models' materials):
- Faces go into Blender as whole arrays, laid out exactly as BMesh laid them out one by one.
- UVs and vertex colours are read as whole blocks instead of one value per read.
- The scene fingerprint reads face material numbers and seams from their attribute arrays.
- A graph object read for materials is parsed once while its file stays the same.
- A clip's fit to a skeleton is kept on disk, so reopening a model's Animations section decodes nothing again.

## Importing a model doesn't touch animations (0.2.21)

- Importing a model built its animation list as well: every clip in the game for its skeleton, each checked against the model, and the model's animation systems decoded to mark how the game plays them. For the player body that was 29 of the 30 seconds an import took. Importing a model now does nothing with animations; the list is found when the Animations section is opened (or Find Animations is pressed), once per model.
- Checking which clips fit the skeleton decodes only their translations (the bone lengths it compares), not every rotation of every frame: the same answer, in under half the time.
- An animation system is decoded once, ever: what was read is kept on disk beside the add-on's file list.

## Textures the game doesn't have (0.2.20)

- A graph object that names colour textures the game doesn't have (a mesh-preview graph gave the player body p_body_01_m_d/_m/_n.dds that aren't in the game, so it came in grey) is now treated like one that gives stand-ins: the next graph objects that draw the model dress those meshes, and the link for Update moves off it when another graph dresses the model for real.

## Update check that can't take Blender down (0.2.19)

- "Check for updates" (and an update's download) fetched from GitHub on a background thread inside Blender, and that crashed Blender (seen in Steam's Blender on Linux). The fetch now runs as a separate Python program - Blender's own - and the thread only waits for its answer, so a failure there is just a failed check.

## Clip lists that scale (0.2.18)

- Matching the game's clips against what a model's animation systems play compared every clip with every entry, twice: for a skeleton with thousands of clips (the Na'vi player body) that was tens of millions of comparisons on every import. Clips are now looked up by file name first, so it grows with the number of clips only.

## Banshee patterns read with the graph objects (0.2.17)

- The game's banshee patterns are now read once, when "From the game" reads the graph objects and animations, and kept with them: an import takes them from there and never reads or pulls a pattern file. (Until that read runs again, they are read from the game in place - not pulled onto disk.)
- At most six graph objects are tried for a model's materials again (as before 0.2.13), and a mesh two graphs give only stand-ins is taken to be drawn that way and kept.

## Quicker imports, one pattern dropdown (0.2.16)

- Imports were slow since 0.2.13: after a stand-in graph, the import kept trying graph objects up to ten while any mesh was left undressed, even one no graph dresses. It now stops as soon as every mesh a stand-in graph gave its stand-ins to has been dressed for real. The coat images compared to choose a banshee pattern are kept (as tiny thumbnails) in the texture cache, so they are only loaded once.
- The banshee pattern is one dropdown that shows the pattern on the materials now: choosing a pattern applies it, "As imported (no pattern)" takes it off, and "Load pattern file..." opens the file browser and applies the file picked (which then shows in the list). The Apply, Pattern file and Remove buttons are gone.

## Banshee patterns that fit the game's files (0.2.15)

- The game's banshee patterns don't use each banshee's own coat textures: they carry shared coat sets (wl_banshee_body_pc / wl_banshee_heads_pc, and two DLC sets), so 0.2.12's "a pattern made for its coat textures" found none and nothing was applied. Now, when the graph objects name no pattern, the import takes the coat set that looks most like the model's own coats and shows the first pattern on it, and says which.
- Which material takes a pattern's body part and which its head part: a material whose own coat is one of the pattern's takes that part, otherwise the part whose coat image looks most like the material's own coat (compared on small thumbnails). No names are used.

## Flat stand-ins caught too (0.2.14)

- A colour texture that is a tiny image of one flat colour (an engine stand-in such as default grey) now counts as "nothing of its own" too, judged on the loaded image, not its name. This catches stand-ins under shaders that declare no defaults: the banshee's head part, which a prop graph gave flat grey under px_basic, is now dressed from a graph that gives it its real head texture.

## No more stand-in graphs (0.2.13)

- Some graph objects that draw a model only dress it in the engine's stand-ins: a quest prototype gave the banshee default grey and another creature's eyes, and it was the one picked, so the banshee came in white. A graph whose colour textures for most of the meshes it dresses are the shaders' own declared defaults (read from the .mshader files, not from texture names) is now not trusted for any of them: the next graph object dresses them. The import says which.
- When the graph linked for Update is such a stand-in and another graph dresses the model for real, that one is linked and switched on instead, and the stand-in switched off, so exports don't change a prototype graph. Switch it back in the graph list if you meant it.
- Gear the game really draws in default grey (its only graph gives it nothing else) is left as it is, with the note it had.

## Banshees in colour (0.2.12)

- A banshee's colours come from a pattern; its colour texture is only a pale base. The graph objects of wild and ridden banshees don't name a pattern (the game sets it at run time), so imports showed the pale base: the head and body looked white. Now, when no graph object names a pattern, the import shows one of the game's patterns made for this model's own coat textures (the first by name) and says which; pick another under the materials.
- Which materials a pattern goes on, and whether the add-on offers patterns at all, now comes from the materials' coat textures and the game's pattern files, not from "banshee", "head" or "body" in names.

## Nothing decided by names (0.2.11)

- Nothing about a bone is decided by its name any more. A clip's per-bone type codes (joint or group node) now come from the clip being replaced, or else from the game's own clips for that skeleton. The old "ends in _Grp" guess is gone: it was wrong for 23 of 151 group nodes in a sample of the game's clips.
- An image's role in a mesh's material (colour, normal, material...) is taken from what it's plugged into in Blender first; its file-name ending is only used when it isn't plugged into anything the tool recognises.
- Mirror pairing by shape now also pairs a branch whose first bone sits slightly off its twin at rest (the chameleon crawler's antennae): 380 of its 384 left/right bones pair, with none paired wrongly.
- Real-clip checks now include the chameleon crawler: its head-crown pose clip in all five poses, and its mirrored left death.

## Mirrored clips on real creatures (0.2.10)

**Mirroring works on rigs whose animation system has no mirror table.** The crawlers' system
plays their left canter deaths mirrored to make the right ones, but its skeleton table pairs no
bones. So the add-on now pairs bones from the skeleton's own shape. It finds the plane the rest
skeleton is symmetric across, then, parents first, pairs each bone with the child of its parent's
mirror whose rest position is its reflection. Ties between bones sharing a joint are settled by
where their branches go. Bone names aren't used. A system's own table, where it has one, still
wins.

How well the shape pairing matched each skeleton's left/right names:

| Skeleton | Matched | Extra pairs found |
|---|---|---|
| Crawler (tracker) | 196 of 196 | none |
| Ranged crawler | 284 of 284 | none |
| Thanator | 240 of 240 | `L_ThreatA` with `R_ThreatA1` |
| Banshee | 396 of 400 | the thumb look-at drivers, named `_01`/`_02` |

The four banshee bones it left unpaired are rider targets that aren't symmetric at rest.

**Checked on the game's own files**, pulled with `amt_fetch_animsys_cases.py`:
- Both crawlers' left canter deaths played mirrored are the mirror images of the deaths as
  stored: 95% of their matching left/right vertices are within 1 mm. They fall the other way,
  1.4 m and 1.25 m to the other side.
- The banshee's eating, idle and sleep clips that the game plays only in part, and a petting clip
  it plays backwards, come in as exactly those frames.

## Picking how a clip is played (0.2.9)

**A clip the game plays in several ways can be imported in any of them.** The game often uses
one clip more than one way. A canter death is played as it is and also mirrored, which makes the
right-side death. A glide is played as it is and also held as a pose. Select such a clip and the
Animations section lists its ways, one button each (*as it is*, *mirrored*, *a pose at 0%*...).
Import Selected still brings it in as stored. A clip the game plays only one way is still
imported that way without asking, while *As the game plays it* is on. The banshee's system plays
24 of its clips in several ways.

Whether a clip loops isn't something the animation system says about the clip. Looping is set
on the system's layers and states, often with a clip inside a sequence. Reading it from there
gave an answer for only 147 of the banshee's 366 clip uses, and some of those answers were
wrong (an "enter" clip marked as looping). So imports don't guess it.

## The game's animation systems, and held channels fixed (0.2.8)

**Clips sit where the game puts them.** When a clip moves only one channel of a bone, the game
takes the other channel from the clip's held pose. For example, a banshee clip moves the lower
leg's offset but holds its turn. Those held values were left out of the Blender animation, so it showed the
bone's bind instead, and the banshee's feet ended up 9 cm out. Every moved bone now gets both
channels, and every bone of an imported clip sits exactly where the clip puts it.

**The model's animation system.** A model's graph object names its animation system (the
`prefab:AnimSys` node), which the game keeps baked as a `.manimsysbin`. The add-on now reads it,
from the loose files or straight from the game:

- **The Animations list** marks the clips the system plays and lists them first. Clips found
  only through the system, not by their bones, are added. *Its system* shows only those.
- **How the game plays each clip** is shown in the list: as a pose at a set point, only part of
  it, backwards, mirrored, or stretched to a length of its own. With **As the game plays it** on
  (the button beside Import Selected, on by default), a clip is imported that way:
  - a pose comes in as its one frame;
  - a part comes in as just those frames;
  - a backwards clip comes in reversed;
  - a mirrored clip gives each bone its mirror bone's movement, reflected across the model's
    middle. The middle is the plane the system's left and right bone pairs sit across.

  A clip the system plays in more than one way is imported as stored, and the status line lists
  the ways.
- **Bones the system sets itself** are posed by the system's own rule where that rule is a plain
  copy. The Na'vi and human bodies' bend bones (upper arm and thigh) take their upper arm's or
  thigh's own turn and offset. They used to be posed from the geometry. Rules that do sums (the
  Na'vi finger blending) are left out.
- **Exporting** over a clip the system plays specially says how the game will play it, for
  example "the game holds it as one pose: frame 12 of the 25 written".

Checked on the banshee's and the Na'vi body's systems:
- the Na'vi bend bones sit on their upper arm and thigh and turn with them, exactly;
- a pose, a backwards part and a mirrored clip are imported as described. The mirrored banshee
  was checked against its own mirror image: 95% of its matching left/right vertices are within
  0.6 mm.

## Textures through pull, edit, export and re-import; faster materials (0.2.7)

**A new mesh shows the textures of the material you gave it.** When you add a mesh and give it
another mesh's game material (say a copy of the head with the head's material), the export adds
a graph node for it, copied from a mesh with the same shader. That node used to keep the copied
mesh's textures. On re-import the new mesh showed the body's or the eye's textures instead of
the head's. The new node now gets exactly the texture inputs of the mesh the material was built
for, input by input. Images you put into that material yourself are still added on top, as
before.

**Checked end to end:**
1. A model is pulled from the game into an empty folder (Import From Game). The game is
   simulated with real sample files, plus generated textures in a known colour each.
2. It's edited: a mesh is moved, and a new mesh is added with another mesh's material.
3. It's exported, which updates its graph object.
4. It's imported again into a fresh scene.

Every mesh keeps its textures, the new one included. Each texture shows its own image, and
nothing has to be pulled from the game a second time.

A model the game draws through a compound node (the thanator) has no node in its own graph
object for a new mesh to copy. The export then reports the new mesh as not drawn, and leaves it
out rather than guessing.

**Materials load about twice as fast.** One import was decoding the same graph object a dozen
times. Each graph is now decoded once per import. Materials for the thanator went from 3.4 to 1.6
seconds, and for the banshee from 3.2 to 1.3 seconds, with the same results (checked on 448 graph
objects).

## Animation export keeps scale (0.2.6)

**Scaled bones are written.** Clips used to be written only in the older of the game's two clip
layouts (the "delta container"), which has no room for scale, so a bone scaled in Blender came
back unscaled. The export now also writes the "block stream" layout, which most of the game's
clips use and which holds rotation, translation and scale. *Format* in the export dialog chooses:

- *Automatic* (the default) writes the block stream when a bone is scaled, and the delta container
  otherwise, as before.
- *Block stream* always writes the block stream.
- *Delta container* always writes the older layout. Any scale is left out, and the status line
  says so.

The block stream was worked out from the 432 block-stream clips in the samples. Each was taken
apart and rebuilt with every size, offset, padding and checksum worked out again, and all 432
came back byte for byte. Clips are cut into blocks the way the game's exporter cuts them: one
block up to 31 frames, otherwise about 16 frames a block. Bones that hold their bind pose for
the whole clip are left to the game's rest pose, as its own clips do. Only bones that move are
stored.

Checked by re-encoding 97 game clips, including every one with scale. Read back, rotations were
within 0.032 degrees, translations within 0.02 mm and scale within 0.00001. The largest rotation
differences are at half turns, which the format can't store more exactly. An animation scaled in
Blender (evenly, and unevenly on a short clip), exported and imported again, moved the mesh to
within 0.01 mm. Exporting over one of the game's block-stream clips keeps its version, events and
IK lists.

## Untouched exports are byte for byte again (0.2.5)

**A model imported and exported without changes is left exactly as it was again.** From 0.1.140
to 0.2.4, every imported mesh looked changed on export: the import noted its meshes before
parenting them to the armature, and the check covers that too. So every mesh was written again,
and graph objects could be rewritten as well. Untouched meshes are copied byte for byte again, and
only what you change is written. Found by comparing this version against 0.1.137 (models, textures,
animations and exports): nothing else had got worse.

**A clip put on a model it isn't for** (such as a static banshee prop, whose bones are placeholders)
is now said to be for another skeleton, rather than blamed on a moved rest pose.

## Banshee textures, animation filters, faster first imports (0.2.4)

**Banshee body and head textures load again.** Since 0.1.140, a material's textures could be wiped
when the graph object wires them in a way the node reader doesn't follow, as the banshee's skin
does: its body and head came in with no textures. A texture the graph's nodes show still wins,
but one they don't show now keeps what the game's graph gives.

**Filtering the animation list.** The Animations section has a search box that filters as you
type: every word must match the clip's name or game path (so `dlc3` works), and `-word` hides
clips containing it. You can also show only game clips or only files on disk, hide clips outside a
frame range, and sort by best match, name, longest or shortest. "Showing X of Y" appears with a
button to clear the filters. Import Selected won't import a clip the filter is hiding.

**Playback ends on the clip's last frame**, also when Blender's preview range is switched on (it
now follows the imported clip too).

**Faster first import inside a game folder.** Graph objects that can't name the model (its name
isn't anywhere in the file) are no longer fully read to find that out. A thanator import in a
sample game folder went from 9 seconds to 4.

**Textures on a second import.** Images from an earlier import are only reused while their file
is still there, and the folders searched for textures are looked at afresh on each import.

## Faster model and animation imports (0.2.3)

**Animations import 3 to 7 times faster.** A clip's bones are now worked out for all its frames
at once instead of one frame at a time. The longer the clip, the bigger the gain: a 264-frame
hovercheetah clip took 20 seconds and now takes under 3. The keyframes are the same to the bit
(checked on 8.6 million keyframe values).

**Models import 1.5 to 3 times faster.**
- The mesh is filled in a few bulk steps instead of a step per vertex, face and corner. The
  faces are still made the same way, in the same order.
- The model's vertex data is read all at once instead of one value at a time.
- The check of what was imported (used later to skip unchanged meshes on export) reuses the
  weights just written instead of reading every vertex back.

The 91,000-vertex tracker took 8 seconds and now takes 3. Every vertex, edge, face, UV,
colour, normal, weight and stored check matches what the earlier version made, on all the
models tested, so exports of files from before this version behave the same.

## Builds in their own process, checked on Blender 5.2 (0.2.2)

Version numbers now continue from 0.2.1. This release follows the 0.1.138 to 0.1.143 builds, and the updater counts it as newer than all of them.

**The file list and the graph objects are read in a process of their own** (Blender's own
Python, started by the add-on). Blender stays responsive while a build runs, and Stop, or turning
the add-on off, ends it at once. What it saved so far stays usable: each archive set is saved
whole, and the graph links only replace the old ones when they are complete. If no process can be
started, the build runs inside Blender as before.

**Blender 5.2 LTS.** Every test of the add-on now also runs on Blender 5.2.0 LTS. The one
deprecation it reported (materials' "Use Nodes" switch, going in Blender 6.0) is no longer used on
Blender 5 and later.

## Export preview and smaller fixes (0.1.142)

**Preview files only.** The export dialog has a "Preview files only" option. It runs the export,
lists every file it would make, replace or remove (the model, graph objects, textures, cloth...),
then puts every file back as it was: nothing is written. The list is shown in the panel (with a
button to hide it) and in full in the console. A real export afterwards changes exactly those files.

**An export that is undone** now also puts the graph list back as it was (which file each graph
points at, and its status), not only the files.

**Smaller fixes from the audit:**
- The sweep sets each frame once for all meshes instead of once per mesh, and always includes the
  clip's last frame. A mesh whose modifiers change its vertex count is noted as not measured
  instead of being measured against the wrong edges.
- Searching one kind of file (models, graph objects) is faster: up to ten times on a large list. The
  results are the same.
- Pulling a file from the game looks it up once instead of twice. A file that appears while it is
  being pulled (pulled by something else, or put there by you) is left as it is.

## Game file list, safe destinations and speed (0.1.141)

**The game file list is kept whole.**
- Every archive set's files are kept, and the game's own rule picks the one used (the last set in
  load order). A DLC that stops shipping a file, or is uninstalled, gives the base game's back.
- Each archive set is saved together with its effect on the list, so a build stopped part-way
  leaves a consistent list. The panel then says "Finish building the file list".
- A moved game install is noticed. Building again only notes the new place: nothing is read again.
- The graph objects are read again when their archive set changed, even if a file kept its place
  and size.
- A list from an earlier version is built afresh once.

**Damaged data stops early, with its name.**
- A file table that loops, a read past the end of a data file, or a file listed as larger than
  any game file stops before anything is allocated. So does a model whose counts can't fit in
  its file.
- Images larger than 8192 x 8192 aren't converted for the game.
- Cluster data is checked byte for byte against the model: everything copied from the vertex
  streams, each cluster's bone slot (worked out again) and its record's flags. A mismatch names
  the cluster, the stream and the field, and nothing is written.

**Where files go.**
- Files whose place comes from a game path (a graph's juice, a graph copied into the game folder,
  a pulled game file, a converted texture) go through one set of rules:
  - a path with '..', a drive, or a name a file can't have is refused, never renamed;
  - two folders differing only by letter case are refused as ambiguous;
  - a folder link that leads outside the game folder is refused.
- A linked graph outside the model's game folder that came in a .blend from somewhere else isn't
  changed by an export until you tick it in the graph list on this computer. Graphs in the game
  folder, and graphs you linked yourself, work as before.
- After an export the report counts the files that are new, replaced, unchanged and removed. The
  console lists each one.

**Turning the add-on off** stops the file list and graph reading together (no long waits), drops
its timers, and keeps anything still finishing from saving. Turning it back on waits for that.

**Faster.**
- An Update reads the model once, however many graphs are linked (five graphs: 22 reads before).
- Looking up a graph's mesh nodes uses an index kept per edit, not a walk over every node.
- Building cluster data no longer slows down on vertices shared by many triangles (a 4,000-triangle
  fan: 290 ms before, 7 ms now). Ordinary models are about a quarter faster. The clusters made are
  exactly the same as before.

## The right objects and the right graph nodes (0.1.140)

**Changed objects are always written.** The check that leaves untouched meshes alone now also counts:
- seams (the export splits along them);
- a move of the object's parent;
- the modifiers that are switched on.

An object with any switched-on modifier other than Armature is always written. Before, an edit made
only with seams, a modifier or a parent move could be skipped.

**Objects are matched by what they are, not just their name.**
- An Empty, another scene's object, or another model's mesh with a model mesh's name no longer
  stops that mesh importing. The mesh comes in beside it (suffixed), the tool remembers its real
  name, and the export never writes the namesake.
- The model's armature is an armature with the model's bones, never just any object of that name.

**Graph objects:**
- A model of the same name in another folder is another model. A rename or move points only this
  model's references at the new file.
- A moved model's cloth and dangle physics follow it to its folder.
- A mesh whose nodes come back after a rename gets the new model file and feeds what it fed before
  (a Cloth node, a pass), wherever that input is still free.
- Two meshes swapping names stay two meshes.
- Changing one texture slot no longer changes another slot fed by the same constant.
- Tidying a graph never removes a Cloth node that was already there for another model.
- Materials are built from the graph as it is now (your edits, saved as text), not from its .bak.
  A text-only graph works too.
- Finding a model's graph matches its whole file name ('cat.mmb' isn't 'wildcat.mmb'). A graph
  whose nodes really draw the model is chosen over one that only mentions it.
- A graph whose update fails part-way is left exactly as it was, and that's reported as an error:
  during an export, the export isn't kept. The panel lists failures first, and every line goes to
  the console.

**Also:**
- The export's evaluated copy keeps every data layer.
- Its temporary triangulate modifier never stays on an object.
- Linked UV scaling works in Blender 5 and has an undo step, as do the normals tools.

## Exports are all or nothing (0.1.139)

An export now either happens completely or not at all:

- **What's kept.** Every file an export changes (the model, its cloth, graph objects, textures it
  places, .bak copies) is noted in a journal before it's first changed. The export is kept only if
  it finishes, reports no error, and its model, graphs and cloth read back correctly.
- **What happens otherwise.** Every file is put back byte for byte, files it made are removed, and
  the model is loaded again from its file. The panel says what went wrong. Before, a failure part-way
  (or an error the export reported and carried on past) could leave the model and its cloth or graph
  out of step.
- **If Blender closes or crashes mid-export,** the panel shows the files that were changed, with
  "Put them back" and "Keep them". Exporting is paused until you choose.
- **Exporting under a new name** (a renamed collection, or another file chosen) no longer touches the
  loaded model. It's copied to the new name and the copy is exported. The loaded model's file stays
  byte for byte as it was, with or without skeleton changes.
- **A failure while preparing meshes** puts every object's own mesh back.
- **The scene's objects** are only noted as matching the file once the export is kept. An undone
  export can't make the next one skip a changed object.

**Graph objects edited elsewhere aren't overwritten.** If a graph's file changed on disk since the
tool read it (another editor, a tool, a restore), saving it is refused instead of putting the old
version back. A graph with no unsaved edits is simply read again.

**Dangle physics shared with a base model.** When a model reads another model's .mreflex (a _MOD
model and its base), the panel says so and offers "Save as <model>.mreflex" (its own file, the
shared one untouched) or "Save over ... (shared)", which asks first.

## Safer updates and fixes from the code audit (0.1.138)

**Updates come as whole releases from SaintBaron's GitHub.** The tool used to check J-Lyt's branch
and, on Update, replace a handful of its files one by one, so an update could leave a mix of
versions. Now:

- It looks only at the GitHub Releases of SaintBaron/AFoPMeshTool, and only when Blender's
  "Allow Online Access" is on (Preferences > System > Network). With it off, the tool makes no
  network request at all.
- Update downloads the release zip and installs it only if every check passes: its size and SHA-256
  match what GitHub reports, every file matches the release's own manifest (none missing, none extra,
  none changed), every Python file compiles, and the version is the one the release names.
- The installed version is kept, and "Restore" in the panel puts it back.
- The tool no longer downloads single missing files. If a file is missing, the panel says so and
  asks for the whole zip.
- To publish a release: tag it vX.Y.Z and attach AFoPMeshTool-vX.Y.Z.zip.

**Fixed:**

- Imported animations now really are linear between frames (they were Bézier), and bone names with
  quotes or backslashes get working animation paths.
- A model that can't be read no longer leaves the previous model paired with the new file: the
  import stops and says why. After reopening a .blend, the model loaded is the open scene's. An
  export checks it has the scene's own model.
- A mesh whose vertices can't be read is never taken for a removed mesh. Update stops and names the
  mesh, instead of deleting its nodes from the graph.
- A .dds the tool didn't write is never replaced. When one shares a name with an image being
  converted, the conversion goes into game_dds/ beside it.
- Two different textures with the same name from different folders no longer overwrite each other
  next to the model. A texture replaced in a later update is kept as .bak.
- The juice editor saves only into the juice of the graph it was loaded for, and not over a file
  changed on disk since.
- Animation export checks the bone names fit the format and re-reads the clip before writing it,
  then replaces the file in one step. As with models, the first .bak (the original) is kept.
  Juice files and settings are written the same way.
- Bake Deform refuses meshes whose geometry a modifier changes, leaves no partial shape keys, and
  only switches the Armature modifier off after a complete bake.
- Bone weights are rounded to the nearest possible values (each within one step of exact).
- The panel's status no longer loads the Oodle decoder to show where it is, and background work no
  longer calls into Blender.
- Disabling the add-on removes everything it added.
- The sweep and truth scans count failures, keep add-on versions apart, and pack only this run's
  sample files (--no-samples leaves them out).

## Scale, and the .anim format checked byte by byte (0.1.137)

Some rigs animate scale as well as rotation and translation. The tetrapteron folds its feathers by
scaling them down to a tenth along their length, and the hovercheetah's wings are held folded by
scale in its clips. The tool now reads scale, both animated and held, and animates it on the bones that
change size. Before this, those feathers stayed out and those wings stayed spread.

The format is now written down as a specification (kept with the tool's source, not in the release). It places
every byte of a clip from the clip's own fields, with no searching. On 1,111 of the game's clips it
places 98.5% of all bytes, and every byte of 878 of them, across all three layouts (the v5–v8 one,
the "delta" one, and the block one). Along the way it settled:

- The pool's 32-bit check value is FNV-1a over the bytes from pool+12 to the names.
- A flag word says whether the rig has scale channels, and whether the clip is single-block or
  multi-block.
- All padding is accounted for, and the order of the curves follows one plain rule (it matches the
  decoder on all 681 animated clips).
- The event block (EVCH) is read to its last byte: per-frame event channels such as foot contacts,
  the clip's game path, and each foot's contacts.

What it doesn't place yet: the contents of PART when a clip carries a nested puppet (a rider's
saddle rig, for example) or old IK lists and export paths. The truth scan's part D runs this check
over every clip in your game files and lists anything it can't place.

## Helper bones move as the game moves them (0.1.137)

The game records some clips in the running game itself; those hold the rig's helper bones (the bend
and twist bones no ordinary clip has), so they show what the game does with them. The helper rule now
follows those recordings instead of an estimate:

- A twist bone takes its limb's twist in proportion to where it sits along the limb. The Na'vi
  forearm's five twist bones sit 0.2, 0.4, 0.6, 0.8 and 1.0 of the way to the hand, and the game
  turns them by 0.20, 0.39, 0.59, 0.80 and 1.00 of the hand's twist.
- A bend bone follows its bone's swing and takes none of its twist (the recordings: none).
- Bones no clip of the rig holds (the "expand" bones on Na'vi limbs, spine and hands) aren't moved
  by the game's animation. Once "From the game" has read the animations, the tool leaves them on
  their parent instead of guessing a motion for them. Without that, they are still found by shape.

The skin holds together as before or slightly better on every Na'vi clip tested.

A second scan, amt_truth.py (kept with the tool's source, not in the release), compares the helper rule with every recording
in your game files, looks for left/right pairs where one side stays still (by clip layout), and
counts one-frame jumps by where they fall in a clip's data blocks.

## Clips made for another creature are told apart (0.1.136)

The whole-game sweep found that the worst "torn" results came from clips put on a creature they weren't made for. Many creatures share bone names (`C_spine_01`, `L_F_upperLeg`...). Going by names alone, the hover-cheetah was offered zakru clips, the mastodon and the tracker the armoured prey's, and the animation list offered them too.

- **Bone lengths tell them apart, not names.** A clip carries each bone's offset from its parent. On a clip made for the skeleton, those are the skeleton's own bone lengths. Checked on the game's clips: on clips made for the model, 76–98% of the shared bones are within 2%; on clips made for another creature, 0–2% are.
  - **The animation list** now leaves out clips made for another creature. It reads one clip per rig (and loose clips on disk) and compares their bone lengths with the model's. *Also clips for skeletons of other proportions* lists them, marked.
  - **Importing one anyway** works. The status line says it was made for another creature and can't look right, and it plays with the model's own bone lengths. Each creature's bones also rest at different angles, so another creature's turns don't carry over; the shorter bones don't repair that.
- **The sweep** uses the same test: it only puts on a model the clips made for its skeleton, and notes how many rigs it left out. It now counts stretch only, not shrinking: a closing eyelid or a folding part shrinks, a torn joint stretches. It needs 0.1.136.
- **Seen in the sweep, and left as they are:** some creatures' teeth and eyelids take a pose of their own in every clip. The banshee's upper teeth are folded back (retracted) in flight. These are the clips' own poses, read correctly: the same values come out of every clip that holds the face. Clips without the face match the model's rest exactly.

## Helper bones and texture inputs found without names (0.1.135)

0.1.132 and 0.1.134 recognised helper bones and detail normals by their names. Each rig names them differently, so a model nobody had tried could still come out torn or grainy. Both are now read from the data itself.

- **Helper bones, by the skeleton's shape.** A bone counts as a helper when it meets all of these:
  - the clip doesn't hold it;
  - no bone the clip holds hangs below it;
  - it carries skin;
  - it lies on a bone the clip moves (its head on that bone's line, within 8% of the bone's length);
  - it is turned as that bone is, or mirrored. Helpers are made as copies of their bone: on the banshee and the Na'vi body they match it to within half a degree.

  What it does then depends on where it hangs:
  - **from above the bone** (the banshee's toe bend, a Na'vi's thigh and shoulder bend and twist bones): it follows that bone. At the joint it takes the bone's swing and half its twist; further along, a share of the twist by its place along the bone;
  - **from the bone itself**, along it (forearm and shin twist bones): a share of the twist of the bone below it (the hand or the foot);
  - **from another helper**: only on that helper's bone, otherwise it moves with it;
  - **off the line but next to a joint** (driver and "expand" bones): a quarter of the way from its parent to that bone.

  On the banshee's feet and the Na'vi body this matches what the names said, as well or better: the banshee's feet stretch 4.6% (names: 5.2%); a Na'vi walk at worst 40% (names: 41%); five more Na'vi clips the same as with names. The thanator, which has no helpers, has none found.
- **Exporting** writes the bones the game's own clips for that skeleton hold. It reads them from the game's list of animations, or from the clips for that skeleton on disk. Over an existing clip, it writes that clip's own bones. The status line says which source it used. If there's none, every bone is written and the status line says so. *Only the bones the game's clips hold* turns this off.
- **Texture inputs, from the graph's own nodes.** Each mesh node in a graph object names its shader and which texture is wired to which of the shader's inputs, and the shader's own list says what each input is (Color, Normal, Material, Detail Normal, Wrinkle Map...). That is now the authority for every mesh the graph has a node for.
  - When a mesh has alternative nodes, the shader comes from the node with the most texture inputs wired, and the colour, normal and material come from the node that has them as files. The player body has three: its skin shader, filled in at run time from customisation, a basic node wired to its own textures, and the workbench.
  - Textures on the shader's other inputs stay there.
  - When a shader file isn't on disk, the inputs every surface shader shares (colour, normal, material) still place them.
  - Meshes drawn from compound nodes keep the older reading.

  One name rule is left. A material its graph wires no colour to at all (the first-person body, whose skin the game sets at run time) takes `<model>_d / _n / _m` from beside the model.
- **The BionIK solver files** (`.biksolver`) set up the game's leg, spine and tail IK for foot planting and look-at. None of the helper bones appear in them, so the game doesn't move helpers by IK, and the shape rule above is how the tool places them.

### The sweep (`amt_sweep.py`)

A script that checks the whole game for models and animations that come out wrong, using the add-on itself. It is kept with the tool's source, not in the release, and handed out when a check across the game is wanted.

## Grainy skin textures, Na'vi bodies in animations, and frames in the animation list (0.1.134)

- **Skin that looked like static.** The player's Na'vi body (`p_body_01_m`) was given the wrong normal map. Its graph object wires a tiling skin-pore "detail normal" (`ch_dn_skin_01_n.dds`, 256 px, meant to repeat many times over the skin) straight into the body material, and the tool used it as the body's own normal map. The pores, stretched once over the whole body, read as a grain of static. A detail normal (`_dn_`, `detail_n`, `_detail_` in its name) is now never taken as a surface's normal map. The body gets `p_body_01_m_n.dds`, and the detail normal is kept as the material's *DetailNormal* input. A texture wired to another of the material's inputs (wrinkle maps, extend and contract normals) is no longer borrowed as its colour, normal or mask either.
- **First-person body textures.** The first-person body (`p_body_01_fp_m`) has no colour in its graph object, because the game puts the skin on at run time from the character's customisation. A material like that now gets the model's own `<model>_d / _n / _m` textures from beside it or its `textures` folder. It used to come in grey.
- **Na'vi (and human) bodies in animations.** These bodies have the same kind of helper bones as the banshee's feet (0.1.132): `L_upperLeg_bend01` with `twist01..03` along the thigh, the same at the shoulders, and twist bones along the forearms and shins. Their naming is different, so 0.1.132 didn't recognise them. They stayed with the pelvis and shoulders and tore the thighs and upper arms apart at the joints in every animation. Both namings are now recognised; the Na'vi body has 258 helper bones. Twist bones that hang from the forearm or shin take a share of the hand's or foot's twist, as a forearm does. On a Na'vi walk, the worst stretch of that skin falls to 41% from 142%. Exported clips leave these bones to the game too.
- **The animation list shows each clip's frames and bones.** Frames come from the clip's header. Bones show how many of the clip's bones are on the model's skeleton, out of how many the clip has. The game's clips get their frame counts the next time the tool reads the game's graph objects and animations. That happens by itself in the background, and only the animations are read again.

## Joints that turn far: thanator back legs and many more (0.1.133)

Some animations played with legs that didn't bend: a thanator's back knees and ankles stayed straight in its trot and gallop. The clips hold those rotations, and the codec read them correctly. A check after it threw them away: it dropped any rotation curve with a part above 0.8. That limit only holds for the "smallest three" way of storing a rotation (no part above 0.707). These clips store the rotation's x, y and z, with w worked out from them, so a part can be anything up to 1. Every joint turned more than about 106 degrees from its parent tripped it. The thanator's back knee is a clean one-axis hinge that bends to 122 degrees.

- **What changed:** the check now drops only a curve that isn't a rotation at all, with values that aren't numbers or x, y and z past 1 together. It still catches the rare broken slots it was written for.
- **How much it affected:** over the 1,072 sample clips, 3,410 rotation curves in 454 clips were being thrown away and held at the bind pose. They were mostly knees, ankles and toes of creatures, plus some spines, flaps and eyelids. All of them now play.
- **On the thanator:** the back knees and ankles now bend 35–83 degrees through its trot and gallop. In the trot, a back foot slides 8 cm while planted where it slid 63 cm (the other: 59 where it was 119).

## Loading from the game in the top box, a panel that doesn't wait, and banshee feet (0.1.132)

- **Loading a model is the first thing in the panel.** The top box (always open) has **Import a Model File (.mmb)** and, under it, **From the game**: type words of a model's name and press Import. The search, its kinds (models, graph objects, compound nodes, animations, any file) and the results are the same as before; they used to be in a section of their own lower down. Setting up (the extractor, the game, where pulled files go) folds away under the *From the game* line once it is done. While it isn't done, that line says what is missing, and the one button that is needed (**Build file list**) shows without opening it.
- **No wait when the panel is first opened.** Where the game stands (the extractor, the game's archives, the file list, which graph objects were read) is now worked out in the background as Blender starts. The first look after starting the computer used to read the file list from disk while the panel was being drawn, which made the first click on an arrow stick. The file count shown is the one noted when the list was built, and is no longer counted each time. Listing the banshee patterns looks only where the game keeps them (`gameplay/vanity/juice`) and no longer goes through the whole game folder. A model loaded with every section open now draws in about a millisecond.
- **Set-up stays quick with the animations.** Since 0.1.131 the background reading also notes which skeleton each of the game's 22,732 animations is for. It now reads only the bone names (33 times faster than reading the whole clip, and the same names on all 1,228 clips checked): about 3 seconds for all of them where it would have been nearly two minutes.
- **Banshee legs in animations.** The banshee's rig has helper bones the game moves itself while a clip plays. Bend and twist bones (`fingerThumbBaseBend_01`, `Twist_01..03`) spread the hind toe's turn along it; driver and expand bones sit at the shoulders. The game's clips don't hold them, and they hang from the bone above the joint, so they stayed behind whenever a foot turned and tore the toe's skin out of shape. They now follow the bones they are named after:
  - a bend bone takes that bone's swing and half its twist;
  - twist bones take a share of the twist by where they sit along the bone;
  - drivers and expand bones go a quarter of the way.

  The game doesn't store these shares. They were chosen so the skin on those bones stretches no more than the leg's own skin does: over eight banshee clips it now stretches less than half as much as before (5% on average where it was 12%; in the worst frames 56–173% where it was 148–464%). Any creature whose rig has helper bones named this way gets the same.
  - **Exporting** leaves these bones out, as almost all of the game's clips do, so the game keeps moving them (*Leave helper bones to the game*, on by default). Exporting over a clip that holds them (a few cinematics and creature captures do) keeps them.

## Animations listed with the model, exporting new animations, and editing a graph's .juice (0.1.131)

- **The model's animations are listed when you import it.** The panel's **Animations (.anim)** section lists every clip made for the model's skeleton: the game's own clips (from the file list, when "From the game" is set up) and `.anim` files in the model's folder and the game folder's `snowdrop/animation` folders. A clip counts when it moves at least a quarter of the skeleton's bones and at least half of its own bones are on the skeleton, so camera and prop clips stay out. A loose copy of a game clip is listed in place of the game's. Select one and **Import Selected** puts it on the armature (a clip still in the game is pulled first); **Find** lists them again for the selected armature. The game's clips are listed once the tool has read the game's animations: it does this by itself in the background (with the graph objects' reading, from 0.1.131; graph objects read before are not read again).
- **File > Export > AFoP Animation (.anim)**, also **Export** in the Animations section, writes the armature's animation as a game clip. The animation can be one you imported and changed, or one made from nothing: animate the pose bones in Blender as usual. The clip is written the way the game's own exporter writes it:
  - the delta layout (version 17), at the scene's frame rate, over the scene's frame range or a range you give;
  - smallest-three rotations and packed translations;
  - a bone that doesn't move written once as its pose;
  - every bone of the model's skeleton in the file's order, with joints and `_Grp` nodes typed as the game types them.

  The writer was checked against the game's clips. Every delta clip in the game (161 of them, versions 10 to 19, every encoding) splits into its parts and joins back byte for byte. Game clips imported and exported again come back within 0.006 degrees and 0.4 mm, which is the format's own precision.
  - **Exporting over a game clip** keeps that clip's version, its events (footsteps, sounds) and its IK lists (*Keep events*, on by default). The old file is kept as `.bak`.
- **Juice (a graph's extra data).** The loaded graph names its `.juice` (its *ExtraDataFile*). A **Juice** box under the cloth, physics and skeleton files reads it from the game folder, or pulls it from the game, and lists its values: the flags (*myIsValid*, *myContainsCapsules*...), the physics files its collisions use, collision masks and types, fragments and cover volumes. Each value can be changed in the panel and keeps its kind. A flag stays TRUE or FALSE, a number stays a number, and a value that doesn't fit is refused and put back, with the reason shown. **Save** writes it into the game folder at its game path. The old file is kept as `.bak`. Everything you didn't change stays byte for byte, including the size number the game reads.
  - The edits the tool makes itself (meshes, textures, cloth, dangle physics, bounds) never change a juice, so it is only touched when you change it here.
- **Graph values:** the graph panel's **Advanced editing** (the graph's settings, every node's fields, the values wired into its pins, editing as text) is under **More**. Before this version it only showed once an Update had run.

## The model's graph object is linked by itself (0.1.130)

You don't need to pick the graph object any more: the tool links the one the game reads, when you import a model and again before every export.

- **What gets linked:** a graph that draws this model (names its .mmb), whatever it's called. The tool looks, in this order:
  1. edited graphs in the game folder the model is in (someone's mod for this item);
  2. the game's own graphs there;
  3. graphs beside the model;
  4. with "From the game" set up, the game itself, using its list of which graphs draw which model. A graph still in the game is pulled into the game folder first.

  Other graphs that draw the model are listed, switched off.
- **A graph outside the game folder** (the extractor's output folder, a download) is never read by the game, so updating it changes nothing in game. When the game folder holds a graph for the model, that one is linked and updated and the outside copy is switched off and left untouched. When it doesn't, the panel says so and offers **Use the Game's Graph** and **Copy into Game Folder**. Copy into Game Folder puts the graph at its own game path and updates that copy from then on.
- **A .blend from another PC:** a linked graph whose file isn't on this PC is linked again from the same game path in this game folder.
- **Another model imported into the scene:** the first model's graphs are put away (and come back with it), and the new model's own graph is linked.
- **Left as you set them:** graphs you switched off, and a graph you linked on purpose for another model (a stand-in) inside the game folder.

## Every animation layout in the game decodes (0.1.128)

A scan of all 22,732 `.anim` files in the game found the clips the codec couldn't read yet. These are now decoded, each checked against clips of the same rig that already decoded:

- **v10-v12 delta clips** (about 1,020): 8-byte rotations that are whole 16-bit quaternions. Their unchanging bones match a v13 clip of the same rig to within 0.05 degrees.
- **v17-v19 delta clips with 8-byte rotations** (about 50: the Direhorse, hexapede, lanthorn and lintu idles, the dragon's rotor blades and more): a 20-bit "smallest three" quaternion. Their unchanging bones match the newer clips of the rig to 0.0002 degrees.
- **v17-v19 delta clips with 16-byte rotations** (7): plain float quaternions, some with float translations in metres.
- **Delta clips that animate every rotation** now read their record size from the frame count. 0.1.127 read some of these (v10 turn clips) as noise.
- **Rigs that animate scale** (about 140 clips: hyperdeer, hovering creatures, hexapedes, tetrapteron): the clip lists its stream channels in a way that includes scale, and the codec already followed that list. The importer no longer refuses these clips before the codec gets to them.
- **Held poses** (about 1,300 clips that move nothing): grips, aim poses, prop poses, cutscene crowd poses. These store a pose, and it comes in as one frame instead of being refused. This includes clips whose blocks are all empty (flagged as moving, but holding one value).
- **Smaller fixes:** a single-block layout with filler bytes after its curve list, and clips made only of constant blocks.
- **The pre-v10 layout** (16 clips, v5/v7/v8, all for an old test rig, "Marker / Hips / Spine"; 0.1.129). These carry their own bind pose (the TRFO section), stored as reversed float groups. Every animated track passes through its bone's bind value, which pins the layout, so these decode fully. One of them (`genericskeleton_male`) is just that bind pose.

The scan script (`amt_anim_scan.py`) now flags only what a broken decode looks like: many wild steps, or rotations that aren't unit length. Big single steps (eyelids, hair, a thrown spear) and bones hundreds of metres out (cutscene markers) are real.

## Animations (.anim) (0.1.127)

**File > Import > AFoP Animation (.anim)** puts a game animation on an armature imported from the model it is for. So does **Import** next to a clip in "From the game" with the new kind **Animations**.

- **Decoding** is Joss's own codec from his AFOPWithAim add-on (`upstream/formats/snowdrop_anim.py`; extended in 0.1.128, see above):
  - both containers: the pre-17 "delta" one (some v17 clips use it too) and the v17+ block stream, single- or multi-block;
  - the unchanging channels, read from the file's own skip bitmap;
  - the clip's own pose for the bones it doesn't animate.
- **Binding** is AFOPWithAim's "mmb-bind" method: each bone is driven by its world-space deformation, worked out from the model's own bind matrices, so Blender's per-bone roll never matters.
  - The tie between the file's frame and the armature's is measured from the armature itself each time, so it holds for this add-on's armatures and for armatures moved or turned since import.
  - Tested on the Na'vi body: the posed mesh is within 0.004 mm of where the clip's bone transforms put it.
- **Keyframes** go straight into the action's curves (Blender 4.4+ layered actions included), with no rotation flipping the long way round. The scene takes the clip's frames and frame rate (both can be switched off).
- **Clips that can't be bound are refused with the reason:** a clip for another skeleton (fewer than half its moving bones in the armature), a clip that stores no pose at all, or a layout the codec doesn't decode yet. Import the model the clip is for first: its skeleton is read from the loaded .mmb.
- **Dual-quaternion skinning:** the import turns on Preserve Volume on the armature's meshes, which is how the game skins them (the claws don't collapse). glTF and FBX keep only linear skinning, so **Object > Animation > Bake Deform for Export** bakes the deformation into shape keys, one per frame (also from AFOPWithAim).

## Models the game draws grey say so (0.1.126)

Some models have no textures of their own: the only graph that draws them gives them Snowdrop's placeholder textures (default grey, flat normal). `fa_banshee_prop` is one: only a quest prototype graph draws it, with `px_basic` and the placeholders. The import log now says so, so a grey model isn't taken for a failed import.

## Faster graph reading, and progress bars you can trust (0.1.125)

- **Reading graph objects is faster.** The search for model and compound names inside each file is about 70 times faster (same results). Files are read in the order they lie on disk, on up to 8 threads.
- **Only what changed is read again.** After a game update, the add-on reads only the graph objects and compound nodes whose place or size in the archives changed. The rest carry over from last time. (The first read after installing this version still reads everything once.)
- **The file-list bar moves with the clock.** Each archive set gets a share of the bar by the size of its file table, so the base game's big table no longer sits at a few percent for most of the build. Each step's share comes from how long it took last time, and from earlier archive sets in the same run. The bar never goes backwards.
- **Time left** shows beside both bars once there's enough to estimate from.

## Props drawn by compound nodes, Banshee patterns from the game, and importing from a graph (0.1.124)

- **Props drawn by a compound node** now come in dressed. Many props have no graph object of their own: they're drawn inside a `.mcompoundnode` that a bigger graph places. The background read ("Read graph objects…") now reads compound nodes too, so the tool knows which compounds draw each model and which graphs use each compound. If no graph object dresses a mesh, the tool looks for a compound that names the model, takes the materials from it (or from the graph that uses it, which carries the real values), and says so in the import log.
- **Banshee patterns from the game.** The Banshee panel lists every pattern file in the game by name. Choose one and press Apply: the tool pulls it, plus the colour pattern, control and coat texture it names. "Pattern file..." still opens a loose file.
- **A Banshee's own pattern on import.** When a Banshee's graph object names a colour pattern and control by ID, the tool finds those files and applies them. It finds them through the pattern files, or by the ID inside the files themselves.
- **Import from a graph object or compound node.** In "From the game", choose the kind "Graph objects" or "Compound nodes" and select one. The panel lists the models it draws, including those in the compounds it places. Each has an Import button that takes the materials from the file you chose.

## Faster panel, and materials for models whose graph object is named differently (0.1.123)

- **The panel redraws quickly again.** Every look-up of a node in a graph object read the whole
  graph again, so drawing the panel took time in proportion to the square of the graph's size - on a
  big gear graph a few tenths of a second per redraw, and opening a dropdown redraws the panel
  several times. The graph's index is now kept between look-ups (and made again whenever a node is
  added or removed): the same panel draws in about 3 ms instead of 150.
- **A model whose graph object has another name gets its materials.** The tool finds a model's
  graph object by name; many aren't named like their model (a prop or item graph is often named for
  the item, e.g. a rifle drawn by `..._assault_rifle_interactable`). Once the file list is built,
  the tool now reads every graph object of the game once, in the background, and notes which
  models each one draws (a small file beside the file list; pulling files goes on meanwhile). It
  starts by itself once a session when the file list is ready, with progress and a stop button in
  Game Files; a new file list (the game updated) means reading them again. Import then finds a
  model's graph object whatever it is called.
- Cloth-simulation meshes (`..._CLOTH_SIM`) get no material: the game simulates them and never draws
  them.
