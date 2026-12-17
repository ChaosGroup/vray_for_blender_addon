# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender.bin import VRayBlenderLib as vray
from vray_blender.exporting.node_export import (_exportBrdfLightConverter, _exportUVWGenToBrdfConverter,
                                                exportNodeTree, exportPluginWithStats, exportVRayNode)
from vray_blender.lib import export_utils
from vray_blender.exporting.tools import getFarNodeLink, getInputSocketByName, isObjectOrphaned
from vray_blender.lib.names import Names
from vray_blender.lib.defs import AColor, AttrPlugin, ExporterBase, ExporterContext, NodeContext, PluginDesc, SceneStats
from vray_blender.exporting.plugin_tracker import TrackObj, TrackNode, getObjTrackId, getNodeTrackId, log as trackerLog
from vray_blender.exporting.update_tracker import UpdateTarget, UpdateTracker, UpdateFlags
from vray_blender.nodes import utils as NodesUtils
from vray_blender.plugins import findPluginModule


def hasVolumeLink(outputNode: bpy.types.Node):
    """ True when a material output's 'Volume' socket is connected. """
    sock = getInputSocketByName(outputNode, 'Volume')
    return (sock is not None) and (getFarNodeLink(sock, requireCompatibleNode=False) is not None)


def getMtlTopologyUpdates():
    """ Return the track IDs of the Material data objects whose node tree topology has changed """
    topologyUpdates = UpdateTracker.getUpdatesOfType(UpdateTarget.MATERIAL, UpdateFlags.TOPOLOGY)
    return {t[0] for t in topologyUpdates}


def _getMtlsOfTextures(textureNames: set[str]):
        """ Return the materials in whose node trees the texture names are used.

          NOTE: This is hackish, but for the moment we don't know how to make Blender generate
          depsgraph updates for the node tree.
    """
        result = set()

        # Texture updates are rare (e.g. color ramp edits); skip the full scene scan
        # on the common no-texture-update path.
        if not textureNames:
            return result

        for mtl in [m for m in bpy.data.materials if hasattr(m, 'vray') and m.node_tree]:
            for n in mtl.node_tree.nodes:
                if (texture := getattr(n, 'texture', None)) and (texture.name in textureNames):
                    result.add(mtl)

        return result


def _tagForUpdateMtlWithSelectorNode(exporterCtx: ExporterContext):
    """ Tag for update object's material if it has and object selector node,
        referencing object with updated transform
    """
    if not exporterCtx.dgUpdates['transform']:
        # Nothing can be tagged below without a transform update, so the walk over every material's
        # node tree would be a no-op.
        return

    for mtl in [m for m in bpy.data.materials if m.node_tree]:
        for node in mtl.node_tree.nodes:
            if node.bl_idname == "VRayNodeSelectObject":
                if node.objectPtr and (node.objectPtr.original.session_uid in exporterCtx.dgUpdates['transform']):
                    UpdateTracker.tagUpdate(mtl, UpdateTarget.MATERIAL, UpdateFlags.DATA)
                    break


