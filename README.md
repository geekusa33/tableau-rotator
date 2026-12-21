# tableau-rotator

Rotate a database credential in AWS Secrets Manager, wait until the new
version is live, and push it to every Tableau Cloud or Tableau Server
connection that uses it.

> **Status: alpha (0.3.0a1).** Tested against AWS emulators (moto, AWS Step
> Functions Local) and a dummy Tableau REST server. It has not yet been run
> against a live Tableau site or a real AWS account. Try it on a non-production
> site first.

**Docs:** [Setup guide](docs/setup.md) (prerequisites, IAM, PAT in Secrets
Manager, Terraform, testing on one connection, troubleshooting, teardown) ·
[Architecture](docs/architecture.md) (flow, sequence of one sync,
failure/retry/idempotency) · [Tableau API notes](docs/tableau-api-notes.md)

There are two ways to run it:

- **Serverless (new in 0.3):** Secrets Manager rotates the secret on its own
  schedule; an EventBridge rule on `RotationSucceeded` starts an AWS Step
  Functions workflow that pushes the new version to Tableau. Deployed with
  Terraform.
- **Local CLI:** `tableau-rotator rotate` triggers the rotation itself, waits for
  it, and updates Tableau from your machine or CI, with a local journal and lock.
  Still useful for local development and one-off manual syncs.

## The problem

Rotating a service-account password in Secrets Manager is easy. The hard part
is every copy of that password embedded in Tableau data sources and
workbooks. Once the secret rotates, extracts and live dashboards fail until
someone updates each connection by hand. And if the update fails halfway
through, you need to know which connections still have the old password,
without rotating again.

## Serverless architecture

```mermaid
flowchart LR
    SM[(Secrets Manager<br/>rotation finishes)] -- CloudTrail<br/>RotationSucceeded --> EB[EventBridge rule<br/>mapped secret ARNs]
    EB --> START[start Lambda<br/>resolve AWSCURRENT,<br/>name = secret fp + version id]
    OP([operator: sfn-start /<br/>retry failed]) --> START
    START -- StartExecution<br/>(duplicate name = no-op) --> SFN

    subgraph SFN [Step Functions Standard: rotation sync]
        R[ResolveVersion<br/>still AWSCURRENT?] --> L[LoadTargets<br/>sign in, check site id,<br/>find connections]
        L --> M{{Map: UpdateConnection<br/>Retry 5xx/429, Catch}}
        M --> S[Summarize]
        S -->|failures| NP[SNS: partial] --> F1((Fail))
        S -->|extracts| RF[StartRefresh] --> W[Wait] --> P[PollRefresh]
        P -->|running| W
        P -->|done| NR[SNS: refreshed] --> OK((Succeed))
        S -->|no extracts| ND[SNS: delivered] --> OK
        R & L -. error .-> NF[SNS: failed] --> F2((Fail))
    end

    M <--> TAB[(Tableau REST API<br/>PUT .../connections/...)]
    L <--> TAB
    P <--> TAB
    M -. GetSecretValue<br/>by version id .-> SM
```

- **Trigger.** Secrets Manager emits `RotationSucceeded` through CloudTrail.
  The rule matches `detail.additionalEventData.SecretId` against the secret
  ARNs in your destination mappings and invokes the start function.
- **Idempotency.** The execution name is `tr-<secret fingerprint>-<version id>`
  (plus `-rN` for a retry attempt). A second event or manual start for the same
  version finds the existing execution and does nothing. Step Functions
  execution history replaces the CLI's local journal and lock.
- **No secrets in execution history.** State input and output carry only ARNs,
  version ids and connection keys. `update_connection` reads the value from
  Secrets Manager by version id inside the Lambda, and refuses if that version
  is no longer `AWSCURRENT` (so a slow run never overwrites a newer password).
- **Per-connection results.** The Map state updates connections in parallel
  (`max_concurrency`). Retryable Tableau errors (5xx, 429, network) are
  retried with backoff; anything else is caught and recorded, so one bad
  connection does not stop the rest. Any failure ends the execution as
  `PartialDelivery` with the failed keys in the summary and the SNS message.
- **Wrong-site protection.** `expected_site_id` is required per destination.
  A sign-in that lands on another site fails `LoadTargets` before any write.
