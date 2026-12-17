# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Keeps the viewport preview of animated V-Ray Proxies in step with the timeline.

    A frame is read by the 'vraytools' process, which is slower than a frame of playback, so the
    reads run on worker threads and only for the frames that matter:
      - scrubbing: a frame is read once the playhead has rested on it for _SCRUB_QUIET seconds
      - playback: the frame reached is queued at once, and shown when it lands even if late
      - every frame read is cached

    Meshes are only modified from timers, and not at all while a render or an export steps through
    the frames, or while a job has locked the interface. A proxy in Edit Mode, or one the viewport does not show, is brought up to date once
    that is over. See docs/proxy_animated_preview.md.
"""

import queue
import threading
import time
from collections import OrderedDict
from pathlib import PurePath

import bpy

from vray_blender import debug
from vray_blender.exporting.tools import isObjectVrayProxy
from vray_blender.lib import blender_utils
from vray_blender.vray_tools import vray_proxy
from vray_blender.vray_tools.vray_proxy import ProxyPreviewResult, applyProxyPreview, proxyPreviewFollowsTimeline, \
    proxyPreviewKey, readProxyPreview, snapshotProxyPreviewRequest


_SCRUB_QUIET     = 0.2      # Seconds the playhead has to rest on a frame before it is read
_PUMP_INTERVAL   = 0.03     # Seconds between checks for finished reads
_SUSPENDED_RETRY = 0.25     # Seconds between checks for the end of a render
_FAILED_RETRY    = 5.0      # Seconds before a file whose read failed is tried again
_NUM_WORKERS     = 2        # Each read is a process that loads the V-Ray core
_CACHE_BUDGET    = 256 * 1024 * 1024

_generation    = 0          # Bumped to drop the reads of a previous file
_rendering     = False

_meshNames     = {}         # mesh session_uid -> name, to find the mesh again
_meshObjects   = {}         # mesh session_uid -> names of the objects that use it
_blocked       = set()      # mesh session_uids that missed a frame in Edit Mode or while not shown
_dirty         = set()      # mesh session_uids whose animation settings have changed
_wanted        = {}         # mesh session_uid -> (key, request) of the frame it should show
_wantedBy      = {}         # key -> mesh session_uids that want it
_displayed     = {}         # mesh session_uid -> key of the frame it shows
_applied       = {}         # mesh session_uid -> (applied transform, the anchor positions it left)
_numFrames     = {}         # file path -> frame count reported by the tool
_fileEpochs    = {}         # file path -> bumped when the file is loaded anew
_failedAt      = {}         # file path -> when a read of it failed
_reportedFiles = set()      # file paths whose failure the user has been told about
_pending       = set()      # mesh session_uids waiting for the playhead to settle
_settleAt      = 0.0
_toApply       = set()      # mesh session_uids whose wanted frame is in the cache

_proxyIndex       = None    # mesh session_uid -> (mesh, its user count, the proxy objects that use it); None to rebuild
_proxyIndexMeshes = 0       # Meshes in the file when the index was built

_cache         = OrderedDict()  # key -> ProxyPreviewResult, least recently used first
_cacheBytes    = 0

# Shared with the workers, under _lock
_lock          = threading.Condition()
_queued        = {}         # mesh session_uid -> (stamp, key, request): the latest frame it waits for
_running       = set()      # (stamp, key) being read
_workerEpoch   = 0          # Bumped to stop the workers
_workers       = []
_results       = queue.Queue()  # (stamp, mesh session_uid, key, result)


def _isSuspended():
    if _rendering or bpy.app.is_job_running('RENDER'):
        return True

    # A job that locks the interface may be reading the meshes the timers would modify.
    if ((wm := bpy.context.window_manager) is not None) and wm.is_interface_locked:
        return True

    from vray_blender.engine.renderer_prod import VRayRendererProd
    return VRayRendererProd.isActive()


def _isPlaying():
    return any(w.screen.is_animation_playing for w in bpy.context.window_manager.windows if w.screen)


def _isEditable(mesh: bpy.types.Mesh, objects):
    """ None of the objects holds the mesh in Edit Mode or another mode that works on it. """
    return (not mesh.is_editmode) and all(obj.mode == 'OBJECT' for obj in objects)


def _stamp(filePath: str):
    """ What a read is valid for: the loaded .blend file, and the file's contents as last loaded. """
    return (_generation, _fileEpochs.get(filePath, 0))


