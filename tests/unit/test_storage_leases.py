# ---------------------------------------------------------------------------
# Unit tests for the leases of the shared storages
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import threading
import time

import pytest

import mtda.constants as CONSTS
from mtda.constants import LEASE

from mtda.session_id import Session
from mtda.state import Denied

from conftest import FakeAttachment, FakeContext, make_storage_server, run_with_timeout
from conftest import lease as make_lease

OWNER = Session('owner')
OTHER = Session('other')
# OWNER as seen by the agent (no key: anonymous)
OWNER_SESSION = OWNER


@pytest.fixture
def server(make_server, fake_nbd):
    """A started server with fake power and a storage that cannot be
    hotplugged (the target is off)."""
    s = make_storage_server(make_server)
    assert run_with_timeout(s.start) is True
    yield s
    s.stop()


@pytest.fixture
def hotplug(make_server, fake_nbd):
    """A started server with fake power and a hotplugged storage."""
    s = make_storage_server(make_server)
    s.storage_service.driver.hotplug = True
    assert run_with_timeout(s.start) is True
    yield s
    s.stop()


def _inactive(s, session):
    """Let session go inactive: its deadline passed at the next check of
    the sessions (the storage services subscribed to it)."""
    s.sessions.ping(session)
    s.sessions._sessions[session] = 0
    s.sessions.check()


def mountpoints(fake_nbd):
    return [m[1].split('/')[-1] for m in fake_nbd]


def test_mount_attaches_to_host(server, fake_nbd):
    s = server
    paths = s.storage_mount(session=OWNER)
    assert s.storage_service.driver.calls == ['to_host']
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST
    assert [p.split('/')[-2:] for p in paths] == [['storage', 'p1'],
                                                  ['storage', 'p2']]
    assert fake_nbd == [('/dev/nbd0p1', paths[0], False),
                        ('/dev/nbd0p2', paths[1], False)]
    lease = s.storage_service.lease
    assert (lease.kind, lease.session) == (LEASE.MOUNT, OWNER_SESSION)
    assert FakeAttachment.attached[0].medium.path == '/dev/fake-primary'


def test_mount_partition(server, fake_nbd):
    s = server
    assert s.storage_mount('p2', session=OWNER)[0].endswith('/p2')
    assert mountpoints(fake_nbd) == ['p2']
    # more partitions may be mounted by the owner
    assert s.storage_mount('1', session=OWNER)[0].endswith('/p1')
    assert mountpoints(fake_nbd) == ['p2', 'p1']
    assert len(FakeAttachment.attached) == 1


def test_mount_read_only(server, fake_nbd):
    s = server
    s.storage_mount('p1', readonly=True, session=OWNER)
    assert FakeAttachment.attached[0].readonly is True
    assert fake_nbd[0][2] is True
    with pytest.raises(RuntimeError, match='read-only'):
        s.storage_mount('p2', session=OWNER)


def test_mount_unknown_partition(server, fake_nbd):
    s = server
    with pytest.raises(RuntimeError, match='partition 3 not found'):
        s.storage_mount('p3', session=OWNER)
    # the lease ended and the medium was detached
    assert s.storage_service.lease is None
    assert FakeAttachment.detached == FakeAttachment.attached


def test_mount_conflicts(server, fake_nbd):
    s = server
    s.storage_mount(session=OWNER)
    with pytest.raises(RuntimeError, match=f'mounted by {OWNER}'):
        s.storage_mount(session=OTHER)
    with pytest.raises(RuntimeError, match=f'mounted by {OWNER}'):
        s.storage_open(session=OTHER)
    with pytest.raises(RuntimeError, match=f'mounted by {OWNER}'):
        s.storage_open(session=OWNER)
    assert s.storage_locked(session=OTHER) is True
    # the owner may not swap it either (it shall unmount it first)
    assert s.storage_locked(session=OWNER) is True


def test_mount_refused_when_target_locked(server, fake_nbd):
    from mtda.access import check, LockDenied
    s = server
    assert s.target_lock(session=Session('other', 'key-other')) is True
    with pytest.raises(LockDenied, match='target is locked'):
        check(s.state, 'owner#key-owner', 'StorageMount')
    assert s.storage_service.lease is None


