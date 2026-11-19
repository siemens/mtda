# ---------------------------------------------------------------------------
# NBD access to the medium of shared storages (qemu-nbd)
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import json
import os
import signal
import socket
import subprocess
import threading
import time

# Local imports
import mtda.constants as CONSTS
from mtda import blockdev

# serializes the allocation of the NBD devices of the agent
_lock = threading.Lock()


def state_dir():
    """Directory recording the NBD devices and exports of the agent (so
    those left behind by an agent that did not stop properly are released
    when it starts again, see cleanup())."""
    return os.path.join(CONSTS.STORAGE.RUN_DIR, 'nbd')


def _record(name, state):
    """Record state as name (best effort)."""
    try:
        os.makedirs(state_dir(), mode=0o700, exist_ok=True)
        path = os.path.join(state_dir(), f'{name}.json')
        with open(f'{path}.tmp', 'w') as f:
            json.dump(dict(state, pid=os.getpid()), f)
        os.replace(f'{path}.tmp', path)
    except OSError:
        pass


def _forget(name):
    try:
        os.unlink(os.path.join(state_dir(), f'{name}.json'))
    except OSError:
        pass


def _is_qemu_nbd(pid):
    try:
        with open(f'/proc/{pid}/cmdline', 'rb') as f:
            cmd = f.read().split(b'\0')
    except OSError:
        return False
    return bool(cmd) and os.path.basename(cmd[0]) == b'qemu-nbd'


def _stop_process(pid, timeout=5):
    try:
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            os.kill(pid, 0)
            time.sleep(0.1)
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def cleanup():
    """Release the NBD devices and exports recorded by a previous instance
    of the agent: unmount the file systems of the devices, disconnect them
    and stop the qemu-nbd serving the exports (they would keep the media
    locked). Returns what was released."""
    try:
        names = sorted(os.listdir(state_dir()))
    except OSError:
        return []
    result = []
    for name in names:
        if not name.endswith('.json'):
            continue
        path = os.path.join(state_dir(), name)
        try:
            with open(path) as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
        if state.get('pid') == os.getpid():
            continue
        device = state.get('device')
        if device:
            for mountpoint in blockdev.mounts_of(device):
                blockdev.umount_safely(mountpoint, remove=False)
            subprocess.run(['qemu-nbd', '--disconnect', device],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            result.append(device)
        server = state.get('server')
        if server and _is_qemu_nbd(server):
            _stop_process(server)
            result.append(f'qemu-nbd ({server})')
        for leftover in (state.get('socket'), path):
            try:
                if leftover:
                    os.unlink(leftover)
            except OSError:
                pass
    return result


class NbdAttachment:
    """Medium connected to a NBD device of the agent with qemu-nbd -c to
    be written, inspected or mounted on the agent: the kernel sees its
    partitions (/dev/nbd<X>p<N>) whatever the format of the medium."""

    def __init__(self, medium, readonly=None):
        self.medium = medium
        self.readonly = medium.readonly if readonly is None else readonly
        self.device = None

    def attach(self, timeout=10):
        """Connect the medium to a free NBD device, returns its path."""
        if self.device is not None:
            return self.device
        blockdev.load_nbd_module()
        error = 'no NBD device found'
        with _lock:
            for name in blockdev.nbd_devices():
                if blockdev.nbd_in_use(name):
                    continue
                device = f'/dev/{name}'
                cmd = ['qemu-nbd', '--connect', device,
                       '--format', self.medium.format]
                if self.readonly:
                    cmd.append('--read-only')
                cmd.append(self.medium.path)
                result = subprocess.run(cmd, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True)
                if result.returncode == 0:
                    self.device = device
                    break
                error = result.stderr.strip() or 'qemu-nbd failed'
            else:
                raise RuntimeError(f'could not attach {self.medium.path}: '
                                   f'{error}')
            _record(name, {'device': device, 'medium': self.medium.path})

        if not blockdev.wait_for_nbd(device, timeout):
            self.detach()
            raise RuntimeError(f'could not attach {self.medium.path}: '
                               f'{device} was not connected')
        return device

    def layout(self):
        """Partitions and file systems of the medium."""
        if self.device is None:
            raise RuntimeError('medium not attached')
        return blockdev.inspect(self.device)

    def flush(self):
        """Write cached data to the medium."""
        if self.device is not None:
            blockdev.flush(self.device)

    def detach(self):
        """Disconnect the NBD device (data is flushed first), returns
        whether it was disconnected."""
        if self.device is None:
            return True
        self.flush()
        result = subprocess.run(['qemu-nbd', '--disconnect', self.device],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL).returncode == 0
        if result:
            _forget(os.path.basename(self.device))
            self.device = None
        return result

    def __enter__(self):
        self.attach()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.detach()


class NbdExport:
    """Medium served by qemu-nbd on a UNIX socket of the agent for a
    single client (the NBD tunnel of a client): qemu-nbd exits once the
    client disconnects."""

    def __init__(self, medium, path, readonly=None):
        self.medium = medium
        self.path = path
        self.readonly = medium.readonly if readonly is None else readonly
        self._proc = None

    @property
    def running(self):
        return self._proc is not None and self._proc.poll() is None

    def start(self, timeout=10):
        """Start qemu-nbd, returns once it listens on the socket."""
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        if os.path.exists(self.path):
            os.unlink(self.path)
        cmd = ['qemu-nbd', '--socket', self.path,
               '--format', self.medium.format, '--shared=1']
        if self.readonly:
            cmd.append('--read-only')
        cmd.append(self.medium.path)
        self._proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL,
                                      stderr=subprocess.PIPE, text=True)
        _record(self._record_name, {'server': self._proc.pid,
                                    'socket': self.path,
                                    'medium': self.medium.path})
        deadline = time.monotonic() + timeout
        while not os.path.exists(self.path):
            if self._proc.poll() is not None:
                error = self._proc.stderr.read().strip()
                self._proc = None
                _forget(self._record_name)
                raise RuntimeError(f'could not export {self.medium.path}: '
                                   f'{error or "qemu-nbd failed"}')
            if time.monotonic() > deadline:
                self.stop()
                raise RuntimeError(f'could not export {self.medium.path}: '
                                   'qemu-nbd did not start')
            time.sleep(0.05)

    @property
    def _record_name(self):
        return 'export-' + os.path.splitext(os.path.basename(self.path))[0]

    def connect(self, timeout=5):
        """Connect to qemu-nbd (once: it serves a single client)."""
        deadline = time.monotonic() + timeout
        while True:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(self.path)
                return sock
            except (ConnectionRefusedError, FileNotFoundError):
                sock.close()
                if not self.running or time.monotonic() > deadline:
                    raise RuntimeError('could not connect to qemu-nbd')
                time.sleep(0.05)

    def stop(self, timeout=5):
        """Stop qemu-nbd (once it flushed its writes, killed if it does
        not exit in time)."""
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if proc.stderr is not None:
                proc.stderr.close()
            _forget(self._record_name)
        try:
            os.unlink(self.path)
        except OSError:
            pass
