# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
import hashlib
import math
import mathutils
import sys

from collections import defaultdict
from typing import NamedTuple

from vray_blender import debug
from vray_blender.exporting.node_exporters.uvw_node_export import exportDefaultUVWGenChannel
from vray_blender.exporting.tools import getFarNodeLinkImpl, getSourceLinkThroughReroutes, removeSocketLinks, getInputSocketByAttr
from vray_blender.plugins import PLUGIN_MODULES, getPluginAttr, getInputSocketDesc, getPluginModule, findPluginModule
from vray_blender.lib import attribute_types, attribute_utils
from vray_blender.lib.defs import AColor, AttrPlugin, NodeContext, PluginDesc
from vray_blender.nodes.tools import getSocketPanelName, getSocketPanel
from vray_blender.nodes.utils import getAttrDisplayName, selectedObjectTagUpdate, getVrayPropGroup


DYNAMIC_SOCKET_OVERRIDES = {}
DYNAMIC_SOCKET_CLASSES = set()
DYNAMIC_SOCKET_CLASS_NAMES = set()


STRUCTURAL_SOCKET_CLASSES = {
    # Sockets used for organizing node UI, e.g. rollouts, separators etc
    'ROLLOUT' : 'VRaySocketRollout'
}


# Socket-type categories used by node-link validation (see nodes/links.py).
# When adding a new socket type that belongs to one of these categories, add it
# here so the connection rules pick it up automatically. These are matched
# against a socket's base type (vray_socket_base_type), so dynamic variants are
# covered as well.

# Sockets that carry a BRDF or material plugin reference (e.g. material slots,
# the MtlOverride GI/reflect/refract/shadow overrides, MtlMulti slots). A BRDF
# output may be connected only to a socket of one of these types.
MTL_SOCKET_TYPES = frozenset({
    'VRaySocketBRDF',
    'VRaySocketMtl',
    'VRaySocketMtlMulti',
    'VRaySocketPluginUse',
})

# Sockets that carry an object / object-list reference. An object socket may
# only be connected to another object socket.
OBJECT_SOCKET_TYPES = frozenset({
    'VRaySocketObject',
    'VRaySocketObjectList',
    'VRaySocketIncludeExcludeList',
})

# Sockets that may only be connected to a socket of the exact same type.
SAME_TYPE_SOCKET_TYPES = frozenset({
    'VRaySocketColorRamp',
    'VRaySocketTransform',
    'VRaySocketGeom',
    'VRaySocketObjectProps',
})

class SpecialChannelSockets(NamedTuple):
    """ The socket types of a render channel that owns a special socket, and the label shared
        by the node's output socket and the container's input socket.
    """
    name: str
    inputType: str
    outputType: str


# Render channels that own a special, permanent socket on the render channels container instead
# of sharing the numbered 'Channel N' slots, keyed by the channel node's bl_idname. The socket
# types are theirs alone, which is what keeps every other channel out of those sockets and them
# out of the numbered slots (see nodes/links.py).
SPECIAL_CHANNEL_SOCKETS = {
    'VRayNodeRenderChannelLightMix': SpecialChannelSockets(
        "Light Mix", 'VRaySocketRenderChannelLightMix', 'VRaySocketRenderChannelLightMixOutput'),
    'VRayNodeRenderChannelDenoiser': SpecialChannelSockets(
        "Denoiser", 'VRaySocketRenderChannelDenoiser', 'VRaySocketRenderChannelDenoiserOutput'),
}

SPECIAL_CHANNEL_SOCKET_TYPES = frozenset(s.inputType for s in SPECIAL_CHANNEL_SOCKETS.values())

# Input socket type -> the only output socket type that may feed it
SPECIAL_CHANNEL_INPUT_TO_OUTPUT = {s.inputType: s.outputType for s in SPECIAL_CHANNEL_SOCKETS.values()}

# Every output socket type that carries a render channel
RENDER_CHANNEL_OUTPUT_TYPES = frozenset({'VRaySocketRenderChannelOutput'}
                                        | {s.outputType for s in SPECIAL_CHANNEL_SOCKETS.values()})


# Colors for standard Blender sockets. List copied from .\source\blender\editors\space_node\drawnode.cc
BLENDER_SOCKET_COLORS = {
    'FLOAT' :      (0.63, 0.63, 0.63, 1.0),
    'VECTOR' :     (0.39, 0.39, 0.78, 1.0),
    'RGBA' :       (0.78, 0.78, 0.16, 1.0),
    'SHADER' :     (0.39, 0.78, 0.39, 1.0),
    'BOOLEAN' :    (0.80, 0.65, 0.84, 1.0),
    'UNUSED' :     (0.0, 0.0, 0.0, 0.0),
    'INT' :        (0.35, 0.55, 0.36, 1.0),
    'STRING' :     (0.44, 0.70, 1.00, 1.0),
    'OBJECT' :     (0.93, 0.62, 0.36, 1.0),
    'IMAGE' :      (0.39, 0.22, 0.39, 1.0),
    'GEOMETRY' :   (0.00, 0.84, 0.64, 1.0),
    'COLLECTION' : (0.96, 0.96, 0.96, 1.0),
    'TEXTURE' :    (0.62, 0.31, 0.64, 1.0),
    'MATERIAL' :   (0.92, 0.46, 0.51, 1.0),
    'ROTATION' :   (0.65, 0.39, 0.78, 1.0),
    'MENU' :       (0.40, 0.40, 0.40, 1.0),
    'MATRIX' :     (0.72, 0.20, 0.52, 1.0),
}


# Socket links colors defaults
HIDDEN_SOCKET_COLOR         = (1.0, 1.0, 1.0, 1.0)

RGBA_SOCKET_COLOR           = BLENDER_SOCKET_COLORS['RGBA']
GEOMETRY_SOCKET_COLOR       = BLENDER_SOCKET_COLORS['GEOMETRY']
FLOAT_SOCKET_COLOR          = BLENDER_SOCKET_COLORS['FLOAT']
INT_SOCKET_COLOR            = BLENDER_SOCKET_COLORS['INT']
BOOL_SOCKET_COLOR           = BLENDER_SOCKET_COLORS['BOOLEAN']
MATERIAL_SOCKET_COLOR       = BLENDER_SOCKET_COLORS['SHADER']
OBJECT_SOCKET_COLOR         = BLENDER_SOCKET_COLORS['OBJECT']
COLLECTION_SOCKET_COLOR     = BLENDER_SOCKET_COLORS['COLLECTION']
VECTOR_SOCKET_COLOR         = BLENDER_SOCKET_COLORS['VECTOR']
TRANSFORM_SOCKET_COLOR      = BLENDER_SOCKET_COLORS['MATRIX']
ROLLOUT_SOCKET_COLOR        = BLENDER_SOCKET_COLORS['UNUSED']

MAPPING_SOCKET_COLOR        = (0.250, 0.273, 0.750, 1.0)
CHANNEL_SOCKET_COLOR        = (0.0, 0.83, 0.63, 1.0)
EFFECT_SOCKET_COLOR         = (0.92, 0.45, 0.5, 1.0)
VOLUME_SOCKET_COLOR         = (0.35, 0.65, 0.95, 1.0)
PLUGIN_SOCKET_COLOR         = (1.0, 1.0, 1.0, 1.0)
OBJ_PROP_SOCKET_COLOR       = (0.8, 0.2, 0.5, 1.0)


# Plugins whose socket classes have always used the full plugin name (e.g. TexRamp -> "TR" clashed
# with TexRemap)
_NO_ABBREVIATE_PLUGINS = {'TexRamp', 'TexComposite'}

# Parameters whose classes use the full plugin name, because their abbreviated class name is shared with a
# parameter of another plugin that has a different default, label, limits or items. All other parameters
# keep the abbreviated name, even when they share a class.
# The list is fixed on purpose: scenes store the class name, so editing a plugin description must never rename
# a class. initDynamicSocketTypes() reports new clashes; add them here together with an upgrade script that
# moves the old sockets to the new classes (see upgrade_0062).
_FULL_NAME_PARAMS = {(pluginType, attrName) for pluginType, attrNames in {
    'BRDFCarPaint':             ('base_bump_amount', 'base_glossiness', 'base_traceReflections', 'coat_bump_amount', 'cutoff_threshold', 'doubleSided',
                                'flake_glossiness', 'flake_map_size', 'flake_orientation', 'flake_scale', 'flake_size', 'mapping_type',
                                'traceReflections', 'trace_depth'),
    'BRDFCarPaint2':            ('base_bump_amount', 'base_glossiness', 'base_traceReflections', 'coat_bump_amount', 'cutoff_threshold', 'doubleSided',
                                'flake_glossiness', 'flake_map_size', 'flake_orientation', 'flake_scale', 'flake_size', 'mapping_type',
                                'traceReflections', 'trace_depth'),
    'BRDFHair3':                ('diffuse_amount', 'diffuse_color'),
    'BRDFHair4':                ('diffuse_amount', 'diffuse_color'),
    'BRDFLayered':              ('transparency',),
    'BRDFLight':                ('transparency',),
    'ColorCorrect':             ('source_color_colortex',),
    'ColorCorrection':          ('source_color_colortex',),
    'LightCylinder':            ('shadowBias', 'units'),
    'LightDirect':              ('bumped_below_surface_check', 'shadowBias', 'shadowColor_colortex', 'shadowColor_tex'),
    'LightDome':                ('bumped_below_surface_check', 'shadowBias', 'shadowColor_colortex', 'shadowColor_tex'),
    'LightSphere':              ('shadowBias', 'units'),
    'LightSpot':                ('shadowBias', 'units'),
    'RenderChannelCoat':        ('alias', 'enableDeepOutput', 'name'),
    'RenderChannelColor':       ('alias', 'enableDeepOutput', 'name'),
    'RenderChannelCoverage':    ('enableDeepOutput', 'name'),
    'RenderChannelCryptomatte': ('alias', 'enableDeepOutput', 'name'),
    'TexBitmap':                ('jitter', 'placement_type'),
    'TexBulge':                 ('jitter', 'placement_type'),
    'TexCellular':              ('alpha_mult', 'alpha_offset', 'jitter'),
    'TexChecker':               ('alpha_mult', 'alpha_offset', 'jitter'),
    'TexCloth':                 ('alpha_mult', 'alpha_offset', 'jitter'),
    'TexColorConstant':         ('color',),
    'TexCombineColor':          ('color',),
    'TexFalloff':               ('fresnel_ior',),
    'TexFresnel':               ('fresnel_ior',),
    'TexGradient':              ('alpha_mult', 'alpha_offset'),
    'TexGranite':               ('alpha_mult', 'alpha_offset'),
    'TexGrid':                  ('alpha_mult', 'alpha_offset'),
    'TexLayered':               ('alpha_mult', 'alpha_offset'),
    'TexLeather':               ('alpha_mult', 'alpha_offset'),
    'TexNoiseMax':              ('color1', 'color2'),
    'TexNoiseMaya':             ('color1', 'color2'),
    'TexRandom':                ('color',),
    'TexRock':                  ('color',),
    'TexSampler':               ('transform',),
    'TexSky':                   ('transform',),
    'TexSmoke':                 ('alpha_mult', 'alpha_offset', 'iterations', 'size'),
    'TexSnow':                  ('alpha_mult', 'alpha_offset', 'thickness', 'threshold'),
    'TexSoftbox':               ('alpha_mult', 'alpha_offset'),
    'TexSpeckle':               ('alpha_mult', 'alpha_offset', 'size'),
    'TexSplat':                 ('alpha_mult', 'alpha_offset', 'iterations', 'size', 'threshold'),
    'TexStencil':               ('alpha_mult', 'alpha_offset'),
    'TexStucco':                ('alpha_mult', 'alpha_offset', 'size', 'thickness', 'threshold'),
    'TexSwirl':                 ('alpha_mult', 'alpha_offset'),
    'UVWGenChannel':            ('duvw_scale', 'nsamples', 'uvw_channel'),
    'xsiUVWGenChannel':         ('duvw_scale', 'nsamples', 'uvw_channel'),
}.items() for attrName in attrNames}


