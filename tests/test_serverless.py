"""Unit tests for the Lambda handlers: moto for AWS, the dummy Tableau server for Tableau."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
import requests
from moto import mock_aws

from e2e.lambda_shim import resolve
from e2e.render import render_asl, render_pattern
from tableau_rotator.errors import ConfigError, DestinationError, StaleVersionError, WrongDestinationError
from tableau_rotator.serverless import handlers as h
from tableau_rotator.serverless.settings import load_settings, parse_destinations
from tools.fake_tableau import server as fake

REGION = "us-east-1"
FUNCS = ["resolve_version", "load_targets", "update_connection", "summarize", "start_refresh", "poll_refresh"]


@pytest.fixture(autouse=True)
def aws_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": REGION,
        "AWS_REGION": REGION,
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


@pytest.fixture()
def tableau() -> Iterator[fake.FakeTableauServer]:
    with fake.FakeTableauServer() as srv:
        yield srv


class World:
    def __init__(self, tableau: fake.FakeTableauServer) -> None:
        self.tableau = tableau
        self.sm = boto3.client("secretsmanager", region_name=REGION)
        self.secret = self.sm.create_secret(
            Name="example/db", SecretString=json.dumps({"username": fake.USER, "password": "pw-initial-0000"})
        )["ARN"]
        self.pat = self.sm.create_secret(
            Name="example/pat", SecretString=json.dumps({"name": fake.PAT_NAME, "secret": fake.PAT_SECRET})
        )["ARN"]
        self.sfn = boto3.client("stepfunctions", region_name=REGION)
        role = "arn:aws:iam::123456789012:role/x"
        asl = render_asl(
            {f: f"arn:aws:lambda:{REGION}:123456789012:function:tr-{f}" for f in FUNCS},
            f"arn:aws:sns:{REGION}:123456789012:t",
        )
        self.sm_arn = self.sfn.create_state_machine(name="tr-sync", definition=asl, roleArn=role)["stateMachineArn"]

    def destination(self, **tableau_overrides: Any) -> dict[str, Any]:
        t: dict[str, Any] = {
            "server_url": "https://tableau.example.invalid",
            "site_content_url": fake.SITE_CONTENT_URL,
            "expected_site_id": fake.SITE_ID,
            "allow_insecure_http": True,
            "match": {"connection_type": "snowflake", "server_address": fake.SNOWFLAKE, "usernames": [fake.USER]},
        }
        t.update(tableau_overrides)
        return {"name": "site-a", "pat_secret_arn": self.pat, "aws": {"secret_id": self.secret}, "tableau": t}

    def settings(self, **tableau_overrides: Any) -> Any:
        return load_settings(
            {
                "TR_DESTINATIONS_JSON": json.dumps([self.destination(**tableau_overrides)]),
                "TR_TABLEAU_BASE_URL": self.tableau.url,
                "TR_STATE_MACHINE_ARN": self.sm_arn,
                "TR_REFRESH_MAX_POLLS": "3",
            }
        )

    def rotate(self, password: str) -> str:
        return self.sm.put_secret_value(
            SecretId=self.secret, SecretString=json.dumps({"username": fake.USER, "password": password})
        )["VersionId"]

    def current(self) -> str:
        stages = self.sm.describe_secret(SecretId=self.secret)["VersionIdsToStages"]
        return next(v for v, s in stages.items() if "AWSCURRENT" in s)

    def ctx(self, version: str | None = None, only: list[str] | None = None) -> dict[str, Any]:
        return {"secret_arn": self.secret, "version_id": version or self.current(), "only_connections": only or []}

    def passwords(self) -> dict[str, str]:
        return {c: v["password"] for c, v in self.tableau.state.snapshot()["connections"].items()}

    def puts(self) -> list[dict[str, Any]]:
        return [r for r in self.tableau.state.requests if r["method"] == "PUT"]


@pytest.fixture()
def world(tableau: fake.FakeTableauServer) -> Iterator[World]:
    with mock_aws():
        yield World(tableau)


def event_for(secret: str) -> dict[str, Any]:
    return {
        "source": "aws.secretsmanager",
        "detail-type": "AWS Service Event via CloudTrail",
        "detail": {"eventName": "RotationSucceeded", "additionalEventData": {"SecretId": secret}},
    }


# --------------------------------------------------------------------------- naming and settings
def test_execution_name_is_deterministic_and_valid() -> None:
    arn = "arn:aws:secretsmanager:us-east-1:111122223333:secret:x-AbCdEf"
    v = "0b1e5f6a-1111-4222-8333-444455556666"
    a, b = h.execution_name(arn, v), h.execution_name(arn, v)
    assert a == b and v in a and len(a) <= 80
    assert h.execution_name(arn, v, 2).endswith("-r2")
    assert h.execution_name(arn, "weird/ver id") == h.execution_name(arn, "weird-ver-id")


def test_parse_destinations_validation(world: World) -> None:
    good = world.destination()
    parsed = parse_destinations([good], "http://127.0.0.1:1")
    assert parsed[0].config.tableau.server_url == "http://127.0.0.1:1"
    bad = dict(good)
    bad.pop("pat_secret_arn")
    with pytest.raises(ConfigError, match="pat_secret_arn"):
        parse_destinations([bad])
    with pytest.raises(ConfigError, match=r"tableau\.auth"):
        parse_destinations([world.destination(auth={"pat_name_env": "X", "pat_secret_env": "Y"})])
    no_site = world.destination()
    del no_site["tableau"]["expected_site_id"]
    with pytest.raises(ConfigError, match="expected_site_id"):
        parse_destinations([no_site])
    with pytest.raises(ConfigError, match="used twice"):
        parse_destinations([good, good])
    with pytest.raises(ConfigError, match="non-empty"):
        parse_destinations("[]")


def test_service_endpoint_overrides() -> None:
    s = load_settings(
        {
            "TR_DESTINATIONS_JSON": json.dumps(
                [
                    {
                        "name": "a",
                        "pat_secret_arn": "arn:x",
                        "aws": {"secret_id": "arn:s"},
                        "tableau": {
                            "server_url": "https://t.example",
                            "site_content_url": "s",
                            "expected_site_id": fake.SITE_ID,
                            "match": {"connection_type": "snowflake", "server_address": "x", "usernames": ["U"]},
                        },
                    }
                ]
            ),
            "TR_AWS_ENDPOINT_URL": "http://localhost:4566",
            "TR_ENDPOINT_URL_STEPFUNCTIONS": "http://localhost:8083",
        }
    )
    assert s.aws_endpoint_url == "http://localhost:4566"
    assert s.service_endpoints == {"stepfunctions": "http://localhost:8083"}


# --------------------------------------------------------------------------- start
def test_start_from_eventbridge_event_then_duplicate(world: World) -> None:
    s = world.settings()
    v = world.rotate("pw-new-1111")
    first = h.start(event_for(world.secret), settings=s)
    assert first["status"] == "started" and v in first["execution_name"]
    execs = world.sfn.list_executions(stateMachineArn=world.sm_arn)["executions"]
    assert len(execs) == 1
    payload = json.loads(world.sfn.describe_execution(executionArn=first["execution_arn"])["input"])
    assert payload == {"secret_arn": world.secret, "version_id": v, "attempt": 1, "only_connections": []}
    assert "pw-new-1111" not in json.dumps(payload)
    again = h.start(event_for(world.secret), settings=s)
    assert again["status"] == "duplicate"
    assert len(world.sfn.list_executions(stateMachineArn=world.sm_arn)["executions"]) == 1


def test_start_retry_attempt_gets_its_own_name(world: World) -> None:
    s = world.settings()
    v = world.rotate("pw-new-1111")
    h.start({"secret_arn": world.secret}, settings=s)
    retry = h.start({"secret_arn": world.secret, "version_id": v, "attempt": 2, "only_connections": ["k"]}, settings=s)
    assert retry["status"] == "started" and retry["execution_name"].endswith("-r2")


def test_start_refuses_unmapped_and_stale(world: World) -> None:
    s = world.settings()
    other = world.sm.create_secret(Name="other", SecretString="x")["ARN"]
    with pytest.raises(ConfigError, match="not mapped"):
        h.start(event_for(other), settings=s)
    old = world.rotate("pw-a-1111")
    world.rotate("pw-b-2222")
    with pytest.raises(StaleVersionError):
        h.start({"secret_arn": world.secret, "version_id": old}, settings=s)
    with pytest.raises(ConfigError, match="no secret id"):
        h.start({"detail": {}}, settings=s)


def test_start_accepts_secret_name(world: World) -> None:
    res = h.start({"secret_arn": "example/db"}, settings=world.settings())
    assert res["status"] == "started"


# --------------------------------------------------------------------------- resolve / load
def test_resolve_version(world: World) -> None:
    s = world.settings()
    v = world.rotate("pw-x-1111")
    ctx = h.resolve_version({"secret_arn": world.secret, "only_connections": ["A/B/C"]}, settings=s)
    assert ctx["version_id"] == v and ctx["destinations"] == ["site-a"] and ctx["only_connections"] == ["a/b/c"]
    with pytest.raises(StaleVersionError):
        h.resolve_version({"secret_arn": world.secret, "version_id": "not-current"}, settings=s)


def test_load_targets_single_mode(world: World) -> None:
    plan = h.load_targets({"ctx": world.ctx()}, settings=world.settings(verify={"refresh_extracts": True}))
    assert plan["connection_count"] == 4
    assert sorted(c for i in plan["items"] for c in i["connection_ids"]) == sorted(fake.MATCHING)
    assert all(len(i["connection_ids"]) == 1 for i in plan["items"])
    assert sorted(r["content_id"] for r in plan["refresh_candidates"]) == sorted([fake.DS1, fake.DS2])


def test_load_targets_bulk_mode_groups_per_item(world: World) -> None:
    s = world.settings(update_mode="bulk", api_version="3.27")
    plan = h.load_targets({"ctx": world.ctx()}, settings=s)
    assert len(plan["items"]) == 4  # one matching connection per item in the seed data
    assert {i["content_type"] for i in plan["items"]} == {"datasource", "workbook"}


def test_load_targets_only_connections_and_missing(world: World) -> None:
    key = f"datasource/{fake.DS3}/{fake.DS3_C1}"
    plan = h.load_targets({"ctx": world.ctx(only=[key])}, settings=world.settings())
    assert [i["keys"] for i in plan["items"]] == [[key]]
    with pytest.raises(h.NoTargetsError, match="no longer match"):
        h.load_targets({"ctx": world.ctx(only=["datasource/x/y"])}, settings=world.settings())


def test_load_targets_expected_count_and_wrong_site(world: World) -> None:
    with pytest.raises(DestinationError, match="expected_connection_count"):
        h.load_targets({"ctx": world.ctx()}, settings=world.settings(expected_connection_count=5))
    world.tableau.state.set_config({"wrong_site": True})
    with pytest.raises(WrongDestinationError):
        h.load_targets({"ctx": world.ctx()}, settings=world.settings())
    assert world.puts() == []


def test_load_targets_bad_pat_secret(world: World) -> None:
    world.sm.put_secret_value(SecretId=world.pat, SecretString="not json")
    with pytest.raises(ConfigError, match="PAT secret"):
        h.load_targets({"ctx": world.ctx()}, settings=world.settings())


def test_load_targets_retryable_signin(world: World) -> None:
    world.tableau.state.set_config({"failures": [{"path_contains": "auth/signin", "status": 503, "times": 1}]})
    with pytest.raises(h.TableauRetryableError):
        h.load_targets({"ctx": world.ctx()}, settings=world.settings())


# --------------------------------------------------------------------------- update
def _item(world: World, cid: str = fake.DS1_C1, content: str = fake.DS1, kind: str = "datasource") -> dict[str, Any]:
    return {
        "destination": "site-a",
        "content_type": kind,
        "content_id": content,
        "content_name": "x",
        "connection_ids": [cid],
        "keys": [f"{kind}/{content}/{cid}"],
    }


def test_update_connection_sets_new_password(world: World) -> None:
    v = world.rotate("pw-new-9999")
    res = h.update_connection({"ctx": world.ctx(v), "item": _item(world)}, settings=world.settings())
    assert res == {
        "keys": [f"datasource/{fake.DS1}/{fake.DS1_C1}"],
        "ok": True,
        "destination": "site-a",
        "connections": 1,
    }
    assert world.passwords()[fake.DS1_C1] == "pw-new-9999"
    assert world.passwords()[fake.DS2_C1] == fake.OLD_PASSWORD
    assert all("pw-new-9999" not in json.dumps(r) for r in world.tableau.state.requests)  # log is masked


def test_update_connection_bulk(world: World) -> None:
    v = world.rotate("pw-bulk-9999")
    s = world.settings(update_mode="bulk", api_version="3.27")
    h.update_connection({"ctx": world.ctx(v), "item": _item(world, fake.WB1_C1, fake.WB1, "workbook")}, settings=s)
    assert world.passwords()[fake.WB1_C1] == "pw-bulk-9999"
    assert world.puts()[-1]["path"].endswith(f"workbooks/{fake.WB1}/connections")


def test_update_connection_500_is_retryable(world: World) -> None:
    v = world.rotate("pw-new-9999")
    world.tableau.state.set_config({"failures": [{"method": "PUT", "path_contains": fake.DS1_C1, "status": 500}]})
    with pytest.raises(h.TableauRetryableError, match="HTTP 500"):
        h.update_connection({"ctx": world.ctx(v), "item": _item(world)}, settings=world.settings())


def test_update_connection_auth_type_mismatch_is_not_retryable(world: World) -> None:
    v = world.rotate("pw-new-9999")
    world.tableau.state.set_config({"auth_type": {fake.DS1_C1: "auth-keypair"}})
    with pytest.raises(h.TableauUpdateError, match="409"):
        h.update_connection({"ctx": world.ctx(v), "item": _item(world)}, settings=world.settings())
    assert world.passwords()[fake.DS1_C1] == fake.OLD_PASSWORD


def test_update_connection_refuses_stale_version(world: World) -> None:
    old = world.rotate("pw-old-1111")
    world.rotate("pw-newer-2222")
    with pytest.raises(StaleVersionError):
        h.update_connection({"ctx": world.ctx(old), "item": _item(world)}, settings=world.settings())
    assert world.puts() == []


def test_update_connection_wrong_site(world: World) -> None:
    world.tableau.state.set_config({"wrong_site": True})
    with pytest.raises(WrongDestinationError):
        h.update_connection({"ctx": world.ctx(), "item": _item(world)}, settings=world.settings())
    assert world.puts() == []


# --------------------------------------------------------------------------- summarize
def test_summarize_success_and_partial() -> None:
    ctx = {"secret_arn": "arn:s", "version_id": "v1"}
    plan = {"refresh_candidates": [{"destination": "a", "content_id": "d", "name": "n"}]}
    ok = h.summarize({"ctx": ctx, "plan": plan, "results": [{"ok": True, "keys": ["a"]}, {"ok": True, "keys": ["b"]}]})
    assert (ok["total"], ok["succeeded"], ok["failed"], ok["refresh_count"]) == (2, 2, 0, 1)
    assert ok["subject"] == "tableau-rotator: delivered"
    part = h.summarize(
        {
            "ctx": ctx,
            "plan": plan,
            "results": [{"ok": True, "keys": ["a"]}, {"ok": False, "keys": ["b"], "error": "TableauRetryableError"}],
        }
    )
    assert (part["failed"], part["failed_keys"], part["refresh_count"]) == (1, ["b"], 0)
    assert "partial" in part["subject"] and "TableauRetryableError" in part["message"]


# --------------------------------------------------------------------------- refresh
def test_refresh_start_and_poll_success(world: World) -> None:
    s = world.settings(verify={"refresh_extracts": True})
    targets = [{"destination": "site-a", "content_id": fake.DS1, "name": "Orders"}]
    st = h.start_refresh({"ctx": world.ctx(), "targets": targets, "summary_message": "ok."}, settings=s)
    assert len(st["jobs"]) == 1 and not st["done"]
    st = h.poll_refresh({"ctx": world.ctx(), "refresh": st}, settings=s)  # job_polls=1: still running
    assert not st["done"]
    st = h.poll_refresh({"ctx": world.ctx(), "refresh": st}, settings=s)
    assert st["done"] and st["failed"] == 0 and st["completed"] == 1 and "succeeded" in st["message"]


def test_refresh_failure_and_timeout(world: World) -> None:
    s = world.settings()
    targets = [{"destination": "site-a", "content_id": fake.DS1, "name": "Orders"}]
    world.tableau.state.set_config({"job_polls": 0, "job_finish_code": 1})
    st = h.start_refresh({"ctx": world.ctx(), "targets": targets}, settings=s)
    st = h.poll_refresh({"ctx": world.ctx(), "refresh": st}, settings=s)
    assert st["done"] and st["failed"] == 1 and "code 1" in st["message"]
    world.tableau.state.set_config({"job_polls": 99})
    st = h.start_refresh({"ctx": world.ctx(), "targets": targets}, settings=s)
    for _ in range(3):
        st = h.poll_refresh({"ctx": world.ctx(), "refresh": st}, settings=s)
    assert st["done"] and "still running after 3 polls" in st["message"]


def test_refresh_cannot_start_on_live_source(world: World) -> None:
    targets = [{"destination": "site-a", "content_id": fake.DS3, "name": "Live"}]
    st = h.start_refresh({"ctx": world.ctx(), "targets": targets}, settings=world.settings())
    assert st["done"] and st["failed"] == 1


# --------------------------------------------------------------------------- templates, shim, fake
def test_rendered_asl_is_consistent() -> None:
    arns = {f: f"arn:aws:lambda:us-east-1:1:function:p-{f}" for f in FUNCS}
    asl = json.loads(render_asl(arns, "arn:aws:sns:us-east-1:1:t"))

    def walk(states: dict[str, Any]) -> None:
        for name, st in states.items():
            for target in [
                st.get("Next"),
                *[c.get("Next") for c in st.get("Catch", [])],
                *[c.get("Next") for c in st.get("Choices", [])],
                st.get("Default"),
            ]:
                assert target is None or target in states, f"{name} -> {target}"
            if st["Type"] == "Map":
                walk(st["Iterator"]["States"])

    walk(asl["States"])
    update = asl["States"]["UpdateConnections"]["Iterator"]["States"]["UpdateConnection"]
    assert update["Resource"] == arns["update_connection"]
    assert "TableauRetryableError" in update["Retry"][0]["ErrorEquals"]
    assert "${" not in json.dumps(asl)
    pattern = json.loads(render_pattern(["arn:a"]))
    assert pattern["detail"]["additionalEventData"]["SecretId"] == ["arn:a"]


def test_shim_resolves_function_names() -> None:
    assert (
        resolve("arn:aws:lambda:us-east-1:1:function:tableau-rotator-update-connection")
        is h.HANDLERS["update_connection"]
    )
    assert resolve("tableau-rotator-start") is h.HANDLERS["start"]
    assert resolve("x-start-refresh") is h.HANDLERS["start_refresh"]
    with pytest.raises(KeyError):
        resolve("nope")


def test_fake_tableau_requires_auth_and_right_site(tableau: fake.FakeTableauServer) -> None:
    base = f"{tableau.url}/api/3.22"
    r = requests.get(f"{base}/sites/{fake.SITE_ID}/datasources", timeout=5)
    assert r.status_code == 401
    bad = requests.post(
        f"{base}/auth/signin",
        json={
            "credentials": {
                "personalAccessTokenName": fake.PAT_NAME,
                "personalAccessTokenSecret": "wrong",
                "site": {"contentUrl": "fakesite"},
            }
        },
        timeout=5,
    )
    assert bad.status_code == 401
    ok = requests.post(
        f"{base}/auth/signin",
        json={
            "credentials": {
                "personalAccessTokenName": fake.PAT_NAME,
                "personalAccessTokenSecret": fake.PAT_SECRET,
                "site": {"contentUrl": "fakesite"},
            }
        },
        timeout=5,
    )
    token = ok.json()["credentials"]["token"]
    other = requests.get(f"{base}/sites/{fake.WRONG_SITE_ID}/datasources", headers={"X-Tableau-Auth": token}, timeout=5)
    assert other.status_code == 403
    wrong_bulk = requests.put(
        f"{base}/sites/{fake.SITE_ID}/datasources/{fake.DS1}/connections",
        headers={"X-Tableau-Auth": token},
        json={"connectionLuids": [fake.DS1_C1], "connection": {"password": "x"}},
        timeout=5,
    )
    assert wrong_bulk.status_code == 404  # data source bulk form needs the trailing slash
    assert all(r.get("body") is None or "wrong" not in json.dumps(r["body"]) for r in tableau.state.requests)


# --------------------------------------------------------------------------- manual start / retry
def test_manual_payloads() -> None:
    from tableau_rotator.serverless.manual import build_payload

    assert build_payload("arn:s", None, None) == {"secret_arn": "arn:s"}
    assert build_payload("arn:s", "v", None) == {"secret_arn": "arn:s", "version_id": "v"}
    retry = build_payload(None, None, ({"secret_arn": "arn:s", "version_id": "v", "attempt": 2}, ["k1"]))
    assert retry == {"secret_arn": "arn:s", "version_id": "v", "attempt": 3, "only_connections": ["k1"]}
    with pytest.raises(ConfigError, match="nothing to retry"):
        build_payload(None, None, ({"secret_arn": "arn:s", "version_id": "v"}, []))
    with pytest.raises(ConfigError, match="--secret-arn"):
        build_payload(None, None, None)


def test_cli_sfn_start_dry_run(capsys: pytest.CaptureFixture[str]) -> None:
    from tableau_rotator.cli import main

    assert main(["sfn-start", "--secret-arn", "arn:s", "--region", REGION]) == 0
    assert '"secret_arn": "arn:s"' in capsys.readouterr().out
