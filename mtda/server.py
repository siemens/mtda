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
import sys
import threading
import time

# Local imports
import mtda.constants as CONSTS
from mtda import __version__
from mtda.config import default_config_files, load_config_files, print_debug
from mtda.exceptions import PowerError
from mtda.grpc.gate import CallRegistry
from mtda.machine import Machine
from mtda.services.console import ConsoleService
from mtda.services.input import InputService, InputSink
from mtda.services.network import NetworkService
from mtda.services.power import PowerService
from mtda.services.storage import StorageService
from mtda.services.video import VideoService
from mtda.session import SessionManager
from mtda.state import AgentState, TargetLock
from mtda.subsystem import (DEFAULT_INSTANCE, SUBSYSTEMS, DriverContext,
                            default_instance, is_default_instance,
                            is_subsystem_section, normalize_sections)
from mtda.support.sysinfo import SystemInfo

SECTIONS = (
    'main', 'environment', 'remote', 'security', 'timeouts', 'scripts',
    'www', 'machine', 'firmware', 'efi', 'legacy', 'pastebin', 'ui',
    'gateway',
)


def _idle_str(seconds):
    """Human-readable idle time (e.g. "40s", "2m")."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m"


class Server:
    """The MTDA agent: the composition root of the machine and the
    services, arbitrates access to the device between sessions.

    The machine (mtda.machine) creates the backend running the target and
    the drivers (mtda.subsystem) talking to its devices and runs their
    device lifecycle; the services (mtda.services) own the drivers and
    implement the policy applied on top of them: target lock (write
    operations from sessions locked out are refused), console logging,
    storage sharing, power outlets... Each face of a driver has a single
    caller: the machine for its device lifecycle, the owning service for
    its runtime API and TargetHooks (the power of the machine also calls
    the gadget_installed() / gadget_removed() methods of the UsbFunction
    drivers). The power of the machine (mtda.machine.power) runs the
    lifecycle and power scripts of the target and lets the services
    (and the assistant driver, the documented exception) take part in it
    (e.g. the power outlets, see mtda.services.power, are switched with
    the target). The server loads the configuration,
    publishes events to subscribers and exposes the operations of the
    services and of the machine as its API. The sessions of the clients
    are tracked by its SessionManager (sessions, see mtda.session): the
    power of the machine and the services subscribe to it (and to the
    changes of the target lock) themselves when started, the server only
    to publish the session events, expire the target lock and end the
    calls of other owners when the target is locked.
    mtda-service exposes it over gRPC through
    mtda.grpc.servicer.MtdaServicer; clients use mtda.client.Client.

    The drivers created by the machine are returned once by
    Machine.load() and handed to the services owning them (see
    _build_services()), the server does not keep them (but the assistant
    driver). Drivers and the backend of the machine get a DriverContext
    (mtda.subsystem: debug, error, nothing else), not the server; the USB
    composite gadget is part of the machine (Machine.usb_gadget), the
    drivers implemented as USB functions only get the handle of their
    function (see mtda.support.usb.UsbFunction); what a driver reports at runtime goes to its service (storage
    write progress through StorageController.on_write, VNC input through
    the input sink given to VideoController.connect()). The assistant
    driver (homekit) is out of scope: it gets the server and uses its
    API. Device scripts receive the server as their "mtda" object and call
    back into it (debug, target_*, console_*, keyboard_* ...) like
    clients do (docs/fixtures.rst)."""

    def __init__(self):
        self.config_files = default_config_files()
        # files the configuration was loaded from (see load_config())
        self.loaded_config = None
        self.debug_level = 0
        # single deadline for the devices needed by the drivers (s)
        self.device_wait_timeout = CONSTS.DEFAULTS.DEVICE_WAIT_TIMEOUT
        self.env = {}
        self.mtda = self
        # system information of the agent host (see agent_system())
        self.system_info = SystemInfo(__version__)
        self.name = self.system_info.hostname
        self.version = __version__
        self.blksz = CONSTS.WRITER.READ_SIZE

        # state of the power, outlets, storages and target lock (see
        # mtda.state), shared by the machine and the services
        self.state = AgentState()
        self.call_registry = CallRegistry()

        # sessions of the clients (see mtda.session): the machine and the
        # services subscribe to them when started
        self.sessions = SessionManager(
            CONSTS.DEFAULTS.SESSION_TIMEOUT * 60, debug=self.debug)

        # what the drivers and the backend of the machine get from the
        # agent: logging only (see mtda.subsystem.DriverContext)
        self.driver_ctx = DriverContext(self.debug, self.error)
        self.machine = Machine(self, self.driver_ctx)
        # the services, without drivers until the configuration is loaded
        # (see _build_services())
        self._build_services()

        # subscribers and the subscriptions of the server (see start())
        self._subscriptions = []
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
    def services(self):
        """Services in the order they are started (stopped in reverse
        order) and their TargetHooks are run: consoles, storages, power
        outlets, input, video and network. The USB composite gadget is not
        a service: the power of the machine installs it after the
        before_target_start() hooks and removes it after the
        after_target_stop() hooks (see mtda.machine.power)."""
        return (tuple(self.console_services.values()) +
                tuple(self.storage_services.values()) +
                tuple(self.power_services.values()) +
                (self.input_service, self.video_service,
                 self.network_service))

    @property
    def storage_service(self):
        """Service of the default storage, None if there is none."""
        return self.storage_services.get(
            default_instance('storage', self.storage_services))

    def _build_services(self, drivers=None):
        """Create the services with the drivers they own (drivers from
        Machine.load(), none if None) and make them the listeners of the
        power of the machine, in the order of services, followed by the
        assistant driver if configured (out of scope of the services)."""
        def instances(kind):
            return drivers.instances(kind) if drivers is not None else {}

        def get(kind):
            return drivers.get(kind) if drivers is not None else None

        self.console_services = {
            name: ConsoleService(self, name, driver)
            for name, driver in instances('console').items()}
        self.storage_services = {
            name: StorageService(self, name, driver)
            for name, driver in instances('storage').items()}
        self.power_services = {
            name: PowerService(self, name, driver)
            for name, driver in instances('power').items()}
        self.input_service = InputService(self, get('keyboard'),
                                          get('mouse'))
        # input of the video tunnels: through the target lock policy
        self.video_service = VideoService(
            self, get('video'),
            InputSink(self.state, self.input_service, self.debug))
        self.network_service = NetworkService(self, get('network'))
        # out of scope of the services: uses the agent API
        self._assistant = get('assistant')
        # only the services are listeners (they forward the hooks to their
        # drivers), and the assistant driver: the documented exception
        assistant = () if self._assistant is None else (self._assistant,)
        self.machine.power.set_listeners((*self.services, *assistant))

    # -- agent ---------------------------------------------------------------

    def agent_version(self, **kwargs):
        return self.version

    def agent_status(self, session=None, **kwargs):
        """Status of the drivers of the agent (in configuration order):
        dicts with their kind, name (of the instance, None for subsystems
        without instances), driver and state (recorded power status, storage
        location...; None if not tracked), as reported by the services
        owning them (see Service.inventory())."""
        self.session_ping(session)
        rows = [row for service in self.services
                for row in service.inventory()]
        if self._assistant is not None:
            rows.append({'kind': 'assistant', 'name': None,
                         'driver': self._assistant.driver, 'state': None})
        order = {spec.name: index for index, spec in enumerate(SUBSYSTEMS)}
        return sorted(rows, key=lambda row: order.get(row['kind'],
                                                      len(order)))

    def agent_system(self, session=None, **kwargs):
        """System information of the agent host (see
        mtda.support.sysinfo.SystemInfo.describe())."""
        self.session_ping(session)
        return self.system_info.describe()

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

        result = self.sessions.set_timeout(timeout)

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

    # -- instances of subsystems (consoles, storages) ------------------------

    def _instance_service(self, kind, services, name=None):
        """Service of the name instance of kind, of the default instance if
        None."""
        if name is None:
            name = default_instance(kind, services)
            if name is None:
                if not services:
                    raise RuntimeError(f'no {kind} configured')
                names = ', '.join(services)
                raise RuntimeError(f'no default {kind}, select one of: '
                                   f'{names}')
        service = services.get(name)
        if service is None and is_default_instance(kind, name):
            service = services.get(DEFAULT_INSTANCE)
        if service is None:
            raise RuntimeError(f"unknown {kind} '{name}'")
        return service

    def _instance_list(self, kind, session=None):
        """(name, driver, default) of the configured instances of kind in
        configuration order, default being True for the instance used when
        no name is given."""
        self.session_ping(session)
        services = {'console': self.console_services,
                    'storage': self.storage_services}[kind]
        default = default_instance(kind, services)
        return [(name, service.driver.driver, name == default)
                for name, service in services.items()
                if service.driver is not None]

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

    def storage_begin_write(self, size=0, compression=None, bmap=None,
                            session=None, name=None, **kwargs):
        """Start the write of an image to the storage (see
        StorageService.begin_write()), returns the ImageWrite its data is
        pushed to, ended with storage_end_write()."""
        return self._storage_service(name).begin_write(size, compression,
                                                       bmap, session)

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

    def storage_list(self, session=None, details=False, **kwargs):
        """(name, driver, default) of the configured storages in
        configuration order, default being True for the storage used when
        no name is given. With details, (name, driver, default, cow,
        hotplug, follow), cow telling whether the storage has a copy-on-write
        layer (changes committed or rolled back with
        storage_commit/storage_rollback), hotplug whether it may be used
        while the target is on and follow whether it is attached to the
        target before power-on and switched back to the host after
        power-off."""
        storages = self._instance_list('storage', session)
        if not details:
            return storages
        return [(name, driver, default,
                 bool(self.storage_services[name].driver.has_cow()),
                 bool(self.storage_services[name].hotplug()),
                 bool(self.storage_services[name].follow()))
                for name, driver, default in storages]

    def storage_mount(self, part=None, readonly=False, session=None,
                      name=None, **kwargs):
        """Mount the part partition of the storage on the agent (all its
        file systems if None), returns the mount points."""
        return self._storage_service(name).mount(part, readonly, session)

    def storage_end_write(self, write, session=None, name=None, **kwargs):
        """End the write of an image started with storage_begin_write()
        (see StorageService.end_write())."""
        return self._storage_service(name).end_write(write)

    def storage_export(self, readonly=False, session=None, name=None,
                       **kwargs):
        """Export the storage to session (see StorageService.export()),
        returns the agent end of its NBD tunnel."""
        return self._storage_service(name).export(readonly, session)

    def storage_open(self, size=0, session=None, name=None, **kwargs):
        return self._storage_service(name).open(size, session)

    def storage_unmount(self, session=None, name=None, **kwargs):
        """Unmount the storage mounted on the agent (for all the sessions),
        returns whether it was mounted."""
        return self._storage_service(name).unmount(session)

    def storage_rollback(self, session=None, name=None, **kwargs):
        return self._storage_service(name).rollback(session)

    def storage_status(self, session=None, name=None, **kwargs):
        if name is None and \
                default_instance('storage', self.storage_services) is None:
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
        result = []
        for name, service in self.power_services.items():
            driver = service.driver
            result.append((name, driver.driver if driver is not None else '',
                           service.follow, service.status))
        return result

    def power_off(self, name, session=None, **kwargs):
        return self._power_service(name).off(session)

    def power_on(self, name, session=None, **kwargs):
        return self._power_service(name).on(session)

    def power_status(self, name, session=None, **kwargs):
        # the status recorded so far, at once: an operation switching the
        # outlet is not waited for
        return self._power_service(name).status

    def power_toggle(self, name, session=None, **kwargs):
        return self._power_service(name).toggle(session)

    # -- target power (MachinePower) and lock --------------------------------

    def is_lock_owner(self, session=None):
        """Whether session may use the target: it is not locked or locked
        by the owner of session (see Session.same_owner())."""
        lock = self._current_lock()
        return lock is None or lock.owner.same_owner(session)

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

    def _users(self, session):
        """(name, why) of the sessions of other owners than session using
        the target: active within the session timeout."""
        users = []
        seen_active = set()
        for s, idle in self.sessions.active_sessions(exclude=session):
            if s.name not in seen_active:
                seen_active.add(s.name)
                users.append((s.name, f"active {_idle_str(idle)} ago"))
        # each (name, why) once, in order
        return list(dict.fromkeys(users))

    def target_lock(self, duration=None, session=None, reason=None,
                    force=False, **kwargs):
        """Lock the target for session. Anonymous sessions may not lock it
        (KeyRequired). The lock is refused (TargetInUse) while sessions of
        other keys use the target (see _users()), unless force is set: the
        lock then ends their calls (their storage exports included). A lock
        held by another key is never taken over (False), renewing one's own lock is always
        allowed."""
        from mtda.access import KeyRequired, TargetInUse

        self.debug(3, f"server.target_lock(force={force})")

        result = False
        if self.session_ping(session):
            if session is None or session.anonymous:
                raise KeyRequired()
            reason = str(reason).strip() if reason else None
            lock = self._current_lock()
            if lock is not None and not lock.owner.same_owner(session):
                result = False
            else:
                if lock is None and not force:
                    users = self._users(session)
                    if users:
                        raise TargetInUse(users)
                duration = self._lock_duration(duration)
                if lock is not None and reason is None:
                    # renewed: the reason is kept unless a new one is given
                    reason = lock.reason
                self._set_lock(TargetLock(session,
                                          time.time() + duration * 60,
                                          reason))
                result = True

        self.debug(3, f"server.target_lock: {result}")
        return result

    def target_locked(self, session=None, **kwargs):
        self.debug(3, "server.target_locked()")
        self.session_ping(session)
        result = self._current_lock() is not None
        self.debug(3, f"server.target_locked: {result}")
        return result

    def target_owner(self, session=None, **kwargs):
        """Session owning the target lock (None if the target is not
        locked)."""
        self.debug(3, "server.target_owner()")
        self.session_ping(session)
        lock = self._current_lock()
        owner = lock.owner.name if lock is not None else None
        self.debug(3, f"server.target_owner: {owner}")
        return owner

    def target_owner_info(self, session=None, **kwargs):
        """(owner_name, remaining_seconds, reason) of the target lock."""
        return self.target_lock_info(session)[:3]

    def target_lock_info(self, session=None, **kwargs):
        """(owner_name, remaining_seconds, reason, mine) of the target lock,
        mine telling whether it is held by the key of session (the name of
        the owner may not be the one the client knows, e.g. the identity of
        its certificate with trust_proxy_identity). Read once, after an
        expired lock was released."""
        self._expire_lock()
        now = time.time()
        lock = self._current_lock(now)
        if lock is None:
            return None, 0, None, False
        remaining = max(0, int(round(lock.deadline - now)))
        return (lock.owner.name, remaining, lock.reason,
                lock.owner.same_owner(session))

    def target_owned(self, session=None, **kwargs):
        """Whether the target is locked by the key of session (see
        target_lock_info())."""
        return self.target_lock_info(session)[3]

    def target_unlock(self, session=None, **kwargs):
        self.debug(3, "server.target_unlock()")

        result = False
        if self.session_ping(session) and session is not None:
            lock = self.state.lock
            if lock is not None and lock.owner.same_owner(session):
                self._set_lock(None)
                result = True

        self.debug(3, f"server.target_unlock: {result}")
        return result

    def _lock_duration(self, duration):
        """Validated duration of a target lock (minutes): the lock timeout
        if None or 0, between 1 and MAX_LOCK_TIMEOUT (ValueError)."""
        if duration is None or duration == 0:
            duration = max(1, self.state.lock_timeout // 60)
        max_duration = CONSTS.DEFAULTS.MAX_LOCK_TIMEOUT
        if not isinstance(duration, int) or duration < 1 \
                or duration > max_duration:
            raise ValueError(
                f"duration must be between 1 and {max_duration} minutes")
        return duration

    def _current_lock(self, now=None):
        """Lock of the target (TargetLock), None if it is not locked: a
        lock whose deadline has passed is reported as unlocked, even if it
        was not released yet (see _expire_lock())."""
        lock = self.state.lock
        if lock is None:
            return None
        now = time.time() if now is None else now
        if now >= lock.deadline:
            return None
        return lock

    def _set_lock(self, new):
        """Make new (TargetLock or None) the lock of the target. Unlocking
        postpones an armed idle countdown to the full idle timeout from now
        (the target is powered off once the timeout elapsed after the lock
        ended). Calls _on_lock_change() if the owner changed."""
        state = self.state
        old = state.lock
        state.lock = new
        if new is None and old is not None:
            deadline = state.idle_deadline
            if deadline is not None:
                state.idle_deadline = max(
                    deadline, time.time() + state.idle_timeout)
        old_owner = old.owner if old is not None else None
        new_owner = new.owner if new is not None else None
        if old_owner != new_owner:
            self._on_lock_change(old_owner, new_owner)

    def _expire_lock(self):
        """Release the target lock if its deadline has passed."""
        lock = self.state.lock
        if lock is not None and time.time() >= lock.deadline:
            self._set_lock(None)

    def _on_lock_change(self, old_owner, new_owner):
        """Publish the change of the owner of the target lock (SESSION
        UNLOCKED / LOCKED, if its name changed) and end the calls of the
        other owners than the one that locked the target (once their lock
        is taken), their storage exports included."""
        old_name = old_owner.name if old_owner is not None else None
        new_name = new_owner.name if new_owner is not None else None
        if old_name != new_name:
            if old_name is not None:
                self.notify(CONSTS.EVENTS.SESSION,
                            f'{CONSTS.SESSION.UNLOCKED} {old_name}')
            if new_name is not None:
                self.notify(CONSTS.EVENTS.SESSION,
                            f'{CONSTS.SESSION.LOCKED} {new_name}')
        if new_owner is None or new_owner.same_owner(old_owner):
            return

        def worker():
            self.call_registry.cancel(lambda k: k != new_owner.key_id)

        threading.Thread(target=worker, daemon=True).start()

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
        normalize_sections(parser, self.warn)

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

        # drivers, then the services owning them
        self._build_services(self.machine.load(parser))
        if parser.has_section('environment'):
            self.load_environment(parser)
        for service in self.services:
            service.load_config(parser)
        self.machine.power.load_config(parser)

        # web-based UI
        if parser.has_section('www'):
            self.load_www_config(parser)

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
        self.state.lock_timeout = int(parser.get(
            s, "lock", fallback=CONSTS.DEFAULTS.LOCK_TIMEOUT)) * 60
        self.sessions.set_timeout(int(parser.get(
            s, "session", fallback=CONSTS.DEFAULTS.SESSION_TIMEOUT)) * 60)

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

        if self.machine.probe() is False:
            return False
        if self.storage_services:
            StorageService.cleanup_leftovers(self)
        if self.machine.activate() is False:
            return False
        for service in self.services:
            service.start()
        # subscribed after the services: they handle session events (e.g.
        # release the storages of inactive sessions) before they are published
        self._subscribe()
        # services are ready for the initial power state of the target
        try:
            self.machine.start()
        except PowerError as e:
            self.error(f'cannot start: {e}')
            self.stop()
            return False

        self.sessions.start()
        return True

    def _subscribe(self):
        """Publish the session events, expire the target lock and monitor
        the system on each check of the sessions."""
        def publish(info):
            self.notify(CONSTS.EVENTS.SESSION, info)

        self._subscriptions = [
            self.sessions.subscribe(
                on_active=lambda s: publish(f"{CONSTS.SESSION.ACTIVE} {s}"),
                on_inactive=lambda s: publish(
                    f"{CONSTS.SESSION.INACTIVE} {s}"),
                on_none=lambda: publish(CONSTS.SESSION.NONE),
                on_running=lambda: publish(CONSTS.SESSION.RUNNING),
                on_tick=self._expire_lock),
            self.sessions.subscribe(on_tick=self._system_monitor),
        ]

    def _unsubscribe(self):
        subscriptions, self._subscriptions = self._subscriptions, []
        for subscription in subscriptions:
            subscription.cancel()

    def stop(self):
        self.debug(3, "server.stop()")

        self.sessions.stop()
        self.machine.stop()
        for service in reversed(self.services):
            service.stop()
        self._unsubscribe()
        self.machine.deactivate()

        # Unblock any active Subscribe streams
        with self._subscriber_lock:
            for q, _ in self._subscribers:
                q.put(None)  # sentinel: tell reader to exit
            self._subscribers.clear()

    # -- sessions ------------------------------------------------------------

    def session_ping(self, session=None):
        """Record the activity of session and expire the target lock of an
        inactive owner, returns whether the agent is started."""
        self.debug(4, f"server.session_ping({session})")

        self.sessions.ping(session)
        self._expire_lock()
        result = self.sessions.running

        self.debug(4, f"server.session_ping: {result}")
        return result

    def _system_monitor(self):
        loadavg = 0.0
        with open('/proc/loadavg') as f:
            stats = f.readline().split()
            loadavg = stats[0]
        memory = self.system_info.memory()
        if memory is None:
            self.notify(CONSTS.EVENTS.SYSTEM, f'{loadavg}')
        else:
            used, total = memory
            self.notify(CONSTS.EVENTS.SYSTEM, f'{loadavg} {used} {total}')