def getDynamicSocketClassName(pluginType, socketTypeName, attrName, legacy=False):
    """ Construct name for a dynamic socket class.

        Dynamic socket classes are created for the properties read from plugin descriptions.
        They are based on custom vray socket classes

        @param legacy - True for the abbreviated name that a _FULL_NAME_PARAMS parameter's sockets had in
                        scenes saved before it got its own class
    """
    def abbreviateTitle(str):
        return ''.join(filter(lambda c: c >= 'A' and c <= 'Z', str))

    # make the typeName unique per type, node and attribute
    useFullName = (pluginType in _NO_ABBREVIATE_PLUGINS) or (((pluginType, attrName) in _FULL_NAME_PARAMS) and not legacy)
    pluginToken = pluginType if useFullName else abbreviateTitle(pluginType)
    suffix = '%s_%s' % (pluginToken, attrName)
    typeName = '%s_%s' % (socketTypeName, suffix)
    # bpy has obscene limitation of 64 symbols for class name!
    if len(typeName) >= 64:
        hashed = hashlib.sha1(typeName.encode('utf-8')).hexdigest()
        hashLen = 64 - 1 - (len(socketTypeName) + 1)
        typeName = "%s_%s" % (socketTypeName, hashed[0:hashLen])
    return typeName


def _setSockDefaultValue(sockParams, socketTypeName, attrDesc):
    """ Sets the default value of a socket, applying necessary conversions based on the socket type.
    """
    if "default" not in attrDesc:
        return

    # The socket proxies the plugin property group, so its default must be in the same UI units
    value = attribute_utils.getUIDefault(attrDesc)
    match socketTypeName:
        case 'VRaySocketColor':
            sockParams['default'] = attribute_utils.toColor(value)
        case 'VRaySocketAColor':
            sockParams['default'] = attribute_utils.toAColor(value)
        case 'VRaySocketTransform':
            sockParams['default'] = attribute_utils.tupleTo4x4MatrixLayout(value)
        case _:
            sockParams['default'] = value


def registerDynamicSocketClass(pluginType, socketTypeName, attrName):
    """ Construct and register a dynamic socket class.

        'Dynamic' socket classes are created for the properties read from plugin descriptions.
        The reason why 'static' socket classes cannot be used for them is because the socket
        parameters should be registered Blender properties whose attributes' values (e.g. min, max,
        default etc) are read-only after registration. Even if two sockets are of the same underlying
        type, different classes should be registered for them if their attributes differ. It inconvenient
        to keep track of socket types that are shared between different plugin parameters, so a dedicated
        class is registered for each plugin parameter.
    """
    if not attrName:
        debug.printError(f"Could not register dynamic socket type for {pluginType}::{socketTypeName}")
        return

    if socketTypeName not in DYNAMIC_SOCKET_OVERRIDES:
        return

    pluginModule = getPluginModule(pluginType)
    dynamicTypeName = getDynamicSocketClassName(pluginType, socketTypeName, attrName)
    _registerDynamicSocketClass(dynamicTypeName, pluginModule, socketTypeName, attrName)

    if (pluginType, attrName) in _FULL_NAME_PARAMS:
        # Keep the old shared class registered, so that the sockets of scenes saved before still load.
        # An upgrade script moves them to the plugin's own class.
        legacyTypeName = getDynamicSocketClassName(pluginType, socketTypeName, attrName, legacy=True)
        _registerDynamicSocketClass(legacyTypeName, pluginModule, socketTypeName, attrName)


def _getOverrideParams(pluginModule, socketTypeName, attrName):
    """ The parameters of the property that a dynamic socket class overrides (see
        DYNAMIC_SOCKET_OVERRIDES), or None if it overrides none.
    """
    import copy

    if not (typeInfo := DYNAMIC_SOCKET_OVERRIDES[socketTypeName]):
        return None

    # Failing to copy here will result in all sockets of this base type sharing the same data
    overrideParams = copy.deepcopy(typeInfo[2])
    attrDesc = attribute_utils.getAttrDesc(pluginModule, attrName)

    # Although the socket is just a proxy to the data in the property group, we need
    # to set the non-data attributes of its value member explicitly. If we don't do this
    # the UX of the socket will be different from that of the property in the property group.
    overrideParams['name'] = attribute_utils.getAttrDisplayName(attrDesc)
    attribute_utils.setAttrDescription(overrideParams, attrDesc)
    attribute_utils.setAttrSubtype(overrideParams, attrDesc, pluginModule)
    attribute_utils.setAttrPrecision(overrideParams, attrDesc)
    attribute_utils.setAttrLimits(overrideParams, attrDesc)
    attribute_utils.setAttrOptions(overrideParams, attrDesc, pluginModule)
    attribute_utils.setAttrSearch(overrideParams, attrDesc, pluginModule)

    _setSockDefaultValue(overrideParams, socketTypeName, attrDesc)
    return overrideParams


def _getSocketClassSignature(pluginModule, socketTypeName, attrName):
    """ What the dynamic socket class of a plugin parameter registers. Parameters with the same
        signature can share a class.
    """
    overrideParams = _getOverrideParams(pluginModule, socketTypeName, attrName) or {}
    attrDesc = getPluginAttr(pluginModule, attrName)
    return (repr(sorted((k, v) for k, v in overrideParams.items() if not callable(v))),
            repr(attrDesc.get('items')), repr(attrDesc.get('items_hidden_unless_set')),
            attrDesc.get('inclusion_mode_prop'))


def _registerDynamicSocketClass(dynamicTypeName, pluginModule, socketTypeName, attrName):
    global DYNAMIC_SOCKET_CLASSES
    global DYNAMIC_SOCKET_CLASS_NAMES

    if dynamicTypeName not in DYNAMIC_SOCKET_CLASS_NAMES:
        socketTypeAttributes = {
            'bl_idname': dynamicTypeName,
            '__annotations__': {}
        }

        # Dynamic sockets may list one property whose attributes will be overridden
        # with the info specified in the plugin description.
        if (overrideParams := _getOverrideParams(pluginModule, socketTypeName, attrName)) is not None:
            overrideName, overrideType, _ = DYNAMIC_SOCKET_OVERRIDES[socketTypeName]
            socketTypeAttributes['__annotations__'][overrideName] = overrideType(**overrideParams)

        socketBaseClass = getattr(sys.modules[__name__], socketTypeName)

        # Some sockets require custom registration info for their properties (not the default set in
        # the DYNAMIC_SOCKET_OVERRIDES list)
        if regFunction := getattr(socketBaseClass, 'getPropertyRegistrationInfo', None):
            attrDesc = getPluginAttr(pluginModule, attrName)
            registrationInfo = regFunction(attrDesc)

            for propInfo in registrationInfo:
                propName = propInfo[0]
                propRegValue = propInfo[1]

                socketTypeAttributes['__annotations__'][propName] = propRegValue

        newType = type(
            dynamicTypeName,
            (socketBaseClass,),
            socketTypeAttributes
        )

        bpy.utils.register_class(newType)

        DYNAMIC_SOCKET_CLASSES.add(newType)
        DYNAMIC_SOCKET_CLASS_NAMES.add(dynamicTypeName)


def addInput(node, socketType, socketName, attrName='', pluginType='', visible=True, isMultiInput=False):
    """ Add an input socket to a node.

        @param node - the parent node for the socket. For dynamic sockets, its vray_plugin field should be set.
        @param socketType - the name of the socket class (e.g. VRaySocketInt)
        @param socketName - the name of the socket
        @param attrName - plugin property attribute holding the data to show in the socket
        @param visible - True to draw the socket in both the node and the property pages. False to only
                    draw it in the property pages (some sockets are added to the node so that their
                    values could be animated. Blender has a limitation of being able to animate only
                    direct children of a node, and not e.g. the values in the attached property group)
    """

    baseType = socketType

    # Input sockets may or may not be backed by a plugin property. For every socket of the first kind,
    # a dedicated class is registered during the VRay addon initialization. The second kind is bound to
    # data that is not directly exported to VRay but is part of node operation logic.

    if attrName:
        if (socketType in DYNAMIC_SOCKET_OVERRIDES):
            dynamicType = getDynamicSocketClassName(pluginType, socketType, attrName)
            if dynamicType not in DYNAMIC_SOCKET_CLASS_NAMES:
                raise Exception(f"Dynamic socket class not registered for {node.vray_plugin}::{socketType}::{socketName}: {dynamicType}")

            socketType = dynamicType
        elif socketType in STRUCTURAL_SOCKET_CLASSES:
            socketType = STRUCTURAL_SOCKET_CLASSES[socketType]

    createdSocket: bpy.types.NodeSocket = node.inputs.new(socketType, socketName, use_multi_input=isMultiInput)

    if not hasattr(createdSocket, 'vray_attr'):
        debug.printError(f"Created a non-VRay socket of type {socketType}. Socket class must descend from VRaySocket.")

    if createdSocket.name != socketName:
        # Blender might change the name if a socket with the same name already exists.
        debug.printError(f"Socket name was changed during creation, probably due to a name conflict: {socketType}::{socketName} => {createdSocket.name}")

    # Socket has to be disabled in order to not participate in the
    # 'Show/Hide Unconnected Sockets' operation. All other functionality is unaffected.
    createdSocket.enabled = visible

    createdSocket.hide = not visible
    createdSocket.show_expanded = True
    createdSocket.vray_socket_base_type = baseType
    createdSocket.vray_attr = attrName
    createdSocket.vray_plugin = pluginType

    _configureInPanel(createdSocket)

    return createdSocket


