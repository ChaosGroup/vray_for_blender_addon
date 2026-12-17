# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
import numpy as np
from collections import defaultdict

from mathutils import Matrix

from vray_blender import debug, features
from vray_blender.exporting import enmesh_export, tools, volume_export
from vray_blender.exporting.instance_attrs import InstanceAttrResolver, KIND_INT, KIND_COLOR
from vray_blender.exporting.mtl_export import getMtlTopologyUpdates
from vray_blender.exporting.node_export import exportNodePlugin
from vray_blender.exporting.plugin_tracker import getObjTrackId
from vray_blender.lib.blender_utils import TestBreak, NonGeometryTypes
from vray_blender.lib.defs import ExporterBase, ExporterContext, AttrPlugin
from vray_blender.lib.names import Names
from vray_blender.plugins.geometry.GeomEnmesh import getVRayEnmeshInstancerName
from vray_blender.plugins.geometry.GeomHair import getGeomHairPluginName
from vray_blender.plugins.geometry.VRayDecal import isPluginVRayDecal

from vray_blender.lib import plugin_utils
from vray_blender.bin import VRayBlenderLib as vray


# Data holder passed to C++ for GeomInstancer export.
# Fields are separate contiguous numpy arrays for efficient bulk processing.
class InstancerData:
    def __init__(self, name, ids, tms, meshes, indices, userAttrs):
        self.name      = name
        self.count     = len(ids) if isinstance(ids, np.ndarray) else 0
        self.ids       = ids       # np.ndarray int32 (N, 8) — persistent IDs
        self.tms       = tms       # np.ndarray float32 (N, 12) — AttrTransform layout
        self.meshes    = meshes    # list[str] — unique mesh plugin names
        self.indices   = indices   # np.ndarray int32 (N,) — per-instance mesh index
        self.userAttrs = userAttrs # list[tuple[str, KIND_*, np.ndarray (N,) or (N,3)]]

    @staticmethod
    def empty(name: str):
        """ An instancer holding no instances. Exporting one clears the instance list of an
            already exported 'GeomInstancer' plugin.
        """
        noIds = np.empty(0, dtype=np.int32)
        return InstancerData(name, noIds, np.empty((0, 12), dtype=np.float32), [], noIds, [])


# Temp collector for instance data, will be converted to InstanceData before
# passing it to C++
class Instancer:
    _INITIAL_CAPACITY = 512
    # Instances staged before converting a batch into the numpy buffers.
    _FLUSH_CHUNK = 4096

    def __init__(self, inst, name: str):
        self.obj       = inst.instance_object  # The object being instanced
        self.instancer = inst.parent           # The object whose geometry determines the position and number of instances
        self.name      = name

        # All three buffers grow together depending on _count, and are allocated by the first
        # append() rather than here - an Instancer is also created empty, just to have export()
        # rewrite an existing GeomInstancer with no instances (see _getInstancer()), and at
        # _INITIAL_CAPACITY those buffers would be ~50KB of numpy nobody ever writes to.
        self._tmsBuf     = None
        self._idsBuf     = None
        self._indicesBuf = None
        self._count      = 0

        # Rows staged flat and converted a chunk at a time; a row assignment per instance
        # goes through the sequence protocol element by element. Chunked to bound memory.
        self._idRows      = []
        self._pending      = 0
        self._flushedCount = 0

        self._meshes      = []
        self._meshToIndex = {}
        self._attrCols    = {}  # name -> [KIND_*, np buffer (cap,) or (cap, 3)], zero-filled defaults


    def _flushPending(self):
        """ Convert the staged rows into the numpy buffers. """
        pending = self._pending
        if pending == 0:
            return

        start = self._flushedCount
        self._idsBuf[start:start + pending] = np.array(self._idRows, np.int32).reshape(pending, 8)
        self._idRows.clear()

        self._flushedCount = start + pending
        self._pending = 0


    def _grow(self):
        self._flushPending()

        if self._tmsBuf is None:
            # First append - allocate, nothing to carry over. See __init__.
            cap              = self._INITIAL_CAPACITY
            self._tmsBuf     = np.empty((cap, 4, 4), dtype=np.float32)
            self._idsBuf     = np.empty((cap, 8),    dtype=np.int32)
            self._indicesBuf = np.empty((cap,),      dtype=np.int32)
            return

        n                = self._count
        cap              = len(self._tmsBuf) * 2
        newTms           = np.empty((cap, 4, 4), dtype=np.float32)
        newIds           = np.empty((cap, 8),    dtype=np.int32)
        newIndices       = np.empty((cap,),       dtype=np.int32)
        newTms[:n]       = self._tmsBuf[:n]
        newIds[:n]       = self._idsBuf[:n]
        newIndices[:n]   = self._indicesBuf[:n]
        self._tmsBuf     = newTms
        self._idsBuf     = newIds
        self._indicesBuf = newIndices

        for col in self._attrCols.values():
            buf = col[1]
            newBuf = np.zeros((cap,) + buf.shape[1:], dtype=buf.dtype)
            newBuf[:n] = buf[:n]
            col[1] = newBuf


    def _attrColumn(self, name, kind):
        if (col := self._attrCols.get(name)) is None:
            cap = len(self._tmsBuf)
            shape = (cap, 3) if kind == KIND_COLOR else (cap,)
            dtype = np.int32 if kind == KIND_INT else np.float32
            col = [kind, np.zeros(shape, dtype=dtype)]
            self._attrCols[name] = col
        return col


    def append(self, persistentId, tm, nodePluginName, instAttrs=None):
        if (self._tmsBuf is None) or (self._count >= len(self._tmsBuf)):
            self._grow()

        n = self._count
        self._tmsBuf[n] = tm        # buffer protocol, a straight memcpy

        # No buffer protocol either, and indexing re-reads the whole 8-int array per element.
        self._idRows.extend(persistentId)

        self._pending += 1
        if self._pending >= self._FLUSH_CHUNK:
            self._flushPending()

        if nodePluginName not in self._meshToIndex:
            self._meshToIndex[nodePluginName] = len(self._meshes)
            self._meshes.append(nodePluginName)
        self._indicesBuf[n] = self._meshToIndex[nodePluginName]

        if instAttrs:
            for name, (kind, value) in instAttrs.items():
                colKind, buf = self._attrColumn(name, kind)
                if colKind == kind:
                    buf[n] = value
                elif colKind == KIND_COLOR:  # scalar value into a color column
                    buf[n] = float(value)
                else:                        # mismatched kind into a scalar column
                    buf[n] = value[0] if np.ndim(value) else value

        self._count += 1


    def toData(self):
        self._flushPending()

        count = self._count
        if count == 0:
            return InstancerData.empty(self.name)

        ids = self._idsBuf[:count].copy()  # (N, 8)

        # Transpose to row-major, drop the 4th column to get AttrTransform layout:
        # [row0[0:3], row1[0:3], row2[0:3], row3[0:3]] = 12 floats per transform.
        mats = self._tmsBuf[:count]  # (N, 4, 4) -- already numpy, no conversion
        tms = np.ascontiguousarray(mats.transpose(0, 2, 1)[:, :, :3], dtype=np.float32).reshape(count, 12)

        indices = self._indicesBuf[:count].copy()  # (N,)

        userAttrs = [(name, kind, np.ascontiguousarray(buf[:count]))
                     for name, (kind, buf) in self._attrCols.items()]

        return InstancerData(self.name, ids, tms, self._meshes, indices, userAttrs)


