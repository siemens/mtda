# ---------------------------------------------------------------------------
# Unit tests for the QMP client
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import json
import os
import socket
import threading
import time

import pytest
from conftest import storage_drivers

import mtda.constants as CONSTS
from mtda.exceptions import PowerError
import mtda.support.qmp
from mtda.support.qmp import (QmpClient, usb_storage_attach,
                              usb_storage_attached, usb_storage_detach)


class FakeQmpServer:
    """QMP server answering commands from a table: command -> list of
    messages sent back (events and/or the response)."""

    def __init__(self, path):
        self.path = path
        self.received = []
        self.connections = []
        self.replies = {
            'qmp_capabilities': [{'return': {}}],
            'query-status': [{'return': {'running': True, 'status': 'running'}}],
            'query-version': [{'return': {'qemu': {'major': 8}}}],
        }
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(path)
        self._sock.listen()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self.connections.append(conn)
            threading.Thread(target=self._serve, args=(conn,),
                             daemon=True).start()

    def _serve(self, conn):
        f = conn.makefile('rw')
        try:
            f.write(json.dumps({'QMP': {'version': {}, 'capabilities': []}}))
            f.write('\n')
            f.flush()
            for line in f:
                msg = json.loads(line)
                self.received.append(msg)
                replies = self.replies.get(msg['execute'], [{'return': {}}])
                for reply in replies:
                    f.write(json.dumps(reply) + '\n')
                f.flush()
        except (OSError, ValueError):
            pass

    def drop(self):
        """Close all connections, as a restarted qemu would."""
        for conn in self.connections:
            conn.shutdown(socket.SHUT_RDWR)
            conn.close()
        self.connections = []

    def close(self):
        self.drop()
        self._sock.close()

    def commands(self):
        return [m['execute'] for m in self.received
                if m['execute'] != 'qmp_capabilities']


@pytest.fixture
def qmp_server(tmp_path):
    server = FakeQmpServer(str(tmp_path / 'qmp.sock'))
    yield server
    server.close()


def test_connect_and_execute(qmp_server):
    client = QmpClient(qmp_server.path)
    assert client.generation == 0
    assert client.execute('query-status') == {'running': True,
                                              'status': 'running'}
    assert client.generation == 1
    assert qmp_server.received[0] == {'execute': 'qmp_capabilities'}
    client.execute('device_add', {'id': 'x'})
    assert qmp_server.received[-1] == {'execute': 'device_add',
                                       'arguments': {'id': 'x'}}
    client.close()


def test_error_response(qmp_server):
    qmp_server.replies['fail'] = [{'error': {'class': 'GenericError',
                                             'desc': 'nope'}}]
    messages = []
    client = QmpClient(qmp_server.path,
                       debug=lambda level, msg: messages.append(msg))
    assert client.execute('fail') is None
    assert any('nope' in m for m in messages)
    # the connection is still usable
    assert client.execute('query-version') is not None
    assert client.generation == 1
    client.close()


def test_events_are_skipped(qmp_server):
    qmp_server.replies['query-status'] = [
        {'event': 'STOP', 'data': {}},
        {'event': 'RESUME', 'data': {}},
        {'return': {'running': False}},
    ]
    client = QmpClient(qmp_server.path)
    assert client.execute('query-status') == {'running': False}
    client.close()


def test_reconnect_after_restart(qmp_server):
    client = QmpClient(qmp_server.path)
    assert client.ping() is True
    assert client.generation == 1
    qmp_server.drop()
    time.sleep(0.05)
    assert client.ping() is True
    assert client.generation == 2
    client.close()


def test_unreachable(tmp_path):
    client = QmpClient(str(tmp_path / 'missing.sock'), timeout=0.2)
    assert client.execute('query-status') is None
    assert client.ping() is False
    assert client.generation == 0


def test_wait_event_after_response(qmp_server):
    qmp_server.replies['device_del'] = [
        {'return': {}},
        {'event': 'DEVICE_DELETED', 'data': {'device': 'other'}},
        {'event': 'DEVICE_DELETED', 'data': {'device': 'usb0',
                                             'path': '/x'}},
    ]
    client = QmpClient(qmp_server.path)
    assert client.execute('device_del', {'id': 'usb0'}) == {}
    event = client.wait_event('DEVICE_DELETED', {'device': 'usb0'}, 2)
    assert event['data']['path'] == '/x'
    client.close()


