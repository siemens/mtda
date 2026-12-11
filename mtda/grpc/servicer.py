# ---------------------------------------------------------------------------
# MTDA gRPC Servicer
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import concurrent.futures
import json
import queue
import socket
import threading
import time

import grpc

from mtda.constants import VIDEO
import mtda.constants as CONSTS
from mtda.grpc import mtda_pb2
from mtda.grpc import mtda_pb2_grpc
from mtda.state import Busy, Denied
import mtda.tls


def _session(context):
    """Session of the call, as resolved by the gate (see
    mtda.grpc.gate.GateInterceptor)."""
    return getattr(context, 'mtda_session', None)


def _name(request):
    """Console (storage) a request is for, None for the default one."""
    return request.name or None


def _bytes(data):
    """data for a bytes field: the protobuf runtime only accepts bytes
    (not bytearray or memoryview, as published by the console loggers)."""
    if isinstance(data, str):
        return data.encode("utf-8")
    return bytes(data)


def _str_response(value):
    if value is None:
        return mtda_pb2.StringResponse(has_value=False, value='')
    return mtda_pb2.StringResponse(has_value=True, value=str(value))


def _bool_response(value):
    return mtda_pb2.BoolResponse(value=bool(value))


def _abort(context, e):
    """End the call with the status matching the exception raised by the
    agent: an operation the rules of the agent state refused is a failed
    precondition, an operation that gave up waiting for another one is
    aborted (it may be retried, unlike UNAVAILABLE it does not suggest that
    the agent cannot be reached), other errors are internal ones."""
    from mtda.access import KeyRequired, LockDenied
    if isinstance(e, (LockDenied, KeyRequired)):
        code = grpc.StatusCode.PERMISSION_DENIED
        if isinstance(e, LockDenied):
            context.set_trailing_metadata(e.metadata())
    elif isinstance(e, Denied):
        code = grpc.StatusCode.FAILED_PRECONDITION
    elif isinstance(e, Busy):
        code = grpc.StatusCode.ABORTED
    elif isinstance(e, ValueError):
        code = grpc.StatusCode.INVALID_ARGUMENT
    else:
        code = grpc.StatusCode.INTERNAL
    context.abort(code, str(e))


def _nbd_control(kind, message=''):
    return mtda_pb2.NbdMessage(control=mtda_pb2.NbdControl(
        type=kind, message=message))


