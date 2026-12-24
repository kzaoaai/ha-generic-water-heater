"""Unit tests for "a boost gives way" (4.9.0): the fleet's side.

A heater still short of its normal target that does not fit the surplus asks a
sibling whose heat is only the boost's to step aside, and starts in its place.
The case it was built for, 2026-12-16 on the owner's install: downstairs
(1190 W here) boosted 43 -> 49.5 C on a full pack while upstairs (1850 W) at
28 C was tried on top of it twice and failed both times.

Pure logic, no Home Assistant: the heaters' side is in test_give_way.py.
"""

from datetime import timedelta

import pytest

from custom_components.generic_water_heater.fleet import (
    SURPLUS_ARBITRATION_SECONDS,
    SURPLUS_GIVE_WAY_EVERY_SECONDS,
    SURPLUS_GIVE_WAY_MARGIN,
    SURPLUS_GIVE_WAY_TRIAL_SECONDS,
    SURPLUS_GIVE_WAY_WAIT_SECONDS,
    SURPLUS_MAKING_ROOM,
    SURPLUS_SETTLE_SECONDS,
    SURPLUS_WANT_TTL_SECONDS,
    SURPLUS_YIELD_SECONDS,
    HeaterFleet,
)
from tests.test_fleet_surplus import DOWN, DOWN_W, UP, UP_W, ask, at, spare

THIRD = "01JQ0000000000000000THIRD0"

# Room for the asker on the number: the boost's draw plus the reading must
# cover the asker's draw and the swap margin.
NEED = UP_W * (1 + SURPLUS_GIVE_WAY_MARGIN)


class Woken:
    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1


def build(*, down_gives_way=True, third=False):
    fleet = HeaterFleet()
    woken = Woken()
    fleet.register(UP, "Upstairs", stagger_seconds=0, gives_way=True)
    fleet.register(
        DOWN, "Downstairs", stagger_seconds=0, gives_way=down_gives_way, on_give_way=woken
    )
    if third:
        fleet.register(THIRD, "Third", stagger_seconds=0, gives_way=True)
    return fleet, woken


def boosting(fleet, entry_id=DOWN, seconds=0.0, *, extra=True, draw=DOWN_W):
    """``entry_id`` admitted on a big reading, drawing, and boosting past its
    normal target by the time the others ask (its word kept current, as the
    heater does on every pass)."""
    ask(fleet, entry_id, seconds, spare(5000), draw=draw)
    decision = ask(
        fleet, entry_id, seconds + SURPLUS_ARBITRATION_SECONDS, spare(5000), draw=draw
    )
    assert decision.admitted, decision.reason
    fleet.note_switch_on(entry_id, at(seconds + SURPLUS_ARBITRATION_SECONDS))
    fleet.note_surplus_heat(entry_id, extra=extra, draw_w=draw)


def short_tank_asks(fleet, seconds, reading, entry_id=UP, *, extra=False):
    """The tank short of its target asks twice (the arbitration window)."""
    ask(fleet, entry_id, seconds, reading, extra=extra)
    return ask(fleet, entry_id, seconds + SURPLUS_ARBITRATION_SECONDS, reading, extra=extra)


# The boost is well past the settle when the short tank asks.
LATER = 600.0


# --- who is asked --------------------------------------------------------------


def test_on_a_held_back_array_the_boost_gives_way_instead_of_a_probe_on_top():
    """12-16: 300 W spare, held back. The old answer was a probe on top."""
    fleet, woken = build()
    boosting(fleet)
    decision = short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    assert not decision.admitted
    assert decision.reason == SURPLUS_MAKING_ROOM
    assert decision.retry_after == SURPLUS_YIELD_SECONDS
    assert fleet.surplus_giving_way(DOWN)
    assert woken.calls == 1


def test_a_boost_whose_owner_turned_the_option_off_is_never_asked():
    fleet, woken = build(down_gives_way=False)
    boosting(fleet)
    decision = short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    # The old behaviour: a probe on top.
    assert decision.admitted
    assert not fleet.surplus_giving_way(DOWN)
    assert woken.calls == 0
    assert not fleet.surplus_made_room(UP)


