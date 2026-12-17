# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Cycles -> V-Ray node tree conversion, built on the import engine. """

import bpy

from vray_blender.exporting.tools import getInputSocketByAttr
from vray_blender.nodes.tools import deselectNodes, arrangeImportedTree, isVrayNode
from vray_blender.nodes.group.utils import (isGroupNodesEnabled, VRAY_GROUP_TREE_TYPE,
                                            NON_GROUPABLE_NODE_TYPES)
from vray_blender.nodes.group.operators import makeGroupFromNodes
from vray_blender.nodes import utils as NodeUtils
from vray_blender.lib import lib_utils
from vray_blender.lib.names import syncObjectUniqueName
from vray_blender.vray_tools.import_common import getPluginByName
from vray_blender.nodes.importing.engine import (
    ImportContext,
    createLinkedNode,
    createNode,
    fixPluginParams,
    getPluginFromLink,
    pluginAttrsToPropGroup,
)


def _pluginLink(plugin) -> str:
    """ An exported AttrPlugin as the "name" / "name::output" reference the import engine reads. """
    return f"{plugin.name}::{plugin.output}" if plugin.output else plugin.name


def _conversionNodeContext(rootObj, ntree: bpy.types.NodeTree, trackerName: str):
    """ A NodeContext that exports one datablock into a vrscene dict instead of to the renderer. Returns it with
        the dict its handler fills.

        Both conversions run the real exporter over a Cycles tree and feed the result back through the import
        engine, so nothing is tracked or timed and references come out as strings, not AttrPlugin objects. """
    from vray_blender.exporting.plugin_tracker import FakeScopedNodeTracker, FakeObjTracker
    from vray_blender.exporting.tools import FakeTimeStats
    from vray_blender.lib.defs import AColor, AttrPlugin, ExporterContext, NodeContext, PluginDesc, RendererMode
    from vray_blender.engine import NODE_TRACKERS, OBJ_TRACKERS

    exporterContext = ExporterContext()
    exporterContext.rendererMode = RendererMode.Preview
    exporterContext.objTrackers  = {t: FakeObjTracker() for t in OBJ_TRACKERS}
    exporterContext.nodeTrackers = {t: FakeScopedNodeTracker() for t in NODE_TRACKERS}
    exporterContext.ctx          = bpy.context
    # As last evaluated. evaluated_depsgraph_get() would re-evaluate it after every converted tree, and only
    # mesh data, which conversion does not change, is read from it.
    exporterContext.dg           = bpy.context.view_layer.depsgraph
    exporterContext.fullExport   = True
    exporterContext.ts           = FakeTimeStats()

    vrsceneDict = []

    def collect(nodeCtx: NodeContext, pluginDesc: PluginDesc):
        # The import engine reads a reference as a "name" / "name::output" string, and a colour as a list.
        for key, value in pluginDesc.attrs.items():
            if isinstance(value, AttrPlugin):
                pluginDesc.attrs[key] = _pluginLink(value)
            elif isinstance(value, AColor):
                pluginDesc.attrs[key] = list(value.channels)
            elif isinstance(value, list) and all(isinstance(item, AttrPlugin) for item in value):
                pluginDesc.attrs[key] = [plugin.name for plugin in value]

        # The Cycles group instances the plugin came from, (instanceName, groupDefName) per element, which
        # _regroupConvertedTree rebuilds as V-Ray groups. Empty at the top level.
        groupPath = tuple((g.name, (g.node_tree.name if getattr(g, 'node_tree', None) else g.name))
                          for g in nodeCtx._groupInstancePath)
        vrsceneDict.append({
            "ID"         : pluginDesc.type,
            "Name"       : pluginDesc.name,
            "Attributes" : pluginDesc.attrs,
            "GroupPath"  : groupPath,
        })
        return AttrPlugin(pluginDesc.name, pluginType=pluginDesc.type)

    nodeCtx = NodeContext(exporterContext, bpy.context.scene, bpy.data, None)
    nodeCtx.rootObj       = rootObj
    nodeCtx.ntree         = ntree
    nodeCtx.nodeTracker   = exporterContext.nodeTrackers[trackerName]
    nodeCtx.customHandler = collect

    return nodeCtx, vrsceneDict


