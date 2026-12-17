# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
import bmesh
import math
import mathutils

from vray_blender import features
from vray_blender.exporting.tools import getWorldMatrix, isEnmeshSurfaceObject, isObjectChaosScatter, \
                                         isObjectVRayEnmesh, isObjectVrayProxy
from vray_blender.lib import draw_utils, gizmo_utils, matrix_utils, plugin_utils
from vray_blender.lib.blender_utils import isCollection
from vray_blender.lib.mixin import VRayOperatorBase
from vray_blender.lib.names import Names

plugin_utils.loadPluginOnModule(globals(), __name__)


# The crop box dimensions, in the order of the local axes they size.
_CROPBOX_ATTRS = ('cropbox_x', 'cropbox_y', 'cropbox_z')

# The smallest crop box dimension. A zero-sized crop box makes V-Ray fail to build the enmesh.
_MIN_CROPBOX_SIZE = 0.0001

# The edges of the crop box wireframe, between the corners from _getCropBoxCorners().
_CROPBOX_EDGES = (
    (0, 1), (1, 2), (2, 3), (3, 0),
    (4, 5), (5, 6), (6, 7), (7, 4),
    (0, 4), (1, 5), (2, 6), (3, 7),
)

# Guards against the aspect-ratio locks re-entering their own update callbacks while they
# propagate a change to the other dimensions.
_syncingProportions = False

# The GeomEnmesh attributes an importer does not copy to the property group: the links to the source
# and reference objects, the gizmo, which is the enmesh object's transform, and 'obj_scale', which
# the add-on does not expose.
ENMESH_UNMAPPED_ATTRS = {'source_mesh', 'ref_nodes', 'obj_scale', 'gizmo_center', 'gizmo_rotate', 'gizmo_scale'}


def getVRayEnmeshPluginName(obj: bpy.types.Object):
    """ Return the name of the GeomEnmesh plugin for 'obj'. """
    assert isObjectVRayEnmesh(obj)
    return Names.pluginObject("enmesh", Names.object(obj))


def getVRayEnmeshInstancePluginName(obj: bpy.types.Object, sourceGeomName: str):
    """ Return the name of the GeomEnmesh plugin tiling over 'sourceGeomName', one of the meshes
        instanced by the source object of enmesh 'obj'.
    """
    assert isObjectVRayEnmesh(obj)
    return Names.pluginObject("enmesh", Names.object(obj), sourceGeomName)


def getVRayEnmeshInstancerName(obj: bpy.types.Object):
    """ Return the name of the GeomInstancer placing the tiled geometry of enmesh 'obj' at the
        instances of its source object.
    """
    return f"instancer@{getVRayEnmeshPluginName(obj)}"


def getEnmeshPropGroup(obj: bpy.types.Object):
    assert isObjectVRayEnmesh(obj)
    return obj.data.vray.GeomEnmesh


def getEnmeshGizmoBasis(attrs: dict):
    """ Return the gizmo rotation and scale of an imported GeomEnmesh as one matrix, with the
        identity for the ones its 'attrs' leave out.
    """
    rotate = mathutils.Matrix()
    scale = mathutils.Matrix()

    if gizmoRotate := attrs.get('gizmo_rotate'):
        matrix_utils.fill3x3Transposed(rotate, gizmoRotate)
    if gizmoScale := attrs.get('gizmo_scale'):
        matrix_utils.fill3x3Transposed(scale, gizmoScale)

    return rotate @ scale


def filterEnmeshSourceObject(obj: bpy.types.Object):
    """ The source object supplies the surface being textured - its own mesh, and the meshes it
        instances. A collection instance has only the latter, and so does a point cloud instancing
        them with geometry nodes, which is what an imported V-Ray instancer is. Not a Chaos Scatter
        carrier, whose instances are a preview the export leaves out.
    """
    if obj.type == 'POINTCLOUD':
        return any(m.type == 'NODES' for m in obj.modifiers) and not isObjectChaosScatter(obj)
    return isEnmeshSurfaceObject(obj) or ((obj.type == 'EMPTY') and (obj.instance_type == 'COLLECTION'))


def filterEnmeshRefObject(obj: bpy.types.Object):
    """ Reference objects are tiled over the source surface. V-Ray takes their geometry through
        their Node plugins, so they have to export a mesh of their own.
    """
    return isEnmeshSurfaceObject(obj)


def iterEnmeshRefObjects(propGroup):
    """ Yield the reference objects of an enmesh as its selector lists them, collections expanded.

        Cheaper than the selector's getSelectorObjects(), which checks each object against the
        whole scene - too slow for every update and every redraw.
    """
    for item in propGroup.ref_objects.selectedItems:
        if item.enabled and (refObj := item.objectPtr):
            yield from (refObj.all_objects if isCollection(refObj) else (refObj,))


def isSourceAlsoReference(propGroup):
    """ True if the source object of an enmesh is one of its reference objects too. The export
        leaves it out of the references, as V-Ray for Cinema 4D does.
    """
    sourceObj = propGroup.source_object.boundPropObj
    return (sourceObj is not None) and any(o == sourceObj for o in iterEnmeshRefObjects(propGroup))


def getTiledReferences(propGroup):
    """ The reference objects the export tiles - the listed ones without the source, see
        getEnmeshRefNodes().
    """
    sourceObj = propGroup.source_object.boundPropObj
    return list(dict.fromkeys(o for o in iterEnmeshRefObjects(propGroup) if o != sourceObj))


def createEnmeshObject(context: bpy.types.Context, name="VRayEnmesh"):
    """ Create the gizmo object holding a GeomEnmesh plugin. Its mesh is a wireframe box
        showing the crop box, see generateEnmeshPreviewMesh().
    """
    enmeshMesh = bpy.data.meshes.new(name)
    enmeshObj = bpy.data.objects.new(name, enmeshMesh)
    enmeshObj.vray.isVRayEnmesh = True
    enmeshObj.location = context.scene.cursor.location

    context.collection.objects.link(enmeshObj)

    return enmeshObj


def generateEnmeshPreviewMesh(obj: bpy.types.Object):
    """ Rebuild the wireframe box representing the crop box. It has no faces - the box is a
        gizmo, not renderable geometry - but its edges make the object visible and selectable.
    """
    if (not obj) or (not isObjectVRayEnmesh(obj)):
        # Called from sites that pass context.active_object. During object creation, the active
        # object may not be the enmesh itself.
        return

    _buildPreviewMesh(obj.data)


