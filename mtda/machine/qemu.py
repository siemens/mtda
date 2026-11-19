# ---------------------------------------------------------------------------
# QEMU machines of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import atexit
import json
import multiprocessing
import os
import pathlib
import psutil
import subprocess
import tempfile
import time
import uuid

# Local imports
import mtda.constants as CONSTS
from mtda.machine.backend import Backend
from mtda.constants import storage_suffix
from mtda.subsystem import default_instance, instance_sections
from mtda.support.qmp import QmpClient
from mtda.utils import Size, System

FIRMWARE_MODES = ('efi', 'legacy')
SUPPORTED_DISK_FORMATS = ('qcow2', 'raw')

# drivers talking to qemu over QMP get their own socket
QMP_CONSUMERS = ('storage', 'keyboard', 'mouse', 'video')

# QMP socket of the backend itself (power of the target)
QMP_MACHINE = 'machine'

STORAGE_BOOTINDEX = 100


def _runtime_dir():
    base = os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir())
    return os.path.join(base, "mtda-qemu")


class QemuBackend(Backend, type='qemu'):
    """A virtual target run by a qemu process.

    The process is started (paused) when the agent starts and lives as
    long as the agent: powering the target on resets and resumes it,
    powering it off pauses and resets it (over its own QMP socket). It is
    only restarted to switch the firmware (see firmware()).

    The endpoints of the qemu drivers are defined here and given to them
    as configuration settings (if not set explicitly): a QMP socket per
    driver ("qmp"), a pair of pipes per console ("pipe", serial ports
    numbered in the order of the consoles: the default console first,
    unless set with "index"), the VNC port of the video ("vnc") and the
    boot index of the USB storage device of each shared storage
    ("bootindex": 100 for the default storage, 101 and up for the others
    in configuration order)."""

    supports_firmware = True
    supports_power = True
    OPTIONS = ('executable', 'cpu', 'smp', 'model', 'memory', 'hostname',
               'swtpm', 'uuid', 'watchdog', 'vnc', 'ssh', 'runtime-dir',
               'state-dir')
    OPTION_PATTERNS = (r'disk\.\d+', r'disk\.\d+\.ephemeral')

    # where the selected firmware and the generated UUID are remembered
    # ("state-dir" setting)
    state_dir = "/var/lib/mtda"

    def __init__(self, mtda):
        super().__init__(mtda)
        self.executable = "kvm"
        self.cpu = None
        self.smp = None
        self.model = None
        self.memory = Size.to_bytes('512MiB')
        self.hostname = "mtda-kvm"
        self.swtpm = "/usr/bin/swtpm"
        self.uuid = None
        self.watchdog = None
        self.drives = []
        self.vnc = 5900
        self.ssh = 2222
        self.runtime_dir = _runtime_dir()
        self.efi_conf = {}
        self.legacy_conf = {}
        self.firmware_mode = None
        self.bios = None
        self.pflash_ro = None
        self.pflash_rw = None
        self.qmp_sockets = {}
        self._qmp = None
        self._consoles = []
        self._storage_bootindex = {}
        self.pidOfQemu = None
        self.pidOfSwTpm = None

    @property
    def firmware_state_file(self):
        return os.path.join(self.state_dir, "qemu-firmware")

    @property
    def uuid_file(self):
        return os.path.join(self.state_dir, "qemu-uuid")

    @property
    def swtpm_dir(self):
        return os.path.join(self.runtime_dir, "swtpm")

    @property
    def swtpm_sock(self):
        return os.path.join(self.swtpm_dir, "sock")

    @property
    def qemu_pid_file(self):
        return os.path.join(self.runtime_dir, "qemu.pid")

    @property
    def swtpm_pid_file(self):
        return os.path.join(self.runtime_dir, "swtpm.pid")

    # -- configuration -------------------------------------------------------

    def configure(self, parser):
        self.mtda.debug(3, "machine.qemu.configure()")

        # the endpoints are collected again by resolve()
        self.qmp_sockets = {}
        self._consoles = []

        # the default storage boots first
        names = [name for name, _ in instance_sections(parser, 'storage')]
        default = default_instance('storage', names)
        if default is not None:
            names.remove(default)
            names.insert(0, default)
        self._storage_bootindex = {name: STORAGE_BOOTINDEX + index
                                   for index, name in enumerate(names)}

        conf = parser['machine'] if parser.has_section('machine') else {}
        self.executable = conf.get('executable', self.executable)
        self.cpu = conf.get('cpu', self.cpu)
        if 'smp' in conf:
            self.smp = int(conf['smp'])
        self.model = conf.get('model', self.model)
        if 'memory' in conf:
            self.memory = Size.to_bytes(conf['memory'])
        self.hostname = conf.get('hostname', self.hostname)
        if 'swtpm' in conf:
            swtpm = conf['swtpm']
            self.swtpm = None if swtpm == 'none' else os.path.realpath(swtpm)
        elif self.swtpm is not None and os.path.exists(self.swtpm) is False:
            self.swtpm = None
        if 'uuid' in conf:
            try:
                self.uuid = str(uuid.UUID(conf['uuid']))
            except ValueError:
                raise ValueError(f"invalid UUID: {conf['uuid']}")
        self.watchdog = conf.get('watchdog', self.watchdog)
        self.vnc = int(conf.get('vnc', self.vnc))
        if self.vnc < 5900:
            raise ValueError(f"invalid VNC port {self.vnc} (must be >= 5900)")
        self.ssh = int(conf.get('ssh', self.ssh))
        self.runtime_dir = conf.get('runtime-dir', self.runtime_dir)
        self.state_dir = conf.get('state-dir', self.state_dir)

        self.qmp_sockets[QMP_MACHINE] = os.path.join(
            self.runtime_dir, f'qmp-{QMP_MACHINE}.sock')

        self.drives = []
        n = 0
        while f'disk.{n}' in conf:
            path = os.path.realpath(conf[f'disk.{n}'])
            ephemeral = conf.getboolean(f'disk.{n}.ephemeral', fallback=False)
            self.drives.append((path, ephemeral))
            n = n + 1

        self.configure_firmware(parser)

    def configure_firmware(self, parser):
        self.mtda.debug(3, "machine.qemu.configure_firmware()")

        if parser.has_section('efi'):
            self.efi_conf = dict(parser.items('efi'))
        if parser.has_section('legacy'):
            self.legacy_conf = dict(parser.items('legacy'))

        default = None
        if parser.has_section('firmware'):
            default = parser.get('firmware', 'default', fallback=None)
            if default is not None and default not in FIRMWARE_MODES:
                raise ValueError(f"unsupported firmware default: {default}")
            if default == 'efi' and not self.efi_conf:
                raise ValueError("firmware default is 'efi' but no [efi] "
                                 "section is configured")
        if default is None:
            # default to efi unless only legacy is configured
            default = 'legacy' if (self.legacy_conf and not self.efi_conf) \
                else 'efi'

        self.firmware_mode = self._load_firmware_state() or default
        self._apply_firmware(self.firmware_mode)

    def _load_firmware_state(self):
        if os.path.exists(self.firmware_state_file):
            with open(self.firmware_state_file, "r") as f:
                mode = f.read().strip()
                if mode in FIRMWARE_MODES:
                    return mode
        return None

    def _apply_firmware(self, mode):
        self.mtda.debug(3, f"machine.qemu._apply_firmware({mode})")

        if mode == 'efi':
            self.bios = None
            ro = self.efi_conf.get('pflash_ro')
            rw = self.efi_conf.get('pflash_rw')
            self.pflash_ro = os.path.realpath(ro) if ro else None
            self.pflash_rw = os.path.realpath(rw) if rw else None
        else:
            self.pflash_ro = None
            self.pflash_rw = None
            bios = self.legacy_conf.get('bios')
            self.bios = os.path.realpath(bios) if bios else None

    def resolve(self, kind, name, driver_cls, conf):
        conf = super().resolve(kind, name, driver_cls, conf)
        if getattr(driver_cls, 'machine', None) != self.type:
            return conf

        if kind == 'console':
            conf.setdefault('pipe', os.path.join(self.runtime_dir,
                                                 f'console-{name}'))
            index = conf.get('index')
            if index is not None:
                try:
                    index = int(index)
                except ValueError:
                    index = -1
                if index < 0:
                    raise ValueError(f"invalid index of console '{name}': "
                                     f"{conf['index']}")
            self._consoles.append((name, index, conf['pipe']))
            return conf

        endpoint = name
        if kind == 'storage':
            bootindex = self._storage_bootindex.get(name, STORAGE_BOOTINDEX)
            conf.setdefault('bootindex', str(bootindex))
            # storages are named instances: no clash with other drivers
            endpoint = f'storage{storage_suffix(name)}'
            conf.setdefault('file', os.path.join(
                self.state_dir, f'usb-storage{storage_suffix(name)}.img'))
        elif kind == 'video':
            conf.setdefault('vnc', str(self.vnc))
        elif kind not in QMP_CONSUMERS:
            return conf

        conf.setdefault('qmp', os.path.join(self.runtime_dir,
                                            f'qmp-{endpoint}.sock'))
        self.qmp_sockets[endpoint] = conf['qmp']
        return conf

    def serial_ports(self):
        """(name, pipe) of the console of each serial port, in order (None
        for unused ports)."""
        default = default_instance('console', [c[0] for c in self._consoles])
        consoles = sorted(self._consoles, key=lambda c: c[0] != default)
        slots = {}
        for name, index, pipe in consoles:
            if index is not None:
                if index in slots:
                    raise ValueError(f"consoles '{slots[index][0]}' and "
                                     f"'{name}' use the same index {index}")
                slots[index] = (name, pipe)
        index = 0
        for name, explicit, pipe in consoles:
            if explicit is None:
                while index in slots:
                    index += 1
                slots[index] = (name, pipe)
        count = max(slots) + 1 if slots else 0
        return [slots.get(n) for n in range(count)]

    def build_command(self, pidfile=None, vm_uuid=None):
        """Command line of qemu."""
        cmd = [self.executable, "-daemonize", "-S",
               "-m", str(int(self.memory / 1024**2))]
        for path in self.qmp_sockets.values():
            cmd += ["-qmp", f"unix:{path},server=on,wait=off"]
        for port in self.serial_ports():
            if port is None:
                cmd += ["-serial", "none"]
            else:
                name, pipe = port
                cmd += ["-chardev", f"pipe,id=con-{name},path={pipe}",
                        "-serial", f"chardev:con-{name}"]
        cmd += ["-device", "e1000,netdev=net0",
                "-netdev", f"user,id=net0,hostfwd=tcp::{self.ssh}-:22,"
                           f"hostname={self.hostname}",
                "-device", "qemu-xhci",
                "-device", "usb-tablet",
                "-vga", "virtio",
                # only reached through the video tunnels of the agent
                "-vnc", f"127.0.0.1:{self.vnc - 5900}",
                "-boot", "menu=on,splash-time=5000"]

        if self.bios is not None:
            cmd += ["-bios", self.bios]
        if self.cpu is not None:
            cmd += ["-cpu", self.cpu]
        if self.smp is not None:
            smp = multiprocessing.cpu_count() if self.smp == 0 else self.smp
            cmd += ["-smp", str(smp)]
        if self.model is not None:
            cmd += ["-machine", self.model]
        if self.pflash_ro is not None:
            cmd += ["-drive", "if=pflash,format=raw,readonly=on,"
                              f"file={self.pflash_ro}"]
        if self.pflash_rw is not None:
            cmd += ["-drive", f"if=pflash,format=raw,file={self.pflash_rw}"]
        for n, (drv, ephemeral) in enumerate(self.drives):
            # bootindex can't be passed inline on a -drive; split into
            # a backend (if=none) and an explicit ide-hd frontend instead.
            # Internal storage gets top priority (lowest index); user needs
            # to pick the USB drive from the firmware to boot from it.
            fmt = self._disk_format(drv) if os.path.exists(drv) else 'qcow2'
            drive = f"if=none,id=hd{n},format={fmt},file={drv}"
            if ephemeral:
                # writes go to a temporary overlay discarded by qemu
                drive += ",snapshot=on"
            cmd += ["-drive", drive,
                    "-device", f"ide-hd,drive=hd{n},bootindex={n}"]
        if self.watchdog is not None:
            cmd += ["-device", f"{self.watchdog},id=watchdog0"]
        if vm_uuid is not None:
            cmd += ["-uuid", vm_uuid]
        if self.swtpm is not None:
            cmd += ["-chardev", f"socket,id=chrtpm,path={self.swtpm_sock}",
                    "-tpmdev", "emulator,id=tpm0,chardev=chrtpm",
                    "-device", "tpm-tis,tpmdev=tpm0"]
        if pidfile is not None:
            cmd += ["-pidfile", pidfile]
        return cmd

    # -- life cycle ----------------------------------------------------------

    def probe(self):
        self.mtda.debug(3, "machine.qemu.probe()")

        if self.executable is None:
            self.mtda.error("qemu executable not specified!")
            return False
        try:
            subprocess.run([self.executable, "--version"], check=True,
                           stdout=subprocess.DEVNULL)
        except (OSError, subprocess.CalledProcessError):
            self.mtda.error(f"could not execute {self.executable}!")
            return False
        if self.swtpm is not None and os.path.exists(self.swtpm) is False:
            self.mtda.error(f"swtpm ({self.swtpm}) could not be found!")
            return False
        return True

    def activate(self):
        atexit.register(self.deactivate)
        self.cleanup_leftovers()
        return self.start()

    def deactivate(self):
        return self.stop()

    # -- power ---------------------------------------------------------------

    @property
    def qmp(self):
        """QMP client of the backend (connected when first used)."""
        if self._qmp is None:
            self._qmp = QmpClient(self.qmp_sockets[QMP_MACHINE],
                                  self.mtda.debug)
        return self._qmp

    def power_on(self):
        self.mtda.debug(3, "machine.qemu.power_on()")

        if self.power_status() == CONSTS.POWER.ON:
            return True
        self.qmp.execute("system_reset")
        self.qmp.execute("cont")
        return self.power_status() == CONSTS.POWER.ON

    def power_off(self):
        self.mtda.debug(3, "machine.qemu.power_off()")

        if self.power_status() == CONSTS.POWER.OFF:
            return True
        self.qmp.execute("stop")
        self.qmp.execute("system_reset")
        return self.power_status() == CONSTS.POWER.OFF

    def power_status(self):
        self.mtda.debug(3, "machine.qemu.power_status()")

        result = CONSTS.POWER.UNSURE
        info = self.qmp.execute("query-status")
        if info is not None:
            result = CONSTS.POWER.ON if info.get("running") \
                else CONSTS.POWER.OFF

        if result == CONSTS.POWER.UNSURE:
            self.mtda.debug(1, f"unknown power status: {str(info)}")

        self.mtda.debug(3, f"machine.qemu.power_status(): {str(result)}")
        return result

    def cleanup_leftovers(self):
        self.mtda.debug(3, "machine.qemu.cleanup_leftovers()")

        # 1. Clean up stale QEMU process
        if os.path.exists(self.qemu_pid_file):
            try:
                with open(self.qemu_pid_file, "r") as f:
                    data = f.read().strip()
                    if data:
                        System.kill("qemu", int(data))
            except (OSError, ValueError):
                pass
            try:
                os.unlink(self.qemu_pid_file)
            except OSError:
                pass

        vm_uuid = self.uuid
        if not vm_uuid and os.path.exists(self.uuid_file):
            try:
                with open(self.uuid_file, "r") as f:
                    vm_uuid = f.read().strip()
            except OSError:
                pass

        for proc in psutil.process_iter(['pid', 'cmdline']):
            try:
                pid = proc.info['pid']
                cmdline = proc.info.get('cmdline') or []
                cmdline_str = " ".join(cmdline)
                if vm_uuid and vm_uuid in cmdline_str and (
                        "qemu" in cmdline_str.lower() or
                        "kvm" in cmdline_str.lower()):
                    self.mtda.debug(1, f"machine.qemu: killing stale qemu by uuid [{pid}]")
                    System.kill("qemu", pid)
                elif self.swtpm_sock and self.swtpm_sock in cmdline_str:
                    self.mtda.debug(1, f"machine.qemu: killing stale swtpm [{pid}]")
                    System.kill("swtpm", pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        # 2. Clean up stale SwTPM process
        if os.path.exists(self.swtpm_pid_file):
            try:
                with open(self.swtpm_pid_file, "r") as f:
                    data = f.read().strip()
                    if data:
                        System.kill("swtpm", int(data))
            except (OSError, ValueError):
                pass
            try:
                os.unlink(self.swtpm_pid_file)
            except OSError:
                pass

        # 3. Remove stale sockets
        if os.path.exists(self.swtpm_sock):
            try:
                os.unlink(self.swtpm_sock)
            except OSError:
                pass

    def getpid(self, pidfile, timeout=30):
        result = 0
        while timeout > 0:
            if os.path.exists(pidfile):
                try:
                    with open(pidfile, "r") as f:
                        data = f.read().strip()
                        if data:
                            result = int(data)
                            break
                except (OSError, ValueError):
                    pass
            time.sleep(1)
            timeout = timeout - 1
        return result

    def _check_pflash(self):
        if self.pflash_ro is not None:
            if not pathlib.Path(self.pflash_ro).is_file():
                raise ValueError("Read-only pflash file (%s) does not "
                                 "exist or is not a file." % self.pflash_ro)
            if not os.access(self.pflash_ro, os.R_OK):
                raise ValueError("Read-only pflash file (%s) "
                                 "cannot be read." % self.pflash_ro)
        if self.pflash_rw is not None:
            try:
                if pathlib.Path(self.pflash_rw).is_file():
                    if not os.access(self.pflash_rw, os.W_OK):
                        raise ValueError("Writeable pflash file (%s) has no "
                                         "write permission." % self.pflash_rw)
                else:
                    # This is probably recoverable, we'll create an empty file
                    # and trust the try/except to save us if the specified
                    # location isn't usable for some reason (e.g. the location
                    # is write protected or the specified file already exists
                    # as a directory or something).
                    #
                    # The existing OVMF fd file is ~2MB so we'll create our
                    # writeable copy at the same size.
                    sparse = pathlib.Path(self.pflash_rw)
                    sparse.touch()
                    os.truncate(str(sparse), 2*1024**2)
            except Exception as e:
                raise ValueError("Writeable pflash file (%s) does not exist "
                                 "or is not a file and cannot be created: "
                                 "%s" % (self.pflash_rw, e))

    def _disk_format(self, drv):
        cmd = ['qemu-img', 'info', '--output=json', drv]
        try:
            output = subprocess.check_output(cmd, encoding="utf-8")
            info = json.loads(output)
        except (subprocess.CalledProcessError, json.JSONDecodeError) as e:
            raise ValueError(f"could not inspect disk '{drv}': {e}")
        fmt = info.get('format')
        if fmt not in SUPPORTED_DISK_FORMATS:
            raise ValueError(
                f"disk '{drv}' has unsupported format '{fmt}' "
                f"(supported: {', '.join(SUPPORTED_DISK_FORMATS)})")
        return fmt

    def _create_disks(self):
        for drv, _ in self.drives:
            if not os.path.exists(drv):
                raise ValueError(
                    f"disk '{drv}' does not exist! Create it first, e.g.: "
                    f"qemu-img create -f qcow2 '{drv}' 16G (or -f raw)")
            self._disk_format(drv)

    def _vm_uuid(self):
        if self.uuid is not None:
            return self.uuid
        vm_uuid = None
        if os.path.exists(self.uuid_file):
            with open(self.uuid_file, "r") as f:
                data = f.read().strip()
            try:
                vm_uuid = str(uuid.UUID(data))
            except ValueError:
                self.mtda.debug(1, "machine.qemu.start(): "
                                   f"invalid UUID in {self.uuid_file}, "
                                   "generating a new one")
        if not vm_uuid:
            vm_uuid = str(uuid.uuid4())
            os.makedirs(self.state_dir, exist_ok=True)
            with open(self.uuid_file, "w") as f:
                f.write(vm_uuid + "\n")
            self.mtda.debug(2, f"machine.qemu.start(): generated UUID {vm_uuid}")
        return vm_uuid

    def _create_endpoints(self):
        os.makedirs(self.runtime_dir, exist_ok=True)
        for path in self.qmp_sockets.values():
            if os.path.exists(path):
                os.unlink(path)
        for port in self.serial_ports():
            if port is None:
                continue
            for path in (port[1] + ".in", port[1] + ".out"):
                if os.path.exists(path):
                    os.unlink(path)
                os.mkfifo(path)

    def _start_swtpm(self):
        os.makedirs(self.swtpm_dir, exist_ok=True)
        if os.path.exists(self.swtpm_sock):
            try:
                os.unlink(self.swtpm_sock)
            except OSError:
                pass
        if os.path.exists(self.swtpm_pid_file):
            try:
                os.unlink(self.swtpm_pid_file)
            except OSError:
                pass
        result = subprocess.call([
            self.swtpm, "socket", "-d",
            "--tpmstate", f"dir={self.swtpm_dir}",
            "--ctrl", f"type=unixio,path={self.swtpm_sock}",
            "--pid", f"file={self.swtpm_pid_file}", "--tpm2"])
        if result != 0:
            self.mtda.debug(1, "machine.qemu.start(): "
                               f"swtpm process failed ({result})")
            return False
        self.pidOfSwTpm = self.getpid(self.swtpm_pid_file)
        self.mtda.debug(2, "machine.qemu.start(): swtpm process "
                           f"started [{self.pidOfSwTpm}]")
        return True

    def _wait_qmp_sockets(self, timeout=30):
        deadline = time.monotonic() + timeout
        for path in self.qmp_sockets.values():
            while not os.path.exists(path):
                if time.monotonic() >= deadline:
                    self.mtda.debug(1, "machine.qemu.start(): "
                                       f"{path} was not created")
                    return False
                time.sleep(0.1)
        return True

    def start(self):
        self.mtda.debug(3, "machine.qemu.start()")

        if self.pidOfQemu is not None:
            return True

        self._check_pflash()
        self._create_disks()
        vm_uuid = self._vm_uuid()
        self._create_endpoints()

        if self.swtpm is not None and self._start_swtpm() is False:
            return False

        if os.path.exists(self.qemu_pid_file):
            try:
                os.unlink(self.qemu_pid_file)
            except OSError:
                pass

        cmd = self.build_command(self.qemu_pid_file, vm_uuid)
        self.mtda.debug(2, f"machine.qemu.start(): {' '.join(cmd)}")
        result = subprocess.call(cmd)
        if result != 0:
            self.mtda.debug(1, "machine.qemu.start(): "
                               f"qemu process failed ({result})")
            return False
        self.pidOfQemu = self.getpid(self.qemu_pid_file)
        self.mtda.debug(2, "machine.qemu.start(): qemu process "
                           f"started [{self.pidOfQemu}]")

        # the drivers may connect to qemu once all QMP sockets exist
        return self._wait_qmp_sockets()

    def stop(self):
        self.mtda.debug(3, "machine.qemu.stop()")

        result = True
        if self._qmp is not None:
            self._qmp.close()

        pid_qemu = self.pidOfQemu
        if pid_qemu is None and os.path.exists(self.qemu_pid_file):
            try:
                with open(self.qemu_pid_file, "r") as f:
                    data = f.read().strip()
                    if data:
                        pid_qemu = int(data)
            except (OSError, ValueError):
                pass
        if pid_qemu is not None:
            killed = not System.kill("qemu", pid_qemu)
            result = killed and result
            if killed:
                self.pidOfQemu = None
        if os.path.exists(self.qemu_pid_file):
            try:
                os.unlink(self.qemu_pid_file)
            except OSError:
                pass

        pid_swtpm = self.pidOfSwTpm
        if pid_swtpm is None and os.path.exists(self.swtpm_pid_file):
            try:
                with open(self.swtpm_pid_file, "r") as f:
                    data = f.read().strip()
                    if data:
                        pid_swtpm = int(data)
            except (OSError, ValueError):
                pass
        if pid_swtpm is not None:
            killed = not System.kill("swtpm", pid_swtpm)
            result = killed and result
            if killed:
                self.pidOfSwTpm = None
        if os.path.exists(self.swtpm_pid_file):
            try:
                os.unlink(self.swtpm_pid_file)
            except OSError:
                pass

        return result

    # -- firmware ------------------------------------------------------------

    def check_firmware(self, mode):
        if mode not in FIRMWARE_MODES:
            raise ValueError(f"unsupported firmware mode: {mode}")
        if mode == 'efi' and not self.efi_conf:
            raise ValueError("efi firmware is not configured (add an [efi] "
                             "section with pflash_ro/pflash_rw)")

    def firmware(self, mode=None):
        self.mtda.debug(3, "machine.qemu.firmware()")

        if mode is not None and mode != self.firmware_mode:
            self.check_firmware(mode)
            self.firmware_mode = mode
            self._apply_firmware(mode)
            os.makedirs(self.state_dir, exist_ok=True)
            with open(self.firmware_state_file, "w") as f:
                f.write(mode + "\n")

            # the new firmware only takes effect on the next qemu launch;
            # restart it now if it is already running
            if self.pidOfQemu is not None:
                self.mtda.debug(2, "machine.qemu.firmware(): "
                                   f"restarting qemu for {mode} firmware")
                if self.stop() is not True or self.start() is not True:
                    raise RuntimeError('qemu could not be restarted')

        return self.firmware_mode
