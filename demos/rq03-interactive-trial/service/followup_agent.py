"""Owner-only follow-up after a saved synthetic technical HOLD.

The calling HTTP handler must authenticate the owner. This module reads the
integrity-checked original case, runs a second local real-model Agent, and
stores only a validated checklist and a server-composed owner reply. It never
issues a quote, sends a message, or changes the original business tables.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
import sqlite3
from pathlib import Path
from threading import RLock, Thread
from uuid import uuid4

import controller


DB = Path(__file__).resolve().parent / "followup.sqlite3"
LOCK = RLock()
POLICY_VERSION = 2
ALLOWED_CHECKS = {
    "panel_wiring": "既存盤の入力仕様、端子、極性と現物配線",
    "device_capacity": "必要台数分の盤入力点数と電源容量",
    "distance_signal": "計画配線距離での敷設条件と信号品質",
    "converter_fit": "0-5V変換器の現物適合と必要台数",
    "formal_price": "営業担当による正式価格",
    "ship_feasibility": "営業担当による希望日の出荷可否",
}
# Saved policy-v2 runs made before the wording correction contain this exact
# server-generated reply. Keep the full former template for readback only;
# new runs always use ALLOWED_CHECKS above.
LEGACY_ALLOWED_CHECKS = {
    **ALLOWED_CHECKS,
    "device_capacity": "必要台数分の入力点数、電源と変換器容量",
}
REPLY_TEMPLATES = {
    "current": ALLOWED_CHECKS,
    "legacy_pre_20261128": LEGACY_ALLOWED_CHECKS,
}
# Local migration boundary, pinned between the last observed old-wording
# real-model run (19:12:41Z) and the first corrected one (19:15:51Z).
# Unmarked policy-v2 runs existed on both sides of this boundary.
UNMARKED_TEMPLATE_CUTOVER = datetime(2026, 11, 27, 19, 15, tzinfo=timezone.utc)
# This candidate started writing replyTemplate to both events on Nov 28 at
# 16:05 JST. All observed markerless corrected runs ended before this bound.
# A run touching both sides is rejected instead of guessing its writer.
MARKER_REQUIRED_CUTOVER = datetime(2026, 11, 28, 7, 0, tzinfo=timezone.utc)


def _connect() -> sqlite3.Connection:
    if DB.is_symlink():
        raise OSError("followup database must be a regular file")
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
        raise OSError("followup database must be a regular file")
    DB.chmod(0o600)
    with _connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS followup_runs (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          input_sha256 TEXT NOT NULL, source_manifest_sha256 TEXT NOT NULL,
          draft_sha256 TEXT NOT NULL, decision_id TEXT NOT NULL,
          decision_sha256 TEXT NOT NULL, decisions_sha256 TEXT NOT NULL,
          model_id TEXT NOT NULL, model_digest TEXT NOT NULL,
          policy_version INTEGER NOT NULL DEFAULT 1,
          status TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT,
          error_code TEXT, plan_json TEXT, reply_json TEXT, model_text TEXT
        );
        CREATE TABLE IF NOT EXISTS followup_events (
          sequence INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id TEXT NOT NULL REFERENCES followup_runs(id),
          kind TEXT NOT NULL, tool_name TEXT, detail_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        """)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(followup_runs)")}
        if "policy_version" not in columns:
            # SQLite adds the column without rewriting or changing old run rows.
            db.execute("ALTER TABLE followup_runs "
                       "ADD COLUMN policy_version INTEGER NOT NULL DEFAULT 1")


def init_db() -> None:
    """Create storage and fail runs interrupted by an application restart."""
    _init_db()
    with LOCK, _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        interrupted = [row["id"] for row in db.execute(
            "SELECT id FROM followup_runs WHERE status='running'")]
        for run_id in interrupted:
            timestamp = controller.now()
            db.execute("UPDATE followup_runs SET status='failed',ended_at=?,error_code=? "
                       "WHERE id=? AND status='running'",
                       (timestamp, "interrupted_by_restart", run_id))
            db.execute("INSERT INTO followup_events(run_id,kind,tool_name,detail_json,created_at) "
                       "VALUES(?,?,?,?,?)", (run_id, "agent_interrupted", None,
                                              controller.canonical({
                                                  "errorCode": "interrupted_by_restart"}),
                                              timestamp))


