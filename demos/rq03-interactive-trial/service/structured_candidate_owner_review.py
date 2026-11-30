"""Append-only synthetic owner HOLD on the 11:05 saved, unsent candidate.

This isolated module records a root-proxy human decision. It cannot adopt or
send a reply, issue a quote, register an order, or approve physical fit.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
import sqlite3
from uuid import uuid4

import controller
import structured_hold_reread as candidate_store
import verification_agent as checks


CASE_ID = candidate_store.CASE_ID
TABLE = "synthetic_structured_candidate_owner_reviews"
EXPECTED_CANDIDATE_SHA = "b4869a32340a0346c489c3d2b49c264397890cf5c30de35fda3fa0c487355034"
EXPECTED_HOLD_SHA = "660651d0f18ad3ad61e59befb1c43cb1384470b97c795afeff40972615a22706"
DECISION = "business_hold"
ACTOR = "root_proxy_synthetic_owner"
HEX = re.compile(r"[a-f0-9]{64}\Z")
OPERATION = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-[1-8][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}\Z")


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY,
          id TEXT NOT NULL UNIQUE,
          operation_id TEXT NOT NULL UNIQUE,
          candidate_row_sha256 TEXT NOT NULL,
          candidate_text_sha256 TEXT NOT NULL,
          prior_business_hold_sha256 TEXT NOT NULL,
          original_reply_sha256 TEXT NOT NULL,
          decision TEXT NOT NULL,
          reason TEXT NOT NULL,
          actor_role TEXT NOT NULL,
          created_at_utc TEXT NOT NULL,
          record_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS structured_owner_review_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'structured_owner_review_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS structured_owner_review_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'structured_owner_review_append_only');
          END;
        """)


def _basis(request_id: str) -> dict | None:
    if request_id != CASE_ID:
        return None
    candidate = candidate_store.read(request_id)
    if candidate is None:
        return None
    state = controller.status(request_id)
    if (candidate["rowSha256"] != EXPECTED_CANDIDATE_SHA
            or candidate["holdRecordSha256"] != EXPECTED_HOLD_SHA
            or candidate["candidateState"] != "pending_human_review_unsent"
            or candidate["candidateAdopted"] is not False
            or candidate["physicalMeasurementVerified"] is not False
            or candidate["physicalFitApproved"] is not False
            or candidate["customerSent"] is not False
            or candidate["quoteIssued"] is not False
            or candidate["orderRegistered"] is not False
            or state["counts"]["quotes"] != 0
            or state["counts"]["sales_orders"] != 0):
        raise ValueError("owner_review_basis_or_business_state_changed")
    return candidate


def _body(row: sqlite3.Row | dict) -> dict:
    return {
        "requestId": row["request_id"],
        "reviewId": row["id"],
        "operationId": row["operation_id"],
        "candidateRowSha256": row["candidate_row_sha256"],
        "candidateTextSha256": row["candidate_text_sha256"],
        "priorBusinessHoldSha256": row["prior_business_hold_sha256"],
        "originalReplySha256": row["original_reply_sha256"],
        "decision": row["decision"],
        "reason": row["reason"],
        "actorRole": row["actor_role"],
        "reviewScope": "fixed_synthetic_candidate_only",
        "candidateAdopted": False,
        "originalReplyUnchanged": True,
        "physicalMeasurementVerified": False,
        "physicalFitApproved": False,
        "customerSent": False,
        "quoteIssued": False,
        "orderRegistered": False,
        "createdAtUtc": row["created_at_utc"],
    }


def _verified(row: sqlite3.Row, candidate: dict) -> dict:
    body = _body(row)
    if (row["candidate_row_sha256"] != candidate["rowSha256"]
            or row["candidate_text_sha256"] != candidate["candidateTextSha256"]
            or row["prior_business_hold_sha256"] != candidate["holdRecordSha256"]
            or row["original_reply_sha256"] != candidate["originalReplySha256"]
            or row["decision"] != DECISION
            or row["actor_role"] != ACTOR
            or row["reason"] != row["reason"].strip()
            or not 20 <= len(row["reason"]) <= 400
            or row["record_sha256"] != controller.digest(body)):
        raise ValueError("owner_review_integrity_invalid")
    return {**body, "recordSha256": row["record_sha256"]}


def read(request_id: str) -> dict | None:
    candidate = _basis(request_id)
    if candidate is None:
        return None
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    return _verified(row, candidate) if row is not None else None


