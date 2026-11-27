# ---------------------------------------------------------------------------
# Unit tests for the locks of the shared storages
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

from mtda.session_id import Session
from mtda.state import AGENT, TARGET, Denied

from conftest import (FakeAttachment, FakeContext, hold, make_storage_server,
                      run_with_timeout)

OWNER = Session('owner')
OTHER = Session('other')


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


def storage_state(s, name='primary'):
    return s.state.snapshot().storages[name]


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


# -- lock ---------------------------------------------------------------------

def test_mount_attaches_to_host(server, fake_nbd):
    s = server
    service = s.storage_service
    paths = s.storage_mount(session=OWNER)
    assert service.driver.calls == ['to_host']
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST
    assert [p.split('/')[-2:] for p in paths] == [['storage', 'p1'],
                                                  ['storage', 'p2']]
    assert fake_nbd == [('/dev/nbd0p1', paths[0], False),
                        ('/dev/nbd0p2', paths[1], False)]
    assert service.holder is OWNER
    assert [use.session for use in service.uses] == [OWNER]
    assert storage_state(s).locked_by is OWNER
    assert FakeAttachment.attached[0].medium.path == '/dev/fake-primary'


def test_mount_partition(server, fake_nbd):
    s = server
    assert s.storage_mount('p2', session=OWNER)[0].endswith('/p2')
    assert mountpoints(fake_nbd) == ['p2']
    # more partitions may be mounted by the holder (in the same mount)
    assert s.storage_mount('1', session=OWNER)[0].endswith('/p1')
    assert mountpoints(fake_nbd) == ['p2', 'p1']
    assert len(FakeAttachment.attached) == 1
    assert len(s.storage_service.uses) == 1


def test_mount_read_only(server, fake_nbd):
    s = server
    s.storage_mount('p1', readonly=True, session=OWNER)
    assert FakeAttachment.attached[0].readonly is True
    assert fake_nbd[0][2] is True
    with pytest.raises(RuntimeError, match='read-only'):
        s.storage_mount('p2', session=OWNER)
    # still mounted
    assert s.storage_service.holder is OWNER


def test_mount_unknown_partition(server, fake_nbd):
    s = server
    with pytest.raises(RuntimeError, match='partition 3 not found'):
        s.storage_mount('p3', session=OWNER)
    # the use ended and the medium was detached
    assert s.storage_service.holder is None
    assert s.storage_service.uses == ()
    assert FakeAttachment.detached == FakeAttachment.attached


def test_other_owner_refused(server, fake_nbd, monkeypatch):
    s = server
    monkeypatch.setattr(s.storage_service.driver, 'open', lambda: True,
                        raising=False)
    s.storage_mount(session=OWNER)
    for call in (lambda: s.storage_mount(session=OTHER),
                 lambda: s.storage_open(session=OTHER),
                 lambda: s.storage_to_target(session=OTHER),
                 lambda: s.storage_toggle(session=OTHER),
                 lambda: s.storage_layout(session=OTHER),
                 lambda: s.storage_copy_to('p1', '/x', iter([b'x']),
                                           session=OTHER),
                 # the agent itself is another owner
                 lambda: s.storage_to_host()):
        with pytest.raises(Denied, match=f'shared storage in use by '
                                         f'{OWNER.name}'):
            call()
    assert s.storage_locked(session=OTHER) is True
    assert s.storage_locked(session=OWNER) is False
    assert s.storage_service.holder is OWNER


def test_same_owner_allowed(server, fake_nbd):
    """Sessions of the same key share the storage: the holder may do
    anything (mount more partitions, swap it...)."""
    s = server
    alice1 = Session('alice@pc', 'key-alice')
    alice2 = Session('alice@laptop', 'key-alice')
    s.storage_mount('p1', session=alice1)
    assert s.storage_mount('p2', session=alice2)[0].endswith('/p2')
    assert s.storage_to_target(session=alice2) is True
    assert s.storage_to_host(session=alice2) is True
    assert s.storage_service.holder is alice1
    assert s.storage_service.release(session=alice2) is True
    assert s.storage_service.holder is None


