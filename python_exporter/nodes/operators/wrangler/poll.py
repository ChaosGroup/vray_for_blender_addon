# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Shared poll helpers for the V-Ray node-editor operators. """



# The V-Ray node-editor dropdown registers a single user-facing editor type
# ('VRayNodeTreeEditor'). Object/fur/decal trees are rendered inside that same
# editor, so polling this single tree_type covers all V-Ray editing contexts.
VRAY_TREE_TYPE = 'VRayNodeTreeEditor'


def isVrayEditor(context) -> bool:
    """ True when the current node editor is V-Ray's. Rejects stock Blender
        tree types (ShaderNodeTree, CompositorNodeTree, etc.) so other node
        addons keep owning those editors.
    """
    space = context.space_data
    if not space or space.type != 'NODE_EDITOR':
        return False
    return getattr(space, 'tree_type', '') == VRAY_TREE_TYPE


def hasTree(context) -> bool:
    """ True when the editor shows a tree, editable or not. For menus and selection. """
    space = context.space_data
    return bool(space and getattr(space, 'edit_tree', None))


def hasEditTree(context) -> bool:
    """ True when the editor shows a tree the user may change, as Blender's own node edit operators
        check it. Python can still write to a linked tree, but the edits are lost on save.
    """
    if not hasTree(context):
        return False
    ntree = context.space_data.edit_tree
    override = ntree.override_library
    return ntree.is_editable and not (override and override.is_system_override)


def hasSelection(context, minCount: int = 1) -> bool:
    return len(context.selected_nodes or []) >= minCount


def hasActive(context) -> bool:
    space = context.space_data
    ntree = space.edit_tree if space else None
    return bool(ntree and ntree.nodes.active)
