# ---------------------------------------------------------------------------
# Power of the machine (target) of the MTDA agent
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
import time

# Local imports
import mtda.constants as CONSTS
from mtda.exceptions import PowerError
from mtda.state import Busy, OperationLock, target_status

# longest wait for a power operation in progress when the agent stops
STOP_TIMEOUT = 30


def parse_script(script):
    """Python code of a power script from the configuration: lines are
    indented with "... " as configparser strips leading whitespace."""
    if script is None:
        return None
    return script.replace("... ", "    ")


def _reason(e):
    return str(e) or type(e).__name__


class TargetHooks:
    """Hooks run by the machine during the lifecycle of the target.

    The listeners of the power of the machine (see MachinePower) are the
    services of the agent, in the order of Server.services, and the
    assistant driver (the documented exception, see Server). Services
    (mtda.services.Service) forward each hook to the drivers they own
    after their own logic for that hook, so drivers needing to act when
    the target is started or stopped (switch power outlets, release input
    devices, bring the network down...) implement these hooks too but are
    never listeners themselves. Each phase runs the hook of every listener
    in the order of the listeners, the same order for starting and
    stopping:

    - starting: before_target_start(), the USB composite gadget of the
      machine is installed (if any, then gadget_installed() of its
      function drivers), the backend of virtual machines is switched on,
      on_target_start(), the target is recorded on, after_target_start(),
      then the power-on script;
    - stopping: the power-off script, before_target_stop(),
      on_target_stop(), the backend of virtual machines is switched off,
      then, if the target was switched off, after_target_stop() and the
      USB composite gadget is removed (gadget_removed() of its function
      drivers first).

    The gadget is not a listener: hooks run before it is installed may
    prepare what it provides (e.g. the media of the storages) and hooks
    run after it is removed may not rely on its functions (e.g. the serial
    ports of the consoles are closed in before_target_stop()).

    Hooks signal failures by raising (preferably PowerError with a
    message for the user, reported by the machine), their return value is
    ignored. The first failure while starting ends the start: the target
    is then stopped completely, so the hooks run when stopping must
    tolerate that the start hooks did not run. Failures while stopping are
    reported, the other hooks still run.

    target_changed() is called with the power status of the target at the
    end of each start or stop and when a change made outside of the agent
    is detected: it only reports. refresh_target() is called to detect
    such changes (periodically and before the target is switched): it may
    not wait for the operation lock of the power of the target.

    Hooks are run while the power of the target is busy (its operation
    lock is held, see MachinePower): other power operations wait
    meanwhile. Hooks must not run power operations of the target
    themselves (e.g. Server.target_*()): they are refused."""

    def before_target_start(self):
        """Called before the target is started."""

    def on_target_start(self):
        """Called to start the target (e.g. switch a power outlet on)."""

    def after_target_start(self):
        """Called once the target was started."""

    def before_target_stop(self):
        """Called before the target is stopped."""

    def on_target_stop(self):
        """Called to stop the target (e.g. switch a power outlet off)."""

    def after_target_stop(self):
        """Called once the target was stopped (not if it could not be)."""

    def target_changed(self, status):
        """Called with the power status of the target at the end of each
        start or stop (also if it failed) and when a change made outside
        of the agent was detected."""

    def refresh_target(self):
        """Called to record the current status of what the listener
        switches (e.g. read a power outlet)."""


