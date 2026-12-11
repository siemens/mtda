# ---------------------------------------------------------------------------
# Unit tests: write of an image in a single call (StorageWriteImage)
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import gzip
import json
import threading

import grpc
import pytest

import mtda.constants as CONSTS
from mtda.grpc import mtda_pb2
from mtda.grpc.servicer import MtdaServicer
from mtda.session_id import Session

from conftest import (RelayContext, Requests, lock_target,
                      make_storage_server, run_with_timeout)

OWNER = Session('owner')
OTHER = Session('other')


class Aborted(Exception):
    pass


class WriteContext(RelayContext):
    """Context of a StorageWriteImage call, recording how it was
    aborted."""

    def __init__(self, session=OWNER):
        super().__init__(session)
        self.code = None
        self.details = None
        self.trailing = None

    def set_trailing_metadata(self, metadata):
        self.trailing = metadata

    def abort(self, code, details):
        self.code = code
        self.details = details
        raise Aborted(details)


class Gone(grpc.RpcError):
    """The client of the call is gone (raised by the requests of a
    cancelled call)."""


class WriteRequests(Requests):
    """Requests of the client, an exception put is raised."""

    def __next__(self):
        msg = super().__next__()
        if isinstance(msg, Exception):
            raise msg
        return msg


def open_msg(size=0, name='', compression=CONSTS.IMAGE.RAW, bmap=None):
    return mtda_pb2.StorageWriteImageRequest(
        open=mtda_pb2.StorageWriteOpen(
            name=name, size=size, compression=compression.value,
            has_bmap=bmap is not None,
            bmap_json=json.dumps(bmap) if bmap is not None else ''))


def data_msg(data):
    return mtda_pb2.StorageWriteImageRequest(data=data)


def end_msg():
    return mtda_pb2.StorageWriteImageRequest(end=True)


class Call:
    """A StorageWriteImage call handled by a thread, the responses
    received (as ('opened',) or ('finished', written))."""

    def __init__(self, server, *messages, context=None):
        self.server = server
        self.requests = WriteRequests(*messages)
        self.context = context or WriteContext()
        self.responses = []
        self.error = None
        self.opened = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        handler = MtdaServicer(self.server).StorageWriteImage(
            self.requests, self.context)
        try:
            for resp in handler:
                kind = resp.WhichOneof('msg')
                if kind == 'opened':
                    self.responses.append(('opened',))
                    self.opened.set()
                else:
                    self.responses.append(('finished',
                                           resp.finished.written))
        except Exception as e:
            self.error = e
        finally:
            self.opened.set()

    def join(self, timeout=5):
        self.thread.join(timeout)
        assert not self.thread.is_alive(), 'call not ended'
        return self.responses

    def cancel(self):
        """The client is gone: the call is cancelled (its callbacks run),
        its requests fail."""
        self.context.cancel()
        self.requests.put(Gone())


def call(server, *messages, context=None):
    return Call(server, *messages, context=context)


@pytest.fixture
def server(make_server, fake_nbd):
    s = make_storage_server(make_server)
    assert run_with_timeout(s.start) is True
    yield s
    s.stop()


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
    s.storage_to_host()
    return written


def blocking(s, monkeypatch):
    """Let the writes to the storage of s block until go is set: (entered,
    go) events."""
    entered, go = threading.Event(), threading.Event()

    def blocking_write(data):
        entered.set()
        go.wait(10)
        return len(data)
    writable(s, monkeypatch, blocking_write)
    return entered, go


def storage_events(s):
    events = []

    def notify(what, info):
        if what == CONSTS.EVENTS.STORAGE and ' WRITING ' not in info:
            events.append(info)
    s.notify = notify
    return events


def free(s):
    return s.storage_service._write is None


# -- normal write -------------------------------------------------------------

def test_write(server, monkeypatch):
    s = server
    written = writable(s, monkeypatch)
    events = storage_events(s)
    c = call(s, open_msg(8), data_msg(b'data'), data_msg(b'more'), end_msg())
    responses = c.join()
    assert c.error is None
    assert responses == [('opened',),
                         ('finished', s.storage_service.writer.written)]
    assert written == [b'data', b'more']
    assert free(s)
    assert events == [f'default OPENED {OWNER}', 'default INITIALIZED']
    # the context callback of the ended call does nothing
    c.context.cancel()
    assert free(s)


