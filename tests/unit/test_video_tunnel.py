# ---------------------------------------------------------------------------
# Unit tests for the video tunnels
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import concurrent.futures
import http.server
import io
import os
import queue
import socket
import struct
import subprocess
import sys
import threading
import time

import grpc
import pytest
from PIL import Image

from mtda.grpc import mtda_pb2
from mtda.session_id import Session
from mtda.video import vnc

from conftest import (FakeKeyboard, RelayContext, Requests, attach_input,
                      attach_video, lock_target)

OWNER = 'owner'
OTHER = 'other'
# session of OWNER as resolved by the gate (no key: anonymous)
GATE_OWNER = Session(OWNER)


def jpeg(size=(64, 48), color=(255, 0, 0)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='JPEG', quality=95)
    return buf.getvalue()


def wait_for(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


class RfbClient:
    """Minimal RFB 3.8 client."""

    def __init__(self, sock):
        self.sock = sock
        sock.settimeout(10)

    def recv(self, size):
        data = b''
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            if not chunk:
                raise EOFError()
            data += chunk
        return data

    def handshake(self, version=b'RFB 003.008\n'):
        assert self.recv(12) == b'RFB 003.008\n'
        self.sock.sendall(version)
        if version == b'RFB 003.003\n':
            assert self.recv(4) == struct.pack('!I', 1)
        else:
            count = self.recv(1)[0]
            assert 1 in self.recv(count)
            self.sock.sendall(b'\x01')
            if version == b'RFB 003.008\n':
                assert self.recv(4) == b'\0\0\0\0'
        self.sock.sendall(b'\x01')
        width, height = struct.unpack('!HH', self.recv(4))
        self.pixel_format = self.recv(16)
        (length,) = struct.unpack('!I', self.recv(4))
        return width, height, self.recv(length)

    def set_encodings(self, *encodings):
        self.sock.sendall(struct.pack('!BxH', 2, len(encodings)) +
                          struct.pack(f'!{len(encodings)}i', *encodings))

    def set_pixel_format(self, pf):
        self.sock.sendall(b'\0\0\0\0' + pf.pack())

    def request(self, incremental=False, width=64, height=48):
        self.sock.sendall(struct.pack('!BBHHHH', 3, incremental, 0, 0,
                                      width, height))

    def key(self, keysym, down=True):
        self.sock.sendall(struct.pack('!BBxxI', 4, down, keysym))

    def type(self, keysym):
        self.key(keysym, True)
        self.key(keysym, False)

    def pointer(self, mask, x, y):
        self.sock.sendall(struct.pack('!BBHH', 5, mask, x, y))

    def cut_text(self, text):
        self.sock.sendall(struct.pack('!B3xI', 6, len(text)) + text)

    def compact_length(self):
        length = 0
        for shift in (0, 7, 14):
            byte = self.recv(1)[0]
            length |= (byte & (0x7f if shift < 14 else 0xff)) << shift
            if shift == 14 or not byte & 0x80:
                break
        return length

    def update(self, bytes_per_pixel=4):
        assert self.recv(1) == b'\0'
        _, count = struct.unpack('!BH', self.recv(3))
        rects = []
        for _ in range(count):
            x, y, w, h, encoding = struct.unpack('!HHHHi', self.recv(12))
            if encoding == vnc.ENCODING_TIGHT:
                assert self.recv(1)[0] == vnc.TIGHT_JPEG
                data = self.recv(self.compact_length())
            elif encoding == vnc.ENCODING_RAW:
                data = self.recv(w * h * bytes_per_pixel)
            else:
                data = None
            rects.append((x, y, w, h, encoding, data))
        return rects


class FakeInput:
    """Input sink recording the input sent by RFB bridges."""

    def __init__(self):
        self.input = queue.Queue()

    def press(self, key, ctrl=False, shift=False, alt=False, meta=False,
              session=None):
        self.input.put(('key', key, ctrl, shift, alt, meta, session))

    def move(self, x, y, buttons, session=None):
        self.input.put(('move', x, y, buttons, session))


class Frames:
    """Frame source of a video showing frame."""

    def __init__(self, frame):
        self.frame = frame

    def get(self, previous=None, timeout=1.0):
        if self.frame is not None and self.frame != previous:
            return self.frame
        return None

    def close(self):
        pass


@pytest.fixture
def rfb():
    """A RfbBridgeSession serving the frames (a red 64x48 JPEG image) to
    a RfbClient: returns the client, the frames and the input sink."""
    agent = FakeInput()
    frames = Frames(jpeg())
    sock = vnc.open_rfb_socket(agent, OWNER, frames, (320, 240))
    client = RfbClient(sock)
    yield client, frames, agent
    sock.close()


# -- RFB bridge -----------------------------------------------------------------

def test_jpeg_size():
    assert vnc.jpeg_size(jpeg((17, 9))) == (17, 9)
    assert vnc.jpeg_size(b'not a jpeg') is None
    assert vnc.jpeg_size(None) is None


@pytest.mark.parametrize('length,encoded', [
    (5, b'\x05'), (0x7f, b'\x7f'), (0x80, b'\x80\x01'),
    (0x3fff, b'\xff\x7f'), (0x4000, b'\x80\x80\x01'),
])
def test_compact_length(length, encoded):
    assert vnc._compact_length(length) == encoded


def test_parse_resolution():
    assert vnc.parse_resolution('1920x1080') == (1920, 1080)
    assert vnc.parse_resolution('bogus') == vnc.DEFAULT_RESOLUTION


def test_handshake(rfb):
    client, frames, agent = rfb
    # the framebuffer has the size of the frames
    assert client.handshake() == (64, 48, b'MTDA')
    assert vnc.PixelFormat.unpack(client.pixel_format).bpp == 32


@pytest.mark.parametrize('version', [b'RFB 003.003\n', b'RFB 003.007\n'])
def test_handshake_older_versions(rfb, version):
    client, frames, agent = rfb
    assert client.handshake(version)[:2] == (64, 48)


def test_handshake_without_video(monkeypatch):
    """No frame (e.g. no signal): the framebuffer has the configured size
    and is black."""
    monkeypatch.setattr(vnc, 'FIRST_FRAME_TIMEOUT', 0.1)
    sock = vnc.open_rfb_socket(FakeInput(), OWNER, Frames(None), (32, 16))
    client = RfbClient(sock)
    try:
        assert client.handshake()[:2] == (32, 16)
        client.set_encodings(vnc.ENCODING_TIGHT, -26)
        client.request()
        [(_, _, w, h, encoding, data)] = client.update()
        assert (w, h, encoding) == (32, 16, vnc.ENCODING_TIGHT)
        image = Image.open(io.BytesIO(data)).convert('RGB')
        assert image.size == (32, 16)
        assert max(image.getpixel((5, 5))) < 16
    finally:
        sock.close()


def test_tight_jpeg(rfb):
    """The JPEG frames are passed through to clients supporting Tight
    JPEG."""
    client, frames, agent = rfb
    client.handshake()
    client.set_encodings(vnc.ENCODING_TIGHT, -26, vnc.ENCODING_RAW)
    client.request()
    assert client.update() == [(0, 0, 64, 48, vnc.ENCODING_TIGHT,
                                frames.frame)]
    # incremental requests are answered with the next frame
    frames.frame = jpeg(color=(0, 255, 0))
    client.request(incremental=True)
    assert client.update()[0][5] == frames.frame


def test_tight_without_jpeg_quality(rfb):
    """JPEG is only used when the client asked for a JPEG quality."""
    client, frames, agent = rfb
    client.handshake()
    client.set_encodings(vnc.ENCODING_TIGHT, vnc.ENCODING_RAW)
    client.request()
    assert client.update()[0][4] == vnc.ENCODING_RAW


def test_raw(rfb):
    client, frames, agent = rfb
    client.handshake()
    client.set_encodings(vnc.ENCODING_RAW)
    client.request()
    [(x, y, w, h, encoding, data)] = client.update()
    assert (x, y, w, h, encoding) == (0, 0, 64, 48, vnc.ENCODING_RAW)
    # default pixel format: 32 bpp, little endian, red at bit 16 (BGRX)
    b, g, r, _ = data[:4]
    assert r > 200 and g < 50 and b < 50


def test_raw_pixel_format(rfb):
    client, frames, agent = rfb
    client.handshake()
    client.set_pixel_format(vnc.PixelFormat(16, 16, 1, 1, 31, 63, 31, 11,
                                            5, 0))
    client.set_encodings(vnc.ENCODING_RAW)
    client.request()
    [(_, _, w, h, encoding, data)] = client.update(bytes_per_pixel=2)
    assert len(data) == 64 * 48 * 2
    (pixel,) = struct.unpack('!H', data[:2])
    assert pixel >> 11 > 28
    assert (pixel >> 5) & 63 < 8
    assert pixel & 31 < 4


def test_desktop_size(rfb):
    client, frames, agent = rfb
    client.handshake()
    client.set_encodings(vnc.ENCODING_TIGHT, -26, vnc.ENCODING_DESKTOP_SIZE)
    client.request()
    client.update()
    frames.frame = jpeg((32, 24))
    client.request(incremental=True)
    assert client.update() == [(0, 0, 32, 24, vnc.ENCODING_DESKTOP_SIZE,
                                None)]
    assert client.update() == [(0, 0, 32, 24, vnc.ENCODING_TIGHT,
                                frames.frame)]


def test_frames_scaled(rfb):
    """Frames changing size are scaled for clients that may not resize
    their framebuffer."""
    client, frames, agent = rfb
    client.handshake()
    client.set_encodings(vnc.ENCODING_TIGHT, -26)
    frames.frame = jpeg((32, 24))
    client.request()
    [(_, _, w, h, _, data)] = client.update()
    assert (w, h) == (64, 48)
    assert vnc.jpeg_size(data) == (64, 48)


def next_input(agent):
    return agent.input.get(timeout=5)


def test_key_events(rfb):
    client, frames, agent = rfb
    client.handshake()
    client.type(ord('a'))
    assert next_input(agent) == ('key', 'a', False, False, False, False,
                                 OWNER)
    # the case of characters already reflects shift
    client.key(0xffe1)
    client.type(ord('A'))
    assert next_input(agent) == ('key', 'A', False, False, False, False,
                                 OWNER)
    # shift is sent with special keys
    client.type(0xff09)
    assert next_input(agent) == ('key', '<tab>', False, True, False, False,
                                 OWNER)
    client.key(0xffe1, down=False)
    client.key(0xffe3)
    client.key(0xffe9)
    client.type(ord('c'))
    assert next_input(agent) == ('key', 'c', True, False, True, False,
                                 OWNER)
    client.key(0xffe3, down=False)
    client.key(0xffe9, down=False)
    # unmapped keys (print) and caps lock are ignored
    client.type(0xff61)
    client.type(0xffe5)
    client.type(0xff0d)
    assert next_input(agent) == ('key', '<enter>', False, False, False,
                                 False, OWNER)
    client.type(0xffbe + 11)
    assert next_input(agent)[1] == '<f12>'
    client.type(0xffb7)
    assert next_input(agent)[1] == '7'
    # navigation keys
    for keysym, key in ((0xff55, '<pgup>'), (0xff56, '<pgdn>'),
                        (0xff50, '<home>'), (0xff57, '<end>'),
                        (0xffff, '<delete>')):
        client.type(keysym)
        assert next_input(agent)[1] == key


def test_pointer_events(rfb):
    client, frames, agent = rfb
    client.handshake()
    client.pointer(1, 63, 47)
    assert next_input(agent) == ('move', 1.0, 1.0, 1, OWNER)
    # RFB middle and right buttons
    client.pointer(2, 0, 0)
    assert next_input(agent) == ('move', 0.0, 0.0, 4, OWNER)
    client.pointer(4, 0, 0)
    assert next_input(agent)[3] == 2
    # the clipboard of the client is ignored
    client.cut_text(b'some text')
    client.pointer(0, 0, 0)
    assert next_input(agent)[3] == 0


def test_input_dropped_without_sink():
    """Without input sink the input of the client is dropped."""
    sock = vnc.open_rfb_socket(None, OWNER, Frames(jpeg()))
    client = RfbClient(sock)
    try:
        client.handshake()
        client.type(ord('a'))
        client.pointer(1, 0, 0)
        # the bridge still serves the client
        client.set_encodings(vnc.ENCODING_TIGHT, -26)
        client.request()
        assert client.update()[0][4] == vnc.ENCODING_TIGHT
    finally:
        sock.close()


class FakeMouse:
    def __init__(self):
        self.moves = []

    def move(self, x, y, buttons):
        self.moves.append((x, y, buttons))


def test_service_tunnel_input_policy(make_server):
    """The input of the video tunnels goes through the target lock: the
    input of a session locked out of the target is dropped, the one of
    the owner reaches the keyboard and mouse."""
    from mtda.services.input import InputSink
    from mtda.services.video import VideoService
    s = make_server()
    attach_input(s, keyboard=FakeKeyboard(s.driver_ctx), mouse=FakeMouse())
    dropped = []
    s.video_service = VideoService(s, FakeVideo(s), InputSink(
        s.state, s.input_service,
        lambda level, msg: dropped.append(msg) if 'dropped' in msg else None))
    owner = Session('alice', 'key-alice')
    other = Session('bob', 'key-bob')
    assert lock_target(s, owner) is True
    tunnels = []
    try:
        tunnel = s.video_tunnel(session=other)
        tunnels.append(tunnel)
        client = RfbClient(tunnel.socket)
        client.handshake()
        client.type(ord('x'))
        client.pointer(1, 0, 0)
        assert wait_for(lambda: len(dropped) == 2)
        assert 'KeyboardPress' in dropped[0] and 'MouseMove' in dropped[1]

        tunnel = s.video_tunnel(session=owner)
        tunnels.append(tunnel)
        client = RfbClient(tunnel.socket)
        client.handshake()
        client.type(ord('a'))
        client.pointer(1, 63, 47)
        assert wait_for(lambda: s.input_service.mouse.moves == [(1.0, 1.0, 1)])
        assert s.input_service.keyboard.written == ['a']
        assert len(dropped) == 2
    finally:
        for tunnel in tunnels:
            tunnel.close()


def test_video_tunnel_locked_out_session(running_server):
    """VideoTunnel of sessions locked out of the target is denied at the gate."""
    from mtda.grpc import mtda_pb2_grpc
    from mtda.grpc.gate import GateInterceptor
    from mtda.grpc.servicer import MtdaServicer
    s = running_server
    attach_video(s, FakeVideo(s))
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    server = grpc.server(executor, interceptors=[GateInterceptor(s)])
    mtda_pb2_grpc.add_MtdaServiceServicer_to_server(MtdaServicer(s), server)
    port = server.add_insecure_port('127.0.0.1:0')
    server.start()
    channel = grpc.insecure_channel(f'127.0.0.1:{port}')
    stub = mtda_pb2_grpc.MtdaServiceStub(channel)
    requests = Requests(open_msg())
    responses = None
    try:
        assert stub.TargetLock(
            mtda_pb2.TargetLockRequest(),
            metadata=[('mtda-session', 'other#key-other')],
            timeout=5).value is True
        with pytest.raises(grpc.RpcError) as exc:
            next(stub.VideoTunnel(
                iter([open_msg()]),
                metadata=[('mtda-session', 'owner#key-owner')],
                timeout=5))
        assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED
        responses = stub.VideoTunnel(
            requests,
            metadata=[('mtda-session', 'other#key-other')],
            timeout=5)
        assert next(responses).control.type == mtda_pb2.VideoControl.READY
    finally:
        requests.end()
        if responses is not None:
            responses.cancel()
        channel.close()
        server.stop(grace=0)
        executor.shutdown(wait=False)
        attach_video(s, None)


def test_bridge_ends_with_client():
    stopped = threading.Event()

    class Source:
        def get(self, previous=None, timeout=1.0):
            return jpeg()

        def close(self):
            stopped.set()

    sock = vnc.open_rfb_socket(FakeInput(), OWNER, Source())
    RfbClient(sock).handshake()
    sock.close()
    assert stopped.wait(5)


class MjpegHandler(http.server.BaseHTTPRequestHandler):
    frames = []

    def do_GET(self):
        try:
            self._stream()
        except OSError:
            # the client went away
            pass

    def _stream(self):
        self.send_response(200)
        self.send_header('Content-Type',
                         'multipart/x-mixed-replace;boundary=frame')
        self.end_headers()
        for n, frame in enumerate(self.frames):
            self.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\n')
            if n % 2 == 0:
                self.wfile.write(
                    f'Content-Length: {len(frame)}\r\n'.encode())
            self.wfile.write(b'\r\n' + frame + b'\r\n')
            self.wfile.flush()
            time.sleep(0.02)
        self.wfile.write(b'--frame--\r\n')

    def log_message(self, *args):
        pass


def test_mjpeg_parts():
    frames = [jpeg(color=(255, 0, 0)), jpeg(color=(0, 0, 255)),
              jpeg(color=(0, 255, 0))]
    stream = b'preamble\r\n'
    for n, frame in enumerate(frames):
        stream += b'--frame\r\nContent-Type: image/jpeg\r\n'
        if n % 2 == 0:
            stream += f'Content-Length: {len(frame)}\r\n'.encode()
        stream += b'\r\n' + frame + b'\r\n'
    stream += b'--frame--\r\n'
    # with and without a content length
    assert list(vnc.MjpegStreamFrames._frames(io.BytesIO(stream),
                                              b'--frame')) == frames


@pytest.mark.slow
def test_mjpeg_stream():
    frames = [jpeg(color=(255, 0, 0)), jpeg(color=(0, 0, 255)),
              jpeg(color=(0, 255, 0))]
    MjpegHandler.frames = frames
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), MjpegHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    source = vnc.MjpegStreamFrames(
        f'http://127.0.0.1:{httpd.server_address[1]}/stream')
    try:
        received = [source.get(timeout=5)]
        deadline = time.monotonic() + 5
        while (received[-1] is not None and received[-1] != frames[-1] and
               time.monotonic() < deadline):
            received.append(source.get(received[-1], timeout=5))
        assert received[-1] == frames[-1]
        # the latest frame is given, frames may be skipped
        assert all(frame in frames for frame in received)
        assert source.get(frames[-1], timeout=0.1) is None
    finally:
        source.close()
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.slow
def test_mjpeg_stream_timed():
    # the same frame several times (the screen did not change)
    frame = jpeg()
    MjpegHandler.frames = [frame] * 4
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), MjpegHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    source = vnc.MjpegStreamFrames(
        f'http://127.0.0.1:{httpd.server_address[1]}/stream')
    try:
        data, first = source.get_timed(timeout=5)
        assert data == frame
        data, second = source.get_timed(first, timeout=5)
        assert data == frame and second > first
        # none after the end of the stream
        deadline = time.monotonic() + 5
        while data is not None and time.monotonic() < deadline:
            data, last = source.get_timed(second, timeout=0.2)
            second = last or second
        assert data is None
        assert source.get_timed(time.monotonic(), timeout=0.3) == \
            (None, None)
    finally:
        source.close()
        httpd.shutdown()
        httpd.server_close()


