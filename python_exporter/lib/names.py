# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations
from typing import TYPE_CHECKING, Callable
if TYPE_CHECKING:
    # Import only valid for the type-check pass
    from vray_blender.lib.defs import NodeContext

import bpy
import re
from threading import Lock

from vray_blender import debug
from vray_blender.nodes.tools import isVrayNode

"""
 VRAY EXPORTED PLUGIN NAMING RULES

 Plugins in VRay must have per-scene unique names. However, there is no 1-to-1 correspondence between
 Blender object names and VRay plugin names. What is more, the symbol set accepted for Blender names
 is larger than the one accepted for VRay plugin names. This is why a naming scheme that guarantees
 unique plugin names is necessary.
 
 For each exported Blender object, we are generating a unique name in a pre-pass to the export procedure.
 The names are generated once per Blender session and stored in volatile properties on the objects themselves.
 The names of the Blender objects are converted to VRay compatible symbol set. The uniqueness is guaranteed 
 by disabling the '@' symbol in the converted names and using it to construct a suffix with a unique number
 per scene. The resulting unique name looks like 'ObjectName@123', where 123 is the unique number.
 
 Plugin names are constructed out of one or more such unique object names according to the rules below. 

 1.    NODE TREE NAMES

 Entity                | Naming template                           | Example plugin name
 -------------------------------------------------------------------------
 root object           | objectType_objName                        | mtl_MyMaterial@12, mesh_Cube@13
 blender node          | ntreeObject|blenderNodeName::output_socket| mtl_MyMaterial@12|VRayMtl@35::color
 virtual node          | ntreeObject|virtualNodeName_#             | mtl_MyMaterial@12|TexCombineColor_001

  Deeper levels follow recursively the same rules, each level being separated by a '|' 
   
 NOTES:
  - Root object corresponds to the data object the node tree is attached to. Currently, each node tree can 
        have only one output node, so the name of the root object is used for the output node of the tree.  
  - Blender nodes are the nodes present in the node tree. 
  - Virtual nodes are vray plugins that the exporter creates behind the scenes. 
     The uniqueness of their names in the node tree is guaranteed by the counter suffix.
      These can be:
        - converters (like TexCombineColor) 
        - multuple plugins that correspond to the same node (TexBitmap + BitmapBuffer). In this case, the output' plugin of the group - that is, the one that holds the output socket connected to the previous node in he tree, is designated as main and gets the blenderNode name. All the other plugins are considered virtual odes and use the virtual node naming. 


 2.   OBJECT NAMES
 
 The examples below are based on the following scene: 
   Object 'Cube'
       |-- mesh 'CubeMesh'
   Object 'Circle'
   Instancer object for 'Cube' -> Circle ( e.g. cubes positioned at the vertices of a circle )
 Object type       | Naming template              | Example plugin name
 -------------------------------------------------------------------------
 Object            | objectName                 | Cube@15, Circle@17  
 Data object       | dataObjectName             | mesh_CubeMesh@21
 Modified object   | dataObjectName|Modifier    | mesh_CubeMesh@21|ParticleSystem   ( for modifiers hat add geometry, like particle systems)   
 VRay node         | node@objectName            | node@Cube@15
 Instanced         | instancer@instancerName    | instancer@Circle@17|node@Cube@15

 Deeper levels follow recursively the same rules, each level being separated by a '|' 

 NOTES:
   - In Blender, object names are unique. Data object names are unique per object type.
   - VRay nodes use the Object rather than data object (ID) name to reference objects. This is
       because the same data object may be referenced by multiple objects. This translates to 
       e.g. a geometry object referenced by multiple Node plugins in VRay
   - Instancers can be nested, in which case an instancer may reference another instancer wrapped 
   in a VRay Node
"""

