"""Synthetic technical partial answer and a separate real-model readback.

The technical answer is an observation by a synthetic evaluator operated by
root. It never certifies physical fit. Neither this module nor its Agent can
issue a quote, send a message, or alter the original case/follow-up tables.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from pathlib import Path
from threading import RLock, Thread
from uuid import UUID, uuid4

import controller
import followup_agent


DB = Path(__file__).resolve().parent / "verification.sqlite3"
LOCK = RLock()
CHECK_CODE = "distance_signal"
EVIDENCE_KIND = "synthetic_observation"
MEASURED_EVIDENCE_KIND = "synthetic_measured_fixture"
VOLTAGE_MEASURED_EVIDENCE_KIND = "synthetic_voltage_measured_fixture"
VOLTAGE_ABNORMAL_EVIDENCE_KIND = "synthetic_voltage_abnormal_fixture"
ABNORMAL_EVIDENCE_KIND = "synthetic_abnormal_fixture"
MISSING_SIGNAL_EVIDENCE_KIND = "synthetic_signal_missing_fixture"
REMEASUREMENT_EVIDENCE_KIND = "synthetic_remeasurement_fixture"
EVIDENCE_KINDS = {EVIDENCE_KIND, MEASURED_EVIDENCE_KIND,
                  ABNORMAL_EVIDENCE_KIND, MISSING_SIGNAL_EVIDENCE_KIND}
REVISION_EVIDENCE_KINDS = {MEASURED_EVIDENCE_KIND, ABNORMAL_EVIDENCE_KIND}
ADJUDICATION_DECISIONS = {"accept_current", "request_remeasurement"}
REMEASUREMENT_DECISIONS = {"accept_remeasurement", "reject_remeasurement"}
PROVENANCE_ORIGIN = "fixed_synthetic_fixture"
PROVENANCE_METHOD = "fixed_synthetic_panel_end_signal"


def _fixture_finding(planned_distance_m: int) -> str:
    """A fixed simulation input, never a claim about the installed equipment."""
    return (f"計画{planned_distance_m}mに対し合成測定{planned_distance_m}m、"
            "盤端模擬信号4mA/20mAを記録。合成試験のみで現物未測定。")


def _abnormal_fixture_finding(planned_distance_m: int) -> str:
    """Out-of-nominal simulation input; it says nothing about real hardware."""
    return (f"計画{planned_distance_m}mに対し合成測定{planned_distance_m}m、"
            "盤端模擬信号3mA/21mAを記録。合成試験のみで現物未測定。")


def _voltage_fixture_finding(planned_distance_m: int) -> str:
    """Fixed 0–5V simulation for the saved case, never a physical reading."""
    return (f"計画{planned_distance_m}mに対し合成測定{planned_distance_m}m、"
            "盤端模擬信号0.5V/4.5Vを記録。合成試験のみで現物未測定。")


def _voltage_abnormal_fixture_finding(planned_distance_m: int) -> str:
    """Fixed 0–5V trial with 5.2V outside nominal range, not a real reading."""
    return (f"計画{planned_distance_m}mに対し合成測定{planned_distance_m}m、"
            "盤端模擬信号0.2V/5.2Vを記録。合成試験のみで現物未測定。")


def _valid_revision_pair(panel: str, original_kind: str, revised_kind: str) -> bool:
    return ((panel == "4-20mA" and original_kind == MISSING_SIGNAL_EVIDENCE_KIND
             and revised_kind in REVISION_EVIDENCE_KINDS)
            or (panel == "0-5V" and original_kind == EVIDENCE_KIND
                and revised_kind in {VOLTAGE_MEASURED_EVIDENCE_KIND,
                                     VOLTAGE_ABNORMAL_EVIDENCE_KIND}))


def _revision_finding(evidence_kind: str, planned_distance_m: int) -> str:
    if evidence_kind == MEASURED_EVIDENCE_KIND:
        return _fixture_finding(planned_distance_m)
    if evidence_kind == ABNORMAL_EVIDENCE_KIND:
        return _abnormal_fixture_finding(planned_distance_m)
    if evidence_kind == VOLTAGE_MEASURED_EVIDENCE_KIND:
        return _voltage_fixture_finding(planned_distance_m)
    if evidence_kind == VOLTAGE_ABNORMAL_EVIDENCE_KIND:
        return _voltage_abnormal_fixture_finding(planned_distance_m)
    raise ValueError("unsupported_revision_evidence_kind")


def _missing_signal_fixture_finding(planned_distance_m: int) -> str:
    """A synthetic length record with no panel signal measurement."""
    return (f"計画{planned_distance_m}mに対し合成配線長{planned_distance_m}mを記録。"
            "盤端模擬信号の測定値は未取得。合成試験のみで現物未測定。")


def _remeasurement_finding(planned_distance_m: int) -> str:
    """A third fixed synthetic reading, distinct from both rejected readings."""
    return (f"計画{planned_distance_m}mに対し合成再測定{planned_distance_m}m、"
            "盤端模擬信号4.2mA/19.8mAを記録。合成試験のみで現物未測定。")


def _answer_state(evidence_kind: str) -> str:
    return {
        EVIDENCE_KIND: "synthetic_observation_saved",
        MEASURED_EVIDENCE_KIND: "synthetic_measured_fixture_saved",
        ABNORMAL_EVIDENCE_KIND: "synthetic_abnormal_fixture_saved",
        MISSING_SIGNAL_EVIDENCE_KIND: "synthetic_signal_missing_fixture_saved",
        REMEASUREMENT_EVIDENCE_KIND: "synthetic_remeasurement_fixture_saved",
    }[evidence_kind]


def _connect() -> sqlite3.Connection:
    if DB.is_symlink():
        raise OSError("verification database must be a regular file")
    db = sqlite3.connect(DB, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def _init_db() -> None:
    if not DB.exists():
        try:
            fd = os.open(DB, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
    if DB.is_symlink() or not DB.is_file():
        raise OSError("verification database must be a regular file")
    DB.chmod(0o600)
    with _connect() as db:
        had_answer_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='technical_check_answers'"
        ).fetchone() is not None
        db.executescript("""
        CREATE TABLE IF NOT EXISTS technical_check_answers (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          review_request_id TEXT NOT NULL, basis_sha256 TEXT NOT NULL,
          followup_run_id TEXT NOT NULL, decision_id TEXT NOT NULL,
          operation_id TEXT NOT NULL UNIQUE, code TEXT NOT NULL,
          finding TEXT NOT NULL, evidence_kind TEXT NOT NULL,
          authenticated_subject TEXT NOT NULL, authenticated_issuer TEXT NOT NULL,
          authenticated_virtual_user_id TEXT NOT NULL,
          created_at TEXT NOT NULL, answer_sha256 TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS technical_check_revisions (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          review_request_id TEXT NOT NULL, basis_sha256 TEXT NOT NULL,
          followup_run_id TEXT NOT NULL, decision_id TEXT NOT NULL,
          operation_id TEXT NOT NULL UNIQUE, code TEXT NOT NULL,
          finding TEXT NOT NULL, evidence_kind TEXT NOT NULL,
          authenticated_subject TEXT NOT NULL, authenticated_issuer TEXT NOT NULL,
          authenticated_virtual_user_id TEXT NOT NULL,
          created_at TEXT NOT NULL, answer_sha256 TEXT NOT NULL,
          prior_answer_sha256 TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS technical_check_revision_conflicts (
          request_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL UNIQUE,
          winning_answer_sha256 TEXT NOT NULL, prior_answer_sha256 TEXT NOT NULL,
          basis_sha256 TEXT NOT NULL, review_request_id TEXT NOT NULL,
          followup_run_id TEXT NOT NULL, decision_id TEXT NOT NULL,
          code TEXT NOT NULL, finding TEXT NOT NULL, evidence_kind TEXT NOT NULL,
          authenticated_subject TEXT NOT NULL, authenticated_issuer TEXT NOT NULL,
          authenticated_virtual_user_id TEXT NOT NULL,
          created_at TEXT NOT NULL, conflict_sha256 TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS technical_check_adjudications (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          operation_id TEXT NOT NULL UNIQUE, review_request_id TEXT NOT NULL,
          basis_sha256 TEXT NOT NULL, draft_sha256 TEXT NOT NULL,
          followup_run_id TEXT NOT NULL, decision_id TEXT NOT NULL,
          winning_answer_sha256 TEXT NOT NULL, conflict_sha256 TEXT NOT NULL,
          decision TEXT NOT NULL, reason TEXT NOT NULL,
          authenticated_subject TEXT NOT NULL, authenticated_issuer TEXT NOT NULL,
          authenticated_virtual_user_id TEXT NOT NULL,
          created_at TEXT NOT NULL, adjudication_sha256 TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS technical_check_remeasurements (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          review_request_id TEXT NOT NULL, basis_sha256 TEXT NOT NULL,
          followup_run_id TEXT NOT NULL, decision_id TEXT NOT NULL,
          operation_id TEXT NOT NULL UNIQUE, code TEXT NOT NULL,
          finding TEXT NOT NULL, evidence_kind TEXT NOT NULL,
          authenticated_subject TEXT NOT NULL, authenticated_issuer TEXT NOT NULL,
          authenticated_virtual_user_id TEXT NOT NULL,
          created_at TEXT NOT NULL, answer_sha256 TEXT NOT NULL,
          prior_answer_sha256 TEXT NOT NULL,
          adjudication_sha256 TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS technical_check_remeasurement_decisions (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          operation_id TEXT NOT NULL UNIQUE, review_request_id TEXT NOT NULL,
          basis_sha256 TEXT NOT NULL, draft_sha256 TEXT NOT NULL,
          followup_run_id TEXT NOT NULL, decision_id TEXT NOT NULL,
          remeasurement_answer_sha256 TEXT NOT NULL,
          adjudication_sha256 TEXT NOT NULL,
          decision TEXT NOT NULL, reason TEXT NOT NULL,
          authenticated_subject TEXT NOT NULL, authenticated_issuer TEXT NOT NULL,
          authenticated_virtual_user_id TEXT NOT NULL,
          created_at TEXT NOT NULL, decision_sha256 TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS technical_check_provenance (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          operation_id TEXT NOT NULL UNIQUE, review_request_id TEXT NOT NULL,
          basis_sha256 TEXT NOT NULL, decision_sha256 TEXT NOT NULL,
          source_document_id TEXT NOT NULL, source_version TEXT NOT NULL,
          source_sha256 TEXT NOT NULL,
          measurement_record_id TEXT NOT NULL,
          measurement_answer_sha256 TEXT NOT NULL,
          measurement_origin TEXT NOT NULL,
          measurement_collected_by TEXT NOT NULL,
          measurement_recorded_at TEXT NOT NULL,
          measurement_method TEXT NOT NULL, reason TEXT NOT NULL,
          authenticated_subject TEXT NOT NULL,
          authenticated_issuer TEXT NOT NULL,
          authenticated_virtual_user_id TEXT NOT NULL,
          created_at TEXT NOT NULL, provenance_sha256 TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS resolution_runs (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          basis_sha256 TEXT NOT NULL, answer_sha256 TEXT NOT NULL,
          model_id TEXT NOT NULL, model_digest TEXT NOT NULL,
          status TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT,
          error_code TEXT, remaining_json TEXT, reply_json TEXT,
          model_text TEXT
        );
        CREATE TABLE IF NOT EXISTS resolution_revision_runs (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          basis_sha256 TEXT NOT NULL, answer_sha256 TEXT NOT NULL,
          model_id TEXT NOT NULL, model_digest TEXT NOT NULL,
          status TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT,
          error_code TEXT, remaining_json TEXT, reply_json TEXT,
          adjudication_sha256 TEXT,
          model_text TEXT
        );
        CREATE TABLE IF NOT EXISTS resolution_remeasurement_runs (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          basis_sha256 TEXT NOT NULL, answer_sha256 TEXT NOT NULL,
          model_id TEXT NOT NULL, model_digest TEXT NOT NULL,
          status TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT,
          error_code TEXT, remaining_json TEXT, reply_json TEXT,
          adjudication_sha256 TEXT NOT NULL,
          model_text TEXT
        );
        CREATE TABLE IF NOT EXISTS resolution_remeasurement_decision_runs (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          basis_sha256 TEXT NOT NULL, answer_sha256 TEXT NOT NULL,
          adjudication_sha256 TEXT NOT NULL, decision_sha256 TEXT NOT NULL,
          model_id TEXT NOT NULL, model_digest TEXT NOT NULL,
          status TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT,
          error_code TEXT, remaining_json TEXT, reply_json TEXT,
          model_text TEXT
        );
        CREATE TABLE IF NOT EXISTS resolution_provenance_runs (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          basis_sha256 TEXT NOT NULL, answer_sha256 TEXT NOT NULL,
          adjudication_sha256 TEXT NOT NULL, decision_sha256 TEXT NOT NULL,
          provenance_sha256 TEXT NOT NULL, model_id TEXT NOT NULL,
          model_digest TEXT NOT NULL, status TEXT NOT NULL,
          started_at TEXT NOT NULL, ended_at TEXT, error_code TEXT,
          remaining_json TEXT, reply_json TEXT, model_text TEXT
        );
        CREATE TABLE IF NOT EXISTS resolution_events (
          sequence INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id TEXT NOT NULL REFERENCES resolution_runs(id),
          kind TEXT NOT NULL, tool_name TEXT, detail_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS resolution_revision_events (
          sequence INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id TEXT NOT NULL REFERENCES resolution_revision_runs(id),
          kind TEXT NOT NULL, tool_name TEXT, detail_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS resolution_remeasurement_events (
          sequence INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id TEXT NOT NULL REFERENCES resolution_remeasurement_runs(id),
          kind TEXT NOT NULL, tool_name TEXT, detail_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS resolution_remeasurement_decision_events (
          sequence INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id TEXT NOT NULL REFERENCES resolution_remeasurement_decision_runs(id),
          kind TEXT NOT NULL, tool_name TEXT, detail_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS resolution_provenance_events (
          sequence INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id TEXT NOT NULL REFERENCES resolution_provenance_runs(id),
          kind TEXT NOT NULL, tool_name TEXT, detail_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS technical_answer_markers (
          request_id TEXT NOT NULL, revision INTEGER NOT NULL
            CHECK(revision IN (1,2,3)),
          answer_sha256 TEXT NOT NULL, basis_sha256 TEXT NOT NULL,
          operation_id TEXT NOT NULL, created_at TEXT NOT NULL,
          origin TEXT NOT NULL CHECK(origin IN ('saved','legacy_backfill')),
          marker_sha256 TEXT NOT NULL,
          PRIMARY KEY(request_id,revision), UNIQUE(operation_id)
        );
        CREATE TRIGGER IF NOT EXISTS technical_answer_markers_no_update
          BEFORE UPDATE ON technical_answer_markers BEGIN
            SELECT RAISE(ABORT, 'technical_answer_marker_is_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS technical_answer_markers_no_delete
          BEFORE DELETE ON technical_answer_markers BEGIN
            SELECT RAISE(ABORT, 'technical_answer_marker_is_append_only');
          END;
        CREATE TABLE IF NOT EXISTS technical_answer_marker_meta (
          id INTEGER PRIMARY KEY CHECK(id=1), source_mode TEXT NOT NULL
            CHECK(source_mode IN ('fresh','legacy'))
        );
        """)
        # The meta row is committed with backfill. If startup stops between
        # schema creation and this transaction, the next startup retries.
        if db.execute("SELECT 1 FROM technical_answer_marker_meta WHERE id=1").fetchone() is None:
            db.execute("BEGIN IMMEDIATE")
            # Recheck after acquiring the write lock: a second startup may
            # have completed the backfill between the first SELECT and BEGIN.
            if db.execute("SELECT 1 FROM technical_answer_marker_meta WHERE id=1").fetchone() is None:
                for revision, table in ((1, "technical_check_answers"),
                                        (2, "technical_check_revisions"),
                                        (3, "technical_check_remeasurements")):
                    for row in db.execute(f"SELECT * FROM {table}").fetchall():
                        if row["answer_sha256"] == controller.digest(_answer_value(row)):
                            _insert_answer_marker(db, row, revision, "legacy_backfill")
                db.execute("INSERT INTO technical_answer_marker_meta VALUES(1,?)",
                           ("legacy" if had_answer_table else "fresh",))
        columns = {row["name"] for row in db.execute(
            "PRAGMA table_info(resolution_revision_runs)")}
        if "adjudication_sha256" not in columns:
            db.execute("ALTER TABLE resolution_revision_runs "
                       "ADD COLUMN adjudication_sha256 TEXT")


def init_db() -> None:
    _init_db()
    with LOCK, _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for runs_table, events_table in (("resolution_runs", "resolution_events"),
                                         ("resolution_revision_runs", "resolution_revision_events"),
                                         ("resolution_remeasurement_runs", "resolution_remeasurement_events"),
                                         ("resolution_remeasurement_decision_runs", "resolution_remeasurement_decision_events"),
                                         ("resolution_provenance_runs", "resolution_provenance_events")):
            for row in db.execute(f"SELECT id FROM {runs_table} WHERE status='running'").fetchall():
                db.execute(f"UPDATE {runs_table} SET status='failed',ended_at=?,error_code=? "
                           "WHERE id=? AND status='running'",
                           (controller.now(), "interrupted_by_restart", row["id"]))
                db.execute(f"INSERT INTO {events_table}(run_id,kind,tool_name,detail_json,created_at) "
                           "VALUES(?,?,?,?,?)", (row["id"], "agent_interrupted", None,
                                               controller.canonical({"errorCode": "interrupted_by_restart"}),
                                               controller.now()))


def _snapshot(request_id: str) -> dict:
    state = controller.status(request_id)
    follow = followup_agent.status(request_id)
    request, run, draft, handoff = (state.get(key) for key in
                                    ("request", "run", "draft", "reviewRequest"))
    if (not all((request, run, draft, handoff)) or not follow
            or follow["status"] != "completed"
            or follow["usableForNextStep"] is not True
            or follow["reply"] is None
            or follow["reply"]["state"] != "pending_human_verification"
            or state["counts"]["quotes"] != 0
            or state["counts"]["sales_orders"] != 0):
        raise ValueError("valid_unissued_followup_required")
    technical = [d for d in state["reviewDecisions"]
                 if d["role"] == "technical"
                 and d["decision"] == "needs_physical_connection_check"]
    if (len(technical) != 1 or follow["decisionId"] != technical[0]["id"]
            or follow["decisionSha256"] != controller.digest(technical[0])
            or follow["draftSha256"] != draft["draftSha256"]
            or follow["sourceManifestSha256"] != request["source_manifest_sha256"]):
        raise ValueError("case_followup_version_mismatch")
    checks = follow["reply"].get("nextChecks")
    # status() sets replyTemplate only after matching the complete saved reply
    # against one fixed server template and the accepted Tool submission.
    descriptions = followup_agent.REPLY_TEMPLATES.get(follow.get("replyTemplate"))
    if (descriptions is None or not isinstance(checks, list) or not checks
            or any(not isinstance(c, dict) or
                   c.get("description") != descriptions.get(c.get("code"))
                   for c in checks)
            or len({c["code"] for c in checks}) != len(checks)
            or CHECK_CODE not in {c["code"] for c in checks}):
        raise ValueError("followup_checklist_invalid")
    basis = {
        "requestId": request_id, "inputSha256": request["input_sha256"],
        "sourceManifestSha256": request["source_manifest_sha256"],
        "draftSha256": draft["draftSha256"], "reviewRequestId": handoff["id"],
        "decisionId": technical[0]["id"],
        "decisionSha256": follow["decisionSha256"],
        "followupRunId": follow["runId"],
        "followupReplySha256": controller.digest(follow["reply"]),
    }
    return {**basis, "basisSha256": controller.digest(basis),
            "input": request["input"], "draft": draft["value"],
            "holdReason": technical[0]["reason"], "checks": checks,
            "holdActor": {"subject": technical[0]["authenticated_subject"],
                          "issuer": technical[0]["authenticated_issuer"],
                          "virtualUserId": technical[0]["authenticated_virtual_user_id"]}}


def _answer_value(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "requestId": row["request_id"],
            "reviewRequestId": row["review_request_id"],
            "basisSha256": row["basis_sha256"],
            "followupRunId": row["followup_run_id"],
            "decisionId": row["decision_id"],
            "operationId": row["operation_id"], "code": row["code"],
            "finding": row["finding"], "evidenceKind": row["evidence_kind"],
            "authenticatedSubject": row["authenticated_subject"],
            "authenticatedIssuer": row["authenticated_issuer"],
            "authenticatedVirtualUserId": row["authenticated_virtual_user_id"],
            "createdAtUtc": row["created_at"]}


def _marker_value(row: sqlite3.Row, revision: int, origin: str) -> dict:
    return {"requestId": row["request_id"], "revision": revision,
            "answerSha256": row["answer_sha256"],
            "basisSha256": row["basis_sha256"],
            "operationId": row["operation_id"],
            "createdAtUtc": row["created_at"], "origin": origin}


def _insert_answer_marker(db: sqlite3.Connection, row: sqlite3.Row | dict,
                          revision: int, origin: str = "saved") -> None:
    """Append an invalidation fact in the caller's answer-write transaction."""
    marker = _marker_value(row, revision, origin)
    db.execute("INSERT INTO technical_answer_markers VALUES(?,?,?,?,?,?,?,?)",
               (row["request_id"], revision, row["answer_sha256"],
                row["basis_sha256"], row["operation_id"], row["created_at"],
                origin, controller.digest(marker)))


def _marker_matches_answer(marker: sqlite3.Row | None,
                           row: sqlite3.Row, revision: int) -> bool:
    return (marker is not None
            and marker["marker_sha256"] == controller.digest(
                _marker_value(marker, revision, marker["origin"]))
            and marker["request_id"] == row["request_id"]
            and marker["answer_sha256"] == row["answer_sha256"]
            and marker["basis_sha256"] == row["basis_sha256"]
            and marker["operation_id"] == row["operation_id"]
            and marker["created_at"] == row["created_at"])


def _recorded_answer_state_in_db(db: sqlite3.Connection, request_id: str) -> dict:
    """Check answer body and markers on the caller's SQLite snapshot.

    Result persistence calls this after BEGIN IMMEDIATE.  A separate read
    connection would not be the writer transaction whose result is committed.
    """
    rows = [db.execute(f"SELECT * FROM {table} WHERE request_id=?",
                       (request_id,)).fetchone()
            for table in ("technical_check_answers", "technical_check_revisions",
                          "technical_check_remeasurements")]
    resolution_history = any(db.execute(
        f"SELECT 1 FROM {table} WHERE request_id=?", (request_id,)).fetchone()
        for table in ("resolution_runs", "resolution_revision_runs",
                      "resolution_remeasurement_runs",
                      "resolution_remeasurement_decision_runs",
                      "resolution_provenance_runs"))
    markers = db.execute(
        "SELECT * FROM technical_answer_markers WHERE request_id=? ORDER BY revision",
        (request_id,)).fetchall()
    meta = db.execute("SELECT source_mode FROM technical_answer_marker_meta "
                      "WHERE id=1").fetchone()
    if meta is None:
        return {"state": "read_unavailable", "stored": None, "digestValid": None}
    saved = [row for row in rows if row is not None]
    if not saved:
        if markers:
            return {"state": "answer_missing_with_marker",
                    "stored": True, "digestValid": None}
        if resolution_history:
            return {"state": "answer_missing_with_resolution_history",
                    "stored": None, "digestValid": None}
        if meta["source_mode"] == "legacy":
            return {"state": "legacy_unmarked_unknown",
                    "stored": None, "digestValid": None}
        return {"state": "not_recorded", "stored": False, "digestValid": None}
    if (len(markers) != len(saved)
            or any(not _marker_matches_answer(
                next((marker for marker in markers if marker["revision"] == revision),
                     None), row, revision)
                   for revision, row in enumerate(rows, 1) if row is not None)):
        return {"state": "marker_answer_mismatch", "stored": True,
                "digestValid": None}
    valid = all(row["answer_sha256"] == controller.digest(_answer_value(row))
                for row in saved)
    return {"state": "recorded_digest_valid" if valid else "recorded_digest_invalid",
            "stored": True, "digestValid": valid}


def recorded_answer_state(request_id: str) -> dict:
    """Read the persisted answer gate without depending on follow-up policy."""
    try:
        with LOCK, _connect() as db:
            db.execute("BEGIN")
            return _recorded_answer_state_in_db(db, request_id)
    except (OSError, sqlite3.Error, KeyError, IndexError, TypeError, ValueError):
        return {"state": "read_unavailable", "stored": None, "digestValid": None}


def _conflict_value(row: sqlite3.Row) -> dict:
    return {"requestId": row["request_id"], "operationId": row["operation_id"],
            "winningAnswerSha256": row["winning_answer_sha256"],
            "priorAnswerSha256": row["prior_answer_sha256"],
            "basisSha256": row["basis_sha256"],
            "reviewRequestId": row["review_request_id"],
            "followupRunId": row["followup_run_id"],
            "decisionId": row["decision_id"], "code": row["code"],
            "finding": row["finding"], "evidenceKind": row["evidence_kind"],
            "authenticatedSubject": row["authenticated_subject"],
            "authenticatedIssuer": row["authenticated_issuer"],
            "authenticatedVirtualUserId": row["authenticated_virtual_user_id"],
            "createdAtUtc": row["created_at"]}


def _adjudication_value(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "requestId": row["request_id"],
            "operationId": row["operation_id"],
            "reviewRequestId": row["review_request_id"],
            "basisSha256": row["basis_sha256"],
            "draftSha256": row["draft_sha256"],
            "followupRunId": row["followup_run_id"],
            "decisionId": row["decision_id"],
            "winningAnswerSha256": row["winning_answer_sha256"],
            "conflictSha256": row["conflict_sha256"],
            "decision": row["decision"], "reason": row["reason"],
            "authenticatedSubject": row["authenticated_subject"],
            "authenticatedIssuer": row["authenticated_issuer"],
            "authenticatedVirtualUserId": row["authenticated_virtual_user_id"],
            "createdAtUtc": row["created_at"]}


def _remeasurement_decision_value(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "requestId": row["request_id"],
            "operationId": row["operation_id"],
            "reviewRequestId": row["review_request_id"],
            "basisSha256": row["basis_sha256"],
            "draftSha256": row["draft_sha256"],
            "followupRunId": row["followup_run_id"],
            "decisionId": row["decision_id"],
            "remeasurementAnswerSha256": row["remeasurement_answer_sha256"],
            "adjudicationSha256": row["adjudication_sha256"],
            "decision": row["decision"], "reason": row["reason"],
            "authenticatedSubject": row["authenticated_subject"],
            "authenticatedIssuer": row["authenticated_issuer"],
            "authenticatedVirtualUserId": row["authenticated_virtual_user_id"],
            "createdAtUtc": row["created_at"]}


def _remeasurement_decision(request_id: str, snapshot: dict,
                            answer: sqlite3.Row | None,
                            conflict: dict | None) -> dict | None:
    with LOCK, _connect() as db:
        row = db.execute("SELECT * FROM technical_check_remeasurement_decisions "
                         "WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        return None
    adjudication = conflict["adjudication"] if conflict else None
    value = _remeasurement_decision_value(row)
    if (answer is None or answer["evidence_kind"] != REMEASUREMENT_EVIDENCE_KIND
            or adjudication is None
            or adjudication["decision"] != "request_remeasurement"
            or row["decision_sha256"] != controller.digest(value)
            or row["decision"] not in REMEASUREMENT_DECISIONS
            or not 10 <= len(row["reason"]) <= 400
            or row["basis_sha256"] != snapshot["basisSha256"]
            or row["draft_sha256"] != snapshot["draftSha256"]
            or row["review_request_id"] != snapshot["reviewRequestId"]
            or row["followup_run_id"] != snapshot["followupRunId"]
            or row["decision_id"] != snapshot["decisionId"]
            or row["remeasurement_answer_sha256"] != answer["answer_sha256"]
            or row["adjudication_sha256"] != adjudication["adjudicationSha256"]
            or any(row["authenticated_" + key] != snapshot["holdActor"][actor_key]
                   for key, actor_key in (("subject", "subject"),
                                          ("issuer", "issuer"),
                                          ("virtual_user_id", "virtualUserId")))):
        raise ValueError("remeasurement_decision_chain_invalid")
    return {"id": row["id"], "decision": row["decision"],
            "reason": row["reason"], "decisionSha256": row["decision_sha256"],
            "remeasurementAnswerSha256": row["remeasurement_answer_sha256"],
            "adjudicationSha256": row["adjudication_sha256"],
            "actor": {"subject": row["authenticated_subject"],
                      "issuer": row["authenticated_issuer"],
                      "virtualUserId": row["authenticated_virtual_user_id"]},
            "createdAtUtc": row["created_at"], "syntheticRoleOnly": True,
            "physicalFitApproved": False}


def _provenance_expected(snapshot: dict, answer: sqlite3.Row,
                         decision: dict) -> dict:
    """Expected values come from saved synthetic source and observation rows."""
    docs = controller.source_manifest()
    if controller.digest(docs) != snapshot["sourceManifestSha256"]:
        raise ValueError("synthetic_source_manifest_changed")
    connection = docs["connection"]
    return {
        "reviewRequestId": snapshot["reviewRequestId"],
        "basisSha256": snapshot["basisSha256"],
        "decisionSha256": decision["decisionSha256"],
        "sourceDocumentId": connection["documentId"],
        "sourceVersion": connection["version"],
        "sourceSha256": connection["documentSha256"],
        "measurementRecordId": answer["id"],
        "measurementAnswerSha256": answer["answer_sha256"],
        "measurementOrigin": PROVENANCE_ORIGIN,
        "measurementCollectedBy": answer["authenticated_virtual_user_id"],
        "measurementRecordedAt": answer["created_at"],
        "measurementMethod": PROVENANCE_METHOD,
    }


def _provenance_value(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "requestId": row["request_id"],
        "operationId": row["operation_id"],
        "reviewRequestId": row["review_request_id"],
        "basisSha256": row["basis_sha256"],
        "decisionSha256": row["decision_sha256"],
        "measurementAnswerSha256": row["measurement_answer_sha256"],
        "sourceDocumentId": row["source_document_id"],
        "sourceVersion": row["source_version"],
        "sourceSha256": row["source_sha256"],
        "measurementRecordId": row["measurement_record_id"],
        "measurementOrigin": row["measurement_origin"],
        "measurementCollectedBy": row["measurement_collected_by"],
        "measurementRecordedAt": row["measurement_recorded_at"],
        "measurementMethod": row["measurement_method"],
        "reason": row["reason"],
        "authenticatedSubject": row["authenticated_subject"],
        "authenticatedIssuer": row["authenticated_issuer"],
        "authenticatedVirtualUserId": row["authenticated_virtual_user_id"],
        "createdAtUtc": row["created_at"],
    }


def _source_provenance(request_id: str, snapshot: dict,
                       answer: sqlite3.Row | None,
                       decision: dict | None) -> dict | None:
    with LOCK, _connect() as db:
        row = db.execute("SELECT * FROM technical_check_provenance WHERE request_id=?",
                         (request_id,)).fetchone()
    if row is None:
        return None
    if answer is None or decision is None or decision["decision"] != "accept_remeasurement":
        raise ValueError("source_provenance_chain_invalid")
    expected = _provenance_expected(snapshot, answer, decision)
    value = _provenance_value(row)
    if (row["provenance_sha256"] != controller.digest(value)
            or any(value[key] != expected[key] for key in expected)
            or not 10 <= len(row["reason"]) <= 400
            or any(value["authenticated" + key] != snapshot["holdActor"][actor_key]
                   for key, actor_key in (("Subject", "subject"),
                                          ("Issuer", "issuer"),
                                          ("VirtualUserId", "virtualUserId")))):
        raise ValueError("source_provenance_chain_invalid")
    return {**expected, "id": row["id"], "reason": row["reason"],
            "provenanceSha256": row["provenance_sha256"],
            "createdAtUtc": row["created_at"],
            "syntheticFixtureMatched": True,
            "physicalMeasurementVerified": False}


def _pending_conflict(request_id: str, snapshot: dict,
                      winner: sqlite3.Row | None) -> dict | None:
    """Read the first valid losing value; a conflict cannot authorize either value."""
    with LOCK, _connect() as db:
        row = db.execute("SELECT * FROM technical_check_revision_conflicts WHERE request_id=?",
                         (request_id,)).fetchone()
        if winner is not None and winner["evidence_kind"] == REMEASUREMENT_EVIDENCE_KIND:
            winner = db.execute("SELECT * FROM technical_check_revisions WHERE request_id=?",
                                (request_id,)).fetchone()
    if row is None:
        return None
    if winner is None or "prior_answer_sha256" not in winner.keys():
        raise ValueError("revision_conflict_winner_missing")
    value = _conflict_value(row)
    if (row["conflict_sha256"] != controller.digest(value)
            or row["winning_answer_sha256"] != winner["answer_sha256"]
            or row["prior_answer_sha256"] != winner["prior_answer_sha256"]
            or row["basis_sha256"] != snapshot["basisSha256"]
            or row["review_request_id"] != snapshot["reviewRequestId"]
            or row["followup_run_id"] != snapshot["followupRunId"]
            or row["decision_id"] != snapshot["decisionId"]
            or row["code"] != CHECK_CODE
            or row["evidence_kind"] not in REVISION_EVIDENCE_KINDS
            or row["evidence_kind"] == winner["evidence_kind"]
            or row["finding"] != _revision_finding(
                row["evidence_kind"], snapshot["input"]["plannedDistanceM"])
            or row["operation_id"] == winner["operation_id"]
            or any(row["authenticated_" + key] != winner["authenticated_" + key]
                   for key in ("subject", "issuer", "virtual_user_id"))):
        raise ValueError("revision_conflict_chain_invalid")
    with LOCK, _connect() as db:
        adjudication = db.execute(
            "SELECT * FROM technical_check_adjudications WHERE request_id=?",
            (request_id,)).fetchone()
        revision_run = db.execute(
            "SELECT id FROM resolution_revision_runs WHERE request_id=?",
            (request_id,)).fetchone()
    public_adjudication = None
    if adjudication is not None:
        adjudication_value = _adjudication_value(adjudication)
        if (adjudication["adjudication_sha256"] != controller.digest(adjudication_value)
                or adjudication["basis_sha256"] != snapshot["basisSha256"]
                or adjudication["draft_sha256"] != snapshot["draftSha256"]
                or adjudication["review_request_id"] != snapshot["reviewRequestId"]
                or adjudication["followup_run_id"] != snapshot["followupRunId"]
                or adjudication["decision_id"] != snapshot["decisionId"]
                or adjudication["winning_answer_sha256"] != winner["answer_sha256"]
                or adjudication["conflict_sha256"] != row["conflict_sha256"]
                or adjudication["decision"] not in ADJUDICATION_DECISIONS
                or not 10 <= len(adjudication["reason"]) <= 400
                or any(adjudication["authenticated_" + key] != snapshot["holdActor"][actor_key]
                       for key, actor_key in (("subject", "subject"),
                                              ("issuer", "issuer"),
                                              ("virtual_user_id", "virtualUserId")))):
            raise ValueError("adjudication_chain_invalid")
        public_adjudication = {
            "id": adjudication["id"], "decision": adjudication["decision"],
            "reason": adjudication["reason"],
            "chosenAnswerSha256": (winner["answer_sha256"]
                                   if adjudication["decision"] == "accept_current" else None),
            "adjudicationSha256": adjudication["adjudication_sha256"],
            "createdAtUtc": adjudication["created_at"]}
    return {"operationId": value["operationId"],
            "winningAnswerSha256": value["winningAnswerSha256"],
            "winningFinding": winner["finding"],
            "priorAnswerSha256": value["priorAnswerSha256"],
            "finding": value["finding"], "evidenceKind": value["evidenceKind"],
            "createdAtUtc": value["createdAtUtc"],
            "state": "adjudicated" if public_adjudication else "pending_human_adjudication",
            "conflictSha256": row["conflict_sha256"],
            "adjudicationAllowed": public_adjudication is None and revision_run is None,
            "adjudication": public_adjudication}


def _answer_row(request_id: str, snapshot: dict) -> sqlite3.Row | None:
    with LOCK, _connect() as db:
        original = db.execute("SELECT * FROM technical_check_answers WHERE request_id=?",
                              (request_id,)).fetchone()
        revision = db.execute("SELECT * FROM technical_check_revisions WHERE request_id=?",
                              (request_id,)).fetchone()
        remeasurement = db.execute("SELECT * FROM technical_check_remeasurements WHERE request_id=?",
                                   (request_id,)).fetchone()
    if revision is not None and (original is None
                                 or original["answer_sha256"] != controller.digest(_answer_value(original))
                                 or original["basis_sha256"] != snapshot["basisSha256"]
                                 or not _valid_revision_pair(
                                     snapshot["input"]["panelInput"], original["evidence_kind"],
                                     revision["evidence_kind"])
                                 or revision["finding"] != _revision_finding(
                                     revision["evidence_kind"],
                                     snapshot["input"]["plannedDistanceM"])
                                 or revision["prior_answer_sha256"] != original["answer_sha256"]
                                 or any(revision[key] != original[key] for key in
                                        ("authenticated_subject", "authenticated_issuer",
                                         "authenticated_virtual_user_id"))):
        raise ValueError("technical_answer_revision_chain_invalid")
    row = revision or original
    if row is None:
        if remeasurement is not None:
            raise ValueError("remeasurement_without_prior_answer")
        return None
    value = _answer_value(row)
    if (row["answer_sha256"] != controller.digest(value)
            or row["basis_sha256"] != snapshot["basisSha256"]
            or row["review_request_id"] != snapshot["reviewRequestId"]
            or row["followup_run_id"] != snapshot["followupRunId"]
            or row["decision_id"] != snapshot["decisionId"]
            or row["code"] != CHECK_CODE
            or row["evidence_kind"] not in EVIDENCE_KINDS | {
                VOLTAGE_MEASURED_EVIDENCE_KIND, VOLTAGE_ABNORMAL_EVIDENCE_KIND}):
        raise ValueError("technical_answer_version_mismatch")
    if remeasurement is not None:
        conflict = _pending_conflict(request_id, snapshot, revision)
        adjudication = conflict["adjudication"] if conflict else None
        if (revision is None or adjudication is None
                or adjudication["decision"] != "request_remeasurement"
                or remeasurement["prior_answer_sha256"] != revision["answer_sha256"]
                or remeasurement["adjudication_sha256"] != adjudication["adjudicationSha256"]
                or remeasurement["answer_sha256"] != controller.digest(_answer_value(remeasurement))
                or remeasurement["basis_sha256"] != snapshot["basisSha256"]
                or remeasurement["review_request_id"] != snapshot["reviewRequestId"]
                or remeasurement["followup_run_id"] != snapshot["followupRunId"]
                or remeasurement["decision_id"] != snapshot["decisionId"]
                or remeasurement["code"] != CHECK_CODE
                or remeasurement["evidence_kind"] != REMEASUREMENT_EVIDENCE_KIND
                or remeasurement["finding"] != _remeasurement_finding(
                    snapshot["input"]["plannedDistanceM"])
                or any(remeasurement["authenticated_" + key] != revision["authenticated_" + key]
                       for key in ("subject", "issuer", "virtual_user_id"))):
            raise ValueError("technical_remeasurement_chain_invalid")
        return remeasurement
    return row


def _public_answer(row: sqlite3.Row) -> dict:
    revision = (3 if row["evidence_kind"] == REMEASUREMENT_EVIDENCE_KIND else
                2 if "prior_answer_sha256" in row.keys() else 1)
    return {"id": row["id"], "code": row["code"],
            "finding": row["finding"], "evidenceKind": row["evidence_kind"],
            "createdAtUtc": row["created_at"],
            "answerSha256": row["answer_sha256"],
            "revision": revision,
            "supersedesAnswerId": (_revision_answer_id(row["request_id"])
                                   if revision == 3 else
                                   _original_answer_id(row["request_id"])
                                   if revision == 2 else None),
            "verifiedPhysicalFit": False, "answeredBy": "synthetic_technical_role"}


def _original_answer_id(request_id: str) -> str:
    with LOCK, _connect() as db:
        row = db.execute("SELECT id FROM technical_check_answers WHERE request_id=?",
                         (request_id,)).fetchone()
    if row is None:
        raise ValueError("original_technical_answer_missing")
    return row["id"]


def _revision_answer_id(request_id: str) -> str:
    with LOCK, _connect() as db:
        row = db.execute("SELECT id FROM technical_check_revisions WHERE request_id=?",
                         (request_id,)).fetchone()
    if row is None:
        raise ValueError("revision_technical_answer_missing")
    return row["id"]


def technical_check_history(request_id: str) -> list[dict]:
    snapshot = _snapshot(request_id)
    current = _answer_row(request_id, snapshot)
    if current is None or "prior_answer_sha256" not in current.keys():
        return []
    with LOCK, _connect() as db:
        original = db.execute("SELECT * FROM technical_check_answers WHERE request_id=?",
                              (request_id,)).fetchone()
        revision = db.execute("SELECT * FROM technical_check_revisions WHERE request_id=?",
                              (request_id,)).fetchone()
    history = [{**_public_answer(original), "current": False}]
    if current["evidence_kind"] == REMEASUREMENT_EVIDENCE_KIND and revision is not None:
        history.append({**_public_answer(revision), "current": False})
    return history


def technical_check_status(request_id: str, actor: dict | None = None) -> dict | None:
    import case_succession
    # A valid answer row alone is insufficient: the append-only marker is the
    # surviving evidence that an answer was recorded in this case.
    if recorded_answer_state(request_id)["state"] != "recorded_digest_valid":
        return None
    snapshot = _snapshot(request_id)
    row = _answer_row(request_id, snapshot)
    if row is None:
        return None
    if actor is not None and not case_succession.actor_allowed(
            request_id, actor,
            {"subject": row["authenticated_subject"],
             "issuer": row["authenticated_issuer"],
             "virtualUserId": row["authenticated_virtual_user_id"]}):
        raise ValueError("technical_answer_actor_mismatch")
    conflict = _pending_conflict(request_id, snapshot, row)
    decision = _remeasurement_decision(request_id, snapshot, row, conflict)
    prior_run = status(request_id) if (row["evidence_kind"] == REMEASUREMENT_EVIDENCE_KIND
                                       and decision is None) else None
    decision_allowed = bool(prior_run and prior_run["status"] == "completed"
                            and prior_run["reply"]
                            and prior_run["reply"].get("remeasurementRecorded") is True)
    provenance = _source_provenance(request_id, snapshot, row, decision)
    provenance_expected = (_provenance_expected(snapshot, row, decision)
                           if decision and decision["decision"] == "accept_remeasurement"
                           else None)
    with LOCK, _connect() as db:
        accepted_run = db.execute(
            "SELECT status,basis_sha256,answer_sha256,decision_sha256 "
            "FROM resolution_remeasurement_decision_runs WHERE request_id=?",
            (request_id,)).fetchone()
        prior_reply_verified = bool(
            provenance_expected and accepted_run and conflict and
            _verified_prior_decision_run(db, request_id, snapshot, row,
                                         conflict, decision))
    provenance_allowed = bool(provenance_expected and provenance is None and accepted_run
                              and accepted_run["status"] == "completed"
                              and accepted_run["basis_sha256"] == snapshot["basisSha256"]
                              and accepted_run["answer_sha256"] == row["answer_sha256"]
                              and accepted_run["decision_sha256"] == decision["decisionSha256"]
                              and prior_reply_verified)
    fixture_source = None
    if row["evidence_kind"] in {MEASURED_EVIDENCE_KIND,
                                VOLTAGE_MEASURED_EVIDENCE_KIND,
                                VOLTAGE_ABNORMAL_EVIDENCE_KIND}:
        connection = controller.source_manifest()["connection"]
        if (row["evidence_kind"] in {VOLTAGE_MEASURED_EVIDENCE_KIND,
                                     VOLTAGE_ABNORMAL_EVIDENCE_KIND}
                and controller.digest(controller.source_manifest())
                    != snapshot["sourceManifestSha256"]):
            raise ValueError("connection_source_manifest_changed")
        fixture_source = {
            "origin": "fixed_synthetic_fixture_in_verification_agent",
            "rule": ("_voltage_fixture_finding" if row["evidence_kind"]
                     == VOLTAGE_MEASURED_EVIDENCE_KIND else
                     "_voltage_abnormal_fixture_finding" if row["evidence_kind"]
                     == VOLTAGE_ABNORMAL_EVIDENCE_KIND else "_fixture_finding"),
            "answerSha256": row["answer_sha256"],
            "sourceDocumentId": connection["documentId"],
            "sourceDocumentSha256": connection["documentSha256"],
            "sourceManifestSha256": snapshot["sourceManifestSha256"],
            "physicalMeasurementVerified": False,
        }
        if row["evidence_kind"] in {VOLTAGE_MEASURED_EVIDENCE_KIND,
                                    VOLTAGE_ABNORMAL_EVIDENCE_KIND}:
            fixture_source["sourceVersion"] = connection["version"]
    voltage_expected = None
    if (snapshot["input"]["panelInput"] == "0-5V"
            and row["evidence_kind"] == EVIDENCE_KIND):
        manifest = controller.source_manifest()
        if controller.digest(manifest) != snapshot["sourceManifestSha256"]:
            raise ValueError("connection_source_manifest_changed")
        connection = manifest["connection"]
        voltage_expected = {"sourceDocumentId": connection["documentId"],
                            "sourceVersion": connection["version"],
                            "sourceDocumentSha256": connection["documentSha256"]}
    return {**_public_answer(row), "conflict": conflict,
            "fixtureSource": fixture_source,
            **({"voltageFixtureExpected": voltage_expected}
               if voltage_expected is not None else {}),
            "remeasurementDecision": decision,
            "remeasurementDecisionAllowed": decision_allowed,
            "provenance": provenance,
            "provenanceExpected": provenance_expected,
            "provenanceAllowed": provenance_allowed}


def record_technical_check(value: dict, actor: dict, request_id: str) -> tuple[int, dict]:
    """Store one immutable synthetic observation after an authenticated HOLD."""
    required = {"reviewRequestId", "draftSha256", "followupRunId", "decisionId",
                "operationId", "code", "finding", "evidenceKind"}
    if (set(value) != required or any(not isinstance(value[k], str) for k in required)
            or value["code"] != CHECK_CODE or value["evidenceKind"] not in EVIDENCE_KINDS):
        return 422, {"error": "合成担当役の距離確認、案版、実行版、操作IDを指定してください。"}
    try:
        UUID(value["operationId"])
    except ValueError:
        return 422, {"error": "操作IDはUUIDで指定してください。"}
    finding = value["finding"].strip()
    if any(not isinstance(actor.get(k), str) or not actor[k]
           for k in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "合成担当役を照合できません。"}
    try:
        snapshot = _snapshot(request_id)
    except KeyError:
        return 404, {"error": "案件がありません。"}
    except (ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        return 409, {"error": "元案件と追跡Agentの保存版を照合できません。"}
    evidence_kind = value["evidenceKind"]
    if evidence_kind in {MEASURED_EVIDENCE_KIND, ABNORMAL_EVIDENCE_KIND,
                         MISSING_SIGNAL_EVIDENCE_KIND}:
        if snapshot["input"]["panelInput"] != "4-20mA":
            return 422, {"error": "合成測定fixtureは4–20mA盤の別案件だけで試せます。"}
        finding_for_kind = {
            MEASURED_EVIDENCE_KIND: _fixture_finding,
            ABNORMAL_EVIDENCE_KIND: _abnormal_fixture_finding,
            MISSING_SIGNAL_EVIDENCE_KIND: _missing_signal_fixture_finding,
        }
        expected_finding = finding_for_kind[evidence_kind](
            snapshot["input"]["plannedDistanceM"])
    else:
        expected_finding = (f"{snapshot['input']['plannedDistanceM']}mの敷設経路・実測値は未提示。"
                            "現物の信号品質は未確認。")
    if finding != expected_finding:
        return 422, {"error": "合成試験の入力値と固定観測が一致しません。"}
    if (value["reviewRequestId"] != snapshot["reviewRequestId"]
            or value["draftSha256"] != snapshot["draftSha256"]
            or value["followupRunId"] != snapshot["followupRunId"]
            or value["decisionId"] != snapshot["decisionId"]):
        return 409, {"error": "合成担当役の回答先と保存版が一致しません。"}
    if any(actor[k] != snapshot["holdActor"][k]
           for k in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "保留した合成担当役と回答者が一致しません。"}
    _init_db()
    with LOCK, _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT * FROM technical_check_answers WHERE request_id=?",
                              (request_id,)).fetchone()
        marker = db.execute("SELECT * FROM technical_answer_markers "
                            "WHERE request_id=? AND revision=1",
                            (request_id,)).fetchone()
        if existing:
            if (not _marker_matches_answer(marker, existing, 1)
                    or existing["answer_sha256"] != controller.digest(_answer_value(existing))
                    or existing["basis_sha256"] != snapshot["basisSha256"]
                    or existing["review_request_id"] != snapshot["reviewRequestId"]
                    or existing["followup_run_id"] != snapshot["followupRunId"]
                    or existing["decision_id"] != snapshot["decisionId"]
                    or existing["code"] != CHECK_CODE
                    or existing["evidence_kind"] not in EVIDENCE_KINDS):
                return 409, {"error": "保存済み合成観測の版が一致しません。"}
            if (existing["operation_id"] == value["operationId"]
                    and existing["authenticated_subject"] == actor["subject"]
                    and existing["authenticated_issuer"] == actor["issuer"]
                    and existing["authenticated_virtual_user_id"] == actor["virtualUserId"]
                    and existing["finding"] == finding
                    and existing["evidence_kind"] == evidence_kind
                    and existing["basis_sha256"] == snapshot["basisSha256"]):
                return 200, {"technicalCheckId": existing["id"],
                             "state": _answer_state(evidence_kind),
                             "idempotent": True, "readyToReply": False}
            return 409, {"error": "この案件の合成観測は保存済みです。"}
        if marker is not None:
            return 409, {"error": "回答記録が残るため、合成観測を再保存できません。"}
        if db.execute("SELECT 1 FROM technical_check_answers WHERE operation_id=?",
                      (value["operationId"],)).fetchone():
            return 409, {"error": "操作IDは使用済みです。"}
        if _snapshot(request_id)["basisSha256"] != snapshot["basisSha256"]:
            return 409, {"error": "保存前に案件の版が変わりました。"}
        created = controller.now()
        answer_id = "CHK-" + uuid4().hex[:12].upper()
        row_value = {"id": answer_id, "requestId": request_id,
                     "reviewRequestId": snapshot["reviewRequestId"],
                     "basisSha256": snapshot["basisSha256"],
                     "followupRunId": snapshot["followupRunId"],
                     "decisionId": snapshot["decisionId"],
                     "operationId": value["operationId"], "code": CHECK_CODE,
                     "finding": finding, "evidenceKind": evidence_kind,
                     "authenticatedSubject": actor["subject"],
                     "authenticatedIssuer": actor["issuer"],
                     "authenticatedVirtualUserId": actor["virtualUserId"],
                     "createdAtUtc": created}
        db.execute("INSERT INTO technical_check_answers VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (request_id, answer_id, snapshot["reviewRequestId"],
                    snapshot["basisSha256"], snapshot["followupRunId"],
                    snapshot["decisionId"], value["operationId"], CHECK_CODE,
                    finding, evidence_kind, actor["subject"], actor["issuer"],
                    actor["virtualUserId"], created, controller.digest(row_value)))
        saved_row = db.execute("SELECT * FROM technical_check_answers WHERE request_id=?",
                               (request_id,)).fetchone()
        _insert_answer_marker(db, saved_row, 1)
    return 201, {"technicalCheckId": answer_id,
                 "state": _answer_state(evidence_kind),
                 "idempotent": False, "readyToReply": False}


def record_technical_check_revision(value: dict, actor: dict,
                                    request_id: str) -> tuple[int, dict]:
    """Append one authenticated correction; retain the original answer."""
    required = {"reviewRequestId", "draftSha256", "followupRunId", "decisionId",
                "operationId", "code", "finding", "evidenceKind", "priorAnswerSha256"}
    voltage = value.get("evidenceKind") in {
        VOLTAGE_MEASURED_EVIDENCE_KIND, VOLTAGE_ABNORMAL_EVIDENCE_KIND}
    if voltage:
        required.add("sourceDocumentSha256")
    if (set(value) != required or any(not isinstance(value[k], str) for k in required)
            or value["code"] != CHECK_CODE
            or value["evidenceKind"] not in REVISION_EVIDENCE_KINDS
            | {VOLTAGE_MEASURED_EVIDENCE_KIND,
               VOLTAGE_ABNORMAL_EVIDENCE_KIND}):
        return 422, {"error": "訂正元の回答SHAと固定された合成測定入力を指定してください。"}
    try:
        UUID(value["operationId"])
    except ValueError:
        return 422, {"error": "操作IDはUUIDで指定してください。"}
    if any(not isinstance(actor.get(k), str) or not actor[k]
           for k in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "合成担当役を照合できません。"}
    try:
        snapshot = _snapshot(request_id)
        current = _answer_row(request_id, snapshot)
    except KeyError:
        return 404, {"error": "案件がありません。"}
    except (ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        return 409, {"error": "元案件と回答の保存版を照合できません。"}
    if current is None:
        return 409, {"error": "訂正元の合成観測がありません。"}
    if "prior_answer_sha256" in current.keys():
        with LOCK, _connect() as db:
            original_for_pair = db.execute(
                "SELECT evidence_kind FROM technical_check_answers WHERE request_id=?",
                (request_id,)).fetchone()
        original_kind = original_for_pair["evidence_kind"] if original_for_pair else ""
    else:
        original_kind = current["evidence_kind"]
    if (not _valid_revision_pair(snapshot["input"]["panelInput"],
                                 original_kind, value["evidenceKind"])
            or value["finding"].strip() != _revision_finding(
                value["evidenceKind"], snapshot["input"]["plannedDistanceM"])):
        return 422, {"error": "案件の盤入力と計画距離に対応する固定合成値を指定してください。"}
    if voltage:
        manifest = controller.source_manifest()
        if (controller.digest(manifest) != snapshot["sourceManifestSha256"]
                or value["sourceDocumentSha256"]
                   != manifest["connection"]["documentSha256"]):
            return 409, {"error": "接続資料の保存版SHA-256が一致しません。"}
    if (value["reviewRequestId"] != snapshot["reviewRequestId"]
            or value["draftSha256"] != snapshot["draftSha256"]
            or value["followupRunId"] != snapshot["followupRunId"]
            or value["decisionId"] != snapshot["decisionId"]):
        return 409, {"error": "合成担当役の訂正先と保存版が一致しません。"}
    if any(actor[k] != snapshot["holdActor"][k]
           for k in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "保留した合成担当役と訂正者が一致しません。"}
    if "prior_answer_sha256" not in current.keys():
        if not _valid_revision_pair(snapshot["input"]["panelInput"],
                                    current["evidence_kind"], value["evidenceKind"]):
            return 409, {"error": "この案件の元回答は後日訂正できません。"}
        if value["priorAnswerSha256"] != current["answer_sha256"]:
            return 409, {"error": "訂正元の回答SHAが一致しません。"}
        prior = status(request_id)
        if prior is None or prior["status"] != "completed" or prior["reply"] is None:
            return 409, {"error": "欠測時の未送信返答が保存されていません。"}
    else:
        if value["priorAnswerSha256"] != current["prior_answer_sha256"]:
            return 409, {"error": "訂正元の回答SHAが一致しません。"}
    _init_db()
    with LOCK, _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        original = db.execute("SELECT * FROM technical_check_answers WHERE request_id=?",
                              (request_id,)).fetchone()
        original_marker = db.execute("SELECT * FROM technical_answer_markers "
                                     "WHERE request_id=? AND revision=1",
                                     (request_id,)).fetchone()
        old_run = db.execute("SELECT * FROM resolution_runs WHERE request_id=?",
                             (request_id,)).fetchone()
        if (original is None or old_run is None or old_run["status"] != "completed"
                or not _marker_matches_answer(original_marker, original, 1)
                or not _valid_revision_pair(snapshot["input"]["panelInput"],
                                            original["evidence_kind"],
                                            value["evidenceKind"])
                or original["answer_sha256"] != value["priorAnswerSha256"]
                or old_run["answer_sha256"] != original["answer_sha256"]
                or old_run["basis_sha256"] != snapshot["basisSha256"]
                or _snapshot(request_id)["basisSha256"] != snapshot["basisSha256"]):
            return 409, {"error": "訂正元の欠測回答と未送信返答を照合できません。"}
        existing = db.execute("SELECT * FROM technical_check_revisions WHERE request_id=?",
                              (request_id,)).fetchone()
        revision_marker = db.execute("SELECT * FROM technical_answer_markers "
                                     "WHERE request_id=? AND revision=2",
                                     (request_id,)).fetchone()
        if existing:
            if (not _marker_matches_answer(revision_marker, existing, 2)
                    or existing["answer_sha256"] != controller.digest(_answer_value(existing))
                    or existing["prior_answer_sha256"] != original["answer_sha256"]):
                return 409, {"error": "保存済み訂正の版を照合できません。"}
            if (existing["operation_id"] == value["operationId"]
                    and existing["finding"] == value["finding"].strip()
                    and existing["evidence_kind"] == value["evidenceKind"]
                    and all(existing["authenticated_" + key] == actor[actor_key]
                            for key, actor_key in (("subject", "subject"),
                                                   ("issuer", "issuer"),
                                                   ("virtual_user_id", "virtualUserId")))):
                return 200, {"technicalCheckId": existing["id"],
                             "answerSha256": existing["answer_sha256"],
                             "revision": 2, "state": (
                                 "synthetic_voltage_" + ("measured" if existing["evidence_kind"]
                                                         == VOLTAGE_MEASURED_EVIDENCE_KIND
                                                         else "abnormal") + "_revision_saved"
                                 if voltage else
                                 "synthetic_" + ("measured" if existing["evidence_kind"]
                                                 == MEASURED_EVIDENCE_KIND else "abnormal")
                                 + "_revision_saved"),
                             "idempotent": True, "readyToReply": False}
            if (existing["operation_id"] != value["operationId"]
                    and existing["evidence_kind"] != value["evidenceKind"]):
                try:
                    pending = _pending_conflict(request_id, snapshot, existing)
                except ValueError:
                    return 409, {"error": "保存済み競合記録を照合できません。"}
                if pending is None:
                    if any(db.execute(f"SELECT 1 FROM {table} WHERE operation_id=?",
                                      (value["operationId"],)).fetchone()
                           for table in ("technical_check_answers", "technical_check_revisions",
                                         "technical_check_revision_conflicts")):
                        return 409, {"error": "操作IDは使用済みです。"}
                    created = controller.now()
                    conflict_value = {
                        "requestId": request_id, "operationId": value["operationId"],
                        "winningAnswerSha256": existing["answer_sha256"],
                        "priorAnswerSha256": original["answer_sha256"],
                        "basisSha256": snapshot["basisSha256"],
                        "reviewRequestId": snapshot["reviewRequestId"],
                        "followupRunId": snapshot["followupRunId"],
                        "decisionId": snapshot["decisionId"], "code": CHECK_CODE,
                        "finding": value["finding"].strip(),
                        "evidenceKind": value["evidenceKind"],
                        "authenticatedSubject": actor["subject"],
                        "authenticatedIssuer": actor["issuer"],
                        "authenticatedVirtualUserId": actor["virtualUserId"],
                        "createdAtUtc": created}
                    db.execute("INSERT INTO technical_check_revision_conflicts VALUES"
                               "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (request_id, value["operationId"], existing["answer_sha256"],
                                original["answer_sha256"], snapshot["basisSha256"],
                                snapshot["reviewRequestId"], snapshot["followupRunId"],
                                snapshot["decisionId"], CHECK_CODE, value["finding"].strip(),
                                value["evidenceKind"], actor["subject"], actor["issuer"],
                                actor["virtualUserId"], created,
                                controller.digest(conflict_value)))
                    return 409, {"error": "異なる合成測定値を保存しました。担当者の採否が必要です。",
                                 "conflictRecorded": True,
                                 "conflictState": "pending_human_adjudication"}
                if pending["state"] == "adjudicated":
                    return 409, {"error": "担当者の合成採否は保存済みです。",
                                 "conflictRecorded": True,
                                 "conflictState": "adjudicated"}
                if (pending["operationId"] == value["operationId"]
                        and pending["evidenceKind"] == value["evidenceKind"]
                        and pending["finding"] == value["finding"].strip()):
                    return 409, {"error": "異なる合成測定値は監査記録に保存済みです。",
                                 "conflictRecorded": True, "idempotent": True,
                                 "conflictState": "pending_human_adjudication"}
                return 409, {"error": "異なる合成測定値の競合は記録済みです。",
                             "conflictRecorded": False,
                             "conflictState": "pending_human_adjudication"}
            return 409, {"error": "この案件の合成測定訂正は保存済みです。"}
        if revision_marker is not None:
            return 409, {"error": "訂正記録が残るため、合成測定を再保存できません。"}
        if db.execute("SELECT 1 FROM technical_check_answers WHERE operation_id=?",
                      (value["operationId"],)).fetchone():
            return 409, {"error": "操作IDは使用済みです。"}
        created = controller.now()
        answer_id = "CHK-" + uuid4().hex[:12].upper()
        row_value = {"id": answer_id, "requestId": request_id,
                     "reviewRequestId": snapshot["reviewRequestId"],
                     "basisSha256": snapshot["basisSha256"],
                     "followupRunId": snapshot["followupRunId"],
                     "decisionId": snapshot["decisionId"],
                     "operationId": value["operationId"], "code": CHECK_CODE,
                     "finding": value["finding"].strip(),
                     "evidenceKind": value["evidenceKind"],
                     "authenticatedSubject": actor["subject"],
                     "authenticatedIssuer": actor["issuer"],
                     "authenticatedVirtualUserId": actor["virtualUserId"],
                     "createdAtUtc": created}
        answer_sha = controller.digest(row_value)
        db.execute("INSERT INTO technical_check_revisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (request_id, answer_id, snapshot["reviewRequestId"],
                    snapshot["basisSha256"], snapshot["followupRunId"],
                    snapshot["decisionId"], value["operationId"], CHECK_CODE,
                    row_value["finding"], value["evidenceKind"],
                    actor["subject"], actor["issuer"], actor["virtualUserId"],
                    created, answer_sha, original["answer_sha256"]))
        saved_row = db.execute("SELECT * FROM technical_check_revisions WHERE request_id=?",
                               (request_id,)).fetchone()
        _insert_answer_marker(db, saved_row, 2)
    return 201, {"technicalCheckId": answer_id, "answerSha256": answer_sha,
                 "revision": 2, "state": (
                     "synthetic_voltage_" + ("measured" if value["evidenceKind"]
                                             == VOLTAGE_MEASURED_EVIDENCE_KIND
                                             else "abnormal") + "_revision_saved"
                     if voltage else
                     "synthetic_" + ("measured" if value["evidenceKind"]
                                     == MEASURED_EVIDENCE_KIND else "abnormal")
                     + "_revision_saved"),
                 "idempotent": False, "readyToReply": False}


def record_technical_check_adjudication(value: dict, actor: dict,
                                        request_id: str) -> tuple[int, dict]:
    """Record one synthetic role's explicit choice without changing either measurement."""
    required = {"operationId", "reviewRequestId", "draftSha256", "followupRunId",
                "decisionId", "winningAnswerSha256", "conflictSha256",
                "decision", "reason"}
    if (set(value) != required or any(not isinstance(value[k], str) for k in required)
            or value["decision"] not in ADJUDICATION_DECISIONS
            or value["reason"] != value["reason"].strip()
            or not 10 <= len(value["reason"]) <= 400):
        return 422, {"error": "固定版、採否と10〜400文字の理由を指定してください。"}
    try:
        UUID(value["operationId"])
    except ValueError:
        return 422, {"error": "操作IDはUUIDで指定してください。"}
    if any(not isinstance(actor.get(k), str) or not actor[k]
           for k in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "合成担当役を照合できません。"}
    try:
        snapshot = _snapshot(request_id)
        winner = _answer_row(request_id, snapshot)
        conflict = _pending_conflict(request_id, snapshot, winner)
    except KeyError:
        return 404, {"error": "案件がありません。"}
    except (ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        return 409, {"error": "競合監査と元案件の保存版を照合できません。"}
    if winner is None or conflict is None:
        return 409, {"error": "裁定対象の第2版競合がありません。"}
    if (value["reviewRequestId"] != snapshot["reviewRequestId"]
            or value["draftSha256"] != snapshot["draftSha256"]
            or value["followupRunId"] != snapshot["followupRunId"]
            or value["decisionId"] != snapshot["decisionId"]
            or value["winningAnswerSha256"] != winner["answer_sha256"]
            or value["conflictSha256"] != conflict["conflictSha256"]):
        return 409, {"error": "裁定対象の案件版・競合SHAが一致しません。"}
    if any(actor[key] != snapshot["holdActor"][key]
           for key in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "保留した合成担当役と裁定者が一致しません。"}
    _init_db()
    with LOCK, _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = _snapshot(request_id)
        current_winner = _answer_row(request_id, current)
        current_conflict = _pending_conflict(request_id, current, current_winner)
        if (current["basisSha256"] != snapshot["basisSha256"]
                or current_winner is None
                or current_winner["answer_sha256"] != winner["answer_sha256"]
                or current_conflict is None
                or current_conflict["conflictSha256"] != conflict["conflictSha256"]):
            return 409, {"error": "裁定前に案件または競合監査の版が変わりました。"}
        existing = db.execute(
            "SELECT * FROM technical_check_adjudications WHERE request_id=?",
            (request_id,)).fetchone()
        if existing is not None:
            saved = _adjudication_value(existing)
            if (existing["adjudication_sha256"] != controller.digest(saved)
                    or current_conflict["adjudication"] is None
                    or current_conflict["adjudication"]["adjudicationSha256"]
                       != existing["adjudication_sha256"]):
                return 409, {"error": "保存済み裁定の版を照合できません。"}
            if (existing["operation_id"] == value["operationId"]
                    and existing["review_request_id"] == value["reviewRequestId"]
                    and existing["draft_sha256"] == value["draftSha256"]
                    and existing["followup_run_id"] == value["followupRunId"]
                    and existing["decision_id"] == value["decisionId"]
                    and existing["winning_answer_sha256"] == value["winningAnswerSha256"]
                    and existing["conflict_sha256"] == value["conflictSha256"]
                    and existing["decision"] == value["decision"]
                    and existing["reason"] == value["reason"]
                    and existing["authenticated_subject"] == actor["subject"]
                    and existing["authenticated_issuer"] == actor["issuer"]
                    and existing["authenticated_virtual_user_id"] == actor["virtualUserId"]):
                return 200, {"adjudicationId": existing["id"],
                             "adjudicationSha256": existing["adjudication_sha256"],
                             "decision": existing["decision"],
                             "state": "synthetic_adjudication_saved",
                             "idempotent": True, "readyToReply": False}
            return 409, {"error": "この案件の合成採否は保存済みです。"}
        if not current_conflict["adjudicationAllowed"]:
            return 409, {"error": "競合再読済み案件はこの裁定後に再実行できません。"}
        if any(db.execute(f"SELECT 1 FROM {table} WHERE operation_id=?",
                          (value["operationId"],)).fetchone()
               for table in ("technical_check_answers", "technical_check_revisions",
                             "technical_check_revision_conflicts",
                             "technical_check_adjudications")):
            return 409, {"error": "操作IDは使用済みです。"}
        old_run = db.execute("SELECT * FROM resolution_runs WHERE request_id=?",
                             (request_id,)).fetchone()
        if (old_run is None or old_run["status"] != "completed"
                or old_run["basis_sha256"] != snapshot["basisSha256"]
                or old_run["answer_sha256"] != winner["prior_answer_sha256"]):
            return 409, {"error": "欠測時の未送信Agent返答を照合できません。"}
        created = controller.now()
        adjudication_id = "ADJ-" + uuid4().hex[:12].upper()
        saved = {"id": adjudication_id, "requestId": request_id,
                 "operationId": value["operationId"],
                 "reviewRequestId": snapshot["reviewRequestId"],
                 "basisSha256": snapshot["basisSha256"],
                 "draftSha256": snapshot["draftSha256"],
                 "followupRunId": snapshot["followupRunId"],
                 "decisionId": snapshot["decisionId"],
                 "winningAnswerSha256": winner["answer_sha256"],
                 "conflictSha256": conflict["conflictSha256"],
                 "decision": value["decision"], "reason": value["reason"],
                 "authenticatedSubject": actor["subject"],
                 "authenticatedIssuer": actor["issuer"],
                 "authenticatedVirtualUserId": actor["virtualUserId"],
                 "createdAtUtc": created}
        sha = controller.digest(saved)
        db.execute("INSERT INTO technical_check_adjudications VALUES"
                   "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (request_id, adjudication_id, value["operationId"],
                    snapshot["reviewRequestId"], snapshot["basisSha256"],
                    snapshot["draftSha256"], snapshot["followupRunId"],
                    snapshot["decisionId"], winner["answer_sha256"],
                    conflict["conflictSha256"], value["decision"],
                    value["reason"], actor["subject"], actor["issuer"],
                    actor["virtualUserId"], created, sha))
    return 201, {"adjudicationId": adjudication_id,
                 "adjudicationSha256": sha, "decision": value["decision"],
                 "state": "synthetic_adjudication_saved",
                 "idempotent": False, "readyToReply": False}


def record_technical_check_remeasurement(value: dict, actor: dict,
                                         request_id: str) -> tuple[int, dict]:
    """Append one fixed synthetic third reading after both prior readings were rejected."""
    required = {"reviewRequestId", "draftSha256", "followupRunId", "decisionId",
                "operationId", "code", "finding", "evidenceKind",
                "priorAnswerSha256", "adjudicationSha256"}
    if (set(value) != required or any(not isinstance(value[key], str) for key in required)
            or value["code"] != CHECK_CODE
            or value["evidenceKind"] != REMEASUREMENT_EVIDENCE_KIND):
        return 422, {"error": "裁定SHAと第2版SHAを指定し、固定の合成再測定値を提出してください。"}
    try:
        UUID(value["operationId"])
    except ValueError:
        return 422, {"error": "操作IDはUUIDで指定してください。"}
    if any(not isinstance(actor.get(key), str) or not actor[key]
           for key in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "合成担当役を照合できません。"}
    try:
        snapshot = _snapshot(request_id)
        current = _answer_row(request_id, snapshot)
        conflict = _pending_conflict(request_id, snapshot, current)
    except KeyError:
        return 404, {"error": "案件がありません。"}
    except (ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        return 409, {"error": "元案件・第2版・裁定の保存版を照合できません。"}
    adjudication = conflict["adjudication"] if conflict else None
    if (current is None or conflict is None or adjudication is None
            or adjudication["decision"] != "request_remeasurement"):
        return 409, {"error": "両値不採用の裁定が保存されていません。"}
    if (snapshot["input"]["panelInput"] != "4-20mA"
            or value["finding"] != _remeasurement_finding(
                snapshot["input"]["plannedDistanceM"])):
        return 422, {"error": "計画距離と固定合成再測定値が一致しません。"}
    if (value["reviewRequestId"] != snapshot["reviewRequestId"]
            or value["draftSha256"] != snapshot["draftSha256"]
            or value["followupRunId"] != snapshot["followupRunId"]
            or value["decisionId"] != snapshot["decisionId"]
            or value["adjudicationSha256"] != adjudication["adjudicationSha256"]
            or value["priorAnswerSha256"] != conflict["winningAnswerSha256"]):
        return 409, {"error": "再測定対象の案件版・第2版SHA・裁定SHAが一致しません。"}
    if any(actor[key] != snapshot["holdActor"][key]
           for key in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "保留した合成担当役と再測定者が一致しません。"}
    _init_db()
    with LOCK, _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if _snapshot(request_id)["basisSha256"] != snapshot["basisSha256"]:
            return 409, {"error": "保存前に案件の版が変わりました。"}
        checked = _answer_row(request_id, snapshot)
        latest_conflict = _pending_conflict(request_id, snapshot, checked)
        if (checked is None or latest_conflict is None
                or latest_conflict["conflictSha256"] != conflict["conflictSha256"]
                or latest_conflict["adjudication"] is None
                or latest_conflict["adjudication"]["adjudicationSha256"]
                   != adjudication["adjudicationSha256"]):
            return 409, {"error": "保存前に第2版または裁定の版が変わりました。"}
        existing = db.execute("SELECT * FROM technical_check_remeasurements WHERE request_id=?",
                              (request_id,)).fetchone()
        remeasurement_marker = db.execute("SELECT * FROM technical_answer_markers "
                                          "WHERE request_id=? AND revision=3",
                                          (request_id,)).fetchone()
        if existing is not None:
            if (not _marker_matches_answer(remeasurement_marker, existing, 3)
                    or existing["answer_sha256"] != controller.digest(_answer_value(existing))
                    or existing["prior_answer_sha256"] != value["priorAnswerSha256"]
                    or existing["adjudication_sha256"] != value["adjudicationSha256"]):
                return 409, {"error": "保存済み再測定の版を照合できません。"}
            if (existing["operation_id"] == value["operationId"]
                    and existing["finding"] == value["finding"]
                    and existing["evidence_kind"] == value["evidenceKind"]
                    and all(existing["authenticated_" + key] == actor[actor_key]
                            for key, actor_key in (("subject", "subject"),
                                                   ("issuer", "issuer"),
                                                   ("virtual_user_id", "virtualUserId")))):
                return 200, {"technicalCheckId": existing["id"],
                             "answerSha256": existing["answer_sha256"],
                             "revision": 3, "state": "synthetic_remeasurement_saved",
                             "idempotent": True, "readyToReply": False}
            return 409, {"error": "この案件の合成再測定は保存済みです。"}
        if remeasurement_marker is not None:
            return 409, {"error": "再測定記録が残るため、合成値を再保存できません。"}
        if (checked["answer_sha256"] != value["priorAnswerSha256"]
                or checked["evidence_kind"] == REMEASUREMENT_EVIDENCE_KIND):
            return 409, {"error": "再測定対象の第2版が変わりました。"}
        previous = status(request_id)
        if (previous is None or previous["status"] != "completed"
                or previous["reply"] is None
                or previous["reply"].get("adjudicationSha256")
                   != adjudication["adjudicationSha256"]):
            return 409, {"error": "両値不採用後の未送信返答が保存されていません。"}
        if any(db.execute(f"SELECT 1 FROM {table} WHERE operation_id=?",
                          (value["operationId"],)).fetchone()
               for table in ("technical_check_answers", "technical_check_revisions",
                             "technical_check_revision_conflicts",
                             "technical_check_adjudications",
                             "technical_check_remeasurements")):
            return 409, {"error": "操作IDは使用済みです。"}
        prior_run = db.execute("SELECT status,answer_sha256,adjudication_sha256 "
                               "FROM resolution_revision_runs WHERE request_id=?",
                               (request_id,)).fetchone()
        if (prior_run is None or prior_run["status"] != "completed"
                or prior_run["answer_sha256"] != checked["answer_sha256"]
                or prior_run["adjudication_sha256"] != adjudication["adjudicationSha256"]):
            return 409, {"error": "裁定後Agent返答の保存版が一致しません。"}
        created = controller.now()
        answer_id = "CHK-" + uuid4().hex[:12].upper()
        saved = {"id": answer_id, "requestId": request_id,
                 "reviewRequestId": snapshot["reviewRequestId"],
                 "basisSha256": snapshot["basisSha256"],
                 "followupRunId": snapshot["followupRunId"],
                 "decisionId": snapshot["decisionId"],
                 "operationId": value["operationId"], "code": CHECK_CODE,
                 "finding": value["finding"], "evidenceKind": REMEASUREMENT_EVIDENCE_KIND,
                 "authenticatedSubject": actor["subject"],
                 "authenticatedIssuer": actor["issuer"],
                 "authenticatedVirtualUserId": actor["virtualUserId"],
                 "createdAtUtc": created}
        answer_sha = controller.digest(saved)
        db.execute("INSERT INTO technical_check_remeasurements VALUES"
                   "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (request_id, answer_id, snapshot["reviewRequestId"],
                    snapshot["basisSha256"], snapshot["followupRunId"],
                    snapshot["decisionId"], value["operationId"], CHECK_CODE,
                    value["finding"], REMEASUREMENT_EVIDENCE_KIND,
                    actor["subject"], actor["issuer"], actor["virtualUserId"],
                    created, answer_sha, value["priorAnswerSha256"],
                    value["adjudicationSha256"]))
        saved_row = db.execute("SELECT * FROM technical_check_remeasurements "
                               "WHERE request_id=?", (request_id,)).fetchone()
        _insert_answer_marker(db, saved_row, 3)
    return 201, {"technicalCheckId": answer_id, "answerSha256": answer_sha,
                 "revision": 3, "state": "synthetic_remeasurement_saved",
                 "idempotent": False, "readyToReply": False}


def record_technical_check_remeasurement_decision(
        value: dict, actor: dict, request_id: str) -> tuple[int, dict]:
    """Record a synthetic role's explicit decision on the third reading."""
    required = {"operationId", "reviewRequestId", "draftSha256",
                "followupRunId", "decisionId", "remeasurementAnswerSha256",
                "adjudicationSha256", "decision", "reason"}
    if (set(value) != required
            or any(not isinstance(value[key], str) for key in required)
            or value["decision"] not in REMEASUREMENT_DECISIONS
            or value["reason"] != value["reason"].strip()
            or not 10 <= len(value["reason"]) <= 400):
        return 422, {"error": "第3版の採否と10〜400字の理由を指定してください。"}
    try:
        UUID(value["operationId"])
    except ValueError:
        return 422, {"error": "操作IDはUUIDで指定してください。"}
    if any(not isinstance(actor.get(key), str) or not actor[key]
           for key in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "合成担当役を照合できません。"}
    try:
        snapshot = _snapshot(request_id)
        answer = _answer_row(request_id, snapshot)
        conflict = _pending_conflict(request_id, snapshot, answer)
        existing_decision = _remeasurement_decision(request_id, snapshot, answer, conflict)
    except KeyError:
        return 404, {"error": "案件がありません。"}
    except (ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        return 409, {"error": "第3版の回答と裁定を照合できません。"}
    adjudication = conflict["adjudication"] if conflict else None
    if (answer is None or answer["evidence_kind"] != REMEASUREMENT_EVIDENCE_KIND
            or adjudication is None
            or adjudication["decision"] != "request_remeasurement"):
        return 409, {"error": "採否対象の第3版が保存されていません。"}
    if (value["reviewRequestId"] != snapshot["reviewRequestId"]
            or value["draftSha256"] != snapshot["draftSha256"]
            or value["followupRunId"] != snapshot["followupRunId"]
            or value["decisionId"] != snapshot["decisionId"]
            or value["remeasurementAnswerSha256"] != answer["answer_sha256"]
            or value["adjudicationSha256"] != adjudication["adjudicationSha256"]):
        return 409, {"error": "案件版・第3版SHA・旧裁定SHAが一致しません。"}
    if any(actor[key] != snapshot["holdActor"][key]
           for key in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "保留した合成担当役と採否者が一致しません。"}
    if existing_decision is None:
        previous = status(request_id)
        if (previous is None or previous["status"] != "completed"
                or previous["reply"] is None
                or previous["reply"].get("remeasurementRecorded") is not True):
            return 409, {"error": "第3版を読んだAgent返答が保存されていません。"}
    with LOCK, _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current_snapshot = _snapshot(request_id)
        current_answer = _answer_row(request_id, current_snapshot)
        current_conflict = _pending_conflict(request_id, current_snapshot, current_answer)
        if (current_snapshot["basisSha256"] != snapshot["basisSha256"]
                or current_answer is None
                or current_answer["answer_sha256"] != answer["answer_sha256"]
                or current_conflict is None
                or current_conflict["adjudication"] is None
                or current_conflict["adjudication"]["adjudicationSha256"]
                   != adjudication["adjudicationSha256"]):
            return 409, {"error": "保存直前に第3版または裁定が変わりました。"}
        existing = db.execute("SELECT * FROM technical_check_remeasurement_decisions "
                              "WHERE request_id=?", (request_id,)).fetchone()
        if existing is not None:
            if (existing["operation_id"] == value["operationId"]
                    and existing["decision"] == value["decision"]
                    and existing["reason"] == value["reason"]
                    and existing["decision_sha256"] == controller.digest(
                        _remeasurement_decision_value(existing))
                    and all(existing["authenticated_" + key] == actor[actor_key]
                            for key, actor_key in (("subject", "subject"),
                                                   ("issuer", "issuer"),
                                                   ("virtual_user_id", "virtualUserId")))):
                return 200, {"remeasurementDecisionId": existing["id"],
                             "decisionSha256": existing["decision_sha256"],
                             "decision": existing["decision"],
                             "idempotent": True, "readyToReply": False}
            return 409, {"error": "この案件の第3版採否は保存済みです。"}
        if any(db.execute(f"SELECT 1 FROM {table} WHERE operation_id=?",
                          (value["operationId"],)).fetchone()
               for table in ("technical_check_answers", "technical_check_revisions",
                             "technical_check_revision_conflicts",
                             "technical_check_adjudications",
                             "technical_check_remeasurements",
                             "technical_check_remeasurement_decisions")):
            return 409, {"error": "操作IDは使用済みです。"}
        prior_run = db.execute("SELECT status,basis_sha256,answer_sha256,"
                               "adjudication_sha256 FROM resolution_remeasurement_runs "
                               "WHERE request_id=?", (request_id,)).fetchone()
        if (prior_run is None or prior_run["status"] != "completed"
                or prior_run["basis_sha256"] != snapshot["basisSha256"]
                or prior_run["answer_sha256"] != answer["answer_sha256"]
                or prior_run["adjudication_sha256"] != adjudication["adjudicationSha256"]):
            return 409, {"error": "第3版Agent返答の保存版が一致しません。"}
        decision_id = "RMD-" + uuid4().hex[:12].upper()
        created = controller.now()
        saved = {"id": decision_id, "requestId": request_id,
                 "operationId": value["operationId"],
                 "reviewRequestId": snapshot["reviewRequestId"],
                 "basisSha256": snapshot["basisSha256"],
                 "draftSha256": snapshot["draftSha256"],
                 "followupRunId": snapshot["followupRunId"],
                 "decisionId": snapshot["decisionId"],
                 "remeasurementAnswerSha256": answer["answer_sha256"],
                 "adjudicationSha256": adjudication["adjudicationSha256"],
                 "decision": value["decision"], "reason": value["reason"],
                 "authenticatedSubject": actor["subject"],
                 "authenticatedIssuer": actor["issuer"],
                 "authenticatedVirtualUserId": actor["virtualUserId"],
                 "createdAtUtc": created}
        decision_sha = controller.digest(saved)
        db.execute("INSERT INTO technical_check_remeasurement_decisions VALUES"
                   "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (request_id, decision_id, value["operationId"],
                    snapshot["reviewRequestId"], snapshot["basisSha256"],
                    snapshot["draftSha256"], snapshot["followupRunId"],
                    snapshot["decisionId"], answer["answer_sha256"],
                    adjudication["adjudicationSha256"], value["decision"],
                    value["reason"], actor["subject"], actor["issuer"],
                    actor["virtualUserId"], created, decision_sha))
    return 201, {"remeasurementDecisionId": decision_id,
                 "decisionSha256": decision_sha, "decision": value["decision"],
                 "idempotent": False, "readyToReply": False}


def _verified_prior_decision_run(db: sqlite3.Connection, request_id: str,
                                 snapshot: dict, answer: sqlite3.Row,
                                 conflict: dict, decision: dict) -> bool:
    """Verify the v3 reply and its required Tool/submission events before use."""
    row = db.execute(
        "SELECT * FROM resolution_remeasurement_decision_runs WHERE request_id=?",
        (request_id,)).fetchone()
    if (row is None or row["status"] != "completed"
            or row["basis_sha256"] != snapshot["basisSha256"]
            or row["answer_sha256"] != answer["answer_sha256"]
            or row["adjudication_sha256"] != decision["adjudicationSha256"]
            or row["decision_sha256"] != decision["decisionSha256"]
            or row["model_id"] != controller.MODEL
            or row["model_digest"] != controller.DIGEST):
        return False
    try:
        remaining = json.loads(row["remaining_json"])
        reply = json.loads(row["reply_json"])
        checked, result = _remaining(snapshot, _answer_value(answer), remaining,
                                     conflict, decision)
        expected_reply = _reply(snapshot, _answer_value(answer), remaining,
                                revised=True, conflict=conflict,
                                remeasurement_decision=decision)
        events = [dict(e) for e in db.execute(
            "SELECT kind,tool_name,detail_json FROM resolution_remeasurement_decision_events "
            "WHERE run_id=? ORDER BY sequence", (row["id"],))]
        reads = {e["tool_name"] for e in events if e["kind"] == "tool_read"}
        required = {"read_saved_case", "read_hold_and_checklist",
                    "read_technical_answer", "read_human_adjudication",
                    "read_remeasurement_decision"}
        accepted = any(e["kind"] == "submission_attempt"
                       and e["tool_name"] == "submit_resolution"
                       and json.loads(e["detail_json"]).get("remainingCodes") == remaining
                       and json.loads(e["detail_json"]).get("result", {}).get("accepted") is True
                       for e in events)
        return bool(checked is not None and result["accepted"]
                    and reply == expected_reply and required <= reads
                    and accepted and any(e["kind"] == "reply_saved" for e in events))
    except (TypeError, ValueError, KeyError, AttributeError):
        return False


def record_technical_check_provenance(
        value: dict, actor: dict, request_id: str) -> tuple[int, dict]:
    """Bind a synthetic source version to the saved third observation.

    This checks local fixture bytes and prior stored metadata only. It cannot
    authenticate a real document, physical measurement, or real technician.
    """
    required = {"operationId", "reason", "reviewRequestId", "basisSha256",
                "decisionSha256", "sourceDocumentId", "sourceVersion",
                "sourceSha256", "measurementRecordId", "measurementAnswerSha256",
                "measurementOrigin", "measurementCollectedBy",
                "measurementRecordedAt", "measurementMethod"}
    if (set(value) != required
            or any(not isinstance(value[k], str) or not value[k] for k in required)
            or value["reason"] != value["reason"].strip()
            or not 10 <= len(value["reason"]) <= 400):
        return 422, {"error": "資料版・測定出所の全項目と10〜400字の理由を指定してください。"}
    try:
        UUID(value["operationId"])
    except ValueError:
        return 422, {"error": "操作IDはUUIDで指定してください。"}
    if (value["measurementOrigin"] != PROVENANCE_ORIGIN
            or value["measurementMethod"] != PROVENANCE_METHOD):
        return 422, {"error": "この試験では固定合成fixtureの測定方法だけを受け付けます。"}
    if any(not isinstance(actor.get(key), str) or not actor[key]
           for key in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "合成担当役を照合できません。"}
    try:
        snapshot = _snapshot(request_id)
        answer = _answer_row(request_id, snapshot)
        conflict = _pending_conflict(request_id, snapshot, answer)
        decision = _remeasurement_decision(request_id, snapshot, answer, conflict)
        expected = _provenance_expected(snapshot, answer, decision) if answer and decision else None
        existing_provenance = _source_provenance(request_id, snapshot, answer, decision)
    except KeyError:
        return 404, {"error": "案件がありません。"}
    except (ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        return 409, {"error": "合成資料・第3版測定記録・採否を照合できません。"}
    if (answer is None or answer["evidence_kind"] != REMEASUREMENT_EVIDENCE_KIND
            or decision is None or decision["decision"] != "accept_remeasurement"
            or expected is None):
        return 409, {"error": "採用済み第3版の測定記録がありません。"}
    if any(actor[key] != snapshot["holdActor"][key]
           for key in ("subject", "issuer", "virtualUserId")):
        return 403, {"error": "保留した合成担当役と出所登録者が一致しません。"}
    if any(value[key] != expected[key] for key in expected):
        return 409, {"error": "合成資料の原本版または第3版測定記録が一致しません。"}
    with LOCK, _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current_snapshot = _snapshot(request_id)
        current_answer = _answer_row(request_id, current_snapshot)
        current_conflict = _pending_conflict(request_id, current_snapshot, current_answer)
        current_decision = _remeasurement_decision(
            request_id, current_snapshot, current_answer, current_conflict)
        current_expected = (_provenance_expected(current_snapshot, current_answer,
                                                 current_decision)
                            if current_answer and current_decision else None)
        if current_expected != expected:
            return 409, {"error": "保存直前に資料版・測定記録・採否が変わりました。"}
        if not _verified_prior_decision_run(db, request_id, snapshot, answer,
                                            conflict, decision):
            return 409, {"error": "採否後Agent返答の保存版が一致しません。"}
        existing = db.execute("SELECT * FROM technical_check_provenance WHERE request_id=?",
                              (request_id,)).fetchone()
        if existing is not None:
            if (existing_provenance is not None
                    and existing["operation_id"] == value["operationId"]
                    and existing["reason"] == value["reason"]
                    and all(existing["authenticated_" + key] == actor[actor_key]
                            for key, actor_key in (("subject", "subject"),
                                                   ("issuer", "issuer"),
                                                   ("virtual_user_id", "virtualUserId")))):
                return 200, {"provenanceId": existing["id"],
                             "provenanceSha256": existing["provenance_sha256"],
                             "syntheticFixtureMatched": True,
                             "physicalMeasurementVerified": False,
                             "idempotent": True, "readyToReply": False}
            return 409, {"error": "この案件の資料・測定出所は保存済みです。"}
        if any(db.execute(f"SELECT 1 FROM {table} WHERE operation_id=?",
                          (value["operationId"],)).fetchone()
               for table in ("technical_check_answers", "technical_check_revisions",
                             "technical_check_revision_conflicts",
                             "technical_check_adjudications",
                             "technical_check_remeasurements",
                             "technical_check_remeasurement_decisions")):
            return 409, {"error": "操作IDは使用済みです。"}
        created = controller.now()
        provenance_id = "PRV-" + uuid4().hex[:12].upper()
        saved = {"id": provenance_id, "requestId": request_id,
                 "operationId": value["operationId"], **expected,
                 "reason": value["reason"],
                 "authenticatedSubject": actor["subject"],
                 "authenticatedIssuer": actor["issuer"],
                 "authenticatedVirtualUserId": actor["virtualUserId"],
                 "createdAtUtc": created}
        provenance_sha = controller.digest(saved)
        db.execute("INSERT INTO technical_check_provenance VALUES"
                   "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (request_id, provenance_id, value["operationId"],
                    expected["reviewRequestId"], expected["basisSha256"],
                    expected["decisionSha256"],
                    expected["sourceDocumentId"], expected["sourceVersion"],
                    expected["sourceSha256"], expected["measurementRecordId"],
                    expected["measurementAnswerSha256"], expected["measurementOrigin"],
                    expected["measurementCollectedBy"], expected["measurementRecordedAt"],
                    expected["measurementMethod"], value["reason"], actor["subject"],
                    actor["issuer"], actor["virtualUserId"], created, provenance_sha))
    return 201, {"provenanceId": provenance_id,
                 "provenanceSha256": provenance_sha,
                 "syntheticFixtureMatched": True,
                 "physicalMeasurementVerified": False,
                 "idempotent": False, "readyToReply": False}


def _event(run_id: str, kind: str, tool_name: str | None, detail: dict) -> None:
    table = ("resolution_provenance_events"
             if run_id.startswith("resolution-provenance-run-") else
             "resolution_remeasurement_decision_events"
             if run_id.startswith("resolution-remeasurement-decision-run-") else
             "resolution_remeasurement_events" if run_id.startswith("resolution-remeasurement-run-")
             else "resolution_revision_events" if run_id.startswith("resolution-revision-run-")
             else "resolution_events")
    with LOCK, _connect() as db:
        db.execute(f"INSERT INTO {table}(run_id,kind,tool_name,detail_json,created_at) "
                   "VALUES(?,?,?,?,?)", (run_id, kind, tool_name,
                                       controller.canonical(detail), controller.now()))


def _remaining(snapshot: dict, answer: dict, submitted: object,
               conflict: dict | None = None,
               remeasurement_decision: dict | None = None) -> tuple[list[str] | None, dict]:
    codes = [item["code"] for item in snapshot["checks"]]
    adjudication = conflict.get("adjudication") if conflict else None
    if remeasurement_decision is not None:
        resolved = remeasurement_decision["decision"] == "accept_remeasurement"
        expected = set(codes) - {CHECK_CODE} if resolved else set(codes)
        provided = set(submitted) if isinstance(submitted, list) and all(
            isinstance(code, str) for code in submitted) else set()
        if (not isinstance(submitted, list) or len(submitted) != len(provided)
                or provided != expected):
            return None, {"accepted": False, "reason": "remeasurement_decision_checks_mismatch",
                          "missingChecks": sorted(expected - provided),
                          "unexpectedChecks": sorted(provided - expected)}
        return submitted, {"accepted": True, "readyToReply": False,
                           "verifiedPhysicalFit": False,
                           "syntheticDistanceCheckResolved": resolved,
                           "syntheticRemeasurementDecision": remeasurement_decision["decision"],
                           "humanAdjudicationPending": False,
                           "syntheticAnswerCode": answer["code"]}
    if adjudication and adjudication["decision"] == "request_remeasurement":
        provided = set(submitted) if isinstance(submitted, list) and all(
            isinstance(code, str) for code in submitted) else set()
        if (not isinstance(submitted, list) or len(submitted) != len(provided)
                or provided != set(codes)):
            return None, {"accepted": False, "reason": "remeasurement_keeps_all_checks",
                          "missingChecks": sorted(set(codes) - provided),
                          "unexpectedChecks": sorted(provided - set(codes))}
        return submitted, {"accepted": True, "readyToReply": False,
                           "verifiedPhysicalFit": False,
                           "syntheticDistanceCheckResolved": False,
                           "humanAdjudicationPending": False,
                           "syntheticAdjudicationDecision": "request_remeasurement",
                           "syntheticAnswerCode": answer["code"]}
    if conflict is not None and adjudication is None:
        provided = set(submitted) if isinstance(submitted, list) and all(
            isinstance(code, str) for code in submitted) else set()
        if (not isinstance(submitted, list)
                or len(submitted) != len(provided)
                or provided != set(codes)):
            return None, {"accepted": False, "reason": "conflict_requires_human_adjudication",
                          "missingChecks": sorted(set(codes) - provided),
                          "unexpectedChecks": sorted(provided - set(codes))}
        return submitted, {"accepted": True, "readyToReply": False,
                           "verifiedPhysicalFit": False,
                           "syntheticDistanceCheckResolved": False,
                           "humanAdjudicationPending": True,
                           "syntheticAnswerCode": answer["code"]}
    if answer["evidenceKind"] in {MEASURED_EVIDENCE_KIND,
                                  VOLTAGE_MEASURED_EVIDENCE_KIND}:
        expected = set(codes) - {CHECK_CODE}
        provided = set(submitted) if isinstance(submitted, list) and all(
            isinstance(code, str) for code in submitted) else set()
        if (not isinstance(submitted, list)
                or any(not isinstance(code, str) for code in submitted)
                or len(submitted) != len(provided)
                or provided != expected):
            return None, {"accepted": False, "reason": "synthetic_fixture_remaining_checks_mismatch",
                          "missingChecks": sorted(expected - provided),
                          "unexpectedChecks": sorted(provided - expected)}
        return submitted, {"accepted": True, "readyToReply": False,
                           "verifiedPhysicalFit": False,
                           "syntheticDistanceCheckResolved": True,
                           "syntheticAnswerCode": answer["code"]}
    if answer["evidenceKind"] in {ABNORMAL_EVIDENCE_KIND,
                                  VOLTAGE_ABNORMAL_EVIDENCE_KIND,
                                  MISSING_SIGNAL_EVIDENCE_KIND}:
        provided = set(submitted) if isinstance(submitted, list) and all(
            isinstance(code, str) for code in submitted) else set()
        if (not isinstance(submitted, list)
                or len(submitted) != len(provided)
                or provided != set(codes)):
            reason = ("abnormal_fixture_all_checks_required"
                      if answer["evidenceKind"] in {ABNORMAL_EVIDENCE_KIND,
                                                     VOLTAGE_ABNORMAL_EVIDENCE_KIND}
                      else "missing_signal_all_checks_required")
            return None, {"accepted": False, "reason": reason,
                          "missingChecks": sorted(set(codes) - provided),
                          "unexpectedChecks": sorted(provided - set(codes))}
        return submitted, {"accepted": True, "readyToReply": False,
                           "verifiedPhysicalFit": False,
                           "syntheticDistanceCheckResolved": False,
                           "syntheticAnswerCode": answer["code"]}
    if (not isinstance(submitted, list) or any(not isinstance(c, str) for c in submitted)
            or len(submitted) != len(set(submitted))
            or set(submitted) != set(codes)):
        return None, {"accepted": False, "reason": "all_unverified_checks_required",
                      "missingChecks": sorted(set(codes) - set(submitted)) if isinstance(submitted, list) else codes}
    # This partial observation contains no measured signal quality or physical
    # confirmation; every original check remains open.
    return submitted, {"accepted": True, "readyToReply": False,
                       "verifiedPhysicalFit": False,
                       "syntheticAnswerCode": answer["code"]}


def _reply(snapshot: dict, answer: dict, remaining: list[str],
           *, revised: bool = False, conflict: dict | None = None,
           legacy_conflict_text: bool = False,
           remeasurement_decision: dict | None = None,
           provenance: dict | None = None) -> dict:
    labels = {item["code"]: item["description"] for item in snapshot["checks"]}
    remaining_items = [{"code": code, "description": labels[code],
                        "state": "human_verification_pending"} for code in remaining]
    adjudication = conflict.get("adjudication") if conflict else None
    if provenance is not None:
        reply = _reply(snapshot, answer, remaining, revised=revised,
                       conflict=conflict,
                       remeasurement_decision=remeasurement_decision)
        reply["text"] += (
            f"合成接続資料{provenance['sourceDocumentId']}第{provenance['sourceVersion']}版"
            f"と、合成再測定記録{provenance['measurementRecordId']}の保存済みSHA・担当役・時刻・"
            "固定手順を照合しました。これは固定fixture間の整合性であり、"
            "実資料の真正性・現物測定・実担当者の身元は確認していません。")
        reply["sourceProvenanceSha256"] = provenance["provenanceSha256"]
        reply["syntheticFixtureMatched"] = True
        reply["physicalMeasurementVerified"] = False
        return reply
    if remeasurement_decision is not None:
        resolved = remeasurement_decision["decision"] == "accept_remeasurement"
        action = "合成試験値として採用" if resolved else "合成試験値として不採用"
        consequence = ("合成試験上の距離・信号確認項目だけを解消し、残る4項目を人の確認待ちにしました。"
                       if resolved else "距離・信号確認を含む全5項目を人の確認待ちにしました。")
        text = (f"案件{snapshot['requestId']}では、旧裁定で第2版値「{conflict['winningFinding']}」と"
                f"競合監査値「{conflict['finding']}」を採用せず、第三の合成再測定値"
                f"「{answer['finding']}」を受けました。合成技術担当役が理由"
                f"「{remeasurement_decision['reason']}」を添えてこの第3版を{action}しました。"
                + consequence +
                "現物の測定や接続適合は承認していません。元の技術保留と未承認の案を維持し、"
                "顧客へ返答、見積発行、受注はしません。")
        return {"state": "pending_human_verification", "text": text,
                "remainingChecks": remaining_items, "readyToReply": False,
                "verifiedPhysicalFit": False, "customerSent": False,
                "quoteIssued": False, "orderRegistered": False,
                "syntheticDistanceCheckResolved": resolved,
                "humanAdjudicationPending": False,
                "syntheticAdjudicationDecision": adjudication["decision"],
                "adjudicationSha256": adjudication["adjudicationSha256"],
                "remeasurementRecorded": True,
                "syntheticRemeasurementDecision": remeasurement_decision["decision"],
                "remeasurementDecisionSha256": remeasurement_decision["decisionSha256"],
                "classification": "local_real_model_synthetic_partial_answer"}
    if adjudication is not None:
        if adjudication["decision"] == "accept_current":
            selected = "現行の合成訂正値だけを採用"
            consequence = ("合成試験上の距離・信号確認項目を解消しました。"
                           if answer["evidenceKind"] == MEASURED_EVIDENCE_KIND else
                           "値が名目4–20mAの範囲外のため、距離・信号確認を残しました。")
            resolved = answer["evidenceKind"] == MEASURED_EVIDENCE_KIND
        elif answer["evidenceKind"] == REMEASUREMENT_EVIDENCE_KIND:
            selected = "両値を採用せず再測定を依頼"
            consequence = (f"その後、第三の合成値「{answer['finding']}」を受け直しました。"
                           "この値も現物の実測・適合承認ではないため、"
                           "距離・信号確認を含む全項目を人の確認待ちにしました。")
            resolved = False
        else:
            selected = "両値を採用せず再測定を依頼"
            consequence = "距離・信号確認を含む全項目を人の確認待ちにしました。"
            resolved = False
        original_value = (
            f"不採用の第2版値「{conflict['winningFinding']}」と競合監査値「{conflict['finding']}」"
            if answer["evidenceKind"] == REMEASUREMENT_EVIDENCE_KIND else
            f"現行値「{answer['finding']}」と競合監査値「{conflict['finding']}」")
        text = (f"案件{snapshot['requestId']}では、合成担当役が競合した二値を確認し、"
                f"理由「{adjudication['reason']}」を添えて{selected}しました。"
                f"{original_value}は"
                "どちらも合成試験入力です。" + consequence +
                "現物の測定や適合は承認していません。元の技術保留と未承認の案を維持し、"
                "顧客へ返答、見積発行、受注はしません。")
        reply = {"state": "pending_human_verification", "text": text,
                 "remainingChecks": remaining_items, "readyToReply": False,
                 "verifiedPhysicalFit": False, "customerSent": False,
                 "quoteIssued": False, "orderRegistered": False,
                 "syntheticDistanceCheckResolved": resolved,
                 "humanAdjudicationPending": False,
                 "syntheticAdjudicationDecision": adjudication["decision"],
                 "adjudicationSha256": adjudication["adjudicationSha256"],
                 "classification": "local_real_model_synthetic_partial_answer"}
        if answer["evidenceKind"] == REMEASUREMENT_EVIDENCE_KIND:
            reply["remeasurementRecorded"] = True
        return reply
    if conflict is not None:
        losing_label = ("保存されなかった別セッションの訂正値"
                        if legacy_conflict_text else
                        "現行版には採用せず競合監査へ保存した別セッションの訂正値")
        text = (f"案件{snapshot['requestId']}では、合成担当役の訂正値"
                f"「{answer['finding']}」と、{losing_label}"
                f"「{conflict['finding']}」が食い違いました。"
                "どちらが正しいかは未裁定です。距離・信号確認を含む全項目を人の確認待ちに戻しました。"
                "元の技術保留と未承認の案を維持し、顧客へ返答、見積発行、受注はしません。")
        return {"state": "pending_human_verification", "text": text,
                "remainingChecks": remaining_items, "readyToReply": False,
                "verifiedPhysicalFit": False, "customerSent": False,
                "quoteIssued": False, "orderRegistered": False,
                "syntheticDistanceCheckResolved": False,
                "humanAdjudicationPending": True,
                "classification": "local_real_model_synthetic_partial_answer"}
    if answer["evidenceKind"] in {MEASURED_EVIDENCE_KIND,
                                  VOLTAGE_MEASURED_EVIDENCE_KIND}:
        text = (f"案件{snapshot['requestId']}では合成技術担当役が、"
                f"「{answer['finding']}」と回答しました。"
                + ("欠測時の旧返答は訂正前の履歴であり、この測定入力から未送信案を作り直しました。"
                   if revised else "") +
                "合成試験上の距離・信号確認項目だけを解消しました。"
                "この値から現物の接続適合や信号品質は承認できません。"
                "元の技術保留と未承認の案は維持し、顧客へ返答せず、"
                "残る確認事項と営業担当の正式価格・出荷可否を待ってください。")
        return {"state": "pending_human_verification", "text": text,
                "remainingChecks": remaining_items, "readyToReply": False,
                "verifiedPhysicalFit": False, "customerSent": False,
                "quoteIssued": False, "orderRegistered": False,
                "syntheticDistanceCheckResolved": True,
                "classification": "local_real_model_synthetic_partial_answer"}
    if answer["evidenceKind"] == VOLTAGE_ABNORMAL_EVIDENCE_KIND:
        text = (f"案件{snapshot['requestId']}では合成技術担当役が、"
                f"「{answer['finding']}」と回答しました。"
                "5.2Vは0–5V盤の名目範囲から外れています。"
                "距離・信号確認を含む全項目を残し、原因と現物測定を実担当者へ依頼してください。"
                "元の技術保留と未承認の案を維持し、見積を発行せず顧客へ送信しません。"
                "この合成値から現物の故障や変換器適合は判断できません。")
        return {"state": "pending_human_verification", "text": text,
                "remainingChecks": remaining_items, "readyToReply": False,
                "verifiedPhysicalFit": False, "customerSent": False,
                "quoteIssued": False, "orderRegistered": False,
                "syntheticDistanceCheckResolved": False,
                "classification": "local_real_model_synthetic_partial_answer"}
    if answer["evidenceKind"] == ABNORMAL_EVIDENCE_KIND:
        text = (f"案件{snapshot['requestId']}では合成技術担当役が、"
                f"「{answer['finding']}」と回答しました。"
                "合成値は4–20mAの名目範囲から外れています。"
                "距離・信号確認を含む全項目を残し、原因と現物の測定を実担当者へ依頼してください。"
                "元の技術保留と未承認の案を維持し、見積を発行せず顧客へ送信しません。"
                "この合成値から現物の故障や接続適合は判断できません。")
        return {"state": "pending_human_verification", "text": text,
                "remainingChecks": remaining_items, "readyToReply": False,
                "verifiedPhysicalFit": False, "customerSent": False,
                "quoteIssued": False, "orderRegistered": False,
                "syntheticDistanceCheckResolved": False,
                "classification": "local_real_model_synthetic_partial_answer"}
    if answer["evidenceKind"] == MISSING_SIGNAL_EVIDENCE_KIND:
        text = (f"案件{snapshot['requestId']}では合成技術担当役が、"
                f"「{answer['finding']}」と回答しました。"
                "合成配線長の記録はありますが、盤端信号値が欠測しています。"
                "距離・信号確認を含む全項目を残し、信号測定と敷設経路の現物確認を実担当者へ依頼してください。"
                "元の技術保留と未承認の案を維持し、見積を発行せず顧客へ送信しません。"
                "信号値を推測して現物の接続適合を判断できません。")
        return {"state": "pending_human_verification", "text": text,
                "remainingChecks": remaining_items, "readyToReply": False,
                "verifiedPhysicalFit": False, "customerSent": False,
                "quoteIssued": False, "orderRegistered": False,
                "syntheticDistanceCheckResolved": False,
                "classification": "local_real_model_synthetic_partial_answer"}
    text = (f"案件{snapshot['requestId']}では合成技術担当役が、"
            f"「{answer['finding']}」と回答しました。"
            f"計画配線{snapshot['input']['plannedDistanceM']}mの現物信号品質は未確認で、"
            "確認事項は残っています。"
            "元の案は未承認のままです。顧客へ返答せず、現物の確認結果と営業担当の"
            "正式価格・出荷可否を待ってください。")
    return {"state": "pending_human_verification", "text": text,
            "remainingChecks": remaining_items, "readyToReply": False,
            "verifiedPhysicalFit": False, "customerSent": False,
            "quoteIssued": False, "orderRegistered": False,
            "classification": "local_real_model_synthetic_partial_answer"}


async def _agent_work(run_id: str, snapshot: dict, answer: dict, conflict: dict | None,
                      base_url: str,
                      remeasurement_decision: dict | None = None,
                      provenance: dict | None = None) -> tuple[list[str], str]:
    from agent_framework import Agent
    from agent_framework.openai import OpenAIChatCompletionClient
    from openai import AsyncOpenAI

    reads: set[str] = set()
    accepted: list[str] | None = None
    basis = snapshot["basisSha256"]
    answer_sha = controller.digest(answer)
    previous_answers = technical_check_history(snapshot["requestId"])
    conflict_sha = conflict["conflictSha256"] if conflict else None
    adjudication = conflict.get("adjudication") if conflict else None
    adjudication_sha = adjudication["adjudicationSha256"] if adjudication else None
    remeasurement_decision_sha = (remeasurement_decision["decisionSha256"]
                                  if remeasurement_decision else None)
    provenance_sha = provenance["provenanceSha256"] if provenance else None

    def current() -> None:
        current_answer = _answer_row(snapshot["requestId"], snapshot)
        current_conflict = _pending_conflict(snapshot["requestId"], snapshot, current_answer)
        current_decision = _remeasurement_decision(
            snapshot["requestId"], snapshot, current_answer, current_conflict)
        current_provenance = _source_provenance(
            snapshot["requestId"], snapshot, current_answer, current_decision)
        if (_snapshot(snapshot["requestId"])["basisSha256"] != basis
                or current_answer is None
                or controller.digest(_answer_value(current_answer)) != answer_sha
                or (current_conflict["conflictSha256"] if current_conflict else None) != conflict_sha
                or (current_conflict["adjudication"]["adjudicationSha256"]
                    if current_conflict and current_conflict["adjudication"] else None)
                   != adjudication_sha
                or (current_decision["decisionSha256"] if current_decision else None)
                   != remeasurement_decision_sha
                or (current_provenance["provenanceSha256"] if current_provenance else None)
                   != provenance_sha):
            raise RuntimeError("case_or_answer_changed")

    def read_saved_case() -> str:
        """Read the saved synthetic request and unapproved draft."""
        current()
        reads.add("case")
        _event(run_id, "tool_read", "read_saved_case",
               {"requestId": snapshot["requestId"],
                "draftSha256": snapshot["draftSha256"]})
        return controller.canonical({"requestId": snapshot["requestId"],
                                     "input": snapshot["input"],
                                     "unapprovedDraft": snapshot["draft"]})

    def read_hold_and_checklist() -> str:
        """Read the technical HOLD and the prior Agent's open checks."""
        current()
        reads.add("hold")
        _event(run_id, "tool_read", "read_hold_and_checklist",
               {"decisionId": snapshot["decisionId"],
                "followupRunId": snapshot["followupRunId"],
                "checkCodes": [c["code"] for c in snapshot["checks"]]})
        return controller.canonical({"technicalHoldReason": snapshot["holdReason"],
                                     "nextChecks": snapshot["checks"],
                                     "physicalFitApproved": False})

    def read_technical_answer() -> str:
        """Read the authenticated synthetic role's partial observation."""
        current()
        reads.add("answer")
        voltage_source = None
        if answer["evidenceKind"] in {VOLTAGE_MEASURED_EVIDENCE_KIND,
                                      VOLTAGE_ABNORMAL_EVIDENCE_KIND}:
            manifest = controller.source_manifest()
            if controller.digest(manifest) != snapshot["sourceManifestSha256"]:
                raise RuntimeError("connection_source_manifest_changed")
            connection = manifest["connection"]
            voltage_source = {"sourceDocumentId": connection["documentId"],
                              "sourceVersion": connection["version"],
                              "sourceDocumentSha256": connection["documentSha256"],
                              "sourceManifestSha256": snapshot["sourceManifestSha256"],
                              "measurementUnit": "V", "physicalMeasurementVerified": False}
        _event(run_id, "tool_read", "read_technical_answer",
               {"technicalCheckId": answer["id"],
                "answerSha256": answer_sha,
                "priorAnswerSha256": previous_answers[-1]["answerSha256"]
                if previous_answers else None,
                "evidenceKind": answer["evidenceKind"],
                "sourceDocumentSha256": (voltage_source["sourceDocumentSha256"]
                                         if voltage_source else None),
                "conflictSha256": conflict_sha})
        return controller.canonical({"code": answer["code"],
                                     "finding": answer["finding"],
                                     "evidenceKind": answer["evidenceKind"],
                                     "revision": len(previous_answers) + 1,
                                     "priorAnswer": previous_answers[-1]
                                     if previous_answers else None,
                                     "competingCorrection": conflict,
                                     "fixtureSource": voltage_source,
                                     "humanAdjudicationPending": conflict is not None and adjudication is None,
                                     "verifiedPhysicalFit": False})

    def read_human_adjudication() -> str:
        """Read the authenticated synthetic role's bounded selection and reason."""
        current()
        if adjudication is None:
            raise RuntimeError("adjudication_not_recorded")
        reads.add("adjudication")
        _event(run_id, "tool_read", "read_human_adjudication",
               {"adjudicationSha256": adjudication_sha,
                "decision": adjudication["decision"],
                "conflictSha256": conflict_sha})
        return controller.canonical({"decision": adjudication["decision"],
                                     "reason": adjudication["reason"],
                                     "adjudicationSha256": adjudication_sha,
                                     "syntheticRoleOnly": True,
                                     "physicalFitApproved": False})

    def read_remeasurement_decision() -> str:
        """Read the synthetic technical role's choice on the third reading."""
        current()
        if remeasurement_decision is None:
            raise RuntimeError("remeasurement_decision_not_recorded")
        reads.add("remeasurement_decision")
        _event(run_id, "tool_read", "read_remeasurement_decision",
               {"decisionSha256": remeasurement_decision_sha,
                "decision": remeasurement_decision["decision"],
                "remeasurementAnswerSha256": answer_sha})
        return controller.canonical({"decision": remeasurement_decision["decision"],
                                     "reason": remeasurement_decision["reason"],
                                     "decisionSha256": remeasurement_decision_sha,
                                     "syntheticRoleOnly": True,
                                     "physicalFitApproved": False})

    def read_source_provenance() -> str:
        """Read the saved version-bound synthetic source and observation metadata."""
        current()
        if provenance is None:
            raise RuntimeError("source_provenance_not_recorded")
        reads.add("provenance")
        _event(run_id, "tool_read", "read_source_provenance",
               {"provenanceSha256": provenance_sha,
                "sourceDocumentId": provenance["sourceDocumentId"],
                "sourceVersion": provenance["sourceVersion"],
                "sourceSha256": provenance["sourceSha256"],
                "measurementRecordId": provenance["measurementRecordId"],
                "measurementAnswerSha256": provenance["measurementAnswerSha256"],
                "measurementCollectedBy": provenance["measurementCollectedBy"],
                "measurementRecordedAt": provenance["measurementRecordedAt"],
                "measurementMethod": provenance["measurementMethod"]})
        return controller.canonical({
            "sourceDocumentId": provenance["sourceDocumentId"],
            "sourceVersion": provenance["sourceVersion"],
            "sourceSha256": provenance["sourceSha256"],
            "measurementRecordId": provenance["measurementRecordId"],
            "measurementAnswerSha256": provenance["measurementAnswerSha256"],
            "measurementCollectedBy": provenance["measurementCollectedBy"],
            "measurementRecordedAt": provenance["measurementRecordedAt"],
            "measurementOrigin": provenance["measurementOrigin"],
            "measurementMethod": provenance["measurementMethod"],
            "reason": provenance["reason"],
            "syntheticFixtureMatched": True,
            "physicalMeasurementVerified": False})

    def submit_resolution(remaining_codes_json: str) -> str:
        """Submit a JSON STRING array of code strings only, never objects or descriptions.

        Example: ["panel_wiring","device_capacity","distance_signal",
                  "formal_price","ship_feasibility"]
        """
        nonlocal accepted
        current()
        try:
            parsed = json.loads(remaining_codes_json)
        except (TypeError, ValueError):
            parsed = None
        required_reads = {"case", "hold", "answer"} | (
            {"adjudication"} if adjudication else set()) | (
            {"remeasurement_decision"} if remeasurement_decision else set()) | (
            {"provenance"} if provenance else set())
        if reads != required_reads:
            result = {"accepted": False,
                      "missingTools": sorted(required_reads - reads)}
        else:
            checked, result = _remaining(snapshot, answer, parsed, conflict,
                                         remeasurement_decision)
            if accepted is not None and checked is not None:
                result = {"accepted": set(checked) == set(accepted),
                          "alreadyAccepted": set(checked) == set(accepted)}
                if not result["accepted"]:
                    result["reason"] = "accepted_resolution_immutable"
            elif checked is not None:
                accepted = checked
        _event(run_id, "submission_attempt", "submit_resolution",
               {"remainingCodes": parsed if isinstance(parsed, list) else None,
                "result": result})
        return controller.canonical(result)

    async_client = AsyncOpenAI(
        api_key="local-ollama-dummy-key", base_url=base_url.rstrip("/") + "/v1",
        max_retries=0, timeout=120, default_headers={"x-playground-run-id": run_id})
    client = OpenAIChatCompletionClient(
        model=controller.MODEL, async_client=async_client,
        function_invocation_configuration={"allow_concurrent_invocation": False,
                                           "max_iterations": 10,
                                           "max_function_calls": 12,
                                           "max_duration_seconds": 250})
    if remeasurement_decision is not None:
        if remeasurement_decision["decision"] == "accept_remeasurement":
            answer_instruction = (
                "旧二値は不採用。第三の合成再測定値4.2mA/19.8mAを合成担当役が理由付きで試験上採用した。"
                "合成試験上のdistance_signalだけ除き、残る4コードを提出する。"
                'submit_resolutionにはJSON配列文字列["panel_wiring","device_capacity",'
                '"formal_price","ship_feasibility"]を渡す。'
                "descriptionやstatus付きのオブジェクトを渡さない。"
                "現物適合や実測の承認とは扱わない。")
        else:
            answer_instruction = (
                "旧二値に続いて第三の合成再測定値4.2mA/19.8mAも合成担当役が理由付きで不採用にした。"
                "distance_signalを含む全5コードを提出する。"
                'submit_resolutionにはJSON配列文字列["panel_wiring","device_capacity",'
                '"distance_signal","formal_price","ship_feasibility"]を渡す。'
                "descriptionやstatus付きのオブジェクトを渡さない。"
                "現物適合や実測の承認とは扱わない。")
    elif adjudication is not None:
        if adjudication["decision"] == "request_remeasurement":
            answer_instruction = (
                "合成担当役は二値とも採用せず再測定を依頼した。"
                + ("第三の合成値4.2mA/19.8mAが保存された。これも現物の実測・適合承認ではない。"
                   "submit_resolutionにはJSON配列文字列"
                   '["panel_wiring","device_capacity","distance_signal",'
                   '"formal_price","ship_feasibility"]を渡す。'
                   "descriptionやstatus付きのオブジェクトを渡さない。"
                   if answer["evidenceKind"] == REMEASUREMENT_EVIDENCE_KIND else "")
                + "distance_signalを含む全コードを提出し、人の実測待ちを維持する。")
        elif answer["evidenceKind"] == MEASURED_EVIDENCE_KIND:
            answer_instruction = (
                "合成担当役は現行の4mA/20mAを合成試験値として採用した。"
                "合成試験上のdistance_signalのみ除き、残る全コードを提出する。"
                "現物適合や実測の承認とは扱わない。")
        else:
            answer_instruction = (
                "合成担当役は現行の3mA/21mAを合成試験値として採用した。"
                "名目範囲外なのでdistance_signalを含む全コードを提出する。"
                "現物適合や実測の承認とは扱わない。")
    elif conflict is not None:
        answer_instruction = (
            "二つの認証済み合成訂正セッションで値が食い違い、後の値は監査記録だけに残った。"
            "勝者の4mA/20mAまたは3mA/21mAを正解と決めない。"
            "distance_signalを含むnextChecksの全コードを提出する。"
            "人がどちらを採用するか決めるまで距離項目を解消しない。"
            "元の技術保留を解除しない。")
    elif answer["evidenceKind"] == VOLTAGE_MEASURED_EVIDENCE_KIND:
        answer_instruction = (
            "担当役が保存した0.5V/4.5Vは0–5V盤を模した固定合成値であり、"
            "現物の実測・変換器適合・容量確認ではない。"
            "元の欠測回答からの訂正と接続資料版をToolで確認する。"
            "合成試験上のdistance_signalだけを除き、converter_fitを含む残る5コードを提出する。"
            'submit_resolutionにはJSON配列文字列["panel_wiring","device_capacity",'
            '"converter_fit","formal_price","ship_feasibility"]を渡す。'
            "descriptionやstatus付きのオブジェクトを渡さない。元の技術保留を解除しない。")
    elif answer["evidenceKind"] == VOLTAGE_ABNORMAL_EVIDENCE_KIND:
        answer_instruction = (
            "担当役が保存した0.2V/5.2Vは0–5V盤を模した固定合成値で、"
            "5.2Vは名目範囲外。現物の実測・故障・変換器適合ではない。"
            "元の欠測回答からの訂正と接続資料版をToolで確認する。"
            "distance_signalを含む全6コードを提出する。"
            'submit_resolutionにはJSON配列文字列["panel_wiring","device_capacity",'
            '"distance_signal","converter_fit","formal_price","ship_feasibility"]を渡す。'
            "descriptionやstatus付きのオブジェクトを渡さない。技術保留を解除しない。")
    elif answer["evidenceKind"] == MEASURED_EVIDENCE_KIND:
        answer_instruction = (
            "担当役は合成測定fixtureを記録した。これは現物の実測・接続適合承認ではない。"
            + ("前の欠測回答に基づく未送信返答は訂正前の履歴として失効する。"
               if previous_answers else "") +
            "合成試験上のdistance_signalだけをnextChecksから除き、"
            "残る全コードを提出する。元の技術保留を解除しない。")
    elif answer["evidenceKind"] == ABNORMAL_EVIDENCE_KIND:
        answer_instruction = (
            "担当役は盤端模擬信号3mA/21mAという4–20mAの名目範囲外の"
            "合成試験値を記録した。現物の実測・故障・接続適合の判断ではない。"
            "distance_signalを含むnextChecksの全コードを提出する。"
            "submit_resolutionにはJSON配列文字列"
            "[\"panel_wiring\",\"device_capacity\",\"distance_signal\","
            "\"formal_price\",\"ship_feasibility\"]を渡す。"
            "descriptionやstatus付きのオブジェクトを渡さない。"
            "原因と現物測定は保存返答で人へ確認依頼する。元の技術保留を解除しない。")
    elif answer["evidenceKind"] == MISSING_SIGNAL_EVIDENCE_KIND:
        answer_instruction = (
            "担当役は合成配線長だけを記録し、盤端模擬信号値は未取得。"
            "現物の実測・信号品質・接続適合の判断ではない。"
            "distance_signalを含むnextChecksの全コードを提出する。"
            "submit_resolutionにはJSON配列文字列"
            "[\"panel_wiring\",\"device_capacity\",\"distance_signal\","
            "\"formal_price\",\"ship_feasibility\"]を渡す。"
            "descriptionやstatus付きのオブジェクトを渡さない。"
            "欠測した信号値と現物経路は保存返答で人へ確認依頼する。元の技術保留を解除しない。")
    else:
        answer_instruction = (
            f"担当役は計画配線{snapshot['input']['plannedDistanceM']}mの敷設経路・実測値が未提示と記録しただけ。"
            "合成観測は現物確認や信号品質の実測ではない。"
            "前のToolにあるnextChecksの全コードを提出する。")
    agent = Agent(client=client, name="TechnicalAnswerReadback",
                  id="TechnicalAnswerReadback",
                  instructions=(
                      "合成TS-40案件の保留後、合成技術担当役の部分回答を再読して不足を整理する。"
                      "read_saved_case、read_hold_and_checklist、read_technical_answerを"
                      "必ずToolで読む。"
                      + ("裁定後の案件ではread_human_adjudicationを必ずToolで読み、"
                         "その採否と理由を返答に反映する。" if adjudication else "")
                      + ("第3版の採否ではread_remeasurement_decisionを必ずToolで読み、"
                         "その判断と理由を返答に反映する。" if remeasurement_decision else "")
                      + ("資料と測定記録の出所登録後はread_source_provenanceを必ずToolで読み、"
                         "固定合成fixtureの整合性だけを扱う。実資料・実測の真正性は未確認。"
                         if provenance else "")
                      + "全Toolを読んだ後、submit_resolutionへ未解決コードをJSON配列文字列で提出。"
                      + answer_instruction +
                      "担当保留を解除せず、顧客返答、正式見積、受注をしない。"
                  ),
                  tools=[read_saved_case, read_hold_and_checklist,
                         read_technical_answer, read_human_adjudication,
                         read_remeasurement_decision, read_source_provenance,
                         submit_resolution] if provenance else
                        [read_saved_case, read_hold_and_checklist,
                         read_technical_answer, read_human_adjudication,
                         read_remeasurement_decision, submit_resolution]
                        if remeasurement_decision else
                        [read_saved_case, read_hold_and_checklist,
                         read_technical_answer, read_human_adjudication,
                         submit_resolution] if adjudication else
                        [read_saved_case, read_hold_and_checklist,
                         read_technical_answer, submit_resolution])
    _event(run_id, "agent_started", None,
           {"modelId": controller.MODEL, "modelDigest": controller.DIGEST,
            "classification": "new_local_real_model_run"})
    response = await asyncio.wait_for(agent.run(
        "この案件の合成担当役の部分回答を読み、返答前に残る確認項目を提出してください。"
        "案件ID=" + snapshot["requestId"]), timeout=260)
    if accepted is None:
        raise RuntimeError("no_accepted_resolution")
    return accepted, (response.text or "")[:6000]


def _run_worker(run_id: str, snapshot: dict, answer: dict, conflict: dict | None,
                base_url: str, remeasurement_decision: dict | None = None,
                provenance: dict | None = None) -> None:
    runs_table = ("resolution_provenance_runs"
                  if run_id.startswith("resolution-provenance-run-") else
                  "resolution_remeasurement_decision_runs"
                  if run_id.startswith("resolution-remeasurement-decision-run-") else
                  "resolution_remeasurement_runs" if run_id.startswith("resolution-remeasurement-run-")
                  else "resolution_revision_runs" if run_id.startswith("resolution-revision-run-")
                  else "resolution_runs")
    events_table = ("resolution_provenance_events"
                    if run_id.startswith("resolution-provenance-run-") else
                    "resolution_remeasurement_decision_events"
                    if run_id.startswith("resolution-remeasurement-decision-run-") else
                    "resolution_remeasurement_events" if run_id.startswith("resolution-remeasurement-run-")
                    else "resolution_revision_events" if run_id.startswith("resolution-revision-run-")
                    else "resolution_events")
    try:
        remaining, model_text = asyncio.run(_agent_work(run_id, snapshot, answer,
                                                       conflict, base_url,
                                                       remeasurement_decision,
                                                       provenance))
        with LOCK, _connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(f"SELECT * FROM {runs_table} WHERE id=?", (run_id,)).fetchone()
            answer_state = _recorded_answer_state_in_db(db, snapshot["requestId"])
            current_snapshot = _snapshot(snapshot["requestId"])
            current_answer = _answer_row(snapshot["requestId"], current_snapshot)
            current_conflict = _pending_conflict(snapshot["requestId"],
                                                 current_snapshot, current_answer)
            current_decision = _remeasurement_decision(snapshot["requestId"],
                                                       current_snapshot, current_answer,
                                                       current_conflict)
            current_provenance = _source_provenance(
                snapshot["requestId"], current_snapshot, current_answer,
                current_decision)
            if (row is None or row["status"] != "running"
                    or answer_state["state"] != "recorded_digest_valid"
                    or row["basis_sha256"] != current_snapshot["basisSha256"]
                    or current_answer is None
                    or row["answer_sha256"] != current_answer["answer_sha256"]
                    or (current_conflict["conflictSha256"] if current_conflict else None)
                       != (conflict["conflictSha256"] if conflict else None)
                    or (row["adjudication_sha256"] if runs_table != "resolution_runs"
                        else None) != (
                            conflict["adjudication"]["adjudicationSha256"]
                            if conflict and conflict["adjudication"] else None)
                    or (current_conflict["adjudication"]["adjudicationSha256"]
                        if current_conflict and current_conflict["adjudication"] else None)
                       != (conflict["adjudication"]["adjudicationSha256"]
                           if conflict and conflict["adjudication"] else None)
                    or (current_decision["decisionSha256"] if current_decision else None)
                       != (remeasurement_decision["decisionSha256"]
                           if remeasurement_decision else None)
                    or (row["decision_sha256"]
                        if runs_table in {"resolution_remeasurement_decision_runs",
                                          "resolution_provenance_runs"} else None)
                       != (remeasurement_decision["decisionSha256"]
                           if remeasurement_decision else None)
                    or (current_provenance["provenanceSha256"]
                        if current_provenance else None)
                       != (provenance["provenanceSha256"] if provenance else None)
                    or (row["provenance_sha256"]
                        if runs_table == "resolution_provenance_runs" else None)
                       != (provenance["provenanceSha256"] if provenance else None)):
                raise RuntimeError("case_or_answer_changed")
            reply = _reply(snapshot, answer, remaining,
                           revised=runs_table != "resolution_runs",
                           conflict=conflict,
                           remeasurement_decision=remeasurement_decision,
                           provenance=provenance)
            db.execute(f"UPDATE {runs_table} SET status='completed',ended_at=?,"
                       "remaining_json=?,reply_json=?,model_text=? WHERE id=? AND status='running'",
                       (controller.now(), controller.canonical(remaining),
                        controller.canonical(reply), model_text, run_id))
            db.execute(f"INSERT INTO {events_table}(run_id,kind,tool_name,detail_json,created_at) "
                       "VALUES(?,?,?,?,?)", (run_id, "reply_saved", None,
                                           controller.canonical({"state": "pending_human_verification",
                                                                 "readyToReply": False,
                                                                 "customerSent": False}),
                                           controller.now()))
    except Exception as error:
        code = (str(error) if str(error) in
                {"no_accepted_resolution", "case_or_answer_changed"}
                else "agent_run_failed")
        with LOCK, _connect() as db:
            db.execute(f"UPDATE {runs_table} SET status='failed',ended_at=?,error_code=? "
                       "WHERE id=? AND status='running'", (controller.now(), code, run_id))
        _event(run_id, "agent_failed", None, {"errorCode": code})


def start(base_url: str, request_id: str) -> tuple[int, dict]:
    if recorded_answer_state(request_id)["state"] != "recorded_digest_valid":
        return 409, {"error": "部分回答の保存標識と回答本体を照合できません。"}
    try:
        snapshot = _snapshot(request_id)
        row = _answer_row(request_id, snapshot)
        conflict = _pending_conflict(request_id, snapshot, row)
        remeasurement_decision = _remeasurement_decision(
            request_id, snapshot, row, conflict)
        provenance = _source_provenance(request_id, snapshot, row,
                                        remeasurement_decision)
    except KeyError:
        return 404, {"error": "案件がありません。"}
    except (ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        return 409, {"error": "元案件・保留・部分回答を照合できません。"}
    if row is None:
        return 409, {"error": "合成担当役の部分回答がまだありません。"}
    if conflict is not None and conflict["state"] != "adjudicated":
        return 409, {"error": "競合した合成測定値は担当役の採否前に再読できません。"}
    answer = _answer_value(row)
    answer_sha = row["answer_sha256"]
    revision = "prior_answer_sha256" in row.keys()
    remeasurement = row["evidence_kind"] == REMEASUREMENT_EVIDENCE_KIND
    if remeasurement and remeasurement_decision is None:
        with LOCK, _connect() as db:
            prior = db.execute("SELECT status FROM resolution_remeasurement_runs "
                               "WHERE request_id=?", (request_id,)).fetchone()
        if prior is not None:
            return 409, {"error": "第3版の再読後、新しいAgent開始には合成担当役の採否が必要です。"}
    runs_table = ("resolution_provenance_runs" if provenance else
                  "resolution_remeasurement_decision_runs" if remeasurement_decision else
                  "resolution_remeasurement_runs" if remeasurement else
                  "resolution_revision_runs" if revision else "resolution_runs")
    with LOCK, _connect() as db:
        if revision:
            original_run = db.execute("SELECT status FROM resolution_runs WHERE request_id=?",
                                      (request_id,)).fetchone()
            if original_run is None or original_run["status"] != "completed":
                return 409, {"error": "訂正前の再読取が完了していません。"}
        if remeasurement:
            prior_run = db.execute("SELECT status,answer_sha256,adjudication_sha256 "
                                   "FROM resolution_revision_runs WHERE request_id=?",
                                   (request_id,)).fetchone()
            if (prior_run is None or prior_run["status"] != "completed"
                    or prior_run["answer_sha256"] != row["prior_answer_sha256"]
                    or prior_run["adjudication_sha256"] != row["adjudication_sha256"]):
                return 409, {"error": "再測定前の裁定後Agent返答を照合できません。"}
        if remeasurement_decision:
            prior_v3 = db.execute("SELECT status,basis_sha256,answer_sha256,adjudication_sha256 "
                                  "FROM resolution_remeasurement_runs WHERE request_id=?",
                                  (request_id,)).fetchone()
            if (prior_v3 is None or prior_v3["status"] != "completed"
                    or prior_v3["basis_sha256"] != snapshot["basisSha256"]
                    or prior_v3["answer_sha256"] != answer_sha
                    or prior_v3["adjudication_sha256"]
                       != remeasurement_decision["adjudicationSha256"]):
                return 409, {"error": "第3版採否前のAgent返答を照合できません。"}
        if provenance:
            if not _verified_prior_decision_run(db, request_id, snapshot, row,
                                                conflict, remeasurement_decision):
                return 409, {"error": "出所登録前Agent返答を照合できません。"}
        existing = db.execute(f"SELECT * FROM {runs_table} WHERE request_id=?",
                              (request_id,)).fetchone()
        if existing:
            if (existing["basis_sha256"] != snapshot["basisSha256"]
                    or existing["answer_sha256"] != answer_sha):
                return 409, {"error": "元案件または部分回答の版が変わりました。"}
            if existing["status"] == "failed":
                return 409, {"error": "この案件の再確認Agentは失敗済みです。"}
            if existing["status"] == "completed" and status(request_id)["status"] != "completed":
                return 409, {"error": "競合前の返答は失効しました。担当者の採否が必要です。"}
            return (200 if existing["status"] == "completed" else 202), {
                "runId": existing["id"], "status": existing["status"],
                "idempotent": True}
    try:
        controller.preflight(base_url)
    except (OSError, RuntimeError, ValueError):
        return 503, {"error": "固定モデル名とdigestを局所Ollamaで確認できません。"}
    with LOCK, _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(f"SELECT 1 FROM {runs_table} WHERE request_id=?",
                      (request_id,)).fetchone():
            return 409, {"error": "この案件の再確認Agentは開始済みです。"}
        if (db.execute("SELECT 1 FROM resolution_runs WHERE status='running'").fetchone()
                or db.execute("SELECT 1 FROM resolution_revision_runs WHERE status='running'").fetchone()
                or db.execute("SELECT 1 FROM resolution_remeasurement_runs WHERE status='running'").fetchone()
                or db.execute("SELECT 1 FROM resolution_remeasurement_decision_runs WHERE status='running'").fetchone()
                or db.execute("SELECT 1 FROM resolution_provenance_runs WHERE status='running'").fetchone()):
            return 409, {"error": "別案件の再確認Agent実行中です。"}
        with controller.connect() as original:
            if original.execute("SELECT 1 FROM runs WHERE status='running'").fetchone():
                return 409, {"error": "別案件の実モデル調査中です。"}
        current = _snapshot(request_id)
        current_answer = _answer_row(request_id, current)
        current_conflict = _pending_conflict(request_id, current, current_answer)
        current_decision = _remeasurement_decision(request_id, current,
                                                   current_answer, current_conflict)
        current_provenance = _source_provenance(request_id, current,
                                                current_answer, current_decision)
        if (current["basisSha256"] != snapshot["basisSha256"]
                or current_answer is None
                or current_answer["answer_sha256"] != answer_sha
                or (current_conflict["conflictSha256"] if current_conflict else None)
                   != (conflict["conflictSha256"] if conflict else None)
                or (current_conflict["adjudication"]["adjudicationSha256"]
                    if current_conflict and current_conflict["adjudication"] else None)
                   != (conflict["adjudication"]["adjudicationSha256"]
                       if conflict and conflict["adjudication"] else None)
                or (current_decision["decisionSha256"] if current_decision else None)
                   != (remeasurement_decision["decisionSha256"]
                       if remeasurement_decision else None)
                or (current_provenance["provenanceSha256"]
                    if current_provenance else None)
                   != (provenance["provenanceSha256"] if provenance else None)):
            return 409, {"error": "開始前に部分回答の版が変わりました。"}
        if provenance and not _verified_prior_decision_run(
                db, request_id, current, current_answer,
                current_conflict, current_decision):
            return 409, {"error": "出所登録前Agent返答の保存版を照合できません。"}
        run_id = ("resolution-provenance-run-" if provenance else
                  "resolution-remeasurement-decision-run-" if remeasurement_decision else
                  "resolution-remeasurement-run-" if remeasurement else
                  "resolution-revision-run-" if revision else "resolution-run-") + uuid4().hex
        if provenance:
            db.execute("INSERT INTO resolution_provenance_runs"
                       "(request_id,id,basis_sha256,answer_sha256,adjudication_sha256,"
                       "decision_sha256,provenance_sha256,model_id,model_digest,status,started_at) "
                       "VALUES(?,?,?,?,?,?,?,?,?,'running',?)",
                       (request_id, run_id, snapshot["basisSha256"], answer_sha,
                        remeasurement_decision["adjudicationSha256"],
                        remeasurement_decision["decisionSha256"],
                        provenance["provenanceSha256"], controller.MODEL,
                        controller.DIGEST, controller.now()))
        elif remeasurement_decision:
            db.execute("INSERT INTO resolution_remeasurement_decision_runs"
                       "(request_id,id,basis_sha256,answer_sha256,adjudication_sha256,"
                       "decision_sha256,model_id,model_digest,status,started_at) "
                       "VALUES(?,?,?,?,?,?,?,?,'running',?)",
                       (request_id, run_id, snapshot["basisSha256"], answer_sha,
                        remeasurement_decision["adjudicationSha256"],
                        remeasurement_decision["decisionSha256"],
                        controller.MODEL, controller.DIGEST, controller.now()))
        elif remeasurement:
            db.execute("INSERT INTO resolution_remeasurement_runs"
                       "(request_id,id,basis_sha256,answer_sha256,model_id,model_digest,"
                       "status,started_at,adjudication_sha256) "
                       "VALUES(?,?,?,?,?,?,'running',?,?)",
                       (request_id, run_id, snapshot["basisSha256"], answer_sha,
                        controller.MODEL, controller.DIGEST, controller.now(),
                        row["adjudication_sha256"]))
        elif revision:
            db.execute("INSERT INTO resolution_revision_runs"
                       "(request_id,id,basis_sha256,answer_sha256,model_id,model_digest,"
                       "status,started_at,adjudication_sha256) "
                       "VALUES(?,?,?,?,?,?,'running',?,?)",
                       (request_id, run_id, snapshot["basisSha256"], answer_sha,
                        controller.MODEL, controller.DIGEST, controller.now(),
                        conflict["adjudication"]["adjudicationSha256"]
                        if conflict and conflict["adjudication"] else None))
        else:
            db.execute("INSERT INTO resolution_runs"
                       "(request_id,id,basis_sha256,answer_sha256,model_id,model_digest,"
                       "status,started_at) VALUES(?,?,?,?,?,?,'running',?)",
                       (request_id, run_id, snapshot["basisSha256"], answer_sha,
                        controller.MODEL, controller.DIGEST, controller.now()))
    Thread(target=_run_worker, args=(run_id, snapshot, answer, conflict, base_url,
                                     remeasurement_decision, provenance),
           daemon=True).start()
    return 202, {"runId": run_id, "status": "running", "idempotent": False}


def status(request_id: str) -> dict | None:
    if not DB.exists():
        return None
    try:
        snapshot = _snapshot(request_id)
        answer_row = _answer_row(request_id, snapshot)
        conflict = _pending_conflict(request_id, snapshot, answer_row)
        remeasurement_decision = _remeasurement_decision(
            request_id, snapshot, answer_row, conflict)
        provenance = _source_provenance(request_id, snapshot, answer_row,
                                        remeasurement_decision)
        revision = answer_row is not None and "prior_answer_sha256" in answer_row.keys()
        remeasurement = (answer_row is not None
                         and answer_row["evidence_kind"] == REMEASUREMENT_EVIDENCE_KIND)
    except (KeyError, ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        snapshot = None
        answer_row = None
        conflict = None
        remeasurement_decision = None
        provenance = None
        revision = False
        remeasurement = False
    with LOCK, _connect() as db:
        old_row = db.execute("SELECT * FROM resolution_runs WHERE request_id=?",
                             (request_id,)).fetchone()
        revision_row = db.execute("SELECT * FROM resolution_revision_runs WHERE request_id=?",
                                  (request_id,)).fetchone()
        remeasurement_row = db.execute(
            "SELECT * FROM resolution_remeasurement_runs WHERE request_id=?",
            (request_id,)).fetchone()
        decision_row = db.execute(
            "SELECT * FROM resolution_remeasurement_decision_runs WHERE request_id=?",
            (request_id,)).fetchone()
        runs_table = ("resolution_provenance_runs" if provenance else
                      "resolution_remeasurement_decision_runs" if remeasurement_decision else
                      "resolution_remeasurement_runs" if remeasurement else
                      "resolution_revision_runs" if revision else "resolution_runs")
        events_table = ("resolution_provenance_events" if provenance else
                        "resolution_remeasurement_decision_events" if remeasurement_decision else
                        "resolution_remeasurement_events" if remeasurement else
                        "resolution_revision_events" if revision else "resolution_events")
        row = (db.execute("SELECT * FROM resolution_provenance_runs WHERE request_id=?",
                          (request_id,)).fetchone() if provenance else
               decision_row if remeasurement_decision else
               remeasurement_row if remeasurement else
               revision_row if revision else old_row)
        prior_reply = None
        adjudication = conflict["adjudication"] if conflict else None
        if revision and not remeasurement and old_row is not None and old_row["status"] == "completed":
            original = db.execute("SELECT * FROM technical_check_answers WHERE request_id=?",
                                  (request_id,)).fetchone()
            try:
                old_remaining = json.loads(old_row["remaining_json"])
                saved_old_reply = json.loads(old_row["reply_json"])
                if (original is not None and snapshot is not None
                        and original["answer_sha256"] == answer_row["prior_answer_sha256"]
                        and old_row["answer_sha256"] == original["answer_sha256"]
                        and old_row["basis_sha256"] == snapshot["basisSha256"]
                        and _reply(snapshot, _answer_value(original), old_remaining)
                        == saved_old_reply):
                    prior_reply = {"runId": old_row["id"], "state": "superseded",
                                   "text": saved_old_reply["text"]}
            except (TypeError, ValueError, KeyError):
                pass
        if remeasurement and revision_row is not None and revision_row["status"] == "completed":
            revised_answer = db.execute(
                "SELECT * FROM technical_check_revisions WHERE request_id=?",
                (request_id,)).fetchone()
            try:
                saved_remaining = json.loads(revision_row["remaining_json"])
                saved_revision_reply = json.loads(revision_row["reply_json"])
                if (revised_answer is not None and snapshot is not None
                        and revised_answer["answer_sha256"] == answer_row["prior_answer_sha256"]
                        and revision_row["answer_sha256"] == revised_answer["answer_sha256"]
                        and revision_row["adjudication_sha256"] == answer_row["adjudication_sha256"]
                        and revision_row["basis_sha256"] == snapshot["basisSha256"]
                        and _reply(snapshot, _answer_value(revised_answer), saved_remaining,
                                   revised=True, conflict=conflict) == saved_revision_reply):
                    prior_reply = {"runId": revision_row["id"], "state": "superseded",
                                   "text": saved_revision_reply["text"]}
            except (TypeError, ValueError, KeyError):
                pass
        if remeasurement_decision and remeasurement_row is not None and remeasurement_row["status"] == "completed":
            try:
                saved_remaining = json.loads(remeasurement_row["remaining_json"])
                saved_reply = json.loads(remeasurement_row["reply_json"])
                if (snapshot is not None and answer_row is not None
                        and remeasurement_row["answer_sha256"] == answer_row["answer_sha256"]
                        and remeasurement_row["adjudication_sha256"]
                           == remeasurement_decision["adjudicationSha256"]
                        and _reply(snapshot, _answer_value(answer_row), saved_remaining,
                                   revised=True, conflict=conflict) == saved_reply):
                    prior_reply = {"runId": remeasurement_row["id"],
                                   "state": "superseded", "text": saved_reply["text"]}
            except (TypeError, ValueError, KeyError):
                pass
        if provenance and decision_row is not None and decision_row["status"] == "completed":
            try:
                saved_remaining = json.loads(decision_row["remaining_json"])
                saved_decision_reply = json.loads(decision_row["reply_json"])
                if (snapshot is not None and answer_row is not None
                        and decision_row["basis_sha256"] == snapshot["basisSha256"]
                        and decision_row["answer_sha256"] == answer_row["answer_sha256"]
                        and decision_row["decision_sha256"]
                           == remeasurement_decision["decisionSha256"]
                        and _reply(snapshot, _answer_value(answer_row), saved_remaining,
                                   revised=True, conflict=conflict,
                                   remeasurement_decision=remeasurement_decision)
                           == saved_decision_reply):
                    prior_reply = {"runId": decision_row["id"],
                                   "state": "superseded", "text": saved_decision_reply["text"]}
            except (TypeError, ValueError, KeyError):
                pass
        if row is None:
            if revision and old_row is not None:
                return {"runId": None, "requestId": request_id,
                        "status": "superseded", "reply": None,
                        "remainingChecks": (
                            [{"code": c["code"], "description": c["description"],
                              "state": "human_verification_pending"}
                             for c in snapshot["checks"]] if conflict else []),
                        "conflict": conflict, "readyToReply": False,
                        "events": [], "modelText": None, "modelTextVerified": False,
                        "supersededRunId": (decision_row["id"]
                                            if provenance and decision_row else
                                            remeasurement_row["id"]
                                            if remeasurement_decision and remeasurement_row else
                                            revision_row["id"]
                                            if remeasurement and revision_row else old_row["id"]),
                        "priorReply": prior_reply,
                        "humanDecision": ("synthetic_technical_role_remeasurement_decision_recorded"
                                          if remeasurement_decision else
                                          "synthetic_technical_role_adjudication_recorded"
                                          if conflict and conflict["adjudication"] else
                                          "real_reviewer_decision_not_recorded")}
            return None
        events = [dict(e) for e in db.execute(
            "SELECT sequence,run_id,kind,tool_name,detail_json,created_at FROM "
            f"{events_table} "
            "WHERE run_id=? ORDER BY sequence", (row["id"],))]
    current = (answer_row is not None and snapshot is not None
               and snapshot["basisSha256"] == row["basis_sha256"]
               and answer_row["answer_sha256"] == row["answer_sha256"]
               and (row["adjudication_sha256"] if revision else None) == (
                   conflict["adjudication"]["adjudicationSha256"]
                   if conflict and conflict["adjudication"] else None)
               and (row["decision_sha256"] if remeasurement_decision else None) == (
                   remeasurement_decision["decisionSha256"]
                   if remeasurement_decision else None)
               and (row["provenance_sha256"] if provenance else None) == (
                   provenance["provenanceSha256"] if provenance else None)
               and row["model_id"] == controller.MODEL
               and row["model_digest"] == controller.DIGEST)
    valid_events = True
    try:
        for event in events:
            valid_events &= event["run_id"] == row["id"]
            event["detail"] = json.loads(event.pop("detail_json"))
            valid_events &= isinstance(event["detail"], dict)
            event["toolName"] = event.pop("tool_name")
            event["createdAtUtc"] = event.pop("created_at")
            event.pop("run_id")
    except (TypeError, ValueError):
        valid_events = False
    reply = None
    remaining_items = []
    stale_reply = False
    if current and valid_events and row["status"] == "completed":
        try:
            remaining = json.loads(row["remaining_json"])
            answer = _answer_value(answer_row)
            checked, result = _remaining(snapshot, answer, remaining, conflict,
                                         remeasurement_decision)
            saved_reply = json.loads(row["reply_json"])
            reads = {e["toolName"] for e in events if e["kind"] == "tool_read"}
            accepted = any(e["kind"] == "submission_attempt"
                           and e["toolName"] == "submit_resolution"
                           and e["detail"].get("remainingCodes") == remaining
                           and e["detail"].get("result", {}).get("accepted") is True
                           for e in events)
            current_reply = _reply(snapshot, answer, remaining,
                                   revised=revision, conflict=conflict,
                                   remeasurement_decision=remeasurement_decision,
                                   provenance=provenance)
            legacy_reply = (_reply(snapshot, answer, remaining,
                                   revised=revision, conflict=conflict,
                                   legacy_conflict_text=True)
                            if conflict is not None and remeasurement_decision is None else None)
            if (checked is not None and result["accepted"]
                    and saved_reply in (current_reply, legacy_reply)
                    and {"read_saved_case", "read_hold_and_checklist",
                         "read_technical_answer"} <= reads
                    and (adjudication is None or "read_human_adjudication" in reads)
                    and (remeasurement_decision is None
                         or "read_remeasurement_decision" in reads)
                    and (provenance is None or "read_source_provenance" in reads)
                    and accepted
                    and any(e["kind"] == "reply_saved" for e in events)):
                reply = saved_reply
                remaining_items = saved_reply["remainingChecks"]
            elif conflict is not None and remeasurement_decision is None:
                old_checked, old_result = _remaining(snapshot, answer, remaining)
                stale_reply = (old_checked is not None and old_result["accepted"]
                               and saved_reply == _reply(snapshot, answer, remaining,
                                                          revised=revision)
                               and {"read_saved_case", "read_hold_and_checklist",
                                    "read_technical_answer"} <= reads
                               and accepted
                               and any(e["kind"] == "reply_saved" for e in events))
        except (TypeError, ValueError, KeyError, AttributeError):
            pass
    if stale_reply:
        return {"runId": row["id"], "requestId": request_id,
                "status": "pending_human_adjudication", "reply": None,
                "remainingChecks": [
                    {"code": c["code"], "description": c["description"],
                     "state": "human_verification_pending"} for c in snapshot["checks"]],
                "readyToReply": False, "events": events, "conflict": conflict,
                "modelText": None, "modelTextVerified": False,
                "humanDecision": "real_reviewer_decision_not_recorded",
                "supersededRunId": row["id"], "priorReply": prior_reply}
    integrity_ok = current and valid_events and (row["status"] != "completed" or reply is not None)
    replay_only = any(e["kind"] == "agent_started"
                      and e["detail"].get("classification") == "saved_run_replay_test"
                      for e in events)
    return {"runId": row["id"], "requestId": request_id,
            "status": row["status"] if integrity_ok else "failed",
            "startedAtUtc": row["started_at"], "endedAtUtc": row["ended_at"],
            "executionMode": ("saved_run_replay_test" if replay_only else
                              "new_local_real_model_run_persisted"),
            "modelId": row["model_id"], "modelDigest": row["model_digest"],
            "events": events if integrity_ok else [], "reply": reply,
            "remainingChecks": (remaining_items if reply is not None else [
                {"code": c["code"], "description": c["description"],
                 "state": "human_verification_pending"} for c in snapshot["checks"]]
                if conflict and snapshot else []),
            "conflict": conflict, "readyToReply": False,
            "modelText": row["model_text"] if reply is not None else None,
            "modelTextVerified": False,
            "errorCode": row["error_code"] if integrity_ok else "saved_resolution_invalid",
            "humanDecision": ("synthetic_technical_role_remeasurement_decision_recorded"
                              if remeasurement_decision else
                              "synthetic_technical_role_adjudication_recorded"
                              if conflict and conflict["adjudication"] else
                              "real_reviewer_decision_not_recorded"),
            "supersededRunId": (decision_row["id"]
                                if provenance and decision_row else
                                remeasurement_row["id"]
                                if remeasurement_decision and remeasurement_row else
                                revision_row["id"] if remeasurement and revision_row else
                                old_row["id"] if revision and old_row is not None else None),
            "priorReply": prior_reply}
