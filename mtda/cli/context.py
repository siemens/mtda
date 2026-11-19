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
    output: Output = field(default_factory=Output)
    _client: Any = field(default=None, repr=False)

    @property
    def client(self):
        if self._client is None:
            from mtda.client import Client
            self._client = Client(self.remote, config_files=self.config,
                                  session_key=self.key)
            # the agent the client connects to (from the configuration if
            # none was given)
            self.remote = self._client.remote()
        return self._client

    @client.setter
    def client(self, client):
        self._client = client

    @property
    def agent(self):
        """Address of the agent the client connects to."""
        self.client
        return self.remote

    @property
    def has_client(self):
        return self._client is not None
