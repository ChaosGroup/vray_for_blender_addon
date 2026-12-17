# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
import functools
import operator
import time

from vray_blender import debug
from vray_blender.exporting.tools import (getInputSocketByName, getFarNodeLink,
                                          getInputSocketByAttr)
from vray_blender.exporting.update_tracker import UpdateTracker, UpdateFlags, UpdateTarget
from vray_blender.lib import attribute_types, lib_utils, color_utils
from vray_blender.lib.attribute_types import AllNodeInputTypes, NodeOutputTypes, getSocketType
from vray_blender.lib.attribute_utils import (getAttrDisplayName, formatAttributeName, stripOutputPrefix,
    getPreservedRefAttrs, ShowHiddenEnumItems)
from vray_blender.lib.condition_processor import isCondition
from vray_blender.lib.sys_utils import importFunction
from vray_blender.nodes.tools import isVrayNode, isVraySocket, getSocketPanel, OBJECT_TREE_TYPES, getNodeByType
from vray_blender.lib.blender_utils import isNonGeometryExportedAsGeometry, tagUsersForUpdate
# Moved to nodes/tools.py and lib/, re-exported for the modules that import them from here
from vray_blender.nodes.tools import createNode as createNode, getObjectsFromSelector as getObjectsFromSelector
from vray_blender.lib.plugin_utils import getNonExportablePluginProperties as getNonExportablePluginProperties


class PropertyContext:
    """ Provides access to the plugin properties' underlying Blender data. This class is needed
        because the properties shown in the UI may be backed up by either fields
        in a property group, or by input node sockets. The socket always takes precedence.
    """
    def __init__(self, propGroup, node: bpy.types.Node = None):
        """ @param propGroup - VRay plugin property group
            @param node - (optional) the parent node of the property group
        """
        self.node = node
        self.propGroup = propGroup

    def get(self, attrName: str):
        if sock := getInputSocketByAttr(self.node, attrName) if self.node else None:
            return sock.value
        return getattr(self.propGroup, attrName)

    def set(self, attrName, newValue):
        """ Set a new value to the property. If the new value is the same as the old one,
            the property is not set. This allows to break the infinite updates sequence
            when updating linked properties.
        """
        if sock := getInputSocketByAttr(self.node, attrName) if self.node else None:
            if newValue != sock.value:
                sock.value = newValue
        else:
            if newValue != getattr(self.propGroup, attrName):
                setattr(self.propGroup, attrName, newValue)

    def safeSetColor(self, attrName, newColor):
        """ Color format (RGB or RGBA) may not match between sockets and property groups.
            This method will convert the color to the target format before setting the new value.

            @param newColor - 3 or 4 component color tuple
        """
        color = self.get(attrName)
        safeColor = color_utils.toRGB(newColor) if len(color) == 3 else color_utils.toRGBA(newColor)
        self.set(attrName, safeColor)



def getNodeOfPropGroup(propGroup: dict):
    """ Return the parent node of a VRay property group. """

    if isinstance(propGroup.id_data, bpy.types.NodeTree) and hasattr(propGroup,'parent_node_id'):
        parentNtree = propGroup.id_data
        return next((n for n in parentNtree.nodes if hasattr(n, "unique_id") and (n.unique_id == propGroup.parent_node_id)), None)

    return None


def getPropGroupOfNode(node: bpy.types.Node):
    assert isVrayNode(node)

    if node.vray_plugin != '':
        return getattr(node, node.vray_plugin)

    return None


def getPluginTypeOfNode(node: bpy.types.Node):
    """ Returns the vray plugin type associated with the node """
    vrayPlugin = getattr(node, 'vray_plugin', None)
    if vrayPlugin and vrayPlugin != 'NONE':
        return vrayPlugin
    return None


def getOriginalNode(evaluatedNode: bpy.types.Node):
    """ Returns the original node corresponding to a node in the depsgraph.
        This is necessary e.g. to change properties on the node during export.
    """
    eval_tree = evaluatedNode.id_data
    orig_tree = eval_tree.original

    if evaluatedNode.name in orig_tree.nodes:
        return orig_tree.nodes[evaluatedNode.name]
    
    return None


def getUpdateCallbackPropertyContext(updateSource, pluginType) -> PropertyContext:
    """ Create a PropertyContext for the update source

    @param updateSource - the 'self' parameter to an update callback, either a VRay property group
                            or an input node socket
    @param pluginType - the type of the plugin
    """
    node = None
    propGroup = None

    if isinstance(updateSource, bpy.types.NodeSocket):
        propGroup = getattr(updateSource.node, pluginType)
        node = updateSource.node
    else:
        propGroup = updateSource
        node = getNodeOfPropGroup(updateSource)

    return PropertyContext(propGroup, node)


def areNodesInterconnected(fromNode: bpy.types.Node, toNode: bpy.types.Node):
    """
    Check if two nodes are linked directly or indirectly (through other nodes). The check is
    done for any connection starting at an output socket of fromNode and ending at an input
    socket of toNode that is enabled for export.

    @param fromNode (bpy.types.Node) - The node from whose output sockets to start the search
    @param toNode (bpy.types.Node) - The end node for the search.
    """
    assert fromNode != toNode, "A node cannot be connected to itself."

    if (fromNode is None) or (toNode is None):
        return False

    # NodeSocket.links is implemented in Python and rescans the whole tree's link list on every
    # access, so asking it at every step made this walk O(depth * links) per call, and it runs for
    # every node on every tree update. Read the tree's links once and walk them as plain data.
    linksByFromNode = {}
    for link in fromNode.id_data.links:
        linksByFromNode.setdefault(link.from_node.name, []).append(link)

    visited = {fromNode.name}
    pending = [fromNode.name]
    while pending:
        for link in linksByFromNode.get(pending.pop(), ()):
            # Skip an inactive link, but keep checking the others.
            toSock = link.to_socket
            if isVraySocket(toSock) and not toSock.hasActiveFarLink(link):
                continue

            nextNode = link.to_node
            if nextNode == toNode:
                return True

            if nextNode.name not in visited:
                visited.add(nextNode.name)
                pending.append(nextNode.name)

    return False


def getNearLink(fromSock: bpy.types.NodeSocket, toSock: bpy.types.NodeSocket):
    """ Return the direct link between two sockets, if any. """
    return next((l for l in toSock.links if l.from_socket == fromSock), None)


def createFakeName():
    return ".VRayFakeTexture@%s" % lib_utils.getUUID()


