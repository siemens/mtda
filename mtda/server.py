# ---------------------------------------------------------------------------
# MTDA server
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import os
import socket
import sys
import threading

# Local imports
import mtda.constants as CONSTS
from mtda import __version__
from mtda.config import default_config_files, load_config_files, print_debug
from mtda.exceptions import PowerError
from mtda.grpc.gate import CallRegistry
from mtda.machine import Machine
from mtda.services.composite import CompositeService
from mtda.services.console import ConsoleService
from mtda.services.input import InputService
from mtda.services.power import PowerService
from mtda.services.storage import StorageService
from mtda.services.video import VideoService
from mtda.session_id import Session
from mtda.state import AgentState
from mtda.subsystem import SUBSYSTEMS, is_subsystem_section

SECTIONS = (
    'main', 'environment', 'remote', 'security', 'timeouts', 'scripts',
    'www', 'machine', 'firmware', 'efi', 'legacy', 'pastebin', 'ui',
    'gateway',
)


def _driver(name):
    """Property factory generating a getter/setter descriptor for a
    subsystem driver of the machine.

    Eliminates repetitive boilerplate for class-level attributes
    (storage, network, ...).
    """
    def get(self):
        return self.machine.get(name)

    def set(self, driver):
        self.machine.set(name, driver)

    return property(get, set, doc=f'driver of the {name} subsystem')


