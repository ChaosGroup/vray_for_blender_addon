# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender.exporting import node_export as commonNodesExport
from vray_blender.lib import plugin_utils
from vray_blender.lib.defs import AttrPlugin, NodeContext, PluginDesc
from vray_blender.lib.names import Names
from vray_blender.lib.attribute_utils import getAttrDesc
from vray_blender.exporting.tools import MAPPING_TYPE_TO_UVW_PLUGIN, getInputSocketByAttr
from vray_blender.plugins import getPluginModule

# Flags for the different UVWGenRandomizer modes
UVWGenRandomizerModes = {
    "random_by_face" : 1,
    "random_by_render_id" : 2,
    "random_by_particle" : 4,
    "random_by_instance" : 8,
    "random_by_object_id" : 16,
    "random_by_node_handle" : 32,
    "random_by_node_name" : 64,
    "random_by_mesh_element" : 128,
    "random_by_uv_tile" : 256,
}


def exportDefaultUVWGenChannel(nodeCtx: NodeContext):
    """ Export a UVWGenChannel plugin with the default settings, or an object-space UVWGenProjection for volumes.

        @returns A newly exported plugin on the first invocation, a cached copy after that.
    """
    # Decals don't seem to work well with shared UVWGen plugins so each decal gets its own default...
    if isinstance(nodeCtx.rootObj, bpy.types.Object) and nodeCtx.rootObj.vray.isVRayDecal:
        uvwGenChannel = PluginDesc(f'defaultUVWGen_{Names.objectData(nodeCtx.rootObj)}', 'UVWGenChannel')
        uvwGenChannel.setAttribute('uvw_channel', -1)
        return commonNodesExport.exportPluginWithStats(nodeCtx, uvwGenChannel)

    # Volumes have no UVs, so their textures are mapped by the object-space position of the shaded point
    if nodeCtx.isVolume:
        if not (plugin := nodeCtx.exporterCtx.defaultPlugins.get('UVWGenProjection_volume')):
            uvwGenProjection = PluginDesc('defaultUVWGenProjection_volume', 'UVWGenProjection')
            uvwGenProjection.setAttribute('type', 15) # object
            uvwGenProjection.setAttribute('object_space', 1)
            plugin = commonNodesExport.exportPluginWithStats(nodeCtx, uvwGenProjection, False)
            nodeCtx.exporterCtx.defaultPlugins['UVWGenProjection_volume'] = plugin
        return plugin

    treeType = nodeCtx.ntree.vray.tree_type if nodeCtx.ntree else ''
    DEFAULT_PLUGIN_TYPE = f'UVWGenChannel_{treeType}'
    if not (plugin := nodeCtx.exporterCtx.defaultPlugins.get(DEFAULT_PLUGIN_TYPE)):
        uvwGenChannel = PluginDesc(f'defaultUVWGenChannel_{treeType}', 'UVWGenChannel')
        uvwGenChannel.setAttribute('uvw_channel', -1)
        plugin = commonNodesExport.exportPluginWithStats(nodeCtx, uvwGenChannel, False)
        nodeCtx.exporterCtx.defaultPlugins[DEFAULT_PLUGIN_TYPE] = plugin

    return plugin


def exportDefaultUVWGenEnvironment(nodeCtx: NodeContext):
    """ Export a UVWGenEnvironment plugin with the default settings.

        @returns A newly exported plugin on the first invocation, a cached copy after that.
    """
    DEFAULT_PLUGIN_TYPE = 'UVWGenEnvironment'

    isDomeLocked = len(nodeCtx.nodes) and nodeCtx.nodes[0].bl_idname == 'VRayNodeLightDome' \
        and getInputSocketByAttr(nodeCtx.nodes[0], 'dome_lock_texture').value

    if isDomeLocked or not (plugin := nodeCtx.exporterCtx.defaultPlugins.get(DEFAULT_PLUGIN_TYPE)):
        uvwGenEnv = PluginDesc('defaultUVWGenEnvironment', 'UVWGenEnvironment')

        assert len(nodeCtx.nodes), "This function should not be executed with NodeContext without nodes"

        if isDomeLocked:
            uvwGenEnv.name = f'defaultUVWGenEnvironment_{ Names.object(nodeCtx.rootObj) }'

            _, rotQuat, _ = nodeCtx.sceneObj.matrix_world.decompose()
            uvwGenEnv.setAttribute('uvw_matrix', rotQuat.inverted().to_matrix())

        uvwGenEnv.setAttribute('mapping_type', "spherical") # Spherical mapping


        plugin = commonNodesExport.exportPluginWithStats(nodeCtx, uvwGenEnv)
        if not isDomeLocked:
            nodeCtx.exporterCtx.defaultPlugins[DEFAULT_PLUGIN_TYPE] = plugin

    return plugin


