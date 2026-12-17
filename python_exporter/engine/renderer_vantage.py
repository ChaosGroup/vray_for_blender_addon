# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import blf, bpy, gpu, gpu_extras, json, os, re, requests, subprocess, sys, threading, time

import gpu_extras.presets

from enum import Enum

import vray_blender.bin.VRayBlenderLib as vray
from vray_blender import debug
from vray_blender.engine.render_engine import VRayRenderEngine
from vray_blender.engine.renderer_ipr_vfb  import VRayRendererIprVfb
from vray_blender.engine.renderer_prod_base import VRayRendererProdBase
from vray_blender.engine.vfb_event_handler import VfbEventHandler
from vray_blender.lib.defs import ExporterType, RendererMode
from vray_blender.lib.path_utils import getIconsDir
from vray_blender.lib import blender_utils
from vray_blender.lib.mixin import VRayOperatorBase
from vray_blender.lib.engine_utils import pollEngine
from vray_blender.ui.community_edition import getLimitedFeatureDescription, drawCELimitedFeatureWarning
from vray_blender.ui.gpu_overlay import tagRedrawView3D

COMMAND_SERVER_PORT = 20702

_vantageLogo = None

def _getVantageIcon(iconName: str) -> bpy.types.Image:
    """
    Loads a custom icon from the addon's 'icons' folder.
    Caches the image to avoid re-loading.
    """
    iconPath = os.path.join(getIconsDir(), iconName)
    global _vantageLogo
    if _vantageLogo is not None:
        return _vantageLogo

    if not os.path.exists(iconPath):
        debug.printError(f"Error loading vantage icon: Icon not found at {iconPath}")
        return None

    try:
        img = bpy.data.images.load(iconPath, check_existing=True)
        _vantageLogo = gpu.texture.from_image(img)
        return _vantageLogo
    except Exception as e:
        debug.printExceptionInfo(e, "vatage_render._getVantageIcon")
        return None

class VantageStatusData:
    def __init__(self):
        self.state = ""
        self.liveLinkState = ""
        self.offlineTaskState = ""
        self.offlineStartFrame = None
        self.offlineCurrentFrame = None
        self.offlineEndFrame = None
        self.lastProcessedTaskID = None
        self.appVersion = ""

class VantageInitStatus(Enum):
    Success = "Success"
    VantageNotInstalled = "Vantage is not installed on this system"
    VantageFailedToStart = "The Vantage process failed to start"
    VantageServerBusy = "The Vantage server is busy"
    VantageIsNotRenderingInteractive = "Vantage is not rendering in Interactive"
    VantageConnectionFailed = "Vantage connection failed"
    VantageUnsupportedVersion = "Unsupported Vantage version"

def _getFileVersion(path: str):
    import ctypes
    from ctypes import wintypes

    if not path:
        return None

    GetFileVersionInfoSizeW = ctypes.windll.version.GetFileVersionInfoSizeW
    GetFileVersionInfoW = ctypes.windll.version.GetFileVersionInfoW
    VerQueryValueW = ctypes.windll.version.VerQueryValueW
    GetLastError = ctypes.windll.kernel32.GetLastError

    size = GetFileVersionInfoSizeW(path, None)
    if size == 0:
        return None

    buf = ctypes.create_string_buffer(size)

    if not GetFileVersionInfoW(path, 0, size, buf):
        return int(GetLastError()), None, None, None, None

    lplpBuffer = ctypes.c_void_p()
    puLen = wintypes.UINT()
    if not VerQueryValueW(buf, "\\", ctypes.byref(lplpBuffer), ctypes.byref(puLen)):
        return None

    class VS_FIXEDFILEINFO(ctypes.Structure):
        _fields_ = [
            ("dwSignature", wintypes.DWORD),
            ("dwStrucVersion", wintypes.DWORD),
            ("dwFileVersionMS", wintypes.DWORD),
            ("dwFileVersionLS", wintypes.DWORD),
            ("dwProductVersionMS", wintypes.DWORD),
            ("dwProductVersionLS", wintypes.DWORD),
            ("dwFileFlagsMask", wintypes.DWORD),
            ("dwFileFlags", wintypes.DWORD),
            ("dwFileOS", wintypes.DWORD),
            ("dwFileType", wintypes.DWORD),
            ("dwFileSubtype", wintypes.DWORD),
            ("dwFileDateMS", wintypes.DWORD),
            ("dwFileDateLS", wintypes.DWORD),
        ]

    verInfo = ctypes.cast(lplpBuffer, ctypes.POINTER(VS_FIXEDFILEINFO)).contents

    return verInfo.dwProductVersionMS