# -- video service ----------------------------------------------------------------

class FakeVideo:
    """Video driver connected to a RFB bridge showing a red 64x48 frame
    (sessions are recorded)."""

    format = 'MJPG'

    def __init__(self, server):
        self.server = server
        self.sessions = []

    def connect(self, session=None, input=None):
        self.sessions.append(session)
        return vnc.open_rfb_socket(input, session, Frames(jpeg()),
                                   debug=self.server.debug)

    def url(self, host='', opts=None):
        return None


def test_service_tunnel(make_server):
    s = make_server()
    attach_video(s, FakeVideo(s))
    tunnel = s.video_tunnel(session=OWNER)
    try:
        assert s.video_service.driver.sessions == [OWNER]
        released = []
        tunnel.on_release(released.append)
        client = RfbClient(tunnel.socket)
        assert client.handshake()[:2] == (64, 48)
        s.video_service.stop()
        assert released == ['agent stopped']
        with pytest.raises(OSError):
            tunnel.socket.recv(1)
        assert s.video_service._tunnels == set()
    finally:
        tunnel.socket.close()


def test_service_tunnel_without_video(make_server):
    with pytest.raises(RuntimeError, match='no video configured'):
        make_server().video_tunnel(session=OWNER)


# -- VideoTunnel RPC --------------------------------------------------------------

