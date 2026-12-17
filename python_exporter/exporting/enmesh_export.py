# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" V-Ray Enmesh export.

    An enmesh object is a crop box gizmo exported as a GeomEnmesh plugin, which tiles the reference
    objects over the surface of a source object. The object pass tiles the source object's own mesh.
    The meshes the source object instances are tiled by the instance pass, which is the only one that
    sees them - see InstancerExporter._addEnmeshInstance().
"""

import math

import bpy
import mathutils

from vray_blender.bin import VRayBlenderLib as vray
from vray_blender.exporting import tools
from vray_blender.exporting.node_export import fillNodePluginDesc
from vray_blender.exporting.node_exporters.uvw_node_export import setUVSetAttrs
from vray_blender.exporting.plugin_tracker import getObjTrackId
from vray_blender.lib import export_utils, plugin_utils
from vray_blender.lib.defs import AttrPlugin, PluginDesc
from vray_blender.lib.names import Names
from vray_blender.plugins.geometry.GeomEnmesh import getEvaluatedGeometry, getSurfaceUVUnitLengths, getTileRepeats, \
                                                     getTileWorldSize, getVRayEnmeshPluginName, \
                                                     getVRayEnmeshInstancePluginName, getVRayEnmeshInstancerName, \
                                                     iterEnmeshRefObjects
from vray_blender.plugins.geometry.GeomMeshFile import getVRayProxyPluginName
from vray_blender.vray_tools.vray_proxy import getProxyPreviewAppliedTransform


def exportEnmesh(geomExporter, obj: bpy.types.Object, isVisible: bool):
    """ Export a MESH object marked as an enmesh to a GeomEnmesh plugin and the Node that renders it.

        The plugin tiles the reference objects over the surface of the source object, so the
        generated geometry lives in the source object's space and its Node carries the source
        object's transform. The enmesh object itself only provides the crop box gizmo.

        Returns True if the plugins tiling over the source object's own mesh were exported.
    """
    # The selectors cannot be animated, so the original datablock holds their current state.
    sourceObj = obj.original.data.vray.GeomEnmesh.source_object.boundPropObj

    objTrackId = getObjTrackId(obj)
    pluginName = getVRayEnmeshPluginName(obj)
    nodeName = Names.vrayNode(Names.object(obj))

    _syncEnmeshInstancing(geomExporter, obj, sourceObj)

    evalSourceObj = sourceObj.evaluated_get(geomExporter.dg) if sourceObj else None

    if (evalSourceObj is None) or not _hasOwnEnmeshSurface(geomExporter, evalSourceObj):
        # Without a surface to tile over there is nothing to generate. Drop the plugins left
        # from a previous export, otherwise the stale result keeps rendering.
        for name in (nodeName, pluginName):
            vray.pluginRemove(geomExporter.renderer, name)
            geomExporter.objTracker.forgetPlugin(objTrackId, name)
        return False

    sourceGeomName = getVRayProxyPluginName(evalSourceObj) if tools.isObjectVrayProxy(evalSourceObj) \
                     else Names.objectData(evalSourceObj)

    geomExporter.registerReferencedObject(sourceObj)
    _exportEnmeshTiling(geomExporter, obj, pluginName, nodeName, AttrPlugin(sourceGeomName),
                        getEnmeshRefNodes(geomExporter, obj), evalSourceObj, isVisible)

    return True


def exportEnmeshPrototype(geomExporter, obj: bpy.types.Object, instance: bpy.types.DepsgraphObjectInstance,
                          sourceGeomName: str, refNodes: list[AttrPlugin]):
    """ Export the GeomEnmesh tiling over one mesh instanced by the source object of enmesh 'obj',
        and the hidden Node through which the enmesh's GeomInstancer places it at every instance
        of that mesh. 'instance' is any one of them. 'refNodes' is from getEnmeshRefNodes().

        Returns the names of the GeomEnmesh and the Node.
    """
    pluginName = getVRayEnmeshInstancePluginName(obj, sourceGeomName)
    nodeName = Names.vrayNode(pluginName)
    _exportEnmeshTiling(geomExporter, obj, pluginName, nodeName, AttrPlugin(sourceGeomName), refNodes,
                        instance.object, False, instance)

    return pluginName, nodeName


def removeEnmeshInstancing(geomExporter, obj: bpy.types.Object, keep=()):
    """ Remove the plugins tiling enmesh 'obj' over the instances of its source object, except
        those named in 'keep'.
    """
    objTrackId = getObjTrackId(obj)
    prototypePrefixes = (f"{getVRayEnmeshPluginName(obj)}@", f"node@{getVRayEnmeshPluginName(obj)}@")
    instancerName = getVRayEnmeshInstancerName(obj)
    instancerNames = (instancerName, Names.vrayNode(instancerName))

    # Copied, as forgetPlugin() mutates the tracker's set.
    for name in list(geomExporter.objTracker.getPlugins(objTrackId)):
        if (name not in keep) and (name.startswith(prototypePrefixes) or (name in instancerNames)):
            vray.pluginRemove(geomExporter.renderer, name)
            geomExporter.objTracker.forgetPlugin(objTrackId, name)


def enmeshNeedsUpdate(geomExporter, obj: bpy.types.Object):
    """ True when the source or a reference object of an enmesh changed this cycle, so the
        GeomEnmesh chain must re-export even though the enmesh object itself did not.
    """
    propGroup = obj.original.data.vray.GeomEnmesh

    # Showing or hiding the source is not reported as an update to it, but it can decide whether
    # the source instances meshes, see _syncEnmeshInstancing().
    sourceObj = propGroup.source_object.boundPropObj
    if (sourceObj is not None) and (getObjTrackId(sourceObj) in geomExporter.objectsWithUpdatedVisibility):
        return True

    updates = geomExporter.dgUpdates['all']
    return any(getObjTrackId(o) in updates for o in _iterListedObjects(propGroup))


def getEnmeshRefNodes(geomExporter, obj: bpy.types.Object):
    """ Return the Nodes of the reference objects of enmesh 'obj', for GeomEnmesh.ref_nodes.

        Exported here rather than by the selector template, which would resolve the list again for
        each GeomEnmesh of an enmesh tiling over instanced meshes.
    """
    propGroup = obj.original.data.vray.GeomEnmesh
    sourceObj = propGroup.source_object.boundPropObj

    # The source is not tiled over itself, as in V-Ray for Cinema 4D. The panel warns about it.
    refObjects = [o for o in propGroup.ref_objects.getSelectorObjects(geomExporter.ctx) if o != sourceObj]
    refNodes = [plugin_utils.objectToAttrPlugin(o) for o in refObjects]

    # As the template does: the hidden objects have to be exported too, and a Node exported after
    # the enmesh has to exist for the reference to resolve.
    for refObj, refNode in zip(refObjects, refNodes):
        geomExporter.registerReferencedObject(refObj)
        plugin_utils.forwardDeclarePlugin(geomExporter, refNode.name, refNode.pluginType)

    return refNodes


def pruneSurfaceUVLengths(geomExporter):
    """ Drop the measured UV lengths of the surfaces whose geometry changed, see _getSurfaceUVLengths().
        Runs on every export, not only when an enmesh exports: a surface may change while its enmesh
        is hidden.
    """
    lengthsBySurface = geomExporter.persistedState.enmeshSurfaceUVLengths
    if geomExporter.fullExport:
        lengthsBySurface.clear()
        return

    # A keyframed or driven modifier setting may change the geometry without the geometry flag.
    geometry, animated = geomExporter.dgUpdates['geometry'], geomExporter.dgUpdates['animated']
    for trackId in [t for t in lengthsBySurface if (t in geometry) or (t in animated)]:
        del lengthsBySurface[trackId]


def _getSurfaceUVLengths(geomExporter, surfaceObj: bpy.types.Object, surfaceMatrix: mathutils.Matrix,
                         sourceGeomName: str, uvName: str):
    """ getSurfaceUVUnitLengths() of 'surfaceObj', kept until its geometry changes. Otherwise every
        IPR update of the enmesh alone, e.g. each step of a crop box drag, would measure it again.
    """
    # Keyed by geometry too: the meshes a geometry nodes instancer instances share its track id.
    lengthsByGeom = geomExporter.persistedState.enmeshSurfaceUVLengths.setdefault(getObjTrackId(surfaceObj), {})
    key = (sourceGeomName, uvName)
    # Only the linear part of the transform changes the lengths
    linear = tuple(tuple(row) for row in surfaceMatrix.to_3x3())

    if ((cached := lengthsByGeom.get(key)) is None) or (cached[0] != linear):
        cached = lengthsByGeom[key] = (linear, getSurfaceUVUnitLengths(surfaceObj, surfaceMatrix, uvName))

    return cached[1]


def _iterListedObjects(propGroup):
    """ Yield the source and reference objects of an enmesh as its selectors list them. Asked for
        every unchanged enmesh on every update, see iterEnmeshRefObjects().
    """
    if sourceObj := propGroup.source_object.boundPropObj:
        yield sourceObj

    yield from iterEnmeshRefObjects(propGroup)


def _exportEnmeshGeom(geomExporter, obj: bpy.types.Object, pluginName: str, sourceGeom: AttrPlugin,
                      refNodes: list[AttrPlugin], surfaceObj: bpy.types.Object, surfaceMatrix: mathutils.Matrix):
    """ Export the GeomEnmesh plugin of enmesh 'obj', tiling over the 'sourceGeom' mesh - that of
        'surfaceObj', placed in the scene by 'surfaceMatrix'.
    """
    pluginDesc = PluginDesc(pluginName, "GeomEnmesh")
    pluginDesc.setAttribute("ref_nodes", refNodes)

    # Neither the original datablock nor the evaluated object's mesh will do for animated
    # settings. A production render depsgraph is not active, so the animated values never reach
    # the original, and a modifier on the gizmo replaces the evaluated mesh with one without them.
    propGroup = obj.original.data.evaluated_get(geomExporter.dg).vray.GeomEnmesh
    pluginDesc.vrayPropGroup = propGroup

    # In steps, V-Ray takes random_rotation as their number. Given in radians, as the export takes
    # an explicit value in the units of the UI and turns it into degrees.
    if propGroup.use_rotation_step:
        pluginDesc.setAttribute("random_rotation", math.radians(propGroup.rotation_steps))

    # The tiling modes that size the tiles in the scene come down to repeats per UV unit of the
    # surface. Without UVs to measure, rep_u and rep_v are exported as they are.
    if ((tileSize := getTileWorldSize(obj, propGroup)) is not None) \
            and (lengths := _getSurfaceUVLengths(geomExporter, surfaceObj, surfaceMatrix, sourceGeom.name,
                                                 propGroup.map_channel_name)) is not None:
        repU, repV = getTileRepeats(lengths, tileSize)
        pluginDesc.setAttribute("rep_u", repU)
        pluginDesc.setAttribute("rep_v", repV)

    # The 'vray_channel_id_N' UV maps of a V-Ray Proxy name no channel of its file.
    setUVSetAttrs(pluginDesc, propGroup.map_channel_name, nameAttr='map_channel_name', channelAttr='map_channel')

    # V-Ray brings the reference geometry into gizmo space before cropping it, so the gizmo
    # transform is a world-space one. Its scale is applied separately from its rotation.
    loc, rot, scale = obj.matrix_world.decompose()
    pluginDesc.setAttribute("gizmo_center", loc)
    pluginDesc.setAttribute("gizmo_rotate", rot.to_matrix())
    pluginDesc.setAttribute("gizmo_scale", mathutils.Matrix.Diagonal(scale))

    # The source geometry may be exported after the enmesh, so link it only after the whole
    # scene is out. 'None' keeps the generic export from writing an empty value first.
    pluginDesc.setAttribute("source_mesh", None)
    geomExporter.registerReferencedPluginParam(pluginName, "source_mesh", sourceGeom)

    export_utils.exportPlugin(geomExporter, pluginDesc)
    geomExporter.objTracker.trackPlugin(getObjTrackId(obj), pluginName)


def _exportEnmeshTiling(geomExporter, obj: bpy.types.Object, pluginName: str, nodeName: str, sourceGeom: AttrPlugin,
                        refNodes: list[AttrPlugin], surfaceObj: bpy.types.Object, isVisible: bool,
                        instance: bpy.types.DepsgraphObjectInstance = None):
    """ Export the GeomEnmesh of enmesh 'obj' tiling over 'sourceGeom', the mesh of 'surfaceObj', and the
        Node rendering it. 'instance' is set for a Node placed by the enmesh's GeomInstancer, which is
        never shown on its own.
    """
    # An instanced mesh is tiled once for all of its instances, so its tiles are sized for one of
    # them, the instance given. The source object is often hidden, see ExporterContext.getWorldMatrix().
    surfaceMatrix = instance.matrix_world if (instance is not None) else geomExporter.getWorldMatrix(surfaceObj)
    _exportEnmeshGeom(geomExporter, obj, pluginName, sourceGeom, refNodes, surfaceObj, surfaceMatrix)

    nodeDesc = PluginDesc(nodeName, "Node")
    nodeDesc.setAttribute("geometry", AttrPlugin(pluginName))
    nodeDesc.setAttribute("visible", isVisible)

    # The tiled geometry lives in the space of the surface it covers. The instancer supplies the
    # whole transform of each instance.
    transform = mathutils.Matrix() if (instance is not None) else surfaceMatrix

    if tools.isObjectVrayProxy(surfaceObj):
        # A proxy's file geometry is placed at its preview mesh, as for its own Node, see exportNodePlugin().
        transform = transform @ getProxyPreviewAppliedTransform(surfaceObj, fromOriginal=(instance is None))

    objTracker = geomExporter.objTracker

    # The tiled geometry is shaded like the surface it covers unless
    # the enmesh object has a material of its own.
    if any(s.material for s in obj.material_slots):
        fillNodePluginDesc(geomExporter, obj, nodeDesc, transform, objTracker)
    else:
        fillNodePluginDesc(geomExporter, obj, nodeDesc, transform, objTracker, instance=instance, mtlObj=surfaceObj)

    # As for meshes, see GeometryExporter._exportMeshObject().
    nodeDesc.setAttribute("objectID", obj.vray.VRayObjectProperties.objectID)

    export_utils.exportPlugin(geomExporter, nodeDesc)
    objTracker.trackPlugin(getObjTrackId(obj), nodeName, isInstanced=(instance is not None))
    geomExporter.exportNodeObjProperties(obj, nodeName)


def _syncEnmeshInstancing(geomExporter, obj: bpy.types.Object, sourceObj: bpy.types.Object | None):
    """ Hand enmesh 'obj' over to the instance pass if its source object instances meshes,
        otherwise drop what that pass built for it previously.
    """
    objTrackId = getObjTrackId(obj)
    persistedState = geomExporter.persistedState
    instancingEnmeshSources = persistedState.instancingEnmeshSources

    if (sourceObj is not None) and (getObjTrackId(sourceObj) in geomExporter.activeInstancers):
        instancingEnmeshSources[objTrackId] = getObjTrackId(sourceObj)
        persistedState.requestedEnmeshRetiles.add(objTrackId)
    elif instancingEnmeshSources.pop(objTrackId, None) is not None:
        removeEnmeshInstancing(geomExporter, obj)


def _hasOwnEnmeshSurface(geomExporter, evalSourceObj: bpy.types.Object):
    """ True if the source object of an enmesh renders a surface of its own. An object whose
        geometry nodes output only instances has an empty mesh, an instancer may be set not to
        render its own mesh, and a curve or text without bevel, extrusion or fill has no faces.
    """
    if (not tools.isEnmeshSurfaceObject(evalSourceObj)) or geomExporter.isInstancerVisibilityDisabled(evalSourceObj):
        return False

    if tools.isObjectVrayProxy(evalSourceObj):
        # As GeometryExporter._exportVrayProxy(), which exports no GeomMeshFile without the anchor
        # vertices of the preview. Its faces do not matter, the file's are tiled over.
        return len(evalSourceObj.data.vertices) >= 4

    if evalSourceObj.type == 'MESH':
        return len(evalSourceObj.data.polygons) > 0

    # Without faces no geometry plugin is exported, and V-Ray would keep tiling over the previous
    # source_mesh. Read from the evaluated geometry: to_mesh() here could free a temporary mesh
    # that is still being exported. The geometry set owns its mesh, so it has to outlive the read.
    if (geometry := getEvaluatedGeometry(evalSourceObj)) is None:
        # Hidden from render, so its geometry is not evaluated. Its export reads the original.
        return True

    return (geometry.mesh is not None) and (len(geometry.mesh.polygons) > 0)
