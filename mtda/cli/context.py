# ---------------------------------------------------------------------------
# Context of the commands of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

from dataclasses import dataclass, field
from typing import Any, Optional

from mtda.cli.output import Output


@dataclass
class Context:
    """Global options of the command line and the client connecting to the
    agent, created when a command first uses it."""

    remote: Optional[str] = None
    config: Optional[str] = None
    key: Optional[str] = None
    # SSH host to tunnel through, True for the [remote] ssh-host setting
    # (None for $MTDA_SSH); the SSH host (or None) once the client exists
    ssh: Any = None
    # debug level (see mtda.cli.logs)
    debug: int = 0
    output: Output = field(default_factory=Output)
    _client: Any = field(default=None, repr=False)

    @property
    def client(self):
        if self._client is None:
            from mtda.client import Client
            self._client = Client(self.remote, config_files=self.config,
                                  session_key=self.key, ssh=self.ssh)
            # the agent the client connects to (from the configuration if
            # none was given)
            self.remote = self._client.remote()
            self.ssh = self._client.ssh_host()
        return self._client

    @client.setter
    def client(self, client):
        self._client = client

    @property
    def agent(self):
        """Address of the agent the client connects to (as resolved by the
        SSH host when tunnelling)."""
        self.client
        return self.remote

    @property
    def agent_id(self):
        """Name of the agent unique on this machine, for local paths, logs
        and messages (see Client.agent_name())."""
        client = self.client
        if not self.ssh:
            return self.remote
        return client.agent_name()

    @property
    def has_client(self):
        return self._client is not None