def _buildPreviewMesh(mesh: bpy.types.Mesh):
    """ Rebuild the crop box wireframe of an enmesh's mesh. The box depends on the mesh alone, so
        the property update callbacks need not look its object up.
    """
    # In edit mode to_mesh() refuses to write, and leaving edit mode would overwrite the mesh with
    # the edit BMesh anyway. Rebuild that BMesh instead.
    isEditMode = mesh.is_editmode

    bm = bmesh.from_edit_mesh(mesh) if isEditMode else bmesh.new()
    bm.clear()
    verts = [bm.verts.new(c) for c in _getCropBoxCorners(mesh.vray.GeomEnmesh)]
    for i, j in _CROPBOX_EDGES:
        bm.edges.new((verts[i], verts[j]))

    if isEditMode:
        bmesh.update_edit_mesh(mesh)
    else:
        bm.to_mesh(mesh)
        bm.free()


def syncEnmeshPreviewMeshes(objectUpdates):
    """ Rebuild the box of the enmeshes whose mesh no longer matches their crop box: edited, e.g.
        in edit mode, or with a keyframed crop box, which the update callbacks do not see. An
        enmesh still in edit mode is left alone, not to undo an edit while it is being made.

        'objectUpdates' holds (original object, whether its geometry was updated) for each object
        of a depsgraph update.
    """
    for obj, isGeometryUpdated in objectUpdates:
        if isGeometryUpdated and (obj.type == 'MESH') and isObjectVRayEnmesh(obj) and (not obj.data.is_editmode) \
                and not _isPreviewMeshCurrent(obj):
            generateEnmeshPreviewMesh(obj)


def _getCropBoxCorners(propGroup):
    """ The corners of the crop box in gizmo space, indexed by _CROPBOX_EDGES. """
    hx, hy, hz = propGroup.cropbox_x / 2, propGroup.cropbox_y / 2, propGroup.cropbox_z / 2
    return [
        (-hx, -hy, -hz), ( hx, -hy, -hz), ( hx,  hy, -hz), (-hx,  hy, -hz),
        (-hx, -hy,  hz), ( hx, -hy,  hz), ( hx,  hy,  hz), (-hx,  hy,  hz),
    ]


def _isPreviewMeshCurrent(obj: bpy.types.Object):
    """ True if the mesh of enmesh 'obj' is the box generateEnmeshPreviewMesh() builds for it. """
    mesh = obj.data
    corners = _getCropBoxCorners(getEnmeshPropGroup(obj))

    if (len(mesh.vertices) != len(corners)) or (len(mesh.polygons) > 0) \
            or ([tuple(e.vertices) for e in mesh.edges] != list(_CROPBOX_EDGES)):
        return False

    return all(math.isclose(a, b, rel_tol=1e-5, abs_tol=1e-6)
               for v, c in zip(mesh.vertices, corners) for a, b in zip(v.co, c))


def getWorldBoundingBox(objects):
    """ Return the (min, max) corners of the world-space bounding box of 'objects', or None if
        they have none.
    """
    corners = [o.matrix_world @ mathutils.Vector(c) for o in objects for c in o.bound_box]

    if not corners:
        return None

    boxMin = mathutils.Vector((min(c[i] for c in corners) for i in range(3)))
    boxMax = mathutils.Vector((max(c[i] for c in corners) for i in range(3)))
    return boxMin, boxMax


def fitCropBoxToObjects(obj: bpy.types.Object, objects):
    """ Place the gizmo at the center of the world-space bounding box of 'objects' and size the
        crop box to it. The gizmo is left unrotated and unscaled so the box is axis-aligned.

        Returns False if no bounding box could be built.
    """
    if (bbox := getWorldBoundingBox(objects)) is None:
        return False

    boxMin, boxMax = bbox
    obj.matrix_world = mathutils.Matrix.Translation((boxMin + boxMax) / 2)

    propGroup = getEnmeshPropGroup(obj)
    lockAspectRatio = propGroup.lock_cropbox_aspect_ratio
    propGroup.lock_cropbox_aspect_ratio = False

    for i, attr in enumerate(_CROPBOX_ATTRS):
        setattr(propGroup, attr, max(boxMax[i] - boxMin[i], _MIN_CROPBOX_SIZE))

    propGroup.lock_cropbox_aspect_ratio = lockAspectRatio
    return True


def _setProportionally(propGroup, values: dict):
    """ Set the attributes in 'values' without their update callbacks applying the lock again. """
    global _syncingProportions

    _syncingProportions = True
    try:
        for attrName, value in values.items():
            setattr(propGroup, attrName, value)
    finally:
        _syncingProportions = False


# The aspect ratio locks keep the proportions stored when the lock is turned on, like the V-Ray
# Decal one. The change made to a dimension cannot serve instead: an update callback does not get
# the previous value, and a keyframe or driver sets the value without calling it.

def onUpdateEnmeshCropBoxLock(propGroup, context: bpy.types.Context, attrName: str):
    if propGroup.lock_cropbox_aspect_ratio:
        propGroup.cropbox_aspect_y = propGroup.cropbox_y / propGroup.cropbox_x
        propGroup.cropbox_aspect_z = propGroup.cropbox_z / propGroup.cropbox_x


def onUpdateEnmeshCropBox(propGroup, context: bpy.types.Context, attrName: str):
    if _syncingProportions:
        # A dimension set by the lock. The call that set it rebuilds the box once for all of them.
        return

    if propGroup.lock_cropbox_aspect_ratio:
        proportions = (1.0, propGroup.cropbox_aspect_y, propGroup.cropbox_aspect_z)
        sizeX = getattr(propGroup, attrName) / proportions[_CROPBOX_ATTRS.index(attrName)]
        _setProportionally(propGroup, {a: sizeX * p for a, p in zip(_CROPBOX_ATTRS, proportions) if a != attrName})

    # The plugin also has a node class, whose property group does not belong to a mesh.
    if isinstance(mesh := propGroup.id_data, bpy.types.Mesh):
        _buildPreviewMesh(mesh)


def onUpdateEnmeshTilingLock(propGroup, context: bpy.types.Context, attrName: str):
    # One lock for the U/V row of every tiling mode
    if propGroup.lock_uv_tiling_aspect_ratio:
        propGroup.uv_tiling_aspect = propGroup.rep_v / propGroup.rep_u
        propGroup.tile_size_aspect = propGroup.tile_size_v / propGroup.tile_size_u


