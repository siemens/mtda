# ---------------------------------------------------------------------------
# Unit tests for the operation lock of the agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import math
import threading
import time

import pytest

import mtda.constants as CONSTS
from mtda.state import Busy, OperationLock


def hold_in_thread(lock):
    """Acquire lock from another thread; returns a function releasing it
    (and joining the thread)."""
    acquired = threading.Event()
    done = threading.Event()

    def run():
        lock.acquire()
        acquired.set()
        done.wait(5)
        lock.release()

    thread = threading.Thread(target=run)
    thread.start()
    assert acquired.wait(5)

    def release():
        done.set()
        thread.join(5)
    return release


def test_acquire_release():
    lock = OperationLock('power')
    assert not lock.busy
    assert not lock.held_by_me()
    lock.acquire()
    assert lock.busy
    assert lock.held_by_me()
    lock.release()
    assert not lock.busy
    assert not lock.held_by_me()
    # acquirable again
    lock.acquire(timeout=0)
    lock.release()


def test_timeout_raises_busy():
    lock = OperationLock("power outlet 'psu'")
    release = hold_in_thread(lock)
    try:
        start = time.monotonic()
        with pytest.raises(Busy, match="power outlet 'psu' busy, gave up "
                                       "after 0.1 s"):
            lock.acquire(timeout=0.1)
        assert time.monotonic() - start >= 0.09
        with pytest.raises(Busy):
            lock.acquire(timeout=0)
        assert not lock.held_by_me()
    finally:
        release()
    lock.acquire(timeout=0)
    lock.release()


def test_default_timeout(monkeypatch):
    monkeypatch.setattr(CONSTS.STATE, 'WAIT_TIMEOUT', 0.05)
    lock = OperationLock('power')
    release = hold_in_thread(lock)
    try:
        with pytest.raises(Busy, match='gave up after 0.05 s'):
            lock.acquire()
        with pytest.raises(Busy):
            with lock:
                pass
    finally:
        release()


def test_reentry_raises_runtime_error_at_once():
    lock = OperationLock('power')
    lock.acquire()
    try:
        start = time.monotonic()
        with pytest.raises(RuntimeError, match='cannot power on while power '
                                               'is busy for the same '
                                               'operation'):
            lock.acquire(timeout=math.inf, action='power on')
        with pytest.raises(RuntimeError, match='cannot run an operation'):
            lock.acquire()
        assert time.monotonic() - start < 1
        # still held by this thread
        assert lock.held_by_me()
    finally:
        lock.release()


def test_reentry_error_is_not_busy():
    lock = OperationLock('power')
    with lock:
        with pytest.raises(RuntimeError) as info:
            lock.acquire()
        assert not isinstance(info.value, Busy)


def test_try_acquire():
    lock = OperationLock('power')
    assert lock.try_acquire()
    assert lock.held_by_me()
    # not even from the holding thread
    assert not lock.try_acquire()
    lock.release()

    release = hold_in_thread(lock)
    try:
        assert lock.busy
        assert not lock.held_by_me()
        assert not lock.try_acquire()
    finally:
        release()
    assert not lock.busy
    assert lock.try_acquire()
    lock.release()


def test_context_manager():
    lock = OperationLock('power')
    with lock as held:
        assert held is lock
        assert lock.busy
        assert lock.held_by_me()
    assert not lock.busy

    with pytest.raises(ValueError):
        with lock:
            raise ValueError('boom')
    assert not lock.busy


def test_hold():
    lock = OperationLock('power')
    with lock.hold(timeout=0) as held:
        assert held is lock
        assert lock.held_by_me()
        with pytest.raises(RuntimeError, match='cannot power off'):
            with lock.hold(action='power off'):
                pass
        assert lock.held_by_me()
    assert not lock.busy

    release = hold_in_thread(lock)
    try:
        with pytest.raises(Busy):
            with lock.hold(timeout=0.01):
                pass
    finally:
        release()


def test_infinite_timeout_waits_for_release():
    lock = OperationLock('power')
    release = hold_in_thread(lock)
    acquired = threading.Event()

    def waiter():
        lock.acquire(timeout=math.inf)
        acquired.set()
        lock.release()

    thread = threading.Thread(target=waiter)
    thread.start()
    try:
        assert not acquired.wait(0.1)
    finally:
        release()
    assert acquired.wait(5)
    thread.join(5)
    assert not lock.busy


def test_waiter_acquires_after_release():
    lock = OperationLock('power')
    release = hold_in_thread(lock)
    order = []

    def waiter():
        with lock.hold(timeout=5):
            order.append('waiter')

    thread = threading.Thread(target=waiter)
    thread.start()
    time.sleep(0.05)
    order.append('released')
    release()
    thread.join(5)
    assert order == ['released', 'waiter']