def test_wait_event_with_response(qmp_server):
    # events sent before the response are kept for wait_event()
    qmp_server.replies['device_del'] = [
        {'event': 'DEVICE_DELETED', 'data': {'device': 'usb0'}},
        {'return': {}},
    ]
    client = QmpClient(qmp_server.path)
    assert client.execute('device_del', {'id': 'usb0'}) == {}
    assert client.wait_event('DEVICE_DELETED', {'device': 'usb0'}, 2)
    client.close()


def test_wait_event_timeout(qmp_server):
    client = QmpClient(qmp_server.path)
    assert client.execute('device_del', {'id': 'usb0'}) == {}
    assert client.wait_event('DEVICE_DELETED', {'device': 'usb0'},
                             0.1) is None
    # the connection is still usable after the timeout
    assert client.ping() is True
    assert client.generation == 1
    client.close()


def test_from_config():
    assert QmpClient.from_config({'qmp': '/run/x.sock'}).path == '/run/x.sock'
    with pytest.raises(ValueError, match='requires a qemu machine'):
        QmpClient.from_config({})


class RecordingQmp:
    def __init__(self, fail=()):
        self.calls = []
        self.fail = fail
        self.events = []

    def debug(self, level, msg):
        pass

    def execute(self, command, arguments=None):
        self.calls.append((command, arguments))
        return None if command in self.fail else {}

    def wait_event(self, name, match=None, timeout=10):
        self.events.append((name, match))
        return {'event': name, 'data': match}


@pytest.fixture
def qemu_img(monkeypatch):
    monkeypatch.setattr(mtda.support.qmp.commands, 'check_output',
                        lambda cmd, encoding=None: '{"format": "qcow2"}')


def test_usb_storage_attach(qemu_img):
    qmp = RecordingQmp()
    assert usb_storage_attach(qmp, 'usb0', '/img', 101) is True
    assert qmp.calls == [
        ('blockdev-add', {'driver': 'qcow2', 'node-name': 'usb0',
                          'file': {'driver': 'file', 'filename': '/img'}}),
        ('device_add', {'driver': 'usb-storage', 'id': 'usb0',
                        'drive': 'usb0', 'removable': True,
                        'bootindex': 101}),
    ]


def test_usb_storage_attach_block_device(qemu_img, monkeypatch):
    import stat
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        if path == '/dev/sda':
            return os.stat_result((stat.S_IFBLK,) + (0,) * 9)
        return real_stat(path, *args, **kwargs)
    monkeypatch.setattr(os, 'stat', fake_stat)
    qmp = RecordingQmp()
    assert usb_storage_attach(qmp, 'usb0', '/dev/sda', 101) is True
    assert qmp.calls[0] == (
        'blockdev-add', {'driver': 'qcow2', 'node-name': 'usb0',
                         'file': {'driver': 'host_device',
                                  'filename': '/dev/sda'}})


def test_usb_storage_attach_rollback(qemu_img):
    qmp = RecordingQmp(fail=('device_add',))
    assert usb_storage_attach(qmp, 'usb0', '/img', 101) is False
    assert [c[0] for c in qmp.calls] == ['blockdev-add', 'device_add',
                                         'blockdev-del']


def test_usb_storage_detach():
    qmp = RecordingQmp()
    assert usb_storage_detach(qmp, 'usb0') is True
    assert [c[0] for c in qmp.calls] == ['device_del', 'blockdev-del']
    assert qmp.events == [('DEVICE_DELETED', {'device': 'usb0'})]

    qmp = RecordingQmp(fail=('device_del',))
    assert usb_storage_detach(qmp, 'usb0') is False
    assert [c[0] for c in qmp.calls] == ['device_del']


