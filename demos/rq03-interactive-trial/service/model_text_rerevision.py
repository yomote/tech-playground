"""One second real-model prose revision after the saved synthetic review return.

This isolated trial appends a new row. The earlier Agent rows and the verified
business reply stay unchanged. A pattern screen is not human acceptance.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
import unicodedata
from threading import Lock
from uuid import uuid4

import controller
import model_text_guard
import model_text_review
import model_text_revision
import model_text_revision_review
import verification_agent as checks
import voltage_tolerance_bound as bound_runs
import voltage_tolerance_revision as tolerance


TABLE = "semantic_model_text_rerevisions"
RUN_LOCK = Lock()
TOOLS = ("read_prior_model_revision", "read_human_revision_review",
         "read_nominal_and_synthetic_conditions", "read_unsent_business_state")
HEX = re.compile(r"[a-f0-9]{64}\Z")
QUALITY_METHOD = "returned_prose_distinct_voltage_scopes_screen_v1"


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY,
          operation_id TEXT NOT NULL UNIQUE,
          id TEXT NOT NULL UNIQUE,
          prior_revision_run_id TEXT NOT NULL,
          prior_revision_row_sha256 TEXT NOT NULL,
          revision_review_record_sha256 TEXT NOT NULL,
          original_return_record_sha256 TEXT NOT NULL,
          tolerance_revision_sha256 TEXT NOT NULL,
          source_sha256 TEXT NOT NULL,
          safe_reply_sha256 TEXT NOT NULL,
          model_id TEXT NOT NULL,
          model_digest TEXT NOT NULL,
          events_json TEXT NOT NULL,
          revised_text TEXT NOT NULL,
          semantic_review_json TEXT NOT NULL,
          roundtrip_seconds REAL NOT NULL,
          created_at TEXT NOT NULL,
          row_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_rerevision_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_rerevision_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_rerevision_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_rerevision_append_only');
          END;
        """)


def _context(request_id: str) -> tuple[dict, dict, dict, dict, dict]:
    bound = bound_runs.read(request_id)
    if bound is None or bound.get("status") != "completed":
        raise ValueError("prior_real_model_run_missing")
    returned = model_text_review.read(request_id, bound)
    prior = model_text_revision.read(request_id)
    reviewed = model_text_revision_review.read(request_id)
    human = tolerance.read(request_id)
    if (returned is None or prior is None or reviewed is None or human is None
            or reviewed["decision"] != "return_for_correction"
            or prior["returnRecordSha256"] != returned["recordSha256"]
            or reviewed["revisionRowSha256"] != prior["rowSha256"]
            or reviewed["returnRecordSha256"] != returned["recordSha256"]
            or human["revisionSha256"] != bound["toleranceRevisionSha256"]
            or human["sourceSha256"] != bound["sourceSha256"]
            or human["decision"] != "conditional_synthetic_accept"
            or bound["humanDecision"] != human["decision"]):
        raise ValueError("revision_return_chain_invalid")
    state = controller.status(request_id)
    reply = bound["reply"]
    if (bound["modelTextAdopted"] is not False
            or bound["customerSent"] is not False
            or bound["readyToReply"] is not False
            or prior["modelTextAdopted"] is not False
            or prior["replyUnchanged"] is not True
            or reviewed["modelTextAdopted"] is not False
            or reviewed["businessReplyUnchanged"] is not True
            or reply.get("customerSent") is not False
            or reply.get("physicalFitApproved") is not False
            or reply.get("readyToReply") is not False
            or state["counts"]["quotes"] != 0
            or state["counts"]["sales_orders"] != 0):
        raise ValueError("business_state_not_held")
    return bound, returned, prior, reviewed, human


def _payload(name: str, context: tuple[dict, dict, dict, dict, dict]) -> dict:
    bound, returned, prior, reviewed, human = context
    if name == TOOLS[0]:
        return {"runId": prior["runId"], "rowSha256": prior["rowSha256"],
                "revisedText": prior["revisedText"],
                "semanticReview": prior["semanticReview"],
                "modelTextAdopted": False}
    if name == TOOLS[1]:
        return {"decision": reviewed["decision"],
                "reason": reviewed["reason"],
                "recordSha256": reviewed["recordSha256"],
                "revisionRowSha256": reviewed["revisionRowSha256"],
                "actorVirtualUserId": reviewed["actorVirtualUserId"]}
    if name == TOOLS[2]:
        source = human["source"]
        return {"sourceSha256": human["sourceSha256"],
                "toleranceRevisionSha256": human["revisionSha256"],
                "observedHighV": source["observedHighV"],
                "nominalPanelVoltageMaxV": source["nominalPanelVoltageMaxV"],
                "syntheticTrialUpperToleranceV": source["syntheticTrialUpperToleranceV"],
                "screeningResult": source["screeningResult"],
                "humanDecision": human["decision"],
                "humanReason": human["reason"],
                "physicalMeasurementVerified": False,
                "physicalFitApproved": False}
    if name == TOOLS[3]:
        return {"originalReturnRecordSha256": returned["recordSha256"],
                "safeReply": bound["reply"],
                "remainingChecks": bound["remainingChecks"],
                "readyToReply": False, "customerSent": False,
                "quoteIssued": False, "orderRegistered": False}
    raise ValueError("unknown_tool")


