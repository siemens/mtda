# ---------------------------------------------------------------------------
# Network interface for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import abc

from mtda.subsystem import Subsystem


class NetworkController(Subsystem, kind='network'):

    @abc.abstractmethod
    def up(self):
        """ Bring-up the network interface"""
        return

    @abc.abstractmethod
    def down(self):
        """ Bring-down the network interface"""
        return

    def before_target_stop(self):
        self.down()
