# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
import os
from dataclasses import dataclass
from vray_blender.lib import blender_utils
from vray_blender.nodes.sockets import VRaySocketUse, VRaySocketMult
from vray_blender.nodes.tools import isVraySocket

from vray_blender import debug

_DEBUG_OUTPUT = True         # Turn debug logs on and enable lowest verbosity level
_DEBUG_LEVEL_VERBOSE = False # Enable verbose log level


# ----------------------------------------------------------------------------
# Upgrade scope + per-datablock version gate
#
# A "scope" restricts which datablocks an upgrade run touches, and supplies the
# version assumed for datablocks that were never stamped. Two callers:
#   - Full file load: no scope (all datablocks), default version = the scene number.
#     The orchestrator only runs scripts in (sceneNumber, addonNumber], so the gate
#     is always-true and behaviour is identical to the pre-per-datablock code.
#   - Append/link: scope = the imported datablocks (by session_uid), default version
#     = 0 (oldest), so the whole chain is (re)evaluated per imported item.
# The orchestrator calls setCurrentScriptNum() before each script's check()/run(),
# so scripts gate their datablock iterations through scopedForUpgrade().
# ----------------------------------------------------------------------------

# session_uid set of in-scope datablocks, or None meaning "all datablocks".
_scopeUids = None
# Version assumed for a datablock that has never been stamped.
_scopeDefaultVersion = 0
# The upgrade script number currently being run (set by the orchestrator).
_currentScriptNum = 0


class UpgradeScope:
    """ Context manager activating an append/link upgrade scope for its duration. """
    def __init__(self, uids, defaultVersion: int):
        self._uids = uids
        self._defaultVersion = defaultVersion

    def __enter__(self):
        beginScope(self._uids, self._defaultVersion)
        return self

    def __exit__(self, *args):
        endScope()


def beginScope(uids, defaultVersion: int):
    global _scopeUids, _scopeDefaultVersion
    _scopeUids = uids
    _scopeDefaultVersion = defaultVersion


def endScope():
    global _scopeUids, _scopeDefaultVersion, _currentScriptNum
    _scopeUids = None
    _scopeDefaultVersion = 0
    _currentScriptNum = 0


def isImportScopeActive() -> bool:
    """ True while an append/link scope is active (i.e. not a full-file upgrade). """
    return _scopeUids is not None


def setCurrentScriptNum(scriptNum: int):
    global _currentScriptNum
    _currentScriptNum = scriptNum


def savedWithVRay(scene) -> bool:
    """ True if `scene` was saved with V-Ray. Upgrade scripts that keep the look of an old
        default use this to leave brand new and non-V-Ray scenes on the new default: they run
        the whole chain too, since an unstamped scene reports upgrade number 1. """
    from vray_blender.version import getSceneVersionString
    # Only the active scene is stamped on save; on a full load it speaks for the whole file.
    return bool(getSceneVersionString(scene)) or \
        (not isImportScopeActive() and bool(getSceneVersionString()))


def scoped(collection):
    """ Yield only the in-scope datablocks of `collection` (all of them when no
        scope is active). """
    if _scopeUids is None:
        yield from collection
    else:
        for db in collection:
            if db.session_uid in _scopeUids:
                yield db


def scopedForUpgrade(collection):
    """ Yield in-scope datablocks of `collection` that have not yet had the current
        upgrade script applied. Upgrade scripts iterate this instead of
        `bpy.data.<collection>` directly. Datablocks without a V-Ray version field
        (e.g. geometry node trees in bpy.data.node_groups) are skipped. """
    from vray_blender.version import getDatablockUpgradeNumber, getSceneUpgradeNumber
    for db in scoped(collection):
        # A scene keeps its number on the Exporter.
        if isinstance(db, bpy.types.Scene):
            if int(getSceneUpgradeNumber(db)) < _currentScriptNum:
                yield db
            continue

        vrayProps = getattr(db, 'vray', None)
        if vrayProps is None or not hasattr(vrayProps, 'upgradeNumber'):
            continue
        if getDatablockUpgradeNumber(db, _scopeDefaultVersion) < _currentScriptNum:
            yield db


