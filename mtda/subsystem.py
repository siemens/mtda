# ---------------------------------------------------------------------------
# Subsystems (device drivers) of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import abc
import configparser
import importlib
import re
import subprocess
from dataclasses import dataclass

# Local imports
from mtda.machine.power import TargetHooks
from mtda.utils import wait_for_paths


class Subsystem(TargetHooks, abc.ABC):
    """Base class of the MTDA device drivers.

    Each kind of subsystem (power, console, storage...) has an abstract
    base class naming its kind, e.g.::

        class PowerController(Subsystem, kind='power'):

    Drivers derive from it and name the driver they implement, which
    registers them for lookup() (the driver must match the module name,
    i.e. the driver lives in mtda/<kind>/<driver>.py)::

        class GpioPowerController(PowerController, driver='gpio'):

    A driver is created with the agent it calls back into ("mtda"), its
    configuration section and its role (the subsystem name, e.g.
    "console"); its name is the name of the instance (e.g. "debug" for a
    console configured in [console.debug]) and defaults to the role.
    setup() then configures it. Drivers only deal with their device: the
    policy applied on top of them (sessions, locking, events...) is
    implemented by the services of the agent (see mtda.services).

    Drivers of virtual targets declare the type of machine they require
    (e.g. machine = 'qemu'), see mtda.machine. Drivers of kinds having
    named instances (see Spec) that may only be configured once declare
    single_instance = True."""

    kind = None
    driver = None
    machine = None
    single_instance = False

    _registry = {}

    def __init_subclass__(cls, kind=None, driver=None, **kwargs):
        super().__init_subclass__(**kwargs)
        if kind is not None:
            cls.kind = kind
        if driver is not None:
            cls.driver = driver
            Subsystem._registry[(cls.kind, driver)] = cls

    def __init__(self, mtda, config=None, role=None):
        self.mtda = mtda
        self.config = dict(config) if config is not None else {}
        # the whole configuration, for drivers using other sections
        self.parser = getattr(config, 'parser', None)
        self.role = role or self.kind
        self.name = self.role

    def setup(self):
        """Configure the driver from its configuration section."""
        self.pre_configure()
        result = self.configure(self.config)
        self.post_configure()
        return result

    def pre_configure(self):
        """Called by setup() before configure()."""

    @abc.abstractmethod
    def configure(self, conf):
        """Configure the driver from the provided settings."""

    def post_configure(self):
        """Called by setup() after configure()."""

    def devices(self):
        """Device nodes the driver needs before it is probed; the agent
        waits for them (see device-wait-timeout). Only uses the settings
        parsed in configure()."""
        return []

    @abc.abstractmethod
    def probe(self):
        """Check the presence of the device (quick check, the devices of
        the driver were waited for, see devices())."""

    def activate(self):
        """Called when the agent starts (after all drivers were probed),
        sets the device of the driver up. Raises (or returns False) if it
        could not be set up."""

    def deactivate(self):
        """Called when the agent stops."""


def lookup(kind, driver):
    """Return the driver class implementing the given driver of a kind of
    subsystem. Its module is only imported here, so the dependencies of
    drivers that are not configured are never loaded."""
    module = f'mtda.{kind}.{driver}'
    importlib.import_module(module)
    try:
        return Subsystem._registry[(kind, driver)]
    except KeyError:
        raise ImportError(f'{module} does not provide a driver for {kind}') \
            from None


@dataclass(frozen=True)
class Spec:
    """A subsystem of the agent: its name (configuration section, agent
    attribute and role given to the driver), the kind of driver it uses
    (package the drivers are loaded from), whether it has named
    instances and whether [<name>] configures a default instance."""
    name: str
    kind: str
    instances: bool = False
    default: bool = True
    label: str = None


# Drivers are created, probed and activated in this order (after the backend
# of the machine, see mtda.machine) and deactivated in reverse order. Drivers
# do not depend on each other: the endpoints of the drivers of virtual
# targets are given to them by the machine.
SUBSYSTEMS = (
    Spec('power', 'power', instances=True, default=False,
         label='power outlets'),
    Spec('console', 'console', instances=True),
    Spec('storage', 'storage', instances=True),
    Spec('network', 'network'),
    Spec('keyboard', 'keyboard'),
    Spec('mouse', 'mouse'),
    Spec('video', 'video'),
    Spec('assistant', 'assistant'),
)

_ORDER = {spec.name: index for index, spec in enumerate(SUBSYSTEMS)}

DEFAULT_INSTANCE = 'primary'
INSTANCE_NAME = re.compile(r'[A-Za-z0-9_-]+')
DRIVER_NAME = re.compile(r'[a-z][a-z0-9_]*')


def is_subsystem_section(name):
    """Whether name is a section of a subsystem (its name or
    <name>.<instance> for subsystems having instances)."""
    for spec in SUBSYSTEMS:
        if name == spec.name:
            return True
        if spec.instances and name.startswith(f'{spec.name}.'):
            return True
    return False


