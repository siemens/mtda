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

import mtda.constants as CONSTS
from mtda.session_id import Session, as_session


class SessionManager:
    """Tracks the activity of the sessions: new sessions are announced
    (ACTIVE), sessions that were not active for the session timeout are
    removed (INACTIVE, NONE once the last one is gone) and RUNNING is sent
    periodically while sessions are active. The target lock uses a fixed
    deadline without idle extension (see AgentState.lock(), unlock()
    and expire_owner()), the lock itself is part of the agent state.

    Operations only record the activity of their session (ping()): the
    sessions are checked by the periodic timer of the agent (check()), so
    the leases of inactive sessions are never ended by an operation that
    may have reserved resources of the agent state (e.g. a power script
    using the console). New sessions are announced by the next check.

    The sessions that were active within the session timeout are given by
    active_sessions(): the target lock is refused while sessions of other
    owners are active (see Server.target_lock()). Sessions are tracked as
    Session objects (see resolve()).

    The sessions of the callers are resolved by resolve(): their keys are
    hashed with a secret of the manager, new for each start of the agent
    (sessions and locks are not kept across restarts)."""

    def __init__(self, mtda, session_timeout):
        self.mtda = mtda
        self._last_event = None
        self._lock = threading.Lock()
        self._session_timeout = session_timeout
        self._secret = secrets.token_bytes(32)
        self._monitors = [mtda]
        self._timer = None
        self._sessions = {}
        # time (time.monotonic()) of the last activity of the sessions
        self._last_seen = {}
        # sessions not announced yet
        self._new = []

    def resolve(self, raw, identity=None):
        """Session of a caller sending raw ("<name>#<key>"), named after
        identity when given (verified identity of the caller). The key is
        replaced by its hash: the Session may be published without
        revealing it."""
        return Session.from_wire(raw, self._secret, identity)

    def check(self, session=None):
        self.mtda.debug(4, f"session.check({session})")

        events = []
        now = time.monotonic()
        result = None

        with self._lock:
            self._ping(session)
            # Announce new sessions
            for s in self._new:
                events.append(f"{CONSTS.SESSION.ACTIVE} {s}")
            self._new = []

            # Check for inactive sessions
            inactive = []
            for s in self._sessions:
                left = self._sessions[s] - now
                self.mtda.debug(4, "session %s: %d seconds" % (s, left))
                if left <= 0:
                    inactive.append(s)
            for s in inactive:
                events.append(f"{CONSTS.SESSION.INACTIVE} {s}")
                self._sessions.pop(s, "")
                self._last_seen.pop(s, None)
                # Check if this was the last session so we tell monitors when
                # the last session is removed (and do not repeat that event
                # unlike the RUNNING event that we want to periodically send)
                if len(self._sessions) == 0:
                    events.append(f"{CONSTS.SESSION.NONE}")

            if len(self._sessions) > 0:
                # There are active sessions let monitors know but avoid
                # sending this event too frequently (no more than
                # CONSTS.EVENTS.INTERVAL)
                if (
                        events
                        or self._last_event is None
                        or (now - self._last_event) >= CONSTS.EVENTS.INTERVAL
                ):
                    events.append(f"{CONSTS.SESSION.RUNNING}")

            # If there are events to send then remember when we are sending
            # them
            if events:
                self._last_event = now

        # Release the target if the session owning the lock is idle
        self._lock_activity(session, now)

        # Send event sessions generated above
        for e in events:
            self.notify(e)

        self.mtda.debug(4, f"session.check: {result}")
        return result

    def _lock_activity(self, session, now):
        """Release the target lock if its deadline has expired."""
        state = self.mtda.state
        state.expire_owner()

    def notify(self, info):
        self.mtda.debug(4, f"session.notify({info})")

        result = None
        if info is not None:
            for m in self._monitors:
                m.session_event(info)
            self.mtda.notify(CONSTS.EVENTS.SESSION, info)

        self.mtda.debug(4, f"session.notify: {result}")
        return result

    def monitor(self, monitor):
        self.mtda.debug(4, "session.monitor()")

        result = None
        with self._lock:
            self._monitors.append(monitor)

        self.mtda.debug(4, f"session.monitor: {result}")
        return result

    def _ping(self, session=None):
        self.mtda.debug(4, f"session._ping({session})")

        now = time.monotonic()
        result = False

        # Register new session
        session = as_session(session)
        if session is not None:
            if session not in self._sessions:
                self._new.append(session)
                result = True
            self._sessions[session] = now + self._session_timeout
            self._last_seen[session] = now

        self.mtda.debug(4, f"session._ping: {result}")
        return result

    def active_sessions(self, exclude=None):
        """(session, idle seconds) of the sessions active within the
        session timeout (whether or not check() already removed the
        expired ones), least idle first. The sessions of the owner of
        exclude (see Session.same_owner()) are left out."""
        exclude = as_session(exclude)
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

    def ping(self, session=None):
        with self._lock:
            self._ping(session)
        self._lock_activity(session, time.monotonic())

    def set_timeout(self, timeout, session=None):
        self.mtda.debug(4, f"session.set_timeout({timeout}, {session})")

        with self._lock:
            result = self._session_timeout
            self._session_timeout = timeout
            now = time.monotonic()
            for s in self._sessions:
                left = self._sessions[s] - now
                if left > timeout:
                    self._sessions[s] = now + timeout
        self.ping(session)

        self.mtda.debug(4, f"session.set_timeout: {result}")
        return result
