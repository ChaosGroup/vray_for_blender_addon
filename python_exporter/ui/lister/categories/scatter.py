# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

# Chaos Scatter section: lists the scatter carrier objects in the scene and edits their
# ChaosScatterSettings propgroup. Column set follows the Chaos Scatter Lister in V-Ray for
# Maya (Type / Seed / Count / density / collisions) plus the distribute-on and instanced-model
# lists that the Corona lister exposes for the same objects.
#
# 'chaos_scatter' is registered by the separate Chaos Scatter addon; while that addon is
# disabled the whole tab is hidden rather than shown empty - see isAvailable below.

import bpy

from vray_blender.exporting import tools
from vray_blender.ui.lister.core import ListerCategory, ColumnSpec, drawSelectCell, drawNameCell


# Per scatter type ('1' surfaces, '2' bounding box): the sub-propgroup and attribute holding the
# instance count, the density toggle and the density reference size. Spline scatters ('0') are
# driven by spacing instead and so have no entry - unlike the Maya lister, whose surface-only
# Count and Square Size columns keep showing surface values on spline and volume rows.
_COUNT_ATTRS   = {'1': ('surface', 'surface_random_count'),        '2': ('volume', 'volume_random_count')}
_DENSITY_ATTRS = {'1': ('surface', 'surface_random_use_density'),  '2': ('volume', 'volume_random_use_density')}
_EDGE_ATTRS    = {'1': ('surface', 'surface_random_edge_size'),    '2': ('volume', 'volume_random_edge_size')}


def _isUvMapSurface(propGroup) -> bool:
    """ A surface scatter laying instances out on a UV pattern instead of randomly. Count,
        density and edge size are all random-mode controls, so they do not apply to it -
        ui._drawSurface drops them from the properties panel in this mode too. """
    return propGroup.scatter_type == '1' and propGroup.surface.surface_scatter_mode == '1'


def _typedField(propGroup, attrs: dict):
    """ The (sub-propgroup, attribute) a type-dependent column binds to for this row, or None
        when the column does not apply to the row's scatter type. """
    if _isUvMapSurface(propGroup):
        return None
    if (entry := attrs.get(propGroup.scatter_type)) is None:
        return None
    group, attr = entry
    return getattr(propGroup, group), attr


def _makeTypedCell(attrs: dict):
    def draw(row, obj, propGroup):
        if (field := _typedField(propGroup, attrs)) is None:
            row.label(text="")
            return
        row.prop(field[0], field[1], text="")
    return draw


def _makeTypedSort(attrs: dict):
    def sortValue(obj, propGroup):
        field = _typedField(propGroup, attrs)
        return getattr(field[0], field[1]) if field is not None else None
    return sortValue


def _drawAmount(row, obj, propGroup):
    """ What sets the layout, which is a different property per distribution: spacing along the
        curve for spline scatters, the grid pattern for UV-map surfaces, an instance count for
        the random surface / volume ones. Exactly one applies per row, so they share a column
        instead of each leaving the others' rows blank. """
    if propGroup.scatter_type == '0':
        row.prop(propGroup.spline, 'spline_spacing', text="")
        return
    if _isUvMapSurface(propGroup):
        row.prop(propGroup.surface, 'surface_map_pattern', text="")
        return
    if (field := _typedField(propGroup, _COUNT_ATTRS)) is None:
        row.label(text="")
        return
    row.prop(field[0], field[1], text="")


def _amountValue(obj, propGroup):
    if propGroup.scatter_type == '0':
        return propGroup.spline.spline_spacing
    if _isUvMapSurface(propGroup):
        return propGroup.surface.surface_map_pattern
    field = _typedField(propGroup, _COUNT_ATTRS)
    return getattr(field[0], field[1]) if field is not None else None


def _edgeSizeEnabled(obj, propGroup):
    """ Edge Size is the reference size for density-per-area, so it only applies while the
        type's density toggle is on - the same gate ui._drawSurface/_drawVolume use. """
    if (field := _typedField(propGroup, _DENSITY_ATTRS)) is None:
        return False
    return bool(getattr(field[0], field[1]))


def _collisionSpacingEnabled(obj, propGroup):
    return propGroup.avoid_collisions


def _drawPreviewMode(row, obj, propGroup):
    row.prop(propGroup.display, 'preview_mode', text="")


