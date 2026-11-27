# ---------------------------------------------------------------------------
# Unit tests for the system information of the agent host
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import os

import pytest

import mtda.support.sysinfo
from mtda.support.sysinfo import SystemInfo

AF_LINK = 17
AF_INET = 2
AF_INET6 = 10


class FakeNetifaces:
    """Replacement for the netifaces module."""

    AF_LINK = AF_LINK
    AF_INET = AF_INET
    AF_INET6 = AF_INET6

    def __init__(self, interfaces, failing=()):
        self._interfaces = interfaces
        self._failing = failing

    def interfaces(self):
        return list(self._interfaces)

    def ifaddresses(self, name):
        if name in self._failing:
            raise ValueError('cannot read ' + name)
        return self._interfaces[name]


@pytest.fixture
def fake_system(monkeypatch):
    """Fake hostname, uname and netifaces (no interfaces by default)."""
    monkeypatch.setattr(mtda.support.sysinfo.socket, 'gethostname',
                        lambda: 'mtda-test')
    uname = os.uname_result(('Linux', 'mtda-test', '6.12.25-v8',
                             '#1 SMP', 'aarch64'))
    monkeypatch.setattr(mtda.support.sysinfo.os, 'uname', lambda: uname)
    monkeypatch.setattr(mtda.support.sysinfo, 'netifaces',
                        FakeNetifaces({}))


