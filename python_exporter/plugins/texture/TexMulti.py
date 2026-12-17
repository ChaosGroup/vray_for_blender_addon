# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later


import bpy
import mathutils
import os

from vray_blender.exporting import node_export as commonNodesExport
from vray_blender.exporting.tools import getFarNodeLink, getInputSocketByAttr, getInputSocketByName
from vray_blender.lib import plugin_utils
from vray_blender.lib.defs import  PluginDesc, NodeContext
from vray_blender.lib.names import Names
from vray_blender.lib.image_utils import getVRayImageFormatFilter, VRAY_IMAGE_FORMATS_LIST
from vray_blender.lib.path_utils import tryGetRelativePath
from vray_blender.nodes.operators.sockets import VRayNodeAddCustomSocket, VRayNodeDelCustomSocket
from vray_blender.nodes.sockets import addInput, RGBA_SOCKET_COLOR, VRaySocketColorMult, moveExtendSocketToBottom
from vray_blender.nodes.utils import selectedObjectTagUpdate, getUpdateCallbackPropertyContext, getNodeOfPropGroup, createNode, DisableAutoConnect
from vray_blender.nodes.tools import deselectNodes
from vray_blender.nodes.group.utils import VRAY_GROUP_TREE_TYPE, VRAY_GROUP_NODE_TYPE
from vray_blender.nodes.group.node import syncGroupNodeSockets
from vray_blender.plugins.templates.common import VRAY_OT_simple_button
from vray_blender.lib.mixin import VRayOperatorBase

plugin_utils.loadPluginOnModule(globals(), __name__)


_PLUGIN_TYPE = 'TexMulti'
_TEX_SOCKET_PREFIX = 'Texture '

_MODE_COLOR_ID = '30'
_MODE_RANDOM = '12'


class VRaySocketTexMulti(VRaySocketColorMult):
    bl_idname = 'VRaySocketTexMulti'
    bl_label  = 'TexMulti Socket'

    id: bpy.props.IntProperty(
        name = "ID",
        description = "For modes that use IDs, specifies the ID that corresponds to each texture",
        min = 0,
        update = selectedObjectTagUpdate
    )

    random_weight: bpy.props.IntProperty(
        name        = "Probability",
        description = "In random mode, the weight of the texture. Its chance of being picked is its weight divided by the sum of all weights",
        subtype     = 'PERCENTAGE',
        default     = 100,
        min         = 0,
        soft_max    = 100,
        update      = selectedObjectTagUpdate
    )

    use: bpy.props.BoolProperty(
        name        = "Use",
        description = "Enables the sub-texture for rendering",
        default     = True,
        update = selectedObjectTagUpdate
    )

    def draw_impl(self, context, layout, node, text):
        split = layout.split(factor=0.6)
        left = split.column()
        left.enabled = self.use

        texSplit = left.split(factor=0.6)
        if self.hasActiveFarLink():
            texSplit.prop(self, 'multiplier', text='')
        elif type(self.value) is mathutils.Color:
            texSplit.label(text=self.name)
        texSplit.prop(self, 'value', text='')

        row = split.row(align=True)
        row.alignment = 'RIGHT'

        col2 = row.column()
        col2.enabled = self.use
        col2.prop(self, 'random_weight' if node.TexMulti.mode == _MODE_RANDOM else 'id', text='')
        row.separator(factor=1)
        col3 = row.column()
        col3.prop(self, 'use', text='')


    @classmethod
    def draw_color_simple(cls):
        return RGBA_SOCKET_COLOR

    def hasActiveFarLink(self, nearLink=None):
        return self.use and super().hasActiveFarLink(nearLink)

    def getFarLink(self, nearLink=None):
        return super().getFarLink(nearLink) if self.use else None

    def copy(self, dest):
        dest.id = self.id
        dest.random_weight = self.random_weight
        dest.use = self.use
        super().copy(dest)


