"""Fleet-wide switch-on staggering for Generic Water Heater instances.

Why this module exists
----------------------
Every heater instance drives a resistive element of a few kW. When several
instances share one trigger -- for example the same "PV power excess" Smart Eco
template -- Home Assistant fires all of their listeners in a single event-loop
pass, so each instance commands its switch ON within milliseconds of its
siblings. On 2026-08-18 that added ~3.25 kW to an 8000 VA inverter in one step
(two switches commanded 447 ms apart) and contributed to an overload trip.

Spacing those commands apart is what this module does. Since 4.7.0 it also
fits surplus heat to the surplus: see "Surplus fit" below, and read the next
section first, because the two are not the same thing.

What used to live here, and why it is gone
------------------------------------------
Until 2.0.0 this module also ran nameplate-watt admission control: a committed
watts pool, reconciliation of those commitments against observed switch state,
a departed-commitment grace period so an entry reload could not hand a sibling
watts that were still energised, and priority arbitration that ranked
contending heaters by temperature deficit.

That was a second answer to a question the Power Load Balancer integration now
owns outright -- including the zero-latency part that justified nameplate
accounting in the first place, since it carries its own per-appliance nameplate
and can veto a turn-on before any power sensor could react. Two systems
balancing one inverter from two independently-maintained sets of nameplates is
worse than one: they disagree silently, and the one that cannot see the rest of
the house is the one that should give way.

So the watts left and the spacing stayed. The spacing is not redundant with a
balancer: it addresses the instant at which two elements step on together,
which is a sequencing problem rather than a budget one, and it needs no
nameplate to do its job.

Surplus fit (4.7.0), and why it is not the budget coming back
------------------------------------------------------------
Heat that runs only because a PV surplus was announced has to fit that surplus,
or it ends it. A surplus detector that judges from the battery sees the heaters'
own draw: on 2026-11-23 two heaters (1.85 kW and 1.19 kW) started 60 s apart on
a surplus that could carry one of them, the pack discharged 300 to 600 W, and
the detector withdrew the surplus from both after 21 minutes. On 2026-11-21 the
same thing took 5 minutes, then 30 minutes of lockout with the array throttled,
then 3 minutes. The stagger does not help: it spaces the starts and still
admits both.

So when a heater is given a surplus POWER reading (optional; without one nothing
here runs), heat that depends on the surplus is admitted one heater at a time,
only if its draw fits what is spare, the tank closest to its goal first; and
when the reading goes short, the heater admitted last gives its heat up first
and the others keep theirs.

What it costs: a heater released within ten minutes of starting waits the full
short-run lockout, twice as long each time it fails again on the same surplus;
a kettle beside two running heaters sends the last one off for fifteen minutes.

What this is not: it never weighs the supply. It holds no budget and no sum of
nameplates, it cannot refuse heat a person, the utility, a template or the
normal thermostat asked for, and it does not shed for an inverter's sake - the
load balancer still does all of that through shed/release, and outranks this.
It decides one question the balancer has no opinion on: which tank gets energy
that is otherwise thrown away. The draw it compares is each heater's own, read
from its own meter while it runs, so there is no second list of nameplates to
drift from the balancer's.

The reading is a lower bound while its source says the array is held back
(`curtailed`): more is available than is being used, by an amount nobody can
measure. There the fit is a probe - admit one, let the reading settle, look
again - and a probe that fails costs one short run and a wait.

A boost gives way (4.9.0, optional per heater, on by default)
-------------------------------------------------------------
Closest-to-its-goal-first orders STARTS. A tank already boosting past its
normal target was never asked to stop for a sibling still short of its own,
and on a held-back array the sibling could only be tried on top of it: on
2026-12-16 one tank boosted 43 -> 49.5 C while the other, at 28 C, failed two
probes. So a heater still short of its normal target that does not fit the
number may ask the boosting heater to step aside (`_give_way_for`): the boost
is released at once and the short tank starts in its place, as a probe. Asked
only of a heater whose owner left "Give way to a colder tank" on, only for heat
that is the boost's alone (`extra`), only when the reading is held back or the
reading plus the boost's own draw covers the asker with SURPLUS_GIVE_WAY_MARGIN
to spare, and at most once per SURPLUS_GIVE_WAY_EVERY_SECONDS per asker. The
asker's start counts as a probe, so one that fails waits twice as long each
time (the heater's own doubling); the heater that gave way waits until the
asker's start has been judged (SURPLUS_GIVE_WAY_TRIAL_SECONDS), has ended, or
has not come (on_room), and is not charged a failure. A heater whose minimum on-time would hold its OFF
back is not asked.

Replayed before it was built (2026-12-18, the real integration against four
recorded days and fifteen scripted ones): with about 2 kW spare the short tank
reached its target where it had stayed cold; with 1.4 to 1.7 kW, which cannot
carry it alone, three swaps in four hours, each costing the boosting tank an
off and an on, bounded by the doubling. A held-back reading cannot tell 1.7 kW
from 4 kW, so it sometimes swaps where both would have fitted. When the boost
comes back after its wait it is tried on top of the sibling like any start,
and a try that fails is its own (counted, and waited out).

This module deliberately imports nothing from Home Assistant. It is pure
decision logic driven by an injected ``now``, so it can be reasoned about and
unit tested without a running Home Assistant. All the Home Assistant plumbing
(timers, ``hass.data`` storage, service calls) lives in ``water_heater.py``.

Invariants worth knowing
------------------------
* A heater is only ever *delayed*, never refused outright. Every refusal
  carries a ``retry_after`` and the caller re-queues through the existing
  cooldown-timer path, so no request is dropped.
* A single-heater install is never gated: with no sibling there is nothing to
  space against.
* The window opens when an element STARTS DRAWING, however that happened --
  admitted here, flipped by a person, or found already on after a restart. An
  ON this integration did not command energises the same inverter.
* Re-asking while an element is already believed on never pushes the window
  forward, or a heater whose switch stops reporting would starve its sibling by
  re-asking on every control pass.
* The window survives the unregister/register pair an options save triggers.
  That reload is exactly when two elements could otherwise come on together.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging

_LOGGER = logging.getLogger(__name__)

# Reserved key inside hass.data[DOMAIN]. Config entry ids are 26-character
# ULIDs, so this cannot collide with one.
FLEET_KEY = "_fleet"

DEFAULT_STAGGER_SECONDS = 60.0

# An unregistered entry's stagger anchor is remembered this long, so the reload
# an options save triggers cannot clear the window. Comfortably longer than the
# largest stagger the options form allows (3600 s), because an anchor older than
# the window in force is harmless -- the elapsed check admits anyway.
DEPARTED_ANCHOR_SECONDS = 7200.0

# --- Surplus fit -----------------------------------------------------------
#
# Heaters sharing one surplus entity all ask in the same event-loop pass. The
# first to ask waits this long so the others' requests are on the table before
# anyone is admitted; without it "closest to its goal first" would mean
# "whichever listener Home Assistant happened to call first".
SURPLUS_ARBITRATION_SECONDS = 2.0
# A heater that yields to a better-placed sibling asks again after this.
SURPLUS_YIELD_SECONDS = 5.0
# A heater that does not fit asks again after this. Short on purpose: a sibling
# further from its goal yields to this one for as long as this one would fit, and
# this one only finds out that it now fits when it asks.
SURPLUS_RETRY_SECONDS = 20.0
# After a heater starts or stops on the surplus, the reading is not trusted for
# this long: the meter behind it polls every 5 to 10 s and the array takes a few
# seconds to follow a load step. Nothing else is admitted or released meanwhile.
SURPLUS_SETTLE_SECONDS = 60.0
# A request not repeated for this long is forgotten (its heater stopped asking).
# Longer than the longest retry above, or a waiting heater would lose its place
# between two of its own retries.
SURPLUS_WANT_TTL_SECONDS = 180.0
# A heater fits when the spare power covers its draw and this much over.
SURPLUS_FIT_MARGIN = 0.10
# The draw assumed for a heater that has not been seen running yet.
SURPLUS_UNKNOWN_DRAW_W = 2000.0
# The reading is "short" below minus this, and a heater is released once it has
# been short this long. Both sit inside what a battery-judged detector tolerates
# before it withdraws the surplus from everyone (500 W for 3 minutes on the
# install this was written for): one release at 60 s and a second at 120 s both
# land before that.
SURPLUS_SHORT_TOLERANCE_W = 150.0
SURPLUS_SHORT_HOLD_SECONDS = 60.0
# With one heater left on the surplus there is nobody to save by going early, so
# it rides out a kettle or a pump: it goes only once the reading has been short
# this long. Still inside the three minutes, so it is this heater's own wait
# that follows and not the detector's verdict on the whole surplus.
SURPLUS_SHORT_HOLD_LAST_SECONDS = 150.0
# A boost gives way (module docstring). On a reading that is a number, not held
# back, the boost steps aside only when the reading plus its own draw covers the
# asker by this much: wider than the fit's margin, because a swap that does not
# work costs the boosting tank an off/on as well as the asker's failed start.
SURPLUS_GIVE_WAY_MARGIN = 0.25
# One swap per asker in this long, however its start went. Its own failed-start
# doubling makes the waits after a failure longer than this; this bounds the
# swaps that never got as far as a start (the surplus left meanwhile).
SURPLUS_GIVE_WAY_EVERY_SECONDS = 1800.0
# How long an asker waits for the heater making room to be off before it stops
# waiting and is asked like any other (a relay held on by a long minimum
# on-time, an entity that never acted on the request).
SURPLUS_GIVE_WAY_WAIT_SECONDS = 600.0
# How long after the asker's start the heater that made room for it waits
# before asking again: the asker's own short-run window (the heater's
# SURPLUS_BOOST_SHORT_RUN, 10 min) and two minutes, so the boost does not come
# back as a probe on top inside the asker's trial and get released as the last
# admitted (review, 2026-12-19). When the asker's start ends first, or it never
# starts, the wait ends at once (on_room): a held boost on a surplus nobody
# uses cost 29 minutes in four hours in the replay (second review).
SURPLUS_GIVE_WAY_TRIAL_SECONDS = 720.0
# The reason texts published while a heater waits (_surplus_defer). Fixed texts:
# they are an attribute.
SURPLUS_MAKING_ROOM = "surplus: a boost is making room"


@dataclass(frozen=True)
class FleetDecision:
    """Outcome of an admission request."""

    admitted: bool
    retry_after: float = 0.0
    reason: str = ""

    def __bool__(self) -> bool:
        """Allow ``if decision:`` to read as "was it admitted"."""
        return self.admitted


ADMIT = FleetDecision(admitted=True)


@dataclass(frozen=True)
class SurplusReading:
    """The surplus power as one heater read it.

    ``spare_w`` is what a new load could take without the battery discharging,
    negative for a shortfall, None when there is no usable reading. ``curtailed``
    says the array is held back, so ``spare_w`` is a lower bound.
    """

    spare_w: float | None = None
    curtailed: bool = False


NO_READING = SurplusReading()


@dataclass
class SurplusWant:
    """One heater asking for surplus heat and not yet admitted."""

    name: str
    # How far the tank is from the goal it is ranked by, and whether that goal
    # is only the boost's (the tank already has its normal target). See
    # request_surplus for the order these give.
    distance: float
    extra: bool
    draw_w: float
    first_asked: datetime
    last_asked: datetime
    # Below its own normal target: only such a tank may ask a boost to give
    # way. Not `not extra`: a disinfection cycle is never extra, whatever the
    # tank's temperature.
    short: bool = True

    @property
    def rank(self) -> tuple[bool, float]:
        """Sorts first what should start first."""
        return (self.extra, self.distance)


@dataclass
class SurplusClaim:
    """One heater heating on the surplus.

    ``since`` is when it was admitted, moved to when its element is first seen
    drawing (a stagger hold can sit between the two). ``drawing`` is False until
    then: a claim that never started changed no load when it goes.
    """

    since: datetime
    drawing: bool = False
    # Told to go, relay not yet off (its minimum on-time holds it). It is not
    # picked again, and nobody else is picked while its load is still there.
    releasing: bool = False
    # The heater's word on its heat, kept current on every evaluation
    # (note_surplus_heat): whether it is only the boost's (the tank has its
    # normal target), and the draw its meter has shown (None: never seen).
    extra: bool = False
    draw_w: float | None = None
    # Asked to step aside for a tank short of its normal target.
    giving_way: bool = False
    # Admitted in the place of a heater that gave way: a probe. `room_from`
    # names that heater, told when this start ends (_tell_room).
    made_room: bool = False
    room_from: str | None = None
    # Until when its relay may not be switched off (its minimum on-time): a
    # heater whose OFF would be held back is not asked to give way, since it
    # would stay on and hold every release in the fleet behind it.
    stop_after: datetime | None = None


def surplus_fits(reading: SurplusReading, draw_w: float | None) -> bool:
    """Whether a heater drawing ``draw_w`` may start on this reading.

    No reading is not a refusal: the surplus was announced by the entity the
    heater has always trusted, and a power sensor that has dropped out must not
    turn a working install into one that never heats. Held back means more is
    there than the number says, so one heater is let in to find out.
    """
    if reading.spare_w is None or reading.curtailed:
        return True
    draw = draw_w if draw_w is not None and draw_w > 0 else SURPLUS_UNKNOWN_DRAW_W
    return reading.spare_w >= draw * (1 + SURPLUS_FIT_MARGIN)


def surplus_trial(reading: SurplusReading, draw_w: float | None) -> bool:
    """Whether a start on this reading is a probe of a held-back array.

    That is a start the number alone would refuse, let in only because the
    source says the array could make more. When it fails, nothing has been
    learned but that this heater did not fit, and the same full pack will say
    "held back" again the moment the load is gone (2026-12-15: three tries in
    80 minutes, each ended by the detector after about two). The heater counts
    such a failure toward its doubling wait (water_heater_surplus.py).
    """
    # No reading at all fits by itself (surplus_fits): that start is taken on
    # trust, not as a probe.
    return reading.curtailed and not surplus_fits(
        SurplusReading(reading.spare_w), draw_w
    )


@dataclass
class FleetMember:
    """One water heater instance as the fleet sees it."""

    entry_id: str
    name: str
    stagger_seconds: float = DEFAULT_STAGGER_SECONDS

    # Runtime state: when this member's element last started drawing. This is
    # the only thing the stagger measures from.
    last_admitted: datetime | None = None
    # Whether the element is believed to be drawing right now. Its job is to
    # make re-asking idempotent: without it, a heater whose switch stops
    # reporting re-asks on every control pass and walks its own anchor forward,
    # starving the sibling indefinitely.
    believed_on: bool = False

    # A boost gives way (4.9.0). Whether this heater's boost steps aside for a
    # sibling still short of its normal target (its owner's option), and what
    # to call when it is asked to: the heater looks at its fit at once rather
    # than at its power sensor's next report, which a stepped reading sitting
    # at one value never sends.
    gives_way: bool = False
    on_give_way: Callable[[], None] | None = None
    # Told when the room it made is used or given back: the time from which it
    # may ask again (SURPLUS_GIVE_WAY_TRIAL_SECONDS after the asker's start, or
    # now when the asker's start ended or never came).
    on_room: Callable[[datetime], None] | None = None


@dataclass
class DepartedAnchor:
    """One unregistered entry's stagger state, held across a reload.

    ``believed_on`` travels with the anchor so that a reload does not look like
    a fresh switch-on and re-date the window: the element never stopped, and
    the anchor records when it STARTED. Carrying it is safe because the entity
    corrects it on the way back up -- it reports the switch's real state, which
    clears the belief if the element did stop meanwhile, and leaves it alone if
    the switch cannot be read at all (in which case it probably is still on).
    """

    last_admitted: datetime
    believed_on: bool
    expires_at: datetime


class HeaterFleet:
    """Spaces switch-on commands across every water heater instance.

    One instance of this is shared by all config entries and survives the
    unload of any individual entry.
    """

    def __init__(self) -> None:
        """Initialize an empty fleet."""
        self._members: dict[str, FleetMember] = {}
        self._departed: dict[str, DepartedAnchor] = {}
        # Surplus fit. Kept apart from the members on purpose: none of it is
        # carried across a reload (a heater found heating on the surplus
        # claims again on sight), and none of it touches the stagger.
        self._surplus_wants: dict[str, SurplusWant] = {}
        self._surplus_claims: dict[str, SurplusClaim] = {}
        self._surplus_changed_at: datetime | None = None
        self._surplus_short_since: datetime | None = None
        # A boost gives way: per asker, the heater making room for it and when
        # it last asked.
        self._room_for: dict[str, str] = {}
        self._gave_way_at: dict[str, datetime] = {}

    # ------------------------------------------------------------------
    # Membership
    # ------------------------------------------------------------------

    def register(
        self,
        entry_id: str,
        name: str,
        *,
        stagger_seconds: float | None = DEFAULT_STAGGER_SECONDS,
        gives_way: bool = False,
        on_give_way: Callable[[], None] | None = None,
        on_room: Callable[[datetime], None] | None = None,
    ) -> FleetMember:
        """Add or update a member, recovering the anchor a reload left behind.

        A reload is unregister THEN register, so preserving state on the member
        object alone would be dead code for the path that matters: the entity is
        removed first and the member goes with it.
        """
        member = self._members.get(entry_id)
        if member is None:
            member = FleetMember(entry_id=entry_id, name=name)
            self._members[entry_id] = member
            stashed = self._departed.pop(entry_id, None)
            if stashed is not None:
                member.last_admitted = stashed.last_admitted
                member.believed_on = stashed.believed_on
                _LOGGER.debug(
                    "fleet: %s re-registered; stagger window carried over from "
                    "before the reload",
                    name,
                )

        member.name = name
        member.stagger_seconds = _non_negative(stagger_seconds, DEFAULT_STAGGER_SECONDS)
        member.gives_way = bool(gives_way)
        member.on_give_way = on_give_way
        member.on_room = on_room

        return member

    def unregister(self, entry_id: str, now: datetime | None = None) -> None:
        """Remove a member, holding on to its stagger anchor for a reload."""
        member = self._members.pop(entry_id, None)
        # A heater that goes takes its place in the surplus with it. Nothing is
        # stamped: whether its element is still drawing is not known here, and
        # it claims again on sight when it comes back.
        self._surplus_wants.pop(entry_id, None)
        claim = self._surplus_claims.pop(entry_id, None)
        if claim is not None and claim.room_from is not None and now is not None:
            self._tell_room(claim.room_from, now)
        yielder = self._room_for.pop(entry_id, None)
        if yielder is not None and now is not None:
            self._tell_room(yielder, now)
        if member is None or member.last_admitted is None or now is None:
            return

        self._departed[entry_id] = DepartedAnchor(
            last_admitted=member.last_admitted,
            believed_on=member.believed_on,
            expires_at=now + timedelta(seconds=DEPARTED_ANCHOR_SECONDS),
        )
        # Opportunistic hygiene: an entry deleted for good would otherwise leave
        # its anchor behind for the life of the process.
        for stale in [
            key for key, anchor in self._departed.items() if anchor.expires_at <= now
        ]:
            del self._departed[stale]

    def get(self, entry_id: str) -> FleetMember | None:
        """Return a member, or None when it is not registered."""
        return self._members.get(entry_id)

    @property
    def is_empty(self) -> bool:
        """Return True when no member is registered."""
        return not self._members

    def holds_state(self, now: datetime) -> bool:
        """Return True while the fleet still has something worth keeping.

        That is a registered member, or a departed stagger anchor that has not
        expired. The caller that owns the fleet's storage must not drop it
        while this is true: when every entry unloads and comes back together,
        the anchors are all that stops the first heater to ask from stepping
        on beside a sibling whose element started seconds ago.
        """
        return bool(self._members) or any(
            anchor.expires_at > now for anchor in self._departed.values()
        )

    @property
    def stagger_seconds(self) -> float:
        """Return the longest stagger any member asks for.

        Each entry carries its own copy of the setting, so the fleet resolves
        it to the most conservative value any member asks for. That is
        deterministic regardless of the order entries happen to load in.
        """
        return max(
            (member.stagger_seconds for member in self._members.values()),
            default=DEFAULT_STAGGER_SECONDS,
        )

    # ------------------------------------------------------------------
    # Admission
    # ------------------------------------------------------------------

    def request_turn_on(self, entry_id: str, now: datetime) -> FleetDecision:
        """Decide whether ``entry_id`` may command its switch ON right now.

        A refusal always carries a ``retry_after`` for the caller to re-queue
        on. Callers must not ask on behalf of a heater that is already drawing:
        there is nothing to admit, and asking would report a spurious hold.
        """
        member = self._members.get(entry_id)
        if member is None:
            # Not registered (platform still setting up). Never block heating on
            # bookkeeping we do not have.
            return ADMIT

        if member.believed_on:
            # Already drawing; re-affirming is free and must NOT re-anchor.
            return ADMIT

        siblings = [m for m in self._members.values() if m.entry_id != entry_id]
        # A sibling mid-reload (an options save) is briefly unregistered, but
        # its element may have started seconds ago. Its stashed anchor still
        # counts, or a heater asking during that second steps straight on.
        departed = [
            anchor
            for key, anchor in self._departed.items()
            if key != entry_id and anchor.expires_at > now
        ]
        if not siblings and not departed:
            # Single-heater install: nothing to space against.
            self._admit(member, now)
            return ADMIT

        stagger = self.stagger_seconds
        last_sibling_on = max(
            [m.last_admitted for m in siblings if m.last_admitted is not None]
            + [anchor.last_admitted for anchor in departed],
            default=None,
        )
        if stagger > 0 and last_sibling_on is not None:
            elapsed = (now - last_sibling_on).total_seconds()
            if elapsed < 0:
                # The clock stepped back past the sibling's start (an NTP
                # correction, a restored VM). Measured as is, the wait would
                # be the whole step on top of the stagger. Count the window
                # from now instead: one stagger, not an hour.
                for sibling in siblings:
                    if sibling.last_admitted is not None and sibling.last_admitted > now:
                        sibling.last_admitted = now
                for anchor in departed:
                    if anchor.last_admitted > now:
                        anchor.last_admitted = now
                elapsed = 0.0
            if elapsed < stagger:
                retry_after = stagger - elapsed
                reason = (
                    f"stagger: a sibling switched on {elapsed:.1f}s ago "
                    f"(minimum spacing {stagger:.0f}s)"
                )
                _LOGGER.debug("fleet: %s deferred -- %s", member.name, reason)
                return FleetDecision(
                    admitted=False, retry_after=retry_after, reason=reason
                )

        self._admit(member, now)
        return ADMIT

    def _admit(self, member: FleetMember, now: datetime) -> None:
        """Clear a member to switch on, and start its stagger window."""
        member.last_admitted = now
        member.believed_on = True
        self._surplus_started(member.entry_id, now)

    # ------------------------------------------------------------------
    # Surplus fit
    # ------------------------------------------------------------------

    def request_surplus(
        self,
        entry_id: str,
        now: datetime,
        *,
        reading: SurplusReading,
        draw_w: float | None,
        distance: float,
        extra: bool = False,
        short: bool | None = None,
    ) -> FleetDecision:
        """Decide whether ``entry_id`` may start heat that depends on the surplus.

        Asked before ``request_turn_on``, and only for heat that would stop if
        the surplus left. Like the stagger it only ever delays: every refusal
        carries a ``retry_after``.

        THE ORDER (owner, 2026-11-23): the tank closest to its goal first.
        ``distance`` is how far below it the tank is. A surplus is usually too
        small for everyone, and one tank at its target is hot water where two
        tanks halfway there are none; the first cut of this ranked the coldest
        tank first and was changed before it shipped. ``extra`` marks heat
        above the tank's normal target (the boost's): every tank still short of
        its normal target goes before any of that, however close to its boost
        target the other one is.
        """
        member = self._members.get(entry_id)
        if member is None or entry_id in self._surplus_claims:
            # Unregistered: never block heating on bookkeeping we do not have.
            # Already admitted: asking again is free, as with the stagger.
            return ADMIT

        draw = draw_w if draw_w is not None and draw_w > 0 else SURPLUS_UNKNOWN_DRAW_W
        self._prune_surplus_wants(now)
        want = self._surplus_wants.get(entry_id)
        if want is None:
            want = SurplusWant(member.name, distance, extra, draw, now, now)
            self._surplus_wants[entry_id] = want
        want.name, want.distance, want.extra, want.draw_w, want.last_asked = (
            member.name,
            distance,
            extra,
            draw,
            now,
        )
        want.short = (not extra) if short is None else bool(short)

        if self._waiting_for_room(entry_id, now):
            # The heater making room for this one is still on: starting now
            # would be the probe on top of it that the swap exists to avoid.
            return self._surplus_defer(
                member, SURPLUS_YIELD_SECONDS, SURPLUS_MAKING_ROOM
            )

        if self._surplus_changed_at is not None:
            elapsed = (now - self._surplus_changed_at).total_seconds()
            if 0 <= elapsed < SURPLUS_SETTLE_SECONDS:
                return self._surplus_defer(
                    member,
                    SURPLUS_SETTLE_SECONDS - elapsed,
                    "surplus: letting the reading settle after a heater changed",
                    f"{elapsed:.0f}s ago",
                )

        if len(self._members) > 1:
            opened = min(w.first_asked for w in self._surplus_wants.values())
            waited = (now - opened).total_seconds()
            if 0 <= waited < SURPLUS_ARBITRATION_SECONDS:
                return self._surplus_defer(
                    member,
                    SURPLUS_ARBITRATION_SECONDS - waited,
                    "surplus: collecting requests",
                )

        # A sibling closer to its goal goes first, but only one that would
        # itself be admitted: the surplus is not left idle for a heater that
        # does not fit it. Equal ranks fall back to the entry id so the choice
        # is stable; the comparison is strict, so they cannot deadlock.
        rivals = [
            (key, other)
            for key, other in self._surplus_wants.items()
            if key != entry_id
            and (other.rank, key) < (want.rank, entry_id)
            and surplus_fits(reading, other.draw_w)
        ]
        if rivals:
            _, first = min(rivals, key=lambda item: (item[1].rank, item[0]))
            return self._surplus_defer(
                member,
                SURPLUS_YIELD_SECONDS,
                "surplus: a heater closer to its goal goes first",
                f"{first.name}, {first.distance:.1f} C to go against "
                f"{want.distance:.1f} C",
            )

        # A boost gives way. Asked before the probe below: on a held-back array
        # the short tank is tried in the boosting one's place, not on top of it.
        if want.short and not surplus_fits(
            SurplusReading(reading.spare_w), draw
        ):
            making_room = self._give_way_for(entry_id, want, reading, now)
            if making_room is not None:
                return self._surplus_defer(
                    member,
                    SURPLUS_YIELD_SECONDS,
                    SURPLUS_MAKING_ROOM,
                    f"{self._members[making_room].name} steps aside",
                )

        if not surplus_fits(reading, draw):
            return self._surplus_defer(
                member,
                SURPLUS_RETRY_SECONDS,
                "surplus: not enough to carry this heater",
                f"{reading.spare_w:.0f} W spare, it draws about {draw:.0f} W",
            )

        del self._surplus_wants[entry_id]
        room_from = self._room_for.pop(entry_id, None)
        self._surplus_claims[entry_id] = SurplusClaim(
            since=now,
            extra=want.extra,
            draw_w=draw_w if draw_w is not None and draw_w > 0 else None,
            made_room=room_from is not None,
            room_from=room_from,
        )
        if room_from is not None:
            self._tell_room(
                room_from, now + timedelta(seconds=SURPLUS_GIVE_WAY_TRIAL_SECONDS)
            )
        # Stamped at once, and again when the element is seen drawing: no
        # sibling is admitted on a reading taken before this one's load shows.
        self._surplus_changed_at = now
        return ADMIT

    # ------------------------------------------------------------------
    # A boost gives way (4.9.0)
    # ------------------------------------------------------------------

    def _give_way_for(
        self, entry_id: str, want: SurplusWant, reading: SurplusReading, now: datetime
    ) -> str | None:
        """Ask a boosting heater to step aside for ``entry_id``; return its id.

        ``want`` is short of its normal target and does not fit the number.
        The one asked is a heater whose owner lets its boost give way, drawing
        heat that is only the boost's, and not already on its way off. On a
        reading held back it is asked on that alone (a probe either way, and
        this one does not sit on top of the boost); on a number, only when
        the number plus its own draw covers the asker with the swap margin.
        Of several, the one admitted last, as for a release.
        """
        last = self._gave_way_at.get(entry_id)
        if last is not None and 0 <= (now - last).total_seconds() < (
            SURPLUS_GIVE_WAY_EVERY_SECONDS
        ):
            return None
        if any(c.releasing or c.giving_way for c in self._surplus_claims.values()):
            # A load is already leaving; the reading has not shown it yet.
            return None
        need = want.draw_w * (1 + SURPLUS_GIVE_WAY_MARGIN)
        candidates = []
        for key, claim in self._surplus_claims.items():
            member = self._members.get(key)
            # `key == entry_id` is not pinned by a test: a heater asks only
            # with its element off, so its own claim is never drawing. It
            # stays as the statement of intent (mutation run, 2026-12-19).
            if (
                key == entry_id
                or member is None
                or not member.gives_way
                or not claim.drawing
                or not claim.extra
                or (claim.stop_after is not None and now < claim.stop_after)
            ):
                continue
            if reading.curtailed or (
                claim.draw_w is not None
                and reading.spare_w is not None
                and reading.spare_w + claim.draw_w >= need
            ):
                candidates.append((key, claim))
        if not candidates:
            return None
        key, claim = max(candidates, key=lambda item: (item[1].since, item[0]))
        claim.giving_way = True
        self._room_for[entry_id] = key
        self._gave_way_at[entry_id] = now
        yielder = self._members[key]
        _LOGGER.debug(
            "fleet: %s gives way to %s (%s W spare%s, it draws about %s W)",
            yielder.name,
            want.name,
            reading.spare_w,
            ", held back" if reading.curtailed else "",
            claim.draw_w,
        )
        if yielder.on_give_way is not None:
            yielder.on_give_way()
        return key

    def _waiting_for_room(self, entry_id: str, now: datetime) -> bool:
        """Whether a heater is still making room for ``entry_id``."""
        key = self._room_for.get(entry_id)
        if key is None:
            return False
        asked = self._gave_way_at.get(entry_id)
        elapsed = (now - asked).total_seconds() if asked is not None else None
        # Past the wait, or a clock that stepped back (an hour back held the
        # asker for 50 minutes in a review's repro).
        expired = elapsed is None or not 0 <= elapsed < SURPLUS_GIVE_WAY_WAIT_SECONDS
        claim = self._surplus_claims.get(key)
        if claim is None:
            # Off (its claim went with its relay): this one is asked like any
            # other from here, and a start inside the wait is the one room was
            # made for. After the wait the mark goes: a start an hour later,
            # on a number that fits, is not a swap and is not a probe, and the
            # heater that made the room may ask again.
            if expired:
                del self._room_for[entry_id]
                self._tell_room(key, now)
            return False
        if expired or not claim.giving_way:
            # Still on after the wait, or back on as an ordinary claim (the
            # heater overrode the release): the swap never happened, so the
            # mark goes and this one is asked like any other.
            del self._room_for[entry_id]
            return False
        return True

    def expire_surplus_room(self, yielder_id: str, now: datetime) -> None:
        """``yielder_id`` has sat out the wait for the heater it made room for.

        Called by that heater's own timer. A mark is otherwise looked at only
        when its asker asks again, and one turned off, shed or given a lower
        target never does: the heater that stepped aside sat out its whole
        lockout for nobody. The timer is the measure here, not the clock: a
        clock stepped back would read as a wait not yet over, with nothing to
        look again. Not done in release_surplus, which an attribute-only
        switch update reading off also reaches while the asker waits.
        """
        askers = [asker for asker, key in self._room_for.items() if key == yielder_id]
        for asker in askers:
            del self._room_for[asker]
        if askers and yielder_id not in self._surplus_claims:
            self._tell_room(yielder_id, now)

    def note_surplus_heat(
        self,
        entry_id: str,
        *,
        extra: bool,
        draw_w: float | None,
        stop_after: datetime | None = None,
    ) -> None:
        """Keep a counted heater's word on its heat current (_give_way_for)."""
        claim = self._surplus_claims.get(entry_id)
        if claim is None:
            return
        claim.extra = bool(extra)
        claim.stop_after = stop_after
        if draw_w is not None and draw_w > 0:
            claim.draw_w = float(draw_w)

    def surplus_giving_way(self, entry_id: str) -> bool:
        """Whether this heater has been asked to step aside for a sibling."""
        claim = self._surplus_claims.get(entry_id)
        return claim is not None and claim.giving_way

    def surplus_made_room(self, entry_id: str) -> bool:
        """Whether this heater was admitted in the place of one that gave way."""
        claim = self._surplus_claims.get(entry_id)
        return claim is not None and claim.made_room

    def adopt_surplus(self, entry_id: str, now: datetime) -> None:
        """Record a heater found heating on the surplus without having asked.

        After a restart or a reload, or a heater whose heat came to depend on
        the surplus while it ran (the utility left and the surplus stayed).
        Without this a release would find nobody to pick.
        """
        member = self._members.get(entry_id)
        if member is None:
            return
        claim = self._surplus_claims.get(entry_id)
        if claim is not None:
            # Still on and depending on the surplus again (its wait ran out
            # with the relay held on): it is counted like any other, and a
            # request to give way that this release answered is spent. Only
            # then: a heater asked to give way and not yet released is adopted
            # on every pass until it is (review of the first build, which
            # cleared the request here every time and so never released).
            if claim.releasing:
                claim.giving_way = False
            claim.releasing = False
            return
        self._surplus_wants.pop(entry_id, None)
        # Dated from when its element last started, where the stagger still
        # knows (it does across a reload), so the order of release and the
        # length of the run survive; otherwise from now.
        started = member.last_admitted
        since = started if started is not None and started <= now else now
        self._surplus_claims[entry_id] = SurplusClaim(since=since, drawing=True)

    def release_surplus(self, entry_id: str, now: datetime) -> None:
        """Give up this heater's surplus heat and any request for it."""
        self._surplus_wants.pop(entry_id, None)
        claim = self._surplus_claims.pop(entry_id, None)
        if claim is not None and claim.room_from is not None:
            # The start room was made for is over, lasting or not: the heater
            # that made it need not wait out the rest of the trial.
            self._tell_room(claim.room_from, now)
        if claim is not None and claim.drawing:
            # A load is leaving the supply: the reading moves, so let it settle
            # before anyone else is admitted or released on it.
            self._surplus_changed_at = now

    def mark_surplus_releasing(self, entry_id: str) -> None:
        """This heater has been told to go; its relay may stay on for a while.

        The claim stays until the element is really off (release_surplus). A
        release that dropped it at once left a load on the supply that nobody
        was counted for: the reading stayed short and, a settle later, the
        sibling was sent off after it (found in review, with a minimum on-time
        of ten minutes).
        """
        claim = self._surplus_claims.get(entry_id)
        if claim is not None:
            claim.releasing = True

    def surplus_releasing(self, entry_id: str) -> bool:
        claim = self._surplus_claims.get(entry_id)
        return claim is not None and claim.releasing

    def holds_surplus(self, entry_id: str) -> bool:
        """Whether this heater is counted as heating on the surplus."""
        return entry_id in self._surplus_claims

    def surplus_drawing_since(self, entry_id: str) -> datetime | None:
        """When this heater's element started drawing on the surplus, if it has."""
        claim = self._surplus_claims.get(entry_id)
        return claim.since if claim is not None and claim.drawing else None

    def surplus_release_due(
        self, entry_id: str, now: datetime, reading: SurplusReading
    ) -> tuple[bool, float | None]:
        """Whether ``entry_id`` should give up its surplus heat now.

        Returns ``(release, look_again_in)``. The heater admitted last goes
        first, one per settle time, and only once the reading has been short
        for the hold. ``look_again_in`` is set for a heater that is counted and
        has to ask again without waiting for the reading to change (a reading
        that sits at one short value sends no further event).

        A heater asked to give way goes at once, whatever the reading says.
        """
        claim = self._surplus_claims.get(entry_id)
        if claim is not None and claim.giving_way and not claim.releasing:
            return True, None
        if reading.spare_w is None or reading.spare_w >= -SURPLUS_SHORT_TOLERANCE_W:
            self._surplus_short_since = None
            return False, None
        if self._surplus_short_since is None or self._surplus_short_since > now:
            self._surplus_short_since = now
        if entry_id not in self._surplus_claims:
            return False, None

        if any(claim.releasing for claim in self._surplus_claims.values()):
            # One has been told to go and is still drawing. Its load is in the
            # reading; nobody else goes for it.
            return False, SURPLUS_SETTLE_SECONDS
        hold = (
            SURPLUS_SHORT_HOLD_SECONDS
            if len(self._surplus_claims) > 1
            else SURPLUS_SHORT_HOLD_LAST_SECONDS
        )
        due = self._surplus_short_since + timedelta(seconds=hold)
        if self._surplus_changed_at is not None and self._surplus_changed_at <= now:
            due = max(
                due, self._surplus_changed_at + timedelta(seconds=SURPLUS_SETTLE_SECONDS)
            )
        wait = (due - now).total_seconds()
        if wait > 0:
            return False, wait
        last_in = max(
            self._surplus_claims, key=lambda key: (self._surplus_claims[key].since, key)
        )
        if last_in != entry_id:
            # Not this one's turn. If the one whose turn it is does not go (its
            # relay is held on, its entity is busy), look again after a settle.
            return False, SURPLUS_SETTLE_SECONDS
        return True, None

    def _surplus_started(self, entry_id: str, now: datetime) -> None:
        """The element of a heater admitted on the surplus is drawing."""
        claim = self._surplus_claims.get(entry_id)
        if claim is None or claim.drawing:
            return
        claim.drawing = True
        claim.since = now
        self._surplus_changed_at = now

    def _prune_surplus_wants(self, now: datetime) -> None:
        for key in [
            key
            for key, want in self._surplus_wants.items()
            if (now - want.last_asked).total_seconds() > SURPLUS_WANT_TTL_SECONDS
        ]:
            del self._surplus_wants[key]
            # A heater that stopped asking takes the room made for it with it,
            # and the heater that made it may ask again.
            yielder = self._room_for.pop(key, None)
            if yielder is not None:
                self._tell_room(yielder, now)

    def _tell_room(self, key: str, when: datetime) -> None:
        """Tell the heater that made room when it may ask again."""
        member = self._members.get(key)
        if member is not None and member.on_room is not None:
            member.on_room(when)

    @staticmethod
    def _surplus_defer(
        member: FleetMember, retry_after: float, reason: str, detail: str = ""
    ) -> FleetDecision:
        """A refusal. The reason is published as an attribute, so it is one of
        four fixed texts: the numbers behind it change with every reading and
        would write a recorder row a minute for as long as a heater waits. They
        go to the debug log."""
        _LOGGER.debug("fleet: %s deferred -- %s (%s)", member.name, reason, detail)
        return FleetDecision(
            admitted=False, retry_after=max(retry_after, 0.1), reason=reason
        )

    def surplus_snapshot(self) -> dict:
        """The surplus bookkeeping, for diagnostics."""
        return {
            "claims": {
                key: {
                    "since": claim.since,
                    "drawing": claim.drawing,
                    "releasing": claim.releasing,
                    "extra": claim.extra,
                    "draw_w": claim.draw_w,
                    "giving_way": claim.giving_way,
                    "made_room": claim.made_room,
                    "room_from": claim.room_from,
                }
                for key, claim in self._surplus_claims.items()
            },
            "wants": {
                key: {
                    "distance": want.distance,
                    "extra": want.extra,
                    "draw_w": want.draw_w,
                }
                for key, want in self._surplus_wants.items()
            },
            "changed_at": self._surplus_changed_at,
            "short_since": self._surplus_short_since,
            "room_for": dict(self._room_for),
            "gave_way_at": dict(self._gave_way_at),
        }

    # ------------------------------------------------------------------
    # Observed switch state
    # ------------------------------------------------------------------

    def note_switch_on(self, entry_id: str, now: datetime) -> None:
        """Record that this member's element is drawing.

        Called for an ON this integration did not command -- a person at the
        wall, another automation, or a switch discovered already on after a
        restart -- and also defensively before asking, for a switch that is on
        while the fleet has no record of it. Such an element loads the same
        inverter, so it has to open the window; a sibling admitted on top of it
        is the 2026-08-18 step.

        Only the FIRST observation anchors. Repeated reports of an unchanged ON
        must not walk the window forward.
        """
        member = self._members.get(entry_id)
        if member is None:
            return
        self._surplus_started(entry_id, now)
        if member.believed_on:
            return

        _LOGGER.debug(
            "fleet: %s observed ON without admission; opening the stagger window",
            member.name,
        )
        member.believed_on = True
        member.last_admitted = now

    def note_switch_off(self, entry_id: str, now: datetime | None = None) -> None:
        """Record that this member's element has stopped drawing.

        The anchor is deliberately left where it is: it is a record of when the
        element last started, which is what the sibling's spacing is measured
        against, and that does not become untrue when the element goes off.
        """
        member = self._members.get(entry_id)
        if member is not None:
            member.believed_on = False


def _non_negative(value: float | None, default: float) -> float:
    """Coerce a config value to a non-negative float, falling back to default."""
    if value is None:
        return default
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return default