def test_mount_refused_while_target_on(server, fake_nbd):
    s = server
    assert s.target_on() is True
    with pytest.raises(RuntimeError, match='target is on'):
        s.storage_mount(session=OWNER)
    assert fake_nbd == []


def test_mount_without_medium(server, fake_nbd, monkeypatch):
    s = server
    monkeypatch.setattr(s.storage_service.driver, 'medium', lambda: None)
    with pytest.raises(RuntimeError, match='cannot be accessed'):
        s.storage_mount(session=OWNER)
    assert s.storage_service.lease is None


def test_lock_events_name_lease(server, fake_nbd):
    s = server
    events = []
    s.notify = lambda what, info: events.append(info)
    s.storage_mount('p1', session=OWNER)
    assert f'primary {CONSTS.STORAGE.LOCKED} shared storage in use ' \
           f'(mounted by {OWNER_SESSION})' in events


def test_release_by_owner(server, fake_nbd):
    s = server
    s.storage_mount(session=OWNER)
    assert s.storage_service.release(session=OWNER) is True
    assert s.storage_service.lease is None
    assert fake_nbd == []
    assert FakeAttachment.detached == FakeAttachment.attached
    assert s.storage_service.release(session=OWNER) is False


def test_release_by_other_session(server, fake_nbd):
    s = server
    s.storage_mount(session=OWNER)
    with pytest.raises(RuntimeError, match=f'mounted by {OWNER}'):
        s.storage_service.release(session=OTHER)
    assert s.storage_service.release(force=True, session=OTHER) is True
    assert s.storage_service.lease is None


def test_anonymous_sessions_do_not_share_leases(server, fake_nbd):
    """Anonymous sessions only own the leases taken under their name, unlike
    sessions sharing a key."""
    s = server
    alice, bob = Session('alice@pc'), Session('bob@pc2')
    s.storage_mount('p1', session=alice)
    with pytest.raises(RuntimeError, match='in use'):
        s.storage_mount('p2', session=bob)
    with pytest.raises(RuntimeError, match=f'mounted by {alice}'):
        s.storage_service.release(session=bob)
    assert s.storage_service.lease is not None
    # alice may still mount more partitions and release her own mount
    assert s.storage_mount('p2', session=alice)[0].endswith('/p2')
    assert s.storage_service.release(session=alice) is True
    assert s.storage_service.lease is None


def test_to_target_refused_while_mounted(server, fake_nbd):
    s = server
    s.storage_mount(session=OWNER)
    with pytest.raises(Denied, match=f'mounted by {OWNER}'):
        s.storage_to_target(session=OTHER)
    # refused to the owner too
    with pytest.raises(Denied, match=f"mounted by {OWNER_SESSION}\\), run 'storage "
                                     "umount' first"):
        s.storage_to_target(session=OWNER)
    with pytest.raises(Denied, match=f'mounted by {OWNER}'):
        s.storage_toggle(session=OWNER)
    assert s.storage_service.lease is not None
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST
    assert s.storage_service.release(session=OWNER) is True
    assert s.storage_to_target(session=OWNER) is True
    assert fake_nbd == []
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET


def test_power_on_refused_while_mounted(server, fake_nbd):
    s = server
    s.storage_mount(session=OWNER)
    calls = list(s.storage_service.driver.calls)
    for session in (OWNER, OTHER):
        with pytest.raises(Denied, match=f'mounted by {OWNER}'):
            s.target_on(session=session)
    assert s.target_status() == CONSTS.POWER.OFF
    # nothing was released
    lease = s.storage_service.lease
    assert (lease.kind, lease.session) == (LEASE.MOUNT, OWNER_SESSION)
    assert len(fake_nbd) == 2
    assert s.storage_service.driver.calls == calls
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST


def test_power_off_keeps_hotplug_mount(hotplug, fake_nbd):
    s = hotplug
    assert s.target_on() is True
    s.storage_mount(session=OWNER)
    lease = s.storage_service.lease
    assert run_with_timeout(s.target_off) is True
    assert s.storage_service.lease is lease
    assert len(fake_nbd) == 2


