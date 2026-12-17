# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender.ui import classes
from vray_blender.lib import class_utils, draw_utils
from vray_blender.lib.attribute_utils import copyPropGroupValues
from vray_blender.lib.mixin import VRayNodeBase
from vray_blender.nodes.sockets import addInput
from vray_blender.nodes.utils import findDataObjFromNode, addInputs
from vray_blender.plugins import getPluginModule, addAttributes
from vray_blender.nodes.nodes import vrayNodeUpdate
from vray_blender.exporting.update_tracker import UpdateTracker

 #######  ########        ## ########  ######  ########
##     ## ##     ##       ## ##       ##    ##    ##
##     ## ##     ##       ## ##       ##          ##
##     ## ########        ## ######   ##          ##
##     ## ##     ## ##    ## ##       ##          ##
##     ## ##     ## ##    ## ##       ##    ##    ##
 #######  ########   ######  ########  ######     ##

class VRayNodeObjectOutput(VRayNodeBase):
    bl_idname = 'VRayNodeObjectOutput'
    bl_label  = 'V-Ray Object Output'
    bl_width_default  = 180
    # bl_icon   = 'VRAY_LOGO'

    vray_type   = 'NONE'
    vray_plugin = 'NONE'

    def init(self, context):
        # Note: Displacement and Subdivision nodes are not supported for fur objects
        if (ntree := self.id_data) and (ntree.vray.tree_type == 'OBJECT'):
            addInput(self, 'VRaySocketGeom', "Displacement", 'displacement')
            addInput(self, 'VRaySocketGeom', "Subdivision", 'geometry')

        addInput(self, 'VRaySocketObjectProps', "Matte")
        addInput(self, 'VRaySocketObjectProps', "Surface")
        addInput(self, 'VRaySocketObjectProps', "Visibility")

    def _drawObjectID(self, context, layout):
        if obj := context.active_object:
            layout.use_property_split = True
            layout.prop(obj.vray.VRayObjectProperties, 'objectID')

    def draw_buttons(self, context, layout):
        layout.use_property_decorate = False
        self._drawObjectID(context, layout)

    def draw_buttons_ext(self, context, layout):
        self._drawObjectID(context, layout)

    def update(self):
        if self.mute:
            self.mute = False
        vrayNodeUpdate(self)


class VRayNodeFurOutput(VRayNodeBase):
    bl_idname = 'VRayNodeFurOutput'
    bl_label  = 'V-Ray Fur Output'
    bl_width_default  = 180

    vray_type  : bpy.props.StringProperty(default='GEOMETRY')
    vray_plugin: bpy.props.StringProperty(default='GeomHair')

    def init(self, context):
        addInputs(self, getPluginModule('GeomHair'))
        # Inherit the object's classic fur settings (reverse of free()), so replacing the node
        # keeps the settings free() saved instead of resetting them to the plugin defaults.
        if obj := self._furObject():
            from vray_blender.nodes.group.node_copy import moveAnimationToNode
            copyPropGroupValues(obj.data.vray.GeomHair, self.GeomHair, getPluginModule('GeomHair'))
            moveAnimationToNode(obj.data, self)

    def draw_buttons_ext(self, context, layout):
        classes.drawPluginUI(context, layout, self.GeomHair, getPluginModule('GeomHair'), self)

    def free(self):
        # Sync node values back to the object's classic propgroup so deleting the tree keeps them.
        if obj := self._furObject():
            copyPropGroupValues(self.GeomHair, obj.data.vray.GeomHair, getPluginModule('GeomHair'))

    def _furObject(self):
        return next((o for o in bpy.data.objects
                     if getattr(o.vray, 'isVRayFur', False) and o.vray.ntree is self.id_data), None)

    def update(self):
        if self.mute:
            self.mute = False

        vrayNodeUpdate(self)

class VRayNodeDecalOutput(VRayNodeBase):
    bl_idname = 'VRayNodeDecalOutput'
    bl_label  = 'V-Ray Decal Output'
    bl_width_default  = 180

    vray_type  : bpy.props.StringProperty(default='GEOMETRY')
    vray_plugin: bpy.props.StringProperty(default='VRayDecal')

    def init(self, context):
        addInputs(self, getPluginModule('VRayDecal'))
        # Inherit the object's classic decal settings (mirrors fur; reverse of free()).
        if obj := self._decalObject():
            from vray_blender.nodes.group.node_copy import moveAnimationToNode
            copyPropGroupValues(obj.data.vray.VRayDecal, self.VRayDecal, getPluginModule('VRayDecal'))
            moveAnimationToNode(obj.data, self)

    def draw_buttons_ext(self, context, layout):
        classes.drawPluginUI(context, layout, self.VRayDecal, getPluginModule('VRayDecal'), self)

    def free(self):
        # Sync node values back to the object's classic propgroup so deleting the tree keeps them.
        if obj := self._decalObject():
            copyPropGroupValues(self.VRayDecal, obj.data.vray.VRayDecal, getPluginModule('VRayDecal'))

    def _decalObject(self):
        return next((o for o in bpy.data.objects
                     if getattr(o.vray, 'isVRayDecal', False) and o.vray.ntree is self.id_data), None)

    def update(self):
        vrayNodeUpdate(self)


