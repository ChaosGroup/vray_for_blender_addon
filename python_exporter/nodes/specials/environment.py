# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later


import bpy

from vray_blender.lib.engine_utils import isGPUEngine
from vray_blender.lib.mixin import VRayNodeBase
from vray_blender.nodes.nodes import updateNodeMutedState
from vray_blender.nodes.sockets import RGBA_SOCKET_COLOR, addInput, addOutput, VRayValueSocket
from vray_blender.nodes.utils import selectedObjectTagUpdate
from vray_blender.plugins import getPluginModule, getPluginAttr


class VRayNodeWorldOutput(VRayNodeBase):
    bl_idname = 'VRayNodeWorldOutput'
    bl_label  = 'V-Ray World Output'
    bl_width_default  = 150
    # bl_icon   = 'VRAY_LOGO'

    vray_type   = 'NONE'
    vray_plugin = 'NONE'

    def update(self):
        if self.mute:
            self.mute = False
        super().update()

    def init(self, context):
        addInput(self, 'VRaySocketObject', "Environment")
        addInput(self, 'VRaySocketObjectList', "Effects")
        addInput(self, 'VRaySocketObjectList', "Channels")



class VRaySocketEnvironmentOverride(VRayValueSocket):
    bl_idname = 'VRaySocketEnvironmentOverride'
    bl_label  = 'Environment override socket'

    value: bpy.props.FloatVectorProperty(
        name = "Color",
        description = "Color",
        subtype = 'COLOR',
        min = 0.0,
        max = 1.0,
        soft_min = 0.0,
        soft_max = 1.0,
        default = (0.0, 0.0, 0.0),
        update = selectedObjectTagUpdate
    )

    use: bpy.props.BoolProperty(
        name        = "Use",
        description = "Use override",
        default     = False,
        update      = selectedObjectTagUpdate
    )

    multiplier: bpy.props.FloatProperty(
        name        = "Multiplier",
        description = "Color / texture multiplier",
        min         = 0.0,
        default     = 1.0,
        soft_min    = 0.0,
        soft_max    = 1.0,
        update      = selectedObjectTagUpdate
    )

    def onLinkConnected(self):
        self.use = True

    def draw(self, context, layout, node, text):
        if isGPUEngine(context.scene):
            self._drawGPU(context, layout, node, text)
        else:
            self._drawCPU(context, layout, node, text)


    def _drawCPU(self, context, layout, node, text):
        row = layout.split(factor=0.6)
        multCol = row.column()
        multCol.enabled = self.use
        multCol.prop(self, 'multiplier', text=text)
        col = row.split(factor=0.75)
        colorCol = col.column()
        colorCol.enabled = self.use
        colorCol.prop(self, 'value', text="")
        colUse = col.column()
        colUse.prop(self, 'use', text="")
    

    def _drawGPU(self, context, layout: bpy.types.UILayout, node, text):

        if self.hasActiveFarLink():
            # For GPU renders, the blend between texture and color does not work. The _mult property
            # is a simple multiplier for the color. Do not show the color in this case.
            row = layout.split(factor=0.935, align=True)
            multCol = row.column()
            multCol.enabled = self.use
            multCol.prop(self, 'multiplier', text=text)
        else:
            row = layout.split(factor=0.6, align=True)
            multCol = row.column()
            multCol.enabled = self.use
            multCol.prop(self, 'multiplier', text=text)
            row = row.split(factor=0.75)
            valueCol = row.column()
            valueCol.enabled = self.use
            valueCol.prop(self, 'value', text="")

        colUse = row.column()
        colUse.alignment = 'RIGHT'
        colUse.prop(self, 'use', text="")


    @classmethod
    def draw_color_simple(cls):
        return RGBA_SOCKET_COLOR


class VRaySocketEnvironment(VRaySocketEnvironmentOverride):
    # This socket type was originally used for the background color and was different 
    # from VRaySocketEnvironmentOverride. After a refactoring it has the same functionality
    # as VRaySocketEnvironmentOverride. Changing the class of the socket breaks the backward
    # compatibility with existing scenes and we have no path to automatically upgrade it.
    # This is why we keep the class as an alias.
    bl_idname = 'VRaySocketEnvironment'
    bl_label  = 'Environment override socket'


