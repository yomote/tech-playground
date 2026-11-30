"""Append a fixed synthetic reference revision and invalidate old review bases.

This is an isolated policy trial. The source manifest, old candidate, both HOLD
records, original reply, and business tables remain immutable. The new version
is a synthetic document fixture, not a physical measurement or real approval.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
import sqlite3
from uuid import uuid4

import controller
import structured_candidate_owner_review as owner_review
import verification_agent as checks
import voltage_tolerance_revision as voltage_source


CASE_ID = owner_review.CASE_ID
TABLE = "synthetic_reference_revision_invalidation"
ACTOR = "root_proxy_synthetic_owner"
HEX = re.compile(r"[a-f0-9]{64}\Z")
OPERATION = owner_review.OPERATION
NEW_DOCUMENT_ID = "SYN-TS40-VOLTAGE-TOLERANCE-20261130-v3"
NEW_VERSION = "3"
NEW_NOTE = (
    "固定合成試験の上限を5.25Vから5.0Vに変更。旧候補の5.2Vは新版の"
    "試験上限外。盤端の現物信号・配線条件・9台の容量は未測定・未承認。"
)


def _documents() -> tuple[dict, dict]:
    saved = voltage_source.read(CASE_ID)
    if (saved is None
            or saved["sourceDocumentId"] != "SYN-TS40-VOLTAGE-TOLERANCE-20261129-v2"
            or saved["sourceVersion"] != "2"
            or saved["source"]["syntheticTrialUpperToleranceV"] != 5.25
            or saved["source"]["observedHighV"] != 5.2
            or saved["source"]["screeningResult"] != "inside_synthetic_trial_tolerance_only"
            or saved["decision"] != "conditional_synthetic_accept"):
        raise ValueError("fixed_source_fixture_changed")
    original = saved["source"]
    revised = {key: item for key, item in original.items()
               if key != "documentSha256"}
    revised.update({"documentId": NEW_DOCUMENT_ID, "version": NEW_VERSION,
                    "priorDocumentId": original["documentId"],
                    "priorSourceSha256": original["documentSha256"],
                    "syntheticTrialUpperToleranceV": 5.0,
                    "screeningResult": "outside_synthetic_trial_tolerance_hold",
                    "note": NEW_NOTE})
    revised["documentSha256"] = controller.digest(revised)
    return original, revised


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY,
          id TEXT NOT NULL UNIQUE,
          operation_id TEXT NOT NULL UNIQUE,
          prior_document_id TEXT NOT NULL,
          prior_document_version TEXT NOT NULL,
          prior_document_sha256 TEXT NOT NULL,
          new_document_id TEXT NOT NULL,
          new_document_version TEXT NOT NULL,
          new_document_sha256 TEXT NOT NULL,
          new_document_json TEXT NOT NULL,
          candidate_row_sha256 TEXT NOT NULL,
          owner_review_sha256 TEXT NOT NULL,
          prior_business_hold_sha256 TEXT NOT NULL,
          original_reply_sha256 TEXT NOT NULL,
          reason TEXT NOT NULL,
          actor_role TEXT NOT NULL,
          created_at_utc TEXT NOT NULL,
          record_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS synthetic_reference_revision_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'synthetic_reference_revision_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS synthetic_reference_revision_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'synthetic_reference_revision_append_only');
          END;
        """)


def _basis(request_id: str) -> tuple[dict, dict, dict, dict]:
    if request_id != CASE_ID:
        raise KeyError("case_not_found")
    prior_doc, new_doc = _documents()
    candidate = owner_review._basis(request_id)
    review = owner_review.read(request_id)
    if candidate is None or review is None:
        raise ValueError("saved_candidate_and_owner_hold_required")
    if (candidate["rowSha256"] != owner_review.EXPECTED_CANDIDATE_SHA
            or candidate["holdRecordSha256"] != owner_review.EXPECTED_HOLD_SHA
            or review["recordSha256"] != "7325c5b52347b7b50a47f177e7f77ac8b6cc280088755aa82fac511eff186dd8"
            or review["candidateRowSha256"] != candidate["rowSha256"]
            or review["priorBusinessHoldSha256"] != candidate["holdRecordSha256"]
            or review["originalReplySha256"] != candidate["originalReplySha256"]):
        raise ValueError("fixed_owner_review_basis_changed")
    return prior_doc, new_doc, candidate, review


