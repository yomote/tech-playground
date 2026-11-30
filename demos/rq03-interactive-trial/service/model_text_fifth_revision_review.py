"""Append-only synthetic wording return for one saved fifth model draft.

The decision concerns prose only. It cannot adopt model text, approve physical
fit, send a customer reply, issue a quote, or register an order.
"""

from __future__ import annotations

import re
import sqlite3
from uuid import uuid4

import controller
import model_text_fifth_revision
import model_text_review
import model_text_fourth_revision_review
import verification_agent as checks


TABLE = "semantic_model_text_fifth_revision_reviews"
CASE_ID = "RFQ-NEW-9987F03F7C21"
TARGET_SHA = "b02664481ad97ff8f1447c4ab1b682f2cd9db936ea5e370f014e8dc2203ee514"
HEX = re.compile(r"[a-f0-9]{64}\Z")


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY,
          id TEXT NOT NULL UNIQUE,
          fifth_run_id TEXT NOT NULL,
          fifth_row_sha256 TEXT NOT NULL,
          fourth_return_record_sha256 TEXT NOT NULL,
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
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_fifth_revision_review_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_fifth_revision_review_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_fifth_revision_review_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_fifth_revision_review_append_only');
          END;
        """)


def _basis(request_id: str) -> tuple[dict, dict] | None:
    if request_id != CASE_ID:
        return None
    fifth = model_text_fifth_revision.read(request_id)
    if fifth is None:
        return None
    fourth_return = model_text_fourth_revision_review.read(request_id)
    bound = model_text_fifth_revision._context(request_id)[0]
    state = controller.status(request_id)
    if (fourth_return is None
            or fifth["rowSha256"] != TARGET_SHA
            or fifth["fourthReviewRecordSha256"] != fourth_return["recordSha256"]
            or fourth_return["decision"] != "return_for_correction"
            or fifth["reviewState"] != "pending_human_acceptance"
            or fifth["modelTextAdopted"] is not False
            or fifth["replyUnchanged"] is not True
            or fifth["customerSent"] is not False
            or fifth["physicalFitApproved"] is not False
            or fifth["quoteIssued"] is not False
            or fifth["orderRegistered"] is not False
            or fifth["safeReplySha256"] != controller.digest(bound["reply"])
            or state["counts"]["quotes"] != 0
            or state["counts"]["sales_orders"] != 0):
        raise ValueError("fifth_review_basis_unsafe")
    return fifth, fourth_return


def _body(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "requestId": row["request_id"],
        "fifthRunId": row["fifth_run_id"],
        "fifthRowSha256": row["fifth_row_sha256"],
        "fourthReturnRecordSha256": row["fourth_return_record_sha256"],
        "operationId": row["operation_id"],
        "actorSubject": row["actor_subject"],
        "actorIssuer": row["actor_issuer"],
        "actorVirtualUserId": row["actor_virtual_user_id"],
        "actorFgaUser": row["actor_fga_user"],
        "decision": row["decision"], "reason": row["reason"],
        "reviewScope": "synthetic_prose_only",
        "modelTextAdopted": False,
        "businessReplyUnchanged": True,
        "physicalFitApproved": False,
        "customerSent": False,
        "quoteIssued": False,
        "orderRegistered": False,
        "createdAtUtc": row["created_at"],
    }


def _verified(row: sqlite3.Row, fifth: dict, fourth_return: dict) -> dict:
    body = _body(row)
    if (body["fifthRunId"] != fifth["runId"]
            or body["fifthRowSha256"] != fifth["rowSha256"]
            or body["fourthReturnRecordSha256"] != fourth_return["recordSha256"]
            or body["decision"] != "return_for_correction"
            or row["record_sha256"] != controller.digest(body)):
        raise ValueError("fifth_review_chain_invalid")
    return {**body, "recordSha256": row["record_sha256"],
            "fifthRevisionRowSha256": body["fifthRowSha256"]}


def read(request_id: str) -> dict | None:
    basis = _basis(request_id)
    if basis is None:
        return None
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                         (request_id,)).fetchone()
    return _verified(row, *basis) if row is not None else None


def reviewer_view(request_id: str, actor: dict) -> dict | None:
    prior = model_text_fourth_revision_review.reviewer_view(request_id, actor)
    if prior is None or prior["decision"] != "return_for_correction":
        return None
    saved = read(request_id)
    if saved and any(saved[key] != actor.get(actor_key) for key, actor_key in (
            ("actorSubject", "subject"), ("actorIssuer", "issuer"),
            ("actorVirtualUserId", "virtualUserId"),
            ("actorFgaUser", "fgaUser"))):
        raise ValueError("fifth_review_actor_changed")
    return saved


def record(request_id: str, actor: dict, value: dict) -> tuple[int, dict]:
    if (set(value) != {"fifthRunId", "fifthRowSha256",
                       "fourthReturnRecordSha256", "operationId", "decision", "reason"}
            or value.get("decision") != "return_for_correction"
            or not isinstance(value.get("fifthRunId"), str)
            or not value["fifthRunId"].startswith("MTR5-")
            or not isinstance(value.get("fifthRowSha256"), str)
            or not HEX.fullmatch(value["fifthRowSha256"])
            or not isinstance(value.get("fourthReturnRecordSha256"), str)
            or not HEX.fullmatch(value["fourthReturnRecordSha256"])
            or not model_text_review._valid_operation_id(value.get("operationId"))
            or not isinstance(value.get("reason"), str)
            or value["reason"] != value["reason"].strip()
            or not 20 <= len(value["reason"]) <= 400):
        return 422, {"error": "対象版と操作ID、具体的な差戻し理由（20〜400文字）を確認してください。"}
    if not {"subject", "issuer", "virtualUserId", "fgaUser"} <= set(actor):
        return 403, {"error": "技術担当役の本人情報を確認できません。"}
    with checks.LOCK:
        basis = _basis(request_id)
        if basis is None:
            return 409, {"error": "Agentの第5稿が未保存です。"}
        fifth, fourth_return = basis
        if (value["fifthRunId"] != fifth["runId"]
                or value["fifthRowSha256"] != fifth["rowSha256"]
                or value["fourthReturnRecordSha256"] != fourth_return["recordSha256"]):
            return 409, {"error": "差戻し対象の保存版が変わりました。"}
        if any(fourth_return[key] != actor[actor_key] for key, actor_key in (
                ("actorSubject", "subject"), ("actorIssuer", "issuer"),
                ("actorVirtualUserId", "virtualUserId"),
                ("actorFgaUser", "fgaUser"))):
            return 403, {"error": "前回差戻しを保存した担当役と一致しません。"}
        reviewed = model_text_fourth_revision_review.reviewer_view(request_id, actor)
        if reviewed is None or reviewed["decision"] != "return_for_correction":
            return 403, {"error": "前回差戻しを保存した担当役と一致しません。"}
        with checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = _basis(request_id)
            if (latest is None or latest[0]["rowSha256"] != fifth["rowSha256"]
                    or latest[1]["recordSha256"] != fourth_return["recordSha256"]):
                return 409, {"error": "保存直前に対象版が変わりました。"}
            existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                                  (request_id,)).fetchone()
            if existing is not None:
                saved = _verified(existing, fifth, fourth_return)
                if any(saved[key] != actor[actor_key] for key, actor_key in (
                        ("actorSubject", "subject"), ("actorIssuer", "issuer"),
                        ("actorVirtualUserId", "virtualUserId"),
                        ("actorFgaUser", "fgaUser"))):
                    return 403, {"error": "保存済み判断の担当役と一致しません。"}
                if (saved["operationId"] == value["operationId"]
                        and saved["reason"] == value["reason"]):
                    return 200, saved
                return 409, {"error": "別の差戻しが保存済みです。"}
            body = {
                "id": "MTR5H-" + uuid4().hex[:12].upper(),
                "requestId": request_id,
                "fifthRunId": value["fifthRunId"],
                "fifthRowSha256": value["fifthRowSha256"],
                "fourthReturnRecordSha256": value["fourthReturnRecordSha256"],
                "operationId": value["operationId"],
                "actorSubject": actor["subject"],
                "actorIssuer": actor["issuer"],
                "actorVirtualUserId": actor["virtualUserId"],
                "actorFgaUser": actor["fgaUser"],
                "decision": value["decision"],
                "reason": value["reason"],
                "createdAtUtc": controller.now(),
                "reviewScope": "synthetic_prose_only",
                "modelTextAdopted": False,
                "businessReplyUnchanged": True,
                "physicalFitApproved": False,
                "customerSent": False,
                "quoteIssued": False,
                "orderRegistered": False,
            }
            columns = ("request_id,id,fifth_run_id,fifth_row_sha256,"
                       "fourth_return_record_sha256,operation_id,actor_subject,"
                       "actor_issuer,actor_virtual_user_id,actor_fga_user,"
                       "decision,reason,created_at,record_sha256")
            values = (body["requestId"], body["id"], body["fifthRunId"],
                      body["fifthRowSha256"], body["fourthReturnRecordSha256"],
                      body["operationId"], body["actorSubject"], body["actorIssuer"],
                      body["actorVirtualUserId"], body["actorFgaUser"],
                      body["decision"], body["reason"], body["createdAtUtc"],
                      controller.digest(body))
            db.execute(f"INSERT INTO {TABLE} ({columns}) VALUES ({','.join('?' for _ in range(14))})",
                       values)
    return 201, read(request_id)