def test_anonymous_sessions_do_not_share_storages(server, fake_nbd):
    """Anonymous sessions only own the storages they locked under their
    name, unlike sessions sharing a key."""
    s = server
    alice, bob = Session('alice@pc'), Session('bob@pc2')
    s.storage_mount('p1', session=alice)
    with pytest.raises(Denied, match='in use by alice@pc'):
        s.storage_mount('p2', session=bob)
    with pytest.raises(Denied, match='in use by alice@pc'):
        s.storage_service.release(session=bob)
    assert s.storage_service.holder is alice
    # alice may still mount more partitions and release her own mount
    assert s.storage_mount('p2', session=alice)[0].endswith('/p2')
    assert s.storage_service.release(session=alice) is True
    assert s.storage_service.holder is None


def test_mount_refused_when_target_locked(server, fake_nbd):
    from mtda.access import check, LockDenied
    s = server
    assert s.target_lock(session=Session('other', 'key-other')) is True
    with pytest.raises(LockDenied, match='target is locked'):
        check(s.state, 'owner#key-owner', 'StorageMount')
    assert s.storage_service.holder is None


def test_mount_without_medium(server, fake_nbd, monkeypatch):
    s = server
    monkeypatch.setattr(s.storage_service.driver, 'medium', lambda: None)
    with pytest.raises(RuntimeError, match='cannot be accessed'):
        s.storage_mount(session=OWNER)
    assert s.storage_service.holder is None


def test_lock_events(server, fake_nbd):
    s = server
    events = storage_events(s)
    s.storage_mount('p1', session=OWNER)
    s.storage_mount('p2', session=OWNER)
    # locked first, then attached to the host
    assert events == [f'primary LOCKED in use by {OWNER.name}',
                      'primary HOST']
    assert s.storage_service.release(session=OWNER) is True
    assert events[2:] == [f'primary RELEASED released by {OWNER}',
                          'primary UNLOCKED HOST']


def test_release_by_holder(server, fake_nbd):
    s = server
    s.storage_mount(session=OWNER)
    assert s.storage_service.release(session=OWNER) is True
    assert s.storage_service.holder is None
    assert storage_state(s).locked_by is None
    assert fake_nbd == []
    assert FakeAttachment.detached == FakeAttachment.attached
    assert s.storage_service.release(session=OWNER) is False


def test_release_only_by_holder(server, fake_nbd):
    s = server
    s.storage_mount(session=OWNER)
    with pytest.raises(Denied, match=f'in use by {OWNER.name}'):
        s.storage_release(session=OTHER)
    assert s.storage_service.holder is OWNER
    assert len(fake_nbd) == 2


def test_release_of_free_storage(server, fake_nbd):
    s = server
    assert s.storage_release(session=OWNER) is False
    # held by the target: nothing to release
    assert s.target_on() is True
    assert s.storage_release(session=OWNER) is False
    assert s.storage_service.holder is TARGET


def test_holder_swaps_while_mounted(server, fake_nbd):
    """The holder may do anything on its storage (misuse is its fault)."""
    s = server
    s.storage_mount(session=OWNER)
    assert s.storage_to_target(session=OWNER) is True
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET
    assert s.storage_service.holder is OWNER
    assert s.storage_service.release(session=OWNER) is True
    assert fake_nbd == []


def test_agent_operations(server, fake_nbd):
    """Operations without a session lock the storage for the agent."""
    s = server
    use = hold(s.storage_service)
    assert s.storage_service.holder is AGENT
    assert storage_state(s).locked_by is AGENT
    from mtda.state import describe_state
    assert describe_state(s.state.snapshot())['storages']['primary'] == {
        'location': CONSTS.STORAGE.UNKNOWN, 'locked_by': 'the agent'}
    assert s.storage_to_host() is True
    with pytest.raises(Denied, match='in use by the agent'):
        s.storage_to_host(session=OWNER)
    s.storage_service._end(use)
    assert s.storage_service.holder is None


