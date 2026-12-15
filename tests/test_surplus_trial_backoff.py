"""A failed probe of a held-back array waits longer each time (4.8.2).

2026-12-15, a full pack and a tank at 21 C. The surplus power sensor read 0 to
500 W, far short of the 1850 W element, but each time the pack had been full
and quiet for a minute it said the array was held back (`curtailed`), and the
fit let the tank in to find out. The element drew, the reading went to
-1000 W, and the battery-judged detector withdrew the surplus about two
minutes later, before the fit's own release (150 s for a heater alone). That
path was the short-run lockout: 30 minutes, and the surplus leaving started
the fit's failure count again. So the tank was tried at 11:58 and 12:34 (and
would have gone on every half hour), two minutes of the pack each time.

Now a start the number alone would refuse is a trial (fleet.surplus_trial),
and a trial that ends short doubles the wait however it ends: 30, 60, 120
minutes. The surplus leaving no longer starts the count again; a run that
lasts does, and so does a failure more than SURPLUS_FIT_LOCKOUT_MAX after the
last wait ended.
"""

from datetime import timedelta

from freezegun import freeze_time
from homeassistant.components.water_heater import STATE_ELECTRIC
from homeassistant.const import STATE_OFF, STATE_ON
import homeassistant.util.dt as dt_util

from custom_components.generic_water_heater import (
    CONF_SURPLUS_BOOST_TARGET,
    SMART_ECO_MODE_OFF,
)
from custom_components.generic_water_heater.fleet import SurplusReading, surplus_trial
from custom_components.generic_water_heater.water_heater_const import (
    SURPLUS_BOOST_LOCKOUT,
    SURPLUS_BOOST_SHORT_RUN,
    SURPLUS_FIT_LOCKOUT_MAX,
)
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    DOWNSTAIRS_SWITCH,
    PV_EXCESS,
    UPSTAIRS_SENSOR,
    UPSTAIRS_SWITCH,
    auto_enable_custom_integrations,
    entities,
    world,
)
from tests.test_surplus_fit import (
    SOURCE,
    T0,
    UPSTAIRS,
    Supply,
    surplus_arrives,
    ons,
    run,
    setup_pair,
)

# What the detector on the install does with the pack: withdraw the surplus
# after this long discharging, announce it again after this long full and quiet.
WITHDRAW_AFTER = 120
ANNOUNCE_AFTER = 60
STEP = 10


async def live(hass, frozen, supply, seconds):
    """Let time pass with a battery-judged detector in front of the heaters."""
    short = quiet = 0
    for _ in range(int(seconds / STEP)):
        balance = supply.pv - supply.house - (
            1850 if hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON else 0
        )
        excess = hass.states.get(PV_EXCESS).state == STATE_ON
        short = short + STEP if balance < 0 else 0
        quiet = quiet + STEP if balance >= 0 else 0
        if excess and short >= WITHDRAW_AFTER:
            hass.states.async_set(PV_EXCESS, STATE_OFF)
        elif not excess and quiet >= ANNOUNCE_AFTER:
            hass.states.async_set(PV_EXCESS, STATE_ON)
        await run(hass, frozen, supply, STEP, step=STEP)


async def until_tried(hass, frozen, supply, world, times, limit):
    """Run until the tank has been switched on `times` times, then let the
    probe fail (the detector takes WITHDRAW_AFTER). Returns the seconds it took."""
    waited = 0
    while ons(world, UPSTAIRS_SWITCH) < times:
        assert waited < limit, f"not tried a {times}th time in {limit}s"
        await live(hass, frozen, supply, STEP)
        waited += STEP
    await live(hass, frozen, supply, 300)
    return waited


def lockout_left(hass):
    locked = hass.states.get(UPSTAIRS).attributes["surplus_boost_locked_until"]
    if locked is None:
        return None
    return dt_util.parse_datetime(locked) - dt_util.utcnow()


