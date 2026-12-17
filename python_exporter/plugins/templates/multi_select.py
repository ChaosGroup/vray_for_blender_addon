# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender.lib.defs import ExporterContext, PluginDesc
from vray_blender.lib import draw_utils
from vray_blender.lib.plugin_utils import objectToAttrPlugin, forwardDeclarePlugin
from vray_blender.exporting.tools import getInputSocketByAttr
from vray_blender.nodes.tools import getFilterFunction
from vray_blender.nodes.utils import getNodeOfPropGroup, selectedObjectTagUpdate
from vray_blender.plugins import getPluginAttr
from vray_blender.plugins.templates import common


class TemplateMultiObjectSelect(common.VRayObjectSelector):

    """ Show UI for selecting a list of objects.

        NOTE: This template should have a corresponding a widget description and is normally
        created for plugin properties of type TEMPLATE.

        Template arguments:
           filter_function (optional): the name of the filter function for the object search field
           bound_property (optional): the name of the property to receive the resulting list of objects
    """

    # VRayObjectSelector callback
    def onFilterObject(self, obj):
        # Return the poll (filter) function for the Object Select field
        if filterFn := getFilterFunction(self.vray_plugin, self.getTemplateAttr('filter_function', '')):
            return filterFn(obj)
        return True


    def onSelectionChanged(self, context: bpy.types.Context):
        if node := getattr(context, 'active_node', None):
            node.id_data.update_tag()

        if obj := getattr(context, 'active_object', None):
           obj.update_tag()

        # Also update the node tree this list belongs to. It may not be the one open in the node editor.
        self.id_data.update_tag()


    def draw(self, layout: bpy.types.UILayout, context: bpy.types.Context,
                    pluginModule, propGroup, widgetAttr: dict, text, nested=False):

        sock: bpy.types.NodeSocket = None

        if (boundProperty := self.getTemplateAttr('bound_property')) and (node := getNodeOfPropGroup(propGroup)):
            sock = getInputSocketByAttr(node, boundProperty)

        if sock and sock.hasActiveFarLink():
            return

        attrName = widgetAttr['name']
        # A column of its own, so that the widgets drawn after this one keep their decorators.
        layout = layout.column()
        panel = layout
        panel.use_property_decorate = False # Animation not supported for object lists

        # This class may be used as a base and in this case the UI it draws is nested inside
        # the UI drawn by the derived class. Draw the container only if it is not nested.
        if (not nested) and (drawContainer := widgetAttr.get('draw_container')):
            if drawContainer == 'ROLLOUT':
                label = widgetAttr.get('label', getPluginAttr(pluginModule, attrName))
                uniqueID = draw_utils.panelStateId(propGroup.id_data, pluginModule.ID, widgetAttr['name'])
                panel = draw_utils.rollout(layout, uniqueID,  label)

        # 'panel' will be None if the rollout is collapsed
        if panel:
            if drawPre := widgetAttr.get('draw_pre', []):
                painter = draw_utils.UIPainter(context, pluginModule, propGroup)
                painter.renderWidgets(layout, drawPre)

            collectionName = self.getTemplateAttr('collection', '')
            listLabel = widgetAttr['list_label']
            data, prop = TemplateMultiObjectSelect._getSearchCollectionProvider(context, collectionName)
            self.drawSelectorUI(context, layout, dataProvider=data, dataProperty=prop, listLabel=listLabel)


    def getSelectorObjects(self, context: bpy.types.Context):
        # The base implementation, using the collection this selector picks from (see the note there)
        return common.VRayObjectSelector.getSelectedItems(self, context, self.getTemplateAttr('collection', ''))


    def exportToPluginDesc(self, exporterCtx: ExporterContext,  pluginDesc: PluginDesc):
        """ Sets the values of the template bound properties to the pluginDesc.

            Returns:
            True if values have been exported, False if the values should be exported elsewhere.
        """
        if not (boundProperty := self.getTemplateAttr('bound_property')):
            # The plugin has custom export code and only uses the template to obtain the data.
            return False

        if node := pluginDesc.node:
            sock = getInputSocketByAttr(node, boundProperty)
            if sock.hasActiveFarLink():
                # If the socket is linked, it will be exported as part of the tree export
                return False

        collectionName = self.getTemplateAttr('collection', '')
        selectedObjects = self.getSelectedItems(exporterCtx.ctx, collectionName)
        pluginList = [objectToAttrPlugin(o) for  o in selectedObjects]

        # Mark the referenced objects for export so that the references resolve even if the objects
        # are invisible / disabled in renders. The reference prepass collects node-graph references up
        # front; this covers the selector property groups stored directly on plugins.
        for o in selectedObjects:
            exporterCtx.registerReferencedObject(o)

        # Forward-create all referenced plugins. This is necessary because the materials for each object are exported as
        # part of the object's export. Materials may refer to objects other than the ones they are attached to which may
        # not have been exported yet.
        for attrPlugin in pluginList:
            forwardDeclarePlugin(exporterCtx, attrPlugin.name, attrPlugin.pluginType)

        pluginDesc.setAttribute(boundProperty, pluginList)
        return True


    @staticmethod
    def _getSearchCollectionProvider(context: bpy.types.Context, collName=''):
        if collName in ('', 'objects'):
            return (context.scene, 'objects')
        else:
            return (bpy.data, collName)

