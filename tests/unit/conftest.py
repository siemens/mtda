# ---------------------------------------------------------------------------
# Shared fixtures for MTDA unit tests
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------
#
# Unit tests run in-process without Docker or hardware: drivers are
# replaced with small fakes defined here.

import logging
import os
import queue
import socket
import sys
import threading

import pytest

# Make the repository root importable when pytest is run from a checkout
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import mtda.constants as CONSTS  # noqa: E402
from mtda.machine.backend import Backend  # noqa: E402
from mtda.subsystem import Subsystem  # noqa: E402
from mtda.support.usb import UsbFunction  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Keep tests away from the user's/system configuration."""
    monkeypatch.delenv('MTDA_CONFIG', raising=False)
    monkeypatch.delenv('MTDA_REMOTE', raising=False)
    monkeypatch.delenv('MTDA_SESSION', raising=False)
    monkeypatch.delenv('MTDA_SSH', raising=False)
    monkeypatch.delenv('MTDA_DEBUG', raising=False)
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.chdir(tmp_path)
    yield tmp_path


@pytest.fixture(autouse=True)
def mtda_logger():
    """Restore the level and handlers of the mtda loggers (set up by
    mtda-cli, see mtda.cli.logs)."""
    logger = logging.getLogger('mtda')
    level, handlers = logger.level, list(logger.handlers)
    yield logger
    logger.setLevel(level)
    logger.handlers[:] = handlers


@pytest.fixture
def write_config(tmp_path):
    """Write an INI file and return its path."""
    def _write(content, name='test.ini'):
        path = tmp_path / name
        path.write_text(content)
        return str(path)
    return _write


class FakeSwitch:
    """Power switch recording its calls in log (if set) and failing if
    fail is set."""

    def _init_switch(self):
        self.state = CONSTS.POWER.OFF
        # calls of all fake power switches, see fake_powers
        self.log = None
        self.fail = False

    def _record(self, call):
        if self.log is not None:
            self.log.append(f'{self.name}.{call}')

    def on(self):
        self._record('on')
        if self.fail:
            return False
        self.state = CONSTS.POWER.ON
        return True

    def off(self):
        self._record('off')
        if self.fail:
            return False
        self.state = CONSTS.POWER.OFF
        return True

    def status(self):
        return self.state


class FakePower(FakeSwitch, Subsystem):
    """Power driver of an outlet ([power.<name>] with "driver = fake")."""

    kind = 'power'
    driver = 'fake'

    def __init__(self, mtda=None, config=None, role=None):
        super().__init__(mtda, config, role)
        self._init_switch()

    def configure(self, conf):
        self.fail = conf.get('fail', 'no') == 'yes'

    def probe(self):
        return True


class FakeBackend(FakeSwitch, Backend):
    """Backend of a virtual machine switching the power of the target (its
    calls are recorded as "target.<call>")."""

    type = 'fake'
    supports_power = True

    def __init__(self, mtda=None):
        super().__init__(mtda)
        self._init_switch()
        self.name = 'target'

    # the calls of the switch (on, off, status) may be replaced by tests
    def power_on(self):
        return self.on()

    def power_off(self):
        return self.off()

    def power_status(self):
        return self.status()


def fake_backend(server):
    """Give server a FakeBackend (the power of its target), returned."""
    backend = FakeBackend(server)
    server.machine.backend = backend
    return backend


class FakeStorage(Subsystem):
    """Shared storage that cannot be hotplugged (swapped only when the
    target is off)."""

    kind = 'storage'
    driver = 'fake'

    def __init__(self, mtda=None, config=None, role=None):
        super().__init__(mtda, config, role)
        # may be swapped while the target is on, and is by default
        self.capable = False
        self.hotplug = False
        self.mode = CONSTS.STORAGE.UNKNOWN
        self.format = 'raw'
        self.calls = []

    def configure(self, conf):
        pass

    def probe(self):
        return True

    def supports_hotplug(self):
        return self.capable or self.hotplug

    def hotplug_by_default(self):
        return self.hotplug

    def close(self):
        return True

    def to_host(self):
        self.calls.append('to_host')
        self.mode = CONSTS.STORAGE.ON_HOST
        return True

    def to_target(self):
        self.calls.append('to_target')
        self.mode = CONSTS.STORAGE.ON_TARGET
        return True

    def status(self):
        return self.mode

    def medium(self):
        from mtda.storage.medium import Medium
        if self.mode != CONSTS.STORAGE.ON_HOST:
            return None
        return Medium(f'/dev/fake-{self.name}', self.format)


class FakeAttachment:
    """NbdAttachment replacement: the medium is "connected" to
    /dev/nbd<n> and has the layout of the class."""

    LAYOUT = None
    attached = []
    detached = []

    def __init__(self, medium, readonly=None):
        self.medium = medium
        self.readonly = medium.readonly if readonly is None else readonly
        self.device = None

    def attach(self, timeout=10):
        self.device = f'/dev/nbd{len(FakeAttachment.attached)}'
        FakeAttachment.attached.append(self)
        return self.device

    def layout(self):
        return FakeAttachment.LAYOUT

    def detach(self):
        FakeAttachment.detached.append(self)
        self.device = None
        return True

    def __enter__(self):
        self.attach()
        return self

    def __exit__(self, *args):
        self.detach()


