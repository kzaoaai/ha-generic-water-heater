"""wh-2: an OFF the relay dropped is noticed, and a repeated shed acts.

The heater sends OFF without blocking and never looked again. A relay that
drops the command and keeps reading on sends no event, and when the tank
sensor is what went (the failsafe's case), no reading follows either, so the
element ran on its own thermostat. And a shed asked for twice returned at
once, so the balancer's second request could not re-send a dropped OFF.
"""

from datetime import timedelta
import logging

from freezegun import freeze_time
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.helpers import entity_registry as er
import homeassistant.util.dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.generic_water_heater import DOMAIN, SERVICE_SHED
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    PV_EXCESS,
    TRIGGER,
    UPSTAIRS_SENSOR,
    UPSTAIRS_SWITCH,
    auto_enable_custom_integrations,
    entities,
    setup_both,
    world,
)

UPSTAIRS = "water_heater.upstairs"


async def advance(hass, frozen, seconds):
    frozen.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


def relay(hass):
    return hass.states.get(UPSTAIRS_SWITCH).state


def drop_offs(hass, world):
    """The relay takes the OFF and does nothing with it."""

    async def _dropped(call):
        world["turn_off"].append(call)

    hass.services.async_register("homeassistant", "turn_off", _dropped)


def obey_offs(hass, world):
    async def _turn_off(call):
        world["turn_off"].append(call)
        hass.states.async_set(call.data["entity_id"], STATE_OFF)

    hass.services.async_register("homeassistant", "turn_off", _turn_off)


async def heating(hass):
    await setup_both(hass, stagger_seconds=0.0)
    hass.states.async_set(PV_EXCESS, STATE_ON)
    await hass.async_block_till_done()
    assert relay(hass) == STATE_ON, "test premise"


async def test_a_dropped_failsafe_off_is_sent_again(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await heating(hass)
        drop_offs(hass, world)
        hass.states.async_set(UPSTAIRS_SENSOR, "unavailable")
        await hass.async_block_till_done()
        assert len(world["turn_off"]) == 1, "the failsafe sent its OFF"
        assert relay(hass) == STATE_ON, "and the relay dropped it"

        obey_offs(hass, world)
        await advance(hass, frozen, 29)
        assert relay(hass) == STATE_ON, "not before OFF_CHECK_AFTER"
        await advance(hass, frozen, 1)
        assert relay(hass) == STATE_OFF


async def test_a_relay_that_keeps_refusing_is_asked_once_per_check(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await heating(hass)
        drop_offs(hass, world)
        hass.states.async_set(UPSTAIRS_SENSOR, "unavailable")
        await hass.async_block_till_done()
        for _ in range(3):
            await advance(hass, frozen, 30)
        assert len(world["turn_off"]) == 4, "one OFF, then one per check"


async def test_an_off_that_took_is_not_sent_again(hass, world, caplog):  # noqa: F811
    """Guard: passes on the commit before. The check stays quiet when it took."""
    caplog.set_level(logging.WARNING)
    with freeze_time(TRIGGER) as frozen:
        await heating(hass)
        hass.states.async_set(UPSTAIRS_SENSOR, "unavailable")
        await hass.async_block_till_done()
        assert relay(hass) == STATE_OFF
        sent = len(world["turn_off"])
        await advance(hass, frozen, 60)
        assert len(world["turn_off"]) == sent
        assert "still reads on" not in caplog.text


async def test_a_wall_on_after_the_off_is_left_alone(hass, world, caplog):  # noqa: F811
    """Guard: passes on the commit before. A wall ON is an override, not a refused OFF."""
    caplog.set_level(logging.WARNING)
    with freeze_time(TRIGGER) as frozen:
        await heating(hass)
        hass.states.async_set(PV_EXCESS, STATE_OFF)
        await hass.async_block_till_done()
        assert relay(hass) == STATE_OFF, "test premise: parked"
        await advance(hass, frozen, 5)
        sent = len(world["turn_off"])
        hass.states.async_set(UPSTAIRS_SWITCH, STATE_ON)
        await hass.async_block_till_done()
        await advance(hass, frozen, 30)
        assert relay(hass) == STATE_ON
        assert len(world["turn_off"]) == sent
        assert "still reads on" not in caplog.text


async def test_a_repeated_shed_sends_the_off_again(hass, world):  # noqa: F811
    with freeze_time(TRIGGER):
        await heating(hass)
        drop_offs(hass, world)
        await hass.services.async_call(
            DOMAIN, SERVICE_SHED, {"entity_id": UPSTAIRS}, blocking=True
        )
        await hass.async_block_till_done()
        assert relay(hass) == STATE_ON, "test premise: the OFF was dropped"

        obey_offs(hass, world)
        await hass.services.async_call(
            DOMAIN, SERVICE_SHED, {"entity_id": UPSTAIRS}, blocking=True
        )
        await hass.async_block_till_done()
        assert relay(hass) == STATE_OFF


async def test_a_relay_that_keeps_refusing_is_warned_about_once(hass, world, caplog):  # noqa: F811
    """Review of wh-2: a switch that reads on for good warned every 30 s."""
    caplog.set_level(logging.WARNING)
    with freeze_time(TRIGGER) as frozen:
        await heating(hass)
        drop_offs(hass, world)
        hass.states.async_set(UPSTAIRS_SENSOR, "unavailable")
        await hass.async_block_till_done()
        for _ in range(3):
            await advance(hass, frozen, 30)
        assert caplog.text.count("still reads on") == 1


async def test_a_renamed_heater_still_checks_its_off(hass, world):  # noqa: F811
    """A rename removes the entity and adds the same object back, with no
    reload: the flag its removal set stayed set, and every timer that asks it
    was dead until the next one."""
    with freeze_time(TRIGGER) as frozen:
        await heating(hass)
        er.async_get(hass).async_update_entity(
            UPSTAIRS, new_entity_id="water_heater.renamed"
        )
        await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS) is None
        assert hass.states.get("water_heater.renamed") is not None, "test premise"
        assert entities(hass)["Upstairs"]._removed is False

        drop_offs(hass, world)
        hass.states.async_set(UPSTAIRS_SENSOR, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        assert len(world["turn_off"]) == 1
        await advance(hass, frozen, 31)
        assert len(world["turn_off"]) == 2, "the dropped OFF was never sent again"