def onUpdateEnmeshTiling(propGroup, context: bpy.types.Context, attrName: str):
    if propGroup.lock_uv_tiling_aspect_ratio and not _syncingProportions:
        if attrName == 'rep_u':
            _setProportionally(propGroup, {'rep_v': propGroup.rep_u * propGroup.uv_tiling_aspect})
        else:
            _setProportionally(propGroup, {'rep_u': propGroup.rep_v / propGroup.uv_tiling_aspect})


def onUpdateEnmeshTileSize(propGroup, context: bpy.types.Context, attrName: str):
    if propGroup.lock_uv_tiling_aspect_ratio and not _syncingProportions:
        if attrName == 'tile_size_u':
            _setProportionally(propGroup, {'tile_size_v': propGroup.tile_size_u * propGroup.tile_size_aspect})
        else:
            _setProportionally(propGroup, {'tile_size_u': propGroup.tile_size_v / propGroup.tile_size_aspect})


# The values of the tiling_mode property
TILING_REPEAT    = '0'
TILING_TILE_SIZE = '1'
TILING_CROP_BOX  = '2'

# More repeats per UV unit than this are reported as likely to make V-Ray slow to build the enmesh.
_DENSE_TILING_REPEATS = 1000.0

# The most triangles getUVUnitLengths() measures. It runs on every export of an enmesh, and an
# average over a sample spread across the mesh is as good as one over all of it.
_UV_SAMPLE_TRIANGLES = 20_000


def _getCropBoxTileSize(obj: bpy.types.Object, propGroup):
    """ The (U, V) size of the crop box of enmesh 'obj' in scene units, with the gizmo's scale, along
        the axes that lie on the surface: X and Y, or X and Z for references modeled Y-up.
    """
    scale = obj.matrix_world.to_scale()
    # None and Automatic tile Z-up too: Automatic picks Y-up only for a Y-up scene, never a Blender one
    vIndex = 2 if propGroup.flip_axis == '3' else 1
    return (propGroup.cropbox_x * abs(scale.x), getattr(propGroup, _CROPBOX_ATTRS[vIndex]) * abs(scale[vIndex]))


def getTileWorldSize(obj: bpy.types.Object, propGroup):
    """ The (U, V) size of a tile of enmesh 'obj' on its source in scene units, or None when the
        enmesh tiles by repeat count. 'propGroup' is the GeomEnmesh one of 'obj', evaluated if
        exporting.
    """
    if propGroup.tiling_mode == TILING_TILE_SIZE:
        return propGroup.tile_size_u, propGroup.tile_size_v

    if propGroup.tiling_mode == TILING_CROP_BOX:
        return _getCropBoxTileSize(obj, propGroup)

    return None


def getUVLayer(mesh: bpy.types.Mesh, uvName: str):
    """ The UV map of 'mesh' an enmesh tiles along: 'uvName', or the first one when it is empty, as
        for the map_channel_name of GeomEnmesh. None if there is no such map.
    """
    uvLayers = mesh.uv_layers
    return uvLayers.get(uvName) if uvName else (uvLayers[0] if len(uvLayers) else None)


def getUVUnitLengths(mesh: bpy.types.Mesh, matrix: mathutils.Matrix, uvName: str):
    """ The (U, V) lengths in scene units that a unit of UV space covers on 'mesh' transformed by
        'matrix' - the derivatives of the surface position by U and by V, averaged over the UV area
        of up to _UV_SAMPLE_TRIANGLES triangles. None if the mesh has no such UV map (see
        getUVLayer()), or no sampled faces with non-degenerate UVs.
    """
    import numpy as np

    if (uvLayer := getUVLayer(mesh, uvName)) is None:
        return None

    mesh.calc_loop_triangles()
    loopTris = mesh.loop_triangles
    triCount = len(loopTris)
    if triCount == 0:
        return None

    # Evenly strided, so that every part of the mesh is sampled. Read one by one, as foreach_get()
    # has no fast path for triangles and would read all of them at several times the cost.
    triVerts, triLoops = [], []
    for i in range(0, triCount, math.ceil(triCount / _UV_SAMPLE_TRIANGLES)):
        loopTri = loopTris[i]
        triVerts += loopTri.vertices
        triLoops += loopTri.loops

    # The position attribute rather than mesh.vertices, which foreach_get() reads item by item
    coords = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    mesh.attributes['position'].data.foreach_get('vector', coords)
    uvs = np.empty(len(uvLayer.uv) * 2, dtype=np.float32)
    uvLayer.uv.foreach_get('vector', uvs)

    # Only the linear part of the transform changes lengths
    linear = np.array(matrix.to_3x3(), dtype=np.float64)
    pos = coords.reshape(-1, 3)[np.reshape(triVerts, (-1, 3))].astype(np.float64) @ linear.T
    uv = uvs.reshape(-1, 2)[np.reshape(triLoops, (-1, 3))].astype(np.float64)

    edge1, edge2 = pos[:, 1] - pos[:, 0], pos[:, 2] - pos[:, 0]
    duv1, duv2 = uv[:, 1] - uv[:, 0], uv[:, 2] - uv[:, 0]
    det = duv1[:, 0] * duv2[:, 1] - duv2[:, 0] * duv1[:, 1]

    valid = np.abs(det) > 1e-12
    if not valid.any():
        return None

    edge1, edge2, duv1, duv2, det = edge1[valid], edge2[valid], duv1[valid], duv2[valid], det[valid]

    # Solve edge = dP/du * du + dP/dv * dv for both edges of each triangle
    dPdu = (edge1 * duv2[:, 1:2] - edge2 * duv1[:, 1:2]) / det[:, None]
    dPdv = (edge2 * duv1[:, 0:1] - edge1 * duv2[:, 0:1]) / det[:, None]

    # Weighted by the UV area of each triangle, the share of UV space the tiles see it in
    weights = np.abs(det)
    total = weights.sum()
    return (float((np.linalg.norm(dPdu, axis=1) * weights).sum() / total),
            float((np.linalg.norm(dPdv, axis=1) * weights).sum() / total))