class Names:

    @staticmethod
    def _object(obj: bpy.types.ID):
        """ Return the unique vray name for an object """
        # Use the original object, not the evaluated one, because the unique ID 
        # has only been set on the original
        return obj.original.vray.unique_id


    @staticmethod
    def object(obj: bpy.types.Object, inst: bpy.types.DepsgraphObjectInstance= None):
        """ Return the unique name of an object. """
        if inst is None:
            # This is a non-instanced object
            return Names._object(obj)
        
        # This is an instanced object. Data objects created by the GN tree
        # don't have vray unique id so use the name of the data object itself.
        return f"{Names._object(inst.parent)}_i{Names._object(obj)}_{inst.random_id}"
        
        
    @staticmethod
    def objectData(obj: bpy.types.Object, inst: bpy.types.DepsgraphObjectInstance= None):
        """ Return the unique name of a data object. """
        assert isinstance(obj, bpy.types.Object) 

        def modifiedData(obj: bpy.types.Object, dataName: str):
            # Modifiers are set on the object but modify the mesh. Export its own copy 
            # of the mesh for each modified object even if the mesh is shared between objects.
            # Prefix the name of the mesh with the name of the object to make sure it is unique.
            return f"{Names.object(obj)}_{dataName}" if hasModifiers else dataName
        
        hasModifiers = len(obj.modifiers) > 0

        # The data of evaluated geometry objects (such as those created or modified by Geometry Nodes)
        # may reference data of other objects, or may not have a valid vray.unique_id at all.
        # If obj.data lacks such a unique vray name, this means the data is either internally created by Blender,
        # for example mesh primitives generated by geometry nodes, or is referencing data without a parent object.
        # In this case, the name of the data object itself is used, because the original data will not be exported 
        # and its name can safely be used.
        if obj.is_evaluated and (not obj.data.vray.unique_id) and (dataName := Names._object(obj.data)):
            return modifiedData(obj, dataName) if hasModifiers else dataName
        
        if inst is None:
            # This is a non-instanced object
            dataName = Names._object(obj.original.data)
            return modifiedData(obj, dataName) if hasModifiers else dataName
        
        # This is an instanced object. Data objects created by the GN tree
        # don't have vray unique id so use the name of the data object itself.
        return f"{Names.object(inst.parent)}_i{Names.objectData(obj)}_{inst.random_id}"

    
    @staticmethod
    def struct(obj: bpy.types.Struct):
        """ Return the unique name for an object that is not a subclass of bpy.types.ID, e.g. bpy.types.Node. """
        def readUniqueId(target):
            if hasattr(target, "unique_id"):
                return target.unique_id
            if hasattr(target, "vray"):
                return target.vray.unique_id
            raise Exception(f"Attempt to export a non-vray object: {target.bl_idname}::{target.name}")

        uniqueId = readUniqueId(obj)
        if not uniqueId and isinstance(obj, bpy.types.Node):
            # On first render of Cycles nodes right after their creation, the evaluated copy
            # of the node does not have its unique_id set because syncUniqueNames() was called
            # AFTER the evaluated depsgraph has been created. Fall back to using the original node, 
            # which was populated by syncUniqueNames(). Mirrors Names._object()'s use of .original.
            origTree = obj.id_data.original
            if (origNode := origTree.nodes.get(obj.name)) is not None and origNode is not obj:
                uniqueId = readUniqueId(origNode)
        return uniqueId
    

    @staticmethod
    def node(obj: bpy.types.Node):
        """ Return the unique name of a node. """
        return Names.struct(obj) 


    @staticmethod
    def treeNode(nodeCtx: NodeContext):
        """ Return the unique name of a tree node. """
        # For nodetrees that are not attached to a particular scene object - Scene and World -
        # use the nodetree name as root for the node unique name. This will work because there
        # could ever be just 1 node tree of each type.
        if nodeCtx.rootObj:
            ntreeRootName = Names.object(nodeCtx.rootObj)
        elif hasattr(nodeCtx.ntree, 'vray'):
            ntreeRootName = f"{ABBR_NODETREE_NAMES[nodeCtx.ntree.vray.tree_type]}_{nodeCtx.ntree.name}"
        else:
            debug.printError(f"Name requested for non-vray node tree: {nodeCtx.ntree.name}")
            ntreeRootName = nodeCtx.ntree.name
                             
        if nodeCtx._groupInstancePath:
            groupPart = '|'.join(Names.struct(n) for n in nodeCtx._groupInstancePath)
            return f"{ntreeRootName}|{groupPart}|{Names.struct(nodeCtx.node)}"
        return f"{ntreeRootName}|{Names.struct(nodeCtx.node)}"
        

    @staticmethod
    def nextVirtualNode(nodeCtx: NodeContext, pluginType: str):
        """ Construct a virtual node name and increment the virtual nodes counter in node context. """ 
        nodeCtx.virtualNodes += 1
        virtualNodeName = f"{_changeFirstLetterToLower(pluginType)}_{nodeCtx.virtualNodes}"
        return f"{Names.object(nodeCtx.rootObj)}|{virtualNodeName}"
    
    @staticmethod
    def nextFromCounter(counter: NamedCounter, pluginType: str):
        """ Construct a node name from a named counter. """ 
        virtualNodeName = f"{_changeFirstLetterToLower(pluginType)}_{counter.next()}"
        return f"{counter.name}|{virtualNodeName}"
    
    @staticmethod
    def pluginObject(pluginType: str, *objNames):
        """ Return the name of a plugin which is not exported as a part of a nodeteree but is 
            refernced by a scene object.
        """
        objName = '@'.join(objNames)
        return f"{_changeFirstLetterToLower(pluginType)}@{objName}" 


    # VRAY PER-PLUGIN TYPE NAMES
    @staticmethod
    def vrayNode(geomPluginName: str):
        """ Return the name of the Node plugin for the object. """
        return f"node@{geomPluginName}"


    @staticmethod
    def projectorView(cameraObj: bpy.types.Object):
        """ Return the name of the RenderView a UVWGenProjection projects through. It is separate
            from the camera's own RenderView, which is named for the render camera while rendering.
        """
        return Names.pluginObject("RenderView", "projector", Names.object(cameraObj))


    @staticmethod
    def instancer(inst: bpy.types.DepsgraphObjectInstance):
        instancerObj = inst.parent

        try:
            name =  f"instancer@{Names.object(inst.parent)}"
        except Exception as ex:
            debug.printError(f"Failed to construct name for instancer object {instancerObj.name}")
            raise ex

        return name


    @staticmethod
    def instancedLight(obj: bpy.types.Object, instancer: bpy.types.Object):
        """ Return the name of the dedicated light plugin used for the instances of 'obj'
            produced by the 'instancer' object. It is kept separate from the source light plugin
            (Names.object(obj)) so that each instancer's lighting contribution can be routed to its
            own LightSelect render channel in 'instanced' LightMix mode.
        """
        return f"{Names.object(obj)}@instanced@{Names.object(instancer)}"
    
    
    @staticmethod 
    def singletonPlugin(pluginType):
        # Sometimes VRay has issues with plugin names that are the same as the plugin type, 
        # regardless of the letter case. We use an underscore here to avoid this situation.
        return f"_{_changeFirstLetterToLower(pluginType)}"
    

    @staticmethod
    def panelSocket(sockLabel: str):
        """ Return the name of a panel (rollout) socket """
        # A panel socket name may often coincide with the name of a regular socket.
        # Add a suffix which is unlikely to be used in a socket name.
        return f"{sockLabel}_"


