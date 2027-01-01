"""The review mapping file: one JSON object per line (JSONL).

`plan` writes it; the user reviews/edits it; `apply` reads it back. JSONL is
diff-friendly and trivially hand-editable (fix a name, change a subdir, or delete a
line to skip a file).
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Proposal:
    file_hash: str
    original_path: str   # absolute path in the inbox
    subdir: str          # relative to library_dir (already sanitized)
    new_filename: str    # final name including extension (already collision-resolved)
    is_new_subdir: bool = False
    confidence: float = 0.0
    doc_type: str = ""
    date: str | None = None
    summary: str = ""
    tags: list[str] = field(default_factory=list)
    # Original routing reason only. The reviewed subdir is authoritative.
    unsorted: bool = False

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def write_proposals(path: str | Path, proposals: list[Proposal]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(p.to_json() + "\n" for p in proposals).encode()
    _publish(path, data)


def _publish(path: Path, data: bytes, *, previous: bytes | None = None) -> None:
    out = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(out.name)
    try:
        with out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if previous is not None and path.read_bytes() != previous:
            raise ValueError("review changed while saving, retry")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def append_review(path: Path, proposals: list[Proposal]) -> None:
    """Preserve hand edits, comments and intentional deletions between cycles."""
    if path.is_symlink():
        raise ValueError("refusing linked review file")
    if not path.exists():
        write_proposals(path, proposals)
        return
    if not proposals:
        return
    old = path.read_bytes()
    existing = {p.file_hash for p in read_proposals(path)}
    extra = "".join(p.to_json() + "\n" for p in proposals if p.file_hash not in existing)
    if extra:
        separator = b"\n" if old and not old.endswith(b"\n") else b""
        _publish(path, old + separator + extra.encode(), previous=old)


def read_proposals(path: str | Path) -> Iterator[Proposal]:
    with open(path, encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_no}: invalid JSON: {exc}") from exc
            try:
                p = Proposal(**data)
                if not all(isinstance(x, str) and x for x in (
                    p.original_path, p.subdir, p.new_filename, p.file_hash
                )) or not isinstance(p.unsorted, bool):
                    raise ValueError("invalid proposal fields")
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{path}:{line_no}: {exc}") from exc
            yield p
