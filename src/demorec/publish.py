"""Saving the finished files of one run as a set."""

import os
import shutil
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory


def publish(files: dict[Path, Path]) -> None:
    """Put each source file at its target. If one fails, every target stays as it was.

    A process that is killed during the renames is not covered.
    """
    with ExitStack() as folders, ExitStack() as undo:
        for source, target in files.items():
            target = target.resolve()  # a link keeps pointing at its file
            beside = TemporaryDirectory(prefix=f".{target.name}-", dir=target.parent)
            _swap(source, target, Path(folders.enter_context(beside)), undo)
        undo.pop_all()


def _swap(source: Path, target: Path, folder: Path, undo: ExitStack) -> None:
    """Replace the target by renames and register the way back."""
    new, old = folder / "new", folder / "old"
    shutil.copy(source, new)
    if target.exists():
        target.open("r+b").close()  # a rename would replace a read-only file
        undo.callback(_restore, old, target)
        os.replace(target, old)
    else:
        undo.callback(target.unlink, missing_ok=True)
    os.replace(new, target)


def _restore(old: Path, target: Path) -> None:
    if old.exists():
        os.replace(old, target)
