# ---------------------------------------------------------------------------
# Tunnels of the MTDA client (storage mount, video view)
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------
#
# A storage exported by the agent is connected to a NBD device of the
# client through the StorageNbd stream of the gRPC connection to the agent:
# the kernel NBD client (nbd-client) connects to a local UNIX socket whose
# traffic is relayed over the stream (no other port of the agent is used).
# The video of the target is likewise shown by VNC viewers connecting to a
# local TCP port, each connection being relayed over a VideoTunnel stream.

# System imports
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

# Local imports
from mtda import blockdev
from mtda.grpc import mtda_pb2
from mtda.session_id import to_wire

# runtime files of the tunnels (sockets, state of the mounts, logs)
RUN_DIR = '/run/mtda'
# default mount points of the storages
MEDIA_DIR = '/media/mtda'
# largest data message
CHUNK_SIZE = 1024 * 1024
# largest number of data messages waiting to be sent to the agent
QUEUE_SIZE = 64
# seconds given to a tunnel to stop
STOP_TIMEOUT = 30
# seconds a busy file system is retried before being unmounted lazily
BUSY_TIMEOUT = 10


def _safe(name):
    """name usable in a file name."""
    return re.sub(r'[^A-Za-z0-9._-]', '_', str(name)) or '_'


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class StreamTunnel:
    """Client end of a tunnel relaying the traffic of a socket over a
    bidirectional stream of the gRPC connection to the agent (messages of
    the message class, with open, data and control fields). on_release
    (reason) is called (from the thread relaying the traffic: it shall not
    block) when the agent asks for the tunnel to be released (before it
    closes it). closed is set once the tunnel was closed."""

    # stream messages
    message = None
    control = None
    # what the tunnel is called in messages
    what = 'tunnel'

    def __init__(self, stub, session):
        self._stub = stub
        self._session = to_wire(session)
        self.on_release = None
        self.closed = threading.Event()
        self._requests = queue.Queue()
        self._slots = threading.Semaphore(QUEUE_SIZE)
        self._closing = threading.Event()
        self._responses = None
        self._conn = None

    def _call(self, requests, metadata):
        """Start the stream of the tunnel, returns its responses."""
        raise NotImplementedError()

    def _request_iter(self):
        while True:
            msg = self._requests.get()
            if msg is None:
                return
            if msg.WhichOneof('msg') == 'data':
                self._slots.release()
            yield msg

    def _start(self, open_msg, error):
        """Start the stream with open_msg and wait for the agent to be
        ready: RuntimeError is raised with the error it reported (error if
        none)."""
        meta = (('mtda-session', self._session),) if self._session else ()
        self._requests.put(open_msg)
        self._responses = self._call(self._request_iter(), meta)
        first = next(self._responses, None)
        if (first is None or first.WhichOneof('msg') != 'control' or
                first.control.type != self.control.READY):
            self.close()
            message = first.control.message if first is not None else ''
            raise RuntimeError(message or error)

    def _upstream(self, conn):
        """Socket to agent: the end of the connection ends the stream."""
        try:
            while True:
                data = conn.recv(CHUNK_SIZE)
                if not data:
                    break
                while not self._slots.acquire(timeout=0.5):
                    if self._closing.is_set():
                        return
                self._requests.put(self.message(data=data))
        except OSError:
            pass
        self._requests.put(None)

    def _relay(self, conn):
        """Relay the traffic of conn, until the agent closes the stream."""
        self._conn = conn
        threading.Thread(target=self._upstream, args=(conn,), daemon=True,
                         name=f'{self.what}-upstream').start()
        try:
            for msg in self._responses:
                kind = msg.WhichOneof('msg')
                if kind == 'data':
                    conn.sendall(msg.data)
                elif (kind == 'control' and msg.control.type ==
                        self.control.RELEASE_REQUESTED):
                    if self.on_release is not None:
                        self.on_release(msg.control.message)
        except Exception:
            pass
        finally:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
            self._requests.put(None)
            self.closed.set()

    def _close_resources(self):
        """Release the resources of the tunnel when it is closed."""

    def close(self):
        """Close the tunnel."""
        self._closing.set()
        self._requests.put(None)
        if self._responses is not None:
            self._responses.cancel()
        self._close_resources()
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
        if self._conn is None:
            self.closed.set()


