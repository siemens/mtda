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

from mtda.storage.qemu import QemuController
from mtda.storage.usbf import UsbFunctionController


def _mock_mtda():
    mtda = MagicMock()
    mtda.debug = MagicMock()
    mtda.gadget.register = MagicMock(return_value=True)
    return mtda


def test_storage_file_default_size(tmp_path, monkeypatch):
    monkeypatch.setattr('subprocess.check_output', lambda *args, **kw: '/dev/loop0')

    # Default size is 1 GiB
    qemu_img = tmp_path / "qemu_default.img"
    qemu = QemuController(_mock_mtda())
    qemu.configure({'file': str(qemu_img), 'qmp': '/fake/qmp.sock'})
    assert qemu.size == 1024**3
    assert os.path.getsize(str(qemu_img)) == 1024**3

    usbf_img = tmp_path / "usbf_default.img"
    usbf = UsbFunctionController(_mock_mtda())
    usbf.configure({'file': str(usbf_img)})
    assert usbf.size == 1024**3
    assert os.path.getsize(str(usbf_img)) == 1024**3
    usbf.loop_device = None


def test_storage_file_custom_size(tmp_path, monkeypatch):
    monkeypatch.setattr('subprocess.check_output', lambda *args, **kw: '/dev/loop0')

    # Test a single custom size (2 GiB)
    expected_size = 2 * 1024**3

    qemu_img = tmp_path / "qemu_custom.img"
    qemu = QemuController(_mock_mtda())
    qemu.configure({'file': str(qemu_img), 'size': '2GiB', 'qmp': '/fake/qmp.sock'})
    assert qemu.size == expected_size
    assert os.path.getsize(str(qemu_img)) == expected_size

    usbf_img = tmp_path / "usbf_custom.img"
    usbf = UsbFunctionController(_mock_mtda())
    usbf.configure({'file': str(usbf_img), 'size': '2GiB'})
    assert usbf.size == expected_size
    assert os.path.getsize(str(usbf_img)) == expected_size
    usbf.loop_device = None


def test_storage_file_existing_preserved(tmp_path, monkeypatch):
    monkeypatch.setattr('subprocess.check_output', lambda *args, **kw: '/dev/loop0')

    # Pre-existing file retains its actual size
    existing_img = tmp_path / "existing.img"
    with open(existing_img, "wb") as f:
        os.truncate(f.fileno(), 512 * 1024**2)

    qemu = QemuController(_mock_mtda())
    qemu.configure({'file': str(existing_img), 'size': '2GiB', 'qmp': '/fake/qmp.sock'})
    assert qemu.size == 512 * 1024**2
    assert os.path.getsize(str(existing_img)) == 512 * 1024**2

    usbf = UsbFunctionController(_mock_mtda())
    usbf.configure({'file': str(existing_img), 'size': '2GiB'})
    assert usbf.size == 512 * 1024**2
    assert os.path.getsize(str(existing_img)) == 512 * 1024**2
    usbf.loop_device = None
