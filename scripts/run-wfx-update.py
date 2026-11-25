#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["requests", "pyyaml"]
# ///
# ---------------------------------------------------------------------------
# Upload a SWUpdate artifact and roll it out to a device via wfx
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import argparse
import hashlib
import json
import re
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path

import requests
import urllib3
import yaml

WORKFLOWS = {
    "wfx.workflow.dau.direct":
        "https://github.com/siemens/wfx/raw/main/workflow/dau/"
        "wfx.workflow.dau.direct.yml",
    "wfx.workflow.dau.phased":
        "https://github.com/siemens/wfx/raw/main/workflow/dau/"
        "wfx.workflow.dau.phased.yml",
}

TIMEOUT = 30
# wfx sends a keepalive comment every 30s; a longer silence means trouble
EVENT_TIMEOUT = 75


class WfxClient:
    def __init__(self, base_url: str) -> None:
        self.url = base_url.rstrip("/") + "/api/wfx/v1"
        self.session = requests.Session()

    def get_workflow(self, name: str) -> dict | None:
        r = self.session.get(f"{self.url}/workflows/{name}", timeout=TIMEOUT)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def create_workflow(self, workflow: dict) -> dict:
        r = self.session.post(f"{self.url}/workflows", json=workflow,
                              timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()

    def create_job(self, client_id: str, workflow: str,
                   definition: dict) -> dict:
        r = self.session.post(f"{self.url}/jobs", timeout=TIMEOUT, json={
            "clientId": client_id,
            "workflow": workflow,
            "definition": definition,
        })
        r.raise_for_status()
        return r.json()

    def update_job_status(self, job_id: str, state: str) -> dict:
        r = self.session.put(f"{self.url}/jobs/{job_id}/status",
                             json={"state": state}, timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()

    def get_job(self, job_id: str) -> dict:
        r = self.session.get(f"{self.url}/jobs/{job_id}", timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()

    def job_events(self, job_id: str, client_id: str) -> Iterator[dict]:
        params = {"jobIds": job_id, "clientIds": client_id}
        headers = {"Accept": "text/event-stream",
                   "Accept-Encoding": "identity"}
        with self.session.get(f"{self.url}/jobs/events", params=params,
                              headers=headers, stream=True,
                              timeout=(TIMEOUT, EVENT_TIMEOUT)) as r:
            r.raise_for_status()
            data: list[str] = []
            for line in _sse_lines(r.raw):
                if line.startswith("data:"):
                    data.append(line[5:].lstrip())
                elif line == "" and data:
                    yield json.loads("\n".join(data))
                    data = []


def _sse_lines(raw) -> Iterator[str]:
    # The event stream has neither a content length nor chunked encoding,
    # so requests' iter_lines() either buffers events or waits for EOF.
    # read1() returns whatever has arrived so far.
    buf = b""
    while chunk := raw.read1(65536):
        buf += chunk
        *lines, buf = buf.split(b"\n")
        for line in lines:
            yield line.rstrip(b"\r").decode()


class _ProgressReader:
    def __init__(self, path: Path, label: str) -> None:
        self.file = path.open("rb")
        self.size = path.stat().st_size
        self.label = label
        self.done = 0
        self.last = -1

    def __len__(self) -> int:
        return self.size

    def read(self, n: int = -1) -> bytes:
        chunk = self.file.read(n)
        self.done += len(chunk)
        percent = self.done * 100 // self.size if self.size else 100
        if percent != self.last:
            self.last = percent
            status.update(f"{self.label}  {percent:3d}%")
        return chunk

    def close(self) -> None:
        self.file.close()


class ArtifactServer:
    def __init__(self, host: str) -> None:
        self.host = host.rstrip("/")

    def url(self, name: str) -> str:
        return f"{self.host}/{name}"

    def remote_sha(self, name: str) -> str | None:
        r = requests.get(f"{self.url(name)}?hash", timeout=TIMEOUT)
        if not r.ok:
            return None
        return r.text.strip()

    def upload(self, path: Path) -> None:
        reader = _ProgressReader(path, f"Uploading {path.name}")
        try:
            r = requests.put(self.url(path.name), data=reader,
                             timeout=(TIMEOUT, None))
            r.raise_for_status()
        finally:
            reader.close()
            status.newline()


class StatusLine:
    def __init__(self) -> None:
        self.tty = sys.stdout.isatty()
        self.active = False

    def update(self, text: str) -> None:
        if self.tty:
            width = shutil.get_terminal_size().columns - 1
            sys.stdout.write("\r\033[2K" + text[:width])
            sys.stdout.flush()
            self.active = True
        else:
            print(text, flush=True)

    def newline(self) -> None:
        if self.active:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self.active = False


status = StatusLine()


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_workflow(wfx: WfxClient, name: str) -> dict:
    workflow = wfx.get_workflow(name)
    if workflow is not None:
        return workflow
    print(f"Creating workflow {name}")
    r = requests.get(WORKFLOWS[name], timeout=TIMEOUT)
    r.raise_for_status()
    return wfx.create_workflow(yaml.safe_load(r.text))


def group_of(workflow: dict, state: str) -> str | None:
    for group in workflow.get("groups", []):
        if state in group.get("states", []):
            return group["name"]
    return None


def operator_transitions(workflow: dict, state: str) -> list[str]:
    return [t["to"] for t in workflow.get("transitions", [])
            if t["from"] == state and t["to"] != state
            and t.get("eligible") == "WFX"
            and t.get("action", "WAIT") != "IMMEDIATE"]


def choose_transition(state: str, targets: list[str], yes: bool) -> str | None:
    status.newline()
    if len(targets) == 1:
        if yes:
            return targets[0]
        answer = input(f"Advance {state} → {targets[0]}? [Y/n] ").strip()
        return targets[0] if answer.lower() in ("", "y", "yes") else None
    if yes:
        sys.exit(f"Ambiguous transitions from {state}: {', '.join(targets)}")
    for i, target in enumerate(targets, 1):
        print(f"  {i}) {state} → {target}")
    answer = input("Select transition (empty to skip): ").strip()
    if answer.isdigit() and 1 <= int(answer) <= len(targets):
        return targets[int(answer) - 1]
    return None


def advance(wfx: WfxClient, workflow: dict, job_id: str, state: str,
            yes: bool) -> str:
    targets = operator_transitions(workflow, state)
    if not targets:
        return state
    target = choose_transition(state, targets, yes)
    if target is None:
        print(f"Leaving job in state {state}, waiting for further events")
        return state
    wfx.update_job_status(job_id, target)
    return target


class JobWatcher:
    def __init__(self, wfx: WfxClient, workflow: dict, job_id: str,
                 client_id: str, yes: bool) -> None:
        self.wfx = wfx
        self.workflow = workflow
        self.job_id = job_id
        self.client_id = client_id
        self.yes = yes
        self.state: str | None = None
        self.advanced_from: str | None = None

    def handle(self, job_status: dict) -> int | None:
        new_state = job_status.get("state")
        if not new_state:
            return None
        if new_state != self.state:
            status.newline()
            self.state = new_state
        progress = job_status.get("progress")
        progress = f"{progress:3d}%" if progress is not None else "   -"
        message = job_status.get("message") or ""
        message = re.sub(r"\bwith ('[^']+')", r"via \1 handler", message)
        status.update(f"{self.state:<12} {progress}  {message}")

        group = group_of(self.workflow, self.state)
        if group == "CLOSED":
            status.newline()
            return 0
        if group == "FAILED":
            status.newline()
            for line in (job_status.get("context") or {}).get("lines", []):
                print(f"  {line}")
            return 1

        if self.state != self.advanced_from:
            if operator_transitions(self.workflow, self.state):
                self.advanced_from = self.state
                self.state = advance(self.wfx, self.workflow, self.job_id,
                                     self.state, self.yes)
            else:
                self.advanced_from = None
        return None

    def poll(self) -> int | None:
        return self.handle(self.wfx.get_job(self.job_id).get("status") or {})

    def run(self, initial_status: dict) -> int:
        rc = self.handle(initial_status)
        while rc is None:
            try:
                for event in self.wfx.job_events(self.job_id, self.client_id):
                    rc = self.handle((event.get("job") or {}).get("status")
                                     or {})
                    if rc is not None:
                        return rc
            except (requests.ConnectionError, requests.Timeout,
                    requests.exceptions.ChunkedEncodingError,
                    urllib3.exceptions.HTTPError, OSError):
                pass
            # stream went quiet or was closed: check the job state directly,
            # then resubscribe
            rc = self.poll()
        return rc


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Upload a SWUpdate artifact and roll it out via wfx.")
    parser.add_argument("--artifact", required=True,
                        help="path to the .swu artifact")
    parser.add_argument("--artifact-host", required=True,
                        help="base URL of the HTTP server the artifact is "
                             "uploaded to and downloaded from by the device "
                             "(e.g. http://localhost:8887)")
    parser.add_argument("--wfx-host", required=True,
                        help="base URL of the wfx management API "
                             "(e.g. http://localhost:8081)")
    parser.add_argument("--client-id", required=True,
                        help="wfx client id (/etc/machine-id of the device)")
    parser.add_argument("--workflow", choices=sorted(WORKFLOWS),
                        default="wfx.workflow.dau.direct",
                        help="workflow to use for the job")
    parser.add_argument("--version", default="1.0",
                        help="artifact version in the job definition")
    parser.add_argument("-y", "--yes", action="store_true",
                        help="perform operator transitions without asking")
    args = parser.parse_args()

    artifact = Path(args.artifact)
    if not artifact.is_file():
        parser.error(f"artifact not found: {artifact}")

    wfx = WfxClient(args.wfx_host)
    server = ArtifactServer(args.artifact_host)

    workflow = ensure_workflow(wfx, args.workflow)

    if sha256(artifact) != server.remote_sha(artifact.name):
        server.upload(artifact)
    else:
        print(f"Artifact {artifact.name} already up to date on {args.artifact_host}")

    job = wfx.create_job(args.client_id, args.workflow, {
        "version": "1.0",
        "type": ["firmware"],
        "artifacts": [{
            "name": artifact.name,
            "version": args.version,
            "uri": server.url(artifact.name),
        }],
    })
    print(f"Created job {job['id']} ({args.workflow}) "
          f"for client {args.client_id}")
    watcher = JobWatcher(wfx, workflow, job["id"], args.client_id, args.yes)
    return watcher.run(job.get("status") or {})


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        status.newline()
        sys.exit(130)
    except requests.HTTPError as e:
        status.newline()
        body = e.response.text.strip() if e.response is not None else ""
        print(f"HTTP error: {e}\n{body}", file=sys.stderr)
        sys.exit(2)
    except requests.RequestException as e:
        status.newline()
        print(f"Request failed: {e}", file=sys.stderr)
        sys.exit(2)