def vrayNodeTrees(scopeFn):
    """ Yield the node trees of the materials, worlds and lights and the node groups that scopeFn
        (scoped or scopedForUpgrade) lets through.
    """
    for collection in (bpy.data.materials, bpy.data.worlds, bpy.data.lights):
        for block in scopeFn(collection):
            if ntree := getattr(block, 'node_tree', None):
                yield ntree
    yield from scopeFn(bpy.data.node_groups)


def stampScopedDatablocks(toNum: int):
    """ Mark every in-scope V-Ray datablock as upgraded through `toNum`. Called once
        at the end of an append/link upgrade so imported data carries its version. """
    from vray_blender.version import setDatablockUpgradeNumber, setSceneUpgradeNumber
    for collection in (bpy.data.materials, bpy.data.objects, bpy.data.lights,
                       bpy.data.worlds, bpy.data.cameras, bpy.data.node_groups):
        for db in scoped(collection):
            vrayProps = getattr(db, 'vray', None)
            if vrayProps is not None and hasattr(vrayProps, 'upgradeNumber'):
                setDatablockUpgradeNumber(db, toNum)

    setSceneUpgradeNumber(toNum)


@dataclass
class UpgradeContext:
    """ Context data about the current upgrade. """
    nodeTree: bpy.types.NodeTree
    nodeTreeName: str
    nodeTreeType: str

    # The whole "nodes" section of the upgrade info dict
    nodesUpgradeInfo: dict

    # The node type being currently upgraded
    currentNodeType: str = ''

    # The name of the property being currently upgraded
    currentPropName: str = ''

    @property
    def nodeUpgradeInfo(self):
        assert self.currentNodeType != ''
        return self.nodesUpgradeInfo[self.currentNodeType]


@dataclass
class NodeLink:
    fromNodeName: str
    fromSockName: str
    fromSockAttr: str
    toNodeName: str
    toSockName: str
    toSockAttr: str

# Logging functions are intentionally left public so that they can be used by 
# custom upgrade code.
def logMsg(msg: str):
    """ Log message at low verbosity """
    if _DEBUG_OUTPUT:
        debug.printDebug(f"UPDATE: {msg}")


def logVerboseMsg(msg: str):
    """ Log message at full verbosity """
    if _DEBUG_OUTPUT and _DEBUG_LEVEL_VERBOSE:
        debug.printDebug(f"UPDATE:   {msg}")


def _safeGetVrayAttr(socket: bpy.types.NodeSocket):
    return socket.vray_attr if isVraySocket(socket) else ""


def _getNodeLinksInfo(node: bpy.types.Node):
    """ Returns a list of all links of a node. """

    nodeLinks: list[NodeLink] = []

    for socketGroup in (node.inputs, node.outputs):
        for sock in [s for s in socketGroup if s.is_linked]:
            nodeLinks.extend([NodeLink( link.from_node.name, link.from_socket.name, _safeGetVrayAttr(link.from_socket),
                                        link.to_node.name, link.to_socket.name, _safeGetVrayAttr(link.to_socket) )
                                for link in sock.links])
    return nodeLinks


def _upgradeNodeTree(ctx: UpgradeContext):
    """ Upgrade a single node tree """

    assert ctx is not None
    assert ctx.nodesUpgradeInfo is not None

    # Make a copy of the collection because the original one will be modified while
    # we are processing the list.
    nodesList = list(ctx.nodeTree.nodes)

    for node in nodesList:
        if node.bl_idname in ctx.nodesUpgradeInfo.keys():
            upgradeNode(ctx, node)