async def test_2026_12_15_each_failed_probe_waits_twice_as_long(hass, world):  # noqa: F811
    """The day itself: 500 W of hidden array against an 1850 W element.

    Until 4.8.2 this tried the tank every half hour all afternoon."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="21.3", down_temp="60")
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=1500, house=1000)
        world["turn_on"].clear()

        await live(hass, frozen, supply, 300)
        assert ons(world, UPSTAIRS_SWITCH) == 1
        assert hass.states.get(PV_EXCESS).state == STATE_ON   # announced again
        # The detector ended it, not the fit: the short-run path.
        assert heater._surplus_lock_reason == "short"
        assert heater._surplus_fit_failures == 1
        assert SURPLUS_BOOST_LOCKOUT - timedelta(minutes=5) < lockout_left(hass)
        assert lockout_left(hass) <= SURPLUS_BOOST_LOCKOUT

        # Tried again when the first wait ends, and waits an hour.
        waited = await until_tried(hass, frozen, supply, world, 2, 3600)
        assert waited < SURPLUS_BOOST_LOCKOUT.total_seconds()
        assert heater._surplus_fit_failures == 2
        assert SURPLUS_BOOST_LOCKOUT < lockout_left(hass) <= 2 * SURPLUS_BOOST_LOCKOUT

        # Then two hours, and no more than that.
        waited = await until_tried(hass, frozen, supply, world, 3, 7200)
        assert waited > SURPLUS_BOOST_LOCKOUT.total_seconds()
        assert heater._surplus_fit_failures == 3
        assert 2 * SURPLUS_BOOST_LOCKOUT < lockout_left(hass) <= SURPLUS_FIT_LOCKOUT_MAX
        waited = await until_tried(hass, frozen, supply, world, 4, 10800)
        assert waited > 2 * SURPLUS_BOOST_LOCKOUT.total_seconds()
        assert heater._surplus_fit_failures == 4
        assert 2 * SURPLUS_BOOST_LOCKOUT < lockout_left(hass) <= SURPLUS_FIT_LOCKOUT_MAX
        # Four tries in about four hours where 4.8.1 made eight.


async def test_a_start_the_reading_said_would_fit_still_waits_half_an_hour(hass, world):  # noqa: F811
    """Not a probe: the number covered the element, and the house rose under
    it. That is the 4.6.8 short run, one lockout each time, no count: the
    reading says it fits again only when it does."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="21.3", down_temp="60")
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=3600, house=1000, full=False)
        world["turn_on"].clear()

        await live(hass, frozen, supply, 120)
        assert ons(world, UPSTAIRS_SWITCH) == 1
        assert heater._surplus_trial is False
        supply.house = 1900                                   # under the fit's release
        await live(hass, frozen, supply, 300)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert heater._surplus_fit_failures == 0
        assert SURPLUS_BOOST_LOCKOUT - timedelta(minutes=5) < lockout_left(hass)
        assert lockout_left(hass) <= SURPLUS_BOOST_LOCKOUT


