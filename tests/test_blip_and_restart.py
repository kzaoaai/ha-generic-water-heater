"""Two owner's decisions of 2026-12-25: a network blip switches no tank off,
and a restart switches no tank on.

wh25-62: the ride-through kept a reading only while the relay read on, and an
unavailable relay does not. One network blip takes the inverter's sensors and
the relay together, so the tank was parked, switched off as the relay came
back and on again once the utility had held. The relay never moved by itself.

wh25-63: the startup grace keeps the restored mode, because a false condition
may only be unread. Keeping electric also switched an off element on, with the
power source reading "Generator" plainly.
"""

from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.const import (
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.generic_water_heater import (
    CONF_ECO_TEMPLATE,
    CONF_SURPLUS_POWER_ENTITY,
    CONF_UTILITY_ENTITY,
    CONF_UTILITY_STATE,
)
from custom_components.generic_water_heater.water_heater import STARTUP_GRACE
from tests.test_eco_inputs import set_state, setup_inputs, switch_on
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    PV_EXCESS,
    TRIGGER,
    UPSTAIRS_SENSOR,
    UPSTAIRS_SWITCH,
    auto_enable_custom_integrations,
    entities,
    world,
)
from tests.test_restart_boost import ABSENT, SOURCE, finish_starting, restarted

UPSTAIRS = "water_heater.upstairs"
SURPLUS_POWER = "sensor.surplus_power"
SPARE = {"unit_of_measurement": "W", "device_class": "power"}


async def tick(hass, frozen, seconds):
    frozen.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


def eco_met(hass):
    """Asked of the entity: with its relay gone the heater publishes nothing."""
    return entities(hass)["Upstairs"]._eco_condition_met


@pytest.fixture
def commands(hass, world):  # noqa: F811
    """Every command that reaches the relay: none does while it is unavailable,
    as in Home Assistant, which skips an unavailable entity."""
    reached = []

    def _handler(state):
        async def _command(call):
            entity_id = call.data["entity_id"]
            for eid in [entity_id] if isinstance(entity_id, str) else entity_id:
                if hass.states.get(eid).state != STATE_UNAVAILABLE:
                    reached.append(state)
                    hass.states.async_set(eid, state)

        return _command

    hass.services.async_register("homeassistant", "turn_on", _handler(STATE_ON))
    hass.services.async_register("homeassistant", "turn_off", _handler(STATE_OFF))
    return reached


async def heating(hass, frozen, kind, **extra):
    """A tank heating on the utility, or on the surplus, both rides at 90 s."""
    if kind == "utility":
        setup = {"surplus": False, "source": "Utility", "utility_hold_seconds": 45}
    else:
        setup = {"utility": False, "excess": STATE_ON}
    await setup_inputs(hass, eco_input_dropout_seconds=90, **setup, **extra)
    await tick(hass, frozen, 60)
    await tick(hass, frozen, 200)
    assert switch_on(hass), "test premise"
    return (SOURCE, "Utility") if kind == "utility" else (PV_EXCESS, STATE_ON)


# ------------------------------------------------------------------- the blip


@pytest.mark.parametrize("relay_back_after_source", [-10, 0, 20])
@pytest.mark.parametrize("relay_first", [True, False])
@pytest.mark.parametrize("kind", ["utility", "surplus"])
async def test_a_blip_that_takes_both_moves_nothing(
    hass, commands, kind, relay_first, relay_back_after_source
):
    with freeze_time(TRIGGER) as frozen:
        source, active = await heating(hass, frozen, kind)
        commands.clear()
        gone = [UPSTAIRS_SWITCH, source] if relay_first else [source, UPSTAIRS_SWITCH]
        await set_state(hass, gone[0], STATE_UNAVAILABLE)
        await tick(hass, frozen, 1)
        await set_state(hass, gone[1], STATE_UNAVAILABLE)
        await tick(hass, frozen, 5)
        # A control pass in the middle of it: the tank is still cooler.
        await set_state(hass, UPSTAIRS_SENSOR, "39.5")
        await tick(hass, frozen, 20)
        back = [(source, active), (UPSTAIRS_SWITCH, STATE_ON)]
        if relay_back_after_source < 0:
            back.reverse()
        await set_state(hass, *back[0])
        await tick(hass, frozen, abs(relay_back_after_source))
        await set_state(hass, *back[1])
        for _ in range(12):
            await tick(hass, frozen, 10)
            assert hass.states.get(UPSTAIRS).state == "electric"
        assert commands == []
        assert switch_on(hass)