def _isInstancingSurface(obj: bpy.types.Object):
    """ True for a surface with no mesh of its own, only the meshes it instances, each tiled separately. """
    return obj.type in ('EMPTY', 'POINTCLOUD')


def _hasSurfaceMesh(obj: bpy.types.Object):
    """ False for a surface without a mesh of its own to tile over, and for a V-Ray Proxy, whose
        preview mesh is not the geometry it renders.
    """
    return not (_isInstancingSurface(obj) or isObjectVrayProxy(obj))


def getEvaluatedGeometry(evalObj: bpy.types.Object):
    """ The evaluated geometry set of 'evalObj', or None if Blender has none for it. The geometry set
        owns its mesh and instances, so keep it in a variable while reading them.
    """
    try:
        return evalObj.evaluated_geometry()
    except TypeError:
        # Raised for an object that is not in the depsgraph, e.g. hidden from render, and for an
        # object type without geometry. Also raised for an object that the depsgraph holds only for
        # its transform, e.g. a hidden driver or constraint target, though its is_evaluated is True.
        return None


def readSurfaceMesh(evalObj: bpy.types.Object, read):
    """ read(mesh) of the own mesh of surface 'evalObj', the one tiled over. None for a surface
        without one, see _hasSurfaceMesh(), or without evaluated geometry, see getEvaluatedGeometry().
    """
    if not _hasSurfaceMesh(evalObj):
        return None

    if evalObj.type == 'MESH':
        return read(evalObj.data)

    if ((geometry := getEvaluatedGeometry(evalObj)) is None) or (geometry.mesh is None):
        return None

    return read(geometry.mesh)


def getSurfaceUVUnitLengths(evalObj: bpy.types.Object, matrix: mathutils.Matrix, uvName: str):
    """ getUVUnitLengths() of the own mesh of surface 'evalObj', see readSurfaceMesh(). """
    return readSurfaceMesh(evalObj, lambda mesh: getUVUnitLengths(mesh, matrix, uvName))


def getTileRepeats(uvUnitLengths, tileSize):
    """ The (rep_u, rep_v) that fit tiles of 'tileSize', from getTileWorldSize(), into a unit of UV
        space measured by getSurfaceUVUnitLengths().
    """
    return tuple(max(length / max(size, _MIN_CROPBOX_SIZE), 0.0001) for length, size in zip(uvUnitLengths, tileSize))


# {source object session_uid: (cache key, UV unit lengths)} for the tiling readout of the panel,
# which draws far more often than the source changes. Lives in the plugin module, so the event
# handlers reach it through PLUGIN_MODULES.
_uvLengthsCache = {}


def _getSourceUVLengths(context: bpy.types.Context, sourceObj: bpy.types.Object, uvName: str):
    """ getSurfaceUVUnitLengths() of the evaluated source object, cached for drawing. """
    # The source is often hidden, as for the export, see ExporterContext.getWorldMatrix()
    dg = context.evaluated_depsgraph_get()
    matrix = getWorldMatrix(dg, sourceObj, lambda o: o.original.visible_get())

    # Only the linear part of the transform changes the lengths
    key = (uvName, tuple(tuple(row) for row in matrix.to_3x3()))
    if ((cached := _uvLengthsCache.get(sourceObj.session_uid)) is not None) and (cached[0] == key):
        return cached[1]

    lengths = getSurfaceUVUnitLengths(sourceObj.evaluated_get(dg), matrix, uvName)

    _uvLengthsCache[sourceObj.session_uid] = (key, lengths)
    return lengths


def getExportedTileRepeats(context: bpy.types.Context, obj: bpy.types.Object, propGroup):
    """ The (rep_u, rep_v) enmesh 'obj' is exported with, see enmesh_export._exportEnmeshGeom(), for
        drawing. Just rep_u and rep_v for an instancing source, whose meshes each get their own.
    """
    sourceObj = propGroup.source_object.boundPropObj
    if ((tileSize := getTileWorldSize(obj, propGroup)) is not None) and (sourceObj is not None) \
            and ((lengths := _getSourceUVLengths(context, sourceObj, propGroup.map_channel_name)) is not None):
        return getTileRepeats(lengths, tileSize)

    return propGroup.rep_u, propGroup.rep_v


def invalidateEnmeshSurfaceCache(objectUpdates):
    """ Drop the cached UV lengths of the objects whose geometry changed. 'objectUpdates' is as for
        syncEnmeshPreviewMeshes().
    """
    if not _uvLengthsCache:
        return

    for obj, isGeometryUpdated in objectUpdates:
        if isGeometryUpdated:
            _uvLengthsCache.pop(obj.session_uid, None)


def clearEnmeshSurfaceCache():
    """ Undo and file loads replace the geometry without the updates invalidateEnmeshSurfaceCache() sees. """
    _uvLengthsCache.clear()


def drawEnmeshTilingMode(context: bpy.types.Context, layout: bpy.types.UILayout, propGroup, widgetAttr):
    """ The tiling mode, and for the modes that size the tiles in the scene, the repeats they come to
        on the source.
    """
    isMeshPropGroup = isinstance(propGroup.id_data, bpy.types.Mesh)
    sourceObj = propGroup.source_object.boundPropObj

    row = layout.row(align=True)
    row.prop(propGroup, 'tiling_mode')

    if isMeshPropGroup:
        from vray_blender.ui.icons import getIcon
        # Greyed out where no grid is drawn, on a V-Ray Proxy, whose preview mesh is not the one tiled over
        toggle = row.row(align=True)
        toggle.active = (sourceObj is not None) and not isObjectVrayProxy(sourceObj)
        toggle.prop(context.window_manager, 'vray_enmesh_show_tiling_grid', text="",
                    icon_value=getIcon('ENMESH_TILING_GRID'))

    if (propGroup.tiling_mode == TILING_REPEAT) or not isMeshPropGroup:
        return

    obj = context.object
    row = _fieldRow(layout)

    if (obj is None) or (sourceObj is None) or (not isObjectVRayEnmesh(obj)):
        row.label(text="Repeats depend on the surface")
    elif _isInstancingSurface(sourceObj):
        # Each instanced mesh is tiled once for all of its instances, see enmesh_export._exportEnmeshTiling()
        row.label(text="Tiles sized for one instance of each mesh", icon='INFO')
    elif isObjectVrayProxy(sourceObj):
        row.label(text="Repeats cannot be measured on a V-Ray Proxy", icon='INFO')
    elif (lengths := _getSourceUVLengths(context, sourceObj, propGroup.map_channel_name)) is None:
        row.label(text="The surface has no UVs to size the tiles by", icon='INFO')
    else:
        repeats = getTileRepeats(lengths, getTileWorldSize(obj, propGroup))
        row.alert = max(repeats) > _DENSE_TILING_REPEATS
        row.label(text=f"{repeats[0]:.4g} \u00d7 {repeats[1]:.4g} repeats per UV unit",
                  icon='ERROR' if row.alert else 'NONE')


