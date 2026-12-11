# ---------------------------------------------------------------------------
# Unit tests for the use of the shared storages on the agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import socket
import threading

import pytest

import mtda.constants as CONSTS

from mtda.session_id import Session

from conftest import (FakeAttachment, FakeContext, make_storage_server,
                      run_with_timeout)

OWNER = Session('owner')
OTHER = Session('other')

POWERED = 'shared storage cannot be used while the target is on'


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
    """A started server with fake power and a hotplugged storage not
    following the target."""
    s = make_storage_server(make_server)
    s.storage_service.driver.hotplug = True
    s.storage_service._follow = False
    assert run_with_timeout(s.start) is True
    yield s
    s.stop()


def mountpoints(fake_nbd):
    return [m[1].split('/')[-1] for m in fake_nbd]


def storage_location(s, name='default'):
    return s.storage_services[name].location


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


class FakeExport:
    """NbdExport replacement connected to a socket pair."""

    instances = []

    def __init__(self, medium, path, readonly=None):
        self.medium = medium
        self.readonly = readonly
        self.started = False
        self.stopped = 0
        FakeExport.instances.append(self)

    def start(self):
        self.started = True

    def connect(self):
        self.socket, self.peer = socket.socketpair()
        return self.socket

    def stop(self):
        self.stopped += 1


@pytest.fixture
def fake_export(monkeypatch):
    import mtda.services.storage
    FakeExport.instances = []
    monkeypatch.setattr(mtda.services.storage, 'NbdExport', FakeExport)
    return FakeExport.instances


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
    monkeypatch.setattr(driver, 'commit', lambda: True, raising=False)
    monkeypatch.setattr(driver, 'rollback', lambda: True, raising=False)
    return written


def operations(s):
    """(name, call) of the operations on the storage of s restricted by
    the power of the target."""
    return [
        ('to_host', lambda: s.storage_to_host(session=OWNER)),
        ('to_target', lambda: s.storage_to_target(session=OWNER)),
        ('toggle', lambda: s.storage_toggle(session=OWNER)),
        ('swap', lambda: s.storage_swap(session=OWNER)),
        ('open', lambda: s.storage_begin_write(4, session=OWNER)),
        ('mount', lambda: s.storage_mount(session=OWNER)),
        ('export', lambda: s.storage_export(session=OWNER)),
        ('copy_to', lambda: s.storage_copy_to('p1', '/x', iter([b'x']),
                                              session=OWNER)),
        ('copy_from', lambda: s.storage_copy_from('p1', '/x',
                                                  session=OWNER)),
        ('copy', lambda: s.storage_copy('p1', '/x', 'p2', '/y',
                                        session=OWNER)),
        ('layout', lambda: s.storage_layout(session=OWNER)),
        ('commit', lambda: s.storage_commit(session=OWNER)),
        ('rollback', lambda: s.storage_rollback(session=OWNER)),
    ]


# -- power rule ---------------------------------------------------------------

@pytest.mark.parametrize('status', [CONSTS.POWER.ON, CONSTS.POWER.UNSURE])
def test_operations_refused_while_target_not_off(server, fake_export,
                                                 monkeypatch, status):
    s = server
    writable(s, monkeypatch)
    s.storage_to_target()
    s.state.power_status = status
    calls = list(s.storage_service.driver.calls)
    for name, call in operations(s):
        with pytest.raises(RuntimeError, match=POWERED):
            call()
    # nothing was done
    assert s.storage_service.driver.calls == calls
    assert FakeAttachment.attached == []
    assert fake_export == []


def test_operations_refused_while_power_busy(server, fake_export,
                                             monkeypatch):
    """The target is off but a power operation is running (it may be
    powering the target on)."""
    s = server
    writable(s, monkeypatch)
    s.storage_to_target()
    assert s.state.power_status == CONSTS.POWER.OFF
    s.state.power_busy = True
    calls = list(s.storage_service.driver.calls)
    try:
        for name, call in operations(s):
            with pytest.raises(RuntimeError,
                               match='being powered on or off'):
                call()
    finally:
        s.state.power_busy = False
    assert s.storage_service.driver.calls == calls