class VRaySocketEnvironmentGI(VRaySocketEnvironmentOverride):
    """ The GI override socket. A separate class only so that its value has the GI default color. """
    bl_idname = 'VRaySocketEnvironmentGI'
    bl_label  = 'Environment override socket'

    value: bpy.props.FloatVectorProperty(
        name = "Color",
        description = "Color",
        subtype = 'COLOR',
        min = 0.0,
        max = 1.0,
        soft_min = 0.0,
        soft_max = 1.0,
        default = (0.8, 0.9, 1.0),
        update = selectedObjectTagUpdate
    )


class VRayNodeEnvironment(VRayNodeBase):
    bl_idname = 'VRayNodeEnvironment'
    bl_label  = 'V-Ray Environment'
    bl_icon   = 'WORLD'

    vray_type   = 'NONE'
    vray_plugin = 'NONE'

    def copy(self, srcNode):
        for srcSock in srcNode.inputs:
            dstSock = next((s for s in self.inputs if s.name == srcSock.name), None)
            if dstSock is None:
                continue
            for attr in ('value', 'use', 'multiplier'):
                if hasattr(srcSock, attr):
                    try:
                        setattr(dstSock, attr, getattr(srcSock, attr))
                    except (TypeError, AttributeError):
                        pass

    def init(self, context):
        plugin = getPluginModule('SettingsEnvironment')

        bgColorDefault = getPluginAttr(plugin, 'bg_tex')['default'][:3]
        giColorDefault = getPluginAttr(plugin, 'gi_tex')['default'][:3]
        reflectColorDefault = getPluginAttr(plugin, 'reflect_tex')['default'][:3]
        refractColorDefault = getPluginAttr(plugin, 'refract_tex')['default'][:3]
        secondaryMatteColorDefault = getPluginAttr(plugin, 'secondary_matte_tex')['default'][:3]

        addInput(self, 'VRaySocketEnvironment', "Background", 'bg_tex', "SettingsEnvironment").setValue(bgColorDefault)
        addInput(self, 'VRaySocketEnvironmentGI', "GI", 'gi_tex', "SettingsEnvironment").setValue(giColorDefault)
        addInput(self, 'VRaySocketEnvironmentOverride', "Reflection", 'reflect_tex', "SettingsEnvironment").setValue(reflectColorDefault)
        addInput(self, 'VRaySocketEnvironmentOverride', "Refraction", 'refract_tex', "SettingsEnvironment").setValue(refractColorDefault)
        addInput(self, 'VRaySocketEnvironmentOverride', "Secondary Matte", 'secondary_matte_tex', "SettingsEnvironment").setValue(secondaryMatteColorDefault)

        addOutput(self, 'VRaySocketObject', "Environment")


    def update(self):
        super().update()
        self.id_data.update_tag()
        updateNodeMutedState(self)


    def resolveInternalLink(self, outSock: bpy.types.NodeSocket):
        return None, None

########  ########  ######   ####  ######  ######## ########     ###    ######## ####  #######  ##    ##
##     ## ##       ##    ##   ##  ##    ##    ##    ##     ##   ## ##      ##     ##  ##     ## ###   ##
##     ## ##       ##         ##  ##          ##    ##     ##  ##   ##     ##     ##  ##     ## ####  ##
########  ######   ##   ####  ##   ######     ##    ########  ##     ##    ##     ##  ##     ## ## ## ##
##   ##   ##       ##    ##   ##        ##    ##    ##   ##   #########    ##     ##  ##     ## ##  ####
##    ##  ##       ##    ##   ##  ##    ##    ##    ##    ##  ##     ##    ##     ##  ##     ## ##   ###
##     ## ########  ######   ####  ######     ##    ##     ## ##     ##    ##    ####  #######  ##    ##

def getRegClasses():
    return (
        # VRaySocketEnvironmentGI must come before VRaySocketEnvironmentOverride. Registered after
        # it, the existing VRaySocketEnvironmentOverride sockets lose their Python methods.
        VRaySocketEnvironment,
        VRaySocketEnvironmentGI,
        VRaySocketEnvironmentOverride,
        VRayNodeWorldOutput,
        VRayNodeEnvironment,
    )


def register():
    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)


def unregister():
    for regClass in getRegClasses():
        bpy.utils.unregister_class(regClass)
