"""Tableau Cloud / Tableau Server destination: plain REST calls.

Supported path (passwords): Update Data Source Connection / Update Workbook
Connection with ``userName``, ``password`` and ``embedPassword="true"``, or the
plural Update ... Connections methods (API 3.27+) when ``update_mode`` is ``bulk``.

EXPERIMENTAL (Snowflake key pair): sends ``authenticationType="auth-keypair"``
(API 3.27+) and the PEM private key in a configurable attribute, ``password``
by default. Tableau's documentation does not say which attribute, if any,
carries a private key, so this mode is unverified until tested on a real
non-production site.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from tableau_rotator.config import TableauConfig
from tableau_rotator.credential import Credential
from tableau_rotator.destinations.base import DeliveryResult, Target, VerificationResult
from tableau_rotator.destinations.tableau.client import TableauApiError, TableauClient
from tableau_rotator.errors import ConfigError, DestinationError, VerificationError, WrongDestinationError
from tableau_rotator.redact import fingerprint, scrub

SKIPPED_CONNECTION_TYPES = {"sqlproxy"}  # a workbook's link to a published data source, not a database login


class TableauDestination:
    name = "tableau"
    supported_credential_types = ("password", "snowflake_keypair")

    def __init__(
        self,
        cfg: TableauConfig,
        *,
        credential_type: str = "password",
        env: Mapping[str, str] | None = None,
        client_factory: Callable[[], TableauClient] | None = None,
        keypair_field: str = "password",
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if credential_type not in self.supported_credential_types:
            raise ConfigError(f"Tableau destination does not support credential type {credential_type}")
        self.cfg = cfg
        self.credential_type = credential_type
        self.env = os.environ if env is None else env
        self._client_factory = client_factory or (
            lambda: TableauClient(
                cfg.server_url, cfg.api_version, timeout=cfg.http_timeout_seconds, verify_tls=cfg.verify_tls
            )
        )
        self.keypair_field = keypair_field
        self._sleep = sleep
        self._clock = clock
        self.client: TableauClient | None = None
        self.identity: str | None = None

    # -- connection -------------------------------------------------------
    def _pat(self, write: bool) -> tuple[str, str]:
        name_env, secret_env = self.cfg.pat_name_env, self.cfg.pat_secret_env
        if not write and self.cfg.read_pat_name_env:
            name_env, secret_env = self.cfg.read_pat_name_env, self.cfg.read_pat_secret_env or ""
        name, secret = self.env.get(name_env), self.env.get(secret_env)
        if not name or not secret:
            raise ConfigError(
                f"set environment variables {name_env} and {secret_env} to a Tableau "
                "personal access token name and secret"
            )
        return name, secret

    def connect(self, *, write: bool) -> str:
        if write and not self.cfg.expected_site_id:
            raise ConfigError("tableau.expected_site_id is required for --apply (run `discover` to read it)")
        name, secret = self._pat(write)
        self.client = self._client_factory()
        try:
            info = self.client.sign_in_pat(name, secret, self.cfg.site_content_url)
        except TableauApiError as exc:
            raise DestinationError(f"Tableau sign-in failed: {exc}") from None
        if self.cfg.expected_site_id and info.site_id.lower() != self.cfg.expected_site_id:
            self.close()
            raise WrongDestinationError(
                f"signed in to site {info.site_id} but the config expects {self.cfg.expected_site_id}. "
                "Refusing to continue: check tableau.server_url and tableau.site_content_url"
            )
        if info.site_content_url.lower() != self.cfg.site_content_url.lower():
            self.close()
            raise WrongDestinationError(
                f"signed in to site '{info.site_content_url}' but the config names '{self.cfg.site_content_url}'"
            )
        self.site_id = info.site_id
        self.identity = fingerprint(f"{self.cfg.normalized_server}|{info.site_id.lower()}")
        return self.identity

    def close(self) -> None:
        if self.client is not None:
            self.client.sign_out()
            self.client = None

    def _c(self) -> TableauClient:
        if self.client is None:
            raise RuntimeError("connect() first")
        return self.client

    # -- discovery --------------------------------------------------------
    def _matches(self, conn: dict[str, Any]) -> bool:
        rule = self.cfg.match
        ctype = str(conn.get("type", "")).lower()
        if ctype in SKIPPED_CONNECTION_TYPES or ctype != rule.connection_type:
            return False
        if str(conn.get("serverAddress", "")).lower() != rule.server_address:
            return False
        user = str(conn.get("userName", "")).casefold()
        return user in {u.casefold() for u in rule.usernames}

    def _target(self, content_type: str, content: dict[str, Any], conn: dict[str, Any]) -> Target:
        return Target(
            content_type=content_type,
            content_id=content["id"],
            content_name=content.get("name", ""),
            connection_id=conn["id"],
            connection_type=str(conn.get("type", "")),
            server_address=str(conn.get("serverAddress", "")),
            username=str(conn.get("userName", "")),
            auth_type=str(conn.get("authenticationType", "")),
            project_name=(content.get("project") or {}).get("name", ""),
            has_extracts=bool(content.get("hasExtracts", False)),
        )

    def discover(self) -> list[Target]:
        client = self._c()
        targets: list[Target] = []
        try:
            if self.cfg.pins:
                cache: dict[tuple[str, str], dict[str, Any]] = {}
                for pin in self.cfg.pins:
                    key = (pin.content_type, pin.content_id)
                    if key not in cache:
                        cache[key] = {c["id"]: c for c in client.list_connections(*key)}
                    conn = cache[key].get(pin.connection_id)
                    if conn is None:
                        raise DestinationError(f"pinned connection {pin.key()} was not found on the site")
                    if not self._matches(conn):
                        raise WrongDestinationError(
                            f"pinned connection {pin.key()} no longer matches tableau.match "
                            "(type, server address or username changed)"
                        )
                    targets.append(self._target(pin.content_type, {"id": pin.content_id}, conn))
                return targets
            projects = {p.lower() for p in self.cfg.project_names}
            for ctype in self.cfg.content_types:
                for content in client.iter_content(ctype):
                    if projects and (content.get("project") or {}).get("name", "").lower() not in projects:
                        continue
                    for conn in client.list_connections(ctype, content["id"]):
                        if self._matches(conn):
                            targets.append(self._target(ctype, content, conn))
        except TableauApiError as exc:
            raise DestinationError(f"discovery failed: {exc}") from None
        return targets

    def check_expected_count(self, targets: list[Target]) -> None:
        n = self.cfg.expected_connection_count
        if n is not None and len(targets) != n:
            raise DestinationError(
                f"found {len(targets)} matching connection(s) but tableau.expected_connection_count is {n}. "
                "Run `discover` and update the config if the change is intended"
            )

    # -- delivery ---------------------------------------------------------
    def _fields(self, credential: Credential) -> dict[str, str]:
        if credential.kind == "password":
            fields = {"password": credential.password or "", "embedPassword": "true"}
            if credential.username:
                fields["userName"] = credential.username
            return fields
        # EXPERIMENTAL: the attribute that carries the key is not documented by Tableau.
        return {
            "authenticationType": "auth-keypair",
            "userName": credential.username or "",
            self.keypair_field: credential.private_key_pem or "",
            "embedPassword": "true",
        }

    def _check_response(self, credential: Credential, resp: dict[str, Any]) -> str | None:
        got_user = resp.get("userName")
        if credential.username and got_user is not None and got_user.casefold() != credential.username.casefold():
            return "Tableau returned a different username than was sent"
        got_auth = resp.get("authenticationType")
        if credential.kind == "snowflake_keypair" and got_auth is not None and got_auth != "auth-keypair":
            return f"Tableau reports authenticationType '{got_auth}', not 'auth-keypair'"
        return None

    def deliver(
        self, credential: Credential, targets: Iterable[Target], on_result: Callable[[DeliveryResult], None]
    ) -> list[DeliveryResult]:
        client = self._c()
        if credential.kind != self.credential_type:
            raise DestinationError(
                f"credential is {credential.kind}, destination configured for {self.credential_type}"
            )
        if credential.kind == "snowflake_keypair" and credential.private_key_passphrase:
            raise DestinationError(
                "the secret has a private key passphrase, and the Tableau REST API documents no attribute for it; "
                "use an unencrypted PKCS#8 key for the experimental key-pair mode"
            )
        client.add_redaction(*credential.secret_strings())
        secrets = credential.secret_strings()
        fields = self._fields(credential)
        results: list[DeliveryResult] = []

        def emit(r: DeliveryResult) -> None:
            results.append(r)
            on_result(r)

        targets = list(targets)
        if self.cfg.update_mode == "bulk":
            groups: dict[tuple[str, str], list[Target]] = {}
            for t in targets:
                groups.setdefault((t.content_type, t.content_id), []).append(t)
            for (ctype, cid), group in groups.items():
                try:
                    resp = client.update_connections(ctype, cid, [t.connection_id for t in group], fields)
                    problem = self._check_response(credential, resp.get("connection") or resp)
                    for t in group:
                        emit(DeliveryResult(t, problem is None, problem))
                except TableauApiError as exc:
                    for t in group:
                        emit(DeliveryResult(t, False, scrub(str(exc), secrets), exc.status, exc.code))
            return results

        for t in targets:
            try:
                resp = client.update_connection(t.content_type, t.content_id, t.connection_id, fields)
                problem = self._check_response(credential, resp)
                emit(DeliveryResult(t, problem is None, problem))
            except TableauApiError as exc:
                emit(DeliveryResult(t, False, scrub(str(exc), secrets), exc.status, exc.code))
        return results

    # -- verification -----------------------------------------------------
    def verify(self, targets: Iterable[Target]) -> VerificationResult:
        client = self._c()
        targets = list(targets)
        refreshable: dict[str, Target] = {}
        for t in targets:
            if t.content_type == "datasource" and t.has_extracts:
                refreshable.setdefault(t.content_id, t)
        skipped = len({(t.content_type, t.content_id) for t in targets}) - len(refreshable)
        if not refreshable:
            return VerificationResult(
                ok=False,
                checked=0,
                skipped=skipped,
                note="no extract data sources among the targets; verify live "
                "connections manually, then run `confirm --verified`",
            )
        jobs: dict[str, str] = {}
        failures: list[str] = []
        for cid, t in refreshable.items():
            try:
                jobs[client.refresh("datasource", cid)] = t.content_name or cid
            except TableauApiError as exc:
                failures.append(f"could not start refresh for data source '{t.content_name}': {exc}")
        deadline = self._clock() + self.cfg.verify.timeout_seconds
        pending = dict(jobs)
        while pending:
            for job_id in list(pending):
                try:
                    job = client.get_job(job_id)
                except TableauApiError as exc:
                    failures.append(f"could not read job {job_id}: {exc}")
                    pending.pop(job_id)
                    continue
                if job.get("completedAt"):
                    name = pending.pop(job_id)
                    if str(job.get("finishCode")) != "0":
                        failures.append(f"extract refresh for '{name}' finished with code {job.get('finishCode')}")
            if pending and self._clock() >= deadline:
                failures.append(
                    f"{len(pending)} refresh job(s) still running after {self.cfg.verify.timeout_seconds:.0f}s"
                )
                break
            if pending:
                self._sleep(self.cfg.verify.poll_interval_seconds)
        return VerificationResult(ok=not failures, checked=len(jobs), skipped=skipped, failures=tuple(failures))


__all__ = ["TableauDestination", "VerificationError"]