def test_compression_and_bmap(server, monkeypatch):
    """The compression and the bmap of open are used for the write only."""
    s = server
    written = writable(s, monkeypatch)
    bmaps = []
    monkeypatch.setattr(s.storage_service.driver, 'setBmap', bmaps.append)
    bmap = {'BlockSize': 4096, 'Ranges': []}
    c = call(s, open_msg(0, compression=CONSTS.IMAGE.GZ, bmap=bmap),
             data_msg(gzip.compress(b'payload')), end_msg())
    assert c.join()[-1][0] == 'finished'
    assert b''.join(written) == b'payload'
    assert bmaps == [bmap, None]
    # RAW without bmap by default
    c = call(s, open_msg(4), data_msg(b'data'), end_msg())
    assert c.join()[-1][0] == 'finished'
    assert s.storage_service.writer.compression == CONSTS.IMAGE.RAW
    assert bmaps[-2:] == [None, None]


def test_named_storage(make_server, fake_nbd, monkeypatch):
    s = make_storage_server(make_server, names=('default', 'second'))
    assert run_with_timeout(s.start) is True
    try:
        driver = s.storage_services['second'].driver
        monkeypatch.setattr(driver, 'open', lambda: True, raising=False)
        written = []
        monkeypatch.setattr(driver, 'write',
                            lambda d: written.append(d) or len(d),
                            raising=False)
        s.storage_to_host(name='second')
        c = call(s, open_msg(4, name='second'), data_msg(b'data'), end_msg())
        assert c.join()[-1][0] == 'finished'
        assert written == [b'data']
    finally:
        s.stop()


def test_writer_failure_reported(server, monkeypatch):
    """A failed write fails the call (ABORTED) with its reason."""
    s = server
    writable(s, monkeypatch)
    events = storage_events(s)
    c = call(s, open_msg(0, compression=CONSTS.IMAGE.GZ),
             data_msg(b'not gzip data'), end_msg())
    assert c.join() == [('opened',)]
    assert isinstance(c.error, Aborted)
    assert c.context.code == grpc.StatusCode.ABORTED
    assert c.context.details
    assert events[-1] == f'default CORRUPTED {c.context.details}'
    assert free(s)


# -- refused opens --------------------------------------------------------------

def test_first_message_not_open(server, monkeypatch):
    writable(server, monkeypatch)
    c = call(server, data_msg(b'data'))
    assert c.join() == []
    assert isinstance(c.error, Aborted)
    assert c.context.code == grpc.StatusCode.INVALID_ARGUMENT
    assert 'opened first' in c.context.details
    assert free(server)


def test_no_message(server):
    requests = WriteRequests()
    requests.end()
    handler = MtdaServicer(server).StorageWriteImage(requests,
                                                     WriteContext())
    assert run_with_timeout(lambda: list(handler)) == []


def test_unknown_compression(server, monkeypatch):
    writable(server, monkeypatch)
    msg = mtda_pb2.StorageWriteImageRequest(
        open=mtda_pb2.StorageWriteOpen(compression=42))
    c = call(server, msg)
    assert c.join() == []
    assert c.context.code == grpc.StatusCode.INVALID_ARGUMENT
    assert free(server)


def test_bad_bmap(server, monkeypatch):
    writable(server, monkeypatch)
    msg = mtda_pb2.StorageWriteImageRequest(
        open=mtda_pb2.StorageWriteOpen(has_bmap=True, bmap_json='{'))
    c = call(server, msg)
    assert c.join() == []
    assert c.context.code == grpc.StatusCode.INVALID_ARGUMENT
    assert free(server)


def test_already_opened(server, monkeypatch):
    s = server
    writable(s, monkeypatch)
    write = s.storage_begin_write(4, session=OTHER)
    try:
        c = call(s, open_msg(4), data_msg(b'data'), end_msg())
        assert c.join() == []
        assert c.context.code == grpc.StatusCode.INTERNAL
        assert 'already opened' in c.context.details
        assert s.storage_service._write is write
        assert not write.done.is_set()
    finally:
        run_with_timeout(lambda: s.storage_end_write(write))


