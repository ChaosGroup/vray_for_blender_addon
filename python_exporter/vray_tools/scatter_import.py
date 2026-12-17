# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Import Chaos Scatter (GeomScatter) as an editable scatter of the chaos_scatter addon.

    Every DCC writes the same chain: Node -> GeomInstancer(instances_generator) -> GeomScatter.
    The GeomScatter is rebuilt as a scatter carrier object whose settings hold the plugin's
    parameters, and whose targets and models point at the objects the import created for the
    source's own Nodes.

    The work is split in two, because a model can be a group of objects:
      - createCarrier runs with the other instancers, so the hierarchy phase can parent the
        carrier like any other object. It also fills in the scalar parameters.
      - fillCarrier runs after the hierarchy phase, when the groups exist as Empties, and fills
        in everything that points at other objects or data: targets, models, splines, areas,
        texture maps, falloff curves, cluster layers and hand-placed instances.

    Units. GeomScatter never reads meters_scale: its lengths are in the same units as the source's
    vertices. Blender writes the scatter settings in Blender units, so every length lands as
    source value * vertexScale, the factor the mesh vertices get.

    Axes. The scatter core works in a Z-up frame of its own. For a Y-up source it maps the scene
    into that frame and some parameters are read in source axes, others in its own frame. Blender
    always exports flip_axis = 2 (Z up), so everything is converted into Blender's world here.
