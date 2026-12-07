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
import signal
import socket
import stat
import subprocess
import time

import pytest

import mtda.constants as CONSTS
from fake_ssh import pids, running
from mtda.ssh import SshError, SshTunnel

FAKE_SSH = os.path.join(os.path.dirname(__file__), 'fake_ssh.py')


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    path = tmp_path / 'ssh'
    shutil.copy(FAKE_SSH, path)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    for name in ('FAKE_SSH_MODE', 'FAKE_SSH_STDERR', 'FAKE_SSH_ARGV',
                 'FAKE_SSH_CONFIG'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv('SUDO_USER', raising=False)
    return str(path)


@pytest.fixture
def argv_log(tmp_path, monkeypatch):
    """Arguments of the ssh commands run, in order."""
    path = tmp_path / 'argv.jsonl'
    monkeypatch.setenv('FAKE_SSH_ARGV', str(path))

    def read():
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]
    return read


@pytest.fixture
def tunnels():
    created = []
    yield created
    for tunnel in created:
        tunnel.close()


@pytest.fixture
def busy_port():
    """Local port already open (e.g. by an ssh of the user)."""
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    sock.listen(8)
    yield sock.getsockname()[1]
    sock.close()


def make(tunnels, command, host='lab1', dest='localhost', port=5556, **kwargs):
    tunnel = SshTunnel(host, dest, port, command=command, **kwargs)
    tunnels.append(tunnel)
    return tunnel


def started(tunnel):
    """pids of the fake ssh processes running in the background for tunnel
    (the connection first)."""
    return pids(tunnel.control)