def test_power_off_keeps_write(hotplug, fake_nbd):
    s = hotplug
    assert s.target_on() is True
    s.storage_to_host()
    lease = make_lease(s.storage_service, session=OWNER)
    assert run_with_timeout(s.target_off) is True
    assert s.storage_service.lease is lease


def test_foreign_target_lock_aborts_lease(server, fake_nbd):
    """A session may lock the target by force while another one holds a
    lease: the lease of the other session is ended."""
    s = server
    s.storage_mount(session=Session('owner', 'key-owner'))
    assert s.storage_service.lease is not None
    assert s.target_lock(session=Session('other', 'key-other'), force=True) is True
    for _ in range(50):
        if s.storage_service.lease is None:
            break
        time.sleep(0.02)
    assert s.storage_service.lease is None


def test_stop_releases_mount(make_server, fake_nbd):
    s = make_storage_server(make_server)
    assert s.start() is True
    s.storage_mount(session=OWNER)
    s.stop()
    assert s.storage_service.lease is None
    assert fake_nbd == []


def test_leftovers_released_at_start(make_server, fake_nbd, monkeypatch):
    """NBD devices and exports of an agent that did not stop properly are
    released (requires root)."""
    import mtda.services.storage
    import mtda.storage.nbd
    from mtda.services.storage import StorageService
    calls = []
    monkeypatch.setattr(mtda.storage.nbd, 'cleanup',
                        lambda: calls.append('cleanup') or ['/dev/nbd3'])
    s = make_storage_server(make_server)
    monkeypatch.setattr(mtda.services.storage.os, 'geteuid', lambda: 1000)
    StorageService.cleanup_leftovers(s)
    assert calls == []
    monkeypatch.setattr(mtda.services.storage.os, 'geteuid', lambda: 0)
    StorageService.cleanup_leftovers(s)
    assert calls == ['cleanup']


def test_export_released_by_holder(hotplug):
    s = hotplug
    service = s.storage_service
    s.storage_to_host()
    lease = make_lease(service, LEASE.EXPORT, OWNER)
    requested = []

    def request(reason):
        requested.append(reason)
        # the holder ends the lease from another thread (as its tunnel
        # is closed)
        threading.Thread(target=service.export_closed, args=(lease,)).start()

    lease.request_fn = request
    cleanup = []
    lease.cleanup_fn = lambda: cleanup.append('cleanup')
    assert run_with_timeout(lambda: service.release(session=OWNER)) is True
    assert requested == [f'released by {OWNER}']
    assert service.lease is None
    assert lease.done.is_set()
    assert cleanup == ['cleanup']


def test_export_stopped_after_timeout(hotplug):
    s = hotplug
    service = s.storage_service
    service.release_timeout = 0.1
    s.storage_to_host()
    lease = make_lease(service, LEASE.EXPORT, OWNER)
    requested = []
    lease.request_fn = requested.append
    cleanup = []
    lease.cleanup_fn = lambda: cleanup.append('cleanup')
    assert run_with_timeout(lambda: service.release(session=OWNER)) is True
    assert requested == [f'released by {OWNER}']
    assert cleanup == ['cleanup']
    assert service.lease is None
    assert lease.done.is_set()


def test_forced_release_does_not_wait(hotplug):
    s = hotplug
    service = s.storage_service
    service.release_timeout = 60
    s.storage_to_host()
    lease = make_lease(service, LEASE.EXPORT, OWNER)
    calls = []
    lease.request_fn = lambda reason: calls.append(reason)
    lease.cleanup_fn = lambda: calls.append('cleanup')
    start = time.monotonic()
    assert run_with_timeout(lambda: service.release(force=True,
                                                    session=OTHER)) is True
    assert time.monotonic() - start < 2
    assert service.lease is None
    # the holder is told why before its export is stopped
    assert calls == [f'released by {OTHER} (forced)', 'cleanup']


def test_release_ends_once_released(hotplug):
    """The wait for the holder of an export is an upper bound: it ends as
    soon as the export was released."""
    s = hotplug
    service = s.storage_service
    service.release_timeout = 60
    s.storage_to_host()
    lease = make_lease(service, LEASE.EXPORT, OWNER)

    def request(reason):
        # the holder writes its data back and closes the tunnel
        timer = threading.Timer(0.3, service.export_closed, args=(lease,))
        timer.start()

    lease.request_fn = request
    start = time.monotonic()
    assert run_with_timeout(lambda: service.release(session=OWNER)) is True
    assert 0.3 <= time.monotonic() - start < 3
    assert service.lease is None