def _snapshot(request_id: str) -> dict:
    """Check source, draft, handoff and HOLD through the original controller."""
    state = controller.status(request_id)
    request, run, draft, handoff = (state[key] for key in
                                    ("request", "run", "draft", "reviewRequest"))
    if (not all((request, run, draft, handoff))
            or request["status"] != "draft_saved" or run["status"] != "completed"
            or state["counts"]["quotes"] != 0 or state["counts"]["sales_orders"] != 0):
        raise ValueError("complete_unissued_case_required")
    technical = [d for d in state["reviewDecisions"] if d["role"] == "technical"
                 and d["decision"] == "needs_physical_connection_check"]
    if len(technical) != 1:
        raise ValueError("technical_hold_required")
    docs = controller.source_manifest()
    source_sha = controller.digest(docs)
    if (request["source_manifest_sha256"] != source_sha
            or draft["draftSha256"] != controller.digest(draft["value"])
            or handoff["draft_sha256"] != draft["draftSha256"]):
        raise ValueError("case_version_mismatch")
    decisions = sorted(state["reviewDecisions"], key=lambda d: d["id"])
    decision = technical[0]
    return {
        "requestId": request_id, "input": request["input"],
        "inputSha256": request["input_sha256"],
        "draft": draft["value"], "draftSha256": draft["draftSha256"],
        "handoffId": handoff["id"], "technicalQuestion": handoff["packet"]["technicalQuestion"],
        "decisionId": decision["id"], "decision": decision["decision"],
        "decisionReason": decision["reason"],
        "decisionSha256": controller.digest(decision),
        "decisionsSha256": controller.digest(decisions),
        "sourceManifestSha256": source_sha,
        "connection": docs["connection"], "terms": docs["terms"],
    }


def _fingerprint(snapshot: dict) -> tuple:
    return tuple(snapshot[key] for key in (
        "inputSha256", "sourceManifestSha256", "draftSha256", "decisionId",
        "decisionSha256", "decisionsSha256"))


def _row_fingerprint(row: sqlite3.Row) -> tuple:
    return tuple(row[key] for key in (
        "input_sha256", "source_manifest_sha256", "draft_sha256", "decision_id",
        "decision_sha256", "decisions_sha256"))


def _event(run_id: str, kind: str, tool_name: str | None, detail: dict) -> None:
    with LOCK, _connect() as db:
        db.execute("INSERT INTO followup_events(run_id,kind,tool_name,detail_json,created_at) "
                   "VALUES(?,?,?,?,?)", (run_id, kind, tool_name,
                                      controller.canonical(detail), controller.now()))


def _required_checks(snapshot: dict, policy_version: int = POLICY_VERSION) -> set[str]:
    required = {"panel_wiring", "device_capacity", "formal_price", "ship_feasibility"}
    if policy_version >= 2:
        # A document's 30 m planning limit cannot establish physical signal quality.
        required.add("distance_signal")
    if snapshot["input"]["panelInput"] == "0-5V":
        required.add("converter_fit")
    return required


def _validate_checks(value: object, snapshot: dict,
                     policy_version: int = POLICY_VERSION) -> tuple[list[str] | None, dict]:
    if (not isinstance(value, list) or len(value) > len(ALLOWED_CHECKS)
            or any(not isinstance(item, str) for item in value)
            or len(value) != len(set(value))):
        return None, {"accepted": False, "reason": "unique_check_code_array_required"}
    unknown = set(value) - set(ALLOWED_CHECKS)
    if unknown:
        return None, {"accepted": False, "reason": "unknown_check_code"}
    if snapshot["input"]["panelInput"] != "0-5V" and "converter_fit" in value:
        return None, {"accepted": False, "reason": "converter_not_in_case"}
    missing = sorted(_required_checks(snapshot, policy_version) - set(value))
    if missing:
        return None, {"accepted": False, "missingChecks": missing}
    return value, {"accepted": True, "humanVerificationRequired": True,
                   "quoteIssued": False, "customerSent": False,
                   "shipmentCommitted": False}


