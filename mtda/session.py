# ---------------------------------------------------------------------------
# Session Manager for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2024 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import secrets
import time
import threading

from mtda.constants import SESSION
from mtda.session_id import Session
from mtda.utils import RepeatTimer

# seconds between two checks of the sessions (see SessionManager.start())
CHECK_INTERVAL = 5


def _no_debug(level, msg):
    pass


class Subscription:
    """Callbacks subscribed to a SessionManager (see
    SessionManager.subscribe()), removed by cancel()."""

    def __init__(self, manager, on_active=None, on_inactive=None,
                 on_none=None, on_running=None, on_tick=None):
        self._manager = manager
        self.on_active = on_active
        self.on_inactive = on_inactive
        self.on_none = on_none
        self.on_running = on_running
        self.on_tick = on_tick

    def cancel(self):
        """Remove the callbacks from the manager (idempotent)."""
        manager, self._manager = self._manager, None
        if manager is not None:
            manager._unsubscribe(self)


class SessionManager:
    """Tracks the activity of the sessions: new sessions are announced
    (on_active), sessions that were not active for the session timeout are
    removed (on_inactive, on_none once the last one is gone) and on_running
    is called periodically while sessions are active (see subscribe()).

    Operations only record the activity of their session (ping()): the
    sessions are checked by the timer of the manager (check(), started by
    start()), so the callbacks are never called by an operation that may
    hold the operation lock of a resource (e.g. a power script using the
    console). New sessions are announced by the next check.

    The sessions that were active within the session timeout are given by
    active_sessions(). Sessions are tracked as Session objects (see
    get_session()): the keys of the callers are hashed with a secret of the
    manager, new for each instance (sessions are not kept across restarts
    of the agent)."""

    def __init__(self, timeout, interval=CHECK_INTERVAL, debug=None):
        self.debug = debug or _no_debug
        self._interval = interval
        self._last_event = None
        self._lock = threading.Lock()
        self._timeout = timeout
        self._secret = secrets.token_bytes(32)
        self._subscriptions = []
        self._timer = None
        self._sessions = {}
        # time (time.monotonic()) of the last activity of the sessions
        self._last_seen = {}
        # sessions not announced yet
        self._new = []

    # -- life cycle ----------------------------------------------------------

    def start(self):
        """Start the periodic check of the sessions."""
        if self._timer is not None:
            return
        self._timer = RepeatTimer(self._interval, self.check)
        self._timer.daemon = True
        self._timer.start()

    def stop(self):
        """Stop the periodic check of the sessions (idempotent)."""
        timer, self._timer = self._timer, None
        if timer is None:
            return
        timer.cancel()
        if timer is not threading.current_thread():
            timer.join(timeout=5)

    @property
    def running(self):
        """Whether the periodic check was started (see start())."""
        return self._timer is not None

    # -- sessions ------------------------------------------------------------

    def get_session(self, token, identity=None):
        """Session of a caller sending token ("<name>#<key>"), named after
        identity when given (verified identity of the caller). The key is
        replaced by its hash: the Session may be published without
        revealing it."""
        return Session.from_wire(token, self._secret, identity)

    @property
    def timeout(self):
        """Session timeout (seconds)."""
        return self._timeout

    def set_timeout(self, timeout):
        """Set the session timeout (seconds, at least
        SESSION.MIN_TIMEOUT), shortening the deadlines of the sessions
        beyond it. Returns the previous timeout."""
        self.debug(4, f"session.set_timeout({timeout})")

        if timeout < SESSION.MIN_TIMEOUT:
            timeout = SESSION.MIN_TIMEOUT
        with self._lock:
            result = self._timeout
            self._timeout = timeout
            now = time.monotonic()
            for s in self._sessions:
                left = self._sessions[s] - now
                if left > timeout:
                    self._sessions[s] = now + timeout

        self.debug(4, f"session.set_timeout: {result}")
        return result

    def ping(self, session=None):
        """Record the activity of session."""
        with self._lock:
            self._ping(session)

    def _ping(self, session=None):
        now = time.monotonic()
        result = False

        # Register new session
        if session is not None:
            if session not in self._sessions:
                self._new.append(session)
                result = True
            self._sessions[session] = now + self._timeout
            self._last_seen[session] = now
        return result

    def active_sessions(self, exclude=None):
        """(session, idle seconds) of the sessions active within the
        session timeout (whether or not check() already removed the
        expired ones), least idle first. The sessions of the owner of
        exclude (see Session.same_owner()) are left out."""
        now = time.monotonic()
        result = []
        with self._lock:
            for s, deadline in self._sessions.items():
                if deadline <= now:
                    continue
                if exclude is not None and exclude.same_owner(s):
                    continue
                idle = max(0.0, now - self._last_seen.get(s, now))
                result.append((s, idle))
        result.sort(key=lambda item: item[1])
        return result

    # -- checks and callbacks ------------------------------------------------

    def subscribe(self, *, on_active=None, on_inactive=None, on_none=None,
                  on_running=None, on_tick=None):
        """Call on_active(session) for new sessions, on_inactive(session)
        for the sessions idle for the session timeout, on_none() once the
        last session is gone, on_running() periodically while sessions are
        active and on_tick() after each check. The callbacks are called by
        check() (on the timer thread of the manager), outside of its lock
        and in subscription order. Returns a Subscription (see
        Subscription.cancel())."""
        subscription = Subscription(self, on_active, on_inactive, on_none,
                                    on_running, on_tick)
        with self._lock:
            self._subscriptions.append(subscription)
        return subscription

    def _unsubscribe(self, subscription):
        with self._lock:
            if subscription in self._subscriptions:
                self._subscriptions.remove(subscription)

    def check(self):
        """Check the sessions once and call the callbacks of the
        subscriptions (see subscribe())."""
        self.debug(4, "session.check()")

        events = []
        now = time.monotonic()

        with self._lock:
            # Announce new sessions
            for s in self._new:
                events.append((SESSION.ACTIVE, s))
            self._new = []

            # Check for inactive sessions
            inactive = []
            for s in self._sessions:
                left = self._sessions[s] - now
                self.debug(4, "session %s: %d seconds" % (s, left))
                if left <= 0:
                    inactive.append(s)
            for s in inactive:
                events.append((SESSION.INACTIVE, s))
                self._sessions.pop(s, "")
                self._last_seen.pop(s, None)
                # Check if this was the last session so we tell subscribers
                # when the last session is removed (and do not repeat that
                # event unlike RUNNING that we want to periodically send)
                if len(self._sessions) == 0:
                    events.append((SESSION.NONE, None))

            if len(self._sessions) > 0:
                # There are active sessions: let subscribers know but avoid
                # sending this event too frequently (no more than
                # SESSION.RUNNING_INTERVAL)
                if (
                        events
                        or self._last_event is None
                        or (now - self._last_event)
                        >= SESSION.RUNNING_INTERVAL
                ):
                    events.append((SESSION.RUNNING, None))

            # If there are events to send then remember when we are sending
            # them
            if events:
                self._last_event = now

            subscriptions = list(self._subscriptions)

        for event, session in events:
            for sub in subscriptions:
                if event == SESSION.ACTIVE:
                    self._call(sub.on_active, session)
                elif event == SESSION.INACTIVE:
                    self._call(sub.on_inactive, session)
                elif event == SESSION.NONE:
                    self._call(sub.on_none)
                else:
                    self._call(sub.on_running)
        for sub in subscriptions:
            self._call(sub.on_tick)

        self.debug(4, "session.check: exit")

    def _call(self, callback, *args):
        if callback is None:
            return
        try:
            callback(*args)
        except Exception as e:
            self.debug(1, f"session callback {callback}: "
                          f"{str(e) or type(e).__name__}")
