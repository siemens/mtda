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
# The client may reach the agent through an SSH connection set up by the
# OpenSSH client, run so that the login settings of the user (~/.ssh/config,
# ssh-agent, askpass...) are fully honoured, while nothing else of the SSH
# configuration (forwards, remote commands, connection sharing...) gets in
# the way:
#
# 1. "ssh -f -N" connects to the host with all the forwards of the
#    configuration cleared (ClearAllForwardings) and a control socket of its
#    own: the command only returns once connected (authentication included),
#    ssh going to the background; it fails (exit status 255, with the reason
#    on stderr) otherwise.
# 2. "ssh -O forward" asks that ssh, through its control socket, to forward
#    a UNIX socket to the agent (as seen from the SSH host). It does not
#    read the SSH configuration (-F /dev/null): it would otherwise send the
#    forwards of the configuration along.
#
# Both sockets are in a private directory: no local TCP port is used, so
# the tunnel neither conflicts with nor reuses the ports of other programs
# (e.g. an ssh of the user to the same host).

# System imports
import atexit
import logging
import os
import pwd
import shlex
import shutil
import socket
import subprocess
import tempfile

# Local imports
import mtda.constants as CONSTS

log = logging.getLogger(__name__)

# lines of the output of ssh reported in errors
TAIL_LINES = 5
# configuration read by the ssh commands sent to the control socket
NO_CONFIG = '/dev/null'
# options of the connection overriding the SSH configuration: no forwards
# and nothing run or set up besides the connection itself
CONNECTION_OPTIONS = (
    'ClearAllForwardings=yes',
    'ControlMaster=yes',
    'ControlPersist=no',
    'RemoteCommand=none',
    'RequestTTY=no',
    'PermitLocalCommand=no',
    'Tunnel=no',
    'ForwardX11=no',
)


