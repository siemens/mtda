# ---------------------------------------------------------------------------
# MTDA Client
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2021-2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------


import codecs
import copy
import dataclasses
import getpass  # noqa: F401 (patched by tests)
import ipaddress
import json
import logging
import os
import queue
import re
import socket
import tempfile
import threading
import time
import zstandard as zstd

from mtda import __version__
from mtda.config import default_config_files, load_config_files
from mtda.grpc import mtda_pb2, mtda_pb2_grpc
from mtda.utils import Compression, BmapUtils, SafeXml
import mtda.constants as CONSTS
import mtda.tls
from mtda.session_id import Credentials, local_user, split_raw

log = logging.getLogger(__name__)


def _storage_file(name, part, path):
    return mtda_pb2.StorageFile(name=name or '', part=part or '', path=path)


def _umask():
    mask = os.umask(0)
    os.umask(mask)
    return mask


class StoragePath:
    """A file of a storage: path on the part partition ("p<N>", an
    unpartitioned storage if None) of the name storage (the default
    storage if None)."""

    PATTERN = re.compile(r'([A-Za-z0-9_-]*):(?:([pP]\d+):)?(.*)', re.DOTALL)

    def __init__(self, name, part, path):
        self.name = name
        self.part = part
        self.path = path

    @classmethod
    def parse(cls, spec):
        """StoragePath of "[<storage>]:[p<N>:]<path>" (e.g. ":p1:/boot/x",
        "data:/x"), None for a local path (local paths with colons may be
        given as "./a:b")."""
        if os.name == 'nt' and re.match(r'[A-Za-z]:[\\/]', spec):
            return None
        match = cls.PATTERN.fullmatch(spec)
        if match is None:
            return None
        name, part, path = match.groups()
        if not path:
            raise ValueError(f"'{spec}': no path given")
        return cls(name or None, part.lower() if part else None, path)

    def __str__(self):
        part = f'{self.part}:' if self.part else ''
        return f'{self.name or ""}:{part}{self.path}'

    def __eq__(self, other):
        return isinstance(other, StoragePath) and vars(self) == vars(other)

    def __repr__(self):
        return f'StoragePath({self.name!r}, {self.part!r}, {self.path!r})'


