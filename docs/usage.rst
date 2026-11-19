Usage
=====

Command line
------------

The MTDA client may be used from the command line using the ``mtda-cli``
command. A remote agent may be specified on the command line using the
``-r`` option or in the environment with the ``MTDA_REMOTE`` variable.
The remote may be alternatively specified in the ``[remote]]`` section
of the local configuration file.

The agent tracks the activity of each client and the owner of the target
lock (and of the shared storages in use) by session. Unless the
``MTDA_SESSION`` environment variable names it, the session of the client is
``<user>@<host>#<key>``, where ``<key>`` is a session key used for target lock
authorization. The key is resolved according to the following precedence:

1. The ``-k`` / ``--key`` command-line option
2. The ``MTDA_SESSION_KEY`` environment variable
3. The ``session-key`` setting in the ``[main]`` section of the configuration
4. The fallback string ``"default"``

When lock ownership or events are reported, only the public identity
(``<user>@<host>``) is shown; the key is never published. Note that the session
key is a shared secret for mutual exclusion and cooperative locking between
sessions, not an authentication mechanism (for authentication, use TLS / reverse
proxy client certificates, see :ref:`hardening`).

.. note::
   Jobs run in parallel by the same user on the same machine (e.g. CI jobs of
   a runner) share a session, and therefore the target lock, unless each of
   them sets its own session key or ``MTDA_SESSION`` (e.g. ``MTDA_SESSION=ci-$CI_JOB_ID``).

Power commands
~~~~~~~~~~~~~~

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

Uptime may be printed with the ``uptime`` command::

    $ mtda-cli target uptime
    16 minutes 33 seconds

This is the elapsed time since the device was powered and does not account for
soft resets triggered from the Operating System or hardware watchdog.

Power outlets (see the ``[power.<name>]`` sections of the configuration),
e.g. the power supplies of the device, a debug probe or a USB hub, are
switched on and off with the device unless configured otherwise (``follow =
no`` with ``extern = yes``). The ``power`` command switches an outlet on its own, whatever the power
of the device, e.g. to test the outage of one of its redundant power
supplies::

    $ mtda-cli power on probe
    $ mtda-cli power status probe
    ON
    $ mtda-cli power toggle probe
    ON -> OFF
    $ mtda-cli power off psu2

``power list`` lists the outlets, whether they follow the device and their
status::

    $ mtda-cli power list
    NAME   DRIVER    FOLLOW  STATUS
    psu1   gpio      yes     ON
    psu2   gpio      yes     OFF
    probe  usbrelay  no      OFF

The power status of the device is derived from its board outlets (the outlets
that are not ``extern``) when they are switched on their own or changed outside
of MTDA (detected within 30 seconds): it is ``UNSURE`` if any of them is
``UNSURE``, otherwise on as long as any of them is on (e.g. ``psu2`` switched
off above while ``psu1`` keeps the device on), off once all of them are off.

``target status`` prints the power status of the device. With ``-v`` (or
``--verbose``), it also prints the drivers of the agent along with their state
(power status, storage location...)::

    $ mtda-cli target status -v
    ON
    COMPONENT   DRIVER    STATE
    power.psu1  shellcmd  ON
    console     usbf      -
    storage    usbf      TARGET
    network    usbf      -

Target lock
~~~~~~~~~~~

Exclusive access to the target is acquired with the target lock. When the target
is locked, all operations from sessions with a different session key are rejected
at the server boundary with ``PERMISSION_DENIED: target is locked by <name> until <time>``.
Existing calls, streams, and conflicting storage leases held by other sessions are
automatically aborted when a lock is taken.

.. code-block:: bash

    # Lock the target for this session (default 30 minutes)
    $ mtda-cli target lock

    # Lock with a custom duration (1 to 240 minutes) and optional reason
    $ mtda-cli target lock -d 60 -r "debugging kernel crash"

    # Check whether the target is locked and by whom
    $ mtda-cli target locked
    locked by this session (user@mtda, 1798s remaining, reason: debugging kernel crash)

    # Show lock status via target lock --show
    $ mtda-cli target lock --show

    # Unlock the target
    $ mtda-cli target unlock