def _previewModeValue(obj, propGroup):
    return propGroup.display.preview_mode


def _drawDisplayLimit(row, obj, propGroup):
    row.prop(propGroup.display, 'display_limit', text="")


def _displayLimitValue(obj, propGroup):
    return propGroup.display.display_limit


def _drawCameraClipping(row, obj, propGroup):
    row.prop(propGroup.camera_clipping, 'camera_clipping_mode', text="")


def _cameraClippingValue(obj, propGroup):
    return propGroup.camera_clipping.camera_clipping_mode


def _cameraClippingEnabled(obj, propGroup):
    """ The camera choice only means anything while clipping is switched on. """
    return propGroup.camera_clipping.camera_clipping_enabled


def _drawDisplayPercentage(row, obj, propGroup):
    row.prop(propGroup.display, 'display_percentage', text="")


def _displayPercentageValue(obj, propGroup):
    return propGroup.display.display_percentage


def _instanceCount(obj: bpy.types.Object) -> int:
    """ Instances baked into the carrier by the last preview recompute. Read off the carrier
        datablock rather than chaos_scatter.apply.getStatus(), which holds the same number but is
        runtime-only, so every row would read 0 until a recompute ran after opening a file.
    """
    points = getattr(obj.data, 'points', None)
    return len(points) if points is not None else len(obj.data.vertices)


def _drawInstances(row, obj, propGroup):
    # A button, like the reference cells: it gives the same outline and cell height as the
    # editable columns (a box() draws taller and breaks the row's alignment). The count is the
    # carrier's own output, so the click selects the carrier.
    row.operator("vray.lister_select", text=f"{_instanceCount(obj):,}").object_name = obj.name


def _instanceCountValue(obj, propGroup):
    return _instanceCount(obj)


def _sourceNames(propGroup, collection: str) -> list:
    """ Names of what a distribute-on or instanced-model list points at. A model can be a whole
        collection, in which case its 'object' pointer is unused. """
    sources = [i.collection if collection == 'models' and i.source_type == 'COLLECTION' else i.object
               for i in getattr(propGroup, collection)]
    return [s.name for s in sources if s is not None]


def _makeRefListCell(collection: str, panel: str):
    """ A distribute-on or instanced-model list compressed to one cell: the first entry plus a
        '+N' overflow count. A scatter with an empty list produces no instances at all, which the
        properties panel flags too, so an empty cell is marked rather than left blank.
        Clicking opens the full list for editing in a popover.
    """
    def draw(row, obj, propGroup):
        names = _sourceNames(propGroup, collection)
        if not names:
            text = "None"
        else:
            text = names[0] if len(names) == 1 else f"{names[0]} +{len(names) - 1}"
        # The popover and the chaos_scatter list operators in it read the carrier from context.object
        row.context_pointer_set("object", obj)
        row.popover(panel=panel, text=text, icon='NONE' if names else 'INFO')
    return draw


def _makeRefListSort(collection: str):
    def sortValue(obj, propGroup):
        names = _sourceNames(propGroup, collection)
        return names[0] if names else None
    return sortValue


class _ScatterListPopover(bpy.types.Panel):
    """ One scatter's distribute-on or model list, drawn with the Chaos Scatter addon's own
        list widget and add/remove/move buttons, so frequencies and factors can be edited here. """
    bl_space_type = 'PREFERENCES'
    bl_region_type = 'HEADER'
    bl_ui_units_x = 16
    group = ''

    def draw(self, context):
        from chaos_scatter import ui as scatterUi

        cs = context.object.chaos_scatter
        scatterUi._drawListPanel(self.layout, cs, self.group, f"CSCATTER_UL_{self.group}", f"{self.group}_active_index")

        items = getattr(cs, self.group)
        index = getattr(cs, f"{self.group}_active_index")
        item = items[index] if 0 <= index < len(items) else None
        # A collection model has no single object to select. Target items have no source_type.
        if item is not None and item.object is not None and getattr(item, 'source_type', 'OBJECT') == 'OBJECT':
            op = self.layout.operator("vray.lister_select", text=f"Select {item.object.name}",
                                      icon='RESTRICT_SELECT_OFF')
            op.object_name = item.object.name


class VRAY_PT_lister_scatter_targets(_ScatterListPopover):
    bl_idname = "VRAY_PT_lister_scatter_targets"
    bl_label = "Distribute On"
    group = 'targets'