def exportVRayNodeUVWGenRandomizer(nodeCtx: NodeContext):
    global UVWGenRandomizerModes

    node  = nodeCtx.node

    pluginName = Names.treeNode(nodeCtx)
    pluginDesc = PluginDesc(pluginName, 'UVWGenRandomizer')
    propGroup = node.UVWGenRandomizer

    commonNodesExport.exportNodeTree(nodeCtx, pluginDesc)

    # If the 'input' socket is not connected, export with the default mapping
    if not node.inputs['Input'].hasActiveFarLink():
        pluginDesc.setAttribute('input', exportDefaultUVWGenChannel(nodeCtx))

    # UVWGenRandomizer's 'mode' attribute is used as mask on which the first five bits
    # represent different modes.
    # In the UI they are shown as check boxes
    # and the code below fills the 'mode' mask based on their values.
    mode = 0
    for modeName, modeMask in UVWGenRandomizerModes.items():

        # Making sure that the checkbox for the given mode is checked
        # before setting the flag corresponding to it
        if getattr(propGroup, modeName):
            mode |= modeMask

    pluginDesc.setAttribute('mode', mode)
    pluginDesc.vrayPropGroup = propGroup
    return commonNodesExport.exportPluginWithStats(nodeCtx, pluginDesc)


def exportVRayNodeUVWMapping(nodeCtx: NodeContext):
    node = nodeCtx.node

    uvwPluginType = MAPPING_TYPE_TO_UVW_PLUGIN[node.mapping_node_type]
    uvwPluginName = Names.nextVirtualNode(nodeCtx, uvwPluginType)
    uvwPluginDesc = PluginDesc(uvwPluginName, uvwPluginType)
    uvwPluginDesc.vrayPropGroup = getattr(node, uvwPluginType)

    commonNodesExport.exportNodeTree(nodeCtx, uvwPluginDesc)

    # In some quite old scenes the mapping_type can be exported as an integer causes V-Ray to crash on MacOS.
    # So set spherical as default to ensure we always have a valid string mapping_type.
    if uvwPluginType == 'UVWGenEnvironment':
        pluginModule = getPluginModule('UVWGenEnvironment')
        mappingItems = getAttrDesc(pluginModule, 'mapping_type')['items']
        if uvwPluginDesc.getAttribute('mapping_type') not in [k[0] for k in mappingItems]:
            uvwPluginDesc.setAttribute('mapping_type', 'spherical', True)

    elif uvwPluginType == 'UVWGenMayaPlace2dTexture':
        setUVSetAttrs(uvwPluginDesc, getattr(node, uvwPluginType).uv_set_name)

    plugin = commonNodesExport.exportPluginWithStats(nodeCtx, uvwPluginDesc)

    # Link camera_view after the scene export, once ViewExporter has exported the RenderView.
    if uvwPluginType == 'UVWGenProjection' and uvwPluginDesc.vrayPropGroup.type == '8':
        camera = None if nodeCtx.exporterCtx.preview else uvwPluginDesc.vrayPropGroup.projection_camera.boundPropObj
        cameraView = AttrPlugin(Names.projectorView(camera)) if camera else AttrPlugin()
        nodeCtx.exporterCtx.registerReferencedPluginParam(plugin.name, 'camera_view', cameraView)

        # A picked camera projects with the scene's aspect ratio, not the viewport's in viewport IPR.
        plugin_utils.updateValue(nodeCtx.renderer, plugin.name, 'fittype', 1 if camera else 0)
        if camera:
            renderSettings = nodeCtx.exporterCtx.dg.scene.render
            plugin_utils.updateValue(nodeCtx.renderer, plugin.name, 'film_gate_w', float(renderSettings.resolution_x))
            plugin_utils.updateValue(nodeCtx.renderer, plugin.name, 'film_gate_h', float(renderSettings.resolution_y))

    return plugin


def setUVSetAttrs(uvwPluginDesc: PluginDesc, uvSetName: str, nameAttr='uv_set_name', channelAttr='uvw_channel'):
    """ Set the UV layer used by a UVWGenMayaPlace2dTexture plugin, or by the 'nameAttr' and
        'channelAttr' pair of another plugin.

        uvSetName holds a UV layer name selected via prop_search (e.g. 'vray_channel_id_1').
        Convert it to an integer uvw_channel. The geometry exporter ensures 'vray_channel_id_N'
        UV layers are placed at map_channel position N, so the original channel ID is correct
        for both proxy objects and converted meshes.
    """
    uvwPluginDesc.setAttribute(nameAttr, uvSetName)

    if uvSetName.startswith('vray_channel_id_'):
        try:
            uvwPluginDesc.setAttribute(channelAttr, int(uvSetName[len('vray_channel_id_'):]))
            uvwPluginDesc.setAttribute(nameAttr, '')
        except ValueError:
            pass
