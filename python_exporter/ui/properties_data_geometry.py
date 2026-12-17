# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy

from vray_blender import features
from vray_blender.lib import blender_utils, engine_utils
from vray_blender.lib.draw_utils import UIPainter
from vray_blender.plugins import getPluginModule
from vray_blender.nodes.utils import getNodeByType, treeHasNodes
from vray_blender.ui import classes

class VRAY_PT_VRayProxy(classes.VRayGeomPanel):
    bl_label   = "V-Ray Proxy"
    vray_icon  = "VRAY_PROXY"


    @classmethod
    def poll(cls, context):
        return classes.VRayGeomPanel.poll(context) and \
                    (context.active_object.vray.VRayAsset.assetType == blender_utils.VRAY_ASSET_TYPE["Proxy"])

    def draw(self, context):
        layout = self.layout

        obj = context.active_object

        if obj.type != "MESH":
            return

        # Disabling the proxy panel in edit mode
        # as generating new preview mesh while in edit mode
        # can lead to unexpected results.
        classes.disableLayoutInEditMode(layout, context)

        geomMeshFile = obj.data.vray.GeomMeshFile

        gemMeshFileModule = getPluginModule('GeomMeshFile')
        painter = UIPainter(context, gemMeshFileModule, geomMeshFile)
        painter.renderPluginUI(layout)

        layout.separator()
        layout.operator("vray.proxy_to_mesh", text="Convert to Mesh", icon='MESH_DATA')


class VRAY_PT_VRayScene(classes.VRayGeomPanel):
    bl_label   = "V-Ray Scene"
    vray_icon  = "VRAY_SCENE"
    bl_options = {'DEFAULT_CLOSED'}


    @classmethod
    def poll(cls, context):
        return classes.VRayGeomPanel.poll(context) and \
                    (context.active_object.vray.VRayAsset.assetType == blender_utils.VRAY_ASSET_TYPE["Scene"])

    def draw(self, context):
        layout = self.layout

        obj = context.active_object

        if obj.type != "MESH":
            return

        vrayScene = obj.data.vray.VRayScene

        vraySceneModule = getPluginModule('VRayScene')
        painter = UIPainter(context, vraySceneModule, vrayScene)
        painter.renderPluginUI(layout)

class VRAY_PT_VRayDecal(classes.VRayGeomPanel):
    bl_label  = "V-Ray Decal"
    vray_icon = "VRAY_DECAL"

    @classmethod
    def poll(cls, context):
        return classes.VRayGeomPanel.poll(context) and context.object.vray.isVRayDecal

    def draw(self, context):
        obj = context.object

        if obj.type != "MESH":
            return

        propGroup = obj.data.vray.VRayDecal
        decalNode = None
        if treeHasNodes(obj.vray.ntree) and (outputNode := getNodeByType(obj.vray.ntree, 'VRayNodeDecalOutput')):
            decalNode = outputNode
            propGroup = decalNode.VRayDecal

        vrayDecalModule = getPluginModule('VRayDecal')
        painter = UIPainter(context, vrayDecalModule, propGroup, decalNode)
        painter.renderPluginUI(self.layout)

class VRAY_PT_VDBVolume(classes.VRayGeomPanel):
    bl_label  = "Render"

    @classmethod
    def poll(cls, context):
        return features.isEnabled(features.Feature.VOLUMES) and classes.VRayGeomPanel.poll(context) and (context.volume is not None)

    def draw(self, context):
        if engine_utils.isGPUEngine(context.scene):
            self.layout.label(text="Volumes render with the V-Ray CPU engine only", icon='ERROR')
        volume = context.volume
        col = self.layout.column()
        col.use_property_split = True
        col.use_property_decorate = False
        col.prop(volume.render, "space")
        col.prop(volume.render, "step_size")
        col.prop(volume, "velocity_grid")
        col.prop(volume, "velocity_unit")
        col.prop(volume, "velocity_scale")

class VRAY_PT_GeomEnmesh(classes.VRayGeomPanel):
    bl_label  = "V-Ray Enmesh"
    vray_icon = "VRAY_ENMESH"

    @classmethod
    def poll(cls, context):
        return classes.VRayGeomPanel.poll(context) and context.object.vray.isVRayEnmesh

    def draw(self, context):
        obj = context.object

        if obj.type != "MESH":
            return

        propGroup = obj.data.vray.GeomEnmesh
        pluginModule = getPluginModule('GeomEnmesh')

        if pluginModule.isSourceAlsoReference(propGroup):
            self.layout.label(text="The surface is ignored as a reference", icon='ERROR')

        painter = UIPainter(context, pluginModule, propGroup)
        painter.renderPluginUI(self.layout)