def test_heat_short_of_its_own_target_never_gives_way():
    """Downstairs below its normal target is hot water in the making, not a
    boost: it is not asked, whoever asks."""
    fleet, woken = build()
    boosting(fleet, extra=False)
    decision = short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    assert decision.admitted
    assert not fleet.surplus_giving_way(DOWN)


def test_a_boost_does_not_ask_another_boost_to_give_way():
    fleet, _ = build()
    boosting(fleet)
    decision = short_tank_asks(fleet, LATER, spare(300, curtailed=True), extra=True)
    assert decision.admitted
    assert not fleet.surplus_giving_way(DOWN)


def test_the_boosts_word_on_its_heat_is_kept_current():
    """A tank that started below its target and boosts past it becomes extra
    only when the heater says so, and stops being extra the same way."""
    fleet, _ = build()
    boosting(fleet, extra=False)
    fleet.note_surplus_heat(DOWN, extra=True, draw_w=DOWN_W)
    fleet.note_surplus_heat(DOWN, extra=False, draw_w=DOWN_W)
    assert short_tank_asks(fleet, LATER, spare(300, curtailed=True)).admitted
    assert not fleet.surplus_giving_way(DOWN)


def test_a_boost_admitted_and_not_yet_drawing_is_not_asked():
    """Held by the stagger: its relay is not on, so nothing leaves the supply."""
    fleet, _ = build()
    ask(fleet, DOWN, 0, spare(5000))
    assert ask(fleet, DOWN, SURPLUS_ARBITRATION_SECONDS, spare(5000)).admitted
    fleet.note_surplus_heat(DOWN, extra=True, draw_w=DOWN_W)
    assert short_tank_asks(fleet, LATER, spare(300, curtailed=True)).admitted
    assert not fleet.surplus_giving_way(DOWN)


def test_a_tank_that_fits_on_top_does_not_ask():
    """The number carries the asker beside the boost: both heat."""
    fleet, _ = build()
    boosting(fleet)
    assert short_tank_asks(fleet, LATER, spare(2100)).admitted
    assert not fleet.surplus_giving_way(DOWN)


def test_no_reading_asks_nobody_to_give_way():
    fleet, _ = build()
    boosting(fleet)
    assert short_tank_asks(fleet, LATER, spare(None)).admitted
    assert not fleet.surplus_giving_way(DOWN)


@pytest.mark.parametrize(
    ("spare_w", "gives_way"),
    [(NEED - DOWN_W, True), (NEED - DOWN_W - 1, False)],
)
def test_on_a_number_the_boost_gives_way_only_with_the_margin(spare_w, gives_way):
    """Not held back: the reading plus the boost's own draw must cover the
    asker by the swap margin."""
    fleet, _ = build()
    boosting(fleet)
    decision = short_tank_asks(fleet, LATER, spare(spare_w))
    assert fleet.surplus_giving_way(DOWN) is gives_way
    assert decision.reason == (
        SURPLUS_MAKING_ROOM if gives_way else "surplus: not enough to carry this heater"
    )


def test_a_draw_once_seen_is_kept_when_the_heater_has_none_to_say():
    """The heater's word comes with its draw as it knows it, None when it does
    not (a meter not read since the load). That keeps the draw already seen."""
    fleet, _ = build()
    boosting(fleet)
    fleet.note_surplus_heat(DOWN, extra=True, draw_w=None)
    assert fleet.surplus_snapshot()["claims"][DOWN]["draw_w"] == DOWN_W
    assert not short_tank_asks(fleet, LATER, spare(NEED - DOWN_W)).admitted
    assert fleet.surplus_giving_way(DOWN)


def test_a_boost_never_seen_drawing_is_not_counted_on_the_number():
    """Its draw is not known, so what leaving would free is not known."""
    fleet, _ = build()
    boosting(fleet, draw=0)
    fleet.note_surplus_heat(DOWN, extra=True, draw_w=None)
    decision = short_tank_asks(fleet, LATER, spare(2000))
    assert not fleet.surplus_giving_way(DOWN)
    assert not decision.admitted


