"""wh-12, third review: a relay back from unavailable reading on must not
reopen a ride-through the element had already closed. At 0 the relay is
switched off at once; at 90 it heated on for the rest of the ride."""
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from tests.test_eco_inputs import PV_EXCESS, set_state, setup_inputs, switch_on
from tests.test_integration_setup import (  # noqa: F401
    UPSTAIRS_SENSOR, UPSTAIRS_SWITCH, TRIGGER, auto_enable_custom_integrations, world,
)

UPSTAIRS = "water_heater.upstairs"


async def tick(hass, frozen, seconds):
    frozen.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


@pytest.mark.parametrize("dropout", [0, 90])
async def test_a_relay_back_on_does_not_reopen_a_closed_ride(hass, world, dropout):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, utility=False, excess=STATE_ON, temperature="45",
                           eco_input_dropout_seconds=dropout)
        assert switch_on(hass)
        await set_state(hass, PV_EXCESS, STATE_UNAVAILABLE)     # inverter integration reloads
        await tick(hass, frozen, 5)
        await set_state(hass, UPSTAIRS_SENSOR, "54")             # at target: our own OFF
        assert not switch_on(hass)
        await tick(hass, frozen, 5)
        await set_state(hass, UPSTAIRS_SENSOR, "45")             # a draw
        assert not switch_on(hass)
        mode_parked = hass.states.get(UPSTAIRS).state
        offs = len(world["turn_off"])
        await set_state(hass, UPSTAIRS_SWITCH, STATE_UNAVAILABLE)  # relay drops off the network
        await tick(hass, frozen, 5)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_ON)           # ...and comes back on
        await tick(hass, frozen, 5)
        h = hass.states.get(UPSTAIRS)
        assert h.state == mode_parked
        assert h.attributes.get("surplus_active") is False
        t_on = 0
        for _ in range(20):
            await tick(hass, frozen, 5)
            if not switch_on(hass):
                break
            t_on += 5
        assert t_on == 0, f"dropout={dropout}: relay heated {t_on}s on an unavailable input"
