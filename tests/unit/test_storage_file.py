# ---------------------------------------------------------------------------
# Unit tests for shared storage file and size handling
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
    mtda.gadget.register = MagicMock(return_value=True)
    return mtda


@pytest.mark.parametrize('driver_cls,extra_conf', [
    (QemuController, {'qmp': '/fake/qmp.sock'}),
    (UsbFunctionController, {}),
], ids=['qemu', 'usbf'])
@pytest.mark.parametrize('case', ['default', 'custom', 'existing'])
def test_storage_file_size(tmp_path, monkeypatch, driver_cls, extra_conf,
                           case):
    monkeypatch.setattr('subprocess.check_output',
                        lambda *args, **kw: '/dev/loop0')
    img = tmp_path / f'{driver_cls.__name__}_{case}.img'
    conf = {'file': str(img), **extra_conf}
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