def open_msg():
    return mtda_pb2.VideoTunnelMessage(open=mtda_pb2.VideoOpen())


def test_relay_without_video(make_server):
    from mtda.grpc.servicer import MtdaServicer
    responses = MtdaServicer(make_server()).VideoTunnel(
        Requests(open_msg()), RelayContext())
    msg = next(responses)
    assert msg.control.type == mtda_pb2.VideoControl.ERROR
    assert 'no video configured' in msg.control.message
    assert list(responses) == []


# -- end to end ---------------------------------------------------------------

@pytest.fixture
def agent(running_server):
    """A gRPC server whose video is a FakeVideo."""
    from mtda.grpc import mtda_pb2_grpc
    from mtda.grpc.gate import GateInterceptor
    from mtda.grpc.servicer import MtdaServicer
    s = running_server
    attach_video(s, FakeVideo(s))
    server = grpc.server(concurrent.futures.ThreadPoolExecutor(
        max_workers=8), interceptors=[GateInterceptor(s)])
    mtda_pb2_grpc.add_MtdaServiceServicer_to_server(MtdaServicer(s), server)
    s.port = server.add_insecure_port('127.0.0.1:0')
    server.start()
    yield s
    server.stop(grace=1)
    attach_video(s, None)


@pytest.fixture
def client(agent, write_config):
    from mtda.client import Client
    client = Client(f'127.0.0.1:{agent.port}', session=OWNER,
                    config_files=write_config(''))
    yield client
    client.stop()


