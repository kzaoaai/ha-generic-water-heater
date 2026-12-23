"""Tabulate test_replay_matrix.py's results: python report.py <REPLAY_OUT>."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.replay.house import peak, runs  # noqa: E402


def main(folder: str) -> None:
    results = [json.loads(p.read_text()) for p in sorted(Path(folder).glob("*.json"))]
    results.sort(key=lambda r: (r["name"], r["pv_extra"], not r["give_way"]))
    print(
        f"{'day or scenario':22} {'pv+':>5} opt | "
        "down starts short<10 min peak end | up starts short<10 min peak end | "
        "pack Wh | swaps"
    )
    for r in results:
        cells = []
        for tank in ("down", "up"):
            spans = runs(r, tank)
            minutes = [m for _, m in spans]
            cells.append(
                f"{len(spans):11} {sum(m < 10 for m in minutes):8} {sum(minutes):4.0f} "
                f"{peak(r, tank):4.1f} {r['end'][tank]:4.1f}"
            )
        print(
            f"{r['name']:22} {r['pv_extra']:5.0f} {'on ' if r['give_way'] else 'off'} | "
            f"{cells[0]} | {cells[1]} | {r['metrics']['batt_wh_heaters']:7.0f} | "
            f"{len(r['swaps'])}"
        )


if __name__ == "__main__":
    main(sys.argv[1])
