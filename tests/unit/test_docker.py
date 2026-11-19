# ---------------------------------------------------------------------------
# Unit tests for the docker machine and drivers
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import io
import socket

import docker
import pytest

import mtda.constants as CONSTS
import mtda.storage.docker
import mtda.support.docker as docker_support
from mtda.console.docker import DockerConsole
from mtda.machine.docker import DockerBackend
from mtda.storage.docker import DockerController

DOCKER_CONFIG = ('[machine]\ntype = docker\n'
                 'base-image = debian:trixie\ncommand = bash\n'
                 '[console]\ndriver = docker\n'
                 '[storage]\ndriver = docker\n')


class FakeImage:
    def __init__(self, id, tags=None):
        self.id = id
        self.tags = tags if tags is not None else []


class FakeContainer:
    def __init__(self, containers, image, name, command):
        self.containers = containers
        self.attrs = {'Image': image}
        self.name = name
        self.command = command
        self.id = f'{name}-{len(containers.created)}'
        self.status = 'created'
        self.removed = False

    def start(self):
        self.status = 'running'

    def stop(self):
        self.status = 'exited'

    def remove(self, force=False):
        assert force or self.status != 'running'
        self.removed = True
        self.containers.alive.remove(self)


class FakeContainers:
    def __init__(self):
        self.alive = []
        self.created = []

    def get(self, key):
        for container in self.alive:
            if key in (container.id, container.name):
                return container
        raise docker.errors.NotFound(key)

    def create(self, image, name=None, command=None, **kwargs):
        container = FakeContainer(self, image, name, command)
        self.created.append(image)
        self.alive.append(container)
        return container


class FakeImages:
    def __init__(self):
        self.pulled = []
        self.removed = []
        self.tags = {}
        self.by_id = {}

    def add(self, name, id):
        # the tag moves to the new image (e.g. docker import)
        previous = self.tags.get(name)
        if previous is not None:
            previous.tags.remove(name)
        image = self.by_id.setdefault(id, FakeImage(id))
        image.tags.append(name)
        self.tags[name] = image

    def get(self, name):
        if name in self.by_id:
            return self.by_id[name]
        if ':' not in name and f'{name}:latest' in self.tags:
            name = f'{name}:latest'
        if name not in self.tags:
            raise docker.errors.ImageNotFound(name)
        return self.tags[name]

    def remove(self, id):
        if id not in self.by_id:
            raise docker.errors.ImageNotFound(id)
        self.removed.append(id)
        del self.by_id[id]

    def pull(self, repository, tag=None):
        name = f'{repository}:{tag}'
        self.pulled.append(name)
        self.add(name, f'sha256:{name}')
        return self.tags[name]


class FakeClient:
    def __init__(self):
        self.containers = FakeContainers()
        self.images = FakeImages()

    def ping(self):
        return True


class FakeImport:
    """docker import process"""

    returncode = 0
    started = []

    def __init__(self, cmd, stdin=None, stdout=None):
        self.cmd = cmd
        self.stdin = io.BytesIO()
        FakeImport.started.append(self)

    def communicate(self):
        return None, None


