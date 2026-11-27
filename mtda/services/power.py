# ---------------------------------------------------------------------------
# Power outlet service of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# Local imports
import mtda.constants as CONSTS
from mtda.exceptions import PowerError
from mtda.services import InstanceService
from mtda.state import Busy, Denied, Op, outlet_key, outlet_status

# attempts to switch an outlet (see "retries")
DEFAULT_RETRIES = 3


def load_retries(parser, section):
    """The "retries" setting of section (at least 1)."""
    retries = parser.getint(section, 'retries', fallback=DEFAULT_RETRIES)
    if retries < 1:
        raise ValueError(f"[{section}] retries must be at least 1")
    return retries


def _reason(e):
    return str(e) or type(e).__name__


class PowerService(InstanceService):
    """A power outlet configured in [power.<name>]: switches its driver
    (see mtda.power.controller.PowerController) and records its status in
    the agent state (see mtda.state), whose changes are published as
    events ("POWER <name> <status>").

    Unless their "follow" setting is disabled, outlets follow the target:
    they are switched on and off with it (see TargetHooks), a failure
    failing the start or stop of the target. Board outlets power the
    target (the power status of the target is derived from them, see
    mtda.state.target_status()) and always follow it; extern outlets (see
    the "extern" setting) power other equipment. Outlets may always be
    switched on their own (e.g. one of the redundant power supplies of
    the target).

    Switching it reserves it in the agent state: other operations on it
    wait meanwhile, without any lock held while the driver is called.
    Sessions locked out of the target may not switch it."""

    kind = 'power'
    event_kind = CONSTS.EVENTS.POWER

    # operations switching it (see mtda.state.Op)
    OP_ON = Op.OUTLET_ON
    OP_OFF = Op.OUTLET_OFF
    OP_TOGGLE = Op.OUTLET_TOGGLE

    def __init__(self, server, name, driver=None):
        super().__init__(server, name, driver)
        self.follow = True
        self.extern = False
        self.retries = DEFAULT_RETRIES

    @property
    def key(self):
        """Key of the outlet in the agent state."""
        return outlet_key(self.name)

    def load_config(self, parser):
        section = self.section
        self.follow = parser.getboolean(section, 'follow', fallback=True)
        self.extern = parser.getboolean(section, 'extern', fallback=False)
        if not self.follow and not self.extern:
            raise ValueError(f"[{section}] follow = no requires extern = yes")
        self.retries = load_retries(parser, section)

    # -- agent state ---------------------------------------------------------

    def inventory_state(self, snapshot):
        return outlet_status(snapshot, self.name)

    def _state(self):
        """State of the outlet in the agent state."""
        return self.server.state.snapshot().outlets.get(self.name)

    def _status(self):
        state = self._state()
        return CONSTS.POWER.UNSURE if state is None else state.status

    def _driver_status(self):
        """Power status reported by the driver (UNSURE if it could not
        tell)."""
        driver = self.driver
        if driver is None:
            return CONSTS.POWER.UNSURE
        try:
            return driver.status()
        except Exception as e:
            self.debug(1, f"power.status(): {_reason(e)}")
            return CONSTS.POWER.UNSURE

    def _record_status(self):
        """Record the status reported by the driver, unless another thread
        is switching the outlet (see mtda.state.AgentState.record()), and
        publish it if it changed."""
        read = []

        def status():
            read.append(self._driver_status())
            return read[-1]
        if self.server.state.record(self.key, 'status', status):
            self.event(read[-1])

    def refresh_target(self):
        """Record the status reported by the driver (see
        _record_status()), then forward the hook to it."""
        self._record_status()
        super().refresh_target()

    # -- switching -----------------------------------------------------------

    def _failed(self, status, exception=None):
        msg = f"power outlet '{self.name}' could not be switched " \
              f"{status.lower()}"
        if exception is not None:
            msg = f'{msg}: {_reason(exception)}'
        return msg

    def _switch_driver(self, status):
        """Switch the driver to status, attempted up to retries times: an
        attempt succeeds if the driver then reports status. The status it
        last reported is recorded (and published if it changed). Returns it and the exception raised by
        the last attempt (None if none)."""
        driver = self.driver
        action = driver.on if status == CONSTS.POWER.ON else driver.off
        observed, exception = CONSTS.POWER.UNSURE, None
        for attempt in range(1, self.retries + 1):
            exception = None
            try:
                action()
            except Exception as e:
                exception = e
            observed = self._driver_status()
            if observed == status:
                break
            self.debug(1, f"power.switch(): switching {status.lower()} "
                          f"failed (attempt {attempt}/{self.retries})"
                          + (f": {_reason(exception)}"
                             if exception is not None else ''))
        if self.server.state.set_outlet(self.name, status=observed):
            self.event(observed)
        return observed, exception

    def _switch(self, status):
        """Switch the outlet to status (with the outlet reserved), unless
        it already is. Returns whether it was and the exception raised by
        the driver (None if none)."""
        self._record_status()
        if self._status() == status:
            return True, None
        if self.driver is None:
            return False, None
        observed, exception = self._switch_driver(status)
        return observed == status, exception

    def _switch_reported(self, status):
        """Switch the outlet to status (see _switch()), a failure is
        reported. Returns whether it was."""
        result, exception = self._switch(status)
        if not result:
            self.server.error(self._failed(status, exception))
        return result

    def _reserve(self, op, session, transition):
        """Reserve the outlet for op."""
        return self.server.state.reserve(op, session, name=self.name,
                                         transition=transition)

    def _run(self, op, session, transition, act):
        """Reserve the outlet for op and run act(), returns its result."""
        r = self._reserve(op, session, transition)
        with r:
            result = act()
            r.commit()
        return result

    def on(self, session=None):
        """Switch the outlet on for session."""
        self.debug(3, "power.on()")

        self.ping(session)
        result = self._run(self.OP_ON, session, 'powering on',
                           lambda: self._switch_reported(CONSTS.POWER.ON))
        if result is None:
            result = False

        self.debug(3, f"power.on(): {result}")
        return result

    def off(self, session=None):
        """Switch the outlet off for session."""
        self.debug(3, "power.off()")

        self.ping(session)
        result = self._run(self.OP_OFF, session, 'powering off',
                           lambda: self._switch_reported(CONSTS.POWER.OFF))
        if result is None:
            result = False

        self.debug(3, f"power.off(): {result}")
        return result

    def status(self, session=None):
        self.debug(3, "power.status()")

        # the status recorded so far, at once: an operation switching it is
        # not waited for (its transition is shown in the agent state)
        state = self._state()
        result = CONSTS.POWER.UNSURE if state is None else state.status

        self.debug(3, f"power.status(): {result}")
        return result

    def toggle(self, session=None):
        self.debug(3, "power.toggle()")

        def toggle():
            self._record_status()
            status = self._status()
            if status == CONSTS.POWER.OFF:
                status = CONSTS.POWER.ON
            elif status == CONSTS.POWER.ON:
                status = CONSTS.POWER.OFF
            else:
                return CONSTS.POWER.UNSURE
            if self._switch_reported(status):
                return status
            return CONSTS.POWER.UNSURE

        self.ping(session)
        result = self._run(self.OP_TOGGLE, session, 'toggling', toggle)
        if result is None:
            result = CONSTS.POWER.LOCKED

        self.debug(3, f"power.toggle(): {result}")
        return result

    # -- following the target ------------------------------------------------

    def _follow(self, status):
        """Switch the outlet to status with the target if it follows it,
        raises PowerError if it could not be."""
        if not self.follow:
            return
        self.debug(3, f"power.follow({status})")

        op = self.OP_ON if status == CONSTS.POWER.ON else self.OP_OFF
        try:
            result = self._run(op, None, 'following the target',
                               lambda: self._switch(status))
        except (Busy, Denied) as e:
            self.debug(1, f"power.follow(): {e}")
            raise PowerError(self._failed(status)) from e
        if result is None:
            raise PowerError(self._failed(status))
        switched, exception = result
        if not switched:
            raise PowerError(self._failed(status, exception))

    def on_target_start(self):
        self._follow(CONSTS.POWER.ON)
        super().on_target_start()

    def on_target_stop(self):
        try:
            self._follow(CONSTS.POWER.OFF)
        finally:
            super().on_target_stop()
