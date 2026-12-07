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

import pytest

from mtda.client import Client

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


def test_argument_overrides_env(make_client, monkeypatch):
    monkeypatch.setenv('MTDA_REMOTE', '192.0.2.9:6001')
    c = make_client(HOST)
    assert c.remote() == HOST
    assert c.ctrlport() == 5556


def test_env_without_argument(make_client, monkeypatch):
    monkeypatch.setenv('MTDA_REMOTE', '192.0.2.9:6001')
    c = make_client(None, '[remote]\nhost = 192.0.2.7\n')
    assert c.remote() == '192.0.2.9'
    assert c.ctrlport() == 6001


def test_video_url_host(make_client, monkeypatch):
    monkeypatch.setenv('MTDA_REMOTE', '192.0.2.9')
    c = make_client(HOST)
    calls = []
    monkeypatch.setattr(c._impl, 'video_url',
                        lambda host, opts: calls.append(host))
    c.video_url()
    c.video_url('other')
    assert calls == [HOST, 'other']


def test_video_url_host_tunnelled(make_client, tunnels, monkeypatch):
    c = make_client(None, ssh='lab1')
    calls = []
    monkeypatch.setattr(c._impl, 'video_url',
                        lambda host, opts: calls.append(host))
    c.video_url()
    assert calls == ['']


def test_config_debug_ignored(make_client):
    c = make_client(HOST, '[main]\ndebug = 3\n')
    assert not hasattr(c.config, 'debug_level')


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
        assert c.session_identity() == 'alice@laptop'
    finally:
        c.stop()


def test_client_session_key_precedence(machine, monkeypatch, write_config):
    path = write_config('[main]\nsession-key = fromcfg\n')
    monkeypatch.delenv('MTDA_SESSION_KEY')
    for kwargs, expected in (({}, 'alice@laptop#fromcfg'),
                             ({'session_key': 'arg'}, 'alice@laptop#arg')):
        c = Client(HOST, config_files=path, **kwargs)
        try:
            assert c.session() == expected
        finally:
            c.stop()


def test_client_explicit_session(machine, write_config):
    path = write_config('')
    for kwargs, expected in (
            ({'session': 'ci#secret'}, 'ci#secret'),
            ({'session': 'ci-job-42'}, 'ci-job-42'),
            ({'session': 'ci#old', 'session_key': 'new'}, 'ci#new'),
            ({'session': 'ci-job-42', 'session_key': 'new'},
             'ci-job-42#new')):
        c = Client(HOST, config_files=path, **kwargs)
        try:
            assert c.session() == expected
            assert c.session_identity() == expected.split('#', 1)[0]
        finally:
            c.stop()


def test_cli_respects_config_remote(monkeypatch, write_config):
    from cli_fakes import invoke
    import mtda.client
    from mtda.cli.commands import target

    cfg = write_config('[remote]\nhost = 192.0.2.42\n')
    remotes = []
    created_clients = []

    class FakeClient(Client):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created_clients.append(self)

    def target_on(ctx):
        remotes.append(ctx.agent)
        return 0

    monkeypatch.setattr(mtda.client, 'Client', FakeClient)
    # Exit before RPC call
    monkeypatch.setattr(target.target_on, 'callback',
                        target.pass_context(target_on))
    try:
        result = invoke(['-c', cfg, 'target', 'on'])
        assert result.exit_code == 0, result.output
        assert remotes == ['192.0.2.42']

        # Explicit -r on CLI overrides config file
        result = invoke(['-c', cfg, '-r', '192.0.2.99', 'target', 'on'])
        assert result.exit_code == 0
        assert remotes[-1] == '192.0.2.99'

        # ... and $MTDA_REMOTE, which overrides the config file
        monkeypatch.setenv('MTDA_REMOTE', '192.0.2.77')
        result = invoke(['-c', cfg, 'target', 'on'])
        assert result.exit_code == 0
        assert remotes[-1] == '192.0.2.77'
        result = invoke(['-c', cfg, '-r', '192.0.2.99', 'target', 'on'])
        assert result.exit_code == 0
        assert remotes[-1] == '192.0.2.99'
    finally:
        for c in created_clients:
            c.stop()