class InstancerExporter(ExporterBase):

    def __init__(self, ctx: ExporterContext, geomExporter, lightExporter):
        super().__init__(ctx)
        self.instancers       = defaultdict(dict)
        self.exporter         = self.ctx.scene.vray.Exporter
        self.geomExporter     = geomExporter
        self.lightExporter    = lightExporter
        self.objTracker       = ctx.objTrackers['OBJ']
        self.lightTracker     = ctx.objTrackers['LIGHT']
        self.objMtlTracker    = ctx.objTrackers['OBJ_MTL']
        self.instTracker      = ctx.objTrackers['INSTANCER']
        self._attrResolvers   = {}  # instancer track id -> InstanceAttrResolver | False
        self._instancerNames  = {}  # instancer track id -> Names.instancer() result
        # instancer track id -> names of the per-instance plugins exported outside the GeomInstancer
        # (decals, clippers and clip mesh Nodes), see _removeStaleInstancePlugins()
        self._exportedInstancePlugins = defaultdict(set)

        # Enmeshes tiling over the instances of their source object, see _addEnmeshInstance().
        self._enmeshesBySource   = {}  # source track id -> enmesh objects rebuilt this pass
        self._enmeshInstancers   = {}  # enmesh track id -> Instancer
        self._enmeshPrototypes   = {}  # (enmesh track id, instanced mesh session_uid) -> (GeomEnmesh, Node) names
        self._enmeshSourceGeoms  = {}  # instanced mesh session_uid -> geometry plugin to tile over or None
        self._enmeshRefNodes     = {}  # enmesh track id -> GeomEnmesh.ref_nodes, shared by its GeomEnmesh plugins


    def _resolveInstanceAttrs(self, inst: bpy.types.DepsgraphObjectInstance, parentTrackId: int):
        """ Resolve the geometry-nodes instance-domain attribute values for one instance.

            One resolver is built per root instancer object and shared by all its instances.
            Returns dict name -> (KIND_*, value) or None when the instancer carries no attributes.
        """
        if (resolver := self._attrResolvers.get(parentTrackId)) is None:
            wantedAttrs = self.referencedUserAttrNames

            instancerObj = inst.parent
            try:
                resolver = InstanceAttrResolver(instancerObj, self.interactive, wantedAttrs) \
                            if wantedAttrs else False
                if resolver and not resolver.hasAttributes():
                    resolver = False
            except Exception as exc:
                debug.printError(f"Per-instance attribute resolution failed for '{instancerObj.name}': {exc}")
                resolver = False
            self._attrResolvers[parentTrackId] = resolver

        return resolver.resolve(inst.persistent_id) if resolver else None

    def _getInstancer(
        self,
        inst: bpy.types.DepsgraphObjectInstance,
        instTrackIdOverride: int = None,
        nameOverride: str = None,
        parentTrackId: int = None
    ) -> tuple:
        """ Resolve (creating if necessary) the Instancer export item that instances of 'inst's parent
            belong to, without adding anything to it.

            When an instancer is being rebuilt during this pass but every one of its instances turns out
            hidden, the Instancer irem still has to exist so export() visits it and rewrites its
            GeomInstancer - otherwise it is never touched this pass and the previously exported,
            now-stale instances linger in the V-Ray scene. Returns (instancer, parentTrackId).
        """
        if parentTrackId is None:
            # inst.parent is the object whose vertices/faces are used for the instantiation
            parentTrackId = getObjTrackId(inst.parent)
        idInstancer = instTrackIdOverride or parentTrackId

        if nameOverride is not None:
            nameInstancer = nameOverride
        elif (nameInstancer := self._instancerNames.get(parentTrackId)) is None:
            nameInstancer = self._instancerNames[parentTrackId] = Names.instancer(inst)

        # There could be multiple instancers with the same id, but different names.
        instancersByName = self.instancers[idInstancer]
        if (instancer := instancersByName.get(nameInstancer)) is None:
            instancer = instancersByName[nameInstancer] = Instancer(inst, nameInstancer)

        return instancer, parentTrackId


    def _addInstance(
        self,
        inst: bpy.types.DepsgraphObjectInstance,
        nodePluginName: str,
        instTrackIdOverride: int = None,
        nameOverride: str = None,
        tmOverride: Matrix | None = None,
        parentTrackId: int = None,
        instAttrs: dict = None
    ):
        """ 'instAttrs' are the instance's attribute values if the caller has resolved them already,
            see _resolveInstanceAttrs().
        """
        instancedObj = inst.instance_object     # The object being instanced

        if instancedObj.type not in tools.EXPORTED_OBJECT_TYPES:
            # There are some instanced types we are not interested in, like armature or the empty
            # controller objects for instanced collections
            return

        instancer, parentTrackId = self._getInstancer(inst, instTrackIdOverride, nameOverride, parentTrackId)

        if instAttrs is None:
            instAttrs = self._resolveInstanceAttrs(inst, parentTrackId)

        tm = tmOverride if tmOverride is not None else inst.matrix_world
        instancer.append(inst.persistent_id, tm, nodePluginName, instAttrs)


    def export(self):
        # Export a GeomInstancer plugin together with a wrapping Node so that V-Ray adds
        # it to the scene. Both geometry and light instancers need the 'Node' wrapper -
        # the only difference is what the 'GeomInstancer.sources' list points at.
        for instancerId, instancers in self.instancers.items():
            for instancer in instancers.values():
                plugin_utils.createPlugin(self, instancer.name, 'GeomInstancer')
                vray.exportInstancer(self.renderer, instancer.toData())

                # Track the GeomInstancer plugin in both the instancer and the instanced_object
                self.instTracker.trackPlugin(instancerId, instancer.name)
                if instancer.obj.type == 'LIGHT':
                    self.lightTracker.trackPlugin(getObjTrackId(instancer.obj), instancer.name)
                else:
                    self.objTracker.trackPlugin(getObjTrackId(instancer.obj), instancer.name)

                nodePlugin = exportNodePlugin(self, instancer.instancer, AttrPlugin(instancer.name),
                                                instancer.name, self.objTracker, isInstancer=True)
                self.instTracker.trackPlugin(instancerId, nodePlugin.name)

                # A fur instancer is keyed by the fur object rather than by the instancer object
                # driving it, so record the association by plugin name - see
                # PersistedState.derivedInstancerNodes.
                driverTrackId = getObjTrackId(instancer.instancer)
                if instancerId != driverTrackId:
                    self.persistedState.derivedInstancerNodes.setdefault(driverTrackId, set()).add(nodePlugin.name)

                TestBreak.check(self)


    def _sceneDataName(self, obj: bpy.types.Object, dataID: int):
        """ Return the name of the geometry the scene pass keeps up to date for the instanced data block,
            or None. Only the instanced object's own scene geometry counts - finding another object which
            uses the same data block would take a walk over the whole scene.
        """
        if self.isProxyExport:
            # Proxy export looks the material slot offsets up by mesh name, see _applyProxyMaterialSlotOffset().
            return None

        # The objects the scene pass exports, see GeometryExporter._exportObjects().
        trackId = getObjTrackId(obj)
        if (trackId not in self.geomExporter.dgObjectIds) and (trackId not in self.referencedObjects):
            return None

        if trackId in self.persistedState.objectsWithStaleGeometry:
            # E.g. not part of this motion blur sample yet.
            return None

        # Matched by the data block, because raw geometry nodes instances report the instancer as their
        # object, and their geometry can have the same name as the instancer's own.
        sceneObj = obj.original.evaluated_get(self.dg)
        if (sceneObj.data is None) or (sceneObj.data.session_uid != dataID) or sceneObj.vray.isVRayFur:
            return None

        dataName = Names.objectData(sceneObj)
        return dataName if self.persistedState.objDataTracker.dataExported(dataName) else None


    def _instanceGeometryNeedsExport(self, inst: bpy.types.DepsgraphObjectInstance, obj: bpy.types.Object,
                                     shouldExportGeometry: bool):
        # 'shouldExportGeometry' only reflects what the depsgraph reported as updated, which misses
        # instances whose geometry was never exported in the first place. Pointing an instancer at a
        # different collection is such a case: Blender tags only the instancer object, so none of the
        # newly instanced objects look "changed". Exporting just the Node then leaves it pointing at a
        # geometry plugin that does not exist and the whole instancer renders empty.
        instDataMissing = not self.persistedState.objDataTracker.dataExported(Names.objectData(obj, inst))

        return shouldExportGeometry or instDataMissing


    def _clearTempMeshes(self):
        """ Clear temp meshes created while the instance iterator is valid. """
        for tempMeshObject in self.objectsWithTempMeshes:
            tempMeshObject.to_mesh_clear()
        self.objectsWithTempMeshes.clear()


    def _exportGeometryInstance(
        self,
        inst: bpy.types.DepsgraphObjectInstance,
        obj: bpy.types.Object,
        dataID: int,
        nodeKey: tuple[int, int],
        shouldExportGeometry: bool,
        exportedGeometry: dict,
        exportedNodes: dict,
    ):
        # Instance geometry is named after the instance which exported it, so without this every object
        # using the data block, and the object itself when it is also rendered directly, would export
        # its own copy.
        sharedDataName = exportedGeometry.get(dataID)
        if (not sharedDataName) and (sharedDataName := self._sceneDataName(obj, dataID)):
            self.geomExporter.markMeshInstanced(sharedDataName)

        exported = self.geomExporter.exportObject(
            obj,
            exportGeometry=self._instanceGeometryNeedsExport(inst, obj, shouldExportGeometry),
            isVisible=False,
            instance=inst,
            asyncExport=False,
            sharedDataName=sharedDataName
        )

        if exported:
            exportedNodes[nodeKey] = Names.vrayNode(Names.object(obj, inst))
            exportedGeometry.setdefault(dataID, sharedDataName or Names.objectData(obj, inst))

        self._clearTempMeshes()


    def exportInstances(self):
        """ Iterate the depsgraph instances and emit the per-instancer 'GeomInstancer' plugins.

            Geometry instances reuse the 'GeometryExporter''s '_exportObject' / 'furExporter'
            for their data export. Light instances skip mesh lights and lazily ensure their
            source 'LightXxx' plugin exists via 'LightExporter._exportLight' before being
            collected into the same per-parent 'instancer@<parent>' 'GeomInstancer' as
            geometry from that parent.

            Should be called after both geometries ('obj_export.run') and lights
            ('LightExporter.export') have finished, since the instance pass references the
            plugins they produce.
        """
        # Caches for the change-detection predicates below, scoped to this one pass -
        # InstancerExporter is constructed fresh per export (see module-level run()), so nothing
        # here needs to survive across calls.
        self._instanceChanges        = {}
        self._instancerChanges       = {}
        self._furVisibilityChanges   = {}
        self._recreatedMaterialCache = {}
        self._scatterCache           = {}
        self._clipperCache           = {}
        self._enmeshCache            = {}

        # 'self' is an 'ExporterBase', so it copy-inherits all ExporterContext fields
        # ('activeInstancers', 'dgUpdates', 'dg', ...). 'self.ctx' is the *Blender* context,
        # not the exporter context.
        self._newInstancers = self.activeInstancers.difference(self.persistedState.activeInstancers)
        self._mtlTopologyUpdates = getMtlTopologyUpdates()
        self._volumeMtlUpdates = volume_export.getUpdatedVolumeMaterials(self) if features.isEnabled(features.Feature.VOLUMES) else set()
        # Objects selected by fur objects that have been updated.
        self._updatedFurGizmoObjTrackIdSet = set(p.gizmoObjTrackId for p in self.updatedFurInfo)
        self._enmeshesToRetile = self._collectEnmeshesToRetile()

        if self._canSkipInstanceWalk():
            if self._enmeshesToRetile:
                self._retileEnmeshes()
            return

        instancersToRebuild, membership = self._collectInstancersToRebuild()
        # A rebuilt source has all its enmeshes tiled over again. Re-tiling alone leaves its GeomInstancer as is.
        self._enmeshesBySource = self._collectEnmeshesBySource(instancersToRebuild, self._enmeshesToRetile)

        instancedByParent = self._walkAndExportInstances(instancersToRebuild)

        emptiedInstancers = self._clearVanishedInstancers(membership)
        self._removeStaleInstancePlugins(instancersToRebuild)

        # An instancer that was just emptied produced no instances, so the walk recorded nothing for
        # it - and _canSkipInstanceWalk() derives every one of its per instancer signals from this
        # map. Dropping it would leave the next pass unable to see it changing, and its instances
        # would stay gone until something unrelated forced a walk. Carry the instanced objects over,
        # not merely the key, because the predicates that notice a source being shown again key on
        # INSTANCED object's track id, so an empty set would leave them nothing to test.
        #
        # Deliberately only the emptied ones. An instancer that went quiet because IT was hidden is
        # pruneInstances()' business - its instance list is intact and showing it again is one
        # 'visible' flag, which is far cheaper than the rebuild that keeping it here would provoke.
        for instancerTrackId in emptiedInstancers:
            if prevInstanced := self.persistedState.instancedObjectsByParent.get(instancerTrackId):
                instancedByParent[instancerTrackId] = prevInstanced

        self.persistedState.instancedObjectsByParent = dict(instancedByParent)

        # Export the collected instancer data
        self.export()
        self._exportEnmeshInstancers()

        # Only after a successful export - if it raises, the old snapshot has to survive so that
        # the next pass still sees these instancers as changed. Replaced wholesale rather than
        # updated, so that instancers which no longer exist drop out on their own.
        self.persistedState.instancerMembership = membership

        # Likewise, a failed pass leaves the enmesh re-tiling requests to the next one.
        self.persistedState.requestedEnmeshRetiles.clear()


    def _canSkipInstanceWalk(self):
        """ True when nothing this pass would export can have changed, so both
            dg.object_instances walks - the rebuild prepass and the export loop - can be skipped.

            A walk costs ~1 us per instance (~0.5 s for a 500k-instance scene) even when every
            instance turns out to be unchanged, because the loop still has to resolve each
            instance's object and parent before the predicates above can reject it. All the
            predicate inputs are known up front except which objects are instanced under which
            parent, and that is what persistedState.instancedObjectsByParent remembers from the
            previous real walk.

            Deliberately conservative: any signal that could feed a predicate in a way this
            pre-check does not model forces the walk.

            Enmeshes to tile over again do not count, see _retileEnmeshes().
        """
        if self.fullExport or self.allObjectsChanged:
            return False

        if self.collectionUpdate:
            # The instancerMembership comparison in the prepass below is the only thing that
            # notices an instanced collection gaining or losing a member, and it can only run if
            # the walk runs. Blender reports such a change by tagging the collection alone, so
            # neither the pair predicates nor allObjectsChanged see it - a member of a collection
            # that is not itself linked to the view layer is not even in allObjects.
            return False

        if not (known := self.persistedState.instancedObjectsByParent):
            # Nothing recorded yet - the first pass has to walk.
            return False

        if self._newInstancers or self._mtlTopologyUpdates or self._volumeMtlUpdates or self._updatedFurGizmoObjTrackIdSet:
            return False

        if set(known) & set(self.objectsWithUpdatedVisibility):
            # Fast path only, catching the instancer's OWN visibility flipping.
            # hasInstanceChanged / hasInstancerChanged also key objectsWithUpdatedVisibility by
            # each known instanced object's own track id, which this set
            # intersection does not check - that case is still caught by the exhaustive loop
            # at the end of this function, which iterates every known (objTrackId, parentId).
            return False

        if set(known) != self.activeInstancers & set(known):
            # An instancer we recorded is no longer active.
            return False

        # An instanced object or its parent appearing ANYWHERE in dg.updates can change which
        # instances exist, not merely where they are - and the pair predicates below only look at
        # the geometry and transform sets. Measured case: hiding a member of a collection that is
        # collection-instanced but not itself linked to the view layer removes its instance, while
        # reporting only a flagless entry for that object. It reaches neither allObjects nor
        # objectsWithUpdatedVisibility, so this is the only guard that catches it.
        allUpdated = self.dgUpdates['all']
        for parentTrackId, objTrackIds in known.items():
            if (parentTrackId in allUpdated) or (objTrackIds & allUpdated):
                return False

        # Same predicates the loop uses, so the two cannot drift.
        return not any(
            self._hasInstanceChanged(objTrackId, parentTrackId)
            or self._hasInstancerChanged(objTrackId, parentTrackId)
            or self._hasFurVisibilityChanged(objTrackId)
            for parentTrackId, objTrackIds in known.items()
            for objTrackId in objTrackIds
        )


    def _iterInstances(self):
        """ Yield the instances this pass is interested in, along with their track ids.

            Shared by the rebuild prepass and the export loop, so that the two can never
            disagree about which instances belong to an instancer.
        """
        for inst in self.dg.object_instances:
            if not inst.is_instance or not inst.object:
                continue

            obj = inst.object

            if obj.type in NonGeometryTypes and obj.type != 'LIGHT':
                continue

            if tools.isRedundantGeometryInstance(inst):
                continue

            if self.isProxyExport and (not tools.isProxyConvertibleGeometryType(inst.object)):
                continue

            instancer = inst.parent

            # The answer depends only on the instancer object, which is the same for every
            # instance it emits, so cache it instead of asking once per instance.
            instancerKey = instancer.as_pointer()
            isScatter = self._scatterCache.get(instancerKey)
            if isScatter is None:
                isScatter = tools.isObjectChaosScatter(instancer)
                self._scatterCache[instancerKey] = isScatter

            if isScatter:
                # Chaos Scatter preview instances; the render-time placement comes from the
                # GeomScatter plugin exported by scatter_export, not from baked transforms.
                continue

            if self.isProxyExport and self.proxyExportSettings.exportOnlySelected and not instancer.original.select_get():
                continue

            yield inst, obj, instancer, getObjTrackId(obj), getObjTrackId(instancer)


    def _collectInstancersToRebuild(self):
        """ Prepass: decide which instancers need their 'GeomInstancer' rebuilt this pass.

            A 'GeomInstancer' is rebuilt from scratch out of the instances collected during this
            pass, so it has to be rebuilt from *all* of them or not at all. Several of the change
            predicates are per instanced object though - a changed transform, a recreated
            material, fur visibility - so deciding per instance would drop every instance which
            did not itself change. Decide once per instancer instead. The short circuit keeps
            this to one predicate evaluation per instancer plus a set lookup per instance.

            Returns (instancersToRebuild: set, membership: dict[int, tuple[int, int, int]]) -
            membership is the per-instancer signature over instanced object track ids, see
            PersistedState.instancerMembership.
        """
        instancersToRebuild = set()

        # Accumulated for every instance, which is why the short circuit below only skips the
        # predicate evaluation.
        membership: dict[int, tuple[int, int, int]] = {}

        for _, obj, _, objTrackId, instancerTrackId in self._iterInstances():
            count, total, checksum = membership.get(instancerTrackId, (0, 0, 0))
            membership[instancerTrackId] = (count + 1, total + objTrackId, checksum ^ objTrackId)

            if instancerTrackId in instancersToRebuild:
                continue

            # 'updatedFurGizmoObjTrackIdSet' holds growth mesh objects, so it is matched against the
            # instanced object. 'hasFurVisibilityChanged' is the companion signal for a fur OBJECT's
            # own visibility rather than its growth mesh's or association. Folding both in here
            # rather than gating the fur block on them separately keeps the fur instancers subject
            # to the same all-or-nothing rule as the others - they are populated from this same
            # loop, so a per object trigger would rebuild one out of a single instance.
            if self._hasInstancerChanged(objTrackId, instancerTrackId) \
                    or self._hasRecreatedMaterial(objTrackId, obj) \
                    or ((obj.type == 'VOLUME') and any(getObjTrackId(s.material) in self._volumeMtlUpdates for s in obj.material_slots if s.material)) \
                    or objTrackId in self._updatedFurGizmoObjTrackIdSet \
                    or self._hasFurVisibilityChanged(objTrackId):
                instancersToRebuild.add(instancerTrackId)

        # Moving an object in or out of an instanced collection changes what the instancer produces
        # without anything reporting the instancer itself as changed, so compare the sets.
        for instancerTrackId, signature in membership.items():
            if self.persistedState.instancerMembership.get(instancerTrackId) != signature:
                instancersToRebuild.add(instancerTrackId)

        return instancersToRebuild, membership


    def _walkAndExportInstances(self, instancersToRebuild: set, onlyEnmeshSources: bool = False):
        """ Main export loop: emit per-instance geometry/light/fur/decal data and collect
            instances into 'Instancer' items which will be exported to 'GeomInstancer'
            plugins.

            'onlyEnmeshSources' skips the instances of every instancer other than the sources in
            self._enmeshesBySource, see _retileEnmeshes().

            Returns instancedByParent: dict[int, set[int]] - the objects instanced under each
            parent this pass, for the next pass's '_canSkipInstanceWalk()' check. Partial with
            'onlyEnmeshSources'.
        """
        # If object meshes are generated from a GN tree, they won't be assigned a unique vray IDs.
        # Track the first exported instance of each data block, matching the rest of the instances by
        # the session_uid of the object's data. Not by name, which modified and GN-generated meshes share.
        # NOTE: We rely on the order of the instances being always the same;
        # if not, an additional map rendom_id to id should be used.
        # NOTE: instance.random_id is stable but is not persisted to the scene.

        exportedGeometry = {} # obj.data.session_uid => name of the geometry exported for it
        exportedNodes    = {} # (obj.data.session_uid, objTrackId) => node_plugin_name
        exportedClipMeshes = {} # obj.data.session_uid => (geometry plugin of a mesh clipper or None, re-exported), see _exportClipperInstance()

        # nodePluginName, furTrackId, furName of the fur exported for each object, keyed as exportedNodes
        exportedGeomHairNodes : dict[tuple[int, int], list[tuple[str, int, str]]] = {}

        # Tracks source light objects whose 'LightXxx' plugin we have ensured during this pass.
        # In 'instanced' LightMix mode the entries are (objTrackId, instancerTrackId) tuples, since a
        # dedicated light plugin is exported per (instancer, light) pair; otherwise plain objTrackId.
        exportedLights = set()

        # Which objects are instanced under which parent, for the next pass's skip check. Recorded
        # only when the walk actually runs, so a skipped pass leaves the previous map in place.
        instancedByParent = defaultdict(set)
        useViewportVisibility = self.interactive or self.isProxyExport

        for inst, obj, instancer, objTrackId, instancerTrackId in self._iterInstances():
            if onlyEnmeshSources and (instancerTrackId not in self._enmeshesBySource):
                continue

            dataID = obj.data.session_uid
            # The Node carries the object's materials, which Object-linked slots make differ between
            # objects sharing a mesh. GN-generated geometry reports the instancer as its object.
            nodeKey = (dataID, objTrackId)

            instancedByParent[instancerTrackId].add(objTrackId)

            instanceChanged  = self._hasInstanceChanged(objTrackId, instancerTrackId)
            instancerChanged = instancerTrackId in instancersToRebuild

            # Appending an instance is what commits its instancer to being rebuilt from scratch, so
            # the light branch below must only append when the instancer is actually being rebuilt -
            # otherwise a member which changed on its own (editing a light property) would rebuild
            # the instancer out of just itself and drop all the other instances. Its source plugin
            # still has to be re-exported either way, which is why the two decisions are passed
            # separately.
            if tools.isObjectVRayDecal(obj):
                # Decals are handled outside the GeomInstancer, see _exportDecalInstance().
                if instanceChanged or instancerChanged:
                    self._exportDecalInstance(inst, instancerTrackId)
                continue

            if (not self.isProxyExport) and self._isClipper(obj, objTrackId):
                # Clippers are handled outside the GeomInstancer, see _exportClipperInstance().
                if instanceChanged or instancerChanged:
                    self._exportClipperInstance(inst, objTrackId, instancerTrackId, dataID, exportedClipMeshes,
                                                useViewportVisibility)
                continue

            if self._isEnmesh(obj, objTrackId):
                # An enmesh generates geometry in the space of its source object and is placed by a
                # world-space gizmo, so instancing it would repeat the same result. Skip it here,
                # otherwise the instancer would pick up its gizmo mesh as the instanced geometry.
                continue

            if instanceChanged or instancerChanged:
                if obj.type == 'LIGHT':
                    isSourceVisible = tools.isInstanceSourceVisible(self, inst.object, useViewportVisibility)
                    self._exportLightInstance(inst, exportedLights, instancerChanged, isSourceVisible)
                    continue
                elif nodeKey not in exportedNodes:
                    geomNeedsExport = self._shouldExportGeometry(objTrackId, instancerTrackId)
                    self._exportGeometryInstance(inst, obj, dataID, nodeKey, geomNeedsExport, exportedGeometry, exportedNodes)

            enmeshes = self._enmeshesBySource.get(instancerTrackId)

            isSourceVisible, instAttrs = False, None
            if instancerChanged or enmeshes:
                isSourceVisible = tools.isInstanceSourceVisible(self, inst.object, useViewportVisibility)
                instAttrs = self._resolveInstanceAttrs(inst, instancerTrackId) if isSourceVisible else None

            if instancerChanged:
                if isSourceVisible and (nodePluginName := exportedNodes.get(nodeKey)):
                    self._addInstance(inst, nodePluginName, parentTrackId=instancerTrackId, instAttrs=instAttrs)
                elif not isSourceVisible and not self.fullExport:
                    # Every instance sharing this data under this instancer may turn out hidden this
                    # pass; make sure the Instancer item still exists so export() rewrites its
                    # GeomInstancer (possibly empty) instead of leaving a stale instance list in place.
                    self._getInstancer(inst, parentTrackId=instancerTrackId)

            if enmeshes and isSourceVisible:
                self._addEnmeshInstance(inst, obj, enmeshes, dataID, nodeKey, instAttrs,
                                        exportedGeometry, exportedNodes)

            # An updated fur gizmo already marked this instancer for rebuild in the prepass.
            isFurInstanceChanged = instancerChanged

            # Marking fur nodes to be added to instancer.
            if isFurInstanceChanged and (nodeKey not in exportedGeomHairNodes):
                exportedGeomHairNodes[nodeKey] = self.geomExporter.furExporter.exportFursOfObject(
                    obj, inst, exportedGeometry.get(dataID))

            # Adding fur nodes to instancer. Gated on isSourceVisible for the same reason as the
            # geometry/light branches above, since fur of a hidden-source instance must not render
            # either. ALSO gated per fur node on the fur OBJECT's own visibility (furTrackId in
            # self.visibleObjects) - orthogonal to the growth mesh's visibility, matching how
            # _exportGeomHairPlugin() treats the non-instanced case ("Visibility depends only on
            # the fur object, not the growth mesh it selects"). Each fur node has its own
            # GeomInstancer bucket (keyed by furTrackId, not instancerTrackId), so the hidden case
            # needs its own _getInstancer()-alone fallback to keep that bucket from going stale
            # when every instance under it turns hidden.
            if isFurInstanceChanged and (nodePluginNames := exportedGeomHairNodes.get(nodeKey)):
                for nodePluginName, furTrackId, furName in nodePluginNames:
                    instancerName = f"instancer@{getGeomHairPluginName(furName, Names.object(instancer))}"
                    isFurVisible = isSourceVisible and (furTrackId in self.visibleObjects)
                    if isFurVisible:
                        self._addInstance(inst, nodePluginName, furTrackId, instancerName, parentTrackId=instancerTrackId,
                                          instAttrs=instAttrs)
                    elif not self.fullExport:
                        self._getInstancer(inst, furTrackId, instancerName, parentTrackId=instancerTrackId)

        return instancedByParent


    def _hasInstanceChanged(self, objTrackId, instancerTrackId):
        """ Returns True if the instance has to be exported because either the instanced object or the
            instancer have changed.
        """
        if (result := self._instanceChanges.get((objTrackId, instancerTrackId), None)) is not None:
            return result

        # Blender does not create instanced objects when the scene is rendered for the first time if
        # the instancer is invisible. This is why we need to check if the instancer has become visible
        # since the last export and process the instances if this is so.
        #
        # objTrackId in objectsWithUpdatedVisibility: the INSTANCED object's own
        # hide_viewport / hide_render may have toggled. A presence check on purpose, not
        # '.get(..., False)' like the instancer term above - a stored False (source just
        # became hidden) must still count as changed, so the instancer gets rebuilt without it.
        changed = self.objectsWithUpdatedVisibility.get(instancerTrackId, False) \
                    or (objTrackId in self.objectsWithUpdatedVisibility) \
                    or (objTrackId in self.dgUpdates['geometry']) \
                    or (instancerTrackId in self.dgUpdates['geometry']) \
                    or (objTrackId in self.dgUpdates['objTree']) \
                    or (objTrackId in self.dgUpdates['animated'])

        self._instanceChanges[(objTrackId, instancerTrackId)] = changed
        return changed


    def _shouldExportGeometry(self, objTrackId, instancerTrackId):
        return self.fullExport \
            or self.objectsWithUpdatedVisibility.get(instancerTrackId, False) \
            or (objTrackId in self.dgUpdates['geometry']) \
            or (instancerTrackId in self._newInstancers)


    def _hasInstancerChanged(self, objTrackId, instancerTrackId):
        if (result := self._instancerChanges.get((objTrackId, instancerTrackId), None)) is not None:
            return result

        changed = self.fullExport \
                    or self.objectsWithUpdatedVisibility.get(instancerTrackId, False) \
                    or (objTrackId in self.objectsWithUpdatedVisibility) \
                    or objTrackId in self.dgUpdates['transform'] \
                    or instancerTrackId in self.dgUpdates['geometry'] \
                    or instancerTrackId in self.dgUpdates['transform'] \
                    or (instancerTrackId not in self.persistedState.activeInstancers) and (instancerTrackId in self.activeInstancers)

        self._instancerChanges[(objTrackId, instancerTrackId)] = changed
        return changed


    def _hasFurVisibilityChanged(self, objTrackId):
        """ True if the visibility of a fur object that selects 'objTrackId' as a growth mesh
            changed since the last pass - e.g. hiding the "V-Ray Fur" object itself, as opposed
            to hiding the growth mesh it grows on, a separate, orthogonal signal; see
            isSourceVisible / self.visibleObjects at the fur-instance call site.
        """
        if (result := self._furVisibilityChanges.get(objTrackId)) is not None:
            return result

        result = any(furTrackId in self.objectsWithUpdatedVisibility
                    for furTrackId in self.geomExporter.furExporter.furTrackIdsSelecting(objTrackId))

        self._furVisibilityChanges[objTrackId] = result
        return result


    def _isClipper(self, obj: bpy.types.Object, objTrackId: int):
        # The answer depends only on the instanced object, so ask once rather than per instance.
        if (result := self._clipperCache.get(objTrackId)) is None:
            result = self._clipperCache[objTrackId] = tools.isObjectClipper(obj)
        return result


    def _isEnmesh(self, obj: bpy.types.Object, objTrackId: int):
        # Cached for the same reason as _isClipper().
        if (result := self._enmeshCache.get(objTrackId)) is None:
            result = self._enmeshCache[objTrackId] = tools.isObjectVRayEnmesh(obj)
        return result


    def _hasRecreatedMaterial(self, objTrackId: int, obj: bpy.types.Object):
        if (result := self._recreatedMaterialCache.get(objTrackId)) is not None:
            return result
        result = any(getObjTrackId(s.material) in self._mtlTopologyUpdates for s in obj.material_slots if s.material is not None)
        self._recreatedMaterialCache[objTrackId] = result
        return result


    def _clearVanishedInstancers(self, membership: dict):
        """ Rewrite as empty the 'GeomInstancer' plugins of the instancers which produced
            instances during the previous pass but none during this one, while remaining
            visible themselves. Their per-instance decals and clippers are removed.

            For some dupli types Blender drops the instances from the depsgraph altogether once
            the instanced object is hidden, instead of yielding them for us to filter out -
            measured on 5.0.1, legacy VERTS/FACES parenting does exactly that for the monitor
            icon. Nothing is then collected for that instancer, so it never enters
            self.instancers, export() never revisits it, and the instances it exported last
            pass would keep rendering.

            An instancer whose instances went away because IT was hidden is deliberately left
            alone: pruneInstances() already hides its wrapping 'node@instancer@...' and shows it
            again when the instancer comes back, and that path relies on the instance list still
            being there. Emptying it here would leave nothing to show.

            Fur is out of scope here: 'membership' is keyed by the instancer object's track id,
            while a fur bucket is keyed by its fur object's ('instancer@VRayFur@...', see the fur
            branch of _walkAndExportInstances), so a fur instancer never appears in 'vanished' and
            is never emptied by this pass.

            Returns the track ids actually emptied, for exportInstances() to keep under watch.
        """
        emptied = set()

        if self.fullExport:
            # Nothing pre-exists to clear.
            return emptied

        if not (vanished := set(self.persistedState.instancerMembership) - set(membership)):
            return emptied

        objectsByTrackId = {getObjTrackId(o): o for o in self.sceneObjects}

        for instancerTrackId in vanished:
            if (instancerObj := objectsByTrackId.get(instancerTrackId)) is None:
                # No longer in the scene - pruneInstances() removes its plugins outright.
                continue

            # The same test pruneInstances() applies, so the two cannot disagree about which of
            # them owns this instancer.
            isInstancerShown = tools.visibleGet(self, instancerObj) if self.interactive else not instancerObj.hide_render
            if not isInstancerShown:
                continue

            for pluginName in list(self.instTracker.getPlugins(instancerTrackId)):
                # The 'GeomInstancer' itself, not the 'node@instancer@...' wrapper around it.
                if pluginName.startswith('instancer@'):
                    plugin_utils.createPlugin(self, pluginName, 'GeomInstancer')
                    vray.exportInstancer(self.renderer, InstancerData.empty(pluginName))
                    emptied.add(instancerTrackId)
                elif _isInstancePlugin(pluginName):
                    # A decal or clipper of a vanished instance, see _removeStaleInstancePlugins()
                    vray.pluginRemove(self.renderer, pluginName)
                    self.instTracker.forgetPlugin(instancerTrackId, pluginName)
                    emptied.add(instancerTrackId)

        return emptied


    def _removeStaleInstancePlugins(self, instancersToRebuild: set):
        """ Remove the per-instance decals, clippers and clip mesh Nodes which this pass did not
            re-export.

            Instanced geometry that goes out of date is harmless - the source 'Node' plugins are
            exported invisible and simply stop being referenced by the 'GeomInstancer'. A decal or
            a clipper has no such wrapper, it is a scene level plugin which keeps affecting the render
            until it is gone. Pointing 'instance_collection' at another collection is the typical
            case: the plugins of the previous collection are left behind with no instance to match them.

            Removed rather than disabled, because pruneInstances() re-enables every plugin still
            tracked under a shown instancer on each update.

            Only instancers which were rebuilt during this pass are considered, otherwise the still
            valid plugins of the untouched ones would be removed as well.
        """
        for instancerTrackId in instancersToRebuild:
            live = self._exportedInstancePlugins.get(instancerTrackId, set())

            for pluginName in list(self.instTracker.getPlugins(instancerTrackId)):
                if _isInstancePlugin(pluginName) and (pluginName not in live):
                    vray.pluginRemove(self.renderer, pluginName)
                    self.instTracker.forgetPlugin(instancerTrackId, pluginName)


    def _exportDecalInstance(self, inst: bpy.types.DepsgraphObjectInstance, instancerTrackId: int):
        """ Export a dedicated 'VRayDecal' plugin for a single instance of a decal object.

            'GeomInstancer' does not instance 'VRayDecal' correctly, so a decal cannot be collected
            into the parent's instancer the way meshes and lights are. A decal also carries its own
            transform, so instead of one prototype driven by the instancer we export one decal per
            instance, placed at the instance's world transform.
        """
        obj = inst.object
        instancerObj = inst.parent.original
        isVisible = tools.visibleGet(self, instancerObj) if self.interactive else not instancerObj.hide_render

        with self.objectContext.push(obj):
            pluginName = self.geomExporter.exportVRayDecal(obj, isVisible, inst)

        self._trackInstancePlugins(instancerTrackId, [pluginName])


    def _exportClipperInstance(self, inst: bpy.types.DepsgraphObjectInstance, objTrackId: int,
                               instancerTrackId: int, dataID: int, exportedClipMeshes: dict,
                               useViewportVisibility: bool):
        """ Export a dedicated 'VRayClipper' plugin for a single instance of a clipper object.

            A clipper is a scene level plugin, so like a decal it gets one plugin per instance, placed
            at the instance's world transform. Neither can a mesh clipper's clip mesh go into the
            GeomInstancer, where it would render as plain geometry, so a mesh clipper instance gets its
            own Node for it as well.
        """
        obj = inst.object

        if not tools.isInstanceSourceVisible(self, obj, useViewportVisibility):
            # Hiding the source rebuilds the instancer, which removes the clipper not exported here.
            return

        instancerObj = inst.parent.original
        isVisible = tools.visibleGet(self, instancerObj) if self.interactive else not instancerObj.hide_render

        with self.objectContext.push(obj):
            clipMeshNodeName = None
            clipMeshUpdated = False
            if obj.vray.VRayClipper.use_obj_mesh:
                # The instances of one data block share its mesh, as in the GeomInstancer.
                if dataID in exportedClipMeshes:
                    # None is cached too, so that a missing mesh is not looked for again per instance.
                    clipMeshGeom, clipMeshUpdated = exportedClipMeshes[dataID]
                else:
                    clipMeshGeom, clipMeshUpdated = self._exportClipMesh(inst, objTrackId, instancerTrackId)
                    exportedClipMeshes[dataID] = (clipMeshGeom, clipMeshUpdated)

                if clipMeshGeom is None:
                    return

                # Without 'instance', which would leave the transform to the GeomInstancer. Named after
                # the clipper ('node@clipper@...'), because Names.object(obj, inst) is also the name of
                # the Node this instance gets as plain geometry once it stops being a clipper.
                nodePlugin = exportNodePlugin(self, obj, clipMeshGeom, tools.getVRayClipperPluginName(obj, inst),
                                              self.objTracker, tmOverride=inst.matrix_world, visible=isVisible)
                clipMeshNodeName = nodePlugin.name

                # Owned by the instancer. Left with the source object, syncObjVisibility() would tie it
                # to the source's visibility, which instances do not follow.
                self.objTracker.forgetPlugin(objTrackId, clipMeshNodeName)

            clipperName = self.geomExporter.exportClipper(obj, inst, clipMeshNodeName, isVisible, clipMeshUpdated)

        self._trackInstancePlugins(instancerTrackId, [n for n in (clipperName, clipMeshNodeName) if n is not None])


    def _exportClipMesh(self, inst: bpy.types.DepsgraphObjectInstance, objTrackId: int,
                        instancerTrackId: int) -> tuple[AttrPlugin | None, bool]:
        """ Export the mesh of a mesh clipper instance, without a Node.

            Returns its geometry plugin, or None when there is no mesh, and whether the mesh was
            re-exported.
        """
        obj = inst.object
        meshDataName = Names.objectData(obj, inst)
        objDataTracker = self.persistedState.objDataTracker

        shouldExportGeometry = self._shouldExportGeometry(objTrackId, instancerTrackId)
        exported = self._instanceGeometryNeedsExport(inst, obj, shouldExportGeometry)
        if exported:
            geomPlugin = self.geomExporter.exportMesh(obj, inst, meshDataName, asyncExport=False)
            self._clearTempMeshes()
        elif objDataTracker.dataExported(meshDataName):
            geomPlugin = AttrPlugin(objDataTracker.getPluginName(meshDataName))
        else:
            geomPlugin = None

        if (geomPlugin is None) or geomPlugin.isEmpty():
            return None, False

        self.objTracker.trackPlugin(objTrackId, geomPlugin.name, True)
        return geomPlugin, exported


    def _trackInstancePlugins(self, instancerTrackId: int, pluginNames: list[str]):
        # Owned by the instancer, so that the per-instance plugins are removed together with it.
        for pluginName in pluginNames:
            self.instTracker.trackPlugin(instancerTrackId, pluginName)
        self._exportedInstancePlugins[instancerTrackId].update(pluginNames)


    def _collectEnmeshesToRetile(self):
        """ Return the track ids of the enmeshes which have to be tiled over the instances of their
            source object again for a reason the instancer change predicates do not see:
              - the enmesh was re-exported, which includes its source being shown or hidden, see
                enmesh_export.enmeshNeedsUpdate();
              - an instanced mesh changed - the source's GeomInstancer only references its Node,
                but a GeomEnmesh has to tile over the new mesh.
        """
        state = self.persistedState
        sourceByEnmesh = state.instancingEnmeshSources

        # An enmesh which stopped instancing has been cleaned up by the object pass already.
        state.requestedEnmeshRetiles.intersection_update(sourceByEnmesh)

        geomUpdates = self.dgUpdates['geometry']
        changedSources = {s for s in set(sourceByEnmesh.values())
                          if state.instancedObjectsByParent.get(s, set()) & geomUpdates}

        return state.requestedEnmeshRetiles | {e for e, s in sourceByEnmesh.items() if s in changedSources}


    def _retileEnmeshes(self):
        """ Tile the enmeshes of self._enmeshesToRetile over the instances of their sources again,
            when nothing else changed. No GeomInstancer is rebuilt, so the rebuild prepass is skipped
            and the walk skips the instances of the other instancers.
        """
        self._enmeshesBySource = self._collectEnmeshesBySource(set(), self._enmeshesToRetile)

        if self._enmeshesBySource:
            self._walkAndExportInstances(set(), onlyEnmeshSources=True)
            self._exportEnmeshInstancers()

        self.persistedState.requestedEnmeshRetiles.clear()


    def _collectEnmeshesBySource(self, rebuiltSources: set, enmeshes: set):
        """ Map the track id of each source object to its enmesh objects to rebuild: those in
            'enmeshes', and all enmeshes of the sources in 'rebuiltSources'. A hidden enmesh is not
            in the depsgraph - it is rebuilt when shown again, because the object pass re-exports
            it then.
        """
        wanted = {e: s for e, s in self.persistedState.instancingEnmeshSources.items()
                  if (e in enmeshes) or (s in rebuiltSources)}
        if not wanted:
            return {}

        enmeshesBySource = defaultdict(list)
        for obj in self.dg.objects:
            if (sourceTrackId := wanted.get(getObjTrackId(obj))) is not None:
                enmeshesBySource[sourceTrackId].append(obj)

        return enmeshesBySource


    def _getEnmeshSourceGeom(self, inst: bpy.types.DepsgraphObjectInstance, obj: bpy.types.Object, dataID: int,
                             nodeKey: tuple[int, int], exportedGeometry: dict, exportedNodes: dict):
        """ Return the base geometry plugin of instanced mesh 'dataID' for the enmeshes to tile over,
            or None if the instanced object exports no mesh of its own.

            The walk exports that plugin only for the instancers it rebuilds, and re-tiling an enmesh
            does not rebuild its source. So take the one exported this pass or by the scene pass, else
            the one an earlier pass exported, and export it only if none exists.
        """
        if dataID in self._enmeshSourceGeoms:
            return self._enmeshSourceGeoms[dataID]

        objDataTracker = self.persistedState.objDataTracker
        geomName = None
        if tools.isEnmeshSurfaceObject(obj):
            # An instance sharing the scene's mesh no longer tracks a mesh of its own.
            dataName = exportedGeometry.get(dataID) or self._sceneDataName(obj, dataID)
            if dataName is None:
                dataName = Names.objectData(obj, inst)
                if not objDataTracker.dataExported(dataName):
                    self._exportGeometryInstance(inst, obj, dataID, nodeKey, False, exportedGeometry, exportedNodes)
                    dataName = exportedGeometry.get(dataID)

            # A mesh without faces exports no geometry plugin, and a GeomEnmesh linked to a missing
            # one keeps tiling over its previous source_mesh. A proxy's plugin is not named after its
            # data, so ask the tracker for it.
            if dataName is not None:
                geomName = objDataTracker.getPluginName(dataName)

        self._enmeshSourceGeoms[dataID] = geomName
        return geomName


    def _addEnmeshInstance(self, inst: bpy.types.DepsgraphObjectInstance, obj: bpy.types.Object, enmeshes: list,
                           dataID: int, nodeKey: tuple[int, int], instAttrs: dict | None,
                           exportedGeometry: dict, exportedNodes: dict):
        """ Tile 'enmeshes' over one visible instance of their source object.

            The tiled geometry lives in the space of the mesh it tiles over, so one GeomEnmesh per
            instanced mesh is enough. Each enmesh gets its own GeomInstancer, placing that geometry
            at every instance of the mesh like the source's GeomInstancer places the mesh itself.
        """
        sourceGeomName = self._getEnmeshSourceGeom(inst, obj, dataID, nodeKey, exportedGeometry, exportedNodes)
        if sourceGeomName is None:
            return

        for enmeshObj in enmeshes:
            enmeshTrackId = getObjTrackId(enmeshObj)

            if (prototype := self._enmeshPrototypes.get((enmeshTrackId, dataID))) is None:
                if (refNodes := self._enmeshRefNodes.get(enmeshTrackId)) is None:
                    refNodes = self._enmeshRefNodes[enmeshTrackId] = \
                        enmesh_export.getEnmeshRefNodes(self.geomExporter, enmeshObj)

                with self.objectContext.push(enmeshObj):
                    prototype = enmesh_export.exportEnmeshPrototype(self.geomExporter, enmeshObj, inst, sourceGeomName,
                                                                    refNodes)
                self._enmeshPrototypes[(enmeshTrackId, dataID)] = prototype

            if (instancer := self._enmeshInstancers.get(enmeshTrackId)) is None:
                instancer = self._enmeshInstancers[enmeshTrackId] = Instancer(inst, getVRayEnmeshInstancerName(enmeshObj))

            instancer.append(inst.persistent_id, inst.matrix_world, prototype[1], instAttrs)


    def _exportEnmeshInstancers(self):
        """ Export the GeomInstancers filled by _addEnmeshInstance(), and remove the plugins of the
            enmeshes being rebuilt which no longer tile over anything.
        """
        for enmeshes in self._enmeshesBySource.values():
            for enmeshObj in enmeshes:
                enmeshTrackId = getObjTrackId(enmeshObj)

                if (instancer := self._enmeshInstancers.get(enmeshTrackId)) is None:
                    # The source instances no mesh any more, e.g. because it was hidden. Unlike the
                    # mesh of a hidden source, which is still exported for the enmesh, the instances
                    # of a hidden instancer are not in the depsgraph at all - the same holds for fur.
                    enmesh_export.removeEnmeshInstancing(self.geomExporter, enmeshObj)
                    continue

                plugin_utils.createPlugin(self, instancer.name, 'GeomInstancer')
                vray.exportInstancer(self.renderer, instancer.toData())
                self.objTracker.trackPlugin(enmeshTrackId, instancer.name)

                # Tracked under the enmesh, so it is shown and hidden along with the enmesh object.
                nodePlugin = exportNodePlugin(self, enmeshObj, AttrPlugin(instancer.name), instancer.name,
                                              self.objTracker, isInstancer=True,
                                              visible=(enmeshTrackId in self.visibleObjects))

                live = {instancer.name, nodePlugin.name}
                for (trackId, _), names in self._enmeshPrototypes.items():
                    if trackId == enmeshTrackId:
                        live.update(names)

                # The meshes the source stopped instancing.
                enmesh_export.removeEnmeshInstancing(self.geomExporter, enmeshObj, keep=live)

                TestBreak.check(self)


    def _useInstancedLightMix(self):
        """ True when the active LightMix render channel is in 'instanced' mode and we are producing
            LightMix render channels (production or IPR-VFB export).
        """
        return (self.activeLightMixNode is not None) \
            and (self.activeLightMixNode.RenderChannelLightMix.mode == 'instanced') \
            and (self.production or self.iprVFB)

    def _exportLightInstance(self, inst: bpy.types.DepsgraphObjectInstance, exportedLights: set,
                              instancerChanged: bool, isSourceVisible: bool):
        """ Ensure the 'LightXxx' plugin for an instanced light object, and optionally collect the
            instance into the parent's 'GeomInstancer'.

            'instancerChanged' must be False unless the instancer is being rebuilt this pass, see
            the call site. The instance is added to it only when 'isSourceVisible' is also True.

            A hidden instance is simply not added - this function does NOT resolve an empty bucket
            for it. A parent that instances geometry as well shares the same 'instancer@<parent>'
            bucket, which the geometry branch of _walkAndExportInstances keeps alive; a parent that
            instances only hidden lights is left to _clearVanishedInstancers().
        """
        obj = inst.instance_object

        useLightMix = self._useInstancedLightMix()
        instancerObj = inst.parent
        pluginNameBase = Names.instancedLight(obj, instancerObj) if useLightMix else Names.object(obj)
        pluginNames = [pluginNameBase]

        if obj.data.vray.light_type == 'MESH':
            from vray_blender.plugins.light.LightMesh import getLightMeshGeometryObjects, getLightMeshPluginName
            
            if not (geomObjs := getLightMeshGeometryObjects(self, obj)):
                # Skip instancer export when the LightMesh has no geometry selected.
                # Any previously created instancer is now stale, so remove it.
                instTracker = self.objTrackers['INSTANCER']
                instTrackerId = getObjTrackId(instancerObj.original)
                for pluginName in instTracker.getOwnedPlugins(instTrackerId):
                    vray.pluginRemove(self.renderer, pluginName)
                instTracker.forget(instTrackerId)
                return
            
            pluginNames = [getLightMeshPluginName(pluginNameBase, getObjTrackId(o)) for o in geomObjs]

        # In 'instanced' LightMix mode, each object that instances lights gets its own LightSelect
        # render channel, and each instanced light is exported as a dedicated plugin (separate from
        # the source light) so its contribution is attributable to that channel. This only applies
        # to full production/IPR-VFB exports, where LightMix render channels are produced.
        # For that reason, we need to use the instancer object track id to identify the light as there could be
        # multiple instancers that instance the same light.
        exportedLightKey = (getObjTrackId(obj), getObjTrackId(instancerObj)) if useLightMix else getObjTrackId(obj)

        if exportedLightKey not in exportedLights:
            # If the original is visible the regular light pass exports the plugin. Both modes
            # must agree on "visible": an instancing source is normally hidden by EXCLUDING its
            # collection, which hide_render does not reflect but the depsgraph does.
            if self.interactive:
                originalIsVisible = tools.visibleGet(self, obj.original)
            else:
                originalIsVisible = (not obj.original.hide_render) \
                                    and (obj.original.name in self.dg.objects)
            exportLightPlugin = useLightMix or (not originalIsVisible)

            if exportLightPlugin:
                with self.objectContext.push(obj):
                    # Don't export the LightSelect render channel if we are in 'instanced' LightMix mode.
                    self.lightExporter.exportLight(obj, pluginNameOverride=pluginNameBase, lightSelectExportEnabled=not useLightMix)

                
                for pluginName in pluginNames:
                    # Disable the light plugin, so that the original light is not visible in the render result.
                    vray.pluginUpdateInt(self.renderer, pluginName, 'enabled', False)
                
                # Export the LightSelect render channel for the instancer object.
                if useLightMix and (instancerObj.original not in self.noLightMixObjects):
                    self.lightExporter.exportLightSelectChannel(instancerObj.name, pluginNames, obj.name)

            exportedLights.add(exportedLightKey)

        if not instancerChanged:
            return

        if not isSourceVisible:
            return

        if obj.data.vray.light_type == 'MESH':
            for pluginName in pluginNames:
                self._addInstance(inst, pluginName)
        else:
            # The 'LightXxx' plugin already carries the source light's world transform
            # (set by 'LightExporter._exportLightPlugin' from 'obj.matrix_world'). V-Ray
            # composes the source's transform with the per-instance transform we pass to
            # 'GeomInstancer'. Feed in 'inst.matrix_world @ source^-1' so the composition
            # 'relative @ source' yields 'inst.matrix_world' and each instance ends up at
            # its actual world position with its own scale (not the source's).
            sourceTm = obj.matrix_world
            relativeTm = inst.matrix_world @ sourceTm.inverted()

            self._addInstance(inst, pluginNames[0], tmOverride=relativeTm)


    @staticmethod
    def pruneInstances(exporterCtx: ExporterContext):
        """ Remove plugins associated with instanced objects.

            @param prevActiveInstancers - a set of track object IDs, snapshot of the state before the current export
            @param exporterCtx - the exporter context of the current export
        """
        instTracker = exporterCtx.objTrackers['INSTANCER']

        def removeInstancer(instancerTrackId):
            # NOTE: export() also registers these plugins in OBJ/LIGHT - the GeomInstancer under
            # the INSTANCED object, the wrapping Node under the instancer object - and those
            # registrations are deliberately left behind here. Each ObjTracker refcounts
            # independently, so clearing them would mean scanning every tracked object in two
            # trackers per removed plugin, and the only consequence of not doing it is that
            # syncObjVisibility() keeps addressing a plugin name that no longer exists, which the
            # server answers with a debug log and no state change. Not worth an O(objects) scan on
            # the interactive prune path; obj_export.prunePlugins() clears them when the object
            # itself goes away.
            for pluginName in instTracker.getOwnedPlugins(instancerTrackId):
                vray.pluginRemove(exporterCtx.renderer, pluginName)

            instTracker.forget(instancerTrackId)

        # Instancer nodes which are tracked under something other than the instancer object driving
        # them, see PersistedState.derivedInstancerNodes. Their visibility follows the driving
        # instancer object and nothing else, so they are excluded from the pass over the object they
        # are keyed under - a fur instancer must not react to the fur object being hidden, in the
        # same way that hiding any other member of a collection does not affect its instances.
        derivedInstancerNodes = exporterCtx.persistedState.derivedInstancerNodes
        allDerivedNodes = set().union(*derivedInstancerNodes.values()) if derivedInstancerNodes else set()

        def showInstancer(instancerTrackId, show: bool):
            for pluginName in instTracker.getOwnedPlugins(instancerTrackId):
                if pluginName in allDerivedNodes:
                    continue

                if pluginName.startswith('node@instancer@') or tools.isPluginClipMeshNode(pluginName):
                    vray.pluginUpdateInt(exporterCtx.renderer, pluginName, 'visible', show)
                elif isPluginVRayDecal(pluginName) or tools.isPluginVRayClipper(pluginName):
                    # Decals and clippers instanced by this object are separate plugins, not
                    # instancer sources.
                    vray.pluginUpdateInt(exporterCtx.renderer, pluginName, 'enabled', show)

        instancers = [o for o in exporterCtx.sceneObjects if (o.is_instancer or o.vray.isVRayFur)]

        instancerVisibility = {}

        for instancer in instancers:
            show = tools.visibleGet(exporterCtx, instancer) if exporterCtx.interactive else not instancer.hide_render
            showInstancer(getObjTrackId(instancer), show)
            instancerVisibility[getObjTrackId(instancer)] = show

        # Apply the driving instancer object's visibility to the nodes excluded above. By plugin name
        # rather than by track id, because one fur object drives one instancer per instancer object
        # and all of them are tracked under that single fur track id - going through the track id
        # would hide the fur of every instancer at once.
        for driverTrackId, pluginNames in derivedInstancerNodes.items():
            if (show := instancerVisibility.get(driverTrackId)) is None:
                # The driving object is no longer an instancer or is gone from the scene. Leave these
                # plugins alone, removeInstancer() below deals with the deletion case.
                continue

            for pluginName in pluginNames:
                vray.pluginUpdateInt(exporterCtx.renderer, pluginName, 'visible', show)

        for objTrackId in exporterCtx.persistedState.activeInstancers.difference(exporterCtx.activeInstancers):
            # The instancer has been deleted, remove all plugins associated with it.
            removeInstancer(objTrackId)

        # Drop the driving objects which are gone from the scene entirely. derivedInstancerNodes is
        # only ever added to (see export()), so without this it keeps growing for the whole session
        # and keeps naming plugins that were removed above - which also permanently excludes those
        # names from showInstancer() through allDerivedNodes. Objects that are merely hidden or no
        # longer instancers stay, because they are still in the scene with their nodes still live.
        liveTrackIds = {getObjTrackId(o) for o in exporterCtx.sceneObjects}
        for driverTrackId in [t for t in derivedInstancerNodes if t not in liveTrackIds]:
            del derivedInstancerNodes[driverTrackId]


def _isInstancePlugin(pluginName: str):
    """ True for the per-instance plugins exported outside the 'GeomInstancer' - decals, clippers
        and the clip mesh Nodes of mesh clippers.
    """
    return isPluginVRayDecal(pluginName) or tools.isPluginVRayClipper(pluginName) \
        or tools.isPluginClipMeshNode(pluginName)


def run(ctx: ExporterContext, geomExporter, lightExporter):
    """ Module-level entry point for the instance export pass.

        Mirrors 'obj_export.run' / 'light_export.LightExporter(...).export()' so renderers
        can hook the instancer export into their pipeline with a single call. Must be invoked
        after both geometries and lights have been exported.
    """
    if ctx.preview:
        # Preview scenes don't have instances and lack the depsgraph state that the
        # iteration relies on.
        return

    InstancerExporter(ctx, geomExporter, lightExporter).exportInstances()
