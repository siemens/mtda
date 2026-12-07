# ---------------------------------------------------------------------------
# Unit tests for the USB composite gadget and its functions
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import mtda.constants as CONSTS
import pytest
from mtda.support.usb import (CompositeGadget, ConsoleFunction,
                              KeyboardFunction, MouseFunction,
                              NetworkFunction, StorageFunction)


def test_gadget_per_declarations(ctx):
    a = CompositeGadget(ctx, [NetworkFunction()])
    b = CompositeGadget(ctx)
    assert a.functions['network']['name'] == 'ncm.usb0'
    assert b.functions == {}
    # each gadget works on a copy of the templates
    a.functions['network']['name'] = 'changed'
    assert CompositeGadget(ctx, [NetworkFunction()]) \
        .functions['network']['name'] == 'ncm.usb0'


def test_console_functions_follow_declaration_order(ctx):
    default, debug = ConsoleFunction('default'), ConsoleFunction('debug')
    gadget = CompositeGadget(ctx, [default, debug])
    functions = gadget.functions
    assert functions['console:default']['name'] == 'acm.GS0'
    assert functions['console:debug']['name'] == 'acm.GS1'
    assert gadget.handle(default).tty == '/dev/ttyGS0'
    assert gadget.handle(debug).tty == '/dev/ttyGS1'
    assert 'monitor' not in functions


def test_unknown_function(ctx):
    with pytest.raises(ValueError, match='unsupported'):
        CompositeGadget(ctx, ['printer'])


@pytest.mark.parametrize('declarations', [
    [KeyboardFunction(), KeyboardFunction()],
    [MouseFunction(), MouseFunction()],
    [NetworkFunction(), NetworkFunction()],
    [ConsoleFunction('default'), ConsoleFunction('default')],
    [StorageFunction('default', '/dev/loop0'),
     StorageFunction('default', '/dev/loop1')],
], ids=['keyboard', 'mouse', 'network', 'console', 'storage'])
def test_duplicate_functions(ctx, declarations):
    with pytest.raises(ValueError, match='declared twice'):
        CompositeGadget(ctx, declarations)


def test_layout_of_all_functions(ctx):
    # fixed functions first, then consoles and storages in declaration
    # order (as when they were registered)
    gadget = CompositeGadget(ctx, [
        ConsoleFunction('default'), ConsoleFunction('debug'),
        StorageFunction('default', '/dev/loop0'),
        StorageFunction('data', '/dev/loop1'),
        NetworkFunction(), KeyboardFunction(), MouseFunction()])
    assert [f['name'] for f in gadget.functions.values()] == [
        'ncm.usb0', 'hid.usb0', 'hid.usb1', 'acm.GS0', 'acm.GS1',
        'mass_storage.usb0', 'mass_storage.usb1']
    assert gadget.handle(KeyboardFunction()).device == \
        CONSTS.USB.HID_KEYBOARD
    assert gadget.handle(MouseFunction()).device == CONSTS.USB.HID_MOUSE
    gadget.path = '/gadget'
    assert gadget.handle(NetworkFunction()).path == \
        '/gadget/functions/ncm.usb0'


def test_storage_functions_follow_declaration_order(ctx):
    gadget = CompositeGadget(ctx, [
        StorageFunction('default', '/dev/loop0'),
        StorageFunction('data', '/dev/loop1')])
    functions = gadget.functions
    assert functions['storage:default']['name'] == 'mass_storage.usb0'
    assert functions['storage:data']['name'] == 'mass_storage.usb1'
    assert gadget._storages['data']['file'] == '/dev/loop1'


def _medium_file(tmp_path):
    medium = tmp_path / 'medium.img'
    medium.write_bytes(b'\0' * 512)
    return str(medium)


def _storage_gadget(ctx, file, name='default'):
    """Gadget with a single storage, and the handle of its function."""
    declaration = StorageFunction(name, file)
    gadget = CompositeGadget(ctx, [declaration])
    return gadget, gadget.handle(declaration)


def _installed_gadget(ctx, tmp_path):
    gadget, storage = _storage_gadget(ctx, _medium_file(tmp_path))
    gadget.path = str(tmp_path)
    lun = tmp_path / 'functions' / 'mass_storage.usb0' / 'lun.0'
    lun.mkdir(parents=True)
    gadget.installed = True
    return gadget, storage, lun / 'file'


