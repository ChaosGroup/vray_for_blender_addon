# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy


# The ID of the V-Ray render engine
VRAY_RENDER_ENGINE = 'VRAY_RENDER_RT'


def pollEngine(context):
    return context.scene.render.engine == VRAY_RENDER_ENGINE


def pollTreeType(cls, context):
    is_vray      = pollEngine(context)
    is_vray_tree = context.space_data.tree_type.startswith('VRayNodeTree')
    return is_vray and is_vray_tree


def isGPUEngine(scene: bpy.types.Scene):
    return scene.vray.Exporter.device_type in {'GPU'}
