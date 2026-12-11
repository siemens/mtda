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
from mtda.subsystem import DriverContext, Subsystem  # noqa: E402
from mtda.support.usb import (NetworkFunction, StorageFunction,  # noqa: E402
                              UsbFunction)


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


class FakeDriverContext(DriverContext):
    """Driver context (see mtda.subsystem.DriverContext) recording the
    errors."""

    def __init__(self):
        self.errors = []
        super().__init__(lambda level, msg: None, self.errors.append)


@pytest.fixture
def ctx():
    """Context of drivers created outside of a server."""
    return FakeDriverContext()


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

    def __init__(self, ctx=None, config=None, role=None):
        super().__init__(ctx, config, role)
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

    def __init__(self, ctx=None):
        super().__init__(ctx)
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
    backend = FakeBackend(server.driver_ctx)
    server.machine.backend = backend
    return backend


class FakeStorage(Subsystem):
    """Shared storage that cannot be hotplugged (swapped only when the
    target is off)."""

    kind = 'storage'
    driver = 'fake'

    def __init__(self, ctx=None, config=None, role=None):
        super().__init__(ctx, config, role)
        # may be swapped while the target is on, and is by default
        self.capable = False
        self.hotplug = False
        self.mode = CONSTS.STORAGE.UNKNOWN
        self.format = 'raw'
        self.cow = False
        self.calls = []
        # the bmap set with setBmap()
        self.bmap = None

    def configure(self, conf):
        pass

    def probe(self):
        return True

    def has_cow(self):
        return self.cow

    def supports_hotplug(self):
        return self.capable or self.hotplug

    def hotplug_by_default(self):
        return self.hotplug

    def close(self):
        return True

    def setBmap(self, bmapDict):
        self.bmap = bmapDict
        return False

    def to_host(self):
        self.calls.append('to_host')
        self.mode = CONSTS.STORAGE.ON_HOST
        return True

    def force_to_host(self):
        self.calls.append('force_to_host')
        self.mode = CONSTS.STORAGE.ON_HOST
        return True

    def to_target(self):
        self.calls.append('to_target')
        self.mode = CONSTS.STORAGE.ON_TARGET
        return True

    def status(self):
        return self.mode

    def medium_attached(self):
        return None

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


def _drivers(services):
    return {name: service.driver for name, service in services.items()}


def power_drivers(server):
    """Power drivers of server by outlet name (owned by its services)."""
    return _drivers(server.power_services)


def console_drivers(server):
    """Console drivers of server by name (owned by its services)."""
    return _drivers(server.console_services)


def storage_drivers(server):
    """Storage drivers of server by name (owned by its services)."""
    return _drivers(server.storage_services)


def _replace_listeners(server, old, new):
    """Make service new a listener of the power of the machine in place of
    service old (last if old was not one): it forwards the hooks to its
    drivers."""
    power = server.machine.power
    listeners = list(power.listeners)
    if old is not None and old in listeners:
        listeners[listeners.index(old)] = new
    else:
        listeners.append(new)
    power.set_listeners(listeners)


def lock_target(server, owner, seconds=600, reason=None):
    """Lock the target of server for owner in its agent state, bypassing
    the checks of Server.target_lock() (e.g. for servers not started)."""
    import time

    from mtda.state import TargetLock
    server.state.lock = TargetLock(owner, time.time() + seconds, reason)
    return True


def attach_console(server, name='default'):
    """Add a fake console driver and its service, with a FakeLogger, to
    a started server (so no real logger is created) and return the
    service."""
    from mtda.services.console import ConsoleService
    driver = FakeConsole(server.driver_ctx)
    service = ConsoleService(server, name, driver)
    server.machine.power.register(service, len(server.console_services))
    server.console_services[name] = service
    service.logger = FakeLogger()
    return service


def attach_storage(server, driver, name='default'):
    """Add a storage driver and its service to a configured server (as if
    configured in [storage] or [storage.<name>]) and return the service."""
    from mtda.services.storage import StorageService
    from mtda.storage.writer import AsyncImageWriter
    driver.name = name
    service = StorageService(server, name, driver)
    server.machine.power.register(service, len(server.console_services) +
                                  len(server.storage_services))
    server.storage_services[name] = service
    service.writer = AsyncImageWriter(server, driver, service=service)
    if server.sessions.running:
        # attached to a started server: started as the agent would have
        service.start()
    return service


