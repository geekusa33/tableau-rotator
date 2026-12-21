"""Minimal Tableau REST API client (JSON), covering only the calls this tool makes.

Endpoints, from the Tableau REST API reference
(https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref.htm):

* POST /api/{v}/auth/signin                     Sign In (personal access token)
* POST /api/{v}/auth/signout                    Sign Out
* GET  /api/{v}/serverinfo                      Server Info
* GET  /api/{v}/sites/{site}/datasources        Query Data Sources
* GET  /api/{v}/sites/{site}/workbooks          Query Workbooks for Site
* GET  /api/{v}/sites/{site}/{kind}/{id}/connections            Query ... Connections
* PUT  /api/{v}/sites/{site}/{kind}/{id}/connections/{conn}     Update ... Connection
* PUT  /api/{v}/sites/{site}/datasources/{id}/connections/      Update Data Source Connections (3.27+)
* PUT  /api/{v}/sites/{site}/workbooks/{id}/connections         Update Workbook Connections (3.27+)
* POST /api/{v}/sites/{site}/{kind}/{id}/refresh                Update ... Now
* GET  /api/{v}/sites/{site}/jobs/{job}         Query Job
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import requests

from tableau_rotator.redact import scrub

_PLURAL = {"datasource": "datasources", "workbook": "workbooks"}
_RETRY_STATUSES = {429, 502, 503, 504}


class TableauApiError(Exception):
    def __init__(self, method: str, path: str, status: int, code: str | None, summary: str, detail: str) -> None:
        self.method = method
        self.path = path
        self.status = status
        self.code = code
        self.summary = summary
        self.detail = detail
        msg = f"Tableau {method} {path} -> HTTP {status}"
        if code:
            msg += f" ({code})"
        if summary or detail:
            msg += f": {summary} {detail}".rstrip()
        super().__init__(msg)


@dataclass(frozen=True)
class SignInInfo:
    site_id: str
    site_content_url: str
    user_id: str


def _as_list(container: Any, key: str) -> list[dict[str, Any]]:
    """Tableau JSON wraps lists as {"datasources": {"datasource": [...]}}; the inner key may be absent."""
    if not container:
        return []
    inner = container.get(key, []) if isinstance(container, dict) else container
    if isinstance(inner, dict):
        return [inner]
    return list(inner or [])


class TableauClient:
    def __init__(
        self,
        server_url: str,
        api_version: str,
        *,
        timeout: float = 60.0,
        verify_tls: bool = True,
        session: requests.Session | None = None,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.api_version = api_version
        self.timeout = timeout
        self.verify_tls = verify_tls
        self.session = session or requests.Session()
        self.max_retries = max_retries
        self._sleep = sleep
        self._token: str | None = None
        self.site_id: str | None = None
        self._redact: list[str] = []

    # -- plumbing ---------------------------------------------------------
    def _url(self, path: str) -> str:
        return f"{self.server_url}/api/{self.api_version}/{path.lstrip('/')}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        auth: bool = True,
        retry: bool = True,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json"}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            if not self._token:
                raise RuntimeError("not signed in")
            headers["X-Tableau-Auth"] = self._token
        attempts = self.max_retries if retry else 1
        for attempt in range(1, attempts + 1):
            try:
                resp = self.session.request(
                    method,
                    self._url(path),
                    json=json_body,
                    params=params,
                    headers=headers,
                    timeout=self.timeout,
                    verify=self.verify_tls,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                if attempt < attempts:
                    self._sleep(min(2**attempt, 30))
                    continue
                raise TableauApiError(method, path, 0, None, "request failed", type(exc).__name__) from None
            if resp.status_code in _RETRY_STATUSES and attempt < attempts:
                retry_after = resp.headers.get("Retry-After", "")
                delay = float(retry_after) if retry_after.isdigit() else float(min(2**attempt, 30))
                self._sleep(delay)
                continue
            if 300 <= resp.status_code < 400:
                # A redirect usually means the wrong server URL (e.g. a Tableau Cloud pod change).
                raise TableauApiError(
                    method, path, resp.status_code, None, "unexpected redirect", "check tableau.server_url"
                )
            if resp.status_code >= 400:
                code = summary = detail = ""
                try:
                    err = resp.json().get("error", {})
                    code, summary, detail = str(err.get("code", "")), err.get("summary", ""), err.get("detail", "")
                except ValueError:
                    pass
                raise TableauApiError(
                    method,
                    path,
                    resp.status_code,
                    code or None,
                    scrub(str(summary), self._redact),
                    scrub(str(detail), self._redact),
                )
            if not resp.content:
                return {}
            try:
                return resp.json()
            except ValueError:
                raise TableauApiError(method, path, resp.status_code, None, "response was not JSON", "") from None
        raise AssertionError("unreachable")  # pragma: no cover

    # -- auth -------------------------------------------------------------
    def server_info(self) -> tuple[str, str]:
        data = self._request("GET", "serverinfo", auth=False).get("serverInfo", {})
        pv = data.get("productVersion", {})
        product = pv.get("value", "") if isinstance(pv, dict) else str(pv)
        return product, str(data.get("restApiVersion", ""))

    def sign_in_pat(self, token_name: str, token_secret: str, site_content_url: str) -> SignInInfo:
        self._redact = [token_secret]
        body = {
            "credentials": {
                "personalAccessTokenName": token_name,
                "personalAccessTokenSecret": token_secret,
                "site": {"contentUrl": site_content_url},
            }
        }
        data = self._request("POST", "auth/signin", json_body=body, auth=False, retry=False).get("credentials", {})
        token = data.get("token")
        site = data.get("site", {})
        if not token or not site.get("id"):
            raise TableauApiError("POST", "auth/signin", 200, None, "sign-in response missing token or site", "")
        self._token = token
        self.site_id = site["id"]
        return SignInInfo(
            site_id=site["id"], site_content_url=site.get("contentUrl", ""), user_id=data.get("user", {}).get("id", "")
        )

    def sign_out(self) -> None:
        if not self._token:
            return
        try:
            self._request("POST", "auth/signout", retry=False)
        except TableauApiError:
            pass
        finally:
            self._token = None

    def add_redaction(self, *values: str) -> None:
        self._redact.extend(v for v in values if v)

    # -- content ----------------------------------------------------------
    def _paged(self, path: str, outer: str, inner: str, page_size: int = 100) -> Iterator[dict[str, Any]]:
        page = 1
        seen = 0
        while True:
            data = self._request(
                "GET", f"sites/{self.site_id}/{path}", params={"pageSize": page_size, "pageNumber": page}
            )
            items = _as_list(data.get(outer), inner)
            yield from items
            seen += len(items)
            total = int(data.get("pagination", {}).get("totalAvailable", seen))
            if not items or seen >= total:
                return
            page += 1

    def iter_content(self, content_type: str) -> Iterator[dict[str, Any]]:
        plural = _PLURAL[content_type]
        return self._paged(plural, plural, content_type)

    def list_connections(self, content_type: str, content_id: str) -> list[dict[str, Any]]:
        data = self._request("GET", f"sites/{self.site_id}/{_PLURAL[content_type]}/{content_id}/connections")
        return _as_list(data.get("connections"), "connection")

    def update_connection(
        self, content_type: str, content_id: str, connection_id: str, fields: dict[str, str]
    ) -> dict[str, Any]:
        path = f"sites/{self.site_id}/{_PLURAL[content_type]}/{content_id}/connections/{connection_id}"
        return self._request("PUT", path, json_body={"connection": fields}).get("connection", {})

    def update_connections(
        self, content_type: str, content_id: str, connection_ids: list[str], fields: dict[str, str]
    ) -> dict[str, Any]:
        """Plural form (API 3.27+): one request updates several connections of one item.

        The paths are as documented: the data source form ends in ``connections/``,
        the workbook form in ``connections``.
        """
        suffix = "connections/" if content_type == "datasource" else "connections"
        path = f"sites/{self.site_id}/{_PLURAL[content_type]}/{content_id}/{suffix}"
        return self._request("PUT", path, json_body={"connectionLuids": list(connection_ids), "connection": fields})

    def refresh(self, content_type: str, content_id: str) -> str:
        path = f"sites/{self.site_id}/{_PLURAL[content_type]}/{content_id}/refresh"
        job = self._request("POST", path, json_body={}, retry=False).get("job", {})
        if not job.get("id"):
            raise TableauApiError("POST", path, 202, None, "refresh response missing job id", "")
        return job["id"]

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self._request("GET", f"sites/{self.site_id}/jobs/{job_id}").get("job", {})