class _GrpcImpl:
    """Thin wrapper around the generated gRPC stub that presents the same
    call interface as mtda.server.Server (plain Python return values)."""

    def __init__(self, stub, session, timeout):
        self._stub = stub
        self._session = session
        self._timeout = timeout

    def _meta(self, session=None):
        session = session or self._session
        return (('mtda-session', session),) if session else ()

    def _call(self, method, request, session=None, **kwargs):
        """Invoke a unary RPC with the session metadata of this call (or
        of the client when the caller did not provide one)."""
        return method(request, metadata=self._meta(session),
                      timeout=self._timeout)

    # --- Agent ---

    def agent_version(self, **kwargs):
        return self._call(self._stub.AgentVersion,
                          mtda_pb2.Empty(), **kwargs).version or None

    def agent_status(self, **kwargs):
        """Status of the drivers of the agent (see
        mtda.server.Server.agent_status())."""
        r = self._call(self._stub.AgentStatus, mtda_pb2.Empty(), **kwargs)
        return [{'kind': c.kind, 'name': c.name or None,
                 'driver': c.driver or None, 'state': c.state or None}
                for c in r.components]

    def agent_system(self, **kwargs):
        """System information of the agent host (see
        mtda.server.Server.agent_system())."""
        r = self._call(self._stub.AgentSystem, mtda_pb2.Empty(), **kwargs)
        return {'hostname': r.hostname or None,
                'machine_id': r.machine_id or None,
                'os_release': dict(r.os_release),
                'kernel': r.kernel or None,
                'arch': r.arch or None,
                'version': r.version or None,
                'uptime': r.uptime if r.has_uptime else None,
                'agent_uptime': r.agent_uptime,
                'interfaces': [{'name': i.name, 'mac': i.mac or None,
                                'addresses': list(i.addresses)}
                               for i in r.interfaces]}

    # --- Config ---

    def config_get(self, **kwargs):
        """Configuration of the agent (see
        mtda.config.LoadedConfig.describe()), None if it was not loaded from
        files."""
        r = self._call(self._stub.ConfigGet, mtda_pb2.Empty(), **kwargs)
        if not r.loaded:
            return None
        return {'source': r.source,
                'files': [(f.path, f.read) for f in r.files],
                'content': r.content}

    def config_set_power_timeout(self, timeout, **kwargs):
        return self._call(self._stub.ConfigSetPowerTimeout,
                          mtda_pb2.SetPowerTimeoutRequest(
                              timeout=timeout), **kwargs).value

    def config_set_session_timeout(self, timeout, **kwargs):
        return self._call(self._stub.ConfigSetSessionTimeout,
                          mtda_pb2.SetSessionTimeoutRequest(
                              timeout=timeout), **kwargs).value

    # --- Console ---
    # name selects the console, None (or '') the default one of the agent

    def _console_call(self, method, name=None, **kwargs):
        r = self._call(method, mtda_pb2.ConsoleRequest(name=name or ''),
                       **kwargs)
        return r.value if r.has_value else None

    def console_clear(self, name=None, **kwargs):
        return self._console_call(self._stub.ConsoleClear, name, **kwargs)

    def console_dump(self, name=None, **kwargs):
        return self._console_call(self._stub.ConsoleDump, name, **kwargs)

    def console_flush(self, name=None, **kwargs):
        return self._console_call(self._stub.ConsoleFlush, name, **kwargs)

    def console_head(self, name=None, **kwargs):
        return self._console_call(self._stub.ConsoleHead, name, **kwargs)

    def console_lines(self, name=None, **kwargs):
        return self._call(self._stub.ConsoleLines,
                          mtda_pb2.ConsoleRequest(name=name or ''),
                          **kwargs).lines

    def console_list(self, **kwargs):
        """(name, driver, default) of the consoles of the agent."""
        r = self._call(self._stub.ConsoleList, mtda_pb2.Empty(), **kwargs)
        return [(c.name, c.driver, c.default) for c in r.consoles]

    def console_print(self, data, name=None, **kwargs):
        r = self._call(self._stub.ConsolePrint,
                       mtda_pb2.ConsolePrintRequest(data=data,
                                                    name=name or ''),
                       **kwargs)
        return r.value if r.has_value else None

    def console_prompt(self, newPrompt=None, name=None, **kwargs):
        req = mtda_pb2.ConsolePromptRequest(
            new_prompt=newPrompt or '',
            get_only=(newPrompt is None),
            name=name or '')
        r = self._call(self._stub.ConsolePrompt, req, **kwargs)
        return r.value if r.has_value else None

    def console_run(self, cmd, name=None, **kwargs):
        r = self._call(self._stub.ConsoleRun,
                       mtda_pb2.ConsoleRunRequest(cmd=cmd, name=name or ''),
                       **kwargs)
        return r.value if r.has_value else None

    def console_send(self, data, raw=False, name=None, **kwargs):
        if isinstance(data, (bytearray, memoryview)):
            data = bytes(data)
        elif not isinstance(data, bytes):
            if raw is False:
                data = codecs.escape_decode(bytes(data, "utf-8"))[0]
            else:
                data = data.encode("utf-8")
        r = self._call(self._stub.ConsoleSend,
                       mtda_pb2.ConsoleSendRequest(data=data, raw=raw,
                                                   name=name or ''),
                       **kwargs)
        return r.value if r.has_value else None

    def console_tail(self, name=None, **kwargs):
        return self._console_call(self._stub.ConsoleTail, name, **kwargs)

    def console_wait(self, what, timeout=None, name=None, **kwargs):
        req = mtda_pb2.ConsoleWaitRequest(
            what=what, timeout=float(timeout or 0), name=name or '')
        meta = self._meta(kwargs.get('session'))
        lines = [r.line for r in self._stub.ConsoleWait(
            req, metadata=meta, timeout=self._timeout)]
        # the agent returns whether the string was received in time
        result = '\n'.join(lines) if lines else None
        return {'True': True, 'False': False}.get(result, result)

    # --- Env ---

    def env_get(self, name, default=None, **kwargs):
        r = self._call(self._stub.EnvGet,
                       mtda_pb2.EnvGetRequest(name=name,
                                              default=default or ''), **kwargs)
        return r.value if r.has_value else None

    def env_set(self, name, value, **kwargs):
        r = self._call(self._stub.EnvSet,
                       mtda_pb2.EnvSetRequest(name=name, value=value),
                       **kwargs)
        return r.value if r.has_value else None

    # --- Keyboard ---

    def keyboard_press(self, key, repeat=1, ctrl=False, shift=False,
                       alt=False, meta=False, **kwargs):
        r = self._call(self._stub.KeyboardPress,
                       mtda_pb2.KeyboardPressRequest(
                           key=key, repeat=repeat,
                           ctrl=ctrl, shift=shift, alt=alt, meta=meta),
                       **kwargs)
        return r.value if r.has_value else None

    def keyboard_write(self, what, **kwargs):
        r = self._call(self._stub.KeyboardWrite,
                       mtda_pb2.KeyboardWriteRequest(what=what), **kwargs)
        return r.value if r.has_value else None

    # --- Mouse ---

    def mouse_move(self, x, y, buttons, **kwargs):
        r = self._call(self._stub.MouseMove,
                       mtda_pb2.MouseMoveRequest(x=x, y=y, buttons=buttons),
                       **kwargs)
        return r.value if r.has_value else None

    # --- Storage ---
    # name selects the storage, None (or '') the default one of the agent

    def _storage_call(self, method, name=None, **kwargs):
        return self._call(method, mtda_pb2.StorageRequest(name=name or ''),
                          **kwargs)

    def storage_bmap_dict(self, bmapDict, name=None, **kwargs):
        if bmapDict is None:
            req = mtda_pb2.StorageBmapDictRequest(has_dict=False, json='',
                                                  name=name or '')
        else:
            req = mtda_pb2.StorageBmapDictRequest(
                has_dict=True, json=json.dumps(bmapDict), name=name or '')
        return self._call(self._stub.StorageBmapDict, req, **kwargs).value

    def storage_close(self, name=None, **kwargs):
        return self._storage_call(self._stub.StorageClose, name,
                                  **kwargs).value

    def storage_commit(self, name=None, **kwargs):
        return self._storage_call(self._stub.StorageCommit, name,
                                  **kwargs).value

    def storage_compression(self, compression, name=None, **kwargs):
        r = self._call(self._stub.StorageCompression,
                       mtda_pb2.StorageCompressionRequest(
                           compression=str(int(compression)) if compression is not None else '',
                           name=name or ''),
                       **kwargs)
        return r.value if r.has_value else None

    def storage_copy(self, src_part, src_path, dst_part, dst_path,
                     src_name=None, owner=None, group=None, perms=None,
                     name=None, **kwargs):
        """Copy the src_path file of the src_part partition of the src_name
        storage (the name storage if None) to dst_path on the dst_part
        partition of the name storage. Returns the path of the copy and
        its size."""
        req = mtda_pb2.StorageCopyRequest(
            src=_storage_file(src_name, src_part, src_path),
            dst=_storage_file(name, dst_part, dst_path),
            owner=owner or '', group=group or '', perms=perms or '')
        r = self._stub.StorageCopy(req, metadata=self._meta(
            kwargs.get('session')))
        return r.path, r.size

    def storage_copy_from(self, part, path, name=None, **kwargs):
        """Size and data (iterator of bytes) of the path file of the part
        partition of the storage."""
        chunks = self._stub.StorageCopyFrom(
            _storage_file(name, part, path),
            metadata=self._meta(kwargs.get('session')))
        first = next(chunks, None)
        if first is None or not first.has_size:
            raise RuntimeError('no file received')
        return first.size, (chunk.data for chunk in chunks)

    def storage_copy_to(self, part, path, chunks, size=None, src_name=None,
                        owner=None, group=None, perms=None, name=None,
                        **kwargs):
        """Write the data of chunks (bytes) to the path file of the part
        partition of the storage (named src_name in the path directory if
        it is one). Returns the path of the file and its size."""
        def requests():
            yield mtda_pb2.StorageCopyChunk(
                file=_storage_file(name, part, path),
                src_name=src_name or '', owner=owner or '',
                group=group or '', perms=perms or '', size=size or 0,
                has_size=size is not None)
            for data in chunks:
                yield mtda_pb2.StorageCopyChunk(data=bytes(data))

        r = self._stub.StorageCopyTo(requests(), metadata=self._meta(
            kwargs.get('session')))
        return r.path, r.size

    def storage_flush(self, size, name=None, **kwargs):
        return self._call(self._stub.StorageFlush,
                          mtda_pb2.StorageFlushRequest(size=size,
                                                       name=name or ''),
                          **kwargs).value

    def storage_layout(self, name=None, **kwargs):
        """Format, partitions and file systems of the storage (dict)."""
        r = self._storage_call(self._stub.StorageLayout, name, **kwargs)
        return {
            'format': r.format,
            'size': r.size,
            'table': r.table or None,
            'fstype': r.fstype or None,
            'label': r.label or None,
            'partitions': [{'number': p.number, 'size': p.size,
                            'fstype': p.fstype or None,
                            'label': p.label or None}
                           for p in r.partitions],
        }

    def storage_list(self, details=False, **kwargs):
        """(name, driver, default) of the shared storages of the agent,
        (name, driver, default, cow, hotplug, follow) with details."""
        r = self._call(self._stub.StorageList, mtda_pb2.Empty(), **kwargs)
        if details:
            return [(s.name, s.driver, s.default, s.cow, s.hotplug, s.follow)
                    for s in r.storages]
        return [(s.name, s.driver, s.default) for s in r.storages]

    def storage_mount(self, part=None, readonly=False, name=None, **kwargs):
        """Mount the part partition of the storage on the agent (all its
        file systems if None), returns the mount points."""
        req = mtda_pb2.StorageMountRequest(
            part='' if part is None else str(part),
            has_part=(part is not None), readonly=readonly, name=name or '')
        return list(self._call(self._stub.StorageMount, req,
                               **kwargs).mountpoints)

    def storage_open(self, size=0, name=None, **kwargs):
        self._call(self._stub.StorageOpen,
                   mtda_pb2.StorageOpenRequest(size=size, name=name or ''),
                   **kwargs)
        return None

    def storage_rollback(self, name=None, **kwargs):
        return self._storage_call(self._stub.StorageRollback, name,
                                  **kwargs).value

    def storage_status(self, name=None, **kwargs):
        r = self._storage_call(self._stub.StorageStatus, name, **kwargs)
        return r.status, r.writing, r.written

    def storage_swap(self, name=None, **kwargs):
        return self._storage_call(self._stub.StorageSwap, name,
                                  **kwargs).status

    def storage_to_host(self, name=None, **kwargs):
        return self._storage_call(self._stub.StorageToHost, name,
                                  **kwargs).value

    def storage_to_target(self, name=None, **kwargs):
        return self._storage_call(self._stub.StorageToTarget, name,
                                  **kwargs).value

    def storage_toggle(self, name=None, **kwargs):
        return self._storage_call(self._stub.StorageToggle, name,
                                  **kwargs).status

    def storage_unmount(self, name=None, **kwargs):
        """Unmount the storage mounted on the agent (storage_mount()), for
        every session. Returns whether it was mounted."""
        req = mtda_pb2.StorageUnmountRequest(name=name or '')
        return self._call(self._stub.StorageUnmount, req, **kwargs).value

    # --- Power outlets ---

    def power_list(self, **kwargs):
        """(name, driver, follow, status) of the power outlets of the agent
        in configuration order, follow being True for the outlets switched
        with the target."""
        r = self._call(self._stub.PowerList, mtda_pb2.Empty(), **kwargs)
        return [(p.name, p.driver, p.follow, p.status) for p in r.switches]

    def power_off(self, name, **kwargs):
        return self._call(self._stub.PowerOff,
                          mtda_pb2.PowerRequest(name=name), **kwargs).value

    def power_on(self, name, **kwargs):
        return self._call(self._stub.PowerOn,
                          mtda_pb2.PowerRequest(name=name), **kwargs).value

    def power_status(self, name, **kwargs):
        return self._call(self._stub.PowerStatus,
                          mtda_pb2.PowerRequest(name=name), **kwargs).status

    def power_toggle(self, name, **kwargs):
        return self._call(self._stub.PowerToggle,
                          mtda_pb2.PowerRequest(name=name), **kwargs).status

    # --- Target ---

    def target_firmware(self, mode=None, **kwargs):
        req = mtda_pb2.TargetFirmwareRequest(
            mode=mode or '', get_only=(mode is None))
        r = self._call(self._stub.TargetFirmware, req, **kwargs)
        return r.value if r.has_value else None

    def target_lock(self, duration=None, reason=None, force=False, **kwargs):
        req = mtda_pb2.TargetLockRequest(duration=duration or 0,
                                         reason=reason or '',
                                         force=bool(force))
        return self._call(self._stub.TargetLock, req, **kwargs).value

    def target_locked(self, **kwargs):
        return self._call(self._stub.TargetLocked, mtda_pb2.Empty(),
                          **kwargs).value

    def target_off(self, **kwargs):
        return self._call(self._stub.TargetOff, mtda_pb2.Empty(),
                          **kwargs).value

    def target_on(self, **kwargs):
        return self._call(self._stub.TargetOn, mtda_pb2.Empty(),
                          **kwargs).value

    def target_owner(self, details=False, **kwargs):
        r = self._call(self._stub.TargetOwner, mtda_pb2.Empty(), **kwargs)
        has_owner = getattr(r, 'has_owner', bool(getattr(r, 'value', None)))
        owner = getattr(r, 'owner', getattr(r, 'value', None))
        remaining = getattr(r, 'remaining', 0)
        reason = getattr(r, 'reason', '') or None
        mine = bool(getattr(r, 'mine', False))
        if details:
            return (owner, remaining, reason, mine) if has_owner \
                else (None, 0, None, False)
        return owner if has_owner else None

    def target_status(self, details=False, **kwargs):
        r = self._call(self._stub.TargetStatus, mtda_pb2.Empty(), **kwargs)
        if details:
            owner = getattr(r, 'owner', None)
            remaining = getattr(r, 'remaining', 0)
            reason = getattr(r, 'reason', '') or None
            return r.status, ((owner, remaining, reason) if owner else (None, 0, None))
        return r.status

    def target_toggle(self, **kwargs):
        return self._call(self._stub.TargetToggle, mtda_pb2.Empty(),
                          **kwargs).status

    def target_unlock(self, **kwargs):
        return self._call(self._stub.TargetUnlock, mtda_pb2.Empty(),
                          **kwargs).value

    def target_uptime(self, **kwargs):
        return self._call(self._stub.TargetUptime, mtda_pb2.Empty(),
                          **kwargs).uptime

    def toggle_timestamps(self, name=None, **kwargs):
        return self._call(
            self._stub.ToggleTimestamps,
            mtda_pb2.ConsoleRequest(name=name or ''), **kwargs).value

    # --- Video ---

    def video_format(self, **kwargs):
        r = self._call(self._stub.VideoFormat, mtda_pb2.Empty(), **kwargs)
        return r.value if r.has_value else None

    def video_url(self, host='', opts=None, **kwargs):
        req = mtda_pb2.VideoUrlRequest(
            host=host or '',
            opts=opts or '',
            has_opts=(opts is not None))
        r = self._call(self._stub.VideoUrl, req, **kwargs)
        return r.value if r.has_value else None

    def video_snapshot(self, **kwargs):
        meta = self._meta(kwargs.get('session'))
        chunks = self._stub.VideoSnapshot(mtda_pb2.Empty(), metadata=meta)
        data = bytearray()
        content_type = None
        for chunk in chunks:
            if chunk.content_type:
                content_type = chunk.content_type
            data.extend(chunk.data)
        if not data:
            return (None, None)
        return (bytes(data), content_type)

    def close(self):
        if hasattr(self, '_channel'):
            self._channel.close()


