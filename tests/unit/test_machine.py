# ---------------------------------------------------------------------------
# Unit tests for the machines (qemu backend)
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import configparser
import os

import pytest

import mtda.machine.qemu
from conftest import FakeDriverContext, storage_drivers
from mtda.machine.qemu import QemuBackend
from mtda.subsystem import default_instance


@pytest.fixture(autouse=True)
def state_dir(tmp_path, monkeypatch):
    # keep the firmware state and UUID of the tests away from the system
    path = tmp_path / 'state'
    monkeypatch.setattr(QemuBackend, 'state_dir', str(path))
    return path


@pytest.fixture
def qemu_config(tmp_path):
    (tmp_path / 'shared.img').write_bytes(b'')
    (tmp_path / 'data.img').write_bytes(b'')
    return ('[machine]\ntype = qemu\n'
            f'runtime-dir = {tmp_path}/run\n'
            'vnc = 5901\n'
            '[console.debug]\ndriver = qemu\n'
            '[console]\ndriver = qemu\n'
            '[storage]\ndriver = qemu\n'
            f'device = {tmp_path}/shared.img\n'
            '[keyboard]\ndriver = qemu\n'
            '[mouse]\ndriver = qemu\n'
            '[video]\ndriver = qemu\n'
            '[storage.data]\ndriver = qemu\n'
            f'device = {tmp_path}/data.img\n')


def _backend(config):
    parser = configparser.ConfigParser()
    parser.read_string(config)
    backend = QemuBackend(FakeDriverContext())
    backend.configure(parser)
    return backend


def _options(cmd, option):
    return [cmd[i + 1] for i, arg in enumerate(cmd) if arg == option]


def test_physical_machine_rejects_qemu_drivers(make_server):
    with pytest.raises(ValueError, match="console driver 'qemu' requires a "
                                         "qemu machine"):
        make_server('[console]\ndriver = qemu\n')


def test_qemu_endpoints_injected(make_server, qemu_config, tmp_path):
    s = make_server(qemu_config)
    run = f'{tmp_path}/run'
    assert s.machine.type == 'qemu'
    assert s.machine.backend.qmp.path == f'{run}/qmp-machine.sock'
    assert s.console_services['default'].driver.pipe == f'{run}/console-default'
    assert s.console_services['debug'].driver.pipe == f'{run}/console-debug'
    assert s.storage_service.driver.qmp.path == f'{run}/qmp-storage.sock'
    assert s.storage_service.driver.bootindex == 100
    assert s.input_service.keyboard.qmp.path == f'{run}/qmp-keyboard.sock'
    assert s.input_service.mouse.qmp.path == f'{run}/qmp-mouse.sock'
    assert s.video_service.driver.qmp.path == f'{run}/qmp-video.sock'
    assert s.video_service.driver.vnc == 5901
    assert 'rfbsrc host=example port=5901 !' in s.video_service.driver.url('example')
    data = s.storage_services['data'].driver
    assert data.qmp.path == f'{run}/qmp-storage-data.sock'
    assert data.bootindex == 101


def _qemu_storages(tmp_path, *sections):
    config = ('[machine]\ntype = qemu\n'
              f'runtime-dir = {tmp_path}/run\n')
    for section in sections:
        image = tmp_path / f'{section}.img'
        image.write_bytes(b'')
        config += f'[{section}]\ndriver = qemu\ndevice = {image}\n'
    return config


def test_qemu_storages(make_server, tmp_path):
    # the default storage comes first, whatever the configuration order
    s = make_server(_qemu_storages(tmp_path, 'storage.data', 'storage',
                                   'storage.more'))
    run = f'{tmp_path}/run'
    storages = storage_drivers(s)
    assert list(storages) == ['data', 'default', 'more']
    assert default_instance('storage', s.storage_services) == 'default'
    assert s.storage_service.driver is storages['default']
    assert [(d.qmp.path, d.bootindex, d.device_id)
            for d in storages.values()] == [
        (f'{run}/qmp-storage-data.sock', 101, 'usb-storage-data'),
        (f'{run}/qmp-storage.sock', 100, 'usb-storage'),
        (f'{run}/qmp-storage-more.sock', 102, 'usb-storage-more')]
    assert _options(s.machine.backend.build_command(), '-qmp') == [
        f'unix:{run}/qmp-{name}.sock,server=on,wait=off'
        for name in ('machine', 'storage-data', 'storage', 'storage-more')]


