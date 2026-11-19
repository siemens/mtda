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
from mtda.keyboard.keys import press_key, send_keys
from mtda.services import Service


class InputService(Service):
    """Keyboard and mouse of the target: forwards the input events (key
    sequences such as "<ctrl-alt-f2>", see mtda.keyboard.keys)."""

    @property
    def keyboard(self):
        return self.server.keyboard

    @property
    def mouse(self):
        return self.server.mouse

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