class NbdTunnel(StreamTunnel):
    """Client end of the NBD tunnel of a storage: the storage is exported by
    the agent (StorageNbd RPC) and served on the UNIX socket at path to a
    single connection (the kernel NBD client: the socket is removed once
    it connected, reconnections are not supported), its traffic being
    relayed over the stream. on_release(reason) is called (from the thread
    relaying the traffic: it shall not block) when the agent asks for the
    storage to be released: before it stops, when the storage is released
    by a session (by force or not) or when the session went inactive. It
    is asked before the export is stopped, even when it is stopped at once
    (the reason may then be followed by the end of the tunnel). Power
    operations and swaps of the storage never end the export: they are
    refused while it is exported. closed is set once the tunnel was
    closed."""

    message = mtda_pb2.NbdMessage
    control = mtda_pb2.NbdControl
    what = 'nbd-tunnel'

    def __init__(self, stub, session, path, name=None, readonly=False):
        super().__init__(stub, session)
        self.path = path
        self.name = name
        self.readonly = readonly
        self._listener = None

    def _call(self, requests, metadata):
        return self._stub.StorageNbd(requests, metadata=metadata)

    def open(self):
        """Have the agent export the storage and listen on the socket."""
        self._start(mtda_pb2.NbdMessage(open=mtda_pb2.NbdOpen(
            name=self.name or '', readonly=self.readonly)),
            'the storage could not be exported')

        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        if os.path.exists(self.path):
            os.unlink(self.path)
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(self.path)
        os.chmod(self.path, 0o600)
        self._listener.listen(1)
        threading.Thread(target=self._accept, daemon=True,
                         name='nbd-tunnel').start()

    def _stop_listening(self):
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()
            try:
                os.unlink(self.path)
            except OSError:
                pass

    def _accept(self):
        """Relay the traffic of the NBD client once it connected."""
        try:
            conn, _ = self._listener.accept()
        except (OSError, AttributeError):
            self.closed.set()
            return
        # the NBD session may not be resumed: later connections are refused
        self._stop_listening()
        self._relay(conn)

    def _close_resources(self):
        self._stop_listening()


class VideoStreamTunnel(StreamTunnel):
    """Client end of a RFB (VNC) tunnel to the video of the target
    (VideoTunnel RPC): the traffic of a single connection (a VNC viewer)
    is relayed over the stream (see serve())."""

    message = mtda_pb2.VideoTunnelMessage
    control = mtda_pb2.VideoControl
    what = 'video-tunnel'

    def _call(self, requests, metadata):
        return self._stub.VideoTunnel(requests, metadata=metadata)

    def open(self):
        """Have the agent connect to the video."""
        self._start(mtda_pb2.VideoTunnelMessage(open=mtda_pb2.VideoOpen()),
                    'the video could not be opened')

    def serve(self, conn):
        """Relay the traffic of conn until either side closes."""
        self._relay(conn)