# -- reference counting -------------------------------------------------------

def test_one_off_operations_lock_while_they_run(server, fake_nbd):
    s = server
    events = storage_events(s)
    assert s.storage_to_host(session=OWNER) is True
    assert s.storage_copy_to('p1', '/x', iter([b'x']), session=OWNER) == \
        ('/x', 1)
    assert s.storage_layout(session=OWNER)['table'] == 'gpt'
    assert s.storage_service.holder is None
    assert s.storage_service.uses == ()
    locked = f'primary LOCKED in use by {OWNER.name}'
    assert events == [locked, 'primary HOST', 'primary UNLOCKED HOST',
                      locked, 'primary UNLOCKED HOST',
                      locked, 'primary UNLOCKED HOST']


def test_copy_from_locks_until_closed(server, fake_nbd, tmp_path):
    s = server
    (tmp_path / 'fs' / 'fake-primaryp1').mkdir(parents=True)
    (tmp_path / 'fs' / 'fake-primaryp1' / 'f').write_bytes(b'data')
    source = s.storage_copy_from('p1', '/f', session=OWNER)
    assert s.storage_service.holder is OWNER
    with pytest.raises(Denied):
        s.storage_mount(session=OTHER)
    source.close()
    assert s.storage_service.holder is None


def test_mount_keeps_lock_across_copies(server, fake_nbd):
    s = server
    s.storage_mount('p1', session=OWNER)
    assert s.storage_copy_to('p2', '/x', iter([b'x']), session=OWNER) == \
        ('/x', 1)
    assert s.storage_layout(session=OWNER)['table'] == 'gpt'
    assert s.storage_to_host(session=OWNER) is True
    # the one-off uses ended, the mount stays
    assert s.storage_service.holder is OWNER
    assert s.storage_service.uses == (s.storage_service._mount_use,)
    assert sorted(s.storage_service._mount_use.mounts.points) == [1, 2]


def test_export_locks_until_tunnel_closed(hotplug, monkeypatch):
    import socket
    import mtda.services.storage
    s = hotplug
    stopped = []

    class Export:
        def __init__(self, medium, path, readonly=None):
            pass

        def start(self):
            pass

        def connect(self):
            self.socket, self.peer = socket.socketpair()
            return self.socket

        def stop(self):
            stopped.append(True)

    monkeypatch.setattr(mtda.services.storage, 'NbdExport', Export)
    tunnel = s.storage_export(session=OWNER)
    assert s.storage_service.holder is OWNER
    assert s.storage_to_host(session=OWNER) is True
    assert s.storage_service.holder is OWNER
    tunnel.close()
    assert stopped == [True]
    assert s.storage_service.holder is None


# -- target -------------------------------------------------------------------

def test_target_holds_storage_while_on(server, fake_nbd):
    s = server
    events = storage_events(s)
    assert s.target_on() is True
    assert s.storage_service.holder is TARGET
    assert storage_state(s).locked_by is TARGET
    for call in (lambda: s.storage_mount(session=OWNER),
                 lambda: s.storage_to_host(session=OWNER),
                 lambda: s.storage_copy_to('p1', '/x', iter([b'x']),
                                           session=OWNER)):
        with pytest.raises(Denied, match='in use by the target'):
            call()
    assert s.storage_locked(session=OWNER) is True
    assert s.target_off() is True
    assert s.storage_service.holder is None
    assert events == ['primary LOCKED in use by the target',
                      'primary TARGET',
                      'primary UNLOCKED TARGET']
    assert fake_nbd == []


def test_target_hold_is_idempotent(server):
    s = server
    service = s.storage_service
    events = storage_events(s)
    service.target_changed(CONSTS.POWER.ON)
    service.target_changed(CONSTS.POWER.UNSURE)
    service.before_target_start()
    assert service.holder is TARGET
    assert service.uses == ()
    service.after_target_stop()
    assert service.holder is None
    service.after_target_stop()
    service.target_changed(CONSTS.POWER.OFF)
    assert events == ['primary LOCKED in use by the target',
                      'primary TARGET',
                      'primary UNLOCKED TARGET']