class _SocketRelay:
    """Relays the traffic of a tunnel between a bidirectional stream of the
    client and a socket of the agent: the qemu-nbd serving a storage
    (MtdaServicer.StorageNbd, NbdMessage) or the video of the target
    (MtdaServicer.VideoTunnel, VideoTunnelMessage). A thread forwards the
    data received from the client, the data of the socket and the requests
    to release the tunnel are sent back from the servicer thread, in order.

    A tunnel supporting it (on_release(), the video tunnel) asks the
    client to release it (RELEASE_REQUESTED, with the reason) before the
    agent closes it (e.g. agent stopping): a request queued before the
    tunnel was closed is sent before the stream ends, so the client
    reports the reason rather than a lost connection. The NBD tunnel of a
    storage is closed without request when its stream ends (e.g. the call
    is cancelled as the target is locked by another session)."""

    # largest data message
    CHUNK_SIZE = 1024 * 1024
    # largest number of data messages waiting to be sent
    QUEUE_SIZE = 64
    # interval of the pings of the session using the tunnel
    PING_INTERVAL = 30

    def __init__(self, tunnel, request_iterator, context,
                 message=mtda_pb2.NbdMessage, control=mtda_pb2.NbdControl,
                 name='nbd'):
        self.tunnel = tunnel
        self.requests = request_iterator
        self.context = context
        self.message = message
        self.control = control
        self.name = name
        self.queue = queue.Queue()
        self._slots = threading.Semaphore(self.QUEUE_SIZE)
        self._stopped = threading.Event()

    def _control(self, kind, message=''):
        return self.message(control=self.control(type=kind, message=message))

    def _upstream(self):
        """Client to the socket: the end of the stream closes the
        connection (for writing, so the replies still get back)."""
        sock = self.tunnel.socket
        try:
            for msg in self.requests:
                if msg.WhichOneof('msg') == 'data':
                    sock.sendall(msg.data)
        except Exception:
            pass
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def _downstream(self):
        """Socket to client, until the connection is closed (data is
        queued while the client keeps up with it)."""
        sock = self.tunnel.socket
        try:
            while True:
                data = sock.recv(self.CHUNK_SIZE)
                if not data:
                    break
                while not self._slots.acquire(timeout=0.5):
                    if self._stopped.is_set():
                        return
                self.queue.put(('data', data))
        except OSError:
            pass
        self.queue.put(None)

    def _release_requested(self, reason):
        return self._control(self.control.RELEASE_REQUESTED, reason)

    def _pending_release(self):
        """Reason of a request to release the tunnel still queued, None if
        there is none."""
        reason = None
        while True:
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                return reason
            if item and item[0] == 'release':
                reason = item[1]

    def run(self):
        if hasattr(self.tunnel, 'on_release'):
            self.tunnel.on_release(
                lambda reason: self.queue.put(('release', reason)))
        self.context.add_callback(lambda: self.queue.put(None))
        threads = [threading.Thread(target=self._upstream, daemon=True,
                                    name=f'{self.name}-upstream'),
                   threading.Thread(target=self._downstream, daemon=True,
                                    name=f'{self.name}-downstream')]
        try:
            for thread in threads:
                thread.start()
            yield self._control(self.control.READY)
            pinged = time.monotonic()
            while True:
                try:
                    item = self.queue.get(timeout=1.0)
                except queue.Empty:
                    item = ()
                if time.monotonic() - pinged > self.PING_INTERVAL:
                    self.tunnel.ping()
                    pinged = time.monotonic()
                if item is None or not self.context.is_active():
                    break
                if not item:
                    continue
                kind, value = item
                if kind == 'data':
                    self._slots.release()
                    yield self.message(data=value)
                else:
                    yield self._release_requested(value)
            # a request queued once the socket was closed is still sent
            reason = self._pending_release()
            if reason is not None and self.context.is_active():
                yield self._release_requested(reason)
        finally:
            self._stopped.set()
            self.tunnel.close()


# relay of the NBD tunnels (the default messages of _SocketRelay)
_NbdRelay = _SocketRelay


