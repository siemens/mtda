# ---------------------------------------------------------------------------
# Access control and session token validation for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import time
from mtda.state import Denied
from mtda.utils import lock_remaining
import mtda.constants as CONSTS


class LockDenied(Denied):
    """Refusal raised when the target is locked by another key. remaining
    is the number of seconds until the lock expires (None if unknown)."""

    def __init__(self, owner_name, deadline, reason=None, now=None):
        self.owner_name = owner_name
        self.deadline = deadline
        self.lock_reason = reason
        self.remaining = None
        msg = f"target is locked by {owner_name}"
        if isinstance(deadline, (int, float)):
            now = time.time() if now is None else now
            self.remaining = max(0, int(round(deadline - now)))
            msg += f" ({lock_remaining(self.remaining, reason)})"
        elif reason:
            msg += f" (reason: {reason})"
        super().__init__(msg)

    def metadata(self):
        """Trailing metadata describing the lock to the client (see
        mtda.utils.lock_from_metadata())."""
        items = [(CONSTS.SESSION.LOCK_OWNER, str(self.owner_name).encode())]
        if self.remaining is not None:
            items.append((CONSTS.SESSION.LOCK_REMAINING, str(self.remaining)))
        if self.lock_reason:
            items.append((CONSTS.SESSION.LOCK_REASON,
                          str(self.lock_reason).encode()))
        return tuple(items)


class KeyRequired(Denied):
    """Refusal raised when an anonymous session (no session key) tries to
    lock the target."""

    MESSAGE = "a session key is required to lock the target"

    def __init__(self):
        super().__init__(self.MESSAGE)


class TargetInUse(Denied):
    """Refusal raised when the target is locked while sessions of other
    keys are using it. users lists (name, why) for each of them, e.g.
    ("bob@pc2", "active 40s ago") or ("bob@pc2", "storage sd exported")."""

    def __init__(self, users):
        self.users = list(users)
        who = ', '.join(f"{name} ({why})" for name, why in self.users)
        super().__init__(f"target in use by {who}; force the lock to take "
                         "it over")


# RPCs permitted to every key while the target is locked: unlocking (the
# handler verifies the ownership) and read-only queries of the agent, the
# lock and the recorded status of the target, its outlets and storages
# (neither the console, video nor storage contents).
_ALWAYS_ALLOWED = frozenset({
    'TargetUnlock',
    'TargetOwner',
    'TargetLocked',
    'TargetStatus',
    'TargetUptime',
    'AgentVersion',
    'AgentInfo',
    'AgentStatus',
    'AgentSystem',
    'ConfigGet',
    'ConsoleList',
    'PowerList',
    'PowerStatus',
    'StorageList',
    'StorageStatus',
    'VideoFormat',
})


def check(state, session, rpc, now=None):
    """Check whether session is permitted to invoke rpc in state.

    Raises LockDenied if the target is locked, the caller is not the
    owner of the lock (see Session.same_owner()) and the rpc is not one
    of _ALWAYS_ALLOWED. A lock whose deadline has passed is not enforced,
    even if it was not released yet (see AgentState.expire_owner()).
    """
    if session is None:
        raise ValueError("missing session token")
    if hasattr(state, 'snapshot'):
        state = state.snapshot()
    owner = state.owner
    if owner is None:
        return
    now = time.time() if now is None else now
    if state.owner_deadline is not None and now >= state.owner_deadline:
        return
    if owner.same_owner(session):
        return
    if rpc in _ALWAYS_ALLOWED:
        return
    raise LockDenied(owner.name, state.owner_deadline,
                     reason=getattr(state, 'owner_reason', None), now=now)
