from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

from tableau_rotator.cli import main

from conftest import BASE_CONFIG

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "config.example.json"


def write(tmp_path: Path, fname: str, **top) -> Path:
    data = copy.deepcopy(BASE_CONFIG)
    data.update(top)
    data["state_dir"] = str(tmp_path / "state")
    p = tmp_path / fname
    p.write_text(json.dumps(data))
    return p


def test_validate_ok(capsys) -> None:
    assert main(["validate", str(EXAMPLE)]) == 0
    assert "ok" in capsys.readouterr().out


def test_validate_flags_duplicates(tmp_path, capsys) -> None:
    a = write(tmp_path, "a.json")
    b = write(tmp_path, "b.json", name="b")
    assert main(["validate", str(a), str(b)]) == 2
    assert "same AWS secret" in capsys.readouterr().err


def test_bad_config_exit_code(tmp_path, capsys) -> None:
    p = tmp_path / "x.json"
    p.write_text("{}")
    assert main(["validate", str(p)]) == 2
    assert "error:" in capsys.readouterr().err


def test_status_empty_and_confirm_unknown(tmp_path, capsys) -> None:
    p = write(tmp_path, "a.json")
    assert main(["status", str(p)]) == 0
    assert "no operations" in capsys.readouterr().out
    assert main(["confirm", str(p), "--version-id", "nope", "--verified"]) == 4


def test_discover_without_pat_is_a_config_error(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.delenv("T_PAT_NAME", raising=False)
    p = write(tmp_path, "a.json")
    assert main(["discover", str(p)]) == 2
    assert "T_PAT_NAME" in capsys.readouterr().err


def test_demo_runs_as_module() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "tableau_rotator", "demo"], capture_output=True, text=True, timeout=60, check=False
    )
    assert proc.returncode == 0, proc.stderr
    assert "values found in journal: none" in proc.stdout
    assert "rotate_secret calls: 1" in proc.stdout


def test_experimental_keypair_warns(tmp_path, capsys) -> None:
    from tableau_rotator.cli import build_engine
    from tableau_rotator.config import load_config

    data = copy.deepcopy(BASE_CONFIG)
    data["credential"] = {"type": "snowflake_keypair", "experimental_keypair": True}
    data["tableau"]["api_version"] = "3.27"
    p = tmp_path / "kp.json"
    p.write_text(json.dumps(data))
    build_engine(load_config(p))
    assert "experimental key-pair mode" in capsys.readouterr().err
