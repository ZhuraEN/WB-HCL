"""
Sun and moon positions, sun and moon times and moon illumination.

A line-for-line Python port of SunCalc 2.1.4 by Volodymyr Agafonkin
(https://github.com/mourner/suncalc, BSD 2-Clause License,
Copyright (c) 2026, Volodymyr Agafonkin; see LICENSE-suncalc).
Formulas from Jean Meeus, "Astronomical Algorithms".

As in SunCalc 2.x, angles are in degrees: azimuth is measured from north clockwise
(0 = N, 90 = E, 180 = S, 270 = W), altitudes are apparent (refraction-corrected).
Times are timezone-aware UTC datetimes; an event that does not happen is None.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

PI = math.pi
sin, cos, tan, asin, acos, sqrt = math.sin, math.cos, math.tan, math.asin, math.acos, math.sqrt
atan = math.atan2
rad = PI / 180

# date/time constants and conversions

DAY_MS = 1000 * 60 * 60 * 24
J1970 = 2440588
J2000 = 2451545
EARTH_RADIUS = 6378.14  # equatorial radius in km, for the Moon's topocentric parallax


def _floor(x: float) -> float:
    """math.floor that, like JavaScript, lets NaN and infinities through."""
    return math.floor(x) if math.isfinite(x) else x


def _round(x: float) -> float:
    """JavaScript Math.round: halves go up (Python's round() goes to even)."""
    return _floor(x + 0.5)


def _num(x: float) -> float:
    """JavaScript trig turns infinities into NaN; Python raises. Map them to NaN at the entry points."""
    return x if math.isfinite(x) else math.nan


def _abs(x: float) -> float:
    return -x if x < 0 else x


def _ms(date) -> float:
    if isinstance(date, (int, float)):
        return _num(float(date))
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return (date - _EPOCH) / timedelta(milliseconds=1)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _date(ms: float) -> datetime | None:
    if not math.isfinite(ms):
        return None  # JavaScript would give an Invalid Date
    return _EPOCH + timedelta(milliseconds=ms)  # also before 1970 (fromtimestamp fails there on Windows)


def from_julian(j: float) -> datetime | None:
    return _date((j + 0.5 - J1970) * DAY_MS)


def to_days(date) -> float:
    return _ms(date) / DAY_MS - 0.5 + J1970 - J2000


def delta_t(d: float) -> float:
    """ΔT = TT − UT in seconds (Espenak & Meeus polynomial fits, good ~1900–2150)."""
    y = 2000 + d / 365.2425
    if y < 1920:
        t = y - 1900
        return -2.79 + t * (1.494119 + t * (-0.0598939 + t * (0.0061966 - t * 0.000197)))
    if y < 1941:
        t = y - 1920
        return 21.20 + t * (0.84493 + t * (-0.076100 + t * 0.0020936))
    if y < 1961:
        t = y - 1950
        return 29.07 + t * (0.407 + t * (-1 / 233 + t / 2547))
    if y < 1986:
        t = y - 1975
        return 45.45 + t * (1.067 + t * (-1 / 260 - t / 718))
    if y < 2005:
        t = y - 2000
        return 63.86 + t * (0.3345 + t * (-0.060374 + t * (0.0017275 + t * (0.000651814 + t * 0.00002373599))))
    if y < 2050:
        t = y - 2000
        return 62.92 + t * (0.32217 + t * 0.005589)
    t = (y - 1820) / 100
    return -20 + 32 * t * t - 0.5628 * (2150 - y)


def to_days_tt(d: float) -> float:
    return d + delta_t(d) / 86400


# general calculations for position

def azimuth(H: float, phi: float, dec: float) -> float:
    """North-based clockwise azimuth in degrees."""
    return math.fmod(atan(sin(H), cos(H) * sin(phi) - tan(dec) * cos(phi)) / rad + 540, 360)


def altitude(H: float, phi: float, dec: float) -> float:
    return asin(sin(phi) * sin(dec) + cos(phi) * cos(dec) * cos(H))


def sidereal_time(d: float, lw: float) -> float:
    """Greenwich mean sidereal time, Meeus 12.4 (linear term)."""
    return rad * (280.46061837 + 360.98564736629 * d) - lw


def astro_refraction(h: float) -> float:
    if h < 0:
        h = 0  # formula valid for positive altitudes only
    # Meeus 16.4 folded into radians
    return 0.0002967 / tan(h + 0.00312536 / (h + 0.08901179))


# general sun calculations

def sun_coords(d: float) -> dict:
    """Sun's apparent equatorial coordinates, Meeus ch. 25. d = days since J2000 (TT)."""
    t = d / 36525
    L0 = rad * (280.46646 + t * (36000.76983 + t * 0.0003032))
    M = rad * (357.52911 + t * (35999.05029 - t * 0.0001537))
    sinM = sin(M)
    cosM = cos(M)
    C = rad * ((1.914602 - t * (0.004817 + t * 0.000014)) * sinM +
               (0.019993 - 0.000101 * t) * 2 * sinM * cosM + 0.000289 * sinM * (3 - 4 * sinM * sinM))
    Om = rad * (125.04 - 1934.136 * t)
    L = L0 + C - rad * (0.00569 + 0.00478 * sin(Om))
    e = rad * (23.439291 - t * (0.0130042 + t * (0.00000016 - t * 0.000000504))) + rad * 0.00256 * cos(Om)
    return {
        "ra": atan(cos(e) * sin(L), cos(L)),
        "dec": asin(sin(e) * sin(L)),
        "lon": L,
    }


def get_position(date, lat: float, lng: float) -> dict:
    """Sun azimuth (degrees from north) and apparent altitude (degrees)."""
    lat, lng = _num(lat), _num(lng)
    lw = rad * -lng
    phi = rad * lat
    d = to_days(date)
    c = sun_coords(to_days_tt(d))
    H = sidereal_time(d, lw) - c["ra"]
    h = altitude(H, phi, c["dec"])
    # Refraction lifts only what is above the horizon. SunCalc applies its 0.48° horizon value at
    # any depth (-8.5° became -8.0°), which disagrees with the twilight times computed geometrically
    # (dawn = -6°). Below the horizon it fades out over the first degree, so the altitude stays
    # continuous and deep twilight is geometric, as in NOAA's solar calculator.
    fade = 1.0 if h >= 0 else max(0.0, 1.0 + (h / rad))
    return {
        "azimuth": azimuth(H, phi, c["dec"]),
        "altitude": (h + astro_refraction(h) * fade) / rad,
    }


# sun times configuration (angle, morning name, evening name)
TIMES = [
    [-0.833, "sunrise", "sunset"],
    [-0.3, "sunriseEnd", "sunsetStart"],
    [-6, "dawn", "dusk"],
    [-12, "nauticalDawn", "nauticalDusk"],
    [-18, "nightEnd", "night"],
    [6, "goldenHourEnd", "goldenHour"],
]


def add_time(angle: float, rise_name: str, set_name: str) -> None:
    TIMES.append([angle, rise_name, set_name])


J0 = 0.0009
NAN = float("nan")


def observer_angle(height: float) -> float:
    return -2.076 * sqrt(height) / 60


def wrap_pi(a: float) -> float:
    return a - 2 * PI * _round(a / (2 * PI))


def solar_transit(dt: float, lw: float) -> float:
    for _ in range(3):
        H = wrap_pi(sidereal_time(dt, lw) - sun_coords(to_days_tt(dt))["ra"])
        dt -= H / (2 * PI)
    return dt


def get_set_j(h0, a, b, sa, sb, dt, lw, phi, decT) -> float:
    """Time the Sun reaches altitude h0 within the half day [a, b]; NaN if it does not."""
    s0 = sin(h0)
    rising = sa < sb
    if not ((sa - s0) * (sb - s0) <= 0):
        return NAN
    cosH0 = (s0 - sin(phi) * sin(decT)) / (cos(phi) * cos(decT))
    H0 = PI if cosH0 <= -1 else 0 if cosH0 >= 1 else acos(cosH0)
    d = dt + (-H0 if rising else H0) / (2 * PI)
    dx = b - a
    while True:
        c = sun_coords(to_days_tt(d))
        H = sidereal_time(d, lw) - c["ra"]
        k = cos(phi) * cos(c["dec"])
        f = sin(phi) * sin(c["dec"]) + k * cos(H) - s0
        if (f < 0) == rising:
            a = d
        else:
            b = d
        den = 2 * PI * k * sin(H)
        step = f / den if den != 0 else math.copysign(math.inf, f) if f != 0 else NAN  # as JS division
        if d + step > a and d + step < b and _abs(step) <= _abs(dx) / 2:
            dx = step
            d += step
            if _abs(step) < 1e-5:
                return d
        else:
            dx = (b - a) / 2
            d = a + dx
            if b - a < 1e-8:
                return d


def civil_midnight(date, utc_offset: float) -> float:
    off_ms = utc_offset * 60000
    return _floor((_ms(date) + off_ms) / DAY_MS) * DAY_MS - off_ms


def solar_day_transit(date, lw: float, utc_offset=None) -> float:
    anchor = _ms(date) if utc_offset is None else civil_midnight(date, utc_offset) + DAY_MS / 2
    lon = J0 + lw / (2 * PI)
    return solar_transit(_round(to_days(anchor) - lon) + lon, lw)


def _in(j: float, start: float, end: float) -> bool:
    return j == j and start <= j < end  # j == j: not NaN


def get_times(date, lat: float, lng: float, height: float = 0, utc_offset=None) -> dict:
    """Sun times for the solar day containing date, or for the civil day when utc_offset
    (minutes ahead of UTC) is given. Events that do not happen are None."""
    lat, lng, height = _num(lat), _num(lng), _num(height)
    if utc_offset is not None:
        utc_offset = _num(utc_offset)
    lw = rad * -lng
    phi = rad * lat
    dh = observer_angle(height)
    dt = solar_day_transit(date, lw, utc_offset)
    dec = sun_coords(to_days_tt(dt))["dec"]

    sNoon = cos(phi - dec)
    sNadir1 = -cos(phi + sun_coords(to_days_tt(dt - 0.5))["dec"])
    sNadir2 = -cos(phi + sun_coords(to_days_tt(dt + 0.5))["dec"])

    start = dt - 0.5 if utc_offset is None else to_days(civil_midnight(date, utc_offset))
    end = start + 1
    prev = start < dt - 0.5
    nxt = end > dt + 0.5
    dt2 = solar_transit(dt - 1, lw) if prev else solar_transit(dt + 1, lw) if nxt else dt
    dec2 = dec if dt2 == dt else sun_coords(to_days_tt(dt2))["dec"]
    sNoon2 = cos(phi - dec2)

    result = {
        "solarNoon": from_julian(dt + J2000),
        "nadir": from_julian((dt2 if nxt and dt2 - 0.5 < end else dt) - 0.5 + J2000),
    }

    for angle, rise_name, set_name in TIMES:
        h0 = (angle + dh) * rad
        jrise = get_set_j(h0, dt - 0.5, dt, sNadir1, sNoon, dt, lw, phi, dec)
        jset = get_set_j(h0, dt, dt + 0.5, sNoon, sNadir2, dt, lw, phi, dec)
        if nxt and not (jrise >= start):
            jrise = get_set_j(h0, dt + 0.5, dt2, sNadir2, sNoon2, dt2, lw, phi, dec2)
        if prev and not (jset < end):
            jset = get_set_j(h0, dt2, dt - 0.5, sNoon2, sNadir1, dt2, lw, phi, dec2)
        result[rise_name] = from_julian(jrise + J2000) if _in(jrise, start, end) else None
        result[set_name] = from_julian(jset + J2000) if _in(jset, start, end) else None

    if result["sunrise"] is None and result["sunset"] is None:
        noon_alt = altitude(0, phi, dec)
        rise_set_alt = (TIMES[0][0] + dh) * rad
        result["alwaysUp"] = noon_alt > rise_set_alt
        result["alwaysDown"] = noon_alt <= rise_set_alt

    return result


# moon calculations, based on Meeus ch. 47 (truncated ELP-2000/82 series)

def nutation_obliquity(t: float) -> dict:
    om = rad * (125.04452 - 1934.136261 * t)
    ls = rad * (280.4665 + 36000.7698 * t)
    lm = rad * (218.3165 + 481267.8813 * t)
    dpsi = (-17.20 * sin(om) - 1.32 * sin(2 * ls) - 0.23 * sin(2 * lm) + 0.21 * sin(2 * om)) / 3600
    deps = (9.20 * cos(om) + 0.57 * cos(2 * ls) + 0.10 * cos(2 * lm) - 0.09 * cos(2 * om)) / 3600
    eps0 = 23.439291 - t * (0.0130042 + t * (0.00000016 - t * 0.000000504))
    return {"dpsi": dpsi, "eps": rad * (eps0 + deps)}


# Meeus table 47.A: D, M, M', F, Σl (×1e-6 deg), Σr (×1e-3 km)
MOON_LON = (
    0, 0, 1, 0, 6288774, -20905355,
    2, 0, -1, 0, 1274027, -3699111,
    2, 0, 0, 0, 658314, -2955968,
    0, 0, 2, 0, 213618, -569925,
    0, 1, 0, 0, -185116, 48888,
    0, 0, 0, 2, -114332, -3149,
    2, 0, -2, 0, 58793, 246158,
    2, -1, -1, 0, 57066, -152138,
    2, 0, 1, 0, 53322, -170733,
    2, -1, 0, 0, 45758, -204586,
    0, 1, -1, 0, -40923, -129620,
    1, 0, 0, 0, -34720, 108743,
    0, 1, 1, 0, -30383, 104755,
    2, 0, 0, -2, 15327, 10321,
    0, 0, 1, 2, -12528, 0,
    0, 0, 1, -2, 10980, 79661,
    4, 0, -1, 0, 10675, -34782,
    0, 0, 3, 0, 10034, -23210,
    4, 0, -2, 0, 8548, -21636,
    2, 1, -1, 0, -7888, 24208,
    2, 1, 0, 0, -6766, 30824,
    1, 0, -1, 0, -5163, -8379,
    1, 1, 0, 0, 4987, -16675,
    2, -1, 1, 0, 4036, -12831,
    2, 0, 2, 0, 3994, -10445,
    4, 0, 0, 0, 3861, -11650,
    2, 0, -3, 0, 3665, 14403,
    0, 1, -2, 0, -2689, -7003,
    2, 0, -1, 2, -2602, 0,
    2, -1, -2, 0, 2390, 10056,
    1, 0, 1, 0, -2348, 6322,
    2, -2, 0, 0, 2236, -9884,
    0, 1, 2, 0, -2120, 5751,
    0, 2, 0, 0, -2069, 0,
    2, -2, -1, 0, 2048, -4950,
    2, 0, 1, -2, -1773, 4130,
    2, 0, 0, 2, -1595, 0,
    4, -1, -1, 0, 1215, -3958,
    0, 0, 2, 2, -1110, 0,
    3, 0, -1, 0, -892, 3258,
    2, 1, 1, 0, -810, 2616,
    4, -1, -2, 0, 759, -1897,
    0, 2, -1, 0, -713, -2117,
    2, 2, -1, 0, -700, 2354,
    2, 1, -2, 0, 691, 0,
    2, -1, 0, -2, 596, 0,
    4, 0, 1, 0, 549, -1423,
    0, 0, 4, 0, 537, -1117,
    4, -1, 0, 0, 520, -1571,
    1, 0, -2, 0, -487, -1739,
    2, 1, 0, -2, -399, 0,
    0, 0, 2, -2, -381, -4421,
    1, 1, 1, 0, 351, 0,
    3, 0, -2, 0, -340, 0,
    4, 0, -3, 0, 330, 0,
    2, -1, 2, 0, 327, 0,
    0, 2, 1, 0, -323, 1165,
    1, 1, -1, 0, 299, 0,
    2, 0, 3, 0, 294, 0,
    2, 0, -1, -2, 0, 8752,
)

# Meeus table 47.B: D, M, M', F, Σb (×1e-6 deg)
MOON_LAT = (
    0, 0, 0, 1, 5128122,
    0, 0, 1, 1, 280602,
    0, 0, 1, -1, 277693,
    2, 0, 0, -1, 173237,
    2, 0, -1, 1, 55413,
    2, 0, -1, -1, 46271,
    2, 0, 0, 1, 32573,
    0, 0, 2, 1, 17198,
    2, 0, 1, -1, 9266,
    0, 0, 2, -1, 8822,
    2, -1, 0, -1, 8216,
    2, 0, -2, -1, 4324,
    2, 0, 1, 1, 4200,
    2, 1, 0, -1, -3359,
    2, -1, -1, 1, 2463,
    2, -1, 0, 1, 2211,
    2, -1, -1, -1, 2065,
    0, 1, -1, -1, -1870,
    4, 0, -1, -1, 1828,
    0, 1, 0, 1, -1794,
    0, 0, 0, 3, -1749,
    0, 1, -1, 1, -1565,
    1, 0, 0, 1, -1491,
    0, 1, 1, 1, -1475,
    0, 1, 1, -1, -1410,
    0, 1, 0, -1, -1344,
    1, 0, 0, -1, -1335,
    0, 0, 3, 1, 1107,
    4, 0, 0, -1, 1021,
    4, 0, -1, 1, 833,
    0, 0, 1, -3, 777,
    4, 0, -2, 1, 671,
    2, 0, 0, -3, 607,
    2, 0, 2, -1, 596,
    2, -1, 1, -1, 491,
    2, 0, -2, 1, -451,
    0, 0, 3, -1, 439,
    2, 0, 2, 1, 422,
    2, 0, -3, -1, 421,
    2, 1, -1, 1, -366,
    2, 1, 0, 1, -351,
    4, 0, 0, 1, 331,
    2, -1, 1, 1, 315,
    2, -2, 0, -1, 302,
    0, 0, 1, 3, -283,
    2, 1, 1, -1, -229,
    1, 1, 0, -1, 223,
    1, 1, 0, 1, 223,
    0, 1, -2, -1, -220,
    2, 1, -1, -1, -220,
    1, 0, 1, 1, -185,
    2, -1, -2, -1, 181,
    0, 1, 2, 1, -177,
    4, 0, -2, -1, 176,
    4, -1, -1, -1, 166,
    1, 0, 1, -1, -164,
    4, 0, 1, -1, 132,
    1, 0, -1, -1, -119,
    4, -1, 0, -1, 115,
    2, -2, 0, 1, 107,
)


def moon_coords(d: float) -> dict:
    """Geocentric apparent equatorial coordinates of the Moon, Meeus ch. 47. d = days since J2000 (TT)."""
    t = d / 36525
    Lp = 218.3164477 + t * (481267.88123421 + t * (-0.0015786 + t * (1 / 538841 - t / 65194000)))
    D = 297.8501921 + t * (445267.1114034 + t * (-0.0018819 + t * (1 / 545868 - t / 113065000)))
    M = 357.5291092 + t * (35999.0502909 + t * (-0.0001536 + t / 24490000))
    Mp = 134.9633964 + t * (477198.8675055 + t * (0.0087414 + t * (1 / 69699 - t / 14712000)))
    F = 93.2720950 + t * (483202.0175233 + t * (-0.0036539 + t * (-1 / 3526000 + t / 863310000)))
    A1 = 119.75 + 131.849 * t
    A2 = 53.09 + 479264.290 * t
    A3 = 313.45 + 481266.484 * t
    E = 1 - t * (0.002516 + t * 0.0000074)

    Dr, Mr, Mpr, Fr = rad * D, rad * M, rad * Mp, rad * F
    sl = sr = sb = 0.0
    for i in range(0, len(MOON_LON), 6):
        m = MOON_LON[i + 1]
        arg = MOON_LON[i] * Dr + m * Mr + MOON_LON[i + 2] * Mpr + MOON_LON[i + 3] * Fr
        f = E if m in (1, -1) else E * E if m in (2, -2) else 1
        sl += MOON_LON[i + 4] * f * sin(arg)
        sr += MOON_LON[i + 5] * f * cos(arg)
    for i in range(0, len(MOON_LAT), 5):
        m = MOON_LAT[i + 1]
        arg = MOON_LAT[i] * Dr + m * Mr + MOON_LAT[i + 2] * Mpr + MOON_LAT[i + 3] * Fr
        f = E if m in (1, -1) else E * E if m in (2, -2) else 1
        sb += MOON_LAT[i + 4] * f * sin(arg)

    A1r, Lpr = rad * A1, rad * Lp
    sl += 3958 * sin(A1r) + 1962 * sin(Lpr - Fr) + 318 * sin(rad * A2)
    sb += (-2235 * sin(Lpr) + 382 * sin(rad * A3) + 175 * sin(A1r - Fr) + 175 * sin(A1r + Fr) +
           127 * sin(Lpr - Mpr) - 115 * sin(Lpr + Mpr))

    no = nutation_obliquity(t)
    dpsi, eps = no["dpsi"], no["eps"]
    l = rad * (Lp + sl / 1e6 + dpsi)  # noqa: E741  apparent ecliptic longitude
    b = rad * (sb / 1e6)
    return {
        "ra": atan(sin(l) * cos(eps) - tan(b) * sin(eps), cos(l)),
        "dec": asin(sin(b) * cos(eps) + cos(b) * sin(eps) * sin(l)),
        "dist": 385000.56 + sr / 1000,
        "lon": l,
    }


def get_moon_position(date, lat: float, lng: float) -> dict:
    """Moon azimuth and apparent altitude (degrees), distance (km), parallactic angle (degrees)."""
    lat, lng = _num(lat), _num(lng)
    lw = rad * -lng
    phi = rad * lat
    d = to_days(date)
    c = moon_coords(to_days_tt(d))
    H = sidereal_time(d, lw) - c["ra"]
    h_geo = altitude(H, phi, c["dec"])
    h = h_geo - asin(EARTH_RADIUS / c["dist"] * cos(h_geo))
    pa = atan(sin(H), tan(phi) * cos(c["dec"]) - sin(c["dec"]) * cos(H))
    return {
        "azimuth": azimuth(H, phi, c["dec"]),
        "altitude": (h + astro_refraction(h)) / rad,
        "distance": c["dist"],
        "parallacticAngle": pa / rad,
    }


def get_moon_illumination(date=None) -> dict:
    """fraction 0..1, phase 0..1 (0 new, 0.25 first quarter, 0.5 full, 0.75 last quarter),
    angle of the bright limb (degrees), waxing."""
    if date is None:
        date = datetime.now(timezone.utc)
    d = to_days_tt(to_days(date))
    s = sun_coords(d)
    m = moon_coords(d)
    sdist = 149598000
    phi = acos(sin(s["dec"]) * sin(m["dec"]) + cos(s["dec"]) * cos(m["dec"]) * cos(s["ra"] - m["ra"]))
    inc = atan(sdist * sin(phi), m["dist"] - sdist * cos(phi))
    angle = atan(cos(s["dec"]) * sin(s["ra"] - m["ra"]), sin(s["dec"]) * cos(m["dec"]) -
                 cos(s["dec"]) * sin(m["dec"]) * cos(s["ra"] - m["ra"]))
    phase = math.fmod(math.fmod((m["lon"] - s["lon"]) / (2 * PI), 1) + 1, 1)
    return {
        "fraction": (1 + cos(inc)) / 2,
        "phase": phase,
        "angle": angle / rad,
        "waxing": phase < 0.5,
    }


def _hours_later(ms: float, h: float) -> float:
    return ms + h * DAY_MS / 24


def moon_height(ms: float, lat: float, lng: float) -> float:
    """Height of the moon's upper limb above the rise/set horizon, degrees."""
    p = get_moon_position(ms, lat, lng)
    return p["altitude"] + 0.2725 * asin(EARTH_RADIUS / p["distance"]) / rad + 0.09


def refine_moon_cross(t_ms: float, lat: float, lng: float) -> float:
    for _ in range(2):
        h = moon_height(t_ms, lat, lng)
        dh = (moon_height(t_ms + 30000, lat, lng) - moon_height(t_ms - 30000, lat, lng)) / 60000
        t_ms -= h / dh
    return t_ms


def moon_hour_angle(t: float, lw: float) -> float:
    d = to_days(t)
    return sidereal_time(d, lw) - moon_coords(to_days_tt(d))["ra"]


def moon_transit(t0: float, lw: float, H0: float):
    rate = 2 * PI * 0.96614 / DAY_MS
    a = H0 - moon_hour_angle(t0, lw)
    t = t0 + (a - 2 * PI * _floor(a / (2 * PI))) / rate
    for _ in range(2):
        t -= wrap_pi(moon_hour_angle(t, lw) - H0) / rate
    return t if t < t0 + DAY_MS else None


def get_moon_times(date, lat: float, lng: float, utc_offset=None) -> dict:
    """Moon rise/set (upper limb) and meridian transits for the same day get_times resolves."""
    lat, lng = _num(lat), _num(lng)
    if utc_offset is not None:
        utc_offset = _num(utc_offset)
    t = (_ms(from_julian(solar_day_transit(date, rad * -lng) + J2000 - 0.5)) if utc_offset is None
         else civil_midnight(date, utc_offset))

    h0 = moon_height(t, lat, lng)
    rise = set_ = None
    h_max = h0
    for i in range(1, 25, 2):
        h1 = moon_height(_hours_later(t, i), lat, lng)
        h2 = moon_height(_hours_later(t, i + 1), lat, lng)
        h_max = max(h_max, h1, h2)
        a = (h0 + h2) / 2 - h1
        b = (h2 - h0) / 2
        xe = -b / (2 * a) if a else math.copysign(math.inf, -b) if b else NAN
        d = b * b - 4 * a * h1
        roots, x1, x2 = 0, 0.0, 0.0
        ye = (a * xe + b) * xe + h1
        if d >= 0:
            dx = sqrt(d) / (_abs(a) * 2) if a else math.inf
            x1 = xe - dx
            x2 = xe + dx
            if _abs(x1) <= 1:
                roots += 1
            if _abs(x2) <= 1:
                roots += 1
            if x1 < -1:
                x1 = x2
        if roots == 1:
            if h0 < 0:
                rise = i + x1
            else:
                set_ = i + x1
        elif roots == 2:
            rise = i + (x2 if ye < 0 else x1)
            set_ = i + (x1 if ye < 0 else x2)
        if rise is not None and set_ is not None:
            break
        h0 = h2

    result = {}
    if rise is not None:
        result["rise"] = _date(refine_moon_cross(_hours_later(t, rise), lat, lng))
    if set_ is not None:
        result["set"] = _date(refine_moon_cross(_hours_later(t, set_), lat, lng))
    lw = rad * -lng
    transit = moon_transit(t, lw, 0)
    lower = moon_transit(t, lw, PI)
    if transit is not None:
        result["transit"] = _date(transit)
    if lower is not None:
        result["lowerTransit"] = _date(lower)
    if rise is None and set_ is None:
        result["alwaysUp"] = h_max > 0
        result["alwaysDown"] = h_max <= 0
    return result
