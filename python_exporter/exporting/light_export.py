# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import math

import bpy
from mathutils import Matrix

from vray_blender.exporting.tools import (buildObjectSceneName, getFarNodeLink, getInputSocketByAttr,
                                          getSceneNameOfObject, isObjectOrphaned)
from vray_blender.exporting.plugin_tracker import getObjTrackId, getNodeTrackId, TrackObj, log as trackerLog
from vray_blender.exporting.update_tracker import UpdateFlags, UpdateTracker, UpdateTarget
from vray_blender.exporting.node_export import exportNodeTree
from vray_blender.lib.lib_utils import  LightVrayTypeToBlender, getLightPropGroup, getLightPluginType
from vray_blender.lib.blender_utils import getBackgroundSets
from vray_blender.lib.defs import AttrPlugin, ExporterBase, ExporterContext, NodeContext, PluginDesc
from vray_blender.lib.names import Names
from vray_blender.lib.settings_defs import LightSelectMode
from vray_blender.lib import export_utils, night_sky, plugin_utils
from vray_blender.nodes import tree_defaults
from vray_blender.nodes.tools import isVrayNodeTree
from vray_blender.nodes.utils import getLightOutputNode
from vray_blender.plugins.light.LightMesh import getLightMeshPluginName
from vray_blender.lib.engine_utils import pollEngine
from vray_blender.bin import VRayBlenderLib as vray
from vray_blender import debug

# Epsilon for light cone angle comparison
ANGLE_EPSILON = 0.000001

# A list of Track IDs of all light data objects in the scene. Used to
# determine which lights have been added to the scene since the last update.
knownLights = set()

# Scene and engine of the last fixSceneLights() run, None for a full run on the next update
_lightFixKey = None

def fixSceneLights(depsgraph: bpy.types.Depsgraph):
    """ For stock Blender lights, translate the Blender properties used for displaying the light gizmos
        into properties supported by V-Ray.
        Create V-Ray node trees for the newly added V-Ray lights.

        Runs only when a light or collection was updated (a new light, a light or light tree edit, linked
        objects), or the scene or render engine changed since the last run.

        NOTE: This function should be called from a context outside the depsgraph update procedure.
    """
    global knownLights, _lightFixKey

    isVRayEngine = pollEngine(bpy.context)

    key = (bpy.context.scene.as_pointer(), isVRayEngine)
    if key == _lightFixKey and not (depsgraph.id_type_updated('LIGHT') or depsgraph.id_type_updated('COLLECTION')):
        return
    _lightFixKey = key

    if isVRayEngine:
        for l in [o for o in bpy.context.scene.objects if o.type == 'LIGHT']:

            light = l.data

            # Done before syncLightOutputNodeType() copies the light's property group into a node
            # of its new type, as the node's update callbacks would otherwise overwrite the Blender values.
            match light.type:
                case 'AREA':
                    _fixBlenderRectLight(light)

                case 'SPOT':
                    _fixBlenderSpotLight(light)

            tree_defaults.syncLightOutputNodeType(light)

            # Blender always creates a node tree for lights starting with version 5.1.
            # If the active render engine is V-Ray, also add a V-Ray node tree.
            # If the active render engine is not V-Ray, let the user decide whether
            # a node tree for the light is needed.
            if bpy.app.version >= (5, 1, 0):
                if (getObjTrackId(light) not in knownLights) and not getLightOutputNode(light.node_tree):
                    tree_defaults.addLightNodeTree(light, isNewLight=True)

    if bpy.app.version >= (5, 1, 0):
        knownLights = set(getObjTrackId(l) for l in bpy.data.lights)


def markLightsKnown(lights):
    """ Mark loaded, appended or linked lights as known, so fixSceneLights() does not convert them. """
    global _lightFixKey
    knownLights.update(getObjTrackId(l) for l in lights)
    _lightFixKey = None



def syncLightMeshInfo(exporterCtx: ExporterContext):
    """ Collect info about the visible and updated objects associated with LightMesh exports. """
    from vray_blender.plugins.light.LightMesh import collectLightMeshInfo

    # Collect the info for the current update
    activePairs, updatedPairs, activePairsUpdateInfo = collectLightMeshInfo(exporterCtx)
    exporterCtx.activeMeshLightsInfo = activePairs
    exporterCtx.updatedMeshLightsInfo = updatedPairs

    # Add to the list of updated lights all active lights that were not active on the previous
    # update cycle. This will handle the case when a light has been hidded (and so deleted from the
    # V-Ray scene) and then shown again. Blender will not put in on the depsgraph updates list,
    # so we need to compare against the previous state.
    prevActiveLightMeshes = {m.parentObjTrackId for m in exporterCtx.persistedState.activeMeshLightsInfo}

    for updateInfo in activePairsUpdateInfo:
        if getObjTrackId(updateInfo.parentObj) not in prevActiveLightMeshes:
            exporterCtx.updatedMeshLightsInfo.add(updateInfo)


