# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later


from vray_blender.lib.defs import ExporterContext
from vray_blender.lib import export_utils, path_utils, plugin_utils
from vray_blender import debug

plugin_utils.loadPluginOnModule(globals(), __name__)


def exportCustom(ctx: ExporterContext, pluginDesc):
    propGroup = pluginDesc.vrayPropGroup

    if propGroup.min_rate > propGroup.max_rate:
        debug.printInfo('Irradiance Map "Min. Rate" is more then "Max. Rate"!')

        pluginDesc.setAttribute('min_rate', propGroup.max_rate)
        pluginDesc.setAttribute('max_rate', propGroup.min_rate)

    if getattr(propGroup, 'auto_save'):
        # The directory is created here, so it needs the absolute path even when the scene is
        # exported with relative paths.
        autosaveFile = getattr(propGroup, "auto_save_file")
        path_utils.createDirectoryFromFilepath(path_utils.formatResourcePath(autosaveFile, allowRelative=False))

    return export_utils.exportPluginCommon(ctx, pluginDesc)