def _body(row: sqlite3.Row | dict) -> dict:
    return {
        "requestId": row["request_id"],
        "revisionId": row["id"],
        "operationId": row["operation_id"],
        "priorDocumentId": row["prior_document_id"],
        "priorDocumentVersion": row["prior_document_version"],
        "priorDocumentSha256": row["prior_document_sha256"],
        "newDocumentId": row["new_document_id"],
        "newDocumentVersion": row["new_document_version"],
        "newDocumentSha256": row["new_document_sha256"],
        "candidateRowSha256": row["candidate_row_sha256"],
        "ownerReviewSha256": row["owner_review_sha256"],
        "priorBusinessHoldSha256": row["prior_business_hold_sha256"],
        "originalReplySha256": row["original_reply_sha256"],
        "reason": row["reason"],
        "actorRole": row["actor_role"],
        "createdAtUtc": row["created_at_utc"],
    }


def _verified(row: sqlite3.Row, basis: tuple[dict, dict, dict, dict]) -> dict:
    old_doc, new_doc, candidate, review = basis
    body = _body(row)
    if (row["prior_document_id"] != old_doc["documentId"]
            or row["prior_document_version"] != old_doc["version"]
            or row["prior_document_sha256"] != old_doc["documentSha256"]
            or row["new_document_id"] != new_doc["documentId"]
            or row["new_document_version"] != new_doc["version"]
            or row["new_document_sha256"] != new_doc["documentSha256"]
            or row["new_document_json"] != controller.canonical(new_doc)
            or row["candidate_row_sha256"] != candidate["rowSha256"]
            or row["owner_review_sha256"] != review["recordSha256"]
            or row["prior_business_hold_sha256"] != candidate["holdRecordSha256"]
            or row["original_reply_sha256"] != candidate["originalReplySha256"]
            or row["actor_role"] != ACTOR
            or row["reason"] != row["reason"].strip()
            or not 20 <= len(row["reason"]) <= 400
            or row["record_sha256"] != controller.digest(body)):
        raise ValueError("reference_revision_integrity_invalid")
    return {**body, "recordSha256": row["record_sha256"],
            "newDocument": new_doc, "syntheticFixtureOnly": True}


def read(request_id: str) -> dict | None:
    if request_id != CASE_ID:
        return None
    basis = _basis(request_id)
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    return _verified(row, basis) if row is not None else None


def is_stale(request_id: str) -> bool:
    if request_id != CASE_ID:
        return False
    with checks.LOCK, checks._connect() as db:
        return is_stale_in(db, request_id)


def is_stale_in(db: sqlite3.Connection, request_id: str) -> bool:
    """Read freshness in the caller's write transaction before idempotency."""
    if request_id != CASE_ID:
        return False
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (TABLE,)).fetchone()
    if not exists:
        return False
    return db.execute(f"SELECT 1 FROM {TABLE} WHERE request_id=?",
                      (request_id,)).fetchone() is not None


