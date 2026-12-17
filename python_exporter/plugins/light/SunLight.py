# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import math

import bpy
from mathutils import Matrix, Vector

from vray_blender.lib import blender_utils, plugin_utils, export_utils, night_sky
from vray_blender.lib.defs import  ExporterContext, PluginDesc
from vray_blender.nodes.utils import getUpdateCallbackPropertyContext


plugin_utils.loadPluginOnModule(globals(), __name__)


def nodeUpdate(node: bpy.types.Node):
    if node.mute:
        node.mute = False


def sunPositionEnabled(propGroup, node):
    return hasattr(bpy.context.scene, 'sun_pos_properties')


def sunPositionAvailable(propGroup, node):
    """ The Sun Position extension drives this sun. """
    from vray_blender.plugins.light.light_tools import _resolveLight
    return night_sky.getSunPositionProps(bpy.context.scene, _resolveLight(propGroup)) is not None


def useOwnLocationTime(propGroup, node):
    return not (propGroup.use_sun_position and sunPositionAvailable(propGroup, node))


def locationTimeFieldsUsed(propGroup, node):
    """ The sun placement or the PRG sky moon and stars read the location and time fields. """
    nightSky = (propGroup.moon_on or propGroup.stars_on) and (propGroup.sky_model == '5')
    return useOwnLocationTime(propGroup, node) and (propGroup.sun_from_location or nightSky)


def sunFollowsLocationTime(propGroup, node):
    return propGroup.sun_from_location and useOwnLocationTime(propGroup, node)


_FOLLOW_TARGET = "V-Ray Sun Follow Target"


def _setLocks(locks, value: bool):
    if tuple(locks) != (value,) * 3:
        locks[:] = (value,) * 3


def _lockSun(sunObj: bpy.types.Object, locked: bool):
    """ Lock the transform placed from the location and time. A locked sun with a target follows
        the target through a Copy Location constraint. """
    target = night_sky.getSunTarget(sunObj) if locked else None
    constraint = sunObj.constraints.get(_FOLLOW_TARGET)

    if target and not constraint:
        constraint = sunObj.constraints.new('COPY_LOCATION')
        constraint.name = _FOLLOW_TARGET
        constraint.use_offset = True
        # Keep before Track To.
        sunObj.constraints.move(len(sunObj.constraints) - 1, 0)
    elif constraint and not target:
        matrix = sunObj.matrix_world.copy()
        sunObj.constraints.remove(constraint)
        sunObj.matrix_world = matrix

    if target and (constraint.target != target):
        constraint.target = target

    _setLocks(sunObj.lock_rotation, locked)
    _setLocks(sunObj.lock_location, target is not None)


def placeSun(scene: bpy.types.Scene, sunObj: bpy.types.Object, propGroup):
    """ Place the sun from the location and time. A sun that follows its target moves to
        sun_distance from it, any other sun turns in place. """
    locTime = night_sky.getLocationTime(scene, sunObj.data, propGroup)
    azimuth, elevation = night_sky.computeSunAzimuthElevation(locTime)
    direction = night_sky.skyDirection(azimuth, elevation, locTime.northAngle)

    if sunObj.constraints.get(_FOLLOW_TARGET):
        # The follow constraint adds the target location.
        location = direction * propGroup.sun_distance
        if (sunObj.location - location).length > 1e-6:
            sunObj.location = location
    else:
        # A light shines along its -Z, so +Z points at the sun.
        matrix = sunObj.matrix_world
        matrix = Matrix.LocRotScale(matrix.translation, direction.to_track_quat('Z', 'Y'), matrix.to_scale())
        if _matricesDiffer(sunObj.matrix_world, matrix):
            sunObj.matrix_world = matrix


def _matricesDiffer(a: Matrix, b: Matrix):
    return any(abs(x - y) > 1e-6 for rowA, rowB in zip(a, b) for x, y in zip(rowA, rowB))


