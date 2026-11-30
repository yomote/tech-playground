"""Append-only synthetic technical-role wording review of the third model draft.

This local review may return prose for correction. It cannot adopt model prose,
approve physical fit, send a customer reply, issue a quote, or register an order.
"""

from __future__ import annotations

import re
import sqlite3
from uuid import uuid4

import controller
import model_text_review
import model_text_rerevision_review
import model_text_third_revision
import verification_agent as checks


TABLE = "semantic_model_text_third_revision_reviews"
CASE_ID = "RFQ-NEW-9987F03F7C21"
TARGET_SHA = "3e7f1569e85e3c416f72e2953fabd44a10127056fa70937b30ea0ea0825ee288"
HEX = re.compile(r"[a-f0-9]{64}\Z")


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY,
          id TEXT NOT NULL UNIQUE,
          third_run_id TEXT NOT NULL,
          third_row_sha256 TEXT NOT NULL,
          second_return_record_sha256 TEXT NOT NULL,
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
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_third_revision_review_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_third_revision_review_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_third_revision_review_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_third_revision_review_append_only');
          END;
        """)


def _basis(request_id: str) -> tuple[dict, dict] | None:
    if request_id != CASE_ID:
        return None
    third = model_text_third_revision.read(request_id)
    if third is None:
        return None
    second_return = model_text_rerevision_review.read(request_id)
    bound = model_text_third_revision._context(request_id)[0]
    state = controller.status(request_id)
    if (second_return is None
            or third["rowSha256"] != TARGET_SHA
            or third["secondReturnRecordSha256"] != second_return["recordSha256"]
            or second_return["decision"] != "return_for_correction"
            or third["reviewState"] != "pending_human_acceptance"
            or third["modelTextAdopted"] is not False
            or third["replyUnchanged"] is not True
            or third["customerSent"] is not False
            or third["physicalFitApproved"] is not False
            or third["quoteIssued"] is not False
            or third["orderRegistered"] is not False
            or third["safeReplySha256"] != controller.digest(bound["reply"])
            or state["counts"]["quotes"] != 0
            or state["counts"]["sales_orders"] != 0):
        raise ValueError("third_review_basis_unsafe")
    return third, second_return


def _body(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "requestId": row["request_id"],
        "thirdRunId": row["third_run_id"],
        "thirdRowSha256": row["third_row_sha256"],
        "secondReturnRecordSha256": row["second_return_record_sha256"],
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


def _verified(row: sqlite3.Row, third: dict, second_return: dict) -> dict:
    body = _body(row)
    if (body["thirdRunId"] != third["runId"]
            or body["thirdRowSha256"] != third["rowSha256"]
            or body["secondReturnRecordSha256"] != second_return["recordSha256"]
            or body["decision"] != "return_for_correction"
            or row["record_sha256"] != controller.digest(body)):
        raise ValueError("third_review_chain_invalid")
    return {**body, "recordSha256": row["record_sha256"],
            "thirdRevisionRowSha256": body["thirdRowSha256"]}


def read(request_id: str) -> dict | None:
    basis = _basis(request_id)
    if basis is None:
        return None
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                         (request_id,)).fetchone()
    return _verified(row, *basis) if row is not None else None


def reviewer_view(request_id: str, actor: dict) -> dict | None:
    prior = model_text_rerevision_review.reviewer_view(request_id, actor)
    if prior is None or prior["decision"] != "return_for_correction":
        return None
    saved = read(request_id)
    if saved and any(saved[key] != actor.get(actor_key) for key, actor_key in (
            ("actorSubject", "subject"), ("actorIssuer", "issuer"),
            ("actorVirtualUserId", "virtualUserId"),
            ("actorFgaUser", "fgaUser"))):
        raise ValueError("third_review_actor_changed")
    return saved


def record(request_id: str, actor: dict, value: dict) -> tuple[int, dict]:
    if (set(value) != {"thirdRunId", "thirdRowSha256",
                       "secondReturnRecordSha256", "operationId", "decision", "reason"}
            or value.get("decision") != "return_for_correction"
            or not isinstance(value.get("thirdRunId"), str)
            or not value["thirdRunId"].startswith("MTR3-")
            or not isinstance(value.get("thirdRowSha256"), str)
            or not HEX.fullmatch(value["thirdRowSha256"])
            or not isinstance(value.get("secondReturnRecordSha256"), str)
            or not HEX.fullmatch(value["secondReturnRecordSha256"])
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
            return 409, {"error": "Agentの第3稿が未保存です。"}
        third, second_return = basis
        if (value["thirdRunId"] != third["runId"]
                or value["thirdRowSha256"] != third["rowSha256"]
                or value["secondReturnRecordSha256"] != second_return["recordSha256"]):
            return 409, {"error": "差戻し対象の保存版が変わりました。"}
        reviewed = model_text_rerevision_review.reviewer_view(request_id, actor)
        if reviewed is None or reviewed["decision"] != "return_for_correction":
            return 403, {"error": "前回差戻しを保存した担当役と一致しません。"}
        if any(second_return[key] != actor[actor_key] for key, actor_key in (
                ("actorSubject", "subject"), ("actorIssuer", "issuer"),
                ("actorVirtualUserId", "virtualUserId"),
                ("actorFgaUser", "fgaUser"))):
            return 403, {"error": "前回差戻しを保存した担当役と一致しません。"}
        with checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = _basis(request_id)
            if (latest is None or latest[0]["rowSha256"] != third["rowSha256"]
                    or latest[1]["recordSha256"] != second_return["recordSha256"]):
                return 409, {"error": "保存直前に対象版が変わりました。"}
            existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                                  (request_id,)).fetchone()
            if existing is not None:
                saved = _verified(existing, third, second_return)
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
                "id": "MTR3H-" + uuid4().hex[:12].upper(),
                "requestId": request_id,
                "thirdRunId": value["thirdRunId"],
                "thirdRowSha256": value["thirdRowSha256"],
                "secondReturnRecordSha256": value["secondReturnRecordSha256"],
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
            columns = ("request_id,id,third_run_id,third_row_sha256,"
                       "second_return_record_sha256,operation_id,actor_subject,"
                       "actor_issuer,actor_virtual_user_id,actor_fga_user,"
                       "decision,reason,created_at,record_sha256")
            values = (body["requestId"], body["id"], body["thirdRunId"],
                      body["thirdRowSha256"], body["secondReturnRecordSha256"],
                      body["operationId"], body["actorSubject"], body["actorIssuer"],
                      body["actorVirtualUserId"], body["actorFgaUser"],
                      body["decision"], body["reason"], body["createdAtUtc"],
                      controller.digest(body))
            db.execute(f"INSERT INTO {TABLE} ({columns}) VALUES ({','.join('?' for _ in range(14))})",
                       values)
    return 201, read(request_id)
