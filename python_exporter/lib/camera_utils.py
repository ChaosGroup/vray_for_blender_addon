# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import bpy
import math

from mathutils import Matrix


from vray_blender import debug
from vray_blender.lib import blender_utils
from vray_blender.lib.settings_defs import StereoOutputLayout, StereoViewMode, PhysicalCameraType
from vray_blender.bin import VRayBlenderLib as vray

# Values copied from Blender source
DEFAULT_SENSOR_WIDTH = 36.0 # This value is hardcoded in Blender
CAMERA_PARAM_ZOOM_INIT_CAMOB = 1.0
CAMERA_PARAM_ZOOM_INIT_PERSP = 2.0
M_SQRT2   = 1.41421356237309504880
DEFAULT_LENS_FOCAL_LENGTH = 35.0

# Biggest region dimension allowed for rendering with Community Edition
MAX_CE_REGION_DIMENSION = 2560

# SettingsCamera.type values
CAM_TYPE_STANDARD = '0'
CAM_TYPE_CYLINDRICAL_ORTHO = '3'
CAM_TYPE_ORTHOGONAL = '7'
CAM_TYPE_SPHERICAL_PANORAMA = '9'
CAM_TYPE_CYLINDRICAL_VERTICAL_FOV = '11'

class Rect:
    """ Floating-size rectangle """
    def __init__(self, xmin = 0.0, xmax = 0.0, ymin = 0.0, ymax = 0.0):
        self.xmin = xmin
        self.xmax = xmax
        self.ymin = ymin
        self.ymax = ymax

    def width(self):
        return self.xmax - self.xmin

    def height(self):
        return self.ymax - self.ymin

    def isEqualTo(self, s: Rect):
        return (
            self.xmin == s.xmin
            and self.xmax == s.xmax
            and self.ymin == s.ymin
            and self.ymax == s.ymax
        )

class Size:
    """ Floating-size 2d size """
    def __init__(self, w = 0.0,  h = 0.0):
        self.w = w
        self.h = h

    def isEqualTo(self, s: Size):
        return self.w == s.w and self.h == s.h


class RenderViewParams:
    def __init__(self):
        self.fov            = 0.785398
        self.ortho          = False
        self.ortho_width    = 1.0
        self.clip_start     = 0.0
        self.clip_end       = 1.0
        self.clipping       = True
        self.tm             = Matrix()


