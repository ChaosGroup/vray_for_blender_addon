# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

from vray_blender.utils.upgrade_scene import scopedForUpgrade, vrayNodeTrees

# Output sockets no longer take the "Out " prefix their 'out_*' attribute name gave them.
# Rename the ones already stored in the scene so old and new nodes read the same.
#
# Rename in place. Building a replacement socket and moving the links onto it loses them,
# because outputs.move() invalidates the reference and the following remove() then deletes the
# new socket.
_PREFIX = "Out "


def _renameOutputs(tree, dryRun: bool):
    found = False

    for node in tree.nodes:
        for sock in node.outputs:
            if not sock.name.startswith(_PREFIX):
                continue
            if dryRun:
                return True
            sock.name = sock.name[len(_PREFIX):]
            found = True

    return found


def run():
    for tree in vrayNodeTrees(scopedForUpgrade):
        _renameOutputs(tree, dryRun=False)


def check():
    return any(_renameOutputs(tree, dryRun=True) for tree in vrayNodeTrees(scopedForUpgrade))
