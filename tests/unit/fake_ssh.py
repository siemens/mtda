#!/usr/bin/env python3
# ---------------------------------------------------------------------------
# Fake ssh client for the unit tests of the SSH tunnels
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------
#
# FAKE_SSH_CONFIG lists the TCP forwards of the SSH configuration of the host
# ("localforward PORT DEST" lines): as with ssh, the connection binds their
# ports unless run with ClearAllForwardings=yes and "ssh -O forward" sends
# them along unless run with -F /dev/null; ssh fails (exit status 255) when
# one of them is taken.
#
# Run as "ssh -f ... -o ControlPath=PATH ...", behaves as asked by
# FAKE_SSH_MODE:
#   listen (default): goes to the background (exiting with 0)
#   fail: writes FAKE_SSH_STDERR to stderr and exits with 255
#   hang: sleeps without ever connecting
# The process in the background writes its pid to PATH (standing for the
# control socket) and removes it when stopped.
#
# Run as "ssh -o ControlPath=PATH -O forward -L SOCKET:DEST", listens on
# SOCKET (in a process in the background, stopped with the connection), the
# connections being served as asked by FAKE_SSH_MODE:
#   listen (default): getting a byte (as from an agent talking first)
#                     before being closed
#   silent: getting no byte before being closed after 2 seconds (as from a
#           destination waiting for the client)
#   unreachable: being closed without a byte (as when the destination
#                could not be connected)
#   forward-fail: no forward, writes FAKE_SSH_STDERR and exits with 255
#
# Run as "ssh -o ControlPath=PATH -O exit ...", stops the processes in the
# background.
#
# Its arguments are appended as JSON lines to FAKE_SSH_ARGV when set.

import json
import os
import signal
import socket
import sys
import time


def option(argv, name):
    """Value of -o name=value."""
    for i, arg in enumerate(argv[:-1]):
        if arg == '-o' and argv[i + 1].startswith(f'{name}='):
            return argv[i + 1].split('=', 1)[1]
    return None


def flag(argv, name):
    """Value of the flag name (e.g. -L)."""
    for i, arg in enumerate(argv[:-1]):
        if arg == name:
            return argv[i + 1]
    return None


def forwards():
    """(address, port) bound by the TCP localforwards of the configuration."""
    bound = []
    for line in os.environ.get('FAKE_SSH_CONFIG', '').splitlines():
        fields = line.split()
        if len(fields) != 3 or fields[0] != 'localforward':
            continue
        addr, _, port = fields[1].rpartition(':')
        if not port.isdigit():
            continue
        addr = addr.strip('[]') or '127.0.0.1'
        bound.append(('127.0.0.1' if addr == '*' else addr, int(port)))
    return bound


def bind_forwards():
    """Sockets of the forwards of the configuration, None if one is taken."""
    socks = []
    for addr, port in forwards():
        family = socket.AF_INET6 if ':' in addr else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((addr, port))
        except OSError:
            sys.stderr.write(f'bind [{addr}]:{port}: Address already in use\n')
            sys.stderr.write('Could not request local forwarding.\n')
            return None
        sock.listen(8)
        socks.append(sock)
    return socks


def running(pid):
    """Whether pid runs (and is not a zombie)."""
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[0] != 'Z'
    except (OSError, IndexError):
        return False


def pids(path):
    """pids written to path (one per line)."""
    try:
        with open(path) as f:
            return [int(line) for line in f if line.strip()]
    except (OSError, ValueError):
        return None


def background(path, serve):
    """Run serve() in a process in the background, its pid appended to
    path; the process removes path when stopped."""
    pid = os.fork()
    if pid:
        with open(path, 'a') as f:
            f.write(f'{pid}\n')
        return

    def stop(*_):
        try:
            os.unlink(path)
        except OSError:
            pass
        os._exit(0)

    # as ssh -f: in the background, without the output of the client
    os.setsid()
    signal.signal(signal.SIGTERM, stop)
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    try:
        serve()
    finally:
        os._exit(0)


def serve(socks, mode):
    """Serve the connections until stopped."""
    import selectors
    selector = selectors.DefaultSelector()
    for sock in socks:
        selector.register(sock, selectors.EVENT_READ)
    while True:
        if not socks:
            time.sleep(3600)
            continue
        for key, _ in selector.select():
            conn, _ = key.fileobj.accept()
            try:
                if mode == 'silent':
                    time.sleep(2)
                elif mode != 'unreachable':
                    conn.sendall(b'\0')
            except OSError:
                pass  # the client did not wait (e.g. checking the socket)
            conn.close()


def control(argv, mode):
    path = option(argv, 'ControlPath')
    started = pids(path)
    if not started or not running(started[0]):
        sys.stderr.write(f'Control socket connect({path}): No such file or directory\n')
        return 255
    operation = flag(argv, '-O')
    if operation == 'exit':
        for pid in reversed(started):
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 5
        while any(running(pid) for pid in started) and time.monotonic() < deadline:
            time.sleep(0.01)
        return 0
    if operation != 'forward':
        return 0
    if mode == 'forward-fail':
        sys.stderr.write(os.environ.get('FAKE_SSH_STDERR', 'ssh: failure') + '\n')
        return 255
    socks = [] if flag(argv, '-F') == '/dev/null' else bind_forwards()
    if socks is None:
        return 255
    local = flag(argv, '-L').split(':', 1)[0]
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(local)
    sock.listen(8)
    background(path, lambda: serve(socks + [sock], mode))
    return 0


def main():
    argv = sys.argv[1:]
    if os.environ.get('FAKE_SSH_ARGV'):
        with open(os.environ['FAKE_SSH_ARGV'], 'a') as f:
            f.write(json.dumps(argv) + '\n')
    mode = os.environ.get('FAKE_SSH_MODE', 'listen')
    if '-O' in argv:
        return control(argv, mode)
    if mode == 'fail':
        sys.stderr.write(os.environ.get('FAKE_SSH_STDERR', 'ssh: failure') + '\n')
        return 255
    if mode == 'hang':
        while True:
            time.sleep(3600)
    socks = []
    if option(argv, 'ClearAllForwardings') != 'yes':
        socks = bind_forwards()
        if socks is None:
            return 255
    background(option(argv, 'ControlPath'), lambda: serve(socks, mode))
    return 0


if __name__ == '__main__':
    sys.exit(main())
