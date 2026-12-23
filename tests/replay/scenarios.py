"""Scripted days in the recorded days' row format.

Four hours from 08:00 UTC on 2026-12-20, a 10 s grid. The array's potential is `pv`
directly, never marked held back by the recording; the pack starts full
(`soc`) and is integrated by the model; the house is a flat 500 W; no water is
drawn but where a shower is scripted. Downstairs starts at 44 C, above its
normal 42, so it boosts; upstairs at 30 C, below its 48, unless `us_fn` says
otherwise. `avail` is what the array could give above the house.
"""

from __future__ import annotations

from datetime import datetime

T0 = datetime.fromisoformat("2026-12-20T08:00:00+00:00").timestamp()
N = 4 * 360
HOUSE = 500


def day(avail_fn, *, ds=44.0, us=30.0, soc=100, us_fn=None):
    rows = []
    for i in range(N):
        minute = i * 10 / 60
        rows.append({
            "t": T0 + i * 10, "pv": HOUSE + avail_fn(minute), "load": HOUSE,
            "house": HOUSE, "batt": 0, "soc": soc, "src": "Solar", "fc": 10.0,
            "pump": False, "exc": None, "spw": None, "curt": False,
            "ds_t": ds, "us_t": us_fn(minute) if us_fn else us,
            "ds_on": False, "us_on": False, "ds_m": 0, "us_m": 0, "synthetic": True,
        })
    return rows


def _shower(minute):
    """Upstairs hot for the first half hour, when a shower takes it to 30 C."""
    return 47.0 if minute < 30 else 30.0


SCENARIOS = {
    # Downstairs boosting from the start, upstairs cold from the start.
    "steady-2300": lambda: day(lambda m: 2300),
    "steady-1700": lambda: day(lambda m: 1700),
    "steady-1400": lambda: day(lambda m: 1400),
    "falling": lambda: day(lambda m: max(0, 3200 - m * 3200 / 180)),
    "cloud-flicker": lambda: day(lambda m: 2600 if int(m // 5) % 2 == 0 else 700),
    "steady-4000": lambda: day(lambda m: 4000),
    "slow-cloud": lambda: day(lambda m: 2400 if int(m // 20) % 2 == 0 else 1000),
    # Downstairs boosting alone; half an hour in, a shower empties upstairs.
    "shower-2300": lambda: day(lambda m: 2300, us_fn=_shower),
    "shower-2000": lambda: day(lambda m: 2000, us_fn=_shower),
    "shower-1700": lambda: day(lambda m: 1700, us_fn=_shower),
    "shower-falling": lambda: day(lambda m: max(0, 3200 - m * 3200 / 180), us_fn=_shower),
    "shower-flicker": lambda: day(
        lambda m: 2600 if int(m // 5) % 2 == 0 else 700, us_fn=_shower
    ),
    "shower-slow-cloud": lambda: day(
        lambda m: 2400 if int(m // 20) % 2 == 0 else 1000, us_fn=_shower
    ),
    "shower-4000": lambda: day(lambda m: 4000, us_fn=_shower),
    "shower-2000-pack-90": lambda: day(lambda m: 2000, us_fn=_shower, soc=90),
}