def write(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def make(root, interfaces=None, failing=(), monkeypatch=None):
    if interfaces is not None:
        monkeypatch.setattr(mtda.support.sysinfo, 'netifaces',
                            FakeNetifaces(interfaces, failing))
    return SystemInfo('1.2.3', root=str(root))


# -- describe() -------------------------------------------------------------

def test_describe_keys(tmp_path, fake_system):
    info = make(tmp_path).describe()
    assert set(info) == {'hostname', 'machine_id', 'os_release', 'kernel',
                         'arch', 'version', 'uptime', 'agent_uptime',
                         'interfaces'}
    assert info['hostname'] == 'mtda-test'
    assert info['kernel'] == '6.12.25-v8'
    assert info['arch'] == 'aarch64'
    assert info['version'] == '1.2.3'


def test_empty_root(tmp_path, fake_system):
    info = make(tmp_path).describe()
    assert info['machine_id'] is None
    assert info['os_release'] == {}
    assert info['uptime'] is None
    assert info['interfaces'] == []


def test_hostname_property(tmp_path, fake_system):
    si = make(tmp_path)
    assert si.hostname == 'mtda-test'
    assert si.describe()['hostname'] == si.hostname


# -- machine-id -------------------------------------------------------------

def test_machine_id(tmp_path, fake_system):
    write(tmp_path, 'etc/machine-id', '3f2a0123456789abcdef\n')
    assert make(tmp_path).describe()['machine_id'] == '3f2a0123456789abcdef'


def test_machine_id_missing(tmp_path, fake_system):
    assert make(tmp_path).describe()['machine_id'] is None


def test_machine_id_empty(tmp_path, fake_system):
    write(tmp_path, 'etc/machine-id', '\n')
    assert make(tmp_path).describe()['machine_id'] is None


def test_machine_id_unreadable(tmp_path, fake_system):
    # a directory cannot be read as a file (OSError)
    (tmp_path / 'etc' / 'machine-id').mkdir(parents=True)
    assert make(tmp_path).describe()['machine_id'] is None


# -- os-release -------------------------------------------------------------

OS_RELEASE = '''\
# comment line
PRETTY_NAME="Debian GNU/Linux 13 (trixie)"

NAME="Debian GNU/Linux"
VERSION_ID='13'
VERSION_CODENAME=trixie
DEBIAN_VERSION_FULL=13.2
  # indented comment
VARIANT="mtda \\"image\\" \\$x \\\\ \\`y\\`"
ID=debian
'''


def test_os_release(tmp_path, fake_system):
    write(tmp_path, 'etc/os-release', OS_RELEASE)
    assert make(tmp_path).describe()['os_release'] == {
        'NAME': 'Debian GNU/Linux',
        'VERSION_ID': '13',
        'VERSION_CODENAME': 'trixie',
        'DEBIAN_VERSION_FULL': '13.2',
        'VARIANT': 'mtda "image" $x \\ `y`',
    }


def test_os_release_fallback(tmp_path, fake_system):
    write(tmp_path, 'usr/lib/os-release', 'NAME=Fallback\nBUILD_ID=42\n')
    assert make(tmp_path).describe()['os_release'] == {
        'NAME': 'Fallback', 'BUILD_ID': '42'}


def test_os_release_etc_preferred(tmp_path, fake_system):
    write(tmp_path, 'etc/os-release', 'NAME=Etc\n')
    write(tmp_path, 'usr/lib/os-release', 'NAME=Usr\n')
    assert make(tmp_path).describe()['os_release'] == {'NAME': 'Etc'}


def test_os_release_missing(tmp_path, fake_system):
    assert make(tmp_path).describe()['os_release'] == {}


def test_os_release_unbalanced_quote(tmp_path, fake_system):
    write(tmp_path, 'etc/os-release', 'NAME="broken\nVERSION_ID=1\n')
    assert make(tmp_path).describe()['os_release'] == {
        'NAME': '"broken', 'VERSION_ID': '1'}


def test_os_release_single_quotes_literal(tmp_path, fake_system):
    write(tmp_path, 'etc/os-release', "VARIANT='a \\$b'\nBUILD_ID=\"\"\n")
    assert make(tmp_path).describe()['os_release'] == {
        'VARIANT': 'a \\$b', 'BUILD_ID': ''}


# -- uptime -----------------------------------------------------------------

def test_uptime(tmp_path, fake_system):
    write(tmp_path, 'proc/uptime', '12345.67 54321.00\n')
    assert make(tmp_path).describe()['uptime'] == 12345.67


def test_uptime_missing(tmp_path, fake_system):
    assert make(tmp_path).describe()['uptime'] is None


def test_uptime_garbage(tmp_path, fake_system):
    write(tmp_path, 'proc/uptime', 'garbage\n')
    assert make(tmp_path).describe()['uptime'] is None


def test_agent_uptime(tmp_path, fake_system, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(mtda.support.sysinfo.time, 'monotonic',
                        lambda: now[0])
    si = make(tmp_path)
    assert si.describe()['agent_uptime'] == 0.0
    now[0] = 142.5
    assert si.describe()['agent_uptime'] == 42.5
    now[0] = 200.0
    assert si.describe()['agent_uptime'] == 100.0


def test_agent_uptime_real_clock(tmp_path, fake_system):
    si = make(tmp_path)
    first = si.describe()['agent_uptime']
    second = si.describe()['agent_uptime']
    assert 0 <= first <= second


# -- static vs. dynamic -----------------------------------------------------

def test_static_values_read_once(tmp_path, fake_system, monkeypatch):
    write(tmp_path, 'etc/machine-id', 'first\n')
    write(tmp_path, 'etc/os-release', 'NAME=First\n')
    write(tmp_path, 'proc/uptime', '10.0 0.0\n')
    si = make(tmp_path)
    monkeypatch.setattr(mtda.support.sysinfo.socket, 'gethostname',
                        lambda: 'other')
    write(tmp_path, 'etc/machine-id', 'second\n')
    write(tmp_path, 'etc/os-release', 'NAME=Second\n')
    write(tmp_path, 'proc/uptime', '20.0 0.0\n')
    info = si.describe()
    assert info['machine_id'] == 'first'
    assert info['os_release'] == {'NAME': 'First'}
    assert info['hostname'] == 'mtda-test'
    assert info['uptime'] == 20.0


def test_describe_returns_copy(tmp_path, fake_system):
    write(tmp_path, 'etc/os-release', 'NAME=First\n')
    si = make(tmp_path)
    si.describe()['os_release']['NAME'] = 'changed'
    assert si.describe()['os_release'] == {'NAME': 'First'}


# -- interfaces -------------------------------------------------------------

INTERFACES = {
    'lo': {
        AF_LINK: [{'addr': '00:00:00:00:00:00'}],
        AF_INET: [{'addr': '127.0.0.1', 'netmask': '255.0.0.0'}],
        AF_INET6: [{'addr': '::1', 'netmask': 'ffff:ffff:ffff:ffff:ffff:'
                                              'ffff:ffff:ffff/128'}],
    },
    'eth0': {
        AF_LINK: [{'addr': 'dc:a6:32:01:02:03'}],
        AF_INET: [{'addr': '192.168.1.10', 'netmask': '255.255.255.0'}],
        AF_INET6: [
            {'addr': '2001:db8::5', 'netmask': 'ffff:ffff:ffff:ffff::/64'},
            {'addr': 'fe80::dea6:32ff:fe01:203%eth0',
             'netmask': 'ffff:ffff:ffff:ffff::/64'},
        ],
    },
    'usb0': {
        AF_LINK: [{'addr': '02:00:00:00:00:01'}],
    },
    'dummy0': {
        AF_LINK: [{'addr': ''}],
    },
    'wlan0': {
        AF_LINK: [{'addr': 'b8:27:eb:00:00:01'}],
        AF_INET6: [{'addr': '2001:db8:1::7%wlan0',
                    'netmask': 'ffff:ffff:ffff:ffff::'}],
    },
    'br0': {
        AF_INET: [{'addr': '10.0.0.1', 'netmask': '255.255.0.0'}],
    },
}


def test_interfaces(tmp_path, fake_system, monkeypatch):
    info = make(tmp_path, INTERFACES, monkeypatch=monkeypatch).describe()
    assert info['interfaces'] == [
        {'name': 'br0', 'mac': None, 'addresses': ['10.0.0.1/16']},
        {'name': 'eth0', 'mac': 'dc:a6:32:01:02:03',
         'addresses': ['192.168.1.10/24', '2001:db8::5/64']},
        {'name': 'usb0', 'mac': '02:00:00:00:00:01', 'addresses': []},
        {'name': 'wlan0', 'mac': 'b8:27:eb:00:00:01',
         'addresses': ['2001:db8:1::7/64']},
    ]


def test_interfaces_failing_one(tmp_path, fake_system, monkeypatch):
    info = make(tmp_path, INTERFACES, failing=('eth0',),
                monkeypatch=monkeypatch).describe()
    names = [i['name'] for i in info['interfaces']]
    assert names == ['br0', 'usb0', 'wlan0']


def test_interfaces_listing_fails(tmp_path, fake_system, monkeypatch):
    class Broken(FakeNetifaces):
        def interfaces(self):
            raise OSError('no netlink')

    monkeypatch.setattr(mtda.support.sysinfo, 'netifaces', Broken({}))
    assert make(tmp_path).describe()['interfaces'] == []


def test_interfaces_invalid_address(tmp_path, fake_system, monkeypatch):
    interfaces = {
        'eth0': {
            AF_LINK: [{'addr': 'dc:a6:32:01:02:03'}],
            AF_INET: [{'addr': 'not-an-ip', 'netmask': '255.255.255.0'},
                      {'addr': '192.168.1.10'}],
        },
    }
    info = make(tmp_path, interfaces, monkeypatch=monkeypatch).describe()
    assert info['interfaces'] == [
        {'name': 'eth0', 'mac': 'dc:a6:32:01:02:03',
         'addresses': ['192.168.1.10/32']},
    ]


def test_interfaces_read_each_call(tmp_path, fake_system, monkeypatch):
    interfaces = {'usb0': {AF_LINK: [{'addr': '02:00:00:00:00:01'}]}}
    si = make(tmp_path, interfaces, monkeypatch=monkeypatch)
    assert si.describe()['interfaces'][0]['addresses'] == []
    interfaces['usb0'][AF_INET] = [{'addr': '192.168.7.1',
                                    'netmask': '255.255.255.0'}]
    assert si.describe()['interfaces'][0]['addresses'] == ['192.168.7.1/24']


# -- memory -----------------------------------------------------------------

MEMINFO = '''\
MemTotal:        3884096 kB
MemFree:          912312 kB
MemAvailable:    2884096 kB
Buffers:          120000 kB
'''


def test_memory(tmp_path, fake_system):
    write(tmp_path, 'proc/meminfo', MEMINFO)
    assert make(tmp_path).memory() == (1000000 * 1024, 3884096 * 1024)


def test_memory_missing(tmp_path, fake_system):
    assert make(tmp_path).memory() is None


def test_memory_without_available(tmp_path, fake_system):
    write(tmp_path, 'proc/meminfo', 'MemTotal: 3884096 kB\n'
                                    'MemFree: 912312 kB\n')
    assert make(tmp_path).memory() is None


@pytest.mark.parametrize('content', [
    'MemTotal: garbage kB\nMemAvailable: 1 kB\n',
    'MemTotal:\nMemAvailable: 1 kB\n',
    'garbage\n',
])
def test_memory_garbage(tmp_path, fake_system, content):
    write(tmp_path, 'proc/meminfo', content)
    assert make(tmp_path).memory() is None


def test_memory_unreadable(tmp_path, fake_system):
    (tmp_path / 'proc' / 'meminfo').mkdir(parents=True)
    assert make(tmp_path).memory() is None


def test_memory_read_each_call(tmp_path, fake_system):
    write(tmp_path, 'proc/meminfo', MEMINFO)
    si = make(tmp_path)
    assert si.memory() == (1000000 * 1024, 3884096 * 1024)
    write(tmp_path, 'proc/meminfo', 'MemTotal: 2000 kB\n'
                                    'MemAvailable: 500 kB\n')
    assert si.memory() == (1500 * 1024, 2000 * 1024)


def test_memory_not_in_describe(tmp_path, fake_system):
    write(tmp_path, 'proc/meminfo', MEMINFO)
    assert 'memory' not in make(tmp_path).describe()