def test_qemu_storages_without_default(make_server, tmp_path):
    s = make_server(_qemu_storages(tmp_path, 'storage.b', 'storage.a'))
    assert default_instance('storage', s.storage_services) is None
    assert s.storage_service is None
    # configuration order
    assert [d.bootindex for d in storage_drivers(s).values()] == [100, 101]


def test_qemu_storage_device_id_setting(make_server, tmp_path):
    s = make_server(_qemu_storages(tmp_path, 'storage.data') +
                    'name = stick\n')
    assert s.storage_services['data'].driver.device_id == 'stick'


def test_qemu_storage_default_image(make_server, tmp_path):
    s = make_server('[machine]\ntype = qemu\n'
                    '[storage]\ndriver = qemu\n'
                    '[storage.data]\ndriver = qemu\n')
    assert os.path.exists(f'{tmp_path}/state/usb-storage.img')
    assert os.path.exists(f'{tmp_path}/state/usb-storage-data.img')
    assert s.storage_services['default'].driver.size == 1024**3
    assert s.storage_services['data'].driver.file == \
        f'{tmp_path}/state/usb-storage-data.img'
    assert s.storage_services['data'].driver.size == 1024**3


def test_qemu_storage_custom_state_dir(make_server, tmp_path):
    state = tmp_path / 'custom-state'
    s = make_server('[machine]\ntype = qemu\n'
                    f'state-dir = {state}\n'
                    '[storage]\ndriver = qemu\n'
                    '[storage.data]\ndriver = qemu\n')
    assert os.path.exists(f'{state}/usb-storage.img')
    assert os.path.exists(f'{state}/usb-storage-data.img')
    assert s.storage_services['data'].driver.file == \
        f'{state}/usb-storage-data.img'
    assert s.storage_services['data'].driver.size == 1024**3


def test_qemu_explicit_endpoints_kept(make_server, tmp_path):
    s = make_server('[machine]\ntype = qemu\nruntime-dir = /run/q\n'
                    '[keyboard]\ndriver = qemu\nqmp = /custom/qmp.sock\n'
                    '[console]\ndriver = qemu\npipe = /custom/serial\n')
    assert s.input_service.keyboard.qmp.path == '/custom/qmp.sock'
    assert s.console_services['default'].driver.pipe == '/custom/serial'
    assert list(s.machine.backend.qmp_sockets.values()) == \
        ['/run/q/qmp-machine.sock', '/custom/qmp.sock']


def test_qemu_command_line(make_server, qemu_config, tmp_path):
    s = make_server(qemu_config)
    run = f'{tmp_path}/run'
    cmd = s.machine.backend.build_command('/run/pid', 'some-uuid')
    assert cmd[:3] == ['kvm', '-daemonize', '-S']
    # one QMP socket for the machine (power) and per consumer
    assert _options(cmd, '-qmp') == [
        f'unix:{run}/qmp-{name}.sock,server=on,wait=off'
        for name in ('machine', 'storage', 'storage-data', 'keyboard',
                     'mouse', 'video')]
    assert not any('qmp-power' in arg for arg in cmd)
    # one pipe per qemu console: the default console first
    assert _options(cmd, '-chardev')[:2] == [
        f'pipe,id=con-default,path={run}/console-default',
        f'pipe,id=con-debug,path={run}/console-debug']
    assert _options(cmd, '-serial') == ['chardev:con-default',
                                        'chardev:con-debug']
    assert _options(cmd, '-vnc') == ['127.0.0.1:1']
    assert _options(cmd, '-uuid') == ['some-uuid']
    assert _options(cmd, '-pidfile') == ['/run/pid']


def test_qemu_console_index(make_server):
    s = make_server('[machine]\ntype = qemu\nruntime-dir = /run/q\n'
                    '[console]\ndriver = qemu\n'
                    '[console.a]\ndriver = qemu\n'
                    '[console.b]\ndriver = qemu\nindex = 0\n'
                    '[console.c]\ndriver = qemu\nindex = 4\n')
    ports = s.machine.backend.serial_ports()
    assert [p[0] if p else None for p in ports] == \
        ['b', 'default', 'a', None, 'c']
    cmd = s.machine.backend.build_command()
    assert _options(cmd, '-serial') == [
        'chardev:con-b', 'chardev:con-default', 'chardev:con-a', 'none',
        'chardev:con-c']