The target lock uses a fixed deadline: client activity does not extend it.
Re-locking the target with the same key before the deadline expires re-arms the
deadline. If the target is already locked by another key, ``target lock`` fails
with an error detailing the owner and remaining time. Only the owner key may
explicitly unlock the target before the deadline expires.

Configuration
~~~~~~~~~~~~~

The ``config`` command prints the configuration of the client (``--local``,
the default) or of the agent (``--remote``): the configuration files are read
from several locations (see :ref:`config`), the merged configuration is
printed after a header naming the files that were read (``-s`` or
``--skip-header`` leaves it out)::

    $ mtda-cli config --remote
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

The files are named as the client or the agent looked for them (relative
paths being relative to their working directory). Values are not redacted:
any client allowed to talk to the agent may read its configuration.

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

or get everything queued in the buffer with ``console flush``::

    $ mtda-cli console flush
    U-Boot 2015.07 (Jan 08 2017 - 16:25:06 +0100)
    ...
    U-Boot>

Data in the ring buffer may also be discarded with ``console clear``::

    $ mtda-cli console clear

Wait up to 60 seconds for a given string on the console::

    $ mtda-cli console wait "login:" 60

Devices may have several consoles (see the ``[console.<name>]`` sections of
the configuration), e.g. a second serial port used by the boot loader. The
commands above use the default console; select another console by its name
with ``-n`` (or ``--name``)::

    $ mtda-cli console -n monitor send "run boot_usb\n"
    $ mtda-cli console -n monitor wait "Hit any key" 30

List the consoles of the device (the default console is marked with ``*``)::

    $ mtda-cli console list
    * primary  serial
      monitor  serial

Storage commands
~~~~~~~~~~~~~~~~

A shared storage device may be controlled with the ``storage`` command in
supported setups (e.g. using special hardware such as the SDMux or when
sharing a media attached to the MTDA host using USB Function). In most
configurations, the target device must be OFF when swapping the shared
device between the ``HOST`` (i.e. the system running the MTDA daemon) and
the ``TARGET`` device: such a shared device is attached to the ``TARGET``
automatically when the target is powered on (see the ``hotplug`` setting of
the ``[storage]`` section). To attach the shared storage to the host, use::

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
    storage 'primary' of agent attached to /dev/nbd0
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

Partitions may also be mounted on the MTDA host with ``--remote``. They are
mounted below ``/media/mtda/storage`` (``p<N>`` for partition ``N``)::

    $ mtda-cli storage mount --remote p1
    /media/mtda/storage/p1

The ``storage umount`` command unmounts the shared storage (``--force``
unmounts it even if it is busy or mounted by another session)::

    $ sudo mtda-cli storage umount

The shared storage may also be connected to a local NBD device without
mounting its file systems with ``storage connect`` and released with
``storage disconnect``. With ``--user [USER]`` (``$SUDO_USER`` if omitted),
ownership of the ``/dev/nbd<X>`` device and its partitions is given to that
user until it is disconnected (note that ``udev`` may reset the ownership if
the partition table is modified while connected)::

    $ sudo mtda-cli storage connect --user
    storage 'primary' of agent connected to /dev/nbd0
      /dev/nbd0p1      256 MiB  vfat     BOOT
      /dev/nbd0p2     7.75 GiB  ext4     root
    $ dd if=/dev/nbd0p1 of=boot.img bs=1M
    $ sudo mtda-cli storage disconnect

