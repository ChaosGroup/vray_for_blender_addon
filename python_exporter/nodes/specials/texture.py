# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender.lib import class_utils
from vray_blender.lib.mixin import VRayNodeBase, VRayOperatorBase
from vray_blender.nodes.nodes import vrayNodeUpdate
from vray_blender.nodes.sockets import (addInput, addOutput, VRaySocket, VRaySocketColor, removeInputs,
                                       getHiddenInput, moveExtendSocketToBottom)
from vray_blender.nodes.utils import selectedObjectTagUpdate
from vray_blender.plugins import PLUGINS, getPluginModule
from vray_blender.ui import classes


 ######   #######   ######  ##    ## ######## ########  ######
##    ## ##     ## ##    ## ##   ##  ##          ##    ##    ##
##       ##     ## ##       ##  ##   ##          ##    ##
 ######  ##     ## ##       #####    ######      ##     ######
      ## ##     ## ##       ##  ##   ##          ##          ##
##    ## ##     ## ##    ## ##   ##  ##          ##    ##    ##
 ######   #######   ######  ##    ## ########    ##     ######

class VRaySocketColorUnclamped(VRaySocketColor):
    """ Color socket accepting values above 1. Create it with vray_socket_base_type 'VRaySocketColor'
        so it is treated as a plain color socket everywhere else.
    """
    bl_idname = 'VRaySocketColorUnclamped'

    value: bpy.props.FloatVectorProperty(
        name = "Color",
        description = "Color",
        subtype = 'COLOR',
        min = 0.0,
        soft_min = 0.0,
        soft_max = 1.0,
        default = (1.0, 1.0, 1.0),
        update = selectedObjectTagUpdate
    )


class VRaySocketTexLayeredBlendMode(VRaySocket):
    bl_idname = 'VRaySocketTexLayeredBlendMode'
    bl_label  = 'Blend Mode'

    value: bpy.props.EnumProperty(
        name = "Blend Mode",
        description = "Blend mode",
        items = (
            ("0", "Normal", "Normal", 0),
            ("1", "Average", "Average", 1),
            ("2", "Add", "Add", 2),
            ("3", "Subtract", "Subtract", 3),
            ("5", "Multiply", "Multiply", 5),
            ("29", "Divide", "Divide", 29),
            ("19", "Difference", "Difference", 19),
            ("4", "Darken", "Darken", 4),
            ("6", "Color burn", "Color burn", 6),
            ("7", "Linear burn", "Linear burn", 7),
            ("8", "Lighten", "Lighten", 8),
            ("9", "Screen", "Screen", 9),
            ("10", "Color Dodge", "Color Dodge", 10),
            ("11", "Linear Dodge", "Linear Dodge", 11),
            ("12", "Spotlight", "Spotlight", 12),
            ("13", "Spotlight blend", "Spotlight blend", 13),
            ("14", "Overlay", "Overlay", 14),
            ("15", "Softlight", "Softlight", 15),
            ("16", "Hardlight", "Hardlight", 16),
            ("17", "Pinlight", "Pinlight", 17),
            ("18", "Hardmix", "Hardmix", 18),
            ("20", "Exclusion", "Exclusion", 20),
            ("21", "Hue", "Hue", 21),
            ("22", "Saturation", "Saturation", 22),
            ("23", "Color", "Color", 23),
            ("24", "Value", "Value", 24)
        ),
        default = '0',
        update = selectedObjectTagUpdate
    )

    def draw(self, context, layout, node, text):
        row = layout.row(align=True)
        row.prop(self, 'value', text="")


class VRaySocketTexLayeredOpacity(VRaySocket):
    """ A Float socket with limits 0..1 """

    bl_idname = 'VRaySocketTexLayeredOpacity'
    bl_label  = 'Opacity'

    value: bpy.props.FloatProperty(
        name = "Value",
        description = "Value",
        precision = 3,
        min = 0.0,
        max = 1.0,
        soft_min = 0.0,
        soft_max =  1.0,
        default = 1.0,
        update = selectedObjectTagUpdate
    )

    def draw(self, context, layout, node, text):
        row = layout.row(align=True)
        row.prop(self, 'value', text="")


 #######  ########  ######## ########     ###    ########  #######  ########   ######
##     ## ##     ## ##       ##     ##   ## ##      ##    ##     ## ##     ## ##    ##
##     ## ##     ## ##       ##     ##  ##   ##     ##    ##     ## ##     ## ##
##     ## ########  ######   ########  ##     ##    ##    ##     ## ########   ######
##     ## ##        ##       ##   ##   #########    ##    ##     ## ##   ##         ##
##     ## ##        ##       ##    ##  ##     ##    ##    ##     ## ##    ##  ##    ##
 #######  ##        ######## ##     ## ##     ##    ##     #######  ##     ##  ######