def test_medium_recorded_until_installed(ctx, monkeypatch):
    import mtda.support.usb as usb
    writes = []
    monkeypatch.setattr(usb, 'write', lambda f, c: writes.append((f, c)))
    gadget, storage = _storage_gadget(ctx, '/dev/loop0')
    assert storage.attached is None
    assert storage.set_medium(True) is True
    assert writes == []
    assert gadget._storages['default']['medium'] is True


def test_medium_inserted_and_ejected(ctx, tmp_path):
    gadget, storage, lun_file = _installed_gadget(ctx, tmp_path)
    assert storage.set_medium(True) is True
    assert lun_file.read_text() == str(tmp_path / 'medium.img')
    assert storage.set_medium(False) is True
    # an empty line ejects the medium
    assert lun_file.read_text() == '\n'


def test_medium_removal_prevented(ctx, tmp_path, monkeypatch):
    import errno
    import mtda.support.usb as usb
    gadget, storage, lun_file = _installed_gadget(ctx, tmp_path)
    assert storage.set_medium(True) is True

    def busy(filename, content):
        raise OSError(errno.EBUSY, 'busy')

    monkeypatch.setattr(usb, 'write', busy)
    assert storage.set_medium(False) is False
    assert gadget._storages['default']['medium'] is True


def test_medium_removal_forced(ctx, tmp_path, monkeypatch):
    import errno
    import mtda.support.usb as usb
    gadget, storage, lun_file = _installed_gadget(ctx, tmp_path)
    assert storage.set_medium(True) is True
    forced_eject = lun_file.parent / 'forced_eject'
    forced_eject.touch()
    real_write = usb.write

    def write(filename, content, mode='w'):
        if filename == str(lun_file):
            raise OSError(errno.EBUSY, 'busy')
        return real_write(filename, content, mode)

    monkeypatch.setattr(usb, 'write', write)
    assert storage.set_medium(False) is False
    assert storage.set_medium(False, force=True) is True
    assert forced_eject.read_text() == '1'
    assert gadget._storages['default']['medium'] is False


def test_medium_removal_forced_unsupported(ctx, tmp_path):
    # without forced_eject (older kernels): a regular eject
    gadget, storage, lun_file = _installed_gadget(ctx, tmp_path)
    assert storage.set_medium(True) is True
    assert storage.set_medium(False, force=True) is True
    assert lun_file.read_text() == '\n'
    assert gadget._storages['default']['medium'] is False


class FakeStorageHandle:
    def __init__(self, media, result):
        self.media = media
        self.result = result

    def set_medium(self, inserted, force=False):
        self.media.append((inserted, force) if force else inserted)
        return self.result


def test_usbf_storage_follows_medium(make_server):
    from mtda.storage.usbf import UsbFunctionController
    s = make_server()
    storage = UsbFunctionController(s.driver_ctx)
    assert storage.supports_hotplug() is True
    assert storage.hotplug_by_default() is False
    media = []
    storage.name = 'data'
    storage.file = '/dev/loop0'
    assert storage.usb_function() == StorageFunction('data', '/dev/loop0')
    storage.bind_usb(FakeStorageHandle(media, True))
    assert storage.to_target() is True
    assert storage.status() == CONSTS.STORAGE.ON_TARGET
    storage.bind_usb(FakeStorageHandle(media, False))
    assert storage.to_host() is False
    assert storage.status() == CONSTS.STORAGE.ON_TARGET
    assert media == [True, False]
    storage.bind_usb(FakeStorageHandle(media, True))
    assert storage.force_to_host() is True
    assert storage.status() == CONSTS.STORAGE.ON_HOST
    assert media[-1] == (False, True)


def test_usbf_resources_named_after_storage(make_server):
    from mtda.storage.usbf import UsbFunctionController
    storage = UsbFunctionController(make_server().driver_ctx)
    assert (storage.dm_base, storage.dm_cow) == ('mtda-base', 'mtda-cow')
    storage.name = 'data'
    assert (storage.dm_base, storage.dm_cow) == \
        ('mtda-base-data', 'mtda-cow-data')


def test_storage_has_cow(make_server):
    from mtda.storage.qemu import QemuController
    from mtda.storage.usbf import UsbFunctionController
    ctx = make_server().driver_ctx
    usbf = UsbFunctionController(ctx)
    assert usbf.has_cow() is False
    usbf.cow_device = '/dev/sdb'
    assert usbf.has_cow() is True
    qemu = QemuController(ctx)
    assert qemu.has_cow() is False
    qemu.cow = '/tmp/cow.qcow2'
    assert qemu.has_cow() is True


