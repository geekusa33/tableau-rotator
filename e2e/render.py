"""Render the Terraform templates (ASL, event pattern) the same way Terraform's templatefile() does here."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
ASL_TEMPLATE = ROOT / "statemachine" / "rotation_sync.asl.json.tftpl"
PATTERN_TEMPLATE = ROOT / "statemachine" / "rotation_event_pattern.json.tftpl"


def render(path: Path, values: dict[str, Any]) -> str:
    text = path.read_text(encoding="utf-8")

    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        if key not in values:
            raise KeyError(f"{path.name}: no value for ${{{key}}}")
        return str(values[key])

    out = re.sub(r"\$\{([a-z_]+)\}", sub, text)
    json.loads(out)  # must be valid JSON once rendered
    return out


def render_asl(function_arns: dict[str, str], topic_arn: str, **overrides: Any) -> str:
    values: dict[str, Any] = {f"{k}_arn": v for k, v in function_arns.items()}
    values.update(
        topic_arn=topic_arn,
        retry_interval_seconds=2,
        retry_max_attempts=3,
        max_concurrency=4,
        refresh_poll_seconds=30,
        refresh_max_polls=120,
    )
    values.update(overrides)
    return render(ASL_TEMPLATE, values)


def render_pattern(secret_arns: list[str]) -> str:
    return render(PATTERN_TEMPLATE, {"secret_arns_json": json.dumps(secret_arns)})
