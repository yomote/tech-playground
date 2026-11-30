"""One real-model draft after the sixth synthetic human wording return.

This isolated experiment records Tool reads and one new prose row. Neither a
pattern screen nor this row adopts the prose or changes the verified reply.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
import time
import unicodedata
from threading import Lock
from uuid import uuid4

import controller
import model_text_guard
import model_text_review
import model_text_rerevision
import model_text_sixth_revision
import model_text_sixth_revision_review
import verification_agent as checks


TABLE = "semantic_model_text_seventh_revisions"
CASE_ID = "RFQ-NEW-9987F03F7C21"
SIXTH_ROW_SHA = "30d3cb6c55196b5d8eebd13d6953aaaf430502148dc7d5e245929baf08432b2a"
SIXTH_RETURN_SHA = "52bde5f7c60adcf1e533307904cc850bb6d7dd3342344f10037402847d9ad99d"
TOOLS = (
    "read_sixth_human_return",
    "read_sixth_agent_draft",
    "read_six_checks_and_business_state",
    "read_voltage_scope_and_sources",
)
RUN_LOCK = Lock()
HEX = re.compile(r"[a-f0-9]{64}\Z")
QUALITY_METHOD = "seventh_six_pending_and_synthetic_scope_phrase_screen_v1"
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
          prior_sixth_row_sha256 TEXT NOT NULL,
          sixth_review_record_sha256 TEXT NOT NULL,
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
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_seventh_revision_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_seventh_revision_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_seventh_revision_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_seventh_revision_append_only');
          END;
        """)


def _context(request_id: str) -> tuple[dict, dict, dict]:
    if request_id != CASE_ID:
        raise ValueError("seventh_revision_case_not_selected")
    earlier = model_text_sixth_revision._context(request_id)
    bound = earlier[0]
    prior = model_text_sixth_revision.read(request_id)
    returned = model_text_sixth_revision_review.read(request_id)
    if (prior is None or returned is None
            or prior["rowSha256"] != SIXTH_ROW_SHA
            or returned["recordSha256"] != SIXTH_RETURN_SHA
            or returned["sixthRowSha256"] != prior["rowSha256"]
            or returned["decision"] != "return_for_correction"
            or returned["reviewScope"] != "synthetic_prose_only"
            or prior["reviewState"] != "pending_human_acceptance"
            or prior["modelTextAdopted"] is not False
            or prior["replyUnchanged"] is not True
            or prior["safeReplySha256"] != controller.digest(bound["reply"])
            or returned["modelTextAdopted"] is not False
            or returned["businessReplyUnchanged"] is not True
            or bound["modelTextAdopted"] is not False
            or bound["customerSent"] is not False
            or bound["readyToReply"] is not False
            or bound["reply"].get("customerSent") is not False
            or bound["reply"].get("physicalFitApproved") is not False
            or controller.status(request_id)["counts"]["quotes"] != 0
            or controller.status(request_id)["counts"]["sales_orders"] != 0):
        raise ValueError("sixth_return_or_business_state_invalid")
    return bound, prior, returned


