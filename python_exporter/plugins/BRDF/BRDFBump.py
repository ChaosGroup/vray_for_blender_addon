# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

from vray_blender.lib import export_utils, plugin_utils
from vray_blender.lib.names import Names
from vray_blender.lib.defs import AttrPlugin, ExporterContext, NodeContext, PluginDesc
from vray_blender.exporting import node_export as commonNodesExport
from vray_blender.exporting.tools import MAPPING_TYPE_TO_UVW_PLUGIN, getInputSocketByAttr, getFarNodeLink
from vray_blender.exporting.node_exporters.uvw_node_export import setUVSetAttrs
from vray_blender.nodes.tools import isVrayNode
from vray_blender.nodes.utils import getVrayPropGroup

plugin_utils.loadPluginOnModule(globals(), __name__)

# BRDFBump::map_type value for a normal map in tangent space
_MAP_TYPE_NORMAL_TANGENT = '1'

_NORMAL_UVWGEN = 'normal_uvwgen'


def exportTreeNode(nodeCtx: NodeContext):
    node = nodeCtx.node

    pluginName = Names.treeNode(nodeCtx)
    pluginDesc = PluginDesc(pluginName, 'BRDFBump')

    commonNodesExport.exportNodeTree(nodeCtx, pluginDesc)

    # V-Ray needs the UVW generator of the normal map only to build the tangent space. Without it,
    # it falls back to the default mapping channel of the surface. The attribute is always set,
    # so that an empty value resets a previously exported one during interactive rendering.
    normalUVWGen = AttrPlugin()
    if node.BRDFBump.map_type == _MAP_TYPE_NORMAL_TANGENT:
        if uvSet := _getNormalMapUVSet(nodeCtx, getInputSocketByAttr(node, "bump_tex_color")):
            normalUVWGen = _exportNormalUVWGen(nodeCtx, *uvSet)
    pluginDesc.setAttribute(_NORMAL_UVWGEN, normalUVWGen)

    return commonNodesExport.exportPluginWithStats(nodeCtx, pluginDesc)


def exportCustom(ctx: ExporterContext, pluginDesc: PluginDesc):
    plugin = export_utils.exportPluginCommon(ctx, pluginDesc)

    # 'normal_uvwgen' stays in 'excluded_parameters' so that no node socket is created for it,
    # which also keeps the regular export from sending it. Send the value set by exportTreeNode.
    if (normalUVWGen := pluginDesc.getAttribute(_NORMAL_UVWGEN)) is not None:
        plugin_utils.updateValue(ctx.renderer, pluginDesc.name, _NORMAL_UVWGEN, normalUVWGen)

    return plugin


def _getNormalMapUVSet(nodeCtx: NodeContext, sockNormal) -> tuple[str, int] | None:
    """ Return the (uv_set_name, uvw_channel) of the mapping of the texture connected to the normal
        map socket, or None if the texture uses the default UV channel or its mapping is not
        UV-based. Only the directly connected texture is considered, the same as in V-Ray for Maya.
    """
    if not (sockNormal and (texLink := getFarNodeLink(sockNormal))):
        return None

    texNode = texLink.from_node
    if isVrayNode(texNode):
        sockUVW = getInputSocketByAttr(texNode, 'uvwgen')
    elif texNode.bl_idname.startswith('ShaderNodeTex'):
        # Cycles textures take their coordinates from the 'Vector' input
        sockUVW = texNode.inputs.get('Vector')
    else:
        return None

    return _getMappingUVSet(nodeCtx, sockUVW, texLink.groupPath) if sockUVW else None


def _getMappingUVSet(nodeCtx: NodeContext, sockUVW, groupPath: tuple) -> tuple[str, int] | None:
    """ Return the (uv_set_name, uvw_channel) selected by the mapping node connected to sockUVW, or
        None if the socket is not linked or the mapping is not UV-based.

        @param groupPath - the group instance path of the node which owns sockUVW
    """
    # Resolve the link from the group instance of the socket's node, as the export does
    with nodeCtx.pushGroupPath(groupPath):
        if not (uvwLink := getFarNodeLink(sockUVW)):
            # The default mapping, which is also V-Ray's fallback
            return None

    uvwNode = uvwLink.from_node
    match uvwNode.bl_idname:
        case 'VRayNodeUVWMapping':
            if uvwNode.mapping_node_type != 'UV':
                return None
            propGroup = getattr(uvwNode, MAPPING_TYPE_TO_UVW_PLUGIN[uvwNode.mapping_node_type])
        case 'VRayNodeUVWGenRandomizer' | 'ShaderNodeMapping':
            # These only transform the coordinates of their input mapping, which does not affect
            # the tangents. Take the UV set from the input.
            sockInput = uvwNode.inputs['Input' if isVrayNode(uvwNode) else 'Vector']
            return _getMappingUVSet(nodeCtx, sockInput, uvwLink.groupPath)
        case 'ShaderNodeUVMap':
            return (uvwNode.uv_map, -1) if uvwNode.uv_map else None
        case _:
            propGroup = getVrayPropGroup(uvwNode)

    uvSetName = getattr(propGroup, 'uv_set_name', '')
    uvwChannel = getattr(propGroup, 'uvw_channel', -1)

    if (not uvSetName) and (uvwChannel == -1):
        return None

    return uvSetName, uvwChannel


def _exportNormalUVWGen(nodeCtx: NodeContext, uvSetName: str, uvwChannel: int) -> AttrPlugin:
    """ Export a UVW generator with identity transformations which only selects the UV channel of
        the normal map, as recommended by the BRDFBump plugin documentation.

        UVWGenChannel cannot select a UV layer by name, so a UVWGenMayaPlace2dTexture with its
        default (identity) placement is used, the same as for the Cycles Normal Map node.
    """
    uvwDesc = PluginDesc(Names.nextVirtualNode(nodeCtx, 'UVWGenMayaPlace2dTexture'), 'UVWGenMayaPlace2dTexture')
    uvwDesc.setAttribute('uvw_channel', uvwChannel)

    # May override uvw_channel for the 'vray_channel_id_N' UV layers
    setUVSetAttrs(uvwDesc, uvSetName)

    return commonNodesExport.exportPluginWithStats(nodeCtx, uvwDesc)
