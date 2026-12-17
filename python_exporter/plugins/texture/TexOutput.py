# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender.lib import plugin_utils
from vray_blender.lib.engine_utils import isGPUEngine

plugin_utils.loadPluginOnModule(globals(), __name__)


def isCpuEngine(propGroup, node):
    return not isGPUEngine(bpy.context.scene)
