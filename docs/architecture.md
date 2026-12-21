# Architecture

How the serverless mode delivers a rotated Secrets Manager version to Tableau,
and what happens when part of it fails. For setup, see [setup.md](setup.md).

> **Status: alpha (0.3.0a1).** Tested only against AWS emulators (moto, AWS
> Step Functions Local, LocalStack) and a dummy Tableau REST server, not yet
> against a real AWS account or a live Tableau site.

## Overall flow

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

Components (all in `infra/terraform`, one Lambda package
`tableau_rotator.serverless.handlers`):

| Piece | Role |
|---|---|
| EventBridge rule `<prefix>-rotation-succeeded` | Matches `RotationSucceeded` (AWS Service Event via CloudTrail) where `detail.additionalEventData.SecretId` is one of the mapped secret ARNs. Target retry: up to 8 attempts within 1 hour. |
| `start` function | Resolves `AWSCURRENT`, builds the deterministic execution name, starts the state machine or reports a duplicate. Also the manual entry point (`sfn-start`). |
| State machine `<prefix>-sync` (Standard) | `ResolveVersion` → `LoadTargets` → `UpdateConnections` (Map) → `Summarize` → `CheckResults` → optional refresh loop → SNS → Succeed/Fail. Logging at ERROR, execution data excluded. |
| Workflow functions | `resolve_version`, `load_targets`, `update_connection`, `summarize`, `start_refresh`, `poll_refresh`. |
| SNS topic `<prefix>-notifications` | Delivered, refreshed, partial, refresh failed, and execution failed messages. |

The ASL is
[`statemachine/rotation_sync.asl.json.tftpl`](../statemachine/rotation_sync.asl.json.tftpl).

## One rotation sync, step by step

```mermaid
sequenceDiagram
    autonumber
    participant SM as Secrets Manager
    participant EB as EventBridge
    participant ST as start Lambda
    participant SF as Step Functions<br/>(rotation sync)
    participant W as Workflow Lambdas
    participant TB as Tableau REST API
    participant SN as SNS

    SM->>EB: RotationSucceeded (CloudTrail), SecretId = mapped ARN
    EB->>ST: invoke with the event
    ST->>SM: DescribeSecret: find AWSCURRENT version V
    ST->>ST: name = tr-{secret fingerprint}-{V}
    ST->>SF: DescribeExecution(name)
    alt execution already exists
        SF-->>ST: found
        ST-->>EB: status "duplicate" (nothing else happens)
    else new version
        ST->>SF: StartExecution(name, {secret_arn, version_id, attempt, only_connections})
        SF->>W: ResolveVersion
        W->>SM: DescribeSecret: is V still AWSCURRENT?
        SF->>W: LoadTargets
        W->>SM: GetSecretValue(PAT secret)
        W->>TB: Sign In, check site id = expected_site_id
        W->>TB: Query data sources / workbooks and their connections
        W-->>SF: work items (ids and connection keys only)
        par Map, up to max_concurrency
            SF->>W: UpdateConnection(item)
            W->>SM: DescribeSecret: V still AWSCURRENT?
            W->>SM: GetSecretValue(secret, VersionId = V)
            W->>SM: GetSecretValue(PAT secret)
            W->>TB: Sign In, PUT .../connections/{id} (userName, password, embedPassword)
            TB-->>W: 200
            W-->>SF: {keys, ok: true}
        end
        SF->>W: Summarize (counts, failed keys, message)
        opt verify.refresh_extracts and no failures
            SF->>W: StartRefresh
            W->>TB: Update Data Source Now (extract refresh)
            loop until jobs finish or refresh_max_polls
                SF->>SF: Wait refresh_poll_seconds
                SF->>W: PollRefresh
                W->>TB: Query Job
            end
        end
        SF->>SN: Publish summary (delivered / refreshed)
    end
```

What never leaves a Lambda: the secret value and the PAT. State input and
output carry only ARNs, version ids, Tableau ids and connection keys
(`content_type/content_id/connection_id`), so execution history and SNS
messages contain no secrets. Error text from Tableau is scrubbed of the secret
before it is raised.

## Failure, retry and idempotency

