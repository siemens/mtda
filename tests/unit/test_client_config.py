# ---------------------------------------------------------------------------
# Unit tests for the client configuration
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import os
import sys

import pytest

from mtda.client import Client

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
HOST = '192.0.2.1'  # TEST-NET-1, never resolved through Zeroconf


@pytest.fixture
def make_client(write_config):
    clients = []

    def _make(host=HOST, content='', **kwargs):
        path = write_config(content, name='client.ini')
        c = Client(host, session='unit', config_files=path, **kwargs)
        clients.append(c)
        return c

    yield _make
    for c in clients:
        c.stop()


def test_explicit_host(make_client):
    c = make_client()
    assert c.remote() == HOST
    assert c.ctrlport() == 5556
    assert c.session() == 'unit'


def test_host_with_port(make_client):
    c = make_client(f'{HOST}:8443')
    assert c.remote() == HOST
    assert c.ctrlport() == 8443


def test_ipv6_literal(make_client):
    c = make_client('[::1]:5557')
    assert c.remote() == '::1'
    assert c.ctrlport() == 5557


def test_mtdas_scheme_enables_tls(make_client, tmp_path):
    ca = tmp_path / 'ca.pem'
    ca.write_bytes(b'')
    c = make_client(f'mtdas://{HOST}:8443',
                    f'[security]\ntls_ca = {ca}\n')
    assert c.remote() == HOST
    assert c.ctrlport() == 8443
    assert c.config.tls_enabled is True


def test_mtda_scheme_is_plain(make_client):
    c = make_client(f'mtda://{HOST}')
    assert c.remote() == HOST
    assert c.ctrlport() == 5556
    assert c.config.tls_enabled is False


def test_invalid_remote_type():
    import mtda.tls
    with pytest.raises(TypeError, match="expected str or None for remote"):
        mtda.tls.parse_remote(True)


def test_host_and_port_from_config(make_client):
    c = make_client(None, '[remote]\nhost = 192.0.2.7\ncontrol = 6000\n')
    assert c.remote() == '192.0.2.7'
    assert c.ctrlport() == 6000


def test_explicit_port_overrides_config(make_client):
    c = make_client(f'{HOST}:7000', '[remote]\ncontrol = 6000\n')
    assert c.ctrlport() == 7000


def test_explicit_host_overrides_config(make_client):
    c = make_client(HOST, '[remote]\nhost = 192.0.2.7\n')
    assert c.remote() == HOST


def test_env_overrides_argument(make_client, monkeypatch):
    monkeypatch.setenv('MTDA_REMOTE', '192.0.2.9:6001')
    c = make_client(HOST)
    assert c.remote() == '192.0.2.9'
    assert c.ctrlport() == 6001


def test_mtda_config_env(monkeypatch, write_config):
    path = write_config('[remote]\nhost = 192.0.2.8\n', name='env.ini')
    monkeypatch.setenv('MTDA_CONFIG', path)
    c = Client(session='unit')
    try:
        assert c.remote() == '192.0.2.8'
    finally:
        c.stop()


def test_client_tls_settings(make_client, tmp_path):
    paths = {}
    for name in ('ca', 'cert', 'key'):
        paths[name] = tmp_path / f'{name}.pem'
        paths[name].write_bytes(b'')
    c = make_client(HOST, '[security]\n'
                          'tls = yes\n'
                          f'tls_ca = {paths["ca"]}\n'
                          f'tls_cert = {paths["cert"]}\n'
                          f'tls_key = {paths["key"]}\n'
                          'tls_server_name = agent.example\n')
    agent = c.config
    assert agent.tls_enabled is True
    assert agent.tls_ca == str(paths['ca'])
    assert agent.tls_cert == str(paths['cert'])
    assert agent.tls_key == str(paths['key'])
    assert agent.tls_server_name == 'agent.example'


def test_agent_exposes_connection_settings(make_client):
    c = make_client()
    agent = c.config
    assert agent.ctrlport == 5556
    assert agent.remote == HOST
    assert agent.blksz > 0
    agent.debug(1, 'ignored')


def test_pastebin_settings(make_client):
    c = make_client(HOST, '[pastebin]\napi-key = secret\n'
                          'endpoint = http://paste.example/api\n')
    assert c.pastebin_api_key() == 'secret'
    assert c.pastebin_endpoint() == 'http://paste.example/api'


def test_pastebin_default_endpoint(make_client):
    c = make_client(HOST, '[pastebin]\napi-key = secret\n')
    assert c.pastebin_endpoint().startswith('http')


