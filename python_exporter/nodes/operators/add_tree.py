# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender.nodes.operators.misc import _redrawNodeEditor, frameVRayNodes, getConvertibleLight
from vray_blender.nodes import tree_defaults
from vray_blender.lib import blender_utils
from vray_blender.lib.attribute_utils import copyPropGroupValues
from vray_blender.lib.mixin import VRayOperatorBase
from vray_blender.operators import VRAY_OT_message_box_base
from vray_blender.plugins import getPluginModule


def _getPinnedMaterial(context: bpy.types.Context):
    return blender_utils.getPinnedDataFromEditorContext(context, blender_utils.getActiveMaterial(context.object))


def _getPinnedWorld(context):
    return blender_utils.getPinnedDataFromEditorContext(context, context.scene.world)


class VRAY_OT_add_nodetree_light(VRayOperatorBase):
    bl_idname       = "vray.add_nodetree_light"
    bl_label        = "Add V-Ray Light Nodetree"
    bl_description  = "Add V-Ray Light Nodetree"
    bl_options      = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        from vray_blender.nodes.utils import getLightOutputNode

        light = context.object.data

        # Check for both the node tree and a valid root node as this operator
        # may be used for creating a new tree or just adding a missing root
        # node to an existing tree.
        if (light.node_tree) and (getLightOutputNode(light.node_tree)):
            return {'CANCELLED'}

        tree_defaults.addLightNodeTree(light)
        bpy.ops.vray.show_ntree(data='OBJECT')
        return {'FINISHED'}

    
class VRAY_OT_add_nodetree_object(VRayOperatorBase):
    bl_idname      = "vray.add_nodetree_object"
    bl_label       = "Add Object Nodetree"
    bl_description = "Add object nodetree"
    bl_options     = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        tree_defaults.addObjectNodeTree(context.object)
        bpy.ops.vray.show_ntree(data='OBJECT')
        return {'FINISHED'}


class VRAY_OT_add_nodetree_object_lamp(VRayOperatorBase):
    bl_idname      = "vray.add_nodetree_object_lamp"
    bl_label       = "Add Object / Light Nodetree"
    bl_description = "Add object / light nodetree"
    bl_options     = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        ob = context.object

        if ob.type in blender_utils.NonGeometryTypes:
            if ob.type == 'LIGHT':
                tree_defaults.addLightNodeTree(ob.data)
            else:
                self.report({'ERROR'}, "Object type doesn't support node tree!")
                return {'CANCELLED'}
        elif ob.vray.isVRayEnmesh:
            self.report({'ERROR'}, "V-Ray Enmesh objects don't support node trees!")
            return {'CANCELLED'}
        else:
            tree_defaults.addObjectNodeTree(ob)

        bpy.ops.vray.show_ntree(data='OBJECT')

        return {'FINISHED'}

class VRAY_OT_add_nodetree_fur(VRayOperatorBase):
    bl_idname      = "vray.add_nodetree_fur"
    bl_label       = "Add Fur Nodetree"
    bl_description = "Add V-Ray Fur nodetree"
    bl_options     = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        ob = context.object
        if not hasattr(ob, "vray") or not getattr(ob.vray, "isVRayFur", False):
            self.report({'ERROR_INVALID_CONTEXT'}, "Selected object is not a V-Ray Fur object!")
            return {'CANCELLED'}

        tree_defaults.addFurNodeTree(ob)
        bpy.ops.vray.show_ntree(data='OBJECT')
        return {'FINISHED'}

class VRAY_OT_add_nodetree_decal(VRayOperatorBase):
    bl_idname      = "vray.add_nodetree_decal"
    bl_label       = "Add Decal Nodetree"
    bl_description = "Add V-Ray Decal nodetree"
    bl_options     = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        ob = context.object
        if not hasattr(ob, "vray") or not getattr(ob.vray, "isVRayDecal", False):
            self.report({'ERROR_INVALID_CONTEXT'}, "Selected object is not a V-Ray Decal object!")
            return {'CANCELLED'}

        tree_defaults.addDecalNodeTree(ob)
        node = ob.vray.ntree.nodes.new('VRayNodeDecalOutput')
        copyPropGroupValues(ob.data.vray.VRayDecal, node.VRayDecal, getPluginModule('VRayDecal'))

        bpy.ops.vray.show_ntree(data='OBJECT')
        return {'FINISHED'}

class VRAY_OT_add_nodetree_world(VRayOperatorBase):
    bl_idname      = "vray.add_nodetree_world"
    bl_label       = "Add World Nodetree"
    bl_description = "Add world nodetree"
    bl_options     = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        world = _getPinnedWorld(context)
        tree_defaults.addWorldNodeTree(world)
        bpy.ops.vray.show_ntree(data='WORLD')
        frameVRayNodes(world.node_tree if world else bpy.context.scene.world.node_tree)
        return {'FINISHED'}


