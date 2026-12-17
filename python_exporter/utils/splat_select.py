# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Selecting a Gaussian splat by clicking its viewport preview.

    Blender selects an Empty only by its own display, so neither the preview points and the
    bounding box drawn by utils.splat_preview nor the splat drawn by the V-Ray viewport render are
    clickable by themselves. Add-on keymap items, which are evaluated before Blender's own
    'view3d.select' items, run VRAY_OT_select_splat on every mouse press and click in the viewport.
    The operator selects the splat when the event is a select click which hits the splat (see
    splat_preview.pickSplat) with nothing in front of it, and passes the event on to view3d.select
    otherwise. Geometry in front is found with a ray cast, other objects (lights, cameras, Empties
    etc.) with Blender's own pick. After a select press the operator runs until the release or
    the start of a drag, so that a drag still moves the selection as for any other object.

    Box, lasso and circle select are not covered: they select a splat only by its Empty, which is
    drawn as tiny plain axes at the object origin.
"""

import bpy
from bpy_extras import view3d_utils

from vray_blender import features
from vray_blender.features import Feature
from vray_blender.utils import splat_preview


# The keymaps holding Blender's view3d.select click items, in both the Blender and the
# Industry Compatible keymap presets.
_SELECT_KEYMAPS = ("3D View", "3D View Tool: Tweak", "3D View Tool: Tweak (fallback)")

# The view3d.select properties which decide how a click changes the selection.
_SELECT_PROPS = ("extend", "deselect", "toggle", "enumerate", "center", "select_passthrough")

# The object types scene.ray_cast sees. Objects of other types are found with Blender's own pick.
_RAY_CAST_TYPES = {'MESH', 'CURVE', 'SURFACE', 'META', 'FONT'}

# How many objects which don't hide the preview a view ray may pass through.
_MAX_RAY_CASTS = 8

# Small step past a ray hit, so that the next cast does not hit the same surface again.
_RAY_STEP = 1e-4

# (keymap, keymap item) pairs added by this module.
_keymapItems = []


def _modifierMatches(itemModifier: int, pressed: bool) -> bool:
    # -1 is KM_ANY
    return itemModifier == -1 or bool(itemModifier) == pressed


def _matchingSelectProps(context: bpy.types.Context, keymapName: str, event: bpy.types.Event):
    """ The properties of the active view3d.select item of 'keymapName' bound to 'event', or None.
        Looked up on every event, so that the keymap preset, the select mouse button and the
        user's own keymap changes are always honoured.
    """
    keymap = context.window_manager.keyconfigs.user.keymaps.get(keymapName)
    if keymap is None:
        return None

    for item in keymap.keymap_items:
        if item.idname != 'view3d.select' or not item.active or item.key_modifier != 'NONE':
            continue
        if item.type != event.type or item.value != event.value:
            continue
        if not item.any and not (_modifierMatches(item.shift, event.shift)
                                 and _modifierMatches(item.ctrl, event.ctrl)
                                 and _modifierMatches(item.alt, event.alt)
                                 and _modifierMatches(item.oskey, event.oskey)
                                 and _modifierMatches(item.hyper, event.hyper)):
            continue
        return {prop: getattr(item.properties, prop) for prop in _SELECT_PROPS}

    return None


def _looksThrough(obj: bpy.types.Object, space3d: bpy.types.SpaceView3D) -> bool:
    """ True for an object which does not hide the preview behind it from a click. """
    if obj.hide_select or obj.display_type in {'WIRE', 'BOUNDS'}:
        return True
    return bool(space3d.local_view) and not obj.original.local_view_get(space3d)


def _viewRay(context: bpy.types.Context, mouse):
    """ (origin, unit direction) of the view ray through the mouse. """
    region, rv3d = context.region, context.region_data
    return (view3d_utils.region_2d_to_origin_3d(region, rv3d, mouse),
            view3d_utils.region_2d_to_vector_3d(region, rv3d, mouse))


def _isOccluded(context: bpy.types.Context, mouse, worldPoint) -> bool:
    """ True when scene geometry lies in front of 'worldPoint' along the view ray through the
        mouse, so that the click belongs to that geometry rather than to the splat.
    """
    space3d = context.space_data
    if splat_preview.isXRay(space3d.shading):
        return False

    origin, direction = _viewRay(context, mouse)
    remaining = (worldPoint - origin).dot(direction)
    depsgraph = context.evaluated_depsgraph_get()

    for _ in range(_MAX_RAY_CASTS):
        if remaining <= 0.0:
            return False
        hit, location, _normal, _index, hitObj, _matrix = context.scene.ray_cast(depsgraph, origin, direction,
                                                                                distance=remaining)
        if not hit:
            return False
        if not _looksThrough(hitObj, space3d):
            return True
        remaining -= (location - origin).length + _RAY_STEP
        origin = location + direction * _RAY_STEP

    return False


def _nativePick(context: bpy.types.Context, mouse) -> bpy.types.Object | None:
    """ The object Blender's own click selection finds under the mouse. The selection is left as
        it was.
    """
    viewLayer = context.view_layer
    selected = context.selected_objects
    active = viewLayer.objects.active
    found = None
    try:
        for obj in selected:
            obj.select_set(False)
        # With no active object, the pick does not cycle on from it to the objects behind.
        viewLayer.objects.active = None
        bpy.ops.view3d.select(location=(int(mouse[0]), int(mouse[1])))
        found = viewLayer.objects.active
    finally:
        if found is not None:
            found.select_set(False)
        for obj in selected:
            obj.select_set(True)
        viewLayer.objects.active = active
    return found


def _isNonGeometryInFront(context: bpy.types.Context, mouse, worldPoint) -> bool:
    """ True when Blender's own pick finds an object which scene.ray_cast cannot see (a light,
        camera, Empty etc.) and which is nearer to the viewer than 'worldPoint'. Such an object
        is drawn from its origin, so the origin decides its depth.
    """
    obj = _nativePick(context, mouse)
    if obj is None or obj.vray.isVRayGaussian or obj.type in _RAY_CAST_TYPES:
        return False

    origin, direction = _viewRay(context, mouse)
    return (obj.matrix_world.translation - origin).dot(direction) < (worldPoint - origin).dot(direction)


def _applySelect(context: bpy.types.Context, obj: bpy.types.Object, props: dict):
    """ Change the selection the way view3d.select does for a click on 'obj'. """
    viewLayer = context.view_layer

    if props['extend']:
        obj.select_set(True)
    elif props['deselect']:
        obj.select_set(False)
    elif props['toggle']:
        if not obj.select_get():
            obj.select_set(True)
        elif obj == viewLayer.objects.active:
            obj.select_set(False)
    else:
        for other in context.selected_objects:
            if other != obj:
                other.select_set(False)
        obj.select_set(True)

    if obj.select_get():
        viewLayer.objects.active = obj


class VRAY_OT_select_splat(bpy.types.Operator):
    """ Select a Gaussian splat by clicking its viewport preview """
    bl_idname = "vray.select_splat"
    bl_label = "Select Gaussian Splat"
    bl_options = {'REGISTER', 'UNDO', 'INTERNAL'}

    keymap_name: bpy.props.StringProperty(
        description="The keymap whose view3d.select items decide how the click selects",
        options={'HIDDEN', 'SKIP_SAVE'}
    )

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and context.region_data is not None

    def invoke(self, context, event):
        props = _matchingSelectProps(context, self.keymap_name, event)
        # Blender's own pick lists the objects under the mouse (enumerate) or picks by the object
        # origins (center), which include the splat's Empty.
        if props is None or props['enumerate'] or props['center']:
            return {'PASS_THROUGH'}

        mouse = (event.mouse_region_x, event.mouse_region_y)
        hit = splat_preview.pickSplat(context, mouse)
        if hit is None or _isOccluded(context, mouse, hit[1]) or _isNonGeometryInFront(context, mouse, hit[1]):
            return {'PASS_THROUGH'}

        obj = hit[0]
        if event.value != 'PRESS':
            _applySelect(context, obj, props)
            return {'FINISHED'}

        # A press may start a drag, e.g. one which moves the selection. Running modally until the
        # drag or the release keeps view3d.select from the press, but leaves Blender to detect the
        # click and the drag.
        self._objName = obj.name
        self._button = event.type
        plainSelect = not (props['extend'] or props['deselect'] or props['toggle'])
        # Pressing an already selected object keeps the selection, so that a drag moves all of it.
        # The other objects are deselected on release.
        self._selectOnRelease = plainSelect and props['select_passthrough'] and obj.select_get()
        if not self._selectOnRelease:
            _applySelect(context, obj, props)

        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL', 'PASS_THROUGH'}

    def modal(self, context, event):
        if event.value == 'CLICK_DRAG':
            # The drag is left to Blender.
            return {'CANCELLED' if self._selectOnRelease else 'FINISHED', 'PASS_THROUGH'}

        if event.type == self._button and event.value == 'RELEASE':
            if self._selectOnRelease and (obj := bpy.data.objects.get(self._objName)):
                _applySelect(context, obj, dict.fromkeys(_SELECT_PROPS, False))
            # Handling the release also keeps the press from becoming a click, which would select
            # a second time.
            return {'FINISHED', 'PASS_THROUGH'}

        # Blender detects the drag from the mouse moves.
        return {'PASS_THROUGH'}


def _registerKeymaps():
    if bpy.app.background:
        # In headless mode, no keymaps can be used
        return

    keymaps = bpy.context.window_manager.keyconfigs.addon.keymaps
    for name in _SELECT_KEYMAPS:
        keymap = keymaps.get(name) or keymaps.new(name=name, space_type='VIEW_3D')
        # Every press and click with any modifiers: the operator itself finds out whether the
        # event selects (see _matchingSelectProps).
        for button in ('LEFTMOUSE', 'RIGHTMOUSE'):
            for value in ('PRESS', 'CLICK'):
                item = keymap.keymap_items.new(VRAY_OT_select_splat.bl_idname, button, value, any=True)
                item.properties.keymap_name = name
                _keymapItems.append((keymap, item))


def _unregisterKeymaps():
    for keymap, item in _keymapItems:
        keymap.keymap_items.remove(item)
    _keymapItems.clear()


def register():
    if features.isEnabled(Feature.GAUSSIAN_SPLATS):
        bpy.utils.register_class(VRAY_OT_select_splat)
        _registerKeymaps()


def unregister():
    if features.isEnabled(Feature.GAUSSIAN_SPLATS):
        _unregisterKeymaps()
        bpy.utils.unregister_class(VRAY_OT_select_splat)
