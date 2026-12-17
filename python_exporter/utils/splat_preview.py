# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Viewport preview for V-Ray Gaussian splat objects.

    A Gaussian splat is represented by an Empty object with obj.vray.isVRayGaussian == True. Its
    render parameters and its viewport-preview parameters (preview_type, preview_point_count/radius,
    preview_auto_radius) all live on obj.vray.GeomGaussians; the preview_* ones are 'derived' and
    are never exported to V-Ray, which reads the .ply directly.

    The preview is modeled on the V-Ray for C4D 'Preview' group:
      - Disabled / Bounding Box / Limited Point Cloud / Unlimited Point Cloud
      - per-point colors (average color of each Gaussian)
      - point radius, either a fixed pixel size or an automatic one derived from the spacing
        between the points being drawn
      - the preview honors the splat's flip_axis and scale so it matches the render

    The preview points are *derived* data (like the V-Ray Proxy preview): vray_tools.vray_splat
    generates them from the .ply via the 'vraytools' utility; this module caches them in memory
    (keyed by file path), builds the GPU batches and draws them. Nothing is stored in the .blend.
"""

import math
import os

import bpy
import gpu
import numpy as np
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector, kdtree

from vray_blender.lib import blender_utils, draw_utils
from vray_blender.vray_tools import vray_splat


# Largest point size, in pixels, we will ever request (safety clamp).
_MAX_POINT_PIXELS = 64.0

# Pixels per unit of preview_point_radius when auto radius is off.
_BASE_POINT_PX = 4.0

# How many points to measure when estimating the cloud's inter-point spacing.
_SPACING_SAMPLES = 2000

# How many spacings wide an automatically sized point is drawn. Points that just touch leave
# gaps wherever the spacing varies, so they are overlapped a little to read as a surface.
_POINT_OVERLAP = 2.0

# Smallest distance, in pixels, at which a click still hits a preview point or bounding box edge.
_PICK_RADIUS_PX = 5.0

# GeomGaussians.preview_type enum values (see GeomGaussians.custom.json).
_PREVIEW_DISABLED  = '0'
_PREVIEW_BBOX      = '1'
_PREVIEW_LIMITED   = '2'
_PREVIEW_UNLIMITED = '3'

# filePath -> {'coords': (N,3) float32, 'colors': (N,4) float32, 'bbox': (Vector, Vector),
# 'primitives': int} or None.
_previewData: dict[str, dict | None] = {}

# (filePath, count) -> (coords, colors, inter-point spacing) of up to `count` subsampled preview
# points, or None if the model has fewer than two points.
_pointSamples: dict = {}

# (filePath, count) -> GPU batch of the points in _pointSamples, or None if there is nothing to draw.
_previewBatches: dict = {}

# Points are sized in world space, so the shader has to divide by the clip-space w; the builtin
# POINT_FLAT_COLOR takes a uniform pixel size only. Built on first draw (needs a GPU context).
_pointShader = None

# Scene session_uid -> names of the Gaussian splat objects in the scene. A scene missing here is
# walked again on its next draw.
_splatObjectNames: dict[int, set[str]] = {}

# The frame of the last depsgraph update, to tell a frame change from other scene updates.
_lastFrame = None

_drawHandler = None

# Local indices of the 12 bounding-box edges, for the corner ordering produced by _bboxCorners.
_BBOX_EDGES = ((0, 1), (2, 3), (4, 5), (6, 7), (0, 2), (1, 3), (4, 6), (5, 7), (0, 4), (1, 5), (2, 6), (3, 7))


def _getPointShader():
    """ Shader drawing each point at a world-space radius.

        'worldSizeFactor' folds the radius and the projection scale into a single number, so the
        per-vertex work is one divide by the clip-space w - the point's own view depth. A point
        therefore keeps a fixed size *in the scene* and foreshortens with distance, instead of the
        whole cloud sharing one pixel size derived from the camera. Setting 'worldSizeFactor' to 0
        selects the fixed 'pixelSize' instead (manual radius).

        w is 1 under an orthographic view, so the same expression covers both projections.
    """
    global _pointShader
    if _pointShader is None:
        iface = gpu.types.GPUStageInterfaceInfo("vray_splat_point_iface")
        iface.flat('VEC4', "finalColor")

        info = gpu.types.GPUShaderCreateInfo()
        info.push_constant('MAT4', "ModelViewProjectionMatrix")
        info.push_constant('FLOAT', "worldSizeFactor")
        info.push_constant('FLOAT', "pixelSize")
        info.vertex_in(0, 'VEC3', "pos")
        info.vertex_in(1, 'VEC4', "color")
        info.vertex_out(iface)
        info.fragment_out(0, 'VEC4', "fragColor")
        info.vertex_source(
            "void main()"
            "{"
            "  vec4 clipPos = ModelViewProjectionMatrix * vec4(pos, 1.0f);"
            "  gl_Position = clipPos;"
            "  float size = (worldSizeFactor > 0.0f) ? worldSizeFactor / max(clipPos.w, 1e-4f) : pixelSize;"
            f"  gl_PointSize = clamp(size, 1.0f, {_MAX_POINT_PIXELS}f);"
            "  finalColor = color;"
            "}"
        )
        info.fragment_source(
            "void main()"
            "{"
            "  fragColor = finalColor;"
            "}"
        )
        _pointShader = gpu.shader.create_from_info(info)
    return _pointShader


def _pointSpacing(coords) -> float:
    """ Median distance between neighbouring points, in the model's own units.

        This is the cloud's actual density, which is what an automatic point radius wants: it does
        not depend on the camera, so the drawn size can never jump as the view moves. Sampling a
        fixed number of points keeps the cost flat (~0.1s for a 100k-point cloud) and it is paid
        once per cached batch.
    """
    kd = kdtree.KDTree(coords.shape[0])
    for i, co in enumerate(coords):
        kd.insert(co, i)
    kd.balance()

    step = max(1, coords.shape[0] // _SPACING_SAMPLES)
    # find_n's first hit is the query point itself, so the neighbour is the second.
    return float(np.median([kd.find_n(co, 2)[1][2] for co in coords[::step]]))


def _getPreviewData(filePath: str):
    if filePath not in _previewData:
        # NOTE: This runs the vraytools utility synchronously, which may briefly stall the
        # viewport the first time a splat is shown (or after a .blend reload). The result is
        # cached, so the cost is paid only once per file path.
        _previewData[filePath] = vray_splat.loadVRaySplatPreview(filePath)
    return _previewData[filePath]


def _dropOtherCounts(cache: dict, filePath: str, count: int):
    """ Drop the entries of a (filePath, count) keyed cache built for other counts of filePath.

        At most one entry is kept per file path. Otherwise dragging the preview_point_count
        slider (a different `count` on every redraw) would accumulate a fresh, never-revisited
        entry per intermediate value for the whole session.
    """
    for key in [k for k in cache if k[0] == filePath and k[1] != count]:
        del cache[key]


def _dropPointCaches(filePath: str):
    """ Release the point samples and GPU batches built for a file path. """
    for cache in (_pointSamples, _previewBatches):
        for key in [k for k in cache if k[0] == filePath]:
            del cache[key]


def _getPointSamples(filePath: str, count: int):
    """ Return the cached (coords, colors, inter-point spacing) of up to `count` (subsampled)
        preview points, or None. The spacing is measured on the sampled points, so thinning the
        preview widens it and the points grow to match.
    """
    key = (filePath, count)
    if key in _pointSamples:
        return _pointSamples[key]

    _dropOtherCounts(_pointSamples, filePath, count)

    data = _getPreviewData(filePath)
    if not data or data['coords'].shape[0] < 2:
        _pointSamples[key] = None
        return None

    coords = data['coords']
    colors = data['colors']
    total = coords.shape[0]
    if 0 < count < total:
        # Ceil (not floor) so the sample spans the whole cloud: floor gives step == 1 for
        # count <= total < 2*count, which would take a contiguous prefix (one side of the model).
        step = max(1, math.ceil(total / count))
        coords = np.ascontiguousarray(coords[::step][:count])
        colors = np.ascontiguousarray(colors[::step][:count])

    _pointSamples[key] = (coords, colors, _pointSpacing(coords))
    return _pointSamples[key]


def _getPointsBatch(filePath: str, count: int):
    """ Return the cached GPU points batch of _getPointSamples(filePath, count), or None. """
    key = (filePath, count)
    if key in _previewBatches:
        return _previewBatches[key]

    _dropOtherCounts(_previewBatches, filePath, count)

    batch = None
    if samples := _getPointSamples(filePath, count):
        coords, colors, _spacing = samples
        batch = batch_for_shader(_getPointShader(), 'POINTS', {"pos": coords, "color": colors})
    _previewBatches[key] = batch
    return batch


def _drawnPointCount(gg, total: int) -> int:
    """ How many of the model's `total` preview points are drawn in the splat's preview mode. """
    return total if gg.preview_type == _PREVIEW_UNLIMITED else min(gg.preview_point_count, total)


def getSplatFile(obj: bpy.types.Object) -> str:
    """ Return the absolute .ply path configured on a Gaussian splat object. """
    filePath = obj.vray.GeomGaussians.file
    return bpy.path.abspath(filePath) if filePath else ""


def _hideEmpty(obj: bpy.types.Object):
    """ Keep the splat's Empty out of sight: the splat is shown by its preview and selected by
        clicking it (see utils.splat_select). An Empty cannot be hidden on its own, so it is drawn
        as plain axes of the smallest size.
    """
    obj.empty_display_type = 'PLAIN_AXES'
    obj.empty_display_size = obj.bl_rna.properties['empty_display_size'].hard_min


def loadPreview(obj: bpy.types.Object):
    """ Generate and cache the preview points for a splat object's file and store the model's
        bounding box on the splat. Returns an error message on failure (None on success). Safe
        to call outside of a draw context.
    """
    _hideEmpty(obj)

    filePath = getSplatFile(obj)
    if not filePath:
        return "No Gaussian splat file set"

    data = vray_splat.loadVRaySplatPreview(filePath)
    _previewData[filePath] = data
    # Drop any points sampled for the previous content of this file path.
    _dropPointCaches(filePath)

    if data is None:
        return f"Can't load the Gaussian splat preview - the file format of '{os.path.basename(filePath)}' is not supported"

    if (bbox := data['bbox']) is not None:
        gg = obj.vray.GeomGaussians
        gg.bbox_min, gg.bbox_max = bbox
    return None


def _storedBBox(gg):
    """ The (min, max) bounding box stored by loadPreview, or None if none was stored. """
    bbMin, bbMax = Vector(gg.bbox_min), Vector(gg.bbox_max)
    return (bbMin, bbMax) if bbMin != bbMax else None


def _gaussianTransform(obj: bpy.types.Object) -> Matrix:
    """ The transform V-Ray renders the model with: the splat's Node transform followed by the
        flip_axis rotation and scale applied by GeomGaussians. """
    return obj.matrix_world @ vray_splat.getModelTransform(obj.vray.GeomGaussians)


def _footprintSizeFactor(transform: Matrix, spacing: float, projScale: float, regionHeight: int) -> float:
    """ The pixel size, times the clip-space w, of a point covering _POINT_OVERLAP spacings, so
        that the points read as a surface. projScale is element [1][1] of the view's projection
        matrix.
    """
    # The spacing is in the model's own units; the transform carries it into the scene.
    worldSpacing = spacing * sum(transform.col[i].to_3d().length for i in range(3)) / 3.0
    # Clip space spans [-1, 1] over the region height, so a length L at depth w covers
    # L * projScale * (height / 2) / w pixels. The shader supplies the division by w.
    return worldSpacing * _POINT_OVERLAP * projScale * (regionHeight / 2.0)


def _computeSizeUniforms(obj: bpy.types.Object, transform: Matrix, spacing: float,
                         projScale: float, regionHeight: int):
    """ The (worldSizeFactor, pixelSize) pair for _getPointShader.
        - Auto radius: each point is drawn a fixed multiple of the spacing between the points
          being drawn, so the cloud reads as a surface at every zoom level and thinning it with
          preview_point_count widens the points to compensate (preview_point_radius fine-tunes it).
        - Manual: preview_point_radius scaled to a fixed pixel size.
    """
    gg = obj.vray.GeomGaussians
    radius = gg.preview_point_radius

    if not gg.preview_auto_radius or spacing <= 0.0 or regionHeight <= 0:
        return 0.0, radius * _BASE_POINT_PX

    return _footprintSizeFactor(transform, spacing, projScale, regionHeight) * radius, 0.0


def _viewerInModel(transform: Matrix, viewMatrix: Matrix, projMatrix: Matrix) -> Vector:
    """ The viewer in the model space of 'transform', in homogeneous coordinates: the eye point
        (w = 1) of a perspective view, the direction towards the viewer (w = 0) of an
        orthographic one.
    """
    viewInv = viewMatrix.inverted()
    isPerspective = projMatrix[3][3] == 0.0
    viewer = viewInv.col[3] if isPerspective else viewInv.col[2]
    return transform.inverted_safe() @ viewer


def _splitBoxEdges(bbox, viewer: Vector):
    """ Split _BBOX_EDGES into (front, back) edges. An edge is at the back when neither of its
        two faces faces the viewer, as returned by _viewerInModel.
    """
    bbMin, bbMax = bbox

    def facesViewer(axis: int, atMax: int) -> bool:
        if atMax:
            return viewer[axis] - bbMax[axis] * viewer.w > 0.0
        return bbMin[axis] * viewer.w - viewer[axis] > 0.0

    front, back = [], []
    for a, b in _BBOX_EDGES:
        # Bit (2 - axis) of a corner index tells whether the corner is at the box min or max along
        # that axis (see _bboxCorners). The faces of an edge are along the axes it does not span.
        faces = [(axis, (a >> (2 - axis)) & 1) for axis in range(3) if not ((a ^ b) >> (2 - axis)) & 1]
        (front if any(facesViewer(*face) for face in faces) else back).append((a, b))
    return front, back


def _bboxCorners(bbox) -> list[Vector]:
    """ The 8 corners of the bounding box. Bit 2 / 1 / 0 of a corner index selects bbMax over
        bbMin along x / y / z.
    """
    bbMin, bbMax = bbox
    return [Vector((x, y, z)) for x in (bbMin.x, bbMax.x) for y in (bbMin.y, bbMax.y) for z in (bbMin.z, bbMax.z)]


def _drawBoundingBox(obj: bpy.types.Object, transform: Matrix, bbox, edges, depthTest=False):
    """ Draw the given edges (pairs of corner indices, as in _BBOX_EDGES) of the bounding box,
        hidden by the depth buffer when 'depthTest' is set.
    """
    if not edges:
        return

    corners = _bboxCorners(bbox)
    coords = [corners[i] for edge in edges for i in edge]

    theme = bpy.context.preferences.themes[0].view_3d
    if obj == bpy.context.active_object:
        color = (*theme.object_active, 1.0)
    elif obj.select_get():
        color = (*theme.object_selected, 1.0)
    else:
        color = (*theme.wire, 1.0)

    shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    batch = batch_for_shader(shader, 'LINES', {"pos": coords})

    prevDepthTest = gpu.state.depth_test_get()
    if depthTest:
        gpu.state.depth_test_set('LESS_EQUAL')
    gpu.matrix.push()
    gpu.matrix.multiply_matrix(transform)
    shader.bind()
    shader.uniform_float("color", color)
    batch.draw(shader)
    gpu.matrix.pop()
    gpu.state.depth_test_set(prevDepthTest)


def isXRay(shading: bpy.types.View3DShading) -> bool:
    if shading.type == 'WIREFRAME':
        return shading.show_xray_wireframe
    return shading.type == 'SOLID' and shading.show_xray


def _backEdgesHidden(space3d: bpy.types.SpaceView3D) -> bool:
    """ Wireframe shading without X-ray hides the wires at the back of the objects, so the box
        is drawn without its back edges, like the wires of a solid box.
    """
    return space3d.shading.type == 'WIREFRAME' and not isXRay(space3d.shading)


def _boxDrawn(space3d: bpy.types.SpaceView3D, obj: bpy.types.Object) -> bool:
    """ The bounding box is shown for a selected splat, and always in the Bounding Box preview
        and in wireframe shading, where it is all that is drawn of the splat.
    """
    gg = obj.vray.GeomGaussians
    return space3d.overlay.show_overlays and (obj.select_get()
                                              or gg.preview_type == _PREVIEW_BBOX
                                              or space3d.shading.type == 'WIREFRAME')


def _pointsDrawn(space3d: bpy.types.SpaceView3D, gg) -> bool:
    return space3d.shading.type == 'SOLID' and gg.preview_type in (_PREVIEW_LIMITED, _PREVIEW_UNLIMITED)


def _isRenderedByVRay(context: bpy.types.Context, space3d: bpy.types.SpaceView3D) -> bool:
    """ True when space3d shows the V-Ray viewport render, which draws the splats themselves. """
    from vray_blender.lib.engine_utils import pollEngine
    return space3d.shading.type == 'RENDERED' and pollEngine(context)


def _sceneSplats(scene: bpy.types.Scene) -> list[bpy.types.Object]:
    """ The Gaussian splat objects of the scene. The scene is walked only when its splats are not
        cached or a cached name no longer belongs to a splat, e.g. after a rename.
    """
    if (names := _splatObjectNames.get(scene.session_uid)) is not None:
        objs = [bpy.data.objects.get(name) for name in names]
        if all(obj and obj.vray.isVRayGaussian for obj in objs):
            return objs

    objs = [obj for obj in scene.objects if obj.vray.isVRayGaussian]
    _splatObjectNames[scene.session_uid] = {obj.name for obj in objs}
    return objs


def _previewedSplats(context: bpy.types.Context, space3d: bpy.types.SpaceView3D, withDisabled=False,
                     mayLoad=None):
    """ Yield (obj, filePath, preview data, model->world transform) for every Gaussian splat
        with a viewport preview in space3d, and also for the ones with a Disabled preview when
        'withDisabled' is set. Shared by the drawing and the picking, so that exactly what is
        drawn can be clicked.

        Loading the preview data of a file runs vraytools. When 'mayLoad' is given, a splat whose
        data is not loaded yet is skipped if mayLoad(obj) is False.
    """
    # Don't draw the preview while editing another object.
    if context.active_object and context.active_object.mode != 'OBJECT':
        return

    for obj in _sceneSplats(context.scene):
        if not obj.visible_get():
            continue

        if obj.vray.GeomGaussians.preview_type == _PREVIEW_DISABLED and not withDisabled:
            continue

        if space3d.local_view and not obj.local_view_get(space3d):
            continue

        filePath = getSplatFile(obj)
        if not filePath:
            continue

        if mayLoad and filePath not in _previewData and not mayLoad(obj):
            continue

        data = _getPreviewData(filePath)
        if not data or data['bbox'] is None:
            continue

        yield obj, filePath, data, _gaussianTransform(obj)


def _drawPoints(transform: Matrix, batch, worldSizeFactor: float, pixelSize: float, depthOnly=False):
    """ Draw a points batch with the given _getPointShader uniforms, into the depth buffer only
        when 'depthOnly' is set.
    """
    pointShader = _getPointShader()

    prevDepthTest = gpu.state.depth_test_get()
    gpu.state.depth_test_set('LESS_EQUAL')
    if depthOnly:
        gpu.state.color_mask_set(False, False, False, False)
    gpu.state.program_point_size_set(True)   # honor gl_PointSize written by the shader
    gpu.matrix.push()
    gpu.matrix.multiply_matrix(transform)
    pointShader.bind()
    pointShader.uniform_float("worldSizeFactor", worldSizeFactor)
    pointShader.uniform_float("pixelSize", pixelSize)
    batch.draw(pointShader)
    gpu.matrix.pop()
    gpu.state.program_point_size_set(False)
    if depthOnly:
        gpu.state.color_mask_set(True, True, True, True)
    gpu.state.depth_test_set(prevDepthTest)


def drawSplatPreview():
    """ Draw the viewport preview for all Gaussian splat objects: the bounding box in every
        shading mode (see _boxDrawn), the point cloud in solid shading only. The splat, drawn by
        its points or by the V-Ray viewport render, hides the back edges of its own bounding box;
        the other edges are drawn over it. Meshes in front hide the edges, except in X-ray. In
        wireframe shading without X-ray the back edges are not drawn (see _backEdgesHidden).
    """
    space3d = bpy.context.space_data
    if not isinstance(space3d, bpy.types.SpaceView3D):
        return

    region = bpy.context.region
    regionHeight = region.height if region else 0
    viewMatrix = gpu.matrix.get_model_view_matrix()
    projMatrix = gpu.matrix.get_projection_matrix()
    projScale = projMatrix[1][1]
    rendered = _isRenderedByVRay(bpy.context, space3d)
    # The depth buffer holds the scene meshes even in X-ray, where they are drawn see-through.
    meshesHide = not isXRay(space3d.shading)

    for obj, filePath, data, transform in _previewedSplats(bpy.context, space3d):
        gg = obj.vray.GeomGaussians
        count = _drawnPointCount(gg, data['coords'].shape[0])
        pointsDrawn = _pointsDrawn(space3d, gg)
        boxDrawn = _boxDrawn(space3d, obj)
        renderedSplat = rendered and gg.affect_camera and boxDrawn
        batch = _getPointsBatch(filePath, count) if pointsDrawn or renderedSplat else None
        spacing = _getPointSamples(filePath, count)[2] if batch else 0.0

        frontEdges, backEdges = (), ()
        if boxDrawn:
            frontEdges = _BBOX_EDGES
            if batch or _backEdgesHidden(space3d):
                viewer = _viewerInModel(transform, viewMatrix, projMatrix)
                frontEdges, backEdges = _splitBoxEdges(data['bbox'], viewer)

        if pointsDrawn:
            # Every point lies inside the box, so it is in front of any back edge it covers and
            # simply drawing the points after the back edges hides those.
            _drawBoundingBox(obj, transform, data['bbox'], backEdges, depthTest=meshesHide)
            if batch:
                _drawPoints(transform, batch, *_computeSizeUniforms(obj, transform, spacing, projScale, regionHeight))
            _drawBoundingBox(obj, transform, data['bbox'], frontEdges, depthTest=meshesHide)
        else:
            # Drawn before the depth-only points below, so that only the meshes hide them.
            _drawBoundingBox(obj, transform, data['bbox'], frontEdges, depthTest=meshesHide)
            if batch and backEdges:
                # The V-Ray viewport render draws the splat itself. Its preview points, each covering
                # its share of the model as in pickSplat, are drawn into the depth buffer only, so that
                # the depth test hides the back edges behind them.
                _drawPoints(transform, batch, _footprintSizeFactor(transform, spacing, projScale, regionHeight), 0.0,
                            depthOnly=True)
                _drawBoundingBox(obj, transform, data['bbox'], backEdges, depthTest=True)


def _toRegion(clip: Vector, region: bpy.types.Region) -> Vector:
    return Vector(((clip.x / clip.w * 0.5 + 0.5) * region.width, (clip.y / clip.w * 0.5 + 0.5) * region.height))


def _discRadius(w, worldSizeFactor: float, pixelSize: float, maxPixels: float):
    """ The pick radius, in pixels, of points at clip w (a scalar or an array). The disc size is
        given as for _getPointShader and clamped to maxPixels; the radius is at least
        _PICK_RADIUS_PX.
    """
    size = worldSizeFactor / np.maximum(w, 1e-4) if worldSizeFactor > 0.0 else np.full(np.shape(w), pixelSize)
    return np.maximum(np.clip(size, 1.0, maxPixels) * 0.5, _PICK_RADIUS_PX)


def _pickPoints(coords, transform: Matrix, rv3d: bpy.types.RegionView3D, region: bpy.types.Region,
                mouse: Vector, sizes: tuple):
    """ (clip w, model-space point) of the nearest of the model-space 'coords' whose disc covers
        the mouse, or None. 'sizes' are the arguments of _discRadius after w.
    """
    m = np.array(rv3d.perspective_matrix @ transform, dtype=np.float32)
    w = coords @ m[3, :3] + m[3, 3]
    inFront = w > 1e-6
    safeW = np.where(inFront, w, 1.0)
    sx = ((coords @ m[0, :3] + m[0, 3]) / safeW * 0.5 + 0.5) * region.width
    radius = _discRadius(safeW, *sizes)

    # Cull on x first, so y is computed only for the few remaining candidates.
    candidates = np.flatnonzero(inFront & (np.abs(sx - mouse.x) <= radius))
    if candidates.size == 0:
        return None
    sy = ((coords[candidates] @ m[1, :3] + m[1, 3]) / w[candidates] * 0.5 + 0.5) * region.height
    dist2 = (sx[candidates] - mouse.x) ** 2 + (sy - mouse.y) ** 2
    hits = candidates[dist2 <= radius[candidates] ** 2]
    if hits.size == 0:
        return None

    nearest = hits[np.argmin(w[hits])]
    return float(w[nearest]), Vector(coords[nearest])


def _boxCorners(transform: Matrix, bbox, rv3d: bpy.types.RegionView3D):
    """ The model-space corners of the bounding box and their clip-space positions. """
    corners = _bboxCorners(bbox)
    toClip = rv3d.perspective_matrix @ transform
    return corners, [toClip @ c.to_4d() for c in corners]


def _boxMayCover(clip: list, region: bpy.types.Region, mouse: Vector, sizes: tuple | None = None) -> bool:
    """ False when no point inside the box, picked with the 'sizes' of _pickPoints, can cover the
        mouse. Clip w is affine in the position, so over the box it is smallest at a corner,
        where the discs are largest. Without 'sizes', the points cover _PICK_RADIUS_PX.
    """
    minW = min(c.w for c in clip)
    if minW <= 1e-6:
        # The box reaches behind the viewer, so its projection is unbounded.
        return True

    margin = float(_discRadius(minW, *sizes)) if sizes else _PICK_RADIUS_PX
    points = [_toRegion(c, region) for c in clip]
    return (min(p.x for p in points) - margin <= mouse.x <= max(p.x for p in points) + margin
            and min(p.y for p in points) - margin <= mouse.y <= max(p.y for p in points) + margin)


def _pickBoxEdges(corners: list, clip: list, edges, region: bpy.types.Region, mouse: Vector):
    """ (clip w, model-space point) of the nearest point of the given bounding box edges under the
        mouse, or None. 'corners' and 'clip' are as returned by _boxCorners, 'edges' are pairs of
        corner indices as in _BBOX_EDGES.
    """
    best = None
    for a, b in edges:
        ca, cb = clip[a], clip[b]
        if ca.w <= 1e-6 or cb.w <= 1e-6:
            # The edge crosses the camera plane.
            continue
        pa, pb = _toRegion(ca, region), _toRegion(cb, region)
        edge = pb - pa
        lengthSq = edge.length_squared
        s = 0.0 if lengthSq == 0.0 else min(max((mouse - pa).dot(edge) / lengthSq, 0.0), 1.0)
        if (pa + s * edge - mouse).length > _PICK_RADIUS_PX:
            continue
        # The position s along the projected edge is at t along the edge in 3D.
        t = s * ca.w / (s * ca.w + (1.0 - s) * cb.w)
        w = ca.w + t * (cb.w - ca.w)
        if best is None or w < best[0]:
            best = (w, corners[a].lerp(corners[b], t))
    return best


def pickSplat(context: bpy.types.Context, mouse):
    """ The Gaussian splat nearest to the viewer under the mouse, as (obj, world-space point), or
        None. mouse is in region pixels. A splat is hit by its drawn preview: the points and the
        bounding box edges, while they are shown. In the V-Ray viewport render, where the splat
        itself is drawn, it is also hit by its preview points, each covering its share of the
        model, whether the preview draws them or not.
    """
    space3d, region, rv3d = context.space_data, context.region, context.region_data
    mouse = Vector(mouse)
    projScale = rv3d.window_matrix[1][1]
    rendered = _isRenderedByVRay(context, space3d)

    def mayLoad(obj: bpy.types.Object) -> bool:
        # Only the stored bounding box is known before loading.
        if (bbox := _storedBBox(obj.vray.GeomGaussians)) is None:
            return True
        _corners, clip = _boxCorners(_gaussianTransform(obj), bbox, rv3d)
        return _boxMayCover(clip, region, mouse)

    best = None
    for obj, filePath, data, transform in _previewedSplats(context, space3d, withDisabled=rendered,
                                                           mayLoad=mayLoad):
        if obj.hide_select:
            continue

        gg = obj.vray.GeomGaussians
        corners, clip = _boxCorners(transform, data['bbox'], rv3d)
        hits = []
        if _boxDrawn(space3d, obj) and gg.preview_type != _PREVIEW_DISABLED:
            edges = _BBOX_EDGES
            if _backEdgesHidden(space3d):
                viewer = _viewerInModel(transform, rv3d.view_matrix, rv3d.window_matrix)
                edges, _backEdges = _splitBoxEdges(data['bbox'], viewer)
            hits.append(_pickBoxEdges(corners, clip, edges, region, mouse))

        pickRendered = rendered and gg.affect_camera
        if (_pointsDrawn(space3d, gg) or pickRendered) \
                and (samples := _getPointSamples(filePath, _drawnPointCount(gg, data['coords'].shape[0]))):
            coords, _colors, spacing = samples
            if pickRendered:
                sizes = (_footprintSizeFactor(transform, spacing, projScale, region.height), 0.0, math.inf)
            else:
                sizes = (*_computeSizeUniforms(obj, transform, spacing, projScale, region.height), _MAX_POINT_PIXELS)
            # Projecting all the points is the expensive part, so it is left to the splats which
            # can be under the mouse at all.
            if _boxMayCover(clip, region, mouse, sizes):
                hits.append(_pickPoints(coords, transform, rv3d, region, mouse, sizes))

        for hit in hits:
            if hit and (best is None or hit[0] < best[0]):
                best = (hit[0], obj, transform @ hit[1])

    return (best[1], best[2]) if best else None


def widgetDrawPrimitiveCount(context: bpy.types.Context, layout: bpy.types.UILayout, propGroup, widgetAttr):
    """ JSON 'custom_draw' for the model's primitive count. Taken from the preview cache, never
        loaded here - a panel draw must not run vraytools.
    """
    if (data := _previewData.get(getSplatFile(propGroup.id_data))) is None:
        return

    if not (primitives := data['primitives']):
        return

    # No prop() in this row, so it gets no label column of its own.
    valueRow = draw_utils.propertySplitRow(layout, "Primitives")
    valueRow.alignment = 'RIGHT'
    valueRow.label(text=f"{primitives:,}")


def onSplatFileUpdate(propGroup, context, attrName):
    """ JSON 'update' callback for GeomGaussians.file: regenerate the preview.

        The file string itself is never animated: V-Ray resolves frame patterns (%04d / <frame>)
        in the path per-frame at render time (see GeomGaussians::readFromFile), driven by
        'anim_offset'.
    """
    obj = propGroup.id_data
    if obj and obj.vray.isVRayGaussian:
        loadPreview(obj)
        _pruneUnusedFiles()


@bpy.app.handlers.persistent
def _resetPreviewCache(_e):
    _previewData.clear()
    _pointSamples.clear()
    _previewBatches.clear()
    _splatObjectNames.clear()


@bpy.app.handlers.persistent
def _resetSplatObjects(*_args):
    """ Undo and redo can bring back a deleted splat without a scene update. """
    _splatObjectNames.clear()


def _mayChangeSceneObjects(scene: bpy.types.Scene, depsgraph: bpy.types.Depsgraph) -> bool:
    """ True for an update which may add, remove or re-link objects: these are reported as
        updates of the scene, a view layer or a collection. The scene is also updated on a frame
        change. Renames and edits of objects are not counted, _sceneSplats finds renamed and
        deleted splats by itself.
    """
    global _lastFrame
    frameChanged = scene.frame_current != _lastFrame
    _lastFrame = scene.frame_current

    for update in depsgraph.updates:
        idBlock = update.id.original
        if isinstance(idBlock, (bpy.types.ViewLayer, bpy.types.Collection)) \
                or (isinstance(idBlock, bpy.types.Scene) and not frameChanged):
            return True
    return False


def _pruneUnusedFiles():
    """ Drop the cached preview data of the files no longer used by any splat. """
    if not _previewData and not _pointSamples and not _previewBatches:
        return
    liveFiles = {getSplatFile(o) for o in bpy.data.objects if o.vray.isVRayGaussian}
    for filePath in [f for f in _previewData if f not in liveFiles]:
        del _previewData[filePath]
    for cache in (_pointSamples, _previewBatches):
        for key in [k for k in cache if k[0] not in liveFiles]:
            del cache[key]


@bpy.app.handlers.persistent
def _onSceneUpdate(scene, depsgraph):
    """ After an update which may add, remove or re-link objects, drop the cached splat objects,
        so that the draw handler picks them up again, and prune the cached preview data. Deletions
        are not reported by the depsgraph, so the caches are reconciled against the live objects.
    """
    if not _mayChangeSceneObjects(scene, depsgraph):
        return

    _splatObjectNames.clear()
    _pruneUnusedFiles()


def register():
    global _drawHandler
    if _drawHandler is None:
        _drawHandler = bpy.types.SpaceView3D.draw_handler_add(drawSplatPreview, (), 'WINDOW', 'POST_VIEW')
    blender_utils.addEvent(bpy.app.handlers.load_pre, _resetPreviewCache)
    blender_utils.addEvent(bpy.app.handlers.depsgraph_update_post, _onSceneUpdate)
    blender_utils.addEvent(bpy.app.handlers.undo_post, _resetSplatObjects)
    blender_utils.addEvent(bpy.app.handlers.redo_post, _resetSplatObjects)


def unregister():
    global _drawHandler
    if _drawHandler is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_drawHandler, 'WINDOW')
        _drawHandler = None
    blender_utils.delEvent(bpy.app.handlers.load_pre, _resetPreviewCache)
    blender_utils.delEvent(bpy.app.handlers.depsgraph_update_post, _onSceneUpdate)
    blender_utils.delEvent(bpy.app.handlers.undo_post, _resetSplatObjects)
    blender_utils.delEvent(bpy.app.handlers.redo_post, _resetSplatObjects)