def _getRequestUrl(vantageAddress: str, urlPath: str) -> str:
    # An IPv6 literal needs brackets in a URL, or its colons read as the port
    if ":" in vantageAddress and not vantageAddress.startswith("["):
        vantageAddress = f"[{vantageAddress}]"
    return f"http://{vantageAddress}:" + str(COMMAND_SERVER_PORT) + urlPath

def _sendPing(vantageAddress: str):
    url = _getRequestUrl(vantageAddress, "/ping")
    try:
        response = requests.get(url, timeout=2)
    except requests.RequestException:
        return None
    if response.status_code != 200:
        debug.printError(f"Server return error code: {response.status_code}")
        return None
    return response.text

def _getVantageStatus(vantageAddress: str):
    commandData = {"command": "getStatus"}
    try:
        url = _getRequestUrl(vantageAddress, "/command")
        response = requests.post(url, json=commandData, timeout=5)
        response.raise_for_status()
        vantageStatusString = response.text
    except requests.RequestException:
        return None

    # Debug output if needed
    # if is_debug_enabled():
    #    global last_status_string
    #    if vantage_status_string != last_status_string:
    #        print("DEBUG:", vantage_status_string)
    #        last_status_string = vantage_status_string

    # Callers treat any falsy result as "no status", so report what was wrong and return None
    try:
        resultJson = json.loads(vantageStatusString)
    except json.JSONDecodeError:
        debug.printError("Failed parsing JSON response from Vantage command result")
        return None

    if not isinstance(resultJson, dict):
        debug.printError("Vantage getStatus response is not a JSON object")
        return None

    for key in ["state", "liveLinkState", "offlineTaskState"]:
        if not isinstance(resultJson.get(key), str):
            debug.printError(f"Missing '{key}' string property in getStatus response")
            return None

    status = VantageStatusData()
    status.state = resultJson["state"]
    status.liveLinkState = resultJson["liveLinkState"]
    status.offlineTaskState = resultJson["offlineTaskState"]
    status.offlineStartFrame = resultJson.get("offlineStartFrame")
    status.offlineCurrentFrame = resultJson.get("offlineCurrentFrame")
    status.offlineEndFrame = resultJson.get("offlineEndFrame")
    status.lastProcessedTaskID = resultJson.get("lastProcessedTaskID")
    status.appVersion = resultJson.get("appVersion", "")

    return status

_cachedVantagePath = None

def getVantageExecutableFile():
    global _cachedVantagePath
    if _cachedVantagePath:
        return _cachedVantagePath

    import winreg
    try:
        uninstall_key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Chaos Vantage"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, uninstall_key) as key:
            # There is no dedicated entry for the Vantage executable file, so the only current option is to
            # construct the root installation path from the stored uninstall icon path entry.
            displayIcon, _ = winreg.QueryValueEx(key, "DisplayIcon")
    except Exception:
        return None

    # Remove surrounding quotes if present
    displayIcon = displayIcon.strip('"')

    # Go two levels up: uninstaller file -> uninstall dir -> installation dir
    vantageUninstallDir = os.path.dirname(displayIcon)
    vantageInstallDir = os.path.dirname(vantageUninstallDir)

    if not vantageInstallDir or not os.path.isdir(vantageInstallDir):
        return None

    resultPath = os.path.join(vantageInstallDir, "vantage.exe")

    _cachedVantagePath = resultPath
    return resultPath