class _GrpcStorageSocket:
    """Socket-like adapter that streams image chunks to the server via the
    gRPC StorageWrite client-streaming RPC.

    A background thread drives the streaming call; chunks are fed to it via
    an internal queue.  send() enqueues a chunk (blocking on back-pressure);
    an empty bytes sentinel (b'') signals end-of-transfer and causes the
    stream to be closed when close() is called. The first chunk names the
    storage written to (name, the default storage if None). Once the call
    ended (e.g. cancelled by the agent when the target got locked by
    another key), send() raises ConnectionError instead of blocking."""

    # how often a send() blocked by back-pressure checks the call
    POLL_SECONDS = 0.5

    def __init__(self, stub, session, timeout, name=None):
        self._stub = stub
        self._session = session
        self._timeout = timeout
        self._name = name
        hwm = int(CONSTS.WRITER.HIGH_WATER_MARK / CONSTS.WRITER.READ_SIZE)
        self._queue = queue.Queue(maxsize=hwm)
        self._result = None
        self._error = None
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name='grpc-storage-write')
        self._thread.start()

    def _chunk_iter(self):
        name = self._name or ''
        while True:
            chunk = self._queue.get()
            yield mtda_pb2.StorageChunkRequest(data=bytes(chunk), name=name)
            name = ''
            if not chunk:
                break

    def _run(self):
        meta = (('mtda-session', self._session),) if self._session else ()
        try:
            resp = self._stub.StorageWrite(
                self._chunk_iter(),
                metadata=meta,
                timeout=None,  # no timeout for streaming bulk transfer
            )
            self._result = resp.ok
        except Exception as e:
            details = getattr(e, 'details', None)
            self._error = (details() if callable(details) else None) or str(e)
            self._result = False

    def _check(self):
        if not self._thread.is_alive():
            raise ConnectionError('storage write ended: '
                                  f'{self._error or "call completed"}')

    def send(self, data, flags=0):
        """Enqueue a chunk. Blocks if the queue is full (back-pressure)
        while the call is running, raises ConnectionError once it ended."""
        while True:
            self._check()
            try:
                self._queue.put(data, timeout=self.POLL_SECONDS)
                return
            except queue.Full:
                pass

    def close(self):
        """Wait for the streaming RPC to finish."""
        self._thread.join()