def createFakeTextureAttribute(cls, attrName='texture', updateFunc=None):
    cls.__annotations__[attrName] = bpy.props.PointerProperty(
        name = "Texture",
        type = bpy.types.Texture,
        description = "Fake texture for internal usage",
        update = updateFunc
    )

    # NOTE: We will store associated texture name for further possible
    # refactor to find the texture used by this datablock simply by name
    # and restore pointers
    #
    cls.__annotations__[f'{attrName}_name'] = bpy.props.StringProperty(
        name = "Texture Name",
        options = {'HIDDEN'},
        description = "Associated texture name",
        default = 'NONE'
    )


def createBitmapTexture(self, attrName='texture'):
    texName = createFakeName()

    tex = bpy.data.textures.new(texName, 'IMAGE')
    tex.use_fake_user = True

    setattr(self, attrName, tex)
    setattr(self, f'{attrName}_name', texName)

    return tex


def copyFakeTexture(node: bpy.types.Node, attrName: str, srcTexture: bpy.types.Texture):
    """ Give the node its own copy of srcTexture. """
    tex = srcTexture.copy()
    tex.name = createFakeName()
    tex.use_fake_user = True

    setattr(node, attrName, tex)
    setattr(node, f'{attrName}_name', tex.name)
    return tex


_OWN_TEXTURE_ATTRS = {
    'VRayNodeColorRamp':        ('texture',),
    'VRayNodeMetaImageTexture': ('texture',),
    'VRayNodeTexSoftbox':       ('ramp_grad_vert', 'ramp_grad_horiz', 'ramp_grad_rad', 'ramp_frame'),
}


def unshareNodeTextures():
    """ Give every node that uses the same texture as another node a copy of its own. """
    used = set()
    trees = [block.node_tree for coll in (bpy.data.materials, bpy.data.worlds, bpy.data.lights) for block in coll if block.node_tree]
    for ntree in trees + list(bpy.data.node_groups):
        for node in ntree.nodes:
            for attrName in _OWN_TEXTURE_ATTRS.get(node.bl_idname, ()):
                if not (tex := getattr(node, attrName, None)):
                    continue
                if tex.name in used:
                    tex = copyFakeTexture(node, attrName, tex)
                used.add(tex.name)


def _fixCopiedTextures():
    from vray_blender.lib.image_utils import registerBitmapImageNodes
    from vray_blender.nodes.color_ramp import registerColorRamps
    unshareNodeTextures()
    registerColorRamps()
    registerBitmapImageNodes()


def fixCopiedTexturesLater():
    """ On the next tick, unshare node textures and register the ramp and bitmap nodes again. """
    if not bpy.app.timers.is_registered(_fixCopiedTextures):
        bpy.app.timers.register(_fixCopiedTextures)


def _getPluginInputSockets(pluginModule, nodeType):
    sockets = {}

    # Collect the names of all bound propertes in a flat list
    metaProperties = [p for p in pluginModule.Parameters if 'bound_props' in p]
    overriddenByMetaLists = [p['bound_props'].values() for p in metaProperties]
    overriddenByMeta = functools.reduce(operator.iconcat, overriddenByMetaLists, [])

    excludedParams = set(pluginModule.Options.get('excluded_parameters', []))
    # Properties driven by a meta socket (BRDF_USE/COLOR_USE) are managed entirely by
    # that meta socket. Don't create separate sockets for them - the stand-alone
    # sockets are redundant and their export would overwrite the meta socket's value.
    excludedParams.update(overriddenByMeta)

    # socketOverrides
    #   None means that there are no overrides
    #   [] means that no sockets should be shown
    inputSocketsList = None
    pluginParams = pluginModule.Parameters

    # Order the parameters of the plugin the same way as the ones included in the 'input_sockets' list.
    if getattr(pluginModule, 'Node') and (inputSocketsList := pluginModule.Node.get('input_sockets')):
        # There is no other way to order the node sockets except create them in the desired order.
        # The parameters that are not on the list are moved to the back without keeping any order. The order
        # doesn't matter in this case because they will not be visible in the node.
        lastItem = len(inputSocketsList)
        orderedNames = [n['name'] for n in inputSocketsList]
        pluginParams = sorted(pluginParams, key=lambda item: lastItem if item['attr'] not in orderedNames else orderedNames.index(item['attr']))

    createdPanels = []

    for attr in [p for p in pluginParams if p['attr'] not in excludedParams]:

        if not (socketType := _getInputSocketType(nodeType, attr)):
            # Some socket types may need to be skipped depending on the attribute type
            continue

        attrName = attr['attr']
        attrType = attr['type']
        socketName = getAttrDisplayName(attr)
        sockDesc = None
        isVisible = True  # The 'default' of a condition on the 'visible' property of the socket

        # If an input socket list is found in the plugin description, use it to determine how and
        # which sockets to show
        if inputSocketsList is not None:
            if sockDesc := next((s for s in inputSocketsList if s['name'] == attrName), None):
                attrType = sockDesc.get('type', attrType)
                visibleAttr = sockDesc.get('visible')

                if (visibleAttr is not None) and isCondition(visibleAttr):
                    isVisible = visibleAttr.get('default', True)

        isTypeVisible    = attrType not in attribute_types.HiddenNodeInputTypes
        isListExplicit   = inputSocketsList is not None
        isSocketExplicit = sockDesc is not None

        visible = isVisible and \
                    ((isListExplicit and isSocketExplicit) or ((not isListExplicit) and isTypeVisible))\
                    and attr.get('options', {}).get('visible', True)

        # Add a panel for the socket, if necessary. The panel is added when the first of its sockets is added.
        if inputSocketsList is not None:
            panelAttrName = next((name for name in pluginModule.SocketPanels if attrName in pluginModule.SocketPanels[name]), None)

            if panelAttrName is not None:
                # Socket is placed on a panel
                if panelAttrName not in createdPanels:
                    # This is the first socket on this panel, create the panel
                    panelSockDesc = getSocketPanel(pluginModule, panelAttrName)
                    assert panelSockDesc is not None

                    sockets[panelAttrName] = {
                        'type': panelSockDesc['type'],
                        'name': formatAttributeName(panelSockDesc['name']),
                        'visible':  True
                    }

                    createdPanels.append(panelAttrName)

        sockets[attrName] = {
            'type': socketType,
            'name': socketName,
            'default': attr.get('default'), # The meta sockets may not have a default value
            'visible':  visible
        }

    # Insert any panel sockets at the correct place
    return sockets