def test_a_boost_never_seen_drawing_still_gives_way_on_a_held_back_array():
    fleet, _ = build()
    boosting(fleet, draw=0)
    fleet.note_surplus_heat(DOWN, extra=True, draw_w=None)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    assert fleet.surplus_giving_way(DOWN)


def test_of_two_boosts_the_one_admitted_last_gives_way():
    fleet, _ = build(third=True)
    boosting(fleet, DOWN, 0)
    boosting(fleet, THIRD, SURPLUS_SETTLE_SECONDS + 10)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    assert fleet.surplus_giving_way(THIRD)
    assert not fleet.surplus_giving_way(DOWN)


def test_nobody_is_asked_while_a_load_is_already_leaving():
    fleet, _ = build(third=True)
    boosting(fleet, DOWN, 0)
    boosting(fleet, THIRD, SURPLUS_SETTLE_SECONDS + 10)
    fleet.mark_surplus_releasing(THIRD)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    assert not fleet.surplus_giving_way(DOWN)
    # Nor the one already leaving: it is the latest admitted, so it would be
    # the one picked, and a mutant that let a swap through picked it.
    assert not fleet.surplus_giving_way(THIRD)
    assert fleet.surplus_snapshot()["room_for"] == {}


def test_the_settle_comes_before_a_swap():
    """A reading taken right after a start is not trusted to ask anyone."""
    fleet, _ = build()
    boosting(fleet)
    decision = short_tank_asks(fleet, 10, spare(300, curtailed=True))
    assert decision.reason.startswith("surplus: letting the reading settle")
    assert not fleet.surplus_giving_way(DOWN)


# --- the release -----------------------------------------------------------------


@pytest.mark.parametrize("reading", [spare(300, curtailed=True), spare(2000), spare(None)])
def test_a_boost_asked_to_give_way_goes_at_once_whatever_the_reading(reading):
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    assert fleet.surplus_release_due(DOWN, at(LATER + 3), reading) == (True, None)


def test_a_boost_on_its_way_off_is_not_released_twice():
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    release, _ = fleet.surplus_release_due(DOWN, at(LATER + 3), spare(300, curtailed=True))
    assert not release


def test_a_boost_asked_to_give_way_is_still_asked_after_the_heaters_next_pass():
    """The heater adopts its claim on every pass while its element is on; the
    request must survive that until the release (the first build cleared it
    there and never released)."""
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.adopt_surplus(DOWN, at(LATER + 3))
    fleet.note_surplus_heat(DOWN, extra=True, draw_w=DOWN_W)
    assert fleet.surplus_giving_way(DOWN)
    assert fleet.surplus_release_due(DOWN, at(LATER + 3), spare(0, curtailed=True)) == (
        True,
        None,
    )


def test_a_boost_that_comes_back_on_the_surplus_is_not_sent_off_again_for_the_old_request():
    """Its wait ran out with its relay still held on: adopted again, and the
    request it already answered is spent."""
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    fleet.adopt_surplus(DOWN, at(LATER + 400))
    assert not fleet.surplus_giving_way(DOWN)
    release, _ = fleet.surplus_release_due(DOWN, at(LATER + 401), spare(300, curtailed=True))
    assert not release


# --- the asker -----------------------------------------------------------------


def test_the_asker_waits_for_the_boost_to_be_off_however_much_is_spare():
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    decision = ask(fleet, UP, LATER + 10, spare(5000))
    assert decision.reason == SURPLUS_MAKING_ROOM


def test_once_the_boost_is_off_the_asker_starts_after_the_settle_as_a_swap():
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    fleet.release_surplus(DOWN, at(LATER + 5))
    decision = ask(fleet, UP, LATER + 10, spare(300, curtailed=True))
    assert decision.reason.startswith("surplus: letting the reading settle")
    decision = ask(fleet, UP, LATER + 5 + SURPLUS_SETTLE_SECONDS, spare(300, curtailed=True))
    assert decision.admitted
    assert fleet.surplus_made_room(UP)


def test_an_ordinary_start_is_not_a_swap():
    fleet, _ = build()
    boosting(fleet)
    assert short_tank_asks(fleet, LATER, spare(2100)).admitted
    assert not fleet.surplus_made_room(UP)