def convertMaterial(material: bpy.types.Material, operator: bpy.types.Operator):
    from vray_blender.exporting.mtl_export import MtlExporter, hasVolumeLink
    from vray_blender.exporting.volume_export import convertCyclesVolumeShader, getGasDomain
    from vray_blender.lib.defs import NodeContext

    syncObjectUniqueName(material, reset=False)
    syncObjectUniqueName(material.original, reset=False)

    # Remove any pre-existing V-Ray nodes from the tree to avoid confusion.
    # It is the responsibility of the caller of this function to notify the user
    # that existing nodes will be deleted.
    _removeVRayNodes(material.node_tree)

    nodeCtx, vrsceneDict = _conversionNodeContext(material, material.node_tree, 'MTL')
    nodeCtx.material = material

    def reportErrors():
        # Intentionally print the warnings here manually. They won't be reported since we use a preview context.
        if (errors := NodeContext.getErrors()):
            msg = 'Error while converting ' + material.name
            for err in errors:
                msg += '\n\t ' + err
            operator.report({ 'WARNING' }, msg)

    # Generated coordinates are normalized over the texture space of a mesh, so bake the one of the first
    # object using the material.
    firstUser = next((obj for obj in bpy.context.scene.objects
                      if any(slot.material == material for slot in obj.material_slots)), None)
    mtlExporter = MtlExporter(nodeCtx.exporterCtx)
    with nodeCtx.exporterCtx.objectContext.push(firstUser):
        exportedMaterial, _ = mtlExporter.exportMtl(material, nodeCtx)

    # The grids and bounds of a volume come from its object, so convert the volume for the first one
    volumeShader = None
    cyclesOutput = NodeUtils.getOutputNode(material.node_tree, 'SHADER')
    isVolumeUser = firstUser and ((firstUser.type == 'VOLUME') or getGasDomain(firstUser))
    hasVolume = cyclesOutput and hasVolumeLink(cyclesOutput)
    if isVolumeUser and hasVolume:
        volumeObj = firstUser.evaluated_get(nodeCtx.exporterCtx.dg)
        with nodeCtx.exporterCtx.objectContext.push(volumeObj):
            volumeShader = convertCyclesVolumeShader(nodeCtx, volumeObj, cyclesOutput)
    elif hasVolume:
        operator.report({'WARNING'}, f"The volume of '{material.name}' was not converted. "
                                     "V-Ray renders volumes only on Volume objects and smoke domains.")

    if not (exportedMaterial or volumeShader):
        reportErrors()
        return

    material.use_nodes = True
    material.vray.is_vray_class = True
    material.node_tree.vray.tree_type = 'MATERIAL'

    # The tree is built from the exporter's own output, so its links need no validation or handlers.
    with NodeUtils.DisableAutoConnect(skipLinkHandling=True):
        importContext = ImportContext(material.node_tree, vrsceneDict, isConversion=True)
        _convertMaterialFromDict(importContext, volumeShader.name if volumeShader else None)
        _applyConvertedMtlWrapper(material, vrsceneDict)

    syncObjectUniqueName(material, reset=False)
    syncObjectUniqueName(material.original, reset=False)

    reportErrors()


def convertWorld(world: bpy.types.World, operator: bpy.types.Operator = None):
    """ Convert a native Cycles world into an editable V-Ray world node tree.

        Takes the same export->import round trip as convertMaterial, so an Environment or Sky
        Texture arrives as real V-Ray nodes. Same result world_export produces on the fly, only
        editable. Returns True if converted, False if skipped.
    """
    from vray_blender.exporting.world_convert import convertCyclesWorld
    from vray_blender.exporting.node_export import exportLinkedSocket
    from vray_blender.lib.defs import NodeContext
    from vray_blender.nodes.tree_defaults import addWorldNodeTree

    if world is None or world.vray.is_vray_class:
        return False

    if (env := convertCyclesWorld(world)) is None:
        return False
    envColor, envStrength, envSocket = env

    # Resolve the texture branch before the Cycles tree is replaced.
    vrsceneDict = []
    rootPlugin = None

    if envSocket is not None:
        nodeCtx, vrsceneDict = _conversionNodeContext(world, world.node_tree, 'WORLD')

        with nodeCtx, nodeCtx.push(envSocket.node):
            rootPlugin = exportLinkedSocket(nodeCtx, envSocket)

        if (errors := NodeContext.getErrors()) and operator is not None:
            operator.report({'WARNING'}, f"Converting world '{world.name}':\n\t"
                                         + "\n\t".join(sorted(errors)))

    # Replace the Cycles tree with a V-Ray one and fill in the environment node.
    _removeVRayNodes(world.node_tree)
    addWorldNodeTree(world)
    ntree = world.node_tree
    envNode = next(n for n in ntree.nodes if n.bl_idname == 'VRayNodeEnvironment')

    texNode = None
    if rootPlugin is not None and vrsceneDict:
        with NodeUtils.DisableAutoConnect():
            importContext = ImportContext(ntree, vrsceneDict, isConversion=True)
            fixPluginParams(importContext.vrsceneDict, forceDefaultUVChannel=True)
            texNode = createNode(importContext, getPluginByName(vrsceneDict, rootPlugin.name))

    # 'value' is clamped to 0-1, so anything brighter rides on the multiplier.
    color = envColor * envStrength
    peak = max(color.r, color.g, color.b, 1.0)
    envNode.location.x -= 260

    for sockName in ("Background", "GI", "Reflection", "Refraction"):
        # An unset slot renders black rather than falling back to the background.
        sock = next(s for s in envNode.inputs if s.name == sockName)
        sock.use = True
        if texNode is not None:
            sock.value = (0.0, 0.0, 0.0)
            sock.multiplier = envStrength
            ntree.links.new(texNode.outputs[0], sock)
        else:
            sock.value = (color.r / peak, color.g / peak, color.b / peak)
            sock.multiplier = peak

    arrangeImportedTree(ntree, NodeUtils.getOutputNode(ntree, 'WORLD'))
    return True