def state(request_id: str) -> dict:
    candidate = _basis(request_id)
    if candidate is None:
        raise KeyError("candidate_not_found")
    review = read(request_id)
    business = controller.status(request_id)
    return {
        "classification": "saved_local_real_model_run_plus_new_root_proxy_synthetic_owner_review",
        "currentCycleNewModelInference": False,
        "requestId": request_id,
        "candidate": {k: candidate[k] for k in (
            "runId", "rowSha256", "candidateText", "candidateTextSha256",
            "holdRecordSha256", "originalReplySha256", "agentEvents",
            "candidateOrigin", "createdAtUtc")},
        "review": review,
        "business": {
            "reviewState": "business_hold_unsent" if review else "pending_synthetic_owner_review_unsent",
            "priorBusinessHoldUnchanged": True,
            "originalReplyUnchanged": True,
            "candidateAdopted": False,
            "physicalMeasurementVerified": False,
            "physicalFitApproved": False,
            "customerSent": False,
            "quotes": business["counts"]["quotes"],
            "orders": business["counts"]["sales_orders"],
        },
    }


def record(request_id: str, value: dict) -> tuple[int, dict]:
    if (not isinstance(value, dict)
            or set(value) != {"candidateRowSha256", "holdRecordSha256", "operationId", "decision", "reason"}
            or not isinstance(value.get("candidateRowSha256"), str)
            or not HEX.fullmatch(value["candidateRowSha256"])
            or not isinstance(value.get("holdRecordSha256"), str)
            or not HEX.fullmatch(value["holdRecordSha256"])
            or not isinstance(value.get("operationId"), str)
            or not OPERATION.fullmatch(value["operationId"])
            or value.get("decision") != DECISION
            or not isinstance(value.get("reason"), str)
            or value["reason"] != value["reason"].strip()
            or not 20 <= len(value["reason"]) <= 400):
        return 422, {"error": "候補版、先行HOLD版、業務保留、理由（20〜400文字）を入力してください。採用や送信は選べません。"}
    if (value["candidateRowSha256"] != EXPECTED_CANDIDATE_SHA
            or value["holdRecordSha256"] != EXPECTED_HOLD_SHA):
        return 409, {"error": "候補または先行HOLDの保存版が一致しません。画面を読み直してください。"}
    with checks.LOCK:
        # The old HOLD is historical once the fixed reference document changes.
        # This check occurs under the same lock as the revision append, before
        # the old idempotency path can return 200 or a new row can be inserted.
        import source_revision_invalidation as invalidation
        if invalidation.is_stale(request_id):
            return 409, {"error": "参照資料が改版されました。旧候補・旧HOLDでは採否を再送できません。"}
        try:
            candidate = _basis(request_id)
        except (ValueError, sqlite3.Error):
            return 409, {"error": "候補または業務状態が変わりました。"}
        if candidate is None:
            return 409, {"error": "候補が保存されていません。"}
        with checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # A different process may have committed the revision between the
            # early check above and this write transaction. Check the same DB
            # snapshot before the old operation-id replay is considered.
            if invalidation.is_stale_in(db, request_id):
                return 409, {"error": "参照資料が改版されました。旧候補・旧HOLDでは採否を再送できません。"}
            existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
            if existing is not None:
                saved = _verified(existing, candidate)
                if (saved["operationId"] == value["operationId"]
                        and saved["reason"] == value["reason"]
                        and saved["candidateRowSha256"] == value["candidateRowSha256"]
                        and saved["priorBusinessHoldSha256"] == value["holdRecordSha256"]):
                    return 200, saved
                return 409, {"error": "別の採否判断が既に保存済みです。"}
            try:
                if _basis(request_id) != candidate:
                    return 409, {"error": "保存直前に候補または業務状態が変わりました。"}
            except (ValueError, sqlite3.Error):
                return 409, {"error": "保存直前に候補または業務状態が変わりました。"}
            row = {
                "request_id": request_id,
                "id": "SOR-" + uuid4().hex[:12].upper(),
                "operation_id": value["operationId"],
                "candidate_row_sha256": candidate["rowSha256"],
                "candidate_text_sha256": candidate["candidateTextSha256"],
                "prior_business_hold_sha256": candidate["holdRecordSha256"],
                "original_reply_sha256": candidate["originalReplySha256"],
                "decision": DECISION,
                "reason": value["reason"],
                "actor_role": ACTOR,
                "created_at_utc": datetime.now(timezone.utc).isoformat(),
            }
            body = _body(row)
            columns = tuple(row) + ("record_sha256",)
            values = tuple(row.values()) + (controller.digest(body),)
            db.execute(f"INSERT INTO {TABLE} ({','.join(columns)}) VALUES "
                       f"({','.join('?' for _ in values)})", values)
    return 201, read(request_id)
