"""Edge cases for apply/undo beyond the happy path in test_pipeline."""

from __future__ import annotations

import json

from scanfiler.apply import apply_proposals, undo
from scanfiler.ledger import Ledger, hash_file
from scanfiler.proposals import Proposal


def _proposal(workspace, **over):
    src = workspace["inbox"] / "SCAN0001.pdf"
    base = dict(file_hash=hash_file(src), original_path=str(src), subdir="Receipts",
                new_filename="Receipt.pdf", confidence=0.9)
    base.update(over)
    return Proposal(**base)


def test_move_action_removes_original(config, workspace):
    config.apply.action = "move"
    src = workspace["inbox"] / "SCAN0001.pdf"
    with Ledger(config.logging.ledger_db) as ledger:
        apply_proposals(config, [_proposal(workspace)], ledger)
    assert not src.exists()  # moved out
    assert (config.paths.library_dir / "Receipts" / "Receipt.pdf").is_file()


def test_move_undo_restores_to_inbox(config, workspace):
    config.apply.action = "move"
    src = workspace["inbox"] / "SCAN0001.pdf"
    with Ledger(config.logging.ledger_db) as ledger:
        apply_proposals(config, [_proposal(workspace)], ledger)
    assert not src.exists()
    restored = undo(config, last=True)
    assert restored == 1
    assert src.exists()  # moved back


def test_dry_run_touches_nothing(config, workspace):
    with Ledger(config.logging.ledger_db) as ledger:
        result = apply_proposals(config, [_proposal(workspace)], ledger, dry_run=True)
    assert result.applied == 1
    assert not (config.paths.library_dir / "Receipts").exists()
    assert not config.logging.audit_file.exists()


def test_missing_source_is_reported(config):
    p = Proposal(file_hash="h", original_path=str(config.paths.inbox_dir / "gone.pdf"),
                 subdir="X", new_filename="Y.pdf")
    with Ledger(config.logging.ledger_db) as ledger:
        result = apply_proposals(config, [p], ledger)
    assert result.errors == 1 and result.applied == 0


def test_collision_skip_policy(config, workspace):
    config.apply.on_collision = "skip"
    dest = config.paths.library_dir / "Receipts" / "Receipt.pdf"
    dest.parent.mkdir(parents=True)
    dest.write_text("existing", encoding="utf-8")
    with Ledger(config.logging.ledger_db) as ledger:
        result = apply_proposals(config, [_proposal(workspace)], ledger)
    assert result.skipped == 1
    assert dest.read_text(encoding="utf-8") == "existing"  # untouched


def test_error_is_recorded_not_raised(config, workspace, monkeypatch):
    import scanfiler.apply as apply_mod

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(apply_mod.shutil, "copyfileobj", boom)
    with Ledger(config.logging.ledger_db) as ledger:
        result = apply_proposals(config, [_proposal(workspace)], ledger)
    assert result.errors == 1
    records = [json.loads(x) for x in config.logging.audit_file.read_text().splitlines()]
    assert any(r["action"] == "error" for r in records)


def test_undo_no_audit_file_returns_zero(config):
    assert undo(config, last=True) == 0


def test_sidecar_written_with_metadata(config, workspace):
    p = _proposal(workspace, doc_type="receipt", tags=["x"], summary="hi", date="2025-06")
    with Ledger(config.logging.ledger_db) as ledger:
        apply_proposals(config, [p], ledger)
    sidecar = config.paths.library_dir / "Receipts" / "Receipt.pdf.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    assert data["doc_type"] == "receipt"
    assert data["source_hash"] == p.file_hash


def test_default_suffix_checks_file_and_sidecar_at_apply(config, workspace):
    p = _proposal(workspace)
    root = config.paths.library_dir / p.subdir
    root.mkdir()
    first = root / p.new_filename
    first.write_bytes(b"existing")
    second = root / "Receipt-2.pdf.json"
    second.write_bytes(b"other metadata")
    with Ledger(config.logging.ledger_db) as ledger:
        result = apply_proposals(config, [p, p], ledger)
        assert (result.applied, result.skipped) == (1, 1)
        assert apply_proposals(config, [p], ledger).skipped == 1
        assert ledger.get(p.file_hash).new_path == str(root / "Receipt-3.pdf")
    assert first.read_bytes() == b"existing"
    assert second.read_bytes() == b"other metadata"


def test_overwrite_backup_undo(config, workspace):
    config.apply.on_collision = "overwrite"
    p = _proposal(workspace)
    dst = config.paths.library_dir / p.subdir / p.new_filename
    dst.parent.mkdir()
    dst.write_bytes(b"old")
    meta = dst.with_suffix(".pdf.json")
    meta.write_bytes(b"old metadata")
    with Ledger(config.logging.ledger_db) as ledger:
        assert apply_proposals(config, [p], ledger).applied == 1
    assert undo(config, last=True) == 1
    assert dst.read_bytes() == b"old"
    assert meta.read_bytes() == b"old metadata"
    assert undo(config, last=True) == 0