def convertLight(light: bpy.types.Light, operator: bpy.types.Operator = None):
    """ Convert a native Blender light to a V-Ray light.

        Mirrors convertMaterial's export->import flow. The light is first 'exported' to a V-Ray light plugin
        description, which is then 'imported' onto the light. A light with a Cycles node tree gets a V-Ray light
        node in that tree, with the textured Emission branches converted to V-Ray nodes linked into it. Any other
        light only has its active V-Ray property group filled in. That includes a light which already has a V-Ray
        light node, so the node and whatever is linked into it are kept.

        Returns True if the light was converted, False if skipped (already a V-Ray light or an
        unsupported light type).
    """
    from vray_blender.exporting.light_convert import getCyclesLightOutput

    # Skip lights that have already been converted to a V-Ray type.
    if light.vray.light_type != 'BLENDER' or light.type not in lib_utils.BlenderToVrayLightType:
        return False

    if getCyclesLightOutput(light) and not NodeUtils.getLightOutputNode(light.node_tree):
        _convertLightNodeTree(light, operator)
    else:
        _convertLightProps(light)

    return True


# Cycles ray visibility and the V-Ray object property that hides the object from the same rays.
_RAY_VISIBILITY_PROPS = (
    ('visible_camera',       'camera_visibility'),
    ('visible_glossy',       'reflections_visibility'),
    ('visible_transmission', 'refractions_visibility'),
)


def convertObjectVisibility(objects: list[bpy.types.Object], lights: list[bpy.types.Object],
                            operator: bpy.types.Operator = None) -> int:
    """ Carry the Cycles ray visibility of 'objects' over to V-Ray.

        Camera, glossy and transmission visibility go to the object's V-Ray visibility properties.
        Shadow visibility goes to the shadow exclusion list of each of 'lights' instead of
        shadows_visibility, which in V-Ray also hides the object from GI. Diffuse and volume
        visibility have no V-Ray equivalent. Linked objects and lights cannot be changed.

        Returns the number of objects converted.
    """
    warnings = []
    converted = set()

    editable = [o for o in objects if o.library is None]
    if len(editable) != len(objects):
        warnings.append(f"{len(objects) - len(editable)} linked object(s) skipped")

    for obj in editable:
        hidden = [vrayAttr for cyclesAttr, vrayAttr in _RAY_VISIBILITY_PROPS if not getattr(obj, cyclesAttr)]
        if hidden:
            props = obj.vray.VRayObjectProperties
            # Every assignment of True adds another Visibility Properties node.
            if not props.use_visibility:
                props.use_visibility = True
            for vrayAttr in hidden:
                setattr(props, vrayAttr, False)
            converted.add(obj.name)

    noShadow = [o for o in editable if not o.visible_shadow]
    if noShadow:
        for light in {o.data for o in lights}:
            vrayLight = light.vray
            if light.library is not None:
                warnings.append(f"light '{light.name}' is linked, its shadows are not excluded")
                continue
            if vrayLight.include_exclude == '0':
                vrayLight.include_exclude = '1'  # Exclude
            elif vrayLight.include_exclude != '1':
                warnings.append(f"light '{light.name}' already has an include list, its shadows are not excluded")
                continue
            items = vrayLight.objectList.selectedItems
            for obj in noShadow:
                if obj.name not in items:
                    vrayLight.objectList.addListItem(bpy.context, obj)
                    items[obj.name].illumination = False
                items[obj.name].shadows = True
        converted.update(o.name for o in noShadow)

    for cyclesAttr, label in (('visible_diffuse', "diffuse"), ('visible_volume_scatter', "volume scatter")):
        if count := sum(1 for o in editable if not getattr(o, cyclesAttr)):
            warnings.append(f"{count} object(s) hidden from {label} rays: V-Ray has no equivalent")

    if warnings and operator is not None:
        operator.report({'WARNING'}, "Converting object properties:\n\t" + "\n\t".join(warnings))

    return len(converted)