class VRayRendererVantageLiveLink(VRayRendererIprVfb):
    @staticmethod
    def checkAndReportVantageState(vantageHost: str):
        """ Start Vantage if it is not running and wait for it, which can take minutes. Runs on a
            worker thread, so it must not touch bpy.
        """
        tryStartVantage = sys.platform == "win32" and (vantageHost.startswith("127.") or vantageHost == "::1" or vantageHost.lower() == "localhost")
        # The Vantage command server isn't accessible from other machines so we skip the checks below if
        # it's running and directly rely on DR2 to connect and report any potential errors.
        if not tryStartVantage:
            return VantageInitStatus.Success

        pingResult = _sendPing(vantageHost)
        if not pingResult:
            vantageExecutable = getVantageExecutableFile()
            if not vantageExecutable or not os.path.exists(vantageExecutable):
                return VantageInitStatus.VantageNotInstalled
            try:
                commandLine = [vantageExecutable]
                if version := _getFileVersion(vantageExecutable):
                    majorVersion = version >> 16
                    minorVersion = version & 0xffff
                    if majorVersion > 2 or (majorVersion == 2 and minorVersion >= 6):
                        commandLine.append("-skipHome")

                # The ZMQ server QT env vars seem to somehow be leaking to all child processes... So for
                # now just send the current(blender) environment to the child process.
                subprocess.Popen(commandLine, env=os.environ, creationflags=subprocess.CREATE_NEW_CONSOLE, shell=True)
            except Exception as e:
                debug.printExceptionInfo(e)
                return VantageInitStatus.VantageFailedToStart

            waitInterval = 0.5
            maxWaitTime = 2 * 60
            startTime = time.time()
            vantageState = ""
            failedAttempts = 0
            maxFailedAttempts = 10
            while (time.time() - startTime < maxWaitTime and (vantageState == "Startup" or vantageState == "LoadingScene" or vantageState == "")):
                time.sleep(waitInterval)
                vantageStatus = _getVantageStatus(vantageHost)
                if not vantageStatus:
                    # The Vantage server will not start immediately after starting the executable so wait for up to 5s.
                    if failedAttempts >= maxFailedAttempts:
                        return VantageInitStatus.VantageConnectionFailed

                    failedAttempts += 1
                    continue
                vantageState = vantageStatus.state
            if not vantageState or vantageState == "Startup" or vantageState == "LoadingScene":
                return VantageInitStatus.VantageFailedToStart

        vantageState = _getVantageStatus(vantageHost)
        if not vantageState:
            return VantageInitStatus.VantageFailedToStart if sys.platform == "win32" else VantageInitStatus.VantageConnectionFailed

        if vantageState.state == "RenderingInteractive" or vantageState.state == "RenderingInteractivePaused":
            if vantageState.liveLinkState == "Connected":
                return VantageInitStatus.VantageServerBusy

            # Due to recent changes in the DR2 protocols we can only support Vantage 3.0 and above.
            # Compare numerically; as strings "10.0.0" < "3.0.0". A missing version reads as unsupported.
            if tuple(int(part) for part in re.findall(r"\d+", vantageState.appVersion)[:3]) < (3, 0, 0):
                return VantageInitStatus.VantageUnsupportedVersion

            return VantageInitStatus.Success

        return VantageInitStatus.VantageIsNotRenderingInteractive

    def _getExporterContext(self, ctx: bpy.types.Context, rendererMode: RendererMode, dg: bpy.types.Depsgraph, isFullExport: bool):
        context = super()._getExporterContext(ctx, rendererMode, dg, isFullExport)
        context.rendererMode = RendererMode.Vantage
        return context

    def _initRenderer(self):
        self._createRenderer(ExporterType.VANTAGE_LIVE_LINK)

        if self.renderer == 0:
            return

        def onStopped(isAborted):
            if isAborted:
               bpy.app.timers.register(lambda: debug.reportError("Connection to renderer lost. Restart Vantage Live Link."))
            VfbEventHandler.stopVantageLiveLink()

        self.cbRenderStopped = lambda isAborted: onStopped(isAborted)
        vray.setRenderStoppedCallback(self.renderer, self.cbRenderStopped)

        VRayRendererIprVfb._activeRenderer = self.renderer