- **Optional verification.** With `verify.refresh_extracts`, extract data
  sources that were updated get a refresh, and the workflow polls the jobs.

Functions (one package, `tableau_rotator.serverless.handlers`): `start`,
`resolve_version`, `load_targets`, `update_connection`, `summarize`,
`start_refresh`, `poll_refresh`. Python, boto3 + requests. The ASL is
[`statemachine/rotation_sync.asl.json.tftpl`](statemachine/rotation_sync.asl.json.tftpl).

### Deploy (Terraform)

The Terraform in [`infra/terraform`](infra/terraform) is one root module with
no per-environment folders. The environment comes from whoever runs it: CI sets
the AWS credentials, region, state backend and a tfvars file.

1. Store a Tableau personal access token as a secret:
   `{"name": "<pat name>", "secret": "<pat secret>"}`. The PAT's user needs
   Write on the content (and site admin for Query Job if you use refresh
   verification). See "Tableau permissions" below.
2. Run `tableau-rotator discover` (CLI mode) once to get the site id and check
   which connections match.
3. Write your tfvars from
   [`infra/terraform/examples/terraform.tfvars.example`](infra/terraform/examples/terraform.tfvars.example).
   `destinations` uses the same config schema as the CLI, plus
   `pat_secret_arn`; `aws.secret_id` must be the full secret ARN.
4. Build and deploy:

   ```bash
   make lambda-package                 # build/lambda.zip (ARCH=arm64 or x86_64)
   cd infra/terraform
   terraform init -backend-config=...  # your backend, from CI
   terraform plan -var-file=your.tfvars
   terraform apply -var-file=your.tfvars
   ```

5. Confirm the SNS email subscription(s).

What gets created: 7 Lambda functions with their log groups, a Standard state
machine (logging at ERROR, execution data excluded), an SNS topic, the
EventBridge rule and target, and four IAM roles:

| Role | Can do |
|---|---|
| start | `DescribeSecret` on the mapped secrets; `StartExecution` on this state machine; `DescribeExecution` on its executions |
| worker | `DescribeSecret` and `GetSecretValue` on the mapped secrets and the PAT secrets; `kms:Decrypt` via Secrets Manager only if you list keys |
| summarize | write its own logs |
| state machine | invoke the six workflow functions; publish to the one topic; log delivery |

No role can call `RotateSecret` or write a secret.

### Manual start and retry

```bash
# deliver the current version by hand (prints the payload; add --apply to invoke)
tableau-rotator sfn-start --function tableau-rotator-start --secret-arn arn:aws:secretsmanager:... --apply
# after a PartialDelivery: retry only the connections that failed
tableau-rotator sfn-start --function tableau-rotator-start --retry-failed-from arn:aws:states:...:execution:... --apply
```

You can also invoke the start function with `{"secret_arn": "..."}`. Use a
new `attempt` number (the CLI does this for you) to run again for a version
that already has an execution.

### Testing locally with emulators

Nothing here touches a real AWS account or Tableau site.

- `make test`: unit tests. Lambda handlers run against moto (in-process) and
  the dummy Tableau server ([`tools/fake_tableau`](tools/fake_tableau/server.py)).
- `make e2e`: **Docker + LocalStack.** Starts LocalStack, builds the Lambda
  package, applies the Terraform to LocalStack, runs the dummy Tableau on your
  machine (Lambda containers reach it at `host.docker.internal:8090`), and runs
  the scenarios below, sending the `RotationSucceeded` event through
  EventBridge. `make localstack-down` stops it. `KEEP=1` leaves the stack up.