class _ImageUpload:
    """Write of an image to a storage of the agent: one StorageWriteImage
    call (see mtda.proto), returned opened by Client.storage_write().

    The constructor opens the storage (name, the default one if None) for
    an image of size bytes (0 if unknown) compressed with compression (a
    CONSTS.IMAGE, RAW if None) and written with bmap (BmapDict, None for
    none): it blocks until the agent opened it and raises the error of the
    call otherwise (grpc.RpcError, e.g. storage already opened, target
    powered on, target locked by another key).

    send() feeds the data of the image (blocking on back-pressure),
    finish() ends the image and waits for the end of the write, cancel()
    aborts it. The write lives as long as the call: cancelling it (or
    leaving the "with" block without finish()) aborts the write and frees
    the storage at once, even after the end of the image was sent.

    send() and finish() are meant to be called by one thread at a time;
    cancel() may be called from any thread (e.g. to unblock them)."""

    # how often a blocked send() / finish() checks the call
    POLL_SECONDS = 0.5

    # end of the image in the queue of requests
    _END = object()

    def __init__(self, stub, session, size=0, name=None, compression=None,
                 bmap=None):
        hwm = int(CONSTS.WRITER.HIGH_WATER_MARK / CONSTS.WRITER.READ_SIZE)
        self._queue = queue.Queue(maxsize=hwm)
        # the call ended (finished received, failed or cancelled)
        self._done = threading.Event()
        self._cancelled = False
        self._ended = False
        self._finished = None
        self._error = None
        if compression is None:
            compression = CONSTS.IMAGE.RAW
        if isinstance(compression, CONSTS.IMAGE):
            compression = compression.value
        self._open = mtda_pb2.StorageWriteOpen(
            name=name or '', size=int(size or 0),
            compression=int(compression), has_bmap=bmap is not None,
            bmap_json=json.dumps(bmap) if bmap is not None else '')
        meta = (('mtda-session', session),) if session else ()
        # no timeout: the call lasts as long as the write
        self._call = stub.StorageWriteImage(self._requests(), metadata=meta)
        try:
            first = next(self._call, None)
            if first is None or first.WhichOneof('msg') != 'opened':
                raise ConnectionError('storage write ended: '
                                      'the storage was not opened')
        except BaseException:
            self.cancel()
            raise
        self._reader = threading.Thread(target=self._read, daemon=True,
                                        name='storage-write-image')
        self._reader.start()

    def _requests(self):
        """Requests of the call: open, the data then end. The stream is
        kept open until the call ended: closing it earlier would abort
        the write."""
        yield mtda_pb2.StorageWriteImageRequest(open=self._open)
        while not self._done.is_set():
            try:
                item = self._queue.get(timeout=self.POLL_SECONDS)
            except queue.Empty:
                continue
            if item is self._END:
                yield mtda_pb2.StorageWriteImageRequest(end=True)
            else:
                yield mtda_pb2.StorageWriteImageRequest(data=item)

    def _read(self):
        """Wait for the end of the write (finished) or of the call."""
        try:
            for resp in self._call:
                if resp.WhichOneof('msg') == 'finished':
                    self._finished = resp.finished
                    break
            else:
                self._error = ConnectionError('storage write ended: '
                                              'no result received')
        except Exception as e:
            self._error = e
        finally:
            self._done.set()

    def _ended_error(self):
        if self._cancelled:
            return ConnectionError('storage write cancelled')
        if self._finished is not None:
            reason = self._finished.reason or 'write finished'
        else:
            e = self._error
            details = getattr(e, 'details', None)
            reason = (details() if callable(details) else None) or str(e)
        return ConnectionError(f'storage write ended: {reason}')

    def _put(self, item):
        while True:
            if self._done.is_set():
                raise self._ended_error()
            try:
                self._queue.put(item, timeout=self.POLL_SECONDS)
                return
            except queue.Full:
                pass

    @property
    def finished(self):
        """Whether the write ended and its result was received."""
        return self._finished is not None

    def send(self, data):
        """Send data (bytes-like) of the image: blocks while the agent
        is behind, raises ConnectionError once the call ended (e.g.
        cancelled or ended by the agent as the target got locked by
        another key) and ValueError after finish(). Empty data is
        ignored (finish() ends the image)."""
        if self._ended:
            raise ValueError('the image was already ended')
        data = bytes(data)
        if data:
            self._put(data)

    def finish(self):
        """End the image and wait for the end of the write: the number
        of bytes written if it succeeded, IOError with the reason given by
        the agent if it failed. The error of the call is raised if it
        failed (grpc.RpcError), ConnectionError if it was cancelled."""
        if not self._ended:
            self._ended = True
            try:
                self._put(self._END)
            except ConnectionError:
                # the call ended meanwhile: its outcome is reported below
                pass
        while not self._done.wait(self.POLL_SECONDS):
            pass
        result = self._finished
        if result is None:
            if self._cancelled or self._error is None:
                raise self._ended_error()
            raise self._error
        if not result.ok:
            raise IOError(result.reason or 'image write failed!')
        return result.written

    def cancel(self):
        """Abort the write (no-op once it finished): the agent frees the
        storage at once. Idempotent, may be called from any thread."""
        if self._done.is_set():
            return
        self._cancelled = True
        self._call.cancel()
        self._done.set()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        # leaving without (or failing in) finish() aborts the write
        if self._finished is None:
            self.cancel()
        return False


