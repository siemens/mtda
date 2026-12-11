# ---------------------------------------------------------------------------
# Support for USB Composite
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import abc
import atexit
import copy
import errno
import os
import stat
import threading
from dataclasses import dataclass

import mtda.constants as CONSTS
from mtda.state import what


# -- declarations of the functions -------------------------------------------
#
# What a UsbFunction driver needs from the gadget (plain data, see
# UsbFunction.usb_function()): the gadget is built from them by the machine.

@dataclass(frozen=True)
class ConsoleFunction:
    """Serial console (ACM function) of the name console."""
    name: str


@dataclass(frozen=True)
class StorageFunction:
    """Removable mass storage (single LUN) of the name storage, exposing
    medium_path (device or file) to the target when inserted."""
    name: str
    medium_path: str


@dataclass(frozen=True)
class NetworkFunction:
    """Network interface (NCM function)."""


@dataclass(frozen=True)
class KeyboardFunction:
    """HID keyboard."""


@dataclass(frozen=True)
class MouseFunction:
    """HID mouse (absolute pointer)."""


# -- handles -----------------------------------------------------------------
#
# What a UsbFunction driver gets back for its declaration (see
# UsbFunction.bind_usb()): only what it needs of its own function.

class ConsoleHandle:
    """Handle of a console function: tty is the device node of the serial
    port of the agent (/dev/ttyGS<n>)."""

    def __init__(self, tty):
        self.tty = tty


class StorageHandle:
    """Handle of a storage function."""

    def __init__(self, gadget, name):
        self._gadget = gadget
        self.name = name

    def set_medium(self, inserted, force=False):
        """Insert the medium of the storage in its removable mass storage
        function or eject it, at once if the gadget is installed (otherwise
        when it gets installed). Returns False if that failed or the target
        prevents the removal of the medium (e.g. while it has it
        mounted). With force, the medium is ejected even if the target
        prevents its removal (once it is off: the target may not have
        released it)."""
        return self._gadget._set_medium(self.name, inserted, force)

    @property
    def attached(self):
        """Whether the medium could be inserted when the gadget was last
        installed, None if it was not to be inserted (or the gadget was
        not installed since)."""
        return self._gadget._attached.get(self.name)


class NetworkHandle:
    """Handle of the network function: path is its configfs directory
    (where the kernel reports ifname and host_addr)."""

    def __init__(self, gadget, function):
        self._gadget = gadget
        self._function = function

    @property
    def path(self):
        return os.path.join(self._gadget.path, "functions", self._function)


class HidHandle:
    """Handle of a HID function (keyboard or mouse): device is the node
    created for it when the gadget is installed."""

    def __init__(self, device):
        self.device = device


class UsbFunction(abc.ABC):
    """Mixin for drivers implemented as a function of the USB composite
    gadget of the machine (e.g. a console over USB serial or a HID
    keyboard):

        class HidKeyboardController(UsbFunction, KeyboardController,
                                    driver='hid'):

    Drivers declare the function they need (usb_function(), from their
    configuration). The machine builds the gadget from the declarations
    once all drivers are configured and gives each driver the handle of
    its function (bind_usb(), kept as self.usb). The gadget is installed
    before the target is powered on and removed once it is powered off or
    the power on failed, see mtda.machine.power."""

    usb = None

    @abc.abstractmethod
    def usb_function(self):
        """Declaration of the function of the driver (e.g.
        ConsoleFunction), only depends on its configuration."""

    def bind_usb(self, handle):
        """Called by the machine once the gadget was built, with the handle
        of the function of the driver."""
        self.usb = handle

    def gadget_installed(self):
        """Called once the gadget was installed, before the target is
        powered on."""

    def gadget_removed(self):
        """Called before the gadget is removed: once the target was powered
        off or when the power on failed (also if gadget_installed() was not
        called or failed). Should tolerate partial setups."""