def test_shutdown_waits_for_copies(server, fake_nbd):
    """Copies are completed when the agent stops, new leases are
    refused."""
    s = server
    service = s.storage_service
    service.release_timeout = 5
    paths, lease, done = service._copy_mount(['p1'], False, OWNER)
    copied = threading.Event()

    def copy():
        time.sleep(0.3)
        copied.set()
        done()
    thread = threading.Thread(target=copy)
    thread.start()
    start = time.monotonic()
    run_with_timeout(lambda: s.release_storage('agent stopped'))
    thread.join()
    assert copied.is_set()
    assert time.monotonic() - start < 3
    assert service.lease is None
    with pytest.raises(RuntimeError, match='the agent is stopping'):
        s.storage_mount(session=OWNER)


def test_shutdown_stops_unresponsive_export(hotplug):
    s = hotplug
    service = s.storage_service
    service.release_timeout = 0.2
    s.storage_to_host()
    lease = make_lease(service, LEASE.EXPORT, OWNER)
    calls = []
    lease.request_fn = lambda reason: calls.append(reason)
    lease.cleanup_fn = lambda: calls.append('cleanup')
    errors = []
    s.error = errors.append
    run_with_timeout(lambda: s.release_storage('agent stopped'))
    assert calls == ['agent stopped', 'cleanup']
    assert service.lease is None
    assert any('not released within 0.2 s' in e for e in errors)


def test_busy_partitions_unmounted_lazily(server, fake_nbd, monkeypatch):
    import mtda.blockdev
    s = server
    service = s.storage_service
    monkeypatch.setattr(CONSTS.STORAGE, 'BUSY_TIMEOUT', 0.2)
    s.storage_mount('p1', session=OWNER)
    calls = []

    def umount_safely(path, timeout=0, remove=True):
        calls.append(timeout)
        return True

    monkeypatch.setattr(mtda.blockdev, 'umount_safely', umount_safely)
    errors = []
    s.error = errors.append
    assert service.release(session=OWNER) is True
    assert calls and 0 < calls[0] <= 0.2
    assert any('busy, unmounted lazily' in e for e in errors)
    assert service.lease is None
    assert FakeAttachment.detached == FakeAttachment.attached


def test_release_timeout_setting(make_server):
    s = make_server('[timeouts]\nstorage-release = 3\n')
    from conftest import attach_storage, FakeStorage
    import configparser
    service = attach_storage(s, FakeStorage(s.driver_ctx))
    parser = configparser.ConfigParser()
    parser.read_string('[timeouts]\nstorage-release = 3\n')
    service.load_config(parser)
    assert service.release_timeout == 3
    parser = configparser.ConfigParser()
    service.load_config(parser)
    assert service.release_timeout == CONSTS.STORAGE.RELEASE_TIMEOUT == 60


def test_inactive_session_ends_mount(server, fake_nbd):
    s = server
    s.storage_mount(session=OWNER)
    events = []

    def notify(what, info):
        if what == CONSTS.EVENTS.STORAGE:
            events.append(info)
    s.notify = notify
    _inactive(s, OTHER)
    assert s.storage_service.lease is not None
    _inactive(s, OWNER)
    assert s.storage_service.lease is None
    assert fake_nbd == []
    assert events == [f'primary {CONSTS.STORAGE.RELEASED} mount session '
                      f'{OWNER_SESSION} inactive',
                      f'primary {CONSTS.STORAGE.UNLOCKED} '
                      f'{CONSTS.STORAGE.ON_HOST}']


def test_inactive_session_ends_export(hotplug):
    s = hotplug
    service = s.storage_service
    service.release_timeout = 60
    s.storage_to_host()
    lease = make_lease(service, LEASE.EXPORT, OWNER)
    calls = []
    lease.request_fn = lambda reason: calls.append(reason)
    lease.cleanup_fn = lambda: calls.append('cleanup')
    _inactive(s, OWNER)
    assert calls == [f'session {OWNER_SESSION} inactive', 'cleanup']
    assert service.lease is None


