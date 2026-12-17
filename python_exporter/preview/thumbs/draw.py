# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Draws the thumbnails above the nodes of the V-Ray node editor.

    A POST_PIXEL handler on SpaceNodeEditor. Only visible nodes are drawn, and asking for a
    node's thumbnail is what schedules it.

    UI SCALE: node.dimensions is already in ui_scale units but node.location is not. Multiply
    node coordinates by ui_scale BEFORE view_to_region().
"""

import gpu
from gpu_extras.batch import batch_for_shader

import bpy

from vray_blender import debug
from vray_blender.preview.thumbs import eye, service

# Below this on-screen size (in pixels) a thumbnail is too small to read
_MIN_THUMB_WIDTH_PX = 24.0

# Nodes that have no thumbnail of their own and no plugin behind them
_SKIPPED_NODES = {'NodeFrame', 'NodeComment', 'NodeReroute'}

# Matte behind the image, plus its outline
_MATTE_COLOR = (0.05, 0.05, 0.05, 0.85)
_OUTLINE_COLOR = (0.45, 0.68, 0.95, 1.0)

_handle = None
_thumbShader = None     # exposure + sRGB encode; see _createThumbShader
_colorShaderCache = None
_lastDrawError = None   # one log line per distinct draw failure, not one per redraw
_drawOrder = {}         # tree pointer -> (selection, [node name] back to front), see _nodesInDrawOrder


def register():
    global _handle
    if _handle is None:
        _handle = bpy.types.SpaceNodeEditor.draw_handler_add(_draw, (), 'WINDOW', 'POST_PIXEL')


def unregister():
    global _handle, _thumbShader, _colorShaderCache
    if _handle is not None:
        try:
            bpy.types.SpaceNodeEditor.draw_handler_remove(_handle, 'WINDOW')
        except (ValueError, RuntimeError):
            pass
        _handle = None
    # GPU handles must not outlive the handler that draws with them
    _thumbShader = None
    _colorShaderCache = None
    _drawOrder.clear()


def _draw():
    """ Draw entry point. Must never raise - a draw handler that does runs at redraw rate. """
    global _lastDrawError

    try:
        _drawImpl()
        _lastDrawError = None
    except Exception as ex:
        signature = f"{type(ex).__name__}: {ex}"
        if signature != _lastDrawError:
            _lastDrawError = signature
            debug.printError(f"Node thumbnails: draw failed: {signature}")


def _drawImpl():
    from vray_blender.preview.thumbs import isEnabled

    context = bpy.context
    space = context.space_data
    if (space is None) or (space.type != 'NODE_EDITOR') or (space.tree_type != 'VRayNodeTreeEditor'):
        return
    if not isEnabled():
        return
    if (ntree := getattr(space, 'edit_tree', None)) is None:
        return

    region = context.region
    view2d = region.view2d
    # Read ui_scale inside the draw callback. Outside a window draw context it can be stale.
    uiScale = context.preferences.system.ui_scale
    widgetUnit = round(18.0 * uiScale) + 2 * context.preferences.system.pixel_size
    blenderEye = eye.blenderDrawsEye(space)
    sizeFactor = _sizeFactor()
    gap = 6.0 * uiScale
    pad = 2.0 * uiScale

    # Visible region in view space, for rejecting off-screen nodes before any view_to_region call
    viewMinX, viewMinY = view2d.region_to_view(0, 0)
    viewMaxX, viewMaxY = view2d.region_to_view(region.width, region.height)
    # Pixels per view unit. view_to_region() rounds to whole pixels, which visibly shifts the small
    # header eye, so the eye maps through this instead.
    zoom = region.width / (viewMaxX - viewMinX)

    prevBlend = gpu.state.blend_get()
    gpu.state.blend_set('ALPHA')
    try:
        # This draws above all the nodes, so each node's eye and thumbnail are cut by the nodes in front of it
        nodes = [node for node in _nodesInDrawOrder(ntree) if node.bl_idname not in _SKIPPED_NODES]
        pixelSize = context.preferences.system.pixel_size
        bounds = [_nodeBounds(node, uiScale, widgetUnit, pixelSize, viewMinX, viewMinY, zoom)
                  for node in nodes]
        thumbs, eyes = [], []

        for i, node in enumerate(nodes):
            if node.hide:
                # A collapsed node has no width to hang a thumbnail on
                continue
            front = [rect for rects in bounds[i + 1:] for rect in rects]

            loc = node.location_absolute
            vx, vy = loc[0] * uiScale, loc[1] * uiScale
            # A thumbnail extends right by the node's width and up by at most that much again
            vw = node.width * uiScale
            if (vx + vw < viewMinX) or (vx > viewMaxX) or (vy + vw < viewMinY) or (vy > viewMaxY):
                continue

            x0, y0 = view2d.view_to_region(vx, vy, clip=False)
            x1, _ = view2d.view_to_region(vx + vw, vy, clip=False)
            nodeWidth = x1 - x0

            if service.previewFor(node, ntree) is None:
                continue
            if not blenderEye:
                right, top = (vx + vw - viewMinX) * zoom, (vy - viewMinY) * zoom
                rect = eye.slot(node, right, top, zoom, widgetUnit)
                eyes.append((node.name, node.show_preview, rect, _clip(rect, front)))
            if node.show_preview:
                # Hidden with the eye or ui.VRAY_OT_node_thumbnail_toggle
                continue

            width = nodeWidth * sizeFactor
            if width < _MIN_THUMB_WIDTH_PX:
                continue

            # Centred on the node, sitting just above its header
            xa = x0 + (nodeWidth - width) * 0.5
            if not _isVisible(region, xa, y0, width):
                continue

            # 'width' is the on-screen size, which the AUTO resolution setting matches
            thumb = service.thumbnailFor(node, ntree, space.id, width)
            if thumb is None:
                continue
            texture, exposure, aspect = thumb

            height = width / max(aspect, 0.001)
            top = y0 + gap + height
            matte = (xa - pad, y0 + gap - pad, xa + width + pad, top + pad)
            image = (xa, y0 + gap, xa + width, top)
            if mattePieces := _clip(matte, front):
                thumbs.append((texture, exposure, matte, mattePieces, image, _clip(image, front), front))

        # Blender's icon size, scaled with the view like the node header around it. Before the
        # thumbnails, which float above the nodes behind theirs and so above those header eyes too.
        eye.draw(region, eyes, 16.0 * uiScale * zoom, [piece for thumb in thumbs for piece in thumb[3]])
        # Back to front, each whole, so a thumbnail covers the ones behind it
        for texture, exposure, matte, mattePieces, image, imagePieces, front in thumbs:
            _drawQuads(_MATTE_COLOR, mattePieces)
            if imagePieces:
                _drawTexture(texture, exposure, image, imagePieces)
            _drawOutline(_OUTLINE_COLOR, matte, front)
    finally:
        gpu.state.blend_set(prevBlend)


def _nodesInDrawOrder(ntree):
    """ The nodes back to front. Blender keeps that order in bNode::ui_order, which Python cannot read,
        so mirror tree_draw_order_update(): on a selection change the active node moves to the front,
        then the selected ones, each group keeping its previous order. New nodes start at the front.
    """
    nodes = {node.name: node for node in ntree.nodes}
    active = ntree.nodes.active
    selection = (active.name if active else None, tuple(name for name, node in nodes.items() if node.select))
    lastSelection, order = _drawOrder.get(ntree.as_pointer(), (None, []))
    known = set(order)
    order = [name for name in order if name in nodes] + [name for name in nodes if name not in known]
    if selection != lastSelection:
        order.sort(key=lambda name: _selectionDepth(nodes[name], active))
    _drawOrder[ntree.as_pointer()] = (selection, order)
    return [nodes[name] for name in order]


def _selectionDepth(node, active) -> int:
    """ 2 active, 1 selected, 0 neither. A frame around the node counts as the node,
        see compare_node_depth().
    """
    depth = 0
    while node is not None:
        depth = max(depth, 2 if node == active else int(node.select))
        node = node.parent
    return depth


def _nodeBounds(node, uiScale, widgetUnit, pixelSize, viewMinX, viewMinY, zoom):
    """ Region rects a node draws over, see node_update_basis() and node_update_hidden(): its box padded
        by the outline, and the box below the header widened by the sockets on its edges. Socket positions
        are not in the API, so the whole side is padded.
    """
    loc = node.location_absolute
    width, height = node.dimensions
    top = loc[1] * uiScale
    if node.hide:
        top += (height - widgetUnit) * 0.5
    x0, y1 = (loc[0] * uiScale - viewMinX) * zoom, (top - viewMinY) * zoom
    x1, y0 = x0 + width * zoom, y1 - height * zoom
    # node_draw_basis() pads the outline by half a pixel; node_draw_socket() sizes the socket by NODE_SOCKSIZE
    outline = (0.5 + pixelSize) * zoom
    socket = (0.25 * widgetUnit + pixelSize) * zoom
    # A collapsed node has its sockets along the whole bar
    header = 0.0 if node.hide else widgetUnit * zoom
    return ((x0 - outline, y0 - outline, x1 + outline, y1 + outline),
            (x0 - socket, y0, x1 + socket, y1 - header))


def _clip(rect, holes):
    """ rect minus the holes, as rects that do not overlap. Also cuts zero-width or zero-height
        rects, which is how _drawOutline cuts lines.
    """
    pieces = [rect]
    for hx0, hy0, hx1, hy1 in holes:
        rest = []
        for x0, y0, x1, y1 in pieces:
            if (hx0 >= x1) or (hx1 <= x0) or (hy0 >= y1) or (hy1 <= y0):
                rest.append((x0, y0, x1, y1))
                continue
            if y0 < hy0:
                rest.append((x0, y0, x1, hy0))
            if hy1 < y1:
                rest.append((x0, hy1, x1, y1))
            if x0 < hx0:
                rest.append((x0, max(y0, hy0), hx0, min(y1, hy1)))
            if hx1 < x1:
                rest.append((hx1, max(y0, hy0), x1, min(y1, hy1)))
        pieces = rest
    return pieces


def _sizeFactor() -> float:
    """ Thumbnail width as a fraction of the node width. """
    from vray_blender.lib.blender_utils import getVRayPreferences
    return {'SMALL': 0.5, 'MEDIUM': 0.75, 'LARGE': 1.0}[getVRayPreferences().node_thumbnail_size]


def _isVisible(region, xa, y0, width) -> bool:
    """ Whether a thumbnail at xa, above a node header at y0, can be on screen. """
    return (xa + width > 0) and (xa < region.width) and (y0 + width > 0) and (y0 < region.height)


def _createThumbShader():
    """ Shader drawing a thumbnail from raw linear pixels, with the display exposure and the sRGB encode applied per
        fragment.
    """
    vertOut = gpu.types.GPUStageInterfaceInfo("vray_thumb_iface")
    vertOut.smooth('VEC2', "uvInterp")

    info = gpu.types.GPUShaderCreateInfo()
    # 72 bytes. Keep the block under the 128-byte Vulkan floor.
    info.push_constant('MAT4', "ModelViewProjectionMatrix")
    info.push_constant('FLOAT', "exposure")
    # Blender sets this on bind for any shader declaring it, builtin or not: true means the region's
    # framebuffer encodes sRGB itself, so the fragment must hand it linear.
    info.push_constant('BOOL', "srgbTarget")
    info.sampler(0, 'FLOAT_2D', "image")
    info.vertex_in(0, 'VEC2', "position")
    info.vertex_in(1, 'VEC2', "uv")
    info.vertex_out(vertOut)
    info.fragment_out(0, 'VEC4', "colorOut")

    info.vertex_source(
        "void main()"
        "{"
        "  uvInterp = uv;"
        "  gl_Position = ModelViewProjectionMatrix * vec4(position, 0.0, 1.0);"
        "}"
    )
    info.fragment_source(
        "void main()"
        "{"
        "  vec4 texel = texture(image, uvInterp);"
        "  vec3 c = clamp(texel.rgb * exposure, 0.0, 1.0);"
        "  vec3 lo = c * 12.92;"
        "  vec3 hi = 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055;"
        "  vec3 encoded = srgbTarget ? c : mix(hi, lo, lessThanEqual(c, vec3(0.0031308)));"
        "  colorOut = vec4(encoded, texel.a);"
        "}"
    )

    shader = gpu.shader.create_from_info(info)
    del vertOut
    del info
    return shader


def _drawTexture(texture, exposure, rect, pieces):
    """ The pieces of one thumbnail drawn at rect. """
    global _thumbShader
    if _thumbShader is None:
        _thumbShader = _createThumbShader()

    x0, y0, x1, y1 = rect
    pos = []
    for px0, py0, px1, py1 in pieces:
        pos.extend(((px0, py0), (px1, py0), (px1, py1), (px0, py0), (px1, py1), (px0, py1)))
    uv = [((x - x0) / (x1 - x0), (y - y0) / (y1 - y0)) for x, y in pos]

    batch = batch_for_shader(_thumbShader, 'TRIS', {'position': pos, 'uv': uv})
    _thumbShader.bind()
    _thumbShader.uniform_float('exposure', exposure)
    _thumbShader.uniform_sampler('image', texture)
    batch.draw(_thumbShader)


def _colorShader():
    global _colorShaderCache
    if _colorShaderCache is None:
        _colorShaderCache = gpu.shader.from_builtin('UNIFORM_COLOR')
    return _colorShaderCache


def _drawQuads(color, rects):
    """ Rects as one triangle batch. """
    pos = []
    for x0, y0, x1, y1 in rects:
        pos.extend(((x0, y0), (x1, y0), (x1, y1), (x0, y0), (x1, y1), (x0, y1)))

    shader = _colorShader()
    batch = batch_for_shader(shader, 'TRIS', {'pos': pos})
    shader.bind()
    shader.uniform_float('color', color)
    batch.draw(shader)


def _drawOutline(color, rect, holes):
    """ The outline of rect, less the parts in the holes, as one line batch. """
    x0, y0, x1, y1 = rect
    pos = []
    for edge in ((x0, y0, x1, y0), (x1, y0, x1, y1), (x0, y1, x1, y1), (x0, y0, x0, y1)):
        for ex0, ey0, ex1, ey1 in _clip(edge, holes):
            pos.extend(((ex0, ey0), (ex1, ey1)))
    if not pos:
        return

    shader = _colorShader()
    batch = batch_for_shader(shader, 'LINES', {'pos': pos})
    shader.bind()
    shader.uniform_float('color', color)
    batch.draw(shader)