def moveExtendSocketToBottom(node: bpy.types.Node):
    """ Move the extend socket to the end of the node's input list """
    if sockExtend := next((s for s in node.inputs if s.bl_idname == 'VRaySocketExtend'), None):
        node.inputs.move(node.inputs.find(sockExtend.name), len(node.inputs) - 1)


def addSpecialChannelSockets(node: bpy.types.Node):
    """ Add the missing special render channel sockets to a channels container node and keep
        them above the numbered 'Channel N' sockets. No-op if they are all already there.
    """
    existing = {s.bl_idname for s in node.inputs}
    if not (missing := [d for d in SPECIAL_CHANNEL_SOCKETS.values() if d.inputType not in existing]):
        return

    for sockDesc in missing:
        addInput(node, sockDesc.inputType, sockDesc.name)

    for idx, sockDesc in enumerate(SPECIAL_CHANNEL_SOCKETS.values()):
        sock = next((s for s in node.inputs if s.bl_idname == sockDesc.inputType), None)
        # Only move when the socket is out of place - a redundant move still triggers a node
        # tree update, which is not safe while the container node is being built
        if sock and (curIdx := node.inputs.find(sock.name)) != idx:
            node.inputs.move(curIdx, idx)


def getSpecialChannelSocket(containerNode: bpy.types.Node, channelNodeType: str):
    """ The special socket of a channels container for the given render channel node type, or
        None if that channel uses the numbered 'Channel N' sockets. The socket is created if the
        container predates it.
    """
    if not (sockDesc := SPECIAL_CHANNEL_SOCKETS.get(channelNodeType)):
        return None

    addSpecialChannelSockets(containerNode)
    return next((s for s in containerNode.inputs if s.bl_idname == sockDesc.inputType), None)


def addChannelOutput(node: bpy.types.Node):
    """ Add the output socket of a render channel node. The channels with a special socket get
        their own type and label; all the others share the generic 'Channel' output.
    """
    if sockDesc := SPECIAL_CHANNEL_SOCKETS.get(node.bl_idname):
        return addOutput(node, sockDesc.outputType, sockDesc.name)

    return addOutput(node, 'VRaySocketRenderChannelOutput', "Channel")


def getChannelOutput(node: bpy.types.Node):
    """ The output socket carrying a render channel node's channel, or None. """
    return next((s for s in node.outputs if s.bl_idname in RENDER_CHANNEL_OUTPUT_TYPES), None)


def _configureInPanel(sock: bpy.types.NodeSocket):
    """ Set socket's initial state if it is placed on a panel or if it is a 'panel' socket """
    assert not sock.is_output, "Only input sockets may be placed onz panels"

    # findPluginModule, not getPluginModule: a generic plugin node carries the type of a plugin
    # V-Ray has no description for, and the latter raises for those.
    if (pluginModule := findPluginModule(sock.getPluginName())) is not None:
        if sock.bl_idname == 'VRaySocketRollout':
            panelDesc = getSocketPanel(pluginModule, sock.vray_attr)
            sock.is_open = not panelDesc.get('default_closed', True)
        elif panelName := getSocketPanelName(pluginModule, sock.vray_attr):
            # This is a regular socket that is shown in a panel
            panelDesc = getSocketPanel(pluginModule, panelName)
            sock.nest_level = 1
            sock.hide = panelDesc.get('default_closed', True)


def addOutput(node: bpy.types.Node, socketType: str, socketName: str, attrName: str=None, description: str=None):
    if socketName in node.outputs:
        return node.outputs[socketName]

    createdSocket = node.outputs.new(socketType, socketName)

    createdSocket.vray_socket_base_type = socketType

    if attrName is not None:      createdSocket.vray_attr   = attrName
    if description is not None:   createdSocket.description = description

    return createdSocket


def getHiddenInput(node: bpy.types.Node, sockName: str):
    """ Retrieve a hiden input socket from a node. """

    for i in node.inputs:
        if i.name == sockName:
            return i
    return None


def removeInputs(node, sockNames:list[str], removeLinked=False):
    """ Removes several input sockets in a transactional manner """

    sockets = [s for s in node.inputs if (s.name in sockNames) and (removeLinked or not s.is_linked)]

    # Only remove the sockets if all of them can be removed
    if len(sockets) == len(sockNames):
        for s in sockets:
            # Remove links before deleting the socket,
            # as nodes connected to it will also be affected
            removeSocketLinks(s)

            node.inputs.remove(s)

        return True

    return False

# UNUSED
def _isConnectionMuted(inputSocket):
    def getConnectedNode(nodeSocket):
        for l in nodeSocket.links:
            if l.from_node:
                return l.from_node
        return None

    muted = False
    conNode = getConnectedNode(inputSocket)
    if conNode:
        muted = conNode.mute
    return muted


def _wrapperSocketSetItem(self, value):
    propGroup = getattr(self.node, self.getPluginName())
    setattr(propGroup, self.vray_attr, value)


def _wrapperSocketGetItem(self):
    propGroup = getattr(self.node, self.getPluginName())
    return getattr(propGroup, self.vray_attr)


def _wrapperSocketGetItemWithConv(self, convFunc):
    propGroup = getattr(self.node, self.getPluginName())
    return convFunc(getattr(propGroup, self.vray_attr))


class VRaySocket(bpy.types.NodeSocket):
    # The type of the plugin which holds the attribute specified in vray_attr.
    # vray_plugin and vray_attr should both be either set or unset.
    vray_attr: bpy.props.StringProperty(
        name = "V-Ray Attribute",
        description = "V-Ray plugin's attribute name",
        options = {'HIDDEN'},
        default = ""
    )

    # The type of the plugin which holds the attribute specified in vray_attr.
    # vray_plugin and vray_attr should both be either set or unset.
    vray_plugin: bpy.props.StringProperty(
        name = "V-Ray Plugin",
        description = "Type of the V-Ray plugin containing vray_attr",
        options = {'HIDDEN'},
        default = ""
    )

    # Dynamic socket types derive from a 'base' (or 'template') socket type. The name of the
    # template type is used to query for socket properties.
    vray_socket_base_type: bpy.props.StringProperty(
        name = "V-Ray Socket Base Type",
        description = "V-Ray socket template type",
        options = {'HIDDEN'},
        default = ""
    )

    # A group node socket created before its internal link. The group sync copies the inner
    # node's value into it once linked.
    needs_inner_value: bpy.props.BoolProperty(
        name = "Needs Inner Value",
        description = "Group node socket still waiting for the value of the node it feeds inside the group",
        options = {'HIDDEN'},
        default = False
    )

    # Identifier of the group interface socket that a group node socket mirrors. Unlike the
    # name, it survives renames.
    group_interface_id: bpy.props.StringProperty(
        name = "Group Interface ID",
        description = "Identifier of the group interface socket this group node socket mirrors",
        options = {'HIDDEN'},
        default = ""
    )

    nest_level: bpy.props.IntProperty(
        name = "Nest level",
        description = "The nest level of the socket when part of a rollout",
        default = 0
    )

    ui_enabled: bpy.props.BoolProperty(
        name = "UI Enabled",
        description = "Enable/disable socket's UI",
        options = {'HIDDEN'},
        default = True
    )

    def hasActiveFarLink(self, nearLink=None):
        """ @param nearLink - this socket's link, when the caller already has it """
        return self.getFarLink(nearLink) is not None

    def getFarLink(self, nearLink=None):
        return getFarNodeLinkImpl(self, nearLink=nearLink)

    def exportLinked(self, pluginDesc, attrDesc, linkValue):
        pluginDesc.setAttribute(attrDesc['attr'], linkValue)

    def exportUnlinked(self, nodeCtx: NodeContext, pluginDesc, attrDesc):
        # Resetting the attribute will enable the default export procedure to export the value
        pluginDesc.resetAttribute(attrDesc['attr'])

    def getNestedLayout(self, layout: bpy.types.UILayout):
        if self.nest_level == 0:
            col = layout
        else:
            split = layout.split(factor = 0.01 + self.nest_level * 0.02, align = True)
            split.column()
            col = split.column()

        return col

    def getPluginName(self):
        """ Get the name of the plugin that the socket is associated with. """

        # All newly created sockets cache the plugin name in VRaySocket.vray_plugin.
        # Fall through if the cached name no longer maps to a property group on the
        # node - this happens when a variant's base_plugin_type changes between
        # addon versions (e.g. Reflection IOR went from RenderChannelGlossiness to
        # RenderChannelColor) and existing scenes still have the old name cached.
        if self.vray_plugin and hasattr(self.node, self.vray_plugin):
            return self.vray_plugin

        if hasattr(self.node, 'vray_plugin'):
            return self.node.vray_plugin

        return 'NONE'

    def draw(self, context, layout, node, text):
        """ Draw handler for all vray socket types. It will setup the correct layout
            for the socket. Children may draw in their draw_impl method.
        """
        layout = self.getNestedLayout(layout)
        row = layout.row()
        row.enabled = self.ui_enabled
        row.alignment = layout.alignment

        # When connected to a GroupInput inside a group tree, just show the label
        # (no value widget). This matches Cycles behavior and avoids showing
        # stale values that are actually controlled from the group node exterior.
        if self._isConnectedToGroupInput():
            row.label(text=self._sockLabel())
            return

        if fnDraw := getattr(self, 'draw_impl', None):
            fnDraw(context, row, node, self._sockLabel())
        else:
            row.label(text=self._sockLabel())

    def _isConnectedToGroupInput(self):
        """ Return True if this input socket is linked (possibly through
            reroutes) to a NodeGroupInput node.
        """
        if self.is_output or not self.is_linked:
            return False
        link = getSourceLinkThroughReroutes(self)
        return link is not None and link.from_node.bl_idname == 'NodeGroupInput'


    def _sockLabel(self):
        from vray_blender.lib.condition_processor import evaluateCondition, isCondition
        from vray_blender.lib.attribute_utils import formatAttributeName

        node = self.node


        # findPluginModule, not getPluginModule: a generic plugin node carries the type of a plugin
        # V-Ray has no description for, and the latter raises for those.
        pluginName = self.getPluginName()
        if (pluginModule := findPluginModule(pluginName)) is not None:
            sockDesc = getInputSocketDesc(pluginModule, self.vray_attr)

            if (sockDesc is not None) and ((label := sockDesc.get('label')) is not None):
                if not isCondition(label):
                    return label
                # A conditional label reads the node's property group. Generic plugin nodes
                # keep their values in the sockets and have none, so fall back to the name.
                if (propGroup := getattr(node, pluginName, None)) is not None:
                    return evaluateCondition(propGroup, node, label)

        # No label definition was found, draw using the original socket name
        return formatAttributeName(self.name)