class ViewParams:
    """ Viewport and region size data """
    def __init__(self):
        self.viewportW = 0
        self.viewportH = 0
        self.viewportOffsX = 0
        self.viewportOffsY = 0

        self.renderSize = Size()
        self.renderView = RenderViewParams()
        self.regionStart = Size()
        self.regionSize = Size()
        self.crop = False
        self.canDrawWithOffset = True # Indicates if the image rendered with these view parameters can be drawn using gl_draw with an offset

        self.usePhysicalCamera  = False
        self.useDomeCamera      = False
        self.isCameraView       = True          # True if the viewport is in camera view mode
        self.cameraObject: bpy.types.Object = None
        self.cameraParams       = CameraParams()
        self.renderSizes        = RenderSizes()
        self.isActiveCamera     = False         # Set to true if this is the active scene camera which should be rendered
        self.resolutionMult     = 1.0
        self.pixelAspectY       = 1.0


    def calcRenderSizes(self, regionRender: bool):
        """ Calculate the render sizes to set to the SettingsOutput plugin.

        Args:
            regionRender (bool): if True, the crop region will be rendered as
                an area inside a larger image (with a blank border). If False, the crop
                region will fill the whole image.
        """
        rs = self.renderSizes

        # For a detailed description of the render regions and sizes, see the comment here
        # https://git.chaosgroup.com/core/cgrepo/-/blob/master/vraysl/vray_Settings/settings_output.cpp#L11

        # Bmp size is the size of the camera viewplane quad
        rs.bmpWidth = round(self.renderSize.w)
        rs.bmpHeight = round(self.renderSize.h)

        isCropped = self.crop

        # Img size is the size of the output image - may be less than camera viewplane quad if
        # a crop region is active. Output img boundaries always map to the crop region boundaries.
        rs.imgWidth = round(self.regionSize.w) if (isCropped and not regionRender ) else rs.bmpWidth
        rs.imgHeight = round(self.regionSize.h) if (isCropped and not regionRender) else rs.bmpHeight
        rs.imgWidth *= self.resolutionMult
        rs.imgHeight *= self.resolutionMult

        if regionRender:
            srcRgnLeft    = 0
            srcRgnTop     = 0
            srcRgnWidth   = rs.imgWidth
            srcRgnHeight  = rs.imgHeight

            destRgnLeft   = self.regionStart.w if isCropped else 0.0
            destRgnTop    = self.regionStart.h if isCropped else 0.0
            destRgnWidth  = self.regionSize.w if isCropped else self.renderSize.w
            destRgnHeight = self.regionSize.h if isCropped else self.renderSize.h
        else:
            srcRgnLeft    = self.regionStart.w if isCropped else 0.0
            srcRgnTop     = self.regionStart.h if isCropped else 0.0
            srcRgnWidth   = self.regionSize.w if isCropped else self.renderSize.w
            srcRgnHeight  = self.regionSize.h if isCropped else self.renderSize.h

            destRgnLeft   = 0
            destRgnTop    = 0
            destRgnWidth  = rs.imgWidth
            destRgnHeight = rs.imgHeight

        # The crop region specifies which part of the full view to actually render.
        # The crop quad from the rendered image is 'projected' onto the output img, possibly
        # resizing it if the img and crop sizes are not the same.
        rs.cropRgnLeft   = srcRgnLeft
        rs.cropRgnTop    = srcRgnTop
        rs.cropRgnWidth  = srcRgnWidth
        rs.cropRgnHeight = srcRgnHeight

        # If the pixel aspect ratio is not 1.0, the source image view region will be squashed
        # in order to fit into the output dimensions. This will make the resulting image file
        # show with the correct aspect on monitor with the the target non-1.0 pixel ratio.
        if not math.isclose(self.pixelAspectY, 1.0):
            rs.cropRgnTop -= (srcRgnHeight * self.pixelAspectY - srcRgnHeight) / 2
            rs.cropRgnHeight *= self.pixelAspectY

        # The output region is also used for croppping, but inside the output image (whereas the
        # crop region does define cropping inside the rendered image).
        # We are never rendering to just a part of the output image, so output region is always
        # equal to the output image size. Round to whole pixels to be consistent with the values
        # in _computeVfbRenderRegionPayload(...).
        rs.rgnLeft   = round(destRgnLeft)
        rs.rgnTop    = round(destRgnTop)
        rs.rgnWidth  = round(destRgnWidth)
        rs.rgnHeight = round(destRgnHeight)

        # Don't make assumptions about the previous state, always set all values
        rs.bitmask  = RenderSizes.Bitmask.ImgSize | RenderSizes.Bitmask.CropRgn

        if regionRender:
            rs.bitmask |= rs.Bitmask.RenderRgn