async def test_the_ride_is_still_bounded_with_the_relay_away(hass, commands):
    """90 s and no more: a relay that comes back on after it is switched off."""
    with freeze_time(TRIGGER) as frozen:
        await heating(hass, frozen, "utility")
        commands.clear()
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_UNAVAILABLE)
        await tick(hass, frozen, 85)
        assert eco_met(hass)
        await tick(hass, frozen, 6)
        assert not eco_met(hass)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_ON)
        await tick(hass, frozen, 1)
        assert commands == [STATE_OFF]
        assert not switch_on(hass)


@pytest.mark.parametrize("kind", ["utility", "surplus"])
async def test_a_relay_that_comes_back_off_ends_the_ride(hass, commands, kind):
    """It was seen off: nothing is started on a reading nobody can take, and a
    second drop does not bring the reading back."""
    with freeze_time(TRIGGER) as frozen:
        source, _ = await heating(hass, frozen, kind)
        commands.clear()
        await set_state(hass, source, STATE_UNAVAILABLE)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_UNAVAILABLE)
        await tick(hass, frozen, 10)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_OFF)
        await tick(hass, frozen, 10)
        assert STATE_ON not in commands
        assert not eco_met(hass)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_UNAVAILABLE)
        await tick(hass, frozen, 5)
        assert not eco_met(hass)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_ON)
        await tick(hass, frozen, 1)
        assert not switch_on(hass)
        assert STATE_ON not in commands


async def test_a_relay_seen_off_before_it_went_away_rides_nothing(hass, commands):
    """At target, off, and then the blip: a draw during it starts nothing."""
    with freeze_time(TRIGGER) as frozen:
        await heating(hass, frozen, "utility")
        for reading in ("48", "55"):
            await set_state(hass, UPSTAIRS_SENSOR, reading)
        assert not switch_on(hass)
        await tick(hass, frozen, 200)
        commands.clear()
        await set_state(hass, UPSTAIRS_SWITCH, STATE_UNAVAILABLE)
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)
        for reading in ("47", "40"):
            await set_state(hass, UPSTAIRS_SENSOR, reading)
        await tick(hass, frozen, 5)
        assert not eco_met(hass)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_OFF)
        await tick(hass, frozen, 5)
        assert STATE_ON not in commands


@pytest.mark.parametrize("word", [STATE_UNKNOWN, None])
async def test_a_relay_that_is_unknown_or_gone_rides_nothing(hass, commands, word):
    """A command to an unknown relay is sent, and a missing one is not away."""
    with freeze_time(TRIGGER) as frozen:
        source, active = await heating(hass, frozen, "surplus")
        await set_state(hass, source, STATE_UNAVAILABLE)
        if word is None:
            hass.states.async_remove(UPSTAIRS_SWITCH)
            await hass.async_block_till_done()
        else:
            await set_state(hass, UPSTAIRS_SWITCH, word)
        assert not eco_met(hass)
        # And what it was before that is not remembered past it.
        await set_state(hass, UPSTAIRS_SWITCH, STATE_UNAVAILABLE)
        await set_state(hass, source, active)
        assert eco_met(hass)
        await set_state(hass, source, STATE_UNAVAILABLE)
        assert not eco_met(hass)


async def test_a_relay_away_since_the_load_rides_nothing(hass, commands):
    """Never seen on by this heater: a reload remembers nothing."""
    with freeze_time(TRIGGER) as frozen:
        hass.states.async_set(UPSTAIRS_SWITCH, STATE_UNAVAILABLE)
        await setup_inputs(
            hass, surplus=False, source="Utility", eco_input_dropout_seconds=90
        )
        assert eco_met(hass)
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)
        await tick(hass, frozen, 1)
        assert not eco_met(hass)


async def test_a_relay_found_on_at_the_load_counts_as_seen_on(hass, commands):
    """A reload with the element heating, then the blip: it rides through."""
    with freeze_time(TRIGGER) as frozen:
        hass.states.async_set(UPSTAIRS_SWITCH, STATE_ON)
        await setup_inputs(
            hass, surplus=False, source="Utility", eco_input_dropout_seconds=90
        )
        await set_state(hass, UPSTAIRS_SWITCH, STATE_UNAVAILABLE)
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)
        await tick(hass, frozen, 20)
        await set_state(hass, SOURCE, "Utility")
        await set_state(hass, UPSTAIRS_SWITCH, STATE_ON)
        await tick(hass, frozen, 5)
        assert commands == []


