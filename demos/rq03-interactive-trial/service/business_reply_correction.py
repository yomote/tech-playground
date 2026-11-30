"""Append-only correction candidate for one fixed synthetic, unsent reply.

The eighth Agent draft was accepted for internal reference only. This module
does not adopt that draft, replace the original business reply, or send it.
The service composes a separate candidate from the checked synthetic facts;
a later, separate business decision is required before any adoption.
"""

from __future__ import annotations

import json
import re
import sqlite3
from hashlib import sha256
from uuid import uuid4

import controller
import model_text_eighth_revision_review as eighth_review
import verification_agent as checks
import voltage_tolerance_bound


CASE_ID = "RFQ-NEW-9987F03F7C21"
TABLE = "synthetic_business_reply_correction_candidates"
OLD_REPLY_SHA = "7b2be5e3f22a291c62eb43c4648d1b3e8022186dba8e98c92f78f4fd9f55f165"
OLD_TEXT_SHA = "bed09b74a0ef8941af012710add9f6af918ee4f15abb5dba7553a21d85b0e391"
BOUND_ROW_SHA = "4051ae110ec582d9d393c686368e6e8eb5a22f84ad1a65dbd75c0cfc2ded695b"
EIGHTH_ROW_SHA = eighth_review.TARGET_SHA
EIGHTH_REVIEW_SHA = "33dbfe73a1ba8ddf14f98a54a54bfabaabea5d8836c749a475bc5f1c013577f3"
HEX = re.compile(r"[a-f0-9]{64}\Z")
OPERATION = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-[1-8][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}\Z")

