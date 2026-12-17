# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
import sys

from vray_blender.bin import VRayBlenderLib as vray
from vray_blender.lib import camera_utils as ct
from vray_blender.plugins.system.compute_devices import ComputeDevices, ComputeDeviceSelector

TYPE = 'SYSTEM'
ID   = 'VRayExporter'
NAME = 'Exporter'
DESC = "Exporter configuration"


# TODO fix or remove this function
def _mtlEditorUpdatePreview(self, context):
    if self.materialListIndexPrev != self.materialListIndex:
        self.materialListIndexPrev = self.materialListIndex

def _onImageToBlenderUpdate(self, context):
    from vray_blender.engine import forceCompositorRefresh
    forceCompositorRefresh()


def _treeHasFileOutput(tree: bpy.types.NodeTree, visited: set) -> bool:
    """ True when the compositor node tree, or a node group in it, has an active File Output node """
    if (tree is None) or (tree in visited):
        return False
    visited.add(tree)

    for node in tree.nodes:
        if node.mute:
            continue
        if node.bl_idname == 'CompositorNodeOutputFile':
            if any(sock.is_linked for sock in node.inputs):
                return True
        elif (node.bl_idname == 'CompositorNodeGroup') and _treeHasFileOutput(node.node_tree, visited):
            return True
    return False


def _onAutoSaveRenderUpdate(self, context):
    from vray_blender.engine import syncImageSaveFlag
    syncImageSaveFlag(context.scene)


def _onOutputSaverUpdate(self, context):
    _onImageToBlenderUpdate(self, context)
    _onAutoSaveRenderUpdate(self, context)


def _stereoToggleUpdate(self, context):
        scene = context.scene
        vrayScene = scene.vray
        stereoSettings = vrayScene.VRayStereoscopicSettings
        rd = scene.render

        if stereoSettings.use:
            # The order of changing stereoSettings.use and getting the size is important here,
            # do not change
            mult = ct.getStereoscopicSizeMult(vrayScene)
            rd.resolution_x = int(rd.resolution_x / mult.w)
            rd.resolution_y = int(rd.resolution_y / mult.h)
            stereoSettings.use = False
        else:
            stereoSettings.use = True
            mult = ct.getStereoscopicSizeMult(vrayScene)
            rd.resolution_x = int(rd.resolution_x * mult.w)
            rd.resolution_y = int(rd.resolution_y * mult.h)

def _displayVfbOnTopUpdate(self, context):
    vray.setVfbOnTop(self.display_vfb_on_top)

def _enableVisualDebuggerUpdate(self, context):
    vray.setVisualDebuggerEnabled(self.enable_visual_debugger)


def _syncLinkedDenoiserEngine(exporter, context):
    from vray_blender.nodes.utils import getChannelsOutputNode
    from vray_blender.exporting.world_export import sockConnectedToDenoiser
    
    world = context.scene.world
    
    if not world or not world.node_tree:
        return
    
    channelsNode = getChannelsOutputNode(world.node_tree)
    
    if channelsNode and any(sock for sock in channelsNode.inputs if sockConnectedToDenoiser(sock)):
        world.vray.RenderChannelDenoiser.engine = exporter.viewport_denoiser_engine


def _viewportEngineUpdate(self, context):
    from vray_blender.engine import restartViewportIprRendering
    
    if self.linked_denoiser:
        _syncLinkedDenoiserEngine(self, context)
    
    restartViewportIprRendering()


def _linkedDenoiserUpdate(self, context):
    if self.linked_denoiser:
        _syncLinkedDenoiserEngine(self, context)


