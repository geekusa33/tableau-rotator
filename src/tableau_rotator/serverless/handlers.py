"""AWS Lambda handlers for the Step Functions workflow.

One deployment package, one handler per function:

=====================  ==========================================================
start                  EventBridge target (RotationSucceeded) and manual entry point.
                       Resolves the AWSCURRENT version and starts the state machine
                       with an execution name built from the version id, so the same
                       rotation is never delivered twice by accident.
resolve_version        First state. Confirms the version is still AWSCURRENT.
load_targets           Signs in to each mapped Tableau site, checks the site id,
                       finds the matching connections and returns the work items.
update_connection      Map iterator. Reads the secret by version id and updates one
                       connection (or one item's connections in bulk mode).
summarize              Counts results and builds the notification text.
start_refresh          Optional. Starts extract refreshes for affected data sources.
poll_refresh           Optional. Polls the refresh jobs.
=====================  ==========================================================

Secret values never enter the state machine's input or output (and so never
appear in execution history): each function that needs the value reads it
from Secrets Manager by version id.

Errors are raised as exceptions whose class names the state machine matches in
Retry/Catch: ``TableauRetryableError`` (5xx/429/network, retried),
``TableauUpdateError``, ``StaleVersionError``, ``WrongDestinationError``,
``NoTargetsError``.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from tableau_rotator.credential import parse_secret_string
from tableau_rotator.destinations.base import Target
from tableau_rotator.destinations.tableau import TableauDestination
from tableau_rotator.destinations.tableau.client import TableauApiError
from tableau_rotator.errors import (
    ConfigError,
    DestinationError,
    StaleVersionError,
    WrongDestinationError,
)
from tableau_rotator.redact import fingerprint, scrub
from tableau_rotator.serverless.settings import Destination, Settings, load_settings, pat_env

CURRENT = "AWSCURRENT"
RETRYABLE_STATUSES = {0, 408, 429, 500, 502, 503, 504}
_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")

__all__ = [
    "NoTargetsError",
    "StaleVersionError",
    "TableauRetryableError",
    "TableauUpdateError",
    "WrongDestinationError",
    "execution_name",
    "load_targets",
    "poll_refresh",
    "resolve_version",
    "start",
    "start_refresh",
    "summarize",
    "update_connection",
]


class TableauRetryableError(DestinationError):
    """A Tableau call failed in a way worth retrying (5xx, 429, timeout, network)."""


class TableauUpdateError(DestinationError):
    """A Tableau update failed in a way retrying will not fix (4xx, response mismatch)."""


class NoTargetsError(DestinationError):
    """No matching connections were found, so there is nothing to deliver."""


# --------------------------------------------------------------------------- AWS plumbing
def _client(service: str, settings: Settings) -> Any:
    import boto3

    kwargs: dict[str, Any] = {}
    endpoint = settings.service_endpoints.get(service) or settings.aws_endpoint_url
    if endpoint:
        kwargs["endpoint_url"] = endpoint
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    if region:
        kwargs["region_name"] = region
    return boto3.client(service, **kwargs)


def _error_code(exc: Exception) -> str | None:
    resp = getattr(exc, "response", None)
    return resp.get("Error", {}).get("Code") if isinstance(resp, dict) else None


def _describe(sm: Any, secret_id: str) -> dict[str, Any]:
    try:
        return sm.describe_secret(SecretId=secret_id)
    except Exception as exc:
        raise ConfigError(
            f"cannot describe secret {fingerprint(secret_id)}: {_error_code(exc) or type(exc).__name__}"
        ) from None


def _current_version(described: dict[str, Any]) -> str:
    for vid, stages in (described.get("VersionIdsToStages") or {}).items():
        if CURRENT in stages:
            return vid
    raise StaleVersionError("the secret has no AWSCURRENT version")


def execution_name(secret_arn: str, version_id: str, attempt: int = 1) -> str:
    """Deterministic execution name: one execution per secret version (and retry attempt)."""
    name = f"tr-{fingerprint(secret_arn, 12)}-{_NAME_UNSAFE.sub('-', version_id)}"
    if attempt > 1:
        name += f"-r{attempt}"
    return name[:80]


def _read_pat(sm: Any, dest: Destination) -> tuple[str, str]:
    try:
        raw = sm.get_secret_value(SecretId=dest.pat_secret_arn)["SecretString"]
        data = json.loads(raw)
        name, secret = data["name"], data["secret"]
    except (KeyError, ValueError, TypeError):
        raise ConfigError(f"PAT secret for destination '{dest.name}' must be JSON with 'name' and 'secret'") from None
    except Exception as exc:
        raise ConfigError(
            f"cannot read PAT secret for '{dest.name}': {_error_code(exc) or type(exc).__name__}"
        ) from None
    if not name or not secret:
        raise ConfigError(f"PAT secret for destination '{dest.name}' has an empty name or secret")
    return name, secret


def _connect(sm: Any, dest: Destination) -> TableauDestination:
    name, secret = _read_pat(sm, dest)
    cfg = dest.config
    d = TableauDestination(
        cfg.tableau,
        credential_type=cfg.credential.type,
        env=pat_env(name, secret),
        keypair_field=cfg.credential.keypair_field,
    )
    try:
        d.connect(write=True)
    except WrongDestinationError:
        raise
    except DestinationError as exc:
        status = getattr(exc.__context__, "status", None)
        if isinstance(exc.__context__, TableauApiError) and status in RETRYABLE_STATUSES:
            raise TableauRetryableError(str(exc)) from None
        raise
    return d


def _ctx(event: dict[str, Any]) -> dict[str, Any]:
    ctx = event.get("ctx", event)
    if not ctx.get("secret_arn") or not ctx.get("version_id"):
        raise ConfigError("input needs ctx.secret_arn and ctx.version_id")
    return ctx


# --------------------------------------------------------------------------- start
def _secret_from_event(event: dict[str, Any]) -> str | None:
    detail = event.get("detail")
    if isinstance(detail, dict):
        extra = detail.get("additionalEventData") or {}
        params = detail.get("requestParameters") or {}
        return extra.get("SecretId") or params.get("secretId")
    return event.get("secret_arn")


def start(event: dict[str, Any], context: Any = None, *, settings: Settings | None = None) -> dict[str, Any]:
    """EventBridge target and manual entry point. Starts at most one execution per version."""
    settings = settings or load_settings()
    if not settings.state_machine_arn:
        raise ConfigError("TR_STATE_MACHINE_ARN is not set")
    given = _secret_from_event(event)
    if not given:
        raise ConfigError("event has no secret id (expected detail.additionalEventData.SecretId or secret_arn)")
    sm = _client("secretsmanager", settings)
    described = _describe(sm, given)
    arn = described["ARN"]
    if not settings.for_secret(arn):
        raise ConfigError(f"secret {fingerprint(arn)} is not mapped to any Tableau destination")
    current = _current_version(described)
    version_id = event.get("version_id") or current
    if version_id != current:
        raise StaleVersionError(f"version {version_id} is not AWSCURRENT (current is {current})")
    attempt = int(event.get("attempt", 1))
    only = list(event.get("only_connections") or [])
    name = execution_name(arn, version_id, attempt)
    sfn = _client("stepfunctions", settings)
    exec_arn = settings.state_machine_arn.replace(":stateMachine:", ":execution:") + ":" + name
    try:
        existing = sfn.describe_execution(executionArn=exec_arn)
        return {
            "status": "duplicate",
            "execution_name": name,
            "execution_arn": exec_arn,
            "existing_status": existing.get("status"),
        }
    except Exception as exc:
        if _error_code(exc) not in ("ExecutionDoesNotExist", "ResourceNotFoundException"):
            raise
    payload = {"secret_arn": arn, "version_id": version_id, "attempt": attempt, "only_connections": only}
    try:
        resp = sfn.start_execution(stateMachineArn=settings.state_machine_arn, name=name, input=json.dumps(payload))
    except Exception as exc:
        if _error_code(exc) == "ExecutionAlreadyExists":
            return {"status": "duplicate", "execution_name": name, "execution_arn": exec_arn}
        raise
    return {"status": "started", "execution_name": name, "execution_arn": resp["executionArn"]}


# --------------------------------------------------------------------------- states
def resolve_version(event: dict[str, Any], context: Any = None, *, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or load_settings()
    secret_id = event.get("secret_arn")
    if not secret_id:
        raise ConfigError("input needs secret_arn")
    sm = _client("secretsmanager", settings)
    described = _describe(sm, secret_id)
    arn = described["ARN"]
    dests = settings.for_secret(arn)
    if not dests:
        raise ConfigError(f"secret {fingerprint(arn)} is not mapped to any Tableau destination")
    current = _current_version(described)
    version_id = event.get("version_id") or current
    if version_id != current:
        raise StaleVersionError(f"version {version_id} is no longer AWSCURRENT (current is {current})")
    return {
        "secret_arn": arn,
        "version_id": version_id,
        "attempt": int(event.get("attempt", 1)),
        "only_connections": [k.lower() for k in event.get("only_connections") or []],
        "destinations": [d.name for d in dests],
    }


def load_targets(event: dict[str, Any], context: Any = None, *, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or load_settings()
    ctx = _ctx(event)
    only = set(ctx.get("only_connections") or [])
    sm = _client("secretsmanager", settings)
    items: list[dict[str, Any]] = []
    refresh: list[dict[str, Any]] = []
    found_keys: set[str] = set()
    for dest in settings.for_secret(ctx["secret_arn"]):
        d = _connect(sm, dest)
        try:
            targets = d.discover()
            if not only:
                d.check_expected_count(targets)
        finally:
            d.close()
        if only:
            targets = [t for t in targets if t.key in only]
        found_keys.update(t.key for t in targets)
        groups: dict[tuple[str, str], list[Target]] = {}
        for t in targets:
            if dest.config.tableau.update_mode == "bulk":
                groups.setdefault((t.content_type, t.content_id), []).append(t)
            else:
                groups[(t.content_type, t.key)] = [t]
        for group in groups.values():
            first = group[0]
            items.append(
                {
                    "destination": dest.name,
                    "content_type": first.content_type,
                    "content_id": first.content_id,
                    "content_name": first.content_name,
                    "connection_ids": [t.connection_id for t in group],
                    "keys": [t.key for t in group],
                }
            )
        if dest.config.tableau.verify.refresh_extracts:
            seen: set[str] = set()
            for t in targets:
                if t.content_type == "datasource" and t.has_extracts and t.content_id not in seen:
                    seen.add(t.content_id)
                    refresh.append({"destination": dest.name, "content_id": t.content_id, "name": t.content_name})
    missing = only - found_keys
    if missing:
        raise NoTargetsError(f"{len(missing)} requested connection(s) no longer match: {', '.join(sorted(missing))}")
    if not items:
        raise NoTargetsError("no matching Tableau connections were found")
    return {"items": items, "connection_count": len(found_keys), "refresh_candidates": refresh}


def update_connection(
    event: dict[str, Any], context: Any = None, *, settings: Settings | None = None
) -> dict[str, Any]:
    settings = settings or load_settings()
    ctx = _ctx(event)
    item = event["item"]
    dest = settings.by_name(item["destination"])
    if dest.secret_id != ctx["secret_arn"]:
        raise ConfigError(f"destination '{dest.name}' is not mapped to this secret")
    sm = _client("secretsmanager", settings)
    current = _current_version(_describe(sm, ctx["secret_arn"]))
    if current != ctx["version_id"]:
        # A newer rotation won: never push an older password over a newer one.
        raise StaleVersionError(f"version {ctx['version_id']} is no longer AWSCURRENT (current is {current})")
    value = sm.get_secret_value(SecretId=ctx["secret_arn"], VersionId=ctx["version_id"])["SecretString"]
    credential = parse_secret_string(value, dest.config.credential)
    d = _connect(sm, dest)
    try:
        targets = [
            Target(item["content_type"], item["content_id"], item.get("content_name", ""), cid, "", "", "")
            for cid in item["connection_ids"]
        ]
        results = d.deliver(credential, targets, lambda _r: None)
    finally:
        d.close()
    failed = [r for r in results if not r.ok]
    if failed:
        msg = scrub("; ".join(f"{r.target.key}: {r.error}" for r in failed), credential.secret_strings())
        if any(r.http_status in RETRYABLE_STATUSES for r in failed):
            raise TableauRetryableError(msg)
        raise TableauUpdateError(msg)
    return {"keys": item["keys"], "ok": True, "destination": dest.name, "connections": len(results)}


def summarize(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    ctx = _ctx(event)
    results = event.get("results") or []
    plan = event.get("plan") or {}
    ok_keys: list[str] = []
    failed: list[dict[str, Any]] = []
    for r in results:
        if r.get("ok"):
            ok_keys.extend(r.get("keys") or [])
        else:
            failed.append(r)
    failed_keys = [k for r in failed for k in (r.get("keys") or [])]
    total = len(ok_keys) + len(failed_keys)
    errors = sorted({str(r.get("error", "Error")) for r in failed})
    refresh = [] if failed_keys else list(plan.get("refresh_candidates") or [])
    head = f"secret {fingerprint(ctx['secret_arn'])} version {ctx['version_id']}"
    if failed_keys:
        subject = "tableau-rotator: partial delivery"
        message = (
            f"{head}: updated {len(ok_keys)} of {total} Tableau connection(s); {len(failed_keys)} failed "
            f"({', '.join(errors)}). Failed: {', '.join(failed_keys)}. "
            "Retry only these with: tableau-rotator sfn-start --retry-failed-from <execution-arn>"
        )
    else:
        subject = "tableau-rotator: delivered"
        message = f"{head}: updated {len(ok_keys)} of {total} Tableau connection(s)."
        if refresh:
            message += f" Starting {len(refresh)} extract refresh(es)."
    return {
        "total": total,
        "succeeded": len(ok_keys),
        "failed": len(failed_keys),
        "failed_keys": failed_keys,
        "errors": errors,
        "refresh_targets": refresh,
        "refresh_count": len(refresh),
        "subject": subject,
        "message": message,
    }


def _jobs_message(state: dict[str, Any]) -> str:
    base = state.get("summary_message", "")
    if state["failed"]:
        return f"{base} Extract refresh FAILED: {'; '.join(state['failures'])}".strip()
    return f"{base} {state['completed']} extract refresh job(s) succeeded.".strip()


def start_refresh(event: dict[str, Any], context: Any = None, *, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or load_settings()
    ctx = _ctx(event)
    sm = _client("secretsmanager", settings)
    by_dest: dict[str, list[dict[str, Any]]] = {}
    for t in event.get("targets") or []:
        by_dest.setdefault(t["destination"], []).append(t)
    jobs: list[dict[str, Any]] = []
    failures: list[str] = []
    for name, targets in by_dest.items():
        dest = settings.by_name(name)
        if dest.secret_id != ctx["secret_arn"]:
            raise ConfigError(f"destination '{name}' is not mapped to this secret")
        d = _connect(sm, dest)
        try:
            for t in targets:
                try:
                    job_id = d._c().refresh("datasource", t["content_id"])
                    jobs.append({"destination": name, "job_id": job_id, "name": t.get("name", "")})
                except TableauApiError as exc:
                    failures.append(f"could not start refresh for '{t.get('name')}': HTTP {exc.status}")
        finally:
            d.close()
    state = {
        "jobs": jobs,
        "failures": failures,
        "completed": 0,
        "polls": 0,
        "max_polls": int(event.get("max_polls") or settings.refresh_max_polls),
        "done": not jobs,
        "failed": len(failures),
        "summary_message": event.get("summary_message", ""),
    }
    state["message"] = _jobs_message(state)
    return state


def poll_refresh(event: dict[str, Any], context: Any = None, *, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or load_settings()
    ctx = _ctx(event)
    state = dict(event["refresh"])
    sm = _client("secretsmanager", settings)
    pending: list[dict[str, Any]] = []
    failures = list(state.get("failures") or [])
    completed = int(state.get("completed", 0))
    by_dest: dict[str, list[dict[str, Any]]] = {}
    for j in state.get("jobs") or []:
        by_dest.setdefault(j["destination"], []).append(j)
    for name, jobs in by_dest.items():
        dest = settings.by_name(name)
        if dest.secret_id != ctx["secret_arn"]:
            raise ConfigError(f"destination '{name}' is not mapped to this secret")
        d = _connect(sm, dest)
        try:
            for j in jobs:
                try:
                    job = d._c().get_job(j["job_id"])
                except TableauApiError as exc:
                    if exc.status in RETRYABLE_STATUSES:
                        pending.append(j)
                    else:
                        failures.append(f"could not read job for '{j['name']}': HTTP {exc.status}")
                    continue
                if job.get("completedAt"):
                    completed += 1
                    if str(job.get("finishCode")) != "0":
                        failures.append(f"refresh of '{j['name']}' finished with code {job.get('finishCode')}")
                else:
                    pending.append(j)
        finally:
            d.close()
    polls = int(state.get("polls", 0)) + 1
    if pending and polls >= int(state.get("max_polls", settings.refresh_max_polls)):
        failures.append(f"{len(pending)} refresh job(s) still running after {polls} polls")
        pending = []
    state.update(
        jobs=pending, failures=failures, completed=completed, polls=polls, done=not pending, failed=len(failures)
    )
    state["message"] = _jobs_message(state)
    return state


# --------------------------------------------------------------------------- entry points
def _wrap(fn: Any) -> Any:
    def handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
        return fn(event, context)

    handler.__name__ = f"{fn.__name__}_handler"
    return handler


start_handler = _wrap(start)
resolve_version_handler = _wrap(resolve_version)
load_targets_handler = _wrap(load_targets)
update_connection_handler = _wrap(update_connection)
summarize_handler = _wrap(summarize)
start_refresh_handler = _wrap(start_refresh)
poll_refresh_handler = _wrap(poll_refresh)

HANDLERS = {
    "start": start_handler,
    "resolve_version": resolve_version_handler,
    "load_targets": load_targets_handler,
    "update_connection": update_connection_handler,
    "summarize": summarize_handler,
    "start_refresh": start_refresh_handler,
    "poll_refresh": poll_refresh_handler,
}