def test_hotplug_storage_never_held_by_target(hotplug, fake_nbd):
    s = hotplug
    assert s.target_on() is True
    assert s.storage_service.holder is None
    s.storage_service.target_changed(CONSTS.POWER.UNSURE)
    assert s.storage_service.holder is None
    s.storage_mount(session=OWNER)
    assert s.storage_service.holder is OWNER
    assert run_with_timeout(s.target_off) is True
    assert s.storage_service.holder is OWNER


def test_power_on_refused_while_mounted(server, fake_nbd, capsys):
    s = server
    s.storage_mount(session=OWNER)
    calls = list(s.storage_service.driver.calls)
    for session in (OWNER, OTHER):
        assert s.target_on(session=session) is False
        assert f'cannot power on: shared storage in use by {OWNER.name}' \
            in capsys.readouterr().err
    assert s.target_status() == CONSTS.POWER.OFF
    # nothing was released
    assert s.storage_service.holder is OWNER
    assert len(fake_nbd) == 2
    assert s.storage_service.driver.calls == calls
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST


def test_hold_released_after_failed_start(server, fake_nbd):
    s = server
    s.machine.backend.fail = True
    assert s.target_on() is False
    assert s.target_status() == CONSTS.POWER.OFF
    assert s.storage_service.holder is None
    s.machine.backend.fail = False
    s.storage_mount(session=OWNER)
    assert s.storage_service.holder is OWNER


def test_hold_kept_while_power_unknown(server, fake_nbd, monkeypatch):
    s = server
    assert s.target_on() is True

    def off():
        s.machine.backend.state = CONSTS.POWER.UNSURE
        return False

    monkeypatch.setattr(s.machine.backend, 'off', off)
    assert s.target_off() is False
    assert s.storage_service.holder is TARGET
    with pytest.raises(Denied, match='in use by the target'):
        s.storage_mount(session=OWNER)


def test_power_off_keeps_hotplug_write(hotplug, fake_nbd):
    s = hotplug
    assert s.target_on() is True
    s.storage_to_host()
    use = hold(s.storage_service, session=OWNER, write=True)
    assert run_with_timeout(s.target_off) is True
    assert s.storage_service.uses == (use,)


def test_target_powered_on_outside_while_held(server, fake_nbd, capsys):
    """The target is given the storage once its session released it."""
    s = server
    s.storage_mount(session=OWNER)
    s.storage_service.target_changed(CONSTS.POWER.ON)
    assert 'the target was powered on outside of the agent while shared ' \
           f'storage is in use by {OWNER.name}' in capsys.readouterr().err
    assert s.storage_service.holder is OWNER
    events = storage_events(s)
    assert s.storage_service.release(session=OWNER) is True
    assert s.storage_service.holder is TARGET
    assert events == [f'primary RELEASED released by {OWNER}',
                      'primary LOCKED in use by the target']


# -- revocation ---------------------------------------------------------------

def test_foreign_target_lock_ends_uses(server, fake_nbd):
    """A session may lock the target by force while another one holds a
    storage: its uses are ended."""
    s = server
    s.storage_mount(session=Session('owner', 'key-owner'))
    assert s.target_lock(session=Session('other', 'key-other'),
                         force=True) is True
    for _ in range(50):
        if s.storage_service.holder is None:
            break
        time.sleep(0.02)
    assert s.storage_service.holder is None
    assert fake_nbd == []


def test_own_target_lock_keeps_uses(server, fake_nbd):
    s = server
    owner = Session('owner', 'key-owner')
    s.storage_mount(session=owner)
    assert s.target_lock(session=Session('owner@pc2', 'key-owner')) is True
    time.sleep(0.1)
    assert s.storage_service.holder is owner


def test_stop_releases_mount(make_server, fake_nbd):
    s = make_storage_server(make_server)
    assert s.start() is True
    s.storage_mount(session=OWNER)
    s.stop()
    assert s.storage_service.holder is None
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