_vantageCheck: threading.Thread = None
_vantageCheckStatus: list = []
_vantageCheckStart = 0.0

def startVantageCheck(vantageHost: str) -> bool:
    """ Run checkAndReportVantageState() on a worker thread, because starting Vantage can take
        minutes. Returns False if a check is still running, so that a second click does not
        launch Vantage again. Poll getVantageCheckStatus() for the result.
    """
    global _vantageCheck, _vantageCheckStart
    if _vantageCheck is not None and _vantageCheck.is_alive():
        return False

    _vantageCheckStatus.clear()
    _vantageCheck = threading.Thread(target=lambda: _vantageCheckStatus.append(
        VRayRendererVantageLiveLink.checkAndReportVantageState(vantageHost)), daemon=True)
    _vantageCheckStart = time.monotonic()
    _vantageCheck.start()
    return True

def getVantageStartingSeconds():
    """ Whole seconds since the running startVantageCheck() began, or None if no check runs. """
    if _vantageCheck is None or not _vantageCheck.is_alive():
        return None
    return int(time.monotonic() - _vantageCheckStart)

def getVantageCheckStatus():
    """ The VantageInitStatus of the check started by startVantageCheck(), or None while it runs. """
    if _vantageCheck.is_alive():
        return None
    # A check that raised has no status. The thread has printed the error.
    return _vantageCheckStatus[0] if _vantageCheckStatus else VantageInitStatus.VantageFailedToStart

def _sendCommand(vantageAddress: str, commandData: dict):
    """ Send a command to the Vantage command server and return the parsed JSON reply. """
    try:
        response = requests.post(_getRequestUrl(vantageAddress, "/command"), json=commandData, timeout=5)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as e:
        raise VantageAnimationError(f"Vantage command '{commandData['command']}' failed: {e}") from e


class VantageAnimationError(Exception):
    pass


class VantageSequence:
    """ A Vantage Live Link sequence render, ported from V-Ray for Cinema 4D. Vantage picks the
        frames: each one is exported to the Live Link renderer, then Vantage is told to continue
        and asks for the next one.
        Waits by polling the Vantage command server, checking isCancelled() in between.
    """
    # The Live Link sequence commands need DR2 support in Vantage.
    MIN_VANTAGE_VERSION = (3, 1, 0)
    POLL_SECONDS = 0.1
    CONNECT_TIMEOUT_SECONDS = 5 * 60
    START_TIMEOUT_SECONDS = 10 * 60

    def __init__(self, vantageHost: str, isCancelled):
        self.host = vantageHost
        self.isCancelled = isCancelled
        # The last frame picked in the Vantage dialog
        self.endFrame = None
        # Set when Vantage has rendered the whole sequence
        self.completed = False

    def start(self, startFrame: int, endFrame: int, fps: float):
        """ Start the sequence and wait for the user to confirm it in Vantage. Return the first
            frame to render, or None if it was cancelled.
        """
        if not self._waitForLinkEstablished():
            return None

        taskId = _sendCommand(self.host, {
            "command": "startLiveLinkSequence",
            "useUiParams": True,
            "startFrame": startFrame,
            "endFrame": endFrame,
            "fps": fps
        })["taskID"]

        if (status := self._waitForAnimationStart(taskId)) is None:
            self.cancel()
            return None

        self.endFrame = status.offlineEndFrame
        return status.offlineCurrentFrame

    def renderFrame(self, frame: int):
        """ Have Vantage render the exported frame. Return the next frame to export, or None
            when the sequence is over.
        """
        # Vantage applies the continue command after reading the scene changes, but it has to
        # arrive after it has started reading them.
        time.sleep(0.1)
        _sendCommand(self.host, {"command": "continueLiveLinkSequence"})

        for status in self._poll():
            if status.state == "RenderingOffline" and status.offlineTaskState == "AwaitingUpdate":
                # Vantage does not report the next frame right away when it starts waiting.
                if status.offlineCurrentFrame != frame:
                    return status.offlineCurrentFrame
            elif status.state not in ("RenderingOffline", "RenderingOfflinePaused", "LoadingScene"):
                if status.offlineTaskState != "Queued":
                    # Either the last frame is done or the sequence was cancelled in Vantage. Vantage drops
                    # the frames from the status when the sequence ends, so check the frame it was rendering.
                    self.completed = frame >= self.endFrame
                    return None

        self.cancel()
        return None

    def cancel(self):
        _sendCommand(self.host, {"command": "cancelLiveLinkSequence"})

    def _getStatus(self) -> VantageStatusData:
        if not (status := _getVantageStatus(self.host)):
            raise VantageAnimationError(VantageInitStatus.VantageConnectionFailed.value)
        return status

    def _poll(self, timeoutSeconds = None):
        """ Yield the Vantage status until cancelled or timed out. """
        startTime = time.monotonic()
        while not self.isCancelled():
            yield self._getStatus()
            if timeoutSeconds and (time.monotonic() - startTime > timeoutSeconds):
                raise VantageAnimationError("Timed out waiting for Vantage")
            time.sleep(self.POLL_SECONDS)

    def _waitForLinkEstablished(self):
        for status in self._poll(self.CONNECT_TIMEOUT_SECONDS):
            if status.liveLinkState == "Connected":
                if tuple(int(part) for part in re.findall(r"\d+", status.appVersion)[:3]) < self.MIN_VANTAGE_VERSION:
                    raise VantageAnimationError("Rendering animations requires Vantage 3.1.0 or newer")
                return True
            if status.liveLinkState == "Offline":
                raise VantageAnimationError("The Vantage Live Link server is offline")
        return False

    def _waitForAnimationStart(self, taskId: int):
        """ Return the status Vantage started the sequence with, or None if it was cancelled. """
        for status in self._poll(self.START_TIMEOUT_SECONDS):
            if status.state in ("LoadingScene", "RenderingOffline"):
                # Confirming the Vantage dialog queues more tasks, so the sequence has started only
                # when a task after it has been processed.
                if status.lastProcessedTaskID > taskId:
                    return status
            elif status.offlineTaskState == "None" and status.lastProcessedTaskID >= taskId:
                # Cancelled in Vantage
                return None
        return None