def test_target_on(server, monkeypatch):
    s = server
    writable(s, monkeypatch)
    assert run_with_timeout(lambda: s.target_on(session=OWNER)) is True
    c = call(s, open_msg(4), end_msg())
    assert c.join() == []
    assert c.context.code == grpc.StatusCode.INTERNAL
    assert 'target is on' in c.context.details
    assert free(s)


def test_lock_denied(server, monkeypatch):
    """A lock denial of the agent is reported with its metadata."""
    from mtda.access import check
    s = server
    writable(s, monkeypatch)
    lock_target(s, OTHER, reason='flashing')

    def begin_write(*args, session=None, **kwargs):
        check(s.state, session, 'StorageWriteImage')
    monkeypatch.setattr(s, 'storage_begin_write', begin_write)
    c = call(s, open_msg(4), end_msg())
    assert c.join() == []
    assert c.context.code == grpc.StatusCode.PERMISSION_DENIED
    assert c.context.trailing
    assert free(s)


# -- ended calls ---------------------------------------------------------------

def test_requests_end_without_end(server, monkeypatch):
    """An incomplete image is not taken for a complete one."""
    s = server
    writable(s, monkeypatch)
    events = storage_events(s)
    c = call(s, open_msg(8), data_msg(b'data'))
    assert c.opened.wait(5)
    c.requests.end()
    assert c.join() == [('opened',)]
    assert c.context.code == grpc.StatusCode.INVALID_ARGUMENT
    assert 'not ended' in c.context.details
    assert free(s)
    assert events[-1] == 'default CORRUPTED aborted'


def test_requests_fail(server, monkeypatch):
    s = server
    writable(s, monkeypatch)
    events = storage_events(s)
    c = call(s, open_msg(8), data_msg(b'data'), Gone())
    assert c.join() == [('opened',)]
    assert c.error is None
    assert free(s)
    assert events[-1] == 'default CORRUPTED aborted'


def test_opened_twice(server, monkeypatch):
    s = server
    writable(s, monkeypatch)
    events = storage_events(s)
    c = call(s, open_msg(8), data_msg(b'data'), open_msg(8))
    assert c.join() == [('opened',)]
    assert c.context.code == grpc.StatusCode.INVALID_ARGUMENT
    assert 'already opened' in c.context.details
    assert free(s)
    assert events[-1] == 'default CORRUPTED aborted'


def test_cancel_frees_storage(server, monkeypatch):
    """The storage is free as soon as the call is cancelled: it may be
    written again at once."""
    s = server
    writable(s, monkeypatch)
    events = storage_events(s)
    c = call(s, open_msg(8), data_msg(b'data'))
    assert c.opened.wait(5)
    run_with_timeout(c.cancel)
    assert free(s)
    assert events[-1] == 'default CORRUPTED aborted'
    assert c.join() == [('opened',)]
    assert c.error is None
    again = call(s, open_msg(4), data_msg(b'data'), end_msg())
    assert again.join()[-1][0] == 'finished'


def test_cancel_while_push_blocked(server, monkeypatch):
    """A cancelled call ends while its handler waits for the writer in
    push() (full queue): the storage is freed once the chunk being written
    was."""
    s = server
    entered, go = blocking(s, monkeypatch)
    c = call(s, open_msg(0), *[data_msg(b'x' * 1024) for _ in range(200)])
    assert entered.wait(5)
    canceller = threading.Thread(target=c.cancel, daemon=True)
    canceller.start()
    canceller.join(0.2)
    # waits for the chunk being written
    assert canceller.is_alive()
    go.set()
    canceller.join(5)
    assert not canceller.is_alive()
    assert free(s)
    assert c.join() == [('opened',)]
    assert c.error is None


def test_cancel_after_end(server, monkeypatch):
    """Cancelling the call once the image was sent still aborts the
    write: clients wait for finished."""
    s = server
    entered, go = blocking(s, monkeypatch)
    events = storage_events(s)
    c = call(s, open_msg(8), data_msg(b'data'), data_msg(b'more'), end_msg())
    assert entered.wait(5)
    canceller = threading.Thread(target=c.cancel, daemon=True)
    canceller.start()
    go.set()
    canceller.join(5)
    assert not canceller.is_alive()
    assert c.join() == [('opened',)]
    assert free(s)
    assert events[-1] == 'default CORRUPTED aborted'