class VRayValueSocket(VRaySocket):
    def setValue(self, value):
        """ Currently, this method is just syntactic sugar.
            TODO: Add conversions for the target data types
        """
        self.value = value

    def exportUnlinked(self, nodeCtx: NodeContext, pluginDesc, attrDesc):
        # Only export the attribute if custom export code has not set a value for it yet.
        # This might happen if the attributes are exported out-of-order, e.g. a meta
        # property which exports one or more real attributes.
        pluginDesc.setAttribute(attrDesc['attr'], self.value, overwriteExisting=False)

    def draw_property(self, context, layout, text, expand=False, slider=True, placeholder=''):
        """ Draw as property in a property page, not as a socket.
            This method is used to show socket values on property pages.
        """
        layout.prop(self, 'value', text=text, expand=expand, slider=slider, placeholder=placeholder)

    def copy(self, dest):
        dest.value = self.value


class VRaySocketRollout(VRaySocket):
    is_open: bpy.props.BoolProperty(
        default = False,
        update = lambda self, value: self.updateIsOpen(value)
    )

    def updateIsOpen(self, context: bpy.types.Context):
        from vray_blender.nodes.utils import computeSocketVisibility

        pluginName = self.getPluginName()
        pluginModule = getPluginModule(pluginName)
        panelSockets = pluginModule.SocketPanels.get(self.vray_attr, [])
        propGroup = getVrayPropGroup(self.node)
        sockDescByAttr = {s['name']: s for s in pluginModule.Node.get('input_sockets', [])}

        for sockAttrName in panelSockets:
            sock = next((s for s in self.node.inputs if s.vray_attr == sockAttrName), None)
            if sock:
                hide, _ = computeSocketVisibility(sock, sockDescByAttr.get(sockAttrName),
                                                  self.node, pluginModule, propGroup)
                sock.hide = hide
            # Do nothing if the socket is missing. This is a normal situation right
            # after the rollout socket is created because its is_open property is
            # set before any of the sokets it groups have been added to the node.


    def exportLinked(self, pluginDesc, attrDesc, linkValue):
        assert False, "Rollouts sockets should not be linked"

    def exportUnlinked(self, nodeCtx: NodeContext, pluginDesc, attrDesc):
        # Rollout sockets have nothing to export.
        pass

    @classmethod
    def draw_color_simple(cls):
        return ROLLOUT_SOCKET_COLOR

    def draw_impl(self, context, layout, node, text):
        layout.alignment = 'LEFT'
        icon = 'DOWNARROW_HLT' if self.is_open else 'RIGHTARROW'
        layout.prop(self, 'is_open', text=text, emboss = False, icon = icon)


class VRaySocketMult(VRayValueSocket):
    multiplier: bpy.props.FloatProperty(
        name        = "Multiplier",
        description = "Blend factor between the texture and the value",
        subtype     = 'PERCENTAGE',
        precision   = 0,
        min         = 0.0,
        soft_max    = 100.0,
        default     = 100.0,
        update      = selectedObjectTagUpdate
    )

    def computeLinkMultiplier(self):
        """ Compute the multuplier that has to be used on the link with fromSocket.

            The presence of this function indicates whether multiplication converter plugins
            should be exported for a given socket type.

            @return the multiplier value, if multiplication is needed, else None.
        """
        # Epsilon is deliberately not used for the multiplier comparison. We want to skip multiplication only if
        # the value is not a result of a computation.
        if math.isclose(self.multiplier, 100.0):
            # No multiplication needed
            return None

        return self.multiplier / 100.0


    def draw_impl(self, context, layout, node, text):
        if self.is_output:
            layout.label(text=text)
        elif self.hasActiveFarLink():
            split = layout.split(factor=0.6)
            split.prop(self, 'multiplier', text=text)
            split.prop(self, 'value', text="")
        elif type(self.value) is mathutils.Color:
            split = layout.split(factor=0.6)
            split.label(text=text)
            split.prop(self, 'value', text="")
        else:
            layout.prop(self, 'value', text=text)

    def copy(self, dest):
        dest.multiplier = self.multiplier
        super().copy(dest)


class VRaySocketUse(VRayValueSocket):
    use: bpy.props.BoolProperty(
        name        = "Use",
        description = "Use socket",
        default     = True,
        update = selectedObjectTagUpdate
    )

    def getFarLink(self, nearLink=None):
        return super().getFarLink(nearLink) if self.use else None

    def onLinkConnected(self):
        # Enable the 'use' toggle so a freshly connected input takes effect without an
        # extra manual step. Called from the deferred link handler in VRayNodeBase.update()
        # (not from insert_link, where the tree topology is not yet safe to touch).
        self.use = True

    def copy(self, dest):
        dest.use = self.use
        super().copy(dest)


 ######   ########  #######  ##     ## ######## ######## ########  ##    ##
##    ##  ##       ##     ## ###   ### ##          ##    ##     ##  ##  ##
##        ##       ##     ## #### #### ##          ##    ##     ##   ####
##   #### ######   ##     ## ## ### ## ######      ##    ########     ##
##    ##  ##       ##     ## ##     ## ##          ##    ##   ##      ##
##    ##  ##       ##     ## ##     ## ##          ##    ##    ##     ##
 ######   ########  #######  ##     ## ########    ##    ##     ##    ##


class VRaySocketGeom(VRayValueSocket):
    bl_idname = 'VRaySocketGeom'
    bl_label  = 'Geometry socket'

    value: bpy.props.StringProperty(
        name = "Geometry",
        description = "Geometry",
        default = ""
    )

    @classmethod
    def draw_color_simple(cls):
        return GEOMETRY_SOCKET_COLOR


 #######  ########        ## ########  ######  ########
##     ## ##     ##       ## ##       ##    ##    ##
##     ## ##     ##       ## ##       ##          ##
##     ## ########        ## ######   ##          ##
##     ## ##     ## ##    ## ##       ##          ##
##     ## ##     ## ##    ## ##       ##    ##    ##
 #######  ########   ######  ########  ######     ##


class VRaySocketObject(VRayValueSocket):
    """ Used for properties of type PLUGIN """
    bl_idname = 'VRaySocketObject'
    bl_label  = 'Object socket'

    value: bpy.props.StringProperty(
        name = "Object",
        description = "Object",
        default = "",
        update = selectedObjectTagUpdate
    )

    @classmethod
    def draw_color_simple(cls):
        return COLLECTION_SOCKET_COLOR

    def exportUnlinked(self, nodeCtx: NodeContext, pluginDesc, attrDesc):
        attrValue = self.value

        if not self.value:
            # This will explicitly reset the property value in V-Ray
            attrValue = AttrPlugin()

        pluginDesc.setAttribute(attrDesc['attr'], attrValue)


class VRaySocketObjectList(VRaySocket):
    """ A list of plugins.

        Accepts either a single plugin or a list of plugins which are exported as
        list[AttrPlugun].
    """
    bl_idname = 'VRaySocketObjectList'
    bl_label  = 'Object list'

    @classmethod
    def draw_color_simple(cls):
        return COLLECTION_SOCKET_COLOR


    def exportLinked(self, pluginDesc, attrDesc, linkValue):
        # Allow plugging in sockets with single-plugin output
        if not isinstance(linkValue, list):
            assert type(linkValue) is AttrPlugin
            linkValue = [] if linkValue.isEmpty() else [linkValue]

        # Export the object list
        super().exportLinked(pluginDesc, attrDesc, linkValue)


    def exportUnlinked(self, pluginDesc, attrDesc, linkValue):
        # The property will be exported by the template. This method definition
        # is intended to suppress the one in the base class.
        pass


class VRaySocketIncludeExcludeList(VRaySocketObjectList):
    """ Include/exclude object list.

        This socket combines two plugin properties: a list and a boolean telling whether
        the list is exclusion or inclusion one.
    """
    bl_idname = 'VRaySocketInlcudeExcludeList'
    bl_label  = 'Include/exclude list'

    def setItem(self, value, attrName):
        propGroup = getattr(self.node, self.getPluginName())
        setattr(propGroup, attrName, value)


    def getItem(self, attrName):
        propGroup = getattr(self.node, self.getPluginName())
        return getattr(propGroup, attrName)

    @staticmethod
    def getPropertyRegistrationInfo(attrDesc):
        if not (linkedAttrName := attrDesc.get('inclusion_mode_prop')):
            return []

        inclusionMode = bpy.props.EnumProperty(
            items = [
                ('0', 'Exclude', 'Exclude selected items'),
                ('1', 'Include', 'Include only selected items')
            ],
            set = lambda s, v: VRaySocketIncludeExcludeList.setItem(s, v, linkedAttrName),
            get = lambda s: VRaySocketIncludeExcludeList.getItem(s, linkedAttrName),
            name = 'Mode',
            default = '0'
        )
        return [('inclusionMode', inclusionMode)]

    def draw_impl(self, context, layout, node, text):
        row = layout.row()
        row.label(text=text)

        if self.hasActiveFarLink():
            row.prop(self, 'inclusionMode', text='Type', expand=True)

    @classmethod
    def draw_color_simple(cls):
        return COLLECTION_SOCKET_COLOR

    def exportLinked(self, pluginDesc, attrDesc, linkValue):
        # Export the object list
        super().exportLinked(pluginDesc, attrDesc, linkValue)

        if propInclude := attrDesc.get('inclusion_mode_prop'):
            pluginDesc.setAttribute(propInclude, self.inclusionMode == '1')


#### ##    ## ########
 ##  ###   ##    ##
 ##  ####  ##    ##
 ##  ## ## ##    ##
 ##  ##  ####    ##
 ##  ##   ###    ##
#### ##    ##    ##


class VRaySocketInt(VRayValueSocket):
    bl_idname = 'VRaySocketInt'
    bl_label  = 'Integer socket'

    value: bpy.props.IntProperty(
        name = "Value",
        description = "Value",
        min = -1024,
        max =  1024,
        soft_min = -100,
        soft_max =  100,
        default = 1,
        update = selectedObjectTagUpdate
    )

    def draw_impl(self, context, layout, node, text):
        if self.hasActiveFarLink():
            layout.label(text=text)
        else:
            layout.prop(self, 'value', text=text)

    @classmethod
    def draw_color_simple(cls):
        return INT_SOCKET_COLOR


class VRaySocketIntNoValue(VRaySocket):
    bl_idname = 'VRaySocketIntNoValue'
    bl_label  = 'Integer socket'

    @classmethod
    def draw_color_simple(cls):
        return INT_SOCKET_COLOR


