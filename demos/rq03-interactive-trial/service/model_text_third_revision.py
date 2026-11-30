"""One real-model draft after the second synthetic human wording return.

This isolated experiment records Tool reads and one new prose row. Neither a
pattern screen nor this row adopts the prose or changes the verified reply.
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
import model_text_rerevision
import model_text_rerevision_review
import verification_agent as checks


TABLE = "semantic_model_text_third_revisions"
CASE_ID = "RFQ-NEW-9987F03F7C21"
SECOND_RETURN_SHA = "1eea3c7cce63e71119344e75c66332f4e4fc9d8974698739055d0a135a5ee221"
TOOLS = (
    "read_second_human_return",
    "read_prior_agent_draft",
    "read_six_checks_and_business_state",
    "read_voltage_scope_and_sources",
)
RUN_LOCK = Lock()
HEX = re.compile(r"[a-f0-9]{64}\Z")
QUALITY_METHOD = "six_categories_and_role_split_phrase_screen_v1"
TECHNICAL = ("panel_wiring", "device_capacity", "distance_signal", "converter_fit")
SALES = ("formal_price", "ship_feasibility")
SIX_CHECKS = (
    {"code": "panel_wiring", "label": "盤配線", "owner": "technical"},
    {"code": "device_capacity", "label": "機器容量", "owner": "technical"},
    {"code": "distance_signal", "label": "配線距離・信号品質", "owner": "technical"},
    {"code": "converter_fit", "label": "変換器適合", "owner": "technical"},
    {"code": "formal_price", "label": "正式価格", "owner": "sales"},
    {"code": "ship_feasibility", "label": "出荷可否", "owner": "sales"},
)


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY,
          operation_id TEXT NOT NULL UNIQUE,
          id TEXT NOT NULL UNIQUE,
          prior_rerevision_row_sha256 TEXT NOT NULL,
          second_return_record_sha256 TEXT NOT NULL,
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
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_third_revision_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_third_revision_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_third_revision_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_third_revision_append_only');
          END;
        """)


def _context(request_id: str) -> tuple[dict, dict, dict]:
    if request_id != CASE_ID:
        raise ValueError("third_revision_case_not_selected")
    earlier = model_text_rerevision._context(request_id)
    bound = earlier[0]
    prior = model_text_rerevision.read(request_id)
    returned = model_text_rerevision_review.read(request_id)
    if (prior is None or returned is None
            or returned["recordSha256"] != SECOND_RETURN_SHA
            or returned["rerevisionRowSha256"] != prior["rowSha256"]
            or returned["decision"] != "return_for_correction"
            or returned["reviewScope"] != "synthetic_prose_only"
            or prior["reviewState"] != "pending_human_acceptance"
            or prior["modelTextAdopted"] is not False
            or returned["modelTextAdopted"] is not False
            or returned["businessReplyUnchanged"] is not True
            or bound["modelTextAdopted"] is not False
            or bound["customerSent"] is not False
            or bound["readyToReply"] is not False
            or bound["reply"].get("customerSent") is not False
            or bound["reply"].get("physicalFitApproved") is not False
            or controller.status(request_id)["counts"]["quotes"] != 0
            or controller.status(request_id)["counts"]["sales_orders"] != 0):
        raise ValueError("second_return_or_business_state_invalid")
    return bound, prior, returned