class _Visibility:
    """ Which proxies the viewport shows, as of one depsgraph: the visible ones, and hidden ones drawn
        through a collection instance, Geometry Nodes or Chaos Scatter. Those often live in an
        excluded collection, or one the scene does not hold at all.
    """

    def __init__(self, scene: bpy.types.Scene, depsgraph: bpy.types.Depsgraph):
        self._scene = scene
        self._depsgraph = depsgraph
        self._collectionLinks = None

    def involves(self, objects):
        """ Whether the scene holds any of the objects, or draws them through something it holds. """
        return any((self._scene.objects.get(obj.name) == obj) or self._isEvaluated(obj) for obj in objects)

    def shows(self, objects):
        return any(self._shows(obj) for obj in objects)

    def _isEvaluated(self, obj: bpy.types.Object):
        return obj.evaluated_get(self._depsgraph).is_evaluated

    def _shows(self, obj: bpy.types.Object):
        if obj.visible_get():
            return True

        # Whatever draws a hidden object puts it in the depsgraph, but so does merely hiding it (H),
        # so what tells them apart is whether something besides its collections uses it.
        return self._isEvaluated(obj) and self._isUsedBeyondCollections(obj)

    def _isUsedBeyondCollections(self, obj: bpy.types.Object):
        # A Geometry Nodes Object Info, a particle system or a modifier adds a user to the object.
        if obj.users - int(obj.use_fake_user) > len(obj.users_collection):
            return True

        # A collection instance or a Collection Info adds one to the collection - this one or one
        # above it - on top of the collections and scenes it is linked into.
        parents, linkCounts = self._getCollectionLinks()
        stack = list(obj.users_collection)
        seen = set()

        while stack:
            coll = stack.pop()
            if (uid := coll.session_uid) in seen:
                continue

            seen.add(uid)
            if coll.users - int(coll.use_fake_user) > linkCounts.get(uid, 0):
                return True

            stack.extend(parents.get(uid, ()))

        return False

    def _getCollectionLinks(self):
        """ collection session_uid -> its parent collections, and -> how many places link it in """
        if self._collectionLinks is None:
            parents = {}
            linkCounts = {}

            for parent in bpy.data.collections:
                for child in parent.children:
                    parents.setdefault(child.session_uid, []).append(parent)
                    linkCounts[child.session_uid] = linkCounts.get(child.session_uid, 0) + 1

            for scene in bpy.data.scenes:
                for child in scene.collection.children:
                    linkCounts[child.session_uid] = linkCounts.get(child.session_uid, 0) + 1

            self._collectionLinks = (parents, linkCounts)

        return self._collectionLinks


def _findMesh(uid: int):
    if ((mesh := bpy.data.meshes.get(_meshNames.get(uid, ''))) is not None) and (mesh.session_uid == uid):
        return mesh

    for mesh in bpy.data.meshes:
        if mesh.session_uid == uid:
            _meshNames[uid] = mesh.name
            return mesh

    return None


def _objectsOf(uid: int):
    return [obj for name in _meshObjects.get(uid, ()) if (obj := bpy.data.objects.get(name)) is not None]


def _isProxyIndexCurrent():
    """ No proxy can have come or gone since the index was built. A new proxy brings a new mesh, or
        shares one already listed. Deleting a proxy object, or pointing it at another mesh, changes
        its mesh's user count. The listed objects are checked as well, since deleting one and adding
        another between two frames leaves the count as it was. Objects are not counted: len() walks
        them, which in a large file would be most of what a frame change costs.
    """
    if (_proxyIndex is None) or (len(bpy.data.meshes) != _proxyIndexMeshes):
        return False

    try:
        return all((mesh.users == users) and all(obj.data == mesh for obj in objects)
                   for mesh, users, objects in _proxyIndex.values())
    except ReferenceError:
        return False


def _proxyMeshes():
    """ The proxy meshes in the file, each once however many objects share it, with those objects.
        Not just the scene's: an instanced proxy may be in a collection the scene does not hold.

        Walking every object is slow in a large file, so the result is kept while
        _isProxyIndexCurrent(). It holds references rather than names: a lookup by name in
        bpy.data is a linear search too.
    """
    global _proxyIndex, _proxyIndexMeshes

    if not _isProxyIndexCurrent():
        meshes = {}
        for obj in bpy.data.objects:
            if (obj.type == 'MESH') and isObjectVrayProxy(obj):
                meshes.setdefault(obj.data.session_uid, (obj.data, []))[1].append(obj)

        _proxyIndex = {uid: (mesh, mesh.users, objects) for uid, (mesh, objects) in meshes.items()}
        _proxyIndexMeshes = len(bpy.data.meshes)

    return [(mesh, objects) for mesh, _, objects in _proxyIndex.values()]