def test_qemu_console_index_errors(make_server):
    s = make_server('[machine]\ntype = qemu\n'
                    '[console]\ndriver = qemu\nindex = 1\n'
                    '[console.a]\ndriver = qemu\nindex = 1\n')
    with pytest.raises(ValueError, match='same index 1'):
        s.machine.backend.serial_ports()
    with pytest.raises(ValueError, match="invalid index of console 'a'"):
        make_server('[machine]\ntype = qemu\n'
                    '[console.a]\ndriver = qemu\nindex = -1\n')


def test_qemu_non_qemu_drivers_untouched(make_server):
    s = make_server('[machine]\ntype = qemu\nruntime-dir = /run/q\n'
                    '[power.psu]\ndriver = shellcmd\n'
                    '[console]\ndriver = qemu\n')
    assert 'qmp' not in s.power_services['psu'].driver.config
    assert s.machine.backend.qmp_sockets == {
        'machine': '/run/q/qmp-machine.sock'}


def test_qemu_machine_settings(tmp_path):
    backend = _backend('[machine]\ntype = qemu\n'
                       'executable = qemu-system-x86_64\n'
                       'cpu = host\nsmp = 2\nmodel = q35\nmemory = 1024MiB\n'
                       'hostname = vm\nssh = 2200\nwatchdog = i6300esb\n'
                       f'disk.0 = {tmp_path}/a.img\n'
                       f'disk.1 = {tmp_path}/b.img\n')
    assert backend.drives == [(f'{tmp_path}/a.img', False),
                              (f'{tmp_path}/b.img', False)]
    cmd = backend.build_command()
    assert cmd[0] == 'qemu-system-x86_64'
    assert _options(cmd, '-m') == ['1024']
    assert _options(cmd, '-cpu') == ['host']
    assert _options(cmd, '-smp') == ['2']
    assert _options(cmd, '-machine') == ['q35']
    assert 'user,id=net0,hostfwd=tcp::2200-:22,hostname=vm' in cmd
    devices = _options(cmd, '-device')
    assert 'ide-hd,drive=hd0,bootindex=0' in devices
    assert 'ide-hd,drive=hd1,bootindex=1' in devices
    assert 'i6300esb,id=watchdog0' in devices
    assert f'if=none,id=hd1,format=qcow2,file={tmp_path}/b.img' in \
        _options(cmd, '-drive')


def test_qemu_firmware_config(state_dir):
    backend = _backend('[machine]\ntype = qemu\n'
                       '[efi]\npflash_ro = /fw/ro.fd\npflash_rw = /fw/rw.fd\n'
                       '[legacy]\n')
    assert backend.firmware() == 'efi'
    cmd = backend.build_command()
    assert _options(cmd, '-drive') == [
        'if=pflash,format=raw,readonly=on,file=/fw/ro.fd',
        'if=pflash,format=raw,file=/fw/rw.fd']

    # switching while qemu is not running only selects the firmware
    assert backend.firmware('legacy') == 'legacy'
    assert (state_dir / 'qemu-firmware').read_text() == 'legacy\n'
    assert _options(backend.build_command(), '-drive') == []
    with pytest.raises(ValueError, match='unsupported firmware mode'):
        backend.firmware('uefi')

    # the selected firmware is remembered
    backend = _backend('[machine]\ntype = qemu\n[efi]\npflash_ro = /fw\n')
    assert backend.firmware() == 'legacy'


def test_qemu_firmware_default():
    assert _backend('[machine]\ntype = qemu\n[legacy]\nbios = /bios\n'
                    ).firmware() == 'legacy'
    backend = _backend('[machine]\ntype = qemu\n[legacy]\n')
    with pytest.raises(ValueError, match='efi firmware is not configured'):
        backend.check_firmware('efi')
    with pytest.raises(ValueError, match="no \\[efi\\] section"):
        _backend('[machine]\ntype = qemu\n[firmware]\ndefault = efi\n')


