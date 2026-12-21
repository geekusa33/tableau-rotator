"""AWS Secrets Manager: trigger rotation and wait for the exact version to go live."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from tableau_rotator.config import AwsConfig
from tableau_rotator.errors import RotationError, RotationTimeoutError, StaleVersionError

CURRENT = "AWSCURRENT"
PENDING = "AWSPENDING"


def _client_error_code(exc: Exception) -> str | None:
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        return resp.get("Error", {}).get("Code")
    return None


def make_client(cfg: AwsConfig) -> Any:
    import boto3  # imported lazily so `demo` and `validate` work without AWS setup

    session = boto3.Session(profile_name=cfg.profile, region_name=cfg.region)
    return session.client("secretsmanager")


class SecretsSource:
    """Thin wrapper over the Secrets Manager calls this tool needs.

    ``describe`` and ``wait_until_current`` never read the secret value, so the
    read-only commands can run with ``secretsmanager:DescribeSecret`` only.
    """

    def __init__(
        self,
        cfg: AwsConfig,
        client: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg
        self._client = client
        self._sleep = sleep
        self._clock = clock

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = make_client(self.cfg)
        return self._client

    def _call(self, name: str, **kwargs: Any) -> dict[str, Any]:
        try:
            return getattr(self.client, name)(SecretId=self.cfg.secret_id, **kwargs)
        except Exception as exc:  # botocore raises many types; keep the message free of values
            code = _client_error_code(exc)
            if code is None:
                raise RotationError(f"Secrets Manager {name} failed: {type(exc).__name__}") from exc
            raise RotationError(f"Secrets Manager {name} failed: {code}") from exc

    def describe(self) -> dict[str, Any]:
        return self._call("describe_secret")

    @staticmethod
    def current_version_id(desc: dict[str, Any]) -> str:
        for vid, stages in desc.get("VersionIdsToStages", {}).items():
            if CURRENT in stages:
                return vid
        raise RotationError("secret has no AWSCURRENT version")

    @staticmethod
    def rotation_problems(desc: dict[str, Any]) -> list[str]:
        problems = []
        if desc.get("DeletedDate"):
            problems.append("secret is scheduled for deletion")
        if not desc.get("RotationEnabled") and not desc.get("RotationLambdaARN"):
            problems.append("secret has no rotation configured (no rotation function or managed rotation)")
        pending = [v for v, s in desc.get("VersionIdsToStages", {}).items() if PENDING in s and CURRENT not in s]
        if pending:
            problems.append(
                "an AWSPENDING version already exists; a previous rotation did not finish. "
                "Resolve it in Secrets Manager before rotating again"
            )
        return problems

    def get_value(self, version_id: str) -> tuple[str, list[str]]:
        resp = self._call("get_secret_value", VersionId=version_id)
        if "SecretString" not in resp:
            raise RotationError("secret version has no SecretString (binary secrets are not supported)")
        return resp["SecretString"], list(resp.get("VersionStages", []))

    def rotate(self, token: str) -> str:
        resp = self._call("rotate_secret", ClientRequestToken=token, RotateImmediately=True)
        vid = resp.get("VersionId")
        if vid != token:
            raise RotationError("Secrets Manager returned a different version id than the one requested")
        return vid

    def stages_of(self, version_id: str) -> list[str]:
        return list(self.describe().get("VersionIdsToStages", {}).get(version_id, []))

    def assert_current(self, version_id: str) -> None:
        desc = self.describe()
        stages = desc.get("VersionIdsToStages", {}).get(version_id)
        if stages is None:
            raise StaleVersionError(f"version {version_id} no longer exists on the secret")
        if CURRENT not in stages:
            current = self.current_version_id(desc)
            raise StaleVersionError(
                f"version {version_id} is not AWSCURRENT (it is {', '.join(stages) or 'unlabelled'}; "
                f"AWSCURRENT is {current}). Refusing to deliver an old credential."
            )

    def wait_until_current(self, version_id: str, previous_version_id: str) -> None:
        deadline = self._clock() + self.cfg.timeout_seconds
        while True:
            desc = self.describe()
            v2s = desc.get("VersionIdsToStages", {})
            if CURRENT in v2s.get(version_id, []):
                return
            current = self.current_version_id(desc)
            if current not in (version_id, previous_version_id):
                raise StaleVersionError(
                    f"AWSCURRENT moved to {current}, which is neither the requested version nor the "
                    "previous one; another rotation ran at the same time"
                )
            if self._clock() >= deadline:
                raise RotationTimeoutError(
                    f"version {version_id} did not become AWSCURRENT within {self.cfg.timeout_seconds:.0f}s "
                    f"(stages now: {', '.join(v2s.get(version_id, [])) or 'none'})"
                )
            self._sleep(self.cfg.poll_interval_seconds)