def test_a_boost_that_never_goes_stops_holding_the_asker_up():
    """Its relay held on, or its heater never acted: after the wait the asker
    is asked like any other, and its start is no swap."""
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    asked = LATER + SURPLUS_ARBITRATION_SECONDS
    # It goes on asking, as a waiting heater does.
    for seconds in range(int(asked) + 60, int(asked + SURPLUS_GIVE_WAY_WAIT_SECONDS), 60):
        assert ask(fleet, UP, seconds, spare(300, curtailed=True)).reason == SURPLUS_MAKING_ROOM
    still = ask(fleet, UP, asked + SURPLUS_GIVE_WAY_WAIT_SECONDS - 1, spare(300, curtailed=True))
    assert still.reason == SURPLUS_MAKING_ROOM
    decision = ask(fleet, UP, asked + SURPLUS_GIVE_WAY_WAIT_SECONDS, spare(300, curtailed=True))
    # The probe on top, as before the option; and not counted as a swap.
    assert decision.admitted
    assert not fleet.surplus_made_room(UP)


def test_one_swap_per_asker_in_the_interval():
    fleet, woken = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    fleet.release_surplus(DOWN, at(LATER + 5))
    start = LATER + 5 + SURPLUS_SETTLE_SECONDS
    assert ask(fleet, UP, start, spare(300, curtailed=True)).admitted
    fleet.note_switch_on(UP, at(start))
    # Upstairs fails and goes; downstairs is back on its boost.
    fleet.mark_surplus_releasing(UP)
    fleet.release_surplus(UP, at(start + 120))
    boosting(fleet, DOWN, start + 500)
    asked = LATER + SURPLUS_ARBITRATION_SECONDS
    early = short_tank_asks(
        fleet, asked + SURPLUS_GIVE_WAY_EVERY_SECONDS - 10, spare(300, curtailed=True)
    )
    assert early.admitted  # a probe on top: no second swap yet
    assert woken.calls == 1


def test_the_next_swap_is_allowed_after_the_interval():
    fleet, woken = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    fleet.release_surplus(DOWN, at(LATER + 5))
    start = LATER + 5 + SURPLUS_SETTLE_SECONDS
    assert ask(fleet, UP, start, spare(300, curtailed=True)).admitted
    fleet.note_switch_on(UP, at(start))
    fleet.mark_surplus_releasing(UP)
    fleet.release_surplus(UP, at(start + 120))
    boosting(fleet, DOWN, start + 500)
    asked = LATER + SURPLUS_ARBITRATION_SECONDS
    again = short_tank_asks(
        fleet, asked + SURPLUS_GIVE_WAY_EVERY_SECONDS, spare(300, curtailed=True)
    )
    assert again.reason == SURPLUS_MAKING_ROOM
    assert woken.calls == 2


def test_an_asker_that_stops_asking_takes_its_room_with_it():
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    fleet.release_surplus(DOWN, at(LATER + 5))
    gone = LATER + SURPLUS_ARBITRATION_SECONDS + SURPLUS_WANT_TTL_SECONDS + 1
    # Anyone's request prunes the stale ones; then upstairs asks afresh.
    ask(fleet, DOWN, gone, spare(5000), extra=True)
    decision = short_tank_asks(fleet, gone + 1, spare(5000))
    assert decision.admitted, decision.reason
    assert not fleet.surplus_made_room(UP)


def test_an_asker_that_goes_takes_its_room_with_it():
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.unregister(UP, at(LATER + 5))
    assert fleet.surplus_snapshot()["room_for"] == {}


def test_the_snapshot_shows_the_swap():
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    snapshot = fleet.surplus_snapshot()
    assert snapshot["claims"][DOWN]["giving_way"] is True
    assert snapshot["claims"][DOWN]["extra"] is True
    assert snapshot["room_for"] == {UP: DOWN}
    assert snapshot["gave_way_at"][UP] == at(LATER + SURPLUS_ARBITRATION_SECONDS)


