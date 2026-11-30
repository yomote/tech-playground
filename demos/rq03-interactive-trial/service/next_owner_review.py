"""Append-only root-proxy HOLD of the 17:05 synthetic unsent candidate.

This is a local trial. It neither authenticates an employee nor approves
physical fit, adopts a draft, issues a quote, or sends to a customer.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import re
import sqlite3
from uuid import uuid4

import controller
import numeric_hold_reread_agent as current_store
import numeric_owner_review as prior_owner
import reference_numeric_only_agent as source_store
import verification_agent as checks

CASE_ID = current_store.CASE_ID
TABLE = "synthetic_next_numeric_owner_reviews"
EXPECTED_CANDIDATE_SHA = "90e1a9b9d701962d08b13f408f68cf5268b40989ed5563c1fbcb28f99905e0d7"
EXPECTED_TEXT_SHA = "90b678b8e75295d72aac2b976fa2a75d8505a01fbd53f0feb7e19c5868b564ad"
EXPECTED_DOCUMENT_SHA = "f6446071fd789c9eb6229e84e9991f128fd5478f3e39781fd4b68677da1b2485"
EXPECTED_PRIOR_HOLD_SHA = "6355be5c6c013aa562097294cd849ac448a2e01e731b1eb9002754d6ef418f26"
DECISION = "business_hold"
ACTOR = "root_proxy_synthetic_owner"
HEX = re.compile(r"[a-f0-9]{64}\Z")
OPERATION = prior_owner.OPERATION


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
          prior_hold_record_sha256 TEXT NOT NULL,
          original_reply_sha256 TEXT NOT NULL,
          decision TEXT NOT NULL,
          reason TEXT NOT NULL,
          actor_role TEXT NOT NULL,
          created_at_utc TEXT NOT NULL,
          record_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS next_numeric_owner_review_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'next_numeric_owner_review_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS next_numeric_owner_review_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'next_numeric_owner_review_append_only');
          END;
        """)


def _basis(request_id: str) -> tuple[dict, dict, dict, dict]:
    if request_id != CASE_ID:
        raise KeyError("case_not_selected")
    candidate = current_store.read(request_id)
    old_hold = prior_owner.read(request_id)
    source = source_store.NUMERIC_SOURCE
    source_sha = sha256(source.read_bytes()).hexdigest() if source.is_file() else ""
    business = controller.status(request_id)
    facts = candidate["structuredFacts"] if candidate else {}
    pending = facts.get("pendingChecks") if isinstance(facts, dict) else None
    if (candidate is None or old_hold is None
            or candidate["rowSha256"] != EXPECTED_CANDIDATE_SHA
            or candidate["candidateTextSha256"] != EXPECTED_TEXT_SHA
            or candidate["currentDocumentSha256"] != EXPECTED_DOCUMENT_SHA
            or candidate["ownerHoldRecordSha256"] != EXPECTED_PRIOR_HOLD_SHA
            or old_hold["recordSha256"] != EXPECTED_PRIOR_HOLD_SHA
            or old_hold["candidateRowSha256"] == EXPECTED_CANDIDATE_SHA
            or old_hold["decision"] != DECISION
            or source_sha != EXPECTED_DOCUMENT_SHA
            or facts.get("observedHighV") != 5.2
            or facts.get("currentTrialUpperV") != 5.0
            or facts.get("highWithinCurrentTrial") is not False
            or facts.get("observedLowV") != 0.2
            or facts.get("lowWithinNominal") is not True
            or facts.get("physicalMeasurementVerified") is not False
            or facts.get("physicalFitApproved") is not False
            or facts.get("candidateAdopted") is not False
            or facts.get("customerSent") is not False
            or not isinstance(pending, list) or len(pending) != 6
            or any(item.get("pending") is not True or item.get("owner") != ("技術担当" if i < 4 else "営業担当")
                   for i, item in enumerate(pending))
            or candidate["candidateAdopted"] is not False
            or candidate["customerSent"] is not False
            or candidate["physicalMeasurementVerified"] is not False
            or candidate["physicalFitApproved"] is not False
            or candidate["quoteIssued"] is not False
            or candidate["orderRegistered"] is not False
            or business["counts"]["quotes"] != 0
            or business["counts"]["sales_orders"] != 0):
        raise ValueError("new_candidate_or_business_state_changed")
    return candidate, old_hold, source_store._basis(request_id)[0]["newDocument"], business


