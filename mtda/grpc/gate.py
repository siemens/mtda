# ---------------------------------------------------------------------------
# Session authentication, target lock gate and call registry for the MTDA
# gRPC server
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import dataclasses
import re
import threading
import urllib.parse

import grpc

import mtda.constants as CONSTS
from mtda.access import check, LockDenied
from mtda.session_id import Session


# Matches the CN= component of the Subject DN in Traefik's
# passTLSClientCert "info" header, e.g. Subject="CN=my-client,O=Example".
_CN_RE = re.compile(r'CN=([^,;"]+)')


def _proxy_identity(context, header):
    """Extract a verified client identity from the reverse proxy's
    TLS-client-cert header, if present. Returns None if the header is
    missing or does not carry a recognizable Subject CN.

    Traefik's passTLSClientCert middleware percent-encodes this header's
    value (e.g. "CN%3Dchristophe" for "CN=christophe"), so it must be
    URL-decoded before the Subject CN can be matched - otherwise this
    always (silently) fails to find a CN."""
    for key, value in context.invocation_metadata():
        if key == header:
            value = urllib.parse.unquote(value)
            match = _CN_RE.search(value)
            if match:
                return f"cert:{match.group(1)}"
    return None


def derive_session(name, key, secret):
    """Session seen by the agent for a caller named name using key: the
    key is replaced by a hash keyed by the secret of the agent, so the
    session can be published (SESSION events) without revealing the key.
    Callers without a key (or with the default one) are anonymous."""
    return str(Session(name, Session.hash_key(key, secret)))


class _SessionContext:
    """grpc.ServicerContext of a call along with the Session the gate
    resolved for it (mtda_session), read by the servicer."""

    def __init__(self, context, session):
        self._context = context
        self.mtda_session = session

    def __getattr__(self, name):
        return getattr(self._context, name)


class CallRegistry:
    """Thread-safe registry of running gRPC calls, keyed by the key_id of
    their session."""

    def __init__(self):
        self.lock = threading.RLock()
        self._calls = {}  # call_id -> (key_id, context)
        self._counter = 0

    def register(self, session, context):
        """Register a running call under the key_id of its Session."""
        with self.lock:
            self._counter += 1
            call_id = self._counter
            self._calls[call_id] = (session.key_id, context)
            return call_id

    def unregister(self, handle_or_context):
        """Unregister a call by its handle or context."""
        with self.lock:
            if handle_or_context in self._calls:
                self._calls.pop(handle_or_context, None)
            else:
                for cid, (k, ctx) in list(self._calls.items()):
                    if ctx == handle_or_context:
                        self._calls.pop(cid, None)
                        break

    def cancel(self, predicate):
        """Cancel all calls whose key_id satisfies predicate(key_id)."""
        to_cancel = []
        with self.lock:
            for cid, (key, context) in list(self._calls.items()):
                if predicate(key):
                    to_cancel.append(context)
        for context in to_cancel:
            try:
                context.cancel()
            except Exception:
                pass
        return len(to_cancel)


class GateInterceptor(grpc.ServerInterceptor):
    """Server interceptor authenticating the calls and enforcing the target
    lock gate. The session of a call is resolved from its "mtda-session"
    metadata (<name>#<key>) by the SessionManager of the agent, which
    hashes its key (see SessionManager.resolve()): the servicer and the
    agent only see the resolved Session, as the mtda_session attribute of
    the context.

    With the trust_proxy_identity setting of the agent, the name is the
    verified identity of the client certificate forwarded by the reverse
    proxy (identity_header) instead of the one given by the caller: the
    identity shown for lock owners, sessions and events (callers without
    a forwarded identity are named "unverified:<name>"). Ownership of the
    target lock is still decided by the key."""

    def __init__(self, agent, registry=None):
        self.agent = agent
        self.registry = registry or getattr(agent, 'call_registry', None)
        if self.registry is None:
            self.registry = CallRegistry()
        self.trust_proxy_identity = bool(
            getattr(agent, 'trust_proxy_identity', False))
        self.identity_header = (
            getattr(agent, 'identity_header', None)
            or CONSTS.SECURITY.IDENTITY_HEADER).lower()
        self._identity_warned = False

    def _resolve(self, context, raw):
        """Session of a caller sending raw ("<name>#<key>"). With
        trust_proxy_identity, it is named after the verified identity
        forwarded by the reverse proxy. When the proxy did not forward one,
        the name given by the caller is marked as unverified (so that it
        may not pass for a certificate identity such as "cert:alice") and
        a warning is issued once (e.g. for a proxy missing its
        passTLSClientCert middleware or clients reaching the agent
        directly)."""
        sessions = self.agent.sessions
        if not self.trust_proxy_identity:
            return sessions.resolve(raw)
        identity = _proxy_identity(context, self.identity_header)
        session = sessions.resolve(raw, identity)
        if identity is not None:
            return session
        unverified = f"{CONSTS.SECURITY.UNVERIFIED_PREFIX}{session.name}"
        if not self._identity_warned:
            self._identity_warned = True
            warn = getattr(self.agent, 'warn', None)
            if warn is not None:
                warn(f"trust_proxy_identity: no client certificate identity "
                     f"in '{self.identity_header}', naming the caller "
                     f"'{unverified}'")
        return dataclasses.replace(session, name=unverified)

    def intercept_service(self, continuation, handler_call_details):
        method = handler_call_details.method
        if not method.startswith('/mtda.MtdaService/'):
            return continuation(handler_call_details)

        rpc_name = method.split('/')[-1]
        handler = continuation(handler_call_details)
        if handler is None:
            return None

        def _resolve_session(context):
            raw = None
            for key, value in context.invocation_metadata():
                if key == 'mtda-session':
                    raw = value
                    break
            if raw is None:
                context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                              "missing session token")
            if self.agent.sessions is None:
                context.abort(grpc.StatusCode.UNAVAILABLE,
                              "agent not started")
            return self._resolve(context, raw)

        skip_registry = rpc_name in ('TargetLock', 'TargetUnlock',
                                     'TargetOwner')

        def _enter(context):
            """Resolve the session of the call, apply the lock gate and
            register the call: (context for the servicer, registry handle)."""
            session = _resolve_session(context)
            try:
                check(self.agent.state, str(session), rpc_name)
            except LockDenied as e:
                context.abort(grpc.StatusCode.PERMISSION_DENIED, str(e))
            context = _SessionContext(context, session)
            handle = None
            if not skip_registry:
                handle = self.registry.register(session, context)
            return context, handle

        def _leave(handle):
            if handle is not None:
                self.registry.unregister(handle)

        def _wrap_unary(behavior):
            def wrapper(request, context):
                context, handle = _enter(context)
                try:
                    return behavior(request, context)
                finally:
                    _leave(handle)
            return wrapper

        def _wrap_stream(behavior):
            def wrapper(request, context):
                context, handle = _enter(context)
                try:
                    yield from behavior(request, context)
                finally:
                    _leave(handle)
            return wrapper

        if handler.request_streaming:
            if handler.response_streaming:
                return grpc.stream_stream_rpc_method_handler(
                    _wrap_stream(handler.stream_stream),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer,
                )
            else:
                return grpc.stream_unary_rpc_method_handler(
                    _wrap_unary(handler.stream_unary),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer,
                )
        else:
            if handler.response_streaming:
                return grpc.unary_stream_rpc_method_handler(
                    _wrap_stream(handler.unary_stream),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer,
                )
            else:
                return grpc.unary_unary_rpc_method_handler(
                    _wrap_unary(handler.unary_unary),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer,
                )
