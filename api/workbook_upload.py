"""Synchronous temporary-file writing for workbook upload thread workers."""

from pathlib import Path
from tempfile import NamedTemporaryFile


def write_uploaded_workbook(content: bytes, suffix: str) -> Path:
    path = None
    try:
        with NamedTemporaryFile(delete=False, suffix=suffix) as target:
            path = Path(target.name)
            target.write(content)
        return path
    except BaseException:
        if path is not None:
            path.unlink(missing_ok=True)
        raise