class RenderSizes:
    """ Implementation of VRayMessage::RenderSizes ZMQ protocol object """
    from enum import IntEnum

    class Bitmask(IntEnum):
        ImgSize = 1
        RenderRgn = 2
        CropRgn = 4

    def __init__(self):
        self.bitmask        = 0
        self.bmpWidth       = 0
        self.bmpHeight      = 0
        self.imgWidth       = 0
        self.imgHeight      = 0
        self.cropRgnLeft    = 0
        self.cropRgnTop     = 0
        self.cropRgnWidth   = 0
        self.cropRgnHeight  = 0
        self.rgnLeft        = 0
        self.rgnTop         = 0
        self.rgnWidth       = 0
        self.rgnHeight      = 0
        self.manageRenderRegion = True # Whether the exporter controls the VFB "Render Region" button for this resize.


    def isEqualTo(self, other: RenderSizes):
        return (
            self.imgWidth == other.imgWidth
            and self.imgHeight == other.imgHeight
            and self.bmpWidth == other.bmpWidth
            and self.bmpHeight == other.bmpHeight
            and self.rgnLeft == other.rgnLeft
            and self.rgnTop == other.rgnTop
            and self.rgnWidth == other.rgnWidth
            and self.rgnHeight == other.rgnHeight
            and self.cropRgnLeft == other.cropRgnLeft
            and self.cropRgnTop == other.cropRgnTop
            and self.cropRgnWidth == other.cropRgnWidth
            and self.cropRgnHeight == other.cropRgnHeight
            and self.manageRenderRegion == other.manageRenderRegion
        )


    def multiply(self, mult: Size):
        self.imgWidth *= mult.w
        self.imgHeight *= mult.h

        self.bmpWidth *= mult.w
        self.bmpHeight *= mult.h

        self.rgnWidth *= mult.w
        self.rgnHeight *= mult.h

        self.cropRgnWidth *= mult.w
        self.cropRgnHeight *= mult.h