def upgradeNode(ctx: UpgradeContext, node: bpy.types.Node):
    """ Upgrade a single node by creating a new node of the same type, copying
        properties and links from the old node and then deleting the old node.
        Custom upgrade functions are invoked at specific points of the upgrade.
    """

    from vray_blender.nodes.nodes import vrayNodeCopy
    from vray_blender.nodes.tools import deselectNodes

    assert ctx is not None
    assert node is not None

    logVerboseMsg(f"Updating node '{node.name}' [{node.bl_idname}]")

    ctx.currentNodeType = node.bl_idname

    # Create a new node of the same type
    nodeTree = ctx.nodeTree
    
    deselectNodes(nodeTree)
    
    newNode = nodeTree.nodes.new(node.bl_idname)
    newNode.location = node.location
    newNode.location.x = node.location.x - (newNode.width - node.width) # right-align node

    # Run custom script to process any data that is not part of the plugin properties
    if ctx.nodeUpgradeInfo and (fnPreCopyNode := ctx.nodeUpgradeInfo.get('node_pre_copy', None)):
        fnPreCopyNode(ctx, node, newNode)

    # Copy node properties and set up/tear down any changed links.
    _copyNode(ctx, node, newNode)

    # Store existing node data that will need to be restored on the new node
    # once the old node is deleted.
    nodeLinks = _getNodeLinksInfo(node)
    nodeName     = node.name
    nodeLabel    = node.label

    # Call the custom copy procedure AFTER the properties have been copied so that it could
    # override any values if necessary.
    vrayNodeCopy(newNode, node)

    # Transfer all animation f-curves from the old to the new node. We need to map old sockets
    # to new ones and replace the socket index in the f-curve data path.
    _transferAnimations(ctx.nodeTree, node, newNode)

    # F-curves data paths directly use the name of the node to store animations so they are first
    # change to point to the new node's name and then brough back to point back to the original node.
    # Without doing so they will just be deleted when we remove the old node.
    newTmpNodeName = newNode.name

    nodeTree.nodes.remove(node)
    newNode.name     = nodeName
    newNode.label    = nodeLabel

    # Recreate node links on the new node
    failedLinks = _createNodeLinks(ctx, nodeLinks)

    # Change back the f-curve data paths to use the original node's name.
    for fcurve in blender_utils.getFCurves(ctx.nodeTree):
        fcurve.data_path = fcurve.data_path.replace(newTmpNodeName, nodeName)

    # Run custom script to process any data that is not part of the plugin properties
    if ctx.nodeUpgradeInfo and (fnPostCopyNode := ctx.nodeUpgradeInfo.get('node_post_copy', None)):
        fnPostCopyNode(ctx, nodeLinks, newNode)


    if failedLinks:
        logMsg("Failed to create some links:")
        for l in failedLinks:
            logMsg(f"  {l}")