class LocalVideoProxy:
    """Local TCP listener for VNC viewers (mtda-cli video view): each
    connection is relayed to the video of the agent through a
    VideoStreamTunnel of its own. A proxy serving in the background is
    described by a state file while it is active, so it may be found again
    to be stopped (see stop_proxy())."""

    def __init__(self, client, agent, host='127.0.0.1', port=0):
        self.client = client
        self.agent = agent
        self.host = host
        self.port = port
        self.reason = None
        self._listener = None
        self._tunnels = set()
        self._lock = threading.Lock()
        self._stopped = threading.Event()

    @staticmethod
    def run_dir(agent):
        """Runtime files of the proxies of agent: below /run/mtda for root,
        below $XDG_RUNTIME_DIR (or /tmp/mtda-<uid>) for other users."""
        if os.geteuid() == 0:
            base = RUN_DIR
        else:
            runtime = os.environ.get('XDG_RUNTIME_DIR')
            if runtime:
                base = os.path.join(runtime, 'mtda')
            else:
                base = os.path.join('/tmp', f'mtda-{os.getuid()}')
        return os.path.join(base, _safe(agent))

    @staticmethod
    def state_file(agent):
        return os.path.join(LocalVideoProxy.run_dir(agent), 'video.json')

    @staticmethod
    def log_file(agent):
        return os.path.join(LocalVideoProxy.run_dir(agent), 'video.log')

    @staticmethod
    def load(agent):
        """State of the background proxy of agent, None if there is none."""
        try:
            with open(LocalVideoProxy.state_file(agent)) as f:
                state = json.load(f)
        except (OSError, ValueError):
            return None
        if not _alive(state.get('pid', 0)):
            LocalVideoProxy._remove_state(agent)
            return None
        return state

    @property
    def address(self):
        return f'{self.host}:{self.port}'

    def save(self):
        """Describe the proxy in its state file."""
        state = {
            'pid': os.getpid(),
            'agent': self.agent,
            'host': self.host,
            'port': self.port,
        }
        path = self.state_file(self.agent)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = f'{path}.tmp'
        with open(tmp, 'w') as f:
            json.dump(state, f)
        os.replace(tmp, path)

    @staticmethod
    def _remove_state(agent):
        try:
            os.unlink(LocalVideoProxy.state_file(agent))
        except OSError:
            pass

    def start(self):
        """Listen for VNC viewers, returns the address of the proxy."""
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((self.host, self.port))
            listener.listen(8)
        except OSError:
            listener.close()
            raise
        self._listener = listener
        self.port = listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True,
                         name='video-proxy').start()
        return self.address

    def _accept(self):
        while not self._stopped.is_set():
            try:
                conn, _ = self._listener.accept()
            except (OSError, AttributeError):
                break
            threading.Thread(target=self._serve, args=(conn,), daemon=True,
                             name='video-proxy-conn').start()
        self.release('proxy closed')

    def _serve(self, conn):
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            tunnel = self.client.video_tunnel()
        except Exception as e:
            reason = e.details() if hasattr(e, 'details') else str(e)
            print(f'video of {self.agent} could not be opened: {reason}',
                  file=sys.stderr)
            conn.close()
            return
        with self._lock:
            if self._stopped.is_set():
                tunnel.close()
                conn.close()
                return
            self._tunnels.add(tunnel)
        try:
            tunnel.serve(conn)
        finally:
            with self._lock:
                self._tunnels.discard(tunnel)
            tunnel.close()

    def release(self, reason):
        """Stop serving (wait() returns)."""
        if self.reason is None:
            self.reason = reason
        self._stopped.set()

    def wait(self, timeout=None):
        """Serve until release() is called (e.g. from a signal handler),
        returns whether it was."""
        if timeout is not None:
            return self._stopped.wait(timeout)
        while not self._stopped.wait(1):
            pass
        return True

    def close(self):
        """Stop listening and close the tunnels."""
        self.release('proxy closed')
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            listener.close()
        with self._lock:
            tunnels = list(self._tunnels)
            self._tunnels.clear()
        for tunnel in tunnels:
            tunnel.close()
        state = self.load(self.agent)
        if state is not None and state.get('pid') == os.getpid():
            self._remove_state(self.agent)

    @staticmethod
    def stop_proxy(agent, timeout=STOP_TIMEOUT):
        """Stop the background proxy of agent, returns False if there is
        none."""
        state = LocalVideoProxy.load(agent)
        if state is None:
            return False
        pid = state.get('pid', 0)
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + timeout
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)
        LocalVideoProxy._remove_state(agent)
        return True