_KEEP = object()


def attach_input(server, keyboard=_KEEP, mouse=_KEEP):
    """Give server an input service owning keyboard and mouse (the current
    ones if not given) and a video service sending the input of its
    tunnels to it (the video driver is kept), returns the input
    service."""
    from mtda.services.input import InputService, InputSink
    from mtda.services.video import VideoService
    old = server.input_service
    if keyboard is _KEEP:
        keyboard = old.keyboard
    if mouse is _KEEP:
        mouse = old.mouse
    service = InputService(server, keyboard, mouse)
    server.input_service = service
    _replace_listeners(server, old, service)
    old_video = server.video_service
    video = VideoService(server, old_video.driver,
                         InputSink(server.state, service, server.debug))
    server.video_service = video
    _replace_listeners(server, old_video, video)
    return service


def attach_video(server, driver):
    """Give server a video service owning driver (None: no video), its
    tunnels sending their input to the input service; returns the
    service."""
    from mtda.services.input import InputSink
    from mtda.services.video import VideoService
    old = server.video_service
    service = VideoService(server, driver,
                           InputSink(server.state, server.input_service,
                                     server.debug))
    server.video_service = service
    _replace_listeners(server, old, service)
    return service


def attach_network(server, driver):
    """Give server a network service owning driver (None: no network) and
    return the service."""
    from mtda.services.network import NetworkService
    old = server.network_service
    service = NetworkService(server, driver)
    server.network_service = service
    _replace_listeners(server, old, service)
    return service


class FakeKeyboard(Subsystem):
    kind = 'keyboard'
    driver = 'fake'

    def __init__(self, ctx=None):
        super().__init__(ctx)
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
    attach_input(server, keyboard=FakeKeyboard(server.driver_ctx))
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

    def __init__(self, ctx, log):
        super().__init__(ctx)
        self.log = log

    def configure(self, conf):
        pass

    def usb_function(self):
        return NetworkFunction()

    def probe(self):
        return True

    def gadget_installed(self):
        self.log.append('installed')

    def gadget_removed(self):
        self.log.append('removed')


class UsbStorage(UsbFunction, FakeStorage):
    """Storage implemented as a function of the USB composite gadget,
    exposing medium_path to the target."""

    def __init__(self, ctx, medium_path):
        super().__init__(ctx)
        self.medium_path = medium_path

    def usb_function(self):
        return StorageFunction(self.name, self.medium_path)

    def medium_attached(self):
        return self.usb.attached

    def to_host(self):
        if self.usb.set_medium(False) is not True:
            return False
        return super().to_host()

    def force_to_host(self):
        if self.usb.set_medium(False, force=True) is not True:
            return False
        return super().force_to_host()

    def to_target(self):
        if self.usb.set_medium(True) is not True:
            return False
        return super().to_target()


def attach_gadget(server):
    """Build the USB composite gadget of the machine of server from the
    UsbFunction drivers of its services (as Machine.load() does for
    configured drivers, e.g. once attached by a test) and return it."""
    return server.machine.build_usb_gadget(
        [driver for service in server.services for driver in service.drivers])


def _fake_gadget(gadget, log, installs=True):
    gadget.install = lambda: log.append('install') or installs
    gadget.remove = lambda: log.append('remove')


def run_with_timeout(func, timeout=5):
    """Run func in a thread, fail instead of hanging on a deadlock (what
    func raises is raised)."""
    result = []
    errors = []

    def run():
        try:
            result.append(func())
        except BaseException as e:
            errors.append(e)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), 'deadlock'
    if errors:
        raise errors[0]
    return result[0]


def make_storage_server(make_server, power=True, names=('default',)):
    s = make_server()
    if power:
        fake_backend(s)
    for name in names:
        attach_storage(s, FakeStorage(s.driver_ctx), name)
    return s
