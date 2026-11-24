# ---------------------------------------------------------------------------
# Unit tests for the server configuration
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import re

import pytest
from conftest import console_drivers

import mtda.constants as CONSTS

FULL_CONFIG = """
[main]
name = unit-agent
debug = 0

[remote]
control = 6000

[security]
bind = 127.0.0.1
trust_proxy_identity = yes
identity_header = X-Client-Cert
server_tls = yes
server_cert = /tmp/cert.pem
server_key = /tmp/key.pem

[timeouts]
lock = 2
power = 3
session = 4

[environment]
foo = bar

[www]
host = 0.0.0.0
port = 8080
workers = 2

[scripts]
power on:
    mtda.env_set('powered', 'yes')
"""


def test_defaults(make_server):
    s = make_server('')
    assert s.ctrlport == 5556
    assert s.security_bind == CONSTS.SECURITY.BIND
    assert s.state.lock_timeout == CONSTS.DEFAULTS.LOCK_TIMEOUT * 60
    assert s.sessions.timeout == CONSTS.DEFAULTS.SESSION_TIMEOUT * 60
    assert s.state.snapshot().idle.timeout == CONSTS.DEFAULTS.POWER_TIMEOUT * 60
    assert s._www_port is None
    assert s.power_services == {}
    assert console_drivers(s) == {}


def test_server_settings(make_server):
    s = make_server(FULL_CONFIG)
    assert s.name == 'unit-agent'
    assert s.ctrlport == 6000
    assert s.security_bind == '127.0.0.1'
    assert s.trust_proxy_identity is True
    assert s.identity_header == 'X-Client-Cert'
    assert s.server_tls is True
    assert s.server_cert == '/tmp/cert.pem'
    assert s.server_key == '/tmp/key.pem'
    assert s.state.lock_timeout == 120
    assert s.state.snapshot().idle.timeout == 180
    assert s.sessions.timeout == 240
    assert s.env_get('foo') == 'bar'
    assert s._www_host == '0.0.0.0'
    assert s._www_port == 8080
    assert s._www_workers == 2
    assert 'powered' in s.machine.power.on_script


def test_remote_host_ignored_by_server(make_server):
    s = make_server('[remote]\nhost = 192.0.2.1\n')
    assert not hasattr(s, 'remote')


def test_mtda_config_env(server_class, write_config, monkeypatch):
    path = write_config('[main]\nname = from-env\n', name='env.ini')
    monkeypatch.setenv('MTDA_CONFIG', path)
    s = server_class()
    s.load_config()
    assert s.name == 'from-env'


def test_unknown_subsystem_driver_is_reported(make_server):
    with pytest.raises(RuntimeError, match=re.escape(
            "[power.psu]: unknown power driver 'does-not-exist'")):
        make_server('[power.psu]\ndriver = does-not-exist\n')


def test_power_section_rejected(make_server):
    with pytest.raises(RuntimeError, match=re.escape(
            'invalid power section [power]: power outlets are configured in '
            '[power.<name>]')):
        make_server('[power]\ndriver = shellcmd\n')


@pytest.mark.parametrize('name', ['usb', 'usb1', 'monitor', 'usbx', 'foo',
                                  'usb.data'])
def test_unknown_sections_rejected(make_server, name):
    with pytest.raises(RuntimeError, match=re.escape(
            f'unknown section [{name}]')):
        make_server(f'[{name}]\n')


def test_all_known_sections_accepted(make_server):
    make_server(
        '[main]\n[environment]\n[remote]\n[security]\n[timeouts]\n'
        '[scripts]\n[www]\n[machine]\n[firmware]\n[efi]\n[legacy]\n'
        '[pastebin]\n[ui]\n[gateway]\n'
    )


def test_power_script_executed(running_server):
    s = running_server
    s.machine.power.on_script = "mtda.env_set('powered', 'yes')"
    assert s.target_on() is True
    assert s.env_get('powered') == 'yes'


def test_device_wait_timeout_default(make_server):
    s = make_server('')
    assert s.device_wait_timeout == CONSTS.DEFAULTS.DEVICE_WAIT_TIMEOUT == 30


def test_device_wait_timeout(make_server):
    s = make_server('[main]\ndevice-wait-timeout = 5\n')
    assert s.device_wait_timeout == 5


def test_device_wait_timeout_disabled(make_server):
    s = make_server('[main]\ndevice-wait-timeout = 0\n')
    assert s.device_wait_timeout == 0


def test_device_wait_timeout_negative(make_server):
    with pytest.raises(ValueError, match='device-wait-timeout'):
        make_server('[main]\ndevice-wait-timeout = -1\n')
