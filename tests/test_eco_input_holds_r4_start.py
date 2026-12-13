"""wh-12, fourth review: a utility first read after a start's grace is not
credited as held; the one credit for a start is given as the grace ends."""
from datetime import timedelta
import pytest
from freezegun import freeze_time
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, STATE_OFF, STATE_ON
from homeassistant.core import CoreState, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed, mock_restore_cache
from custom_components.generic_water_heater import SMART_ECO_MODE_AUTO_RESUME
from tests.test_eco_inputs import PV_EXCESS, SOURCE, set_state, switch_on
from tests.test_integration_setup import (  # noqa: F401
    TRIGGER, UPSTAIRS_SENSOR, UPSTAIRS_SWITCH, auto_enable_custom_integrations, build_entry, world,
)
UPSTAIRS = "water_heater.upstairs"

async def tick(hass, frozen, seconds):
    frozen.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()

async def test_post_grace_credit_on_a_start(hass, world):  # noqa: F811
    """Real start. Tank heating on surplus; the power-source sensor's integration
    loads 5 min after the start; its first reading is 'Utility'; the surplus
    leaves 5 s later. Hold 300."""
    with freeze_time(TRIGGER) as frozen:
        mock_restore_cache(hass, (State(UPSTAIRS, "electric",
            {"temperature": 45, "smart_eco_mode": SMART_ECO_MODE_AUTO_RESUME}),))
        hass.states.async_remove(SOURCE)
        hass.states.async_set(PV_EXCESS, STATE_ON)
        hass.states.async_set(UPSTAIRS_SENSOR, "40.7")
        hass.states.async_set(UPSTAIRS_SWITCH, STATE_ON)
        hass.set_state(CoreState.starting)
        entry = build_entry("Upstairs", UPSTAIRS_SWITCH, UPSTAIRS_SENSOR, target_temp=45.0,
            cold_tolerance=2.0, hot_tolerance=3.0, eco_mode_template_condition="",
            surplus_entity=PV_EXCESS, surplus_state="on",
            utility_entity=SOURCE, utility_state="Utility", utility_hold_seconds=300)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        await tick(hass, frozen, 300)           # grace over, still heating on surplus
        assert switch_on(hass)
        await set_state(hass, SOURCE, "Utility")  # first reading, after the grace
        await tick(hass, frozen, 5)
        await set_state(hass, PV_EXCESS, STATE_OFF)
        await tick(hass, frozen, 1)
        assert not switch_on(hass), "a utility seen 6 s counted as held, after the grace"
