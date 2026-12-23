"""A model of one house for replaying days through the real integration.

Two heaters on one surplus: "Downstairs" (1200 W, normal target 42 C, boost on)
and "Upstairs" (1850 W, 48 C, boost off), both with a 65 C boost target and a
70 C forecast pre-heat, as on the install the recorded days come from. What the
integration cannot see is modelled; the rest is recorded:

- house load without the heaters, the home power source and tomorrow's
  forecast: recorded.
- the array's potential: the recorded PV where the array was not held back;
  where it was (the recorded `curtailed`, or the pack charging at its taper
  limit), the larger of the recorded PV and a line between the nearest unheld
  samples, plus `pv_extra` for sensitivity.
- the pack: 25.6 kWh, its charge limited by a taper measured from a week of
  history (TAPER). On a recorded day its state of charge follows the recorded
  one plus the difference the simulated heaters make; on a scripted day
  (rows marked "synthetic") it is integrated. The grid covers the shortfall
  while the source is Utility or Generator.
- the excess detector: a port of felicity_solar's _compute_excess with that
  install's options (3 min delays, 500 W, cutoff 95 lowered to 88 by a clip
  level of 90).
- the surplus power sensor: pack power less import, 100 W steps, a -1000 W
  floor, `curtailed` after 60 s held back.
- the tanks: the recorded temperature change while the recorded element was
  off, the measured standing loss while it was on, plus the simulated
  element's heat (HEAT_KPH, measured). Downstairs reports on 0.5 K moves (or
  25 min), upstairs every 20 s, as their sensors did.

Calibrated on 2026-12-16: the detector was on 186 minutes against 192
recorded, with the same shape of failed upstairs probes. Days where people
changed modes by hand, or a load balancer shed a heater, do not reproduce:
neither is modelled.
"""

from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from freezegun import freeze_time
from homeassistant.const import STATE_OFF, STATE_ON
import pytest
import homeassistant.util.dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.generic_water_heater import fleet as fleet_module
from tests.test_integration_setup import (
    DOWNSTAIRS_SENSOR,
    DOWNSTAIRS_SWITCH,
    PV_EXCESS,
    UPSTAIRS_SENSOR,
    UPSTAIRS_SWITCH,
    build_entry,
)

DAYS_DIR = Path(__file__).parent / "days"
SPARE = "sensor.pv_surplus_power"
SOURCE = "sensor.home_power_source"
FORECAST = "sensor.energy_production_tomorrow"
UP_METER = "sensor.upstairs_power"
DOWN_METER = "sensor.downstairs_power"
STEP = 10

DRAW = {"down": 1200.0, "up": 1850.0}
HEAT_KPH = {"down": 5.0, "up": 7.5}
IDLE_KPH = {"down": -0.85, "up": -0.72}
CAPACITY_WH = 25600.0
TAPER = [(93, 4300), (94, 3200), (95, 2700), (96, 2700), (97, 2100), (98, 1600),
         (99, 1060), (100, 300)]


def taper(soc: float) -> float:
    if soc < 93:
        return 5000.0
    for level, watts in TAPER:
        if soc < level + 1:
            return float(watts)
    return 300.0


def pv_potential(rows, pv_extra=0.0):
    """Recorded PV where not held back; interpolated (floored at recorded) where held."""
    held = []
    for r in rows:
        soc = r["soc"] or 0
        batt = r["batt"] or 0
        held.append(bool(r["curt"]) or (soc >= 93 and batt >= 0.8 * taper(soc)))
    pot = [None] * len(rows)
    free = [i for i, h in enumerate(held) if not h]
    for i in free:
        pot[i] = rows[i]["pv"]
    j = 0
    for i, h in enumerate(held):
        if not h:
            continue
        while j + 1 < len(free) and free[j + 1] < i:
            j += 1
        left = free[j] if free and free[j] < i else None
        right = next((k for k in free[j:] if k > i), None) if free else None
        if left is not None and right is not None:
            f = (i - left) / (right - left)
            line = rows[left]["pv"] * (1 - f) + rows[right]["pv"] * f
        elif left is not None:
            line = rows[left]["pv"]
        elif right is not None:
            line = rows[right]["pv"]
        else:
            line = rows[i]["pv"]
        pot[i] = max(rows[i]["pv"], line) + pv_extra
    return pot, held


