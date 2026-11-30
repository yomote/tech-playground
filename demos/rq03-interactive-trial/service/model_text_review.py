"""Authenticated human return of one untrusted model prose row.

This is an append-only review decision. It never edits the Agent run or the
service-generated, unsent business reply and never authorizes physical fit.
"""

from __future__ import annotations

import re
import sqlite3
from uuid import UUID, uuid4

import controller
import verification_agent as checks
import voltage_tolerance_bound as bound_runs


TABLE = "semantic_model_text_returns"
DECISION = "return_for_correction"
HEX = re.compile(r"[a-f0-9]{64}\Z")


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          run_id TEXT NOT NULL, row_sha256 TEXT NOT NULL,
          tolerance_revision_sha256 TEXT NOT NULL,
          operation_id TEXT NOT NULL UNIQUE, actor_subject TEXT NOT NULL,
          actor_virtual_user_id TEXT NOT NULL, actor_fga_user TEXT NOT NULL,
          reason TEXT NOT NULL, created_at TEXT NOT NULL,
          record_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_return_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_return_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_return_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_return_append_only');
          END;
        """)


def _body(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "requestId": row["request_id"],
        "decision": DECISION, "runId": row["run_id"],
        "rowSha256": row["row_sha256"],
        "toleranceRevisionSha256": row["tolerance_revision_sha256"],
        "operationId": row["operation_id"],
        "actorSubject": row["actor_subject"],
        "actorVirtualUserId": row["actor_virtual_user_id"],
        "actorFgaUser": row["actor_fga_user"],
        "reason": row["reason"], "createdAtUtc": row["created_at"],
    }


def _verified(row: sqlite3.Row, bound: dict) -> dict:
    body = _body(row)
    if (body["runId"] != bound["runId"]
            or body["rowSha256"] != bound["rowSha256"]
            or body["toleranceRevisionSha256"] != bound["toleranceRevisionSha256"]
            or row["record_sha256"] != controller.digest(body)):
        raise ValueError("model_text_return_chain_invalid")
    return {**body, "recordSha256": row["record_sha256"]}


def read(request_id: str, bound: dict | None = None) -> dict | None:
    bound = bound if bound is not None else bound_runs.read(request_id)
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                         (request_id,)).fetchone()
    if row is None:
        return None
    if bound is None:
        raise ValueError("reviewed_model_row_missing")
    return _verified(row, bound)


def reviewer_view(request_id: str, actor: dict) -> dict | None:
    bound = bound_runs.read(request_id)
    if bound is None:
        return None
    human_actor = bound["humanActor"]
    if (human_actor.get("subject") != actor.get("subject")
            or human_actor.get("issuer") != actor.get("issuer")
            or human_actor.get("virtualUserId") != actor.get("virtualUserId")):
        # A successor may still read the existing case through the established
        # handover flow, but this particular prose return belongs to the
        # synthetic actor who made the pinned hold decision.
        return None
    saved = read(request_id, bound)
    if saved and (saved["actorSubject"] != actor["subject"]
                  or saved["actorVirtualUserId"] != actor["virtualUserId"]
                  or saved["actorFgaUser"] != actor["fgaUser"]):
        raise ValueError("model_text_review_actor_changed")
    reply = bound["reply"]
    if (bound["modelTextAdopted"] is not False
            or bound["customerSent"] is not False
            or bound["readyToReply"] is not False
            or reply.get("customerSent") is not False
            or reply.get("physicalFitApproved") is not False
            or reply.get("readyToReply") is not False):
        raise ValueError("unsafe_bound_reply_state")
    return {
        "runId": bound["runId"], "rowSha256": bound["rowSha256"],
        "toleranceRevisionSha256": bound["toleranceRevisionSha256"],
        "modelText": bound["modelText"],
        "semanticReview": bound["modelTextSemanticReview"],
        "verifiedReplyText": reply["text"],
        "replySafety": {
            "modelTextAdopted": False, "physicalFitApproved": False,
            "readyToReply": False, "customerSent": False,
            "quoteIssued": False, "orderRegistered": False,
        },
        "returnDecision": saved,
    }


def _valid_operation_id(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value and UUID(value).version == 4
    except (ValueError, AttributeError):
        return False


def record(request_id: str, actor: dict, value: dict) -> tuple[int, dict]:
    if (set(value) != {"decision", "runId", "rowSha256",
                       "toleranceRevisionSha256", "operationId", "reason"}
            or value.get("decision") != DECISION
            or not isinstance(value.get("runId"), str)
            or not value["runId"].startswith("VTRS-")
            or not isinstance(value.get("rowSha256"), str)
            or not HEX.fullmatch(value["rowSha256"])
            or not isinstance(value.get("toleranceRevisionSha256"), str)
            or not HEX.fullmatch(value["toleranceRevisionSha256"])
            or not _valid_operation_id(value.get("operationId"))
            or not isinstance(value.get("reason"), str)
            or value["reason"] != value["reason"].strip()
            or not 10 <= len(value["reason"]) <= 400):
        return 422, {"error": "差戻しの対象版、操作ID、理由（10〜400文字）を確認してください。"}
    if set(actor) < {"subject", "virtualUserId", "fgaUser"}:
        return 403, {"error": "技術担当役の本人情報を確認できません。"}
    with checks.LOCK:
        bound = bound_runs.read(request_id)
        if bound is None:
            return 409, {"error": "同じ実行のモデル原文と返答が未保存です。"}
        human_actor = bound["humanActor"]
        if (human_actor.get("subject") != actor.get("subject")
                or human_actor.get("issuer") != actor.get("issuer")
                or human_actor.get("virtualUserId") != actor.get("virtualUserId")):
            return 403, {"error": "保存済みの保留判断をした技術担当役と一致しません。"}
        if (value["runId"] != bound["runId"]
                or value["rowSha256"] != bound["rowSha256"]
                or value["toleranceRevisionSha256"] != bound["toleranceRevisionSha256"]):
            return 409, {"error": "モデル原文または人役判断の保存版が変わりました。"}
        if reviewer_view(request_id, actor) is None:
            return 409, {"error": "モデル原文を確認できません。"}
        state = controller.status(request_id)
        if (state["counts"]["quotes"] != 0
                or state["counts"]["sales_orders"] != 0
                or bound["modelTextAdopted"] is not False
                or bound["customerSent"] is not False
                or bound["readyToReply"] is not False):
            return 409, {"error": "未送信の業務状態を照合できません。"}
        with checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = bound_runs.read(request_id)
            if (current is None or current["runId"] != value["runId"]
                    or current["rowSha256"] != value["rowSha256"]
                    or current["toleranceRevisionSha256"] != value["toleranceRevisionSha256"]):
                return 409, {"error": "保存直前に対象版が変わりました。"}
            existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                                  (request_id,)).fetchone()
            if existing is not None:
                saved = _verified(existing, current)
                if (saved["actorSubject"] != actor["subject"]
                        or saved["actorVirtualUserId"] != actor["virtualUserId"]
                        or saved["actorFgaUser"] != actor["fgaUser"]):
                    return 403, {"error": "差戻しを保存した担当者と一致しません。"}
                if (saved["operationId"] == value["operationId"]
                        and saved["reason"] == value["reason"]):
                    return 200, saved
                return 409, {"error": "別の差戻しが保存済みです。"}
            body = {
                "id": "MTR-" + uuid4().hex[:12].upper(),
                "requestId": request_id, "decision": DECISION,
                "runId": value["runId"], "rowSha256": value["rowSha256"],
                "toleranceRevisionSha256": value["toleranceRevisionSha256"],
                "operationId": value["operationId"],
                "actorSubject": actor["subject"],
                "actorVirtualUserId": actor["virtualUserId"],
                "actorFgaUser": actor["fgaUser"],
                "reason": value["reason"], "createdAtUtc": controller.now(),
            }
            db.execute(f"INSERT INTO {TABLE} VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (request_id, body["id"], body["runId"], body["rowSha256"],
                        body["toleranceRevisionSha256"], body["operationId"],
                        body["actorSubject"], body["actorVirtualUserId"],
                        body["actorFgaUser"], body["reason"], body["createdAtUtc"],
                        controller.digest(body)))
    return 201, read(request_id, bound)