DEFAULT_REMOTE = 'localhost'
DEFAULT_PREFIX_KEY = 'ctrl-a'
DEFAULT_VIEWER = '/usr/bin/vncviewer'
DEFAULT_PASTEBIN_EP = "http://pastebin.com/api/api_post.php"


def prefix_key_code(prefix_key):
    """Return the control character for a prefix key name such as
    'ctrl-a' (case-insensitive). Raises ValueError for unsupported names.
    """
    prefix_key = prefix_key.lower()
    key_dict = {'ctrl-a': '\x01', 'ctrl-b': '\x02', 'ctrl-c': '\x03',
                'ctrl-d': '\x04', 'ctrl-e': '\x05', 'ctrl-f': '\x06',
                'ctrl-g': '\x07', 'ctrl-h': '\x08', 'ctrl-i': '\x09',
                'ctrl-j': '\x0A', 'ctrl-k': '\x0B', 'ctrl-l': '\x0C',
                'ctrl-n': '\x0E', 'ctrl-o': '\x0F', 'ctrl-p': '\x10',
                'ctrl-q': '\x11', 'ctrl-r': '\x12', 'ctrl-s': '\x13',
                'ctrl-t': '\x14', 'ctrl-u': '\x15', 'ctrl-v': '\x16',
                'ctrl-w': '\x17', 'ctrl-x': '\x18', 'ctrl-y': '\x19',
                'ctrl-z': '\x1A'}

    if prefix_key in key_dict:
        return key_dict[prefix_key]
    raise ValueError("the prefix key specified '{0}' is not "
                     "supported".format(prefix_key))


class ClientConfig:
    """Client-side configuration: where the agent is and how to reach it.

    Reads [main] session-key, [remote], the client TLS settings of
    [security] (tls, tls_ca, tls_cert, tls_key, tls_server_name), [ui] and
    [pastebin]. Server-only settings (such as [main] debug) are ignored.

    Instances are handed to mtda.tls.build_channel() and to RemoteConsole
    (as their "agent" argument) so every channel opened on behalf of a
    Client uses the same target and TLS settings.

    When the agent is reached through an SSH tunnel, ssh_host is the SSH
    destination and remote:ctrlport the agent as seen from the SSH host
    (not resolved locally); once the tunnel is open (set by Client), target
    is its local socket. Otherwise target is remote:ctrlport."""

    def __init__(self, remote=None, config_files=None, ssh=None):
        self.config_files = default_config_files()
        self.remote = None
        self.ctrlport = CONSTS.DEFAULTS.CTRL_PORT
        # SSH destination of the tunnel to the agent (None to connect
        # directly), gRPC target dialed by the channels and name verified
        # in the certificate of the agent when tunnelling
        self.ssh_host = None
        self.target = None
        self.tls_target_name = None
        self.blksz = CONSTS.WRITER.READ_SIZE
        self.tls_enabled = CONSTS.SECURITY.TLS_ENABLED
        self.tls_ca = CONSTS.SECURITY.TLS_CA
        self.tls_cert = CONSTS.SECURITY.TLS_CERT
        self.tls_key = CONSTS.SECURITY.TLS_KEY
        self.tls_server_name = CONSTS.SECURITY.TLS_SERVER_NAME
        self.prefix_key = prefix_key_code(DEFAULT_PREFIX_KEY)
        self.viewer = DEFAULT_VIEWER
        self.pastebin_api_key = None
        self.pastebin_endpoint = None
        self.session_key = CONSTS.SESSION.DEFAULT_KEY
        self.version = __version__
        # files the configuration was loaded from (see load())
        self.loaded = None
        self.load(remote, config_files, ssh)

    def load(self, remote=None, config_files=None, ssh=None):
        """Load settings; an explicit remote (or else $MTDA_REMOTE) may
        carry a port and/or the mtdas:// scheme, both overriding the
        configuration files. ssh selects the SSH tunnel: a host
        ([user@]hostname or an alias of ~/.ssh/config), True (or '') for
        the [remote] ssh-host setting or None for $MTDA_SSH (no tunnel if
        unset)."""
        loaded = load_config_files(config_files, self.config_files)
        self.loaded = loaded
        log.debug("configuration files: %s, read: %s", loaded.files,
                  loaded.read)

        if remote is None:
            remote = os.getenv('MTDA_REMOTE')
        host, port, tls = mtda.tls.parse_remote(remote)

        parser = loaded.parser

        self.session_key = parser.get(
            'main', 'session-key', fallback=CONSTS.SESSION.DEFAULT_KEY)

        if parser.has_section('pastebin'):
            self.pastebin_api_key = parser.get(
                'pastebin', 'api-key', fallback='')
            self.pastebin_endpoint = parser.get(
                'pastebin', 'endpoint', fallback=DEFAULT_PASTEBIN_EP)

        self.ctrlport = int(parser.get(
            'remote', 'control', fallback=self.ctrlport))
        if port is not None:
            self.ctrlport = port
        if host is None:
            host = parser.get('remote', 'host', fallback=DEFAULT_REMOTE)

        if parser.has_section('security'):
            self._load_security(parser)
        if tls:
            self.tls_enabled = True

        if parser.has_section('ui'):
            self.prefix_key = prefix_key_code(parser.get(
                'ui', 'prefix', fallback=DEFAULT_PREFIX_KEY))
            self.viewer = parser.get('ui', 'viewer', fallback=self.viewer)

        self.ssh_host = self._ssh_host(
            ssh, parser.get('remote', 'ssh-host', fallback=None))
        if self.ssh_host:
            # the agent as seen from the SSH host: resolved by the latter
            self.remote = host
            if self.tls_enabled:
                self.tls_target_name = host
        else:
            self.remote = self._resolve(host)
        address = self.remote
        if ':' in address and not address.startswith('['):
            address = f'[{address}]'  # bracket IPv6 literals for host:port
        self.target = f'{address}:{self.ctrlport}'

    @staticmethod
    def _ssh_host(ssh, configured):
        """SSH destination selected by ssh (see load()), configured being
        the [remote] ssh-host setting."""
        if ssh is True or ssh == '':
            if not configured:
                raise ValueError("no ssh host given (use --ssh=HOST or set "
                                 "ssh-host in the [remote] section)")
            return configured
        if isinstance(ssh, str):
            return ssh
        return os.getenv('MTDA_SSH') or None

    def _load_security(self, parser):
        # "tls_ca" verifies the server (or reverse proxy) certificate,
        # "tls_cert"/"tls_key" present this client's own certificate for
        # mutual TLS and "tls_server_name" overrides the name used for
        # hostname verification (see docs/hardening.rst)
        s = 'security'
        self.tls_enabled = parser.getboolean(
            s, 'tls', fallback=self.tls_enabled)
        self.tls_ca = parser.get(s, 'tls_ca', fallback=self.tls_ca)
        self.tls_cert = parser.get(s, 'tls_cert', fallback=self.tls_cert)
        self.tls_key = parser.get(s, 'tls_key', fallback=self.tls_key)
        self.tls_server_name = parser.get(
            s, 'tls_server_name', fallback=self.tls_server_name)

    def _resolve(self, host):
        """Resolve host using Zeroconf unless it is an IP address or a name
        known to DNS/the hosts file."""
        try:
            ipaddress.ip_address(host)
            return host
        except ValueError:
            pass
        try:
            socket.getaddrinfo(host, None)
            return host
        except socket.gaierror:
            pass

        import mtda.discovery
        watcher = mtda.discovery.Watcher(CONSTS.MDNS.TYPE)
        ip = watcher.lookup(host)
        if ip is not None:
            log.info("resolved '%s' (%s) using Zeroconf", host, ip)
            return ip
        return host