@pytest.fixture
def client(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(docker_support, 'client', lambda: client)
    return client


# -- helpers -----------------------------------------------------------------

def test_target_image_falls_back_to_base_image(client):
    image = docker_support.target_image(client, 'mtda-docker:latest',
                                        'debian')
    assert client.images.pulled == ['debian:latest']
    assert image.id == 'sha256:debian:latest'

    # the base image is not pulled again
    client.images.add('alpine', 'sha256:alpine')
    image = docker_support.target_image(client, 'mtda-docker:latest',
                                        'alpine')
    assert image.id == 'sha256:alpine'

    client.images.add('mtda-docker:latest', 'sha256:imported')
    image = docker_support.target_image(client, 'mtda-docker:latest',
                                        'alpine')
    assert image.id == 'sha256:imported'
    assert client.images.pulled == ['debian:latest']


def test_pull_image_tags(client):
    docker_support.pull_image(client, 'debian')
    docker_support.pull_image(client, 'debian:trixie')
    docker_support.pull_image(client, 'localhost:5000/debian')
    assert client.images.pulled == ['debian:latest', 'debian:trixie',
                                    'localhost:5000/debian:latest']


def test_ensure_container_recreates_on_image_change(client):
    old = FakeImage('sha256:old')
    container = docker_support.ensure_container(client, 'mtda-docker', old,
                                                'sh')
    assert client.containers.created == ['sha256:old']
    assert container.command == 'sh'

    # kept as long as the image is unchanged
    assert docker_support.ensure_container(
        client, 'mtda-docker', old, 'sh') is container
    assert client.containers.created == ['sha256:old']

    # replaced once it changed (even if it was running)
    container.start()
    new = docker_support.ensure_container(
        client, 'mtda-docker', FakeImage('sha256:new'), 'sh')
    assert container.removed is True
    assert new is not container
    assert new.attrs['Image'] == 'sha256:new'
    assert client.containers.created == ['sha256:old', 'sha256:new']


def test_ensure_container_removes_replaced_image(client):
    client.images.add('debian:latest', 'sha256:debian')
    client.images.add('mtda-docker:latest', 'sha256:import-1')
    docker_support.ensure_container(
        client, 'mtda-docker', client.images.get('mtda-docker:latest'), 'sh')

    # a second import takes the tag: the first image is removed with the
    # container that ran it
    client.images.add('mtda-docker:latest', 'sha256:import-2')
    docker_support.ensure_container(
        client, 'mtda-docker', client.images.get('mtda-docker:latest'), 'sh')
    assert client.images.removed == ['sha256:import-1']

    # tagged images are kept
    docker_support.ensure_container(
        client, 'mtda-docker', client.images.get('debian'), 'sh')
    assert client.images.removed == ['sha256:import-1']
    assert 'sha256:import-2' in client.images.by_id


def test_replaced_image_kept_while_used(client):
    def in_use(id):
        raise docker.errors.APIError('image is being used')

    client.images.add('mtda-docker:latest', 'sha256:import-1')
    docker_support.ensure_container(
        client, 'mtda-docker', client.images.get('mtda-docker:latest'), 'sh')
    client.images.add('mtda-docker:latest', 'sha256:import-2')
    client.images.remove = in_use
    container = docker_support.ensure_container(
        client, 'mtda-docker', client.images.get('mtda-docker:latest'), 'sh')
    assert container.attrs['Image'] == 'sha256:import-2'


# -- machine -----------------------------------------------------------------

def test_docker_settings_injected(make_server):
    s = make_server(DOCKER_CONFIG)
    assert s.machine.type == 'docker'
    expected = {'container': 'mtda-docker', 'image': 'mtda-docker:latest',
                'base-image': 'debian:trixie', 'command': 'bash'}
    for driver in (s.storage, s.machine.consoles['primary']):
        assert {k: driver.config[k] for k in expected} == expected
    backend = s.machine.backend
    assert backend.image == 'mtda-docker:latest'
    assert backend.base_image == 'debian:trixie'
    assert backend.command == 'bash'
    assert s.storage._image == 'mtda-docker:latest'
    assert s.machine.consoles['primary']._container == 'mtda-docker'


def test_docker_machine_name(make_server):
    s = make_server('[machine]\ntype = docker\nname = target\n'
                    '[storage]\ndriver = docker\nimage = custom\n')
    assert s.machine.backend.name == 'target'
    assert s.machine.backend.image == 'target:latest'
    assert s.storage._image == 'custom'


def test_docker_machine_rejects_other_drivers(make_server):
    with pytest.raises(ValueError, match="console driver 'docker' requires "
                                         "a docker machine"):
        make_server('[console]\ndriver = docker\n')
    with pytest.raises(ValueError, match="console driver 'qemu' requires a "
                                         "qemu machine"):
        make_server('[machine]\ntype = docker\n[console]\ndriver = qemu\n')


@pytest.mark.parametrize('driver', ['docker', 'qemu'])
def test_virtual_power_drivers_unknown(make_server, driver):
    with pytest.raises(RuntimeError, match=rf"\[power\.x\]: unknown power "
                                           rf"driver '{driver}'"):
        make_server(f'[machine]\ntype = {driver}\n'
                    f'[power.x]\ndriver = {driver}\n')


def test_docker_machine_single_console(make_server):
    with pytest.raises(RuntimeError, match="driver 'docker' supports a "
                                           "single console"):
        make_server('[machine]\ntype = docker\n'
                    '[console]\ndriver = docker\n'
                    '[console.debug]\ndriver = docker\n')
    # loading the configuration again is fine
    s = make_server('[machine]\ntype = docker\n[console]\ndriver = docker\n')
    s.load_config(config_files='test.ini')


def test_docker_machine_life_cycle(make_server, client):
    s = make_server(DOCKER_CONFIG)
    backend = s.machine.backend
    stale = client.containers.create('sha256:stale', name='mtda-docker')
    assert backend.probe() is True
    assert backend.activate() is True
    assert client.images.pulled == ['debian:trixie']
    assert stale.removed is True

    assert backend.power_on() is True
    container = client.containers.get('mtda-docker')
    backend.deactivate()
    assert container.removed is True


def test_docker_machine_probe_fails_without_docker(make_server, monkeypatch):
    def unavailable():
        raise docker.errors.DockerException('no docker engine')

    monkeypatch.setattr(docker_support, 'client', unavailable)
    s = make_server(DOCKER_CONFIG)
    assert s.machine.backend.probe() is False


# -- power -------------------------------------------------------------------

class Power:
    """Power of the target of a docker machine (DockerBackend)."""

    def __init__(self, backend):
        self.backend = backend

    def on(self):
        return self.backend.power_on()

    def off(self):
        return self.backend.power_off()

    def status(self):
        return self.backend.power_status()


@pytest.fixture
def power(make_server, client):
    backend = DockerBackend(make_server())
    backend.name = 'mtda-docker'
    backend.image = 'mtda-docker:latest'
    backend.base_image = 'debian'
    backend.command = 'bash'
    return Power(backend)


def test_power_runs_base_image(power, client):
    assert power.status() == CONSTS.POWER.OFF
    assert power.on() is True
    assert power.status() == CONSTS.POWER.ON
    assert client.containers.created == ['sha256:debian:latest']
    container = client.containers.get('mtda-docker')
    assert container.command == 'bash'

    assert power.off() is True
    assert power.status() == CONSTS.POWER.OFF
    # the container is reused
    assert power.on() is True
    assert client.containers.created == ['sha256:debian:latest']


def test_power_runs_imported_image(power, client):
    assert power.on() is True
    assert power.off() is True
    old = client.containers.get('mtda-docker')

    client.images.add('mtda-docker:latest', 'sha256:imported')
    assert power.on() is True
    assert old.removed is True
    assert client.containers.get('mtda-docker').attrs['Image'] == \
        'sha256:imported'


def test_power_off_without_container(power, client):
    assert power.off() is True
    assert power.status() == CONSTS.POWER.OFF


def test_power_on_failure(power, client):
    def fail(*args, **kwargs):
        raise docker.errors.APIError('no such image')

    client.images.pull = fail
    assert power.on() is False
    assert power.status() == CONSTS.POWER.OFF


def test_power_status_engine_error(power, client):
    def fail(*args, **kwargs):
        raise docker.errors.APIError('engine gone')

    client.containers.get = fail
    assert power.status() == CONSTS.POWER.UNSURE


def test_docker_machine_powers_target(make_server, client):
    s = make_server(DOCKER_CONFIG)
    assert s.machine.backend.supports_power is True
    assert s.machine.power.controllable is True
    assert s.machine.power.on() is True
    assert client.containers.get('mtda-docker').status == 'running'
    assert s.target_status() == CONSTS.POWER.ON
    assert s.target_off() is True
    assert client.containers.get('mtda-docker').status == 'exited'
    assert s.target_status() == CONSTS.POWER.OFF


# -- storage -----------------------------------------------------------------

@pytest.fixture
def storage(make_server, monkeypatch):
    monkeypatch.setattr(mtda.storage.docker.subprocess, 'Popen', FakeImport)
    monkeypatch.setattr(FakeImport, 'started', [])
    driver = DockerController(make_server())
    driver.configure({'image': 'target:latest'})
    return driver


def test_storage_imports_image(storage):
    assert storage.to_host() is True
    assert storage.open() is True
    proc, = FakeImport.started
    assert proc.cmd == ['docker', 'import', '-', 'target:latest']
    assert storage.write(b'rootfs') == 6
    assert proc.stdin.getvalue() == b'rootfs'
    assert storage.close() is True
    # nothing left to close
    assert storage.close() is True


def test_storage_failed_import(storage, monkeypatch):
    monkeypatch.setattr(FakeImport, 'returncode', 1)
    storage.to_host()
    assert storage.open() is True
    assert storage.close() is False


def test_storage_not_opened_on_target(storage):
    assert storage.status() == CONSTS.STORAGE.ON_TARGET
    assert storage.open() is False
    assert FakeImport.started == []


def test_storage_single_import(storage):
    storage.to_host()
    assert storage.open() is True
    with pytest.raises(RuntimeError):
        storage.open()


# -- console -----------------------------------------------------------------

def test_console_attaches_by_name(make_server, client, power):
    console = DockerConsole(make_server())
    console.configure({'container': 'mtda-docker'})
    assert console.open() is False

    assert power.on() is True
    container = client.containers.get('mtda-docker')
    sock, peer = socket.socketpair()
    calls = []

    def attach_socket(params=None):
        calls.append(params)
        return sock

    container.attach_socket = attach_socket
    assert console.open() is True
    assert calls[0]['stdin'] is True
    peer.sendall(b'login:')
    assert console.read(6) == b'login:'
    assert console.close() is True
    peer.close()


@pytest.fixture
def attached(monkeypatch):
    """Sockets attached to the fake containers: (container id, logs,
    socket, peer)."""
    calls = []

    def attach_socket(self, params=None):
        sock, peer = socket.socketpair()
        calls.append((self.id, params['logs'], sock, peer))
        return sock

    monkeypatch.setattr(FakeContainer, 'attach_socket', attach_socket,
                        raising=False)
    yield calls
    for _, _, sock, peer in calls:
        sock.close()
        peer.close()


@pytest.fixture
def console(make_server):
    console = DockerConsole(make_server())
    console.configure({'container': 'mtda-docker',
                       'image': 'mtda-docker:latest',
                       'base-image': 'debian'})
    return console


def test_console_attached_before_start_when_reused(console, power, client,
                                                   attached):
    # first power on: the container does not exist yet, it is attached
    # once started with its output so far
    console.before_target_start()
    assert attached == []
    assert power.on() is True
    assert console.open() is True
    first = client.containers.get('mtda-docker')
    assert [(c[0], c[1]) for c in attached] == [(first.id, True)]
    assert console.close() is True
    assert power.off() is True

    # same container: attached before it is started, without the output of
    # its previous runs
    console.before_target_start()
    assert [(c[0], c[1]) for c in attached][1:] == [(first.id, False)]
    assert power.on() is True
    assert console.open() is True
    assert len(attached) == 2
    attached[1][3].sendall(b'login:')
    assert console.read(6) == b'login:'
    assert console.close() is True
    assert power.off() is True

    # new image: the container is replaced, attached once started
    client.images.add('mtda-docker:latest', 'sha256:imported')
    console.before_target_start()
    assert len(attached) == 2
    assert power.on() is True
    assert console.open() is True
    second = client.containers.get('mtda-docker')
    assert second.id != first.id
    assert (attached[2][0], attached[2][1]) == (second.id, True)


def test_console_early_socket_of_replaced_container(console, power, client,
                                                    attached):
    assert power.on() is True
    assert power.off() is True
    console.before_target_start()
    early = attached[0][2]

    # the container was replaced after the console attached to it
    client.images.add('mtda-docker:latest', 'sha256:imported')
    assert power.on() is True
    assert console.open() is True
    assert early.fileno() == -1
    assert attached[1][1] is True


def test_console_early_socket_closed_with_console(console, power, attached):
    assert power.on() is True
    assert power.off() is True
    console.before_target_start()
    # e.g. the power on was cancelled
    assert console.close() is True
    assert attached[0][2].fileno() == -1
