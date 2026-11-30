"""Isolated synthetic voltage-source revision and human trial disposition.

This records a fixed, versioned trial document.  The 5.25 V upper bound is
only a synthetic screening assumption.  No physical compatibility or quote
approval follows from it, and the prior Agent reply is superseded on save.
"""

from __future__ import annotations

import json
import sqlite3
from uuid import UUID, uuid4

import controller
import verification_agent as checks


TABLE = "voltage_tolerance_revisions"
DOCUMENT_ID = "SYN-TS40-VOLTAGE-TOLERANCE-20261129-v2"
DECISIONS = {"conditional_synthetic_accept", "hold_for_remeasurement"}


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY,
          id TEXT NOT NULL UNIQUE,
          operation_id TEXT NOT NULL UNIQUE,
          answer_sha256 TEXT NOT NULL,
          prior_source_sha256 TEXT NOT NULL,
          source_document_id TEXT NOT NULL,
          source_version TEXT NOT NULL,
          source_sha256 TEXT NOT NULL,
          source_json TEXT NOT NULL,
          decision TEXT NOT NULL,
          reason TEXT NOT NULL,
          authenticated_subject TEXT NOT NULL,
          authenticated_issuer TEXT NOT NULL,
          authenticated_virtual_user_id TEXT NOT NULL,
          created_at TEXT NOT NULL,
          revision_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS voltage_tolerance_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'voltage_tolerance_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS voltage_tolerance_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'voltage_tolerance_append_only');
          END;
        """)


def _context(request_id: str) -> tuple[dict, dict, dict, dict]:
    snapshot = checks._snapshot(request_id)
    answer = checks.technical_check_status(request_id)
    prior = checks.status(request_id)
    connection = controller.source_manifest()["connection"]
    if (snapshot["input"]["panelInput"] != "0-5V"
            or snapshot["input"]["plannedDistanceM"] != 8
            or controller.digest(controller.source_manifest())
               != snapshot["sourceManifestSha256"]
            or answer is None or answer["revision"] != 2
            or answer["evidenceKind"] != checks.VOLTAGE_ABNORMAL_EVIDENCE_KIND
            or "0.2V/5.2V" not in answer["finding"]
            or answer["fixtureSource"]["sourceDocumentSha256"]
               != connection["documentSha256"]
            or prior is None or prior["status"] != "completed"
            or prior["reply"] is None
            or prior["reply"].get("state") != "pending_human_verification"
            or prior["reply"].get("syntheticDistanceCheckResolved") is not False
            or prior["reply"].get("verifiedPhysicalFit") is not False
            or prior.get("readyToReply") is not False
            or {item["code"] for item in prior["remainingChecks"]}
               != {"panel_wiring", "device_capacity", "distance_signal",
                   "converter_fit", "formal_price", "ship_feasibility"}
            or connection["version"] != "1"):
        raise ValueError("completed_abnormal_0_5v_readback_required")
    document = {
        "documentId": DOCUMENT_ID,
        "version": "2",
        "title": "0–5V盤端信号の合成試験許容差（固定資料）",
        "priorDocumentId": connection["documentId"],
        "priorSourceSha256": connection["documentSha256"],
        "nominalPanelVoltageMinV": 0.0,
        "nominalPanelVoltageMaxV": 5.0,
        "syntheticTrialUpperToleranceV": 5.25,
        "observedLowV": 0.2,
        "observedHighV": 5.2,
        "screeningResult": "inside_synthetic_trial_tolerance_only",
        "physicalMeasurementVerified": False,
        "physicalFitApproved": False,
        "note": "5.2Vは名目上限5.0Vを超える。固定合成試験の上限5.25V以内だが、現物適合、変換器容量、顧客回答は担当者確認待ち。",
    }
    document["documentSha256"] = controller.digest(document)
    return snapshot, answer, prior, document


def expected(request_id: str) -> dict | None:
    try:
        _, answer, _, document = _context(request_id)
    except (KeyError, ValueError, OSError, sqlite3.Error,
            controller.PacketIntegrityError):
        return None
    return {"priorAnswerSha256": answer["answerSha256"],
            "priorSourceSha256": document["priorSourceSha256"],
            "sourceDocumentId": document["documentId"],
            "sourceVersion": document["version"],
            "sourceSha256": document["documentSha256"],
            "source": document}


def _body(row: sqlite3.Row, document: dict) -> dict:
    return {
        "id": row["id"], "requestId": row["request_id"],
        "operationId": row["operation_id"],
        "priorAnswerSha256": row["answer_sha256"],
        "priorSourceSha256": row["prior_source_sha256"],
        "sourceDocumentId": row["source_document_id"],
        "sourceVersion": row["source_version"],
        "sourceSha256": row["source_sha256"],
        "source": document, "decision": row["decision"],
        "reason": row["reason"],
        "actor": {"subject": row["authenticated_subject"],
                  "issuer": row["authenticated_issuer"],
                  "virtualUserId": row["authenticated_virtual_user_id"]},
        "createdAtUtc": row["created_at"],
    }


def read(request_id: str) -> dict | None:
    if not checks.DB.exists():
        return None
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                         (request_id,)).fetchone()
    if row is None:
        return None
    snapshot, answer, _, document = _context(request_id)
    if (row["answer_sha256"] != answer["answerSha256"]
            or row["prior_source_sha256"] != document["priorSourceSha256"]
            or row["source_document_id"] != document["documentId"]
            or row["source_version"] != document["version"]
            or row["source_sha256"] != document["documentSha256"]
            or row["source_json"] != controller.canonical(document)
            or row["authenticated_subject"] != snapshot["holdActor"]["subject"]
            or row["authenticated_issuer"] != snapshot["holdActor"]["issuer"]
            or row["authenticated_virtual_user_id"]
               != snapshot["holdActor"]["virtualUserId"]
            or row["revision_sha256"] != controller.digest(_body(row, document))):
        raise ValueError("voltage_tolerance_revision_chain_invalid")
    return {**_body(row, document),
            "revisionSha256": row["revision_sha256"],
            "syntheticFixtureOnly": True,
            "sourceRangeScreened": row["decision"] == "conditional_synthetic_accept",
            "distanceSignalCheckResolved": False,
            "physicalFitApproved": False,
            "readyToReply": False}


def decorate(request_id: str, value: dict | None) -> dict | None:
    if value is None:
        return None
    proposal = expected(request_id)
    saved = read(request_id) if proposal else None
    return {**value, "voltageToleranceExpected": proposal,
            "voltageToleranceAllowed": proposal is not None and saved is None,
            "voltageTolerance": saved}


def record(value: dict, actor: dict, request_id: str) -> tuple[int, dict]:
    required = {"operationId", "priorAnswerSha256", "priorSourceSha256",
                "sourceDocumentId", "sourceVersion", "sourceSha256",
                "decision", "reason"}
    if (set(value) != required
            or any(not isinstance(value[k], str) or not value[k] for k in required)
            or value["reason"] != value["reason"].strip()
            or not 10 <= len(value["reason"]) <= 400
            or value["decision"] not in DECISIONS):
        return 422, {"error": "資料版・旧版SHA・採否と10〜400字の理由を指定してください。"}
    try:
        UUID(value["operationId"])
    except ValueError:
        return 422, {"error": "操作IDはUUIDで指定してください。"}
    try:
        snapshot, answer, prior, document = _context(request_id)
    except KeyError:
        return 404, {"error": "案件がありません。"}
    except (ValueError, OSError, sqlite3.Error,
            controller.PacketIntegrityError):
        return 409, {"error": "第2版の異常値と旧資料を照合できません。"}
    proposal = expected(request_id)
    if any(value[key] != proposal[key] for key in (
            "priorAnswerSha256", "priorSourceSha256", "sourceDocumentId",
            "sourceVersion", "sourceSha256")):
        return 409, {"error": "合成値または資料SHA・版が現在の保存版と一致しません。"}
    if any(actor.get(k) != snapshot["holdActor"][k]
           for k in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "保留した合成担当役と改版の判断者が一致しません。"}
    with checks.LOCK, checks._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                              (request_id,)).fetchone()
        if existing is not None:
            if (existing["operation_id"] == value["operationId"]
                    and existing["decision"] == value["decision"]
                    and existing["reason"] == value["reason"]
                    and existing["source_sha256"] == value["sourceSha256"]):
                return 200, read(request_id)
            return 409, {"error": "この案件の合成資料改版と採否は保存済みです。"}
        current_snapshot, current_answer, current_prior, current_document = _context(
            request_id)
        if (current_snapshot["basisSha256"] != snapshot["basisSha256"]
                or current_snapshot["sourceManifestSha256"]
                   != snapshot["sourceManifestSha256"]
                or current_answer["answerSha256"] != answer["answerSha256"]
                or current_prior["runId"] != prior["runId"]
                or current_prior["status"] != "completed"
                or current_document["priorSourceSha256"]
                   != document["priorSourceSha256"]
                or current_document["documentSha256"]
                   != document["documentSha256"]):
            return 409, {"error": "保存直前に案件・旧返答・資料版が変わりました。"}
        if any(db.execute(f"SELECT 1 FROM {table} WHERE operation_id=?",
                          (value["operationId"],)).fetchone()
               for table in (
                   "technical_check_answers", "technical_check_revisions",
                   "technical_check_revision_conflicts",
                   "technical_check_adjudications",
                   "technical_check_remeasurements",
                   "technical_check_remeasurement_decisions",
                   "technical_check_provenance",
                   "technical_check_source_revisions",
                   "technical_check_source_conditions",
                   "technical_check_source_condition_corrections")):
            return 409, {"error": "操作IDは使用済みです。"}
        record_id = "VTR-" + uuid4().hex.upper()[:12]
        saved = {
            "id": record_id, "requestId": request_id,
            "operationId": value["operationId"],
            "priorAnswerSha256": answer["answerSha256"],
            "priorSourceSha256": document["priorSourceSha256"],
            "sourceDocumentId": document["documentId"],
            "sourceVersion": document["version"],
            "sourceSha256": document["documentSha256"],
            "source": document, "decision": value["decision"],
            "reason": value["reason"], "actor": snapshot["holdActor"],
            "createdAtUtc": controller.now(),
        }
        digest = controller.digest(saved)
        db.execute(f"INSERT INTO {TABLE} VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (request_id, record_id, value["operationId"],
                    answer["answerSha256"], document["priorSourceSha256"],
                    document["documentId"], document["version"],
                    document["documentSha256"], controller.canonical(document),
                    value["decision"], value["reason"],
                    actor["subject"], actor["issuer"], actor["virtualUserId"],
                    saved["createdAtUtc"], digest))
    result = read(request_id)
    return 201, result
