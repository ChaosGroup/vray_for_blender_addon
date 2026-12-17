# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later

""" Location and time of the SunLight, and the sun and moon positions they give.

    The moon and sun ecliptic positions, the sidereal time and the ecliptic to horizon conversion
    follow the Appendix of H. W. Jensen et al., "A Physically-Based Night Sky Model", SIGGRAPH 2001.
    The sun position for placing the SunLight is the NOAA solar position algorithm.
"""

import calendar
import math
import time
from datetime import datetime, timedelta

import bpy
from mathutils import Matrix, Vector


MIN_YEAR = 1583
MAX_YEAR = 3000

_UP = Vector((0.0, 0.0, 1.0))
_J2000 = datetime(2000, 1, 1, 12)

# Sine of the angular radius of the viewport moon, ten times the real one as in V-Ray for 3ds Max.
_VIEWPORT_MOON_SIZE = 10.0 * 1737.4 / 384403.0


class NightSkyLocationTime:
    """ The location and UTC time the moon and stars are computed for. """
    def __init__(self, latitude: float, longitude: float, utc: datetime, northAngle: float):
        self.latitude = latitude        # degrees
        self.longitude = longitude      # degrees
        self.utc = utc
        self.northAngle = northAngle    # radians, from +Y towards +X


def northVector(northAngle: float):
    """ The scene direction to the north. Must be perpendicular to SunLight.up_vector (+Z). """
    return Vector((math.sin(northAngle), math.cos(northAngle), 0.0))


def getSunPositionProps(scene: bpy.types.Scene, light: bpy.types.Light):
    """ The Sun Position extension's settings, if that extension drives this light's object. """
    sunPosProps = getattr(scene, 'sun_pos_properties', None)
    if sunPosProps is None:
        return None
    sunObj = sunPosProps.sun_object
    # The exporter passes evaluated copies.
    if (sunObj is None) or (sunObj.type != 'LIGHT') or (sunObj.data.original != light.original):
        return None
    return sunPosProps


def _toUTC(year, month, day, hours, minutes, seconds, hoursOffset):
    year = min(max(year, MIN_YEAR), MAX_YEAR)
    # 31 Feb -> 28/29 Feb, as in V-Ray.
    local = datetime(year, month, min(day, calendar.monthrange(year, month)[1]))
    return local + timedelta(hours=hours - hoursOffset, minutes=minutes, seconds=seconds)


def setLocalDateTime(propGroup):
    """ Set the date, time, time zone and daylight saving to this computer's current local time. """
    now = time.localtime()
    propGroup.stars_date_year = min(max(now.tm_year, MIN_YEAR), MAX_YEAR)
    propGroup.stars_date_month = now.tm_mon
    propGroup.stars_date_day = now.tm_mday
    propGroup.stars_time_hours = now.tm_hour
    propGroup.stars_time_minutes = now.tm_min
    propGroup.stars_time_zone = -time.timezone / 3600.0
    propGroup.stars_time_dst = now.tm_isdst > 0


def getSyncedLocationTime(scene: bpy.types.Scene, light: bpy.types.Light, propGroup):
    """ The location and time from Sun Position, or None when the SunLight does not sync with it. """
    if not (propGroup.use_sun_position and (sunPos := getSunPositionProps(scene, light))):
        return None
    utc = _toUTC(sunPos.year, sunPos.month, sunPos.day, sunPos.time, 0, 0,
                 sunPos.UTC_zone + (1.0 if sunPos.use_daylight_savings else 0.0))
    return NightSkyLocationTime(sunPos.latitude, sunPos.longitude, utc, sunPos.north_offset)


def getLocationTime(scene: bpy.types.Scene, light: bpy.types.Light, propGroup):
    """ The location and time from Sun Position when synced, else from the SunLight fields. """
    if locTime := getSyncedLocationTime(scene, light, propGroup):
        return locTime

    utc = _toUTC(propGroup.stars_date_year, propGroup.stars_date_month, propGroup.stars_date_day,
                 propGroup.stars_time_hours, propGroup.stars_time_minutes, propGroup.stars_time_seconds,
                 propGroup.stars_time_zone + (1.0 if propGroup.stars_time_dst else 0.0))
    return NightSkyLocationTime(math.degrees(propGroup.stars_latitude), math.degrees(propGroup.stars_longitude),
                                utc, propGroup.stars_north_angle)