def _getLightMixNode(scene: bpy.types.Scene):
    """ Return the LightMix render channel node connected in the world of 'scene', or None """
    from vray_blender.engine.render_elements import iterChannelLinks

    if (world := scene.world) and isVrayNodeTree(world.node_tree, 'WORLD'):
        # iterChannelLinks walks the channels container's inputs across any group
        # boundaries via getFarNodeLink, so a LightMix node inside a VRayGroup is
        # discovered just as well as one at the root of the world tree.
        for _inSock, node in iterChannelLinks(world):
            if node.bl_idname == 'VRayNodeRenderChannelLightMix':
                return node
    return None


def collectLightMixInfo(exporterCtx: ExporterContext):
    """ At the start of an export, collect information required to correctly export LightMix """
    if lightMixNode := _getLightMixNode(exporterCtx.dg.scene):
        exporterCtx.activeLightMixNode = lightMixNode

    if exporterCtx.activeLightMixNode:
        # The objects of background set scenes without their own LightMix get no LightMix channels.
        # Production reuses the context for every animation frame, so reset it on each call.
        exporterCtx.noLightMixObjects = set()
        setScenes = [s for s, _ in exporterCtx.backgroundSets]
        if setScenesWithoutLightMix := [s for s in setScenes if not _getLightMixNode(s)]:
            scenesWithLightMix = [exporterCtx.dg.scene] + [s for s in setScenes if s not in setScenesWithoutLightMix]
            lightMixObjects = {o for s in scenesWithLightMix for o in s.collection.all_objects}
            exporterCtx.noLightMixObjects = {o for s in setScenesWithoutLightMix for o in s.collection.all_objects \
                                                if o not in lightMixObjects}

        # The light groups are exported only on full exports. IPR calls this on every update.
        if not exporterCtx.fullExport:
            return

        lightGroups = groupLightsByCollection(exporterCtx.dg)
        exporterCtx.lightCollections.update(lightGroups)
        registeredLights = {o for lights in lightGroups.values() for o in lights}

        # Store a special list of all lights not part of any top-level scene collection
        freeLights = [o for o in exporterCtx.dg.objects if (o.type == 'LIGHT') \
                        and (o.original not in registeredLights) and (o.original not in exporterCtx.noLightMixObjects)]
        exporterCtx.lightCollections[""] = freeLights


def groupLightsByCollection(dg: bpy.types.Depsgraph):
    """ Group the lights by top-level collection of the scene and of its background set scenes
        which have their own LightMix, as exported by the 'grouped' LightMix mode.

        Lights in nested collections are grouped under their top-level collection. A light linked
        to several collections goes to the first one through which it is rendered, so that the sum
        of all LightMix channels matches the total lighting of the scene. A light which is not
        rendered at all (e.g. the source of a collection instance) goes to the first collection
        containing it, so that its instances are grouped there.

        Returns:
            dict: top-level collection => list of original light objects
    """
    renderedLights = {o.original for o in dg.objects if o.type == 'LIGHT'}

    topLevelLayerColls = list(dg.view_layer.layer_collection.children)
    for setScene, setViewLayer in getBackgroundSets(dg.scene):
        if _getLightMixNode(setScene):
            topLevelLayerColls.extend(setViewLayer.layer_collection.children)

    def isCollectionEvaluated(layerColl: bpy.types.LayerCollection):
        hidden = layerColl.collection.hide_render if (dg.mode == 'RENDER') else layerColl.collection.hide_viewport
        return not (layerColl.exclude or hidden)

    def evaluatedObjects(layerColl: bpy.types.LayerCollection):
        if isCollectionEvaluated(layerColl):
            yield from layerColl.collection.objects
            for child in layerColl.children:
                yield from evaluatedObjects(child)

    groups = {}
    registeredLights = set()

    def addLights(coll: bpy.types.Collection, objects):
        for o in objects:
            if (o.type == 'LIGHT') and (o not in registeredLights):
                groups.setdefault(coll, []).append(o)
                registeredLights.add(o)

    for layerColl in topLevelLayerColls:
        addLights(layerColl.collection, (o for o in evaluatedObjects(layerColl) if o in renderedLights))

    for layerColl in topLevelLayerColls:
        addLights(layerColl.collection, (o for o in layerColl.collection.all_objects if o not in renderedLights))

    # Keep the order of the collections in the scene
    return {lc.collection: groups[lc.collection] for lc in topLevelLayerColls if lc.collection in groups}


def getLightMeshInstanceNames(exporterCtx: ExporterContext, baseLightPluginName: str):
    """ Return the names of the 'instance' plugins for a LightMesh.

        Each LightMesh plugin can only have one mesh gizmo attached. The UI however supports
        setting multuple gizmos which are exported as individual LightMesh plugins.

        Args:
        baseLightPluginName (str) : the name of the 'instancer' LightMesh plugin, It is used as
                                    a base from which to construct the instance names. Note that
                                    no actual plugin with this name will be exported.
    """
    return [getLightMeshPluginName(baseLightPluginName,li.gizmoObjTrackId) \
                    for li in exporterCtx.activeMeshLightsInfo \
                        if li.parentName == baseLightPluginName]


