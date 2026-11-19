# ---------------------------------------------------------------------------
# Unit tests for the configuration files and the config command
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import importlib.util
import os
import sys
from importlib.machinery import SourceFileLoader
from types import SimpleNamespace

import pytest

from mtda.client import Client, _GrpcImpl
from mtda.config import SOURCE, load_config_files
from mtda.grpc import mtda_pb2

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


def test_explicit_files(write_config, tmp_path):
    first = write_config('[main]\ndebug = 1\nname = a\n', 'first.ini')
    second = write_config('[main]\ndebug = 2\n', 'second.ini')
    missing = str(tmp_path / 'missing.ini')
    loaded = load_config_files([first, missing, second])
    assert loaded.source == SOURCE.EXPLICIT
    assert loaded.files == [first, missing, second]
    assert loaded.read == [first, second]
    # later files take precedence
    assert loaded.parser.get('main', 'debug') == '2'
    assert loaded.dump() == '[main]\ndebug = 2\nname = a\n\n'
    assert loaded.describe() == {
        'source': SOURCE.EXPLICIT,
        'files': [(first, True), (missing, False), (second, True)],
        'content': loaded.dump()}


def test_single_file(write_config):
    path = write_config('[main]\n')
    loaded = load_config_files(path)
    assert loaded.files == [path]
    assert loaded.read == [path]


def test_environment(write_config, monkeypatch):
    path = write_config('[ui]\nprefix = ctrl-b\n')
    monkeypatch.setenv('MTDA_CONFIG', path)
    loaded = load_config_files(None, ['ignored.ini'])
    assert loaded.source == SOURCE.ENVIRONMENT
    assert loaded.files == [path]
    # explicit files take precedence
    assert load_config_files('other.ini').source == SOURCE.EXPLICIT


def test_defaults(write_config):
    path = write_config('[main]\n', 'mtda.ini')
    loaded = load_config_files(None, ['mtda.ini', '/nonexistent/config'])
    assert loaded.source == SOURCE.DEFAULTS
    assert loaded.read == ['mtda.ini']
    assert os.path.exists(path)
    assert 'mtda.ini' in load_config_files().files


def test_server_records_files(make_server, tmp_path):
    s = make_server('[main]\nname = unit\n')
    loaded = s.config_get()
    assert loaded.source == SOURCE.EXPLICIT
    assert loaded.read == [str(tmp_path / 'test.ini')]
    assert 'name = unit' in loaded.dump()


def test_client_records_files(write_config):
    path = write_config('[remote]\nhost = 192.0.2.1\n')
    c = Client(session='unit', config_files=path)
    assert c.config.loaded.read == [path]
    assert c.config.loaded.parser.get('remote', 'host') == '192.0.2.1'


class FakeContext:
    def invocation_metadata(self):
        return ()

    def abort(self, code, details):
        raise RuntimeError(details)


def test_servicer(make_server, tmp_path):
    from mtda.grpc.servicer import MtdaServicer
    s = make_server('[main]\nname = unit\n')
    r = MtdaServicer(s).ConfigGet(mtda_pb2.Empty(), FakeContext())
    assert r.loaded is True
    assert r.source == SOURCE.EXPLICIT
    assert [(f.path, f.read) for f in r.files] == \
        [(str(tmp_path / 'test.ini'), True)]
    assert 'name = unit' in r.content
    s.loaded_config = None
    r = MtdaServicer(s).ConfigGet(mtda_pb2.Empty(), FakeContext())
    assert r.loaded is False


def test_client():
    responses = {
        True: mtda_pb2.ConfigResponse(
            loaded=True, source='defaults', content='[main]\n',
            files=[mtda_pb2.ConfigFile(path='/etc/mtda/config', read=True),
                   mtda_pb2.ConfigFile(path='mtda.ini')]),
        False: mtda_pb2.ConfigResponse(loaded=False)}
    loaded = []
    stub = SimpleNamespace(ConfigGet=lambda request, metadata, timeout:
                           responses[loaded[-1]])
    impl = _GrpcImpl(stub, 's', 1)
    loaded.append(True)
    assert impl.config_get() == {
        'source': 'defaults',
        'files': [('/etc/mtda/config', True), ('mtda.ini', False)],
        'content': '[main]\n'}
    loaded.append(False)
    assert impl.config_get() is None