def _usbf_with_cow(make_server, monkeypatch, statuses):
    """usbf storage with a copy-on-write device whose dmsetup status
    reports statuses in turn; returns (storage, commands run, sleeps)."""
    from mtda.storage import usbf
    storage = usbf.UsbFunctionController(make_server().driver_ctx)
    storage.base_device = '/dev/sda'
    storage.cow_device = '/dev/sdb'
    storage.base_size = '2048'
    calls = []
    sleeps = []
    statuses = list(statuses)
    monkeypatch.setattr(usbf.commands, 'check_call',
                        lambda cmd: calls.append(cmd[1:3]))

    def check_output(cmd, text=False):
        calls.append(cmd[1:3])
        return statuses.pop(0)
    monkeypatch.setattr(usbf.commands, 'check_output', check_output)
    monkeypatch.setattr(usbf.time, 'sleep', sleeps.append)
    return storage, calls, sleeps


def test_usbf_commit_waits_for_merge(make_server, monkeypatch):
    storage, calls, sleeps = _usbf_with_cow(make_server, monkeypatch, [
        '0 2048 snapshot-merge 64/2048 16\n',
        '0 2048 snapshot-merge 32/2048 16\n',
        '0 2048 snapshot-merge 16/2048 16\n'])
    assert storage.commit() is True
    assert sleeps == [1, 1]
    status = ['status', 'mtda-base']
    assert calls == [
        ['suspend', 'mtda-base'], ['remove', 'mtda-cow'],
        ['reload', 'mtda-base'], ['resume', 'mtda-base'],
        status, status, status,
        # back to snapshot-origin once merged
        ['suspend', 'mtda-base'], ['reload', 'mtda-base'],
        ['resume', 'mtda-base'], ['create', 'mtda-cow']]


def test_usbf_commit_merge_failed(make_server, monkeypatch):
    storage, calls, _ = _usbf_with_cow(make_server, monkeypatch, [
        '0 2048 snapshot-merge Merge failed\n'])
    with pytest.raises(OSError, match='Merge failed'):
        storage.commit()
    assert ['create', 'mtda-cow'] not in calls


def test_medium_skips_unready_storage(ctx, tmp_path, monkeypatch):
    import mtda.support.usb as usb
    gadget, storage, lun_file = _installed_gadget(ctx, tmp_path)
    # e.g. a card reader without card: the storage is empty
    (tmp_path / 'medium.img').write_bytes(b'')
    writes = []
    monkeypatch.setattr(usb, 'write', lambda f, c: writes.append((f, c)))
    assert storage.set_medium(True) is False
    assert writes == []


def test_storage_ready_for_files(tmp_path):
    ready = CompositeGadget._is_storage_ready
    assert ready(None) is False
    assert ready(str(tmp_path / 'missing.img')) is False
    empty = tmp_path / 'empty.img'
    empty.write_bytes(b'')
    assert ready(str(empty)) is False
    assert ready(_medium_file(tmp_path)) is True


def test_storage_ready_for_block_devices(tmp_path, monkeypatch):
    import os
    import stat
    node = tmp_path / 'sdz'
    node.touch()
    real_stat = os.stat

    def blk_stat(path, *args, **kwargs):
        if str(path) == str(node):
            return os.stat_result((stat.S_IFBLK | 0o660,) + (0,) * 9)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, 'stat', blk_stat)
    sysfs = tmp_path / 'sys'
    monkeypatch.setattr(CompositeGadget, 'sysfs_block', str(sysfs))
    ready = CompositeGadget._is_storage_ready
    # size unknown
    assert ready(str(node)) is True
    size = sysfs / 'sdz' / 'size'
    size.parent.mkdir(parents=True)
    size.write_text('0\n')
    assert ready(str(node)) is False
    size.write_text('8\n')
    assert ready(str(node)) is True