def getRegClasses():
    enmeshPanels = (VRAY_PT_GeomEnmesh,) if features.isEnabled(features.Feature.ENMESH) else ()

    return (
        VRAY_PT_VRayScene,
        VRAY_PT_VRayProxy,
        VRAY_PT_VRayDecal,
        VRAY_PT_VDBVolume,
    ) + enmeshPanels


# Hide default Blender data panels for V-Ray special object types (Proxy, Scene, Decal, Fur).
# These objects have their own dedicated panels and don't need the default geometry data
# panels (UV Maps, Attributes, Surface, etc.).
_originalPolls = {}
_vrayDataPanels = set()  # Our own panels that should not be hidden

def _isChaosScatterObject(obj):
    """ True for the carrier object of a Chaos Scatter setup - a PointCloud, or a vertices-only
        Mesh on Blender versions where a PointCloud cannot be sized from Python (pre-5.1). The
        'chaos_scatter' property group is registered by the separate Chaos Scatter addon; when
        that addon is disabled, no object can match.
    """
    cs = getattr(obj, 'chaos_scatter', None)
    return (cs is not None) and cs.is_scatter


def _hidePanels():
    for panel in bpy.types.Panel.__subclasses__():
        if getattr(panel, 'bl_context', None) == 'data':
            if not hasattr(panel, 'poll'):
                continue

            if panel in _originalPolls or panel in _vrayDataPanels:
                continue

            if panel.__module__.startswith('chaos_scatter'):
                # The Chaos Scatter addon owns these - they are the panels we keep.
                continue

            originalPoll = panel.poll
            _originalPolls[panel] = originalPoll

            def makePoll(orig, panelCls):
                def vrayPoll(cls, context):
                    obj = context.object
                    if obj and hasattr(obj, 'vray'):
                        if obj.vray.isVRayDecal or obj.vray.isVRayFur or obj.vray.isVRayEnmesh:
                            # The gizmo mesh of a decal / fur / enmesh is generated, so editing its
                            # attributes, shape keys etc. is meaningless.
                            return False
                        if blender_utils.isNonGeometryExportedAsGeometry(obj):
                            # Empty-backed V-Ray geometry (Gaussian splats, infinite plane,
                            # perfect sphere) has its own data panels, and the plugin owns the
                            # Empty's display type and size. Hide the default Empty data panels.
                            return False
                        if _isChaosScatterObject(obj):
                            # The carrier's own geometry is generated - editing its attributes,
                            # shape keys etc. is meaningless. Leave only the Chaos Scatter panels.
                            return False
                        assetType = obj.vray.VRayAsset.assetType
                        if assetType == blender_utils.VRAY_ASSET_TYPE["Scene"]:
                            return False
                        if assetType == blender_utils.VRAY_ASSET_TYPE["Proxy"]:
                            # Allow the UV Maps panel for proxies so users can see channel names
                            return getattr(panelCls, 'bl_label', '') == "UV Maps"
                    return orig(context)
                return vrayPoll

            panel.poll = classmethod(makePoll(originalPoll, panel))


def _restorePanels():
    for panel, orig in _originalPolls.items():
        panel.poll = orig
    _originalPolls.clear()


# Blender draws a data panel only when the active engine is listed in the panel's
# COMPAT_ENGINES. The stock panels for these object types name only Blender's own engines, so
# without adding V-Ray they all vanish as soon as V-Ray is the active engine (VBLD-2779).
# properties_data_curve (the legacy Curve) is deliberately absent - its panels declare no
# COMPAT_ENGINES at all, so they are never engine-gated and already show under V-Ray.
_COMPAT_PANEL_MODULES = (
    'properties_data_mesh',
    'properties_data_pointcloud',
    'properties_data_curves',
    'properties_data_speaker',
)

# Stock panels V-Ray replaces with its own.
_REPLACED_PANELS = {'DATA_PT_volume_render'}


def _setCompatEngines(add: bool):
    import importlib

    volumeModules = ('properties_data_volume',) if features.isEnabled(features.Feature.VOLUMES) else ()
    for moduleName in _COMPAT_PANEL_MODULES + volumeModules:
        module = importlib.import_module(f'bl_ui.{moduleName}')
        for member in set(dir(module)) - _REPLACED_PANELS:
            subclass = getattr(module, member)
            try:
                if add:
                    subclass.COMPAT_ENGINES.add(classes.VRAY_RENDER_ENGINE)
                else:
                    subclass.COMPAT_ENGINES.remove(classes.VRAY_RENDER_ENGINE)
            except Exception:
                pass


def register():
    _setCompatEngines(True)

    for regClass in getRegClasses():
        bpy.utils.register_class(regClass)
        _vrayDataPanels.add(regClass)

    _hidePanels()


def unregister():
    _restorePanels()

    _setCompatEngines(False)

    for regClass in reversed(getRegClasses()):
        bpy.utils.unregister_class(regClass)
