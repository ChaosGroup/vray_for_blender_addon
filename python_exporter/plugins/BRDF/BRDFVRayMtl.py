# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later


import math

import bpy

from vray_blender.exporting import node_export as commonNodesExport
from vray_blender.exporting.tools import getInputSocketByAttr, getLinkedFromSocket, getFarNodeLink
from vray_blender.lib import export_utils, plugin_utils
from vray_blender.lib.blender_utils import getVRayPreferences, hasShadowedAttrChanged, updateShadowAttr
from vray_blender.lib.defs import PluginDesc, NodeContext, AttrPlugin, ExporterContext
from vray_blender.lib.names import Names
from vray_blender.lib.settings_defs import GIEngine
from vray_blender.nodes.tools import isVraySocket
from vray_blender.nodes.utils import _AutoConnectEnabled, isAutoConnectEnabled, getNodeOfPropGroup, findDataObjFromNode, areNodesInterconnected, getOutputNode

plugin_utils.loadPluginOnModule(globals(), __name__)

# Normal map texture nodes
NORMAL_MAP_TEXTURES = ('VRayNodeTexNormalBump', 'VRayNodeTexBlendBumpNormal', 'VRayNodeTexNormalMapFlip')


def nodeInit(node: bpy.types.Node):
    vrayMtl = node.BRDFVRayMtl
    
    if _AutoConnectEnabled:
        prefs = getVRayPreferences(bpy.context)
        vrayMtl.option_use_roughness = prefs.mtl_use_roughness
    
    updateShadowAttr(vrayMtl, 'option_use_roughness')

    # Off by default so materials from older scenes, which never stored it, keep their look.
    # New materials get it on, as in V-Ray for 3ds Max and Maya.
    vrayMtl.refract_energy_preservation = True


def nodeInsertLink(link: bpy.types.NodeLink):
    attrMap =   {
                    'bump_map':      'bump_type',
                    'coat_bump_map': 'coat_bump_type'
                }

    toSock = link.to_socket
    
    if not isVraySocket(toSock) or (toSock.vray_attr not in attrMap):
        return
    
    if toSock.vray_attr in attrMap:
        if (attrName := attrMap.get(toSock.vray_attr)) is None:
            return
        
        fromNode = getLinkedFromSocket(toSock).node
        toNode = toSock.node
    
        amountAttr = attrName.replace('_type', '_amount')
        if fromNode.bl_idname in NORMAL_MAP_TEXTURES:
            # Set 'explicit' type to indicate that the connected texture is a normal map
            setattr(toNode.BRDFVRayMtl, attrName, '6')
            # The strength comes from the normal map node. The bump amount is hidden in explicit mode,
            # V-Ray CPU ignores it and GPU multiplies by it, so keep it at 1.
            setattr(toNode.BRDFVRayMtl, amountAttr, 1.0)
        elif getattr(toNode.BRDFVRayMtl, attrName) == '6':
            # Set default bump type and amount
            setattr(toNode.BRDFVRayMtl, attrName, '0')
            toNode.BRDFVRayMtl.property_unset(amountAttr)

        

def exportTreeNode(nodeCtx: NodeContext):
    pluginName = Names.treeNode(nodeCtx)
    pluginDesc = PluginDesc(pluginName, "BRDFVRayMtl")
    pluginDesc.node = nodeCtx.node
    pluginDesc.vrayPropGroup = nodeCtx.node.BRDFVRayMtl

    skippedSockets = []

    # For the moment, we show only the opacity_color socket on the node, although the plugin
    # has also an 'opacity' socket which accepts TEXTURE_FLOAT. 
    opacitySock = getInputSocketByAttr(nodeCtx.node, 'opacity_color')
    if opacityLink := getFarNodeLink(opacitySock):
        pluginDesc.setAttributes({
                'opacity': AttrPlugin(),
                'opacity_color': commonNodesExport.exportSocketLink(nodeCtx, opacityLink),
                'opacity_source': 1 # Color opacity
            })

        skippedSockets = ['opacity', 'opacity_color', 'opacity_source']

    # Register the material as emissive if self illumination is active.
    node = nodeCtx.node

    if not all(math.isclose(c, 0.0) for c in node.BRDFVRayMtl.self_illumination[:3]):
        nodeCtx.exporterCtx.emissiveMaterials.append((pluginName, 'channels', node.name, nodeCtx.material.name))

    # Always use GGX for OpenPBR.
    if node.BRDFVRayMtl.option_shading_model=="1":
        pluginDesc.setAttribute('brdf_type', 4)
        skippedSockets.append('brdf_type')

    commonNodesExport.exportNodeTree(nodeCtx, pluginDesc, skippedSockets)
    return commonNodesExport.exportPluginWithStats(nodeCtx, pluginDesc)


