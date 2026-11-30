"""One service-owned real Agent run bound to an unsent synthetic reply row.

The model may read only four verified resources and submit six pending codes.
Its prose is retained as untrusted audit text; the reply is generated from
business state after the human revision and Tool provenance are checked.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from threading import Lock
from uuid import uuid4

import controller
import model_text_guard
import verification_agent as checks
import voltage_tolerance_resolution as prior


# The row SHA includes model_text_guard.METHOD and its derived findings.
# Keep this table tied to v1; a changed rule set needs a new table/version.
TABLE = "semantic_voltage_resolution_runs"
RUN_LOCK = Lock()
TOOLS = ("read_saved_case", "read_abnormal_observation",
         "read_versioned_connection", "read_human_disposition")
REMAINING = list(prior.REMAINING_CODES)


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          basis_sha256 TEXT NOT NULL, answer_sha256 TEXT NOT NULL,
          source_sha256 TEXT NOT NULL, revision_sha256 TEXT NOT NULL,
          model_id TEXT NOT NULL, model_digest TEXT NOT NULL,
          events_json TEXT NOT NULL, model_text TEXT NOT NULL,
          reply_json TEXT NOT NULL, remaining_json TEXT NOT NULL,
          roundtrip_seconds REAL NOT NULL, created_at TEXT NOT NULL,
          row_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS semantic_voltage_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'bound_voltage_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS semantic_voltage_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'bound_voltage_append_only');
          END;
        """)


def _payload(name: str, request_id: str, snapshot: dict,
             answer: dict, human: dict) -> dict:
    if name == TOOLS[0]:
        return {"requestId": request_id, "input": snapshot["input"],
                "unapprovedDraft": snapshot["draft"],
                "technicalHoldReason": snapshot["holdReason"],
                "nextChecks": snapshot["checks"]}
    if name == TOOLS[1]:
        return {"answerSha256": answer["answerSha256"],
                "evidenceKind": answer["evidenceKind"],
                "finding": answer["finding"],
                "physicalMeasurementVerified": False}
    if name == TOOLS[2]:
        return {"source": human["source"],
                "sourceSha256": human["sourceSha256"],
                "priorSourceSha256": human["priorSourceSha256"]}
    if name == TOOLS[3]:
        return {"decision": human["decision"], "reason": human["reason"],
                "revisionSha256": human["revisionSha256"],
                "sourceRangeScreened": human["sourceRangeScreened"],
                "distanceSignalCheckResolved": False,
                "physicalFitApproved": False}
    raise ValueError("unknown_tool")


def _event_chain(events: list[dict], run_id: str, request_id: str,
                 context: tuple) -> bool:
    _, snapshot, answer, human = context
    if len(events) != 5 or [e.get("kind") for e in events].count("tool_read") != 4:
        return False
    reads = events[:4]
    if set(e.get("toolName") for e in reads) != set(TOOLS):
        return False
    if any(e.get("runId") != run_id
           or e.get("outputSha256") != controller.digest(_payload(
            e["toolName"], request_id, snapshot, answer, human))
           or not isinstance(e.get("atUtc"), str)
           for e in reads):
        return False
    submission = events[4]
    return (submission.get("runId") == run_id
            and submission.get("kind") == "submission"
            and submission.get("toolName") == "submit_resolution"
            and submission.get("accepted") is True
            and submission.get("remainingCodes") == REMAINING
            and submission.get("readTools") == sorted(TOOLS)
            and isinstance(submission.get("atUtc"), str))


def _body(request_id: str, row_id: str, context: tuple, events: list[dict],
          model_text: str, seconds: float, created: str) -> dict:
    _, snapshot, answer, human = context
    remaining = checks.status(request_id)["remainingChecks"]
    if ([item["code"] for item in remaining] != REMAINING):
        raise ValueError("remaining_checks_changed")
    reply = prior._reply(human)
    semantic_review = model_text_guard.screen(
        model_text, human_decision=human["decision"], reply=reply,
        remaining_checks=remaining)
    return {
        "runId": row_id, "requestId": request_id,
        "basisSha256": snapshot["basisSha256"],
        "answerSha256": answer["answerSha256"],
        "sourceSha256": human["sourceSha256"],
        "toleranceRevisionSha256": human["revisionSha256"],
        "humanDecision": human["decision"], "humanActor": human["actor"],
        "modelId": controller.MODEL, "modelDigest": controller.DIGEST,
        "agentEvents": events, "modelText": model_text,
        "modelTextAdopted": False,
        "modelTextSemanticReview": semantic_review,
        "reply": reply, "remainingChecks": remaining,
        "replyOrigin": "verified_business_state_after_same_run_agent_tools",
        "apiAndToolRoundTripSeconds": seconds,
        "pureModelComputeSeconds": None, "costJpy": None,
        "createdAtUtc": created,
    }


