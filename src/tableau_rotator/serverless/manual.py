"""Manual start and retry of the deployed workflow (used by `tableau-rotator sfn-start`)."""

from __future__ import annotations

import json
from typing import Any

from tableau_rotator.errors import ConfigError, RotatorError


def failed_from_execution(sfn: Any, execution_arn: str) -> tuple[dict[str, Any], list[str]]:
    """Return the execution's input and the connection keys its Summarize state reported as failed."""
    d = sfn.describe_execution(executionArn=execution_arn)
    original = json.loads(d.get("input") or "{}")
    failed: list[str] = []
    kwargs: dict[str, Any] = {"executionArn": execution_arn, "maxResults": 1000}
    while True:
        page = sfn.get_execution_history(**kwargs)
        for e in page["events"]:
            det = e.get("stateExitedEventDetails")
            if det and det.get("name") == "Summarize":
                failed = list((json.loads(det["output"]).get("summary") or {}).get("failed_keys") or [])
        if not page.get("nextToken"):
            break
        kwargs["nextToken"] = page["nextToken"]
    return original, failed


def build_payload(
    secret_arn: str | None, version_id: str | None, retry_from: tuple[dict[str, Any], list[str]] | None
) -> dict[str, Any]:
    if retry_from is not None:
        original, failed = retry_from
        if not failed:
            raise ConfigError("that execution reported no failed connections; nothing to retry")
        return {
            "secret_arn": original["secret_arn"],
            "version_id": original["version_id"],
            "attempt": int(original.get("attempt", 1)) + 1,
            "only_connections": failed,
        }
    if not secret_arn:
        raise ConfigError("give --secret-arn, or --retry-failed-from EXECUTION_ARN")
    payload: dict[str, Any] = {"secret_arn": secret_arn}
    if version_id:
        payload["version_id"] = version_id
    return payload


def invoke_start(lam: Any, function_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    resp = lam.invoke(FunctionName=function_name, Payload=json.dumps(payload).encode())
    body = json.loads(resp["Payload"].read() or b"{}")
    if resp.get("FunctionError"):
        raise RotatorError(f"start function failed: {body.get('errorType')}: {body.get('errorMessage')}")
    return body
