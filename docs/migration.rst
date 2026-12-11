.. _migration:

Migration Guide
===============

The MTDA agent was rewritten around a machine, subsystem and service model.
For users, the changes are mostly in the configuration and the commands of
``mtda-cli``, plus a few changes to the API, events and packages. The agent
refuses to start with an invalid configuration: convert the configuration
before upgrading.

Configuration
-------------

The configuration is checked when the agent starts: unknown sections,
unknown options in ``[machine]``, subsystem sections without ``driver`` and
sizes without a unit stop the agent from starting. The deprecated
``[power]``, ``[console]`` and ``[storage]`` sections are read as
``[power.default]``, ``[console.default]`` and ``[storage.default]`` with a
warning; configuring both forms is an error.

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Old
     - New
   * - ``variant = X`` (every subsystem section)
     - ``driver = X``
   * - ``[power]`` (one section)
     - ``[power.<name>]``, one section per outlet. ``[power]`` is
       deprecated and read as ``[power.default]``. New options:
       ``follow`` (default ``yes``) and ``retries`` (default ``3``), see
       :doc:`config`.
   * - ``[power] variant=qemu`` / ``variant=docker``
     - ``[machine] type=qemu`` / ``type=docker`` (no power outlet needed)
   * - ``[monitor]``
     - ``[console.monitor]`` (a named console)
   * - ``[usb]``, ``[usb1]``, ... (USB port switches)
     - Removed, along with the ``gpio``, ``switch`` and
       ``qemu_mass_storage`` switch drivers. Use ``[power.<name>]`` with
       ``follow=no`` for switched equipment, or
       ``[storage.<name>]`` for additional USB drives of QEMU.
   * - A single ``[console]`` / ``[storage]``
     - ``[console.<name>]`` / ``[storage.<name>]`` sections, the default
       instances are ``[console.default]`` and ``[storage.default]``.
       ``[console]`` and ``[storage]`` are deprecated and read as
       ``[console.default]`` and ``[storage.default]``.
   * - ``[video] variant=mjpg_streamer``
     - Removed, use ``driver=ustreamer``.
   * - ``size = 32`` (GiB implied)
     - A unit is required, e.g. ``size = 32GiB``. The default image size
       is now 1 GiB (was 8 GiB).
   * - ``[timeouts] lock`` defaults to 5 minutes
     - Defaults to 30 minutes (240 at most).
   * - ``extern`` setting of ``[power.<name>]`` (development versions of
       the rewrite)
     - Removed (ignored if set). Outlets with ``follow = yes`` (the default)
       are switched with the device and its power status is derived from
       them; outlets with ``follow = no`` are only switched by hand and
       never count for the power status. ``follow = no`` with
       ``extern = yes`` becomes ``follow = no``; outlets with
       ``extern = yes`` and ``follow = yes`` now count for the power status
       of the device.
   * - Shared storages that cannot be hotplugged are attached to the
       device at power on, hotplugged storages are never moved
       automatically
     - New ``follow`` setting of ``[storage.<name>]`` (default ``yes``),
       independent of ``hotplug``: storages following the device are
       attached to it at power on and switched back to the host at power
       off, the others are never moved automatically. Set ``follow = no``
       for storages swapped by hand (e.g. hotplugged storages, as in
       ``configs/qemu.ini``).

New settings: ``[main] device-wait-timeout`` and ``[main] session-key`` (see
below), ``[remote] workers``, ``[remote] ssh-host`` and ``[ui] viewer``.

Physical devices
~~~~~~~~~~~~~~~~

``configs/example.ini`` is a complete example for a physical device: two
power outlets for redundant power supplies, a console on the UART of the
device and a second one provided by the USB gadget, a SD card as default
storage and a USB stick as second storage, keyboard, mouse and video.

QEMU targets
~~~~~~~~~~~~

See ``configs/qemu.ini`` for a complete example.

Before::

    [power]
    variant=qemu
    machine=pc
    memory=2048
    storage.0=/var/lib/mtda/ssd.img
    storage.0.size=16

After::

    [machine]
    type=qemu
    model=pc
    memory=2048MiB
    disk.0=/var/lib/mtda/ssd.img
    #disk.0.ephemeral=yes

    [console.default]
    driver=qemu

    [storage.default]
    driver=qemu

* ``machine`` is renamed to ``model``. ``memory`` needs a unit.
* ``storage.<n>`` is renamed to ``disk.<n>``. ``storage.<n>.size`` was
  removed: disks are no longer created, create them beforehand with
  ``qemu-img create`` (raw and qcow2 are detected).
* ``cpu``, ``smp``, ``executable``, ``hostname``, ``uuid``, ``watchdog``
  and ``swtpm`` move from ``[power]`` to ``[machine]``. New options:
  ``vnc``, ``ssh``, ``runtime-dir``, ``state-dir`` and ``swtpm=none``.