def syncMtlExportCache(exporterCtx: ExporterContext):
    """ Refresh the cache of exported materials based on scene updates.

        If a full export is requested, clear the entire cache.
        Otherwise, determine which materials have been updated and remove them from
        the cache so that they will be re-exported.
    """
    # Animated sequence bitmaps only need re-exporting when the frame actually changes - not on
    # every IPR edit (object moves, etc.). Track the previous frame to gate that re-export.
    frameChanged = exporterCtx.currentFrame != exporterCtx.persistedState.lastExportedFrame
    exporterCtx.persistedState.lastExportedFrame = exporterCtx.currentFrame

    if exporterCtx.fullExport:
        exporterCtx.exportedMtls.clear()
        exporterCtx.animatedBitmapMaterials.clear()
    else:
        _tagForUpdateMtlWithSelectorNode(exporterCtx)

        mtlTaggedUpdates = {m[0] for m in UpdateTracker.getUpdatesOfType(UpdateTarget.MATERIAL, UpdateFlags.ALL)}

        updates = (u.id.original for u in exporterCtx.dg.updates if u.is_updated_geometry or u.is_updated_shading or u.is_updated_transform)
        updatedTextures = {t.name for t in updates if isinstance(t, bpy.types.Texture)}
        mtlsWithUpdatedTextures = _getMtlsOfTextures(updatedTextures)

        # Get the materials that had their entire V-Ray node trees deleted. The update record for them will be just
        # an update to the node tree without any of the update flags set. If the update list also includes a record
        # for the material itself, it means the tree has not been deleted.
        activeMtls = [mtl for mtl in bpy.data.materials if not isObjectOrphaned(mtl)]
        mtlsWithUpdatedTrees = {mtl for mtl in activeMtls if (mtl.node_tree is not None) and (getObjTrackId(mtl.node_tree) in exporterCtx.dgUpdates['all'])}
        vrayMtlsWithRemovedNodeTrees = {m for m in mtlsWithUpdatedTrees if m.vray.is_vray_class and(NodesUtils.getOutputNode(m.node_tree, 'MATERIAL') is None)}
        cyclesMtlsWithRemovedNodeTrees = {m for m in mtlsWithUpdatedTrees if not m.vray.is_vray_class and(NodesUtils.getOutputNode(m.node_tree, 'SHADER') is None)}

        mtlsWithRemovedNodeTrees = vrayMtlsWithRemovedNodeTrees.union(cyclesMtlsWithRemovedNodeTrees)

        for mtl in mtlsWithRemovedNodeTrees:
            # Tag updated topology. This will be used later by prunePlugins() to remove
            # the corresponding V-Ray plugins
            UpdateTracker.tagMtlTopology(exporterCtx.ctx, mtl)

        updatedMtls = {m for m in bpy.data.materials if getObjTrackId(m) in mtlTaggedUpdates or \
                                                        getObjTrackId(m) in exporterCtx.dgUpdates['all'] or \
                                                        (m.use_nodes and getObjTrackId(m.node_tree) in exporterCtx.dgUpdates['all'])}

        updatedMtls = updatedMtls.union(mtlsWithRemovedNodeTrees).union(mtlsWithUpdatedTextures)
        updatedMtlIDs = [getObjTrackId(mtl) for mtl in updatedMtls]

        # On a frame change, also re-export materials with animated sequence bitmaps so their
        # frame_number is re-keyed. The registry was filled during the previous export (no node-tree
        # scan), and is rebuilt by the re-exports triggered this pass.
        if frameChanged:
            updatedMtlIDs += exporterCtx.animatedBitmapMaterials
            exporterCtx.animatedBitmapMaterials.clear()

        for mtlId in (exporterCtx.exportedMtls.keys() & updatedMtlIDs):
            del exporterCtx.exportedMtls[mtlId]


def dropMtlsFromExportCache(exporterCtx: ExporterContext, removedPlugins: set[str]):
    """ Forget the cached materials whose V-Ray plugin has just been removed from the renderer.

        A material's own plugin is tracked against every object using it (node_export
        .fillNodePluginDesc), so the sweep over the deleted objects removes it as soon as the last
        object that was tracking it is gone. That says nothing about the material: it may still be
        in the scene and be exported again in this very cycle. A V-Ray Proxy shaded through the
        overrides of its Object Hierarchy rollout is exactly that case - it holds materials that no
        object slot does, and the object that did hold one may have just been deleted, or undone
        away by an Undo of the proxy-to-mesh conversion.

        Left in the cache, such a material is reported as already exported and never re-created, so
        every reference to it fails to resolve ("Invalid plugin name") and the geometry using it
        renders black until the renderer is restarted. Dropping the entry costs one re-export of the
        material in the same cycle, and leaves a material nothing references any more removed, as
        the sweep intended.
    """
    if not removedPlugins:
        return

    cache = exporterCtx.exportedMtls

    for mtlId in [mtlId for mtlId, plugin in cache.items() if plugin.name in removedPlugins]:
        del cache[mtlId]


