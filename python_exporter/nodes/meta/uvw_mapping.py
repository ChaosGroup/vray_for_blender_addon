# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
from vray_blender import plugins
from vray_blender.exporting.update_tracker import UpdateTracker
from vray_blender.lib import draw_utils
from vray_blender.ui import classes

from vray_blender.lib.mixin import VRayNodeBase
from vray_blender.lib.names import syncObjectUniqueName
from vray_blender.nodes import utils as NodeUtils, sockets as SocketUtils, links as NodeLinks

def _getMappingPluginType(self: bpy.types.Node):
    match self.mapping_node_type:
        case 'UV':
            return 'UVWGenMayaPlace2dTexture'
        case 'PROJECTION':
            return 'UVWGenProjection'
        case 'OBJECT':
            return 'UVWGenObject'
        case 'ENVIRONMENT':
            return 'UVWGenEnvironment'

    assert False, f"Invalid UVW mapping type: {self.mapping_node_type}"


def _addMappingInputSockets(self: bpy.types.Node):

    mappingPluginType = _getMappingPluginType(self)
    if mappingPluginType:
        NodeUtils.addInputs(self, plugins.PLUGIN_MODULES[mappingPluginType])
    else:
        SocketUtils.addInput(self, 'VRaySocketCoords', "Mapping")


def _mappingTypeUpdate(self: bpy.types.Node, context: bpy.types.Context):

    # Inputs the new mapping type shares with the old one (e.g. uvw_transform) are relinked below
    linkSources = {sock.vray_attr: sock.links[0].from_socket for sock in self.inputs if sock.is_linked}

    for sock in self.inputs:
        self.inputs.remove(sock)

    # Order is important. Set plugin type first, as sockets will be added for the currently
    _addMappingInputSockets(self)
    self.vray_plugin = _getMappingPluginType(self)

    for sock in self.inputs:
        if fromSocket := linkSources.get(sock.vray_attr):
            self.id_data.links.new(fromSocket, sock)

    # The node's plugin changed, which neither a property update nor a topology change reports
    from vray_blender.preview.thumbs import service as thumbService
    thumbService.invalidateNode(self)

    # Tag the parent nodetree as updated, because the effective topology of the tree has changed
    # when the node's underlying plugin has changed.
    if mtl := NodeUtils.findDataObjFromNode(bpy.data.materials, self):
        # Tag material node tree update
        UpdateTracker.tagMtlTopology(context, mtl)
    elif light := NodeUtils.findDataObjFromNode(bpy.data.lights, self):
        light.update_tag()
        self.id_data.update_tag()
    else:
        # Tag non-material node tree update
        self.id_data.update_tag()


class VRayNodeUVWMapping(VRayNodeBase):
    bl_idname = 'VRayNodeUVWMapping'
    bl_label  = 'V-Ray UVW Mapping'

    vray_type  : bpy.props.StringProperty(default='UVWGEN')
    vray_plugin: bpy.props.StringProperty(default='UVWGenMayaPlace2dTexture')
    # syncObjectUniqueName stamps parent_node_id on every listed propgroup, not just the active
    # mode's - without it an inactive mode's edits are attributed to the wrong node.
    vray_plugins_list = ["UVWGenMayaPlace2dTexture", "UVWGenProjection",
                         "UVWGenObject", "UVWGenEnvironment"]
    mapping_node_type: bpy.props.EnumProperty(
        name = "Mapping",
        items = (
            ('UV',         "UV",         "UV mapping"),
            ('PROJECTION', "Projection", "Generated mapping"),
            ('OBJECT',     "Object",     "Object mapping"),
            ('ENVIRONMENT',"Environment","Environment mapping")
        ),
        update = _mappingTypeUpdate,
        default = 'UV'
    )

    def init(self, context):
        SocketUtils.addOutput(self, 'VRaySocketCoords', "Mapping", 'uvwgen')
        _addMappingInputSockets(self)
        # This node has its own init instead of the generated vrayNodeInit, which is where a
        # plain node gets this call.
        syncObjectUniqueName(self, reset=True)
        NodeLinks.autoConnectSingleSocket(self)


    def draw_buttons(self, context, layout):
        box = layout.column()
        box.row().prop(self, 'mapping_node_type', expand=True)
        box.separator()

        mappingPluginType = _getMappingPluginType(self)
        mapPluginDesc = plugins.getPluginModule(mappingPluginType)

        if hasattr(mapPluginDesc, 'nodeDraw'):
            mapPluginDesc.nodeDraw(context, box, self)
        elif nodeWidgets := mapPluginDesc.Node.get('widgets'):
            mapPropGroup = getattr(self, mappingPluginType)
            uiPainter = draw_utils.UIPainter(context, mapPluginDesc, mapPropGroup, node = self)
            uiPainter.renderWidgets(box, nodeWidgets, True)


    def draw_buttons_ext(self, context, layout):
        box = layout.column()
        box.row().prop(self, 'mapping_node_type', expand=True)
        box.separator()

        mappingPluginType = _getMappingPluginType(self)
        mapPluginDesc = plugins.getPluginModule(mappingPluginType)

        if hasattr(mapPluginDesc, 'nodeDraw'):
            mapPluginDesc.nodeDraw(context, layout, self)

        classes.drawPluginUI(
            context,
            layout,
            getattr(self, mappingPluginType),
            mapPluginDesc,
            self
        )

    
def register():
    for pluginType in VRayNodeUVWMapping.vray_plugins_list:
        pluginDesc = plugins.PLUGIN_MODULES[pluginType]

        plugins.addAttributes(pluginDesc, VRayNodeUVWMapping)

    bpy.utils.register_class(VRayNodeUVWMapping)


def unregister():
    bpy.utils.unregister_class(VRayNodeUVWMapping)