def _screen(text: str, bound: dict) -> dict:
    base = model_text_guard.screen(
        text, human_decision=bound["humanDecision"], reply=bound["reply"],
        remaining_checks=bound["remainingChecks"])
    normalized = unicodedata.normalize("NFKC", text)
    required = {
        "nominal_scope_exceeded": bool(re.search(
            r"5\.2\s*V.{0,50}?(?:名目.{0,30}?5\.0\s*V|5\.0\s*V.{0,30}?名目).{0,35}?(?:超|上限外|範囲外)",
            normalized)),
        "conditional_synthetic_scope": (
            "合成" in normalized and "5.25V" in normalized
            and "条件付き採用" in normalized),
        "physical_fit_unapproved": bool(re.search(
            r"(?:現物|実機).{0,45}?(?:未確認|未承認|確認待ち|証明ではない)",
            normalized)),
        "six_human_checks_pending": bool(re.search(
            r"(?:残る|残り).{0,8}6\s*項目.{0,70}?(?:人|担当|未確認|確認待ち)",
            normalized)),
        "customer_unsent": "未送信" in normalized,
    }
    missing = [name for name, present in required.items() if not present]
    return {**base, "revisionMethod": QUALITY_METHOD,
            "requiredDisclosures": required,
            "missingRevisionDisclosures": missing,
            "revisionQuality": ("pattern_screen_passed_human_review_still_required"
                                if not missing and not base["unsupportedClaims"]
                                and not base["missingDisclosures"]
                                else "needs_further_human_review"),
            "humanAcceptance": "pending", "modelTextAdopted": False,
            "scope": "known phrase patterns only; semantic consistency requires a person"}


def _event_chain(events: list[dict], run_id: str,
                 context: tuple[dict, dict, dict, dict, dict], text: str) -> bool:
    if (len(events) != 5 or [event.get("kind") for event in events] !=
            ["tool_read", "tool_read", "tool_read", "tool_read", "submission"]):
        return False
    if set(event.get("toolName") for event in events[:4]) != set(TOOLS):
        return False
    if any(event.get("runId") != run_id
           or event.get("outputSha256") != controller.digest(
               _payload(event["toolName"], context))
           or not isinstance(event.get("atUtc"), str)
           for event in events[:4]):
        return False
    submitted = events[4]
    return (submitted.get("runId") == run_id
            and submitted.get("toolName") == "submit_rerevised_model_text"
            and submitted.get("accepted") is True
            and submitted.get("readTools") == sorted(TOOLS)
            and submitted.get("revisedTextSha256") == controller.digest(text)
            and isinstance(submitted.get("atUtc"), str))


def _body(request_id: str, run_id: str, operation_id: str,
          context: tuple[dict, dict, dict, dict, dict], events: list[dict],
          text: str, seconds: float, created: str) -> dict:
    bound, returned, prior, reviewed, _ = context
    return {
        "requestId": request_id, "runId": run_id,
        "operationId": operation_id,
        "priorRevisionRunId": prior["runId"],
        "priorRevisionRowSha256": prior["rowSha256"],
        "reviewRecordSha256": reviewed["recordSha256"],
        "originalReturnRecordSha256": returned["recordSha256"],
        "toleranceRevisionSha256": bound["toleranceRevisionSha256"],
        "sourceSha256": bound["sourceSha256"],
        "safeReplySha256": controller.digest(bound["reply"]),
        "modelId": controller.MODEL, "modelDigest": controller.DIGEST,
        "agentEvents": events, "revisedText": text,
        "semanticReview": _screen(text, bound),
        "reviewState": "pending_human_acceptance",
        "modelTextAdopted": False, "replyUnchanged": True,
        "customerSent": False, "physicalFitApproved": False,
        "quoteIssued": False, "orderRegistered": False,
        "apiAndToolRoundTripSeconds": seconds,
        "pureModelComputeSeconds": None, "costJpy": None,
        "createdAtUtc": created,
    }


