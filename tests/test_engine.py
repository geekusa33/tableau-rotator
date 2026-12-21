from __future__ import annotations

import json
import subprocess
import sys
import textwrap

import pytest

from tableau_rotator import journal as states
from tableau_rotator.errors import (
    DestinationError,
    LockHeldError,
    PartialDeliveryError,
    RotationError,
    RotationTimeoutError,
    StaleVersionError,
    UnchangedValueError,
    UnsafeStateError,
    WrongDestinationError,
)
from tableau_rotator.journal import Journal
from tableau_rotator.lock import FileLock

from conftest import (
    C1,
    C2,
    C3,
    C4,
    DS1,
    DS2,
    OLD_PASSWORD,
    OTHER_SITE_ID,
    PAT_SECRET,
    SECRET_ID,
    USER,
    WB1,
    Harness,
)


def journal_of(h: Harness) -> Journal:
    return Journal(h.cfg.state_dir, h.cfg.secret_ref)


def test_happy_path_updates_every_matching_connection(harness: Harness) -> None:
    result = harness.engine().rotate(apply=True)

    assert result.state == states.DELIVERED
    new_pw = harness.password_of(result.version_id)
    assert new_pw != OLD_PASSWORD
    updated = {conn_id: fields for _, conn_id, fields in harness.tableau.updates}
    assert set(updated) == {C1, C2, C4}  # C3 has another user; the sqlproxy link is skipped
    assert C3 not in updated
    for fields in updated.values():
        assert fields == {"password": new_pw, "embedPassword": "true", "userName": USER}
    assert harness.sm.calls.count("rotate_secret") == 1
    op = journal_of(harness).get(result.version_id)
    assert op.state == states.DELIVERED and len(op.done_targets) == 3


def test_dry_run_writes_nothing(harness: Harness) -> None:
    result = harness.engine().rotate(apply=False)
    assert result.state == "dry_run" and len(result.targets) == 3
    assert "rotate_secret" not in harness.sm.calls
    assert "get_secret_value" not in harness.sm.calls  # dry run never reads the value
    assert harness.tableau.updates == []
    assert journal_of(harness).records() == []


def test_discover_never_reads_secret(harness: Harness) -> None:
    targets = harness.engine().discover()
    assert {t.connection_id for t in targets} == {C1, C2, C4}
    assert harness.sm.calls == []


def test_timeout_leaves_tableau_untouched_and_blocks_next_rotation(tmp_path) -> None:
    h = Harness(tmp_path, behavior="never")
    with pytest.raises(RotationTimeoutError) as exc:
        h.engine().rotate(apply=True)
    assert "sync cfg.json --version-id" in str(exc.value)
    assert h.tableau.updates == []
    op = journal_of(h).open_operations()[0]
    assert op.state == states.ROTATION_PENDING
    with pytest.raises(UnsafeStateError):
        h.engine().rotate(apply=True)
    assert h.sm.calls.count("rotate_secret") == 1


def test_sync_after_timeout_delivers_once_version_is_current(tmp_path) -> None:
    h = Harness(tmp_path, behavior="never")
    with pytest.raises(RotationTimeoutError):
        h.engine().rotate(apply=True)
    version = journal_of(h).open_operations()[0].version_id
    # The rotation function eventually finishes.
    h.sm.behavior = "ok"
    h.sm.polls_until_current = 0
    h.sm.describe_secret(SecretId=SECRET_ID)
    result = h.engine().sync(version, apply=True)
    assert result.state == states.DELIVERED
    assert {c for _, c, _ in h.tableau.updates} == {C1, C2, C4}
    assert h.sm.calls.count("rotate_secret") == 1


def test_superseded_version_is_not_delivered(tmp_path) -> None:
    h = Harness(tmp_path, behavior="superseded")
    with pytest.raises(StaleVersionError):
        h.engine().rotate(apply=True)
    assert h.tableau.updates == []
    assert journal_of(h).open_operations() == []


def test_sync_refuses_stale_version(harness: Harness) -> None:
    first = harness.engine().rotate(apply=True).version_id
    harness.engine().confirm(first, verified=True, abandoned=False)
    second = harness.engine().rotate(apply=True).version_id
    assert first != second
    harness.tableau.updates.clear()
    with pytest.raises(StaleVersionError):
        harness.engine().sync(first, apply=True, force_all=True)
    assert harness.tableau.updates == []


def test_unchanged_value_is_refused(tmp_path) -> None:
    h = Harness(tmp_path, behavior="same_value")
    with pytest.raises(UnchangedValueError):
        h.engine().rotate(apply=True)
    assert h.tableau.updates == []
    assert journal_of(h).operations()[0].state == states.REJECTED_UNCHANGED


