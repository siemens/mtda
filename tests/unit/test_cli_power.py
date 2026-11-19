# ---------------------------------------------------------------------------
# Unit tests for the power commands of mtda-cli
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import sys
from types import SimpleNamespace

import pytest
from test_cli_storage import FakeClient, mtda_cli  # noqa: F401


@pytest.fixture
def app(mtda_cli):  # noqa: F811
    app = mtda_cli.Application()
    app.agent = FakeClient()
    app.remote = 'agent'
    return app


def _parse(app, monkeypatch, *argv):
    """Arguments of the command line, the command being recorded instead
    of run."""
    parsed = []
    monkeypatch.setattr(sys, 'argv', ['mtda-cli', '-r', '192.0.2.1'] +
                        list(argv))
    monkeypatch.setattr(app, 'power_cmd',
                        lambda args: parsed.append(args) or 0)
    monkeypatch.setattr(app, 'target_cmd',
                        lambda args: parsed.append(args) or 0)
    with pytest.raises(SystemExit) as e:
        app.main()
    return e.value.code, parsed


@pytest.mark.parametrize('subcommand', ['on', 'off', 'toggle', 'status'])
def test_power_parses_outlet(app, monkeypatch, subcommand):
    code, parsed = _parse(app, monkeypatch, 'power', subcommand, 'psu2')
    assert code == 0
    assert (parsed[0].subcommand, parsed[0].name) == (subcommand, 'psu2')


def test_power_requires_outlet(app, monkeypatch, capsys):
    code, _ = _parse(app, monkeypatch, 'power', 'on')
    assert code == 2
    assert 'NAME' in capsys.readouterr().err


@pytest.mark.parametrize('argv', [('target', '-n', 'psu', 'on'),
                                  ('target', 'list')])
def test_target_has_no_outlets(app, monkeypatch, argv):
    code, _ = _parse(app, monkeypatch, *argv)
    assert code == 2


def test_power_on_off(app):
    app.agent.results.update(power_on=True, power_off=False)
    assert app.power_cmd(SimpleNamespace(subcommand='on', name='psu')) == 0
    assert app.power_cmd(SimpleNamespace(subcommand='off', name='psu')) == 1
    assert app.agent.calls == [('power_on', ('psu',), {}),
                               ('power_off', ('psu',), {})]


def test_power_status_and_toggle(app, capsys):
    statuses = iter(['OFF', 'ON'])
    app.agent.results.update(power_status=lambda name: next(statuses),
                             power_toggle='ON')
    assert app.power_cmd(SimpleNamespace(subcommand='toggle',
                                         name='probe')) == 0
    assert capsys.readouterr().out == 'OFF -> ON\n'
    app.agent.results['power_status'] = 'ON'
    assert app.power_cmd(SimpleNamespace(subcommand='status',
                                         name='probe')) == 0
    assert capsys.readouterr().out == 'ON\n'


def test_power_list(app, capsys):
    app.agent.results['power_list'] = [('psu1', 'gpio', True, 'ON'),
                                       ('probe', 'usbrelay', False, 'OFF')]
    assert app.power_cmd(SimpleNamespace(subcommand='list')) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split() for line in lines] == [
        ['NAME', 'DRIVER', 'FOLLOW', 'STATUS'],
        ['psu1', 'gpio', 'yes', 'ON'],
        ['probe', 'usbrelay', 'no', 'OFF']]
    # columns are aligned
    assert lines[1].index('gpio') == lines[2].index('usbrelay')


def test_power_unknown_outlet_reported(app, capsys):
    app.agent.results['power_on'] = RuntimeError("unknown power outlet 'x'")
    assert app.power_cmd(SimpleNamespace(subcommand='on', name='x')) == 1
    assert capsys.readouterr().err == "unknown power outlet 'x'\n"


def test_target_commands_take_no_outlet(app):
    app.agent.results.update(target_on=True, target_off=True,
                             target_status='OFF')
    assert app.target_cmd(SimpleNamespace(subcommand='on')) == 0
    assert app.target_cmd(SimpleNamespace(subcommand='off')) == 0
    assert app.agent.calls == [('target_on', (), {}),
                               ('target_off', (), {})]


def test_outlet_info(app, capsys):
    app.agent.results['power_list'] = [('psu1', 'gpio', True, 'ON')]
    app._outlet_info(app.agent)
    assert capsys.readouterr().out == 'Power psu1     : ON\r\n'


def test_target_lock_parsing(app, monkeypatch):
    code, parsed = _parse(app, monkeypatch, 'target', 'lock', '-d', '45', '-r', 'flashing', '-k', 'mykey')
    assert code == 0
    assert len(parsed) == 1
    args = parsed[0]
    assert args.subcommand == 'lock'
    assert args.duration == 45
    assert args.reason == 'flashing'
    assert args.key == 'mykey'


def test_target_status_output_with_reason(app, capsys):
    app.agent.results['target_status'] = 'OFF'
    app.agent.results['target_owner'] = ('alice@host', 120, 'kernel debugging')
    assert app.target_status() == 0
    assert 'OFF (locked by alice@host, 120s remaining, reason: kernel debugging)\n' in capsys.readouterr().out


def test_target_locked_output_with_reason(app, capsys):
    app.agent.results['target_owner'] = ('bob@laptop', 300, 'flashing image')
    app.agent.results['session_identity'] = 'bennie@host'
    assert app.target_locked() == 0
    assert 'locked by bob@laptop (300s remaining, reason: flashing image)\n' in capsys.readouterr().out
