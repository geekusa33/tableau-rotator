"""The contract a destination implements.

A destination is anything that stores a copy of the credential: a BI server's
saved connections, a scheduler's connection store, and so on. The engine only
talks to this interface, so a new destination (for example Power BI or
MicroStrategy, both of which expose credential updates over REST) is one new
module and needs no change to rotation, journaling or locking.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

from tableau_rotator.credential import Credential
from tableau_rotator.redact import fingerprint


@dataclass(frozen=True)
class Target:
    """One stored copy of the credential, e.g. one connection in one data source."""

    content_type: str
    content_id: str
    content_name: str
    connection_id: str
    connection_type: str
    server_address: str
    username: str
    auth_type: str = ""
    project_name: str = ""
    has_extracts: bool = False

    @property
    def key(self) -> str:
        return f"{self.content_type}/{self.content_id}/{self.connection_id}".lower()

    @property
    def ref(self) -> str:
        """Fingerprint written to the journal instead of the ids themselves."""
        return fingerprint(self.key)


@dataclass(frozen=True)
class DeliveryResult:
    target: Target
    ok: bool
    error: str | None = None
    http_status: int | None = None
    code: str | None = None


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    checked: int
    skipped: int
    failures: tuple[str, ...] = ()
    note: str = ""


class Destination(Protocol):
    name: str
    supported_credential_types: tuple[str, ...]

    def connect(self, *, write: bool) -> str:
        """Sign in and check this is the intended server/site. Returns an identity fingerprint."""

    def discover(self) -> list[Target]:
        """List the stored copies of the credential. Must not read or need the secret value."""

    def deliver(
        self, credential: Credential, targets: Iterable[Target], on_result: Callable[[DeliveryResult], None]
    ) -> list[DeliveryResult]:
        """Write the credential to each target. Report each result through ``on_result`` as it happens."""

    def verify(self, targets: Iterable[Target]) -> VerificationResult:
        """Optional downstream check that the new credential works."""

    def close(self) -> None: ...
