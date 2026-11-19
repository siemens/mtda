# ---------------------------------------------------------------------------
# Docker helpers for MTDA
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


def client():
    """Client of the docker engine configured in the environment."""
    return docker.from_env()


def _split_tag(image):
    repository, sep, tag = image.rpartition(':')
    # the colon may also separate the port of a registry
    if sep == '' or '/' in tag:
        return image, 'latest'
    return repository, tag


def pull_image(client, image):
    """Pull image (tag "latest" unless specified) and return it."""
    # python3-docker version <= 4.4 pulls all tags by default: set the tag
    # explicitly
    repository, tag = _split_tag(image)
    return client.images.pull(repository, tag=tag)


def local_image(client, image, base_image):
    """Image the target runs if it is available locally: image if it
    exists (e.g. imported by the docker storage), base_image otherwise,
    None if neither exists."""
    for name in (image, base_image):
        try:
            return client.images.get(name)
        except docker.errors.ImageNotFound:
            pass
    return None


def target_image(client, image, base_image):
    """Image the target runs: image if it exists (e.g. imported by the
    docker storage), base_image otherwise (pulled if missing)."""
    result = local_image(client, image, base_image)
    if result is None:
        result = pull_image(client, base_image)
    return result


def get_container(client, name):
    """The container called name, None if there is none."""
    try:
        return client.containers.get(name)
    except docker.errors.NotFound:
        return None


def remove_container(client, name):
    """Remove the container called name (stopped first) if it exists."""
    container = get_container(client, name)
    if container is not None:
        try:
            container.remove(force=True)
        except docker.errors.NotFound:
            pass


def remove_untagged_image(client, image_id):
    """Remove an image that lost its tags (e.g. replaced by an image
    imported with the same name) unless it is still used."""
    try:
        image = client.images.get(image_id)
        if not image.tags:
            client.images.remove(image_id)
    except docker.errors.ImageNotFound:
        pass
    except docker.errors.APIError:
        # used by another container
        pass


def ensure_container(client, name, image, command):
    """Return the container called name running image (an image object),
    created if missing or recreated if it runs another image (e.g. after
    a new image was imported). The image the container ran before is
    removed if it has no tag anymore."""
    container = get_container(client, name)
    previous = None
    if container is not None and container.attrs.get('Image') != image.id:
        previous = container.attrs.get('Image')
        remove_container(client, name)
        container = None
    if container is None:
        container = client.containers.create(image.id,
                                             stdin_open=True,
                                             tty=True,
                                             command=command,
                                             hostname=name,
                                             name=name)
    if previous is not None:
        remove_untagged_image(client, previous)
    return container
