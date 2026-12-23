"""Resample fetched history onto the replay's 10 s grid.

    python prep.py HISTORY_DIR MAP.json UTC_OFFSET DAY[@HH:MM-HH:MM]...

MAP.json names the install's entities for each column (keys: pv, load, batt,
soc, src, fc, pump, exc, spw, ds_t, us_t, ds_m, us_m, ds_sw, us_sw; "ds" is the
tank modelled as Downstairs, "us" as Upstairs). It stays with the operator:
entity ids are install specifics. Each day is written to ../days/<DAY>.json.gz,
06:30-17:30 local unless a window is given.
"""

import bisect
import gzip
import json
import sys
from datetime import datetime
from pathlib import Path

STEP = 10
DAYS = Path(__file__).resolve().parents[1] / "days"


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def load(folder, entity):
    rows = []
    for line in open(Path(folder) / f"{entity}.jsonl"):
        row = json.loads(line)
        stamp = datetime.fromisoformat(row.get("last_changed") or row["last_updated"])
        rows.append((stamp.timestamp(), row["state"], row.get("attributes") or {}))
    rows.sort(key=lambda r: r[0])
    return rows


def main(argv):
    folder, map_file, offset, *days = argv
    names = json.load(open(map_file))
    series = {key: load(folder, entity) for key, entity in names.items()}
    stamps = {key: [r[0] for r in rows] for key, rows in series.items()}

    def at(key, ts, numeric=True):
        i = bisect.bisect_right(stamps[key], ts) - 1
        while i >= 0:
            value = series[key][i][1]
            if not numeric:
                return value
            if number(value) is not None:
                return number(value)
            i -= 1
        return None

    def attr(key, ts, name):
        i = bisect.bisect_right(stamps[key], ts) - 1
        return series[key][i][2].get(name) if i >= 0 else None

    DAYS.mkdir(exist_ok=True)
    for spec in days:
        day, _, window = spec.partition("@")
        begin, end = (window or "06:30-17:30").split("-")
        t = datetime.fromisoformat(f"{day}T{begin}:00{offset}").timestamp()
        stop = min(datetime.fromisoformat(f"{day}T{end}:00{offset}").timestamp(), stamps["pv"][-1])
        rows = []
        while t <= stop:
            ds_m, us_m, load_w = at("ds_m", t) or 0, at("us_m", t) or 0, at("load", t) or 0
            rows.append({
                "t": int(t), "pv": round(at("pv", t) or 0), "load": round(load_w),
                "house": round(max(load_w - ds_m - us_m, 0)), "batt": at("batt", t),
                "soc": at("soc", t), "src": at("src", t, False), "fc": at("fc", t),
                "pump": at("pump", t, False) == "on", "exc": at("exc", t, False),
                "spw": at("spw", t), "curt": bool(attr("spw", t, "curtailed")),
                "ds_t": at("ds_t", t), "us_t": at("us_t", t),
                "ds_on": at("ds_sw", t, False) == "on", "us_on": at("us_sw", t, False) == "on",
                "ds_m": round(ds_m), "us_m": round(us_m),
            })
            t += STEP
        with gzip.open(DAYS / f"{day}.json.gz", "wt") as handle:
            json.dump(rows, handle, separators=(",", ":"))
        print(day, len(rows), "rows")


if __name__ == "__main__":
    main(sys.argv[1:])
