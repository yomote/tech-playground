"""Append-only synthetic business HOLD for one saved correction candidate.

The operator performs a visible proxy human action. This is a narrow local
trial: the capability proves access to the owner gate, not a named business
reviewer's identity. No approval or customer-facing transition exists here.
"""

from __future__ import annotations

import re
import sqlite3
from uuid import uuid4

import business_reply_correction as correction
import controller
import verification_agent as checks


TABLE = "synthetic_business_reply_correction_holds"
CASE_ID = correction.CASE_ID
CANDIDATE_SHA = "8afd584d78330bf178deef49cbeb4182bfa58fea61cfc87377ab36ee733c53d4"
HEX = re.compile(r"[a-f0-9]{64}\Z")
OPERATION = correction.OPERATION
DECISION = "business_hold"
SCOPE = "fixed_synthetic_business_hold_only"
ACTOR_ROLE = "root_proxy_synthetic_owner"
ACTOR_AUTH = "owner_gate_operator_capability"


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          operation_id TEXT NOT NULL UNIQUE,
          candidate_row_sha256 TEXT NOT NULL,
          candidate_text_sha256 TEXT NOT NULL,
          old_reply_sha256 TEXT NOT NULL,
          eighth_row_sha256 TEXT NOT NULL,
          eighth_review_record_sha256 TEXT NOT NULL,
          decision TEXT NOT NULL, reason TEXT NOT NULL,
          actor_role TEXT NOT NULL, actor_auth TEXT NOT NULL,
          created_at TEXT NOT NULL, record_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS synthetic_business_reply_hold_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'business_reply_hold_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS synthetic_business_reply_hold_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'business_reply_hold_append_only');
          END;
        """)


def _basis(request_id: str) -> dict | None:
    if request_id != CASE_ID:
        return None
    candidate = correction.read(request_id)
    if candidate is None:
        return None
    state = controller.status(request_id)
    if (candidate["rowSha256"] != CANDIDATE_SHA
            or candidate["businessReviewState"] != "pending_separate_business_review"
            or candidate["oldReplySha256"] != correction.OLD_REPLY_SHA
            or candidate["eighthRowSha256"] != correction.EIGHTH_ROW_SHA
            or candidate["eighthReviewRecordSha256"] != correction.EIGHTH_REVIEW_SHA
            or candidate["businessReplyUnchanged"] is not True
            or candidate["customerSent"] is not False
            or candidate["physicalFitApproved"] is not False
            or candidate["quoteIssued"] is not False
            or candidate["orderRegistered"] is not False
            or state["counts"]["quotes"] != 0
            or state["counts"]["sales_orders"] != 0):
        raise ValueError("business_hold_candidate_or_business_state_changed")
    return candidate


def _body(row: sqlite3.Row | dict) -> dict:
    return {
        "id": row["id"], "requestId": row["request_id"],
        "operationId": row["operation_id"],
        "candidateRowSha256": row["candidate_row_sha256"],
        "candidateTextSha256": row["candidate_text_sha256"],
        "oldReplySha256": row["old_reply_sha256"],
        "eighthRowSha256": row["eighth_row_sha256"],
        "eighthReviewRecordSha256": row["eighth_review_record_sha256"],
        "decision": row["decision"], "reason": row["reason"],
        "reviewScope": SCOPE,
        "actorRole": row["actor_role"], "actorAuthentication": row["actor_auth"],
        "candidateAdopted": False, "businessReplyUnchanged": True,
        "physicalFitApproved": False, "customerSent": False,
        "quoteIssued": False, "orderRegistered": False,
        "createdAtUtc": row["created_at"],
    }


def _verified(row: sqlite3.Row, candidate: dict) -> dict:
    body = _body(row)
    if (row["candidate_row_sha256"] != candidate["rowSha256"]
            or row["candidate_text_sha256"] != candidate["candidateTextSha256"]
            or row["old_reply_sha256"] != candidate["oldReplySha256"]
            or row["eighth_row_sha256"] != candidate["eighthRowSha256"]
            or row["eighth_review_record_sha256"] != candidate["eighthReviewRecordSha256"]
            or row["decision"] != DECISION
            or row["actor_role"] != ACTOR_ROLE
            or row["actor_auth"] != ACTOR_AUTH
            or not 20 <= len(row["reason"]) <= 400
            or row["reason"] != row["reason"].strip()
            or row["record_sha256"] != controller.digest(body)):
        raise ValueError("business_hold_record_integrity_invalid")
    return {**body, "recordSha256": row["record_sha256"]}


def read(request_id: str) -> dict | None:
    candidate = _basis(request_id)
    if candidate is None:
        return None
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    return _verified(row, candidate) if row is not None else None


def record(request_id: str, value: dict) -> tuple[int, dict]:
    if (set(value) != {"candidateRowSha256", "oldReplySha256", "eighthRowSha256",
                       "eighthReviewRecordSha256", "operationId", "decision", "reason"}
            or any(not isinstance(value.get(k), str) or not HEX.fullmatch(value[k])
                   for k in ("candidateRowSha256", "oldReplySha256", "eighthRowSha256",
                             "eighthReviewRecordSha256"))
            or not isinstance(value.get("operationId"), str)
            or not OPERATION.fullmatch(value["operationId"])
            or value.get("decision") != DECISION
            or not isinstance(value.get("reason"), str)
            or value["reason"] != value["reason"].strip()
            or not 20 <= len(value["reason"]) <= 400):
        return 422, {"error": "候補・元返答・担当判断の版、業務保留、理由（20〜400文字）を指定してください。"}
    if (value["candidateRowSha256"] != CANDIDATE_SHA
            or value["oldReplySha256"] != correction.OLD_REPLY_SHA
            or value["eighthRowSha256"] != correction.EIGHTH_ROW_SHA
            or value["eighthReviewRecordSha256"] != correction.EIGHTH_REVIEW_SHA):
        return 409, {"error": "指定した訂正候補または根拠の版が一致しません。"}
    with checks.LOCK:
        try:
            candidate = _basis(request_id)
        except (ValueError, sqlite3.Error):
            return 409, {"error": "後続条件または業務状態が変わったため、保留対象を確認できません。"}
        if candidate is None:
            return 409, {"error": "訂正候補が保存されていません。"}
        with checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
            if existing is not None:
                saved = _verified(existing, candidate)
                if (saved["operationId"] == value["operationId"]
                        and saved["reason"] == value["reason"]):
                    return 200, saved
                return 409, {"error": "別の業務保留判断が保存済みです。"}
            try:
                if _basis(request_id) != candidate:
                    return 409, {"error": "保存直前に対象版が変わりました。"}
            except (ValueError, sqlite3.Error):
                return 409, {"error": "保存直前に条件が変わりました。"}
            row = {
                "request_id": request_id,
                "id": "BRH-" + uuid4().hex[:12].upper(),
                "operation_id": value["operationId"],
                "candidate_row_sha256": candidate["rowSha256"],
                "candidate_text_sha256": candidate["candidateTextSha256"],
                "old_reply_sha256": candidate["oldReplySha256"],
                "eighth_row_sha256": candidate["eighthRowSha256"],
                "eighth_review_record_sha256": candidate["eighthReviewRecordSha256"],
                "decision": DECISION,
                "reason": value["reason"],
                "actor_role": ACTOR_ROLE,
                "actor_auth": ACTOR_AUTH,
                "created_at": controller.now(),
            }
            body = _body(row)
            columns = tuple(row) + ("record_sha256",)
            values = tuple(row.values()) + (controller.digest(body),)
            db.execute(f"INSERT INTO {TABLE} ({','.join(columns)}) VALUES "
                       f"({','.join('?' for _ in values)})", values)
    return 201, read(request_id)