class VRayExporter(bpy.types.PropertyGroup):
    experimental: bpy.props.BoolProperty(
        name        = "Experimental",
        description = "Enable experimental options",
        default     = False
    )

    enable_group_nodes: bpy.props.BoolProperty(
        name        = "Group Nodes",
        description = "Enable V-Ray group node support",
        default     = True
    )

    spherical_harmonics: bpy.props.EnumProperty(
        name = "Spherical Harmonics Mode",
        description = "Bake or render spherical harmonics",
        items = (
            ('BAKE',   "Bake",   ""),
            ('RENDER', "Render", ""),
        ),
        default = 'BAKE'
    )

    vrayAddonVersion: bpy.props.StringProperty(
        name = "V-Ray addon version",
        description = "The version of the V-Ray addon used to create the scene",
        default = ""
    )

    vrayAddonUpgradeNumber: bpy.props.IntProperty(
        name = "V-Ray addon upgrade version",
        description = "The upgrade version of the V-Ray addon used to create the scene",
        default = 0
    )

    ######## ##     ## ########   #######  ########  ########
    ##        ##   ##  ##     ## ##     ## ##     ##    ##
    ##         ## ##   ##     ## ##     ## ##     ##    ##
    ######      ###    ########  ##     ## ########     ##
    ##         ## ##   ##        ##     ## ##   ##      ##
    ##        ##   ##  ##        ##     ## ##    ##     ##
    ######## ##     ## ##         #######  ##     ##    ##

    currentBakeObject: bpy.props.PointerProperty(
        name = "Current Bake object",
        type = bpy.types.Object,
        options= {'HIDDEN'},
    )

    isBakeMode: bpy.props.BoolProperty(
        name = "Bake mode",
        description = "Bake texture mode",
        default = False
    )

    use_stereo: bpy.props.BoolProperty(
        name = "Stereo",
        description = "Render stereoscopic",
        default = False,
        update = _stereoToggleUpdate
    )

    use_hair: bpy.props.BoolProperty(
        name = "Export Hair",
        description = "Render hair",
        default = True
    )

    calculate_instancer_velocity: bpy.props.BoolProperty(
        name = "Calculate instancer velocity",
        description = "Used to calculate particles velocty when using motion blur",
        default = False
    )

    use_smoke: bpy.props.BoolProperty(
        name = "Export Smoke",
        description = "Render smoke",
        default = True
    )

    camera_loop: bpy.props.BoolProperty(
        name = "Camera Loop",
        description = "Render views from all cameras",
        default = False
    )

    materialListIndex: bpy.props.IntProperty(
        name        = "Material List Index",
        description = "Material list index",
        min         = -1,
        default     = -1,
        update      = _mtlEditorUpdatePreview,
    )

    materialListIndexPrev: bpy.props.IntProperty(
        name        = "Material List Index Previous State",
        description = "Material list index previous state",
        min         = -1,
        default     = -1,
    )

    materialListShowPreview: bpy.props.BoolProperty(
        name        = "Show preview",
        description = "Show preview",
        default     = True
    )

    useSeparateFiles: bpy.props.BoolProperty(
        name        = "Separate Files",
        description = "Export plugins to separate files",
        default     = True
    )


    animation_mode: bpy.props.EnumProperty(
        name = "Animation Mode",
        description = "Animation Type",
        items = (
            ('FRAME',         "Single Frame",                "Render only current frame"),
            ('ANIMATION',     "Animation",                   "Export full animation range then render"),
        ),
        default = 'FRAME'
    )

    frames_list : bpy.props.StringProperty(
        name = "Frames List",
        description = "A list of frames to render in --frame-range parameter format"
    )

    use_frame_range : bpy.props.BoolProperty(
        name = "Use Frame Range",
        description = "Use frame range instead of explicit list of frame numbers",
        default = True
    )

    draft: bpy.props.BoolProperty(
        name = "Draft Render",
        description = "Render with low settings",
        default = False
    )

    image_to_blender: bpy.props.BoolProperty(
        name = "Image To Blender",
        description = "Pass the final rendered image to Blender on render end",
        default = True,
        update = _onImageToBlenderUpdate
    )

    ########  ########   #######   ######  ########  ######   ######
    ##     ## ##     ## ##     ## ##    ## ##       ##    ## ##    ##
    ##     ## ##     ## ##     ## ##       ##       ##       ##
    ########  ########  ##     ## ##       ######    ######   ######
    ##        ##   ##   ##     ## ##       ##             ##       ##
    ##        ##    ##  ##     ## ##    ## ##       ##    ## ##    ##
    ##        ##     ##  #######   ######  ########  ######   ######

    def _updateLogLevel(self, context):
        from vray_blender import debug
        from vray_blender.lib.sys_utils import StartupConfig
        StartupConfig.logLevel = None
        debug.setLogLevel(int(self.verbose_level), False)


    verbose_level: bpy.props.EnumProperty(
        name = "Log Level",
        description = "Specifies the verbosity level of information printed to the standard output",
        items = (
            ('0', "No information", "No information printed"),
            ('1', "Errors only",    "Only errors"),
            ('2', "Warnings",       "Errors and warnings"),
            ('3', "Info",           "Errors, warnings and informational messages"),
            ('4', "All",            "All output"),
        ),
        default = '2',
        update = _updateLogLevel,
        options = set()
    )

    log_window: bpy.props.BoolProperty(
        name = "Show Log Window",
        description = "Show log window (Linux)",
        default = False
    )

    log_window_type: bpy.props.EnumProperty(
        name = "Log Window Type",
        description = "Log window type",
        items = (
            ('DEFAULT', "Default",        ""),
            ('XTERM',   "XTerm",          ""),
            ('GNOME',   "Gnome Terminal", ""),
            ('KDE',     "Konsole",        ""),
            ('CUSTOM',  "Custom",         "")
        ),
        default = 'DEFAULT'
    )

    log_window_term: bpy.props.StringProperty(
        name = "Custom Terminal",
        description = "Custom log window terminal command",
        default = "x-terminal-emulator"
    )

    display_vfb_on_top: bpy.props.BoolProperty(
        name = "Display Always On Top",
        description = "Display VFB on top of the other windows",
        default = False if sys.platform == "win32" else True,
        update=_displayVfbOnTopUpdate,
        options = set()
    )

    use_custom_thread_count: bpy.props.EnumProperty(
        name = "Threads Mode",
        description = "Allows you to adjust the number of CPU rendering threads.",
        items = (
            ('AUTO',  "Auto",  "Use all system threads."),
            ('FIXED', "Fixed", "Use a fixed number of threads. In some cases it can be beneficial to leave one or more threads for third-party applications.")
        ),
        default = 'AUTO',
        options = set()
    )

    custom_thread_count: bpy.props.IntProperty(
        name = "Threads",
        description = "The maximum number of CPU threads V-Ray is allowed to use",
        default = 1,
        min = 1,
        max = 256,
        options = set()
    )

    lower_thread_priority: bpy.props.BoolProperty(
        name = "Lower Thread Priority",
        description = "Use lower thread priority for rendering. Helps reduce Windows issues (like freezing) during CPU-intensive tasks.",
        default = True,
        options = set()
    )

    detect_vray: bpy.props.BoolProperty(
        name = "Detect V-Ray",
        description = "Detect V-Ray binary location",
        default = True
    )

    vray_binary: bpy.props.StringProperty(
        name = "Path",
        subtype = 'FILE_PATH',
        description = "Path to V-Ray binary. Don\'t use relative path here - use absolute!"
    )

    auto_save_render: bpy.props.BoolProperty(
        name = "Save Render",
        description = "Save render automatically",
        default = False,
        update = _onAutoSaveRenderUpdate,
        options = set()
    )

    output_saver: bpy.props.EnumProperty(
        name = "Save With",
        description = "Which application writes the rendered images to disk",
        items = (
            ('VRAY',    "V-Ray",   "V-Ray saves the rendered image using the V-Ray output settings. "
                                   "With a compositor File Output node, animations are rendered one frame at a time"),
            ('BLENDER', "Blender", "Blender saves the image after compositing, using the Output panel settings. "
                                   "Animations are rendered one frame at a time"),
        ),
        default = 'VRAY',
        update = _onOutputSaverUpdate,
        options = set()
    )

    def useBlenderOutput(self) -> bool:
        """ True when Blender composites and saves the production render """
        return self.auto_save_render and (self.output_saver == 'BLENDER') and not self.isBakeMode

    def imageToBlender(self) -> bool:
        """ True when the rendered image is transferred to Blender """
        return self.image_to_blender or (self.output_saver == 'BLENDER')

    def compositorWritesFiles(self) -> bool:
        """ True when the compositor writes files of its own through File Output nodes """
        scene = self.id_data
        return scene.render.use_compositing and self.imageToBlender() and not self.isBakeMode \
                and _treeHasFileOutput(scene.compositing_node_group, set())

    def blenderDrivesAnimation(self) -> bool:
        """ True when Blender renders animations one frame per job, so that every frame is composited """
        return self.useBlenderOutput() or (self.use_frame_range and self.compositorWritesFiles())

    def fileOutputFramesError(self) -> str:
        """ The reason a V-Ray animation cannot be rendered frame by frame for the compositor, or "" """
        if self.useBlenderOutput() or self.use_frame_range or not self.compositorWritesFiles():
            return ""
        return "The compositor has a File Output node, which needs the scene frame range. " \
               "Turn on 'Use Frame Range' in the Frame Range panel."

    subsurf_to_osd: bpy.props.BoolProperty(
        name        = "Subsurf To OpenSubdiv",
        description = "Automatically convert Subsurf modifier (if last in stack) to V-Ray's OpenSubdiv subdivision",
        default     = False
    )

    data_format: bpy.props.EnumProperty(
        name = "Export Format",
        description = "Export data format",
        items = (
            ('ZIP',   "ZIP",        "Compress list data"),
            ('HEX',   "HEX",        "Export list data in hex format"),
            ('ASCII', "Plain Text", "Export as plain text"),
        ),
        default = 'ZIP'
    )

    debug_log_times: bpy.props.BoolProperty(
        name = "Log times",
        description = "Log time info to console",
        default = False
    )

    enable_visual_debugger: bpy.props.BoolProperty(
        name = "Visual Debugger",
        description = "Enable V-Ray visual debugger",
        default = False,
        update = _enableVisualDebuggerUpdate,
        options = set()
    )

    debug_threads: bpy.props.IntProperty(
        name = "Exporter threads",
        description = "Exporter threads count",
        default = 4,
        min = 1,
        max = 64
    )

    zmq_address: bpy.props.StringProperty(
        name = "Server Address",
        description = "Server address",
        default = ""
    )

    zmq_port: bpy.props.IntProperty(
        name = "Server Port",
        description = "Server port. Pass -1 for a system-chosen port number.",
        min = 1000,
        max = 65535,
        default = -1
    )

    vray_cloud_project_name: bpy.props.StringProperty(
        name = "Project",
        description = "Chaos Cloud Project Name",
        default = "V-Ray for Blender"
    )

    vray_cloud_job_name: bpy.props.StringProperty(
        name = "Job",
        description = "Chaos Cloud Job Name. Supports placeholder expansion.",
        default = "$file"
    )

    # Unused, left for compatibility reasons and should be removed in a later release.
    computeDevices: bpy.props.PointerProperty(
        name = "Compute Devices",
        description = "Select compute devices for rendering",
        type = ComputeDevices,
        options = set()
    )

    device_type: bpy.props.EnumProperty(
        name = "Device Type",
        description = "Rendering device",
        items = (
            ('CPU', "V-Ray", ""),
            ('GPU', "V-Ray GPU", ""),
        ),
        default = 'CPU',
        options = set()
    )


    gpu_device_type: bpy.props.EnumProperty(
        name = "GPU Device",
        description = "GPU backend used by V-Ray GPU rendering",
        items = (
            ('CUDA', "CUDA", "Use CUDA for GPU rendering"),
            ('RTX',  "RTX",  "Use RTX (OptiX) for GPU rendering"),
            ('HIP',  "HIP",  "Use HIP for GPU rendering"),
        ),
        default = 'CUDA',
        options = set()
    )

    viewport_denoiser_enabled: bpy.props.BoolProperty(
        name = "Enable Viewport Denoising",
        description = "True to enable the viewport denoising",
        default = True,
        update = _viewportEngineUpdate
    )

    viewport_denoiser_engine: bpy.props.EnumProperty(
        name = "Denoiser Engine",
        description = "The denoising engine to use for viewport rendering",
        items = [
            ('1', "NVIDIA", "NVIDIA AI denoiser"),
            ('2', "Intel", "Intel Open Image Denoise"),
        ],
        default = '2',
        update = _viewportEngineUpdate
    )

    linked_denoiser: bpy.props.BoolProperty(
        name = "Linked Denoiser",
        description = "When enabled, changes to the Viewport denoiser engine will automatically update the Production denoiser settings",
        default = False,
        update = _linkedDenoiserUpdate
    )

def getRegClasses():
    return (
        ComputeDeviceSelector,
        ComputeDevices,
        VRayExporter,
    )


def register():
    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)


def unregister():
    for regClass in reversed(getRegClasses()):
        bpy.utils.unregister_class(regClass)
