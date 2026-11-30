"""Case-scoped process lock for the isolated synthetic handover experiment."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import stat
from typing import Iterator


@contextmanager
def exclusive(db_path: Path, request_id: str) -> Iterator[None]:
    """Serialize independent SQLite writes that belong to one case.

    The lock location follows the succession database, so an isolated copy
    cannot lock a shared service by accident.  Each caller opens its own fd;
    flock therefore works between threads and processes.
    """
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request_id_required")
    directory = db_path.parent / "private" / "case-locks"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise OSError("case_lock_directory_invalid")
    filename = sha256(request_id.encode("utf-8")).hexdigest() + ".lock"
    fd = os.open(directory / filename,
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise OSError("case_lock_file_invalid")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
