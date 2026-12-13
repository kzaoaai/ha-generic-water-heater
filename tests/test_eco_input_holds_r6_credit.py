"""wh-12, sixth review: the utility credit for a tank already heating was a
moved timestamp, so it outlived the element going off, and after a reload or a
start a draw switched the element on with the utility seen for seconds. It is
now a flag that counts only while the relay reads on."""
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.const import STATE_OFF, STATE_ON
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


@pytest.mark.parametrize("surplus_leaves_first", [False, True])
@pytest.mark.parametrize("reload", [False, True])
async def test_a_reload_credit_switches_nothing_on_later(hass, world, reload, surplus_leaves_first):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass, temperature="45", utility_hold_seconds=300)
        await set_state(hass, PV_EXCESS, STATE_ON)          # heating on the surplus
        assert switch_on(hass)
        await tick(hass, frozen, 60)
        await set_state(hass, SOURCE, "Utility")            # utility appears: hold starts
        await tick(hass, frozen, 5)
        if reload:                                          # an options save
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        assert switch_on(hass)
        if surplus_leaves_first:
            # The credit keeps the element on; then our own OFF, whose echo
            # starts no control pass, must drop it on its own.
            await set_state(hass, PV_EXCESS, STATE_OFF)
            assert switch_on(hass) == reload
        await set_state(hass, UPSTAIRS_SENSOR, "55")        # at target: element off
        assert not switch_on(hass)
        await set_state(hass, PV_EXCESS, STATE_OFF)         # surplus gone; utility 6 s old
        await tick(hass, frozen, 30)
        ons = len(world["turn_on"])
        await set_state(hass, UPSTAIRS_SENSOR, "45")        # a draw, utility seen ~36 s
        await tick(hass, frozen, 1)
        started = len(world["turn_on"]) > ons and switch_on(hass)
        assert not started


from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState
from custom_components.generic_water_heater import CONF_UTILITY_ENTITY, CONF_UTILITY_STATE
from tests.test_restart_boost import restarted, relay, finish_starting

ELECTRIC = {
    "temperature": 50,
    "smart_eco_mode": "auto_resume",
    "smart_eco_last_heating_mode": "electric",
    "surplus_boost_enabled": False,
    "surplus_boost_active": False,
    "surplus_active": True,
}


@pytest.mark.parametrize("appears_at", [170, 185])
async def test_a_grace_credit_switches_nothing_on_later(hass, world, appears_at):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        hass.states.async_set(SOURCE, "Battery")
        await restarted(hass, restored=ELECTRIC, surplus=STATE_ON, tank="45",
                        relay_found=STATE_ON,
                        **{CONF_UTILITY_ENTITY: SOURCE, CONF_UTILITY_STATE: "Utility",
                           "utility_hold_seconds": 300})
        await finish_starting(hass)
        await hass.async_block_till_done()
        assert relay(hass) == STATE_ON                      # heating on the surplus
        await tick(hass, frozen, appears_at)
        await set_state(hass, SOURCE, "Utility")            # utility appears
        await tick(hass, frozen, 200 - appears_at)          # grace (180 s) over either way
        assert relay(hass) == STATE_ON
        await set_state(hass, UPSTAIRS_SENSOR, "55")        # at target: element off
        await set_state(hass, PV_EXCESS, STATE_OFF)         # surplus gone
        assert relay(hass) == STATE_OFF
        await tick(hass, frozen, 30)
        await set_state(hass, UPSTAIRS_SENSOR, "45")        # a draw
        await tick(hass, frozen, 1)
        seen = 200 - appears_at + 31
        assert relay(hass) == STATE_OFF
