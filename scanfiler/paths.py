"""File boundaries shared by discovery, review, application and reversal."""

import stat
from pathlib import Path

from .config import Config
from .extract import classify
from .naming import sanitize_component, sanitize_subdir
from .proposals import Proposal


def checked(path: Path, root: Path) -> Path:
    """Reject links below a configured root, including dangling output links."""
    root = root.absolute()
    path = path.absolute()
    relative = path.relative_to(root)
    if not relative.parts or ".." in relative.parts:
        raise ValueError(f"invalid path under {root}")
    current = root
    for part in relative.parts:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or (
            hasattr(info, "st_reparse_tag")
            and info.st_reparse_tag in (
                stat.IO_REPARSE_TAG_MOUNT_POINT, stat.IO_REPARSE_TAG_SYMLINK,
            )
        ):
            raise ValueError(f"linked path: {current}")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"path outside {root}")
    return path


def proposal_paths(cfg: Config, p: Proposal) -> tuple[Path, Path]:
    src = checked(Path(p.original_path), cfg.paths.inbox_dir)
    name = p.new_filename
    folder = p.subdir
    if (not name or sanitize_component(name, max_len=255) != name
            or Path(name).suffix.lower() != src.suffix.lower() or classify(src) == "unknown"):
        raise ValueError("expected a single safe filename with the original extension")
    if not folder or sanitize_subdir(folder) != folder:
        raise ValueError("invalid destination folder")
    library = cfg.paths.library_dir
    dst = checked(library / folder / name, library)
    if src == dst or (dst.exists() and src.exists() and dst.samefile(src)):
        raise ValueError("source and destination are the same file")
    if (not cfg.naming.allow_new_subdirs and folder != cfg.paths.unsorted_subdir
            and not dst.parent.is_dir()):
        raise ValueError("new folders disabled")
    return src, dst
