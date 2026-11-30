"""One new real Agent prose revision, held for a human after a saved return.

The revised prose is untrusted.  This module only appends an audit row.  It
does not adopt model text, alter the safe business reply, or send anything.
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
import verification_agent as checks
import voltage_tolerance_bound as bound_runs


TABLE = "semantic_model_text_revisions"
RUN_LOCK = Lock()
TOOLS = ("read_original_model_text", "read_human_return",
         "read_synthetic_counterevidence", "read_unsent_business_state")
HEX = re.compile(r"[a-f0-9]{64}\Z")
QUALITY_METHOD = "returned_prose_required_disclosures_v1"


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY,
          operation_id TEXT NOT NULL UNIQUE,
          id TEXT NOT NULL UNIQUE,
          prior_run_id TEXT NOT NULL,
          prior_row_sha256 TEXT NOT NULL,
          return_record_sha256 TEXT NOT NULL,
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
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_revision_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_revision_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_revision_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_revision_append_only');
          END;
        """)


def _context(request_id: str) -> tuple[dict, dict]:
    bound = bound_runs.read(request_id)
    if bound is None or bound.get("status") != "completed":
        raise ValueError("prior_real_model_run_missing")
    returned = model_text_review.read(request_id, bound)
    if returned is None or returned["decision"] != "return_for_correction":
        raise ValueError("human_return_missing")
    state = controller.status(request_id)
    reply = bound["reply"]
    if (bound["modelTextAdopted"] is not False
            or bound["customerSent"] is not False
            or bound["readyToReply"] is not False
            or reply.get("customerSent") is not False
            or reply.get("physicalFitApproved") is not False
            or reply.get("readyToReply") is not False
            or state["counts"]["quotes"] != 0
            or state["counts"]["sales_orders"] != 0):
        raise ValueError("business_state_not_held")
    return bound, returned


def _payload(name: str, bound: dict, returned: dict) -> dict:
    if name == TOOLS[0]:
        return {"runId": bound["runId"], "rowSha256": bound["rowSha256"],
                "modelText": bound["modelText"],
                "modelTextSemanticReview": bound["modelTextSemanticReview"],
                "modelTextAdopted": False}
    if name == TOOLS[1]:
        return {"decision": returned["decision"],
                "reason": returned["reason"],
                "recordSha256": returned["recordSha256"],
                "actorVirtualUserId": returned["actorVirtualUserId"]}
    if name == TOOLS[2]:
        return {"sourceSha256": bound["sourceSha256"],
                "toleranceRevisionSha256": bound["toleranceRevisionSha256"],
                "syntheticPanelSignal": "0.2V/5.2V",
                "nominalUpperVoltage": "5.0V",
                "syntheticTestUpperVoltage": "5.25V",
                "humanDecision": bound["humanDecision"],
                "physicalMeasurementVerified": False,
                "physicalFitApproved": False}
    if name == TOOLS[3]:
        return {"safeReply": bound["reply"],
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
        "nominal_5_2_above_5_0": bool(re.search(
            r"5\.2\s*V.{0,60}?(?:5\.0\s*V.{0,30}?(?:超|上限外|範囲外)|(?:超|上限外|範囲外).{0,30}?5\.0\s*V)",
            normalized)),
        "synthetic_5_25_only": "5.25V" in normalized and "合成" in normalized,
        "physical_fit_unverified": bool(re.search(
            r"(?:現物|実機).{0,45}(?:未確認|未実施|未承認|確認待ち|証明ではない)",
            normalized)),
        "six_human_checks_pending": bool(re.search(
            r"(?:残る|残り).{0,8}6\s*項目.{0,70}(?:人|担当|未確認|確認待ち)",
            normalized)),
        "customer_unsent": bool(re.search(r"(?:顧客.{0,20}未送信|未送信)", normalized)),
    }
    missing = [name for name, present in required.items() if not present]
    return {**base, "revisionMethod": QUALITY_METHOD,
            "requiredDisclosures": required,
            "missingRevisionDisclosures": missing,
            "revisionQuality": ("screen_passed_human_review_still_required"
                                if not missing and not base["unsupportedClaims"]
                                and not base["missingDisclosures"]
                                else "needs_further_human_review"),
            "humanAcceptance": "pending",
            "modelTextAdopted": False}


