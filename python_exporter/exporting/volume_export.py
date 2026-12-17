# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import itertools
import os
from collections import defaultdict

import bpy
import mathutils
import numpy as np

from vray_blender import debug
from vray_blender.bin import VRayBlenderLib as vray
from vray_blender.exporting.cycles_export import cyclesVolumeShaderAttrs
from vray_blender.exporting.node_export import exportPluginWithStats, exportVRayNode, fillNodePluginDesc
from vray_blender.exporting.plugin_tracker import TrackObj, getObjTrackId
from vray_blender.exporting.tools import getFarNodeLink
from vray_blender.lib import export_utils, path_utils
from vray_blender.lib.common_settings import collectExportSceneSettings
from vray_blender.lib.defs import AttrPlugin, ExporterBase, ExporterContext, NodeContext, PluginDesc
from vray_blender.lib.names import Names
from vray_blender.lib.engine_utils import isGPUEngine
from vray_blender.nodes import utils as NodesUtils


# Grid types VDBVolume can load.
_LOADABLE_GRID_TYPES = {'FLOAT', 'DOUBLE', 'VECTOR_FLOAT', 'VECTOR_DOUBLE'}

# (grid name, FluidDomainSettings array, components). Names match the Cycles fluid attributes.
_GAS_GRIDS = (
    ('density',     'density_grid',     1),
    ('flame',       'flame_grid',       1),
    ('heat',        'heat_grid',        1),
    ('temperature', 'temperature_grid', 1),
    ('color',       'color_grid',       4),
    ('velocity',    'velocity_grid',    3),
)

_SHADER_CHANNEL_ATTRS = ('density_channel', 'transparency_channel', 'color_channel', 'emission_channel', 'temperature_channel')

_SAMPLER_PLUGINS = ('TexVolumeFloatSampler', 'TexVolumeColorSampler')

# VolumeShader colors are exported through their COLOR_TEXTURE meta attributes.
_SHADER_META_ATTRS = {'color': 'color_colortex', 'transparency': 'transparency_colortex', 'emission': 'emission_colortex'}

_tempFileIds = itertools.count()

class _VdbFile:
    """ The .vdb file used by a VDBVolume plugin, or its packed file sent as cache_stream. """
    def __init__(self, path: str, grids: set, isTemp: bool = False, frame: float = 0.0, version: tuple = (), isStream: bool = False):
        self.path     = path
        self.grids    = grids
        self.isTemp   = isTemp
        self.frame    = frame
        self.version  = version
        self.isStream = isStream


# VDBVolume plugin name -> its current file.
_writtenFiles: dict[str, _VdbFile] = {}

# Object track id -> number of geometry changes seen. Bumping it invalidates the object's temp files.
_sourceVersions: dict[int, int] = defaultdict(int)
_generation = 0


def _setWrittenFile(geomName: str, file: _VdbFile):
    """ Record the file of a VDBVolume and delete the temp file it replaces. """
    if (prev := _writtenFiles.get(geomName)) and prev.isTemp and (prev.path != file.path) and os.path.exists(prev.path):
        os.remove(prev.path)
    _writtenFiles[geomName] = file


def trackVolumeUpdates(depsgraph: bpy.types.Depsgraph):
    """ Count the geometry changes of objects, so their temp .vdb files are written again. """
    for update in depsgraph.updates:
        if update.is_updated_geometry and isinstance(update.id, bpy.types.Object):
            _sourceVersions[getObjTrackId(update.id.original)] += 1


def invalidateVolumeFiles():
    """ Make every temp .vdb file be written again on its next export. """
    global _generation
    _generation += 1


def clearVolumeFiles():
    """ Forget the .vdb files and delete the temp ones. """
    for file in _writtenFiles.values():
        if file.isTemp and os.path.exists(file.path):
            os.remove(file.path)
    _writtenFiles.clear()


def getGasDomain(obj: bpy.types.Object):
    """ Return the FLUID modifier of a gas domain object, or None. """
    fluidMod = next((m for m in obj.modifiers if m.type == 'FLUID'), None)
    if fluidMod and (fluidMod.fluid_type == 'DOMAIN') and fluidMod.domain_settings and (fluidMod.domain_settings.domain_type == 'GAS'):
        return fluidMod
    return None