def test_the_option_defaults_off_in_the_fleet_itself():
    """A member registered without saying is never asked: the heater passes
    its owner's option (on by default there, test_give_way.py)."""
    fleet = HeaterFleet()
    member = fleet.register(DOWN, "Downstairs", stagger_seconds=0)
    assert member.gives_way is False
    assert member.on_give_way is None


def test_the_clock_stepping_back_does_not_forbid_swaps_for_half_an_hour():
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    fleet.release_surplus(DOWN, at(LATER + 5))
    fleet._gave_way_at[UP] = at(LATER) + timedelta(hours=5)
    boosting(fleet, DOWN, LATER + 100)
    assert (
        short_tank_asks(fleet, LATER + 800, spare(300, curtailed=True)).reason
        == SURPLUS_MAKING_ROOM
    )


def test_a_room_mark_does_not_outlive_its_wait():
    """The boost went off, but the asker did not start (a cloud carried
    nobody). Its start forty minutes later, on a number that fits, is an
    ordinary start, not a swap and not a probe (review, 2026-12-19)."""
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    fleet.release_surplus(DOWN, at(LATER + 5))
    t = LATER + 10
    while t < LATER + 2400:
        ask(fleet, UP, t, spare(0))  # nothing to carry anyone
        t += 20
    assert short_tank_asks(fleet, t, spare(2100)).admitted
    assert not fleet.surplus_made_room(UP)


def test_a_boost_back_as_an_ordinary_claim_does_not_hold_the_asker():
    """The heater overrode the release and its boost is back on: no swap is
    under way, so the asker is decided like any other at once."""
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    fleet.adopt_surplus(DOWN, at(LATER + 20))
    assert not fleet.surplus_giving_way(DOWN)
    decision = ask(fleet, UP, LATER + 30, spare(4000))
    assert decision.reason != SURPLUS_MAKING_ROOM
    assert fleet.surplus_snapshot()["room_for"] == {}


def test_the_clock_stepping_back_does_not_stretch_the_wait_for_room():
    fleet, _ = build()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet._gave_way_at[UP] = at(LATER) + timedelta(hours=1)
    decision = ask(fleet, UP, LATER + 10, spare(5000))
    assert decision.reason != SURPLUS_MAKING_ROOM
    assert fleet.surplus_snapshot()["room_for"] == {}


def test_a_boost_whose_minimum_on_time_holds_it_is_not_asked_until_it_has_run():
    """Its OFF would be held back: not asked, so the asker is tried on top as
    with the option off. Once the minimum has passed it is asked as any."""
    fleet, _ = build()
    boosting(fleet)
    fleet.note_surplus_heat(DOWN, extra=True, draw_w=DOWN_W, stop_after=at(LATER + 300))
    assert short_tank_asks(fleet, LATER, spare(300, curtailed=True)).admitted
    assert not fleet.surplus_giving_way(DOWN)

    fleet, _ = build()
    boosting(fleet)
    # The minimum ends the moment the decision is made: asked.
    fleet.note_surplus_heat(
        DOWN, extra=True, draw_w=DOWN_W, stop_after=at(LATER + SURPLUS_ARBITRATION_SECONDS)
    )
    assert not short_tank_asks(fleet, LATER, spare(300, curtailed=True)).admitted
    assert fleet.surplus_giving_way(DOWN)


def test_only_a_tank_below_its_own_target_asks():
    """A disinfection cycle is never extra, whatever its temperature; above
    its normal target it is not the tank the option makes room for."""
    fleet, _ = build()
    boosting(fleet)
    ask(fleet, UP, LATER, spare(300, curtailed=True))
    fleet.request_surplus(
        UP, at(LATER + SURPLUS_ARBITRATION_SECONDS), reading=spare(300, curtailed=True),
        draw_w=UP_W, distance=5.0, extra=False, short=False,
    )
    assert not fleet.surplus_giving_way(DOWN)


# --- the room given back -------------------------------------------------------


class Told:
    def __init__(self):
        self.times = []

    def __call__(self, when):
        self.times.append(when)


def build_told():
    fleet = HeaterFleet()
    told = Told()
    fleet.register(UP, "Upstairs", stagger_seconds=0, gives_way=True)
    fleet.register(DOWN, "Downstairs", stagger_seconds=0, gives_way=True, on_room=told)
    return fleet, told


