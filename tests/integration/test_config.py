# ---------------------------------------------------------------------------
# Test config functions
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import time

import mtda.constants as CONSTS

from mtda.pytest import Config
from mtda.pytest import Target

SESSION_TIMEOUT = 10
# sessions and the power timer are checked every 5 seconds by the agent
CHECK_DELAY = 2 * 5
SLACK = 20


def seconds_until_off(limit):
    """Poll the target until it is off, return the time it took (or None
    if it is still on after limit seconds). Polling the status does not
    keep the session alive."""
    start = time.monotonic()
    while time.monotonic() - start < limit:
        if Target.status() == CONSTS.POWER.OFF:
            return time.monotonic() - start
        time.sleep(1)
    return None


def test_config_set_power_timeout(powered_off):
    # Make sessions expire quickly for this test
    prev_session = Config.set_session_timeout(SESSION_TIMEOUT)
    prev_power = Config.set_power_timeout(0)

    try:
        for timeout in (60, 30):
            Config.set_power_timeout(timeout)
            assert Target.on() is True
            # the timer starts once the last session expired
            elapsed = seconds_until_off(timeout + SESSION_TIMEOUT + CHECK_DELAY +
                                        SLACK)
            assert elapsed is not None, \
                f"not powered off with a power timeout of {timeout}s"
            assert elapsed >= timeout, \
                f"powered off after {elapsed:.0f}s instead of {timeout}s"

        # Check with power timeout disabled
        Config.set_power_timeout(0)
        assert Target.on() is True
        assert seconds_until_off(60) is None
    finally:
        Config.set_session_timeout(prev_session)
        Config.set_power_timeout(prev_power)
