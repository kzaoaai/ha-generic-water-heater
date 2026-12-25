"""wh-12: a utility that must hold, and eco inputs that ride through a dropout.

Both are options, 0 by default, and 0 is the behaviour before they existed
(`test_eco_inputs.py` pins that). Neither can start heat on a reading this
heater has not seen: the hold only delays a rise, and the ride-through only
keeps a reading that was there before the input went.
"""

from datetime import timedelta

from freezegun import freeze_time
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from tests.test_eco_inputs import PV_EXCESS, SOURCE, set_state, setup_inputs, switch_on
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    TRIGGER,
    auto_enable_custom_integrations,
    world,
)


async def tick(hass, frozen, seconds):
    frozen.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def test_the_utility_counts_only_once_it_has_held(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, surplus=False, utility_hold_seconds=45)
        await set_state(hass, SOURCE, "Utility")
        assert not switch_on(hass)
        await tick(hass, frozen, 30)
        assert not switch_on(hass)
        await tick(hass, frozen, 20)
        assert switch_on(hass)
        # Leaving it is not delayed.
        await set_state(hass, SOURCE, "Battery")
        assert not switch_on(hass)


async def test_the_hold_still_runs_out_after_a_rename(hass, world):  # noqa: F811
    """A rename re-adds the same object with no reload; its removal had left
    the hold's timer refusing to be armed."""
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, surplus=False, utility_hold_seconds=45)
        registry = er.async_get(hass)
        (heater,) = hass.states.async_entity_ids("water_heater")
        registry.async_update_entity(heater, new_entity_id="water_heater.renamed")
        await hass.async_block_till_done()
        await set_state(hass, SOURCE, "Utility")
        await tick(hass, frozen, 50)
        assert switch_on(hass)


async def test_a_utility_flip_shorter_than_the_hold_starts_nothing(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, surplus=False, utility_hold_seconds=45)
        await set_state(hass, SOURCE, "Utility")
        await tick(hass, frozen, 10)
        await set_state(hass, SOURCE, "Battery")
        await tick(hass, frozen, 60)
        assert not switch_on(hass)
        # A new rise starts the count again.
        await set_state(hass, SOURCE, "Utility")
        await tick(hass, frozen, 40)
        assert not switch_on(hass)
        await tick(hass, frozen, 10)
        assert switch_on(hass)


async def test_a_utility_carrying_a_heating_tank_counts_at_once_after_a_reload(hass, world):  # noqa: F811
    """A reload must not park a tank heating on the utility.

    Trusted only because the relay reads on: with it off, the hold runs
    (`test_eco_input_holds_review.py`, a reload inside a hold).
    """
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(
            hass, surplus=False, source="Utility", utility_hold_seconds=45
        )
        assert not switch_on(hass)
        await tick(hass, frozen, 46)
        assert switch_on(hass)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert switch_on(hass)
        await tick(hass, frozen, 1)
        assert switch_on(hass)


async def test_a_short_dropout_keeps_the_last_reading(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, surplus=False, source="Utility", eco_input_dropout_seconds=90)
        assert switch_on(hass)
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)
        assert switch_on(hass)
        await tick(hass, frozen, 30)
        await set_state(hass, SOURCE, STATE_UNKNOWN)
        await tick(hass, frozen, 30)
        assert switch_on(hass)
        await set_state(hass, SOURCE, "Utility")
        assert switch_on(hass)
        # A later dropout gets the whole ride-through again.
        await tick(hass, frozen, 120)
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)
        await tick(hass, frozen, 60)
        assert switch_on(hass)


async def test_a_dropout_longer_than_the_ride_through_parks_the_tank(hass, world):  # noqa: F811
    """Counted from when the input went, not from its last state change."""
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, surplus=False, source="Utility", eco_input_dropout_seconds=90)
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)
        await tick(hass, frozen, 60)
        await set_state(hass, SOURCE, STATE_UNKNOWN)
        await tick(hass, frozen, 35)
        assert not switch_on(hass)


async def test_the_surplus_rides_through_too(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, utility=False, excess=STATE_ON, eco_input_dropout_seconds=90)
        assert switch_on(hass)
        await set_state(hass, PV_EXCESS, STATE_UNAVAILABLE)
        await tick(hass, frozen, 60)
        assert switch_on(hass)
        await tick(hass, frozen, 40)
        assert not switch_on(hass)


async def test_nothing_is_ridden_through_that_was_not_seen(hass, world):  # noqa: F811
    """An input unavailable at load reads inactive at once, whatever it was before."""
    with freeze_time(TRIGGER):
        await setup_inputs(
            hass, surplus=False, source=STATE_UNAVAILABLE, eco_input_dropout_seconds=90
        )
        assert not switch_on(hass)


async def test_a_dropout_from_an_inactive_reading_allows_nothing(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, surplus=False, source="Battery", eco_input_dropout_seconds=90)
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)
        await tick(hass, frozen, 30)
        assert not switch_on(hass)