async def test_with_no_ride_through_a_blip_still_parks(hass, commands):
    """0 is the behaviour before any of it: at once."""
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, surplus=False, source="Utility")
        await tick(hass, frozen, 200)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_UNAVAILABLE)
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)
        assert hass.states.get(UPSTAIRS).state == STATE_OFF


async def test_a_relay_blip_keeps_the_credit_of_a_reload(hass, commands):
    """The relay alone, seconds after a reload, inside the utility's hold: the
    credit is about an element that is on, and nobody has seen it off."""
    with freeze_time(TRIGGER) as frozen:
        hass.states.async_set(UPSTAIRS_SWITCH, STATE_ON)
        await setup_inputs(
            hass, surplus=False, source="Utility", utility_hold_seconds=45
        )
        assert switch_on(hass)
        commands.clear()
        await tick(hass, frozen, 5)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_UNAVAILABLE)
        await tick(hass, frozen, 5)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_ON)
        await tick(hass, frozen, 5)
        assert commands == []
        assert switch_on(hass)


async def test_a_relay_that_comes_back_off_ends_the_credit(hass, commands):
    """Seen off, the element is no longer the one the credit was about: a second drop
    does not bring it back, and an `on` after that is parked until the hold is done."""
    with freeze_time(TRIGGER) as frozen:
        hass.states.async_set(UPSTAIRS_SWITCH, STATE_ON)
        await setup_inputs(
            hass, surplus=False, source="Utility", utility_hold_seconds=45
        )
        assert eco_met(hass)
        commands.clear()
        await set_state(hass, UPSTAIRS_SWITCH, STATE_UNAVAILABLE)
        await tick(hass, frozen, 3)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_OFF)
        await tick(hass, frozen, 1)
        assert not eco_met(hass)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_UNAVAILABLE)
        await tick(hass, frozen, 1)
        assert not eco_met(hass)
        assert STATE_ON not in commands


async def test_a_blip_that_takes_the_surplus_power_too_moves_nothing(hass, commands):
    """The inverter's sensors go together: the entity, and the figure the
    surplus is sized on."""
    with freeze_time(TRIGGER) as frozen:
        hass.states.async_set(SURPLUS_POWER, "4000", SPARE)
        await heating(
            hass, frozen, "surplus", **{CONF_SURPLUS_POWER_ENTITY: SURPLUS_POWER}
        )
        commands.clear()
        for entity_id in (PV_EXCESS, SURPLUS_POWER, UPSTAIRS_SWITCH):
            await set_state(hass, entity_id, STATE_UNAVAILABLE)
        await set_state(hass, UPSTAIRS_SENSOR, "39.5")
        await tick(hass, frozen, 40)
        hass.states.async_set(SURPLUS_POWER, "2000", SPARE)
        await set_state(hass, PV_EXCESS, STATE_ON)
        await tick(hass, frozen, 10)
        await set_state(hass, UPSTAIRS_SWITCH, STATE_ON)
        for _ in range(12):
            await tick(hass, frozen, 10)
        assert commands == []
        attributes = hass.states.get(UPSTAIRS).attributes
        assert attributes["fleet_hold_reason"] is None
        assert attributes["surplus_boost_locked_until"] is None


# ---------------------------------------------------------------- the restart

RESTORED = {
    "temperature": 50,
    "smart_eco_mode": "auto_resume",
    "smart_eco_last_heating_mode": "electric",
    "surplus_boost_enabled": False,
}


async def started(hass, *, source="Generator", relay=STATE_OFF, **extra):
    """Restored at electric, 45 C against a target of 50, no surplus."""
    if source is not ABSENT:
        hass.states.async_set(SOURCE, source)
    extra.setdefault("restored", RESTORED)
    await restarted(
        hass,
        tank="45",
        relay_found=relay,
        **{CONF_UTILITY_ENTITY: SOURCE, CONF_UTILITY_STATE: "Utility", **extra},
    )


