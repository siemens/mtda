# ---------------------------------------------------------------------------
# Unit tests for the key sequences of the keyboard
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import pytest

from mtda.keyboard.keys import NAMED_KEYS, press_key, send_keys, tokens, \
    vt_to_tokens


class Keyboard:
    """Keyboard recording the calls."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def record(*args):
            self.calls.append((name,) + args)
            return True
        return record


def test_send_keys_characters_and_special_keys():
    kbd = Keyboard()
    send_keys(kbd, 'a<esc><pgdn><home>b')
    assert kbd.calls == [('write', 'a'), ('esc',), ('pgdn',), ('home',),
                         ('write', 'b')]


def test_send_keys_combos():
    kbd = Keyboard()
    send_keys(kbd, '<ctrl-alt-f2><ctrl-c><shift-,><alt-shift-pgup>')
    assert kbd.calls == [
        ('f2', 1, True, False, True, False),
        ('press', 'c', 1, True, False, False, False),
        ('press', ',', 1, False, True, False, False),
        ('pgup', 1, False, True, True, False)]


def test_send_keys_unknown_tokens_are_typed():
    kbd = Keyboard()
    send_keys(kbd, '<foo>')
    assert kbd.calls == [('write', c) for c in '<foo>']


def test_press_key():
    kbd = Keyboard()
    press_key(kbd, '<end>', 2)
    press_key(kbd, 'x')
    assert kbd.calls == [('end', 2, False, False, False, False),
                         ('press', 'x', 1, False, False, False, False)]


def test_new_keys_are_named():
    for key in ('pgup', 'pgdn', 'home', 'end', 'delete'):
        assert NAMED_KEYS[key] == key


def test_tokens():
    assert tokens('a<esc><ctrl-x><foo>') == \
        ['a', '<esc>', '<ctrl-x>', '<', 'f', 'o', 'o', '>']


@pytest.mark.parametrize('data,expected', [
    (b'\x1b[A\x1b[B\x1b[C\x1b[D', '<up><down><right><left>'),
    (b'\x1bOA\x1bOD', '<up><left>'),
    (b'\r', '<enter>'),
    (b'\n', '<enter>'),
    (b'\r\n', '<enter>'),
    (b'\x1b', '<esc>'),
    (b'\x1b\x1b', '<esc><esc>'),
    (b'\x1bOP\x1bOQ\x1bOR\x1bOS', '<f1><f2><f3><f4>'),
    (b'\x1b[15~\x1b[17~\x1b[18~\x1b[19~', '<f5><f6><f7><f8>'),
    (b'\x1b[20~\x1b[21~\x1b[23~\x1b[24~', '<f9><f10><f11><f12>'),
    (b'\x1b[5~\x1b[6~', '<pgup><pgdn>'),
    (b'\x1b[3~', '<delete>'),
    (b'\x1b[H\x1b[1~', '<home><home>'),
    (b'\x1b[F\x1b[4~', '<end><end>'),
    (b'\t\x7f', '<tab><backspace>'),
    (b'ab C', 'ab C'),
    (b'a<b', 'a<shift-,>b'),
    (b'\x03', '<ctrl-c>'),
    ('é'.encode('utf-8'), 'é'),
    ('x', 'x'),
])
def test_vt_to_tokens(data, expected):
    assert vt_to_tokens(data) == expected


def test_vt_tokens_are_typed():
    kbd = Keyboard()
    send_keys(kbd, vt_to_tokens(b'<\x1b[6~'))
    assert kbd.calls == [('press', ',', 1, False, True, False, False),
                         ('pgdn',)]