def connect(tunnel):
    """First byte sent through the tunnel."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(2)
        sock.connect(tunnel.path)
        return sock.recv(1)


def test_argv():
    argv = SshTunnel('user@lab1', 'localhost', 5556)._argv('/tmp/x/ctl')
    assert argv[0] == CONSTS.SSH.COMMAND
    assert argv[-2:] == ['--', 'user@lab1']
    for option in ('-f', '-N', '-n', 'ControlPath=/tmp/x/ctl',
                   'ClearAllForwardings=yes', 'ControlMaster=yes',
                   'ControlPersist=no', 'RemoteCommand=none', 'RequestTTY=no',
                   'PermitLocalCommand=no'):
        assert option in argv
    assert '-L' not in argv
    assert '-F' not in argv


def test_forward_argv():
    argv = SshTunnel('user@lab1', 'board1.lab', 7000)._forward_argv(
        '/tmp/x/ctl', '/tmp/x/agent.sock')
    assert argv[1:] == ['-F', '/dev/null', '-o', 'ControlPath=/tmp/x/ctl',
                        '-O', 'forward', '-L', '/tmp/x/agent.sock:board1.lab:7000',
                        '--', 'user@lab1']


def test_forward_argv_ipv6():
    argv = SshTunnel('lab1', 'fd00::5', 5556)._forward_argv('c', 's')
    assert 's:[fd00::5]:5556' in argv


def test_control_argv():
    argv = SshTunnel('user@lab1', 'localhost', 5556)._control_argv(
        '/tmp/x/ctl', 'exit')
    assert argv[1:] == ['-F', '/dev/null', '-o', 'ControlPath=/tmp/x/ctl',
                        '-O', 'exit', '--', 'user@lab1']


@pytest.mark.parametrize('host', ['', None, '-oProxyCommand=touch /tmp/x', '-v'])
def test_invalid_host(host):
    with pytest.raises(SshError):
        SshTunnel(host, 'localhost', 5556)


def test_no_destination():
    with pytest.raises(SshError, match='no destination'):
        SshTunnel('lab1', '', 5556)


def test_missing_command(tmp_path):
    tunnel = SshTunnel('lab1', 'localhost', 5556,
                       command=str(tmp_path / 'no-ssh'))
    with pytest.raises(SshError, match='openssh-client'):
        tunnel.open()
    assert tunnel.control is None


def test_open_close(fake_ssh, tunnels, argv_log):
    tunnel = make(tunnels, fake_ssh, host='user@lab1')
    target = tunnel.open()
    directory = os.path.dirname(tunnel.control)
    assert target == f'unix:{directory}/agent.sock'
    assert tunnel.path == f'{directory}/agent.sock'
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
    assert tunnel.alive
    assert connect(tunnel) == b'\0'
    argvs = argv_log()
    assert len(argvs) == 2
    assert '-f' in argvs[0] and argvs[0][-2:] == ['--', 'user@lab1']
    assert argvs[1][argvs[1].index('-O') + 1] == 'forward'
    processes = started(tunnel)
    assert len(processes) == 2
    tunnel.close()
    assert not any(running(pid) for pid in processes)
    assert not os.path.exists(directory)
    assert not tunnel.alive
    assert tunnel.path is None
    assert tunnel.target is None


def test_config_forwards_ignored(fake_ssh, tunnels, busy_port, monkeypatch):
    """The forwards of the SSH configuration are not set up: their ports
    being taken (e.g. by an ssh of the user to the same host) does not
    matter."""
    monkeypatch.setenv('FAKE_SSH_CONFIG',
                       f'localforward {busy_port} [localhost]:5556\n'
                       f'localforward {busy_port} [localhost]:80')
    tunnel = make(tunnels, fake_ssh)
    tunnel.open()
    assert connect(tunnel) == b'\0'


def test_fake_ssh_sets_up_config_forwards(fake_ssh, busy_port, monkeypatch):
    """Without the options of the tunnel, the fake ssh fails as ssh on the
    forwards of the configuration (the test above would be meaningless
    otherwise)."""
    monkeypatch.setenv('FAKE_SSH_CONFIG', f'localforward {busy_port} [localhost]:80')
    result = subprocess.run([fake_ssh, '-f', '-N', '--', 'lab1'],
                            capture_output=True, text=True)
    assert result.returncode == 255
    assert 'Address already in use' in result.stderr


def test_parallel_tunnels(fake_ssh, tunnels):
    first, second = make(tunnels, fake_ssh), make(tunnels, fake_ssh)
    first.open()
    second.open()
    assert first.path != second.path
    assert connect(first) == connect(second) == b'\0'
    first.close()
    assert connect(second) == b'\0'


def test_open_twice(fake_ssh, tunnels):
    tunnel = make(tunnels, fake_ssh)
    target = tunnel.open()
    processes = started(tunnel)
    assert tunnel.open() == target
    assert started(tunnel) == processes


def test_open_again_once_stopped(fake_ssh, tunnels):
    """A tunnel whose ssh stopped is set up again."""
    tunnel = make(tunnels, fake_ssh)
    tunnel.open()
    processes = started(tunnel)
    for pid in processes:
        os.kill(pid, signal.SIGTERM)
    while any(running(pid) for pid in processes):
        time.sleep(0.01)
    tunnel.open()
    assert tunnel.alive
    assert started(tunnel) != processes


def test_context_manager(fake_ssh):
    with SshTunnel('lab1', 'localhost', 5556, command=fake_ssh) as tunnel:
        processes = started(tunnel)
        assert tunnel.alive
    assert not any(running(pid) for pid in processes)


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


def test_forward_fail(fake_ssh, tunnels, monkeypatch):
    """A forward refused by the connection stops it."""
    monkeypatch.setenv('FAKE_SSH_MODE', 'forward-fail')
    monkeypatch.setenv('FAKE_SSH_STDERR',
                       'mux_client_forward: forwarding request failed: '
                       'Port forwarding failed')
    tunnel = make(tunnels, fake_ssh)
    with pytest.raises(SshError, match='Port forwarding failed'):
        tunnel.open()
    assert tunnel.control is None
    assert tunnel._dir is None
    assert tunnel.path is None


def test_forward_fail_stops_connection(fake_ssh, tunnels, monkeypatch):
    tunnel = make(tunnels, fake_ssh)
    processes = []
    real_forward_argv = tunnel._forward_argv

    def forward_argv(control, path):
        processes.extend(pids(control))
        monkeypatch.setenv('FAKE_SSH_MODE', 'forward-fail')
        return real_forward_argv(control, path)

    monkeypatch.setattr(tunnel, '_forward_argv', forward_argv)
    with pytest.raises(SshError):
        tunnel.open()
    assert len(processes) == 1
    assert not running(processes[0])


def test_timeout(fake_ssh, tunnels, monkeypatch):
    """ssh never getting connected fails once timed out (and is stopped)."""
    monkeypatch.setenv('FAKE_SSH_MODE', 'hang')
    tunnel = make(tunnels, fake_ssh, timeout=0.5)
    procs = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(subprocess, 'Popen', popen)
    with pytest.raises(SshError, match='failed: no connection after 0.5 seconds'):
        tunnel.open()
    assert len(procs) == 1
    assert procs[0].poll() is not None
    assert tunnel.control is None
    assert tunnel._dir is None


def test_debug(fake_ssh, tunnels, caplog):
    caplog.set_level(logging.DEBUG, logger='mtda.ssh')
    tunnel = make(tunnels, fake_ssh)
    tunnel.open()
    records = [(r.levelno, r.getMessage()) for r in caplog.records]
    assert any(level == logging.DEBUG and '-N' in msg for level, msg in records)
    assert any(level == logging.DEBUG and 'forward' in msg for level, msg in records)
    assert (logging.INFO, 'ssh tunnel: localhost:5556 via lab1') in records


def test_output_logged(fake_ssh, tunnels, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger='mtda.ssh')
    monkeypatch.setenv('FAKE_SSH_MODE', 'fail')
    monkeypatch.setenv('FAKE_SSH_STDERR', 'ssh: Could not resolve hostname lab1')
    tunnel = make(tunnels, fake_ssh)
    with pytest.raises(SshError, match='Could not resolve hostname lab1'):
        tunnel.open()
    assert (logging.DEBUG, 'ssh: ssh: Could not resolve hostname lab1') in \
        [(r.levelno, r.getMessage()) for r in caplog.records]


@pytest.mark.parametrize('level,shown,hidden', [
    (0, [], ['ssh tunnel']),
    (1, ['mtda-cli: ssh tunnel: localhost:5556 via lab1'], ['ClearAllForwardings']),
    (2, ['mtda-cli: ssh tunnel: localhost:5556 via lab1', 'ClearAllForwardings'], []),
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
    tunnel.open()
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
    tunnel.open()
    assert tunnel.path is not None


def test_probe_not_forwarded(tmp_path):
    """A socket nothing listens on is not blamed on the SSH host."""
    tunnel = SshTunnel('lab1', 'localhost', 5556)
    with pytest.raises(SshError, match='not forwarded') as exc:
        tunnel._probe(str(tmp_path / 'agent.sock'))
    assert isinstance(exc.value.__cause__, FileNotFoundError)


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
    assert tunnel.open() == tunnel.target


def test_client_through_tunnel(fake_ssh, monkeypatch, write_config, argv_log):
    from mtda.client import Client
    monkeypatch.setattr(CONSTS.SSH, 'COMMAND', fake_ssh)
    c = Client('board1.lab:7000', session='unit',
               config_files=write_config(''), ssh='lab1')
    try:
        tunnel = c._tunnel
        processes = started(tunnel)
        assert tunnel.alive
        assert c.config.target == tunnel.target
        assert c.config.target.startswith('unix:')
        assert f'{tunnel.path}:board1.lab:7000' in argv_log()[1]
    finally:
        c.stop()
    assert not any(running(pid) for pid in processes)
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