class VRAY_OT_node_texmulti_socket_add(VRayNodeAddCustomSocket, VRayOperatorBase):
    bl_idname      = 'vray.node_texmulti_socket_add'
    bl_label       = "Add Texture Socket"
    bl_description = "Add Texture socket"
    bl_options     = {'INTERNAL', 'UNDO'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.vray_socket_type = 'VRaySocketTexMulti'
        self.vray_socket_name = 'Texture'


    def execute(self, context: bpy.types.Context):
        selectedObjectTagUpdate(self, context)
        node = context.node

        humanIndex = len(_getTexSockets(node)) + 1
        newSock = addInput(node, 'VRaySocketTexMulti', _getTexSockName(humanIndex))
        newSock.id = max([s.id for s in _getTexSockets(node)] + [0]) + 1

        # Move the extend socket to the end
        moveExtendSocketToBottom(node)

        return {'FINISHED'}


class VRAY_OT_node_texmulti_socket_del(VRayNodeDelCustomSocket, VRayOperatorBase):
    bl_idname      = 'vray.node_texmulti_socket_del'
    bl_label       = "Remove Texture Socket"
    bl_description = "Removes Texure socket (only not linked sockets will be removed)"
    bl_options     = {'INTERNAL', 'UNDO'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.vray_socket_type = 'VRaySocketTexMulti'
        self.vray_socket_name = 'Texture'

    def execute(self, context: bpy.types.Context):
        res = VRayNodeDelCustomSocket.execute(self, context)
        if res == {'FINISHED'}:
            selectedObjectTagUpdate(self, context)
        return res


class VRAY_OT_node_texmulti_add_from_folder(VRayOperatorBase):
    bl_idname      = 'vray.node_texmulti_add_from_folder'
    bl_label       = "Add Textures"
    bl_description = "Add textures from a folder"
    bl_options     = { 'INTERNAL', 'UNDO' }

    directory: bpy.props.StringProperty(subtype='DIR_PATH', options={'SKIP_SAVE', 'HIDDEN'})
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement, options={'SKIP_SAVE', 'HIDDEN'})
    filter_glob: bpy.props.StringProperty(default=getVRayImageFormatFilter(), options={'HIDDEN'})
    relative: bpy.props.BoolProperty(name="Relative Path", default=True)

    wrap_mode: bpy.props.EnumProperty(
        name="Grouping",
        description="How to organize the loaded texture nodes",
        items=[
            ('NONE',  "None",  "Leave texture nodes loose in the tree"),
            ('FRAME', "Frame", "Wrap the texture nodes in a Frame called 'Textures'"),
            ('GROUP', "Group", "Wrap the texture nodes in a Node Group"),
        ],
        default='FRAME',
    )

    node_name: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'relative')
        layout.prop(self, 'wrap_mode')

    def execute(self, context):
        if not context.space_data or context.space_data.type != 'NODE_EDITOR':
            return {'CANCELLED'}
        ntree = context.space_data.edit_tree
        if not ntree:
            return {'CANCELLED'}

        node = ntree.nodes.get(self.node_name)
        if not node or not node.bl_idname == 'VRayNodeTexMulti':
            return {'CANCELLED'}

        if not os.path.isdir(self.directory):
            return {'CANCELLED'}

        files = [f.name for f in self.files if f.name.lower().endswith(VRAY_IMAGE_FORMATS_LIST)]
        files.sort()

        if not files:
            self.report({'ERROR'}, 'No valid images selected')
            return {'CANCELLED'}

        deselectNodes(ntree)

        # In GROUP mode, image nodes live inside a new group tree.
        # The group node sits in the parent tree and feeds TexMulti.
        groupNode = None
        groupTree = None
        groupOutputNode = None
        targetTree = ntree
        if self.wrap_mode == 'GROUP':
            groupTree = bpy.data.node_groups.new("Textures", VRAY_GROUP_TREE_TYPE)
            groupTree.vray.tree_type = 'GROUP'
            groupInputNode = groupTree.nodes.new('NodeGroupInput')
            groupOutputNode = groupTree.nodes.new('NodeGroupOutput')
            groupInputNode.location  = (-700, 0)
            groupOutputNode.location = (250, 0)

            groupNode = ntree.nodes.new(VRAY_GROUP_NODE_TYPE)
            groupNode.node_tree = groupTree
            groupNode.location = (node.location.x - 400, node.location.y)
            groupNode.width = 230
            targetTree = groupTree

        with DisableAutoConnect():
            # Clear existing non-linked texture sockets
            texSockets = _getTexSockets(node)
            for s in reversed(texSockets):
                if not s.is_linked:
                    node.inputs.remove(s)

            startIndex = len(_getTexSockets(node))

            createdImageNodes = []
            createdTexSockets = []
            for i, file in enumerate(files):
                filename = bpy.path.basename(file)
                filepath = os.path.join(self.directory, filename)
                filepath = bpy.path.abspath(filepath)
                if not os.path.exists(filepath):
                    continue

                imageNode = createNode(targetTree, "VRayNodeMetaImageTexture")
                imageNode.label = filename

                imageBlockName = bpy.path.display_name_from_filepath(filepath)
                if self.relative:
                    relativePath = tryGetRelativePath(filepath)
                    filepath = relativePath if relativePath is not None else filepath
                image = bpy.data.images.load(filepath, check_existing=True)
                imageNode.texture.image = image
                imageNode.texture.image.name = imageBlockName

                humanIndex = startIndex + i + 1
                sockName = _getTexSockName(humanIndex)
                newSock = addInput(node, 'VRaySocketTexMulti', sockName)
                newSock.id = humanIndex
                createdTexSockets.append(newSock)

                if self.wrap_mode == 'GROUP':
                    # Add an OUTPUT interface socket named by filename (without
                    # extension) and wire image.Color into the newly-added
                    # GroupOutput input (which lives just before __extend__).
                    sockLabel = os.path.splitext(filename)[0] or filename
                    groupTree.interface.new_socket(
                        name=sockLabel, in_out='OUTPUT', socket_type='NodeSocketColor'
                    )
                    groupTree.links.new(imageNode.outputs['Color'], groupOutputNode.inputs[-2])
                    imageNode.location.x = -400
                    imageNode.location.y = -(i * 300)
                else:
                    ntree.links.new(imageNode.outputs['Color'], newSock)
                    imageNode.location.x = node.location.x - 400
                    imageNode.location.y = node.location.y - (i * 300)

                createdImageNodes.append(imageNode)

            if self.wrap_mode == 'FRAME' and createdImageNodes:
                frameNode = ntree.nodes.new('NodeFrame')
                frameNode.label = 'Textures'
                for n in createdImageNodes:
                    n.parent = frameNode

            if self.wrap_mode == 'GROUP' and createdImageNodes:
                # Build the exterior sockets on the group node from the interface
                # we just populated, then wire each one to the matching TexMulti
                # texture socket.
                syncGroupNodeSockets(groupNode)
                for i, texSock in enumerate(createdTexSockets):
                    if i < len(groupNode.outputs):
                        ntree.links.new(groupNode.outputs[i], texSock)

        selectedObjectTagUpdate(node, context)

        return {'FINISHED'}