class MachinePower:
    """Power of the target: runs its lifecycle (the hooks of the
    listeners, see TargetHooks, the backend of virtual machines and the
    power scripts), powers idle targets off (not while the target is
    locked) and tracks their uptime.

    The listeners are set by the server (set_listeners()): the services
    in the order of Server.services followed by the assistant driver if
    configured. register() adds a single listener (used by tests).

    The USB composite gadget of the machine (Machine.usb_gadget) is
    installed while starting (a failure is a start failure: PowerError)
    and removed while stopping, see TargetHooks for the sequence.

    The backend of virtual machines (qemu, docker) switches the target.
    The listeners may power it as well (e.g. the power outlets of physical
    machines): the power status of the target is derived from the status
    of the backend and of the board outlets (power outlets that are not
    extern, see _board_statuses() and mtda.state.target_status()). A
    physical machine without board outlets cannot be powered: it is
    assumed on.

    Power operations hold the operation lock of the power (see
    mtda.state.OperationLock): other power operations wait meanwhile, the
    status poller skips its round. The status of the target is recorded
    in the agent state (power_status, power_busy while an operation
    runs). The shared storages attached to
    the target are locked by it through the hooks of their services (see
    mtda.services.storage), which refuse to start the target while a
    session holds one of them.

    Changes made outside of the agent are detected by refresh() (called
    periodically once started and before the target is switched): the
    listeners then learn the new status with target_changed(). The idle
    power off is driven by the sessions of the agent (see
    start_idle_countdown() and check_idle()), subscribed to by start()."""

    def __init__(self, server, machine):
        self.server = server
        self.machine = machine
        self.on_script = None
        self.off_script = None
        self._listeners = []
        # session subscription and status timer, set up by start()
        self._subscription = None
        self._status_timer = None
        # last TARGET status published (see _report()) and the lock
        # serializing the publications
        self._reported = None
        self._reporting = threading.Lock()
        # serializes the power operations of the target
        self._op = OperationLock('power')

    def debug(self, level, msg):
        self.server.debug(level, msg)

    # -- listeners -----------------------------------------------------------

    def register(self, listener, index=None):
        """Run the TargetHooks of listener during the lifecycle of the
        target, at the given position among the listeners (last if
        None). The agent sets all listeners at once (set_listeners()):
        used by tests adding a service or a listener of their own."""
        if listener not in self._listeners:
            if index is None:
                self._listeners.append(listener)
            else:
                self._listeners.insert(index, listener)

    def set_listeners(self, listeners):
        """Replace the listeners: their TargetHooks are run in the given
        order (see Server.services)."""
        self._listeners = list(dict.fromkeys(listeners))

    @property
    def listeners(self):
        """Listeners, in the order their hooks are run."""
        return tuple(self._listeners)

    # -- backend -------------------------------------------------------------

    @property
    def backend(self):
        return self.machine.backend

    @property
    def virtual(self):
        """Whether the backend switches the target."""
        return self.backend.supports_power is True

    def _board_outlets(self):
        """Services of the board outlets (power outlets that are not
        extern): they power the target."""
        services = getattr(self.server, 'power_services', {})
        return [service for service in services.values()
                if not service.extern]

    def _board_statuses(self):
        """Statuses the power status of the target is derived from (see
        target_status()): the one reported by the backend (virtual
        machines) and those of the board outlets."""
        statuses = []
        backend = self.server.state.backend_status
        if backend is not None:
            statuses.append(backend)
        statuses.extend(service.status for service in self._board_outlets())
        return statuses

    @property
    def controllable(self):
        """Whether the agent controls the power of the target."""
        return self.virtual or bool(self._board_outlets())

    def _backend_status(self):
        """Power status reported by the backend (UNSURE if it could not
        tell)."""
        try:
            return self.backend.power_status()
        except Exception as e:
            self.debug(1, f"power: backend status: {_reason(e)}")
            return CONSTS.POWER.UNSURE

    def _backend_switch(self, status):
        """Switch the backend to status (once) and record the status it
        then reports. Failures are reported, returns whether it was
        switched."""
        action = self.backend.power_on if status == CONSTS.POWER.ON \
            else self.backend.power_off
        exception = None
        try:
            action()
        except Exception as e:
            exception = e
        observed = self._backend_status()
        self.server.state.backend_status = observed
        if observed == status:
            return True
        msg = f'the target could not be switched {status.lower()}'
        if exception is not None:
            msg = f'{msg}: {_reason(exception)}'
        self.server.error(msg)
        return False

    # -- configuration -------------------------------------------------------

    def load_config(self, parser):
        self.debug(3, "power.load_config()")

        state = self.server.state
        state.idle_timeout = int(parser.get(
            'timeouts', 'power',
            fallback=CONSTS.DEFAULTS.POWER_TIMEOUT)) * 60

        if not self.virtual:
            state.backend_status = None
        elif state.backend_status is None:
            state.backend_status = CONSTS.POWER.UNSURE

        if parser.has_section('scripts'):
            scripts = parser['scripts']
            self.on_script = parse_script(scripts.get('power on', None))
            self.off_script = parse_script(scripts.get('power off', None))
        else:
            self.on_script = parse_script("scripts.power_on()")
            self.off_script = parse_script("scripts.power_off()")
        self._load_device_scripts()

    def _env_for_script(self):
        import gevent
        import mtda.scripts

        env = self.server.env
        return {
            "env": env,
            "mtda": self.server,
            "scripts": mtda.scripts,
            "sleep": gevent.sleep,
            "variant": env.get('variant', 'unknown')
        }

    def _load_device_scripts(self):
        import mtda.scripts

        env = self._env_for_script()
        mtda.scripts.load_device_scripts(env['variant'], env)
        for e in env.keys():
            setattr(mtda.scripts, e, env[e])

    def run_on_script(self):
        self.debug(3, "power.run_on_script()")

        result = None
        if self.on_script:
            self.debug(4, f"power.run_on_script(): {self.on_script}")
            result = exec(self.on_script, self._env_for_script())

        self.debug(3, f"power.run_on_script(): {str(result)}")
        return result

    def run_off_script(self):
        self.debug(3, "power.run_off_script()")

        if self.off_script:
            exec(self.off_script, self._env_for_script())

    # -- agent state ---------------------------------------------------------

    def _set_status(self, status):
        """Record status in the agent state (and since when the target is
        on) and publish it if it changed, returns whether it did."""
        state = self.server.state
        old = state.power_status
        if status == old:
            return False
        if status == CONSTS.POWER.ON:
            if old != CONSTS.POWER.ON or state.on_since is None:
                state.on_since = time.monotonic()
        elif status == CONSTS.POWER.OFF:
            state.on_since = None
        state.power_status = status
        self._report(status, force=True)
        return True

    def _report(self, status, force=False):
        """Publish TARGET <status> unless it was the last status published
        (force: the agent state changed to it)."""
        with self._reporting:
            if not force and status == self._reported:
                return
            self._reported = status
            self.server.notify(CONSTS.EVENTS.TARGET, status)

    def _run(self, action, session, act, timeout=None):
        """Run act() (action, e.g. 'power on', describes it in messages)
        with the power busy, returns its result. Raises Busy if another
        operation holds it for too long and RuntimeError if the calling
        thread holds it already (e.g. from a power script)."""
        self._op.acquire(timeout, action=action)
        state = self.server.state
        state.power_busy = True
        try:
            return act()
        finally:
            state.power_busy = False
            self._op.release()

    def _system_off(self, timeout=None, refresh=False):
        """Power the target off for the agent itself, returns whether it was.
        The status of the target is refreshed first if refresh (without
        reporting it: the listeners learn the status it ends with)."""
        def act():
            if refresh:
                self._refresh_drivers()
            return self.stop_target()
        return self._run('power off', None, act, timeout)

    # -- life cycle ----------------------------------------------------------

    def start(self):
        # sessions drive the idle power off, the status of the target is
        # refreshed periodically to detect changes made outside of the
        # agent: set up first, so stop() finds a consistent state if the
        # start fails
        self._subscription = self.server.sessions.subscribe(
            on_none=self.start_idle_countdown,
            on_running=self.cancel_idle_countdown,
            on_tick=self.check_idle)
        from mtda.utils import RepeatTimer
        self._status_timer = RepeatTimer(CONSTS.DEFAULTS.STATUS_INTERVAL,
                                         self._status_check)
        self._status_timer.daemon = True
        self._status_timer.start()

        # publish the boot firmware of the machine (its initial value is
        # not reported as an event)
        if self.backend.supports_firmware:
            self.server.state.firmware = self.backend.firmware()

        # start from a known state: the agent fails to start otherwise (to
        # be restarted once the power controller is reachable)
        if self.controllable:
            try:
                result = self._system_off(refresh=True)
            except Exception as e:
                raise PowerError('the target could not be switched off: '
                                 f'{e}') from e
            if result is not True:
                raise PowerError('the target could not be switched off')
        else:
            self.refresh()
            # assume the target is on if we cannot control its power
            self._set_status(CONSTS.POWER.ON)
            self._run_phase('after_target_start', stop_on_failure=False)

    def stop(self):
        timer, self._status_timer = self._status_timer, None
        if timer is not None:
            timer.cancel()
        subscription, self._subscription = self._subscription, None
        if subscription is not None:
            subscription.cancel()

        # leave the target, its outlets and USB functions off (as when
        # starting): failures are reported, the agent stops anyway
        if self.controllable:
            try:
                result = self._system_off(timeout=STOP_TIMEOUT)
                reason = ''
            except Exception as e:
                result, reason = False, f': {e}'
            if result is not True:
                self.server.error('the target could not be switched off as '
                                  f'the agent stopped{reason}')

    # -- lifecycle of the target ---------------------------------------------

    def _run_phase(self, hook, stop_on_failure):
        """Run hook of every listener: failures are reported, the first one
        ends the phase if stop_on_failure. Returns whether none failed."""
        result = True
        for listener in list(self._listeners):
            try:
                getattr(listener, hook)()
            except Exception as e:
                self.debug(1, f"power: {type(listener).__name__}.{hook}() "
                              f"failed: {_reason(e)}")
                self.server.error(_reason(e))
                result = False
                if stop_on_failure:
                    break
        return result

    def _changed(self, status):
        """End of a start or stop: the listeners learn the new status
        (already recorded in the agent state)."""
        self._notify(status)

    def _notify(self, status):
        """Call target_changed() of each listener, their failures are
        reported."""
        for listener in list(self._listeners):
            try:
                listener.target_changed(status)
            except Exception as e:
                self.server.error(f'{type(listener).__name__}.target_changed'
                                  f'({status}) failed: {_reason(e)}')

    def _start_sequence(self):
        """Steps of start_target(), returns whether they all succeeded (the
        first failure ends them)."""
        if not self._run_phase('before_target_start', stop_on_failure=True):
            return False
        try:
            self._install_gadget()
        except Exception as e:
            self.debug(1, f"power: USB gadget: {_reason(e)}")
            self.server.error(_reason(e))
            return False
        if self.virtual and not self._backend_switch(CONSTS.POWER.ON):
            return False
        if not self._run_phase('on_target_start', stop_on_failure=True):
            return False
        # the target is on: hooks and scripts that follow get it recorded
        self._set_status(CONSTS.POWER.ON)
        if not self._run_phase('after_target_start', stop_on_failure=True):
            return False
        try:
            self.run_on_script()
        except Exception as e:
            self.server.error(f'power on script failed: {_reason(e)}')
            return False
        return True

    def _install_gadget(self):
        """Install the USB composite gadget of the machine (if any and not
        installed yet) once what it provides was set up (e.g. the media of
        the storages, see the before_target_start() hooks), then tell its
        function drivers. Raises PowerError if it could not be installed,
        and what gadget_installed() of a function driver raises."""
        gadget = self.machine.usb_gadget
        if gadget is None or gadget.installed:
            return
        try:
            result = gadget.install()
            reason = 'no USB device controller' if result is not True \
                else None
        except Exception as e:
            self.debug(1, f"power: USB gadget install failed: {_reason(e)}")
            result, reason = False, _reason(e)
        if result is not True:
            raise PowerError('cannot power on: the USB gadget could not be '
                             f'installed ({reason})')
        for driver in self.machine.usb_functions:
            driver.gadget_installed()

    def _remove_gadget(self):
        """Remove the USB composite gadget of the machine (if any) once
        the target was stopped (after the after_target_stop() hooks: the
        services released its functions, e.g. closed the serial ports of
        the consoles), its function drivers are told first (also if it
        was not installed). Failures are reported, returns whether there
        was none."""
        gadget = self.machine.usb_gadget
        if gadget is None:
            return True
        result = True
        for driver in self.machine.usb_functions:
            try:
                driver.gadget_removed()
            except Exception as e:
                self.debug(1, f"power: {type(driver).__name__}."
                              f"gadget_removed() failed: {_reason(e)}")
        try:
            gadget.remove()
        except Exception as e:
            self.server.error('the USB gadget could not be removed: '
                              f'{_reason(e)}')
            result = False
        return result

    def start_target(self):
        """Start the target (with the power busy): a failure stops it
        completely (see stop_target()). Returns whether it was started."""
        if not self.controllable:
            return False
        if not self._start_sequence():
            self.stop_target()
            return False
        self._changed(CONSTS.POWER.ON)
        return True

    def stop_target(self):
        """Stop the target (with the power busy): every step is run,
        failures are reported. Returns whether it was stopped."""
        result = True
        try:
            self.run_off_script()
        except Exception as e:
            self.server.error(f'power off script failed: {_reason(e)}')
            result = False
        if not self._run_phase('before_target_stop', stop_on_failure=False):
            result = False

        switched = self._run_phase('on_target_stop', stop_on_failure=False)
        if self.virtual and not self._backend_switch(CONSTS.POWER.OFF):
            switched = False
        status = target_status(self._board_statuses())
        if status is None:
            # nothing powers the target: assumed off
            status = CONSTS.POWER.OFF

        if switched and status == CONSTS.POWER.OFF:
            if not self._run_phase('after_target_stop',
                                   stop_on_failure=False):
                result = False
            if not self._remove_gadget():
                result = False
        else:
            # the target may still be on: what it uses is left as is
            if switched:
                self.server.error('the target could not be switched off')
            elif status == CONSTS.POWER.OFF:
                status = CONSTS.POWER.UNSURE
            result = False
        self._set_status(status)
        self._changed(status)
        return result

    def _refresh_drivers(self):
        """Record the current status of the backend (virtual machines) and
        of the listeners (see TargetHooks.refresh_target(); the power
        outlets skip themselves while they are switched). The power status
        of the target is not derived (see refresh())."""
        if self.virtual:
            self.server.state.backend_status = self._backend_status()
        for listener in list(self._listeners):
            try:
                listener.refresh_target()
            except Exception as e:
                self.debug(1, f"power: {type(listener).__name__}."
                              f"refresh_target() failed: {_reason(e)}")

    def refresh(self):
        """Record the changes made outside of the agent (see
        _refresh_drivers()) and derive the power status of the target from
        them (see _derive()), unless a power operation is in progress (the
        round is then skipped: the operation sets the status)."""
        if not self._op.try_acquire():
            return
        try:
            self._refresh_drivers()
            # the backend and the board outlets together (also unchanged: a
            # change skipped during a power operation is learnt now)
            status = self._derive_locked()
        finally:
            self._op.release()
        self._outside(status)

    def _status_check(self):
        """Record the power changes made outside of the agent (see
        refresh()), called periodically once started."""
        try:
            self.refresh()
        except Exception as e:
            self.debug(1, f"power._status_check(): {_reason(e)}")

    def _current(self):
        """Refresh the status of the target (with the power busy) and
        return it: a change made outside of the agent is recorded and
        reported first."""
        self._refresh_drivers()
        recorded = self.server.state.power_status
        status = target_status(self._board_statuses())
        if status is None:
            return recorded
        if status != recorded:
            self._set_status(status)
            self._changed_outside(status)
        return status

    def _switch(self, status):
        """Start or stop the target (with the power busy), unless it
        already is."""
        if self._current() == status:
            return True
        if status == CONSTS.POWER.ON:
            return self.start_target()
        return self.stop_target()

    def on(self, session=None):
        """Power the target on for session."""
        self.debug(3, "power.on()")

        self.server.session_ping(session)
        result = self._run('power on', session,
                           lambda: self._switch(CONSTS.POWER.ON))
        if result is None:
            result = False

        self.debug(3, f"power.on(): {result}")
        return result

    def off(self, session=None):
        """Power the target off for session."""
        self.debug(3, "power.off()")

        self.server.session_ping(session)
        result = self._run('power off', session,
                           lambda: self._switch(CONSTS.POWER.OFF))
        if result is None:
            result = False

        self.debug(3, f"power.off(): {result}")
        return result

    def status(self, session=None):
        self.debug(3, "power.status()")

        # the status recorded so far, at once: an operation switching it is
        # not waited for
        result = self.server.state.power_status

        self.debug(3, f"power.status(): {result}")
        return result

    def toggle(self, session=None):
        self.debug(3, "power.toggle()")

        def toggle():
            status = self._current()
            if status == CONSTS.POWER.OFF:
                if self.start_target() is True:
                    return CONSTS.POWER.ON
            elif status == CONSTS.POWER.ON:
                if self.stop_target() is True:
                    return CONSTS.POWER.OFF
            return CONSTS.POWER.UNSURE

        self.server.session_ping(session)
        result = self._run('toggle', session, toggle)
        if result is None:
            result = CONSTS.POWER.LOCKED

        self.debug(3, f"power.toggle(): {result}")
        return result

    # -- changes made outside of the agent -----------------------------------

    def outlet_changed(self):
        """A board outlet reported a changed status (see
        mtda.services.power.PowerService): the power status of the target
        is derived again (see _derive())."""
        self._derive()

    def _derive(self):
        """Derive the power status of the target from the backend and the
        board outlets (see _derive_locked()), unless a power operation is
        in progress (it sets the status itself, e.g. a power script
        switching outlets)."""
        if not self._op.try_acquire():
            return
        try:
            status = self._derive_locked()
        finally:
            self._op.release()
        self._outside(status)

    def _derive_locked(self):
        """Derive the power status of the target from the backend and the
        board outlets (see _board_statuses(), with the operation lock
        held): a change is recorded and published. Returns the new status,
        None if it did not change."""
        status = target_status(self._board_statuses())
        if status is None or not self._set_status(status):
            return None
        return status

    def _outside(self, status):
        """The listeners learn status (see _changed_outside()) unless None,
        failures are reported."""
        if status is None:
            return
        try:
            self._changed_outside(status)
        except Exception as e:
            self.server.error(f'power status change failed: {_reason(e)}')

    def _changed_outside(self, status):
        """The power status of the target changed outside of the agent
        (already published): the listeners learn it."""
        self.debug(2, f"power status changed to {status} outside of the "
                      "agent")
        self._notify(status)

    # -- firmware ------------------------------------------------------------

    def firmware(self, mode=None, session=None):
        """Firmware of the machine, switched to mode if given: the target
        is powered off, the firmware switched (which may restart the
        machine) and the target powered on again if it was on."""
        self.debug(3, "power.firmware()")

        self.server.session_ping(session)
        backend = self.backend
        if not backend.supports_firmware:
            raise NotImplementedError(
                f'firmware is not supported for {backend.type} machines')
        result = backend.firmware()
        if mode is not None and mode != result:
            backend.check_firmware(mode)
            state = self.server.state
            self._op.acquire(action='switch firmware')
            state.power_busy = True
            before = state.firmware
            try:
                result = self._switch_firmware(backend, mode)
                state.firmware = result
            except BaseException:
                # a later step (e.g. powering the target on again) may have
                # failed after the firmware was switched
                firmware = self._probe_firmware(backend)
                if firmware is not None:
                    state.firmware = firmware
                raise
            finally:
                state.power_busy = False
                self._op.release()
                after = state.firmware
                if after is not None and after != before:
                    self.server.notify(CONSTS.EVENTS.FIRMWARE, after)

        self.debug(3, f"power.firmware(): {result}")
        return result

    def _probe_firmware(self, backend):
        """Firmware reported by backend (None if it cannot tell)."""
        try:
            return backend.firmware()
        except Exception as e:
            self.debug(1, f"power.firmware(): {e}")
            return None

    def _switch_firmware(self, backend, mode):
        result = backend.firmware()
        if mode != result:
            was_on = self._current() == CONSTS.POWER.ON
            if was_on and self.stop_target() is not True:
                raise RuntimeError('cannot change firmware: power off '
                                   'failed')
            result = backend.firmware(mode)
            if was_on:
                self.start_target()
        return result

    # -- sessions, idle power off and uptime ---------------------------------

    def is_owner(self, session=None):
        if not self.controllable:
            return True
        return self.server.is_lock_owner(session)

    def uptime(self):
        on_since = self.server.state.on_since
        if on_since is None:
            return 0
        return time.monotonic() - on_since

    def set_timeout(self, timeout):
        """Change the idle timeout (disarming the countdown if 0), returns
        the previous one."""
        state = self.server.state
        previous = state.idle_timeout
        state.idle_timeout = timeout
        if timeout == 0:
            state.idle_deadline = None
        return previous

    def start_idle_countdown(self):
        """Arm the auto power-off countdown (called when the last session
        is gone). The power off is postponed while the target is locked
        (see _idle_deadline())."""
        timeout = self.server.state.idle_timeout
        if timeout > 0:
            self.server.state.idle_deadline = time.time() + timeout
            self.debug(2, "device will be powered down in "
                          f"{timeout} seconds")

    def cancel_idle_countdown(self):
        """Disarm the auto power-off countdown (called when sessions are
        active again)."""
        self.server.state.idle_deadline = None

    def _idle_deadline(self):
        """When the idle target is powered off (time.time()), None if the
        countdown is not armed: the timeout after the end of the target lock
        while it is locked (extending the lock postpones it), the recorded
        deadline otherwise."""
        state = self.server.state
        deadline = state.idle_deadline
        if deadline is None:
            return None
        lock = state.lock
        if lock is not None:
            return lock.deadline + state.idle_timeout
        return deadline

    def check_idle(self):
        """Power the target off once the auto power-off countdown armed by
        start_idle_countdown() expired (see _idle_deadline(),
        retried later if a power operation is in progress or it failed).
        Outlets not following the target are left as they are.

        Nothing is changed while the target is locked: the target is
        powered off once the timeout elapsed after the lock ended (unless
        sessions became active)."""
        state = self.server.state
        if state.idle_deadline is None or state.lock is not None:
            return
        deadline = self._idle_deadline()
        if deadline is None or time.time() < deadline:
            return
        try:
            result = self._system_off(timeout=0)
        except Busy:
            return
        except Exception as e:
            # retried at the next check
            self.debug(1, f"idle power off failed: {e}")
            return
        if result is not True:
            # retried at the next check
            self.debug(1, "idle power off failed")
            return
        state.idle_deadline = None
        self.debug(2, "device powered down after "
                      f"{state.idle_timeout} seconds of inactivity")
