"""Isolated, synthetic, case-scoped reviewer succession experiment.

The assertion by the local operator is not identity authentication or OpenFGA.
Original review decisions, technical answers, and HOLD actor are immutable.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
from threading import RLock
from uuid import UUID, uuid4
from hmac import compare_digest
import secrets

import controller
import verification_agent as checks
import case_lock


DB = Path(__file__).resolve().parent / "case_succession.sqlite3"
LOCK = RLock()
ACTOR_KEYS = ("subject", "issuer", "virtualUserId")
OPERATOR_ASSERTION = "synthetic_root_operator_local_only"
CAPABILITY = Path(__file__).resolve().parent / "private" / "succession-operator-capability.txt"


def create_local_capability() -> None:
    CAPABILITY.parent.mkdir(mode=0o700, exist_ok=True)
    if not CAPABILITY.exists():
        fd = os.open(CAPABILITY, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(secrets.token_urlsafe(48) + "\n")
    if CAPABILITY.is_symlink() or CAPABILITY.stat().st_mode & 0o077:
        raise OSError("operator capability must be private")


def _actor(value: dict) -> dict:
    if not isinstance(value, dict) or any(
            not isinstance(value.get(key), str) or not value[key] for key in ACTOR_KEYS):
        raise ValueError("actor_identity_required")
    return {key: value[key] for key in ACTOR_KEYS}


def _connect() -> sqlite3.Connection:
    if DB.is_symlink():
        raise OSError("succession database must be a regular file")
    if not DB.exists():
        fd = os.open(DB, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    DB.chmod(0o600)
    db = sqlite3.connect(DB, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def _init(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS case_reviewer_successions (
      request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
      operation_id TEXT NOT NULL UNIQUE, role TEXT NOT NULL,
      old_actor_json TEXT NOT NULL, new_actor_json TEXT NOT NULL,
      review_request_id TEXT NOT NULL, basis_sha256 TEXT NOT NULL,
      old_decision_sha256 TEXT NOT NULL,
      old_answer_sha256 TEXT NOT NULL, operator_assertion TEXT NOT NULL,
      approval_id TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
      record_sha256 TEXT NOT NULL
    )""")


def _anchors(request_id: str) -> tuple[dict, str, str]:
    snapshot = checks._snapshot(request_id)
    with controller.connect() as db:
        db.row_factory = sqlite3.Row
        decision = db.execute(
            "SELECT * FROM review_decisions WHERE review_request_id=? AND role='technical'",
            (snapshot["reviewRequestId"],)).fetchone()
    with checks._connect() as db:
        answer = db.execute(
            "SELECT * FROM technical_check_answers WHERE request_id=?",
            (request_id,)).fetchone()
    if decision is None or answer is None:
        raise ValueError("saved_technical_decision_and_answer_required")
    old = _actor(snapshot["holdActor"])
    if any(decision["authenticated_" + key] != old[actor_key]
           for key, actor_key in (("subject", "subject"), ("issuer", "issuer"),
                                  ("virtual_user_id", "virtualUserId"))):
        raise ValueError("old_decision_actor_mismatch")
    if any(answer["authenticated_" + key] != old[actor_key]
           for key, actor_key in (("subject", "subject"), ("issuer", "issuer"),
                                  ("virtual_user_id", "virtualUserId"))):
        raise ValueError("old_answer_actor_mismatch")
    return snapshot, controller.digest(dict(decision)), answer["answer_sha256"]


def _value(row: sqlite3.Row) -> dict:
    value = {
        "id": row["id"], "requestId": row["request_id"],
        "operationId": row["operation_id"], "role": row["role"],
        "oldActor": json.loads(row["old_actor_json"]),
        "newActor": json.loads(row["new_actor_json"]),
        "reviewRequestId": row["review_request_id"],
        "basisSha256": row["basis_sha256"],
        "oldDecisionSha256": row["old_decision_sha256"],
        "oldAnswerSha256": row["old_answer_sha256"],
        "operatorAssertion": row["operator_assertion"],
        "approvalId": row["approval_id"],
        "reason": row["reason"], "createdAtUtc": row["created_at"],
    }
    if (row["old_actor_json"] != controller.canonical(value["oldActor"])
            or row["new_actor_json"] != controller.canonical(value["newActor"])
            or row["record_sha256"] != controller.digest(value)):
        raise ValueError("succession_record_integrity_invalid")
    return {**value, "recordSha256": row["record_sha256"]}


def read(request_id: str) -> dict | None:
    if not DB.exists():
        return None
    with LOCK, _connect() as db:
        _init(db)
        row = db.execute(
            "SELECT * FROM case_reviewer_successions WHERE request_id=?",
            (request_id,)).fetchone()
    if row is None:
        return None
    value = _value(row)
    snapshot, decision_sha, answer_sha = _anchors(request_id)
    if (value["role"] != "technical"
            or value["oldActor"] != _actor(snapshot["holdActor"])
            or value["reviewRequestId"] != snapshot["reviewRequestId"]
            or value["basisSha256"] != snapshot["basisSha256"]
            or value["oldDecisionSha256"] != decision_sha
            or value["oldAnswerSha256"] != answer_sha
            or value["operatorAssertion"] != OPERATOR_ASSERTION):
        raise ValueError("succession_anchors_changed")
    return value


