Usage
=====

Command line
------------

The MTDA client may be used from the command line using the ``mtda-cli``
command. A remote agent may be specified on the command line using the
``-r`` option or in the environment with the ``MTDA_REMOTE`` variable.
The remote may be alternatively specified in the ``[remote]`` section
of the local configuration file.

The agent tracks the activity of each client and the owner of the target
lock by session. Unless the
``MTDA_SESSION`` environment variable names it (``<name>#<key>``), the session
of the client is ``<user>@<host>#<key>``, where ``<key>`` is a session key used
for target lock authorization. The key is resolved according to the following
precedence:

1. The ``-k`` / ``--key`` command-line option
2. The ``MTDA_SESSION_KEY`` environment variable
3. The ``session-key`` setting in the ``[main]`` section of the configuration
4. The fallback string ``"default"``

A session without a key of its own (the key ``default``, an empty key or no
``#`` at all) is *anonymous*: it may use the target while it is not locked but
may never lock it (see `Target lock`_). The target lock is owned by the key:
sessions using the same key share it, whatever their names.

The agent never keeps nor publishes the keys: on receipt, it replaces the key
of each session by a hash keyed with a secret generated whenever the agent
starts. Sessions therefore appear as ``<name>#<hash>`` (16 hexadecimal digits)
or ``<name>#anonymous`` in events and debug messages, and the hash of a key
changes when the agent restarts (its sessions and target lock are not kept
across restarts anyway). Lock ownership is reported with the public identity
(``<name>``) only. Note that the session key is a shared secret for mutual
exclusion and cooperative locking between sessions, not an authentication
mechanism (for authentication, use TLS / reverse proxy client certificates, see
:ref:`hardening`; with ``trust_proxy_identity``, ``<name>`` is the identity of
the client certificate and the key is still hashed).

.. note::
   Jobs run in parallel by the same user on the same machine (e.g. CI jobs of
   a runner) share a session, and therefore the target lock, unless each of
   them sets its own session key (e.g. ``MTDA_SESSION_KEY=ci-$CI_JOB_ID``) or
   ``MTDA_SESSION`` (e.g. ``MTDA_SESSION=ci-$CI_JOB_ID#<key>``; a value
   without ``#<key>`` is anonymous and may not lock the target).

Command syntax
~~~~~~~~~~~~~~

The MTDA CLI follows a structured noun and verb hierarchy::

    mtda-cli [-r HOST] [-c CONFIG] [-k KEY] [--json] [--ssh[=HOST]] [--debug[=LEVEL]] [-V] <noun> <verb> [arguments] [options]
    mtda-cli                      # no command -> console interactive

Invoking ``mtda-cli`` without any command or options enters interactive mode on
the default console (equivalent to ``mtda-cli console interactive``).

Every command group (<noun>) requires a verb; invoking a group alone prints its
help. Options specific to an instance (such as ``-n`` / ``--name`` for consoles,
storages, and power outlets) always come after the verb.

Global options:

* ``-r``, ``--remote HOST``:
    Address of the remote agent: ``host``, ``host:port``,
    ``mtda://host[:port]``, or ``mtdas://host[:port]`` to connect over TLS
    (see :ref:`hardening`). Overrides the ``MTDA_REMOTE`` environment variable
    and the configuration file.
* ``-c``, ``--config CONFIG``:
    Path to an alternative client configuration file to load instead of default
    locations.
* ``-k``, ``--key KEY``:
    Session key for target lock authorization (required to lock the target,
    see `Target lock`_).
* ``--json``:
    Print the result as JSON (see `JSON output`_).
* ``--ssh[=HOST]``:
    *Experimental.* Connect to the agent through an SSH tunnel to ``HOST``
    (see `SSH tunnel`_). Without ``HOST``, the ``ssh-host`` setting of the
    ``[remote]`` section of the configuration is used.
* ``--debug[=LEVEL]``:
    Print what the client does to stderr (see `Debug messages`_): ``LEVEL``
    ``1`` (the default), ``2`` for details or ``0`` for nothing.
* ``-V``, ``--version``:
    Show version information and exit.

Environment variables
^^^^^^^^^^^^^^^^^^^^^

The following variables set what the global options set when these are not
given (the options take precedence):

* ``MTDA_CONFIG``: configuration file to read instead of the default ones
  (``-c``), see :ref:`config`.
* ``MTDA_REMOTE``: agent to connect to (``-r``), overriding the ``host`` (and
  ``control``) settings of ``[remote]``.
* ``MTDA_SESSION_KEY``: session key (``-k``), overriding the ``session-key``
  setting of ``[main]``.
* ``MTDA_SSH``: SSH host to tunnel through (``--ssh``, experimental).
* ``MTDA_DEBUG``: debug level (``--debug``).

``MTDA_SESSION`` names the session of the client (``<name>#<key>``, see
above): it takes precedence over the session key.

Debug messages
^^^^^^^^^^^^^^

``mtda-cli`` only prints the warnings and errors of the client to stderr unless
asked for more with ``--debug`` (or ``MTDA_DEBUG``):

* ``1`` (``--debug``): what the client does, such as the SSH tunnel it opened
  or the agent it found with Zeroconf.
* ``2`` (``--debug=2``): details, such as the configuration files read, the
  ``ssh`` commands and the output of ``ssh``.

The level must be attached to the option with ``=``: ``mtda-cli --debug target
on`` runs ``target on`` at level 1. The ``debug`` setting of ``[main]`` only
applies to the agent. Commands serving data in the background (see `SSH
tunnel`_) write these messages to their log file.

Python programs using ``mtda.client.Client`` get these messages with the
standard ``logging`` module (``mtda.*`` loggers).

SSH tunnel
^^^^^^^^^^

.. note::

   ``--ssh`` is experimental: its behavior and options may still change, and
   SSH setups not covered below may not work yet. Please report the ones that
   do not.

When the gRPC port of the agent may not be reached directly (e.g. it only
listens on the loopback interface of the MTDA host or is behind a firewall),
``mtda-cli`` may connect to it through an SSH tunnel with ``--ssh``. The tunnel
is set up by the OpenSSH client (``ssh``, package ``openssh-client``) run by
``mtda-cli``: the login settings of ``~/.ssh/config`` (aliases, ``User``,
``IdentityFile``, ``ProxyJump``...), ``ssh-agent`` and password or passphrase
prompts are supported as with ``ssh``. No change of ``~/.ssh/config`` is
needed. The tunnel is closed when ``mtda-cli`` exits::

    # tunnel through lab1 to the agent running on lab1
    $ mtda-cli --ssh=lab1 target on

    # tunnel through the ssh-host setting of [remote]
    $ mtda-cli --ssh console interactive

``HOST`` uses the ssh syntax (``[user@]hostname`` or an alias of
``~/.ssh/config``) and must be attached to the option with ``=``:
``mtda-cli --ssh target on`` tunnels through the ``ssh-host`` setting and runs
``target on``. Without ``--ssh``, the ``MTDA_SSH`` environment variable may
name the SSH host (``MTDA_SSH=lab1 mtda-cli target on``).

The agent is reached from the SSH host: its address (``-r``, ``MTDA_REMOTE``
or the ``host`` and ``control`` settings of ``[remote]``) is resolved by the
SSH host, ``localhost`` (the default) being the agent running on the SSH host.
For instance, to reach an agent of the lab network through a gateway::

    $ mtda-cli --ssh=user@gateway -r board1.lab:5556 target status

With ``mtdas://`` (TLS), the certificate of the agent is checked against its
host name (or the ``tls_server_name`` setting), not the local end of the
tunnel.

The tunnel is set up in two steps, so that nothing but the login settings of
the SSH configuration is used:

1. ``ssh -f -N`` connects to the host with all the forwards of its
   configuration cleared (``ClearAllForwardings``) and without remote
   command, terminal or local command. It returns once connected:
   ``mtda-cli`` fails with the error of ``ssh`` when the connection cannot be
   established (e.g. unknown or unreachable host, authentication refused).
2. ``ssh -O forward``, sent to that connection through a control socket of
   its own, forwards a UNIX socket to the agent. It does not read the SSH
   configuration (``-F /dev/null``).

Both sockets are in a private temporary directory: no local TCP port is used,
so the ``LocalForward``, ``RemoteForward`` and ``DynamicForward`` settings of
the host, ports taken by other programs or another ``ssh`` you keep running to
the same host do not matter, and connection sharing set up in
``~/.ssh/config`` (``ControlMaster`` / ``ControlPath``) is not used. Each
``mtda-cli`` command opens a connection of its own: use keys with
``ssh-agent`` to avoid being asked for a password each time. With
``--debug=2``, the ``ssh`` commands and their output are shown (see `Debug
messages`_); run ``ssh`` yourself to debug the SSH connection.

To use a forward of your own instead (e.g. a ``LocalForward`` of an ``ssh``
you keep running), connect to its local port without ``--ssh``
(``mtda-cli -r localhost:15556 ...``).

Commands serving data in the background (``storage mount``, ``storage
connect``, ``video view`` and ``video proxy``, unless run with
``--foreground``) open a tunnel of their own, from a process without
terminal: SSH must authenticate without prompting (keys without passphrase,
``ssh-agent`` or ``SSH_ASKPASS``). Their mounts, logs and state are named
after the SSH host (e.g. ``/media/mtda/lab1/<storage>``) rather than
``localhost``. Under ``sudo``, ``ssh`` runs as the invoking user
(``$SUDO_USER``) with their home directory and ``~/.ssh``; their ``ssh-agent``
may only be used if ``sudo`` keeps the ``SSH_AUTH_SOCK`` variable (``sudo -E``
or ``env_keep``)::

    $ sudo --preserve-env=SSH_AUTH_SOCK mtda-cli --ssh=lab1 storage mount

Target commands
~~~~~~~~~~~~~~~

The ``target`` command powers the target device ON or OFF (with the power of
its machine: a ``qemu`` or ``docker`` machine switches it itself, a physical
device is powered by its board power outlets, see the ``[power.<name>]``
sections of the configuration)::

    # Turn the target on
    $ mtda-cli target on

    # Use the target...

    # Turn the target off
    $ mtda-cli target off

Both commands will fail and return a non-zero status when the target could not
be switched (a physical device without board power outlets is assumed to be on:
it may not be powered on by MTDA). A power on that fails at any step (e.g. a
power outlet that could not be switched) powers the device off again.

Use the ``reset`` command to power-cycle the device::

    $ mtda-cli target reset

The power state may also be toggled with ``toggle``::

    $ mtda-cli target toggle

Uptime may be printed with the ``uptime`` command::

    $ mtda-cli target uptime
    16 minutes 33 seconds

This is the elapsed time since the device was powered and does not account for
soft resets triggered from the Operating System or hardware watchdog.

``target status`` prints the power status of the device (``ON``, ``OFF``, or
``???``). If the target is currently locked, the lock owner, remaining lock
time, and optional reason are also shown::

    $ mtda-cli target status
    ON

For QEMU machines, ``target firmware`` queries or switches the boot firmware
mode between ``efi`` and ``legacy``::

    $ mtda-cli target firmware
    efi
    $ mtda-cli target firmware legacy

Target lock
^^^^^^^^^^^

Exclusive access to the target is acquired with the target lock, owned by the
session key. When the target is locked, all operations from sessions with a
different session key are rejected at the server boundary with
``PERMISSION_DENIED: target is locked by <name> (<n> minutes remaining)``. The
agent also sends the owner, the remaining seconds and the reason of the lock in
the trailing metadata of the status (``mtda-lock-owner-bin``,
``mtda-lock-remaining``, ``mtda-lock-reason-bin``): ``mtda-cli`` and the web UI
tell when the lock ends in their own time zone. Read-only queries of the agent
and of the recorded status of the
target, its power outlets and storages (e.g. ``target locked``,
``target status``, ``agent status``, ``storage status``) and
``target unlock`` (which fails unless the key owns the lock) are permitted to
every key; the console, video and storage contents are not::

    $ mtda-cli -k other-key target locked
    locked by user@mtda until 2026-11-24 18:53:58 (30 minutes remaining, reason: debugging kernel crash)

Locking requires a session key (see `Command line`_): anonymous sessions are
refused, with or without ``--force``::

    $ mtda-cli target lock
    a session key is required to lock the target
    set a session key with -k, $MTDA_SESSION_KEY or the session-key setting of [main]

The lock is also refused while sessions of other keys (anonymous sessions
included) are using the target, i.e. sent a request within the ``session``
timeout (see the ``[timeouts]`` section of the configuration). A client mount
of a shared storage (``storage mount``, ``storage connect``) keeps its session
active while it is mounted. Merely receiving events (e.g. an idle
``mtda-cli`` console or web UI) or a video stream does not count. The refusal
lists the sessions in use and why::

    $ mtda-cli -k my-secret-key target lock
    target in use by bob@pc2 (active 40s ago), web@10.0.0.5 (active 2s ago); force the lock to take it over
    lock with 'mtda-cli target lock --force' to end their calls and streams

``target lock -f`` / ``--force`` locks the target anyway: the calls and streams
of the other keys are then ended, their client mounts of shared storages
included (see `Storage commands`_).
``--force`` never takes over a
lock held by another key, and renewing one's own lock never requires it. The
lock button of the web UI asks for a confirmation before locking with force.
The web UI behavior while the target is locked by another key is described in
`Target lock in the web UI`_.

.. code-block:: bash

    # Lock the target for this session (default 30 minutes)
    $ mtda-cli -k my-secret-key target lock

    # Lock with a custom duration (1 to 240 minutes) and optional reason
    $ mtda-cli -k my-secret-key target lock -d 60 -r "debugging kernel crash"

    # Lock even though other sessions are using the target (ends their use)
    $ mtda-cli -k my-secret-key target lock --force

    # Check whether the target is locked and by whom
    $ mtda-cli -k my-secret-key target locked
    locked by this session (user@mtda) until 2026-11-24 18:53:58 (30 minutes remaining, reason: debugging kernel crash)

    # Unlock the target
    $ mtda-cli -k my-secret-key target unlock

The target lock uses a fixed deadline: client activity does not extend it.
Re-locking the target with the same key before the deadline expires re-arms the
deadline (whether or not other keys are using the target). If the target is
already locked by another key, ``target lock`` fails with an error detailing
the owner and remaining time, with or without ``--force``. Only the owner key
may explicitly unlock the target before the deadline expires. The lock is
released when its deadline expires or when it is unlocked, not when its owner
goes idle.

While the target is locked, it is not powered off when no session is active
(see the ``power`` timeout of the ``[timeouts]`` section): the idle power-off
countdown restarts with the full ``power`` timeout once the lock ends (if no
session is active by then), so a locked target may run unattended.

Agent commands
~~~~~~~~~~~~~~

The ``agent`` command group inspects the state and configuration of the MTDA
agent.

``agent discover`` lists the agents announcing themselves on the local network
(ZeroConf), waiting ``-t``/``--timeout`` seconds for them (2 by default). It
does not connect to an agent::

    $ mtda-cli agent discover
    NAME       ADDRESS        PORT
    pi4-bench  192.168.1.105  5556
    qemu-test  192.168.1.140  5556

The listed names may be passed to ``-r``/``--remote``.

``agent status`` prints the drivers of the agent along with their state
(power status, storage location...)::

    $ mtda-cli agent status
    COMPONENT   DRIVER    STATE
    power.psu1  shellcmd  ON
    console     usbf      -
    storage     usbf      TARGET
    network     usbf      -

With ``-s``/``--system``, ``agent status`` prints the system information of
the agent host instead of its drivers: host name, machine ID, operating system
(from ``/etc/os-release``), kernel, version of MTDA, uptime of the host and of
the agent, and the network interfaces with their MAC address and their IPv4
and IPv6 addresses (loopback and IPv6 link-local addresses are not listed)::

    $ mtda-cli agent status --system
    hostname     : mtda-home
    machine-id   : 3f2a9c0d5e6b4a1f8c7d2e3b4a5f6c7d
    os           : Debian GNU/Linux 13 (trixie) 13.2
    variant      : mtda-image 1.2
    build        : 20261120
    kernel       : 6.12.25-v8 (aarch64)
    mtda         : 0.42.0
    uptime       : 2 days 3 hours 4 minutes 5 seconds
    agent uptime : 3 hours 2 minutes 1 seconds
    interfaces   : eth0  dc:a6:32:01:02:03  192.168.1.10/24, 2001:db8::5/64
                   usb0  02:00:00:00:00:01  192.168.7.1/24

Values the agent could not read are printed as ``-``; the ``variant`` and
``build`` lines are only printed if ``/etc/os-release`` defines them.

``agent config`` prints the merged configuration of the remote agent, preceded
by a header naming the configuration files that were read (use ``-s`` or
``--skip-header`` to omit this header)::

    $ mtda-cli agent config
    # mtda configuration of the agent rpi4-1:5556
    # files from default locations, later ones take precedence:
    #   not read mtda.ini
    #   read     /etc/mtda/config
    #   read     /etc/mtda/config.d/10-www.conf
    #   not read /root/.mtda/config
    #
    [main]
    debug = 2
    ...

The files are named as the agent looked for them (relative paths being relative
to its working directory). Values are not redacted: any client allowed to talk
to the agent may read its configuration.

Power commands
~~~~~~~~~~~~~~

Power outlets (see the ``[power.<name>]`` sections of the configuration),
e.g. the power supplies of the device, a debug probe or a USB hub, are
switched on and off with the device unless configured otherwise (``follow =
no``). The ``power`` command switches an outlet on its own, whatever the power
of the device, e.g. to test the outage of one of its redundant power
supplies.

Verbs controlling an outlet require the ``-n`` (or ``--name``) option following
the verb::

    $ mtda-cli power on -n probe
    $ mtda-cli power status -n probe
    ON
    $ mtda-cli power toggle -n probe
    ON -> OFF
    $ mtda-cli power off -n psu2

``power list`` lists the outlets, whether they follow the device and their
status::

    $ mtda-cli power list
    NAME   DRIVER    FOLLOW  STATUS
    psu1   gpio      yes     ON
    psu2   gpio      yes     OFF
    probe  usbrelay  no      OFF

The power status of the device is derived from the outlets following it
(``follow = yes``) when they are switched on their own or changed outside
of MTDA (detected within 30 seconds): it is ``UNSURE`` if any of them is
``UNSURE``, otherwise on as long as any of them is on (e.g. ``psu2`` switched
off above while ``psu1`` keeps the device on), off once all of them are off.

Console commands
~~~~~~~~~~~~~~~~

Most MTDA setups will have a console setup to communicate with the target
device. In most cases, this console is simply a serial console either via
RS232 or via USB. Commands (such as boot-loader commands or shell commands)
may be sent using ``console send``::

    $ mtda-cli console send "run boot_usb\n"

You may then check how many lines are in the console buffer::

    $ mtda-cli console lines
    14

You may extract the first line from the ring buffer with the ``console head``
command::

    $ mtda-cli console head
    U-Boot 2015.07 (Jan 08 2017 - 16:25:06 +0100)

or extract the last line with ``console tail`` (which also clears the buffer)::

    $ mtda-cli console tail

or get everything queued in the buffer with ``console flush`` (pass ``-c`` or
``--clear`` to discard buffer contents after flushing)::

    $ mtda-cli console flush
    U-Boot 2015.07 (Jan 08 2017 - 16:25:06 +0100)
    ...
    U-Boot>

Buffer contents may also be dumped without removing them using ``console dump``
(or cleared afterwards with ``-c``)::

    $ mtda-cli console dump

Data in the ring buffer may also be discarded with ``console clear``::

    $ mtda-cli console clear

Wait for a given string on the console, with an optional timeout using ``-t``
(or ``--timeout``)::

    $ mtda-cli console wait "login:" -t 60

Execute a command and wait for the target prompt using ``console run``, or
configure/print the target shell prompt with ``console prompt``::

    $ mtda-cli console run "uname -a"
    $ mtda-cli console prompt "# "

Open the raw console stream for scripting with ``console raw``::

    $ mtda-cli console raw

Devices may have several consoles (see the ``[console.<name>]`` sections of
the configuration), e.g. a second serial port used by the boot loader. The
commands above use the default console; select another console by specifying
``-n`` (or ``--name``) after the verb::

    $ mtda-cli console send -n monitor "run boot_usb\n"
    $ mtda-cli console wait -n monitor "Hit any key" -t 30

List the consoles of the device (the default console is marked with ``*``)::

    $ mtda-cli console list
    * default  serial
      monitor  serial

Storage commands
~~~~~~~~~~~~~~~~

A shared storage device may be controlled with the ``storage`` command in
supported setups (e.g. using special hardware such as the SDMux or when
sharing a media attached to the MTDA host using USB Function). In most
configurations, the target device must be OFF when swapping the shared
device between the ``HOST`` (i.e. the system running the MTDA daemon) and
the ``TARGET`` device (see the ``hotplug`` setting of the ``[storage.<name>]``
sections). Unless configured otherwise (``follow = no``), a shared device is
attached to the ``TARGET`` automatically when the target is powered on and
switched back to the ``HOST`` when it is powered off. To attach the shared
storage to the host, use::

    $ mtda-cli storage host

It is then possible to "burn" disk images using the ``storage write``
command::

    $ mtda-cli storage write console-image.wic.bz2

Images may also be downloaded from a S3 bucket::

    $ export AWS_ACCESS_KEY_ID=my-access-key
    $ export AWS_SECRET_ACCESS_KEY=my-secret-access-key
    $ mtda-cli storage write s3://example.org/console-image.wic.zst

It should be noted that MTDA supports ``.gz``, ``.bz2``, ``.zst`` and
raw images.

Interrupting ``storage write`` (e.g. with ``Ctrl-C``) aborts the write: the
storage may be written again at once, the image written so far is reported as
corrupted.

The format, partitions and file systems of the shared storage (attached to
the host) are printed by the ``storage info`` command::

    $ mtda-cli storage info
    Format     : qcow2
    Size       : 8.00 GiB
    Partitions : gpt
      p1       256 MiB  vfat     BOOT
      p2      7.75 GiB  ext4     root

The shared storage may be mounted on the machine running ``mtda-cli`` with the
``storage mount`` command (the shared storage is attached to the host if
needed)::

    $ sudo mtda-cli storage mount        # mount all its file systems
    storage 'default' of agent attached to /dev/nbd0
    mounted on /media/mtda/agent/storage/p1
    mounted on /media/mtda/agent/storage/p2
    $ sudo mtda-cli storage mount p2 /mnt  # mount the 2nd partition on /mnt
    $ sudo mtda-cli storage mount --ro p1  # read-only

The agent exports the shared storage with ``qemu-nbd`` and the client
connects it to a local NBD device with ``nbd-client``: the NBD traffic is
tunneled through the gRPC connection to the agent (and its TLS settings), no
other port of the agent is used. Local mounts are only supported on Linux,
require ``sudo`` (``mtda-cli`` loads the ``nbd`` kernel module, connects the
NBD device and mounts its partitions) and the ``nbd-client`` package. The
mount is served by a background process (``--foreground`` serves it from the
command until it is interrupted with ``Ctrl-C``). Without file system to
mount, the NBD device is still connected and may be used as a block device.
It may only be connected once: ``nbd-client`` may not reconnect to the local
socket of the mount. A mount whose process did not stop properly is cleaned
up when the storage is mounted again.

Partitions may also be mounted on the MTDA host with ``--on-agent``. They are
mounted below ``/media/mtda/storage`` (``p<N>`` for partition ``N``)::

    $ mtda-cli storage mount --on-agent p1
    /media/mtda/storage/p1

The ``storage umount`` command unmounts the local mount of the shared storage
(``--force`` kills the local mount process if it does not stop, e.g. because
the storage is busy). Without local mount, it unmounts the partitions mounted
on the MTDA host (``--on-agent``), for all the sessions::

    $ sudo mtda-cli storage umount

The shared storage may also be connected to a local NBD device without
mounting its file systems with ``storage connect`` and released with
``storage disconnect``. With ``--user [USER]`` (``$SUDO_USER`` if omitted),
ownership of the ``/dev/nbd<X>`` device and its partitions is given to that
user until it is disconnected (note that ``udev`` may reset the ownership if
the partition table is modified while connected)::

    $ sudo mtda-cli storage connect --user
    storage 'default' of agent connected to /dev/nbd0
      /dev/nbd0p1      256 MiB  vfat     BOOT
      /dev/nbd0p2     7.75 GiB  ext4     root
    $ dd if=/dev/nbd0p1 of=boot.img bs=1M
    $ sudo mtda-cli storage disconnect

MTDA does not arbitrate the use of a shared storage between sessions (see
:doc:`config`): other sessions may write, mount, swap or unmount it while it is
mounted, at their own risk. Use the target lock (see `Target lock`_) for
exclusive access: locking the target ends the calls of the other session
keys, their client mounts included (the mount process reports ``connection
to the agent lost`` and unmounts the storage: what it did not write back yet
is lost). Unless it may be hotplugged, the shared storage may only be used
while the target is off::

    $ mtda-cli target on
    $ sudo mtda-cli storage mount
    shared storage cannot be used while the target is on

Powering such a target on unmounts the partitions mounted on the MTDA host
and breaks the client mounts: unmount the storage first. Powering the target
off does not affect mounts of a storage attached to the host (e.g. a
hotplugged storage mounted by a client, the target does not see it); a
storage following the target is switched back to the host then. The agent also unmounts
the storage before it stops, client mounts then lose their connection to the
agent. File systems that are busy (e.g. a shell in a mount point) are retried
for a few seconds before being unmounted lazily: what is written to them
afterwards is lost (a warning names them).

Single files may be copied to, from and between shared storages with the
``storage copy`` command (``sudo`` is not needed): files of a storage are given
as ``[<storage>]:[p<N>:]<path>``, the default storage (or the one selected with
``-n``) being used when no storage is given and ``p<N>:`` being omitted for
storages without partition table::

    # Copy the kernel image to the 1st partition of the default storage
    $ mtda-cli storage copy vmlinuz :p1:/boot/vmlinuz

    # Fetch a file from the 2nd partition of the "data" storage
    $ mtda-cli storage copy data:p2:/etc/fstab .

    # Copy a file between storages
    $ mtda-cli storage copy data:p2:/etc/fstab :p2:/etc/fstab

    # Copy a file to a storage without partition table
    $ mtda-cli storage copy rawfile :/rawfile

Local files with colons may be given as ``./a:b``. Files are copied into the
destination if it is a directory, directories may not be copied. Files are
written to a temporary file replacing them once complete: a failed or
interrupted copy leaves the file unchanged (the file system needs room for
both meanwhile). A file overwritten on a storage keeps its owner, group and
permissions (not its hard links, extended attributes or security labels) while
new files are owned by ``root:root`` with mode ``0644``: ``--owner``,
``--group`` (names, from the ``/etc/passwd`` and ``/etc/group`` files of the
partition if it has them, or ids) and ``--perms`` (octal mode) set them::

    $ mtda-cli storage copy --owner 1000 --perms 0755 tool :p2:/usr/bin/tool

The shared storage is attached to the host if needed and its partitions are
mounted on the MTDA host while the file is copied (unless they are mounted with
``storage mount --on-agent``: the file is then copied in that mount). Files are read from a read-only
device, unless its file system needs recovery (e.g. a journal to replay after
the target was powered off without shutting down): the recovery then changes
the storage although the file system is mounted read-only.

The shared device may be swapped to the ``TARGET`` device with the
``storage target`` command (this is done automatically when powering the
target on unless the shared device is configured with ``follow = no``). Swapping the storage
while it is mounted, written or files are copied breaks these operations::

    $ mtda-cli storage target

When using the `usbf` storage driver, a Copy-on-Write device may be
configured to receive all changes. When the storage is returned to
the host, changes may be either committed or reverted using the
`commit` or `rollback`::

    $ mtda-cli storage host
    $ mtda-cli storage commit # or rollback

Devices may have several shared storages (see the ``[storage.<name>]``
sections of the configuration), e.g. the SD card the target boots from and a
USB drive holding data. The commands above use the default storage; select
another storage by specifying ``-n`` (or ``--name``) after the verb::

    $ mtda-cli storage host -n data
    $ mtda-cli storage write -n data data.img

Each storage is swapped, written and mounted on its own. The configured
storages are listed with ``storage list`` (the default one is marked with
``*``), with whether they may be used while the target is on (``HOTPLUG``) and
follow its power (``FOLLOW``)::

    $ mtda-cli storage list
      NAME     DRIVER  HOTPLUG  FOLLOW  ATTACHED  SIZE      PARTITIONS
    * default  usbf    no       yes     host      8.00 GiB  2 (p1: 256 MiB, p2: 7.75 GiB)
      data     usbf    yes      no      target    -         -

Video commands
~~~~~~~~~~~~~~

The video of the target is relayed over the connection to the agent (no
other port of the agent is used) to VNC viewers connecting to a local port.
The keyboard and mouse input of the viewer is sent to the target (it is
ignored while the target is locked by another session).

.. code-block:: bash

    # show the video in the VNC viewer ([ui] viewer setting, defaults to
    # /usr/bin/vncviewer): the command returns once the viewer started, the
    # video is served until it exits
    $ mtda-cli video view

    # serve the video on a local port (printed) for other viewers, until
    # stopped (--foreground to serve it from the command)
    $ mtda-cli video proxy --start
    127.0.0.1:39087
    $ vncviewer 127.0.0.1::39087
    $ mtda-cli video proxy --stop

    # capture a single frame
    $ mtda-cli video snapshot -o frame.jpg

Input commands
~~~~~~~~~~~~~~

The ``input`` command group generates keyboard and mouse events for the target device.

Keystrokes are sent with ``input key STRING``. Special characters and keys
are supported and need to be enclosed between ``<`` and ``>``.

For instance: ``mtda-cli input key "<down><enter>hello world<enter>"``

Modifier combinations are supported by joining modifiers and a key with ``-`` inside
angle brackets. Supported modifiers are ``ctrl``, ``shift``, ``alt`` and ``meta``.
Multiple modifiers may be combined.

For instance::

    # Ctrl+C (interrupt)
    $ mtda-cli input key "<ctrl-c>"

    # Alt+F4 (close window)
    $ mtda-cli input key "<alt-f4>"

    # Ctrl+Alt+Delete
    $ mtda-cli input key "<ctrl-alt-delete>"

    # Ctrl+Shift+T (new terminal tab)
    $ mtda-cli input key "<ctrl-shift-t>"

    # Ctrl+Z (suspend)
    $ mtda-cli input key "<ctrl-z>"

.. list-table:: Special Keys
   :widths: 20 80
   :header-rows: 1

   * - Supported Special Keys
     - String
   * - Backspace
     - <backspace>
   * - Caps Lock
     - <capslock>
   * - Enter
     - <enter>
   * - Tab
     - <tab>
   * - Escape
     - <esc>
   * - F1
     - <f1>
   * - F2
     - <f2>
   * - F3
     - <f3>
   * - F4
     - <f4>
   * - F5
     - <f5>
   * - F6
     - <f6>
   * - F7
     - <f7>
   * - F8
     - <f8>
   * - F9
     - <f9>
   * - F10
     - <f10>
   * - F11
     - <f11>
   * - F12
     - <f12>
   * - Left
     - <left>
   * - Right
     - <right>
   * - Up
     - <up>
   * - Down
     - <down>

.. list-table:: Modifier Key Combinations
   :widths: 30 70
   :header-rows: 1

   * - Example
     - Description
   * - <ctrl-c>
     - Ctrl + C
   * - <ctrl-z>
     - Ctrl + Z
   * - <alt-f4>
     - Alt + F4
   * - <ctrl-alt-delete>
     - Ctrl + Alt + Delete
   * - <ctrl-shift-t>
     - Ctrl + Shift + T
   * - <shift-tab>
     - Shift + Tab (reverse focus)
   * - <meta-l>
     - Meta (Super/Windows key) + L

Mouse events are sent with ``input mouse X Y BUTTONS``. ``X`` and ``Y`` specify
the pointer coordinates as percentages, and ``BUTTONS`` specifies the pressed
buttons bitmask (e.g. ``0`` for none, ``1`` for left button, ``2`` for right button)::

    # Move cursor to center (50%, 50%) without buttons
    $ mtda-cli input mouse 50 50 0

    # Left-click at 10%, 20%
    $ mtda-cli input mouse 10 20 1

Environment commands
~~~~~~~~~~~~~~~~~~~~

The ``env`` command group reads and writes persistent environment variables on the
MTDA agent.

``env get`` prints the value of a variable::

    $ mtda-cli env get boot-from-usb
    1

``env set`` sets the value of a variable (or clears it if VALUE is omitted)::

    $ mtda-cli env set boot-from-usb 1

JSON output
~~~~~~~~~~~

Commands printing lists or status print their result as JSON with the global
``--json`` option (given before the command), e.g. for scripts::

    $ mtda-cli --json power list
    [
      {
        "name": "psu1",
        "driver": "gpio",
        "follow": true,
        "status": "ON"
      }
    ]
    $ mtda-cli --json storage list | jq -r '.[] | select(.default) | .name'
    default

The JSON output holds the same data as the text output, without formatting:
sizes are in bytes, durations in seconds and fields without value are
``null``. Errors and other messages are still printed to stderr (the exit
status is unchanged). The other commands, e.g. those printing raw data such as
``console dump`` or ``video snapshot``, reject ``--json`` with a usage error
(exit status 2), as does ``mtda-cli --json`` without a command.

The following commands support ``--json``, their fields are stable:

.. list-table::
   :widths: 25 75
   :header-rows: 1

   * - Command
     - JSON output
   * - ``agent discover``
     - List of agents found on the network: ``name``, ``address`` (IPv4
       address, ``null`` if unknown), ``port`` (control port).
   * - ``agent status``
     - List of components: ``component`` (name as in the configuration, e.g.
       ``power.psu1``), ``kind``, ``name``, ``driver``, ``state``.
   * - ``agent status --system``
     - System information of the agent host: ``hostname``, ``machine_id``,
       ``os_release`` (object of the ``/etc/os-release`` keys ``NAME``,
       ``VERSION_ID``, ``VERSION_CODENAME``, ``DEBIAN_VERSION_FULL``,
       ``BUILD_ID``, ``VARIANT``, ``VARIANT_VERSION`` that are defined),
       ``kernel``, ``arch``, ``version`` (of MTDA), ``uptime`` and
       ``agent_uptime`` (seconds), ``interfaces`` (list of ``name``, ``mac``,
       ``addresses`` with prefix length).
   * - ``console list``
     - List of consoles: ``name``, ``driver``, ``default`` (boolean).
   * - ``power list``
     - List of power outlets: ``name``, ``driver``, ``follow`` (boolean,
       whether the outlet is switched with the target), ``status``.
   * - ``storage info``
     - Layout of the storage: ``format``, ``size``, ``table`` (partition
       table, e.g. ``gpt``), ``fstype`` and ``label`` (file system of a
       storage without partition table), ``partitions`` (list of
       ``number``, ``size``, ``fstype``, ``label``).
   * - ``storage list``
     - List of storages: ``name``, ``driver``, ``default`` (boolean),
       ``hotplug`` (boolean, whether the storage may be used while the target
       is on), ``follow`` (boolean, whether the storage is attached to the
       target with its power), ``attached`` (``host``, ``target`` or ``unknown``), ``layout`` (as
       printed by ``storage info`` if the storage is attached to the host,
       ``null`` otherwise).
   * - ``target locked``
     - ``locked`` (boolean), ``owner``, ``remaining`` (seconds), ``reason``,
       ``this_session`` (boolean, whether the lock is held by the session key
       of this client, whatever the name of the owner).
   * - ``target status``
     - ``status`` (``ON``, ``OFF``...), ``locked``, ``owner``,
       ``remaining``, ``reason`` (as for ``target locked``).
   * - ``target uptime``
     - ``uptime`` (seconds).

Shell completion
~~~~~~~~~~~~~~~~

The ``mtda-cli`` command line client supports tab completion for Bash,
Zsh, and Fish shells. Shell completion is static: commands, options, choice
values, and file paths are completed; dynamic names (such as consoles,
storages, or power outlets) are not queried from the agent.

When installed via Debian packages, the ``mtda-client`` package automatically installs
shell completion scripts into the standard locations:

* Bash: ``/usr/share/bash-completion/completions/mtda-cli``
* Zsh: ``/usr/share/zsh/vendor-completions/_mtda-cli``
* Fish: ``/usr/share/fish/vendor_completions.d/mtda-cli.fish``

For manual setup, the ``completion`` command outputs the shell completion script
for the specified shell::

    $ mtda-cli completion bash|zsh|fish

To enable shell completion manually:

* **Bash**: add the following to ``~/.bashrc``::

      source <(mtda-cli completion bash)

* **Zsh**: save the completion script into a directory in your ``fpath`` (e.g. ``~/.zfunc``)::

      $ mtda-cli completion zsh > ~/.zfunc/_mtda-cli

  and ensure the directory is added to ``fpath`` in ``~/.zshrc`` before initializing completion::

      fpath=(~/.zfunc $fpath)
      autoload -Uz compinit && compinit

* **Fish**: save the completion script in your Fish completions directory::

      $ mtda-cli completion fish > ~/.config/fish/completions/mtda-cli.fish

.. _events:

Events
~~~~~~

The agent publishes events to its subscribers (``mtda-cli`` consoles, the web
UI, ``mtda.pytest``...) as text: ``<kind> <details>``. The events describing
the state of the agent are published by the part of the agent that made the
change, once it was made and only if the value changed:

* ``TARGET <status>``: the power of the target changed (``ON``, ``OFF`` or
  ``???``).
* ``FIRMWARE <mode>``: the boot firmware of the target was switched (e.g.
  ``efi`` or ``legacy`` for QEMU machines); the initial firmware is not
  reported.
* ``POWER <name> <status>``: the power of the ``<name>`` outlet changed.
* ``STORAGE <name> HOST|TARGET``: the storage was attached to the host or to
  the target.
* ``STORAGE <name> OPENED <session>``: an image is about to be written,
  ``INITIALIZED`` or ``CORRUPTED [reason]`` (the write failed) the end of
  the write, sent once the storage was closed (``INITIALIZED``: the image
  was flushed to the medium).
* ``SESSION LOCKED|UNLOCKED <name>``: the target lock was taken or
  released (also when its deadline expired), ``<name>`` being the public
  identity of the owner (without its key).

The other events describe actions:

* ``STORAGE <name> WRITING <read> <total> <speed> <written>``: progress of
  the write of an image (the last one is sent before ``INITIALIZED`` or
  ``CORRUPTED``).
* ``SESSION ACTIVE|INACTIVE <session>``: a session appeared or was idle for
  the ``session`` timeout, ``SESSION RUNNING`` is sent periodically while
  sessions are active and ``SESSION NONE`` once the last one is gone.
  ``<session>`` is ``<name>#<hash>`` (16 hexadecimal digits) or
  ``<name>#anonymous``: the session key is never published (see
  `Command line`_).
* ``SYSTEM <load> [<used> <total>]``: load average and memory usage in
  bytes of the agent host (the memory usage is missing if it cannot be
  read).

Interactive
-----------

The MTDA client may be used as a terminal to interact directly with the
device under test.

Usage
~~~~~

Start ``mtda-cli`` without any commands. You may use a custom remote agent
using the ``-r`` (or ``--remote``) option::

    # use default remote (localhost or remote specified in the configuration)
    $ mtda-cli

    # or with a specific remote
    $ mtda-cli -r mtda-for-pi3.local

The interactive console starts on the default console. Use ``mtda-cli
console interactive -n <name>`` to start on another console. It is not
opened while the target is locked by another key: the owner must unlock it.

Key bindings
~~~~~~~~~~~~

The following key bindings may be used to control MTDA from the interactive console:

 * ``Ctrl-a`` + ``b``: paste console buffer to pastebin.com
 * ``Ctrl-a`` + ``c``: start/stop screen capture to "screen.cast"
 * ``Ctrl-a`` + ``i``: print target information (power status, shared storages, etc.)
 * ``Ctrl-a`` + ``l``: lock the target (forced: the calls of other sessions
   using the target are ended, with a warning naming them)
 * ``Ctrl-a`` + ``m``: switch to the next console
 * ``Ctrl-a`` + ``o``: toggle a power outlet on/off (with several outlets,
   choose one with ``1``-``9`` from the list shown, any other key cancels)
 * ``Ctrl-a`` + ``p``: toggle the target on/off (switches the outlets
   configured with ``follow``)
 * ``Ctrl-a`` + ``q``: quit
 * ``Ctrl-a`` + ``s``: swap a shared storage device between the host and
   target (the default storage, else the only one, else choose one as for
   ``o``)
 * ``Ctrl-a`` + ``t``: toggle display of timestamps on the current console
 * ``Ctrl-a`` + ``u``: unlock the target

Interactive Web UI
------------------

The MTDA Web UI may be used to interact directly with the device under test if the
[video] and [www] sections are configured in the Configuration settings file.

Connections
~~~~~~~~~~~

 * Connect HDMI Video Capture card to the MTDA agent's USB port.
 * Connect the other end of the capture card to the device under test display port.
 * Follow Video capture settings under the Configuration section of the document.

 .. image:: www-connections.png

Usage
~~~~~

 * Open a browser and enter the following URL to access the MTDA Web UI
     ``http://<MTDA-AGENT-IPC>:<PORT>``

   Where <PORT> is as configured in the [www] section of the configuration settings.
   Default is 5000.
 * The web UI shows a top bar and a grid of tiles, described below.

.. TODO: add a screenshot of the tiled web UI

Top bar
^^^^^^^

From left to right, the top bar shows:

 * the MTDA version, the state of the connection to the agent and the state of
   the video stream;
 * ``Layout``: one button per layout preset (see `Layout`_);
 * ``Hidden``: one button per hidden tile, click it to show the tile again;
 * the following buttons (their tooltips tell what they do):

    * power: shows whether the device under test is on and turns it on or off;
    * lock: shows the state of the target lock and shows the ``Power & lock``
      tile (see `Target lock in the web UI`_);
    * storage: shows whether the default storage is attached to the host or to
      the target and switches it (hidden when no storage is configured; a
      notice is shown instead while the target is locked by another key or the
      storage is being written or cannot be switched);
    * keyboard: opens a virtual keyboard to control the device under test;
    * API: opens the MTDA REST API documentation in a new browser tab.

Tiles
^^^^^

 * ``Video``: the video stream of the device under test. While this tile has
   the focus, the keys typed are sent to the device under test. The buttons
   ``1`` to ``8`` in its header switch the target to the matching tty
   (``Ctrl+Alt+F1`` to ``Ctrl+Alt+F8``).
 * one tile per console (e.g. ``Console`` and ``Monitor``): a terminal of the
   console; the button in the header clears it.
 * ``Power & lock``: a power button with the time since when the device is on,
   and the lock form (see `Target lock in the web UI`_).
 * ``Storages``: one line per storage with its state (host or target). The
   buttons switch the storage between host and target, upload an image (see
   `Upload`_) and, for storages with a copy-on-write layer, commit or roll back
   the changes. Storages that cannot be hotplugged are shown as ``LOCKED``
   while the device under test is on: power it off to switch or write them.
 * ``System load``: the load average of the agent host as a chart, the current
   load and the memory used by the agent host.
 * ``Python``: a python terminal for quick prototyping of test scripts with
   MTDA. It is loaded when the tile is shown for the first time. The button in
   its header uploads a ZIP file and extracts it to ``/user``.

Layout
^^^^^^

 * ``Alt+1`` to ``Alt+5`` (or the ``Layout`` buttons) select a layout preset. The
   shortcuts are ignored while the ``Video`` tile has the focus (the keys go to
   the device under test) and while typing into a terminal or an input field.
 * Drag the gap between two tiles to resize them; a double-click on the gap
   gives both sides the same size.
 * Drag the header of a tile onto another tile to swap them.
 * ``✕`` in the header hides a tile; a button in ``Hidden`` shows it again.
 * The maximise button in the header or a double-click on the header maximises
   a tile; the same again or ``Esc`` restores the layout.

The layout is stored in the browser, separately for each agent address (also
when the agent is accessed through a path prefix of a reverse proxy), and
restored on the next visit.

Upload
^^^^^^

The upload button of a storage in the ``Storages`` tile opens the upload dialog
of that storage. Drop the image there or click the drop area to select it. A
``.bmap`` file may be added to the image to write only the mapped blocks; a
``.bmap`` file alone is not enough. The storage must be attached to the host.

While the image is written, the dialog may be closed (``✕``, ``Esc`` or a click
outside of it): writing continues and its progress is shown in the
``Storages`` tile, where the upload button opens the dialog again. ``Cancel``
stops the write after a confirmation. Several storages may be written at the
same time. The browser tab must stay open until the write completes.

Target lock in the web UI
~~~~~~~~~~~~~~~~~~~~~~~~~

The lock icon of the top bar shows the state of the target lock (see
`Target lock`_) and shows the ``Power & lock`` tile when clicked. The lock form
of that tile takes the key, the duration of the lock in minutes (1 to 240) and
an optional reason. The key entered there is the session key of the browser; it
is stored in the browser and used for the next connections. The buttons offered
depend on the lock:

.. list-table::
   :header-rows: 1

   * - State
     - Buttons
   * - Unlocked
     - ``Lock``
   * - Locked by the key of the browser
     - ``Lock`` (renews the lock) and ``Unlock``
   * - Locked by another key
     - ``Join``

While the target is locked by another key, the lock icon turns red and its
tooltip shows the owner and the reason of the lock. The consoles, power and
storage controls do not work: an attempt to type into a console (or to use the
virtual keyboard or the python terminal) shows ``Target is locked!``. The video
stream is paused (``Video: target locked``) and resumes once the target is
unlocked or joined.

To work with a target locked by another session (e.g. locked with
``mtda-cli -k <key> target lock``), enter the key of the lock in the lock
form and press ``Join`` (or Enter in the key field). The browser then connects
again with that key and loads the consoles, power and storage state. On
success the lock icon turns blue and the target may be used as by the owner of
the lock (the lock form briefly shows ``Joined``). If the key is not the one of
the lock, the lock form shows ``Key does not match the lock`` and
the target remains locked out. Joining does not renew the lock: its deadline is
left unchanged.
