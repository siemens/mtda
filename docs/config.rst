.. _config:

Configuration
=============

MTDA will attempt to read the following configuration files (and in that
order):

 * ``mtda.ini`` (in the current directory)
 * ``/etc/mtda/config``
 * ``/etc/mtda/config.d/*.conf``
 * ``$HOME/.mtda/config``

Most recently loaded configuration items take precedence over others. This
allows a regular user to override system defaults. The ``MTDA_CONFIG``
environment variable (or the ``-c`` option of ``mtda-cli`` and
``mtda-service``) names the file to read instead.

``mtda-cli agent config`` prints the files that were read and the resulting
configuration of the agent.

Configuration files are similar to what’s found in Microsoft Windows INI
files (Python's `configparser` module is used to parse them). The agent refuses
to start on unknown sections, unknown ``[machine]`` settings and unknown
drivers.

It is possible to override some settings using environment variables.

General settings
----------------

* **[main]** section [optional]
    Usually placed at the top of MTDA configuration files. It contains general
    settings.

  * ``debug``: integer [optional]
      Level of debug messages printed by the agent while running (set to 0 to
      turn all debug messages off). Ignored by clients: see the ``--debug``
      option of ``mtda-cli`` in :doc:`usage`.

  * ``device-wait-timeout``: integer [optional]
      Time (in seconds) the agent waits on start-up for the device nodes
      required by the configured drivers, such as the ``port`` of
      ``serial`` consoles, the block ``device`` (and ``cow`` device) of
      ``usbf`` storages and the ``device`` of ``ustreamer`` video. This is a
      single deadline for all these devices, not a timeout per driver.
      Defaults to ``30``; ``0`` disables waiting (the devices are checked
      once).
      When devices are still missing after the timeout, the agent fails to
      start and lists the missing devices; systemd then restarts it. Keep
      it below the ``TimeoutStartSec`` of ``mtda.service`` (300 seconds).

  * ``name``: string [optional]
      Name of this agent on the network (defaults to hostname).

  * ``session-key``: string [optional]
      Default session key for target lock authorization (defaults to
      ``default``). The key ``default`` (or an empty key) means no key: such
      sessions are anonymous and may not lock the target (see the target lock
      in :doc:`usage`). When configuring a client, sets the session key sent
      in gRPC metadata unless overridden by ``-k`` / ``--key`` or the
      ``MTDA_SESSION_KEY`` environment variable. When configured on the agent
      host, provides the default session key used by ``mtda-www`` for browser
      sessions that do not enter a custom key: setting it to another value
      than ``default`` makes all these browser sessions share that key, and
      therefore the target lock (the agent may not tell them apart).

* **[environment]** section [optional]
    Define environment variables stored in the agent's environment dictionary
    (``mtda.env``), accessible by event scripts and custom workflows.

* **[pastebin]** section [optional]
    Support for posting console content to services like pastebin.com. An
    API key is required and may be specified with:

  * ``api-key``: string [optional]
    Define the API key to be passed to the pastebin service

  * ``endpoint``: string [optional]
    Specify an alternate pastebin service (defaults to
    http://pastebin.com/api/api_post.php)

* **[ui]** section [optional]
    User Interface settings for the console. This is relevant only for MTDA
    clients.

  * ``prefix``: string [optional]
      Change the key prefix to control the interactive MTDA console. The default
      prefix is ``ctrl-a`` (which is also used by the ``screen`` tool, this
      setting may be used to use e.g. ``ctrl-b`` instead).

  * ``viewer``: string [optional]
      VNC viewer started by ``mtda-cli video view`` to show the video of the
      target (defaults to ``/usr/bin/vncviewer``). The address of the local
      port serving the video is added as ``127.0.0.1::<port>`` (the syntax of
      TigerVNC, TightVNC and RealVNC viewers) unless the command has
      ``{host}``, ``{port}`` or ``{address}`` (``<host>::<port>``) arguments,
      e.g. ``remmina -c vnc://{host}:{port}``.

* **[machine]** section [optional]
    Select the type of target controlled by the agent: a physical device, a
    QEMU/KVM virtual machine or a docker container, see `Machine settings`_.

  * ``type``: string [optional]
      Type of the machine: ``physical``, ``qemu`` or ``docker`` (defaults to
      ``physical``).

* **[console.<name>]** sections [optional]
    Specify the consoles of the device when running the agent-side of MTDA
    (these sections are ignored when running MTDA as a client). The
    ``driver`` key should be set, other settings in these sections are
    driver-specific. ``[console.default]`` configures the default console.

  * ``driver``: string [required]
      Select a console driver, see `Console settings`_.

* **[keyboard]** section [optional]
    Specify a keyboard driver.

  * ``driver``: string [required]
      Select a keyboard driver between ``hid`` and ``qemu``, see
      `Keyboard & Mouse settings`_.

* **[mouse]** section [optional]
    Specify a mouse driver.

  * ``driver``: string [required]
      Select a mouse driver between ``hid`` and ``qemu``, see
      `Keyboard & Mouse settings`_.

* **[power.<name>]** sections [optional]
    Configure the power outlets: the power controllers of the device (e.g.
    its power supplies) and of equipment used with it, see `Power
    outlets`_. The driver may be selected with ``driver``. Power outlets are
    always named (the deprecated ``[power]`` section is read as
    ``[power.default]``).

  * ``driver``: string [required]
      Select a power driver from ``aviosys_8800``, ``anel``, ``gpio``,
      ``pduclient``, ``shellcmd`` and ``usbrelay``.

  * ``follow``: boolean [optional]
      Whether the outlet is switched on and off with the device and counts
      for its power status (``yes``) or is only switched by hand (``no``),
      see `Power outlets`_. Defaults to ``yes``.

  * ``retries``: integer [optional]
      Attempts of the power controller to switch the outlet before failing,
      see `Power outlets`_. Defaults to ``3``.

* **[remote]** section [optional]
    Specify the host and port to connect to when using a MTDA client (such as
    ``mtda-cli``).

  * ``control``: integer [optional]
      Remote port listening for gRPC requests (defaults to ``5556``). All
      traffic — control commands, console streaming and data transfers — flows
      over this single port. When the client connects through an SSH tunnel
      (see ``ssh-host``), it is the port of the agent on the SSH host side.

  * ``host``: string [optional]
      Remote host name or ip to connect to as a client to interact with the
      MTDA agent (defaults to ``localhost``). When the client connects through
      an SSH tunnel (see ``ssh-host``), it is resolved by the SSH host
      (``localhost`` being the agent running on the SSH host).

  * ``ssh-host``: string [optional]
      *Experimental.* Default SSH destination (``[user@]host`` or an alias of
      ``~/.ssh/config``) used by ``mtda-cli --ssh`` (``--ssh`` without host)
      to reach the agent through an SSH tunnel, see the ``--ssh`` option of
      ``mtda-cli``.

  * ``workers``: integer [optional]
      Number of threads of the agent serving gRPC requests (defaults to
      ``32``). Long-lived streams (console and event subscriptions, NBD
      tunnels of ``storage mount``) each hold a thread while they
      are open: increase this setting if many clients are connected at the
      same time.

    Clients and the agent send HTTP/2 keepalive pings to each other every
    30 seconds, also while streams are idle: reverse proxies do not close
    idle streams and the connections of clients that went away (suspended
    or disconnected) are dropped when a ping is not acknowledged within 10
    seconds.

* **[scripts]** section [optional]
    Python scripts to be executed upon certain events. Use ``... `` instead of
    hard/soft spaces to preserve indentation.

  * ``power off``: string [optional]
      Execute a Python script when the device is powered off.

  * ``power on``: string [optional]
      Execute a Python script when the device is powered on such as the
      following::

          if 'boot-from-sd' in env and env['boot-from-sd'] == '1':
          ... mtda.console_wait("Hit any key to stop autoboot", name='monitor')
          ... mtda.console_send(" ", name='monitor')
          ... mtda.console_send("run bootcmd_mmc0\n", name='monitor')

      This sample script would instruct MTDA to wait for the ``Hit any key to
      stop autoboot`` on the ``monitor`` console (configured in
      ``[console.monitor]``) before sending a space and sending a custom boot
      command. Without ``name``, the default console is used.

* **[storage.<name>]** sections [optional]
    Configure the shared storages that may be swapped between the device
    attached to MTDA and the host running the agent, see `Shared storage
    settings`_. The driver of each storage will be selected with ``driver``.
    ``[storage.default]`` configures the default storage.

  * ``driver``: string [required]
      Select a shared storage driver from ``docker``, ``qemu``, ``samsung``,
      ``usbsdmux`` and ``usbf``.

  * ``hotplug``: boolean [optional]
      Whether the shared storage may be swapped while the device is on, see
      `Shared storage settings`_. Defaults to the default of the driver.

  * ``follow``: boolean [optional]
      Whether the shared storage is attached to the device when it is
      powered on and switched back to the host when it is powered off
      (``yes``) or only swapped by hand (``no``), see `Shared storage
      settings`_. Defaults to ``yes``.

* **[network]** section [optional]
    Configure a network link between the device under test and the host running
    the MTDA agent, see `Network settings`_.

  * ``driver``: string [required]
      Select a network driver (e.g. ``usbf``).

* **[video]** section [optional]
    Configure a video capture driver to stream what is displayed on the
    Device Under Test. The driver will be selected with ``driver``.

  * ``driver``: string [required]
      Select a ``video`` driver: ``ustreamer`` or ``qemu`` (requires a
      ``qemu`` machine).

    The video is served to VNC (RFB) clients over the control port of the
    agent (``VideoTunnel`` gRPC stream): ``mtda-cli video view`` and the web UI
    relay it, the drivers only listen on the loopback interface.

* **[www]** section [optional]
    Settings of the lightweight web server (``mtda-www``). ``mtda-www``
    reads them from the same configuration files as the agent (including
    ``$MTDA_CONFIG``); its ``--host``, ``--port`` and ``--workers``
    command-line options override them. Debug logs are enabled with
    ``--debug`` or when ``debug`` in the ``[main]`` section is above 0.
    The following parameters may be customized:

  * ``port``: integer [optional]
      Port to run the HTTP service on (defaults to 5000).

  * ``host``: string [optional]
      Host address to listen on. This defaults to ``127.0.0.1`` to only
      accept connections from the machine running the MTDA service.
      Change to ``0.0.0.0`` to accept connections from anywhere.

  * ``workers``: integer [optional]
      Number of worker threads handling requests to the agent (defaults
      to 10).

* **[gateway]** section [optional, mtda-tv only]
    Lets ``mtda-tv`` act as a discovery source for a reverse proxy sitting
    in front of it, so agent tiles can be reached through a single
    hostname/port instead of linking directly to each agent's own
    ``mtda-www`` instance. See :ref:`mtda-tv-gateway` for a complete setup
    walkthrough.

  * ``enabled``: boolean [optional]
      Enables gateway support (defaults to ``false``). When enabled,
      ``mtda-tv`` serves a discovered-agents routing table (read-only, not
      tied to any specific reverse proxy) on ``/api/traefik-config``.

  * ``prefix``: string [optional]
      Path prefix used to route to agents, e.g. ``/agents`` results in
      routes such as ``/agents/<name>/`` (defaults to ``/agents``).

  * ``strip_prefix``: boolean [optional]
      Whether the routing table should ask the reverse proxy to strip the
      agent's prefix before forwarding (defaults to ``true``). Disable
      only if your reverse proxy already strips the prefix itself.

  * ``base_url``: string [optional]
      Base URL where the reverse proxy is reachable, e.g.
      ``http://tv.example.com`` or ``http://<host>:8000``. Tile links are
      relative to ``mtda-tv``'s own origin by default, which only resolves
      correctly when the grid page itself is served through the same
      reverse proxy. Set this when the grid is browsed directly on
      ``mtda-tv``'s own port (bypassing the proxy) so tile links keep
      pointing at the proxy instead of ``mtda-tv`` itself.

* **[security]** section [optional]
    Hardens an agent's gRPC control port, typically when it sits behind a
    reverse proxy terminating mutual TLS (mTLS). See :ref:`hardening` for a
    complete walkthrough.

  * ``bind``: string [optional]
      Address the gRPC server binds to (defaults to ``[::]``, all
      interfaces). Restrict this to a loopback or private/management
      address (e.g. ``127.0.0.1``) when the agent is only meant to be
      reached through a reverse proxy.

  * ``trust_proxy_identity``: boolean [optional]
      When enabled (defaults to ``false``), the session name - the identity
      shown for lock owners, active sessions and events - is taken from the
      reverse proxy's verified TLS-client-certificate header instead of the
      client-supplied ``mtda-session`` metadata, which cannot otherwise be
      trusted to identify the caller (anyone can send an arbitrary value).
      Ownership of the target lock is still decided by the session key,
      taken from the ``mtda-session`` metadata (and hashed by the agent).
      Callers without a certificate identity (e.g. clients reaching the
      agent directly or a proxy missing its ``passTLSClientCert``
      middleware) are named after the name they give, prefixed with
      ``unverified:`` (so that it may not pass for a certificate identity),
      and a warning is logged once.
      Only enable this once ``bind`` (or a firewall) guarantees the agent
      cannot be reached other than through that proxy.

  * ``identity_header``: string [optional]
      gRPC metadata key carrying the proxy-verified client identity
      (defaults to ``x-forwarded-tls-client-cert-info``, matching
      Traefik's ``passTLSClientCert`` middleware). Only the Subject CN is
      extracted and used as the session name, prefixed with ``cert:``.

* **[timeouts]** section [optional]
    Configure timeouts for sessions, target locking, and power operations, see
    `Timeout settings`_.

* **[assistant]** section [optional]
    Configure a smart assistant integration, see :doc:`integration`.

  * ``driver``: string [required]
      Select an assistant driver (e.g. ``homekit``).

Machine settings
----------------

The ``[machine]`` section selects the type of target controlled by the
agent with the ``type`` setting (only the settings listed for the selected
machine type are accepted):

* ``physical`` (default): a physical device attached to the agent. The
  drivers talk to the hardware they are configured for.

* ``qemu``: a QEMU/KVM virtual machine run by the agent, see `qemu machine
  settings`_.

* ``docker``: a docker container run by the agent, see `docker machine
  settings`_.

The machine runs the virtual target and defines the endpoints of its devices
(sockets, pipes, ports...). It passes them to the drivers as settings of their
sections, so the ``qemu`` and ``docker`` drivers of the other sections need
no further configuration. Settings given explicitly in a section take
precedence. Drivers only talk to their own endpoint and may only be used with
their type of machine: the ``qemu`` drivers require a ``qemu`` machine, the
``docker`` drivers a ``docker`` machine. The agent refuses to start if a
driver is configured for another type of machine.

The machine also owns the power of the target (see `Power settings`_):
``qemu`` and ``docker`` machines switch it themselves, ``physical`` machines
with their board power outlets.

``qemu`` machine settings
~~~~~~~~~~~~~~~~~~~~~~~~~

The QEMU process is started (paused) with the agent and lives as long as the
agent: the machine pauses it to power the target off and resets and resumes
it to power the target on (over its own QMP socket), so devices may be
attached to the target while it is off. The process is only restarted to
switch the boot firmware (see :ref:`qemu-firmware`). The following settings
are supported:

* ``executable``: string [optional]
    The QEMU/KVM executable to use as system emulator (defaults to ``kvm``).

* ``cpu``: string [optional]
    The CPU to be emulated by QEMU/KVM.

* ``smp``: integer [optional]
    The number of cores the guest is permitted to use. The number can be
    higher than the available cores on the host system. Use ``smp=0`` to use
    all currently available cores.

* ``model``: string [optional]
    The QEMU/KVM machine to emulate (passed via ``-machine``).

* ``memory``: size [optional]
    The amount of memory of the emulated machine (defaults to ``512MiB``).
    A unit suffix is required (e.g. ``2048MiB`` or ``2GiB``). Supported units
    are ``B``, ``K``/``KB``, ``KiB``, ``M``/``MB``, ``MiB``, ``G``/``GB``,
    and ``GiB``.

* ``hostname``: string [optional]
    Name of the emulated machine provided by the QEMU/KVM internal DHCP server
    (defaults to ``mtda-kvm``).

* ``uuid``: string [optional]
    UUID to assign to the virtual machine (passed via ``-uuid``). When not
    set, a UUID is generated and stored in ``<state-dir>/qemu-uuid`` so the
    same value is used across restarts.

* ``watchdog``: string [optional]
    Name of the watchdog device provided by QEMU/KVM for the selected machine
    (e.g. ``i6300esb``).

* ``disk.<n>``: string [optional]
    Path to an internal disk image or physical block device of the emulated
    machine, numbered from ``disk.0`` (e.g. ``disk.0 = /dev/sda`` or
    ``disk.0 = /var/lib/mtda/ssd.qcow2``). The format (``raw`` or ``qcow2``)
    is detected automatically via ``qemu-img info``. The specified file or
    block device must already exist; MTDA will fail with an error if it does
    not. Internal disks boot first, in the order of their number.

* ``disk.<n>.ephemeral``: boolean [optional]
    Whether writes to ``disk.<n>`` are discarded (defaults to ``no``). When
    enabled, the disk is opened read-only and the writes of the emulated
    machine go to a temporary copy-on-write overlay that QEMU deletes when it
    stops (``snapshot=on``): the disk is left untouched, e.g. to start each
    run from the same image. Otherwise, writes go to the disk itself.

* ``vnc``: integer [optional]
    TCP port of the emulated display (VNC, defaults to ``5900``, may not be
    lower), only listening on the loopback interface. It is passed to the
    ``qemu`` video driver.

* ``ssh``: integer [optional]
    TCP port of the host forwarded to the SSH port (22) of the emulated
    machine (defaults to ``2222``).

* ``runtime-dir``: string [optional]
    Directory of the QMP sockets, console pipes and TPM state (defaults to
    ``$XDG_RUNTIME_DIR/mtda-qemu`` or ``mtda-qemu`` in the temporary
    directory).

* ``state-dir``: string [optional]
    Directory where the selected firmware (``qemu-firmware``) and the
    generated UUID (``qemu-uuid``) are stored (defaults to
    ``/var/lib/mtda``).

* ``swtpm``: string [optional]
    Path to the ``swtpm`` binary emulating a TPM device (defaults to
    ``/usr/bin/swtpm``, used if it exists). Set to ``none`` to disable the
    TPM.

The machine passes the following endpoints to the ``qemu`` drivers:

* a QMP socket per driver (``<runtime-dir>/qmp-<name>.sock``): keyboard,
  mouse, video, each shared storage (``qmp-storage.sock`` for
  ``[storage.default]``, ``qmp-storage-<name>.sock`` for ``[storage.<name>]``) have
  their own QMP connection to QEMU, the machine itself uses
  ``qmp-machine.sock`` to switch the power of the target;

* a pair of pipes per console (``<runtime-dir>/console-<name>.in`` and
  ``.out``), connected to a serial port of the emulated machine (see
  `Console settings`_);

* the VNC port to the video driver;

* the boot index of the USB storage devices: ``100`` for the default shared
  storage (if configured), the next ones for the other shared storages (in
  configuration order);

* the default image file of each shared storage in ``<state-dir>``
  (``<state-dir>/usb-storage.img`` for ``[storage.default]``,
  ``<state-dir>/usb-storage-<name>.img`` for ``[storage.<name>]``).

Each shared storage using the ``qemu`` driver is a USB storage device of the
emulated machine: use a ``[storage.<name>]`` section to give it more USB
drives (see `Shared storage settings`_).

.. _qemu-firmware:

``[firmware]``, ``[efi]`` and ``[legacy]`` sections
"""""""""""""""""""""""""""""""""""""""""""""""""""

These optional top-level sections let the boot firmware of a ``qemu``
machine be switched at runtime with ``mtda-cli target firmware [efi|legacy]``
(``mtda-cli target firmware`` without argument prints the current mode). The
command is not supported for other types of machines.

Switching the firmware is a power sequence: if the target is on, it is
powered off, the firmware is switched (QEMU is restarted with the new
firmware) and the target is powered on again. If the target is off, QEMU is
restarted and the target stays off. The selected mode is stored in
``<state-dir>/qemu-firmware`` (see `qemu machine settings`_) and used when
the agent starts again.

* **[firmware]** section:

  * ``default``: ``efi`` or ``legacy`` [optional]
      Starting firmware mode, used only until a mode has been selected at
      least once via ``mtda-cli target firmware`` (afterwards the mode stored in
      ``<state-dir>/qemu-firmware`` wins). Defaults to ``efi`` if omitted,
      unless only ``[legacy]`` is configured. Setting this to ``efi``
      requires an ``[efi]`` section.

* **[efi]** section:

  * ``pflash_ro``: string [required to select ``efi``]
      Path to the read-only OVMF firmware flash (e.g.
      ``/usr/share/OVMF/OVMF_CODE_4M.fd``).

  * ``pflash_rw``: string [optional]
      Path to the read-write OVMF variable store. Created automatically if
      it does not exist yet.

* **[legacy]** section:

  * ``bios``: string [optional]
      Path to a custom legacy BIOS image. May be omitted entirely — an
      empty (or absent) ``[legacy]`` section selects QEMU's built-in SeaBIOS.

``docker`` machine settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~

The target runs in a docker container named after the machine. Powering the
target on starts the container, creating it first if it does not exist,
powering it off stops it. The container runs ``base-image`` until an image is
written to the shared storage: it is then imported as ``image``, and the
machine recreates the container from it on the next power on. A container
left over with the same name is removed when the agent starts and stops. The
following settings are supported:

* ``name``: string [optional]
    Name of the container (defaults to ``mtda-docker``).

* ``base-image``: string [optional]
    The docker image to run as long as no image was written to the shared
    storage (defaults to ``alpine``). It is pulled when the agent starts.

* ``image``: string [optional]
    The docker image the shared storage is imported as (defaults to
    ``<name>:latest``).

* ``command``: string [optional]
    The command to execute when the container is started (defaults to
    ``sh``).

The machine passes these settings to the ``docker`` console and storage
drivers.

Console settings
----------------

The ``[console.<name>]`` sections configure the consoles for interacting
with the device under test, e.g. a serial console and a second serial port
used by the boot loader. Console names may only use letters, digits, ``_``
and ``-`` (``[console.console]`` is invalid). The console configured in
``[console.default]`` is the default console. Without it, there is no
default console and clients have to name the console to use. A
``[console]`` section is deprecated: it is read as ``[console.default]`` and
a warning is printed.

Data received on each console is logged in its own ring buffer and streamed
to MTDA clients. All console operations (send, wait, read or clear the ring
buffer...) are available for every console: clients select a console by its
name (``mtda-cli console <verb> -n <name>``, ``name`` argument of the ``console_*``
functions) or use the default console. ``mtda-cli console list`` lists the
configured consoles.

The driver of each console is selected with the ``driver`` setting. The
following settings apply to all drivers:

* ``timestamps``: boolean [optional]
    Prefix each line with the time elapsed since the device started to
    output data.

* ``time-from``: string [optional]
    Start prefixing lines with timestamps (counted from then) when this
    string is received.

* ``time-until``: string [optional]
    Stop prefixing lines with timestamps when this string is received.

Options specific to each driver are documented below.

``docker`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``docker`` console driver may only be used with a ``docker`` machine. It
attaches to the terminal of the container: only one ``docker`` console may be
configured. There are no further settings for this driver.

``qemu`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~

The ``qemu`` console driver may only be used with a ``qemu`` machine. Each
``qemu`` console is a serial port of the emulated machine, connected to a
pair of pipes the machine creates. The default console is the first serial
port (``ttyS0``), the ``[console.<name>]`` sections follow in configuration
order. The following settings are supported:

* ``index``: integer [optional]
    Number of the serial port of the console (``0`` for ``ttyS0``), to
    choose the port explicitly. Consoles without ``index`` use the free ports
    in the order given above. Two consoles may not use the same port.

``serial`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``serial`` driver may be used when the device uses a serial console. The
following may be configured:

* ``port``: string [optional]
    Path to the serial device on the host running the MTDA agent (defaults to
    ``/dev/ttyUSB0``). On start-up, the agent waits up to
    ``device-wait-timeout`` seconds (see the ``[main]`` section) for the
    device to appear and fails to start if it is still missing.

* ``rate``: integer [optional]
    The baud rate used by the device to communicate with the MTDA agent. This
    setting defaults to ``115200``.

``telnet`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~

Some power distribution racks also include serial interfaces that are exposed
to remote clients via telnet. Some debug boards may also be attached to custom
hardware designs. The ``telnet`` driver may be used in such configurations and
supports the following settings:

* ``host``: string [optional]
    Hostname of the telnet server (defaults to ``localhost``).

* ``port``: integer [optional]
    The port on which the telnet server is running (defaults to ``23``).

* ``delay``: integer [optional]
    Time interval (in seconds) to wait for before trying to reconnect to the
    telnet server (defaults to 5 seconds).

* ``timeout``: integer [optional]
    Timeout (in seconds) for each connect (defaults to 10 seconds).

``usbf`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~

The ``usbf`` driver adds a serial function to the USB composite device exposed
to the device under test (which sees it as e.g. ``/dev/ttyACM0`` and should
start a login prompt on it). The following settings are supported:

* ``port``: string [optional]
    Path to the serial gadget device on the host running the MTDA agent. Each
    ``usbf`` console gets its own serial function: the port defaults to
    ``/dev/ttyGS<n>``, ``n`` being the number of ``usbf`` consoles configured
    before it (``/dev/ttyGS0`` for the first one).

* ``rate``: integer [optional]
    The baud rate of the serial gadget (defaults to ``9600``).

Keyboard & Mouse settings
-------------------------

The ``[keyboard]`` and ``[mouse]`` sections configure input emulation for the
device under test. The driver is selected with the ``driver`` setting.

``hid`` keyboard driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``hid`` driver emulates keyboard presses via the USB composite gadget:

* ``device``: string [optional]
    Name of the kernel HID device (defaults to ``/dev/hidg0``). The device will
    be created on use.

``qemu`` keyboard driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``qemu`` keyboard driver may only be used with a ``qemu`` machine. This
driver interacts with the emulated keyboard. There are no further settings
for this driver.

``hid`` mouse driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``hid`` driver emulates mouse events via the USB composite gadget:

* ``device``: string [optional]
    Name of the kernel HID device (defaults to ``/dev/hidg1``).

``qemu`` mouse driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``qemu`` mouse driver may only be used with a ``qemu`` machine. This
driver interacts with the emulated mouse. There are no further settings for
this driver.

Power settings
--------------

MTDA powers the device on and off with the power of its machine (see
`Machine settings`_):

* ``qemu`` and ``docker`` machines switch the power of the target
  themselves (the QEMU process is paused and resumed, the container stopped
  and started): they need no power section.

* ``physical`` machines are powered by the power outlets following the
  device (``follow = yes``, see `Power outlets`_). Without following
  outlets, the power of the device is not controlled by MTDA: the device is
  assumed to be on.

Powering the device on or off runs its lifecycle. The services and drivers of
MTDA (console logging, shared storages, USB functions, power outlets...) take
part in it through hooks run in the same order (the configuration order for
power outlets) when the device is started and when it is stopped:

* powering on: the hooks run before starting the device, the machine
  switches the target on (``qemu`` and ``docker`` machines), the power
  outlets following the device are switched on, the hooks run after
  starting the device, then the ``power on`` script (see the ``[scripts]``
  section);
* powering off: the ``power off`` script, the hooks run before stopping
  the device, the power outlets following the device are switched off, the
  machine switches the target off, then the hooks run after stopping the
  device.

A failure while powering the device on (a service that is not ready, the
machine or a power outlet that cannot be switched, the ``power on`` script
raising...) ends the power on: the device is then powered off completely
(including the ``power off`` script) and the power on fails. A failure while
powering the device off is reported, the other steps are run anyway.

Changes of the power of the device are published as ``TARGET <status>``
events (e.g. ``TARGET ON``). MTDA powers the device off when it starts and
when it stops, running the whole power off sequence even if the device is
already off.

MTDA reads the power status of the device (``qemu`` and ``docker``
machines) and of all power outlets every 30 seconds to detect changes made
outside of MTDA, e.g. when a power switch is operated manually or by another
tool, and before it switches the device. Reading the power status (e.g.
``mtda-cli target status``) returns the status recorded in the agent state
without querying the machine or the power controllers. When a change is
detected, MTDA publishes the new power status (``TARGET`` and ``POWER``
events) and notifies its services, but does not run the power on/off
sequence since the device was not powered on or off by MTDA. Power
operations in progress are never reported as outside changes. Each status
check invokes the power controllers: with drivers running commands (e.g.
``shellcmd``) or network power controllers (e.g. ``pduclient``), a process
is spawned or a request sent every 30 seconds.

When the device cannot be powered off, MTDA leaves its services (e.g. the USB
functions) as they are since the device may still be on. When this happens
as MTDA starts, MTDA fails to start: the service is restarted by systemd
until the device could be powered off. When this happens as MTDA stops, the
failure is reported and MTDA stops anyway.

Power outlets
~~~~~~~~~~~~~

``[power.<name>]`` sections configure power outlets: the power controllers
of the device (e.g. its power supplies) and of equipment used with it such
as a debug probe, a USB hub or a fan. Outlet names may only use letters,
digits, ``_`` and ``-`` (``[power.power]`` is invalid). Each outlet has its
own driver. A ``[power]`` section is deprecated: it is read as
``[power.default]`` and a warning is printed.

Outlets following the device are taken into account for its power status,
whatever they power: equipment switched with the device (e.g. a fan) counts
for the power status of the device as well. Use ``follow = no`` for
equipment that does not power the device and is switched by hand (e.g. a
debug probe).

Changes of the status of an outlet are published as ``POWER <name>
<status>`` events (e.g. ``POWER probe ON``). Outlets may always be switched
on their own, whatever the power of the device, by sessions that are not
locked out of the device: ``mtda-cli power on|off|toggle|status -n <name>``
(``power_on``, ``power_off``, ``power_toggle`` and ``power_status``
functions of the API). ``mtda-cli power list`` lists the outlets, whether
they follow the device and their status. Outlets do not run the power
sequence nor the idle power off and do not track the uptime. The following
settings apply to all outlets:

* ``follow``: boolean [optional]
    Whether the outlet follows the device (defaults to ``yes``). Outlets
    following the device are switched on after it was started and off
    before it is stopped (by ``qemu`` and ``docker`` machines), in
    configuration order: an outlet that cannot be switched fails the power
    on or off of the device, whatever the type of machine. The power status
    of the device is derived from them and they make the power of a
    ``physical`` machine controllable. Outlets that do not follow the
    device are only switched by hand: they are left as they are when MTDA
    starts or stops and by the idle power off, and are never taken into
    account for the power status of the device.

* ``retries``: integer [optional]
    Number of attempts of the power controller to switch the outlet on or
    off before reporting a failure (defaults to ``3``). Attempts are made one
    after the other, timeouts are left to the driver. An attempt succeeds if
    the power controller then reports the requested status (the value
    returned by the driver when switching is ignored).

Outside of a power sequence (e.g. when a following outlet is switched with
``mtda-cli power`` or when a change made outside of MTDA is detected), the
power status of the device is derived from the status of the machine
(``qemu`` and ``docker`` machines) and of the following outlets:

=================================  ==========================
Following outlets (and machine)    Power status of the device
=================================  ==========================
any ``UNSURE``                     ``UNSURE``
otherwise any on                   ``ON``
all off                            ``OFF``
=================================  ==========================

Without following outlets on a ``physical`` machine, the recorded status is
kept. A status derived this way means the device was powered on or off
without the power sequence: only the services of MTDA learn the new status.
MTDA cannot protect the shared storages attached to a device powered on
this way: a shared storage following the device is not attached to it (nor
switched back to the host when the device is detected to be off) and the
uses in progress of a storage that cannot be hotplugged (e.g. a mount) are
not ended; it may not be used anymore once the device was detected to be
on.

Example of a PC with redundant power supplies and a debug probe::

    [power.psu1]
    driver = gpio
    gpio = gpiochip0@201

    [power.psu2]
    driver = gpio
    gpio = gpiochip0@202

    [power.probe]
    driver = usbrelay
    lines = HURTM_1
    follow = no

``mtda-cli target on`` switches ``psu1`` then ``psu2`` on, the debug probe
is left as it is (``mtda-cli power on -n probe``). To test the outage of a power
supply while the device keeps running::

    $ mtda-cli power off -n psu2
    $ mtda-cli target status
    ON
    $ mtda-cli power on -n psu2

Switching both power supplies off powers the device off (``TARGET OFF``).

Driver-specific settings are detailed below.

``aviosys_8800`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``aviosys_8800`` driver supports the USB controller power outlet from
Aviosys. The following settings are supported:

* ``pid``: integer [optional]
    The USB product ID of the power outlet (defaults to ``2303``).

* ``vid``: integer [optional]
    The USB vendor ID of the power outlet (defaults to ``067b``).

``anel`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``anel`` driver supports the UDP API of the Ethernet controlled power strips
from Anel. The following settings are supported:

* ``host``: string [required]
    The IP or hostname of the power strip.

* ``plug``: integer [required]
    The number of the plug used.

* ``user``: string [optional]
    The username as configured in the web interface (defaults to ``admin``).

* ``password``: string [optional]
    The password as configured in the web interface (defaults to ``anel``).

* ``port_in``: integer [optional]
    The receive port of the UDP api as configured in the web interface
    (defaults to ``77``).

* ``port_out``: integer [optional]
    The send of the UDP api as configured in the web interface
    (defaults to ``75``).

``gpio`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~

The ``gpio`` driver may be used to control a simple electric relay using GPIO
lines from the system running the MTDA agent. The following settings are
supported:

* ``gpio``: string [required]
    Specify the GPIO line(chip) and pin number which will be used to control the relay.
    Format: <gpiochipx>@<pin>
    If multiple GPIO lines and pins are used separate the entries using ','.

* ``enable``: string [optional]
    If the relay enable trigger is ``high`` or ``low``. Defaults to ``high``.

    Example::

        # For single GPIO line
        gpio = gpiochip0@201
        enable = high
        # For multiple GPIO lines
        gpio = gpiochip0@201,gpiochip1@11,gpiochip0@203

``pduclient`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``pduclient`` driver may be used to let a LAVA instance control the power
of the device attached to MTDA. The following settings are supported:

* ``daemon``: string [required]
    Determines the hostname of the hostname which is running ``lavapdu-listen``
    to which the MTDA agent can connect to and send power commands.

* ``hostname``: string [required]
    The PDU which will run power commands sent by the MTDA agent.

* ``port``: string [required]
    Comma-separated list of ports on the specified PDU to which the device is connected.
    Ports are powered on and off in the order listed.

    Example::

        port = 1
        port = 1,2

``shellcmd`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``shellcmd`` driver may be used to control power switch with custom shell
commands, e.g. curl requests:

* ``on-cmd``: string [required]
    Power-on shell command. The return code should be 0 on success.

* ``off-cmd``: string [required]
    Power-off shell command. The return code should be 0 on success.

* ``check-on``: string [required]
    Shell command to check the power state. Should return 0 if power is on, 1
    if it is off. Any other return code is interpreted as error.

``usbrelay`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``usbrelay`` driver may be used to control USB HID relays attached to the
system running the MTDA agent. The following settings are supported:

* ``lines``: string [required]
    Comma separated list of lines to toggle relays driving power of
    the device.

Shared storage settings
-----------------------

The ``[storage.<name>]`` sections configure the shared storage devices that
may be used either from the device under test or from the host running the
MTDA agent, e.g. a SD card the device boots from and a USB drive holding
data. Storage names may only use letters, digits, ``_`` and ``-``
(``[storage.storage]`` is invalid). The storage configured in
``[storage.default]`` is the default storage. Without it, there is no default
storage and clients have to name the storage to use. A ``[storage]`` section
is deprecated: it is read as ``[storage.default]`` and a warning is printed.

Each storage has its own driver, settings and state: it is swapped,
written and mounted independently from the others, and
different sessions may use different storages at the same time. Clients select
a storage by its name (``mtda-cli storage <verb> -n <name>``, ``name`` argument of
the ``storage_*`` functions) or use the default storage. ``mtda-cli storage
list`` lists the configured storages. Storage events name the storage they
are about: ``STORAGE <name> <status> [details]``.

The resources of the host used by a storage are named after it: no suffix
for the default storage (``[storage.default]``), ``-<name>`` for the others. Its
partitions are mounted below ``/media/mtda/storage`` (or
``/media/mtda/storage-<name>``): partition ``N`` on ``p<N>``, an
unpartitioned storage on ``disk``. When it is mounted by a client (``storage
mount``), it is served by ``qemu-nbd`` on the UNIX socket
``/run/mtda/nbd/storage.sock`` (or ``storage-<name>.sock``) and its NBD
traffic is tunneled through the gRPC connection of the client: no other port
is used.

MTDA does not arbitrate the use of a storage between sessions: several
sessions may use it (write an image to it, mount it on the host or a client,
copy files (``storage copy``, its partitions being mounted below
``/run/mtda/copy`` meanwhile), read its layout, swap it, commit or roll back
its changes...) at the same time, avoiding conflicting operations is up to
them. A session needing exclusive access to the storages locks the target
(see the target lock in :doc:`usage`): the calls of the other session keys,
their client mounts (exports) included, are then ended. The partitions
mounted on the host (``storage mount --on-agent``) are shared by all the
sessions and stay mounted until ``storage umount`` unmounts them (for
everyone), the target is powered on (see ``hotplug`` below) or the agent
stops. A client mount lasts until the client unmounts it or its connection
to the agent is lost, the write of an image until the storage is closed.

The agent accesses the medium of the storages (the block device or image
file attached to the host) with ``qemu-nbd`` (from ``qemu-utils``) and the
``nbd`` kernel module, loaded with partition support (``max_part=16``) if
needed: ``raw`` and ``qcow2`` images are written, inspected, mounted,
exported and copied to or from whatever their format. A module loaded
without partition support is reloaded unless one of its devices is in use
(an error is reported then). The NBD devices and exports of the agent are
recorded in ``/run/mtda/nbd``: those left behind by an agent that did not
stop properly (they keep the media locked) are released when it starts.

The driver of each storage is selected with the ``driver`` setting. The
following settings apply to all drivers:

* ``hotplug``: boolean [optional]
    Whether the shared storage may be swapped between the host and the device
    while the device is on. Only drivers able to swap the storage at run-time
    may be hotplugged; the default depends on the driver:

    ============  =============  =======
    Driver        Hotplug        Default
    ============  =============  =======
    ``docker``    not supported  ``no``
    ``qemu``      supported      ``yes``
    ``samsung``   supported      ``no``
    ``usbf``      supported      ``no``
    ``usbsdmux``  supported      ``no``
    ============  =============  =======

    Setting ``hotplug = yes`` for a driver that does not support it is
    reported as an error and ignored.

    A shared storage that is not hotplugged may only be used (swapped,
    written, mounted, copied to or from...) while the device is known to be
    off: its operations are refused (``shared storage cannot be used while
    the target is on``) while the device is on, while its power status is
    unknown (e.g. when the power controller failed or when the agent
    starts) and while it is being powered on or off (``... while the target
    is busy (<transition>)``). Powering the device on unmounts the
    partitions mounted on the host (``storage mount --on-agent``) and stops
    the write of an image in progress, whether the storage follows the
    device or not; client mounts and copies in progress break.

    A hotplugged shared storage may be used and swapped while the device is
    on, e.g. to replace data used by a running device.

    .. warning::
       MTDA cannot know whether the running device uses the shared storage
       (e.g. if it is mounted). Swapping a shared storage in use crashes the
       software using it and may corrupt its content: only hotplug storage
       the device does not boot from and make sure it is not in use before
       swapping it.

    The ``usbf`` driver provides the shared storage to the device as a
    removable USB drive: when hotplugged, its medium is inserted and ejected
    while the device is on and the device sees a drive without medium while
    the shared storage is attached to the host. Swapping it to the host is
    refused while the device prevents the removal of the medium (Linux does
    so while the drive is in use, e.g. mounted), but not while it is used by
    the firmware of the device (e.g. while booting from it).

    MTDA tracks the power status of the device from its own power operations
    and detects changes made outside of MTDA within 30 seconds (see `Power
    settings`_).

* ``follow``: boolean [optional]
    Whether the shared storage follows the device (defaults to ``yes``). A
    storage following the device is attached to it before it is powered on
    (if it was attached to the host) and switched back to the host after it
    was powered off: powering the device on fails when the storage cannot
    be attached to the device, the power off is reported as failed when the
    storage cannot be switched back to the host (the device is off anyway).
    As the device is off, the storage is switched back to the host even if
    the device did not release it (e.g. a ``usbf`` medium it still had
    mounted, with the ``forced_eject`` attribute of the kernel, Linux 5.19
    or later).
    A storage that does not follow the device is only swapped by hand
    (``storage host`` and ``storage target``): it is left where it is when
    the device is powered on or off.

    Storages only follow the device when MTDA powers it on or off (``target
    on|off|toggle``, the API, scripts, the idle power off, the power off
    after a failed power on and the power off when the agent stops). They
    are not moved when the agent starts (although it powers the device off)
    nor when a change of the power of the device made outside of MTDA is
    detected.

    ``follow`` and ``hotplug`` are independent:

    ==========  ===========  ==============================================
    ``follow``  ``hotplug``  Behaviour and use case
    ==========  ===========  ==============================================
    ``yes``     ``no``       Attached to the device at power on, back to the
                             host at power off, locked while the device is
                             on: the device boots from the shared storage
                             (default of most drivers).
    ``no``      ``no``       Left where it is, locked while the device is
                             on: e.g. the device boots from its local disk
                             while the storage is attached to the host.
    ``no``      ``yes``      Never moved automatically, may be swapped at
                             any time: a data disk swapped while the device
                             runs (``configs/qemu.ini``).
    ``yes``     ``yes``      Attached to the device at power on, back to the
                             host at power off, may be swapped while the
                             device is on: only if the device does not
                             depend on it while running.
    ==========  ===========  ==============================================

* ``sync-interval``: size [optional]
    Amount of data written to the shared storage by ``storage write``
    between two syncs of its medium (defaults to ``64MiB``, ``0`` disables
    the periodic syncs: the image is only synced when its write ends).
    Blocks skipped with a ``bmap`` file count as written. A unit suffix is
    required (e.g. ``16MiB``, ``1GiB``). Not used by the ``docker``
    driver.

    Without periodic syncs, the data of the image accumulates in the page
    cache of the host running the agent (up to a fifth of its memory) and
    is only written to the medium when the write ends: the agent then waits
    until all of it reached the medium (which may take a minute on a slow
    medium), the progress reported runs ahead of what is on the medium and
    stopping a write takes as long. Syncing every ``sync-interval`` bounds
    the data pending at the end of a write (and the memory it uses) at the
    cost of some throughput: larger intervals write faster, smaller ones
    end (or stop) writes sooner. A sync failure fails the write.

Driver-specific settings are detailed below.

``docker`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``docker`` storage driver may only be used with a ``docker`` machine. A
root file system (tarball) written to the shared storage is imported as the
``image`` of the machine (see `docker machine settings`_): the machine
recreates the container from it on the next power on. The
shared storage may only be swapped while the target is off, so the target
must be off to write to it. A single storage may use this driver: the agent
refuses to start otherwise. There are no further settings for this driver.

``qemu`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~

The ``qemu`` driver may only be used with a ``qemu`` machine. It attaches
the shared storage to the emulated machine as a USB mass storage device
(attached again on the next power on if QEMU was restarted to switch the
firmware). The following settings are supported:

* ``device``: string [optional]
  Block device or image file (``raw`` or ``qcow2``) to be used as virtual USB
  mass storage (defaults to ``usb-storage.img``, ``usb-storage-<name>.img``
  for ``[storage.<name>]``, in ``<state-dir>``, which defaults to
  ``/var/lib/mtda``). A ``raw`` image of ``size`` is created if the file does
  not exist.

* ``name``: string [optional]
  Identifier of the USB mass storage device in QEMU (defaults to
  ``usb-storage``, ``usb-storage-<name>`` for ``[storage.<name>]``).

* ``cow``: string [optional]
  Path to the ``qcow2`` image where changes happening at run-time will be
  written to (created on top of ``device`` if it does not exist). These
  changes may be written to ``device`` using `storage commit` or reverted
  with `storage rollback`. Images are written to ``device`` (the changes are
  then dropped) while the storage is mounted, inspected and copied to or
  from through the ``qcow2`` image.

* ``size``: size [optional]
  Size of the image file of ``device`` when created (defaults to ``1GiB``),
  i.e. the size of the storage seen by the target. A unit suffix is required
  (e.g. ``32GiB``, ``512MiB``). Existing files are preserved with their
  current size, block devices are used as they are.

``samsung`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``samsung`` driver supports both SD Mux and SD Wire and may used to share
a SD card between the DUT and host. The following settings are supported:

* ``device``: string [optional]
  Block device for the shared storage as seen on the host (defaults to
  ``/dev/sda``)

* ``serial``: string [optional]
  Identifier of the sdmux/sdwire device to use. Use ``sd-mux-ctrl`` to list
  available devices. When not specified, the first device is auto-detected.

``usbsdmux`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``usbsdmux`` driver supports SD card switcher based on the Microchip
USB2642 card reader chip. A tool with this name is available for several
distributions and via pip. The following settings are supported:

* ``device``: string [optional]
  Block device for the shared storage as seen on the host (defaults to
  ``/dev/sda``)

* ``control-device``: string [optional]
  Control device used for talking to the switcher on the host (defaults to
  ``/dev/sg0``)

``usbf`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``usbf`` driver adds a Mass Storage function to the USB composite
configuration to expose either a file or a physical device or partition to
the DUT as a Mass Storage device. Each ``usbf`` storage gets its own function
(``mass_storage.usb<n>``, ``n`` following the configuration order of the
``usbf`` storages): their media are inserted and ejected independently. The
copy-on-write devices of a storage are named ``mtda-base`` and ``mtda-cow``
(``mtda-base-<name>`` and ``mtda-cow-<name>`` for ``[storage.<name>]``). The
following settings are supported:

* ``device``: string [required]
  Block device or image file for the shared storage as seen on the host.
  Paths below ``/dev`` are block devices: on start-up, the agent waits up to
  ``device-wait-timeout`` seconds (see the ``[main]`` section) for them to
  appear and fails to start if they are still missing. Other paths are
  ``raw`` image files (created with ``size`` if they do not exist) exposed
  through a loopback device: writes of the target cannot make the file grow
  and leave the host without free space. Images written with ``storage
  write`` are written to the file, which then grows if they are larger.

* ``cow``: string [optional]
  Block device or file to receive writes to the shared storage in lieu of
  ``device``. Changes may be either committed or reverted. Like ``device``,
  the agent waits for block devices on start-up (see
  ``device-wait-timeout``). A file is created on start-up if it does not
  exist (sparse, as large as ``device``) and exposed through a loopback
  device. Images written with ``storage write`` bypass the copy-on-write
  layer: its changes are dropped and it is removed while the image is
  written to ``device`` (no data is copied to ``cow``), then created again
  (empty) once the image is closed.

* ``size``: size [optional]
  Size of the image file of ``device`` when created (defaults to ``1GiB``),
  i.e. the size of the storage seen by the target. A unit suffix is required
  (e.g. ``32GiB``, ``512MiB``). Existing files are preserved with their
  current size, block devices are used as they are.

Network settings
----------------

The ``[network]`` section configures a controllable network link between the
agent and the device under test. The driver is selected with the ``driver``
setting. Driver-specific settings are detailed below.

``usbf`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~

The ``usbf`` driver adds a CDC NCM (Network Control Model) function to the USB
composite device exposed to the DUT. NCM is supported by the ``cdc_ncm``
driver on Linux and natively on Windows 10 (1903 and later) and macOS. The
following settings are supported:

* ``dhcp``: boolean [optional]
  Whether to offer an IPv4 address to the Device Under Test
  (defaults to ``true``)

* ``forward``: string [optional]
  A comma separated list of NAT forwarding rules from the agent to the Device
  Under Test. Each rule is of the form `<protocol>:<agent-port>:<device-port>`
  with `protocol` being either `tcp` or `udp`. Example:
  `tcp:2222:22,tcp:8080:80` to forward SSH and HTTP requests received on ports
  `2222` and `8080` respectively to ports `22` and `80` on the Device.

* ``gateway``: boolean [optional]
  Whether to act as a gateway and forward traffic from the Device Under Test
  to remote (e.g. Internet) hosts (defaults to ``true``)

* ``ipv4``: string [optional]
  The IPv4 address to be set when the network interface is brought up
  (defaults to ``192.168.7.1/24``)

* ``peer``: string [optional]
  The IPv4 address of the Device Under Test. (defaults to the next IPv4 address
  after the address set with the `ipv4` setting).

Timeout settings
----------------

The ``[timeouts]`` section allows various timeouts to be configured.
Timeout values in this section are specified in **minutes** unless stated
otherwise.

* ``lock``: integer [optional]
  Timeout in minutes (1 to 240, defaults to ``30``).
  Sets the default duration of the exclusive DUT lock. The target lock uses a
  fixed deadline: client activity does not extend it. Re-locking with the same key
  before the deadline expires re-arms the deadline. When the deadline expires or
  the target is unlocked, the exclusive lock is released (and the ``power``
  timeout starts if no session is active).

* ``power``: integer [optional]
  Timeout in minutes (defaults to ``60``).
  Automatically powers off the DUT when no active client sessions remain for
  this duration. When the last session disconnects or expires, MTDA arms an idle
  timer and shuts down the target once it elapses to save power and protect
  hardware; set to ``0`` to disable auto-power-off entirely. The timer is
  suspended while the target is locked: it restarts with the full timeout once
  the lock ends, so a locked target stays on until its lock ended for this
  duration (each lock lasting at most 240 minutes unless renewed).

* ``session``: integer [optional]
  Timeout in minutes (defaults to ``5``).
  Specifies the duration of client inactivity before a session is marked
  inactive and removed. Periodic interactions (such as sending console input or
  remote API calls) keep the session alive; once all sessions expire, the idle
  power-off countdown begins (not while the target is locked). A session
  active within this duration also prevents other keys from locking the
  target without ``--force``.

Video capture settings
----------------------

The ``[video]`` section configures a video capture device to stream the
contents of the device display. The driver is selected with the ``driver``
setting. Driver-specific settings are detailed below.

``qemu`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~

The ``qemu`` driver may only be used with a ``qemu`` machine. It may be used
with clients supporting the RFB (VNC) protocol (see ``mtda-cli video view``),
relayed to the VNC port of the machine (``vnc`` setting of the ``[machine]``
section). The following settings are supported:

* ``sink``: string [optional]
  GStreamer sink element to be used on the client-side for rendering

The ``url()`` method of the driver will return the GStreamer pipeline
to be used on the client side.

``ustreamer`` driver settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``ustreamer`` driver captures and streams video using ``ustreamer``:

* ``device``: string [optional]
    Video device to grab images from (defaults to ``/dev/video0``). On
    start-up, the agent waits up to ``device-wait-timeout`` seconds (see the
    ``[main]`` section) for the device to appear and fails to start if it is
    still missing.

* ``port``: integer [optional]
    HTTP port to serve the stream on (defaults to ``8080``), only on the
    loopback interface. The video is shown with ``mtda-cli video view`` (or the
    web UI): the agent serves the MJPEG stream to VNC clients (sending their
    keyboard and mouse input to the target).

* ``resolution``: string [optional]
    Resolution of the video stream (defaults to ``1280x780``).

* ``executable``: string [optional]
    Path or name of the ``ustreamer`` binary (defaults to ``ustreamer``).

* ``www``: string [optional]
    Path to static web assets to serve.

