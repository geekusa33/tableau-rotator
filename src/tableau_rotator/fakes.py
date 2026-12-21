"""In-memory stand-ins for Secrets Manager and the Tableau REST API.

Used by ``tableau-rotator demo`` and by the test suite. They implement only the
calls this tool makes, with the same request and response shapes, so the real
``SecretsSource``, ``TableauClient`` and ``TableauDestination`` code runs
against them unchanged.
"""

from __future__ import annotations

import json
import re
import secrets
import uuid
from typing import Any

import requests
from requests.adapters import BaseAdapter


class FakeClientError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}")
        self.response = {"Error": {"Code": code, "Message": message}}


class FakeSecretsManager:
    """Mimics a secret with a rotation function attached.

    ``behavior`` controls what the "rotation function" does after RotateSecret:
    ``ok`` (new value goes live after ``polls_until_current`` describes),
    ``never`` (stays AWSPENDING: models a failing rotation Lambda),
    ``same_value`` (goes live with an identical value), or
    ``superseded`` (a different version becomes AWSCURRENT).
    """

    def __init__(
        self,
        secret_id: str,
        initial: dict[str, Any] | str,
        *,
        behavior: str = "ok",
        polls_until_current: int = 1,
        rotation_enabled: bool = True,
    ) -> None:
        self.secret_id = secret_id
        self.behavior = behavior
        self.polls_until_current = polls_until_current
        self.rotation_enabled = rotation_enabled
        self.values: dict[str, str] = {}
        self.stages: dict[str, list[str]] = {}
        self.calls: list[str] = []
        first = str(uuid.uuid4())
        self.values[first] = initial if isinstance(initial, str) else json.dumps(initial)
        self.stages[first] = ["AWSCURRENT"]
        self._pending: str | None = None
        self._polls = 0

    def _check(self, SecretId: str) -> None:
        if SecretId != self.secret_id:
            raise FakeClientError("ResourceNotFoundException", "Secrets Manager can't find the specified secret.")

    def _current(self) -> str:
        return next(v for v, s in self.stages.items() if "AWSCURRENT" in s)

    def _promote(self, vid: str) -> None:
        for s in self.stages.values():
            if "AWSPREVIOUS" in s:
                s.remove("AWSPREVIOUS")
        cur = self._current()
        self.stages[cur] = [s for s in self.stages[cur] if s != "AWSCURRENT"] + ["AWSPREVIOUS"]
        self.stages[vid] = ["AWSCURRENT"]

    def _advance(self) -> None:
        if self._pending is None:
            return
        self._polls += 1
        if self.behavior == "never" or self._polls < self.polls_until_current:
            return
        vid = self._pending
        self._pending = None
        if self.behavior == "superseded":
            other = str(uuid.uuid4())
            self.values[other] = self._new_value(self.values[self._current()])
            self.stages[vid] = []
            self._promote(other)
            return
        self._promote(vid)

    def _new_value(self, old: str) -> str:
        try:
            data = json.loads(old)
        except json.JSONDecodeError:
            return secrets.token_urlsafe(24)
        if self.behavior == "same_value":
            return old
        if "password" in data:
            data["password"] = secrets.token_urlsafe(24)
        if "private_key" in data:
            data["private_key"] = (
                "-----BEGIN PRIVATE KEY-----\n" + secrets.token_urlsafe(48) + "\n-----END PRIVATE KEY-----\n"
            )
        return json.dumps(data)

    # boto3-shaped methods ------------------------------------------------
    def describe_secret(self, SecretId: str) -> dict[str, Any]:
        self._check(SecretId)
        self.calls.append("describe_secret")
        self._advance()
        out: dict[str, Any] = {"Name": "demo", "VersionIdsToStages": {v: list(s) for v, s in self.stages.items() if s}}
        if self.rotation_enabled:
            out["RotationEnabled"] = True
            out["RotationLambdaARN"] = "arn:aws:lambda:us-east-1:000000000000:function:demo-rotation"
        return out

    def get_secret_value(self, SecretId: str, VersionId: str) -> dict[str, Any]:
        self._check(SecretId)
        self.calls.append("get_secret_value")
        if VersionId not in self.values:
            raise FakeClientError("ResourceNotFoundException", "version not found")
        return {
            "VersionId": VersionId,
            "SecretString": self.values[VersionId],
            "VersionStages": list(self.stages.get(VersionId, [])),
        }

    def rotate_secret(self, SecretId: str, ClientRequestToken: str, RotateImmediately: bool) -> dict[str, Any]:
        self._check(SecretId)
        self.calls.append("rotate_secret")
        if not self.rotation_enabled:
            raise FakeClientError("InvalidRequestException", "No Lambda rotation function ARN is associated")
        if any("AWSPENDING" in s for s in self.stages.values()):
            raise FakeClientError("InvalidRequestException", "A previous rotation isn't complete.")
        self.values[ClientRequestToken] = self._new_value(self.values[self._current()])
        self.stages[ClientRequestToken] = ["AWSPENDING"]
        self._pending = ClientRequestToken
        self._polls = 0
        return {"VersionId": ClientRequestToken, "Name": "demo"}