def _invalidateProxyIndex():
    global _proxyIndex
    _proxyIndex = None


def _isStatic(numFrames: int):
    return 0 <= numFrames <= 1


def _hasFailedRecently(filePath: str):
    # A failure is nearly always the file's - missing, locked, being rewritten - rather than one
    # frame's, and retrying every frame of playback would only start failing processes.
    return ((failedAt := _failedAt.get(filePath)) is not None) and (time.perf_counter() - failedAt < _FAILED_RETRY)


def _setWanted(uid: int, key, request):
    if (old := _wanted.get(uid)) is not None:
        if (uids := _wantedBy.get(old[0])) is not None:
            uids.discard(uid)
            if not uids:
                del _wantedBy[old[0]]

    _wanted[uid] = (key, request)
    _wantedBy.setdefault(key, set()).add(uid)


def _block(uid: int):
    """ Leave the preview as it is until _onDepsgraphUpdatePost() finds it can be updated again. """
    _blocked.add(uid)
    _pending.discard(uid)
    _toApply.discard(uid)


def _cacheGet(key):
    if (result := _cache.get(key)) is not None:
        _cache.move_to_end(key)
    return result


def _cachePut(key, result: ProxyPreviewResult):
    global _cacheBytes

    if (old := _cache.pop(key, None)) is not None:
        _cacheBytes -= old.nbytes()

    if (size := result.nbytes()) > _CACHE_BUDGET:
        return

    _cache[key] = result
    _cacheBytes += size

    while _cacheBytes > _CACHE_BUDGET:
        _, evicted = _cache.popitem(last=False)
        _cacheBytes -= evicted.nbytes()


def _forgetFile(filePath: str):
    """ The file has been loaded anew and may have been rewritten - drop what is known of its frames,
        and the reads of them still running.
    """
    global _cacheBytes

    _fileEpochs[filePath] = _fileEpochs.get(filePath, 0) + 1
    _reportedFiles.discard(filePath)

    # The first item of a key is the request's sourceKey, whose first item is the file path.
    for key in [k for k in _cache if k[0][0] == filePath]:
        _cacheBytes -= _cache.pop(key).nbytes()

    _failedAt.pop(filePath, None)


def _sync(mesh: bpy.types.Mesh, objects, scene: bpy.types.Scene, visibility: _Visibility, playing: bool,
          force=False):
    """ Show the frame of the scene on the preview of a proxy mesh, or arrange for it to be shown.

        objects are the ones that use the mesh. force is for a change of the animation settings,
        which can turn a still proxy into one that follows the timeline and back.
    """
    geomMeshFile = mesh.vray.GeomMeshFile
    if (not geomMeshFile.file) or (mesh.library is not None):
        return

    if (not force) and (not proxyPreviewFollowsTimeline(geomMeshFile)):
        return

    filePath = bpy.path.abspath(geomMeshFile.file)
    if PurePath(filePath).suffix not in ('.vrmesh', '.abc'):
        return

    numFrames = _numFrames.get(filePath, geomMeshFile.preview_num_frames)
    if _isStatic(numFrames) or (not visibility.involves(objects)):
        return

    uid = mesh.session_uid
    _meshNames[uid] = mesh.name
    _meshObjects[uid] = [obj.name for obj in objects]

    if not (_isEditable(mesh, objects) and visibility.shows(objects)):
        _block(uid)
        return

    _blocked.discard(uid)

    request = snapshotProxyPreviewRequest(geomMeshFile, filePath, scene.frame_current, scene, perFrame=True)
    key = proxyPreviewKey(request, numFrames)
    _setWanted(uid, key, request)

    if _displayed.get(uid) == key:
        _pending.discard(uid)
        return

    if key in _cache:
        _pending.discard(uid)
        _scheduleApply(uid)
        return

    # Playback reads the frame it has reached right away. The scrub waits for the playhead to
    # settle, and so does the end of playback, whose last frame may not have been read.
    if playing:
        _submit(uid, key, request)

    _pending.add(uid)
    _armSettle()


def _syncAll(scene: bpy.types.Scene, depsgraph: bpy.types.Depsgraph, playing: bool, onlyUids: set = None,
             force=False):
    visibility = _Visibility(scene, depsgraph)
    for mesh, objects in _proxyMeshes():
        if (onlyUids is None) or (mesh.session_uid in onlyUids):
            _sync(mesh, objects, scene, visibility, playing, force)


