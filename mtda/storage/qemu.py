# ---------------------------------------------------------------------------
# QEMU storage driver for MTDA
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

# Local imports
from mtda import commands
import mtda.constants as CONSTS
from mtda.exceptions import MissingCowDeviceError, PowerError
from mtda.storage.helpers.image import Image
from mtda.storage.medium import Medium, detect_format
from mtda.support.qmp import (QmpClient, usb_storage_attach,
                              usb_storage_attached, usb_storage_detach)


class QemuController(Image, driver='qemu'):

    machine = 'qemu'

    def __init__(self, ctx, config=None, role=None):
        super().__init__(ctx, config, role)
        self.file = None
        self.cow = None
        self.id = None
        # id of the usb-storage device in qemu ("name" setting)
        self.device_id = None
        self.mode = CONSTS.STORAGE.ON_TARGET
        self.qmp = None
        self.bootindex = 100

    """ Configure this storage controller from the provided configuration"""
    def configure(self, conf):
        self.ctx.debug(3, "storage.qemu.configure()")
        self.lock.acquire()

        result = True
        suffix = CONSTS.storage_suffix(self.name)
        self.file, self.size = self.setup_file(
            conf, default_file=f'usb-storage{suffix}.img')
        if 'cow' in conf:
            self.cow = os.path.realpath(conf['cow'])
        self.device_id = conf.get('name', f'usb-storage{suffix}')
        if 'bootindex' in conf:
            self.bootindex = int(conf['bootindex'])
        self.qmp = QmpClient.from_config(conf, self.ctx.debug)

        self.ctx.debug(3, f"storage.qemu.configure(): {str(result)}")
        self.lock.release()
        return result

    def _attached(self):
        """Whether the storage is attached to the running qemu (devices
        are gone when qemu was restarted, e.g. to switch the firmware),
        None if qemu could not be queried."""
        if self.id is None:
            return False
        return usb_storage_attached(self.qmp, self.device_id)

    def _add(self):
        self.ctx.debug(3, "storage.qemu._add()")

        result = True
        if self.id is None:
            if self.cow and not os.path.exists(self.cow):
                self.rollback()
            file = self.cow if self.cow else self.file
            if usb_storage_attach(self.qmp, self.device_id, file,
                                  self.bootindex):
                self.id = self.device_id
            else:
                self.ctx.debug(1, "storage.qemu._add(): "
                                  "usb storage could not be added!")
                result = False

        self.ctx.debug(3, f"storage.qemu._add(): {str(result)}")
        return result

    def _rm(self):
        self.ctx.debug(3, "storage.qemu._rm()")

        result = True
        if self.id is not None:
            attached = self._attached()
            if attached is None:
                # do not hand the storage over while the target may still
                # use it
                self.ctx.debug(1, "storage.qemu._rm(): qemu could not be "
                                  "queried!")
                result = False
            elif attached is False:
                self.id = None
            elif usb_storage_detach(self.qmp, self.device_id) is True:
                self.id = None
            else:
                self.ctx.debug(1, "storage.qemu._rm(): "
                                  "usb storage could not be removed!")
                result = False

        self.ctx.debug(3, f"storage.qemu._rm(): {str(result)}")
        return result

    """ Get file used by the USB Function driver"""
    def probe(self):
        self.ctx.debug(3, "storage.qemu.probe()")
        return True

    def activate(self):
        # the storage is initially attached to the target
        with self.lock:
            if self.mode == CONSTS.STORAGE.ON_TARGET:
                self._add()

    def deactivate(self):
        self.qmp.close()

    def before_target_start(self):
        # attach the storage again if qemu was restarted
        with self.lock:
            if self.mode == CONSTS.STORAGE.ON_TARGET:
                attached = self._attached()
                if attached is None:
                    raise PowerError('cannot power on: qemu could not be '
                                     'queried for the shared storage')
                if attached is False:
                    self.id = None
                    if self._add() is not True:
                        raise PowerError('cannot power on: shared storage '
                                         'could not be attached to the '
                                         'target')

    def has_cow(self):
        return self.cow is not None

    def commit(self, ignore_missing=False):
        if self.cow is None:
            if ignore_missing:
                return True
            raise MissingCowDeviceError('commit')

        cmd = ['qemu-img', 'commit', self.cow]
        commands.check_call(cmd)
        return True

    def rollback(self, ignore_missing=False):
        if self.cow is None:
            if ignore_missing:
                return True
            raise MissingCowDeviceError('rollback')

        # as large as the image (it may have grown since the start, and its
        # size is not necessarily a multiple of 1 MiB: the backup GPT is at
        # the very end of the disk)
        self.size = os.path.getsize(self.file)
        cmd = ['qemu-img', 'create', '-F', detect_format(self.file),
               '-f', 'qcow2', '-b', self.file, self.cow, str(self.size)]
        commands.check_call(cmd)
        return True

    def _medium(self):
        # the target sees the copy-on-write image if configured
        if self.cow is not None:
            if not os.path.exists(self.cow):
                self.rollback()
            return Medium(self.cow)
        return Medium(self.file)

    def _write_medium(self):
        # images are written to the base image, the copy-on-write image
        # is reset once written (see Image._close())
        return Medium(self.file)

    def supports_hotplug(self):
        return True

    def hotplug_by_default(self):
        return True

    """ Attach the shared storage device to the host"""
    def to_host(self):
        self.ctx.debug(3, "storage.qemu.to_host()")
        self.lock.acquire()

        result = self._rm()
        if result is True:
            self.mode = CONSTS.STORAGE.ON_HOST

        self.ctx.debug(3, f"storage.qemu.to_host(): {str(result)}")
        self.lock.release()
        return result

    """ Attach the shared storage device to the target"""
    def to_target(self):
        self.ctx.debug(3, "storage.qemu.to_target()")
        self.lock.acquire()

        result = self._close()
        if result is True:
            result = self._add()
            if result is True:
                self.mode = CONSTS.STORAGE.ON_TARGET

        self.ctx.debug(3, f"storage.qemu.to_target(): {str(result)}")
        self.lock.release()
        return result

    """ Determine where the shared storage device is attached"""
    def _status(self):
        self.ctx.debug(3, "storage.qemu.status()")

        result = self.mode

        self.ctx.debug(3, f"storage.qemu.status(): {str(result)}")
        return result