def swap_admitted(fleet):
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    fleet.release_surplus(DOWN, at(LATER + 5))
    start = LATER + 5 + SURPLUS_SETTLE_SECONDS
    assert ask(fleet, UP, start, spare(300, curtailed=True)).admitted
    return start


def test_the_heater_that_made_room_is_told_when_the_trial_ends():
    fleet, told = build_told()
    start = swap_admitted(fleet)
    assert told.times == [at(start + SURPLUS_GIVE_WAY_TRIAL_SECONDS)]
    assert fleet.surplus_snapshot()["claims"][UP]["room_from"] == DOWN


def test_a_start_that_ends_gives_the_room_back_at_once():
    fleet, told = build_told()
    start = swap_admitted(fleet)
    fleet.mark_surplus_releasing(UP)
    fleet.release_surplus(UP, at(start + 120))
    assert told.times[-1] == at(start + 120)


def test_an_ordinary_start_tells_nobody():
    fleet, told = build_told()
    boosting(fleet)
    assert short_tank_asks(fleet, LATER, spare(2100)).admitted
    fleet.release_surplus(UP, at(LATER + 100))
    assert told.times == []


def test_a_start_that_never_comes_gives_the_room_back_after_the_wait():
    fleet, told = build_told()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    fleet.release_surplus(DOWN, at(LATER + 5))
    t = LATER + 10
    while t < LATER + SURPLUS_GIVE_WAY_WAIT_SECONDS + 30:
        ask(fleet, UP, t, spare(0))
        t += 20
    assert told.times and told.times[0] >= at(LATER + SURPLUS_GIVE_WAY_WAIT_SECONDS)


def test_an_asker_that_stops_asking_or_goes_gives_the_room_back():
    fleet, told = build_told()
    fleet.register(THIRD, "Third", stagger_seconds=0)
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    # Anyone's request prunes the wants that stopped asking.
    ask(fleet, THIRD, LATER + SURPLUS_WANT_TTL_SECONDS + 60, spare(0), draw=1000)
    assert told.times == [at(LATER + SURPLUS_WANT_TTL_SECONDS + 60)]

    fleet, told = build_told()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.unregister(UP, at(LATER + 30))
    assert told.times == [at(LATER + 30)]

    fleet, told = build_told()
    start = swap_admitted(fleet)
    fleet.unregister(UP, at(start + 30))
    assert told.times[-1] == at(start + 30)


def test_a_heater_that_has_waited_gets_its_room_back_without_the_asker():
    """The heater that made the room looks when its own timer ends the wait:
    an asker turned off or shed never asks again to be looked at."""
    fleet, told = build_told()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.mark_surplus_releasing(DOWN)
    fleet.release_surplus(DOWN, at(LATER + 5))
    fleet.release_surplus(UP, at(LATER + 6))  # turned off before it started

    # The timer is the measure: a clock stepped back since does not matter.
    stepped = at(LATER - 60)
    fleet.expire_surplus_room(DOWN, stepped)
    assert told.times == [stepped]
    assert fleet.surplus_snapshot()["room_for"] == {}


def test_a_heater_that_made_no_room_ends_nobodys_wait():
    fleet, told = build_told()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.expire_surplus_room(UP, at(LATER + 700))
    assert fleet.surplus_snapshot()["room_for"] == {UP: DOWN}
    assert told.times == []


def test_a_boost_still_on_when_its_wait_ends_is_not_told():
    fleet, told = build_told()
    boosting(fleet)
    short_tank_asks(fleet, LATER, spare(300, curtailed=True))
    fleet.expire_surplus_room(DOWN, at(LATER + 700))
    assert told.times == []
    assert fleet.surplus_snapshot()["room_for"] == {}


def test_looking_at_the_wait_does_not_cut_a_trial_short():
    fleet, told = build_told()
    start = swap_admitted(fleet)
    fleet.expire_surplus_room(DOWN, at(LATER + 700))
    assert told.times == [at(start + SURPLUS_GIVE_WAY_TRIAL_SECONDS)]
