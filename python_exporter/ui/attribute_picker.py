# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Attribute name field with a dropdown listing the attributes of the objects using the material,
    for the V-Ray parameters that name an attribute (TexUserColor.user_attribute and the like).
"""

import bpy
from typing import Any

from vray_blender.exporting import instance_attrs
from vray_blender.lib.blender_utils import iterExportedMeshAttributes
from vray_blender.lib.defs import USER_ATTR_OBJECT_COLOR, USER_ATTR_OBJECT_ALPHA
from vray_blender.lib.mixin import VRayOperatorBase
from vray_blender.nodes.utils import getChangedMaterial

# Plugin params naming an attribute. Mirrors reference_collector._USER_ATTR_PARAMS.
ATTR_NAME_PARAMS = ('user_attribute', 'random_user_attribute', 'random_user_attr_name')

# Plugins that also read a mesh map channel of that name. SamplerInfo exports through TexUser*.
_MAP_CHANNEL_PLUGINS = ('TexUserColor', 'TexUserScalar', 'TexUserInteger', 'RenderChannelSamplerInfo')

_TYPE_ICONS = {
    'FLOAT': 'NODE_SOCKET_FLOAT', 'INT': 'NODE_SOCKET_INT', 'INT8': 'NODE_SOCKET_INT',
    'INT16_2D': 'NODE_SOCKET_INT', 'INT32_2D': 'NODE_SOCKET_INT', 'BOOLEAN': 'NODE_SOCKET_BOOLEAN',
    'FLOAT_VECTOR': 'NODE_SOCKET_VECTOR', 'FLOAT2': 'NODE_SOCKET_VECTOR', 'FLOAT4': 'NODE_SOCKET_VECTOR',
    'FLOAT_COLOR': 'NODE_SOCKET_RGBA', 'BYTE_COLOR': 'NODE_SOCKET_RGBA', 'QUATERNION': 'NODE_SOCKET_ROTATION',
    'FLOAT4X4': 'NODE_SOCKET_MATRIX', 'STRING': 'NODE_SOCKET_STRING',
}

# VRayUserAttributeItem.value_type -> Attribute.data_type
_USER_ATTR_TYPES = {'0': 'INT', '1': 'FLOAT', '2': 'FLOAT_COLOR', '3': 'STRING'}

# (name, label, domain, data_type) of the attributes V-Ray fills in for every object
_BUILTIN_ATTRS = (
    (USER_ATTR_OBJECT_COLOR, "Object Color", "Object", 'FLOAT_COLOR'),
    (USER_ATTR_OBJECT_ALPHA, "Object Alpha", "Object", 'FLOAT'),
)

# Middle dot between object and source in group headers, and between domain and type under the field
_SEP = f" {chr(0xB7)} "

# Most rows the popup shows, as popups do not scroll
_MAX_ROWS = 40

# The listing of the open popup, and the last listing per node tree for the line under the field
_popup: dict[str, Any] = {'owner': None, 'attr': '', 'groups': [], 'footer': ''}
_lastRows = {}  # node tree session_uid -> attribute name -> (domain, data_type)


def _typeName(dataType: str) -> str:
    return bpy.types.Attribute.bl_rna.properties['data_type'].enum_items[dataType].name


def _domainName(domain: str) -> str:
    return bpy.types.Attribute.bl_rna.properties['domain'].enum_items[domain].name


def _listsMaterial(data, mtl) -> bool:
    """ Whether the (evaluated) data lists mtl. A lookup by name, then the identity check. """
    m = data.materials.get(mtl.name) if hasattr(data, 'materials') else None
    return (m is not None) and (m.original == mtl)


def _meshRows(mesh) -> list:
    uvAttrs = [mesh.attributes[uv.name] for uv in mesh.uv_layers if uv.name in mesh.attributes]
    return [(a.name, a.name, _domainName(a.domain), a.data_type) for a in [*iterExportedMeshAttributes(mesh), *uvAttrs]]


def _candidates(mtl):
    """ The objects listing mtl in an object slot, those whose data lists it, and those with a Geometry Nodes
        modifier, which can assign it. user_map finds them without reading the materials of every object.
    """
    users = bpy.data.user_map(subset={mtl})[mtl]
    slotUsers = {u for u in users if isinstance(u, bpy.types.Object)}
    datas = users - slotUsers
    gnTrees = {t for t in bpy.data.node_groups if t.bl_idname == 'GeometryNodeTree'}
    # An empty subset maps every data-block
    objUsers = bpy.data.user_map(subset=datas | gnTrees, value_types={'OBJECT'}) if (datas or gnTrees) else {}
    dataUsers = set().union(*(objUsers.get(d, ()) for d in datas))
    return slotUsers, dataUsers, set().union(*(objUsers.get(t, ()) for t in gnTrees))


def _instanceRows(gs, uses, usesMesh, withMesh: bool, depth=0):
    """ Whether an instance of the geometry set renders with the material, and the attribute rows of its instances
        and of the geometry they instance, nested levels included.
    """
    if (depth >= instance_attrs._MAX_ATTR_LEVELS) or ((pc := gs.instances_pointcloud()) is None):
        return False, []
    rows = [(a.name, a.name, "Instance", a.data_type) for a in pc.attributes
            if not a.name.startswith('.') and (a.name not in instance_attrs._SKIP_ATTRS)
            and (a.data_type in instance_attrs._ATTR_FORMATS)]
    found = False
    for ref in gs.instance_references():
        if isinstance(ref, bpy.types.Object):
            found = found or uses(ref)
        elif isinstance(ref, bpy.types.Collection):
            found = found or any(uses(o) for o in ref.all_objects)
        elif ref is not None:
            if ((mesh := ref.mesh) is not None) and usesMesh(mesh):
                found = True
                rows += _meshRows(mesh) if withMesh else []
            subFound, subRows = _instanceRows(ref, uses, usesMesh, withMesh, depth + 1)
            found = found or subFound
            rows += subRows
    return found, rows


def _gather(context, owner, withMesh: bool):
    """ The [(header, [(name, label, domain, data_type)])] groups of attributes the field can name. """
    mtl = getChangedMaterial(owner)
    dg = context.evaluated_depsgraph_get()
    groups = [("V-Ray", list(_BUILTIN_ATTRS))]

    if mtl is None:
        objs = [o.original for o in dg.objects]
        slotUsers, dataUsers, gn = set(), set(), {o for o in objs if any(m.type == 'NODES' for m in o.modifiers)}
    else:
        slotUsers, dataUsers, gn = _candidates(mtl)
        objs = sorted(slotUsers | dataUsers | gn, key=lambda o: o.name)

    def uses(ob) -> bool:
        """ Whether the object renders with mtl. Geometry Nodes can change the data's materials, so for those the
            evaluated data decides.
        """
        orig = ob.original
        if (mtl is None) or (orig in slotUsers):
            return True
        if orig not in gn:
            return orig in dataUsers
        return _listsMaterial(ob.evaluated_get(dg).data, mtl)

    def usesMesh(mesh) -> bool:
        return (mtl is None) or _listsMaterial(mesh, mtl)

    for obj in objs:
        objEval = obj.evaluated_get(dg)
        if not objEval.is_evaluated:
            continue  # not used by the scene
        isUser = uses(objEval)

        if isUser and (ua := getattr(obj.vray, 'UserAttributes', None)):
            rows = [(i.name, i.name, "Object", _USER_ATTR_TYPES[i.value_type]) for i in ua.user_attributes if i.use]
            if rows:
                groups.append((f"{obj.name}{_SEP}Object", rows))

        isGN = obj in gn
        gnRows, meshRows = [], []

        if isGN:
            found, rows = _instanceRows(bpy.types.GeometrySet.from_evaluated_object(objEval), uses, usesMesh, withMesh)
            gnRows += rows if found else []

        if withMesh and isUser and (objEval.type == 'MESH'):
            for row in _meshRows(objEval.data):
                # An attribute the original mesh lacks was made by the modifiers.
                (gnRows if (isGN and (row[0] not in obj.data.attributes)) else meshRows).append(row)

        if gnRows:
            unique = {}
            for row in gnRows:
                unique.setdefault((row[0], row[2]), row)
            gnMod = next(m for m in reversed(obj.modifiers) if m.type == 'NODES')
            groups.append((f"{obj.name}{_SEP}Geometry Nodes '{gnMod.name}'", list(unique.values())))
        if meshRows:
            groups.append((f"{obj.name}{_SEP}Mesh", meshRows))

    footer = "Attributes from objects using this material" if mtl else "Attributes from all objects in the scene"
    return groups, footer


def drawAttrPicker(context, layout, owner, attrName: str, pluginId: str, text='', placeholder='', socket=None):
    """ Draw the attribute name field with the picker dropdown, and the domain and type of the attribute
        below it once a listing has found it. The field edits the socket when there is one, to keep it animatable.
    """
    name = getattr(owner, attrName)
    known = {r[0]: (r[2], r[3]) for r in _BUILTIN_ATTRS}
    known.update(_lastRows.get(owner.id_data.session_uid, {}))
    info = known.get(name)

    col = layout.column()
    row = col.row(align=True)
    icon = _TYPE_ICONS.get(info[1], 'NONE') if info else 'NONE'
    row.prop(socket or owner, 'value' if socket else attrName, text=text, placeholder=placeholder, icon=icon)
    row.context_pointer_set('vray_attr_owner', owner)
    op = row.operator(VRAY_OT_attribute_picker.bl_idname, text='', icon='DOWNARROW_HLT')
    op.attr = attrName
    op.with_mesh = pluginId in _MAP_CHANNEL_PLUGINS

    if info:
        sub = col.row()
        sub.enabled = False
        sub.label(text=f"{info[0]}{_SEP}{_typeName(info[1])}")


class VRAY_OT_attribute_picker(VRayOperatorBase):
    """ A popup rather than a menu: rows of several columns stair-step in a menu (Blender 5.2).
        Popups stay open after a pick, until the cursor leaves them.
    """
    bl_idname      = 'vray.attribute_picker'
    bl_label       = "Pick Attribute"
    bl_description = "Pick an attribute of the objects using this material"
    bl_options     = {'INTERNAL'}

    attr: bpy.props.StringProperty(options={'SKIP_SAVE'})
    with_mesh: bpy.props.BoolProperty(options={'SKIP_SAVE'})
    search: bpy.props.StringProperty(name="Search", options={'SKIP_SAVE', 'TEXTEDIT_UPDATE'})

    def invoke(self, context, event):
        if (owner := getattr(context, 'vray_attr_owner', None)) is None:
            return {'CANCELLED'}

        groups, footer = _gather(context, owner, self.with_mesh)
        _popup.update(owner=owner, attr=self.attr, groups=groups, footer=footer)
        _lastRows[owner.id_data.session_uid] = {r[0]: (r[2], r[3]) for _, rows in groups for r in rows}
        return context.window_manager.invoke_popup(self, width=420)

    def draw(self, context):
        layout = self.layout
        # No activate_init, a field left in text editing swallows the first click on a row
        layout.prop(self, 'search', text='', icon='VIEWZOOM', placeholder="Search attributes")

        owner = _popup['owner']
        current = getattr(owner, _popup['attr'])
        search = self.search.lower()
        col = layout.column(align=True)
        col.emboss = 'PULLDOWN_MENU'  # rows look and highlight like menu entries
        col.context_pointer_set('vray_attr_owner', owner)
        shown = hidden = 0

        for header, rows in _popup['groups']:
            if search:
                rows = [r for r in rows if (search in r[0].lower()) or (search in r[1].lower())]
            if not rows:
                continue
            if shown >= _MAX_ROWS:
                hidden += len(rows)
                continue

            sub = col.row()
            sub.enabled = False
            sub.label(text=header)

            for name, label, domain, dataType in rows:
                if shown >= _MAX_ROWS:
                    hidden += 1
                    continue
                shown += 1
                split = col.split(factor=0.5)
                # Popups center button text, only menus left-align it
                nameRow = split.row()
                nameRow.alignment = 'LEFT'
                op = nameRow.operator('vray.attribute_picker_set', text=label, icon=_TYPE_ICONS.get(dataType, 'DOT'),
                                      depress=(name == current))
                op.attr = _popup['attr']
                op.value = name
                info = split.split(factor=0.45)
                info.enabled = False
                info.label(text=domain)
                info.label(text=_typeName(dataType))

        if not shown:
            col.label(text="No attributes found")
        elif hidden:
            sub = col.row()
            sub.enabled = False
            sub.label(text=f"{hidden} more, refine the search")

        layout.separator()
        sub = layout.row()
        sub.enabled = False
        sub.label(text=_popup['footer'], icon='INFO')

    def execute(self, context):
        return {'FINISHED'}


class VRAY_OT_attribute_picker_set(VRayOperatorBase):
    bl_idname      = 'vray.attribute_picker_set'
    bl_label       = "Set Attribute"
    bl_description = "Use this attribute"
    bl_options     = {'INTERNAL', 'UNDO'}

    attr: bpy.props.StringProperty(options={'SKIP_SAVE'})
    value: bpy.props.StringProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        if (owner := getattr(context, 'vray_attr_owner', None)) is None:
            return {'CANCELLED'}
        setattr(owner, self.attr, self.value)
        return {'FINISHED'}


def getRegClasses():
    return (
        VRAY_OT_attribute_picker,
        VRAY_OT_attribute_picker_set,
    )


def register():
    from vray_blender.lib.class_utils import registerClass
    for regClass in getRegClasses():
        registerClass(regClass)


def unregister():
    for regClass in reversed(getRegClasses()):
        bpy.utils.unregister_class(regClass)
