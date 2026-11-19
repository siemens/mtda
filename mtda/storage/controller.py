# ---------------------------------------------------------------------------
# Storage interface for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2021 Siemens Digital Industries Software
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import abc

import mtda.constants as CONSTS
from mtda.subsystem import Subsystem


class StorageController(Subsystem, kind='storage'):
    """Driver of a shared storage: switches it between the host and the
    target and tells what it holds (medium()) when it is attached to the
    host. Writing, mounting, exporting and inspecting the medium is done
    by the storage service (mtda.services.storage)."""

    @abc.abstractmethod
    def close(self):
        """ Close the storage device"""
        return False

    @abc.abstractmethod
    def open(self):
        """ Open the shared storage device for I/O operations"""
        return False

    def medium(self):
        """Medium (mtda.storage.medium.Medium) of the shared storage when
        it is attached to the host, None otherwise or if the driver does
        not give access to it."""
        if self.status() != CONSTS.STORAGE.ON_HOST:
            return None
        return self._medium()

    def _medium(self):
        """Medium of the shared storage (attached to the host)."""
        return None

    def setBmap(self, bmapDict):
        """ set up the bmapDict for writing the image faster"""
        return False

    @abc.abstractmethod
    def supports_hotplug(self):
        """ Whether the shared storage device can technically be swapped
        between the host and the target while the target is on"""
        return False

    def hotplug_by_default(self):
        """ Whether the shared storage device is swapped while the target is
        on unless configured otherwise (requires supports_hotplug())"""
        return False

    @abc.abstractmethod
    def to_host(self):
        """ Attach the shared storage device to the host"""
        return False

    @abc.abstractmethod
    def to_target(self):
        """ Attach the shared storage device to the target"""
        return False

    @abc.abstractmethod
    def status(self):
        """ Determine where the shared storage device is attached"""
        return CONSTS.STORAGE.UNKNOWN

    @abc.abstractmethod
    def write(self, data):
        """ Write data to the shared storage device"""
        return False
