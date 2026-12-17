# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

from vray_blender.lib import export_utils, plugin_utils
from vray_blender.lib.defs import ExporterContext, PluginDesc
from vray_blender.exporting.node_exporters.geometry_node_export import edgeLengthOf


plugin_utils.loadPluginOnModule(globals(), __name__)


def exportCustom(ctx: ExporterContext, pluginDesc: PluginDesc):
    # Without a property group the plugin is exported for a V-Ray Displacement node, and
    # exportVRayNodeDisplacement has already set the edge length.
    if propGroup := pluginDesc.vrayPropGroup:
        pluginDesc.setAttribute("edge_length", edgeLengthOf(propGroup))

    return export_utils.exportPluginCommon(ctx, pluginDesc)
