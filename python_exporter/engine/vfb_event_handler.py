# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
import json
import threading
from collections import deque

from vray_blender.engine.zmq_process import ZMQProcess
from vray_blender.lib import sys_utils, image_utils
from vray_blender.lib.defs import UIRegionContext, ProdRenderMode
from vray_blender.nodes.utils import tagRedrawViewport
from vray_blender.lib.camera_utils import renderCamerasHaveSameType, sceneResolutionLimitedByCE
from vray_blender.lib.blender_utils import getViewLayerUseFCurve, setFloatFrame, getVRayPreferences, isViewportRenderMode

from vray_blender import debug

class _Event:
    Undefined               = 0
    RenderViewport          = 1     # Switch viewport to RENDERED mode
    RenderSolid             = 2     # Switch viewport to SOLID mode
    RenderProd              = 3     # Start production rendering
    RenderProdEnd           = 5     # End a production render
    RenderInteractive       = 6     # Start IPR(Interactive) Rendering
    RenderInteractiveStop   = 7     # Stop IPR(Interactive) Rendering
    ExportVrscene           = 8     # Export the current scene to a .vrscene files
    CloudSubmit             = 9     # Submit scene for V-Ray Cloud rendering
    UpgradeScene            = 11    # Run a scene version upgrade
    RenderVantageStart      = 12    # Start Vantage Live Link
    RenderVantageStop       = 13    # Stop Vantage Live Link
    LightMixTransferToScene = 14    # Transfer VFB Light Mix changes back to scene
    VFBMenu                 = 15    # VFB context menu action (select object/material, set focus)
    AddRenderElementToScene = 16    # Add render element (denoiser/light mix) to the world node tree
    ShowMessagesWindow      = 17    # Open the Blender system console (Windows only)
    ExportProxy             = 18    # Export selected scene geometry to .vrmesh
    VFBRenderRegionChanged  = 19    # Mirror VFB render region changes to scene.render.border_*
    RenderProdRequest       = 20    # VFB requested a prod render; route through vray.render so the overwrite check runs
    UndoPush                = 21    # Push an undo step for the scene changes made by a render job
    RenderVantageAnimation  = 22    # Render the animation in Vantage
    RenderConfirmResult     = 23    # The user answered the dialog shown before a prod render
    VFBCameraSelected       = 24    # A camera was picked from the dropdown of a VFB render button

DrawHandlers = []

class _EventInfo:
    """ Encapsulates the event type and any parameters to the event handler procedure """
    def __init__(self, eventType, *args, **kwargs):
        self.eventType = eventType
        self.args = args
        self.kwargs = kwargs

