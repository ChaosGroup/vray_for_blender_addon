# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later


import bpy
import json

from contextlib import contextmanager

from vray_blender import debug
from vray_blender.lib import attribute_types, attribute_utils
from vray_blender.nodes.tools import getInputSocketByAttr
from vray_blender.lib.plugin_utils import getPluginAttr
from vray_blender.lib.engine_utils import isGPUEngine
from vray_blender.lib.sys_utils import importFunction
from vray_blender.lib.condition_processor import evaluateCondition, isCondition

def getAttrLabel(pluginModule, widgetAttr: dict, propGroup, node: bpy.types.Node = None):
    """ Get the label to show for an attribute, searching the definitions at all
        possible levels and also applying conditions.
    """

    label = widgetAttr.get('label', None)

    if isCondition(label):
        # A multi-rule condition
        return evaluateCondition(propGroup, node, label)

    if label:
        # A single-rule condition
        return attribute_utils.formatAttributeName(label)

    if 'layout' in widgetAttr:
        # Containers do not get their labels from their 'name' property because not all
        # containers have it.
        return ""

    attrName = widgetAttr['name']
    attrDesc = getPluginAttr(pluginModule, attrName)

    if not attrDesc:
        debug.printError(f"Failed to draw unknown plugin parameter {pluginModule.ID}::{attrName}")
    elif displayName := attribute_utils.getAttrDisplayName(attrDesc):
        return attribute_utils.formatAttributeName(displayName)

    return attribute_utils.formatAttributeName(attrName)


# Blender's own property-split ratio (UI_ITEM_PROP_SEP_DIVIDE in interface_layout.cc).
PROP_SPLIT_FACTOR = 0.4


def propertySplitRow(layout: bpy.types.UILayout, label: str):
    """ Return the field-side layout of a property-split row whose label column lines up with the
        rows Blender splits by itself.

        Needed only for rows that contain no prop() call and so get no automatic label column - a
        texture slot replaces its value widget with buttons. When the layout is not property-split
        there is no column to match, so fall back to a plain labelled row.
    """
    if not layout.use_property_split:
        row = layout.row(align=True)
        if label:
            row.label(text=label)
        return row

    split = layout.split(factor=PROP_SPLIT_FACTOR, align=True)
    labelCol = split.column(align=True)
    labelCol.alignment = 'RIGHT'
    labelCol.label(text=label or "")
    return split.row(align=True)


def subPanel(layout: bpy.types.UILayout):
    split = layout.split(factor=0.05, align=True)
    split.column()
    panel = split.column(align=True)

    # Right-align labels, left-align the corresponding fields around a vertical line
    panel.use_property_split = True
    return panel


def rollout(layout: bpy.types.UILayout, uniqueID: str, label: str, defaultClosed=True, usePropDataSrc=None, usePropName: str = None,
            panelPropData=None, panelPropName: str = None, headerDraw=None):
    """ Draw a dynamic rollout with an optional enable/disable checkbox.

    Args:
        layout (bpy.types.UILayout): the parent layout
        uniqueID (str): a unique ID which will be associated with the panel's state
        label (str): the label to show for the panel
        defaultClosed(bool): the initial state of the rollout is closed
        usePropDataSrc: data source for the checkbox property
        usePropName: the name of the checkbox property
        panelPropData: optional data source whose BoolProperty stores the open/closed
            state. When provided together with `panelPropName`, the rollout uses
            `layout.panel_prop` instead of `layout.panel`, allowing the open state
            to be programmatically controlled (e.g. by the "settings" jump buttons
            in Common > Rendering).
        panelPropName: name of the BoolProperty on `panelPropData`.
        headerDraw: optional callable(layout) that draws right-aligned items on the header row.

    Returns:
        body (bpy.types.UILayout) | None: the layout for the body of the panel or None if the panel is collapsed.
    """
    if panelPropData is not None and panelPropName:
        header, body = layout.panel_prop(panelPropData, panelPropName)
    else:
        header, body = layout.panel(uniqueID, default_closed=defaultClosed)

    labelRow = header
    if headerDraw is not None:
        labelRow = header.row()
    labelRow.alignment = 'LEFT'

    if usePropDataSrc and usePropName:
        labelRow.prop(usePropDataSrc, usePropName, text=label)
    else:
        labelRow.label(text=label)

    if headerDraw is not None:
        headerRow = header.row()
        headerRow.alignment = 'RIGHT'
        headerDraw(headerRow)

    if not body:
        # Panel is closed
        return None

    # Create a container for the children of the rollout.
    # The empty left column of the split will be used for visual offset of the items
    # in the container.
    return subPanel(body)