def _convertLightProps(light: bpy.types.Light):
    """ Convert a native light onto its active V-Ray property group: the legacy group, or its V-Ray light node's
        group if it has one (getLightPropGroup picks the correct one). """
    from vray_blender.exporting.light_convert import exportBlenderLight

    pluginDesc = exportBlenderLight(light)
    light.vray.light_type = lib_utils.BlenderToVrayLightType[light.type]
    _applyConvertedLightAttrs(pluginDesc, lib_utils.getLightPropGroup(light, pluginDesc['ID']))


def _applyConvertedLightAttrs(pluginDesc: dict, propGroup):
    # 'units' carries an already-converted 'intensity', so its update callback must not rescale it.
    with NodeUtils.DisableAutoConnect():
        pluginAttrsToPropGroup(pluginDesc, propGroup, pluginDesc['ID'])


def _convertLightNodeTree(light: bpy.types.Light, operator: bpy.types.Operator):
    """ Convert a native light with a Cycles node tree into a V-Ray light node tree. """
    from vray_blender.exporting.light_convert import exportBlenderLight
    from vray_blender.lib.defs import NodeContext
    from vray_blender.nodes.tools import selectOnlyNode
    from vray_blender.nodes.tree_defaults import addLightNodeTree

    syncObjectUniqueName(light, reset=False)
    syncObjectUniqueName(light.original, reset=False)

    nodeCtx, vrsceneDict = _conversionNodeContext(light, light.node_tree, 'LIGHT')
    with nodeCtx:
        pluginDesc = exportBlenderLight(light, nodeCtx)

    if (errors := NodeContext.getErrors()) and operator is not None:
        operator.report({'WARNING'}, f"Converting light '{light.name}':\n\t" + "\n\t".join(sorted(errors)))

    light.vray.light_type = lib_utils.BlenderToVrayLightType[light.type]

    # The Cycles nodes stay, as in a converted material. Any V-Ray node already in the tree goes.
    ntree = light.node_tree
    _removeVRayNodes(ntree)
    addLightNodeTree(light)
    lightNode = NodeUtils.getLightOutputNode(ntree)
    _applyConvertedLightAttrs(pluginDesc, getattr(lightNode, pluginDesc['ID']))

    with NodeUtils.DisableAutoConnect():
        deselectNodes(ntree)
        importContext = ImportContext(ntree, vrsceneDict, isConversion=True)
        fixPluginParams(importContext.vrsceneDict, forceDefaultUVChannel=True)

        for attrName, (plugin, label) in pluginDesc['Links'].items():
            texPlugin, outputName = getPluginFromLink(importContext, _pluginLink(plugin))
            # Looked up by attribute: the light nodes also have a hidden socket named "Color".
            sock = getInputSocketByAttr(lightNode, attrName)
            if texPlugin is None or sock is None:
                continue

            createLinkedNode(importContext, sock, outputName, texPlugin)
            # The light node's own field for this value no longer applies, so name the node that holds it now.
            if label and sock.is_linked:
                sock.links[0].from_node.label = label

        if isGroupNodesEnabled():
            _regroupConvertedTree(importContext)
            arrangeImportedTree(ntree, lightNode, appendLeft=True, recurse=True)
        else:
            arrangeImportedTree(ntree, lightNode, appendLeft=True)

    # Keeps the light node's animation channels visible, as addLightNodeTree does.
    selectOnlyNode(ntree, lightNode)

    syncObjectUniqueName(light, reset=False)
    syncObjectUniqueName(light.original, reset=False)