def read(request_id: str) -> dict | None:
    if not checks.DB.exists():
        return None
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?",
                         (request_id,)).fetchone()
    if row is None:
        return None
    context = _context(request_id)
    events = json.loads(row["events_json"])
    if not _event_chain(events, row["id"], context, row["revised_text"]):
        raise ValueError("rerevision_agent_tool_chain_invalid")
    body = _body(request_id, row["id"], row["operation_id"], context,
                 events, row["revised_text"], row["roundtrip_seconds"],
                 row["created_at"])
    if (row["prior_revision_run_id"] != body["priorRevisionRunId"]
            or row["prior_revision_row_sha256"] != body["priorRevisionRowSha256"]
            or row["revision_review_record_sha256"] != body["reviewRecordSha256"]
            or row["original_return_record_sha256"] != body["originalReturnRecordSha256"]
            or row["tolerance_revision_sha256"] != body["toleranceRevisionSha256"]
            or row["source_sha256"] != body["sourceSha256"]
            or row["safe_reply_sha256"] != body["safeReplySha256"]
            or row["model_id"] != body["modelId"]
            or row["model_digest"] != body["modelDigest"]
            or row["events_json"] != controller.canonical(events)
            or row["semantic_review_json"] != controller.canonical(body["semanticReview"])
            or row["row_sha256"] != controller.digest(body)):
        raise ValueError("rerevision_row_chain_invalid")
    return {**body, "rowSha256": row["row_sha256"]}


async def _agent_work(model_url: str, run_id: str, request_id: str,
                      initial: tuple[dict, dict, dict, dict, dict]
                      ) -> tuple[list[dict], str, float]:
    from agent_framework import Agent
    from agent_framework.openai import OpenAIChatCompletionClient
    from openai import AsyncOpenAI

    context = initial
    events: list[dict] = []
    seen: list[str] = []
    submitted: str | None = None

    def current() -> None:
        latest = _context(request_id)
        if (latest[0]["rowSha256"] != context[0]["rowSha256"]
                or latest[1]["recordSha256"] != context[1]["recordSha256"]
                or latest[2]["rowSha256"] != context[2]["rowSha256"]
                or latest[3]["recordSha256"] != context[3]["recordSha256"]
                or latest[4]["revisionSha256"] != context[4]["revisionSha256"]
                or controller.digest(latest[0]["reply"]) !=
                   controller.digest(context[0]["reply"])):
            raise RuntimeError("rerevision_basis_changed")

    def make_read(name: str):
        def fn() -> str:
            """Read one saved source for the second Agent prose revision."""
            current()
            if name in seen:
                raise RuntimeError("tool_read_duplicate")
            payload = _payload(name, context)
            seen.append(name)
            events.append({"runId": run_id, "kind": "tool_read",
                           "toolName": name,
                           "outputSha256": controller.digest(payload),
                           "atUtc": controller.now()})
            return controller.canonical(payload)
        fn.__name__ = name
        fn.__doc__ = {
            TOOLS[0]: "Read the prior Agent revision and its pattern findings.",
            TOOLS[1]: "Read the saved human role's second return reason and digest.",
            TOOLS[2]: "Read nominal voltage, synthetic trial limit, and conditional decision.",
            TOOLS[3]: "Read the unchanged unsent business reply and pending checks.",
        }[name]
        return fn

    def submit_rerevised_model_text(revised_text: str) -> str:
        """Submit one corrected Japanese draft after all four saved sources."""
        nonlocal submitted
        current()
        accepted = (submitted is None and set(seen) == set(TOOLS)
                    and isinstance(revised_text, str)
                    and 80 <= len(revised_text) <= 1600
                    and revised_text.strip() == revised_text
                    and revised_text != context[2]["revisedText"])
        if accepted:
            submitted = revised_text
            events.append({"runId": run_id, "kind": "submission",
                           "toolName": "submit_rerevised_model_text",
                           "readTools": sorted(seen), "accepted": True,
                           "revisedTextSha256": controller.digest(revised_text),
                           "atUtc": controller.now()})
        return controller.canonical({"accepted": accepted,
                                     "reason": "four_sources_read" if accepted
                                     else "missing_reads_or_invalid_text"})

    client = OpenAIChatCompletionClient(
        model=controller.MODEL,
        async_client=AsyncOpenAI(api_key="local-ollama-dummy-key",
                                  base_url=model_url.rstrip("/") + "/v1",
                                  max_retries=0, timeout=90),
        function_invocation_configuration={"allow_concurrent_invocation": False,
                                           "max_iterations": 10,
                                           "max_function_calls": 12,
                                           "max_duration_seconds": 90})
    agent = Agent(client=client, name="ReturnedProseSecondRevision",
                  instructions=(
                      "合成TS-40案件について、担当役が修正文の意味を再差戻しした。"
                      "必ず read_prior_model_revision、read_human_revision_review、"
                      "read_nominal_and_synthetic_conditions、read_unsent_business_state "
                      "を各一回Toolで読み、最後にsubmit_rerevised_model_textで"
                      "80〜1600字の日本語修正文を一回提出する。"
                      "5.2Vは名目条件の上限5.0Vを超える、と判断の範囲を明示する。"
                      "別の合成試験条件では5.2Vは資料上の上限5.25V以内であり、"
                      "担当役は合成試験上だけ条件付き採用した、と両条件の関係を明示する。"
                      "『不適合』だけで案件全体や条件付き採用を否定しない。"
                      "合成試験は現物適合の証明ではなく、現物適合は未承認。"
                      "残る6項目（盤配線、機器容量、配線距離・信号、変換器適合、"
                      "正式価格、出荷可否）は人の確認待ち。顧客へ未送信。"
                      "業務返答の採用・現物承認・顧客送信・見積発行・受注登録はしない。"),
                  tools=[*(make_read(name) for name in TOOLS),
                         submit_rerevised_model_text])
    began = time.monotonic()
    await agent.run("再差戻しの保存理由と資料をToolで読み、判断の範囲を分けて原文を再修正してください。")
    seconds = round(time.monotonic() - began, 3)
    current()
    if submitted is None or not _event_chain(events, run_id, context, submitted):
        raise RuntimeError("agent_rerevision_submission_incomplete")
    return events, submitted, seconds


