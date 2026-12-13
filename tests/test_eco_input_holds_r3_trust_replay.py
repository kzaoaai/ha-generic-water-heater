"""wh-12, third review: a relay that replays on and off inside the startup
grace must not credit a utility flicker as held. With a hold the element
is neither switched on nor, at the end of the grace, off again; at 0 the
flicker counts, as it always did."""
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, STATE_OFF, STATE_ON
from homeassistant.core import CoreState, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed, mock_restore_cache

from custom_components.generic_water_heater import SMART_ECO_MODE_AUTO_RESUME
from tests.test_eco_inputs import SOURCE, set_state, switch_on
from tests.test_integration_setup import (  # noqa: F401
    TRIGGER, UPSTAIRS_SENSOR, UPSTAIRS_SWITCH, auto_enable_custom_integrations, build_entry, world,
)

UPSTAIRS = "water_heater.upstairs"


async def tick(hass, frozen, seconds):
    frozen.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("hold", [0, 300])
async def test_a_replayed_relay_credits_no_utility_flicker(hass, world, hold, replay):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        # Parked by Smart Eco before the restart; cold tank.
        mock_restore_cache(hass, (State(UPSTAIRS, "off",
            {"temperature": 45, "smart_eco_mode": SMART_ECO_MODE_AUTO_RESUME}),))
        hass.states.async_remove(SOURCE)
        hass.states.async_set(UPSTAIRS_SENSOR, "40.7")
        hass.states.async_set(UPSTAIRS_SWITCH, STATE_OFF)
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
        await set_state(hass, SOURCE, "Battery")
        await tick(hass, frozen, 20)
        assert not switch_on(hass)
        await set_state(hass, SOURCE, "Utility")      # a flicker the hold should filter
        await tick(hass, frozen, 2)
        on_before_replay = switch_on(hass)
        if replay:
            # Relay reconnects and replays on, then off, with no command (2026-10-02).
            hass.states.async_set(UPSTAIRS_SWITCH, STATE_ON)
            hass.states.async_set(UPSTAIRS_SWITCH, STATE_OFF)
            await hass.async_block_till_done()
        await tick(hass, frozen, 1)
        ons = len(world["turn_on"])
        await tick(hass, frozen, 7)
        await set_state(hass, SOURCE, "Battery")     # flicker over after ~10 s
        await tick(hass, frozen, 30)
        offs = len(world["turn_off"])
        for _ in range(30):
            await tick(hass, frozen, 10)
        if hold:
            assert len(world["turn_off"]) == offs, "the restart cycled the relay"
        if hold:
            assert ons == 0, f"hold={hold} replay={replay}: element switched on before the hold"