class LocalMount:
    """A storage of the agent mounted on this machine (storage mount
    --local): the storage exported by the agent is connected to a NBD
    device through a NbdTunnel and its file systems (or the part
    partition) are mounted on mountpoint (below /media/mtda/<agent>/
    <storage> by default). The mount is described by a state file in
    /run/mtda/<agent> while it is active, so it may be found again to
    be unmounted (see unmount())."""

    def __init__(self, client, agent, storage, part=None, mountpoint=None,
                 readonly=False, mount=True, owner=None):
        self.client = client
        self.agent = agent
        self.storage = storage
        self.part = part
        self.mountpoint = mountpoint
        self.readonly = readonly
        self.mount = mount
        self.owner = owner
        self.device = None
        self.layout = None
        self.mountpoints = []
        self.reason = None
        self.tunnel = None
        self._ownership = {}
        self.mounts = blockdev.Mounts(
            os.path.join(MEDIA_DIR, _safe(agent), _safe(storage)))
        self._release = threading.Event()

    @staticmethod
    def run_dir(agent):
        return os.path.join(RUN_DIR, _safe(agent))

    @staticmethod
    def state_file(agent, storage):
        return os.path.join(LocalMount.run_dir(agent),
                            f'{_safe(storage)}.json')

    @staticmethod
    def log_file(agent, storage):
        return os.path.join(LocalMount.run_dir(agent),
                            f'{_safe(storage)}.log')

    @property
    def socket_path(self):
        return os.path.join(self.run_dir(self.agent),
                            f'nbd-{_safe(self.storage)}.sock')

    @staticmethod
    def check_requirements():
        """Raise RuntimeError if storages may not be mounted locally."""
        if not sys.platform.startswith('linux'):
            raise RuntimeError('local mounts are only supported on Linux')
        if os.geteuid() != 0:
            raise RuntimeError('local mounts require root privileges (use '
                               'sudo)')
        if shutil.which('nbd-client') is None:
            raise RuntimeError('nbd-client not found (install it)')

    @staticmethod
    def load(agent, storage):
        """State of the local mount of storage, None if there is none."""
        try:
            with open(LocalMount.state_file(agent, storage)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _save(self):
        state = {
            'pid': os.getpid(),
            'mode': 'mount' if self.mount else 'connect',
            'agent': self.agent,
            'storage': self.storage,
            'device': self.device,
            'mountpoints': self.mountpoints,
            'ownership': self._ownership,
            'socket': self.socket_path,
            'readonly': self.readonly,
        }
        path = self.state_file(self.agent, self.storage)
        tmp = f'{path}.tmp'
        with open(tmp, 'w') as f:
            json.dump(state, f)
        os.replace(tmp, path)

    def _remove_state(self):
        try:
            os.unlink(self.state_file(self.agent, self.storage))
        except OSError:
            pass

    def _connect(self):
        """Connect a NBD device to the tunnel, returns its path."""
        device = blockdev.free_nbd_device()
        if device is None:
            raise RuntimeError('no free NBD device')
        cmd = ['nbd-client', '-unix', self.socket_path, device]
        result = subprocess.run(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                timeout=60)
        if result.returncode != 0:
            raise RuntimeError('nbd-client failed: '
                               f'{result.stderr.strip()}')
        if not blockdev.wait_for_nbd(device):
            subprocess.run(['nbd-client', '-d', device],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            raise RuntimeError(f'{device} was not connected')
        return device

    def start(self):
        """Mount the storage, returns the mount points."""
        state = self.load(self.agent, self.storage)
        if state is not None:
            mode = state.get('mode', 'mount')
            verb = 'connected' if mode == 'connect' else 'mounted'
            if _alive(state.get('pid', 0)):
                raise RuntimeError(f"storage '{self.storage}' is already "
                                   f"{verb} from {self.agent} (see "
                                   f"{state.get('device')})")
            print(f"cleaning up the previous {mode} of '{self.storage}' "
                  f"from {self.agent} (its process did not stop properly)",
                  file=sys.stderr)
            self.unmount(self.agent, self.storage)
        uid = (blockdev.resolve_user(self.owner)
               if self.owner is not None else None)
        os.makedirs(self.run_dir(self.agent), mode=0o700, exist_ok=True)
        blockdev.load_nbd_module()

        self.tunnel = self.client.storage_tunnel(
            self.socket_path, name=self.storage, readonly=self.readonly)
        self.tunnel.on_release = self._on_release
        try:
            self.device = self._connect()
            self.layout = blockdev.inspect(self.device)
            if uid is not None:
                self._ownership = blockdev.set_owner(
                    self.device, self.layout, uid)
            if self.mount:
                try:
                    self.mountpoints = self.mounts.mount(
                        self.device, self.layout, self.part, self.readonly,
                        self.mountpoint)
                except RuntimeError:
                    # the NBD device may still be used without file system
                    if self.part is not None:
                        raise
            self._save()
        except BaseException:
            self.stop()
            raise
        return self.mountpoints

    def _on_release(self, reason):
        # the reason given by the agent is reported rather than the end of
        # the tunnel that may follow
        self.reason = reason or 'requested by the agent'
        self._release.set()

    def release(self, reason):
        """Stop serving (wait() returns)."""
        self._on_release(reason)

    def wait(self):
        """Serve until the agent asks for the storage to be released, the
        tunnel closes or release() is called (e.g. from a signal handler),
        then unmount the storage."""
        while not self._release.is_set() and not self.tunnel.closed.is_set():
            self._release.wait(1)
        if self.reason is None and self.tunnel.closed.is_set():
            self.reason = 'connection to the agent lost'
        self.stop()

    @staticmethod
    def _warn_busy(busy):
        if busy:
            print(f'warning: {", ".join(busy)} busy (see fuser -m), '
                  'unmounted lazily: data written to it from now on is lost',
                  file=sys.stderr)

    def stop(self):
        """Unmount the storage and disconnect its NBD device (the agent
        then ends the export)."""
        self._warn_busy(self.mounts.release(BUSY_TIMEOUT))
        if self._ownership:
            blockdev.restore_owner(self._ownership)
        disconnected = False
        if self.device is not None:
            device = self.device
            blockdev.flush(device)
            subprocess.run(['nbd-client', '-d', device],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            if self._ownership:
                blockdev.restore_owner(self._ownership)
            self._ownership = {}
            self.device = None
            disconnected = True
        if self.tunnel is not None:
            # the agent closes the tunnel once the NBD device disconnected
            if disconnected:
                self.tunnel.closed.wait(STOP_TIMEOUT)
            self.tunnel.close()
        self._remove_state()

    @staticmethod
    def unmount(agent, storage, force=False, timeout=STOP_TIMEOUT):
        """Unmount the local mount of storage: the process serving it is
        asked to stop (killed if force or it does not stop in time) and
        what it left behind is cleaned up. Returns False if storage is not
        mounted locally."""
        state = LocalMount.load(agent, storage)
        if state is None:
            return False
        pid = state.get('pid', 0)
        if pid and _alive(pid) and not force:
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + timeout
            while _alive(pid) and time.monotonic() < deadline:
                time.sleep(0.2)
            if _alive(pid):
                verb = ('disconnected' if state.get('mode') == 'connect'
                        else 'unmounted')
                raise RuntimeError(f"storage '{storage}' could not be "
                                   f"{verb}, use --force")
        elif pid and _alive(pid):
            os.kill(pid, signal.SIGKILL)

        # what a process that was killed left behind
        busy = [mountpoint for mountpoint in
                sorted(state.get('mountpoints') or [], reverse=True)
                if blockdev.umount_safely(mountpoint, BUSY_TIMEOUT,
                                          remove=False)]
        LocalMount._warn_busy(busy)
        ownership = state.get('ownership')
        if ownership:
            blockdev.restore_owner(ownership)
        device = state.get('device')
        if device and blockdev.nbd_in_use(os.path.basename(device)):
            subprocess.run(['nbd-client', '-d', device],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            if ownership:
                blockdev.restore_owner(ownership)
        for path in (state.get('socket'),
                     LocalMount.state_file(agent, storage)):
            try:
                if path:
                    os.unlink(path)
            except OSError:
                pass
        return True