def _payload(name: str, context: tuple[dict, dict, dict]) -> dict:
    bound, prior, returned = context
    if name == TOOLS[0]:
        return {
            "decision": returned["decision"],
            "reason": returned["reason"],
            "recordSha256": returned["recordSha256"],
            "sixthRowSha256": returned["sixthRowSha256"],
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
            "safeReplyProseWarning": "保存済み返答の0.2V説明にも誤読余地がある。第7稿へ文をコピーせず、0.2Vは名目0–5.0V内、5.2Vだけ名目上限外と数値を個別に照合する。",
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
    # These are advisory phrase checks. They neither accept the meaning nor
    # replace the synthetic reviewer's separate content judgment. Avoid the
    # previous screen's layout-dependent false negatives for numbered lists.
    labels = [item["label"] for item in SIX_CHECKS]
    positions = [compact.find(label) for label in labels]
    six_listed = all(pos >= 0 for pos in positions) and positions == sorted(positions)
    pending = bool(re.search(
        r"(?:六|6)(?:件|分類|項目).{0,15}?(?:すべて|全て).{0,40}?(?:未確認|確認待ち).{0,25}?(?:人|担当).{0,15}?確認待ち|(?:六|6)(?:件|分類|項目).{0,15}?(?:すべて|全て).{0,40}?(?:人|担当).{0,15}?(?:確認待ち|未確認)",
        compact))
    voltage_section = compact[max(0, compact.find("5.25V") - 100):compact.find("5.25V") + 140]
    synthetic_scope = ("5.25V" in voltage_section and "固定合成資料" in voltage_section
                       and ("内" in voltage_section or "限" in voltage_section)
                       and ("条件付き採用" in voltage_section or "条件付採用" in voltage_section))
    not_physical = ("5.25V" in voltage_section and
                    ("現物" in voltage_section or "実機" in voltage_section) and
                    ("測定結果" in voltage_section or "実測" in voltage_section) and
                    "適合承認" in voltage_section and
                    ("ではない" in voltage_section or "でもない" in voltage_section or
                     "未承認" in voltage_section))
    required = {
        "six_categories_listed": six_listed,
        "technical_four_and_sales_two": "技術" in compact and "営業" in compact,
        "all_six_human_pending": pending,
        "nominal_5_0_exceeded": bool(re.search(r"5\.2V.{0,55}?5\.0V.{0,35}?(?:超|上限外|範囲外)", compact)),
        "synthetic_5_25_document_scope": synthetic_scope,
        "not_physical_measurement_or_approval_near_5_25": not_physical,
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
        "scope": "advisory phrases only; neither semantic correctness nor adoption; a person checks meaning",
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
            and submitted.get("toolName") == "submit_seventh_model_text"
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
        "priorSixthRowSha256": prior["rowSha256"],
        "sixthReviewRecordSha256": returned["recordSha256"],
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
        raise ValueError("seventh_revision_tool_chain_invalid")
    body = _body(request_id, row["id"], row["operation_id"], context,
                 events, row["revised_text"], row["roundtrip_seconds"],
                 row["created_at"])
    if (row["prior_sixth_row_sha256"] != body["priorSixthRowSha256"]
            or row["sixth_review_record_sha256"] != body["sixthReviewRecordSha256"]
            or row["safe_reply_sha256"] != body["safeReplySha256"]
            or row["model_id"] != body["modelId"]
            or row["model_digest"] != body["modelDigest"]
            or row["events_json"] != controller.canonical(events)
            or row["semantic_review_json"] != controller.canonical(body["semanticReview"])
            or row["row_sha256"] != controller.digest(body)):
        raise ValueError("seventh_revision_row_chain_invalid")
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
        # The full provenance chain is checked before inference and again
        # before INSERT. During each Tool call, inspect the immutable heads
        # directly: a recursive full read takes about 24 seconds per call in
        # this copied case and can exhaust the model gateway deadline.
        with checks.LOCK, checks._connect() as db:
            bound_row = db.execute(
                "SELECT row_sha256 FROM semantic_voltage_resolution_runs WHERE request_id=?",
                (request_id,)).fetchone()
            sixth_row = db.execute(
                "SELECT row_sha256, safe_reply_sha256 FROM semantic_model_text_sixth_revisions WHERE request_id=?",
                (request_id,)).fetchone()
            review_row = db.execute(
                "SELECT record_sha256, sixth_row_sha256 FROM semantic_model_text_sixth_revision_reviews WHERE request_id=?",
                (request_id,)).fetchone()
        with controller.LOCK, controller.connect() as db:
            counts = tuple(db.execute(
                f"SELECT count(*) FROM {table} WHERE request_id=?", (request_id,)
            ).fetchone()[0] for table in ("quotes", "sales_orders"))
        if (bound_row is None or sixth_row is None or review_row is None
                or bound_row["row_sha256"] != context[0]["rowSha256"]
                or sixth_row["row_sha256"] != context[1]["rowSha256"]
                or sixth_row["safe_reply_sha256"] != controller.digest(context[0]["reply"])
                or review_row["record_sha256"] != context[2]["recordSha256"]
                or review_row["sixth_row_sha256"] != context[1]["rowSha256"]
                or counts != (0, 0)):
            raise RuntimeError("seventh_revision_basis_changed")

    def make_read(name: str):
        def fn() -> str:
            """Read one saved input for the seventh prose revision."""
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
            TOOLS[0]: "Read the sixth human return: four technical and two sales checks await people, and 5.25V is synthetic-document-only.",
            TOOLS[1]: "Read the sixth Agent draft and its human return.",
            TOOLS[2]: "Read six canonical pending checks, owners, and the unchanged unsent business state. The saved safe reply has ambiguous 0.2V wording; do not copy its prose.",
            TOOLS[3]: "Read nominal voltage and the separate synthetic tolerance decision.",
        }[name]
        return fn

    def submit_seventh_model_text(revised_text: str) -> str:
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
                "toolName": "submit_seventh_model_text", "readTools": sorted(seen),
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
            max_retries=0, timeout=120,
        ),
        function_invocation_configuration={
            "allow_concurrent_invocation": False, "max_iterations": 10,
            "max_function_calls": 12, "max_duration_seconds": 150,
        })
    agent = Agent(
        client=client, name="ReturnedProseSeventhRevision",
        instructions=(
            "合成TS-40案件で、担当役の第6稿への差戻し理由に沿う第7稿を作る。"
            "必ず read_sixth_human_return、read_sixth_agent_draft、"
            "read_six_checks_and_business_state、read_voltage_scope_and_sources "
            "を各一回 Tool で読み、最後に submit_seventh_model_text で80〜1600字の"
            "日本語文を一回提出する。差戻し理由を忠実に反映する。技術担当の4件は"
            "(1)盤配線、(2)機器容量、(3)配線距離・信号品質、(4)変換器適合。"
            "営業担当の2件は(5)正式価格、(6)出荷可否。"
            "技術4件と営業2件は番号付きの独立した六行にし、"
            "『配線距離・信号品質』は三番目の一件の名称として一行に書き、二件へ分割しない。"
            "『六件すべて未確認で人の確認待ち』と明記する。"
            "盤端模擬信号0.2Vは名目0–5.0Vの範囲内、5.2Vだけが名目上限外である。"
            "保存済み安全返答には0.2Vも上限超過に読める文があるため、その文をコピーしない。"
            "これと別に、固定合成資料上では"
            "5.2Vは試験の5.25V以内だが条件付きの判断に限る、と値の近くに書く。"
            "名目上限超過から現物不適合を断定しない。固定合成資料の試験判断は"
            "『現物の測定結果でも適合承認でもない』と同じ箇所に明記する。"
            "実機測定と技術確認は未了。『顧客未送信』と明記し、業務返答は不変。"
            "現物承認、顧客送信、正式見積、受注登録はしない。"
        ),
        tools=[*(make_read(name) for name in TOOLS), submit_seventh_model_text],
    )
    began = time.monotonic()
    try:
        await agent.run("第6稿への差戻し理由と業務状態を Tool で読み、技術4件・営業2件の六行、0.2Vと5.2Vの別判断、5.25V判断の合成範囲を明示した第7稿を提出してください。")
    except Exception as exc:
        print(json.dumps({"stage": "agent_run", "exceptionType": type(exc).__name__,
                          "readTools": seen, "eventKinds": [e["kind"] for e in events],
                          "submitted": submitted is not None}), file=sys.stderr, flush=True)
        raise
    seconds = round(time.monotonic() - began, 3)
    current()
    if submitted is None or not _event_chain(events, run_id, context, submitted):
        print(json.dumps({"stage": "submission_incomplete", "readTools": seen,
                          "eventKinds": [e["kind"] for e in events],
                          "submitted": submitted is not None}), file=sys.stderr, flush=True)
        raise RuntimeError("agent_seventh_revision_submission_incomplete")
    return events, submitted, seconds


