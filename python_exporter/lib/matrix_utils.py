# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
from mathutils import Matrix


def getWorldMatrix(dg: bpy.types.Depsgraph, obj: bpy.types.Object, isShown) -> Matrix:
    """ obj.matrix_world, composed from the parents' transforms for an object the depsgraph does not
        show, where isShown() of the evaluated object is False.

        Blender evaluates the transform of a hidden object only when a shown one depends on it. Otherwise its
        matrix_world is stale, or identity once the file is reopened, as it is not saved. Its animation is not
        evaluated either, so it is composed from the transform as stored. Constraints, and parenting to a
        bone, vertices or a curve path, are not composed: Blender's matrix is kept.
    """
    evalObj = obj.evaluated_get(dg)
    if isShown(evalObj) or not _isTransformComposable(evalObj):
        return evalObj.matrix_world.copy()

    if (parent := evalObj.parent) is None:
        return evalObj.matrix_basis.copy()

    return getWorldMatrix(dg, parent, isShown) @ evalObj.matrix_parent_inverse @ evalObj.matrix_basis


def _isTransformComposable(obj: bpy.types.Object):
    """ True if the world matrix of 'obj' follows from its own and its parent's transforms alone. """
    if any(c.enabled for c in obj.constraints):
        return False

    if (parent := obj.parent) is None:
        return True

    if obj.parent_type == 'OBJECT':
        # The child of a curve with path animation is moved onto the path.
        return not ((parent.type == 'CURVE') and parent.data.use_path)

    return obj.parent_type in ('ARMATURE', 'LATTICE')


def mat4x4ToTuple(tm: Matrix):
    """ Convert a matrix to a list of float values that can be passed to V-Ray
        as a value of a MATRIX or TRANSFORM property type.
    """

    # Transpose the matrix to column-first format. The last matrix row
    # (the last column in the block below) is not used by VRay
    return (    tm[0][0], tm[1][0], tm[2][0], tm[3][0],
                tm[0][1], tm[1][1], tm[2][1], tm[3][1],
                tm[0][2], tm[1][2], tm[2][2], tm[3][2],
                tm[0][3], tm[1][3], tm[2][3], tm[3][3])


def mat3x3ToTuple(mat: Matrix):
    """ Convert a matrix to a list of float values that can be passed to V-Ray
        as a value of a MATRIX or TRANSFORM property type.
    """
    return (    mat[0][0], mat[1][0], mat[2][0],
                mat[0][1], mat[1][1], mat[2][1],
                mat[0][2], mat[1][2], mat[2][2] )


def tupleTo4x4MatrixLayout(value):
    """ Transforms V-Ray's 'TRANSFORM', 'MATRIX' or 'MATRIX_TEXTURE' attribute into a
        list with 4x4 Blender Matrix layout. V-Ray uses 3x3 for matrices and 3x4
        (matrix + translation vector) for transforms.
    """
    match len(value):
        case 9:
            # V-Ray matrix
            return [
                value[0], value[3], value[6], 0.0,
                value[1], value[4], value[7], 0.0,
                value[2], value[5], value[8], 0.0,
                0.0, 0.0, 0.0, 1.0
            ]

        case 12:
            # V-Ray transform
            return [
                value[0], value[3], value[6], 0.0,
                value[1], value[4], value[7], 0.0,
                value[2], value[5], value[8], 0.0,
                value[9], value[10], value[11], 1.0,
            ]

    raise Exception(f"Invalid V-Ray matrix/transform length: {len(value)}, should be 9 or 12")


def fill3x3Transposed(m: Matrix, columns):
    """ Write V-Ray's three basis vectors into the 3x3 part of 'm'. They are columns and Blender indexes rows
        first, so the assignment transposes. """
    for c in range(3):
        for r in range(3):
            m[c][r] = float(columns[r][c])


def matrixLayoutToMatrix(value: list[float] | tuple[float]):
    """ Convert a matrix or transform stored in a FloatVectorProp to a Matrix """
    assert len(value) == 16
    return Matrix(( (value[0], value[4], value[8], value[12]),
                    (value[1], value[5], value[9], value[13]),
                    (value[2], value[6], value[10], value[14]),
                    (value[3], value[7], value[11], value[15])))
