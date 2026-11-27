# ---------------------------------------------------------------------------
# System information of the MTDA agent host
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import ipaddress
import os
import re
import socket
import time

import netifaces

# escape sequences in double quoted os-release values (see os-release(5))
_OS_RELEASE_ESCAPE = re.compile(r'\\([\\"$`])')


class SystemInfo:
    """System information of the agent host (hostname, machine-id,
    os-release, kernel, uptimes, network interfaces and memory usage).

    This class is the only place reading these values: users only see the
    dict returned by describe(). Static values (hostname, machine-id,
    os-release, kernel, architecture) are read once at construction, dynamic
    values (uptimes, interfaces) on each call of describe(). The memory
    usage is not part of describe() but read on each call of memory().
    Missing or unreadable data never raises but is reported as None, {} or
    []."""

    OS_RELEASE_KEYS = ('NAME', 'VERSION_ID', 'VERSION_CODENAME',
                       'DEBIAN_VERSION_FULL', 'BUILD_ID', 'VARIANT',
                       'VARIANT_VERSION')

    OS_RELEASE_FILES = ('etc/os-release', 'usr/lib/os-release')

    NULL_MAC = '00:00:00:00:00:00'

    def __init__(self, version, root='/'):
        """version: of mtda; root: directory the system files are read
        from (tests). Reads the static values once."""
        self._root = root
        self._version = version
        self._started = time.monotonic()
        self._hostname = self._read_hostname()
        self._machine_id = self._read_machine_id()
        self._os_release = self._read_os_release()
        uname = os.uname()
        self._kernel = uname.release
        self._arch = uname.machine

    @property
    def hostname(self):
        """Host name of the agent (read once)."""
        return self._hostname

    def describe(self):
        """Dict of the system information: static values read at
        construction, dynamic values read on each call.

        Keys: hostname, machine_id (None if unknown), os_release (dict with
        the keys of OS_RELEASE_KEYS present), kernel, arch, version (of
        mtda), uptime (seconds, None if unknown), agent_uptime (seconds
        since construction) and interfaces (list of dicts with name, mac
        (None if unknown) and addresses, sorted by name, without lo)."""
        return {
            'hostname': self._hostname,
            'machine_id': self._machine_id,
            'os_release': dict(self._os_release),
            'kernel': self._kernel,
            'arch': self._arch,
            'version': self._version,
            'uptime': self._read_uptime(),
            'agent_uptime': max(0.0, time.monotonic() - self._started),
            'interfaces': self._read_interfaces(),
        }

    # -- static values ------------------------------------------------------

    def _path(self, name):
        return os.path.join(self._root, name)

    def _read_hostname(self):
        return socket.gethostname()

    def _read_machine_id(self):
        try:
            with open(self._path('etc/machine-id')) as f:
                value = f.read().strip()
        except OSError:
            return None
        return value or None

    # TODO: use platform.freedesktop_os_release() (Python >= 3.10) once
    # Python 3.8 and 3.9 are no longer supported (see tox.ini envlist)
    def _read_os_release(self):
        for name in self.OS_RELEASE_FILES:
            try:
                with open(self._path(name)) as f:
                    lines = f.readlines()
            except OSError:
                continue
            return self._parse_os_release(lines)
        return {}

    @classmethod
    def _parse_os_release(cls, lines):
        result = {}
        for line in lines:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            key = key.strip()
            if key not in cls.OS_RELEASE_KEYS:
                continue
            result[key] = cls._unquote(value.strip())
        return result

    @staticmethod
    def _unquote(value):
        """Value of an os-release assignment: matching single or double
        quotes are stripped, \\", \\\\, \\$ and \\` are unescaped in double
        quoted values (shlex does not unescape \\$ and \\`). Values with
        unbalanced quotes are kept as is."""
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            quote, value = value[0], value[1:-1]
            if quote == '"':
                value = _OS_RELEASE_ESCAPE.sub(r'\1', value)
        return value

    # -- dynamic values -----------------------------------------------------

    def memory(self):
        """Memory usage of the host as (used, total) in bytes, read from
        /proc/meminfo on each call (used = MemTotal - MemAvailable) or None
        if it cannot be read."""
        values = {}
        try:
            with open(self._path('proc/meminfo')) as f:
                for line in f:
                    key, _, rest = line.partition(':')
                    if key in ('MemTotal', 'MemAvailable'):
                        values[key] = int(rest.split()[0]) * 1024
        except (OSError, ValueError, IndexError, UnicodeDecodeError):
            return None
        try:
            total = values['MemTotal']
            available = values['MemAvailable']
        except KeyError:
            return None
        return (max(0, total - available), total)

    def _read_uptime(self):
        try:
            with open(self._path('proc/uptime')) as f:
                return float(f.read().split()[0])
        except (OSError, ValueError, IndexError):
            return None

    def _read_interfaces(self):
        try:
            names = netifaces.interfaces()
        except Exception:
            return []
        result = []
        for name in sorted(names):
            if name == 'lo':
                continue
            try:
                entry = self._read_interface(name)
            except Exception:
                continue
            if entry['mac'] is None and not entry['addresses']:
                continue
            result.append(entry)
        return result

    def _read_interface(self, name):
        addrs = netifaces.ifaddresses(name)
        mac = None
        for link in addrs.get(netifaces.AF_LINK, []):
            value = link.get('addr')
            if value and value != self.NULL_MAC:
                mac = value
                break
        addresses = []
        for family in (netifaces.AF_INET, netifaces.AF_INET6):
            for entry in addrs.get(family, []):
                address = self._address(entry)
                if address is not None:
                    addresses.append(address)
        return {'name': name, 'mac': mac, 'addresses': addresses}

    @staticmethod
    def _prefix(netmask):
        """Prefix length of a netmask such as '255.255.255.0',
        'ffff:ffff:ffff:ffff::' or 'ffff:ffff:ffff:ffff::/64'."""
        if '/' in netmask:
            return int(netmask.split('/', 1)[1])
        bits = int(ipaddress.ip_address(netmask))
        return bin(bits).count('1')

    def _address(self, entry):
        """Address of a netifaces entry with prefix length or None if it
        is missing, invalid, loopback or IPv6 link-local."""
        addr = entry.get('addr')
        if not addr:
            return None
        addr = addr.split('%', 1)[0]
        try:
            netmask = entry.get('netmask')
            if netmask:
                iface = ipaddress.ip_interface(
                    f'{addr}/{self._prefix(netmask)}')
            else:
                iface = ipaddress.ip_interface(addr)
        except ValueError:
            return None
        if iface.ip.is_loopback:
            return None
        if iface.version == 6 and iface.ip.is_link_local:
            return None
        return str(iface)
