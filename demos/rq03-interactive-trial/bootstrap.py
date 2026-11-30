"""Create an isolated RQ-03 fixed-synthetic trial from declared seed data.

The operation database and local UI capability are deliberately absent from
this package. Earlier business evidence is a saved fixture, not a fresh model
execution. The generated instance must stay outside the package directory.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import tempfile


ROOT = Path(__file__).resolve().parent
SEED_SHA256 = {
    "basis-snapshot.json": "78ce7bf67758bd245c08077ace127c6442c65fd9d2b736e546f945abb082a932",
}
PRIOR_SECOND_DECISION_SHA256 = "d7d5dab35c01c09890e9f2f72efe0b00235ebd79a83e1cc953b32b1f2b1b5604"


def _seed_bytes(name: str) -> bytes:
    value = (ROOT / "seed" / name).read_bytes()
    if sha256(value).hexdigest() != SEED_SHA256[name]:
        raise ValueError(f"seed_digest_mismatch:{name}")
    return value


def create(output: Path) -> dict:
    output = output.expanduser().resolve()
    if output == ROOT or ROOT in output.parents:
        raise ValueError("output_must_be_outside_source_package")
    if output.exists():
        raise FileExistsError("output_directory_must_not_exist")
    # Check all fixture digests before creating any runtime state.
    seed = {name: _seed_bytes(name) for name in SEED_SHA256}
    old_mask = os.umask(0o077)
    stage: Path | None = None
    try:
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stage = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
        stage.chmod(0o700)
        service = stage / "service"
        private = service / "private"
        private.mkdir(parents=True, mode=0o700)
        private.chmod(0o700)
        for name in ("interactive.py", "owner_gate.py", "tailnet_access.py",
                     "index.html", "app.js", "style.css"):
            shutil.copyfile(ROOT / name, stage / name)
        for source in sorted((ROOT / "service").glob("*.py")):
            shutil.copyfile(source, service / source.name)
        snapshot = json.loads(seed["basis-snapshot.json"])
        if snapshot["priorSecondDecision"]["rowSha256"] != PRIOR_SECOND_DECISION_SHA256:
            raise ValueError("prior_second_decision_mismatch")
        (service / "basis-snapshot.json").write_bytes(seed["basis-snapshot.json"])
        fd = os.open(service / "verification.sqlite3", os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        os.replace(stage, output)
        stage = None
        return {"instance": str(output), "priorSavedSeed": True,
                "interactiveDatabase": "absent_until_first_start",
                "thirdEvidence": 0, "thirdDecisions": 0}
    finally:
        if stage is not None:
            shutil.rmtree(stage)
        os.umask(old_mask)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(create(args.output))


if __name__ == "__main__":
    main()
