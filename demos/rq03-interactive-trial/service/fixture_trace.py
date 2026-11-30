"""Verify only a newly written trace against its saved digest."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path


def verified(path: Path, expected: str) -> bool:
    try:
        return path.is_file() and sha256(path.read_bytes()).hexdigest() == expected
    except OSError:
        return False