def addInputs(node: bpy.types.Node, pluginModule):
    """ Add input sockets to the node. Use Node::input_sockets list from the plugin description to determine
        for which plugin propeties to create sockets. If the list is not specified, create sockets for all
        properties of types included in the AllNodeInputTypes list.

        Sockets are added for all parameters depending on the type of the parameter and visibility options.
    """
    from vray_blender.nodes.sockets import addInput

    socketsData = _getPluginInputSockets(pluginModule, pluginModule.ID)

    for attrName in socketsData:
        sockInfo = socketsData[attrName]
        sockName = sockInfo['name']
        addInput(node, sockInfo['type'], sockName, attrName, pluginModule.ID, visible=sockInfo['visible'])

    # The 'active' state of the sockets is only re-evaluated when a property from its condition
    # changes, so set the initial state here. The initial visibility is set by addInput().
    if isVrayNode(node) and ((propGroup := getattr(node, pluginModule.ID, None)) is not None):
        updateConditionalSockets(node, pluginModule, propGroup, updateVisibility=False)


def _getInputSocketType(nodeType, attrDesc):
    """ Return the V-Ray socket type based on the plugin property type and any additional options.  """
    attrType = attrDesc['type']
    attrOptions = attrDesc.get('options', {})

    if attrType in AllNodeInputTypes:
        isLinkedOnly = attrOptions.get('linked_only', False)
        return getSocketType(attrDesc['type'], attrDesc.get('subtype'), isLinkedOnly)

    return None


def _getOutputSocketType(attrType):
    return getSocketType(attrType)


def _addDefaultOutputForPluginCategory(node: bpy.types.Node, pluginModule):
    """ Add the output sockets that are mandatory for the given node type.

        The plugin descriptions do not explicitly include properties for the default output type.
        This function adds the default output socket based on the plugin category.
    """
    from vray_blender.nodes.sockets import addChannelOutput, addOutput

    match pluginModule.Category:
        case 'TEXTURE':
            addOutput(node, 'VRaySocketColor', "Color")
        case 'FLOAT_TEXTURE':
            addOutput(node, 'VRaySocketFloat', "Float")
        case 'UVWGEN':
            addOutput(node, 'VRaySocketCoords', "Mapping", 'uvwgen')
        case 'BRDF':
            addOutput(node, 'VRaySocketBRDF', "BRDF")
        case 'GEOMETRY':
            addOutput(node, 'VRaySocketGeom', "Geometry")
        case 'MATERIAL':
            if node.vray_plugin != 'MtlOSL':
                addOutput(node, 'VRaySocketMtl', "Material")
        case 'EFFECT':
            addOutput(node, 'VRaySocketEffectOutput', "Effect")
        case 'VOLUME':
            addOutput(node, 'VRaySocketVolumeOutput', "Volume")
        case 'RENDERCHANNEL':
            addChannelOutput(node)


def addOutputs(node: bpy.types.Node, pluginModule):
    """ Add all output sockets to the node. If a Node::output_sockets list is found, add only the
        outputs from the list. Otherwise, add outputs for all output property types.
        The default output for the plugin category is always added.
    """
    from vray_blender.nodes.sockets import addOutput

    addCategoryDefault, sockets = _getOutputSocketSpecs(pluginModule)
    if addCategoryDefault:
        _addDefaultOutputForPluginCategory(node, pluginModule)

    for socketType, socketName, attrName, description, sockVisible in sockets:
        sock = addOutput(node, socketType, socketName, attrName, description)
        if sockVisible is not None:
            sock.enabled = sockVisible
            sock.hide = not sockVisible


def _getOutputSocketSpecs(pluginModule):
    """ The output sockets addOutputs() creates for a plugin, as (socketType, socketName, attrName,
        description, visible) in creation order, and whether the default output of the plugin category
        is added. They depend on the plugin description only, so they are worked out once per plugin.
    """
    if (specs := getattr(pluginModule, 'OutputSocketSpecs', None)) is not None:
        return specs

    from vray_blender.lib.defs import AttrPlugin

    sockets = []
    addCategoryDefault = False
    pluginOutputParams = [a for a in pluginModule.Parameters if a['type'] in NodeOutputTypes]

    # Add default output socket at the top. Add if either:
    #  - it is explicitly defined as '_default_' in Node::output_sockets, or
    #  - no output properties are defined for the plugin.
    if outputSockets := pluginModule.Node.get('output_sockets', []):
        if defaultOutput := next((o for o in outputSockets if o.get('name', '') == '_default_'), None):
            # There is no parameter defined in the plugin description for this socket,
            # take all data from the attribute widget entry in Node.output_sockets
            overrideName = defaultOutput.get('label', '')
            description = defaultOutput.get('desc', overrideName)

            if outputType := defaultOutput.get('type', ''):
                sockets.append((getSocketType(outputType), overrideName, AttrPlugin.OUTPUT_DEFAULT, description, None))

            # Some plugins define output properties but still need to show a default output.
            # We just created the default output, remove it from the list of the sockets to be created.
            outputSockets = [s for s in outputSockets if s['name'] != '_default_']
    elif not pluginOutputParams:
        # If any output parameters are defined, we should not add the default output for the plugin type
        addCategoryDefault = True

    # Order the parameters of the plugin the same way as the ones included in the 'output_sockets' list.
    if outputSockets and getattr(pluginModule, 'Node'):
        # There is no other way to order the node sockets except create them in the desired order.
        # The parameters that are not on the list are moved to the back without keeping any order. The order
        # doesn't matter in this case because they will not be visible in the node.
        lastItem = len(outputSockets)
        orderedNames = [n['name'] for n in outputSockets]
        pluginOutputParams = sorted(pluginOutputParams, key=lambda item: lastItem if item['attr'] not in orderedNames else orderedNames.index(item['attr']))

    for attr in pluginOutputParams:
        attrName = attr['attr']
        attrType = attr['type']
        attrOptions = attr.get('options', {})
        socketName = stripOutputPrefix(getAttrDisplayName(attr))
        description = socketName
        sockVisible = True

        if not (socketType := _getOutputSocketType(attrType)):
            # Some socket types may need to be skipped depending on the attribute type
            continue

        # If an output socket list is found in the plugin description, use it to determine how and
        # which sockets to show
        if overrideDesc := next((s for s in outputSockets if 'name' in s and s['name'] == attrName), None):
            attrType    = overrideDesc.get('type', attrType)
            socketName  = overrideDesc.get('label', socketName)
            description = overrideDesc.get('desc', socketName)
            sockVisible = overrideDesc.get('visible', True)

        if not attrOptions.get('visible', True) or (outputSockets and (overrideDesc is None)):
            continue

        sockets.append((socketType, socketName, attrName, description, sockVisible))

    pluginModule.OutputSocketSpecs = specs = (addCategoryDefault, sockets)
    return specs


