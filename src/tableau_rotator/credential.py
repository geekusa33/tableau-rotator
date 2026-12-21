"""Parsing a Secrets Manager value into the credential a destination needs."""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass, field

from tableau_rotator.config import CredentialConfig
from tableau_rotator.errors import RotationError


@dataclass(frozen=True)
class Credential:
    """A secret value held in memory only. ``repr`` never shows secret material."""

    kind: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    private_key_pem: str | None = field(default=None, repr=False)
    private_key_passphrase: str | None = field(default=None, repr=False)

    def secret_strings(self) -> list[str]:
        """Strings that must never appear in output (used for scrubbing error text)."""
        return [s for s in (self.password, self.private_key_pem, self.private_key_passphrase) if s]

    def same_secret_as(self, other: Credential) -> bool:
        """Constant-time comparison of the secret material (not the username)."""

        def eq(a: str | None, b: str | None) -> bool:
            return hmac.compare_digest((a or "").encode(), (b or "").encode())

        if self.kind != other.kind:
            return False
        if self.kind == "password":
            return eq(self.password, other.password)
        return eq(self.private_key_pem, other.private_key_pem)


def parse_secret_string(secret_string: str, cfg: CredentialConfig) -> Credential:
    if cfg.format == "plaintext":
        if not secret_string:
            raise RotationError("secret value is empty")
        return Credential(kind="password", password=secret_string)

    try:
        data = json.loads(secret_string)
    except json.JSONDecodeError:
        raise RotationError(
            "secret value is not JSON; set credential.format to 'plaintext' if the secret stores the bare password"
        ) from None
    if not isinstance(data, dict):
        raise RotationError("secret JSON must be an object")

    username = None
    if cfg.username_key:
        username = data.get(cfg.username_key)
        if username is not None and not isinstance(username, str):
            raise RotationError(f"secret key '{cfg.username_key}' must be a string")

    if cfg.type == "password":
        pw = data.get(cfg.password_key)
        if not isinstance(pw, str) or not pw:
            raise RotationError(f"secret JSON has no non-empty string key '{cfg.password_key}'")
        return Credential(kind="password", username=username, password=pw)

    pem = data.get(cfg.private_key_key)
    if not isinstance(pem, str) or "PRIVATE KEY-----" not in pem:
        raise RotationError(f"secret key '{cfg.private_key_key}' must hold a PEM private key")
    passphrase = data.get(cfg.passphrase_key) if cfg.passphrase_key else None
    if passphrase is not None and not isinstance(passphrase, str):
        raise RotationError(f"secret key '{cfg.passphrase_key}' must be a string")
    if not username:
        raise RotationError(f"key-pair secrets must include the Snowflake username under '{cfg.username_key}'")
    return Credential(
        kind="snowflake_keypair", username=username, private_key_pem=pem, private_key_passphrase=passphrase or None
    )
