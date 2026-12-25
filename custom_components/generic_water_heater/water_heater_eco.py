"""Smart Eco pause/resume and eco-condition logic for GenericWaterHeater."""
from datetime import timedelta
from homeassistant.components import persistent_notification
from homeassistant.components.water_heater import STATE_PERFORMANCE, STATE_ELECTRIC
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.exceptions import TemplateError
from homeassistant.helpers.event import TrackTemplateResult, async_call_later
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.template import result_as_boolean
import homeassistant.util.dt as dt_util
from . import (
    DEFAULT_ACTIVE_STATE,
    DOMAIN,
    SMART_ECO_MODE_ALWAYS_ON,
    SMART_ECO_MODE_AUTO_RESUME,
    SMART_ECO_MODE_OFF,
    SMART_ECO_MODE_OFF_UNTIL_TARGET,
    SMART_ECO_MODE_UNTIL_MANUAL,
    SMART_ECO_MODES,
    smart_eco_signal,
    smart_eco_state_signal,
)
from .water_heater_const import (
    ISSUE_ECO_INPUT,
    OUTAGE_REPAIR_AFTER,
    STARTUP_GRACE,
    DISINFECTION_BYPASS_HOURS,
    SURPLUS_FIT_LABEL,
    _LOGGER,
)


class SmartEcoMixin:
    """Smart Eco pause/resume and eco-condition logic for GenericWaterHeater."""

    def _eco_gated(self) -> bool:
        """Whether the current heat depends on the eco condition (see attribute)."""
        policy_gated = (
            self._is_smart_eco_enforcing()
            and self._eco_condition_met
            and not self._startup_grace_active
            and self._current_operation == STATE_ELECTRIC
            and not self._disinfecting
            and not self._load_shed
        )
        # Heat that exists only because of the boost: the tank is past where
        # its normal target would stop it, so it stops when surplus leaves -
        # which is when the pack would have to carry it. That holds even with
        # the policy off or paused, which is the only case this adds. It does
        # not hold for a boost carried through a start (_surplus_for_boost):
        # that one runs whatever the surplus does, so it needs a surplus that
        # is actually read.
        boost_gated = (
            self._surplus_boost_active()
            and self._surplus_active
            and self._current_temperature is not None
            and self._current_temperature
            >= self._target_temperature + self._hot_tolerance
        )
        return policy_gated or boost_gated

    async def async_set_smart_eco_mode(
        self,
        mode: str,
        source: str,
        recalculate: bool = True,
    ) -> None:
        """Set Smart Eco policy mode."""
        if mode not in SMART_ECO_MODES:
            return

        if self._smart_eco_mode == mode and self._smart_eco_pause_reason is None:
            return

        # Whether the OFF in front of us is the eco gate's park, not a
        # person's, whose OFF pauses the policy (once a timed pause is over the
        # gate owns that OFF too, and would lift it itself). Decided here for
        # the two modes that stand the gate down: one line later it is no longer
        # enforcing and the two cannot be told apart. Not asked of the eco condition too:
        # a park the condition has since come back to, under a shed that kept
        # the gate from lifting it, is still the gate's.
        parked = (
            self._current_operation == STATE_OFF and self._is_smart_eco_enforcing()
        )
        if mode == SMART_ECO_MODE_OFF and parked:
            # Only the gate's own restore lifts its park, and with the policy
            # off it never runs: the tank stayed at OFF for good after the
            # owner had asked for it to heat regardless. Electric, even if the
            # gate parked performance: nothing bounds a performance run with
            # the policy off. A disinfection cycle takes its performance back
            # in the control pass.
            self._current_operation = STATE_ELECTRIC
            self._debug_log("smart eco off: lifting the gate's park")

        if mode == SMART_ECO_MODE_OFF_UNTIL_TARGET:
            # Remember what to come back to. Re-selecting it while already in
            # it must not overwrite that with itself.
            if self._smart_eco_mode != SMART_ECO_MODE_OFF_UNTIL_TARGET:
                self._smart_eco_previous_mode = self._smart_eco_mode
                # Guessing this later is how a reclaim ends up energising a
                # tank somebody switched off on purpose.
                self._off_until_target_reclaim = parked
            self._smart_eco_off_until_target_since = dt_util.utcnow().isoformat()
        else:
            self._smart_eco_previous_mode = None
            self._smart_eco_off_until_target_since = None
            self._off_until_target_reclaim = False
            self._off_until_target_for_disinfection = False

        self._smart_eco_mode = mode
        self._runtime["smart_eco_mode"] = mode
        self._clear_smart_eco_pause_state()
        self._debug_log("smart eco changed: mode=%s (source=%s)", mode, source)
        self._update_smart_eco_state()
        async_dispatcher_send(self.hass, smart_eco_signal(self._device_identifier), mode)
        async_dispatcher_send(self.hass, smart_eco_state_signal(self._device_identifier), self._runtime.get("smart_eco_state"))
        select_entity = self._runtime.get("smart_eco_select_entity")
        if select_entity is not None:
            select_entity.async_write_ha_state()
        if recalculate:
            await self._async_control_heating()

    async def async_set_smart_eco_enabled(
        self,
        enabled: bool,
        source: str,
        recalculate: bool = True,
    ) -> None:
        """Backwards compatible bridge from legacy on/off Smart Eco callers."""
        mode = SMART_ECO_MODE_AUTO_RESUME if enabled else SMART_ECO_MODE_OFF
        await self.async_set_smart_eco_mode(mode, source=source, recalculate=recalculate)

    @callback
    def _async_begin_startup_grace(self, _hass) -> None:
        """Start the grace countdown once every integration has loaded."""
        self.async_on_remove(
            async_call_later(
                self.hass,
                STARTUP_GRACE.total_seconds(),
                self._async_startup_grace_expired,
            )
        )

    async def _async_startup_grace_expired(self, _now) -> None:
        """Hand the tank back to the eco gate."""
        if self._eco_holds_configured():
            # wh-12: a utility that reads active as the grace ends, with the
            # relay on, is counted as held. Asked here, once, and never during
            # the grace: a relay replays on and off as it reconnects after a
            # start (2026-10-02), and a credit given at a replayed ON lifted a
            # park the grace then kept lifted (third review). Asked at the end
            # because the relay can report on after the utility (second).
            if self._utility_active_since is not None and self._element_reads_on():
                self._utility_credited = True
            self._refresh_eco_entities()
            self._recompute_eco_condition()
        self._startup_grace_active = False
        self._debug_log("startup grace over; eco condition now enforced")
        self._update_smart_eco_state()
        await self._async_control_heating()
        # From here an element found on with heat that hangs on the surplus is
        # counted, and a reading that is already short is answered.
        await self._async_evaluate_surplus_fit()

    @callback
    def _has_eco_condition(self) -> bool:
        """Whether any eco input is configured (eco_condition_configured)."""
        return (
            self._eco_template is not None
            or self._surplus_entity is not None
            or self._utility_entity is not None
        )

    def _async_refresh_eco_condition(self, result=None):
        """Re-read every eco input: render the template, read the entities."""
        self._eco_template_met = self._eco_template_result(result)
        self._refresh_eco_entities()
        self._recompute_eco_condition()

    def _eco_template_result(self, result=None) -> bool:
        """The template term: False when there is none or it cannot render."""
        if self._eco_template is None:
            return False
        if result is None:
            try:
                result = self._eco_template.async_render(parse_result=False)
            except TemplateError as err:
                _LOGGER.warning("%s: eco template render failed: %s", self.name, err)
                return False
        met = result_as_boolean(result)
        self._debug_log("eco template evaluated: template_result=%s, met=%s", result, met)
        return met

    def _entity_active(self, entity_id: str | None, active_state: str) -> bool:
        """Whether an eco input entity is in its active state.

        Missing, unavailable or unknown reads inactive: an input that cannot be
        read does not allow heating. At startup the grace covers the gap.
        """
        if entity_id is None:
            return False
        state = self.hass.states.get(entity_id)
        # The unavailable/unknown check is belt and braces, not covered: it
        # only matters if someone made one of those the active state.
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        return state.state.strip().casefold() == (
            (active_state or DEFAULT_ACTIVE_STATE).strip().casefold()
        )

    def _refresh_eco_entities(self) -> None:
        """Read the surplus and utility entities, noting surplus edges."""
        first_read = not self._eco_entities_read
        self._eco_entities_read = True
        # Asked BEFORE the new surplus reading, while it still counts: is the
        # element drawing on it at the moment it leaves? That draw is what
        # clears a battery-judged surplus. Read here rather than when control
        # commanded it, because a slow relay reports its ON later.
        surplus_was_heating = self._surplus_heating_now()
        was_surplus = self._surplus_active
        now = dt_util.utcnow()
        # Taken before the read: a ride-through ends when a definite reading
        # arrives, and an "off" after one is how a delay-based sensor comes
        # back from a reload, not the surplus leaving (no lockout, as at 0).
        riding = (self._surplus_entity, self._surplus_state) in self._eco_input_missing_since
        utility_key = (self._utility_entity, self._utility_state)
        self._surplus_active = self._eco_input_reading(
            self._surplus_entity, self._surplus_state, now
        )
        if self._surplus_active:
            # Seen again: nothing is carried any more (_surplus_for_boost).
            self._carried_surplus = False
        utility = self._eco_input_reading(self._utility_entity, self._utility_state, now)
        self._utility_active = self._utility_held(
            utility,
            ridden=utility_key in self._eco_input_missing_since,
            # Not inside the grace: a start is credited once, at its end.
            # Not pinned: a test that set a replayed ON at the first reading
            # could not get the eco pass to see the relay on before the
            # reconcile's OFF landed, so removing this term leaves the suite
            # green. Kept because it only ever defers a credit.
            trust=first_read
            and not self._startup_grace_active
            and self._element_reads_on(),
            now=now,
        )
        self._arm_eco_hold_timer(now)
        if self._surplus_active != was_surplus:
            surplus = self.hass.states.get(self._surplus_entity)
            self._handle_surplus_edge(
                surplus_was_heating,
                seen=not first_read and not self._startup_grace_active,
                left=surplus is not None
                and surplus.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
                and not riding,
            )

    def _eco_input_reading(self, entity_id: str | None, active_state: str, now) -> bool:
        """An eco input's reading, held through a short dropout (wh-12).

        A definite reading is taken as it is and remembered. Unavailable,
        unknown or gone keeps the last definite reading for up to
        `eco_input_dropout_seconds`, counted from when it went, then reads
        inactive as it always has. With nothing remembered (0, or nothing read
        since this heater loaded) it reads inactive at once: a restart or a
        reload rides through nothing, so the hold can only keep a reading this
        heater has seen, never start heat on one it has not.
        """
        if entity_id is None:
            return False
        # Keyed by the active state too: one power-source sensor can be both
        # the surplus ("Solar") and the utility ("Utility").
        key = (entity_id, active_state)
        state = self.hass.states.get(entity_id)
        if state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            active = self._entity_active(entity_id, active_state)
            self._eco_input_last[key] = active
            self._eco_input_missing_since.pop(key, None)
            return active
        if self._eco_dropout <= timedelta(0) or not self._eco_input_last.get(key):
            return False
        since = self._eco_input_missing_since.setdefault(
            key, state.last_changed if state is not None else now
        )
        # Kept only for an element that is on: a ride-through can keep heat
        # going, never start it (second review: a draw during a ride cooled
        # the tank and the control pass switched an off element on). Once the
        # element is seen off the reading is spent until a definite one
        # arrives: a relay that came back from unavailable reading on
        # reopened a closed ride (third review).
        # A relay that is unavailable has not been seen off (the owner's
        # decision, 2026-12-25, wh25-62): one network blip takes the inverter
        # and the relay together, and counting it as off parked a heating
        # tank and cycled its relay when both came back.
        if not self._element_on_or_away():
            self._eco_input_last[key] = False
            return False
        return now - since < self._eco_dropout

    def _utility_held(self, reading: bool, *, ridden: bool, trust: bool, now) -> bool:
        """Whether the utility has read active for `utility_hold_seconds` (wh-12).

        Only the rise is delayed: a utility that stops reading active stops
        counting at once. `trust` (the first read after a reload, definite,
        with the relay reading on) counts it at once: a reload with the
        utility carrying a heating tank would otherwise park it and start it
        again. A real start is credited once, as the grace ends
        (`_async_startup_grace_expired`). Either way it can keep an element
        on, never switch one on, like `_carry_in_force`. A ridden-through reading
        (`ridden`) keeps an allowance already earned and earns none: the hold
        asks for the utility seen active, not remembered.
        """
        if self._utility_hold <= timedelta(0):
            # 0 is the behaviour before the hold existed: no clock is read, so
            # a backward clock step cannot park a tank (fourth review).
            self._utility_active_since = None
            self._utility_credited = False
            return reading
        if not reading:
            self._utility_active_since = None
            self._utility_credited = False
            return False
        if ridden:
            if not self._utility_active:
                self._utility_active_since = None
                self._utility_credited = False
            elif self._utility_credited and (
                self._utility_active_since is None
                or now - self._utility_active_since < self._utility_hold
            ):
                # Active only on the credit: the ride keeps the element on and
                # earns nothing, so the hold counts again from the return
                # (seventh review: a credited ride's unavailable seconds were
                # counted toward the hold once the credit dropped).
                self._utility_active_since = None
            return self._utility_active
        if self._utility_active_since is None:
            self._utility_active_since = now
        if trust:
            self._utility_credited = True
        # The credit is a flag, not a moved timestamp: it counts only while
        # the relay reads on and is dropped at the first read with it off, so
        # it keeps an element on and never switches one on later (sixth
        # review: a moved timestamp let a draw after a reload start heat on a
        # utility seen for 36 s). A relay that only dropped off the network
        # keeps it, as it keeps a ride (_eco_input_reading).
        if self._utility_credited and not self._element_on_or_away():
            self._utility_credited = False
        return self._utility_credited or now - self._utility_active_since >= self._utility_hold

    def _eco_holds_configured(self) -> bool:
        return self._utility_hold > timedelta(0) or self._eco_dropout > timedelta(0)

    def _eco_holds_refresh(self) -> None:
        """Read the inputs again before control acts, while a ride is open.

        A ride-through keeps a reading only for an element that is on (or was,
        when its relay went unavailable), and the eco condition is cached. Reviews found three ways for it to go stale
        (the relay going off during a ride, a relay back from unavailable, a
        switch entity re-added with no old state); each let a control pass
        switch an off element on against an unavailable input. Read at the top
        of every control pass, the condition cannot be stale when it matters.
        """
        if self._eco_holds_configured() and (
            self._eco_input_missing_since or self._utility_credited
        ):
            self._refresh_eco_entities()
            self._recompute_eco_condition()

    def _arm_eco_hold_timer(self, now) -> None:
        """Wake when a utility hold or a dropout hold runs out."""
        if self._eco_hold_timer is not None:
            self._eco_hold_timer()
            self._eco_hold_timer = None
        if getattr(self, "_removed", False):
            return
        deadlines = []
        if self._utility_active_since is not None and not self._utility_active:
            deadlines.append(self._utility_active_since + self._utility_hold)
        for key, since in self._eco_input_missing_since.items():
            if self._eco_input_last.get(key):
                deadlines.append(since + self._eco_dropout)
        deadlines = [d for d in deadlines if d > now]
        if not deadlines:
            return
        delay = (min(deadlines) - now).total_seconds()
        self._eco_hold_timer = async_call_later(self.hass, delay, self._async_eco_hold_expired)

    async def _async_eco_hold_expired(self, _now) -> None:
        """A hold ran out: read the inputs again and act on the result."""
        self._eco_hold_timer = None
        if self.hass is None or getattr(self, "_removed", False):
            return
        self._refresh_eco_entities()
        self._recompute_eco_condition()
        await self._async_eco_inputs_changed(None)

    def _recompute_eco_condition(self) -> None:
        """Combine the terms: surplus, OR utility while it is used, OR template."""
        previous = self._eco_condition_met
        self._eco_condition_met = (
            # A surplus that was lost within SURPLUS_BOOST_SHORT_RUN of the
            # element starting on it does not count again until the lockout
            # ends (4.6.8). Before, the lockout withheld only the boost, and a
            # tank below its normal target followed every flap of a surplus
            # that could not carry it: 15 relay operations in 100 minutes on
            # 2026-11-18. The utility and the template are untouched: heat
            # that does not hang on the surplus is never locked out.
            (self._surplus_active and not self._surplus_boost_locked())
            or (self._utility_active and self._use_utility())
            or self._eco_template_met
        )
        if previous != self._eco_condition_met:
            self._debug_log(
                "eco condition changed: %s -> %s (surplus=%s, utility=%s, use_utility=%s, template=%s)",
                previous,
                self._eco_condition_met,
                self._surplus_active,
                self._utility_active,
                self._use_utility(),
                self._eco_template_met,
            )

    async def _async_eco_template_changed(
        self,
        event: Event[EventStateChangedData] | None,
        updates: list[TrackTemplateResult],
    ) -> None:
        """Handle eco template updates."""
        update = updates.pop()
        result = update.result

        if isinstance(result, TemplateError):
            _LOGGER.warning("%s: eco template update failed: %s", self.name, result)
            self._eco_template_met = False
        else:
            self._eco_template_met = self._eco_template_result(result)
        self._recompute_eco_condition()
        await self._async_eco_inputs_changed(event)

    async def _async_eco_entity_changed(self, event: Event[EventStateChangedData]) -> None:
        """Handle a surplus or utility entity changing state."""
        self._refresh_eco_entities()
        self._recompute_eco_condition()
        await self._async_eco_inputs_changed(event)

    async def _async_eco_inputs_changed(self, event) -> None:
        """Act on a changed eco input."""
        if event:
            self.async_set_context(event.context)

        # What this heater's heat depends on may just have changed.
        self._sync_surplus_claim()
        self._update_smart_eco_state()
        self.async_write_ha_state()

        # The boost acts on surplus whether or not the policy is enforcing.
        if self._is_smart_eco_enforcing() or self._surplus_boost_configured():
            await self._async_control_heating()

    def _smart_eco_logical_heating_active(self) -> bool:
        """Return whether the water heater entity is logically requesting heat."""
        if self._current_operation == STATE_PERFORMANCE:
            return True

        if self._current_operation == STATE_ELECTRIC:
            return self._electric_mode_wants_heating()

        return False

    def _is_smart_eco_enforcing(self) -> bool:
        """Return whether Smart Eco policy is currently enforcing heater control."""
        return (
            self._has_eco_condition()
            and self._smart_eco_mode in (SMART_ECO_MODE_UNTIL_MANUAL, SMART_ECO_MODE_AUTO_RESUME, SMART_ECO_MODE_ALWAYS_ON)
            and self._smart_eco_pause_reason is None
        )

    def _clear_smart_eco_pause_state(self) -> None:
        """Clear Smart Eco pause flags and timers."""
        self._smart_eco_pause_reason = None
        self._smart_eco_resume_at = None
        self._smart_eco_idle_since = None
        self._runtime["smart_eco_pause_reason"] = None
        self._runtime["smart_eco_resume_at"] = None

        if self._smart_eco_resume_timer is not None:
            self._smart_eco_resume_timer()
            self._smart_eco_resume_timer = None

        persistent_notification.async_dismiss(
            self.hass,
            self._always_on_override_notification_id,
        )

    @property
    def _always_on_override_notification_id(self) -> str:
        """Return persistent notification id for Always ON temporary overrides."""
        return f"{DOMAIN}_{self._device_identifier}_always_on_override"

    def _start_manual_override_countdown(self, action: str, source: str) -> None:
        """Start a Smart Eco temporary override countdown using configured delay."""
        self._clear_smart_eco_pause_state()
        self._smart_eco_pause_reason = "manual_off_timer"
        resume_at = dt_util.utcnow() + timedelta(hours=self._smart_eco_manual_off_resume_hours)
        self._smart_eco_resume_at = resume_at.isoformat()
        self._runtime["smart_eco_pause_reason"] = self._smart_eco_pause_reason
        self._runtime["smart_eco_resume_at"] = self._smart_eco_resume_at
        self._smart_eco_resume_timer = async_call_later(
            self.hass,
            self._smart_eco_manual_off_resume_hours * 3600,
            self._async_resume_smart_eco_from_timer,
        )
        self._debug_log(
            "smart eco paused by manual control for %sh (action=%s, source=%s)",
            self._smart_eco_manual_off_resume_hours,
            action,
            source,
        )

    def _notify_always_on_override_started(self, action: str) -> None:
        """Create a clear notification when Always ON enters temporary override."""
        persistent_notification.async_create(
            self.hass,
            (
                "Smart Eco Mode is set to Always ON. A manual switch change was detected "
                f"({action.upper()}) on the underlying heater switch. Policy enforcement is "
                f"temporarily paused and will automatically resume in {self._smart_eco_manual_off_resume_hours} hour(s)."
            ),
            title="Smart Eco Mode Temporary Override",
            notification_id=self._always_on_override_notification_id,
        )

    def _notify_always_on_override_resumed(self) -> None:
        """Notify when Always ON policy enforcement has resumed."""
        persistent_notification.async_create(
            self.hass,
            "Smart Eco Mode Always ON has resumed policy enforcement after the temporary manual override period.",
            title="Smart Eco Mode Resumed",
            notification_id=self._always_on_override_notification_id,
        )

    def _update_smart_eco_state(self) -> None:
        """Calculate and publish Smart Eco state label."""
        if self._load_shed:
            # Reported ahead of every policy state: while shed, nothing else is
            # deciding whether this heater runs.
            state = "Shed by load balancer"
        elif not self._has_eco_condition() or self._smart_eco_mode == SMART_ECO_MODE_OFF:
            state = "Off"
        elif self._smart_eco_mode == SMART_ECO_MODE_OFF_UNTIL_TARGET:
            state = "Off until the tank reaches target"
        elif self._smart_eco_pause_reason == "until_manual":
            state = "Stopped by manual control"
        elif self._smart_eco_pause_reason == "manual_off_timer":
            # Fixed for the whole pause. When it ends is smart_eco_resume_at,
            # an absolute time the frontend can count down to by itself; a
            # countdown here rewrote the state, and a recorder row, a minute.
            if self._smart_eco_mode == SMART_ECO_MODE_ALWAYS_ON:
                state = "Always ON override (Paused by manual control)"
            else:
                state = "Paused by manual control"
        elif self._smart_eco_pause_reason == "manual_on_wait_idle":
            # Names the mechanism, not just the cause. This pause has no timer:
            # it ends by itself once the tank reaches target and stays idle, and
            # a label shared with the timed pause hid that entirely.
            state = "Paused until the tank is satisfied"
        elif self._is_smart_eco_enforcing() and self._startup_grace_active and not self._eco_condition_met:
            state = "Starting up"
        elif (
            self._is_smart_eco_enforcing()
            and not self._eco_condition_met
            and self._surplus_active
            and self._surplus_boost_locked()
        ):
            # The surplus reads active and the tank is parked all the same:
            # say why. When it ends is surplus_boost_locked_until. Locked by a
            # short run, or released by the fit (4.7.0): the surplus could not
            # carry this heater beside its siblings.
            state = (
                SURPLUS_FIT_LABEL
                if self._surplus_lock_reason == "fit"
                else "Waiting after a short surplus"
            )
        elif self._is_smart_eco_enforcing() and not self._eco_condition_met:
            state = "Blocked by eco condition"
        elif self._eco_condition_met and self._surplus_fit_held():
            # The condition is met and the element is off all the same: its
            # start is waiting for the surplus to fit it (4.7.0).
            state = SURPLUS_FIT_LABEL
        elif self._eco_condition_met and self._smart_eco_logical_heating_active():
            state = "Heating in eco"
        else:
            state = "Idle"

        self._runtime["smart_eco_state"] = state
        async_dispatcher_send(self.hass, smart_eco_state_signal(self._device_identifier), state)

    async def _async_resume_smart_eco_from_timer(self, _now) -> None:
        """Resume Smart Eco when the manual OFF delay expires."""
        self._smart_eco_resume_timer = None
        if self._smart_eco_mode not in (SMART_ECO_MODE_AUTO_RESUME, SMART_ECO_MODE_ALWAYS_ON) or self._smart_eco_pause_reason != "manual_off_timer":
            return

        self._debug_log("smart eco resume timer elapsed; resuming policy control")
        self._clear_smart_eco_pause_state()
        if self._smart_eco_mode == SMART_ECO_MODE_ALWAYS_ON:
            self._notify_always_on_override_resumed()
        self._update_smart_eco_state()
        await self._async_control_heating()

    @callback
    def _async_check_off_until_target(self) -> None:
        """Revert OFF_UNTIL_TARGET once the demand behind it is satisfied.

        "Target reached" cannot simply mean hvac_action == idle: PERFORMANCE
        holds the element on unconditionally and never reports idle, so a
        disinfection run bypassing eco this way would never give it back. The
        condition is therefore idle AND no disinfection cycle still in flight --
        which covers both users of this mode, because a completed cycle hands
        the tank back to ELECTRIC while it is far above target, so it reads idle
        immediately afterwards.

        Bounded as well: past smart_eco_manual_off_resume_hours the mode reverts
        regardless, so a dead element or an unreachable target cannot leave eco
        disabled indefinitely -- the failure this mode was asked for to avoid.
        """
        if self._smart_eco_mode != SMART_ECO_MODE_OFF_UNTIL_TARGET:
            return

        if self._off_until_target_expired():
            return

        satisfied = (
            # A shed is NOT a satisfied tank (_tank_satisfied says why), and
            # neither is an ON still waiting on min_off or the stagger.
            self._tank_satisfied()
            # Never hand eco back while a cycle it was bypassed FOR is still
            # outstanding. PERFORMANCE pins hvac_action to heating so this
            # rarely decides anything, but a cycle running in ELECTRIC reaches it.
            and not self._disinfecting
        )
        if satisfied:
            if self._smart_eco_idle_since is None:
                self._smart_eco_idle_since = dt_util.utcnow()
                if self._smart_eco_resume_timer is not None:
                    self._smart_eco_resume_timer()
                self._smart_eco_resume_timer = async_call_later(
                    self.hass, 60, self._async_revert_off_until_target
                )
            return

        self._smart_eco_idle_since = None

    @callback
    def _off_until_target_expired(self) -> bool:
        """Revert on the time bound. Returns True if it did."""
        if self._smart_eco_off_until_target_since is None:
            return False
        started = dt_util.parse_datetime(self._smart_eco_off_until_target_since)
        if started is None:
            # Unreadable stamp: restart the clock rather than leave it unbounded.
            self._smart_eco_off_until_target_since = dt_util.utcnow().isoformat()
            return False
        bound_hours = (
            DISINFECTION_BYPASS_HOURS
            if self._off_until_target_for_disinfection
            else self._smart_eco_manual_off_resume_hours
        )
        if dt_util.utcnow() - started < timedelta(hours=bound_hours):
            return False

        _LOGGER.info(
            "%s: smart eco off-until-target expired after %s h; restoring policy",
            self.name,
            bound_hours,
        )
        persistent_notification.async_create(
            self.hass,
            (
                f"{self.name} had Smart Eco set to 'Off until target reached', "
                f"but the tank did not get there within "
                f"{bound_hours} hours. Smart Eco has "
                "been restored so it does not stay disabled. A disinfection "
                "cycle still running will continue, but only when the eco "
                "condition allows."
            ),
            title="Smart Eco restored",
            notification_id=f"{DOMAIN}_{self._device_identifier}_off_until_target",
        )
        self.hass.async_create_task(
            self._async_restore_previous_eco_mode("time bound")
        )
        return True

    async def _async_revert_off_until_target(self, _now) -> None:
        """Revert after sustained idle."""
        self._smart_eco_resume_timer = None
        if self._smart_eco_mode != SMART_ECO_MODE_OFF_UNTIL_TARGET:
            return
        if self._tank_satisfied() and not self._disinfecting:
            await self._async_restore_previous_eco_mode("target reached")
            return
        self._async_check_off_until_target()

    async def _async_restore_previous_eco_mode(self, reason: str) -> None:
        """Put back whatever Smart Eco mode was in force before the bypass."""
        previous = self._smart_eco_previous_mode or SMART_ECO_MODE_AUTO_RESUME
        self._debug_log(
            "smart eco off-until-target ended (%s) -> %s", reason, previous
        )
        await self.async_set_smart_eco_mode(previous, source="off_until_target")

    def _eco_inputs(self) -> list[str]:
        """The configured entities the eco policy, the boost and the fit read."""
        inputs = [self._surplus_entity, self._utility_entity, self._surplus_power_entity]
        if self._forecast_preheat is not None:
            inputs.append(self._forecast_preheat["entity"])
        return [entity_id for entity_id in dict.fromkeys(inputs) if entity_id]

    def _missing_eco_inputs(self) -> list[str]:
        missing = []
        for entity_id in self._eco_inputs():
            state = self.hass.states.get(entity_id)
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                missing.append(entity_id)
        return missing

    @callback
    def _async_begin_eco_input_watch(self, _hass=None) -> None:
        """Start watching at the end of a start (at once on a reload).

        The repair outlives a reload, so the first look clears one an earlier
        load raised for an input that is back, or no longer configured.
        """
        self._eco_input_watch_active = True
        # A repair an earlier load raised stays up while an input is still
        # missing (so a person's "ignore" is kept) and goes when none is. Never
        # a new one at this first look: an input not back yet at a reload or
        # the end of a start gets its 10 minutes (reviews of wh-58).
        up = (
            ir.async_get(self.hass).async_get_issue(DOMAIN, self._issue_id(ISSUE_ECO_INPUT))
            is not None
        )
        self._eco_input_issue_raised = up and bool(self._missing_eco_inputs())
        if up and not self._eco_input_issue_raised:
            self._clear_issue(ISSUE_ECO_INPUT)
        self._check_eco_inputs()

    @callback
    def _async_eco_input_changed(self, _event: Event[EventStateChangedData]) -> None:
        self._check_eco_inputs()

    @callback
    def _check_eco_inputs(self) -> None:
        """Raise eco_input_missing for an input gone or silent for 10 minutes.

        wh-58. A missing or renamed input reads as "not eco" and parks the
        tank, which is safe and was silent: the Felicity device re-added under
        new ids would have left both tanks "Blocked by eco condition" for good,
        seen only in a sensor state. Gone (no state at all), unavailable and
        unknown all count; the repair names every input that is, and clears
        itself when they all read again. One timer from the first input that
        went missing; an input that is back before it fires cancels it only if
        none is still missing.
        """
        if self.hass is None or not self._eco_input_watch_active:
            return
        missing = self._missing_eco_inputs()
        if not missing:
            if self._eco_input_timer is not None:
                self._eco_input_timer()
                self._eco_input_timer = None
            if self._eco_input_issue_raised:
                self._clear_issue(ISSUE_ECO_INPUT)
                self._eco_input_issue_raised = False
            return
        if self._eco_input_issue_raised:
            # Up already: keep the list it names current.
            self._raise_issue(ISSUE_ECO_INPUT, entities=", ".join(missing))
            return
        if self._eco_input_timer is None:
            self._eco_input_timer = async_call_later(
                self.hass, OUTAGE_REPAIR_AFTER.total_seconds(), self._async_eco_input_timeout
            )

    @callback
    def _async_eco_input_timeout(self, _now) -> None:
        self._eco_input_timer = None
        if self.hass is None:
            return
        if missing := self._missing_eco_inputs():
            self._eco_input_issue_raised = True
            self._raise_issue(ISSUE_ECO_INPUT, entities=", ".join(missing))

    def _tank_satisfied(self) -> bool:
        """The tank has what it was heated for, as far as control can tell.

        Used by the two bypasses that end on a satisfied tank: a person's ON
        (manual_on_wait_idle) and "Off until target reached". Both used to
        take hvac_action == "idle" for it, and idle only means the relay does
        not read on (wh-26). An ON that min_off_duration or the fleet stagger
        is still holding back, or one sent to a relay that is off the network,
        read as a tank at target: after 60 s the bypass ended, the eco gate
        parked the tank again and the ON was dropped, with nobody told. So
        satisfied is: control has stopped asking for heat
        (_last_commanded_switch_state is not ON, no deferred ON, no fleet
        hold) and the relay reads off.

        A shed is NOT a satisfied tank. hvac_action only reads "off" when the
        OPERATION MODE is off, and a shed deliberately leaves the mode alone
        and forces only the switch -- so a shed reads exactly like a tank that
        reached target. Without this, the load balancer ends the bypass on the
        owner's behalf. Nor is a tank with no reading, or one the failsafe or
        the stale-reading hold keeps off: nothing says it got there. Those two
        guards (_temperature_lost, _current_temperature None) are not pinned
        by a test. A lost reading stops the passes that would arm the timer;
        the reachable case is a stale-reading hold under "Off until target"
        while the stuck number keeps arriving, and it is not staged.

        Deliberately not a comparison with the target. A tank inside its
        hysteresis band is one control has decided not to heat, as before; a
        comparison would keep the bypass, and Smart Eco off, until the tank
        cooled and was heated again.
        """
        if self._current_operation not in (STATE_ELECTRIC, STATE_PERFORMANCE):
            return False
        if self._load_shed or self._temperature_lost or self._current_temperature is None:
            return False
        if self._pending_switch_state == STATE_ON:
            return False
        # The commanded state and the fleet hold are records of the last
        # request. Inside the hysteresis band control sends nothing, so after a
        # relay dropout that came back off, or a stagger retry that found the
        # tank in the band, either can still say ON while nothing is asked for,
        # and the pause, which has no time bound, outlasted any heat (reviews
        # of wh-26). They count only while control would still heat.
        wants_heat = (
            self._current_operation == STATE_PERFORMANCE
            or self._electric_mode_wants_heating()
        )
        if wants_heat and (
            self._last_commanded_switch_state == STATE_ON
            or self._fleet_hold_reason is not None
        ):
            return False
        heater = self.hass.states.get(self.heater_entity_id)
        return heater is not None and heater.state == STATE_OFF

    def _async_check_manual_on_resume(self) -> None:
        """Resume Smart Eco after manual ON once target has been satisfied for 60s."""
        if self._smart_eco_pause_reason != "manual_on_wait_idle" or self._smart_eco_mode != SMART_ECO_MODE_AUTO_RESUME:
            return

        now = dt_util.utcnow()
        if self._tank_satisfied():
            if self._smart_eco_idle_since is None:
                self._smart_eco_idle_since = now
                if self._smart_eco_resume_timer is not None:
                    self._smart_eco_resume_timer()
                self._smart_eco_resume_timer = async_call_later(
                    self.hass,
                    60,
                    self._async_resume_smart_eco_after_idle,
                )
            # Also when the minute is already counting: a pass inside it used to
            # drop the count, and the next one armed the timer anew, so passes
            # under 30 s apart held the pause for good.
            return

        self._smart_eco_idle_since = None

    async def _async_resume_smart_eco_after_idle(self, _now) -> None:
        """Resume Smart Eco after sustained idle following manual ON override."""
        self._smart_eco_resume_timer = None
        if self._smart_eco_pause_reason != "manual_on_wait_idle" or self._smart_eco_mode != SMART_ECO_MODE_AUTO_RESUME:
            return

        if self._tank_satisfied():
            self._debug_log("manual ON override satisfied; resuming Smart Eco policy")
            self._clear_smart_eco_pause_state()
            self._update_smart_eco_state()
            await self._async_control_heating()
            return

        self._async_check_manual_on_resume()

    async def _async_pause_smart_eco_for_manual_override(self, action: str, source: str) -> None:
        """Pause or stop Smart Eco according to current policy mode and override action."""
        if (
            action == "manual_off"
            and self._smart_eco_mode == SMART_ECO_MODE_OFF_UNTIL_TARGET
            and (
                self._smart_eco_previous_mode != SMART_ECO_MODE_ALWAYS_ON
                or source == "manual_switch"
            )
        ):
            # A person's OFF ends the bypass: the tank it was heating is off,
            # so nothing would ever satisfy it. The policy it replaced comes
            # back first and takes the OFF as it takes any other, paused below.
            # Left to the cycle's end or the time bound, it came back with no
            # pause, and the next eco window switched the tank on again.
            # Not back to Always ON for an OFF from the entity: that policy
            # ignores one, so the tank would go on heating.
            await self.async_set_smart_eco_mode(
                self._smart_eco_previous_mode or SMART_ECO_MODE_AUTO_RESUME,
                source="off_until_target",
                recalculate=False,
            )

        if (
            self._smart_eco_mode in (SMART_ECO_MODE_OFF, SMART_ECO_MODE_OFF_UNTIL_TARGET)
            or not self._has_eco_condition()
        ):
            # Nothing to pause: eco is already standing down. OFF_UNTIL_TARGET
            # additionally must not be converted into a timed pause, or it
            # would lose the mode it is supposed to revert to.
            return

        if self._smart_eco_mode == SMART_ECO_MODE_ALWAYS_ON:
            if source != "manual_switch":
                self._debug_log("manual override ignored by Always ON policy (source=%s)", source)
                return

            self._start_manual_override_countdown(action, source)
            self._notify_always_on_override_started(action)
            self._update_smart_eco_state()
            async_dispatcher_send(self.hass, smart_eco_signal(self._device_identifier), self._smart_eco_mode)
            return

        if self._smart_eco_mode == SMART_ECO_MODE_UNTIL_MANUAL:
            self._smart_eco_pause_reason = "until_manual"
            self._runtime["smart_eco_pause_reason"] = self._smart_eco_pause_reason
            self._runtime["smart_eco_resume_at"] = None
            self._debug_log("smart eco stopped by manual control (source=%s)", source)
            self._update_smart_eco_state()
            async_dispatcher_send(self.hass, smart_eco_signal(self._device_identifier), self._smart_eco_mode)
            return

        # Auto-resume mode pause behavior.
        # For manual switch toggles (e.g. smart breaker), always restart the countdown
        # from now so policy resumption timing remains predictable for users.
        if action == "manual_off" or source in ("manual_switch", "operation_mode"):
            self._start_manual_override_countdown(action, source)
        else:
            self._clear_smart_eco_pause_state()
            self._smart_eco_pause_reason = "manual_on_wait_idle"
            self._runtime["smart_eco_pause_reason"] = self._smart_eco_pause_reason
            self._runtime["smart_eco_resume_at"] = None
            self._debug_log("smart eco paused by manual ON until satisfied (source=%s)", source)

        self._update_smart_eco_state()
        async_dispatcher_send(self.hass, smart_eco_signal(self._device_identifier), self._smart_eco_mode)