class Client:
    """Client of a MTDA agent.

    Every call goes to the agent over gRPC; agent methods not defined here
    are forwarded through _GrpcImpl with this client's session added. The
    client also owns the local side of interactive use: terminal input,
    the stream of console output and events and image uploads."""

    @staticmethod
    def _user():
        """User running the client: the user who invoked sudo rather than
        root when run with sudo."""
        return local_user()

    @staticmethod
    def session_owner(session):
        """Public identity of a session (<user>@<host>), stripping #<key>."""
        return split_raw(session)[0] if session else None

    @staticmethod
    def _generate_session(key=None):
        """Return $MTDA_SESSION or a session name stable for the user on
        this machine: "<user>@<host>#<key>"."""
        return Credentials.resolve(key=key).to_wire()

    def __init__(self, host=None, session=None, config_files=None,
                 timeout=CONSTS.RPC.TIMEOUT, session_key=None, ssh=None):
        """
        Client to control mtda device
        :param host:    agent to connect to: host, host:port,
                        mtda://host[:port] or mtdas://host[:port]
                        (defaults to $MTDA_REMOTE, the [remote] host
                        setting or localhost); when tunnelling, the agent
                        as seen from the SSH host
        :param session: mtda session id
        :param config_files: configuration filenames
        :param timeout: RPC timeout in seconds
        :param session_key: session key for target lock authorization
        :param ssh:     reach the agent through an SSH tunnel to a host
                        ([user@]hostname or an alias of ~/.ssh/config),
                        True for the [remote] ssh-host setting or None
                        for $MTDA_SSH (no tunnel if unset)
        """
        self._config = ClientConfig(host, config_files, ssh)

        if session is None:
            creds = Credentials.resolve(key=session_key,
                                        config_key=self._config.session_key)
        else:
            creds = Credentials.from_wire(session)
            if session_key is not None:
                creds = dataclasses.replace(creds, key=session_key)

        session = creds.to_wire()
        self._credentials = creds
        self._session = session
        self._config.session = session
        self._data = None
        self._console_input = None
        self._console_output = None
        self._tunnel = None

        if self._config.ssh_host:
            from mtda.ssh import SshTunnel
            self._tunnel = SshTunnel(
                self._config.ssh_host, self._config.remote,
                self._config.ctrlport,
                # an agent without TLS talks first (HTTP/2 settings)
                probe=not self._config.tls_enabled)
            self._config.target = self._tunnel.open()

        try:
            channel = mtda.tls.build_channel(self._config.target, self._config)
        except BaseException:
            self._close_tunnel()
            raise
        stub = mtda_pb2_grpc.MtdaServiceStub(channel)
        self._impl = _GrpcImpl(stub, session, timeout)
        self._impl._channel = channel

    def __getattr__(self, name):
        # only reached for names not defined on Client: forward to the
        # agent (private names are never forwarded, which also avoids
        # recursing while __init__ has not set _impl yet)
        if name.startswith('_'):
            raise AttributeError(name)

        attr = getattr(self._impl, name)
        if self._session and callable(attr):
            def wrapper(*args, **kwargs):
                kwargs.setdefault('session', self._session)
                return attr(*args, **kwargs)
            return wrapper
        return attr

    @property
    def config(self):
        """Client configuration (ClientConfig)."""
        return self._config

    # --- Interactive terminal ---

    def console_init(self):
        from mtda.console.input import ConsoleInput
        self._console_input = ConsoleInput()
        self._console_input.start()

    def console_getkey(self):
        result = None
        try:
            result = self._console_input.getkey()
        except AttributeError:
            print("Initialize the console using console_init first")
        return result

    def console_prefix_key(self):
        return self._config.prefix_key

    def console_remote(self, host, screen, names=None, active=None):
        """Stream the output of the agent's consoles and its events to
        screen (stop streaming if host is None). Only the output of the
        active console (the agent's default one if None) is shown, that of
        the other consoles is buffered until it gets selected with
        console_select(); names limits the stream to these consoles (all
        if None)."""
        if self._console_output is not None:
            self._console_output.stop()
            self._console_output = None
        if host is not None:
            from mtda.console.remote import RemoteConsole
            agent = self._config
            port = agent.ctrlport
            target = None
            if host == agent.remote:
                target = agent.target
            elif agent.tls_target_name is not None:
                # another agent, reached directly: its certificate is not
                # checked against the name of the tunnelled one
                agent = copy.copy(agent)
                agent.tls_target_name = None
            self._console_output = RemoteConsole(
                host, port, screen, agent=agent, target=target,
                names=names, active=active, session=self._session)
            self._console_output.start()

    def console_select(self, name):
        """Show the output of the name console (buffered output first)
        instead of the one of the console shown so far."""
        log.debug("console %s selected", name)
        if self._console_output is not None:
            self._console_output.select(name)

    def pastebin_api_key(self):
        return self._config.pastebin_api_key

    def pastebin_endpoint(self):
        return self._config.pastebin_endpoint

    # --- Storage ---

    def _default_storage(self):
        """Name of the default storage of the agent."""
        storages = self._impl.storage_list(session=self._session)
        name = next((name for name, _, default in storages if default), None)
        if name is None:
            if not storages:
                raise RuntimeError('no storage configured')
            names = ', '.join(name for name, _, _ in storages)
            raise RuntimeError(f'no default storage, select one of: {names}')
        return name

    def storage_name(self, name=None):
        """Name of the name storage: the default storage of the agent if
        None."""
        return name if name is not None else self._default_storage()

    def storage_tunnel(self, path, name=None, readonly=False):
        """Open a NBD tunnel to the storage (exported by the agent to this
        session) served on the UNIX socket at path (see
        mtda.tunnel.NbdTunnel)."""
        from mtda.tunnel import NbdTunnel
        tunnel = NbdTunnel(self._impl._stub, self._session, path, name,
                           readonly)
        tunnel.open()
        return tunnel

    def storage_write(self, size=0, name=None, compression=None, bmap=None,
                      session=None):
        """Open the name storage (the default one if None) for the write
        of an image of size bytes (0 if unknown) compressed with
        compression (a CONSTS.IMAGE or its value, RAW if None) with bmap
        (BmapDict, None for none): returns the opened upload (see
        _ImageUpload: send(), finish(), cancel(), context manager), raises
        the error of the call (grpc.RpcError) if it could not be opened.
        The write is aborted if the upload is cancelled or left without
        finish()."""
        return _ImageUpload(self._impl._stub, session or self._session,
                            size, name, compression, bmap)

    def storage_open(self, size=0, name=None, **kwargs):
        session = kwargs.get('session', self._session)
        self._impl.storage_open(size, name=name, session=session)
        self._data = self._storage_socket(session, name)
        return self._data

    def _storage_socket(self, session=None, name=None):
        return _GrpcStorageSocket(
            self._impl._stub,
            session or self._session,
            self._impl._timeout,
            name,
        )

    def storage_copy(self, src, dst, owner=None, group=None, perms=None,
                     name=None):
        """Copy the src file to dst: either one is a file of a storage
        ("[<storage>]:[p<N>:]<path>", the name storage, or the default one,
        if no storage is given), the other may be a local file. Files are
        copied in the dst directory if it is one. owner, group and perms
        (octal) apply to the copy if it is on a storage, its owner, group
        and permissions are kept otherwise (new files are owned by
        root:root with mode 0644). Returns the copy (StoragePath or local
        path) and its size."""
        session = self._session
        src_spec = StoragePath.parse(src)
        dst_spec = StoragePath.parse(dst)
        for spec in (src_spec, dst_spec):
            if spec is not None:
                spec.name = self.storage_name(spec.name or name)

        if src_spec is None and dst_spec is None:
            raise RuntimeError('the source or the destination shall be a '
                               'file of a storage ([<storage>]:[p<N>:]'
                               '<path>)')
        if src_spec is None:
            if os.path.isdir(src):
                raise IsADirectoryError(f'{src}: is a directory')
            size = os.path.getsize(src)
            blksz = self._config.blksz
            with open(src, 'rb') as f:
                chunks = iter(lambda: f.read(blksz), b'')
                path, size = self._impl.storage_copy_to(
                    dst_spec.part, dst_spec.path, chunks, size,
                    os.path.basename(src), owner, group, perms,
                    name=dst_spec.name, session=session)
            return StoragePath(dst_spec.name, dst_spec.part, path), size

        if dst_spec is None:
            if owner or group or perms:
                raise RuntimeError('owner, group and permissions only apply '
                                   'to copies to storages')
            if os.path.isdir(dst) or dst.endswith(os.sep):
                dst = os.path.join(dst, os.path.basename(
                    src_spec.path.rstrip('/')))
            size, chunks = self._impl.storage_copy_from(
                src_spec.part, src_spec.path, name=src_spec.name,
                session=session)
            received = 0
            # the file is replaced once completely received
            tmp = tempfile.NamedTemporaryFile(
                dir=os.path.dirname(os.path.abspath(dst)),
                prefix=f'.{os.path.basename(dst)}.', delete=False)
            try:
                with tmp as f:
                    for data in chunks:
                        f.write(data)
                        received += len(data)
                if received != size:
                    raise IOError(f'incomplete transfer ({received} of '
                                  f'{size} bytes received)')
                os.chmod(tmp.name, 0o666 & ~_umask())
                os.replace(tmp.name, dst)
            except BaseException:
                try:
                    os.unlink(tmp.name)
                except OSError:
                    pass
                raise
            return dst, received

        path, size = self._impl.storage_copy(
            src_spec.part, src_spec.path, dst_spec.part, dst_spec.path,
            src_spec.name, owner, group, perms, name=dst_spec.name,
            session=session)
        return StoragePath(dst_spec.name, dst_spec.part, path), size

    def storage_write_image(self, path, name=None):
        """Write the image at path (local file or s3://bucket/key) to the
        name storage (the default one if None), with the bmap found next
        to it (<image>.bmap, also without its extensions), in a single
        call (see storage_write())."""
        file = ImageFile.new(path, self._impl, self._session,
                             self._config.blksz, name)

        # Automatically discover the bmap file
        bmap = None
        image_path = file.path()
        while True:
            bmap_path = image_path + '.bmap'
            try:
                xml = file.bmap(bmap_path)
                if xml is not None:
                    xml = SafeXml.fromstring(xml)
                    print(f"Discovered bmap file '{bmap_path}'")
                    bmap = BmapUtils.parseBmap(xml, bmap_path)
                    if bmap is not None:
                        break
            except Exception:
                pass
            image_path, ext = os.path.splitext(image_path)
            if ext == "":
                print("No bmap file found at location of image")
                break

        file.prepare(bmap['ImageSize'] if bmap else None)
        with self.storage_write(file.size, name, file.compression(),
                                bmap) as upload:
            file.copy(upload)
            upload.finish()

    def stop(self):
        """Stop streaming and close the connection to the agent."""
        try:
            self.console_remote(None, None)
            self._impl.close()
        finally:
            self._close_tunnel()

    def _close_tunnel(self):
        tunnel, self._tunnel = self._tunnel, None
        if tunnel is not None:
            tunnel.close()

    def close(self):
        """Close the connection to the agent and stop streaming."""
        self.stop()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def remote(self):
        return self._config.remote

    def ctrlport(self):
        return self._config.ctrlport

    def ssh_host(self):
        """SSH host the agent is reached through (None if direct)."""
        return self._config.ssh_host

    def agent_name(self):
        """Name of the agent unique on this machine (for local paths, logs
        and messages): its host, prefixed by the SSH host when tunnelling
        (the SSH host alone if the agent runs on it)."""
        ssh_host = self._config.ssh_host
        remote = self._config.remote
        if not ssh_host:
            return remote
        if remote in ('localhost', '127.0.0.1', '::1'):
            return ssh_host
        return f'{ssh_host}:{remote}'

    def session(self):
        return self._session

    def session_identity(self):
        """Public identity of this client's session (<user>@<host>)."""
        return self._credentials.name or 'mtda'

    def target_lock(self, duration=None, retries=0, session=None, reason=None,
                    force=False):
        status = False
        session = session or self._session
        while status is False:
            status = self._impl.target_lock(duration=duration, reason=reason,
                                            force=force, session=session)
            if retries <= 0 or status is True:
                break
            retries = retries - 1
            time.sleep(60)
        return status

    def target_unlock(self, session=None):
        return self._impl.target_unlock(session=session or self._session)

    def target_owner(self, details=False, session=None):
        """Session owning the target lock (None if not locked). With
        details, (owner, remaining seconds, reason, whether the lock is
        held by the key of this client or of session)."""
        return self._impl.target_owner(details=details,
                                       session=session or self._session)

    def target_status(self, details=False, session=None, **kwargs):
        return self._impl.target_status(details=details,
                                        session=session or self._session,
                                        **kwargs)

    def version(self):
        """Version of this client (see agent_version() for the agent's)."""
        return __version__

    def video_url(self, host="", opts=None):
        """URL of the video of the target, on host (the agent this client
        connects to by default; when tunnelling, the agent picks the host
        name since the client may not reach its address)."""
        if host == "" and not self._config.ssh_host:
            host = self._config.remote
        return self._impl.video_url(host, opts)

    def video_snapshot(self):
        return self._impl.video_snapshot()

    def video_tunnel(self):
        """Open a RFB (VNC) tunnel to the video of the target (see
        mtda.tunnel.VideoStreamTunnel)."""
        from mtda.tunnel import VideoStreamTunnel
        tunnel = VideoStreamTunnel(self._impl._stub, self._session)
        tunnel.open()
        return tunnel

    def video_viewer(self):
        """VNC viewer command ([ui] viewer setting)."""
        return self._config.viewer


