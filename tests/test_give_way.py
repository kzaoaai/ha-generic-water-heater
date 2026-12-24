"""A boost gives way (4.9.0): the two real entries against the supply model.

Downstairs (1190 W) boosts on a full pack toward 65 C; upstairs (1850 W) is
emptied by a shower and wants its normal 48 C back. Until 4.9.0 upstairs could
only be tried on top of the boost, and on 2026-12-16 two such tries failed
while downstairs went from 43 to 49.5 C. With "Give way to a colder tank" on
(the default) downstairs steps aside and upstairs starts in its place.

The fleet's own rules are unit-tested in test_fleet_give_way.py.
"""

from datetime import timedelta

from freezegun import freeze_time
import pytest
from homeassistant.const import STATE_OFF, STATE_ON
import homeassistant.util.dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.generic_water_heater import (
    CONF_SURPLUS_BOOST_GIVE_WAY,
    CONF_SURPLUS_BOOST_TARGET,
    DEFAULT_SURPLUS_BOOST_GIVE_WAY,
)
from custom_components.generic_water_heater.config_flow import (
    _apply_cleared_and_defaults,
)
from custom_components.generic_water_heater.water_heater_const import (
    SURPLUS_BOOST_LOCKOUT,
    SURPLUS_GIVE_WAY_LOCKOUT,
)
from custom_components.generic_water_heater.fleet import (
    SURPLUS_GIVE_WAY_TRIAL_SECONDS,
    SURPLUS_GIVE_WAY_WAIT_SECONDS,
)
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    DOWNSTAIRS_SWITCH,
    DOWNSTAIRS_SENSOR,
    UPSTAIRS_SENSOR,
    UPSTAIRS_SWITCH,
    auto_enable_custom_integrations,
    commanded,
    entities,
    world,
)
from tests.test_surplus_fit import (
    DOWN_METER,
    DOWNSTAIRS,
    label,
    T0,
    WAITING,
    Supply,
    run,
    setup_pair,
    surplus_arrives,
)

BOOST = {CONF_SURPLUS_BOOST_TARGET: 65.0}


async def boosting_downstairs(hass, frozen, supply, **options):
    """Upstairs hot (49 C against 48), downstairs at 50 C boosting alone."""
    await setup_pair(hass, up_temp="49", down_temp="50", **BOOST, **options)
    await entities(hass)["Downstairs"].async_set_surplus_boost_enabled(True)
    await surplus_arrives(hass, frozen, supply, 120)
    assert hass.states.get(DOWNSTAIRS_SWITCH).state == STATE_ON
    assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF


async def shower(hass, supply, temp=28.8):
    """Two readings: a single one that far from the last is held back as a
    possible spike until the next confirms it (temperature_filter.py)."""
    for value in (temp + 0.1, temp):
        supply.temps[UPSTAIRS_SENSOR] = value
        hass.states.async_set(UPSTAIRS_SENSOR, str(value), {"device_class": "temperature"})
        await hass.async_block_till_done()


async def test_the_boost_steps_aside_and_the_short_tank_starts_in_its_place(hass, world):  # noqa: F811
    """3.8 kW of sun, a 650 W house: room for one heater and the array held
    back with downstairs on. Upstairs asks; downstairs goes within seconds,
    upstairs starts a settle later, and downstairs waits out upstairs' trial
    (12 minutes), not charged a failure, and stays off through it."""
    with freeze_time(T0) as frozen:
        supply = Supply(hass, pv=3800, house=650)
        await boosting_downstairs(hass, frozen, supply)
        down = entities(hass)["Downstairs"]
        world["turn_on"].clear()
        world["turn_off"].clear()

        await shower(hass, supply)
        await run(hass, frozen, supply, 10)
        assert commanded(world["turn_off"]) == [DOWNSTAIRS_SWITCH]
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert down._surplus_boost_locked_until is not None
        wait = down._surplus_boost_locked_until - frozen.time_to_freeze.replace(
            tzinfo=down._surplus_boost_locked_until.tzinfo
        )
        assert SURPLUS_GIVE_WAY_LOCKOUT - timedelta(seconds=15) < wait <= (
            SURPLUS_GIVE_WAY_LOCKOUT
        )
        assert down._surplus_fit_failures == 0
        # The fit's own lockout: its label is the fit's "Waiting for more surplus".
        assert down._surplus_lock_reason == "fit"
        assert label(hass, DOWNSTAIRS) == WAITING

        await run(hass, frozen, supply, 70)
        assert commanded(world["turn_on"]) == [UPSTAIRS_SWITCH]
        up = entities(hass)["Upstairs"]
        # A start made room for is a probe, whatever the reading says.
        assert up._surplus_trial is True
        # Once upstairs has started, downstairs' wait is its trial and two
        # minutes, counted from that start, not the ceiling from the release.
        trial_end = up._surplus_admitted_at + timedelta(seconds=SURPLUS_GIVE_WAY_TRIAL_SECONDS)
        assert down._surplus_boost_locked_until == trial_end

        # Upstairs' trial runs its ten minutes with downstairs off: the boost
        # does not come back on top of it inside them (the first build's five
        # minutes did, and was released as the last admitted).
        await run(hass, frozen, supply, 600)
        assert commanded(world["turn_on"]) == [UPSTAIRS_SWITCH]
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        assert down._surplus_fit_failures == 0