class LightLinkListItem(common.TemplateListItem):
    """ An item of a light's Include / Exclude list """
    illumination: bpy.props.BoolProperty(
        name = "Illumination",
        description = "Include / exclude the illumination of the object by the light",
        default = True,
        update = selectedObjectTagUpdate
    )

    shadows: bpy.props.BoolProperty(
        name = "Shadows",
        description = "Include / exclude the shadows the object casts from the light",
        default = True,
        update = selectedObjectTagUpdate
    )


# Not a subclass of VRAY_UL_SimpleList: registering a subclass of a registered class makes Blender
# drop the base's Python class, and every VRAY_UL_SimpleList then draws empty rows.
class VRAY_UL_LightLinkList(bpy.types.UIList):
    """ A light's Include / Exclude list, with an Illumination and a Shadows toggle per item. """
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        common.drawSimpleListItem(row, item)
        row.prop(item, 'illumination', text='', icon='OUTLINER_OB_LIGHT')
        row.prop(item, 'shadows', text='', icon='SHADING_SOLID')


class TemplateSelectGeometries(common.VRayObjectSelector):
    """ Select multuple geometry objects from the active scene. Used by the lights' Include / Exclude list.

        NOTE: This template is meant to be used without a backing widget description.
    """
    selectedItems: bpy.props.CollectionProperty(
        type = LightLinkListItem
    )

    def onFilterObject(self, obj):
        # Return the poll (filter) function for the Object Select field
        if filterFn := getFilterFunction('', 'filters.filterGeometries'):
            return filterFn(obj)
        return True

    def copy(self, dest: 'TemplateSelectGeometries'):
        super().copy(dest)

        # The base copy adds the items anew, with the toggles on
        for item in self.selectedItems:
            if destItem := dest.selectedItems.get(item.name):
                destItem.illumination = item.illumination
                destItem.shadows = item.shadows


    def onSelectionChanged(self, context: bpy.types.Context):
        if node := getattr(context, 'active_node', None):
            node.update()

        if obj := getattr(context, 'active_object', None):
            obj.update_tag()

        # Also update the light this list belongs to. It may not be the selected object.
        self.id_data.update_tag()


    def draw(self, layout:bpy.types.UILayout, context: bpy.types.Context):
        # No widget description to read a 'collection' from, and drawSelectorUI has no defaults
        super().drawSelectorUI(context, layout, dataProvider=context.scene, dataProperty='objects',
                               listLabel='Object List')




def getRegClasses():
    return (
        TemplateMultiObjectSelect,
        LightLinkListItem,
        VRAY_UL_LightLinkList,
        TemplateSelectGeometries
    )


def register():
    from vray_blender.lib.class_utils import registerClass
    for regClass in getRegClasses():
        registerClass(regClass)


def unregister():
    for regClass in reversed(getRegClasses()):
        bpy.utils.unregister_class(regClass)
