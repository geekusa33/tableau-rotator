"""Orchestration: lock, journal, rotate, wait, deliver, verify.

Order of a ``rotate --apply`` run:

1. Take the per-secret file lock and refuse if the journal has an open operation.
2. Sign in to the destination and check it is the expected server and site.
3. Discover the target connections (and check the expected count) *before* rotating,
   so a misconfigured destination is caught while the old credential still works.
4. Check the secret has rotation configured and no stuck AWSPENDING version.
5. Journal the request, then call RotateSecret with our own ClientRequestToken.
6. Poll until exactly that version is AWSCURRENT (timeout, or fail if another version wins).
7. Read that version, refuse if the secret material did not change.
8. Update every target, journaling each result as it happens.
9. Optionally run extract refreshes and poll the jobs.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from tableau_rotator import journal as states
from tableau_rotator.aws import SecretsSource
from tableau_rotator.config import Config
from tableau_rotator.credential import Credential, parse_secret_string
from tableau_rotator.destinations.base import DeliveryResult, Destination, Target, VerificationResult
from tableau_rotator.errors import (
    PartialDeliveryError,
    RotationError,
    RotationTimeoutError,
    StaleVersionError,
    UnchangedValueError,
    UnsafeStateError,
    WrongDestinationError,
)
from tableau_rotator.journal import Journal
from tableau_rotator.lock import FileLock

Printer = Callable[[str], None]


@dataclass
class RunResult:
    version_id: str | None
    state: str
    targets: list[Target] = field(default_factory=list)
    results: list[DeliveryResult] = field(default_factory=list)
    verification: VerificationResult | None = None


def describe_target(t: Target) -> str:
    project = f"{t.project_name}/" if t.project_name else ""
    extract = " [extract]" if t.has_extracts else ""
    return f"{t.content_type:<10} {project}{t.content_name or t.content_id}  conn={t.connection_id}{extract}"


class Engine:
    def __init__(
        self,
        cfg: Config,
        source: SecretsSource,
        destination: Destination,
        out: Printer = print,
        token_factory: Callable[[], str] = lambda: str(uuid.uuid4()),
    ) -> None:
        self.cfg = cfg
        self.source = source
        self.dest = destination
        self.out = out
        self.journal = Journal(cfg.state_dir, cfg.secret_ref)
        self.lock = FileLock(cfg.state_dir / "locks" / f"{cfg.secret_ref}.lock")
        self._token_factory = token_factory

    # -- journaling helper ------------------------------------------------
    def _log(self, event: str, version_id: str, destination_ref: str, **data: object) -> None:
        self.journal.append(
            event,
            version_id,
            config=self.cfg.raw_fingerprint,
            config_name=self.cfg.name,
            destination_ref=destination_ref,
            credential_type=self.cfg.credential.type,
            data=dict(data),
        )

    def _refuse_if_open(self) -> None:
        open_ops = self.journal.open_operations()
        if not open_ops:
            return
        op = open_ops[-1]
        other = (
            ""
            if op.config == self.cfg.raw_fingerprint
            else f" It was started by config '{op.config_name}' (a different or edited config file)."
        )
        hint = {
            states.ROTATION_PENDING: "Check the version in Secrets Manager, then run `sync --version-id` once it is "
            "AWSCURRENT, or `confirm --abandoned` if the rotation failed.",
            states.ROTATED: "Run `sync --version-id ... --apply` to deliver it.",
            states.DELIVERY_INCOMPLETE: "Run `sync --version-id ... --apply` to finish delivery.",
            states.DELIVERED: "Verify the connections, then run `confirm --version-id ... --verified`.",
        }[op.state]
        raise UnsafeStateError(f"operation {op.version_id} is still {op.state}.{other} {hint}")

    # -- read-only commands ----------------------------------------------
    def discover(self) -> list[Target]:
        try:
            self.dest.connect(write=False)
            return self.dest.discover()
        finally:
            self.dest.close()

    def check(self) -> list[Target]:
        """Read-only readiness check. Reads secret metadata, never the value."""
        problems = []
        desc = self.source.describe()
        problems += self.source.rotation_problems(desc)
        try:
            self.dest.connect(write=True)
            targets = self.dest.discover()
            check_count = getattr(self.dest, "check_expected_count", None)
            if check_count:
                check_count(targets)
        finally:
            self.dest.close()
        if not targets:
            problems.append("no matching Tableau connections found")
        for op in self.journal.open_operations():
            problems.append(f"open operation {op.version_id} is {op.state}")
        if problems:
            raise RotationError("not ready: " + "; ".join(problems))
        return targets

    # -- rotate -----------------------------------------------------------
    def rotate(self, *, apply: bool, verify: bool | None = None) -> RunResult:
        if not apply:
            targets = self.check()
            self.out(f"dry run: would rotate the secret and update {len(targets)} connection(s):")
            for t in targets:
                self.out("  " + describe_target(t))
            return RunResult(None, "dry_run", targets)

        with self.lock:
            self._refuse_if_open()
            identity = self.dest.connect(write=True)
            try:
                targets = self.dest.discover()
                check_count = getattr(self.dest, "check_expected_count", None)
                if check_count:
                    check_count(targets)
                if not targets:
                    raise RotationError(
                        "no matching Tableau connections found; nothing would receive the "
                        "new credential, so the secret was not rotated"
                    )

                desc = self.source.describe()
                problems = self.source.rotation_problems(desc)
                if problems:
                    raise RotationError("cannot rotate: " + "; ".join(problems))
                previous_id = self.source.current_version_id(desc)
                previous_raw, _ = self.source.get_value(previous_id)
                previous = parse_secret_string(previous_raw, self.cfg.credential)
                del previous_raw

                token = self._token_factory()
                self._log(
                    "rotation_requested", token, identity, previous_version_id=previous_id, targets_total=len(targets)
                )
                try:
                    self.source.rotate(token)
                except RotationError as exc:
                    # The call may have reached AWS even though we saw an error (e.g. a dropped
                    # connection). If our version exists, keep the operation open instead of closing it.
                    try:
                        started = bool(self.source.stages_of(token))
                    except RotationError:
                        started = True  # cannot tell; stay on the safe side
                    if started:
                        self._log("rotation_timeout", token, identity, error="rotate_call_interrupted")
                        raise RotationError(
                            f"{exc}, but version {token} may exist. Check it in Secrets Manager; when it is "
                            f"AWSCURRENT run: tableau-rotator sync {self.cfg.path.name} --version-id {token} "
                            "--apply (or `confirm --abandoned` if it never completes)"
                        ) from None
                    self._log("rotation_failed", token, identity, error="rotate_call_failed")
                    raise
                self.out(f"rotation requested: version {token}")
                try:
                    self.source.wait_until_current(token, previous_id)
                except RotationTimeoutError as exc:
                    self._log("rotation_timeout", token, identity, error="timeout")
                    raise RotationTimeoutError(
                        f"{exc}. Nothing was sent to Tableau. When the version is AWSCURRENT, run: "
                        f"tableau-rotator sync {self.cfg.path.name} --version-id {token} --apply"
                    ) from None
                except StaleVersionError as exc:
                    self._log("rotation_failed", token, identity, error="superseded")
                    raise StaleVersionError(f"{exc}. Nothing was sent to Tableau.") from None
                self._log("rotation_current", token, identity)
                self.out(f"version {token} is AWSCURRENT")

                credential = self._read_version(token)
                if credential.same_secret_as(previous):
                    self._log("unchanged_value", token, identity, reason="secret material identical")
                    raise UnchangedValueError(
                        "the new AWSCURRENT value has the same secret material as the previous one; the "
                        "rotation function did not change it. Nothing was sent to Tableau."
                    )
                return self._deliver(token, identity, credential, targets, skip=set(), verify=verify)
            finally:
                self.dest.close()

    def _read_version(self, version_id: str) -> Credential:
        raw, stages = self.source.get_value(version_id)
        if "AWSCURRENT" not in stages:
            raise StaleVersionError(f"version {version_id} is no longer AWSCURRENT")
        return parse_secret_string(raw, self.cfg.credential)

    def _deliver(
        self,
        version_id: str,
        identity: str,
        credential: Credential,
        targets: list[Target],
        skip: set[str],
        verify: bool | None,
    ) -> RunResult:
        todo = [t for t in targets if t.ref not in skip]
        if skip:
            self.out(f"{len(targets) - len(todo)} connection(s) already updated for this version; skipping")

        def record(r: DeliveryResult) -> None:
            if r.ok:
                self._log("target_updated", version_id, identity, target=r.target.ref)
                self.out(f"  updated  {describe_target(r.target)}")
            else:
                self._log(
                    "target_failed",
                    version_id,
                    identity,
                    target=r.target.ref,
                    error=(r.code or "error"),
                    http_status=r.http_status,
                )
                self.out(f"  FAILED   {describe_target(r.target)}: {r.error}")

        results = self.dest.deliver(credential, todo, record)
        failed = [r for r in results if not r.ok]
        done = len(targets) - len(failed)
        if failed:
            self._log(
                "delivery_incomplete",
                version_id,
                identity,
                targets_total=len(targets),
                targets_done=done,
                targets_failed=len(failed),
            )
            raise PartialDeliveryError(
                f"{len(failed)} of {len(targets)} connection(s) were not updated. The secret is already "
                f"rotated; do not rotate again. Fix the cause, then run: tableau-rotator sync "
                f"{self.cfg.path.name} --version-id {version_id} --apply"
            )
        self._log("delivered", version_id, identity, targets_total=len(targets), targets_done=done)
        self.out(f"delivered version {version_id} to {len(targets)} connection(s)")

        run_verify = self.cfg.tableau.verify.refresh_extracts if verify is None else verify
        result = RunResult(version_id, states.DELIVERED, targets, results)
        if run_verify:
            v = self.dest.verify(targets)
            result.verification = v
            if v.ok and v.skipped == 0:
                self._log("verified", version_id, identity, jobs=v.checked)
                result.state = states.VERIFIED
                self.out(f"verified: {v.checked} extract refresh job(s) succeeded")
            else:
                for f in v.failures:
                    self.out(f"  verification: {f}")
                if v.note:
                    self.out(f"  verification: {v.note}")
                if v.ok and v.skipped:
                    self.out(
                        f"  {v.checked} refresh job(s) succeeded; {v.skipped} item(s) have no extract "
                        "and need a manual check"
                    )
        if result.state != states.VERIFIED:
            self.out(
                f"next: check the dashboards, then run: tableau-rotator confirm {self.cfg.path.name} "
                f"--version-id {version_id} --verified"
            )
        return result

    # -- sync (redeliver an existing version) -----------------------------
    def sync(self, version_id: str, *, apply: bool, force_all: bool = False, verify: bool | None = None) -> RunResult:
        with self.lock:
            op = self.journal.get(version_id)
            if op is not None and not op.is_open and not force_all:
                raise UnsafeStateError(
                    f"operation {version_id} is {op.state}; nothing to sync (use --force-all to push it again anyway)"
                )
            self.source.assert_current(version_id)
            others = [o for o in self.journal.open_operations() if o.version_id != version_id]
            if others:
                raise UnsafeStateError(f"another operation ({others[-1].version_id}) is open; finish that first")

            identity = self.dest.connect(write=apply)
            try:
                if op is not None and op.destination_ref and op.destination_ref != identity:
                    raise WrongDestinationError(
                        f"operation {version_id} was started against a different Tableau server or site; "
                        "refusing to deliver it here"
                    )
                targets = self.dest.discover()
                check_count = getattr(self.dest, "check_expected_count", None)
                if check_count:
                    check_count(targets)
                skip = set() if (force_all or op is None) else set(op.done_targets)
                if not apply:
                    todo = [t for t in targets if t.ref not in skip]
                    self.out(
                        f"dry run: version {version_id} is AWSCURRENT; would update {len(todo)} of "
                        f"{len(targets)} connection(s):"
                    )
                    for t in todo:
                        self.out("  " + describe_target(t))
                    return RunResult(version_id, "dry_run", targets)
                if op is None or op.state == states.ROTATION_PENDING:
                    # Not started by this tool, or the original run stopped while waiting.
                    self._log("rotation_current", version_id, identity, mode="sync")
                credential = self._read_version(version_id)
                if op is None or op.state in (states.ROTATION_PENDING, states.ROTATED):
                    self._refuse_if_same_as_previous(version_id, identity, credential)
                return self._deliver(version_id, identity, credential, targets, skip, verify)
            finally:
                self.dest.close()

    def _refuse_if_same_as_previous(self, version_id: str, identity: str, credential: Credential) -> None:
        stages = self.source.describe().get("VersionIdsToStages", {})
        prev = next((v for v, st in stages.items() if "AWSPREVIOUS" in st and v != version_id), None)
        if prev is None:
            return
        raw, _ = self.source.get_value(prev)
        if parse_secret_string(raw, self.cfg.credential).same_secret_as(credential):
            self._log("unchanged_value", version_id, identity, reason="same as AWSPREVIOUS")
            raise UnchangedValueError(
                f"version {version_id} has the same secret material as AWSPREVIOUS; nothing was sent to Tableau"
            )

    # -- confirm / status -------------------------------------------------
    def confirm(self, version_id: str, *, verified: bool, abandoned: bool, note: str = "") -> str:
        if verified == abandoned:
            raise UnsafeStateError("pass exactly one of --verified or --abandoned")
        with self.lock:
            op = self.journal.get(version_id)
            if op is None:
                raise UnsafeStateError(f"no journal record for version {version_id}")
            if verified and op.state != states.DELIVERED:
                raise UnsafeStateError(
                    f"operation {version_id} is {op.state}; only a delivered operation can be confirmed as verified"
                )
            if abandoned and not op.is_open:
                raise UnsafeStateError(f"operation {version_id} is already closed ({op.state})")
            event = "confirmed" if verified else "abandoned"
            self._log(event, version_id, op.destination_ref, note=note[:200] if note else "")
            return states.VERIFIED if verified else states.ABANDONED