@pytest.mark.parametrize('nxt', ['data', 'end'])
def test_write_ended_while_waiting_for_request(server, monkeypatch, nxt):
    """A write ending on its own while the handler waits for a request (a
    stalled sender) frees the storage at once; the call fails with the
    next request."""
    s = server
    writable(s, monkeypatch)
    events = storage_events(s)
    monkeypatch.setattr(CONSTS.WRITER, 'RECV_TIMEOUT', 0.05)
    monkeypatch.setattr(CONSTS.WRITER, 'RECV_RETRIES', 1)
    monkeypatch.setattr(CONSTS.WRITER, 'NOTIFY_SECONDS', 0.05)
    c = call(s, open_msg(8), data_msg(b'data'))
    assert c.opened.wait(5)
    wait_free(s)
    assert events[-1] == 'default CORRUPTED too many retries'
    # the call is still open
    assert c.thread.is_alive()
    assert c.responses == [('opened',)]
    c.requests.put(data_msg(b'more') if nxt == 'data' else end_msg())
    assert c.join() == [('opened',)]
    assert isinstance(c.error, Aborted)
    assert c.context.code == grpc.StatusCode.ABORTED
    assert c.context.details == 'too many retries'
    assert free(s)


def test_late_callback_leaves_new_write(server, monkeypatch):
    s = server
    written = writable(s, monkeypatch)
    old = call(s, open_msg(4), data_msg(b'old'), end_msg())
    assert old.join()[-1][0] == 'finished'
    new = call(s, open_msg(4), data_msg(b'new'))
    assert new.opened.wait(5)
    write = s.storage_service._write
    assert write is not None
    # the callback of the old call runs late
    old.context.cancel()
    assert s.storage_service._write is write
    assert not write.done.is_set()
    new.requests.put(end_msg())
    assert new.join()[-1][0] == 'finished'
    assert written == [b'old', b'new']


def test_call_already_ended(server, monkeypatch):
    """The write is ended at once if the call ended before its callback
    could be added."""
    s = server
    writable(s, monkeypatch)

    class EndedContext(WriteContext):
        def add_callback(self, callback):
            return False
    c = call(s, open_msg(4), end_msg(), context=EndedContext())
    assert c.join() == []
    assert free(s)


# -- client (Client.storage_write()) over a gRPC server ------------------------

@pytest.fixture
def grpc_stub(server):
    """Stub of a gRPC server (with its gate) serving the agent."""
    import concurrent.futures

    from mtda.grpc import mtda_pb2_grpc
    from mtda.grpc.gate import GateInterceptor
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
    grpc_server = grpc.server(executor, interceptors=[GateInterceptor(server)])
    mtda_pb2_grpc.add_MtdaServiceServicer_to_server(MtdaServicer(server),
                                                    grpc_server)
    port = grpc_server.add_insecure_port('127.0.0.1:0')
    grpc_server.start()
    channel = grpc.insecure_channel(f'127.0.0.1:{port}')
    try:
        yield mtda_pb2_grpc.MtdaServiceStub(channel)
    finally:
        channel.close()
        grpc_server.stop(grace=0)
        executor.shutdown(wait=False)


def upload(stub, session='owner#key-owner', **kwargs):
    from mtda.client import _ImageUpload
    return _ImageUpload(stub, session, **kwargs)


def wait_free(s, timeout=5):
    import time
    deadline = time.monotonic() + timeout
    while not free(s):
        assert time.monotonic() < deadline, 'storage not freed'
        time.sleep(0.01)


def test_client_write(server, grpc_stub, monkeypatch):
    s = server
    written = writable(s, monkeypatch)
    bmap = {'ImageSize': 8, 'BlockMap': []}
    bmaps = []
    driver = s.storage_service.driver
    monkeypatch.setattr(driver, 'setBmap', bmaps.append, raising=False)
    with upload(grpc_stub, size=8, compression=CONSTS.IMAGE.GZ,
                bmap=bmap) as u:
        u.send(gzip.compress(b'data' * 2))
        assert u.finish() == s.storage_service.writer.written
        assert u.finished
    assert b''.join(written) == b'data' * 2
    assert bmaps[0] == bmap
    wait_free(s)