class SshError(Exception):
    """The SSH tunnel could not be set up."""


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
        log.warning("SUDO_USER '%s' does not exist: running ssh as root", name)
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
    """UNIX socket forwarded by ssh, through host (ssh syntax:
    [user@]hostname or an alias of ~/.ssh/config), to dest_host:dest_port
    as seen from the SSH host (the agent). command is the ssh client to run
    and timeout the seconds given to ssh to connect (password prompts
    included). The output of ssh is logged (debug level) and its last
    lines reported in errors.

    probe tells whether the destination talks first once connected (e.g.
    an agent without TLS sends its HTTP/2 settings): once the tunnel is
    set up, it is then checked to reach it, so that an agent the SSH host
    cannot reach is reported when opening the tunnel rather than by the
    first call."""

    def __init__(self, host, dest_host, dest_port, command=None,
                 timeout=None, probe=False):
        if not host or str(host).startswith('-'):
            raise SshError(f"invalid ssh host '{host}'")
        if not dest_host:
            raise SshError("no destination given for the ssh tunnel")
        self.host = str(host)
        self.dest_host = str(dest_host)
        self.dest_port = int(dest_port)
        self.command = command or CONSTS.SSH.COMMAND
        self.timeout = CONSTS.SSH.TIMEOUT if timeout is None else timeout
        self.probe = probe
        # forwarded socket (None when the tunnel is not open), control
        # socket of the ssh running in the background (None when it does
        # not run) and their directory
        self.path = None
        self.control = None
        self._dir = None
        # Popen() arguments running ssh as the user who invoked sudo
        self._user = _invoking_user()

    @property
    def destination(self):
        """dest_host:dest_port (IPv6 addresses in brackets)."""
        host = self.dest_host
        if ':' in host and not host.startswith('['):
            host = f'[{host}]'
        return f'{host}:{self.dest_port}'

    def _ssh_argv(self, *options):
        return [self.command, *options, '--', self.host]

    def _argv(self, control):
        options = ['-o', f'ControlPath={control}', '-f', '-N', '-n']
        for option in CONNECTION_OPTIONS:
            options += ['-o', option]
        return self._ssh_argv(*options)

    def _control_argv(self, control, operation, *options):
        return self._ssh_argv('-F', NO_CONFIG, '-o', f'ControlPath={control}',
                              '-O', operation, *options)

    def _forward_argv(self, control, path):
        return self._control_argv(control, 'forward',
                                  '-L', f'{path}:{self.destination}')

    def _run(self, argv, timeout):
        """Run ssh: SshError (with its last lines of output) if it fails."""
        log.debug("ssh tunnel: %s", shlex.join(argv))
        # the output of ssh goes to a file rather than a pipe: ssh in the
        # background (or its ProxyCommand) may keep the latter open.
        # ssh keeps the session (and controlling terminal) of the client to
        # ask for passwords and passphrases on /dev/tty
        with tempfile.TemporaryFile() as output:
            try:
                subprocess.run(argv,
                               stdin=subprocess.DEVNULL,
                               stdout=output,
                               stderr=output,
                               close_fds=True,
                               timeout=timeout,
                               check=True,
                               **self._user)
            except (OSError, subprocess.SubprocessError) as e:
                raise self._failure(e, self._tail(output), timeout) from e
            self._tail(output)

    def _failure(self, e, tail, timeout):
        """SshError for the exception e raised running ssh (with timeout)."""
        msg = f"could not run {self.command}: {e}"
        if isinstance(e, subprocess.TimeoutExpired):
            msg = f"ssh tunnel to {self.host} failed: no connection after " \
                  f"{timeout} seconds"
        elif isinstance(e, subprocess.CalledProcessError):
            msg = f"ssh tunnel to {self.host} failed (exit {e.returncode})"
        return SshError(f"{msg}: {tail}" if tail else msg)

    @staticmethod
    def _tail(output):
        """Last lines written by ssh (logged at debug level)."""
        lines = []
        output.seek(0)
        for data in output:
            line = data.decode(errors='replace').strip()
            if line:
                lines.append(line)
                log.debug("ssh: %s", line)
        return '; '.join(lines[-TAIL_LINES:])

    @property
    def alive(self):
        """Whether the forwarded socket accepts connections."""
        path = self.path
        if path is None:
            return False
        try:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(CONSTS.SSH.CONNECT_TIMEOUT)
                sock.connect(path)
            return True
        except OSError:
            return False

    @property
    def target(self):
        """gRPC target of the forwarded socket (None when not open)."""
        return None if self.path is None else f'unix:{self.path}'

    def _make_dir(self):
        """Private directory of the sockets, owned by the user ssh runs
        as."""
        path = tempfile.mkdtemp(prefix='mtda-ssh-')
        if self._user:
            os.chown(path, self._user['user'], self._user['group'])
        return path

    def _remove_dir(self):
        path, self._dir = self._dir, None
        if path is not None:
            shutil.rmtree(path, ignore_errors=True)

    def _probe(self, path):
        """Check that the destination is reached through the tunnel: ssh
        closes the connection without a byte when it could not connect to
        the destination (no answer is not conclusive, e.g. when the
        destination waits for the client to talk first)."""
        data = b''
        unreachable = f"connected to {self.host} via ssh but could not " \
                      f"reach {self.destination} from there"
        try:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(CONSTS.SSH.PROBE_TIMEOUT)
                sock.connect(path)
                data = sock.recv(1)
        except socket.timeout:
            log.debug("ssh tunnel: no answer from %s, not checked",
                      self.destination)
            return
        except (FileNotFoundError, ConnectionRefusedError) as e:
            raise SshError(f"ssh tunnel: {path} not forwarded") from e
        except OSError as e:
            raise SshError(f"{unreachable}: {e}") from e
        if not data:
            raise SshError(unreachable)

    def open(self):
        """Set up the tunnel: returns the gRPC target of the socket
        forwarded to the agent."""
        if self.alive:
            return self.target
        self.close()
        if shutil.which(self.command) is None:
            raise SshError(f"'{self.command}' not found: install openssh-client "
                           "to connect through SSH")
        try:
            self._dir = self._make_dir()
            control = os.path.join(self._dir, 'ctl')
            path = os.path.join(self._dir, 'agent.sock')
            self._run(self._argv(control), self.timeout)
            self.control = control
            self._run(self._forward_argv(control, path),
                      CONSTS.SSH.CONTROL_TIMEOUT)
            self.path = path
            log.info("ssh tunnel: %s via %s", self.destination, self.host)
            if self.probe:
                self._probe(path)
        except BaseException:
            self.close()
            raise
        atexit.register(self.close)
        return self.target

    def close(self):
        """Stop the ssh started by the tunnel (does nothing when there is
        none)."""
        control, self.control = self.control, None
        self.path = None
        atexit.unregister(self.close)
        if control is not None:
            try:
                self._run(self._control_argv(control, 'exit'),
                          CONSTS.SSH.CONTROL_TIMEOUT)
            except SshError as e:
                log.debug("ssh tunnel: stopping ssh failed: %s", e)
        self._remove_dir()

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()