The shared storage is mounted by a single session at a time and may not be
used otherwise (e.g. written) while it is mounted. Operations conflicting with
the mount are refused instead of unmounting it, for the session that mounted
it too: the storage may not be swapped (to the target or by ``storage
target``) and, unless it may be hotplugged, the target may not be powered on.
Unmount it first::

    $ mtda-cli target on
    shared storage in use (mounted by alice@host-1a2b3c4d)
    the storage is mounted by this session, unmount it first ('mtda-cli storage umount')
    $ sudo mtda-cli storage umount
    $ mtda-cli target on

Powering the target off does not affect mounts (a hotplugged storage mounted
by a client is attached to the host, the target does not see it). Another
session (e.g. the one holding the target lock) may unmount it with ``storage
umount --force``: the client that mounted it is told so. The agent itself
only unmounts the storage when the session that mounted it went inactive and
before it stops: local mounts are told why, write their data back and unmount
it, the agent waits for them up to the ``storage-release`` timeout of the
``[timeouts]`` section. File systems that are busy (e.g. a shell in a mount
point) are retried for a few seconds before being unmounted lazily: what is
written to them afterwards is lost (a warning names them).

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
``storage mount --remote`` by the session). Files are read from a read-only
device, unless its file system needs recovery (e.g. a journal to replay after
the target was powered off without shutting down): the recovery then changes
the storage although the file system is mounted read-only.

The shared device may be swapped to the ``TARGET`` device with the
``storage target`` command (this is done automatically when powering the
target on unless the shared device may be hotplugged; both are refused while
the storage is mounted, written or files are copied)::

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
another storage by its name with ``-n`` (or ``--name``)::

    $ mtda-cli storage -n data host
    $ mtda-cli storage -n data write data.img

Each storage is swapped, written and mounted on its own. The configured
storages are listed with ``storage list`` (the default one is marked with
``*``)::

    $ mtda-cli storage list
      NAME     DRIVER  ATTACHED  SIZE      PARTITIONS
    * primary  usbf    host      8.00 GiB  2 (p1: 256 MiB, p2: 7.75 GiB)
      data     usbf    target    -         -

Events
~~~~~~

The agent publishes events to its subscribers (``mtda-cli`` consoles, the web
UI, ``mtda.pytest``...) as text: ``<kind> <details>``. The events describing
the state of the agent are derived from its changes and published once they
were made, in order:

* ``TARGET <status>``: the power of the target changed (``ON``, ``OFF`` or
  ``???``).
* ``POWER <name> <status>``: the power of the ``<name>`` outlet changed.
* ``STORAGE <name> HOST|TARGET``: the storage was attached to the host or to
  the target.
* ``STORAGE <name> LOCKED <reason>``: the storage may not be swapped (by the
  sessions not holding the target lock), e.g. ``target is on`` or ``shared
  storage in use (mounted by alice)``; sent again when the reason changes.
* ``STORAGE <name> UNLOCKED <location>``: the storage may be swapped again.
* ``SESSION LOCKED|UNLOCKED <session>``: the target lock was taken or
  released (also when its owner was idle for too long).

The other events describe actions:

* ``STORAGE <name> OPENED <session>``: an image is about to be written,
  ``WRITING <read> <total> <speed> <written>`` reports the progress and
  ``INITIALIZED`` or ``CORRUPTED [reason]`` the end of the write
  (``CORRUPTED`` is also sent when the session writing it went inactive).
* ``STORAGE <name> RELEASED <lease> <reason>``: the mount, export or copy
  (``<lease>``) was ended by the agent or another session, e.g. ``released
  by bob (forced)``, ``session alice inactive`` or ``agent stopped``.
* ``SESSION ACTIVE|INACTIVE <session>``: a session appeared or was idle for
  the ``session`` timeout, ``SESSION RUNNING`` is sent periodically while
  sessions are active and ``SESSION NONE`` once the last one is gone.
