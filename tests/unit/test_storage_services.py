# ---------------------------------------------------------------------------
# Unit tests for the agent storage services
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import configparser
import threading

import pytest
from conftest import (FakeBackend, FakeContext, Function, _fake_gadget,
                      attach_console, attach_gadget, attach_network,
                      fake_backend, hold, make_storage_server,
                      run_with_timeout)

import mtda.constants as CONSTS
from mtda.session_id import Session

OWNER = Session('alice')
OTHER = Session('bob')


@pytest.fixture
def storage_server(make_server):
    """A started server with fake power and shared storage drivers."""
    s = make_storage_server(make_server)
    assert run_with_timeout(s.start) is True
    yield s
    s.stop()


def test_storage_lock_follows_power(storage_server):
    s = storage_server
    assert run_with_timeout(s.target_on) is True
    assert s.storage_locked() is True
    assert run_with_timeout(s.target_off) is True
    assert s.storage_locked() is False


def test_storage_locked_when_power_off_fails(storage_server, monkeypatch):
    s = storage_server
    s.target_on()

    def off():
        s.machine.backend.state = CONSTS.POWER.UNSURE
        return False

    monkeypatch.setattr(s.machine.backend, 'off', off)
    assert s.target_off() is False
    assert s.storage_locked() is True


def test_start_without_power_driver_locks_and_keeps_storage(make_server):
    s = make_storage_server(make_server, power=False)
    assert s.start() is True
    try:
        assert s.storage_locked() is True
        assert s.storage_service.driver.calls == []
        assert s.storage_status()[0] == CONSTS.STORAGE.UNKNOWN
    finally:
        s.stop()


def test_storage_lock_events_on_change(storage_server):
    s = storage_server
    events = []
    s.notify = lambda what, info: what == CONSTS.EVENTS.STORAGE and \
        info.split()[1] in (CONSTS.STORAGE.LOCKED,
                            CONSTS.STORAGE.UNLOCKED) and \
        events.append(info)
    s.target_on()
    s.target_on()
    assert s.storage_locked() is True
    s.target_off()
    assert events == [f'primary {CONSTS.STORAGE.LOCKED} in use by the target',
                      f'primary {CONSTS.STORAGE.UNLOCKED} '
                      f'{CONSTS.STORAGE.ON_TARGET}']


def test_storage_swap_refused_while_powering_on(storage_server,
                                                monkeypatch):
    """The target locks the storage before it is powered on: a swap is
    refused at once."""
    from mtda.state import Denied
    s = storage_server
    powering, release = threading.Event(), threading.Event()

    def on():
        powering.set()
        release.wait(5)
        s.machine.backend.state = CONSTS.POWER.ON
        return True

    monkeypatch.setattr(s.machine.backend, 'on', on)
    thread = threading.Thread(target=s.target_on, daemon=True)
    thread.start()
    try:
        assert powering.wait(5)
        # the driver still reports the target as off
        assert s.machine.backend.status() == CONSTS.POWER.OFF
        with pytest.raises(Denied, match='in use by the target'):
            s.storage_to_host(session=OWNER)
    finally:
        release.set()
        thread.join(5)
    assert s.storage_service.driver.calls == ['to_target']


def test_power_on_refused_while_storage_switched(storage_server,
                                                 monkeypatch, capsys):
    """A storage being swapped (locked by its session) may not be taken
    by the target: the power on fails."""
    s = storage_server
    switching, release = threading.Event(), threading.Event()
    log = []

    def to_host():
        switching.set()
        release.wait(5)
        log.append('to_host')
        return True

    monkeypatch.setattr(s.storage_service.driver, 'to_host', to_host)
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on') or
                        FakeBackend.on(s.machine.backend))
    thread = threading.Thread(target=s.storage_to_host, args=(OWNER,),
                              daemon=True)
    thread.start()
    try:
        assert switching.wait(5)
        assert run_with_timeout(s.target_on) is False
    finally:
        release.set()
        thread.join(5)
    assert log == ['to_host']
    assert 'cannot power on: shared storage in use by alice' in \
        capsys.readouterr().err
    assert s.storage_service.holder is None