def test_qemu_firmware_restarts_qemu():
    backend = _backend('[machine]\ntype = qemu\n[efi]\npflash_ro = /fw\n'
                       '[legacy]\n')
    events = []
    backend.pidOfQemu = 42
    backend.stop = lambda: events.append('stop') or True
    backend.start = lambda: events.append('start') or True
    assert backend.firmware('legacy') == 'legacy'
    assert events == ['stop', 'start']

    backend.start = lambda: False
    with pytest.raises(RuntimeError, match='could not be restarted'):
        backend.firmware('efi')


def test_qemu_disk_non_existent(tmp_path):
    disk = tmp_path / 'missing.img'
    backend = _backend(f'[machine]\ntype = qemu\ndisk.0 = {disk}\n')
    with pytest.raises(ValueError, match="does not exist! Create it first, e.g.: qemu-img create"):
        backend._create_disks()


def test_qemu_disk_unsupported_format(tmp_path, monkeypatch):
    disk = tmp_path / 'ssd.img'
    disk.write_bytes(b'')
    backend = _backend(f'[machine]\ntype = qemu\ndisk.0 = {disk}\n')
    monkeypatch.setattr(mtda.machine.qemu.commands, 'check_output',
                        lambda cmd, encoding=None: '{"format": "vmdk"}')
    with pytest.raises(ValueError, match='unsupported format'):
        backend._create_disks()


def test_qemu_disk_formats_accepted(tmp_path, monkeypatch):
    raw_disk = tmp_path / 'raw.img'
    raw_disk.write_bytes(b'')
    qcow_disk = tmp_path / 'qcow.img'
    qcow_disk.write_bytes(b'')

    backend = _backend(f'[machine]\ntype = qemu\n'
                       f'disk.0 = {raw_disk}\n'
                       f'disk.1 = {qcow_disk}\n')

    def fake_check_output(cmd, encoding=None):
        target = cmd[-1]
        if target == str(raw_disk):
            return '{"format": "raw"}'
        return '{"format": "qcow2"}'

    monkeypatch.setattr(mtda.machine.qemu.commands, 'check_output', fake_check_output)
    backend._create_disks()
    cmd = backend.build_command()
    drives = _options(cmd, '-drive')
    assert f'if=none,id=hd0,format=raw,file={raw_disk}' in drives
    assert f'if=none,id=hd1,format=qcow2,file={qcow_disk}' in drives


def test_qemu_disk_ephemeral(tmp_path):
    backend = _backend('[machine]\ntype = qemu\n'
                       f'disk.0 = {tmp_path}/a.img\n'
                       f'disk.1 = {tmp_path}/b.img\n'
                       'disk.1.ephemeral = yes\n'
                       f'disk.2 = {tmp_path}/c.img\n'
                       'disk.2.ephemeral = false\n')
    assert backend.drives == [(f'{tmp_path}/a.img', False),
                              (f'{tmp_path}/b.img', True),
                              (f'{tmp_path}/c.img', False)]
    drives = _options(backend.build_command(), '-drive')
    assert f'if=none,id=hd0,format=qcow2,file={tmp_path}/a.img' in drives
    assert f'if=none,id=hd1,format=qcow2,file={tmp_path}/b.img,' \
           'snapshot=on' in drives
    assert f'if=none,id=hd2,format=qcow2,file={tmp_path}/c.img' in drives


def test_qemu_disk_ephemeral_invalid(tmp_path):
    with pytest.raises(ValueError):
        _backend('[machine]\ntype = qemu\n'
                 f'disk.0 = {tmp_path}/a.img\n'
                 'disk.0.ephemeral = maybe\n')


def test_qemu_invalid_settings():
    with pytest.raises(ValueError, match='invalid UUID'):
        _backend('[machine]\ntype = qemu\nuuid = nope\n')
    with pytest.raises(ValueError, match='invalid VNC port'):
        _backend('[machine]\ntype = qemu\nvnc = 80\n')


def test_qemu_state_dir(tmp_path):
    state = tmp_path / 'custom'
    backend = _backend(f'[machine]\ntype = qemu\nstate-dir = {state}\n'
                       '[efi]\npflash_ro = /fw\n[legacy]\n')
    assert backend.firmware('legacy') == 'legacy'
    assert (state / 'qemu-firmware').read_text() == 'legacy\n'
    vm_uuid = backend._vm_uuid()
    assert (state / 'qemu-uuid').read_text() == vm_uuid + '\n'
    # both are read back from there
    backend = _backend(f'[machine]\ntype = qemu\nstate-dir = {state}\n'
                       '[efi]\npflash_ro = /fw\n')
    assert backend.firmware() == 'legacy'
    assert backend._vm_uuid() == vm_uuid