async def test_on_a_number_the_swap_is_asked_and_its_start_is_still_a_probe(hass, world):  # noqa: F811
    """The pack still charging, so the reading is a number: 1.5 kW spare with
    downstairs on. Upstairs (1850 W) does not fit it; with downstairs' 1200 W
    freed it would (2.7 kW against 1850 W and the swap margin). After the swap
    the number says upstairs fits, and its start is a probe all the same: if
    the number was wrong it waits longer each time."""
    with freeze_time(T0) as frozen:
        supply = Supply(hass, pv=650 + 1190 + 1500, house=650, full=False)
        await boosting_downstairs(hass, frozen, supply)
        world["turn_on"].clear()
        world["turn_off"].clear()
        await shower(hass, supply)
        await run(hass, frozen, supply, 90)
        assert commanded(world["turn_off"]) == [DOWNSTAIRS_SWITCH]
        assert commanded(world["turn_on"]) == [UPSTAIRS_SWITCH]
        assert entities(hass)["Upstairs"]._surplus_trial is True


async def test_a_meter_report_tells_the_fleet_the_draw(hass, world):  # noqa: F811
    """The draw reaches the fleet with the meter's report, not only with the
    next control pass: a tank sensor that reports on half-degree steps can
    leave the pass 25 minutes away, and the swap's number needs the draw."""
    with freeze_time(T0) as frozen:
        supply = Supply(hass, pv=650 + 1190 + 1500, house=650, full=False)
        await boosting_downstairs(hass, frozen, supply)
        down = entities(hass)["Downstairs"]
        hass.states.async_set(DOWN_METER, "1600", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        claim = down._fleet.surplus_snapshot()["claims"][down._entry_id]
        assert claim["draw_w"] == 1600


async def test_with_the_option_off_the_boost_carries_on(hass, world):  # noqa: F811
    """The behaviour before 4.9.0: upstairs is tried on top of the boost."""
    with freeze_time(T0) as frozen:
        supply = Supply(hass, pv=3800, house=650)
        await boosting_downstairs(
            hass, frozen, supply, **{CONF_SURPLUS_BOOST_GIVE_WAY: False}
        )
        world["turn_on"].clear()
        world["turn_off"].clear()
        await shower(hass, supply)
        await run(hass, frozen, supply, 90)
        assert commanded(world["turn_off"]) == []
        assert commanded(world["turn_on"]) == [UPSTAIRS_SWITCH]
        assert hass.states.get(DOWNSTAIRS_SWITCH).state == STATE_ON


async def test_a_swap_whose_start_fails_waits_longer_each_time(hass, world):  # noqa: F811
    """2.2 kW of sun: the boost fits, upstairs alone does not (300 W short).
    Each swap costs downstairs an off and an on and upstairs one failed probe,
    and upstairs waits 30, then 60 minutes, each counted from its own failure;
    downstairs is never charged."""
    with freeze_time(T0) as frozen:
        supply = Supply(hass, pv=2200, house=650)
        await boosting_downstairs(hass, frozen, supply)
        up = entities(hass)["Upstairs"]
        down = entities(hass)["Downstairs"]
        world["turn_on"].clear()
        world["turn_off"].clear()

        async def until_failure(count, limit):
            for _ in range(limit // 5):
                if up._surplus_fit_failures >= count:
                    return dt_util.utcnow()
                await run(hass, frozen, supply, 5)
            raise AssertionError(f"no failure {count}")

        await shower(hass, supply)
        first_at = await until_failure(1, 600)
        # The swap, upstairs on, short, released after the hold for the last.
        assert commanded(world["turn_off"]) == [DOWNSTAIRS_SWITCH, UPSTAIRS_SWITCH]
        first_wait = up._surplus_boost_locked_until - first_at

        # Downstairs comes back on its boost once upstairs' start has failed,
        # not after a fixed wait: the boost fits alone and the surplus would
        # sit unused (second review).
        await run(hass, frozen, supply, 180)
        assert hass.states.get(DOWNSTAIRS_SWITCH).state == STATE_ON
        assert down._surplus_fit_failures == 0

        # Upstairs asks again after its 30 minutes: a second swap, a second
        # failure, and a wait twice as long.
        second_at = await until_failure(2, 2400)
        assert commanded(world["turn_off"]).count(DOWNSTAIRS_SWITCH) == 2
        second_wait = up._surplus_boost_locked_until - second_at
        assert abs(first_wait - SURPLUS_BOOST_LOCKOUT) < timedelta(seconds=10)
        assert abs(second_wait - 2 * SURPLUS_BOOST_LOCKOUT) < timedelta(seconds=10)
        assert down._surplus_fit_failures == 0


async def test_a_boost_held_on_by_its_minimum_on_time_is_not_asked(hass, world):  # noqa: F811
    """With a 15-minute minimum on-time an OFF asked of a boost a few minutes
    old is held back: the boost would stay on, the asker would wait ten
    minutes for nothing, and every release in the fleet would be held behind
    the one leaving. So it is not asked: upstairs is tried on top, as with
    the option off."""
    with freeze_time(T0) as frozen:
        supply = Supply(hass, pv=3800, house=650)
        await boosting_downstairs(hass, frozen, supply, min_on_duration={"minutes": 15})
        world["turn_on"].clear()
        world["turn_off"].clear()
        await shower(hass, supply)
        await run(hass, frozen, supply, 90)
        down = entities(hass)["Downstairs"]
        assert not down._fleet.surplus_giving_way(down._entry_id)
        assert commanded(world["turn_off"]) == []
        assert commanded(world["turn_on"]) == [UPSTAIRS_SWITCH]


async def test_heat_inside_the_hot_tolerance_is_not_a_boost_and_does_not_give_way(hass, world):  # noqa: F811
    """No boost at all: downstairs heats on the surplus from below its 45 C
    target and is still on at 46.5, inside a 3 C hot tolerance. By rank that
    is a tank that has its target, but its heat is the thermostat's, not a
    boost's, and the option promises only the boost's."""
    with freeze_time(T0) as frozen:
        supply = Supply(hass, pv=3800, house=650)
        await setup_pair(hass, up_temp="49", down_temp="40", hot_tolerance=3.0)
        await surplus_arrives(hass, frozen, supply, 120)
        assert hass.states.get(DOWNSTAIRS_SWITCH).state == STATE_ON
        supply.temps[DOWNSTAIRS_SENSOR] = 46.5
        hass.states.async_set(DOWNSTAIRS_SENSOR, "46.5", {"device_class": "temperature"})
        await run(hass, frozen, supply, 30)
        assert hass.states.get(DOWNSTAIRS_SWITCH).state == STATE_ON
        world["turn_off"].clear()
        await shower(hass, supply)
        await run(hass, frozen, supply, 90)
        down = entities(hass)["Downstairs"]
        assert not down._fleet.surplus_giving_way(down._entry_id)
        assert DOWNSTAIRS_SWITCH not in commanded(world["turn_off"])


@pytest.mark.parametrize("leaves", ["turned_off", "target_lowered"])
async def test_a_tank_that_leaves_before_starting_gives_the_room_back(hass, world, leaves):  # noqa: F811
    """Turned off, or given a target it already has, after the boost stepped
    aside and before it started: it never asks again, and the boost sat out the
    whole 22 minutes (review, 2026-12-24)."""
    with freeze_time(T0) as frozen:
        supply = Supply(hass, pv=3800, house=650)
        await boosting_downstairs(hass, frozen, supply)
        up = entities(hass)["Upstairs"]
        down = entities(hass)["Downstairs"]
        await shower(hass, supply)
        await run(hass, frozen, supply, 10)
        assert hass.states.get(DOWNSTAIRS_SWITCH).state == STATE_OFF, "test premise"
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF, "test premise"
        released = down._surplus_boost_locked_until - SURPLUS_GIVE_WAY_LOCKOUT
        if leaves == "turned_off":
            await up.async_turn_off()
        else:
            await up.async_set_temperature(temperature=20.0)
        await hass.async_block_till_done()

        # Still off just inside the wait, back just after it: the timer is all
        # that measures the wait, so an early one has to show here.
        inside = released + timedelta(seconds=SURPLUS_GIVE_WAY_WAIT_SECONDS - 10)
        await run(hass, frozen, supply, (inside - dt_util.utcnow()).total_seconds())
        assert hass.states.get(DOWNSTAIRS_SWITCH).state == STATE_OFF
        await run(hass, frozen, supply, 60)
        assert hass.states.get(DOWNSTAIRS_SWITCH).state == STATE_ON


async def test_a_second_give_way_drops_the_first_ones_look(hass, world, monkeypatch):  # noqa: F811
    """The look at the end of the wait is for the latest give-way. A first one
    left armed would end the second wait early (it takes a third heater to get
    there, so the two releases are called directly)."""
    with freeze_time(T0) as frozen:
        supply = Supply(hass, pv=3800, house=650)
        await boosting_downstairs(hass, frozen, supply)
        down = entities(hass)["Downstairs"]
        looked = []
        monkeypatch.setattr(down._fleet, "surplus_giving_way", lambda entry_id: True)
        monkeypatch.setattr(
            down._fleet, "expire_surplus_room", lambda entry_id, now: looked.append(now)
        )

        async def later(seconds):
            frozen.tick(timedelta(seconds=seconds))
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()

        await down._async_surplus_fit_release(dt_util.utcnow())
        await later(300)
        await down._async_surplus_fit_release(dt_util.utcnow())
        await later(SURPLUS_GIVE_WAY_WAIT_SECONDS - 1)
        assert looked == []
        await later(2)
        assert len(looked) == 1


async def test_a_disinfection_cycle_above_its_normal_target_does_not_ask(hass, world, monkeypatch):  # noqa: F811
    """A cycle is never ranked extra, whatever the tank's temperature, but
    the option makes room only for a tank below its normal target: the
    heater says which (`short`), not the rank."""
    with freeze_time(T0) as frozen:
        supply = Supply(hass, pv=3800, house=650)
        await boosting_downstairs(hass, frozen, supply)
        up = entities(hass)["Upstairs"]
        asked = []
        original = up._fleet.request_surplus

        def spy(entry_id, now, **kwargs):
            asked.append((entry_id, kwargs))
            return original(entry_id, now, **kwargs)

        monkeypatch.setattr(up._fleet, "request_surplus", spy)
        up._disinfecting = True
        assert up._current_temperature > up._target_temperature
        assert not up._below_normal_target()
        await up._async_heater_turn_on()
        await hass.async_block_till_done()
        mine = [kwargs for entry_id, kwargs in asked if entry_id == up._entry_id]
        assert mine and all(kwargs["short"] is False for kwargs in mine)
        up._disinfecting = False
        up._current_temperature = up._target_temperature - 1
        assert up._below_normal_target()


async def test_the_fleets_word_only_shortens_a_give_way_wait(hass, world):  # noqa: F811
    """`_surplus_room_returned` brings a give-way wait forward and does
    nothing else: not to another lockout, and never later."""
    with freeze_time(T0) as frozen:
        supply = Supply(hass, pv=3800, house=650)
        await boosting_downstairs(hass, frozen, supply)
        down = entities(hass)["Downstairs"]
        now = dt_util.utcnow()

        # The fit's own release (a failed try on top, not a give-way) is not
        # the fleet's to end, though the fleet still has this heater down as
        # the one that once made room.
        await down._async_surplus_fit_release(now)
        failed_until = down._surplus_boost_locked_until
        assert failed_until is not None
        down._surplus_room_returned(now)
        assert down._surplus_boost_locked_until == failed_until

        # Nor a lockout set after a give-way wait it replaced.
        down._surplus_gave_way_until = now + timedelta(minutes=22)
        down._surplus_boost_locked_until = now + timedelta(minutes=30)
        down._surplus_room_returned(now)
        assert down._surplus_boost_locked_until == now + timedelta(minutes=30)

        # A give-way wait is never made longer.
        down._surplus_boost_locked_until = now + timedelta(minutes=22)
        down._surplus_gave_way_until = down._surplus_boost_locked_until
        down._surplus_room_returned(now + timedelta(minutes=40))
        assert down._surplus_boost_locked_until == now + timedelta(minutes=22)

        # Brought forward to now, it ends.
        down._surplus_room_returned(now)
        await hass.async_block_till_done()
        await run(hass, frozen, supply, 5)
        assert down._surplus_boost_locked_until is None
        assert down._surplus_gave_way_until is None


async def test_the_option_is_on_for_an_entry_saved_before_it_existed(hass, world):  # noqa: F811
    with freeze_time(T0):
        await setup_pair(hass, **BOOST)
        fleet = entities(hass)["Downstairs"]._fleet
        assert fleet.get(entities(hass)["Downstairs"]._entry_id).gives_way is True


def test_a_save_without_the_field_stores_it_on():
    assert DEFAULT_SURPLUS_BOOST_GIVE_WAY is True
    assert _apply_cleared_and_defaults({})[CONF_SURPLUS_BOOST_GIVE_WAY] is True
    assert (
        _apply_cleared_and_defaults({"surplus_boost": {CONF_SURPLUS_BOOST_GIVE_WAY: False}})[
            CONF_SURPLUS_BOOST_GIVE_WAY
        ]
        is False
    )