def shaderNeedsUpdate(exporterCtx: ExporterContext, obj: bpy.types.Object):
    """ True when the material of a volume object or gas domain changed in this update. """
    # A material edit, including one to its node tree, sets the MATERIAL flag
    if not exporterCtx.dg.id_type_updated('MATERIAL'):
        return False
    if (obj.type != 'VOLUME') and not getGasDomain(obj):
        return False
    mtl = _getVolumeMaterial(obj)
    return (mtl is not None) and ((getObjTrackId(mtl.original) in exporterCtx.dgUpdates['all'])
                                  or (mtl.node_tree is not None and getObjTrackId(mtl.node_tree.original) in exporterCtx.dgUpdates['all']))


def searchGridNames(propGroup, context: bpy.types.Context, editText: str):
    """ Return the names of the grids in the scene's volumes and gas domains that contain editText. """
    names = set()
    for obj in context.scene.objects:
        if obj.type == 'VOLUME':
            obj.data.grids.load()
            names |= {g.name for g in obj.data.grids if g.data_type in _LOADABLE_GRID_TYPES}
        elif getGasDomain(obj):
            names |= {name for name, _, _ in _GAS_GRIDS}
    return sorted(n for n in names if editText.lower() in n.lower())


def _samplerChannels(node: bpy.types.Node, visited: set):
    """ Return the grid names read by the volume samplers upstream of the node. """
    channels = set()
    for sock in node.inputs:
        if not (link := getFarNodeLink(sock)) or (link.from_node.as_pointer() in visited):
            continue
        fromNode = link.from_node
        visited.add(fromNode.as_pointer())
        if (plugin := getattr(fromNode, 'vray_plugin', '')) in _SAMPLER_PLUGINS:
            channels |= {c.strip() for c in getattr(fromNode, plugin).channel.split(',')}
        channels |= _samplerChannels(fromNode, visited)
    return channels


def getUpdatedVolumeMaterials(exporterCtx: ExporterContext):
    """ Return the track ids of the materials with a linked Volume output that changed in this update. """
    updated = exporterCtx.dgUpdates['all']
    result = set()
    for mtl in bpy.data.materials:
        if not (mtl.use_nodes and mtl.node_tree) or ((getObjTrackId(mtl) not in updated) and (getObjTrackId(mtl.node_tree) not in updated)):
            continue
        outputNode = NodesUtils.getOutputNode(mtl.node_tree, 'MATERIAL' if mtl.vray.is_vray_class else 'SHADER')
        if outputNode and (sock := outputNode.inputs.get('Volume')) and sock.is_linked:
            result.add(getObjTrackId(mtl))
    return result


def _getVolumeMaterial(obj: bpy.types.Object):
    slot = obj.material_slots[0] if obj.material_slots else None
    mtl = slot.material if slot else None
    return mtl if (mtl and mtl.use_nodes and mtl.node_tree) else None


def _objectScale(obj: bpy.types.Object):
    """ Return |M * normalize(1, 1, 1)|, the object scale Blender applies to object-space volumes. """
    return (obj.matrix_world.to_3x3() @ mathutils.Vector((1.0, 1.0, 1.0)).normalized()).length


def _objectSpaceDensityScale(obj: bpy.types.Object):
    """ Return 1 / object scale for an object-space Volume, else 1. """
    if (obj.type != 'VOLUME') or (obj.data.render.space != 'OBJECT'):
        return 1.0
    length = _objectScale(obj)
    return 1.0 / length if length > 0.0 else 1.0


def convertCyclesVolumeShader(nodeCtx: NodeContext, obj: bpy.types.Object, outputNode: bpy.types.Node):
    """ Export the Cycles volume on outputNode as a VolumeShader for the evaluated volume object or gas domain. """
    if obj.type == 'VOLUME':
        obj.data.grids.load()
        grids = {g.name for g in obj.data.grids if g.data_type in _LOADABLE_GRID_TYPES}
    else:
        grids = {name for name, _, _ in _GAS_GRIDS}
    nodeCtx.isVolume = True
    with nodeCtx, nodeCtx.push(outputNode):
        attrs = cyclesVolumeShaderAttrs(nodeCtx, outputNode, grids, _objectSpaceDensityScale(obj))
        shaderDesc = PluginDesc(Names.nextVirtualNode(nodeCtx, "VolumeShader"), "VolumeShader")
        shaderDesc.setAttributes({_SHADER_META_ATTRS.get(k, k): v for k, v in attrs.items()})
        return exportPluginWithStats(nodeCtx, shaderDesc)