def build_gadget(ctx, drivers):
    """USB composite gadget providing the functions of the UsbFunction
    drivers among drivers (in their order), each bound to the handle of its
    function; None if there is none. Raises ValueError if functions
    conflict (see CompositeGadget)."""
    drivers = [d for d in drivers if isinstance(d, UsbFunction)]
    if not drivers:
        return None
    declarations = [d.usb_function() for d in drivers]
    gadget = CompositeGadget(ctx, declarations)
    for driver, declaration in zip(drivers, declarations):
        driver.bind_usb(gadget.handle(declaration))
    return gadget


class CompositeGadget:
    """USB composite gadget (configured through configfs) providing the
    declared USB functions to the target.

    Built by the machine (see mtda.machine.Machine.load()) from the
    declarations of its UsbFunction drivers, which only get the handle of
    their function (handle()). Its layout is fixed once built. The
    machine resets it when activated and removes it when deactivated; its
    power installs it before the target is powered on and removes it
    once the target is powered off (see mtda.machine.power)."""

    vendor_id = "0x1d6b"  # Linux Foundation
    product_id = "0x0104"  # Multifunction Composite Gadget
    serialnumber = "mtda-2020"
    manufacturer = "Siemens Digital Industries Software"
    product = "USB functions for Multi-Tenant Device Access"
    lang = "0x409"  # english

    path = "/sys/kernel/config/usb_gadget/" + product.lower().replace(" ", "_")
    sysfs_block = "/sys/class/block"

    def __init__(self, ctx, declarations=()):
        """Gadget providing the declared functions (see ConsoleFunction,
        StorageFunction...). Raises ValueError on duplicates (e.g. two
        keyboards or two storages of the same name)."""
        self.ctx = ctx
        self.lock = threading.Lock()
        self.installed = False
        # functions of the gadget by key ("network", "keyboard", "mouse",
        # "console:<name>", "storage:<name>"), in creation order
        self.functions = {}
        # storages by name: their device or file ("file") and whether
        # their medium is inserted ("medium")
        self._storages = {}
        # whether the medium of the storages to insert could be attached
        # when the gadget was last installed (by storage name)
        self._attached = {}
        self._handles = {}
        self._atexit = False
        self._build(list(declarations))

    def debug(self, level, msg):
        self.ctx.debug(level, msg)

    def _build(self, declarations):
        # the fixed functions come first (as when they were part of the
        # template of the gadget), then consoles and storages in
        # declaration order
        fixed = (NetworkFunction, KeyboardFunction, MouseFunction)
        ordered = [d for d in declarations if isinstance(d, fixed)] + \
            [d for d in declarations if not isinstance(d, fixed)]
        for declaration in ordered:
            key, function, handle = self._function(declaration)
            if key in self.functions:
                raise ValueError(f"USB function {key} declared twice")
            self.functions[key] = function
            self._handles[declaration] = handle
            self.debug(2, f"composite: {key} provided as {function['name']}")

    def _function(self, declaration):
        """(key, function, handle) of a declaration."""
        if isinstance(declaration, NetworkFunction):
            function = copy.deepcopy(NCM_FUNCTION)
            return ('network', function,
                    NetworkHandle(self, function['name']))
        if isinstance(declaration, KeyboardFunction):
            return ('keyboard', copy.deepcopy(KBD_FUNCTION),
                    HidHandle(CONSTS.USB.HID_KEYBOARD))
        if isinstance(declaration, MouseFunction):
            return ('mouse', copy.deepcopy(MOUSE_FUNCTION),
                    HidHandle(CONSTS.USB.HID_MOUSE))
        if isinstance(declaration, ConsoleFunction):
            # the kernel numbers /dev/ttyGS<n> in the order the serial-type
            # (acm/gser/obex) functions are created, not after their name:
            # consoles are the only such functions of the gadget and are
            # created in declaration order, so <n> matches their index
            key = f'console:{declaration.name}'
            index = len([k for k in self.functions
                         if k.startswith('console:')])
            return (key, {"name": f"acm.GS{index}"},
                    ConsoleHandle(f"/dev/ttyGS{index}"))
        if isinstance(declaration, StorageFunction):
            # the function of the first storage keeps the name it had when
            # a single storage was supported (mass_storage.usb0)
            key = f'storage:{declaration.name}'
            index = len([k for k in self.functions
                         if k.startswith('storage:')])
            if key not in self.functions:
                self._storages[declaration.name] = {
                    'file': declaration.medium_path, 'medium': False}
            return (key, {"name": f"mass_storage.usb{index}"},
                    StorageHandle(self, declaration.name))
        raise ValueError(f"unsupported USB function {declaration!r}")

    def handle(self, declaration):
        """Handle of the function of a declaration given to the gadget."""
        return self._handles[declaration]

    def install(self):
        """Create the configfs tree of the functions and bind the gadget
        to the UDC, returns True if it was installed (False if no UDC is
        available). Also removed when the agent exits (atexit)."""
        self.debug(3, "composite.install()")

        with self.lock:
            result = self._install()

        self.debug(3, f"composite.install(): {result}")
        return result

    def remove(self):
        """Unbind the gadget from the UDC and remove its configfs tree
        (tolerates a gadget that is not installed)."""
        self.debug(3, "composite.remove()")

        with self.lock:
            result = self._remove()

        self.debug(3, f"composite.remove(): {result}")
        return result

    def reset(self):
        """Reset the USB composite gadget subsystem: detach UDC, clean
        up any stale configfs gadget state, and reset internal state."""
        self.debug(2, "composite.reset()")
        with self.lock:
            self._remove()
            for storage in self._storages.values():
                storage['medium'] = False
            self.installed = False
            gadget_base = os.path.dirname(self.path)
            if os.path.exists(gadget_base):
                for name in os.listdir(gadget_base):
                    if "multi-tenant_device_access" in name:
                        self.debug(2, "composite.reset(): "
                                      f"cleaning stale gadget {name}")
                        self._remove_path(os.path.join(gadget_base, name))
        return True

    def _set_medium(self, name, inserted, force=False):
        """See StorageHandle.set_medium()."""
        self.debug(3, f"composite.set_medium({name}, {inserted}, {force})")

        with self.lock:
            storage = self._storages[name]
            result = True
            if self.installed is True:
                if force and not inserted:
                    result = self._force_eject(name)
                else:
                    result = self._load_medium(name, inserted)
            if result is True:
                storage['medium'] = inserted

        self.debug(3, f"composite.set_medium(): {result}")
        return result

    def _lun(self, name):
        function = self.functions[f'storage:{name}']['name']
        return f"{self.path}/functions/{function}/lun.0/"

    @classmethod
    def _is_storage_ready(cls, path):
        if not path or not os.path.exists(path):
            return False
        try:
            st = os.stat(path)
            if stat.S_ISBLK(st.st_mode):
                name = os.path.basename(os.path.realpath(path))
                sysfs_size = f"{cls.sysfs_block}/{name}/size"
                if os.path.exists(sysfs_size):
                    with open(sysfs_size) as f:
                        if int(f.read().strip()) == 0:
                            return False
                return True
            elif stat.S_ISREG(st.st_mode):
                return st.st_size > 0
        except (OSError, ValueError):
            return False
        return True

    def _load_medium(self, name, inserted):
        file = self._storages[name]['file']
        if inserted and not self._is_storage_ready(file):
            state = 'not found' if not file or not os.path.exists(file) \
                else 'not ready (0 bytes)'
            self.ctx.error(f"medium {file} of {what(name)} {state}, it "
                           "could not be attached to the target")
            return False

        # an empty line ejects the medium (an empty write would be ignored)
        medium = file if inserted else "\n"
        try:
            write(self._lun(name) + "file", medium)
        except OSError as e:
            if e.errno == errno.EBUSY:
                self.debug(1, "composite: the target prevents the removal of "
                              "the storage medium")
            elif inserted:
                self.ctx.error(f"medium {file} of {what(name)} could not be "
                               f"attached to the target: {e}")
            else:
                self.debug(1, "composite: failed to eject "
                              f"storage medium {file}: {e}")
            return False
        self.debug(2, f"composite: storage {name} medium "
                      f"{file if inserted else 'ejected'}")
        return True

    def _force_eject(self, name):
        """Eject the medium even if the target prevents its removal, with
        the forced_eject attribute of the LUN (Linux 5.19+), with a
        regular eject if it is not available."""
        forced_eject = self._lun(name) + "forced_eject"
        if not os.path.exists(forced_eject):
            self.debug(2, "composite: forced eject not supported")
            return self._load_medium(name, False)
        try:
            write(forced_eject, "1")
        except OSError as e:
            self.debug(1, "composite: failed to force the eject of "
                          f"storage medium {self._storages[name]['file']}: "
                          f"{e}")
            return False
        self.debug(2, f"composite: storage {name} medium ejected (forced)")
        return True

    def _enable(self):
        self.debug(3, "composite._enable()")

        instances = os.listdir("/sys/class/udc")
        result = False
        if instances:
            usbdrv = instances[0]
            udc = os.path.join(self.path, "UDC")
            result = write(udc, usbdrv) > 0
        else:
            self.debug(1, "composite._enable(): "
                          "platform does not support udc")

        self.debug(3, f"composite._enable(): {result}")
        return result

    def _disable(self):
        udc = os.path.join(self.path, "UDC")
        if os.path.exists(udc):
            write(udc, "")
        return True

    @staticmethod
    def _create_node(spec, target):
        dev = open(spec).read().strip().split(':')
        dev = os.makedev(int(dev[0]), int(dev[1]))
        mode = 0o660
        if os.path.exists(target):
            os.unlink(target)
        os.mknod(target, stat.S_IFCHR | mode, dev)

    def _create_dirs(self):
        path = self.path
        for d in (path,
                  path + "/strings/" + self.lang,
                  path + "/configs/c.1/strings/" + self.lang):
            if not os.path.exists(d):
                os.makedirs(d)

    def _install(self):
        if self.installed is True:
            return True

        self._remove()
        self._attached = {}

        if not self.functions:
            # Nothing to install
            self.debug(2, "composite.install(): no functions")
            return True

        if self._atexit is False:
            atexit.register(self.remove)
            self._atexit = True
        path = self.path
        self._create_dirs()

        write(path + "/idVendor",  self.vendor_id)
        write(path + "/idProduct", self.product_id)
        write(path + "/bcdDevice", "0x0100")
        write(path + "/bcdUSB", "0x0200")

        strings = path + "/strings/" + self.lang + "/"
        write(strings + "serialnumber", self.serialnumber)
        write(strings + "manufacturer", self.manufacturer)
        write(strings + "product", self.product)

        strings = path + "/configs/c.1/strings/" + self.lang + "/"
        write(strings + "configuration", "Config 1: NCM network")
        write(path + "/configs/c.1/MaxPower", "250")

        self._create_functions()

        for name, storage in self._storages.items():
            # removable (like a card reader): the medium may be inserted and
            # ejected while the gadget is installed
            lun = self._lun(name)
            write(lun + "removable", "1")
            write(lun + "cdrom", "0")
            write(lun + "ro", "0")
            write(lun + "nofua", "0")
            if storage['medium'] is True:
                self._attached[name] = self._load_medium(name, True)

        for key, node in (('keyboard', CONSTS.USB.HID_KEYBOARD),
                          ('mouse', CONSTS.USB.HID_MOUSE)):
            function = self.functions.get(key)
            if function is not None:
                dev = f"{path}/functions/{function['name']}/dev"
                self._create_node(dev, node)

        self.installed = self._enable()
        return self.installed

    def _remove(self):
        self._remove_path(self.path)
        self.installed = False

    def _remove_path(self, path):
        if os.path.exists(path) is False:
            return

        udc = os.path.join(path, "UDC")
        if os.path.exists(udc):
            try:
                write(udc, "")
            except OSError:
                pass

        functions_path = os.path.join(path, "functions")
        functions = (os.listdir(functions_path)
                     if os.path.exists(functions_path) else [])

        # Eject all mass storage LUNs first to release any backing storage
        for function in functions:
            func_dir = os.path.join(functions_path, function)
            if os.path.isdir(func_dir):
                for entry in os.listdir(func_dir):
                    if entry.startswith("lun."):
                        try:
                            write(os.path.join(func_dir, entry, "file"), "\n")
                        except OSError:
                            pass

        # Unlink configurations
        configs_path = os.path.join(path, "configs")
        if os.path.exists(configs_path):
            for cfg in os.listdir(configs_path):
                cfg_dir = os.path.join(configs_path, cfg)
                if not os.path.isdir(cfg_dir):
                    continue
                for function in functions:
                    link = os.path.join(cfg_dir, function)
                    try:
                        if os.path.islink(link) or os.path.exists(link):
                            os.unlink(link)
                    except OSError:
                        pass
                strings_dir = os.path.join(cfg_dir, "strings")
                if os.path.exists(strings_dir):
                    for s in os.listdir(strings_dir):
                        try:
                            os.rmdir(os.path.join(strings_dir, s))
                        except OSError:
                            pass
                    try:
                        os.rmdir(strings_dir)
                    except OSError:
                        pass
                try:
                    os.rmdir(cfg_dir)
                except OSError:
                    pass

        # Remove function directories
        for function in functions:
            func_dir = os.path.join(functions_path, function)
            try:
                if os.path.exists(func_dir):
                    os.rmdir(func_dir)
            except OSError:
                pass
        try:
            if os.path.exists(functions_path):
                os.rmdir(functions_path)
        except OSError:
            pass

        # Remove config directories
        try:
            if os.path.exists(configs_path):
                os.rmdir(configs_path)
        except OSError:
            pass

        # Remove gadget string directories
        strings_path = os.path.join(path, "strings")
        if os.path.exists(strings_path):
            for s in os.listdir(strings_path):
                try:
                    os.rmdir(os.path.join(strings_path, s))
                except OSError:
                    pass
            try:
                os.rmdir(strings_path)
            except OSError:
                pass

        # Remove gadget root directory
        try:
            os.rmdir(path)
        except OSError:
            pass

        for dev in [CONSTS.USB.HID_KEYBOARD, CONSTS.USB.HID_MOUSE]:
            try:
                if os.path.exists(dev):
                    os.unlink(dev)
            except OSError:
                pass

    def _create_functions(self):
        for function in self.functions.values():
            name = function['name']
            self.debug(2, f"composite._create_functions: creating {name}")
            path = self.path + "/functions/" + name
            if not os.path.exists(path):
                os.makedirs(path)
            if 'protocol' in function:
                write(path + "/protocol", function['protocol'])
            if 'subclass' in function:
                write(path + "/subclass", function['subclass'])
            if 'report_length' in function:
                write(path + "/report_length", function['report_length'])
            if 'report_desc' in function:
                write(path + "/report_desc", function['report_desc'], "wb")
            config = self.path + "/configs/c.1/" + name
            if not os.path.exists(config):
                os.symlink(path, config, True)


