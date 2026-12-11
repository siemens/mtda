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
from mtda.storage.helpers.image import (Image, create_sparse_file,
                                        is_device_path, setup_storage_device)
from mtda.storage.medium import Medium
from mtda.support.usb import StorageFunction, UsbFunction

# room of the snapshot exception store on top of the size of the base
# device: its metadata (16 bytes per 4KiB chunk) and header
COW_OVERHEAD = 1024**2


class UsbFunctionController(UsbFunction, Image, driver='usbf'):

    def __init__(self, ctx, config=None, role=None):
        super().__init__(ctx, config, role)
        # the configured device: a block device or an image file
        self.user_device = None
        self.user_file = None
        self.base_device = None
        self.base_size = None
        # block device receiving the writes: the configured cow device or
        # the loop device of the configured cow file
        self.cow_device = None
        self.cow_file = None
        self.cow_loop = None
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
        """Remove the copy-on-write device and detach the loop devices
        (tolerates failures, may be called again: on deactivation and when
        the agent exits)."""
        self.ctx.debug(3, "storage.usbf.cleanup()")
        result = None

        if self.has_cow():
            self.cleanup_cow()
        for attr in ('cow_loop', 'loop_device'):
            device = getattr(self, attr)
            if device is not None:
                self.ctx.debug(2, "storage.usbf.cleanup(): "
                                  f"removing {device}")
                self._detach_loop(device)
                setattr(self, attr, None)
        if self.cow_file is not None:
            self.cow_device = None

        self.ctx.debug(3, f"storage.usbf.cleanup(): {result}")
        return result

    def _detach_loop(self, device):
        """Detach the loop device (a busy one is detached by the kernel
        once released), failures are only logged."""
        try:
            commands.check_call(['/usr/sbin/losetup', '-d', device])
        except (OSError, subprocess.CalledProcessError) as e:
            self.ctx.debug(1, f"storage.usbf: {device} could not be "
                              f"detached: {e}")

    def _attach_loop(self, path):
        """Attach path to a free loop device and return it, once the loop
        devices left over by a previous run of the agent (that did not
        detach them) were detached."""
        self._detach_leftover_loops(path)
        cmd = ['/usr/sbin/losetup', '-f', '--show', path]
        return commands.check_output(cmd, text=True).strip()

    def _detach_leftover_loops(self, path):
        """Detach the loop devices backed by path: leftovers, as there is a
        single agent per host."""
        try:
            cmd = ['/usr/sbin/losetup', '-j', path]
            output = commands.check_output(cmd, text=True)
        except (OSError, subprocess.CalledProcessError) as e:
            self.ctx.debug(1, f"storage.usbf: loop devices of {path} could "
                              f"not be listed: {e}")
            return
        # "/dev/loop3: [2049]:1234 (/var/lib/mtda/storage.img)"
        for line in output.splitlines():
            device, sep, _ = line.partition(':')
            if sep and device.startswith('/dev/'):
                self.ctx.debug(2, "storage.usbf: detaching leftover "
                                  f"{device} of {path}")
                self._detach_loop(device)

    def _dm_exists(self, name):
        """Whether the device-mapper device name exists."""
        return os.path.exists(f"/dev/mapper/{name}")

    def cleanup_cow(self):
        if self._dm_exists(self.dm_cow):
            commands.run(['/sbin/dmsetup', 'remove', self.dm_cow])

        if self._dm_exists(self.dm_base):
            commands.run(['/sbin/dmsetup', 'remove', self.dm_base])

    """ Configure this storage controller from the provided configuration"""
    def configure(self, conf):
        self.ctx.debug(3, "storage.usbf.configure()")

        result = False
        path, size = setup_storage_device(conf, default_size=self.size,
                                          debug=self.ctx.debug)
        if path is None:
            raise RuntimeError("shared storage device not defined!")
        if is_device_path(path):
            self.user_device = path
        else:
            self.user_file, self.size = path, size

        cow = conf.get('cow')
        if cow:
            # the cow file is created on activation (see setup_cow())
            if is_device_path(cow):
                self.cow_device = cow
            else:
                self.cow_file = os.path.realpath(cow)

        self.file = self.user_device
        if self.user_file:
            self.loop_device = self._attach_loop(self.user_file)
            self.file = self.loop_device
            self.ctx.debug(2, "storage.usbf.configure(): created loopback "
                              f"device {self.loop_device} for "
                              f"{self.user_file}")

        # the copy-on-write device is set up in activate() (once the
        # devices are present), the gadget is given its final path (see
        # usb_function())
        self.base_device = None
        if self.has_cow():
            self.base_device = self.file
            self.file = f"/dev/mapper/{self.dm_cow}"

        # released on deactivation, also on other exits of the agent
        if self.user_file or self.has_cow():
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
        """The configured block devices (not the image files) of the
        storage and of its copy-on-write layer."""
        result = []
        if self.user_device is not None:
            result.append(self.user_device)
        if self.cow_device and self.cow_file is None:
            result.append(self.cow_device)
        return result

    def activate(self):
        super().activate()
        if self.has_cow():
            self.setup_cow()

    def deactivate(self):
        # the agent exits without running the atexit handlers (see
        # mtda-service): the loop devices are detached here, the storage
        # is not activated again
        self.cleanup()
        super().deactivate()

    def setup_cow(self):
        """Create the copy-on-write device (self.file) on top of the base
        device, raises CalledProcessError on failure."""
        self.ctx.debug(3, "storage.usbf.setup_cow()")

        self.cleanup_cow()
        try:
            cmd = ['/sbin/blockdev', '--getsz', self.base_device]
            self.base_size = commands.check_output(cmd, text=True).strip()
            if self.cow_file is not None:
                self.cow_device = self.setup_cow_file(
                    int(self.base_size) * 512)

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

    def setup_cow_file(self, base_size):
        """Create the copy-on-write file (sparse) if missing, grow it to
        hold all the chunks of a base device of base_size bytes and
        return its loop device."""
        size = base_size + base_size // 128 + COW_OVERHEAD
        create_sparse_file(self.cow_file, size, self.ctx.debug)
        if os.path.getsize(self.cow_file) < size:
            os.truncate(self.cow_file, size)
        if self.cow_loop is None:
            self.cow_loop = self._attach_loop(self.cow_file)
            self.ctx.debug(2, "storage.usbf.setup_cow_file(): created "
                              f"loopback device {self.cow_loop} for "
                              f"{self.cow_file}")
        else:
            commands.check_call(['/usr/sbin/losetup', '-c', self.cow_loop])
        return self.cow_loop

    def has_cow(self):
        return self.cow_device is not None or self.cow_file is not None

    def rollback(self, ignore_missing=False):
        if not self.has_cow():
            if ignore_missing:
                return True
            raise MissingCowDeviceError('rollback')

        self._remove_cow()
        self._reset_cow_store()
        self._create_cow()
        return True

    def _remove_cow(self):
        """Remove the copy-on-write device (if present): the origin is then
        a plain pass-through, its writes are not copied to the exception
        store."""
        if self._dm_exists(self.dm_cow):
            cmd = ['/sbin/dmsetup', 'remove', self.dm_cow]
            commands.check_call(cmd)

    def _reset_cow_store(self):
        """Drop the exceptions of the copy-on-write store (its header)."""
        cmd = ['/bin/dd', 'if=/dev/zero', f'of={self.cow_device}',
               'bs=1M', 'count=4', 'conv=fsync']
        commands.check_call(cmd)

    def _create_cow(self):
        """Create the copy-on-write device on top of the base device."""
        cmd = ['/sbin/dmsetup', 'create', self.dm_cow, '--table',
               f"0 {self.base_size} snapshot "
               f"{self.base_device} {self.cow_device} P 8"]
        commands.check_call(cmd)

    def _write_failed(self):
        # the gadget provides the copy-on-write device: restore it if the
        # write could not be started (see _write_medium())
        if self.has_cow() and not self._dm_exists(self.dm_cow):
            try:
                self._create_cow()
            except (OSError, subprocess.CalledProcessError) as e:
                self.ctx.error(f"copy-on-write device of {what(self.name)} "
                               f"could not be restored: {e}")

    def commit(self, ignore_missing=False):
        if not self.has_cow():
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
            # (as the cow file if missing)
            if self.has_cow():
                required = [self.base_device]
                if self.cow_file is None:
                    required.append(self.cow_device)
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
        # images are written to the image file (which grows with images
        # larger than it, unlike its loop device), else to the origin of
        # the copy-on-write device, else to the medium. The copy-on-write
        # device is removed while an image is written (and its store
        # emptied first: a write that did not complete never shows stale
        # changes on top of the new image), else every first write to a
        # chunk of the origin would copy the chunk to the exception store.
        # It is created again once the image is closed (see rollback()) or
        # if the write could not be started (see _write_failed()).
        if self.has_cow():
            try:
                self._remove_cow()
                self._reset_cow_store()
            except (OSError, subprocess.CalledProcessError):
                self._write_failed()
                raise
        if self.user_file is not None:
            return Medium(self.user_file, 'raw')
        if self.has_cow():
            return Medium(f"/dev/mapper/{self.dm_base}", 'raw')
        return self._medium()

    def _close(self):
        written = self.handle is not None and self.user_file is not None
        result = super()._close()
        if written and result is True:
            result = self._refresh()
        return result

    def _refresh(self):
        """Have the devices on top of the image file pick up its size and
        content once an image was written to it, returns False on
        failure."""
        self.ctx.debug(3, "storage.usbf._refresh()")
        try:
            if self.has_cow():
                self.cleanup_cow()
            commands.check_call(['/usr/sbin/losetup', '-c',
                                 self.loop_device])
            commands.check_call(['/sbin/blockdev', '--flushbufs',
                                 self.loop_device])
            if self.has_cow():
                self.setup_cow()
            result = True
        except (OSError, subprocess.CalledProcessError) as e:
            self.ctx.error(f"{what(self.name)} could not be refreshed: {e}")
            result = False
        self.ctx.debug(3, f"storage.usbf._refresh(): {result}")
        return result

    """ Determine where the shared storage device is attached"""
    def _status(self):
        self.ctx.debug(3, "storage.usbf.status()")

        result = self.mode

        self.ctx.debug(3, f"storage.usbf.status(): {result}")
        return result
