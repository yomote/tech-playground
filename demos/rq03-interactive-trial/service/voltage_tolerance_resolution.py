"""Save an unsent reply from verified synthetic business state.

This is a local service readback, not model-authored text or a customer send.
The earlier real-model Tool trace is separate evidence until a service-owned
Agent run can bind those calls to this row.
"""

from __future__ import annotations

import json
import sqlite3
from uuid import uuid4

import controller
import verification_agent as checks
import voltage_tolerance_revision as tolerance


RUN_TABLE = "resolution_voltage_tolerance_runs"
EVENT_TABLE = "resolution_voltage_tolerance_events"
REMAINING_CODES = (
    "panel_wiring", "device_capacity", "distance_signal",
    "converter_fit", "formal_price", "ship_feasibility",
)


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {RUN_TABLE} (
          request_id TEXT PRIMARY KEY,
          id TEXT NOT NULL UNIQUE,
          basis_sha256 TEXT NOT NULL,
          answer_sha256 TEXT NOT NULL,
          tolerance_revision_sha256 TEXT NOT NULL,
          source_sha256 TEXT NOT NULL,
          human_decision TEXT NOT NULL,
          human_actor_json TEXT NOT NULL,
          reply_json TEXT NOT NULL,
          remaining_json TEXT NOT NULL,
          reply_origin TEXT NOT NULL,
          created_at TEXT NOT NULL,
          row_sha256 TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS {EVENT_TABLE} (
          sequence INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id TEXT NOT NULL,
          kind TEXT NOT NULL,
          resource TEXT,
          detail_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS voltage_resolution_no_update
          BEFORE UPDATE ON {RUN_TABLE} BEGIN
            SELECT RAISE(ABORT, 'voltage_resolution_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS voltage_resolution_no_delete
          BEFORE DELETE ON {RUN_TABLE} BEGIN
            SELECT RAISE(ABORT, 'voltage_resolution_append_only');
          END;
        """)


def _context(request_id: str) -> tuple[dict, dict, dict, dict]:
    state = controller.status(request_id)
    snapshot = checks._snapshot(request_id)
    answer_state = checks.recorded_answer_state(request_id)
    answer = checks.technical_check_status(request_id)
    human = tolerance.read(request_id)
    if (answer_state["state"] != "recorded_digest_valid"
            or answer is None or human is None
            or answer["revision"] != 2
            or answer["evidenceKind"] != checks.VOLTAGE_ABNORMAL_EVIDENCE_KIND
            or answer["answerSha256"] != human["priorAnswerSha256"]
            or human["decision"] not in tolerance.DECISIONS
            or human["source"]["observedHighV"] != 5.2
            or human["source"]["syntheticTrialUpperToleranceV"] != 5.25
            or human["physicalFitApproved"] is not False
            or human["distanceSignalCheckResolved"] is not False
            or state["counts"]["quotes"] != 0
            or state["counts"]["sales_orders"] != 0):
        raise ValueError("verified_synthetic_voltage_state_required")
    return state, snapshot, answer, human


def _reply(human: dict) -> dict:
    conditional = human["decision"] == "conditional_synthetic_accept"
    decision_text = ("合成試験の上限5.25V以内として資料上のみ条件付き採用しました。"
                     if conditional else "合成担当役は再測定待ちを選びました。")
    text = ("合成TS-40案件の盤端模擬信号0.2V/5.2Vは名目上限5.0Vを超えます。"
            + decision_text
            + "現物の実測、盤配線、容量、配線距離・信号、変換器適合、正式価格、"
              "出荷可否は人の確認待ちです。顧客へは送信していません。")
    return {
        "state": "pending_human_verification",
        "text": text,
        "sourceRangeScreened": conditional,
        "syntheticDistanceCheckResolved": False,
        "verifiedPhysicalFit": False,
        "physicalFitApproved": False,
        "readyToReply": False,
        "customerSent": False,
        "quoteIssued": False,
        "orderRegistered": False,
        "sourceRevisionSha256": human["revisionSha256"],
        "humanDecision": human["decision"],
    }


def _body(request_id: str, row_id: str, snapshot: dict, answer: dict,
          human: dict, reply: dict, remaining: list[dict], created: str) -> dict:
    return {
        "runId": row_id,
        "requestId": request_id,
        "basisSha256": snapshot["basisSha256"],
        "answerSha256": answer["answerSha256"],
        "toleranceRevisionSha256": human["revisionSha256"],
        "sourceSha256": human["sourceSha256"],
        "humanDecision": human["decision"],
        "humanActor": human["actor"],
        "reply": reply,
        "remainingChecks": remaining,
        "replyOrigin": "verified_business_state",
        "createdAtUtc": created,
    }


def _events(db: sqlite3.Connection, run_id: str) -> list[dict]:
    rows = db.execute(
        f"SELECT kind,resource,detail_json,created_at FROM {EVENT_TABLE} "
        "WHERE run_id=? ORDER BY sequence", (run_id,)).fetchall()
    return [{"kind": row["kind"], "resource": row["resource"],
             "detail": json.loads(row["detail_json"]),
             "atUtc": row["created_at"]} for row in rows]


def _expected_events(body: dict) -> list[dict]:
    at = body["createdAtUtc"]
    return [
        {"kind": "verified_state_read", "resource": "case",
         "detail": {"basisSha256": body["basisSha256"]}, "atUtc": at},
        {"kind": "verified_state_read", "resource": "abnormal_observation",
         "detail": {"answerSha256": body["answerSha256"]}, "atUtc": at},
        {"kind": "verified_state_read", "resource": "connection_source",
         "detail": {"sourceSha256": body["sourceSha256"]}, "atUtc": at},
        {"kind": "verified_state_read", "resource": "human_disposition",
         "detail": {"revisionSha256": body["toleranceRevisionSha256"]}, "atUtc": at},
        {"kind": "safe_unsent_reply_saved", "resource": None,
         "detail": {"replySha256": controller.digest(body["reply"]),
                    "modelTextAdopted": False}, "atUtc": at},
    ]


def _read_unlocked(request_id: str, context: tuple | None = None) -> dict | None:
    with checks._connect() as db:
        row = db.execute(f"SELECT * FROM {RUN_TABLE} WHERE request_id=?",
                         (request_id,)).fetchone()
        if row is None:
            return None
        events = _events(db, row["id"])
    state, snapshot, answer, human = context or _context(request_id)
    reply = _reply(human)
    prior = checks.status(request_id)
    if prior is None or prior["status"] != "completed":
        raise ValueError("prior_model_readback_missing")
    remaining = prior["remainingChecks"]
    if ({item["code"] for item in remaining} != set(REMAINING_CODES)
            or len(remaining) != len(REMAINING_CODES)):
        raise ValueError("prior_remaining_checks_invalid")
    expected = _body(request_id, row["id"], snapshot, answer, human,
                     reply, remaining, row["created_at"])
    if (row["basis_sha256"] != expected["basisSha256"]
            or row["answer_sha256"] != expected["answerSha256"]
            or row["tolerance_revision_sha256"] != expected["toleranceRevisionSha256"]
            or row["source_sha256"] != expected["sourceSha256"]
            or row["human_decision"] != expected["humanDecision"]
            or row["human_actor_json"] != controller.canonical(expected["humanActor"])
            or row["reply_json"] != controller.canonical(expected["reply"])
            or row["remaining_json"] != controller.canonical(expected["remainingChecks"])
            or row["reply_origin"] != "verified_business_state"
            or row["row_sha256"] != controller.digest(expected)):
        raise ValueError("voltage_resolution_chain_invalid")
    if events != _expected_events(expected):
        raise ValueError("voltage_resolution_event_chain_invalid")
    return {
        **expected,
        "rowSha256": row["row_sha256"],
        "status": "completed",
        "readyToReply": False,
        "modelText": None,
        "modelTextAdopted": False,
        "modelRunBound": False,
        "customerSent": False,
        "events": events,
    }


def read(request_id: str) -> dict | None:
    if not checks.DB.exists():
        return None
    with checks.LOCK:
        return _read_unlocked(request_id)


def record(request_id: str, value: dict) -> tuple[int, dict]:
    if set(value) not in (set(), {"revisionSha256"}):
        return 422, {"error": "空JSONまたは現行判断のrevisionSha256だけを指定してください。"}
    if "revisionSha256" in value and (
            not isinstance(value["revisionSha256"], str)
            or len(value["revisionSha256"]) != 64):
        return 422, {"error": "判断のrevisionSha256を指定してください。"}
    try:
        context = _context(request_id)
    except KeyError:
        return 404, {"error": "案件がありません。"}
    except (ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        return 409, {"error": "第2版の異常値・合成担当判断・見積受注状態を照合できません。"}
    _, snapshot, answer, human = context
    if value.get("revisionSha256", human["revisionSha256"]) != human["revisionSha256"]:
        return 409, {"error": "指定した人役判断の版が現在の保存版と一致しません。"}
    prior = checks.status(request_id)
    if prior is None or prior["status"] != "completed":
        return 409, {"error": "異常値に対する既存Agentの再読結果を照合できません。"}
    remaining = prior["remainingChecks"]
    if ({item["code"] for item in remaining} != set(REMAINING_CODES)
            or len(remaining) != len(REMAINING_CODES)):
        return 409, {"error": "未確認項目の保存版が一致しません。"}
    reply = _reply(human)
    with checks.LOCK, checks._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            current = _context(request_id)
        except (ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
            return 409, {"error": "保存直前に案件・資料・人役判断が変わりました。"}
        if (current[1]["basisSha256"] != snapshot["basisSha256"]
                or current[2]["answerSha256"] != answer["answerSha256"]
                or current[3]["revisionSha256"] != human["revisionSha256"]):
            return 409, {"error": "保存直前に案件・資料・人役判断が変わりました。"}
        existing = db.execute(f"SELECT id FROM {RUN_TABLE} WHERE request_id=?",
                              (request_id,)).fetchone()
        if existing is not None:
            return 200, _read_unlocked(request_id, context)
        row_id, created = "VTRR-" + uuid4().hex[:12].upper(), controller.now()
        body = _body(request_id, row_id, snapshot, answer, human,
                     reply, remaining, created)
        db.execute(f"INSERT INTO {RUN_TABLE} VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (request_id, row_id, body["basisSha256"], body["answerSha256"],
                    body["toleranceRevisionSha256"], body["sourceSha256"],
                    body["humanDecision"], controller.canonical(body["humanActor"]),
                    controller.canonical(reply), controller.canonical(remaining),
                    body["replyOrigin"], created, controller.digest(body)))
        # These are service verification reads, not model Tool calls.
        for resource, detail in (
                ("case", {"basisSha256": body["basisSha256"]}),
                ("abnormal_observation", {"answerSha256": body["answerSha256"]}),
                ("connection_source", {"sourceSha256": body["sourceSha256"]}),
                ("human_disposition", {"revisionSha256": body["toleranceRevisionSha256"]})):
            db.execute(f"INSERT INTO {EVENT_TABLE} "
                       "(run_id,kind,resource,detail_json,created_at) VALUES(?,?,?,?,?)",
                       (row_id, "verified_state_read", resource,
                        controller.canonical(detail), created))
        db.execute(f"INSERT INTO {EVENT_TABLE} "
                   "(run_id,kind,resource,detail_json,created_at) VALUES(?,?,?,?,?)",
                   (row_id, "safe_unsent_reply_saved", None,
                    controller.canonical({"replySha256": controller.digest(reply),
                                          "modelTextAdopted": False}), created))
    return 201, read(request_id)
