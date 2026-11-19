# ---------------------------------------------------------------------------
# Storage interface for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import shutil
import subprocess
import threading

# Local imports
import mtda.constants as CONSTS
from mtda.storage.controller import StorageController


class DockerController(StorageController, driver='docker'):
    """Shared storage of a docker machine: the root filesystem written to
    it (a tarball) is imported as the image the target runs ("image"
    setting), the container is recreated with it on the next power on."""

    machine = 'docker'
    # the machine runs a single image
    single_instance = True

    def __init__(self, mtda, config=None, role=None):
        super().__init__(mtda, config, role)
        self._image = "mtda-docker:latest"
        self._lock = threading.Lock()
        self._mode = CONSTS.STORAGE.ON_TARGET
        self._handle = None
        self._proc = None

    def close(self):
        self.mtda.debug(3, "storage.docker.close()")

        result = True
        with self._lock:
            if self._proc is not None:
                self._proc.communicate()
                result = self._proc.returncode == 0
                if result is False:
                    self.mtda.debug(1, "storage.docker.close(): docker "
                                       f"import failed ({self._proc.returncode})")
                self._proc = None
                self._handle = None

        self.mtda.debug(3, f"storage.docker.close(): {result}")
        return result

    def configure(self, conf):
        self._image = conf.get('image', self._image)
        return True

    def open(self):
        self.mtda.debug(3, "storage.docker.open()")

        with self._lock:
            result = False
            if self._mode == CONSTS.STORAGE.ON_HOST:
                if self._proc is not None:
                    raise RuntimeError("an import is already in progress!")
                cmd = ['docker', 'import', '-', self._image]
                self._proc = subprocess.Popen(cmd,
                                              stdin=subprocess.PIPE,
                                              stdout=subprocess.PIPE)
                self._handle = self._proc.stdin
                result = self._handle is not None

        self.mtda.debug(3, f"storage.docker.open(): {result}")
        return result

    def probe(self):
        self.mtda.debug(3, "storage.docker.probe()")

        result = shutil.which('docker') is not None
        if result is False:
            self.mtda.debug(1, "storage.docker.probe(): "
                               "docker command not found!")

        self.mtda.debug(3, f"storage.docker.probe(): {result}")
        return result

    def supports_hotplug(self):
        return False

    def to_host(self):
        self._mode = CONSTS.STORAGE.ON_HOST
        return True

    def to_target(self):
        self._mode = CONSTS.STORAGE.ON_TARGET
        return True

    def status(self):
        return self._mode

    def write(self, data):
        self.mtda.debug(3, "storage.docker.write()")

        result = None
        with self._lock:
            if self._handle is not None:
                result = self._handle.write(data)

        self.mtda.notify_write(size=len(data), name=self.name)
        self.mtda.debug(3, f"storage.docker.write(): {result}")
        return result