def _payload(name: str, context: tuple[dict, dict, dict]) -> dict:
    bound, prior, returned = context
    if name == TOOLS[0]:
        return {
            "decision": returned["decision"],
            "reason": returned["reason"],
            "recordSha256": returned["recordSha256"],
            "rerevisionRowSha256": returned["rerevisionRowSha256"],
            "actorVirtualUserId": returned["actorVirtualUserId"],
            "reviewScope": returned["reviewScope"],
        }
    if name == TOOLS[1]:
        return {
            "runId": prior["runId"], "rowSha256": prior["rowSha256"],
            "revisedText": prior["revisedText"],
            "semanticReview": prior["semanticReview"],
            "modelTextAdopted": False,
        }
    if name == TOOLS[2]:
        return {
            "canonicalSixChecks": SIX_CHECKS,
            "technicalCheckCodes": TECHNICAL,
            "salesCheckCodes": SALES,
            "remainingChecks": bound["remainingChecks"],
            "safeReply": bound["reply"],
            "safeReplySha256": controller.digest(bound["reply"]),
            "customerSent": False, "physicalFitApproved": False,
            "quoteIssued": False, "orderRegistered": False,
        }
    if name == TOOLS[3]:
        human = model_text_rerevision._context(bound["requestId"])[4]
        source = human["source"]
        return {
            "sourceSha256": human["sourceSha256"],
            "toleranceRevisionSha256": human["revisionSha256"],
            "observedHighV": source["observedHighV"],
            "nominalPanelVoltageMaxV": source["nominalPanelVoltageMaxV"],
            "syntheticTrialUpperToleranceV": source["syntheticTrialUpperToleranceV"],
            "humanDecision": human["decision"],
            "physicalMeasurementVerified": False,
            "physicalFitApproved": False,
        }
    raise ValueError("unknown_tool")


def _screen(text: str, bound: dict) -> dict:
    base = model_text_guard.screen(
        text, human_decision=bound["humanDecision"], reply=bound["reply"],
        remaining_checks=bound["remainingChecks"])
    normalized = unicodedata.normalize("NFKC", text)
    compact = re.sub(r"\s+", "", normalized)
    # A narrow format check makes the six categories visible and auditable.
    # It cannot establish that the prose is commercially or technically true.
    technical = re.search(
        r"技術(?:担当|確認|側)?.{0,35}?"
        r"1[.、:：)）]?盤配線.{0,15}?"
        r"2[.、:：)）]?機器容量.{0,15}?"
        r"3[.、:：)）]?配線距離[・と/／]信号品質.{0,15}?"
        r"4[.、:：)）]?変換器適合", compact)
    sales = re.search(
        r"営業(?:担当|確認|側)?.{0,35}?"
        r"5[.、:：)）]?正式価格.{0,15}?"
        r"6[.、:：)）]?出荷可否", compact)
    required = {
        "technical_four_explicit_categories": bool(technical),
        "sales_two_explicit_categories": bool(sales),
        "one_distance_and_signal_category": "3配線距離・信号品質" in re.sub(r"[.、:：)）]", "", compact),
        "nominal_5_0_exceeded": bool(re.search(r"5\.2V.{0,55}?5\.0V.{0,35}?(?:超|上限外|範囲外)", compact)),
        "synthetic_5_25_conditional": ("合成" in compact and "5.25V" in compact
                                      and "条件付き採用" in compact),
        "physical_fit_unapproved": bool(re.search(
            r"(?:現物|実機).{0,45}?(?:未確認|未承認|確認待ち|証明ではない)", compact)),
        "customer_unsent": "未送信" in compact,
    }
    missing = [name for name, found in required.items() if not found]
    return {
        **base, "revisionMethod": QUALITY_METHOD,
        "requiredDisclosures": required,
        "missingRevisionDisclosures": missing,
        "revisionQuality": (
            "pattern_screen_passed_human_review_still_required"
            if not missing and not base["unsupportedClaims"]
            and not base["missingDisclosures"]
            else "needs_further_human_review"
        ),
        "humanAcceptance": "pending", "modelTextAdopted": False,
        "scope": "known phrases and explicit six-category format only; a person checks meaning",
    }


def _event_chain(events: list[dict], run_id: str,
                 context: tuple[dict, dict, dict], text: str) -> bool:
    if (len(events) != 5 or [event.get("kind") for event in events] !=
            ["tool_read"] * 4 + ["submission"]):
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
            and submitted.get("toolName") == "submit_third_model_text"
            and submitted.get("accepted") is True
            and submitted.get("readTools") == sorted(TOOLS)
            and submitted.get("revisedTextSha256") == controller.digest(text)
            and isinstance(submitted.get("atUtc"), str))