async def test_a_probe_that_lasts_starts_the_count_again(hass, world):  # noqa: F811
    """One failed probe, then the sun comes out: the next probe holds past
    SURPLUS_BOOST_SHORT_RUN, and when that surplus leaves the count is gone."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="21.3", down_temp="60")
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=1500, house=1000)
        await live(hass, frozen, supply, 300)
        assert heater._surplus_fit_failures == 1

        supply.pv = 3500                                      # 2.5 kW hidden
        await live(hass, frozen, supply, 1800)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        assert heater._surplus_trial is True                  # let in on `curtailed`
        await live(hass, frozen, supply, SURPLUS_BOOST_SHORT_RUN.total_seconds())

        supply.pv = 0
        await live(hass, frozen, supply, 200)
        assert hass.states.get(PV_EXCESS).state == STATE_OFF
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert heater._surplus_fit_failures == 0
        assert heater._surplus_trial is False


async def test_the_count_lapses_two_hours_after_the_last_wait(hass, world):  # noqa: F811
    """Yesterday afternoon's last probe says nothing about this morning's."""
    with freeze_time(T0):
        await setup_pair(hass)
        heater = entities(hass)["Upstairs"]
        now = dt_util.utcnow()
        assert heater._count_failed_start(now) == SURPLUS_BOOST_LOCKOUT
        now += SURPLUS_BOOST_LOCKOUT + timedelta(minutes=4)
        assert heater._count_failed_start(now) == 2 * SURPLUS_BOOST_LOCKOUT
        ended = heater._surplus_fit_failed_until
        # Just inside the window: still in a row.
        assert heater._count_failed_start(ended + SURPLUS_FIT_LOCKOUT_MAX) == (
            SURPLUS_FIT_LOCKOUT_MAX
        )
        ended = heater._surplus_fit_failed_until
        later = ended + SURPLUS_FIT_LOCKOUT_MAX + timedelta(seconds=1)
        assert heater._count_failed_start(later) == SURPLUS_BOOST_LOCKOUT
        assert heater._surplus_fit_failures == 1


def test_what_counts_as_a_trial():
    # Held back and short of the draw by the number: a probe.
    assert surplus_trial(SurplusReading(500, True), 1850)
    # Held back, but the number covers it with the margin: not a probe.
    assert not surplus_trial(SurplusReading(2100, True), 1850)
    assert surplus_trial(SurplusReading(2000, True), 1850)   # inside the margin
    # Not held back: the fit refuses that one, it is never let in.
    assert not surplus_trial(SurplusReading(500, False), 1850)
    # No reading: let in on trust, not as a probe of anything.
    assert not surplus_trial(SurplusReading(None, True), 1850)
    # A heater never seen running is taken at the assumed draw.
    assert surplus_trial(SurplusReading(1900, True), None)


async def test_a_probe_held_by_the_stagger_is_still_a_probe(hass, world):  # noqa: F811
    """Admitted on `curtailed`, then held a minute by the stagger behind a
    sibling a person switched on. The retry goes through on the claim, on a
    reading that no longer says held back: what the heater was let in on is
    the first reading, so the run is still a probe.

    Only while the claim lasts: any report from the relay that reads off
    (an attribute update included) gives the claim up, as it did before
    4.8.2, and the retry is then a fresh question on the reading of the
    moment. That is safe, and not what this test is about."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="21.3", down_temp="30")
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=2700, house=1000)
        supply.publish()
        hass.states.async_set(DOWNSTAIRS_SWITCH, STATE_ON)     # at the wall
        await run(hass, frozen, supply, 5)
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        await run(hass, frozen, supply, 10)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert heater._fleet.holds_surplus(heater._entry_id)   # admitted, staggered
        assert heater._surplus_trial is True

        supply.full = False                                     # 500 W, said plainly
        await run(hass, frozen, supply, 90)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        assert heater._surplus_trial is True


