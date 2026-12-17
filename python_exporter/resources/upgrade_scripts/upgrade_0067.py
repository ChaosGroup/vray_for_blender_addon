# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

# The Include / Exclude list of a light applied to illumination, shadows or both ('illumination_shadow').
# Each item now has its own Illumination and Shadows toggles. Turn off the one the list did not apply to.

import bpy
from vray_blender.utils.upgrade_scene import scopedForUpgrade


# The item flag to turn off, by the value of the removed 'illumination_shadow'. Both (2) was the default.
_FLAG_OFF = {
    0: 'shadows',       # Illumination
    1: 'illumination',  # Shadow Casting
}


def _lightsToUpgrade():
    for light in scopedForUpgrade(bpy.data.lights):
        if light.vray.get('illumination_shadow') in _FLAG_OFF:
            yield light.vray


def run():
    for vrayLight in _lightsToUpgrade():
        flagOff = _FLAG_OFF[vrayLight['illumination_shadow']]
        for item in vrayLight.objectList.selectedItems:
            setattr(item, flagOff, False)
        del vrayLight['illumination_shadow']


def check():
    return next(_lightsToUpgrade(), None) is not None
