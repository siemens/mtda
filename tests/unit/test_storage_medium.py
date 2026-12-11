# ---------------------------------------------------------------------------
# Unit tests for the medium of shared storages (layout, format, NBD)
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

import mtda.constants as CONSTS
from mtda import blockdev
from mtda.blockdev import Layout, Mounts, Partition, part_number

LSBLK = {
    'blockdevices': [{
        'name': 'nbd0', 'path': '/dev/nbd0', 'type': 'disk',
        'size': 8589934592, 'fstype': None, 'label': None, 'pttype': 'gpt',
        'children': [
            {'name': 'nbd0p1', 'path': '/dev/nbd0p1', 'type': 'part',
             'size': 268435456, 'fstype': 'vfat', 'label': 'BOOT',
             'pttype': 'gpt'},
            {'name': 'nbd0p10', 'path': '/dev/nbd0p10', 'type': 'part',
             'size': 1048576, 'fstype': None, 'label': None,
             'pttype': 'gpt'},
            {'name': 'nbd0p2', 'path': '/dev/nbd0p2', 'type': 'part',
             'size': 4294967296, 'fstype': 'ext4', 'label': 'root',
             'pttype': 'gpt'},
        ]}]}


def test_parse_lsblk_partitions():
    layout = blockdev.parse_lsblk(json.dumps(LSBLK))
    assert (layout.size, layout.table, layout.fstype) == (8589934592, 'gpt',
                                                          None)
    assert [(p.number, p.path, p.fstype, p.label)
            for p in layout.partitions] == [
        (1, '/dev/nbd0p1', 'vfat', 'BOOT'),
        (2, '/dev/nbd0p2', 'ext4', 'root'),
        (10, '/dev/nbd0p10', None, None)]


def test_parse_lsblk_unpartitioned():
    layout = blockdev.parse_lsblk(json.dumps({'blockdevices': [{
        'name': 'sda', 'path': '/dev/sda', 'type': 'disk', 'size': '1024',
        'fstype': 'ext4', 'label': 'data', 'pttype': None}]}))
    assert (layout.size, layout.table, layout.fstype, layout.label) == \
        (1024, None, 'ext4', 'data')
    assert layout.partitions == []
    assert layout.filesystems() == [Partition(0, None, 1024, 'ext4', 'data')]
    assert layout.filesystems(0)[0].name == 'disk'


def test_parse_lsblk_scsi_partitions():
    layout = blockdev.parse_lsblk(json.dumps({'blockdevices': [{
        'name': 'sdb', 'size': 10, 'pttype': 'dos', 'children': [
            {'name': 'sdb1', 'type': 'part', 'size': 5, 'fstype': 'ext4'}]}]}))
    assert [p.number for p in layout.partitions] == [1]


def test_parse_lsblk_no_device():
    with pytest.raises(RuntimeError):
        blockdev.parse_lsblk('{"blockdevices": []}')


@pytest.mark.parametrize('part,number', [
    (None, None), ('', None), (2, 2), ('2', 2), ('p2', 2), ('P12', 12),
    ('disk', 0)])
def test_part_number(part, number):
    assert part_number(part) == number


@pytest.mark.parametrize('part', ['x', 'p', '-1', 'p1x', -1])
def test_invalid_part_number(part):
    with pytest.raises(ValueError):
        part_number(part)


def test_filesystems_of_layout():
    layout = blockdev.parse_lsblk(json.dumps(LSBLK))
    assert [p.number for p in layout.filesystems()] == [1, 2]
    assert [p.number for p in layout.filesystems(2)] == [2]
    with pytest.raises(RuntimeError, match='no file system found on '
                                           'partition 10'):
        layout.filesystems(10)
    with pytest.raises(RuntimeError, match='partition 3 not found'):
        layout.filesystems(3)
    with pytest.raises(RuntimeError, match='no file system found'):
        Layout(10, 'gpt', partitions=[Partition(1)]).filesystems()
    with pytest.raises(RuntimeError, match='no file system found'):
        Layout(10).filesystems()