- `make e2e-local`: **no Docker.** moto server (Secrets Manager, SNS, SQS,
  EventBridge) + AWS Step Functions Local running the real ASL, with its Lambda
  endpoint pointed at a small Lambda Invoke shim
  ([`e2e/lambda_shim.py`](e2e/lambda_shim.py)) that runs the real handlers.
  Needs Java 11+ and `SFN_LOCAL_JAR=/path/to/StepFunctionsLocal.jar`
  (from https://s3.amazonaws.com/stepfunctionslocal/StepFunctionsLocal.zip).
- `make e2e-terraform-moto`: `terraform apply` and `destroy` against moto
  server, then checks the deployed state machine, functions, rule and roles.
- `make tf-check`: `terraform fmt -check` and `validate`.

Scenarios (shared by both e2e runners, [`e2e/scenarios.py`](e2e/scenarios.py)):

1. Happy path: rotation, all 4 matching connections get the new password,
   non-matching and `sqlproxy` connections untouched, 2 extract refreshes
   succeed, SNS summary sent, password absent from execution history.
2. Idempotent re-run: the same event and a manual start for the same version
   are duplicates; no new execution, no Tableau writes.
3. Partial failure then retry: one connection returns a single 500 and is
   recovered by Step Functions Retry; another always returns 500 and is
   recorded as failed (`PartialDelivery`, SNS notice). Retrying only the
   failed key succeeds with exactly one Tableau write.
4. Wrong site: sign-in reports another site id; the execution fails with
   `WrongDestinationError` before any write.
5. Stale version: a start for a version that is no longer `AWSCURRENT` is refused.

The dummy Tableau can inject failures (`failures`, `wrong_site`, `auth_type`
mismatch, job duration and finish code) through `POST /_admin/config`; see its
module docstring.

## Local CLI mode

```
discover ─► check ─► rotate --apply
                        │
                        ├─ take a per-secret file lock; refuse if a previous run is unfinished
                        ├─ sign in to Tableau, confirm site id, find matching connections
                        ├─ journal the request, call RotateSecret with our own version id
                        ├─ poll until exactly that version is AWSCURRENT (or time out)
                        ├─ read it; refuse if the secret did not actually change
                        ├─ update each connection, journaling each result
                        └─ optional: run extract refreshes and wait for the jobs
                     
partial failure ─► sync --version-id V --apply   (no new rotation; only unfinished connections)
done            ─► confirm --version-id V --verified
```

A connection matches when its type, server address and username equal the
values under `tableau.match` (case-insensitive). Workbook links to published
data sources (`sqlproxy`) are skipped; update the published data source
instead.

Every Tableau write is one plain REST call. By default (`"update_mode": "single"`):

```
PUT /api/{ver}/sites/{site}/datasources/{ds}/connections/{conn}
PUT /api/{ver}/sites/{site}/workbooks/{wb}/connections/{conn}
{"connection": {"userName": "...", "password": "...", "embedPassword": "true"}}
```

These are [Update Data Source Connection](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_data_sources.htm#update_data_source_connection)
and Update Workbook Connection. With `"update_mode": "bulk"` (API 3.27+) the
plural methods, Update Data Source Connections and Update Workbook Connections,
send one request per data source or workbook with a `connectionLuids` list.
In bulk mode a failed request counts as a failure for every connection in it,
and `sync` retries the whole item. `userName` is sent only when the secret
holds a username. The database server address and port are never changed.

See [docs/tableau-api-notes.md](docs/tableau-api-notes.md) for the API details.

## Quick start

```bash
pip install .                    # from a checkout; not yet on PyPI. Runtime deps: boto3, requests
tableau-rotator demo             # offline: simulated AWS + Tableau, no credentials
```

The demo discovers connections, does a dry run, rotates with one Tableau
update forced to fail, shows that a second rotation is refused, recovers with
`sync`, and checks that the journal contains no passwords, usernames or ARNs.

Real use:

```bash
cp examples/config.example.json prod.json      # edit; it holds no secrets
export TABLEAU_READ_PAT_NAME=... TABLEAU_READ_PAT_SECRET=...
tableau-rotator validate prod.json
tableau-rotator discover prod.json             # prints the site id for expected_site_id
export TABLEAU_PAT_NAME=... TABLEAU_PAT_SECRET=...
tableau-rotator check prod.json
tableau-rotator rotate prod.json               # dry run
tableau-rotator rotate prod.json --apply
tableau-rotator status prod.json
tableau-rotator confirm prod.json --version-id <id> --verified
```

`python -m tableau_rotator` works the same as `tableau-rotator`.

## Commands

| Command | Writes? | AWS access | What it does |
|---|---|---|---|
| `validate CFG...` | no | none | Checks configs offline, and flags configs that share a secret, a name, or a Tableau connection. |
| `discover CFG` | no | none | Lists matching connections and the site id. Uses the read PAT if configured. |
| `check CFG` | no | DescribeSecret | Rotation configured, no stuck `AWSPENDING`, right site, connections found, no open operation. |
| `rotate CFG [--apply]` | with `--apply` | Describe, Get, Rotate | Full run. Without `--apply` it is `check` plus the plan. |
| `sync CFG --version-id V [--apply]` | with `--apply` | Describe, Get | Delivers an existing `AWSCURRENT` version. Refuses if V is no longer current. `--force-all` re-sends to every connection. |
| `status CFG [--json]` | no | none | Shows journal entries for this secret. |
| `confirm CFG --version-id V --verified\|--abandoned` | journal only | none | Closes an operation so the next rotation can run. |
| `sfn-start [--secret-arn A \| --retry-failed-from EXEC] [--apply]` | with `--apply` | lambda:InvokeFunction (+ Step Functions read for retry) | Serverless mode: start the deployed workflow by hand, or retry only failed connections. |
| `demo` | no | none | Offline walkthrough. |

`rotate` and `sync` accept `--verify` / `--no-verify` (override
`tableau.verify.refresh_extracts`).
Exit codes: 2 config, 3 lock held, 4 unfinished operation, 5 rotation, 6
timeout, 7 stale version, 8 unchanged value, 9 Tableau, 10 wrong site, 11
partial delivery.

## Configuration

See [`examples/config.example.json`](examples/config.example.json). Notes:

- `aws.secret_id`: ARN or name. The secret must already have rotation set up
  (a rotation Lambda or managed rotation). This tool triggers it; it does not
  change the database password itself.
- `credential`: the secret is JSON with `password` and optional `username`
  keys by default. If the secret has a username, it is sent to Tableau along
  with the password, so alternating-user rotation works if all usernames are
  listed in `tableau.match.usernames`. `"format": "plaintext"` is for secrets
  that store only the password.
- `tableau.expected_site_id` is required for `--apply`. Sign-in to any other
  site is refused.
- `tableau.expected_connection_count`: if set, a run stops before rotating
  when discovery finds a different number.
- `tableau.pins`: list exact `{content_type, content_id, connection_id}`
  targets instead of searching the whole site. A pin that no longer matches
  `tableau.match` stops the run.
- `tableau.api_version` defaults to `3.22`. `update_mode: "bulk"` and the
  experimental key-pair mode need `3.27`+, and the config is rejected otherwise.
- `tableau.update_mode`: `single` (default, one call per connection) or `bulk`.
- `state_dir` holds the journal and lock files. Relative paths are resolved
  against the config file.

## AWS permissions

Rotate/sync (`examples/iam-rotate-policy.json`):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["secretsmanager:DescribeSecret", "secretsmanager:GetSecretValue", "secretsmanager:RotateSecret"],
    "Resource": "arn:aws:secretsmanager:REGION:ACCOUNT:secret:NAME-??????"
  }]
}
```

`check` only needs `secretsmanager:DescribeSecret`
(`examples/iam-readonly-policy.json`). `discover` needs no AWS access. If the
secret uses a customer-managed KMS key, the rotate role also needs
`kms:Decrypt` on it for `GetSecretValue`. The rotation function's own
permissions are separate and unchanged.

## Tableau permissions

Personal access tokens have no scopes: a PAT acts with the site role and
content permissions of the user who created it. So least privilege means
choosing the right user for each token:

| Used by | Tableau calls | Needs |
|---|---|---|
| `discover` (read PAT) | Sign In, Query Data Sources / Workbooks, Query … Connections | Read (View) on the content |
| `check`, `rotate`, `sync` (write PAT) | the above + Update Data Source / Workbook Connection(s) | Write (Save) on the content, or site administrator |
| `--verify` | Update Data Source Now, Query Job | Refresh: owner, project leader or admin. Query Job: site or server administrator |

For reference, Tableau's JWT/connected-app scopes for these calls are
`tableau:content:read`, `tableau:datasources:update`,
`tableau:workbooks:update`, `tableau:tasks:run` and `tableau:jobs:read`.
This version signs in with PATs only.

## Snowflake key pairs (EXPERIMENTAL, unverified)

Password rotation is the supported path. Key-pair delivery is an experimental
mode, and it stays unverified until someone tests it against a real
non-production Tableau site.

What the documentation says: since API 3.27, Update Data Source / Workbook
Connection accepts `authenticationType` with the values `auth-user-pass`,
`oauth` and `auth-keypair`. The documented body attributes are
`serverAddress`, `serverPort`, `authenticationType`, `userName`, `password`
and `embedPassword`. **None of them is documented as carrying a private
key.** Tableau's help describes adding a Snowflake private key through
Saved Credentials in the web UI.

What this mode sends, for each connection:

```json
{"connection": {"authenticationType": "auth-keypair", "userName": "SVC_USER",
                "password": "-----BEGIN PRIVATE KEY-----...", "embedPassword": "true"}}
