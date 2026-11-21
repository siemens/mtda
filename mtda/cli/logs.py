# ---------------------------------------------------------------------------
# Debug messages of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# The client modules log what they do with the standard logging module
# (mtda.* loggers): mtda-cli prints these messages to stderr according to
# its debug level (--debug[=LEVEL] or $MTDA_DEBUG).

import logging
import os
import sys

import click

ENV = 'MTDA_DEBUG'
PREFIX = 'mtda-cli: '
# logging level of the mtda loggers for each debug level
LEVELS = {0: logging.WARNING, 1: logging.INFO, 2: logging.DEBUG}

_handler = None


class _StderrHandler(logging.StreamHandler):
    """Handler writing to the current sys.stderr, with lines ending with
    CR LF on a terminal (the interactive console leaves it in raw mode)."""

    def __init__(self):
        super().__init__(sys.stderr)

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, value):
        pass

    @property
    def terminator(self):
        try:
            tty = sys.stderr.isatty()
        except (AttributeError, ValueError):
            tty = False
        return '\r\n' if tty else '\n'


def parse_level(value, source):
    """Debug level given by source (the option or variable named in
    errors) as value."""
    try:
        level = int(value)
    except (TypeError, ValueError):
        level = None
    if level not in LEVELS:
        raise click.UsageError(f"invalid debug level '{value}' for {source} "
                               "(expected 0, 1 or 2)")
    return level


def debug_level(value=None, flag=False):
    """Debug level from --debug=LEVEL (value), --debug (flag, level 1) or
    else $MTDA_DEBUG (0 if unset)."""
    if value is not None:
        return parse_level(value, '--debug')
    if flag:
        return 1
    env = os.getenv(ENV)
    if env:
        return parse_level(env, f'${ENV}')
    return 0


def setup(level):
    """Print the messages of the mtda loggers allowed by the debug level
    (warnings and errors only at level 0) to stderr."""
    global _handler
    logger = logging.getLogger('mtda')
    if _handler is None:
        _handler = _StderrHandler()
        _handler.setFormatter(logging.Formatter(f'{PREFIX}%(message)s'))
    if _handler not in logger.handlers:
        logger.addHandler(_handler)
    logger.setLevel(LEVELS[level])
