# ---------------------------------------------------------------------------
# MTDA Constants
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

from enum import Enum


class CHANNEL:
    EVENTS = b'EVT'
    CONSOLE_PREFIX = b'CON:'


def console_topic(name):
    """Topic the output of the name console is published on."""
    if isinstance(name, str):
        name = name.encode('utf-8')
    return CHANNEL.CONSOLE_PREFIX + name


class DEFAULTS:
    CTRL_PORT = 5556
    # time to wait for the devices of the drivers on start-up (s)
    DEVICE_WAIT_TIMEOUT = 30
    GRPC_WORKERS = 32
    LOCK_TIMEOUT = 30
    MAX_LOCK_TIMEOUT = 240
    POWER_TIMEOUT = 60
    SESSION_TIMEOUT = 5
    # interval of the detection of power changes made outside of MTDA (s)
    STATUS_INTERVAL = 30
    WWW_HOST = '127.0.0.1'
    WWW_PORT = 5000
    WWW_WORKERS = 10
    IMAGE_FILESIZE = 1024**3


class CONNECTION:
    ESTABLISHED = "ESTABLISHED"
    LOST = "LOST"
    RECONNECTING = "RECONNECTING"


class EVENTS:
    INTERVAL = 30
    CONNECTION = "CONNECTION"
    FIRMWARE = "FIRMWARE"
    POWER = "POWER"
    SESSION = "SESSION"
    STORAGE = "STORAGE"
    SYSTEM = "SYSTEM"
    TARGET = "TARGET"


class IMAGE(Enum):
    RAW = 0
    BZ2 = 1
    GZ = 2
    ZST = 3
    XZ = 4


class MDNS:
    TYPE = '_MTDA._tcp.local.'


class MOUSE:
    MAX_X = 32767
    MAX_Y = 32767


DEFAULT_INSTANCE = "primary"


class POWER:
    OFF = "OFF"
    ON = "ON"
    UNSURE = "???"
    LOCKED = "LOCKED"


class RPC:
    TIMEOUT = 2*60


class SSH:
    # OpenSSH client used for the tunnels to the agent
    COMMAND = 'ssh'
    # address the local end of the tunnels is bound to
    LOOPBACK = '127.0.0.1'
    # seconds given to ssh to set up a tunnel (covers password prompts)
    TIMEOUT = 60
    # seconds given to ssh to stop before it gets killed
    STOP_TIMEOUT = 5
    # attempts with another local port when the one picked was taken
    PORT_RETRIES = 3
    # seconds given to the agent to answer through a new tunnel (see
    # mtda.ssh.SshTunnel, without TLS)
    PROBE_TIMEOUT = 10


class STATE:
    # longest wait for an operation in progress on a resource (power,
    # outlet, storage) to end, below the timeout of the RPCs
    WAIT_TIMEOUT = 90


class SECURITY:
    BIND = '[::]'
    TRUST_PROXY_IDENTITY = False
    IDENTITY_HEADER = 'x-forwarded-tls-client-cert-info'
    # prefix of the names given by callers without a certificate identity
    # forwarded by the proxy (with trust_proxy_identity)
    UNVERIFIED_PREFIX = 'unverified:'
    TLS_ENABLED = False
    TLS_CA = None
    TLS_CERT = None
    TLS_KEY = None
    TLS_SERVER_NAME = None
    SERVER_TLS = False
    SERVER_CERT = None
    SERVER_KEY = None
    SERVER_CLIENT_CA = None
    SERVER_REQUIRE_CLIENT_CERT = True


class SESSION:
    MIN_TIMEOUT = 10
    # minimum seconds between two RUNNING events (see SessionManager)
    RUNNING_INTERVAL = EVENTS.INTERVAL
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    NONE = "NONE"
    RUNNING = "RUNNING"
    # the target lock was taken or released
    LOCKED = "LOCKED"
    UNLOCKED = "UNLOCKED"
    # session key of the clients that did not configure one: these
    # sessions are anonymous (see mtda.session_id.Session.hash_key)
    DEFAULT_KEY = "default"
    # key the agent gives to anonymous sessions
    ANONYMOUS = "anonymous"
    # trailing metadata of the PERMISSION_DENIED status of a call refused
    # because of the target lock (see mtda.access.LockDenied.metadata()):
    # its owner, remaining seconds (clients tell when it ends from their
    # own clock and time zone) and reason
    LOCK_OWNER = "mtda-lock-owner-bin"
    LOCK_REMAINING = "mtda-lock-remaining"
    LOCK_REASON = "mtda-lock-reason-bin"


class STORAGE:
    ON_HOST = "HOST"
    ON_TARGET = "TARGET"
    LOCKED = "LOCKED"
    UNLOCKED = "UNLOCKED"
    OPENED = "OPENED"
    RELEASED = "RELEASED"
    WRITING = "WRITING"
    CORRUPTED = "CORRUPTED"
    INITIALIZED = "INITIALIZED"
    UNKNOWN = "???"
    RETRY_INTERVAL = 0.5
    TIMEOUT = 30
    # longest wait for the holders of exports and copies to release them
    # (agent stopping, release of a storage)
    RELEASE_TIMEOUT = 60
    # seconds busy partitions mounted on the agent are retried before being
    # unmounted lazily
    BUSY_TIMEOUT = 10
    # runtime files (NBD sockets...)
    RUN_DIR = "/run/mtda"
    # name of the storage configured in [storage]
    DEFAULT = DEFAULT_INSTANCE


class LEASE:
    """Exclusive uses of a shared storage by a session (see
    mtda.services.storage)."""
    # an image is written to the storage
    WRITE = "write"
    # the storage is exported to a client (storage mount)
    EXPORT = "export"
    # partitions of the storage are mounted on the agent
    # (storage mount --on-agent)
    MOUNT = "mount"
    # files are copied from/to the storage
    COPY = "copy"
    # stages of the write of an image (stage of a WRITE lease, see
    # mtda.state.LeaseInfo): being written, written, failed
    WRITING = "writing"
    DONE = "done"
    FAILED = "failed"


def storage_suffix(name):
    """Suffix of the host resources (NBD socket, mount point, QMP
    socket...) of the name storage: none for the default storage."""
    return '' if name in (None, STORAGE.DEFAULT, 'primary', 'storage') else f'-{name}'


class USB:
    HID_KEYBOARD = "/dev/mtda-hid-keyboard"
    HID_MOUSE = "/dev/mtda-hid-mouse"


class VIDEO:
    SNAPSHOT_CHUNK_SIZE = 64*1024  # 64 KiB


class WRITER:
    HIGH_WATER_MARK = 16*1024**2
    RECV_RETRIES = 5
    RECV_TIMEOUT = 5
    SEND_BACKOFF_BASE = 0.1
    SEND_MAX_WAIT = 10
    READ_SIZE = 512*1024
    WRITE_SIZE = 512*1024
    NOTIFY_SECONDS = 1