async def test_a_heater_the_fit_takes_back_after_a_long_run_starts_the_count_again(hass, world):  # noqa: F811
    """Two failed probes behind it, then a run of fifteen minutes that the
    house overtakes: the fit releases it after a run that lasted, so the
    next failure waits half an hour again, not two hours."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="21.3", down_temp="60")
        heater = entities(hass)["Upstairs"]
        heater._surplus_fit_failures = 2
        heater._surplus_fit_failed_until = dt_util.utcnow()
        supply = Supply(hass, pv=3600, house=650)
        await surplus_arrives(hass, frozen, supply, 900, step=15)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        supply.house = 2000
        await run(hass, frozen, supply, 200)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert heater._surplus_lock_reason == "fit"
        assert heater._surplus_fit_failures == 0


def set_temp(hass, supply, value):
    supply.temps[UPSTAIRS_SENSOR] = value
    hass.states.async_set(UPSTAIRS_SENSOR, str(value), {"device_class": "temperature"})


async def test_a_probe_that_heats_the_tank_to_target_starts_the_count_again(hass, world):  # noqa: F811
    """Found in review. The sunny-day success: a probe heats for a quarter of
    an hour and stops at its target with the surplus still on. Nothing judged
    that run, so the next failed probe waited an hour."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="21.3", down_temp="60")
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=1500, house=1000)
        await live(hass, frozen, supply, 300)
        assert heater._surplus_fit_failures == 1

        supply.pv = 3500
        await until_tried(hass, frozen, supply, world, 2, 3600)
        await live(hass, frozen, supply, 900)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        set_temp(hass, supply, 49.0)                      # at its target
        await live(hass, frozen, supply, 60)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert hass.states.get(PV_EXCESS).state == STATE_ON
        assert heater._surplus_fit_failures == 0
        assert heater._surplus_trial is False

        set_temp(hass, supply, 40.0)                      # a bath
        supply.pv = 1500                                  # and a cloud
        await until_tried(hass, frozen, supply, world, 3, 3600)
        assert heater._surplus_fit_failures == 1
        assert lockout_left(hass) <= SURPLUS_BOOST_LOCKOUT


async def test_heat_the_fit_never_asked_about_does_not_inherit_a_probe(hass, world):  # noqa: F811
    """Found in review. With the policy off a boost on `curtailed` is a probe;
    it reaches its target and stops with the surplus still on. Later the
    plain thermostat heats (the fit is not asked about that heat), and the
    surplus leaves within minutes: a short run, but not a probe's."""
    with freeze_time(T0) as frozen:
        await setup_pair(
            hass, up_temp="55", down_temp="60", **{CONF_SURPLUS_BOOST_TARGET: 65.0}
        )
        heater = entities(hass)["Upstairs"]
        heater._smart_eco_mode = SMART_ECO_MODE_OFF
        heater._current_operation = STATE_ELECTRIC
        await heater.async_set_surplus_boost_enabled(True)
        supply = Supply(hass, pv=3500, house=1000)
        await live(hass, frozen, supply, 180)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        assert heater._surplus_trial is True

        set_temp(hass, supply, 66.0)
        await live(hass, frozen, supply, 60)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert hass.states.get(PV_EXCESS).state == STATE_ON

        # Later, with a failure on the count from some other probe: what the
        # probe was let in on, and when, must not reach the next run either.
        await live(hass, frozen, supply, 900)
        heater._surplus_fit_failures = 1
        heater._surplus_fit_failed_until = dt_util.utcnow()
        set_temp(hass, supply, 40.0)
        for _ in range(12):
            await live(hass, frozen, supply, 10)
            if hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON:
                break
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        supply.pv = 0
        await live(hass, frozen, supply, 200)
        assert hass.states.get(PV_EXCESS).state == STATE_OFF
        assert heater._surplus_fit_failures == 1


async def test_a_start_the_number_fitted_is_not_doubled_by_the_fit(hass, world):  # noqa: F811
    """Found in review. The reading covered the element, the house rose, the
    fit took it back. That is not a probe: it waits the one lockout, and again
    the next time, however many surplus windows apart."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="40", down_temp="60")
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=3000, house=650, full=False)
        for _ in range(2):
            supply.house = 650
            await surplus_arrives(hass, frozen, supply, 240, step=10)
            assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
            assert heater._surplus_trial is False
            supply.house = 2200
            await run(hass, frozen, supply, 200, step=5)
            assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
            assert heater._surplus_lock_reason == "fit"
            assert heater._surplus_fit_failures == 0
            assert lockout_left(hass) <= SURPLUS_BOOST_LOCKOUT
            hass.states.async_set(PV_EXCESS, STATE_OFF)
            await run(hass, frozen, supply, 3700, step=60)


async def test_a_lasting_probe_switched_off_at_the_wall_starts_the_count_again(hass, world):  # noqa: F811
    """The relay going off without a command ends the run too: the claim is
    given up at the switch's own event, before any control pass."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="21.3", down_temp="60")
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=1500, house=1000)
        await live(hass, frozen, supply, 300)
        assert heater._surplus_fit_failures == 1
        supply.pv = 3500
        await until_tried(hass, frozen, supply, world, 2, 3600)
        await live(hass, frozen, supply, 900)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        hass.states.async_set(UPSTAIRS_SWITCH, STATE_OFF)       # at the wall
        await hass.async_block_till_done()
        assert heater._surplus_fit_failures == 0