@pytest.mark.parametrize('device,number,path', [
    ('/dev/nbd0', 1, '/dev/nbd0p1'), ('/dev/sda', 2, '/dev/sda2'),
    ('/dev/mmcblk0', 1, '/dev/mmcblk0p1'), ('/dev/sda', 0, '/dev/sda')])
def test_partition_path(device, number, path):
    assert blockdev.partition_path(device, number) == path


class Calls(list):
    """Commands run (those of the fail set fail)."""


@pytest.fixture
def cmds(monkeypatch):
    calls = Calls()
    calls.fail = set()

    def run(cmd, **kwargs):
        calls.append(cmd)
        code = 1 if cmd[0] in calls.fail else 0
        return SimpleNamespace(returncode=code, stdout='', stderr='boom')

    monkeypatch.setattr(blockdev.commands, 'run', run)
    monkeypatch.setattr(blockdev, 'wait_for', lambda path, timeout: True)
    return calls


def test_mount_all(cmds, tmp_path):
    mounts = Mounts(str(tmp_path / 'base'))
    layout = blockdev.parse_lsblk(json.dumps(LSBLK))
    paths = mounts.mount('/dev/nbd0', layout)
    base = tmp_path / 'base'
    assert paths == [str(base / 'p1'), str(base / 'p2')]
    assert cmds == [['mount', '/dev/nbd0p1', str(base / 'p1')],
                    ['mount', '/dev/nbd0p2', str(base / 'p2')]]
    # mounted partitions are not mounted again
    assert mounts.mount('/dev/nbd0', layout, 'p1') == [str(base / 'p1')]
    assert len(cmds) == 2


def test_mount_read_only(cmds, tmp_path):
    mounts = Mounts(str(tmp_path))
    layout = blockdev.parse_lsblk(json.dumps(LSBLK))
    mounts.mount('/dev/nbd0', layout, 2, readonly=True)
    assert cmds == [['mount', '-o', 'ro', '/dev/nbd0p2',
                     str(tmp_path / 'p2')]]


def test_mount_on_mountpoint(cmds, tmp_path):
    layout = blockdev.parse_lsblk(json.dumps(LSBLK))
    target = tmp_path / 'mnt'
    # a single file system is mounted on the mount point
    assert Mounts('/unused').mount('/dev/nbd0', layout, 'p1',
                                   mountpoint=str(target)) == [str(target)]
    # several below it
    cmds.clear()
    paths = Mounts('/unused').mount('/dev/nbd1', layout,
                                    mountpoint=str(tmp_path / 'all'))
    assert paths == [str(tmp_path / 'all' / 'p1'),
                     str(tmp_path / 'all' / 'p2')]


def test_mount_failure(cmds, tmp_path):
    cmds.fail.add('mount')
    layout = blockdev.parse_lsblk(json.dumps(LSBLK))
    with pytest.raises(RuntimeError, match='could not mount /dev/nbd0p1.*'
                                           'boom'):
        Mounts(str(tmp_path / 'base')).mount('/dev/nbd0', layout, 1)
    # the mount point it created is removed
    assert not (tmp_path / 'base' / 'p1').exists()


def test_umount_all(cmds, tmp_path, monkeypatch):
    layout = blockdev.parse_lsblk(json.dumps(LSBLK))
    mounts = Mounts(str(tmp_path / 'base'))
    mounts.mount('/dev/nbd0', layout)
    user = tmp_path / 'user'
    user.mkdir()
    other = Mounts('/unused')
    other.mount('/dev/nbd1', layout, 1, mountpoint=str(user))
    monkeypatch.setattr(blockdev.os.path, 'ismount', lambda path: True)
    cmds.clear()
    assert mounts.release() == []
    assert cmds == [['sync', '-f', str(tmp_path / 'base' / 'p2')],
                    ['umount', str(tmp_path / 'base' / 'p2')],
                    ['sync', '-f', str(tmp_path / 'base' / 'p1')],
                    ['umount', str(tmp_path / 'base' / 'p1')]]
    assert mounts.points == {}
    assert not (tmp_path / 'base').exists()
    # mount points that existed before are kept
    assert other.release() == []
    assert user.is_dir()