def drawCallbackVantage():
    startingSeconds = getVantageStartingSeconds()
    if startingSeconds is None:
        if not VRayRendererVantageLiveLink.isActive() or not isinstance(VRayRenderEngine.iprRenderer, VRayRendererVantageLiveLink):
            return
        # For now use the draw callback to stop the render in case it was aborted.
        if not VRayRendererVantageLiveLink._activeRenderer or not vray.renderJobIsRunning(VRayRendererVantageLiveLink._activeRenderer):
            return

    ICON_PX_SIZE = 64

    region = bpy.context.region
    x, y = region.width - 75, 10
    vantageLogo = _getVantageIcon("Vantage.png")
    if vantageLogo:
        gpu.state.blend_set('ALPHA')
        gpu_extras.presets.draw_texture_2d(vantageLogo, (x, y), ICON_PX_SIZE, ICON_PX_SIZE)
        gpu.state.blend_set('NONE')
    else:
        blf.position(0, x, y, 0)
        blf.size(0, ICON_PX_SIZE)
        blf.draw(0, "⏳")

    if startingSeconds is not None:
        # Live Link waits for Vantage to start, which can take minutes.
        text = f"Starting Vantage... {startingSeconds} s"
        blf.size(0, 14 * bpy.context.preferences.view.ui_scale)
        width, height = blf.dimensions(0, text)
        blf.color(0, 1.0, 1.0, 1.0, 1.0)
        blf.enable(0, blf.SHADOW)
        blf.shadow(0, 3, 0.0, 0.0, 0.0, 0.8)
        blf.shadow_offset(0, 1, -1)
        blf.position(0, x - width - 10, y + (ICON_PX_SIZE - height) / 2, 0)
        blf.draw(0, text)
        blf.disable(0, blf.SHADOW)


