# ---------------------------------------------------------------------------
# Unit tests for the gRPC server and channel settings
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

from types import SimpleNamespace

import pytest

import mtda.constants as CONSTS
import mtda.tls

KEEPALIVE = {
    'grpc.keepalive_time_ms': 30000,
    'grpc.keepalive_timeout_ms': 10000,
    'grpc.keepalive_permit_without_calls': 1,
    'grpc.http2.min_ping_interval_without_data_ms': 20000,
}


def test_channel_keepalive():
    options = dict(mtda.tls.channel_options(None))
    for key, value in KEEPALIVE.items():
        assert options[key] == value
    assert 'grpc.ssl_target_name_override' not in options


def test_server_keepalive():
    options = dict(mtda.tls.server_options())
    for key, value in KEEPALIVE.items():
        assert options[key] == value


def test_peer_pings_accepted():
    # the agent must not reject the pings of the clients
    options = dict(mtda.tls.server_options())
    assert options['grpc.http2.min_ping_interval_without_data_ms'] < \
        dict(mtda.tls.channel_options())['grpc.keepalive_time_ms']


def test_channel_server_name_with_tls():
    agent = SimpleNamespace(tls_enabled=True, tls_server_name='agent.local')
    options = dict(mtda.tls.channel_options(agent))
    assert options['grpc.ssl_target_name_override'] == 'agent.local'
    assert options['grpc.keepalive_time_ms'] == 30000
    # only used to verify the certificate of the server
    agent.tls_enabled = False
    assert 'grpc.ssl_target_name_override' not in \
        dict(mtda.tls.channel_options(agent))


@pytest.mark.parametrize('build', [mtda.tls.build_channel,
                                   mtda.tls.build_aio_channel])
def test_insecure_channel_options(monkeypatch, build):
    calls = []
    module = mtda.tls.grpc.aio if build is mtda.tls.build_aio_channel \
        else mtda.tls.grpc
    monkeypatch.setattr(module, 'insecure_channel',
                        lambda target, options=None:
                        calls.append((target, options)))
    build('host:1', None)
    assert calls == [('host:1', mtda.tls.KEEPALIVE_OPTIONS)]


def test_default_workers(make_server):
    s = make_server('')
    assert s.grpc_workers == CONSTS.DEFAULTS.GRPC_WORKERS == 32


def test_workers_setting(make_server):
    s = make_server('[remote]\nworkers = 64\n')
    assert s.grpc_workers == 64


def test_invalid_workers_setting(make_server):
    with pytest.raises(ValueError, match='workers'):
        make_server('[remote]\nworkers = 0\n')


def test_server_thread_pool(make_server, monkeypatch):
    import mtda.grpc.servicer as servicer
    created = {}

    class FakeServer:
        def add_insecure_port(self, addr):
            created['addr'] = addr

    def server(executor, options=None, **kwargs):
        created['executor'] = executor
        created['options'] = options
        created.update(kwargs)
        return FakeServer()

    monkeypatch.setattr(servicer.grpc, 'server', server)
    monkeypatch.setattr(servicer.mtda_pb2_grpc,
                        'add_MtdaServiceServicer_to_server',
                        lambda servicer, server: None)
    s = make_server('[remote]\nworkers = 7\ncontrol = 6000\n')
    assert isinstance(servicer.create_server(s), FakeServer)
    assert created['executor']._max_workers == 7
    assert created['options'] == mtda.tls.server_options()
    assert created['addr'] == f'{CONSTS.SECURITY.BIND}:6000'
    created['executor'].shutdown()
