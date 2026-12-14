"""app/suncalc.py must match SunCalc 2.1.4 (JavaScript) it was ported from.

The reference values in suncalc_ref.json were produced by running the original index.js.
Run: python -m pytest tests  (or: python tests/test_suncalc.py)
"""
import json
import math
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "app"))
import suncalc as S  # noqa: E402

CASES = json.loads((HERE / "suncalc_ref.json").read_text())["cases"]
ANGLE_TOL = 1e-7   # degrees (reference stored with 12 significant digits)
TIME_TOL_MS = 2    # JS Date keeps whole milliseconds


def angle_diff(a, b):
    d = abs(a - b) % 360
    return min(d, 360 - d)


def check_times(got, exp, where):
    assert set(got) == set(exp), f"{where}: keys {sorted(set(got) ^ set(exp))}"
    for k, v in exp.items():
        g = got[k]
        if isinstance(v, bool) or v is None:
            assert g == v, f"{where}.{k}: {g} != {v}"
        else:
            assert abs(S._ms(g) - v) <= TIME_TOL_MS, f"{where}.{k}: {S._ms(g)} != {v}"


def test_matches_javascript():
    for r in CASES:
        lat, lng, ms, off, h = r["lat"], r["lng"], r["ms"], r["off"], r["h"]
        where = f"lat={lat} lng={lng} ms={ms} off={off}"
        p = S.get_position(ms, lat, lng)
        assert abs(p["altitude"] - r["pos"]["altitude"]) < ANGLE_TOL, where
        assert angle_diff(p["azimuth"], r["pos"]["azimuth"]) < ANGLE_TOL, where
        m = S.get_moon_position(ms, lat, lng)
        assert abs(m["altitude"] - r["moon"]["altitude"]) < ANGLE_TOL, where
        assert angle_diff(m["azimuth"], r["moon"]["azimuth"]) < ANGLE_TOL, where
        assert abs(m["distance"] - r["moon"]["distance"]) < 1e-3, where
        il = S.get_moon_illumination(ms)
        assert abs(il["fraction"] - r["ill"]["fraction"]) < 1e-9, where
        ph = abs(il["phase"] - r["ill"]["phase"])
        assert min(ph, 1 - ph) < 1e-9, where
        check_times(S.get_times(ms, lat, lng, h, off), r["times"], where + " times")
        check_times(S.get_moon_times(ms, lat, lng, off), r["mtimes"], where + " moon times")


def test_bad_input_gives_no_events():
    nan = math.nan
    for args in ((0, nan, nan), (0, 48.85, nan), (nan, 48.85, 2.35), (0, 48.85, 2.35, nan), (0, math.inf, 2.35)):
        r = S.get_times(*args)
        for _angle, rise, set_ in S.TIMES:
            assert r[rise] is None and r[set_] is None, args


if __name__ == "__main__":
    test_matches_javascript()
    test_bad_input_gives_no_events()
    print(f"ok: {len(CASES)} cases")
