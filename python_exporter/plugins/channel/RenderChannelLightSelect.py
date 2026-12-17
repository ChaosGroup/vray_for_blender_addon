# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender.exporting import light_export
from vray_blender.exporting.tools import getInputSocketByAttr
from vray_blender.lib.defs import ExporterContext, PluginDesc, AttrPlugin
from vray_blender.lib import  export_utils, plugin_utils
from vray_blender.lib.mixin import VRayOperatorBase
from vray_blender.nodes import slots as Slots

plugin_utils.loadPluginOnModule(globals(), __name__)


# Light path expression presets. The same set V-Ray for Maya, 3ds Max and Cinema 4D offer.
# None is a menu separator.
_LPE_BASIC_SYMBOLS = (
    ("Camera", "C"),
    None,
    ("Reflection", "R"),
    ("Transmission", "T"),
    ("Volume", "V"),
    None,
    ("Diffuse", "D"),
    ("Glossy", "G"),
    ("Singular", "S"),
    ("Straight", "s"),
    None,
    ("Light", "L"),
    ("Emitting object", "O"),
    ("Background", "B"),
    None,
    ("OR", "|"),
    ("Any symbol", "."),
    ("Optional symbol", "?"),
    ("0 or more repetitions", "*"),
    ("1 or more repetitions", "+"),
    ("Group symbols", "()"),
    ("Group events/scatterings/labels", "[]"),
    ("Invert events/scatterings/labels", "[^]"),
    ("Group event, scattering and labels", "<>"),
    ("Label", "''"),
)

_LPE_RENDER_CHANNELS = (
    ("RGB", "C.*"),
    ("Self-illumination", "C[OL]"),
    ("Background", "CB"),
    ("Lighting", "C<RD>L"),
    ("Specular", "C<R[GS]>L"),
    ("GI", "C<RD>(.+L|.*[OB])"),
    ("SSS", "C<TD>(.+L|.*[OB])"),
    ("Reflection", "C<R[GS]>(.+L|.*[OB])"),
    ("Refraction", "C<T[GS]>(.+L|.*[OB])"),
    ("Atmosphere", "CV.*"),
)

_LPE_LIGHT_SELECTS = (
    ("Direct Illumination", "CRL"),
    ("Direct Diffuse", "C<RD>L"),
    ("Direct Specular", "C<R[GS]>L"),
    ("Full", "C.*L"),
    ("Indirect", "CR.+L"),
    ("Indirect Diffuse", "C<RD>.+L"),
    ("Indirect Specular", "C<R[GS]>.+L"),
)

_LPE_MISC = (
    ("Self-illumination, no lights", "CO"),
    ("GI from self-illumination", "C<RD>.*O"),
    ("GI from environment", "C<RD>.*B"),
)

_LPE_OBJECT_MATERIAL_SELECT = (
    ("Indirect for object label 1", "CR'1'.+L"),
    ("Indirect for all object labels but 1 and 2", "CR[^'1''2'].+L"),
    ("RGB for material label 1", "C.'m1'.*"),
    ("Full for light label 1", "C.*<L.'1'>"),
)

_LPE_BOOLEAN_OPERATIONS = (
    ("Complement", "^"),
    ("Intersection", "&"),
    ("Union", "|"),
    ("Subtraction", "-"),
)

# V-Ray only recognizes these at the start of the expression, so they are prepended, not appended.
_LPE_PREFIXES = (
    ("Holdouts (matte surfaces)", "holdouts;"),
    ("Shadow", "shadow;"),
)

# Operator property name -> presets
_LPE_PRESETS = {
    'basic_symbols':          _LPE_BASIC_SYMBOLS,
    'render_channels':        _LPE_RENDER_CHANNELS,
    'light_selects':          _LPE_LIGHT_SELECTS,
    'misc':                   _LPE_MISC,
    'object_material_select': _LPE_OBJECT_MATERIAL_SELECT,
    'boolean_operations':     _LPE_BOOLEAN_OPERATIONS,
    'prefixes':               _LPE_PREFIXES,
}

# Sub-menus of the presets menu, in order. None is a menu separator.
_LPE_PRESETS_MENU = (
    ('basic_symbols',          "Basic Symbols"),
    None,
    ('render_channels',        "Render Channels"),
    ('light_selects',          "Light Selects"),
    ('misc',                   "Misc"),
    ('object_material_select', "Object/Material/Light Select"),
    None,
    ('boolean_operations',     "Boolean Operations"),
    ('prefixes',               "Prefixes"),
)


def _presetEnumProperty(presets, action="Append", where="to"):
    items = [None if p is None else (str(i), f"{p[0]} ({p[1]})", f"{action} {p[1]} {where} the expression")
             for i, p in enumerate(presets)]
    # SKIP_SAVE, or the value picked last time would be restored into the other groups' properties
    # and execute() could no longer tell which one was picked.
    return bpy.props.EnumProperty(items=items, options={'HIDDEN', 'SKIP_SAVE'})


