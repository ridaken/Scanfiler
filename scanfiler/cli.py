"""Command-line interface: init | plan | apply | run | loop | undo | status."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import __version__
from .config import Config, load_config
from .templates import DEFAULT_CONFIG

DEFAULT_CONFIG_PATH = "config.yaml"
DEFAULT_PROPOSALS_PATH = "proposals.jsonl"


def _load(args) -> Config:
    if not hasattr(args, "loaded_config"):
        args.loaded_config = load_config(args.config)
    return args.loaded_config


def _make_client(cfg: Config):
    from .ai.client import make_client

    return make_client(cfg.ai)


def _stats_line(stats) -> str:
    return (
        f"sent={stats.sent} proposed={stats.proposed} unsorted={stats.unsorted} "
        f"skipped_seen={stats.skipped_seen} "
        f"skipped_criteria={stats.skipped_selection + stats.skipped_no_content} "
        f"errors={stats.errors}"
    )


def cmd_init(args) -> int:
    dest = Path(args.config)
    if dest.exists():
        print(f"{dest} already exists — not overwriting.")
        return 1
    dest.write_text(DEFAULT_CONFIG, encoding="utf-8")
    print(f"Wrote {dest}. Edit paths.inbox_dir / library_dir and ai.* before running.")
    return 0


def cmd_plan(args) -> int:
    return _cycle(_load(args), args, automatic=False)


def _print_result(result, tag="") -> int:
    for message in result.messages:
        print(message)
    print(f"{tag}run={result.run_id} applied={result.applied} "
          f"skipped={result.skipped} errors={result.errors}")
    return int(bool(result.errors))


def cmd_apply(args) -> int:
    from .apply import apply_proposals
    from .ledger import open_ledger
    from .proposals import read_proposals

    cfg = _load(args)
    proposals = list(read_proposals(args.proposals))
    with open_ledger(cfg.logging.ledger_db, preview=args.dry_run) as ledger:
        result = apply_proposals(cfg, proposals, ledger, dry_run=args.dry_run)
    return _print_result(result, "[dry-run] " if args.dry_run else "")


def _cycle(cfg: Config, args, *, automatic: bool) -> int:
    from contextlib import nullcontext

    from .apply import apply_proposals
    from .ledger import open_ledger
    from .pipeline import plan
    from .proposals import append_review
    from .runlog import open_run_log

    client = _make_client(cfg)
    logging = nullcontext((None, None)) if args.dry_run else open_run_log(cfg)
    with logging as (log, log_path), open_ledger(
        cfg.logging.ledger_db, preview=args.dry_run
    ) as ledger:
        with nullcontext() if automatic else ledger.review_batch():
            proposals, stats = plan(cfg, client, ledger, log, automatic=automatic)
            if not automatic and not args.dry_run:
                append_review(Path(args.proposals), proposals)
                print(f"{len(proposals)} new proposals for {args.proposals}")
        print(_stats_line(stats))
        if log_path:
            print(f"log: {log_path}")
        if args.dry_run:
            print("[dry-run] no changes saved")
        if automatic:
            result = apply_proposals(cfg, proposals, ledger, dry_run=args.dry_run)
            if _print_result(result, "[auto-apply] "):
                return 1
        return int(bool(stats.errors))


def _run_once(cfg: Config, args) -> int:
    from .lock import LockHeld, file_lock

    try:
        if args.dry_run:
            return _cycle(cfg, args, automatic=cfg.apply.mode == "auto")
        with file_lock(cfg.logging.ledger_db.with_suffix(".lock")):
            restart = None
            if cfg.auto_update.enabled:
                from .self_update import default_deps, perform_self_update

                deps = default_deps(cfg.auto_update)
                update = cfg.auto_update.model_copy(update={"restart": False})
                if perform_self_update(update, deps) and cfg.auto_update.restart:
                    restart = deps.reexec
            if not restart:
                return _cycle(cfg, args, automatic=cfg.apply.mode == "auto")
        restart()
    except LockHeld as exc:
        print(f"skip: {exc}")
    return 0


def cmd_run(args) -> int:
    return _run_once(_load(args), args)


def cmd_loop(args) -> int:
    cfg = _load(args)
    interval = cfg.scheduler.polling_minutes * 60
    print(f"loop: every {cfg.scheduler.polling_minutes} min (Ctrl-C to stop)")
    while True:
        try:
            _run_once(cfg, args)
        except KeyboardInterrupt:
            print("\nstopped.")
            return 0
        except Exception as exc:  # noqa: BLE001 — a daemon should survive a bad cycle
            print(f"cycle error: {type(exc).__name__}: {exc}", file=sys.stderr)
        time.sleep(interval)


def cmd_undo(args) -> int:
    from .apply import undo

    cfg = _load(args)
    errors = []
    n = undo(cfg, run_id=args.run, last=args.last or not args.run, errors=errors)
    for error in errors:
        print(error, file=sys.stderr)
    print(f"restored {n} files")
    return int(bool(errors))


def cmd_status(args) -> int:
    from .ledger import open_ledger

    cfg = _load(args)
    with open_ledger(cfg.logging.ledger_db, preview=True) as ledger:
        if args.pending or args.export:
            from .pipeline import pending_proposals

            pending = pending_proposals(cfg, ledger)
            for p in pending:
                print(f"{p.original_path} -> {p.subdir}/{p.new_filename}")
            if args.export:
                with Path(args.export).open("x", encoding="utf-8") as out:
                    for p in pending:
                        out.write(p.to_json() + "\n")
            print(f"pending: {len(pending)}")
            return 0
        counts = ledger.counts()
    if not counts:
        print("ledger empty.")
        return 0
    for status, n in sorted(counts.items()):
        print(f"{status:>10}: {n}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scanfiler", description=__doc__)
    p.add_argument("--version", action="version", version=f"scanfiler {__version__}")
    p.add_argument("-c", "--config", default=DEFAULT_CONFIG_PATH, help="path to config.yaml")
    sub = p.add_subparsers(dest="command", required=True)

    def add_proposals(sp):
        sp.add_argument("--proposals", default=DEFAULT_PROPOSALS_PATH,
                        help="proposals JSONL path")

    def add_dry(sp):
        sp.add_argument("--dry-run", action="store_true",
                        help="preview without writing decisions or filing documents")

    sp = sub.add_parser("init", help="scaffold a config.yaml")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("plan", help="extract + AI, write proposals (no moves)")
    add_proposals(sp)
    add_dry(sp)
    sp.set_defaults(func=cmd_plan)

    sp = sub.add_parser("apply", help="execute proposals into the library")
    add_proposals(sp)
    add_dry(sp)
    sp.set_defaults(func=cmd_apply)

    sp = sub.add_parser("run", help="one full cycle (plan, then apply if mode=auto)")
    add_proposals(sp)
    add_dry(sp)
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("loop", help="daemon: run a cycle every polling_minutes")
    add_proposals(sp)
    add_dry(sp)
    sp.set_defaults(func=cmd_loop)

    sp = sub.add_parser("undo", help="reverse a run from the audit log")
    sp.add_argument("--run", help="run id to undo")
    sp.add_argument("--last", action="store_true", help="undo the most recent run")
    sp.set_defaults(func=cmd_undo)

    sp = sub.add_parser("status", help="show ledger counts")
    sp.add_argument("--pending", action="store_true", help="list unapplied decisions")
    sp.add_argument("--export", metavar="FILE", help="recover pending decisions in a new file")
    sp.set_defaults(func=cmd_status)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    import sqlite3

    from .lock import LockHeld, file_lock

    try:
        if args.command in ("plan", "apply", "undo") and not getattr(args, "dry_run", False):
            with file_lock(_load(args).logging.ledger_db.with_suffix(".lock")):
                return args.func(args)
        return args.func(args)
    except (LockHeld, OSError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
