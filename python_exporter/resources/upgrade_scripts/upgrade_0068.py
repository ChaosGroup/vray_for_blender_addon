# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

# The 'Resize textures' GPU Texture Mode is gone. Blender stores an enum by position, so 'Compressed' moved down
# by one. Scenes that used 'Resize textures' get 'Full size textures', as V-Ray for 3ds Max does.

import bpy
from vray_blender.utils.upgrade_scene import scopedForUpgrade


# Stored value before version 68 -> stored value now
_REMAP = {
    1: 0,   # Resize textures -> Full size textures
    2: 1,   # Compressed
}


def _settingsToUpgrade():
    for scene in scopedForUpgrade(bpy.data.scenes):
        settings = scene.vray.SettingsRTEngine
        if settings.get('opencl_resizeTextures') in _REMAP:
            yield settings


def run():
    for settings in _settingsToUpgrade():
        settings['opencl_resizeTextures'] = _REMAP[settings['opencl_resizeTextures']]


def check():
    return next(_settingsToUpgrade(), None) is not None
