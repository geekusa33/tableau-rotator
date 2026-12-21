"""Apply the Terraform to a moto server (no Docker), check what it created, then destroy it.

This proves the Terraform plans and applies against an AWS API emulator and that the deployed state machine
definition and EventBridge pattern are the ones the end-to-end test runs. moto stores Lambda functions but
cannot run them without Docker, so execution is covered by ``e2e.run_local`` (Step Functions Local) and
``e2e.run_localstack`` (LocalStack).

Usage: ``python -m e2e.terraform_moto_check`` (needs terraform on PATH and build/lambda.zip).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import boto3
from moto.server import ThreadedMotoServer

from e2e.run_local import REGION, free_port
from tools.fake_tableau import server as fake

ROOT = Path(__file__).resolve().parent.parent
TF_DIR = ROOT / "infra" / "terraform"


def tf(args: list[str], env: dict[str, str], cwd: Path) -> str:
    terraform = shutil.which("terraform", path=env.get("PATH"))
    if not terraform:
        sys.exit("terraform not found on PATH")
    proc = subprocess.run([terraform, *args], cwd=str(cwd), env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        print(proc.stdout[-4000:], proc.stderr[-4000:])
        raise SystemExit(f"terraform {args[0]} failed")
    return proc.stdout


def _patch_moto_validate() -> None:
    """moto lacks ValidateStateMachineDefinition and ListStateMachineVersions, which the AWS provider calls.
    Stub both here: the definition's validity is covered by Step Functions Local in e2e.run_local."""
    from moto.stepfunctions.responses import StepFunctionResponse

    def validate_state_machine_definition(self: object) -> str:
        return json.dumps({"result": "OK", "diagnostics": []})

    def list_state_machine_versions(self: object) -> str:
        return json.dumps({"stateMachineVersions": []})

    StepFunctionResponse.validate_state_machine_definition = validate_state_machine_definition  # type: ignore[attr-defined]
    StepFunctionResponse.list_state_machine_versions = list_state_machine_versions  # type: ignore[attr-defined]


def main() -> int:
    _patch_moto_validate()
    if not (ROOT / "build" / "lambda.zip").exists():
        sys.exit("build/lambda.zip missing: run `make lambda-package` first")
    port = free_port()
    moto = ThreadedMotoServer(ip_address="127.0.0.1", port=port)
    moto.start()
    url = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env.update(
        AWS_ACCESS_KEY_ID="testing",
        AWS_SECRET_ACCESS_KEY="testing",
        AWS_DEFAULT_REGION=REGION,
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
        TF_IN_AUTOMATION="1",
    )
    os.environ.update(
        {
            k: env[k]
            for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION", "NO_PROXY", "no_proxy")
        }
    )
    results: list[tuple[str, bool]] = []

    def check(cond: bool, what: str) -> None:
        results.append((what, bool(cond)))
        print(f"    [{'PASS' if cond else 'FAIL'}] {what}", flush=True)

    try:
        sm = boto3.client("secretsmanager", endpoint_url=url)
        secret = sm.create_secret(
            Name="example/snowflake/svc_tableau",
            SecretString=json.dumps({"username": fake.USER, "password": fake.OLD_PASSWORD}),
        )
        pat = sm.create_secret(
            Name="example/tableau/rotator-pat",
            SecretString=json.dumps({"name": fake.PAT_NAME, "secret": fake.PAT_SECRET}),
        )
        work = Path(tempfile.mkdtemp(prefix="tr-tf-"))
        # Work on a copy so the state file never lands in the repo.
        shutil.copytree(TF_DIR, work / "infra" / "terraform", ignore=shutil.ignore_patterns("*.tfstate*"))
        shutil.copytree(ROOT / "statemachine", work / "statemachine")
        tf_dir = work / "infra" / "terraform"
        tfvars = {
            "name_prefix": "tr-moto",
            "aws_region": REGION,
            "aws_endpoint_url": url,
            "lambda_package_path": str(ROOT / "build" / "lambda.zip"),
            "notification_emails": ["alerts@example.com"],
            "destinations": [
                {
                    "name": "fake-site",
                    "pat_secret_arn": pat["ARN"],
                    "aws": {"secret_id": secret["ARN"]},
                    "credential": {"type": "password"},
                    "tableau": {
                        "server_url": "https://tableau.example.invalid",
                        "site_content_url": fake.SITE_CONTENT_URL,
                        "expected_site_id": fake.SITE_ID,
                        "match": {
                            "connection_type": "snowflake",
                            "server_address": fake.SNOWFLAKE,
                            "usernames": [fake.USER],
                        },
                    },
                }
            ],
        }
        (tf_dir / "moto.auto.tfvars.json").write_text(json.dumps(tfvars))
        print("== terraform init/apply against moto server", flush=True)
        tf(["init", "-input=false", "-backend=false"], env, tf_dir)
        tf(["apply", "-input=false", "-auto-approve"], env, tf_dir)
        out = json.loads(tf(["output", "-json"], env, tf_dir))
        check(True, "terraform apply succeeded against moto server")

        sfn = boto3.client("stepfunctions", endpoint_url=url)
        d = sfn.describe_state_machine(stateMachineArn=out["state_machine_arn"]["value"])
        definition = json.loads(d["definition"])
        check(d["type"] == "STANDARD", "state machine is STANDARD")
        check(
            set(definition["States"])
            >= {
                "ResolveVersion",
                "LoadTargets",
                "UpdateConnections",
                "Summarize",
                "StartRefresh",
                "WaitForRefresh",
                "PollRefresh",
                "NotifyFailure",
            },
            f"deployed definition has the expected states ({len(definition['States'])})",
        )
        lam = boto3.client("lambda", endpoint_url=url)
        names = sorted(f["FunctionName"] for f in lam.list_functions()["Functions"])
        check(len(names) == 7, f"7 Lambda functions created ({', '.join(names)})")
        start_env = lam.get_function_configuration(FunctionName=out["start_function_name"]["value"])["Environment"][
            "Variables"
        ]
        check(
            start_env.get("TR_STATE_MACHINE_ARN") == out["state_machine_arn"]["value"],
            "start function knows the state machine ARN",
        )
        ev = boto3.client("events", endpoint_url=url)
        pattern = json.loads(ev.describe_rule(Name=out["event_rule_name"]["value"])["EventPattern"])
        check(
            pattern["detail"]["eventName"] == ["RotationSucceeded"]
            and pattern["detail"]["additionalEventData"]["SecretId"] == [secret["ARN"]],
            "EventBridge rule matches RotationSucceeded for the mapped secret",
        )
        targets = ev.list_targets_by_rule(Rule=out["event_rule_name"]["value"])["Targets"]
        check(
            len(targets) == 1 and targets[0]["Arn"].endswith(":function:tr-moto-start"),
            "rule target is the start function",
        )
        iam = boto3.client("iam", endpoint_url=url)
        worker = json.loads(
            json.dumps(iam.get_role_policy(RoleName="tr-moto-worker", PolicyName="worker")["PolicyDocument"])
        )
        actions = sorted(
            {a for s in worker["Statement"] for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])}
        )
        check(
            "secretsmanager:RotateSecret" not in actions and "secretsmanager:*" not in actions,
            f"worker role cannot rotate or write secrets ({', '.join(actions)})",
        )
        tf(["destroy", "-input=false", "-auto-approve"], env, tf_dir)
        check(True, "terraform destroy succeeded")
    finally:
        moto.stop()
    passed = sum(1 for _, ok in results if ok)
    print(f"\nTerraform on moto server: {passed}/{len(results)} checks passed", flush=True)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
