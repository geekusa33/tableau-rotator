"""EXPERIMENTAL key-pair mode: request shape and guard rails only. Unverified against live Tableau."""

from __future__ import annotations

import json

import pytest

from tableau_rotator.config import CredentialConfig
from tableau_rotator.credential import parse_secret_string
from tableau_rotator.errors import ConfigError, DestinationError, PartialDeliveryError, RotationError
from tableau_rotator.journal import Journal

from conftest import C1, C2, C4, USER, Harness

PEM_OLD = "-----BEGIN PRIVATE KEY-----\nOLDKEYMATERIAL\n-----END PRIVATE KEY-----\n"
KP = {"type": "snowflake_keypair", "experimental_keypair": True}


def keypair_harness(tmp_path, credential=None, api="3.27", initial=None):
    return Harness(
        tmp_path,
        {"credential": credential or KP, "tableau.api_version": api},
        initial=initial or {"username": USER, "private_key": PEM_OLD},
    )


def test_parse_keypair_secret() -> None:
    c = parse_secret_string(
        json.dumps({"username": "U", "private_key": PEM_OLD, "private_key_passphrase": "pp"}),
        CredentialConfig(type="snowflake_keypair"),
    )
    assert c.kind == "snowflake_keypair" and c.private_key_passphrase == "pp"
    assert "OLDKEY" not in repr(c) and "pp" not in repr(c)
    with pytest.raises(RotationError, match="PEM"):
        parse_secret_string(
            json.dumps({"username": "U", "private_key": "nope"}), CredentialConfig(type="snowflake_keypair")
        )


def test_keypair_needs_explicit_experimental_opt_in(tmp_path) -> None:
    with pytest.raises(ConfigError, match="EXPERIMENTAL"):
        keypair_harness(tmp_path, credential={"type": "snowflake_keypair"})


def test_keypair_requires_api_327(tmp_path) -> None:
    with pytest.raises(ConfigError, match=r"3\.27"):
        keypair_harness(tmp_path, api="3.26")


@pytest.mark.parametrize("field", ["userName", "authenticationType", "embedPassword", "bad field", ""])
def test_keypair_field_cannot_be_a_reserved_or_invalid_name(tmp_path, field) -> None:
    with pytest.raises(ConfigError, match="keypair_field"):
        keypair_harness(tmp_path, credential={**KP, "keypair_field": field})


def test_keypair_options_rejected_for_password_type(tmp_path) -> None:
    with pytest.raises(ConfigError, match="only apply"):
        Harness(tmp_path, {"credential": {"type": "password", "keypair_field": "password"}})


def test_keypair_sends_auth_type_and_pem_in_password_by_default(tmp_path) -> None:
    h = keypair_harness(tmp_path)
    result = h.engine().rotate(apply=True)
    new_pem = json.loads(h.sm.values[result.version_id])["private_key"]
    assert new_pem != PEM_OLD
    assert {c for _, c, _ in h.tableau.updates} == {C1, C2, C4}
    for _, _, fields in h.tableau.updates:
        assert fields == {
            "authenticationType": "auth-keypair",
            "userName": USER,
            "password": new_pem,
            "embedPassword": "true",
        }
    text = Journal(h.cfg.state_dir, h.cfg.secret_ref).path.read_text()
    assert "PRIVATE KEY" not in text and new_pem not in text
    assert all(new_pem not in line for line in h.output)


def test_keypair_field_is_configurable(tmp_path) -> None:
    h = keypair_harness(tmp_path, credential={**KP, "keypair_field": "privateKey"})
    h.engine().rotate(apply=True)
    fields = h.tableau.updates[0][2]
    assert "privateKey" in fields and "password" not in fields


def test_keypair_with_passphrase_is_refused_before_any_write(tmp_path) -> None:
    h = keypair_harness(tmp_path, initial={"username": USER, "private_key": PEM_OLD, "private_key_passphrase": "pp"})
    with pytest.raises(DestinationError, match="passphrase"):
        h.engine().rotate(apply=True)
    assert h.tableau.updates == []


def test_keypair_reports_failure_if_tableau_keeps_another_auth_type(tmp_path) -> None:
    h = keypair_harness(tmp_path)
    orig_send = h.tableau.send

    def send(request, **kwargs):
        resp = orig_send(request, **kwargs)
        if request.method == "PUT":
            body = json.loads(resp.content)
            body["connection"]["authenticationType"] = "auth-user-pass"
            resp._content = json.dumps(body).encode()
        return resp

    h.tableau.send = send
    with pytest.raises(PartialDeliveryError):
        h.engine().rotate(apply=True)
    assert any("not 'auth-keypair'" in line for line in h.output)