def linkLightToRenderChannel(exporterCtx: ExporterContext, objLight: bpy.types.Object, channelPropName: str, lightSelectPlugin: AttrPlugin):
    """ Set a reference to the lightSelectPlugin in the corresponding channels_xxx property of the
        light plugins exported for objLight.

        Parameters:
        @param  objLight(Object) -              A scene light.
        @param  channelPropName(str) -          The name of the 'channel_xxx' property in the light plugin in which to set
                                                the reference.
        @param lightSelectPlugin(AttrPlugin) -  The RenderChannelLightSelect plugin to reference.
    """
    lightPluginName = getPluginName(objLight)

    if objLight.data.vray.light_type == 'MESH':
        # A LightMesh 'lamp' object is exported as multiple instances of the LightMesh plugin,
        # one for each object referenced by the lamp.
        for lightMeshPluginName in getLightMeshInstanceNames(exporterCtx, lightPluginName):
            exporterCtx.linkPluginToRenderChannel(lightMeshPluginName, channelPropName, lightSelectPlugin)
    else:
        exporterCtx.linkPluginToRenderChannel(lightPluginName, channelPropName, lightSelectPlugin)


def _fixBlenderRectLight(areaLight: bpy.types.Light):
    # Lights have two different propgroups for legacy and node lights, get the correct one
    propGroup = getLightPropGroup(areaLight, 'LightRectangle')

    # Drive Blender's shape from is_disc so that the viewport gizmo is round for disc lights.
    # 'SQUARE' is never used because the backing LightRectangle export code expects separate
    # width and height.
    if (shape := 'DISK' if propGroup.is_disc else 'RECTANGLE') != areaLight.shape:
        areaLight.shape = shape

    # Only write when the value actually changes. fixSceneLights() runs on every depsgraph
    # update; an unconditional write would re-tag the depsgraph each pass and recurse.
    if propGroup.is_disc and (areaLight.size_y != areaLight.size):
        areaLight.size_y = areaLight.size


def _fixBlenderSpotLight(spotLight: bpy.types.Light):
    # Lights have two different propgroups for legacy and node lights, get the correct one
    propGroup = getLightPropGroup(spotLight, 'LightSpot')

    # spot_blend is always positive while penumbraAngle may be both positive (outside) and negative (inside).
    # There is no way to make Blender's gizmo show outside penumbra. In the positive penumbra case,
    # 'spot_blend' will stay at 0 but we don't want to transfer that value back to the penumbraAngle
    syncedSpotBlend = max(-propGroup.penumbraAngle / propGroup.coneAngle, 0)
    blendChanged = (abs(spotLight.spot_blend - syncedSpotBlend) > ANGLE_EPSILON) and (spotLight.spot_blend != 0)

    if propGroup.coneAngle != spotLight.spot_size:
        propGroup.coneAngle = spotLight.spot_size
        if not blendChanged:
            # Only the cone changed, as through the gizmo, so the penumbra angle is kept.
            spotLight.spot_blend = max(-propGroup.penumbraAngle / propGroup.coneAngle, 0)

    # The blend changed, possibly together with the cone (e.g. both edited while another render engine was active).
    if blendChanged:
        propGroup.penumbraAngle = -(propGroup.coneAngle * spotLight.spot_blend)


def _setLightRectLightAttrs(areaLight: bpy.types.AreaLight, pluginDesc):

    # V-Ray expects half-size for both width and height
    sizeX = areaLight.size / 2.0
    sizeY = areaLight.size_y / 2.0

    isSquare = areaLight.shape in ('SQUARE', 'DISK') or areaLight.vray.LightRectangle.is_disc

    pluginDesc.setAttribute("u_size", sizeX)
    pluginDesc.setAttribute("v_size", sizeX if isSquare else sizeY )

    rectTex = pluginDesc.getAttribute("rect_tex")
    if type(rectTex) is AttrPlugin and not rectTex.isEmpty():
        pluginDesc.setAttribute("use_rect_tex", True)


def _setSunLightNightSkyAttrs(scene: bpy.types.Scene, light: bpy.types.Light, sunLight, pluginDesc):
    """ Set the night sky north and, when synced with Sun Position, its location and UTC time. """
    if locTime := night_sky.getSyncedLocationTime(scene, light, sunLight):
        utc = locTime.utc
        for attrName, value in (("stars_latitude",     math.radians(locTime.latitude)),
                                ("stars_longitude",    math.radians(locTime.longitude)),
                                ("stars_date_day",     utc.day),
                                ("stars_date_month",   utc.month),
                                ("stars_date_year",    utc.year),
                                ("stars_time_hours",   utc.hour),
                                ("stars_time_minutes", utc.minute),
                                ("stars_time_seconds", utc.second),
                                ("stars_time_zone",    0.0),
                                ("stars_time_dst",     False)):
            pluginDesc.setAttribute(attrName, value)
        northAngle = locTime.northAngle
    else:
        northAngle = sunLight.stars_north_angle

    pluginDesc.setAttribute("stars_north_vector", night_sky.northVector(northAngle))