def test_client_write_failed(server, grpc_stub, monkeypatch):
    s = server
    writable(s, monkeypatch)
    events = storage_events(s)
    with upload(grpc_stub, compression=CONSTS.IMAGE.GZ) as u:
        u.send(b'not gzip')
        with pytest.raises(grpc.RpcError) as e:
            u.finish()
        assert e.value.code() == grpc.StatusCode.ABORTED
        assert e.value.details()
        # the same outcome again
        with pytest.raises(grpc.RpcError) as again:
            u.finish()
        assert again.value is e.value
    assert not u.finished
    wait_free(s)
    assert events[-1] == f'default CORRUPTED {e.value.details()}'


def test_client_send_blocked_fails(server, grpc_stub, monkeypatch):
    """A send() blocked on a full queue raises once the agent failed the
    call."""
    s = server
    go = threading.Event()

    def failing_write(data):
        go.wait(10)
        raise OSError('no space left')
    writable(s, monkeypatch, failing_write)
    u = upload(grpc_stub)
    errors = []

    def sender():
        try:
            for _ in range(1000):
                u.send(b'x' * CONSTS.WRITER.READ_SIZE)
        except Exception as e:
            errors.append(e)
    thread = threading.Thread(target=sender, daemon=True)
    thread.start()
    try:
        import time
        deadline = time.monotonic() + 10
        while not u._queue.full():
            assert time.monotonic() < deadline, 'send() not blocked'
            time.sleep(0.01)
        assert thread.is_alive()
    finally:
        go.set()
    thread.join(10)
    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], grpc.RpcError)
    assert errors[0].code() == grpc.StatusCode.ABORTED
    assert errors[0].details() == 'no space left'
    with pytest.raises(grpc.RpcError):
        u.finish()
    wait_free(s)


def test_client_already_opened(server, grpc_stub, monkeypatch):
    s = server
    writable(s, monkeypatch)
    first = upload(grpc_stub)
    try:
        with pytest.raises(grpc.RpcError) as e:
            upload(grpc_stub)
        assert e.value.code() == grpc.StatusCode.INTERNAL
        assert 'already opened' in e.value.details()
    finally:
        first.cancel()
    wait_free(s)
    # free again at once
    with upload(grpc_stub) as u:
        u.finish()


def test_client_locked_out(server, grpc_stub, monkeypatch):
    from mtda.utils import lock_from_metadata
    s = server
    writable(s, monkeypatch)
    lock_target(s, OTHER, reason='flashing')
    with pytest.raises(grpc.RpcError) as e:
        upload(grpc_stub)
    assert e.value.code() == grpc.StatusCode.PERMISSION_DENIED
    lock = lock_from_metadata(e.value.trailing_metadata())
    assert lock['reason'] == 'flashing'
    assert free(s)


@pytest.mark.parametrize('how', ['cancel', 'exit'])
def test_client_abort_frees_storage(server, grpc_stub, monkeypatch, how):
    s = server
    entered, go = blocking(s, monkeypatch)
    events = storage_events(s)
    try:
        u = upload(grpc_stub)
        u.send(b'data')
        u.send(b'more')
        assert entered.wait(5)
        if how == 'cancel':
            u.cancel()
        else:
            with pytest.raises(RuntimeError):
                with u:
                    raise RuntimeError('Ctrl-C')
        go.set()
        wait_free(s)
        assert events[-1] == 'default CORRUPTED aborted'
        with pytest.raises(grpc.RpcError) as e:
            u.send(b'x')
        assert e.value.code() == grpc.StatusCode.CANCELLED
    finally:
        go.set()
    writable(s, monkeypatch)
    with upload(grpc_stub) as u:
        u.finish()


def test_client_write_ended_by_lock(server, grpc_stub, monkeypatch):
    """The target locked by another key during the write: the call is
    ended by the agent, the storage freed."""
    s = server
    writable(s, monkeypatch)
    u = upload(grpc_stub)
    u.send(b'data')
    assert grpc_stub.TargetLock(
        mtda_pb2.TargetLockRequest(force=True),
        metadata=[('mtda-session', 'other#key-other')], timeout=5).value
    wait_free(s)
    with pytest.raises(grpc.RpcError):
        for _ in range(1000):
            u.send(b'x')
    with pytest.raises(grpc.RpcError) as e:
        u.finish()
    # cancelled by the gate (see CallRegistry)
    assert e.value.code() == grpc.StatusCode.CANCELLED
