# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" The eye in a node's header that shows or hides its thumbnail.

    Blender draws this toggle itself only for C node types flagged NODE_PREVIEW, or behind an
    experimental option that leaves the button dead outside its own Shader editor. So draw.py
    paints the eye where Blender would, and a left-click item in keymap.py hit-tests it. A gizmo
    cannot: the node editor withholds events from gizmos over a node (clip_gizmo_events_by_ui).

    The state is the node's show_preview flag, meaning HIDDEN - see ui.VRAY_OT_node_thumbnail_toggle.
"""

import os

import gpu
import numpy as np
from gpu_extras.batch import batch_for_shader

import bpy
import bpy.utils.previews

_ICON_FILES = {False: "NodeThumbnailShown.svg", True: "NodeThumbnailHidden.svg"}
_ICON_COLOR = (1.0, 1.0, 1.0, 0.9)

_previews = None
_glyphs = {}        # hidden -> cropped coverage at preview resolution
_textures = {}      # (hidden, width px) -> (GPUTexture, width, height), one per zoom level drawn
_slots = {}         # region pointer -> ([(node name, visible rects)], thumbnail rects), rebuilt each redraw


def slot(node, x1: float, top: float, zoom: float, widgetUnit: float):
    """ Region rect of the eye button of a node whose header's right end is x1 and top edge top.
        Blender's geometry: 0.8 widget units wide, 0.35 in from the right, one tall. A type icon
        (bl_icon) already holds that slot, so move one slot left.
    """
    right = x1 - 0.35 * widgetUnit * zoom
    if node.bl_icon != 'NONE':
        right -= 0.8 * widgetUnit * zoom
    return (right - 0.8 * widgetUnit * zoom, top - widgetUnit * zoom, right, top)


def blenderDrawsEye(space) -> bool:
    """ Whether Blender's own eye is in the header, see node_is_previewable(). It cannot be clicked
        here and takes the click before our keymap, so ours stays out rather than make two eyes.
    """
    return (bpy.context.preferences.experimental.use_shader_node_previews
            and (space.edit_tree.bl_idname == 'ShaderNodeTree') and (space.shader_type == 'OBJECT')
            and space.overlay.show_overlays and space.overlay.show_previews)


def draw(region, eyes, iconSize: float, thumbnails):
    """ eyes: [(node name, hidden, rect, the parts of rect no node in front covers)] for this region;
        thumbnails: the rects drawn over them.
    """
    _slots[region.as_pointer()] = ([(name, pieces) for name, _, _, pieces in eyes], thumbnails)

    # The glyph fills about 13 of the 16 px of a Blender icon
    width = max(1, round(iconSize * 0.82))

    shader = gpu.shader.from_builtin('IMAGE_COLOR')
    shader.bind()
    shader.uniform_float('color', _ICON_COLOR)
    for _, hidden, (x0, y0, x1, y1), pieces in eyes:
        texture, w, h = _texture(hidden, width)
        # Whole pixels, so the texels land 1:1 and nothing resamples them again. One pixel up:
        # measured at several zooms, the drawn header band centre sits that much above the slot's.
        left = round((x0 + x1 - w) * 0.5)
        bottom = round((y0 + y1 - h) * 0.5) + 1
        shader.uniform_sampler('image', texture)
        for px0, py0, px1, py1 in pieces:
            # The glyph within this visible part of the slot
            gx0, gy0, gx1, gy1 = max(left, px0), max(bottom, py0), min(left + w, px1), min(bottom + h, py1)
            if (gx0 >= gx1) or (gy0 >= gy1):
                continue
            u0, v0, u1, v1 = (gx0 - left) / w, (gy0 - bottom) / h, (gx1 - left) / w, (gy1 - bottom) / h
            batch_for_shader(shader, 'TRI_STRIP', {
                'pos': ((gx0, gy0), (gx1, gy0), (gx0, gy1), (gx1, gy1)),
                'texCoord': ((u0, v0), (u1, v0), (u0, v1), (u1, v1)),
            }).draw(shader)


def _texture(hidden: bool, width: int):
    """ The glyph at exactly width pixels. The GPU cannot shrink the big raster without aliasing:
        it has no mipmaps, and bilinear filtering skips most of the source texels.
    """
    if (cached := _textures.get((hidden, width))) is None:
        alpha = _glyphAlpha(hidden)
        height = max(1, round(width * alpha.shape[0] / alpha.shape[1]))
        small = _areaWeights(alpha.shape[0], height) @ alpha @ _areaWeights(alpha.shape[1], width).T
        # White, tinted by the shader colour; only the coverage varies
        pixels = np.ones((height, width, 4), dtype=np.float32)
        pixels[:, :, 3] = small
        texture = gpu.types.GPUTexture((width, height), format='RGBA32F',
                                       data=gpu.types.Buffer('FLOAT', width * height * 4, pixels.ravel().tolist()))
        cached = _textures[(hidden, width)] = (texture, width, height)
    return cached


def _glyphAlpha(hidden: bool):
    """ The icon's coverage at preview resolution, cropped to the glyph: the SVG canvas is wider
        than the eye, and cropping makes the drawn size and centre the glyph's own.
    """
    if (alpha := _glyphs.get(hidden)) is None:
        preview = _previews[_ICON_FILES[hidden]]
        w, h = preview.image_size
        alpha = np.array(preview.image_pixels_float[:], dtype=np.float32).reshape(h, w, 4)[:, :, 3]
        ys, xs = np.nonzero(alpha > 0.01)
        alpha = _glyphs[hidden] = alpha[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    return alpha


def _areaWeights(src: int, dst: int):
    """ dst x src matrix: each output pixel averages exactly the source span it covers. """
    edges = np.linspace(0.0, src, dst + 1)
    texel = np.arange(src)
    covered = (np.clip(edges[1:, None], texel, texel + 1) - np.clip(edges[:-1, None], texel, texel + 1))
    return covered / covered.sum(axis=1, keepdims=True)


def _hit(rects, x, y) -> bool:
    return any((x0 <= x <= x1) and (y0 <= y <= y1) for x0, y0, x1, y1 in rects)


class VRAY_OT_node_thumbnail_eye(bpy.types.Operator):
    """ Bound to every left click in the node editor; passes the ones that miss an eye through. """
    bl_idname = 'vray.node_thumbnail_eye'
    bl_label = "Toggle Node Thumbnail"
    bl_description = "Show or hide this node's thumbnail"
    bl_options = {'INTERNAL', 'UNDO'}

    @classmethod
    def poll(cls, context):
        space = context.space_data
        return (space.type == 'NODE_EDITOR') and (space.tree_type == 'VRayNodeTreeEditor') and (space.edit_tree is not None)

    def invoke(self, context, event):
        x, y = event.mouse_region_x, event.mouse_region_y
        eyes, thumbnails = _slots.get(context.region.as_pointer(), ((), ()))
        if _hit(thumbnails, x, y):
            return {'PASS_THROUGH'}
        name = next((name for name, pieces in eyes if _hit(pieces, x, y)), None)
        node = context.space_data.edit_tree.nodes.get(name) if name else None
        if node is None:
            return {'PASS_THROUGH'}
        node.show_preview = not node.show_preview
        return {'FINISHED'}


def register():
    global _previews
    from vray_blender.lib.path_utils import getIconsDir

    _previews = bpy.utils.previews.new()
    for fileName in _ICON_FILES.values():
        _previews.load(fileName, os.path.join(getIconsDir(), fileName), 'IMAGE')

    bpy.utils.register_class(VRAY_OT_node_thumbnail_eye)


def unregister():
    global _previews

    # Also called when the feature flag kept register() from running
    if VRAY_OT_node_thumbnail_eye.is_registered:
        bpy.utils.unregister_class(VRAY_OT_node_thumbnail_eye)

    _glyphs.clear()
    _textures.clear()
    _slots.clear()
    if _previews is not None:
        bpy.utils.previews.remove(_previews)
        _previews = None