def test_commit_refused_while_leased(server, fake_nbd, monkeypatch):
    s = server
    monkeypatch.setattr(s.storage_service.driver, 'commit', lambda: True, raising=False)
    s.storage_mount(session=OWNER)
    with pytest.raises(RuntimeError, match='in use'):
        s.storage_commit(session=OWNER)
    s.storage_service.release(session=OWNER)
    assert s.storage_commit(session=OWNER) is True


def test_layout(server, fake_nbd):
    s = server
    with pytest.raises(RuntimeError, match='not attached to host'):
        s.storage_layout()
    s.storage_to_host()
    layout = s.storage_layout()
    assert layout == {
        'format': 'raw', 'size': 1024, 'table': 'gpt', 'fstype': None,
        'label': None, 'partitions': [
            {'number': 1, 'size': 256, 'fstype': 'vfat', 'label': 'BOOT'},
            {'number': 2, 'size': 768, 'fstype': 'ext4', 'label': 'root'}]}
    # inspected read-only, then detached
    assert FakeAttachment.attached[0].readonly is True
    assert FakeAttachment.detached == FakeAttachment.attached
    assert s.storage_service.lease is None


def test_layout_of_mounted_storage(server, fake_nbd):
    s = server
    s.storage_mount('p1', session=OWNER)
    assert s.storage_layout(session=OTHER)['table'] == 'gpt'
    assert len(FakeAttachment.attached) == 1


def test_layout_refused_while_written(server, fake_nbd):
    s = server
    s.storage_to_host()
    make_lease(s.storage_service, session=OWNER)
    with pytest.raises(RuntimeError, match=f'written by {OWNER}'):
        s.storage_layout()


def test_servicer_storage_layout(server, fake_nbd):
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    server.storage_to_host()
    r = MtdaServicer(server).StorageLayout(mtda_pb2.StorageRequest(),
                                           FakeContext())
    assert (r.format, r.size, r.table) == ('raw', 1024, 'gpt')
    assert [(p.number, p.fstype, p.label) for p in r.partitions] == [
        (1, 'vfat', 'BOOT'), (2, 'ext4', 'root')]


def test_no_lock_held_during_storage_operations(server, fake_nbd,
                                                monkeypatch):
    s = server
    held = []
    for call in ('to_host', 'to_target', 'medium', 'close'):
        original = getattr(s.storage_service.driver, call)

        def checked(original=original):
            held.append(s.state.held())
            return original()
        monkeypatch.setattr(s.storage_service.driver, call, checked)
    s.storage_mount(session=OWNER)
    s.storage_layout(session=OWNER)
    s.storage_service.release(session=OWNER)
    s.storage_to_target()
    s.target_on()
    s.target_off()
    s.storage_to_host()
    assert len(held) > 4 and not any(held)


def test_events_derived_from_state(server, fake_nbd):
    s = server
    events = []
    s.notify = lambda what, info: events.append(f'{what} {info}')
    s.storage_mount(session=OWNER)
    s.storage_service.release(session=OWNER)
    s.storage_to_target(session=OWNER)
    s.target_on(session=OWNER)
    s.target_off(session=OWNER)
    assert events == [
        'STORAGE primary HOST',
        f'STORAGE primary LOCKED shared storage in use (mounted by {OWNER_SESSION})',
        f'STORAGE primary RELEASED mount released by {OWNER}',
        'STORAGE primary UNLOCKED HOST',
        'STORAGE primary TARGET',
        'TARGET ON',
        'STORAGE primary LOCKED target is on',
        'TARGET OFF',
        'STORAGE primary UNLOCKED TARGET']


def test_lease_end_waits_for_power_operation(server, fake_nbd, monkeypatch):
    """Ending a lease is never refused: a long power operation (e.g. the
    idle power off running the power off script) is waited for, beyond
    the timeout of the other operations."""
    from mtda.state import Op
    s = server
    monkeypatch.setattr(CONSTS.STATE, 'WAIT_TIMEOUT', 0.1)
    s.storage_mount(session=OWNER)
    lease = s.storage_service.lease
    reserved = []
    thread = threading.Thread(target=lambda: reserved.append(
        s.state.reserve(Op.POWER_OFF, timeout=5)))
    thread.start()
    thread.join(5)
    ending = threading.Thread(target=s.storage_service.export_closed,
                              args=(lease,))
    ending.start()
    ending.join(0.3)
    assert ending.is_alive()
    reserved[0].abort()
    ending.join(5)
    assert not ending.is_alive()
    assert s.storage_service.lease is None
    assert fake_nbd == []


