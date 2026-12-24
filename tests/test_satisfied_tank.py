"""wh-26: a tank is satisfied when control says so, not when its relay is off.

After a person's ON, Smart Eco waits "until the tank is satisfied", and "Off
until target reached" waits for the same thing. Both used to take 60 s of
hvac_action == "idle" as satisfied. Idle only means the relay does not read
on, so an ON still waiting on min_off_duration or the fleet stagger read as a
tank that had reached target: the pause ended, the eco gate parked the tank
again, and the ON was dropped. Cold tank, no heat, no notice. The finder's
repro: min_off 120 s, ON pressed 5 s after the park.
"""

from datetime import timedelta

from freezegun import freeze_time
from homeassistant.components.water_heater import STATE_ELECTRIC
from homeassistant.const import STATE_OFF, STATE_ON
import homeassistant.util.dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.generic_water_heater import SMART_ECO_MODE_OFF_UNTIL_TARGET
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    PV_EXCESS,
    TRIGGER,
    UPSTAIRS_SENSOR,
    UPSTAIRS_SWITCH,
    auto_enable_custom_integrations,
    setup_both,
    world,
)

UPSTAIRS = "water_heater.upstairs"
ECO_SELECT = "select.upstairs_smart_eco_mode"
MIN_OFF = {"seconds": 120}


async def advance(hass, frozen, seconds):
    frozen.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def parked(hass, frozen):
    """Heating on surplus, then the surplus leaves and the gate parks the tank."""
    await setup_both(hass, stagger_seconds=0.0, min_off_duration=MIN_OFF)
    hass.states.async_set(PV_EXCESS, STATE_ON)
    await hass.async_block_till_done()
    assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON, "test premise"
    hass.states.async_set(PV_EXCESS, STATE_OFF)
    await hass.async_block_till_done()
    assert hass.states.get(UPSTAIRS).state == STATE_OFF, "test premise: parked"
    assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF, "test premise"


async def test_an_on_waiting_on_min_off_is_not_a_satisfied_tank(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await parked(hass, frozen)
        await advance(hass, frozen, 5)
        await hass.services.async_call(
            "water_heater", "turn_on", {"entity_id": UPSTAIRS}, blocking=True
        )
        await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF, "min_off holds it"

        # The old 60 s idle timer would have fired by now.
        await advance(hass, frozen, 65)
        state = hass.states.get(UPSTAIRS)
        assert state.attributes["smart_eco_pause_reason"] == "manual_on_wait_idle"
        assert state.state == STATE_ELECTRIC

        # min_off ends 120 s after the park: the ON goes through.
        await advance(hass, frozen, 51)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        assert (
            hass.states.get(UPSTAIRS).attributes["smart_eco_pause_reason"]
            == "manual_on_wait_idle"
        )

        # And it still ends the way it says: target reached, a minute idle.
        for reading in ("61", "61.1"):
            hass.states.async_set(UPSTAIRS_SENSOR, reading, {"device_class": "temperature"})
            await hass.async_block_till_done()
        await advance(hass, frozen, 61)
        assert hass.states.get(UPSTAIRS).attributes["smart_eco_pause_reason"] is None
        assert hass.states.get(UPSTAIRS).state == STATE_OFF


async def test_the_pause_ends_while_control_keeps_passing(hass, world):  # noqa: F811
    """A pass inside the minute must not start the minute again.

    It did (review, 2026-12-24): the second pass to find the tank satisfied
    dropped the count and the third armed it anew, so with passes under 30 s
    apart Smart Eco never came back.
    """
    with freeze_time(TRIGGER) as frozen:
        await parked(hass, frozen)
        await advance(hass, frozen, 130)
        await hass.services.async_call(
            "water_heater", "turn_on", {"entity_id": UPSTAIRS}, blocking=True
        )
        # At target: a person's ON with nothing to heat.
        for reading in ("61", "61.1"):
            hass.states.async_set(UPSTAIRS_SENSOR, reading, {"device_class": "temperature"})
            await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF, "test premise"
        assert (
            hass.states.get(UPSTAIRS).attributes["smart_eco_pause_reason"]
            == "manual_on_wait_idle"
        ), "test premise"

        # A reading every 10 s, each one a control pass.
        for reading in ("61.2", "61.1") * 4:
            await advance(hass, frozen, 10)
            hass.states.async_set(UPSTAIRS_SENSOR, reading, {"device_class": "temperature"})
            await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS).attributes["smart_eco_pause_reason"] is None
        assert hass.states.get(UPSTAIRS).state == STATE_OFF


async def test_off_until_target_waiting_on_min_off_is_not_reverted(hass, world):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await parked(hass, frozen)
        await advance(hass, frozen, 5)
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": ECO_SELECT, "option": "Off until target reached"},
            blocking=True,
        )
        await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF, "min_off holds it"

        # A reading runs a control pass, which is where the revert is armed.
        await advance(hass, frozen, 5)
        hass.states.async_set(UPSTAIRS_SENSOR, "40.1", {"device_class": "temperature"})
        await hass.async_block_till_done()
        await advance(hass, frozen, 65)
        assert (
            hass.states.get(UPSTAIRS).attributes["smart_eco_mode"]
            == SMART_ECO_MODE_OFF_UNTIL_TARGET
        )

        await advance(hass, frozen, 46)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        assert (
            hass.states.get(UPSTAIRS).attributes["smart_eco_mode"]
            == SMART_ECO_MODE_OFF_UNTIL_TARGET
        )