def addInputsOutputs(node, vrayPlugin):
    """ Add all input and output sockets to the node """
    addInputs(node, vrayPlugin)
    addOutputs(node, vrayPlugin)


MATERIAL_OPTION_PLUGIN_TYPES = (
    "VRayObjectProperties",
    "VRayMtlRenderStats",
    "VRayMtlRoundEdges"
)

def isNodeConnectedToTreeOutput(node: bpy.types.Node) -> bool:
    """ Check whether 'node' is connected, directly or through a chain of links, to the output
        node of its own node tree. A node that does not reach the output does not affect the
        render result, so updates originating from it can be safely ignored.
    """
    ntree = getattr(node, 'id_data', None)
    if not (isinstance(ntree, bpy.types.NodeTree) and hasattr(ntree, 'vray')):
        return True

    treeType = ntree.vray.tree_type

    outputNodes = []
    if treeType == 'FUR':
        outputNodes = [getOutputNode(ntree, 'OBJECT'), getOutputNode(ntree, treeType)]
    elif treeType == 'LIGHT':
        outputNodes = [getLightOutputNode(ntree)]
    else:
        outputNodes = [getOutputNode(ntree, treeType)]

    # With nothing on its outputs the node has no path to anywhere, so it can only qualify by
    # being an output node itself - the walk below would scan the tree to reach the same answer.
    # This callback runs for every node on every node-tree update, so the walk is worth skipping.
    hasOutgoingLink = any(sock.is_linked for sock in node.outputs)

    return any((node == outputNode) or (hasOutgoingLink and areNodesInterconnected(node, outputNode))
               for outputNode in outputNodes)


def tagGroupTreeUsers(groupTree):
    """ Propagate an update from a GROUP tree to all materials/worlds that (transitively) use it.
        Called whenever a node or socket inside a group tree changes, so IPR re-exports.
    """
    visited = set()

    def _propagate(tree):
        tid = id(tree)
        if tid in visited:
            return
        visited.add(tid)

        for ntree in bpy.data.node_groups:
            if not hasattr(ntree, 'vray'):
                continue
            for node in ntree.nodes:
                if node.bl_idname == 'VRayNodeGroup' and node.node_tree == tree:
                    if ntree.vray.tree_type == 'GROUP':
                        _propagate(ntree)
                    break

        for mtl in bpy.data.materials:
            if not mtl.node_tree:
                continue
            for node in mtl.node_tree.nodes:
                if node.bl_idname == 'VRayNodeGroup' and node.node_tree == tree:
                    if not lib_utils.isRestrictedContext(bpy.context):
                        UpdateTracker.tagMtlTopology(bpy.context, mtl)
                    tagRedrawPropertyEditor()
                    mtl.update_tag()
                    break

        for world in bpy.data.worlds:
            if not world.node_tree:
                continue
            for node in world.node_tree.nodes:
                if node.bl_idname == 'VRayNodeGroup' and node.node_tree == tree:
                    world.update_tag()
                    break

        for ng in bpy.data.node_groups:
            if not hasattr(ng, 'vray') or ng.vray.tree_type not in OBJECT_TREE_TYPES:
                continue
            for node in ng.nodes:
                if node.bl_idname == 'VRayNodeGroup' and node.node_tree == tree:
                    tagObjectTree(ng)
                    break

    _propagate(groupTree)


# Bumped when a material no object uses has its previews invalidated. The Material Lister folds
# it into its template_preview id: an id Blender has not seen builds a fresh uiPreview, which
# starts dirty. The only way in, as ED_previews_tag_dirty_by_id is depsgraph-only.
loosePreviewToken = {'n': 0}


def getChangedMaterial(propHolder):
    """ The material a property update belongs to - the one hosting the property group (material
        options live on the Material itself) or the one owning its node tree. None if neither. """
    idData = getattr(propHolder, 'id_data', None)

    if isinstance(idData, bpy.types.Material):
        return idData
    if isinstance(idData, bpy.types.ShaderNodeTree):
        return next((m for m in bpy.data.materials if m.node_tree == idData), None)
    return None


def revalidateTreeLinks(ntree: bpy.types.NodeTree):
    """ Make Blender recompute a tree's socket link flags.

        A tree copied with ID.copy() keeps its links, but every socket reports is_linked False
        until Blender revalidates the topology - which never happens for a material no object
        uses. getFarNodeLink() tests is_linked first, so until then the whole tree reads as
        unconnected and the shader panel says "No shader connected". Re-creating one link tags
        the tree, and the update that follows fixes every socket at once. Multi-input sockets
        are skipped, as links.new() appends to those instead of replacing.
    """
    if ntree is None:
        return
    if link := next((l for l in ntree.links if not l.to_socket.is_multi_input), None):
        ntree.links.new(link.from_socket, link.to_socket)


def tagMaterialPreview(mtl: bpy.types.Material):
    """ Tag a material so its icon and its preview widget re-render.

        update_tag() only works while some object uses the material: with no users it has no
        depsgraph node and the tag is dropped whole (deg_graph_node_tag_zero), so both previews
        keep showing the last render. The lister's New and Duplicate make exactly those. """
    mtl.update_tag()

    # A fake user is a save-time refcount, not depsgraph membership.
    if (mtl.users - (1 if mtl.use_fake_user else 0)) > 0:
        return

    schedulePreviewReload(mtl)
    loosePreviewToken['n'] += 1


# Seconds without a new edit before a loose material's icon is reloaded, and the retry interval
# while a preview job runs.
_PREVIEW_RELOAD_QUIET = 0.5
_PREVIEW_RELOAD_RETRY = 0.25

# Materials waiting for _reloadPendingPreviews, and when the last edit makes them due.
_pendingPreviewReloads = {'names': set(), 'due': 0.0}


def schedulePreviewReload(mtl: bpy.types.Material):
    """ Defer the icon reload of a material no object uses until its edits stop.

        preview.reload() (BKE_previewimg_clear) frees the preview's pixel buffers, which a
        running or just-queued icon job keeps writing to - so reloading on every update, as a
        colour wheel drag does dozens of times a second, crashes Blender in the free. """
    _pendingPreviewReloads['names'].add(mtl.name)
    _pendingPreviewReloads['due'] = time.perf_counter() + _PREVIEW_RELOAD_QUIET
    if not bpy.app.timers.is_registered(_reloadPendingPreviews):
        bpy.app.timers.register(_reloadPendingPreviews, first_interval=_PREVIEW_RELOAD_QUIET)