def _reply(snapshot: dict, checks: list[str],
           descriptions: dict[str, str] = ALLOWED_CHECKS) -> dict:
    case = snapshot["input"]
    check_descriptions = [descriptions[code] for code in checks]
    text = (f"案件{snapshot['requestId']}は、合成技術担当役が現物適合の確認を保留しています。"
            f"既存盤{case['panelInput']}・計画配線{case['plannedDistanceM']}m・"
            f"{case['quantity']}台について、" + "、".join(check_descriptions) +
            "を人が確認してください。合成資料による案は未承認です。"
            "正式価格と出荷日は確定しておらず、見積発行・顧客送信・受注登録は行っていません。")
    return {"state": "pending_human_verification", "text": text,
            "nextChecks": [{"code": code, "description": descriptions[code],
                            "owner": "human_reviewer"} for code in checks],
            "quoteIssued": False, "customerSent": False,
            "orderRegistered": False, "shipmentCommitted": False,
            "classification": "local_real_model_synthetic_sources_and_reviewer"}


async def _agent_work(run_id: str, snapshot: dict, base_url: str) -> tuple[list[str], str]:
    from agent_framework import Agent
    from agent_framework.openai import OpenAIChatCompletionClient
    from openai import AsyncOpenAI

    reads: set[str] = set()
    accepted: list[str] | None = None

    def current() -> None:
        if _fingerprint(_snapshot(snapshot["requestId"])) != _fingerprint(snapshot):
            raise RuntimeError("case_or_decision_changed")

    def read_saved_case() -> str:
        """Read the saved synthetic request, unapproved draft and question."""
        current()
        reads.add("case")
        result = {"requestId": snapshot["requestId"], "input": snapshot["input"],
                  "unapprovedDraft": snapshot["draft"],
                  "technicalQuestion": snapshot["technicalQuestion"]}
        _event(run_id, "tool_read", "read_saved_case",
               {"requestId": snapshot["requestId"],
                "inputSha256": snapshot["inputSha256"],
                "draftSha256": snapshot["draftSha256"]})
        return controller.canonical(result)

    def read_technical_hold() -> str:
        """Read the synthetic technical reviewer's saved HOLD and reason."""
        current()
        reads.add("hold")
        result = {"decisionId": snapshot["decisionId"],
                  "decision": snapshot["decision"],
                  "reason": snapshot["decisionReason"],
                  "isSyntheticRole": True, "physicalFitApproved": False}
        _event(run_id, "tool_read", "read_technical_hold",
               {"decisionId": snapshot["decisionId"],
                "decisionSha256": snapshot["decisionSha256"]})
        return controller.canonical(result)

    def read_connection_and_terms() -> str:
        """Read pinned synthetic connection and human-review terms."""
        current()
        reads.add("terms")
        result = {"connection": snapshot["connection"], "terms": snapshot["terms"]}
        _event(run_id, "tool_read", "read_connection_and_terms",
               {"connectionDocumentId": snapshot["connection"]["documentId"],
                "termsDocumentId": snapshot["terms"]["documentId"],
                "sourceManifestSha256": snapshot["sourceManifestSha256"]})
        return controller.canonical(result)

    def submit_next_checks(checks_json: str) -> str:
        """Submit an ordered JSON array of check codes; no free-form promise or approval."""
        nonlocal accepted
        current()
        try:
            parsed = json.loads(checks_json)
        except (ValueError, TypeError):
            parsed = None
        if accepted is not None:
            result = {"accepted": True, "alreadyAccepted": True}
        elif reads != {"case", "hold", "terms"}:
            result = {"accepted": False, "missingTools": sorted(
                {"case", "hold", "terms"} - reads)}
        else:
            checked, result = _validate_checks(parsed, snapshot)
            if checked is not None:
                accepted = checked
        _event(run_id, "submission_attempt", "submit_next_checks",
               {"checkCodes": parsed if isinstance(parsed, list) else None,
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
    agent = Agent(client=client, name="TechnicalHoldFollowup",
                  id="TechnicalHoldFollowup",
                  instructions=(
                      "合成TS-40案件の担当保留後、本人が次に確認すべき事項を整理する。"
                      "必ずread_saved_case、read_technical_hold、read_connection_and_termsを"
                      "Toolで読み、その後submit_next_checksに確認コードの順序付きJSON配列文字列を渡す。"
                      "コードはpanel_wiring、device_capacity、distance_signal、"
                      "converter_fit、formal_price、ship_feasibility。"
                      "panel_wiring、device_capacity、distance_signal、formal_price、"
                      "ship_feasibilityは必須。資料の計画距離30m以内でも実配線の信号品質は未確認。"
                      "盤入力0-5Vならconverter_fitも必須。"
                      "配列の例は[\"panel_wiring\",\"device_capacity\","
                      "\"distance_signal\",\"formal_price\",\"ship_feasibility\"]。"
                      "拒否されたら不足を修正する。"
                      "担当保留を承認に変えず、現物適合・正式価格・出荷日を確約しない。"
                      "見積発行、顧客送信、受注登録をしない。"
                  ),
                  tools=[read_saved_case, read_technical_hold,
                         read_connection_and_terms, submit_next_checks])
    _event(run_id, "agent_started", None,
           {"modelId": controller.MODEL, "modelDigest": controller.DIGEST,
            "policyVersion": POLICY_VERSION,
            "replyTemplate": "current"})
    task = ("この保存案件について、担当保留後に顧客へ返事する前に何を確認すべきか整理し、"
            "submit_next_checksへ提出してください。案件ID=" + snapshot["requestId"])
    response = await asyncio.wait_for(agent.run(task), timeout=260)
    if accepted is None:
        raise RuntimeError("no_accepted_plan")
    return accepted, (response.text or "")[:6000]


def _run_worker(run_id: str, snapshot: dict, base_url: str) -> None:
    try:
        checks, model_text = asyncio.run(_agent_work(run_id, snapshot, base_url))
        with LOCK, _connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM followup_runs WHERE id=?", (run_id,)).fetchone()
            if (row is None or row["policy_version"] != POLICY_VERSION
                    or _row_fingerprint(row) != _fingerprint(_snapshot(snapshot["requestId"]))):
                raise RuntimeError("case_or_decision_changed")
            reply = _reply(snapshot, checks)
            db.execute("UPDATE followup_runs SET status='completed',ended_at=?,"
                       "plan_json=?,reply_json=?,model_text=? WHERE id=? AND status='running'",
                       (controller.now(), controller.canonical(checks),
                        controller.canonical(reply), model_text, run_id))
            db.execute("INSERT INTO followup_events(run_id,kind,tool_name,detail_json,created_at) "
                       "VALUES(?,?,?,?,?)", (run_id, "reply_saved", None,
                                              controller.canonical({
                                                  "state": "pending_human_verification",
                                                  "policyVersion": POLICY_VERSION,
                                                  "replyTemplate": "current",
                                                  "quoteIssued": False,
                                                  "customerSent": False,
                                                  "orderRegistered": False}),
                                              controller.now()))
    except Exception as error:
        code = (str(error) if str(error) in {"no_accepted_plan", "case_or_decision_changed"}
                else "agent_run_failed")
        with LOCK, _connect() as db:
            db.execute("UPDATE followup_runs SET status='failed',ended_at=?,error_code=? "
                       "WHERE id=? AND status='running'", (controller.now(), code, run_id))
        _event(run_id, "agent_failed", None, {"errorCode": code})


def start(base_url: str, request_id: str) -> tuple[int, dict]:
    """Start one idempotent local model run after a saved technical HOLD."""
    try:
        snapshot = _snapshot(request_id)
    except KeyError:
        return 404, {"error": "案件がありません。"}
    except (ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        return 409, {"error": "完了案件と技術担当役の保留を照合できません。"}
    _init_db()
    with LOCK, _connect() as db:
        existing = db.execute("SELECT * FROM followup_runs WHERE request_id=?",
                              (request_id,)).fetchone()
        if existing:
            if _row_fingerprint(existing) != _fingerprint(snapshot):
                return 409, {"error": "元案件または担当判断の保存版が変わりました。"}
            if existing["status"] == "failed":
                return 409, {"error": "この案件の追跡Agent実行は失敗済みです。"}
            return (200 if existing["status"] == "completed" else 202), {
                "runId": existing["id"], "status": existing["status"],
                "policyVersion": existing["policy_version"], "idempotent": True}
    try:
        controller.preflight(base_url)
    except (OSError, RuntimeError, ValueError):
        return 503, {"error": "固定モデル名とdigestを局所Ollamaで確認できません。"}
    with LOCK, _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM followup_runs WHERE request_id=?", (request_id,)).fetchone():
            return 409, {"error": "この案件の追跡Agentは開始済みです。"}
        if db.execute("SELECT 1 FROM followup_runs WHERE status='running'").fetchone():
            return 409, {"error": "別案件の追跡Agent実行中です。"}
        with controller.connect() as original:
            if original.execute("SELECT 1 FROM runs WHERE status='running'").fetchone():
                return 409, {"error": "別案件の実モデル調査中です。"}
        if _fingerprint(_snapshot(request_id)) != _fingerprint(snapshot):
            return 409, {"error": "開始前に案件または担当判断が変わりました。"}
        run_id = "followup-run-" + uuid4().hex
        db.execute("INSERT INTO followup_runs(request_id,id,input_sha256,source_manifest_sha256,"
                   "draft_sha256,decision_id,decision_sha256,decisions_sha256,model_id,model_digest,"
                   "policy_version,status,started_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,'running',?)",
                   (request_id, run_id, snapshot["inputSha256"], snapshot["sourceManifestSha256"],
                    snapshot["draftSha256"], snapshot["decisionId"],
                    snapshot["decisionSha256"], snapshot["decisionsSha256"],
                    controller.MODEL, controller.DIGEST, POLICY_VERSION, controller.now()))
    Thread(target=_run_worker, args=(run_id, snapshot, base_url), daemon=True).start()
    return 202, {"runId": run_id, "status": "running",
                 "policyVersion": POLICY_VERSION, "idempotent": False}


def status(request_id: str) -> dict | None:
    """Return a sanitized result; a changed source or review invalidates a reply."""
    if not DB.exists():
        return None
    with LOCK, _connect() as db:
        row = db.execute("SELECT * FROM followup_runs WHERE request_id=?",
                         (request_id,)).fetchone()
        if row is None:
            return None
        events = [dict(e) for e in db.execute(
            "SELECT sequence,run_id,kind,tool_name,detail_json,created_at FROM followup_events "
            "WHERE run_id=? ORDER BY sequence", (row["id"],))]
    events_valid = all(event["run_id"] == row["id"] for event in events)
    try:
        for event in events:
            event["detail"] = json.loads(event.pop("detail_json"))
            events_valid &= isinstance(event["detail"], dict)
            event["toolName"] = event["tool_name"]
            event["createdAtUtc"] = event["created_at"]
            event.pop("run_id")
    except (TypeError, ValueError):
        events_valid = False
        events = []
    try:
        snapshot = _snapshot(request_id)
        current = _fingerprint(snapshot) == _row_fingerprint(row)
    except (KeyError, ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
        current = False
        snapshot = None
    model_pinned = row["model_id"] == controller.MODEL and row["model_digest"] == controller.DIGEST
    policy_version = row["policy_version"] if "policy_version" in row.keys() else 1
    policy_known = policy_version in (1, POLICY_VERSION)
    saved_valid = True
    reply = None
    reply_template = None
    if row["status"] == "completed" and current:
        try:
            plan = json.loads(row["plan_json"])
            saved_reply = json.loads(row["reply_json"])
            checked, result = _validate_checks(plan, snapshot, policy_version)
            reads = {e["tool_name"] for e in events if e["kind"] == "tool_read"}
            accepted = any(e["kind"] == "submission_attempt"
                           and e["tool_name"] == "submit_next_checks"
                           and e["detail"].get("checkCodes") == plan
                           and e["detail"].get("result", {}).get("accepted") is True
                           for e in events)
            starts = [e for e in events if e["kind"] == "agent_started"]
            saves = [e for e in events if e["kind"] == "reply_saved"]
            if policy_version == 1:
                # Policy 1 is historical and remains unusable for the next step.
                reply_template = "legacy_pre_20261128"
                policy_event_valid = bool(saves)
            else:
                policy_event_valid = (len(starts) == len(saves) == 1
                                      and starts[0]["detail"].get("policyVersion")
                                      == POLICY_VERSION
                                      and saves[0]["detail"].get("policyVersion")
                                      == POLICY_VERSION)
                start_marker = starts[0]["detail"].get("replyTemplate") if starts else None
                save_marker = saves[0]["detail"].get("replyTemplate") if saves else None
                times = ([datetime.fromisoformat(value) for value in
                          (row["started_at"], starts[0]["created_at"],
                           row["ended_at"], saves[0]["created_at"])]
                         if starts and saves else [])
                chronological = (len(times) == 4
                                 and all(value.utcoffset() is not None for value in times)
                                 and times == sorted(times))
                before_cutover = chronological and all(
                    value < UNMARKED_TEMPLATE_CUTOVER for value in times)
                unmarked_current_window = chronological and all(
                    UNMARKED_TEMPLATE_CUTOVER <= value < MARKER_REQUIRED_CUTOVER
                    for value in times)
                marker_required_window = chronological and all(
                    value >= MARKER_REQUIRED_CUTOVER for value in times)
                if start_marker == save_marker == "current" and marker_required_window:
                    reply_template = "current"
                elif start_marker is None and save_marker is None and before_cutover:
                    reply_template = "legacy_pre_20261128"
                elif (start_marker is None and save_marker is None
                      and unmarked_current_window):
                    # Corrected real-model runs predate explicit event markers.
                    reply_template = "current"
                else:
                    policy_event_valid = False
            descriptions = REPLY_TEMPLATES.get(reply_template)
            saved_valid = (checked is not None and result["accepted"] is True
                           and descriptions is not None
                           and saved_reply == _reply(snapshot, plan, descriptions)
                           and {"read_saved_case", "read_technical_hold",
                                "read_connection_and_terms"} <= reads
                           and accepted and policy_event_valid)
            if saved_valid:
                reply = saved_reply
        except (TypeError, ValueError, KeyError, AttributeError):
            saved_valid = False
    integrity_ok = current and model_pinned and policy_known and events_valid and saved_valid
    if not integrity_ok:
        reply = None
        reply_template = None
        error_code = ("case_or_decision_changed" if not current else
                      "model_version_changed" if not model_pinned else
                      "saved_followup_invalid")
    else:
        error_code = row["error_code"]
    return {"runId": row["id"], "requestId": request_id,
            "status": row["status"] if integrity_ok else "failed",
            "startedAt": row["started_at"], "endedAt": row["ended_at"],
            "startedAtUtc": row["started_at"], "endedAtUtc": row["ended_at"],
            "modelId": row["model_id"], "modelDigest": row["model_digest"],
            "policyVersion": policy_version,
            "replyTemplate": reply_template if integrity_ok else None,
            "usableForNextStep": bool(reply is not None and policy_version == POLICY_VERSION
                                      and integrity_ok),
            "coverageWarning": ("旧runは計画距離が資料の上限内でも現物の信号品質確認を省いたため、"
                                "次の判断には使わず新しい案件で再実行してください。"
                                if policy_version == 1 else None),
            "executionMode": "new_local_real_model_run_persisted",
            "sourceManifestSha256": row["source_manifest_sha256"],
            "draftSha256": row["draft_sha256"], "decisionId": row["decision_id"],
            "decisionSha256": row["decision_sha256"],
            "events": events if integrity_ok else [], "reply": reply,
            "errorCode": error_code,
            "modelText": row["model_text"] if reply is not None else None,
            "modelTextVerified": False,
            "humanDecision": "real_reviewer_decision_not_recorded"}
