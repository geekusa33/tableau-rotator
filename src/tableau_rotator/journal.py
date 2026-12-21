"""Append-only local record of rotation operations.

One JSON object per line. Records carry AWS version ids (needed to resume),
timestamps, counts, error codes and short SHA-256 fingerprints of identifiers.
They never carry secret values, usernames, secret ARNs/names or Tableau
content ids in clear.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# State names, in the order an operation normally moves through them.
ROTATION_PENDING = "rotation_pending"
ROTATED = "rotated"
DELIVERY_INCOMPLETE = "delivery_incomplete"
DELIVERED = "delivered"
VERIFIED = "verified"
REJECTED_UNCHANGED = "rejected_unchanged"
ROTATION_FAILED = "rotation_failed"
ABANDONED = "abandoned"

OPEN_STATES = {ROTATION_PENDING, ROTATED, DELIVERY_INCOMPLETE, DELIVERED}

_EVENT_TO_STATE = {
    "rotation_requested": ROTATION_PENDING,
    "rotation_timeout": ROTATION_PENDING,
    "rotation_failed": ROTATION_FAILED,
    "rotation_current": ROTATED,
    "unchanged_value": REJECTED_UNCHANGED,
    "delivery_incomplete": DELIVERY_INCOMPLETE,
    "delivered": DELIVERED,
    "verified": VERIFIED,
    "confirmed": VERIFIED,
    "abandoned": ABANDONED,
}

# Keys allowed in an event's data. Anything else is dropped before writing.
_ALLOWED_DATA_KEYS = {
    "target",
    "targets_total",
    "targets_done",
    "targets_failed",
    "error",
    "http_status",
    "tableau_code",
    "jobs",
    "reason",
    "previous_version_id",
    "mode",
    "note",
}


@dataclass
class Operation:
    version_id: str
    state: str = ROTATION_PENDING
    started_at: str = ""
    updated_at: str = ""
    config: str = ""
    config_name: str = ""
    destination_ref: str = ""
    credential_type: str = ""
    done_targets: set[str] = field(default_factory=set)
    failed_targets: dict[str, str] = field(default_factory=dict)
    last_error: str | None = None

    @property
    def is_open(self) -> bool:
        return self.state in OPEN_STATES


class Journal:
    def __init__(self, state_dir: Path, secret_ref: str) -> None:
        self.path = state_dir / "journal" / f"{secret_ref}.jsonl"

    def append(
        self,
        event: str,
        version_id: str,
        *,
        config: str,
        config_name: str,
        destination_ref: str,
        credential_type: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        clean = {k: v for k, v in (data or {}).items() if k in _ALLOWED_DATA_KEYS}
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "event": event,
            "version_id": version_id,
            "config": config,
            "config_name": config_name,
            "destination": destination_ref,
            "credential_type": credential_type,
            "data": clean,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        line = json.dumps(record, sort_keys=True) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)

    def records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        with self.path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    # A torn final line from a crash; skip it rather than refuse to run.
                    continue
        return out

    def operations(self) -> list[Operation]:
        ops: dict[str, Operation] = {}
        for r in self.records():
            vid = r.get("version_id", "")
            op = ops.get(vid)
            if op is None:
                op = Operation(
                    version_id=vid,
                    started_at=r["ts"],
                    config=r.get("config", ""),
                    config_name=r.get("config_name", ""),
                    destination_ref=r.get("destination", ""),
                    credential_type=r.get("credential_type", ""),
                )
                ops[vid] = op
            op.updated_at = r["ts"]
            ev = r.get("event")
            data = r.get("data", {})
            if ev == "target_updated":
                op.done_targets.add(data.get("target", ""))
                op.failed_targets.pop(data.get("target", ""), None)
            elif ev == "target_failed":
                op.failed_targets[data.get("target", "")] = data.get("error", "error")
            if ev in _EVENT_TO_STATE:
                op.state = _EVENT_TO_STATE[ev]
            if data.get("error"):
                op.last_error = data["error"]
        return list(ops.values())

    def get(self, version_id: str) -> Operation | None:
        for op in self.operations():
            if op.version_id == version_id:
                return op
        return None

    def open_operations(self) -> list[Operation]:
        return [op for op in self.operations() if op.is_open]