async def test_a_short_run_that_reaches_its_target_leaves_the_count(hass, world):  # noqa: F811
    """Ten minutes is what says a run fitted. A probe that tops up a tank
    already near its target in two says nothing either way."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="21.3", down_temp="60")
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=1500, house=1000)
        await live(hass, frozen, supply, 300)
        assert heater._surplus_fit_failures == 1
        supply.pv = 3500
        await until_tried(hass, frozen, supply, world, 2, 3600)
        set_temp(hass, supply, 49.0)
        await live(hass, frozen, supply, 60)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert heater._surplus_fit_failures == 1


async def test_a_probe_held_on_by_its_minimum_after_the_fit_took_it_back_still_counts(hass, world):  # noqa: F811
    """The fit takes a failed probe back at once, but a minimum on-time keeps
    the relay closed past ten minutes. That is not a run that lasted."""
    with freeze_time(T0) as frozen:
        await setup_pair(
            hass, up_temp="21.3", down_temp="60", min_on_duration={"seconds": 700}
        )
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=1500, house=1000)
        await surplus_arrives(hass, frozen, supply, 300)       # no detector here
        assert heater._surplus_lock_reason == "fit"
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        await run(hass, frozen, supply, 600, step=10)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert heater._surplus_fit_failures == 1


async def test_utility_heat_handed_to_the_surplus_is_not_a_run_that_lasted(hass, world):  # noqa: F811
    """Found in review. Half an hour on the utility, then the utility leaves
    and the surplus carries on: the fit adopts the claim, dated from the
    element's start. A minute later the tank is at target. That minute on the
    surplus proves nothing, so the count stands."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="40", down_temp="60", source="Utility")
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=1500, house=1000)
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await run(hass, frozen, supply, 1800, step=30)          # on the utility
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        heater._surplus_fit_failures = 2
        heater._surplus_fit_failed_until = dt_util.utcnow() - timedelta(minutes=5)
        hass.states.async_set(SOURCE, "Battery")
        await run(hass, frozen, supply, 60, step=5)
        assert heater._fleet.holds_surplus(heater._entry_id)    # adopted
        set_temp(hass, supply, 49.0)
        await run(hass, frozen, supply, 10, step=5)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert heater._surplus_fit_failures == 2


async def test_ten_minutes_from_the_admission_is_a_run_that_lasted(hass, world):  # noqa: F811
    with freeze_time(T0):
        await setup_pair(hass)
        heater = entities(hass)["Upstairs"]
        now = dt_util.utcnow()
        for admitted, kept in (
            (now - SURPLUS_BOOST_SHORT_RUN + timedelta(seconds=1), 1),
            (now - SURPLUS_BOOST_SHORT_RUN, 0),
            (None, 1),
        ):
            heater._surplus_fit_failures = 1
            heater._surplus_admitted_at = admitted
            heater._note_lasting_run(now)
            assert heater._surplus_fit_failures == kept


async def test_a_probe_the_detector_ended_and_its_minimum_held_on_still_counts(hass, world):  # noqa: F811
    """The surplus leaves two minutes into a probe; a minimum on-time keeps
    the relay closed past ten minutes from the admission. The run was judged
    when the surplus left: the relay opening later is not a run that lasted."""
    with freeze_time(T0) as frozen:
        await setup_pair(
            hass, up_temp="21.3", down_temp="60", min_on_duration={"seconds": 700}
        )
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=1500, house=1000)
        await live(hass, frozen, supply, 300)
        assert heater._surplus_fit_failures == 1
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON   # held on
        await live(hass, frozen, supply, 600)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert heater._surplus_fit_failures == 1