def _body(request_id: str, run_id: str, operation_id: str,
          context: tuple[dict, dict, dict], events: list[dict],
          text: str, seconds: float, created: str) -> dict:
    bound, prior, returned = context
    return {
        "requestId": request_id, "runId": run_id,
        "operationId": operation_id,
        "priorRerevisionRowSha256": prior["rowSha256"],
        "secondReturnRecordSha256": returned["recordSha256"],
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
        raise ValueError("third_revision_tool_chain_invalid")
    body = _body(request_id, row["id"], row["operation_id"], context,
                 events, row["revised_text"], row["roundtrip_seconds"],
                 row["created_at"])
    if (row["prior_rerevision_row_sha256"] != body["priorRerevisionRowSha256"]
            or row["second_return_record_sha256"] != body["secondReturnRecordSha256"]
            or row["safe_reply_sha256"] != body["safeReplySha256"]
            or row["model_id"] != body["modelId"]
            or row["model_digest"] != body["modelDigest"]
            or row["events_json"] != controller.canonical(events)
            or row["semantic_review_json"] != controller.canonical(body["semanticReview"])
            or row["row_sha256"] != controller.digest(body)):
        raise ValueError("third_revision_row_chain_invalid")
    return {**body, "rowSha256": row["row_sha256"]}


async def _agent_work(model_url: str, run_id: str, request_id: str,
                      context: tuple[dict, dict, dict]) -> tuple[list[dict], str, float]:
    from agent_framework import Agent
    from agent_framework.openai import OpenAIChatCompletionClient
    from openai import AsyncOpenAI

    events: list[dict] = []
    seen: list[str] = []
    submitted: str | None = None

    def current() -> None:
        latest = _context(request_id)
        if (latest[0]["rowSha256"] != context[0]["rowSha256"]
                or latest[1]["rowSha256"] != context[1]["rowSha256"]
                or latest[2]["recordSha256"] != context[2]["recordSha256"]
                or controller.digest(latest[0]["reply"]) !=
                   controller.digest(context[0]["reply"])):
            raise RuntimeError("third_revision_basis_changed")

    def make_read(name: str):
        def fn() -> str:
            """Read one saved input for the third prose revision."""
            current()
            if name in seen:
                raise RuntimeError("tool_read_duplicate")
            payload = _payload(name, context)
            seen.append(name)
            events.append({
                "runId": run_id, "kind": "tool_read", "toolName": name,
                "outputSha256": controller.digest(payload), "atUtc": controller.now(),
            })
            return controller.canonical(payload)
        fn.__name__ = name
        fn.__doc__ = {
            TOOLS[0]: "Read the second human return, including the exact six-category correction and actor split.",
            TOOLS[1]: "Read the previous Agent draft and its failed phrase screen.",
            TOOLS[2]: "Read six canonical pending checks, owners, and the unchanged unsent business reply.",
            TOOLS[3]: "Read nominal voltage and the separate synthetic tolerance decision.",
        }[name]
        return fn

    def submit_third_model_text(revised_text: str) -> str:
        """Submit a Japanese draft after reading each of the four sources."""
        nonlocal submitted
        current()
        accepted = (
            submitted is None and set(seen) == set(TOOLS)
            and isinstance(revised_text, str) and 80 <= len(revised_text) <= 1600
            and revised_text.strip() == revised_text
            and revised_text != context[1]["revisedText"]
        )
        if accepted:
            submitted = revised_text
            events.append({
                "runId": run_id, "kind": "submission",
                "toolName": "submit_third_model_text", "readTools": sorted(seen),
                "accepted": True, "revisedTextSha256": controller.digest(revised_text),
                "atUtc": controller.now(),
            })
        return controller.canonical({
            "accepted": accepted,
            "reason": "four_sources_read" if accepted else "missing_reads_or_invalid_text",
        })

    client = OpenAIChatCompletionClient(
        model=controller.MODEL,
        async_client=AsyncOpenAI(
            api_key="local-ollama-dummy-key",
            base_url=model_url.rstrip("/") + "/v1",
            max_retries=0, timeout=90,
        ),
        function_invocation_configuration={
            "allow_concurrent_invocation": False, "max_iterations": 10,
            "max_function_calls": 12, "max_duration_seconds": 90,
        })
    agent = Agent(
        client=client, name="ReturnedProseThirdRevision",
        instructions=(
            "合成TS-40案件で、担当役の二回目の差戻し理由に沿う原文を作る。"
            "必ず read_second_human_return、read_prior_agent_draft、"
            "read_six_checks_and_business_state、read_voltage_scope_and_sources "
            "を各一回 Tool で読み、最後に submit_third_model_text で80〜1600字の"
            "日本語文を一回提出する。Tool の保存理由と確認項目から、人が確認する"
            "六分類を番号付きで列挙し、技術担当の範囲と営業担当の範囲を明示する。"
            "複合項目を二分類として数えない。5.2Vは名目0–5.0Vの上限外。別の合成資料上では"
            "上限5.25V以内で、担当役は合成試験上だけ条件付き採用した。これは現物適合の"
            "承認ではなく、実機測定と技術確認は未了。顧客未送信、業務返答は不変。"
            "現物承認、顧客送信、正式見積、受注登録はしない。"
        ),
        tools=[*(make_read(name) for name in TOOLS), submit_third_model_text],
    )
    began = time.monotonic()
    await agent.run("二回目の差戻し理由と業務状態を Tool で読み、六分類と担当範囲を明示した原文を提出してください。")
    seconds = round(time.monotonic() - began, 3)
    current()
    if submitted is None or not _event_chain(events, run_id, context, submitted):
        raise RuntimeError("agent_third_revision_submission_incomplete")
    return events, submitted, seconds


def start(model_url: str, request_id: str, value: dict) -> tuple[int, dict]:
    if (set(value) != {"secondReturnRecordSha256", "priorRerevisionRowSha256", "operationId"}
            or not isinstance(value.get("secondReturnRecordSha256"), str)
            or not HEX.fullmatch(value["secondReturnRecordSha256"])
            or not isinstance(value.get("priorRerevisionRowSha256"), str)
            or not HEX.fullmatch(value["priorRerevisionRowSha256"])
            or not model_text_review._valid_operation_id(value.get("operationId"))):
        return 422, {"error": "二回目の差戻し・前回Agent原文のSHAと操作IDを指定してください。"}
    with RUN_LOCK:
        try:
            context = _context(request_id)
        except KeyError:
            return 404, {"error": "案件がありません。"}
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "二回目の差戻し・未送信業務状態を照合できません。"}
        bound, prior, returned = context
        if (value["secondReturnRecordSha256"] != returned["recordSha256"]
                or value["priorRerevisionRowSha256"] != prior["rowSha256"]):
            return 409, {"error": "差戻しまたは前回Agent原文の保存版が変わりました。"}
        try:
            existing = read(request_id)
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "第3稿の保存行を照合できません。"}
        if existing is not None:
            if existing["operationId"] == value["operationId"]:
                return 200, existing
            return 409, {"error": "この差戻しに対する第3稿は保存済みです。"}
        run_id = "MTR3-" + uuid4().hex[:12].upper()
        try:
            controller.preflight(model_url)
            events, revised_text, seconds = asyncio.run(
                _agent_work(model_url, run_id, request_id, context))
            latest = _context(request_id)
            if (latest[0]["rowSha256"] != bound["rowSha256"]
                    or latest[1]["rowSha256"] != prior["rowSha256"]
                    or latest[2]["recordSha256"] != returned["recordSha256"]):
                raise RuntimeError("third_revision_basis_changed")
            body = _body(request_id, run_id, value["operationId"], latest,
                         events, revised_text, seconds, controller.now())
            with checks.LOCK, checks._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                final = _context(request_id)
                if (final[0]["rowSha256"] != bound["rowSha256"]
                        or final[1]["rowSha256"] != prior["rowSha256"]
                        or final[2]["recordSha256"] != returned["recordSha256"]
                        or controller.digest(final[0]["reply"]) != body["safeReplySha256"]):
                    raise RuntimeError("third_revision_basis_changed_before_save")
                db.execute(
                    f"INSERT INTO {TABLE} VALUES ({','.join('?' for _ in range(14))})",
                    (
                        request_id, value["operationId"], run_id,
                        body["priorRerevisionRowSha256"],
                        body["secondReturnRecordSha256"], body["safeReplySha256"],
                        body["modelId"], body["modelDigest"], controller.canonical(events),
                        revised_text, controller.canonical(body["semanticReview"]),
                        seconds, body["createdAtUtc"], controller.digest(body),
                    ),
                )
        except Exception:
            return 409, {"error": "AgentのTool再読取・第3稿・現行版を照合できず、原文を保存しませんでした。"}
        return 201, read(request_id)
