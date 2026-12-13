"""wh-12, fourth review: what it broke, each now held.

1. A switch entity re-added with no old state slipped past the relay hook,
   and a ride-through switched an off relay on. The inputs are now read at
   the top of every control pass while a ride is open.
2. `trust` credited a utility first read long after a reload.
3. A hold of 0 still read the clock, so a backward step parked a tank.
"""
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from tests.test_eco_inputs import PV_EXCESS, SOURCE, set_state, setup_inputs, switch_on
from tests.test_integration_setup import (  # noqa: F401
    TRIGGER, UPSTAIRS_SENSOR, UPSTAIRS_SWITCH, auto_enable_custom_integrations, world,
)

UPSTAIRS = "water_heater.upstairs"


async def tick(hass, frozen, seconds):
    frozen.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


@pytest.mark.parametrize("dropout", [0, 90])
async def test_relay_readded_off_during_ride(hass, world, dropout):  # noqa: F811
    """Relay entity without a registry entry is removed and re-added (e.g. a
    YAML template switch reloaded): new_state None, then old_state None."""
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, utility=False, excess=STATE_ON, temperature="45",
                           eco_input_dropout_seconds=dropout)
        assert switch_on(hass)
        await set_state(hass, PV_EXCESS, STATE_UNAVAILABLE)   # inverter integration reloads
        await tick(hass, frozen, 5)
        ons = len(world["turn_on"])
        hass.states.async_remove(UPSTAIRS_SWITCH)
        await hass.async_block_till_done()
        hass.states.async_set(UPSTAIRS_SWITCH, STATE_OFF)     # comes back off
        await hass.async_block_till_done()
        await tick(hass, frozen, 1)
        new_ons = len(world["turn_on"]) - ons
        assert new_ons == 0, f"dropout={dropout}: ride switched an off relay on ({new_ons})"


@pytest.mark.parametrize("hold", [0])
async def test_clock_step_back_at_hold_zero(hass, world, hold):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, surplus=False, utility_hold_seconds=hold)
        await tick(hass, frozen, 5)
        await set_state(hass, SOURCE, "Utility")
        assert switch_on(hass)
        await tick(hass, frozen, 2)
        frozen.move_to(dt_util.utcnow() - timedelta(seconds=60))   # NTP steps the clock back
        hass.states.async_set(SOURCE, "Utility", {"note": "attribute update"})
        await hass.async_block_till_done()
        assert switch_on(hass), "hold=0: a backward clock step parked a tank the utility carries"
        # The relay can lag the park (min_on); the mode is what shows it.
        assert hass.states.get("water_heater.upstairs").state == "electric"


async def test_credit_long_after_reload(hass, world):  # noqa: F811
    """Utility unavailable at load; tank heats on surplus; 10 min later the
    utility's first reading is 'Utility', then the surplus leaves 5 s later."""
    with freeze_time(TRIGGER) as frozen:
        hass.states.async_set(SOURCE, STATE_UNAVAILABLE)
        await setup_inputs(hass, excess=STATE_ON, source=STATE_UNAVAILABLE, temperature="40",
                           utility_hold_seconds=300)
        assert switch_on(hass)
        await tick(hass, frozen, 600)
        assert switch_on(hass)
        await set_state(hass, SOURCE, "Utility")      # first definite reading, 600 s after load
        await tick(hass, frozen, 5)
        await set_state(hass, PV_EXCESS, STATE_OFF)    # surplus leaves
        await tick(hass, frozen, 1)
        on = switch_on(hass)
        assert not on, "a utility seen for 6 s counted as held 600 s after the load"