"""

import types
from dataclasses import dataclass

import bpy
import mathutils
import numpy as np

from vray_blender import debug
from vray_blender.lib import attribute_utils
from vray_blender.plugins import findPluginModule
from vray_blender.vray_tools import import_common
from vray_blender.vray_tools.import_common import refName as _refName, sceneName as _sceneName


# The core's own Z-up frame for a Y-up scene: (x, y, z) -> (x, -z, y) (scatter.cpp readUnits).
_Y_UP_TO_CORE = mathutils.Matrix(((1.0, 0.0, 0.0), (0.0, 0.0, -1.0), (0.0, 1.0, 0.0)))

# Lengths the descriptor does not tag as distances. They arrive in source units.
_UNTAGGED_LENGTHS = ('clusters_gen_size', 'clusters_gen_offset_x', 'clusters_gen_offset_y')

# Vector parameters converted from the parameter frame into Blender world. Translations move as
# points, rotations as pseudovectors, scales only have their components swapped.
_TRANSLATION_VECTORS = ('transforms_translation_from', 'transforms_translation_to')
_ROTATION_VECTORS = ('transforms_rotation_from', 'transforms_rotation_to')
_SCALE_VECTORS = ('transforms_scale_from', 'transforms_scale_to')
_AXIS_FLAG_GROUPS = tuple(f'transforms_{kind}_{use}'
                          for kind in ('translation', 'rotation', 'scale')
                          for use in ('step', 'map'))

# Axis enums the core always reads in source axes, swapping Y and Z for a Y-up scene.
# surface_map_planar_axis is NOT one of them (measured on V-Ray for Maya scenes).
_SOURCE_AXIS_ENUMS = ('look_at_models_orientation_axis',)

# GeomScatter texture parameter -> (settings subgroup, Image field).
_IMAGE_MAPS = {
    'surface_random_density_map':  ('surface', 'surface_random_density_map'),
    'transforms_translation_map':  ('transforms', 'transforms_translation_map'),
    'transforms_rotation_map':     ('transforms', 'transforms_rotation_map'),
    'transforms_scale_map':        ('transforms', 'transforms_scale_map'),
    'cluster_instances_color_map': ('clusters', 'cluster_instances_color_map'),
}

# Falloff curve parameter -> (curve widget slot, interpolation parameter).
_FALLOFF_CURVES = {
    'surface_altitude_limit_falloff_curve': ('altitude', 'surface_altitude_limit_falloff_curve_interp'),
    'look_at_falloff_curve':                ('lookat', 'look_at_falloff_curve_interp'),
}

# instance_override_info_packs flags.
_OVERRIDE_PLACED = 1
_OVERRIDE_EDITED = 4
_OVERRIDE_HIDDEN = 8

# Wrappers between a scatter texture parameter and its TexBitmap, beyond the importer's
# _PASSTHROUGH_WRAPPERS. 3ds Max wraps a float map in a TexAColorOp.
_MAP_WRAPPERS = {
    'TexAColorOp': 'color_a',
}


@dataclass
class PendingScatter:
    """ A carrier created by createCarrier, waiting for fillCarrier. """
    obj: bpy.types.Object
    nodeDesc: dict
    scatterDesc: dict
    frame: 'ScatterFrame'
    params: dict    # every parameter in Blender units and axes, see _scalarParams


class ScatterFrame:
    """ How the source's scatter frame maps onto Blender's world.

        coordAdjust maps source axes onto Blender's (the importer's coordAdjust). paramFrame maps
        the frame the transforms_* vectors are written in onto Blender's: the source axes when the
        core rebases them, its own Z-up frame when it does not.
    """

    def __init__(self, importer, scatterAttrs: dict):
        coordAdjust = importer.coordAdjust.to_3x3() if importer.coordAdjust is not None \
            else mathutils.Matrix.Identity(3)

        # The core's own rule, scatter.cpp readUnits.
        self.yAxisUp = import_common.isFlipAxisYUp(importer.vrsceneDict, scatterAttrs)
        coreFrame = _Y_UP_TO_CORE if self.yAxisUp else mathutils.Matrix.Identity(3)

        rebased = not _boolAttr(scatterAttrs, 'compatibility_skip_transformations_rebase')
        if self.yAxisUp and rebased:
            self.paramFrame = coordAdjust
        else:
            self.paramFrame = coordAdjust @ coreFrame.inverted()
        # A scale vector is a diagonal, which keeps its signs when the core rebases it (a negative
        # one is a mirror) and only has its components moved by the core-to-Blender map.
        self.scaleRebase = coreFrame if (self.yAxisUp and rebased) else mathutils.Matrix.Identity(3)
        self.coreToBlender = coordAdjust @ coreFrame.inverted()

        self.coordAdjust = importer.coordAdjust
        self.isIdentity = importer.coordAdjust is None and not self.yAxisUp

    def point(self, v):
        return tuple(self.paramFrame @ mathutils.Vector(v))

    def pseudoVector(self, v):
        return tuple((self.paramFrame @ mathutils.Vector(v)) * self.paramFrame.determinant())

    def scale(self, v):
        core = self.scaleRebase @ mathutils.Vector(v)
        return _permute(self.coreToBlender, core)

    def permute(self, v):
        """ Components moved to the Blender axis they land on, signs dropped. """
        return _permute(self.paramFrame, v)


def _permute(m, v):
    return tuple(sum(abs(m[row][col]) * v[col] for col in range(3)) for row in range(3))


# --------------------------------------------------------------------------
# Public entry points
# --------------------------------------------------------------------------

def isAvailable() -> bool:
    """ Whether the chaos_scatter addon is registered, which is what makes a carrier possible. """
    return 'chaos_scatter' in bpy.types.Object.bl_rna.properties


def scatterOf(importer, instancerDesc: dict) -> dict | None:
    """ The GeomScatter a GeomInstancer gets its instances from, or None. """
    generatorName = _refName(instancerDesc['Attributes'].get('instances_generator'))
    if not generatorName:
        return None
    generatorDesc = import_common.getPluginByName(importer.vrsceneDict, generatorName)
    if generatorDesc is None or generatorDesc['ID'] != 'GeomScatter':
        return None
    return generatorDesc


def createCarrier(importer, nodeDesc: dict | None, scatterDesc: dict) -> PendingScatter:
    """ Create the scatter carrier object and fill in its scalar parameters. """
    from chaos_scatter import lifecycle, preset

    attrs = scatterDesc['Attributes']
    hostAttrs = nodeDesc['Attributes'] if nodeDesc is not None else {}
    frame = ScatterFrame(importer, attrs)

    # A new scatter takes the selected objects as its targets. The targets come from the file.
    with bpy.context.temp_override(selected_objects=[]):
        obj = lifecycle.createScatterObject(bpy.context)
    importer.ledger.track(obj.data)
    importer._adoptObject(obj)
    importer.scatterCreated = True

    name = _sceneName(hostAttrs, nodeDesc['Name']) if nodeDesc is not None else scatterDesc['Name']
    obj.name = name
    obj.data.name = name

    # The core places the instances in Blender's world, and the host Node moves the whole result.
    # For a converted frame that move happens in Blender's axes, so it is conjugated by coordAdjust.
    matrix = importer.worldMatrix(hostAttrs.get('transform'))
    if frame.coordAdjust is not None:
        matrix = matrix @ frame.coordAdjust.inverted()
    obj.matrix_world = matrix

    cs = obj.chaos_scatter
    params, notes = _scalarParams(importer, scatterDesc, frame)
    # The falloff curves are rebuilt by fillCarrier, not left to the preset's note about them.
    _, applyNotes = preset.applyPresetParams(
        cs, {k: v for k, v in params.items() if k not in _FALLOFF_CURVES}, presetCompat=False)
    notes.extend(applyNotes)
    for compatName, value in _compatValues(attrs).items():
        setattr(cs.compat, compatName, value)
    cs.compat.use_override = True

    for note in notes:
        debug.printWarning(f"Chaos Scatter '{name}': {note}")

    return PendingScatter(obj, nodeDesc, scatterDesc, frame, params)


def fillCarrier(importer, pending: PendingScatter):
    """ Fill in the parts of a created carrier that point at other objects or data. """
    from chaos_scatter import recompute

    obj = pending.obj
    cs = obj.chaos_scatter
    attrs = pending.scatterDesc['Attributes']
    frame = pending.frame
    notes = []

    if cs.scatter_type == '0':
        targetItems = _fillSplineTargets(importer, obj, attrs, notes)
    else:
        targetItems = _fillTargets(importer, obj, attrs, notes)
    modelItems = _fillModels(importer, cs, attrs, notes)
    if frame.coordAdjust is not None:
        _alignModelFrames(importer, cs, frame, notes)
    _fillLookAt(importer, cs, attrs, notes)
    _fillImageMaps(importer, cs, attrs, notes)
    # Only the per-area lists the file wrote: the defaults overlay gives a list declared as a
    # scalar (area_modifiers_axis) a single value, which is not one per area.
    _fillAreaModifiers(importer, obj, {k: v for k, v in pending.params.items() if k in attrs},
                       frame, notes)
    _fillFalloffCurves(obj, attrs)
    _fillClippingCamera(importer, cs, attrs, notes)
    _fillModelColors(importer, cs, attrs)
    _fillClusterLayers(importer, cs, attrs, targetItems, modelItems, notes)
    _fillPlacedInstances(importer, cs, attrs, targetItems, notes)

    for note in notes:
        debug.printWarning(f"Chaos Scatter '{obj.name}': {note}")

    recompute.markDirty(obj)


def cleanupAfterRollback():
    """ Remove the collections, curve nodes and shared data left by carriers a rollback deleted. """
    from chaos_scatter import lifecycle
    lifecycle.cleanupOrphans()
    lifecycle.removeUnusedSharedData()


# --------------------------------------------------------------------------
# Scalar parameters
# --------------------------------------------------------------------------

def _scalarParams(importer, scatterDesc: dict, frame: ScatterFrame) -> tuple[dict, list[str]]:
    """ Every GeomScatter parameter as the settings take it: in Blender units and Blender axes.

        A parameter missing from the file takes the plugin's default, not the settings' own: the
        source scatter was placed with the plugin default, and a few of the settings' defaults
        differ (the preserve flags, for one).
    """
    pluginModule = findPluginModule('GeomScatter')
    attrs = scatterDesc['Attributes']
    params = {}
    notes = []

    for attrDesc in pluginModule.Parameters:
        name = attrDesc['attr']
        fromFile = name in attrs
        if not fromFile and attrDesc['type'].endswith('_LIST'):
            continue    # A list's descriptor default is one element, not an empty list.
        value = attrs[name] if fromFile else attrDesc.get('default')
        if value is None:
            continue
        value = _unwrapSingleItemList(value, attrDesc)

        if import_common.isScaledDistanceAttr(attrDesc) and not attrDesc['ui'].get('units'):
            # normalizeUnits already converted the file's value to centimeters. A default is
            # still in source units.
            if fromFile:
                value = attribute_utils.scaleToSceneLengthUnit(value, 'centimeters')
            else:
                value = attribute_utils.scaleNumeric(value, importer.vertexScale)
        elif name in _UNTAGGED_LENGTHS:
            value = attribute_utils.scaleNumeric(value, importer.vertexScale)

        params[name] = value

    if not frame.isIdentity:
        _convertAxes(params, frame)

    if attrs.get('targets_tangent_mode', 1) != 1:
        notes.append("tangent mode other than 'UV aligned' is not supported; UV aligned is used")
    if scatterDesc.get('AnimatedKeys'):
        names = ", ".join(sorted(scatterDesc['AnimatedKeys']))
        notes.append(f"animated parameters ({names}) are imported at their current value")

    return params, notes


def _unwrapSingleItemList(value, attrDesc: dict):
    """ 3ds Max writes some vectors and floats as one-item lists, to keep their precision. """
    if attrDesc['type'] in ('VECTOR', 'FLOAT', 'INT', 'BOOL', 'ENUM') \
            and isinstance(value, list) and len(value) == 1:
        return value[0]
    return value


def _convertAxes(params: dict, frame: ScatterFrame):
    for name in _TRANSLATION_VECTORS:
        if name in params:
            params[name] = frame.point(params[name])
    for name in _ROTATION_VECTORS:
        if name in params:
            params[name] = frame.pseudoVector(params[name])
    for name in _SCALE_VECTORS:
        if name in params:
            params[name] = frame.scale(params[name])
    for group in _AXIS_FLAG_GROUPS:
        names = [f'{group}_{axis}' for axis in 'xyz']
        if all(n in params for n in names):
            flags = frame.permute([float(bool(params[n])) for n in names])
            for n, flag in zip(names, flags):
                params[n] = flag > 0.5

    if frame.yAxisUp:
        for name in _SOURCE_AXIS_ENUMS:
            if name in params:
                params[name] = _swapYZ(int(params[name]))


def _swapYZ(axis: int) -> int:
    return {1: 2, 2: 1}.get(axis, axis)


def _compatValues(attrs: dict) -> dict:
    """ Every compatibility_* value the source scatter was placed with: the file's, else the
        plugin default. A file from V-Ray 6 writes none of them. """
    from chaos_scatter import params

    pluginModule = findPluginModule('GeomScatter')
    values = {}
    for name in params.COMPAT_FLAGS:
        value = attrs.get(name, attribute_utils.getAttrDesc(pluginModule, name).get('default'))
        values[name] = int(value) if name == 'compatibility_light_bounding_box_mode' else bool(value)
    return values


def _boolAttr(attrs: dict, name: str) -> bool:
    if name in attrs:
        return bool(attrs[name])
    attrDesc = attribute_utils.getAttrDesc(findPluginModule('GeomScatter'), name)
    return bool(attrDesc.get('default'))


# --------------------------------------------------------------------------
# Targets
# --------------------------------------------------------------------------

def _fillTargets(importer, obj, attrs: dict, notes: list) -> dict:
    """ Returns {index in the source targets list: index in cs.targets}, for the painted strokes
        and placed instances, which address the targets by their source index. """
    from chaos_scatter import resolve

    cs = obj.chaos_scatter
    refs = attrs.get('targets') or []
    factors = list(attrs.get('target_factors') or [])
    factors += [1.0] * (len(refs) - len(factors))
    itemBySource = {}

    for sourceIndex, (ref, factor) in enumerate(zip(refs, factors)):
        targetName = _refName(ref)
        targetDesc = import_common.getPluginByName(importer.vrsceneDict, targetName)
        if targetDesc is not None and targetDesc['ID'] == 'GeomScatterSpline':
            targetObj = _splineTargetObject(importer, obj, targetDesc)
        else:
            targetObj = _resolveObject(importer, targetName)

        if targetObj is None:
            notes.append(f"target '{targetName}' was not imported; it is left out")
            importer.stats.skipped['GeomScatter target (not imported)'] += 1
            continue
        if targetObj.type not in resolve.TARGET_TYPES:
            notes.append(f"target '{targetName}' is a {targetObj.type} object, which Chaos Scatter "
                         "cannot scatter on; it is left out")
            importer.stats.skipped['GeomScatter target (unsupported type)'] += 1
            continue

        itemBySource[sourceIndex] = len(cs.targets)
        item = cs.targets.add()
        item.object = targetObj
        item.factor = float(factor)

    return itemBySource


def _splineTargetObject(importer, carrier, splineDesc: dict):
    """ A curve object for a GeomScatterSpline (V-Ray for Maya's curve target). Its vertices are
        in world space, and a closed spline is filled into a surface. """
    splineAttrs = splineDesc['Attributes']
    coords = _worldPoints(importer, splineAttrs.get('vertices'))
    if len(coords) < 2:
        return None

    # triangulate: 0 never, 1 always, 2 (the default) when the spline is closed. The core calls a
    # spline closed when a vertex repeats the first one.
    triangulate = int(splineAttrs.get('triangulate', 2))
    isClosed = coords[-1] == coords[0]
    closed = triangulate == 1 or (triangulate == 2 and isClosed)
    if isClosed:
        coords = coords[:-1]
    return _newCurveObject(importer, f"{carrier.name} spline", [(coords, closed)])


def _fillSplineTargets(importer, obj, attrs: dict, notes: list) -> dict:
    """ 1D mode: 3ds Max writes the splines into the scatter itself, in object space with one
        transform per spline. They become one curve object in world space. """
    from vray_blender.vray_tools.instancer_import import _transformsToArray

    verts = _points(attrs.get('spline_vertices'))
    counts = [int(c) for c in (attrs.get('spline_vertex_counts') or [])]
    tms = _transformsToArray(attrs.get('spline_transforms'))

    polylines = []
    start = 0
    for i, count in enumerate(counts):
        local = verts[start:start + count]
        start += count
        if tms is not None and i < len(tms):
            tm = importer.worldMatrix(_matrixValue(tms[i]))
        else:
            tm = importer.worldMatrix(None)
        coords = [tuple(tm @ (mathutils.Vector(v) * importer.vertexScale)) for v in local]
        if len(coords) < 2:
            continue
        # A closed spline repeats its first vertex at the end.
        closed = len(coords) > 2 and _samePoint(coords[0], coords[-1])
        if closed:
            coords = coords[:-1]
        polylines.append((coords, closed))

    if not polylines:
        # Maya and C4D also write the 1D splines as targets.
        return _fillTargets(importer, obj, attrs, notes)

    curveObj = _newCurveObject(importer, f"{obj.name} splines", polylines)
    item = obj.chaos_scatter.targets.add()
    item.object = curveObj
    return {}


def _newCurveObject(importer, name: str, polylines: list):
    curve = bpy.data.curves.new(name, 'CURVE')
    curve.dimensions = '3D'
    for coords, closed in polylines:
        spline = curve.splines.new('POLY')
        spline.points.add(len(coords) - 1)
        spline.points.foreach_set('co', [c for co in coords for c in (*co, 1.0)])
        spline.use_cyclic_u = closed
    importer.ledger.track(curve)
    return importer._newObject(name, curve)


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------

def _fillModels(importer, cs, attrs: dict, notes: list) -> list:
    """ One model item per hierarchy root. The scatter takes a root's children from the Blender
        hierarchy itself, the same way 3ds Max lists them.

        Returns the cs.models index of each source model (a child gets its root's), or None.
    """
    refs = attrs.get('models') or []
    parents = list(attrs.get('model_parents') or [])
    frequencies = list(attrs.get('model_frequencies') or [])
    groupIds = list(attrs.get('model_cluster_group_ids') or [])
    itemOfModel = [None] * len(refs)

    for i, ref in enumerate(refs):
        if i < len(parents) and int(parents[i]) != -1:
            continue

        modelName = _refName(ref)
        # A mesh light is scattered through its emitter mesh, which Blender exports as the
        # LightMesh plugin again.
        modelObj = importer.meshLightEmitters.get(modelName) or _resolveObject(importer, modelName)
        if modelObj is None:
            modelObj = _groupRootObject(importer, modelName, refs, parents, i)
        if modelObj is None:
            notes.append(f"model '{modelName}' was not imported; it is left out")
            importer.stats.skipped['GeomScatter model (not imported)'] += 1
            continue

        itemOfModel[i] = len(cs.models)
        item = cs.models.add()
        item.object = modelObj
        if i < len(frequencies):
            item.frequency = float(frequencies[i])
        if i < len(groupIds):
            item.cluster_group_id = int(groupIds[i])

    for i in range(len(refs)):
        if i < len(parents) and 0 <= int(parents[i]) < len(refs):
            itemOfModel[i] = itemOfModel[int(parents[i])]

    return itemOfModel


def _groupRootObject(importer, nodeName: str, refs: list, parents: list, rootIndex: int):
    """ An Empty for a geometry-less model root that no scene path placed, with the root's child
        models parented under it. V-Ray for SketchUp writes one per model, its transform carrying
        the model's origin. """
    nodeDesc = import_common.getPluginByName(importer.vrsceneDict, nodeName)
    if nodeDesc is None or nodeDesc['ID'] != 'Node' or nodeDesc['Attributes'].get('geometry'):
        return None
    children = [_resolveObject(importer, _refName(ref)) for i, ref in enumerate(refs)
                if i < len(parents) and int(parents[i]) == rootIndex]
    children = [c for c in children if c is not None]
    if not children:
        return None

    root = importer._newObject(_sceneName(nodeDesc['Attributes'], nodeName))
    root.matrix_world = importer.worldMatrix(nodeDesc['Attributes'].get('transform'))
    importer.objectByNodePlugin[nodeName] = root    # another scatter may use the same model
    for child in children:
        if child.parent is None:
            child.parent = root
            child.matrix_parent_inverse = root.matrix_world.inverted_safe()
    return root


def _alignModelFrames(importer, cs, frame: ScatterFrame, notes: list):
    """ Give the models of a Y-up or left-handed source the local axes the core gave them.

        The importer keeps mesh data in source axes and puts coordAdjust on the object, so a Y-up
        model's local Z is not its up axis, and the core aligns local Z to the surface. The core
        itself maps the model meshes into its Z-up frame first. Doing the same here: coordAdjust
        is baked into the mesh and taken back out of the object matrix, so the object looks the
        same, and its local axes become Blender's.
    """
    from chaos_scatter import resolve

    adjust = frame.coordAdjust
    adjustInv = adjust.inverted()
    mirrored = adjust.to_3x3().determinant() < 0.0
    models = {m.object for m in resolve.resolveModels(cs, expandHierarchy=True)}
    if not models:
        return

    models -= importer.scatterAlignedModels     # already aligned for another scatter
    usersInModels = {}
    for obj in models:
        if obj.data is not None:
            usersInModels[obj.data] = usersInModels.get(obj.data, 0) + 1

    bakedData = {}
    for obj in models:
        if obj.type == 'LIGHT':
            notes.append(f"light model '{obj.name}' keeps its source axes; its instances may be "
                         "rotated compared to the source")
            continue

        if (data := obj.data) is not None and hasattr(data, 'transform'):
            if data not in bakedData:
                baked = data
                if data.users > usersInModels[data]:
                    # Shared with objects that stay in source axes.
                    baked = importer.ledger.track(data.copy())
                baked.transform(adjust)
                if mirrored and isinstance(baked, bpy.types.Mesh):
                    baked.flip_normals()
                bakedData[data] = baked
            obj.data = bakedData[data]

        # The same world matrix with coordAdjust taken out of the local axes. A child keeps its
        # world matrix through its parent inverse.
        obj.matrix_basis = obj.matrix_basis @ adjustInv
        for child in obj.children:
            child.matrix_parent_inverse = adjust @ child.matrix_parent_inverse
        if (source := importer.transformSources.get(obj)) is not None:
            source.post = (source.post @ adjustInv) if source.post is not None else adjustInv.copy()
        importer.scatterAlignedModels.add(obj)


# --------------------------------------------------------------------------
# Look-at target and texture maps
# --------------------------------------------------------------------------

def _fillLookAt(importer, cs, attrs: dict, notes: list):
    if not (targetName := _refName(attrs.get('look_at_target'))):
        return

    targetObj = _resolveObject(importer, targetName)
    if targetObj is None:
        targetDesc = import_common.getPluginByName(importer.vrsceneDict, targetName)
        if targetDesc is not None and 'transform' in targetDesc['Attributes']:
            # A helper Node with no geometry of its own.
            targetObj = importer._newObject(targetName)
            targetObj.matrix_world = importer.worldMatrix(targetDesc['Attributes']['transform'])
    if targetObj is None:
        notes.append(f"look-at target '{targetName}' was not imported")
        return
    if isinstance(targetObj.data, bpy.types.Mesh) and len(targetObj.data.vertices):
        targetObj = _lookAtCenter(importer, targetObj)
    cs.look_at.look_at_target = targetObj


def _lookAtCenter(importer, targetObj):
    """ An Empty at the center of a mesh target's bounding box, parented to the target.

        The core aims at the center of a target that has geometry, and at the transform of one
        that has none (measured against V-Ray). Blender exports every look-at target as a plain
        transform, so a mesh target gets this Empty to keep aiming where the source did.
    """
    coords = np.empty(len(targetObj.data.vertices) * 3, dtype=np.float32)
    targetObj.data.vertices.foreach_get('co', coords)
    coords = coords.reshape(-1, 3)
    center = mathutils.Vector(((coords.min(axis=0) + coords.max(axis=0)) / 2.0).tolist())

    empty = importer._newObject(f"{targetObj.name} look-at")
    empty.parent = targetObj
    empty.matrix_parent_inverse.identity()
    empty.matrix_basis = mathutils.Matrix.Translation(center)
    return empty


def _fillImageMaps(importer, cs, attrs: dict, notes: list):
    from vray_blender.nodes.importing.engine import loadImage

    for attrName, (groupName, field) in _IMAGE_MAPS.items():
        if not (texName := _refName(attrs.get(attrName))):
            continue
        if attrName == 'surface_random_density_map' \
                and int(attrs.get('surface_random_density_map_pattern', 0)) != 1:
            continue    # The core reads the map only in Custom Map mode.

        bitmapDesc = _bitmapOf(importer, texName)
        bufferDesc = None
        if bitmapDesc is not None:
            bufferName = _refName(bitmapDesc['Attributes'].get('bitmap'))
            bufferDesc = import_common.getPluginByName(importer.vrsceneDict, bufferName)
        filePath = bufferDesc['Attributes'].get('file') if bufferDesc is not None else None
        if not filePath:
            notes.append(f"'{attrName}' is not a bitmap; Chaos Scatter only takes image maps")
            importer.stats.skipped['GeomScatter map (not a bitmap)'] += 1
            continue

        holder = types.SimpleNamespace(image=None)
        loadImage(filePath, importer.importBaseDir, holder, ledger=importer.ledger)
        if holder.image is None:
            continue
        setattr(getattr(cs, groupName), field, holder.image)

        if bitmapDesc['Attributes'].get('invert'):
            notes.append(f"'{attrName}' is inverted in the source; the inversion is not imported")


def _bitmapOf(importer, texName: str):
    """ The TexBitmap behind a texture reference, seen through the wrappers DCCs put in front. """
    from vray_blender.nodes.importing.engine import _PASSTHROUGH_WRAPPERS

    seen = set()
    while texName and texName not in seen:
        seen.add(texName)
        texDesc = import_common.getPluginByName(importer.vrsceneDict, texName)
        if texDesc is None:
            return None
        if texDesc['ID'] == 'TexBitmap':
            return texDesc
        followAttr = _PASSTHROUGH_WRAPPERS.get(texDesc['ID']) or _MAP_WRAPPERS.get(texDesc['ID'])
        texName = _refName(texDesc['Attributes'].get(followAttr)) if followAttr else None
    return None


# --------------------------------------------------------------------------
# Area modifiers, falloff curves, clipping camera
# --------------------------------------------------------------------------

def _fillAreaModifiers(importer, obj, params: dict, frame: ScatterFrame, notes: list):
    """ Each spline area becomes a curve object. 3ds Max writes the spline vertices in world space,
        with a vertex count of 0 for an area taken from the area_modifiers list. V-Ray for Maya
        writes no vertices, only the list, which holds GeomScatterSpline plugins. """
    counts = [int(c) for c in (params.get('area_modifiers_vertex_counts') or [])]
    listed = iter(_refName(r) for r in (params.get('area_modifiers') or []))
    if counts:
        entries = [count if count > 0 else next(listed, None) for count in counts]
    else:
        entries = list(listed)
    if not entries:
        return

    verts = _worldPoints(importer, params.get('area_modifiers_vertices'))
    n = len(entries)
    operations = _listParam(params, 'area_modifiers_operation', n)
    fallNear = _listParam(params, 'area_modifiers_falloff_near', n)
    fallFar = _listParam(params, 'area_modifiers_falloff_far', n)
    scales = _listParam(params, 'area_modifiers_scale', n)
    densities = _listParam(params, 'area_modifiers_density', n)
    # Without axes the core projects along the up axis, Y for a Y-up scene (getAreaModifierProjAxis).
    axes = _listParam(params, 'area_modifiers_axis', n, 1 if frame.yAxisUp else 2)

    cs = obj.chaos_scatter
    start = 0
    for i, entry in enumerate(entries):
        if isinstance(entry, int):
            coords = verts[start:start + entry]
            start += entry
            # The core fills a closed spline (last vertex repeats the first) as an area.
            closed = len(coords) > 2 and _samePoint(coords[0], coords[-1])
        else:
            coords, closed = _areaSplineFromPlugin(importer, entry)
            if coords is None:
                notes.append("an object include/exclude area cannot be represented, only spline "
                             "areas; it is left out")
                importer.stats.skipped['GeomScatter area (object)'] += 1
                continue
        if len(coords) < 2:
            continue
        if _samePoint(coords[0], coords[-1]):
            # Blender closes a cyclic curve itself, and an open one must not end on its start
            # point or the core would fill it.
            coords = coords[:-1]

        item = cs.area_modifiers.add()
        item.object = _newCurveObject(importer, f"{obj.name} area", [(coords, closed)])
        item.operation = str(int(operations[i]))
        item.falloff_near = float(fallNear[i])
        item.falloff_far = float(fallFar[i])
        item.scale = float(scales[i])
        item.density = float(densities[i])
        axis = int(axes[i])
        item.axis = str(_swapYZ(axis) if frame.yAxisUp else axis)


def _areaSplineFromPlugin(importer, pluginName: str) -> tuple:
    """ (world points, closed) of a GeomScatterSpline area, or (None, False) for anything else. The
        core fills a closed spline only when triangulate allows it (scatter_utils analyzeSingleSpline);
        with triangulate 0 a closed spline is a line falloff. """
    splineDesc = import_common.getPluginByName(importer.vrsceneDict, pluginName)
    if splineDesc is None or splineDesc['ID'] != 'GeomScatterSpline':
        return None, False
    splineAttrs = splineDesc['Attributes']
    coords = _worldPoints(importer, splineAttrs.get('vertices'))
    triangulate = int(splineAttrs.get('triangulate', 2))
    isClosed = len(coords) > 2 and _samePoint(coords[0], coords[-1])
    return coords, triangulate == 1 or (triangulate == 2 and isClosed)


def _fillFalloffCurves(obj, attrs: dict):
    """ The source's falloff curves, exported as they are until their widget is edited. """
    from chaos_scatter import curves

    for attrName, (slot, interpName) in _FALLOFF_CURVES.items():
        points = sorted(p[:2] for p in _points(attrs.get(attrName)))
        if len(points) >= 2:
            curves.setImportedCurve(obj, slot, points, int(attrs.get(interpName, 0)))


def _fillClippingCamera(importer, cs, attrs: dict, notes: list):
    if not (cameraName := _refName(attrs.get('camera_clipping_selected_cam'))):
        return
    cameraObj = _resolveObject(importer, cameraName)
    if cameraObj is None or cameraObj.type != 'CAMERA':
        notes.append(f"clipping camera '{cameraName}' was not imported; the render camera is used")
        return
    cs.camera_clipping.camera_clipping_selected_cam = cameraObj


# --------------------------------------------------------------------------
# Clusters and painted instances
# --------------------------------------------------------------------------

def _fillModelColors(importer, cs, attrs: dict):
    """ In Color Map clustering the core matches the map's colors against the models' colors,
        which Blender takes from each model object's own color. """
    if cs.clusters.clustered_distribution_mode != '1':
        return
    colors = _points(attrs.get('model_instance_colors'))
    for ref, color in zip(attrs.get('models') or [], colors):
        if (modelObj := _resolveObject(importer, _refName(ref))) is not None:
            modelObj.color = (*color, 1.0)


def _fillClusterLayers(importer, cs, attrs: dict, targetItems: dict, modelItems: list, notes: list):
    """ The Paint clustering layers. Layer models are given by model handle, strokes by target
        index, triangle and barycentric point; Blender keeps model indices and object-space
        points. """
    from chaos_scatter import utils

    sizes = [int(s) for s in (attrs.get('clusters_layer_model_subset_sizes') or [])]
    if not sizes or cs.clusters.clustered_distribution_mode != '2':
        return    # Only Paint clustering has layers. 3ds Max writes an empty one in the other modes.

    models = attrs.get('models') or []
    handles = [int(h) for h in (attrs.get('model_handles') or range(len(models)))]
    sourceModelOfHandle = {h: i for i, h in enumerate(handles)}

    layers = cs.clusters.layers
    layers.clear()
    layerModels = [int(h) for h in (attrs.get('clusters_layer_models') or [])]
    start = 0
    for layerIndex, size in enumerate(sizes):
        layer = layers.add()
        layer.name = "Base" if layerIndex == 0 else f"Layer {layerIndex}"
        added = set()
        for handle in layerModels[start:start + size]:
            sourceIndex = sourceModelOfHandle.get(handle)
            item = modelItems[sourceIndex] if sourceIndex is not None else None
            if item is not None and item not in added:
                added.add(item)
                layer.models.add().model_index = item
        start += size

    if not layers[0].models:
        # Often an empty "nothing here" model in 3ds Max, which has no geometry to import.
        notes.append("none of the base cluster layer's models were imported; paint clustering "
                     "stays off until the base layer has a model")

    records = [int(r) for r in (attrs.get('clusters_layer_stroke_records') or [])]
    radiuses = list(attrs.get('clusters_layer_stroke_radiuses') or [])
    uvs = list(attrs.get('clusters_layer_stroke_points') or [])
    faces = [int(f) for f in (attrs.get('clusters_layer_stroke_points_target_face') or [])]

    dropped = 0
    point = 0
    for strokeIndex in range(len(records) // 4):
        count, targetIndex, layerIndex, subLayer = records[4 * strokeIndex:4 * strokeIndex + 4]
        strokeFaces = faces[point:point + count]
        strokeUVs = [(uvs[2 * i], uvs[2 * i + 1]) for i in range(point, point + count)]
        point += count

        item = targetItems.get(targetIndex)
        if item is None or not (1 <= layerIndex < len(layers)) or strokeIndex >= len(radiuses):
            dropped += 1
            continue
        xyz = _surfacePoints(cs.targets[item].object, strokeFaces, strokeUVs)
        if xyz is None:
            dropped += 1
            continue

        stroke = layers[layerIndex].strokes.add()
        stroke.target_index = item
        stroke.erase = bool(subLayer & 1)
        stroke.sub_layer = subLayer >> 1
        stroke.radius = float(radiuses[strokeIndex]) * importer.vertexScale
        stroke.points_blob, stroke.num_points = utils.encodeStrokePoints(xyz)

    if dropped:
        notes.append(f"{dropped} painted cluster strokes are on targets that were not imported; "
                     "they are left out")
    if attrs.get('clusters_layer_stroke_splines'):
        notes.append("cluster strokes drawn with splines are not supported; they are left out")


def _fillPlacedInstances(importer, cs, attrs: dict, targetItems: dict, notes: list):
    """ Hand-placed instances (instance_override PLACED). An instance the source edited or hid
        needs the core's own instance id, which only the native scatter tools have. """
    packs = [int(p) for p in (attrs.get('instance_override_info_packs') or [])]
    if not packs:
        return

    placements = _points(attrs.get('instance_override_placements'))
    triBases = _sourceTriangleBases(importer, attrs)
    paint = cs.instance_paint
    placementIndex = 0
    placed = unsupported = 0

    for i in range(0, len(packs) - 2, 3):
        flags = packs[i + 2]
        if flags & (_OVERRIDE_HIDDEN | _OVERRIDE_EDITED):
            unsupported += 1
            continue
        if not flags & _OVERRIDE_PLACED or placementIndex >= len(placements):
            continue
        u, v, triangle = placements[placementIndex]
        placementIndex += 1

        located = _locateTriangle(triBases, int(triangle))
        item = targetItems.get(located[0]) if located is not None else None
        xyz = _surfacePoints(cs.targets[item].object, [located[1]], [(u, v)]) \
            if item is not None else None
        if xyz is None:
            unsupported += 1
            continue

        instance = paint.instances.add()
        instance.uid = paint.next_uid
        paint.next_uid += 1
        instance.target = cs.targets[item].object
        instance.px, instance.py, instance.pz = xyz
        placed += 1

    if placed:
        paint.instance_paint_enabled = True
        notes.append(f"{placed} hand-placed instances are imported; they all take the first model")
    if unsupported:
        notes.append(f"{unsupported} edited, hidden or unresolved instance overrides are not "
                     "supported; they are left out")


def _sourceTriangleBases(importer, attrs: dict) -> list:
    """ (first global triangle index, triangle count) of each source target. The core counts the
        triangles of all targets in order, so a placement's triangle index is global. """
    bases = []
    running = 0
    for ref in attrs.get('targets') or []:
        count = 0
        nodeDesc = import_common.getPluginByName(importer.vrsceneDict, _refName(ref))
        if nodeDesc is not None and nodeDesc['ID'] == 'Node':
            geomName = _refName(nodeDesc['Attributes'].get('geometry'))
            geomName = importer.geomAliases.get(geomName, geomName)
            geomDesc = import_common.getPluginByName(importer.vrsceneDict, geomName)
            if geomDesc is not None and (faces := geomDesc['Attributes'].get('faces')) is not None:
                count = len(faces) // 3
        bases.append((running, count))
        running += count
    return bases


def _locateTriangle(triBases: list, triangle: int):
    for targetIndex, (base, count) in enumerate(triBases):
        if base <= triangle < base + count:
            return targetIndex, triangle - base
    return None


def _surfacePoints(targetObj, triangles: list, uvs: list):
    """ Object-space points on a mesh target from triangle indices and barycentric (u, v), with the
        core's convention p = v0 * (1 - u - v) + v1 * u + v2 * v. The imported mesh keeps the
        source's triangles in order. Returns a flat [x, y, z, ...] list, or None. """
    mesh = targetObj.data if targetObj is not None else None
    if not isinstance(mesh, bpy.types.Mesh):
        return None
    mesh.calc_loop_triangles()
    tris = mesh.loop_triangles
    verts = mesh.vertices
    xyz = []
    for triangle, (u, v) in zip(triangles, uvs):
        if not 0 <= triangle < len(tris):
            return None
        i0, i1, i2 = tris[triangle].vertices
        p = verts[i0].co * (1.0 - u - v) + verts[i1].co * u + verts[i2].co * v
        xyz.extend(p)
    return xyz


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _listParam(params: dict, name: str, n: int, default=None) -> list:
    """ A per-item list parameter padded to n items with 'default', else the descriptor default. """
    values = params.get(name)
    if values is None:
        values = []
    elif not isinstance(values, (list, tuple)):
        values = [values]   # A one-item list unwrapped by _unwrapSingleItemList.
    values = list(values)
    if default is None:
        default = attribute_utils.getAttrDesc(findPluginModule('GeomScatter'), name).get('default', 0)
    return values + [default] * (n - len(values))


def _resolveObject(importer, pluginName: str):
    """ The object created for a Node or light plugin. A Node with no geometry, such as a 3ds Max
        group head, has the Empty the hierarchy phase made for its scene path. """
    if obj := importer.objectByNodePlugin.get(pluginName):
        return obj
    nodeDesc = import_common.getPluginByName(importer.vrsceneDict, pluginName)
    if nodeDesc is None:
        return None
    if pathKey := import_common.scenePathKey(nodeDesc['Attributes']):
        return importer.hierarchyByPath.get(pathKey)
    return None


def _points(value) -> list:
    """ A vector list as a list of 3-tuples, from a plain list or a numpy array. """
    if value is None:
        return []
    return [tuple(float(c) for c in v[:3]) for v in value]


def _worldPoints(importer, value) -> list:
    """ World-space source points in Blender's world. """
    m = importer.worldMatrix(None)
    return [tuple(m @ (mathutils.Vector(v) * importer.vertexScale)) for v in _points(value)]


def _matrixValue(row12):
    """ A 12-float transform row (3 columns then the offset) as the importer's transform value. """
    r = [float(v) for v in row12]
    return ((tuple(r[0:3]), tuple(r[3:6]), tuple(r[6:9])), tuple(r[9:12]))


def _samePoint(a, b, eps: float = 1e-6) -> bool:
    return all(abs(x - y) <= eps for x, y in zip(a, b))