# Fixed synthetic source facts only. The original row is immutable and still
# contains the known false combined-overlimit sentence.
CANDIDATE_TEXT = (
    "合成TS-40を9台、既存盤0–5V・配線8mで使う相談です。"
    "固定合成の盤端模擬信号0.2Vは名目0–5.0V内です。"
    "5.2Vは名目上限5.0Vを超えますが、固定合成資料の試験上限5.25V以内という条件付き判断です。"
    "この合成試験は現物の測定結果でも適合承認でもありません。"
    "盤配線、機器容量、配線距離・信号品質、変換器適合は技術担当が、"
    "正式価格、出荷可否は営業担当が個別に確認します。"
    "六件とも未確認で、人の確認待ちです。"
    "現物適合は未承認で、顧客への返答、見積発行、受注登録は行っていません。"
)


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          operation_id TEXT NOT NULL UNIQUE,
          old_reply_sha256 TEXT NOT NULL, old_text_sha256 TEXT NOT NULL,
          bound_row_sha256 TEXT NOT NULL,
          eighth_row_sha256 TEXT NOT NULL, eighth_review_sha256 TEXT NOT NULL,
          candidate_text TEXT NOT NULL, candidate_text_sha256 TEXT NOT NULL,
          created_at TEXT NOT NULL, row_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS business_reply_correction_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'business_reply_correction_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS business_reply_correction_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'business_reply_correction_append_only');
          END;
        """)


def _review_hash(row: sqlite3.Row) -> str:
    body = {
        "id": row["id"], "requestId": row["request_id"],
        "eighthRunId": row["eighth_run_id"],
        "eighthRowSha256": row["eighth_row_sha256"],
        "seventhReturnRecordSha256": row["seventh_return_record_sha256"],
        "operationId": row["operation_id"],
        "actorSubject": row["actor_subject"],
        "actorIssuer": row["actor_issuer"],
        "actorVirtualUserId": row["actor_virtual_user_id"],
        "actorFgaUser": row["actor_fga_user"],
        "decision": row["decision"], "reason": row["reason"],
        "reviewScope": eighth_review.SCOPE,
        "modelTextAdopted": False, "businessReplyUnchanged": True,
        "physicalFitApproved": False, "customerSent": False,
        "quoteIssued": False, "orderRegistered": False,
        "createdAtUtc": row["created_at"],
    }
    return controller.digest(body)


def _basis(request_id: str) -> dict | None:
    if request_id != CASE_ID:
        return None
    with checks.LOCK, checks._connect() as db:
        old = db.execute("SELECT * FROM bound_voltage_resolution_runs WHERE request_id=?",
                         (request_id,)).fetchone()
        eighth = db.execute("SELECT * FROM semantic_model_text_eighth_revisions WHERE request_id=?",
                            (request_id,)).fetchone()
        review = db.execute("SELECT * FROM semantic_model_text_eighth_revision_reviews WHERE request_id=?",
                            (request_id,)).fetchone()
        if old is not None:
            # A newer source disposition or resolution makes this fixed old
            # reply an unsafe correction base, even when its row still exists.
            for table in (
                "resolution_runs", "resolution_revision_runs",
                "resolution_remeasurement_runs", "resolution_remeasurement_decision_runs",
                "resolution_provenance_runs", "resolution_source_revision_runs",
                "resolution_source_condition_runs",
                "resolution_source_condition_correction_runs",
            ):
                newer = db.execute(
                    f"SELECT 1 FROM {table} WHERE request_id=? "
                    "AND COALESCE(ended_at, started_at)>? LIMIT 1",
                    (request_id, old["created_at"]),
                ).fetchone()
                if newer is not None:
                    raise ValueError("correction_source_no_longer_current")
            for table in (
                "resolution_voltage_tolerance_runs",
                "technical_check_source_condition_corrections",
                "technical_check_source_conditions", "voltage_tolerance_revisions",
            ):
                newer = db.execute(
                    f"SELECT 1 FROM {table} WHERE request_id=? AND created_at>? LIMIT 1",
                    (request_id, old["created_at"]),
                ).fetchone()
                if newer is not None:
                    raise ValueError("correction_source_no_longer_current")
            semantic = db.execute(
                "SELECT reply_json FROM semantic_voltage_resolution_runs "
                "WHERE request_id=? AND created_at>?", (request_id, old["created_at"]),
            ).fetchone()
            if semantic is not None and semantic["reply_json"] != old["reply_json"]:
                raise ValueError("correction_source_no_longer_current")
    if old is None or eighth is None or review is None:
        return None
    reply = json.loads(old["reply_json"])
    events = json.loads(eighth["events_json"])
    eighth_body = {
        "requestId": request_id, "runId": eighth["id"],
        "operationId": eighth["operation_id"],
        "priorSeventhRowSha256": eighth["prior_seventh_row_sha256"],
        "seventhReviewRecordSha256": eighth["seventh_review_record_sha256"],
        "safeReplySha256": eighth["safe_reply_sha256"],
        "modelId": eighth["model_id"], "modelDigest": eighth["model_digest"],
        "agentEvents": events, "revisedText": eighth["revised_text"],
        "semanticReview": json.loads(eighth["semantic_review_json"]),
        "reviewState": "pending_human_acceptance",
        "modelTextAdopted": False, "replyUnchanged": True,
        "customerSent": False, "physicalFitApproved": False,
        "quoteIssued": False, "orderRegistered": False,
        "apiAndToolRoundTripSeconds": eighth["roundtrip_seconds"],
        "pureModelComputeSeconds": None, "costJpy": None,
        "createdAtUtc": eighth["created_at"],
    }
    if (old["row_sha256"] != BOUND_ROW_SHA
            or old["reply_json"] != controller.canonical(reply)
            or controller.digest(reply) != OLD_REPLY_SHA
            or sha256(reply["text"].encode("utf-8")).hexdigest() != OLD_TEXT_SHA
            or reply.get("customerSent") is not False
            or reply.get("readyToReply") is not False
            or reply.get("physicalFitApproved") is not False
            or reply.get("quoteIssued") is not False
            or reply.get("orderRegistered") is not False
            or "0.2V/5.2Vは名目上限5.0Vを超えます" not in reply["text"]
            or eighth["row_sha256"] != EIGHTH_ROW_SHA
            or controller.digest(eighth_body) != EIGHTH_ROW_SHA
            or eighth["safe_reply_sha256"] != OLD_REPLY_SHA
            or len(events) < 5
            or [e.get("kind") for e in events[:4]] != ["tool_read"] * 4
            or events[-1].get("kind") != "submission"
            or events[-1].get("accepted") is not True
            or events[-1].get("revisedTextSha256") != controller.digest(eighth["revised_text"])
            or review["eighth_row_sha256"] != EIGHTH_ROW_SHA
            or review["eighth_run_id"] != eighth["id"]
            or review["record_sha256"] != EIGHTH_REVIEW_SHA
            or review["record_sha256"] != _review_hash(review)
            or review["decision"] != "accepted_for_internal_reference"):
        raise ValueError("correction_source_chain_invalid")
    # This is the same selected resolution the owner status uses; the saved
    # bound row alone is insufficient evidence that it remains current.
    current = voltage_tolerance_bound.read(request_id)
    if (current is None or current.get("status") != "completed"
            or controller.digest(current.get("reply")) != OLD_REPLY_SHA):
        raise ValueError("correction_source_no_longer_current")
    with controller.connect() as db:
        counts = (
            db.execute("SELECT count(*) FROM quotes WHERE request_id=?", (request_id,)).fetchone()[0],
            db.execute("SELECT count(*) FROM sales_orders WHERE request_id=?", (request_id,)).fetchone()[0],
        )
    if counts != (0, 0):
        raise ValueError("business_state_no_longer_pending")
    return {"oldReply": reply, "oldReplySha256": OLD_REPLY_SHA,
            "oldTextSha256": OLD_TEXT_SHA, "boundRowSha256": BOUND_ROW_SHA,
            "eighthRowSha256": EIGHTH_ROW_SHA,
            "eighthReviewRecordSha256": EIGHTH_REVIEW_SHA}


def _body(row: sqlite3.Row, basis: dict) -> dict:
    return {
        "id": row["id"], "requestId": row["request_id"],
        "operationId": row["operation_id"],
        "oldReplySha256": row["old_reply_sha256"],
        "oldTextSha256": row["old_text_sha256"],
        "boundRowSha256": row["bound_row_sha256"],
        "eighthRowSha256": row["eighth_row_sha256"],
        "eighthReviewRecordSha256": row["eighth_review_sha256"],
        "oldReplyText": basis["oldReply"]["text"],
        "candidateText": row["candidate_text"],
        "candidateTextSha256": row["candidate_text_sha256"],
        "candidateOrigin": "deterministic_synthetic_template_from_saved_eighth_basis",
        "businessReviewState": "pending_separate_business_review",
        "eighthReviewScope": eighth_review.SCOPE,
        "newModelInference": False, "modelTextAdopted": False,
        "businessReplyUnchanged": True, "physicalFitApproved": False,
        "customerSent": False, "quoteIssued": False,
        "orderRegistered": False, "createdAtUtc": row["created_at"],
    }


def read(request_id: str) -> dict | None:
    basis = _basis(request_id)
    if basis is None:
        return None
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        return None
    body = _body(row, basis)
    if (row["old_reply_sha256"] != OLD_REPLY_SHA
            or row["old_text_sha256"] != OLD_TEXT_SHA
            or row["bound_row_sha256"] != BOUND_ROW_SHA
            or row["eighth_row_sha256"] != EIGHTH_ROW_SHA
            or row["eighth_review_sha256"] != EIGHTH_REVIEW_SHA
            or row["candidate_text"] != CANDIDATE_TEXT
            or row["candidate_text_sha256"] != sha256(CANDIDATE_TEXT.encode("utf-8")).hexdigest()
            or row["row_sha256"] != controller.digest(body)):
        raise ValueError("correction_candidate_chain_invalid")
    return {**body, "rowSha256": row["row_sha256"]}


def record(request_id: str, value: dict) -> tuple[int, dict]:
    if (set(value) != {"oldReplySha256", "eighthRowSha256",
                       "eighthReviewRecordSha256", "operationId"}
            or any(not isinstance(value.get(key), str) or not HEX.fullmatch(value[key])
                   for key in ("oldReplySha256", "eighthRowSha256", "eighthReviewRecordSha256"))
            or not isinstance(value.get("operationId"), str)
            or not OPERATION.fullmatch(value["operationId"])):
        return 422, {"error": "元返答・第8稿・限定受理の版と操作IDを指定してください。"}
    if (value["oldReplySha256"] != OLD_REPLY_SHA
            or value["eighthRowSha256"] != EIGHTH_ROW_SHA
            or value["eighthReviewRecordSha256"] != EIGHTH_REVIEW_SHA):
        return 409, {"error": "指定した保存版が現在の訂正元と一致しません。"}
    basis = _basis(request_id)
    if basis is None:
        return 409, {"error": "第8稿と元返答がそろっていません。"}
    with checks.LOCK, checks._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
        if existing is not None:
            saved = _body(existing, basis)
            if (existing["old_reply_sha256"] != OLD_REPLY_SHA
                    or existing["old_text_sha256"] != OLD_TEXT_SHA
                    or existing["bound_row_sha256"] != BOUND_ROW_SHA
                    or existing["eighth_row_sha256"] != EIGHTH_ROW_SHA
                    or existing["eighth_review_sha256"] != EIGHTH_REVIEW_SHA
                    or existing["candidate_text"] != CANDIDATE_TEXT
                    or existing["candidate_text_sha256"] != sha256(CANDIDATE_TEXT.encode("utf-8")).hexdigest()
                    or existing["row_sha256"] != controller.digest(saved)):
                raise ValueError("correction_candidate_chain_invalid")
            if existing["operation_id"] == value["operationId"]:
                return 200, {**saved, "rowSha256": existing["row_sha256"]}
            return 409, {"error": "別の訂正候補が保存済みです。"}
        # Recheck both source and business state while the verification DB write
        # lock is held. The original business reply is never updated here.
        if _basis(request_id) != basis:
            return 409, {"error": "保存直前に訂正元が変わりました。"}
        row_id, created = "BRC-" + uuid4().hex[:12].upper(), controller.now()
        seed = {"id": row_id, "request_id": request_id,
                "operation_id": value["operationId"],
                "old_reply_sha256": OLD_REPLY_SHA,
                "old_text_sha256": OLD_TEXT_SHA,
                "bound_row_sha256": BOUND_ROW_SHA,
                "eighth_row_sha256": EIGHTH_ROW_SHA,
                "eighth_review_sha256": EIGHTH_REVIEW_SHA,
                "candidate_text": CANDIDATE_TEXT,
                "candidate_text_sha256": sha256(CANDIDATE_TEXT.encode("utf-8")).hexdigest(),
                "created_at": created}
        class Row(dict):
            pass
        body = _body(Row(seed), basis)
        row_sha = controller.digest(body)
        db.execute(f"INSERT INTO {TABLE} VALUES ({','.join('?' for _ in range(12))})",
                   (request_id, row_id, value["operationId"], OLD_REPLY_SHA,
                    OLD_TEXT_SHA, BOUND_ROW_SHA, EIGHTH_ROW_SHA, EIGHTH_REVIEW_SHA,
                    CANDIDATE_TEXT, seed["candidate_text_sha256"], created, row_sha))
    return 201, read(request_id)