```

To turn it on:

```json
"credential": {
  "type": "snowflake_keypair",
  "experimental_keypair": true,
  "keypair_field": "password",
  "private_key_key": "private_key",
  "username_key": "username"
}
```

- `experimental_keypair: true` is required, and every run prints a warning.
- `keypair_field` picks the attribute that carries the PEM (default
  `password`). It cannot be one of the other documented attributes.
- `tableau.api_version` must be 3.27 or later.
- Encrypted keys are refused before any write, because there is no documented
  attribute for a passphrase. Use an unencrypted PKCS#8 key.
- If Tableau's response shows an `authenticationType` other than
  `auth-keypair`, that connection is counted as failed.

A 200 response does not prove that Tableau stored or used the key. Before
relying on this mode, test it on a non-production site: rotate, then run an
extract refresh (`--verify`) or open a live view. If Tableau ignores the key,
fall back to updating Saved Credentials by hand.

## Safety properties

- Every write needs `--apply`. Read-only commands never read the secret value.
- One run per secret at a time (OS file lock in `state_dir`).
- A new rotation is refused while an earlier one is pending, partially
  delivered, or delivered but not confirmed.
- The tool waits for the version id it requested, not for "whatever is
  current". It refuses an older version, and refuses a value that did not change.
- Each Tableau result is journaled as it happens, so a crash mid-delivery
  leaves an accurate record for `sync`.
- `sync` refuses to deliver an operation to a different server or site than
  the one it started on.
- HTTP redirects from Tableau are refused, and `http://` URLs are rejected.