def drawEnmeshUVMap(context: bpy.types.Context, layout: bpy.types.UILayout, propGroup, widgetAttr):
    """ The UV map of the source object the reference geometry is laid out in. Offer the source
        object's UV maps to pick from, falling back to a plain name field when there is no source.
    """
    label = widgetAttr.get('label', "UV Map")
    sourceObj = propGroup.source_object.boundPropObj

    if (sourceObj is not None) and getattr(sourceObj.data, 'uv_layers', None):
        layout.prop_search(propGroup, 'map_channel_name', sourceObj.data, 'uv_layers', text=label, icon='GROUP_UVS')
    else:
        layout.prop(propGroup, 'map_channel_name', text=label, icon='GROUP_UVS')


def _uvGridRow(layout: bpy.types.UILayout):
    """ One row of the UV grid, split like Blender's property-split rows so that it lines up with
        them, with the field side halved between U and V. Returns (row, labelColumn, fields), the
        row to add the decorator column to.
    """
    row = layout.row(align=True)
    split = row.split(factor=draw_utils.PROP_SPLIT_FACTOR, align=True)
    label = split.column(align=True)
    label.alignment = 'RIGHT'
    # A split rather than a row, so that the U and V columns of every row are the same width.
    fields = split.split(factor=0.5, align=True)

    return row, label, fields


# The rows drawEnmeshUVGrid() can draw: {attribute prefix: label}. The widget's 'rows' list picks them.
_UV_GRID_ROWS = {
    'rep':           "Tiling",
    'offset':        "Offset",
    'random_offset': "Random Offset",
}


def drawEnmeshUVGrid(context: bpy.types.Context, layout: bpy.types.UILayout, propGroup, widgetAttr):
    """ The U and V properties as a grid with a column for each. The widget's 'rows' list names the
        rows to draw, all of them if it has none.
    """
    rows = []
    for attr in widgetAttr.get('rows', _UV_GRID_ROWS.keys()):
        if attr == 'rep':
            # The tiling row shows what sets the tiling in the current mode. In Crop Box mode nothing
            # does but the crop box itself.
            if propGroup.tiling_mode == TILING_CROP_BOX:
                continue
            if propGroup.tiling_mode == TILING_TILE_SIZE:
                rows.append(('tile_size', "Tile Size"))
                continue
        rows.append((attr, _UV_GRID_ROWS[attr]))

    if not rows:
        return

    # Twice the space of the JSON separators around it, to set the grid apart as one block.
    layout.separator()
    grid = layout.column(align=True)
    layout.separator()
    decorate = layout.use_property_decorate
    grid.use_property_split = False

    for attr, text in rows:
        row, label, fields = _uvGridRow(grid)
        # A nested row, because a right-aligned column centres an icon-only button instead of
        # pushing it right. Not aligned, or the lock joins the fields' align group and Blender
        # stitches the U column to it, moving it left of the fields of the other rows.
        labelRow = label.row()
        labelRow.alignment = 'RIGHT'

        if attr in ('rep', 'tile_size'):
            # The lock goes on the tiling row, the only one whose U and V it keeps in proportion.
            locked = propGroup.lock_uv_tiling_aspect_ratio
            labelRow.prop(propGroup, 'lock_uv_tiling_aspect_ratio', text="", emboss=False,
                          icon='LOCKED' if locked else 'UNLOCKED')

        labelRow.label(text=text)
        # The axis goes inside each field, as in Blender's UV editor cursor.
        fields.prop(propGroup, f"{attr}_u", text="U")
        fields.prop(propGroup, f"{attr}_v", text="V")

        if decorate:
            # Keep the decorator column empty, so the fields end where those of the rows around them
            # do. It has room for one decorator, and each row has two properties.
            row.label(text="", icon='BLANK1')


def drawEnmeshCropBox(context: bpy.types.Context, layout: bpy.types.UILayout, propGroup, widgetAttr):
    """ The crop box size as one aligned column, as Blender draws the dimensions of an object, with the
        aspect ratio lock on the label of its first row, as on the tiling row of the UV grid.
    """
    col = layout.column(align=True)
    col.use_property_split = False
    decorate = layout.use_property_decorate

    for axis in ('x', 'y', 'z'):
        attr = f"cropbox_{axis}"
        row = col.row(align=True)
        split = row.split(factor=draw_utils.PROP_SPLIT_FACTOR, align=True)
        # Not aligned, for the same reason as the label row of the UV grid.
        labelRow = split.column(align=True).row()
        labelRow.alignment = 'RIGHT'

        if axis == 'x':
            locked = propGroup.lock_cropbox_aspect_ratio
            labelRow.prop(propGroup, 'lock_cropbox_aspect_ratio', text="", emboss=False,
                          icon='LOCKED' if locked else 'UNLOCKED')
            labelRow.label(text="Crop Box X")
        else:
            labelRow.label(text=axis.upper())

        split.prop(propGroup, attr, text="")
        if decorate:
            row.prop_decorator(propGroup, attr)


def drawEnmeshUseMesh(context: bpy.types.Context, layout: bpy.types.UILayout, propGroup, widgetAttr):
    """ The options taking the shading of the tiles from the reference meshes, under one heading. """
    col = layout.column(heading="Use Mesh")
    col.prop(propGroup, 'use_mesh_ids', text="Material IDs")
    col.prop(propGroup, 'use_mesh_uvw_mapping', text="UVW Mapping")


def drawEnmeshRandomRotation(context: bpy.types.Context, layout: bpy.types.UILayout, propGroup, widgetAttr):
    """ The random rotation of the tiles. The checkbox comes before the setting it swaps, the random
        angle for the number of steps, as Blender puts an option above what it changes.
    """
    layout.prop(propGroup, 'use_rotation_step', text="Rotate in Steps")
    if propGroup.use_rotation_step:
        layout.prop(propGroup, 'rotation_steps', text="Rotation Step")
    else:
        layout.prop(propGroup, 'random_rotation', text="Random Rotation")


