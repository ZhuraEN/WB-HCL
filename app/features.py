"""
Brightness features on top of HCL: the biodynamic alarm (a sunrise in the room) and the
courtesy night light (motion-triggered dim light), plus the optional outdoor light sensor.

The engines own a lamp while they drive it: HCL then leaves its colour alone. Any foreign
command to the lamp, a wall switch or a brightness change that is not ours hands the lamp
back to the user at once and the engine does not touch it again for this run.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
import uuid
from datetime import date, datetime, timedelta

log = logging.getLogger("wb-hcl")

LEVEL_SET_NAMES = ("wanted_level", "brightness", "level", "dimmer", "target_level", "set_level")
LEVEL_READ_NAMES = ("actual_level", "current_level", "brightness", "level", "dimmer", "wanted_level")
POWER_NAMES = ("on_off", "state", "on", "power", "switch", "light", "onoff")

TICK_S = 2                 # engine resolution
ALARM_MIN_STEP_S = 5       # do not send the ramp faster than this
SETTLE_S = 12              # a lamp's readback may lag our command this long (DALI fade, polling)
LEVEL_TOL = 4              # % difference that counts as "someone changed the brightness"
FADE_STEP_S = 0.5          # night light fades of non-DALI lamps: one brightness command this often
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
# what the sensor pickers offer: motion / presence channels, and light level channels
MOTION_RE = re.compile(r"motion|occupan|presence|\bpir\b|движени|присутств|занятост", re.I)
LUX_RE = re.compile(r"illumin|\blux\b|освещённост|освещенност", re.I)


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def parse_hhmm(s: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(s or ""))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return int(m.group(1)), int(m.group(2))


def num(v) -> float | None:
    try:
        x = float(str(v).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def describe_light(dev: dict) -> dict | None:
    """How to switch and dim a device; None if it can do neither (relays are left out on purpose)."""
    controls = dev.get("controls", {})

    def writable(m):
        return not m.get("readonly") and m.get("type") in ("range", "value", "dimmer")

    level_set = next((n for n in LEVEL_SET_NAMES if n in controls and writable(controls[n])), None)
    if not level_set:
        return None
    meta = controls[level_set]
    lo = num(meta.get("min"))
    hi = num(meta.get("max"))
    level_read = next((n for n in LEVEL_READ_NAMES if n in controls
                       and controls[n].get("type") in ("range", "value", "dimmer")), level_set)
    power = next((n for n in POWER_NAMES if n in controls and controls[n].get("type") == "switch"
                  and not controls[n].get("readonly")), None)
    return {"level_set": level_set, "level_read": level_read, "level_min": lo if lo is not None else 0,
            "level_max": hi if hi is not None and hi > 0 else 100, "power": power}


class Owned:
    """A lamp an engine drives right now."""

    def __init__(self, owner: str):
        self.owner = owner            # "alarm:<id>" or "night:<id>"
        self.level: float | None = None   # % we last sent
        self.k: float | None = None
        self.sent_at = 0.0            # monotonic time of our last command
        self.at = time.time()
        self.fading_out = False       # night light: going out smoothly


class Features:
    def __init__(self, svc):
        self.svc = svc
        self.owned: dict[str, Owned] = {}
        self.alarm_rt: dict[str, dict] = {}   # id -> {"date", "lamps": [...], "released": set, "test_until"}
        self.night_rt: dict[str, dict] = {}   # id -> {"last_motion", "lamps": set}
        self.sensor_state: dict[str, bool] = {}
        self.fades: dict[str, asyncio.Task] = {}   # lamp -> running night light fade

    # ---- config ------------------------------------------------------------
    @property
    def cfg(self) -> dict:
        return self.svc.cfg

    def alarms(self) -> list:
        return self.cfg.setdefault("alarms", [])

    def nights(self) -> list:
        return self.cfg.setdefault("nightlights", [])

    def outdoor(self) -> dict:
        return self.cfg.setdefault("outdoor", {"control": None, "dark_lux": 10, "bright_lux": 400})

    # ---- lamp access ---------------------------------------------------------
    def light(self, lamp_id: str) -> dict | None:
        dev = self.svc.reg.devices.get(lamp_id)
        return describe_light(dev) if dev else None

    def values(self, lamp_id: str) -> dict:
        return (self.svc.reg.devices.get(lamp_id) or {}).get("values", {})

    def level_now(self, lamp_id: str, li: dict) -> float | None:
        v = num(self.values(lamp_id).get(li["level_read"]))
        if v is None:
            return None
        span = li["level_max"] - li["level_min"]
        return (v - li["level_min"]) / span * 100 if span else v

    def is_on(self, lamp_id: str, li: dict) -> bool | None:
        vals = self.values(lamp_id)
        if li["power"] and vals.get(li["power"]) is not None:
            return str(vals[li["power"]]).strip() in ("1", "true")
        lv = self.level_now(lamp_id, li)
        return None if lv is None else lv > 0.5

    async def send(self, lamp_id: str, ctl: str, value: str) -> None:
        topic = f"/devices/{lamp_id}/controls/{ctl}/on"
        self.svc.echo.setdefault(topic, []).append((value, time.monotonic()))
        await self.svc.pub(topic, value, retain=False)

    async def set_colour(self, lamp_id: str, k: float) -> float | None:
        """Colour for a lamp HCL knows as CCT; returns the kelvin actually sent."""
        info = self.svc.lamp_info(lamp_id)
        if not info:
            return None
        lo, hi = info["hw_min"], info["hw_max"]
        k = max(lo, min(hi, k))
        value = str(int(round(1e6 / k))) if info["scale"] == "mired" else str(int(round(k)))
        rt = self.svc.rt_of(lamp_id)
        rt.last_sent_k = float(int(round(k)))   # HCL's readback check must not call this "manual"
        rt.grace_until = time.monotonic() + SETTLE_S
        await self.send(lamp_id, info["set_control"], value)
        return k

    async def set_level(self, lamp_id: str, li: dict, pct: float) -> None:
        pct = max(0.0, min(100.0, pct))
        raw = li["level_min"] + (li["level_max"] - li["level_min"]) * pct / 100
        await self.send(lamp_id, li["level_set"], str(int(round(raw))))

    async def power_off(self, lamp_id: str, li: dict) -> None:
        if li["power"]:
            await self.send(lamp_id, li["power"], "0")
        else:
            await self.set_level(lamp_id, li, 0)

    def take(self, lamp_id: str, owner: str) -> Owned:
        o = Owned(owner)
        self.owned[lamp_id] = o
        return o

    async def release(self, lamp_id: str, reason: str, hand_to_hcl: bool = True) -> None:
        o = self.owned.pop(lamp_id, None)
        if not o:
            return
        task = self.fades.pop(lamp_id, None)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
        log.info("%s: released by %s (%s)", self.svc.reg.title(lamp_id), o.owner, reason)
        kind, _, fid = o.owner.partition(":")
        if kind == "alarm" and fid in self.alarm_rt:
            self.alarm_rt[fid].setdefault("released", set()).add(lamp_id)
        if kind == "night" and fid in self.night_rt:
            self.night_rt[fid]["lamps"].discard(lamp_id)
        # HCL gets back this lamp and every lamp it held back for it (e.g. a group with this member)
        for hcl_lamp in self.cfg["lamps"]:
            if self.svc.overlaps(hcl_lamp, lamp_id) and not self.blocking_owner(hcl_lamp):
                if hand_to_hcl or hcl_lamp != lamp_id:
                    self.svc.hold(hcl_lamp)    # HCL sets the colour once the brightness settles

    def blocking_owner(self, lamp_id: str) -> str | None:
        """Owner of this lamp, or of any lamp a command to it would also reach (DALI groups)."""
        for lid, o in self.owned.items():
            if self.svc.overlaps(lid, lamp_id):
                return o.owner
        return None

    def owner_of(self, lamp_id: str) -> str | None:
        o = self.owned.get(lamp_id)
        return o.owner if o else None

    # ---- events from the service -------------------------------------------
    async def on_foreign_command(self, dev_id: str, ctl: str) -> None:
        """Someone else commanded a lamp we drive: it is theirs now."""
        if dev_id in self.owned:
            await self.release(dev_id, f"команда {ctl}")

    async def on_value(self, dev_id: str, ctl: str, payload: str) -> None:
        o = self.owned.get(dev_id)
        if o:
            li = self.light(dev_id)
            if li and time.monotonic() - o.sent_at > SETTLE_S:
                if ctl == li["power"] and str(payload).strip() in ("0", "false"):
                    await self.release(dev_id, "лампу выключили", hand_to_hcl=False)
                elif ctl == li["level_read"] and o.level is not None:
                    lv = self.level_now(dev_id, li)
                    if lv is not None and abs(lv - o.level) > LEVEL_TOL:
                        await self.release(dev_id, f"яркость изменили: {lv:.0f} % вместо {o.level:.0f} %")
        key = f"{dev_id}/{ctl}"
        for nl in self.nights():
            for s in nl.get("sensors", []):
                if s.get("control") == key:
                    await self.on_sensor(nl, s, payload)

    # ---- outdoor light -------------------------------------------------------
    def outdoor_lux(self) -> float | None:
        ctl = self.outdoor().get("control")
        if not ctl or "/" not in ctl:
            return None
        dev, _, c = ctl.partition("/")
        return num(self.values(dev).get(c))

    def is_dark(self) -> bool:
        """Dark outside: by the outdoor sensor if there is one, else the sun below the horizon."""
        lux = self.outdoor_lux()
        if lux is not None:
            return lux < float(self.outdoor().get("dark_lux") or 10)
        sun = self.svc.sun.get("values", {}) if self.svc.sun else {}
        alt = sun.get("sunAltitude")
        return alt is None or alt < -0.833

    def is_bright(self) -> bool:
        lux = self.outdoor_lux()
        return lux is not None and lux >= float(self.outdoor().get("bright_lux") or 400)

    # ---- alarm -----------------------------------------------------------------
    def alarm_window(self, a: dict, day: date) -> tuple[datetime, datetime] | None:
        """(start, wake) of the alarm whose wake-up falls on this local day, or None."""
        tz = self.svc.tz()
        if a.get("mode") == "sun":
            if not self.svc.located():
                return None
            loc = self.cfg["location"]
            noon = datetime(day.year, day.month, day.day, 12, tzinfo=tz)
            import suncalc
            rise = suncalc.get_times(noon, float(loc["latitude"]), float(loc["longitude"])).get("sunrise")
            if rise is None:
                return None
            wake = rise.astimezone(tz) + timedelta(minutes=float(a.get("sun_offset_min") or 0))
            if wake.date() != day:
                return None
            nb = parse_hhmm(a.get("not_before") or "")
            if nb and (wake.hour, wake.minute) < nb:
                wake = wake.replace(hour=nb[0], minute=nb[1], second=0, microsecond=0)
        else:
            hm = parse_hhmm(a.get("time"))
            if not hm:
                return None
            wake = datetime(day.year, day.month, day.day, hm[0], hm[1], tzinfo=tz)
        days = a.get("days")
        if days is not None and len(days) and wake.isoweekday() not in days:
            return None
        start = wake - timedelta(minutes=max(1.0, float(a.get("duration_min") or 30)))
        return start, wake

    def next_alarm(self, a: dict, now: datetime) -> tuple[datetime, datetime] | None:
        for i in range(-1, 9):
            w = self.alarm_window(a, (now + timedelta(days=i)).date())
            if w and w[1] + timedelta(minutes=self.alarm_tail_min(a)) > now:
                return w
        return None

    @staticmethod
    def alarm_tail_min(a: dict) -> float:
        return float(a.get("off_after_min") or 0)

    def alarm_colour(self, a: dict, p: float) -> float:
        k0 = float(a.get("start_k") or 1800)
        k1 = a.get("end_k")
        if not k1:
            k1 = self.svc.target_k or 4000      # "как HCL": the colour HCL wants right now
        k1 = float(k1)
        m = 1e6 / k0 + (1e6 / k1 - 1e6 / k0) * p   # straight line in mired looks even to the eye
        return 1e6 / m

    async def alarm_tick(self, a: dict, now: datetime) -> None:
        aid = a["id"]
        rt = self.alarm_rt.setdefault(aid, {})
        # a run in progress (scheduled or test) follows its own stored window
        if rt.get("date") and not rt.get("finished"):
            if now >= rt["end"]:
                await self.alarm_finish(a, rt, now)
                return
            await self.alarm_ramp(a, rt, now)
            return
        if not a.get("enabled", True):
            return
        w = self.next_alarm(a, now)
        if not w:
            return
        start, wake = w
        key = wake.date().isoformat()
        if rt.get("date") == key or not (start <= now < wake + timedelta(minutes=self.alarm_tail_min(a))):
            return
        end = wake + timedelta(minutes=self.alarm_tail_min(a))
        if a.get("skip_if_bright") and self.is_bright():
            rt.update({"date": key, "lamps": [], "finished": True, "skipped": "на улице уже светло"})
            log.info("Alarm %s skipped: it is already bright outside (%s lx)", a.get("name"), self.outdoor_lux())
            return
        await self.alarm_begin(a, rt, key, start, wake, end, test=False)
        await self.alarm_ramp(a, rt, now)

    async def alarm_begin(self, a, rt, key, start, wake, end, test: bool, lamps=None) -> None:
        """Take the lamps that are off now (a lamp already on means someone is up)."""
        aid = a["id"]
        taken, was_on = [], []
        for lamp_id in (lamps if lamps is not None else a.get("lamps", [])):
            li = self.light(lamp_id)
            if not li or (lamp_id in self.owned and self.owner_of(lamp_id) != f"alarm:{aid}"):
                continue
            on = self.is_on(lamp_id, li)
            if on and not test and lamps is None:
                continue
            if on:
                was_on.append(lamp_id)
            self.take(lamp_id, f"alarm:{aid}")
            taken.append(lamp_id)
        rt.clear()
        rt.update({"date": key, "lamps": taken, "was_on": was_on, "finished": False, "skipped": None,
                   "start": start, "wake": wake, "end": end, "test": test})
        self.svc.save_state()
        log.info("Alarm %s: sunrise until %s on %d lamp(s)%s", a.get("name"), wake.strftime("%H:%M"),
                 len(taken), " (test)" if test else "")

    async def alarm_ramp(self, a: dict, rt: dict, now: datetime) -> None:
        aid = a["id"]
        start, wake = rt["start"], rt["wake"]
        span = (wake - start).total_seconds()
        p = min(1.0, max(0.0, (now - start).total_seconds() / span)) if span > 0 else 1.0
        target = float(a.get("level") or 100)
        level = round(1 + (target - 1) * p)      # DALI's log curve makes this an exponential sunrise
        k = self.alarm_colour(a, p)
        mono = time.monotonic()
        for lamp_id in rt["lamps"]:
            o = self.owned.get(lamp_id)
            if not o or o.owner != f"alarm:{aid}":
                continue
            li = self.light(lamp_id)
            if not li:
                continue
            if o.sent_at and mono - o.sent_at < ALARM_MIN_STEP_S:
                continue
            changed = False
            if o.k is None or abs(k - o.k) >= 25 or (p >= 1 and abs(k - o.k) >= 1):
                sent = await self.set_colour(lamp_id, k)   # colour first: DT8 ACTIVATE would stop a running fade
                if sent is not None:
                    o.k = round(sent)
                    changed = True
            if o.level is None or level != o.level:
                await self.set_level(lamp_id, li, level)
                o.level = level
                changed = True
            if changed:
                o.sent_at = mono

    async def alarm_finish(self, a: dict, rt: dict, now: datetime) -> None:
        if rt.get("finished"):
            return
        rt["finished"] = True
        test = rt.get("test")
        off = self.alarm_tail_min(a) > 0 and not test
        for lamp_id in rt.get("lamps", []):
            o = self.owned.get(lamp_id)
            if not o or o.owner != f"alarm:{a['id']}":
                continue
            li = self.light(lamp_id)
            if li and (off or (test and lamp_id not in rt.get("was_on", []))):
                await self.power_off(lamp_id, li)
                await self.release(lamp_id, "будильник закончился, свет выключен", hand_to_hcl=False)
            else:
                await self.release(lamp_id, "рассвет закончился")
        if test:
            rt.clear()
        self.svc.save_state()
        log.info("Alarm %s finished", a.get("name"))

    async def alarm_test(self, aid: str, seconds: int = 60) -> None:
        """Run the whole sunrise in `seconds`, then put the lamps back as they were."""
        a = next((x for x in self.alarms() if x["id"] == aid), None)
        if not a:
            return
        await self.alarm_stop(aid)
        now = datetime.now(self.svc.tz())
        wake = now + timedelta(seconds=seconds)
        await self.alarm_begin(a, self.alarm_rt.setdefault(aid, {}), f"test-{now.timestamp()}",
                               now, wake, wake + timedelta(seconds=15), test=True, lamps=list(a.get("lamps", [])))

    async def alarm_stop(self, aid: str) -> None:
        rt = self.alarm_rt.get(aid)
        if not rt or rt.get("finished") or not rt.get("date"):
            return
        for lamp_id in list(rt.get("lamps", [])):
            if self.owner_of(lamp_id) == f"alarm:{aid}":
                await self.release(lamp_id, "будильник остановлен")
        rt["finished"] = True
        if rt.get("test"):
            rt.clear()
        self.svc.save_state()

    # ---- persistence: a run survives a service restart ----------------------------
    def dump(self) -> dict:
        runs = {}
        for aid, rt in self.alarm_rt.items():
            if rt.get("date") and not rt.get("finished") and not rt.get("test"):
                runs[aid] = {"date": rt["date"], "lamps": rt["lamps"], "start": rt["start"].timestamp(),
                             "wake": rt["wake"].timestamp(), "end": rt["end"].timestamp()}
            elif rt.get("date") and not rt.get("test"):
                runs[aid] = {"date": rt["date"], "finished": True}
        nights = {nid: sorted(rt["lamps"]) for nid, rt in self.night_rt.items() if rt["lamps"]}
        return {"alarms": runs, "nights": nights}

    def load(self, st: dict) -> None:
        tz = self.svc.tz()
        for aid, r in (st.get("alarms") or {}).items():
            if r.get("finished"):
                self.alarm_rt[aid] = {"date": r["date"], "finished": True, "lamps": []}
                continue
            try:
                start, wake, end = (datetime.fromtimestamp(r[k], tz) for k in ("start", "wake", "end"))
            except (KeyError, TypeError, ValueError):
                continue
            self.alarm_rt[aid] = {"date": r["date"], "lamps": list(r.get("lamps", [])), "was_on": [],
                                  "finished": False, "start": start, "wake": wake, "end": end, "test": False}
            for lamp_id in r.get("lamps", []):
                self.take(lamp_id, f"alarm:{aid}")
        for nid, lamps in (st.get("nights") or {}).items():
            rt = self.night_rt.setdefault(nid, {"last_motion": time.time(), "lamps": set()})
            for lamp_id in lamps:
                self.take(lamp_id, f"night:{nid}").sent_at = time.monotonic()
                rt["lamps"].add(lamp_id)

    # ---- night light -----------------------------------------------------------
    def sensor_active(self, s: dict, payload) -> bool:
        p = str(payload).strip().lower()
        if p in ("true", "on"):
            return True
        v = num(p)
        if v is None:
            return False
        thr = num(s.get("threshold"))
        return v > (thr if thr is not None else 0)

    def night_period(self, nl: dict, now: datetime) -> bool:
        mode = nl.get("period") or "dark"
        if mode == "always":
            return True
        if mode == "time":
            a, b = parse_hhmm(nl.get("from")), parse_hhmm(nl.get("to"))
            if not a or not b:
                return False
            t = (now.hour, now.minute)
            return a <= t < b if a <= b else (t >= a or t < b)
        return self.is_dark()

    # ---- smooth on / off -------------------------------------------------------
    def start_fade(self, lamp_id: str, coro) -> None:
        old = self.fades.pop(lamp_id, None)
        if old and not old.done():
            old.cancel()
        task = asyncio.create_task(coro)
        self.fades[lamp_id] = task
        task.add_done_callback(lambda t, k=lamp_id: self.fades.get(k) is t and self.fades.pop(k, None))

    async def fade(self, lamp_id: str, owner: str, to: float, seconds: float, off_at_end: bool = False) -> None:
        """Brightness from where we left it to `to` in small steps; stops at once if the lamp is not ours."""
        try:
            o = self.owned.get(lamp_id)
            li = self.light(lamp_id)
            if not o or o.owner != owner or not li:
                return
            start = o.level if o.level is not None else 1.0
            steps = max(1, int(round(seconds / FADE_STEP_S)))
            for i in range(1, steps + 1):
                if self.owner_of(lamp_id) != owner:
                    return      # someone took the lamp: it is theirs now
                level = round(start + (to - start) * i / steps)
                if level != o.level:
                    await self.set_level(lamp_id, li, max(1, level))
                    o.level = max(1, level)
                    o.sent_at = time.monotonic()
                if i < steps:
                    await asyncio.sleep(seconds / steps)
            if off_at_end and self.owner_of(lamp_id) == owner:
                await self.power_off(lamp_id, li)
                await self.release(lamp_id, "движения нет, подсветка выключена", hand_to_hcl=False)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("night light fade %s", lamp_id)

    def is_dali(self, lamp_id: str) -> bool:
        return (self.svc.reg.devices.get(lamp_id) or {}).get("driver") == "wb-mqtt-dali"

    def dali_fade_s(self, lamp_id: str) -> float:
        """Longest fade time stored in the lamp (or in a group's members); 0 if unknown."""
        return (self.svc.dali_fade.get(lamp_id) or (0, 0))[1]

    async def dali_off(self, lamp_id: str, owner: str) -> None:
        """Level 0 lets a DALI lamp go out with its own fade time (OFF would be instant)."""
        try:
            li = self.light(lamp_id)
            o = self.owned.get(lamp_id)
            if not li or not o or o.owner != owner:
                return
            await self.set_level(lamp_id, li, 0)
            o.level = 0
            o.sent_at = time.monotonic()
            await asyncio.sleep(self.dali_fade_s(lamp_id) + 1)
            if self.owner_of(lamp_id) == owner:
                await self.release(lamp_id, "движения нет, подсветка выключена", hand_to_hcl=False)
        except asyncio.CancelledError:
            pass

    def fading_out(self, lamp_id: str) -> bool:
        o = self.owned.get(lamp_id)
        return bool(o and getattr(o, "fading_out", False))

    async def on_sensor(self, nl: dict, s: dict, payload) -> None:
        active = self.sensor_active(s, payload)
        key = f"{nl['id']}|{s.get('control')}"
        was = self.sensor_state.get(key)
        self.sensor_state[key] = active
        if not active or not nl.get("enabled", True):
            return   # retained values from before the start never get here: the service is not ready yet
        rt = self.night_rt.setdefault(nl["id"], {"last_motion": 0.0, "lamps": set()})
        rt["last_motion"] = time.time()
        if was:
            return   # still the same motion: the timer is extended, nothing to send
        now = datetime.now(self.svc.tz())
        nid, owner = nl["id"], f"night:{nl['id']}"
        level = float(nl.get("level") or 10)
        fade_in = max(0.0, float(nl.get("fade_in_s") if nl.get("fade_in_s") is not None else 3))
        for lamp_id in nl.get("lamps", []):
            o = self.owned.get(lamp_id)
            if o and o.owner == owner:
                if getattr(o, "fading_out", False):     # motion while it was going out: back up
                    o.fading_out = False
                    if self.is_dali(lamp_id):
                        task = self.fades.pop(lamp_id, None)
                        if task and not task.done():
                            task.cancel()
                        li = self.light(lamp_id)
                        if li:
                            await self.set_level(lamp_id, li, level)
                            o.level, o.sent_at = level, time.monotonic()
                    else:
                        self.start_fade(lamp_id, self.fade(lamp_id, owner, level, fade_in))
                continue
        if not self.night_period(nl, now):
            return
        for lamp_id in nl.get("lamps", []):
            li = self.light(lamp_id)
            if not li:
                continue
            o = self.owned.get(lamp_id)
            if o or self.is_on(lamp_id, li):
                continue     # already lit, by someone, the alarm or this light: leave it
            o = self.take(lamp_id, owner)
            k = nl.get("colour_k")
            info = self.svc.lamp_info(lamp_id)
            if info:
                sent = await self.set_colour(lamp_id, float(k) if k else info["hw_min"])
                o.k = round(sent) if sent else None
            rt["lamps"].add(lamp_id)
            if self.is_dali(lamp_id):
                # one command: the lamp itself fades up with its stored fade time, the bus stays quiet
                o.level = level
                await self.set_level(lamp_id, li, level)
                o.sent_at = time.monotonic()
            elif fade_in > 0:
                o.level = 1.0
                await self.set_level(lamp_id, li, 1)       # on at the lowest level, then up
                o.sent_at = time.monotonic()
                self.start_fade(lamp_id, self.fade(lamp_id, owner, level, fade_in))
            else:
                o.level = level
                await self.set_level(lamp_id, li, level)
                o.sent_at = time.monotonic()
            how = f"DALI fade {self.dali_fade_s(lamp_id):g} s" if self.is_dali(lamp_id) else f"in {fade_in:g} s"
            log.info("Night light %s: %s on, %d %% (%s)", nl.get("name"), self.svc.reg.title(lamp_id), level, how)

    def any_sensor_active(self, nl: dict) -> bool:
        return any(self.sensor_state.get(f"{nl['id']}|{s.get('control')}") for s in nl.get("sensors", []))

    async def night_tick(self, nl: dict) -> None:
        rt = self.night_rt.get(nl["id"])
        if not rt or not rt["lamps"]:
            return
        timeout = max(10.0, float(nl.get("timeout_s") or 120))
        if self.any_sensor_active(nl) or time.time() - rt["last_motion"] < timeout:
            return
        owner = f"night:{nl['id']}"
        fade_out = max(0.0, float(nl.get("fade_out_s") if nl.get("fade_out_s") is not None else 5))
        for lamp_id in list(rt["lamps"]):
            o = self.owned.get(lamp_id)
            li = self.light(lamp_id)
            if not o or o.owner != owner or not li:
                rt["lamps"].discard(lamp_id)
                continue
            if getattr(o, "fading_out", False):
                continue                       # already going out
            if self.is_dali(lamp_id):
                o.fading_out = True
                self.start_fade(lamp_id, self.dali_off(lamp_id, owner))
            elif fade_out > 0:
                o.fading_out = True
                self.start_fade(lamp_id, self.fade(lamp_id, owner, 1, fade_out, off_at_end=True))
            else:
                await self.power_off(lamp_id, li)
                await self.release(lamp_id, "движения нет, подсветка выключена", hand_to_hcl=False)

    async def night_off(self, nid: str) -> None:
        nl = next((x for x in self.nights() if x["id"] == nid), None)
        rt = self.night_rt.get(nid)
        if not nl or not rt:
            return
        rt["last_motion"] = 0
        self.sensor_state = {k: v for k, v in self.sensor_state.items() if not k.startswith(nid + "|")}
        await self.night_tick(nl)

    # ---- loop ----------------------------------------------------------------
    async def tick(self) -> None:
        now = datetime.now(self.svc.tz())
        for a in list(self.alarms()):
            try:
                await self.alarm_tick(a, now)
            except Exception:
                log.exception("alarm %s", a.get("name"))
        for nl in list(self.nights()):
            try:
                await self.night_tick(nl)
            except Exception:
                log.exception("night light %s", nl.get("name"))

    # ---- views for the web UI -------------------------------------------------
    def alarm_view(self, a: dict) -> dict:
        now = datetime.now(self.svc.tz())
        rt = self.alarm_rt.get(a["id"], {})
        v = dict(a)
        w = self.next_alarm(a, now) if a.get("enabled", True) else None
        if w and rt.get("date") == w[1].date().isoformat() and rt.get("finished"):
            w = self.next_alarm(a, w[1] + timedelta(minutes=self.alarm_tail_min(a), seconds=1))
        v["next_start"] = w[0].timestamp() if w else None
        v["next_wake"] = w[1].timestamp() if w else None
        active = bool(rt.get("date")) and not rt.get("finished")
        v["running"] = active and not rt.get("test")
        v["testing"] = active and bool(rt.get("test"))
        v["lit"] = [x for x in rt.get("lamps", []) if self.owner_of(x) == f"alarm:{a['id']}"] if active else []
        v["skipped"] = rt.get("skipped")
        return v

    def night_view(self, nl: dict) -> dict:
        rt = self.night_rt.get(nl["id"], {"last_motion": 0, "lamps": set()})
        v = dict(nl)
        v["lit"] = sorted(rt["lamps"])
        v["last_motion"] = rt["last_motion"] or None
        v["motion"] = self.any_sensor_active(nl)
        v["in_period"] = self.night_period(nl, datetime.now(self.svc.tz()))
        return v

    def lights_view(self) -> list:
        out = []
        for dev_id, dev in self.svc.reg.devices.items():
            if dev_id in self.svc.OWN:
                continue
            li = describe_light(dev)
            if not li:
                continue
            out.append({"id": dev_id, "title": self.svc.reg.title(dev_id),
                        "cct": self.svc.lamp_info(dev_id) is not None,
                        "on": self.is_on(dev_id, li), "level": self.level_now(dev_id, li),
                        "dali": self.is_dali(dev_id), "fade": self.svc.dali_fade.get(dev_id),
                        "owner": self.owner_of(dev_id)})
        out.sort(key=lambda x: x["title"].lower())
        return out

    def controls_view(self) -> list:
        """Every readable switch/value control, for the sensor pickers."""
        out = []
        for dev_id, dev in self.svc.reg.devices.items():
            if dev_id in self.svc.OWN:
                continue
            for ctl, m in dev.get("controls", {}).items():
                if m.get("type") in ("pushbutton", "text", "rgb", None):
                    continue     # WB value types are many (lux, temperature, concentration…): keep all but these
                t = m.get("title")
                t = (t.get("ru") or t.get("en")) if isinstance(t, dict) else (t or ctl)
                kind = None
                words = f"{ctl} {t}"
                if MOTION_RE.search(words) and m.get("readonly", True) is not False:
                    kind = "motion"
                elif m.get("type") == "lux" or str(m.get("units") or "").lower() in ("lx", "lux", "лк") or LUX_RE.search(words):
                    kind = "lux"
                out.append({"id": f"{dev_id}/{ctl}", "title": f"{self.svc.reg.title(dev_id)} | {t}",
                            "type": m.get("type"), "units": m.get("units"), "kind": kind,
                            "value": dev.get("values", {}).get(ctl)})
        out.sort(key=lambda x: x["title"].lower())
        return out

    # ---- API ---------------------------------------------------------------------
    def clean_alarm(self, b: dict, old: dict | None) -> dict:
        a = dict(old or {"id": new_id()})
        a["name"] = str(b.get("name") or a.get("name") or "Будильник")[:60]
        a["enabled"] = bool(b.get("enabled", a.get("enabled", True)))
        a["mode"] = "sun" if b.get("mode") == "sun" else "time"
        if a["mode"] == "time" and not parse_hhmm(b.get("time")):
            raise ValueError("Укажите время пробуждения в виде ЧЧ:ММ")
        a["time"] = b.get("time") or a.get("time") or "07:00"
        a["not_before"] = b.get("not_before") if parse_hhmm(b.get("not_before") or "") else None
        a["sun_offset_min"] = max(-180, min(180, int(num(b.get("sun_offset_min")) or 0)))
        days = [int(d) for d in (b.get("days") or []) if str(d).isdigit() and 1 <= int(d) <= 7]
        a["days"] = sorted(set(days))
        a["duration_min"] = max(5, min(120, int(num(b.get("duration_min")) or 30)))
        a["level"] = max(5, min(100, int(num(b.get("level")) or 100)))
        a["start_k"] = max(1000, min(10000, int(num(b.get("start_k")) or 1800)))
        ek = num(b.get("end_k"))
        a["end_k"] = max(1000, min(10000, int(ek))) if ek else None
        a["off_after_min"] = max(0, min(240, int(num(b.get("off_after_min")) or 0)))
        a["skip_if_bright"] = bool(b.get("skip_if_bright"))
        a["lamps"] = [x for x in (b.get("lamps") or []) if isinstance(x, str)][:32]
        if not a["lamps"]:
            raise ValueError("Выберите хотя бы одну лампу")
        return a

    def clean_night(self, b: dict, old: dict | None) -> dict:
        nl = dict(old or {"id": new_id()})
        nl["name"] = str(b.get("name") or nl.get("name") or "Подсветка")[:60]
        nl["enabled"] = bool(b.get("enabled", nl.get("enabled", True)))
        sensors = []
        for s in b.get("sensors") or []:
            ctl = str((s or {}).get("control") or "").strip()
            if "/" in ctl:
                thr = num(s.get("threshold"))
                sensors.append({"control": ctl, "threshold": thr})
        if not sensors:
            raise ValueError("Выберите датчик движения")
        nl["sensors"] = sensors[:8]
        nl["lamps"] = [x for x in (b.get("lamps") or []) if isinstance(x, str)][:32]
        if not nl["lamps"]:
            raise ValueError("Выберите хотя бы одну лампу")
        nl["level"] = max(1, min(100, int(num(b.get("level")) or 10)))
        ck = num(b.get("colour_k"))
        nl["colour_k"] = max(1000, min(10000, int(ck))) if ck else None
        nl["period"] = b.get("period") if b.get("period") in ("dark", "time", "always") else "dark"
        nl["from"] = b.get("from") if parse_hhmm(b.get("from") or "") else "23:00"
        nl["to"] = b.get("to") if parse_hhmm(b.get("to") or "") else "07:00"
        nl["timeout_s"] = max(10, min(3600, int(num(b.get("timeout_s")) or 120)))
        for key, default in (("fade_in_s", 3), ("fade_out_s", 5)):
            v = num(b.get(key))
            nl[key] = max(0, min(60, v if v is not None else default))
        return nl