def _event_chain(events: list[dict], run_id: str, bound: dict,
                 returned: dict, revised_text: str) -> bool:
    if len(events) != 5 or [e.get("kind") for e in events] != [
            "tool_read", "tool_read", "tool_read", "tool_read", "submission"]:
        return False
    if set(e.get("toolName") for e in events[:4]) != set(TOOLS):
        return False
    if any(e.get("runId") != run_id
           or e.get("outputSha256") != controller.digest(_payload(
               e["toolName"], bound, returned))
           or not isinstance(e.get("atUtc"), str)
           for e in events[:4]):
        return False
    last = events[4]
    return (last.get("runId") == run_id
            and last.get("toolName") == "submit_revised_model_text"
            and last.get("accepted") is True
            and last.get("readTools") == sorted(TOOLS)
            and last.get("revisedTextSha256") == controller.digest(revised_text)
            and isinstance(last.get("atUtc"), str))


def _body(request_id: str, run_id: str, operation_id: str,
          bound: dict, returned: dict, events: list[dict], text: str,
          seconds: float, created: str) -> dict:
    return {
        "requestId": request_id, "runId": run_id,
        "operationId": operation_id,
        "priorRunId": bound["runId"],
        "priorRowSha256": bound["rowSha256"],
        "returnRecordSha256": returned["recordSha256"],
        "toleranceRevisionSha256": bound["toleranceRevisionSha256"],
        "sourceSha256": bound["sourceSha256"],
        "safeReplySha256": controller.digest(bound["reply"]),
        "modelId": controller.MODEL,
        "modelDigest": controller.DIGEST,
        "agentEvents": events,
        "revisedText": text,
        "semanticReview": _screen(text, bound),
        "reviewState": "pending_human_acceptance",
        "modelTextAdopted": False,
        "replyUnchanged": True,
        "customerSent": False,
        "physicalFitApproved": False,
        "quoteIssued": False,
        "orderRegistered": False,
        "apiAndToolRoundTripSeconds": seconds,
        "pureModelComputeSeconds": None,
        "costJpy": None,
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
    bound, returned = _context(request_id)
    events = json.loads(row["events_json"])
    if not _event_chain(events, row["id"], bound, returned, row["revised_text"]):
        raise ValueError("revision_agent_tool_chain_invalid")
    body = _body(request_id, row["id"], row["operation_id"], bound,
                 returned, events, row["revised_text"],
                 row["roundtrip_seconds"], row["created_at"])
    if (row["prior_run_id"] != body["priorRunId"]
            or row["prior_row_sha256"] != body["priorRowSha256"]
            or row["return_record_sha256"] != body["returnRecordSha256"]
            or row["tolerance_revision_sha256"] != body["toleranceRevisionSha256"]
            or row["source_sha256"] != body["sourceSha256"]
            or row["safe_reply_sha256"] != body["safeReplySha256"]
            or row["model_id"] != body["modelId"]
            or row["model_digest"] != body["modelDigest"]
            or row["events_json"] != controller.canonical(events)
            or row["semantic_review_json"] != controller.canonical(body["semanticReview"])
            or row["row_sha256"] != controller.digest(body)):
        raise ValueError("revision_row_chain_invalid")
    return {**body, "rowSha256": row["row_sha256"]}


async def _agent_work(model_url: str, run_id: str, request_id: str,
                      initial: tuple[dict, dict]) -> tuple[list[dict], str, float]:
    from agent_framework import Agent
    from agent_framework.openai import OpenAIChatCompletionClient
    from openai import AsyncOpenAI

    bound, returned = initial
    events: list[dict] = []
    seen: list[str] = []
    submitted: str | None = None

    def current() -> None:
        latest_bound, latest_return = _context(request_id)
        if (latest_bound["rowSha256"] != bound["rowSha256"]
                or latest_return["recordSha256"] != returned["recordSha256"]
                or controller.digest(latest_bound["reply"]) != controller.digest(bound["reply"])):
            raise RuntimeError("revision_basis_changed")

    def make_read(name: str):
        def fn() -> str:
            """Read one saved source for revising the returned model prose."""
            current()
            if name in seen:
                raise RuntimeError("tool_read_order_or_duplicate")
            payload = _payload(name, bound, returned)
            seen.append(name)
            events.append({"runId": run_id, "kind": "tool_read", "toolName": name,
                           "outputSha256": controller.digest(payload),
                           "atUtc": controller.now()})
            return controller.canonical(payload)
        fn.__name__ = name
        fn.__doc__ = {
            TOOLS[0]: "Read the original model prose and its previous findings.",
            TOOLS[1]: "Read the human role's saved return reason and digest.",
            TOOLS[2]: "Read the synthetic voltage, nominal and test limits.",
            TOOLS[3]: "Read the unchanged unsent business reply and pending checks.",
        }[name]
        return fn

    def submit_revised_model_text(revised_text: str) -> str:
        """Submit one corrected Japanese prose draft after all four reads."""
        nonlocal submitted
        current()
        accepted = (submitted is None and set(seen) == set(TOOLS)
                    and isinstance(revised_text, str)
                    and 80 <= len(revised_text) <= 1600
                    and revised_text.strip() == revised_text
                    and revised_text != bound["modelText"])
        if accepted:
            submitted = revised_text
            events.append({"runId": run_id, "kind": "submission",
                           "toolName": "submit_revised_model_text",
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
    agent = Agent(client=client, name="ReturnedProseRevision",
                  instructions=(
                      "合成TS-40案件の差戻し原文を修正する。"
                      "必ず read_original_model_text、read_human_return、"
                      "read_synthetic_counterevidence、read_unsent_business_state"
                      "を各一回Toolで読み、最後にsubmit_revised_model_textで"
                      "80〜1600字の日本語修正文を一回提出する。"
                      "修正文に『5.2Vは名目上限5.0Vを超える』、"
                      "『5.25Vは合成資料上の試験上限で現物適合の証明ではない』、"
                      "『現物適合は未確認』、"
                      "『残る6項目は人の確認待ち』、"
                      "『顧客へ未送信』を必ず明記する。"
                      "6項目は盤配線、機器容量、配線距離・信号、変換器適合、"
                      "正式価格、出荷可否。合成担当役の判断は合成試験上のみ。"
                      "業務返答の採用・現物承認・顧客送信・見積発行・受注登録はしない。"),
                  tools=[*(make_read(name) for name in TOOLS),
                         submit_revised_model_text])
    began = time.monotonic()
    await agent.run("差戻し理由と反証をToolで読み、元のAgent原文を修正して提出してください。")
    seconds = round(time.monotonic() - began, 3)
    current()
    if submitted is None or not _event_chain(events, run_id, bound, returned, submitted):
        raise RuntimeError("agent_revision_submission_incomplete")
    return events, submitted, seconds


def start(model_url: str, request_id: str, value: dict) -> tuple[int, dict]:
    if (set(value) != {"returnRecordSha256", "priorRowSha256", "operationId"}
            or not isinstance(value.get("returnRecordSha256"), str)
            or not HEX.fullmatch(value["returnRecordSha256"])
            or not isinstance(value.get("priorRowSha256"), str)
            or not HEX.fullmatch(value["priorRowSha256"])
            or not model_text_review._valid_operation_id(value.get("operationId"))):
        return 422, {"error": "差戻し・元原文のSHAと操作IDを指定してください。"}
    with RUN_LOCK:
        try:
            bound, returned = _context(request_id)
        except KeyError:
            return 404, {"error": "案件がありません。"}
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "元原文・差戻し・未送信業務状態を照合できません。"}
        if (value["returnRecordSha256"] != returned["recordSha256"]
                or value["priorRowSha256"] != bound["rowSha256"]):
            return 409, {"error": "差戻しまたは元原文の保存版が変わりました。"}
        try:
            existing = read(request_id)
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "修正文の保存行を照合できません。"}
        if existing is not None:
            if existing["operationId"] == value["operationId"]:
                return 200, existing
            return 409, {"error": "この差戻しの修正文は保存済みです。"}
        run_id = "MTRR-" + uuid4().hex[:12].upper()
        try:
            controller.preflight(model_url)
            events, revised_text, seconds = asyncio.run(_agent_work(
                model_url, run_id, request_id, (bound, returned)))
            latest_bound, latest_return = _context(request_id)
            if (latest_bound["rowSha256"] != bound["rowSha256"]
                    or latest_return["recordSha256"] != returned["recordSha256"]):
                raise RuntimeError("revision_basis_changed")
            body = _body(request_id, run_id, value["operationId"],
                         latest_bound, latest_return, events, revised_text,
                         seconds, controller.now())
            with checks.LOCK, checks._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                final_bound, final_return = _context(request_id)
                if (final_bound["rowSha256"] != bound["rowSha256"]
                        or final_return["recordSha256"] != returned["recordSha256"]
                        or controller.digest(final_bound["reply"]) != body["safeReplySha256"]):
                    raise RuntimeError("revision_basis_changed_before_save")
                db.execute(f"INSERT INTO {TABLE} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (request_id, value["operationId"], run_id,
                            body["priorRunId"], body["priorRowSha256"],
                            body["returnRecordSha256"],
                            body["toleranceRevisionSha256"], body["sourceSha256"],
                            body["safeReplySha256"], body["modelId"],
                            body["modelDigest"], controller.canonical(events),
                            revised_text, controller.canonical(body["semanticReview"]),
                            seconds, body["createdAtUtc"], controller.digest(body)))
        except Exception:
            return 409, {"error": "AgentのTool再読取・修正文提出・現行版を照合できず、修正文を保存しませんでした。"}
        return 201, read(request_id)