class ImageFile:
    """ Base class for image files (local or remote) written to the name
        storage (the default storage if None) """

    def new(path, agent, session, blksz, name=None):
        if path.startswith('s3:'):
            return ImageS3(path, agent, session, blksz, name)
        else:
            return ImageLocal(path, agent, session, blksz, name)

    def __init__(self, path, agent, session, blksz, name=None):
        self._agent = agent
        self._storage = name
        self._blksz = blksz
        self._imgname = os.path.basename(path)
        self._inputsize = 0
        self._path = path
        self._session = session
        self._totalread = 0
        self._totalsent = 0

    def bmap(self, path):
        return None

    def path(self):
        return self._path

    def compression(self):
        """Compression of the data sent (CONSTS.IMAGE value): that of
        the image from its extension, ZST for an uncompressed image
        (compressed on the fly by copy())."""
        compr = Compression.from_extension(self._path)
        if compr == CONSTS.IMAGE.RAW.value:
            compr = CONSTS.IMAGE.ZST.value
        return compr

    def prepare(self, output_size=None):
        self._inputsize = self.size
        self._outputsize = output_size
        self._lastreport = time.time()
        self._totalread = 0
        self._totalsent = 0

    @property
    def size(self):
        return 0

    def copy(self, upload):
        """Send the image to upload (see _ImageUpload.send())."""
        self._upload = upload

    def _write_to_storage(self, data):
        self._upload.send(data)
        self._totalsent += len(data)