@pytest.mark.slow
def test_local_proxy(agent, client, monkeypatch):
    from mtda.tunnel import LocalVideoProxy
    pressed = queue.Queue()
    # the input goes through the input sink (target lock policy) to the
    # input service
    monkeypatch.setattr(agent.input_service, 'press',
                        lambda key, *args: pressed.put((key, args[-1])))
    proxy = LocalVideoProxy(client, 'agent')
    host, port = proxy.start().split(':')
    assert host == '127.0.0.1'
    viewers = []
    try:
        # each viewer gets a connection of its own
        for _ in range(2):
            viewer = RfbClient(socket.create_connection((host, int(port))))
            viewers.append(viewer)
            assert viewer.handshake() == (64, 48, b'MTDA')
            viewer.set_encodings(vnc.ENCODING_TIGHT, -26)
            viewer.request()
            assert vnc.jpeg_size(viewer.update()[0][5]) == (64, 48)
        assert agent.video_service.driver.sessions == [GATE_OWNER, GATE_OWNER]
        viewers[0].type(ord('x'))
        assert pressed.get(timeout=5) == ('x', GATE_OWNER)
        viewers[0].sock.close()
        assert wait_for(lambda: len(agent.video_service._tunnels) == 1)
        # the tunnels are closed when the agent stops
        agent.video_service.stop()
        assert viewers[1].sock.recv(1) == b''
        assert wait_for(lambda: not proxy._tunnels)
    finally:
        for viewer in viewers:
            viewer.sock.close()
        proxy.close()
    with pytest.raises(OSError):
        socket.create_connection((host, int(port)), timeout=1)