def actor_allowed(request_id: str, actor: dict, old_actor: dict) -> bool:
    """Fail closed: after succession only the new technical actor can act."""
    try:
        saved = read(request_id)
        candidate = _actor(actor)
        original = _actor(old_actor)
    except (ValueError, OSError, sqlite3.Error):
        return False
    return candidate == (saved["newActor"] if saved else original)


def saved_actor_valid(request_id: str, saved_actor: dict, old_actor: dict) -> bool:
    """Permit immutable old history and a correction written by the successor."""
    try:
        saved = read(request_id)
        candidate = _actor(saved_actor)
        original = _actor(old_actor)
    except (ValueError, OSError, sqlite3.Error):
        return False
    return candidate == original or bool(saved and candidate == saved["newActor"])


def record(request_id: str, old_actor: dict, new_actor: dict,
           operation_id: str, reason: str, operator_assertion: str,
           operator_capability: str, approval_id: str,
           expected_review_request_id: str,
           expected_basis_sha256: str) -> tuple[int, dict]:
    with case_lock.exclusive(DB, request_id):
        return _record_unlocked(
            request_id, old_actor, new_actor, operation_id, reason,
            operator_assertion, operator_capability, approval_id,
            expected_review_request_id, expected_basis_sha256)


def _record_unlocked(request_id: str, old_actor: dict, new_actor: dict,
           operation_id: str, reason: str, operator_assertion: str,
           operator_capability: str, approval_id: str,
           expected_review_request_id: str,
           expected_basis_sha256: str) -> tuple[int, dict]:
    """Record one transfer using a local capability; no real user auth exists."""
    try:
        UUID(operation_id)
        UUID(approval_id)
        old, new = _actor(old_actor), _actor(new_actor)
    except (ValueError, TypeError):
        return 422, {"error": "案件・旧新担当・UUIDを指定してください。"}
    if (new["issuer"] != old["issuer"] or new["subject"] == old["subject"]
            or new["virtualUserId"] == old["virtualUserId"]
            or not isinstance(reason, str) or reason != reason.strip()
            or not 10 <= len(reason) <= 400):
        return 422, {"error": "別主体・別virtualUserIdと10〜400字の理由を指定してください。"}
    if (operator_assertion != OPERATOR_ASSERTION or not CAPABILITY.exists()
            or CAPABILITY.is_symlink() or CAPABILITY.stat().st_mode & 0o077
            or not isinstance(operator_capability, str)
            or not compare_digest(operator_capability,
                                  CAPABILITY.read_text(encoding="ascii").strip())):
        return 403, {"error": "隔離合成の操作権限がありません。"}
    try:
        snapshot, decision_sha, answer_sha = _anchors(request_id)
    except (KeyError, ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        return 409, {"error": "旧担当の判断・技術回答を照合できません。"}
    if _actor(snapshot["holdActor"]) != old:
        return 409, {"error": "旧担当が案件の保留担当と一致しません。"}
    if (expected_review_request_id != snapshot["reviewRequestId"]
            or expected_basis_sha256 != snapshot["basisSha256"]):
        return 409, {"error": "案件の確認依頼と根拠SHAが一致しません。"}
    value = {
        "id": "HS-" + uuid4().hex[:12].upper(), "requestId": request_id,
        "operationId": operation_id, "role": "technical",
        "oldActor": old, "newActor": new,
        "reviewRequestId": snapshot["reviewRequestId"],
        "basisSha256": snapshot["basisSha256"],
        "oldDecisionSha256": decision_sha, "oldAnswerSha256": answer_sha,
        "operatorAssertion": operator_assertion,
        "approvalId": approval_id,
        "reason": reason, "createdAtUtc": controller.now(),
    }
    with LOCK, _connect() as db:
        _init(db)
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            "SELECT * FROM case_reviewer_successions WHERE request_id=?",
            (request_id,)).fetchone()
        if existing:
            current = _value(existing)
            if (current["operationId"] == operation_id
                    and current["oldActor"] == old and current["newActor"] == new
                    and current["reason"] == reason
                    and current["approvalId"] == approval_id):
                return 200, {"handoverId": current["id"],
                             "recordSha256": current["recordSha256"],
                             "idempotent": True}
            return 409, {"error": "この案件の担当引継ぎは記録済みです。"}
        if db.execute("SELECT 1 FROM case_reviewer_successions WHERE operation_id=?",
                      (operation_id,)).fetchone():
            return 409, {"error": "操作IDは使用済みです。"}
        db.execute("INSERT INTO case_reviewer_successions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (request_id, value["id"], operation_id, "technical",
                    controller.canonical(old), controller.canonical(new),
                    value["reviewRequestId"], value["basisSha256"], decision_sha, answer_sha,
                    operator_assertion, approval_id, reason, value["createdAtUtc"],
                    controller.digest(value)))
    return 201, {"handoverId": value["id"],
                 "recordSha256": controller.digest(value), "idempotent": False}
