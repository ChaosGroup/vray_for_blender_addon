# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later


import os
import bpy
from bpy import path as bpyPath

from vray_blender.bin import VRayBlenderLib as vray

from vray_blender import debug
from vray_blender.lib.defs import ExporterContext, ExporterBase, PluginDesc, AttrListValue
from vray_blender.lib import export_utils, lib_utils, plugin_utils, path_utils
from vray_blender.lib.common_settings import CommonSettings
from vray_blender.lib.camera_utils import ViewParams, getCameraSensorFit
from vray_blender.lib.names import Names



plugin_utils.loadPluginOnModule(globals(), __name__)

class SettingsOutputExporter(ExporterBase):
    def __init__(self, ctx: ExporterContext, activeCameraViewParams: ViewParams, prevViewParams: ViewParams):
        super().__init__(ctx)

        # Material previews use their own scene accessible through the
        # context for the material preview area (which happens to be the
        # active one when RenderEngine methods are called for the preview)
        self.scene: bpy.types.Scene = bpy.context.scene if ctx.preview else ctx.dg.scene
        self.settings: CommonSettings = ctx.commonSettings
        self.viewParams = activeCameraViewParams
        self.prevViewParams = prevViewParams
        self._pathExpander = None


    def export(self):
        if self.isAnimation and not self.fullExport:
            # Output sizes and animation settings must not change during animation,
            # but output paths are re-evaluated per frame to support camera markers,
            # current time etc. The film offset follows an animated camera shift.
            self._updateOutputPathsForFrame()
            self._updateFilmOffset(__class__._getFilmOffset(self.viewParams, self.viewport))
            return

        filmOffset = __class__._getFilmOffset(self.viewParams, self.viewport)

        if (not self.fullExport) and (self.prevViewParams is not None) \
                    and self.viewParams.renderSizes.isEqualTo(self.prevViewParams.renderSizes) \
                    and filmOffset == __class__._getFilmOffset(self.prevViewParams, self.viewport):
            # Nothing has changed
            return

        pluginDesc = PluginDesc(Names.singletonPlugin("SettingsOutput"), "SettingsOutput")
        pluginDesc.vrayPropGroup = self.scene.vray.SettingsOutput

        # Order is important
        self._fillRenderSizes(pluginDesc)
        self._fillAnimation(pluginDesc)

        self._fillOutputPaths(pluginDesc.vrayPropGroup, pluginDesc)

        if not self._isDrawCall():
            # NOTE: When loading preview image for World image alpha will be replaced with black color.
            # We don't want this, so simply use JPEG which doesn't have alpha channel
            if self.preview:
                pluginDesc.setAttribute('img_noAlpha', True)

        # V-Ray still writes the separate alpha file when img_noAlpha is set.
        if pluginDesc.vrayPropGroup.img_noAlpha:
            pluginDesc.setAttribute('img_separateAlpha', False)

        settingsSampler = self.scene.vray.SettingsImageSampler
        imgClearMode = 0
        if settingsSampler.render_mask_mode != '0' and (settingsSampler.render_mask_clear or self.isAnimation):
            # In cases the render mask is enabled, the SettingsOptions::img_clearMode requires changes too, in order for the
            # frame buffer to be properly cleared each frame in animation, or to be cleared immediately if the option was
            # toggled during interactive.
            imgClearMode = 5
        pluginDesc.setAttribute('img_clearMode', imgClearMode)
        result = export_utils.exportPlugin(self, pluginDesc)
        self._updateFilmOffset(filmOffset)

        # Setting render and region sizes is not always possible through the plugin system alone,
        # so call VRayRenderer::setRenderSizes() too.

        # NOTE: Failure to set correct render sizes may result in a hard-to-debug access violation due
        # to the fact that the image buffer allocated by Blender will not be the same size as what
        # VRayBlendeLib thinks it is when writing image data to it. See VRayRendererProd._renderStart()

        # We don't cache the values for VRayRenderer methods other than setting plugin attributes, so make sure
        # to only call this when the values change, otherwise the scene will be re-rendered

        vray.setRenderSizes(self.renderer, self.viewParams.renderSizes)

        return result


    def _updateFilmOffset(self, filmOffset):
        """ The plugin is not animatable, so film_offset_x/y are left out of its export and set here as
            animatable values, which keys an animated camera shift on every frame, the first one included. """
        offsetX, offsetY = filmOffset if filmOffset is not None else (0.0, 0.0)
        pluginName = Names.singletonPlugin("SettingsOutput")
        plugin_utils.updateValue(self.renderer, pluginName, "film_offset_x", float(offsetX))
        plugin_utils.updateValue(self.renderer, pluginName, "film_offset_y", float(offsetY))


    def _updateOutputPathsForFrame(self):
        """ During animation, re-evaluate output paths per frame so $camera tracks camera-marker switches. """
        pluginDesc = PluginDesc(Names.singletonPlugin("SettingsOutput"), "SettingsOutput")
        pluginDesc.vrayPropGroup = self.scene.vray.SettingsOutput
        self._fillOutputPaths(pluginDesc.vrayPropGroup, pluginDesc)

        pluginName = pluginDesc.name
        for attr in ('img_file', 'img_dir'):
            if (val := pluginDesc.getAttribute(attr)) is not None:
                plugin_utils.updateValue(self.renderer, pluginName, attr, val)


    def _fillRenderSizes(self, pluginDesc):
        # NOTE: It may seem odd that the render sizes are set both here and in ViewExporter. Unfortunately,
        # VRay AppSDK does not define a clear path for setting render sizes in all circumstances. Setting
        # them through both VRayRenderer interface and through the SettingsOutput plugin (here) is an
        # attempt to cover all cases.

        renderSizes = self.viewParams.renderSizes

        pluginDesc.setAttributes({
            "img_width"   : renderSizes.imgWidth,
            "img_height"  : renderSizes.imgHeight,
            "bmp_width"   : renderSizes.bmpWidth,
            "bmp_height"  : renderSizes.bmpHeight,

            "rgn_left"    : renderSizes.cropRgnLeft,
            "rgn_top"     : renderSizes.cropRgnTop,
            "rgn_width"   : renderSizes.cropRgnWidth,
            "rgn_height"  : renderSizes.cropRgnHeight,

            "r_left"    : renderSizes.rgnLeft,
            "r_top"     : renderSizes.rgnTop,
            "r_width"   : renderSizes.rgnWidth,
            "r_height"  : renderSizes.rgnHeight
        })


    def _getPathExpander(self):
        """ Return the PathExpander for the current render job, creating it on first call.

            If the pre-render overwrite check already built an expander (via _checkOutputInfo),
            that instance is reused so datetime and other static values are identical between
            the check and the export. The global session slot is cleared after consumption so
            a stale expander from a previous render can't bleed in when _checkOutputInfo is
            bypassed (e.g. programmatic renders).

            allowRelative is NOT baked in here; callers must pass it explicitly to
            expand() / expandFilename() so the same instance works for both file-existence
            checks (allowRelative=False) and export-only paths (allowRelative=self.exportOnly).
        """
        if self._pathExpander is None:
            stored = path_utils.getSessionExpander()
            path_utils.clearSessionExpander()
            self._pathExpander = stored if stored is not None else path_utils.PathExpander(self.ctx)
        return self._pathExpander

    def _fillOutputPaths(self, propGroup, pluginDesc):
        # In case of an error or early return, make sure the plugin has valid values
        pluginDesc.setAttribute('img_file', "")
        pluginDesc.setAttribute('img_dir', "")

        if self.interactive or self.preview or (not self.settings.autoSaveRender and not self.bake):
            return

        if self.settings.useBlenderOutput:
            # Blender saves the image after compositing
            return

        imgFile = ""
        imgDir = ""
        imgFmt = 0

        currentFrame = int(self.currentFrame)

        expander = self._getPathExpander()
        viewLayerName = self.dg.view_layer_eval.name

        if self.bake:
            bakeItem = self.scene.vray.BatchBake.active_item

            if not bakeItem.img_file:
                debug.report('WARNING', "Output file name is empty. No image will be saved.")
                return

            imgFmt = int(bakeItem.img_format)
            objName = lib_utils.cleanString(bakeItem.ob.name, stripSigns=False)

            imgFile = expander.expandFilename(bakeItem.img_file, imgFmt,
                                              frame=currentFrame, viewLayerName=viewLayerName,
                                              allowRelative=self.exportOnly)
            imgDir = expander.expand(bakeItem.img_dir, currentFrame, viewLayerName=viewLayerName,
                                     allowRelative=self.exportOnly)
            imgDir = imgDir.replace("$object", objName)
            imgFile = imgFile.replace("$object", objName)
            pluginDesc.setAttribute("img_file_needFrameNumber", False)
        else:
            if not propGroup.img_file:
                debug.report('WARNING', "Output file name is empty. No image will be saved.")
                return

            multipleLayers = len(self.scene.view_layers) > 1

            imgFmt = int(propGroup.img_format)
            imgFileBase = path_utils.withLayerSuffix(propGroup.img_file, viewLayerName if multipleLayers else None)
            imgFile = expander.expandFilename(imgFileBase, imgFmt,
                                              frame=currentFrame, viewLayerName=viewLayerName,
                                              allowRelative=self.exportOnly)
            imgDir = expander.expand(propGroup.img_dir, currentFrame, viewLayerName=viewLayerName,
                                     allowRelative=self.exportOnly)

            isAnimationFrame = self.isAnimation or self.settings.blenderDrivesAnimation
            if isAnimationFrame and not path_utils.hasFrameToken(imgFileBase):
                pluginDesc.setAttribute("img_file_needFrameNumber", True)

        if not imgDir:
            debug.report('WARNING', "Output folder is empty. No image will be saved.")
            return

        IMAGE_FORMAT_EXR = 5
        if imgFmt == IMAGE_FORMAT_EXR and not propGroup.relements_separateFiles:
            pluginDesc.setAttribute("img_rawFile", True)

        # Try to create the missing folders on the output path
        try:
            os.makedirs(bpyPath.abspath(imgDir), exist_ok=True)
        except Exception as exc:
            debug.report('WARNING', f"Failed to create output folder ['{imgDir}']: {exc}. No image will be saved.")
            return

        lastChar = imgDir[-1:]
        if lastChar not in ('/', '\\'):
            imgDir = f"{imgDir}/"

        pluginDesc.setAttribute("img_dir", imgDir)
        pluginDesc.setAttribute("img_file", imgFile)


    def _fillAnimation(self, pluginDesc):
        # The 'frames' parameter needs to be list of lists in animation mode.
        # A single-frame export only has the current frame, like V-Ray for 3ds Max. Exporting the scene
        # frame range here makes Vantage treat the Live Link scene as an animation and enable Sequence.
        frameStart = self.scene.frame_current
        frameEnd = frameStart
        framesList = __class__._getFramesList([frameStart])

        if self.settings and self.isAnimation:
            animation = self.settings.animation
            if animation.frames:
                framesList = __class__._getFramesList(animation.frames)
                frameStart = animation.frames[0]
                frameEnd   = animation.frames[-1]
            
        pluginDesc.setAttributes({
            'anim_start'       : frameStart,
            'anim_end'         : frameEnd,
            'frame_start'      : frameStart,
            'frames_per_second' : 1,
            'frames'           : framesList
        })


    def _isDrawCall(self):
        """ When exporting from a view_draw() callback, as opposed to view_update(),
            we are only concerned with exporting view parameters and cameras. Some export
            data ( e.g. common_settings ) is not available in this mode
        """
        return self.settings is None


    @staticmethod
    def _getFilmOffset(viewParams: ViewParams, viewport: bool):
        """ The camera shift as a film offset in pixels, or None if there is no camera. """
        if not viewParams.cameraObject:
            return None

        cameraParams = viewParams.cameraParams
        renderSizes = viewParams.renderSizes
        if viewport:
            pixelShift = renderSizes.rgnHeight if cameraParams.sensorFit == 'VERTICAL' else renderSizes.rgnWidth
        else:
            # Blender measures the shift against the full image, along the side the sensor fit picks
            # (the longer one for AUTO). A render region does not change it.
            fit = getCameraSensorFit(cameraParams.sensorFit, renderSizes.bmpWidth, renderSizes.bmpHeight)
            pixelShift = renderSizes.bmpHeight if fit == 'VERTICAL' else renderSizes.bmpWidth

        return (cameraParams.shiftx * pixelShift, cameraParams.shifty * pixelShift * -1)


    @staticmethod
    def _getFramesList(frames):
        """ Get a list of frame [start,end] pairs with step 1. """

        framesList = AttrListValue()
        
        def append(start, end):
            if start == end:
                framesList.append(start)
            else:
                framesList.append([start, end])

        sortedFrames = sorted(frames)
        if not sortedFrames:
            return None

        currStart = sortedFrames[0]
        currEnd = sortedFrames[0]

        for i in range(1, len(sortedFrames)):
            if sortedFrames[i] == currEnd + 1:
                currEnd = sortedFrames[i]
            else:
                append(currStart, currEnd)
                currStart = sortedFrames[i]
                currEnd = sortedFrames[i]
        
        append(currStart, currEnd)

        return framesList if not framesList.isEmpty() else None