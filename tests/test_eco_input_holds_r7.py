"""wh-12, seventh review: a utility credited and then ridden through kept its
hold start, so once the credit dropped the ride's unavailable seconds counted
toward the hold. A credited ride now earns nothing; the hold counts again from
the return. Without the ride the hold completes at its time, through the timer."""
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from tests.test_eco_inputs import SOURCE, set_state, setup_inputs, switch_on
from tests.test_integration_setup import (  # noqa: F401
    PV_EXCESS, TRIGGER, UPSTAIRS_SENSOR, UPSTAIRS_SWITCH, auto_enable_custom_integrations, world,
)


async def tick(hass, frozen, seconds):
    frozen.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


@pytest.mark.parametrize("ride", [False, True])
async def test_ride_time_not_counted_after_credit_drop(hass, world, ride):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass, temperature="45", utility_hold_seconds=300,
                                   eco_input_dropout_seconds=120)
        await set_state(hass, PV_EXCESS, STATE_ON)          # heating on the surplus
        assert switch_on(hass)
        await tick(hass, frozen, 60)
        await set_state(hass, SOURCE, "Utility")            # utility appears
        await tick(hass, frozen, 5)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()                  # T0: credited, relay on
        heater = hass.data  # noqa
        assert switch_on(hass)
        await set_state(hass, PV_EXCESS, STATE_OFF)         # surplus gone, credit keeps it on
        assert switch_on(hass)
        await tick(hass, frozen, 10)
        if ride:
            await set_state(hass, SOURCE, STATE_UNAVAILABLE)  # inverter reload: ride, relay on
            await tick(hass, frozen, 100)
            assert switch_on(hass)
            await set_state(hass, SOURCE, "Utility")        # back at T0+110
        else:
            await tick(hass, frozen, 100)
        await set_state(hass, UPSTAIRS_SENSOR, "55")        # at target: our OFF, credit dropped
        assert not switch_on(hass)
        await tick(hass, frozen, 191)                       # T0+301; seen since return: 191 s
        ons = len(world["turn_on"])
        await set_state(hass, UPSTAIRS_SENSOR, "45")        # a draw
        await tick(hass, frozen, 1)
        started = len(world["turn_on"]) > ons and switch_on(hass)
        if ride:
            assert not started, "hold counted 100 s the utility was unavailable"
        else:
            assert started