class CameraParams:
    """ Generic camera params"""
    def __init__(self):
        self._setDefaultParams()

    def _setDefaultParams(self):
        self.isOrtho    = False
        self.lens       = DEFAULT_LENS_FOCAL_LENGTH
        self.orthoScale = 1.0
        self.zoom       = 1.0
        self.aspectOverride = None # Camera frame aspect (Y/X), set for the camera view in Blender 5.3+

        self.shiftx   = 0.0
        self.shifty   = 0.0
        self.offsetx  = 0.0
        self.offsety  = 0.0

        self.sensorX = DEFAULT_SENSOR_WIDTH
        self.sensorY = DEFAULT_SENSOR_WIDTH
        self.sensorFit = 'AUTO'

        self.clip_start = 0.1
        self.clip_end = 100.0


    def setFromObject(self, cameraObj: bpy.types.Object):
        """ Set params from a camera-like object in the scene """
        self._setDefaultParams()
        if not cameraObj:
            return

        if cameraObj.type == "CAMERA":
            camera: bpy.types.Camera = cameraObj.data

            self.isOrtho = isOrthographicCamera(camera)
            self.orthoScale = camera.ortho_scale if self.isOrtho else 1

            self.shiftx = camera.shift_x
            self.shifty = camera.shift_y

            self.sensorX = camera.sensor_width
            self.sensorY = camera.sensor_height
            self.sensorFit = str(camera.sensor_fit)

            self.clip_start = camera.clip_start
            self.clip_end = camera.clip_end

            settingsCamera = cameraObj.data.vray.SettingsCamera

            if settingsCamera.override_camera_settings and settingsCamera.override_fov:
                if settingsCamera.fov >= math.pi:
                    # Blender does not support camera angles > 180 degrees.
                    # Set focal distance to a negative value. This will cause the FOV
                    # to be negative and to not override the FOV for the render view
                    # with a value computed from the focal distance.
                    self.lens = -1.0
                else:
                    self.lens = focalDist(settingsCamera.fov, getCameraSensorSize(self.sensorFit, self.sensorX, self.sensorY))
            else:
                # In case FOV is not overridden, Blender has already computed the focal distance for us
                self.lens = camera.lens
            return

        if (cameraObj.type == "LIGHT") and hasattr(cameraObj.data, "vray"):
            match cameraObj.data.type:
                case 'SPOT':
                    light: bpy.types.SpotLight = cameraObj.data
                    self.lens = 16.0 / math.tan(light.spot_size * 0.5)
                # The following adjustments to the focal length have been determined empirically.
                # TODO: Find where those values are set in Blender code and add a reference.
                case 'POINT':
                    self.lens = DEFAULT_LENS_FOCAL_LENGTH - 14
                case 'AREA':
                    self.lens = DEFAULT_LENS_FOCAL_LENGTH + 3.5
                case 'SUN':
                    self.lens = DEFAULT_LENS_FOCAL_LENGTH + 3.5
                case _:
                    debug.printWarning(f"Unknown light type: {cameraObj.data.type}")


    def setFromView3d(self, dg: bpy.types.Depsgraph, v3d: bpy.types.SpaceView3D, rv3d: bpy.types.RegionView3D):
        """ Set params from a viewport's settings """
        self._setDefaultParams()
        self.lens = v3d.lens
        self.clip_start = v3d.clip_start
        self.clip_end = v3d.clip_end

        if rv3d.view_perspective == 'CAMERA':
            camObj = dg.id_eval_get(v3d.camera)
            self.setFromObject(camObj)

            self.zoom = screenView3dZoomToFac(rv3d.view_camera_zoom)

            self.offsetx = 2.0 * rv3d.view_camera_offset[0] * self.zoom
            self.offsety = 2.0 * rv3d.view_camera_offset[1] * self.zoom

            self.shiftx *= self.zoom
            self.shifty *= self.zoom

            self.zoom = CAMERA_PARAM_ZOOM_INIT_CAMOB / self.zoom

            if bpy.app.version >= (5, 3, 0):
                # Blender 5.3 fits the camera frame into the viewport with the render aspect
                r = dg.scene_eval.render
                self.aspectOverride = (r.resolution_y * r.pixel_aspect_y) / (r.resolution_x * r.pixel_aspect_x)
            return

        if rv3d.view_perspective == 'ORTHO':
            sensorSize = getCameraSensorSize(self.sensorFit, self.sensorX, self.sensorY)
            self.clip_end *= 0.5
            self.clip_start = self.clip_end

            self.isOrtho = True
            self.orthoScale = rv3d.view_distance * sensorSize / v3d.lens

            self.zoom = CAMERA_PARAM_ZOOM_INIT_PERSP
            return

        # Perspective camera
        self.zoom = CAMERA_PARAM_ZOOM_INIT_PERSP


    def computeViewplane(self, winX: int, winY: int, aspX: float, aspY: float):
        """ For the camera view, compute the camera view rectangle position in the viewport"""
        viewplane = Rect()
        pixSize, viewFac, sensorSize, dx, dy = 0.0, 0.0, 0.0, 0.0, 0.0

        ycor = aspY / aspX
        frameAspect = self.aspectOverride if self.aspectOverride is not None else (ycor * winY) / winX
        frameX = min(winX, (ycor * winY) / frameAspect) # The camera frame fitted into the window

        if self.isOrtho:
            # Orthographic camera
            # scale == 1.0 means exact 1 to 1 mapping
            pixSize = self.orthoScale
        else:
            # Perspective camera
            sensorSize = getCameraSensorSize(self.sensorFit, self.sensorX, self.sensorY)
            pixSize = (sensorSize * self.clip_start) / self.lens

        # Determine sensor fit and compute the pixel size of the viewplane. The choice
        # of H or V direction for the pixel size depends on the aspect ratio of the camera frame
        sensorFit = getCameraSensorFit(self.sensorFit, 1.0, frameAspect)
        viewFac = frameX if sensorFit == 'HORIZONTAL' else frameX * frameAspect
        pixSize /= viewFac
        # Extra zoom factor
        pixSize *= self.zoom

        # Compute viewplane coordinates centered around (0,0)
        viewplane.xmin = -0.5 * float(winX)
        viewplane.ymin = -0.5 * ycor * float(winY)
        viewplane.xmax = 0.5 * float(winX)
        viewplane.ymax = 0.5 * ycor * float(winY)

        # Compute lens shift and offset deltas
        dx = self.shiftx * viewFac + winX * self.offsetx
        dy = self.shifty * viewFac - winY * self.offsety # The Y axis in V-Ray is opposite to Blender's, so flip the offset direction.

        viewplane.xmin += dx
        viewplane.ymin += dy
        viewplane.xmax += dx
        viewplane.ymax += dy

        # Translate sizes from normalized to pixels
        viewplane.xmin *= pixSize
        viewplane.xmax *= pixSize
        viewplane.ymin *= pixSize
        viewplane.ymax *= pixSize

        return viewplane