def _armSettle():
    global _settleAt
    _settleAt = time.perf_counter() + _SCRUB_QUIET
    if not bpy.app.timers.is_registered(_flushPending):
        bpy.app.timers.register(_flushPending, first_interval=_SCRUB_QUIET)


def _flushPending():
    if (remaining := _settleAt - time.perf_counter()) > 0:
        return remaining

    if _isSuspended():
        return _SUSPENDED_RETRY

    for uid in list(_pending):
        _pending.discard(uid)

        if (wanted := _wanted.get(uid)) is None:
            continue

        key, request = wanted
        if (_displayed.get(uid) == key) or (_editableMesh(uid) is None):
            continue

        if key in _cache:
            _scheduleApply(uid)
        else:
            _submit(uid, key, request)

    return None


def _scheduleApply(uid: int):
    _toApply.add(uid)
    if not bpy.app.timers.is_registered(_applyCached):
        bpy.app.timers.register(_applyCached, first_interval=0.0)


def _applyCached():
    if _isSuspended():
        return _SUSPENDED_RETRY

    for uid in list(_toApply):
        _toApply.discard(uid)

        if (wanted := _wanted.get(uid)) is None:
            continue

        key, _ = wanted
        if _displayed.get(uid) == key:
            continue

        if (result := _cacheGet(key)) is None:
            # Evicted in the meantime - read it again.
            _pending.add(uid)
            _armSettle()
        elif (mesh := _editableMesh(uid)) is not None:
            _apply(uid, mesh, result, key)

    return None


def _editableMesh(uid: int):
    """ The mesh, unless Edit Mode has taken it since the frame changed - then it is blocked.
        Visibility is not checked again: showing a frame on a proxy hidden since does no harm.
    """
    if (mesh := _findMesh(uid)) is None:
        return None

    if not _isEditable(mesh, _objectsOf(uid)):
        _block(uid)
        return None

    return mesh


def _anchorPositions(mesh: bpy.types.Mesh):
    try:
        return tuple(tuple(mesh.vertices[i].co) for i in mesh.vray.GeomMeshFile.basis_vertex_indices)
    except IndexError:
        return None


def _apply(uid: int, mesh: bpy.types.Mesh, result: ProxyPreviewResult, key):
    """ Show a frame on the mesh.

        The user's transform is carried over from the previous frame instead of being read back
        from the anchor vertices each time: they are single precision, and the rounding adds up to
        a visible drift, which the export would pick up too. It is read again only once the anchors
        are not where the previous frame left them - an edit, a reload, an undo.
    """
    geomMeshFile = mesh.vray.GeomMeshFile

    appliedTransform = None
    if ((known := _applied.get(uid)) is not None) and (known[1] == _anchorPositions(mesh)):
        appliedTransform = known[0]

    try:
        appliedTransform = applyProxyPreview(geomMeshFile, result, perFrame=True, appliedTransform=appliedTransform)
    except Exception as ex:
        # Raising from a timer would unregister it, and the next frame may well work.
        debug.printError(f"V-Ray Proxy: could not update the preview of '{mesh.name}': {ex}")
        _applied.pop(uid, None)
        return

    _applied[uid] = (appliedTransform, _anchorPositions(mesh))
    _displayed[uid] = key


def _submit(uid: int, key, request):
    if _hasFailedRecently(request.filePath):
        return

    stamp = _stamp(request.filePath)

    with _lock:
        # Only the latest frame a mesh waits for is worth reading - an earlier one still in the
        # queue has already been passed.
        _queued.pop(uid, None)
        if (stamp, key) not in _running:
            _queued[uid] = (stamp, key, request)
            _lock.notify()

    _ensureWorkers()

    if not bpy.app.timers.is_registered(_pumpResults):
        bpy.app.timers.register(_pumpResults, first_interval=_PUMP_INTERVAL)


def _ensureWorkers():
    global _workers

    _workers = [w for w in _workers if w.is_alive()]
    while len(_workers) < _NUM_WORKERS:
        worker = threading.Thread(target=_workerLoop, args=(_workerEpoch,), name="VRayProxyPreview", daemon=True)
        worker.start()
        _workers.append(worker)


