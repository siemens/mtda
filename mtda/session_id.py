# ---------------------------------------------------------------------------
# Session identifiers of MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------
#
# A session is sent over the wire as "<name>#<key>" (mtda-session gRPC
# metadata). Clients hold their Credentials (name and raw key); the agent
# replaces the key by a hash (key_id) keyed by a secret of its own and only
# deals with Session objects, which may be published (SESSION events) as
# "<name>#<key_id>" without revealing the key. Both are immutable: a changed
# key is a new session. This module is the only one parsing and formatting
# session strings.

import getpass
import hashlib
import hmac
import os
import socket
from dataclasses import dataclass, field
from typing import Optional, Tuple

import mtda.constants as CONSTS

SEPARATOR = '#'


def split_raw(raw: str) -> Tuple[str, Optional[str]]:
    """Split a session string into (name, key): key is None when raw has
    no '#' and may itself contain '#' (only the first one separates)."""
    if SEPARATOR in raw:
        name, key = raw.split(SEPARATOR, 1)
        return name, key
    return raw, None


def is_anonymous_key(key: Optional[str]) -> bool:
    """Whether a raw key makes a session anonymous: no key, an empty one or
    the default key of the clients that did not configure one."""
    return not key or key == CONSTS.SESSION.DEFAULT_KEY


def sanitize_name(name: str) -> str:
    """Name restricted to printable ASCII without spaces ('mtda' if none is
    left)."""
    name = ''.join(c for c in name if c.isascii() and c.isprintable())
    return name.replace(' ', '') or 'mtda'


def local_user() -> str:
    """User running the client: the user who invoked sudo rather than root
    when run with sudo."""
    user = os.getenv('SUDO_USER') or os.getenv('USER')
    if not user:
        try:
            user = getpass.getuser()
        except Exception:
            user = None
    return user or 'mtda'


def default_name() -> str:
    """Session name stable for the user on this machine: <user>@<host>."""
    return sanitize_name(f'{local_user()}@{socket.gethostname()}')


@dataclass(frozen=True)
class Credentials:
    """Client side session: name and raw key (None when the session string
    had no '#'). The key is never shown by repr()."""

    name: str
    key: Optional[str] = field(default=CONSTS.SESSION.DEFAULT_KEY,
                               repr=False)

    @classmethod
    def from_wire(cls, raw: str) -> 'Credentials':
        name, key = split_raw(raw)
        return cls(name, key)

    @classmethod
    def resolve(cls, key: Optional[str] = None,
                config_key: Optional[str] = None,
                name: Optional[str] = None) -> 'Credentials':
        """Credentials of the client: $MTDA_SESSION if set, otherwise name
        (<user>@<host> by default) with the first key set among key,
        $MTDA_SESSION_KEY, config_key and the default key."""
        session = os.getenv('MTDA_SESSION')
        if session:
            return cls.from_wire(session)
        key = (key or
               os.getenv('MTDA_SESSION_KEY') or
               config_key or
               CONSTS.SESSION.DEFAULT_KEY)
        if name is None:
            name = default_name()
        return cls(name, key)

    @property
    def anonymous(self) -> bool:
        return is_anonymous_key(self.key)

    def to_wire(self) -> str:
        if self.key is None:
            return self.name
        return f'{self.name}{SEPARATOR}{self.key}'

    def __repr__(self):
        key = None if self.key is None else '***'
        return f'Credentials(name={self.name!r}, key={key!r})'


def to_wire(session) -> Optional[str]:
    """Wire form of Credentials, a session string being passed unchanged
    (None if no session)."""
    if isinstance(session, Credentials):
        return session.to_wire()
    return session


@dataclass(frozen=True)
class Session:
    """Agent side session: name and key_id, the hash of the key (or
    CONSTS.SESSION.ANONYMOUS). verified tells whether the name is an
    identity verified by the reverse proxy; it does not take part in
    comparisons."""

    name: str
    key_id: str = CONSTS.SESSION.ANONYMOUS
    verified: bool = field(default=False, compare=False)

    @staticmethod
    def hash_key(key: Optional[str], secret: bytes) -> str:
        """key_id of a raw key for the secret of the agent."""
        if is_anonymous_key(key):
            return CONSTS.SESSION.ANONYMOUS
        digest = hmac.new(secret, key.encode(), hashlib.sha256).hexdigest()
        return digest[:16]

    @classmethod
    def from_wire(cls, raw: str, secret: bytes,
                  identity: Optional[str] = None) -> 'Session':
        """Session of a caller sending raw ("<name>#<key>"): identity, when
        given, is the verified identity of the caller and replaces the name
        it gave."""
        if raw is None:
            raise ValueError("missing session token")
        name, key = split_raw(raw)
        verified = identity is not None
        if verified:
            name = identity
        return cls(name, cls.hash_key(key, secret), verified)

    @classmethod
    def parse(cls, published: str) -> 'Session':
        """Session from its published form "<name>#<key_id>"; a string
        without '#' (or with an empty key_id) is anonymous."""
        name, key_id = split_raw(published)
        return cls(name, key_id or CONSTS.SESSION.ANONYMOUS)

    @property
    def anonymous(self) -> bool:
        return self.key_id == CONSTS.SESSION.ANONYMOUS

    def same_owner(self, other: Optional['Session']) -> bool:
        """Whether other belongs to the same owner: same key_id and, for
        anonymous sessions, same name."""
        if not isinstance(other, Session):
            return False
        if self.key_id != other.key_id:
            return False
        if self.anonymous:
            return self.name == other.name
        return True

    def __str__(self):
        return f'{self.name}{SEPARATOR}{self.key_id}'


def as_session(session) -> Optional[Session]:
    """Session from a Session, a published session string or None
    (transitional, until all callers pass Session objects)."""
    if session is None or isinstance(session, Session):
        return session
    if isinstance(session, str):
        return Session.parse(session)
    raise TypeError(f"not a session: {session!r}")