async def test_a_relay_that_cannot_be_read_is_not_a_satisfied_tank(hass, world):  # noqa: F811
    """At target and commanded off, but the relay is away: off is not confirmed."""
    with freeze_time(TRIGGER) as frozen:
        await setup_both(hass, stagger_seconds=0.0)
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        hass.states.async_set(PV_EXCESS, STATE_OFF)
        await hass.async_block_till_done()
        await hass.services.async_call(
            "water_heater", "turn_on", {"entity_id": UPSTAIRS}, blocking=True
        )
        await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON, "test premise"
        for reading in ("61", "61.1"):
            hass.states.async_set(UPSTAIRS_SENSOR, reading, {"device_class": "temperature"})
            await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF, "test premise"
        hass.states.async_set(UPSTAIRS_SWITCH, "unavailable")
        await hass.async_block_till_done()
        await advance(hass, frozen, 61)
        assert (
            hass.states.get(UPSTAIRS).attributes["smart_eco_pause_reason"]
            == "manual_on_wait_idle"
        )


async def test_an_on_the_relay_dropped_is_not_a_satisfied_tank(hass, world):  # noqa: F811
    """Commanded on, nothing deferred, the relay never moved.

    The only test that tells the commanded-state guard apart: in the min_off
    and stagger cases a deferred ON (_pending_switch_state) and the fleet hold
    say the same thing, so each of the three is redundant there.
    """
    with freeze_time(TRIGGER) as frozen:
        await setup_both(hass, stagger_seconds=0.0)
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        hass.states.async_set(PV_EXCESS, STATE_OFF)
        await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF, "test premise"

        async def _dropped(call):
            world["turn_on"].append(call)

        hass.services.async_register("homeassistant", "turn_on", _dropped)
        await hass.services.async_call(
            "water_heater", "turn_on", {"entity_id": UPSTAIRS}, blocking=True
        )
        await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF, "test premise"
        hass.states.async_set(UPSTAIRS_SENSOR, "40.1", {"device_class": "temperature"})
        await hass.async_block_till_done()
        await advance(hass, frozen, 61)
        assert (
            hass.states.get(UPSTAIRS).attributes["smart_eco_pause_reason"]
            == "manual_on_wait_idle"
        )



async def test_a_stale_on_record_inside_the_band_does_not_hold_the_pause(hass, world):  # noqa: F811
    """Review of wh-26. Inside the band control sends nothing, so a relay that
    dropped out and came back off leaves the record at ON while nothing is
    asked for. The pause has no time bound: it held Smart Eco off until the
    tank cooled out of the band and heated again on whatever supply was there.
    """
    with freeze_time(TRIGGER) as frozen:
        await setup_both(hass, stagger_seconds=0.0, cold_tolerance=5.0)
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        hass.states.async_set(PV_EXCESS, STATE_OFF)
        await hass.async_block_till_done()
        await hass.services.async_call(
            "water_heater", "turn_on", {"entity_id": UPSTAIRS}, blocking=True
        )
        await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON, "test premise"
        for reading in ("58", "58.1"):
            hass.states.async_set(UPSTAIRS_SENSOR, reading, {"device_class": "temperature"})
            await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON, "test premise: in band"
        hass.states.async_set(UPSTAIRS_SWITCH, "unavailable")
        await hass.async_block_till_done()
        hass.states.async_set(UPSTAIRS_SWITCH, STATE_OFF)
        await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF, "test premise"
        await advance(hass, frozen, 61)
        assert hass.states.get(UPSTAIRS).attributes["smart_eco_pause_reason"] is None


async def test_a_stagger_hold_left_inside_the_band_does_not_hold_the_pause(hass, world):  # noqa: F811
    """Second review of wh-26. The retry clears the deferred ON but not the hold.

    A person's ON at the lower threshold is deferred by the stagger; the next
    reading is inside the band, so the retry sends nothing and the hold stays.
    """
    from tests.test_integration_setup import DOWNSTAIRS_SWITCH

    with freeze_time(TRIGGER) as frozen:
        hass.states.async_set(UPSTAIRS_SENSOR, "55", {"device_class": "temperature"})
        await setup_both(hass, stagger_seconds=60.0, cold_tolerance=5.0)
        await hass.services.async_call(
            "water_heater", "turn_on", {"entity_id": "water_heater.downstairs"}, blocking=True
        )
        await hass.async_block_till_done()
        assert hass.states.get(DOWNSTAIRS_SWITCH).state == STATE_ON, "test premise"
        await advance(hass, frozen, 2)
        await hass.services.async_call(
            "water_heater", "turn_on", {"entity_id": UPSTAIRS}, blocking=True
        )
        await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF, "test premise: staggered"
        hass.states.async_set(UPSTAIRS_SENSOR, "55.2", {"device_class": "temperature"})
        await hass.async_block_till_done()
        await advance(hass, frozen, 60)
        await advance(hass, frozen, 61)
        assert hass.states.get(UPSTAIRS).attributes["smart_eco_pause_reason"] is None
