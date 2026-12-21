"""End-to-end scenarios, shared by the local runner (moto + Step Functions Local) and the LocalStack runner.

Each scenario drives the deployed workflow the way production would: a new
secret version is written, a CloudTrail-shaped RotationSucceeded event goes to
the start function, Step Functions runs, and the dummy Tableau server's state
is checked afterwards.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import requests

from tools.fake_tableau import server as fake

USER = fake.USER


@dataclass
class Harness:
    sm: Any
    sfn: Any
    sqs: Any
    queue_url: str
    state_machine_arn: str
    secret_arn: str
    fake_url: str
    trigger: Callable[[dict[str, Any]], dict[str, Any]]
    route_event: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
    timeout: float = 180.0
    log: list[str] = field(default_factory=list)

    # -- fake tableau ---------------------------------------------------------
    def fake_state(self) -> dict[str, Any]:
        return requests.get(f"{self.fake_url}/_admin/state", timeout=10).json()

    def fake_requests(self) -> list[dict[str, Any]]:
        return requests.get(f"{self.fake_url}/_admin/requests", timeout=10).json()["requests"]

    def fake_config(self, config: dict[str, Any]) -> None:
        requests.post(f"{self.fake_url}/_admin/config", json=config, timeout=10).raise_for_status()

    def puts(self) -> list[dict[str, Any]]:
        return [r for r in self.fake_requests() if r["method"] == "PUT"]

    def passwords(self) -> dict[str, str]:
        return {cid: c["password"] for cid, c in self.fake_state()["connections"].items()}

    # -- aws ------------------------------------------------------------------
    def rotate(self, password: str) -> str:
        """Simulate a finished Secrets Manager rotation: a new version becomes AWSCURRENT."""
        resp = self.sm.put_secret_value(
            SecretId=self.secret_arn,
            ClientRequestToken=str(uuid.uuid4()),
            SecretString=json.dumps({"username": USER, "password": password}),
            VersionStages=["AWSCURRENT"],
        )
        return resp["VersionId"]

    def rotation_event(self) -> dict[str, Any]:
        return {
            "version": "0",
            "id": str(uuid.uuid4()),
            "detail-type": "AWS Service Event via CloudTrail",
            "source": "aws.secretsmanager",
            "account": "123456789012",
            "region": "us-east-1",
            "resources": [],
            "detail": {
                "eventVersion": "1.08",
                "eventSource": "secretsmanager.amazonaws.com",
                "eventName": "RotationSucceeded",
                "eventType": "AwsServiceEvent",
                "additionalEventData": {"SecretId": self.secret_arn},
            },
        }

    def wait(self, execution_arn: str) -> dict[str, Any]:
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            d = self.sfn.describe_execution(executionArn=execution_arn)
            if d["status"] != "RUNNING":
                return d
            time.sleep(0.5)
        raise AssertionError(f"execution still running after {self.timeout}s")

    def explain(self, execution_arn: str) -> str:
        """The error events of an execution, for diagnosing a failed check."""
        lines = []
        for e in self.history(execution_arn):
            for key, det in e.items():
                if key.endswith("EventDetails") and isinstance(det, dict) and ("error" in det or "cause" in det):
                    lines.append(f"{e['type']}: {det.get('error')} {str(det.get('cause'))[:300]}")
        return "\n".join(lines)

    def history(self, execution_arn: str) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {"executionArn": execution_arn, "maxResults": 1000}
        while True:
            page = self.sfn.get_execution_history(**kwargs)
            events.extend(page["events"])
            if not page.get("nextToken"):
                return events
            kwargs["nextToken"] = page["nextToken"]

    def state_output(self, execution_arn: str, state: str) -> dict[str, Any] | None:
        for e in self.history(execution_arn):
            det = e.get("stateExitedEventDetails")
            if det and det.get("name") == state:
                return json.loads(det["output"])
        return None

    def failed_keys(self, execution_arn: str) -> list[str]:
        out = self.state_output(execution_arn, "Summarize") or {}
        return list((out.get("summary") or {}).get("failed_keys") or [])

    def sns_messages(self, wait: float = 5.0) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            resp = self.sqs.receive_message(QueueUrl=self.queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=1)
            msgs = resp.get("Messages", [])
            for m in msgs:
                body = json.loads(m["Body"])
                out.append({"subject": body.get("Subject", ""), "message": body.get("Message", "")})
                self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=m["ReceiptHandle"])
            if out and not msgs:
                break
        return out

    def executions(self) -> list[dict[str, Any]]:
        return self.sfn.list_executions(stateMachineArn=self.state_machine_arn, maxResults=100)["executions"]


def check(cond: bool, what: str, results: list[tuple[str, bool]]) -> None:
    results.append((what, bool(cond)))
    print(f"    [{'PASS' if cond else 'FAIL'}] {what}", flush=True)


def event_pattern(h: Harness, results: list[tuple[str, bool]]) -> None:
    if h.route_event is None:
        return
    print("\n== EventBridge rule routing", flush=True)
    other = h.rotation_event()
    other["detail"]["additionalEventData"]["SecretId"] = h.secret_arn + "-other"
    check(h.route_event(other) is None, "EventBridge rule does not route RotationSucceeded for other secrets", results)
    wrong = h.rotation_event()
    wrong["detail"]["eventName"] = "RotationFailed"
    check(h.route_event(wrong) is None, "EventBridge rule does not route RotationFailed", results)


def rotation_trigger(h: Harness, results: list[tuple[str, bool]]) -> dict[str, Any]:
    """Send the RotationSucceeded event through EventBridge when the harness can, else straight to start."""
    ev = h.rotation_event()
    if h.route_event is None:
        return h.trigger(ev)
    delivered = h.route_event(ev)
    check(delivered is not None, "EventBridge rule routed the RotationSucceeded event to its target", results)
    return h.trigger(delivered or ev)


def happy_path(h: Harness, results: list[tuple[str, bool]]) -> dict[str, Any]:
    print("\n== scenario 1: happy path (rotation -> all connections updated -> extract refresh)", flush=True)
    h.fake_config({"job_polls": 1, "job_finish_code": 0})
    before = h.passwords()
    version = h.rotate("pw-happy-1111")
    started = rotation_trigger(h, results)
    check(started["status"] == "started", f"start function started execution {started.get('execution_name')}", results)
    check(version in started["execution_name"], "execution name contains the secret version id", results)
    d = h.wait(started["execution_arn"])
    check(d["status"] == "SUCCEEDED", f"execution status SUCCEEDED (got {d['status']})", results)
    if d["status"] != "SUCCEEDED":
        print(h.explain(started["execution_arn"]))
    after = h.passwords()
    check(
        all(after[c] == "pw-happy-1111" for c in fake.MATCHING),
        "all 4 matching connections have the new password",
        results,
    )
    check(after[fake.DS2_C2] == before[fake.DS2_C2], "non-matching user connection untouched", results)
    check(after[fake.WB1_C2] == before[fake.WB1_C2], "sqlproxy connection untouched", results)
    jobs = h.fake_state()["jobs"]
    check(
        len(jobs) == 2 and all(j.get("finishCode") == "0" for j in jobs.values()),
        f"2 extract refresh jobs ran and finished with code 0 (got {len(jobs)})",
        results,
    )
    msgs = h.sns_messages()
    check(any("refreshed" in m["subject"] for m in msgs), "SNS summary published (delivered and refreshed)", results)
    puts = h.puts()
    check(len(puts) == 4, f"exactly 4 Update Connection PUTs (got {len(puts)})", results)
    secret_leak = any("pw-happy-1111" in json.dumps(e, default=str) for e in h.history(started["execution_arn"]))
    check(not secret_leak, "new password does not appear anywhere in execution history", results)
    return {"event": h.rotation_event(), "version": version, "execution_arn": started["execution_arn"]}


def idempotent_rerun(h: Harness, results: list[tuple[str, bool]], prev: dict[str, Any]) -> None:
    print("\n== scenario 2: idempotent re-run with the same version id", flush=True)
    puts_before = len(h.puts())
    execs_before = len(h.executions())
    again = h.trigger(prev["event"])
    check(
        again["status"] == "duplicate",
        f"second RotationSucceeded event is a duplicate (got {again['status']})",
        results,
    )
    again2 = h.trigger({"secret_arn": h.secret_arn, "version_id": prev["version"]})
    check(again2["status"] == "duplicate", "manual start with the same version id is a duplicate", results)
    time.sleep(1)
    check(len(h.executions()) == execs_before, "no new execution was created", results)
    check(len(h.puts()) == puts_before, "no extra Tableau writes", results)


def partial_then_retry(h: Harness, results: list[tuple[str, bool]]) -> None:
    print("\n== scenario 3: partial failure, then retry only the failed connection", flush=True)
    h.fake_config(
        {
            "failures": [
                {"method": "PUT", "path_contains": fake.DS2_C1, "status": 500, "times": 1},  # recovered by Retry
                {"method": "PUT", "path_contains": fake.DS3_C1, "status": 500, "times": -1},  # exhausts Retry
            ]
        }
    )
    puts_before = len(h.puts())
    version = h.rotate("pw-partial-2222")
    started = rotation_trigger(h, results)
    d = h.wait(started["execution_arn"])
    check(d["status"] == "FAILED", f"execution status FAILED (got {d['status']})", results)
    hist = h.history(started["execution_arn"])
    fail = next((e for e in hist if e["type"] == "ExecutionFailed"), {})
    check(
        fail.get("executionFailedEventDetails", {}).get("error") == "PartialDelivery",
        "failure is PartialDelivery",
        results,
    )
    pw = h.passwords()
    updated = [c for c in fake.MATCHING if pw[c] == "pw-partial-2222"]
    check(
        sorted(updated) == sorted([fake.DS1_C1, fake.DS2_C1, fake.WB1_C1]),
        "3 of 4 connections updated (DS2 recovered after one 500 via Step Functions Retry)",
        results,
    )
    check(pw[fake.DS3_C1] == "pw-happy-1111", "the always-failing connection still has the previous password", results)
    ds3_puts = [r for r in h.puts()[puts_before:] if fake.DS3_C1 in r["path"]]
    check(
        len(ds3_puts) >= 2,
        f"Step Functions retried the failing connection before recording it as failed ({len(ds3_puts)} attempts)",
        results,
    )
    msgs = h.sns_messages()
    check(any("partial" in m["subject"] for m in msgs), "SNS partial-delivery notice published", results)
    failed = h.failed_keys(started["execution_arn"])
    check(
        failed == [f"datasource/{fake.DS3}/{fake.DS3_C1}"],
        f"execution summary lists the failed key ({failed})",
        results,
    )

    h.fake_config({"failures": []})
    puts_before = len(h.puts())
    retry = h.trigger({"secret_arn": h.secret_arn, "version_id": version, "attempt": 2, "only_connections": failed})
    check(
        retry["status"] == "started" and retry["execution_name"].endswith("-r2"),
        f"retry started as {retry.get('execution_name')}",
        results,
    )
    d2 = h.wait(retry["execution_arn"])
    check(d2["status"] == "SUCCEEDED", f"retry execution SUCCEEDED (got {d2['status']})", results)
    check(h.passwords()[fake.DS3_C1] == "pw-partial-2222", "failed connection now has the new password", results)
    new_puts = h.puts()[puts_before:]
    check(len(new_puts) == 1, f"retry made exactly 1 Tableau write (got {len(new_puts)})", results)
    h.sns_messages(wait=2)


def wrong_site(h: Harness, results: list[tuple[str, bool]]) -> None:
    print("\n== scenario 4: wrong site refused", flush=True)
    h.fake_config({"wrong_site": True})
    puts_before = len(h.puts())
    before = h.passwords()
    h.rotate("pw-wrongsite-3333")
    started = rotation_trigger(h, results)
    d = h.wait(started["execution_arn"])
    check(d["status"] == "FAILED", f"execution status FAILED (got {d['status']})", results)
    hist = h.history(started["execution_arn"])
    caught = [
        e
        for e in hist
        if e.get("taskFailedEventDetails", {}).get("error") == "WrongDestinationError"
        or e.get("lambdaFunctionFailedEventDetails", {}).get("error") == "WrongDestinationError"
    ]
    check(bool(caught), "LoadTargets failed with WrongDestinationError", results)
    check(len(h.puts()) == puts_before, "zero Tableau writes", results)
    check(h.passwords() == before, "no connection password changed", results)
    msgs = h.sns_messages()
    check(any("WrongDestinationError" in m["message"] for m in msgs), "SNS failure notice names the error", results)
    h.fake_config({"wrong_site": False})


def stale_version(h: Harness, results: list[tuple[str, bool]]) -> None:
    print("\n== scenario 5: stale version refused (a newer rotation already won)", flush=True)
    old = h.rotate("pw-stale-4444")
    h.rotate("pw-newer-5555")
    try:
        h.trigger({"secret_arn": h.secret_arn, "version_id": old})
        refused = False
    except Exception as exc:  # the start function raises StaleVersionError
        refused = "StaleVersionError" in f"{type(exc).__name__} {exc}"
    check(refused, "start refuses a version that is no longer AWSCURRENT", results)


def run_all(h: Harness) -> list[tuple[str, bool]]:
    results: list[tuple[str, bool]] = []
    steps: list[tuple[str, Callable[[], Any]]] = [
        ("eventbridge routing", lambda: event_pattern(h, results)),
    ]
    prev: dict[str, Any] = {}
    steps += [
        ("happy path", lambda: prev.update(happy_path(h, results))),
        ("idempotent re-run", lambda: idempotent_rerun(h, results, prev)),
        ("partial failure then retry", lambda: partial_then_retry(h, results)),
        ("wrong site", lambda: wrong_site(h, results)),
        ("stale version", lambda: stale_version(h, results)),
    ]
    for name, step in steps:
        try:
            step()
        except Exception as exc:  # report and keep going, so one broken scenario does not hide the rest
            check(False, f"{name} raised {type(exc).__name__}: {exc}", results)
    return results