def _julianCenturies(utc: datetime):
    """ Julian centuries since J2000 (1 Jan 2000 12:00 UTC). """
    a = -1 if utc.month <= 2 else 0     # (month - 14) / 12, truncated towards zero
    jdn = (1461 * (utc.year + 4800 + a)) // 4 + \
          (367 * (utc.month - 2 - 12 * a)) // 12 - \
          (3 * ((utc.year + 4900 + a) // 100)) // 4 + \
          utc.day - 32075
    jd = jdn + (utc.hour - 12.0) / 24.0 + utc.minute / 1440.0 + utc.second / 86400.0
    return (jd - 2451545) / 36525.0


def _sphericalToRectangular(latitude, longitude):
    return Vector((math.cos(longitude) * math.cos(latitude),
                   math.sin(longitude) * math.cos(latitude),
                   math.sin(latitude)))


def _dirToSun(T):
    """ Ecliptic direction to the sun (Jensen et al., Appendix). """
    M = 6.24 + 628.302 * T
    longitude = 4.895048 + 628.331951 * T + (0.033417 - 0.000084 * T) * math.sin(M) + 0.000351 * math.sin(2.0 * M)
    return _sphericalToRectangular(0.0, longitude).normalized()


def _dirToMoon(T):
    """ Ecliptic direction and distance (in Earth radii) to the moon (Jensen et al., Appendix). """
    lP = 3.8104 + 8399.7091 * T
    mP = 2.3554 + 8328.6911 * T
    m  = 6.2300 + 628.3019  * T
    d  = 5.1985 + 7771.3772 * T
    f  = 1.6280 + 8433.4663 * T
    sin = math.sin
    cos = math.cos

    latitude = 0.0895 * sin(f) + 0.0049 * sin(mP + f) + 0.0048 * sin(mP - f) + \
        0.0030 * sin(2.0 * d - f) + 0.0010 * sin(2.0 * d + f - mP) + \
        0.0008 * sin(2.0 * d - f - mP) + 0.0006 * sin(2.0 * d + f)

    longitude = lP + 0.1098 * sin(mP) + 0.0222 * sin(2.0 * d - mP) + 0.0115 * sin(2.0 * d) + \
        0.0037 * sin(2.0 * mP) - 0.0032 * sin(m) - 0.0020 * sin(2.0 * f) + 0.0010 * sin(2.0 * d - 2.0 * mP) + \
        0.0010 * sin(2.0 * d - m - mP) + 0.0009 * sin(2.0 * d + mP) + 0.0008 * sin(2.0 * d - m) + \
        0.0007 * sin(mP - m) - 0.0006 * sin(d) - 0.0005 * sin(m + mP)

    dist = 1.0 / (0.016593 + 0.000904 * cos(mP) + 0.000166 * cos(2.0 * d - mP) + 0.000137 * cos(2.0 * d) +
                  0.000049 * cos(2.0 * mP) + 0.000015 * cos(2.0 * d + mP) + 0.000009 * cos(2.0 * d - m))

    return _sphericalToRectangular(latitude, longitude).normalized(), dist


def computeMoonParams(locTime: NightSkyLocationTime):
    """ Moon azimuth (from north towards east), elevation, phase (0 = full moon) and disc rotation,
        in radians. """
    T = _julianCenturies(locTime.utc)

    moonEcl, moonDistance = _dirToMoon(T)
    sunEcl = _dirToSun(T)

    # Phase in the ecliptic plane, from the moon: 0 when the Earth and the sun are on the same side.
    earthFromMoon = -Vector((moonEcl.x, moonEcl.y, 0.0)).normalized()
    phase = math.acos(max(-1.0, min(1.0, earthFromMoon.dot(sunEcl))))
    if sunEcl.dot(_UP.cross(earthFromMoon)) < 0.0:
        phase = 2.0 * math.pi - phase

    latitude = math.radians(locTime.latitude)
    longitude = math.radians(locTime.longitude)
    lmst = 4.894961 + 230121.675315 * T + longitude
    obliquity = 0.409093 - 0.000227 * T

    # Ecliptic -> horizontal (X = south, Y = east, Z = zenith): Ry(lat - pi/2) Rz(-LMST) Rx(obliquity)
    eclipticToHorizon = Matrix.Rotation(latitude - 0.5 * math.pi, 3, 'Y') @ \
                        Matrix.Rotation(-lmst, 3, 'Z') @ \
                        Matrix.Rotation(obliquity, 3, 'X')

    # Seen from the observer at (0, 0, 1) Earth radii
    moonHorizon = (moonDistance * (eclipticToHorizon @ moonEcl) - _UP).normalized()

    elevation = math.asin(max(-1.0, min(1.0, moonHorizon.z)))
    # Longitude from the south -> azimuth from the north.
    azimuth = (math.pi - math.atan2(moonHorizon.y, moonHorizon.x)) % (2.0 * math.pi)

    # Disc rotation as SunLight.moon_rotation measures it
    if abs(elevation) == 0.5 * math.pi:
        rotation = 0.5 * math.pi
    else:
        horizontalAxis = moonHorizon.cross(_UP).normalized()
        eclipticNorth = eclipticToHorizon @ _UP
        angle = math.acos(max(-1.0, min(1.0, eclipticNorth.dot(horizontalAxis))))
        if eclipticNorth.z < 0.0:
            angle = 2.0 * math.pi - angle
        rotation = (0.5 * math.pi - angle) % (2.0 * math.pi)

    return azimuth, elevation, phase, rotation


def getMoonParams(scene: bpy.types.Scene, light: bpy.types.Light, propGroup):
    """ The moon azimuth, elevation, phase and rotation with the SunLight overrides, and the north angle. """
    locTime = getLocationTime(scene, light, propGroup)
    azimuth, elevation, phase, rotation = computeMoonParams(locTime)

    if propGroup.moon_override_azimuth:
        azimuth = propGroup.moon_azimuth
    if propGroup.moon_override_elevation:
        elevation = propGroup.moon_elevation
    if propGroup.moon_override_phase:
        phase = propGroup.moon_phase
    if propGroup.moon_override_rotation:
        rotation = propGroup.moon_rotation

    return azimuth, elevation, phase, rotation, locTime.northAngle


def computeSunAzimuthElevation(locTime: NightSkyLocationTime):
    """ Sun azimuth (from north towards east) and refracted elevation in radians. NOAA algorithm,
        as in Blender's Sun Position extension. """
    sin, cos, radians = math.sin, math.cos, math.radians

    T = (locTime.utc - _J2000).total_seconds() / (86400.0 * 36525.0)
    meanLongitude = (280.46646 + 36000.76983 * T + 0.0003032 * T * T) % 360.0
    meanAnomaly = radians(357.52911 + T * (35999.05029 - 0.0001537 * T))
    eccentricity = 0.016708634 - 0.000042037 * T - 0.0000001267 * T * T
    center = (1.914602 - 0.004817 * T - 0.000014 * T * T) * sin(meanAnomaly) + \
             (0.019993 - 0.000101 * T) * sin(2.0 * meanAnomaly) + 0.000289 * sin(3.0 * meanAnomaly)
    omega = radians(125.04 - 1934.136 * T)
    apparentLongitude = radians(meanLongitude + center - 0.00569 - 0.00478 * sin(omega))
    obliquity = radians(23.0 + 26.0 / 60.0 + (21.448 - T * (46.815 + T * (0.00059 - T * 0.001813))) / 3600.0
                        + 0.00256 * cos(omega))
    declination = math.asin(sin(obliquity) * sin(apparentLongitude))

    # Equation of time, in minutes
    y = math.tan(obliquity / 2.0) ** 2
    L0 = radians(meanLongitude)
    eqTime = 4.0 * math.degrees(y * sin(2.0 * L0) - 2.0 * eccentricity * sin(meanAnomaly) +
                                4.0 * eccentricity * y * sin(meanAnomaly) * cos(2.0 * L0) -
                                0.5 * y * y * sin(4.0 * L0) - 1.25 * eccentricity * eccentricity * sin(2.0 * meanAnomaly))

    utcMinutes = locTime.utc.hour * 60.0 + locTime.utc.minute + locTime.utc.second / 60.0 + locTime.utc.microsecond / 6e7
    trueSolarTime = (utcMinutes + eqTime + 4.0 * locTime.longitude) % 1440.0
    hourAngle = radians(trueSolarTime / 4.0 - 180.0)

    latitude = radians(locTime.latitude)
    up = sin(latitude) * sin(declination) + cos(latitude) * cos(declination) * cos(hourAngle)
    north = cos(latitude) * sin(declination) - sin(latitude) * cos(declination) * cos(hourAngle)
    east = -cos(declination) * sin(hourAngle)
    azimuth = math.atan2(east, north) % (2.0 * math.pi)
    elevation = math.asin(max(-1.0, min(1.0, up)))

    # Refraction in arc seconds
    elevationDeg = math.degrees(elevation)
    if elevationDeg <= 85.0:
        te = math.tan(elevation)
        if elevationDeg > 5.0:
            refraction = 58.1 / te - 0.07 / te ** 3 + 0.000086 / te ** 5
        elif elevationDeg > -0.575:
            refraction = 1735.0 + elevationDeg * (-518.2 + elevationDeg * (103.4 + elevationDeg * (-12.79 + elevationDeg * 0.711)))
        else:
            refraction = -20.774 / te
        elevation += radians(refraction / 3600.0)

    return azimuth, elevation


def skyDirection(azimuth: float, elevation: float, northAngle: float):
    """ Scene direction to a point on the sky, e.g. the sun or the moon. """
    north = northVector(northAngle)
    east = north.cross(_UP)
    return (north * (math.cos(azimuth) * math.cos(elevation)) +
            east  * (math.sin(azimuth) * math.cos(elevation)) +
            _UP   * math.sin(elevation))


def getSunTarget(sunObj: bpy.types.Object):
    """ The target of the sun's Track To constraint. """
    return next((c.target for c in sunObj.constraints if (c.type == 'TRACK_TO') and (c.target is not None)), None)


def isMoonDrawn(propGroup):
    return propGroup.enabled and propGroup.moon_on and (propGroup.sky_model == '5')


class MoonPlacement:
    """ Where to draw the moon of a SunLight in the viewport. """
    def __init__(self, center: Vector, direction: Vector, targetPos: Vector, radius: float,
                 phase: float, rotation: float, northAngle: float):
        self.center = center
        self.direction = direction
        self.targetPos = targetPos
        self.radius = radius
        self.phase = phase
        self.rotation = rotation
        self.northAngle = northAngle


def getMoonPlacement(scene: bpy.types.Scene, sunObj: bpy.types.Object, propGroup):
    """ The moon is as far from the sun target (or the world origin) as the sun. """
    target = getSunTarget(sunObj)
    targetPos = target.matrix_world.translation.copy() if target else Vector()
    distance = (sunObj.matrix_world.translation - targetPos).length

    azimuth, elevation, phase, rotation, northAngle = getMoonParams(scene, sunObj.data, propGroup)
    direction = skyDirection(azimuth, elevation, northAngle)
    radius = distance * _VIEWPORT_MOON_SIZE * propGroup.moon_size_multiplier
    return MoonPlacement(targetPos + direction * distance, direction, targetPos, radius, phase, rotation, northAngle)


def skyAzimuthElevation(direction: Vector, northAngle: float):
    """ Azimuth and elevation of a scene direction. Inverse of skyDirection. """
    direction = direction.normalized()
    north = northVector(northAngle)
    east = north.cross(_UP)
    elevation = math.asin(max(-1.0, min(1.0, direction.z)))
    azimuth = math.atan2(direction.dot(east), direction.dot(north)) % (2.0 * math.pi)
    return azimuth, elevation