@pytest.mark.parametrize('name,code', [
    ('ctrl-a', '\x01'),
    ('ctrl-b', '\x02'),
    ('CTRL-T', '\x14'),
    ('ctrl-z', '\x1a'),
])
def test_prefix_key(make_client, name, code):
    c = make_client(HOST, f'[ui]\nprefix = {name}\n')
    assert c.console_prefix_key() == code


def test_default_prefix_key(make_client):
    assert make_client().console_prefix_key() == '\x01'


@pytest.mark.parametrize('name', ['ctrl-m', 'alt-a', 'a'])
def test_invalid_prefix_key(write_config, name):
    path = write_config(f'[ui]\nprefix = {name}\n')
    with pytest.raises(ValueError):
        Client(HOST, session='unit', config_files=path)


def test_version(make_client):
    from mtda import __version__
    assert make_client().version() == __version__


def test_session_from_env(monkeypatch, write_config):
    monkeypatch.setenv('MTDA_SESSION', 'from-env')
    c = Client(HOST, config_files=write_config(''))
    try:
        assert c.session() == 'from-env'
    finally:
        c.stop()


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """Fake identity of the machine: host name, user and session key."""
    import mtda.client
    monkeypatch.setenv('MTDA_SESSION_KEY', '01234567')
    monkeypatch.setattr(mtda.client.socket, 'gethostname', lambda: 'laptop')
    monkeypatch.delenv('SUDO_USER', raising=False)
    monkeypatch.setenv('USER', 'alice')
    return tmp_path


def test_session_user_host_key(machine):
    session = Client._generate_session()
    assert session == 'alice@laptop#01234567'
    # stable: shells of the user share the session
    assert Client._generate_session() == session


def test_session_identity(machine):
    assert Client.session_owner('alice@laptop#01234567') == 'alice@laptop'
    assert Client.session_owner('explicit') == 'explicit'


def test_session_of_sudo_user(machine, monkeypatch):
    monkeypatch.setenv('USER', 'root')
    monkeypatch.setenv('SUDO_USER', 'alice')
    assert Client._generate_session() == 'alice@laptop#01234567'


def test_session_user_from_getpass(machine, monkeypatch):
    import mtda.client
    monkeypatch.delenv('USER')
    monkeypatch.setattr(mtda.client.getpass, 'getuser', lambda: 'bob')
    assert Client._generate_session() == 'bob@laptop#01234567'


def test_session_is_ascii(machine, monkeypatch):
    import mtda.client
    monkeypatch.setattr(mtda.client.socket, 'gethostname',
                        lambda: 'lap top\u00e9')
    assert Client._generate_session() == 'alice@laptop#01234567'


def test_session_env_wins(machine, monkeypatch):
    monkeypatch.setenv('MTDA_SESSION', 'explicit')
    assert Client._generate_session() == 'explicit'
    monkeypatch.setenv('MTDA_SESSION', 'explicit#secret12')
    assert Client._generate_session() == 'explicit#secret12'


def test_default_session_used_by_client(machine, write_config):
    c = Client(HOST, config_files=write_config(''))
    try:
        assert c.session() == Client._generate_session()
    finally:
        c.stop()


def test_cli_respects_config_remote(monkeypatch, write_config):
    import importlib.util
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader('mtda_cli', os.path.join(ROOT, 'mtda-cli'))
    spec = importlib.util.spec_from_loader('mtda_cli', loader)
    mtda_cli = importlib.util.module_from_spec(spec)
    loader.exec_module(mtda_cli)

    cfg = write_config('[remote]\nhost = 192.0.2.42\n')
    app = mtda_cli.Application()

    # Intercept Client instantiation to inspect the arguments passed by CLI
    created_clients = []
    orig_client = mtda_cli.Client

    def fake_client(remote=None, **kwargs):
        c = orig_client(remote, **kwargs)
        created_clients.append(c)
        return c

    monkeypatch.setattr(mtda_cli, 'Client', fake_client)
    monkeypatch.setattr(sys, 'argv',
                        ['mtda-cli', '-c', cfg, 'target', 'on'])

    # Exit before RPC call
    monkeypatch.setattr(app, 'target_cmd', lambda args: 0)

    try:
        with pytest.raises(SystemExit) as exc:
            app.main()
        assert exc.value.code == 0
        assert app.remote == '192.0.2.42'

        # Explicit -r on CLI overrides config file
        app_explicit = mtda_cli.Application()
        monkeypatch.setattr(app_explicit, 'target_cmd', lambda args: 0)
        monkeypatch.setattr(sys, 'argv',
                            ['mtda-cli', '-c', cfg, '-r', '192.0.2.99',
                             'target', 'on'])
        with pytest.raises(SystemExit) as exc:
            app_explicit.main()
        assert exc.value.code == 0
        assert app_explicit.remote == '192.0.2.99'
    finally:
        for c in created_clients:
            c.stop()
