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
import re
import socket
import threading
import time
import urllib.parse

import grpc

from mtda.constants import VIDEO
import mtda.constants as CONSTS
from mtda.grpc import mtda_pb2
from mtda.grpc import mtda_pb2_grpc
from mtda.state import Busy, Denied
import mtda.tls


# Security posture applied when extracting the caller's session identity.
# Configured once from the agent's [security] settings when the servicer is
# constructed (see MtdaServicer.__init__ / Server.load_security_config).
_trust_proxy_identity = False
_identity_header = CONSTS.SECURITY.IDENTITY_HEADER

# Matches the CN= component of the Subject DN in Traefik's
# passTLSClientCert "info" header, e.g. Subject="CN=my-client,O=Example".
_CN_RE = re.compile(r'CN=([^,;"]+)')


def configure_security(trust_proxy_identity, identity_header=None):
    """Apply the [security] settings from the agent configuration. Must be
    called before any RPC is handled (done from MtdaServicer.__init__)."""
    global _trust_proxy_identity, _identity_header
    _trust_proxy_identity = bool(trust_proxy_identity)
    _identity_header = identity_header or CONSTS.SECURITY.IDENTITY_HEADER


def _proxy_identity(context):
    """Extract a verified client identity from the reverse proxy's
    TLS-client-cert header, if present. Returns None if the header is
    missing or does not carry a recognizable Subject CN.

    Traefik's passTLSClientCert middleware percent-encodes this header's
    value (e.g. "CN%3Dchristophe" for "CN=christophe"), so it must be
    URL-decoded before the Subject CN can be matched - otherwise this
    always (silently) fails to find a CN and trust_proxy_identity falls
    through to treating every caller as anonymous."""
    header = _identity_header.lower()
    for key, value in context.invocation_metadata():
        if key == header:
            value = urllib.parse.unquote(value)
            match = _CN_RE.search(value)
            if match:
                return f"cert:{match.group(1)}"
    return None


def _session(context):
    """Return the session identity to use for this call.

    When trust_proxy_identity is enabled, the name is derived from the
    verified TLS client certificate and combined with the client-supplied
    token. Otherwise, the caller-provided "mtda-session" metadata value is used."""
    raw = None
    if hasattr(context, 'invocation_metadata'):
        for key, value in context.invocation_metadata():
            if key == 'mtda-session':
                raw = value
                break
    if raw is None:
        return None
    if _trust_proxy_identity:
        proxy_name = _proxy_identity(context) or "anonymous"
        token = raw.split('#', 1)[1] if '#' in raw else 'default'
        return f"{proxy_name}#{token}"
    return raw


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
    from mtda.access import LockDenied
    if isinstance(e, LockDenied):
        code = grpc.StatusCode.PERMISSION_DENIED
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

    The agent asks the client to release the tunnel (RELEASE_REQUESTED,
    with the reason) before it closes a tunnel the client did not close
    itself (agent stopping, release of the storage, inactive session):
    a request queued before the tunnel was closed is sent before the
    stream ends, so the client reports the reason rather than a lost
    connection."""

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
        configure_security(
            getattr(agent, 'trust_proxy_identity', False),
            getattr(agent, 'identity_header', None))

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
        if _trust_proxy_identity and session is None:
            context.abort(grpc.StatusCode.UNAUTHENTICATED,
                          "a verified client identity is required")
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
            storages = self._agent.storage_list(session=_session(context))
            return mtda_pb2.StorageListResponse(storages=[
                mtda_pb2.StorageInfo(name=name, driver=driver or '',
                                     default=default)
                for name, driver, default in storages])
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
        if _trust_proxy_identity and session is None:
            context.abort(grpc.StatusCode.UNAUTHENTICATED,
                          "a verified client identity is required")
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

    def StorageRelease(self, request, context):
        try:
            return _bool_response(
                self._agent.storage_release(request.force,
                                            session=_session(context),
                                            name=_name(request)))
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
            owner, remaining, reason = self._agent.target_owner_info(
                session=_session(context))
            return mtda_pb2.TargetOwnerResponse(
                has_owner=bool(owner),
                owner=owner or '',
                remaining=remaining,
                reason=reason or '')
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
        if _trust_proxy_identity and session is None:
            context.abort(grpc.StatusCode.UNAUTHENTICATED,
                          "a verified client identity is required")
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