class VRaySocketBool(VRayValueSocket):
    bl_idname = 'VRaySocketBool'
    bl_label  = 'Boolean socket'

    value: bpy.props.BoolProperty(
        name = "Value",
        description = "Value",
        default = False,
        update = selectedObjectTagUpdate
    )

    def draw_impl(self, context, layout, node, text):
        if self.is_output or self.hasActiveFarLink():
            layout.label(text=text)
        else:
            layout.prop(self, 'value', text=text)

    @classmethod
    def draw_color_simple(cls):
        return BOOL_SOCKET_COLOR


class VRaySocketEnum(VRayValueSocket):
    bl_idname = 'VRaySocketEnum'
    bl_label  = 'Enum socket'

    def setItem(self, selectedIndex):
        # Blender uses Int for enum values, but they are strings in the property group.
        # Convert the incoming index to the enum value's identifier sstring.

        pluginModule = getPluginModule(self.getPluginName())
        attrDesc = getPluginAttr(pluginModule, self.vray_attr)
        newValue = attrDesc['items'][selectedIndex][0]

        propGroup = getattr(self.node, self.getPluginName())
        setattr(propGroup, self.vray_attr, newValue)


    def getItem(self):
        # Blender uses Int for enum values, but they are strings in the property group.
        # Return the index of the currently selected item.
        propGroup = getattr(self.node, self.getPluginName())
        selectedItem = getattr(propGroup, self.vray_attr)
        pluginModule = getPluginModule(self.getPluginName())
        attrDesc = getPluginAttr(pluginModule, self.vray_attr)

        for i, item in enumerate(attrDesc['items']):
            if item[0] == selectedItem:
                return i
        return -1

    @staticmethod
    def _hiddenItemsCallback(attrDesc, hiddenIds):
        """ Items that leave out 'hiddenIds' unless the socket holds one of them, e.g. a mapping type only a
            conversion or an import sets. Each item is numbered by its position, which getItem() and
            setItem() work with.
        """
        allItems = [(*item, '', i) for i, item in enumerate(attrDesc['items'])]
        # Blender reads the returned strings after the call, so they must stay referenced.
        itemsCache = []
        def itemsCallback(self, context):
            selected = self.getItem()
            itemsCache[:] = [item for item in allItems if item[0] not in hiddenIds or item[4] == selected]
            return itemsCache
        return itemsCallback

    @staticmethod
    def getPropertyRegistrationInfo(attrDesc):
        if hiddenIds := attrDesc.get('items_hidden_unless_set'):
            # A callable 'items' takes the default as the item's number, which is its position.
            defaultId = attribute_utils.getBlenderDefault(attrDesc)
            itemArgs = {
                'items': VRaySocketEnum._hiddenItemsCallback(attrDesc, hiddenIds),
                'default': next(i for i, item in enumerate(attrDesc['items']) if item[0] == defaultId),
            }
        else:
            itemArgs = {
                'items': tuple(tuple(sub) for sub in attrDesc['items']),
                # Same default as the plugin property group
                'default': attribute_utils.getBlenderDefault(attrDesc),
            }
        prop = bpy.props.EnumProperty(
                # Blender heads the open dropdown with the property's name. A node body draws
                # no label, so this is the only place the parameter is named.
                name = getAttrDisplayName(attrDesc),
                description = attrDesc.get('desc', 'Value'),
                **itemArgs,
                set = VRaySocketEnum.setItem,
                get = VRaySocketEnum.getItem,
                options=set()
            )
        return [('value', prop)]

    @classmethod
    def draw_color_simple(cls):
        return HIDDEN_SOCKET_COLOR


######## ##        #######     ###    ########
##       ##       ##     ##   ## ##      ##
##       ##       ##     ##  ##   ##     ##
######   ##       ##     ## ##     ##    ##
##       ##       ##     ## #########    ##
##       ##       ##     ## ##     ##    ##
##       ########  #######  ##     ##    ##


class VRaySocketFloat(VRaySocketMult):
    bl_idname = 'VRaySocketFloat'
    bl_label  = 'Float socket'

    value: bpy.props.FloatProperty(
        name = "Value",
        description = "Value",
        precision = 3,
        soft_min = -100.0,
        soft_max =  100.0,
        default = 0.5,
        update = selectedObjectTagUpdate
    )

    @classmethod
    def draw_color_simple(cls):
        return FLOAT_SOCKET_COLOR


class VRaySocketFloatNoValue(VRaySocket):
    bl_idname = 'VRaySocketFloatNoValue'
    bl_label  = 'Float socket'

    @classmethod
    def draw_color_simple(cls):
        return FLOAT_SOCKET_COLOR


class VRaySocketWeight(VRayValueSocket):
    bl_idname = 'VRaySocketWeight'
    bl_label  = 'Weight socket'

    value: bpy.props.FloatProperty(
        name = "Value",
        description = "Weight from 0 to 1",
        precision = 3,
        min = 0.0,
        max = 1.0,
        default = 1.0,
        update = selectedObjectTagUpdate
    )

    def draw_impl(self, context, layout, node, text):
        if self.is_output or self.hasActiveFarLink():
            layout.label(text=text)
        else:
            layout.prop(self, 'value', text=text)

    @classmethod
    def draw_color_simple(cls):
        return FLOAT_SOCKET_COLOR


######## ##        #######     ###    ########     ######   #######  ##        #######  ########
##       ##       ##     ##   ## ##      ##       ##    ## ##     ## ##       ##     ## ##     ##
##       ##       ##     ##  ##   ##     ##       ##       ##     ## ##       ##     ## ##     ##
######   ##       ##     ## ##     ##    ##       ##       ##     ## ##       ##     ## ########
##       ##       ##     ## #########    ##       ##       ##     ## ##       ##     ## ##   ##
##       ##       ##     ## ##     ##    ##       ##    ## ##     ## ##       ##     ## ##    ##
##       ########  #######  ##     ##    ##        ######   #######  ########  #######  ##     ##


class VRaySocketFloatColor(VRaySocketMult):
    bl_idname = 'VRaySocketFloatColor'
    bl_label  = 'Float color socket'

    value: bpy.props.FloatProperty(
        name = "Value",
        description = "Value",
        precision = 3,
        min = -100000.0,
        max =  100000.0,
        soft_min = -100.0,
        soft_max =  100.0,
        default = 0.5,
        update = selectedObjectTagUpdate
    )

    @classmethod
    def draw_color_simple(cls):
        return FLOAT_SOCKET_COLOR


 ######   #######  ##        #######  ########
##    ## ##     ## ##       ##     ## ##     ##
##       ##     ## ##       ##     ## ##     ##
##       ##     ## ##       ##     ## ########
##       ##     ## ##       ##     ## ##   ##
##    ## ##     ## ##       ##     ## ##    ##
 ######   #######  ########  #######  ##     ##


class VRaySocketColor(VRaySocketMult):
    bl_idname = 'VRaySocketColor'
    bl_label  = 'Color socket'

    value: bpy.props.FloatVectorProperty(
        name = "Color",
        description = "Color",
        subtype = 'COLOR',
        min = 0.0,
        max = 1.0,
        soft_min = 0.0,
        soft_max = 1.0,
        update = selectedObjectTagUpdate
    )

    @classmethod
    def draw_color_simple(cls):
        return RGBA_SOCKET_COLOR


# Socket that can be a color and also connected to a texture
class VRaySocketColorTexture(VRaySocketMult):
    """ Meta socket which exports one of 2 bound properties depending on whether it is linked or not.

        Bound properties:
        - a texture in 'tex_prop' if linked
        - a color in 'color_prop' if not linked
    """
    bl_idname = 'VRaySocketColorTexture'
    bl_label  = 'Color socket'

    value: bpy.props.FloatVectorProperty(
        name = "Color",
        description = "Color",
        subtype = 'COLOR',
        min = 0.0,
        max = 1.0,
        soft_min = 0.0,
        soft_max = 1.0,
        default = mathutils.Color((1.0, 1.0, 1.0)),
        update = selectedObjectTagUpdate
    )

    def exportLinked(self, pluginDesc, attrDesc, linkValue):
        super().exportLinked(pluginDesc, attrDesc, linkValue)
        if propUseTex := attrDesc.get('use_tex_prop'):
            pluginDesc.setAttribute(propUseTex, True)
        # Stash the flat color too, so export_utils' COLOR_TEXTURE case can fall back to it.
        pluginDesc.setAttribute(attrDesc['color_prop'], mathutils.Color(self.value[:]))

    def exportUnlinked(self, nodeCtx: NodeContext, pluginDesc, attrDesc):
        pluginDesc.setAttribute(attrDesc['attr'], mathutils.Color(self.value[:]))
        if propUseTex := attrDesc.get('use_tex_prop'):
            pluginDesc.setAttribute(propUseTex, False)

    @classmethod
    def draw_color_simple(cls):
        return RGBA_SOCKET_COLOR


class VRaySocketAColor(VRaySocketMult):
    bl_idname = 'VRaySocketAColor'
    bl_label  = 'Color with Alpha socket'

    value: bpy.props.FloatVectorProperty(
        name = "Color",
        description = "Color",
        subtype = 'COLOR',
        min = 0.0,
        max = 1.0,
        soft_min = 0.0,
        soft_max = 1.0,
        size = 4,
        update = selectedObjectTagUpdate,
        default = AColor((1.0, 1.0, 1.0, 1.0))
    )

    def exportUnlinked(self, nodeCtx: NodeContext, pluginDesc, attrDesc):
        pluginDesc.setAttribute(attrDesc['attr'], AColor(self.value[:]))

    @classmethod
    def draw_color_simple(cls):
        return RGBA_SOCKET_COLOR


class VRaySocketColorNoValue(VRaySocket):
    bl_idname = 'VRaySocketColorNoValue'
    bl_label  = 'Color socket'

    @classmethod
    def draw_color_simple(cls):
        return RGBA_SOCKET_COLOR