def setRotationStepsFromVRay(propGroup, randomRotation: float):
    """ In steps, V-Ray takes the random_rotation of a GeomEnmesh as their number, which the add-on keeps
        in rotation_steps. Move 'randomRotation' there, for an importer that copied it as an angle.
    """
    if not propGroup.use_rotation_step:
        return

    propGroup.property_unset('random_rotation')
    if (steps := round(randomRotation)) > 1:
        propGroup.rotation_steps = steps
    else:
        # A single step leaves the tiles unturned
        propGroup.use_rotation_step = False


def _fieldRow(layout: bpy.types.UILayout):
    """ The field side of an unlabelled row, lined up with the property-split rows around it. Unlike
        propertySplitRow(), the decorator column is left out of the split, as Blender does.
    """
    if not layout.use_property_split:
        return layout.row(align=True)

    row = layout.row(align=True)
    split = row.split(factor=draw_utils.PROP_SPLIT_FACTOR, align=True)
    split.column()
    fields = split.row(align=True)
    if layout.use_property_decorate:
        row.label(text="", icon='BLANK1')
    return fields


def drawEnmeshFitBoxButton(context: bpy.types.Context, layout: bpy.types.UILayout, propGroup, widgetAttr):
    from vray_blender.ui.icons import getIcon

    # Set apart and taller, as the Tweak Pattern row, see drawEnmeshTweakButton(). Twice the space of
    # the JSON separators around it, as the UV grid.
    layout.separator()

    # The button and the toggle together as wide as the fields above them, leaving the decorator
    # column to the keyframe buttons of the rows around.
    row = _fieldRow(layout)
    row.scale_y = 1.3
    # Or the toggle would get a decorator column of its own, ending it short of the fields
    row.use_property_split = False
    row.use_property_decorate = False
    row.operator(VRAY_OT_enmesh_fit_crop_box.bl_idname, text="Frame to References")
    row.prop(context.window_manager, 'vray_enmesh_show_crop_region', text="",
             icon_value=getIcon('ENMESH_CROP_REGION'))

    layout.separator()


class VRAY_OT_enmesh_fit_crop_box(VRayOperatorBase):
    bl_idname = 'vray.enmesh_fit_crop_box'
    bl_options = { 'REGISTER', 'UNDO', 'INTERNAL' }
    bl_label = 'Frame to References'
    bl_description = "Move and size the crop box to enclose the reference objects. Resets the rotation and " \
                     "scale of the enmesh, so that the box is axis-aligned"

    def execute(self, context):
        obj = context.object

        if (obj is None) or (not isObjectVRayEnmesh(obj)):
            return { 'CANCELLED' }

        refObjects = getEnmeshPropGroup(obj).ref_objects.getSelectorObjects(context)

        # The crop box update callbacks rebuild the preview mesh.
        if not fitCropBoxToObjects(obj, refObjects):
            self.report({'WARNING'}, "No reference objects to frame")
            return { 'CANCELLED' }

        return { 'FINISHED' }


class _EnmeshOperatorBase(VRayOperatorBase):
    """ An operator acting on the active enmesh object, from its panels. """
    bl_options = { 'REGISTER', 'UNDO', 'INTERNAL' }

    @classmethod
    def poll(cls, context):
        return super().poll(context) and (context.object is not None) and isObjectVRayEnmesh(context.object)


class VRAY_OT_enmesh_tile_size_from_crop_box(_EnmeshOperatorBase):
    bl_idname = 'vray.enmesh_tile_size_from_crop_box'
    bl_label = 'Tile Size from Crop Box'
    bl_description = "Set the tile size to the size of the crop box, so that the reference geometry " \
                     "keeps the size it was modeled at. Edit it from there"

    @classmethod
    def poll(cls, context):
        if not super().poll(context):
            return False
        # It sets the tile size, which only Tile Size mode uses.
        if getEnmeshPropGroup(context.object).tiling_mode != TILING_TILE_SIZE:
            cls.poll_message_set("Only in Tile Size tiling mode")
            return False
        return True

    def execute(self, context):
        obj = context.object
        propGroup = getEnmeshPropGroup(obj)
        sizeU, sizeV = _getCropBoxTileSize(obj, propGroup)

        # Unlocked while both sizes are set, or the first would rescale the second.
        locked = propGroup.lock_uv_tiling_aspect_ratio
        propGroup.lock_uv_tiling_aspect_ratio = False
        propGroup.tile_size_u, propGroup.tile_size_v = sizeU, sizeV
        propGroup.lock_uv_tiling_aspect_ratio = locked

        return { 'FINISHED' }


def drawEnmeshTweakButton(context: bpy.types.Context, layout: bpy.types.UILayout, propGroup, widgetAttr):
    from vray_blender.ui.icons import getIcon
    from vray_blender.utils import enmesh_tweak

    if isinstance(propGroup.id_data, bpy.types.Mesh):
        # Set apart from the fields above and taller than them, as Blender draws its main action buttons
        layout.separator()
        row = _fieldRow(layout)
        row.scale_y = 1.3
        # Side by side, the fields split evenly between them as between U and V
        row = row.split(factor=0.5)
        # Pressed while the tweak lasts. Clicking it then ends the tweak, as any click outside the viewports does.
        row.operator(enmesh_tweak.VRAY_OT_enmesh_tweak_pattern.bl_idname, text="Tweak Pattern in Viewport",
                     icon_value=getIcon('ENMESH_TWEAK_PATTERN'), depress=enmesh_tweak.isTweaking(context.object))
        # Shown in every mode, inactive outside Tile Size mode, see its poll()
        row.operator(VRAY_OT_enmesh_tile_size_from_crop_box.bl_idname, text="Size from Crop Box",
                     icon_value=getIcon('ENMESH_SIZE_FROM_CROP_BOX'))


# The faces of the crop box the gizmo handles move: (axis index, side), side +1 or -1.
_CROPBOX_FACES = ((0, 1), (0, -1), (1, 1), (1, -1), (2, 1), (2, -1))

# How much a drag moves with Shift held, as in Blender's own gizmos and tools. For the crop box
# handles and the tweak of the pattern.
PRECISE_FACTOR = 0.1

