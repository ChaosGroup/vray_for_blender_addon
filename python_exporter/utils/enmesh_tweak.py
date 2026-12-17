# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Tweak Pattern in Viewport: adjust the tiles of a V-Ray Enmesh with the mouse.

    The button in the panel of the enmesh starts a mode in which a drag on the surface slides the tiles
    along with the mouse, a Ctrl+drag turns the reference geometry in them, the wheel makes them denser
    or sparser about the mouse and Shift+wheel raises or sinks them. The tiling grid shows meanwhile.
    Enter, or a click outside the viewports, keeps the changes as one undo step. Esc or a right click
    drops them.
"""

import math
from typing import NamedTuple

import blf
import bpy
import mathutils
from bpy_extras import view3d_utils
from mathutils.bvhtree import BVHTree

from vray_blender import debug, features
from vray_blender.exporting.tools import isObjectVRayEnmesh
from vray_blender.lib.mixin import VRayOperatorBase
from vray_blender.plugins.geometry.GeomEnmesh import PRECISE_FACTOR, TILING_REPEAT, TILING_TILE_SIZE, \
                                                     getEnmeshPropGroup, getTileWorldSize, isAltClickNavigation
from vray_blender.utils import enmesh_overlay


# The settings a tweak changes, restored when it is cancelled
_TWEAK_ATTRS = ('tiling_mode', 'rep_u', 'rep_v', 'tile_size_u', 'tile_size_v', 'offset_u', 'offset_v',
                'rotation', 'height_offset')

# The settings the UV tiling aspect ratio lock keeps in proportion
_LOCKED_ATTRS = frozenset(('rep_u', 'rep_v', 'tile_size_u', 'tile_size_v'))

# The turn of the reference geometry per pixel of a Ctrl+drag, the change in density per wheel step,
# and the change in height offset, in percent, per Shift+wheel step
_RADIANS_PER_PIXEL = math.radians(0.5)
_DENSITY_STEP = 1.1
_HEIGHT_STEP = 5.0

# The keys that navigate the viewport, passed on to it. The mouse and NDOF navigation is too.
_NAVIGATION_KEYS = {'NUMPAD_0', 'NUMPAD_1', 'NUMPAD_2', 'NUMPAD_3', 'NUMPAD_4', 'NUMPAD_5', 'NUMPAD_6', 'NUMPAD_7',
                    'NUMPAD_8', 'NUMPAD_9', 'NUMPAD_PERIOD', 'NUMPAD_PLUS', 'NUMPAD_MINUS', 'HOME'}

_STATUS_TEXT = "Tweak Pattern:  Drag  slide    Ctrl+Drag  rotate    Wheel  density    Shift+Wheel  height    " \
               "Shift  precise    Enter / Click outside  confirm    Esc  cancel"

# The label at the top of the viewports while tweaking: its title, and its lines of hints
_LABEL_TITLE = "Tweaking Enmesh Pattern"
_LABEL_HINTS = ("Drag: slide    Ctrl+Drag: rotate    Wheel: density    Shift+Wheel: height    Shift: precise",
                "Enter / Click outside: confirm    Esc / RMB: cancel")

# The session_uid of the enmesh whose pattern is being tweaked, None when none is
_tweakedEnmesh = None

# The draw handler of the label, while tweaking
_labelHandler = None


def isTweaking(obj: bpy.types.Object):
    """ True while the pattern of enmesh 'obj' is being tweaked. """
    return (obj is not None) and (_tweakedEnmesh == obj.session_uid)


def _drawLabel():
    """ The title and the hints of the tweak, centered at the top of the viewport. """
    region = bpy.context.region
    # The UI scale with the display's, as Blender scales its own text
    scale = bpy.context.preferences.system.dpi / 72.0
    fontId = 0

    blf.enable(fontId, blf.SHADOW)
    blf.shadow(fontId, 5, 0.0, 0.0, 0.0, 0.8)

    # Below the headers, which overlap the viewport
    y = region.height - 40.0 * scale
    lines = [(_LABEL_TITLE, 18, (1.0, 0.8, 0.2, 1.0))] + [(hint, 12, (1.0, 1.0, 1.0, 0.9)) for hint in _LABEL_HINTS]
    for text, size, color in lines:
        blf.size(fontId, size * scale)
        width, height = blf.dimensions(fontId, text)
        y -= height
        blf.position(fontId, (region.width - width) / 2.0, y, 0.0)
        blf.color(fontId, *color)
        blf.draw(fontId, text)
        y -= 8.0 * scale

    blf.disable(fontId, blf.SHADOW)


def _removeLabel():
    global _labelHandler

    if _labelHandler is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_labelHandler, 'WINDOW')
        _labelHandler = None


def _readPickMesh(mesh: bpy.types.Mesh, uvName: str):
    """ What finding the UV under the mouse needs of 'mesh': its triangles as a BVH tree, their vertices
        and face corners, the vertex positions and the UVs of the corners. None if it has no such UVs or
        no faces.
    """
    if (triangles := enmesh_overlay.readUVTriangles(mesh, uvName)) is None:
        return None

    triLoops, cornerVerts, coords, uvs = triangles
    # Faster than reading the vertices of the triangles, which foreach_get() does item by item
    triVerts = cornerVerts[triLoops]

    # Built of the triangles alone, so the index of a hit is that of the triangle
    bvh = BVHTree.FromPolygons(coords.tolist(), triVerts.tolist(), all_triangles=True)
    return bvh, triVerts, triLoops, coords, uvs


def _toUV(dPdu: mathutils.Vector, dPdv: mathutils.Vector, delta: mathutils.Vector):
    """ The (du, dv) that move a point of the surface by 'delta', or the nearest they can on the plane of
        'dPdu' and 'dPdv', the derivatives of the position by U and V there.
    """
    uu, uvDot, vv = dPdu.dot(dPdu), dPdu.dot(dPdv), dPdv.dot(dPdv)
    a, b = dPdu.dot(delta), dPdv.dot(delta)
    det = uu * vv - uvDot * uvDot
    return mathutils.Vector(((vv * a - uvDot * b) / det, (uu * b - uvDot * a) / det))


class _SurfacePoint(NamedTuple):
    """ Where the mouse points on the surface the tiles are on: the position and the derivatives of the
        position by U and V, in world space, the UV, and the repeats of the tiles there.
    """
    location: mathutils.Vector
    dPdu: mathutils.Vector
    dPdv: mathutils.Vector
    uv: mathutils.Vector
    repeats: tuple


def _pickSurface(tiledMeshes, origin: mathutils.Vector, direction: mathutils.Vector):
    """ The _SurfacePoint the ray from 'origin' along 'direction' hits first on 'tiledMeshes', from
        enmesh_overlay.readTiledMeshes() with _readPickMesh(). None if it hits none, or a face without
        a UV direction to slide along.
    """
    nearest = None
    for geometry, transforms, repeats in tiledMeshes:
        for matrix in transforms:
            inverse = matrix.inverted_safe()
            location, _, index, _ = geometry[0].ray_cast(inverse @ origin, inverse.to_3x3() @ direction)
            if location is None:
                continue
            distance = (matrix @ location - origin).length
            if (nearest is None) or (distance < nearest[0]):
                nearest = (distance, geometry, matrix, repeats, index, location)

    if nearest is None:
        return None

    _, (_, triVerts, triLoops, coords, uvs), matrix, repeats, index, location = nearest
    corners = [mathutils.Vector(coords[v]) for v in triVerts[index]]
    cornerUVs = [mathutils.Vector(uvs[loop]) for loop in triLoops[index]]

    # As in GeomEnmesh.getUVUnitLengths()
    edge1, edge2 = corners[1] - corners[0], corners[2] - corners[0]
    duv1, duv2 = cornerUVs[1] - cornerUVs[0], cornerUVs[2] - cornerUVs[0]
    det = duv1.x * duv2.y - duv2.x * duv1.y
    if abs(det) < 1e-12:
        return None

    dPdu = (edge1 * duv2.y - edge2 * duv1.y) / det
    dPdv = (edge2 * duv1.x - edge1 * duv2.x) / det
    if dPdu.cross(dPdv).length_squared < 1e-24:
        return None

    uv = cornerUVs[0] + _toUV(dPdu, dPdv, location - corners[0])
    linear = matrix.to_3x3()
    return _SurfacePoint(matrix @ location, linear @ dPdu, linear @ dPdv, uv, repeats)


def _iterAreas(context: bpy.types.Context, types: set):
    """ The areas of 'types' in every window, as the tweak shows in all of them. """
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in types:
                yield area


def _getViewRegion(window: bpy.types.Window, x: int, y: int):
    """ The (area, region) of the 3D viewport at window coordinates 'x', 'y', (None, None) if there is none. """
    for area in window.screen.areas:
        if area.type != 'VIEW_3D':
            continue
        for region in area.regions:
            if (region.type == 'WINDOW') and (region.x <= x < region.x + region.width) \
                    and (region.y <= y < region.y + region.height):
                return area, region
    return None, None


def _getMouseRay(region: bpy.types.Region, x: int, y: int):
    """ The (origin, direction) of the view ray through window coordinates 'x', 'y' of 'region'. """
    coord = (x - region.x, y - region.y)
    return (view3d_utils.region_2d_to_origin_3d(region, region.data, coord),
            view3d_utils.region_2d_to_vector_3d(region, region.data, coord))


def _getRotationSign(region: bpy.types.Region, point: _SurfacePoint, tiling):
    """ The sign of the change in rotation that turns the tiles at 'point' clockwise as seen in 'region',
        with the tile coordinates given by the signed repeats 'tiling'. V-Ray turns the tile content
        counterclockwise in tile coordinates (measured on renders), which the screen shows mirrored where
        the tile coordinates run clockwise on it, as X and Y do not.
    """
    step = 1e-3 * region.data.view_distance
    points = (point.location, point.location + point.dPdu.normalized() * step,
              point.location + point.dPdv.normalized() * step)
    base, alongU, alongV = (view3d_utils.location_3d_to_region_2d(region, region.data, p) for p in points)
    if None in (base, alongU, alongV):
        return -1.0

    u, v = alongU - base, alongV - base
    winding = (u.x * v.y - u.y * v.x) * tiling[0] * tiling[1]
    return -1.0 if winding >= 0.0 else 1.0


class VRAY_OT_enmesh_tweak_pattern(VRayOperatorBase):
    bl_idname = 'vray.enmesh_tweak_pattern'
    bl_label = 'Tweak Enmesh Pattern'
    bl_description = "Adjust the tiles in the viewport: drag on the surface to slide them, Ctrl+drag to turn the " \
                     "reference geometry in them, wheel for denser or sparser tiles, Shift+wheel to raise or sink " \
                     "them. Enter confirms, Esc cancels"
    bl_options = {'REGISTER', 'UNDO', 'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return super().poll(context) and (context.object is not None) and isObjectVRayEnmesh(context.object)

    def invoke(self, context, event):
        global _tweakedEnmesh, _labelHandler

        # Not polled for, so that the button stays active while pressed. The tweak takes its click.
        if _tweakedEnmesh is not None:
            return {'CANCELLED'}

        self.obj = context.object
        propGroup = getEnmeshPropGroup(self.obj)
        self.start = {a: getattr(propGroup, a) for a in _TWEAK_ATTRS}

        # {(mesh session_uid, UV map name): _readPickMesh() of it}, as the meshes stay the same
        self.pickMeshes = {}
        # What enmesh_overlay.readTiledMeshes() reads of the meshes the surface instances. Read once, as
        # the tweak keeps the input that could change the instances from the rest of Blender.
        self.instancedMeshes = {}

        # 'SLIDE' or 'ROTATE' while the mouse button is held
        self.drag = None
        self.dragRegion = None
        self.dragPoint = None
        self.lastLocation = None
        self.lastMouseX = 0
        # Until a Ctrl+drag starts on the surface: clockwise where U and V run as X and Y
        self.rotationSign = -1.0

        # The window of the tweak and the cursor set in it, see _updateCursor()
        self.window = context.window
        self.cursor = None

        _tweakedEnmesh = self.obj.session_uid
        context.window_manager.modal_handler_add(self)
        context.workspace.status_text_set(_STATUS_TEXT)
        _labelHandler = bpy.types.SpaceView3D.draw_handler_add(_drawLabel, (), 'WINDOW', 'POST_PIXEL')
        self._redraw(context)
        self._updateCursor(event)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        try:
            return self._handleEvent(context, event)
        except Exception as e:
            # Blender ends an operator whose modal() raises without calling cancel(), which would leave
            # the tweak on, with its cursor, status text and label.
            debug.printExceptionInfo(e, "vray.enmesh_tweak_pattern")
            self.cancel(context)
            return {'CANCELLED'}

    def _handleEvent(self, context, event):
        if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            if self.drag is None:
                self._updateCursor(event)
                return {'PASS_THROUGH'}
            self._dragTo(context, event)
            return {'RUNNING_MODAL'}

        # Timers and the like, which other handlers may be waiting for
        if event.value == 'NOTHING':
            return {'PASS_THROUGH'}

        if (event.type in {'ESC', 'RIGHTMOUSE'}) and (event.value == 'PRESS'):
            self.cancel(context)
            return {'CANCELLED'}

        if self.drag is not None:
            if (event.type == 'LEFTMOUSE') and (event.value == 'RELEASE'):
                self.drag = None
                self._updateCursor(event)
            return {'RUNNING_MODAL'}

        if (event.type in {'RET', 'NUMPAD_ENTER', 'SPACE'}) and (event.value == 'PRESS'):
            return self._finish(context)

        area, region = _getViewRegion(context.window, event.mouse_x, event.mouse_y)

        if (event.type == 'LEFTMOUSE') and (event.value == 'PRESS'):
            if region is None:
                # Such as on the pressed button that started the tweak
                return self._finish(context)
            if event.alt and isAltClickNavigation(context):
                return {'PASS_THROUGH'}
            self._startDrag(context, event, area, region)
            self._updateCursor(event)
            return {'RUNNING_MODAL'}

        if event.type in {'WHEELUPMOUSE', 'WHEELDOWNMOUSE'}:
            # With Ctrl or Alt it goes on to Blender (Alt steps through frames), outside the viewports it scrolls
            if (region is None) or event.ctrl or event.alt:
                return {'PASS_THROUGH'}
            step = 1 if (event.type == 'WHEELUPMOUSE') else -1
            if event.shift:
                self._raise(context, step)
            else:
                self._scaleDensity(context, event, area, region, step)
            return {'RUNNING_MODAL'}

        if (event.type == 'MIDDLEMOUSE') or (event.type in _NAVIGATION_KEYS) or event.type.startswith('NDOF'):
            return {'PASS_THROUGH'}

        # Kept from the rest of Blender until the tweak ends, such as undo or deleting the enmesh
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        # Also called when Blender ends the tweak, e.g. to load a file
        try:
            self._setPattern(self.start)
        except ReferenceError:
            # The enmesh has been deleted
            pass
        finally:
            self._end(context)

    def _finish(self, context):
        propGroup = getEnmeshPropGroup(self.obj)
        changed = any(getattr(propGroup, a) != v for a, v in self.start.items())
        self._end(context)
        # Without an undo step when nothing changed
        return {'FINISHED'} if changed else {'CANCELLED'}

    def _end(self, context):
        global _tweakedEnmesh
        _tweakedEnmesh = None

        if context.workspace is not None:
            context.workspace.status_text_set(None)
        if self.cursor is not None:
            try:
                self.window.cursor_modal_restore()
            except ReferenceError:
                # The window has closed
                pass
        _removeLabel()
        # Releases the button, and draws the grid as the toggle says again
        self._redraw(context)

    def _updateCursor(self, event):
        """ A hand over the viewports, which closes while dragging, and the usual cursor elsewhere, where
            a click ends the tweak.
        """
        if self.drag is not None:
            cursor = 'HAND_CLOSED'
        elif _getViewRegion(self.window, event.mouse_x, event.mouse_y)[1] is not None:
            cursor = 'HAND'
        else:
            cursor = 'DEFAULT'

        # Set again only when it changes. cursor_modal_restore() goes back to the cursor from before
        # the first set, see ui/lister/assign_drag.py.
        if cursor != self.cursor:
            self.cursor = cursor
            self.window.cursor_modal_set(cursor)

    def _readCachedPickMesh(self, mesh: bpy.types.Mesh, uvName: str):
        key = (mesh.session_uid, uvName)
        if key not in self.pickMeshes:
            self.pickMeshes[key] = _readPickMesh(mesh, uvName)
        return self.pickMeshes[key]

    def _pick(self, context, event, area: bpy.types.Area, region: bpy.types.Region):
        """ The _SurfacePoint under the mouse, with the repeats of now. None off the surface. """
        tiledMeshes = enmesh_overlay.readTiledMeshes(context, area.spaces.active, self.obj, self._readCachedPickMesh,
                                                     self.instancedMeshes)
        return _pickSurface(tiledMeshes, *_getMouseRay(region, event.mouse_x, event.mouse_y))

    def _getTiling(self, point: _SurfacePoint):
        """ The repeats at 'point', negated where flipped: the tile coordinates are UV * tiling + offset. """
        propGroup = getEnmeshPropGroup(self.obj)
        return (-point.repeats[0] if propGroup.flip_u else point.repeats[0],
                -point.repeats[1] if propGroup.flip_v else point.repeats[1])

    def _startDrag(self, context, event, area: bpy.types.Area, region: bpy.types.Region):
        point = self._pick(context, event, area, region)

        if event.ctrl:
            if point is not None:
                self.rotationSign = _getRotationSign(region, point, self._getTiling(point))
            self.drag = 'ROTATE'
            self.lastMouseX = event.mouse_x
        elif point is not None:
            # Slid on the plane the surface has at the point grabbed, which a curved surface stays near
            # around it and which has no UV seams to jump at
            self.drag = 'SLIDE'
            self.dragRegion = region
            self.dragPoint = point
            self.lastLocation = point.location

    def _dragTo(self, context, event):
        propGroup = getEnmeshPropGroup(self.obj)
        factor = PRECISE_FACTOR if event.shift else 1.0

        if self.drag == 'ROTATE':
            delta = (event.mouse_x - self.lastMouseX) * _RADIANS_PER_PIXEL * self.rotationSign * factor
            self.lastMouseX = event.mouse_x
            # Kept in the 0 to 360 degrees the property allows. A whole turn looks the same.
            self._setPattern({'rotation': (propGroup.rotation + delta) % (2.0 * math.pi)})
        else:
            point = self.dragPoint
            origin, direction = _getMouseRay(self.dragRegion, event.mouse_x, event.mouse_y)
            normal = point.dPdu.cross(point.dPdv)
            if (location := mathutils.geometry.intersect_line_plane(origin, origin + direction,
                                                                     point.location, normal)) is None:
                return

            du, dv = _toUV(point.dPdu, point.dPdv, location - self.lastLocation) * factor
            self.lastLocation = location

            # The tile coordinates where the mouse is now take the values they had where it was, so the
            # tiles move with it. Not wrapped into a tile: V-Ray picks the random offsets and rotations
            # of a tile by its index, so a whole tile of offset does not look the same.
            tilingU, tilingV = self._getTiling(point)
            self._setPattern({'offset_u': propGroup.offset_u - tilingU * du,
                              'offset_v': propGroup.offset_v - tilingV * dv})

        self._redraw(context)

    def _scaleDensity(self, context, event, area: bpy.types.Area, region: bpy.types.Region, step: int):
        """ Make the tiles _DENSITY_STEP times denser, or sparser for a negative 'step', about the tile
            under the mouse. In Crop Box mode, where the crop box sizes the tiles, they get a size of their
            own, from the crop box's, in Tile Size mode.
        """
        propGroup = getEnmeshPropGroup(self.obj)
        factor = _DENSITY_STEP ** step

        if propGroup.tiling_mode == TILING_REPEAT:
            changes = {'rep_u': propGroup.rep_u * factor, 'rep_v': propGroup.rep_v * factor}
        else:
            # The size of the crop box in Crop Box mode
            sizeU, sizeV = getTileWorldSize(self.obj, propGroup)
            changes = {'tiling_mode': TILING_TILE_SIZE, 'tile_size_u': sizeU / factor, 'tile_size_v': sizeV / factor}

        # The tile coordinates at the mouse, UV * tiling + offset, stay as the tiling grows by 'factor'
        if (point := self._pick(context, event, area, region)) is not None:
            tilingU, tilingV = self._getTiling(point)
            changes['offset_u'] = propGroup.offset_u + tilingU * (1.0 - factor) * point.uv.x
            changes['offset_v'] = propGroup.offset_v + tilingV * (1.0 - factor) * point.uv.y

        self._setPattern(changes)
        self._redraw(context)

    def _raise(self, context, step: int):
        propGroup = getEnmeshPropGroup(self.obj)
        self._setPattern({'height_offset': min(max(propGroup.height_offset + step * _HEIGHT_STEP, 0.0), 100.0)})
        self._redraw(context)

    def _setPattern(self, values: dict):
        """ Set the pattern settings in 'values' that differ, the tiling mode first. Each set runs the
            update callbacks and an IPR update.
        """
        propGroup = getEnmeshPropGroup(self.obj)
        if not (changed := [a for a in values if getattr(propGroup, a) != values[a]]):
            return

        # Unlocked while both sizes are set, or the first would rescale the second
        unlock = propGroup.lock_uv_tiling_aspect_ratio and not _LOCKED_ATTRS.isdisjoint(changed)
        if unlock:
            propGroup.lock_uv_tiling_aspect_ratio = False

        for attr in sorted(changed, key=lambda a: a != 'tiling_mode'):
            setattr(propGroup, attr, values[attr])

        if unlock:
            propGroup.lock_uv_tiling_aspect_ratio = True

    def _redraw(self, context):
        """ The viewports, for the grid and the label, and the panels, for the values and the button. """
        for area in _iterAreas(context, {'VIEW_3D', 'PROPERTIES'}):
            area.tag_redraw()


def register():
    if features.isEnabled(features.Feature.ENMESH):
        bpy.utils.register_class(VRAY_OT_enmesh_tweak_pattern)


def unregister():
    global _tweakedEnmesh
    _tweakedEnmesh = None
    _removeLabel()

    if VRAY_OT_enmesh_tweak_pattern.is_registered:
        bpy.utils.unregister_class(VRAY_OT_enmesh_tweak_pattern)
