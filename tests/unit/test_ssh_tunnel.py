# ---------------------------------------------------------------------------
# Unit tests for the SSH tunnels of the client
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import json
import logging
import os
import shutil
import socket
import stat
import subprocess

import pytest

import mtda.constants as CONSTS
from fake_ssh import running
from mtda.ssh import SshError, SshTunnel

FAKE_SSH = os.path.join(os.path.dirname(__file__), 'fake_ssh.py')


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    path = tmp_path / 'ssh'
    shutil.copy(FAKE_SSH, path)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    for name in ('FAKE_SSH_MODE', 'FAKE_SSH_STDERR', 'FAKE_SSH_STATE', 'FAKE_SSH_ARGV'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv('SUDO_USER', raising=False)
    return str(path)


@pytest.fixture
def tunnels():
    created = []
    yield created
    for tunnel in created:
        tunnel.close()


def make(tunnels, command, host='lab1', dest='localhost', port=5556, **kwargs):
    tunnel = SshTunnel(host, dest, port, command=command, **kwargs)
    tunnels.append(tunnel)
    return tunnel


def pid_of(tunnel):
    """pid of the fake ssh running in the background for tunnel."""
    with open(tunnel.control) as f:
        return int(f.read())


def test_argv():
    argv = SshTunnel('user@lab1', 'localhost', 5556)._argv(40000, '/tmp/x/ctl')
    assert argv[0] == CONSTS.SSH.COMMAND
    assert argv[-2:] == ['--', 'user@lab1']
    assert '-f' in argv
    assert 'ExitOnForwardFailure=yes' in argv
    assert 'ControlMaster=yes' in argv
    assert 'ControlPath=/tmp/x/ctl' in argv
    assert 'ControlPersist=no' in argv
    assert argv[argv.index('-L') + 1] == '127.0.0.1:40000:localhost:5556'
    assert argv.index('-L') < argv.index('--')


def test_argv_ipv6():
    argv = SshTunnel('lab1', '::1', 5556)._argv(40000, '/tmp/x/ctl')
    assert argv[argv.index('-L') + 1] == '127.0.0.1:40000:[::1]:5556'


def test_control_argv():
    argv = SshTunnel('user@lab1', 'localhost', 5556)._control_argv('/tmp/x/ctl', 'exit')
    assert argv[1:] == ['-o', 'ControlPath=/tmp/x/ctl', '-O', 'exit',
                        '--', 'user@lab1']


@pytest.mark.parametrize('host', ['', None, '-oProxyCommand=touch /tmp/x', '-v'])
def test_invalid_host(host):
    with pytest.raises(SshError):
        SshTunnel(host, 'localhost', 5556)


def test_missing_command(tmp_path):
    tunnel = SshTunnel('lab1', 'localhost', 5556, command=str(tmp_path / 'no-ssh'))
    with pytest.raises(SshError, match='openssh-client'):
        tunnel.open()
    assert tunnel.control is None


def test_open_close(fake_ssh, tunnels, tmp_path, monkeypatch):
    argv_file = tmp_path / 'argv.json'
    monkeypatch.setenv('FAKE_SSH_ARGV', str(argv_file))
    tunnel = make(tunnels, fake_ssh, host='user@lab1', dest='10.0.0.5', port=7000)
    port = tunnel.open()
    assert port == tunnel.port
    assert tunnel.alive
    with socket.create_connection((CONSTS.SSH.LOOPBACK, port), timeout=2):
        pass
    argv = json.loads(argv_file.read_text())
    assert argv[-2:] == ['--', 'user@lab1']
    assert argv[argv.index('-L') + 1] == f'127.0.0.1:{port}:10.0.0.5:7000'
    pid = pid_of(tunnel)
    directory = os.path.dirname(tunnel.control)
    tunnel.close()
    assert not running(pid)
    assert not os.path.exists(directory)
    assert not tunnel.alive
    assert tunnel.port is None


def test_open_twice(fake_ssh, tunnels):
    tunnel = make(tunnels, fake_ssh)
    port = tunnel.open()
    pid = pid_of(tunnel)
    assert tunnel.open() == port
    assert pid_of(tunnel) == pid


def test_open_again_once_stopped(fake_ssh, tunnels):
    """A tunnel whose ssh stopped is set up again."""
    import signal
    tunnel = make(tunnels, fake_ssh)
    tunnel.open()
    pid = pid_of(tunnel)
    os.kill(pid, signal.SIGTERM)
    tunnel.open()
    assert tunnel.alive
    assert pid_of(tunnel) != pid


def test_context_manager(fake_ssh):
    with SshTunnel('lab1', 'localhost', 5556, command=fake_ssh) as tunnel:
        pid = pid_of(tunnel)
        assert tunnel.alive
    assert not running(pid)


def test_close_twice(fake_ssh, tunnels):
    tunnel = make(tunnels, fake_ssh)
    tunnel.open()
    tunnel.close()
    tunnel.close()
    assert tunnel.control is None


def test_close_not_opened():
    SshTunnel('lab1', 'localhost', 5556).close()


def test_fail(fake_ssh, tunnels, monkeypatch):
    monkeypatch.setenv('FAKE_SSH_MODE', 'fail')
    monkeypatch.setenv('FAKE_SSH_STDERR',
                       'ssh: Could not resolve hostname lab1: Name or service not known')
    tunnel = make(tunnels, fake_ssh)
    with pytest.raises(SshError) as err:
        tunnel.open()
    assert 'Could not resolve hostname lab1' in str(err.value)
    assert 'exit 255' in str(err.value)
    assert tunnel.control is None
    assert tunnel._dir is None


def test_fail_with_listener_on_port(fake_ssh, tunnels, monkeypatch):
    """Something answering on the local port does not make a tunnel: only
    the outcome of ssh counts."""
    import mtda.ssh
    listener = socket.socket()
    listener.bind((CONSTS.SSH.LOOPBACK, 0))
    listener.listen(1)
    monkeypatch.setattr(mtda.ssh, '_free_port', lambda: listener.getsockname()[1])
    monkeypatch.setenv('FAKE_SSH_MODE', 'fail')
    monkeypatch.setenv('FAKE_SSH_STDERR', 'ssh: connect to host lab1 port 22: '
                                          'No route to host')
    tunnel = make(tunnels, fake_ssh)
    try:
        with pytest.raises(SshError, match='No route to host'):
            tunnel.open()
    finally:
        listener.close()


def test_port_in_use_retried(fake_ssh, tunnels, tmp_path, monkeypatch):
    state = tmp_path / 'state'
    monkeypatch.setenv('FAKE_SSH_MODE', 'inuse')
    monkeypatch.setenv('FAKE_SSH_STATE', str(state))
    tunnel = make(tunnels, fake_ssh)
    port = tunnel.open()
    assert state.exists()
    assert tunnel.alive
    with socket.create_connection((CONSTS.SSH.LOOPBACK, port), timeout=2):
        pass


def test_port_in_use_new_control(fake_ssh, tunnels, tmp_path, monkeypatch):
    """Each attempt gets a control socket of its own (in the same directory)."""
    monkeypatch.setenv('FAKE_SSH_MODE', 'inuse')
    monkeypatch.setenv('FAKE_SSH_STATE', str(tmp_path / 'state'))
    tunnel = make(tunnels, fake_ssh)
    port = tunnel.open()
    assert tunnel.control == os.path.join(tunnel._dir, f'ctl-{port}')


def test_port_in_use_gives_up(fake_ssh, tunnels, monkeypatch):
    monkeypatch.setenv('FAKE_SSH_MODE', 'fail')
    monkeypatch.setenv('FAKE_SSH_STDERR', 'bind [127.0.0.1]:1: Address already in use')
    tunnel = make(tunnels, fake_ssh)
    with pytest.raises(SshError, match='no free local port'):
        tunnel.open()


def test_timeout(fake_ssh, tunnels, monkeypatch, tmp_path):
    """ssh never getting connected fails once timed out (and is stopped)."""
    monkeypatch.setenv('FAKE_SSH_MODE', 'hang')
    tunnel = make(tunnels, fake_ssh, timeout=0.5)
    started = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        started.append(proc)
        return proc

    monkeypatch.setattr(subprocess, 'Popen', popen)
    with pytest.raises(SshError, match='failed: no connection after 0.5 seconds'):
        tunnel.open()
    assert len(started) == 1
    assert started[0].poll() is not None
    assert tunnel.control is None
    assert tunnel._dir is None


def test_debug(fake_ssh, tunnels, caplog):
    caplog.set_level(logging.DEBUG, logger='mtda.ssh')
    tunnel = make(tunnels, fake_ssh)
    port = tunnel.open()
    records = [(r.levelno, r.getMessage()) for r in caplog.records]
    assert any(level == logging.DEBUG and '-L' in msg for level, msg in records)
    assert (logging.INFO, f'ssh tunnel: 127.0.0.1:{port} -> localhost:5556 '
                          'via lab1') in records


def test_output_logged(fake_ssh, tunnels, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger='mtda.ssh')
    monkeypatch.setenv('FAKE_SSH_MODE', 'fail')
    monkeypatch.setenv('FAKE_SSH_STDERR', 'ssh: Could not resolve hostname lab1')
    tunnel = make(tunnels, fake_ssh)
    with pytest.raises(SshError, match='Could not resolve hostname lab1'):
        tunnel.open()
    assert (logging.DEBUG, 'ssh: ssh: Could not resolve hostname lab1') in \
        [(r.levelno, r.getMessage()) for r in caplog.records]


def test_port_in_use_retried_when_debugging(fake_ssh, tunnels, tmp_path,
                                            monkeypatch, caplog):
    """The output of ssh is still checked when shown."""
    caplog.set_level(logging.DEBUG, logger='mtda.ssh')
    monkeypatch.setenv('FAKE_SSH_MODE', 'inuse')
    monkeypatch.setenv('FAKE_SSH_STATE', str(tmp_path / 'state'))
    tunnel = make(tunnels, fake_ssh)
    tunnel.open()
    assert tunnel.alive
    assert any('taken' in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize('level,shown,hidden', [
    (0, [], ['ssh tunnel']),
    (1, ['mtda-cli: ssh tunnel: 127.0.0.1:'], ['ExitOnForwardFailure']),
    (2, ['mtda-cli: ssh tunnel: 127.0.0.1:', 'ExitOnForwardFailure'], []),
])
def test_client_messages(fake_ssh, monkeypatch, write_config, capfd, level,
                         shown, hidden):
    """What the client prints depends on the debug level of mtda-cli, not
    on the debug setting of [main] (for the agent)."""
    from mtda.cli import logs
    from mtda.client import Client
    logs.setup(level)
    monkeypatch.setattr(CONSTS.SSH, 'COMMAND', fake_ssh)
    c = Client(None, session='unit', ssh='lab1',
               config_files=write_config('[main]\ndebug = 2\n'))
    c.stop()
    err = capfd.readouterr().err
    for text in shown:
        assert text in err
    for text in hidden:
        assert text not in err
    if not shown:
        assert err == ''


def test_probe_reaches_destination(fake_ssh, tunnels):
    tunnel = make(tunnels, fake_ssh, probe=True)
    assert tunnel.open() == tunnel.port
    assert tunnel.alive


def test_probe_unreachable_destination(fake_ssh, tunnels, monkeypatch):
    monkeypatch.setenv('FAKE_SSH_MODE', 'unreachable')
    tunnel = make(tunnels, fake_ssh, dest='10.0.0.5', port=7000, probe=True)
    with pytest.raises(SshError) as exc:
        tunnel.open()
    assert 'connected to lab1 via ssh but could not reach 10.0.0.5:7000' \
        in str(exc.value)
    assert not tunnel.alive
    assert tunnel.control is None


def test_probe_silent_destination(fake_ssh, tunnels, monkeypatch):
    """A destination waiting for the client to talk first (e.g. TLS) is
    not conclusive: the tunnel is used."""
    monkeypatch.setenv('FAKE_SSH_MODE', 'silent')
    monkeypatch.setattr(CONSTS.SSH, 'PROBE_TIMEOUT', 0.2)
    tunnel = make(tunnels, fake_ssh, probe=True)
    assert tunnel.open() == tunnel.port


def test_probe_port_not_forwarded():
    """A local port nothing listens on is not blamed on the SSH host."""
    import mtda.ssh
    tunnel = SshTunnel('lab1', 'localhost', 5556)
    with pytest.raises(SshError, match='not forwarded') as exc:
        tunnel._probe(mtda.ssh._free_port())
    assert isinstance(exc.value.__cause__, ConnectionRefusedError)


def test_unknown_sudo_user(fake_ssh, tunnels, monkeypatch, caplog):
    """An unknown SUDO_USER is warned about, ssh then running as root."""
    monkeypatch.setattr(os, 'geteuid', lambda: 0)
    monkeypatch.setenv('SUDO_USER', 'mtda-no-such-user')
    tunnel = make(tunnels, fake_ssh)
    assert tunnel._user == {}
    assert any(r.levelno == logging.WARNING and 'mtda-no-such-user' in r.getMessage()
               for r in caplog.records)
    tunnel.open()
    assert tunnel.alive


def test_no_probe(fake_ssh, tunnels, monkeypatch):
    monkeypatch.setenv('FAKE_SSH_MODE', 'unreachable')
    tunnel = make(tunnels, fake_ssh)
    assert tunnel.open() == tunnel.port


def test_client_through_tunnel(fake_ssh, monkeypatch, write_config):
    from mtda.client import Client
    monkeypatch.setattr(CONSTS.SSH, 'COMMAND', fake_ssh)
    c = Client(None, session='unit', config_files=write_config(''), ssh='lab1')
    try:
        tunnel = c._tunnel
        pid = pid_of(tunnel)
        assert tunnel.alive
        assert c.config.endpoint == (CONSTS.SSH.LOOPBACK, tunnel.port)
    finally:
        c.stop()
    assert not running(pid)
    assert c._tunnel is None


def test_client_tunnel_failure(fake_ssh, monkeypatch, write_config):
    from mtda.client import Client
    monkeypatch.setattr(CONSTS.SSH, 'COMMAND', fake_ssh)
    monkeypatch.setenv('FAKE_SSH_MODE', 'fail')
    monkeypatch.setenv('FAKE_SSH_STDERR', 'Could not resolve hostname lab1')
    with pytest.raises(SshError, match='Could not resolve hostname lab1'):
        Client(None, session='unit', config_files=write_config(''), ssh='lab1')


def test_client_agent_unreachable(fake_ssh, monkeypatch, write_config):
    """Without TLS, an agent the SSH host cannot reach is reported when
    the tunnel is opened."""
    from mtda.client import Client
    monkeypatch.setattr(CONSTS.SSH, 'COMMAND', fake_ssh)
    monkeypatch.setenv('FAKE_SSH_MODE', 'unreachable')
    with pytest.raises(SshError, match='could not reach localhost:5556'):
        Client(None, session='unit', config_files=write_config(''), ssh='lab1')