class VRAY_OT_add_new_world(VRayOperatorBase):
    """ Add a new vray world node tree to the active scene """

    bl_idname      = "vray.add_new_world"
    bl_label       = "Add New V-Ray World"
    bl_description = "Add a new V-Ray world"
    bl_options     = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        from vray_blender.nodes import tree_defaults
        tree_defaults.addWorldNodeTree(None)

        _redrawNodeEditor()
        frameVRayNodes(context.scene.world.node_tree)
        return {'FINISHED'}


class VRAY_OT_replace_nodetree_material(VRayOperatorBase):
    """ Replace the active material's nodetree with a V-Ray material nodetree """

    bl_idname      = "vray.replace_nodetree_material"
    bl_label       = "Replace Material Nodetree"
    bl_description = "Add material nodetree"
    bl_options     = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        if activeMtl := _getPinnedMaterial(context):
            # Replace the nodetree of the active material. This case will be executed
            # when a non-vray material is converted to V-Ray, or when the operator is
            # invoked manually.
            tree_defaults.addMaterialNodeTree(activeMtl, appendLeft=True)

            _redrawNodeEditor()
            frameVRayNodes(activeMtl.node_tree)
            return {'FINISHED'}
        else:
            self.report({'ERROR_INVALID_CONTEXT'}, "No active material!")
            return {'CANCELLED'}

class VRAY_OT_convert_nodetree_material(VRAY_OT_message_box_base):
    """ Convert the active material's nodetree with a V-Ray material nodetree """

    bl_idname      = "vray.convert_nodetree_material"
    bl_label       = "Convert Cycles Material"
    bl_description = "Convert Cycles Material to its V-Ray"
    bl_options     = {'INTERNAL', 'UNDO'}

    # Empty means the active / pinned material; the Material Lister has no node editor to
    # look one up in, so it names its own. SKIP_SAVE keeps that name out of the next invoke.
    material: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def _targetMaterial(self, context: bpy.types.Context):
        """ The material to convert, or None if there is nothing convertible. A material with
            no node tree has no Cycles shading to read, and would fault on .node_tree below. """
        mtl = bpy.data.materials.get(self.material) if self.material else _getPinnedMaterial(context)
        return mtl if (mtl is not None and mtl.use_nodes) else None

    def execute(self, context):
        if activeMtl := self._targetMaterial(context):
            from vray_blender.nodes.importing import convertMaterial
            convertMaterial(activeMtl, self)
            _redrawNodeEditor()
            frameVRayNodes(activeMtl.node_tree)

            return {'FINISHED'}
        else:
            self.report({'ERROR_INVALID_CONTEXT'}, "No active material!")
            return {'CANCELLED'}

    def invoke(self, context, event):
        if self._checkForExistingVrayNodes(context):
            self._centerDialog(context, event)
            return context.window_manager.invoke_props_dialog(self, width=300)

        return self.execute(context)

    def draw(self, context):
        self.layout.label(text="There are V-Ray nodes in this tree.")
        self.layout.label(text="If you proceed, they will be deleted.")
        self._cursorWarp(context)

    def _checkForExistingVrayNodes(self, context: bpy.types.Context):
        from vray_blender.nodes.tools import isVrayNode

        if (activeMtl := self._targetMaterial(context)) is not None:
            return any([n for n in activeMtl.node_tree.nodes if isVrayNode(n)])

        return False


