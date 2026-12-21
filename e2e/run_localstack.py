"""End-to-end test on LocalStack: deploy the Terraform, then run the same scenarios as e2e.run_local.

Needs Docker, LocalStack running (``docker compose -f e2e/localstack/docker-compose.yml up -d``),
terraform on PATH, and build/lambda.zip. ``make e2e`` does all of it.

Here the real pieces run: the EventBridge rule invokes the start Lambda, Step Functions runs the deployed
state machine, the Lambdas run in LocalStack's Lambda containers and call the dummy Tableau on your machine
through host.docker.internal.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import boto3
import requests

from e2e.scenarios import Harness, run_all
from tableau_rotator.serverless.handlers import execution_name
from tools.fake_tableau import server as fake

ROOT = Path(__file__).resolve().parent.parent
ENDPOINT = os.environ.get("LOCALSTACK_ENDPOINT", "http://localhost:4566")
REGION = "us-east-1"
FAKE_PORT = int(os.environ.get("FAKE_TABLEAU_PORT", "8090"))


def tf(args: list[str], cwd: Path, env: dict[str, str]) -> str:
    binary = shutil.which("tflocal") if os.environ.get("USE_TFLOCAL") else shutil.which("terraform")
    if not binary:
        sys.exit("terraform not found on PATH")
    proc = subprocess.run([binary, *args], cwd=str(cwd), env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        print(proc.stdout[-4000:], proc.stderr[-4000:])
        raise SystemExit(f"terraform {args[0]} failed")
    return proc.stdout


def main() -> int:
    os.environ.update(AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test", AWS_DEFAULT_REGION=REGION)
    for var in ("NO_PROXY", "no_proxy"):
        os.environ[var] = ",".join(filter(None, [os.environ.get(var), "127.0.0.1", "localhost"]))
    try:
        requests.get(f"{ENDPOINT}/_localstack/health", timeout=5).raise_for_status()
    except requests.RequestException:
        sys.exit(
            f"LocalStack is not reachable at {ENDPOINT}: docker compose -f e2e/localstack/docker-compose.yml up -d"
        )
    if not (ROOT / "build" / "lambda.zip").exists():
        sys.exit("build/lambda.zip missing: run `make lambda-package` first")

    c = {
        s: boto3.client(s, endpoint_url=ENDPOINT)
        for s in ("secretsmanager", "stepfunctions", "sqs", "sns", "lambda", "events")
    }
    with fake.FakeTableauServer(host="0.0.0.0", port=FAKE_PORT):  # 0.0.0.0 so Lambda containers can call in
        suffix = str(int(time.time()))
        secret = c["secretsmanager"].create_secret(
            Name=f"e2e/snowflake/svc_tableau-{suffix}",
            SecretString=json.dumps({"username": fake.USER, "password": fake.OLD_PASSWORD}),
        )
        pat = c["secretsmanager"].create_secret(
            Name=f"e2e/tableau/pat-{suffix}",
            SecretString=json.dumps({"name": fake.PAT_NAME, "secret": fake.PAT_SECRET}),
        )
        work = Path(tempfile.mkdtemp(prefix="tr-ls-"))
        shutil.copytree(
            ROOT / "infra" / "terraform",
            work / "infra" / "terraform",
            ignore=shutil.ignore_patterns("*.tfstate*", ".terraform"),
        )
        shutil.copytree(ROOT / "statemachine", work / "statemachine")
        tf_dir = work / "infra" / "terraform"
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
        tfvars = {
            "name_prefix": "tr-e2e",
            "aws_region": REGION,
            "aws_endpoint_url": None if os.environ.get("USE_TFLOCAL") else ENDPOINT,
            "lambda_package_path": str(ROOT / "build" / "lambda.zip"),
            "lambda_architecture": os.environ.get("ARCH", arch),
            "tableau_base_url_override": f"http://host.docker.internal:{FAKE_PORT}",
            "retry_interval_seconds": 1,
            "retry_max_attempts": 2,
            "refresh_poll_seconds": 2,
            "refresh_max_polls": 20,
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
                        "allow_insecure_http": True,
                        "expected_connection_count": 4,
                        "match": {
                            "connection_type": "snowflake",
                            "server_address": fake.SNOWFLAKE,
                            "usernames": [fake.USER],
                        },
                        "verify": {"refresh_extracts": True},
                    },
                }
            ],
        }
        (tf_dir / "e2e.auto.tfvars.json").write_text(json.dumps(tfvars))
        env = dict(os.environ)
        print("== terraform apply to LocalStack", flush=True)
        tf(["init", "-input=false", "-backend=false"], tf_dir, env)
        tf(["apply", "-input=false", "-auto-approve"], tf_dir, env)
        out = {k: v["value"] for k, v in json.loads(tf(["output", "-json"], tf_dir, env)).items()}

        queue_url = c["sqs"].create_queue(QueueName=f"tr-e2e-notify-{suffix}")["QueueUrl"]
        queue_arn = c["sqs"].get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])["Attributes"][
            "QueueArn"
        ]
        c["sns"].subscribe(TopicArn=out["notification_topic_arn"], Protocol="sqs", Endpoint=queue_arn)
        sm_arn = out["state_machine_arn"]
        sfn = c["stepfunctions"]

        def names() -> set[str]:
            return {e["name"] for e in sfn.list_executions(stateMachineArn=sm_arn, maxResults=100)["executions"]}

        def trigger(event: dict[str, Any]) -> dict[str, Any]:
            if "detail" not in event:  # manual start: invoke the start function
                resp = c["lambda"].invoke(FunctionName=out["start_function_name"], Payload=json.dumps(event).encode())
                body = json.loads(resp["Payload"].read() or b"{}")
                if resp.get("FunctionError"):
                    raise RuntimeError(f"{body.get('errorType')}: {body.get('errorMessage')}")
                return body
            # RotationSucceeded: send it through EventBridge; the rule invokes the start function.
            stages = c["secretsmanager"].describe_secret(SecretId=secret["ARN"])["VersionIdsToStages"]
            version = next(v for v, s in stages.items() if "AWSCURRENT" in s)
            name = execution_name(secret["ARN"], version)
            arn = sm_arn.replace(":stateMachine:", ":execution:") + ":" + name
            before = names()
            c["events"].put_events(
                Entries=[
                    {
                        "Source": event["source"],
                        "DetailType": event["detail-type"],
                        "Detail": json.dumps(event["detail"]),
                    }
                ]
            )
            if name in before:
                time.sleep(8)
                return {
                    "status": "duplicate" if names() == before else "unexpected",
                    "execution_name": name,
                    "execution_arn": arn,
                }
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if name in names():
                    return {"status": "started", "execution_name": name, "execution_arn": arn}
                time.sleep(1)
            raise RuntimeError("EventBridge did not start an execution within 60s")

        h = Harness(
            sm=c["secretsmanager"],
            sfn=sfn,
            sqs=c["sqs"],
            queue_url=queue_url,
            state_machine_arn=sm_arn,
            secret_arn=secret["ARN"],
            fake_url=f"http://127.0.0.1:{FAKE_PORT}",
            trigger=trigger,
            timeout=300,
        )
        t0 = time.monotonic()
        results = run_all(h)
        passed = sum(1 for _, ok in results if ok)
        print(
            f"\nE2E (LocalStack): {passed}/{len(results)} checks passed in {time.monotonic() - t0:.1f}s; "
            f"Tableau requests: {len(h.fake_requests())}",
            flush=True,
        )
        if not os.environ.get("KEEP"):
            tf(["destroy", "-input=false", "-auto-approve"], tf_dir, env)
        return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