class House:
    def __init__(self, hass, rows, pv_extra=0.0):
        self.hass = hass
        self.rows = rows
        self.pot, self.held_rec = pv_potential(rows, pv_extra)
        self.soc_offset = 0.0
        self.soc = next(r["soc"] for r in rows if r["soc"] is not None)
        self.last_soc_rec = self.soc
        self.temp = {"down": rows[0]["ds_t"], "up": rows[0]["us_t"]}
        self.published = {"down": None, "up": None}
        self.published_at = {"down": 0.0, "up": 0.0}
        self.exc_state = "OFF"
        self.on_since = None
        self.off_since = None
        self.held_since = None
        self.curtailed = False
        self.log = []
        self.metrics = {"batt_wh_heaters": 0.0, "detector_on_s": 0, "grid_wh_heaters": 0.0}

    def switch_on(self, which):
        sw = DOWNSTAIRS_SWITCH if which == "down" else UPSTAIRS_SWITCH
        return self.hass.states.get(sw).state == STATE_ON

    def step(self, i, now_ts):
        r = self.rows[i]
        nxt = self.rows[min(i + 1, len(self.rows) - 1)]
        hours = STEP / 3600
        on = {k: self.switch_on(k) for k in ("down", "up")}
        rec_on = {"down": r["ds_on"], "up": r["us_on"]}
        # tanks: the recorded change while the recorded element was off; the
        # measured standing loss while it was on (its draws are not separable)
        for k, key in (("down", "ds_t"), ("up", "us_t")):
            if r[key] is None or nxt[key] is None or self.temp[k] is None:
                self.temp[k] = self.temp[k] if self.temp[k] is not None else r[key]
                continue
            loss = IDLE_KPH[k] * hours if rec_on[k] else (nxt[key] - r[key])
            self.temp[k] += loss + (HEAT_KPH[k] * hours if on[k] else 0)
        # supply: the same model run with the recorded heaters and with the
        # simulated ones; the pack follows the recorded SoC plus the difference
        heaters = sum(DRAW[k] for k in on if on[k])
        rec_heaters = (r["ds_m"] or 0) + (r["us_m"] or 0)
        grid = r["src"] in ("Utility", "Generator")
        pot = self.pot[i]
        if r["soc"] is not None:
            self.last_soc_rec = r["soc"]
        synthetic = bool(r.get("synthetic"))
        if synthetic:
            soc_now = self.soc
        else:
            soc_now = min(100.0, max(0.0, self.last_soc_rec + self.soc_offset))
        limit = taper(soc_now)
        rec_imp = max(0.0, r["load"] - r["pv"] - max(-(r["batt"] or 0), 0)) if grid else 0.0

        def flows(draw):
            balance = pot - r["house"] - draw
            if grid:
                imp = max(0.0, rec_imp + (draw - rec_heaters))
                return max(0.0, min(balance, limit)), 0.0, imp, balance > limit + 50
            if balance >= 0:
                return min(balance, limit), 0.0, 0.0, balance > limit + 50
            return 0.0, -balance, 0.0, False

        charge, dis, imp, held_back = flows(heaters)
        c_r, d_r, _, _ = flows(rec_heaters)
        self.soc_offset += ((charge * 0.95 - dis / 0.95) - (c_r * 0.95 - d_r / 0.95)) * hours / CAPACITY_WH * 100
        if synthetic:
            self.soc = min(100.0, max(0.0, soc_now + (charge * 0.95 - dis / 0.95) * hours / CAPACITY_WH * 100))
        else:
            self.soc = soc_now
        if heaters:
            paid = min(dis + imp, heaters)
            self.metrics["grid_wh_heaters" if grid else "batt_wh_heaters"] += paid * hours
        # detector (felicity_solar._compute_excess with the install's options)
        pv_used = min(pot, r["house"] + heaters + charge)
        sun_up = pv_used >= 100
        shortfall = dis + imp
        quiet = sun_up and shortfall < 100
        charging = charge > 50
        soc_i = round(self.soc)
        full = soc_i == 100 or (soc_i >= 98 and not charging)
        clipped = held_back and soc_i >= 90
        saturated = quiet and (full or clipped)
        should_stop = shortfall > 500 or soc_i < 88 or not sun_up
        if not (quiet and (full or held_back)):
            self.held_since = None
            self.curtailed = False
        elif self.held_since is None:
            self.held_since = now_ts
        elif now_ts - self.held_since >= 60:
            self.curtailed = True
        if self.exc_state == "OFF":
            self.off_since = None
            if saturated:
                if self.on_since is None:
                    self.on_since = now_ts
                elif now_ts - self.on_since >= 180:
                    self.exc_state = "ON"
            else:
                self.on_since = None
        else:
            self.on_since = None
            if should_stop:
                if self.off_since is None:
                    self.off_since = now_ts
                elif now_ts - self.off_since >= 180:
                    self.exc_state = "OFF"
            else:
                self.off_since = None
        if self.exc_state == "ON":
            self.metrics["detector_on_s"] += STEP
        spare = charge - dis - imp
        spare = max(-1000, int(round(spare / 100) * 100))
        if not sun_up and pot < 100:
            spare = -1000
        st = self.hass.states
        st.async_set(PV_EXCESS, STATE_ON if self.exc_state == "ON" else STATE_OFF)
        st.async_set(SPARE, str(spare), {"unit_of_measurement": "W", "device_class": "power",
                                         "curtailed": self.curtailed})
        st.async_set(SOURCE, r["src"] or "unknown")
        if r["fc"] is not None:
            st.async_set(FORECAST, str(r["fc"]), {"unit_of_measurement": "kWh"})
        for k, meter in (("down", DOWN_METER), ("up", UP_METER)):
            st.async_set(meter, str(int(DRAW[k]) if on[k] else 0),
                         {"unit_of_measurement": "W", "device_class": "power"})
        # temperature reports
        for k, sensor in (("down", DOWNSTAIRS_SENSOR), ("up", UPSTAIRS_SENSOR)):
            t = self.temp[k]
            if t is None:
                continue
            last = self.published[k]
            due = (last is None
                   or (k == "down" and (abs(t - last) >= 0.5 or now_ts - self.published_at[k] >= 1500))
                   or (k == "up" and now_ts - self.published_at[k] >= 20))
            if due:
                val = round(t, 2) if k == "down" else round(t, 1)
                self.published[k] = val
                self.published_at[k] = now_ts
                st.async_set(sensor, str(val), {"device_class": "temperature",
                                                "unit_of_measurement": "°C"})
        return {"spare": spare, "exc": self.exc_state, "soc": self.soc, "curt": self.curtailed,
                "pot": pot, "house": r["house"], "src": r["src"]}