def test_qemu_swtpm(tmp_path):
    backend = _backend('[machine]\ntype = qemu\nswtpm = none\n')
    assert backend.swtpm is None
    assert '-tpmdev' not in backend.build_command()

    swtpm = tmp_path / 'swtpm'
    backend = _backend(f'[machine]\ntype = qemu\nswtpm = {swtpm}\n')
    assert backend.swtpm == str(swtpm)
    assert _options(backend.build_command(), '-tpmdev') == [
        'emulator,id=tpm0,chardev=chrtpm']


def test_qemu_configure_resets_endpoints():
    backend = _backend('[machine]\ntype = qemu\n')
    console = type('Console', (), {'machine': 'qemu'})
    power = type('Power', (), {'machine': 'qemu'})
    storage = type('Storage', (), {'machine': 'qemu'})

    def resolve():
        backend.resolve('power', 'power', power, {})
        backend.resolve('console', 'console', console, {})
        return backend.resolve('storage', 'data', storage, {})

    assert resolve()['bootindex'] == '100'
    parser = configparser.ConfigParser()
    parser.read_string('[machine]\ntype = qemu\n'
                       '[storage]\n[storage.data]\n')
    backend.configure(parser)
    assert list(backend.qmp_sockets) == ['machine']
    assert backend.serial_ports() == []
    assert resolve()['bootindex'] == '101'
    cmd = backend.build_command()
    assert len(_options(cmd, '-qmp')) == 2
    assert len(_options(cmd, '-serial')) == 1


def test_qemu_load_config_twice(make_server, qemu_config):
    s = make_server(qemu_config)
    first = list(s.storage_services.values())
    s.load_config(config_files='test.ini')
    services = list(s.storage_services.values())
    assert len(services) == 2
    listeners = s.machine.power.listeners
    assert [listener for listener in listeners
            if listener in first + services] == services
    # only the services of the new configuration are listeners
    assert listeners == s.services
    cmd = s.machine.backend.build_command()
    assert len(_options(cmd, '-qmp')) == 6
    assert len(_options(cmd, '-serial')) == 2


def test_machine_activation_failure(make_server, capsys):
    s = make_server()

    def fail():
        raise ValueError('pflash missing')

    s.machine.backend.activate = fail
    assert s.start() is False
    err = capsys.readouterr().err
    assert 'pflash missing' in err
    assert 'could not be started' in err


def test_machine_probes_backend(make_server):
    s = make_server()
    s.machine.backend.probe = lambda: False
    assert s.start() is False


def test_machine_probe_waits_for_devices(make_server):
    s = make_server()
    calls = []
    s.device_wait_timeout = 7
    s.machine.subsystems.wait_for_devices = \
        lambda timeout: calls.append(('wait', timeout)) or False
    s.machine.subsystems.probe = lambda: calls.append('probe') or True
    assert s.machine.probe() is False
    # drivers are not probed when their devices are missing
    assert calls == [('wait', 7)]
    s.machine.subsystems.wait_for_devices = \
        lambda timeout: calls.append(('wait', timeout)) or True
    assert s.machine.probe() is True
    assert calls == [('wait', 7), ('wait', 7), 'probe']


def test_machine_probe_default_timeout(make_server):
    import mtda.constants as CONSTS
    s = make_server()
    # agents not providing the setting
    del s.device_wait_timeout
    machine = s.machine
    timeouts = []
    machine.subsystems.wait_for_devices = \
        lambda timeout: timeouts.append(timeout) or True
    assert machine.probe() is True
    assert timeouts == [CONSTS.DEFAULTS.DEVICE_WAIT_TIMEOUT]