class FakeTunnel:
    """SshTunnel recording its arguments, forwarding unix:/tmp/fake.sock."""
    instances = []
    target = 'unix:/tmp/fake.sock'

    def __init__(self, host, dest_host, dest_port, **kwargs):
        self.args = (host, dest_host, dest_port)
        self.kwargs = kwargs
        self.closed = 0
        FakeTunnel.instances.append(self)

    def open(self):
        return FakeTunnel.target

    def close(self):
        self.closed += 1


@pytest.fixture
def tunnels(monkeypatch):
    import mtda.ssh
    FakeTunnel.instances = []
    monkeypatch.setattr(mtda.ssh, 'SshTunnel', FakeTunnel)
    return FakeTunnel.instances


def test_ssh_tunnel(make_client, tunnels):
    c = make_client(None, ssh='lab1')
    assert c.config.target == 'unix:/tmp/fake.sock'
    assert c.remote() == 'localhost'
    assert c.ctrlport() == 5556
    assert c.ssh_host() == 'lab1'
    assert tunnels[-1].args == ('lab1', 'localhost', 5556)
    # an agent without TLS is probed
    assert tunnels[-1].kwargs['probe'] is True


def test_no_ssh_tunnel(make_client, tunnels):
    c = make_client()
    assert c.ssh_host() is None
    assert c.config.target == f'{HOST}:5556'
    assert c.agent_name() == HOST
    assert tunnels == []


def test_no_ssh_tunnel_ipv6(make_client, tunnels):
    c = make_client('[fd00::5]:7000')
    assert c.config.target == '[fd00::5]:7000'


def test_ssh_host_from_config(make_client, tunnels):
    c = make_client(None, '[remote]\nssh-host = lab2\n', ssh=True)
    assert c.ssh_host() == 'lab2'
    assert tunnels[-1].args == ('lab2', 'localhost', 5556)


def test_ssh_host_from_config_empty_value(make_client, tunnels):
    c = make_client(None, '[remote]\nssh-host = lab2\n', ssh='')
    assert c.ssh_host() == 'lab2'


def test_ssh_without_host(make_client, tunnels):
    with pytest.raises(ValueError, match='no ssh host given'):
        make_client(None, ssh=True)
    assert tunnels == []


def test_ssh_config_alone_does_not_tunnel(make_client, tunnels):
    c = make_client(None, '[remote]\nssh-host = lab2\n')
    assert c.ssh_host() is None
    assert tunnels == []


def test_ssh_host_from_env(make_client, tunnels, monkeypatch):
    monkeypatch.setenv('MTDA_SSH', 'lab3')
    c = make_client(None)
    assert c.ssh_host() == 'lab3'
    assert tunnels[-1].args == ('lab3', 'localhost', 5556)


def test_ssh_argument_overrides_env(make_client, tunnels, monkeypatch):
    monkeypatch.setenv('MTDA_SSH', 'lab3')
    c = make_client(None, ssh='lab1')
    assert c.ssh_host() == 'lab1'


def test_ssh_does_not_resolve_locally(make_client, tunnels, monkeypatch):
    from mtda.client import ClientConfig

    def fail(self, host):
        raise AssertionError(f'{host} resolved locally')

    monkeypatch.setattr(ClientConfig, '_resolve', fail)
    c = make_client('agent.lab.invalid', ssh='lab1')
    # the agent as seen from the SSH host
    assert c.remote() == 'agent.lab.invalid'
    assert tunnels[-1].args == ('lab1', 'agent.lab.invalid', 5556)


def test_ssh_remote_from_config(make_client, tunnels):
    make_client(None, '[remote]\nhost = board1.lab\ncontrol = 7000\n',
                ssh='lab1')
    assert tunnels[-1].args == ('lab1', 'board1.lab', 7000)