# The 3D view navigation a keymap may put on Alt+LMB, as Industry Compatible does with view3d.rotate
_VIEW_NAVIGATION_OPS = {'view3d.rotate', 'view3d.move', 'view3d.zoom', 'view3d.dolly'}


def isAltClickNavigation(context: bpy.types.Context) -> bool:
    """ Whether Alt+LMB navigates the 3D view in the keymap in use, so a click with Alt held is left
        to Blender. 3-button mouse emulation needs no check, as Blender turns Alt+LMB into a middle
        click before any handler sees it.
    """
    keymap = context.window_manager.keyconfigs.user.keymaps.get('3D View')
    return (keymap is not None) and any(
        item.active and (item.type == 'LEFTMOUSE') and (item.alt != 0) and (item.idname in _VIEW_NAVIGATION_OPS)
        for item in keymap.keymap_items)


def resizeCropBox(obj: bpy.types.Object, axisIndex: int, side: int, delta: float, symmetric: bool,
                  startSizes, startMatrix: mathutils.Matrix):
    """ Move the 'side' face of the crop box of enmesh 'obj' along its local axis 'axisIndex' by
        'delta' local units from where it was at 'startSizes' and 'startMatrix', the crop box and the
        gizmo transform when the drag started.

        The opposite face stays in place, so the gizmo moves by half of the change. With 'symmetric'
        both faces move and the gizmo stays, as the crop box is centered on it. With the aspect ratio
        lock on, the other dimensions follow around the gizmo center.
    """
    propGroup = getEnmeshPropGroup(obj)
    startSize = startSizes[axisIndex]

    if symmetric:
        newSize = max(startSize + 2.0 * delta, _MIN_CROPBOX_SIZE)
        obj.matrix_world = startMatrix
    else:
        newSize = max(startSize + delta, _MIN_CROPBOX_SIZE)
        localShift = mathutils.Vector((0.0, 0.0, 0.0))
        localShift[axisIndex] = side * (newSize - startSize) / 2.0
        obj.matrix_world = startMatrix @ mathutils.Matrix.Translation(localShift)

    setattr(propGroup, _CROPBOX_ATTRS[axisIndex], newSize)


def getCropBoxSnapCoords(axisIndex: int, startMatrix: mathutils.Matrix, refObjects):
    """ The local coordinates along 'axisIndex', in the space of 'startMatrix', of the planes of the
        bounding boxes of 'refObjects', for snapCropBoxFace().
    """
    toLocal = startMatrix.inverted_safe()
    return [(toLocal @ (o.matrix_world @ mathutils.Vector(c)))[axisIndex] for o in refObjects for c in o.bound_box]


def snapCropBoxFace(faceCoord: float, snapCoords):
    """ The coordinate of 'snapCoords', from getCropBoxSnapCoords(), closest to 'faceCoord'. 'faceCoord'
        if there are none.
    """
    return min(snapCoords, key=lambda c: abs(c - faceCoord)) if snapCoords else faceCoord


class EnmeshCropBoxHandle(bpy.types.Gizmo):
    """ A handle on a face of the crop box of an enmesh, which drags that face along its axis.
        Holding Alt while dragging moves both faces of the axis, Shift drags finely and Ctrl snaps
        the face to the planes of the bounding boxes of the reference objects.

        A gizmo of its own rather than Blender's move gizmo, which reports where it was dragged to but
        not with which modifier keys held.
    """
    bl_idname = 'VRAY_GT_enmesh_crop_box_handle'

    __slots__ = ('axisIndex', 'side', 'startSizes', 'startMatrix', 'startCoord', 'snapCoords', 'diskShape')

    # The number of segments of the disk the handle is drawn as
    _DISK_SEGMENTS = 24

    def setup(self):
        self.axisIndex = 0
        self.side = 1

        # A filled unit disk facing +Z, as a fan of triangles
        ring = [(math.cos(a), math.sin(a), 0.0)
                for a in (2.0 * math.pi * i / self._DISK_SEGMENTS for i in range(self._DISK_SEGMENTS))]
        tris = []
        for i in range(self._DISK_SEGMENTS):
            tris += [(0.0, 0.0, 0.0), ring[i], ring[(i + 1) % self._DISK_SEGMENTS]]
        self.diskShape = self.new_custom_shape('TRIS', tris)

    def _drawMatrix(self, context: bpy.types.Context):
        """ A view-facing disk at the handle's position, sized as the gizmo scale says. """
        matrix = self.matrix_world
        size = matrix.to_3x3().col[0].length
        rotation = context.region_data.view_rotation.to_matrix().to_4x4() if context.region_data else mathutils.Matrix()
        return mathutils.Matrix.Translation(matrix.translation) @ rotation @ mathutils.Matrix.Scale(size, 4)

    def draw(self, context):
        self.draw_custom_shape(self.diskShape, matrix=self._drawMatrix(context))

    def draw_select(self, context, select_id):
        self.draw_custom_shape(self.diskShape, matrix=self._drawMatrix(context), select_id=select_id)

    def _faceCoordUnderMouse(self, context: bpy.types.Context, event):
        """ The local coordinate along the handle's axis that the mouse points at, in the space of the
            gizmo when the drag started. None if the view looks along the axis.
        """
        from bpy_extras import view3d_utils

        mouse = (event.mouse_region_x, event.mouse_region_y)
        rayOrigin = view3d_utils.region_2d_to_origin_3d(context.region, context.region_data, mouse)
        rayDir = view3d_utils.region_2d_to_vector_3d(context.region, context.region_data, mouse)

        axisLocal = mathutils.Vector((0.0, 0.0, 0.0))
        axisLocal[self.axisIndex] = 1.0
        lineStart = self.startMatrix @ mathutils.Vector((0.0, 0.0, 0.0))
        lineEnd = self.startMatrix @ axisLocal

        closest = mathutils.geometry.intersect_line_line(lineStart, lineEnd, rayOrigin, rayOrigin + rayDir)
        if closest is None:
            return None

        return (self.startMatrix.inverted_safe() @ closest[0])[self.axisIndex]

    def invoke(self, context, event):
        # Blender passes the click on to the view rotation. Before the status text, as exit() is not
        # called for a handle that did not start.
        if event.alt and isAltClickNavigation(context):
            return {'PASS_THROUGH'}

        obj = context.object
        propGroup = getEnmeshPropGroup(obj)

        self.startSizes = [getattr(propGroup, a) for a in _CROPBOX_ATTRS]
        self.startMatrix = obj.matrix_world.copy()
        self.startCoord = self._faceCoordUnderMouse(context, event)
        # Found when Ctrl is first held during the drag, see modal()
        self.snapCoords = None

        context.workspace.status_text_set("Crop box face - hold while dragging:  Alt  both faces    Shift  precise    "
                                          "Ctrl  snap to references")
        return {'RUNNING_MODAL'}

    def modal(self, context, event, tweak):
        if self.startCoord is None:
            return {'RUNNING_MODAL'}

        if (coord := self._faceCoordUnderMouse(context, event)) is None:
            return {'RUNNING_MODAL'}

        # The keys are read from the event rather than from 'tweak', which Blender sets only when they
        # are pressed during the drag. Held from before it, they would then do nothing.
        offset = coord - self.startCoord
        if event.shift:
            offset *= PRECISE_FACTOR

        startFace = self.side * self.startSizes[self.axisIndex] / 2.0
        if event.ctrl:
            if self.snapCoords is None:
                # Once for the drag, which neither the references nor the start of the drag change in
                refObjects = getTiledReferences(getEnmeshPropGroup(context.object))
                self.snapCoords = getCropBoxSnapCoords(self.axisIndex, self.startMatrix, refObjects)
            offset = snapCropBoxFace(startFace + offset, self.snapCoords) - startFace

        resizeCropBox(context.object, self.axisIndex, self.side, self.side * offset, event.alt,
                      self.startSizes, self.startMatrix)
        gizmo_utils.tagResized(self.group)
        return {'RUNNING_MODAL'}

    def exit(self, context, cancel):
        context.workspace.status_text_set(None)

        if cancel:
            obj = context.object
            propGroup = getEnmeshPropGroup(obj)
            locked = propGroup.lock_cropbox_aspect_ratio
            propGroup.lock_cropbox_aspect_ratio = False
            for attr, size in zip(_CROPBOX_ATTRS, self.startSizes):
                setattr(propGroup, attr, size)
            propGroup.lock_cropbox_aspect_ratio = locked
            obj.matrix_world = self.startMatrix