def export_use(s, session=OWNER):
    """A use of the storage of s as if it was exported to session."""
    s.storage_to_host()
    return hold(s.storage_service, session)


def test_export_released_by_holder(hotplug):
    s = hotplug
    service = s.storage_service
    use = export_use(s)
    requested = []

    def request(reason):
        requested.append(reason)
        # the holder ends the use from another thread (as its tunnel is
        # closed)
        threading.Thread(target=service.export_closed, args=(use,)).start()

    use.request_fn = request
    cleanup = []
    use.cleanup_fn = lambda: cleanup.append('cleanup')
    events = storage_events(s)
    assert run_with_timeout(lambda: service.release(session=OWNER)) is True
    assert requested == [f'released by {OWNER}']
    assert service.holder is None
    assert use.done.is_set()
    assert cleanup == ['cleanup']
    # released by its holder in time: not by force
    assert events == ['primary UNLOCKED HOST']


def test_export_stopped_after_timeout(hotplug):
    s = hotplug
    service = s.storage_service
    service.release_timeout = 0.1
    use = export_use(s)
    requested = []
    use.request_fn = requested.append
    cleanup = []
    use.cleanup_fn = lambda: cleanup.append('cleanup')
    errors = []
    s.error = errors.append
    assert run_with_timeout(lambda: service.release(session=OWNER)) is True
    assert requested == [f'released by {OWNER}']
    assert cleanup == ['cleanup']
    assert service.holder is None
    assert use.done.is_set()
    assert any('not released by owner within 0.1 s' in e for e in errors)


def test_release_ends_once_released(hotplug):
    """The wait for the holder of an export is an upper bound: it ends as
    soon as the export was released."""
    s = hotplug
    service = s.storage_service
    service.release_timeout = 60
    use = export_use(s)

    def request(reason):
        # the holder writes its data back and closes the tunnel
        timer = threading.Timer(0.3, service.export_closed, args=(use,))
        timer.start()

    use.request_fn = request
    start = time.monotonic()
    assert run_with_timeout(lambda: service.release(session=OWNER)) is True
    assert 0.3 <= time.monotonic() - start < 3
    assert service.holder is None


def test_shutdown_waits_for_copies(server, fake_nbd):
    """Copies are completed when the agent stops, new locks are
    refused."""
    s = server
    service = s.storage_service
    service.release_timeout = 5
    paths, use, done = service._copy_mount(['p1'], False, OWNER)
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
    assert service.holder is None
    with pytest.raises(Denied, match='the agent is stopping'):
        s.storage_mount(session=OWNER)


def test_stopping_refuses_new_locks_but_not_the_target(server, fake_nbd):
    s = server
    s.state.set_stopping()
    for call in (lambda: s.storage_mount(session=OWNER),
                 lambda: s.storage_to_host(session=OWNER),
                 lambda: s.storage_to_host()):
        with pytest.raises(Denied, match='the agent is stopping'):
            call()
    assert s.target_on() is True
    assert s.storage_service.holder is TARGET


def test_shutdown_stops_unresponsive_export(hotplug):
    s = hotplug
    service = s.storage_service
    service.release_timeout = 0.2
    use = export_use(s)
    calls = []
    use.request_fn = lambda reason: calls.append(reason)
    use.cleanup_fn = lambda: calls.append('cleanup')
    errors = []
    s.error = errors.append
    events = storage_events(s)
    run_with_timeout(lambda: s.release_storage('agent stopped'))
    assert calls == ['agent stopped', 'cleanup']
    assert service.holder is None
    assert any('not released by owner within 0.2 s' in e for e in errors)
    assert events == ['primary RELEASED agent stopped',
                      'primary UNLOCKED HOST']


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
    assert service.holder is None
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
    events = storage_events(s)
    _inactive(s, OTHER)
    assert s.storage_service.holder is OWNER
    _inactive(s, OWNER)
    assert s.storage_service.holder is None
    assert fake_nbd == []
    assert events == [f'primary RELEASED session {OWNER} inactive',
                      'primary UNLOCKED HOST']


