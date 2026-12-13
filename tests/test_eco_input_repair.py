"""wh-58: an eco input that is gone or silent for 10 minutes raises a repair.

A missing or renamed input reads as "not eco" and parks the tank. That is the
safe direction, and it was silent: a device added again under new ids left a
tank "Blocked by eco condition" for good, seen only in a sensor state.
"""

from freezegun import freeze_time
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE

from tests.test_eco_inputs import PV_EXCESS, SOURCE, setup_inputs
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    TRIGGER,
    auto_enable_custom_integrations,
    world,
)
from tests.test_repairs import issue, tick

KIND = "eco_input_missing"


async def test_an_input_unavailable_for_ten_minutes_is_raised_and_clears(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass)
        hass.states.async_set(PV_EXCESS, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        await tick(hass, frozen, 9)
        assert issue(hass, KIND, entry) is None
        await tick(hass, frozen, 2)
        raised = issue(hass, KIND, entry)
        assert raised is not None
        assert raised.translation_placeholders["entities"] == PV_EXCESS

        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        assert issue(hass, KIND, entry) is None


async def test_a_short_dropout_raises_nothing(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass)
        hass.states.async_set(PV_EXCESS, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        await tick(hass, frozen, 5)
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        await tick(hass, frozen, 10)
        assert issue(hass, KIND, entry) is None


async def test_an_input_that_is_gone_is_raised(hass, world):  # noqa: F811
    """No state at all sends no event: the watch has to look at load."""
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass)
        hass.states.async_remove(SOURCE)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await tick(hass, frozen, 11)
        raised = issue(hass, KIND, entry)
        assert raised is not None
        assert raised.translation_placeholders["entities"] == SOURCE


async def test_the_list_follows_what_is_missing(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass)
        hass.states.async_set(PV_EXCESS, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        await tick(hass, frozen, 11)
        hass.states.async_set(SOURCE, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        assert issue(hass, KIND, entry).translation_placeholders["entities"] == (
            f"{PV_EXCESS}, {SOURCE}"
        )
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        assert issue(hass, KIND, entry).translation_placeholders["entities"] == SOURCE


async def test_a_repair_left_by_an_earlier_load_is_cleared_on_the_next(hass, world):  # noqa: F811
    """The issue registry outlives a reload; the input came back meanwhile."""
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass)
        hass.states.async_set(PV_EXCESS, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        await tick(hass, frozen, 11)
        assert issue(hass, KIND, entry) is not None, "test premise"
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        hass.states.async_set(PV_EXCESS, STATE_ON)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert issue(hass, KIND, entry) is None


async def test_a_heater_with_no_eco_inputs_raises_nothing(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass, surplus=False, utility=False)
        await tick(hass, frozen, 11)
        assert issue(hass, KIND, entry) is None


async def test_the_clock_runs_from_when_the_input_went_missing(hass, world):  # noqa: F811
    """Reports while it is missing (an attribute moving) do not restart it."""
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass)
        hass.states.async_set(PV_EXCESS, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        await tick(hass, frozen, 5)
        hass.states.async_set(PV_EXCESS, STATE_UNAVAILABLE, {"restored": True})
        await hass.async_block_till_done()
        await tick(hass, frozen, 6)
        assert issue(hass, KIND, entry) is not None


async def test_an_input_missing_at_load_still_waits_its_ten_minutes(hass, world):  # noqa: F811
    """Review of wh-58: the first look raised it at once, at every reload or start."""
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass)
        hass.states.async_set(PV_EXCESS, STATE_UNAVAILABLE)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert issue(hass, KIND, entry) is None
        await tick(hass, frozen, 9)
        assert issue(hass, KIND, entry) is None
        await tick(hass, frozen, 2)
        assert issue(hass, KIND, entry) is not None


async def test_a_repair_still_due_survives_a_reload(hass, world):  # noqa: F811
    """Second review of wh-58: deleting it at every load lost a person's ignore."""
    with freeze_time(TRIGGER) as frozen:
        entry = await setup_inputs(hass)
        hass.states.async_set(PV_EXCESS, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        await tick(hass, frozen, 11)
        assert issue(hass, KIND, entry) is not None, "test premise"
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert issue(hass, KIND, entry) is not None
