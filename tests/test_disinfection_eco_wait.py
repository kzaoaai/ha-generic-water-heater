"""A cycle that waits for eco must wait, after a start and after a manual OFF.

Both seen on 2026-12-15, at night with no surplus, on two tanks parked by
Smart Eco:

- A Home Assistant start. Inside the startup grace a false eco condition
  neither parks nor restores, so the mode in force stands. A standing
  "As needed (eco)" policy whose interval had lapsed started its cycle in
  that window and wrote PERFORMANCE, which the grace then kept: the element
  heated with the condition false. A "Once (eco)" chosen in the window did
  the same on the other tank.
- A manual OFF, to stop that heat. It paused Smart Eco for the timed
  countdown, and "Once (eco)" chosen a few seconds later found no enforcing
  policy to wait for: the cycle ran at once, as plain "Once" would.
"""

from datetime import datetime, timedelta, timezone

from freezegun import freeze_time
from homeassistant.components.water_heater import STATE_ELECTRIC, STATE_PERFORMANCE
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, STATE_OFF, STATE_ON
from homeassistant.core import CoreState, State
from homeassistant.helpers.dispatcher import async_dispatcher_send
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.generic_water_heater import (
    DOMAIN,
    LEGIONELLA_MODE_ON,
    SMART_ECO_MODE_AUTO_RESUME,
    legionella_risk_signal,
)
from custom_components.generic_water_heater.water_heater import STARTUP_GRACE
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    PV_EXCESS,
    TRIGGER,
    UPSTAIRS_SENSOR,
    UPSTAIRS_SWITCH,
    auto_enable_custom_integrations,
    build_entry,
    setup_both,
    world,
)

UPSTAIRS = "water_heater.upstairs"
SELECT = "select.upstairs_legionella_disinfection"
START = datetime(2026, 12, 15, 1, 26, 0, tzinfo=timezone.utc)


def heater(hass):
    return hass.states.get(UPSTAIRS)


def relay(hass):
    return hass.states.get(UPSTAIRS_SWITCH).state


async def choose(hass, option):
    """Pick a policy through the select entity, as a person would."""
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": SELECT, "option": option},
        blocking=True,
    )
    await hass.async_block_till_done()


async def set_mode(hass, mode):
    await hass.services.async_call(
        "water_heater",
        "set_operation_mode",
        {"entity_id": UPSTAIRS, "operation_mode": mode},
        blocking=True,
    )
    await hass.async_block_till_done()


async def report_risk(hass, entry, risk):
    """Publish a risk verdict the way the sensor platform does."""
    hass.data[DOMAIN][entry.entry_id]["legionella_risk"] = risk
    async_dispatcher_send(hass, legionella_risk_signal(entry.entry_id), risk)
    await hass.async_block_till_done()


