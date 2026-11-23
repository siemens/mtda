# ---------------------------------------------------------------------------
# Unit tests for mtda.utils and client-only file layout
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from xml.etree.ElementTree import ParseError

import pytest

from mtda.utils import Compression, SafeXml, Size, wait_for_paths
import mtda.constants as CONSTS

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


def test_lazy_psutil():
    code = (
        'import sys\n'
        'import mtda.utils\n'
        'assert "psutil" not in sys.modules, "psutil was imported eagerly"\n'
    )
    subprocess.run([sys.executable, '-c', code], check=True, cwd=ROOT,
                   timeout=10)


def test_safe_xml():
    root = SafeXml.fromstring('<root><child>text</child></root>')
    assert root.tag == 'root'
    assert root.find('child').text == 'text'

    with pytest.raises(ParseError, match='DOCTYPE'):
        SafeXml.fromstring('<!DOCTYPE foo [<!ENTITY x "bar">]><root>&x;</root>')


def test_compression_from_extension():
    assert Compression.from_extension('file.gz') == CONSTS.IMAGE.GZ.value
    assert Compression.from_extension('file.bz2') == CONSTS.IMAGE.BZ2.value
    assert Compression.from_extension('file.zst') == CONSTS.IMAGE.ZST.value
    assert Compression.from_extension('file.xz') == CONSTS.IMAGE.XZ.value
    assert Compression.from_extension('file.raw') == CONSTS.IMAGE.RAW.value


def test_size_to_bytes():
    assert Size.to_bytes('1024B') == 1024
    assert Size.to_bytes('1K') == 1000
    assert Size.to_bytes('1KiB') == 1024
    assert Size.to_bytes('2MiB') == 2 * 1024 * 1024
    assert Size.to_bytes('16GiB') == 16 * 1024**3
    with pytest.raises(ValueError, match='missing a unit suffix'):
        Size.to_bytes('1024')
    with pytest.raises(ValueError, match='missing a unit suffix'):
        Size.to_bytes(2048)
    with pytest.raises(ValueError):
        Size.to_bytes('invalid')


def test_strtobool():
    from mtda.utils import strtobool

    for val in ('y', 'Y', 'yes', 'YES', 't', 'True', 'true', 'on', 'ON', '1', True):
        assert strtobool(val) is True

    for val in ('n', 'N', 'no', 'NO', 'f', 'False', 'false', 'off', 'OFF', '0', False):
        assert strtobool(val) is False

    for val in ('invalid', '2', '-1', '', 'none', None, [], {}):
        with pytest.raises(ValueError):
            strtobool(val)


def _packaged_modules(package):
    """Python modules (and packages, i.e. directories) debian/rules moves
    into the given package."""
    with open(os.path.join(ROOT, 'debian', 'rules')) as f:
        rules = f.read()
    pattern = (r'mv debian/mtda-service\$\(MTDA_DIST\)/(\S+) '
               rf'debian/{package}\$\(MTDA_DIST\)/')
    return [name for name in re.findall(pattern, rules)
            if name.endswith('.py') or
            os.path.isdir(os.path.join(ROOT, 'mtda', name))]


@pytest.mark.slow
def test_client_only_install_layout(tmp_path):
    """Simulate a client-only install (mtda-common + mtda-client packages
    installed, without mtda-service) and verify all client imports work."""
    pkg = tmp_path / 'mtda'
    modules = _packaged_modules('mtda-common') + \
        _packaged_modules('mtda-client')
    assert 'client.py' in modules
    assert 'cli' in modules
    for name in modules:
        src = os.path.join(ROOT, 'mtda', name)
        dst = pkg / name
        if os.path.isdir(src):
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns(
                '__pycache__'))
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, dst)
    console_dir = pkg / 'console'

    # Verify no server files are present
    assert not (pkg / 'server.py').exists()
    assert not (pkg / 'session.py').exists()
    assert not (console_dir / 'logger.py').exists()

    # Run in an isolated interpreter (-I) with only the staged directory
    # prepended to sys.path, and verify all mtda.* modules load from it
    code = (
        'import os, sys\n'
        'staged = os.path.realpath(sys.argv[1])\n'
        'sys.path.insert(0, staged)\n'
        'from mtda import __version__\n'
        'from mtda.client import Client\n'
        'from mtda.console.screen import ScreenOutput\n'
        'from mtda.console.input import ConsoleInput\n'
        'from mtda.console.remote import RemoteConsole\n'
        'from mtda.cli import main\n'
        'for name, mod in list(sys.modules.items()):\n'
        '    if name == "mtda" or name.startswith("mtda."):\n'
        '        path = getattr(mod, "__file__", None)\n'
        '        if path:\n'
        '            assert os.path.realpath(path).startswith(\n'
        '                staged + os.sep), (name, path)\n'
        'assert __version__\n'
        'c = Client("192.0.2.1", session="client-only")\n'
        'assert c.remote() == "192.0.2.1"\n'
        'c.stop()\n'
        'print("client-only import verified")\n'
    )
    res = subprocess.run([sys.executable, '-I', '-c', code, str(tmp_path)],
                         capture_output=True, text=True, check=True,
                         timeout=10)
    assert 'client-only import verified' in res.stdout


def _no_sleep(monkeypatch):
    def fail(_):
        raise AssertionError('unexpected sleep')
    monkeypatch.setattr('mtda.utils.time.sleep', fail)


def test_wait_for_paths_all_present(tmp_path, monkeypatch):
    a = tmp_path / 'a'
    b = tmp_path / 'b'
    a.touch()
    b.touch()
    _no_sleep(monkeypatch)
    assert wait_for_paths([str(a), str(b)], 30) == []


def test_wait_for_paths_empty(monkeypatch):
    _no_sleep(monkeypatch)
    assert wait_for_paths([], 30) == []


def test_wait_for_paths_no_timeout(tmp_path, monkeypatch):
    present = tmp_path / 'present'
    present.touch()
    missing = str(tmp_path / 'missing')
    _no_sleep(monkeypatch)
    assert wait_for_paths([str(present), missing], 0) == [missing]


def test_wait_for_paths_missing(tmp_path):
    present = tmp_path / 'present'
    present.touch()
    missing = str(tmp_path / 'missing')
    messages = []
    start = time.monotonic()
    assert wait_for_paths([str(present), missing], 0.2,
                          debug=lambda lvl, msg: messages.append((lvl, msg)),
                          interval=0.05) == [missing]
    assert time.monotonic() - start >= 0.2
    assert messages == [(1, f'waiting up to 0.2s for {missing}')]


def test_wait_for_paths_appear_during_wait(tmp_path):
    a = tmp_path / 'a'
    b = tmp_path / 'b'
    messages = []
    timers = [threading.Timer(0.2, a.touch), threading.Timer(0.4, b.touch)]
    for t in timers:
        t.start()
    try:
        start = time.monotonic()
        assert wait_for_paths([str(a), str(b)], 5,
                              debug=lambda lvl, msg: messages.append(
                                  (lvl, msg)),
                              interval=0.05) == []
        duration = time.monotonic() - start
    finally:
        for t in timers:
            t.cancel()
    # single deadline: both waited for together, not one after the other
    assert duration < 0.2 + 0.4
    assert messages[0] == (1, f'waiting up to 5s for {a}, {b}')
    assert (2, f'{a} is now present') in messages
    assert (2, f'{b} is now present') in messages