class VRAY_MT_vantage(bpy.types.Menu):
    bl_label = 'Chaos Vantage'
    bl_idname = 'VRAY_MT_vantage'

    @classmethod
    def poll(cls, context):
        return pollEngine(context)

    def draw(self, context):
        column = self.layout.column()
        column.active = not vray.isCommunityEdition()
        running = VRayRenderEngine.iprRenderer and isinstance(VRayRenderEngine.iprRenderer, VRayRendererVantageLiveLink)
        if getVantageStartingSeconds() is not None:
            column.operator(VRAY_OT_vantage_live_link.bl_idname, text="Starting Vantage...", icon='SORTTIME')
        else:
            column.operator(VRAY_OT_vantage_live_link.bl_idname, text="Live Link", icon = 'CHECKBOX_HLT' if running else 'CHECKBOX_DEHLT')
        column.operator(VRAY_OT_vantage_render_animation.bl_idname, icon='RENDER_ANIMATION')


class _VantageOperator(VRayOperatorBase):
    """ Starts Vantage if it is not running and calls execute() once it is ready, without blocking
        Blender. Not registered itself: Blender cannot register a subclass of a registered operator.
    """
    bl_options      = {'INTERNAL'}

    def draw(self, context):
        drawCELimitedFeatureWarning(self.layout)

    @classmethod
    def description(cls, context, properties):
        return getLimitedFeatureDescription(cls.bl_description)

    def _startVantage(self, context):
        if not startVantageCheck(blender_utils.getVRayPreferences(context).vantage_host):
            return {'CANCELLED'}

        # Wait for the check without blocking Blender.
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.2, window=context.window)
        wm.modal_handler_add(self)
        self._shownSeconds = 0
        self._lastTimerDuration = 0.0
        tagRedrawView3D()
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if self._timer.time_duration == self._lastTimerDuration:
            return {'PASS_THROUGH'}
        self._lastTimerDuration = self._timer.time_duration
        if (status := getVantageCheckStatus()) is None:
            # Repaint the viewport overlay when its elapsed seconds change.
            if (seconds := getVantageStartingSeconds()) != self._shownSeconds:
                self._shownSeconds = seconds
                tagRedrawView3D()
            return {'PASS_THROUGH'}

        self.cancel(context)
        tagRedrawView3D()
        if status != VantageInitStatus.Success:
            bpy.ops.vray.message_box('INVOKE_DEFAULT', message=f"Vantage Live Link failed:\n{status.value}", icon='ERROR', width=400)
            return {'CANCELLED'}

        return self.execute(context)

    def cancel(self, context):
        context.window_manager.event_timer_remove(self._timer)


class VRAY_OT_vantage_live_link(_VantageOperator):
    bl_idname       = "vray.vantage_live_link"
    bl_label        = "Vantage Live Link"
    bl_description  = "Vantage Live Link"

    def invoke(self, context, event):
        running = VRayRenderEngine.iprRenderer and (type(VRayRenderEngine.iprRenderer) is VRayRendererVantageLiveLink)
        if running:
            VfbEventHandler.stopVantageLiveLink()
            return {"FINISHED"}

        if vray.isCommunityEdition():
            return self.execute(context)

        return self._startVantage(context)

    def execute(self, context: bpy.types.Context):
        if not vray.isCommunityEdition():
            VfbEventHandler.stopViewportRender()
            VfbEventHandler.stopInteractiveRender()
            VfbEventHandler.startVantageLiveLink()
        else:
            return context.window_manager.invoke_popup(self, width=400)

        return { 'FINISHED' }


class VRAY_OT_vantage_render_animation(_VantageOperator):
    bl_idname       = "vray.vantage_render_animation"
    bl_label        = "Render Animation"
    bl_description  = "Render the scene animation with the production render settings in Chaos Vantage"

    def invoke(self, context, event):
        if vray.isCommunityEdition() or isinstance(VRayRenderEngine.iprRenderer, VRayRendererVantageLiveLink):
            # Vantage is running if the Live Link is.
            return self.execute(context)

        return self._startVantage(context)

    def execute(self, context: bpy.types.Context):
        if vray.isCommunityEdition():
            return context.window_manager.invoke_popup(self, width=400)

        VfbEventHandler.startVantageAnimation(VRayRendererProdBase.getActiveUIRegionContext())
        return {'FINISHED'}