def test_over_grpc(running_server, write_config, tmp_path):
    import concurrent.futures
    import grpc
    from mtda.grpc import mtda_pb2_grpc
    from mtda.grpc.servicer import MtdaServicer
    s = running_server
    grpc_server = grpc.server(concurrent.futures.ThreadPoolExecutor(
        max_workers=2))
    mtda_pb2_grpc.add_MtdaServiceServicer_to_server(MtdaServicer(s),
                                                    grpc_server)
    port = grpc_server.add_insecure_port('127.0.0.1:0')
    grpc_server.start()
    client = Client(f'127.0.0.1:{port}', session='unit',
                    config_files=write_config('', 'client.ini'))
    try:
        config = client.config_get()
        assert config['files'] == [(str(tmp_path / 'test.ini'), True)]
        assert 'name = unit' in config['content']
        console = client.agent_status()[0]
        assert (console['kind'], console['driver']) == ('console', 'fake')
        assert client.target_status() == 'OFF'
    finally:
        client.stop()
        grpc_server.stop(grace=1)


# -- mtda-cli -----------------------------------------------------------------

@pytest.fixture(scope='module')
def mtda_cli():
    loader = SourceFileLoader('mtda_cli', os.path.join(ROOT, 'mtda-cli'))
    spec = importlib.util.spec_from_loader('mtda_cli', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


REMOTE = {'source': 'defaults',
          'files': [('mtda.ini', False), ('/etc/mtda/config', True),
                    ('/etc/mtda/config.d/10-www.conf', True)],
          'content': '[storage]\ndriver = usbf\ndevice = /dev/sda\n\n'}


class FakeClient:
    def __init__(self, config, remote=REMOTE):
        self.config = SimpleNamespace(loaded=config)
        self._remote = remote

    def config_get(self):
        return self._remote

    def remote(self):
        return 'rpi4-1'

    def ctrlport(self):
        return 5556


def args(remote=False, skip_header=False):
    return SimpleNamespace(config_remote=remote, skip_header=skip_header)


@pytest.fixture
def app(mtda_cli, write_config, tmp_path):
    app = mtda_cli.Application()
    path = write_config('[main]\ndebug = 1\n')
    app.agent = FakeClient(load_config_files(
        [path, str(tmp_path / 'missing.ini')]))
    return app


def test_local(app, tmp_path, capsys):
    assert app.config_cmd(args()) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith('# mtda configuration of the client on ')
    assert lines[1] == '# files from command line, later ones take ' \
                       'precedence:'
    assert lines[2] == f"#   read     {tmp_path / 'test.ini'}"
    assert lines[3] == f"#   not read {tmp_path / 'missing.ini'}"
    assert lines[4:] == ['#', '[main]', 'debug = 1']


def test_remote(app, capsys):
    assert app.config_cmd(args(remote=True)) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:5] == [
        '# mtda configuration of the agent rpi4-1:5556',
        '# files from default locations, later ones take precedence:',
        '#   not read mtda.ini',
        '#   read     /etc/mtda/config',
        '#   read     /etc/mtda/config.d/10-www.conf']
    assert lines[5:] == ['#', '[storage]', 'driver = usbf',
                         'device = /dev/sda']


def test_skip_header(app, capsys):
    assert app.config_cmd(args(remote=True, skip_header=True)) == 0
    assert capsys.readouterr().out == \
        '[storage]\ndriver = usbf\ndevice = /dev/sda\n'


def test_nothing_read(app, capsys):
    app.agent = FakeClient(load_config_files('/nonexistent/config'))
    assert app.config_cmd(args()) == 0
    out = capsys.readouterr().out
    assert '# no configuration file could be read' in out
    assert out.endswith('#\n')


def test_remote_not_loaded(app, capsys):
    app.agent = FakeClient(None, remote=None)
    assert app.config_cmd(args(remote=True)) == 1
    assert 'did not load its configuration' in capsys.readouterr().err


@pytest.mark.parametrize('argv,remote,skip', [
    (['config'], False, False),
    (['config', '--local'], False, False),
    (['config', '--remote', '-s'], True, True),
    (['-r', '192.0.2.1', 'config', '--remote', '--skip-header'], True, True),
])
def test_parse(mtda_cli, monkeypatch, argv, remote, skip):
    app = mtda_cli.Application()
    calls = []
    monkeypatch.setattr(app, 'config_cmd', lambda a: calls.append(
        (a.config_remote, a.skip_header)) or 0)
    monkeypatch.setattr(sys, 'argv', ['mtda-cli'] + argv)
    with pytest.raises(SystemExit) as e:
        app.main()
    assert e.value.code == 0
    assert calls == [(remote, skip)]


def test_parse_local_and_remote(mtda_cli, monkeypatch, capsys):
    app = mtda_cli.Application()
    monkeypatch.setattr(sys, 'argv', ['mtda-cli', 'config', '--local',
                                      '--remote'])
    with pytest.raises(SystemExit) as e:
        app.main()
    assert e.value.code == 2
    assert 'not allowed with argument' in capsys.readouterr().err