def state(request_id: str) -> dict:
    old_doc, new_doc, candidate, review = _basis(request_id)
    revision = read(request_id)
    previous = owner_review.state(request_id)
    previous["classification"] = "prior_local_real_model_saved_run_plus_synthetic_reference_revision"
    previous["referenceDocument"] = {
        "prior": {key: old_doc[key] for key in ("documentId", "version", "documentSha256", "syntheticTrialUpperToleranceV")},
        "proposed": {key: new_doc[key] for key in ("documentId", "version", "documentSha256", "syntheticTrialUpperToleranceV", "note")},
        "current": {key: (new_doc if revision else old_doc)[key]
                    for key in ("documentId", "version", "documentSha256", "syntheticTrialUpperToleranceV")},
    }
    previous["revision"] = revision
    previous["freshness"] = {
        "candidateReusable": revision is None,
        "ownerReviewReusable": revision is None,
        "priorBusinessHoldReusable": revision is None,
        "oldReviewPostAllowed": False,
        "status": "stale_due_to_reference_revision" if revision else "prior_version_current",
        "nextAction": "新資料をAgentが再読し、根拠を確認して新候補を保存する" if revision else "合成所有者役が資料版を更新する",
    }
    previous["business"]["reviewState"] = (
        "reference_revision_requires_new_candidate_and_review_unsent"
        if revision else "business_hold_unsent")
    previous["business"]["priorBusinessHoldUnchanged"] = True
    previous["business"]["ownerReviewUnchanged"] = True
    previous["business"]["originalReplyUnchanged"] = True
    return previous


def record(request_id: str, value: dict) -> tuple[int, dict]:
    required = {"candidateRowSha256", "ownerReviewSha256", "priorDocumentSha256",
                "newDocumentSha256", "operationId", "reason"}
    if (not isinstance(value, dict) or set(value) != required
            or any(not isinstance(value.get(key), str) or not HEX.fullmatch(value[key])
                   for key in ("candidateRowSha256", "ownerReviewSha256",
                               "priorDocumentSha256", "newDocumentSha256"))
            or not isinstance(value.get("operationId"), str)
            or not OPERATION.fullmatch(value["operationId"])
            or not isinstance(value.get("reason"), str)
            or value["reason"] != value["reason"].strip()
            or not 20 <= len(value["reason"]) <= 400):
        return 422, {"error": "旧候補・旧HOLD・資料の保存版と理由（20〜400文字）を入力してください。"}
    with checks.LOCK:
        try:
            basis = _basis(request_id)
        except (KeyError, ValueError, sqlite3.Error):
            return 409, {"error": "旧候補・旧HOLD・業務状態を確認できません。"}
        old_doc, new_doc, candidate, review = basis
        if (value["candidateRowSha256"] != candidate["rowSha256"]
                or value["ownerReviewSha256"] != review["recordSha256"]
                or value["priorDocumentSha256"] != old_doc["documentSha256"]
                or value["newDocumentSha256"] != new_doc["documentSha256"]):
            return 409, {"error": "候補・HOLD・資料版の保存値が一致しません。画面を読み直してください。"}
        with checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
            if existing is not None:
                saved = _verified(existing, basis)
                if (saved["operationId"] == value["operationId"]
                        and saved["reason"] == value["reason"]):
                    return 200, saved
                return 409, {"error": "別の資料改版が既に保存済みです。"}
            if _basis(request_id) != basis:
                return 409, {"error": "保存直前に候補・HOLD・資料版が変わりました。"}
            row = {
                "request_id": request_id,
                "id": "SRV-" + uuid4().hex[:12].upper(),
                "operation_id": value["operationId"],
                "prior_document_id": old_doc["documentId"],
                "prior_document_version": old_doc["version"],
                "prior_document_sha256": old_doc["documentSha256"],
                "new_document_id": new_doc["documentId"],
                "new_document_version": new_doc["version"],
                "new_document_sha256": new_doc["documentSha256"],
                "new_document_json": controller.canonical(new_doc),
                "candidate_row_sha256": candidate["rowSha256"],
                "owner_review_sha256": review["recordSha256"],
                "prior_business_hold_sha256": candidate["holdRecordSha256"],
                "original_reply_sha256": candidate["originalReplySha256"],
                "reason": value["reason"],
                "actor_role": ACTOR,
                "created_at_utc": datetime.now(timezone.utc).isoformat(),
            }
            columns = tuple(row) + ("record_sha256",)
            values = tuple(row.values()) + (controller.digest(_body(row)),)
            db.execute(f"INSERT INTO {TABLE} ({','.join(columns)}) VALUES "
                       f"({','.join('?' for _ in values)})", values)
    return 201, read(request_id)