def test_inactive_session_ends_export_at_once(hotplug):
    s = hotplug
    service = s.storage_service
    service.release_timeout = 60
    use = export_use(s)
    calls = []
    use.request_fn = lambda reason: calls.append(reason)
    use.cleanup_fn = lambda: calls.append('cleanup')
    start = time.monotonic()
    _inactive(s, OWNER)
    assert time.monotonic() - start < 2
    assert calls == [f'session {OWNER} inactive', 'cleanup']
    assert service.holder is None


# -- other operations ---------------------------------------------------------

def test_commit_only_by_holder(server, fake_nbd, monkeypatch):
    s = server
    monkeypatch.setattr(s.storage_service.driver, 'commit', lambda: True,
                        raising=False)
    s.storage_mount(session=OWNER)
    with pytest.raises(Denied, match=f'cannot commit changes, shared storage '
                                     f'in use by {OWNER.name}'):
        s.storage_commit(session=OTHER)
    assert s.storage_commit(session=OWNER) is True
    s.storage_service.release(session=OWNER)
    assert s.storage_commit(session=OTHER) is True
    assert s.storage_service.holder is None


def test_layout(server, fake_nbd):
    s = server
    with pytest.raises(RuntimeError, match='not attached to host'):
        s.storage_layout()
    assert s.storage_service.holder is None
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
    assert s.storage_service.holder is None


def test_layout_of_mounted_storage(server, fake_nbd):
    s = server
    s.storage_mount('p1', session=OWNER)
    assert s.storage_layout(session=OWNER)['table'] == 'gpt'
    assert len(FakeAttachment.attached) == 1
    with pytest.raises(Denied, match=f'in use by {OWNER.name}'):
        s.storage_layout(session=OTHER)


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
            held.append(s.state.held() or s.storage_service._mutex.locked())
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


def test_events_published_once(server, fake_nbd):
    s = server
    events = []
    s.notify = lambda what, info: events.append(f'{what} {info}')
    s.storage_mount(session=OWNER)
    s.storage_service.release(session=OWNER)
    s.storage_to_target(session=OWNER)
    s.target_on(session=OWNER)
    s.target_off(session=OWNER)
    assert events == [
        f'STORAGE primary LOCKED in use by {OWNER.name}',
        'STORAGE primary HOST',
        f'STORAGE primary RELEASED released by {OWNER}',
        'STORAGE primary UNLOCKED HOST',
        f'STORAGE primary LOCKED in use by {OWNER.name}',
        'STORAGE primary TARGET',
        'STORAGE primary UNLOCKED TARGET',
        'STORAGE primary LOCKED in use by the target',
        'TARGET ON',
        'STORAGE primary UNLOCKED TARGET',
        'TARGET OFF']


def test_end_does_not_wait_for_power_operation(server, fake_nbd):
    """Ending a use never waits for a power operation (storages are not
    reserved in the agent state)."""
    from mtda.state import Op
    s = server
    s.storage_mount(session=OWNER)
    use = s.storage_service.uses[0]
    reserved = []
    thread = threading.Thread(target=lambda: reserved.append(
        s.state.reserve(Op.POWER_OFF, timeout=5)))
    thread.start()
    thread.join(5)
    try:
        run_with_timeout(lambda: s.storage_service.export_closed(use))
    finally:
        reserved[0].abort()
    assert s.storage_service.holder is None
    assert fake_nbd == []


# -- location -----------------------------------------------------------------

def failing(log, what):
    def switch():
        log.append(what)
        raise OSError(f'{what} failed')
    return switch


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
        assert s.storage_service.holder is None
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