class MtdaServicer(mtda_pb2_grpc.MtdaServiceServicer):
    """gRPC servicer that delegates every call to a mtda.server.Server
    instance.  Exceptions raised by the agent are converted to gRPC status
    codes so callers receive proper RPC errors."""

    def __init__(self, agent):
        self._agent = agent

    # ------------------------------------------------------------------
    # Agent
    # ------------------------------------------------------------------

    def AgentVersion(self, request, context):
        try:
            ver = self._agent.agent_version(session=_session(context))
            return mtda_pb2.AgentVersionResponse(version=ver or '')
        except Exception as e:
            _abort(context, e)

    def AgentInfo(self, request, context):
        try:
            info = {}
            ver = self._agent.agent_version(session=_session(context))
            if ver:
                info['version'] = ver
            info['name'] = self._agent.name or ''
            info['www_port'] = str(self._agent._www_port
                                   or CONSTS.DEFAULTS.WWW_PORT)
            return mtda_pb2.AgentInfoResponse(info=info)
        except Exception as e:
            _abort(context, e)

    def AgentStatus(self, request, context):
        try:
            components = self._agent.agent_status(session=_session(context))
            response = mtda_pb2.AgentStatusResponse()
            for c in components:
                response.components.add(
                    kind=c['kind'], name=c['name'] or '',
                    driver=c['driver'] or '', state=c['state'] or '')
            return response
        except Exception as e:
            _abort(context, e)

    def AgentSystem(self, request, context):
        try:
            info = self._agent.agent_system(session=_session(context))
            uptime = info['uptime']
            response = mtda_pb2.SystemInfo(
                hostname=info['hostname'] or '',
                machine_id=info['machine_id'] or '',
                os_release=info['os_release'],
                kernel=info['kernel'] or '',
                arch=info['arch'] or '',
                version=info['version'] or '',
                has_uptime=uptime is not None,
                uptime=uptime or 0.0,
                agent_uptime=info['agent_uptime'] or 0.0)
            for i in info['interfaces']:
                response.interfaces.add(name=i['name'], mac=i['mac'] or '',
                                        addresses=i['addresses'])
            return response
        except Exception as e:
            _abort(context, e)

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------

    def ConfigGet(self, request, context):
        try:
            loaded = self._agent.config_get(session=_session(context))
            if loaded is None:
                return mtda_pb2.ConfigResponse(loaded=False)
            read = set(loaded.read)
            return mtda_pb2.ConfigResponse(
                loaded=True, source=loaded.source,
                files=[mtda_pb2.ConfigFile(path=f, read=f in read)
                       for f in loaded.files],
                content=loaded.dump())
        except Exception as e:
            _abort(context, e)

    def ConfigSetPowerTimeout(self, request, context):
        try:
            prev = self._agent.config_set_power_timeout(
                request.timeout, session=_session(context))
            return mtda_pb2.Int32Response(value=int(prev or 0))
        except Exception as e:
            _abort(context, e)

    def ConfigSetSessionTimeout(self, request, context):
        try:
            prev = self._agent.config_set_session_timeout(
                request.timeout, session=_session(context))
            return mtda_pb2.Int32Response(value=int(prev or 0))
        except Exception as e:
            _abort(context, e)

    # ------------------------------------------------------------------
    # Console
    # ------------------------------------------------------------------

    def ConsoleClear(self, request, context):
        try:
            return _str_response(
                self._agent.console_clear(session=_session(context),
                                          name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def ConsoleDump(self, request, context):
        try:
            return _str_response(
                self._agent.console_dump(session=_session(context),
                                         name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def ConsoleFlush(self, request, context):
        try:
            return _str_response(
                self._agent.console_flush(session=_session(context),
                                          name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def ConsoleHead(self, request, context):
        try:
            return _str_response(
                self._agent.console_head(session=_session(context),
                                         name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def ConsoleLines(self, request, context):
        try:
            n = self._agent.console_lines(session=_session(context),
                                          name=_name(request))
            return mtda_pb2.ConsoleLinesResponse(lines=int(n or 0))
        except Exception as e:
            _abort(context, e)

    def ConsoleList(self, request, context):
        try:
            consoles = self._agent.console_list(session=_session(context))
            return mtda_pb2.ConsoleListResponse(consoles=[
                mtda_pb2.ConsoleInfo(name=name, driver=driver or '',
                                     default=default)
                for name, driver, default in consoles])
        except Exception as e:
            _abort(context, e)

    def ConsolePrint(self, request, context):
        try:
            return _str_response(
                self._agent.console_print(request.data,
                                          session=_session(context),
                                          name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def ConsolePrompt(self, request, context):
        try:
            new_prompt = None if request.get_only else request.new_prompt
            return _str_response(
                self._agent.console_prompt(new_prompt,
                                           session=_session(context),
                                           name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def ConsoleRun(self, request, context):
        try:
            return _str_response(
                self._agent.console_run(request.cmd,
                                        session=_session(context),
                                        name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def ConsoleSend(self, request, context):
        try:
            return _str_response(
                self._agent.console_send(request.data, request.raw,
                                         session=_session(context),
                                         name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def ConsoleTail(self, request, context):
        try:
            return _str_response(
                self._agent.console_tail(session=_session(context),
                                         name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def ConsoleWait(self, request, context):
        """Server-streaming: stream matched output lines back to the client."""
        try:
            timeout = request.timeout if request.timeout > 0 else None
            result = self._agent.console_wait(request.what, timeout,
                                              session=_session(context),
                                              name=_name(request))
            if result is not None:
                for line in str(result).splitlines():
                    yield mtda_pb2.ConsoleLineResponse(line=line)
        except Exception as e:
            _abort(context, e)

    # ------------------------------------------------------------------
    # Env
    # ------------------------------------------------------------------

    def EnvGet(self, request, context):
        try:
            return _str_response(
                self._agent.env_get(request.name, request.default or None,
                                    session=_session(context)))
        except Exception as e:
            _abort(context, e)

    def EnvSet(self, request, context):
        try:
            return _str_response(
                self._agent.env_set(request.name, request.value,
                                    session=_session(context)))
        except Exception as e:
            _abort(context, e)

    # ------------------------------------------------------------------
    # Events / console subscription
    # ------------------------------------------------------------------

    def Subscribe(self, request, context):
        """Long-lived server-streaming RPC.  Pushes console bytes (topic
        CON:<name>) and async events (topic EVT) to the client as they
        occur, limited to the requested topics (all if none were given).
        The stream stays open until the client cancels or disconnects."""
        session = _session(context)
        q = self._agent.subscribe(session, list(request.topics) or None)
        try:
            while context.is_active():
                try:
                    item = q.get(timeout=1.0)
                except queue.Empty:
                    continue
                if item is None:
                    break
                topic, data = item
                if isinstance(topic, bytes):
                    topic = topic.decode("utf-8")
                yield mtda_pb2.EventMessage(topic=topic, data=_bytes(data))
        finally:
            self._agent.unsubscribe(q)

    # ------------------------------------------------------------------
    # Keyboard
    # ------------------------------------------------------------------

    def KeyboardPress(self, request, context):
        try:
            return _str_response(
                self._agent.keyboard_press(
                    request.key, request.repeat,
                    request.ctrl, request.shift, request.alt, request.meta,
                    session=_session(context)))
        except Exception as e:
            _abort(context, e)

    def KeyboardWrite(self, request, context):
        try:
            return _str_response(
                self._agent.keyboard_write(request.what,
                                           session=_session(context)))
        except Exception as e:
            _abort(context, e)

    # ------------------------------------------------------------------
    # Mouse
    # ------------------------------------------------------------------

    def MouseMove(self, request, context):
        try:
            return _str_response(
                self._agent.mouse_move(request.x, request.y, request.buttons,
                                       session=_session(context)))
        except Exception as e:
            _abort(context, e)

    # ------------------------------------------------------------------
    # Storage
    # ------------------------------------------------------------------

    def StorageBmapDict(self, request, context):
        try:
            bmap = json.loads(request.json) if request.has_dict else None
            result = self._agent.storage_bmap_dict(bmap,
                                                   session=_session(context),
                                                   name=_name(request))
            return _bool_response(result)
        except Exception as e:
            _abort(context, e)

    def StorageClose(self, request, context):
        try:
            return _bool_response(
                self._agent.storage_close(session=_session(context),
                                          name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def StorageCommit(self, request, context):
        try:
            return _bool_response(
                self._agent.storage_commit(session=_session(context),
                                           name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def StorageCompression(self, request, context):
        try:
            # compression is transmitted as a decimal string of the IMAGE enum
            # integer value; convert it back before passing to the agent.
            comp = request.compression
            if comp:
                try:
                    comp = int(comp)
                except ValueError:
                    pass
            return _str_response(
                self._agent.storage_compression(comp,
                                                session=_session(context),
                                                name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def StorageCopy(self, request, context):
        try:
            path, size = self._agent.storage_copy(
                request.src.part or None, request.src.path,
                request.dst.part or None, request.dst.path,
                src_name=_name(request.src), owner=request.owner or None,
                group=request.group or None, perms=request.perms or None,
                session=_session(context), name=_name(request.dst))
            return mtda_pb2.StorageCopyResponse(path=path, size=size)
        except Exception as e:
            _abort(context, e)

    def StorageCopyFrom(self, request, context):
        """Server-streaming RPC: the chunks of a file of a storage, the
        first one carrying its size."""
        try:
            source = self._agent.storage_copy_from(
                request.part or None, request.path,
                session=_session(context), name=_name(request))
        except Exception as e:
            _abort(context, e)
        try:
            yield mtda_pb2.StorageCopyChunk(size=source.size, has_size=True)
            for data in source:
                if not context.is_active():
                    break
                yield mtda_pb2.StorageCopyChunk(data=data)
        except Exception as e:
            _abort(context, e)
        finally:
            source.close()

    def StorageCopyTo(self, request_iterator, context):
        """Client-streaming RPC: write a file of a storage named by the
        first chunk."""
        first = next(request_iterator, None)
        if first is None or not first.HasField('file'):
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                          'the first chunk shall name the file')

        def chunks():
            if first.data:
                yield first.data
            for req in request_iterator:
                if req.data:
                    yield req.data

        try:
            path, size = self._agent.storage_copy_to(
                first.file.part or None, first.file.path, chunks(),
                size=first.size if first.has_size else None,
                src_name=first.src_name or None,
                owner=first.owner or None, group=first.group or None,
                perms=first.perms or None, session=_session(context),
                name=_name(first.file))
            return mtda_pb2.StorageCopyResponse(path=path, size=size)
        except Exception as e:
            _abort(context, e)

    def StorageFlush(self, request, context):
        try:
            return _bool_response(
                self._agent.storage_flush(request.size,
                                          session=_session(context),
                                          name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def StorageLayout(self, request, context):
        try:
            layout = self._agent.storage_layout(session=_session(context),
                                                name=_name(request))
            return mtda_pb2.StorageLayoutResponse(
                format=layout['format'] or '',
                size=int(layout['size'] or 0),
                table=layout['table'] or '',
                fstype=layout['fstype'] or '',
                label=layout['label'] or '',
                partitions=[mtda_pb2.StoragePartition(
                    number=p['number'], size=int(p['size'] or 0),
                    fstype=p['fstype'] or '', label=p['label'] or '')
                    for p in layout['partitions']])
        except Exception as e:
            _abort(context, e)

    def StorageList(self, request, context):
        try:
            storages = self._agent.storage_list(session=_session(context),
                                                details=True)
            return mtda_pb2.StorageListResponse(storages=[
                mtda_pb2.StorageInfo(name=name, driver=driver or '',
                                     default=default, cow=cow,
                                     hotplug=hotplug, follow=follow)
                for name, driver, default, cow, hotplug, follow in storages])
        except Exception as e:
            _abort(context, e)

    def StorageMount(self, request, context):
        try:
            part = request.part if request.has_part else None
            mountpoints = self._agent.storage_mount(
                part, request.readonly, session=_session(context),
                name=_name(request))
            return mtda_pb2.StorageMountResponse(
                mountpoints=list(mountpoints or []))
        except Exception as e:
            _abort(context, e)

    def StorageNbd(self, request_iterator, context):
        """Bidirectional streaming RPC: NBD tunnel to a storage exported
        to the calling session (see NbdMessage in mtda.proto). The NBD
        traffic is relayed between the stream and the qemu-nbd serving the
        storage until either side closes; the session is kept active
        meanwhile."""
        session = _session(context)
        first = next(request_iterator, None)
        if first is None:
            return
        if first.WhichOneof('msg') != 'open':
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                          'the storage shall be opened first')
        try:
            tunnel = self._agent.storage_export(first.open.readonly,
                                                session=session,
                                                name=_name(first.open))
        except Exception as e:
            yield _nbd_control(mtda_pb2.NbdControl.ERROR, str(e))
            return
        yield from _NbdRelay(tunnel, request_iterator, context).run()

    def StorageOpen(self, request, context):
        try:
            self._agent.storage_open(request.size,
                                     session=_session(context),
                                     name=_name(request))
            return mtda_pb2.StorageOpenResponse()
        except Exception as e:
            _abort(context, e)

    def StorageRollback(self, request, context):
        try:
            return _bool_response(
                self._agent.storage_rollback(session=_session(context),
                                             name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def StorageStatus(self, request, context):
        try:
            status, writing, written = self._agent.storage_status(
                session=_session(context), name=_name(request))
            return mtda_pb2.StorageStatusResponse(
                status=str(status or ''),
                writing=bool(writing),
                written=int(written or 0))
        except Exception as e:
            _abort(context, e)

    def StorageSwap(self, request, context):
        try:
            result = self._agent.storage_swap(session=_session(context),
                                              name=_name(request))
            return mtda_pb2.StorageToggleResponse(status=str(result or ''))
        except Exception as e:
            _abort(context, e)

    def StorageToHost(self, request, context):
        try:
            return _bool_response(
                self._agent.storage_to_host(session=_session(context),
                                            name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def StorageToTarget(self, request, context):
        try:
            return _bool_response(
                self._agent.storage_to_target(session=_session(context),
                                              name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def StorageToggle(self, request, context):
        try:
            result = self._agent.storage_toggle(session=_session(context),
                                                name=_name(request))
            return mtda_pb2.StorageToggleResponse(status=str(result or ''))
        except Exception as e:
            _abort(context, e)

    def StorageUnmount(self, request, context):
        try:
            return _bool_response(
                self._agent.storage_unmount(session=_session(context),
                                            name=_name(request)))
        except Exception as e:
            _abort(context, e)

    def StorageWrite(self, request_iterator, context):
        """Client-streaming RPC: receive image chunks and push them to the
        background writer via agent.storage_write().  An empty data field
        (b'') signals end-of-transfer. The first chunk names the storage
        written to."""
        session = _session(context)
        name = None
        first = True
        ok = True
        try:
            for req in request_iterator:
                if not context.is_active():
                    ok = False
                    break
                if first:
                    name = _name(req)
                    first = False
                # Push each chunk (including the empty sentinel) to the writer
                self._agent.storage_write(req.data, session=session,
                                          name=name)
                if not req.data:
                    # sentinel received — stop iterating
                    break
        except Exception as e:
            ok = False
            _abort(context, e)
        return mtda_pb2.StorageWriteResponse(ok=ok)

    # longest wait of the end of a write between two checks of the call
    WRITE_POLL_SECONDS = 1.0
    # longest wait of the feeder of a write once it ended
    FEEDER_JOIN_SECONDS = 1.0

    def StorageWriteImage(self, request_iterator, context):
        """Bidirectional streaming RPC: write of an image to a storage (see
        StorageWriteImageRequest in mtda.proto). The storage is opened by
        the first message (open): a failure fails the call, opened is sent
        otherwise. The data received is fed to the writer by a thread
        until the end of the image, finished is sent once the write ended.
        The write lives as long as the call: it is ended (aborted if it
        was not complete) once the call ended, even while the handler or
        the feeder wait (see context.add_callback())."""
        session = _session(context)
        first = next(request_iterator, None)
        if first is None:
            return
        if first.WhichOneof('msg') != 'open':
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                          'the image shall be opened first')
        request = first.open
        name = _name(request)
        try:
            compression = CONSTS.IMAGE(request.compression)
            bmap = json.loads(request.bmap_json) if request.has_bmap else None
            write = self._agent.storage_begin_write(
                request.size, compression, bmap, session=session, name=name)
        except Exception as e:
            _abort(context, e)

        def end_write():
            return self._agent.storage_end_write(write, session=session,
                                                 name=name)

        if context.add_callback(end_write) is False:
            # the call already ended
            end_write()
            return

        errors = []

        def feed():
            """Data of the client to the writer, until the end of the
            image: the write is ended if the requests end (or fail)
            before or are not expected."""
            try:
                for req in request_iterator:
                    kind = req.WhichOneof('msg')
                    if kind == 'data':
                        write.push(req.data)
                    elif kind == 'end':
                        write.end()
                        return
                    elif kind == 'open':
                        errors.append('the image was already opened')
                        break
            except Exception:
                # the write ended (OSError of push()) or the call did
                pass
            end_write()

        feeder = threading.Thread(target=feed, daemon=True,
                                  name='storage-write-feeder')
        try:
            feeder.start()
            yield mtda_pb2.StorageWriteImageResponse(
                opened=mtda_pb2.StorageWriteOpened())
            result = None
            while result is None:
                result = write.wait(self.WRITE_POLL_SECONDS)
                if not context.is_active():
                    # cancelled: nobody to report the end to
                    return
            if errors:
                context.abort(grpc.StatusCode.INVALID_ARGUMENT, errors[0])
            ok, reason = result
            yield mtda_pb2.StorageWriteImageResponse(
                finished=mtda_pb2.StorageWriteFinished(
                    ok=bool(ok), reason=str(reason) if reason else '',
                    written=int(write.written or 0)))
        finally:
            end_write()
            if feeder.is_alive():
                feeder.join(self.FEEDER_JOIN_SECONDS)

    # ------------------------------------------------------------------
    # Target / power
    # ------------------------------------------------------------------

    def PowerList(self, request, context):
        try:
            outlets = self._agent.power_list(session=_session(context))
            return mtda_pb2.PowerListResponse(switches=[
                mtda_pb2.PowerInfo(name=name, driver=driver or '',
                                   follow=follow, status=str(status or ''))
                for name, driver, follow, status in outlets])
        except Exception as e:
            _abort(context, e)

    def PowerOff(self, request, context):
        try:
            return _bool_response(
                self._agent.power_off(request.name,
                                      session=_session(context)))
        except Exception as e:
            _abort(context, e)

    def PowerOn(self, request, context):
        try:
            return _bool_response(
                self._agent.power_on(request.name,
                                     session=_session(context)))
        except Exception as e:
            _abort(context, e)

    def PowerStatus(self, request, context):
        try:
            result = self._agent.power_status(request.name,
                                              session=_session(context))
            return mtda_pb2.TargetStatusResponse(status=str(result or ''))
        except Exception as e:
            _abort(context, e)

    def PowerToggle(self, request, context):
        try:
            result = self._agent.power_toggle(request.name,
                                              session=_session(context))
            return mtda_pb2.TargetStatusResponse(status=str(result or ''))
        except Exception as e:
            _abort(context, e)

    def TargetFirmware(self, request, context):
        try:
            mode = None if request.get_only else request.mode
            return _str_response(
                self._agent.target_firmware(mode, session=_session(context)))
        except Exception as e:
            _abort(context, e)

    def TargetLock(self, request, context):
        try:
            duration = request.duration or None
            reason = getattr(request, 'reason', '') or None
            return _bool_response(
                self._agent.target_lock(duration=duration,
                                        reason=reason,
                                        force=request.force,
                                        session=_session(context)))
        except Exception as e:
            _abort(context, e)

    def TargetLocked(self, request, context):
        try:
            return _bool_response(
                self._agent.target_locked(session=_session(context)))
        except Exception as e:
            _abort(context, e)

    def TargetOff(self, request, context):
        try:
            return _bool_response(
                self._agent.target_off(session=_session(context)))
        except Exception as e:
            _abort(context, e)

    def TargetOn(self, request, context):
        try:
            return _bool_response(
                self._agent.target_on(session=_session(context)))
        except Exception as e:
            _abort(context, e)

    def TargetOwner(self, request, context):
        try:
            owner, remaining, reason, mine = self._agent.target_lock_info(
                session=_session(context))
            return mtda_pb2.TargetOwnerResponse(
                has_owner=bool(owner),
                owner=owner or '',
                remaining=remaining,
                reason=reason or '',
                mine=mine)
        except Exception as e:
            _abort(context, e)

    def TargetStatus(self, request, context):
        try:
            result = self._agent.target_status(session=_session(context))
            owner, remaining, reason = self._agent.target_owner_info(
                session=_session(context))
            return mtda_pb2.TargetStatusResponse(
                status=str(result or ''),
                owner=owner or '',
                remaining=remaining,
                reason=reason or '')
        except Exception as e:
            _abort(context, e)

    def TargetToggle(self, request, context):
        try:
            result = self._agent.target_toggle(session=_session(context))
            return mtda_pb2.TargetStatusResponse(status=str(result or ''))
        except Exception as e:
            _abort(context, e)

    def TargetUnlock(self, request, context):
        try:
            return _bool_response(
                self._agent.target_unlock(session=_session(context)))
        except Exception as e:
            _abort(context, e)

    def TargetUptime(self, request, context):
        try:
            result = self._agent.target_uptime(session=_session(context))
            return mtda_pb2.TargetUptimeResponse(uptime=float(result or 0))
        except Exception as e:
            _abort(context, e)

    def ToggleTimestamps(self, request, context):
        try:
            return _bool_response(
                self._agent.toggle_timestamps(session=_session(context),
                                              name=_name(request)))
        except Exception as e:
            _abort(context, e)

    # ------------------------------------------------------------------
    # Video
    # ------------------------------------------------------------------

    def VideoFormat(self, request, context):
        try:
            result = self._agent.video_format(session=_session(context))
            if result is None:
                return mtda_pb2.VideoFormatResponse(has_value=False, value='')
            return mtda_pb2.VideoFormatResponse(has_value=True,
                                                value=str(result))
        except Exception as e:
            _abort(context, e)

    def VideoUrl(self, request, context):
        try:
            opts = request.opts if request.has_opts else None
            return _str_response(
                self._agent.video_url(request.host, opts,
                                      session=_session(context)))
        except Exception as e:
            _abort(context, e)

    def VideoSnapshot(self, request, context):
        try:
            data, content_type = self._agent.video_snapshot(
                session=_session(context))
            if data is None:
                context.abort(grpc.StatusCode.NOT_FOUND,
                              "snapshot not available")
                return
            offset = 0
            first = True
            while offset < len(data):
                chunk = data[offset:offset + VIDEO.SNAPSHOT_CHUNK_SIZE]
                ct = content_type if first else ""
                first = False
                yield mtda_pb2.VideoSnapshotChunk(
                    data=_bytes(chunk), content_type=ct)
                offset += VIDEO.SNAPSHOT_CHUNK_SIZE
        except Exception as e:
            _abort(context, e)

    def VideoTunnel(self, request_iterator, context):
        """Bidirectional streaming RPC: RFB (VNC) tunnel to the video of
        the target (see VideoTunnelMessage in mtda.proto). The RFB traffic
        is relayed between the stream and the video driver until either
        side closes; the session is kept active meanwhile."""
        session = _session(context)
        first = next(request_iterator, None)
        if first is None:
            return
        if first.WhichOneof('msg') != 'open':
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                          'the video shall be opened first')
        try:
            tunnel = self._agent.video_tunnel(session=session)
        except Exception as e:
            yield mtda_pb2.VideoTunnelMessage(control=mtda_pb2.VideoControl(
                type=mtda_pb2.VideoControl.ERROR, message=str(e)))
            return
        yield from _SocketRelay(tunnel, request_iterator, context,
                                message=mtda_pb2.VideoTunnelMessage,
                                control=mtda_pb2.VideoControl,
                                name='video').run()


def create_server(agent):
    """gRPC server (not started) serving the agent on its control port:
    its pool has [remote] workers threads and it uses the keepalive
    settings of the clients (see mtda.tls)."""
    from mtda.grpc.gate import GateInterceptor
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=agent.grpc_workers)
    server = grpc.server(executor,
                         options=mtda.tls.server_options(),
                         interceptors=[GateInterceptor(agent)])
    mtda_pb2_grpc.add_MtdaServiceServicer_to_server(MtdaServicer(agent),
                                                    server)
    addr = f'{agent.security_bind}:{agent.ctrlport}'
    credentials = mtda.tls.build_server_credentials(agent)
    if credentials is not None:
        server.add_secure_port(addr, credentials)
    else:
        server.add_insecure_port(addr)
    return server
