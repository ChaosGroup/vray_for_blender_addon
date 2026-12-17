# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later


import bpy
import copy
import json
import os

from vray_blender.ui      import classes
from vray_blender.lib     import blender_utils, sys_utils
from vray_blender.lib.mixin import VRayOperatorBase
from vray_blender.nodes   import tools as NodesTools
from vray_blender.nodes   import tree_defaults
from vray_blender.nodes   import utils as NodesUtils
from vray_blender.nodes.importing import engine as NodesImport
from vray_blender.nodes.operators.import_file import importMaterialsFromDict
from vray_blender.plugins import PLUGINS
from vray_blender.vray_tools.import_common import getPluginByName
from vray_blender.vray_tools.vrscene_import import normalizeUnits


_FUR_PRESETS_DIR = os.path.join(sys_utils.getExporterPath(), "resources", "fur_presets")
_furPresets = None


def _getFurPresets():
    """ The fur presets in resources/fur_presets/grass.json, as {'meters_scale', 'presets', 'items'}. """
    global _furPresets
    if _furPresets is None:
        with open(os.path.join(_FUR_PRESETS_DIR, "grass.json"), encoding='utf-8') as f:
            _furPresets = json.load(f)
        _furPresets['items'] = tuple((p['id'], p['label'], p['tooltip']) for p in _furPresets['presets'])
    return _furPresets


def _furPresetItems(_self, _context):
    return _getFurPresets()['items']


def _upstreamNodes(node: bpy.types.Node, found: set):
    for sock in node.inputs:
        for link in sock.links:
            if link.from_node not in found:
                found.add(link.from_node)
                _upstreamNodes(link.from_node, found)
    return found


class VRAY_OT_apply_fur_preset(VRayOperatorBase):
    """ Replace the fur settings, textures and material of the active V-Ray Fur with a preset """

    bl_idname = "vray.apply_fur_preset"
    bl_label = "Apply Fur Preset"
    bl_description = "Replace the fur settings, textures and material with a preset"
    bl_options = {'REGISTER', 'UNDO'}

    preset: bpy.props.EnumProperty(name="Preset", items=_furPresetItems)

    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.vray.isVRayFur

    def invoke(self, context, event):
        if blender_utils.getVRayPreferences(context).fur_preset_warn:
            return context.window_manager.invoke_props_dialog(self, width=400, title="Apply a Fur Preset", confirm_text="Apply")
        return self.execute(context)

    def draw(self, context):
        layout = self.layout
        layout.label(text="All fur parameter values will be overridden.")
        layout.label(text="The fur textures and the material will be replaced.")
        layout.prop(blender_utils.getVRayPreferences(context), "fur_preset_warn", text="Always ask me.")

    def execute(self, context):
        presets = _getFurPresets()
        preset = next(p for p in presets['presets'] if p['id'] == self.preset)
        metersScale = presets['meters_scale']

        plugins = copy.deepcopy(preset['plugins'])
        NodesImport.fixPluginParams(plugins, forceDefaultUVChannel=True)
        normalizeUnits(plugins, metersScale)
        furAttrs = getPluginByName(plugins, preset['fur'])['Attributes']

        # perArea: per source unit^2 -> per Blender unit^2
        scalarAttrs = {k: v for k, v in furAttrs.items() if not NodesImport.isPluginLink(v)}
        scalarAttrs['perArea'] /= (metersScale / blender_utils.getSceneMetersPerUnit(context)) ** 2
        furDesc = {'ID': 'GeomHair', 'Attributes': scalarAttrs}

        furObj = context.object
        furData = furObj.data
        NodesImport.pluginAttrsToPropGroup(furDesc, furData.vray.GeomHair, scaleDistance=True, restoreVRayDefaults=True)

        with NodesUtils.DisableAutoConnect():
            if NodesUtils.treeHasNodes(furObj.vray.ntree) and (furOutput := NodesUtils.getNodeByType(furObj.vray.ntree, 'VRayNodeFurOutput')):
                NodesImport.pluginAttrsToPropGroup(furDesc, furOutput.GeomHair, scaleDistance=True, restoreVRayDefaults=True, node=furOutput)
                for node in _upstreamNodes(furOutput, set()):
                    furObj.vray.ntree.nodes.remove(node)
            else:
                tree_defaults.addFurNodeTree(furObj)
                furOutput = NodesUtils.getNodeByType(furObj.vray.ntree, 'VRayNodeFurOutput')

            furTree = furObj.vray.ntree
            importContext = NodesImport.ImportContext(furTree, plugins, sceneBaseDir=_FUR_PRESETS_DIR, sourceMetersScale=metersScale)
            for sock in furOutput.inputs:
                texPlugin, texOutput = NodesImport.getPluginFromLink(importContext, furAttrs.get(getattr(sock, 'vray_attr', '')))
                if texPlugin is not None:
                    NodesImport.createLinkedNode(importContext, sock, texOutput, texPlugin)
            NodesTools.arrangeImportedTree(furTree, furOutput)
            NodesTools.deselectNodes(furTree)

            furData.materials.clear()
            importMaterialsFromDict(plugins, sceneBaseDir=_FUR_PRESETS_DIR, materialRoots=[preset['material']],
                                    objectForMatAssign=furObj, sourceMetersScale=metersScale)

        self.report({'INFO'}, f"Applied fur preset: {preset['label']}")
        return {'FINISHED'}


