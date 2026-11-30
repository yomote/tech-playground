"""Append-only synthetic wording decision for one saved eighth model draft.

Acceptance permits internal reference to this synthetic prose only. It cannot
adopt model text into a business reply, approve physical fit, send a customer
reply, issue a quote, or register an order.
"""

from __future__ import annotations

import re
import sqlite3
from uuid import uuid4

import controller
import model_text_eighth_revision
import model_text_review
import model_text_seventh_revision_review
import verification_agent as checks


TABLE = "semantic_model_text_eighth_revision_reviews"
CASE_ID = "RFQ-NEW-9987F03F7C21"
TARGET_SHA = "1150b90b034cd0bf9f293b7660b0603285915fc0b15573554f66088629ee2e5b"
HEX = re.compile(r"[a-f0-9]{64}\Z")
DECISIONS = {"accepted_for_internal_reference", "return_for_correction"}
SCOPE = "synthetic_internal_reference_only"


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY,
          id TEXT NOT NULL UNIQUE,
          eighth_run_id TEXT NOT NULL,
          eighth_row_sha256 TEXT NOT NULL,
          seventh_return_record_sha256 TEXT NOT NULL,
          operation_id TEXT NOT NULL UNIQUE,
          actor_subject TEXT NOT NULL,
          actor_issuer TEXT NOT NULL,
          actor_virtual_user_id TEXT NOT NULL,
          actor_fga_user TEXT NOT NULL,
          decision TEXT NOT NULL,
          reason TEXT NOT NULL,
          created_at TEXT NOT NULL,
          record_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_eighth_revision_review_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_eighth_revision_review_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_eighth_revision_review_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_eighth_revision_review_append_only');
          END;
        """)


def _basis(request_id: str) -> tuple[dict, dict] | None:
    if request_id != CASE_ID:
        return None
    eighth = model_text_eighth_revision.read(request_id)
    if eighth is None:
        return None
    seventh_return = model_text_seventh_revision_review.read(request_id)
    bound = model_text_eighth_revision._context(request_id)[0]
    state = controller.status(request_id)
    if (seventh_return is None
            or eighth["rowSha256"] != TARGET_SHA
            or eighth["seventhReviewRecordSha256"] != seventh_return["recordSha256"]
            or seventh_return["decision"] != "return_for_correction"
            or eighth["reviewState"] != "pending_human_acceptance"
            or eighth["modelTextAdopted"] is not False
            or eighth["replyUnchanged"] is not True
            or eighth["customerSent"] is not False
            or eighth["physicalFitApproved"] is not False
            or eighth["quoteIssued"] is not False
            or eighth["orderRegistered"] is not False
            or eighth["safeReplySha256"] != controller.digest(bound["reply"])
            or bound["status"] != "completed"
            or bound["readyToReply"] is not False
            or bound["modelTextAdopted"] is not False
            or bound["customerSent"] is not False
            or bound["quoteIssued"] is not False
            or bound["orderRegistered"] is not False
            or bound["reply"].get("customerSent") is not False
            or bound["reply"].get("physicalFitApproved") is not False
            or bound["reply"].get("readyToReply") is not False
            or bound["reply"].get("quoteIssued") is not False
            or bound["reply"].get("orderRegistered") is not False
            or state["counts"]["quotes"] != 0
            or state["counts"]["sales_orders"] != 0):
        raise ValueError("eighth_review_basis_unsafe")
    return eighth, seventh_return


def _body(row: sqlite3.Row) -> dict:
    return {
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
        "reviewScope": SCOPE,
        "modelTextAdopted": False,
        "businessReplyUnchanged": True,
        "physicalFitApproved": False,
        "customerSent": False,
        "quoteIssued": False,
        "orderRegistered": False,
        "createdAtUtc": row["created_at"],
    }


def _verified(row: sqlite3.Row, eighth: dict, seventh_return: dict) -> dict:
    body = _body(row)
    if (body["eighthRunId"] != eighth["runId"]
            or body["eighthRowSha256"] != eighth["rowSha256"]
            or body["seventhReturnRecordSha256"] != seventh_return["recordSha256"]
            or body["decision"] not in DECISIONS
            or row["record_sha256"] != controller.digest(body)):
        raise ValueError("eighth_review_chain_invalid")
    return {**body, "recordSha256": row["record_sha256"],
            "eighthRevisionRowSha256": body["eighthRowSha256"]}


def read(request_id: str) -> dict | None:
    basis = _basis(request_id)
    if basis is None:
        return None
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                         (request_id,)).fetchone()
    return _verified(row, *basis) if row is not None else None


def reviewer_view(request_id: str, actor: dict) -> dict | None:
    prior = model_text_seventh_revision_review.reviewer_view(request_id, actor)
    if prior is None or prior["decision"] != "return_for_correction":
        return None
    saved = read(request_id)
    if saved and any(saved[key] != actor.get(actor_key) for key, actor_key in (
            ("actorSubject", "subject"), ("actorIssuer", "issuer"),
            ("actorVirtualUserId", "virtualUserId"),
            ("actorFgaUser", "fgaUser"))):
        raise ValueError("eighth_review_actor_changed")
    return saved


def record(request_id: str, actor: dict, value: dict) -> tuple[int, dict]:
    if (set(value) != {"eighthRunId", "eighthRowSha256",
                       "seventhReturnRecordSha256", "operationId", "decision", "reason"}
            or value.get("decision") not in DECISIONS
            or not isinstance(value.get("eighthRunId"), str)
            or not value["eighthRunId"].startswith("MTR8-")
            or not isinstance(value.get("eighthRowSha256"), str)
            or not HEX.fullmatch(value["eighthRowSha256"])
            or not isinstance(value.get("seventhReturnRecordSha256"), str)
            or not HEX.fullmatch(value["seventhReturnRecordSha256"])
            or not model_text_review._valid_operation_id(value.get("operationId"))
            or not isinstance(value.get("reason"), str)
            or value["reason"] != value["reason"].strip()
            or not 20 <= len(value["reason"]) <= 400):
        return 422, {"error": "対象版と操作ID、採否、具体的な理由（20〜400文字）を確認してください。"}
    if not {"subject", "issuer", "virtualUserId", "fgaUser"} <= set(actor):
        return 403, {"error": "技術担当役の本人情報を確認できません。"}
    with checks.LOCK:
        basis = _basis(request_id)
        if basis is None:
            return 409, {"error": "Agentの第8稿が未保存です。"}
        eighth, seventh_return = basis
        if (value["eighthRunId"] != eighth["runId"]
                or value["eighthRowSha256"] != eighth["rowSha256"]
                or value["seventhReturnRecordSha256"] != seventh_return["recordSha256"]):
            return 409, {"error": "採否対象の保存版が変わりました。"}
        if any(seventh_return[key] != actor[actor_key] for key, actor_key in (
                ("actorSubject", "subject"), ("actorIssuer", "issuer"),
                ("actorVirtualUserId", "virtualUserId"),
                ("actorFgaUser", "fgaUser"))):
            return 403, {"error": "前回差戻しを保存した担当役と一致しません。"}
        reviewed = model_text_seventh_revision_review.reviewer_view(request_id, actor)
        if reviewed is None or reviewed["decision"] != "return_for_correction":
            return 403, {"error": "前回差戻しを保存した担当役と一致しません。"}
        with checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = _basis(request_id)
            if (latest is None or latest[0]["rowSha256"] != eighth["rowSha256"]
                    or latest[1]["recordSha256"] != seventh_return["recordSha256"]):
                return 409, {"error": "保存直前に対象版が変わりました。"}
            existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                                  (request_id,)).fetchone()
            if existing is not None:
                saved = _verified(existing, eighth, seventh_return)
                if any(saved[key] != actor[actor_key] for key, actor_key in (
                        ("actorSubject", "subject"), ("actorIssuer", "issuer"),
                        ("actorVirtualUserId", "virtualUserId"),
                        ("actorFgaUser", "fgaUser"))):
                    return 403, {"error": "保存済み判断の担当役と一致しません。"}
                if (saved["operationId"] == value["operationId"]
                        and saved["decision"] == value["decision"]
                        and saved["reason"] == value["reason"]):
                    return 200, saved
                return 409, {"error": "別の採否が保存済みです。"}
            body = {
                "id": "MTR8H-" + uuid4().hex[:12].upper(),
                "requestId": request_id,
                "eighthRunId": value["eighthRunId"],
                "eighthRowSha256": value["eighthRowSha256"],
                "seventhReturnRecordSha256": value["seventhReturnRecordSha256"],
                "operationId": value["operationId"],
                "actorSubject": actor["subject"],
                "actorIssuer": actor["issuer"],
                "actorVirtualUserId": actor["virtualUserId"],
                "actorFgaUser": actor["fgaUser"],
                "decision": value["decision"],
                "reason": value["reason"],
                "createdAtUtc": controller.now(),
                "reviewScope": SCOPE,
                "modelTextAdopted": False,
                "businessReplyUnchanged": True,
                "physicalFitApproved": False,
                "customerSent": False,
                "quoteIssued": False,
                "orderRegistered": False,
            }
            columns = ("request_id,id,eighth_run_id,eighth_row_sha256,"
                       "seventh_return_record_sha256,operation_id,actor_subject,"
                       "actor_issuer,actor_virtual_user_id,actor_fga_user,"
                       "decision,reason,created_at,record_sha256")
            values = (body["requestId"], body["id"], body["eighthRunId"],
                      body["eighthRowSha256"], body["seventhReturnRecordSha256"],
                      body["operationId"], body["actorSubject"], body["actorIssuer"],
                      body["actorVirtualUserId"], body["actorFgaUser"],
                      body["decision"], body["reason"], body["createdAtUtc"],
                      controller.digest(body))
            db.execute(f"INSERT INTO {TABLE} ({columns}) VALUES ({','.join('?' for _ in range(14))})",
                       values)
    return 201, read(request_id)