@pytest.mark.slow
def test_video_tunnel_refused(running_server, write_config):
    """The error of the agent is reported."""
    from mtda.client import Client
    from mtda.grpc import mtda_pb2_grpc
    from mtda.grpc.gate import GateInterceptor
    from mtda.grpc.servicer import MtdaServicer
    s = running_server
    server = grpc.server(concurrent.futures.ThreadPoolExecutor(
        max_workers=4), interceptors=[GateInterceptor(s)])
    mtda_pb2_grpc.add_MtdaServiceServicer_to_server(MtdaServicer(s), server)
    port = server.add_insecure_port('127.0.0.1:0')
    server.start()
    client = Client(f'127.0.0.1:{port}', session=OWNER,
                    config_files=write_config(''))
    try:
        with pytest.raises(RuntimeError, match='no video configured'):
            client.video_tunnel()
    finally:
        client.stop()
        server.stop(grace=1)


@pytest.mark.slow
def test_proxy_state(tmp_path, monkeypatch):
    import mtda.tunnel
    from mtda.tunnel import LocalVideoProxy
    monkeypatch.setattr(mtda.tunnel, 'RUN_DIR', str(tmp_path / 'run'))
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path / 'xdg'))
    assert LocalVideoProxy.load('agent') is None
    proxy = LocalVideoProxy(None, 'agent', port=0)
    proxy.start()
    try:
        proxy.save()
        state = LocalVideoProxy.load('agent')
        assert state == {'pid': os.getpid(), 'agent': 'agent',
                         'host': '127.0.0.1', 'port': proxy.port}
        assert os.path.dirname(LocalVideoProxy.state_file('agent')) in (
            str(tmp_path / 'run' / 'agent'),
            str(tmp_path / 'xdg' / 'mtda' / 'agent'))
    finally:
        proxy.close()
    assert LocalVideoProxy.load('agent') is None

    # a background proxy is stopped
    proc = subprocess.Popen([sys.executable, '-c',
                             'import time; time.sleep(30)'])
    threading.Thread(target=proc.wait, daemon=True).start()
    proxy = LocalVideoProxy(None, 'agent', port=1234)
    proxy.save()
    path = LocalVideoProxy.state_file('agent')
    with open(path) as f:
        content = f.read().replace(str(os.getpid()), str(proc.pid))
    with open(path, 'w') as f:
        f.write(content)
    assert LocalVideoProxy.stop_proxy('agent', timeout=5) is True
    assert wait_for(lambda: proc.poll() is not None)
    assert LocalVideoProxy.stop_proxy('agent') is False


