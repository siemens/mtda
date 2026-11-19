# ---------------------------------------------------------------------------
# Mouse interface for MTDA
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


class MouseController(Subsystem, kind='mouse'):

    @abc.abstractmethod
    def move(self, x, y, buttons=0):
        """ Generate a move event"""
        return

    def idle(self):
        """ Release all buttons"""
        return

    def before_target_stop(self):
        self.idle()