def test_partial_update_recovery_only_retries_failures(harness: Harness) -> None:
    harness.tableau.fail_connections[C4] = 403
    with pytest.raises(PartialDeliveryError) as exc:
        harness.engine().rotate(apply=True)
    assert "do not rotate again" in str(exc.value)
    op = journal_of(harness).open_operations()[0]
    assert op.state == states.DELIVERY_INCOMPLETE
    assert len(op.done_targets) == 2 and len(op.failed_targets) == 1

    harness.tableau.fail_connections.clear()
    harness.tableau.updates.clear()
    result = harness.engine().sync(op.version_id, apply=True)
    assert result.state == states.DELIVERED
    assert [c for _, c, _ in harness.tableau.updates] == [C4]
    assert harness.sm.calls.count("rotate_secret") == 1
    assert harness.tableau.updates[0][2]["password"] == harness.password_of(op.version_id)


def test_sync_dry_run_lists_remaining(harness: Harness) -> None:
    harness.tableau.fail_connections[C2] = 500
    with pytest.raises(PartialDeliveryError):
        harness.engine().rotate(apply=True)
    version = journal_of(harness).open_operations()[0].version_id
    harness.tableau.updates.clear()
    result = harness.engine().sync(version, apply=False)
    assert result.state == "dry_run"
    assert harness.tableau.updates == []
    assert any("would update 1 of 3" in line for line in harness.output)


def test_wrong_site_is_refused_before_rotation(tmp_path) -> None:
    h = Harness(tmp_path, site_id=OTHER_SITE_ID)
    with pytest.raises(WrongDestinationError):
        h.engine().rotate(apply=True)
    assert h.sm.calls == []
    assert h.tableau.updates == []


def test_apply_requires_expected_site_id(tmp_path) -> None:
    h = Harness(tmp_path, {"tableau.expected_site_id": None})
    with pytest.raises(Exception, match="expected_site_id is required"):
        h.engine().rotate(apply=True)
    assert h.sm.calls == []


def test_sync_refuses_operation_from_another_site(tmp_path) -> None:
    h = Harness(tmp_path)
    h.tableau.fail_connections[C1] = 403
    with pytest.raises(PartialDeliveryError):
        h.engine().rotate(apply=True)
    version = journal_of(h).open_operations()[0].version_id
    # Same journal (same secret), but the config now points at a different site.
    h2 = Harness(tmp_path, {"tableau.expected_site_id": OTHER_SITE_ID}, site_id=OTHER_SITE_ID)
    h2.sm = h.sm
    with pytest.raises(WrongDestinationError):
        h2.engine().sync(version, apply=True)
    assert h2.tableau.updates == []


def test_expected_count_mismatch_stops_before_rotation(tmp_path) -> None:
    h = Harness(tmp_path, {"tableau.expected_connection_count": 5})
    with pytest.raises(DestinationError, match="expected_connection_count"):
        h.engine().rotate(apply=True)
    assert "rotate_secret" not in h.sm.calls


def test_no_matching_connections_stops_before_rotation(tmp_path) -> None:
    h = Harness(
        tmp_path,
        {"tableau.match": {"connection_type": "snowflake", "server_address": "x.invalid", "usernames": [USER]}},
    )
    with pytest.raises(RotationError, match="no matching"):
        h.engine().rotate(apply=True)
    assert "rotate_secret" not in h.sm.calls


def test_rotation_not_configured_is_refused(tmp_path) -> None:
    h = Harness(tmp_path)
    h.sm.rotation_enabled = False
    with pytest.raises(RotationError, match="no rotation configured"):
        h.engine().rotate(apply=True)
    assert "rotate_secret" not in h.sm.calls


def test_pins_restrict_targets_and_detect_drift(tmp_path) -> None:
    pins = [{"content_type": "datasource", "content_id": DS1, "connection_id": C1}]
    h = Harness(tmp_path, {"tableau.pins": pins})
    result = h.engine().rotate(apply=True)
    assert [c for _, c, _ in h.tableau.updates] == [C1]
    h.engine().confirm(result.version_id, verified=True, abandoned=False)

    h.tableau.content["datasources"][0]["connections"][0]["userName"] = "CHANGED"
    with pytest.raises(WrongDestinationError, match="no longer matches"):
        h.engine().rotate(apply=True)


def test_verification_runs_refresh_and_reports(tmp_path) -> None:
    h = Harness(tmp_path, {"tableau.content_types": ["datasource"], "tableau.project_names": ["P"]})
    h.tableau.content["datasources"] = h.tableau.content["datasources"][:1]  # only the extract source
    result = h.engine().rotate(apply=True, verify=True)
    assert result.state == states.VERIFIED
    assert result.verification.checked == 1
    assert any(r.startswith("POST") and r.endswith(f"datasources/{DS1}/refresh") for r in h.tableau.requests_seen)
    assert journal_of(h).open_operations() == []


def test_failed_refresh_leaves_operation_open(tmp_path) -> None:
    h = Harness(tmp_path, {"tableau.content_types": ["datasource"]})
    h.tableau.content["datasources"] = h.tableau.content["datasources"][:1]
    h.tableau.job_finish_code = "1"
    result = h.engine().rotate(apply=True, verify=True)
    assert result.state == states.DELIVERED
    assert not result.verification.ok
    assert journal_of(h).open_operations()[0].state == states.DELIVERED