def test_start_reads_storage_position(make_server):
    s = make_storage_server(make_server)
    s.storage_service.driver.mode = CONSTS.STORAGE.ON_HOST
    assert s.start() is True
    try:
        assert s.storage_service.driver.calls == []
        assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST
    finally:
        s.stop()


def test_storage_closed_on_stop(make_server):
    s = make_storage_server(make_server)
    assert s.start() is True
    try:
        hold(s.storage_service, write=True)
    finally:
        s.stop()
    assert s.storage_service.holder is None
    assert s.storage_service.uses == ()


def test_storage_attached_on_power_on(storage_server):
    s = storage_server
    assert s.storage_to_host() is True
    assert s.target_on() is True
    assert s.storage_service.driver.calls == ['to_host', 'to_target']
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET
    s.target_off()
    s.target_on()
    assert s.storage_service.driver.calls == ['to_host', 'to_target']


def test_opened_storage_refuses_power_on(storage_server, monkeypatch,
                                         capsys):
    s = storage_server
    log = []
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on'))
    assert s.storage_to_host() is True
    hold(s.storage_service, session=OWNER, write=True)
    # refused to the session writing it as well
    for session in (OWNER, OTHER):
        assert s.target_on(session=session) is False
        assert 'cannot power on: shared storage in use by alice' in \
            capsys.readouterr().err
    assert log == []
    assert s.storage_service.holder is OWNER
    assert s.target_status() == CONSTS.POWER.OFF
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST


def configure_storage(s, hotplug):
    parser = configparser.ConfigParser()
    parser.read_string(f'[storage]\nhotplug = {hotplug}\n')
    s.storage_service.load_config(parser)


@pytest.mark.parametrize(
    'hotplug,capable,setting,expected_calls,expected_locked,expected_err', [
        (True, False, None, ['to_host'], False, None),
        (False, True, 'yes', ['to_host'], False, None),
        (False, True, None, ['to_host', 'to_target'], True, None),
        (False, False, 'yes', ['to_host', 'to_target'], True,
         'hotplug is not supported'),
        (True, False, 'no', ['to_host', 'to_target'], True, None),
    ],
    ids=['hotplug-driver', 'enabled-when-capable', 'capable-default-off',
         'rejected-not-capable', 'disabled-by-setting'],
)
def test_hotplug_storage_behavior(make_server, capsys, hotplug, capable,
                                  setting, expected_calls, expected_locked,
                                  expected_err):
    s = make_storage_server(make_server)
    s.storage_service.driver.hotplug = hotplug
    s.storage_service.driver.capable = capable
    if setting is not None:
        configure_storage(s, setting)
    err = capsys.readouterr().err
    if expected_err is not None:
        assert expected_err in err
    assert s.start() is True
    try:
        assert s.storage_to_host() is True
        assert s.target_on() is True
        assert s.storage_service.driver.calls == expected_calls
        assert s.storage_locked() is expected_locked
    finally:
        s.stop()


def test_storage_attached_before_gadget_install(storage_server):
    s = storage_server
    log = s.storage_service.driver.calls
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log)
    assert s.target_on() is True
    assert log == ['to_target', 'install', 'installed']


def test_power_start_without_storage_driver(make_server, capsys):
    s = make_server()
    fake_backend(s)
    assert s.start() is True
    assert 'cannot switch storage' not in capsys.readouterr().err
    s.stop()


def test_no_storage_configured(running_server):
    s = running_server
    assert s.storage_list() == []
    assert s.storage_status() == (CONSTS.STORAGE.UNKNOWN, False, 0)
    with pytest.raises(RuntimeError, match='no storage configured'):
        s.storage_to_host()


def _inactive(s, session):
    """Let session go inactive: its deadline passed at the next check of
    the sessions (the storage services subscribed to it)."""
    s.sessions.ping(session)
    s.sessions._sessions[session] = 0
    s.sessions.check()


@pytest.fixture
def two_storages(make_server):
    """A started server with fake power and two shared storages: the
    default one ("primary") and "data"."""
    s = make_storage_server(make_server, names=('primary', 'data'))
    assert run_with_timeout(s.start) is True
    yield s
    s.stop()


