# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender.exporting.tools import removeOutputSocketLinks, getOutputSocketByAttr
from vray_blender.lib import plugin_utils
from vray_blender.lib.mixin import VRayOperatorBase
from vray_blender.nodes.utils import getNodeOfPropGroup


plugin_utils.loadPluginOnModule(globals(), __name__)


class VRAY_OT_node_texsampler_sockets(VRayOperatorBase):
    bl_idname      = 'vray.node_texsampler_sockets'
    bl_label       = "Add/Remove Sampler"
    bl_description = "Adds/removes the selected sampler"
    bl_options     = {'INTERNAL', 'UNDO'}

    isAdd: bpy.props.BoolProperty()

    @classmethod
    def poll(cls, context):
        return True

    def execute(self, context):
        node = context.node
        selectedSampler = node.TexSampler.samplers

        outSock = getOutputSocketByAttr(node, selectedSampler)
        outSock.hide = not self.isAdd
        outSock.enabled = self.isAdd

        if not self.isAdd:
            removeOutputSocketLinks(outSock)

        return {'FINISHED'}


def onUpdateInternalSampler(propGroup, context, attrName):
    # Copying a node writes the empty default back, which names no sampler.
    if not propGroup.internal_sampler:
        return
    node = getNodeOfPropGroup(propGroup)
    outSock = getOutputSocketByAttr(node, propGroup.internal_sampler)
    outSock.hide = False
    outSock.enabled = True


def nodeDraw(context, layout, node):
    propGroup = node.TexSampler
    selectedSampler = node.TexSampler.samplers
    outSock = getOutputSocketByAttr(node, selectedSampler)

    row = layout.row()
    row.prop(propGroup, 'samplers', text="")

    if outSock.enabled:
        row.operator('vray.node_texsampler_sockets', icon="REMOVE", text="").isAdd = False
    else:
        row.operator('vray.node_texsampler_sockets', icon="ADD", text="").isAdd = True


def widgetDrawUVSetName(context: bpy.types.Context, layout: bpy.types.UILayout, propGroup: bpy.types.PropertyGroup, widgetAttr):
    attrName = widgetAttr['name']
    label = widgetAttr.get('label', attrName)

    # Only a mesh has UV maps to pick from, e.g. not the light whose node tree this may be in.
    if (obj := context.active_object) and obj.type == 'MESH':
        layout.prop_search(propGroup, 'uv_set_name', obj.data, 'uv_layers', icon='GROUP_UVS', text=label)
    else:
        layout.prop(propGroup, 'uv_set_name', icon='GROUP_UVS', text=label)


def getRegClasses():
    return (
        VRAY_OT_node_texsampler_sockets,
    )


def register():
    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)


def unregister():
    for regClass in getRegClasses():
        bpy.utils.unregister_class(regClass)