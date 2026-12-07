# ---------------------------------------------------------------------------
# Interactive console of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# The terminal is in raw mode while the console is open: the output is
# written with print() and '\r\n' line endings, not with click.echo().

import socket
import sys

from mtda import __version__
from mtda.cli.commands.console import console_group, console_option, \
    select_console
from mtda.cli.commands.target import lock_details, lock_record
from mtda.cli.errors import CliError, describe, in_use_by, lock_hint
from mtda.cli.options import pass_context
from mtda.cli.output import ProgressOutput, format_uptime, human_bytes

HELP = (
    "\r\n*** Console help ***\r\n"
    "  b: send console to pastebin\r\n"
    "  c: toggle screen capture\r\n"
    "  h: print this help message\r\n"
    "  i: print target info\r\n"
    "  l: lock target (ends the calls of other sessions)\r\n"
    "  m: switch to next console\r\n"
    "  o: toggle power outlet on/off (choose one if several)\r\n"
    "  p: toggle target on/off\r\n"
    "  q: quit\r\n"
    "  s: toggle storage between target/host (choose one if no default)\r\n"
    "  t: toggle prefix console log with timestamp\r\n"
    "  u: unlock target\r\n"
    "\r\n"
)


class InteractiveConsole:
    """Console of the target open for interactive use: keys are sent to the
    active console, keys typed after the prefix key are menu keys (see
    HELP)."""

    def __init__(self, client, agent, name=None):
        self.client = client
        self.agent = agent
        # agent as shown to the user (e.g. the SSH host when tunnelling)
        self.name = name or agent
        self.screen = ProgressOutput()
        self.consoles = []
        self.active = None
        self.exiting = False

    def run(self, name=None):
        client = self.client
        lock = lock_record(client)
        if lock['locked'] and not lock['mine']:
            raise CliError(f"the target is locked by {lock['owner']} "
                           f"{lock_details(lock)}; the owner must unlock it")
        self.consoles, self.active = select_console(client, name)

        # Print target information
        if sys.stdin.isatty():
            self.target_info()

        # Connect to the consoles
        client.console_remote(self.agent, self.screen, names=self.consoles,
                              active=self.active)
        client.console_init()

        # Get prefix key (as bytes for comparison with getkey() return value)
        prefix_key = None
        if sys.stdin.isatty():
            pk = client.console_prefix_key()
            if pk is not None:
                prefix_key = pk.encode("utf-8") if isinstance(pk, str) else pk

        # Input loop
        try:
            while self.exiting is False:
                c = client.console_getkey()
                if prefix_key is not None and c == prefix_key:
                    self.menu_key(client.console_getkey())
                else:
                    client.console_send(c, True, name=self.active)
        finally:
            # stop streaming before exiting (and closing the SSH tunnel)
            client.console_remote(None, None)

        print("\r\nThank you for using MTDA!\r\n\r\n")

    def menu_key(self, c):
        client = self.client
        name = self.active
        if isinstance(c, bytes):
            c = c.decode("latin-1")
        if c == 'b':
            self.pastebin()
        elif c == 'c':
            if self.screen.capture_enabled() is False:
                self.screen.print(b"\r\n*** Screen capture started... ***\r\n")
                self.screen.capture_start()
            else:
                self.screen.capture_stop()
                self.screen.print(b"\r\n*** Screen capture stopped ***\r\n")
        elif c == 'h':
            client.console_print(HELP, name=name)
        elif c == 'i':
            self.target_info()
        elif c == 'l':
            self.lock()
        elif c == 'm':
            self.next_console()
        elif c == 'o':
            self.power_toggle()
        elif c == 'p':
            previous_status = client.target_status()
            client.target_toggle()
            new_status = client.target_status()
            if previous_status != new_status:
                client.console_print(
                    f"\r\n*** Target is now {new_status} ***\r\n", name=name)
        elif c == 'q':
            self.screen.capture_stop()
            self.exiting = True
        elif c == 's':
            self.storage_swap()
        elif c == 't':
            client.toggle_timestamps(name=name)
        elif c == 'u':
            self.unlock()

    def message(self, message):
        self.client.console_print(f"\r\n*** {message} ***\r\n",
                                  name=self.active)

    def lock(self):
        """Lock the target, forcing the lock when sessions of other keys use
        the target (their calls are ended) with a warning naming them.
        Reports why it was not locked (locked by another key, key
        required...) on the console."""
        client = self.client
        users = None
        try:
            try:
                locked = client.target_lock()
            except Exception as e:
                users = in_use_by(describe(e))
                if users is None:
                    raise
                locked = client.target_lock(force=True)
            if locked is True:
                if users is not None:
                    self.message(f"warning: target was in use by {users}; "
                                 "their calls and streams were ended")
                self.message("Target was locked")
                return
            lock = lock_record(client)
        except Exception as e:
            message = describe(e)
            if message is None:
                raise
            hint = lock_hint(message)
            if hint is not None:
                message = f"{message}\r\n{hint}"
            self.message(message)
            return
        if lock['mine']:
            self.message(f"the target is already locked by this session "
                         f"({lock['owner']}) {lock_details(lock)}")
        elif lock['locked']:
            self.message(f"the target is already locked by {lock['owner']} "
                         f"{lock_details(lock)}")
        else:
            self.message("the target could not be locked")

    def unlock(self):
        """Unlock the target, reporting why it was not unlocked (not locked,
        locked by another key...) on the console."""
        client = self.client
        try:
            if client.target_unlock() is True:
                self.message("Target was unlocked")
                return
            owner = client.target_owner()
        except Exception as e:
            message = describe(e)
            if message is None:
                raise
            self.message(message)
            return
        if owner is None:
            self.message("the target is not locked")
        else:
            self.message(f"the target is locked by {owner}")

    def next_console(self):
        """Switch to the next console (in configuration order)."""
        if len(self.consoles) < 2:
            return
        ndx = self.consoles.index(self.active)
        self.active = self.consoles[(ndx + 1) % len(self.consoles)]
        self.screen.print(
            f"\r\n*** Console: {self.active} ***\r\n".encode("utf-8"))
        self.client.console_select(self.active)

    def choose(self, label, entries):
        """Name of the entry chosen with a key in a numbered list of the
        (name, description) entries, shown as "<label>: 1) <description>
        ...": the only entry without asking, None if cancelled."""
        entries = entries[:9]
        if len(entries) == 1:
            return entries[0][0]
        choices = '  '.join(f'{i}) {description}'
                            for i, (_, description) in enumerate(entries, 1))
        self.message(f"{label}: {choices}  (other key: cancel)")
        c = self.client.console_getkey()
        if isinstance(c, bytes):
            c = c.decode("latin-1")
        if c in [str(i) for i in range(1, len(entries) + 1)]:
            return entries[int(c) - 1][0]
        self.message(f"{label} cancelled")
        return None

    def storage_select(self):
        """Name of the storage to swap: the default storage, else the one
        chosen (see choose()), None if cancelled."""
        storages = self.client.storage_list()
        if not storages:
            raise RuntimeError('no storage configured')
        for name, _, default in storages:
            if default:
                return name
        return self.choose("Storage swap",
                           [(name, name) for name, _, _ in storages])

    def storage_swap(self):
        """Swap a storage (see storage_select()), reporting failures (no
        storage, storage busy...) on the console instead of exiting."""
        client = self.client
        try:
            name = self.storage_select()
            if name is None:
                return
            previous_status, _, _ = client.storage_status(name=name)
            client.storage_swap(name=name)
            new_status, _, _ = client.storage_status(name=name)
        except Exception as e:
            message = describe(e)
            if message is None:
                raise
            self.message(message)
            return
        if new_status != previous_status:
            self.message(f"Storage {name} now connected to {new_status}")

    def power_toggle(self):
        """Toggle a power outlet (chosen with choose()), reporting failures
        on the console instead of exiting."""
        client = self.client
        try:
            outlets = client.power_list()
            if not outlets:
                raise RuntimeError('no power outlet configured')
            name = self.choose("Power toggle",
                               [(name, f"{name} ({status})")
                                for name, _, _, status in outlets])
            if name is None:
                return
            status = client.power_toggle(name)
        except Exception as e:
            message = describe(e)
            if message is None:
                raise
            self.message(message)
            return
        self.message(f"Power {name} now {status}")

    def pastebin(self):
        import requests
        client = self.client
        api_key = client.pastebin_api_key()
        endpoint = client.pastebin_endpoint()
        if api_key is None or endpoint is None:
            client.console_print(
                "\r\n*** key/endpoint for pastebin are not configured! "
                "***\r\n",
                name=self.active)
            return
        data = {
            'api_dev_key': api_key,
            'api_option': 'paste',
            'api_paste_code': client.console_dump(name=self.active),
            'api_paste_format': 'python'
        }
        r = requests.post(url=endpoint, data=data)
        client.console_print(
            f"\r\n*** console buffer posted to {r.text} ***\r\n",
            name=self.active)

    def target_info(self):
        sys.stdout.write("\rFetching target information...\r")
        sys.stdout.flush()

        # Get general information
        client = self.client
        locked = " (locked)" if client.target_locked() else ""
        session = client.session_identity()
        tgt_status = client.target_status()
        uptime = ""
        if tgt_status == "ON":
            uptime = f" (up {format_uptime(client.target_uptime())})"
        remote_version = client.agent_version()

        prefix_key = chr(ord(client.console_prefix_key()) + ord('a') - 1)

        # Print general information
        print("Host           : %s (%s)%30s\r" % (
              socket.gethostname(), __version__, ""))
        print("Remote         : %s (%s)%30s\r" % (
              self.name, remote_version, ""))
        print(f"Prefix key:    : ctrl-{prefix_key} ('h' for help)\r")
        print(f"Session        : {session}\r")
        print("Target         : %-6s%s%s\r" % (tgt_status, locked, uptime))
        self.outlet_info()
        try:
            firmware = client.target_firmware()
        except Exception:
            firmware = None
        if firmware is not None:
            print(f"Firmware       : {firmware}\r")
        self.storage_info(locked)

        # Print video stream details
        fmt = client.video_format()
        if fmt is not None:
            print(f"Video          : {fmt} (see 'mtda-cli video view')\r")

    def outlet_info(self):
        for name, _, _, status in self.client.power_list():
            label = f"power.{name}"
            print(f"{label:<15}: {status}\r")

    def storage_info(self, locked):
        client = self.client
        storages = [name for name, _, _ in client.storage_list()]
        if not storages:
            # reported as unknown
            storages = [None]
        for name in storages:
            status, writing, written = client.storage_status(name=name)
            writing = "WRITING" if writing is True else "IDLE"
            written = human_bytes(written)
            label = "storage" if name is None else f"storage.{name}"
            writes = "  writes"
            print("%-15s: %-6s%s\r" % (label, status, locked))
            print(f"{writes:<15}: {written} ({writing})\r")


@console_group.command('interactive')
@console_option
@pass_context
def console_interactive(ctx, name):
    """Open the device console for interactive use (default command)."""
    InteractiveConsole(ctx.client, ctx.agent, ctx.agent_id).run(name)
    return 0
