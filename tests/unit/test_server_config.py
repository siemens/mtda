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
    assert s._lock_timeout == CONSTS.DEFAULTS.LOCK_TIMEOUT * 60
    assert s._session_timeout == CONSTS.DEFAULTS.SESSION_TIMEOUT * 60
    assert s.machine.power.timeout == CONSTS.DEFAULTS.POWER_TIMEOUT * 60
    assert s._www_port is None
    assert s.power_services == {}
    assert s.machine.consoles == {}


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
    assert s._lock_timeout == 120
    assert s.machine.power.timeout == 180
    assert s._session_timeout == 240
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


def test_no_usb_switch_api(make_server):
    from mtda.client import _GrpcImpl
    from mtda.grpc import mtda_pb2_grpc
    from mtda.grpc.servicer import MtdaServicer
    s = make_server()
    assert [n for n in dir(s) if n.startswith('usb_')] == ['usb_gadget']
    assert [n for n in dir(_GrpcImpl) if n.startswith('usb_')] == []
    assert [n for n in dir(MtdaServicer) if n.startswith('Usb')] == []
    assert [n for n in dir(mtda_pb2_grpc.MtdaServiceServicer)
            if n.startswith('Usb')] == []


@pytest.mark.parametrize('option', ['poll', 'retries', 'foo'])
def test_unknown_machine_option_rejected(make_server, option):
    with pytest.raises(RuntimeError, match=re.escape(
            f"unknown option '{option}' in [machine]")):
        make_server(f'[machine]\n{option} = 5\n')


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


def test_driver_callback_interface(make_server):
    # drivers and device scripts call back into the server through these
    s = make_server()
    for name in ('debug', 'notify', 'notify_write', 'publish', 'env_get',
                 'env_set', 'target_on', 'target_off', 'target_status',
                 'console_send', 'console_clear', 'console_flush',
                 'console_print', 'session_event', 'warn', 'error'):
        assert callable(getattr(s, name)), name
    for name in ('debug_level', 'console_services', 'machine', 'mtda',
                 'version', 'blksz'):
        assert hasattr(s, name), name
    assert s.mtda is s


def test_service_interface(make_server):
    # attributes used by mtda-service and mtda-systemd-helper
    s = make_server()
    for name in ('name', 'ctrlport', 'security_bind',
                 'trust_proxy_identity', 'identity_header', 'server_tls',
                 'server_cert', 'server_key', 'server_client_ca',
                 'server_require_client_cert', '_www_host', '_www_port',
                 '_www_workers', 'subsystems', 'storage', 'video'):
        assert hasattr(s, name), name
    for name in ('start', 'stop'):
        assert callable(getattr(s, name)), name


def test_servicer_methods_exist(make_server):
    """Every agent method/attribute used by MtdaServicer must exist."""
    import mtda.grpc.servicer as servicer
    with open(servicer.__file__) as f:
        source = f.read()
    names = set(re.findall(r'self\._agent\.(\w+)', source))
    assert names, 'no agent calls found in servicer'
    s = make_server()
    missing = sorted(n for n in names if not hasattr(s, n))
    assert missing == []


def test_no_client_side_members(make_server):
    s = make_server()
    for name in ('console_init', 'console_getkey', 'console_prefix_key',
                 'console_remote', 'console_select', 'console_port',
                 'pastebin_api_key', 'systemd_configure', 'is_remote',
                 'is_server', 'tls_ca'):
        assert not hasattr(s, name), name