class VRaySocketPluginUse(VRaySocketUse):
    """ Meta socket which decides whether to export a linked node based on the value
        of a separate boolean property. The boolean property is drawn as a checkbox.

        NOTE: Ths name of the socket is no longer correct but changing it would require
        a special upgrade procedure. TODO: Create an upgrade path that will allow
        changing socket names.

        Bound properties:
        - a BRDF plugin in 'target_prop'. Exported if the property in 'use_prop' is True
        - a boolean property in 'use_prop'
    """
    bl_idname = 'VRaySocketPluginUse'
    bl_label  = "BRDF socket with a 'use' flag"

    def exportLinked(self, pluginDesc, attrDesc, linkValue):
        pluginDesc.setAttribute(attrDesc['bound_props']['use_prop'], self.use)
        pluginDesc.setAttribute(attrDesc['bound_props']['target_prop'], linkValue)

    def exportUnlinked(self, nodeCtx: NodeContext, pluginDesc, attrDesc):
        pluginDesc.setAttribute(attrDesc['bound_props']['use_prop'], False)
        pluginDesc.setAttribute(attrDesc['bound_props']['target_prop'], AttrPlugin())

    def draw_property(self, context, layout, text, expand=False, slider=True):
        """ Draw as property in a property page, not as a socket.
            This method is used to show socket values on property pages.
        """
        # Show the name of the 'use' property as a label, not the one of the
        # meta property.
        pluginModule = getPluginModule(self.getPluginName())
        metaAttr = getPluginAttr(pluginModule, self.vray_attr)
        useAttrName = metaAttr['bound_props']['use_prop']

        if (sockDesc := getInputSocketDesc(pluginModule, self.vray_attr)) is not None and (label := sockDesc.get('label')):
            attrLabel = label
        else:
            useAttrDesc = attribute_utils.getAttrDesc(pluginModule, useAttrName)
            attrLabel = attribute_utils.getAttrDisplayName(useAttrDesc)

        layout.prop(self, 'use', text=attrLabel, expand=expand, slider=slider)

    def draw_impl(self, context, layout, node, text):
        split = layout.split(factor=0.9)
        labelPart = split.column()
        labelPart.enabled = self.use
        labelPart.label(text=text)
        split.prop(self, 'use', text="")

    @classmethod
    def draw_color_simple(cls):
        return MATERIAL_SOCKET_COLOR


class VRaySocketColorMult(VRaySocketMult):
    bl_idname = 'VRaySocketColorMult'
    bl_label  = 'Color socket with multiplier'

    value: bpy.props.FloatVectorProperty(
        name = "Color",
        description = "Color",
        subtype = 'COLOR',
        min = 0.0,
        max = 1.0,
        soft_min = 0.0,
        soft_max = 1.0,
        default = mathutils.Color((1.0, 1.0, 1.0)),
        update = selectedObjectTagUpdate
    )

    @classmethod
    def draw_color_simple(cls):
        return RGBA_SOCKET_COLOR


class VRaySocketColorUse(VRaySocketMult):
    bl_idname = 'VRaySocketColorUse'
    bl_label  = 'Color socket with enabler'

    # The 'value' property has to be defined for some common socket processing
    # to be successful. Proxy the value to the 'target' bound property.
    value: bpy.props.FloatVectorProperty(
        name = "Color",
        description = "Color",
        subtype = 'COLOR',
        min = 0.0,
        max = 1.0,
        soft_min = 0.0,
        soft_max = 1.0,
        default = mathutils.Color((1.0, 1.0, 1.0)),
        get = lambda s: s.getItem(),
        set = lambda s, v: s.setItem(v),
    )

    def getItem(self):
        targetAttrName, _ = self._getBoundProperty()
        if colorSocket := getInputSocketByAttr(self.node, targetAttrName):
            return colorSocket.value
        return getattr(getVrayPropGroup(self.node), targetAttrName)

    def setItem(self, value):
        targetAttrName, _ = self._getBoundProperty()
        if colorSocket := getInputSocketByAttr(self.node, targetAttrName):
            colorSocket.value = value
        else:
            setattr(getVrayPropGroup(self.node), targetAttrName, value)

    def draw_impl(self, context, layout, node, text):
        targetAttrName, useAttrName = self._getBoundProperty()
        propGroup    = getVrayPropGroup(self.node)
        pluginModule = getPluginModule(self.getPluginName())
        targetAttr   = getPluginAttr(pluginModule, targetAttrName)
        label        = getAttrDisplayName(targetAttr)
        use          = getattr(propGroup, useAttrName)

        colLabel = layout.split(factor=0.6)

        labelPart = colLabel.column()
        labelPart.enabled = use
        if self.hasActiveFarLink():
            labelPart.prop(self, 'multiplier', text=label)
        else:
            labelPart.label(text=label)

        colColor = colLabel.split(factor=0.75)

        colorPart = colColor.column()
        colorPart.enabled = use
        colorPart.prop(propGroup, targetAttrName, text="")

        colUse = colColor.column()
        colUse.prop(propGroup, useAttrName, text="")


    def exportLinked(self, pluginDesc, attrDesc, linkValue):
        targetAttrName, useAttrName = self._getBoundProperty()
        propGroup = getVrayPropGroup(self.node)
        use = getattr(propGroup, useAttrName)
        value = linkValue if use else AttrPlugin()

        pluginDesc.setAttribute(targetAttrName, value)


    def exportUnlinked(self, nodeCtx: NodeContext, pluginDesc, attrDesc):
        targetAttrName, useAttrName = self._getBoundProperty()
        propGroup = getVrayPropGroup(self.node)
        use = getattr(propGroup, useAttrName)
        value = getattr(propGroup, targetAttrName) if use else AttrPlugin()

        pluginDesc.setAttribute(targetAttrName, value)


    def onLinkConnected(self):
        _, useAttrName = self._getBoundProperty()
        setattr(getVrayPropGroup(self.node), useAttrName, True)


    def _getBoundProperty(self):
        pluginModule   = getPluginModule(self.getPluginName())
        metaAttr       = getPluginAttr(pluginModule, self.vray_attr)

        targetAttrName = metaAttr['bound_props']['target_prop']
        useAttrName    = metaAttr['bound_props']['use_prop']

        return targetAttrName, useAttrName

    @classmethod
    def draw_color_simple(cls):
        return RGBA_SOCKET_COLOR


##     ## ########  ######  ########  #######  ########
##     ## ##       ##    ##    ##    ##     ## ##     ##
##     ## ##       ##          ##    ##     ## ##     ##
##     ## ######   ##          ##    ##     ## ########
 ##   ##  ##       ##          ##    ##     ## ##   ##
  ## ##   ##       ##    ##    ##    ##     ## ##    ##
   ###    ########  ######     ##     #######  ##     ##


class VRaySocketVectorBase(VRayValueSocket):
    bl_idname = 'VRaySocketVectorBase'
    bl_label  = 'Vector Socket Base'

    def draw_impl(self, context, layout, node, text):
        if self.is_output or self.hasActiveFarLink():
            layout.label(text=text)
        else:
            layout.row().column().prop(self, 'value', text=text)

    @classmethod
    def draw_color_simple(cls):
        return VECTOR_SOCKET_COLOR


class VRaySocketVector(VRaySocketVectorBase):
    bl_idname = 'VRaySocketVector'
    bl_label  = 'Vector Socket'

    value: bpy.props.FloatVectorProperty(
        name = "Vector",
        description = "Vector",
        unit = 'NONE',
        default = mathutils.Vector((0.0, 0.0, 0.0)),
        update = selectedObjectTagUpdate
    )


class VRaySocketVectorInt(VRaySocketVectorBase):
    bl_idname = 'VRaySocketVectorInt'
    bl_label  = 'Int Vector Socket'

    value: bpy.props.IntVectorProperty(
        name = "Vector",
        description = "Int Vector",
        default = (0, 0, 0),
        update = selectedObjectTagUpdate
    )


# Base socket class for transform vectors (Rotation, Scale, Offset)
class VRaySocketVectorTransformBase(VRaySocketVectorBase):
    def draw_impl(self, context, layout, node, text):
        if (objSock := self.node.inputs.get('Object')) and objSock.hasActiveFarLink():
            layout.label(text=text)
        else:
            super().draw_impl(context, layout, node, text)


class VRaySocketVectorRotation(VRaySocketVectorTransformBase):
    bl_idname = 'VRaySocketVectorRotation'
    bl_label  = 'Vector Socket Rotation'

    value: bpy.props.FloatVectorProperty(
        name = "Rotation",
        description = "Rotation",
        unit = 'ROTATION',
        subtype = 'EULER',
        step = 10,
        size = 3,
        precision = 3,
        update = selectedObjectTagUpdate,
        default = mathutils.Vector((0.0, 0.0, 0.0)),
    )


class VRaySocketVectorScale(VRaySocketVectorTransformBase):
    bl_idname = 'VRaySocketVectorScale'
    bl_label  = 'Vector Socket Scale'

    value: bpy.props.FloatVectorProperty(
        name = "Scale",
        description = "Scale",
        subtype = 'XYZ',
        size = 3,
        precision = 3,
        step = 1,
        update = selectedObjectTagUpdate,
        default = mathutils.Vector((1.0, 1.0, 1.0)),
    )


class VRaySocketVectorOffset(VRaySocketVectorTransformBase):
    bl_idname = 'VRaySocketVectorOffset'
    bl_label  = 'Vector Socket Offset'

    value: bpy.props.FloatVectorProperty(
        name = "Offset",
        description = "Offset",
        unit = 'LENGTH',
        subtype = 'XYZ',
        size = 3,
        precision = 3,
        step = 1,
        update = selectedObjectTagUpdate,
        default = mathutils.Vector((0.0, 0.0, 0.0)),
    )


 ######   #######   #######  ########  ########   ######
##    ## ##     ## ##     ## ##     ## ##     ## ##    ##
##       ##     ## ##     ## ##     ## ##     ## ##
##       ##     ## ##     ## ########  ##     ##  ######
##       ##     ## ##     ## ##   ##   ##     ##       ##
##    ## ##     ## ##     ## ##    ##  ##     ## ##    ##
 ######   #######   #######  ##     ## ########   ######


class VRaySocketCoords(VRayValueSocket):
    bl_idname = 'VRaySocketCoords'
    bl_label  = 'Mapping socket'

    value: bpy.props.StringProperty(
        name        = "UVW Mapping",
        description = "UVW Mapping",
        default     = ""
    )

    def draw_impl(self, context, layout, node, text):
        layout = self.getNestedLayout(layout)
        layout.label(text=text)

    @classmethod
    def draw_color_simple(cls):
        return MAPPING_SOCKET_COLOR

    def exportUnlinked(self, nodeCtx: NodeContext, pluginDesc: PluginDesc, attrDesc):
        uvwGenPlugin = AttrPlugin()

        # Do not implicitly attach mapping nodes to mapping nodes themselves
        if not pluginDesc.type.startswith('UVWGen'):
            uvwGenPlugin = exportDefaultUVWGenChannel(nodeCtx)

        pluginDesc.setAttribute(attrDesc['attr'], uvwGenPlugin)


class VRaySocketBRDF(VRayValueSocket):
    bl_idname = 'VRaySocketBRDF'
    bl_label  = 'BRDF socket'

    value: bpy.props.StringProperty(
        name        = "Default BRDF",
        description = "Default BRDF",
        default     = "BRDFNOBRDFISSET"
    )


    @classmethod
    def draw_color_simple(cls):
        return MATERIAL_SOCKET_COLOR


 ######  ######## ########  #### ##    ##  ######