@pytest.mark.parametrize("mode", ["electric", "performance"])
@pytest.mark.parametrize("power", [True, False])
@pytest.mark.parametrize("source", ["Generator", ABSENT, STATE_UNAVAILABLE])
async def test_a_restart_starts_no_tank_that_was_off(
    hass, commands, source, power, mode
):
    """Not at the load, not during the grace, and it is parked at its end."""
    with freeze_time(TRIGGER) as frozen:
        extra = {CONF_SURPLUS_POWER_ENTITY: SURPLUS_POWER} if power else {}
        await started(hass, source=source, mode=mode, **extra)
        attributes = hass.states.get(UPSTAIRS).attributes
        assert hass.states.get(UPSTAIRS).state == mode
        assert attributes["smart_eco_state"] == "Starting up"
        assert attributes["fleet_hold_reason"].startswith("startup")
        await finish_starting(hass)
        for _ in range(17):
            await tick(hass, frozen, 10)
        assert hass.states.get(UPSTAIRS).state == mode
        await tick(hass, frozen, 20)
        assert hass.states.get(UPSTAIRS).state == STATE_OFF
        assert STATE_ON not in commands


async def test_a_long_start_does_not_outlast_it(hass, commands):
    """The wait's own retry comes round before Home Assistant has started."""
    with freeze_time(TRIGGER) as frozen:
        await started(hass)
        for _ in range(4):
            await tick(hass, frozen, STARTUP_GRACE.total_seconds())
        assert commands == []


async def test_a_tank_that_was_heating_goes_on(hass, commands):
    """The grace's own purpose is untouched: an element that is on stays on."""
    with freeze_time(TRIGGER) as frozen:
        await started(hass, relay=STATE_ON)
        await finish_starting(hass)
        await tick(hass, frozen, 170)
        assert commands == []


async def test_a_supply_that_allows_it_starts_it_at_once(hass, commands):
    """A true condition is trusted inside the grace, as before."""
    with freeze_time(TRIGGER) as frozen:
        await started(hass)
        await finish_starting(hass)
        await tick(hass, frozen, 30)
        assert commands == []
        await set_state(hass, SOURCE, "Utility")
        assert commands == [STATE_ON]


async def test_a_supply_read_at_the_load_starts_it_at_once(hass, commands):
    with freeze_time(TRIGGER):
        await started(hass, source="Utility")
        assert commands == [STATE_ON]


@pytest.mark.parametrize(
    ("mode", "service", "data"),
    [
        ("electric", "turn_on", {}),
        ("off", "turn_on", {}),
        ("off", "set_operation_mode", {"operation_mode": "electric"}),
    ],
)
async def test_a_person_starts_it_inside_the_grace(
    hass, commands, mode, service, data
):
    """What pauses Smart Eco at any other time does here."""
    with freeze_time(TRIGGER) as frozen:
        await started(hass, mode=mode)
        await finish_starting(hass)
        await tick(hass, frozen, 10)
        assert commands == []
        await hass.services.async_call(
            "water_heater", service, {"entity_id": UPSTAIRS, **data}, blocking=True
        )
        await hass.async_block_till_done()
        assert commands == [STATE_ON]


@pytest.mark.parametrize(
    ("smart_eco_mode", "template"), [("off", ""), ("auto_resume", "{{ true }}")]
)
async def test_heat_eco_does_not_withhold_is_not_delayed(
    hass, commands, smart_eco_mode, template
):
    """Smart Eco off is a plain thermostat; a true template allows heat."""
    with freeze_time(TRIGGER):
        await started(
            hass,
            restored={**RESTORED, "smart_eco_mode": smart_eco_mode},
            **{CONF_ECO_TEMPLATE: template},
        )
        assert commands == [STATE_ON]


@pytest.mark.parametrize("relay", [STATE_OFF, STATE_ON])
async def test_a_shed_released_inside_the_grace_starts_nothing(hass, commands, relay):
    """How a tank is found at electric with its relay off on a generator: the
    balancer's shed leaves the mode alone, and its release runs control. The same for
    one that was heating at the restart: off is off, whoever switched it."""
    with freeze_time(TRIGGER) as frozen:
        await started(hass, relay=relay)
        await finish_starting(hass)
        for service in ("shed", "release"):
            await hass.services.async_call(
                "generic_water_heater", service, {"entity_id": UPSTAIRS}, blocking=True
            )
            await tick(hass, frozen, 5)
        assert STATE_ON not in commands


@pytest.mark.parametrize("found", [STATE_ON, STATE_OFF])
async def test_a_relay_that_reports_late_is_left_as_it_is(hass, commands, found):
    with freeze_time(TRIGGER) as frozen:
        await started(hass, relay=STATE_UNAVAILABLE)
        await finish_starting(hass)
        await tick(hass, frozen, 20)
        await set_state(hass, UPSTAIRS_SWITCH, found)
        await tick(hass, frozen, 100)
        assert commands == []
