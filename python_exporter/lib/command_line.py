# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later


import bpy
import argparse
import re
import sys
from bpy import path as bpyPath
from pathlib import PurePath

from vray_blender import debug
from vray_blender.external.pathvalidate import is_valid_filename
from vray_blender.lib.plugin_utils import getPluginModule, getPluginAttr

_FILENAME_TOKENS_RE = re.compile(r"<[^>]+>|\$frame")


def _parseImageFormat(vrayScene, imgFormat: str):
    if not imgFormat.isupper():
        debug.printWarning("Image format (-F) must be specified in upper case on the command line. " \
                            "Support for non-upper case in V-Ray for Blender might be removed in the future.")
    imgFormat = imgFormat.upper()

    settingsOutput = vrayScene.SettingsOutput

    # Get a {'PNG': '0', 'JPEG': '1' ...} dictionary.
    # Note that the list of supported formats is different between V-Ray and Cycles
    # so Blender might print some error messages
    attrDesc = getPluginAttr(getPluginModule('SettingsOutput'), 'img_format')
    supportedFormats = {name.upper(): id for id, name, _ in attrDesc['items']}

    # Short aliases matching the file extensions
    for alias, name in (('EXR', 'OPENEXR'), ('VRST', 'VRAYIMAGE')):
        supportedFormats[alias] = supportedFormats[name]

    if imgFormat not in supportedFormats:
        debug.printError(f"Unsupported output format (-F): {imgFormat}. "
                         f"Supported formats: {', '.join(supportedFormats)}")
        sys.exit(-1)
    
    _printParameter('Output format', imgFormat)
    settingsOutput.img_format = supportedFormats[imgFormat]


def _exitWithError(message: str):
    debug.printError(message)
    sys.exit(-1)


def _parseOutput(vrayScene, outputPath: str):
    if outputPath == '':
        _exitWithError("Output path (-o) not set")

    outPath = PurePath(bpyPath.abspath(outputPath))

    # PurePath drops the trailing separator, so a folder would be mistaken for a file name
    if outputPath.endswith(('/', '\\')) or outPath.name in ('', '.', '..'):
        _exitWithError(f"Invalid output path (-o): '{outputPath}' does not contain a file name")

    # V-Ray tokens such as <frame04> and $frame are expanded at render time
    if not is_valid_filename(_FILENAME_TOKENS_RE.sub("0000", outPath.name)):
        _exitWithError(f"Invalid output path (-o): '{outPath.name}' is not a valid file name")

    vrayScene.SettingsOutput.img_file = outPath.name
    vrayScene.SettingsOutput.img_dir  =  str(outPath.parent)
    vrayScene.Exporter.auto_save_render = True    # Tell V-Ray to save the rendered image

    _printParameter('Output directory', vrayScene.SettingsOutput.img_dir)
        

def _printParameter(setting: str, value):
    debug.printAlways(f"{setting + ':':<20} {value}")


_SAVE_WITH_ARG = '--vray-save-with'
_SAVE_WITH_VALUES = {'blender': 'BLENDER', 'vray': 'VRAY'}


def applyLoadTimeArguments():
    """ Apply the command-line arguments that must be in effect before Blender starts rendering.
        Called when a file is loaded, before Blender processes its render arguments.
    """
    if not bpy.app.background or (_SAVE_WITH_ARG not in sys.argv):
        return

    argPos = sys.argv.index(_SAVE_WITH_ARG)
    value = sys.argv[argPos + 1].lower() if (argPos + 1) < len(sys.argv) else ""

    if (outputSaver := _SAVE_WITH_VALUES.get(value)) is None:
        debug.printError(f"Invalid value '{value}' for {_SAVE_WITH_ARG}. Expected one of: {', '.join(_SAVE_WITH_VALUES)}")
        return

    # All scenes, so that a scene selected with -S after the load gets it too
    for scene in bpy.data.scenes:
        vrayExporter = scene.vray.Exporter
        vrayExporter.output_saver = outputSaver
        if outputSaver == 'BLENDER':
            vrayExporter.auto_save_render = True

    _printParameter('Output saved by', value)


def parseCommandLine():
    vrayScene = bpy.context.scene.vray
    vrayExporter = vrayScene.Exporter

    if vrayExporter.output_saver == 'BLENDER':
        # Blender applies the output and frame arguments itself
        _printParameter('Output saved by', 'Blender')
        return

    parser = argparse.ArgumentParser(description="V-Ray for Blender CLI")

    # Merge Blender and V-Ray's list into one
    if '--' in sys.argv:
        sys.argv.remove('--')
    argslist = sys.argv
                               
    parser.add_argument("-o", "--render-output", dest="output", type=str)
    parser.add_argument("-F", "--render-format", dest="img_format", type=str)
    parser.add_argument("-a", "--render-anim", dest="render_anim", action="store_true")
    parser.add_argument("-f", "--render-frame", dest="render_frame", type=str)
    parser.add_argument("-s", "--frame-start", dest="frame_start", type=str)
    parser.add_argument("-e", "--frame-end", dest="frame_end", type=str)

    args, _ = parser.parse_known_args(argslist)

    if args.output is not None:
        _parseOutput(vrayScene, args.output)

    if args.img_format:
        _parseImageFormat(vrayScene, args.img_format)
    
    if args.render_frame:
        vrayExporter.frames_list = args.render_frame
        vrayExporter.use_frame_range = False
    elif any(item in ('-s', '-e') for item in sys.argv):
        vrayExporter.use_frame_range = True

    if args.render_anim:
        vrayExporter.animation_mode = 'ANIMATION'
    elif args.render_frame:
        # Override the animation mode set in the scene
        vrayExporter.animation_mode = 'FRAME'
    
    _printParameter('Animation mode', vrayExporter.animation_mode)