def _idle_str(seconds):
    """Human-readable idle time (e.g. "40s", "2m")."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m"


class Server:
    """The MTDA agent: owns the device drivers and arbitrates access to
    the device between sessions.

    The machine (mtda.machine) owns the backend running the target and
    the drivers (mtda.subsystem) talking to its devices while the services
    (mtda.services) implement the policy applied on top of them: target
    lock (write operations from sessions locked out are refused), console
    logging, storage sharing, power outlets... The power of the machine
    (mtda.machine.power) runs the lifecycle and power scripts of the
    target and lets the services and drivers registered with it take part
    in it (e.g. the power outlets, see mtda.services.power, are switched
    with the target). The server loads the configuration,
    tracks sessions, publishes events to subscribers and exposes the
    operations of the services and of the machine as its API.
    mtda-service exposes it over gRPC through
    mtda.grpc.servicer.MtdaServicer; clients use mtda.client.Client.

    Drivers and device scripts receive the server as their "mtda" object
    and call back into it (debug, notify, publish, env_set, target_*,
    console_* ...)."""

    storage = _driver('storage')
    network = _driver('network')
    keyboard = _driver('keyboard')
    mouse = _driver('mouse')
    video = _driver('video')
    assistant = _driver('assistant')

    def __init__(self):
        self.config_files = default_config_files()
        # files the configuration was loaded from (see load_config())
        self.loaded_config = None
        self.debug_level = 0
        # single deadline for the devices needed by the drivers (s)
        self.device_wait_timeout = CONSTS.DEFAULTS.DEVICE_WAIT_TIMEOUT
        self.env = {}
        self.mtda = self
        self.name = socket.gethostname()
        self.version = __version__
        self.blksz = CONSTS.WRITER.READ_SIZE

        # state of the power, outlets, storages and target lock (see
        # mtda.state), shared by the machine and the services
        self.state = AgentState(self)
        self.call_registry = CallRegistry()
        self.state.add_lock_listener(self._on_lock_change)

        # drivers and the services built on top of them: services register
        # with the power of the machine when created, drivers when set.
        # Console, storage and power services are created for the
        # configured consoles, storages and power outlets and placed first
        # (see _create_instance_services()): the storage services come
        # before the composite one, so storages attached to the target on
        # power on are included in the USB gadget installed before the
        # target is powered on
        self.machine = Machine(self)
        self.console_services = {}
        self.storage_services = {}
        self.power_services = {}
        self.composite_service = CompositeService(self)
        self.input_service = InputService(self)
        self.video_service = VideoService(self)

        self._usb_gadget = None

        # sessions and subscribers
        self._lock_timeout = CONSTS.DEFAULTS.LOCK_TIMEOUT * 60
        self._session_timeout = CONSTS.DEFAULTS.SESSION_TIMEOUT * 60
        self._session_manager = None
        self._session_timer = None
        self._status_timer = None
        self._subscribers = []
        self._subscriber_lock = threading.Lock()

        # settings of the gRPC listener
        self.ctrlport = CONSTS.DEFAULTS.CTRL_PORT
        self.grpc_workers = CONSTS.DEFAULTS.GRPC_WORKERS
        self.security_bind = CONSTS.SECURITY.BIND
        self.trust_proxy_identity = CONSTS.SECURITY.TRUST_PROXY_IDENTITY
        self.identity_header = CONSTS.SECURITY.IDENTITY_HEADER
        self.server_tls = CONSTS.SECURITY.SERVER_TLS
        self.server_cert = CONSTS.SECURITY.SERVER_CERT
        self.server_key = CONSTS.SECURITY.SERVER_KEY
        self.server_client_ca = CONSTS.SECURITY.SERVER_CLIENT_CA
        self.server_require_client_cert = \
            CONSTS.SECURITY.SERVER_REQUIRE_CLIENT_CERT

        # settings of the web UI (mtda-www)
        self._www_host = None
        self._www_port = None
        self._www_workers = None

    @property
    def subsystems(self):
        return self.machine.subsystems

    @property
    def services(self):
        """Services in the order they are started (stopped in reverse
        order)."""
        return (tuple(self.console_services.values()) +
                tuple(self.storage_services.values()) +
                tuple(self.power_services.values()) +
                (self.composite_service, self.input_service,
                 self.video_service))

    @property
    def storage_service(self):
        """Service of the default storage, None if there is none."""
        return self.storage_services.get(self.machine.default_storage)

    @property
    def usb_gadget(self):
        """USB composite gadget providing the functions of the UsbFunction
        drivers to the target, created when first used by a driver (see
        mtda.services.composite for when it is installed)."""
        if self._usb_gadget is None:
            from mtda.support.usb import CompositeGadget
            self._usb_gadget = CompositeGadget(self)
        return self._usb_gadget

    # -- agent ---------------------------------------------------------------

    def agent_version(self, **kwargs):
        return self.version

    def agent_status(self, session=None, **kwargs):
        """Status of the drivers of the agent (in configuration order):
        dicts with their kind, name (of the instance, None for subsystems
        without instances), driver and state (recorded power status, storage
        location...; None if not tracked)."""
        self.session_ping(session)
        result = []
        for spec in SUBSYSTEMS:
            if spec.instances:
                drivers = list(self.machine.instances(spec.name).items())
            else:
                driver = self.machine.get(spec.name)
                drivers = [(None, driver)] if driver is not None else []
            for name, driver in drivers:
                result.append({
                    'kind': spec.name, 'name': name, 'driver': driver.driver,
                    'state': self._component_state(spec.name, name)})
        return result

    def _component_state(self, kind, name):
        """State of the name instance of kind reported by agent_status()."""
        if kind == 'power':
            outlet = self.state.snapshot().outlets.get(name)
            return CONSTS.POWER.UNSURE if outlet is None else outlet.status
        if kind == 'storage':
            storage = self.state.snapshot().storages.get(name)
            if storage is None:
                return CONSTS.STORAGE.UNKNOWN
            if storage.lease is not None:
                return f'{storage.location} ({storage.lease.describe()})'
            return storage.location
        return None

    def config_get(self, session=None, **kwargs):
        """Configuration files of the agent and the merged configuration
        (mtda.config.LoadedConfig), None if it was not loaded."""
        self.session_ping(session)
        return self.loaded_config

    def config_set_power_timeout(self, timeout, session=None, **kwargs):
        self.debug(3, "server.config_set_power_timeout()")

        result = self.machine.power.set_timeout(timeout)
        self.session_ping(session)

        self.debug(3, f"server.config_set_power_timeout(): {result}")
        return result

    def config_set_session_timeout(self, timeout, **kwargs):
        self.debug(3, "server.config_set_session_timeout()")

        if timeout < CONSTS.SESSION.MIN_TIMEOUT:
            timeout = CONSTS.SESSION.MIN_TIMEOUT

        result = self._session_timeout
        self._session_timeout = timeout
        if self._session_manager is not None:
            self._session_manager.set_timeout(timeout)

        self.debug(3, f"server.config_set_session_timeout: {result}")
        return result

    def debug(self, level, msg):
        print_debug(self.debug_level, level, msg)

    def warn(self, msg):
        print(f'warning: {msg}', file=sys.stderr)

    def error(self, msg):
        print(f'error: {msg}', file=sys.stderr)

    def env_get(self, name, default=None, **kwargs):
        self.debug(3, "env_get()")

        result = default
        if name in self.env:
            result = self.env[name]

        self.debug(3, f"env_get(): {str(result)}")
        return result

    def env_set(self, name, value, **kwargs):
        self.debug(3, "env_set()")

        result = None

        if name in self.env:
            old_value = self.env[name]
            result = old_value
        else:
            old_value = value

        self.env[name] = value
        self.env[f"_{name}"] = old_value

        self.debug(3, f"env_set(): {str(result)}")
        return result

    # -- events --------------------------------------------------------------

    def subscribe(self, session=None, topics=None):
        """Register a new subscriber queue and return it. Only messages
        published on the given topics (e.g. "CON:console", "EVT") are
        queued, all of them if topics is None or empty."""
        import queue
        self.session_ping(session)
        q = queue.SimpleQueue()
        if topics:
            topics = {topic.decode("utf-8") if isinstance(topic, bytes)
                      else topic for topic in topics}
        else:
            topics = None
        with self._subscriber_lock:
            self._subscribers.append((q, topics))
        return q

    def unsubscribe(self, q):
        """Remove a previously registered subscriber queue."""
        with self._subscriber_lock:
            self._subscribers = [sub for sub in self._subscribers
                                 if sub[0] is not q]

    def publish(self, topic, data):
        if isinstance(topic, bytes):
            topic = topic.decode("utf-8")
        with self._subscriber_lock:
            subs = list(self._subscribers)
        for q, topics in subs:
            if topics is None or topic in topics:
                q.put((topic, data))

    def notify(self, what, info):
        self.debug(4, f"server.notify({what},{info})")

        result = None
        self.publish("EVT", f"{what} {info}".encode("utf-8"))

        self.debug(4, f"server.notify: {result}")
        return result

    def notify_write(self, size=0, seek=0, mapped=0, name=None):
        """Called by the storage drivers to report the progress of writes
        (ignored for drivers not used by a storage service)."""
        if name is None:
            name = self.machine.default_storage
        service = self.storage_services.get(name)
        if service is not None:
            service.notify_write(size=size, seek=seek, mapped=mapped)

    def _storage_event(self, status, reason="", name=None):
        self._storage_service(name).event(status, reason)

    # -- instances of subsystems (consoles, storages) ------------------------

    def _instance_service(self, kind, services, name=None):
        """Service of the name instance of kind, of the default instance if
        None."""
        if name is None:
            name = self.machine.default_instance(kind)
            if name is None:
                if not services:
                    raise RuntimeError(f'no {kind} configured')
                names = ', '.join(services)
                raise RuntimeError(f'no default {kind}, select one of: '
                                   f'{names}')
        service = services.get(name)
        if service is None and name in ('primary', kind):
            service = services.get('primary') or services.get(kind)
        if service is None:
            raise RuntimeError(f"unknown {kind} '{name}'")
        return service

    def _instance_list(self, kind, session=None):
        """(name, driver, default) of the configured instances of kind in
        configuration order, default being True for the instance used when
        no name is given."""
        self.session_ping(session)
        default = self.machine.default_instance(kind)
        return [(name, driver.driver, name == default)
                for name, driver in self.machine.instances(kind).items()]

    # -- console (ConsoleService) --------------------------------------------

    def _console_service(self, name=None):
        """Service of the name console, of the default console if None."""
        return self._instance_service('console', self.console_services, name)

    def console_clear(self, session=None, name=None, **kwargs):
        return self._console_service(name).clear(session)

    def console_dump(self, session=None, name=None, **kwargs):
        return self._console_service(name).dump(session)

    def console_flush(self, session=None, name=None, **kwargs):
        return self._console_service(name).flush(session)

    def console_head(self, session=None, name=None, **kwargs):
        return self._console_service(name).head(session)

    def console_lines(self, session=None, name=None, **kwargs):
        return self._console_service(name).lines(session)

    def console_list(self, session=None, **kwargs):
        """(name, driver, default) of the configured consoles in
        configuration order, default being True for the console used when
        no name is given."""
        return self._instance_list('console', session)

    def console_listen(self, listener, name=None):
        """Call listener(data) with the bytes received from the name console
        (see ConsoleService.listen(), for the agent itself), returns whether
        it will be."""
        return self._console_service(name).listen(listener)

    def console_unlisten(self, listener, name=None):
        self._console_service(name).unlisten(listener)

    def console_print(self, data, session=None, name=None, **kwargs):
        return self._console_service(name).print(data, session)

    def console_prompt(self, newPrompt=None, session=None, name=None,
                       **kwargs):
        return self._console_service(name).prompt(newPrompt, session)

    def console_run(self, cmd, session=None, name=None, **kwargs):
        return self._console_service(name).run(cmd, session)

    def console_send(self, data, raw=False, session=None, name=None,
                     **kwargs):
        return self._console_service(name).send(data, raw, session)

    def console_tail(self, session=None, name=None, **kwargs):
        return self._console_service(name).tail(session)

    def console_wait(self, what, timeout=None, session=None, name=None,
                     **kwargs):
        return self._console_service(name).wait(what, timeout, session)

    def toggle_timestamps(self, name=None, **kwargs):
        return self._console_service(name).toggle_timestamps()

    # -- keyboard and mouse (InputService) -----------------------------------

    def keyboard_press(self, key, repeat=1, ctrl=False, shift=False,
                       alt=False, meta=False, session=None, **kwargs):
        return self.input_service.press(key, repeat, ctrl, shift, alt, meta,
                                        session)

    def keyboard_write(self, what, session=None, **kwargs):
        return self.input_service.write(what, session)

    def mouse_move(self, x, y, buttons, session=None, **kwargs):
        return self.input_service.move(x, y, buttons, session)

    # -- storage (StorageService) --------------------------------------------

    def _storage_service(self, name=None):
        """Service of the name storage, of the default storage if None."""
        return self._instance_service('storage', self.storage_services, name)

    def storage_bmap_dict(self, bmapDict, session=None, name=None, **kwargs):
        return self._storage_service(name).bmap_dict(bmapDict, session)

    def storage_close(self, session=None, name=None, **kwargs):
        return self._storage_service(name).close(session)

    def storage_commit(self, session=None, name=None, **kwargs):
        return self._storage_service(name).commit(session)

    def storage_compression(self, compression, session=None, name=None,
                            **kwargs):
        return self._storage_service(name).compression(compression, session)

    def storage_copy(self, src_part, src_path, dst_part, dst_path,
                     src_name=None, owner=None, group=None, perms=None,
                     session=None, name=None, **kwargs):
        """Copy a file of the src_name storage (the name storage if None) to
        the name storage (see StorageService.copy())."""
        service = self._storage_service(name)
        source = service if src_name is None \
            else self._storage_service(src_name)
        return service.copy(src_part, src_path, dst_part, dst_path, owner,
                            group, perms, session, source)

    def storage_copy_from(self, part, path, session=None, name=None,
                          **kwargs):
        """Read a file of the storage (see StorageService.copy_from())."""
        return self._storage_service(name).copy_from(part, path, session)

    def storage_copy_to(self, part, path, chunks, size=None, src_name=None,
                        owner=None, group=None, perms=None, session=None,
                        name=None, **kwargs):
        """Write a file of the storage (see StorageService.copy_to())."""
        return self._storage_service(name).copy_to(
            part, path, chunks, size, src_name, owner, group, perms, session)

    def storage_flush(self, size, session=None, name=None, **kwargs):
        return self._storage_service(name).flush(size, session)

    def storage_layout(self, session=None, name=None, **kwargs):
        """Format, partitions and file systems of the storage (see
        StorageService.layout())."""
        return self._storage_service(name).layout(session)

    def storage_list(self, session=None, **kwargs):
        """(name, driver, default) of the configured storages in
        configuration order, default being True for the storage used when
        no name is given."""
        return self._instance_list('storage', session)

    def storage_locked(self, session=None, name=None):
        return self._storage_service(name).locked(session)

    def storage_mount(self, part=None, readonly=False, session=None,
                      name=None, **kwargs):
        """Mount the part partition of the storage on the agent (all its
        file systems if None), returns the mount points."""
        return self._storage_service(name).mount(part, readonly, session)

    def storage_export(self, readonly=False, session=None, name=None,
                       **kwargs):
        """Export the storage to session (see StorageService.export()),
        returns the agent end of its NBD tunnel."""
        return self._storage_service(name).export(readonly, session)

    def storage_open(self, size=0, stream=None, session=None, name=None,
                     **kwargs):
        return self._storage_service(name).open(size, stream, session)

    def storage_release(self, force=False, session=None, name=None,
                        **kwargs):
        """Release the lease of session on the storage (any lease if
        force), returns whether one was released."""
        return self._storage_service(name).release(force, session)

    def storage_rollback(self, session=None, name=None, **kwargs):
        return self._storage_service(name).rollback(session)

    def storage_status(self, session=None, name=None, **kwargs):
        if name is None and self.machine.default_storage is None:
            # no default storage: reported as unknown rather than failing
            self.session_ping(session)
            return CONSTS.STORAGE.UNKNOWN, False, 0
        return self._storage_service(name).status(session)

    def storage_swap(self, session=None, name=None, **kwargs):
        return self._storage_service(name).swap(session)

    def storage_to_host(self, session=None, name=None, **kwargs):
        return self._storage_service(name).to_host(session)

    def storage_to_target(self, session=None, name=None, **kwargs):
        return self._storage_service(name).to_target(session)

    def storage_toggle(self, session=None, name=None, **kwargs):
        return self._storage_service(name).toggle(session)

    def storage_write(self, data, session=None, name=None, **kwargs):
        return self._storage_service(name).write(data, session)

    # -- power outlets (PowerService) ----------------------------------------

    def _power_service(self, name):
        """Service of the name power outlet."""
        service = self.power_services.get(name)
        if service is None:
            raise RuntimeError(f"unknown power outlet '{name}'")
        return service

    def power_list(self, session=None, **kwargs):
        """(name, driver, follow, status) of the configured power outlets
        in configuration order, follow being True for the outlets switched
        with the target."""
        self.session_ping(session)
        outlets = self.state.snapshot().outlets
        result = []
        for name, service in self.power_services.items():
            driver = service.driver
            state = outlets.get(name)
            result.append((name, driver.driver if driver is not None else '',
                           service.follow,
                           CONSTS.POWER.UNSURE if state is None
                           else state.status))
        return result

    def power_off(self, name, session=None, **kwargs):
        return self._power_service(name).off(session)

    def power_on(self, name, session=None, **kwargs):
        return self._power_service(name).on(session)

    def power_status(self, name, session=None, **kwargs):
        return self._power_service(name).status(session)

    def power_toggle(self, name, session=None, **kwargs):
        return self._power_service(name).toggle(session)

    # -- target power (MachinePower) and lock --------------------------------

    def is_lock_owner(self, session=None):
        """Whether session may use the target: it is not locked or locked
        by the owner of session (see Session.same_owner())."""
        owner = self.state.snapshot().owner
        return owner is None or owner.same_owner(session)

    def power_is_owner(self, session=None):
        return self.machine.power.is_owner(session)

    def console_is_owner(self, session=None):
        return self.is_lock_owner(session)

    def target_firmware(self, mode=None, session=None, **kwargs):
        return self.machine.power.firmware(mode, session)

    def target_off(self, session=None, **kwargs):
        return self.machine.power.off(session)

    def target_on(self, session=None, **kwargs):
        return self.machine.power.on(session)

    def target_status(self, session=None, **kwargs):
        return self.machine.power.status(session)

    def target_toggle(self, session=None, **kwargs):
        return self.machine.power.toggle(session)

    def target_uptime(self, **kwargs):
        return self.machine.power.uptime()

    def _lease_sessions(self):
        """(session, storage name, lease kind) of the current storage
        leases."""
        result = []
        for name, service in self.storage_services.items():
            lease = service._lease
            if lease is not None:
                result.append((lease.session, name, lease.kind))
        return result

    def _users(self, session):
        """(name, why) of the sessions of other owners than session using
        the target: active within the session timeout or holding a storage
        lease."""
        def name_of(s):
            return s.name if s is not None else str(s)

        users = []
        seen_active = set()
        if self._session_manager is not None:
            for s, idle in self._session_manager.active_sessions(
                    exclude=session):
                if s.name not in seen_active:
                    seen_active.add(s.name)
                    users.append((s.name, f"active {_idle_str(idle)} ago"))
        verbs = {CONSTS.LEASE.WRITE: 'written',
                 CONSTS.LEASE.EXPORT: 'exported',
                 CONSTS.LEASE.MOUNT: 'mounted',
                 CONSTS.LEASE.COPY: 'copied'}
        for s, storage, kind in self._lease_sessions():
            if not session.same_owner(s):
                users.append((name_of(s),
                              f"storage {storage} {verbs.get(kind, kind)}"))
        # each (name, why) once, in order
        return list(dict.fromkeys(users))

    def target_lock(self, duration=None, session=None, reason=None,
                    force=False, **kwargs):
        """Lock the target for session. Anonymous sessions may not lock it
        (KeyRequired). The lock is refused (TargetInUse) while sessions of
        other keys use the target (see _users()), unless force is set: the
        lock then ends their calls and leases. A lock held by another key
        is never taken over (False), renewing one's own lock is always
        allowed."""
        from mtda.access import KeyRequired, TargetInUse

        self.debug(3, f"server.target_lock(force={force})")

        result = False
        if self.session_ping(session):
            if session is None or session.anonymous:
                raise KeyRequired()
            owner = self.state.snapshot().owner
            if owner is not None and not owner.same_owner(session):
                result = False
            else:
                if owner is None and not force:
                    users = self._users(session)
                    if users:
                        raise TargetInUse(users)
                result = self.state.lock(session, duration=duration,
                                         reason=reason)

        self.debug(3, f"server.target_lock: {result}")
        return result

    def target_locked(self, session=None, **kwargs):
        self.debug(3, "server.target_locked()")
        self.session_ping(session)
        result = self.state.snapshot().owner is not None
        self.debug(3, f"server.target_locked: {result}")
        return result

    def target_owner(self, session=None, **kwargs):
        """Session owning the target lock (None if the target is not
        locked)."""
        self.debug(3, "server.target_owner()")
        self.session_ping(session)
        owner = self.state.owner_of()
        self.debug(3, f"server.target_owner: {owner}")
        return owner

    def target_owner_info(self, session=None, **kwargs):
        """(owner_name, remaining_seconds, reason) of the target lock."""
        return self.target_lock_info(session)[:3]

    def target_lock_info(self, session=None, **kwargs):
        """(owner_name, remaining_seconds, reason, mine) of the target lock,
        mine telling whether it is held by the key of session (the name of
        the owner may not be the one the client knows, e.g. the identity of
        its certificate with trust_proxy_identity). Read from a single
        snapshot of the agent state."""
        _, owner, remaining, reason, mine = self.state.lock_info(session)
        return owner, remaining, reason, mine

    def target_owned(self, session=None, **kwargs):
        """Whether the target is locked by the key of session (see
        target_lock_info())."""
        return self.target_lock_info(session)[3]

    def target_unlock(self, session=None, **kwargs):
        self.debug(3, "server.target_unlock()")

        result = False
        if self.session_ping(session):
            result = self.state.unlock(session)

        self.debug(3, f"server.target_unlock: {result}")
        return result

    def _on_lock_change(self, old_owner, new_owner):
        """End the calls and leases of the other owners than the one
        that locked the target (once their lock is taken)."""
        if new_owner is None or new_owner.same_owner(old_owner):
            return

        def worker():
            self.call_registry.cancel(lambda k: k != new_owner.key_id)
            self.end_sessions(lambda s: not new_owner.same_owner(s),
                              f"target locked by {new_owner.name}")

        threading.Thread(target=worker, daemon=True).start()

    def end_sessions(self, predicate, reason=None):
        """End the storage leases of the sessions satisfying
        predicate(session)."""
        for service in self.storage_services.values():
            lease = service._lease
            if lease is not None and predicate(lease.session):
                service.session_ended(lease.session, reason)

    # -- video (VideoService) ------------------------------------------------

    def video_format(self, session=None, **kwargs):
        return self.video_service.format(session)

    def video_snapshot(self, session=None, **kwargs):
        return self.video_service.snapshot(session)

    def video_url(self, host="", opts=None, session=None, **kwargs):
        return self.video_service.url(host, opts, session)

    def video_tunnel(self, session=None, **kwargs):
        """Open a RFB (VNC) connection to the video for session (see
        VideoService.tunnel()), returns the agent end of its tunnel."""
        return self.video_service.tunnel(session)

    # -- configuration -------------------------------------------------------

    def load_config(self, config_files=None):
        """Load the server configuration and create the configured
        drivers."""
        self.debug(3, "server.load_config()")

        loaded = load_config_files(config_files, self.config_files)
        parser = loaded.parser

        for section in parser.sections():
            if section not in SECTIONS and not is_subsystem_section(section):
                raise RuntimeError(f'unknown section [{section}]')

        self.loaded_config = loaded
        self.debug(2, f"server.load_config(): config_files={loaded.files}, "
                      f"read={loaded.read}")

        if parser.has_section('main'):
            self.load_main_config(parser)
        if parser.has_section('remote'):
            self.load_remote_config(parser)
        if parser.has_section('security'):
            self.load_security_config(parser)
        self.load_timeouts_config(parser)

        # drivers, then the services built on top of them
        self.machine.load(parser)
        self.console_services = self._create_instance_services(
            'console', ConsoleService, self.console_services, 0)
        self.storage_services = self._create_instance_services(
            'storage', StorageService, self.storage_services,
            len(self.console_services))
        self.power_services = self._create_instance_services(
            'power', PowerService, self.power_services,
            len(self.console_services) + len(self.storage_services))
        self.state.retain_storages(self.storage_services)
        if parser.has_section('environment'):
            self.load_environment(parser)
        for service in self.services:
            service.load_config(parser)
        self.state.set_outlets({name: service.extern for name, service
                                in self.power_services.items()})
        self.machine.power.load_config(parser)

        # web-based UI
        if parser.has_section('www'):
            self.load_www_config(parser)

    def _create_instance_services(self, kind, cls, previous, first):
        """One service of class cls per instance of kind of the machine,
        replacing the previous ones. Their power hooks are run in
        configuration order, starting at position first among the
        listeners of the power of the machine: console services come
        first, then storage services and power services (before the other
        services and the drivers)."""
        for service in previous.values():
            self.machine.power.unregister(service)
        return {name: cls(self, name, first + index)
                for index, name in enumerate(self.machine.instances(kind))}

    def load_main_config(self, parser):
        self.debug(3, "server.load_main_config()")

        # Name of this agent
        self.name = parser.get('main', 'name', fallback=self.name)

        self.debug_level = int(
            parser.get('main', 'debug', fallback=self.debug_level))

        # time to wait for the device nodes of the drivers on start-up
        timeout = int(parser.get('main', 'device-wait-timeout',
                                 fallback=self.device_wait_timeout))
        if timeout < 0:
            raise ValueError(
                '[main] device-wait-timeout shall not be negative')
        self.device_wait_timeout = timeout

    def load_environment(self, parser):
        self.debug(3, "server.load_environment()")

        for opt in parser.options('environment'):
            value = parser.get('environment', opt)
            self.debug(4, f"server.load_environment(): {opt} => {value}")
            self.env_set(opt, value)

    def load_remote_config(self, parser):
        self.debug(3, "server.load_remote_config()")

        # port of the gRPC listener ("host" is a client setting)
        self.ctrlport = int(
            parser.get('remote', 'control', fallback=self.ctrlport))

        # threads serving the gRPC requests: long-lived streams (event
        # subscriptions, NBD tunnels...) each hold one for their lifetime
        workers = parser.getint('remote', 'workers',
                                fallback=self.grpc_workers)
        if workers < 1:
            raise ValueError('[remote] workers shall be at least 1')
        self.grpc_workers = workers

    def load_security_config(self, parser):
        self.debug(3, "server.load_security_config()")

        # Address the gRPC server binds to. Restrict this to a loopback or
        # private/management interface (e.g. "127.0.0.1") when the agent
        # sits behind a reverse proxy (Traefik) so it cannot be reached
        # directly, bypassing the proxy's TLS/mTLS enforcement.
        self.security_bind = parser.get(
            'security', 'bind', fallback=self.security_bind)

        # When enabled, the session name - the identity shown for lock
        # owners, sessions and events - is taken from a header set by a
        # trusted reverse proxy after it has verified the caller's TLS
        # client certificate, instead of the name the caller gives in its
        # "mtda-session" metadata (which anyone can forge). Ownership of
        # the target lock is still decided by the session key. Only enable
        # this when the agent is reachable exclusively through that proxy
        # (see "bind" above and the hardening guide).
        self.trust_proxy_identity = parser.getboolean(
            'security', 'trust_proxy_identity',
            fallback=self.trust_proxy_identity)
        self.identity_header = parser.get(
            'security', 'identity_header',
            fallback=self.identity_header)

        # Server-side TLS for the agent's own gRPC listener (add_secure_port
        # in mtda-service), used when Traefik and the agent run on separate
        # nodes and the hop between them must itself be authenticated and
        # encrypted rather than relying on network trust alone. Traefik is
        # expected to act as a TLS *client* on this hop (see
        # serversTransport in dynamic-mtls.yml); "server_client_ca" verifies
        # that Traefik is who it claims to be, which is what makes it safe
        # for the agent to trust the identity header Traefik forwards from
        # the first (client-facing) mTLS hop.
        self.server_tls = parser.getboolean(
            'security', 'server_tls', fallback=self.server_tls)
        self.server_cert = parser.get(
            'security', 'server_cert', fallback=self.server_cert)
        self.server_key = parser.get(
            'security', 'server_key', fallback=self.server_key)
        self.server_client_ca = parser.get(
            'security', 'server_client_ca', fallback=self.server_client_ca)
        self.server_require_client_cert = parser.getboolean(
            'security', 'server_require_client_cert',
            fallback=self.server_require_client_cert)

    def load_timeouts_config(self, parser):
        self.debug(3, "server.load_timeouts_config()")

        s = "timeouts"
        self._lock_timeout = int(parser.get(
            s, "lock", fallback=CONSTS.DEFAULTS.LOCK_TIMEOUT)) * 60
        self._session_timeout = int(parser.get(
            s, "session", fallback=CONSTS.DEFAULTS.SESSION_TIMEOUT)) * 60

    def load_www_config(self, parser):
        self.debug(3, "server.load_www_config()")
        self._www_host = parser.get('www', 'host',
                                    fallback=CONSTS.DEFAULTS.WWW_HOST)
        self._www_port = int(
                parser.get('www', 'port',
                           fallback=CONSTS.DEFAULTS.WWW_PORT))
        self._www_workers = int(
                parser.get('www', 'workers',
                           fallback=CONSTS.DEFAULTS.WWW_WORKERS))

    # -- life cycle ----------------------------------------------------------

    def start(self):
        self.debug(3, "server.start()")

        # Create session manager to support multiple users
        from mtda.session import SessionManager
        self.state.lock_timeout = self._lock_timeout
        self._session_manager = SessionManager(self, self._session_timeout)

        if self.machine.probe() is False:
            return False
        self._release_leftovers()
        if self.machine.activate() is False:
            return False
        for service in self.services:
            service.start()
        # services are ready for the initial power state of the target
        try:
            self.machine.start()
        except PowerError as e:
            self.error(f'cannot start: {e}')
            self.stop()
            return False

        from mtda.utils import RepeatTimer
        self._session_timer = RepeatTimer(5, self._timer)
        self._session_timer.start()
        # detection of power changes made outside of the agent
        self._status_timer = RepeatTimer(CONSTS.DEFAULTS.STATUS_INTERVAL,
                                         self._status_check)
        self._status_timer.daemon = True
        self._status_timer.start()
        return True

    def _release_leftovers(self):
        """Release the NBD devices and exports left behind by an agent
        that did not stop properly (they keep the media locked)."""
        if not self.storage_services or os.geteuid() != 0:
            return
        from mtda.storage import nbd
        for leftover in nbd.cleanup():
            self.debug(1, f"server.start(): released {leftover} left behind "
                          "by a previous agent")

    def release_storage(self, reason='agent stopped'):
        """Release the mounts, exports and copies of the storages and
        refuse new ones: called before the agent stops, while the clients
        may still release their exports through the gRPC server."""
        self.state.set_stopping()
        threads = [threading.Thread(target=service.shutdown, args=(reason,),
                                    name=f'release-{service.name}')
                   for service in self.storage_services.values()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def stop(self):
        self.debug(3, "server.stop()")

        # stop the session and status timers
        if self._session_timer:
            self._session_timer.cancel()
        if self._status_timer:
            self._status_timer.cancel()
            self._status_timer = None

        self.release_storage()
        self.machine.stop()
        for service in reversed(self.services):
            service.stop()
        self.machine.deactivate()

        # Unblock any active Subscribe streams
        with self._subscriber_lock:
            for q, _ in self._subscribers:
                q.put(None)  # sentinel: tell reader to exit
            self._subscribers.clear()

    # -- sessions ------------------------------------------------------------

    @property
    def sessions(self):
        """SessionManager of the agent (None until started)."""
        return self._session_manager

    def session_check(self):
        self.debug(4, "server.session_check()")

        self._session_manager.check()
        self.machine.power.check_idle()

        self.debug(4, "server.session_check: exit")

    def session_event(self, info):
        self.debug(4, f"server.session_event({info})")

        info = info.split()
        event = info[0]
        if event in (CONSTS.SESSION.NONE, CONSTS.SESSION.RUNNING):
            self.machine.power.sessions_changed(event)
        elif event == CONSTS.SESSION.INACTIVE:
            # only reported by the periodic timer (see SessionManager), which
            # holds no reservation of the agent state
            session = Session.parse(info[1])
            for service in self.storage_services.values():
                service.session_inactive(session)

    def session_ping(self, session=None):
        self.debug(4, f"server.session_ping({session})")

        result = False
        if self._session_manager is not None:
            self._session_manager.ping(session)
            result = True

        self.debug(4, f"server.session_ping: {result}")
        return result

    def _system_monitor(self):
        loadavg = 0.0
        with open('/proc/loadavg') as f:
            stats = f.readline().split()
            loadavg = stats[0]
        self.notify(CONSTS.EVENTS.SYSTEM, f'{loadavg}')

    def _status_check(self):
        """Record the power changes made outside of the agent (see
        MachinePower.refresh())."""
        try:
            self.machine.power.refresh()
        except Exception as e:
            self.debug(1, f"server._status_check(): "
                          f"{str(e) or type(e).__name__}")

    def _timer(self):
        # Check for inative sessions
        self.session_check()

        # System health checks
        self._system_monitor()
