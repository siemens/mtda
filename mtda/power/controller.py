# ---------------------------------------------------------------------------
# Power interface for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import abc

import mtda.constants as CONSTS
from mtda.subsystem import Subsystem


class PowerController(Subsystem, kind='power'):
    """Base class of the power drivers: a driver switches a power outlet
    configured in [power.<name>] (see mtda.services.power)."""

    POWER_OFF = CONSTS.POWER.OFF
    POWER_ON = CONSTS.POWER.ON
    POWER_UNSURE = CONSTS.POWER.UNSURE
    POWER_LOCKED = CONSTS.POWER.LOCKED

    @abc.abstractmethod
    def on(self):
        """ Power on the attached device"""
        return

    @abc.abstractmethod
    def off(self):
        """ Power off the attached device"""
        return

    @abc.abstractmethod
    def status(self):
        """ Determine the current power state of the attached device"""
        return self.POWER_OFF

    def wait(self):
        """ Wait for the target to be powered on"""
        return