async def test_a_probe_held_by_the_stagger_is_judged_from_its_relay(hass, world):  # noqa: F811
    """Found in review. Held 50 s by the stagger, then nine and a half
    minutes on the relay before the surplus leaves: ten minutes from the
    admission, but a short run. It was judged both, and the reset undid the
    count the lockout then started again at one."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="21.3", down_temp="30")
        heater = entities(hass)["Upstairs"]
        heater._surplus_fit_failures = 2
        heater._surplus_fit_failed_until = dt_util.utcnow()
        supply = Supply(hass, pv=5000, house=1000)
        supply.publish()
        hass.states.async_set(DOWNSTAIRS_SWITCH, STATE_ON)     # at the wall
        await run(hass, frozen, supply, 5)
        hass.states.async_set(PV_EXCESS, STATE_ON)
        await hass.async_block_till_done()
        await run(hass, frozen, supply, 10)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert heater._surplus_trial is True
        while hass.states.get(UPSTAIRS_SWITCH).state != STATE_ON:
            await run(hass, frozen, supply, 5)
        await run(hass, frozen, supply, 570, step=15)
        hass.states.async_set(PV_EXCESS, STATE_OFF)
        await hass.async_block_till_done()
        assert heater._surplus_fit_failures == 3


async def test_an_on_the_relay_ignored_does_not_make_a_failed_probe_last(hass, world):  # noqa: F811
    """Found in review. The first ON is lost, the claim stays, and the relay
    comes on twelve minutes after the admission; the probe then fails in two.
    Judged from the relay, that is a failure, not a run that lasted."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="21.3", down_temp="60")
        heater = entities(hass)["Upstairs"]
        heater._surplus_fit_failures = 2
        heater._surplus_fit_failed_until = dt_util.utcnow()
        lost = []

        async def deaf(call):
            lost.append(call)

        hass.services.async_register("homeassistant", "turn_on", deaf)
        supply = Supply(hass, pv=1500, house=1000)
        await live(hass, frozen, supply, 120)
        assert lost and heater._surplus_trial is True
        await live(hass, frozen, supply, 720)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF

        async def obey(call):
            ids = call.data["entity_id"]
            for entity_id in [ids] if isinstance(ids, str) else ids:
                hass.states.async_set(entity_id, STATE_ON)

        hass.services.async_register("homeassistant", "turn_on", obey)
        set_temp(hass, supply, 21.4)
        await hass.async_block_till_done()
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        await live(hass, frozen, supply, 300)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert heater._surplus_fit_failures == 3


async def test_an_admission_does_not_outlive_heat_the_utility_took_over(hass, world):  # noqa: F811
    """Found in review. Admitted on the surplus, then the utility arrives and
    the claim is given up; twenty minutes later the utility leaves and a
    minute on the surplus brings the tank to target. That is repro D's minute
    again, reached through the old admission."""
    with freeze_time(T0) as frozen:
        await setup_pair(hass, up_temp="40", down_temp="60")
        heater = entities(hass)["Upstairs"]
        supply = Supply(hass, pv=3500, house=1000)
        await surplus_arrives(hass, frozen, supply, 120, step=10)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_ON
        assert heater._surplus_admitted_at is not None
        hass.states.async_set(SOURCE, "Utility")
        await run(hass, frozen, supply, 1200, step=30)
        assert heater._surplus_admitted_at is None
        heater._surplus_fit_failures = 2
        heater._surplus_fit_failed_until = dt_util.utcnow()
        hass.states.async_set(SOURCE, "Battery")
        await run(hass, frozen, supply, 60, step=10)
        set_temp(hass, supply, 49.0)
        await run(hass, frozen, supply, 10, step=5)
        assert hass.states.get(UPSTAIRS_SWITCH).state == STATE_OFF
        assert heater._surplus_fit_failures == 2