def _copyNode(ctx: UpgradeContext, srcNode: bpy.types.Node, targetNode: bpy.types.Node):
    """ Copy node properties (both property group and sockets) between nodes.
        Socket links are NOT copied by this function but new links may be added
        or old one removed by the custom processing functions if necessary.
    Args:
        srcNode (bpy.types.Node): source for the copy operation
        targetNode (bpy.typesNode): destination for the copy operation
        nodeType (str): the type name of the node (bl_idname)
    """
    from vray_blender.plugins import getPluginModule, getPluginAttr
    from vray_blender.lib.attribute_utils import isOutputAttribute

    assert ctx is not None
    assert srcNode is not None
    assert targetNode is not None

    # Skip custom V-Ray nodes that don't correspond to actual V-Ray plugins
    if srcNode.vray_plugin == 'NONE':
        return

    sourceProps = getattr(srcNode, srcNode.vray_plugin)
    targetProps = getattr(targetNode, targetNode.vray_plugin)

    if not hasattr(targetProps, "__annotations__"):
        debug.printDebug(f"\tNo anotations for Node {ctx.nodeTreeName::}{srcNode}")
        return

    sourcePropertyNames = list(sourceProps.__annotations__.keys())
    pluginModule = getPluginModule(srcNode.vray_plugin)

    # Copy meta sockets (the ones not directly backed by vray properties)
    for srcSocket in [s for s in srcNode.inputs if isVraySocket(s)]:
        if srcSocket.vray_attr not in sourcePropertyNames or isinstance(srcSocket, (VRaySocketUse, VRaySocketMult)):
            if fnCopy := getattr(srcSocket, 'copy', None):
                if targetSocket := next((s for s in targetNode.inputs if (not s.is_linked) and (s.name.lower() == srcSocket.name.lower())), None):
                    logVerboseMsg(f"Copy socket: {srcNode.name} => {targetNode.name} {srcSocket.vray_attr}")
                    fnCopy(targetSocket)

    # Iterate over old node's properties. Due to backward compatibility requirements
    # for V-Ray plugins, the old node's properties must be a strict subset of
    # the old node's properties. Any newly added properties can be handled in the
    # node's post-process callback.
    for propName in sourcePropertyNames:

        try:
            if ctx.nodeUpgradeInfo and (fnUpgrade := ctx.nodeUpgradeInfo.get('attributes', {}).get(propName, None)):
                # A custom upgrade function is defined for this attribute, call it instead of the generic upgrade.
                ctx.currentPropName = propName
                fnUpgrade(ctx, srcNode, targetNode)
            elif not(isOutputAttribute(pluginModule, propName)): # Outputs don't have a value that can be copied
                if (attrDesc := getPluginAttr(pluginModule, propName)) and (attrDesc['type'] == 'TEMPLATE'):
                    logVerboseMsg(f"Copy template: {srcNode.name} => {targetNode.name} {propName}")

                    srcProp    = getattr(sourceProps, propName)
                    targetProp = getattr(targetProps, propName, None)

                    assert targetProp is not None

                    # Call the optional 'copy' method of the template
                    if hasattr(srcProp, 'copy'):
                        srcProp.copy(targetProp)
                else:
                    logVerboseMsg(f"Copy attribute: {srcNode.name} => {targetNode.name} {propName}")
                    setattr(targetProps, propName, getattr(sourceProps, propName))
        except Exception as ex:
            debug.printError(f"Failed to copy property {ctx.nodeTreeType} :: {ctx.nodeTreeName} :: {srcNode.name} :: {propName}: {ex}")
            pass


def _transferAnimations(obj, oldNode, newNode):
    fcurves = blender_utils.getFCurves(obj)
    if not fcurves:
        return
    for i, oldSock in enumerate(oldNode.inputs):
        for j, newSock in enumerate(newNode.inputs):
            if oldSock.vray_attr and oldSock.vray_attr == newSock.vray_attr:
                for fcurve in fcurves:
                    if oldNode.name in fcurve.data_path and f'inputs[{i}]' in fcurve.data_path:
                        fcurve.data_path = fcurve.data_path.replace(
                            f'inputs[{i}]',
                            f'inputs[{j}]'
                        ).replace(oldNode.name, newNode.name)
                break


def _createNodeLinks(ctx: UpgradeContext, nodeLinks: list[bpy.types.NodeLink]):
    assert ctx.nodeTree is not None
    assert nodeLinks is not None

    failedLinks = []

    for link in nodeLinks:
        try:
            fromNode = ctx.nodeTree.nodes[link.fromNodeName]
            toNode = ctx.nodeTree.nodes[link.toNodeName]
            if toNode and fromNode:

                # Search first by vray attribute name and then by lowercase socket name (meta sockets don't have an underlying  vray attribute)
                toSocket = next((s for s in toNode.inputs if (isVraySocket(s) and (s.vray_attr) and (s.vray_attr == link.toSockAttr)) or 
                                                                (s.name.lower() == link.toSockName.lower())), None)

                if len(fromNode.outputs) > 1:
                    fromSocket = next((s for s in fromNode.outputs if (isVraySocket(s) and (s.vray_attr) and (s.vray_attr == link.fromSockAttr)) or
                                                                (s.name.lower() == link.fromSockName.lower())), None)
                else:
                    # For nodes with just a default output, do not try to match the socket by name
                    fromSocket = fromNode.outputs[0]

                if toSocket is None:
                    failedLinks.append(f"'{toNode.name}' doesn't have input socket '{link.toSockName}' connected to '{fromNode.name}'")
                    continue
                if fromSocket is None:
                    failedLinks.append(f"'{fromNode.name}' doesn't have output socket '{link.fromSockName}' connected to '{toNode.name}'")
                    continue
                ctx.nodeTree.links.new(fromSocket, toSocket)
        except Exception as e:
            failedLinks.append(f"'{link.fromNodeName}' couldn't be connected to '{link.toNodeName}'\nException: {e}")

    return failedLinks


