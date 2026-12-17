# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Conversion of native Blender lights to V-Ray lights.

    This is the 'export' half of the light conversion (mirroring how cycles_export turns a
    Cycles material into V-Ray plugin descriptions): it reads a native Blender light datablock
    and produces a single V-Ray light plugin description, in the same {ID, Name, Attributes} dict
    shape that the importer (nodes.importing) consumes. Textured branches of the light's Cycles
    tree are exported through the Cycles node exporter into the conversion context.
"""

from math import radians, cos, pi, sqrt

import bpy
from mathutils import Color

from vray_blender import debug
from vray_blender.exporting.node_export import exportLinkedSocket, exportPluginWithStats
from vray_blender.exporting.tools import getSourceLinkThroughReroutes
from vray_blender.lib import lib_utils
from vray_blender.lib.defs import AttrPlugin, NodeContext, PluginDesc
from vray_blender.lib.names import Names


# Angular diameter of the reference sun used by V-Ray's SunLight (size_multiplier == 1.0).
# Blender's default sun angle is the same ~0.526 degrees.
_REFERENCE_SUN_ANGLE = radians(0.526)

# Intensity calibration factors, measured by rendering single lights in both engines and
# matching the V-Ray result to Cycles (V-Ray default sky/world; difference-isolated, linear).
#
# SunLight: in 'Direct' colour mode the radiance has no atmospheric term, so one constant converts
# Blender's irradiance to it. Measured 1/3.1418 across elevation, strength and blackbody colour -
# the Lambertian 1/pi.
_VRAY_SUN_ENERGY_SCALE = 1.0 / pi
#
# LightOmni / LightRectangle: V-Ray radiant-power ('Watts') lights render ~1.46x dimmer than
# the same-wattage Cycles light, so they need a small boost.
_VRAY_RADIANT_SCALE = 1.46
#
# LightSpot: V-Ray concentrates the spot power into the cone, so its on-axis peak scales as
# ~1/cone-solid-angle, while Cycles keeps the spot's peak constant (= a point of that wattage).
# A single factor can't reconcile them, but a cone-angle-aware scale matches the peak (which is
# what otherwise blows out narrow spots). Measured fit: scale = K * (1 - cos(half_cone_angle)).
_VRAY_SPOT_CONE_K = 0.733
#
# Light Falloff's Smooth s scales the strength by r^2 / (r^2 + s). V-Ray's near decay is a smoothstep from
# decay_near_start to decay_near_end; ending it at 1.88 * sqrt(s) is the least relative error fit (12% mean).
_SMOOTH_NEAR_END = 1.88


# Cycles' own blackbody fit (svm_math_blackbody_color_rec709). color_utils.kelvinToRGB cannot
# stand in: it is peak-normalized, and for a light the lost magnitude is part of the intensity.
_BLACKBODY_BREAKS = (965.0, 1167.0, 1449.0, 1902.0, 3315.0, 6365.0)
_BLACKBODY_R = ((1.61919106e+03, -2.05010916e-03, 5.02995757e+00),
                (2.48845471e+03, -1.11330907e-03, 3.22621544e+00),
                (3.34143193e+03, -4.86551192e-04, 1.76486769e+00),
                (4.09461742e+03, -1.27446582e-04, 7.25731635e-01),
                (4.67028036e+03,  2.91258199e-05, 1.26703442e-01),
                (4.59509185e+03,  2.87495649e-05, 1.50345020e-01),
                (3.78717450e+03,  9.35907826e-06, 3.99075871e-01))
_BLACKBODY_G = ((-4.88999748e+02, 6.04330754e-04, -7.55807526e-02),
                (-7.55994277e+02, 3.16730098e-04,  4.78306139e-01),
                (-1.02363977e+03, 1.20223470e-04,  9.36662319e-01),
                (-1.26571316e+03, 4.87340896e-06,  1.27054498e+00),
                (-1.42529332e+03, -4.01150431e-05, 1.43972784e+00),
                (-1.17554822e+03, -2.16378048e-05, 1.30408023e+00),
                (-5.00799571e+02, -4.59832026e-06, 1.09098763e+00))
_BLACKBODY_B = ((5.96945309e-11, -4.85742887e-08, -9.70622247e-05, -4.07936148e-03),
                (2.40430366e-11,  5.55021075e-08, -1.98503712e-04,  2.89312858e-02),
                (-1.40949732e-11, 1.89878968e-07, -3.56632824e-04,  9.10767778e-02),
                (-3.61460868e-11, 2.84822009e-07, -4.93211319e-04,  1.56723440e-01),
                (-1.97075738e-11, 1.75359352e-07, -2.50542825e-04, -2.22783266e-02),
                (-1.61997957e-13, -1.64216008e-08, 3.86216271e-04, -7.38077418e-01),
                (6.72650283e-13, -2.73078809e-08,  4.24098264e-04, -7.52335691e-01))


def cyclesBlackbody(kelvin: float) -> Color:
    if kelvin >= 12000.0:
        return Color((0.8262954810464208, 0.9945080501520986, 1.566307710274283))
    if kelvin < 800.0:
        return Color((5.413294490189271, 0.0, 0.0))

    i = sum(1 for b in _BLACKBODY_BREAKS if kelvin >= b)
    r, g, b = _BLACKBODY_R[i], _BLACKBODY_G[i], _BLACKBODY_B[i]
    tInv = 1.0 / kelvin
    return Color((max(0.0, r[0] * tInv + r[1] * kelvin + r[2]), max(0.0, g[0] * tInv + g[1] * kelvin + g[2]),
                  max(0.0, ((b[0] * kelvin + b[1]) * kelvin + b[2]) * kelvin + b[3])))


def _followLink(socket):
    """ The node feeding 'socket', skipping reroutes; None if unlinked. A muted link counts as
        unlinked, as it does for Cycles and the node exporter. """
    link = getSourceLinkThroughReroutes(socket, stopAtMuted=True) if socket is not None else None
    return link.from_node if link else None


def _warn(light, nodeCtx: NodeContext, msg: str):
    # A node-tree conversion reports through its node context, which the converting operator shows.
    if nodeCtx is not None:
        NodeContext.registerError(msg)
    else:
        debug.report(severity='WARNING', msg=f"Light '{light.name}': {msg}")


def getCyclesLightOutput(light):
    """ The active Cycles Light Output node of the light's tree, or None. """
    if not getattr(light, 'use_nodes', False) or light.node_tree is None:
        return None
    return next((n for n in light.node_tree.nodes if n.bl_idname == 'ShaderNodeOutputLight' and n.is_active_output), None)


