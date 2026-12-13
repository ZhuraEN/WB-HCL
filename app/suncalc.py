"""
Sun and moon positions, sun times and moon illumination.

A line-for-line Python port of SunCalc 1.9.0 by Vladimir Agafonkin
(https://github.com/mourner/suncalc, BSD 2-Clause License,
Copyright (c) 2014, Vladimir Agafonkin), the same algorithm the
wb-rules module `suncalc.js` uses, so results match it to the millisecond.

All angles are returned in radians, all times as timezone-aware UTC datetimes.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

PI = math.pi
sin, cos, tan, asin, acos = math.sin, math.cos, math.tan, math.asin, math.acos
atan = math.atan2
rad = PI / 180

DAY_MS = 1000 * 60 * 60 * 24
J1970 = 2440588
J2000 = 2451545


def _ms(date: datetime) -> float:
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return date.timestamp() * 1000.0


def to_julian(date: datetime) -> float:
    return _ms(date) / DAY_MS - 0.5 + J1970


def from_julian(j: float) -> datetime | None:
    if j != j:  # NaN: the sun never reaches that angle on this day (polar day/night)
        return None
    return datetime.fromtimestamp((j + 0.5 - J1970) * DAY_MS / 1000.0, tz=timezone.utc)


def to_days(date: datetime) -> float:
    return to_julian(date) - J2000


# ---- general calculations for position ---------------------------------------

E = rad * 23.4397  # obliquity of the Earth


def right_ascension(l: float, b: float) -> float:
    return atan(sin(l) * cos(E) - tan(b) * sin(E), cos(l))


def declination(l: float, b: float) -> float:
    return asin(sin(b) * cos(E) + cos(b) * sin(E) * sin(l))


def azimuth(H: float, phi: float, dec: float) -> float:
    return atan(sin(H), cos(H) * sin(phi) - tan(dec) * cos(phi))


def altitude(H: float, phi: float, dec: float) -> float:
    return asin(sin(phi) * sin(dec) + cos(phi) * cos(dec) * cos(H))


def sidereal_time(d: float, lw: float) -> float:
    return rad * (280.16 + 360.9856235 * d) - lw


# ---- general sun calculations ------------------------------------------------

def solar_mean_anomaly(d: float) -> float:
    return rad * (357.5291 + 0.98560028 * d)


def ecliptic_longitude(M: float) -> float:
    C = rad * (1.9148 * sin(M) + 0.02 * sin(2 * M) + 0.0003 * sin(3 * M))
    P = rad * 102.9372  # perihelion of the Earth
    return M + C + P + PI


def sun_coords(d: float) -> dict:
    M = solar_mean_anomaly(d)
    L = ecliptic_longitude(M)
    return {"dec": declination(L, 0), "ra": right_ascension(L, 0)}


def get_position(date: datetime, lat: float, lng: float) -> dict:
    """Sun azimuth (from south, westward) and altitude, radians."""
    lw = rad * -lng
    phi = rad * lat
    d = to_days(date)
    c = sun_coords(d)
    H = sidereal_time(d, lw) - c["ra"]
    return {"azimuth": azimuth(H, phi, c["dec"]), "altitude": altitude(H, phi, c["dec"])}


# ---- sun times -----------------------------------------------------------------

TIMES = [
    (-0.833, "sunrise", "sunset"),
    (-0.3, "sunriseEnd", "sunsetStart"),
    (-6, "dawn", "dusk"),
    (-12, "nauticalDawn", "nauticalDusk"),
    (-18, "nightEnd", "night"),
    (6, "goldenHourEnd", "goldenHour"),
]

J0 = 0.0009


def julian_cycle(d: float, lw: float) -> float:
    return round_js(d - J0 - lw / (2 * PI))


def round_js(x: float) -> float:
    # JavaScript Math.round: halves round up (towards +inf), unlike Python's banker's rounding
    return math.floor(x + 0.5)


def approx_transit(Ht: float, lw: float, n: float) -> float:
    return J0 + (Ht + lw) / (2 * PI) + n


def solar_transit_j(ds: float, M: float, L: float) -> float:
    return J2000 + ds + 0.0053 * sin(M) - 0.0069 * sin(2 * L)


def hour_angle(h: float, phi: float, d: float) -> float:
    x = (sin(h) - sin(phi) * sin(d)) / (cos(phi) * cos(d))
    if x < -1 or x > 1:
        return float("nan")  # JS acos() gives NaN here; keep that behaviour
    return acos(x)


def get_set_j(h, lw, phi, dec, n, M, L) -> float:
    w = hour_angle(h, phi, dec)
    a = approx_transit(w, lw, n)
    return solar_transit_j(a, M, L)


def get_times(date: datetime, lat: float, lng: float) -> dict:
    lw = rad * -lng
    phi = rad * lat
    d = to_days(date)
    n = julian_cycle(d, lw)
    ds = approx_transit(0, lw, n)
    M = solar_mean_anomaly(ds)
    L = ecliptic_longitude(M)
    dec = declination(L, 0)
    Jnoon = solar_transit_j(ds, M, L)
    result = {"solarNoon": from_julian(Jnoon), "nadir": from_julian(Jnoon - 0.5)}
    for angle, rise_name, set_name in TIMES:
        Jset = get_set_j(angle * rad, lw, phi, dec, n, M, L)
        Jrise = Jnoon - (Jset - Jnoon)
        result[rise_name] = from_julian(Jrise)
        result[set_name] = from_julian(Jset)
    return result


# ---- moon --------------------------------------------------------------------

def moon_coords(d: float) -> dict:
    L = rad * (218.316 + 13.176396 * d)  # ecliptic longitude
    M = rad * (134.963 + 13.064993 * d)  # mean anomaly
    F = rad * (93.272 + 13.229350 * d)   # mean distance
    l = L + rad * 6.289 * sin(M)         # longitude
    b = rad * 5.128 * sin(F)             # latitude
    dt = 385001 - 20905 * cos(M)         # distance to the moon in km
    return {"ra": right_ascension(l, b), "dec": declination(l, b), "dist": dt}


def get_moon_position(date: datetime, lat: float, lng: float) -> dict:
    lw = rad * -lng
    phi = rad * lat
    d = to_days(date)
    c = moon_coords(d)
    H = sidereal_time(d, lw) - c["ra"]
    h = altitude(H, phi, c["dec"])
    pa = atan(sin(H), tan(phi) * cos(c["dec"]) - sin(c["dec"]) * cos(H))
    h = h + rad * 0.017  # altitude correction for refraction (as in the wb-rules module)
    return {
        "azimuth": atan(sin(H), cos(H) * sin(phi) - tan(c["dec"]) * cos(phi)),
        "altitude": h,
        "distance": c["dist"],
        "parallacticAngle": pa,
    }


def get_moon_illumination(date: datetime) -> dict:
    d = to_days(date)
    s = sun_coords(d)
    m = moon_coords(d)
    sdist = 149598000  # distance from Earth to Sun in km
    phi = acos(sin(s["dec"]) * sin(m["dec"]) + cos(s["dec"]) * cos(m["dec"]) * cos(s["ra"] - m["ra"]))
    inc = atan(sdist * sin(phi), m["dist"] - sdist * cos(phi))
    angle = atan(
        cos(s["dec"]) * sin(s["ra"] - m["ra"]),
        sin(s["dec"]) * cos(m["dec"]) - cos(s["dec"]) * sin(m["dec"]) * cos(s["ra"] - m["ra"]),
    )
    return {
        "fraction": (1 + cos(inc)) / 2,
        "phase": 0.5 + 0.5 * inc * (-1 if angle < 0 else 1) / PI,
        "angle": angle,
    }