def nodeRegister():
    """ Register additional member-functions on the node class """

    return {
        'onRemoveTexture' : onRemoveTexture
    }

def addTexMultiExtendSocket(node):
    sockExtend = addInput(node, 'VRaySocketExtend', "")
    sockExtend.add_operator = 'vray.node_texmulti_socket_add'
    sockExtend.del_operator = 'vray.node_texmulti_socket_del'

def _applyDefaultTexSocketValues(texSockets):
    """ Set each tex socket to its creation-time default: its ID and a shade of grey from a gradient
        spread across the sockets. Shared by nodeInit and nodeReset. """
    total = len(texSockets) or 1
    for i, texSock in enumerate(texSockets):
        texSock.id = i + 1
        clr = 1.0 - (1.0 / total) * i
        texSock.value = mathutils.Color((clr, clr, clr))


def nodeInit(node: bpy.types.Node):
    DEFAULT_SOCKETS = 5

    for i in range(DEFAULT_SOCKETS):
        addInput(node, 'VRaySocketTexMulti', _getTexSockName(i + 1))
    _applyDefaultTexSocketValues(_getTexSockets(node))

    addTexMultiExtendSocket(node)
    getInputSocketByAttr(node, 'id_gen_tex').hide = (node.TexMulti.mode != _MODE_COLOR_ID)


def nodeReset(node: bpy.types.Node):
    """ Re-apply the creation-time values to the existing tex sockets (count preserved). """
    _applyDefaultTexSocketValues(_getTexSockets(node))