def _reloadPendingPreviews():
    remaining = _pendingPreviewReloads['due'] - time.perf_counter()
    if remaining > 0:
        return remaining
    if bpy.app.is_job_running('RENDER_PREVIEW'):
        return _PREVIEW_RELOAD_RETRY

    for name in _pendingPreviewReloads['names']:
        mtl = bpy.data.materials.get(name)
        if mtl is not None and mtl.preview is not None:
            mtl.preview.reload()   # reschedules the icon on the next draw
    _pendingPreviewReloads['names'].clear()

    # That next draw has to happen: nothing else repaints the Material Manager's Preferences
    # areas once the edits stop, so the icons would stay stale until hovered.
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'PREFERENCES':
                area.tag_redraw()
    return None


def isInCopyBuffer(node: bpy.types.Node):
    """ Since Blender 5.1, Ctrl+C calls Node.copy() for nodes copied into a temporary tree outside
        bpy.data and frees the tree right after writing the copy buffer. copy() must not set anything
        up there: a timer would run on a freed node and new datablocks would be orphaned. Pasting
        calls copy() again for the node it adds. """
    ntree = node.id_data
    return not ntree.is_embedded_data and bpy.data.node_groups.get((ntree.name, ntree.library)) != ntree


def isInTemporaryTree(node: bpy.types.Node):
    """ True for nodes in the temporary trees Blender copies nodes into for Ctrl+C and EEVEE shader inlining. """
    ntree = node.id_data
    return ntree.is_runtime_data and not ntree.is_embedded_data


def selectedObjectTagUpdate(self, context: bpy.types.Context):
    """ Triggers an update of the currently selected object or node tree and a redraw of the
        property editor. This function is set as the 'update' callback of node sockets
        and properties. It is needed because Blender does not generate update events
        for changes to custom node trees.
    """

    # A node whose output does not reach the tree's output node cannot affect the render result,
    # so there is nothing to re-export. Skip the update entirely for such nodes. 'self' may be the
    # node itself, one of its sockets, or a property group attached to the node.
    if isinstance(self, bpy.types.Node):
        changedNode = self
    elif isinstance(self, bpy.types.NodeSocket):
        changedNode = self.node
    else:
        changedNode = getNodeOfPropGroup(self)

    # Invalidated before the early-out below. A thumbnail is per-node and is drawn for nodes that
    # do not reach the tree output, which is normal while a graph is being built, so the
    # render-oriented "cannot affect the result" shortcut does not apply. This is also the only
    # signal available for a custom node tree, where Blender emits no depsgraph update at all.
    if changedNode is not None:
        from vray_blender.preview.thumbs import service as thumbService
        thumbService.invalidateNode(changedNode)

    if (changedNode is not None) and not isNodeConnectedToTreeOutput(changedNode):
        return

    # If the change originates inside a GROUP tree, propagate to all parent materials
    # and worlds right away. This works regardless of context.active_object state.
    ntree = getattr(self, 'id_data', None)
    if ntree and isinstance(ntree, bpy.types.NodeTree) and ntree.vray.tree_type == 'GROUP':
        ntree.update_tag()
        tagGroupTreeUsers(ntree)
        tagRedrawPropertyEditor()
        return

    # A change in an object tree tags only the tree, regardless of the active object or node
    # editor. The exporter maps tree updates to the objects using the tree.
    # 'self' may be a node, a socket or a property group of a node.
    if ntree and isinstance(ntree, bpy.types.NodeTree) and ntree.vray.tree_type in OBJECT_TREE_TYPES:
        tagObjectTree(ntree)
        tagRedrawPropertyEditor()
        tagRedrawViewport()
        return

    # A change in a light's node tree updates that light, even when it is not the selected object
    # (Light Lister, pinned properties). Blender then updates every object that uses the light.
    if ntree and isinstance(ntree, bpy.types.NodeTree) and ntree.vray.tree_type == 'LIGHT':
        if changedNode and (light := findDataObjFromNode(bpy.data.lights, changedNode)):
            UpdateTracker.tagUpdate(light, UpdateTarget.LIGHT, UpdateFlags.DATA)
            light.update_tag()
        tagRedrawPropertyEditor()
        return

    # Refresh the preview of the material the change actually belongs to. Done here rather than
    # in the active-object dispatch below, which is a different material altogether when the edit
    # came from the Material Lister - that edits any material in the file, including ones no
    # object uses, whose previews nothing else can reach (see tagMaterialPreview).
    changedMtl = getChangedMaterial(self)
    if changedMtl is not None:
        tagMaterialPreview(changedMtl)

    activeEditor = context.scene.vray.ActiveNodeEditorType

    if isinstance(self, bpy.types.Node):
        # For manually defined nodes (e.g. V-Ray Transform), property updates have 'self' set to the node, not to the node tree.
        # Tag an update on the node tree.
        self.id_data.update_tag()
        return

    if hasattr(context, "active_object"):
        ob = context.active_object

        if not hasattr(ob, "type"):
            return

        match ob.type:
            case 'MESH'| 'META' | 'SURFACE' | 'FONT' | 'CURVE' | 'CURVES' | 'POINTCLOUD' | 'VOLUME':
                if activeEditor == "OBJECT":
                    if ob.vray and ob.vray.ntree:
                        tagUsersForUpdate(ob.vray.ntree)

                elif (mtl := changedMtl or ob.active_material) and mtl.node_tree:

                    srcType = type(self).__name__

                    # For changes to material option plugins, tag the respective material topologies
                    # as updated. We might do this with better resolution, but need to track the specific
                    # property that has changed which is not convenient in this function.
                    if srcType == 'VRayMtlMaterialID':
                        UpdateTracker.tagMtlTopology(context, mtl)

                    elif srcType in MATERIAL_OPTION_PLUGIN_TYPES:
                        parentType = type(self.id_data).__name__

                        match parentType:
                            case 'Material':
                                # Tag both material and object's material options, because both should be exported
                                UpdateTracker.tagMtlTopology(context, mtl)
                            case 'Object':
                                UpdateTracker.tagUpdate(ob, UpdateTarget.OBJECT_MTL_OPTIONS, UpdateFlags.TOPOLOGY)
                            case 'ShaderNodeTree':
                                # A node's property has changed
                                UpdateTracker.tagUpdate(mtl, UpdateTarget.MATERIAL, UpdateFlags.DATA)
                    else:
                        UpdateTracker.tagUpdate(mtl, UpdateTarget.MATERIAL, UpdateFlags.DATA)


                    mtl.update_tag()

            case 'LIGHT':
                # A Light node's property has changed
                UpdateTracker.tagUpdate(ob.data, UpdateTarget.LIGHT, UpdateFlags.DATA)

                # For lights, it is currently not possible to tag the node trees, so tag the object
                # itself. This will trigger a node tree update
                ob.update_tag()

            case 'EMPTY':
                # Empty-backed V-Ray geometry (Gaussian splats, infinite plane, perfect sphere)
                # stores its parameters on obj.vray.<Plugin> (an Empty has no data block). Tag the
                # object so the change is re-exported in IPR.
                if isNonGeometryExportedAsGeometry(ob):
                    ob.update_tag()

    tagRedrawPropertyEditor()