def test_qemu_cleanup_leftovers_from_pidfiles(tmp_path, monkeypatch):
    import os
    backend = _backend(f'[machine]\ntype = qemu\nruntime-dir = {tmp_path}/run\n')
    os.makedirs(backend.runtime_dir, exist_ok=True)

    with open(backend.qemu_pid_file, 'w') as f:
        f.write('12345\n')
    with open(backend.swtpm_pid_file, 'w') as f:
        f.write('12346\n')
    os.makedirs(backend.swtpm_dir, exist_ok=True)
    with open(backend.swtpm_sock, 'w') as f:
        f.write('')

    killed = []
    monkeypatch.setattr('mtda.machine.qemu.System.kill',
                        lambda name, pid: killed.append((name, pid)) or False)

    backend.cleanup_leftovers()

    assert ('qemu', 12345) in killed
    assert ('swtpm', 12346) in killed
    assert not os.path.exists(backend.qemu_pid_file)
    assert not os.path.exists(backend.swtpm_pid_file)
    assert not os.path.exists(backend.swtpm_sock)


def test_qemu_cleanup_leftovers_by_uuid(tmp_path, monkeypatch):
    test_uuid = '11111111-2222-3333-4444-555555555555'
    backend = _backend(f'[machine]\ntype = qemu\nruntime-dir = {tmp_path}/run\nuuid = {test_uuid}\n')

    class FakeProc:
        def __init__(self, pid, cmdline):
            self.info = {'pid': pid, 'cmdline': cmdline}

    fake_procs = [
        FakeProc(9999, ['qemu-system-x86_64', '-uuid', test_uuid]),
        FakeProc(8888, ['some-other-process'])
    ]

    killed = []
    monkeypatch.setattr('mtda.machine.qemu.psutil.process_iter',
                        lambda attrs: fake_procs)
    monkeypatch.setattr('mtda.machine.qemu.System.kill',
                        lambda name, pid: killed.append((name, pid)) or False)

    backend.cleanup_leftovers()
    assert ('qemu', 9999) in killed
    assert ('qemu', 8888) not in killed


def test_qemu_stop_removes_pidfiles(tmp_path, monkeypatch):
    import os
    backend = _backend(f'[machine]\ntype = qemu\nruntime-dir = {tmp_path}/run\n')
    os.makedirs(backend.runtime_dir, exist_ok=True)
    with open(backend.qemu_pid_file, 'w') as f:
        f.write('54321\n')
    backend.pidOfQemu = 54321

    killed = []
    monkeypatch.setattr('mtda.machine.qemu.System.kill',
                        lambda name, pid: killed.append((name, pid)) or False)

    assert backend.stop() is True
    assert backend.pidOfQemu is None
    assert ('qemu', 54321) in killed
    assert not os.path.exists(backend.qemu_pid_file)


def test_qemu_activate_calls_cleanup(tmp_path):
    backend = _backend(f'[machine]\ntype = qemu\nruntime-dir = {tmp_path}/run\n')
    events = []
    backend.cleanup_leftovers = lambda: events.append('cleanup')
    backend.start = lambda: events.append('start') or True

    assert backend.activate() is True
    assert events == ['cleanup', 'start']


def test_machine_options_validation(make_server, tmp_path):
    # qemu accepts its declared options and disk.<n> patterns
    make_server('[machine]\ntype = qemu\n'
                f'disk.0 = {tmp_path}/a.img\ndisk.0.ephemeral = yes\n')
    with pytest.raises(RuntimeError,
                       match="unknown option 'poll' in \\[machine\\]"):
        make_server('[machine]\ntype = qemu\npoll = 5\n')
    with pytest.raises(RuntimeError,
                       match="unknown option 'disk.0.foo' in \\[machine\\]"):
        make_server('[machine]\ntype = qemu\ndisk.0.foo = yes\n')

    # docker accepts its declared options and rejects others
    make_server('[machine]\ntype = docker\nname = target\n'
                'base-image = debian\nimage = target:1\ncommand = sh\n')
    with pytest.raises(RuntimeError,
                       match="unknown option 'cpu' in \\[machine\\]"):
        make_server('[machine]\ntype = docker\ncpu = host\n')

    # physical rejects backend options (explicit or default type)
    with pytest.raises(RuntimeError,
                       match="unknown option 'cpu' in \\[machine\\]"):
        make_server('[machine]\ntype = physical\ncpu = host\n')
    with pytest.raises(RuntimeError,
                       match="unknown option 'poll' in \\[machine\\]"):
        make_server('[machine]\npoll = 5\n')

    # [DEFAULT] keys inherited by configparser do not trigger an error
    make_server('[DEFAULT]\nextra = 1\n[machine]\ntype = physical\n')
