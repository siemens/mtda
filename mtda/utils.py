# ---------------------------------------------------------------------------
# Utility classes/functions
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
import signal
import threading
import time
import mtda.constants as CONSTS


def lock_remaining(remaining, reason=None):
    """Remaining duration of the target lock as shown to users: "<n>
    minutes remaining[, reason: <reason>]", the minutes being rounded up
    (a lock about to expire shows 1 minute)."""
    minutes = max(1, -(-int(round(remaining)) // 60))
    unit = 'minute' if minutes == 1 else 'minutes'
    details = f"{minutes} {unit} remaining"
    if reason:
        details += f", reason: {reason}"
    return details


def lock_until(deadline, reason=None, now=None):
    """Deadline of the target lock as shown to users: "until <local time>
    (<n> minutes remaining[, reason: <reason>])" (see lock_remaining())."""
    now = time.time() if now is None else now
    until = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(deadline))
    return f"until {until} ({lock_remaining(deadline - now, reason)})"


def lock_from_metadata(metadata):
    """{'owner', 'remaining', 'reason'} of the target lock that refused a
    gRPC call, read from the trailing metadata of its status (see
    mtda.access.LockDenied.metadata()); None if the call was not refused
    because of the lock."""
    values = {}
    for key, value in metadata or ():
        if isinstance(value, bytes):
            value = value.decode(errors='replace')
        values[key] = value
    if CONSTS.SESSION.LOCK_OWNER not in values:
        return None
    remaining = values.get(CONSTS.SESSION.LOCK_REMAINING)
    try:
        remaining = int(remaining) if remaining is not None else None
    except ValueError:
        remaining = None
    return {'owner': values[CONSTS.SESSION.LOCK_OWNER],
            'remaining': remaining,
            'reason': values.get(CONSTS.SESSION.LOCK_REASON) or None}


def lock_from_error(error):
    """Target lock that refused the gRPC call that failed with error (see
    lock_from_metadata()), None if it was not refused because of the lock.
    """
    trailing = getattr(error, 'trailing_metadata', None)
    try:
        return lock_from_metadata(trailing() if callable(trailing) else None)
    except Exception:
        return None


def strtobool(val):
    """Convert a string representation of truth to True or False.

    True values are 'y', 'yes', 't', 'true', 'on', and '1'; false values
    are 'n', 'no', 'f', 'false', 'off', and '0'. Raises ValueError if
    'val' is anything else.
    """
    if isinstance(val, bool):
        return val
    if not isinstance(val, str):
        val = str(val)
    val = val.strip().lower()
    if val in ('y', 'yes', 't', 'true', 'on', '1'):
        return True
    elif val in ('n', 'no', 'f', 'false', 'off', '0'):
        return False
    else:
        raise ValueError(f"invalid truth value {val!r}")


def wait_for_paths(paths, timeout, debug=None, interval=0.5):
    """Wait until all the given paths exist.

    All paths are polled in a single loop against one deadline of
    'timeout' seconds (checked once if 'timeout' is 0 or less). 'debug'
    is an optional callable taking a level and a message (such as
    Server.debug). Returns the list of the paths still missing (empty when
    all exist).
    """
    missing = list(dict.fromkeys(p for p in paths if not os.path.exists(p)))
    if not missing or timeout <= 0:
        return missing

    if debug is not None:
        debug(1, f"waiting up to {timeout}s for {', '.join(missing)}")
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
        still_missing = []
        for path in missing:
            if os.path.exists(path):
                if debug is not None:
                    debug(2, f"{path} is now present")
            else:
                still_missing.append(path)
        missing = still_missing
        if not missing:
            break
    return missing


class SafeXml:
    @staticmethod
    def fromstring(data):
        """Parse XML from a string like xml.etree.ElementTree.fromstring(),
        but reject any DOCTYPE declaration. Since custom (and hence
        recursively expandable, "billion laughs" style) entities can only
        be declared from a DOCTYPE's internal subset, refusing any DOCTYPE
        outright prevents entity-expansion denial-of-service without
        needing an extra dependency (e.g. defusedxml)."""
        import xml.parsers.expat
        from xml.etree.ElementTree import TreeBuilder, ParseError

        builder = TreeBuilder()
        parser = xml.parsers.expat.ParserCreate()
        parser.StartElementHandler = builder.start
        parser.EndElementHandler = builder.end
        parser.CharacterDataHandler = builder.data

        def _forbid_doctype(name, pubid, sysid, has_internal_subset):
            raise ParseError("XML DOCTYPE declarations are not allowed")

        parser.StartDoctypeDeclHandler = _forbid_doctype

        if isinstance(data, str):
            data = data.encode("utf-8")
        parser.Parse(data, True)
        return builder.close()


class BmapUtils:
    def parseBmap(bmap, bmap_path):
        try:
            bmapDict = {}
            bmapDict["BlockSize"] = int(
                bmap.find("BlockSize").text.strip())
            bmapDict["BlocksCount"] = int(
                bmap.find("BlocksCount").text.strip())
            bmapDict["MappedBlocksCount"] = int(
                bmap.find("MappedBlocksCount").text.strip())
            bmapDict["ImageSize"] = int(
                bmap.find("ImageSize").text.strip())
            bmapDict["ChecksumType"] = \
                bmap.find("ChecksumType").text.strip()
            bmapDict["BmapFileChecksum"] = \
                bmap.find("BmapFileChecksum").text.strip()
            bmapDict["BlockMap"] = []
            for child in bmap.find("BlockMap").findall("Range"):
                range = child.text.strip().split("-")
                first = range[0]
                last = range[0] if len(range) == 1 else range[1]
                bmapDict["BlockMap"].append({
                    "first": int(first),
                    "last": int(last),
                    "chksum": child.attrib["chksum"]
                })
        except Exception:
            print(f"Error parsing '{bmap_path}', probably not a bmap 2.0 file")
            return None
        return bmapDict


class Compression:
    def from_extension(path):
        if path.endswith(".bz2"):
            result = CONSTS.IMAGE.BZ2.value
        elif path.endswith(".gz"):
            result = CONSTS.IMAGE.GZ.value
        elif path.endswith(".zst"):
            result = CONSTS.IMAGE.ZST.value
        elif path.endswith(".xz"):
            result = CONSTS.IMAGE.XZ.value
        else:
            result = CONSTS.IMAGE.RAW.value
        return result


class RepeatTimer(threading.Timer):
    def run(self):
        while not self.finished.wait(self.interval):
            self.function(*self.args, **self.kwargs)


class Size:
    @staticmethod
    def to_bytes(value) -> int:
        """
        Convert strings like '10K', '5MB', '2GiB'
        """

        if isinstance(value, (int, float)):
            value = str(value)
        value = value.strip()

        m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)", value)
        if not m:
            raise ValueError(f"Invalid size format: '{value}'")

        number, suffix = m.groups()
        if not suffix:
            raise ValueError(
                f"Size '{value}' is missing a unit suffix "
                "(e.g. 'B', 'KiB', 'MiB', 'GiB', 'KB', 'MB', 'GB')")

        number = float(number)
        suffix = suffix.upper()
        MULTIPLIERS = {
            "B":    1,
            "K":    1000,
            "KB":   1000,
            "M":    1000**2,
            "MB":   1000**2,
            "G":    1000**3,
            "GB":   1000**3,
            "KIB":  1024,
            "MIB":  1024**2,
            "GIB":  1024**3,
        }

        if suffix not in MULTIPLIERS:
            raise ValueError(f"Unknown size suffix: '{suffix}'")
        return int(number * MULTIPLIERS[suffix])


class System():
    def kill(name, pid, timeout=3):
        import psutil

        pid = int(pid)
        tries = timeout
        if psutil.pid_exists(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        while tries > 0 and psutil.pid_exists(pid):
            time.sleep(1)
            tries = tries - 1
        if psutil.pid_exists(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        return psutil.pid_exists(pid)
