# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

# Sockets that got their own socket classes, so that 'Reset to Default Value' gives the value a new
# node starts with:
# - the BRDFLayered 'Blend Amount N' and the Environment 'GI' inputs
# - plugin parameters whose abbreviated class name was shared with a different parameter of another
#   plugin (see getDynamicSocketClassName). The old shared classes stay registered, so older scenes
#   still load.
# A socket's type cannot be changed in place, so the old sockets are replaced, keeping value, links and
# position (the position keeps the socket's animation data paths valid).

import bpy
from vray_blender.utils.upgrade_scene import scopedForUpgrade


def _vrayTrees():
    for collection in (bpy.data.materials, bpy.data.worlds, bpy.data.lights):
        for block in scopedForUpgrade(collection):
            if ntree := getattr(block, 'node_tree', None):
                yield ntree
    yield from scopedForUpgrade(bpy.data.node_groups)


def _baseType(sock: bpy.types.NodeSocket):
    return sock.bl_idname.split('_', 1)[0]


def _isStaleDynamicSocket(sock: bpy.types.NodeSocket):
    from vray_blender.nodes.sockets import DYNAMIC_SOCKET_OVERRIDES, DYNAMIC_SOCKET_CLASS_NAMES, getDynamicSocketClassName

    if ('_' not in sock.bl_idname) or (_baseType(sock) not in DYNAMIC_SOCKET_OVERRIDES) or not getattr(sock, 'vray_attr', ''):
        return False
    expected = getDynamicSocketClassName(sock.getPluginName(), _baseType(sock), sock.vray_attr)
    return (sock.bl_idname != expected) and (expected in DYNAMIC_SOCKET_CLASS_NAMES)


def _oldSocketIds(node: bpy.types.Node):
    """ Identifiers, not names: a node may have two inputs with the same name """
    match node.bl_idname:
        case 'VRayNodeBRDFLayered':
            ids = [s.identifier for s in node.inputs
                   if s.bl_idname == 'VRaySocketColor' and s.name.startswith("Blend Amount ")]
        case 'VRayNodeEnvironment':
            ids = [s.identifier for s in node.inputs
                   if s.bl_idname == 'VRaySocketEnvironmentOverride' and s.name == "GI"]
        case _:
            ids = []
    return ids + [s.identifier for s in node.inputs if _isStaleDynamicSocket(s)]


def _findInput(node: bpy.types.Node, identifier: str):
    return next((i, s) for i, s in enumerate(node.inputs) if s.identifier == identifier)


def _plainValue(value):
    return value[:] if hasattr(value, '__len__') and not isinstance(value, str) else value


def _replaceSocket(ntree: bpy.types.NodeTree, node: bpy.types.Node, identifier: str):
    from vray_blender.nodes.sockets import DYNAMIC_SOCKET_OVERRIDES, addInput
    from vray_blender.plugins.BRDF.BRDFLayered import addBlendAmountInput

    index, oldSock = _findInput(node, identifier)
    sockName = oldSock.name
    stateAttrs = ['multiplier', 'use', 'enabled', 'hide', 'show_expanded']

    if _isStaleDynamicSocket(oldSock):
        baseType = _baseType(oldSock)
        attrName = oldSock.vray_attr
        pluginType = oldSock.getPluginName()
        addNewSocket = lambda: addInput(node, baseType, sockName, attrName, pluginType)
        # Most plugin parameter sockets proxy the plugin property group; only the others store a value
        typeInfo = DYNAMIC_SOCKET_OVERRIDES[baseType]
        if typeInfo and ('get' not in typeInfo[2]) and (baseType != 'VRaySocketEnum'):
            stateAttrs.append(typeInfo[0])
    elif node.bl_idname == 'VRayNodeBRDFLayered':
        addNewSocket = lambda: addBlendAmountInput(node, sockName)
        stateAttrs.append('value')
    else:
        addNewSocket = lambda: addInput(node, 'VRaySocketEnvironmentGI', sockName, 'gi_tex', "SettingsEnvironment")
        stateAttrs.append('value')

    state = {attr: _plainValue(getattr(oldSock, attr)) for attr in stateAttrs if hasattr(oldSock, attr)}
    # Plain data, the socket surgery below invalidates the socket references of this node
    fromSockets = [(l.from_node.name, l.from_socket.identifier) for l in oldSock.links]

    node.inputs.remove(oldSock)

    newSock = addNewSocket()
    for attr, value in state.items():
        setattr(newSock, attr, value)
    newId = newSock.identifier
    node.inputs.move(_findInput(node, newId)[0], index)

    for fromNodeName, fromSockId in fromSockets:
        fromNode = ntree.nodes[fromNodeName]
        if fromSock := next((s for s in fromNode.outputs if s.identifier == fromSockId), None):
            ntree.links.new(fromSock, _findInput(node, newId)[1])


def run():
    for ntree in _vrayTrees():
        for node in ntree.nodes:
            for identifier in _oldSocketIds(node):
                _replaceSocket(ntree, node, identifier)


def check():
    return any(_oldSocketIds(node)
               for ntree in _vrayTrees()
               for node in ntree.nodes)
