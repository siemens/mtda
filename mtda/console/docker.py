# ---------------------------------------------------------------------------
# docker console driver for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import array
import docker
import fcntl
import os
import select
import termios

# Local imports
import mtda.support.docker as docker_support
from mtda.console.interface import ConsoleInterface


class DockerConsole(ConsoleInterface, driver='docker'):
    """Terminal of the container of a docker machine ("container"
    setting).

    When the target is powered on with the container it already ran, the
    terminal is attached before the container is started so that nothing
    it outputs is lost: the output of the previous runs is not replayed.
    A new container (e.g. after a new image was written to the storage)
    is attached once started, with its output so far."""

    machine = 'docker'
    # the container has a single terminal
    single_instance = True

    def __init__(self, mtda, config=None, role=None):
        super().__init__(mtda, config, role)
        self._client = None
        self._container = "mtda-docker"
        self._image = "mtda-docker:latest"
        self._base_image = "alpine"
        self._fd = None
        self._opened = False
        self._socket = None
        # (socket, container id) attached before the container was started
        self._early = None

    """ Configure this console from the provided configuration"""
    def configure(self, conf):
        self.mtda.debug(3, "console.docker.configure()")
        self._container = conf.get('container', self._container)
        self._image = conf.get('image', self._image)
        self._base_image = conf.get('base-image', self._base_image)

    def probe(self):
        return True

    def _docker(self):
        if self._client is None:
            self._client = docker_support.client()
        return self._client

    @staticmethod
    def _attach_socket(container, logs):
        return container.attach_socket(params={
            'logs': logs,
            'stdin': True,
            'stdout': True,
            'stderr': True,
            'stream': True})

    def _close_early(self):
        if self._early is not None:
            try:
                self._early[0].close()
            except OSError:
                pass
            self._early = None

    def before_target_start(self):
        # attach to the container the machine is about to start (it
        # is kept unless the image to run was changed)
        self._close_early()
        try:
            client = self._docker()
            container = docker_support.get_container(client, self._container)
            if container is None or container.status == 'running':
                return
            image = docker_support.local_image(client, self._image,
                                               self._base_image)
            if image is None or container.attrs.get('Image') != image.id:
                return
            self._early = (self._attach_socket(container, logs=False),
                           container.id)
        except docker.errors.DockerException as e:
            self.mtda.debug(1, f"console.docker.before_target_start(): {e}")

    def _attach(self):
        container = docker_support.get_container(self._docker(),
                                                 self._container)
        if container is None:
            self.mtda.debug(1, "console.docker.open(): "
                               f"no container named {self._container}")
            self._close_early()
            return None
        if self._early is not None:
            sock, container_id = self._early
            self._early = None
            if container_id == container.id:
                return sock
            sock.close()
        # a new container: its log only has the output of this run
        return self._attach_socket(container, logs=True)

    def open(self):
        self.mtda.debug(3, "console.docker.open()")

        result = self._opened
        if self._opened is False:
            try:
                self._socket = self._attach()
            except docker.errors.DockerException as e:
                self.mtda.debug(1, f"console.docker.open(): {e}")
                self._socket = None
            if self._socket is not None:
                self._fd = self._socket.fileno()
                result = True
            else:
                self.mtda.debug(1, "console.docker.open(): "
                                "could not attach to container socket")
        else:
            self.mtda.debug(4, "console.docker.open(): already opened")

        self._opened = result
        self.mtda.debug(3, f"console.docker.open(): {result}")
        return result

    def close(self):
        self.mtda.debug(3, "console.docker.close()")

        result = True
        self._close_early()
        if self._opened is True:
            self._socket.close()
            self._fd = None
            self._socket = None
            self._opened = False

        self.mtda.debug(3, f"console.docker.close(): {result}")
        return result

    """ Return number of pending bytes to read"""
    def pending(self):
        self.mtda.debug(3, "console.docker.pending()")

        result = 0
        if self._opened is True:
            avail = array.array('l', [0])
            fcntl.ioctl(self._fd, termios.FIONREAD, avail, 1)
            result = avail[0]

        self.mtda.debug(3, f"console.docker.pending(): {result}")
        return result

    """ Read bytes from the console"""
    def read(self, n=1):
        self.mtda.debug(3, f"console.docker.read({n})")

        result = None
        if self._opened is True:
            inputs = [self._socket]
            outputs = []
            readable, writable, error = select.select(inputs, outputs, inputs)
            if len(readable) > 0 and self._fd is not None:
                result = os.read(self._fd, n)
        else:
            self.mtda.debug(1, "console.docker.read(): not opened!")

        if result is None:
            result = b''

        self.mtda.debug(3, f"console.docker.read(): {result}")
        return result

    """ Write to the console"""
    def write(self, data):
        self.mtda.debug(3, f"console.docker.write(data={data})")

        result = None
        if self._opened is True:
            result = os.write(self._fd, data)

        self.mtda.debug(3, f"console.docker.write(): {result}")
        return result
