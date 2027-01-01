# scanfiler

[![CI](https://github.com/ridaken/Scanfiler/actions/workflows/ci.yml/badge.svg)](https://github.com/ridaken/Scanfiler/actions/workflows/ci.yml)

AI-powered renamer / reorganizer for a dump of scanned documents. It walks an inbox
**one file at a time**, sends the first page(s) to an OpenAI-compatible vision-language
model (built for [llama.cpp / llama-server](https://github.com/ggml-org/llama.cpp) and
mlx-vlm; cloud providers work too), and gets back a meaningful filename, a target
subfolder, and RAG-ready metadata (doc type, date, summary, tags). By default it
**proposes** changes to a review file you approve before anything moves.

```
walk inbox → skip already-seen (by content hash) → extract (PDF/docx/image)
   → AI decides {filename, subdir, doc_type, date, summary, tags, confidence}
   → sanitize + resolve collisions → write proposals  ──review──▶  apply (copy/move) + sidecars
```

## Why an inbox separate from the library

The scan dump is typically an `rclone` **one-way pull** of Google Drive — a *mirror*.
If you renamed files in place, the next sync would delete them (they're gone from Drive)
and re-download the originals, undoing your work in a loop. So `scanfiler` treats the
inbox as **read-only** and **copies** organized files into a separate `library_dir` that
rclone never touches. A SQLite ledger keyed by **content hash** means a re-downloaded
`SCAN0001.pdf` is recognised as already-processed and skipped.

## Install

```bash
python -m venv .venv && . .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

scanfiler init          # writes config.yaml (won't overwrite)
# edit config.yaml: paths.inbox_dir / library_dir, ai.base_url / model
```

Secrets are `${ENV_VAR}` references read from the environment, never stored in the file:

```bash
export AI_API_KEY=''    # usually empty for local llama-server
```

## Usage

```bash
scanfiler plan                 # extract + AI for new files -> proposals.jsonl (no moves)
# review/edit proposals.jsonl (fix a name, change a subdir, or delete a line to skip)
scanfiler apply                # copy/move per the (edited) proposals, writing sidecars

scanfiler run                  # one cycle; auto-applies if apply.mode=auto, else proposes
scanfiler loop                 # daemon on scheduler.polling_minutes (macOS/Windows)

scanfiler status               # ledger counts
scanfiler status --pending     # show original decisions still awaiting filing
scanfiler status --export recovered.jsonl  # recover into a new review file
scanfiler undo --last          # reverse the most recent apply run
scanfiler apply --dry-run      # show effective destinations without filing
```

Repeated review runs add new scans to the existing file. Edits, comments and deleted
lines survive later cycles. Edit `subdir` to approve a different destination, including
for a low-confidence proposal. The `unsorted` flag records the original recommendation.
Applying a completed proposal again skips it.

If you lose the review file, use `status --export recovered.jsonl`, review the output
and run `apply --proposals recovered.jsonl`. Export uses the stored proposals, including
rows you removed to skip. Hand edits exist only in the review file. For older ledgers
the tool matches original files by hash and rebuilds names using current settings.
Recovery never calls the model or replaces an existing export.

`plan`, `apply`, `run` and `loop` accept `--dry-run`. Previews use in-memory ledger
state and leave review files, logs and documents untouched. Planning still contacts
the configured model. Single commands return a nonzero exit status on partial failures.

## Try it on the bundled samples

The repo ships three sample inputs in `samples/inbox/` (an auto-service receipt PDF,
an electrician's invoice docx, and a child's crayon drawing PNG) and a ready-to-run
`samples/config.yaml`. Point `ai.base_url` at a vision model, then:

```bash
scanfiler -c samples/config.yaml plan --proposals samples/proposals.jsonl
# review samples/proposals.jsonl, then:
scanfiler -c samples/config.yaml apply --proposals samples/proposals.jsonl
# results land in samples/library/ (gitignored); undo with:
scanfiler -c samples/config.yaml undo --last
```

The drawing has no text, so it exercises the low-confidence → `_Unsorted` path.
Regenerate the samples any time with `python samples/generate_samples.py`.

## Key config

| Key | Meaning |
| --- | --- |
| `paths.inbox_dir` / `library_dir` | Read-only mirror in, tool-owned library out (keep separate). |
| `extraction.pdf_max_pages` / `send_mode` | First N pages; `vision`/`text`/`auto`. |
| `selection.process_pattern` / `process_all` | Which files "look unprocessed"; set `process_all` to rename everything. |
| `selection.min_mtime_age_s` | Skip files still being written/synced. |
| `naming.allow_new_subdirs` | If false, proposed new folders are shunted to `_Unsorted` for review. |
| `categorization.confidence_threshold` | Below this → `_Unsorted`, never a guess. |
| `apply.mode` / `action` | `review`/`auto`; `copy` (pristine inbox) / `move`. |
| `rag.write_sidecar` | Write `<name>.json` metadata next to each organized file (future RAG corpus). |

## Safety

- Model output is never trusted raw: invalid chars, Windows reserved names, length,
  path traversal, and extension hijacking are all sanitized (`scanfiler/naming.py`).
- Discovery caches content hashes by file identity, size and timestamps. Apply reads
  the bytes again and rejects changed sources. Links below the inbox and library roots
  are refused. Use separate, access-controlled folders for documents and state.
- Apply checks document and sidecar names again when filing. The default adds a suffix
  on conflict. Explicit overwrite keeps hidden backups beside the destination for undo.
- A move copies and verifies the destination and records it before removing the
  original. Failed automatic filings can retry the stored decision on the next cycle.
- Undo checks the audit record, ledger and file contents. A modified file or an
  occupied restore path causes a conflict. Resolve it and retry. A successful reversal
  makes the scan eligible for planning again. `--last` selects the last outstanding run.
- A shared lock prevents overlapping manual changes and scheduled runs.
- Local models keep medical/PII documents off the cloud.

## Deployment (Debian)

```bash
# one cycle, on a systemd timer — see systemd/
sudo cp systemd/scanfiler.service systemd/scanfiler.timer /etc/systemd/system/
sudo systemctl enable --now scanfiler.timer
journalctl -u scanfiler.service -f
```

macOS/Windows: use `scanfiler loop` under launchd / Task Scheduler.

## Self-update

With `auto_update.enabled: true`, each run first checks the git remote and, if a newer
version exists, updates and re-runs on it before doing any work:

```
git fetch → pick target (latest release tag by default, or a branch)
   → if newer & working tree clean: checkout → pip install (if pyproject.toml changed)
   → re-exec into the new version (so this run uses it)
```

- **`ref`** — `latest-release` (newest `vX.Y.Z` tag; stable, recommended) or a branch
  name like `main` (bleeding edge).
- **Signature verification (on by default).** Configure `allowed_signers_file` for
  SSH-signed commits. For GPG, import the public key into the deploy user's keyring
  and list the full signing key or signing subkey fingerprints in
  `auto_update.allowed_gpg_fingerprints`. Verification refuses an empty allowlist.
  The target must descend from the installed commit. Both branch and release tracking
  check out the exact commit in detached mode and verify HEAD before installation.
- **Fail-safe.** Any problem (offline, dirty tree, install error) is logged and the run
  continues on the current version; a failed install rolls the checkout back.
- **Skipped** when not run from a git clone, when the working tree is dirty, and on
  `--dry-run`. In `loop` mode the check runs each cycle, so a long-running daemon picks
  up releases without a manual restart (it tracks tags via a detached HEAD).
- **Requires the deploy to be a git working tree** with network access to the remote —
  i.e. `git clone` the repo and `pip install -e .` rather than installing a wheel. The
  `repo_dir` defaults to the repo root above the package; override it if needed.

## Run logs

With `logging.enabled: true` (the default), every `plan`/`run` writes a fresh
timestamped log to `logging.log_dir` (`scanfiler-<YYYYMMDD-HHMMSS-mmm>.log`). It records,
per file, whether it was **sent** to the LLM, **skipped** (with the reason — already
judged, already named, image under text mode, …), **processed** successfully, or
**failed**, and ends with a summary of the counts:

```
SEND: SCAN00001.pdf (pdf, 0 image(s), 354 text chars)
OK: SCAN00001.pdf -> receipts/2025-06-riverside-auto-service-receipt.pdf (conf=0.95)
SKIP (criteria): PIC00001.png - nothing to send in text mode
---- run summary ----
sent to LLM:              2
processed successfully:   2 (of which 0 routed to _Unsorted)
failed:                   0
skipped (already judged): 0
skipped (criteria):       1 (selection 0 + nothing-to-send 1)
```

Model errors log status and attempt counts by default. Only enable `ai.log_payloads`
for troubleshooting on trusted data. It can expose document text, URLs and response
bodies. Inline request images are replaced with size summaries. Even ordinary logs
contain filenames. Restrict access to logs, proposals, metadata and the ledger.
Set `logging.enabled: false` to turn run logs off. The audit journal remains enabled.

## Testing

```bash
pytest          # stubs the AI client and generates sample PDFs/images; nothing external needed
ruff check .    # lint
```

`pytest` enforces a coverage floor (`--cov-fail-under=90` in `pyproject.toml`).

## Contributing & releases

Changes land via **feature branch → pull request → merge into `main`**, not direct
commits to `main`.

```bash
git checkout -b my-change
ruff check . && pytest
git push -u origin my-change
gh pr create --base main --fill
```

CI (`.github/workflows/ci.yml`) runs the gates on every PR and push: **ruff lint**,
**pytest + coverage gate**, and a **package build**, across Python 3.11/3.12/3.13.
On a push to `main` that passes all gates, the release job auto-increments the patch
version, tags it (`vX.Y.Z`), and publishes a GitHub Release with generated notes — so
direct commits to `main` would make those notes noisy; use PRs.
