# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender.lib import export_utils, plugin_utils
from vray_blender.lib.defs import ExporterContext


plugin_utils.loadPluginOnModule(globals(), __name__)


def exportCustom(ctx: ExporterContext, pluginDesc):
    propGroup = pluginDesc.vrayPropGroup
    # 'edgeLength' is in pixels when view dependent and in scene units otherwise, which need
    # very different values, so each one has its own property.
    if not propGroup.viewDependent:
        pluginDesc.setAttribute("edgeLength", propGroup.edgeLengthWorld)

    return export_utils.exportPluginCommon(ctx, pluginDesc)


def widgetDrawMinHairWidth(context: bpy.types.Context, layout, propGroup, widgetAttr):
    layout.prop(context.scene.vray.SettingsHair, "min_hair_width")