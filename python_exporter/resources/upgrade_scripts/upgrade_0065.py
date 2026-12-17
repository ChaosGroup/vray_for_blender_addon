# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

# VBLD-1676: the edge length of displacement and subdivision is in pixels when view dependent and
# in scene units otherwise. The scene-units one now has its own property with a default that suits
# Blender's scene sizes. Where view dependence is off, copy the edge length that was used so far
# into it, so that the scene renders as before.
#
# VBLD-2890: the 2D displacement resolution now defaults to 1024 instead of 256. The property group
# stores a property only once it is assigned, so a node left on the old default would silently render
# with the new one. Pin the old default back.

import bpy
from vray_blender.utils.upgrade_scene import scopedForUpgrade, vrayNodeTrees


# Node type -> name of the property group with the edge length
_NODE_PROP_GROUPS = {
    'VRayNodeDisplacement':           'GeomDisplacedMesh',
    'VRayNodeGeomStaticSmoothedMesh': 'GeomStaticSmoothedMesh',
}

# What the resolution defaulted to before version 65
_OLD_RESOLUTION = 256


def _worldEdgeLengthPropGroups():
    for ntree in vrayNodeTrees(scopedForUpgrade):
        for node in ntree.nodes:
            if (propGroupName := _NODE_PROP_GROUPS.get(node.bl_idname)) is not None:
                propGroup = getattr(node, propGroupName)
                if not propGroup.view_dep:
                    yield propGroup


def _unsetResolutions():
    for ntree in vrayNodeTrees(scopedForUpgrade):
        for node in ntree.nodes:
            if node.bl_idname == 'VRayNodeDisplacement' and not node.GeomDisplacedMesh.is_property_set('resolution'):
                yield node.GeomDisplacedMesh


def _settings():
    for scene in scopedForUpgrade(bpy.data.scenes):
        settings = scene.vray.SettingsDefaultDisplacement
        if not settings.viewDependent:
            yield settings


def run():
    for propGroup in _worldEdgeLengthPropGroups():
        propGroup.edge_length_world = propGroup.edge_length

    for propGroup in _unsetResolutions():
        propGroup.resolution = _OLD_RESOLUTION

    for settings in _settings():
        settings.edgeLengthWorld = settings.edgeLength


def check():
    return next(_worldEdgeLengthPropGroups(), None) is not None or \
        next(_unsetResolutions(), None) is not None or next(_settings(), None) is not None