def test_reject_stale_source_and_outside_paths(config, workspace):
    src = workspace["inbox"] / "SCAN0001.pdf"
    other = workspace["root"] / "outside.pdf"
    other.write_bytes(src.read_bytes())
    bad = [
        _proposal(workspace, original_path=str(other)),
        _proposal(workspace, subdir="../other"),
        _proposal(workspace, new_filename=str(other)),
        _proposal(workspace, new_filename="Other.txt"),
        _proposal(workspace, subdir="New"),
    ]
    config.naming.allow_new_subdirs = False
    with Ledger(config.logging.ledger_db) as ledger:
        assert apply_proposals(config, bad, ledger).errors == len(bad)
        config.naming.allow_new_subdirs = True
        pending = _proposal(workspace)
        src.write_bytes(b"replacement")
        assert apply_proposals(config, [pending], ledger).errors == 1
    assert not list(config.paths.library_dir.rglob("*"))
    assert hash_file(other) == pending.file_hash


def test_refuse_linked_library_directory(config, workspace):
    import pytest

    outside = workspace["root"] / "outside"
    outside.mkdir()
    p = _proposal(workspace)
    try:
        (config.paths.library_dir / p.subdir).symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    with Ledger(config.logging.ledger_db) as ledger:
        assert apply_proposals(config, [p], ledger).errors == 1
    assert not list(outside.iterdir())


def test_undo_conflicts_and_replanning(config, workspace):
    p = _proposal(workspace)
    dst = config.paths.library_dir / p.subdir / p.new_filename
    meta = dst.with_suffix(".pdf.json")
    with Ledger(config.logging.ledger_db) as ledger:
        apply_proposals(config, [p], ledger)
        for path in (dst, meta):
            original = path.read_bytes()
            path.write_bytes(b"changed")
            errors = []
            assert undo(config, last=True, errors=errors) == 0
            assert errors and path.read_bytes() == b"changed"
            path.write_bytes(original)
        assert undo(config, last=True) == 1
        assert not ledger.seen(p.file_hash)
        assert undo(config, last=True) == 0
        config.apply.action = "move"
        apply_proposals(config, [p], ledger)
        src = workspace["inbox"] / "SCAN0001.pdf"
        src.write_bytes(b"resynced")
        assert undo(config, last=True) == 0
        assert src.read_bytes() == b"resynced" and dst.is_file()


def test_tampered_undo_sidecar_does_not_touch_files(config, workspace):
    p = _proposal(workspace)
    with Ledger(config.logging.ledger_db) as ledger:
        apply_proposals(config, [p], ledger)
    audit = config.logging.audit_file
    rows = [json.loads(line) for line in audit.read_text().splitlines()]
    rows[-1]["sidecar"] = p.original_path
    audit.write_text(json.dumps(rows[-1]))
    assert undo(config, last=True) == 0
    assert (config.paths.library_dir / p.subdir / p.new_filename).is_file()
    assert (workspace["inbox"] / "SCAN0001.pdf").is_file()


def test_failed_undo_audit_rolls_back_then_retries(config, workspace, monkeypatch):
    config.apply.action = "move"
    p = _proposal(workspace)
    original = workspace["inbox"] / "SCAN0001.pdf"
    dest = config.paths.library_dir / p.subdir / p.new_filename
    with Ledger(config.logging.ledger_db) as ledger:
        assert apply_proposals(config, [p], ledger).applied == 1

    def broken_audit(*args):
        raise OSError("disk full")

    with monkeypatch.context() as ctx:
        ctx.setattr("scanfiler.apply._audit", broken_audit)
        errors = []
        assert undo(config, last=True, errors=errors) == 0 and errors
    assert not original.exists()
    assert hash_file(dest) == p.file_hash and dest.with_suffix(".pdf.json").exists()
    assert undo(config, last=True) == 1
    assert hash_file(original) == p.file_hash


def test_failed_final_audit_preserves_source_and_overwritten_pair(config, workspace, monkeypatch):
    config.apply.action = "move"
    config.apply.on_collision = "overwrite"
    p = _proposal(workspace)
    dest = config.paths.library_dir / p.subdir / p.new_filename
    dest.parent.mkdir()
    dest.write_bytes(b"old")
    meta = dest.with_suffix(".pdf.json")
    meta.write_bytes(b"old sidecar")

    def reject_move(path, record):
        if record["action"] == "move":
            raise OSError("disk full")

    monkeypatch.setattr("scanfiler.apply._audit", reject_move)
    with Ledger(config.logging.ledger_db) as ledger:
        assert apply_proposals(config, [p], ledger).errors == 1
        assert not ledger.seen(p.file_hash)
    assert hash_file(p.original_path) == p.file_hash
    assert dest.read_bytes() == b"old" and meta.read_bytes() == b"old sidecar"


def test_undo_selects_previous_outstanding_run(config, workspace):
    first = _proposal(workspace)
    src = workspace["inbox"] / "SCAN0002.docx"
    second = _proposal(workspace, original_path=str(src), file_hash=hash_file(src),
                       new_filename="Other.docx")
    with Ledger(config.logging.ledger_db) as ledger:
        assert apply_proposals(config, [first], ledger).applied == 1
        assert apply_proposals(config, [second], ledger).applied == 1
        assert undo(config, last=True) == 1
        assert ledger.seen(first.file_hash) and not ledger.seen(second.file_hash)
        assert undo(config, last=True) == 1
        assert not ledger.counts()