def start(model_url: str, request_id: str, value: dict) -> tuple[int, dict]:
    if (set(value) != {"sixthReviewRecordSha256", "priorSixthRowSha256", "operationId"}
            or not isinstance(value.get("sixthReviewRecordSha256"), str)
            or not HEX.fullmatch(value["sixthReviewRecordSha256"])
            or not isinstance(value.get("priorSixthRowSha256"), str)
            or not HEX.fullmatch(value["priorSixthRowSha256"])
            or not model_text_review._valid_operation_id(value.get("operationId"))):
        return 422, {"error": "第6稿への差戻し・第6稿のSHAと操作IDを指定してください。"}
    with RUN_LOCK:
        try:
            context = _context(request_id)
        except KeyError:
            return 404, {"error": "案件がありません。"}
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "第6稿への差戻し・未送信業務状態を照合できません。"}
        bound, prior, returned = context
        if (value["sixthReviewRecordSha256"] != returned["recordSha256"]
                or value["priorSixthRowSha256"] != prior["rowSha256"]):
            return 409, {"error": "差戻しまたは前回Agent原文の保存版が変わりました。"}
        try:
            existing = read(request_id)
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "第7稿の保存行を照合できません。"}
        if existing is not None:
            if existing["operationId"] == value["operationId"]:
                return 200, existing
            return 409, {"error": "この差戻しに対する第7稿は保存済みです。"}
        run_id = "MTR7-" + uuid4().hex[:12].upper()
        phase = "preflight"
        try:
            controller.preflight(model_url)
            phase = "agent_work"
            events, revised_text, seconds = asyncio.run(
                _agent_work(model_url, run_id, request_id, context))
            phase = "pre_save_context"
            latest = _context(request_id)
            if (latest[0]["rowSha256"] != bound["rowSha256"]
                    or latest[1]["rowSha256"] != prior["rowSha256"]
                    or latest[2]["recordSha256"] != returned["recordSha256"]):
                raise RuntimeError("seventh_revision_basis_changed")
            body = _body(request_id, run_id, value["operationId"], latest,
                         events, revised_text, seconds, controller.now())
            phase = "insert"
            with checks.LOCK, checks._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                final = _context(request_id)
                if (final[0]["rowSha256"] != bound["rowSha256"]
                        or final[1]["rowSha256"] != prior["rowSha256"]
                        or final[2]["recordSha256"] != returned["recordSha256"]
                        or controller.digest(final[0]["reply"]) != body["safeReplySha256"]):
                    raise RuntimeError("seventh_revision_basis_changed_before_save")
                db.execute(
                    f"INSERT INTO {TABLE} VALUES ({','.join('?' for _ in range(14))})",
                    (
                        request_id, value["operationId"], run_id,
                        body["priorSixthRowSha256"],
                        body["sixthReviewRecordSha256"], body["safeReplySha256"],
                        body["modelId"], body["modelDigest"], controller.canonical(events),
                        revised_text, controller.canonical(body["semanticReview"]),
                        seconds, body["createdAtUtc"], controller.digest(body),
                    ),
                )
        except Exception as exc:
            # Do not log model prose, Tool payloads, tokens, or exception text.
            print(json.dumps({"stage": phase, "exceptionType": type(exc).__name__}),
                  file=sys.stderr, flush=True)
            return 409, {"error": "AgentのTool再読取・第7稿・現行版を照合できず、原文を保存しませんでした。"}
        return 201, read(request_id)