class _Emission:
    """ The Emission node of a Cycles light tree, split into what folds to a constant and what
        is textured. A textured input contributes white / 1.0 to the constants. """
    def __init__(self, node = None):
        self.node = node
        self.color = Color((1.0, 1.0, 1.0))
        self.strength = 1.0
        self.smooth = 0.0             # Light Falloff's Smooth
        self.colorSocket = None       # set only when the colour is textured
        self.strengthSocket = None    # set only when the strength is textured


def _nodeTreeEmission(light, nodeCtx: NodeContext = None) -> _Emission:
    """ The Emission of a Cycles light node tree. In Cycles its colour and strength multiply
        into the light's own colour and power. Neutral when there is no tree. """
    if (output := getCyclesLightOutput(light)) is None:
        return _Emission()

    emission = _followLink(output.inputs.get('Surface'))
    if emission is None:
        return _Emission()
    if emission.bl_idname != 'ShaderNodeEmission':
        _warn(light, nodeCtx, f"only an Emission node tree is convertible, '{emission.bl_idname}' is ignored")
        return _Emission()

    result = _Emission(emission)

    strengthSocket = emission.inputs['Strength']
    strengthNode = _followLink(strengthSocket)
    if strengthNode is None:
        result.strength = strengthSocket.default_value
    elif strengthNode.bl_idname == 'ShaderNodeValue':
        result.strength = strengthNode.outputs[0].default_value
    elif strengthNode.bl_idname == 'ShaderNodeLightFalloff' \
            and getSourceLinkThroughReroutes(strengthSocket, stopAtMuted=True).from_socket.name == 'Quadratic' \
            and not strengthNode.inputs['Strength'].is_linked:
        # A light already falls off with the inverse square, so Quadratic is just its Strength.
        result.strength = strengthNode.inputs['Strength'].default_value
        if strengthNode.inputs['Smooth'].is_linked:
            _warn(light, nodeCtx, "a textured Light Falloff 'Smooth' is not supported, using none")
        else:
            result.smooth = strengthNode.inputs['Smooth'].default_value
    else:
        result.strengthSocket = strengthSocket

    # RGB and a fixed Blackbody are folded here rather than exported: the Cycles blackbody fit
    # carries the emitted magnitude, which V-Ray's TexTemperature would normalize away.
    colorSocket = emission.inputs['Color']
    colorNode = _followLink(colorSocket)
    if colorNode is None:
        result.color = Color(colorSocket.default_value[:3])
    elif colorNode.bl_idname == 'ShaderNodeBlackbody' and not colorNode.inputs['Temperature'].is_linked:
        result.color = cyclesBlackbody(colorNode.inputs['Temperature'].default_value)
    elif colorNode.bl_idname == 'ShaderNodeRGB':
        result.color = Color(colorNode.outputs['Color'].default_value[:3])
    else:
        result.colorSocket = colorSocket

    return result


