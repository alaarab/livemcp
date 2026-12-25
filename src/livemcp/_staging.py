"""Publish staged installation files on the destination filesystem."""

import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def staged_install(target: Path, names: list[str]):
    """Keep originals until every replacement is in place."""
    with tempfile.TemporaryDirectory(dir=target, prefix=".livemcp-new-") as directory:
        stage = Path(directory)
        yield stage
        previous = Path(tempfile.mkdtemp(dir=target, prefix=".livemcp-old-"))
        moved = []
        published = []
        try:
            for name in names:
                dest = target / name
                if dest.exists() or dest.is_symlink():
                    dest.rename(previous / name)
                    moved.append(name)
                (stage / name).rename(dest)
                published.append(name)
        except BaseException:
            # If recovery itself fails, retain the originals for manual recovery.
            for name in reversed(published):
                (target / name).rename(stage / name)
            for name in reversed(moved):
                (previous / name).rename(target / name)
            previous.rmdir()
            raise
        shutil.rmtree(previous)
