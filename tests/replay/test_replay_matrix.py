"""Every scenario, and every recorded day the operator has in days/ (not in
the repository), with the option on and off.

Run on request, not with the suite:

    REPLAY_OUT=/some/folder .venv/bin/python -m pytest tests/replay/test_replay_matrix.py
    .venv/bin/python tests/replay/report.py /some/folder

REPLAY_PV_EXTRA (watts, comma-separated, default 0) adds to the array's
estimated potential while it was held back: how much it could have made is
not known, so check that a verdict does not hang on it.
"""

import json
import os
from pathlib import Path

import pytest

from tests.replay.house import DAYS_DIR, load_day, run_day
from tests.replay.scenarios import SCENARIOS
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    auto_enable_custom_integrations,
    world,
)

OUT = os.environ.get("REPLAY_OUT")
EXTRAS = [float(x) for x in os.environ.get("REPLAY_PV_EXTRA", "0").split(",") if x]
RECORDED = sorted(p.name.removesuffix(".json.gz") for p in DAYS_DIR.glob("*.json.gz"))

pytestmark = pytest.mark.skipif(not OUT, reason="REPLAY_OUT not set: run on request")


@pytest.mark.parametrize("extra", EXTRAS)
@pytest.mark.parametrize("give_way", [True, False], ids=["on", "off"])
@pytest.mark.parametrize("name", RECORDED + sorted(SCENARIOS))
async def test_replay(hass, world, monkeypatch, name, give_way, extra):  # noqa: F811
    rows = SCENARIOS[name]() if name in SCENARIOS else load_day(name)
    result = await run_day(
        hass, rows, give_way=give_way, pv_extra=extra, monkeypatch=monkeypatch
    )
    result.update(name=name, give_way=give_way, pv_extra=extra)
    Path(OUT).mkdir(parents=True, exist_ok=True)
    label = "on" if give_way else "off"
    with open(Path(OUT) / f"{name}_{label}_{int(extra)}.json", "w") as handle:
        json.dump(result, handle)