# -- mtda-cli video ----------------------------------------------------------------

@pytest.fixture
def cli_client():
    from cli_fakes import FakeClient
    return FakeClient(video_format='MJPG', video_viewer='/usr/bin/vncviewer',
                      session='alice@laptop')


def run(cli_client, *argv):
    from cli_fakes import invoke
    return invoke(['video'] + list(argv), cli_client)


def test_cli_snapshot(cli_client, tmp_path):
    output = tmp_path / 'frame.jpg'
    cli_client.results['video_snapshot'] = (b'jpeg data', 'image/jpeg')
    result = run(cli_client, 'snapshot', '-o', str(output))
    assert result.exit_code == 0
    assert output.read_bytes() == b'jpeg data'
    assert 'frame.jpg: 9 bytes written (image/jpeg)' in result.stderr


def test_cli_snapshot_stdout(cli_client):
    cli_client.results['video_snapshot'] = (b'jpeg data', 'image/jpeg')
    result = run(cli_client, 'snapshot')
    assert result.exit_code == 0
    assert result.stdout_bytes == b'jpeg data'
    cli_client.results['video_snapshot'] = (None, None)
    result = run(cli_client, 'snapshot')
    assert result.exit_code == 1
    assert 'video snapshot not available' in result.stderr


def test_cli_stop(cli_client, monkeypatch):
    from mtda.tunnel import LocalVideoProxy
    stopped = []
    monkeypatch.setattr(LocalVideoProxy, 'stop_proxy',
                        lambda agent: stopped.append(agent) or False)
    result = run(cli_client, 'proxy', '--stop')
    assert result.exit_code == 1
    assert 'no video proxy of agent running' in result.stderr
    monkeypatch.setattr(LocalVideoProxy, 'stop_proxy', lambda agent: True)
    assert run(cli_client, 'proxy', '--stop').exit_code == 0
    assert stopped == ['agent']


