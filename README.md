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
- **A replaced mesh is replaced at every distance.** When a mesh's LOD0 object has a different vertex count from the model's LOD0 (or the file's other LODs still hold another model) and its other LODs aren't in the scene, those LODs are made from the LOD0 object: reduced with Blender's Decimate to 50%, 25% and 12% of its faces (meshes under 250 faces keep the LOD0 geometry). Make `_LOD1`... objects yourself for hand-made ones. The same goes for new meshes and models made from scratch. Otherwise the game keeps showing the old model at those distances.
- **The scene is the authority.** The model is made from the scene and the export never changes the scene: no objects are replaced, added or copied, and nothing is read back from the file. What is in the model's collection is what the model holds - its meshes (one per material of each object) and its skeleton.
- **The skeleton is the armature's.** Add a bone to the armature and it is added to the model (after the others, under its parent); delete one and it is removed; move one or give it another parent and it is rewritten. Every mesh's bone slots follow: the index, and for a bone that moved the bind matrix, so the mesh sits at rest where it did. A deleted bone that a mesh is still skinned to hands its slot to the nearest kept bone above it; if that bone already has a slot in the mesh, the deleted bone is kept and the export says so. Blender's bones can't hold everything a model's bones do (no scale, their own roll), so each bone is noted as it was read and only bones that changed since are rewritten - by how they changed. An armature imported with an older version has no such notes: added, deleted and reparented bones are still followed, moved ones aren't until the model is imported again.
- **Cluster data is rebuilt.** Many game meshes (`lod_info_type` 2) carry, per LOD, a second copy of their geometry cut into GPU clusters of up to 64 vertices and 64 triangles, stored after the ordinary LOD data; the game draws from it, and each cluster vertex carries its own copy of the skin weights. After an export every mesh that was written (and any whose cluster data no longer counts its triangles) gets that data rebuilt from the LOD data now in the file: clusters, re-quantised positions, copied vertex bytes, culling data (static meshes: a sphere and a box, the form the game uses for clusters without a back-face cone; skinned meshes: the bone slot and a sphere 4 times the tight one, the most the game's own were seen to allow), and the LOD records' seven offsets. Each rebuilt section is read back and compared with its LOD before the file is written; untouched meshes keep the game's own sections byte for byte. If the file's sections are out of step, all of them are rebuilt. The format is in `meshlet.py` (from Joss's v0.1.75 branch, checked against 250 sections of the game's files). If a rebuild fails, or a mesh has an empty LOD (the game has no clustered mesh with one), those meshes are written as plain LOD meshes without cluster data instead; there is no setting for this.
- **Tangents.** A mesh whose vertex count changed gets the tangents Blender computes from its UVs, written as the game stores them: four int8 (x, y, z, and the handedness as +127 or -127) after the normal. Earlier versions copied the old model's tangent bytes by vertex number onto new geometry.
- **One import, one export.** *File > Import > AFoP Model* loads a model and brings LOD0 of every mesh into the scene; a mesh the model holds with no geometry comes in as an object with no vertices. *File > Export > AFoP Model* writes the scene. The older operators (load, import one LOD, import all LODs, export one LOD, export all LODs) are gone.
- **Overwrite existing file** decides where every export goes: ticked, the loaded model and the linked graph objects are overwritten (a graph's first overwrite keeps a `.bak`); unticked, `_MOD` copies are written and the originals are left alone. File > Export opens on the same file name.
- **No mesh list and no per-mesh tools in the panel.** The scene is the model: what is in the model's collection is what gets exported. Rename an object and its mesh is renamed (any length); delete it and the mesh is taken out of the model; add one and a mesh is added. Weight a mesh to a bone it has no slot for and the slot is added on export. Other LODs are made from LOD0. UVs are scaled in Blender's UV editor. The one skeleton tool left is *Add bones from another .mmb*, for bones the model doesn't have.
- **Changed objects are written whole** (positions, normals, weights, UVs): *Export Normals / Weights / UVs* are on by default and are only there to switch one off. Objects that are exactly what was read from the model are not written at all; with nothing changed, the export is an exact copy of the file.
- **No `_MOD` copies.** Every export replaces the file it is for - the model, its `.mcloth`, the loaded graph objects, the `.mreflex` - and the first version it replaces is kept once as `<name>.bak` (a later export never overwrites a `.bak`, so it stays the file you started from). *Overwrite existing file* is gone. A collection renamed in Blender, or another name typed in the export dialog, still writes a new file. Old `_MOD` graph copies are no longer opened in place of the graph they were made from: load them directly if you want them.
- **One panel.** *AFoP Mesh Tool* in Scene properties holds everything, in sections that open and close: the model, graph objects, materials and textures, mesh and skeleton tools, dangle physics, game config (force LOD0), and the version row.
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
- **From the game (Tsaheylu Extractor).** Point the tool at your own Tsaheylu Extractor folder and it reads files straight out of the installed game, so nothing has to be exported by hand first. This is the same arrangement Pandora Paint uses - the same archive reader file, the same way of loading the extractor's reader, the same `pp_ooz` - and the tool looks for the extractor and the game by itself the first time the section is opened: Pandora Paint's own setup if it is installed, then Desktop / Downloads / Documents and Steam / Ubisoft Connect libraries (**Find automatically** looks again). In the panel's *From the game* section: check or choose the extractor folder and the game folder, choose the folder pulled files go into (your folder of loose game files, laid out `blue/...`), then **Build file list** - a few minutes, once, and again after a game update. It runs in the background with a progress bar: you can keep working, and stop it (what was read is kept, and building again carries on from there). After that:
  - type words of a model's name, press **Import**: the model is pulled with its `.mcloth` and the graph objects named after it, and loaded;
  - whatever a model then needs and isn't among your loose files is pulled when it is asked for - the graph's shaders (pin names, the Look box), compound nodes, the textures of its materials;
  - any game file can be found and pulled (*Any file*).
  Pulled files are the game's exact bytes at their game path. A file already in your folder is never replaced.
- **How the game is read.** The game's archives are read with your Tsaheylu Extractor's own reader, loaded from the folder you point at (`sdf_reader.py`), and without that folder the game can't be read. The archive layout is read by `sdf_archive.py` (the reader Pandora Paint uses; MIT, derived from Tsaheylu Extractor's). Oodle is decoded by `pp_ooz`, a small open-source library (MIT; source in `native/pp_ooz`, a C function around the `oozextract` crate) - bundled for every system Blender runs on: `native/linux-x86_64`, `native/linux-aarch64`, `native/windows-x86_64`, `native/windows-arm64` and `native/macos-universal2` (Intel and Apple silicon in one file, macOS 11+), all built from the one source by `native/build_all.sh` (cargo-zigbuild; no SDKs). The tool loads the one for the system it is on. No `oo2core` DLL is ever loaded. On macOS, if the system refuses to load a library that came in a downloaded zip, clear the download mark once: `xattr -dr com.apple.quarantine <the add-on's folder>`.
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