#########################################################
########## FREE FUNCTIONS
#########################################################


# The comment below was copied verbatim from Blender source:
#   ---
#   Magic zoom calculation, no idea what it signifies, if you find out, tell me! -zr
#
#   Simple, its magic dude! Well, to be honest,
#   this gives a natural feeling zooming with multiple keypad presses (ton). */

def screenView3dZoomToFac(cameraZoom):
    return math.pow((M_SQRT2 + cameraZoom / 50.0), 2.0) / 4.0


def getCameraSensorSize(sensorFit: str, sensorX: float, sensorY: float):
    return sensorY if sensorFit == 'VERTICAL' else sensorX


def getCameraSensorFit(sensorFit: str, sizeX: float, sizeY: float):
    if sensorFit == 'AUTO':
        return 'HORIZONTAL' if sizeX >= sizeY else 'VERTICAL'

    return sensorFit


def fov(sensorSize: float, focalDist: float):
    return 2.0 * math.atan((0.5 * sensorSize) / focalDist)


def focalDist(fov: float, sensorSize: float):
    return sensorSize / (2 * math.tan(fov / 2))


# Return render border as Rect
def getView3dRenderBorder(v3d: bpy.types.SpaceView3D):
    return Rect(v3d.render_border_min_x, v3d.render_border_max_x, v3d.render_border_min_y, v3d.render_border_max_y)

# Return border as Rect
def getRenderSettingsBorder(rs: bpy.types.RenderSettings):
    return Rect(rs.border_min_x, rs.border_max_x, rs.border_min_y, rs.border_max_y)


def isPhysicalCamera(obj):
    if blender_utils.isCamera(obj):
        camera: bpy.types.Camera = obj.data
        return camera.vray.CameraPhysical.use

    return False


def isDomeCamera(obj):
    if blender_utils.isCamera(obj):
        camera: bpy.types.Camera = obj.data
        return camera.vray.CameraDome.use

    return False


def isOrthographicCamera(camera: bpy.types.Camera):
    settingsCamera = camera.vray.SettingsCamera
    return (camera.type == 'ORTHO') or (settingsCamera.override_camera_settings and settingsCamera.type == CAM_TYPE_ORTHOGONAL )


def isSameCamera(camera1: bpy.types.Object, camera2: bpy.types.Object):
    return (camera1 is not None) and (camera2 is not None) and (camera1.name_full == camera2.name_full)


def getPhysicalCamera(obj):
    return obj.data.vray.CameraPhysical if blender_utils.isCamera(obj) else None


def aspectCorrectForFovOrtho(vp: ViewParams):
    """ Blender's angle and ortho_scale run along the image side the sensor fit picks,
        V-Ray's fov and orthographic width along the image width. """
    aspect = float(vp.renderSize.w) / float(vp.renderSize.h)
    if getCameraSensorFit(vp.cameraParams.sensorFit, aspect, 1.0) == 'VERTICAL':
        vp.renderView.fov = 2.0 * math.atan(math.tan(vp.renderView.fov / 2.0) * aspect)
        vp.renderView.ortho_width  *= aspect


def correctFovForAspectOnImport(fov: float, aspect: float, sensorFit: str) -> float:
    """ Inverse of aspectCorrectForFovOrtho(): turn a V-Ray horizontal fov into the Blender
        angle of a camera with this sensor fit. """
    if getCameraSensorFit(sensorFit, aspect, 1.0) == 'VERTICAL':
        return 2.0 * math.atan(math.tan(fov / 2.0) / aspect)
    return fov


def setRegionBorder(vp: ViewParams, borderRect: Rect):
    vp.regionStart.w = int(borderRect.xmin * vp.viewportW)
    # Coordinate system origin is bottom-left
    vp.regionStart.h = vp.viewportH * (1.0 - borderRect.ymax)

    vp.regionSize.w = int(borderRect.width() * vp.viewportW)
    vp.regionSize.h = int(borderRect.height() * vp.viewportH)
    vp.crop = True