def test_cli_proxy_background(cli_client, monkeypatch):
    from mtda.cli import background
    from mtda.tunnel import LocalVideoProxy
    monkeypatch.setattr(LocalVideoProxy, 'load', lambda agent: None)
    started = []
    monkeypatch.setattr(background, 'run_detached',
                        lambda ctx, log, failure, timeout, task,
                        params=None:
                        started.append((log, ctx.client.session(), task,
                                        params)) or
                        {'address': '127.0.0.1:5999'})
    result = run(cli_client, 'proxy', '--start')
    assert result.exit_code == 0
    assert result.stdout == '127.0.0.1:5999\n'
    assert started == [(LocalVideoProxy.log_file('agent'), 'alice@laptop',
                        'video.proxy', {'port': 0})]
    # bare 'video proxy' also starts the proxy
    result = run(cli_client, 'proxy')
    assert result.exit_code == 0
    assert result.stdout == '127.0.0.1:5999\n'
    # a single proxy per agent
    monkeypatch.setattr(LocalVideoProxy, 'load', lambda agent: {
        'host': '127.0.0.1', 'port': 6000})
    result = run(cli_client, 'proxy', '--start')
    assert result.exit_code == 0
    assert result.stdout == '127.0.0.1:6000\n'


def test_cli_no_video(cli_client, monkeypatch):
    from mtda.tunnel import LocalVideoProxy
    monkeypatch.setattr(LocalVideoProxy, 'load', lambda agent: None)
    cli_client.results['video_format'] = None
    result = run(cli_client, 'proxy', '--start')
    assert result.exit_code == 1
    assert 'agent has no video configured' in result.stderr


def test_cli_viewer_not_found(cli_client, monkeypatch):
    import shutil
    monkeypatch.setattr(shutil, 'which', lambda cmd: None)
    result = run(cli_client, 'view')
    assert result.exit_code == 1
    assert "VNC viewer '/usr/bin/vncviewer' not found" in result.stderr