def _customExportLightNode(nodeCtx: NodeContext, pluginDesc: PluginDesc):
    _customExportDomeLightSettings(nodeCtx, pluginDesc)
    return export_utils.exportPlugin(nodeCtx.exporterCtx, pluginDesc)


def _customExportDomeLightSettings(nodeCtx: NodeContext, pluginDesc: PluginDesc):
    """ Add Dome light settings which need special handling to the exported properties """
    if nodeCtx.rootObj.vray.light_type == 'DOME' and nodeCtx.node.bl_idname == 'VRayNodeUVWMapping':
        if nodeCtx.node.mapping_node_type != 'ENVIRONMENT' or not getInputSocketByAttr(nodeCtx.nodes[0], 'dome_lock_texture').value:
            pluginDesc.setAttribute('uvw_matrix', Matrix())
            return

        # Check whether the UVW mapping node is connected to a Uvwgen or Mapping input of a node.
        # There is no need to check for multiple chained UVWMapping nodes as the node mapping inputs
        # do not allow connections from native VRay plugins.
        uvwNode = nodeCtx.node
        texNode = nodeCtx.nodes[-2]
        if not any(i for i in texNode.inputs if i.hasActiveFarLink() and \
                                               ((i.links[0].to_socket.name == 'Uvwgen') or (i.links[0].to_socket.name == 'Mapping')) and \
                                               (i.links[0].from_socket == uvwNode.outputs['Mapping'])):
            # The socket is not connected to the corrrect socket type on the texture node
            return

        # If a texture socket on the LightDome node is connected to the same nodetree branch
        # as the UVWMapping node, set the inverted rotation of the world matrix of the light object
        # as transfomation in the UWVMapping node in order to lock the texture placement to the
        # DomeLight orientation.
        domeNode = nodeCtx.nodes[0]
        texNode = nodeCtx.nodes[1]
        for sockName in ['color_colortex', 'intensity_tex', 'shadowColor_colortex']:
            sock = getInputSocketByAttr(domeNode, sockName)
            if (link := getFarNodeLink(sock)) and (link.from_node == texNode):
                _, rotQuat, _ = nodeCtx.sceneObj.matrix_world.decompose()
                tm = rotQuat.inverted().to_matrix().to_4x4()
                pluginDesc.setAttribute('uvw_matrix', tm)
                return


def getPluginName(obj: bpy.types.Object):
    assert type(obj) is bpy.types.Object
    return Names.object(obj)


def _getLightsOfTextures(textureNames: list[str]):
    """ Return the objects of type 'LIGHT' in whose node trees the texture names are used.

      NOTE: This is hackish, but for the moment we don't know how to make Blender generate
      depsgraph updates for the node tree.
    """
    result = set()

    for light in [l for l in bpy.context.scene.objects if l.type == 'LIGHT' and hasattr(l.data, 'vray') and l.data.node_tree]:
        for n in light.data.node_tree.nodes:
            if (tex := getattr(n, 'texture', None)) and (tex.name in textureNames):
                result.add(light)

    return result


