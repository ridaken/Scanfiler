"""Apply reviewed files without clobbering late arrivals. Journal reversible operations."""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .ledger import STATUS_APPLIED, Ledger, LedgerEntry, hash_file
from .paths import checked, proposal_paths
from .proposals import Proposal


@dataclass
class ApplyResult:
    run_id: str
    applied: int = 0
    skipped: int = 0
    errors: int = 0
    messages: list[str] = field(default_factory=list)


def _audit(audit_file: Path, record: dict) -> None:
    audit_file.parent.mkdir(parents=True, exist_ok=True)
    with audit_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(dict(record, ts=time.time()), ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def _sidecar(dest: Path) -> Path:
    return dest.with_name(dest.name + ".json")


def _metadata(p: Proposal) -> dict:
    return {
        "doc_type": p.doc_type, "date": p.date, "summary": p.summary,
        "tags": p.tags, "confidence": p.confidence, "source_hash": p.file_hash,
    }


def _write_sidecar(dest: Path, p: Proposal, rollback: ExitStack) -> Path:
    path = _sidecar(dest)
    with path.open("x", encoding="utf-8") as f:
        rollback.callback(path.unlink, missing_ok=True)
        json.dump(_metadata(p), f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    return path


def _copy(src: Path, dst: Path, digest: str, rollback: ExitStack) -> None:
    # Exclusive creation closes the race between collision resolution and copying.
    with src.open("rb") as source, dst.open("xb") as out:
        rollback.callback(dst.unlink, missing_ok=True)
        shutil.copyfileobj(source, out)
        out.flush()
        os.fsync(out.fileno())
    if hash_file(dst) != digest:
        raise ValueError("file changed during copy")
    shutil.copystat(src, dst)


def _backup(path: Path, op: str) -> Path:
    return path.with_name(f".{path.name}.{op}.bak")


def _restore_backup(path: Path, op: str) -> None:
    backup = _backup(path, op)
    if path.exists():
        raise FileExistsError(f"preserved backup at {backup}")
    backup.rename(path)


def _protect_previous(path: Path, op: str, rollback: ExitStack) -> str | None:
    if not path.exists():
        return None
    digest = hash_file(path)
    backup = _backup(path, op)
    backup.touch(exist_ok=False)
    try:
        path.replace(backup)
    except OSError:
        backup.unlink()
        raise
    rollback.callback(_restore_backup, path, op)
    return digest


def _choose(cfg: Config, desired: Path, claimed: set[Path]) -> Path | None:
    candidate = desired
    n = 1
    while True:
        sidecar = checked(_sidecar(candidate), cfg.paths.library_dir)
        occupied = (candidate.exists() or sidecar.exists() or candidate in claimed)
        if not occupied:
            return candidate
        if cfg.apply.on_collision == "skip":
            return None
        if cfg.apply.on_collision == "overwrite":
            if candidate in claimed or candidate.is_dir() or sidecar.is_dir():
                raise ValueError("conflicting destination")
            return candidate
        n += 1
        candidate = checked(desired.with_name(f"{desired.stem}-{n}{desired.suffix}"),
                            cfg.paths.library_dir)


def _file_one(cfg: Config, p: Proposal, src: Path, dest: Path, ledger: Ledger,
              run_id: str, op: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    audit = cfg.logging.audit_file
    record = dict(run_id=run_id, op=op, file_hash=p.file_hash, src=str(src), dst=str(dest))
    _audit(audit, dict(record, action="start", intended=cfg.apply.action))
    previous = ledger.get(p.file_hash)
    with ExitStack() as rollback:
        if cfg.apply.on_collision == "overwrite":
            record["previous"] = _protect_previous(dest, op, rollback)
            record["previous_sidecar"] = _protect_previous(_sidecar(dest), op, rollback)
        _copy(src, dest, p.file_hash, rollback)
        if cfg.rag.write_sidecar:
            sidecar = _write_sidecar(dest, p, rollback)
            record.update(sidecar=str(sidecar), sidecar_hash=hash_file(sidecar))
        record["action"] = cfg.apply.action
        _audit(audit, record)
        ledger.upsert(LedgerEntry(
            file_hash=p.file_hash, original_name=src.name, status=STATUS_APPLIED,
            decision={"subdir": p.subdir, "new_filename": dest.name},
            metadata=dict(_metadata(p), op=op, operation=record), new_path=str(dest),
        ))
        if previous:
            rollback.callback(ledger.upsert, previous)
        else:
            rollback.callback(ledger.forget, p.file_hash)
        if cfg.apply.action == "move":
            if hash_file(src) != p.file_hash:
                raise ValueError("source changed before removal")
            try:
                src.unlink()
            finally:
                # Never roll back the only remaining copy, even on Ctrl-C.
                if not src.exists():
                    rollback.pop_all()
        rollback.pop_all()


def apply_proposals(
    cfg: Config,
    proposals: list[Proposal],
    ledger: Ledger,
    *,
    dry_run: bool = False,
    run_id: str | None = None,
) -> ApplyResult:
    result = ApplyResult(run_id or uuid.uuid4().hex[:12])
    claimed: set[Path] = set()
    completed: set[str] = set()
    for p in proposals:
        op = uuid.uuid4().hex
        try:
            entry = ledger.get(p.file_hash)
            if entry and entry.status == STATUS_APPLIED:
                if not entry.new_path or not checked(
                    Path(entry.new_path), cfg.paths.library_dir
                ).is_file():
                    raise ValueError("previously filed document missing")
                result.skipped += 1
                continue
            if p.file_hash in completed:
                result.skipped += 1
                continue
            src, desired = proposal_paths(cfg, p)
            if not src.is_file() or hash_file(src) != p.file_hash:
                raise ValueError("missing or changed source, review again")
            dest = _choose(cfg, desired, claimed)
            if dest is None:
                result.skipped += 1
                continue
            if dry_run:
                result.messages.append(f"{src} -> {dest}")
            else:
                _file_one(cfg, p, src, dest, ledger, result.run_id, op)
            completed.add(p.file_hash)
            claimed.add(dest)
            result.applied += 1
        except (OSError, ValueError, RuntimeError) as exc:
            result.errors += 1
            result.messages.append(f"{p.original_path}: {exc}")
            if not dry_run:
                _audit(cfg.logging.audit_file, dict(
                    run_id=result.run_id, op=op, action="error",
                    file_hash=p.file_hash, src=p.original_path, error=str(exc),
                ))
    return result


def _reverse(cfg: Config, row: dict, ledger: Ledger) -> None:
    root = cfg.paths.library_dir
    dst = checked(Path(row["dst"]), root)
    src = checked(Path(row["src"]), cfg.paths.inbox_dir)
    digest, op = row["file_hash"], row.get("op")
    entry = ledger.get(digest)
    if (not entry or not entry.new_path or Path(entry.new_path).absolute() != dst
            or entry.metadata.get("op") != op):
        raise ValueError("operation no longer matches ledger")
    if op and entry.metadata["operation"] != {k: v for k, v in row.items() if k != "ts"}:
        raise ValueError("audit record differs from ledger")
    if not dst.is_file() or hash_file(dst) != digest:
        raise ValueError("library file missing or modified")
    if row["action"] == "move":
        if src.exists():
            raise FileExistsError("inbox path occupied")
    elif not src.is_file() or hash_file(src) != digest:
        raise ValueError("original copy missing or modified")

    sidecar = checked(_sidecar(dst), root)
    if row.get("sidecar"):
        if Path(row["sidecar"]).absolute() != sidecar:
            raise ValueError("unexpected sidecar path")
        if op:
            if hash_file(sidecar) != row["sidecar_hash"]:
                raise ValueError("sidecar modified")
        else:
            expected = dict(entry.metadata, source_hash=digest)
            if json.loads(sidecar.read_text(encoding="utf-8")) != expected:
                raise ValueError("legacy sidecar modified")
    backups = []
    for path, key in ((dst, "previous"), (sidecar, "previous_sidecar")):
        if row.get(key):
            backup = checked(_backup(path, op), root)
            if hash_file(backup) != row[key] or (path == sidecar and not row.get("sidecar")
                                                  and path.exists()):
                raise ValueError("backup conflict")
            backups.append(path)

    # Park the current pair until all reversals and the audit write succeed.
    parked = []
    token = uuid.uuid4().hex
    with ExitStack() as rollback:
        if row["action"] == "move":
            src.parent.mkdir(parents=True, exist_ok=True)
            _copy(dst, src, digest, rollback)
        for path in ([dst, sidecar] if row.get("sidecar") else [dst]):
            _protect_previous(path, token, rollback)
            parked.append(_backup(path, token))
        for path in backups:
            _restore_backup(path, op)
            rollback.callback(path.rename, _backup(path, op))
        ledger.forget(digest)
        rollback.callback(ledger.upsert, entry)
        _audit(cfg.logging.audit_file, dict(
            action="undo", run_id=row["run_id"], file_hash=digest, op=op,
        ))
        rollback.pop_all()
    for temp in parked:
        temp.unlink()


def undo(cfg: Config, *, run_id: str | None = None, last: bool = False,
         errors: list[str] | None = None) -> int:
    """Reverse only outstanding operations, verifying ownership and contents first."""
    audit = cfg.logging.audit_file
    if not audit.is_file():
        return 0
    with audit.open(encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    undone = {(r["run_id"], r["file_hash"], r.get("op")) for r in rows
              if r.get("action") in ("undo", "error")}
    moves = [r for r in rows if r.get("action") in ("move", "copy")
             and (r["run_id"], r["file_hash"], r.get("op")) not in undone]
    if not moves:
        return 0
    if last and not run_id:
        run_id = moves[-1]["run_id"]
    restored = 0
    with Ledger(cfg.logging.ledger_db) as ledger:
        for row in reversed(moves):
            if row["run_id"] != run_id:
                continue
            try:
                _reverse(cfg, row, ledger)
                restored += 1
            except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                if errors is not None:
                    errors.append(f"{row.get('dst')}: {exc}")
    return restored