def computeSocketVisibility(sock, sockDesc, node, pluginModule, propGroup):
    """ Compute (hide, enabled) for an input socket from its `visible` condition
        AND the open state of its parent rollout panel. A linked socket is always shown.
        `enabled` reflects only the condition (the socket is logically active);
        `hide` additionally suppresses display when the rollout is collapsed.
    """
    from vray_blender.lib.condition_processor import evaluateCondition, isCondition
    from vray_blender.nodes.tools import getSocketPanelName

    enabled = True
    if sockDesc and (cond := sockDesc.get('visible')) and isCondition(cond):
        enabled = evaluateCondition(propGroup, node, cond)

    hide = not enabled
    if enabled and not sock.is_linked:
        if panelName := getSocketPanelName(pluginModule, sock.vray_attr):
            rolloutSock = next((s for s in node.inputs
                                if s.bl_idname == 'VRaySocketRollout' and s.vray_attr == panelName), None)
            if rolloutSock and not rolloutSock.is_open:
                hide = True

    return hide, enabled


def activeAttributeUpdateCallback(propGroup, pluginModule, attrName: str):
    """ Callback for 'active' socket attributes' (i.e. attributes with conditions) """
    if node := getNodeOfPropGroup(propGroup):
        updateConditionalSockets(node, pluginModule, propGroup)


def updateConditionalSockets(node: bpy.types.Node, pluginModule, propGroup, updateVisibility=True):
    """ Evaluate the 'visible' and 'active' conditions of the node's input sockets.

        @param updateVisibility - False to evaluate only the 'active' conditions
    """
    from vray_blender.lib.condition_processor import evaluateCondition, isCondition
    from vray_blender.exporting.tools import getInputSocketByAttr

    for sockDesc in pluginModule.Node.get('input_sockets', []):
        if (sock := getInputSocketByAttr(node, sockDesc['name'])) is None:
            continue

        # Handle visibility
        if updateVisibility and (visibleCond := sockDesc.get('visible', None)) and isCondition(visibleCond):
            hide, enabled = computeSocketVisibility(sock, sockDesc, node, pluginModule, propGroup)

            if (sock.hide != hide) or (sock.enabled != enabled):
                # A link to a disabled socket is kept, as Blender does: it is hidden and
                # not exported, and comes back when the socket is enabled again.
                sock.hide = hide
                sock.enabled = enabled

        # Handle active state
        if (activeCond := sockDesc.get('active', None)) and isCondition(activeCond):
            active = evaluateCondition(propGroup, node, activeCond)
            if sock.ui_enabled != active:
                sock.ui_enabled = active


def customAttributeUpdateCallback(propGroup, context: bpy.types.Context, pluginModule, attrName, updateFuncPath: str):
    """ Callback for custom update functions on plugin attributes.

        @param updateFuncPath - the path to the custom function to call before selectedObjectTagUpdate.
                            By default, this is the name of a function in the plugin module.
                            If the path contains a '.', this is a path of any package relative to vray_blender.
    """
    if fnUpdate := importFunction(updateFuncPath, pluginModule):
        fnUpdate(propGroup, context, attrName)


def selectedObjectTagUpdateWrapper(propGroup, context: bpy.types.Context, pluginModule, attrName, updateCallbacks: list):
    """ Wrap invocation of the selectedObjectTagUpdate function, calling in addition a custom function.

        @param modulePath - the path to the custom function to call before selectedObjectTagUpdate.
                            By default, this is the name of a function in the plugin module.
                            If the path contains a '.', this is a path of any package relative to vray_blender.
    """
    from vray_blender.nodes.utils import selectedObjectTagUpdate

    for fnUpdate in updateCallbacks:
        fnUpdate(propGroup, context, pluginModule, attrName)

    selectedObjectTagUpdate(propGroup, context)


def findDataObjFromNode(coll, node: bpy.types.Node):
    """ Get the parent data object of a node in a nodetree """
    ntree = node.id_data
    assert isinstance(ntree, bpy.types.NodeTree), "Node should be attached to a nodetree"

    return next((o for o in coll if o.node_tree == ntree), None)


def tagObjectTree(ntree: bpy.types.NodeTree):
    """ Tag an object tree (OBJECT, FUR or DECAL) for update. The exporter maps the tree update to
        the objects using the tree.
    """
    ntree.update_tag()

    viewLayer = getattr(bpy.context, 'view_layer', None)
    if (viewLayer is None) or ((dg := viewLayer.depsgraph) is None):
        return

    # A tree assigned after the depsgraph was built is not part of it until the depsgraph
    # relations are rebuilt, and its tags are not reported. Record the tree for the exporter
    # instead, once per export. Its users are tagged only to trigger a depsgraph update, as
    # transforms, so that their geometry is not re-exported.
    if dg.id_eval_get(ntree).is_evaluated:
        return

    if UpdateTracker.getObjUpdate(UpdateTarget.OBJECT_TREE, ntree) != UpdateFlags.NONE:
        return

    UpdateTracker.tagUpdate(ntree, UpdateTarget.OBJECT_TREE, UpdateFlags.DATA)
    for obj in [o for o in bpy.data.objects if o.vray.ntree == ntree]:
        obj.update_tag(refresh={'OBJECT'})


def tagObjectsForMaterial(mtl: bpy.types.Material):
    """ Tag for update all objects that are using the material """
    for obj in bpy.context.scene.objects:
        match obj.type:
            case 'MESH'| 'META' | 'SURFACE' | 'FONT' | 'CURVE' | 'CURVES' | 'POINTCLOUD' | 'VOLUME':
                # For geometry, tag the active material, if any
                if any(s.material for s in obj.material_slots if s.material == mtl):
                    UpdateTracker.tagUpdate(obj, UpdateTarget.OBJECT_MTL_OPTIONS, UpdateFlags.TOPOLOGY)



def tagRedrawArea(areaType):
    """ Tag area for redraw """
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == areaType:
                area.tag_redraw()

def tagRedrawPropertyEditor():
    """ Tag property pages area for redraw """
    tagRedrawArea('PROPERTIES')


