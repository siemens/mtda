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
    driver is a USB function, is installed in the USB gadget like the
    functions of the other services (see mtda.services.composite)."""

    def __init__(self, server, driver=None):
        super().__init__(server)
        self.driver = driver

    @property
    def drivers(self):
        return () if self.driver is None else (self.driver,)