@pytest.fixture
def fake_nbd(monkeypatch, tmp_path):
    """Storage services attach media with FakeAttachment (two partitions,
    p1 vfat and p2 ext4) and mount them below tmp_path/media (the mounts
    are recorded in the returned list). Mount points are links to a
    directory per partition of each medium (in tmp_path/fs), so files
    persist across mounts; runtime files are in tmp_path/run."""
    import mtda.blockdev
    import mtda.services.storage
    import mtda.storage.mounts
    from mtda.blockdev import Layout, Partition
    FakeAttachment.attached = []
    FakeAttachment.detached = []
    FakeAttachment.LAYOUT = Layout(1024, 'gpt', partitions=[
        Partition(1, None, 256, 'vfat', 'BOOT'),
        Partition(2, None, 768, 'ext4', 'root')])
    mounted = []

    def mount(device, mountpoint, readonly=False):
        attachment = next(a for a in reversed(FakeAttachment.attached)
                          if a.device and device.startswith(a.device))
        backing = tmp_path / 'fs' / (os.path.basename(
            attachment.medium.path) + device[len(attachment.device):])
        backing.mkdir(parents=True, exist_ok=True)
        os.makedirs(os.path.dirname(mountpoint), exist_ok=True)
        os.symlink(backing, mountpoint)
        mounted.append((device, mountpoint, readonly))
        return True

    def umount(mountpoint, lazy=False, remove=True):
        mounted[:] = [m for m in mounted if m[1] != mountpoint]
        if os.path.islink(mountpoint):
            os.unlink(mountpoint)
        return True

    monkeypatch.setattr(mtda.services.storage, 'NbdAttachment',
                        FakeAttachment)
    monkeypatch.setattr(mtda.blockdev, 'mount', mount)
    monkeypatch.setattr(mtda.blockdev, 'umount', umount)
    monkeypatch.setattr(mtda.blockdev, 'wait_for', lambda path, timeout: True)
    monkeypatch.setattr(mtda.storage.mounts, 'media_dir',
                        lambda: str(tmp_path / 'media'))
    monkeypatch.setattr(CONSTS.STORAGE, 'RUN_DIR', str(tmp_path / 'run'))
    return mounted


class FakeLogger:
    def __init__(self):
        self.written = []
        self.printed = []
        self.ran = []
        self.listeners = []

    def add_listener(self, listener):
        self.listeners.append(listener)

    def remove_listener(self, listener):
        self.listeners.remove(listener)

    def receive(self, data):
        """The console received data (see ConsoleLogger.process_rx())."""
        if isinstance(data, str):
            data = data.encode('utf-8')
        for listener in list(self.listeners):
            listener(data)

    def write(self, data):
        self.written.append(data)
        return len(data)

    def head(self):
        return 'head'

    def tail(self):
        return 'tail'

    def lines(self):
        return 42

    def dump(self):
        return 'dump'

    def clear(self):
        return 'clear'

    def flush(self):
        return 'flush'

    def prompt(self, new=None):
        return '=>'

    def run(self, cmd):
        self.ran.append(cmd)
        return f'ran {cmd}'

    def wait(self, what, timeout):
        return what

    def print(self, data):
        self.printed.append(data)
        return data

    def pause(self):
        pass

    def resume(self):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def reset_timer(self):
        pass


class FakeConsole(Subsystem):
    kind = 'console'
    driver = 'fake'

    def configure(self, conf):
        pass

    def probe(self):
        return True


def attach_console(server, name='primary'):
    """Add a fake console driver and its service, with a FakeLogger, to
    a started server (so no real logger is created) and return the
    service."""
    from mtda.services.console import ConsoleService
    server.machine.set('console', FakeConsole(server), name)
    service = ConsoleService(server, name, len(server.console_services))
    server.console_services[name] = service
    service.logger = FakeLogger()
    return service


def attach_storage(server, driver, name='primary'):
    """Add a storage driver and its service to a configured server (as if
    configured in [storage] or [storage.<name>]) and return the service."""
    from mtda.services.storage import StorageService
    from mtda.storage.writer import AsyncImageWriter
    server.machine.set('storage', driver, name)
    driver.name = name
    service = StorageService(server, name, len(server.console_services) +
                             len(server.storage_services))
    server.storage_services[name] = service
    service.writer = AsyncImageWriter(server, driver, service=service)
    if server.sessions.running:
        # attached to a started server: started as the agent would have
        # (subscribes to the sessions and lock changes)
        service.start()
    return service


