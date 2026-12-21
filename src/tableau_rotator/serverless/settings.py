"""Settings for the Lambda functions, read from environment variables.

Nothing here is a secret. The Tableau personal access token is read from
Secrets Manager at run time (``pat_secret_arn``), never from the environment.

Environment variables:

``TR_DESTINATIONS_JSON``
    JSON list of destination mappings (see ``examples/destinations.example.json``). Each entry is a
    tableau-rotator config (``name``, ``aws.secret_id``, ``credential``, ``tableau``) plus
    ``pat_secret_arn``, the ARN of the secret holding ``{"name": ..., "secret": ...}`` for the
    Tableau PAT. ``tableau.auth`` and ``state_dir`` do not apply here.
``TR_TABLEAU_BASE_URL``
    Optional. Replaces every destination's ``tableau.server_url`` (for pointing at a local fake).
``TR_AWS_ENDPOINT_URL`` / ``AWS_ENDPOINT_URL``
    Optional. Endpoint for every AWS client (LocalStack, moto server).
``TR_ENDPOINT_URL_SECRETSMANAGER`` / ``TR_ENDPOINT_URL_STEPFUNCTIONS``
    Optional. Per-service endpoint, overriding the one above (e.g. moto for Secrets Manager and
    Step Functions Local for Step Functions).
``TR_STATE_MACHINE_ARN``
    The state machine the start function starts.
``TR_REFRESH_MAX_POLLS``
    Optional, default 120. How many job polls before a refresh counts as timed out.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tableau_rotator.config import Config, parse_config
from tableau_rotator.errors import ConfigError

_PAT_ENV_NAME = "TR_PAT_NAME"
_PAT_ENV_SECRET = "TR_PAT_SECRET"
_SERVICES = ("secretsmanager", "stepfunctions")


@dataclass(frozen=True)
class Destination:
    config: Config
    pat_secret_arn: str

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def secret_id(self) -> str:
        return self.config.aws.secret_id


def parse_destinations(raw: Any, base_url_override: str | None = None) -> list[Destination]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"TR_DESTINATIONS_JSON is not valid JSON: line {exc.lineno}") from None
    if not isinstance(raw, list) or not raw:
        raise ConfigError("TR_DESTINATIONS_JSON must be a non-empty JSON list")
    out: list[Destination] = []
    names: set[str] = set()
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"destination [{i}] must be an object")
        entry = json.loads(json.dumps(entry))  # deep copy
        pat_arn = entry.pop("pat_secret_arn", None)
        if not pat_arn or not isinstance(pat_arn, str):
            raise ConfigError(f"destination [{i}].pat_secret_arn is required")
        tableau = entry.get("tableau")
        if isinstance(tableau, dict):
            if "auth" in tableau:
                raise ConfigError(f"destination [{i}].tableau.auth does not apply; use pat_secret_arn")
            tableau["auth"] = {"pat_name_env": _PAT_ENV_NAME, "pat_secret_env": _PAT_ENV_SECRET}
            if base_url_override:
                tableau["server_url"] = base_url_override.rstrip("/")
        entry.setdefault("state_dir", "/tmp/tableau-rotator-unused")  # noqa: S108 - unused in Lambda
        cfg = parse_config(entry, Path(f"/destinations/{i}.json"))
        if not cfg.tableau.expected_site_id:
            raise ConfigError(f"destination '{cfg.name}' needs tableau.expected_site_id")
        if cfg.name in names:
            raise ConfigError(f"destination name '{cfg.name}' is used twice")
        names.add(cfg.name)
        out.append(Destination(cfg, pat_arn))
    return out


@dataclass(frozen=True)
class Settings:
    destinations: tuple[Destination, ...]
    aws_endpoint_url: str | None
    state_machine_arn: str | None
    refresh_max_polls: int
    service_endpoints: dict[str, str] = field(default_factory=dict)

    def for_secret(self, secret_id: str) -> list[Destination]:
        return [d for d in self.destinations if d.secret_id == secret_id]

    def by_name(self, name: str) -> Destination:
        for d in self.destinations:
            if d.name == name:
                return d
        raise ConfigError(f"unknown destination '{name}'")


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    raw = env.get("TR_DESTINATIONS_JSON")
    if not raw:
        raise ConfigError("TR_DESTINATIONS_JSON is not set")
    return Settings(
        destinations=tuple(parse_destinations(raw, env.get("TR_TABLEAU_BASE_URL") or None)),
        aws_endpoint_url=env.get("TR_AWS_ENDPOINT_URL") or env.get("AWS_ENDPOINT_URL") or None,
        state_machine_arn=env.get("TR_STATE_MACHINE_ARN") or None,
        refresh_max_polls=int(env.get("TR_REFRESH_MAX_POLLS", "120")),
        service_endpoints={
            svc: env[f"TR_ENDPOINT_URL_{svc.upper()}"] for svc in _SERVICES if env.get(f"TR_ENDPOINT_URL_{svc.upper()}")
        },
    )


def pat_env(name: str, secret: str) -> dict[str, str]:
    """The environment mapping TableauDestination reads its PAT from."""
    return {_PAT_ENV_NAME: name, _PAT_ENV_SECRET: secret}
