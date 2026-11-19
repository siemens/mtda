# ---------------------------------------------------------------------------
# Assistant interface for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2021 Siemens Digital Industries Software
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import abc

from mtda.subsystem import Subsystem


class Assistant(Subsystem, kind='assistant'):

    @abc.abstractmethod
    def start(self):
        """ Start the assistant"""
        return

    def stop(self):
        """ Stop the assistant"""
        return

    def activate(self):
        self.start()

    def deactivate(self):
        self.stop()