class VolumeExporter(ExporterBase):
    def __init__(self, ctx: ExporterContext):
        super().__init__(ctx)
        self.objTracker = ctx.objTrackers['OBJ']
        self.mtlNodeTracker = ctx.nodeTrackers['MTL']


    def exportVolumeObject(self, obj: bpy.types.Object, exportGeometry: bool, isVisible: bool, instance: bpy.types.DepsgraphObjectInstance = None):
        """ Export a Volume object as Node(VDBVolume, VolumeShader). Return the Node, or None if nothing was exported. """
        assert obj.is_evaluated, f"Evaluated object expected: {obj.name}"

        objName = Names.object(obj, instance)
        geomName = Names.pluginObject("VDBVolume", objName)
        volume: bpy.types.Volume = obj.data

        volume.grids.load()
        loadable = [g for g in volume.grids if g.data_type in _LOADABLE_GRID_TYPES]
        grids = {g.name for g in loadable}
        if exportGeometry and (skipped := [f"{g.name} ({g.data_type})" for g in volume.grids if g.data_type not in _LOADABLE_GRID_TYPES]):
            debug.report('WARNING', f"Volume '{obj.name}': grids not supported by V-Ray and skipped: {', '.join(skipped)}")
        voxelSide = min((min(mathutils.Matrix(g.matrix_object).to_3x3().to_scale()) for g in loadable), default=0.0)
        isModified = any(m.show_render if self.production else m.show_viewport for m in obj.original.modifiers)
        sourceId = getObjTrackId(obj.original)

        streamPacked = False
        hadStream = (geomName in _writtenFiles) and _writtenFiles[geomName].isStream
        if not loadable:
            _setWrittenFile(geomName, _VdbFile("", grids))
        elif not (volume.packed_file or isModified or not volume.grids.frame_filepath):
            _setWrittenFile(geomName, _VdbFile(bpy.path.abspath(volume.grids.frame_filepath, library=volume.original.library).replace("\\", "/"), grids))
        elif not self._cachedFile(geomName, sourceId, exportGeometry):
            if volume.packed_file and not self.exportOnly:
                # Rendering: the packed bytes go straight to VDBVolume.cache_stream, no file.
                streamPacked = True
                _setWrittenFile(geomName, _VdbFile("", grids, frame=self.dg.scene.frame_current_final, version=self._version(sourceId), isStream=True))
            else:
                path, isTemp = self._vdbPath(obj.name)
                if volume.packed_file:
                    with open(path, 'wb') as f:
                        f.write(volume.packed_file.data)
                elif not volume.grids.save(path):
                    return None
                _setWrittenFile(geomName, _VdbFile(path, grids, isTemp, self.dg.scene.frame_current_final, self._version(sourceId)))

        file = _writtenFiles[geomName]

        stepScale = 1.0
        if (volume.render.step_size > 0.0) and (voxelSide > 0.0) and (_objectScale(obj) > 0.0):
            stepSize = volume.render.step_size if volume.render.space == 'OBJECT' else volume.render.step_size / _objectScale(obj)
            stepScale = stepSize / voxelSide

        splitVelocity = (volume.velocity_x_grid, volume.velocity_y_grid, volume.velocity_z_grid)
        if volume.velocity_grid in grids:
            velocity = volume.velocity_grid
        elif all(c in grids for c in splitVelocity):
            velocity = ",".join(splitVelocity)
        else:
            velocity = ""
        velocityScale = volume.velocity_scale
        if volume.velocity_unit == 'FRAME':
            velocityScale *= self.dg.scene.render.fps / self.dg.scene.render.fps_base

        shader, channels = self._exportShader(obj, objName, grids)
        self._exportVDBVolume(obj, geomName, file.path, channels, velocity, velocityScale, stepScale)
        if streamPacked:
            vray.pluginUpdatePackedVolume(self.renderer, geomName, volume.packed_file.as_pointer())
        elif hadStream and not file.isStream and not self.fullExport:
            # Unpacked in IPR: V-Ray would fall back to the old stream if the file failed to load.
            vray.pluginResetValue(self.renderer, geomName, "cache_stream")
        return self._exportNode(obj, objName, geomName, shader, isVisible and (bool(file.path) or file.isStream), instance)


    def exportGasDomain(self, obj: bpy.types.Object, fluidMod: bpy.types.FluidModifier, exportGeometry: bool, isVisible: bool):
        """ Export a gas domain as Node(VDBVolume, VolumeShader). The grids are written with Blender's openvdb module.
            Return the Node.
        """
        assert obj.is_evaluated, f"Evaluated object expected: {obj.name}"

        objName = Names.object(obj)
        geomName = Names.pluginObject("VDBVolume", objName)

        sourceId = getObjTrackId(obj.original)
        if not self._cachedFile(geomName, sourceId, exportGeometry):
            import openvdb

            domain = fluidMod.domain_settings
            res = np.array(domain.domain_resolution)
            mesh = obj.data
            texspaceMin = np.array(mesh.texspace_location) - np.array(mesh.texspace_size)
            texspaceExtent = 2.0 * np.array(mesh.texspace_size)

            vdbGrids = []
            for name, arrayName, components in _GAS_GRIDS:
                data = getattr(domain, arrayName)
                if (cells := len(data) // components) == 0:
                    continue
                amplify = round((cells / res.prod()) ** (1.0 / 3.0))
                dims = res * amplify
                values = np.empty(len(data), np.float32)
                data.foreach_get(values)
                values = values.reshape(dims[2], dims[1], dims[0], components).transpose(2, 1, 0, 3)

                if components == 1:
                    grid = openvdb.FloatGrid()
                    grid.copyFromArray(np.ascontiguousarray(values[..., 0]), tolerance=domain.clipping)
                else:
                    grid = openvdb.Vec3SGrid()
                    grid.copyFromArray(np.ascontiguousarray(values[..., :3]))

                # index -> object = texture space box, cell centered
                voxel = texspaceExtent / dims
                offset = texspaceMin + 0.5 * voxel
                grid.transform = openvdb.createLinearTransform([[voxel[0], 0, 0, 0], [0, voxel[1], 0, 0], [0, 0, voxel[2], 0], [*offset, 1]])
                grid.name = name
                vdbGrids.append(grid)

            path, isTemp = "", False
            if vdbGrids:
                path, isTemp = self._vdbPath(obj.name)
                openvdb.write(path, grids=vdbGrids)

            _setWrittenFile(geomName, _VdbFile(path, {g.name for g in vdbGrids}, isTemp, self.dg.scene.frame_current_final, self._version(sourceId)))

        path, grids = _writtenFiles[geomName].path, _writtenFiles[geomName].grids

        velocity = 'velocity' if 'velocity' in grids else ""
        shader, channels = self._exportShader(obj, objName, grids)
        self._exportVDBVolume(obj, geomName, path, channels, velocity, fluidMod.domain_settings.velocity_scale, 1.0)
        return self._exportNode(obj, objName, geomName, shader, isVisible and bool(path))


    def _exportsToScene(self):
        return self.exportOnly and not self.commonSettings.isCloudSubmit()


    def _version(self, sourceId: int):
        return (_generation, _sourceVersions[sourceId])


    def _cachedFile(self, geomName: str, sourceId: int, exportGeometry: bool):
        """ Return the temp .vdb or stream sent for the plugin if its source has not changed since, else None. """
        file = _writtenFiles.get(geomName)
        if (file is None) or not (file.isTemp or file.isStream) or self._exportsToScene() or (exportGeometry and not self.fullExport):
            return None
        if file.isStream and (self.fullExport or self.exportOnly):
            # A new renderer or a file export does not have the stream.
            return None
        if (file.frame != self.dg.scene.frame_current_final) or (file.version != self._version(sourceId)):
            return None
        return file


    def _vdbPath(self, name: str):
        """ Return (path, is temp file) for a generated .vdb: next to the .vrscene when exporting one,
            a new file in the V-Ray temp dir otherwise.
        """
        safeName = "".join(c if c.isalnum() else '_' for c in name)
        if self._exportsToScene():
            if settings := collectExportSceneSettings(self.dg.scene, viewLayerName=self.dg.view_layer_eval.name)[0]:
                path = os.path.join(os.path.dirname(settings.filePath), f"{safeName}_{self.dg.scene.frame_current:04d}.vdb")
                return path.replace("\\", "/"), False
        return os.path.join(path_utils.getV4BTempDir(), f"{safeName}_{next(_tempFileIds)}.vdb").replace("\\", "/"), True


    def _shaderNodeContext(self, mtl: bpy.types.Material):
        """ A context for exporting the volume shader of the material and its textures. """
        nodeCtx = NodeContext(self, bpy.context.scene, bpy.data, self.renderer)
        nodeCtx.rootObj     = mtl
        nodeCtx.nodeTracker = self.mtlNodeTracker
        nodeCtx.ntree       = mtl.node_tree
        nodeCtx.material    = mtl
        nodeCtx.isVolume    = True
        return nodeCtx


    def _exportShader(self, obj: bpy.types.Object, objName: str, grids: set):
        """ Export the VolumeShader of the object's material. Return the plugin and the grids it reads. """
        mtl = _getVolumeMaterial(obj)

        if mtl and mtl.original.vray.is_vray_class:
            outputNode = NodesUtils.getOutputNode(mtl.node_tree, 'MATERIAL')
            volumeSock = outputNode.inputs.get('Volume') if outputNode else None
            if volumeSock and (link := getFarNodeLink(volumeSock)) and hasattr(link.from_node, 'VolumeShader'):
                nodeCtx = self._shaderNodeContext(mtl)
                with nodeCtx, nodeCtx.push(outputNode), TrackObj(nodeCtx.nodeTracker, getObjTrackId(mtl)):
                    shader = exportVRayNode(nodeCtx, link)
                propGroup = link.from_node.VolumeShader
                # An emitting shader gets its own LightMix channel, like the emissive BRDFs. Objects
                # sharing the material export the same shader, so register it once.
                emissive = (shader.name, 'channels', link.from_node.name, mtl.name)
                if (propGroup.emission_mode != '0') and (emissive not in self.emissiveMaterials):
                    self.emissiveMaterials.append(emissive)
                channels = {getattr(propGroup, a) for a in _SHADER_CHANNEL_ATTRS} | _samplerChannels(link.from_node, set())
                return shader, channels & grids

        outputNode = NodesUtils.getOutputNode(mtl.node_tree, 'SHADER') if mtl else None
        samplerGrids = set()
        if outputNode:
            nodeCtx = self._shaderNodeContext(mtl)
            with nodeCtx, nodeCtx.push(outputNode), TrackObj(nodeCtx.nodeTracker, getObjTrackId(mtl)):
                attrs = cyclesVolumeShaderAttrs(nodeCtx, outputNode, grids, _objectSpaceDensityScale(obj))
            samplerGrids = nodeCtx.volumeGrids & grids
        else:
            attrs = cyclesVolumeShaderAttrs(None, None, grids, _objectSpaceDensityScale(obj))

        shaderName = Names.pluginObject("VolumeShader", objName)
        shaderDesc = PluginDesc(shaderName, "VolumeShader")
        shaderDesc.setAttributes({_SHADER_META_ATTRS.get(k, k): v for k, v in attrs.items()})
        shader = export_utils.exportPlugin(self, shaderDesc)
        self.objTracker.trackPlugin(getObjTrackId(obj), shaderName)
        return shader, {attrs[a] for a in _SHADER_CHANNEL_ATTRS if a in attrs} | samplerGrids


    def _exportVDBVolume(self, obj: bpy.types.Object, geomName: str, path: str, channels: set, velocity: str, velocityScale: float, stepScale: float):
        geomDesc = PluginDesc(geomName, "VDBVolume")
        geomDesc.setAttributes({
            "cache_path"     : path,
            "cache_channels" : ",".join(sorted(channels)),
            "cache_velocity" : velocity,
            "velocity_scale" : velocityScale,
            "step_scale"     : stepScale,
        })
        export_utils.exportPlugin(self, geomDesc)
        self.objTracker.trackPlugin(getObjTrackId(obj), geomName)


    def _exportNode(self, obj: bpy.types.Object, objName: str, geomName: str, shader: AttrPlugin, isVisible: bool,
                    instance: bpy.types.DepsgraphObjectInstance = None):
        if self.fullExport and isGPUEngine(self.dg.scene):
            debug.report('WARNING', "Volumes are not supported by V-Ray GPU and will not render. Use the CPU engine.")
        nodeDesc = PluginDesc(Names.vrayNode(objName), "Node")
        nodeDesc.setAttribute("geometry", AttrPlugin(geomName))
        # A topology change of the material removes and re-creates the VolumeShader under the same
        # name, which clears Node::volume. Force the update, the server drops an unchanged value.
        shader.forceUpdate = True
        nodeDesc.setAttribute("volume", shader)
        nodeDesc.setAttribute("visible", isVisible)
        fillNodePluginDesc(self, obj, nodeDesc, mathutils.Matrix() if instance else obj.matrix_world, self.objTracker, instance=instance)
        node = export_utils.exportPlugin(self, nodeDesc)
        self.objTracker.trackPlugin(getObjTrackId(obj), nodeDesc.name, instance is not None)
        return node
