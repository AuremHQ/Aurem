"""tests/_fake_deployer.py - a tiny stateful stand-in for aurem-deployer's REST API.

Used as an httpx.MockTransport handler by the Aurem Deploy route/admin tests. It records every
request so tests can assert exactly what was (not) sent to the deployer.
"""
from __future__ import annotations

import json

import httpx

SHA = "d" * 40


class FakeDeployerServer:
    """A tiny stateful stand-in for aurem-deployer's REST API."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.projects: dict[str, dict] = {}
        self.deploys: dict[str, dict] = {}
        self.n = 0
        self.trigger_status = 202
        self.trigger_body: str | None = None
        self.trigger_raises: Exception | None = None
        self.get_deploy_403 = False
        self.get_deploy_raises: Exception | None = None
        self.project_extra: dict = {}
        self.org_id = "org_ora"
        self.seats: dict[str, dict] = {}

    def calls(self, method: str, path_prefix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.startswith(path_prefix)]

    def set_deploy(self, deploy_id: str, **fields):
        self.deploys[deploy_id].update(fields)

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        path, method = req.url.path, req.method
        body = json.loads(req.content) if req.content else {}
        if path == "/health":
            return httpx.Response(200, json={"ok": True})
        if path == "/orgs" and method == "GET":
            return httpx.Response(200, json=[{"id": self.org_id, "name": "ORA by Aurem"}])
        parts0 = path.strip("/").split("/")
        if len(parts0) == 3 and parts0[0] == "orgs" and parts0[2] == "seats" and method == "POST":
            if parts0[1] != self.org_id:
                return httpx.Response(404, json={})
            self.seats[body["external_user_id"]] = dict(body)
            return httpx.Response(201, json=body)
        if path == "/projects" and method == "GET":
            return httpx.Response(200, json=list(self.projects.values()))
        if path == "/projects" and method == "POST":
            self.n += 1
            pid = f"dp_{self.n}"
            self.projects[pid] = {"id": pid, **body, "org_id": self.org_id}
            return httpx.Response(201, json=self.projects[pid])
        parts = path.strip("/").split("/")
        if parts[0] == "projects" and len(parts) == 2 and method == "GET":
            row = self.projects.get(parts[1])
            return httpx.Response(200, json={**row, **self.project_extra}) if row else httpx.Response(404, json={})
        if parts[0] == "projects" and len(parts) == 3 and parts[2] == "deploy" and method == "POST":
            if self.trigger_raises:
                raise self.trigger_raises
            if self.trigger_status != 202:
                return httpx.Response(self.trigger_status, text=self.trigger_body or "error")
            self.n += 1
            did = f"dep_{self.n}"
            self.deploys[did] = {"status": "queued", "sha": body.get("sha") or SHA, "steps": [], "project": parts[1]}
            return httpx.Response(202, json={"deploy_id": did})
        if parts[0] == "projects" and len(parts) == 3 and parts[2] == "deploys" and method == "GET":
            return httpx.Response(200, json=[{"id": k, **v} for k, v in self.deploys.items() if v["project"] == parts[1]])
        if parts[0] == "deploy" and len(parts) == 2 and method == "GET":
            if self.get_deploy_raises:
                raise self.get_deploy_raises
            if self.get_deploy_403:
                return httpx.Response(403, json={"error": "forbidden"})
            row = self.deploys.get(parts[1])
            return httpx.Response(200, json=row) if row else httpx.Response(404, json={})
        return httpx.Response(404, json={})