def panelStateId(owner, *parts) -> str:
    """ Build the uniqueID under which Blender stores a rollout's open/closed state.

    The ID must stay the same across undo/redo and file reload. Undo re-reads the datablocks
    at new addresses, so an ID built from as_pointer() changes and Blender then finds no stored
    state for it and falls back to `default_closed`, collapsing every rollout the user opened.

    Args:
        owner: the node or datablock the rollout belongs to, identified by its name.
        parts: further tokens distinguishing the rollout within that owner.
    """
    return "_".join((owner.name, *(str(p) for p in parts)))


def isHighlighted(highlightKey: str) -> bool:
    """ Return True if `highlightKey` matches the active highlight target stored
        on `wm.vray.common_tab`. The one-shot timer registered by
        `VRAY_OT_jump_to_setting` is responsible for clearing the target after
        the highlight window elapses.
    """
    wmVray = getattr(bpy.context.window_manager, 'vray', None)
    if wmVray is None:
        return False
    return wmVray.common_tab.highlight_target == highlightKey



_slotContext = None


@contextmanager
def slotEditing(slotContext):
    """ Enable the property-page texture slot rows for everything drawn inside the block.

    The panel cannot simply pass a flag to UIPainter: it does not construct one. It calls
    node.draw_buttons_ext(context, layout) - a signature Blender owns - and that builds the painter
    (VRayNodeMetaImageTexture builds two). So the state is set here and read in UIPainter.__init__,
    which is the only seam that reaches every painter in the call chain.

    Outside the block the painter behaves exactly as before, which is what keeps the pickers out of
    the node editor's node body (vrayNodeDraw) and its N-panel.

    Pass None to disable, e.g. for library-linked data or a tree we cannot address.
    """
    global _slotContext
    previous = _slotContext
    _slotContext = slotContext
    try:
        yield
    finally:
        _slotContext = previous


def getSlotContext():
    """ The slot context of the innermost active slotEditing() block, or None outside one. """
    return _slotContext