##    ##    ##    ##     ##  ##  ###   ## ##    ##
##          ##    ##     ##  ##  ####  ## ##
 ######     ##    ########   ##  ## ## ## ##   ####
      ##    ##    ##   ##    ##  ##  #### ##    ##
##    ##    ##    ##    ##   ##  ##   ### ##    ##
 ######     ##    ##     ## #### ##    ##  ######


class VRaySocketString(VRayValueSocket):
    bl_idname = 'VRaySocketString'
    bl_label  = 'String socket'

    value: bpy.props.StringProperty(
        name        = "String",
        description = "String",
        default     = "",
        update = selectedObjectTagUpdate
    )

    def draw_impl(self, context, layout, node, text):
        layout.prop(self, 'value', text=text)

    @classmethod
    def draw_color_simple(cls):
        return HIDDEN_SOCKET_COLOR


##     ##    ###    ######## ######## ########  ####    ###    ##
###   ###   ## ##      ##    ##       ##     ##  ##    ## ##   ##
#### ####  ##   ##     ##    ##       ##     ##  ##   ##   ##  ##
## ### ## ##     ##    ##    ######   ########   ##  ##     ## ##
##     ## #########    ##    ##       ##   ##    ##  ######### ##
##     ## ##     ##    ##    ##       ##    ##   ##  ##     ## ##
##     ## ##     ##    ##    ######## ##     ## #### ##     ## ########


class VRaySocketMtl(VRayValueSocket):
    bl_idname = 'VRaySocketMtl'
    bl_label  = 'Material Socket'

    value: bpy.props.StringProperty(
        name        = "Default Material",
        description = "Default material",
        default     = "MANOMATERIALISSET"
    )

    @classmethod
    def draw_color_simple(cls):
        return MATERIAL_SOCKET_COLOR


########   ##        ##     ##   ######    ####  ##    ##
##     ##  ##        ##     ##  ##    ##    ##   ###   ##
##     ##  ##        ##     ##  ##          ##   ####  ##
########   ##        ##     ##  ##   ####   ##   ## ## ##
##         ##        ##     ##  ##    ##    ##   ##  ####
##         ##        ##     ##  ##    ##    ##   ##   ###
##         ########   #######    ######    ####  ##    ##


class VRaySocketObjectProps(VRayValueSocket):
    bl_idname = 'VRaySocketObjectProps'
    bl_label  = 'Object Properties Socket'


    @classmethod
    def draw_color_simple(cls):
        return OBJ_PROP_SOCKET_COLOR

    def copy(self, dest):
        # No `value` property to copy; this socket is a pass-through marker
        # used to wire object property flags between nodes.
        pass


class VRaySocketPlugin(VRayValueSocket):
    bl_idname = 'VRaySocketPlugin'
    bl_label  = 'Plugin Socket'

    value: bpy.props.StringProperty(
        name        = "Plugin Name",
        description = "Plugin Name",
        default     = ""
    )

    @classmethod
    def draw_color_simple(cls):
        return PLUGIN_SOCKET_COLOR


########  ######## ##    ## ########  ######## ########      ######  ##     ##    ###    ##    ## ##    ## ######## ##
##     ## ##       ###   ## ##     ## ##       ##     ##    ##    ## ##     ##   ## ##   ###   ## ###   ## ##       ##
##     ## ##       ####  ## ##     ## ##       ##     ##    ##       ##     ##  ##   ##  ####  ## ####  ## ##       ##
########  ######   ## ## ## ##     ## ######   ########     ##       ######### ##     ## ## ## ## ## ## ## ######   ##
##   ##   ##       ##  #### ##     ## ##       ##   ##      ##       ##     ## ######### ##  #### ##  #### ##       ##
##    ##  ##       ##   ### ##     ## ##       ##    ##     ##    ## ##     ## ##     ## ##   ### ##   ### ##       ##
##     ## ######## ##    ## ########  ######## ##     ##     ######  ##     ## ##     ## ##    ## ##    ## ######## ########


class VRaySocketRenderChannelBase(VRaySocketUse):
    """ Shared body of the render channels container's input sockets. Deliberately not
        registered: registering a socket class whose base is itself registered detaches the
        base's Python class from its instances, so the container's sockets are siblings
        sharing this mixin instead of deriving from each other.
    """
    value: bpy.props.StringProperty(
        name        = "",
        description = "",
        default     = ""
    )

    def draw_impl(self, context, layout, node, text):
        split = layout.split(factor=0.9)
        labelPart = split.column()
        labelPart.enabled = self.use
        labelPart.label(text=text)

        layoutCheckbox = split.row()
        layoutCheckbox.enabled = self.is_linked
        layoutCheckbox.prop(self, 'use', text="")

    @classmethod
    def draw_color_simple(cls):
        return CHANNEL_SOCKET_COLOR


class VRaySocketRenderChannel(VRaySocketRenderChannelBase):
    bl_idname = 'VRaySocketRenderChannel'
    bl_label  = 'Render Channel Socket'


# One input/output socket pair per single-instance render channel, so that the link rules can
# keep each of these channels off the numbered 'Channel N' slots, and everything else off theirs.
# See SPECIAL_CHANNEL_SOCKETS.

class VRaySocketRenderChannelLightMix(VRaySocketRenderChannelBase):
    bl_idname = 'VRaySocketRenderChannelLightMix'
    bl_label  = 'Light Mix Render Channel Socket'


class VRaySocketRenderChannelDenoiser(VRaySocketRenderChannelBase):
    bl_idname = 'VRaySocketRenderChannelDenoiser'
    bl_label  = 'Denoiser Render Channel Socket'


class VRaySocketRenderChannelOutputBase(VRaySocket):
    """ Shared body of the render channel nodes' output sockets. Deliberately not registered,
        for the same reason as VRaySocketRenderChannelBase.
    """
    value: bpy.props.StringProperty(
        name        = "",
        description = "",
        default     = ""
    )

    @classmethod
    def draw_color_simple(cls):
        return CHANNEL_SOCKET_COLOR


class VRaySocketRenderChannelOutput(VRaySocketRenderChannelOutputBase):
    bl_idname = 'VRaySocketRenderChannelOutput'
    bl_label  = 'Render Channel Ouput Socket'


class VRaySocketRenderChannelLightMixOutput(VRaySocketRenderChannelOutputBase):
    bl_idname = 'VRaySocketRenderChannelLightMixOutput'
    bl_label  = 'Light Mix Render Channel Output Socket'


class VRaySocketRenderChannelDenoiserOutput(VRaySocketRenderChannelOutputBase):
    bl_idname = 'VRaySocketRenderChannelDenoiserOutput'
    bl_label  = 'Denoiser Render Channel Output Socket'


######## ######## ######## ########  ######  ########  ######
##       ##       ##       ##       ##    ##    ##    ##    ##
##       ##       ##       ##       ##          ##    ##
######   ######   ######   ######   ##          ##     ######
##       ##       ##       ##       ##          ##          ##
##       ##       ##       ##       ##    ##    ##    ##    ##
######## ##       ##       ########  ######     ##     ######


class VRaySocketEffect(VRaySocketUse):
    bl_idname = 'VRaySocketEffect'
    bl_label  = 'Effect Socket'

    value: bpy.props.StringProperty(
        name        = "",
        description = "",
        default     = ""
    )

    def draw_impl(self, context, layout, node, text):
        split = layout.split(factor=0.9)
        labelPart = split.column()
        labelPart.enabled = self.use
        labelPart.label(text=text)

        layoutCheckbox = split.row()
        layoutCheckbox.enabled = self.is_linked
        layoutCheckbox.prop(self, 'use', text="")

    @classmethod
    def draw_color_simple(cls):
        return EFFECT_SOCKET_COLOR


class VRaySocketEffectOutput(VRaySocket):
    bl_idname = 'VRaySocketEffectOutput'
    bl_label  = 'Effect Socket Socket'

    value: bpy.props.StringProperty(
        name        = "",
        description = "",
        default     = ""
    )

    @classmethod
    def draw_color_simple(cls):
        return EFFECT_SOCKET_COLOR


class VRaySocketVolume(VRaySocket):
    bl_idname = 'VRaySocketVolume'
    bl_label  = 'Volume Socket'

    value: bpy.props.StringProperty(
        name        = "",
        description = "",
        default     = ""
    )

    @classmethod
    def draw_color_simple(cls):
        return VOLUME_SOCKET_COLOR


class VRaySocketVolumeOutput(VRaySocket):
    bl_idname = 'VRaySocketVolumeOutput'
    bl_label  = 'Volume Output Socket'

    value: bpy.props.StringProperty(
        name        = "",
        description = "",
        default     = ""
    )

    @classmethod
    def draw_color_simple(cls):
        return VOLUME_SOCKET_COLOR


######## ########     ###    ##    ##  ######  ########  #######  ########  ##     ##
   ##    ##     ##   ## ##   ###   ## ##    ## ##       ##     ## ##     ## ###   ###
   ##    ##     ##  ##   ##  ####  ## ##       ##       ##     ## ##     ## #### ####
   ##    ########  ##     ## ## ## ##  ######  ######   ##     ## ########  ## ### ##
   ##    ##   ##   ######### ##  ####       ## ##       ##     ## ##   ##   ##     ##
   ##    ##    ##  ##     ## ##   ### ##    ## ##       ##     ## ##    ##  ##     ##
   ##    ##     ## ##     ## ##    ##  ######  ##        #######  ##     ## ##     ##


class VRaySocketTransform(VRayValueSocket):
    bl_idname = 'VRaySocketTransform'
    bl_label  = 'Transform Socket'

    value: bpy.props.FloatVectorProperty(
        name = "Matrix",
        description = "Matrix",
        size=16,
        subtype='MATRIX',
        default=[b for a in mathutils.Matrix.Identity(4) for b in a],
        update = selectedObjectTagUpdate
    )

    @classmethod
    def draw_color_simple(cls):
        return TRANSFORM_SOCKET_COLOR

    def exportUnlinked(self, nodeCtx: NodeContext, pluginDesc, attrDesc):
        value = self.value

        # 'MATRIX' and 'MATRIX_TEXTURE' attributes are exported as 3x3 matrix
        if attrDesc["type"] in ('MATRIX', 'MATRIX_TEXTURE'):
            value = self.value.to_3x3()

        pluginDesc.setAttribute(attrDesc['attr'], value)

    def copy(self, dest):
        # Transform sockets are effectively pass-through: their value is a
        # 4x4 matrix that's almost always driven by an upstream transform
        # node, not edited directly. Copying the raw matrix between sockets
        # also trips Blender's matrix-assign validation on some versions.
        pass


