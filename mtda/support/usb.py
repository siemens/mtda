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

import atexit
import copy
import errno
import os
import stat
import threading
import mtda.constants as CONSTS
from mtda.state import what


class UsbFunction:
    """Mixin for drivers implemented as a function of the USB composite
    gadget of the agent (e.g. a console over USB serial or a HID keyboard):

        class HidKeyboardController(UsbFunction, KeyboardController,
                                    driver='hid'):

    Drivers register their function with the gadget when configured. The
    gadget is installed before the target is powered on (when at least
    one function driver is configured) and removed once it is powered off
    or the power on failed, see mtda.services.composite."""

    @property
    def gadget(self):
        return self.mtda.usb_gadget

    def gadget_installed(self):
        """Called once the gadget was installed, before the target is
        powered on."""

    def gadget_removed(self):
        """Called before the gadget is removed: once the target was powered
        off or when the power on failed (also if gadget_installed() was not
        called or failed). Should tolerate partial setups."""


class CompositeGadget:
    """USB composite gadget (configured through configfs) providing the
    registered USB functions to the target."""

    vendor_id = "0x1d6b"  # Linux Foundation
    product_id = "0x0104"  # Multifunction Composite Gadget
    serialnumber = "mtda-2020"
    manufacturer = "Siemens Digital Industries Software"
    product = "USB functions for Multi-Tenant Device Access"
    lang = "0x409"  # english

    path = "/sys/kernel/config/usb_gadget/" + product.lower().replace(" ", "_")
    sysfs_block = "/sys/class/block"

    def __init__(self, mtda):
        self.mtda = mtda
        self.lock = threading.Lock()
        self.functions = copy.deepcopy(FUNCTIONS)
        self.installed = False
        # registered storages by name: their device or file ("file") and
        # whether their medium is inserted ("medium")
        self._storages = {}
        # whether the medium of the storages to insert could be attached
        # when the gadget was last installed (by storage name)
        self.attached = {}
        self._atexit = False

    def debug(self, level, msg):
        self.mtda.debug(level, msg)

    def register(self, what, storage=None, name=None):
        """Register (and enable) a function: "console", "network",
        "keyboard", "mouse" or "storage" (storage being the device or file
        to expose).

        Each console (name, "console" if None) gets its own ACM function:
        their index (n of /dev/ttyGS<n>) follows the order consoles are
        registered in and is returned. Each storage (name, "storage" if
        None) gets its own mass storage function (mass_storage.usb<n>, n
        following the order storages are registered in)."""
        self.debug(3, f"composite.register('{what}')")

        with self.lock:
            if what == 'console':
                result = self._register_console(name or 'primary')
            elif what == 'storage':
                result = self._register_storage(name or 'primary', storage)
            else:
                result = self._register(what, storage)

        self.debug(3, f"composite.register(): {result}")
        return result

    def install(self):
        self.debug(3, "composite.install()")

        with self.lock:
            result = self._install()

        self.debug(3, f"composite.install(): {result}")
        return result

    def remove(self):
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

    def set_medium(self, inserted, name=None):
        """Insert the name storage ("storage" if None) registered with
        the gadget in its removable mass storage function or eject it, at
        once if the gadget is installed (otherwise when it gets installed).
        Returns False if the target prevents the removal of the medium (e.g.
        while it has it mounted)."""
        name = name or 'primary'
        self.debug(3, f"composite.set_medium({inserted}, {name})")

        with self.lock:
            storage = self._storages.get(name)
            if storage is None:
                self.debug(1, f"composite: storage {name} not registered")
                result = False
            else:
                result = True
                if self.installed is True:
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
            self.mtda.error(f"medium {file} of {what(name)} {state}, it "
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
                self.mtda.error(f"medium {file} of {what(name)} could not be "
                                f"attached to the target: {e}")
            else:
                self.debug(1, "composite: failed to eject "
                              f"storage medium {file}: {e}")
            return False
        self.debug(2, f"composite: storage {name} medium "
                      f"{file if inserted else 'ejected'}")
        return True

    def set_enabled(self, what, enabled, name=None):
        """Include a registered function in the gadget or not (applied
        when the gadget is installed). Consoles and storages are selected
        by name (the default one if None)."""
        if what in ('console', 'storage'):
            what = f'{what}:{name or "primary"}'
        with self.lock:
            function = self.functions.get(what)
            if function is not None and function['configured'] is True:
                function['enabled'] = enabled

    def _register_console(self, name):
        # the kernel numbers /dev/ttyGS<n> in the order the serial-type
        # (acm/gser/obex) functions are created, not after their name:
        # consoles are the only such functions of the gadget and are
        # created in registration order, so <n> matches their index
        key = f'console:{name}'
        consoles = [k for k in self.functions if k.startswith('console:')]
        if key in consoles:
            index = consoles.index(key)
        else:
            index = len(consoles)
            self.functions[key] = {
                "name": f"acm.GS{index}",
                "configured": False,
                "enabled": False
            }
        self.functions[key]['configured'] = True
        self.functions[key]['enabled'] = True
        self.debug(2, f"composite.register(): console {name} configured & "
                      f"enabled as {self.functions[key]['name']}")
        return index

    def _register_storage(self, name, file):
        # the function of the first storage keeps the name it had when a
        # single storage was supported (mass_storage.usb0)
        key = f'storage:{name}'
        if key not in self.functions:
            index = len([k for k in self.functions
                         if k.startswith('storage:')])
            self.functions[key] = {
                "name": f"mass_storage.usb{index}",
                "configured": False,
                "enabled": False
            }
            self._storages[name] = {'medium': False}
        self._storages[name]['file'] = file
        self.functions[key]['configured'] = True
        self.functions[key]['enabled'] = True
        self.debug(2, f"composite.register(): storage {name} configured & "
                      f"enabled as {self.functions[key]['name']}")
        return True

    def _register(self, what, storage):
        result = True
        if what in self.functions:
            self.functions[what]['configured'] = True
            self.functions[what]['enabled'] = True
            self.debug(2, "composite."
                          f"register(): {what} configured & enabled")
        else:
            self.debug(1, "composite.register(): "
                          "not supported")
            result = False

        return result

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
        self.attached = {}

        enabled = False
        for function in self.functions.values():
            if function['enabled'] is True:
                enabled = True
                break

        if enabled is False:
            # Nothing to install
            self.debug(2, "composite.install(): "
                          "no functions were enabled")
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
            if self.functions[f'storage:{name}']['enabled'] is not True:
                continue
            # removable (like a card reader): the medium may be inserted and
            # ejected while the gadget is installed
            lun = self._lun(name)
            write(lun + "removable", "1")
            write(lun + "cdrom", "0")
            write(lun + "ro", "0")
            write(lun + "nofua", "0")
            if storage['medium'] is True:
                self.attached[name] = self._load_medium(name, True)

        if self.functions['keyboard']['enabled'] is True:
            dev = path + "/functions/hid.usb0/dev"
            self._create_node(dev, CONSTS.USB.HID_KEYBOARD)

        if self.functions['mouse']['enabled'] is True:
            dev = path + "/functions/hid.usb1/dev"
            self._create_node(dev, CONSTS.USB.HID_MOUSE)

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
            if function['configured'] is False:
                continue
            if function['enabled'] is False:
                continue
            self.debug(2, "composite."
                          f"_create_functions: registering {name}")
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


# Functions the gadget may provide (each gadget works on a copy)

# NCM rather than ECM: since Linux 6.4, an ECM function suspended before
# the host activated it is left marked as suspended when the host resets
# the bus (e.g. firmware handing over to the OS) and never transmits.
NCM_FUNCTION = {
    "name": "ncm.usb0",
    "configured": False,
    "enabled": False
}

KBD_FUNCTION = {
    "name": "hid.usb0",
    "configured": False,
    "enabled": False,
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
    "configured": False,
    "enabled": False,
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

# Consoles and storages are registered dynamically ("console:<name>" and
# "storage:<name>", see CompositeGadget.register())
FUNCTIONS = {
    "network": NCM_FUNCTION,
    "keyboard": KBD_FUNCTION,
    "mouse": MOUSE_FUNCTION,
}
