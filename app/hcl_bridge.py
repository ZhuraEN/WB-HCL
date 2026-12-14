"""
wb-hcl: Human Centric Lighting + astronomical data for Wiren Board.

One daemon = MQTT service + a web UI in the homeui "Интеграции" menu (homeui gate).

* Publishes the virtual device `suncalc` (sun/moon times and positions, part of the
  day) - a drop-in replacement for the classic wb-rules `suncalc` virtual device:
  same control ids, types and order, so existing rules keep working.
* Computes the HCL colour temperature from the sun altitude and sends it to the
  lamps chosen in the UI, each clamped to its own limits.
* Watches every controlled lamp. If anybody else changes its colour temperature
  (web UI, voice assistant, another rule, a wall panel, a group command) the lamp
  goes to "manual" and HCL leaves it alone until the lamp is switched off; then it
  is automatic again. Manual mode can also be cleared from the UI or MQTT.
* Publishes the virtual device `hcl`: on/off switch for HCL, the current colour
  temperature and an "auto" switch per lamp.

Lamps are found automatically: any MQTT device with a writable colour temperature
control (units K or mired). Nothing in here is specific to one installation.
"""
from __future__ import annotations

import argparse
import asyncio
import bisect
import json
import logging
import math
import os
import pathlib
import re
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

import aiomqtt
from aiohttp import web

try:
    from zoneinfo import ZoneInfo, available_timezones
except ImportError:  # pragma: no cover - Python < 3.9
    sys.exit("wb-hcl needs Python 3.9 or newer")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import suncalc  # noqa: E402
import features  # noqa: E402

VERSION = "1.3.0"

APP_DIR = pathlib.Path(__file__).resolve().parent
DATA_DIR = pathlib.Path(os.environ.get("WB_HCL_DATA", APP_DIR.parent))
CONFIG_PATH = DATA_DIR / "config.json"
STATE_PATH = DATA_DIR / "state.json"
UI_PATH = APP_DIR / "ui.html"
HISTORY_PATH = pathlib.Path(os.environ.get("WB_HCL_RUNTIME", "/run/wb-hcl")) / "history.json"

MQTT_HOST = os.environ.get("WB_HCL_MQTT_HOST", "localhost")
MQTT_PORT = int(os.environ.get("WB_HCL_MQTT_PORT", "1883"))
# Wiren Board services talk to the broker over this unix socket. TCP 1883 is the external
# listener: its ACL denies /rpc/#, so MQTT-RPC to wb-mqtt-dali only works over the socket.
MQTT_SOCKET = os.environ.get("WB_HCL_MQTT_SOCKET", "/var/run/mosquitto/mosquitto.sock")


def mqtt_args() -> dict:
    if MQTT_SOCKET and "WB_HCL_MQTT_HOST" not in os.environ and os.path.exists(MQTT_SOCKET):
        return {"hostname": MQTT_SOCKET, "transport": "unix"}
    return {"hostname": MQTT_HOST, "port": MQTT_PORT}
WEB_HOST = os.environ.get("WB_HCL_HOST", "127.0.0.1")
WEB_PORT = int(os.environ.get("WB_HCL_PORT", "7099"))

DRIVER = "wb-hcl"
HCL_DEV = "hcl"
SUN_DEV = "suncalc"
OWN_DEVICES = {HCL_DEV, SUN_DEV}

SUN_PERIOD_S = 60          # suncalc device refresh, same as the classic rule
MQTT_RECONNECT_S = 5
STARTUP_SETTLE_S = 3       # wait for retained topics before the first send
ECHO_TTL_S = 5             # our own /on commands come back to us; ignore them for this long
TOL_MIRED = 4              # readback tolerance (DALI stores mirek as an integer)
TOL_K = 20
DALI_RPC = "/rpc/v1/wb-mqtt-dali/Editor"
DB_RPC = "/rpc/v1/db_logger/history"
# DALI "Fade Time" setting (0…15) in seconds, as wb-mqtt-dali lists it
DALI_FADE_S = [0, 0.7, 1.0, 1.4, 2.0, 2.8, 4.0, 5.7, 8.0, 11.3, 16.0, 22.6, 32.0, 45.3, 64.0, 90.5]   # wb-mqtt-db: Wiren Board's own value history
RPC_TIMEOUT_S = 20
DALI_REFRESH_DELAY_S = 10  # batch the meta updates of a bus rescan into one RPC pass
MASK_2BYTES = 0xFFFF       # DALI "value not set"
# DALI DT8: the driver follows a colour write with ACTIVATE, which stops a running
# brightness fade. So no colour command goes out while the lamp is changing brightness:
# after a power or level change we wait until it has been quiet this long.
SETTLE_S = 4

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("wb-hcl")


def system_timezone() -> str:
    try:
        link = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in link:
            return link.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    try:
        return pathlib.Path("/etc/timezone").read_text().strip() or "UTC"
    except OSError:
        return "UTC"


DEFAULT_CONFIG = {
    "location": {"latitude": None, "longitude": None, "timezone": None},
    "hcl": {
        "enabled": True,
        "interval_s": 60,
        "night_k": 2200,
        "horizon_k": 3500,
        "max_k": 6500,
        "dawn_angle": -6.0,
        "horizon_angle": 0.0,
        "max_angle": 60.0,
        "smooth": 0.15,
        "step_k": 10,
        "send_when_off": True,
        "grace_s": 10,
    },
    "lamps": {},
    "publish_suncalc": True,
    "alarms": [],         # biodynamic alarm: sunrise in the room
    "nightlights": [],    # courtesy night light on motion
    "outdoor": {"control": None, "dark_lux": 10, "bright_lux": 400},
}