def failing(log, what):
    def switch():
        log.append(what)
        raise OSError(f'{what} failed')
    return switch


def storage_state(s, name='primary'):
    return s.state.snapshot().storages[name]


def test_raising_swap_records_unknown_location(server, fake_nbd,
                                               monkeypatch, capsys):
    """A driver raising while the storage is swapped leaves it at an
    unknown location (the error is reported) until it is swapped
    again."""
    s = server
    log = []
    for what in ('to_target', 'to_host'):
        assert s.storage_to_target() is True
        with monkeypatch.context() as m:
            m.setattr(s.storage_service.driver, what, failing(log, what))
            with pytest.raises(OSError, match=f'{what} failed'):
                getattr(s, f'storage_{what}')()
        location = 'target' if what == 'to_target' else 'host'
        assert storage_state(s).location == CONSTS.STORAGE.UNKNOWN
        assert storage_state(s).transition is None
        assert f'cannot switch storage to {location}: {what} failed' in \
            capsys.readouterr().err
        # attached again: the location is recorded
        assert getattr(s, f'storage_{what}')() is True
    assert log == ['to_target', 'to_host']
    assert storage_state(s).location == CONSTS.STORAGE.ON_HOST


def test_refused_swap_keeps_location(server, fake_nbd, monkeypatch):
    s = server
    assert s.storage_to_host() is True
    monkeypatch.setattr(s.storage_service.driver, 'to_target', lambda: False)
    assert s.storage_to_target() is False
    assert storage_state(s).location == CONSTS.STORAGE.ON_HOST


def test_lease_after_raising_to_host(server, fake_nbd, monkeypatch):
    s = server
    assert s.storage_to_target() is True
    with monkeypatch.context() as m:
        m.setattr(s.storage_service.driver, 'to_host', failing([], 'to_host'))
        with pytest.raises(OSError, match='to_host failed'):
            s.storage_mount(session=OWNER)
    assert s.storage_service.lease is None
    assert storage_state(s).lease is None
    assert storage_state(s).location == CONSTS.STORAGE.UNKNOWN
    assert storage_state(s).transition is None
    assert fake_nbd == []
    # the next lease attaches it to the host
    s.storage_mount(session=OWNER)
    assert storage_state(s).location == CONSTS.STORAGE.ON_HOST


def test_unknown_storage_attached_on_power_on(server, fake_nbd, monkeypatch):
    s = server
    assert s.storage_to_target() is True
    with monkeypatch.context() as m:
        m.setattr(s.storage_service.driver, 'to_host', failing([], 'to_host'))
        with pytest.raises(OSError):
            s.storage_to_host()
    s.storage_service.driver.calls.clear()
    assert run_with_timeout(s.target_on) is True
    assert s.storage_service.driver.calls == ['to_target']
    assert storage_state(s).location == CONSTS.STORAGE.ON_TARGET


def test_power_on_raising_to_target(server, fake_nbd, monkeypatch, capsys):
    s = server
    assert s.storage_to_host() is True
    monkeypatch.setattr(s.storage_service.driver, 'to_target', failing([], 'to_target'))
    # the start fails: the target is stopped again
    assert s.target_on() is False
    assert s.target_status() == CONSTS.POWER.OFF
    assert storage_state(s).location == CONSTS.STORAGE.UNKNOWN
    assert storage_state(s).transition is None
    assert 'cannot switch storage to target: to_target failed' in \
        capsys.readouterr().err


# -- write stages ---------------------------------------------------------------

def writable(s, monkeypatch, write=None):
    """Let the storage of s be opened and written (with write(data) if
    given), returns the data written."""
    driver = s.storage_service.driver
    written = []

    def record(data):
        written.append(data)
        return len(data)
    monkeypatch.setattr(driver, 'open', lambda: True, raising=False)
    monkeypatch.setattr(driver, 'write', write or record, raising=False)
    return written


