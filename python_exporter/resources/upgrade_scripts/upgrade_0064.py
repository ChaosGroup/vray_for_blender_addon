# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

# VBLD-2914: the Empty of a Gaussian splat is kept out of sight. The splat is shown by its viewport
# preview and selected by clicking it. An Empty cannot be hidden on its own, so it is drawn as
# plain axes of the smallest size.

import bpy
from vray_blender.utils.upgrade_scene import scopedForUpgrade


def _hiddenSize():
    return bpy.types.Object.bl_rna.properties['empty_display_size'].hard_min


def _splatObjects():
    for obj in scopedForUpgrade(bpy.data.objects):
        if obj.type == 'EMPTY' and obj.vray.isVRayGaussian:
            yield obj


def run():
    for obj in _splatObjects():
        obj.empty_display_type = 'PLAIN_AXES'
        obj.empty_display_size = _hiddenSize()


def check():
    return any(True for _ in _splatObjects())
