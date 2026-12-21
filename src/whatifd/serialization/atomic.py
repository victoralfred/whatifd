"""Publish a private file by replacing it with a flushed sibling."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def atomic_write(path: Path, data: bytes) -> None:
    staged: Path | None = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".whatifd-", delete=False) as stream:
            staged = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