def nodeInsertLink(link: bpy.types.NodeLink):
    node = link.to_node
    if link.to_socket.bl_idname == 'VRaySocketExtend':
        from_socket = link.from_socket
        ntree = node.id_data

        humanIndex = len(_getTexSockets(node)) + 1
        newSock = addInput(node, 'VRaySocketTexMulti', _getTexSockName(humanIndex))
        newSock.id = max([s.id for s in _getTexSockets(node)] + [0]) + 1

        # Move the extend socket to the end
        moveExtendSocketToBottom(node)

        # Update the link to use the new socket by creating a new link and removing the old one
        ntree.links.new(from_socket, newSock)
        ntree.links.remove(link)


def nodeDraw(context: bpy.types.Context, layout: bpy.types.UILayout, node: bpy.types.Node):
    split = layout.split()
    row = split.row(align=True)
    row.operator('vray.node_texmulti_socket_add', icon="ADD", text="Add Texture")
    row.operator('vray.node_texmulti_socket_del', icon="REMOVE", text="")
    op = row.operator('vray.node_texmulti_add_from_folder', icon='FILE_FOLDER', text='')
    op.node_name = node.name

    layout.separator()


def widgetDrawTexMap(context, layout, propGroup, widgetAttr):
    node = getNodeOfPropGroup(propGroup)

    row = layout.row(align=True)
    row.operator('vray.node_texmulti_socket_add', icon="ADD", text="Add Texture")
    op = row.operator('vray.node_texmulti_add_from_folder', icon='FILE_FOLDER', text='')
    op.node_name = node.name

    layout.separator()
    panel = layout

    for i, s in enumerate(_getTexSockets(node)):
        row = panel.row(align=True, heading=_getTexSockName(i + 1))
        row.use_property_decorate = False
        row.prop(s, 'use', text='')
        sub = row.row(align=True)
        sub.enabled = s.use
        sub.prop(s, 'value', text='')
        if s.hasActiveFarLink():
            sub.prop(s, 'multiplier', text='')
        sub.prop(s, 'random_weight' if node.TexMulti.mode == _MODE_RANDOM else 'id', text='')
        VRAY_OT_simple_button.create(row, '', 'Remove the texture from the list', node, 'onRemoveTexture', selectorID=str(i+1), icon='X')


def exportTreeNode(nodeCtx: NodeContext):
    node = nodeCtx.node

    pluginDesc = PluginDesc(Names.nextVirtualNode(nodeCtx, _PLUGIN_TYPE), _PLUGIN_TYPE)
    pluginDesc.vrayPropGroup = node.TexMulti

    textures = []
    textureIDs = []
    randomWeights = []

    for sock in _getTexSockets(node):
        if not sock.use:
            continue

        textures.append(_exportTexSocket(nodeCtx, sock))
        textureIDs.append(sock.id)
        randomWeights.append(float(sock.random_weight))

    if textures:
        pluginDesc.setAttribute('textures_list', textures)
        pluginDesc.setAttribute('ids_list', textureIDs)
        pluginDesc.setAttribute('random_weights', randomWeights)
    else:
        pluginDesc.resetAttribute('textures_list')
        pluginDesc.resetAttribute('ids_list')
        pluginDesc.resetAttribute('random_weights')

    pluginDesc.setAttribute('random_mode', _getRandomMode(node))

    commonNodesExport.exportNodeTree(nodeCtx, pluginDesc, skippedSockets=[])

    if (node.TexMulti.mode == _MODE_COLOR_ID) and not _isSwitchIdTexLinked(node):
        # Set after exportNodeTree() so the override wins over the socket's own (default 0.0) export.
        _setConstantSwitchIdAttrs(pluginDesc, node)

    return commonNodesExport.exportPluginWithStats(nodeCtx, pluginDesc)


def onUpdateMode(src, context: bpy.types.Context, attrName: str):
    """ Update handler for the 'mode' property """
    propGroup = src
    propContext = getUpdateCallbackPropertyContext(propGroup, _PLUGIN_TYPE)

    getInputSocketByAttr(propContext.node, 'id_gen_tex').hide = (propGroup.mode != _MODE_COLOR_ID)


