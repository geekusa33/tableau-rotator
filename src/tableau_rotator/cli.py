"""Command-line interface. Every write requires --apply; everything else is read-only."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from tableau_rotator import __version__
from tableau_rotator.aws import SecretsSource
from tableau_rotator.config import Config, find_duplicates, load_config
from tableau_rotator.destinations.tableau import TableauDestination
from tableau_rotator.engine import Engine, describe_target
from tableau_rotator.errors import RotatorError
from tableau_rotator.journal import Journal


def make_destination(cfg: Config) -> TableauDestination:
    return TableauDestination(
        cfg.tableau, credential_type=cfg.credential.type, keypair_field=cfg.credential.keypair_field
    )


def build_engine(cfg: Config) -> Engine:
    if cfg.credential.type == "snowflake_keypair":
        print(
            "WARNING: experimental key-pair mode. Tableau does not document which connection attribute carries "
            f"a private key; this run sends it in '{cfg.credential.keypair_field}'. Unverified: test on a "
            "non-production site first.",
            file=sys.stderr,
        )
    return Engine(cfg, SecretsSource(cfg.aws), make_destination(cfg))


def cmd_validate(args: argparse.Namespace) -> int:
    configs = [load_config(p) for p in args.config]
    for cfg in configs:
        t = cfg.tableau
        print(
            f"{cfg.path.name}: ok  name={cfg.name} credential={cfg.credential.type} "
            f"server={t.normalized_server} site='{t.site_content_url}' "
            f"match={t.match.connection_type}@{t.match.server_address} "
            f"({len(t.match.usernames)} username(s)){' pins=' + str(len(t.pins)) if t.pins else ''}"
        )
        if not t.expected_site_id:
            print("  warning: tableau.expected_site_id is not set; --apply will refuse until it is")
    problems = find_duplicates(configs)
    for p in problems:
        print(f"duplicate: {p}", file=sys.stderr)
    return 2 if problems else 0


def cmd_discover(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    dest = make_destination(cfg)
    engine = Engine(cfg, SecretsSource(cfg.aws), dest)
    targets = engine.discover()
    if args.json:
        print(
            json.dumps(
                {
                    "site_id": getattr(dest, "site_id", None),
                    "connections": [
                        {
                            "content_type": t.content_type,
                            "content_id": t.content_id,
                            "content_name": t.content_name,
                            "project": t.project_name,
                            "connection_id": t.connection_id,
                            "connection_type": t.connection_type,
                            "authentication_type": t.auth_type,
                            "has_extracts": t.has_extracts,
                        }
                        for t in targets
                    ],
                },
                indent=2,
            )
        )
        return 0
    print(f"site id: {getattr(dest, 'site_id', '?')}")
    print(f"{len(targets)} matching connection(s):")
    for t in targets:
        print("  " + describe_target(t))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    targets = build_engine(cfg).check()
    print(f"ready: rotation configured, site verified, {len(targets)} connection(s) match")
    return 0


def _verify_flag(args: argparse.Namespace) -> bool | None:
    return args.verify


def cmd_rotate(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    build_engine(cfg).rotate(apply=args.apply, verify=_verify_flag(args))
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    build_engine(cfg).sync(args.version_id, apply=args.apply, force_all=args.force_all, verify=_verify_flag(args))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    ops = Journal(cfg.state_dir, cfg.secret_ref).operations()
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "version_id": o.version_id,
                        "state": o.state,
                        "started_at": o.started_at,
                        "updated_at": o.updated_at,
                        "config_name": o.config_name,
                        "targets_done": len(o.done_targets),
                        "targets_failed": len(o.failed_targets),
                        "last_error": o.last_error,
                    }
                    for o in ops
                ],
                indent=2,
            )
        )
        return 0
    if not ops:
        print("no operations recorded")
        return 0
    for o in ops[-args.limit :]:
        flag = "OPEN " if o.is_open else "     "
        print(
            f"{flag}{o.version_id}  {o.state:<20} started {o.started_at}  updated {o.updated_at}  "
            f"done={len(o.done_targets)} failed={len(o.failed_targets)}"
            + (f"  last_error={o.last_error}" if o.last_error else "")
        )
    return 0


def cmd_confirm(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    engine = Engine(cfg, SecretsSource(cfg.aws), make_destination(cfg))
    state = engine.confirm(args.version_id, verified=args.verified, abandoned=args.abandoned, note=args.note or "")
    print(f"{args.version_id}: {state}")
    return 0


def cmd_sfn_start(args: argparse.Namespace) -> int:
    import boto3

    from tableau_rotator.serverless.manual import build_payload, failed_from_execution, invoke_start

    kwargs = {k: v for k, v in (("region_name", args.region), ("endpoint_url", args.endpoint_url)) if v}
    retry = None
    if args.retry_failed_from:
        retry = failed_from_execution(boto3.client("stepfunctions", **kwargs), args.retry_failed_from)
    payload = build_payload(args.secret_arn, args.version_id, retry)
    if not args.apply:
        print("dry run; would invoke", args.function, "with", json.dumps(payload))
        return 0
    result = invoke_start(boto3.client("lambda", **kwargs), args.function, payload)
    print(json.dumps(result, indent=2))
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    from tableau_rotator.demo import run_demo

    return run_demo(keep=args.keep)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tableau-rotator",
        description="Rotate an AWS Secrets Manager secret and push the new value to Tableau connections that use it.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("validate", help="check config files offline, including duplicates across files")
    s.add_argument("config", nargs="+")
    s.set_defaults(func=cmd_validate)

    s = sub.add_parser("discover", help="list matching Tableau connections (read-only, never reads the secret)")
    s.add_argument("config")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_discover)

    s = sub.add_parser("check", help="read-only readiness check (secret metadata, site, connections)")
    s.add_argument("config")
    s.set_defaults(func=cmd_check)

    def add_write_flags(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--apply", action="store_true", help="perform writes (default is a dry run)")
        g = sp.add_mutually_exclusive_group()
        g.add_argument(
            "--verify",
            dest="verify",
            action="store_true",
            default=None,
            help="run extract refreshes after delivery and wait for them",
        )
        g.add_argument("--no-verify", dest="verify", action="store_false")

    s = sub.add_parser("rotate", help="rotate the secret and deliver the new value")
    s.add_argument("config")
    add_write_flags(s)
    s.set_defaults(func=cmd_rotate)

    s = sub.add_parser("sync", help="deliver an existing AWSCURRENT version without rotating again")
    s.add_argument("config")
    s.add_argument("--version-id", required=True)
    s.add_argument("--force-all", action="store_true", help="update every connection, not just unfinished ones")
    add_write_flags(s)
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("status", help="show the local journal for this secret")
    s.add_argument("config")
    s.add_argument("--json", action="store_true")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("confirm", help="close an operation after checking downstream access")
    s.add_argument("config")
    s.add_argument("--version-id", required=True)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--verified", action="store_true")
    g.add_argument(
        "--abandoned",
        action="store_true",
        help="close an operation that will not be completed (e.g. a failed rotation)",
    )
    s.add_argument("--note", help="short note stored in the journal; do not put secrets here")
    s.set_defaults(func=cmd_confirm)

    s = sub.add_parser(
        "sfn-start",
        help="serverless mode: start the deployed Step Functions workflow by hand, or retry failed connections",
    )
    s.add_argument("--function", default="tableau-rotator-start", help="name of the deployed start function")
    s.add_argument("--secret-arn", help="secret to deliver (its AWSCURRENT version)")
    s.add_argument("--version-id", help="must equal the AWSCURRENT version; refused otherwise")
    s.add_argument("--retry-failed-from", metavar="EXECUTION_ARN", help="retry only the connections that failed")
    s.add_argument("--region")
    s.add_argument("--endpoint-url", help="AWS endpoint (emulators only)")
    s.add_argument("--apply", action="store_true", help="actually invoke (otherwise print the payload)")
    s.set_defaults(func=cmd_sfn_start)

    s = sub.add_parser("demo", help="offline walkthrough with simulated AWS and Tableau (no credentials)")
    s.add_argument("--keep", action="store_true", help="keep the temporary state directory")
    s.set_defaults(func=cmd_demo)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except RotatorError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("interrupted; run `status` to see where the operation stopped", file=sys.stderr)
        return 130
