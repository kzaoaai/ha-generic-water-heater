"""Heater switch control, outage/failsafe timers and issues for GenericWaterHeater."""
import logging
from datetime import timedelta
from homeassistant.components.water_heater import STATE_PERFORMANCE, STATE_ELECTRIC
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import DOMAIN as HA_DOMAIN, callback
from homeassistant.helpers.event import async_call_later, async_track_point_in_utc_time
from homeassistant.helpers import issue_registry as ir
import homeassistant.util.dt as dt_util
from . import DOMAIN, SMART_ECO_MODE_OFF_UNTIL_TARGET, celsius_system
from .element_health import DRAW_W, below_any_cutout, to_watts
from .fleet import ADMIT, FleetDecision, surplus_trial
from .reading_health import moved
from .temperature_filter import finite
from .water_heater_const import (
    OWN_ECHO_WINDOW,
    OFF_CHECK_AFTER,
    OUTAGE_REPAIR_AFTER,
    FAILSAFE_WARN_AFTER,
    FIRST_READING_WITHIN,
    STALE_READING_AFTER,
    STALE_READING_BAND,
    STARTUP_GRACE,
    SWITCH_UNAVAILABLE_AFTER,
    ISSUE_TEMPERATURE_SENSOR,
    ISSUE_TEMPERATURE_STALE,
    ISSUE_SWITCH,
    _LOGGER,
)


