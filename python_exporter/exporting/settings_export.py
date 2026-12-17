# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

from vray_blender.lib import export_utils
from vray_blender.lib.names import Names
from vray_blender.lib.defs import ExporterContext, ExporterBase, PluginDesc
from vray_blender.plugins import PLUGINS
from vray_blender.plugins.geometry.GeomMeshFile import getVRayProxyPluginName
from vray_blender.exporting.tools import IGNORED_PLUGINS, isObjectVrayProxy
from vray_blender.vray_tools.vray_proxy import proxyPreviewFollowsTimeline
from vray_blender.bin import VRayBlenderLib as vray


class SettingsExporter(ExporterBase):
    """ Export all settings plugins
    """
    def __init__(self, ctx: ExporterContext):
        super().__init__(ctx)


    def export(self):
        # * Some plugins require that SettingsOutput to be exported first, so its export is done
        #   earlier in the export sequence.
        # * SettingsCurrentFrame should only be exported for interactive renders, so its export
        #   is triggered manually.
        skipSettings = {'SettingsOutput', 'SettingsCurrentFrame'}
        if self.preview:
            # We have one SettingsVFB instance in the scene, it's skipped here
            # for previews, otherwise they will be affected by the VFB layers.
            skipSettings.add('SettingsVFB')

        if self.fullExport:
            toExport = [pl for pl in PLUGINS['SETTINGS'] if pl not in IGNORED_PLUGINS.union(skipSettings)]
        else:
            # Most plugins only need to be exported once. The following list has the ones
            # that can change during interactive rendering.
            toExport = {'SettingsLightLinker'}

        for pluginType in toExport:
            self.exportPlugin(pluginType)


    def exportPlugin(self, pluginType: str):
        scene = self.dg.scene
        vrayScene = scene.vray

        if pluginType.startswith('Filter') and vrayScene.SettingsImageSampler.filter_type != pluginType:
            return

        propGroup = getattr(vrayScene, pluginType)
        if not propGroup:
            return

        # Set plugin name the camelCase version of plugin type
        pluginName = Names.singletonPlugin(pluginType)

        plDesc = PluginDesc(pluginName, pluginType)
        plDesc.vrayPropGroup = propGroup
        export_utils.exportPlugin(self, plDesc)


def exportCurrentFrame(exporterCtx: ExporterContext):
    """ Set the current animation frame to all plugins that might require it. For renderers that
        do not get the frame time: the interactive ones and the Vantage animation.
    """
    settingsExporter = SettingsExporter(exporterCtx)
    settingsExporter.exportPlugin("SettingsCurrentFrame")

    for proxy in [o for o in exporterCtx.sceneObjects if isObjectVrayProxy(o)]:
        geomMeshFile = proxy.data.vray.GeomMeshFile

        # The update below makes V-Ray rebuild the geometry, so skip the proxies that look the same on every
        # frame. 'Start/Length' loads a file per frame. A frame count of -1 means it is not known yet.
        if (geomMeshFile.anim_override != '1') and not (proxyPreviewFollowsTimeline(geomMeshFile) and (geomMeshFile.preview_num_frames != 1)):
            continue

        pluginName = getVRayProxyPluginName(proxy)

        # Make a void change to a property of the plugin in order to force a re-export.
        # Without this, the proxy won't update its internal state to match the animation frame
        # set through SettingsCurrentCamera.
        flipValue = 0 if geomMeshFile.anim_start != 0 else 1
        vray.pluginUpdateFloat(exporterCtx.renderer, pluginName, 'anim_start', flipValue)
        vray.pluginUpdateFloat(exporterCtx.renderer, pluginName, 'anim_start', geomMeshFile.anim_start)