def test_confirm_and_abandon_rules(harness: Harness) -> None:
    version = harness.engine().rotate(apply=True).version_id
    with pytest.raises(UnsafeStateError):
        harness.engine().confirm(version, verified=True, abandoned=True)
    assert harness.engine().confirm(version, verified=True, abandoned=False) == states.VERIFIED
    with pytest.raises(UnsafeStateError):
        harness.engine().confirm(version, verified=False, abandoned=True)
    # A closed operation no longer blocks the next rotation.
    assert harness.engine().rotate(apply=True).version_id != version


def test_abandon_unblocks_after_failed_rotation(tmp_path) -> None:
    h = Harness(tmp_path, behavior="never")
    with pytest.raises(RotationTimeoutError):
        h.engine().rotate(apply=True)
    version = journal_of(h).open_operations()[0].version_id
    assert h.engine().confirm(version, verified=False, abandoned=True) == states.ABANDONED
    assert journal_of(h).open_operations() == []


def test_lock_blocks_concurrent_run_in_same_process(harness: Harness) -> None:
    engine = harness.engine()
    with FileLock(engine.lock.path), pytest.raises(LockHeldError):
        harness.engine().rotate(apply=True)
    assert harness.sm.calls == []


def test_lock_blocks_concurrent_run_from_another_process(harness: Harness, tmp_path) -> None:
    lock_path = harness.engine().lock.path
    ready = tmp_path / "ready"
    script = textwrap.dedent(f"""
        import time, pathlib
        from tableau_rotator.lock import FileLock
        with FileLock(pathlib.Path({str(lock_path)!r})):
            pathlib.Path({str(ready)!r}).write_text("1")
            time.sleep(30)
    """)
    proc = subprocess.Popen([sys.executable, "-c", script])
    try:
        for _ in range(200):
            if ready.exists():
                break
            import time

            time.sleep(0.05)
        assert ready.exists(), "child never took the lock"
        with pytest.raises(LockHeldError):
            harness.engine().rotate(apply=True)
        assert harness.sm.calls == []
    finally:
        proc.kill()
        proc.wait()
    # Lock is released when the holder dies.
    with FileLock(lock_path):
        pass


def test_journal_contains_no_secrets_or_clear_identifiers(harness: Harness) -> None:
    harness.tableau.fail_connections[C4] = 403
    with pytest.raises(PartialDeliveryError):
        harness.engine().rotate(apply=True)
    version = journal_of(harness).open_operations()[0].version_id
    harness.tableau.fail_connections.clear()
    harness.engine().sync(version, apply=True)
    harness.engine().confirm(version, verified=True, abandoned=False, note="checked dashboards")

    text = journal_of(harness).path.read_text()
    forbidden = [
        OLD_PASSWORD,
        harness.password_of(version),
        USER,
        USER.lower(),
        SECRET_ID,
        SECRET_ID.split(":")[-1],
        PAT_SECRET,
        DS1,
        DS2,
        WB1,
        C1,
        C2,
        C4,
        "snowflakecomputing",
    ]
    for value in forbidden:
        assert value not in text, value
    for line in text.splitlines():
        rec = json.loads(line)
        assert set(rec) == {
            "ts",
            "event",
            "version_id",
            "config",
            "config_name",
            "destination",
            "credential_type",
            "data",
        }
    assert oct(journal_of(harness).path.stat().st_mode & 0o777) == "0o600"


def test_output_never_contains_new_password(harness: Harness) -> None:
    harness.tableau.fail_connections[C1] = 403
    with pytest.raises(PartialDeliveryError):
        harness.engine().rotate(apply=True)
    version = journal_of(harness).open_operations()[0].version_id
    joined = "\n".join(harness.output)
    assert harness.password_of(version) not in joined
    assert OLD_PASSWORD not in joined


def test_interrupted_rotate_call_keeps_operation_open(tmp_path) -> None:
    h = Harness(tmp_path)
    real_rotate = h.sm.rotate_secret

    def flaky_rotate(**kwargs):
        real_rotate(**kwargs)  # AWS accepted the request...
        raise ConnectionError("connection reset")  # ...but the response was lost

    h.sm.rotate_secret = flaky_rotate
    with pytest.raises(RotationError, match="may exist"):
        h.engine().rotate(apply=True)
    op = journal_of(h).open_operations()[0]
    assert op.state == states.ROTATION_PENDING
    assert h.tableau.updates == []
    # Once the version is current, sync finishes the job without a second rotation.
    h.sm.describe_secret(SecretId=SECRET_ID)
    h.sm.describe_secret(SecretId=SECRET_ID)
    result = h.engine().sync(op.version_id, apply=True)
    assert result.state == states.DELIVERED
    assert h.password_of(op.version_id) != OLD_PASSWORD


def test_rejected_rotate_call_closes_operation(tmp_path) -> None:
    h = Harness(tmp_path)

    def denied(**kwargs):
        from tableau_rotator.fakes import FakeClientError

        raise FakeClientError("AccessDeniedException", "no")

    h.sm.rotate_secret = denied
    with pytest.raises(RotationError, match="AccessDeniedException"):
        h.engine().rotate(apply=True)
    assert journal_of(h).open_operations() == []
    assert journal_of(h).operations()[0].state == states.ROTATION_FAILED