def onLocationTimeUpdate(src, context, attrName):
    propCtx = getUpdateCallbackPropertyContext(src, 'SunLight')
    propGroup = propCtx.propGroup
    # Animated sockets also write to the evaluated copy.
    if propGroup.id_data.is_evaluated:
        return

    follows = sunFollowsLocationTime(propGroup, propCtx.node)
    if not (follows or (attrName in ('sun_from_location', 'use_sun_position'))):
        return

    from vray_blender.plugins.light.light_tools import _resolveLight
    light = _resolveLight(propGroup)
    suns = [obj for obj in context.scene.objects if obj.data == light]

    if follows and (attrName == 'sun_from_location') and suns and (target := night_sky.getSunTarget(suns[0])):
        # Keep the current distance to the target.
        propGroup.sun_distance = (suns[0].matrix_world.translation - target.matrix_world.translation).length

    for obj in suns:
        _lockSun(obj, follows)
        if follows:
            placeSun(context.scene, obj, propGroup)


# Runs on the render thread too. Keep constraint changes out of here.
@bpy.app.handlers.persistent
def _onFrameChangePost(scene, depsgraph=None):
    from vray_blender.lib.lib_utils import getLightPluginType, getLightPropGroup

    # Only an animated sun moves on a frame change, and scenes have few lights, so start from those.
    for light in bpy.data.lights:
        if not (light.animation_data or (light.node_tree and light.node_tree.animation_data)):
            continue
        if getLightPluginType(light) != 'SunLight':
            continue
        propGroup = getLightPropGroup(light, 'SunLight')
        if (not propGroup.sun_from_location) or (propGroup.use_sun_position and night_sky.getSunPositionProps(scene, light)):
            continue

        if not (obj := blender_utils.getObjectOfData(light)):
            continue
        # Read the evaluated light. A render depsgraph does not write animated values back.
        placeSun(scene, obj, getLightPropGroup(obj.evaluated_get(depsgraph).data if depsgraph else light, 'SunLight'))
        # An animated socket can move the sun mid-evaluation, after its transform was evaluated.
        if depsgraph and _matricesDiffer(obj.evaluated_get(depsgraph).matrix_basis, obj.matrix_basis):
            obj.update_tag(refresh={'OBJECT'})


def _timeZoneOffsets(propGroup, attrName):
    return [float(item.identifier) for item in propGroup.bl_rna.properties[attrName].enum_items]


def getTimeZoneMenu(propGroup, attrName):
    """ The zone nearest to stars_time_zone. """
    offsets = _timeZoneOffsets(propGroup, attrName)
    return min(range(len(offsets)), key=lambda i: abs(offsets[i] - propGroup.stars_time_zone))


def setTimeZoneMenu(propGroup, attrName, value):
    propGroup.stars_time_zone = _timeZoneOffsets(propGroup, attrName)[value]


def widgetDrawNightSkyWarning(context, layout, propGroup, widgetAttr):
    if propGroup.sky_model != '5':
        layout.label(text="Requires the PRG Clear Sky model", icon='ERROR')


def widgetDrawMoonOverrides(context, layout, propGroup, widgetAttr):
    from vray_blender.lib.draw_utils import UIPainter
    from vray_blender.nodes.utils import getNodeOfPropGroup
    from vray_blender.plugins import getPluginModule

    painter = UIPainter(context, getPluginModule('SunLight'), propGroup, getNodeOfPropGroup(propGroup))
    for attr, label in (("azimuth", "Azimuth"), ("elevation", "Elevation"), ("phase", "Phase"), ("rotation", "Rotation")):
        col = layout.column(align=True, heading=label)
        col.use_property_split = True
        row = col.row(align=True)
        painter.drawAttr(row, f"moon_override_{attr}", "")
        valueRow = row.row(align=True)
        valueRow.active = getattr(propGroup, f"moon_override_{attr}")
        painter.drawAttr(valueRow, f"moon_{attr}", "")

    layout.separator()
    row = layout.row()
    row.use_property_split = False
    row.prop(context.window_manager.vray, 'edit_moon', toggle=True, icon='GIZMO')


def exportCustom(ctx: ExporterContext, pluginDesc: PluginDesc):
    if ctx.commonSettings.isGpu and ctx.interactive:
        # During GPU IPR, changes made to cloud properties are not applied automatically.
        # Toggling SunLight.enabled forces these changes to apply.
        sunLightEnabled = pluginDesc.node.SunLight.enabled if pluginDesc.node else pluginDesc.vrayPropGroup.enabled
        plugin_utils.updateValue(ctx.renderer, pluginDesc.name, "enabled", not sunLightEnabled)

    return export_utils.exportPluginCommon(ctx, pluginDesc)


