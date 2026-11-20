# ---------------------------------------------------------------------------
# MTDA Service discovery using Zeroconf
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2021 Siemens Digital Industries Software
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import socket
import time
import zeroconf


class ServiceHandlers(object):

    def __init__(self, listener):
        self.listener = listener

    def add_service(self, zeroconf, type, name):
        info = zeroconf.get_service_info(type, name)
        if self.listener.onServiceEvent:
            self.listener.onServiceEvent("ADD", name, info)

    def remove_service(self, zeroconf, type, name):
        if self.listener.onServiceEvent:
            self.listener.onServiceEvent("REMOVE", name)

    def update_service(self, zeroconf, type, name):
        info = zeroconf.get_service_info(type, name)
        if self.listener.onServiceEvent:
            self.listener.onServiceEvent("UPDATE", name, info)


class Watcher(object):

    def __init__(self, domain, onServiceEvent=None):
        self.browser = None
        self.domain = domain
        self.onServiceEvent = onServiceEvent
        all = zeroconf.InterfaceChoice.All
        self.zeroconf = zeroconf.Zeroconf(interfaces=all)

    def listen(self):
        self.browser = zeroconf.ServiceBrowser(
                self.zeroconf, self.domain, ServiceHandlers(self))
        self.browser.run()

    def lookup(self, name):
        result = None

        name = f'{name}.{self.domain}'
        info = self.zeroconf.get_service_info(self.domain, name)
        if info is not None:
            result = socket.inet_ntoa(info.addresses[0])

        return result

    def discover(self, timeout=2.0):
        """Agents announcing themselves within timeout seconds, sorted by
        name: dicts with their name, address (None if unknown) and port."""
        agents = {}

        def on_event(event, name, info=None):
            name = name.replace(f'.{self.domain}', '')
            if event == "REMOVE":
                agents.pop(name, None)
            elif info is not None:
                address = None
                if info.addresses:
                    address = socket.inet_ntoa(info.addresses[0])
                agents[name] = {'name': name, 'address': address,
                                'port': info.port}

        self.onServiceEvent = on_event
        self.browser = zeroconf.ServiceBrowser(
                self.zeroconf, self.domain, ServiceHandlers(self))
        try:
            time.sleep(timeout)
        finally:
            self.shutdown()
            self.zeroconf.close()
        return sorted(agents.values(), key=lambda agent: agent['name'])

    def shutdown(self):
        if self.browser:
            self.browser.cancel()
