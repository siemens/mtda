# ---------------------------------------------------------------------------
# Unit tests for the session identifiers (Credentials, Session)
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import dataclasses

import pytest

import mtda.constants as CONSTS
from mtda.grpc.gate import derive_session
from mtda.session_id import (Credentials, Session, as_session,
                             default_name, sanitize_name, split_raw, to_wire)

SECRET = b'0123456789abcdef0123456789abcdef'
ANONYMOUS = CONSTS.SESSION.ANONYMOUS


def test_split_raw():
    assert split_raw('alice@pc#key') == ('alice@pc', 'key')
    assert split_raw('alice@pc#k#ey') == ('alice@pc', 'k#ey')
    assert split_raw('alice@pc#') == ('alice@pc', '')
    assert split_raw('ci-job-42') == ('ci-job-42', None)


# Credentials

def test_credentials_wire_round_trip():
    for raw in ('alice@pc#secret', 'alice@pc#k#ey', 'ci-job-42',
                'alice@pc#', 'alice@pc#default'):
        assert Credentials.from_wire(raw).to_wire() == raw


def test_credentials_anonymous():
    assert Credentials('alice@pc').anonymous
    assert Credentials('alice@pc', CONSTS.SESSION.DEFAULT_KEY).anonymous
    assert Credentials('alice@pc', '').anonymous
    assert Credentials.from_wire('ci-job-42').anonymous
    assert not Credentials('alice@pc', 'secret').anonymous


def test_credentials_repr_hides_key():
    creds = Credentials('alice@pc', 'mysecret')
    assert 'mysecret' not in repr(creds)
    assert 'alice@pc' in repr(creds)


def test_credentials_immutable():
    creds = Credentials('alice@pc', 'secret')
    with pytest.raises(dataclasses.FrozenInstanceError):
        creds.key = 'other'


def test_to_wire():
    assert to_wire(Credentials('alice@pc', 'secret')) == 'alice@pc#secret'
    assert to_wire(Credentials.from_wire('ci-job-42')) == 'ci-job-42'
    assert to_wire('alice@pc#secret') == 'alice@pc#secret'
    assert to_wire(None) is None


@pytest.fixture
def machine(monkeypatch):
    import socket
    monkeypatch.delenv('MTDA_SESSION', raising=False)
    monkeypatch.delenv('MTDA_SESSION_KEY', raising=False)
    monkeypatch.delenv('SUDO_USER', raising=False)
    monkeypatch.setenv('USER', 'alice')
    monkeypatch.setattr(socket, 'gethostname', lambda: 'laptop')


def test_credentials_resolve_precedence(machine, monkeypatch):
    assert Credentials.resolve().to_wire() == 'alice@laptop#default'
    assert Credentials.resolve(config_key='cfg').key == 'cfg'
    monkeypatch.setenv('MTDA_SESSION_KEY', 'env')
    assert Credentials.resolve(config_key='cfg').key == 'env'
    assert Credentials.resolve(key='arg', config_key='cfg').key == 'arg'
    assert Credentials.resolve(key='arg', name='me').to_wire() == 'me#arg'


def test_credentials_resolve_session_env(machine, monkeypatch):
    monkeypatch.setenv('MTDA_SESSION', 'ci-job-42')
    assert Credentials.resolve(key='arg').to_wire() == 'ci-job-42'
    monkeypatch.setenv('MTDA_SESSION', 'ci#secret')
    creds = Credentials.resolve(key='arg')
    assert (creds.name, creds.key) == ('ci', 'secret')


def test_default_name(machine, monkeypatch):
    import socket
    assert default_name() == 'alice@laptop'
    monkeypatch.setattr(socket, 'gethostname', lambda: 'lap top\u00e9')
    assert default_name() == 'alice@laptop'
    assert sanitize_name(' \u00e9 ') == 'mtda'


# Session

def test_session_hash_matches_derive_session():
    for key in ('secret', 'k#ey', 'x'):
        session = Session.from_wire(f'alice@pc#{key}', SECRET)
        assert str(session) == derive_session('alice@pc', key, SECRET)
        assert len(session.key_id) == 16
        assert session.key_id != key


def test_session_anonymous():
    for raw in ('alice@pc', 'alice@pc#', 'alice@pc#default'):
        session = Session.from_wire(raw, SECRET)
        assert session.anonymous
        assert session.key_id == ANONYMOUS
        assert str(session) == f'alice@pc#{ANONYMOUS}'
    assert not Session.from_wire('alice@pc#secret', SECRET).anonymous


def test_session_without_separator_is_anonymous():
    session = Session.parse('ci-job-42')
    assert session == Session('ci-job-42', ANONYMOUS)
    assert session.anonymous
    assert Session.parse('ci-job-42#') == session


def test_session_parse_round_trip():
    session = Session.from_wire('alice@pc#secret', SECRET)
    assert Session.parse(str(session)) == session


def test_session_never_holds_key():
    session = Session.from_wire('alice@pc#mysecret', SECRET)
    assert 'mysecret' not in str(session)
    assert 'mysecret' not in repr(session)
    assert {f.name for f in dataclasses.fields(session)} == {
        'name', 'key_id', 'verified'}


def test_session_identity():
    session = Session.from_wire('alice@pc#secret', SECRET,
                                identity='cert:alice')
    assert session.name == 'cert:alice'
    assert session.verified
    assert not Session.from_wire('alice@pc#secret', SECRET).verified


def test_session_from_wire_none():
    with pytest.raises(ValueError):
        Session.from_wire(None, SECRET)


def test_session_secret_changes_key_id():
    a = Session.from_wire('alice@pc#secret', SECRET)
    b = Session.from_wire('alice@pc#secret', b'another secret')
    assert a.key_id != b.key_id


def test_session_hashable():
    a = Session.from_wire('alice@pc#secret', SECRET)
    b = Session.from_wire('alice@pc#secret', SECRET)
    c = Session.from_wire('alice@pc#other', SECRET)
    assert a == b and hash(a) == hash(b)
    assert a != c
    assert {a: 1}[b] == 1
    assert len({a, b, c}) == 2


def test_session_immutable():
    session = Session('alice@pc', 'abc')
    with pytest.raises(dataclasses.FrozenInstanceError):
        session.key_id = 'def'


def test_same_owner():
    alice = Session.from_wire('alice@pc#secret', SECRET)
    alice_web = Session.from_wire('web@10.0.0.1#secret', SECRET)
    other = Session.from_wire('alice@pc#other', SECRET)
    assert alice.same_owner(alice_web)
    assert alice_web.same_owner(alice)
    assert not alice.same_owner(other)
    assert not alice.same_owner(None)
    assert not alice.same_owner('alice@pc#secret')


def test_same_owner_anonymous():
    alice = Session.from_wire('alice@pc', SECRET)
    alice2 = Session.from_wire('alice@pc#default', SECRET)
    bob = Session.from_wire('bob@pc2#default', SECRET)
    assert alice.same_owner(alice2)
    assert not alice.same_owner(bob)
    assert not bob.same_owner(alice)


def test_as_session():
    session = Session('alice@pc', 'abc')
    assert as_session(None) is None
    assert as_session(session) is session
    assert as_session('alice@pc#abc') == session
    assert as_session('ci-job-42') == Session('ci-job-42', ANONYMOUS)
    with pytest.raises(TypeError):
        as_session(42)