class FakeTableau(BaseAdapter):
    """A requests transport adapter that answers Tableau REST calls from memory.

    Mount it on a ``requests.Session`` for the fake server's URL.
    ``fail_connections`` maps connection id -> HTTP status to return on update,
    for partial-failure tests; remove the entry to let a retry succeed.
    """

    def __init__(
        self,
        *,
        site_id: str,
        site_content_url: str,
        pat_name: str,
        pat_secret: str,
        datasources: list[dict[str, Any]] | None = None,
        workbooks: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__()
        self.site_id = site_id
        self.site_content_url = site_content_url
        self.pat = (pat_name, pat_secret)
        self.content = {"datasources": datasources or [], "workbooks": workbooks or []}
        self.fail_connections: dict[str, int] = {}
        self.updates: list[tuple[str, str, dict[str, Any]]] = []
        self.jobs: dict[str, dict[str, Any]] = {}
        self.job_finish_code = "0"
        self.requests_seen: list[str] = []
        self._token = "fake-token-" + uuid.uuid4().hex

    def close(self) -> None:  # pragma: no cover - required by BaseAdapter
        pass

    def _resp(self, request: requests.PreparedRequest, status: int, body: dict[str, Any] | None) -> requests.Response:
        r = requests.Response()
        r.status_code = status
        r._content = json.dumps(body).encode() if body is not None else b""
        r.headers["Content-Type"] = "application/json"
        r.request = request
        r.url = request.url or ""
        return r

    def _err(self, request: requests.PreparedRequest, status: int, code: str, summary: str) -> requests.Response:
        return self._resp(request, status, {"error": {"code": code, "summary": summary, "detail": ""}})

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        method = request.method or "GET"
        path = re.sub(r"^https?://[^/]+/api/[\d.]+/", "", (request.url or "").split("?")[0])
        self.requests_seen.append(f"{method} {path}")
        body = json.loads(request.body) if request.body else {}

        if path == "serverinfo":
            return self._resp(
                request,
                200,
                {"serverInfo": {"productVersion": {"value": "fake", "build": "0"}, "restApiVersion": "3.27"}},
            )
        if path == "auth/signin":
            cred = body.get("credentials", {})
            if (cred.get("personalAccessTokenName"), cred.get("personalAccessTokenSecret")) != self.pat:
                return self._err(request, 401, "401001", "Signin Error")
            if cred.get("site", {}).get("contentUrl", "") != self.site_content_url:
                return self._err(request, 401, "401001", "Signin Error")
            return self._resp(
                request,
                200,
                {
                    "credentials": {
                        "token": self._token,
                        "site": {"id": self.site_id, "contentUrl": self.site_content_url},
                        "user": {"id": str(uuid.uuid4())},
                    }
                },
            )
        if request.headers.get("X-Tableau-Auth") != self._token:
            return self._err(request, 401, "401002", "Unauthorized Access")
        if path == "auth/signout":
            return self._resp(request, 204, None)

        m = re.fullmatch(r"sites/([^/]+)/(.*)", path)
        if not m or m.group(1) != self.site_id:
            return self._err(request, 404, "404000", "Site not found")
        rest = m.group(2)

        if rest in ("datasources", "workbooks") and method == "GET":
            singular = rest[:-1]
            items = [{k: v for k, v in c.items() if k != "connections"} for c in self.content[rest]]
            return self._resp(
                request,
                200,
                {
                    "pagination": {"pageNumber": "1", "pageSize": "100", "totalAvailable": str(len(items))},
                    rest: {singular: items},
                },
            )
        m = re.fullmatch(r"(datasources|workbooks)/([^/]+)/connections(?:/([^/]*))?", rest)
        if m:
            kind, cid, conn_id = m.groups()
            content = next((c for c in self.content[kind] if c["id"] == cid), None)
            if content is None:
                return self._err(request, 404, "404004", "Content not found")
            by_id = {c["id"]: c for c in content["connections"]}
            if method == "GET" and conn_id is None:
                return self._resp(request, 200, {"connections": {"connection": content["connections"]}})
            if method == "PUT":
                fields = body.get("connection", {})
                # Single form names one connection in the path; plural form (3.27+) lists them in the body.
                ids = [conn_id] if conn_id else list(body.get("connectionLuids", []))
                if not ids or any(i not in by_id for i in ids):
                    return self._err(request, 404, "404020", "Connection not found")
                failing = [i for i in ids if i in self.fail_connections]
                if failing:
                    return self._err(request, self.fail_connections[failing[0]], "403023", "Update forbidden")
                for i in ids:
                    self.updates.append((kind, i, fields))
                    conn = by_id[i]
                    for key in ("userName", "authenticationType"):
                        if key in fields:
                            conn[key] = fields[key]
                public = {k: v for k, v in by_id[ids[0]].items() if k != "password"}
                return self._resp(request, 200, {"connection": public})
        m = re.fullmatch(r"(datasources|workbooks)/([^/]+)/refresh", rest)
        if m and method == "POST":
            job_id = str(uuid.uuid4())
            self.jobs[job_id] = {"id": job_id, "type": "RefreshExtract", "polls": 0}
            return self._resp(request, 202, {"job": {"id": job_id, "mode": "Asynchronous", "type": "RefreshExtract"}})
        m = re.fullmatch(r"jobs/([^/]+)", rest)
        if m and method == "GET":
            job = self.jobs.get(m.group(1))
            if job is None:
                return self._err(request, 404, "404005", "Job not found")
            job["polls"] += 1
            out = {"id": job["id"], "type": job["type"], "progress": "50"}
            if job["polls"] >= 2:
                out.update(progress="100", completedAt="2026-01-01T00:00:00Z", finishCode=self.job_finish_code)
            return self._resp(request, 200, {"job": out})
        return self._err(request, 405, "405000", f"unhandled {method} {rest}")