class VRAY_OT_convert_nodetree_light(VRAY_OT_message_box_base):
    """ Convert the active light's Cycles node tree to a V-Ray light node tree """

    bl_idname      = "vray.convert_nodetree_light"
    bl_label       = "Convert Cycles Light"
    bl_description = "Convert the Cycles light node tree to a V-Ray light"
    bl_options     = {'INTERNAL', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return getConvertibleLight(context) is not None

    def execute(self, context):
        from vray_blender.nodes.importing import convertLight

        light = getConvertibleLight(context)
        convertLight(light, self)
        _redrawNodeEditor()
        frameVRayNodes(light.node_tree)
        return {'FINISHED'}

    def invoke(self, context, event):
        if self._hasVrayNodes(context):
            self._centerDialog(context, event)
            return context.window_manager.invoke_props_dialog(self, width=300)

        return self.execute(context)

    def draw(self, context):
        self.layout.label(text="There are V-Ray nodes in this tree.")
        self.layout.label(text="If you proceed, they will be deleted.")
        self._cursorWarp(context)

    def _hasVrayNodes(self, context: bpy.types.Context):
        from vray_blender.nodes.tools import isVrayNode
        return any(isVrayNode(n) for n in getConvertibleLight(context).node_tree.nodes)


class VRAY_OT_add_new_material(VRayOperatorBase):
    """ Add a new vray material to the active object's material slot """

    bl_idname      = "vray.add_new_material"
    bl_label       = "Add New V-Ray Material"
    bl_description = "Add a new V-Ray material"
    bl_options     = {'INTERNAL', 'UNDO'}

    nodeType: bpy.props.StringProperty(name="Node Type", default="", options={'SKIP_SAVE'})
    nodeLabel: bpy.props.StringProperty(name="Node Label", default="", options={'SKIP_SAVE'})

    def execute(self, context):
        if ob := getattr(context, 'active_object'):
            isEmptyGeom = blender_utils.isNonGeometryExportedAsGeometry(ob)
            if (ob.type in blender_utils.NonGeometryTypes) and not (ob.vray.isVRayFur or isEmptyGeom):
                self.report({'ERROR'}, "Object type doesn't support materials!")
                return {'CANCELLED'}
            if blender_utils.isGaussianSplatCloud(ob):
                self.report({'ERROR'}, "Gaussian splats do not use materials!")
                return {'CANCELLED'}

            # Create a new V-Ray material
            newMtl = bpy.data.materials.new(self.nodeLabel if self.nodeLabel else "Material")
            from vray_blender.exporting.volume_export import getGasDomain
            nodeType = self.nodeType
            if not nodeType and ((ob.type == 'VOLUME') or getGasDomain(ob)):
                nodeType = 'VRayNodeVolumeShader'
            tree_defaults.addMaterialNodeTree(newMtl, nodeType=nodeType)

            # We are using the main node tree of the material to attach V-Ray nodes to. We don't have
            # control over its creation, and Blender is free to attach some default nodes to it. E.g. 
            # for Cycles/EEVEE/Workbench a Principal BRDF + Material Output are atttached.
            # We cannot export these nodes, so we remove them here and leave only V-Ray nodes in 
            # the newly created tree.
            tree_defaults.removeNonVRayNodes(newMtl.node_tree)

            if isEmptyGeom:
                ob.vray.material = newMtl
            elif len(ob.material_slots) == 0:
                # Object has no material slots, add the new material to a new slot
                ob.data.materials.append(newMtl)
            else:
                # Set the new material to the active material slot
                ob.material_slots[ob.active_material_index].material = newMtl

            _redrawNodeEditor()
            frameVRayNodes(newMtl.node_tree)
            return {'FINISHED'}
        else:
            self.report({'ERROR_INVALID_CONTEXT'}, "No active object!")
            return {'CANCELLED'}


class VRAY_OT_copy_material(VRayOperatorBase):
    """ Add a new vray material to the active object's material slot """

    bl_idname      = "vray.copy_material"
    bl_label       = "Add New V-Ray Material"
    bl_description = "Copy the active V-Ray material to a new one"
    bl_options     = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        if (ob := getattr(context, 'active_object')) is None:
            return {'CANCELLED'}

        if blender_utils.isNonGeometryExportedAsGeometry(ob):
            if not ob.vray.material:
                return {'CANCELLED'}
            ob.vray.material = ob.vray.material.copy()
        else:
            if not ob.material_slots:
                return {'CANCELLED'}

            if ob.type in blender_utils.NonGeometryTypes:
                self.report({'ERROR'}, "Object type doesn't support materials!")
                return {'CANCELLED'}

            mtlSlot = ob.material_slots[ob.active_material_index]
            mtlSlot.material = mtlSlot.material.copy()

        _redrawNodeEditor()
        return {'FINISHED'}


class VRAY_OT_copy_world(VRayOperatorBase):
    """ Add a new vray world node tree to the active scene """

    bl_idname      = "vray.copy_world"
    bl_label       = "Copy V-Ray World"
    bl_description = "Copy V-Ray world"
    bl_options     = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        if not (context.scene.world and  context.scene.world.vray.is_vray_class):
            # No world tree, or the tree is not a V-Ray tree
            return {'CANCELLED'}

        context.scene.world = context.scene.world.copy()

        _redrawNodeEditor()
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
        VRAY_OT_add_nodetree_light,
        VRAY_OT_add_nodetree_object,
        VRAY_OT_add_nodetree_object_lamp,
        VRAY_OT_add_nodetree_fur,
        VRAY_OT_add_nodetree_decal,
        VRAY_OT_replace_nodetree_material,
        VRAY_OT_convert_nodetree_material,
        VRAY_OT_convert_nodetree_light,
        VRAY_OT_add_new_material,
        VRAY_OT_copy_material,
        VRAY_OT_add_nodetree_world,
        VRAY_OT_add_new_world,
        VRAY_OT_copy_world,
    )


def register():
    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)


def unregister():
    for regClass in getRegClasses():
        bpy.utils.unregister_class(regClass)