def _getMoonSunLight(context: bpy.types.Context):
    """ The SunLight propGroup of the active object, if it is a sun with a drawn moon. """
    from vray_blender.lib.lib_utils import getLightPluginType, getLightPropGroup

    obj = context.active_object
    if (obj is None) or (obj.type != 'LIGHT') or (getLightPluginType(obj.data) != 'SunLight'):
        return None
    propGroup = getLightPropGroup(obj.data, 'SunLight')
    return propGroup if night_sky.isMoonDrawn(propGroup) else None


_MOON_DRAG_ATTRS = ('moon_override_azimuth', 'moon_azimuth', 'moon_override_elevation', 'moon_elevation')


def dragMoonTo(context: bpy.types.Context, propGroup, mouseCoord):
    """ Override the moon azimuth and elevation to put the moon under the mouse. """
    from bpy_extras import view3d_utils

    moon = night_sky.getMoonPlacement(context.scene, context.active_object, propGroup)
    origin = view3d_utils.region_2d_to_origin_3d(context.region, context.region_data, mouseCoord)
    ray = view3d_utils.region_2d_to_vector_3d(context.region, context.region_data, mouseCoord)
    radius = (moon.center - moon.targetPos).length

    # Of the two ray-sphere hits take the one nearer the moon; a miss takes the closest point.
    along = (moon.targetPos - origin).dot(ray)
    closest = origin + ray * along
    offCenter = (closest - moon.targetPos).length
    if offCenter < radius:
        half = math.sqrt(radius * radius - offCenter * offCenter)
        point = min((closest - ray * half, closest + ray * half), key=lambda p: (p - moon.center).length)
    else:
        point = closest

    azimuth, elevation = night_sky.skyAzimuthElevation(point - moon.targetPos, moon.northAngle)
    propGroup.moon_override_azimuth = True
    propGroup.moon_azimuth = azimuth
    propGroup.moon_override_elevation = True
    propGroup.moon_elevation = elevation


