# ---------------------------------------------------------------------------
# Network service of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# Local imports
from mtda.services import Service


class NetworkService(Service):
    """Network link between the agent and the target, provided by its
    driver (None if not configured). The service has no API: it owns the
    driver so it takes part in the lifecycle of the target and, when the
    driver is a USB function, its function is part of the USB composite
    gadget of the machine (installed and removed by its power, see
    mtda.machine.power)."""

    def __init__(self, server, driver=None):
        super().__init__(server)
        self.driver = driver

    @property
    def drivers(self):
        return () if self.driver is None else (self.driver,)