class ImageLocal(ImageFile):
    """ An image from the local file-system to be copied over to the shared
        storage. """

    def __init__(self, path, agent, session, blksz, name=None):
        super().__init__(path, agent, session, blksz, name)

    def bmap(self, path):
        if os.path.exists(path):
            with open(path, 'r') as f:
                return f.read()
        return None

    def copy(self, upload):
        super().copy(upload)
        if os.path.exists(self._path) is False:
            raise IOError(f'{self._path}: image not found!')

        image = open(self._path, 'rb')
        comp_on_the_fly = False
        if Compression.from_extension(self._path) == CONSTS.IMAGE.RAW.value:
            cctx = zstd.ZstdCompressor(level=1)
            comp_on_the_fly = True
            inputstream = cctx.stream_reader(image)
        else:
            inputstream = image

        try:
            while (data := inputstream.read(self._blksz)):
                self._write_to_storage(data)

        finally:
            if comp_on_the_fly:
                inputstream.close()
            else:
                image.close()

    @property
    def size(self):
        st = os.stat(self._path)
        return st.st_size


class ImageS3(ImageFile):
    """ An image to be downloaded from a S3 bucket """

    def __init__(self, path, agent, session, blksz, name=None):
        super().__init__(path, agent, session, blksz, name)
        self._object = None

        from urllib.parse import urlparse
        url = urlparse(self._path)
        self._bucket = url.hostname
        self._key = url.path[1:]

    def bmap(self, path):
        from urllib.parse import urlparse

        url = urlparse(path)
        bucket = url.hostname
        key = url.path[1:]
        result = None

        if bucket != self._bucket:
            raise RuntimeError('bmap shall be downloaded from the same S3 '
                               'bucket as the image!')

        bmap = self._open(key)
        with tempfile.NamedTemporaryFile(mode='w+', delete=False) as tmp:
            from boto3.s3.transfer import TransferConfig

            config = TransferConfig(use_threads=False)
            bmap.download_file(Filename=tmp.name, Config=config)
            bmap = None

            tmp.close()
            with open(tmp.name, 'r') as f:
                result = f.read()
            os.unlink(tmp.name)

        return result

    def copy(self, upload):
        super().copy(upload)
        if self._object is None:
            self._object = self._open()

        from boto3.s3.transfer import TransferConfig
        config = TransferConfig(use_threads=False)
        self._object.download_fileobj(self, Config=config)

    @property
    def size(self):
        if self._object is None:
            self._object = self._open()

        result = None
        if self._object is not None:
            result = self._object.content_length
        return result

    def write(self, data):
        """ called by boto3 as data gets downloaded from S3 """

        dataread = len(data)
        self._totalread += dataread

        # Write block to shared storage device
        self._write_to_storage(data)

        return dataread

    def _open(self, key=None):
        if key is None:
            key = self._key

        import boto3
        s3 = boto3.resource('s3')
        return s3.Object(self._bucket, key)
