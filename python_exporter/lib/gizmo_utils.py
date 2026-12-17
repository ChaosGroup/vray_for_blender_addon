# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Helpers for the box gizmos of V-Ray objects. The V-Ray Decal box is resized through the control
    points of newBoxPointGizmo(). The V-Ray Enmesh crop box has handles of its own and shares the
    axis coloring and the Blender 5.0 undo push.
"""

import bpy
import mathutils

# Color for gizmo points not bound to a local axis (e.g. the decal box's immovable origin point).
GIZMO_DEFAULT_COLOR = (0.8, 0.3, 0.3)

# Multiplier applied to the color of gizmo dots whose outward normal points away from the viewer.
GIZMO_DIM_FACTOR = 0.7


def newBoxPointGizmo(group: bpy.types.GizmoGroup):
    """ Add one of the dots of a box gizmo to 'group'. Its position is bound by the caller. """
    gizmo = group.gizmos.new('GIZMO_GT_move_3d')
    gizmo.draw_style = 'RING_2D'
    gizmo.use_draw_modal = True
    if bpy.app.version >= (5, 1, 0):
        # Push the undo step when the drag ends. A push made before the change is undone
        # into an identical step, so Ctrl+Z would keep the resized box.
        gizmo.use_undo = True
    gizmo.color = GIZMO_DEFAULT_COLOR
    gizmo.alpha = 1
    gizmo.color_highlight = (1, 1, 1)
    gizmo.alpha_highlight = 1.0
    gizmo.draw_options = { 'ALIGN_VIEW', 'FILL' }
    return gizmo


def tagResized(group: bpy.types.GizmoGroup):
    """ Call from the gizmo setters. Blender 5.0 has no Gizmo.use_undo, so remember the change for
        pushUndoAfterDrag() to push the undo step once the drag ends.
    """
    if bpy.app.version < (5, 1, 0):
        group.resized = True


def pushUndoAfterDrag(group: bpy.types.GizmoGroup, message: str):
    """ Call from draw_prepare. Blender 5.0 only: push the undo step of a finished drag. The push
        runs from a timer because operators can't be called while drawing.
    """
    if getattr(group, 'resized', False) and not any(gizmo.is_modal for gizmo in group.gizmos):
        group.resized = False

        def push():
            bpy.ops.ed.undo_push(message=message)

        bpy.app.timers.register(push)


def getThemeAxisColors(context: bpy.types.Context):
    """ Return the theme's X, Y and Z axis colors. Theme colors may be RGB or RGBA; only the
        RGB components are kept, as that is what gizmo.color takes.
    """
    themeUI = context.preferences.themes[0].user_interface
    return (tuple(themeUI.axis_x)[:3], tuple(themeUI.axis_y)[:3], tuple(themeUI.axis_z)[:3])


def getAxisColor(axis: mathutils.Vector, axisColors):
    """ Return the theme axis color (X/Y/Z) matching the axis the gizmo point operates along.
        'axisColors' is a tuple of the X, Y and Z theme axis colors.
    """
    for i in range(3):
        if axis[i] != 0.0:
            return axisColors[i]
    return GIZMO_DEFAULT_COLOR


def getViewForward(context: bpy.types.Context):
    """ The direction the viewer is looking, pointing from the camera into the scene, or None
        when there is no 3D region to read it from.
    """
    if context.region_data is None:
        return None
    viewMatrix = mathutils.Matrix(context.region_data.view_matrix)
    return viewMatrix.inverted().to_3x3() @ mathutils.Vector((0.0, 0.0, -1.0))


def dimIfFacingAway(color, outwardNormal: mathutils.Vector, viewForward):
    """ Dim a gizmo dot whose outward normal points away from the viewer, as a cue to which
        direction the dot resizes the box.
    """
    if (viewForward is not None) and (outwardNormal.dot(viewForward) > 0.0):
        return tuple(c * GIZMO_DIM_FACTOR for c in color)
    return color