def _body(row: sqlite3.Row | dict) -> dict:
    return {
        "requestId": row["request_id"], "reviewId": row["id"],
        "operationId": row["operation_id"],
        "candidateRowSha256": row["candidate_row_sha256"],
        "candidateTextSha256": row["candidate_text_sha256"],
        "currentDocumentSha256": row["current_document_sha256"],
        "priorHoldRecordSha256": row["prior_hold_record_sha256"],
        "originalReplySha256": row["original_reply_sha256"],
        "decision": row["decision"], "reason": row["reason"],
        "actorRole": row["actor_role"],
        "reviewScope": "fixed_synthetic_next_numeric_candidate",
        "candidateAdopted": False, "originalReplyUnchanged": True,
        "physicalMeasurementVerified": False, "physicalFitApproved": False,
        "customerSent": False, "quoteIssued": False, "orderRegistered": False,
        "createdAtUtc": row["created_at_utc"],
    }


def _verified(row: sqlite3.Row, candidate: dict, old_hold: dict) -> dict:
    body = _body(row)
    if (row["candidate_row_sha256"] != candidate["rowSha256"]
            or row["candidate_text_sha256"] != candidate["candidateTextSha256"]
            or row["current_document_sha256"] != EXPECTED_DOCUMENT_SHA
            or row["prior_hold_record_sha256"] != old_hold["recordSha256"]
            or row["original_reply_sha256"] != old_hold["originalReplySha256"]
            or row["decision"] != DECISION or row["actor_role"] != ACTOR
            or row["reason"] != row["reason"].strip()
            or not 20 <= len(row["reason"]) <= 400
            or row["record_sha256"] != controller.digest(body)):
        raise ValueError("next_numeric_owner_review_integrity_invalid")
    return {**body, "recordSha256": row["record_sha256"]}


def read(request_id: str) -> dict | None:
    candidate, old_hold, _, _ = _basis(request_id)
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    return _verified(row, candidate, old_hold) if row is not None else None


def state(request_id: str) -> dict:
    candidate, old_hold, source, business = _basis(request_id)
    review = read(request_id)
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
            "runId", "rowSha256", "currentDocumentSha256", "ownerHoldRecordSha256",
            "candidateText", "candidateTextSha256", "structuredFacts", "agentEvents",
            "candidateOrigin", "createdAtUtc")},
        "previousDecision": {
            "scope": "previous_v3_candidate_only",
            "candidateRowSha256": old_hold["candidateRowSha256"],
            "reviewRecordSha256": old_hold["recordSha256"],
            "decision": old_hold["decision"],
            "currentCandidateAffected": False,
        },
        "review": review,
        "business": {
            "reviewState": "business_hold_unsent" if review else "pending_synthetic_owner_review_unsent",
            "originalReplyUnchanged": True,
            "candidateAdopted": False, "physicalMeasurementVerified": False,
            "physicalFitApproved": False, "customerSent": False,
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
        return 422, {"error": "新候補版と資料版、業務保留、理由（20〜400文字）を入力してください。採用や送信は選べません。"}
    if (value["candidateRowSha256"] != EXPECTED_CANDIDATE_SHA
            or value["currentDocumentSha256"] != EXPECTED_DOCUMENT_SHA):
        return 409, {"error": "候補または数値資料の保存版が一致しません。画面を読み直してください。"}
    with checks.LOCK:
        try:
            candidate, old_hold, _, _ = _basis(request_id)
        except (KeyError, ValueError, sqlite3.Error):
            return 409, {"error": "新候補または業務状態が変わりました。"}
        with checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                fresh, fresh_hold, _, _ = _basis(request_id)
            except (KeyError, ValueError, sqlite3.Error):
                return 409, {"error": "保存直前に候補または業務状態が変わりました。"}
            if fresh != candidate or fresh_hold != old_hold:
                return 409, {"error": "保存直前に候補または業務状態が変わりました。"}
            existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
            if existing is not None:
                saved = _verified(existing, candidate, old_hold)
                if (saved["operationId"] == value["operationId"]
                        and saved["reason"] == value["reason"]
                        and saved["candidateRowSha256"] == value["candidateRowSha256"]
                        and saved["currentDocumentSha256"] == value["currentDocumentSha256"]):
                    return 200, saved
                return 409, {"error": "別の採否判断が既に保存済みです。"}
            row = {
                "request_id": request_id, "id": "NNR-" + uuid4().hex[:12].upper(),
                "operation_id": value["operationId"],
                "candidate_row_sha256": candidate["rowSha256"],
                "candidate_text_sha256": candidate["candidateTextSha256"],
                "current_document_sha256": EXPECTED_DOCUMENT_SHA,
                "prior_hold_record_sha256": old_hold["recordSha256"],
                "original_reply_sha256": old_hold["originalReplySha256"],
                "decision": DECISION, "reason": value["reason"],
                "actor_role": ACTOR, "created_at_utc": datetime.now(timezone.utc).isoformat(),
            }
            body = _body(row)
            columns = tuple(row) + ("record_sha256",)
            values = tuple(row.values()) + (controller.digest(body),)
            db.execute(f"INSERT INTO {TABLE} ({','.join(columns)}) VALUES "
                       f"({','.join('?' for _ in values)})", values)
    return 201, read(request_id)