def instance_section(kind, name):
    """Configuration section of the name instance of kind: [<kind>] for the
    default instance (named 'primary'), [<kind>.<name>] for the others."""
    return kind if name in (DEFAULT_INSTANCE, kind) else f'{kind}.{name}'


def instance_sections(parser, kind, default=True, label=None):
    """(name, section name) of the instances of kind configured in parser
    ([<kind>] and [<kind>.<name>]), in configuration order. Raises
    RuntimeError on invalid sections."""
    result = []
    for section in parser.sections():
        if section == kind:
            if not default:
                what = label or f'{kind} instances'
                raise RuntimeError(
                    f'invalid {kind} section [{section}]: {what} are '
                    f'configured in [{kind}.<name>]')
            result.append((DEFAULT_INSTANCE, section))
        elif section.startswith(f'{kind}.'):
            name = section[len(kind) + 1:]
            if INSTANCE_NAME.fullmatch(name) is None:
                raise RuntimeError(f'invalid {kind} section [{section}]: '
                                   'names may only use letters, digits, '
                                   '"_" and "-"')
            if name in (DEFAULT_INSTANCE, kind):
                if not default:
                    raise RuntimeError(f'invalid {kind} section '
                                       f'[{section}]: reserved name')
                raise RuntimeError(f'invalid {kind} section [{section}]: '
                                   f'use [{kind}] for the default {kind}')
            result.append((name, section))
    return result


def default_instance(kind, names):
    """Name of the default instance of kind among names: 'primary' if configured,
    None if there is none."""
    return DEFAULT_INSTANCE if DEFAULT_INSTANCE in names else None