#########################  Scene obects ID  generator ##################
class IdGenerator:
    """ Thread safe generator for unique IDs. """
    _id = 0
    _lock = Lock()
    
    @staticmethod
    def getNext():
        """ Return the next unique id in the sequence """
        with IdGenerator._lock:
            IdGenerator._id += 1
            return IdGenerator._id


    @staticmethod
    def reset():
        """ Reset unique sequence """
        with IdGenerator._lock:
           IdGenerator._id = 0



# Abbreviated names for some of the Blender's ID data types. For the types that are not 
# listed here, the original type name is used
ABBR_DATA_TYPES = {
    bpy.types.Camera        : 'cam',
    bpy.types.Collection    : 'coll',
    bpy.types.VectorFont    : 'font',
    bpy.types.Material      : 'mtl',
    bpy.types.PointCloud    : 'ptcloud',
}

ABBR_NODETREE_NAMES = {
    'WORLD': 'world'
}

_reChars = re.compile(r'[^a-zA-Z0-9\|\@]')

# ID.session_uid -> unique_id of every ID named in this session
_uniqueIdsBySessionUid: dict[int, str] = {}

def _replaceSpecialChars(string):
        # Convert to charset conforming to VRay plugin name rules. Replace '|' and '@' symbols
        # as well, because we give them special meaning in the constructed names
        return _reChars.sub('_', string)

def _createUniqueName(name: str):
    return f"{_replaceSpecialChars(name)}@{IdGenerator.getNext()}"


def _createTypedUniqueName(type: str, name: str):
    return f"{type}_{_replaceSpecialChars(name)}@{IdGenerator.getNext()}"


def _getDataTypeName(dataObj: bpy.types.ID):
        shortName = ABBR_DATA_TYPES.get(type(dataObj))
        return shortName or type(dataObj).__name__.lower()


def _syncUniqueNamesForColl(coll, reset: bool):
    for item in coll:
        syncObjectUniqueName(item, reset)


def _changeFirstLetterToLower(name: str):
    if name[0].isupper():
        return f"{name[0].lower()}{name[1:]}"
    else:
        return name


def syncUniqueNamesForPreview(dg: bpy.types.Depsgraph):
    """ Set unique names for the objects of a preview scene.
        Preview objects can only be accessed through the depsgraph, hence the
        need for a separate function.
    """

    for id in [ id for id in dg.ids if hasattr(id, 'vray')]:
        syncObjectUniqueName(id.original, reset=False)

        if isinstance(id, bpy.types.Object):
            # Walk material node trees and set unique ids to the nodes
            for slot in [s for s in id.material_slots if s.material and hasattr(s.material.node_tree, 'nodes')]:
                for node in slot.material.node_tree.nodes:
                    syncObjectUniqueName(node, reset=False)