class VRAY_OT_node_texlayered_layer_add(VRayOperatorBase):
    bl_idname      = 'vray.node_texlayered_layer_add'
    bl_label       = "Add Texture Layer"
    bl_description = "Adds Texture Layer to V-Ray Layered texture"
    bl_options     = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        node = context.node

        humanIndex = node.layers + 1
        VRayNodeTexLayeredMax.addLayer(node, humanIndex)

        return {'FINISHED'}


class VRAY_OT_node_texlayered_layer_del(VRayOperatorBase):
    bl_idname      = 'vray.node_texlayered_layer_del'
    bl_label       = "Remove Texture Layer"
    bl_description = "Removes Texture layer from V-Ray Layered texture"
    bl_options     = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        node = context.node

        if node.layers < 2:
            # Do not allow the user to remove the last remaining layer as
            # the node would cease to be functional.
            self.report({'WARNING'}, "Cannot remove the last texture layer.")
            return {'CANCELLED'}

        humanIndex = node.layers

        sockNameTexture = f"Texture {humanIndex}"
        sockNameMask = f"Mask {humanIndex}"

        if removeInputs(node, [sockNameTexture, sockNameMask], removeLinked=False):
            # Also remove hidden sockets
            for hidden in [f"Opacity {humanIndex}", f"Blend Mode {humanIndex}"]:
                if sock := getHiddenInput(node, hidden):
                    node.inputs.remove(sock)

            node.layers -= 1
            return {'FINISHED'}

        self.report({'WARNING'}, "Cannot remove linked layers. Unlink and try again")
        return {'CANCELLED'}


######## ######## ##     ##    ##          ###    ##    ## ######## ########  ######## ########
   ##    ##        ##   ##     ##         ## ##    ##  ##  ##       ##     ## ##       ##     ##
   ##    ##         ## ##      ##        ##   ##    ####   ##       ##     ## ##       ##     ##
   ##    ######      ###       ##       ##     ##    ##    ######   ########  ######   ##     ##
   ##    ##         ## ##      ##       #########    ##    ##       ##   ##   ##       ##     ##
   ##    ##        ##   ##     ##       ##     ##    ##    ##       ##    ##  ##       ##     ##
   ##    ######## ##     ##    ######## ##     ##    ##    ######## ##     ## ######## ########

def addTexLayeredExtendSocket(node):
    sockExtend = addInput(node, 'VRaySocketExtend', "")
    sockExtend.add_operator = 'vray.node_texlayered_layer_add'
    sockExtend.del_operator = 'vray.node_texlayered_layer_del'

class VRayNodeTexLayeredMax(VRayNodeBase):
    """ Custom node representation for the TexLayeredMax plugin """

    bl_idname = 'VRayNodeTexLayeredMax'
    bl_label  = 'V-Ray Layered'
    bl_icon   = 'TEXTURE'

    vray_type   = 'TEXTURE'
    vray_plugin = 'TexLayeredMax'

    layers: bpy.props.IntProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, ntree):
        return cls.bl_idname.startswith('VRayNode') and classes.pollEngine(bpy.context)

    def init(self, context):
        for i in range(2):
            VRayNodeTexLayeredMax.addLayer(self, humanIndex = i + 1)

        addTexLayeredExtendSocket(self)

        addOutput(self, 'VRaySocketColor',      "Color")
        addOutput(self, 'VRaySocketFloatColor', "Transparency", 'out_transparency')
        addOutput(self, 'VRaySocketFloatColor', "Alpha",        'out_alpha')
        addOutput(self, 'VRaySocketFloatColor', "Intensity",    'out_intensity')


    def draw_buttons(self, context, layout):
        """ Draw node """

        split = layout.split()
        row = split.row(align=True)
        row.operator('vray.node_texlayered_layer_add', icon="ADD", text="Layers")
        row.operator('vray.node_texlayered_layer_del', icon="REMOVE", text="")


    def draw_buttons_ext(self, context, layout):
        """ Draw node sidebar """

        classes.drawPluginUI(context, layout, self.TexLayeredMax, getPluginModule('TexLayeredMax'), self)

        split = layout.split()
        row = split.row(align=True)
        row.operator('vray.node_texlayered_layer_add', icon="ADD", text="Layers")
        row.operator('vray.node_texlayered_layer_del', icon="REMOVE", text="")

        node = self

        for l in range(node.layers):
            humanIndex = l + 1
            layout.label(text=f'Layer {humanIndex}')

            split = layout.split(factor=0.1)
            split.column()

            subpanel = split.column()

            row  = subpanel.row()
            sockBlendMode = getHiddenInput(self, f'Blend Mode {humanIndex}')
            row.label(text="Blend Mode")
            sockBlendMode.draw(context, row, node, text="")

            row  = subpanel.row()
            sockOpacity = getHiddenInput(self, f'Opacity {humanIndex}')
            sockOpacity.draw(context, row, node, text="Opacity")


    def copy(self, srcNode):
        while self.layers < srcNode.layers:
            VRayNodeTexLayeredMax.addLayer(self, self.layers + 1)
        for i in range(1, self.layers + 1):
            srcOpacity = getHiddenInput(srcNode, f"Opacity {i}")
            dstOpacity = getHiddenInput(self, f"Opacity {i}")
            if srcOpacity and dstOpacity:
                dstOpacity.value = srcOpacity.value
            srcBlend = getHiddenInput(srcNode, f"Blend Mode {i}")
            dstBlend = getHiddenInput(self, f"Blend Mode {i}")
            if srcBlend and dstBlend:
                dstBlend.value = srcBlend.value

    def update(self):
        vrayNodeUpdate(self)


    def nodeReset(self):
        """ Re-apply the creation-time values to the existing layer sockets (count preserved).
            Opacity/Blend Mode already match their registered defaults via the generic socket reset. """
        for l in range(self.layers):
            humanIndex = l + 1
            if texSock := self.inputs.get(f"Texture {humanIndex}"):
                texSock.setValue((1.0, 1.0, 1.0))
            if maskSock := self.inputs.get(f"Mask {humanIndex}"):
                maskSock.setValue((1.0, 1.0, 1.0))


    @staticmethod
    def addLayerColorInput(node, sockName):
        """ Add a layer's Texture/Mask input. Layer colors may go above 1. """
        sock = addInput(node, 'VRaySocketColorUnclamped', sockName)
        sock.vray_socket_base_type = 'VRaySocketColor'
        return sock


    @staticmethod
    def addLayer(node, humanIndex):
        """ Add the inputs for a texture layer """

        VRayNodeTexLayeredMax.addLayerColorInput(node, f"Texture {humanIndex}").setValue((1.0, 1.0, 1.0))
        VRayNodeTexLayeredMax.addLayerColorInput(node, f"Mask {humanIndex}").setValue((1.0, 1.0, 1.0))
        addInput(node, "VRaySocketTexLayeredOpacity", f"Opacity {humanIndex}", visible = False)
        addInput(node, "VRaySocketTexLayeredBlendMode", f"Blend Mode {humanIndex}", visible = False)

        node.layers += 1

        # Move the extend socket to the end
        moveExtendSocketToBottom(node)


