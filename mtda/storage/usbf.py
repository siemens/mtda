# ---------------------------------------------------------------------------
# USB Function storage driver for MTDA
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
import os
import stat
import subprocess
import time

# Local imports
from mtda import commands
import mtda.constants as CONSTS
from mtda.exceptions import MissingCowDeviceError
from mtda.state import what
from mtda.storage.helpers.image import Image
from mtda.storage.medium import Medium
from mtda.support.usb import StorageFunction, UsbFunction


class UsbFunctionController(UsbFunction, Image, driver='usbf'):

    def __init__(self, ctx, config=None, role=None):
        super().__init__(ctx, config, role)
        self.user_device = None
        self.user_file = None
        self.base_device = None
        self.base_size = None
        self.cow_device = None
        self.loop_device = None
        self.file = None
        self.mode = CONSTS.STORAGE.ON_HOST

    @property
    def suffix(self):
        """Suffix of the host resources of the storage (none for the
        default storage)."""
        return CONSTS.storage_suffix(self.name)

    @property
    def dm_base(self):
        """Device-mapper device of the base of the copy-on-write storage
        (unique per storage)."""
        return f"mtda-base{self.suffix}"

    @property
    def dm_cow(self):
        """Device-mapper device receiving the writes to the storage."""
        return f"mtda-cow{self.suffix}"

    def cleanup(self):
        self.ctx.debug(3, "storage.usbf.cleanup()")
        result = None

        self.cleanup_cow()
        if self.loop_device is not None:
            self.ctx.debug(2, "storage.usbf.cleanup(): "
                              f"removing {self.loop_device}")
            cmd = ['/usr/sbin/losetup', '-d', self.loop_device]
            commands.check_call(cmd)
            self.loop_device = None

        self.ctx.debug(3, f"storage.usbf.cleanup(): {result}")
        return result

    def cleanup_cow(self):
        if os.path.exists(f"/dev/mapper/{self.dm_cow}"):
            commands.run(['/sbin/dmsetup', 'remove', self.dm_cow])

        if os.path.exists(f"/dev/mapper/{self.dm_base}"):
            commands.run(['/sbin/dmsetup', 'remove', self.dm_base])

    """ Configure this storage controller from the provided configuration"""
    def configure(self, conf):
        self.ctx.debug(3, "storage.usbf.configure()")

        result = False
        if 'device' in conf:
            self.user_device = conf['device']
        if 'cow' in conf:
            self.cow_device = conf['cow']
        if 'file' in conf:
            self.user_file, self.size = self.setup_file(conf)

        if self.user_device is None and self.user_file is None:
            raise RuntimeError("shared storage device/file not defined!")

        if self.user_device is not None and self.user_file is not None:
            self.ctx.debug(1, "storage.usbf.configure(): "
                              f"both 'file' ({self.user_file}) and "
                              f"'device' ({self.user_device}) are set, "
                              "using 'file'")
            self.user_device = None

        self.file = self.user_device
        if self.user_file:
            cmd = ['/usr/sbin/losetup', '-f', '--show', self.user_file]
            self.loop_device = commands.check_output(cmd, text=True).strip()
            self.file = self.loop_device
            self.ctx.debug(2, "storage.usbf.configure(): created loopback "
                              f"device {self.loop_device} for "
                              f"{self.user_file}")

        # the copy-on-write device is set up in activate() (once the
        # devices are present), the gadget is given its final path (see
        # usb_function())
        self.base_device = None
        if self.cow_device:
            self.base_device = self.file
            self.file = f"/dev/mapper/{self.dm_cow}"

        if self.user_file or self.cow_device:
            atexit.register(self.cleanup)

        self.ctx.debug(3, "storage.usbf.configure(): "
                          f"will use {self.file}")
        result = True

        self.ctx.debug(3, f"storage.usbf.configure(): {result}")
        return result

    def usb_function(self):
        return StorageFunction(self.name, self.file)

    def medium_attached(self):
        # whether the medium could be inserted when the gadget was
        # installed (see StorageHandle.attached)
        if self.usb is None:
            return None
        return self.usb.attached

    def devices(self):
        """The configured device (not the file) and the copy-on-write
        device."""
        result = []
        if self.user_device is not None:
            result.append(self.user_device)
        if self.cow_device:
            result.append(self.cow_device)
        return result

    def activate(self):
        super().activate()
        if self.cow_device:
            self.setup_cow()

    def deactivate(self):
        if self.cow_device:
            self.cleanup_cow()
        super().deactivate()

    def setup_cow(self):
        """Create the copy-on-write device (self.file) on top of the base
        device, raises CalledProcessError on failure."""
        self.ctx.debug(3, "storage.usbf.setup_cow()")

        self.cleanup_cow()
        try:
            cmd = ['/sbin/blockdev', '--getsz', self.base_device]
            self.base_size = commands.check_output(cmd, text=True).strip()

            cmd = ['/sbin/dmsetup', 'create', self.dm_base, '--table',
                   f"0 {self.base_size} snapshot-origin {self.base_device}"]
            commands.check_call(cmd)

            cmd = ['/sbin/dmsetup', 'create', self.dm_cow, '--table',
                   f"0 {self.base_size} snapshot "
                   f"{self.base_device} {self.cow_device} P 8"]
            commands.check_call(cmd)
        except (OSError, subprocess.CalledProcessError):
            self.cleanup_cow()
            raise

    def has_cow(self):
        return self.cow_device is not None

    def rollback(self, ignore_missing=False):
        if self.cow_device is None:
            if ignore_missing:
                return True
            raise MissingCowDeviceError('rollback')

        cmd = ['/sbin/dmsetup', 'remove', self.dm_cow]
        commands.check_call(cmd)

        cmd = ['/bin/dd', 'if=/dev/zero', f'of={self.cow_device}',
               'bs=1M', 'count=4', 'conv=fsync']
        commands.check_call(cmd)

        cmd = ['/sbin/dmsetup', 'create', self.dm_cow, '--table',
               f"0 {self.base_size} snapshot "
               f"{self.base_device} {self.cow_device} P 8"]
        commands.check_call(cmd)
        return True

    def commit(self, ignore_missing=False):
        if self.cow_device is None:
            if ignore_missing:
                return True
            raise MissingCowDeviceError('commit')

        # Trigger merge
        cmd = ['/sbin/dmsetup', 'suspend', self.dm_base]
        commands.check_call(cmd)

        cmd = ['/sbin/dmsetup', 'remove', self.dm_cow]
        commands.check_call(cmd)

        cmd = ['/sbin/dmsetup', 'reload', self.dm_base, '--table',
               f"0 {self.base_size} snapshot-merge "
               f"{self.base_device} {self.cow_device} P 8"]
        commands.check_call(cmd)

        cmd = ['/sbin/dmsetup', 'resume', self.dm_base]
        commands.check_call(cmd)

        # Wait for merge to complete
        while not self._merged():
            time.sleep(1)

        # Resume CoW device
        cmd = ['/sbin/dmsetup', 'suspend', self.dm_base]
        commands.check_call(cmd)

        cmd = ['/sbin/dmsetup', 'reload', self.dm_base, '--table',
               f"0 {self.base_size} snapshot-origin {self.base_device}"]
        commands.check_call(cmd)

        cmd = ['/sbin/dmsetup', 'resume', self.dm_base]
        commands.check_call(cmd)

        cmd = ['/sbin/dmsetup', 'create', self.dm_cow, '--table',
               f"0 {self.base_size} snapshot "
               f"{self.base_device} {self.cow_device} P 8"]
        commands.check_call(cmd)
        return True

    def _merged(self):
        """Whether the merge of the copy-on-write device into the base
        device is complete: the snapshot-merge target reports
        "<allocated>/<total> <metadata>" sectors, only metadata being left
        once all chunks were merged. Raises OSError if the merge failed."""
        cmd = ['/sbin/dmsetup', 'status', self.dm_base]
        status = commands.check_output(cmd, text=True).split()
        if len(status) < 3 or status[2] != 'snapshot-merge':
            # no longer merging
            return True
        if len(status) < 5 or '/' not in status[3]:
            raise OSError(f"merge of {self.cow_device} into "
                          f"{self.base_device} failed: {' '.join(status[3:])}")
        allocated = status[3].split('/')[0]
        metadata = status[4]
        self.ctx.debug(4, "storage.usbf.commit(): "
                          f"allocated={allocated}, metadata={metadata}")
        return allocated == metadata

    """ Get file used by the USB Function driver"""
    def probe(self):
        self.ctx.debug(3, "storage.usbf.probe()")

        result = False
        if self.user_device is not None:
            if os.path.exists(self.user_device) is True:
                mode = os.stat(self.user_device).st_mode
                if stat.S_ISBLK(mode) is False:
                    self.ctx.debug(1, "storage.usbf.probe(): "
                                      f"{self.user_device} is not a block "
                                      "device!")

        if self.file is not None:
            # with copy-on-write, self.file is only created by activate()
            if self.cow_device:
                required = [self.base_device, self.cow_device]
            else:
                required = [self.file]
            missing = [p for p in required if not os.path.exists(p)]
            for path in missing:
                self.ctx.error(f"medium {path} of {what(self.name)} not "
                               "found")
            result = not missing
        else:
            self.ctx.debug(1, "storage.usbf.probe(): "
                              "storage device/file not configured!")

        self.ctx.debug(3, f"storage.usbf.probe(): {result}")
        return result

    def supports_hotplug(self):
        # the medium of the removable gadget storage may be ejected at any
        # time, unless the target prevents it (e.g. while it is mounted)
        return True

    """ Attach the shared storage device to the host"""
    def to_host(self):
        self.ctx.debug(3, "storage.usbf.to_host()")
        return self._to_host(force=False)

    def force_to_host(self):
        self.ctx.debug(3, "storage.usbf.force_to_host()")
        return self._to_host(force=True)

    def _to_host(self, force):
        self.lock.acquire()

        result = self.usb.set_medium(False, force=force)
        if result is True:
            self.mode = CONSTS.STORAGE.ON_HOST
        else:
            self.ctx.debug(1, "storage.usbf.to_host(): "
                              "storage in use by the target")

        self.ctx.debug(3, f"storage.usbf.to_host(): {result}")
        self.lock.release()
        return result

    """ Attach the shared storage device to the target"""
    def to_target(self):
        self.ctx.debug(3, "storage.usbf.to_target()")
        self.lock.acquire()

        result = self._close()
        if result is True:
            result = self.usb.set_medium(True)
        if result is True:
            self.mode = CONSTS.STORAGE.ON_TARGET

        self.lock.release()
        self.ctx.debug(3, f"storage.usbf.to_target(): {result}")
        return result

    def _medium(self):
        # what the gadget provides to the target: the copy-on-write
        # device if configured, else the loop device of the file or the
        # device
        return Medium(self.file, 'raw')

    def _write_medium(self):
        # images are written to the origin of the copy-on-write device
        # (once its changes were dropped), else to the medium
        if self.cow_device:
            self.rollback()
            return Medium(f"/dev/mapper/{self.dm_base}", 'raw')
        return self._medium()

    """ Determine where the shared storage device is attached"""
    def _status(self):
        self.ctx.debug(3, "storage.usbf.status()")

        result = self.mode

        self.ctx.debug(3, f"storage.usbf.status(): {result}")
        return result