class SubsystemManager:
    """Creates the configured drivers and holds them by subsystem name, the
    drivers of subsystems having instances (see Spec) by instance name.

    Drivers are registered with the power of the machine (if given, see
    mtda.machine.power.MachinePower) to take part in the lifecycle of the
    target (see mtda.machine.power.TargetHooks). The configuration of a driver
    may be resolved (see mtda.machine.backend.Backend.resolve) before it
    is created."""

    def __init__(self, mtda, machine_power=None, resolve=None):
        self.mtda = mtda
        self.machine_power = machine_power
        self.resolve = resolve
        self._drivers = {}
        self._instances = {spec.name: {} for spec in SUBSYSTEMS
                           if spec.instances}

    def __iter__(self):
        return iter([driver for _, driver in self.items()])

    def items(self):
        """(name, driver) pairs in SUBSYSTEMS order, instances being named
        after their configuration section."""
        result = []
        for spec in SUBSYSTEMS:
            if spec.instances:
                result.extend((instance_section(spec.name, name), driver)
                              for name, driver
                              in self._instances[spec.name].items())
            elif spec.name in self._drivers:
                result.append((spec.name, self._drivers[spec.name]))
        result.extend(item for item in self._drivers.items()
                      if item[0] not in _ORDER)
        return result

    def instances(self, name):
        """Drivers of the instances of the name subsystem by instance name,
        in configuration order."""
        return self._instances[name]

    def default_instance(self, name):
        """Name of the default instance of the name subsystem, None if it
        is not configured."""
        return default_instance(name, self._instances[name])

    @property
    def consoles(self):
        """Console drivers by name, in configuration order."""
        return self.instances('console')

    @property
    def storages(self):
        """Storage drivers by name, in configuration order."""
        return self.instances('storage')

    def get(self, name):
        """Driver of the name subsystem, of its default instance for
        subsystems having instances."""
        if name in self._instances:
            return self._instances[name].get(DEFAULT_INSTANCE)
        return self._drivers.get(name)

    def set(self, name, driver, instance=None):
        """Set (remove if None) the driver of the name subsystem, of its
        instance (the default one if None) for subsystems having
        instances."""
        if name in self._instances:
            self._replace(self._instances[name], instance or DEFAULT_INSTANCE, driver)
        elif instance is not None:
            raise ValueError(f'{name} has no instances')
        else:
            self._replace(self._drivers, name, driver)

    def _replace(self, drivers, name, driver):
        previous = drivers.pop(name, None)
        if previous is not None and self.machine_power is not None:
            self.machine_power.unregister(previous)
        if driver is not None:
            drivers[name] = driver
            if self.machine_power is not None:
                self.machine_power.register(driver)

    def create(self, kind, section, role=None, name=None, resolve=None):
        """Create and configure a driver from a configuration section.
        name is the name of the instance (for subsystems having
        instances)."""
        driver_name = section.get('driver')
        if driver_name is None:
            raise configparser.NoOptionError('driver', section.name)
        cls = lookup(kind, driver_name)
        resolve = resolve or self.resolve
        conf = section
        if resolve is not None:
            conf = resolve(kind, name or role or kind, cls, section)
        driver = cls(self.mtda, conf, role)
        driver.parser = getattr(section, 'parser', None)
        if name is not None:
            driver.name = name
        driver.setup()
        return driver

    def load(self, parser, resolve=None):
        """Create the drivers of all configured subsystems."""
        if resolve is not None:
            self.resolve = resolve
        sections = {}
        for spec in SUBSYSTEMS:
            if spec.instances:
                sections[spec.name] = instance_sections(
                    parser, spec.name, default=spec.default,
                    label=spec.label)
        classes = self._check_drivers(parser, sections)
        for spec in SUBSYSTEMS:
            if spec.instances:
                self._check_single_instance(spec, parser,
                                            sections[spec.name], classes)
        for spec in SUBSYSTEMS:
            if spec.instances:
                for name, section in sections[spec.name]:
                    driver = self._load(spec.kind, parser[section],
                                        spec.name, name)
                    if driver is not None:
                        self.set(spec.name, driver, name)
            elif parser.has_section(spec.name):
                driver = self._load(spec.kind, parser[spec.name], spec.name)
                if driver is not None:
                    self.set(spec.name, driver)

    @staticmethod
    def _check_drivers(parser, sections):
        """Raise RuntimeError if any configured subsystem section has no
        driver or names an unknown or unloadable driver."""
        classes = {}
        for spec in SUBSYSTEMS:
            if spec.instances:
                names = [section for _, section in sections[spec.name]]
            elif parser.has_section(spec.name):
                names = [spec.name]
            else:
                continue
            for section in names:
                driver_name = parser[section].get('driver')
                if driver_name is None:
                    raise RuntimeError(f'[{section}]: no driver configured')
                key = (spec.kind, driver_name)
                if key in classes:
                    continue
                if DRIVER_NAME.fullmatch(driver_name) is None:
                    raise RuntimeError(
                        f"[{section}]: unknown {spec.kind} driver "
                        f"'{driver_name}'")
                module = f'mtda.{spec.kind}.{driver_name}'
                try:
                    classes[key] = lookup(spec.kind, driver_name)
                except ModuleNotFoundError as e:
                    if e.name == module:
                        raise RuntimeError(
                            f"[{section}]: unknown {spec.kind} driver "
                            f"'{driver_name}'") from None
                    raise RuntimeError(
                        f"[{section}]: {spec.kind} driver '{driver_name}' "
                        f"could not be loaded: {e}") from None
                except ImportError as e:
                    raise RuntimeError(
                        f"[{section}]: {spec.kind} driver '{driver_name}' "
                        f"could not be loaded: {e}") from None
        return classes

    @staticmethod
    def _check_single_instance(spec, parser, sections, classes):
        """Raise RuntimeError if a driver supporting a single instance is
        used by several sections."""
        users = {}
        for _, section in sections:
            driver_name = parser[section].get('driver')
            cls = classes[(spec.kind, driver_name)]
            if cls.single_instance is True:
                users.setdefault(driver_name, []).append(section)
        for driver_name, used_by in users.items():
            if len(used_by) > 1:
                sections = ', '.join(f'[{s}]' for s in used_by)
                raise RuntimeError(f"driver '{driver_name}' supports a "
                                   f"single {spec.name}, found: {sections}")

    def _load(self, kind, section, role, name=None):
        label = section.name
        try:
            return self.create(kind, section, role, name)
        except RuntimeError:
            self.mtda.error(f"configuration of {label} failed!")
        return None

    def wait_for_devices(self, timeout):
        """Wait (up to timeout seconds for all of them) for the device
        nodes of all drivers (see Subsystem.devices()), returns False if
        some are still missing."""
        users = {}
        for name, driver in self.items():
            for path in driver.devices() or ():
                users.setdefault(path, (name, driver))
        if not users:
            return True
        missing = wait_for_paths(list(users), timeout, self.mtda.debug)
        for path in missing:
            name, driver = users[path]
            self.mtda.error(f"device {path} of the {name} "
                            f"({driver.driver}) not found after "
                            f"{timeout}s")
        return not missing

    def probe(self):
        """Probe all drivers, returns False if one of them failed."""
        for name, driver in self.items():
            if driver.probe() is False:
                self.mtda.error(f"probe of the {name} "
                                f"({driver.driver}) failed!")
                return False
        return True

    def activate(self):
        """Activate all drivers, returns False if one of them failed (the
        drivers activated before it are deactivated)."""
        activated = []
        for name, driver in self.items():
            try:
                result = driver.activate()
            except (OSError, RuntimeError, ValueError,
                    subprocess.CalledProcessError) as e:
                self.mtda.error(f"activation of the {name} "
                                f"({driver.driver}) failed: {e}")
                result = False
            else:
                if result is False:
                    self.mtda.error(f"activation of the {name} "
                                    f"({driver.driver}) failed!")
            if result is False:
                for other in reversed(activated):
                    self._deactivate(other)
                return False
            activated.append((name, driver))
        return True

    def _deactivate(self, item):
        name, driver = item
        try:
            driver.deactivate()
        except (OSError, RuntimeError, ValueError,
                subprocess.CalledProcessError) as e:
            self.mtda.error(f"deactivation of the {name} "
                            f"({driver.driver}) failed: {e}")

    def deactivate(self):
        for driver in reversed(list(self)):
            driver.deactivate()