def onRemoveTexture(node: bpy.types.Node, context: bpy.types.Context, selectorID: str):
    """ Callback for the 'Remove' button in individual texture properties """
    sockID = int(selectorID)

    texSockets = [s for s in node.inputs if s.bl_idname == 'VRaySocketTexMulti']

    assert sockID <= len(texSockets), f"Invalid texture socket ID: {sockID}"

    sock = getInputSocketByName(node, _getTexSockName(sockID))
    node.inputs.remove(sock)

    # Renumber the remaining sockets
    for s in texSockets[sockID:]:
        s.name = _getTexSockName(sockID)
        sockID += 1

    selectedObjectTagUpdate(node, context)


def _exportTexSocket(nodeCtx: NodeContext, sock: bpy.types.NodeSocket):
    """ Export the texture connected to a color socket, or the color set to the socket
        if it is not connected.

        Returns:
        AttrPlugin - the exported texture plugin
    """
    if nodeLink := getFarNodeLink(sock):
        return commonNodesExport.exportSocketLink(nodeCtx, nodeLink)

    # The socket is not connected, export a color wrapped in a TexCombineColor plugin.
    return commonNodesExport._exportCombineTexture(nodeCtx, sock.value, None, 1, asFloat=False)


def _isSwitchIdTexLinked(node: bpy.types.Node) -> bool:
    """ True if a texture is connected to the 'Switch ID Texture' (id_gen_tex) socket """
    if node is None:
        return False
    texSock = getInputSocketByAttr(node, 'id_gen_tex')
    return (texSock is not None) and texSock.hasActiveFarLink()


def switchIdActive(propGroup, node: bpy.types.Node) -> bool:
    """ 'Switch ID' is only editable while no texture feeds 'Switch ID Texture'. """
    if node is None:
        return True
    return not _isSwitchIdTexLinked(node)


def idGenTexParamsActive(propGroup, node: bpy.types.Node) -> bool:
    """ 'Round Mode'/'Interpolate' only apply while 'Switch ID Texture' is linked. """
    if node is None:
        return False
    return _isSwitchIdTexLinked(node)


def loopTexturesActive(propGroup, node: bpy.types.Node) -> bool:
    """ Disabled for 'Random by Composite Key' (existing rule), and additionally for
        'Color ID' while its Switch ID Texture socket is unlinked (a constant switch ID
        selects one texture; looping does not apply).
    """
    if propGroup.mode == '12':
        return False
    if (propGroup.mode == _MODE_COLOR_ID) and not _isSwitchIdTexLinked(node):
        return False
    return True


def _setConstantSwitchIdAttrs(pluginDesc: PluginDesc, node: bpy.types.Node):
    """ Fill in Color ID mode setttings when manual Switch ID is active. """
    pluginDesc.setAttributes({
        'id_gen_tex'            : float(node.TexMulti.switch_id),

        # A manually typed ID selects a texture by its exact ID. 
        'id_gen_tex_round_mode' : '0', # Round Nearest
        'interpolate'           : False
    })


def _getRandomMode(node):
    propNames = {
        'random_mode_node_handle'       : 1,
        'random_mode_render_id'         : 2,
        'random_mode_node_name'         : 4,
        'random_mode_particle_id'       : 8,
        'random_mode_instance_id'       : 16,
        'random_mode_polygon_selection' : 32,
        'random_mode_object_id'         : 64,
        'random_mode_mesh_element'      : 128,
        'random_mode_user_attribute'    : 256,
        'random_mode_scene_name'        : 512
    }

    result = 0
    for attrName, id in propNames.items():
        result |= id if getattr(node.TexMulti, attrName) else 0

    return result


def _getTexSockets(node: bpy.types.Node):
    return [s for s in node.inputs if s.bl_idname == 'VRaySocketTexMulti']


def _getTexSockName(id: int):
    return f"{_TEX_SOCKET_PREFIX}{id}"


def getRegClasses():
    return (
        VRaySocketTexMulti,
        VRAY_OT_node_texmulti_socket_add,
        VRAY_OT_node_texmulti_socket_del,
        VRAY_OT_node_texmulti_add_from_folder,
    )


def register():
    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)


def unregister():
    for regClass in reversed(getRegClasses()):
        bpy.utils.unregister_class(regClass)