def storage_events(s):
    """STORAGE events published by s from now on (without the progress of
    the writes)."""
    events = []

    def notify(what, info):
        if what == CONSTS.EVENTS.STORAGE:
            events.append(info.replace(' WRITING ', ' WRITING:', 1)
                          .split(':')[0])
    s.notify = notify
    return events


def end_of_write(s, data=b''):
    """Let the writer of s write data and complete (empty chunk), wait for
    it."""
    writer = s.storage_service.writer
    if data:
        writer.enqueue(data)
    writer.enqueue(b'')
    return run_with_timeout(lambda: s.storage_flush(len(data),
                                                    session=OWNER))


def write_stage(s):
    lease = storage_state(s).lease
    return None if lease is None else (lease.kind, lease.stage, lease.reason)


def test_write_stages(server, fake_nbd, monkeypatch):
    s = server
    written = writable(s, monkeypatch)
    s.storage_to_host()
    events = storage_events(s)
    s.storage_open(4, session=OWNER)
    assert write_stage(s) == (LEASE.WRITE, LEASE.WRITING, None)
    assert s.storage_status()[:2] == (CONSTS.STORAGE.ON_HOST, True)
    assert end_of_write(s, b'data') is True
    assert written == [b'data']
    assert write_stage(s) == (LEASE.WRITE, LEASE.DONE, None)
    assert s.storage_status()[1] is False
    assert s.storage_close(session=OWNER) is True
    # no stage once the lease ended
    assert write_stage(s) is None
    assert s.storage_status()[1] is False
    assert events == [
        f'primary LOCKED shared storage in use (written by {OWNER_SESSION})',
        f'primary OPENED {OWNER_SESSION}',
        'primary WRITING',
        'primary INITIALIZED',
        'primary UNLOCKED HOST']


def test_failed_write(server, fake_nbd, monkeypatch):
    s = server

    def failing_write(data):
        raise OSError('disk full')
    writable(s, monkeypatch, failing_write)
    s.storage_to_host()
    events = storage_events(s)
    s.storage_open(4, session=OWNER)
    assert end_of_write(s, b'data') is False
    assert write_stage(s) == (LEASE.WRITE, LEASE.FAILED, 'disk full')
    assert s.storage_status()[1] is False
    assert events[-2:] == ['primary WRITING', 'primary CORRUPTED disk full']


def test_inactive_session_corrupts_write(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    s.storage_open(4, session=OWNER)
    events = storage_events(s)
    _inactive(s, OWNER)
    assert write_stage(s) is None
    # the writer ending once the lease is closed does not report success
    assert events == ['primary CORRUPTED', 'primary WRITING',
                      'primary UNLOCKED HOST']


def test_inactive_session_after_write(server, fake_nbd, monkeypatch):
    """The image is reported as corrupted even if it was written (as
    before the write stages were recorded)."""
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    s.storage_open(4, session=OWNER)
    assert end_of_write(s, b'data') is True
    events = storage_events(s)
    _inactive(s, OWNER)
    assert events == ['primary CORRUPTED', 'primary UNLOCKED HOST']


def test_writer_ending_while_closed(server, fake_nbd, monkeypatch):
    """The writer records the end of the write while the storage is
    reserved by close(), which waits for the writer: no deadlock."""
    s = server
    entered, go = threading.Event(), threading.Event()

    def blocking_write(data):
        entered.set()
        go.wait(5)
        return len(data)
    writable(s, monkeypatch, blocking_write)
    s.storage_to_host()
    s.storage_open(4, session=OWNER)
    events = storage_events(s)
    s.storage_service.writer.enqueue(b'data')
    assert entered.wait(5)
    closing = threading.Thread(target=lambda: s.storage_close(session=OWNER),
                               daemon=True)
    closing.start()
    for _ in range(100):
        if storage_state(s).transition == 'closing':
            break
        time.sleep(0.01)
    assert storage_state(s).transition == 'closing'
    go.set()
    closing.join(5)
    assert not closing.is_alive(), 'deadlock'
    assert write_stage(s) is None
    assert events == ['primary WRITING', 'primary CORRUPTED',
                      'primary UNLOCKED HOST']