DEFAULT_MATERIAL_NAME = "defaultMtl"

# Attribute types whose value is a color in V-Ray
COLOR_ATTR_TYPES = ("ACOLOR", "COLOR", "COLOR_TEXTURE", "TEXTURE")

class MtlExporter(ExporterBase):
    """ Export all objects in a depsgraph
    """
    def __init__(self, ctx: ExporterContext):
        super().__init__(ctx)
        # Materials can be shared between objects
        self.nodeTracker = ctx.nodeTrackers['MTL']

        # Default material to use for non-vray node trees
        self.defaultMaterial = None

    def _getMtlOutputNode(self, mtl: bpy.types.Material):
        # The evaluated material may point to incorrect "is_vray_class" property, so we need to check the original material.
        # This happens only in Blender 5.0.
        isVRayMtl = mtl.original.vray.is_vray_class

        # A material may have both Cycles and VRay nodes regardless of its type.
        # Render the node tree that corresponds to the material type.
        outputNodeType = 'MATERIAL' if isVRayMtl else 'SHADER'

        return NodesUtils.getOutputNode(mtl.node_tree, outputNodeType), isVRayMtl

    def exportMtl(self, mtl: bpy.types.Material, nodeCtx: NodeContext = None):
        """ Export material.

        Args:
            mtl (bpy.types.Material): material to export

        Returns:
            tuple(AttrPlugin, SceneStats): the exported plugin and the update to the export statistics
        """

        outputNode, isVRayMtl = self._getMtlOutputNode(mtl)
        if not nodeCtx and not self.preview and (not isVRayMtl or (outputNode and not outputNode.dontOverride)):
            viewLayer = self.dg.view_layer
            overrideMode = viewLayer.vray.material_override_mode
            if overrideMode == '1': # Clay
                return MtlExporter.exportDefaultMaterial(self), SceneStats()
            elif overrideMode == '2' and viewLayer.material_override: # Custom material
                mtl = viewLayer.material_override
                outputNode, isVRayMtl = self._getMtlOutputNode(mtl)

        if not outputNode:
            NodeContext.registerError(f"Output node not found in {'V-Ray' if isVRayMtl else 'Cycles'} material tree")
            return None, SceneStats()

        def _getOutputNodeLink():
            sockName = 'Material' if isVRayMtl else 'Surface'
            sock = getInputSocketByName(outputNode, sockName)
            assert sock, "Material output node has no input socket"

            return getFarNodeLink(sock)

        mtlId = getObjTrackId(mtl)
        if mtlId in self.exportedMtls:
            return self.exportedMtls[mtlId], SceneStats()

        assert mtl.use_nodes and mtl.node_tree, f"Material has no node tree: {mtl.name}"

        isConversion = (nodeCtx is not None)
        if nodeCtx is None:
            nodeCtx = NodeContext(self, bpy.context.scene, bpy.data, self.renderer)
            nodeCtx.rootObj     = mtl
            nodeCtx.nodeTracker = self.nodeTracker
            nodeCtx.ntree       = mtl.node_tree

        nodeCtx.material = mtl
        with nodeCtx:
            if not (nodeLink  := _getOutputNodeLink()):
                # The output node has nothing connected to it. This is a normal situation when the BRDF
                # is changed, so don't report it to the status field. A volume-only material has no surface.
                isVolumeOnly = hasVolumeLink(outputNode)
                if not isVolumeOnly:
                    NodeContext.registerError(f"No tree connected to output node in material '{mtl.name}'")
                if isConversion:
                    return None, SceneStats()

                if (not isVRayMtl) and isVolumeOnly:
                    mtlPlugin = MtlExporter.exportTransparentMaterial(self)
                else:
                    mtlPlugin = MtlExporter.exportDefaultMaterial(self)

                self.exportedMtls[mtlId] = mtlPlugin
                return mtlPlugin, SceneStats()

            if (not isVRayMtl) and (nodeLink.from_node.bl_idname == 'ShaderNodeHoldout'):
                with nodeCtx.push(outputNode):
                    mtlPlugin = MtlExporter.exportHoldoutMaterial(self, nodeCtx if isConversion else None)
                self.exportedMtls[mtlId] = mtlPlugin
                return mtlPlugin, SceneStats()

            with nodeCtx.push(outputNode):
                # Track the plugins exported for each node of the tree
                if (singleBRDFMtl := nodeCtx.getCachedNodePlugin(outputNode)) is None:
                    with TrackObj(self.nodeTracker, mtlId):
                        brdfPlugin = exportVRayNode(nodeCtx, nodeLink) if nodeLink else AttrPlugin()

                        with TrackNode(self.nodeTracker, getNodeTrackId(outputNode)):
                            singleBRDFMtl = self._exportMtlSingleBRDF(nodeCtx, brdfPlugin)

                        nodeCtx.stats.uniqueMtls.add(mtl.name)
                        nodeCtx.stats.mtls += 1

                        # Also into the cycle-wide accumulator. Most callers of exportMtl() discard
                        # the returned stats - node_export._exportObjectMaterial(), which is where
                        # the bulk of the materials are actually exported, is one of them.
                        self.sceneStats.addMaterial(mtl.name)

                    self.exportedMtls[mtlId] = singleBRDFMtl
                    nodeCtx.cacheNodePlugin(outputNode, singleBRDFMtl)

        return singleBRDFMtl, nodeCtx.stats


    def export(self):
        if self.preview:
            return self._exportPreviewMaterials()
        else:
            return self._exportSceneMaterials()


    def _exportPreviewMaterials(self):
        """ Export materials in the material preview scene """
        stats = SceneStats()

        for obj in self.dg.objects:
            # Only export V-Ray materials
            for mtl in [s.material for s in obj.material_slots if s.material and s.material.vray.is_vray_class]:
                _, mtlStats = self.exportMtl(mtl)
                if mtlStats:
                    stats += mtlStats

        return stats

    def _exportSceneMaterials(self):
        stats = SceneStats()

        def mtlIsExportable(mtl: bpy.types.Material):
            usersOfMtl = mtl.users - int(mtl.use_fake_user)
            return mtl.use_nodes and usersOfMtl > 0

        for mtl in bpy.data.materials:
            if not mtlIsExportable(mtl):
                continue

            # NOTE: The is_evaluated property of the evaluated material will be False for materials
            # which do not need evaluation
            _, mtlStats = self.exportMtl(mtl.evaluated_get(self.dg))

            if mtlStats:
                stats += mtlStats

        return stats

    @staticmethod
    def exportDefaultMaterial(exporterCtx: ExporterContext):
        """ A BRDF material to use for all objects that do not have
            an explicitly assigned material.
        """
        DEFAULT_PLUGIN_TYPE = "MtlSingleBRDF"
        if DEFAULT_PLUGIN_TYPE in exporterCtx.defaultPlugins:
            return exporterCtx.defaultPlugins[DEFAULT_PLUGIN_TYPE]
        else:
            defaultBrdfDesc = PluginDesc("defaultBRDF", "BRDFVRayMtl")

            # Without a propGroup, colors would export as ListFloat, read as black by AppSDK
            for attrDesc in findPluginModule("BRDFVRayMtl").Parameters:
                if (attrDesc['type'] in COLOR_ATTR_TYPES) and not attrDesc.get('options', {}).get('linked_only', False):
                    defaultBrdfDesc.setAttribute(attrDesc['attr'], AColor(attrDesc['default']))

            defaultBrdfDesc.setAttribute("diffuse", AColor((0.5, 0.5, 0.5)))
            defaultBrdf = export_utils.exportPlugin(exporterCtx, defaultBrdfDesc)

            defaultMtlDesc = PluginDesc(DEFAULT_MATERIAL_NAME, "MtlSingleBRDF")
            defaultMtlDesc.setAttribute("brdf", defaultBrdf)
            defaultMtlDesc.setAttribute("scene_name", ["DEFAULT_MATERIAL"])
            defaultMaterial = export_utils.exportPlugin(exporterCtx, defaultMtlDesc)
            exporterCtx.defaultPlugins[DEFAULT_PLUGIN_TYPE] = defaultMaterial
            return defaultMaterial


    @staticmethod
    def exportTransparentMaterial(exporterCtx: ExporterContext):
        """ A fully transparent material, for surfaces Blender does not shade at all. """
        TRANSPARENT_PLUGIN_TYPE = "MtlSingleBRDF@Transparent"
        if TRANSPARENT_PLUGIN_TYPE in exporterCtx.defaultPlugins:
            return exporterCtx.defaultPlugins[TRANSPARENT_PLUGIN_TYPE]

        brdfDesc = PluginDesc("transparentBRDF", "BRDFVRayMtl")
        brdfDesc.setAttribute("opacity_color", AColor((0.0, 0.0, 0.0, 1.0)))    # not 'opacity', which is hidden
        brdf = export_utils.exportPlugin(exporterCtx, brdfDesc)

        mtlDesc = PluginDesc("transparentMtl", "MtlSingleBRDF")
        mtlDesc.setAttribute("brdf", brdf)
        mtlDesc.setAttribute("scene_name", ["TRANSPARENT_MATERIAL"])
        mtl = export_utils.exportPlugin(exporterCtx, mtlDesc)
        exporterCtx.defaultPlugins[TRANSPARENT_PLUGIN_TYPE] = mtl
        return mtl

    @staticmethod
    def exportHoldoutMaterial(exporterCtx: ExporterContext, nodeCtx: NodeContext = None):
        """ A material reading rgba(0, 0, 0, 0) to the camera, for the Cycles Holdout shader.

            With nodeCtx the plugins go through the Cycles -> V-Ray conversion collector.
        """
        HOLDOUT_PLUGIN_TYPE = "MtlWrapper@Holdout"
        if (nodeCtx is None) and (HOLDOUT_PLUGIN_TYPE in exporterCtx.defaultPlugins):
            return exporterCtx.defaultPlugins[HOLDOUT_PLUGIN_TYPE]

        def export(pluginDesc, useCommon=False):
            if nodeCtx is not None:
                return exportPluginWithStats(nodeCtx, pluginDesc)
            # Keep exportPluginCommon for MtlWrapper.
            expfn = export_utils.exportPluginCommon if useCommon else export_utils.exportPlugin
            return expfn(exporterCtx, pluginDesc)

        brdfDesc = PluginDesc("holdoutBRDF", "BRDFVRayMtl")
        # Keep the converted colour at 3 channels.
        black = (0.0, 0.0, 0.0) if nodeCtx is not None else AColor((0.0, 0.0, 0.0, 1.0))
        brdfDesc.setAttribute("diffuse", black)
        brdf = export(brdfDesc)

        mtlDesc = PluginDesc("holdoutBaseMtl", "MtlSingleBRDF")
        mtlDesc.setAttribute("brdf", brdf)
        mtlDesc.setAttribute("scene_name", ["HOLDOUT_MATERIAL"])
        baseMtl = export(mtlDesc)

        wrapperDesc = PluginDesc("holdoutMtl", "MtlWrapper")
        wrapperDesc.setAttribute("base_material", baseMtl)
        wrapperDesc.setAttribute("alpha_contribution", -1.0)
        holdoutMtl = export(wrapperDesc, useCommon=True)

        if nodeCtx is None:
            exporterCtx.defaultPlugins[HOLDOUT_PLUGIN_TYPE] = holdoutMtl
        return holdoutMtl


    def _exportBRDFToonOverrideForOutlines(self, nodeCtx: NodeContext, outlinesNode, baseBrdf: AttrPlugin) -> AttrPlugin:
        """ Export a BRDFToonOverride node connected to the Material Output's Outlines socket.
            Mirrors C4D's exportBRDFToonOverridePlugin: all node sockets are exported normally
            except base_brdf, which is set programmatically to the material's own BRDF.
        """
        pluginType = 'BRDFToonOverride'
        plDesc = PluginDesc(Names.treeNode(nodeCtx), pluginType)

        if hasattr(outlinesNode, pluginType):
            plDesc.vrayPropGroup = getattr(outlinesNode, pluginType)

        exportNodeTree(nodeCtx, plDesc, skippedSockets=('base_brdf',))
        plDesc.setAttribute('base_brdf', baseBrdf)

        # Per-material depth/angular line-width curve overrides are stored in curve widget
        # nodes, not in sockets, so they are not handled by exportNodeTree.
        from vray_blender.nodes.curves_node import exportLineWidthCurves
        exportLineWidthCurves(nodeCtx, plDesc, outlinesNode)

        return exportPluginWithStats(nodeCtx, plDesc)

    def _exportMtlSingleBRDF(self, nodeCtx: NodeContext, brdfPlugin: AttrPlugin):
        pluginType = 'MtlSingleBRDF'
        pluginName = Names.object(nodeCtx.rootObj)
        plDesc = PluginDesc(pluginName, pluginType)

        # We want to have the MtlSingleBRDF plugin even if it does not reference any
        # BSDF plugin (e.g. brdfPlugin is empty) because in this case the object will
        # be rendered in black. If there is no MtlSingleBRDF referenced by the object node,
        # the object will be invisible and this might be confusing to the user.
        # scene_name uses the friendly Blender material name so CryptoMaterial picker
        # resolves names like "Material.001" - matches Cycles' behavior.
        plDesc.setAttribute('scene_name', [nodeCtx.rootObj.name])

        # Allow textures/colors/UVWGens connected directly to the Material Output's
        # Material socket (e.g. from Preview Node / Ctrl+Shift+LMB on a TexBitmap,
        # or solo mode on a UVWGen). This path bypasses _exportConverters because
        # the Material slot is exported via exportVRayNode directly, so we wrap
        # here. compensateExposure keeps the preview visible across camera exposure.
        if not brdfPlugin.isEmpty() \
                and (pluginModule := findPluginModule(brdfPlugin.pluginType)):
            if pluginModule.TYPE == 'TEXTURE':
                brdfPlugin = _exportBrdfLightConverter(nodeCtx, brdfPlugin)
            elif pluginModule.TYPE == 'UVWGEN':
                brdfPlugin = _exportUVWGenToBrdfConverter(nodeCtx, brdfPlugin)

        # Check for Outlines socket - mirrors C4D MtlSingleBRDF outlines handling.
        # If a BRDFToonOverride node is connected, wrap the BRDF with it before passing
        # to MtlSingleBRDF. The BRDFToonOverride receives base_brdf = the original BRDF.
        brdfForMtl = brdfPlugin
        outputNode = nodeCtx.node
        if (outlinesSock := getInputSocketByName(outputNode, 'Outlines')) \
                and (outlinesLink := getFarNodeLink(outlinesSock)) \
                and outlinesLink.from_node.vray_plugin == 'BRDFToonOverride':
            outlinesNode = outlinesLink.from_node
            with TrackNode(nodeCtx.nodeTracker, getNodeTrackId(outlinesNode)):
                with nodeCtx.push(outlinesNode), nodeCtx.pushGroupPath(outlinesLink.groupPath):
                    brdfForMtl = self._exportBRDFToonOverrideForOutlines(nodeCtx, outlinesNode, brdfPlugin)
                    nodeCtx.cacheNodePlugin(outlinesNode, brdfForMtl)

        plDesc.setAttribute('brdf', brdfForMtl)
        singleBrdfPlugin = exportPluginWithStats(nodeCtx, plDesc)

        if not brdfPlugin.isEmpty():
            # Material options plugins must be exported between the Node and MtlSingleBRDF plugins
            mtl = nodeCtx.rootObj
            return self._exportMtlOptions(nodeCtx, mtl, singleBrdfPlugin)

        return singleBrdfPlugin


    def _exportMtlOptions(self, nodeCtx, mtl, singleBRDFMtl):
        mtlNext = self._exportMtlOption(nodeCtx, mtl, singleBRDFMtl, 'MtlMaterialID', 'base_mtl')
        mtlNext = self._exportMtlOption(nodeCtx, mtl, mtlNext, 'MtlRenderStats', 'base_mtl')
        mtlNext = self._exportMtlOption(nodeCtx, mtl, mtlNext, 'MtlWrapper', 'base_material')
        mtlNext = self._exportMtlOption(nodeCtx, mtl, mtlNext, 'MtlRoundEdges', 'base_mtl')

        return mtlNext


    def _exportMtlOption(self, nodeCtx: NodeContext, mtl: bpy.types.Material, mtlPlugin: AttrPlugin, pluginType: str, baseMtlName: str):
        propGroup = getattr(mtl.vray, pluginType)

        if propGroup.use:
            pluginName = Names.pluginObject(pluginType, Names.object(mtl))
            plDesc = PluginDesc(pluginName, pluginType)

            # Material options set on the material override the ones set on the object
            plDesc.vrayPropGroup = propGroup
            plDesc.setAttribute(baseMtlName, mtlPlugin)

            return exportPluginWithStats(nodeCtx, plDesc)
        else:
            return mtlPlugin

    def isOverrideMtl(self, mtlId: bpy.types.Material):
        return self.dg.view_layer.vray.material_override_mode == '2' and self.dg.view_layer.material_override and mtlId == getObjTrackId(self.dg.view_layer.material_override)

    def prunePlugins(self):
        """ Delete all plugins associated with removed, orphaned or updated materials """
        assert(self.interactive)

        def forgetNodes(mtlId, nodeIds):
             if not nodeIds:
                 return

             for nodeId in nodeIds:
                for pluginName in self.nodeTracker.getNodePlugins(mtlId, nodeId):
                    vray.pluginRemove(self.renderer, pluginName)
                    trackerLog(f"REMOVE NODE PLUGIN: {pluginName}")
                self.nodeTracker.forgetNode(mtlId, nodeId)

        # Remove from VRay the materials whose node trees' topology has changed.They will be
        # fully re-exported during the current update cycle
        if self.fullExport:
            updatedMtlIds = [getObjTrackId(mtl) for mtl in bpy.data.materials]
        else:
            updatedMtlIds = getMtlTopologyUpdates()

        for mtlId in updatedMtlIds:
            if self.isOverrideMtl(mtlId):
                continue
            forgetNodes( mtlId, self.nodeTracker.getOwnedNodes(mtlId))

        # Remove from VRay the material trees for objects that have been removed from the scene or orphaned
        activeMtlIds = [getObjTrackId(mtl) for mtl in bpy.data.materials if not isObjectOrphaned(mtl)]
        removedMtlNodeIds = self.nodeTracker.diffObjs(activeMtlIds)

        for mtlId in removedMtlNodeIds:
            forgetNodes(mtlId, self.nodeTracker.getOwnedNodes(mtlId))



def run(ctx: ExporterContext):
    return MtlExporter(ctx).export()
