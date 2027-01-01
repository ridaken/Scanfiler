"""Exercise multiple CLI invocations against the same temporary inbox."""

from pathlib import Path

import pytest
import yaml

from scanfiler import cli
from scanfiler.ledger import Ledger, LedgerEntry, hash_file
from scanfiler.lock import file_lock
from scanfiler.proposals import read_proposals, write_proposals


@pytest.fixture
def run(config_file, stub_client, monkeypatch):
    monkeypatch.setattr(cli, "_make_client", lambda _: stub_client)
    return lambda *args: cli.main(["-c", str(config_file), *args])


def _auto(config_file, action="copy"):
    data = yaml.safe_load(config_file.read_text())
    data["apply"].update(mode="auto", action=action)
    config_file.write_text(yaml.safe_dump(data))


@pytest.mark.parametrize("command", ["plan", "run"])
def test_preview_then_real_run(run, config, command, config_file):
    if command == "run":
        _auto(config_file)
    assert run(command, "--dry-run") == 0
    assert not config.logging.ledger_db.parent.exists()
    assert not config.logging.log_dir.exists()
    assert not Path("proposals.jsonl").exists()
    assert run(command) == 0
    with Ledger(config.logging.ledger_db) as ledger:
        assert ledger.counts() == {"applied" if command == "run" else "proposed": 3}


def test_preserve_edits_deletions_and_export(run, config, make_pdf, stub_client):
    queue = Path("proposals.jsonl")
    assert run("run") == 0
    rows = list(read_proposals(queue))
    assert len(rows) == 3
    rows[0].subdir = "Approved"
    write_proposals(queue, rows[:2])
    before = queue.read_bytes()
    assert run("run") == 0
    assert queue.read_bytes() == before
    make_pdf(config.paths.inbox_dir / "SCAN9900.pdf", "INVOICE new arrival")
    assert run("run") == 0
    assert queue.read_bytes().startswith(before)
    assert len(list(read_proposals(queue))) == 3
    assert run("status", "--pending", "--export", "recover.jsonl") == 0
    assert len(list(read_proposals("recover.jsonl"))) == 4
    assert run("status", "--export", str(queue)) == 1
    assert stub_client.calls == 4
    assert run("apply") == 0
    assert (config.paths.library_dir / "Approved" / rows[0].new_filename).is_file()
    with Ledger(config.logging.ledger_db) as ledger:
        assert ledger.counts() == {"applied": 3, "proposed": 1}


def test_legacy_pending_export_without_inference(run, config, stub_client):
    src = config.paths.inbox_dir / "SCAN0001.pdf"
    with Ledger(config.logging.ledger_db) as ledger:
        ledger.upsert(LedgerEntry(hash_file(src), src.name, "unsorted",
                                  decision=dict(filename="Old", subdir="New", confidence=0.1)))
    assert run("status", "--export", "restored.jsonl") == 0
    restored, = read_proposals("restored.jsonl")
    assert Path(restored.original_path) == src and restored.unsorted
    assert stub_client.calls == 0


def test_publication_failure_retries(run, monkeypatch, config):
    with monkeypatch.context() as patcher:
        patcher.setattr("scanfiler.proposals.os.replace", fail_io)
        assert run("plan") == 1
    with Ledger(config.logging.ledger_db) as ledger:
        assert not ledger.counts()
    assert run("plan") == 0
    assert len(list(read_proposals("proposals.jsonl"))) == 3


def fail_io(*args, **kwargs):
    raise OSError("test I/O failure")


@pytest.mark.parametrize("command", ["plan", "apply", "undo"])
def test_lock_covers_manual_commands(command, config, run):
    with file_lock(config.logging.ledger_db.with_suffix(".lock")):
        assert run(command) == 1


def test_auto_recovers_after_sidecar_failure(config, config_file, run, monkeypatch, stub_client):
    _auto(config_file, "move")
    with monkeypatch.context() as patcher:
        patcher.setattr("scanfiler.apply._write_sidecar", fail_io)
        assert run("run") == 1
    assert len(list(config.paths.inbox_dir.iterdir())) == 4
    assert not any(p.is_file() for p in config.paths.library_dir.rglob("*"))
    assert run("run") == 0
    assert stub_client.calls == 3
    assert len(list(config.paths.inbox_dir.iterdir())) == 1
    assert run("undo", "--last") == 0
    assert len(list(config.paths.inbox_dir.iterdir())) == 4


def test_failed_copy_retry_and_missing_inbox(config, config_file, run, monkeypatch):
    _auto(config_file)
    with monkeypatch.context() as patcher:
        patcher.setattr("scanfiler.apply.shutil.copyfileobj", fail_io)
        assert run("run") == 1
    assert run("run") == 0
    assert list(config.paths.library_dir.rglob("*.pdf"))
    config.paths.inbox_dir.rename("offline")
    assert run("run") == 1


def test_cache_unreadable_input_and_invalidation(run, config, monkeypatch):
    reads = []

    def read(path):
        reads.append(path)
        if path.suffix == ".jpg" and reads.count(path) == 1:
            raise PermissionError()
        return hash_file(path)

    monkeypatch.setattr("scanfiler.ledger.hash_file", read)
    assert run("plan") == 1
    assert len(list(read_proposals("proposals.jsonl"))) == 2
    assert run("plan") == 0
    assert len(reads) == 4
    assert run("plan") == 0
    assert len(reads) == 4
    image = config.paths.inbox_dir / "PIC0001.jpg"
    image.write_bytes(image.read_bytes() + b"more")
    assert run("plan") == 0
    assert len(reads) == 5 and reads[-1] == image


def test_apply_preview_reuses_ledger_without_changing_it(run, config, capsys):
    assert run("plan") == 0
    before = config.logging.ledger_db.read_bytes()
    assert run("apply", "--dry-run") == 0
    assert "AcmePlumbingInvoice.pdf" in capsys.readouterr().out
    assert config.logging.ledger_db.read_bytes() == before
    assert not config.logging.audit_file.exists()


def test_preview_existing_history_and_failed_apply(run, config, stub_client):
    assert run("plan") == 0
    assert run("plan", "--dry-run") == 0
    assert stub_client.calls == 3
    (config.paths.inbox_dir / "SCAN0001.pdf").write_bytes(b"new")
    assert run("apply") == 1
    assert run("undo", "--last") == 0
    assert run("apply") == 1


def test_rejected_inference_returns_error(run, stub_client, monkeypatch):
    def unavailable(*args):
        raise RuntimeError("failed")

    monkeypatch.setattr(stub_client, "decide", unavailable)
    assert run("plan") == 1
    assert run("run") == 1


def test_lock_released_before_update_restart(run, config, config_file, monkeypatch):
    import scanfiler.self_update as su

    data = yaml.safe_load(config_file.read_text())
    data["auto_update"] = {"enabled": True}
    config_file.write_text(yaml.safe_dump(data))
    restarted = []
    deps = su.default_deps(config.auto_update)

    def restart():
        with file_lock(config.logging.ledger_db.with_suffix(".lock")):
            restarted.append(True)

    deps.reexec = restart
    monkeypatch.setattr(su, "default_deps", lambda _: deps)
    monkeypatch.setattr(su, "perform_self_update", lambda *_: True)
    assert run("run") == 0 and restarted
    assert not config.logging.ledger_db.exists()