def write(filename, content, mode="w"):
    with open(filename, mode) as fp:
        if type(content) is str:
            return fp.write(content)
        if type(content) is list:
            return fp.write(bytearray(content))


# Templates of the fixed functions (each gadget works on a copy)

# NCM rather than ECM: since Linux 6.4, an ECM function suspended before
# the host activated it is left marked as suspended when the host resets
# the bus (e.g. firmware handing over to the OS) and never transmits.
NCM_FUNCTION = {
    "name": "ncm.usb0",
}

KBD_FUNCTION = {
    "name": "hid.usb0",
    "protocol": "1",
    "subclass": "1",
    "report_length": "8",
    "report_desc": [
        0x05, 0x01,  # USAGE_PAGE (Generic Desktop)
        0x09, 0x06,  # USAGE (Keyboard)
        0xa1, 0x01,  # COLLECTION (Application)
        0x05, 0x07,  # USAGE_PAGE (Keyboard)
        0x19, 0xe0,  # USAGE_MINIMUM (Keyboard LeftControl)
        0x29, 0xe7,  # USAGE_MAXIMUM (Keyboard Right GUI)
        0x15, 0x00,  # LOGICAL_MINIMUM (0)
        0x25, 0x01,  # LOGICAL_MAXIMUM (1)
        0x75, 0x01,  # REPORT_SIZE (1)
        0x95, 0x08,  # REPORT_COUNT (8)
        0x81, 0x02,  # INPUT (Data,Var,Abs)
        0x95, 0x01,  # REPORT_COUNT (1)
        0x75, 0x08,  # REPORT_SIZE (8)
        0x81, 0x01,  # INPUT (Cnst,Var,Abs) // 0x03
        0x95, 0x05,
        0x75, 0x01,
        0x05, 0x08,
        0x19, 0x01,
        0x29, 0x05,
        0x91, 0x02,
        0x95, 0x01,
        0x75, 0x03,
        0x91, 0x01,  # 0x03
        0x95, 0x06,  # REPORT_COUNT (6)
        0x75, 0x08,  # REPORT_SIZE (8)
        0x15, 0x00,  # LOGICAL_MINIMUM (0)
        0x25, 0x65,  # LOGICAL_MAXIMUM (101)
        0x05, 0x07,  # USAGE_PAGE (Keyboard)
        0x19, 0x00,  # USAGE_MINIMUM (Reserved (no event indicated))
        0x29, 0x65,  # USAGE_MAXIMUM (Keyboard Application)
        0x81, 0x00,  # INPUT (Data,Ary,Abs)
        0xc0
    ]
}