def deep_merge(base: dict, extra: dict) -> dict:
    out = json.loads(json.dumps(base))
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k != "lamps":
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def atomic_write(path: pathlib.Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def ru(text: str) -> dict:
    return {"en": text, "ru": text}


def safe_id(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", s)


def mired_diff(a: float, b: float) -> float:
    return abs(1e6 / max(a, 1) - 1e6 / max(b, 1))


def close_enough(a: float, b: float) -> bool:
    return mired_diff(a, b) <= TOL_MIRED or abs(a - b) <= TOL_K


def parse_num(payload: str) -> float | None:
    try:
        v = float(payload)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# ---- HCL curve (mirrored in ui.html for the live preview) --------------------

def curve_k(alt: float, c: dict) -> float:
    """Target colour temperature for a sun altitude (degrees), no smoothing."""
    if alt < c["dawn_angle"]:
        return c["night_k"]
    if alt < c["horizon_angle"]:
        return c["night_k"] + (c["horizon_k"] - c["night_k"]) * \
            (alt - c["dawn_angle"]) / (c["horizon_angle"] - c["dawn_angle"])
    if alt < c["max_angle"]:
        return c["horizon_k"] + (c["max_k"] - c["horizon_k"]) * \
            (alt - c["horizon_angle"]) / (c["max_angle"] - c["horizon_angle"])
    return c["max_k"]


# ---- MQTT device registry (what exists on the broker) ------------------------

CCT_NAME = re.compile(r"colou?r_?temp|(^|_)cct($|_)|kelvin|mired", re.I)
STEP_NAME = re.compile(r"warmer|cooler|colou?r_?temp\w*_step|step_\w*colou?r_?temp", re.I)
POWER_NAMES = ("on_off", "state", "on", "power", "switch", "light", "onoff", "enabled")
LEVEL_NAMES = ("actual_level", "current_level", "brightness", "level", "dimmer", "wanted_level")


class Registry:
    def __init__(self):
        self.devices: dict[str, dict] = {}   # id -> {"title", "controls": {name: meta}, "values": {name: str}}

    def dev(self, dev_id: str) -> dict:
        return self.devices.setdefault(dev_id, {"title": None, "controls": {}, "values": {}})

    def title(self, dev_id: str) -> str:
        d = self.devices.get(dev_id) or {}
        return d.get("title") or dev_id

    def set_device_meta(self, dev_id: str, payload: str) -> None:
        d = self.dev(dev_id)
        try:
            m = json.loads(payload) if payload else {}
        except ValueError:
            return
        if isinstance(m, dict) and m.get("driver"):
            d["driver"] = m["driver"]
        t = m.get("title") if isinstance(m, dict) else None
        if isinstance(t, dict):
            d["title"] = t.get("ru") or t.get("en") or d["title"]
        elif isinstance(t, str) and t:
            d["title"] = t

    def set_device_name(self, dev_id: str, payload: str) -> None:
        d = self.dev(dev_id)
        if payload and not d.get("title"):
            d["title"] = payload

    def set_control_meta(self, dev_id: str, ctl: str, payload: str) -> None:
        d = self.dev(dev_id)
        if not payload:
            d["controls"].pop(ctl, None)
            return
        try:
            m = json.loads(payload)
        except ValueError:
            return
        if isinstance(m, dict):
            d["controls"].setdefault(ctl, {}).update(m)

    def set_control_meta_field(self, dev_id: str, ctl: str, field: str, payload: str) -> None:
        # Old-style meta (one retained topic per field), kept for older WB firmware.
        d = self.dev(dev_id)
        if not payload:
            return
        meta = d["controls"].setdefault(ctl, {})
        if field in meta:
            return  # JSON meta wins
        if field in ("min", "max", "order", "precision"):
            v = parse_num(payload)
            if v is not None:
                meta[field] = v
        elif field == "readonly":
            meta[field] = payload in ("1", "true")
        elif field in ("type", "units"):
            meta[field] = payload

    def set_value(self, dev_id: str, ctl: str, payload: str) -> None:
        self.dev(dev_id)["values"][ctl] = payload


def is_writable(meta: dict) -> bool:
    ro = meta.get("readonly")
    if ro in (True, 1, "1", "true"):
        return False
    t = meta.get("type")
    if t in ("pushbutton", "text", "alarm"):
        return False
    if t in ("value", "temperature", "rel_humidity", "voltage", "power", "power_consumption") and ro is None:
        return False  # WB convention: these types are read-only unless stated otherwise
    return True


def cct_scale(name: str, meta: dict) -> str | None:
    units = str(meta.get("units") or "").strip().lower()
    if units in ("mired", "mireds", "mirek"):
        return "mired"
    if units == "k":
        return "K"
    if CCT_NAME.search(name) and units not in ("%", "deg", "°c", "c", "°"):
        return "mired" if "mired" in name.lower() or "mirek" in name.lower() else "K"
    return None


def round_kelvin(k: float) -> int:
    """The roundest kelvin value the lamp stores as the same integer mirek.

    DALI DT8 keeps colour temperature in whole mirek, so 1800 K becomes 556 mirek and is
    reported back as 1798 K. Any value in that mirek's band is the same setting for the lamp.
    """
    m = round(1e6 / k)
    if m <= 1:
        return int(round(k))
    lo, hi = 1e6 / (m + 0.5), 1e6 / (m - 0.5)
    for step in (100, 50, 10):
        c = math.ceil(lo / step) * step
        if c < hi:
            return int(c)
    return int(round(k))


def describe_lamp(dev: dict) -> dict | None:
    """Work out how to drive a device as a CCT lamp; None if it is not one."""
    controls = dev.get("controls", {})
    set_ctl = read_ctl = None
    scale = None
    writable, readable = [], []
    for name, meta in controls.items():
        sc = cct_scale(name, meta)
        if not sc or meta.get("type") == "pushbutton":
            continue
        (writable if is_writable(meta) else readable).append((name, sc))
    if not writable:
        return None
    writable.sort(key=lambda x: (0 if re.match(r"(set|target|wanted)", x[0], re.I) else 1, x[0]))
    set_ctl, scale = writable[0]
    readable.sort(key=lambda x: (0 if re.match(r"(current|actual)", x[0], re.I) else 1, x[0]))
    if readable:
        read_ctl = readable[0][0]

    meta = controls[set_ctl]
    lo, hi = meta.get("min"), meta.get("max")
    if scale == "mired":
        hw_min = 1e6 / hi if hi else 1000
        hw_max = 1e6 / lo if lo else 10000
    else:
        hw_min = lo if lo else 1000
        hw_max = hi if hi else 10000

    if scale != "mired" and dev.get("driver") == "wb-mqtt-dali":
        hw_min, hw_max = round_kelvin(hw_min), round_kelvin(hw_max)

    power_ctl, power_kind = None, None
    for n in POWER_NAMES:
        if n in controls and controls[n].get("type") == "switch":
            power_ctl, power_kind = n, "switch"
            break
    if not power_ctl:
        for n in LEVEL_NAMES:
            if n in controls and controls[n].get("type") in ("value", "range", "dimmer"):
                power_ctl, power_kind = n, "level"
                break
    level_ctl = next((n for n in LEVEL_NAMES if n in controls
                      and controls[n].get("type") in ("value", "range", "dimmer")), None)
    steps = [n for n, m in controls.items() if m.get("type") == "pushbutton" and STEP_NAME.search(n)]
    return {
        "set_control": set_ctl, "read_control": read_ctl, "scale": scale,
        "hw_min": int(round(hw_min)), "hw_max": int(round(hw_max)),
        "power_control": power_ctl, "power_kind": power_kind, "level_control": level_ctl,
        "step_controls": steps,
    }


# ---- per-lamp runtime --------------------------------------------------------

class LampRT:
    def __init__(self):
        self.on: bool | None = None
        self.last_sent_k: float | None = None
        self.last_sent_at = 0.0
        self.grace_until = 0.0
        self.hold_until = 0.0      # brightness is changing: no colour command before this
        self.pending = False       # a colour command waits for hold_until
        self.level: str | None = None
        self.manual = False
        self.manual_reason = ""
        self.manual_at: float | None = None
        self.learned_min: float | None = None
        self.learned_max: float | None = None
        self.suspect: tuple[str, float] | None = None   # ("min"/"max", K): a limit seen once, not yet confirmed
        self.readback_k: float | None = None


# ---- the service -------------------------------------------------------------

class Service:
    def __init__(self):
        self.cfg = self.load_config()
        self.reg = Registry()
        self.rt: dict[str, LampRT] = {}
        self.mqtt: aiomqtt.Client | None = None
        self.stop = asyncio.Event()
        self.wake = asyncio.Event()
        self.wake_soon = asyncio.Event()   # a lamp's hold started: recompute the timer
        self.rpc_id = f"wb-hcl-{os.getpid()}"
        self.rpc_seq = 0
        self.rpc_wait: dict[int, asyncio.Future] = {}
        self.phys: dict[str, tuple[int, int]] = {}   # DALI lamp/group id -> physical K range
        self.dali_fade: dict[str, tuple[float, float]] = {}   # DALI lamp/group id -> (min, max) fade time, s
        self.dali_members: dict[str, frozenset] = {}   # DALI lamp/group/broadcast id -> lamps it reaches
        self.dali_task: asyncio.Task | None = None
        self.ready = False            # retained state has arrived after connecting
        self.echo: dict[str, list] = {}
        self.smooth_k: float | None = None
        self.target_k: float | None = None
        self.sun: dict = {}
        self.hcl_ctl_published: set[str] = set()
        self.hcl_ctl_titles: dict[str, str] = {}
        self.history: list = []       # [(epoch_s, K)] of what HCL computed, last 24 h, for the UI chart
        self.history_saved_at = 0.0
        self.lux_history: list = []   # [(epoch_s, lx)] from the outdoor sensor, last 24 h, if one is set
        self.OWN = OWN_DEVICES
        self.features = features.Features(self)
        self.load_state()
        self.load_history()

    # The chart history lives in RAM (/run is tmpfs): it survives a service restart,
    # costs no flash writes, and is simply rebuilt after a reboot.
    def load_history(self) -> None:
        try:
            data = json.loads(HISTORY_PATH.read_text())
            now = time.time()
            if isinstance(data, list):          # up to 1.3.0: the colour list only
                data = {"k": data}
            self.history = [(float(t), int(k)) for t, k in data.get("k", []) if now - float(t) <= 86400]
            self.lux_history = [(float(t), float(v)) for t, v in data.get("lux", []) if now - float(t) <= 86400]
        except (OSError, ValueError, TypeError, AttributeError):
            self.history, self.lux_history = [], []

    def save_history_later(self) -> None:
        now = time.monotonic()
        if now - self.history_saved_at < 300:
            return
        self.history_saved_at = now
        try:
            atomic_write(HISTORY_PATH, json.dumps({"k": self.history, "lux": self.lux_history}))
        except OSError:
            pass

    # -- persistence --
    def load_config(self) -> dict:
        data = {}
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except ValueError:
                log.error("config.json is not valid JSON, starting from defaults (file kept as .bad)")
                CONFIG_PATH.rename(CONFIG_PATH.with_suffix(".json.bad"))
        cfg = deep_merge(DEFAULT_CONFIG, data)
        if not cfg["location"].get("timezone"):
            cfg["location"]["timezone"] = system_timezone()
        return cfg

    def save_config(self) -> None:
        atomic_write(CONFIG_PATH, json.dumps(self.cfg, indent=2, ensure_ascii=False))

    def load_state(self) -> None:
        if not STATE_PATH.exists():
            return
        try:
            st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except ValueError:
            return
        for lamp_id, s in st.get("lamps", {}).items():
            rt = self.rt.setdefault(lamp_id, LampRT())
            rt.manual = bool(s.get("manual"))
            rt.manual_reason = s.get("reason", "")
            rt.manual_at = s.get("at")
            rt.learned_min = s.get("learned_min")
            rt.learned_max = s.get("learned_max")
        self.features.load(st.get("features") or {})

    def save_state(self) -> None:
        lamps = {}
        for lamp_id, rt in self.rt.items():
            if rt.manual or rt.learned_min or rt.learned_max:
                lamps[lamp_id] = {"manual": rt.manual, "reason": rt.manual_reason, "at": rt.manual_at,
                                  "learned_min": rt.learned_min, "learned_max": rt.learned_max}
        atomic_write(STATE_PATH, json.dumps({"lamps": lamps, "features": self.features.dump()},
                                            indent=2, ensure_ascii=False))

    # -- helpers --
    @property
    def hcl(self) -> dict:
        return self.cfg["hcl"]

    def located(self) -> bool:
        loc = self.cfg["location"]
        return loc.get("latitude") is not None and loc.get("longitude") is not None

    def tz(self):
        try:
            return ZoneInfo(self.cfg["location"].get("timezone") or "UTC")
        except Exception:
            return timezone.utc

    def lamp_cfg(self, lamp_id: str) -> dict | None:
        lc = self.cfg["lamps"].get(lamp_id)
        return lc if lc and lc.get("enabled") else None

    def lamp_info(self, lamp_id: str) -> dict | None:
        dev = self.reg.devices.get(lamp_id)
        return describe_lamp(dev) if dev else None

    def rt_of(self, lamp_id: str) -> LampRT:
        return self.rt.setdefault(lamp_id, LampRT())

    async def pub(self, topic: str, payload: str, retain: bool = True) -> None:
        client = self.mqtt
        if client is None:
            return
        try:
            await client.publish(topic, payload, retain=retain)
        except aiomqtt.MqttError:
            pass  # the supervisor reconnects and republishes everything

    # -- virtual devices --
    async def publish_device(self, dev_id: str, title: dict, controls: list) -> None:
        base = f"/devices/{dev_id}"
        await self.pub(f"{base}/meta/name", title["ru"])
        await self.pub(f"{base}/meta/driver", DRIVER)
        await self.pub(f"{base}/meta", json.dumps({"driver": DRIVER, "title": title}, ensure_ascii=False))
        for name, meta in controls:
            await self.publish_control(dev_id, name, meta)

    async def publish_control(self, dev_id: str, name: str, meta: dict) -> None:
        cbase = f"/devices/{dev_id}/controls/{name}"
        await self.pub(f"{cbase}/meta", json.dumps(meta, ensure_ascii=False))
        await self.pub(f"{cbase}/meta/type", meta["type"])
        await self.pub(f"{cbase}/meta/readonly", "1" if meta.get("readonly") else "0")
        await self.pub(f"{cbase}/meta/order", str(meta.get("order", 0)))
        if meta.get("units"):
            await self.pub(f"{cbase}/meta/units", meta["units"])

    async def clear_control(self, dev_id: str, name: str) -> None:
        cbase = f"/devices/{dev_id}/controls/{name}"
        for t in (cbase, f"{cbase}/meta", f"{cbase}/meta/type", f"{cbase}/meta/readonly",
                  f"{cbase}/meta/order", f"{cbase}/meta/units"):
            await self.pub(t, "")

    SUN_CONTROLS = [
        ("dawn", "text", "Рассвет", "Dawn", 1, None),
        ("sunrise", "text", "Начало восхода Солнца", "Sunrise", 2, None),
        ("sunriseEnd", "text", "Конец восхода Солнца", "Sunrise Ends", 3, None),
        ("solarNoon", "text", "Полдень", "Solar Noon", 4, None),
        ("sunsetStart", "text", "Начало заката Солнца", "Sunset Starts", 5, None),
        ("sunset", "text", "Полный закат Солнца", "Sunset", 6, None),
        ("dusk", "text", "Сумерки", "Dusk", 7, None),
        ("nauticalDawn", "text", "Навигационный рассвет", "Nautical Dawn", 9, None),
        ("nauticalDusk", "text", "Навигационные сумерки", "Nautical Dusk", 10, None),
        ("sunAltitude", "value", "Высота солнца", "Sun Altitude", 11, {"units": "°", "precision": 2}),
        ("sunAzimuth", "value", "Азимут солнца", "Sun Azimuth", 12, {"units": "°", "precision": 2}),
        ("moonPhase", "text", "Фаза луны", "Moon Phase", 13, None),
        ("moonIllumination", "value", "Освещённость луны", "Moon Illumination", 14,
         {"units": "%", "min": 0, "max": 100, "precision": 1}),
        ("moonAltitude", "value", "Высота луны", "Moon Altitude", 15, {"units": "°", "precision": 2}),
        ("moonAzimuth", "value", "Азимут луны", "Moon Azimuth", 16, {"units": "°", "precision": 2}),
        ("moonDistance", "value", "Расстояние до луны", "Moon Distance", 17, {"units": "км", "precision": 0}),
        ("dayPeriod", "text", "Время суток", "Day Period", 18, None),
        ("nightTime", "switch", "Ночь", "Night", 19, None),
        ("morningTime", "switch", "Утро", "Morning", 20, None),
        ("dayTime", "switch", "День", "Day", 21, None),
        ("eveningTime", "switch", "Вечер", "Evening", 22, None),
        ("goldenHourEnd", "text", "Конец утреннего золотого часа", "Golden Hour Ends", 23, None),
        ("goldenHour", "text", "Начало вечернего золотого часа", "Golden Hour", 24, None),
        ("moonrise", "text", "Восход луны", "Moonrise", 25, None),
        ("moonset", "text", "Заход луны", "Moonset", 26, None),
        ("moonWaxing", "switch", "Луна растёт", "Moon Waxing", 27, None),
    ]

    async def publish_sun_device(self) -> None:
        controls = []
        for name, typ, t_ru, t_en, order, extra in self.SUN_CONTROLS:
            meta = {"type": typ, "readonly": True, "order": order, "title": {"en": t_en, "ru": t_ru}}
            meta.update(extra or {})
            controls.append((name, meta))
        await self.publish_device(SUN_DEV, {"en": "Astronomical data",
                                            "ru": "Астрономические данные"}, controls)

    async def unpublish_sun_device(self) -> None:
        """Remove the suncalc device from MQTT (retained topics), so it disappears from the WB web UI."""
        for name, *_ in self.SUN_CONTROLS:
            await self.clear_control(SUN_DEV, name)
        base = f"/devices/{SUN_DEV}"
        for t in (f"{base}/meta/name", f"{base}/meta/driver", f"{base}/meta"):
            await self.pub(t, "")

    async def publish_hcl_device(self) -> None:
        controls = [
            ("enabled", {"type": "switch", "readonly": False, "order": 1, "title": ru("HCL включён")}),
            ("colour_temperature", {"type": "value", "readonly": True, "order": 2, "units": "K",
                                    "title": ru("Цветовая температура")}),
            ("sun_altitude", {"type": "value", "readonly": True, "order": 3, "units": "deg", "precision": 2,
                              "title": ru("Высота солнца")}),
        ]
        await self.publish_device(HCL_DEV, {"en": "HCL controller", "ru": "Контроллер HCL"}, controls)
        await self.pub(f"/devices/{HCL_DEV}/meta/error", "")  # we are back: clear the Last Will mark
        await self.pub(f"/devices/{HCL_DEV}/controls/enabled", "1" if self.hcl["enabled"] else "0")
        await self.sync_auto_controls(force=True)

    async def sync_auto_controls(self, force: bool = False) -> None:
        wanted = {}
        for order, lamp_id in enumerate(sorted(self.cfg["lamps"]), start=10):
            if self.lamp_cfg(lamp_id):
                wanted["auto_" + safe_id(lamp_id)] = (lamp_id, order)
        extra = {}
        for order, a in enumerate(self.features.alarms(), start=200):
            extra["alarm_" + a["id"]] = ("Будильник | " + a.get("name", ""), order, a.get("enabled", True))
        for order, nl in enumerate(self.features.nights(), start=300):
            extra["night_" + nl["id"]] = ("Подсветка | " + nl.get("name", ""), order, nl.get("enabled", True))
        for name in list(self.hcl_ctl_published):
            if name not in wanted and name not in extra:
                await self.clear_control(HCL_DEV, name)
                self.hcl_ctl_published.discard(name)
        for name, (lamp_id, order) in wanted.items():
            if force or name not in self.hcl_ctl_published:
                await self.publish_control(HCL_DEV, name, {
                    "type": "switch", "readonly": False, "order": order,
                    "title": ru("Авто | " + self.reg.title(lamp_id))})
                self.hcl_ctl_published.add(name)
            await self.pub(f"/devices/{HCL_DEV}/controls/{name}", "0" if self.rt_of(lamp_id).manual else "1")
        for name, (title, order, on) in extra.items():
            if force or name not in self.hcl_ctl_published or self.hcl_ctl_titles.get(name) != title:
                await self.publish_control(HCL_DEV, name, {"type": "switch", "readonly": False,
                                                           "order": order, "title": ru(title)})
                self.hcl_ctl_published.add(name)
                self.hcl_ctl_titles[name] = title
            await self.pub(f"/devices/{HCL_DEV}/controls/{name}", "1" if on else "0")

    def auto_ctl_lamp(self, ctl: str) -> str | None:
        for lamp_id in self.cfg["lamps"]:
            if "auto_" + safe_id(lamp_id) == ctl:
                return lamp_id
        return None

    # -- astronomy --
    def fmt(self, d: datetime | None) -> str:
        if d is None:
            return "N/A"
        return d.astimezone(self.tz()).strftime("%H:%M")

    def compute_sun(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        loc = self.cfg["location"]
        lat, lon = float(loc["latitude"]), float(loc["longitude"])
        times = suncalc.get_times(now, lat, lon)
        sp = suncalc.get_position(now, lat, lon)
        mp = suncalc.get_moon_position(now, lat, lon)
        mi = suncalc.get_moon_illumination(now)
        offset = now.astimezone(self.tz()).utcoffset()
        mt = suncalc.get_moon_times(now, lat, lon, offset.total_seconds() / 60 if offset else 0)

        def between(a, b):
            return a is not None and b is not None and a <= now < b
        period = "ночь"
        if between(times["dawn"], times["sunrise"]):
            period = "утро"
        elif between(times["sunrise"], times["sunset"]):
            period = "день"
        elif between(times["sunset"], times["dusk"]):
            period = "вечер"
        phases = ["Новолуние", "Растущий серп", "Первая четверть", "Растущая луна",
                  "Полнолуние", "Убывающая луна", "Последняя четверть", "Убывающий серп"]
        r2 = lambda x: round(x * 100) / 100  # noqa: E731
        alt = r2(sp["altitude"])  # SunCalc 2: degrees, apparent (with refraction)
        return {
            "times": times,
            "values": {
                "dawn": self.fmt(times["dawn"]), "sunrise": self.fmt(times["sunrise"]),
                "sunriseEnd": self.fmt(times["sunriseEnd"]), "solarNoon": self.fmt(times["solarNoon"]),
                "sunsetStart": self.fmt(times["sunsetStart"]), "sunset": self.fmt(times["sunset"]),
                "dusk": self.fmt(times["dusk"]), "nauticalDawn": self.fmt(times["nauticalDawn"]),
                "nauticalDusk": self.fmt(times["nauticalDusk"]),
                "sunAltitude": alt,
                "sunAzimuth": r2(sp["azimuth"]),  # degrees from north, as before
                # nearest named phase: new moon is 0 ± 1/16, first quarter 0.25 ± 1/16 and so on
                "moonPhase": phases[int(math.floor(mi["phase"] * 8 + 0.5)) % 8],
                "moonIllumination": round(mi["fraction"] * 100),
                "moonAltitude": r2(mp["altitude"]),
                "moonAzimuth": r2(mp["azimuth"]),
                "moonDistance": round(mp["distance"]),
                "goldenHourEnd": self.fmt(times.get("goldenHourEnd")),
                "goldenHour": self.fmt(times.get("goldenHour")),
                "moonrise": self.fmt(mt.get("rise")),
                "moonset": self.fmt(mt.get("set")),
                "moonWaxing": bool(mi["waxing"]),
                "dayPeriod": period,
                "nightTime": period == "ночь", "morningTime": period == "утро",
                "dayTime": period == "день", "eveningTime": period == "вечер",
            },
            "altitude": alt,
        }

    def window_altitudes(self) -> list:
        """[epoch_s, sun altitude] every 10 minutes from 12 h ago to 12 h ahead (UI chart)."""
        if not self.located():
            return []
        loc = self.cfg["location"]
        now = datetime.now(timezone.utc)
        start = now.replace(second=0, microsecond=0) - timedelta(hours=12, minutes=now.minute % 10)
        out = []
        for i in range(0, 24 * 6 + 2):
            t = start + timedelta(minutes=10 * i)
            p = suncalc.get_position(t, float(loc["latitude"]), float(loc["longitude"]))
            out.append([t.timestamp(), round(p["altitude"], 2)])
        return out

    async def sun_tick(self) -> None:
        if not self.located():
            return
        self.sun = self.compute_sun()
        if not self.cfg.get("publish_suncalc", True):
            return
        for name, val in self.sun["values"].items():
            if isinstance(val, bool):
                payload = "1" if val else "0"
            else:
                payload = str(val)
            await self.pub(f"/devices/{SUN_DEV}/controls/{name}", payload)

    # -- HCL --
    def compute_target(self) -> float | None:
        if not self.located():
            return None
        alt = self.compute_sun()["altitude"]
        h = self.hcl
        raw = curve_k(alt, h)
        f = max(0.0, min(1.0, float(h["smooth"])))
        self.smooth_k = raw if self.smooth_k is None else self.smooth_k * (1 - f) + raw * f
        step = max(1, int(h["step_k"]))
        k = round(self.smooth_k / step) * step
        lo, hi = min(h["night_k"], h["max_k"]), max(h["night_k"], h["max_k"])
        return max(lo, min(hi, k))

    def lamp_limits(self, lamp_id: str, info: dict) -> tuple[float, float]:
        lc = self.cfg["lamps"].get(lamp_id, {})
        rt = self.rt_of(lamp_id)
        if (rt.learned_min or rt.learned_max) and self.is_dali(lamp_id):
            # learned by older versions from late DALI answers: not real limits
            log.info("%s: forgetting learned limits %s–%s K (DALI reports its own range)",
                     self.reg.title(lamp_id), rt.learned_min, rt.learned_max)
            rt.learned_min = rt.learned_max = None
            self.save_state()
        lo = max(info["hw_min"], lc.get("min_k") or info["hw_min"], rt.learned_min or 0)
        hi = min(info["hw_max"], lc.get("max_k") or info["hw_max"], rt.learned_max or 1e9)
        if lo > hi:
            lo = hi = max(info["hw_min"], min(info["hw_max"], lc.get("min_k") or info["hw_min"]))
        return lo, hi

    def lamp_target(self, lamp_id: str, info: dict) -> float | None:
        if self.target_k is None:
            return None
        lo, hi = self.lamp_limits(lamp_id, info)
        return max(lo, min(hi, self.target_k))

    def lamp_active(self, lamp_id: str) -> bool:
        return bool(self.hcl["enabled"] and self.lamp_cfg(lamp_id) and self.located())

    async def send_lamp(self, lamp_id: str, force: bool = False) -> None:
        if not self.ready or not self.lamp_active(lamp_id):
            return
        info = self.lamp_info(lamp_id)
        if not info:
            return
        rt = self.rt_of(lamp_id)
        if rt.manual:
            return
        if self.features.blocking_owner(lamp_id):
            # the alarm / night light drives this lamp or one reached by the same command
            # (a group member): nothing from HCL until it lets go; release() resends the colour
            return
        is_on = rt.on if info["power_control"] else True
        if not is_on and not self.hcl["send_when_off"]:
            return
        k = self.lamp_target(lamp_id, info)
        if k is None:
            return
        if not force and rt.last_sent_k is not None and abs(k - rt.last_sent_k) < max(1, int(self.hcl["step_k"])):
            return
        now = time.monotonic()
        if now < rt.hold_until:
            rt.pending = True          # sent by timer_loop once the brightness has settled
            return
        rt.pending = False
        value = str(int(round(1e6 / k))) if info["scale"] == "mired" else str(int(round(k)))
        topic = f"/devices/{lamp_id}/controls/{info['set_control']}/on"
        self.echo.setdefault(topic, []).append((value, now))
        if rt.suspect and rt.readback_k is not None and close_enough(rt.readback_k, rt.last_sent_k or 0):
            rt.suspect = None          # the lamp did reach our last value: that was only a late answer
        rt.last_sent_k = float(int(round(k)))
        rt.last_sent_at = now
        rt.grace_until = now + float(self.hcl["grace_s"])
        log.debug("%s <- %s", topic, value)
        await self.pub(topic, value, retain=False)

    def selection_conflicts(self, lamp_id: str) -> list[str]:
        """Selected lamps/groups other than lamp_id that reach a lamp lamp_id reaches too.
        HCL drives each with its own commands, so a group command would override a member's manual mode."""
        return [o for o, lc in self.cfg["lamps"].items()
                if o != lamp_id and lc.get("enabled") and self.overlaps(lamp_id, o)]

    def is_dali(self, lamp_id: str) -> bool:
        return (self.reg.devices.get(lamp_id) or {}).get("driver") == "wb-mqtt-dali"

    def overlaps(self, a: str, b: str) -> bool:
        """Do commands to a and b reach a common lamp (a DALI group and its member, two groups…)?"""
        if a == b:
            return True
        ma, mb = self.dali_members.get(a), self.dali_members.get(b)
        return bool(ma and mb and ma & mb)

    def hold(self, lamp_id: str) -> None:
        """Brightness is changing: keep colour commands back until it settles."""
        rt = self.rt_of(lamp_id)
        rt.hold_until = max(rt.hold_until, time.monotonic() + SETTLE_S)
        rt.pending = True
        self.wake_soon.set()

    async def send_settled(self) -> None:
        now = time.monotonic()
        for lamp_id, rt in list(self.rt.items()):
            if rt.pending and now >= rt.hold_until:
                rt.pending = False
                await self.send_lamp(lamp_id, force=True)

    def record_lux(self, now: float) -> None:
        if not self.features.outdoor().get("control"):
            self.lux_history = []
            return
        lux = self.features.outdoor_lux()
        if lux is not None:
            self.lux_history.append((now, round(lux, 1)))
        self.lux_history = [h for h in self.lux_history if now - h[0] <= 86400]

    async def hcl_tick(self, force: bool = False) -> None:
        self.target_k = self.compute_target() if self.located() else None
        if self.target_k is not None:
            now = time.time()
            self.history.append((now, int(self.target_k)))
            self.history = [h for h in self.history if now - h[0] <= 86400]
            self.record_lux(now)
            self.save_history_later()
            await self.pub(f"/devices/{HCL_DEV}/controls/colour_temperature", str(int(self.target_k)))
            if self.sun:
                await self.pub(f"/devices/{HCL_DEV}/controls/sun_altitude", str(self.sun["values"]["sunAltitude"]))
        for lamp_id in list(self.cfg["lamps"]):
            await self.send_lamp(lamp_id, force=force)

    async def set_manual(self, lamp_id: str, reason: str) -> None:
        rt = self.rt_of(lamp_id)
        if rt.manual:
            return
        rt.manual, rt.manual_reason, rt.manual_at = True, reason, time.time()
        log.info("%s: manual mode (%s)", self.reg.title(lamp_id), reason)
        self.save_state()
        await self.pub(f"/devices/{HCL_DEV}/controls/auto_{safe_id(lamp_id)}", "0")

    async def set_auto(self, lamp_id: str, reason: str) -> None:
        rt = self.rt_of(lamp_id)
        was = rt.manual
        rt.manual, rt.manual_reason, rt.manual_at = False, "", None
        if was:
            log.info("%s: automatic mode (%s)", self.reg.title(lamp_id), reason)
            self.save_state()
        await self.pub(f"/devices/{HCL_DEV}/controls/auto_{safe_id(lamp_id)}", "1")
        await self.send_lamp(lamp_id, force=True)

    # -- incoming MQTT --
    def is_echo(self, topic: str, payload: str) -> bool:
        lst = self.echo.get(topic)
        if not lst:
            return False
        now = time.monotonic()
        lst[:] = [(p, t) for p, t in lst if now - t < ECHO_TTL_S]
        for i, (p, _t) in enumerate(lst):
            if p == payload:
                del lst[i]
                return True
        return False

    async def on_message(self, topic: str, payload: str) -> None:
        if topic.startswith("/rpc/"):
            self.on_rpc_reply(payload)
            return
        parts = topic.split("/")
        if len(parts) < 3 or parts[1] != "devices":
            return
        dev_id = parts[2]
        if len(parts) == 4 and parts[3] == "meta":
            self.reg.set_device_meta(dev_id, payload)
            return
        if len(parts) == 5 and parts[3] == "meta" and parts[4] == "name":
            self.reg.set_device_name(dev_id, payload)
            return
        if len(parts) < 5 or parts[3] != "controls":
            return
        ctl = parts[4]
        if len(parts) == 6 and parts[5] == "meta":
            self.reg.set_control_meta(dev_id, ctl, payload)
            if self.ready and "colour_temperature" in ctl and dev_id.startswith("wb-dali"):
                self.schedule_dali_refresh()
            return
        if len(parts) == 7 and parts[5] == "meta":
            self.reg.set_control_meta_field(dev_id, ctl, parts[6], payload)
            return
        if len(parts) == 6 and parts[5] == "on":
            await self.on_command(dev_id, ctl, topic, payload)
            return
        if len(parts) == 5:
            if dev_id in OWN_DEVICES:
                return
            self.reg.set_value(dev_id, ctl, payload)
            if dev_id in self.cfg["lamps"]:
                await self.on_lamp_value(dev_id, ctl, payload)
            if self.ready:
                await self.features.on_value(dev_id, ctl, payload)

    async def on_command(self, dev_id: str, ctl: str, topic: str, payload: str) -> None:
        if dev_id == HCL_DEV:
            on = payload.strip() in ("1", "true")
            if ctl == "enabled":
                self.hcl["enabled"] = on
                self.save_config()
                await self.pub(f"/devices/{HCL_DEV}/controls/enabled", "1" if on else "0")
                if on:
                    await self.hcl_tick(force=True)
                return
            lamp_id = self.auto_ctl_lamp(ctl)
            if lamp_id:
                if on:
                    await self.set_auto(lamp_id, "включено вручную через MQTT")
                else:
                    await self.set_manual(lamp_id, "выключено через MQTT")
                return
            for kind, items in (("alarm_", self.features.alarms()), ("night_", self.features.nights())):
                for it in items:
                    if ctl == kind + it["id"]:
                        it["enabled"] = on
                        self.save_config()
                        if not on and kind == "alarm_":
                            await self.features.alarm_stop(it["id"])
                        if not on and kind == "night_":
                            await self.features.night_off(it["id"])
                        await self.pub(f"/devices/{HCL_DEV}/controls/{ctl}", "1" if on else "0")
            return
        if self.is_echo(topic, payload):
            return
        await self.features.on_foreign_command(dev_id, ctl)
        if dev_id not in self.cfg["lamps"]:
            return
        if not self.lamp_active(dev_id) or not self.ready:
            return
        info = self.lamp_info(dev_id)
        if not info:
            return
        meta = self.reg.devices[dev_id]["controls"].get(ctl, {})
        if ctl == info["set_control"] or ctl in info["step_controls"] or cct_scale(ctl, meta):
            await self.set_manual(dev_id, f"команда {ctl} = {payload or '—'}")
        else:
            self.hold(dev_id)          # on/off, level, scene, up/down: a fade may be starting

    async def on_lamp_value(self, lamp_id: str, ctl: str, payload: str) -> None:
        info = self.lamp_info(lamp_id)
        if not info:
            return
        rt = self.rt_of(lamp_id)
        now = time.monotonic()
        if ctl == info["power_control"]:
            if info["power_kind"] == "switch":
                new_on = payload.strip() in ("1", "true")
            else:
                v = parse_num(payload)
                new_on = v is not None and v > 0
            prev, rt.on = rt.on, new_on
            if prev is not None and prev != new_on:
                self.hold(lamp_id)
            if prev is True and not new_on and rt.manual:
                await self.set_auto(lamp_id, "лампа выключена")
            if ctl != info["level_control"]:
                return
        if ctl == info["level_control"]:
            prev_level, rt.level = rt.level, payload
            if prev_level is not None and prev_level != payload:
                self.hold(lamp_id)
            return
        if ctl not in (info["read_control"], info["set_control"]):
            return
        v = parse_num(payload)
        if v is None or v <= 0:
            return
        k = 1e6 / v if info["scale"] == "mired" else v
        if ctl == (info["read_control"] or info["set_control"]):
            rt.readback_k = k
        if not self.ready or not self.lamp_active(lamp_id) or rt.manual or rt.last_sent_k is None:
            return
        if self.features.blocking_owner(lamp_id):
            return     # its colour moves with the alarm / night light, not by a person
        is_on = rt.on if info["power_control"] else True
        if not is_on or now < rt.hold_until:
            return
        expected = rt.last_sent_k
        if close_enough(k, expected):
            return
        if now < rt.grace_until:
            # The lamp's answer to our own command. If it differs, the lamp may be unable to do
            # that value (physical limits narrower than its MQTT meta) — or the answer is simply
            # late: a DALI lamp is still fading, a group reports a member polled before the
            # command. So DALI lamps never learn (the driver tells their physical range), and
            # other lamps learn a limit only when two answers in a row stop at the same value.
            if ctl == (info["read_control"] or info["set_control"]) and not self.is_dali(lamp_id):
                side = "min" if k > expected else "max"
                if rt.suspect and rt.suspect[0] == side and close_enough(k, rt.suspect[1]):
                    if side == "min":
                        rt.learned_min = round(k)
                    else:
                        rt.learned_max = round(k)
                    rt.suspect = None
                    log.info("%s: lamp limits colour temperature to %d K", self.reg.title(lamp_id), round(k))
                    self.save_state()
                else:
                    rt.suspect = (side, k)
            return
        await self.set_manual(lamp_id, f"изменено на устройстве: {round(k)} K вместо {round(expected)} K")

    # -- MQTT-RPC to wb-mqtt-dali: physical colour limits of the lamps --
    def on_rpc_reply(self, payload: str) -> None:
        try:
            msg = json.loads(payload)
        except ValueError:
            return
        fut = self.rpc_wait.pop(msg.get("id"), None) if isinstance(msg, dict) else None
        if fut and not fut.done():
            if msg.get("error"):
                fut.set_exception(RuntimeError(str(msg["error"])))
            else:
                fut.set_result(msg.get("result"))

    async def dali_rpc(self, method: str, params: dict):
        return await self.rpc(DALI_RPC, method, params)

    async def rpc(self, base: str, method: str, params: dict):
        client = self.mqtt
        if client is None:
            raise RuntimeError("no MQTT connection")
        self.rpc_seq += 1
        rid = self.rpc_seq
        fut = asyncio.get_running_loop().create_future()
        self.rpc_wait[rid] = fut
        try:
            await client.publish(f"{base}/{method}/{self.rpc_id}",
                                 json.dumps({"id": rid, "params": params}))
            return await asyncio.wait_for(fut, RPC_TIMEOUT_S)
        finally:
            self.rpc_wait.pop(rid, None)

    # ---- chart history from wb-mqtt-db ------------------------------------------
    # Our own history is in RAM and starts empty after a reboot or for a sensor chosen just now.
    # Wiren Board logs every channel anyway, so the missing part of the day is taken from there:
    # what HCL published (hcl/colour_temperature) and the outdoor light sensor.
    def schedule_backfill(self, k: bool = True, lux: bool = True) -> None:
        asyncio.create_task(self.backfill(k, lux))

    async def db_values(self, dev: str, ctl: str, since: float) -> list:
        res = await self.rpc(DB_RPC, "get_values", {
            "channels": [[dev, ctl]], "timestamp": {"gt": int(since)}, "limit": 10000, "ver": 1})
        out = []
        for v in (res or {}).get("values", []):
            x = features.num(v.get("v"))
            if x is not None and v.get("t") is not None:
                out.append((float(v["t"]), x))
        return out

    @staticmethod
    def merge_history(own: list, db: list, gap_s: float = 150) -> list:
        """Our points stay; a database point is added where we have nothing within gap_s."""
        times = sorted(t for t, _ in own)
        add = []
        for t, v in db:
            i = bisect.bisect_left(times, t)
            near = [times[j] for j in (i - 1, i) if 0 <= j < len(times)]
            if all(abs(t - x) > gap_s for x in near):
                add.append((t, v))
        return sorted(own + add)

    async def backfill(self, k: bool, lux: bool) -> None:
        since = time.time() - 86400
        try:
            if k:
                db = await self.db_values(HCL_DEV, "colour_temperature", since)
                self.history = self.merge_history(self.history, [(t, int(v)) for t, v in db])
                log.info("Chart history: %d colour point(s) from wb-mqtt-db", len(db))
            ctl = self.features.outdoor().get("control")
            if lux and ctl:
                dev, _, c = ctl.partition("/")
                db = await self.db_values(dev, c, since)
                if self.features.outdoor().get("control") == ctl:
                    self.lux_history = self.merge_history(self.lux_history, db)
                log.info("Chart history: %d light point(s) from wb-mqtt-db", len(db))
            self.history_saved_at = 0.0
            self.save_history_later()
        except (asyncio.TimeoutError, RuntimeError) as e:
            log.info("No history from wb-mqtt-db: %s", e or "no reply")

    def schedule_dali_refresh(self) -> None:
        if self.dali_task and not self.dali_task.done():
            self.dali_task.cancel()
        self.dali_task = asyncio.create_task(self.dali_refresh(DALI_REFRESH_DELAY_S))

    async def dali_refresh(self, delay: float = 0) -> None:
        """Read the physical colour range of DALI lamps from wb-mqtt-dali (read-only).

        The range the lamp publishes is the configured one; the physical one says what the
        lamp can do at all. Groups get the range every member can do.
        """
        await asyncio.sleep(delay)
        try:
            gateways = await self.dali_rpc("GetList", {})
        except Exception as e:  # driver absent, old or busy: the UI just shows no physical range
            log.debug("wb-mqtt-dali RPC unavailable: %s", e)
            return
        phys: dict[str, tuple[int, int]] = {}
        fades: dict[str, tuple[float, float]] = {}
        reach: dict[str, set] = {}
        for gw in gateways or []:
            for bus in gw.get("buses", []):
                members: dict[int, list] = {}
                every = []
                fade_members: dict[str, list] = {}
                for d in bus.get("devices", []):
                    try:
                        res = await self.dali_rpc("GetDevice", {"deviceId": d["id"]})
                    except Exception as e:
                        log.debug("GetDevice %s: %s", d.get("name"), e)
                        continue
                    cfg = (res or {}).get("config", {})
                    mid = cfg.get("mqtt_id")
                    if mid:
                        reach.setdefault(mid, set()).add(mid)
                        reach.setdefault(f"{bus['id']}_broadcast", set()).add(mid)
                        for g in d.get("groups", []):
                            reach.setdefault(f"{bus['id']}_group_{int(g):02d}", set()).add(mid)
                    ft = cfg.get("fade_time")
                    if cfg.get("mqtt_id") and isinstance(ft, int) and 0 <= ft < len(DALI_FADE_S):
                        f = DALI_FADE_S[ft]
                        fades[cfg["mqtt_id"]] = (f, f)
                        fade_members.setdefault(f"{bus['id']}_broadcast", []).append(f)
                        for g in d.get("groups", []):
                            fade_members.setdefault(f"{bus['id']}_group_{int(g):02d}", []).append(f)
                    tc = cfg.get("tc_limits") or {}
                    cool, warm = tc.get("tc_physical_coolest"), tc.get("tc_physical_warmest")
                    if not cfg.get("mqtt_id") or not cool or not warm or MASK_2BYTES in (cool, warm) or cool >= warm:
                        continue
                    rng = (round_kelvin(1e6 / warm), round_kelvin(1e6 / cool))
                    phys[cfg["mqtt_id"]] = rng
                    every.append(rng)
                    for g in d.get("groups", []):
                        members.setdefault(g, []).append(rng)
                def common(rs):
                    lo, hi = max(r[0] for r in rs), min(r[1] for r in rs)
                    return (lo, hi) if lo < hi else None
                for g, rs in members.items():
                    c = common(rs)
                    if c:
                        phys[f"{bus['id']}_group_{int(g):02d}"] = c
                if every and common(every):
                    phys[f"{bus['id']}_broadcast"] = common(every)
                for gid, fs in fade_members.items():
                    fades[gid] = (min(fs), max(fs))
        self.phys = phys
        self.dali_fade = fades
        self.dali_members = {k: frozenset(v) for k, v in reach.items()}
        log.debug("DALI physical ranges: %s", phys)

    # -- loops --
    async def message_loop(self, client: aiomqtt.Client) -> None:
        async for message in client.messages:
            try:
                payload = message.payload.decode("utf-8", "replace") if isinstance(message.payload, (bytes, bytearray)) \
                    else ("" if message.payload is None else str(message.payload))
                await self.on_message(message.topic.value, payload)
            except Exception:
                log.exception("Failed to handle %s", message.topic.value)

    async def timer_loop(self) -> None:
        next_sun = next_hcl = 0.0
        while not self.stop.is_set():
            now = time.monotonic()
            if now >= next_sun:
                await self.sun_tick()
                next_sun = now + SUN_PERIOD_S
            if now >= next_hcl:
                await self.hcl_tick()
                next_hcl = now + max(10, int(self.hcl["interval_s"]))
            await self.send_settled()
            due = min(next_sun, next_hcl)
            held = [rt.hold_until for rt in self.rt.values() if rt.pending]
            if held:
                due = min(due, min(held) + 0.1)
            timeout = max(0.2, due - time.monotonic())
            self.wake_soon.clear()
            waits = [asyncio.ensure_future(self.wake.wait()), asyncio.ensure_future(self.wake_soon.wait())]
            await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            for w in waits:
                w.cancel()
            if self.wake.is_set():
                self.wake.clear()
                next_sun = next_hcl = 0.0

    async def mqtt_session(self, client: aiomqtt.Client) -> None:
        self.mqtt = client
        self.ready = False
        await client.subscribe([
            ("/devices/+/meta", 0), ("/devices/+/meta/name", 0),
            ("/devices/+/controls/+/meta", 0), ("/devices/+/controls/+/meta/+", 0),
            ("/devices/+/controls/+", 0), ("/devices/+/controls/+/on", 0),
            (f"{DALI_RPC}/+/{self.rpc_id}/reply", 0),
            (f"{DB_RPC}/+/{self.rpc_id}/reply", 0),
        ])
        msg_task = asyncio.create_task(self.message_loop(client))
        await asyncio.sleep(STARTUP_SETTLE_S)
        # A lamp turned off while we were not running is back to automatic.
        for lamp_id, rt in self.rt.items():
            info = self.lamp_info(lamp_id)
            if rt.manual and info and info["power_control"] and rt.on is False:
                rt.manual, rt.manual_reason, rt.manual_at = False, "", None
                self.save_state()
        if self.cfg.get("publish_suncalc", True):
            await self.publish_sun_device()
        else:
            await self.unpublish_sun_device()  # switched off while we were not running
        await self.publish_hcl_device()
        self.ready = True
        self.schedule_dali_refresh()
        self.schedule_backfill()
        for rt in self.rt.values():
            rt.last_sent_k = None  # resend everything after a (re)connect
        self.wake.set()
        timer_task = asyncio.create_task(self.timer_loop())
        feat_task = asyncio.create_task(self.features_loop())
        stop_task = asyncio.create_task(self.stop.wait())
        tasks = [msg_task, timer_task, feat_task, stop_task]
        log.info("Running: %d lamp(s) under HCL", sum(1 for k in self.cfg["lamps"] if self.lamp_cfg(k)))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for t in done:
            if t is not stop_task and not t.cancelled() and t.exception() is not None:
                raise t.exception()

    async def features_loop(self) -> None:
        while True:
            await self.features.tick()
            await asyncio.sleep(features.TICK_S)

    async def mqtt_supervisor(self) -> None:
        while not self.stop.is_set():
            try:
                # Last Will: if the service dies without a clean disconnect, the broker marks
                # «Контроллер HCL» with an error and the WB web UI shows its card in red.
                will = aiomqtt.Will(f"/devices/{HCL_DEV}/meta/error", "r", qos=1, retain=True)
                async with aiomqtt.Client(**mqtt_args(), will=will,
                                          identifier=f"wb-hcl-{os.getpid()}") as client:
                    await self.mqtt_session(client)
            except Exception:
                log.exception("MQTT session failed, reconnecting in %ds", MQTT_RECONNECT_S)
            self.mqtt = None
            self.ready = False
            self.hcl_ctl_published.clear()
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=MQTT_RECONNECT_S)
            except asyncio.TimeoutError:
                pass

    # -- web API --
    def state(self) -> dict:
        lamps = []
        for dev_id, dev in sorted(self.reg.devices.items(), key=lambda x: self.reg.title(x[0]).lower()):
            if dev_id in OWN_DEVICES:
                continue
            info = describe_lamp(dev)
            if not info and dev_id not in self.cfg["lamps"]:
                continue
            lamps.append(self.lamp_view(dev_id, info))
        for dev_id in self.cfg["lamps"]:
            if dev_id not in self.reg.devices:
                lamps.append(self.lamp_view(dev_id, None))
        sun = {}
        if self.located():
            s = self.compute_sun()
            sun = dict(s["values"])
        return {
            "version": VERSION,
            "mqtt": self.mqtt is not None and self.ready,
            "location": self.cfg["location"],
            "hcl": self.hcl,
            "publish_suncalc": self.cfg.get("publish_suncalc", True),
            "located": self.located(),
            "target_k": self.target_k,
            "sun": sun,
            "altitudes": self.window_altitudes(),
            "now": time.time(),
            "utc_offset_s": datetime.now(self.tz()).utcoffset().total_seconds(),
            "history": self.history,
            "lux_history": self.lux_history if self.features.outdoor().get("control") else [],
            "lamps": lamps,
            "lights": self.features.lights_view(),
            "alarms": [self.features.alarm_view(a) for a in self.features.alarms()],
            "nights": [self.features.night_view(n) for n in self.features.nights()],
            "outdoor": dict(self.features.outdoor(), lux=self.features.outdoor_lux(),
                            dark=self.features.is_dark(), bright=self.features.is_bright()),
            "owners": {k: o.owner for k, o in self.features.owned.items()},
        }

    def device_kind(self, dev_id: str) -> dict:
        """What the web UI filters and groups lamps by: protocol, DALI bus, lamp / group / broadcast."""
        driver = str((self.reg.devices.get(dev_id) or {}).get("driver") or "")
        if driver == "wb-mqtt-dali" or dev_id.startswith("wb-dali"):
            proto = "dali"
        elif "zigbee" in driver.lower() or dev_id.startswith(("zb_", "zigbee")):
            proto = "zigbee"
        else:
            proto = "other"
        bus = re.search(r"_bus_(\d+)", dev_id)
        kind = "broadcast" if dev_id.endswith("_broadcast") else "group" if re.search(r"_group_\d+$", dev_id) else "lamp"
        return {"proto": proto, "driver": driver or None, "bus": int(bus.group(1)) if bus else None, "kind": kind}

    def lamp_view(self, dev_id: str, info: dict | None) -> dict:
        lc = self.cfg["lamps"].get(dev_id, {})
        rt = self.rt_of(dev_id)
        v = {"id": dev_id, "title": self.reg.title(dev_id), "present": info is not None,
             "selected": bool(lc.get("enabled")), "min_k": lc.get("min_k"), "max_k": lc.get("max_k"),
             "manual": rt.manual, "manual_reason": rt.manual_reason, "manual_at": rt.manual_at,
             "learned_min": rt.learned_min, "learned_max": rt.learned_max,
             "phys": self.phys.get(dev_id),
             "paused_by": self.features.blocking_owner(dev_id),
             "conflicts": self.selection_conflicts(dev_id),
             "members": [self.reg.title(m) for m in sorted(self.dali_members.get(dev_id, ()))]
                        if re.search(r"(group|broadcast)", dev_id, re.I) else [],
             "member_ids": sorted(self.dali_members.get(dev_id, ()))
                           if re.search(r"(group|broadcast)", dev_id, re.I) else [],
             "is_group": bool(re.search(r"(group|broadcast)", dev_id, re.I)),
             **self.device_kind(dev_id)}
        if info:
            values = self.reg.devices[dev_id]["values"]
            on = None
            if info["power_control"]:
                p = values.get(info["power_control"])
                if p is not None:
                    if info["power_kind"] == "switch":
                        on = p.strip() in ("1", "true")
                    else:
                        n = parse_num(p)
                        on = n is not None and n > 0
            cur = parse_num(values.get(info["read_control"] or info["set_control"], ""))
            if cur and info["scale"] == "mired":
                cur = 1e6 / cur
            v.update(info)
            v.update({"on": on, "current_k": round(cur) if cur else None,
                      "target_k": self.lamp_target(dev_id, info) if lc.get("enabled") else None,
                      "limits": self.lamp_limits(dev_id, info)})
        return v

    async def api_location(self, b: dict) -> dict:
        try:
            lat, lon = float(b["latitude"]), float(b["longitude"])
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "error": "Укажите широту и долготу числами"}
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return {"ok": False, "error": "Широта от −90 до 90, долгота от −180 до 180"}
        tzname = str(b.get("timezone") or self.cfg["location"].get("timezone") or "UTC")
        try:
            ZoneInfo(tzname)
        except Exception:
            return {"ok": False, "error": f"Неизвестный часовой пояс: {tzname}"}
        self.cfg["location"] = {"latitude": lat, "longitude": lon, "timezone": tzname}
        self.save_config()
        self.smooth_k = None
        self.wake.set()
        return {"ok": True}

    HCL_LIMITS = {
        "interval_s": (10, 3600, int), "night_k": (1000, 10000, int), "horizon_k": (1000, 10000, int),
        "max_k": (1000, 10000, int), "dawn_angle": (-18, 10, float), "horizon_angle": (-10, 30, float),
        "max_angle": (1, 90, float), "smooth": (0.01, 1, float), "step_k": (1, 500, int),
        "grace_s": (2, 120, int),
    }

    async def api_hcl(self, b: dict) -> dict:
        new = dict(self.hcl)
        for k, (lo, hi, typ) in self.HCL_LIMITS.items():
            if k in b:
                try:
                    v = typ(b[k])
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"Неверное значение: {k}"}
                if not (lo <= v <= hi):
                    return {"ok": False, "error": f"{k}: допустимо от {lo} до {hi}"}
                new[k] = v
        for k in ("enabled", "send_when_off"):
            if k in b:
                new[k] = bool(b[k])
        if not (new["dawn_angle"] < new["horizon_angle"] < new["max_angle"]):
            return {"ok": False, "error": "Углы должны возрастать: начало сумерек < горизонт < максимум"}
        smoothing_changed = any(new[k] != self.hcl[k] for k in ("night_k", "horizon_k", "max_k", "dawn_angle",
                                                                "horizon_angle", "max_angle"))
        self.cfg["hcl"] = new
        sun_toggled = None
        if "publish_suncalc" in b and bool(b["publish_suncalc"]) != self.cfg.get("publish_suncalc", True):
            sun_toggled = bool(b["publish_suncalc"])
            self.cfg["publish_suncalc"] = sun_toggled
        self.save_config()
        if sun_toggled is True:
            await self.publish_sun_device()
            await self.sun_tick()
        elif sun_toggled is False:
            await self.unpublish_sun_device()
        if smoothing_changed:
            self.smooth_k = None  # jump straight onto the new curve
        await self.pub(f"/devices/{HCL_DEV}/controls/enabled", "1" if new["enabled"] else "0")
        self.wake.set()
        return {"ok": True}

    async def api_lamp(self, b: dict) -> dict:
        lamp_id = str(b.get("id", ""))
        if not lamp_id or "/" in lamp_id or "+" in lamp_id or "#" in lamp_id:
            return {"ok": False, "error": "Неизвестное устройство"}
        lc = dict(self.cfg["lamps"].get(lamp_id, {"enabled": False, "min_k": None, "max_k": None}))
        if "enabled" in b:
            if b["enabled"] and not self.lamp_info(lamp_id):
                return {"ok": False, "error": "Устройство не найдено или не умеет менять цветовую температуру"}
            if b["enabled"] and not lc.get("enabled"):
                clash = self.selection_conflicts(lamp_id)
                if clash:
                    names = ", ".join(f"«{self.reg.title(c)}»" for c in clash)
                    return {"ok": False, "error": f"Уже выбрано {names}: это те же лампы. Снимите тот выбор, чтобы выбрать это."}
            lc["enabled"] = bool(b["enabled"])
        for k in ("min_k", "max_k"):
            if k in b:
                if b[k] in (None, ""):
                    lc[k] = None
                else:
                    try:
                        v = int(float(b[k]))
                    except (TypeError, ValueError):
                        return {"ok": False, "error": "Пределы — целые числа в кельвинах"}
                    if not 1000 <= v <= 10000:
                        return {"ok": False, "error": "Пределы: от 1000 до 10000 K"}
                    lc[k] = v
        # Limits cannot go past what the device itself reports (its writable CCT range).
        info = self.lamp_info(lamp_id)
        if info:
            for k in ("min_k", "max_k"):
                if lc.get(k):
                    lc[k] = max(info["hw_min"], min(info["hw_max"], lc[k]))
        if lc.get("min_k") and lc.get("max_k") and lc["min_k"] > lc["max_k"]:
            return {"ok": False, "error": "Минимум больше максимума"}
        rt = self.rt_of(lamp_id)
        if any(k in b for k in ("min_k", "max_k")):
            rt.learned_min = rt.learned_max = None  # user-set limits replace what we inferred
            self.save_state()
        was = bool(self.cfg["lamps"].get(lamp_id, {}).get("enabled"))
        if not lc["enabled"] and not lc.get("min_k") and not lc.get("max_k"):
            self.cfg["lamps"].pop(lamp_id, None)
            if self.rt.pop(lamp_id, None):
                self.save_state()
        else:
            self.cfg["lamps"][lamp_id] = lc
        self.save_config()
        if lc["enabled"] and not was:
            rt.manual, rt.manual_reason, rt.manual_at = False, "", None
            self.save_state()
            info = self.lamp_info(lamp_id)
            if info and info["power_control"]:
                p = self.reg.devices[lamp_id]["values"].get(info["power_control"])
                if p is not None:
                    n = parse_num(p)
                    rt.on = (p.strip() in ("1", "true")) if info["power_kind"] == "switch" else (n is not None and n > 0)
        await self.sync_auto_controls()
        await self.send_lamp(lamp_id, force=True)
        return {"ok": True, "min_k": lc.get("min_k"), "max_k": lc.get("max_k")}

    async def api_auto(self, b: dict) -> dict:
        lamp_id = str(b.get("id", ""))
        if lamp_id not in self.cfg["lamps"]:
            return {"ok": False, "error": "HCL не управляет оттенком этой лампы"}
        await self.set_auto(lamp_id, "сброшено в веб-интерфейсе")
        return {"ok": True}

    async def api_alarm(self, b: dict) -> dict:
        f = self.features
        act, aid = b.get("action"), str(b.get("id") or "")
        items = f.alarms()
        old = next((x for x in items if x["id"] == aid), None)
        if act == "save":
            try:
                a = f.clean_alarm(b.get("alarm") or {}, old)
            except ValueError as e:
                return {"ok": False, "error": str(e)}
            if old:
                if old.get("lamps") != a["lamps"] or not a["enabled"]:
                    await f.alarm_stop(a["id"])
                items[items.index(old)] = a
            else:
                items.append(a)
            self.save_config()
            await self.sync_auto_controls()
            return {"ok": True, "id": a["id"]}
        if not old:
            return {"ok": False, "error": "Будильник не найден"}
        if act == "delete":
            await f.alarm_stop(aid)
            items.remove(old)
            f.alarm_rt.pop(aid, None)
            self.save_config()
            await self.sync_auto_controls()
        elif act == "test":
            await f.alarm_test(aid, max(20, min(600, int(b.get("seconds") or 60))))
        elif act == "stop":
            await f.alarm_stop(aid)
        else:
            return {"ok": False, "error": "unknown action"}
        return {"ok": True}

    async def api_night(self, b: dict) -> dict:
        f = self.features
        act, nid = b.get("action"), str(b.get("id") or "")
        items = f.nights()
        old = next((x for x in items if x["id"] == nid), None)
        if act == "save":
            try:
                nl = f.clean_night(b.get("night") or {}, old)
            except ValueError as e:
                return {"ok": False, "error": str(e)}
            if old:
                if not nl["enabled"] or old.get("lamps") != nl["lamps"]:
                    await f.night_off(nl["id"])
                items[items.index(old)] = nl
            else:
                items.append(nl)
            self.save_config()
            await self.sync_auto_controls()
            return {"ok": True, "id": nl["id"]}
        if not old:
            return {"ok": False, "error": "Подсветка не найдена"}
        if act == "delete":
            await f.night_off(nid)
            items.remove(old)
            f.night_rt.pop(nid, None)
            self.save_config()
            await self.sync_auto_controls()
        elif act == "off":
            await f.night_off(nid)
        else:
            return {"ok": False, "error": "unknown action"}
        return {"ok": True}

    async def api_outdoor(self, b: dict) -> dict:
        o = self.features.outdoor()
        ctl = str(b.get("control") or "").strip()
        ctl = ctl if "/" in ctl else None
        changed = ctl != o.get("control")
        o["control"] = ctl
        if changed:
            self.lux_history = []
            self.schedule_backfill(k=False)
        for k, lo, hi in (("dark_lux", 0, 100000), ("bright_lux", 0, 200000)):
            v = features.num(b.get(k))
            if v is not None:
                o[k] = max(lo, min(hi, v))
        self.save_config()
        return {"ok": True}