async def setup_house(hass, rows, *, give_way=True):
    common = {
        "eco_mode_template_condition": "",
        "surplus_entity": PV_EXCESS,
        "surplus_state": "on",
        "surplus_power_entity": SPARE,
        "utility_entity": SOURCE,
        "utility_state": "Utility",
        "utility_hold_seconds": 45,
        "eco_input_dropout_seconds": 90,
        "surplus_boost_target_temperature": 65,
        "enable_forecast_preheat": True,
        "forecast_entity": FORECAST,
        "forecast_preheat_target_temperature": 70,
        "enable_legionella_sensor": False,
        "enable_max_temp_history_sensor": False,
        "enable_hot_water_in_use": False,
        "enable_element_fault": False,
        "enable_heat_up_rate": False,
        "enable_energy_split": False,
        "max_temp": 60,
        "min_temp": 40,
        "surplus_boost_give_way": give_way,
    }
    r0 = rows[0]
    hass.states.async_set(SOURCE, r0["src"] or "unknown")
    hass.states.async_set(FORECAST, str(r0["fc"] or 20), {"unit_of_measurement": "kWh"})
    hass.states.async_set(SPARE, "-1000", {"unit_of_measurement": "W", "device_class": "power",
                                           "curtailed": False})
    hass.states.async_set(DOWNSTAIRS_SENSOR, str(r0["ds_t"]), {"device_class": "temperature"})
    hass.states.async_set(UPSTAIRS_SENSOR, str(r0["us_t"]), {"device_class": "temperature"})
    for meter in (UP_METER, DOWN_METER):
        hass.states.async_set(meter, "0", {"unit_of_measurement": "W", "device_class": "power"})
    up = build_entry(
        "Upstairs", UPSTAIRS_SWITCH, UPSTAIRS_SENSOR, 60.0, target_temp=48.0,
        cold_tolerance=2.0, hot_tolerance=3.0,
        **{**common, "power_sensor": UP_METER, "forecast_min_kwh": 25,
           "smart_eco_manual_off_resume_hours": 3,
           "min_on_duration": {"seconds": 2}, "min_off_duration": {"seconds": 120}},
    )
    down = build_entry(
        "Downstairs", DOWNSTAIRS_SWITCH, DOWNSTAIRS_SENSOR, 60.0, target_temp=42.0,
        cold_tolerance=0.0, hot_tolerance=2.0,
        **{**common, "power_sensor": DOWN_METER, "forecast_min_kwh": 30,
           "smart_eco_manual_off_resume_hours": 8,
           "min_on_duration": {"seconds": 2}, "min_off_duration": {"seconds": 60}},
    )
    for entry in (up, down):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for sw, on in (("switch.downstairs_eco_use_utility", True),
                   ("switch.downstairs_boost_use_pv_excess", True),
                   ("switch.upstairs_eco_use_utility", False),
                   ("switch.upstairs_boost_use_pv_excess", False)):
        await hass.services.async_call("switch", "turn_on" if on else "turn_off",
                                       {"entity_id": sw}, blocking=True)
    await hass.async_block_till_done()


