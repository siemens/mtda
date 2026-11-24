# ---------------------------------------------------------------------------
# RFB (VNC) server of the MJPEG video drivers
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------
#
# The video of the MJPEG drivers (ustreamer) is served to
# VNC clients through the video tunnel of the agent (see
# VideoService.tunnel()): a RfbBridgeSession speaks RFB on one end of a
# socket pair, the other end is relayed to the client. The frames of the
# MJPEG stream are sent as Tight JPEG rectangles when the client supports
# them (the JPEG data is passed through), as Raw rectangles otherwise. The
# key and pointer events of the client are sent to the keyboard and mouse
# of the target through an input sink (see mtda.services.input.InputSink:
# the input of sessions locked out of the target is dropped there).

# System imports
import array
import http.client
import io
import queue
import re
import socket
import struct
import sys
import threading
import time
import urllib.parse

RFB_VERSION = b'RFB 003.008\n'
SECURITY_NONE = 1
DEFAULT_RESOLUTION = (1280, 780)
DESKTOP_NAME = 'MTDA'

# messages of the client
SET_PIXEL_FORMAT = 0
SET_ENCODINGS = 2
FRAMEBUFFER_UPDATE_REQUEST = 3
KEY_EVENT = 4
POINTER_EVENT = 5
CLIENT_CUT_TEXT = 6

# messages of the server
FRAMEBUFFER_UPDATE = 0

# encodings
ENCODING_RAW = 0
ENCODING_TIGHT = 7
ENCODING_DESKTOP_SIZE = -223
ENCODINGS_JPEG_QUALITY = range(-32, -22)
TIGHT_JPEG = 0x90

# shortest interval between two frames sent to a client
FRAME_INTERVAL = 1 / 25
# longest time the first frame is waited for (to size the framebuffer)
FIRST_FRAME_TIMEOUT = 2.0
# interval between two connections to a MJPEG stream that failed
STREAM_RETRY_INTERVAL = 2.0

_PIXEL_FORMAT = struct.Struct('!BBBBHHHBBB3x')


class PixelFormat:
    """Pixel format of the framebuffer of a RFB client."""

    def __init__(self, bpp=32, depth=24, big_endian=0, true_colour=1,
                 red_max=255, green_max=255, blue_max=255, red_shift=16,
                 green_shift=8, blue_shift=0):
        self.bpp = bpp
        self.depth = depth
        self.big_endian = big_endian
        self.true_colour = true_colour
        self.red_max = red_max
        self.green_max = green_max
        self.blue_max = blue_max
        self.red_shift = red_shift
        self.green_shift = green_shift
        self.blue_shift = blue_shift

    @classmethod
    def unpack(cls, data):
        return cls(*_PIXEL_FORMAT.unpack(data))

    def pack(self):
        return _PIXEL_FORMAT.pack(
            self.bpp, self.depth, self.big_endian, self.true_colour,
            self.red_max, self.green_max, self.blue_max, self.red_shift,
            self.green_shift, self.blue_shift)


# modifier keys (X11 keysyms)
MODIFIER_KEYS = {
    0xffe1: 'shift', 0xffe2: 'shift',
    0xffe3: 'ctrl', 0xffe4: 'ctrl',
    0xffe7: 'meta', 0xffe8: 'meta',
    0xffe9: 'alt', 0xffea: 'alt',
    0xffeb: 'meta', 0xffec: 'meta',
}

# keys of the keyboard of the target for X11 keysyms that are not
# printable characters (see mtda.services.input). Caps_Lock is not sent:
# the keysyms of the letters already are in the right case.
SPECIAL_KEYS = {
    0xff08: '<backspace>',
    0xff09: '<tab>',
    0xfe20: '<tab>',  # ISO_Left_Tab (shift-tab)
    0xff0d: '<enter>',
    0xff8d: '<enter>',  # KP_Enter
    0xff1b: '<esc>',
    0xff51: '<left>',
    0xff52: '<up>',
    0xff53: '<right>',
    0xff54: '<down>',
    0xff50: '<home>',
    0xff55: '<pgup>',
    0xff56: '<pgdn>',
    0xff57: '<end>',
    0xffff: '<delete>',
}
SPECIAL_KEYS.update({0xffbe + n: f'<f{n + 1}>' for n in range(12)})

# keypad keys typing characters
KEYPAD_KEYS = {
    0xff80: ' ', 0xffaa: '*', 0xffab: '+', 0xffac: ',', 0xffad: '-',
    0xffae: '.', 0xffaf: '/', 0xffbd: '=',
}
KEYPAD_KEYS.update({0xffb0 + n: str(n) for n in range(10)})

