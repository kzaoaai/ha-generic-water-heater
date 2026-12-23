"""What "Give way to a colder tank" does over whole days, pinned.

The outcomes the option was decided on (2026-12-18): the real integration
against the house model (house.py), with the option on and off. Four scripted
days run on every suite. The recorded day it was built for runs only where
the operator has it: recorded days are not in the repository, and its two
tests skip without it. The numbers are bounds with room, not the exact runs,
so a harmless change of timing does not fail them; a change that undoes what
the option is for does.

The full matrix (every day, every scenario, PV sensitivity) is
test_replay_matrix.py, run on request.
"""

import pytest

from tests.replay.house import load_day, peak, run_day, runs
from tests.replay.scenarios import SCENARIOS
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    auto_enable_custom_integrations,
    world,
)


async def test_2026_12_16_upstairs_gets_heat_instead_of_failed_probes(hass, world, monkeypatch):  # noqa: F811
    """The day it was built for. Without the option upstairs never passes
    about 27 C, its tries on top of the boost all short; with it, one swap at
    noon and over an hour of heat take it to about 35 C, and downstairs pays
    with its boost. (Peaks, not end temperatures: later draws take both back
    down.)"""
    rows = load_day("2026-12-16")
    result = await run_day(hass, rows, give_way=True, monkeypatch=monkeypatch)
    assert 1 <= len(result["swaps"]) <= 2
    assert peak(result, "up") > 33
    assert max(minutes for _, minutes in runs(result, "up")) > 45


async def test_2026_12_16_without_the_option_upstairs_stays_cold(hass, world, monkeypatch):  # noqa: F811
    rows = load_day("2026-12-16")
    result = await run_day(hass, rows, give_way=False, monkeypatch=monkeypatch)
    assert result["swaps"] == []
    assert peak(result, "up") < 29
    assert peak(result, "down") > 47


async def test_with_room_for_one_the_emptied_tank_is_refilled(hass, world, monkeypatch):  # noqa: F811
    """2 kW above the house: one swap, upstairs back to its target, downstairs
    left near its own."""
    result = await run_day(hass, SCENARIOS["shower-2000"](), monkeypatch=monkeypatch)
    assert len(result["swaps"]) == 1
    assert result["end"]["up"] >= 48
    assert result["end"]["down"] >= 42


async def test_without_the_option_the_emptied_tank_waits_for_the_boost(hass, world, monkeypatch):  # noqa: F811
    result = await run_day(
        hass, SCENARIOS["shower-2000"](), give_way=False, monkeypatch=monkeypatch
    )
    assert result["end"]["up"] < 32
    assert result["end"]["down"] > 60


async def test_a_surplus_that_cannot_carry_the_cold_tank_flaps_within_bounds(hass, world, monkeypatch):  # noqa: F811
    """1.7 kW: upstairs alone does not fit. Each swap fails; the waits double,
    so four hours hold at most four swaps and downstairs at most five starts."""
    result = await run_day(hass, SCENARIOS["steady-1700"](), monkeypatch=monkeypatch)
    assert 1 <= len(result["swaps"]) <= 4
    assert result["starts"]["down"] <= 5
    gaps = [b["t"] - a["t"] for a, b in zip(result["swaps"], result["swaps"][1:])]
    assert all(gap >= 1800 for gap in gaps)
    assert gaps == sorted(gaps)


@pytest.mark.parametrize("name", ["steady-4000", "cloud-flicker"])
async def test_where_it_cannot_help_it_changes_little(hass, world, monkeypatch, name):  # noqa: F811
    """Room for both, or clouds faster than a settle: at most one swap."""
    result = await run_day(hass, SCENARIOS[name](), monkeypatch=monkeypatch)
    assert len(result["swaps"]) <= 1
