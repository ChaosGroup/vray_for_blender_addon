## Animated V-Ray Proxy preview

The viewport preview of a V-Ray Proxy (`.vrmesh`, `.abc`) follows the timeline. The code is in `utils/proxy_anim_preview.py` (scheduling) and `vray_tools/vray_proxy.py` (reading and applying a frame).

### Reading a frame

The preview is read by `vraytools.exe`, which is passed `-animType`, `-animSpeed`, `-animOffset` and `-fps`. AppSDK's standalone proxy read always evaluates the animation at time 0, so the scene frame is folded into the offset - `anim_offset + frame * anim_speed`, as V-Ray for Cinema 4D does. `proxyPreviewAnimParams()` mirrors `GeomMeshFile::getFrameIndex()`, so the viewport shows the frame V-Ray renders. The dump reports the file's frame count (the `'a'` channel), and `resolveProxyFrame()` ports `VUtils::calcFrameIndex()` so that scene frames which a loop or a clamp map onto the same file frame share one cache entry.

Not handled in the preview: `use_alembic_offset` (it replaces `anim_offset` in AppSDK rather than adding to it) and `anim_start`/`anim_length`, which only apply to file name patterns.

### Scheduling

A read costs a process start (about 50 ms for a small file), so reads run on two worker threads:

* **Scrubbing** - a frame is read once the playhead has rested on it for 0.2 s. The frames a fast drag passes through are never read.
* **Playback** - the frame reached is queued at once, and a result is shown when it lands, even if playback has moved on.
* **Cache** - every frame read is kept, up to 256 MB, so a frame that comes up again costs only the mesh update.

A proxy whose settings do not follow the timeline (Still, speed 0, override Frame) or whose file has a single frame is never read. The frame count is stored in `GeomMeshFile.preview_num_frames`, so this is known again after a reload.

### Rules worth knowing before changing it

* The frame change handler only registers a timer, since Blender also calls it from the render thread. Meshes are only modified from timers, on the main thread, and not at all while a render or an export steps through the frames, or while a job has locked the interface.
* A proxy in Edit Mode, or one the viewport does not show, is skipped and brought up to date from `depsgraph_update_post` once that is over. A hidden proxy counts as shown when something draws it - a collection instance, Geometry Nodes, Chaos Scatter - which is told by depsgraph membership plus the user counts of the object and its collections (`_Visibility`).
* The user's transform on the preview is carried from frame to frame rather than read back from the four anchor vertices each time. They are single precision, and reading through them on every frame makes the proxy drift.
* The list of proxy meshes is kept between frames instead of walking every object on each frame change (`_proxyMeshes()`). It is rebuilt once the mesh count changes, the user count of a listed mesh does, or a listed object is gone or uses another mesh, and after undo, load and any preview load. Objects are not counted: `len(bpy.data.objects)` walks the list, which in a large file would be most of what a frame change costs. A proxy made by flipping `assetType` on an object whose mesh no proxy uses, or one appended while an orphan purge cancels out the mesh count, follows the timeline from the next rebuild.
* Loading a preview outside the scheduler (a new file, another preview type, a reload) goes through `vray_proxy.previewLoadedHandlers`, which drops what is known of that file's frames.