def _configfs_gadget(ctx, tmp_path, monkeypatch, storage, network=False,
                     **storages):
    """Gadget installed into a directory instead of configfs (which
    creates the LUN of the storage function on its own), and the handles
    of its storages by name."""
    import os
    import mtda.support.usb as usb
    declarations = [StorageFunction('default', storage)]
    declarations += [StorageFunction(name, file)
                     for name, file in storages.items()]
    if network:
        declarations.append(NetworkFunction())
    gadget = CompositeGadget(ctx, declarations)
    gadget.path = str(tmp_path / 'gadget')
    handles = {d.name: gadget.handle(d) for d in declarations
               if isinstance(d, StorageFunction)}
    writes = {}

    def write(filename, content, mode='w'):
        writes[os.path.relpath(filename, gadget.path)] = content
        return len(content)

    monkeypatch.setattr(usb, 'write', write)
    monkeypatch.setattr(usb.atexit, 'register', lambda func: None)
    monkeypatch.setattr(gadget, '_enable', lambda: True)
    return gadget, writes, handles


LUN_FILE = 'functions/mass_storage.usb0/lun.0/file'
DATA_LUN_FILE = 'functions/mass_storage.usb1/lun.0/file'


def test_install_inserts_medium(ctx, tmp_path, monkeypatch):
    medium = _medium_file(tmp_path)
    gadget, writes, storages = _configfs_gadget(ctx, tmp_path, monkeypatch,
                                                medium)
    assert storages['default'].set_medium(True) is True
    assert gadget.install() is True
    assert writes['functions/mass_storage.usb0/lun.0/removable'] == '1'
    assert writes[LUN_FILE] == medium
    assert storages['default'].attached is True


def test_install_several_storages(ctx, tmp_path, monkeypatch):
    medium = _medium_file(tmp_path)
    data = tmp_path / 'data.img'
    data.write_bytes(b'\0' * 512)
    gadget, writes, storages = _configfs_gadget(ctx, tmp_path, monkeypatch,
                                                medium, data=str(data))
    assert storages['data'].set_medium(True) is True
    assert gadget.install() is True
    path = tmp_path / 'gadget'
    for function in ('mass_storage.usb0', 'mass_storage.usb1'):
        assert (path / 'configs' / 'c.1' / function).is_symlink()
        assert writes[f'functions/{function}/lun.0/removable'] == '1'
    # only the medium of data is inserted
    assert LUN_FILE not in writes
    assert writes[DATA_LUN_FILE] == str(data)
    # only that of data was to be inserted
    assert storages['default'].attached is None
    assert storages['data'].attached is True
    # and ejected on its own
    assert storages['data'].set_medium(False) is True
    assert writes[DATA_LUN_FILE] == '\n'
    assert LUN_FILE not in writes
    assert storages['default'].set_medium(True) is True
    assert writes[LUN_FILE] == medium
    assert writes[DATA_LUN_FILE] == '\n'


def test_install_without_ready_medium(ctx, tmp_path, monkeypatch):
    # the gadget (and hence the target) does not wait for the storage: the
    # medium gets inserted on the next swap
    gadget, writes, storages = _configfs_gadget(
        ctx, tmp_path, monkeypatch, str(tmp_path / 'missing.img'))
    assert storages['default'].set_medium(True) is True
    assert gadget.install() is True
    assert gadget.installed is True
    assert writes['functions/mass_storage.usb0/lun.0/removable'] == '1'
    assert LUN_FILE not in writes
    assert storages['default'].attached is False


def test_network_uses_ncm_function(ctx, tmp_path, monkeypatch):
    gadget, writes, _ = _configfs_gadget(ctx, tmp_path, monkeypatch,
                                         _medium_file(tmp_path),
                                         network=True)
    assert gadget.install() is True
    path = tmp_path / 'gadget'
    assert (path / 'functions' / 'ncm.usb0').is_dir()
    assert (path / 'configs' / 'c.1' / 'ncm.usb0').is_symlink()
    assert not (path / 'functions' / 'ecm.usb0').exists()


def test_composite_gadget_reset(ctx, tmp_path):
    gadget, _ = _storage_gadget(ctx, '/dev/loop0')
    gadget.path = str(tmp_path / 'gadget')
    (tmp_path / 'gadget' / 'functions').mkdir(parents=True)
    gadget.installed = True
    gadget._storages['default']['medium'] = True
    assert gadget.reset() is True
    assert gadget.installed is False
    assert gadget._storages['default']['medium'] is False
    assert not (tmp_path / 'gadget').exists()