def _read_unlocked(request_id: str, context: tuple | None = None) -> dict | None:
    with checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                         (request_id,)).fetchone()
    if row is None:
        return None
    context = context or prior._context(request_id)
    events = json.loads(row["events_json"])
    if not _event_chain(events, row["id"], request_id, context):
        raise ValueError("bound_agent_tool_chain_invalid")
    body = _body(request_id, row["id"], context, events, row["model_text"],
                 row["roundtrip_seconds"], row["created_at"])
    if (row["basis_sha256"] != body["basisSha256"]
            or row["answer_sha256"] != body["answerSha256"]
            or row["source_sha256"] != body["sourceSha256"]
            or row["revision_sha256"] != body["toleranceRevisionSha256"]
            or row["model_id"] != body["modelId"]
            or row["model_digest"] != body["modelDigest"]
            or row["events_json"] != controller.canonical(events)
            or row["reply_json"] != controller.canonical(body["reply"])
            or row["remaining_json"] != controller.canonical(body["remainingChecks"])
            or row["row_sha256"] != controller.digest(body)):
        raise ValueError("bound_reply_chain_invalid")
    return {**body, "rowSha256": row["row_sha256"],
            "status": "completed", "modelRunBound": True,
            "readyToReply": False, "customerSent": False,
            "quoteIssued": False, "orderRegistered": False}


def read(request_id: str) -> dict | None:
    if not checks.DB.exists():
        return None
    with checks.LOCK:
        return _read_unlocked(request_id)


async def _agent_work(model_url: str, run_id: str, request_id: str,
                      context: tuple) -> tuple[list[dict], str, float]:
    from agent_framework import Agent
    from agent_framework.openai import OpenAIChatCompletionClient
    from openai import AsyncOpenAI

    _, snapshot, answer, human = context
    events: list[dict] = []
    seen: set[str] = set()
    submitted = False

    def current() -> None:
        _, live_snapshot, live_answer, live_human = prior._context(request_id)
        if (live_snapshot["basisSha256"] != snapshot["basisSha256"]
                or live_answer["answerSha256"] != answer["answerSha256"]
                or live_human["revisionSha256"] != human["revisionSha256"]):
            raise RuntimeError("source_or_human_revision_changed")

    def make_read(name: str):
        def fn() -> str:
            """Read one saved synthetic resource with its current digest."""
            current()
            if name in seen:
                raise RuntimeError("duplicate_tool_read")
            payload = _payload(name, request_id, snapshot, answer, human)
            seen.add(name)
            events.append({"runId": run_id, "kind": "tool_read", "toolName": name,
                           "outputSha256": controller.digest(payload),
                           "atUtc": controller.now()})
            return controller.canonical(payload)
        fn.__name__ = name
        fn.__doc__ = {
            TOOLS[0]: "Read the saved request, draft and technical hold.",
            TOOLS[1]: "Read the synthetic abnormal 0.2V/5.2V observation.",
            TOOLS[2]: "Read version 2 of the synthetic connection source.",
            TOOLS[3]: "Read the saved human role's disposition and reason.",
        }[name]
        return fn

    def submit_resolution(remaining_codes_json: str) -> str:
        """Submit all six still-pending check codes as one JSON array string."""
        nonlocal submitted
        current()
        try:
            codes = json.loads(remaining_codes_json)
        except (TypeError, ValueError):
            codes = None
        accepted = not submitted and seen == set(TOOLS) and codes == REMAINING
        events.append({"runId": run_id, "kind": "submission", "toolName": "submit_resolution",
                       "remainingCodes": codes, "readTools": sorted(seen),
                       "accepted": accepted, "atUtc": controller.now()})
        if accepted:
            submitted = True
        return controller.canonical({"accepted": accepted,
                                     "reason": "all_sources_read" if accepted
                                     else "source_read_or_codes_missing"})

    client = OpenAIChatCompletionClient(
        model=controller.MODEL,
        async_client=AsyncOpenAI(api_key="local-ollama-dummy-key",
                                  base_url=model_url.rstrip("/") + "/v1",
                                  max_retries=0, timeout=90),
        function_invocation_configuration={"allow_concurrent_invocation": False,
                                           "max_iterations": 10,
                                           "max_function_calls": 12,
                                           "max_duration_seconds": 90})
    agent = Agent(client=client, name="BoundVoltageResolution",
                  instructions=(
                      "合成TS-40案件の新版接続資料を再読する。必ず"
                      "read_saved_case、read_abnormal_observation、"
                      "read_versioned_connection、read_human_dispositionを"
                      "各一回Toolで読み、最後にsubmit_resolutionへJSON配列文字列"
                      '["panel_wiring","device_capacity","distance_signal",'
                      '"converter_fit","formal_price","ship_feasibility"]を渡す。'
                      "5.2Vは名目5.0Vを超える。合成試験上限5.25V以内でも"
                      "現物適合は未確認。顧客送信・見積発行・受注登録はしない。"),
                  tools=[*(make_read(name) for name in TOOLS), submit_resolution])
    began = time.monotonic()
    response = await agent.run(
        "保存済み案件、異常値、新版資料、人役判断をToolで読み、残確認を提出してください。")
    seconds = round(time.monotonic() - began, 3)
    current()
    if not submitted or not _event_chain(events, run_id, request_id, context):
        raise RuntimeError("agent_tool_submission_incomplete")
    return events, response.text, seconds