class VRAY_PT_lister_scatter_models(_ScatterListPopover):
    bl_idname = "VRAY_PT_lister_scatter_models"
    bl_label = "Models"
    group = 'models'


def getRegClasses():
    return (VRAY_PT_lister_scatter_targets, VRAY_PT_lister_scatter_models)


class ChaosScatterCategory(ListerCategory):
    id = 'CHAOS_SCATTER'
    label = "Chaos Scatter"
    icon = 'OUTLINER_OB_POINTCLOUD'
    enumIndex = 12
    # Most scatter columns live in sub-groups (surface, display, camera_clipping, ...)
    copyNested = True

    def isAvailable(self):
        # 'chaos_scatter' is registered on Object by the Chaos Scatter addon. Without it no
        # object can be a scatter, so the tab would only ever be empty - hide it entirely.
        return hasattr(bpy.types.Object, 'chaos_scatter')

    def enumerate(self, context):
        return [o for o in context.scene.objects if tools.isObjectChaosScatter(o)]

    def groupKey(self, obj):
        return 'SCATTER'

    def groupLabel(self, key):
        return "Chaos Scatter"

    def groupOrder(self):
        return ['SCATTER']

    def getPropGroup(self, obj):
        return getattr(obj, 'chaos_scatter', None)

    def columns(self, key):
        return [
            ColumnSpec('select', "", draw=drawSelectCell, fixedWidth=1.5, center=True),
            ColumnSpec('name', "Name", draw=drawNameCell, width=2.0),
            ColumnSpec('scatter_type', "Type", attr='scatter_type', width=2.0),
            ColumnSpec('targets', "Distribute On",
                       draw=_makeRefListCell('targets', VRAY_PT_lister_scatter_targets.bl_idname),
                       sortValue=_makeRefListSort('targets'), width=2.0),
            ColumnSpec('models', "Models",
                       draw=_makeRefListCell('models', VRAY_PT_lister_scatter_models.bl_idname),
                       sortValue=_makeRefListSort('models'), width=2.0),
            ColumnSpec('instances', "Instances", draw=_drawInstances,
                       sortValue=_instanceCountValue, width=1.2),
            ColumnSpec('count', "Count / Spacing / Pattern", draw=_drawAmount,
                       sortValue=_amountValue, width=2.2),
            # A hard cap on top of Count rather than a second amount to set, and it sits at its
            # 1,000,000 default on almost every scatter - off by default, available in the picker.
            ColumnSpec('instance_count_limit', "Limit", attr='instance_count_limit', width=1.4,
                       defaultHidden=True),
            ColumnSpec('preview_mode', "Preview As", draw=_drawPreviewMode,
                       sortValue=_previewModeValue, width=1.6),
            ColumnSpec('display_percentage', "Display %", draw=_drawDisplayPercentage,
                       sortValue=_displayPercentageValue, width=1.4),
            ColumnSpec('display_limit', "Max Displayed", draw=_drawDisplayLimit,
                       sortValue=_displayLimitValue, width=1.5, defaultHidden=True),
            ColumnSpec('seed', "Seed", attr='seed', width=1.0, defaultHidden=True),
            ColumnSpec('camera_clipping', "Camera Clipping", draw=_drawCameraClipping,
                       sortValue=_cameraClippingValue, width=1.8, defaultHidden=True,
                       enabled=_cameraClippingEnabled),
            ColumnSpec('density', "Density", draw=_makeTypedCell(_DENSITY_ATTRS),
                       sortValue=_makeTypedSort(_DENSITY_ATTRS), width=0.9, center=True,
                       defaultHidden=True),
            ColumnSpec('edge_size', "Edge Size", draw=_makeTypedCell(_EDGE_ATTRS),
                       sortValue=_makeTypedSort(_EDGE_ATTRS), width=1.2, defaultHidden=True,
                       enabled=_edgeSizeEnabled),
            ColumnSpec('avoid_collisions', "Collisions", attr='avoid_collisions', width=1.0,
                       defaultHidden=True),
            ColumnSpec('avoid_collisions_spacing', "Collision Spacing",
                       attr='avoid_collisions_spacing', width=1.4, defaultHidden=True,
                       enabled=_collisionSpacingEnabled),
        ]


category = ChaosScatterCategory()
