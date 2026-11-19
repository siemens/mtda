# ---------------------------------------------------------------------------
# Physical machines of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# Local imports
from mtda.machine.backend import Backend


class PhysicalBackend(Backend, type='physical'):
    """A physical target: there is nothing to run, the drivers talk to
    the devices connected to it. Drivers of virtual machines (qemu,
    docker) are rejected. It is powered by the board power outlets (see
    mtda.machine.power.MachinePower)."""
