# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

# V-Ray Curvature radius now defaults to 0.05 instead of 1.0. The property group stores a property only
# once it is assigned, so a node left on the old default would silently render with the new one. Pin
# the old default back.

from vray_blender.utils.upgrade_scene import scopedForUpgrade, vrayNodeTrees

_NODE_TYPE = 'VRayNodeTexCurvature'

# What the radius defaulted to before version 63
_OLD_RADIUS = 1.0


def _unsetRadii():
    for ntree in vrayNodeTrees(scopedForUpgrade):
        for node in ntree.nodes:
            if node.bl_idname == _NODE_TYPE and not node.TexCurvature.is_property_set('scale'):
                yield node.TexCurvature


def run():
    for propGroup in _unsetRadii():
        propGroup.scale = _OLD_RADIUS


def check():
    return next(_unsetRadii(), None) is not None
