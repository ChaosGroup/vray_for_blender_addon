# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
import weakref

from vray_blender.engine.renderer_prod import VRayRendererProd
from vray_blender.engine.renderer_preview import VRayRendererPreview
from vray_blender.engine.renderer_ipr_viewport import VRayRendererIprViewport
from vray_blender.engine.renderer_ipr_vfb import VRayRendererIprVfb
from vray_blender.engine.vfb_event_handler import VfbEventHandler
from vray_blender.engine.zmq_process import ZMQProcess
from vray_blender.lib import command_line
from vray_blender.lib.defs import UIRegionContext
from vray_blender.nodes.utils import tagRedrawPropertyEditor, tagRedrawViewport
from vray_blender.lib.engine_utils import VRAY_RENDER_ENGINE
from vray_blender import debug


class VRayRenderEngine(bpy.types.RenderEngine):
    bl_idname = VRAY_RENDER_ENGINE
    bl_label = "V-Ray"

    # Render engine supports being used for rendering previews of materials, lights and worlds
    bl_use_preview = True

    # Don't expose Cycles and Eevee shading nodes in the node editor
    # user interface, so own nodes can be used instead
    bl_use_shading_nodes_custom = True

    # Let blender show texture previews
    bl_use_texture_preview = False

    # Only has an effect while bl_use_postprocess is enabled, despite its description.
    # engine.syncImageSaveFlag() turns it on for scenes saved by Blender.
    bl_use_image_save = False

    # There can be only one of each type of renderer active at any one time.
    prodRenderer = None
    previewRenderer = None
    viewportRenderer = None
    iprRenderer = None
    
    ERR_MSG_ZMQ_SERVER_DOWN = "No connection to the V-Ray renderer. Rendering will resume in a few seconds."
    ERR_MSG_MULTIPLE_VIEWPORT_RENDERERS = "Cannot render with V-Ray to more than one viewport."
    ERR_MSG_PROD_RENDER_RUNNING = "Production rendering is already running. Cannot start viewport rendering."
    ERR_MSG_QUAD_VIEW = "Cannot render QuadView with V-Ray."


    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # During initialization, there is no information as to which type the renderer should be.
        # These members will be assigned when a VRay renderer is created ( during the
        # first invocation of the appropriate 'update' callback )

        # The viewport renderer is a special case because Blender may create more than one at the
        # same time, and may also create instances that are never used, i.e. their view_update/view_draw
        # methods are never called.

        # We only want to allow one instance of the viewport renderer active at any one time.
        # If _viewportRendererOwner is True, this is the only instance of VRayRenderer that has actually
        # created a viewport renderer, i.e. that it owns the VRayRenderer.viewportRenderer.
        self._viewportRendererOwner = False

        # A rendering engine will be marked as 'inactive' if a renderer cannot be created for it,
        # e.g. because another renderer of the same type is already running. Once marked, it won't be
        # used for rendering. Because each renderer is attached to a specific area, this will allow
        # us to know to never render in the area unless the render engine is recreated.
        self._inactiveViewport = False

        # Unsupported Cryptomatte id_types we've already warned about, to avoid duplicate
        # warnings when multiple Cryptomatte channel nodes share the same id_type.
        self._warnedCryptoIdTypes: set[str] = set()

        # When True, the viewport renderer is in a recovery state, e.g. after a ZMQ server restart.
        self.viewportRecoveryPending = False


    def __del__(self):
        # For the viewport, Blender creates (and destroys) multiple rendering engine instances. Some of them
        # are never used or at least their view_update/view_draw methods are not called. Because 'viewportRenderer' is
        # initialized in the view_update() callback, it may not be valid when __del__ is called.
        try:
            # Delete viewportRenderer only through the owning instance
            if hasattr(self, "_viewportRendererOwner") and self._viewportRendererOwner and \
                    (viewportRenderer := VRayRenderEngine.viewportRenderer):
                # Released before stopping, so that a failing stop cannot leave them claimed.
                VRayRenderEngine.viewportRenderer = None
                self._viewportRendererOwner = False
                VRayRendererIprViewport.viewportRenderEngineRef = None
                viewportRenderer.stop()
        except ReferenceError as ex:
            # Parts of the python object might have been destroyed before __del__-eting, so this exception
            # is kind of OK-ish. Don't report as error.
            debug.printInfo(f"Exception in VRayRenderEngine.__del__(): {ex}")
        except Exception as ex:
            # Python would only print "Exception ignored in __del__".
            debug.printExceptionInfo(ex, "VRayRenderEngine::__del__()")


    @staticmethod
    def resetAll():
        """ Reset all renderers. This method should be called when ZMQ server is restarted for
            whatever reason. In this case, the matching renderers on the server are no longer available
            so we need to recreate them in V4B as well.
        """
        # Both aborts block: previews and production renders run on Blender job threads that
        # hold raw pointers to their native exporters, which our caller (a ZmqServer restart) is
        # about to destroy.
        if (previewRenderer := VRayRenderEngine.previewRenderer) is not None:
            # Cleared first, so a preview job that has not entered render() yet skips it.
            VRayRenderEngine.previewRenderer = None
            previewRenderer.abort()

        if (prodRenderer := VRayRenderEngine.prodRenderer) is not None:
            prodRenderer.abort()
            # Cleared last - the bake modal in utils_bake reads it while the job unwinds.
            VRayRenderEngine.prodRenderer = None

        if (iprRenderer := VRayRenderEngine.iprRenderer) is not None:
            VRayRenderEngine.iprRenderer = None
            iprRenderer.stop(block=False)

        if (viewportRenderer := VRayRenderEngine.viewportRenderer) is not None:
            VRayRenderEngine.viewportRenderer = None
            viewportRenderer.stop(block=False)


    @staticmethod
    def startInteractiveRenderer(uiRegionContext: UIRegionContext):
        VRayRenderEngine.iprRenderer = VRayRendererIprVfb(uiRegionContext)
        VRayRenderEngine.iprRenderer.start()
        tagRedrawPropertyEditor()

    @staticmethod
    def stopInteractiveRenderer():
        if iprRenderer := VRayRenderEngine.iprRenderer:
            VRayRenderEngine.iprRenderer = None
            iprRenderer.stop()
            tagRedrawPropertyEditor()
            tagRedrawViewport()

    @staticmethod
    def startVantageLiveLink(uiRegionContext: UIRegionContext):
        from vray_blender.engine.renderer_vantage import VRayRendererVantageLiveLink
        VRayRenderEngine.iprRenderer = VRayRendererVantageLiveLink(uiRegionContext)
        VRayRenderEngine.iprRenderer.start()
        VRayRenderEngine.iprRenderer.exportScene()
        tagRedrawViewport()

    @staticmethod
    def stopVantageLiveLink():
        if iprRenderer := VRayRenderEngine.iprRenderer:
            VRayRenderEngine.iprRenderer = None
            iprRenderer.stop()
            # Repaint, or the Vantage logo drawn by drawCallbackVantage() stays on screen
            # until something else invalidates the viewport.
            tagRedrawViewport()

    @staticmethod
    def stopViewportRenderer():
        # Enabling "Solid" viewport mode triggers blender to stop the viewport rendering instance
        VfbEventHandler.stopViewportRender()

    # Final render callback
    # Called on a non-main thread.
    def update(self, blendData: bpy.types.BlendData, dg: bpy.types.Depsgraph):

        if bpy.app.background:
            # In headless mode, parse command line.
            self._parseHeadlessArguments()

        try:
            if self.is_preview:
                VRayRenderEngine.previewRenderer = VRayRendererPreview()
            elif not VRayRendererProd.isActive():
                VRayRenderEngine.stopInteractiveRenderer()
                VRayRenderEngine.stopViewportRenderer()

                # Remove the fake keyframe as it may interfere with the view layer enabled state
                VRayRendererProd.clearFakeViewLayerKeyframe(dg.view_layer_eval.name)

                VRayRenderEngine.prodRenderer = VRayRendererProd()
        except Exception as ex:
            debug.printExceptionInfo(ex, "VRayRenderEngine::update()")

        # All processing is done in the render() callback


    # Final render callback
    # This method is called for both final renders small preview for materials, world and lights.
    # Called on a non-main thread.
    def render(self, depsgraph: bpy.types.Depsgraph):
        try:
            if self.is_preview:
                # The slot may have been cleared by resetAll() between update() and render().
                if previewRenderer := VRayRenderEngine.previewRenderer:
                    try:
                        previewRenderer.render(self, depsgraph)
                    finally:
                        # Release the slot so it only ever holds an in-flight preview renderer.
                        VRayRenderEngine.previewRenderer = None
            elif VRayRenderEngine.prodRenderer:
                VRayRenderEngine.prodRenderer.render(self, depsgraph)
        except Exception as ex:
            debug.printExceptionInfo(ex, "VRayRenderEngine::render()")


    # Viewport render
    # This method gets called once at the start and whenever the scene or 3D viewport changes.
    def view_update(self, context: bpy.types.Context, depsgraph: bpy.types.Depsgraph):
        if self._inactiveViewport:
            return

        if not ZMQProcess.isRunning():
            self._showCannotRenderErrorMsg(bpy.context, connLost=True)
            return

        try:
            # Blender will try to create multiple viewport renderers if multiple views are switched
            # to Viewport mode. We however don't want to allow more than one viewport renderer to run simultaneously
            # because they are using same instance of VRay::Renderer. Always called on the main thread.
            # Create and use renderer for this class instance only if there is none yet.
            if not VRayRenderEngine.viewportRenderer:
                if (not VRayRendererProd.isActive()) and not VRayRenderEngine._isQuadView(context):
                    VRayRenderEngine.stopInteractiveRenderer()
                    VRayRenderEngine.viewportRenderer = VRayRendererIprViewport(context)
                    self._viewportRendererOwner = True
                    VRayRendererIprViewport.viewportRenderEngineRef = weakref.ref(self)
            elif not self._viewportRendererOwner:
                # Only mark as inactive if another viewport renderer is active. If the renderer was not
                # created because a PROD renderer was running, it is OK to try to initialize it again.
                self._inactiveViewport = True
            
            if self._viewportRendererOwner:
                VRayRenderEngine.viewportRenderer.view_update(self, context, depsgraph)
            else:
                self._showCannotRenderErrorMsg(context)
        except Exception as ex:
            debug.printExceptionInfo(ex, "VRayRenderEngine::view_update()")


    # # Viewport render
    # This method is called whenever Blender redraws the 3D viewport.
    # The presence of this method also determines whether the 'RENDERED' viewport 
    # mode will be available. Always called on the main thread.
    def view_draw(self, context, depsgraph):
        if self._inactiveViewport:
            return

        if not ZMQProcess.isRunning():
            self._showCannotRenderErrorMsg(bpy.context, connLost=True)
            return

        try:
            if self._viewportRendererOwner \
                    and VRayRenderEngine.viewportRenderer \
                    and not VRayRenderEngine._isQuadView(context):

                VRayRenderEngine.viewportRenderer.view_draw(self, context, depsgraph)
            else:
                self._showCannotRenderErrorMsg(context)

        except Exception as ex:
            debug.printExceptionInfo(ex, "VRayRenderEngine::view_draw()")

    def update_render_passes(self, scene: bpy.types.Scene, viewLayer: bpy.types.ViewLayer):
        if self.is_preview or self.iprRenderer:
            return
        # Blender 5.1's compositor node_declare can fire from after_liblink_id_process
        # mid-file-load, when the world's bNodeTree typeinfo hasn't been bound yet.
        # Touching world.node_tree then crashes inside rna_NodeTree_refine.
        from vray_blender import events
        if events.isBlendFileLoading():
            return

        if not scene.vray.Exporter.imageToBlender():
            return

        self.register_pass(scene, viewLayer, "Combined", 4, "RGBA", "COLOR")

        from vray_blender.nodes import utils as NodesUtils
        from vray_blender.engine.render_elements import (
            enumerateCryptomatteNodes, cryptomattePassName,
            enumerateObjectSelectNodes, objectSelectPassName,
            enumerateGenericChannelNodes, enumerateSpecialPasses,
            OBJECT_SELECT_SUBINDEX_MATTE, OBJECT_SELECT_SUBINDEX_FILTER, OBJECT_SELECT_SUBINDEX_ALPHA,
            GPENCIL_DEPTH_PASS_NAME, needsGreasePencilDepthPass,
        )

        # Keep above the Render Channels tree checks.
        if needsGreasePencilDepthPass(scene):
            self.register_pass(scene, viewLayer, GPENCIL_DEPTH_PASS_NAME, 1, "Z", "VALUE")

        world = scene.world
        if not world or not world.node_tree:
            return
        if not NodesUtils.getChannelsOutputNode(world.node_tree):
            return

        for _cryptoNode, instanceName, typePrefix, idType, numPasses in enumerateCryptomatteNodes(world):
            if idType not in ("0", "1") and idType not in self._warnedCryptoIdTypes:
                debug.report("WARNING",
                    f"Cryptomatte id_type '{idType}' is not fully supported in Blender's compositor. "
                    "Only 'Node name' (Object) and 'Node material name' (Material) modes work with "
                    "Blender's Cryptomatte picking. Falling back to CryptoObject.")
                self._warnedCryptoIdTypes.add(idType)
            for layerIdx in range(numPasses):
                self.register_pass(scene, viewLayer,
                                   cryptomattePassName(typePrefix, instanceName, layerIdx),
                                   4, "RGBA", "COLOR")

        for _, instanceName in enumerateObjectSelectNodes(world):
            self.register_pass(scene, viewLayer,
                               objectSelectPassName(instanceName, OBJECT_SELECT_SUBINDEX_MATTE),
                               4, "RGBA", "COLOR")
            self.register_pass(scene, viewLayer,
                               objectSelectPassName(instanceName, OBJECT_SELECT_SUBINDEX_FILTER),
                               4, "RGBA", "COLOR")
            self.register_pass(scene, viewLayer,
                               objectSelectPassName(instanceName, OBJECT_SELECT_SUBINDEX_ALPHA),
                               1, "A", "VALUE")

        # Every channel node the user wired: one Blender pass per (V-Ray plugin) instance,
        # named after the plugin's `name` attribute. Distinct names = independent passes.
        for _node, _channelType, instanceName, reType in enumerateGenericChannelNodes(world):
            if reType == "color":
                self.register_pass(scene, viewLayer, instanceName, 3, "RGB", "COLOR")
            elif reType == "vector":
                self.register_pass(scene, viewLayer, instanceName, 3, "XYZ", "VECTOR")
            else:
                self.register_pass(scene, viewLayer, instanceName, 1, "Z", "VALUE")

        # Effects Result (always) and Denoised (when wired). Both are color passes.
        # Same enumerator drives subscription in renderer_prod_base so the two can't drift.
        for passName, _channelType, _instanceName in enumerateSpecialPasses(world):
            self.register_pass(scene, viewLayer, passName, 3, "RGB", "COLOR")


    # We are in background mode, so override UI settings with supported arugments
    def _parseHeadlessArguments(self):

        assert bpy.app.background

        command_line.parseCommandLine()


    def _showCannotRenderErrorMsg(self, context: bpy.types.Context, connLost=False):
        prodRenderIsActive = VRayRendererProd.isActive()
        isQuadView = VRayRenderEngine._isQuadView(context)

        if connLost or (self._viewportRendererOwner and not VRayRenderEngine.viewportRenderer):
            errMsg = VRayRenderEngine.ERR_MSG_ZMQ_SERVER_DOWN
        elif isQuadView:
            errMsg = VRayRenderEngine.ERR_MSG_QUAD_VIEW
        elif prodRenderIsActive:
            errMsg = VRayRenderEngine.ERR_MSG_PROD_RENDER_RUNNING
        elif VRayRenderEngine.viewportRenderer is not None:
            errMsg = VRayRenderEngine.ERR_MSG_MULTIPLE_VIEWPORT_RENDERERS
        else:
            # No renderer exists, so no other viewport is holding one - it just has not been
            # created yet, e.g. the viewport entered RENDERED while V-Ray was still starting.
            # A view_update is pending, so leave the message it has already set in place.
            return

        self.update_stats("ERROR", errMsg)


    @staticmethod
    def _isQuadView(context: bpy.types.Context):
        return (r := context.region) and (r.alignment == 'QUAD_SPLIT')