class SwitchControlMixin:
    """Heater switch control, outage/failsafe timers and issues for GenericWaterHeater."""

    async def async_load_shed(self) -> None:
        """Drop this heater for load shedding, without touching user intent.

        Called by an external load balancer instead of set_operation_mode, so
        the request is never mistaken for a person at the wall. Smart Eco policy
        is deliberately left exactly as it was -- no pause, no countdown, no
        notification -- so releasing the shed resumes what the user had.
        """
        if self._load_shed:
            # Asked again: the balancer still sees the load. Run control, which
            # re-sends the OFF if the relay still reads on (wh-2). Returning
            # here left a dropped OFF in place for as long as the shed lasted.
            self._debug_log("load shed: asked again, re-asserting")
            await self._async_control_heating()
            return

        _LOGGER.debug("%s: load shed requested", self.name)
        self._debug_log("load shed: engaged (mode=%s)", self._current_operation)
        self._load_shed = True
        self._note_shed_changed()
        await self._async_control_heating()
        self.async_write_ha_state()

    async def async_load_release(self) -> None:
        """Release a load shed and resume whatever the user had configured."""
        if not self._load_shed:
            return

        _LOGGER.debug("%s: load shed released", self.name)
        self._debug_log("load shed: released (mode=%s)", self._current_operation)
        self._load_shed = False
        self._note_shed_changed()
        await self._async_control_heating()
        self.async_write_ha_state()

    @callback
    def _clear_load_shed(self, source: str) -> bool:
        """Clear a shed because a person asked for heat. Returns True if cleared.

        Only requests for heat clear a shed. A request to turn the heater off
        has nothing to win -- it is already off -- and clearing on it would let
        an ignored OFF (Smart Eco Always ON) switch the element back on.
        """
        if not self._load_shed:
            return False

        _LOGGER.debug("%s: load shed cleared by %s", self.name, source)
        self._debug_log("load shed: cleared by %s (human intent wins)", source)
        self._load_shed = False
        self._note_shed_changed()
        return True

    def _issue_id(self, kind: str) -> str:
        return f"{kind}_{self._device_identifier}"

    @callback
    def _raise_issue(self, kind: str, **placeholders: str) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id(kind),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=kind,
            translation_placeholders={"name": str(self.name), **placeholders},
        )

    @callback
    def _clear_issue(self, kind: str) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(kind))

    @callback
    def _start_outage_watch(self, what: str) -> None:
        """Raise a repair if the sensor or switch is still down after a while."""
        attr = "_sensor_outage_timer" if what == "sensor" else "_switch_outage_timer"
        if getattr(self, attr) is not None or self.hass is None:
            return
        kind, entity_id = (
            (ISSUE_TEMPERATURE_SENSOR, self.sensor_entity_id)
            if what == "sensor"
            else (ISSUE_SWITCH, self.heater_entity_id)
        )

        @callback
        def _raise(_now) -> None:
            setattr(self, attr, None)
            self._raise_issue(kind, entity_id=str(entity_id))

        setattr(
            self,
            attr,
            async_call_later(self.hass, OUTAGE_REPAIR_AFTER.total_seconds(), _raise),
        )

    def _start_failsafe_warning(self) -> None:
        """Warn about the failsafe if the reading is still missing later."""
        if self._failsafe_warn_timer is not None or self.hass is None:
            return

        @callback
        def _warn(_now) -> None:
            self._failsafe_warn_timer = None
            if not self._temperature_lost:
                return
            self._failsafe_warned = True
            _LOGGER.warning(
                "No Temperature information for %d minutes, in Failsafe, "
                "holding heater %s off",
                FAILSAFE_WARN_AFTER.total_seconds() // 60,
                self.heater_entity_id,
            )

        self._failsafe_warn_timer = async_call_later(
            self.hass, FAILSAFE_WARN_AFTER.total_seconds(), _warn
        )

    def _start_switch_unavailable_timer(self) -> None:
        """Show the heater unavailable only once the switch has stayed away."""
        if (
            not self._attr_available
            or self._switch_unavailable_timer is not None
            or self.hass is None
        ):
            return

        @callback
        def _expire(_now) -> None:
            self._switch_unavailable_timer = None
            self._attr_available = False
            self.async_write_ha_state()

        self._switch_unavailable_timer = async_call_later(
            self.hass, SWITCH_UNAVAILABLE_AFTER.total_seconds(), _expire
        )

    @callback
    def _cancel_switch_unavailable_timer(self) -> None:
        if self._switch_unavailable_timer is not None:
            self._switch_unavailable_timer()
            self._switch_unavailable_timer = None

    @callback
    def _async_begin_first_reading_wait(self, _hass) -> None:
        """Start the clock on a heater that loaded with no reading."""
        if not self._awaiting_first_reading or self._first_reading_timer is not None:
            return
        self._first_reading_timer = async_call_later(
            self.hass,
            FIRST_READING_WITHIN.total_seconds(),
            self._async_first_reading_overdue,
        )

    @callback
    def _end_first_reading_wait(self) -> None:
        self._awaiting_first_reading = False
        if self._first_reading_timer is not None:
            self._first_reading_timer()
            self._first_reading_timer = None

    async def _async_first_reading_overdue(self, _now) -> None:
        """Still no reading since the heater loaded: by now that is a lost one."""
        self._first_reading_timer = None
        # Belt and braces, not covered: the first reading cancels this timer
        # before it can fire (_end_first_reading_wait).
        if not self._awaiting_first_reading:
            return
        _LOGGER.debug(
            "%s: no first reading within %d s of loading, treating it as lost",
            self.name,
            FIRST_READING_WITHIN.total_seconds(),
        )
        # The wait is over, so this word is not "still coming up": it is the
        # failsafe (_async_sensor_changed ends the wait before it reads it).
        self._awaiting_first_reading = False
        await self._async_sensor_changed(STATE_UNKNOWN, dt_util.utcnow(), {})

    @callback
    def _end_failsafe_warning(self) -> None:
        if self._failsafe_warn_timer is not None:
            self._failsafe_warn_timer()
            self._failsafe_warn_timer = None
        self._failsafe_warned = False

    @callback
    def _end_outage_watch(self, what: str) -> None:
        attr = "_sensor_outage_timer" if what == "sensor" else "_switch_outage_timer"
        if (timer := getattr(self, attr)) is not None:
            timer()
            setattr(self, attr, None)
        if self.hass is not None:
            self._clear_issue(
                ISSUE_TEMPERATURE_SENSOR if what == "sensor" else ISSUE_SWITCH
            )

    # --- a reading that has stopped moving (reading_health.py) ---------------

    def _meter_watts(self) -> float | None:
        """The configured meter in watts; None with no meter or no reading."""
        if self._power_sensor is None:
            return None
        state = self.hass.states.get(self._power_sensor)
        value = finite(state.state) if state is not None else None
        if value is None:
            return None
        return to_watts(value, state.attributes.get("unit_of_measurement"))

    def _heated_now(self) -> bool:
        """Whether the tank is being heated, as far as this heater can tell.

        The relay reads on, and one of two things says the element is really
        heating. Either the tank is too cold for a mechanical thermostat to be
        open (Element Fault's own region, Celsius only: the constants are in
        Celsius and the reading is not converted), or the meter shows the
        draw. The cold region comes first and needs no meter: down there a
        closed relay heats or is broken, and stopping is right for both. The
        meter only ever adds: it reaches the readings above that region, where
        a tank at its thermostat's cutout sits still with the relay closed
        (seen: 37 minutes at 64 C), and it cannot take the cold region's
        answer away, so a meter that reads nothing by mistake hides nothing.

        This is the one place the meter decides anything, and all it can
        decide is that heat stops. See CLAUDE.md, "power_sensor and eco_gated
        are a contract".
        """
        if self._current_temperature is None or not self._element_reads_on():
            return False
        if (
            self._target_temperature is not None
            and celsius_system(self.hass)
            and below_any_cutout(self._current_temperature, self._target_temperature)
        ):
            return True
        watts = self._meter_watts()
        return watts is not None and watts >= DRAW_W

    @callback
    def _refresh_heating_watch(self, restarted: bool = False) -> None:
        """Tell the watch whether the tank is being heated, and time its limit.

        Called wherever an input of _heated_now can change: a reading, the
        heater switch, the meter, the target. It does nothing unless the
        answer changed (a meter reports every few seconds), or the count
        itself was started again (`restarted`).
        """
        if self.hass is None:
            return
        heated = self._heated_now()
        if heated == self._heated and not restarted:
            return
        self._heated = heated
        now = dt_util.utcnow()
        self._heating_watch.heating(now, heated)
        if self._stale_reading_timer is not None:
            self._stale_reading_timer()
            self._stale_reading_timer = None
        due = self._heating_watch.due_in(now)
        if due is not None:
            self._stale_reading_timer = async_call_later(
                self.hass, due.total_seconds(), self._async_reading_overdue
            )

    @callback
    def _async_meter_changed(self, _event) -> None:
        """The meter reported. Evidence for the watch only: no control pass.

        Since 4.7.0 it also teaches the element's draw (_learn_element_draw),
        which the surplus fit compares with the spare power.
        """
        self._refresh_heating_watch()
        self._learn_element_draw()
        self._note_surplus_heat()

    async def _async_reading_overdue(self, _now) -> None:
        """Heated for STALE_READING_AFTER and the reading has not moved."""
        self._stale_reading_timer = None
        now = dt_util.utcnow()
        # Not run out after all: time it again. One of two guards for a
        # reading that moved, and each alone is enough (see CLAUDE.md, "Record
        # coverage honestly"): _async_sensor_changed re-times the limit when a
        # reading moves, so the timer that fires is normally the right one,
        # and if it did not, this would. Removing either passes the suite;
        # removing both fails test_a_reading_that_moves_is_a_live_sensor.
        # The "no reading" half is not covered: a reading lost a moment ago
        # stops the count at the end of its own handler, after the control
        # pass it awaits, and a timer firing inside that await must not turn
        # an ordinary lost reading into a hold that only a move can end.
        if not self._heating_watch.overdue(now) or self._current_temperature is None:
            self._refresh_heating_watch(restarted=True)
            return
        stuck = self._heating_watch.baseline
        _LOGGER.warning(
            "%s: the reading from %s has stayed at %s through %d minutes of "
            "heating; treating it as lost and holding heater %s off",
            self.name,
            self.sensor_entity_id,
            stuck,
            STALE_READING_AFTER.total_seconds() // 60,
            self.heater_entity_id,
        )
        self._hold_stale_reading(stuck)
        await self._async_control_heating()
        self.async_write_ha_state()

    @callback
    def _hold_stale_reading(self, value: float) -> None:
        """Hold the failsafe on a reading that has stopped moving.

        The same failsafe as a lost reading (_temperature_lost, enforced in
        the control pass), with one difference: the next number does not end
        it, only a number that has moved from `value` does
        (_async_sensor_changed), or a person asking for heat
        (_retry_stale_reading). Safe to call again: a restart that finds the
        sensor still on the same number comes through here too.

        The lost-reading warning and the "sensor unavailable" repair are not
        started: the sensor is not unavailable, and this has its own repair,
        raised at once because the count that leads here was the wait.
        """
        self._stale_temperature = value
        self._current_temperature = None
        self._temperature_lost = True
        if self._stale_reading_timer is not None:
            self._stale_reading_timer()
            self._stale_reading_timer = None
        self._raise_issue(
            ISSUE_TEMPERATURE_STALE,
            entity_id=str(self.sensor_entity_id),
            value=f"{value:g}",
            minutes=str(int(STALE_READING_AFTER.total_seconds() // 60)),
        )

    @callback
    def _release_stale_reading(self, why: str) -> None:
        """Stop holding the reading as stale. The caller supplies the reading."""
        if self._stale_temperature is None:
            return
        _LOGGER.info(
            "%s: the reading from %s is no longer held as stale (%s)",
            self.name,
            self.sensor_entity_id,
            why,
        )
        self._stale_temperature = None
        self._clear_issue(ISSUE_TEMPERATURE_STALE)

    @callback
    def _retry_stale_reading(self, source: str) -> None:
        """A person asked for heat: judge the sensor again from the start.

        Without this the failsafe could hold for ever. It keeps the element
        off, a tank that is not heated and sits at room temperature may not
        move half a degree for days, and a restart restores the hold. So the
        owner who has changed the battery, or reset a breaker that made a dead
        element look like a dead sensor, could not get heat back. A person
        choosing a heating mode gets the sensor's present number taken at its
        word again and the count started from zero: if the tank is then
        heated for STALE_READING_AFTER and the number still has not moved, the
        failsafe is back. Only a person: nothing restored, timed or carried
        comes through here, so it cannot switch an element on at a restart.
        """
        if self._stale_temperature is None:
            return
        stuck = self._stale_temperature
        self._release_stale_reading(f"a person asked for heat: {source}")
        now = dt_util.utcnow()
        if self._awaiting_first_reading:
            # A restart, and the sensor has not spoken yet: nothing to take at
            # its word. The first reading is now an ordinary one.
            self._heating_watch.restart(now, None)
            return
        state = self.hass.states.get(self.sensor_entity_id)
        reading = finite(state.state) if state is not None else None
        if reading is not None:
            # The number it was stuck on, not the entity's raw state: that is
            # the last one the spike filter let through. A wild value the
            # filter is still holding (75 on a tank at 40, a reviewer's repro)
            # was taken at its word here, and the heat just asked for refused.
            # A real move would have ended the hold already.
            reading = stuck
        self._heating_watch.restart(now, reading)
        if reading is None:
            # The sensor says nothing at all now: an ordinary lost reading,
            # held already, with the clocks a lost reading has.
            self._start_failsafe_warning()
            self._start_outage_watch("sensor")
            return
        self._current_temperature = reading
        self._temperature_lost = False

    async def _async_sensor_changed(self, value, _when, _attributes):
        """Handle a temperature reading that survived the spike filter."""
        # Anything that is not a finite number is a missing reading. The
        # tracking helper already delivers such states as unknown; this does
        # not rely on it, because the other answer to a value it cannot use
        # was to return and leave the element as it was.
        reading = finite(value)
        if reading is None and self._awaiting_first_reading:
            # Still "not yet" (FIRST_READING_WITHIN), not the failsafe. A
            # sensor that has given this heater no reading since it loaded and
            # now says unavailable or unknown is coming up, not failing: on a
            # start its entity appears unavailable, turns unknown once its
            # device answers, and only then has a number. Taking those words as
            # a lost reading depended on whose integration loaded first (they
            # reach this method only as changes), so the same restart either
            # waited or switched a heating element off and, a minute later, on
            # again. The wait bounds this exactly as it bounds silence: its
            # timer is neither ended nor restarted here, and when it runs out
            # the reading is lost. Nothing has changed, so no control pass.
            self._debug_log(
                "sensor has no reading yet (%s): still waiting for the first one",
                value,
            )
            return
        # The first reading, or the end of the wait for it.
        self._end_first_reading_wait()
        if self._stale_temperature is not None and reading is not None:
            if not moved(reading, self._stale_temperature, STALE_READING_BAND):
                # The same number again: the bridge replaying what it has
                # cached (after a restart of its own, or of Home Assistant),
                # or the entity back from unavailable with nothing new. A
                # number that has not moved ends nothing. If a detour through
                # unavailable started the lost-reading clocks, they stop: the
                # sensor is back, and what is wrong with it has its own repair.
                self._end_failsafe_warning()
                self._end_outage_watch("sensor")
                self._hold_stale_reading(self._stale_temperature)
                await self._async_control_heating()
                self.async_write_ha_state()
                return
            self._release_stale_reading(f"it moved to {reading:g}")
        reading_moved = False
        if reading is None:
            # Failsafe. The control pass at the end of this method switches
            # the element off and holds it off for as long as the reading is
            # missing (see _async_control_heating). Turning it off here alone
            # was not enough: in PERFORMANCE that same pass switched it straight
            # back on, and an OFF deferred by min_on_duration was retried
            # through a pass that skipped control for want of a temperature.
            if not self._temperature_lost:
                # Once per outage: it used to warn on every unavailable or
                # unknown report, which a flapping sensor repeats for hours.
                # And only once the outage has lasted: see FAILSAFE_WARN_AFTER.
                _LOGGER.debug(
                    "%s: no temperature information, entering Failsafe, "
                    "turning off heater %s",
                    self.name,
                    self.heater_entity_id,
                )
                self._start_failsafe_warning()
                self._start_outage_watch("sensor")
            self._current_temperature = None
            self._temperature_lost = True
        else:
            self._current_temperature = reading
            if self._temperature_lost:
                # Only worth an INFO line when the entry was worth a WARNING.
                _LOGGER.log(
                    logging.INFO if self._failsafe_warned else logging.DEBUG,
                    "%s: temperature reading is back, leaving Failsafe",
                    self.name,
                )
                self._end_failsafe_warning()
                self._end_outage_watch("sensor")
            self._temperature_lost = False
            # A missing reading is not passed on: it neither moves the count
            # nor clears what it is measured from (reading_health.py).
            reading_moved = self._heating_watch.reading(dt_util.utcnow(), reading)

        _LOGGER.debug(
            "%s: sensor changed -> current_temperature=%s, target=%s, cold_tolerance=%s, hot_tolerance=%s",
            self.name,
            self._current_temperature,
            self._target_temperature,
            self._cold_tolerance,
            self._hot_tolerance,
        )
        self._debug_log(
            "sensor update: temp_sensor_entity=%s, current_temperature=%.1f, target=%.1f, mode=%s",
            self.sensor_entity_id,
            self._current_temperature if self._current_temperature is not None else 0,
            self._target_temperature if self._target_temperature is not None else 0,
            self._current_operation,
        )

        await self._async_control_heating()
        self._refresh_heating_watch(restarted=reading_moved)

    @callback
    def _async_switch_changed(self, event):
        """Handle heater switch state changes."""
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        _LOGGER.debug("New switch state = %s", new_state)
        if new_state is None or new_state.state != STATE_UNAVAILABLE:
            self._relay_last_on = new_state is not None and new_state.state == STATE_ON
        if new_state is None or new_state.state != STATE_ON:
            # wh-12: spend an open ride the moment the relay reads off
            # (unavailable is not off: _element_on_or_away).
            # The control pass reads the inputs too, which is what keeps a ride
            # from starting heat; this keeps a utility hold from being carried
            # across an OFF no control pass followed (our own echo starts none),
            # so a utility back from a dropout counts from its return (fifth
            # review).
            self._eco_holds_refresh()
        if new_state is None or new_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            if new_state is None:
                # Removed, not dropped: nothing will bring it back.
                self._cancel_switch_unavailable_timer()
                self._attr_available = False
            else:
                self._start_switch_unavailable_timer()
            self._start_outage_watch("switch")
        else:
            self._cancel_switch_unavailable_timer()
            self._attr_available = True
            self._end_outage_watch("switch")
            _LOGGER.debug("%s became Available", self.name)
            self._debug_log(
                "switch changed: new_state=%s, last_commanded=%s, mode=%s",
                new_state.state,
                self._last_commanded_switch_state,
                self._current_operation,
            )

            now = dt_util.utcnow()
            state_changed = old_state is not None and old_state.state != new_state.state
            # A device coming back from unavailable is reporting the state it
            # already had -- see the override chain below.
            returned_from_unavailable = old_state is None or old_state.state in (
                STATE_UNAVAILABLE,
                STATE_UNKNOWN,
            )
            # Only a real flip restarts the min on/off clock. An attribute-only
            # update (rssi, power) arrives here too, and stamping it pushed a
            # held OFF back by the full min_on_duration on every update: a
            # switch that reports attributes faster than that never turned off.
            # A reappearance is not a flip either; stamping it would delay the
            # reconcile pass it triggers below.
            if state_changed and not returned_from_unavailable:
                self._last_switch_change_time = now
            # Manual and externally driven flips energise the same inverter
            # whether or not the fleet ever admitted them.
            if new_state.state == STATE_ON:
                self._fleet.note_switch_on(self._entry_id, now)
            else:
                self._fleet.note_switch_off(self._entry_id)
                # An element that is off heats on nothing, the surplus included.
                self._end_surplus_run(now)
                self._fleet.release_surplus(self._entry_id, now)
            had_pending = self._pending_switch_state is not None

            # If we have no record of what we last commanded, seed from old_state so we
            # can still detect the current manual flip as an override.
            if self._last_commanded_switch_state is None and old_state is not None and old_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                self._last_commanded_switch_state = old_state.state

            # A real switch state change supersedes any delayed action that was queued.
            if state_changed and self._cooldown_timer is not None:
                self._cooldown_timer()
                self._cooldown_timer = None
                self._debug_log(
                    "cooldown timer canceled due to switch state change: %s -> %s",
                    old_state.state,
                    new_state.state,
                )

            # A device coming back from unavailable is reporting the state it
            # already had -- it is not a person acting on the switch. Treating
            # it as one let a Wi-Fi blip promote ELECTRIC to PERFORMANCE (the
            # "they flipped it on even though electric would idle, so they want
            # heat now" rule) and run a multi-kW element to the tank's
            # mechanical cutout. Observed 2026-09-06 and 2026-09-08: eleven
            # dropouts, two runaways to 63.7 C and 64.4 C against a 45 C target.
            #
            # This is the same exclusion the baseline-seeding line above already
            # applies; it simply was never applied to the override branches.
            # A genuine flip still arrives as a real off -> on transition.
            # (returned_from_unavailable is computed at the top of this branch.)

            if self._startup_grace_active and state_changed:
                # A device reconnecting after a restart can replay states: on
                # 2026-10-02 a relay reported on then off within 250 ms, with no
                # command behind either, and the ON started a 3-hour manual eco
                # pause. Nothing during startup can be told apart from that, so
                # nothing during startup is a person. The control loop re-asserts
                # what the switch should be; after the window, flips count again.
                self._debug_log(
                    "switch changed to %s during startup grace; not treating as manual intent",
                    new_state.state,
                )
                self.hass.async_create_task(self._async_control_heating())
            elif (
                state_changed
                and (current := self.hass.states.get(self.heater_entity_id)) is not None
                and current.state != new_state.state
            ):
                # Stale: a later state has already landed, so this event no
                # longer describes the switch. Judging it against a command
                # baseline that has moved on is how our own turn_off echo, or
                # a reconnect replay, gets read as a person -- and, with a fast
                # enough switch, how override and control chase each other.
                self._debug_log(
                    "switch event %s is stale (switch now %s); not treating as manual intent",
                    new_state.state,
                    current.state,
                )
            elif state_changed and self._consume_own_echo(new_state.state):
                # Our own command reporting back. It is not a person even when
                # the intent has moved on while it was in flight: turn off then
                # straight back to electric, and the OFF lands after the
                # baseline is ON again. Read against the baseline, that echo
                # was a "manual OFF" -- the tank went off with a 3-hour pause,
                # against the person's last choice. Re-assert the intent.
                self._debug_log("switch reported %s: our own command", new_state.state)
                if new_state.state != self._last_commanded_switch_state:
                    self.hass.async_create_task(self._async_control_heating())
            elif returned_from_unavailable:
                # Not a person -- but not proof the relay agrees with us
                # either. A command sent while the switch was unavailable is
                # dropped (Home Assistant skips unavailable entities), and a
                # relay can come back in either state. Left alone, a relay that
                # reappeared ON stayed ON through a load shed, or with Smart Eco
                # parking the tank, until the next temperature reading -- which
                # an idle tank may not send for half an hour. Re-run control so
                # the switch is put back where the intent says, the same way
                # the own-echo branch above re-asserts it.
                self._debug_log(
                    "switch reappeared as %s after %s; not treating as manual intent, re-asserting control",
                    new_state.state,
                    "no previous state" if old_state is None else old_state.state,
                )
                self.hass.async_create_task(self._async_control_heating())
            elif (
                # A person flips the switch; an attribute-only update (rssi,
                # power) does not. Without this, a switch that publishes
                # attributes while an OFF is held back by min_on_duration --
                # baseline already OFF, relay still ON -- was read as a manual
                # ON: a Smart Eco pause and a tank that kept heating.
                state_changed
                and self._last_commanded_switch_state is not None
                and new_state.state != self._last_commanded_switch_state
            ):
                _LOGGER.debug("Manual switch override detected: %s", new_state.state)
                self.hass.async_create_task(
                    self._async_handle_manual_switch_override(new_state.state)
                )
            elif had_pending and state_changed:
                # If a delayed ON was pending and user flips back to OFF, honor OFF explicitly.
                if self._pending_switch_state == STATE_ON and new_state.state == STATE_OFF:
                    _LOGGER.debug(
                        "Manual OFF detected while delayed ON was pending; forcing OFF mode",
                    )
                    self._debug_log(
                        "manual OFF superseded delayed ON intent -> forcing OFF mode",
                    )
                    self.hass.async_create_task(
                        self._async_handle_manual_switch_override(new_state.state)
                    )
                else:
                    _LOGGER.debug(
                        "Manual switch override detected from pending action: %s",
                        new_state.state,
                    )
                    self.hass.async_create_task(
                        self._async_handle_manual_switch_override(new_state.state)
                    )

            if state_changed:
                self._pending_switch_state = None

        if self._surplus_active:
            # A run begins at the relay really switching on, outside the
            # startup grace (where relays replay states with no command
            # behind them). Any other switch event only clears the stamp.
            self._note_boost_heating(
                dt_util.utcnow(),
                came_on=(
                    not self._startup_grace_active
                    and old_state is not None
                    and old_state.state == STATE_OFF
                    and new_state is not None
                    and new_state.state == STATE_ON
                ),
            )
        self._sync_surplus_claim()
        self._refresh_heating_watch()
        self._debug_log_hvac_action("switch state update")
        self._update_smart_eco_state()
        self.async_write_ha_state()

    def _consume_own_echo(self, state: str) -> bool:
        """Match a reported state to the oldest command of ours awaiting it."""
        cutoff = dt_util.utcnow() - OWN_ECHO_WINDOW
        self._commands_in_flight = [
            (s, at) for s, at in self._commands_in_flight if at >= cutoff
        ]
        for index, (sent, _at) in enumerate(self._commands_in_flight):
            if sent == state:
                del self._commands_in_flight[index]
                return True
        return False

    async def _async_handle_manual_switch_override(self, new_switch_state: str) -> None:
        """Translate manual switch actions into operation mode intent."""
        self._debug_log("=== manual override detected: new_state=%s, current_mode=%s ===", new_switch_state, self._current_operation)

        # Keep the command baseline aligned with the observed physical switch state.
        # Without this, a manual ON path that does not remap mode can leave a stale
        # baseline (e.g. still OFF), causing subsequent manual OFF events to be ignored.
        self._last_commanded_switch_state = new_switch_state
        # The human has taken over, so any fleet hold we were advertising is no
        # longer what is deciding this heater's state.
        self._fleet_hold_reason = None
        await self._async_pause_smart_eco_for_manual_override(
            "manual_on" if new_switch_state == STATE_ON else "manual_off",
            source="manual_switch",
        )

        if new_switch_state == STATE_ON:
            self._clear_load_shed("physical switch")
            if self._current_operation == STATE_OFF:
                # Manual ON from OFF: use threshold-aware remap.
                if self._electric_mode_wants_heating():
                    self._log_debug_decision(
                        "manual switch ON from OFF -> ELECTRIC (current=%.1f <= target-cold=%.1f)",
                        self._current_temperature,
                        self._target_temperature - self._cold_tolerance,
                    )
                    await self.async_set_operation_mode(STATE_ELECTRIC)
                else:
                    lower_threshold = None
                    if self._target_temperature is not None:
                        lower_threshold = self._target_temperature - self._cold_tolerance
                    self._log_debug_decision(
                        "manual switch ON from OFF -> PERFORMANCE (current=%s > target-cold=%s, forcing heat)",
                        self._current_temperature,
                        lower_threshold,
                    )
                    await self.async_set_operation_mode(STATE_PERFORMANCE)
                    self._start_manual_performance_bound()
            elif self._current_operation == STATE_ELECTRIC:
                # Manual ON while electric would stay idle means user wants immediate heat.
                if not self._electric_mode_wants_heating():
                    self._log_debug_decision(
                        "manual switch ON from ELECTRIC -> PERFORMANCE (electric idle at current=%s, target-cold=%s)",
                        self._current_temperature,
                        None
                        if self._target_temperature is None
                        else self._target_temperature - self._cold_tolerance,
                    )
                    await self.async_set_operation_mode(STATE_PERFORMANCE)
                    self._start_manual_performance_bound()
                else:
                    self._log_debug_decision(
                        "manual switch ON while ELECTRIC already requests heat (rare mismatch path; current=%s <= target-cold=%s); no mode remap needed",
                        self._current_temperature,
                        self._target_temperature - self._cold_tolerance,
                    )
            else:
                # Performance: no mode to remap, and so no control pass from
                # one. Without this pass the failsafe was not asked, and a
                # flip at the wall kept an element on with no reading of the
                # tank until some other event came.
                self._log_debug_decision(
                    "manual switch ON while mode=%s; no mode remap needed",
                    self._current_operation,
                )
                await self._async_control_heating()
            return

        if new_switch_state == STATE_OFF:
            self._log_debug_decision(
                "manual switch OFF in %s -> OFF (hard manual intent, bypass eco remap)",
                self._current_operation,
            )
            await self.async_set_operation_mode(STATE_OFF)

    def _start_manual_performance_bound(self) -> None:
        """Bound the performance run a wall-switch ON just promoted the tank to.

        A flip at the wall while electric would idle means heat now, hence the
        promotion. Nothing used to end it: performance holds the element on
        without reading the temperature, no Smart Eco pause or timer touches
        the operation mode, and the promotion was recorded as the heating mode
        the eco gate restores, so it came back after every park. One press of
        a button became an unbounded performance run, this integration's worst
        failure. Now it reverts to electric after
        smart_eco_manual_off_resume_hours, the length of the manual pause the
        same flip starts, and what the eco gate restores is electric.

        Not during a disinfection cycle: that performance is the cycle's, and
        so is smart_eco_last_heating_mode, which carries it across the eco gap.
        Writing electric there left a parked cycle restored as electric, which
        stops at target and cannot bank a hold.
        """
        if self._disinfecting:
            return
        self._manual_performance_until = dt_util.utcnow() + timedelta(
            hours=self._smart_eco_manual_off_resume_hours
        )
        self._smart_eco_last_heating_mode = STATE_ELECTRIC
        self._runtime["smart_eco_last_heating_mode"] = STATE_ELECTRIC
        self._arm_manual_performance_timer()
        self._debug_log(
            "wall-switch performance run bounded until %s",
            self._manual_performance_until.isoformat(),
        )
        self.async_write_ha_state()

    def _arm_manual_performance_timer(self) -> None:
        """Schedule the end of a wall-switch performance run at its deadline."""
        if self._manual_performance_timer is not None:
            self._manual_performance_timer()
        self._manual_performance_timer = async_track_point_in_utc_time(
            self.hass,
            self._async_manual_performance_due,
            self._manual_performance_until,
        )

    def _clear_manual_performance_bound(self) -> None:
        """Forget a wall-switch performance run's deadline and its timer."""
        if self._manual_performance_timer is not None:
            self._manual_performance_timer()
        self._manual_performance_timer = None
        self._manual_performance_until = None

    async def _async_manual_performance_due(self, _now) -> None:
        """The deadline passed: end the run whatever the clock reads now."""
        self._manual_performance_timer = None
        self._end_manual_performance(expired=True)
        await self._async_control_heating()

    def _end_manual_performance(self, expired: bool = False) -> None:
        """End a wall-switch performance run that is over.

        Run at the top of every control pass, before any branch can return, as
        the other bounds are. A run that already ended another way (a person
        set a mode, the eco gate parked the tank) or that a disinfection cycle
        now owns just loses its deadline: the cycle's performance is the
        cycle's to end.
        """
        until = self._manual_performance_until
        if until is None:
            return
        if self._disinfecting or self._current_operation != STATE_PERFORMANCE:
            self._clear_manual_performance_bound()
            return
        if not expired and dt_util.utcnow() < until:
            return
        _LOGGER.info(
            "%s: performance from the wall switch ended after %s h; back to electric",
            self.name,
            self._smart_eco_manual_off_resume_hours,
        )
        self._clear_manual_performance_bound()
        self._current_operation = STATE_ELECTRIC

    def _electric_mode_wants_heating(self) -> bool:
        """Return whether ELECTRIC mode would currently request heat."""
        if self._current_temperature is None or self._target_temperature is None:
            return False

        # The boost target here is for consistency, not covered: it only moves
        # the Smart Eco state label and the manual-on idle check.
        return self._current_temperature <= (
            self._effective_target_temperature() - self._cold_tolerance
        )

    def _debug_log(self, message: str, *args) -> None:
        """Log debug diagnostics when debug mode is enabled."""
        if not self._debug_logging:
            return
        _LOGGER.debug("%s [debug]: " + message, self.name, *args)

    def _debug_log_hvac_action(self, source: str) -> None:
        """Log hvac action transitions when debug mode is enabled."""
        if not self._debug_logging:
            return
        action = self.hvac_action
        if action == self._last_debug_hvac_action:
            return
        self._debug_log(
            "hvac_action changed: %s -> %s (%s)",
            self._last_debug_hvac_action,
            action,
            source,
        )
        self._last_debug_hvac_action = action

    def _log_debug_decision(self, message: str, *args) -> None:
        """Log manual override decision details when debug mode is enabled."""
        self._debug_log(message, *args)

    async def _async_control_heating(self):
        """Check if we need to turn heating on or off."""
        # wh-12: while a ride-through is open the eco condition is read again
        # here, so "a ride never starts heat" holds by construction: the cached
        # condition went stale at a relay flip four review rounds in a row.
        # Not pinned: the spend in `_async_switch_changed` covers every repro
        # the reviews found, and removing this call leaves the suite green.
        # Kept as the guarantee that does not depend on which events arrive.
        self._eco_holds_refresh()
        _LOGGER.debug(
            "%s: control_heating start -> operation=%s, current_temperature=%s, target=%s, cold_tolerance=%s, hot_tolerance=%s",
            self.name,
            self._current_operation,
            self._current_temperature,
            self._target_temperature,
            self._cold_tolerance,
            self._hot_tolerance,
        )
        _LOGGER.debug("%s: debug_logging flag is: %s", self.name, self._debug_logging)
        self._debug_log(
            "=== control_heating entry: mode=%s, current_temp=%s, target=%s, smart_eco_mode=%s, pause_reason=%s, eco_condition_met=%s ===",
            self._current_operation,
            self._current_temperature,
            self._target_temperature,
            self._smart_eco_mode,
            self._smart_eco_pause_reason,
            self._eco_condition_met,
        )

        # A meter that reads steadily reports once, at the switch-on, inside the
        # settle; the draw is then read here, on a later pass. Reads only.
        self._learn_element_draw()
        self._note_surplus_heat()
        # Checked before the load-shed return below, so a tank held down by the
        # balancer for days still abandons a hopeless cycle rather than keeping
        # the request standing forever with nobody told.
        self._check_disinfection_give_up()
        # Before any early return below: the OFF and PERFORMANCE branches both
        # return, and a bound that only runs when control happens to reach the
        # bottom is not a bound.
        self._async_check_off_until_target()
        self._end_manual_performance()

        # Load shedding outranks everything, including Smart Eco's Always ON
        # policy: it protects the supply, it is not a user preference. It is
        # checked before the Smart Eco block precisely so that the "eco allows
        # heating -> restore heating mode" branch below cannot undo a shed.
        # The operation mode is left untouched, so whatever the user asked for
        # is still there when the shed is released.
        if self._load_shed:
            self._debug_log(
                "decision: load shed active -> switch OFF (mode %s and eco policy preserved)",
                self._current_operation,
            )
            await self._async_heater_turn_off(force=True)
            self._debug_log_hvac_action("load shed")
            self._update_smart_eco_state()
            self.async_write_ha_state()
            return

        smart_eco_active = self._is_smart_eco_enforcing()

        if (
            self._disinfecting
            and self._current_operation == STATE_ELECTRIC
            and not self._startup_grace_active
        ):
            # A cycle that began inside a start's grace and waits for eco left
            # the restored mode alone (_async_evaluate_disinfection); this is
            # where it takes PERFORMANCE, and the gate below judges it. Here
            # and not once at the grace's end: a reload inside the grace drops
            # that timer, the reloaded heater gets no grace, and the cycle sat
            # at electric, heating to the normal target and banking no hold,
            # until the 3-day give-up (a reviewer's repro). No other path
            # leaves a cycle at electric: a person's electric ends the cycle,
            # and a wall-switch run writes nothing during one.
            self._debug_log("disinfection: a deferred cycle takes performance")
            self._current_operation = STATE_PERFORMANCE

        # Smart Eco parks the mode at OFF while it blocks, and only its own
        # restore branch below ever lifts that. Turn Smart Eco off at that
        # moment -- or restart into it -- and the branch never runs, leaving a
        # disinfecting tank stuck OFF until the give-up bound. Scoped to an
        # active cycle on purpose: a tank OFF for any other reason may well be
        # OFF because a person wants it that way, and guessing there would
        # energise an element nobody asked for.
        if (
            self._disinfecting
            and not smart_eco_active
            and self._current_operation == STATE_OFF
        ):
            self._debug_log("disinfection: reclaiming a tank left parked at OFF")
            self._current_operation = STATE_PERFORMANCE

        if (
            self._smart_eco_mode == SMART_ECO_MODE_OFF_UNTIL_TARGET
            and self._off_until_target_reclaim
            and self._current_operation == STATE_OFF
        ):
            # Same reclaim, same reason. Eco parks the mode at OFF while it
            # blocks and only its own restore branch lifts that -- a branch this
            # mode deliberately skips. Without this, choosing "off until target
            # reached" on a tank eco had already parked would leave it sitting
            # off, the exact opposite of what was asked for.
            #
            # Gated and ONE-SHOT, for the reason the sibling block above gives:
            # an unscoped version cannot tell the gate's OFF from a person's, so
            # it would energise a tank somebody switched off, and -- worse --
            # reverse every later turn_off for as long as the bypass lasts,
            # making OFF unreachable. It resumes _smart_eco_last_heating_mode,
            # which can be PERFORMANCE; that is deliberate parity with the eco
            # restore branch below, and safe only because this fires once, in
            # the same breath as the mode change, on a tank the gate had parked.
            resumed = self._smart_eco_last_heating_mode
            if resumed not in (STATE_ELECTRIC, STATE_PERFORMANCE):
                resumed = STATE_ELECTRIC
            self._debug_log("off-until-target: reclaiming a tank parked at OFF")
            self._current_operation = resumed
            self._off_until_target_reclaim = False
        if smart_eco_active and self._startup_grace_active and not self._eco_condition_met:
            # Neither park nor restore: the mode restored from before the
            # restart stands, and an element that is on controls to target as it
            # did then. One that is off waits (`_start_waits_for_grace`). A true
            # condition is trusted at once -- only a false one is suspect.
            self._debug_log("decision: startup grace, eco condition not yet trusted -> keeping %s", self._current_operation)
        elif smart_eco_active:
            if not self._eco_condition_met:
                if self._current_operation != STATE_OFF:
                    self._debug_log("decision: smart eco blocks heating -> setting operation mode OFF")
                    self._current_operation = STATE_OFF
                # A wall-switch performance run parked here is over: the
                # restore below brings electric back. Drop its deadline now
                # rather than publish one for a tank that is off.
                self._clear_manual_performance_bound()
                await self._async_heater_turn_off()
                self._update_smart_eco_state()
                self._debug_log_hvac_action("smart eco blocked")
                self.async_write_ha_state()
                return

            if self._current_operation == STATE_OFF:
                desired_heating_mode = self._smart_eco_last_heating_mode
                if desired_heating_mode not in (STATE_ELECTRIC, STATE_PERFORMANCE):
                    desired_heating_mode = STATE_ELECTRIC
                self._debug_log(
                    "decision: smart eco allows heating -> restoring heating mode %s",
                    desired_heating_mode,
                )
                self._current_operation = desired_heating_mode

        # If the water heater mode is explicitly OFF (and Smart Eco did not restore a heating mode),
        # ensure underlying switch is off.
        if self._current_operation == STATE_OFF:
            _LOGGER.debug("%s: operation is OFF, turning underlying switch off", self.name)
            self._debug_log("decision: mode OFF -> switch OFF")
            await self._async_heater_turn_off()
            self._debug_log_hvac_action("mode OFF")
            self._update_smart_eco_state()
            self.async_write_ha_state()
            return

        # Failsafe: the sensor reported it has no reading, so no heat until it
        # has one again. Held here, in the control pass, rather than only where
        # the sensor reports, because every retry and reconcile comes back
        # through this pass: PERFORMANCE needs no temperature to decide and
        # switched the element straight back on, and an OFF deferred by
        # min_on_duration was retried through the missing-temperature skip
        # below and never sent. Forced past min_on_duration for the same reason
        # a shed is. A disinfection cycle cannot bank its hold without a
        # reading either; its give-up bound, checked at the top, still runs.
        if self._temperature_lost:
            _LOGGER.debug("%s: temperature reading lost, holding the heater off", self.name)
            self._debug_log("decision: temperature reading lost -> switch OFF (failsafe)")
            await self._async_heater_turn_off(force=True)
            self._debug_log_hvac_action("failsafe: no temperature")
            self._update_smart_eco_state()
            self.async_write_ha_state()
            return

        # Logic for PERFORMANCE: Heat continuously while not blocked by Smart Eco.
        if self._current_operation == STATE_PERFORMANCE:
            if self._current_temperature is None:
                # No reading yet (FIRST_READING_WITHIN). Performance needs no
                # temperature to decide, but heat started now would be heat
                # with no reading behind it, stopped again when the wait ends.
                # An element already on is left alone until the sensor speaks
                # or the wait is over, like the electric skip below.
                self._debug_log("decision: PERFORMANCE with no reading yet -> no change")
                self._debug_log_hvac_action("performance: no reading yet")
                self._update_smart_eco_state()
                self.async_write_ha_state()
                return
            _LOGGER.debug("%s: operation is PERFORMANCE, turning ON", self.name)
            self._debug_log("decision: mode PERFORMANCE -> switch ON")
            await self._async_heater_turn_on()
            self._debug_log_hvac_action("mode PERFORMANCE")
            self._update_smart_eco_state()
            self.async_write_ha_state()
            return

        # No reading yet (setup runs control before the sensor is read, and a
        # restart may load the sensor's integration after this one), or no
        # target: just update state.
        if (
            self._current_temperature is None
            or self._target_temperature is None
        ):
            _LOGGER.debug("%s: missing temperature/target, skipping control", self.name)
            self._debug_log("decision: skip control due to missing temperature or target")
            self._debug_log_hvac_action("missing temperature/target")
            self.async_write_ha_state()
            return

        # Control heating based on tolerance
        # Logic: Turn ON if temp <= target - cold_tolerance. Turn OFF if temp >= target + hot_tolerance.
        target = self._effective_target_temperature()
        lower_threshold = target - self._cold_tolerance
        # A boost stops AT its target (4.5.1), so the number the owner set is
        # the peak: with the hot tolerance on top, a 61 C boost ran to 64 C. The
        # cold tolerance still decides when it starts again.
        boosting = self._surplus_boost_active()
        if boosting:
            upper_threshold = target
        else:
            upper_threshold = target + self._hot_tolerance
        
        self._debug_log(
            "thresholds: current=%.1f, lower=%.1f (target-%.1f), upper=%.1f (target+%.1f)",
            self._current_temperature,
            lower_threshold,
            self._cold_tolerance,
            upper_threshold,
            self._hot_tolerance,
        )
        
        # With a cold tolerance of 0 both thresholds are the boost target, and
        # the turn-on test below would win at exactly that reading, so the boost
        # ran one reading past its target. During a boost the stop is tested
        # first. Outside one the order is unchanged: zero tolerances still ask
        # for heat at exactly the normal target.
        if boosting and self._current_temperature >= upper_threshold:
            _LOGGER.debug("%s: current >= boost target -> turning OFF", self.name)
            self._debug_log("decision: current %.1f >= boost target %.1f -> switch OFF", self._current_temperature, upper_threshold)
            await self._async_heater_turn_off()
        elif self._current_temperature <= lower_threshold and self._current_operation == STATE_ELECTRIC:
            _LOGGER.debug("%s: current <= (target - cold_tolerance) -> turning ON", self.name)
            self._debug_log("decision: current %.1f <= threshold %.1f (%.1f°C gap) -> switch ON", self._current_temperature, lower_threshold, lower_threshold - self._current_temperature)
            await self._async_heater_turn_on()
        elif self._current_temperature >= upper_threshold:
            _LOGGER.debug("%s: current >= (target + hot_tolerance) -> turning OFF", self.name)
            self._debug_log("decision: current %.1f >= threshold %.1f (%.1f°C gap) -> switch OFF", self._current_temperature, upper_threshold, self._current_temperature - upper_threshold)
            await self._async_heater_turn_off()
        else:
            # Else: stay in current state (hysteresis band)
            self._debug_log("decision: within hysteresis band [%.1f, %.1f], maintaining current state", lower_threshold, upper_threshold)

        self._debug_log_hvac_action("hysteresis control")
        if self._smart_eco_pause_reason == "manual_on_wait_idle":
            self._async_check_manual_on_resume()
        self._update_smart_eco_state()
        self.async_write_ha_state()

    @callback
    def _async_schedule_cooldown_retry(self, delay: float) -> None:
        """(Re)start the cooldown timer that retries a deferred command."""
        if self._cooldown_timer:
            self._cooldown_timer()
        self._cooldown_timer = async_call_later(
            self.hass, max(float(delay), 0.1), self._async_control_heating_callback
        )

    @callback
    def _async_fleet_unregister(self) -> None:
        """Leave the fleet, leaving its stagger anchor behind for a reload."""
        self._fleet.unregister(self._entry_id, dt_util.utcnow())

    async def _async_control_heating_callback(self, _now):
        """Callback for delayed control heating."""
        self._cooldown_timer = None
        self._pending_switch_state = None
        self._debug_log("cooldown timer fired: retrying control heating")
        await self._async_control_heating()

    async def _async_heater_turn_on(self):
        """Turn heater toggleable device on."""
        now = dt_util.utcnow()
        if self._last_switch_change_time:
            delta = now - self._last_switch_change_time
            if delta < self._min_off_duration:
                _LOGGER.debug("Cooldown active (min_off_duration), delaying turn_on")
                remaining = (self._min_off_duration - delta).total_seconds()
                self._pending_switch_state = STATE_ON
                # Mark intended switch target now so opposite manual toggles are treated as overrides.
                self._last_commanded_switch_state = STATE_ON
                self._debug_log(
                    "cooldown: ON blocked by min_off_duration (elapsed=%.1fs, required=%.1fs, remaining=%.1fs); retrying in %.1fs",
                    delta.total_seconds(),
                    self._min_off_duration.total_seconds(),
                    remaining,
                    remaining,
                )
                self._debug_log("cooldown timer started for turn_on retry (%.1fs)", remaining)
                self._async_schedule_cooldown_retry(remaining)
                return

            self._pending_switch_state = None

        heater = self.hass.states.get(self.heater_entity_id)
        if heater is not None and heater.state == STATE_ON:
            # Already drawing. Tell the fleet rather than asking it for
            # permission: the load is on the inverter regardless of what we
            # decide, and a sibling must be spaced against it. This also makes
            # the request below a free re-affirmation, so a running heater can
            # never be handed a stagger hold or a retry it cannot use.
            self._fleet.note_switch_on(self._entry_id, now)

        # Surplus fit, before the stagger: heat that depends on the surplus
        # starts only if this heater's draw fits what the surplus can carry,
        # one heater at a time (fleet.py). An element already on is not asked
        # about; it is counted where it is seen (_sync_surplus_claim).
        decision = ADMIT
        if self._start_waits_for_grace():
            # The grace's end runs control again; the retry is only a fallback.
            decision = FleetDecision(
                admitted=False,
                retry_after=STARTUP_GRACE.total_seconds(),
                # "surplus" at the front is what the state label goes by.
                reason=(
                    "surplus: sized once Home Assistant has settled"
                    if self._eco_condition_met
                    else "startup: no eco input allows heat yet"
                ),
            )
        elif (heater is None or heater.state != STATE_ON) and self._surplus_fit_applies():
            distance, extra = self._surplus_distance()
            # Asked again after a stagger hold, an admitted heater is let
            # through on its claim: what it was let in on is the reading of
            # its first admission, not of this retry.
            fresh = not self._fleet.holds_surplus(self._entry_id)
            reading = self._read_surplus_power()
            decision = self._fleet.request_surplus(
                self._entry_id,
                now,
                reading=reading,
                draw_w=self._element_draw_w,
                distance=distance,
                extra=extra,
                short=self._below_normal_target(),
            )
            if fresh and decision.admitted:
                # A start made room for by a boost that gave way is a probe
                # whatever the reading now says: if it fails, it waits twice as
                # long each time, so a surplus that cannot carry this heater
                # does not cycle the boosting one every half hour.
                self._surplus_trial = self._fleet.surplus_made_room(
                    self._entry_id
                ) or surplus_trial(reading, self._element_draw_w)
                self._surplus_admitted_at = now

        # Fleet-wide switch-on staggering. Several instances driven by one
        # shared eco template all reach this point in the same event-loop pass,
        # so this is the only place that can stop them stepping the inverter in
        # one go.
        if decision.admitted:
            decision = self._fleet.request_turn_on(self._entry_id, now)
        if not decision.admitted:
            self._fleet_hold_reason = decision.reason
            self._pending_switch_state = STATE_ON
            # Mark intended switch target now so opposite manual toggles are
            # treated as overrides, exactly as the cooldown path does.
            self._last_commanded_switch_state = STATE_ON
            _LOGGER.debug(
                "%s: fleet deferred turn_on (%s); retrying in %.1fs",
                self.name,
                decision.reason,
                decision.retry_after,
            )
            self._debug_log(
                "fleet: ON deferred -- %s; retrying in %.1fs",
                decision.reason,
                decision.retry_after,
            )
            self._async_schedule_cooldown_retry(decision.retry_after)
            # The label says a start is waiting on the fit.
            self._update_smart_eco_state()
            return

        was_held = self._fleet_hold_reason is not None
        self._fleet_hold_reason = None
        if was_held:
            self._update_smart_eco_state()
        self._last_commanded_switch_state = STATE_ON
        if heater is None or heater.state == STATE_ON:
            return

        # A new run: a later refused OFF is a new refusal, and warns.
        self._off_check_warned = False
        _LOGGER.debug("Turning on heater %s", self.heater_entity_id)
        self._debug_log("service call: turn_on entity_id=%s", self.heater_entity_id)
        self._last_switch_change_time = now
        data = {ATTR_ENTITY_ID: self.heater_entity_id}
        self._commands_in_flight.append((STATE_ON, now))
        await self.hass.services.async_call(
            HA_DOMAIN, SERVICE_TURN_ON, data, context=self._context
        )
        self._debug_log("service call completed: turn_on entity_id=%s", self.heater_entity_id)

    async def _async_heater_turn_off(self, force: bool = False):
        """Turn heater toggleable device off.

        ``force`` skips the min_on_duration hold. Load shedding uses it: that
        minimum exists to stop thermostat noise short-cycling the relay, and
        letting it delay a supply-protection action would hand the balancer a
        shed that silently has not happened yet.
        """
        now = dt_util.utcnow()
        if not force and self._last_switch_change_time:
            delta = now - self._last_switch_change_time
            if delta < self._min_on_duration:
                _LOGGER.debug("Cooldown active (min_on_duration), delaying turn_off")
                remaining = (self._min_on_duration - delta).total_seconds()
                self._pending_switch_state = STATE_OFF
                # Mark intended switch target now so opposite manual toggles are treated as overrides.
                self._last_commanded_switch_state = STATE_OFF
                self._debug_log(
                    "cooldown: OFF blocked by min_on_duration (elapsed=%.1fs, required=%.1fs, remaining=%.1fs); retrying in %.1fs",
                    delta.total_seconds(),
                    self._min_on_duration.total_seconds(),
                    remaining,
                    remaining,
                )
                self._debug_log("cooldown timer started for turn_off retry (%.1fs)", remaining)
                self._async_schedule_cooldown_retry(remaining)
                return

            self._pending_switch_state = None
        self._last_commanded_switch_state = STATE_OFF
        # A deferred ON is no longer outstanding once OFF is the settled
        # intent, so stop reporting a stagger hold for it. The element is no
        # longer believed to be drawing either -- but its anchor stays, since it
        # records when it last STARTED, which is what spacing is measured from.
        self._fleet_hold_reason = None
        self._fleet.note_switch_off(self._entry_id)
        # And it is no longer asking for, or heating on, the surplus.
        self._end_surplus_run(now)
        self._fleet.release_surplus(self._entry_id, now)
        heater = self.hass.states.get(self.heater_entity_id)
        if heater is None or heater.state == STATE_OFF:
            return

        _LOGGER.debug("Turning off heater %s", self.heater_entity_id)
        self._debug_log("service call: turn_off entity_id=%s", self.heater_entity_id)
        self._last_switch_change_time = now
        data = {ATTR_ENTITY_ID: self.heater_entity_id}
        self._commands_in_flight.append((STATE_OFF, now))
        await self.hass.services.async_call(
            HA_DOMAIN, SERVICE_TURN_OFF, data, context=self._context
        )
        self._debug_log("service call completed: turn_off entity_id=%s", self.heater_entity_id)
        self._arm_off_check()

    @callback
    def _arm_off_check(self) -> None:
        """Look once, OFF_CHECK_AFTER from now, that the OFF just sent took.

        The call above does not block, so a failure is only logged in a
        background task, and a relay that drops the command and keeps reading
        on sends no event. Every forced OFF (the failsafe, a shed, an eco park)
        relied on some later event to run control again, and when the tank
        sensor is the thing that went, none comes: the element ran on its own
        thermostat. The echo record expiring fires nothing either.
        """
        if self._removed:
            return
        if self._off_check_timer is not None:
            self._off_check_timer()
        self._off_check_timer = async_call_later(
            self.hass, OFF_CHECK_AFTER, self._async_off_check
        )

    async def _async_off_check(self, _now) -> None:
        """Run control again if the relay still reads on against an OFF.

        Only while OFF is still the intent: a person who switched it on at the
        wall since is an override, already handled. A relay that cannot be
        read is left to the return-from-unavailable path, which runs control.
        The control pass re-sends the OFF if it still wants one, and that send
        arms the next check, so a relay that keeps refusing is asked every
        OFF_CHECK_AFTER, never faster.
        """
        self._off_check_timer = None
        if (
            self.hass is None
            or self._removed
            or self._last_commanded_switch_state != STATE_OFF
        ):
            return
        heater = self.hass.states.get(self.heater_entity_id)
        if heater is None or heater.state != STATE_ON:
            self._off_check_warned = False
            return
        # Once per refusal: a switch that reads on for good (an MQTT switch
        # with no availability whose device died) is asked every 30 s, and
        # warned about once, until an OFF is seen to take.
        log = _LOGGER.debug if self._off_check_warned else _LOGGER.warning
        self._off_check_warned = True
        log(
            "%s: %s still reads on %d s after it was switched off; sending it again",
            self.name,
            self.heater_entity_id,
            int(OFF_CHECK_AFTER.total_seconds()),
        )
        await self._async_control_heating()
