"""A dummy Tableau REST API server for local end-to-end tests.

It implements only what tableau-rotator calls, in JSON:

* POST /api/{v}/auth/signin (personal access token), POST /api/{v}/auth/signout
* GET  /api/{v}/serverinfo
* GET  /api/{v}/sites/{site}/datasources | workbooks            (paged)
* GET  /api/{v}/sites/{site}/{kind}/{id}/connections
* PUT  /api/{v}/sites/{site}/{kind}/{id}/connections/{conn}      (single update)
* PUT  /api/{v}/sites/{site}/datasources/{id}/connections/       (bulk, API 3.27+)
* PUT  /api/{v}/sites/{site}/workbooks/{id}/connections          (bulk, API 3.27+)
* POST /api/{v}/sites/{site}/{kind}/{id}/refresh                 (Run Extract Refresh / Update Now)
* GET  /api/{v}/sites/{site}/jobs/{job}                          (Query Job)

State lives in memory. Every request is recorded. Test hooks under /_admin:

* GET  /_admin/requests   every request so far (passwords masked)
* GET  /_admin/state      sites, content and connections, including stored passwords (it is a fake)
* POST /_admin/config     replace the failure-injection settings (see ``DEFAULT_CONFIG``)
* POST /_admin/reset      back to the seed state, empty request log

Failure injection (``/_admin/config`` or ``--config FILE``):

* ``failures``: list of ``{"method": "PUT", "path_contains": "<conn id>", "status": 500, "times": 2}``.
  ``times`` counts down; ``-1`` means always.
* ``wrong_site``: sign-in succeeds but reports a different site id (``WRONG_SITE_ID``).
* ``auth_type``: ``{"<conn id>": "auth-keypair"}`` overrides a connection's authenticationType. A password
  update without ``authenticationType`` to a key-pair connection is rejected with 409, and a key-pair update to a
  user/password connection is answered with ``authenticationType: auth-user-pass`` (as if Tableau ignored it).
* ``job_polls``: how many Query Job calls a refresh job stays in progress (default 1).
* ``job_finish_code``: finishCode for completed jobs (0 = success, 1 = failed).

Run it: ``python tools/fake_tableau/server.py --port 8090``. Not for anything but tests.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

SITE_CONTENT_URL = "fakesite"
SITE_ID = "11111111-1111-4111-8111-111111111111"
WRONG_SITE_ID = "99999999-9999-4999-8999-999999999999"
PAT_NAME = "rotator-pat"
PAT_SECRET = "fake-pat-secret-not-real"
SNOWFLAKE = "example-account.snowflakecomputing.com"
USER = "SVC_TABLEAU"
OLD_PASSWORD = "old-password-0000"

DS1 = "d0000000-0000-4000-8000-000000000001"
DS2 = "d0000000-0000-4000-8000-000000000002"
DS3 = "d0000000-0000-4000-8000-000000000003"
WB1 = "b0000000-0000-4000-8000-000000000001"
DS1_C1 = "c0000000-0000-4000-8000-000000000011"
DS2_C1 = "c0000000-0000-4000-8000-000000000021"
DS2_C2 = "c0000000-0000-4000-8000-000000000022"
DS3_C1 = "c0000000-0000-4000-8000-000000000031"
WB1_C1 = "c0000000-0000-4000-8000-000000000041"
WB1_C2 = "c0000000-0000-4000-8000-000000000042"

#: The four connections a correctly configured rotator should update in the seed data.
MATCHING = (DS1_C1, DS2_C1, DS3_C1, WB1_C1)

DEFAULT_CONFIG: dict[str, Any] = {
    "failures": [],
    "wrong_site": False,
    "auth_type": {},
    "job_polls": 1,
    "job_finish_code": 0,
}


def _conn(cid: str, user: str = USER, ctype: str = "snowflake", server: str = SNOWFLAKE) -> dict[str, Any]:
    return {
        "id": cid,
        "type": ctype,
        "serverAddress": server,
        "serverPort": "443",
        "userName": user,
        "authenticationType": "auth-user-pass",
        "embedPassword": True,
        "_password": OLD_PASSWORD,
    }


def seed() -> dict[str, Any]:
    project = {"id": "p0000000-0000-4000-8000-000000000001", "name": "Finance"}
    return {
        "datasources": [
            {"id": DS1, "name": "Orders (extract)", "hasExtracts": True, "project": project, "_conns": [_conn(DS1_C1)]},
            {
                "id": DS2,
                "name": "Customers (extract)",
                "hasExtracts": True,
                "project": project,
                "_conns": [_conn(DS2_C1), _conn(DS2_C2, user="OTHER_USER")],
            },
            {"id": DS3, "name": "Live sales", "hasExtracts": False, "project": project, "_conns": [_conn(DS3_C1)]},
        ],
        "workbooks": [
            {
                "id": WB1,
                "name": "Exec dashboard",
                "project": project,
                "_conns": [_conn(WB1_C1), _conn(WB1_C2, ctype="sqlproxy", server="localhost", user="")],
            }
        ],
        "jobs": {},
    }


def _public(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if not k.startswith("_")}


def _mask(body: Any) -> Any:
    if isinstance(body, dict):
        return {k: ("***" if k in ("password", "personalAccessTokenSecret") else _mask(v)) for k, v in body.items()}
    if isinstance(body, list):
        return [_mask(v) for v in body]
    return body


class FakeTableauState:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.lock = threading.RLock()
        self.reset()
        if config:
            self.set_config(config)

    def reset(self) -> None:
        with self.lock:
            self.data = seed()
            self.config = copy.deepcopy(DEFAULT_CONFIG)
            self.requests: list[dict[str, Any]] = []
            self.tokens: dict[str, str] = {}

    def set_config(self, config: dict[str, Any]) -> None:
        with self.lock:
            merged = copy.deepcopy(DEFAULT_CONFIG)
            merged.update(config)
            self.config = merged

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            out: dict[str, Any] = {"site_id": SITE_ID, "connections": {}}
            for kind in ("datasources", "workbooks"):
                for item in self.data[kind]:
                    for c in item["_conns"]:
                        out["connections"][c["id"]] = {
                            "content_id": item["id"],
                            "kind": kind,
                            "userName": c["userName"],
                            "password": c["_password"],
                            "authenticationType": self.config["auth_type"].get(c["id"], c["authenticationType"]),
                        }
            out["jobs"] = copy.deepcopy(self.data["jobs"])
            return out

    def injected_failure(self, method: str, path: str) -> int | None:
        with self.lock:
            for rule in self.config.get("failures", []):
                if rule.get("method", method) != method or rule.get("path_contains", "") not in path:
                    continue
                times = int(rule.get("times", -1))
                if times == 0:
                    continue
                if times > 0:
                    rule["times"] = times - 1
                return int(rule.get("status", 500))
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "FakeTableau/0.1"
    state: FakeTableauState  # set on the class by make_server

    def log_message(self, format: str, *args: Any) -> None:  # silence default stderr logging
        return

    # -- helpers -----------------------------------------------------------
    def _send(self, status: int, body: Any = None) -> None:
        payload = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _error(self, status: int, code: str, summary: str, detail: str = "") -> None:
        self._send(status, {"error": {"code": code, "summary": summary, "detail": detail}})

    def _body(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw)
        except ValueError:
            return {"_unparsed": raw.decode(errors="replace")}

    def _record(self, method: str, path: str, body: Any, status: int) -> None:
        with self.state.lock:
            self.state.requests.append({"method": method, "path": path, "body": _mask(body), "status": status})

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        body = self._body() if method in ("POST", "PUT") else None
        status_holder: list[int] = []
        orig_send = self._send

        def send(status: int, payload: Any = None) -> None:
            status_holder.append(status)
            orig_send(status, payload)

        self._send = send  # type: ignore[method-assign]
        try:
            if path.startswith("/_admin/"):
                self._admin(method, path, body)
                return
            injected = self.state.injected_failure(method, path)
            if injected is not None:
                self._error(injected, f"{injected}000", "Injected failure", "fake_tableau failure injection")
                return
            self._api(method, path, parse_qs(parsed.query), body)
        except Exception as exc:  # pragma: no cover - surfaced to the caller as a 500
            self._error(500, "500000", "Fake server error", type(exc).__name__)
        finally:
            if not path.startswith("/_admin/"):
                self._record(method, path, body, status_holder[0] if status_holder else 0)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    # -- admin -------------------------------------------------------------
    def _admin(self, method: str, path: str, body: Any) -> None:
        st = self.state
        if path == "/_admin/requests" and method == "GET":
            with st.lock:
                self._send(200, {"requests": list(st.requests)})
        elif path == "/_admin/state" and method == "GET":
            self._send(200, st.snapshot())
        elif path == "/_admin/config" and method == "POST":
            st.set_config(body or {})
            self._send(200, {"config": st.config})
        elif path == "/_admin/reset" and method == "POST":
            st.reset()
            self._send(200, {"ok": True})
        else:
            self._error(404, "404000", "Not found")

    # -- API ---------------------------------------------------------------
    def _api(self, method: str, path: str, query: dict[str, list[str]], body: Any) -> None:
        m = re.fullmatch(r"/api/(\d+\.\d+)/(.*)", path)
        if not m:
            self._error(404, "404000", "Resource not found")
            return
        rest = m.group(2)
        st = self.state

        if rest == "serverinfo" and method == "GET":
            self._send(200, {"serverInfo": {"productVersion": {"value": "fake"}, "restApiVersion": m.group(1)}})
            return
        if rest == "auth/signin" and method == "POST":
            creds = (body or {}).get("credentials", {})
            if creds.get("personalAccessTokenName") != PAT_NAME or creds.get("personalAccessTokenSecret") != PAT_SECRET:
                self._error(401, "401001", "Signin Error", "Invalid personal access token")
                return
            content_url = (creds.get("site") or {}).get("contentUrl", "")
            if content_url.lower() != SITE_CONTENT_URL:
                self._error(401, "401001", "Signin Error", "Unknown site")
                return
            token = uuid.uuid4().hex
            site_id = WRONG_SITE_ID if st.config.get("wrong_site") else SITE_ID
            with st.lock:
                st.tokens[token] = site_id
            self._send(
                200,
                {
                    "credentials": {
                        "token": token,
                        "site": {"id": site_id, "contentUrl": SITE_CONTENT_URL},
                        "user": {"id": "u0000000-0000-4000-8000-000000000001"},
                    }
                },
            )
            return

        token = self.headers.get("X-Tableau-Auth", "")
        with st.lock:
            token_site = st.tokens.get(token)
        if not token_site:
            self._error(401, "401002", "Unauthorized Access", "Invalid authentication credentials")
            return
        if rest == "auth/signout" and method == "POST":
            with st.lock:
                st.tokens.pop(token, None)
            self._send(204)
            return

        sm = re.fullmatch(r"sites/([^/]+)/(.*)", rest)
        if not sm:
            self._error(404, "404000", "Resource not found")
            return
        site, sub = sm.group(1), sm.group(2)
        if site != token_site or site != SITE_ID:
            self._error(403, "403000", "Forbidden", "token is not valid for this site")
            return
        self._site_api(method, sub, query, body)

    def _find(self, kind: str, item_id: str) -> dict[str, Any] | None:
        return next((i for i in self.state.data[kind] if i["id"] == item_id), None)

    def _site_api(self, method: str, sub: str, query: dict[str, list[str]], body: Any) -> None:
        st = self.state
        if sub in ("datasources", "workbooks") and method == "GET":
            size = int((query.get("pageSize") or ["100"])[0])
            number = int((query.get("pageNumber") or ["1"])[0])
            items = [_public(i) for i in st.data[sub]]
            page = items[(number - 1) * size : number * size]
            singular = sub[:-1]
            self._send(
                200,
                {
                    "pagination": {"pageNumber": str(number), "pageSize": str(size), "totalAvailable": str(len(items))},
                    sub: {singular: page},
                },
            )
            return

        jm = re.fullmatch(r"jobs/([^/]+)", sub)
        if jm and method == "GET":
            with st.lock:
                job = st.data["jobs"].get(jm.group(1))
                if job is None:
                    self._error(404, "404000", "Job not found")
                    return
                job["polls"] += 1
                out = {"id": job["id"], "type": "RefreshExtract", "createdAt": "2026-01-01T00:00:00Z"}
                if job["polls"] > st.config.get("job_polls", 1):
                    out["completedAt"] = "2026-01-01T00:01:00Z"
                    out["finishCode"] = str(st.config.get("job_finish_code", 0))
                    job["finishCode"] = out["finishCode"]
                else:
                    out["progress"] = "50"
            self._send(200, {"job": out})
            return

        cm = re.fullmatch(r"(datasources|workbooks)/([^/]+)/(connections/?|connections/([^/]+)|refresh)", sub)
        if not cm:
            self._error(404, "404000", "Resource not found")
            return
        kind, item_id, tail, conn_id = cm.group(1), cm.group(2), cm.group(3), cm.group(4)
        item = self._find(kind, item_id)
        if item is None:
            self._error(404, "404004", "Resource Not Found", f"{kind[:-1]} not found")
            return

        if tail == "refresh" and method == "POST":
            if kind != "datasources" or not item.get("hasExtracts"):
                self._error(400, "400031", "Bad Request", "item has no extracts")
                return
            job_id = str(uuid.uuid4())
            with st.lock:
                st.data["jobs"][job_id] = {"id": job_id, "item": item_id, "polls": 0}
            self._send(202, {"job": {"id": job_id, "mode": "Asynchronous", "type": "RefreshExtract"}})
            return

        if tail.rstrip("/") == "connections" and method == "GET":
            conns = [self._view(c) for c in item["_conns"]]
            self._send(200, {"connections": {"connection": conns}})
            return

        if method != "PUT":
            self._error(405, "405000", "Method not allowed")
            return
        fields = (body or {}).get("connection", {})
        if conn_id:  # single update
            conn = next((c for c in item["_conns"] if c["id"] == conn_id), None)
            if conn is None:
                self._error(404, "404020", "Resource Not Found", "connection not found")
                return
            err = self._apply(conn, fields)
            if err:
                self._error(409, "409000", "Conflict", err)
                return
            self._send(200, {"connection": self._view(conn, fields)})
            return
        # bulk update: the data source form ends with "connections/", the workbook form with "connections"
        expected_tail = "connections/" if kind == "datasources" else "connections"
        if tail != expected_tail:
            self._error(404, "404000", "Resource not found", "wrong bulk path form")
            return
        luids = (body or {}).get("connectionLuids") or []
        conns = [c for c in item["_conns"] if c["id"] in luids]
        if len(conns) != len(luids) or not luids:
            self._error(404, "404020", "Resource Not Found", "connection not found")
            return
        for c in conns:
            err = self._apply(c, fields, dry_run=True)
            if err:
                self._error(409, "409000", "Conflict", err)
                return
        for c in conns:
            self._apply(c, fields)
        self._send(200, {"connections": {"connection": [self._view(c, fields) for c in conns]}})

    def _auth_type(self, conn: dict[str, Any]) -> str:
        return self.state.config.get("auth_type", {}).get(conn["id"], conn["authenticationType"])

    def _apply(self, conn: dict[str, Any], fields: dict[str, Any], dry_run: bool = False) -> str | None:
        current = self._auth_type(conn)
        requested = fields.get("authenticationType")
        if current == "auth-keypair" and requested is None and "password" in fields:
            return "authentication type mismatch: connection uses auth-keypair"
        if dry_run:
            return None
        with self.state.lock:
            if "password" in fields:
                conn["_password"] = fields["password"]
            if fields.get("userName"):
                conn["userName"] = fields["userName"]
        return None

    def _view(self, conn: dict[str, Any], fields: dict[str, Any] | None = None) -> dict[str, Any]:
        out = _public(conn)
        out["authenticationType"] = self._auth_type(conn)
        if (
            fields
            and fields.get("authenticationType") == "auth-keypair"
            and out["authenticationType"] != "auth-keypair"
        ):
            out["authenticationType"] = "auth-user-pass"  # as if Tableau ignored the requested type
        return out


def make_server(host: str = "127.0.0.1", port: int = 0, config: dict[str, Any] | None = None) -> ThreadingHTTPServer:
    state = FakeTableauState(config)
    handler = type("BoundHandler", (Handler,), {"state": state})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.state = state  # type: ignore[attr-defined]
    return httpd


class FakeTableauServer:
    """Context manager running the fake on a background thread (for tests)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0, config: dict[str, Any] | None = None) -> None:
        self.httpd = make_server(host, port, config)
        self.state: FakeTableauState = self.httpd.state  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> FakeTableauServer:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def main() -> None:
    ap = argparse.ArgumentParser(description="Dummy Tableau REST API for local tests")
    ap.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 so Lambda containers can reach it")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--config", help="JSON file with failure-injection settings")
    args = ap.parse_args()
    config = None
    if args.config:
        with open(args.config, encoding="utf-8") as f:
            config = json.load(f)
    httpd = make_server(args.host, args.port, config)
    print(
        f"fake tableau listening on http://{args.host}:{args.port} (site {SITE_CONTENT_URL}, id {SITE_ID})", flush=True
    )
    httpd.serve_forever()


if __name__ == "__main__":
    main()