def test_usb_storage_detach_against_server(qmp_server):
    qmp_server.replies['device_del'] = [
        {'return': {}},
        {'event': 'DEVICE_DELETED', 'data': {'device': 'usb0'}},
    ]
    client = QmpClient(qmp_server.path)
    start = time.monotonic()
    assert usb_storage_detach(client, 'usb0') is True
    # the event was received, no need to wait for the timeout
    assert time.monotonic() - start < 5
    assert qmp_server.commands() == ['device_del', 'blockdev-del']
    client.close()


def test_usb_storage_attached(qmp_server):
    qmp_server.replies['query-named-block-nodes'] = [{'return': [
        {'node-name': 'usb0', 'drv': 'raw'},
        {'node-name': '#block002', 'drv': 'file'},
    ]}]
    client = QmpClient(qmp_server.path)
    assert usb_storage_attached(client, 'usb0') is True
    assert usb_storage_attached(client, 'usb1') is False
    assert qmp_server.received[-1] == {'execute': 'query-named-block-nodes',
                                       'arguments': {'flat': True}}
    client.close()

    # unknown if qemu cannot be reached
    client = QmpClient(qmp_server.path + '.missing', timeout=0.2)
    assert usb_storage_attached(client, 'usb0') is None


# -- qemu drivers ------------------------------------------------------------

class FakeQmp:
    """QmpClient of a qemu that may be restarted: nodes are the block
    nodes of the attached devices."""

    def __init__(self):
        self.nodes = set()
        self.alive = True

    def restart(self):
        self.nodes.clear()

    def close(self):
        pass


@pytest.fixture
def qemu_server(make_server, tmp_path, monkeypatch):
    from mtda.machine.qemu import QemuBackend
    monkeypatch.setattr(QemuBackend, 'state_dir', str(tmp_path / 'state'))
    for name in ('shared.img', 'data.img'):
        (tmp_path / name).write_bytes(b'')
    s = make_server('[machine]\ntype = qemu\n'
                    f'runtime-dir = {tmp_path}/run\n'
                    '[storage]\ndriver = qemu\n'
                    f'device = {tmp_path}/shared.img\n'
                    '[storage.data]\ndriver = qemu\n'
                    f'device = {tmp_path}/data.img\n')
    attached = []

    def attach(qmp, id, file, bootindex):
        if id in qmp.nodes:
            # as blockdev-add fails for an existing node
            return False
        qmp.nodes.add(id)
        attached.append((id, os.path.basename(file), bootindex))
        return True

    def detach(qmp, id):
        qmp.nodes.discard(id)
        attached.append(('-' + id,))
        return True

    def is_attached(qmp, id):
        return (id in qmp.nodes) if qmp.alive else None

    monkeypatch.setattr('mtda.storage.qemu.usb_storage_attach', attach)
    monkeypatch.setattr('mtda.storage.qemu.usb_storage_detach', detach)
    monkeypatch.setattr('mtda.storage.qemu.usb_storage_attached',
                        is_attached)
    for storage in storage_drivers(s).values():
        storage.qmp = FakeQmp()
    return s, attached


def test_storage_attached_again_after_restart(qemu_server):
    s, attached = qemu_server
    storage = s.storage_service.driver
    storage.activate()
    assert attached == [('usb-storage', 'shared.img', 100)]
    storage.before_target_start()
    assert len(attached) == 1

    # qemu was restarted (e.g. firmware switch): the device is gone
    storage.qmp.restart()
    storage.before_target_start()
    assert attached[-1] == ('usb-storage', 'shared.img', 100)
    assert len(attached) == 2

    # a device that is gone is not detached
    storage.qmp.restart()
    assert storage.to_host() is True
    assert len(attached) == 2
    storage.before_target_start()
    assert len(attached) == 2


def test_storage_kept_when_qemu_was_not_restarted(qemu_server):
    s, attached = qemu_server
    storage = s.storage_service.driver
    storage.activate()
    # the QMP connection dropped (and reconnected) but qemu kept running:
    # the device is still there and must not be added again
    storage.before_target_start()
    assert attached == [('usb-storage', 'shared.img', 100)]
    assert storage.to_host() is True
    assert attached[-1] == ('-usb-storage',)