def _convertMaterialFromDict(importContext: ImportContext, volumeShaderName: str = None):
    fixPluginParams(importContext.vrsceneDict, forceDefaultUVChannel=True)
    deselectNodes(importContext.nodeTree)

    endNodePluginDesc = None
    for pluginDesc in importContext.vrsceneDict:
        if pluginDesc['ID']=='MtlSingleBRDF':
            endNodePluginDesc = pluginDesc
    if (endNodePluginDesc is None) and (volumeShaderName is None):
        return

    outputNode = importContext.nodeTree.nodes.new('VRayNodeOutputMaterial')
    if endNodePluginDesc is not None:
        brdfName = endNodePluginDesc['Attributes']['brdf']
        matPlugin = getPluginByName(importContext.vrsceneDict, brdfName)
        mtlNode = createNode(importContext, matPlugin)
        importContext.nodeTree.links.new(mtlNode.outputs['BRDF'], outputNode.inputs['Material'])
    if volumeShaderName is not None:
        volumeNode = createNode(importContext, getPluginByName(importContext.vrsceneDict, volumeShaderName))
        importContext.nodeTree.links.new(volumeNode.outputs['Volume'], outputNode.inputs['Volume'])

    # When group nodes are enabled, rebuild the Cycles node groups as V-Ray groups
    # before laying out the tree, then lay out the top tree and every inner group tree.
    if isGroupNodesEnabled():
        _regroupConvertedTree(importContext)
        arrangeImportedTree(importContext.nodeTree, outputNode, appendLeft=True, recurse=True)
    else:
        arrangeImportedTree(importContext.nodeTree, outputNode, appendLeft=True)


def _regroupConvertedTree(importContext: ImportContext):
    """ Reconstruct nested V-Ray groups in the converted material tree from the
        per-plugin GroupPath captured during conversion (see _conversionNodeContext).

        Each converted plugin carries a 'GroupPath', a tuple of (instanceName,
        groupDefName) describing which Cycles ShaderNodeGroup instance(s) it came
        from. Nodes are folded back into nested V-Ray groups deepest-first, so a
        child group node is copied (with its node_tree preserved) into its parent
        group. The group construction reuses makeGroupFromNodes, the same code path
        as the interactive 'Make Group' operator.
    """

    nodeTree = importContext.nodeTree

    # groupPathByNode holds only the nodes that came from a group, plugin nodes and Transform helpers alike.
    # Tree-level anchors are never grouped.
    pathByNode = {n: p for n, p in importContext.groupPathByNode.items()
                  if n.bl_idname not in NON_GROUPABLE_NODE_TYPES}

    if not pathByNode:
        return

    # Every distinct group instance is a non-empty prefix of some node's path.
    instancePaths = set()
    for groupPath in pathByNode.values():
        for depth in range(1, len(groupPath) + 1):
            instancePaths.add(groupPath[:depth])

    # Deepest paths first, so a child group exists as a VRayNodeGroup in the flat tree before its parent
    # is built and folds it in.
    for path in sorted(instancePaths, key=len, reverse=True):
        members = [n for n, p in pathByNode.items() if p == path]
        if not members:
            continue

        groupName = path[-1][1]  # the Cycles group definition (node_tree) name
        groupNode = makeGroupFromNodes(nodeTree, members, VRAY_GROUP_TREE_TYPE, groupName)
        if groupNode is None:
            continue

        # The consumed members were moved into the new group; the group node itself
        # belongs to the parent instance so the next (shallower) pass folds it in.
        for n in members:
            del pathByNode[n]
        if parentPath := path[:-1]:
            pathByNode[groupNode] = parentPath


def _applyConvertedMtlWrapper(material: bpy.types.Material, vrsceneDict):
    """ Move a converted MtlWrapper onto the material's Mtl Wrapper options and switch them on. """
    wrapperDesc = next((p for p in vrsceneDict if p['ID'] == 'MtlWrapper'), None)
    if wrapperDesc is None:
        return

    propGroup = material.vray.MtlWrapper
    pluginAttrsToPropGroup(wrapperDesc, propGroup, 'MtlWrapper')
    propGroup.use = True


def _removeVRayNodes(nodeTree: bpy.types.NodeTree):

    vrayNodes = [n for n in nodeTree.nodes if isVrayNode(n)]

    for n in vrayNodes:
        nodeTree.nodes.remove(n)
