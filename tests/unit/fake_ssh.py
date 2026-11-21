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
# Run as "ssh -f ... -o ControlPath=PATH -L ...", behaves as asked by
# FAKE_SSH_MODE:
#   listen (default): binds the local port of -L and goes to the background
#                     (exiting with 0), the connections getting a byte (as
#                     from an agent talking first) before being closed
#   silent: as listen, the connections getting no byte before being closed
#           after 2 seconds (as from a destination waiting for the client)
#   unreachable: as listen, the connections being closed without a byte
#                (as when the destination could not be connected)
#   fail: writes FAKE_SSH_STDERR to stderr and exits with 255
#   inuse: fails as if the local port was taken the first time (tracked with
#          the file FAKE_SSH_STATE), then listens
#   hang: sleeps without ever connecting
# The process in the background writes its pid to PATH (standing for the
# control socket) and removes it when stopped.
#
# Run as "ssh -o ControlPath=PATH -O check|exit ...": checks that the
# process in the background runs or stops it.
#
# Its arguments are written as JSON to FAKE_SSH_ARGV when set.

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


def forward(argv):
    """bind address and port of -L."""
    spec = argv[argv.index('-L') + 1]
    addr, port = spec.split(':')[:2]
    return addr, int(port)


def running(pid):
    """Whether pid runs (and is not a zombie)."""
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[0] != 'Z'
    except (OSError, IndexError):
        return False


def control(argv):
    path = option(argv, 'ControlPath')
    try:
        with open(path) as f:
            pid = int(f.read())
    except (OSError, ValueError):
        sys.stderr.write(f'Control socket connect({path}): No such file or directory\n')
        return 255
    if not running(pid):
        return 255
    if argv[argv.index('-O') + 1] == 'exit':
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 5
        while running(pid) and time.monotonic() < deadline:
            time.sleep(0.01)
    return 0


def serve(sock, path, mode):
    """Serve the connections in the background until SIGTERM."""
    def stop(*_):
        try:
            os.unlink(path)
        except OSError:
            pass
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    while True:
        conn, _ = sock.accept()
        if mode == 'silent':
            time.sleep(2)
        elif mode != 'unreachable':
            conn.sendall(b'\0')
        conn.close()


def main():
    argv = sys.argv[1:]
    if os.environ.get('FAKE_SSH_ARGV') and '-O' not in argv:
        with open(os.environ['FAKE_SSH_ARGV'], 'w') as f:
            json.dump(argv, f)
    if '-O' in argv:
        return control(argv)
    addr, port = forward(argv)
    mode = os.environ.get('FAKE_SSH_MODE', 'listen')
    if mode == 'fail':
        sys.stderr.write(os.environ.get('FAKE_SSH_STDERR', 'ssh: failure') + '\n')
        return 255
    if mode == 'inuse':
        state = os.environ['FAKE_SSH_STATE']
        if not os.path.exists(state):
            open(state, 'w').close()
            sys.stderr.write(f'bind [{addr}]:{port}: Address already in use\n')
            sys.stderr.write(f'channel_setup_fwd_listener_tcpip: cannot listen to port: {port}\n')
            return 255
    if mode == 'hang':
        while True:
            time.sleep(3600)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((addr, port))
    sock.listen(8)
    path = option(argv, 'ControlPath')
    pid = os.fork()
    if pid == 0:
        # as ssh -f: in the background, without the output of the client
        os.setsid()
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        serve(sock, path, mode)
    with open(path, 'w') as f:
        f.write(str(pid))
    return 0


if __name__ == '__main__':
    sys.exit(main())