def _hasUpgradeableNodes(obj, upgradeInfo: dict) -> bool:
    if isinstance(obj, bpy.types.NodeTree):
        ntree = obj
    else:
        ntree = getattr(obj, 'node_tree', None)
    if not ntree or not hasattr(ntree, 'vray'):
        return False
    return any([n for n in ntree.nodes if n.bl_idname in upgradeInfo['nodes'].keys()])


def upgradeScene(upgradeInfo: dict):
    """ Upgrade the scene according to the upgrade configuration data provided.

        The upgrade consists of walking all node trees in the scene, locating the nodes
        of types included in the upgradeInfo list, recreating them while optionally
        running custom upgrade actions for each node/property, and finally recreating
        all links to other nodes in the tree.

        NOTE: There may be upgrade scenarios currently not covered by this algorithm.
        We will evolve the procedure as the need arises.

        Structure of upgradeInfo (pseudocode):

        {
            "nodes": {
                "Node1.bl_idname": {
                    "attributes": {
                        "attr1_name": attr1UpgradeFunction(upgradeContext, oldNode, newNode),
                        "attr2_name": attr2UpgradeFunction(upgradeContext, oldNode, newNode)
                    },
                    "node_pre_copy": nodePreCopyFunction(upgradeContext, oldNode, newNode)
                },
                "Node2.bl_idname": {
                    ...
                }
            }
        }
    """


    logVerboseMsg("Updating scene materials ...")
    for material in scopedForUpgrade(bpy.data.materials):
        if material.use_nodes and _hasUpgradeableNodes(material, upgradeInfo):
            logVerboseMsg(f"Updating material '{material.name}'")
            _upgradeNodeTree(UpgradeContext(nodeTree     = material.node_tree,
                                            nodeTreeName = material.name,
                                            nodeTreeType = 'Material',
                                            nodesUpgradeInfo  = upgradeInfo['nodes']))


    logVerboseMsg("Updating scene lights ...")
    for light in scopedForUpgrade(bpy.data.lights):
        if _hasUpgradeableNodes(light, upgradeInfo):
            logVerboseMsg(f"Updating light '{light.name}'")
            _upgradeNodeTree(UpgradeContext(nodeTree     = light.node_tree,
                                            nodeTreeName = light.name,
                                            nodeTreeType = 'Light',
                                            nodesUpgradeInfo  = upgradeInfo['nodes']))


    logVerboseMsg("Updating scene worlds ...")
    for world in scopedForUpgrade(bpy.data.worlds):
        if getattr(world, 'use_nodes', False) and _hasUpgradeableNodes(world, upgradeInfo):
            logVerboseMsg(f"Updating world '{world.name}'")
            _upgradeNodeTree(UpgradeContext(nodeTree     = world.node_tree,
                                            nodeTreeName = world.name,
                                            nodeTreeType = 'World',
                                            nodesUpgradeInfo  = upgradeInfo['nodes']))

    logVerboseMsg("Updating scene object node trees ...")
    for group in scopedForUpgrade(bpy.data.node_groups):
        if hasattr(group, 'vray') and (group.vray.tree_type == 'OBJECT') and _hasUpgradeableNodes(group, upgradeInfo):
            logVerboseMsg(f"Updating object node tree '{group.name}'")
            _upgradeNodeTree(UpgradeContext(nodeTree     = group,
                                            nodeTreeName = group.name,
                                            nodeTreeType = 'Node tree',
                                            nodesUpgradeInfo  = upgradeInfo['nodes']))

    logMsg("Update complete")