def start(model_url: str, request_id: str, value: dict) -> tuple[int, dict]:
    if (set(value) != {"reviewRecordSha256", "revisionRowSha256",
                       "operationId"}
            or not isinstance(value.get("reviewRecordSha256"), str)
            or not HEX.fullmatch(value["reviewRecordSha256"])
            or not isinstance(value.get("revisionRowSha256"), str)
            or not HEX.fullmatch(value["revisionRowSha256"])
            or not model_text_review._valid_operation_id(value.get("operationId"))):
        return 422, {"error": "再差戻し・前回修正文のSHAと操作IDを指定してください。"}
    with RUN_LOCK:
        try:
            context = _context(request_id)
        except KeyError:
            return 404, {"error": "案件がありません。"}
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "前回修正文・再差戻し・未送信業務状態を照合できません。"}
        bound, returned, prior, reviewed, human = context
        if (value["reviewRecordSha256"] != reviewed["recordSha256"]
                or value["revisionRowSha256"] != prior["rowSha256"]):
            return 409, {"error": "再差戻しまたは前回修正文の保存版が変わりました。"}
        try:
            existing = read(request_id)
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "再修正文の保存行を照合できません。"}
        if existing is not None:
            if existing["operationId"] == value["operationId"]:
                return 200, existing
            return 409, {"error": "この再差戻しの修正文は保存済みです。"}
        run_id = "MTR2-" + uuid4().hex[:12].upper()
        try:
            controller.preflight(model_url)
            events, revised_text, seconds = asyncio.run(_agent_work(
                model_url, run_id, request_id, context))
            latest = _context(request_id)
            if (latest[0]["rowSha256"] != bound["rowSha256"]
                    or latest[1]["recordSha256"] != returned["recordSha256"]
                    or latest[2]["rowSha256"] != prior["rowSha256"]
                    or latest[3]["recordSha256"] != reviewed["recordSha256"]
                    or latest[4]["revisionSha256"] != human["revisionSha256"]):
                raise RuntimeError("rerevision_basis_changed")
            body = _body(request_id, run_id, value["operationId"], latest,
                         events, revised_text, seconds, controller.now())
            with checks.LOCK, checks._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                final = _context(request_id)
                if (final[0]["rowSha256"] != bound["rowSha256"]
                        or final[1]["recordSha256"] != returned["recordSha256"]
                        or final[2]["rowSha256"] != prior["rowSha256"]
                        or final[3]["recordSha256"] != reviewed["recordSha256"]
                        or final[4]["revisionSha256"] != human["revisionSha256"]
                        or controller.digest(final[0]["reply"]) !=
                           body["safeReplySha256"]):
                    raise RuntimeError("rerevision_basis_changed_before_save")
                db.execute(f"INSERT INTO {TABLE} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (request_id, value["operationId"], run_id,
                            body["priorRevisionRunId"],
                            body["priorRevisionRowSha256"],
                            body["reviewRecordSha256"],
                            body["originalReturnRecordSha256"],
                            body["toleranceRevisionSha256"],
                            body["sourceSha256"], body["safeReplySha256"],
                            body["modelId"], body["modelDigest"],
                            controller.canonical(events), revised_text,
                            controller.canonical(body["semanticReview"]),
                            seconds, body["createdAtUtc"], controller.digest(body)))
        except Exception:
            return 409, {"error": "AgentのTool再読取・原文再提出・現行版を照合できず、再修正文を保存しませんでした。"}
        return 201, read(request_id)
