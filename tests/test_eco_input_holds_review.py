"""wh-12: what the review of the first version broke, each now held.

1. A hold longer than the startup grace cycled the relay at every restart
   when the utility entity loaded after the heater.
2. A reload inside a hold trusted the utility and started heat.
3. A ride-through finished a utility hold on a reading nobody could see.
4. One power-source sensor as both surplus and utility shared one memory,
   so the surplus rode through on the utility's reading and started heat.
5. A ride-through ending in a definite "off" set a short-run lockout that
   the same dropout at 0 never set.
Each fails on 5186746; the parametrized 0 cases are the old behaviour.
"""
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import CoreState, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed, mock_restore_cache

from custom_components.generic_water_heater import SMART_ECO_MODE_AUTO_RESUME
from tests.test_eco_inputs import SOURCE, USE_UTILITY, set_state, setup_inputs, switch_on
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
async def test_a_restart_with_a_late_utility_does_not_cycle_the_relay(hass, world, hold, replay):  # noqa: F811
    """Tank heating on the utility before a restart; utility entity loads 10 s after start."""
    with freeze_time(TRIGGER) as frozen:
        mock_restore_cache(hass, (State(UPSTAIRS, "electric",
            {"temperature": 45, "smart_eco_mode": SMART_ECO_MODE_AUTO_RESUME}),))
        hass.states.async_remove(SOURCE)
        hass.states.async_set(UPSTAIRS_SENSOR, "40.7")
        hass.states.async_set(UPSTAIRS_SWITCH, STATE_ON)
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
        await tick(hass, frozen, 10)
        if replay:
            # A bridge or a restored entity serves its old word first: the
            # first definite reading is then not the utility, and only the
            # grace term in `trust` keeps the relay from cycling.
            await set_state(hass, SOURCE, "Battery")
            await tick(hass, frozen, 5)
        await set_state(hass, SOURCE, "Utility")
        for _ in range(40):
            await tick(hass, frozen, 10)
        assert switch_on(hass)
        assert world["turn_off"] == [], f"hold={hold}: restart cycled the relay"


async def test_a_reload_inside_a_hold_starts_no_heat(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass, surplus=False, utility_hold_seconds=45)
        await set_state(hass, SOURCE, "Utility")   # a flip, pending the hold
        await tick(hass, frozen, 5)
        assert not switch_on(hass)
        await hass.config_entries.async_reload(entry.entry_id)  # e.g. an options save
        await hass.async_block_till_done()
        assert not switch_on(hass), "reload trusted a utility that had not held"


async def test_a_ridden_through_reading_earns_no_hold(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, surplus=False, utility_hold_seconds=45, eco_input_dropout_seconds=90)
        await set_state(hass, SOURCE, "Utility")
        await tick(hass, frozen, 5)
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)
        assert not switch_on(hass)
        await tick(hass, frozen, 45)
        assert hass.states.get(SOURCE).state == STATE_UNAVAILABLE
        assert not switch_on(hass), "heat started while the utility input was unavailable"


async def test_one_entity_as_surplus_and_utility_keeps_two_readings(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, surplus=False, source="Utility", eco_input_dropout_seconds=90,
            surplus_entity=SOURCE, surplus_state="Solar")
        await hass.services.async_call("switch", "turn_off", {"entity_id": USE_UTILITY}, blocking=True)
        await hass.async_block_till_done()
        assert not switch_on(hass)
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)
        await tick(hass, frozen, 5)
        print("surplus_active", hass.states.get(UPSTAIRS).attributes.get("surplus_active"))
        assert not switch_on(hass), "ride-through read the utility's 'Utility' as surplus and started heat"


@pytest.mark.parametrize("dropout", [0, 90])
async def test_an_off_after_a_ride_through_sets_no_lockout(hass, world, dropout):  # noqa: F811
    from tests.test_eco_inputs import PV_EXCESS
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, utility=False, eco_input_dropout_seconds=dropout)
        await tick(hass, frozen, 5)
        await set_state(hass, PV_EXCESS, STATE_ON)       # seen rise
        assert switch_on(hass)
        await tick(hass, frozen, 120)                     # 2 min of surplus heat
        await set_state(hass, PV_EXCESS, STATE_UNAVAILABLE)  # inverter integration reloads
        await tick(hass, frozen, 20)
        await set_state(hass, PV_EXCESS, STATE_OFF)      # its delay_on sensor restarts at off
        await tick(hass, frozen, 30)
        await set_state(hass, PV_EXCESS, STATE_ON)       # surplus back
        attrs = hass.states.get(UPSTAIRS).attributes
        print("dropout", dropout, "locked_until", attrs.get("surplus_boost_locked_until"),
              "state", attrs.get("smart_eco_state"), "on", switch_on(hass),
              "off_cmds", len(world["turn_off"]), "on_cmds", len(world["turn_on"]))
        assert attrs.get("surplus_boost_locked_until") is None
