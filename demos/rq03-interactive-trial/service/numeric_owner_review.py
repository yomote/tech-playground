"""Append-only synthetic owner HOLD for the 15:05 numeric-only candidate.

The actor is a root proxy in an isolated copy. This does not authenticate a
real employee, approve physical fit, adopt the candidate, or send to a client.
"""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import re
import sqlite3
from uuid import uuid4

import controller
import reference_numeric_only_agent as candidate_store
import verification_agent as checks


CASE_ID = candidate_store.CASE_ID
TABLE = "synthetic_numeric_only_owner_reviews"
EXPECTED_CANDIDATE_SHA = "907ee72baa13edebdf61ade0d603abeeaced606bed722c653c39ec2ed3ea6003"
EXPECTED_DOCUMENT_SHA = "f6446071fd789c9eb6229e84e9991f128fd5478f3e39781fd4b68677da1b2485"
EXPECTED_REVISION_SHA = "89f0f375c86a07346b5e16d72b19155369e286f6d0a08c9cc5f658cf119cd19c"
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
          current_document_sha256 TEXT NOT NULL,
          revision_record_sha256 TEXT NOT NULL,
          original_reply_sha256 TEXT NOT NULL,
          decision TEXT NOT NULL,
          reason TEXT NOT NULL,
          actor_role TEXT NOT NULL,
          created_at_utc TEXT NOT NULL,
          record_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS numeric_owner_review_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'numeric_owner_review_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS numeric_owner_review_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'numeric_owner_review_append_only');
          END;
        """)


def _basis(request_id: str) -> tuple[dict, dict]:
    if request_id != CASE_ID:
        raise KeyError("case_not_selected")
    candidate = candidate_store.read(request_id)
    if candidate is None:
        raise KeyError("candidate_not_found")
    source = candidate_store.NUMERIC_SOURCE
    source_sha = sha256(source.read_bytes()).hexdigest() if source.is_file() else ""
    business = controller.status(request_id)
    if (candidate["rowSha256"] != EXPECTED_CANDIDATE_SHA
            or candidate["currentDocumentSha256"] != EXPECTED_DOCUMENT_SHA
            or candidate["revisionRecordSha256"] != EXPECTED_REVISION_SHA
            or source_sha != EXPECTED_DOCUMENT_SHA
            or candidate["candidateState"] != "pending_new_human_review_unsent"
            or candidate["candidateAdopted"] is not False
            or candidate["customerSent"] is not False
            or candidate["physicalMeasurementVerified"] is not False
            or candidate["physicalFitApproved"] is not False
            or candidate["quoteIssued"] is not False
            or candidate["orderRegistered"] is not False
            or business["counts"]["quotes"] != 0
            or business["counts"]["sales_orders"] != 0):
        raise ValueError("numeric_candidate_or_business_state_changed")
    return candidate, business


def _body(row: sqlite3.Row | dict) -> dict:
    return {
        "requestId": row["request_id"],
        "reviewId": row["id"],
        "operationId": row["operation_id"],
        "candidateRowSha256": row["candidate_row_sha256"],
        "candidateTextSha256": row["candidate_text_sha256"],
        "currentDocumentSha256": row["current_document_sha256"],
        "revisionRecordSha256": row["revision_record_sha256"],
        "originalReplySha256": row["original_reply_sha256"],
        "decision": row["decision"],
        "reason": row["reason"],
        "actorRole": row["actor_role"],
        "reviewScope": "fixed_synthetic_numeric_only_candidate",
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
            or row["current_document_sha256"] != EXPECTED_DOCUMENT_SHA
            or row["revision_record_sha256"] != EXPECTED_REVISION_SHA
            or row["original_reply_sha256"] != candidate["originalReplySha256"]
            or row["decision"] != DECISION
            or row["actor_role"] != ACTOR
            or row["reason"] != row["reason"].strip()
            or not 20 <= len(row["reason"]) <= 400
            or row["record_sha256"] != controller.digest(body)):
        raise ValueError("numeric_owner_review_integrity_invalid")
    return {**body, "recordSha256": row["record_sha256"]}


def read(request_id: str) -> dict | None:
    candidate, _ = _basis(request_id)
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    return _verified(row, candidate) if row is not None else None


def state(request_id: str) -> dict:
    candidate, business = _basis(request_id)
    review = read(request_id)
    revision, previous_candidate, previous_review, _ = candidate_store._basis(request_id)
    source = revision["newDocument"]
    return {
        "classification": "saved_local_real_model_candidate_plus_local_root_proxy_synthetic_review",
        "currentCycleNewModelInference": False,
        "requestId": request_id,
        "source": {k: source[k] for k in (
            "documentId", "version", "documentSha256", "nominalPanelVoltageMinV",
            "nominalPanelVoltageMaxV", "syntheticTrialUpperToleranceV",
            "observedLowV", "observedHighV", "physicalMeasurementVerified",
            "physicalFitApproved")},
        "candidate": {k: candidate[k] for k in (
            "runId", "rowSha256", "currentDocumentSha256", "revisionRecordSha256",
            "candidateText", "candidateTextSha256", "structuredFacts", "agentEvents",
            "candidateOrigin", "createdAtUtc")},
        "previousDecision": {
            "scope": "older_v2_candidate_only",
            "candidateRowSha256": previous_candidate["rowSha256"],
            "reviewRecordSha256": previous_review["recordSha256"],
            "decision": previous_review["decision"],
            "currentCandidateAffected": False,
        },
        "review": review,
        "business": {
            "reviewState": "business_hold_unsent" if review else "pending_synthetic_owner_review_unsent",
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
            or set(value) != {"candidateRowSha256", "currentDocumentSha256", "operationId", "decision", "reason"}
            or not isinstance(value.get("candidateRowSha256"), str)
            or not HEX.fullmatch(value["candidateRowSha256"])
            or not isinstance(value.get("currentDocumentSha256"), str)
            or not HEX.fullmatch(value["currentDocumentSha256"])
            or not isinstance(value.get("operationId"), str)
            or not OPERATION.fullmatch(value["operationId"])
            or value.get("decision") != DECISION
            or not isinstance(value.get("reason"), str)
            or value["reason"] != value["reason"].strip()
            or not 20 <= len(value["reason"]) <= 400):
        return 422, {"error": "今回の候補版と資料版、業務保留、理由（20〜400文字）を入力してください。採用や送信は選べません。"}
    if (value["candidateRowSha256"] != EXPECTED_CANDIDATE_SHA
            or value["currentDocumentSha256"] != EXPECTED_DOCUMENT_SHA):
        return 409, {"error": "候補または数値資料の保存版が一致しません。画面を読み直してください。"}
    with checks.LOCK:
        try:
            candidate, _ = _basis(request_id)
        except (KeyError, ValueError, sqlite3.Error):
            return 409, {"error": "候補または業務状態が変わりました。"}
        with checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                fresh, _ = _basis(request_id)
            except (KeyError, ValueError, sqlite3.Error):
                return 409, {"error": "保存直前に候補または業務状態が変わりました。"}
            if fresh != candidate:
                return 409, {"error": "保存直前に候補または業務状態が変わりました。"}
            existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
            if existing is not None:
                saved = _verified(existing, candidate)
                if (saved["operationId"] == value["operationId"]
                        and saved["reason"] == value["reason"]
                        and saved["candidateRowSha256"] == value["candidateRowSha256"]
                        and saved["currentDocumentSha256"] == value["currentDocumentSha256"]):
                    return 200, saved
                return 409, {"error": "別の採否判断が既に保存済みです。"}
            row = {
                "request_id": request_id,
                "id": "NOR-" + uuid4().hex[:12].upper(),
                "operation_id": value["operationId"],
                "candidate_row_sha256": candidate["rowSha256"],
                "candidate_text_sha256": candidate["candidateTextSha256"],
                "current_document_sha256": EXPECTED_DOCUMENT_SHA,
                "revision_record_sha256": EXPECTED_REVISION_SHA,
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