def test_ssh_remote_with_port(make_client, tunnels):
    c = make_client('10.0.0.5:7000', ssh='lab1')
    assert tunnels[-1].args == ('lab1', '10.0.0.5', 7000)
    assert c.config.target == 'unix:/tmp/fake.sock'


@pytest.mark.parametrize('remote,name', [
    ('localhost', 'lab1'),
    ('127.0.0.1', 'lab1'),
    ('::1', 'lab1'),
    ('10.0.0.5', 'lab1:10.0.0.5'),
])
def test_agent_name_with_ssh(make_client, tunnels, remote, name):
    assert make_client(remote, ssh='lab1').agent_name() == name


def test_ssh_tls_target_name(make_client, tunnels, tmp_path):
    """The certificate is checked against the agent host, not the local
    end of the tunnel."""
    import mtda.tls
    ca = tmp_path / 'ca.pem'
    ca.write_bytes(b'')
    c = make_client('mtdas://agent.example:8443',
                    f'[security]\ntls_ca = {ca}\n', ssh='lab1')
    assert c.config.tls_target_name == 'agent.example'
    assert tunnels[-1].kwargs['probe'] is False
    options = dict(mtda.tls.channel_options(c.config))
    assert options['grpc.ssl_target_name_override'] == 'agent.example'


def test_ssh_tls_server_name_wins(make_client, tunnels, tmp_path):
    import mtda.tls
    ca = tmp_path / 'ca.pem'
    ca.write_bytes(b'')
    c = make_client('mtdas://agent.example',
                    f'[security]\ntls_ca = {ca}\n'
                    'tls_server_name = proxy.example\n', ssh='lab1')
    options = dict(mtda.tls.channel_options(c.config))
    assert options['grpc.ssl_target_name_override'] == 'proxy.example'


def test_ssh_without_tls_has_no_target_name(make_client, tunnels):
    import mtda.tls
    c = make_client(None, ssh='lab1')
    assert c.config.tls_target_name is None
    assert 'grpc.ssl_target_name_override' not in \
        dict(mtda.tls.channel_options(c.config))


def test_ssh_console_remote_uses_tunnel(make_client, tunnels, monkeypatch):
    import mtda.console.remote as remote
    consoles = []

    class FakeOutput:
        def __init__(self, host, port, screen, target=None, **kwargs):
            consoles.append((host, port, target))

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(remote, 'RemoteConsole', FakeOutput)
    c = make_client(None, ssh='lab1')
    c.console_remote(c.remote(), 'screen')
    c.console_remote('192.0.2.3', 'screen')
    assert consoles == [('localhost', 5556, 'unix:/tmp/fake.sock'),
                        ('192.0.2.3', 5556, None)]


def test_ssh_console_remote_other_agent_tls_name(make_client, tunnels,
                                                 monkeypatch, tmp_path):
    """The console of another agent than the tunnelled one is not checked
    against the name of the tunnelled agent."""
    import mtda.console.remote as remote
    agents = []

    class FakeOutput:
        def __init__(self, host, port, screen, agent=None, **kwargs):
            agents.append(agent)

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(remote, 'RemoteConsole', FakeOutput)
    ca = tmp_path / 'ca.pem'
    ca.write_bytes(b'')
    c = make_client('mtdas://agent.example', f'[security]\ntls_ca = {ca}\n',
                    ssh='lab1')
    c.console_remote(c.remote(), 'screen')
    c.console_remote('192.0.2.3', 'screen')
    assert agents[0] is c.config
    assert agents[1].tls_target_name is None
    assert agents[1].tls_enabled is True
    assert c.config.tls_target_name == 'agent.example'


def test_stop_closes_tunnel(write_config, tunnels):
    c = Client(None, session='unit', config_files=write_config(''),
               ssh='lab1')
    c.stop()
    assert tunnels[-1].closed == 1
    c.stop()
    assert tunnels[-1].closed == 1