# RFB button mask -> MTDA mouse buttons (1: left, 2: right, 4: middle)
BUTTONS = ((1, 1), (2, 4), (4, 2))


def keysym_key(keysym):
    """Key of the keyboard of the target for keysym and whether it is a
    special key (rather than a character), (None, False) if it has none."""
    key = SPECIAL_KEYS.get(keysym)
    if key is not None:
        return key, True
    key = KEYPAD_KEYS.get(keysym)
    if key is not None:
        return key, False
    if 0x20 <= keysym <= 0x7e:
        return chr(keysym), False
    return None, False


def mouse_buttons(mask):
    """MTDA mouse buttons for a RFB button mask."""
    return sum(mtda for rfb, mtda in BUTTONS if mask & rfb)


def parse_resolution(resolution, default=DEFAULT_RESOLUTION):
    """(width, height) of a resolution such as "1280x780"."""
    match = re.fullmatch(r'\s*(\d+)\s*[xX]\s*(\d+)\s*', str(resolution or ''))
    if match is None:
        return default
    return int(match.group(1)), int(match.group(2))


def jpeg_size(data):
    """(width, height) of a JPEG image, None if it is not one."""
    if not data or data[:2] != b'\xff\xd8':
        return None
    i = 2
    size = len(data)
    while i + 4 <= size:
        if data[i] != 0xff:
            return None
        marker = data[i + 1]
        if marker == 0xff:
            # fill byte
            i += 1
            continue
        if marker == 0x01 or 0xd0 <= marker <= 0xd8:
            # markers without length
            i += 2
            continue
        length = (data[i + 2] << 8) | data[i + 3]
        if 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc):
            # start of frame
            if i + 9 > size:
                return None
            height, width = struct.unpack('!HH', data[i + 5:i + 9])
            return width, height
        i += 2 + length
    return None


def _compact_length(length):
    """Length of Tight data (1 to 3 bytes)."""
    result = bytearray([length & 0x7f])
    if length > 0x7f:
        result[0] |= 0x80
        result.append((length >> 7) & 0x7f)
        if length > 0x3fff:
            result[1] |= 0x80
            result.append((length >> 14) & 0xff)
    return bytes(result)


def _rect(x, y, width, height, encoding):
    return struct.pack('!HHHHi', x, y, width, height, encoding)


def _update(*rects):
    """FramebufferUpdate message made of rects."""
    return struct.pack('!BxH', FRAMEBUFFER_UPDATE, len(rects)) + \
        b''.join(rects)


def _raw_mode(pf):
    """PIL raw mode packing pixels in the pf format, None if there is
    none."""
    if (pf.bpp != 32 or (pf.red_max, pf.green_max, pf.blue_max) !=
            (255, 255, 255)):
        return None
    names = ['X'] * 4
    for channel, shift in (('R', pf.red_shift), ('G', pf.green_shift),
                           ('B', pf.blue_shift)):
        if shift % 8 or shift > 24:
            return None
        index = shift // 8 if not pf.big_endian else 3 - shift // 8
        if names[index] != 'X':
            return None
        names[index] = channel
    return ''.join(names)