* ``SYSTEM <load>``: load average of the agent.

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
    $ mtda-cli video

    # serve the video on a local port (printed) for other viewers, until
    # stopped (--foreground to serve it from the command)
    $ mtda-cli video --proxy
    127.0.0.1:39087
    $ vncviewer 127.0.0.1::39087
    $ mtda-cli video --stop

    # capture a single frame
    $ mtda-cli video --snapshot -o frame.jpg

Keyboard
~~~~~~~~

The assist board has the capability. to act as keyboard to the DUT,general usage is
``mtda-cli keyboard write characters....`` Some special characters are supported and
need to be enclosed between < and >

For instance: ``mtda-cli keyboard write "<down><enter>hello world<enter>"``

Modifier combinations are supported by joining modifiers and a key with ``-`` inside
angle brackets. Supported modifiers are ``ctrl``, ``shift``, ``alt`` and ``meta``.
Multiple modifiers may be combined.

For instance::

    # Ctrl+C (interrupt)
    $ mtda-cli keyboard write "<ctrl-c>"

    # Alt+F4 (close window)
    $ mtda-cli keyboard write "<alt-f4>"

    # Ctrl+Alt+Delete
    $ mtda-cli keyboard write "<ctrl-alt-delete>"

    # Ctrl+Shift+T (new terminal tab)
    $ mtda-cli keyboard write "<ctrl-shift-t>"

    # Ctrl+Z (suspend)
    $ mtda-cli keyboard write "<ctrl-z>"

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

Interactive
-----------

The MTDA client may be used as a terminal to interact directly with the
device under test.

Usage
~~~~~

Start ``mtda-cli`` without any commands. You may use a custom remote agent
using the ``-r`` (or `--remote``) option::

    # use default remote (localhost or remote specified in the configuration)
    $ mtda-cli

    # or with a specific remote
    $ mtda-cli -r mtda-for-pi3.local

The interactive console starts on the default console. Use ``mtda-cli
console -n <name> interactive`` to start on another console.

Key bindings
~~~~~~~~~~~~

The following key bindings may be used to control MTDA from the interactive console:

 * ``Ctrl-a`` + ``a``: acquire the target
 * ``Ctrl-a`` + ``b``: paste console buffer to pastebin.com
 * ``Ctrl-a`` + ``c``: start/stop screen capture to "screen.cast"
 * ``Ctrl-a`` + ``i``: print target information (power status, shared storages, etc.)
 * ``Ctrl-a`` + ``m``: switch to the next console
 * ``Ctrl-a`` + ``p``: toggle power on/off
 * ``Ctrl-a`` + ``q``: quit
 * ``Ctrl-a`` + ``r``: release the target
 * ``Ctrl-a`` + ``s``: swap the shared storage device between the host and target
 * ``Ctrl-a`` + ``t``: toggle display of timestamps on the current console

Interactive Web UI
------------------

The MTDA Web UI may be used to interact directly with the device under test if the
[video] and [www] sections are configured in the Configuration settings file.

Connections
~~~~~~~~~~

 * Connect HDMI Video Capture card to the MTDA agent's USB port.
 * Connect the other end of the capture card to the device under test display port.
 * Follow Video capture settings under the Configuration section of the document.

 .. image:: www-connections.jpg

Usage
~~~~

 * Open a browser and enter the following URL to access the MTDA Web UI
     ``http://<MTDA-AGENT-IPC>:<PORT>``

   Where <PORT> is as configured in the [www] section of the configuration settings.
   Default is 9080.
 * A web UI with MTDA control options and video stream console will be loaded as shown:

 .. image:: www-1.png

 * Hover mouse over the right panel to access the MTDA controls

 .. image:: www-3.png

 * The highlighted section in the panel is used for following actions on clicking it:

    * 1] Turn ON/OFF the device under test
    * 2] Toggle storage to host or target
    * 3] Provides option to upload image file to write to storage if connected towards host
    * 4] Opens a virtual keyboard to control the device under test
    * 5] Opens a python terminal for quick prototyping test scripts with MTDA
    * 6] Opens a window of MTDA REST API documentation