def _resolutionLimitedByCE(resolutionX: int, resolutionY: int) -> bool:
    if vray.isCommunityEdition():
        return resolutionX > MAX_CE_REGION_DIMENSION or resolutionY > MAX_CE_REGION_DIMENSION
    return False

def sceneResolutionLimitedByCE(scene: bpy.types.Scene, printWarning: bool = True) -> bool:
    """ Check if the scene resolution is limited by Community Edition """
    resolutionPercentage = scene.render.resolution_percentage / 100

    resolutionX = int(scene.render.resolution_x*resolutionPercentage)
    resolutionY = int(scene.render.resolution_y*resolutionPercentage)

    if _resolutionLimitedByCE(resolutionX, resolutionY):
        if printWarning:
            warningMsg = f'Resolution is limited by Community Edition to {MAX_CE_REGION_DIMENSION}x{MAX_CE_REGION_DIMENSION}'
            vray.logVfbMessage(int(debug.VfbMessageLevel.MessageWarning), warningMsg)
            debug.report('WARNING', warningMsg)
        return True

    return False

def applyCEResolutionLimits(width: int, height: int) -> tuple[int, int]:
    """ Apply Community Edition resolution limits to the region dimensions """
    if _resolutionLimitedByCE(width, height):
        scale = MAX_CE_REGION_DIMENSION / max(width, height)
        return (round(width * scale), round(height * scale))
    return (width, height)

def applyCEResolutionLimitsSize(size: Size) -> Size:
    """ Apply Community Edition resolution limits to the region dimensions """
    return Size(*applyCEResolutionLimits(size.w, size.h))

def getRegionWidth(region: bpy.types.Region) -> int:
    """Return region width with applied Community Edition resolution limits"""
    return applyCEResolutionLimits(region.width, region.height)[0]

def getRegionHeight(region: bpy.types.Region) -> int:
    """Return region height with applied Community Edition resolution limits"""
    return applyCEResolutionLimits(region.width, region.height)[1]


def getCameraDofDistance(cameraObj: bpy.types.Object):
    camera: bpy.types.Camera = cameraObj.data
    dofObject = camera.dof.focus_object
    if not dofObject:
        return camera.dof.focus_distance

    focusTm = dofObject.matrix_world
    if dofObject.pose and (bone := dofObject.pose.bones.get(camera.dof.focus_subtarget)):
        focusTm = focusTm @ bone.matrix
    viewDir = cameraObj.matrix_world.col[2].xyz.normalized()
    return max(abs(viewDir.dot(cameraObj.matrix_world.translation - focusTm.translation)), 1e-5)


def hasRenderSizeChanged(prev: ViewParams, curr: ViewParams):
    return (
        not prev.renderSize.isEqualTo(curr.renderSize)
        or not prev.regionStart.isEqualTo(curr.regionStart)
        or not prev.regionSize.isEqualTo(curr.regionSize)
    )

def getStereoscopicSizeMult(vrayScene):
    stereo = vrayScene.VRayStereoscopicSettings
    if stereo.use and (int(stereo.view) == StereoViewMode.Both):
        if int(stereo.output_layout) == StereoOutputLayout.Horizontal:
            return Size(2, 1)
        else:
            return Size(1, 2)

    return Size(1, 1)


def fixLookThroughObjectCameraZFight(tmObject: Matrix):
    """ Move an object a small amount along its 'forward' axis to avoid z-fight with
        objects positioned at the same place.

        Returns:
        The calculated transform for the camera.
    """

    EPSILON = 0.00001 # 1/100 mm

    forwardVec  = tmObject.inverted().normalized().row[2]
    forwardVec *= EPSILON

    tmObject[0][3] -= forwardVec.x
    tmObject[1][3] -= forwardVec.y
    tmObject[2][3] -= forwardVec.z

    return tmObject