def _exportEmissionTextures(nodeCtx: NodeContext, emission: _Emission, tint: Color, intensity: float):
    """ Export the textured Emission inputs into 'nodeCtx' and return the light sockets to link
        them to, as {socketAttr: (AttrPlugin, label)}. 'label' names a wrapper that holds one of
        the light's own values, and is None for a bare texture. Unsupported nodes are registered
        as errors by the Cycles exporter and leave their socket out. """
    def exportTexture(socket):
        tex = exportLinkedSocket(nodeCtx, socket) if socket else None
        return tex if isinstance(tex, AttrPlugin) else None

    links = {}
    if emission.node is None:
        return links

    with nodeCtx.push(emission.node):
        if tex := exportTexture(emission.colorSocket):
            label = None
            # A color texture replaces the light colour instead of multiplying it, so the tint
            # has to go into the texture.
            if tint != Color((1.0, 1.0, 1.0)):
                opDesc = PluginDesc(Names.nextVirtualNode(nodeCtx, "TexAColorOp"), "TexAColorOp")
                opDesc.setAttribute("color_a", tex)
                opDesc.setAttribute("color_b", tint)
                tex = exportPluginWithStats(nodeCtx, opDesc)
                tex.output = "product"
                label = "Light Tint"
            links['color_colortex'] = (tex, label)

        if tex := exportTexture(emission.strengthSocket):
            # intensity_tex overrides 'intensity' rather than scaling it.
            opDesc = PluginDesc(Names.nextVirtualNode(nodeCtx, "TexFloatOp"), "TexFloatOp")
            opDesc.setAttribute("float_a", tex)
            opDesc.setAttribute("float_b", intensity)
            opDesc.setAttribute("mode", 0) # product
            links['intensity_tex'] = (exportPluginWithStats(nodeCtx, opDesc), "Light Intensity")

    return links


def _convertedColor(light):
    """ Light color, tinted by the blackbody temperature when enabled (matches Cycles). """
    col = Color(light.color[:3])

    if getattr(light, 'use_temperature', False):
        # 'temperature_color' is what Cycles itself multiplies in (blender/light.cpp), and it
        # carries the emitted magnitude - 2.52 red at 2000 K. color_utils.kelvinToRGB is
        # peak-normalised, so it would lose that and convert the light 2.5x too dim.
        bb = light.temperature_color
        col = Color((col.r * bb[0], col.g * bb[1], col.b * bb[2]))

    return col


