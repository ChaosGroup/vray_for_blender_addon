# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
import time

from vray_blender.engine.zmq_process import ZMQ

from vray_blender.bin import VRayBlenderLib as vray

# Upper bound for the wait in waitForRenderStop(). Only ever reached if the server hangs with
# the connection still open - a broken connection ends the render job immediately.
RENDER_STOP_TIMEOUT = 5.0


NODE_TRACKERS = (
    'MTL',     
    'LIGHT',   
    'WORLD',   
    'CHANNELS',
    'OBJ'
)

OBJ_TRACKERS = (
    'OBJ',
    'OBJ_MTL',      # For material options (e.g. MtlRenderStats) attached to objects
    'LIGHT',
    'CAMERA',
    'INSTANCER',
    'MODIFIER',
    'GIZMO'
)



def shutdown():
    ZMQ.stop()


def _engineExit():
    vray.exit()


def ensureRunning():
    from vray_blender.utils.cosmos_handler import registerAssetImportTimerFunction
    from vray_blender.plugins.BRDF.BRDFScanned import registerScannedImportTimerFunction
    from vray_blender.engine.vfb_event_handler import VfbEventHandler

    ZMQ.ensureRunning()
    # The server may have been started without the engine callbacks (by the Chaos Scatter
    # addon); attaching is idempotent per server run.
    ZMQ.attachEngineCallbacks()
    VfbEventHandler.ensureRunning(reset=True)

    # The Asset Import and Set Viewport Mode timers have to be registered
    # again every time a new scene is loaded
    registerAssetImportTimerFunction()
    registerScannedImportTimerFunction()


def _getRegClasses():
    from vray_blender.engine.render_engine import VRayRenderEngine

    return (
        VRayRenderEngine,
    )

def resetActiveIprRendering():
    from vray_blender.engine.renderer_ipr_viewport import VRayRendererIprViewport
    from vray_blender.engine.renderer_ipr_vfb import VRayRendererIprVfb

    for iprRenderer in (VRayRendererIprViewport, VRayRendererIprVfb):
        iprRenderer.reset()

def waitForRenderStop(renderer) -> bool:
    """ Wait for the render job of the main renderer to stop. Returns False on timeout. """
    deadline = time.perf_counter() + RENDER_STOP_TIMEOUT
    while vray.renderJobIsRunning(renderer):
        if time.perf_counter() > deadline:
            # The Stopped event may still come, so the next session must get a new renderer.
            vray.discardMainRenderer(renderer)
            return False
        time.sleep(0.01)
    return True

def restartViewportIprRendering():
    from vray_blender.engine.renderer_ipr_viewport import VRayRendererIprViewport

    VRayRendererIprViewport.requestRestart()


def forceCompositorRefresh():
    """ Flip a built-in Blender pass to make Blender re-call update_render_passes() on the
        active engine. Used when our channel set changes outside of Blender's depsgraph
        notification flow (e.g. user adds/removes a channel node, denoiser engine flips).
        Single toggle (no reset) - toggling back doubles the cost of every channel checkbox click.
    """
    viewLayer = getattr(bpy.context, "view_layer", None)
    if viewLayer is None:
        return
    viewLayer.use_pass_normal = not viewLayer.use_pass_normal

def syncImageSaveFlag(scene: bpy.types.Scene):
    """ Let Blender write the render output only when the scene asks for it. Otherwise a Blender-driven
        animation, which also runs when the compositor writes files of its own, would save Blender's image
        next to V-Ray's.

        Blender reads bl_use_image_save only when the engine class is registered, so the
        class is registered again whenever the value has to change. Unregistering stops the
        renders that use the engine, e.g. a rendered viewport.
    """
    from vray_blender.engine.render_engine import VRayRenderEngine
    from vray_blender.engine.renderer_prod import VRayRendererProd

    if VRayRendererProd.isActive():
        return

    useImageSave = scene.vray.Exporter.useBlenderOutput()
    if VRayRenderEngine.bl_use_image_save == useImageSave:
        return

    bpy.utils.unregister_class(VRayRenderEngine)
    VRayRenderEngine.bl_use_image_save = useImageSave
    bpy.utils.register_class(VRayRenderEngine)


def register():
    import atexit
    atexit.unregister(_engineExit)
    atexit.register(_engineExit)

    for regClass in _getRegClasses():
        bpy.utils.register_class(regClass)


def unregister():
    for regClass in reversed(_getRegClasses()):
        bpy.utils.unregister_class(regClass)