def test_storage_attach_failure_cancels_power_on(qemu_server, monkeypatch):
    s, attached = qemu_server
    storage = s.storage_service.driver
    storage.activate()
    storage.qmp.restart()
    monkeypatch.setattr('mtda.storage.qemu.usb_storage_attach',
                        lambda *args: False)
    with pytest.raises(PowerError, match='cannot power on'):
        storage.before_target_start()


def test_second_storage_uses_its_own_device(qemu_server):
    s, attached = qemu_server
    data = s.storage_services['data'].driver
    # its service is a listener and forwards the hooks to it
    assert s.storage_services['data'] in s.machine.power.listeners
    assert s.storage_services['data'].drivers == (data,)
    assert data.qmp is not s.storage_service.driver.qmp
    data.activate()
    assert attached == [('usb-storage-data', 'data.img', 101)]
    s.storage_service.driver.activate()
    assert attached[-1] == ('usb-storage', 'shared.img', 100)

    # qemu was restarted: each storage is attached again on its own
    data.qmp.restart()
    data.before_target_start()
    assert attached[-1] == ('usb-storage-data', 'data.img', 101)
    s.storage_service.driver.before_target_start()
    assert len(attached) == 3

    assert data.to_host() is True
    assert attached[-1] == ('-usb-storage-data',)
    assert s.storage_service.driver.status() == CONSTS.STORAGE.ON_TARGET


def test_storage_kept_when_qemu_cannot_be_queried(qemu_server):
    s, attached = qemu_server
    storage = s.storage_service.driver
    storage.activate()
    storage.qmp.alive = False
    # not handed over to the host: the target may still use it
    assert storage.to_host() is False
    assert storage.status() == CONSTS.STORAGE.ON_TARGET
    with pytest.raises(PowerError, match='cannot power on'):
        storage.before_target_start()
    assert len(attached) == 1

    storage.qmp.alive = True
    assert storage.to_host() is True
    assert attached[-1] == ('-usb-storage',)


# -- power of qemu machines ---------------------------------------------------

class PausedQemu(RecordingQmp):
    """qemu started paused (-S): "cont" resumes it, "stop" pauses it."""

    def __init__(self, fail=()):
        super().__init__(fail)
        self.running = False

    def execute(self, command, arguments=None):
        result = super().execute(command, arguments)
        if result is None:
            return None
        if command == 'cont':
            self.running = True
        elif command == 'stop':
            self.running = False
        elif command == 'query-status':
            return {'running': self.running}
        return result


@pytest.fixture
def qemu_power(make_server, tmp_path):
    s = make_server('[machine]\ntype = qemu\n'
                    f'runtime-dir = {tmp_path}/run\n')
    backend = s.machine.backend
    assert backend.supports_power is True
    assert backend.qmp.path == f'{tmp_path}/run/qmp-machine.sock'
    backend._qmp = PausedQemu()
    return s, backend


def test_qemu_backend_power(qemu_power):
    s, backend = qemu_power
    qmp = backend._qmp
    assert backend.power_status() == CONSTS.POWER.OFF
    assert backend.power_on() is True
    assert [c for c, _ in qmp.calls if c != 'query-status'] == \
        ['system_reset', 'cont']
    assert backend.power_status() == CONSTS.POWER.ON
    # already on
    qmp.calls.clear()
    assert backend.power_on() is True
    assert [c for c, _ in qmp.calls] == ['query-status']
    qmp.calls.clear()
    assert backend.power_off() is True
    assert [c for c, _ in qmp.calls if c != 'query-status'] == \
        ['stop', 'system_reset']
    assert backend.power_status() == CONSTS.POWER.OFF


def test_qemu_backend_power_unreachable(qemu_power):
    _, backend = qemu_power
    backend._qmp = PausedQemu(fail=('query-status', 'cont'))
    assert backend.power_status() == CONSTS.POWER.UNSURE
    assert backend.power_on() is False


def test_qemu_machine_powers_target(qemu_power):
    s, backend = qemu_power
    assert s.target_on() is True
    assert backend._qmp.running is True
    assert s.target_status() == CONSTS.POWER.ON
    assert s.target_off() is True
    assert backend._qmp.running is False
    assert s.target_status() == CONSTS.POWER.OFF