def make_app(svc: Service) -> web.Application:
    @web.middleware
    async def csrf(request: web.Request, handler):
        # No CORS is offered, so this header cannot be sent cross-origin: CSRF guard.
        # The page itself sits behind homeui's own authentication (gate).
        if request.method == "POST" and request.headers.get("X-Requested-With") != "wb-hcl":
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        return await handler(request)

    async def body(request) -> dict:
        try:
            b = await request.json()
        except ValueError:
            return {}
        return b if isinstance(b, dict) else {}

    async def index(_r):
        # no-cache: after an upgrade the browser must not keep showing the old page
        return web.Response(text=UI_PATH.read_text(encoding="utf-8"), content_type="text/html",
                            headers={"Cache-Control": "no-cache, must-revalidate"})

    async def state(_r):
        return web.json_response(svc.state(), headers={"Cache-Control": "no-store"})

    async def timezones(_r):
        return web.json_response(sorted(available_timezones()))

    async def location(r):
        return web.json_response(await svc.api_location(await body(r)))

    async def hcl(r):
        return web.json_response(await svc.api_hcl(await body(r)))

    async def lamp(r):
        return web.json_response(await svc.api_lamp(await body(r)))

    async def auto(r):
        return web.json_response(await svc.api_auto(await body(r)))

    async def alarm(r):
        return web.json_response(await svc.api_alarm(await body(r)))

    async def night(r):
        return web.json_response(await svc.api_night(await body(r)))

    async def outdoor(r):
        return web.json_response(await svc.api_outdoor(await body(r)))

    async def controls(_r):
        return web.json_response(svc.features.controls_view(), headers={"Cache-Control": "no-store"})

    app = web.Application(middlewares=[csrf])
    app.router.add_get("/", index)
    app.router.add_get("/api/state", state)
    app.router.add_get("/api/timezones", timezones)
    app.router.add_post("/api/location", location)
    app.router.add_post("/api/hcl", hcl)
    app.router.add_post("/api/lamp", lamp)
    app.router.add_post("/api/auto", auto)
    app.router.add_post("/api/alarm", alarm)
    app.router.add_post("/api/night", night)
    app.router.add_post("/api/outdoor", outdoor)
    app.router.add_get("/api/controls", controls)
    return app


