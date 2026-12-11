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

# System imports
import threading

# Local imports
import mtda.constants as CONSTS
from mtda.exceptions import PowerError
from mtda.services import InstanceService
from mtda.state import Busy, Denied, OperationLock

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
    (see mtda.power.controller.PowerController) and records its status
    (the status property), whose changes are published as events ("POWER
    <name> <status>").

    Unless their "follow" setting is disabled, outlets follow the target:
    they are switched on and off with it (see TargetHooks), a failure
    failing the start or stop of the target. Following outlets are the
    board outlets: the power status of the target is derived from them
    (see MachinePower.outlet_changed()). Outlets not following the target
    are only switched by hand and do not count for its power status.
    Outlets may always be switched on their own (e.g. one of the redundant
    power supplies of the target).

    Switching it holds its operation lock (see mtda.state.OperationLock):
    other operations on it wait meanwhile, the status poller skips it.
    Sessions locked out of the target may not switch it."""

    kind = 'power'
    event_kind = CONSTS.EVENTS.POWER

    def __init__(self, server, name, driver=None):
        super().__init__(server, name, driver)
        self.follow = True
        self.retries = DEFAULT_RETRIES
        # protects _status (read by any thread)
        self._mutex = threading.Lock()
        self._status = CONSTS.POWER.UNSURE
        # serializes the operations switching the outlet
        self._op = OperationLock(f"power outlet '{name}'")

    @property
    def status(self):
        """Recorded power status of the outlet (CONSTS.POWER.*)."""
        with self._mutex:
            return self._status

    @status.setter
    def status(self, status):
        with self._mutex:
            self._status = status

    def load_config(self, parser):
        section = self.section
        self.follow = parser.getboolean(section, 'follow', fallback=True)
        self.retries = load_retries(parser, section)

    # -- status --------------------------------------------------------------

    def inventory_state(self):
        return self.status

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

    def _set_status(self, status):
        """Record status (with the operation lock held), returns whether
        it changed."""
        old = self.status
        self.status = status
        return old != status

    def _changed(self, status):
        """The status of the outlet changed to status: publish it and, for
        board (following) outlets, have the power of the target derived
        again."""
        state = status.lower() if status in (CONSTS.POWER.ON,
                                             CONSTS.POWER.OFF) else 'unknown'
        self.debug(1, f"power outlet '{self.name}' is {state}")
        self.event(status)
        self._board_changed()

    def _board_changed(self):
        """A board outlet (following the target) changed: the power status
        of the target may have changed (see MachinePower.outlet_changed()).
        Outlets not following the target do not count for it."""
        if self.follow:
            self.server.machine.power.outlet_changed()

    def _record_status_locked(self):
        """Record the status reported by the driver (with the operation
        lock held by the calling thread), publish it if it changed."""
        status = self._driver_status()
        if self._set_status(status):
            self._changed(status)

    def _record_status(self):
        """Record the status reported by the driver and publish it if it
        changed, unless an operation is switching the outlet (the poller
        then skips it)."""
        if not self._op.try_acquire():
            return
        try:
            status = self._driver_status()
            changed = self._set_status(status)
        finally:
            self._op.release()
        if changed:
            self._changed(status)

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
        last reported is recorded (and published if it changed). Returns it
        and the exception raised by the last attempt (None if none)."""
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
        if self._set_status(observed):
            self._changed(observed)
        return observed, exception

    def _switch(self, status):
        """Switch the outlet to status (with its operation lock held),
        unless it already is. Returns whether it was and the exception
        raised by the driver (None if none)."""
        self._record_status_locked()
        if self.status == status:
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

    def _run(self, action, act):
        """Run act() (action, e.g. 'switch on', describes it in messages)
        with the operation lock of the outlet held, returns its result.
        Raises Busy if another operation holds it for too long and
        RuntimeError if the calling thread holds it already."""
        self._op.acquire(action=f"{action} power outlet '{self.name}'")
        try:
            return act()
        finally:
            self._op.release()

    def on(self, session=None):
        """Switch the outlet on for session."""
        self.debug(3, "power.on()")

        self.ping(session)
        result = self._run('switch on',
                           lambda: self._switch_reported(CONSTS.POWER.ON))
        if result is None:
            result = False

        self.debug(3, f"power.on(): {result}")
        return result

    def off(self, session=None):
        """Switch the outlet off for session."""
        self.debug(3, "power.off()")

        self.ping(session)
        result = self._run('switch off',
                           lambda: self._switch_reported(CONSTS.POWER.OFF))
        if result is None:
            result = False

        self.debug(3, f"power.off(): {result}")
        return result

    def toggle(self, session=None):
        self.debug(3, "power.toggle()")

        def toggle():
            self._record_status_locked()
            status = self.status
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
        result = self._run('toggle', toggle)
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

        try:
            result = self._run(f'switch {status.lower()}',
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