# The keymap of the crop box handles, see EnmeshBBoxGizmoGroup.setup_keymap()
_GIZMO_KEYMAP_NAME = "V-Ray Enmesh Crop Box Gizmos"


def _removeGizmoKeymap():
    addonKeyconfig = bpy.context.window_manager.keyconfigs.addon
    if addonKeyconfig and (keymap := addonKeyconfig.keymaps.get(_GIZMO_KEYMAP_NAME)):
        addonKeyconfig.keymaps.remove(keymap)


class EnmeshBBoxGizmoGroup(bpy.types.GizmoGroup):
    bl_idname = 'OBJECT_GGT_enmesh_bbox'
    bl_label = 'Enmesh Crop Box Gizmos'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'WINDOW'
    bl_options = {'3D', 'PERSISTENT'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object

        if not obj or not isObjectVRayEnmesh(obj) or context.area.type != 'VIEW_3D':
            return False

        return obj.visible_in_viewport_get(context.space_data) and obj.select_get()


    @classmethod
    def setup_keymap(cls, keyconfig):
        """ Blender's fallback gizmo keymap, "Generic Gizmo", with Alt allowed too. The fallback takes
            no Alt, so the handles could not be dragged with it held from the click.

            In the add-on key configuration, as reloading the keymap preset, on a change of a keymap
            preference, empties the keymaps of the default one, which 'keyconfig' is.
        """
        addonKeyconfig = bpy.context.window_manager.keyconfigs.addon or keyconfig
        keymap = addonKeyconfig.keymaps.new(_GIZMO_KEYMAP_NAME, space_type='EMPTY', region_type='WINDOW')
        # Kept from an earlier registration if the add-on was not unregistered
        if not keymap.keymap_items:
            keymap.keymap_items.new('gizmogroup.gizmo_tweak', 'LEFTMOUSE', 'PRESS', any=True)
        return keymap


    def setup(self, context):
        for axisIndex, side in _CROPBOX_FACES:
            gizmo = self.gizmos.new(EnmeshCropBoxHandle.bl_idname)
            gizmo.axisIndex = axisIndex
            gizmo.side = side
            gizmo.use_draw_modal = True
            if bpy.app.version >= (5, 1, 0):
                # Push the undo step when the drag ends. A push made before the change is undone
                # into an identical step, so Ctrl+Z would keep the resized box.
                gizmo.use_undo = True
            gizmo.alpha = 1.0
            gizmo.color_highlight = (1.0, 1.0, 1.0)
            gizmo.alpha_highlight = 1.0


    def draw_prepare(self, context: bpy.types.Context):
        obj = context.object

        if (obj is None) or (not isObjectVRayEnmesh(obj)):
            return

        gizmo_utils.pushUndoAfterDrag(self, 'Enmesh resize')

        propGroup = getEnmeshPropGroup(obj)
        axisColors = gizmo_utils.getThemeAxisColors(context)
        viewForward = gizmo_utils.getViewForward(context)
        mat = obj.matrix_world.copy()

        for gizmo in self.gizmos:
            axis = mathutils.Vector((0.0, 0.0, 0.0))
            axis[gizmo.axisIndex] = gizmo.side

            gizmo.matrix_space = mat
            # The handle sits at the center of its face
            halfSize = getattr(propGroup, _CROPBOX_ATTRS[gizmo.axisIndex]) / 2
            gizmo.matrix_basis = mathutils.Matrix.Translation(axis * halfSize)
            gizmo.scale_basis = 0.1 / mat.to_scale().length

            color = gizmo_utils.getAxisColor(axis, axisColors)
            gizmo.color = gizmo_utils.dimIfFacingAway(color, mat.to_quaternion() @ axis, viewForward)


def getRegClasses():
    if not features.isEnabled(features.Feature.ENMESH):
        return ()

    return (
        VRAY_OT_enmesh_fit_crop_box,
        VRAY_OT_enmesh_tile_size_from_crop_box,
        EnmeshCropBoxHandle,
        EnmeshBBoxGizmoGroup,
    )


def register():
    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)


def unregister():
    for regClass in reversed(getRegClasses()):
        bpy.utils.unregister_class(regClass)
    # After the gizmo group, which uses it
    _removeGizmoKeymap()