class _VfbEventHandler:
    """ Processor for VFB events received in arbitrary thread / context.
        The events will be processed in a valid Blender context in FIFO order.
    """

    def __init__(self):
        self._lock = threading.Lock()

        self._eventQueue: deque[_EventInfo] = deque()   # FIFO queue of events
        self._vfbLayersJson      = ""      # Last layer settings received from VFB
        self._vfbSettingsJson    = ""      # Last received VFB settings
        self._fps                = 10      # Timer activation rate
        self._redrawViewport     = False   # Flag to request viewport redraw on the next timer activation

        self._lightMixSupported  = False   # Flag to indicate if LightMix settings are supported (After a valid RenderChannelLightMix plugin is exported and rendered)
        self._lightMixSettings   = None    # Stores LightMix settings until a valid RenderChannelLightMix plugin is exported and rendered  

        # Latest VFB render region payload (x, y, width, height, enabled).
        # Stored separately from the event queue because addEvent() collapses
        # consecutive duplicates by event type and would discard intermediate drag updates.
        self._lastVfbRenderRegion = None

        # Last (x, y, width, height, enabled) payload sent to VFB by
        # syncVfbRenderRegionFromScene(). Used to deduplicate redundant sends and to
        # break the VFB -> scene.render.border_* -> depsgraph_update_pre -> VFB feedback loop.
        self._lastSentVfbRenderRegion = None

        # Prod renders waiting for the user to answer the confirmation dialog shown by the
        # V-Ray server. Maps the request id to the startProdRender() arguments.
        self._pendingRenderConfirmations: dict[int, tuple[str, UIRegionContext]] = {}
        self._nextRenderConfirmationId = 1


    def addEvent(self, eventType, *args, **kwargs):
        """ Add an event to the event queue. The event will be processed in a valid Blender context.
            This method is thread-safe.
        """
        with self._lock:
            # Only add the event if it is not a duplicate of the last one received.
            if (not self._eventQueue) or (self._eventQueue[-1].eventType != eventType):
                self._eventQueue.append(_EventInfo(eventType, *args,  **kwargs))


    def ensureRunning(self, reset=False):
        """ Activate event handling. This method is idempotent.
            @param reset - clear data associated with the current scene. Should be set to True upon scene reload.
        """
        if reset:
            self.reset()

        if not bpy.app.timers.is_registered(_VfbEventHandler._onTimer):
            bpy.app.timers.register(_VfbEventHandler._onTimer)

        DrawHandlers.append(bpy.types.SpaceView3D.draw_handler_add(self._exportInteractiveViewport, (), 'WINDOW', 'POST_PIXEL'))

    def reset(self):
        for handler in DrawHandlers:
            bpy.types.SpaceView3D.draw_handler_remove(handler, 'WINDOW')
        DrawHandlers.clear()

        with self._lock:
            self._eventQueue     = deque()
            self._vfbLayersJson  = ""
            self._vfbSettingsJson = ""
            self._redrawViewport = False
            self._lightMixSupported = False
            self._lightMixSettings = None
            self._lastVfbRenderRegion = None
            self._lastSentVfbRenderRegion = None
            self._pendingRenderConfirmations = {}


    def stop(self):
        if bpy.app.timers.is_registered(_VfbEventHandler._onTimer):
            bpy.app.timers.unregister(_VfbEventHandler._onTimer)

        for handler in DrawHandlers:
            bpy.types.SpaceView3D.draw_handler_remove(handler, 'WINDOW')
        DrawHandlers.clear()


    def stopViewportRender(self):
        """ Set the viewport to SOLID mode """
        self.addEvent(_Event.RenderSolid)

    def startViewportRender(self):
        """ Set the viewport to RENDERED mode """
        self.addEvent(_Event.RenderViewport)

    def startInteractiveRender(self, uiRegionContext = None):
        """ Start interactive rendering """
        self.addEvent(_Event.RenderInteractive, uiRegionContext)

    def startVantageLiveLink(self, uiRegionContext = None):
        """ Start interactive rendering """
        self.addEvent(_Event.RenderVantageStart, uiRegionContext)

    def stopInteractiveRender(self):
        """ Stop interactive rendering """
        self.addEvent(_Event.RenderInteractiveStop)

    def startProdRender(self, forceAnimationMode: str = 'AUTO', uiRegionContext: UIRegionContext = None):
        """ Start production rendering. """
        from vray_blender.engine.renderer_prod import VRayRendererProd

        if self._isEventInQueue(_Event.RenderProd) or VRayRendererProd.isActive():
            # This could happen if the user clicks several times in rapid succession on the
            # 'Start Prod Render' VFB button
            return

        # This status message should ideally be printed right before the rendering starts but here is the last
        # chance for it to be shown BEFORE the render job is complete. Once the job starts, no updates to the UI
        # will be made until it's finished.
        debug.report('INFO', 'Started render job. Blender UI will be unresponsive until the rendering is complete')

        self.stopViewportRender()
        self.stopInteractiveRender()
        self.addEvent(_Event.RenderProd, forceAnimationMode=forceAnimationMode, uiRegionContext=uiRegionContext)

    def requestRenderConfirmation(self, title: str, lines: list[str], showAlwaysAsk: bool, confirmButtonText: str,
                                  forceAnimationMode: str, uiRegionContext: UIRegionContext):
        """ Ask the user to confirm a production render in a dialog shown by the V-Ray server.
            If the user confirms, the render is started with the given startProdRender() arguments.

            @param title - the first, bold line of the message
            @param lines - the rest of the message, one paragraph per item
            @param showAlwaysAsk - show the 'Always ask me.' checkbox for the output_overwrite_warn preference
            @param confirmButtonText - label of the button that proceeds with the render
        """
        from vray_blender.bin import VRayBlenderLib as vray

        with self._lock:
            requestId = self._nextRenderConfirmationId
            self._nextRenderConfirmationId += 1
            self._pendingRenderConfirmations[requestId] = (forceAnimationMode, uiRegionContext)

        dialog = {
            'type': 'RenderConfirmDialog',
            'requestId': requestId,
            'title': title,
            'lines': lines,
            'showAlwaysAsk': showAlwaysAsk,
            'confirmButtonText': confirmButtonText
        }
        vray.showUserDialog(json.dumps(dialog))

    def onUserDialogResult(self, resultJson: str):
        """ Queue the user's answer to a dialog shown by the V-Ray server. Called from a non-main thread. """
        result = json.loads(resultJson)

        match result.get('type'):
            case 'RenderConfirmDialog':
                self.addEvent(_Event.RenderConfirmResult, result['requestId'], result['accepted'], result['alwaysAsk'])
            case _:
                debug.printError(f"Unknown user dialog result: {resultJson}")

    def requestProdRender(self, useViewportView=False):
        """ Request a production render from the VFB. Unlike startProdRender(), this routes the
            request through the vray.render operator so that the output-overwrite check (and its
            confirmation dialog) run, exactly as when rendering is started from the Blender UI.

            @param useViewportView - render the 3D view instead of the scene camera
        """
        from vray_blender.engine.renderer_prod import VRayRendererProd

        if self._isEventInQueue(_Event.RenderProdRequest) or self._isEventInQueue(_Event.RenderProd) \
                or VRayRendererProd.isActive():
            # This could happen if the user clicks several times in rapid succession on the
            # 'Start Prod Render' VFB button
            return
        self.addEvent(_Event.RenderProdRequest, useViewportView=useViewportView)

    def stopVantageLiveLink(self):
        self.addEvent(_Event.RenderVantageStop)

    def startVantageAnimation(self, uiRegionContext: UIRegionContext = None):
        """ Render the animation in Vantage as a production render job. """
        from vray_blender.engine.renderer_prod import VRayRendererProd

        if self._isEventInQueue(_Event.RenderVantageAnimation) or VRayRendererProd.isActive():
            return
        self.stopViewportRender()
        self.stopInteractiveRender()
        self.addEvent(_Event.RenderVantageAnimation, forceAnimationMode='ANIMATION', uiRegionContext=uiRegionContext)

    def exportVrscene(self, uiRegionContext: UIRegionContext):
        """ Export .vrscene """
        self.stopViewportRender()
        self.stopInteractiveRender()
        self.addEvent(_Event.ExportVrscene, uiRegionContext=uiRegionContext)

    def exportProxy(self):
        """ Export V-Ray Proxy (.vrmesh) """
        self.stopViewportRender()
        self.stopInteractiveRender()
        self.addEvent(_Event.ExportProxy, uiRegionContext=None)

    def pushUndoStep(self, message: str):
        """ Push an undo step once the running render job has ended. Callable from the job thread. """
        self.addEvent(_Event.UndoPush, message)

    def cloudSubmit(self, uiRegionContext: UIRegionContext):
        """ Submit scene to Chaos cloud """
        self.stopViewportRender()
        self.stopInteractiveRender()
        self.addEvent(_Event.CloudSubmit, uiRegionContext=uiRegionContext)

    def upgradeScene(self):
        """ Run a scene upgrade """
        self.addEvent(_Event.UpgradeScene)

    def onLightMixTransferToScene(self, changes):
        """ Queue light mix transfer to scene event """
        self.addEvent(_Event.LightMixTransferToScene, changes)

    def onVfbMenu(self, mode, targetName, objectName, distance):
        """ Queue VFB context menu action """
        self.addEvent(_Event.VFBMenu, mode, targetName, objectName, distance)

    def addRenderElementToScene(self, renderElementType: int):
        """ Handle VFB 'Add Render Element to Scene' button click """
        self.addEvent(_Event.AddRenderElementToScene, renderElementType)

    def showMessagesWindow(self):
        """ Open the Blender system console (Windows only) """
        self.addEvent(_Event.ShowMessagesWindow)

    def onVfbRenderRegionChanged(self, x, y, width, height, enabled):
        """ Mirror VFB render region change to scene.render.border_*.

            Defense in depth: the server already suppresses the echo of our
            own syncVfbRenderRegionFromScene() write, but if anything slips
            through we also compare against the rgn portion of the last
            payload we sent (ignoring imgWidth/imgHeight) so a redundant
            scene.render.border_* write here is avoided.
        """
        payload = (x, y, width, height, enabled)
        with self._lock:
            sent = self._lastSentVfbRenderRegion
            if sent is not None:
                sentX, sentY, sentW, sentH, _imgW, _imgH, sentEnabled = sent
                if payload == (sentX, sentY, sentW, sentH, sentEnabled):
                    return
            self._lastVfbRenderRegion = payload
        self.addEvent(_Event.VFBRenderRegionChanged)

    def onVfbCameraSelected(self, itemId: int, sourceButton: int):
        """ Queue a pick from the camera dropdown of a VFB render button """
        self.addEvent(_Event.VFBCameraSelected, itemId, sourceButton)

    def setLightMixSupported(self, supported: bool):
        """ Mark LightMix settings as supported """
        with self._lock:
            self._lightMixSupported = supported

    def updateVfbLayers(self, vfbLayersJson: str, settingsAreFromScene: bool = False):
        """ Update VFB layer settings
            @param vfbLayersJson - the VFB layers JSON for storing in _vfbLayersJson
            @param settingsAreFromScene - if True, the settings are from the scene and not from the server
        """
        with self._lock:
            # Do not directly change the vfb2_layers property of SettingsVFB here, because this will
            # trigger an unwanted export of the scene. The property will be added to the export by a
            # custom exporter function for SettingsVFB.

            if vfbLayersJson:
                # LightMix VFB layers require render mode (Production or VFB IPR in our case)
                # in which the RenderChannelLightMix plugin can be exported and rendered
                # in order to function properly. Before the first render, or during viewport rendering,
                # these requirements are not met. As a result, if the server sends VFB layers JSON at that time,
                # the LightMix settings within it cannot be considered valid. To preserve valid settings,
                # they are stored in _lightMixSettings only when the requirements above are met.
                # When the requirements are not met, _lightMixSettings is used to update the
                # LightMix settings in the VFB layers JSON to ensure they remain valid.
                vfbLayersJsonDict = json.loads(vfbLayersJson)

                def findLayerByClass(data, className):
                    return next((l for l in data.get("sub-layers", []) if l.get("class") == className), None)

                if (displayCorrection := findLayerByClass(vfbLayersJsonDict, "chaos.displayCorrection")) and \
                    (sourceFolder := findLayerByClass(displayCorrection, "chaos.ref.sourcefolder")):

                    if lightMix := findLayerByClass(sourceFolder, "chaos.ref.lightmix"):
                        # If the settings are from the scene, we can use them directly, they are valid.
                        if self._lightMixSupported or settingsAreFromScene:
                            self._lightMixSettings = lightMix
                        elif self._lightMixSettings:
                            lightMix["properties"] = self._lightMixSettings["properties"]

                # Somehow the VFB layers get unselected after a render is started,
                # when the value of SettingsVFB.vfb2_layers property has spaces after "," and ":".
                # Using separators=(",", ":") instead of the default separators=(", ", ": ") prevents this.
                vfbLayersJson = json.dumps(vfbLayersJsonDict, separators=(",", ":"))

            self._vfbLayersJson = vfbLayersJson
            self._redrawViewport = True


    def updateVfbSettings(self, vfbSettingsJson: str):
        """ Update VFB settings """
        with self._lock:
            self._vfbSettingsJson = vfbSettingsJson
            self._redrawViewport = True
        self._saveVfbSettings()


    def getVfbLayers(self):
        with self._lock:
            return self._vfbLayersJson

    def _isEventInQueue(self, eventType: int):
        with self._lock:
            return any(e for e in self._eventQueue if e.eventType == eventType)


    @staticmethod
    def _onTimer():
        # bpy.app.timers.register works with non-static methods but such methods
        # are not reported as registered and cannot be unregistered later (although
        # the timer works fine).
        self = VfbEventHandler
        try:
            image_utils.updateTexturePlaceholderNode()

            ev = None

            with self._lock:
                if self._eventQueue:
                    ev = self._eventQueue[0]

                if self._redrawViewport:
                    self._redrawViewport = False
                    tagRedrawViewport()

            if ev:
                self._handleQueuedEvent(ev)

        except Exception as ex:
            debug.printExceptionInfo(ex, "VfbEventHandler::onTimer()")

        return 1.0 / self._fps


    def _handleQueuedEvent(self, event: tuple):
        processed = True

        try:
            # Change the render mode

            match event.eventType:
                case _Event.RenderSolid:
                    self.changeViewportModeSync('SOLID')

                case _Event.RenderViewport:
                    self.changeViewportModeSync('RENDERED')

                case _Event.RenderProd:
                    self.setLightMixSupported(True)
                    processed = self.startProdRenderSync(ProdRenderMode.RENDER, *event.args, **event.kwargs)

                case _Event.RenderProdRequest:
                    # Route the VFB-initiated prod render through the operator so its output-overwrite
                    # check and confirmation dialog run, just like a render started from the Blender UI.
                    bpy.ops.vray.render('INVOKE_DEFAULT', **event.kwargs)

                case _Event.RenderConfirmResult:
                    self._handleRenderConfirmResult(*event.args)

                case _Event.ExportVrscene:
                    processed = self.startProdRenderSync(ProdRenderMode.EXPORT_VRSCENE, *event.args, **event.kwargs)

                case _Event.CloudSubmit:
                    processed = self.startProdRenderSync(ProdRenderMode.CLOUD_SUBMIT, *event.args, **event.kwargs)

                case _Event.ExportProxy:
                    processed = self.startProdRenderSync(ProdRenderMode.EXPORT_PROXY, *event.args, **event.kwargs)

                case _Event.RenderVantageAnimation:
                    processed = self.startProdRenderSync(ProdRenderMode.VANTAGE_ANIMATION, *event.args, **event.kwargs)

                case _Event.RenderInteractive:
                    self.setLightMixSupported(True)
                    self._startInteractiveRender(*event.args, **event.kwargs)

                case _Event.RenderInteractiveStop:
                    self._stopInteractiveRender()

                case _Event.UpgradeScene:
                    bpy.ops.vray.upgrade_scene('INVOKE_DEFAULT')

                case _Event.RenderVantageStart:
                    self._startVantageLiveLink(*event.args, **event.kwargs)

                case _Event.RenderVantageStop:
                    self._stopVantageLiveLink()

                case _Event.LightMixTransferToScene:
                    self._applyLightMixTransferToScene(*event.args)

                case _Event.VFBMenu:
                    self._handleVfbMenu(*event.args)

                case _Event.AddRenderElementToScene:
                    self._addRenderElementToScene(*event.args)

                case _Event.ShowMessagesWindow:
                    self._showMessagesWindow()

                case _Event.VFBRenderRegionChanged:
                    self._handleVfbRenderRegionChanged()

                case _Event.UndoPush:
                    processed = self._pushUndoStep(*event.args)

                case _Event.VFBCameraSelected:
                    self._handleVfbCameraSelected(*event.args)

        except Exception as ex:
            debug.printExceptionInfo(ex, "VfbEventHandler::_handleQueuedEvent()")
            # If the processing failed with an error, the event is still considered processed

        with self._lock:
            if processed:
                self._eventQueue.popleft()


    def _handleRenderConfirmResult(self, requestId: int, accepted: bool, alwaysAsk: bool):
        with self._lock:
            pendingRender = self._pendingRenderConfirmations.pop(requestId, None)

        if pendingRender is None:
            # The request was dropped, e.g. because a new scene was loaded in the meantime
            return

        if not alwaysAsk:
            getVRayPreferences().output_overwrite_warn = False

        if accepted:
            self.startProdRender(*pendingRender)


    def changeViewportModeSync(self, newMode: str):
        """ Synchronously change viewport mode between SOLID and RENDERED.

            @param newMode - the mode to set
            @param targetArea - the area for which the mode is changed. If None, then
                                the first found area of type View3D.
        """
        from vray_blender.engine.renderer_ipr_viewport import VRayRendererIprBase

        if not (uiRegionContext := VRayRendererIprBase.getActiveUIRegionContext()):
            # The command cannot be carried out because there are no 3d viewport views open in Blender.
            return

        space = uiRegionContext.view3d
        if space and space.shading.type != newMode:
            # The change to the shading type value will trigger a switch of the viewport
            # to the specified shading mode.
            space.shading.type = newMode


    def _saveVfbSettings(self):
        # Save VFB settings in human-readable format
        with open(sys_utils.getVfbSettingsPath(), "w") as vfbConf:
            uiSettings = json.loads(self._vfbSettingsJson)
            vfbConf.write(json.dumps(uiSettings, indent=4))


    def startProdRenderSync(self, renderMode: int, forceAnimationMode: str = 'AUTO', uiRegionContext = None, block = False):
        """ Invoke the production render operator

        Args:
            renderMode (int): one of the ProdRenderMode members
            forceAnimationMode (str, optional): override the scene's animation mode for
                                             this job. One of `'FRAME'` / `'ANIMATION'`, or
                                             `'AUTO'` to use the scene's `Exporter.animation_mode`.
            block (bool, optional): Run the render operator in blocking mode.

        Returns:
            _type_: _description_
        """
        from vray_blender.engine.renderer_prod import VRayRendererProd

        scene = bpy.context.scene

        if (renderMode == ProdRenderMode.RENDER) and sceneResolutionLimitedByCE(scene) :
            return True

        # Blender would not let the 'Render' operator run without a camera. Check here in order
        # to avoid the exception log that would be printed otherwise.
        if (renderMode != ProdRenderMode.EXPORT_PROXY) and (not scene.camera):
            action = "export" if renderMode == ProdRenderMode.EXPORT_VRSCENE else "render"
            debug.reportError(f'Cannot {action} a scene without a camera. Add a camera to the scene and try again.')
            return True

        if bpy.app.is_job_running('RENDER') or bpy.app.is_job_running('COMPOSITE'):
            # This is check is a temporary debug tool used in an attempt to catch
            # an intermittently occurring situation where the context does not permit changes
            # to the scene from the timer handler.
            debug.printWarning("VfbEventHandler::startProdRenderSync(): Another job is running.")
            return False

        if not ZMQProcess.isRunning():
            from vray_blender.engine.render_engine import VRayRenderEngine
            debug.reportError(VRayRenderEngine.ERR_MSG_ZMQ_SERVER_DOWN)
            return True

        # Cancel rendering if there are cameras markers with different types in the part of the timeline that is for rendering.
        if (renderMode == ProdRenderMode.RENDER) and (not renderCamerasHaveSameType(forceAnimationMode)):
            return True

        if renderMode == ProdRenderMode.EXPORT_VRSCENE:
            useAnimation = getVRayPreferences().animationSettingsVrsceneExport.exportAnimation
        elif forceAnimationMode == 'AUTO':
            useAnimation = scene.vray.Exporter.animation_mode == 'ANIMATION'
        else:
            useAnimation = (forceAnimationMode == 'ANIMATION')

        isRenderJob = (renderMode == ProdRenderMode.RENDER)

        if isRenderJob and useAnimation and (errMsg := scene.vray.Exporter.fileOutputFramesError()):
            debug.reportError(errMsg)
            return True

        # Blender saves the output after compositing
        blenderOutput = isRenderJob and scene.vray.Exporter.useBlenderOutput()
        # Blender renders the animation one frame per job, so that it composites every frame
        blenderDrivesAnimation = isRenderJob and useAnimation and scene.vray.Exporter.blenderDrivesAnimation()

        # Another scene may have been made active since the flag was last set
        from vray_blender.engine import syncImageSaveFlag
        syncImageSaveFlag(scene)

        # Lock the UI for the duration of the job. If the UI is not locked while a render job is running
        # in a timer callback, an access violation may occur in Blender.
        scene.render.use_lock_interface = True

        # Set render_display_type to None in order to hide the Blender render window and only render in the VFB.
        lastRenderDisplayType = bpy.context.preferences.view.render_display_type
        bpy.context.preferences.view.render_display_type = 'NONE'

        # If inside a 3D viewport, the 'use_viewport' parameter will make the renderer use the layers
        # and camera of the viewport.
        VRayRendererProd.renderMode = renderMode
        VRayRendererProd.forceAnimationMode = forceAnimationMode
        VRayRendererProd.fakeViewLayerKeyframe = None
        VRayRendererProd.uiRegionContext = uiRegionContext

        if useAnimation and not blenderDrivesAnimation:
            # Workaround: Ensure rendering initiates for every view layer, including those disabled at the current frame.
            # If view_layers["viewLayerName"].use is False on the intended first frame, rendering for that view layer does not start.
            # To prevent this, insert a keyframe setting view_layer.use=True just before the first keyframed frame for each view layer.
            # This guarantees all view layers are considered enabled when rendering starts.
            minVLayerUseKf = None

            for view_layer in scene.view_layers:
                if (vlFCurve := getViewLayerUseFCurve(view_layer.name)):
                    if (minKf := min((kp.co.x for kp in vlFCurve.keyframe_points), default=None)) is not None:
                        minVLayerUseKf = min(minVLayerUseKf, minKf) if minVLayerUseKf is not None else minKf

            if minVLayerUseKf is not None:
                # The fake keyframe is set to the frame before the first keyframed frame for each view layer.
                VRayRendererProd.fakeViewLayerKeyframe = minVLayerUseKf - 1
                
                for view_layer in scene.view_layers:
                    if vlFCurve := getViewLayerUseFCurve(view_layer.name):
                        vlFCurve.keyframe_points.insert(frame=VRayRendererProd.fakeViewLayerKeyframe, value=True)

                setFloatFrame(scene, VRayRendererProd.fakeViewLayerKeyframe)

        execMode = 'EXEC_DEFAULT' if block else 'INVOKE_DEFAULT'
        if blenderDrivesAnimation:
            bpy.ops.render.render(execMode, use_viewport=True, animation=True)
        elif blenderOutput:
            bpy.ops.render.render(execMode, use_viewport=True, write_still=True)
        else:
            bpy.ops.render.render(execMode, use_viewport=True)

        renderModeName = {
            ProdRenderMode.CLOUD_SUBMIT: "Submit to cloud",
            ProdRenderMode.EXPORT_VRSCENE: "Scene export",
            ProdRenderMode.RENDER: "Render",
            ProdRenderMode.EXPORT_PROXY: "Proxy export",
            ProdRenderMode.VANTAGE_ANIMATION: "Vantage animation render"
        }[renderMode]
        bpy.context.preferences.view.render_display_type = lastRenderDisplayType

        debug.report('INFO', f"{renderModeName} finished")

        return True


    def _startInteractiveRender(self, uiRegionContext: UIRegionContext):
        if sceneResolutionLimitedByCE(bpy.context.scene):
            return

        from vray_blender.engine.render_engine import VRayRenderEngine
        from vray_blender.engine.renderer_ipr_vfb import VRayRendererIprVfb

        if not uiRegionContext:
            uiRegionContext = VRayRendererIprVfb.getActiveUIRegionContext()

        if not uiRegionContext:
            debug.report('WARNING', "No active viewport to render")
            return
        
        VRayRenderEngine.startInteractiveRenderer(uiRegionContext)
        VRayRenderEngine.iprRenderer.exportScene()

    def _stopInteractiveRender(self):
        from vray_blender.engine.render_engine import VRayRenderEngine
        VRayRenderEngine.stopInteractiveRenderer()

    def _startVantageLiveLink(self, uiRegionContext: UIRegionContext):
        from vray_blender.engine.render_engine import VRayRenderEngine
        from vray_blender.engine.renderer_vantage import VRayRendererVantageLiveLink

        if not uiRegionContext:
            uiRegionContext = VRayRendererVantageLiveLink.getActiveUIRegionContext()

        if not uiRegionContext:
            debug.report('WARNING', "No active viewport to render")
            return
        
        VRayRenderEngine.startVantageLiveLink(uiRegionContext)

    def _stopVantageLiveLink(self):
        from vray_blender.engine.render_engine import VRayRenderEngine
        VRayRenderEngine.stopVantageLiveLink()

    def _applyLightMixTransferToScene(self, changes):
        """ Apply light mix changes from VFB back to the Blender scene """
        from vray_blender.engine.light_mix_transfer import applyLightMixChanges
        try:
            applyLightMixChanges(changes)
        except Exception as ex:
            debug.printExceptionInfo(ex, "VfbEventHandler::_applyLightMixTransferToScene()")

    def _handleVfbMenu(self, mode, targetName, objectName, distance):
        """ Handle VFB context menu action """
        from vray_blender.engine.vfb_menu import handleVfbMenuAction
        try:
            handleVfbMenuAction(mode, targetName, objectName, distance)
        except Exception as ex:
            debug.printExceptionInfo(ex, "VfbEventHandler::_handleVfbMenu()")

    def _handleVfbCameraSelected(self, itemId: int, sourceButton: int):
        """ Apply a pick from the camera dropdown of a VFB render button. The last item is
            "Viewport", the others are camera names.

            Render button: make the picked camera the scene camera and start a production render,
            or render the 3D view for "Viewport".
            Interactive button: lock the VFB IPR to the picked camera, or let it follow the
            viewport again for "Viewport". Starts the IPR if it isn't running.
        """
        from vray_blender.engine.render_engine import VRayRenderEngine
        from vray_blender.engine.renderer_ipr_vfb import VRayRendererIprVfb

        SOURCE_BUTTON_INTERACTIVE = 1   # VRay::VRayRenderer::VFBSourceButton::InteractiveRendering

        items = VRayRendererIprVfb._cameraSelectionItems
        if not (0 <= itemId < len(items)):
            # The list changed after the menu was shown.
            return

        cameraName = items[itemId] if itemId < len(items) - 1 else None

        if sourceButton != SOURCE_BUTTON_INTERACTIVE:
            if cameraName and (camera := bpy.context.scene.objects.get(cameraName)):
                bpy.context.scene.camera = camera
            self.requestProdRender(useViewportView=(cameraName is None))
            return

        VRayRendererIprVfb._vfbSelectedCameraName = cameraName

        if VRayRendererIprVfb.isActive():
            # Nothing changed in the scene, so this export only updates the view.
            VRayRenderEngine.iprRenderer.exportScene()
        else:
            try:
                self._startInteractiveRender(None)
            finally:
                if not VRayRendererIprVfb.isActive():
                    # Not started (e.g. no 3D viewport). Don't lock the next session to this camera.
                    VRayRendererIprVfb._vfbSelectedCameraName = None

    def _addRenderElementToScene(self, renderElementType: int):
        """ Add a render element to the world node tree from a VFB button click.
            renderElementType: 0 = LightMix, 1 = Denoiser
        """
        RENDER_ELEMENT_TYPE_LIGHTMIX = 0
        RENDER_ELEMENT_TYPE_DENOISER = 1

        NODE_NAMES = {
            RENDER_ELEMENT_TYPE_LIGHTMIX: 'VRayNodeRenderChannelLightMix',
            RENDER_ELEMENT_TYPE_DENOISER: 'VRayNodeRenderChannelDenoiser',
        }

        nodeName = NODE_NAMES.get(renderElementType)
        if nodeName is None:
            debug.printWarning(f"VfbEventHandler: Unsupported render element type {renderElementType}")
            return

        try:
            world = bpy.context.scene.world
            if not world:
                from vray_blender.nodes import tree_defaults
                tree_defaults.addWorldNodeTree(None)
                world = bpy.context.scene.world

            # Use the existing RenderChannelIndicator property to add the node.
            # Setting 'enabled = True' triggers _setRenderChannelEnabled which handles
            # all node tree creation (world tree, output node, channels container, render channel node).
            indicator = getattr(world.vray.VRayRenderChannels, nodeName, None)
            if indicator is None:
                debug.printWarning(f"VfbEventHandler: Render channel indicator not found for {nodeName}")
                return

            if not indicator.enabled:
                indicator.enabled = True


        except Exception as ex:
            debug.printExceptionInfo(ex, "VfbEventHandler::_addRenderElementToScene()")

    def _pushUndoStep(self, message: str):
        # The step has to hold everything the job changed, so wait for the job to end.
        if bpy.app.is_job_running('RENDER'):
            return False
        bpy.ops.ed.undo_push(message=message)
        return True

    def _showMessagesWindow(self):
        """ Open the Blender system console. Only available on Windows. """
        import sys
        if sys.platform == 'win32':
            try:
                bpy.ops.wm.console_toggle()
            except Exception as ex:
                debug.printExceptionInfo(ex, "VfbEventHandler::_showMessagesWindow()")

    def _handleVfbRenderRegionChanged(self):
        """ Apply the most recent VFB render region sizes to the Blender
            scene's camera-view render border (scene.render.border_*).
        """

        from vray_blender.engine.renderer_ipr_vfb import VRayRendererIprVfb
        from vray_blender.engine.renderer_ipr_viewport import VRayRendererIprViewport
        from vray_blender.engine.renderer_ipr_base import VRayRendererIprBase

        if VRayRendererIprViewport.isActive():
            return

        # In VFB IPR the render region is decoupled from the scene border while the bound view
        # is in free navigation (non-camera), so ignore region changes coming from the VFB.
        if VRayRendererIprVfb.isActive():
            uiCtx = VRayRendererIprBase.getActiveUIRegionContext()
            if uiCtx is not None and uiCtx.region3d.view_perspective != 'CAMERA' \
                    and not VRayRendererIprVfb.getSelectedCameraObject():
                return

        with self._lock:
            payload = self._lastVfbRenderRegion
            self._lastVfbRenderRegion = None

        if payload is None:
            return

        rs = bpy.context.scene.render
        # When 'Crop to Border' is enabled, the border represents a final output crop,
        # not a render region. Ignore the incoming VFB region change here.
        if rs.use_crop_to_border:
            return
       
        if VRayRendererIprVfb.isActive():
            VRayRendererIprVfb.skipNextDepsgraphExport = True

        x, y, width, height, enabled = payload

        resW = rs.resolution_x * rs.resolution_percentage / 100.0
        resH = rs.resolution_y * rs.resolution_percentage / 100.0


        if (not enabled) or width <= 0 or height <= 0 or resW <= 0 or resH <= 0:
            rs.use_border = False
        else:
            # VFB origin is top-left (y down); Blender border origin is bottom-left (y up).
            rs.border_min_x = max(0.0, min(1.0, x / resW))
            rs.border_max_x = max(0.0, min(1.0, (x + width) / resW))
            rs.border_min_y = max(0.0, min(1.0, (resH - (y + height)) / resH))
            rs.border_max_y = max(0.0, min(1.0, (resH - y) / resH))
            rs.use_border = True

        # Seed the deduplication cache so the depsgraph_update_pre-triggered syncVfbRenderRegionFromScene
        # from the property writes above recognizes this round-trip and skips
        # re-sending the same region back to VFB.
        with self._lock:
            self._lastSentVfbRenderRegion = self._computeVfbRenderRegionPayload(rs)


    @staticmethod
    def _computeVfbRenderRegionPayload(rs):
        """ Compute the (x, y, width, height, imgWidth, imgHeight, enabled)
            tuple that mirrors scene.render.border_* in VFB pixel space
            (origin top-left). The image size is the scene resolution
            (resolution_x/y * resolution_percentage); the server uses it to
            size the VFB canvas alongside the region.

            Returns the 'disabled' payload (0, 0, 0, 0, resW, resH, False)
            when the border is off or 'Crop to Border' is active, and
            (0, 0, 0, 0, 0, 0, False) when the resolution is invalid.
        """
        resW = int(rs.resolution_x * rs.resolution_percentage / 100)
        resH = int(rs.resolution_y * rs.resolution_percentage / 100)

        if resW <= 0 or resH <= 0:
            return (0, 0, 0, 0, 0, 0, False)

        if (not rs.use_border) or rs.use_crop_to_border:
            return (0, 0, 0, 0, resW, resH, False)

        # Flip Y: Blender border origin is bottom-left, VFB is top-left.
        x = round(rs.border_min_x * resW)
        y = round((1.0 - rs.border_max_y) * resH)
        w = round((rs.border_max_x - rs.border_min_x) * resW)
        h = round((rs.border_max_y - rs.border_min_y) * resH)
        return (x, y, w, h, resW, resH, True)


    def syncVfbRenderRegionFromScene(self):
        """ Push the scene's camera-view render region (scene.render.border_* +
            use_border + use_crop_to_border + resolution) to VFB via
            vray.setVfbRenderRegion(). Skipped while any render is running -
            during render the region is driven by the export pipeline.

            Deduplicates redundant sends and breaks the
            VFB -> scene.render.border_* -> depsgraph_update_pre -> VFB feedback loop via
            the _lastSentVfbRenderRegion cache.
        """
        from vray_blender.engine.renderer_ipr_vfb import VRayRendererIprVfb
        from vray_blender.engine.renderer_ipr_viewport import VRayRendererIprViewport
        from vray_blender.engine.renderer_prod import VRayRendererProd

        if VRayRendererProd.isActive() \
                or VRayRendererIprVfb.isActive() \
                or VRayRendererIprViewport.isActive() \
                or isViewportRenderMode():
            return

        scene = getattr(bpy.context, 'scene', None)
        if scene is None:
            return

        payload = self._computeVfbRenderRegionPayload(scene.render)

        with self._lock:
            if payload == self._lastSentVfbRenderRegion:
                return
            self._lastSentVfbRenderRegion = payload

        from vray_blender.bin import VRayBlenderLib as vray
        vray.setVfbRenderRegion(*payload)


    def _exportInteractiveViewport(self):
        """ Exporting of scene on every Viewport change """
        from vray_blender.engine.render_engine import VRayRenderEngine
        if iprRenderer := VRayRenderEngine.iprRenderer:
            iprRenderer.exportViewport()


# Export 'singleton' instance
VfbEventHandler = _VfbEventHandler()
