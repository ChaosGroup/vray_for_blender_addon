# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender import debug
from vray_blender.exporting.tools import getLinkedFromSocket
from vray_blender.exporting.plugin_tracker import getObjTrackId
from vray_blender.lib import export_utils, plugin_utils
from vray_blender.lib.defs import AttrPlugin, ExporterContext, PluginDesc
from vray_blender.lib.names import Names
from vray_blender.nodes.utils import getNodeByType, getObjectsFromSelector

plugin_utils.loadPluginOnModule(globals(), __name__)


def nodeUpdate(node: bpy.types.Node):
    if node.mute:
        node.mute = False


def getLightMeshGeometryObjects(ctx: ExporterContext, lightObj: bpy.types.Object):
    """ Resolve the geometry ('gizmo') objects attached to a mesh light.

        The gizmos may be selected either through a selector node connected to the 'Geometry' socket
        of the LightMesh node, or - when no such node is connected - through the object selector on
        the light's property page (which is stored on the node's property group when a tree is used).
    """
    propGroup = lightObj.data.vray.LightMesh

    if ntree := lightObj.data.node_tree:
        if lightNode := getNodeByType(ntree, 'VRayNodeLightMesh'):
            propGroup = lightNode.LightMesh
            if fromSock := getLinkedFromSocket(lightNode.inputs['Geometry']):

                linkedNode = fromSock.node
                if linkedNode.bl_idname not in ('VRayNodeSelectObject', 'VRayNodeMultiSelect'):
                    debug.printError(f"A non-selector node attached to 'Geometry' socket of {lightNode.name}.")
                    return []
                
                return getObjectsFromSelector(linkedNode, ctx.ctx)

    return propGroup.object_selector.getSelectedItems(ctx.ctx, 'objects')


def exportCustom(ctx: ExporterContext, pluginDesc: PluginDesc):
    # The LightMesh node allows either a single or a group object selector to be plugged into it.
    # This procedure will export one instance of LightMesh for each selected object and will
    # return a list of the exported plugins (instead of a single plugin)
    geomObjects: list[bpy.types.Object] = []  # A list of geometry objects attached to the same LightMesh
    exportedLights: list[AttrPlugin]   = []   # A list of the expored LightMesh plugins

    obj = ctx.objectContext.get()
    assert obj and obj.data.vray.light_type == 'MESH', "No LightMesh object in the current object context."

    if geomObjects := getLightMeshGeometryObjects(ctx, obj):
        baseName = pluginDesc.name

        # LightMesh plugin can only have one target geometry, so export one LightMesh plugin for each geometry
        for meshObj in geomObjects:
            # The LightMesh references the object's geometry plugin directly, so make sure the object
            # is exported even if it is invisible / disabled in renders.
            ctx.registerReferencedObject(meshObj)

            meshName = Names.objectData(meshObj)
            pluginDesc.name = getLightMeshPluginName(baseName, getObjTrackId(meshObj))

            pluginDesc.setAttributes({
                'geometry': AttrPlugin(meshName),
                'transform' : meshObj.matrix_world
            })

            if lightObj := ctx.objectContext.get():
                # The mesh object's user attributes and object color carry over, except those the light sets
                # itself. Set even when empty, as the plugin desc is shared by all meshes.
                lightUA = lightObj.vray.UserAttributes
                lightNames = {item.name for item in lightUA.user_attributes if item.use}
                meshAttrs = meshObj.vray.UserAttributes.getAsString(ctx.referencedUserAttrNames, lightNames)
                lightAttrs = lightUA.getAsString()
                pluginDesc.setAttribute('user_attributes', ";".join(filter(None, (meshAttrs, lightAttrs))))
            else:
                debug.printError(f"LightMesh {baseName} has no object context set. User attributes not exported.")

            exportedLights.append(export_utils.exportPluginCommon(ctx, pluginDesc))

    return exportedLights


def collectLightMeshInfo(exporterCtx: ExporterContext):
    """ Collect info about the visible and updated objects associated with LightMesh exports.

        LightMesh combines a light object and a geometry object, which are exported by LightExporter
        and GeometryExporter respectively. Both exporters need to know about the existing links in order
        to stay in sync about what is exported by each of them. This function will collect two lists
        of light/geometry object tuples - one for all currently visible in the scene, and one for
        which depsgraph updates have been generated.

        Returns:
        set[ActiveConnectedMeshInfo]: currently active mesh light gizmos
        set[UpdatedConnectedMeshInfo]: list of updated lights/gizmos
    """

    meshLightObjects = [o for o in exporterCtx.sceneObjects if (o.type == 'LIGHT') \
                    and (o.data.vray.light_type == 'MESH') and (getObjTrackId(o) in exporterCtx.visibleObjects)]

    return export_utils.collectConnectedMeshInfo(
        exporterCtx, meshLightObjects, 'LightMesh', 'Geometry', 'data.node_tree', 'VRayNodeLightMesh')


def getMeshLightGizmoChanges(exporterCtx: ExporterContext) -> tuple[set[int], set[int]]:
    """ Track ids of the gizmos (connected, disconnected) to/from mesh lights since the
        previous update.
    """
    prev, curr = exporterCtx.persistedState.activeMeshLightsInfo, exporterCtx.activeMeshLightsInfo
    return {i.gizmoObjTrackId for i in curr - prev}, {i.gizmoObjTrackId for i in prev - curr}


def getLightMeshPluginName(lightName: str, gizmoObjTrackId):
    return f"{lightName}_{gizmoObjTrackId}"