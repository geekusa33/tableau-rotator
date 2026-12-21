from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from tableau_rotator.config import find_duplicates, load_config, parse_config
from tableau_rotator.errors import ConfigError

from conftest import BASE_CONFIG

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "config.example.json"


def cfg(**changes):
    data = copy.deepcopy(BASE_CONFIG)
    for dotted, value in changes.items():
        node = data
        *parents, leaf = dotted.split("__")
        for p in parents:
            node = node[p]
        if value is ...:
            node.pop(leaf)
        else:
            node[leaf] = value
    return data


def test_example_config_is_valid() -> None:
    c = load_config(EXAMPLE)
    assert c.tableau.match.connection_type == "snowflake"


def test_base_parses(tmp_path) -> None:
    c = parse_config(cfg(), tmp_path / "x.json")
    assert c.state_dir == (tmp_path / ".tableau-rotator").resolve()
    assert len(c.secret_ref) == 16 and c.aws.secret_id not in c.secret_ref


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"tableau__server_url": "http://tab.example.com"}, "https"),
        ({"tableau__server_url": "https://tab.example.com/#/site/x"}, "server root"),
        ({"tableau__expected_site_id": "not-a-luid"}, "LUID"),
        ({"tableau__match__usernames": ["A", "a"]}, "duplicates"),
        ({"tableau__match__usernames": []}, "non-empty"),
        ({"tableau__site_content_url": ...}, "site_content_url"),
        ({"tableau__bogus": 1}, "unknown key"),
        ({"credential__type": "oauth"}, "credential.type"),
        ({"aws__timeout_seconds": 0}, "greater than 0"),
        ({"tableau__api_version": "3"}, "api_version"),
        (
            {
                "tableau__pins": [
                    {
                        "content_type": "datasource",
                        "content_id": "11111111-2222-4333-8444-555555555555",
                        "connection_id": "11111111-2222-4333-8444-555555555556",
                    }
                ]
                * 2
            },
            "more than once",
        ),
    ],
)
def test_rejects_bad_configs(tmp_path, changes, message) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(cfg(**changes), tmp_path / "x.json")


def test_invalid_json_reports_position(tmp_path) -> None:
    p = tmp_path / "bad.json"
    p.write_text('{"name": ')
    with pytest.raises(ConfigError, match="line 1"):
        load_config(p)


def test_duplicate_detection_across_files(tmp_path) -> None:
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text(json.dumps(cfg()))
    b.write_text(json.dumps(cfg(name="other")))
    problems = find_duplicates([load_config(a), load_config(b)])
    assert any("same AWS secret" in p for p in problems)
    assert any("same Tableau site and connection username" in p for p in problems)

    c = tmp_path / "c.json"
    c.write_text(
        json.dumps(
            cfg(
                name="third",
                aws__secret_id="arn:aws:secretsmanager:us-east-1:1:secret:other",
                tableau__match__usernames=["DIFFERENT"],
            )
        )
    )
    assert find_duplicates([load_config(a), load_config(c)]) == []
