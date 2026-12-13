"""wh-12: what the second review (of 57b149a) broke, each now held.

1. `trust` was asked once, at the rise: a relay that reported on after the
   utility never got the credit, and a hold longer than the grace cycled it.
2. A ride-through kept the gate open for an element that was off, so a
   draw during the ride switched it on against an unavailable input.
The parametrized 0 cases are the old behaviour.
"""
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import CoreState, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed, mock_restore_cache

from custom_components.generic_water_heater import SMART_ECO_MODE_AUTO_RESUME
from tests.test_eco_inputs import PV_EXCESS, SOURCE, set_state, setup_inputs, switch_on
from tests.test_integration_setup import (  # noqa: F401
    TRIGGER, UPSTAIRS_SENSOR, UPSTAIRS_SWITCH, auto_enable_custom_integrations, build_entry, world,
)

UPSTAIRS = "water_heater.upstairs"


async def tick(hass, frozen, seconds):
    frozen.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


@pytest.mark.parametrize("hold", [0, 300])
async def test_a_relay_that_reports_after_the_utility_still_gets_the_credit(hass, world, hold):  # noqa: F811
    """Heating on the utility before a restart; the relay reports 6 s after the utility."""
    with freeze_time(TRIGGER) as frozen:
        mock_restore_cache(hass, (State(UPSTAIRS, "electric",
            {"temperature": 45, "smart_eco_mode": SMART_ECO_MODE_AUTO_RESUME}),))
        hass.states.async_remove(SOURCE)
        hass.states.async_remove(UPSTAIRS_SWITCH)
        hass.states.async_set(UPSTAIRS_SENSOR, "40.7")
        hass.set_state(CoreState.starting)
        entry = build_entry("Upstairs", UPSTAIRS_SWITCH, UPSTAIRS_SENSOR, target_temp=45.0,
            cold_tolerance=2.0, hot_tolerance=3.0, eco_mode_template_condition="",
            utility_entity=SOURCE, utility_state="Utility", utility_hold_seconds=hold)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        await tick(hass, frozen, 5)
        await set_state(hass, SOURCE, "Utility")
        await tick(hass, frozen, 6)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_ON)
        log = []
        for i in range(40):
            await tick(hass, frozen, 10)
            log.append((5 + 6 + 10 * (i + 1), switch_on(hass)))
        assert world["turn_off"] == [], f"hold={hold}: restart cycled the relay"


@pytest.mark.parametrize("dropout", [0, 90])
async def test_a_ride_through_never_starts_heat(hass, world, dropout):  # noqa: F811
    """Surplus on, tank satisfied (element off); the input drops out; a draw cools the tank."""
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, utility=False, temperature="55", eco_input_dropout_seconds=dropout)
        await tick(hass, frozen, 5)
        await set_state(hass, PV_EXCESS, STATE_ON)
        await tick(hass, frozen, 60)
        assert not switch_on(hass)
        await set_state(hass, PV_EXCESS, STATE_UNAVAILABLE)  # inverter integration reloads
        await tick(hass, frozen, 10)
        hass.states.async_set(UPSTAIRS_SENSOR, "45", {"device_class": "temperature"})  # a draw
        await hass.async_block_till_done()
        on_during = switch_on(hass)
        await tick(hass, frozen, 100)
        assert not on_during, "heat started on an input that read unavailable"


async def test_a_relay_that_goes_off_during_a_ride_closes_the_gate(hass, world):  # noqa: F811
    """The ride kept a heating element's gate open; once the element stops,
    the ridden reading no longer counts, so a draw does not start it again."""
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(
            hass, utility=False, excess=STATE_ON, temperature="45", eco_input_dropout_seconds=90
        )
        assert switch_on(hass)
        await set_state(hass, PV_EXCESS, STATE_UNAVAILABLE)
        assert switch_on(hass)
        await set_state(hass, UPSTAIRS_SENSOR, "54")
        assert not switch_on(hass)
        ons = len(world["turn_on"])
        await tick(hass, frozen, 10)
        await set_state(hass, UPSTAIRS_SENSOR, "45")  # a draw; under 10 C, past the spike filter
        assert not switch_on(hass)
        assert len(world["turn_on"]) == ons