class VRAY_OT_pack_image(VRayOperatorBase):
    bl_idname      = 'vray.pack_image'
    bl_label       = "Pack image"
    bl_description = "Packs the image into the .blend file."
    bl_options     = {'INTERNAL', 'UNDO'}

    nodeID : bpy.props.StringProperty()
    nodeTreeType : bpy.props.StringProperty()

    def execute(self, context: bpy.types.Context):
        if hasattr(context, 'active_node'):
            # Operator is called from node side bar
            node = context.active_node
        else:
            # Operator is called from material property panel

            nodes = None
            match self.nodeTreeType:
                case 'MATERIAL':
                    nodes = context.material.node_tree.nodes
                case 'WORLD':
                    nodes = context.world.node_tree.nodes
                case _:
                    # Properties of nodes from Object and Light trees are not visible in the property panel,
                    # so there is no need to handle the case where "self.nodeTreeType in ('OBJECT', 'LIGHT')"
                    assert False, f"Calling the operator 'vray.pack_image' from the property panel is unsupported for '{self.nodeTreeType}' nodes"


            # The check for 'unique_id' ensures we only process V-Ray nodes.
            node = next((n for n in nodes if getattr(n, "unique_id", None) == self.nodeID), None)

        if not (node and (image := node.texture.image)) or image.packed_file:
            return {'CANCELLED'}

        node.texture.image.pack()

        return {'FINISHED'}


########  ########  ######   ####  ######  ######## ########     ###    ######## ####  #######  ##    ##
##     ## ##       ##    ##   ##  ##    ##    ##    ##     ##   ## ##      ##     ##  ##     ## ###   ##
##     ## ##       ##         ##  ##          ##    ##     ##  ##   ##     ##     ##  ##     ## ####  ##
########  ######   ##   ####  ##   ######     ##    ########  ##     ##    ##     ##  ##     ## ## ## ##
##   ##   ##       ##    ##   ##        ##    ##    ##   ##   #########    ##     ##  ##     ## ##  ####
##    ##  ##       ##    ##   ##  ##    ##    ##    ##    ##  ##     ##    ##     ##  ##     ## ##   ###
##     ## ########  ######   ####  ######     ##    ##     ## ##     ##    ##    ####  #######  ##    ##

def getRegClasses():
    return (
        VRaySocketColorUnclamped,
        VRaySocketTexLayeredBlendMode,
        VRaySocketTexLayeredOpacity,
        VRAY_OT_node_texlayered_layer_add,
        VRAY_OT_node_texlayered_layer_del,
        VRayNodeTexLayeredMax,

        VRAY_OT_pack_image
    )


def register():
    class_utils.registerPluginPropertyGroup(VRayNodeTexLayeredMax, PLUGINS['TEXTURE']['TexLayeredMax'])

    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)


def unregister():
    for regClass in getRegClasses():
        bpy.utils.unregister_class(regClass)