def test_operations_allowed_while_target_off(server, fake_nbd, fake_export,
                                             monkeypatch, tmp_path):
    s = server
    writable(s, monkeypatch)
    (tmp_path / 'fs' / 'fake-defaultp1').mkdir(parents=True)
    (tmp_path / 'fs' / 'fake-defaultp1' / 'x').write_bytes(b'x')
    assert s.state.power_status == CONSTS.POWER.OFF
    for name, call in operations(s):
        result = call()
        if name == 'open':
            run_with_timeout(lambda: s.storage_end_write(result))
        elif name == 'mount':
            assert s.storage_service.unmount() is True
        elif name == 'export':
            result.close()
        elif name == 'copy_from':
            result.close()


def test_hotplug_storage_always_usable(hotplug, fake_nbd, fake_export,
                                       monkeypatch, tmp_path):
    s = hotplug
    writable(s, monkeypatch)
    (tmp_path / 'fs' / 'fake-defaultp1').mkdir(parents=True)
    (tmp_path / 'fs' / 'fake-defaultp1' / 'x').write_bytes(b'x')
    assert s.target_on() is True
    for status in (CONSTS.POWER.ON, CONSTS.POWER.UNSURE):
        s.state.power_status = status
        for name, call in operations(s):
            result = call()
            if name == 'open':
                run_with_timeout(lambda: s.storage_end_write(result))
            elif name == 'mount':
                assert s.storage_service.unmount() is True
            elif name in ('export', 'copy_from'):
                result.close()


def test_power_rule_without_storage_device(make_server):
    from mtda.services.storage import StorageService
    service = StorageService(make_server(), 'default')
    with pytest.raises(RuntimeError, match='no shared storage device'):
        service.mount()


# -- mount --------------------------------------------------------------------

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
    assert FakeAttachment.attached[0].medium.path == '/dev/fake-default'


def test_mount_twice_reuses_attachment(server, fake_nbd):
    """The mount of the agent is shared by all the sessions."""
    s = server
    assert s.storage_mount('p2', session=OWNER)[0].endswith('/p2')
    assert mountpoints(fake_nbd) == ['p2']
    assert s.storage_mount('1', session=OTHER)[0].endswith('/p1')
    assert mountpoints(fake_nbd) == ['p2', 'p1']
    assert len(FakeAttachment.attached) == 1


def test_mount_read_only(server, fake_nbd):
    s = server
    s.storage_mount('p1', readonly=True, session=OWNER)
    assert FakeAttachment.attached[0].readonly is True
    assert fake_nbd[0][2] is True
    with pytest.raises(RuntimeError, match='read-only'):
        s.storage_mount('p2', session=OWNER)
    # still mounted
    assert s.storage_service._mount is not None


def test_mount_unknown_partition(server, fake_nbd):
    s = server
    with pytest.raises(RuntimeError, match='partition 3 not found'):
        s.storage_mount('p3', session=OWNER)
    # the medium was detached
    assert s.storage_service._mount is None
    assert FakeAttachment.detached == FakeAttachment.attached


def test_mount_without_medium(server, fake_nbd, monkeypatch):
    s = server
    monkeypatch.setattr(s.storage_service.driver, 'medium', lambda: None)
    with pytest.raises(RuntimeError, match='cannot be accessed'):
        s.storage_mount(session=OWNER)
    assert s.storage_service._mount is None


