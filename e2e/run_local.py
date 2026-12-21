"""End-to-end test without Docker: moto server + AWS Step Functions Local + a Lambda shim + the dummy Tableau.

What runs where:

* moto server (in this process, own port): Secrets Manager, SNS, SQS (to read SNS messages), EventBridge
  (rule pattern check via TestEventPattern), Step Functions is NOT taken from moto.
* AWS Step Functions Local (Java, subprocess): executes the real ASL rendered from
  statemachine/rotation_sync.asl.json.tftpl, calling Lambda tasks on the shim and SNS on moto.
* Lambda shim (this process): implements the Lambda Invoke API and runs the real handlers.
* Dummy Tableau (this process): tools/fake_tableau.

Needs: Java 11+ and the Step Functions Local jar. Set SFN_LOCAL_JAR to StepFunctionsLocal.jar and JAVA to the
java binary if they are not on the default paths. Usage: ``python -m e2e.run_local``.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import boto3
from moto.server import ThreadedMotoServer

from e2e.lambda_shim import LambdaShim
from e2e.render import render_asl, render_pattern
from e2e.scenarios import Harness, run_all
from tools.fake_tableau import server as fake

ACCOUNT = "123456789012"
REGION = "us-east-1"
FUNCTIONS = ["resolve_version", "load_targets", "update_connection", "summarize", "start_refresh", "poll_refresh"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port: int, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.3)
    raise RuntimeError(f"nothing listening on {port} after {timeout}s")


def find_java() -> str:
    java = os.environ.get("JAVA") or shutil.which("java")
    if not java:
        sys.exit("Java not found: set JAVA=/path/to/java (Step Functions Local needs Java 11+)")
    return java


def find_jar() -> str:
    jar = os.environ.get("SFN_LOCAL_JAR", str(Path.home() / "tools" / "sfl" / "StepFunctionsLocal.jar"))
    if not Path(jar).exists():
        sys.exit(
            "Step Functions Local jar not found: download https://s3.amazonaws.com/stepfunctionslocal/"
            "StepFunctionsLocal.zip, unzip it, and set SFN_LOCAL_JAR=/path/to/StepFunctionsLocal.jar"
        )
    return jar


def main() -> int:
    os.environ.update(
        AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing", AWS_DEFAULT_REGION=REGION, AWS_REGION=REGION
    )
    # Local endpoints must never go through an HTTP proxy.
    for var in ("NO_PROXY", "no_proxy"):
        os.environ[var] = ",".join(filter(None, [os.environ.get(var), "127.0.0.1", "localhost"]))
    java, jar = find_java(), find_jar()
    moto_port, shim_port, sfn_port = free_port(), free_port(), free_port()
    moto = ThreadedMotoServer(ip_address="127.0.0.1", port=moto_port)
    moto.start()
    moto_url = f"http://127.0.0.1:{moto_port}"
    sfn_log = open(Path(os.environ.get("E2E_LOG_DIR", "/tmp")) / "stepfunctions-local.log", "w")  # noqa: SIM115
    sfn_proc = subprocess.Popen(
        [
            java,
            "-jar",
            jar,
            "--port",
            str(sfn_port),
            "--aws-account",
            ACCOUNT,
            "--aws-region",
            REGION,
            "--lambda-endpoint",
            f"http://127.0.0.1:{shim_port}",
            "--sns-endpoint",
            moto_url,
        ],
        cwd=str(Path(jar).parent),
        stdout=sfn_log,
        stderr=subprocess.STDOUT,
    )
    try:
        with fake.FakeTableauServer() as tableau, LambdaShim(port=shim_port) as shim:
            wait_port(sfn_port)
            sm = boto3.client("secretsmanager", endpoint_url=moto_url)
            sns = boto3.client("sns", endpoint_url=moto_url)
            sqs = boto3.client("sqs", endpoint_url=moto_url)
            events = boto3.client("events", endpoint_url=moto_url)
            sfn = boto3.client("stepfunctions", endpoint_url=f"http://127.0.0.1:{sfn_port}")

            # Secrets: the database credential and the Tableau PAT.
            secret = sm.create_secret(
                Name="example/snowflake/svc_tableau",
                SecretString=json.dumps({"username": fake.USER, "password": fake.OLD_PASSWORD}),
            )
            pat = sm.create_secret(
                Name="example/tableau/rotator-pat",
                SecretString=json.dumps({"name": fake.PAT_NAME, "secret": fake.PAT_SECRET}),
            )
            topic_arn = sns.create_topic(Name="tableau-rotator")["TopicArn"]
            queue_url = sqs.create_queue(QueueName="tableau-rotator-notifications")["QueueUrl"]
            queue_arn = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])["Attributes"][
                "QueueArn"
            ]
            sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=queue_arn)

            fn_arns = {
                f: f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:tableau-rotator-{f.replace('_', '-')}"
                for f in FUNCTIONS
            }
            asl = render_asl(
                fn_arns,
                topic_arn,
                retry_interval_seconds=1,
                retry_max_attempts=int(os.environ.get("E2E_RETRY_MAX", "2")),
                refresh_poll_seconds=1,
                refresh_max_polls=10,
            )
            sm_arn = sfn.create_state_machine(
                name="tableau-rotator",
                definition=asl,
                roleArn=f"arn:aws:iam::{ACCOUNT}:role/DummyRole",
                type="STANDARD",
            )["stateMachineArn"]

            destinations = [
                {
                    "name": "fake-site",
                    "pat_secret_arn": pat["ARN"],
                    "aws": {"secret_id": secret["ARN"]},
                    "credential": {"type": "password", "format": "json"},
                    "tableau": {
                        "server_url": "https://tableau.example.invalid",
                        "site_content_url": fake.SITE_CONTENT_URL,
                        "expected_site_id": fake.SITE_ID,
                        "allow_insecure_http": True,
                        "match": {
                            "connection_type": "snowflake",
                            "server_address": fake.SNOWFLAKE,
                            "usernames": [fake.USER],
                        },
                        "expected_connection_count": 4,
                        "verify": {"refresh_extracts": True},
                    },
                }
            ]
            # The Lambda functions' environment (the shim runs them in this process).
            os.environ.update(
                TR_DESTINATIONS_JSON=json.dumps(destinations),
                TR_TABLEAU_BASE_URL=tableau.url,  # points every destination at the dummy Tableau
                TR_AWS_ENDPOINT_URL=moto_url,
                TR_ENDPOINT_URL_STEPFUNCTIONS=f"http://127.0.0.1:{sfn_port}",
                TR_STATE_MACHINE_ARN=sm_arn,
            )
            # EventBridge: create the rule with the same pattern Terraform deploys, then check it matches.
            # The same pattern Terraform deploys. Its target here is an SQS queue, so the test reads exactly the
            # event EventBridge delivered and hands it to the start function (in AWS the target is that function).
            pattern = render_pattern([secret["ARN"]])
            events.put_rule(Name="tableau-rotator-rotation-succeeded", EventPattern=pattern, State="ENABLED")
            rule_q = sqs.create_queue(QueueName="rule-target")["QueueUrl"]
            rule_q_arn = sqs.get_queue_attributes(QueueUrl=rule_q, AttributeNames=["QueueArn"])["Attributes"][
                "QueueArn"
            ]
            events.put_targets(Rule="tableau-rotator-rotation-succeeded", Targets=[{"Id": "q", "Arn": rule_q_arn}])

            def route_event(ev: dict) -> dict | None:
                events.put_events(
                    Entries=[
                        {
                            "Source": ev["source"],
                            "DetailType": ev["detail-type"],
                            "Detail": json.dumps(ev["detail"]),
                            "Resources": [],
                        }
                    ]
                )
                resp = sqs.receive_message(QueueUrl=rule_q, MaxNumberOfMessages=1, WaitTimeSeconds=2)
                msgs = resp.get("Messages", [])
                if not msgs:
                    return None
                sqs.delete_message(QueueUrl=rule_q, ReceiptHandle=msgs[0]["ReceiptHandle"])
                return json.loads(msgs[0]["Body"])

            from tableau_rotator.serverless.handlers import start

            h = Harness(
                sm=sm,
                sfn=sfn,
                sqs=sqs,
                queue_url=queue_url,
                state_machine_arn=sm_arn,
                secret_arn=secret["ARN"],
                fake_url=tableau.url,
                trigger=lambda ev: start(ev),
                route_event=route_event,
            )
            print(
                f"moto server {moto_url} | Step Functions Local :{sfn_port} | Lambda shim {shim.url} | "
                f"dummy Tableau {tableau.url}",
                flush=True,
            )
            t0 = time.monotonic()
            results = run_all(h)
            elapsed = time.monotonic() - t0
            passed = sum(1 for _, ok in results if ok)
            print(
                f"\nE2E (moto server + Step Functions Local): {passed}/{len(results)} checks passed "
                f"in {elapsed:.1f}s; Lambda invocations through the shim: {len(shim.invocations)}; "
                f"Tableau requests: {len(h.fake_requests())}",
                flush=True,
            )
            return 0 if passed == len(results) else 1
    finally:
        sfn_proc.terminate()
        sfn_proc.wait(timeout=20)
        sfn_log.close()
        moto.stop()


if __name__ == "__main__":
    sys.exit(main())
