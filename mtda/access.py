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
from mtda.session_id import as_session, split_raw
from mtda.state import Denied


def split_session(session):
    """Split a raw session identifier (<name>#<key>) into (name, key).

    Raises ValueError("missing session token") if session is None, empty,
    has no '#' separator, or has an empty token.
    """
    if not session or not isinstance(session, str):
        raise ValueError("missing session token")
    name, key = split_raw(session)
    if not key:
        raise ValueError("missing session token")
    return name, key


class LockDenied(Denied):
    """Refusal raised when the target is locked by another key."""

    def __init__(self, owner_name, deadline, reason=None):
        self.owner_name = owner_name
        self.deadline = deadline
        self.lock_reason = reason
        if isinstance(deadline, (int, float)):
            time_str = time.strftime('%Y-%m-%d %H:%M:%S',
                                     time.localtime(deadline))
        else:
            time_str = str(deadline)
        msg = f"target is locked by {owner_name} until {time_str}"
        if reason:
            msg += f" (reason: {reason})"
        super().__init__(msg)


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
# handler verifies the ownership) and querying the lock owner (read-only).
_ALWAYS_ALLOWED = frozenset({'TargetUnlock', 'TargetOwner'})


def check(state, session, rpc):
    """Check whether session is permitted to invoke rpc in state.

    Raises LockDenied if the target is locked, the caller is not the
    owner of the lock (see Session.same_owner()) and the rpc is neither
    TargetUnlock nor TargetOwner.
    """
    session = as_session(session)
    if session is None:
        raise ValueError("missing session token")
    if hasattr(state, 'snapshot'):
        state = state.snapshot()
    owner = state.owner
    if owner is None:
        return
    if owner.same_owner(session):
        return
    if rpc in _ALWAYS_ALLOWED:
        return
    raise LockDenied(owner.name, state.owner_deadline,
                     reason=getattr(state, 'owner_reason', None))
