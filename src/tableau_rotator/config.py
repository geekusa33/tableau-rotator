"""Configuration loading and validation.

Configs are JSON. They hold identifiers (secret ARN, server URL, connection
usernames) but never secret values: Tableau personal access tokens are read
from environment variables named in the config.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from tableau_rotator.errors import ConfigError
from tableau_rotator.redact import fingerprint

CREDENTIAL_TYPES = ("password", "snowflake_keypair")
CONTENT_TYPES = ("datasource", "workbook")
UPDATE_MODES = ("single", "bulk")
# Connection attributes documented for Update ... Connection(s); none of these may carry the key.
_RESERVED_FIELDS = {
    "serverAddress",
    "serverPort",
    "authenticationType",
    "userName",
    "embedPassword",
    "queryTaggingEnabled",
}
_LUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_API_VERSION = re.compile(r"^\d+\.\d+$")


@dataclass(frozen=True)
class AwsConfig:
    secret_id: str
    region: str | None = None
    profile: str | None = None
    timeout_seconds: float = 900.0
    poll_interval_seconds: float = 10.0


@dataclass(frozen=True)
class CredentialConfig:
    type: str = "password"
    format: str = "json"
    password_key: str = "password"
    username_key: str | None = "username"
    private_key_key: str = "private_key"
    passphrase_key: str | None = "private_key_passphrase"
    experimental_keypair: bool = False
    keypair_field: str = "password"


@dataclass(frozen=True)
class Pin:
    content_type: str
    content_id: str
    connection_id: str

    def key(self) -> str:
        return f"{self.content_type}/{self.content_id}/{self.connection_id}"


@dataclass(frozen=True)
class MatchRule:
    connection_type: str
    server_address: str
    usernames: tuple[str, ...]


@dataclass(frozen=True)
class VerifyConfig:
    refresh_extracts: bool = False
    timeout_seconds: float = 1800.0
    poll_interval_seconds: float = 15.0


@dataclass(frozen=True)
class TableauConfig:
    server_url: str
    site_content_url: str
    match: MatchRule
    expected_site_id: str | None = None
    api_version: str = "3.22"
    pat_name_env: str = "TABLEAU_PAT_NAME"
    pat_secret_env: str = "TABLEAU_PAT_SECRET"
    read_pat_name_env: str | None = None
    read_pat_secret_env: str | None = None
    content_types: tuple[str, ...] = CONTENT_TYPES
    project_names: tuple[str, ...] = ()
    expected_connection_count: int | None = None
    pins: tuple[Pin, ...] = ()
    verify: VerifyConfig = field(default_factory=VerifyConfig)
    http_timeout_seconds: float = 60.0
    verify_tls: bool = True
    allow_insecure_http: bool = False
    update_mode: str = "single"

    @property
    def normalized_server(self) -> str:
        p = urlparse(self.server_url)
        return f"{p.scheme}://{(p.hostname or '').lower()}{':' + str(p.port) if p.port else ''}"

    @property
    def destination_ref(self) -> str:
        """Non-reversible id of the server + site this config writes to."""
        site = self.expected_site_id or f"content:{self.site_content_url}"
        return fingerprint(f"{self.normalized_server}|{site.lower()}")


@dataclass(frozen=True)
class Config:
    name: str
    path: Path
    aws: AwsConfig
    credential: CredentialConfig
    tableau: TableauConfig
    state_dir: Path
    raw_fingerprint: str

    @property
    def secret_ref(self) -> str:
        return fingerprint(self.aws.secret_id)


def _require(d: dict[str, Any], key: str, where: str) -> Any:
    if key not in d or d[key] in (None, ""):
        raise ConfigError(f"{where}.{key} is required")
    return d[key]


def _check_keys(d: dict[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(d) - allowed)
    if unknown:
        raise ConfigError(f"unknown key(s) in {where}: {', '.join(unknown)}")


def _positive(value: Any, where: str) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{where} must be a number") from None
    if v <= 0:
        raise ConfigError(f"{where} must be greater than 0")
    return v


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{where} must be true or false")
    return value


def parse_config(data: dict[str, Any], path: Path) -> Config:
    if not isinstance(data, dict):
        raise ConfigError("config root must be a JSON object")
    _check_keys(data, {"name", "state_dir", "aws", "credential", "tableau", "$schema", "comment"}, "config")

    name = str(_require(data, "name", "config"))
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name):
        raise ConfigError("config.name may only contain letters, digits, '.', '_' and '-' (max 64)")

    # AWS
    a = _require(data, "aws", "config")
    _check_keys(a, {"secret_id", "region", "profile", "timeout_seconds", "poll_interval_seconds"}, "aws")
    aws = AwsConfig(
        secret_id=str(_require(a, "secret_id", "aws")),
        region=a.get("region"),
        profile=a.get("profile"),
        timeout_seconds=_positive(a.get("timeout_seconds", 900), "aws.timeout_seconds"),
        poll_interval_seconds=_positive(a.get("poll_interval_seconds", 10), "aws.poll_interval_seconds"),
    )

    # Credential
    c = data.get("credential", {})
    _check_keys(
        c,
        {
            "type",
            "format",
            "password_key",
            "username_key",
            "private_key_key",
            "passphrase_key",
            "experimental_keypair",
            "keypair_field",
        },
        "credential",
    )
    cred = CredentialConfig(
        type=c.get("type", "password"),
        format=c.get("format", "json"),
        password_key=c.get("password_key", "password"),
        username_key=c.get("username_key", "username"),
        private_key_key=c.get("private_key_key", "private_key"),
        passphrase_key=c.get("passphrase_key", "private_key_passphrase"),
        experimental_keypair=_bool(c.get("experimental_keypair", False), "credential.experimental_keypair"),
        keypair_field=str(c.get("keypair_field", "password")),
    )
    if cred.type not in CREDENTIAL_TYPES:
        raise ConfigError(f"credential.type must be one of {', '.join(CREDENTIAL_TYPES)}")
    if cred.format not in ("json", "plaintext"):
        raise ConfigError("credential.format must be 'json' or 'plaintext'")
    if cred.type == "snowflake_keypair":
        if not cred.experimental_keypair:
            raise ConfigError(
                "credential.type 'snowflake_keypair' is EXPERIMENTAL and unverified against a live Tableau site; "
                "set credential.experimental_keypair to true to use it"
            )
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,63}", cred.keypair_field) or cred.keypair_field in _RESERVED_FIELDS:
            raise ConfigError(
                "credential.keypair_field must be a connection attribute name other than "
                + ", ".join(sorted(_RESERVED_FIELDS))
            )
    elif "experimental_keypair" in c or "keypair_field" in c:
        raise ConfigError("credential.experimental_keypair and keypair_field only apply to type 'snowflake_keypair'")
    if cred.format == "plaintext" and cred.type != "password":
        raise ConfigError("credential.format 'plaintext' is only valid for type 'password'")

    # Tableau
    t = _require(data, "tableau", "config")
    _check_keys(
        t,
        {
            "server_url",
            "site_content_url",
            "expected_site_id",
            "api_version",
            "auth",
            "match",
            "content_types",
            "project_names",
            "expected_connection_count",
            "pins",
            "verify",
            "http_timeout_seconds",
            "verify_tls",
            "allow_insecure_http",
            "update_mode",
        },
        "tableau",
    )
    server_url = str(_require(t, "server_url", "tableau")).rstrip("/")
    parsed = urlparse(server_url)
    allow_http = _bool(t.get("allow_insecure_http", False), "tableau.allow_insecure_http")
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise ConfigError("tableau.server_url must be an absolute https:// URL")
    if parsed.scheme == "http" and not allow_http:
        raise ConfigError("tableau.server_url must use https (set allow_insecure_http only for local testing)")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ConfigError("tableau.server_url must be the server root, without a path such as /#/site/...")
    if "site_content_url" not in t:
        raise ConfigError('tableau.site_content_url is required (use "" for the Default site on Server)')

    expected_site_id = t.get("expected_site_id")
    if expected_site_id is not None and not _LUID.match(str(expected_site_id)):
        raise ConfigError("tableau.expected_site_id must be a site LUID like 1a2b3c4d-....")

    api_version = str(t.get("api_version", "3.22"))
    if not _API_VERSION.match(api_version):
        raise ConfigError("tableau.api_version must look like 3.22")

    auth = t.get("auth", {})
    _check_keys(auth, {"pat_name_env", "pat_secret_env", "read_pat_name_env", "read_pat_secret_env"}, "tableau.auth")
    if bool(auth.get("read_pat_name_env")) != bool(auth.get("read_pat_secret_env")):
        raise ConfigError("tableau.auth.read_pat_name_env and read_pat_secret_env must be set together")

    m = _require(t, "match", "tableau")
    _check_keys(m, {"connection_type", "server_address", "usernames"}, "tableau.match")
    usernames = m.get("usernames")
    if not isinstance(usernames, list) or not usernames or not all(isinstance(u, str) and u for u in usernames):
        raise ConfigError("tableau.match.usernames must be a non-empty list of strings")
    folded = [u.casefold() for u in usernames]
    if len(set(folded)) != len(folded):
        raise ConfigError("tableau.match.usernames contains duplicates (compared case-insensitively)")
    match = MatchRule(
        connection_type=str(_require(m, "connection_type", "tableau.match")).lower(),
        server_address=str(_require(m, "server_address", "tableau.match")).lower(),
        usernames=tuple(usernames),
    )

    content_types = tuple(t.get("content_types", list(CONTENT_TYPES)))
    if not content_types or any(ct not in CONTENT_TYPES for ct in content_types):
        raise ConfigError(f"tableau.content_types entries must be from {', '.join(CONTENT_TYPES)}")
    if len(set(content_types)) != len(content_types):
        raise ConfigError("tableau.content_types contains duplicates")

    pins: list[Pin] = []
    for i, p in enumerate(t.get("pins", [])):
        _check_keys(p, {"content_type", "content_id", "connection_id"}, f"tableau.pins[{i}]")
        pin = Pin(
            str(_require(p, "content_type", f"tableau.pins[{i}]")),
            str(_require(p, "content_id", f"tableau.pins[{i}]")),
            str(_require(p, "connection_id", f"tableau.pins[{i}]")),
        )
        if pin.content_type not in CONTENT_TYPES:
            raise ConfigError(f"tableau.pins[{i}].content_type must be datasource or workbook")
        if not (_LUID.match(pin.content_id) and _LUID.match(pin.connection_id)):
            raise ConfigError(f"tableau.pins[{i}] ids must be LUIDs")
        pins.append(pin)
    keys = [p.key().lower() for p in pins]
    if len(set(keys)) != len(keys):
        raise ConfigError("tableau.pins lists the same connection more than once")

    count = t.get("expected_connection_count")
    if count is not None and (not isinstance(count, int) or isinstance(count, bool) or count < 1):
        raise ConfigError("tableau.expected_connection_count must be a positive integer")

    v = t.get("verify", {})
    _check_keys(v, {"refresh_extracts", "timeout_seconds", "poll_interval_seconds"}, "tableau.verify")
    verify = VerifyConfig(
        refresh_extracts=_bool(v.get("refresh_extracts", False), "tableau.verify.refresh_extracts"),
        timeout_seconds=_positive(v.get("timeout_seconds", 1800), "tableau.verify.timeout_seconds"),
        poll_interval_seconds=_positive(v.get("poll_interval_seconds", 15), "tableau.verify.poll_interval_seconds"),
    )

    update_mode = str(t.get("update_mode", "single"))
    if update_mode not in UPDATE_MODES:
        raise ConfigError("tableau.update_mode must be 'single' or 'bulk'")
    needs_327 = []
    if update_mode == "bulk":
        needs_327.append("update_mode 'bulk' (Update ... Connections)")
    if cred.type == "snowflake_keypair":
        needs_327.append("credential type 'snowflake_keypair' (authenticationType)")
    if needs_327 and tuple(int(x) for x in api_version.split(".")) < (3, 27):
        raise ConfigError(f"tableau.api_version must be 3.27 or later for {' and '.join(needs_327)}")

    tableau = TableauConfig(
        server_url=server_url,
        site_content_url=str(t["site_content_url"]),
        match=match,
        expected_site_id=str(expected_site_id).lower() if expected_site_id else None,
        api_version=api_version,
        pat_name_env=auth.get("pat_name_env", "TABLEAU_PAT_NAME"),
        pat_secret_env=auth.get("pat_secret_env", "TABLEAU_PAT_SECRET"),
        read_pat_name_env=auth.get("read_pat_name_env"),
        read_pat_secret_env=auth.get("read_pat_secret_env"),
        content_types=content_types,
        project_names=tuple(t.get("project_names", [])),
        expected_connection_count=count,
        pins=tuple(pins),
        verify=verify,
        http_timeout_seconds=_positive(t.get("http_timeout_seconds", 60), "tableau.http_timeout_seconds"),
        verify_tls=_bool(t.get("verify_tls", True), "tableau.verify_tls"),
        allow_insecure_http=allow_http,
        update_mode=update_mode,
    )

    state_raw = data.get("state_dir", ".tableau-rotator")
    state_dir = Path(os.path.expanduser(str(state_raw)))
    if not state_dir.is_absolute():
        state_dir = (path.parent / state_dir).resolve()

    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return Config(
        name=name,
        path=path,
        aws=aws,
        credential=cred,
        tableau=tableau,
        state_dir=state_dir,
        raw_fingerprint=fingerprint(canonical),
    )


def load_config(path: str | os.PathLike[str]) -> Config:
    p = Path(path).resolve()
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config {p}: {exc.strerror}") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{p.name} is not valid JSON: line {exc.lineno} column {exc.colno}") from None
    return parse_config(data, p)


def find_duplicates(configs: list[Config]) -> list[str]:
    """Return human-readable problems for configs that would fight over the same thing."""
    problems: list[str] = []
    by_secret: dict[str, list[Config]] = {}
    by_target: dict[tuple[str, str, str, str], list[Config]] = {}
    by_name: dict[str, list[Config]] = {}
    for cfg in configs:
        by_secret.setdefault(cfg.secret_ref, []).append(cfg)
        by_name.setdefault(cfg.name, []).append(cfg)
        for user in cfg.tableau.match.usernames:
            k = (
                cfg.tableau.destination_ref,
                cfg.tableau.match.connection_type,
                cfg.tableau.match.server_address,
                user.casefold(),
            )
            by_target.setdefault(k, []).append(cfg)
    for group in by_secret.values():
        if len(group) > 1:
            problems.append("same AWS secret in: " + ", ".join(str(c.path.name) for c in group))
    for group in by_name.values():
        if len(group) > 1:
            problems.append(f"same config name '{group[0].name}' in: " + ", ".join(c.path.name for c in group))
    for group in by_target.values():
        if len(group) > 1:
            problems.append(
                "same Tableau site and connection username matched by: " + ", ".join(c.path.name for c in group)
            )
    return problems