def syncUniqueNames(reset: bool = False):
    """ Assign unique IDs to all exportable entities in the scene.

        Names assigned to objects by Blender cannot be used to construct unique names 
        for the VRay plugins because 
            a) the supported symbol set in VRay is narrower and 
            b) Blender names are not immutable 
        
        This function will assign a unique id to the 'vray' property group of each 
        exportable entity in the scene.

        @param reset - force overwrite previous values
    """
    if reset:
        _uniqueIdsBySessionUid.clear()

    # Objects and data objects
    for obj in bpy.data.objects:
        syncObjectUniqueName(obj, reset)

    _syncUniqueNamesForColl(bpy.data.meshes, reset)
    _syncUniqueNamesForColl(bpy.data.hair_curves, reset)
    _syncUniqueNamesForColl(bpy.data.pointclouds, reset)
    _syncUniqueNamesForColl(bpy.data.curves, reset)
    _syncUniqueNamesForColl(bpy.data.collections, reset)
    _syncUniqueNamesForColl(bpy.data.worlds, reset)
    _syncUniqueNamesForColl(bpy.data.materials, reset)
    _syncUniqueNamesForColl(bpy.data.metaballs, reset)



def syncObjectUniqueName(obj: bpy.types.ID | bpy.types.Node, reset: bool):
    """ Sync the uniqe name for a single object. """
    
    # Order of checking is important, because node trees are not of type VRayEntity. 
    # We need to process them before any VRayEntity-specific fields ar checked.
    if ntree := getattr(obj, 'node_tree', None):
        syncObjectUniqueName(ntree, reset)
    
    if isinstance(obj, bpy.types.NodeTree):
        # Node tree names are not part of any plugin name, only set unique IDs for the nodes in the tree
        # NOTE: The check for the unique_id field is used to filter out obsolete node types
        # which are loaded from .blend scenes but classes for them are not defined in
        # the current implementation.
        for node in [n for n in  obj.nodes if hasattr(n, 'unique_id') or hasattr(n, 'vray')]:
            syncObjectUniqueName(node, reset)
        return
        
    if isinstance(obj, bpy.types.Object):
        _syncIdUniqueName(obj, reset, lambda: _createUniqueName(obj.name))
        return

    # VRay nodes do not have a 'vray' field, check 'vray_type' instead
    if isinstance(obj, bpy.types.Node):
        # Capture the node's name before passing the (possibly evaluated) target into
        # setUniqueId — for non-V-Ray nodes the target is the .vray PropertyGroup,
        # whose own 'name' attribute is empty.
        nodeName = obj.name

        def setUniqueId(target):
            if reset or target.isNewlyAdded():
                uniqueId = _createUniqueName(nodeName)
                target.setUniqueId(uniqueId)

                # If the property group is attached to a node, set the ID of the parent node
                # to it. It will be needed to reach the node from the property group in event
                # callbacks.
                if hasattr(target, 'vray_plugin') and (propGroup := getattr(target, target.vray_plugin, None)):
                    propGroup.parent_node_id = uniqueId

                # Some nodes may have more than 1 plugin property group
                for propGroupName in getattr(target, "vray_plugins_list", []):
                    getattr(target, propGroupName).parent_node_id = uniqueId

        if isVrayNode(obj):
            setUniqueId(obj)
        else:
            setUniqueId(obj.vray)
        return

    if isinstance(obj, bpy.types.ID):
        _syncIdUniqueName(obj, reset, lambda: _createTypedUniqueName(_getDataTypeName(obj), obj.name))


def _syncIdUniqueName(obj: bpy.types.ID, reset: bool, createName: Callable[[], str]):
    if not reset and (knownId := _uniqueIdsBySessionUid.get(obj.session_uid)):
        if obj.vray.unique_id != knownId:
            obj.vray.setUniqueId(knownId, obj.as_pointer())
        return

    # obj.vray.as_pointer() differs from obj.as_pointer(), so object_ptr stores obj.as_pointer()
    if reset or obj.vray.isNewlyAdded(obj.as_pointer()):
        obj.vray.setUniqueId(createName(), obj.as_pointer())
    _uniqueIdsBySessionUid[obj.session_uid] = obj.vray.unique_id


class NamedCounter:
    """ A counter wich can be used as a standard interface for counting classes of objects """
    def __init__(self, name):
        self.name = name
        self.index = 0

    def next(self):
        self.index += 1
        return self.index