def exportCustom(exporterCtx: ExporterContext, pluginDesc: PluginDesc):

    if propGroup := pluginDesc.vrayPropGroup:
        fogMult = 0.0

        if (propGroup.fog_mult > 0.0):
            fogMult = 1.0 / propGroup.fog_mult

        pluginDesc.setAttribute("fog_mult", fogMult)
    else:
        # This case is valid for plugins without an underlying node, e.g. as part of
        # the default material for which we do not have a node tree. All of their properties
        # which are significant should have already been set.
        pass

    return export_utils.exportPluginCommon(exporterCtx, pluginDesc)


def onUpdateUseRoughness(propGroup, context: bpy.types.Context, attrName: str):
    assert attrName == "option_use_roughness"
    
    if not hasShadowedAttrChanged(propGroup, 'option_use_roughness'):
        return

    # Skip the glossiness<->roughness inversion during bulk import / conversion. There both
    # reflect_glossiness and option_use_roughness come from the source and are already
    # consistent (V-Ray's reflect_glossiness already holds roughness when option_use_roughness=1),
    # so inverting would corrupt the imported value. Interactive UI toggling still inverts.
    if isAutoConnectEnabled():
        propGroup.reflect_glossiness = 1.0 - propGroup.reflect_glossiness
        propGroup.coat_glossiness    = 1.0 - propGroup.coat_glossiness
        propGroup.sheen_glossiness   = 1.0 - propGroup.sheen_glossiness

    updateShadowAttr(propGroup, 'option_use_roughness')


def onUpdateShadingModel(propGroup, context: bpy.types.Context, attrName: str):
    assert attrName == "option_shading_model"

    if propGroup.option_shading_model == '1':
        # Open PBR
        propGroup.option_use_roughness = True


def onUpdateQuickCaustics(propGroup, context: bpy.types.Context, attrName: str):
    # In the V-Ray core, a mesh registers as a quick caustics beam generator at geometry-compile
    # time based on its material. Changing any of the quick caustics material params therefore
    # requires the connected geometry to be RECOMPILED (not just the material re-exported) so the
    # generators are re-registered and the beams regenerated. See the equivalent IPR handling in
    # V-Ray for Maya (VRayMtl.cpp / object_handlers.cpp quickCausticsChanged).
    from vray_blender.exporting.update_tracker import UpdateTracker

    if node := getNodeOfPropGroup(propGroup):
        outputNode = getOutputNode(node.id_data)
        if not areNodesInterconnected(node, outputNode):
            return
        if mtl := findDataObjFromNode(bpy.data.materials, node):
            # Queue the material so obj_export forces a geometry recompile (pluginReCreateAttr)
            # for every object using it, mirroring the displacement handling.
            ExporterContext.pendingQuickCausticsMtl = mtl.name
            # Ensure the objects using this material enter the object-export loop.
            UpdateTracker.tagMtlTopology(context, mtl)

    # Quick caustics only render when Light Cache is the GI engine (and, in interactive
    # rendering, when "Use Light Cache for Interactive Rendering" is on). 
    if attrName in ("quick_caustics_reflection_on", "quick_caustics_refraction_on") \
            and getattr(propGroup, attrName):
        _reportLightCacheRequirement(context)


def _reportLightCacheRequirement(context: bpy.types.Context):
    """ Show an info message in Blender's status area when Light Cache, which quick caustics
        require, is not set up. """
    from vray_blender import debug

    settingsGI = context.scene.vray.SettingsGI
    isLightCacheEngine = (int(settingsGI.secondary_engine) == GIEngine.LightCache)

    if not isLightCacheEngine:
        debug.report('INFO',
            '“Light Cache” and "Use Light Cache for Interactive rendering" must be enabled to see the Quick Caustics effect')
    elif not settingsGI.use_light_cache_for_interactive:
        debug.report('INFO',
            '"Use Light Cache for Interactive rendering" must be enabled to see the Quick Caustics effect')