def pack_pixels(image, pf):
    """Pixels of image (RGB) in the pf pixel format."""
    if not pf.true_colour:
        raise ValueError('colour map pixel formats are not supported')
    mode = _raw_mode(pf)
    if mode is not None:
        try:
            return image.tobytes('raw', mode)
        except Exception:
            # no packer for this mode
            pass

    codes = {8: 'B', 16: 'H', 32: 'I'}
    if pf.bpp not in codes:
        raise ValueError(f'unsupported pixel format ({pf.bpp} bpp)')
    tables = [[((i * maximum + 127) // 255) << shift for i in range(256)]
              for maximum, shift in ((pf.red_max, pf.red_shift),
                                     (pf.green_max, pf.green_shift),
                                     (pf.blue_max, pf.blue_shift))]
    red, green, blue = tables
    raw = image.tobytes()
    pixels = array.array(codes[pf.bpp], (
        red[r] | green[g] | blue[b]
        for r, g, b in zip(raw[0::3], raw[1::3], raw[2::3])))
    if pf.bpp > 8 and bool(pf.big_endian) != (sys.byteorder == 'big'):
        pixels.byteswap()
    return pixels.tobytes()


def black_jpeg(size):
    """JPEG image of size (width, height) filled with black."""
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGB', size).save(buf, format='JPEG')
    return buf.getvalue()


class MjpegStreamFrames:
    """Frames of a MJPEG stream (multipart/x-mixed-replace HTTP response
    such as the one of ustreamer) read from url in the
    background, the stream being reconnected when it fails."""

    def __init__(self, url, debug=None):
        self.url = url
        self._debug = debug
        self._frame = None
        # time.monotonic() when the last frame was received
        self._frame_time = None
        self._changed = threading.Condition()
        self._stopped = threading.Event()
        self._conn = None
        threading.Thread(target=self._run, daemon=True,
                         name='mjpeg-stream').start()

    def debug(self, level, msg):
        if self._debug is not None:
            self._debug(level, msg)

    def _run(self):
        while not self._stopped.is_set():
            try:
                self._read()
            except Exception as e:
                self.debug(2, f"video.vnc: {self.url}: {e}")
            if self._stopped.wait(STREAM_RETRY_INTERVAL):
                break

    def _read(self):
        url = urllib.parse.urlsplit(self.url)
        conn = http.client.HTTPConnection(url.hostname, url.port or 80,
                                          timeout=10)
        self._conn = conn
        try:
            path = url.path or '/'
            if url.query:
                path += '?' + url.query
            conn.request('GET', path)
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f'HTTP {response.status}')
            content_type = response.getheader('Content-Type', '')
            match = re.search(r'boundary="?([^";]+)"?', content_type)
            if match is None:
                raise RuntimeError(f'not a MJPEG stream ({content_type})')
            boundary = b'--' + match.group(1).encode('latin-1')
            if boundary.startswith(b'----'):
                boundary = boundary[2:]
            for frame in self._frames(response, boundary):
                if self._stopped.is_set():
                    return
                with self._changed:
                    self._frame = frame
                    self._frame_time = time.monotonic()
                    self._changed.notify_all()
        finally:
            self._conn = None
            conn.close()

    @staticmethod
    def _frames(response, boundary):
        """JPEG data of the parts of a multipart response."""
        found = False
        while True:
            if not found:
                line = response.readline()
                if not line:
                    return
                if not line.strip().startswith(boundary):
                    continue
            found = False
            length = None
            while True:
                line = response.readline()
                if not line:
                    return
                line = line.strip()
                if not line:
                    break
                name, _, value = line.partition(b':')
                if name.strip().lower() == b'content-length':
                    length = int(value.strip())
            if length is not None:
                data = response.read(length)
                if len(data) < length:
                    return
            else:
                # up to the next boundary
                data = b''
                while True:
                    line = response.readline()
                    if not line:
                        return
                    if line.strip().startswith(boundary):
                        found = True
                        break
                    data += line
                data = data.rstrip(b'\r\n')
            if data:
                yield data

    def get(self, previous=None, timeout=1.0):
        """The last frame (JPEG data) if it is not previous (waiting for a
        new one otherwise), None if there was none within timeout."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while self._frame is None or self._frame == previous:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._stopped.is_set():
                    return None
                self._changed.wait(remaining)
            return self._frame

    def get_timed(self, after=None, timeout=1.0):
        """(frame, time) of the last frame if it was received after time
        after (time.monotonic(), waiting for one otherwise; it may be the
        same as the previous one), (None, None) if there was none within
        timeout."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while self._frame is None or (after is not None and
                                          self._frame_time <= after):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._stopped.is_set():
                    return None, None
                self._changed.wait(remaining)
            return self._frame, self._frame_time

    def close(self):
        self._stopped.set()
        with self._changed:
            self._changed.notify_all()
        conn = self._conn
        if conn is not None and conn.sock is not None:
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


_EMPTY = object()


