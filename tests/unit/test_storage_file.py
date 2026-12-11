# ---------------------------------------------------------------------------
# Unit tests for shared storage device, file and size handling
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import os
from unittest.mock import MagicMock

import pytest

from mtda.storage.qemu import QemuController
from mtda.storage.usbf import UsbFunctionController


def _mock_mtda():
    mtda = MagicMock()
    mtda.debug = MagicMock()
    return mtda


@pytest.fixture
def no_commands(monkeypatch):
    """Commands run by the drivers (losetup returns /dev/loop0)."""
    import atexit
    calls = []

    def check_output(cmd, text=None):
        calls.append(cmd)
        return '/dev/loop0\n' if 'losetup' in cmd[0] else '2048\n'

    monkeypatch.setattr('mtda.commands.check_output', check_output)
    monkeypatch.setattr('mtda.commands.check_call',
                        lambda cmd: calls.append(cmd))
    monkeypatch.setattr('mtda.commands.run', lambda cmd: calls.append(cmd))
    monkeypatch.setattr(atexit, 'register', lambda func: None)
    return calls


@pytest.mark.parametrize('driver_cls,extra_conf', [
    (QemuController, {'qmp': '/fake/qmp.sock'}),
    (UsbFunctionController, {}),
], ids=['qemu', 'usbf'])
@pytest.mark.parametrize('case', ['default', 'custom', 'existing'])
def test_storage_file_size(tmp_path, no_commands, driver_cls, extra_conf,
                           case):
    img = tmp_path / f'{driver_cls.__name__}_{case}.img'
    conf = {'device': str(img), **extra_conf}
    if case == 'default':
        expected_size = 1024**3
    elif case == 'custom':
        conf['size'] = '2GiB'
        expected_size = 2 * 1024**3
    else:
        expected_size = 512 * 1024**2
        sentinel = b'MTDA-EXISTING-IMAGE'
        with open(img, 'wb') as f:
            f.write(sentinel)
            os.truncate(f.fileno(), expected_size)
        conf['size'] = '2GiB'
    driver = driver_cls(_mock_mtda())
    driver.configure(conf)
    assert driver.size == expected_size
    assert os.path.getsize(str(img)) == expected_size
    if case == 'existing':
        with open(img, 'rb') as f:
            assert f.read(len(sentinel)) == sentinel
    if isinstance(driver, UsbFunctionController):
        driver.loop_device = None


def test_qemu_rollback_keeps_the_size_of_the_image(tmp_path, monkeypatch):
    """The copy-on-write layer is as large as the image, even if it was
    written since the start and its size is not a multiple of 1 MiB (the
    guest would not find the backup GPT at the end of the disk)."""
    img = tmp_path / 'storage.img'
    driver = QemuController(_mock_mtda())
    driver.configure({'device': str(img), 'size': '1MiB',
                      'cow': str(tmp_path / 'storage.qcow2'),
                      'qmp': '/fake/qmp.sock'})
    size = 5 * 1024**2 + 17408
    os.truncate(str(img), size)
    commands = []
    monkeypatch.setattr('mtda.commands.check_call', commands.append)
    monkeypatch.setattr('mtda.storage.qemu.detect_format', lambda f: 'raw')
    assert driver.rollback() is True
    assert commands[0][-1] == str(size)
