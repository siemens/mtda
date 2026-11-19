# ---------------------------------------------------------------------------
# Central target lock gate and call registry for MTDA gRPC server
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import threading
import grpc
from mtda.access import split_session, check, LockDenied


class CallRegistry:
    """Thread-safe registry of running gRPC calls, keyed by session key."""

    def __init__(self):
        self.lock = threading.RLock()
        self._calls = {}  # call_id -> (key, context)
        self._counter = 0

    def register(self, session, context):
        """Register a running call under its session key."""
        try:
            _, key = split_session(session)
        except ValueError:
            key = session
        with self.lock:
            self._counter += 1
            call_id = self._counter
            self._calls[call_id] = (key, context)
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
        """Cancel all calls whose session key satisfies predicate(key)."""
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
    """Server interceptor enforcing token validation and the target lock gate."""

    def __init__(self, agent, registry=None):
        self.agent = agent
        self.registry = registry or getattr(agent, 'call_registry', None)
        if self.registry is None:
            self.registry = CallRegistry()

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
            try:
                name, token = split_session(raw)
            except ValueError:
                context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                              "missing session token")

            from mtda.grpc.servicer import _trust_proxy_identity, _proxy_identity
            if _trust_proxy_identity:
                proxy_name = _proxy_identity(context) or "anonymous"
                return f"{proxy_name}#{token}"
            return f"{name}#{token}"

        skip_registry = rpc_name in ('TargetLock', 'TargetUnlock')

        def _wrap_unary_unary(behavior):
            def wrapper(request, context):
                session = _resolve_session(context)
                try:
                    check(self.agent.state, session, rpc_name)
                except LockDenied as e:
                    context.abort(grpc.StatusCode.PERMISSION_DENIED,
                                  str(e))
                handle = None if skip_registry else self.registry.register(session, context)
                try:
                    return behavior(request, context)
                finally:
                    if handle is not None:
                        self.registry.unregister(handle)
            return wrapper

        def _wrap_unary_stream(behavior):
            def wrapper(request, context):
                session = _resolve_session(context)
                try:
                    check(self.agent.state, session, rpc_name)
                except LockDenied as e:
                    context.abort(grpc.StatusCode.PERMISSION_DENIED,
                                  str(e))
                handle = None if skip_registry else self.registry.register(session, context)
                try:
                    for item in behavior(request, context):
                        yield item
                finally:
                    if handle is not None:
                        self.registry.unregister(handle)
            return wrapper

        def _wrap_stream_unary(behavior):
            def wrapper(request_iterator, context):
                session = _resolve_session(context)
                try:
                    check(self.agent.state, session, rpc_name)
                except LockDenied as e:
                    context.abort(grpc.StatusCode.PERMISSION_DENIED,
                                  str(e))
                handle = None if skip_registry else self.registry.register(session, context)
                try:
                    return behavior(request_iterator, context)
                finally:
                    if handle is not None:
                        self.registry.unregister(handle)
            return wrapper

        def _wrap_stream_stream(behavior):
            def wrapper(request_iterator, context):
                session = _resolve_session(context)
                try:
                    check(self.agent.state, session, rpc_name)
                except LockDenied as e:
                    context.abort(grpc.StatusCode.PERMISSION_DENIED,
                                  str(e))
                handle = None if skip_registry else self.registry.register(session, context)
                try:
                    for item in behavior(request_iterator, context):
                        yield item
                finally:
                    if handle is not None:
                        self.registry.unregister(handle)
            return wrapper

        if handler.request_streaming:
            if handler.response_streaming:
                return grpc.stream_stream_rpc_method_handler(
                    _wrap_stream_stream(handler.stream_stream),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer,
                )
            else:
                return grpc.stream_unary_rpc_method_handler(
                    _wrap_stream_unary(handler.stream_unary),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer,
                )
        else:
            if handler.response_streaming:
                return grpc.unary_stream_rpc_method_handler(
                    _wrap_unary_stream(handler.unary_stream),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer,
                )
            else:
                return grpc.unary_unary_rpc_method_handler(
                    _wrap_unary_unary(handler.unary_unary),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer,
                )