## Limitations

- Not yet tested against live Tableau Cloud, Tableau Server or a real AWS
  account. The e2e tests use emulators and a dummy Tableau that implements only
  the calls this tool makes, the way the REST reference documents them.
- `make e2e` (LocalStack) is written for your laptop but was not run during
  development of 0.3.0a1, because the build sandbox had no Docker. The
  Docker-free path (`make e2e-local`) and the Terraform apply against moto were
  run.
- Step Functions Local made `MaxAttempts` total attempts for a retried task.
  The AWS docs describe `MaxAttempts` as the number of retries, so AWS may try
  once more than the local run did. The tests only assert that a retry happened.
- The rule relies on Secrets Manager's `RotationSucceeded` CloudTrail event
  reaching EventBridge, with the secret ARN in
  `detail.additionalEventData.SecretId`. Check the rule's invocation metrics
  after your first test rotation. If nothing fires, start runs by hand with
  `sfn-start` until it does.
- Each `update_connection` call signs in to Tableau separately (one sign-in
  per connection, or per item in bulk mode). Large sites may hit rate limits;
  lower `max_concurrency` or use `bulk` mode.
- Retrying a `PartialDelivery` uses a new execution (`-rN`) with only the failed
  keys, not Step Functions redrive.
- `TR_DESTINATIONS_JSON` lives in the Lambda environment (4 KB limit). Fine
  for a handful of destinations; more would need SSM Parameter Store.
- CLI mode: the lock is per host, so two machines with separate state
  directories can still run at the same time.
- Verification only refreshes data sources with extracts. Live connections and
  workbook-embedded connections need a manual check.
- Discovery makes one REST call per data source and workbook. On large sites,
  use `project_names` or `pins`.
- Flows, virtual connections and Tableau Bridge are not handled.
- String secrets only (no `SecretBinary`).
- Key-pair mode is experimental and unverified (see above).

## Non-goals

- Browser automation, including driving Tableau's web UI to upload private keys
  to Saved Credentials. This project only makes documented REST calls.
- Changing the database password itself. Your Secrets Manager rotation function
  does that.

## Extending

Destinations implement a small protocol (`destinations/base.py`): `connect`,
`discover`, `deliver`, `verify`, `close`. Rotation, locking and journaling
don't change when you add one. Only Tableau is implemented.

## License

Apache-2.0. See [LICENSE](LICENSE).
