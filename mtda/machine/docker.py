# ---------------------------------------------------------------------------
# Docker machines of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import docker
import threading

# Local imports
import mtda.constants as CONSTS
import mtda.support.docker as docker_support
from mtda.machine.backend import Backend


class DockerBackend(Backend, type='docker'):
    """A virtual target run in a docker container.

    The container is named after the machine ("name" setting) and runs
    "image" (written by the docker storage) or "base-image" as long as
    "image" does not exist. Powering the target on creates the container
    (recreated when the image was changed) and starts it, powering it off
    stops it. A fresh container is used whenever the agent starts.

    The settings of the docker drivers are given to them as configuration
    settings (if not set explicitly): "container", "image", "base-image"
    and "command"."""

    supports_power = True
    OPTIONS = ('name', 'base-image', 'image', 'command')

    def __init__(self, mtda):
        super().__init__(mtda)
        self.name = "mtda-docker"
        self.base_image = "alpine"
        self.image = None
        self.command = "sh"
        self._client = None
        self._lock = threading.Lock()

    # -- configuration -------------------------------------------------------

    def configure(self, parser):
        self.mtda.debug(3, "machine.docker.configure()")

        conf = parser['machine'] if parser.has_section('machine') else {}
        self.name = conf.get('name', self.name)
        self.base_image = conf.get('base-image', self.base_image)
        self.image = conf.get('image', f'{self.name}:latest')
        self.command = conf.get('command', self.command)

    def resolve(self, kind, name, driver_cls, conf):
        conf = super().resolve(kind, name, driver_cls, conf)
        if getattr(driver_cls, 'machine', None) != self.type:
            return conf

        conf.setdefault('container', self.name)
        conf.setdefault('image', self.image)
        conf.setdefault('base-image', self.base_image)
        conf.setdefault('command', self.command)
        return conf

    # -- life cycle ----------------------------------------------------------

    def probe(self):
        self.mtda.debug(3, "machine.docker.probe()")

        try:
            self._client = docker_support.client()
            result = self._client.ping() is True
        except (docker.errors.DockerException, OSError) as e:
            self.mtda.error(f"docker engine not available: {e}")
            result = False

        self.mtda.debug(3, f"machine.docker.probe(): {result}")
        return result

    def activate(self):
        self.mtda.debug(3, "machine.docker.activate()")

        try:
            docker_support.pull_image(self._client, self.base_image)
            docker_support.remove_container(self._client, self.name)
            result = True
        except docker.errors.DockerException as e:
            self.mtda.error(f"docker machine: {e}")
            result = False

        self.mtda.debug(3, f"machine.docker.activate(): {result}")
        return result

    def deactivate(self):
        self.mtda.debug(3, "machine.docker.deactivate()")

        if self._client is not None:
            try:
                docker_support.remove_container(self._client, self.name)
            except docker.errors.DockerException as e:
                self.mtda.error(f"docker machine: {e}")

    # -- power ---------------------------------------------------------------

    def _docker(self):
        if self._client is None:
            self._client = docker_support.client()
        return self._client

    def power_on(self):
        self.mtda.debug(3, "machine.docker.power_on()")

        result = True
        with self._lock:
            try:
                # run the image last written to the storage: the container
                # is recreated if the image was changed since it was created
                client = self._docker()
                image = docker_support.target_image(client, self.image,
                                                    self.base_image)
                container = docker_support.ensure_container(
                    client, self.name, image, self.command)
                container.start()
            except docker.errors.DockerException as e:
                self.mtda.debug(1, f"machine.docker.power_on(): {e}")
                result = False

        self.mtda.debug(3, f"machine.docker.power_on(): {result}")
        return result

    def power_off(self):
        self.mtda.debug(3, "machine.docker.power_off()")

        result = True
        with self._lock:
            try:
                container = docker_support.get_container(self._docker(),
                                                         self.name)
                if container is not None:
                    container.stop()
            except docker.errors.NotFound:
                pass
            except docker.errors.DockerException as e:
                self.mtda.debug(1, f"machine.docker.power_off(): {e}")
                result = False

        self.mtda.debug(3, f"machine.docker.power_off(): {result}")
        return result

    def power_status(self):
        self.mtda.debug(3, "machine.docker.power_status()")

        result = CONSTS.POWER.OFF
        with self._lock:
            try:
                container = docker_support.get_container(self._docker(),
                                                         self.name)
            except docker.errors.DockerException as e:
                self.mtda.debug(1, f"machine.docker.power_status(): {e}")
                container = None
                result = CONSTS.POWER.UNSURE

        if container is not None:
            status = container.status
            if status == "running":
                result = CONSTS.POWER.ON
            elif status not in ("created", "exited"):
                self.mtda.debug(1, "machine.docker.power_status(): unknown "
                                   f"status: {status}")

        self.mtda.debug(3, f"machine.docker.power_status(): {result}")
        return result
