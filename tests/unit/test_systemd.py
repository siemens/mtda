# ---------------------------------------------------------------------------
# Unit tests for mtda.systemd
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import os

import pytest

from mtda.systemd import configure_systemd, configure_systemd_www


class DropinDriver:
    def __init__(self, name):
        self.name = name

    def configure_systemd(self, dir):
        with open(os.path.join(dir, f'{self.name}.conf'), 'w') as f:
            f.write(f'[Unit]\n# {self.name}\n')


def _dirs(tmp_path):
    return str(tmp_path / 'mtda.service.d'), str(tmp_path / 'www.service.d')


def test_www_dropin(make_server, tmp_path):
    s = make_server('[main]\ndebug = 1\n'
                    '[www]\nhost = 0.0.0.0\nport = 8080\nworkers = 2\n')
    _, wwwdir = _dirs(tmp_path)
    configure_systemd_www(s, wwwdir)
    content = open(os.path.join(wwwdir, 'www.conf')).read()
    assert content.startswith('[Service]\n')
    assert 'Environment=DEBUG_ARG=--debug\n' in content
    assert 'Environment=HOST=0.0.0.0\n' in content
    assert 'Environment=PORT=8080\n' in content
    assert 'Environment=WORKERS=2\n' in content


def test_www_dropin_removed_without_settings(make_server, tmp_path):
    _, wwwdir = _dirs(tmp_path)
    os.makedirs(wwwdir)
    open(os.path.join(wwwdir, 'www.conf'), 'w').close()
    configure_systemd_www(make_server(''), wwwdir)
    assert not os.path.exists(wwwdir)


def test_driver_dropins_installed(make_server, tmp_path):
    s = make_server()
    s.machine.set('console', DropinDriver('console'))
    s.storage = DropinDriver('storage')
    etcdir, wwwdir = _dirs(tmp_path)
    assert configure_systemd(s, etcdir, wwwdir, reload=False) is True
    assert sorted(os.listdir(etcdir)) == ['console.conf', 'storage.conf']
    # nothing changed: no reinstall
    assert configure_systemd(s, etcdir, wwwdir, reload=False) is False


def test_usbf_dropins_named_after_storage(make_server, tmp_path):
    from mtda.storage.usbf import UsbFunctionController
    device, cow = tmp_path / 'sdb', tmp_path / 'sdc'
    device.touch()
    cow.touch()
    s = make_server()
    for name in ('storage', 'data'):
        storage = UsbFunctionController(s)
        storage.name = name
        storage.user_device = str(device)
        storage.cow_device = str(cow)
        storage.configure_systemd(str(tmp_path))
    assert sorted(f for f in os.listdir(tmp_path)
                  if f.endswith('.conf')) == [
        'auto-dep-storage-cow.conf', 'auto-dep-storage-data-cow.conf',
        'auto-dep-storage-data.conf', 'auto-dep-storage.conf']


def test_stale_dropins_removed(make_server, tmp_path):
    s = make_server()
    etcdir, wwwdir = _dirs(tmp_path)
    os.makedirs(etcdir)
    open(os.path.join(etcdir, 'old.conf'), 'w').close()
    assert configure_systemd(s, etcdir, wwwdir, reload=False) is True
    assert os.listdir(etcdir) == []


def test_service_stop_exits_cleanly():
    import importlib.machinery
    import importlib.util
    import signal
    import pytest

    root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    service_path = os.path.join(root, 'mtda-service')
    loader = importlib.machinery.SourceFileLoader('mtda_service', service_path)
    spec = importlib.util.spec_from_file_location('mtda_service', service_path,
                                                  loader=loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    app = mod.Application()
    with pytest.raises(SystemExit) as exc_info:
        app.stop(signum=signal.SIGTERM)
    assert exc_info.value.code == 0


def test_service_stop_releases_storage_first():
    """The storages are released while the clients may still write their
    data through the gRPC server, which is stopped afterwards."""
    import importlib.machinery
    import importlib.util
    import threading
    import pytest

    root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    service_path = os.path.join(root, 'mtda-service')
    loader = importlib.machinery.SourceFileLoader('mtda_service', service_path)
    spec = importlib.util.spec_from_file_location('mtda_service', service_path,
                                                  loader=loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    calls = []

    class Agent:
        def release_storage(self):
            calls.append('release_storage')

        def stop(self):
            calls.append('agent.stop')

    class GrpcServer:
        def stop(self, grace):
            calls.append('grpc.stop')
            event = threading.Event()
            event.set()
            return event

    app = mod.Application()
    app.agent = Agent()
    app._grpc_server = GrpcServer()
    with pytest.raises(SystemExit):
        app.stop()
    assert calls == ['release_storage', 'grpc.stop', 'agent.stop']


@pytest.mark.slow
def test_service_reports_config_errors(tmp_path):
    import subprocess
    import sys

    root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    config = tmp_path / 'bad.ini'
    config.write_text('[monitor]\ndriver = serial\n')
    result = subprocess.run(
        [sys.executable, os.path.join(root, 'mtda-service'),
         '-n', '-c', str(config)],
        capture_output=True, text=True, cwd=root, timeout=60)
    assert result.returncode == 1
    assert result.stderr == 'error: unknown section [monitor]\n'