class VRAY_MT_fur_presets(bpy.types.Menu):
    bl_idname = "VRAY_MT_fur_presets"
    bl_label = "Fur Presets"

    def draw(self, context):
        for presetId, label, _tooltip in _getFurPresets()['items']:
            self.layout.operator(VRAY_OT_apply_fur_preset.bl_idname, text=label).preset = presetId



 ######   #######  ##    ## ######## ######## ##     ## ########
##    ## ##     ## ###   ##    ##    ##        ##   ##     ##
##       ##     ## ####  ##    ##    ##         ## ##      ##
##       ##     ## ## ## ##    ##    ######      ###       ##
##       ##     ## ##  ####    ##    ##         ## ##      ##
##    ## ##     ## ##   ###    ##    ##        ##   ##     ##
 ######   #######  ##    ##    ##    ######## ##     ##    ##

class VRAY_PT_context_fur(classes.VRayFurPanel):
    bl_label  = "V-Ray Fur"
    vray_icon = "VRAY_FUR"

    def draw(self, context):
        layout = self.layout

        fur = context.object
        geomHairPropGroup = fur.data.vray.GeomHair
        outputNode = None

        if NodesUtils.treeHasNodes(fur.vray.ntree) and (outputNode := NodesUtils.getOutputNode(fur.vray.ntree)):
            geomHairPropGroup = getattr(outputNode, outputNode.vray_plugin)

        classes.drawPluginUI(context, layout, geomHairPropGroup, PLUGINS['GEOMETRY']['GeomHair'], outputNode)


########  ########  ######   ####  ######  ######## ########     ###    ######## ####  #######  ##    ##
##     ## ##       ##    ##   ##  ##    ##    ##    ##     ##   ## ##      ##     ##  ##     ## ###   ##
##     ## ##       ##         ##  ##          ##    ##     ##  ##   ##     ##     ##  ##     ## ####  ##
########  ######   ##   ####  ##   ######     ##    ########  ##     ##    ##     ##  ##     ## ## ## ##
##   ##   ##       ##    ##   ##        ##    ##    ##   ##   #########    ##     ##  ##     ## ##  ####
##    ##  ##       ##    ##   ##  ##    ##    ##    ##    ##  ##     ##    ##     ##  ##     ## ##   ###
##     ## ########  ######   ####  ######     ##    ##     ## ##     ##    ##    ####  #######  ##    ##

def getRegClasses():
    return (
        VRAY_OT_apply_fur_preset,
        VRAY_MT_fur_presets,
        VRAY_PT_context_fur,
    )


def register():
    from vray_blender.lib.class_utils import registerClass
    for regClass in getRegClasses():
        registerClass(regClass)


def unregister():
    for regClass in reversed(getRegClasses()):
        bpy.utils.unregister_class(regClass)
