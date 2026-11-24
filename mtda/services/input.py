# ---------------------------------------------------------------------------
# Input (keyboard and mouse) service of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# Local imports
from mtda.access import check
from mtda.keyboard.keys import press_key, send_keys
from mtda.services import Service
from mtda.state import Denied


class InputService(Service):
    """Keyboard and mouse of the target: forwards the input events (key
    sequences such as "<ctrl-alt-f2>", see mtda.keyboard.keys). It owns
    the keyboard and mouse drivers (None if not configured)."""

    def __init__(self, server, keyboard=None, mouse=None):
        super().__init__(server)
        self.keyboard = keyboard
        self.mouse = mouse

    @property
    def drivers(self):
        return tuple(driver for driver in (self.keyboard, self.mouse)
                     if driver is not None)

    def press(self, key, repeat=1, ctrl=False, shift=False, alt=False,
              meta=False, session=None):
        self.debug(3, "input.press()")

        result = None
        self.ping(session)
        if self.keyboard is not None:
            result = press_key(self.keyboard, key, repeat, ctrl, shift, alt,
                               meta)

        self.debug(3, f"input.press(): {result}")
        return result

    def write(self, what, session=None):
        self.debug(3, "input.write()")

        result = None
        self.ping(session)
        if self.keyboard is not None:
            send_keys(self.keyboard, what)

        self.debug(3, f"input.write(): {result}")
        return result

    def move(self, x, y, buttons, session=None):
        self.debug(3, "input.move()")

        result = None
        self.ping(session)
        if self.mouse is not None:
            self.mouse.move(x, y, buttons)

        self.debug(3, f"input.move(): {result}")
        return result


class InputSink:
    """Input of the clients of the video (RFB key and pointer events of
    the video tunnels, see mtda.video.vnc) sent to the InputService.

    Each event goes through the same target lock policy as the gRPC calls
    (mtda.access.check() with the name of the matching RPC): the input of
    sessions locked out of the target, and of unknown sessions, is
    dropped (and logged). Called from the threads of the RFB bridges:
    check() only reads a snapshot of the state, no lock of the state is
    held while the input is sent."""

    def __init__(self, state, service, debug=None):
        self.state = state
        self.service = service
        self._debug = debug

    def debug(self, level, msg):
        if self._debug is not None:
            self._debug(level, msg)

    def _permitted(self, session, rpc):
        try:
            check(self.state, session, rpc)
        except (Denied, ValueError) as e:
            self.debug(1, f"input.sink: {rpc} of {session} dropped: {e}")
            return False
        return True

    def press(self, key, ctrl=False, shift=False, alt=False, meta=False,
              session=None):
        """Press key (with the given modifiers) on behalf of session."""
        if not self._permitted(session, 'KeyboardPress'):
            return None
        return self.service.press(key, 1, ctrl, shift, alt, meta, session)

    def move(self, x, y, buttons, session=None):
        """Move the mouse to (x, y) (0.0 to 1.0) with buttons pressed on
        behalf of session."""
        if not self._permitted(session, 'MouseMove'):
            return None
        return self.service.move(x, y, buttons, session)