def sceneNeedsUpgrade(upgradeInfo: dict):
    """ Return True if the (in-scope) data contains node trees that need upgrading. """
    for material in scopedForUpgrade(bpy.data.materials):
        if material.use_nodes and _hasUpgradeableNodes(material, upgradeInfo):
            return True

    for light in scopedForUpgrade(bpy.data.lights):
        if _hasUpgradeableNodes(light, upgradeInfo):
            return True

    for world in scopedForUpgrade(bpy.data.worlds):
        if getattr(world, 'use_nodes', False) and _hasUpgradeableNodes(world, upgradeInfo):
           return True

    for group in scopedForUpgrade(bpy.data.node_groups):
        if hasattr(group, 'vray') and _hasUpgradeableNodes(group, upgradeInfo):
            return True
    return False


# True while a source .blend is read (_readSourceBaselineVersion, readSourceCurvesData). Reading
# it links data and re-fires blend_import_post; this guards the reentry.
_readingSourceFile = False


def isReadingSourceFile() -> bool:
    return _readingSourceFile


def _importedUpgradeNumber(uids: set) -> int | None:
    """ The upgrade number the datablocks 'uids' are upgraded from, the lowest one stamped on their
        V-Ray datablocks and scenes. None if a datablock has no number of its own; the version of
        the file it came from is needed then.
    """
    from vray_blender import UPGRADE_NUMBER
    from vray_blender.version import getSceneUpgradeNumber

    nums = [int(getSceneUpgradeNumber(s)) for s in bpy.data.scenes if s.session_uid in uids]
    for collection in (bpy.data.materials, bpy.data.objects, bpy.data.lights,
                       bpy.data.worlds, bpy.data.cameras, bpy.data.node_groups):
        for db in collection:
            if db.session_uid not in uids:
                continue
            vrayProps = getattr(db, 'vray', None)
            if vrayProps is None or not hasattr(vrayProps, 'upgradeNumber'):
                continue
            if not vrayProps.is_property_set('upgradeNumber'):
                return None
            nums.append(vrayProps.upgradeNumber)
    return min(nums, default=UPGRADE_NUMBER)


def upgradeFromSource(sourcePath: str, uids: set):
    """ Upgrade the datablocks 'uids' that came from 'sourcePath' from the version they were saved
        with, the same way a loaded file is upgraded from its scene's number.
    """
    from vray_blender import version

    fromNum = _importedUpgradeNumber(uids)
    if fromNum is None:
        fromNum = _readSourceBaselineVersion(sourcePath)

    if fromNum < int(version.getAddonUpgradeNumber()):
        version.upgradeImportedData(uids, fromNum)


def upgradeLinkedData():
    """ Linked datablocks are read from their library on every load, in the format the library was
        saved with, and are never written back. Upgrade them in memory, as linking them did.
    """
    uidsByLib = {}
    for item in _iterLinkedIds():
        uidsByLib.setdefault(item.library, set()).add(item.session_uid)

    for lib, uids in uidsByLib.items():
        # The path of an indirectly linked library is relative to the library that links it.
        upgradeFromSource(bpy.path.abspath(lib.filepath, library=lib.parent), uids)


def _iterLibraryIds(lib: bpy.types.Library):
    """ Yield every datablock that belongs to 'lib'. """
    for prop in bpy.data.bl_rna.properties:
        if prop.type != 'COLLECTION':
            continue
        for item in getattr(bpy.data, prop.identifier, ()):
            if isinstance(item, bpy.types.ID) and item.library == lib:
                yield item


def _iterLinkedIds():
    """ Yield every linked datablock, of any library. """
    for prop in bpy.data.bl_rna.properties:
        if prop.type != 'COLLECTION':
            continue
        for item in getattr(bpy.data, prop.identifier, ()):
            if isinstance(item, bpy.types.ID) and item.library:
                yield item