async def restart(hass, mode, *, legionella_mode="off", relay_on=False):
    """Load the entry the way a start does: restored, the eco source absent."""
    mock_restore_cache(
        hass,
        (
            State(
                UPSTAIRS,
                mode,
                {
                    "temperature": 45,
                    "smart_eco_mode": SMART_ECO_MODE_AUTO_RESUME,
                    "smart_eco_last_heating_mode": STATE_ELECTRIC,
                    "legionella_mode": legionella_mode,
                },
            ),
        ),
    )
    hass.states.async_remove(PV_EXCESS)
    hass.states.async_set(UPSTAIRS_SENSOR, "40.7")
    hass.states.async_set(UPSTAIRS_SWITCH, STATE_ON if relay_on else STATE_OFF)
    hass.set_state(CoreState.starting)
    entry = build_entry(
        "Upstairs",
        UPSTAIRS_SWITCH,
        UPSTAIRS_SENSOR,
        target_temp=45.0,
        cold_tolerance=2.0,
        hot_tolerance=3.0,
        enable_legionella_sensor=True,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    # The source loads and reads false: night, no surplus.
    hass.states.async_set(PV_EXCESS, STATE_OFF)
    await hass.async_block_till_done()
    return entry


async def end_grace(hass, frozen):
    frozen.tick(STARTUP_GRACE + timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


# ---------------------------------------------------------------------------
# Inside the startup grace
# ---------------------------------------------------------------------------


async def test_a_standing_eco_policy_does_not_heat_a_parked_tank_in_the_grace(hass, world):  # noqa: F811
    """The upstairs tank's night: parked, the interval lapsed, a restart."""
    with freeze_time(START) as frozen:
        entry = await restart(hass, STATE_OFF, legionella_mode=LEGIONELLA_MODE_ON)
        assert heater(hass).attributes["smart_eco_state"] == "Starting up"

        await report_risk(hass, entry, "High")
        assert heater(hass).attributes["disinfection_active"] is True
        assert heater(hass).state == STATE_OFF
        assert relay(hass) == STATE_OFF
        assert world["turn_on"] == []

        await end_grace(hass, frozen)
        assert heater(hass).state == STATE_OFF
        assert relay(hass) == STATE_OFF
        assert world["turn_on"] == []
        attrs = heater(hass).attributes
        assert attrs["disinfection_active"] is True
        assert attrs["smart_eco_last_heating_mode"] == STATE_PERFORMANCE
        assert attrs["smart_eco_state"] == "Blocked by eco condition"

        # The eco window opens: the parked cycle runs.
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        assert heater(hass).state == STATE_PERFORMANCE
        assert relay(hass) == STATE_ON


async def test_once_eco_chosen_in_the_grace_waits_for_its_end(hass, world):  # noqa: F811
    """The downstairs tank's night: "Once (eco)" chosen right after a start."""
    with freeze_time(START) as frozen:
        await restart(hass, STATE_OFF)
        await choose(hass, "Once (eco)")
        assert heater(hass).attributes["disinfection_active"] is True
        assert heater(hass).state == STATE_OFF
        assert relay(hass) == STATE_OFF

        await end_grace(hass, frozen)
        assert heater(hass).state == STATE_OFF
        assert relay(hass) == STATE_OFF
        assert world["turn_on"] == []


async def test_a_tank_restored_heating_keeps_its_mode_and_takes_the_cycle_after(hass, world):  # noqa: F811
    """The grace still keeps the restored mode; the cycle takes over at its end.

    Restored electric and heating, the grace keeps it heating to its normal
    target, as it does for any tank (the restart operates no relay). The cycle
    gets PERFORMANCE when the grace ends, and the gate, now trusting the false
    condition, parks it with the cycle armed.
    """
    with freeze_time(START) as frozen:
        await restart(hass, STATE_ELECTRIC, relay_on=True)
        assert relay(hass) == STATE_ON
        await choose(hass, "Once (eco)")
        assert heater(hass).attributes["disinfection_active"] is True
        assert heater(hass).state == STATE_ELECTRIC
        assert world["turn_off"] == []

        await end_grace(hass, frozen)
        attrs = heater(hass).attributes
        assert heater(hass).state == STATE_OFF
        assert relay(hass) == STATE_OFF
        assert attrs["disinfection_active"] is True
        assert attrs["smart_eco_last_heating_mode"] == STATE_PERFORMANCE

        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        assert heater(hass).state == STATE_PERFORMANCE


async def test_a_cycle_deferred_by_the_grace_runs_when_the_condition_is_true(hass, world):  # noqa: F811
    """Electric left by a deferred start becomes PERFORMANCE, not a short run.

    A cycle left at electric would stop at the normal target and never bank
    a hold, then give up after three days.
    """
    with freeze_time(START) as frozen:
        await restart(hass, STATE_ELECTRIC, relay_on=True)
        await choose(hass, "Once (eco)")
        assert heater(hass).state == STATE_ELECTRIC
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()

        await end_grace(hass, frozen)
        assert heater(hass).state == STATE_PERFORMANCE
        assert relay(hass) == STATE_ON


async def test_a_reload_inside_the_grace_does_not_strand_a_deferred_cycle(hass, world):  # noqa: F811
    """The handover is in every control pass, not one timer a reload drops.

    A reload inside the grace cancels the grace's timer, and the reloaded
    heater gets no grace of its own (Home Assistant is running). Done once at
    the grace's end, the cycle stayed at electric under a true condition:
    heating to the normal target, banking no hold (a reviewer's repro).
    """
    with freeze_time(START):
        entry = await restart(hass, STATE_ELECTRIC, relay_on=True)
        await choose(hass, "Once (eco)")
        assert heater(hass).state == STATE_ELECTRIC
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        assert heater(hass).state == STATE_ELECTRIC

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert heater(hass).attributes["disinfection_active"] is True
        assert heater(hass).state == STATE_PERFORMANCE
        assert relay(hass) == STATE_ON


async def restart_eco_off(hass):
    """A start with Smart Eco switched off, the tank restored heating."""
    mock_restore_cache(
        hass,
        (State(UPSTAIRS, STATE_ELECTRIC, {"temperature": 45, "smart_eco_mode": "off"}),),
    )
    hass.states.async_remove(PV_EXCESS)
    hass.states.async_set(UPSTAIRS_SENSOR, "40.7")
    hass.states.async_set(UPSTAIRS_SWITCH, STATE_ON)
    hass.set_state(CoreState.starting)
    entry = build_entry(
        "Upstairs", UPSTAIRS_SWITCH, UPSTAIRS_SENSOR,
        target_temp=45.0, enable_legionella_sensor=True,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert heater(hass).attributes["smart_eco_mode"] == "off"


async def test_a_cycle_with_eco_switched_off_is_not_deferred(hass, world):  # noqa: F811
    """With no policy enforcing there is nothing to wait for.

    Pinned on a tank restored at electric. On one restored at OFF the
    control pass's reclaim of a disinfecting tank eco is not enforcing on
    would lift it to PERFORMANCE anyway, so that case cannot tell.
    """
    with freeze_time(START):
        await restart_eco_off(hass)
        await choose(hass, "Once (eco)")
        assert heater(hass).state == STATE_PERFORMANCE
        assert relay(hass) == STATE_ON


async def test_once_still_starts_at_once_in_the_grace(hass, world):  # noqa: F811
    """A cycle that does not wait for eco is not held back by the grace.

    Pinned on a tank restored at electric. From OFF the off-until-target
    reclaim lifts it to PERFORMANCE whatever the start wrote, so that case
    cannot tell.
    """
    with freeze_time(START):
        await restart(hass, STATE_ELECTRIC, relay_on=True)
        await choose(hass, "Once")
        assert heater(hass).state == STATE_PERFORMANCE
        assert relay(hass) == STATE_ON


# ---------------------------------------------------------------------------
# After a manual OFF
# ---------------------------------------------------------------------------


async def parked_tank(hass):
    """Both entries loaded, the eco window closed, upstairs parked."""
    upstairs, _ = await setup_both(hass, enable_legionella_sensor=True)
    with freeze_time(TRIGGER):
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        hass.states.async_set(PV_EXCESS, STATE_OFF)
        await hass.async_block_till_done()
    assert heater(hass).state == STATE_OFF
    assert heater(hass).attributes["smart_eco_state"] == "Blocked by eco condition"
    return upstairs


async def test_once_eco_after_a_manual_off_waits_for_eco(hass, world):  # noqa: F811
    await parked_tank(hass)
    await set_mode(hass, STATE_ELECTRIC)
    await set_mode(hass, STATE_OFF)
    assert heater(hass).attributes["smart_eco_pause_reason"] == "manual_off_timer"
    world["turn_on"].clear()

    await choose(hass, "Once (eco)")
    attrs = heater(hass).attributes
    assert attrs["disinfection_active"] is True
    assert attrs["smart_eco_pause_reason"] is None
    assert attrs["smart_eco_resume_at"] is None
    assert attrs["smart_eco_state"] == "Blocked by eco condition"
    assert heater(hass).state == STATE_OFF
    assert relay(hass) == STATE_OFF
    assert world["turn_on"] == []

    hass.states.async_set(PV_EXCESS, STATE_ON)
    await hass.async_block_till_done()
    assert heater(hass).state == STATE_PERFORMANCE
    assert relay(hass) == STATE_ON


async def test_once_eco_leaves_a_tank_a_person_switched_on_alone(hass, world):  # noqa: F811
    """Only an OFF pause ends; a tank a person switched on keeps its pause.

    Which means the cycle is not held back either: this tank gets a full
    PERFORMANCE cycle at once, with no eco wait, as before this change. Only
    the pause is pinned here, not that the "(eco)" is honoured.
    """
    await parked_tank(hass)
    await set_mode(hass, STATE_ELECTRIC)
    assert heater(hass).attributes["smart_eco_pause_reason"] == "manual_off_timer"

    await choose(hass, "Once (eco)")
    attrs = heater(hass).attributes
    assert attrs["smart_eco_pause_reason"] == "manual_off_timer"
    assert heater(hass).state == STATE_PERFORMANCE


async def test_once_with_no_eco_still_runs_after_a_manual_off(hass, world):  # noqa: F811
    """Plain "Once" does not wait for eco: the pause is not its business."""
    await parked_tank(hass)
    await set_mode(hass, STATE_ELECTRIC)
    await set_mode(hass, STATE_OFF)

    await choose(hass, "Once")
    assert heater(hass).state == STATE_PERFORMANCE
    assert relay(hass) == STATE_ON


async def test_a_standing_eco_policy_keeps_a_manual_off(hass, world):  # noqa: F811
    """"As needed (eco)" is a standing policy, not a request: the OFF holds."""
    upstairs = await parked_tank(hass)
    await set_mode(hass, STATE_ELECTRIC)
    await set_mode(hass, STATE_OFF)
    await report_risk(hass, upstairs, "High")

    await choose(hass, "As needed (eco)")
    attrs = heater(hass).attributes
    assert attrs["smart_eco_pause_reason"] == "manual_off_timer"
    assert attrs["disinfection_active"] is False
    assert heater(hass).state == STATE_OFF


async def test_once_eco_keeps_an_until_manual_stop(hass, world):  # noqa: F811
    """"On until next manual control" is a lasting stop and is not cleared.

    Clearing it made eco's gate treat the OFF as its own park, and when the
    cycle ended the tank went back to electric under eco: the stop was gone
    for good (a reviewer's repro). The cycle itself still runs at once here,
    as a one-shot chosen on a tank switched off always has.
    """
    await parked_tank(hass)
    await hass.services.async_call(
        "select",
        "select_option",
        {
            "entity_id": "select.upstairs_smart_eco_mode",
            "option": "On until next manual control",
        },
        blocking=True,
    )
    await hass.async_block_till_done()
    await set_mode(hass, STATE_ELECTRIC)
    await set_mode(hass, STATE_OFF)
    assert heater(hass).attributes["smart_eco_pause_reason"] == "until_manual"

    await choose(hass, "Once (eco)")
    attrs = heater(hass).attributes
    assert attrs["smart_eco_pause_reason"] == "until_manual"
    assert attrs["disinfection_return_mode"] == STATE_OFF
