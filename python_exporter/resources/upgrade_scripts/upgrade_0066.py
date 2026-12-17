# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

# VBLD-3050: the 'Always ask' overwrite warning setting is an add-on preference. A scene that has the
# warning turned off turns the preference off, and the scene's stored value is removed.

import bpy
from vray_blender.lib.blender_utils import getVRayPreferences
from vray_blender.utils.upgrade_scene import isImportScopeActive, scopedForUpgrade

_ATTR = 'output_overwrite_warn'


def _scenesWithSetting():
    for scene in scopedForUpgrade(bpy.data.scenes):
        if _ATTR in scene.vray.SettingsOutput:
            yield scene


def run():
    for scene in _scenesWithSetting():
        settingsOutput = scene.vray.SettingsOutput
        # Appended data does not change the user's preferences
        if not settingsOutput[_ATTR] and not isImportScopeActive():
            getVRayPreferences().output_overwrite_warn = False
        del settingsOutput[_ATTR]


def check():
    return next(_scenesWithSetting(), None) is not None
