Development
===========

Contributions are welcome from anyone. This section provides guidelines for
setting up your environment to run a development copy of MTDA on your system
without requiring special hardware either using Docker or KVM.

Docker
~~~~~~

Docker is a popular container technology and it may be used as a virtual test
platform to develop general purpose tests or APIs for MTDA.

MTDA requires several Python packages, it is recommended to install them using
``pip`` and under your user to leave your system intact. Use ``apt`` to install
``pip``::

    $ sudo apt-get install -y python3-pip

and modify your environment to have the shell look for programs in
``$HOME/.local/bin``::

    $ echo 'export PATH=$HOME/.local/bin:$PATH' >> ~/.bashrc

The docker engine may be installed as follows on Debian::

    $ sudo apt-get install -y docker.io
    $ sudo /sbin/adduser $USER docker
    $ sudo systemctl enable docker
    $ sudo systemctl start docker

It is recommended to leave your session and start a new one if your user account
did not belong to the ``docker`` group before. You may then check if docker is
up and running::

    $ docker images

You may then get a copy of the MTDA code with::

    $ git clone https://github.com/siemens/mtda

and required Python packages and MTDA may be installed with::

    $ cd mtda
    $ pip3 install --user .

A configuration file is then needed for MTDA to use the various ``docker``
drivers using the ``MTDA_CONFIG`` environment variable.

The agent may then be started with::

    $ export MTDA_CONFIG=$PWD/configs/docker.ini
    $ export PYTHONPATH=$PWD
    $ ./mtda-service -n

Use a different shell to start a client session::

    $ cd mtda
    $ export MTDA_CONFIG=$PWD/configs/docker.ini
    $ export PYTHONPATH=$PWD
    $ ./mtda-cli target on
    $ ./mtda-cli

The container should be running. Hit return to get a shell prompt and run any
shell commands available in the container selected in your ``MTDA_CONFIG``
file.

Agent state and operations
--------------------------

The agent runs operations of several clients concurrently (each RPC is
served by its own thread, the status of the power is polled by a timer).
Their state is shared as follows (see ``mtda/state.py``):

* **Agent state** (``AgentState``): a thread-safe receiver of simple values,
  the power status of the target (and since when it is on), whether a power
  operation is in progress, its boot firmware, the target lock and the idle
  power off (timeouts and deadline). The services set and read them as
  properties protected by a single lock, held only while a value is read or
  written: the state holds no logic, never waits and publishes no event.
* **Operations** on a resource are serialized by the service owning it with
  an ``OperationLock``: the power of the machine (``mtda/machine/power.py``)
  for the power of the target, each power service
  (``mtda/services/power.py``) for its outlet. An operation waits up to
  ``STATE.WAIT_TIMEOUT`` for the lock (then fails as busy) and fails at once
  when its thread holds the lock already (e.g. a power script powering the
  target on). The status poller does not wait: it skips a resource while an
  operation switches it. No lock is held while hooks or scripts run, other
  than the operation lock of the resource being switched: power scripts may
  read the status of the target and switch outlets.
* **Per-name values** are held by their services: the status of an outlet
  by its power service, the location (host or target) of a storage by its
  storage service.
* **Events** are published by the owner of a change, once it was made and
  only if the value changed (see :ref:`events`).

Reading a status (e.g. ``target status``) returns the value recorded so far
without waiting for an operation in progress.

Writing a USB function driver
-----------------------------

Drivers implemented as a function of the USB composite gadget of the agent
(``console``, ``storage`` and ``network`` ``usbf``, ``keyboard`` and ``mouse``
``hid``) derive from the ``UsbFunction`` mixin (``mtda/support/usb.py``) in
addition to the base class of their subsystem. The gadget is part of the
machine (``mtda/machine``), not of a service: drivers never access it
directly.

* **Declare** the function in ``usb_function()``: return a declaration
  (``ConsoleFunction(name)``, ``StorageFunction(name, medium_path)``,
  ``NetworkFunction()``, ``KeyboardFunction()`` or ``MouseFunction()``).
  It is plain data that only depends on the configuration of the driver;
  ``configure()`` has no side effect on the gadget.
* **Use the handle** given to ``bind_usb(handle)`` (kept as ``self.usb``).
  Once all drivers are configured, ``Machine.load()`` builds the gadget from
  the declarations (conflicting declarations, e.g. two keyboards, fail the
  load) and binds each driver to the handle of its function: the serial port
  of a console (``tty``), ``set_medium()`` / ``attached`` for a storage, the
  configfs directory of the network function (``path``) or the node of a HID
  function (``device``). Override ``bind_usb()`` (calling ``super()``) to
  derive defaults from the handle.
* **React** to the gadget in ``gadget_installed()`` and ``gadget_removed()``.
  The power of the machine installs the gadget after the
  ``before_target_start()`` hooks and before the target is powered on, then
  calls ``gadget_installed()`` (a failure fails the power on). Once the target
  is powered off (or the power on failed), after the ``after_target_stop()``
  hooks, it calls ``gadget_removed()`` then removes the gadget:
  ``gadget_removed()`` may be called without ``gadget_installed()`` and must
  tolerate partial setups. Whatever keeps a function busy (e.g. open file
  descriptors of a serial port) must be released before the gadget is
  removed.

For instance, a HID keyboard::

    class HidKeyboardController(UsbFunction, KeyboardController,
                                driver='hid'):

        def usb_function(self):
            return KeyboardFunction()

        def bind_usb(self, handle):
            super().bind_usb(handle)
            if self.dev is None:
                self.dev = handle.device

        def gadget_removed(self):
            self.idle()

Release Process
---------------

There are certain steps that needs to be done when making a release. This
checklist here serves as guidance to the one in charge of making a new release.
Roughly start with this 2-3 weeks before the targeted release date.

+------+---------------------------------------------------+------------+
| When | Action                                            | Example    |
+======+===================================================+============+
| -3w  | Create -tc1 tag                                   | v0.16-tc1  |
+------+---------------------------------------------------+------------+
| -3w  | Inform maintainers about upcoming release         |            |
+------+---------------------------------------------------+------------+
| -1w  | Collect ``Tested-by:`` tags                       |            | 
+------+---------------------------------------------------+------------+
| -1w  | Draft ``debian/changelog``                        |            |
+------+---------------------------------------------------+------------+
| -1w  | Create -rc1 tag                                   | v0.16-rc1  |
+------+---------------------------------------------------+------------+
|  0d  | Create release tag                                | v0.16      |
+------+---------------------------------------------------+------------+
|  0d  | Move open issues to next milestone                |            |
+------+---------------------------------------------------+------------+
|  0d  | Send release announcement                         |            |
+------+---------------------------------------------------+------------+
|  0d  | Create new version in ``debian/changelog``        |            |
|      | suffixed with "-0" (e.g. 0.18-0)                  |            |
+------+---------------------------------------------------+------------+

GitHub actions will build the final release tag and upload artifacts such as
Debian packages to fury.io and Ubuntu packages to our PPA.