########  ########  ######   ####  ######  ######## ########     ###    ######## ####  #######  ##    ##
##     ## ##       ##    ##   ##  ##    ##    ##    ##     ##   ## ##      ##     ##  ##     ## ###   ##
##     ## ##       ##         ##  ##          ##    ##     ##  ##   ##     ##     ##  ##     ## ####  ##
########  ######   ##   ####  ##   ######     ##    ########  ##     ##    ##     ##  ##     ## ## ## ##
##   ##   ##       ##    ##   ##        ##    ##    ##   ##   #########    ##     ##  ##     ## ##  ####
##    ##  ##       ##    ##   ##  ##    ##    ##    ##    ##  ##     ##    ##     ##  ##     ## ##   ###
##     ## ########  ######   ####  ######     ##    ##     ## ##     ##    ##    ####  #######  ##    ##


class VRaySocketExtend(VRaySocket):
    """
    Custom socket used to add +/- buttons at the bottom for VRay nodes that
    accept an arbitrary amount of inputs.

    Attributes:
        add_operator (str): Operator to call when clicking the add button.
        del_operator (str): Operator to call when clicking the remove button.
    """
    bl_idname = 'VRaySocketExtend'
    bl_label  = 'Extend Socket'

    add_operator: bpy.props.StringProperty(
        name = "Add Operator",
        description = "Operator to call when clicking the add button",
        default = ""
    )
    del_operator: bpy.props.StringProperty(
        name = "Remove Operator",
        description = "Operator to call when clicking the remove button",
        default = ""
    )

    def draw_impl(self, context, layout, node, text):
        layout.emboss = 'NONE'
        row = layout.row()
        row.operator(self.add_operator, icon='ADD', text="")
        row.operator(self.del_operator, icon='REMOVE', text="")
        layout.emboss = 'NORMAL'

    @classmethod
    def draw_color_simple(cls):
        return (0.0, 0.0, 0.0, 0.0)


def getRegClasses():
    return (
        VRaySocketGeom,
        VRaySocketObject,
        VRaySocketIncludeExcludeList,
        VRaySocketObjectList,
        VRaySocketInt,
        VRaySocketBool,
        VRaySocketString,
        VRaySocketEnum,
        VRaySocketIntNoValue,
        VRaySocketFloat,
        VRaySocketFloatColor,
        VRaySocketFloatNoValue,
        VRaySocketColor,
        VRaySocketColorTexture,
        VRaySocketAColor,
        VRaySocketColorNoValue,
        VRaySocketColorMult,
        VRaySocketVector,
        VRaySocketVectorInt,
        VRaySocketVectorRotation,
        VRaySocketVectorScale,
        VRaySocketVectorOffset,
        VRaySocketCoords,
        VRaySocketBRDF,
        VRaySocketMtl,
        VRaySocketRenderChannel,
        VRaySocketRenderChannelOutput,
        VRaySocketRenderChannelLightMix,
        VRaySocketRenderChannelDenoiser,
        VRaySocketRenderChannelLightMixOutput,
        VRaySocketRenderChannelDenoiserOutput,
        VRaySocketEffect,
        VRaySocketEffectOutput,
        VRaySocketVolume,
        VRaySocketVolumeOutput,
        VRaySocketTransform,
        VRaySocketPlugin,
        VRaySocketObjectProps,
        VRaySocketPluginUse,
        VRaySocketColorUse,
        VRaySocketWeight,
        VRaySocketRollout,
        VRaySocketExtend,
    )

# A socket's properties are registered as part of the RNA structure of the socket
# and are therefore unique per socket class. This means that e.g. in order to have different
# min/max limits on the socket, a dedicated class must be registered for each combination.
# This is why, for all dynamically created sockets, we need to register a dedicated class.
#
# The following list contains the socket classes wich require such dynamic registration.
# Each item should describe a socket class with an optional dynamically registered property.
# In addition to the dynamic properties in the list, sockets may implement a static
# getPropertyRegistrationInfo() function which should return a list of any additional
# properties to be registered.
DYNAMIC_SOCKET_OVERRIDES = {
    'VRaySocketInt': (
        'value', bpy.props.IntProperty, {
            'name':  "Value",
            'description':  "Value",
            'set': _wrapperSocketSetItem,
            'get': _wrapperSocketGetItem
        }
    ),
    'VRaySocketBool': (
        'value', bpy.props.BoolProperty, {
            'name':  "Value",
            'description':  "Value",
            'set': _wrapperSocketSetItem,
            'get': _wrapperSocketGetItem
        }
    ),
    'VRaySocketEnum': (
        'value', bpy.props.EnumProperty, {
            'name':  "Value",
            'description':  "Value"
        }
    ),
    'VRaySocketIntNoValue': (
        'value', bpy.props.IntProperty, {
            'name': "Value",
            'description': "Value",
            'min': -1024,
            'max':  1024,
            'soft_min': -100,
            'soft_max':  100,
            'default': 1
        }
    ),
    'VRaySocketFloat': (
        'value', bpy.props.FloatProperty, {
            'name': "Value",
            'description': "Value",
            'precision': 3,
            'set': _wrapperSocketSetItem,
            'get': _wrapperSocketGetItem
        }
    ),
    'VRaySocketFloatColor': (
        'value', bpy.props.FloatProperty, {
            'name': "Value",
            'description': "Value",
            'precision': 3,
            'set': _wrapperSocketSetItem,
            'get': _wrapperSocketGetItem
        }
    ),
    'VRaySocketColor': (
        'value', bpy.props.FloatVectorProperty, {
            'name': "Color",
            'description': "Color",
            'subtype': 'COLOR',
            'min': 0.0,
            'max': 1.0,
            'soft_min': 0.0,
            'soft_max': 1.0,
            'set': _wrapperSocketSetItem,
            'get': _wrapperSocketGetItem
        }
    ),
    'VRaySocketColorTexture': (
        'value', bpy.props.FloatVectorProperty, {
            'name': "Color",
            'description': "Color",
            'subtype': 'COLOR',
            'min': 0.0,
            'max': 1.0,
            'soft_min': 0.0,
            'soft_max': 1.0,
            'set': _wrapperSocketSetItem,
            'get': _wrapperSocketGetItem
        }
    ),
    'VRaySocketAColor': (
        'value', bpy.props.FloatVectorProperty, {
            'name': "Color",
            'description': "Color",
            'subtype': 'COLOR',
            'min': 0.0,
            'max': 1.0,
            'soft_min': 0.0,
            'soft_max': 1.0,
            'size': 4,
            'set': _wrapperSocketSetItem,
            'get': lambda s: _wrapperSocketGetItemWithConv(s, attribute_utils.toAColor)
        }
    ),
    'VRaySocketPluginUse': (
        'use', bpy.props.BoolProperty, {
            'name':  "Use",
            'description':  "Use"
        }
    ),
    'VRaySocketColorMult': (
        'value', bpy.props.FloatVectorProperty, {
            'name': "Color",
            'description': "Color",
            'subtype': 'COLOR',
            'min': 0.0,
            'max': 1.0,
            'soft_min': 0.0,
            'soft_max': 1.0,
            'default': (1.0, 1.0, 1.0)
        }
    ),
    'VRaySocketVector': (
        'value', bpy.props.FloatVectorProperty, {
            'name': "Vector",
            'description': "Vector",
            'unit': 'NONE',
            'set': _wrapperSocketSetItem,
            'get': _wrapperSocketGetItem
        }
    ),
    'VRaySocketString': (
        'value', bpy.props.StringProperty, {
            'name': "String",
            'description': "String",
            'set': _wrapperSocketSetItem,
            'get': _wrapperSocketGetItem
        }
    ),
    "VRaySocketTransform": (
        'value', bpy.props.FloatVectorProperty, {
            'name': "Matrix",
            'description': "Matrix",
            'size': 16,
            'subtype': 'MATRIX',
            'set': _wrapperSocketSetItem,
            'get': _wrapperSocketGetItem
        }
    ),
    "VRaySocketIncludeExcludeList": (
    )
}


def initDynamicSocketTypes():
    skip_plugins = {"Node", "VRayExporter", "Includer",
        "CameraStereoscopic", "VRayRenderChannels"}

    socketParams = [] # (pluginType, socketType, attrName)

    for pluginType in PLUGIN_MODULES:
        if pluginType in skip_plugins:
            continue
        pluginModule = PLUGIN_MODULES[pluginType]

        for param in pluginModule.Parameters:
            attrName = param.get('attr', None)
            paramType = param.get('type', None)
            paramSubtype = param.get('subtype', None)

            # If there is a custom definition for the node in the plugin description, get the type from there.
            if (node := getInputSocketDesc(pluginModule, attrName)) and (nodeType := node.get('type', None)):
                paramType = nodeType

            if paramSocketType := attribute_types.getSocketType(paramType, paramSubtype):
                socketParams.append((pluginType, paramSocketType, attrName))

    # Report parameters missing from _FULL_NAME_PARAMS. These share the abbreviated class name with a parameter of
    # another plugin that has a different default, label, limits or items. The shared class gets the values of
    # whichever plugin registers it first, so the sockets of the other plugin reset to wrong values.
    paramsByClassName = defaultdict(list)
    for pluginType, socketType, attrName in socketParams:
        if attrName and (socketType in DYNAMIC_SOCKET_OVERRIDES):
            className = getDynamicSocketClassName(pluginType, socketType, attrName, legacy=True)
            paramsByClassName[className].append((pluginType, socketType, attrName))

    for className, params in paramsByClassName.items():
        if len(params) < 2:
            continue
        signatures = {_getSocketClassSignature(PLUGIN_MODULES[p], s, a) for p, s, a in params}
        missing = [f'{p}::{a}' for p, _, a in params if (p, a) not in _FULL_NAME_PARAMS]
        if (len(signatures) > 1) and missing:
            debug.printError(f"Socket class '{className}' is shared by parameters with different defaults, labels, limits or items. "
                             f"Add {', '.join(missing)} to _FULL_NAME_PARAMS.")

    for pluginType, socketType, attrName in socketParams:
        registerDynamicSocketClass(pluginType, socketType, attrName)


def register():
    initDynamicSocketTypes()

    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)


def unregister():
    global DYNAMIC_SOCKET_CLASSES
    global DYNAMIC_SOCKET_CLASS_NAMES

    for regClass in getRegClasses():
        bpy.utils.unregister_class(regClass)

    for regClass in DYNAMIC_SOCKET_CLASSES:
        bpy.utils.unregister_class(regClass)

    DYNAMIC_SOCKET_CLASSES.clear()
    DYNAMIC_SOCKET_CLASS_NAMES.clear()
