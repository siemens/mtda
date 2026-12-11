# ---------------------------------------------------------------------------
# Output of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import json
import re
import sys

from mtda.console.screen import ScreenOutput
import mtda.constants as CONSTS


def human_bytes(size):
    """Size in bytes in KiB, MiB or GiB."""
    if size < 1024*1024:
        return f"{int(size / 1024):d} KiB"
    elif size < 1024*1024*1024:
        return f"{int(size / 1024 / 1024):d} MiB"
    else:
        return f"{size / 1024 / 1024 / 1024:.2f} GiB"


def format_uptime(uptime):
    """Duration in seconds in days, hours, minutes and seconds."""
    result = []
    for unit, length in (('days', 24 * 60 * 60.0), ('hours', 60 * 60.0),
                         ('minutes', 60.0), ('seconds', 1.0)):
        count = int(uptime / length)
        if count > 0:
            result.append(f"{count} {unit}")
            uptime = uptime % length
    return ' '.join(result)


def strip_ansi(data):
    """Data without VT100/ANSI escape sequences."""
    data = re.sub(r'\x1b\[[0-9;]*[a-zA-Z]', '', data)
    data = re.sub(r'\x1b\][^\x07]*\x07', '', data)
    data = re.sub(r'\x1b[()][0-9A-B]', '', data)
    data = re.sub(r'\x1b[=>]', '', data)
    return data


def condense(data):
    """Data without escape sequences and with consecutive spaces and tabs
    condensed into a single space."""
    return re.sub(r'[ \t]+', ' ', strip_ansi(data))


def aligned(fields, width=None):
    """(label, value) pairs as aligned 'label : value' lines (labels padded
    to width, to the longest one by default)."""
    if width is None:
        width = max((len(label) for label, _ in fields), default=0)
    return [f"{label:<{width}}: {value}" for label, value in fields]


class Output:
    """Output of the commands: they hand structured data (tables, records)
    over, rendered as text or as JSON (json). Messages go to stderr."""

    def __init__(self, json=False):
        self.json = json

    @staticmethod
    def _cell(value):
        return '-' if value is None or value == '' else str(value)

    def _dump(self, data):
        self.text(json.dumps(data, indent=2))

    def table(self, columns, rows, mark=None):
        """Print rows (dicts) as a JSON list or as a table with the given
        columns: (key, title) pairs or (key, title, format) triples, format
        rendering the cell of a row (the row is passed). Rows with a true
        mark field are marked with '*'. No table is printed if there are no
        rows."""
        if self.json:
            self._dump(rows)
            return
        if not rows:
            return
        header = [column[1] for column in columns]
        cells = [[self._cell(column[2](row) if len(column) > 2
                             else row.get(column[0])) for column in columns]
                 for row in rows]
        widths = [max(len(line[i]) for line in [header] + cells)
                  for i in range(len(columns))]
        for i, line in enumerate([header] + cells):
            text = '  '.join(value.ljust(width)
                             for value, width in zip(line, widths)).rstrip()
            if mark is not None:
                text = f"{'*' if i > 0 and rows[i - 1].get(mark) else ' '} " \
                       f"{text}"
            self.text(text)

    def record(self, data, render):
        """Print data (a dict) as a JSON object or as the text render(data)
        returns (a string or a list of lines)."""
        if self.json:
            self._dump(data)
            return
        lines = render(data)
        for line in [lines] if isinstance(lines, str) else lines:
            self.text(line)

    def text(self, text, nl=True):
        """Print text (as is if nl is False)."""
        sys.stdout.write(f"{text}\n" if nl else text)
        sys.stdout.flush()

    def binary(self, data):
        """Write binary data to stdout."""
        sys.stdout.buffer.write(data)
        sys.stdout.flush()

    def message(self, text):
        """Print a message to stderr."""
        print(text, file=sys.stderr, flush=True)


class ProgressOutput(ScreenOutput):
    """Screen showing the progress of the image written to a storage and
    the state of the connection to the agent."""

    def __init__(self, image=None):
        super().__init__(None)
        self.image = image

    def on_event(self, event):
        info = event.split()
        domain = info[0] if info else ""

        if domain == CONSTS.EVENTS.CONNECTION:
            status = info[1] if len(info) > 1 else ""
            if status == CONSTS.CONNECTION.RECONNECTING:
                backoff = info[2] if len(info) > 2 else "?"
                msg = f"\r*** connection lost, reconnecting in {backoff}s..."
                sys.stdout.write(f"{msg:<60}")
                sys.stdout.flush()
            elif status == CONSTS.CONNECTION.ESTABLISHED:
                sys.stdout.write(f"\r{'':60}\r")
                sys.stdout.flush()
            return

        # STORAGE <name> ABORTING [reason]: the write will not complete,
        # the storage is being closed (its buffers flushed)
        if self.image is not None and domain == CONSTS.EVENTS.STORAGE and \
           len(info) > 2 and info[2] == CONSTS.STORAGE.ABORTING:
            reason = " ".join(info[3:])
            why = f" ({reason})" if reason and reason != "aborted" else ""
            sys.stdout.write(f"\n{self.image}: aborting{why}, flushing "
                             "storage...\n")
            sys.stdout.flush()
            return

        # STORAGE <name> WRITING <read> <total> <speed> <written>: a single
        # storage is written at a time
        if len(info) != 7 or self.image is None:
            return
        if domain != CONSTS.EVENTS.STORAGE or \
           info[2] != CONSTS.STORAGE.WRITING:
            return
        # If the backend has information about the bytes to write (i.e. the
        # mapped bytes) read and total refer to the output stream writes
        # (without seeks) and mapped bytes; written contains the total
        # processed bytes of the output stream (writes + seeks)
        self.progress(int(info[3]), int(info[4]), int(info[6]),
                      float(info[5]))

    def progress(self, totalread, inputsize, totalwritten, speed):
        progress = int((float(totalread) / float(inputsize)) * float(100))
        blocks = int(round((20 * progress) / 100))
        bar = '#' * blocks + ' ' * (20 - blocks)
        sys.stdout.write(f"\r{self.image}: [{bar}] {progress}% "
                         f"({human_bytes(totalread)} read, "
                         f"{human_bytes(totalwritten)} written, "
                         f"{human_bytes(speed)}/s) ")
        sys.stdout.flush()