def tagRedrawNodeEditor():
    """ Tag property pages area for redraw """
    tagRedrawArea('NODE_EDITOR')


def tagRedrawViewport():
    """ Tag 3D Viewport for redraw """
    tagRedrawArea('VIEW_3D')


def tagRedrawShadingEditors():
    """ Tag every editor that can be showing a V-Ray shading graph.

        Includes PREFERENCES because the Scene Lister hijacks a Preferences window, so its
        material editor would otherwise keep painting a stale node after a navigation click.
    """
    for areaType in ('PROPERTIES', 'NODE_EDITOR', 'PREFERENCES'):
        tagRedrawArea(areaType)



def treeHasNodes(ntree):
    return ntree and ntree.nodes


_OUTPUT_NODE_TYPES = {
        'WORLD'     : 'VRayNodeWorldOutput',
        'MATERIAL'  : 'VRayNodeOutputMaterial',
        'OBJECT'    : 'VRayNodeObjectOutput',
        'FUR'       : 'VRayNodeFurOutput',
        'DECAL'     : 'VRayNodeDecalOutput',

        'SHADER'    : 'ShaderNodeOutputMaterial', # Cycles Material Output
        'GROUP'     : 'NodeGroupOutput', # Node Group Output
    }


def getOutputNode(ntree, treeType = '')-> bpy.types.Node | None:
    """ Get the root node of a node tree """
    if not treeType:
        treeType = ntree.vray.tree_type

    if not (outputNodeType := _OUTPUT_NODE_TYPES.get(treeType)):
        return None

    return getNodeByType(ntree, outputNodeType)


def getChannelsOutputNode(worldTree: bpy.types.NodeTree):
    if outputNode := getOutputNode(worldTree, 'WORLD'):
        channelsSocket = getInputSocketByName(outputNode, 'Channels')
        if channelsLink := getFarNodeLink(channelsSocket):
            return channelsLink.from_node
    return None


def getLightOutputNode(lightNtree: bpy.types.NodeTree):
    """ Return the root node of a light node tree. Lights node trees are different from
        those of other types in that there is no single output node type but each light type
        has its own output node type.
    """
    return next((n for n in lightNtree.nodes if isVrayNode(n) and (n.vray_type == 'LIGHT')), None)


_AutoConnectEnabled = True

# The node trees that have changed in the current DisableAutoConnect block, see isFirstBulkUpdate().
_bulkUpdatedTrees: set | None = None

_LinkHandlingSkipped = False

class DisableAutoConnect:
    """ Context manager to temporarily disable automatic node connections.

        @param skipLinkHandling - also skip the validation of new links and their insert-link handlers,
            see isLinkHandlingSkipped().
    """
    def __init__(self, skipLinkHandling=False):
        self._skipLinkHandling = skipLinkHandling

    def __enter__(self):
        global _AutoConnectEnabled, _bulkUpdatedTrees, _LinkHandlingSkipped
        from vray_blender.exporting.update_tracker import UpdateTracker
        self.original_state = _AutoConnectEnabled
        _AutoConnectEnabled = False
        self._originalLinkHandlingSkipped = _LinkHandlingSkipped
        _LinkHandlingSkipped = _LinkHandlingSkipped or self._skipLinkHandling
        # A bulk build re-tags the same material from every node-tree update it triggers;
        # collect those tags and apply them once per material at the end.
        self._deferTags = UpdateTracker.deferMtlTopology()
        self._deferTags.__enter__()
        self._ownsTreeSet = _bulkUpdatedTrees is None
        if self._ownsTreeSet:
            _bulkUpdatedTrees = set()
        return self

    def __exit__(self, type, value, traceback):
        global _AutoConnectEnabled, _bulkUpdatedTrees, _LinkHandlingSkipped
        _AutoConnectEnabled = self.original_state
        _LinkHandlingSkipped = self._originalLinkHandlingSkipped
        if self._ownsTreeSet:
            _bulkUpdatedTrees = None
        self._deferTags.__exit__(type, value, traceback)


def isFirstBulkUpdate(ntree: bpy.types.NodeTree) -> bool:
    """ True the first time 'ntree' changes inside the current DisableAutoConnect block. """
    key = (ntree.as_pointer(), ntree.name)
    if key in _bulkUpdatedTrees:
        return False
    _bulkUpdatedTrees.add(key)
    return True


def isLinkHandlingSkipped():
    """ True while a node tree is built from trusted data (a material conversion), whose links need neither
        validation nor insert-link handlers. Checking every incoming link of every node after each change
        dominated the conversion of a large scene. """
    return _LinkHandlingSkipped


def isAutoConnectEnabled():
    """ False while a bulk programmatic operation (asset/.vrscene import, native->V-Ray
        conversion, scene upgrade) runs inside a DisableAutoConnect block. Property update
        callbacks can consult this to skip side effects that should only happen on direct
        user edits. """
    return _AutoConnectEnabled


MATERIAL_WRAPPER_SOCKETS = {
    'VRayNodeBRDFBump'        : 'Base Material',
    'VRayNodeMtlDisplacement' : 'Base Material',
    # MtlMulti's target is its first material socket. The name is only a fresh-node default;
    # getMaterialWrapperSocket() resolves the actual socket by position (the ID in the name may
    # be non-consecutive).
    'VRayNodeMtlMulti'        : 'Material 0',
    'VRayNodeMtl2Sided'       : 'Front',
    'VRayNodeMtlOverride'     : 'Base Material',
    'VRayNodeBRDFLayered'     : 'Base Material',
}


def getMaterialWrapperSocket(node: bpy.types.Node):
    """ Return the input socket of a material 'wrapper' node that a child material/BRDF should
        connect into, or None if the node isn't a wrapper or the socket is missing.

        For MtlMulti the target is the first material socket, located by position rather than by
        name: the ID embedded in its 'Material X' name may be non-consecutive (e.g. after importing
        a scene with ids_list=[1, 5, 3]), so the name in MATERIAL_WRAPPER_SOCKETS can't be relied on.
    """
    if node.bl_idname == 'VRayNodeMtlMulti':
        from vray_blender.nodes.specials.material import getMaterialSockets
        mtlSockets = getMaterialSockets(node)
        return mtlSockets[0] if mtlSockets else None

    sockName = MATERIAL_WRAPPER_SOCKETS.get(node.bl_idname, '')
    return node.inputs.get(sockName) if sockName else None


