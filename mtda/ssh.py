# ---------------------------------------------------------------------------
# SSH tunnels of the MTDA client
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------
#
# The client may reach the agent through a local port forwarded by the
# OpenSSH client (ssh -L), run so that the configuration of the user
# (~/.ssh/config, ssh-agent, askpass...) is fully honoured.
#
# The tunnel is set up with "ssh -f": the command only returns once the SSH
# connection is established (authentication included) and the local port
# forwarded, ssh going to the background; it fails (exit status 255, with
# the reason on stderr) otherwise. The ssh running in the background is
# controlled through a control socket of its own (ssh -O check / exit).

# System imports
import atexit
import os
import pwd
import re
import shutil
import socket
import subprocess
import tempfile
import time

# Local imports
import mtda.constants as CONSTS

# ssh errors telling that the local port could not be bound
PORT_IN_USE = re.compile(r'Address already in use|cannot listen', re.IGNORECASE)
# lines of the output of ssh reported in errors
TAIL_LINES = 5


class SshError(Exception):
    """The SSH tunnel could not be set up."""


class _PortInUse(SshError):
    """ssh could not bind the local port: retried with another one."""


def _free_port():
    """Local port free when called (it may be taken again before used)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((CONSTS.SSH.LOOPBACK, 0))
        return sock.getsockname()[1]


def _invoking_user():
    """Popen() arguments running ssh as the user who invoked sudo, so that
    their ~/.ssh is used (none when not running under sudo)."""
    user = {}
    name = os.environ.get('SUDO_USER')
    if os.geteuid() != 0 or not name or name == 'root':
        return user
    try:
        pw = pwd.getpwnam(name)
    except KeyError:
        return user
    env = dict(os.environ, HOME=pw.pw_dir, USER=pw.pw_name, LOGNAME=pw.pw_name)
    user = {
        'user': pw.pw_uid,
        'group': pw.pw_gid,
        'extra_groups': os.getgrouplist(pw.pw_name, pw.pw_gid),
        'env': env,
    }
    return user


class SshTunnel:
    """Local port of the loopback interface forwarded by ssh, through host
    (ssh syntax: [user@]hostname or an alias of ~/.ssh/config), to port
    dest_port of dest_host (as resolved by host). command is the ssh client
    to run, timeout the seconds given to ssh to set up the tunnel (password
    prompts included), debug a callable (level, msg) printing debug messages
    and verbose whether the output of ssh is shown rather than only reported
    in errors.

    probe tells whether the destination talks first once connected (e.g.
    an agent without TLS sends its HTTP/2 settings): once the tunnel is
    set up, it is then checked to reach it, so that an agent the SSH host
    cannot reach is reported when opening the tunnel rather than by the
    first call."""

    def __init__(self, host, dest_host, dest_port, command=None, timeout=None,
                 debug=None, verbose=False, probe=False):
        if not host or str(host).startswith('-'):
            raise SshError(f"invalid ssh host '{host}'")
        self.host = str(host)
        self.dest_host = str(dest_host)
        self.dest_port = int(dest_port)
        self.command = command or CONSTS.SSH.COMMAND
        self.timeout = CONSTS.SSH.TIMEOUT if timeout is None else timeout
        self.verbose = verbose
        self.probe = probe
        self.port = None
        # control socket of the ssh running in the background (None when
        # the tunnel is not open) and its directory
        self.control = None
        self._dir = None
        # Popen() arguments running ssh as the user who invoked sudo
        self._user = _invoking_user()
        self._debug_fn = debug

    def _debug(self, level, msg):
        if self._debug_fn is not None:
            self._debug_fn(level, msg)

    def _ssh_argv(self, control, *options):
        return [
            self.command,
            '-o', f'ControlPath={control}',
            *options,
            '--', self.host,
        ]

    def _argv(self, port, control):
        dest = self.dest_host
        if ':' in dest and not dest.startswith('['):
            dest = f'[{dest}]'
        return self._ssh_argv(
            control, '-f', '-N', '-n',
            '-o', 'ExitOnForwardFailure=yes',
            '-o', 'ControlMaster=yes',
            '-o', 'ControlPersist=no',
            '-L', f'{CONSTS.SSH.LOOPBACK}:{port}:{dest}:{self.dest_port}')

    def _control_argv(self, control, operation):
        return self._ssh_argv(control, '-O', operation)

    def _run(self, argv, timeout):
        """Run ssh: SshError (with its last lines of output) if it fails."""
        self._debug(2, f"ssh tunnel: {' '.join(argv)}")
        # the output of ssh goes to a file rather than a pipe: ssh in the
        # background (or its ProxyCommand) may keep the latter open.
        # ssh keeps the session (and controlling terminal) of the client to
        # ask for passwords and passphrases on /dev/tty
        with tempfile.TemporaryFile() as stderr:
            try:
                subprocess.run(argv,
                               stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL,
                               stderr=stderr,
                               close_fds=True,
                               timeout=timeout,
                               check=True,
                               **self._user)
            except (OSError, subprocess.SubprocessError) as e:
                raise self._failure(e, self._tail(stderr)) from e
            self._tail(stderr)

    def _failure(self, e, tail):
        """SshError for the exception e raised running ssh."""
        cls = SshError
        msg = f"could not run {self.command}: {e}"
        if isinstance(e, subprocess.TimeoutExpired):
            msg = f"ssh tunnel to {self.host} failed: no connection after " \
                  f"{self.timeout} seconds"
        elif isinstance(e, subprocess.CalledProcessError):
            msg = f"ssh tunnel to {self.host} failed (exit {e.returncode})"
            if PORT_IN_USE.search(tail):
                cls = _PortInUse
        return cls(f"{msg}: {tail}" if tail else msg)

    def _tail(self, stderr):
        """Last lines written by ssh to stderr (shown when verbose)."""
        lines = []
        stderr.seek(0)
        for data in stderr:
            line = data.decode(errors='replace').strip()
            if line:
                lines.append(line)
                if self.verbose:
                    self._debug(2, f"ssh: {line}")
        return '; '.join(lines[-TAIL_LINES:])

    @property
    def alive(self):
        if self.control is None:
            return False
        try:
            self._run(self._control_argv(self.control, 'check'),
                      CONSTS.SSH.STOP_TIMEOUT)
        except SshError:
            return False
        return True

    def _make_dir(self):
        """Private directory of the control socket, owned by the user ssh
        runs as."""
        path = tempfile.mkdtemp(prefix='mtda-ssh-')
        if self._user:
            os.chown(path, self._user['user'], self._user['group'])
        return path

    def _remove_dir(self):
        path, self._dir = self._dir, None
        if path is not None:
            shutil.rmtree(path, ignore_errors=True)

    def _connect(self, port, deadline):
        """Run ssh to forward port (_PortInUse when it is taken by another
        process)."""
        control = os.path.join(self._dir, f'ctl-{port}')
        timeout = max(0, deadline - time.monotonic())
        self._run(self._argv(port, control), timeout)
        self.control = control

    def _forward(self, deadline):
        """Forward a free local port to the destination: returns it."""
        for _ in range(CONSTS.SSH.PORT_RETRIES):
            port = _free_port()
            try:
                self._connect(port, deadline)
            except _PortInUse as e:
                self._debug(2, f"ssh tunnel: port {port} taken: {e}")
                continue
            self._debug(2, f"ssh tunnel: {CONSTS.SSH.LOOPBACK}:{port} -> "
                           f"{self.dest_host}:{self.dest_port} via {self.host}")
            return port
        raise SshError(f"ssh tunnel to {self.host} failed: no free local port "
                       f"after {CONSTS.SSH.PORT_RETRIES} attempts")

    def _probe(self, port):
        """Check that the destination is reached through the tunnel: ssh
        closes the connection without a byte when it could not connect to
        the destination (no answer is not conclusive, e.g. when the
        destination waits for the client to talk first)."""
        data = b''
        address = (CONSTS.SSH.LOOPBACK, port)
        unreachable = f"connected to {self.host} via ssh but could not " \
                      f"reach {self.dest_host}:{self.dest_port} from there"
        try:
            with socket.create_connection(address,
                                          CONSTS.SSH.PROBE_TIMEOUT) as sock:
                data = sock.recv(1)
        except socket.timeout:
            self._debug(2, f"ssh tunnel: no answer from {self.dest_host}:"
                           f"{self.dest_port}, not checked")
            return
        except ConnectionRefusedError as e:
            raise SshError(f"ssh tunnel: local port {port} not forwarded") from e
        except OSError as e:
            raise SshError(f"{unreachable}: {e}") from e
        if not data:
            raise SshError(unreachable)

    def open(self):
        """Set up the tunnel: returns the local port forwarded to the
        destination."""
        if self.alive:
            return self.port
        self.close()
        if shutil.which(self.command) is None:
            raise SshError(f"'{self.command}' not found: install openssh-client "
                           "to connect through SSH")
        self._dir = self._make_dir()
        try:
            self.port = self._forward(time.monotonic() + self.timeout)
            if self.probe:
                self._probe(self.port)
        except BaseException:
            self.close()
            raise
        atexit.register(self.close)
        return self.port

    def close(self):
        """Stop ssh (does nothing when it is not running)."""
        control, self.control = self.control, None
        self.port = None
        atexit.unregister(self.close)
        if control is not None:
            try:
                self._run(self._control_argv(control, 'exit'),
                          CONSTS.SSH.STOP_TIMEOUT)
            except SshError as e:
                self._debug(2, f"ssh tunnel: stopping ssh failed: {e}")
        self._remove_dir()

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()