```mermaid
flowchart TD
    EV[RotationSucceeded event<br/>or manual sfn-start] --> NAME["start: name =<br/>tr-{secret fp}-{version id}[-rN]"]
    NAME --> EXISTS{execution with<br/>this name exists?}
    EXISTS -->|yes| DUP[return 'duplicate'<br/>no new execution,<br/>no Tableau writes]
    EXISTS -->|no| RUN[StartExecution]

    RUN --> RV{ResolveVersion:<br/>still AWSCURRENT?}
    RV -->|no| STALE[StaleVersionError] --> NF[SNS: execution failed] --> FAIL1((Fail:<br/>RotationSyncFailed))
    RV -->|yes| LT{LoadTargets:<br/>site id matches,<br/>connections found?}
    LT -->|wrong site| WD[WrongDestinationError<br/>before any write] --> NF
    LT -->|none / count off| NT[NoTargetsError / config error] --> NF
    LT -->|ok| MAP

    subgraph MAP [Map: one iteration per connection or bulk item]
        UC[UpdateConnection] -->|5xx, 429, network:<br/>TableauRetryableError| RETRY[Retry with backoff<br/>retry_interval_seconds x2,<br/>retry_max_attempts]
        RETRY --> UC
        UC -->|200| OKI[ok: true]
        UC -->|other error, or retries used up| CATCH[Catch → RecordFailure<br/>ok: false, error, keys]
        UC -->|version no longer current| CATCH
    end

    MAP --> SUM[Summarize]
    SUM -->|failed > 0| NP[SNS: partial delivery<br/>lists failed keys] --> PD((Fail:<br/>PartialDelivery))
    SUM -->|all ok| DONE[SNS: delivered / refresh loop] --> OK((Succeed))

    PD -. operator fixes cause .-> RTRY["sfn-start --retry-failed-from EXECUTION_ARN"]
    RTRY --> READ[read failed_keys from the<br/>Summarize output in<br/>execution history]
    READ --> NEW["start with attempt = N+1,<br/>only_connections = failed keys<br/>name ends in -r(N+1)"]
    NEW --> EXISTS
```

How each guarantee is implemented:

- **Idempotency.** The execution name is `tr-<secret fingerprint>-<version id>`,
  plus `-rN` for retry attempt N > 1. Step Functions rejects a second execution
  with the same name, and `start` checks for it first with `DescribeExecution`.
  A repeated EventBridge delivery, a second event for the same version, or a
  manual start for a version already delivered returns `"duplicate"` and makes
  no Tableau writes. Execution history takes the place of the CLI's local
  journal and lock.
- **Never push an older password.** `start`, `ResolveVersion` and every
  `UpdateConnection` confirm that the version is still `AWSCURRENT`. If a newer
  rotation has won, the call fails with `StaleVersionError`.
- **One bad connection does not stop the rest.** Retryable Tableau errors (5xx,
  429, network) raise `TableauRetryableError` and are retried by Step Functions
  with exponential backoff. Anything else, or a retryable error that runs out of
  attempts, is caught inside the Map iteration and recorded as
  `{ok: false, error, keys}`. The other iterations carry on.
- **Partial delivery is visible.** `Summarize` counts results. With any failure
  the execution sends an SNS "partial delivery" message listing the failed keys
  and the retry command, then ends as `PartialDelivery`. Extract refreshes run
  only when every connection succeeded.
- **Retry only what failed.** `tableau-rotator sfn-start --retry-failed-from
  <execution-arn> --apply` reads the original input and the `failed_keys` from
  that execution's `Summarize` output, then invokes `start` with the same
  version, `attempt + 1`, and `only_connections` set to the failed keys. That
  is a new execution (`-r2`, `-r3`, ...), not a Step Functions redrive. If one
  of those keys no longer matches the config, `LoadTargets` stops with
  `NoTargetsError`.
- **Bulk mode.** With `update_mode: "bulk"` one Map item covers all matching
  connections of one data source or workbook, so a failure marks every
  connection in that item as failed, and a retry resends the whole item.
- **Errors outside the Map** (`ResolveVersion`, `LoadTargets`, `Summarize`,
  the refresh states) go to `NotifyFailure`, which publishes the error and
  cause to SNS and ends as `RotationSyncFailed`. A failed extract refresh ends
  as `RefreshFailed` after the connections were already updated.

## CLI mode, for comparison

The local CLI does the same delivery from one machine, with a file lock per
secret and a journal in `state_dir` instead of Step Functions. It also
triggers the rotation itself (`RotateSecret` with its own version id) and
waits for exactly that version to go live. Recovery is `sync --version-id V
--apply`, which only updates connections the journal does not show as done.
See the README's "Local CLI mode" section.