def load_day(name: str) -> list[dict]:
    """A recorded day from days/<name>.json.gz; the test skips without it.

    Recorded days are not in the repository (.gitignore says why). The
    operator keeps them in days/ and rebuilds them with tools/fetch.py and
    tools/prep.py; everything pinned for every run uses scenarios.py.
    """
    path = DAYS_DIR / f"{name}.json.gz"
    if not path.exists():
        pytest.skip(f"recorded day {name} is not here (tests/replay/days is not committed)")
    with gzip.open(path, "rt") as handle:
        return json.load(handle)


async def run_day(hass, rows, *, give_way=True, pv_extra=0.0, monkeypatch=None):
    """Run ``rows`` through both real entries; return what happened.

    The result: relay events per tank, a trace every minute, the end
    temperatures, pack energy the heaters took, the detector's minutes, and
    every give-way the fleet decided (counted by wrapping _give_way_for).
    """
    swaps: list[dict] = []
    if monkeypatch is not None:
        original = fleet_module.HeaterFleet._give_way_for

        def counted(self, entry_id, want, reading, now):
            key = original(self, entry_id, want, reading, now)
            if key is not None:
                swaps.append(
                    {"t": now.timestamp(), "for": want.name, "spare": reading.spare_w,
                     "curtailed": reading.curtailed}
                )
            return key

        monkeypatch.setattr(fleet_module.HeaterFleet, "_give_way_for", counted)
    start = datetime.fromtimestamp(rows[0]["t"], timezone.utc)
    events, trace = [], []
    with freeze_time(start) as frozen:
        await setup_house(hass, rows, give_way=give_way)
        house = House(hass, rows, pv_extra)
        prev = {"down": None, "up": None}
        for i in range(len(rows)):
            now_ts = rows[0]["t"] + i * STEP
            snap = house.step(i, now_ts)
            await hass.async_block_till_done()
            frozen.tick(timedelta(seconds=STEP))
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()
            for k in ("down", "up"):
                on = house.switch_on(k)
                if on != prev[k]:
                    events.append({"t": now_ts, "tank": k, "on": on,
                                   "temp": round(house.temp[k], 2),
                                   "spare": snap["spare"], "soc": round(snap["soc"], 1)})
                    prev[k] = on
            if i % 6 == 0:
                trace.append({"t": now_ts, "down_t": round(house.temp["down"], 2),
                              "up_t": round(house.temp["up"], 2),
                              "down_on": house.switch_on("down"),
                              "up_on": house.switch_on("up"),
                              "spare": snap["spare"], "exc": snap["exc"],
                              "soc": round(snap["soc"], 1), "curt": snap["curt"]})
        for entry in hass.config_entries.async_entries("generic_water_heater"):
            await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    return {
        "events": events,
        "trace": trace,
        "swaps": swaps,
        "metrics": house.metrics,
        "end": {"down": house.temp["down"], "up": house.temp["up"], "soc": house.soc},
        "starts": {k: sum(1 for e in events if e["tank"] == k and e["on"]) for k in ("down", "up")},
    }


def runs(result, tank):
    """(start, minutes) of each run of ``tank``'s relay."""
    out, since = [], None
    for event in result["events"]:
        if event["tank"] != tank:
            continue
        if event["on"] and since is None:
            since = event["t"]
        elif not event["on"] and since is not None:
            out.append((since, (event["t"] - since) / 60))
            since = None
    if since is not None:
        out.append((since, (result["trace"][-1]["t"] - since) / 60))
    return out


def peak(result, tank):
    """The highest temperature ``tank`` reached, from the minute trace."""
    return max(point[f"{tank}_t"] for point in result["trace"])
