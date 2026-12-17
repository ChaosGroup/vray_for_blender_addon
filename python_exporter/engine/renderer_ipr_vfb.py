# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender import debug
from vray_blender.lib import blender_utils, path_utils
from vray_blender.lib.defs import RendererMode, ExporterType, UIRegionContext
from vray_blender.engine.renderer_ipr_base import VRayRendererIprBase, exportViewportView
from vray_blender.engine.vfb_event_handler import VfbEventHandler
from vray_blender.exporting.update_tracker import UpdateTracker

from vray_blender.bin import VRayBlenderLib as vray


#############################
## VRayRendererIprVfb
#############################

class VRayRendererIprVfb(VRayRendererIprBase):
    """ Interactive render engine implementation """

    # A static ref to the currently active renderer. We need it in order to be able to
    # determine if the viewport renderer is active from any context.
    _activeRenderer = None

    # The resolution from the scene render settings from the last export. Used to detect if the resolution has changed.
    _lastResolution = None

    # The camera the VFB IPR is locked to, chosen from the VFB camera-selection dropdown.
    # None means "Viewport" (follow the active 3D viewport). Read during export by view_export.
    _vfbSelectedCameraName = None

    # The item list last pushed to the VFB dropdown: the camera names followed by a trailing
    # "Viewport" entry. Used to map a picked index back to a camera name.
    _cameraSelectionItems = []

    # One-shot suppression flag for depsgraph_update_post-driven IPR re-export.
    # Set by VfbEventHandler when applying VFB-originated changes (e.g. render region)
    # that the renderer already knows about, to prevent a redundant round-trip export.
    skipNextDepsgraphExport = False

    def __init__(self, uiRegionContext: UIRegionContext):
        super().__init__(False, uiRegionContext, bpy.context)


    @staticmethod
    def warnForCEResolutionLimit():
        """ Report a warning if the scene resolution is limited by Community Edition """
        from vray_blender.lib.camera_utils import sceneResolutionLimitedByCE
        if sceneResolutionLimitedByCE(bpy.context.scene, printWarning = False):
            warningMsg = "The render result will be scaled down due to the"
            warningMsg += " scene resolution exceeding the Community Edition's limit."

            vray.logVfbMessage(debug.VfbMessageLevel.MessageWarning, warningMsg)
            debug.report('WARNING', warningMsg)

    @staticmethod
    @bpy.app.handlers.persistent
    def _exportOnIprUpdatePost(scene, depsgraph):
        """ Exporting of scene on every depsgrpah update """
        if VRayRendererIprVfb.skipNextDepsgraphExport:
            VRayRendererIprVfb.skipNextDepsgraphExport = False
            return

        from vray_blender.engine.render_engine import VRayRenderEngine

        if iprRenderer := VRayRenderEngine.iprRenderer:

            currResolution = (scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage)
            if VRayRendererIprVfb._lastResolution != currResolution:
                VRayRendererIprVfb.warnForCEResolutionLimit()
                VRayRendererIprVfb._lastResolution = currResolution

            iprRenderer.exportScene(depsgraph)

    @staticmethod
    def isActive():
        """ Return True if an interactive renderer is currently active """
        return VRayRendererIprVfb._activeRenderer is not None

    @staticmethod
    def getActiveRenderer():
        return VRayRendererIprVfb._activeRenderer

    @staticmethod
    def getSelectedCameraObject():
        """ Return the camera object the VFB IPR is locked to, or None to follow the viewport. """
        if name := VRayRendererIprVfb._vfbSelectedCameraName:
            return bpy.context.scene.objects.get(name)
        return None

    @staticmethod
    def pushCameraSelectionItems(force=False):
        """ Send the scene's camera names plus a trailing "Viewport" entry to the VFB
            camera-selection dropdown. Sends only when the list changed, unless 'force' is set.
            The server keeps the list and applies it once the main renderer exists.
        """
        cameras = sorted(o.name for o in bpy.context.scene.objects if o.type == 'CAMERA')
        items = cameras + ["Viewport"]

        if (not force) and (items == VRayRendererIprVfb._cameraSelectionItems):
            return

        VRayRendererIprVfb._cameraSelectionItems = items
        vray.setVfbCameraSelectionItems(items)

        # A removed or renamed camera can't stay locked; follow the viewport again.
        if VRayRendererIprVfb._vfbSelectedCameraName not in cameras:
            VRayRendererIprVfb._vfbSelectedCameraName = None

    @staticmethod
    def syncCameraSelectionItems(depsgraph: bpy.types.Depsgraph):
        """ Refresh the dropdown when 'depsgraph' may have changed the scene's cameras. Only a
            collection update (an object was added or removed) or a camera that is not in the
            list (a new name) needs the scene's objects walked again.
        """
        if not (depsgraph.id_type_updated('OBJECT') or depsgraph.id_type_updated('COLLECTION')):
            return

        known = VRayRendererIprVfb._cameraSelectionItems
        for update in depsgraph.updates:
            obj = update.id
            if isinstance(obj, bpy.types.Collection) or (isinstance(obj, bpy.types.Object) and obj.type == 'CAMERA' and obj.name not in known):
                VRayRendererIprVfb.pushCameraSelectionItems()
                return


    @staticmethod
    def reset():
        """ Flags the renderer to clear the scene, re-export it, and perform a fresh render. """
        if VRayRendererIprVfb.isActive():
            VRayRendererIprBase._resetRenderer = True

    def start(self):
        # Adding export event on every depsgraph update
        blender_utils.addEvent(bpy.app.handlers.depsgraph_update_post, VRayRendererIprVfb._exportOnIprUpdatePost)
        blender_utils.addEvent(bpy.app.handlers.frame_change_post, VRayRendererIprVfb._exportOnIprUpdatePost)

    def stop(self, block = True):
        if self.renderer is not None:
            try:
                self._endRenderJob(block)
            finally:
                self.renderer = None
                VRayRendererIprVfb._activeRenderer = None

                blender_utils.delEvent(bpy.app.handlers.depsgraph_update_post, VRayRendererIprVfb._exportOnIprUpdatePost)
                blender_utils.delEvent(bpy.app.handlers.frame_change_post, VRayRendererIprVfb._exportOnIprUpdatePost)

        # The next session starts following the viewport again.
        VRayRendererIprVfb._vfbSelectedCameraName = None


    def exportScene(self, depsgraph=None):
        context = bpy.context
        if depsgraph is None:
            depsgraph = bpy.context.evaluated_depsgraph_get()

        # For interactive renders, do a full export the first time only. Subsequent exports will be partial.
        isFullExport = not self.renderer

        if not self.renderer:
            self._initRenderer()
            if not self.renderer:
                raise Exception("Failed to create VRay renderer object.")
            vray.clearScene(self.renderer)

        isFullExport = self._clearSceneOnReset(isFullExport, self.renderer)

        if context.scene.vray.Exporter.debug_log_times:
            vray.startStatsCollection(self.renderer)

        if not (exporterCtx := self._createExporterContext(depsgraph, isFullExport)):
            return None

        if isFullExport:
            # Updates may have accumulated from a previous renderer session.
            UpdateTracker.clear()

        self._export(exporterCtx)


    def exportViewport(self):
        depsgraph = bpy.context.evaluated_depsgraph_get()

        if not (ctx := self._createExporterContext(dg = depsgraph, isFullExport = False)):
            return None

        region3d = ctx.uiRegionContext.region3d

        # If this condition is true, there is change in the viewport
        renderSizesOnly = region3d.view_matrix == self.persistedState.prevRegion3dViewMatrix
        self.viewParams = exportViewportView(ctx, self.viewParams, renderSizesOnly)

        vray.finishExport(self.renderer, interactive=True)
        self.persistedState.prevRegion3dViewMatrix = region3d.view_matrix.copy()


    def _initRenderer(self):
        self._createRenderer(ExporterType.IPR_VFB)

        if self.renderer == 0:
            # ZmqServer still starting
            return

        # The ZMQ connection is live at this point, so updateScenePath is guaranteed to be received.
        # _onLoadPost may have sent it before the connection was established, so resend it here.
        vray.updateScenePath(path_utils.getScenePath())

        def onStopped(isAborted):
            if isAborted:
                bpy.app.timers.register(lambda: debug.reportError("Connection to renderer lost. Restart interactive rendering."))
            VfbEventHandler.stopInteractiveRender()

        self.cbRenderStopped = lambda isAborted: onStopped(isAborted)
        vray.setRenderStoppedCallback(self.renderer, self.cbRenderStopped)

        # Set a static renderer ref that can be accessed from Blender operators
        VRayRendererIprVfb._activeRenderer = self.renderer

        # The connection is live now, so the dropdown items are sure to arrive. Do not reset
        # _vfbSelectedCameraName here: a session started from a dropdown pick sets it just before.
        VRayRendererIprVfb.pushCameraSelectionItems(force=True)


    def _createExporterContext(self, dg: bpy.types.Depsgraph, isFullExport: bool):
        ctx = self._getExporterContext(bpy.context, RendererMode.Interactive, dg, isFullExport)
        if ctx.uiRegionContext is None:
            # There is no active viewport to export from. Stop the VFB renderer as we can
            # no longer control the view from the UI.
            VfbEventHandler.stopInteractiveRender()
            return None

        return ctx