def exportBlenderLight(light, nodeCtx: NodeContext = None):
    """ Convert a native Blender light datablock into a V-Ray light plugin description.

        With a conversion 'nodeCtx', textured Emission inputs of the light's Cycles tree are
        exported into it and returned under 'Links' (see _exportEmissionTextures). Without one
        they are reported and fall back to constants.

        Returns a dict {'ID': pluginType, 'Name': light.name, 'Attributes': {...}, 'Links': {...}}
        or None if the light type is not supported.
    """
    if light.type not in lib_utils.BlenderToVrayLightType:
        return None

    vrayType   = lib_utils.BlenderToVrayLightType[light.type]
    pluginType = lib_utils.LightTypeToPlugin[vrayType]

    col = _convertedColor(light)

    # In Cycles a light node tree multiplies into the datablock's colour and power, so fold it in.
    emission = _nodeTreeEmission(light, nodeCtx)
    col = Color((col.r * emission.color.r, col.g * emission.color.g, col.b * emission.color.b))

    # The sun has no colour texture slot and hides intensity_tex.
    exportTextures = (nodeCtx is not None) and (pluginType != 'SunLight')
    if not exportTextures:
        if emission.colorSocket:
            _warn(light, nodeCtx, "a textured Emission 'Color' is not supported, using white")
        if emission.strengthSocket:
            _warn(light, nodeCtx, "a textured Emission 'Strength' is not supported, using 1.0")

    # Radiant power in Watts. Blender's 'exposure' is an additional power scale in stops.
    # NOTE: this assumes light.normalize == True (the default), where 'energy' is the total
    # radiant power and maps 1:1 to V-Ray's 'Watts' units. With normalize == False Blender
    # skips the per-area division while V-Ray always normalizes by area, so the match is only
    # approximate in that case.
    power = light.energy * emission.strength * (2.0 ** getattr(light, 'exposure', 0.0))

    # Both branches below need the colour before it is clamped into the prop's [0, 1] range.
    colMean = (col.r + col.g + col.b) / 3.0
    peak    = max(col.r, col.g, col.b, 1.0)
    if peak > 1.0:
        # A blackbody colour is not in [0, 1] (2.52 red at 2000 K).
        col = Color((col.r / peak, col.g / peak, col.b / peak))

    attrs = {
        'enabled': True,
        'shadows': light.use_shadow,
    }

    # Cycles keeps a light's ray visibility on the object, so take it from the first one using the light.
    if lightObj := next((obj for obj in bpy.context.scene.objects if obj.data == light), None):
        attrs['affectDiffuse']  = lightObj.visible_diffuse
        attrs['affectSpecular'] = lightObj.visible_glossy
        if pluginType in ('LightRectangle', 'SunLight'):
            attrs['affectReflections'] = lightObj.visible_glossy

    if pluginType == 'SunLight':
        # A Blender sun is directional, but V-Ray's is a physical sky-sun. In the default 'Filter'
        # mode it adds an atmospheric tint and falls off towards the horizon. 'Direct' drops both,
        # leaving filter_color and intensity_multiplier in full control.
        attrs['color_mode']           = '1'   # Direct
        attrs['filter_color']         = col
        # filter_color and intensity_multiplier multiply per channel, so the peak taken out of the
        # colour above goes straight back into the multiplier.
        attrs['intensity_multiplier'] = power * peak * _VRAY_SUN_ENERGY_SCALE
        # Match the visible sun-disc size to Blender's angular diameter.
        attrs['size_multiplier']      = light.angle / _REFERENCE_SUN_ANGLE
        # A Blender sun has no camera-visible disc; hide V-Ray's so it matches.
        attrs['invisible']            = True
    else:
        # The light's color is driven by the 'color_colortex' meta property, not the raw
        # 'color' attribute - the latter is suppressed from export (it backs color_colortex).
        # In node mode the value also has to reach the node's color socket, which it only does
        # when set through color_colortex. See nodes.utils.getNonExportablePluginProperties.
        attrs['color_colortex'] = (col.r, col.g, col.b)
        attrs['units']          = '3'    # Radiant power (W)
        # A radiant-power light divides its colour by the colour's MEAN, so the wattage is the
        # total regardless of tint - Cycles instead multiplies the colour straight into the
        # strength. Without this factor a saturated light converts 1/mean too bright, measured at
        # 2.50x for (1, 0.15, 0.05) and 2.37x for a 2000 K blackbody. The mean is the pre-clamp
        # one, which also cancels the peak divided out of the colour above.
        power *= colMean
        # Omni/Rectangle get the radiant-power boost; LightSpot is overridden below with a
        # cone-angle-aware scale (its 1.0 here is just a placeholder).
        intensityScale = _VRAY_RADIANT_SCALE if pluginType in ('LightOmni', 'LightRectangle') else 1.0
        attrs['intensity']      = power * intensityScale

        if pluginType == 'LightOmni':
            attrs['shadowRadius'] = light.shadow_soft_size

        elif pluginType == 'LightSpot':
            attrs['shadowRadius']  = light.shadow_soft_size
            attrs['coneAngle']     = light.spot_size
            # Inverse of the spot_blend <-> penumbraAngle relation used in light_export._fixBlenderSpotLight.
            attrs['penumbraAngle'] = -(light.spot_size * light.spot_blend)
            # Match V-Ray's cone-concentrated peak to Cycles' constant spot peak (see _VRAY_SPOT_CONE_K).
            attrs['intensity']     = power * _VRAY_SPOT_CONE_K * (1.0 - cos(light.spot_size / 2.0))

        elif pluginType == 'LightRectangle':
            # V-Ray expects half-sizes. Square/disc shapes use a single dimension.
            isSquare = light.shape in ('SQUARE', 'DISK')
            attrs['u_size']  = light.size / 2.0
            attrs['v_size']  = (light.size if isSquare else light.size_y) / 2.0
            attrs['is_disc'] = light.shape in ('DISK', 'ELLIPSE')
            # V-Ray renders the rectangle shape to camera by default; facing away it shows as a
            # black backside (Blender area lights don't). Hide it from the camera to match.
            attrs['invisible'] = True

        if emission.smooth > 0.0:
            attrs['decay_near_on']    = True
            attrs['decay_near_start'] = 0.0
            attrs['decay_near_end']   = _SMOOTH_NEAR_END * sqrt(emission.smooth)

    # The intensity and colour normalization above treat a textured input as white / 1.0, so the
    # textures carry only their own variation on top of the constants.
    links = _exportEmissionTextures(nodeCtx, emission, col, attrs['intensity']) if exportTextures else {}

    return {
        'ID'         : pluginType,
        'Name'       : light.name,
        'Attributes' : attrs,
        'Links'      : links,
    }
