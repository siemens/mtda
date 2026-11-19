# ---------------------------------------------------------------------------
# Unit tests for the configuration files and the agent config command
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import os
from types import SimpleNamespace

import pytest

from cli_fakes import FakeClient, invoke
from mtda.client import Client, _GrpcImpl
from mtda.config import SOURCE, load_config_files
from mtda.grpc import mtda_pb2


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


# -- mtda-cli agent config ----------------------------------------------------

REMOTE = {'source': 'defaults',
          'files': [('mtda.ini', False), ('/etc/mtda/config', True),
                    ('/etc/mtda/config.d/10-www.conf', True)],
          'content': '[storage]\ndriver = usbf\ndevice = /dev/sda\n\n'}


@pytest.fixture
def client():
    return FakeClient(config_get=REMOTE, remote='rpi4-1', ctrlport=5556)


def test_agent_config(client):
    result = invoke(['agent', 'config'], client)
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert lines[:5] == [
        '# mtda configuration of the agent rpi4-1:5556',
        '# files from default locations, later ones take precedence:',
        '#   not read mtda.ini',
        '#   read     /etc/mtda/config',
        '#   read     /etc/mtda/config.d/10-www.conf']
    assert lines[5:] == ['#', '[storage]', 'driver = usbf',
                         'device = /dev/sda']


@pytest.mark.parametrize('option', ['-s', '--skip-header'])
def test_agent_config_skip_header(client, option):
    result = invoke(['agent', 'config', option], client)
    assert result.exit_code == 0
    assert result.stdout == '[storage]\ndriver = usbf\ndevice = /dev/sda\n'


def test_agent_config_nothing_read(client):
    client.results['config_get'] = {'source': SOURCE.EXPLICIT,
                                    'files': [('/nonexistent', False)],
                                    'content': ''}
    result = invoke(['agent', 'config'], client)
    assert result.exit_code == 0
    assert '# files from command line' in result.stdout
    assert '# no configuration file could be read' in result.stdout
    assert result.stdout.endswith('#\n')


def test_agent_config_not_loaded(client):
    client.results['config_get'] = None
    result = invoke(['agent', 'config'], client)
    assert result.exit_code == 1
    assert 'did not load its configuration' in result.stderr


@pytest.mark.parametrize('argv', [['config'], ['agent', 'config', '--local'],
                                  ['agent', 'config', '--remote']])
def test_no_local_config(client, argv):
    assert invoke(argv, client).exit_code == 2
    assert client.calls == []
