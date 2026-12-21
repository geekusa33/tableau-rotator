from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import requests

from tableau_rotator.aws import SecretsSource
from tableau_rotator.config import parse_config
from tableau_rotator.destinations.tableau import TableauClient, TableauDestination
from tableau_rotator.engine import Engine
from tableau_rotator.fakes import FakeSecretsManager, FakeTableau

SERVER = "https://tableau.test.invalid"
SITE_ID = "11111111-2222-4333-8444-555555555555"
OTHER_SITE_ID = "99999999-2222-4333-8444-555555555555"
SECRET_ID = "arn:aws:secretsmanager:us-east-1:123456789012:secret:test/svc-Ab12Cd"
SNOWFLAKE = "acct.snowflakecomputing.com"
USER = "SVC_TABLEAU_TEST"
OLD_PASSWORD = "old-Password-value-123"
PAT_SECRET = "pat-secret-value-xyz"

DS1 = "d1111111-0000-4000-8000-000000000001"
DS2 = "d1111111-0000-4000-8000-000000000002"
WB1 = "a1111111-0000-4000-8000-000000000001"
C1 = "c1111111-0000-4000-8000-000000000001"
C2 = "c1111111-0000-4000-8000-000000000002"
C3 = "c1111111-0000-4000-8000-000000000003"
C4 = "c1111111-0000-4000-8000-000000000004"


def conn(cid: str, user: str = USER, server: str = SNOWFLAKE, ctype: str = "snowflake") -> dict[str, Any]:
    return {"id": cid, "type": ctype, "serverAddress": server, "userName": user, "authenticationType": "auth-user-pass"}


BASE_CONFIG: dict[str, Any] = {
    "name": "test",
    "aws": {"secret_id": SECRET_ID, "region": "us-east-1", "timeout_seconds": 5, "poll_interval_seconds": 1},
    "credential": {"type": "password"},
    "tableau": {
        "server_url": SERVER,
        "site_content_url": "test",
        "expected_site_id": SITE_ID,
        "auth": {"pat_name_env": "T_PAT_NAME", "pat_secret_env": "T_PAT_SECRET"},
        "match": {"connection_type": "snowflake", "server_address": SNOWFLAKE, "usernames": [USER]},
        "verify": {"timeout_seconds": 5, "poll_interval_seconds": 1},
    },
}


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


class Harness:
    def __init__(
        self,
        tmp_path: Path,
        cfg_overrides: dict[str, Any] | None = None,
        *,
        behavior: str = "ok",
        site_id: str = SITE_ID,
        initial: dict[str, Any] | None = None,
    ) -> None:
        data = copy.deepcopy(BASE_CONFIG)
        data["state_dir"] = str(tmp_path / "state")
        for dotted, value in (cfg_overrides or {}).items():
            node = data
            *parents, leaf = dotted.split(".")
            for p in parents:
                node = node.setdefault(p, {})
            node[leaf] = value
        self.cfg_path = tmp_path / "cfg.json"
        self.cfg_path.write_text(json.dumps(data))
        self.cfg = parse_config(data, self.cfg_path)
        self.clock = FakeClock()
        self.sm = FakeSecretsManager(
            SECRET_ID, initial or {"username": USER, "password": OLD_PASSWORD}, behavior=behavior, polls_until_current=2
        )
        self.tableau = FakeTableau(
            site_id=site_id,
            site_content_url="test",
            pat_name="pat",
            pat_secret=PAT_SECRET,
            datasources=[
                {
                    "id": DS1,
                    "name": "Extract DS",
                    "hasExtracts": True,
                    "project": {"name": "P"},
                    "connections": [conn(C1)],
                },
                {
                    "id": DS2,
                    "name": "Live DS",
                    "hasExtracts": False,
                    "project": {"name": "P"},
                    "connections": [conn(C2), conn(C3, user="SOMEONE_ELSE")],
                },
            ],
            workbooks=[
                {
                    "id": WB1,
                    "name": "WB",
                    "project": {"name": "P"},
                    "connections": [
                        conn(C4),
                        conn("c1111111-0000-4000-8000-0000000000ff", ctype="sqlproxy", server=""),
                    ],
                }
            ],
        )
        self.output: list[str] = []

    def destination(self) -> TableauDestination:
        def factory() -> TableauClient:
            s = requests.Session()
            s.mount(SERVER, self.tableau)
            return TableauClient(SERVER, self.cfg.tableau.api_version, session=s, sleep=self.clock.sleep)

        return TableauDestination(
            self.cfg.tableau,
            credential_type=self.cfg.credential.type,
            env={"T_PAT_NAME": "pat", "T_PAT_SECRET": PAT_SECRET},
            client_factory=factory,
            keypair_field=self.cfg.credential.keypair_field,
            sleep=self.clock.sleep,
            clock=self.clock,
        )

    def engine(self) -> Engine:
        source = SecretsSource(self.cfg.aws, client=self.sm, sleep=self.clock.sleep, clock=self.clock)
        return Engine(self.cfg, source, self.destination(), out=self.output.append)

    def password_of(self, version_id: str) -> str:
        return json.loads(self.sm.values[version_id])["password"]


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    return Harness(tmp_path)
