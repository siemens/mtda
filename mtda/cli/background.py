# ---------------------------------------------------------------------------
# Commands serving something in the background (mtda-cli)
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# A command serving something (local mount, video proxy) in the background
# runs its worker in a fresh process (python -m mtda.cli.background) in a
# new session: the worker receives the task specification on stdin, reports
# its result on a pipe (ready_fd) and then keeps serving until it is
# released.

import importlib
import json
import os
import select
import signal
import subprocess
import sys
import time
import traceback

TASKS = {
    'storage.mount': ('mtda.cli.commands.storage_local', 'run_mount'),
    'storage.connect': ('mtda.cli.commands.storage_local', 'run_connect'),
    'video.view': ('mtda.cli.commands.video', 'run_view'),
    'video.proxy': ('mtda.cli.commands.video', 'run_proxy'),
}


def run_detached(ctx, log, failure, timeout, task, params=None):
    """Run task in a fresh process in a new session (its output going to
    log): it reports its result on a pipe (see report_ready()) and then
    keeps running. Returns the result, with the failure message (error) if
    none was reported."""
    os.makedirs(os.path.dirname(log), mode=0o700, exist_ok=True)
    r, w = os.pipe()
    cmd = [sys.executable, '-m', 'mtda.cli.background']
    env = dict(os.environ)
    session = ctx.client.session()
    if session is not None:
        env['MTDA_SESSION'] = session
    spec = json.dumps({
        'task': task,
        'params': params or {},
        'remote': ctx.agent,
        'ssh': ctx.ssh,
        'config': ctx.config,
        'key': ctx.key,
        'debug': ctx.debug,
        'ready_fd': w,
    }).encode()
    with open(log, 'ab') as out:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                stdout=out, stderr=subprocess.STDOUT,
                                pass_fds=(w,), start_new_session=True,
                                env=env)
    os.close(w)
    try:
        proc.stdin.write(spec)
        proc.stdin.close()
    except OSError:
        try:
            proc.stdin.close()
        except OSError:
            pass

    data = b''
    deadline = time.monotonic() + timeout
    with os.fdopen(r, 'rb') as f:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([f], [], [], 1)
            if ready:
                chunk = os.read(f.fileno(), 4096)
                if not chunk:
                    break
                data += chunk
        else:
            proc.kill()
    try:
        result = json.loads(data)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        result = {'error': f'{failure} (see {log})'}
    return result


def report_ready(fd, result):
    """Report the result (a dict) to the process that started this one
    (see run_detached())."""
    if callable(fd):
        fd(result)
        return
    with os.fdopen(fd, 'w') as f:
        json.dump(result, f)


def release_on_signal(resource):
    """Release the served resource (its release(reason) method) when this
    process gets interrupted, terminated or hung up."""
    def stop(signum, frame):
        resource.release(f'signal {signum}')

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, stop)


def _redirect_stdin():
    devnull = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(devnull, 0)
    finally:
        os.close(devnull)


def _run_worker(stdin=None):
    spec = json.load(stdin or sys.stdin)
    if stdin is None:
        _redirect_stdin()
    ready_fd = spec['ready_fd']
    sent = False

    def report(result):
        nonlocal sent
        if not sent:
            sent = True
            report_ready(ready_fd, result)

    try:
        from mtda.cli import logs
        from mtda.cli.context import Context
        debug = spec.get('debug') or 0
        logs.setup(debug)
        ctx = Context(remote=spec.get('remote'),
                      config=spec.get('config'),
                      key=spec.get('key'),
                      ssh=spec.get('ssh'),
                      debug=debug)
        module_name, func_name = TASKS[spec['task']]
        module = importlib.import_module(module_name)
        func = getattr(module, func_name)
        return func(ctx, ready_fd=report, **(spec.get('params') or {}))
    except Exception as e:
        if sent:
            traceback.print_exc(file=sys.stderr)
        else:
            report({'error': str(e)})
        return 1


if __name__ == '__main__':
    sys.exit(_run_worker())