def test_reset_removes_stale_gadgets(ctx, tmp_path):
    base = tmp_path / 'usb_gadget'
    gadget = CompositeGadget(ctx)
    gadget.path = str(base / 'usb_functions_for_multi-tenant_device_access')
    stale = base / 'old_multi-tenant_device_access'
    (stale / 'functions' / 'ecm.usb0').mkdir(parents=True)
    (stale / 'configs' / 'c.1' / 'strings' / '0x409').mkdir(parents=True)
    other = base / 'other'
    (other / 'functions').mkdir(parents=True)
    assert gadget.reset() is True
    assert not stale.exists()
    assert (other / 'functions').exists()


def test_usbf_probe_rejects_missing_file_without_hotplug(make_server,
                                                         tmp_path,
                                                         monkeypatch):
    from mtda.storage.usbf import UsbFunctionController
    storage = UsbFunctionController(make_server().driver_ctx)
    monkeypatch.setattr(storage, 'supports_hotplug', lambda: False)
    storage.file = str(tmp_path / 'missing.img')
    assert storage.probe() is False
    storage.file = _medium_file(tmp_path)
    assert storage.probe() is True


def test_usbf_probe_needs_storage(make_server):
    from mtda.storage.usbf import UsbFunctionController
    storage = UsbFunctionController(make_server().driver_ctx)
    assert storage.file is None
    assert storage.probe() is False


def test_usbf_probe_reports_missing_medium(make_server, capsys):
    from mtda.storage.usbf import UsbFunctionController
    s = make_server()
    storage = UsbFunctionController(s.driver_ctx)
    storage.name = 'default'
    storage.file = '/nonexistent/sda'
    # media may be ejected at runtime but must be present at start-up
    assert storage.supports_hotplug() is True
    assert storage.probe() is False
    assert 'error: medium /nonexistent/sda' in capsys.readouterr().err


def test_usbf_probe_with_cow_checks_base_and_cow(make_server, tmp_path):
    from mtda.storage.usbf import UsbFunctionController
    storage = UsbFunctionController(make_server().driver_ctx)
    # the copy-on-write device is only created by activate()
    storage.file = '/dev/mapper/mtda-cow'
    storage.base_device = str(tmp_path / 'sda')
    storage.cow_device = str(tmp_path / 'sdb')
    assert storage.probe() is False
    (tmp_path / 'sda').write_bytes(b'')
    assert storage.probe() is False
    (tmp_path / 'sdb').write_bytes(b'')
    assert storage.probe() is True


def test_medium_attachment_errors(make_server, tmp_path, monkeypatch,
                                  capsys):
    import mtda.support.usb as usb
    gadget, storage, lun_file = _installed_gadget(
        make_server().driver_ctx, tmp_path)

    def write_error(filename, content):
        raise OSError(525, 'Unknown error 525')

    monkeypatch.setattr(usb, 'write', write_error)
    assert storage.set_medium(True) is False
    assert gadget._storages['default']['medium'] is False
    assert 'Unknown error 525' in capsys.readouterr().err
    # failing to eject is not an error of the storage
    assert storage.set_medium(False) is False
    assert 'error:' not in capsys.readouterr().err
    monkeypatch.undo()
    assert storage.set_medium(True) is True


def test_missing_medium(make_server, tmp_path, capsys):
    gadget, storage, lun_file = _installed_gadget(make_server().driver_ctx,
                                                  tmp_path)
    (tmp_path / 'medium.img').unlink()
    assert storage.set_medium(True) is False
    assert 'not found' in capsys.readouterr().err


@pytest.mark.parametrize('module,cls,node', [
    ('mtda.keyboard.hid', 'HidKeyboardController', 'HID_KEYBOARD'),
    ('mtda.mouse.hid', 'HidMouseController', 'HID_MOUSE'),
], ids=['keyboard', 'mouse'])
def test_hid_device_follows_gadget(ctx, module, cls, node):
    import importlib
    from mtda.support.usb import build_gadget
    driver_cls = getattr(importlib.import_module(module), cls)
    driver = driver_cls(ctx)
    driver.configure({})
    # the node of the function, once bound
    assert driver.probe() is False
    build_gadget(ctx, [driver])
    assert driver.dev == getattr(CONSTS.USB, node)
    assert driver.probe() is True
    # unless configured
    driver = driver_cls(ctx)
    driver.configure({'device': '/dev/hidg7'})
    build_gadget(ctx, [driver])
    assert driver.dev == '/dev/hidg7'