MOUSE_FUNCTION = {
    "name": "hid.usb1",
    "protocol": "0",
    "subclass": "0",
    "report_length": "5",  # 1 byte buttons + 2x 16-bit absolute coords
    "report_desc": [
        0x05, 0x01,        # USAGE_PAGE (Generic Desktop)
        0x09, 0x02,        # USAGE (Mouse)
        0xa1, 0x01,        # COLLECTION (Application)
        0x09, 0x01,        # USAGE (Pointer)
        0xa1, 0x00,        # COLLECTION (Physical)
        0x05, 0x09,        # USAGE_PAGE (Button)
        0x19, 0x01,        # USAGE_MINIMUM (Button 1)
        0x29, 0x03,        # USAGE_MAXIMUM (Button 3)
        0x15, 0x00,        # LOGICAL_MINIMUM (0)
        0x25, 0x01,        # LOGICAL_MAXIMUM (1)
        0x95, 0x03,        # REPORT_COUNT (3)
        0x75, 0x01,        # REPORT_SIZE (1)
        0x81, 0x02,        # INPUT (Data,Var,Abs)
        0x95, 0x01,        # REPORT_COUNT (1)
        0x75, 0x05,        # REPORT_SIZE (5)
        0x81, 0x03,        # INPUT (Cnst,Var,Abs) ; padding
        0x05, 0x01,        # USAGE_PAGE (Generic Desktop)
        0x09, 0x30,        # USAGE (X)
        0x09, 0x31,        # USAGE (Y)
        0x16, 0x00, 0x00,  # LOGICAL_MINIMUM (0)
        0x26, 0xFF, 0x7F,  # LOGICAL_MAXIMUM (32767)
        0x75, 0x10,        # REPORT_SIZE (16)
        0x95, 0x02,        # REPORT_COUNT (2)
        0x81, 0x02,        # INPUT (Data,Var,Abs)
        0xc0,              # END_COLLECTION
        0xc0               # END_COLLECTION
    ]
}