class UIPainter:
    def __init__(self, context: bpy.types.Context, pluginModule, propGroup, node: bpy.types.Node = None,
                 showAnimDecorators: bool = True):
        self.context = context
        self.node = node
        self.propGroup = propGroup
        self.pluginModule = pluginModule
        # When False, suppress the per-property animation "dots" (e.g. in the compact N-panel).
        self.showAnimDecorators = showAnimDecorators
        # Set only while drawing inside a slotEditing() block; see _drawSocketRow.
        self.slotContext = _slotContext

    def _drawSocketRow(self, layout: bpy.types.UILayout, socket, label: str, drawArgs: dict = None):
        """ Draw a plugin attribute that is backed by a node input socket.

            The single funnel for both drawAttr() and _drawAttrWidget(), so the texture slot
            decoration also reaches the META attributes (COLOR_TEXTURE / COLOR_USE / BRDF_USE),
            which arrive through _drawCustomAttr -> drawAttr. A light's colour is one of those.

            drawArgs is passed through verbatim rather than defaulted here: draw_property() declares
            slider=True while the widget path passes slider=False unless the JSON says otherwise, so
            substituting defaults would silently turn sliders into plain number fields.
        """
        if self.slotContext is not None \
                and self.slotContext.drawSlot(self.context, layout, socket, label, drawArgs or {}):
            return

        if hasattr(socket, "draw_property"):
            socket.draw_property(self.context, layout, label, **(drawArgs or {}))
        else:
            socket.draw(self.context, layout, self.node, label)

    def drawAttr(self, layout: bpy.types.UILayout, attrName, label: str):
        """ Draw a single attribute of the plugin. This method will select between drawing node sockets
            and fields from the property group depending on whether the plugin is part of a
            nodetree.
        """

        if self.node and hasattr(self.node, "inputs") and (socket := getInputSocketByAttr(self.node, attrName)):
            # We're drawing a node and the property is exposed as a node socket, let the socket draw itself
            # in both the node and the property pages. This is necessary because, due to Blender limitations,
            # only the values of sockets can be animated, and not the fields of the prop group of the node.
            self._drawSocketRow(layout, socket, label)
        elif hasattr(self.propGroup, attrName):
            # Draw property of a plugin that is not part of a nodetree
            layout.prop(self.propGroup, attrName, text=label)


    def _drawAttrWidget(self, layout: bpy.types.UILayout, widgetAttr, nodeWidget=False):
        """ Draw a single attribute from the property group """
        attrName = widgetAttr['name']

        # TODO Delete the 'custom_draw' attribute if it is unused
        if fnDraw := self.getCustomDrawFunction(widgetAttr):
            # Use a custom draw function for the attribute
            fnDraw(self.context, layout, self.propGroup, widgetAttr)
        else:
            # Function-level import, the picker imports nodes.utils, which imports this module
            from vray_blender.ui import attribute_picker

            label  = self._getAttrLabel(widgetAttr)
            attrDesc = getPluginAttr(self.pluginModule, attrName)

            if (searchType := widgetAttr.get('search_bar_for')):
                # prop_search() takes no 'placeholder', so this one keeps its label
                layout.prop_search(self.propGroup, attrName, bpy.data, searchType, text=label)
                return

            drawArgs = {
                'expand': widgetAttr.get('expand', False),
                'slider': widgetAttr.get('slider', False)
            }

            # A node body is not property-split, so every other widget renders its label
            # inside its own field. See renderWidget.
            if nodeWidget:
                match attrDesc.get('type'):
                    case 'ENUM':
                        # A dropdown shows the selected item, so a label repeats it.
                        # Blender's own nodes drop it too.
                        label = ""
                    case 'STRING':
                        # A text field shows its label as placeholder text instead, the way
                        # Blender's Attribute node labels its Name field.
                        drawArgs['placeholder'] = label
                        label = ""

            if (attrDesc.get('options', {}).get('template')):
                self.drawTemplate(layout, widgetAttr)
            elif attrName in attribute_picker.ATTR_NAME_PARAMS:
                hasSockets = self.node and hasattr(self.node, "inputs")
                socket = getInputSocketByAttr(self.node, attrName) if hasSockets else None
                attribute_picker.drawAttrPicker(self.context, layout, self.propGroup, attrName, self.pluginModule.ID,
                                                text=label or '', placeholder=drawArgs.get('placeholder', ''),
                                                socket=socket)
            elif self.node and hasattr(self.node, "inputs") and (socket := getInputSocketByAttr(self.node, attrName)):
                # If there is a socket for the attribute, draw it instead of the value from the property
                # group. In this way what is shown in self.node and in the property pages will always stay in sync.
                label = label if (label is not None) else socket.name
                self._drawSocketRow(layout, socket, label, drawArgs)
            else:
                # Call Blender to draw the default widget for the attribute's data type
                layout.prop(self.propGroup, attrName, text=label, **drawArgs)


    def _drawCustomAttr(self, layout, attrName, widgetAttr):
        """ Draw customized attribute UI depending on the attribute's data type.
            @returns True if the attribute was drawn, False if no custom draw procedure was found for it.
        """
        if not (attrDesc := attribute_utils.getAttrDesc(self.pluginModule, attrName)):
            return False

        if attrDesc['type'] in attribute_types.MetaPropertyTypes:
            label = self._getAttrLabel(widgetAttr)
            self.drawAttr(layout, attrName, label)
            return True

        return False


    def drawTemplate(self, layout, widgetAttr):
        templateInst = getattr(self.propGroup, widgetAttr['name'])
        label = getAttrLabel(self.pluginModule, widgetAttr, self.propGroup)
        templateInst.draw(layout, self.context, self.pluginModule, self.propGroup, widgetAttr, label)


    def _renderDefault(self, layout: bpy.types.UILayout):
        """ Render plugin's parameters from their descriptions in the Parameters section.
            Use this method for plugins without a 'widgets' section.
        """
        parameters = self.pluginModule.Parameters

        for attrDesc in sorted(parameters, key=lambda x: x['attr']):
            if attrDesc['type'] in attribute_types.SkippedTypes:
                continue
            if attrDesc['type'] in attribute_types.NodeOutputTypes:
                continue
            if attrDesc['type'] in attribute_types.NodeInputTypes:
                continue
            if not attrDesc.get('options', {}).get("visible", True):
                continue

            attrName = attrDesc['attr']
            self.drawAttr(layout, attrName, attribute_utils.getAttrDisplayName(attrDesc))


    def getCustomDrawFunction(self, widgetAttr):
        if not (drawFnName := widgetAttr.get('custom_draw')):
            return None

        if (fnDraw := importFunction(drawFnName, self.pluginModule)) is None:
            raise Exception(f"Failed to load custom draw function {self.pluginModule.ID}::{drawFnName}")

        return fnDraw


    def _setActive(self, layout, activeCond):
        if activeCond is not None:
            isActive = evaluateCondition(self.propGroup, self.node, activeCond)
            layout.active = isActive
            layout.enabled = isActive


    def _renderItem(self, layout: bpy.types.UILayout, widgetAttr: dict, nodeWidget=False):
        """ Render a single plugin parameter and set its enabled state. If the parameter
            has an associated input self.node socket, render the socket, else render the parameter itself.
        """
        container = layout
        attrName = widgetAttr['name']

        # 'is not None' rather than a truthiness test: "active": false is a valid way to
        # spell a permanently disabled property, and it must not be mistaken for 'unset'.
        if (active := widgetAttr.get('active', None)) is not None:
            # Individual layout properties cannot be enabled/disabled. Here we create a
            # sub-layout which will host the attribute and will be enabled/disabled
            # instead.
            container = layout.row()
            self._setActive(container, active)

        # Apply the alert highlight when this attribute is the active
        # jump target. We always wrap the attribute in its own row to avoid
        # bleeding `alert` onto sibling parameters in the same column.
        highlightKey = f"{self.pluginModule.ID}.{attrName}"
        if isHighlighted(highlightKey):
            container = container.row()
            container.alert = True

        # Draw non-default UI look for the attribute, if defined.
        if self._drawCustomAttr(container, attrName, widgetAttr):
            return

        self._drawAttrWidget(container, widgetAttr, nodeWidget)


    def _getPanelPropData(self, widget):
        """ Get the panel property data and name from the widget """
        panelPropData = None
        panelPropName = None
        
        if panelPropDesc := widget.get('panel_prop'):
            dataKey = panelPropDesc.get('wm_data', '')
            panelPropName = panelPropDesc.get('name')
            panelPropData = getattr(self.context.window_manager, 'vray', None)
            for part in dataKey.split('.') if dataKey else []:
                if panelPropData is None:
                    break
                panelPropData = getattr(panelPropData, part, None)
            if panelPropData is None:
                debug.printError(f"Unable to resolve panel_prop wm_data '{dataKey}' on widget '{widget.get('name')}'")
        
        return panelPropData, panelPropName

    def _renderRollout(self, layout: bpy.types.UILayout, widget) -> bpy.types.UILayout | None:
        """ Render a rollout widget.

        :return A container to render rollout's properties into if the rollout is open, None if
                the rollout is closed.
        """

        label = self._getAttrLabel(widget)
        useProp = widget.get('use_prop', None)
        uniqueID = panelStateId(self.node or self.propGroup.id_data, self.pluginModule.ID, widget['name'])
        defaultClosed = widget.get('default_closed', True)

        headerDraw = None
        if fnName := widget.get('header_draw'):
            if (fnDraw := importFunction(fnName, self.pluginModule)) is None:
                raise Exception(f"Failed to load header draw function {self.pluginModule.ID}::{fnName}")
            headerDraw = lambda headerLayout: fnDraw(self.context, headerLayout, self.propGroup, widget)

        return rollout(layout, uniqueID, label, defaultClosed, self.propGroup, useProp,
                       *self._getPanelPropData(widget), headerDraw=headerDraw)


    def _renderContainer(self, layout: bpy.types.UILayout, widget):
        """ Create a sub-layout(container) for the widget in an existing layout

            :param layout - the existing layout
            :param widget - the widget for which to create the sub-layout
            :return the newly created layout
        """
        container = layout

        containerType   = widget.get('layout', 'COLUMN')
        align           = widget.get('align', True)
        label           = self._getAttrLabel(widget)
        active          = widget.get('active', None)

        match containerType:
            case 'COLUMN':
                container = layout.column(align=align)
            case 'ROW':
                container = layout.row(align=align)
            case 'SEPARATOR':
                layout.separator()
            case 'BOX':
                container = layout.box()
            case 'ROLLOUT':
                container = self._renderRollout(layout, widget)
                label = "" # The rollout is a special case and it shows its own label. Do not show the container label.

        # Container may be None if we are rendering a closed Rollout widget
        if container:
            if label != "":
                container.label(text=f"{label}:")

            if useProp := widget.get('use_prop', ""):
                # Container is enabled by a checkbox tied to the 'use_prop' property
                container.active = getattr(self.propGroup, useProp)
                container.enabled = getattr(self.propGroup, useProp)
            else:
                self._setActive(container, active)

        return container

    def _isAttributeSupportedOnGpu(self, widgetAttr):
        """ Check if the given attribute is supported by the V-Ray GPU engine.
        """
        attrDesc = getPluginAttr(self.pluginModule, widgetAttr["name"])
        if not attrDesc:
            return True
        return attribute_utils.getAttrGpuSupport(attrDesc) != "none"

    def _hasAnimatableAttrs(self, widget):
        """ True if any parameter drawn directly in the widget can be keyframed. Blender reserves
            the decorator column per container, so a widget of non-animatable parameters would
            otherwise keep an empty column. Widgets of only nested widgets report True - each
            nested one decides for itself.
        """
        directAttrs = [a for a in widget.get('attrs', []) if ('layout' not in a) and ('name' in a)]

        return (not directAttrs) or any(attribute_utils.isAnimatableAttribute(self.pluginModule, attrDesc)
                                        for a in directAttrs
                                        if (attrDesc := getPluginAttr(self.pluginModule, a['name'])))


    def renderWidgetAttributes(self, widget, container, nodeWidget=False):
        # Render widget attributes
        widgetAttributes = widget.get('attrs', {})

        for widgetAttr in widgetAttributes:
            if widgetAttr.get('layout') == 'CUSTOM':
                # Drawing not tied to a parameter, e.g. a computed label.
                self.getCustomDrawFunction(widgetAttr)(self.context, container, self.propGroup, widgetAttr)

            elif "layout" in widgetAttr:
                # Widgets can be nested. A widget is recognized by the presence of the 'layout' field.
                # Render the nested widget in its parent widget's container.
                # Note: container flags are inherited. The subcontainer is created for the purpose of
                # resetting parent container flags which should not be active in the child container.
                subContainer = container.column()
                subContainer.use_property_split = False
                self.renderWidget(subContainer, widgetAttr, nodeWidget)

            else: # Render a simple (non-widget) attribute

                # Skip drawing of attributes that are not supported by the V-Ray GPU engine.
                if isGPUEngine(self.context.scene) and (not self._isAttributeSupportedOnGpu(widgetAttr)):
                    continue

                if evaluateCondition(self.propGroup, self.node, widgetAttr.get('visible', True)):
                    self._renderItem(container, widgetAttr, nodeWidget)


    def renderWidget(self, layout: bpy.types.UILayout, widget: dict, nodeWidget=False):
        """ Render a single widget onto the supplied layout """
        # If the widget has a 'visible' condition (or a literal bool), check it first
        if not evaluateCondition(self.propGroup, self.node, widget.get('visible', True)):
            return None

        # Create a container to put widget's attributes in
        container = self._renderContainer(layout, widget)

        if not container:
            # The rest of the widget is hidden ( e.g. a closed rollout ).
            # Do not render its attributes.
            return None

        # A node body has no label column. Each widget draws its label inside its own field,
        # as Blender's nodes do. Only the property pages are property-split.
        container.use_property_split = (not nodeWidget) and widget.get('use_property_split', True)

        # Show animation dots for animatable properties (the ones which have the 'ANIMATABLE' option set).
        animatable = self.pluginModule.Options.get('animatable', True)
        if not animatable:
            animatable = self.pluginModule.Options.get('use_animation_layout', False)
        animatable = animatable and self._hasAnimatableAttrs(widget)
        container.use_property_decorate = (not nodeWidget) and animatable and self.showAnimDecorators

        self.renderWidgetAttributes(widget, container, nodeWidget)

        if widget.get('layout', '') == 'ROLLOUT':
            # Add some space at the end of the rollout because it is
            # sometimes difficult to separate its contents visually from
            # the contents that follow.
            container.separator()

        return container


    def _getWidgets(self):
        jsonTemplate = self.pluginModule.Widget
        widgetDesc = jsonTemplate if type(jsonTemplate) is dict else json.loads(jsonTemplate)
        return widgetDesc['widgets']


    def _getAttrLabel(self, widget):
        return getAttrLabel(self.pluginModule, widget, self.propGroup, self.node)


    def renderPluginUI(self, layout: bpy.types.UILayout):
        """ Render the custom widget UI defined in a plugin description (if found), or all visible
            plugin parameters.

            @param node - if the plugin has a node tree, the node in the tree to render.
        """
        if widgets := self._getWidgets():
            self.renderWidgets(layout, widgets)
        else:
            self._renderDefault(layout)


    def renderWidgets(self, layout: bpy.types.UILayout, widgets: dict, nodeWidgets=False):
        """ Render a list of widgets onto the supplied layout. This need not be the complete
            list for a plugin, so this function allows for drawing the UI in pieces.
        """
        for widget in widgets:
            self.renderWidget(layout, widget, nodeWidgets)


    def renderWidgetsSection(self, layout: bpy.types.UILayout, sectionName: str):
        """ Render a subsection of PluginDescription::Widget by its name """
        self.renderWidgets(layout, self.pluginModule.Widget[sectionName])