##     ##    ###    ######## ######## ########  ####    ###    ##
###   ###   ## ##      ##    ##       ##     ##  ##    ## ##   ##
#### ####  ##   ##     ##    ##       ##     ##  ##   ##   ##  ##
## ### ## ##     ##    ##    ######   ########   ##  ##     ## ##
##     ## #########    ##    ##       ##   ##    ##  ######### ##
##     ## ##     ##    ##    ##       ##    ##   ##  ##     ## ##
##     ## ##     ##    ##    ######## ##     ## #### ##     ## ########


class VRayNodeOutputMaterial(VRayNodeBase):
    bl_idname = 'VRayNodeOutputMaterial'
    bl_label  = 'V-Ray Material Output'
    bl_width_default  = 180
    # bl_icon   = 'VRAY_LOGO'

    vray_type   = 'NONE'
    vray_plugin = 'NONE'


    def _updateNode(self, context: bpy.types.Context):
        # For custom nodes, updates to their properties are not automatically tagged by Blender.
        # The updates to sockets are processed by a dedicated hook attached when the socket is
        # created. This property however does not have a socket, this is why we need this update hook.
        if (ob := context.active_object) and (mtl := ob.active_material) and mtl.node_tree:
            mtl.update_tag()
            UpdateTracker.tagMtlTopology(context, mtl)

    dontOverride: bpy.props.BoolProperty(
        name        = "Don't Override",
        description = "Don't override material",
        default     = False,
        update      = _updateNode,
        options     = set()
    )

    def draw_buttons(self, context, layout):
        layout.prop(self, 'dontOverride')

    def draw_buttons_ext(self, context, layout):
        layout.prop(self, 'dontOverride')

        # Draw material option properties in the sidebar. An output node in a node group or an
        # orphan tree belongs to no material, and reading mtl.vray would raise.
        if not (mtl := findDataObjFromNode(bpy.data.materials, self)):
            return

        self._drawMaterialOption(context, layout, mtl.vray.MtlWrapper, 'MtlWrapper', 'Wrapper')
        self._drawMaterialOption(context, layout, mtl.vray.MtlMaterialID, 'MtlMaterialID', 'Material ID')
        self._drawMaterialOption(context, layout, mtl.vray.MtlRoundEdges, 'MtlRoundEdges', 'Round Edges')
        self._drawMaterialOption(context, layout, mtl.vray.MtlRenderStats, 'MtlRenderStats', 'Render Stats')


    def copy(self, srcNode):
        self.dontOverride = srcNode.dontOverride

    def init(self, context):
        addInput(self, 'VRaySocketMtl', "Material")
        addInput(self, 'VRaySocketBRDF', "Outlines", 'outlines')
        addInput(self, 'VRaySocketVolume', "Volume", 'volume')

    def _drawMaterialOption(self, context, layout, propGroup, pluginType, label):
        panelUniqueId = draw_utils.panelStateId(self, pluginType)

        if panel := draw_utils.rollout(layout, panelUniqueId, label, usePropDataSrc=propGroup, usePropName='use'):
            split = panel.split(factor=0.05, align=True)

            enabled = propGroup.use
            split.enabled = enabled
            split.active = enabled

            split.column()
            col = split.column()
            classes.drawPluginUI(context, col, propGroup, getPluginModule(pluginType), self)
    
    def update(self):
        vrayNodeUpdate(self)

########  ########  ######   ####  ######  ######## ########     ###    ######## ####  #######  ##    ##
##     ## ##       ##    ##   ##  ##    ##    ##    ##     ##   ## ##      ##     ##  ##     ## ###   ##
##     ## ##       ##         ##  ##          ##    ##     ##  ##   ##     ##     ##  ##     ## ####  ##
########  ######   ##   ####  ##   ######     ##    ########  ##     ##    ##     ##  ##     ## ## ## ##
##   ##   ##       ##    ##   ##        ##    ##    ##   ##   #########    ##     ##  ##     ## ##  ####
##    ##  ##       ##    ##   ##  ##    ##    ##    ##    ##  ##     ##    ##     ##  ##     ## ##   ###
##     ## ########  ######   ####  ######     ##    ##     ## ##     ##    ##    ####  #######  ##    ##

def getRegClasses():
    return (

        VRayNodeOutputMaterial,
        VRayNodeObjectOutput,
        VRayNodeFurOutput,
        VRayNodeDecalOutput
    )


def register():
    addAttributes(getPluginModule("GeomHair"), VRayNodeFurOutput)
    addAttributes(getPluginModule("VRayDecal"), VRayNodeDecalOutput)

    # Set here and not in the class body: the property group is generated again on every
    # registration of the add-on.
    VRayNodeOutputMaterial.__annotations__['MtlMaterialID'] = bpy.props.PointerProperty(
        type = class_utils.TYPES['VRayMtlMaterialID']
    )

    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)


def unregister():
    for regClass in getRegClasses():
        bpy.utils.unregister_class(regClass)