class FakeKeyboard(Subsystem):
    kind = 'keyboard'
    driver = 'fake'

    def __init__(self, mtda=None):
        super().__init__(mtda)
        self.written = []

    def configure(self, conf):
        pass

    def probe(self):
        return True

    def write(self, key):
        self.written.append(key)

    def press(self, key, repeat=1, ctrl=False, shift=False, alt=False,
              meta=False):
        self.written.append(key)
        return True

    def idle(self):
        pass


@pytest.fixture
def fake_storages(monkeypatch):
    """Let storage sections use "driver = fake" (FakeStorage)."""
    import mtda.subsystem
    lookup = mtda.subsystem.lookup

    def fake_lookup(kind, driver):
        if (kind, driver) == ('storage', 'fake'):
            return FakeStorage
        return lookup(kind, driver)

    monkeypatch.setattr(mtda.subsystem, 'lookup', fake_lookup)


@pytest.fixture
def fake_powers(monkeypatch):
    """Let [power.<name>] sections use "driver = fake" (FakePower)."""
    import mtda.subsystem
    lookup = mtda.subsystem.lookup

    def fake_lookup(kind, driver):
        if (kind, driver) == ('power', 'fake'):
            return FakePower
        return lookup(kind, driver)

    monkeypatch.setattr(mtda.subsystem, 'lookup', fake_lookup)


@pytest.fixture
def server_class():
    from mtda.server import Server
    return Server


@pytest.fixture
def make_server(server_class, write_config):
    """Factory creating a configured (not started) server instance."""
    def _make(content='[main]\nname = unit\n'):
        path = write_config(content)
        server = server_class()
        server.load_config(config_files=path)
        return server

    return _make


@pytest.fixture
def running_server(make_server):
    """A started server with fake power (a virtual machine whose backend is
    a FakeBackend), console and keyboard."""
    server = make_server()
    fake_backend(server)
    server.keyboard = FakeKeyboard(server)
    assert server.start() is True
    # attach the console after start() so no real logger is created
    attach_console(server)
    yield server
    server.stop()


class FakeContext:
    """grpc.ServicerContext of a call without metadata."""

    def invocation_metadata(self):
        return ()

    def is_active(self):
        return True

    def abort(self, code, details):
        raise RuntimeError(details)


class RelayContext:
    """grpc.ServicerContext of a bidirectional tunnel RPC, as handed to the
    servicer by the gate (with the resolved session)."""

    def __init__(self, session='owner'):
        self.session = session
        self.active = True
        self.callbacks = []

    @property
    def mtda_session(self):
        return self.session

    def invocation_metadata(self):
        return (('mtda-session', self.session),)

    def is_active(self):
        return self.active

    def add_callback(self, callback):
        self.callbacks.append(callback)

    def abort(self, code, details):
        raise RuntimeError(details)

    def cancel(self):
        self.active = False
        for callback in self.callbacks:
            callback()


class FakeTunnel:
    """Agent end of a tunnel connected to a socket pair."""

    def __init__(self):
        self.socket, self.peer = socket.socketpair()
        self.release = None
        self.pings = 0
        self.closed = threading.Event()

    def on_release(self, callback):
        self.release = callback

    def ping(self):
        self.pings += 1

    def close(self):
        self.socket.close()
        self.closed.set()


class Requests:
    """Request iterator of a tunnel RPC fed by the test."""

    def __init__(self, *messages):
        self.queue = queue.Queue()
        for msg in messages:
            self.queue.put(msg)

    def put(self, msg):
        self.queue.put(msg)

    def end(self):
        self.queue.put(None)

    def __iter__(self):
        return self

    def __next__(self):
        msg = self.queue.get(timeout=5)
        if msg is None:
            raise StopIteration
        return msg


class Function(UsbFunction, Subsystem):
    """Driver implemented as a function of the USB composite gadget."""

    def __init__(self, mtda, log):
        super().__init__(mtda)
        self.log = log

    def configure(self, conf):
        self.gadget.register('network')

    def probe(self):
        return True

    def gadget_installed(self):
        self.log.append('installed')

    def gadget_removed(self):
        self.log.append('removed')


def _fake_gadget(gadget, log, installs=True):
    gadget.install = lambda: log.append('install') or installs
    gadget.remove = lambda: log.append('remove')


def run_with_timeout(func, timeout=5):
    """Run func in a thread, fail instead of hanging on a deadlock."""
    result = []
    thread = threading.Thread(target=lambda: result.append(func()),
                              daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), 'deadlock'
    return result[0]


def lease(service, kind=CONSTS.LEASE.WRITE, session=None):
    """Lease service to session (as if it was opened, mounted...)."""
    from mtda.services.storage import LeaseResources
    resources = LeaseResources(kind, session)
    service._lease = resources
    service.server.state.set_storage(service.name, lease=resources.info)
    return resources


def make_storage_server(make_server, power=True, names=('primary',)):
    s = make_server()
    if power:
        fake_backend(s)
    for name in names:
        attach_storage(s, FakeStorage(s), name)
    return s