def autoInitBitmapNode(node: bpy.types.Node):
    """ Automatically initialize bitmap node properties based on the node tree type. """
    # We don't want to modify nodes during import/conversion/upgrades.
    if not _AutoConnectEnabled:
        return

    if (ntree := node.id_data) and (ntree.vray.tree_type in OBJECT_TREE_TYPES):
        # V-Ray Bitmaps in Object and Fur node trees should be raw/linear by default, they
        # can only be used for masks's so there's no point using any other color space.
        if bitmapBuffer := getattr(node, 'BitmapBuffer', None):
            bitmapBuffer.rgb_color_space = 'raw'
            bitmapBuffer.transfer_function = '0' # Linear


def getVrayPropGroup(node: bpy.types.Node):
    return getattr(node, getattr(node, 'vray_plugin', ''), None)


# ---------------------------------------------------------------------------
# V-Ray node state copying
# ---------------------------------------------------------------------------

# Nodes that expose more than one V-Ray PropertyGroup. For the common case,
# the single PropertyGroup name matches `node.vray_plugin`.
_MULTI_PROPGROUP_NODES = {
    'VRayNodeMetaImageTexture': ('BitmapBuffer', 'TexBitmap'),
    'VRayNodeUVWMapping': (
        'UVWGenMayaPlace2dTexture', 'UVWGenObject',
        'UVWGenEnvironment',        'UVWGenProjection',
    ),
}


def getVRayPropGroupNames(node: bpy.types.Node):
    """ Return the V-Ray PropertyGroup attribute names exposed by this node.
        Most V-Ray nodes have a single group named after `vray_plugin`; a
        handful of meta nodes expose several, listed in _MULTI_PROPGROUP_NODES.
    """
    if names := _MULTI_PROPGROUP_NODES.get(node.bl_idname):
        return names
    plugin = getattr(node, 'vray_plugin', 'NONE')
    return (plugin,) if plugin != 'NONE' else ()


def copyVRayPropGroup(srcNode: bpy.types.Node, targetNode: bpy.types.Node, propType: str, skipAttrs=()):
    """ Copy a single V-Ray PropertyGroup and its associated meta sockets
        from srcNode to targetNode.

        - Iterates over target annotations so only properties the target
          actually has are assigned (robust to src/target version drift).
        - TEMPLATE-typed attributes are copied via their own `.copy()`.
        - Meta sockets (those whose `vray_attr` is not backed by a property
          in this group) are copied via each socket's `.copy()`.

        @param skipAttrs - property names to leave untouched on targetNode
    """
    # Import locally — vray_blender.plugins has a heavy import graph and
    # utils.py is imported very early during addon load.
    from vray_blender.plugins import getPluginModule, getPluginAttr

    sourceProps = getattr(srcNode,    propType, None)
    targetProps = getattr(targetNode, propType, None)
    if sourceProps is None or targetProps is None:
        return
    if not hasattr(targetProps, '__annotations__'):
        return

    sourcePropNames = set(sourceProps.__annotations__.keys())
    pluginModule = getPluginModule(propType)

    # Copy shadow attrs (e.g. `option_use_roughness_shadow_`) before their
    # mains. Some plugins (BRDFVRayMtl) register `update=` callbacks on the
    # main attr that, when fired, invert sibling values (glossiness <-> roughness)
    # if the shadow doesn't yet match. Pre-seeding the shadow makes the
    # `hasShadowedAttrChanged` guard in those callbacks short-circuit.
    targetKeys = list(targetProps.__annotations__.keys())
    shadowKeys = [k for k in targetKeys if k.endswith('_shadow_')]
    mainKeys = [k for k in targetKeys if not k.endswith('_shadow_')]

    for propName in shadowKeys + mainKeys:
        if (propName not in sourcePropNames) or (propName in skipAttrs):
            continue
        # parent_node_id was set by vrayNodeInit to point the propgroup at
        # the new (destination) node's unique_id. Copying it would replace
        # it with the source node's unique_id, breaking getNodeOfPropGroup
        # — and update= callbacks that resolve the node through the propgroup
        # (e.g. TexTriPlanar's onUpdateMode) would then receive None.
        if propName == 'parent_node_id':
            continue
        try:
            srcProp = getattr(sourceProps, propName)
            attrDesc = getPluginAttr(pluginModule, propName) if pluginModule else None
            if attrDesc and attrDesc.get('type') == 'TEMPLATE':
                dstProp = getattr(targetProps, propName, None)
                if dstProp is not None and hasattr(srcProp, 'copy'):
                    srcProp.copy(dstProp)
            else:
                with ShowHiddenEnumItems():
                    setattr(targetProps, propName, srcProp)
        except (TypeError, AttributeError, ValueError) as ex:
            debug.printDebug(f"copyVRayPropGroup: failed to copy '{propType}.{propName}': {ex}")

    # Meta sockets — sockets with vray_attr but not backed by a property
    # in this group. They carry their own state (multiplier, use, etc.).
    for srcSocket in srcNode.inputs:
        if not hasattr(srcSocket, 'vray_attr'):
            continue
        # This loop also visits the sockets of the node's other property groups, so it honours
        # skipAttrs too.
        if (srcSocket.vray_attr in sourcePropNames) or (srcSocket.vray_attr in skipAttrs):
            continue
        if fnCopy := getattr(srcSocket, 'copy', None):
            targetSocket = next(
                (s for s in targetNode.inputs
                 if (not s.is_linked) and (s.name.lower() == srcSocket.name.lower())),
                None,
            )
            if targetSocket:
                try:
                    fnCopy(targetSocket)
                except (TypeError, AttributeError) as ex:
                    debug.printDebug(f"copyVRayPropGroup: failed to copy meta socket '{srcSocket.name}': {ex}")


def copyVRayNodeState(srcNode: bpy.types.Node, targetNode: bpy.types.Node, keepRefs: bool = False):
    """ Copy all V-Ray PropertyGroup values and meta sockets from srcNode
        to targetNode, handling multi-propgroup meta nodes.

        @param keepRefs - leave targetNode's file paths and referenced objects (getPreservedRefAttrs)
    """
    # VRayNodeUVWMapping's active PropertyGroup is gated on mapping_node_type,
    # so set that first.
    if srcNode.bl_idname == 'VRayNodeUVWMapping':
        try:
            targetNode.mapping_node_type = srcNode.mapping_node_type
        except (TypeError, AttributeError):
            pass

    propTypes = getVRayPropGroupNames(srcNode)
    # One set for all groups: each group's pass also copies the sockets of the other groups
    skipAttrs = set().union(*(getPreservedRefAttrs(p) for p in propTypes)) if keepRefs else ()
    for propType in propTypes:
        copyVRayPropGroup(srcNode, targetNode, propType, skipAttrs)