def test_cli_viewer_background(cli_client, monkeypatch):
    """The viewer and its proxy run in the background: the command
    returns once they started."""
    import shutil
    from mtda.cli import background
    from mtda.tunnel import LocalVideoProxy
    monkeypatch.setattr(shutil, 'which', lambda cmd: cmd)
    monkeypatch.setattr(LocalVideoProxy, 'load', lambda agent: None)
    monkeypatch.setattr(background, 'run_detached',
                        lambda ctx, log, failure, timeout, task,
                        params=None:
                        {'address': '127.0.0.1:5999', 'viewer': 42})
    result = run(cli_client, 'view')
    assert result.exit_code == 0
    assert 'shown through 127.0.0.1:5999' in result.stdout
    monkeypatch.setattr(background, 'run_detached',
                        lambda ctx, log, failure, timeout, task,
                        params=None: {'error': 'failed'})
    result = run(cli_client, 'view')
    assert result.exit_code == 1
    assert 'failed' in result.stderr


def test_cli_viewer_of_running_proxy(cli_client, monkeypatch):
    """A proxy already running serves the viewer."""
    import shutil
    from mtda.cli.commands import video
    from mtda.tunnel import LocalVideoProxy
    monkeypatch.setattr(shutil, 'which', lambda cmd: cmd)
    monkeypatch.setattr(LocalVideoProxy, 'load', lambda agent: {
        'host': '127.0.0.1', 'port': 6000})
    started = []
    monkeypatch.setattr(video.subprocess, 'Popen',
                        lambda cmd, **kwargs: started.append(cmd))
    assert run(cli_client, 'view').exit_code == 0
    assert started == [['/usr/bin/vncviewer', '127.0.0.1::6000']]


def test_cli_viewer_foreground(cli_client, monkeypatch, tmp_path):
    """The proxy serves the viewer until it exits."""
    import shutil
    import mtda.tunnel
    from mtda.cli import background
    from mtda.cli.commands import video
    monkeypatch.setattr(shutil, 'which', lambda cmd: cmd)
    proxies = []

    class Proxy(mtda.tunnel.LocalVideoProxy):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            proxies.append(self)

    monkeypatch.setattr(mtda.tunnel, 'LocalVideoProxy', Proxy)
    started = []

    class Viewer:
        pid = 42

        def __init__(self, cmd, **kwargs):
            started.append(cmd)
            self.polls = 0

        def poll(self):
            self.polls += 1
            return 0 if self.polls > 2 else None

    monkeypatch.setattr(video.subprocess, 'Popen', Viewer)
    monkeypatch.setattr(background.signal, 'signal', lambda *args: None)
    result = run(cli_client, 'view', '--foreground')
    assert result.exit_code == 0, result.stderr
    port = proxies[0].port
    assert f'video of agent shown through 127.0.0.1:{port}' in result.stdout
    assert started == [['/usr/bin/vncviewer', f'127.0.0.1::{port}']]
    # the proxy stopped with the viewer
    with pytest.raises(OSError):
        socket.create_connection(('127.0.0.1', port), timeout=1)

    # worker mode reports address and viewer pid on ready_fd
    import json
    from mtda.cli.context import Context
    ctx = Context(remote='agent')
    ctx.client = cli_client
    r, w = os.pipe()
    assert video.run_view(ctx, ready_fd=w) == 0
    with os.fdopen(r) as f:
        info = json.load(f)
    assert info == {'address': f'127.0.0.1:{proxies[1].port}', 'viewer': 42}


@pytest.mark.parametrize('viewer,expected', [
    ('vncviewer', ['vncviewer', 'h::5']),
    ('remmina -c vnc://{host}:{port}', ['remmina', '-c', 'vnc://h:5']),
    ('xtightvncviewer {address} -viewonly',
     ['xtightvncviewer', 'h::5', '-viewonly']),
])
def test_cli_viewer_args(viewer, expected):
    import shlex
    from mtda.cli.commands.video import viewer_args
    assert viewer_args(shlex.split(viewer), 'h', 5) == expected


def test_client_viewer_setting(write_config):
    from mtda.client import ClientConfig
    assert ClientConfig(config_files=write_config('')).viewer == \
        '/usr/bin/vncviewer'
    config = ClientConfig(config_files=write_config(
        '[ui]\nviewer = remmina\n'))
    assert config.viewer == 'remmina'