async def clear_mqtt() -> None:
    """Remove every retained topic of our virtual devices (used by uninstall.sh)."""
    topics = set()
    async with aiomqtt.Client(**mqtt_args()) as client:
        await client.subscribe([(f"/devices/{d}/#", 0) for d in OWN_DEVICES])

        async def collect():
            async for m in client.messages:
                if m.retain:
                    topics.add(m.topic.value)
        try:
            await asyncio.wait_for(collect(), timeout=3)
        except asyncio.TimeoutError:
            pass
        for t in sorted(topics):
            await client.publish(t, b"", retain=True)
    print(f"Cleared {len(topics)} retained topic(s)")


async def main() -> None:
    svc = Service()
    runner = web.AppRunner(make_app(svc), access_log=None)  # the UI polls; no per-request journal spam
    await runner.setup()
    await web.TCPSite(runner, WEB_HOST, WEB_PORT).start()
    log.info("wb-hcl %s, web UI on http://%s:%d, config %s", VERSION, WEB_HOST, WEB_PORT, CONFIG_PATH)
    if not svc.located():
        log.warning("Coordinates are not set yet: open the web UI (Интеграции -> Освещение HCL)")
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, svc.stop.set)
    task = asyncio.create_task(svc.mqtt_supervisor())
    await svc.stop.wait()
    task.cancel()
    await asyncio.wait([task], timeout=8)
    await runner.cleanup()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="wb-hcl service")
    ap.add_argument("--clear-mqtt", action="store_true", help="remove retained topics of /devices/hcl and /devices/suncalc")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    if args.debug:
        log.setLevel(logging.DEBUG)
    asyncio.run(clear_mqtt() if args.clear_mqtt else main())