def _workerLoop(epoch: int):
    while True:
        with _lock:
            while (not _queued) and (epoch == _workerEpoch):
                _lock.wait()

            if epoch != _workerEpoch:
                return

            uid = next(iter(_queued))
            stamp, key, request = _queued.pop(uid)

            # Another mesh is already reading the same frame. Its result goes to every mesh that
            # wants it.
            if (stamp, key) in _running:
                continue

            _running.add((stamp, key))

        try:
            result = readProxyPreview(request)
        except Exception as ex:
            result = ProxyPreviewResult(request, err=str(ex))

        _results.put((stamp, uid, key, result))


def _pumpResults():
    if _isSuspended():
        return _SUSPENDED_RETRY

    while True:
        try:
            item = _results.get_nowait()
        except queue.Empty:
            break

        _onResult(*item)

    with _lock:
        busy = bool(_queued or _running)

    return _PUMP_INTERVAL if busy else None


def _onResult(stamp, uid: int, key, result: ProxyPreviewResult):
    with _lock:
        _running.discard((stamp, key))

    request = result.request

    if stamp != _stamp(request.filePath):
        if stamp[0] == _generation:
            # The file was loaded anew while this read ran, so it shows what the file used to hold.
            # Read it again for whoever still wants it.
            for meshUid in _wantedBy.get(key, ()):
                _pending.add(meshUid)
            _armSettle()
        return

    if result.err:
        _failedAt[request.filePath] = time.perf_counter()

        message = f"V-Ray Proxy: could not read the animated preview of {request.filePath}: {result.err}"
        if request.filePath in _reportedFiles:
            debug.printDebug(message)
        else:
            _reportedFiles.add(request.filePath)
            debug.report('WARNING', message)
        return

    numFrames = result.numFrames
    if numFrames >= 0:
        _numFrames[request.filePath] = numFrames

    # The key the request was made with does not know the frame count when it was the first read
    # of the file. This one does, and it is what every later request will be made with.
    resolvedKey = proxyPreviewKey(request, numFrames)
    static = _isStatic(numFrames)

    if not static:
        _cachePut(resolvedKey, result)

    meshUids = set(_wantedBy.get(key, ())) | set(_wantedBy.get(resolvedKey, ()))

    # Playback has moved on while this frame was read. Showing it still beats a proxy that stands
    # still until playback stops.
    if _isPlaying() and ((wanted := _wanted.get(uid)) is not None) and (wanted[1].sourceKey == request.sourceKey):
        meshUids.add(uid)

    for meshUid in meshUids:
        if (mesh := _editableMesh(meshUid)) is None:
            continue

        if static:
            # The mesh already shows the only frame there is. Remembering that leaves this proxy
            # alone from now on, in this session and the next.
            geomMeshFile = mesh.vray.GeomMeshFile
            if geomMeshFile.preview_num_frames != numFrames:
                geomMeshFile['preview_num_frames'] = numFrames
            _displayed[meshUid] = resolvedKey
        else:
            _apply(meshUid, mesh, result, resolvedKey)


def onPreviewLoaded(geomMeshFile, result: ProxyPreviewResult, appliedTransform):
    """ vray_proxy.previewLoadedHandlers: a preview was loaded outside of this module - a new file,
        another preview type, a reload.
    """
    request = result.request
    _forgetFile(request.filePath)

    # Every proxy the add-on creates loads a preview.
    _invalidateProxyIndex()

    if result.numFrames >= 0:
        _numFrames[request.filePath] = result.numFrames

    mesh = geomMeshFile.id_data
    uid = mesh.session_uid
    _meshNames[uid] = mesh.name
    _applied[uid] = (appliedTransform, _anchorPositions(mesh))
    _blocked.discard(uid)
    _pending.discard(uid)
    _toApply.discard(uid)

    with _lock:
        _queued.pop(uid, None)

    # The load may have filled the Object Hierarchy and written back the face count. The next
    # frame change makes its request with those, so key what is shown now the same way.
    current = snapshotProxyPreviewRequest(geomMeshFile, request.filePath, perFrame=True, anim=request.anim)
    key = proxyPreviewKey(current, result.numFrames)
    _setWanted(uid, key, current)
    _displayed[uid] = key


def markDirty(geomMeshFile):
    """ The animation settings of a proxy have changed - show the frame they now select. Deferred,
        so that the proxies the Scene Lister edits together take one pass over the file.
    """
    _dirty.add(geomMeshFile.id_data.session_uid)
    if not bpy.app.timers.is_registered(_syncDirty):
        bpy.app.timers.register(_syncDirty, first_interval=0.0)


