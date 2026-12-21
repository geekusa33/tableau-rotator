# Setup guide

This guide takes you from a fresh checkout to a working deployment, one
non-production connection at a time. Read it together with the
[README](../README.md) and the [architecture notes](architecture.md).

> **Status: alpha (0.3.0a1).** Everything below has been exercised only against
> AWS emulators (moto, AWS Step Functions Local, LocalStack) and a dummy Tableau
> REST server. It has not been run against a real AWS account or a live Tableau
> Cloud / Tableau Server site. Start with a non-production site and a
> non-production secret.

Contents:

1. [Prerequisites](#1-prerequisites)
2. [Install and try the offline demo](#2-install-and-try-the-offline-demo)
3. [Create the Tableau personal access token(s)](#3-create-the-tableau-personal-access-tokens)
4. [Store the PAT in Secrets Manager](#4-store-the-pat-in-secrets-manager)
5. [Write the config: secret ARN to Tableau connections](#5-write-the-config-secret-arn-to-tableau-connections)
6. [Discover and check (read-only)](#6-discover-and-check-read-only)
7. [IAM permissions](#7-iam-permissions)
8. [Deploy with Terraform](#8-deploy-with-terraform)
9. [Test on one non-production connection](#9-test-on-one-non-production-connection)
10. [Local CLI mode](#10-local-cli-mode)
11. [Emulator tests (`make test`, `make e2e`, `make e2e-local`)](#11-emulator-tests)
12. [Troubleshooting](#12-troubleshooting)
13. [Teardown](#13-teardown)

---

## 1. Prerequisites

| You need | Why | Notes |
|---|---|---|
| An AWS account and credentials for it | Secrets Manager, Lambda, Step Functions, EventBridge, SNS, IAM, CloudWatch Logs | Deploy into the account and region that hold the database secret. |
| Python 3.10+ | The CLI (`requires-python = ">=3.10"`) and building the Lambda package | The Lambda functions run on `python3.12` by default (`lambda_runtime`). |
| Terraform 1.5+ | Serverless deployment | AWS provider `>= 5.40, < 7.0` (see `infra/terraform/versions.tf`). |
| `make`, `pip` | `make lambda-package` and the test targets | The package build downloads `requests` wheels for the Lambda platform. |
| Tableau Cloud or Tableau Server, REST API 3.22+ | The destination | `update_mode: "bulk"` and the experimental key-pair mode need API 3.27+. |
| A Tableau personal access token (PAT) | Signing in to Tableau | See step 3 for which user should own it. |
| A Secrets Manager secret **with rotation already configured** | The credential being rotated | A rotation Lambda or managed rotation. This tool does not change the database password; your rotation function does. |
| Optional: Docker | `make e2e` (LocalStack) | |
| Optional: Java 11+ | `make e2e-local` (AWS Step Functions Local) | |

The database secret is a string secret (`SecretBinary` is not supported). By
default it is JSON with a `password` key and an optional `username` key:

```json
{"username": "SVC_TABLEAU", "password": "..."}
```

Use `"credential": {"format": "plaintext"}` if the secret holds only the
password.

## 2. Install and try the offline demo

```bash
git clone https://github.com/geekusa33/tableau-rotator.git
cd tableau-rotator
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"        # or `make install`; plain `pip install .` for runtime only
tableau-rotator demo           # simulated AWS + Tableau, no credentials needed
```

The package is not on PyPI; install from a checkout.

## 3. Create the Tableau personal access token(s)

Tableau PATs have no scopes. A PAT acts with the site role and content
permissions of the user who created it, so least privilege means choosing the
right user:

| Used by | Needs |
|---|---|
| `discover` (optional separate read PAT, CLI only) | Read (View) on the content |
| Updating connections (`check`, `rotate`, `sync`, and the serverless workers) | Write (Save) on the content, or site administrator |
| Extract-refresh verification (`verify.refresh_extracts`) | Refresh: owner, project leader or admin. Query Job: site or server administrator |

Create the PAT in Tableau under **My Account Settings → Personal Access
Tokens**. Copy the token name and secret.

## 4. Store the PAT in Secrets Manager

**Serverless mode** reads the PAT from a Secrets Manager secret, never from
Lambda environment variables. The secret must be JSON with exactly these keys:

```json
{"name": "<pat name>", "secret": "<pat secret>"}
```

For example, with the AWS CLI (use your own name; avoid putting the value in
shell history, for instance by reading it from a file you delete afterwards):

```bash
aws secretsmanager create-secret \
  --name tableau-rotator/tableau-pat \
  --secret-string file://pat.json
```

Note the full ARN it returns (with the random 6-character suffix). That is the
`pat_secret_arn` for your destination. This PAT secret is **not** rotated by
this tool; only the database secret is.

**CLI mode** reads the PAT from environment variables named in the config
(`tableau.auth.pat_name_env` / `pat_secret_env`, default `TABLEAU_PAT_NAME` /
`TABLEAU_PAT_SECRET`, plus optional `read_pat_name_env` / `read_pat_secret_env`
for `discover`). Configs must not contain the token itself.

## 5. Write the config: secret ARN to Tableau connections

One mapping says: when *this* secret rotates, update the connections on *this*
Tableau site that match *these* values. Start from
[`examples/config.example.json`](../examples/config.example.json) (CLI) or
[`examples/destinations.example.json`](../examples/destinations.example.json)
(serverless). The serverless form is the same schema plus `pat_secret_arn`,
and without `tableau.auth` or `state_dir`.

Key fields:

| Field | Meaning |
|---|---|
| `name` | Unique name for this mapping. |
| `aws.secret_id` | The database secret. **Serverless: the full ARN** (the EventBridge rule and IAM policies match on it). CLI: ARN or name. |
| `pat_secret_arn` | Serverless only: the PAT secret from step 4. |
| `credential` | `type` (`password`), `format` (`json` or `plaintext`), `password_key`, `username_key`. |
| `tableau.server_url` | The server root, `https://` (plain `http://` is rejected unless `allow_insecure_http` is set, which is for local testing only). |
| `tableau.site_content_url` | The site's URL name (empty string for the Default site on Server). |
| `tableau.expected_site_id` | Required. Sign-in to any other site is refused. Get it from `discover` (step 6). |
| `tableau.match` | `connection_type`, `server_address`, `usernames`. A connection matches when type, server address and username all equal these values (case-insensitive). |
| `tableau.expected_connection_count` | Optional. Stops the run when discovery finds a different number. |
| `tableau.pins` | Optional list of exact `{content_type, content_id, connection_id}` targets instead of searching the whole site. A pin that no longer matches `tableau.match` stops the run. |
| `tableau.project_names` | Optional. Limits discovery to these projects (useful on large sites). |
| `tableau.content_types` | `datasource`, `workbook` (both by default). |
| `tableau.api_version` | Default `3.22`. |
| `tableau.update_mode` | `single` (default, one call per connection) or `bulk` (API 3.27+). |
| `tableau.verify.refresh_extracts` | Refresh extract data sources that were updated and wait for the jobs. |

Workbook links to published data sources (`sqlproxy`) are skipped; update the
published data source instead.

Validate offline at any time:

```bash
tableau-rotator validate my-config.json
```

`validate` also flags several configs that share a secret, a name, or a
Tableau connection.

## 6. Discover and check (read-only)

Use the CLI once, even if you will deploy the serverless version, to get the
site id and see exactly which connections match.

```bash
export TABLEAU_PAT_NAME=... TABLEAU_PAT_SECRET=...   # or the read PAT variables
tableau-rotator discover my-config.json   # prints "site id: ..." and the matching connections
```

Copy the site id into `tableau.expected_site_id`. Then:

```bash
tableau-rotator check my-config.json
```

`check` needs only `secretsmanager:DescribeSecret`. It confirms rotation is
configured, no `AWSPENDING` version is stuck, the site id is right,
connections are found, and no earlier operation is still open. Neither command
reads the secret value.

## 7. IAM permissions

### Serverless (created by Terraform)

The Terraform creates four roles. You do not write these policies yourself:

| Role | Can do |
|---|---|
| start | `DescribeSecret` on the mapped secrets; `StartExecution` on this state machine; `DescribeExecution` on its executions |
| worker | `DescribeSecret` and `GetSecretValue` on the mapped secrets and the PAT secrets; `kms:Decrypt` via Secrets Manager only for keys listed in `kms_key_arns` |
| summarize | write its own logs |
| state machine | invoke the six workflow functions; publish to the one topic; log delivery |

No role can call `RotateSecret` or write a secret. If the database or PAT
secret is encrypted with a customer-managed KMS key, list it in
`kms_key_arns`.

The identity that **runs Terraform** needs permission to create and delete
Lambda functions, IAM roles and inline policies, a Step Functions state
machine, an EventBridge rule and target, an SNS topic and subscriptions, and
CloudWatch log groups, plus read access to the secrets it references.

The operator who runs `tableau-rotator sfn-start` needs `lambda:InvokeFunction`
on the start function, and Step Functions read access (`DescribeExecution`,
`GetExecutionHistory`) for `--retry-failed-from`.

### CLI mode

- `rotate` / `sync`: [`examples/iam-rotate-policy.json`](../examples/iam-rotate-policy.json)
  (`DescribeSecret`, `GetSecretValue`, `RotateSecret` on one secret ARN).
- `check`: [`examples/iam-readonly-policy.json`](../examples/iam-readonly-policy.json)
  (`DescribeSecret`).
- `discover`, `validate`, `status`, `confirm`, `demo`: no AWS access.
- Customer-managed KMS key: add `kms:Decrypt` on it for `GetSecretValue`.

## 8. Deploy with Terraform

The Terraform in [`infra/terraform`](../infra/terraform) is one root module
with no per-environment folders. The account, region, credentials and state
backend come from whoever runs it (your shell or CI).

### 8.1 Build the Lambda package

```bash
make lambda-package              # writes build/lambda.zip
# ARCH must match the Terraform variable lambda_architecture (default arm64):
make lambda-package ARCH=x86_64
```

The zip holds the `tableau_rotator` package and `requests` (boto3 comes from
the Lambda runtime).

### 8.2 Write your tfvars

Copy
[`infra/terraform/examples/terraform.tfvars.example`](../infra/terraform/examples/terraform.tfvars.example)
to an **untracked** file (`*.tfvars` is git-ignored) and fill it in.

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `aws_region` | yes | | Region to deploy to. |
| `destinations` | yes | | List of mappings from step 5 (with `pat_secret_arn`, full secret ARN in `aws.secret_id`, `expected_site_id` set). No secret values. |
| `name_prefix` | | `tableau-rotator` | Prefix for every resource name. One deployment per prefix. |
| `notification_emails` | | `[]` | SNS email subscriptions. Each must be confirmed. |
| `lambda_package_path` | | `../../build/lambda.zip` | The zip from 8.1. |
| `lambda_runtime` | | `python3.12` | |
| `lambda_architecture` | | `arm64` | `arm64` or `x86_64`; must match the package. |
| `kms_key_arns` | | `[]` | Customer-managed keys on the database or PAT secrets. |
| `sns_kms_key_id` | | `alias/aws/sns` | Key for the SNS topic. |
| `max_concurrency` | | `4` | Connections updated in parallel. |
| `retry_interval_seconds` | | `5` | First retry delay for retryable Tableau errors (doubles each retry). |
| `retry_max_attempts` | | `3` | Step Functions `MaxAttempts` for retryable Tableau errors. |
| `refresh_poll_seconds` | | `30` | Wait between extract-refresh polls. |
| `refresh_max_polls` | | `120` | Polls before a running refresh counts as timed out. |
| `log_retention_days` | | `90` | CloudWatch Logs retention. |
| `lambda_timeout_seconds` | | `120` | Timeout for each workflow function (the start function uses 30 s). |
| `tags` | | `{}` | Tags on every resource. |
| `aws_endpoint_url`, `lambda_aws_endpoint_url`, `tableau_base_url_override` | | `null` | **Emulators only.** Leave unset for real AWS. |

Destinations are passed to the functions in the `TR_DESTINATIONS_JSON`
environment variable, which has a 4 KB Lambda limit: fine for a handful of
destinations.

### 8.3 Init, plan, apply

```bash
cd infra/terraform
terraform init -backend-config=...        # your backend
terraform plan  -var-file=your.tfvars
terraform apply -var-file=your.tfvars
```

`make tf-check` runs `terraform fmt -check` and `validate` without a backend.

Outputs:

| Output | Use |
|---|---|
| `state_machine_arn` | The Step Functions state machine (`<prefix>-sync`). |
| `start_function_name` | The function to invoke for a manual start (`<prefix>-start`). |
| `notification_topic_arn` | SNS topic for summaries and failures. |
| `event_rule_name` | EventBridge rule on `RotationSucceeded`. |

### 8.4 Confirm SNS subscriptions

Each address in `notification_emails` gets a confirmation email from AWS.
Click the link, or you will not see delivery or failure notices.

## 9. Test on one non-production connection

Do the first real run against a non-production Tableau site and a
non-production database secret, scoped to a single connection.

1. **Pick one connection.** Run `discover` and choose one connection. Put it in
   `tableau.pins` and set `tableau.expected_connection_count` to `1`:

   ```json
   "pins": [{"content_type": "datasource", "content_id": "<ds luid>", "connection_id": "<conn luid>"}],
   "expected_connection_count": 1
   ```

   Keep `expected_site_id` set to the non-production site.

2. **Dry run with the CLI.** `tableau-rotator check cfg.json`, then
   `tableau-rotator rotate cfg.json` (no `--apply`): this is `check` plus the
   plan, and writes nothing.

3. **Choose one path for the real run:**

   - **Serverless:** deploy with this single destination, then trigger a
     rotation of the test secret with your normal rotation mechanism (for
     example `aws secretsmanager rotate-secret --secret-id <arn>`). Watch for
     the start function's invocation, a new execution of `<prefix>-sync`, and
     the SNS message.

     If nothing starts, start it by hand. The default is a dry run that prints
     the payload; add `--apply` to invoke:

     ```bash
     tableau-rotator sfn-start --function <prefix>-start --secret-arn <arn>
     tableau-rotator sfn-start --function <prefix>-start --secret-arn <arn> --apply
     ```

   - **CLI:** `tableau-rotator rotate cfg.json --apply`, then
     `tableau-rotator status cfg.json`.

   Triggering the rotation with the CLI also produces a `RotationSucceeded`
   event, so if the serverless stack is deployed for the same secret it will
   deliver as well. Pick one path per secret while testing.

4. **Verify in Tableau.** Turn on `verify.refresh_extracts` (for an extract
   data source), or open a live view that uses the connection. A 200 response
   from the update call alone is not end-to-end proof.

5. **Check the rule fired.** Look at the EventBridge rule's invocation metrics
   after the first test rotation. If it did not fire, use `sfn-start` until it
   does (see Troubleshooting).

6. Only then widen `match` / remove `pins`, and move to production.

## 10. Local CLI mode

The CLI triggers the rotation itself, waits for exactly that version to become
`AWSCURRENT`, then updates Tableau, with a local journal and a per-secret lock
in `state_dir`. Every write needs `--apply`.

```bash
cp examples/config.example.json prod.json        # holds no secrets
export TABLEAU_READ_PAT_NAME=... TABLEAU_READ_PAT_SECRET=...
tableau-rotator validate prod.json
tableau-rotator discover prod.json               # copy the site id into expected_site_id
export TABLEAU_PAT_NAME=... TABLEAU_PAT_SECRET=...
tableau-rotator check prod.json
tableau-rotator rotate prod.json                 # dry run
tableau-rotator rotate prod.json --apply
tableau-rotator status prod.json
tableau-rotator confirm prod.json --version-id <id> --verified
```

After a partial failure, deliver the same version again without rotating:

```bash
tableau-rotator sync prod.json --version-id <id> --apply   # only unfinished connections
```

A new rotation is refused until the previous operation is confirmed
(`confirm --verified` or `--abandoned`). See the README's command table for
exit codes.

## 11. Emulator tests

None of these touch a real AWS account or Tableau site.

| Command | Needs | What it does |
|---|---|---|
| `make lint` | dev extras | `ruff check` and `ruff format --check`. |
| `make test` | dev extras | Unit tests; Lambda handlers against moto and the dummy Tableau. |
| `make e2e` | Docker, Terraform | Starts LocalStack, builds the Lambda package, applies the Terraform to LocalStack, runs the dummy Tableau on your machine (Lambda containers reach it at `host.docker.internal:8090`), runs the scenarios with a real `RotationSucceeded` event through EventBridge, then destroys the stack. `KEEP=1` leaves it up; `make localstack-down` stops LocalStack. |
| `make e2e-local` | Java 11+, `SFN_LOCAL_JAR` | No Docker: moto server + AWS Step Functions Local running the real ASL + a Lambda Invoke shim. |
| `make e2e-terraform-moto` | Terraform | `terraform apply` / `destroy` against moto server and checks what was created. |
| `make tf-check` | Terraform | `fmt -check` and `validate`. |
| `make fake-tableau` | dev extras | Runs the dummy Tableau on `:8090` for your own experiments. |

`make e2e`, step by step:

```bash
make install
make e2e                 # = lambda-package + localstack-up + python -m e2e.run_localstack
KEEP=1 make e2e          # keep the deployed stack in LocalStack afterwards
make localstack-down
```

`make e2e` was written for a laptop with Docker but was not run during
development of 0.3.0a1 (the build sandbox had no Docker). `make e2e-local` and
`make e2e-terraform-moto` were run.

`make e2e-local`:

```bash
curl -sSLo /tmp/sfl.zip https://s3.amazonaws.com/stepfunctionslocal/StepFunctionsLocal.zip
mkdir -p /tmp/sfl && unzip -q /tmp/sfl.zip -d /tmp/sfl
SFN_LOCAL_JAR=/tmp/sfl/StepFunctionsLocal.jar make e2e-local
```

The scenarios (happy path, idempotent re-run, partial failure then retry,
wrong site, stale version) are described in the README.

## 12. Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| Secret rotated, no execution started | The rule did not match: `aws.secret_id` is a name or partial ARN, or the `RotationSucceeded` CloudTrail event did not reach EventBridge | Use the full ARN in `destinations`. Check the rule's invocation metrics and the start function's logs. Start by hand with `sfn-start --apply` meanwhile. |
| Start function: `secret ... is not mapped to any Tableau destination` | The secret's ARN is not in `destinations` | Fix `aws.secret_id`, re-apply. |
| Start returns `"status": "duplicate"` | An execution for this secret version (and attempt) already exists | Expected (idempotency). To run again for the same version, use `--retry-failed-from`, or invoke the start function with a new `attempt`. |
| `StaleVersionError` | A newer rotation made a different version `AWSCURRENT` | Expected safety check: an older password is never pushed over a newer one. Deliver the current version instead. |
| `WrongDestinationError` / execution fails in `LoadTargets` | The PAT signed in to a site whose id is not `expected_site_id` | Fix `site_content_url`, the PAT, or `expected_site_id`. No write happened. |
| `NoTargetsError` | No connections match, or a requested connection no longer matches | Re-run `discover`; check `match`, `pins`, `project_names`. |
| Run stops on connection count | Discovery found a different number than `expected_connection_count` | Confirm the change is intended, then update the count. |
| `PAT secret ... must be JSON with 'name' and 'secret'` | PAT secret format | Store `{"name": ..., "secret": ...}`. |
| Execution ends `PartialDelivery` | Some connections failed after retries | Read the SNS message or the `Summarize` output for failed keys, fix the cause, then `tableau-rotator sfn-start --function <prefix>-start --retry-failed-from <execution-arn> --apply`. |
| Execution ends `RefreshFailed` | Connections were updated but an extract refresh failed | Check the data source in Tableau. Often the new credential is not accepted by the database, or the PAT user lacks refresh rights. |
| Many 429s / timeouts | Each `update_connection` signs in separately | Lower `max_concurrency`, or use `update_mode: "bulk"` (API 3.27+). |
| CLI exit code 3 / 4 | Lock held / unfinished operation | `status`, then `sync ... --apply` or `confirm ... --verified/--abandoned`. |
| `AccessDeniedException` on `GetSecretValue` with a CMK | KMS key not listed | Add it to `kms_key_arns` (serverless) or grant `kms:Decrypt` (CLI). |
| Terraform: package hash or architecture error | Wrong or missing `build/lambda.zip` | `make lambda-package ARCH=...` matching `lambda_architecture`. |
| No SNS emails | Subscription not confirmed | Confirm the email, or check the topic's subscriptions. |
| `terraform apply` fails on the Lambda environment size | `TR_DESTINATIONS_JSON` over the 4 KB Lambda environment limit | Fewer destinations per deployment (separate `name_prefix`). |

Execution history and SNS messages carry ARNs, version ids and connection keys
only, never secret values, so they are safe to share with your team when
debugging. Do not paste real ARNs or Tableau URLs into public issues.

## 13. Teardown

Serverless:

```bash
cd infra/terraform
terraform destroy -var-file=your.tfvars
```

This removes the functions, log groups, state machine, rule, topic and roles.
It does not touch your database secret, its rotation schedule, or the PAT
secret. Delete the PAT secret yourself if you no longer need it
(`aws secretsmanager delete-secret`) and revoke the PAT in Tableau.

CLI: delete `state_dir` (the journal and lock files) once you no longer need
the history.

Local emulators: `make localstack-down`, and `make clean` to remove `build/`,
`dist/`, caches and `infra/terraform/.terraform`.