def test_umount_busy(cmds, tmp_path, monkeypatch):
    layout = blockdev.parse_lsblk(json.dumps(LSBLK))
    mounts = Mounts(str(tmp_path))
    mounts.mount('/dev/nbd0', layout, 1)
    mounted = {'value': True}
    monkeypatch.setattr(blockdev.os.path, 'ismount',
                        lambda path: mounted['value'])
    monkeypatch.setattr(blockdev, 'UMOUNT_INTERVAL', 0.01)
    busy = {'count': 3}

    def run(cmd, **kwargs):
        cmds.append(cmd)
        code = 0
        if cmd[:2] == ['umount', str(tmp_path / 'p1')] and busy['count']:
            busy['count'] -= 1
            code = 1
        return SimpleNamespace(returncode=code, stdout='', stderr='')

    monkeypatch.setattr(blockdev.commands, 'run', run)
    # retried while busy
    cmds.clear()
    assert mounts.release(timeout=5) == []
    assert cmds.count(['umount', str(tmp_path / 'p1')]) == 4
    assert mounts.points == {}
    # unmounted lazily once the timeout expired
    mounted['value'] = False
    mounts.mount('/dev/nbd0', layout, 1)
    mounted['value'] = True
    busy['count'] = 1000
    cmds.clear()
    assert mounts.release(timeout=0.05) == [str(tmp_path / 'p1')]
    assert cmds[0] == ['sync', '-f', str(tmp_path / 'p1')]
    assert cmds[-1] == ['umount', '-l', str(tmp_path / 'p1')]
    assert mounts.points == {}


def test_mounts_of(monkeypatch, tmp_path):
    proc = tmp_path / 'mounts'
    proc.write_text('/dev/nbd1p1 /media/mtda/storage/p1 vfat rw 0 0\n'
                    '/dev/nbd1p2 /run/mtda/copy/a\\040b ext4 rw 0 0\n'
                    '/dev/nbd10p1 /media/other ext4 rw 0 0\n'
                    '/dev/nbd1 /media/disk ext4 rw 0 0\n'
                    'proc /proc proc rw 0 0\n')
    monkeypatch.setattr(blockdev, 'PROC_MOUNTS', str(proc))
    assert blockdev.mounts_of('/dev/nbd1') == ['/run/mtda/copy/a b',
                                               '/media/mtda/storage/p1',
                                               '/media/disk']


# -- medium -----------------------------------------------------------------

def test_detect_format_of_block_device(monkeypatch):
    from mtda.storage import medium
    monkeypatch.setattr(medium, 'is_block_device', lambda path: True)
    monkeypatch.setattr(medium.commands, 'check_output',
                        lambda *a, **kw: pytest.fail('qemu-img run'))
    assert medium.Medium('/dev/sda').format == 'raw'


@pytest.mark.parametrize('fmt', ['raw', 'qcow2'])
def test_detect_format_of_image(monkeypatch, tmp_path, fmt):
    from mtda.storage import medium
    calls = []

    def check_output(cmd, **kwargs):
        calls.append(cmd)
        return json.dumps({'format': fmt})

    monkeypatch.setattr(medium.commands, 'check_output', check_output)
    image = tmp_path / 'disk.img'
    image.write_bytes(b'')
    assert medium.Medium(str(image)).format == fmt
    # images in use by qemu may be inspected
    assert '--force-share' in calls[0]