def test_storage_list(two_storages):
    assert two_storages.storage_list() == [('primary', 'fake', True),
                                           ('data', 'fake', False)]


def test_storage_list_details(two_storages):
    two_storages.storage_services['data'].driver.cow = True
    assert two_storages.storage_list(details=True) == [
        ('primary', 'fake', True, False), ('data', 'fake', False, True)]


def test_storage_selected_by_name(two_storages):
    s = two_storages
    default = s.storage_services['primary'].driver
    data = s.storage_services['data'].driver
    assert s.storage_to_host(name='data') is True
    assert data.calls == ['to_host']
    assert default.calls == []
    assert s.storage_status(name='data')[0] == CONSTS.STORAGE.ON_HOST
    assert s.storage_status()[0] != CONSTS.STORAGE.ON_HOST
    assert s.storage_to_host() is True
    assert default.calls == ['to_host']
    assert data.calls == ['to_host']


def test_unknown_storage(two_storages):
    with pytest.raises(RuntimeError, match="unknown storage 'nope'"):
        two_storages.storage_status(name='nope')


def test_no_default_storage_without_storage_section(make_server):
    s = make_storage_server(make_server, names=('data', 'other'))
    assert s.storage_list() == [('data', 'fake', False),
                                ('other', 'fake', False)]
    assert s.storage_service is None
    assert s.storage_service is None
    assert s.storage_status() == (CONSTS.STORAGE.UNKNOWN, False, 0)
    with pytest.raises(RuntimeError, match='no default storage, select one '
                                           'of: data, other'):
        s.storage_to_host()
    # free until the agent started (the target then holds it until it is
    # known to be off)
    assert s.storage_locked(name='other') is False


def test_opened_storage_does_not_lock_others(two_storages):
    s = two_storages
    s.storage_to_host(session=OWNER)
    s.storage_to_host(session=OWNER, name='data')
    hold(s.storage_services['data'], session=OWNER)
    assert s.storage_locked(session=OTHER, name='data') is True
    assert s.storage_locked(session=OTHER) is False


def test_power_on_attaches_all_storages(two_storages):
    s = two_storages
    s.storage_to_host()
    s.storage_to_host(name='data')
    assert s.target_on() is True
    assert s.storage_services['primary'].driver.calls == ['to_host', 'to_target']
    assert s.storage_services['data'].driver.calls == ['to_host', 'to_target']
    assert s.storage_locked() is True
    assert s.storage_locked(name='data') is True


def test_held_storage_blocks_power_on(two_storages, monkeypatch, capsys):
    s = two_storages
    log = []
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on'))
    s.storage_to_host(name='data')
    hold(s.storage_services['data'], OWNER)
    assert s.target_on() is False
    assert "cannot power on: shared storage 'data' in use by alice" in \
        capsys.readouterr().err
    assert log == []
    # the start failed: the target released the storages it took
    assert s.storage_services['primary'].holder is None
    assert s.storage_services['data'].holder is OWNER


def test_storage_failure_blocks_power_on(two_storages, monkeypatch, capsys):
    s = two_storages
    log = []
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on'))
    monkeypatch.setattr(s.storage_services['data'].driver, 'to_target',
                        lambda: False)
    s.storage_to_host(name='data')
    assert s.target_on() is False
    assert log == []
    assert "cannot power on: shared storage 'data' could not be attached" \
        in capsys.readouterr().err
    assert s.storage_status(name='data')[0] == CONSTS.STORAGE.ON_HOST


def test_inactive_session_closes_its_storage_only(two_storages):
    s = two_storages
    s.storage_to_host()
    s.storage_to_host(name='data')
    for name, owner in (('primary', OTHER), ('data', OWNER)):
        hold(s.storage_services[name], session=owner, write=True)
    events = []

    def notify(what, info):
        if what == CONSTS.EVENTS.STORAGE:
            events.append(info)
    s.notify = notify
    _inactive(s, OWNER)
    assert s.storage_services['data'].holder is None
    assert s.storage_services['primary'].holder is OTHER
    assert events == [f'data {CONSTS.STORAGE.RELEASED} session {OWNER} '
                      'inactive',
                      f'data {CONSTS.STORAGE.CORRUPTED}',
                      f'data {CONSTS.STORAGE.UNLOCKED} '
                      f'{CONSTS.STORAGE.ON_HOST}']


