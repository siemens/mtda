# ---------------------------------------------------------------------------
# Configuration helpers shared by the MTDA server and client
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import configparser
import glob
import io
import os
import sys
from dataclasses import dataclass, field
from typing import List


def default_config_files():
    """Return the configuration files read by default, in increasing order
    of precedence: ./mtda.ini, /etc/mtda/config, /etc/mtda/config.d/*.conf
    and $HOME/.mtda/config ($MTDA_CONFIG replaces this list)."""
    files = ['mtda.ini']

    # Config file in /etc/mtda/config
    if os.path.exists('/etc/mtda'):
        files.append(os.path.join('/etc', 'mtda', 'config'))

    # Config fragments in /etc/mtda/config.d/
    if os.path.exists('/etc/mtda/config.d'):
        fragments = glob.glob('/etc/mtda/config.d/*.conf')
        files.extend(sorted(fragments))

    # Config file in $HOME/.mtda/config
    home = os.getenv('HOME', '')
    if home != '':
        files.append(os.path.join(home, '.mtda', 'config'))

    return files


class SOURCE:
    """Where the list of configuration files comes from."""
    DEFAULTS = 'defaults'
    ENVIRONMENT = '$MTDA_CONFIG'
    EXPLICIT = 'explicit'


@dataclass
class LoadedConfig:
    """Configuration loaded from files: the parser, where the list of files
    came from (see SOURCE), the files that were looked for (in increasing
    order of precedence) and those that were read."""
    parser: configparser.ConfigParser
    source: str = SOURCE.DEFAULTS
    files: List[str] = field(default_factory=list)
    read: List[str] = field(default_factory=list)

    def dump(self):
        """The merged configuration (later files overriding earlier ones),
        in INI format."""
        out = io.StringIO()
        self.parser.write(out)
        return out.getvalue()

    def describe(self):
        """Dict with the source of the list of files, the files as (path,
        whether it was read) and the merged configuration ("content"), as
        returned by Client.config_get() for the configuration of the
        agent."""
        read = set(self.read)
        return {'source': self.source,
                'files': [(f, f in read) for f in self.files],
                'content': self.dump()}


def load_config_files(config_files=None, defaults=None):
    """Read the config_files (a file or a list of files), $MTDA_CONFIG if
    None or else defaults (default_config_files() if None). Returns the
    LoadedConfig."""
    if config_files is not None:
        source = SOURCE.EXPLICIT
    elif os.getenv('MTDA_CONFIG') is not None:
        source = SOURCE.ENVIRONMENT
        config_files = os.getenv('MTDA_CONFIG')
    else:
        source = SOURCE.DEFAULTS
        config_files = defaults if defaults is not None \
            else default_config_files()
    if isinstance(config_files, (str, bytes, os.PathLike)):
        config_files = [config_files]
    files = [os.fsdecode(f) for f in config_files]

    parser = configparser.ConfigParser()
    read = []
    for path in files:
        if not os.path.exists(path):
            continue
        # unlike ConfigParser.read(), do not skip files that cannot be read
        try:
            with open(path) as f:
                parser.read_file(f, source=path)
        except OSError as e:
            raise RuntimeError(f"configuration file {path} exists but "
                               f"cannot be read: {e.strerror or e}") from e
        read.append(path)
    return LoadedConfig(parser, source, files, read)


def _make_printable(s):
    return s.encode('ascii', 'replace').decode()


def print_debug(debug_level, level, msg):
    """Print msg to stderr if level does not exceed debug_level."""
    if debug_level >= level:
        if debug_level == 0:
            prefix = "# "
        else:
            prefix = "# debug%d: " % level
        msg = str(msg).replace("\n", f"\n{prefix} ... ")
        lines = msg.splitlines()
        sys.stderr.buffer.write(prefix.encode("utf-8"))
        for line in lines:
            sys.stderr.buffer.write(_make_printable(line).encode("utf-8"))
            sys.stderr.buffer.write(b"\n")
            sys.stderr.buffer.flush()