def _linkedIdUids() -> set:
    """ session_uid of every linked datablock, taken before a source file is read so that the
        read removes only what it linked itself.
    """
    return {item.session_uid for item in _iterLinkedIds()}


def _removeLinkedOrphans(lib: bpy.types.Library, keep: set):
    """ Remove the datablocks of 'lib' that nothing references any more.

        Linking a scene also brings in everything it referenced, and that stays behind after the
        append, carrying static ids that cannot be corrected in linked data. Scoped to this one
        library and to datablocks with no users at all (a fake user counts as one), which is what
        Blender itself drops on save - it never writes unused linked data. Datablocks in 'keep'
        were linked before the read, e.g. a material the user just linked and has not assigned yet.
    """
    while orphans := [id for id in _iterLibraryIds(lib) if id.users == 0 and id.session_uid not in keep]:
        bpy.data.batch_remove(orphans)


def _removeLinkedIds(ids: list, keep: set):
    """ Remove datablocks linked only to be read, what they pulled in, and their library
        (kept if a real link operation still references it). Datablocks in 'keep' stay: the read
        reuses a scene the user has already linked from the same file.
    """
    libs = {id.library for id in ids if id.library}
    bpy.data.batch_remove([id for id in ids if id.session_uid not in keep])
    for lib in libs:
        _removeLinkedOrphans(lib, keep)
        if lib.users == 0:
            try:
                bpy.data.libraries.remove(lib)
            except Exception:
                pass


def _readSourceBaselineVersion(sourcePath: str) -> int:
    """ Peek the source .blend an append/link came from and return the lowest V-Ray
        scene upgrade number found - the version the imported data was created with,
        so already-applied upgrade scripts are not re-run (which would corrupt the
        data). Returns 0 if it can't be read (falls back to the whole chain).

        A file without scenes is a partial write from a running session - the copy buffer
        (Ctrl+C) or bpy.data.libraries.write - so its data is already current.
    """
    global _readingSourceFile
    from vray_blender import version

    if not sourcePath or not os.path.exists(sourcePath):
        return 0

    nums = []
    linkedBefore = _linkedIdUids()
    _readingSourceFile = True
    try:
        try:
            with bpy.data.libraries.load(sourcePath, link=True) as (dataFrom, dataTo):  # type: ignore[func-returns-value]
                if not dataFrom.scenes:
                    return int(version.getAddonUpgradeNumber())
                dataTo.scenes = list(dataFrom.scenes)
        except Exception:
            return 0
        linkedScenes = [s for s in bpy.data.scenes
                        if s.library and bpy.path.abspath(s.library.filepath, library=s.library.parent) == sourcePath]
        for scene in linkedScenes:
            nums.append(int(version.getSceneUpgradeNumber(scene)))
        _removeLinkedIds(linkedScenes, linkedBefore)
    finally:
        _readingSourceFile = False

    return min(nums) if nums else 0


def readSourceCurvesData(sourcePath: str) -> dict:
    """ Return {curves node name: encoded curve} from the hidden curves tree of the source .blend.

        Files saved before the curves were stored on their nodes have them only there, and append
        does not bring that tree along: the nodes refer to it by name, not by pointer.
    """
    global _readingSourceFile
    from vray_blender.nodes.curves_node import _CURVES_NODE_TREE_NAME, encodeMapping

    if not sourcePath or not os.path.exists(sourcePath):
        return {}

    linkedBefore = _linkedIdUids()
    _readingSourceFile = True
    try:
        try:
            with bpy.data.libraries.load(sourcePath, link=True) as (dataFrom, dataTo):  # type: ignore[func-returns-value]
                dataTo.node_groups = [name for name in dataFrom.node_groups if name == _CURVES_NODE_TREE_NAME]
        except Exception:
            return {}
        if not (linked := [tree for tree in dataTo.node_groups if tree]):
            return {}
        curvesData = {n.name: encodeMapping(n.mapping) for n in linked[0].nodes}
        _removeLinkedIds(linked, linkedBefore)
    finally:
        _readingSourceFile = False

    return curvesData
