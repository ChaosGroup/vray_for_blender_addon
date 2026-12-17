# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

# The near decay end of the lights now defaults to 2 m instead of 10 m. A property is stored only once assigned,
# so lights left on the old default would pick up the new one. Pin it back.

import bpy
from vray_blender.nodes.utils import getNodeByType
from vray_blender.utils.upgrade_scene import scopedForUpgrade

_LIGHT_TYPES = ('LightIES', 'LightMesh', 'LightLuminaire', 'LightOmni', 'LightRectangle', 'LightSphere', 'LightSpot')
_ATTR = 'decay_near_end'

# What the property defaulted to before version 69
_OLD_DEFAULT = 10.0


def _lightPropGroups():
    for light in scopedForUpgrade(bpy.data.lights):
        for pluginType in _LIGHT_TYPES:
            yield getattr(light.vray, pluginType)
            if node := getNodeByType(light.node_tree, f'VRayNode{pluginType}'):
                yield getattr(node, pluginType)


def _unsetPropGroups():
    for propGroup in _lightPropGroups():
        if not propGroup.is_property_set(_ATTR):
            yield propGroup


def run():
    for propGroup in _unsetPropGroups():
        setattr(propGroup, _ATTR, _OLD_DEFAULT)


def check():
    return next(_unsetPropGroups(), None) is not None
