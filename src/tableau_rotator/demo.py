"""Offline walkthrough: simulated Secrets Manager and Tableau, real rotation code."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

import requests

from tableau_rotator.aws import SecretsSource
from tableau_rotator.config import parse_config
from tableau_rotator.destinations.tableau import TableauClient, TableauDestination
from tableau_rotator.engine import Engine
from tableau_rotator.errors import PartialDeliveryError
from tableau_rotator.fakes import FakeSecretsManager, FakeTableau
from tableau_rotator.journal import Journal

SERVER = "https://tableau.demo.invalid"
SITE_ID = "0b5a3f8e-1111-4c2d-9e7f-000000000001"
SECRET_ID = "arn:aws:secretsmanager:us-east-1:000000000000:secret:demo/snowflake/svc_tableau-AbCdEf"
SNOWFLAKE = "demo-account.snowflakecomputing.com"
DEMO_USER = "SVC_TABLEAU"
DEMO_PASSWORD = "demo-initial-password-0001"


def _conn(cid: str, user: str = DEMO_USER, server: str = SNOWFLAKE, ctype: str = "snowflake") -> dict:
    return {
        "id": cid,
        "type": ctype,
        "serverAddress": server,
        "serverPort": "443",
        "userName": user,
        "authenticationType": "auth-user-pass",
        "embedPassword": True,
    }


def _content() -> tuple[list[dict], list[dict]]:
    datasources = [
        {
            "id": "d0000000-0000-4000-8000-000000000001",
            "name": "Sales (extract)",
            "hasExtracts": True,
            "project": {"name": "Finance"},
            "connections": [_conn("c0000000-0000-4000-8000-000000000001")],
        },
        {
            "id": "d0000000-0000-4000-8000-000000000002",
            "name": "Inventory (live)",
            "hasExtracts": False,
            "project": {"name": "Ops"},
            "connections": [_conn("c0000000-0000-4000-8000-000000000002")],
        },
        {
            "id": "d0000000-0000-4000-8000-000000000003",
            "name": "Marketing (other user)",
            "hasExtracts": True,
            "project": {"name": "Marketing"},
            "connections": [_conn("c0000000-0000-4000-8000-000000000003", user="SVC_MARKETING")],
        },
    ]
    workbooks = [
        {
            "id": "a0000000-0000-4000-8000-000000000001",
            "name": "Exec Dashboard",
            "project": {"name": "Finance"},
            "connections": [
                _conn("c0000000-0000-4000-8000-000000000004"),
                _conn("c0000000-0000-4000-8000-000000000005", server="", ctype="sqlproxy"),
            ],
        },
    ]
    return datasources, workbooks


def run_demo(keep: bool = False) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="tableau-rotator-demo-"))
    say = print
    try:
        cfg_data = {
            "name": "demo",
            "state_dir": str(tmp / "state"),
            "aws": {"secret_id": SECRET_ID, "region": "us-east-1", "timeout_seconds": 30, "poll_interval_seconds": 1},
            "credential": {"type": "password", "password_key": "password", "username_key": "username"},
            "tableau": {
                "server_url": SERVER,
                "site_content_url": "demo",
                "expected_site_id": SITE_ID,
                "api_version": "3.22",
                "auth": {"pat_name_env": "DEMO_PAT_NAME", "pat_secret_env": "DEMO_PAT_SECRET"},
                "match": {"connection_type": "snowflake", "server_address": SNOWFLAKE, "usernames": [DEMO_USER]},
                "expected_connection_count": 3,
                "verify": {"refresh_extracts": True, "timeout_seconds": 30, "poll_interval_seconds": 1},
            },
        }
        cfg_path = tmp / "demo.json"
        cfg_path.write_text(json.dumps(cfg_data, indent=2))
        cfg = parse_config(cfg_data, cfg_path)

        sm = FakeSecretsManager(SECRET_ID, {"username": DEMO_USER, "password": DEMO_PASSWORD}, polls_until_current=2)
        ds, wb = _content()
        fake = FakeTableau(
            site_id=SITE_ID,
            site_content_url="demo",
            pat_name="demo-pat",
            pat_secret="demo-pat-secret",
            datasources=ds,
            workbooks=wb,
        )

        def client_factory() -> TableauClient:
            session = requests.Session()
            session.mount(SERVER, fake)
            return TableauClient(SERVER, cfg.tableau.api_version, session=session, sleep=lambda s: None)

        env = {"DEMO_PAT_NAME": "demo-pat", "DEMO_PAT_SECRET": "demo-pat-secret"}
        dest = TableauDestination(cfg.tableau, env=env, client_factory=client_factory, sleep=lambda s: None)
        engine = Engine(cfg, SecretsSource(cfg.aws, client=sm, sleep=lambda s: None), dest, out=say)

        say("== 1. discover (read-only; the secret value is not read)")
        for t in engine.discover():
            say(f"   {t.content_type:<10} {t.project_name}/{t.content_name}")
        say("   (the SVC_MARKETING connection and the workbook's link to a published source are ignored)")

        say("\n== 2. rotate (dry run)")
        engine.rotate(apply=False)

        say("\n== 3. rotate --apply, with Tableau rejecting one update")
        fake.fail_connections["c0000000-0000-4000-8000-000000000004"] = 403
        version = None
        try:
            engine.rotate(apply=True)
        except PartialDeliveryError as exc:
            say(f"   stopped as designed: {exc}")
            version = Journal(cfg.state_dir, cfg.secret_ref).open_operations()[-1].version_id

        say("\n== 4. a second rotation is refused while that one is open")
        try:
            engine.rotate(apply=True)
        except Exception as exc:
            say(f"   refused: {type(exc).__name__}")

        say("\n== 5. fix the permission, then sync the same version (no new rotation)")
        fake.fail_connections.clear()
        assert version is not None
        result = engine.sync(version, apply=True)
        say(f"   final state: {result.state}")

        say("\n== 6. status")
        for op in Journal(cfg.state_dir, cfg.secret_ref).operations():
            say(f"   {op.version_id}  {op.state}  done={len(op.done_targets)}")

        say("\n== 7. after checking the live dashboards, close the operation")
        say(f"   {engine.confirm(version, verified=True, abandoned=False)}")

        say("\n== 8. what the journal stores")
        journal_text = Journal(cfg.state_dir, cfg.secret_ref).path.read_text()
        new_pw = json.loads(sm.values[version])["password"]
        leaked = [
            name
            for name, value in (
                ("old password", DEMO_PASSWORD),
                ("new password", new_pw),
                ("username", DEMO_USER),
                ("secret ARN", SECRET_ID),
                ("PAT secret", "demo-pat-secret"),
            )
            if value in journal_text
        ]
        say("   " + journal_text.splitlines()[0][:160] + " ...")
        say(f"   {len(journal_text.splitlines())} records; values found in journal: {leaked or 'none'}")
        rotations = sm.calls.count("rotate_secret")
        say(f"\nSecrets Manager rotate_secret calls: {rotations} (the retry did not rotate again)")
        return 0 if not leaked and rotations == 1 else 1
    finally:
        if keep:
            say(f"\nstate kept in {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