def test_storage_services_follow_consoles(two_storages):
    s = two_storages
    attach_console(s, 'primary')
    attach_console(s, 'debug')
    listeners = s.machine.power.listeners
    consoles = [listeners.index(service)
                for service in s.console_services.values()]
    storages = [listeners.index(service)
                for service in s.storage_services.values()]
    assert consoles == sorted(consoles)
    assert storages == sorted(storages)
    assert consoles[-1] < storages[0]
    assert storages[-1] < listeners.index(s.input_service)


def test_writer_events_name_their_storage(two_storages):
    s = two_storages
    s.storage_to_host()
    s.storage_to_host(name='data')
    hold(s.storage_services['data'], session=OWNER, write=True)
    hold(s.storage_service, session=OWNER, write=True)
    events = []
    s.notify = lambda what, info: events.append(info)
    s.storage_services['data'].write_finished(True)
    s.storage_service.write_finished(False, 'bad')
    assert events == [f'data {CONSTS.STORAGE.INITIALIZED}',
                      f'primary {CONSTS.STORAGE.CORRUPTED} bad']


def test_storage_resources_named_after_storage(monkeypatch):
    from types import SimpleNamespace
    from mtda.services.storage import StorageService
    from mtda.storage.mounts import base_dir, storage_mounts
    monkeypatch.setattr('os.geteuid', lambda: 0)
    assert base_dir('primary') == '/media/mtda/storage'
    assert base_dir('data') == '/media/mtda/storage-data'
    assert storage_mounts('data').mountpoint(1) == \
        '/media/mtda/storage-data/p1'
    for name, sock in (('primary', 'storage.sock'),
                       ('data', 'storage-data.sock')):
        service = SimpleNamespace(name=name)
        assert StorageService.socket_path.fget(service) == \
            f'/run/mtda/nbd/{sock}'


def test_servicer_storage_list(two_storages):
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    two_storages.storage_services['data'].driver.cow = True
    r = MtdaServicer(two_storages).StorageList(mtda_pb2.Empty(),
                                               FakeContext())
    assert [(i.name, i.driver, i.default, i.cow) for i in r.storages] == [
        ('primary', 'fake', True, False), ('data', 'fake', False, True)]


def test_servicer_routes_storage_by_name(two_storages):
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    s = two_storages
    servicer = MtdaServicer(s)
    request = mtda_pb2.StorageRequest(name='data')
    assert servicer.StorageToHost(request, FakeContext()).value is True
    assert s.storage_services['data'].driver.calls == ['to_host']
    assert s.storage_services['primary'].driver.calls == []
    r = servicer.StorageStatus(mtda_pb2.StorageRequest(), FakeContext())
    assert r.status == CONSTS.STORAGE.UNKNOWN
    r = servicer.StorageStatus(request, FakeContext())
    assert r.status == CONSTS.STORAGE.ON_HOST
    with pytest.raises(RuntimeError, match="unknown storage 'nope'"):
        servicer.StorageStatus(mtda_pb2.StorageRequest(name='nope'),
                               FakeContext())


def test_servicer_storage_write_named_by_first_chunk(two_storages,
                                                     monkeypatch):
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    s = two_storages
    written = []
    monkeypatch.setattr(s, 'storage_write',
                        lambda data, session=None, name=None:
                        written.append((data, name)))
    chunks = [mtda_pb2.StorageChunkRequest(data=b'a', name='data'),
              mtda_pb2.StorageChunkRequest(data=b'b'),
              mtda_pb2.StorageChunkRequest(data=b'')]
    r = MtdaServicer(s).StorageWrite(iter(chunks), FakeContext())
    assert r.ok is True
    assert written == [(b'a', 'data'), (b'b', 'data'), (b'', 'data')]