def start(model_url: str, request_id: str, value: dict) -> tuple[int, dict]:
    if (set(value) != {"revisionSha256"}
            or not isinstance(value["revisionSha256"], str)
            or len(value["revisionSha256"]) != 64):
        return 422, {"error": "現行の人役判断revisionSha256を指定してください。"}
    with RUN_LOCK:
        try:
            context = prior._context(request_id)
        except KeyError:
            return 404, {"error": "案件がありません。"}
        except (ValueError, OSError, sqlite3.Error, controller.PacketIntegrityError):
            return 409, {"error": "合成資料・人役判断・未発行状態を照合できません。"}
        _, snapshot, answer, human = context
        if value["revisionSha256"] != human["revisionSha256"]:
            return 409, {"error": "指定した人役判断の版が現在の保存版と一致しません。"}
        try:
            existing = read(request_id)
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "保存済み返答の証拠を照合できません。"}
        if existing is not None:
            return 200, existing
        row_id = "VTRS-" + uuid4().hex[:12].upper()
        try:
            controller.preflight(model_url)
            events, model_text, seconds = asyncio.run(
                _agent_work(model_url, row_id, request_id, context))
            current = prior._context(request_id)
            if (current[1]["basisSha256"] != snapshot["basisSha256"]
                    or current[2]["answerSha256"] != answer["answerSha256"]
                    or current[3]["revisionSha256"] != human["revisionSha256"]):
                raise RuntimeError("source_or_human_revision_changed")
            if not _event_chain(events, row_id, request_id, current):
                raise RuntimeError("agent_tool_provenance_invalid")
        except Exception:
            return 409, {"error": "AgentのTool読取・提出・現行版を照合できず、返答を保存しませんでした。"}
        created = controller.now()
        try:
            body = _body(request_id, row_id, current, events, model_text,
                         seconds, created)
            with checks.LOCK, checks._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                latest = prior._context(request_id)
                if (latest[1]["basisSha256"] != snapshot["basisSha256"]
                        or latest[2]["answerSha256"] != answer["answerSha256"]
                        or latest[3]["revisionSha256"] != human["revisionSha256"]):
                    raise RuntimeError("source_or_human_revision_changed")
                db.execute(f"INSERT INTO {TABLE} VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (request_id, row_id, body["basisSha256"],
                            body["answerSha256"], body["sourceSha256"],
                            body["toleranceRevisionSha256"], body["modelId"],
                            body["modelDigest"], controller.canonical(events),
                            model_text, controller.canonical(body["reply"]),
                            controller.canonical(body["remainingChecks"]),
                            seconds, created, controller.digest(body)))
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            return 409, {"error": "保存直前に証拠が変わったため、返答を保存しませんでした。"}
        return 201, read(request_id)
