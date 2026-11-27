# ---------------------------------------------------------------------------
# Unit tests for the input sink of the video tunnels
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import pytest

from mtda.services.input import InputSink
from mtda.session_id import Session

from conftest import FakeKeyboard, attach_input, lock_target

OWNER = Session('alice', 'key-alice')
OTHER = Session('bob', 'key-bob')


class FakeMouse:
    def __init__(self):
        self.moves = []

    def move(self, x, y, buttons):
        self.moves.append((x, y, buttons))


@pytest.fixture
def sink(make_server):
    """(sink, service, logged messages) of a server."""
    s = make_server()
    attach_input(s, keyboard=FakeKeyboard(s.driver_ctx), mouse=FakeMouse())
    service = s.input_service
    logged = []
    sink = InputSink(s.state, service,
                     lambda level, msg: logged.append((level, msg)))
    return sink, service, s, logged


def test_unlocked(sink):
    sink, service, s, logged = sink
    sink.press('a', session=OTHER)
    sink.move(0.5, 0.25, 1, session=OTHER)
    assert service.keyboard.written == ['a']
    assert service.mouse.moves == [(0.5, 0.25, 1)]
    assert logged == []


def test_owner(sink):
    sink, service, s, logged = sink
    assert lock_target(s, OWNER) is True
    sink.press('b', ctrl=True, session=OWNER)
    sink.move(1.0, 0.0, 0, session=OWNER)
    assert service.keyboard.written == ['b']
    assert service.mouse.moves == [(1.0, 0.0, 0)]
    assert logged == []


def test_locked_out(sink):
    sink, service, s, logged = sink
    assert lock_target(s, OWNER) is True
    assert sink.press('a', session=OTHER) is None
    assert sink.move(0.5, 0.5, 1, session=OTHER) is None
    assert service.keyboard.written == []
    assert service.mouse.moves == []
    assert [level for level, _ in logged] == [1, 1]
    assert 'KeyboardPress' in logged[0][1]
    assert 'MouseMove' in logged[1][1]
    assert 'locked by alice' in logged[0][1]


@pytest.mark.parametrize('locked', [False, True])
def test_no_session(sink, locked):
    """Input without session is refused, locked or not."""
    sink, service, s, logged = sink
    if locked:
        assert lock_target(s, OWNER) is True
    sink.press('a', session=None)
    sink.move(0.5, 0.5, 1, session=None)
    assert service.keyboard.written == []
    assert service.mouse.moves == []
    assert len(logged) == 2
    assert all(level == 1 for level, _ in logged)