def test_concurrent_mounts_attach_once(server, fake_nbd):
    s = server
    threads = [threading.Thread(target=s.storage_mount,
                                kwargs={'session': session})
               for session in (OWNER, OTHER)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert len(FakeAttachment.attached) == 1


def test_unmount(server, fake_nbd):
    s = server
    assert s.storage_unmount(session=OWNER) is False
    s.storage_mount(session=OWNER)
    # anyone may unmount it
    assert s.storage_unmount(session=OTHER) is True
    assert s.storage_service._mount is None
    assert fake_nbd == []
    assert FakeAttachment.detached == FakeAttachment.attached
    assert s.storage_unmount(session=OWNER) is False


def test_mount_events(server, fake_nbd):
    s = server
    events = storage_events(s)
    s.storage_mount('p1', session=OWNER)
    s.storage_mount('p2', session=OWNER)
    assert s.storage_unmount(session=OWNER) is True
    assert events == ['default HOST']


def test_swaps_while_mounted(server, fake_nbd):
    """Misuse is the fault of the sessions."""
    s = server
    s.storage_mount(session=OWNER)
    assert s.storage_to_target(session=OTHER) is True
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET
    assert s.storage_unmount(session=OWNER) is True
    assert fake_nbd == []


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
    assert service.unmount() is True
    assert calls and 0 < calls[0] <= 0.2
    assert any('busy, unmounted lazily' in e for e in errors)
    assert FakeAttachment.detached == FakeAttachment.attached


def test_stop_unmounts(make_server, fake_nbd):
    s = make_storage_server(make_server)
    assert s.start() is True
    s.storage_mount(session=OWNER)
    s.stop()
    assert s.storage_service._mount is None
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


# -- copies -------------------------------------------------------------------

def test_copies_attach_while_they_run(server, fake_nbd):
    s = server
    assert s.storage_copy_to('p1', '/x', iter([b'x']), session=OWNER) == \
        ('/x', 1)
    assert s.storage_layout(session=OWNER)['table'] == 'gpt'
    assert len(FakeAttachment.attached) == 2
    assert FakeAttachment.detached == FakeAttachment.attached
    assert fake_nbd == []


def test_copy_from_attached_until_closed(server, fake_nbd, tmp_path):
    s = server
    (tmp_path / 'fs' / 'fake-defaultp1').mkdir(parents=True)
    (tmp_path / 'fs' / 'fake-defaultp1' / 'f').write_bytes(b'data')
    source = s.storage_copy_from('p1', '/f', session=OWNER)
    assert len(fake_nbd) == 1
    assert b''.join(source) == b'data'
    source.close()
    assert fake_nbd == []
    assert FakeAttachment.detached == FakeAttachment.attached


def test_copies_use_the_mount(server, fake_nbd):
    s = server
    s.storage_mount('p1', session=OWNER)
    assert s.storage_copy_to('p2', '/x', iter([b'x']), session=OTHER) == \
        ('/x', 1)
    assert s.storage_layout(session=OTHER)['table'] == 'gpt'
    # the mount stays, the partition copied to was mounted in it
    assert len(FakeAttachment.attached) == 1
    assert FakeAttachment.detached == []
    assert sorted(s.storage_service._mount.mounts.points) == [1, 2]


# -- export -------------------------------------------------------------------

def test_export(hotplug, fake_export):
    s = hotplug
    tunnel = s.storage_export(readonly=True, session=OWNER)
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST
    export, = fake_export
    assert export.started and export.readonly is True
    assert export.medium.path == '/dev/fake-default'
    assert tunnel.socket is export.socket
    # the export is not tracked by the service
    assert s.storage_to_host(session=OTHER) is True
    tunnel.close()
    assert export.stopped == 1


def test_export_tunnel_close_is_idempotent():
    from mtda.services.storage import ExportTunnel
    export = FakeExport(None, None)
    pings = []
    tunnel = ExportTunnel(export, export.connect(), lambda: pings.append(1))
    tunnel.ping()
    assert pings == [1]
    tunnel.close()
    tunnel.close()
    assert export.stopped == 1
    assert export.socket.fileno() == -1


def test_export_tunnel_pings_session(hotplug, fake_export, monkeypatch):
    s = hotplug
    pinged = []
    monkeypatch.setattr(s, 'session_ping',
                        lambda session=None: pinged.append(session) or True)
    tunnel = s.storage_export(session=OWNER)
    pinged.clear()
    tunnel.ping()
    assert pinged == [OWNER]
    tunnel.close()


def test_failed_export_is_stopped(hotplug, fake_export, monkeypatch):
    s = hotplug

    def refuse(self):
        raise OSError('refused')
    monkeypatch.setattr(FakeExport, 'connect', refuse)
    with pytest.raises(OSError, match='refused'):
        s.storage_export(session=OWNER)
    assert fake_export[0].stopped == 1


# -- target -------------------------------------------------------------------

def test_power_on_unmounts_and_attaches_to_target(server, fake_nbd):
    s = server
    s.storage_mount(session=OWNER)
    events = storage_events(s)
    assert run_with_timeout(lambda: s.target_on(session=OTHER)) is True
    assert s.storage_service._mount is None
    assert fake_nbd == []
    assert FakeAttachment.detached == FakeAttachment.attached
    assert storage_location(s) == CONSTS.STORAGE.ON_TARGET
    assert events == ['default TARGET']
    with pytest.raises(RuntimeError, match=POWERED):
        s.storage_mount(session=OWNER)
    assert s.target_off() is True
    assert s.storage_mount(session=OWNER)


def test_before_target_start_closes_driver(server, fake_nbd, monkeypatch):
    s = server
    service = s.storage_service
    writable(s, monkeypatch)
    write = s.storage_begin_write(4, session=OWNER)
    s.storage_mount(session=OWNER)
    service.before_target_start()
    assert service._write is None
    assert write.wait(0) == (False, 'aborted')
    assert service._mount is None
    assert storage_location(s) == CONSTS.STORAGE.ON_TARGET


def test_power_on_refused_if_not_attached(server, fake_nbd, monkeypatch,
                                          capsys):
    s = server
    s.storage_to_host()
    monkeypatch.setattr(s.storage_service.driver, 'to_target', lambda: False)
    assert s.target_on() is False
    assert 'could not be attached to the target' in capsys.readouterr().err
    assert s.target_status() == CONSTS.POWER.OFF


def test_hotplug_storage_kept_on_power_on(hotplug, fake_nbd):
    s = hotplug
    s.storage_mount(session=OWNER)
    assert s.target_on() is True
    assert s.storage_service._mount is not None
    assert storage_location(s) == CONSTS.STORAGE.ON_HOST
    assert run_with_timeout(s.target_off) is True


def test_mount_released_on_power_on_without_follow(server, fake_nbd):
    """A storage that cannot be hotplugged is unmounted at power on, even
    if it does not follow the target (it stays on the host)."""
    s = server
    s.storage_service._follow = False
    s.storage_mount(session=OWNER)
    assert s.target_on() is True
    assert s.storage_service._mount is None
    assert storage_location(s) == CONSTS.STORAGE.ON_HOST
    assert run_with_timeout(s.target_off) is True
    assert storage_location(s) == CONSTS.STORAGE.ON_HOST


def test_target_lock_keeps_mount(server, fake_nbd):
    """The mount of the agent is not a call of a session: it is kept when
    another session locks the target."""
    s = server
    s.storage_mount(session=Session('owner', 'key-owner'))
    assert s.target_lock(session=Session('other', 'key-other')) is True
    assert s.storage_service._mount is not None


# -- other operations ---------------------------------------------------------

def test_commit_and_rollback(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_mount(session=OWNER)
    assert s.storage_commit(session=OTHER) is True
    assert s.storage_rollback(session=OTHER) is True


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


def test_layout_of_mounted_storage(server, fake_nbd):
    s = server
    s.storage_mount('p1', session=OWNER)
    assert s.storage_layout(session=OTHER)['table'] == 'gpt'
    assert len(FakeAttachment.attached) == 1


def test_servicer_storage_layout(server, fake_nbd):
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    server.storage_to_host()
    r = MtdaServicer(server).StorageLayout(mtda_pb2.StorageRequest(),
                                           FakeContext())
    assert (r.format, r.size, r.table) == ('raw', 1024, 'gpt')
    assert [(p.number, p.fstype, p.label) for p in r.partitions] == [
        (1, 'vfat', 'BOOT'), (2, 'ext4', 'root')]


def test_servicer_storage_unmount(server, fake_nbd):
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    server.storage_mount(session=OWNER)
    r = MtdaServicer(server).StorageUnmount(mtda_pb2.StorageUnmountRequest(),
                                            FakeContext())
    assert r.value is True
    assert server.storage_service._mount is None


def test_no_lock_held_during_storage_operations(server, fake_nbd,
                                                monkeypatch):
    s = server
    held = []
    for call in ('to_host', 'to_target', 'medium', 'close'):
        original = getattr(s.storage_service.driver, call)

        def checked(original=original):
            held.append(s.state._mutex.locked())
            return original()
        monkeypatch.setattr(s.storage_service.driver, call, checked)
    s.storage_mount(session=OWNER)
    s.storage_layout(session=OWNER)
    s.storage_unmount(session=OWNER)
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
    s.storage_unmount(session=OWNER)
    s.storage_to_target(session=OWNER)
    s.target_on(session=OWNER)
    s.target_off(session=OWNER)
    assert events == [
        'STORAGE default HOST',
        'STORAGE default TARGET',
        'TARGET ON',
        'STORAGE default HOST',
        'TARGET OFF']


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
        assert storage_location(s) == CONSTS.STORAGE.UNKNOWN
        assert f'cannot switch storage to {location}: {what} failed' in \
            capsys.readouterr().err
        # attached again: the location is recorded
        assert getattr(s, f'storage_{what}')() is True
    assert log == ['to_target', 'to_host']
    assert storage_location(s) == CONSTS.STORAGE.ON_HOST


def test_refused_swap_keeps_location(server, fake_nbd, monkeypatch):
    s = server
    assert s.storage_to_host() is True
    monkeypatch.setattr(s.storage_service.driver, 'to_target', lambda: False)
    assert s.storage_to_target() is False
    assert storage_location(s) == CONSTS.STORAGE.ON_HOST


def test_mount_after_raising_to_host(server, fake_nbd, monkeypatch):
    s = server
    assert s.storage_to_target() is True
    with monkeypatch.context() as m:
        m.setattr(s.storage_service.driver, 'to_host', failing([], 'to_host'))
        with pytest.raises(OSError, match='to_host failed'):
            s.storage_mount(session=OWNER)
    assert s.storage_service._mount is None
    assert storage_location(s) == CONSTS.STORAGE.UNKNOWN
    assert fake_nbd == []
    # the next mount attaches it to the host
    s.storage_mount(session=OWNER)
    assert storage_location(s) == CONSTS.STORAGE.ON_HOST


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
    assert storage_location(s) == CONSTS.STORAGE.ON_TARGET


def test_power_on_raising_to_target(server, fake_nbd, monkeypatch, capsys):
    s = server
    assert s.storage_to_host() is True
    monkeypatch.setattr(s.storage_service.driver, 'to_target',
                        failing([], 'to_target'))
    # the start fails: the target is stopped again, the storage switched
    # back to the host
    assert s.target_on() is False
    assert s.target_status() == CONSTS.POWER.OFF
    assert storage_location(s) == CONSTS.STORAGE.ON_HOST
    assert 'cannot switch storage to target: to_target failed' in \
        capsys.readouterr().err


# -- writes -------------------------------------------------------------------

def end_of_write(write, data=b''):
    """Push data to write, end the image and wait for the end of the
    write: (ok, reason)."""
    if data:
        write.push(data)
    write.end()
    return run_with_timeout(lambda: write.wait(5))


def test_write_events(server, fake_nbd, monkeypatch):
    s = server
    written = writable(s, monkeypatch)
    s.storage_to_host()
    events = storage_events(s)
    write = s.storage_begin_write(4, session=OWNER)
    assert s.storage_status()[:2] == (CONSTS.STORAGE.ON_HOST, True)
    assert end_of_write(write, b'data') == (True, None)
    assert written == [b'data']
    assert s.storage_status()[1] is False
    # closed by the end of the write: nothing left for its caller
    s.storage_end_write(write, session=OWNER)
    assert s.storage_status()[1] is False
    assert write.wait(0) == (True, None)
    assert events == [
        f'default OPENED {OWNER}',
        'default WRITING',
        'default INITIALIZED']


def test_progress_reported_while_idle(server, fake_nbd, monkeypatch):
    """Once the writer caught up with a sender that waits for the progress
    (e.g. the web upload), the bytes received are reported without
    waiting for more data."""
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    write = s.storage_begin_write(4096, session=OWNER)
    progress = []
    reported = threading.Event()

    def notify(what, info):
        fields = info.split()
        if what == CONSTS.EVENTS.STORAGE and fields[1] == 'WRITING':
            progress.append(int(fields[2]))
            if progress[-1] == 3 * 512:
                reported.set()
    s.notify = notify
    for _ in range(3):
        write.push(b'x' * 512)
    try:
        assert reported.wait(3), f'received not reported: {progress}'
    finally:
        assert end_of_write(write) == (True, None)
        s.storage_end_write(write, session=OWNER)


def test_failed_write(server, fake_nbd, monkeypatch):
    s = server

    def failing_write(data):
        raise OSError('disk full')
    writable(s, monkeypatch, failing_write)
    s.storage_to_host()
    events = storage_events(s)
    write = s.storage_begin_write(4, session=OWNER)
    assert end_of_write(write, b'data') == (False, 'disk full')
    assert s.storage_status()[1] is False
    assert events[-3:] == ['default WRITING', 'default ABORTING disk full',
                           'default CORRUPTED disk full']
    s.storage_end_write(write, session=OWNER)
    assert events.count('default CORRUPTED disk full') == 1
    assert events.count('default ABORTING disk full') == 1


def test_open_attaches_to_host(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_to_target()
    write = s.storage_begin_write(4, session=OWNER)
    assert storage_location(s) == CONSTS.STORAGE.ON_HOST
    run_with_timeout(lambda: s.storage_end_write(write))
    assert s.storage_status()[1] is False


def test_writer_ending_while_ended(server, fake_nbd, monkeypatch):
    """The writer reports the end of the write while end_write() waits
    for it: no deadlock."""
    s = server
    entered, go = threading.Event(), threading.Event()

    def blocking_write(data):
        entered.set()
        go.wait(5)
        return len(data)
    writable(s, monkeypatch, blocking_write)
    s.storage_to_host()
    write = s.storage_begin_write(4, session=OWNER)
    events = storage_events(s)
    write.push(b'data')
    assert entered.wait(5)
    ending = threading.Thread(target=lambda: s.storage_end_write(write),
                              daemon=True)
    ending.start()
    ending.join(0.2)
    assert ending.is_alive()
    go.set()
    ending.join(5)
    assert not ending.is_alive(), 'deadlock'
    assert events == ['default ABORTING aborted', 'default WRITING',
                      'default CORRUPTED aborted']


def test_aborted_write_not_initialized(server, fake_nbd, monkeypatch):
    """A write ended while the writer waits for data is reported as
    corrupted, not as a complete image."""
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    write = s.storage_begin_write(4, session=OWNER)
    events = storage_events(s)
    run_with_timeout(lambda: s.storage_end_write(write))
    assert s.storage_status()[1] is False
    assert events == ['default ABORTING aborted', 'default WRITING',
                      'default CORRUPTED aborted']


def test_aborting_published_before_close(server, fake_nbd, monkeypatch):
    """ABORTING is published before the storage is closed (flushing it may
    take long), the storage is reported as written until it was closed."""
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    order = []

    def close():
        order.append(('close', s.storage_status()[1]))
        return True
    monkeypatch.setattr(s.storage_service.driver, 'close', close)
    s.notify = lambda what, info: (
        order.append(info.split()[1]) if what == CONSTS.EVENTS.STORAGE
        and 'WRITING' not in info else None)
    write = s.storage_begin_write(4, session=OWNER)
    run_with_timeout(lambda: s.storage_end_write(write))
    assert order == ['OPENED', 'ABORTING', ('close', True), 'CORRUPTED']
    assert s.storage_status()[1] is False


def test_power_on_publishes_aborting(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    write = s.storage_begin_write(4, session=OWNER)
    events = storage_events(s)
    assert run_with_timeout(lambda: s.target_on(session=OTHER)) is True
    assert write.wait(0) == (False, 'aborted')
    assert events.count('default ABORTING aborted') == 1
    assert events.index('default ABORTING aborted') < \
        events.index('default CORRUPTED aborted')


def test_complete_write_not_aborting(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    events = storage_events(s)
    write = s.storage_begin_write(4, session=OWNER)
    assert end_of_write(write, b'data') == (True, None)
    s.storage_end_write(write, session=OWNER)
    assert not any('ABORTING' in e for e in events)


def test_write_closed_when_writer_ends(server, fake_nbd, monkeypatch):
    """The storage is closed once the write ended, before its caller
    ends it: it may be written again."""
    s = server
    writable(s, monkeypatch)
    closes = []
    monkeypatch.setattr(s.storage_service.driver, 'close',
                        lambda: closes.append(1) or True)
    s.storage_to_host()
    write = s.storage_begin_write(4, session=OWNER)
    assert end_of_write(write, b'data') == (True, None)
    assert s.storage_service._write is None
    assert closes == [1]
    again = s.storage_begin_write(4, session=OTHER)
    run_with_timeout(lambda: s.storage_end_write(again))


def test_failed_write_closed(server, fake_nbd, monkeypatch):
    s = server

    def failing_write(data):
        raise OSError('disk full')
    writable(s, monkeypatch, failing_write)
    s.storage_to_host()
    write = s.storage_begin_write(4, session=OWNER)
    assert end_of_write(write, b'data') == (False, 'disk full')
    assert s.storage_service._write is None
    again = s.storage_begin_write(4, session=OTHER)
    run_with_timeout(lambda: s.storage_end_write(again))


def test_close_failure_ends_write(server, fake_nbd, monkeypatch, capsys):
    """A storage that could not be closed may be written again."""
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    write = s.storage_begin_write(4, session=OWNER)
    monkeypatch.setattr(s.storage_service.driver, 'close', lambda: False)
    run_with_timeout(lambda: s.storage_end_write(write))
    assert write.wait(0) == (False, 'aborted')
    assert 'storage could not be closed' in capsys.readouterr().err
    assert s.storage_service._write is None
    again = s.storage_begin_write(4, session=OWNER)
    run_with_timeout(lambda: s.storage_end_write(again))


def test_end_of_write_published_once_closed(server, fake_nbd, monkeypatch):
    """INITIALIZED is published once the storage was closed (the image on
    the medium), before the caller of the write learns its outcome."""
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    order = []
    monkeypatch.setattr(s.storage_service.driver, 'close',
                        lambda: order.append('close') or True)
    write = s.storage_begin_write(4, session=OWNER)
    finish = write._finish

    def record_finish(*args):
        order.append('finish')
        finish(*args)
    monkeypatch.setattr(write, '_finish', record_finish)
    s.notify = lambda what, info: (
        order.append(info.split()[1]) if what == CONSTS.EVENTS.STORAGE
        and 'WRITING' not in info else None)
    assert end_of_write(write, b'data') == (True, None)
    assert order == ['close', 'INITIALIZED', 'finish']


def test_close_failure_fails_write(server, fake_nbd, monkeypatch, capsys):
    """A complete image the storage could not be closed with (e.g. not
    flushed to the medium) is not reported as written."""
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    events = storage_events(s)
    write = s.storage_begin_write(4, session=OWNER)
    monkeypatch.setattr(s.storage_service.driver, 'close', lambda: False)
    assert end_of_write(write, b'data') == (False,
                                            'storage could not be closed')
    assert events[-1] == 'default CORRUPTED storage could not be closed'
    assert 'INITIALIZED' not in ' '.join(events)
    assert s.storage_service._write is None
    s.storage_end_write(write, session=OWNER)


# -- write lifecycle (begin_write / end_write) --------------------------------

def test_begin_push_end_wait(server, fake_nbd, monkeypatch):
    s = server
    written = writable(s, monkeypatch)
    s.storage_to_host()
    events = storage_events(s)
    write = s.storage_begin_write(8, session=OWNER)
    assert s.storage_status()[1] is True
    write.push(b'data')
    write.push(b'')
    write.push(b'more')
    write.end()
    assert write.wait(5) == (True, None)
    assert write.written == s.storage_service.writer.written
    assert written == [b'data', b'more']
    assert s.storage_service._write is None
    assert s.storage_status()[1] is False
    assert events == [
        f'default OPENED {OWNER}',
        'default WRITING',
        'default INITIALIZED']
    with pytest.raises(OSError):
        write.push(b'late')
    # ending a write that already ended does nothing
    s.storage_end_write(write, session=OWNER)
    assert write.wait(0) == (True, None)
    assert events[-1] == 'default INITIALIZED'


def test_wait_timeout(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    write = s.storage_begin_write(4, session=OWNER)
    try:
        assert write.wait(0.05) is None
    finally:
        run_with_timeout(lambda: s.storage_end_write(write))
    assert write.wait(0) == (False, 'aborted')


def test_begin_twice_refused(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    events = storage_events(s)
    write = s.storage_begin_write(4, session=OWNER)
    for session in (OWNER, OTHER):
        with pytest.raises(RuntimeError, match='already opened'):
            s.storage_begin_write(4, session=session)
    run_with_timeout(lambda: s.storage_end_write(write))
    assert write.wait(0) == (False, 'aborted')
    assert events[-1] == 'default CORRUPTED aborted'
    assert s.storage_service._write is None
    # idempotent
    s.storage_end_write(write)
    assert events.count('default CORRUPTED aborted') == 1
    again = s.storage_begin_write(4, session=OTHER)
    run_with_timeout(lambda: s.storage_end_write(again))


def test_end_of_old_write_leaves_new_one(server, fake_nbd, monkeypatch):
    s = server
    written = writable(s, monkeypatch)
    s.storage_to_host()
    old = s.storage_begin_write(4, session=OWNER)
    old.push(b'old')
    old.end()
    assert old.wait(5) == (True, None)
    new = s.storage_begin_write(4, session=OTHER)
    try:
        s.storage_end_write(old)
        assert s.storage_service._write is new
        assert not new.done.is_set()
        new.push(b'new')
        new.end()
        assert new.wait(5) == (True, None)
    finally:
        s.storage_end_write(new)
    assert written == [b'old', b'new']


def test_begin_write_settings(server, fake_nbd, monkeypatch):
    """The compression and the bmap given are used for the write only."""
    import gzip
    s = server
    written = writable(s, monkeypatch)
    driver = s.storage_service.driver
    bmaps = []
    monkeypatch.setattr(driver, 'setBmap', bmaps.append)
    s.storage_to_host()
    bmap = {'BlockSize': 4096}
    write = s.storage_begin_write(0, CONSTS.IMAGE.GZ, bmap, session=OWNER)
    assert s.storage_service.writer.compression == CONSTS.IMAGE.GZ
    assert bmaps == [bmap]
    write.push(gzip.compress(b'payload'))
    write.end()
    assert write.wait(5) == (True, None)
    assert b''.join(written) == b'payload'
    assert bmaps == [bmap, None]
    # RAW without a bmap by default
    write = s.storage_begin_write(4, session=OWNER)
    assert s.storage_service.writer.compression == CONSTS.IMAGE.RAW
    assert bmaps == [bmap, None, None]
    run_with_timeout(lambda: s.storage_end_write(write))
    assert bmaps[-1] is None


def test_begin_write_failing_closed(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    closes = []
    monkeypatch.setattr(s.storage_service.driver, 'close',
                        lambda: closes.append(1) or True)

    def failing_start(session, size, stream=None):
        raise OSError('no stream')
    monkeypatch.setattr(s.storage_service, '_start_writer', failing_start)
    s.storage_to_host()
    with pytest.raises(OSError, match='no stream'):
        s.storage_begin_write(4, bmap={'BlockSize': 1}, session=OWNER)
    assert s.storage_service._write is None
    assert s.storage_service.driver.bmap is None
    assert closes == [1]


def test_writer_failure_reported(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    events = storage_events(s)
    write = s.storage_begin_write(0, CONSTS.IMAGE.GZ, session=OWNER)
    write.push(b'not gzip data')
    write.end()
    result = write.wait(5)
    assert result is not None
    ok, reason = result
    assert ok is False
    assert reason
    # (storage_events() keeps what comes before the first ':')
    assert events[-1] == f'default CORRUPTED {reason}'.split(':')[0]
    assert s.storage_service._write is None


def test_power_on_ends_write(server, fake_nbd, monkeypatch):
    s = server
    writable(s, monkeypatch)
    s.storage_to_host()
    write = s.storage_begin_write(4, session=OWNER)
    assert run_with_timeout(lambda: s.target_on(session=OTHER)) is True
    assert write.wait(0) == (False, 'aborted')
    assert s.storage_service._write is None
    with pytest.raises(OSError):
        write.push(b'data')
    # ending it afterwards does nothing
    s.storage_end_write(write)
    assert write.wait(0) == (False, 'aborted')


def test_agent_stop_ends_write(make_server, fake_nbd, monkeypatch):
    s = make_storage_server(make_server)
    assert run_with_timeout(s.start) is True
    try:
        writable(s, monkeypatch)
        s.storage_to_host()
        write = s.storage_begin_write(4, session=OWNER)
    finally:
        run_with_timeout(s.stop)
    assert write.wait(0) == (False, 'aborted')


def test_end_write_unblocks_producer(server, fake_nbd, monkeypatch):
    """A producer blocked on the full queue of the writer gives up once
    the write is ended, which returns once the writer ended."""
    s = server
    entered, go = threading.Event(), threading.Event()

    def blocking_write(data):
        entered.set()
        go.wait(10)
        return len(data)
    writable(s, monkeypatch, blocking_write)
    s.storage_to_host()
    write = s.storage_begin_write(0, session=OWNER)
    errors = []

    def produce():
        try:
            while True:
                write.push(b'x')
        except OSError as e:
            errors.append(e)
    producer = threading.Thread(target=produce, daemon=True)
    producer.start()
    assert entered.wait(5)
    producer.join(0.2)
    assert producer.is_alive()
    ender = threading.Thread(target=lambda: s.storage_end_write(write),
                             daemon=True)
    ender.start()
    producer.join(5)
    assert not producer.is_alive()
    assert len(errors) == 1
    # waits for the chunk being written
    assert ender.is_alive()
    go.set()
    ender.join(5)
    assert not ender.is_alive()
    assert write.wait(0) == (False, 'aborted')
    assert s.storage_service._write is None