class LightExporter(ExporterBase):
    def __init__(self, ctx: ExporterContext):
        super().__init__(ctx)
        self.exported = set()

        # Track plugins associated with parent objects of lights
        self.objTracker = ctx.objTrackers['LIGHT']

        # Track plugins associated with a node tree
        self.nodeTracker = ctx.nodeTrackers['LIGHT']

        self.updatedMeshLights = {}


    def export(self):
        if self.preview:
            self._exportPreview()
        else:
            self._exportScene()


    def _exportPreview(self):
        for obj in [o for o in self.dg.objects if o.type == 'LIGHT']:
            with self.objectContext.push(obj):
                self.exportLight(obj)



    def _exportScene(self):
        sceneLightObjs = [o for o in self.dg.objects if o.type == 'LIGHT']

        updatedTextures       = [u.id.name for u in self.dg.updates if isinstance(u.id, bpy.types.Texture)]
        updatedTextureLights  = _getLightsOfTextures(updatedTextures)
        updatedMeshLights     = {p.parentObj for p in self.updatedMeshLightsInfo}

        # Updates registered in UpdateTracker
        trackerUpdates = UpdateTracker.getUpdatesOfType(UpdateTarget.LIGHT, UpdateFlags.ALL)
        updatedTrackerLightSIDs = {m[0] for m in trackerUpdates}

        dgUpdates = self.dgUpdates['transform'].union(self.dgUpdates['geometry'], self.dgUpdates['animated'])

        # Editing a light's node tree tags only the tree, not the light.
        def lightIsUpdated(ob: bpy.types.Object):
            return (getObjTrackId(ob) in dgUpdates) or \
                    (getObjTrackId(ob.data) in dgUpdates) or \
                    ((ob.data.node_tree is not None) and (getObjTrackId(ob.data.node_tree) in dgUpdates)) or \
                    (getObjTrackId(ob.data) in updatedTrackerLightSIDs) or \
                    (getObjTrackId(ob) not in self.persistedState.processedObjects)

        # For any change affecting the light itself, the 'transform' and/or 'geometry' update flag of its object
        # or data will be set The 'shading' flag is set when any changes in the scene affect the light
        # ( e.g. might be caused by changes to the world), this is why we do not check it here.
        # Keyframed and driven values are caught by 'animated', see ExporterContext.dgUpdates.
        updatedLights = {o for o in sceneLightObjs if self.fullExport or lightIsUpdated(o)}


        updatedLights = updatedLights.union(updatedTextureLights).union(updatedMeshLights)

        # A light referenced by a plugin parameter (e.g. a Chaos Scatter model) is typically hidden,
        # and a hidden light is absent from the depsgraph - without this its plugin never exports
        # and the reference resolves to nothing. The light itself is still switched off by
        # _syncLightVisibility; GeomInstancer force-enables the instances it clones from it.
        dgLightIds = {getObjTrackId(o) for o in sceneLightObjs}
        updatedLights = updatedLights.union(o for trackId, o in self.referencedObjects.items()
                                            if o.type == 'LIGHT' and trackId not in dgLightIds)

        def lightsForExport():
            if self.commonSettings.exportMotionData and self.isAnimation:
                return self.motionBlurBuilder.getObjectsForExport(updatedLights)
            return updatedLights

        if self.fullExport and self._getLightMix():
            # Clear the Transfer to Scene mapping before the lights are exported, because each light
            # with its own LightMix channel adds its entry while it is being exported.
            from vray_blender.engine.light_mix_transfer import getLightMixMapping
            getLightMixMapping().clear()

        # All plugins for lights which should not be exported have been removed from VRay and the tracker
        # by the prune procedure. From the rest, export only the updated visible nodes.
        for obj in [o.evaluated_get(self.dg) for o in lightsForExport()]:
            with self.objectContext.push(obj):
                self.exportLight(obj)

        # Resend the enabled states only if a light's settings, visibility or export changed
        fullSync = (not self.interactive) or self.fullExport or self.allObjectsChanged
        if fullSync or updatedLights or self.objectsWithUpdatedVisibility or self.dg.id_type_updated('LIGHT'):
            self._syncLightVisibility(sceneLightObjs)
        self._exportLightMix()


    def exportLightSelect(self, channelName: str, selectMode: int):
        """ Export a single RenderChannelLightSelect plugin.

            Parameters:
            @channelName - The name of the channel to show in VFB's UI
            @selectMode -  Select mode (one of settings_defs.LightSelectMode items)
        """
        pluginType = "RenderChannelLightSelect"
        pluginName = Names.pluginObject(pluginType, channelName)

        pluginDesc = PluginDesc(pluginName, pluginType)

        pluginDesc.setAttribute("name", channelName)
        pluginDesc.setAttribute("color_mapping", True)
        pluginDesc.setAttribute("light_select_mode", selectMode)
        pluginDesc.setAttribute("light_select_in_lightmix", True)

        return export_utils.exportPlugin(self, pluginDesc)


    def exportLightSelectChannel(self, channelName: str, pluginNames: list[str], mappingObjName: str = None):
        """ Export a 'full' RenderChannelLightSelect named 'channelName', link every plugin in
            'pluginNames' to it via 'channels_full', and register the channel -> scene-object mapping
            used by the LightMix Transfer-to-Scene feature. This is the common wiring shared by the
            per-light (LightMix 'individual'/'instanced') and the per-instancer channels.

            Parameters:
            @channelName -   The name shown for the channel in the VFB LightMix UI.
            @pluginNames -   The light plugin names whose contribution should feed this channel.
            @mappingObjName - The scene object name to map the channel to (defaults to 'channelName').
        """
        from vray_blender.engine.light_mix_transfer import getLightMixMapping

        if not pluginNames:
            return

        lsPlugin = self.exportLightSelect(channelName, LightSelectMode.Full)

        for pluginName in pluginNames:
            self.linkPluginToRenderChannel(pluginName, 'channels_full', lsPlugin)

        getLightMixMapping().addLight(channelName, mappingObjName if mappingObjName is not None else channelName)


    # Creates light plugin, exports it and puts it in ObjTracker
    def exportLight(self, obj: bpy.types.Object, pluginNameOverride: str = None, lightSelectExportEnabled: bool = True):
        """ Export the light plugin for 'obj'.

            @pluginNameOverride - when set, the light plugin is exported under this name instead of
            the object's default name. This is used to emit a dedicated copy of the light for its
            instances (see 'instanced' LightMix mode).
            @lightSelectExportEnabled - when False, skip creating a per-light LightSelect render channel
            for this plugin. Used for a dedicated instanced copy, which the caller links to its
            instancer's LightSelect channel instead.
        """
        light = obj.data
        vrayLight = light.vray

        # Mark the object as processed, even if it is not exported.
        # This ensures we can differentiate between objects already handled and new additions to the depsgraph.
        self.persistedState.processedObjects.add(getObjTrackId(obj))

        if not vrayLight.is_vray_class:
            return

        pluginType = getLightPluginType(light)
        if pluginType == "":
            debug.printError(f"Can't find vray Light type for blender object with id:{obj.name}")
            return

        # Match the light representation of V-Ray light to a blender one
        if vrayLight.light_type != "BLENDER":
            # Changing the type here will trigger a scene update. To avoid going into an
            # infinite update loop, set the type only once
            blenderType = LightVrayTypeToBlender[vrayLight.light_type]
            if light.type != blenderType:
                light.type = blenderType


        lightPluginName = pluginNameOverride or getPluginName(obj)

        # The lights may be defined either through the property pages, or as node trees.
        # When a V-Ray node tree is active, all values set through the property pages are disregarded.
        # Any node trees for lights in the preview scenes are not VRay trees, so do not try
        # to export them. Export the light property group instead.
        # A node of another type is stale until fixSceneLights() replaces it, so it is skipped too.
        if (not self.preview) and (lightNtree := light.node_tree) and (lightNode := getLightOutputNode(lightNtree)) \
                and (lightNode.vray_plugin == pluginType):
            nodeCtx = NodeContext(self, light, self.ctx.scene, self.renderer)
            nodeCtx.nodeTracker   = self.nodeTracker
            nodeCtx.ntree         = lightNtree
            nodeCtx.sceneObj      = obj
            nodeCtx.customHandler = _customExportLightNode

            with nodeCtx, nodeCtx.push(lightNode):
                pluginDesc = PluginDesc(lightPluginName, pluginType)
                pluginDesc.node = lightNode
                lightTrackId = getObjTrackId(light)

                if (lightPlugin := nodeCtx.getCachedNodePlugin(lightNode)) is None:
                    with TrackObj(self.nodeTracker, lightTrackId):
                        exportNodeTree(nodeCtx, pluginDesc)
                        # So far, we have exported the whole nodetree except for the proper LightXXX node. Export it now
                        lightPlugin = self._exportLightPlugin(obj, pluginDesc, lightNode, lightSelectExportEnabled=lightSelectExportEnabled)
                        nodeCtx.cacheNodePlugin(lightNode, lightPlugin)

        else:
            pluginDesc = PluginDesc(lightPluginName, pluginType)
            pluginDesc.vrayPropGroup = getattr(vrayLight, pluginType)
            self._exportLightPlugin(obj, pluginDesc, lightNode = None, lightSelectExportEnabled=lightSelectExportEnabled)

        self.exportProgress.update(self.engine)


    def _exportLightPlugin(self, obj: bpy.types.Object, pluginDesc: PluginDesc, lightNode: bpy.types.Node, lightSelectExportEnabled: bool = True):
        """ Export an 'output' light plugin.

            @lightSelectExportEnabled - when False, skip creating a per-light LightSelect render channel
            for this plugin. Used when exporting a dedicated instanced copy of the light, which is
            linked to its instancer's LightSelect channel by the caller instead.
        """
        light = obj.data

        # Set attributes that do not depend on the usage of nodetree for the light
        match pluginDesc.type:
            case "LightRectangle":
                _setLightRectLightAttrs(light, pluginDesc)
                pluginDesc.setAttribute("objectID", obj.pass_index)
            case "LightSphere" | "LightCylinder" | "LightDome" | "LightLuminaire":
                pluginDesc.setAttribute("objectID", obj.pass_index)

            case "SunLight":
                # When created, SunLight objects use empty objects as targets,
                # tracking them with "Track to" constraints.
                # If such a "target object" exists, its transform should be used as "target_transform".
                for constraint in obj.constraints:
                    # Only process constraints of correct type and such with valid targets
                    if (constraint.type == 'TRACK_TO') and (constraint.target is not None):
                        pluginDesc.setAttribute("target_transform", constraint.target.matrix_world)
                        break

                sunLight = getattr(lightNode, pluginDesc.type) if lightNode else light.vray.SunLight
                _setSunLightNightSkyAttrs(self.dg.scene, light, sunLight, pluginDesc)

        # Applying the 'transform' attribute. It can be overwritten by plugin description or node.
        if (transMat := pluginDesc.getAttribute("transform")) \
                and (type(transMat) is Matrix) and (not transMat.is_identity):

            # Upscaling the matrix to 4x4. This happens when VRayNodeMatrix is attached.
            if len(transMat.col) == len(transMat.row) == 3 :
                transMat = transMat.to_4x4()
                transMat.col[3][3] = 1

            assert len(transMat.col) == len(transMat.row) == 4, "Transform matrix with size other that 4x4, 3x3"

            pluginDesc.setAttribute("transform", obj.matrix_world @ transMat)
        else:
            pluginDesc.setAttribute("transform", obj.matrix_world)

        pluginDesc.setAttribute("scene_name", buildObjectSceneName(light.name, getSceneNameOfObject(obj, self.dg.scene), obj, self))

        propHolder = lightNode if lightNode else light.vray
        propGroup = getattr(propHolder, pluginDesc.type)

        # Export a LightSelect render channel for this light, if necessary.
        if lightSelectExportEnabled and propGroup.enabled:
            self._exportIndividualLightInLightMix(obj, pluginDesc)

        # Depending on whether the light has a nodetree, the plugin properties are stored in different locations.
        pluginDesc.vrayPropGroup = propGroup

        if self.commonSettings.exportMotionData:
            overrideMb = obj.vray.VRayObjectProperties.override_motion_blur_samples
            samples = obj.vray.VRayObjectProperties.motion_blur_samples
            pluginDesc.setAttribute("nsamples", samples if overrideMb else self.commonSettings.mbSamples)

        plugin = export_utils.exportPlugin(self, pluginDesc)

        if type(plugin) is AttrPlugin:
            self._trackPlugin(obj, lightNode, plugin.name)
        elif type(plugin) is list:
            # LightMesh will export several instances of the light plugin if more than 1 object is connected to the
            # same LightMesh. This is why its export procedure will return a list of exported plugins
            for pl in plugin:
                self._trackPlugin(obj, lightNode, pl.name)

        return plugin


    def _syncLightVisibility(self, sceneLights: list[bpy.types.Object]):
        """ Sets the visibility of all light in the scene regardless of the update status. We don't receive light-specific
            update notifications when the visibility changes, so we must do this for all the lights.
        """
        for obj in self.sceneObjects:
            objTrackId = getObjTrackId(obj)

            # Skip non-processed objects as they are not exported
            if obj.type != 'LIGHT' or (objTrackId not in self.persistedState.processedObjects):
                continue

            pluginName = getPluginName(obj)
            pluginType = getLightPluginType(obj.data)

            isEnabled = getLightPropGroup(obj.data, pluginType).enabled

            isVisibleLight = objTrackId in self.visibleObjects

            if pluginType == 'LightMesh':
                for li in self.activeMeshLightsInfo:
                    if li.parentName == pluginName:
                        gizmoPluginName = getLightMeshPluginName(pluginName,li.gizmoObjTrackId)
                        gizmoVisible = li.gizmoObjTrackId in self.visibleObjects
                        plugin_utils.updateValue(self.renderer, gizmoPluginName, "enabled",  isEnabled and isVisibleLight and gizmoVisible)
            else:
                plugin_utils.updateValue(self.renderer, pluginName, "enabled",  isEnabled and isVisibleLight)


    def _getLightMix(self):
        if self.viewport or not (lightMixNode := self.activeLightMixNode):
            return None

        return lightMixNode.RenderChannelLightMix


    def _trackPlugin(self, obj: bpy.types.Object, lightNode: bpy.types.Node, pluginName):
        assert isinstance(obj, bpy.types.Object)

        objTrackId = getObjTrackId(obj)
        lightTrackId = getObjTrackId(obj.data)

        self.objTracker.trackPlugin(objTrackId, pluginName)

        # If the light has node tree, track the current node as well
        if lightNode:
            self.nodeTracker.trackNodePlugin(lightTrackId, getNodeTrackId(lightNode), pluginName)


    def prunePlugins(self):
        """ Delete all plugins associated with removed, orphaned or updated lights """

        # Find all lights that are to be shown in the scene
        activeLights = [l for l in bpy.data.lights if l.vray and (not isObjectOrphaned(l))]
        activeObjects = [o for o in self.sceneObjects if o.type == 'LIGHT' and (not isObjectOrphaned(o))]

        # Remove from VRay the lights with node trees whose topology has been updated.
        # They will be fully re-exported during the current update cycle
        topologyUpdates = self._getTopologyUpdates()
        updatedLightIds = [getObjTrackId(l) for l in activeLights if self.fullExport or (getObjTrackId(l) in topologyUpdates)]

        self._pruneObjectPlugins(updatedLightIds)
        self._pruneNodeTreePlugins(updatedLightIds)

        activeLightIds = [getObjTrackId(l) for l in activeLights]
        # An instanced light is not necessarily in the scene - see instancedObjectTrackIds.
        activeObjectIds = {getObjTrackId(o) for o in activeObjects} | self.instancedObjectTrackIds
        from vray_blender.exporting import scatter_export
        activeObjectIds.update(scatter_export.referencedModelTrackIds(self))

        removedObjectIds = self.objTracker.diff(activeObjectIds)
        self._pruneObjectPlugins(removedObjectIds)

        # Remove from VRay the light trees for objects that have been removed from the scene or orphaned
        removedLightNodeIds = self.nodeTracker.diffObjs(activeLightIds)
        self._pruneNodeTreePlugins(removedLightNodeIds)

        # Remove all LightMesh plugins with disconnected gizmos
        self._pruneDisconnected()


    def _getTopologyUpdates(self):
        """ Return the node tree track IDs of the Light data objects whose tree topology has changed. """
        topologyUpdates =  UpdateTracker.getUpdatesOfType(UpdateTarget.LIGHT, UpdateFlags.TOPOLOGY)
        return [t[0] for t in topologyUpdates]


    def _pruneObjectPlugins(self, removeIds: list[str]):
        """ Remove plugins for lights without node trees """
        if not self.interactive:
            return

        for objId in removeIds:
            for pluginName in self.objTracker.getOwnedPlugins(objId):
                vray.pluginRemove(self.renderer, pluginName)
                trackerLog(f"REMOVE OBJ PLUGIN: {pluginName}")
            self.objTracker.forget(objId)


    def _pruneNodeTreePlugins(self, removeIds: list[str]):
        """ Remove plugins for lights with node trees """
        if not self.interactive:
            return

        def forgetNodes(lightId, nodeIds):
             if not nodeIds:
                 return

             for nodeId in nodeIds:
                for pluginName in self.nodeTracker.getNodePlugins(lightId, nodeId):
                    vray.pluginRemove(self.renderer, pluginName)
                    trackerLog(f"REMOVE NODE PLUGIN: {pluginName}")
                self.nodeTracker.forgetNode(lightId, nodeId)

        for trackId in removeIds:
            forgetNodes(trackId, self.nodeTracker.getOwnedNodes(trackId))


    def _pruneDisconnected(self):
        """ Delete plugins for LightMeshes for which the gizmo has been disconnected. """
        disconnectedMeshLights = self.persistedState.activeMeshLightsInfo - self.activeMeshLightsInfo

        for l in disconnectedMeshLights:
            lightPluginName = getLightMeshPluginName(l.parentName, l.gizmoObjTrackId)
            vray.pluginRemove(self.renderer, lightPluginName)


    def _exportLightMix(self):
        if not (lightMix := self._getLightMix()) or not self.fullExport:
            return

        from vray_blender.engine.light_mix_transfer import getLightMixMapping
        lightMixMapping = getLightMixMapping()

        # Environment and Self-Illumination LightSelect plugins are needed for the Light Mix
        self.exportLightSelect("Environment", LightSelectMode.Environment)
        self.exportLightSelect("Self_Illumination", LightSelectMode.SelfIllumination)

        if lightMix.separate_emissive_material:
            # Create LightSelect channels for each emissive material
            for pluginName, attrName, nodeName, materialName in self.emissiveMaterials:
                lightSelectEmissive = self.exportLightSelect(nodeName, LightSelectMode.Full)
                self.linkPluginToRenderChannel(pluginName, attrName, lightSelectEmissive)
                lightMixMapping.addMaterial(nodeName, materialName)

        if lightMix.mode == 'grouped':
            self._exportGroupedLightMix()


    def _exportGroupedLightMix(self):
        """ For 'grouped' light select mode, export one light select channel for each top-level
            scene collection containing enabled lights.
        """
        if not (self.production or self.iprVFB):
            return

        from vray_blender.engine.light_mix_transfer import getLightMixMapping
        lightMixMapping = getLightMixMapping()

        for coll, lightObjects in self.lightCollections.items():
            if coll == "":
                continue

            enabledLights = [o for o in lightObjects if getLightPropGroup(o.data, getLightPluginType(o.data)).enabled]
            if not enabledLights:
                continue

            lsPlugin = self.exportLightSelect(coll.name, LightSelectMode.Full)
            # No need to track light selects as they are only exported for production renders

            for objLight in enabledLights:
                linkLightToRenderChannel(self, objLight, 'channels_full', lsPlugin)
                lightMixMapping.addLight(coll.name, objLight.name)


    def _exportIndividualLightInLightMix(self, objLight: bpy.types.Object, lightPlugin: PluginDesc):
        """ Export the light as a separate LightSelect render channel.

            This is done when LightMix is in a mode other than 'manual'. An individual LightSelect
            render channel is exported for each light and assinged to the 'channels_full' property of the light.
        """
        if not (self.production or self.iprVFB) or not self.fullExport:
            return

        if not (lightMix := self._getLightMix()) or (objLight.original in self.noLightMixObjects):
            return

        isFreeLight = (lightMix.mode == 'grouped') and (objLight in self.lightCollections[""])

        # In 'instanced' mode the (non-instanced) originals behave like 'individual' - each gets its
        # own per-light channel. Their instanced copies are routed to per-instancer channels instead.
        if (lightMix.mode not in ('individual', 'instanced')) and (not isFreeLight):
            return

        if objLight.data.vray.light_type == 'MESH':
            pluginNames = getLightMeshInstanceNames(self, lightPlugin.name)
        else:
            pluginNames = [lightPlugin.name]

        self.exportLightSelectChannel(objLight.name, pluginNames)