class RfbBridgeSession:
    """RFB 3.8 server (no authentication) on sock showing the frames of a
    video (frames: a MjpegStreamFrames or object with get() and close())
    and sending the input of the client to the keyboard and mouse of the
    target through input (an object with press(key, ctrl, shift, alt,
    meta, session) and move(x, y, buttons, session) such as an InputSink;
    None drops the input) on behalf of session. debug(level, msg) logs.

    The framebuffer has the size of the first frame (resolution if there
    is none yet): it is resized when the frames change size and the client
    supports it, they are scaled otherwise. A black frame is shown while
    there is no video."""

    def __init__(self, sock, input, session, frames,
                 resolution=DEFAULT_RESOLUTION, name=DESKTOP_NAME,
                 debug=None):
        self.sock = sock
        self.input = input
        self._debug = debug
        self.session = session
        self.frames = frames
        self.width, self.height = resolution
        self.name = name
        self.pixel_format = PixelFormat()
        self.encodings = set()
        self._requested = threading.Condition()
        self._request = None
        self._stopped = threading.Event()
        self._input = queue.Queue()
        self._modifiers = {}
        self._last = None
        self._sent = 0.0
        self._black = None

    def debug(self, level, msg):
        if self._debug is not None:
            self._debug(level, f"video.vnc: {msg}")

    # -- connection --------------------------------------------------------

    def _recv(self, size):
        data = bytearray()
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            if not chunk:
                raise EOFError('connection closed by the client')
            data += chunk
        return bytes(data)

    def _handshake(self):
        self.sock.sendall(RFB_VERSION)
        version = self._recv(12)
        match = re.fullmatch(rb'RFB (\d{3})\.(\d{3})\n', version)
        if match is None or int(match.group(1)) != 3:
            raise ValueError(f'unsupported RFB version {version!r}')
        minor = int(match.group(2))
        if minor >= 7:
            self.sock.sendall(bytes([1, SECURITY_NONE]))
            if self._recv(1)[0] != SECURITY_NONE:
                if minor >= 8:
                    reason = b'unsupported security type'
                    self.sock.sendall(struct.pack('!II', 1, len(reason)) +
                                      reason)
                raise ValueError('unsupported security type')
            if minor >= 8:
                self.sock.sendall(struct.pack('!I', 0))
        else:
            self.sock.sendall(struct.pack('!I', SECURITY_NONE))
        # ClientInit (shared flag): the video is always shared
        self._recv(1)

        frame = self.frames.get(None, timeout=FIRST_FRAME_TIMEOUT)
        size = jpeg_size(frame)
        if size is not None:
            self.width, self.height = size
        name = self.name.encode('utf-8')
        self.sock.sendall(struct.pack('!HH', self.width, self.height) +
                          self.pixel_format.pack() +
                          struct.pack('!I', len(name)) + name)

    def run(self):
        """Serve the client until it disconnects."""
        threads = []
        try:
            self._handshake()
            threads = [threading.Thread(target=self._send_frames,
                                        daemon=True, name='rfb-frames'),
                       threading.Thread(target=self._send_input,
                                        daemon=True, name='rfb-input')]
            for thread in threads:
                thread.start()
            self._read_messages()
        except (OSError, EOFError, ValueError) as e:
            self.debug(3, f"session of {self.session} ended: {e}")
        finally:
            self.stop()
            for thread in threads:
                thread.join(5)

    def stop(self):
        if self._stopped.is_set():
            return
        self._stopped.set()
        with self._requested:
            self._requested.notify_all()
        self._input.put(None)
        self.frames.close()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()

    # -- messages of the client --------------------------------------------

    def _read_messages(self):
        while not self._stopped.is_set():
            kind = self._recv(1)[0]
            if kind == SET_PIXEL_FORMAT:
                pf = PixelFormat.unpack(self._recv(19)[3:])
                with self._requested:
                    self.pixel_format = pf
            elif kind == SET_ENCODINGS:
                _, count = struct.unpack('!BH', self._recv(3))
                encodings = struct.unpack(f'!{count}i',
                                          self._recv(4 * count))
                with self._requested:
                    self.encodings = set(encodings)
            elif kind == FRAMEBUFFER_UPDATE_REQUEST:
                incremental = self._recv(9)[0]
                with self._requested:
                    if not incremental:
                        self._request = 'full'
                    elif self._request is None:
                        self._request = 'incremental'
                    self._requested.notify_all()
            elif kind == KEY_EVENT:
                down, keysym = struct.unpack('!B2xI', self._recv(7))
                self._key_event(down, keysym)
            elif kind == POINTER_EVENT:
                mask, x, y = struct.unpack('!BHH', self._recv(5))
                self._input.put(('pointer', x, y, mask))
            elif kind == CLIENT_CUT_TEXT:
                (length,) = struct.unpack('!3xi', self._recv(7))
                # clipboard content of the client: not used
                self._recv(abs(length))
            else:
                raise ValueError(f'unsupported RFB message {kind}')

    def _key_event(self, down, keysym):
        modifier = MODIFIER_KEYS.get(keysym)
        if modifier is not None:
            if down:
                self._modifiers[keysym] = modifier
            else:
                self._modifiers.pop(keysym, None)
            return
        if not down:
            return
        key, special = keysym_key(keysym)
        if key is None:
            self.debug(4, f"keysym {keysym:#x} ignored")
            return
        modifiers = set(self._modifiers.values())
        # the case of the characters already reflects shift
        shift = special and 'shift' in modifiers
        self._input.put(('key', key, 'ctrl' in modifiers, shift,
                         'alt' in modifiers, 'meta' in modifiers))

    # -- input of the target -----------------------------------------------

    def _send_input(self):
        """Send the input of the client to the target (in order, moves
        of the pointer queued meanwhile are merged)."""
        pending = _EMPTY
        while True:
            if pending is _EMPTY:
                event = self._input.get()
            else:
                event, pending = pending, _EMPTY
            if event is None:
                return
            if event[0] == 'pointer':
                while True:
                    try:
                        following = self._input.get_nowait()
                    except queue.Empty:
                        break
                    if (following is not None and
                            following[0] == 'pointer' and
                            following[3] == event[3]):
                        event = following
                    else:
                        pending = following
                        break
            try:
                self._input_event(event)
            except Exception as e:
                self.debug(1, f"input of {self.session} failed: {e}")

    def _input_event(self, event):
        if self.input is None:
            return
        if event[0] == 'key':
            _, key, ctrl, shift, alt, meta = event
            self.input.press(key, ctrl, shift, alt, meta,
                             session=self.session)
        else:
            _, x, y, mask = event
            nx = max(0.0, min(1.0, x / max(1, self.width - 1)))
            ny = max(0.0, min(1.0, y / max(1, self.height - 1)))
            self.input.move(nx, ny, mouse_buttons(mask),
                            session=self.session)

    # -- frames ------------------------------------------------------------

    def _send_frames(self):
        """Answer the update requests of the client: a full request is
        answered at once (with the last frame or a black one if there is
        no video), an incremental one when there is a new frame."""
        try:
            while not self._stopped.is_set():
                with self._requested:
                    while self._request is None:
                        if self._stopped.is_set():
                            return
                        self._requested.wait(0.5)
                    full = self._request == 'full'
                wait = self._sent + FRAME_INTERVAL - time.monotonic()
                if wait > 0 and self._stopped.wait(wait):
                    return
                frame = self.frames.get(None if full else self._last,
                                        timeout=0.5)
                if frame is None:
                    if not full:
                        continue
                    frame = self._last
                with self._requested:
                    self._request = None
                    pf = self.pixel_format
                    encodings = self.encodings
                self._send_frame(frame, pf, encodings)
                self._last = frame
                self._sent = time.monotonic()
        except (OSError, ValueError) as e:
            self.debug(3, f"frames of {self.session} not sent: {e}")
            self.stop()

    def _black_frame(self):
        size = (self.width, self.height)
        if self._black is None or self._black[0] != size:
            self._black = (size, black_jpeg(size))
        return self._black[1]

    def _send_frame(self, frame, pf, encodings):
        size = jpeg_size(frame)
        if size is None:
            frame = self._black_frame()
            size = (self.width, self.height)
        if size != (self.width, self.height):
            if ENCODING_DESKTOP_SIZE in encodings:
                self.width, self.height = size
                self.sock.sendall(_update(_rect(0, 0, size[0], size[1],
                                                ENCODING_DESKTOP_SIZE)))
        scaled = size != (self.width, self.height)
        width, height = self.width, self.height

        tight = (ENCODING_TIGHT in encodings and pf.bpp == 32 and
                 pf.true_colour and
                 any(q in encodings for q in ENCODINGS_JPEG_QUALITY))
        if tight:
            if scaled:
                frame = self._scale(frame, 'JPEG')
            rect = (_rect(0, 0, width, height, ENCODING_TIGHT) +
                    bytes([TIGHT_JPEG]) + _compact_length(len(frame)) +
                    frame)
        else:
            rect = (_rect(0, 0, width, height, ENCODING_RAW) +
                    pack_pixels(self._scale(frame), pf))
        self.sock.sendall(_update(rect))

    def _scale(self, frame, fmt=None):
        """frame decoded (or encoded as fmt) at the size of the
        framebuffer."""
        from PIL import Image
        image = Image.open(io.BytesIO(frame)).convert('RGB')
        if image.size != (self.width, self.height):
            image = image.resize((self.width, self.height))
        if fmt is None:
            return image
        buf = io.BytesIO()
        image.save(buf, format=fmt)
        return buf.getvalue()


def open_rfb_socket(input, session, frames, resolution=DEFAULT_RESOLUTION,
                    debug=None):
    """Serve a RfbBridgeSession on one end of a socket pair (from a thread
    of its own), returns the other end."""
    agent_end, client_end = socket.socketpair()
    bridge = RfbBridgeSession(agent_end, input, session, frames, resolution,
                              debug=debug)
    threading.Thread(target=bridge.run, daemon=True,
                     name='rfb-bridge').start()
    return client_end