def fixOverrideCameraType():
    """ This function is called from the onDepsgraphPre event. It keeps in sync
        Blender and V-Ray camera type selections.
    """
    if (camera := bpy.context.scene.camera) and blender_utils.isCamera(camera):
        # Orthographic camera mode should always be either ON or OFF for BOTH Blender camera
        # and V-Ray Camera Override in order for the object selection outline to be correct.
        # Keep them in sync.
        if camera.data.type == 'ORTHO':
            # Set to Orthogonal, but check if the type will change, otherwise we might
            # get stuck in a infinite loop updating camera stuff and will also be refreshing
            # IPR with every mouse click when ortho camera is used.
            if camera.data.vray.SettingsCamera.type != CAM_TYPE_ORTHOGONAL:
                camera.data.vray.SettingsCamera.type = CAM_TYPE_ORTHOGONAL
        elif camera.data.vray.SettingsCamera.type == CAM_TYPE_ORTHOGONAL:
            # Set to Standard
            camera.data.vray.SettingsCamera.type = CAM_TYPE_STANDARD


def camObjUsesMotionBlur(cameraObj: bpy.types.Object, settingsMotionBlur):
    if blender_utils.isCamera(cameraObj):
        camera: bpy.types.Camera = cameraObj.data
        physCamera = camera.vray.CameraPhysical
        return physCamera.use_moblur if physCamera.use else settingsMotionBlur.on

    return False

# Shutter interval used when motion data is exported without rendering motion blur, e.g. for the
# Velocity render element.
VELOCITY_MB_INTERVAL_CENTER = 0.5
VELOCITY_MB_DURATION = 1.0

def getMBlurIntCenterAndDuration(camera: bpy.types.Camera, commonSettings):
    """ Get the duration and interval center for motion blur from the camera object """

    mbSettings = commonSettings.scene.vray.SettingsMotionBlur

    mbDuration = mbSettings.duration
    intervalCenter = mbSettings.interval_center

    vrayCamera = camera.vray
    physCamera = vrayCamera.CameraPhysical

    if physCamera.use:
        cameraType = int(physCamera.type)

        frameDuration = 1.0 / commonSettings.animation.fps

        rollingShutterMode = physCamera.rolling_shutter_mode
        rollingShutterDuration = 0 if rollingShutterMode == '0' else 1.0 / (physCamera.rolling_shutter_duration * frameDuration)

        match cameraType:
            case PhysicalCameraType.Still:
                mbDuration = 1.0 / (physCamera.shutter_speed * frameDuration) + rollingShutterDuration
                intervalCenter = mbDuration * 0.5
            case PhysicalCameraType.Cinematic:
                mbDuration =  physCamera.shutter_angle / math.radians(360.0) + rollingShutterDuration
                intervalCenter = (physCamera.shutter_offset / math.radians(360.0)) + mbDuration * 0.5
            case PhysicalCameraType.Video:
                mbDuration = 1.0 + physCamera.latency / frameDuration + rollingShutterDuration
                intervalCenter = -mbDuration * 0.5
            case _:
                assert False, f"Unknown physical camera type: {cameraType}"

    return intervalCenter, mbDuration


def renderCamerasHaveSameType(forceAnimationMode: str):
    """ Check if all cameras marked in the render range have the same type """

    scene = bpy.context.scene

    # If not in animation mode, there is only one camera for rendering.
    if forceAnimationMode == 'AUTO':
        isAnimation = scene.vray.Exporter.animation_mode == 'ANIMATION'
    else:
        isAnimation = (forceAnimationMode == 'ANIMATION')

    if not isAnimation:
        return True

    frameStart = scene.frame_start
    frameEnd = scene.frame_end
    prevType = None

    for marker in sorted(scene.timeline_markers, key=lambda m: m.frame, reverse=True):
        if marker.frame > frameEnd:
            continue
        if not marker.camera:
            continue

        vrayCamera = marker.camera.data.vray
        camType = ("Physical" if vrayCamera.use_physical else "Dome" if vrayCamera.use_dome else "Default")

        if prevType and camType != prevType:
            debug.reportError(f"Can't have '{camType}' and '{prevType}' cameras marked in the render range.")
            return  False

        prevType = camType

        if marker.frame < frameStart:
            break
    return True