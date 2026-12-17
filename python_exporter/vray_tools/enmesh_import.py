# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Import the Nodes of GeomEnmesh plugins as V-Ray Enmesh objects, for SceneImporter.

    Such a Node renders the tiles in the space of the source object, so it carries the source's
    transform, while the gizmo is world space. SceneImporter._importNodeObject() queues the Nodes in
    importer.pendingEnmeshes, and importEnmeshes() makes them once every other Node object exists, as
    an enmesh links to its source and reference objects.

    V-Ray for Blender writes an enmesh whose source object instances meshes as a GeomEnmesh per
    instanced mesh, with hidden Nodes that a GeomInstancer of the enmesh places at every instance of
    that mesh. They become one enmesh, whose source is the point cloud the instancer phase makes for
    the GeomInstancer placing the meshes, see linkInstancedSources(). A source that also renders a mesh
    of its own is imported as that mesh and the point cloud, so its enmesh becomes two, one over each.
"""

import math

import bpy
import mathutils
import numpy as np

from vray_blender import debug, features
from vray_blender.nodes import importing as NodesImport
from vray_blender.plugins.geometry.GeomEnmesh import ENMESH_UNMAPPED_ATTRS, createEnmeshObject, filterEnmeshRefObject, \
                                                     filterEnmeshSourceObject, generateEnmeshPreviewMesh, \
                                                     getEnmeshGizmoBasis, setRotationStepsFromVRay
from vray_blender.vray_tools import import_common, instancer_import
from vray_blender.vray_tools.import_common import refName as _refName, sceneName as _sceneName, \
                                                 scenePathKey as _scenePathKey


# Not copied to the property group as they are. _importEnmesh() converts the UV map and the flip axis.
_SKIPPED_ATTRS = ENMESH_UNMAPPED_ATTRS | {'map_channel', 'map_channel_name', 'flip_axis'}


def importEnmeshes(importer):
    """ Import the Nodes queued in importer.pendingEnmeshes, and fill importer.enmeshInstancers. """
    if not importer.pendingEnmeshes:
        return

    enmeshNodes = {nodeDesc['Name'] for nodeDesc, _ in importer.pendingEnmeshes}
    placers = {}   # Node name -> the GeomInstancers placing it
    for desc in importer.byType.get('GeomInstancer', []):
        sources = _instancerSources(desc)
        if sources and (sources <= enmeshNodes):
            importer.enmeshInstancers.add(desc['Name'])
        for name in sources:
            placers.setdefault(name, []).append(desc)

    instancedEnmeshes = {}   # GeomInstancer name -> (that GeomInstancer, the (Node, GeomEnmesh) pairs it places)
    for nodeDesc, enmeshDesc in importer.pendingEnmeshes:
        placer = placers.get(nodeDesc['Name'], [None])[0]
        if not features.isEnabled(features.Feature.ENMESH):
            importer.stats.skipped['GeomEnmesh (feature disabled)'] += 1
        elif placer is None:
            try:
                _importEnmesh(importer, nodeDesc, enmeshDesc)
            except Exception as e:
                importer._recordError(nodeDesc['Name'], 'enmesh', e)
        elif not importer.options.importInstances:
            # Without the instancers there is no source to tile over.
            importer.stats.skipped['GeomEnmesh (instances not applied)'] += 1
        elif placer['Name'] in importer.enmeshInstancers:
            instancedEnmeshes.setdefault(placer['Name'], (placer, []))[1].append((nodeDesc, enmeshDesc))
        else:
            # Blender cannot instance an enmesh object.
            importer.stats.skipped['GeomEnmesh (instanced source)'] += 1

    for instancerDesc, prototypes in instancedEnmeshes.values():
        try:
            _importInstancedEnmesh(importer, instancerDesc, prototypes, placers)
        except Exception as e:
            importer._recordError(instancerDesc['Name'], 'enmesh', e)


def linkInstancedSources(importer):
    """ Link the enmeshes _importInstancedEnmesh() made to the point clouds they tile over, once the
        instancer phase has made them. """
    for obj, instancerNodeName in importer.pendingEnmeshSources:
        try:
            _linkSource(importer, obj, importer.objectByNodePlugin.get(instancerNodeName))
        except Exception as e:
            importer._recordError(instancerNodeName, 'enmesh', e)


def _importEnmesh(importer, nodeDesc: dict, enmeshDesc: dict):
    """ Import the Node of a GeomEnmesh as a V-Ray Enmesh object. """
    nodeAttrs = nodeDesc['Attributes']
    attrs = enmeshDesc['Attributes']

    sourceGeomName = _refName(attrs.get('source_mesh'))
    sourceNode = _sourceNode(importer, nodeDesc, sourceGeomName) if sourceGeomName else None

    sourceObj = None
    nodeIsSource = False
    if sourceNode is not None:
        sourceObj = importer.objectByNodePlugin.get(sourceNode['Name'])
    elif sourceGeomName and (sourceDesc := NodesImport.getPluginByName(importer.vrsceneDict, sourceGeomName)) \
            and (sourceDesc['ID'] != 'GeomEnmesh'):
        sourceObj = _importSourceFromNode(importer, nodeDesc, attrs['source_mesh'])
        nodeIsSource = sourceObj is not None

    if nodeIsSource:
        # The source took the Node's material.
        obj = _createEnmesh(importer, nodeDesc, enmeshDesc, f"{sourceObj.name} Enmesh",
                            sourceMtl=_refName(nodeAttrs.get('material')))
    else:
        obj = _createEnmesh(importer, nodeDesc, enmeshDesc, _sceneName(nodeAttrs, nodeDesc['Name']),
                            sourceMtl=_refName(sourceNode['Attributes'].get('material')) if sourceNode else None)

    if sourceGeomName:
        _linkSource(importer, obj, sourceObj)


def _importInstancedEnmesh(importer, instancerDesc: dict, prototypes: list, placers: dict):
    """ Import the (Node, GeomEnmesh) pairs the GeomInstancer 'instancerDesc' of an enmesh places as one
        enmesh object, tiling over the instances of the GeomInstancer placing their source meshes.
        'placers' maps a Node name to the GeomInstancers placing it. """
    found = next(((nodeDesc, enmeshDesc, source) for nodeDesc, enmeshDesc in prototypes
                  if (source := _instancedSource(importer, instancerDesc, nodeDesc, enmeshDesc, placers))), None)
    if found is None:
        # Not over the instances of an instancer, which an enmesh object cannot express.
        importer.stats.skipped['GeomEnmesh (instanced source)'] += len(prototypes)
        return
    nodeDesc, enmeshDesc, (sourceNode, sourceInstancerNode) = found

    # The GeomInstancer's Node shows the tiles. The Nodes it places are hidden.
    instancerNodes = importer._nodesByGeometry().get(instancerDesc['Name'], [])[:1]

    obj = _createEnmesh(importer, nodeDesc, enmeshDesc, _sceneName(nodeDesc['Attributes'], nodeDesc['Name']),
                        sourceMtl=_refName(sourceNode['Attributes'].get('material')),
                        visibilityDesc=instancerNodes[0] if instancerNodes else None)
    importer.pendingEnmeshSources.append((obj, sourceInstancerNode['Name']))

    for desc in [n for n, _ in prototypes] + instancerNodes:
        importer.objectByNodePlugin[desc['Name']] = obj


def _instancedSource(importer, enmeshInstancer: dict, prototypeDesc: dict, enmeshDesc: dict,
                     placers: dict) -> tuple[dict, dict] | None:
    """ The Node an instancer places to render the source mesh of 'enmeshDesc', and the Node of that
        GeomInstancer. Of several placing it, e.g. two instances of one collection, the one placing it
        where 'enmeshInstancer' places 'prototypeDesc', the Node of 'enmeshDesc'. """
    nodesByGeometry = importer._nodesByGeometry()
    sourceGeomName = _refName(enmeshDesc['Attributes'].get('source_mesh'))

    candidates = []   # (source Node, Node of the GeomInstancer placing it, that GeomInstancer)
    for node in nodesByGeometry.get(importer.geomAliases.get(sourceGeomName, sourceGeomName), []):
        for placer in placers.get(node['Name'], []):
            if (placer['Name'] not in importer.enmeshInstancers) \
                    and (instancerNodes := nodesByGeometry.get(placer['Name'])):
                candidates.append((node, instancerNodes[0], placer))

    if len(candidates) > 1:
        # Blender writes the same world matrix for an instance and for the enmesh tiles over it.
        tiled = _instancePositions(importer, enmeshInstancer, prototypeDesc['Name'])[:1]
        for node, instancerNode, placer in candidates:
            placed = _instancePositions(importer, placer, node['Name'])
            if len(tiled) and np.isclose(placed, tiled, rtol=1e-4, atol=1e-4).all(axis=1).any():
                return node, instancerNode
        debug.printWarning(f"Enmesh '{prototypeDesc['Name']}': cannot tell which of the instancers placing its "
                           f"source it tiles over, taking '{candidates[0][2]['Name']}'")

    return candidates[0][:2] if candidates else None


def _instancePositions(importer, instancerDesc: dict, nodeName: str) -> np.ndarray:
    """ The positions at which a GeomInstancer places the Node 'nodeName', as an (N, 3) array. """
    parsed = instancer_import.parseInstancer(instancerDesc, importer)
    if (parsed is None) or ((nodeName,) not in parsed.prototypes):
        return np.empty((0, 3))
    return parsed.translation[(parsed.protoIndex == parsed.prototypes.index((nodeName,))) & parsed.mask]


def _createEnmesh(importer, nodeDesc: dict, enmeshDesc: dict, name: str, sourceMtl: str | None,
                  visibilityDesc: dict = None) -> bpy.types.Object:
    """ Make the enmesh object of a GeomEnmesh and its Node, all but the link to the source. 'sourceMtl' is
        the source's material: the enmesh gets the Node's only if it differs, otherwise it is shaded like its
        source. 'visibilityDesc' is the Node the enmesh takes its visibility from, if not its own. """
    nodeAttrs = nodeDesc['Attributes']
    attrs = enmeshDesc['Attributes']
    sourceGeomName = _refName(attrs.get('source_mesh'))

    obj = createEnmeshObject(importer.context, name)
    importer.ledger.track(obj.data)
    importer._adoptObject(obj)
    propGroup = obj.data.vray.GeomEnmesh

    NodesImport.pluginAttrsToPropGroup(
        {'ID': 'GeomEnmesh', 'Attributes': {k: v for k, v in attrs.items() if k not in _SKIPPED_ATTRS}},
        propGroup, 'GeomEnmesh', scaleDistance=True, restoreVRayDefaults=True, stats=importer.stats,
        animTargets=importer.animTargets, source=enmeshDesc)
    setRotationStepsFromVRay(propGroup, attrs.get('random_rotation', 0.0))

    # Automatic follows the up axis of the scene, which becomes Blender's Z. Keep the source scene's.
    if int(attrs.get('flip_axis', 1)) == 0:
        propGroup.flip_axis = '0'
    else:
        propGroup.flip_axis = '3' if import_common.isFlipAxisYUp(importer.vrsceneDict, attrs) else '2'

    propGroup.map_channel_name = _uvMapName(importer, attrs, sourceGeomName)
    # The add-on picks the UV map by name, and with -1 an empty name is the first one. See setUVSetAttrs().
    propGroup.map_channel = -1

    gizmo = mathutils.Matrix.Translation(mathutils.Vector(attrs.get('gizmo_center', (0.0, 0.0, 0.0))[:3])
                                         * importer.vertexScale) @ getEnmeshGizmoBasis(attrs)
    obj.matrix_world = gizmo if importer.coordAdjust is None else importer.coordAdjust @ gizmo

    if {'gizmo_center', 'gizmo_rotate', 'gizmo_scale'} & set(enmeshDesc.get('AnimatedKeys') or {}):
        importer.stats.skipped['GeomEnmesh gizmo animation'] += 1
    if (importer.coordAdjust is not None) and (importer.coordAdjust.determinant() < 0):
        debug.printWarning(f"Enmesh '{obj.name}': the tiles of a left-handed scene may come out mirrored")

    refs = attrs.get('ref_nodes') or []
    for ref in (refs if isinstance(refs, (list, tuple)) else [refs]):
        if (refObj := importer.objectByNodePlugin.get(_refName(ref))) is None:
            importer.stats.skipped['GeomEnmesh reference (not imported)'] += 1
        elif not filterEnmeshRefObject(refObj):
            importer.stats.skipped['GeomEnmesh reference (unsupported type)'] += 1
        else:
            # Not addListItem(), which schedules a timer to clear the selector fields
            item = propGroup.ref_objects.selectedItems.add()
            item.objectPtr = refObj
            item.name = refObj.name
            item.objectType = 'OBJECT'

    generateEnmeshPreviewMesh(obj)
    importer.stats.extras += 1

    if (mtlRef := _refName(nodeAttrs.get('material'))) and (mtlRef != sourceMtl):
        importer.pendingAssignments.append((obj, obj.data, mtlRef))

    importer._importNodeAttributes(obj, nodeDesc, visibilityDesc)

    # The Node renders the tiles, so a reference to it is to the enmesh, also when the source was built
    # from it. That source carries the Node's transform and keeps its place in the hierarchy.
    importer.objectByNodePlugin[nodeDesc['Name']] = obj
    if pathKey := _scenePathKey(nodeAttrs):
        importer.objectsByPath.setdefault(pathKey, obj)

    return obj


def _linkSource(importer, obj: bpy.types.Object, sourceObj: bpy.types.Object | None):
    if sourceObj is None:
        importer.stats.skipped['GeomEnmesh source (not imported)'] += 1
    elif filterEnmeshSourceObject(sourceObj):
        obj.data.vray.GeomEnmesh.source_object.boundPropObj = sourceObj
    else:
        importer.stats.skipped['GeomEnmesh source (unsupported type)'] += 1


def _importSourceFromNode(importer, nodeDesc: dict, sourceGeomRef) -> bpy.types.Object | None:
    """ Build the source object of an enmesh from the enmesh's own Node. 3ds Max writes no Node for the
        source: the enmesh modifier replaces the geometry of the source's Node, which then renders the
        tiles alone. So the source is not rendered, and the enmesh takes the Node's visibility.
    """
    attrs = {**nodeDesc['Attributes'], 'geometry': sourceGeomRef}
    # Animated visibility would render the source again.
    animatedKeys = {k: v for k, v in (nodeDesc.get('AnimatedKeys') or {}).items() if k != 'visible'}

    sourceObj = importer._importNodeObject({**nodeDesc, 'Attributes': attrs, 'AnimatedKeys': animatedKeys})
    if sourceObj is not None:
        sourceObj.hide_render = True
    return sourceObj


def _sourceNode(importer, enmeshNodeDesc: dict, sourceGeomName: str) -> dict | None:
    """ The Node of the source object of an enmesh, the one rendering its 'source_mesh'. Of several, e.g.
        linked duplicates, the one with the enmesh Node's transform, which is the source's. None if no Node
        renders it. """
    owners = importer._nodesByGeometry().get(importer.geomAliases.get(sourceGeomName, sourceGeomName), [])

    if len(owners) > 1:
        enmeshWorld = importer.worldMatrix(enmeshNodeDesc['Attributes'].get('transform'))
        for desc in owners:
            if _matricesClose(importer.worldMatrix(desc['Attributes'].get('transform')), enmeshWorld):
                return desc

    return owners[0] if owners else None


def _uvMapName(importer, attrs: dict, sourceGeomName: str | None) -> str:
    """ The UV map of the source object an imported enmesh lays the tiles out in, by its
        'map_channel_name', which wins, or its 'map_channel'. The importer names the UV maps of a
        mesh after their channels. """
    if channelName := attrs.get('map_channel_name'):
        meshName = importer.geomAliases.get(sourceGeomName, sourceGeomName)
        meshDesc = NodesImport.getPluginByName(importer.vrsceneDict, meshName) if meshName else None
        if (meshDesc is None) or (meshDesc['ID'] != 'GeomStaticMesh'):
            # A proxy's file keeps the names of its channels.
            return channelName

        meshAttrs = meshDesc['Attributes']
        for name, channel in zip(meshAttrs.get('map_channels_names') or [], meshAttrs.get('map_channels') or []):
            if name == channelName:
                return f"vray_channel_id_{int(channel[0])}"

        # V-Ray falls back to the first channel as well.
        return ""

    channel = int(attrs.get('map_channel', 1))
    return f"vray_channel_id_{channel}" if channel >= 0 else ""


def _instancerSources(instancerDesc: dict) -> set[str]:
    """ The names of the Nodes a GeomInstancer places. """
    # 'sources' is a list of Nodes, or a list of Nodes and a list of indices into it.
    return {_refName(source) for source in _iterNested(instancerDesc['Attributes'].get('sources'))
            if isinstance(source, str)}


def _iterNested(value):
    """ The leaves of a value of nested lists, depth first. """
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _iterNested(item)
    elif value is not None:
        yield value


def _matricesClose(a: mathutils.Matrix, b: mathutils.Matrix, tolerance=1e-4) -> bool:
    return all(math.isclose(x, y, rel_tol=tolerance, abs_tol=tolerance) for rowA, rowB in zip(a, b)
               for x, y in zip(rowA, rowB))
