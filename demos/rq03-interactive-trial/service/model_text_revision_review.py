"""Append-only synthetic reviewer judgment on one saved Agent prose revision.

This judgment concerns wording only. It neither adopts model prose into the
business reply nor approves physical fit, quotation, or customer delivery.
"""

from __future__ import annotations

import re
import sqlite3
from uuid import UUID, uuid4

import controller
import model_text_review
import model_text_revision
import verification_agent as checks


TABLE = "semantic_model_text_revision_reviews"
DECISIONS = {"accept_prose_only", "return_for_correction"}
HEX = re.compile(r"[a-f0-9]{64}\Z")


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          revision_run_id TEXT NOT NULL,
          revision_row_sha256 TEXT NOT NULL,
          return_record_sha256 TEXT NOT NULL,
          operation_id TEXT NOT NULL UNIQUE,
          actor_subject TEXT NOT NULL,
          actor_issuer TEXT NOT NULL,
          actor_virtual_user_id TEXT NOT NULL,
          actor_fga_user TEXT NOT NULL,
          decision TEXT NOT NULL, reason TEXT NOT NULL,
          created_at TEXT NOT NULL, record_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_revision_review_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_revision_review_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_revision_review_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_revision_review_append_only');
          END;
        """)


def _basis(request_id: str) -> tuple[dict, dict] | None:
    revision = model_text_revision.read(request_id)
    if revision is None:
        return None
    returned = model_text_review.read(request_id)
    state = controller.status(request_id)
    if (returned is None
            or revision["returnRecordSha256"] != returned["recordSha256"]
            or revision["reviewState"] != "pending_human_acceptance"
            or revision["modelTextAdopted"] is not False
            or revision["replyUnchanged"] is not True
            or revision["customerSent"] is not False
            or revision["physicalFitApproved"] is not False
            or revision["quoteIssued"] is not False
            or revision["orderRegistered"] is not False
            or state["counts"]["quotes"] != 0
            or state["counts"]["sales_orders"] != 0):
        raise ValueError("revision_review_basis_unsafe")
    return revision, returned


def _body(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "requestId": row["request_id"],
        "revisionRunId": row["revision_run_id"],
        "revisionRowSha256": row["revision_row_sha256"],
        "returnRecordSha256": row["return_record_sha256"],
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


def _verified(row: sqlite3.Row, revision: dict, returned: dict) -> dict:
    body = _body(row)
    if (body["revisionRunId"] != revision["runId"]
            or body["revisionRowSha256"] != revision["rowSha256"]
            or body["returnRecordSha256"] != returned["recordSha256"]
            or body["decision"] not in DECISIONS
            or row["record_sha256"] != controller.digest(body)):
        raise ValueError("revision_review_chain_invalid")
    return {**body, "recordSha256": row["record_sha256"]}


def read(request_id: str) -> dict | None:
    basis = _basis(request_id)
    if basis is None:
        return None
    revision, returned = basis
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                         (request_id,)).fetchone()
    return _verified(row, revision, returned) if row is not None else None


def reviewer_view(request_id: str, actor: dict) -> dict | None:
    source = model_text_review.reviewer_view(request_id, actor)
    if source is None or source["returnDecision"] is None:
        return None
    saved = read(request_id)
    if saved and (saved["actorSubject"] != actor.get("subject")
                  or saved["actorIssuer"] != actor.get("issuer")
                  or saved["actorVirtualUserId"] != actor.get("virtualUserId")
                  or saved["actorFgaUser"] != actor.get("fgaUser")):
        raise ValueError("revision_review_actor_changed")
    return saved


def _valid_operation_id(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        parsed = UUID(value)
        return str(parsed) == value and parsed.version == 4
    except (ValueError, AttributeError):
        return False


def record(request_id: str, actor: dict, value: dict) -> tuple[int, dict]:
    if (set(value) != {"revisionRunId", "revisionRowSha256",
                       "returnRecordSha256", "operationId", "decision", "reason"}
            or value.get("decision") not in DECISIONS
            or not isinstance(value.get("revisionRunId"), str)
            or not value["revisionRunId"].startswith("MTRR-")
            or not isinstance(value.get("revisionRowSha256"), str)
            or not HEX.fullmatch(value["revisionRowSha256"])
            or not isinstance(value.get("returnRecordSha256"), str)
            or not HEX.fullmatch(value["returnRecordSha256"])
            or not _valid_operation_id(value.get("operationId"))
            or not isinstance(value.get("reason"), str)
            or value["reason"] != value["reason"].strip()
            or not 10 <= len(value["reason"]) <= 400):
        return 422, {"error": "修正文の版、採否、操作ID、理由（10〜400文字）を確認してください。"}
    if not {"subject", "issuer", "virtualUserId", "fgaUser"} <= set(actor):
        return 403, {"error": "技術担当役の本人情報を確認できません。"}
    with checks.LOCK:
        basis = _basis(request_id)
        if basis is None:
            return 409, {"error": "Agentの修正原文が未保存です。"}
        revision, returned = basis
        if (value["revisionRunId"] != revision["runId"]
                or value["revisionRowSha256"] != revision["rowSha256"]
                or value["returnRecordSha256"] != returned["recordSha256"]):
            return 409, {"error": "採否の対象となる修正文の保存版が変わりました。"}
        source = model_text_review.reviewer_view(request_id, actor)
        if source is None or source["returnDecision"] is None:
            return 403, {"error": "元原文を差し戻した技術担当役と一致しません。"}
        if (source["returnDecision"]["actorSubject"] != actor["subject"]
                or source["returnDecision"]["actorVirtualUserId"] != actor["virtualUserId"]
                or source["returnDecision"]["actorFgaUser"] != actor["fgaUser"]):
            return 403, {"error": "元原文を差し戻した担当役と一致しません。"}
        with checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = _basis(request_id)
            if (latest is None
                    or latest[0]["rowSha256"] != value["revisionRowSha256"]
                    or latest[1]["recordSha256"] != value["returnRecordSha256"]):
                return 409, {"error": "保存直前に修正文の版が変わりました。"}
            existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                                  (request_id,)).fetchone()
            if existing is not None:
                saved = _verified(existing, revision, returned)
                if (saved["actorSubject"] != actor["subject"]
                        or saved["actorIssuer"] != actor["issuer"]
                        or saved["actorVirtualUserId"] != actor["virtualUserId"]
                        or saved["actorFgaUser"] != actor["fgaUser"]):
                    return 403, {"error": "修正文を採否した担当役と一致しません。"}
                if (saved["operationId"] == value["operationId"]
                        and saved["decision"] == value["decision"]
                        and saved["reason"] == value["reason"]):
                    return 200, saved
                return 409, {"error": "別の採否が保存済みです。"}
            body = {
                "id": "MTRA-" + uuid4().hex[:12].upper(),
                "requestId": request_id,
                "revisionRunId": value["revisionRunId"],
                "revisionRowSha256": value["revisionRowSha256"],
                "returnRecordSha256": value["returnRecordSha256"],
                "operationId": value["operationId"],
                "actorSubject": actor["subject"],
                "actorIssuer": actor["issuer"],
                "actorVirtualUserId": actor["virtualUserId"],
                "actorFgaUser": actor["fgaUser"],
                "decision": value["decision"],
                "reason": value["reason"],
                "createdAtUtc": controller.now(),
            }
            columns = ("request_id,id,revision_run_id,revision_row_sha256,"
                       "return_record_sha256,operation_id,actor_subject,actor_issuer,"
                       "actor_virtual_user_id,actor_fga_user,decision,reason,"
                       "created_at,record_sha256")
            values = (body["requestId"], body["id"], body["revisionRunId"],
                      body["revisionRowSha256"], body["returnRecordSha256"],
                      body["operationId"], body["actorSubject"], body["actorIssuer"],
                      body["actorVirtualUserId"], body["actorFgaUser"],
                      body["decision"], body["reason"], body["createdAtUtc"])
            db.execute(f"INSERT INTO {TABLE} ({columns}) VALUES ({','.join('?' for _ in range(14))})",
                       (*values, controller.digest({**body,
                           "reviewScope": "synthetic_prose_only",
                           "modelTextAdopted": False,
                           "businessReplyUnchanged": True,
                           "physicalFitApproved": False,
                           "customerSent": False,
                           "quoteIssued": False,
                           "orderRegistered": False,
                       })))
    return 201, read(request_id)
