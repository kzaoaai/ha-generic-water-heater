"""x-27: a disinfection give-up names how long the cycle was shed.

A shed mid-cycle raises nothing at the time: the load balancer sheds a tank
many times a day on a generator, and a repair per shed would be noise. So the
give-up repair, which is what the owner reads, says how many minutes of the
cycle the shed took. Decided by the owner 2026-12-13.
"""

from datetime import timedelta

from freezegun import freeze_time

from tests.test_disinfection import choose, gave_up, report_risk, setup_with_policy
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    TRIGGER,
    UPSTAIRS_SENSOR,
    auto_enable_custom_integrations,
    world,
)
from tests.test_load_shed import release, shed

UPSTAIRS = "water_heater.upstairs"


async def _give_up(hass):
    hass.states.async_set(UPSTAIRS_SENSOR, "44.0")
    await hass.async_block_till_done()


async def test_the_give_up_names_the_minutes_shed(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        upstairs, _ = await setup_with_policy(hass)
        await report_risk(hass, upstairs, "Elevated")
        await choose(hass, "Once (eco)")
        frozen.tick(timedelta(hours=1))
        await shed(hass, UPSTAIRS)
        frozen.tick(timedelta(minutes=90))
        await release(hass, UPSTAIRS)
        assert hass.states.get(UPSTAIRS).attributes["disinfection_shed_minutes"] == 90
        frozen.tick(timedelta(hours=1))
        await shed(hass, UPSTAIRS)
        frozen.tick(timedelta(minutes=30))
        await release(hass, UPSTAIRS)
        frozen.tick(timedelta(days=4))
        await _give_up(hass)
        text = gave_up(hass, upstairs)
        assert text is not None
        assert "shed this tank for 120 minutes" in text
        assert "Nothing is blocking it right now. If those sheds" in text


async def test_a_shed_still_running_at_the_give_up_is_counted(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        upstairs, _ = await setup_with_policy(hass)
        await report_risk(hass, upstairs, "Elevated")
        await choose(hass, "Once (eco)")
        frozen.tick(timedelta(days=3) - timedelta(minutes=45))  # give-up at 3 days
        await shed(hass, UPSTAIRS)
        frozen.tick(timedelta(minutes=45))
        await _give_up(hass)
        text = gave_up(hass, upstairs)
        assert "shed this tank for 45 minutes" in text
        assert "currently shedding" in text


async def test_a_cycle_never_shed_says_nothing_of_sheds(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        upstairs, _ = await setup_with_policy(hass)
        await report_risk(hass, upstairs, "Elevated")
        await choose(hass, "Once (eco)")
        frozen.tick(timedelta(days=4))
        await _give_up(hass)
        text = gave_up(hass, upstairs)
        assert text is not None and "shed" not in text


async def test_a_shed_before_the_cycle_is_not_counted(hass, world):  # noqa: F811
    """Only time the cycle spent shed counts; a new cycle starts from zero."""
    with freeze_time(TRIGGER) as frozen:
        upstairs, _ = await setup_with_policy(hass)
        await shed(hass, UPSTAIRS)
        frozen.tick(timedelta(hours=2))
        await report_risk(hass, upstairs, "Elevated")
        await choose(hass, "Once (eco)")
        frozen.tick(timedelta(minutes=10))
        await release(hass, UPSTAIRS)
        assert hass.states.get(UPSTAIRS).attributes["disinfection_shed_minutes"] == 10


async def test_the_minutes_survive_a_reload(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        upstairs, _ = await setup_with_policy(hass)
        await report_risk(hass, upstairs, "Elevated")
        await choose(hass, "Once (eco)")
        await shed(hass, UPSTAIRS)
        frozen.tick(timedelta(minutes=20))
        await release(hass, UPSTAIRS)
        await hass.config_entries.async_reload(upstairs.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS).attributes["disinfection_shed_minutes"] == 20


async def test_a_shed_running_through_a_reload_keeps_its_minutes(hass, world):  # noqa: F811
    """The published minutes are banked at a release only; the running shed
    is carried in the stored copy, so an options save inside a long shed
    does not lose it (final review: 121 minutes read back as 1)."""
    with freeze_time(TRIGGER) as frozen:
        upstairs, _ = await setup_with_policy(hass)
        await report_risk(hass, upstairs, "Elevated")
        await choose(hass, "Once (eco)")
        await shed(hass, UPSTAIRS)
        frozen.tick(timedelta(minutes=120))
        await hass.config_entries.async_reload(upstairs.entry_id)
        await hass.async_block_till_done()
        frozen.tick(timedelta(minutes=1))
        await release(hass, UPSTAIRS)
        assert hass.states.get(UPSTAIRS).attributes["disinfection_shed_minutes"] == 121