class VRAY_OT_lpe_preset_append(VRayOperatorBase):
    """ Append a preset to the light path expression """
    bl_idname = 'vray.lpe_preset_append'
    bl_label = "Append Light Path Expression Preset"
    bl_options = {'INTERNAL', 'UNDO'}

    owner_type: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    owner_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    node_name:  bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    # One property per preset group, each listed by its own sub-menu
    basic_symbols:          _presetEnumProperty(_LPE_BASIC_SYMBOLS)
    render_channels:        _presetEnumProperty(_LPE_RENDER_CHANNELS)
    light_selects:          _presetEnumProperty(_LPE_LIGHT_SELECTS)
    misc:                   _presetEnumProperty(_LPE_MISC)
    object_material_select: _presetEnumProperty(_LPE_OBJECT_MATERIAL_SELECT)
    boolean_operations:     _presetEnumProperty(_LPE_BOOLEAN_OPERATIONS)
    prefixes:               _presetEnumProperty(_LPE_PREFIXES, "Prepend", "to the start of")

    def execute(self, context):
        if not (slot := Slots.resolveSlotNode(self.owner_type, self.owner_name, self.node_name)):
            return {'CANCELLED'}
        _ntree, node = slot

        # Blender's text field has no cursor position to insert at, so presets go at the end and
        # prefixes at the start.
        propName = next(name for name in _LPE_PRESETS if self.properties.is_property_set(name))
        expression = _LPE_PRESETS[propName][int(getattr(self, propName))][1]
        lightSelect = node.RenderChannelLightSelect

        if propName == 'prefixes':
            if lightSelect.light_path_expression.startswith(expression):
                return {'CANCELLED'}
            lightSelect.light_path_expression = expression + lightSelect.light_path_expression
        else:
            lightSelect.light_path_expression += expression
        return {'FINISHED'}


class VRAY_OT_lpe_presets_menu(VRayOperatorBase):
    """ Append a preset to the light path expression """
    bl_idname = 'vray.lpe_presets_menu'
    bl_label = "Light Path Expression Presets"
    bl_options = {'INTERNAL'}

    owner_type: bpy.props.StringProperty(options={'HIDDEN'})
    owner_name: bpy.props.StringProperty(options={'HIDDEN'})
    node_name:  bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        address = (self.owner_type, self.owner_name, self.node_name)

        def draw(menu, context):
            for entry in _LPE_PRESETS_MENU:
                if entry is None:
                    menu.layout.separator()
                    continue

                propName, label = entry
                op = menu.layout.operator_menu_enum(VRAY_OT_lpe_preset_append.bl_idname, propName, text=label)
                op.owner_type, op.owner_name, op.node_name = address

        context.window_manager.popup_menu(draw, title=self.bl_label)
        return {'FINISHED'}


# Map from light select mode to the name of the channel property that
# has to be exported for Light plugins
_CHANNELS_PROPERTY_MAP = {
    '0':  'channels',             # direct diffuse and specular
    '1':  'channels_raw',         # direct raw
    '2':  'channels_diffuse',     # direct diffuse
    '3':  'channels_specular',    # direct specular
    '4':  'channels_full',        # full
    '5':  'channels',             # indirect diffuse and specular
    '6':  'channels',             # indirect diffuse
    '7':  'channels',             # indirect specular
    '8':  'channels',             # subsurface
    '9':  'channels',             # light path expression
    '12': 'channels',             # direct diffuse shadow
    '13': 'channels'              # direct specular shadow
}


def exportCustom(ctx: ExporterContext, pluginDesc: PluginDesc):
    
    if not (ctx.production or ctx.iprVFB):
        return AttrPlugin()
    
    # This method may be called to export LightSelect world-tree nodes or light select
    # channels created to support the various light select modes.
    lightSelect = pluginDesc.vrayPropGroup
    isNode = bool(lightSelect)
    
    if isNode: 
        # Do not export Light Select nodes in 'full' mode for lights that are already
        # exported in the light mix. This is an optimization to deal with the hard limit
        # of 64 light selects. 
        # TODO: This might change when https://jira-chaos.atlassian.net/browse/VRCORE-152
        # gets implemented (increase the limit to 256).
        if ctx.activeLightMixNode:
            lightMixMode = ctx.activeLightMixNode.RenderChannelLightMix.mode
            
            if lightMixMode in ('individual', 'instanced') and lightSelect.light_select_mode == '4':
                return AttrPlugin()

        # Get a list of lights that should be included in this light select render channel 
        includedLights = []

        if (node := pluginDesc.node) and getInputSocketByAttr(node, 'lights').hasActiveFarLink():
            # The LightSelect node is linked to a selector node. Any selected lights have already
            # been collected in its 'lights' property by the node tree export procedure
            if selectedLightPlugins := pluginDesc.getAttribute('lights'):
                includedLights = [p.auxData['object'] for p in selectedLightPlugins]
        else:
            # No Selector node is connected to the LightSelect node. Export LightSelect node's own data
            includedLights = lightSelect.light_selector.getSelectedItems(ctx.ctx, 'objects')
            
        # Reference the LightSelect in the lights affecter by it
        channelsPropName = _CHANNELS_PROPERTY_MAP[lightSelect.light_select_mode]
        lsPlugin = export_utils.exportPluginCommon(ctx, pluginDesc)

        for objLight in includedLights:
            light_export.linkLightToRenderChannel(ctx, objLight, channelsPropName, lsPlugin)

    else:
        # RenderChannelLightSelect without a node. The calling code has the responsibility
        # to create the links between light objects and light select render channels.
        lsPlugin = export_utils.exportPluginCommon(ctx, pluginDesc)
    
    return lsPlugin


def getRegClasses():
    return (
        VRAY_OT_lpe_preset_append,
        VRAY_OT_lpe_presets_menu,
    )


def register():
    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)


def unregister():
    for regClass in getRegClasses():
        bpy.utils.unregister_class(regClass)
