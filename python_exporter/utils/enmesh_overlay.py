# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Viewport overlays of the selected V-Ray Enmesh.

    The tiling grid draws on the surface where the tiles meet, and on the meshes the surface instances.

    The crop region tints the parts of the reference objects inside the crop box, which make up the tile.
"""

import functools
import struct
from typing import NamedTuple

import bpy
import gpu
import mathutils
import numpy as np
from gpu_extras.batch import batch_for_shader

from vray_blender import features, plugins
from vray_blender.exporting.tools import isEnmeshSurfaceObject, isObjectClipper, isObjectVRayEnmesh, \
                                         isRedundantGeometryInstance
from vray_blender.plugins.geometry.GeomEnmesh import getEnmeshPropGroup, getEvaluatedGeometry, getTiledReferences, \
                                                     getTileRepeats, getTileWorldSize, getUVLayer, getUVUnitLengths, \
                                                     readSurfaceMesh
from vray_blender.lib.engine_utils import VRAY_RENDER_ENGINE
from vray_blender.ui import gpu_overlay


def _displayedColor(rgb, alpha: float):
    """ What to give the shaders here for 'rgb' to be displayed as it is. They write their colors to
        the sRGB overlay buffer unconverted, so they are given them linearized, as the builtin shaders
        of gpu_overlay linearize theirs.
    """
    return (*(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb), alpha)


# The tile borders
_GRID_COLOR = _displayedColor((0.25, 0.85, 1.0), 0.8)

# In pixels, at a UI scale of 1
_GRID_LINE_WIDTH = 1.5

# The tile inside the crop box. The rest of the references is not drawn.
_CROP_COLOR = _displayedColor((1.0, 0.8, 0.35), 0.35)

# Created on the first draw, as the GPU functions raise in background mode
_gridShader = None
_cropShader = None
_cropParamsBuffer = None

# (source object session_uid, UV map name, GPUBatch of its evaluated faces with those UVs or None,
# whether the source geometry changed since), of the enmesh drawn last
_gridCache = None

# The _InstanceGrid of the enmesh drawn last
_instanceGrid = None

# The most instances the tiling grid is drawn on, those nearest to the view. Each takes about a
# microsecond to draw, so the grid would slow the viewport down on a large instancer.
_MAX_GRID_INSTANCES = 10_000

# {reference object session_uid: GPUBatch of its evaluated faces in object space, or None}, of the
# enmesh drawn last
_refBatches = {}

_drawHandler = None


def invalidateCache(objectUpdates):
    """ Drop the batches of the objects whose geometry changed, and the instances of the objects that
        changed. 'objectUpdates' holds (original object, whether its geometry was updated) for each
        object of a depsgraph update.
    """
    global _gridCache

    if (not _refBatches) and (_gridCache is None) and (_instanceGrid is None):
        return

    for obj, isGeometryUpdated in objectUpdates:
        uid = obj.session_uid
        if isGeometryUpdated:
            _refBatches.pop(uid, None)
            if (_gridCache is not None) and (_gridCache[0] == uid):
                # Kept for playback, see _getGridBatch()
                _gridCache = (*_gridCache[:3], True)

        # On any update: the instances move with the source and with the objects they are of, and
        # hiding one of those, or adding one to an instanced collection, updates no geometry.
        if (_instanceGrid is not None) and ((uid == _instanceGrid.key[0]) or (uid in _instanceGrid.instanced)):
            _instanceGrid.moved = True
            _instanceGrid.reshaped |= isGeometryUpdated


def clearCache():
    """ Undo and file loads replace the geometry without the updates invalidateCache() sees. """
    global _gridCache, _instanceGrid
    _gridCache = None
    _instanceGrid = None
    _refBatches.clear()


def _getGridShader():
    """ A shader drawing lines on a surface where its tile coordinates, UV * tiling.xy + tiling.zw,
        are whole numbers. The lines fade out where they get too close to tell apart.
    """
    global _gridShader

    if _gridShader is None:
        info = gpu.types.GPUShaderCreateInfo()
        info.push_constant('MAT4', "objectToClip")
        info.push_constant('VEC4', "tiling")
        info.push_constant('VEC4', "color")
        info.push_constant('FLOAT', "lineWidth")
        info.vertex_in(0, 'VEC3', "pos")
        info.vertex_in(1, 'VEC2', "uv")

        interface = gpu.types.GPUStageInterfaceInfo("vray_enmesh_grid_interface")
        interface.smooth('VEC2', "tileCoord")
        info.vertex_out(interface)
        info.fragment_out(0, 'VEC4', "fragColor")

        info.vertex_source(
            "void main()"
            "{"
            "    tileCoord = uv * tiling.xy + tiling.zw;"
            "    gl_Position = objectToClip * vec4(pos, 1.0);"
            "}")
        info.fragment_source(
            "void main()"
            "{"
            # The tile borders crossed per pixel, and the distance to the nearest border in pixels
            "    vec2 dx = dFdx(tileCoord);"
            "    vec2 dy = dFdy(tileCoord);"
            "    vec2 density = sqrt(dx * dx + dy * dy);"
            "    vec2 dist = abs(fract(tileCoord + 0.5) - 0.5) / max(density, vec2(1e-8));"
            # Antialiased, and gone by the time the borders are 4 pixels apart
            "    vec2 line = clamp(0.5 * lineWidth + 0.5 - dist, 0.0, 1.0) * (1.0 - smoothstep(0.1, 0.25, density));"
            "    float coverage = max(line.x, line.y);"
            "    if (coverage <= 0.0) {"
            "        discard;"
            "    }"
            "    fragColor = vec4(color.rgb, color.a * coverage);"
            "}")

        _gridShader = gpu.shader.create_from_info(info)

    return _gridShader


def _getCropShader():
    """ A shader coloring the fragments inside the crop box and discarding the others. The crop box
        is given as the transform to the unit box, see _getWorldToUnitBox().
    """
    global _cropShader, _cropParamsBuffer

    if _cropShader is None:
        info = gpu.types.GPUShaderCreateInfo()
        # Two matrices fill the 128 bytes of push constants there are, so the color goes in a buffer.
        info.push_constant('MAT4', "objectToClip")
        info.push_constant('MAT4', "objectToBox")
        info.typedef_source("struct CropParams { vec4 color; };")
        info.uniform_buf(0, "CropParams", "cropParams")
        info.vertex_in(0, 'VEC3', "pos")

        interface = gpu.types.GPUStageInterfaceInfo("vray_enmesh_crop_interface")
        interface.smooth('VEC3', "boxPos")
        info.vertex_out(interface)
        info.fragment_out(0, 'VEC4', "fragColor")

        info.vertex_source(
            "void main()"
            "{"
            "    boxPos = (objectToBox * vec4(pos, 1.0)).xyz;"
            "    gl_Position = objectToClip * vec4(pos, 1.0);"
            "}")
        info.fragment_source(
            "void main()"
            "{"
            "    if (any(greaterThan(abs(boxPos), vec3(1.0)))) {"
            "        discard;"
            "    }"
            "    fragColor = cropParams.color;"
            "}")

        _cropShader = gpu.shader.create_from_info(info)
        _cropParamsBuffer = gpu.types.GPUUniformBuf(struct.pack("4f", *_CROP_COLOR))

    return _cropShader


def readUVTriangles(mesh: bpy.types.Mesh, uvName: str):
    """ The triangles of 'mesh' as the indices of their face corners, the vertex of each corner, the
        vertex positions and the UVs of the corners, in the UV map an enmesh tiles along. None if there
        is no such map or no faces.
    """
    if (uvLayer := getUVLayer(mesh, uvName)) is None:
        return None

    mesh.calc_loop_triangles()
    if (triCount := len(mesh.loop_triangles)) == 0:
        return None

    triLoops = np.empty((triCount, 3), dtype=np.int32)
    mesh.loop_triangles.foreach_get('loops', triLoops.ravel())
    # The attributes rather than mesh.loops and mesh.vertices, which foreach_get() reads slower
    cornerVerts = np.empty(len(mesh.loops), dtype=np.int32)
    mesh.attributes['.corner_vert'].data.foreach_get('value', cornerVerts)
    coords = np.empty((len(mesh.vertices), 3), dtype=np.float32)
    mesh.attributes['position'].data.foreach_get('vector', coords.ravel())
    uvs = np.empty((len(mesh.loops), 2), dtype=np.float32)
    uvLayer.uv.foreach_get('vector', uvs.ravel())

    return triLoops, cornerVerts, coords, uvs


def _buildGridBatch(mesh: bpy.types.Mesh, uvName: str):
    """ A TRIS batch of the faces of 'mesh' with the UVs an enmesh tiles along, for the grid shader.
        None if there are no such UVs or no faces.
    """
    if (triangles := readUVTriangles(mesh, uvName)) is None:
        return None

    triLoops, cornerVerts, coords, uvs = triangles
    # A vertex for each face corner, as that is what the UVs are given for
    return batch_for_shader(_getGridShader(), 'TRIS', {'pos': coords[cornerVerts], 'uv': uvs}, indices=triLoops)


def _getGridBatch(context: bpy.types.Context, sourceObj: bpy.types.Object, uvName: str):
    global _gridCache

    key = (sourceObj.session_uid, uvName)
    if (_gridCache is not None) and (_gridCache[:2] == key):
        batch, changed = _gridCache[2:]
        # Reading a dense surface takes long (about 0.4 s per million faces), so a deforming one
        # would stall playback if read on every frame. Its grid catches up once playback stops.
        if (not changed) or context.screen.is_animation_playing:
            return batch

    evalObj = sourceObj.evaluated_get(context.evaluated_depsgraph_get())
    batch = readSurfaceMesh(evalObj, lambda mesh: _buildGridBatch(mesh, uvName))
    _gridCache = (*key, batch, False)
    return batch


def _mayInstance(obj: bpy.types.Object, depsgraph: bpy.types.Depsgraph):
    """ False for an object that instances nothing, see ExporterContext._isInstancerCandidate(). The
        instances can only be found by walking those of the whole scene, so a geometry nodes object is
        first asked whether its evaluated geometry has any.
    """
    if obj.is_instancer or bool(obj.particle_systems):
        return True

    if not any(m.type == 'NODES' for m in obj.modifiers):
        return False

    # The geometry set owns its instances, so it has to outlive the check. Without one, the object
    # has no instances in the depsgraph.
    geometry = getEvaluatedGeometry(obj.evaluated_get(depsgraph))
    return (geometry is not None) and (geometry.instances_pointcloud() is not None)


def _showsOwnMesh(obj: bpy.types.Object):
    """ False for an instancer set not to show its own mesh, which is then not tiled over, see
        GeometryExporter.isInstancerVisibilityDisabled().
    """
    if obj.is_instancer or any(m.type == 'PARTICLE_SYSTEM' for m in obj.modifiers):
        return obj.show_instancer_for_viewport
    return True


class _InstancedMesh(NamedTuple):
    """ What _readInstancedMeshes() reads of a mesh the surface instances. """
    # read() of the mesh
    result: object
    # Its UV unit lengths at its first instance, which its tiles are sized for, see
    # enmesh_export._exportEnmeshTiling(). None without UVs to measure.
    lengths: tuple
    # The 3x3 transform of that instance, all of it that the lengths depend on
    linear: tuple
    # The transforms of all of its instances
    transforms: list


# Marks a mesh that an earlier _readInstancedMeshes() did not read
_UNREAD = object()


def _readInstancedMesh(obj: bpy.types.Object, matrix: mathutils.Matrix, uvName: str, read, previous):
    """ The _InstancedMesh of the mesh of instance object 'obj' at its first instance, placed by 'matrix',
        with no transforms yet. None if read() returns None, or for a V-Ray Proxy, see readSurfaceMesh().
        'previous' is what an earlier read gave of the same, unchanged mesh, or _UNREAD.
    """
    linear = tuple(tuple(row) for row in matrix.to_3x3())

    if previous is _UNREAD:
        def readNew(mesh: bpy.types.Mesh):
            if (result := read(mesh)) is None:
                return None
            return _InstancedMesh(result, getUVUnitLengths(mesh, matrix, uvName), linear, [])

        return readSurfaceMesh(obj, readNew)

    if previous is None:
        return None

    if previous.linear == linear:
        return previous._replace(transforms=[])

    # Turned or scaled since, so measured again
    lengths = readSurfaceMesh(obj, lambda mesh: getUVUnitLengths(mesh, matrix, uvName))
    return previous._replace(lengths=lengths, linear=linear, transforms=[])


def _readInstancedMeshes(depsgraph: bpy.types.Depsgraph, sourceObj: bpy.types.Object, uvName: str, read,
                         previous: dict = None):
    """ read(mesh) of each mesh 'sourceObj' instances which an enmesh tiles over, picked as by
        InstancerExporter._walkAndExportInstances() for _addEnmeshInstance(). Returns {mesh session_uid:
        its _InstancedMesh, or None for one read() returns None for}, and the session_uids of all objects
        'sourceObj' instances.

        'previous' is such a dict from an earlier walk, whose meshes have not changed since. What it holds
        is taken rather than reading the meshes again.
    """
    previous = previous or {}
    meshes = {}
    instanced = set()
    # {(object session_uid, mesh session_uid): whether it is tiled over}. That depends on the object
    # alone, and asking takes several times as long as the rest of the walk, so it is asked once for all
    # of its instances.
    tiledObjects = {}

    for inst in depsgraph.object_instances:
        if (not inst.is_instance) or (inst.parent is None) or (inst.parent.original != sourceObj):
            continue

        obj = inst.object
        objUid = obj.original.session_uid
        instanced.add(objUid)

        meshUid = obj.data.session_uid if (obj.data is not None) else None
        key = (objUid, meshUid)
        if (isTiled := tiledObjects.get(key)) is None:
            # Hidden with the monitor icon, see tools.isInstanceSourceVisible()
            isTiled = tiledObjects[key] = not (obj.hide_viewport or isObjectClipper(obj)) \
                                          and isEnmeshSurfaceObject(obj)

        if (not isTiled) or isRedundantGeometryInstance(inst):
            continue

        if meshUid not in meshes:
            # The instance is only valid while iterated, so the mesh is read now
            meshes[meshUid] = _readInstancedMesh(obj, inst.matrix_world, uvName, read,
                                                 previous.get(meshUid, _UNREAD))
        if (instancedMesh := meshes[meshUid]) is not None:
            instancedMesh.transforms.append(inst.matrix_world.copy())

    return meshes, instanced


class _InstanceGrid:
    """ The grid batches of the meshes the surface of the enmesh drawn last instances, see
        _getInstanceGrid().
    """

    def __init__(self, key: tuple, meshes: dict, instanced: set):
        # (source object session_uid, UV map name)
        self.key = key
        # From _readInstancedMeshes()
        self.meshes = meshes
        self.instanced = instanced
        # The meshes with a batch, and the number of their instances
        self.tiled = [m for m in meshes.values() if m is not None]
        self.instanceCount = sum(len(m.transforms) for m in self.tiled)
        # The locations of those instances, mesh by mesh, and the index of the first instance of each
        # mesh among them. Made when first needed, see _getNearestInstances().
        self.positions = None
        self.offsets = None
        # Whether the instances may have moved, appeared or gone since, and whether the meshes may have
        # changed too
        self.moved = False
        self.reshaped = False


def _getNearestInstances(context: bpy.types.Context, grid: _InstanceGrid):
    """ The _InstancedMesh of each mesh of 'grid' with a batch, with the transforms of no more than
        _MAX_GRID_INSTANCES of the instances, those nearest to the point the view turns about.
    """
    if grid.instanceCount <= _MAX_GRID_INSTANCES:
        return grid.tiled

    if grid.positions is None:
        grid.positions = np.array([t.translation for m in grid.tiled for t in m.transforms], dtype=np.float32)
        grid.offsets = np.cumsum([0] + [len(m.transforms) for m in grid.tiled])

    viewCenter = np.array(context.region_data.view_location, dtype=np.float32)
    distances = np.square(grid.positions - viewCenter).sum(axis=1)
    nearest = np.sort(np.argpartition(distances, _MAX_GRID_INSTANCES)[:_MAX_GRID_INSTANCES])

    # The instances of each mesh are consecutive, so its nearest ones are a run of 'nearest'
    bounds = np.searchsorted(nearest, grid.offsets)
    meshes = []
    for mesh, offset, start, end in zip(grid.tiled, grid.offsets, bounds[:-1], bounds[1:]):
        if start < end:
            transforms = [mesh.transforms[i] for i in (nearest[start:end] - offset).tolist()]
            meshes.append(mesh._replace(transforms=transforms))
    return meshes


def _getInstanceGrid(context: bpy.types.Context, sourceObj: bpy.types.Object, uvName: str):
    """ _readInstancedMeshes() of the grid batches, cached, for the instances nearest to the view, see
        _getNearestInstances().
    """
    global _instanceGrid

    key = (sourceObj.session_uid, uvName)
    previous = None

    if (_instanceGrid is not None) and (_instanceGrid.key == key):
        # As in _getGridBatch(), as walking the instances takes long too
        if (not _instanceGrid.moved) or context.screen.is_animation_playing:
            return _getNearestInstances(context, _instanceGrid)
        # The batches are kept when only the instances changed, as when the surface moves
        if not _instanceGrid.reshaped:
            previous = _instanceGrid.meshes

    meshes, instanced = _readInstancedMeshes(context.evaluated_depsgraph_get(), sourceObj, uvName,
                                             functools.partial(_buildGridBatch, uvName=uvName), previous)
    _instanceGrid = _InstanceGrid(key, meshes, instanced)
    return _getNearestInstances(context, _instanceGrid)


def _getTiledMeshes(context: bpy.types.Context, space: bpy.types.SpaceView3D, enmeshObj: bpy.types.Object,
                    readOwn, readInstanced):
    """ The meshes the tiling grid of 'enmeshObj' is drawn on in 'space', as (result, transforms to draw
        it at, repeats) for: readOwn(sourceObj, uvName) of the own mesh of its surface, unless that is
        None, and each _InstancedMesh readInstanced(sourceObj, uvName) gives of the meshes the surface
        instances, see _readInstancedMeshes().
    """
    propGroup = getEnmeshPropGroup(enmeshObj)
    sourceObj = propGroup.source_object.boundPropObj

    if (sourceObj is None) or not sourceObj.visible_get(viewport=space):
        return []

    uvName = propGroup.map_channel_name
    tiledMeshes = []

    if _showsOwnMesh(sourceObj) and (own := readOwn(sourceObj, uvName)) is not None:
        # The UV lengths the repeats are worked out from are cached in the bare-name plugin module
        repeats = plugins.PLUGIN_MODULES['GeomEnmesh'].getExportedTileRepeats(context, enmeshObj, propGroup)
        tiledMeshes.append((own, (sourceObj.matrix_world,), repeats))

    if _mayInstance(sourceObj, context.evaluated_depsgraph_get()):
        # Each instanced mesh is tiled once for all of its instances, see enmesh_export._exportEnmeshTiling()
        tileSize = getTileWorldSize(enmeshObj, propGroup)
        for instancedMesh in readInstanced(sourceObj, uvName):
            lengths = instancedMesh.lengths
            useLengths = (tileSize is not None) and (lengths is not None)
            repeats = getTileRepeats(lengths, tileSize) if useLengths else (propGroup.rep_u, propGroup.rep_v)
            tiledMeshes.append((instancedMesh.result, instancedMesh.transforms, repeats))

    return tiledMeshes


def readTiledMeshes(context: bpy.types.Context, space: bpy.types.SpaceView3D, enmeshObj: bpy.types.Object, read,
                    instancedMeshes: dict = None):
    """ For picking what the tiling grid of 'enmeshObj' shows in 'space': read(mesh, uvName) of the meshes
        it is drawn on, read now rather than taken from the grid's cache, with their transforms and
        repeats, see _getTiledMeshes(). What is read of the meshes the surface instances is kept in
        'instancedMeshes' when given, by a caller that knows the instances stay as they are, as walking
        them takes long.
    """
    depsgraph = context.evaluated_depsgraph_get()

    def readOwn(sourceObj: bpy.types.Object, uvName: str):
        return readSurfaceMesh(sourceObj.evaluated_get(depsgraph), functools.partial(read, uvName=uvName))

    def readInstanced(sourceObj: bpy.types.Object, uvName: str):
        key = (sourceObj.session_uid, uvName)
        if (instancedMeshes is not None) and (key in instancedMeshes):
            return instancedMeshes[key]

        meshes = _readInstancedMeshes(depsgraph, sourceObj, uvName, functools.partial(read, uvName=uvName))[0]
        tiled = [m for m in meshes.values() if m is not None]
        if instancedMeshes is not None:
            instancedMeshes[key] = tiled
        return tiled

    return _getTiledMeshes(context, space, enmeshObj, readOwn, readInstanced)


def _getWorldToUnitBox(enmeshObj: bpy.types.Object):
    """ The transform from world space to the crop box of 'enmeshObj' scaled to the unit box, inside
        which all coordinates are within [-1, 1].

        V-Ray turns the references counterclockwise by the rotation about the Z axis of the box before
        cropping them, see VRayEnmesh::prepareRefMesh(), in gizmo space - the gizmo transform without
        its scale, which sizes the box instead, see enmesh_export._exportEnmeshGeom().
    """
    propGroup = getEnmeshPropGroup(enmeshObj)
    location, rotation, scale = enmeshObj.matrix_world.decompose()
    gizmoToWorld = mathutils.Matrix.Translation(location) @ rotation.to_matrix().to_4x4()
    sizes = (propGroup.cropbox_x, propGroup.cropbox_y, propGroup.cropbox_z)
    halfSizes = [max(s * abs(k) / 2.0, 1e-6) for s, k in zip(sizes, scale)]
    return mathutils.Matrix.Diagonal((*(1.0 / h for h in halfSizes), 1.0)) \
        @ mathutils.Matrix.Rotation(propGroup.rotation, 4, 'Z') @ gizmoToWorld.inverted_safe()


def _isEnmeshSelected(context: bpy.types.Context, obj: bpy.types.Object):
    if (context.engine != VRAY_RENDER_ENGINE) or (obj is None) or (obj.type != 'MESH') or not isObjectVRayEnmesh(obj):
        return False

    # Like the crop box gizmos of EnmeshBBoxGizmoGroup, while the enmesh is selected and visible. Not
    # in edit mode, where the box mesh being edited need not match the crop box.
    return (obj.mode == 'OBJECT') and obj.select_get() and obj.visible_in_viewport_get(context.space_data)


def _drawTilingGrid(context: bpy.types.Context, enmeshObj: bpy.types.Object, worldToClip: mathutils.Matrix):
    gridMeshes = _getTiledMeshes(context, context.space_data, enmeshObj, functools.partial(_getGridBatch, context),
                                 functools.partial(_getInstanceGrid, context))
    if not gridMeshes:
        return

    propGroup = getEnmeshPropGroup(enmeshObj)
    shader = _getGridShader()
    shader.bind()
    shader.uniform_float("color", _GRID_COLOR)
    shader.uniform_float("lineWidth", _GRID_LINE_WIDTH * context.preferences.system.pixel_size)

    for batch, transforms, (repU, repV) in gridMeshes:
        # V-Ray's tile coordinates are UV * repeats + offset, with the UV negated to flip it, see
        # VRayEnmeshLayerBase::intersectTriangle() and VRayEnmeshLayerStd::getTriUVs().
        shader.uniform_float("tiling", (-repU if propGroup.flip_u else repU, -repV if propGroup.flip_v else repV,
                                        propGroup.offset_u, propGroup.offset_v))
        for transform in transforms:
            shader.uniform_float("objectToClip", worldToClip @ transform)
            batch.draw(shader)


def _drawCropRegion(context: bpy.types.Context, enmeshObj: bpy.types.Object, worldToClip: mathutils.Matrix):
    tiledRefs = getTiledReferences(getEnmeshPropGroup(enmeshObj))

    # Let go of the meshes of references deleted, removed from the enmesh or of another enmesh. Not of
    # the hidden ones, which another viewport may still show.
    for uid in _refBatches.keys() - {o.session_uid for o in tiledRefs}:
        del _refBatches[uid]

    references = [o for o in tiledRefs if o.visible_get(viewport=context.space_data)]

    if missing := [o for o in references if o.session_uid not in _refBatches]:
        depsgraph = context.evaluated_depsgraph_get()
        for refObj in missing:
            _refBatches[refObj.session_uid] = gpu_overlay.buildTintBatch(refObj, depsgraph)

    if not (batches := [(o, b) for o in references if (b := _refBatches.get(o.session_uid)) is not None]):
        return

    shader = _getCropShader()
    worldToBox = _getWorldToUnitBox(enmeshObj)

    shader.bind()
    shader.uniform_block("cropParams", _cropParamsBuffer)
    for refObj, batch in batches:
        shader.uniform_float("objectToClip", worldToClip @ refObj.matrix_world)
        shader.uniform_float("objectToBox", worldToBox @ refObj.matrix_world)
        batch.draw(shader)


def _drawOverlays():
    # Imported here, as enmesh_tweak imports this module
    from vray_blender.utils.enmesh_tweak import isTweaking

    context = bpy.context
    obj = context.active_object
    wm = context.window_manager
    # The grid shows what a tweak of the pattern changes, so it is drawn during one whatever the toggle
    showGrid = wm.vray_enmesh_show_tiling_grid or isTweaking(obj)
    showCrop = wm.vray_enmesh_show_crop_region

    if not ((showGrid or showCrop) and _isEnmeshSelected(context, obj)):
        return

    worldToClip = gpu_overlay.depthBiasedProjection() @ gpu.matrix.get_model_view_matrix()

    prevBlend = gpu.state.blend_get()
    prevDepthTest = gpu.state.depth_test_get()
    prevDepthMask = gpu.state.depth_mask_get()
    gpu.state.blend_set('ALPHA')
    gpu.state.depth_test_set('LESS_EQUAL')
    # See-through, leaving the depth to the surfaces drawn over
    gpu.state.depth_mask_set(False)

    try:
        if showGrid:
            _drawTilingGrid(context, obj, worldToClip)
        if showCrop:
            _drawCropRegion(context, obj, worldToClip)
    finally:
        gpu.state.depth_mask_set(prevDepthMask)
        gpu.state.depth_test_set(prevDepthTest)
        gpu.state.blend_set(prevBlend)


def _onToggle(wm, context: bpy.types.Context):
    gpu_overlay.tagRedrawView3D()


def register():
    global _drawHandler

    if not features.isEnabled(features.Feature.ENMESH):
        return

    bpy.types.WindowManager.vray_enmesh_show_crop_region = bpy.props.BoolProperty(
        name="Show Crop Region",
        description="While an enmesh is selected, tint the parts of its reference objects inside the crop box, "
                    "which make up the tile",
        default=True,
        update=_onToggle,
    )

    bpy.types.WindowManager.vray_enmesh_show_tiling_grid = bpy.props.BoolProperty(
        name="Show Tiling Grid",
        description="While an enmesh is selected, draw on its surface where the tiles meet",
        default=True,
        update=_onToggle,
    )

    _drawHandler = bpy.types.SpaceView3D.draw_handler_add(_drawOverlays, (), 'WINDOW', 'POST_VIEW')


def unregister():
    global _drawHandler

    if _drawHandler is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_drawHandler, 'WINDOW')
        _drawHandler = None
        del bpy.types.WindowManager.vray_enmesh_show_crop_region
        del bpy.types.WindowManager.vray_enmesh_show_tiling_grid

    clearCache()
