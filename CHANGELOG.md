# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[semantic versioning](https://semver.org/) with PEP 440 pre-release tags.

## [0.3.0a1] - unreleased

Serverless restructure. The CLI is unchanged and stays for local development and manual syncs.

### Added
- AWS Step Functions (Standard) workflow: ResolveVersion -> LoadTargets -> Map(UpdateConnection with
  Retry/Catch) -> Summarize -> optional StartRefresh / Wait / PollRefresh -> SNS summary or failure.
  ASL in `statemachine/rotation_sync.asl.json.tftpl`.
- Lambda handlers (`tableau_rotator.serverless`): start, resolve_version, load_targets, update_connection,
  summarize, start_refresh, poll_refresh. Tableau PAT read from Secrets Manager. Secret values never enter
  execution input/output. A version that is no longer AWSCURRENT is refused at start and before each write.
- EventBridge rule on Secrets Manager `RotationSucceeded` (via CloudTrail) for the mapped secret ARNs, plus
  manual start. Execution name = secret fingerprint + version id, so duplicates are no-ops.
- Terraform (`infra/terraform`): one root module, environment injected by variables/CI; least-privilege roles
  (no role can rotate or write a secret); configurable AWS endpoint and Tableau base URL for emulators.
- `tableau-rotator sfn-start` for manual starts and retrying only the failed connections.
- Dummy Tableau REST server (`tools/fake_tableau`) with failure injection.
- End-to-end tests: `make e2e` (LocalStack, Docker), `make e2e-local` (moto server + Step Functions Local +
  Lambda shim, no Docker), `make e2e-terraform-moto` (Terraform apply/destroy against moto).
- Docs: `docs/setup.md` (step-by-step setup, testing on one connection, troubleshooting, teardown) and
  `docs/architecture.md` (Mermaid flow, sequence and failure/retry diagrams).

## [0.2.0a1] - unreleased

First public alpha.

### Added
- `rotate`: calls `RotateSecret` with a client-generated `ClientRequestToken`, waits until that exact
  version is `AWSCURRENT`, refuses if another version wins or the secret material did not change,
  then updates every matching Tableau data source and workbook connection over the REST API.
- `discover` and `check`: read-only. `discover` needs no AWS access; `check` reads secret metadata only.
- `sync --version-id`: delivers an existing `AWSCURRENT` version without rotating again, skipping
  connections already updated for that version.
- `status` and `confirm --verified | --abandoned`.
- Local journal (JSON Lines, mode 0600) with fingerprints instead of usernames, ARNs and content ids.
- Per-secret OS file lock; a new rotation is refused while an earlier one is open.
- Wrong-site protection (`expected_site_id`), redirect refusal, expected connection count, pinned
  connections with drift detection, duplicate detection across config files.
- Optional extract-refresh verification (Update Data Source Now + Query Job).
- `tableau.update_mode: "bulk"`: uses the plural Update Data Source Connections / Update Workbook
  Connections methods (API 3.27+), one request per item.
- EXPERIMENTAL, unverified Snowflake key-pair mode: sends `authenticationType="auth-keypair"` and the PEM in
  a configurable attribute (default `password`). It needs `experimental_keypair: true` and API 3.27+, and
  refuses encrypted keys.
- Offline `demo` command.