def test_unsupported_format(monkeypatch, tmp_path):
    from mtda.storage import medium
    monkeypatch.setattr(medium.commands, 'check_output',
                        lambda *a, **kw: json.dumps({'format': 'vmdk'}))
    with pytest.raises(RuntimeError, match="unsupported format 'vmdk'"):
        medium.Medium(str(tmp_path / 'disk.vmdk'))


def test_uninspectable_image(monkeypatch, tmp_path):
    from mtda.storage import medium

    def check_output(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(medium.commands, 'check_output', check_output)
    with pytest.raises(RuntimeError, match='could not inspect'):
        medium.detect_format(str(tmp_path / 'missing.img'))


# -- NBD attachments --------------------------------------------------------

@pytest.fixture
def sysfs(monkeypatch, tmp_path):
    """Fake /sys with the nbd module and nbd0..nbd2, nbd0 being in use."""
    root = tmp_path / 'sys'
    (root / 'module' / 'nbd').mkdir(parents=True)
    for n in range(3):
        dev = root / 'block' / f'nbd{n}'
        dev.mkdir(parents=True)
        (dev / 'size').write_text('0\n')
    (root / 'block' / 'nbd0' / 'pid').write_text('1\n')
    (root / 'block' / 'nbd0' / 'size').write_text('100\n')
    (root / 'block' / 'sda').mkdir()
    monkeypatch.setattr(blockdev, 'SYSFS', str(root))
    monkeypatch.setattr(blockdev, 'settle', lambda: None)
    return root


@pytest.fixture
def qemu_nbd(monkeypatch, sysfs):
    """qemu-nbd invocations, connecting the device it is given."""
    from mtda.storage import nbd
    calls = Calls()
    calls.fail = set()

    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == '--connect':
            name = cmd[2].split('/')[-1]
            if name in calls.fail:
                return SimpleNamespace(returncode=1, stdout='',
                                       stderr='busy')
            (sysfs / 'block' / name / 'size').write_text('2048\n')
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(nbd.commands, 'run', run)
    monkeypatch.setattr(nbd.commands, 'check_call',
                        lambda cmd: calls.append(cmd))
    monkeypatch.setattr(CONSTS.STORAGE, 'RUN_DIR', str(sysfs.parent / 'run'))
    return calls


def test_attach_free_device(qemu_nbd):
    from mtda.storage.medium import Medium
    from mtda.storage.nbd import NbdAttachment
    attachment = NbdAttachment(Medium('/img/cow.qcow2', 'qcow2'))
    assert attachment.attach() == '/dev/nbd1'
    assert qemu_nbd == [['qemu-nbd', '--connect', '/dev/nbd1', '--format',
                         'qcow2', '/img/cow.qcow2']]
    assert attachment.detach() is True
    assert qemu_nbd[-1] == ['qemu-nbd', '--disconnect', '/dev/nbd1']
    assert attachment.device is None


def test_attach_read_only(qemu_nbd):
    from mtda.storage.medium import Medium
    from mtda.storage.nbd import NbdAttachment
    with NbdAttachment(Medium('/dev/sda', 'raw'), readonly=True) as a:
        assert a.device == '/dev/nbd1'
    assert qemu_nbd[0] == ['qemu-nbd', '--connect', '/dev/nbd1', '--format',
                           'raw', '--read-only', '/dev/sda']
    assert qemu_nbd[-1] == ['qemu-nbd', '--disconnect', '/dev/nbd1']


def test_attach_skips_busy_device(qemu_nbd):
    from mtda.storage.medium import Medium
    from mtda.storage.nbd import NbdAttachment
    qemu_nbd.fail.add('nbd1')
    assert NbdAttachment(Medium('/a.img', 'raw')).attach() == '/dev/nbd2'


def test_attach_without_free_device(qemu_nbd):
    from mtda.storage.medium import Medium
    from mtda.storage.nbd import NbdAttachment
    qemu_nbd.fail.update(('nbd1', 'nbd2'))
    with pytest.raises(RuntimeError, match='could not attach /a.img: busy'):
        NbdAttachment(Medium('/a.img', 'raw')).attach()


def test_module_loaded_with_partitions(qemu_nbd, sysfs):
    import shutil
    shutil.rmtree(sysfs / 'module' / 'nbd')
    blockdev.load_nbd_module()
    assert qemu_nbd == [['modprobe', 'nbd', 'max_part=16']]


def test_module_reloaded_with_partitions(qemu_nbd, sysfs):
    params = sysfs / 'module' / 'nbd' / 'parameters'
    params.mkdir()
    (params / 'max_part').write_text('16\n')
    blockdev.load_nbd_module()
    assert qemu_nbd == []
    # loaded without partition support: reloaded when unused
    (params / 'max_part').write_text('0\n')
    with pytest.raises(RuntimeError, match='max_part=0.*is in use.*'
                                           'modprobe -r nbd'):
        blockdev.load_nbd_module()
    assert qemu_nbd == []
    (sysfs / 'block' / 'nbd0' / 'pid').unlink()
    (sysfs / 'block' / 'nbd0' / 'size').write_text('0\n')
    blockdev.load_nbd_module()
    assert qemu_nbd == [['modprobe', '-r', 'nbd'],
                        ['modprobe', 'nbd', 'max_part=16']]


def test_attach_device_not_connected(qemu_nbd, monkeypatch):
    from mtda.storage import nbd
    from mtda.storage.medium import Medium
    monkeypatch.setattr(blockdev, 'wait_for_nbd',
                        lambda device, timeout=10: False)
    attachment = nbd.NbdAttachment(Medium('/a.img', 'raw'))
    with pytest.raises(RuntimeError, match='/dev/nbd1 was not connected'):
        attachment.attach()
    assert qemu_nbd[-1] == ['qemu-nbd', '--disconnect', '/dev/nbd1']
    assert attachment.device is None
    assert os.listdir(nbd.state_dir()) == []


def test_attachments_recorded(qemu_nbd):
    from mtda.storage import nbd
    from mtda.storage.medium import Medium
    attachment = nbd.NbdAttachment(Medium('/a.img', 'raw'))
    attachment.attach()
    with open(os.path.join(nbd.state_dir(), 'nbd1.json')) as f:
        assert json.load(f) == {'device': '/dev/nbd1', 'medium': '/a.img',
                                'pid': os.getpid()}
    # the records of this agent are not cleaned up
    assert nbd.cleanup() == []
    attachment.detach()
    assert os.listdir(nbd.state_dir()) == []


def test_cleanup_of_previous_agent(qemu_nbd, monkeypatch, tmp_path):
    from mtda.storage import nbd
    os.makedirs(nbd.state_dir())
    with open(os.path.join(nbd.state_dir(), 'nbd1.json'), 'w') as f:
        json.dump({'device': '/dev/nbd1', 'medium': '/a.img', 'pid': 1}, f)
    sock = tmp_path / 'storage.sock'
    sock.write_text('')
    with open(os.path.join(nbd.state_dir(), 'export-storage.json'),
              'w') as f:
        json.dump({'server': 4242, 'socket': str(sock), 'pid': 1}, f)
    monkeypatch.setattr(blockdev, 'mounts_of',
                        lambda device: ['/media/mtda/storage/p1'])
    unmounted, stopped = [], []
    monkeypatch.setattr(blockdev, 'umount_safely',
                        lambda path, timeout=0, remove=True:
                        unmounted.append(path))
    monkeypatch.setattr(nbd, '_is_qemu_nbd', lambda pid: pid == 4242)
    monkeypatch.setattr(nbd, '_stop_process', stopped.append)
    assert nbd.cleanup() == ['qemu-nbd (4242)', '/dev/nbd1']
    assert unmounted == ['/media/mtda/storage/p1']
    assert qemu_nbd == [['qemu-nbd', '--disconnect', '/dev/nbd1']]
    assert stopped == [4242]
    assert not sock.exists()
    assert os.listdir(nbd.state_dir()) == []


def test_free_nbd_device(sysfs):
    assert blockdev.nbd_devices() == ['nbd0', 'nbd1', 'nbd2']
    assert blockdev.free_nbd_device() == '/dev/nbd1'
    (sysfs / 'block' / 'nbd1' / 'size').write_text('8\n')
    (sysfs / 'block' / 'nbd2' / 'pid').write_text('2\n')
    assert blockdev.free_nbd_device() is None


# -- images written through NBD ---------------------------------------------

class FakeServer:
    def debug(self, level, msg):
        pass

    def notify_write(self, **kwargs):
        pass


@pytest.mark.parametrize('fmt,through_nbd', [('raw', False),
                                             ('qcow2', True)])
def test_image_written_through_nbd(monkeypatch, tmp_path, fmt, through_nbd):
    import mtda.constants as CONSTS
    from mtda.storage.helpers import image
    from mtda.storage.medium import Medium

    target = tmp_path / 'target'
    target.write_bytes(b'\0' * 4)
    events = []

    class Attachment:
        def __init__(self, medium, readonly=None):
            events.append(('attach', medium.path, readonly))

        def attach(self):
            return str(target)

        def detach(self):
            events.append('detach')
            return True

    class Driver(image.Image):
        driver = 'test'

        def __init__(self):
            super().__init__(FakeServer())
            self.file = str(tmp_path / 'disk.img')

        def configure(self, conf):
            pass

        def probe(self):
            return True

        def supports_hotplug(self):
            return False

        def to_host(self):
            return True

        def to_target(self):
            return True

        def _status(self):
            return CONSTS.STORAGE.ON_HOST

        def _write_medium(self):
            path = self.file if fmt == 'qcow2' else str(target)
            return Medium(path, fmt)

        def rollback(self, ignore_missing=False):
            events.append('rollback')

    monkeypatch.setattr(image, 'NbdAttachment', Attachment)
    fsync = os.fsync
    monkeypatch.setattr(image.os, 'fsync',
                        lambda fd: (events.append('fsync'), fsync(fd)))
    driver = Driver()
    assert driver.open() is True
    driver.write(b'data')
    assert driver.close() is True
    assert target.read_bytes() == b'data'
    # the image is flushed to the medium before it is detached
    expected = ['fsync', 'rollback']
    if through_nbd:
        expected = [('attach', driver.file, False), 'fsync', 'detach',
                    'rollback']
    assert events == expected


def test_image_flush_failure(monkeypatch, tmp_path):
    """A medium the image could not be flushed to is reported (close()
    returns False), the storage is closed anyway."""
    import errno
    from mtda.storage.helpers import image

    errors = []
    driver = _image_driver(tmp_path, 8)
    driver.ctx.error = errors.append
    handle = driver.handle

    def fsync(fd):
        raise OSError(errno.EIO, 'Input/output error')

    monkeypatch.setattr(image.os, 'fsync', fsync)
    assert driver.close() is False
    assert driver.handle is None
    assert handle.file.closed
    assert errors == ['storage could not be flushed: '
                      '[Errno 5] Input/output error']


class FixedSizeHandle:
    """Handle of a medium of a fixed size (as a device): data cannot be
    skipped or written past its end."""

    def __init__(self, path, size, error=None):
        self.file = open(path, 'r+b')
        self.size = size
        self.error = error

    def tell(self):
        return self.file.tell()

    def fileno(self):
        return self.file.fileno()

    def seek(self, offset, whence=0):
        import errno
        import io
        if whence == io.SEEK_CUR and self.tell() + offset > self.size:
            raise OSError(errno.EINVAL, 'Invalid argument')
        return self.file.seek(offset, whence)

    def write(self, data):
        import errno
        if self.error is not None:
            raise OSError(self.error, os.strerror(self.error))
        if self.tell() + len(data) > self.size:
            raise OSError(errno.ENOSPC, 'No space left on device')
        return self.file.write(data)

    def flush(self):
        self.file.flush()

    def close(self):
        self.file.close()


def _image_driver(tmp_path, size, config=None):
    """Image driver writing to a medium of size bytes (configured with
    config)."""
    from mtda.storage.helpers import image
    medium = tmp_path / 'medium'
    medium.write_bytes(b'\0' * size)

    class Driver(image.Image):
        driver = 'test'

        def configure(self, conf):
            pass

        def probe(self):
            return True

        def supports_hotplug(self):
            return False

        def to_host(self):
            return True

        def to_target(self):
            return True

        def _status(self):
            return None

    driver = Driver(FakeServer(), config)
    driver.setup()
    driver.handle = FixedSizeHandle(medium, size)
    return driver


def _bmap(image_size, ranges, blksize=4):
    return {'BlockSize': blksize, 'ImageSize': image_size,
            'MappedBlocksCount': sum(last - first + 1
                                     for first, last in ranges),
            'ChecksumType': 'none',
            'BlockMap': [{'first': first, 'last': last, 'chksum': None}
                         for first, last in ranges]}


def test_image_larger_than_medium(tmp_path):
    from mtda.storage.helpers.image import ImageTooLargeError
    driver = _image_driver(tmp_path, 8)
    assert driver.write(b'12345678') == 8
    with pytest.raises(ImageTooLargeError,
                       match=r'^image larger than the shared storage '
                             r'\(8 bytes\)$'):
        driver.write(b'9')


def test_image_with_bmap_larger_than_medium(tmp_path):
    # the skip of unmapped blocks past the end of the medium fails
    from mtda.storage.helpers.image import ImageTooLargeError
    driver = _image_driver(tmp_path, 8)
    driver.setBmap(_bmap(16, [(0, 0), (3, 3)]))
    with pytest.raises(ImageTooLargeError,
                       match='image larger than the shared storage'):
        driver.write(b'1234' + b'\0' * 8 + b'5678')


def test_image_write_error_within_medium(tmp_path):
    import errno
    driver = _image_driver(tmp_path, 8)
    driver.handle.error = errno.EIO
    with pytest.raises(OSError) as e:
        driver.write(b'1234')
    assert e.value.errno == errno.EIO


# -- periodic syncs of image writes -------------------------------------------

@pytest.fixture
def syncs(monkeypatch, tmp_path):
    """Syncs of the medium of _image_driver(): the bytes on the medium
    (flushed) when each sync was requested."""
    from mtda.storage.helpers import image
    medium = tmp_path / 'medium'
    result = []

    def fdatasync(fd):
        assert isinstance(fd, int)
        result.append(len(medium.read_bytes().rstrip(b'\0')))

    monkeypatch.setattr(image.os, 'fdatasync', fdatasync)
    return result


def test_image_synced_every_interval(tmp_path, syncs):
    driver = _image_driver(tmp_path, 64, {'sync-interval': '8B'})
    assert driver.sync_interval == 8
    for _ in range(9):
        assert driver.write(b'abc') == 3
    # floor(27 / 8) syncs, the data written being flushed first
    assert syncs == [9, 18, 24]


def test_image_sync_counts_skipped_blocks(tmp_path, syncs):
    driver = _image_driver(tmp_path, 64, {'sync-interval': '8B'})
    driver.setBmap(_bmap(32, [(0, 0), (6, 7)]))
    assert driver.write(b'1234' + b'\0' * 20 + b'56781234') == 32
    # 4 bytes written, 20 skipped (once synced although past two
    # intervals: nothing more to sync), 8 written
    assert syncs == [4, 32]


def test_image_sync_disabled(tmp_path, syncs):
    driver = _image_driver(tmp_path, 64, {'sync-interval': '0'})
    assert driver.sync_interval == 0
    for _ in range(16):
        driver.write(b'abcd')
    assert syncs == []


def test_image_sync_interval_default(tmp_path):
    driver = _image_driver(tmp_path, 8)
    assert driver.sync_interval == 64 * 1024**2


@pytest.mark.parametrize('value', ['64', 'fast', '-1MiB', '1XiB'])
def test_image_invalid_sync_interval(tmp_path, value):
    with pytest.raises(ValueError, match='invalid sync-interval'):
        _image_driver(tmp_path, 8, {'sync-interval': value})


def test_image_sync_failure(tmp_path, monkeypatch):
    import errno
    from mtda.storage.helpers import image

    def fdatasync(fd):
        raise OSError(errno.EIO, 'Input/output error')

    monkeypatch.setattr(image.os, 'fdatasync', fdatasync)
    driver = _image_driver(tmp_path, 64, {'sync-interval': '8B'})
    assert driver.write(b'1234') == 4
    with pytest.raises(OSError) as e:
        driver.write(b'5678')
    assert e.value.errno == errno.EIO


def test_image_sync_counter_reset_on_open(tmp_path, syncs):
    from mtda.storage.medium import Medium
    driver = _image_driver(tmp_path, 64, {'sync-interval': '8B'})
    driver.write(b'123456')
    driver.handle.close()
    driver.handle = None
    driver.file = str(tmp_path / 'medium')
    driver._rollback = False
    driver._write_medium = lambda: Medium(driver.file, 'raw')
    driver.ctx.debug = lambda level, msg: None
    assert driver._open() is True
    driver.write(b'1234')
    assert syncs == []
    driver.write(b'5678')
    assert len(syncs) == 1
    driver.handle.close()


def test_resolve_user(monkeypatch):
    monkeypatch.setattr(blockdev.pwd, 'getpwnam',
                        lambda name: SimpleNamespace(pw_uid=1001)
                        if name == 'alice' else (_ for _ in ()).throw(
                            KeyError(name)))
    assert blockdev.resolve_user(1002) == 1002
    assert blockdev.resolve_user('1002') == 1002
    assert blockdev.resolve_user('alice') == 1001
    monkeypatch.setenv('SUDO_USER', 'alice')
    assert blockdev.resolve_user('') == 1001
    monkeypatch.delenv('SUDO_USER', raising=False)
    with pytest.raises(RuntimeError, match='SUDO_USER is not set'):
        blockdev.resolve_user('')
    with pytest.raises(RuntimeError, match="unknown user 'bob'"):
        blockdev.resolve_user('bob')


def test_set_and_restore_owner(monkeypatch, tmp_path):
    dev = tmp_path / 'nbd0'
    p1 = tmp_path / 'nbd0p1'
    dev.write_bytes(b'')
    p1.write_bytes(b'')
    os.chmod(dev, 0o660)
    os.chmod(p1, 0o660)
    chowned = []
    monkeypatch.setattr(blockdev.os, 'chown',
                        lambda path, uid, gid: chowned.append(
                            (path, uid, gid)))
    layout = Layout(100, 'gpt', partitions=[Partition(1, str(p1), 50, 'vfat')])
    prev = blockdev.set_owner(str(dev), layout, 1001)
    assert chowned == [(str(dev), 1001, -1), (str(p1), 1001, -1)]
    assert prev[str(dev)][2] == 0o660
    assert prev[str(p1)][2] == 0o660

    chowned.clear()
    os.chmod(dev, 0o600)
    p1.unlink()  # gone after disconnect
    blockdev.restore_owner(prev)
    assert chowned == [(str(dev), prev[str(dev)][0], prev[str(dev)][1]),
                       (str(p1), prev[str(p1)][0], prev[str(p1)][1])]
    assert (os.stat(dev).st_mode & 0o777) == 0o660