def _syncDirty():
    if _isSuspended():
        return _SUSPENDED_RETRY

    if (scene := bpy.context.scene) is not None:
        _syncAll(scene, bpy.context.evaluated_depsgraph_get(), playing=False, onlyUids=_dirty, force=True)

    _dirty.clear()
    return None


def _reset():
    global _generation, _cacheBytes

    _generation += 1

    with _lock:
        _queued.clear()

    for state in (_meshNames, _meshObjects, _blocked, _dirty, _wanted, _wantedBy, _displayed, _applied,
                  _numFrames, _fileEpochs, _failedAt, _reportedFiles, _pending, _toApply, _cache):
        state.clear()

    _cacheBytes = 0
    _invalidateProxyIndex()


@bpy.app.handlers.persistent
def _onFrameChangePost(_scene, _=None):
    if not _isSuspended():
        bpy.app.timers.register(_syncCurrentFrame, first_interval=0.0)


def _syncCurrentFrame():
    if (scene := bpy.context.scene) is not None:
        _syncAll(scene, bpy.context.evaluated_depsgraph_get(), _isPlaying())


@bpy.app.handlers.persistent
def _onDepsgraphUpdatePost(scene, depsgraph=None):
    """ Catch up the proxies that missed a frame - Edit Mode is over, a hidden proxy is shown.

        Leaving Edit Mode sends an update for the mesh, but showing an object sends one for the
        scene alone, so it is the blocked meshes that are checked rather than the update list.
    """
    if (not _blocked) or (depsgraph is None) or _isSuspended():
        return

    playing = _isPlaying()
    visibility = _Visibility(scene, depsgraph)

    for uid in list(_blocked):
        if (mesh := _findMesh(uid)) is None:
            _blocked.discard(uid)
            continue

        objects = _objectsOf(uid)
        if _isEditable(mesh, objects) and visibility.shows(objects):
            # Blocked again if it still has to be.
            _blocked.discard(uid)
            _sync(mesh, objects, scene, visibility, playing)


@bpy.app.handlers.persistent
def _onRenderInit(_scene, _=None):
    global _rendering
    _rendering = True


@bpy.app.handlers.persistent
def _onRenderEnd(_scene, _=None):
    global _rendering
    _rendering = False


@bpy.app.handlers.persistent
def _onUndoRedo(_scene, _=None):
    # Undo brings back the preview of whichever frame was shown at the time. It can also bring
    # proxies back or take them away, and the index's references must not outlive it.
    _displayed.clear()
    _invalidateProxyIndex()
    if not bpy.app.timers.is_registered(_resyncAfterUndo):
        bpy.app.timers.register(_resyncAfterUndo, first_interval=0.0)


def _resyncAfterUndo():
    if _isSuspended():
        return _SUSPENDED_RETRY

    # evaluated_depsgraph_get() is not safe from undo_post itself (VBLD-2803), hence the timer.
    if (scene := bpy.context.scene) is not None:
        _syncAll(scene, bpy.context.evaluated_depsgraph_get(), playing=False)

    return None


@bpy.app.handlers.persistent
def _onLoadPost(_scene, _=None):
    _reset()


_HANDLERS = (
    (bpy.app.handlers.frame_change_post,     _onFrameChangePost),
    (bpy.app.handlers.depsgraph_update_post, _onDepsgraphUpdatePost),
    (bpy.app.handlers.render_init,           _onRenderInit),
    (bpy.app.handlers.render_complete,       _onRenderEnd),
    (bpy.app.handlers.render_cancel,         _onRenderEnd),
    (bpy.app.handlers.undo_post,             _onUndoRedo),
    (bpy.app.handlers.redo_post,             _onUndoRedo),
    (bpy.app.handlers.load_post,             _onLoadPost),
)


def register():
    for handlers, handler in _HANDLERS:
        blender_utils.addEvent(handlers, handler)

    blender_utils.addEvent(vray_proxy.previewLoadedHandlers, onPreviewLoaded)


def unregister():
    global _rendering, _workerEpoch, _workers

    blender_utils.delEvent(vray_proxy.previewLoadedHandlers, onPreviewLoaded)

    for handlers, handler in _HANDLERS:
        blender_utils.delEvent(handlers, handler)

    for timer in (_syncCurrentFrame, _flushPending, _applyCached, _pumpResults, _resyncAfterUndo, _syncDirty):
        if bpy.app.timers.is_registered(timer):
            bpy.app.timers.unregister(timer)

    _reset()
    _rendering = False

    # A worker in the middle of a read finishes it and then stops.
    with _lock:
        _workerEpoch += 1
        _lock.notify_all()

    _workers = []