def test_mount_after_raising_to_host(server, fake_nbd, monkeypatch):
    s = server
    assert s.storage_to_target() is True
    with monkeypatch.context() as m:
        m.setattr(s.storage_service.driver, 'to_host', failing([], 'to_host'))
        with pytest.raises(OSError, match='to_host failed'):
            s.storage_mount(session=OWNER)
    assert s.storage_service.holder is None
    assert storage_state(s).locked_by is None
    assert storage_state(s).location == CONSTS.STORAGE.UNKNOWN
    assert fake_nbd == []
    # the next mount attaches it to the host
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
    monkeypatch.setattr(s.storage_service.driver, 'to_target',
                        failing([], 'to_target'))
    # the start fails: the target is stopped again, the storage released
    assert s.target_on() is False
    assert s.target_status() == CONSTS.POWER.OFF
    assert storage_state(s).location == CONSTS.STORAGE.UNKNOWN
    assert s.storage_service.holder is None
    assert 'cannot switch storage to target: to_target failed' in \
        capsys.readouterr().err


# -- writes -------------------------------------------------------------------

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


def end_of_write(s, data=b''):
    """Let the writer of s write data and complete (empty chunk), wait for
    it."""
    writer = s.storage_service.writer
    if data:
        writer.enqueue(data)
    writer.enqueue(b'')
    return run_with_timeout(lambda: s.storage_flush(len(data),
                                                    session=OWNER))


def test_write_events(server, fake_nbd, monkeypatch):
    s = server
    written = writable(s, monkeypatch)
    s.storage_to_host()
    events = storage_events(s)
    s.storage_open(4, session=OWNER)
    assert s.storage_service.holder is OWNER
    assert s.storage_status()[:2] == (CONSTS.STORAGE.ON_HOST, True)
    assert end_of_write(s, b'data') is True
    assert written == [b'data']
    assert s.storage_status()[1] is False
    # still opened
    assert s.storage_service.holder is OWNER
    assert s.storage_close(session=OWNER) is True
    assert s.storage_service.holder is None
    assert s.storage_status()[1] is False
    assert events == [
        f'primary LOCKED in use by {OWNER.name}',
        f'primary OPENED {OWNER}',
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
    assert s.storage_status()[1] is False
    assert events[-2:] == ['primary WRITING', 'primary CORRUPTED disk full']
    s.storage_close(session=OWNER)
    assert events.count('primary CORRUPTED disk full') == 1


def test_open_requires_host(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_to_target()
    with pytest.raises(RuntimeError, match='shared storage not attached to '
                                           'host'):
        s.storage_open(4, session=OWNER)
    assert s.storage_service.holder is None


def test_open_twice_refused(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    s.storage_open(4, session=OWNER)
    with pytest.raises(RuntimeError, match='already opened'):
        s.storage_open(4, session=OWNER)
    with pytest.raises(Denied, match=f'in use by {OWNER.name}'):
        s.storage_open(4, session=OTHER)
    with pytest.raises(Denied, match=f'in use by {OWNER.name}'):
        s.storage_close(session=OTHER)
    assert s.storage_close(session=OWNER) is True
    assert s.storage_service.holder is None


def test_inactive_session_corrupts_write(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    s.storage_open(4, session=OWNER)
    events = storage_events(s)
    _inactive(s, OWNER)
    assert s.storage_service.holder is None
    # the writer ending once the storage is closed does not report again
    assert events == [f'primary RELEASED session {OWNER} inactive',
                      'primary CORRUPTED', 'primary WRITING',
                      'primary UNLOCKED HOST']


def test_inactive_session_after_write(server, fake_nbd, monkeypatch):
    """An image written completely is not reported corrupted when its
    session goes inactive."""
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    s.storage_open(4, session=OWNER)
    assert end_of_write(s, b'data') is True
    events = storage_events(s)
    _inactive(s, OWNER)
    assert events == [f'primary RELEASED session {OWNER} inactive',
                      'primary UNLOCKED HOST']


def test_writer_ending_while_closed(server, fake_nbd, monkeypatch):
    """The writer reports the end of the write while close() waits for
    it: no deadlock."""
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
    closing.join(0.2)
    assert closing.is_alive()
    go.set()
    closing.join(5)
    assert not closing.is_alive(), 'deadlock'
    assert s.storage_service.holder is None
    assert events == ['primary WRITING', 'primary CORRUPTED',
                      'primary UNLOCKED HOST']