class VRAY_OT_move_moon(bpy.types.Operator):
    bl_idname = 'vray.move_moon'
    bl_label = "Move Moon"
    bl_description = "Drag the moon of the active sun. Overrides the moon azimuth and elevation"
    bl_options = {'UNDO', 'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return (context.area is not None) and (context.area.type == 'VIEW_3D') and (_getMoonSunLight(context) is not None)

    def invoke(self, context, event):
        propGroup = _getMoonSunLight(context)
        self.initialValues = [getattr(propGroup, attr) for attr in _MOON_DRAG_ATTRS]
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if (propGroup := _getMoonSunLight(context)) is None:
            return {'CANCELLED'}

        if event.type == 'MOUSEMOVE':
            dragMoonTo(context, propGroup, (event.mouse_region_x, event.mouse_region_y))
        elif ((event.type == 'LEFTMOUSE') and (event.value == 'RELEASE')) or \
                ((event.type in {'RET', 'NUMPAD_ENTER'}) and (event.value == 'PRESS')):
            return {'FINISHED'}
        elif (event.type in {'RIGHTMOUSE', 'ESC'}) and (event.value == 'PRESS'):
            self.cancel(context)
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        if (propGroup := _getMoonSunLight(context)) is not None:
            for attr, value in zip(_MOON_DRAG_ATTRS, self.initialValues):
                setattr(propGroup, attr, value)


class VRAY_GGT_sun_light_moon(bpy.types.GizmoGroup):
    """ Drag the moon of the selected sun while "Edit in Viewport" is on. """
    bl_idname = 'VRAY_GGT_sun_light_moon'
    bl_label = 'V-Ray Sun Moon'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'WINDOW'
    bl_options = {'3D', 'PERSISTENT'}

    @classmethod
    def poll(cls, context):
        from vray_blender.lib.engine_utils import pollEngine

        obj = context.active_object
        return pollEngine(context) and context.window_manager.vray.edit_moon and \
            (obj is not None) and obj.select_get() and obj.visible_get() and \
            (_getMoonSunLight(context) is not None)

    def setup(self, context):
        gizmo = self.gizmos.new('GIZMO_GT_move_3d')
        gizmo.draw_style = 'RING_2D'
        gizmo.draw_options = {'ALIGN_VIEW'}
        gizmo.color = context.preferences.themes[0].view_3d.light[:3]
        gizmo.alpha = 0.5
        gizmo.color_highlight = (1.0, 1.0, 1.0)
        gizmo.alpha_highlight = 1.0
        gizmo.scale_basis = 0.2
        gizmo.use_draw_modal = True
        gizmo.target_set_operator(VRAY_OT_move_moon.bl_idname)
        self.moonGizmo = gizmo

    def draw_prepare(self, context):
        moon = night_sky.getMoonPlacement(context.scene, context.active_object, _getMoonSunLight(context))
        self.moonGizmo.matrix_basis = Matrix.Translation(moon.center)


class VRAY_OT_select_moon_sun(bpy.types.Operator):
    bl_idname = 'vray.select_moon_sun'
    bl_label = "Select Sun"
    bl_description = "Select the sun of this moon. Shift adds it to the selection"
    bl_options = {'UNDO', 'INTERNAL'}

    sun: bpy.props.StringProperty()

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def invoke(self, context, event):
        obj = context.view_layer.objects.get(self.sun)
        if (obj is None) or not obj.visible_get() or obj.hide_select:
            return {'CANCELLED'}

        if event.shift:
            obj.select_set(True)
            context.view_layer.objects.active = obj
        else:
            blender_utils.selectObject(obj)
        return {'FINISHED'}


class VRAY_GT_moon_select(bpy.types.Gizmo):
    """ An invisible click target over every drawn moon. """
    bl_idname = 'VRAY_GT_moon_select'

    __slots__ = ('operatorProps',)

    def draw(self, context):
        pass

    def test_select(self, context, location):
        from bpy_extras import view3d_utils
        from vray_blender.ui.draw_callbacks import getDrawnMoons

        region, regionData = context.region, context.region_data
        mouse = Vector(location)
        editedSun = context.active_object.name if (context.active_object and context.window_manager.vray.edit_moon) else None

        for sunName, center, radius in getDrawnMoons():
            if sunName == editedSun:
                continue
            center2d = view3d_utils.location_3d_to_region_2d(region, regionData, center)
            edge2d = view3d_utils.location_3d_to_region_2d(region, regionData, center + regionData.view_rotation @ Vector((radius, 0.0, 0.0)))
            if (center2d is None) or (edge2d is None):
                continue
            if (mouse - center2d).length <= max((edge2d - center2d).length, 6.0):
                self.operatorProps.sun = sunName
                return 0
        return -1


class VRAY_GGT_sun_light_moon_select(bpy.types.GizmoGroup):
    """ Click a moon to select its sun. """
    bl_idname = 'VRAY_GGT_sun_light_moon_select'
    bl_label = 'V-Ray Sun Moon Select'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'WINDOW'
    bl_options = {'3D', 'PERSISTENT'}

    @classmethod
    def poll(cls, context):
        from vray_blender.lib.engine_utils import pollEngine

        overlay = context.space_data.overlay
        return pollEngine(context) and (context.mode == 'OBJECT') and \
            overlay.show_overlays and overlay.show_extras

    def setup(self, context):
        gizmo = self.gizmos.new(VRAY_GT_moon_select.bl_idname)
        gizmo.operatorProps = gizmo.target_set_operator(VRAY_OT_select_moon_sun.bl_idname)


def getRegClasses():
    return (
        VRAY_OT_move_moon,
        VRAY_GGT_sun_light_moon,
        VRAY_OT_select_moon_sun,
        VRAY_GT_moon_select,
        VRAY_GGT_sun_light_moon_select,
    )


def register():
    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)

    blender_utils.addEvent(bpy.app.handlers.frame_change_post, _onFrameChangePost)


def unregister():
    blender_utils.delEvent(bpy.app.handlers.frame_change_post, _onFrameChangePost)

    for regClass in getRegClasses():
        bpy.utils.unregister_class(regClass)
