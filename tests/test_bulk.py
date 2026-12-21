"""update_mode 'bulk': Update Data Source Connections / Update Workbook Connections (API 3.27+)."""

from __future__ import annotations

import pytest

from tableau_rotator import journal as states
from tableau_rotator.errors import ConfigError, PartialDeliveryError
from tableau_rotator.journal import Journal

from conftest import C1, C2, C3, C4, DS1, DS2, SITE_ID, USER, WB1, Harness


def bulk_harness(tmp_path) -> Harness:
    h = Harness(tmp_path, {"tableau.update_mode": "bulk", "tableau.api_version": "3.27"})
    # Make both connections in DS2 match so one request covers two connection ids.
    h.tableau.content["datasources"][1]["connections"][1]["userName"] = USER
    return h


def puts(h: Harness) -> list[str]:
    return [r for r in h.tableau.requests_seen if r.startswith("PUT")]


def test_bulk_requires_api_327(tmp_path) -> None:
    with pytest.raises(ConfigError, match=r"3\.27"):
        Harness(tmp_path, {"tableau.update_mode": "bulk"})


def test_bulk_sends_one_request_per_item_on_documented_paths(tmp_path) -> None:
    h = bulk_harness(tmp_path)
    result = h.engine().rotate(apply=True)
    assert result.state == states.DELIVERED
    assert sorted(puts(h)) == sorted(
        [
            f"PUT sites/{SITE_ID}/datasources/{DS1}/connections/",
            f"PUT sites/{SITE_ID}/datasources/{DS2}/connections/",
            f"PUT sites/{SITE_ID}/workbooks/{WB1}/connections",
        ]
    )
    assert {c for _, c, _ in h.tableau.updates} == {C1, C2, C3, C4}
    op = Journal(h.cfg.state_dir, h.cfg.secret_ref).get(result.version_id)
    assert len(op.done_targets) == 4


def test_bulk_partial_failure_marks_whole_item_and_sync_retries_it(tmp_path) -> None:
    h = bulk_harness(tmp_path)
    h.tableau.fail_connections[C3] = 403  # rejects the DS2 request, which also carries C2
    with pytest.raises(PartialDeliveryError, match="2 of 4"):
        h.engine().rotate(apply=True)
    op = Journal(h.cfg.state_dir, h.cfg.secret_ref).open_operations()[0]
    assert len(op.done_targets) == 2 and len(op.failed_targets) == 2

    h.tableau.fail_connections.clear()
    h.tableau.requests_seen.clear()
    h.engine().sync(op.version_id, apply=True)
    assert puts(h) == [f"PUT sites/{SITE_ID}/datasources/{DS2}/connections/"]
    assert h.sm.calls.count("rotate_secret") == 1
