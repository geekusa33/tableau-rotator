"""Secrets Manager calls, checked against botocore's real service model (Stubber) and moto."""

from __future__ import annotations

import json

import boto3
import pytest
from botocore.stub import Stubber
from moto import mock_aws

from tableau_rotator.aws import SecretsSource
from tableau_rotator.config import AwsConfig
from tableau_rotator.errors import RotationError, RotationTimeoutError, StaleVersionError

from conftest import FakeClock

SECRET = "arn:aws:secretsmanager:us-east-1:123456789012:secret:svc-AbCdEf"
OLD = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
NEW = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
OTHER = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


def make(stub_timeout: float = 30.0):
    client = boto3.client(
        "secretsmanager", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x"
    )  # never used: Stubber intercepts
    clock = FakeClock()
    src = SecretsSource(
        AwsConfig(secret_id=SECRET, timeout_seconds=stub_timeout, poll_interval_seconds=10),
        client=client,
        sleep=clock.sleep,
        clock=clock,
    )
    return src, Stubber(client)


def describe(v2s: dict) -> dict:
    return {"ARN": SECRET, "Name": "svc", "RotationEnabled": True, "VersionIdsToStages": v2s}


def test_rotate_and_wait_with_exact_parameters() -> None:
    src, stub = make()
    stub.add_response(
        "rotate_secret",
        {"ARN": SECRET, "Name": "svc", "VersionId": NEW},
        {"SecretId": SECRET, "ClientRequestToken": NEW, "RotateImmediately": True},
    )
    stub.add_response("describe_secret", describe({OLD: ["AWSCURRENT"], NEW: ["AWSPENDING"]}), {"SecretId": SECRET})
    stub.add_response("describe_secret", describe({OLD: ["AWSPREVIOUS"], NEW: ["AWSCURRENT"]}), {"SecretId": SECRET})
    stub.add_response(
        "get_secret_value",
        {
            "ARN": SECRET,
            "Name": "svc",
            "VersionId": NEW,
            "SecretString": json.dumps({"password": "n"}),
            "VersionStages": ["AWSCURRENT"],
        },
        {"SecretId": SECRET, "VersionId": NEW},
    )
    with stub:
        assert src.rotate(NEW) == NEW
        src.wait_until_current(NEW, OLD)
        value, stages = src.get_value(NEW)
    assert stages == ["AWSCURRENT"] and json.loads(value)["password"] == "n"
    stub.assert_no_pending_responses()


def test_wait_times_out() -> None:
    src, stub = make(stub_timeout=25)
    for _ in range(4):
        stub.add_response("describe_secret", describe({OLD: ["AWSCURRENT"], NEW: ["AWSPENDING"]}), {"SecretId": SECRET})
    with stub, pytest.raises(RotationTimeoutError, match="AWSPENDING"):
        src.wait_until_current(NEW, OLD)


def test_wait_detects_another_rotation() -> None:
    src, stub = make()
    stub.add_response("describe_secret", describe({OLD: ["AWSPREVIOUS"], OTHER: ["AWSCURRENT"]}), {"SecretId": SECRET})
    with stub, pytest.raises(StaleVersionError, match="another rotation"):
        src.wait_until_current(NEW, OLD)


def test_assert_current_rejects_previous_version() -> None:
    src, stub = make()
    stub.add_response("describe_secret", describe({OLD: ["AWSPREVIOUS"], NEW: ["AWSCURRENT"]}), {"SecretId": SECRET})
    with stub, pytest.raises(StaleVersionError, match="not AWSCURRENT"):
        src.assert_current(OLD)


def test_mismatched_version_id_is_an_error() -> None:
    src, stub = make()
    stub.add_response(
        "rotate_secret",
        {"ARN": SECRET, "Name": "svc", "VersionId": OTHER},
        {"SecretId": SECRET, "ClientRequestToken": NEW, "RotateImmediately": True},
    )
    with stub, pytest.raises(RotationError, match="different version id"):
        src.rotate(NEW)


def test_client_errors_report_code_only() -> None:
    src, stub = make()
    stub.add_client_error(
        "rotate_secret",
        service_error_code="AccessDeniedException",
        service_message=f"User arn:aws:iam::123456789012:user/x is not authorized on {SECRET}",
    )
    with stub, pytest.raises(RotationError) as exc:
        src.rotate(NEW)
    assert str(exc.value) == "Secrets Manager rotate_secret failed: AccessDeniedException"


def test_moto_metadata_checks_and_value_read() -> None:
    with mock_aws():
        client = boto3.client("secretsmanager", region_name="us-east-1")
        arn = client.create_secret(Name="svc", SecretString=json.dumps({"password": "p"}))["ARN"]
        src = SecretsSource(AwsConfig(secret_id=arn), client=client)
        desc = src.describe()
        assert "no rotation configured" in " ".join(src.rotation_problems(desc))
        current = src.current_version_id(desc)
        value, stages = src.get_value(current)
        assert json.loads(value) == {"password": "p"} and "AWSCURRENT" in stages
        src.assert_current(current)


def test_moto_missing_secret_is_clear_error() -> None:
    with mock_aws():
        client = boto3.client("secretsmanager", region_name="us-east-1")
        src = SecretsSource(AwsConfig(secret_id="does-not-exist"), client=client)
        with pytest.raises(RotationError, match="ResourceNotFoundException"):
            src.describe()