* ``[efi]`` and ``[legacy]`` are unchanged.
* QEMU now runs as long as the agent: powering the target on and off
  resumes and pauses it.
* Shared storages follow the target by default (``follow = yes``): they
  are attached to it at power on and switched back to the host at power
  off. Set ``follow = no`` in ``[storage.<name>]`` to swap them by hand
  only (as in ``configs/qemu.ini``).

Docker targets
~~~~~~~~~~~~~~

See ``configs/docker.ini`` for a complete example::

    [machine]
    type=docker
    base-image=debian
    command=bash

    [console.default]
    driver=docker

    [storage.default]
    driver=docker

The ``image`` setting of the old ``[power]`` section is now ``base-image``.
``image`` still exists but names the image imported from the shared storage.

Video
-----

ustreamer and the VNC server of QEMU only listen on ``127.0.0.1`` and
websockify is no longer used. Use ``mtda-cli video view`` or the web UI,
both going through the agent: accessing the ustreamer port directly (e.g.
``http://<agent>:8080``) no longer works.

systemd and packaging
---------------------

* The ``mtda-systemd-helper`` package was removed (``mtda-service`` breaks
  and replaces it). The agent waits for the devices of its drivers itself,
  for up to ``[main] device-wait-timeout`` seconds (default 30). It fails to
  start if a device is still missing, and systemd restarts it
  (``Restart=on-failure``, ``TimeoutStartSec=300``).
* Configuration changes still restart the agent, through
  ``mtda-config.path``. The drop-ins generated by the helper are removed on
  upgrade: remove your own drop-ins relying on them. The
  ``TAG+="systemd"`` udev rule for video devices was removed.
* ``mtda-www`` reads ``[www]`` (``host``, ``port``, ``workers``) from the
  MTDA configuration instead of ``Environment=`` lines of its unit.
  Packaged installs keep port 9080 through ``config.d/10-www.conf``;
  ``mtda-www`` started by hand defaults to port 5000.
* ``kpartx`` was replaced by ``qemu-utils`` (NBD). ``mtda-client`` depends
  on ``python3-click``; its sudoers file and postinst were replaced by an
  NBD ``max_part`` modprobe configuration. ``mtda-www`` no longer depends
  on ``websockify`` and ``pytest-whl``.
* The Isar recipes ``mjpg-streamer``, ``pytest-whl`` and the old
  ``mtda-network`` were removed.

Target lock and session keys
----------------------------

* Clients send a secret session key, taken from ``-k``/``--key``, else
  ``MTDA_SESSION_KEY``, else ``[main] session-key``.
* Sessions without a key (or with the key ``default``) may not lock the
  target anymore.
* Locking the target while sessions of other keys use it fails
  (``TargetInUse``) unless ``--force`` is given.
* While the target is locked, calls of other keys are refused, and their
  calls in progress are cancelled when the target gets locked.
* ``SESSION ACTIVE`` / ``INACTIVE`` events carry ``<name>#<hash>`` instead
  of the key.

mtda-cli
--------

``mtda-cli`` was rewritten with click. The old commands have no aliases:
update your scripts and CI jobs.

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - Old
     - New
   * - ``config --remote [-s]``
     - ``agent config [-s]`` (``config --local`` was removed)
   * - ``target status -v``
     - ``agent status``
   * - ``console -n X <verb>``
     - ``console <verb> -n X``
   * - ``console wait STRING [TIMEOUT]``
     - ``console wait STRING [-t SECONDS]``
   * - ``getenv NAME`` / ``setenv NAME [VALUE]``
     - ``env get NAME`` / ``env set NAME [VALUE]``
   * - ``keyboard write KEY``
     - ``input key STRING``
   * - ``mouse move X Y BUTTONS``
     - ``input mouse X Y BUTTONS``
   * - ``power ...`` (power of the target)
     - ``target on|off|toggle|reset``
   * - (new)
     - ``power on|off|toggle|status -n OUTLET``, ``power list``
   * - ``storage -n X <verb>``
     - ``storage <verb> -n X``
   * - ``storage mount --remote`` / ``--local``
     - ``storage mount --on-agent`` / (default)
   * - ``storage update``
     - ``storage copy SRC DST``
   * - ``monitor send|wait``
     - ``console send|wait -n monitor``
   * - ``usb on|off|toggle``
     - Removed (use power outlets)
   * - ``firmware [efi|legacy]``
     - ``target firmware [efi|legacy]``
   * - ``target lock``
     - ``mtda-cli -k KEY target lock [-d ...] [-r ...] [-f]``
   * - ``video``, ``video --snapshot [-o F]``
     - ``video view``, ``video snapshot [-o F]``, plus
       ``video proxy --start|--stop``
   * - ``-v``/``--version``
     - ``-V``/``--version``

New: the global ``--json`` option, ``completion bash|zsh|fish``,
``storage connect|disconnect|info|list`` and ``agent discover``. See
:doc:`usage`.

Python API, scripts and events
------------------------------

* Removed methods: ``monitor_remote``, ``monitor_send`` and
  ``monitor_wait`` (use the ``console_*`` methods with
  ``name='monitor'``), ``usb_*``, ``storage_update`` (use
  ``storage_copy`` / ``storage_copy_to``), ``storage_network`` (use
  ``storage_tunnel`` or ``mtda-cli storage connect``), ``console_port``,
  ``console_toggle`` and ``start``.
* ``mtda.main`` was removed without alias, the agent is
  ``mtda.server.Server``.
* An image is written to a storage in a single ``StorageWriteImage`` gRPC
  call: ``Client.storage_write(size, name, compression, bmap)`` returns
  the upload (``send()``, ``finish()``, ``cancel()``, context manager),
  ``Client.storage_write_image(path, name)`` writes a file with it. It
  replaces ``storage_open()`` (and the socket it returned),
  ``storage_compression()``, ``storage_bmap_dict()``, ``storage_flush()``
  and ``storage_close()``, which were removed along with the
  ``StorageOpen``, ``StorageWrite``, ``StorageCompression``,
  ``StorageBmapDict``, ``StorageFlush`` and ``StorageClose`` calls (and
  the matching ``storage_*`` methods of ``mtda.server.Server``). The
  compression (a ``CONSTS.IMAGE`` value) and the bmap are given when the
  storage is opened and only apply to that write. Opening fails with the
  error of the call (e.g. the storage is already being written, the
  target is on, the target is locked by another key) before any data is
  sent. ``finish()`` returns the number of bytes written. Any failure
  fails the call and is raised by ``send()`` or ``finish()`` as a
  ``grpc.RpcError``: a failed write (e.g. a corrupt image, no space left)
  is ``ABORTED`` with the reason of the agent, requests ending without the
  end of the image are ``INVALID_ARGUMENT``, a write aborted because the
  target was locked by another key is ``CANCELLED``. The write lives as
  long as the call: ending it before ``finish()`` returned (``cancel()``,
  an interrupted or killed client, a lost connection) aborts the write,
  even once the whole image was sent, and releases the storage at once.
  A write ending while the client sends nothing (e.g. a stalled sender:
  "too many retries") also releases the storage at once; the client
  learns it once it sends more: a following ``send()`` or ``finish()``
  raises the error.
* Device and power scripts may no longer use the keyboard driver directly,
  they use the agent API instead: ``mtda.keyboard.esc(5)`` becomes
  ``mtda.keyboard_press('<esc>', repeat=5)``.
* Events:

  * the power of the target is published as ``TARGET ON|OFF|...``;
    ``POWER <name> <status>`` now reports power outlets;
  * new ``FIRMWARE`` event;
  * the ``QLOW`` and ``QHIGH`` storage events were removed;
  * console output is published on ``CON:<name>``, the ``MON`` channel was
    removed.

* pytest: tests no longer call ``monitor_remote()`` and ``start()``; code
  waiting for ``POWER`` events has to wait for ``TARGET`` events.

Web UI
------

* The ``/storage-open`` and ``/storage-close`` REST endpoints were removed,
  images are written over the ``/storage-write`` WebSocket.
* The bmap set with ``/storage-set-bmap`` is no longer a setting of the
  storage: it is kept by ``mtda-www`` for the next ``/storage-write``
  WebSocket of the same session to the same storage, and written along
  that image only.
* ``/whl/...`` was removed. Video is served over the ``/video`` WebSocket.
* The UI uses a tiled layout: tools scraping or embedding the former UI
  need to be updated.

Checklist
---------

#. Replace ``variant=`` with ``driver=``.
#. Rename ``[power]``, ``[console]`` and ``[storage]`` to
   ``[power.<name>]``, ``[console.default]`` and ``[storage.default]``.
#. Move QEMU and Docker settings to ``[machine]`` (``machine`` to
   ``model``, ``storage.<n>`` to ``disk.<n>``, ``image`` to
   ``base-image``).
#. Rename ``[monitor]`` to ``[console.monitor]``, remove the ``[usb*]``
   sections.
#. Add units to sizes and ``memory``, create the QEMU disks beforehand.
#. Configure a session key where the target is locked.
#. Update scripts calling ``mtda-cli``, device scripts and consumers of the
   ``POWER`` and ``MON`` events.
#. Remove systemd drop-ins written for ``mtda-systemd-helper``.
