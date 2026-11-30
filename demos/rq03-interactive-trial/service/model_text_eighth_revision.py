"""One real-model draft after the seventh synthetic human wording return.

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
import submission_guard
import model_text_seventh_revision
import model_text_seventh_revision_review
import verification_agent as checks


TABLE = "semantic_model_text_eighth_revisions"
CASE_ID = "RFQ-NEW-9987F03F7C21"
SEVENTH_ROW_SHA = "d69faadbf446cd90de76c2f4b411e43183d41616d392a5f12dae2bb64746fe18"
SEVENTH_RETURN_SHA = "3615eb4e733171b8a8c6179ea0c71217502b09c6c33e86b4e042433f42b3b71c"
TOOLS = (
    "read_seventh_human_return",
    "read_seventh_agent_draft",
    "read_six_checks_and_business_state",
    "read_voltage_scope_and_sources",
)
RUN_LOCK = Lock()
HEX = re.compile(r"[a-f0-9]{64}\Z")
QUALITY_METHOD = "eighth_voltage_contradiction_advisory_screen_v1"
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
GUARD_REJECTION_MESSAGES = {
    "false_0_2v_nominal_overlimit_claim": "0.2Vと5.2Vを一括して名目上限超過と記載したため、提出前に拒否しました。",
    "six_independent_pending_lines_missing": "人の確認待ち六行の担当区分または確認待ち状態を照合できず、提出前に拒否しました。",
    "voltage_scope_or_physical_status_missing": "名目範囲・固定合成資料の試験上限・現物未承認の区別が不足したため、提出前に拒否しました。",
}


class GuardExhaustedError(RuntimeError):
    """The bounded pre-submit guard refused all candidates without DB insert."""

    def __init__(self, attempts_used: int, read_tools: list[str],
                 trace_path: str, rejection_codes: list[str],
                 last_missing_line_labels: list[str] | None = None,
                 last_missing_scope_codes: list[str] | None = None):
        super().__init__("submission_guard_exhausted")
        self.attempts_used = attempts_used
        self.read_tools = sorted(read_tools)
        self.trace_path = trace_path
        self.rejection_codes = tuple(rejection_codes)
        self.last_missing_line_labels = tuple(last_missing_line_labels or ())
        self.last_missing_scope_codes = tuple(last_missing_scope_codes or ())


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY,
          operation_id TEXT NOT NULL UNIQUE,
          id TEXT NOT NULL UNIQUE,
          prior_seventh_row_sha256 TEXT NOT NULL,
          seventh_review_record_sha256 TEXT NOT NULL,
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
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_eighth_revision_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_eighth_revision_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS semantic_model_text_eighth_revision_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'model_text_eighth_revision_append_only');
          END;
        """)


def _context(request_id: str) -> tuple[dict, dict, dict]:
    if request_id != CASE_ID:
        raise ValueError("eighth_revision_case_not_selected")
    earlier = model_text_seventh_revision._context(request_id)
    bound = earlier[0]
    prior = model_text_seventh_revision.read(request_id)
    returned = model_text_seventh_revision_review.read(request_id)
    if (prior is None or returned is None
            or prior["rowSha256"] != SEVENTH_ROW_SHA
            or returned["recordSha256"] != SEVENTH_RETURN_SHA
            or returned["seventhRowSha256"] != prior["rowSha256"]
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
        raise ValueError("seventh_return_or_business_state_invalid")
    return bound, prior, returned


def _payload(name: str, context: tuple[dict, dict, dict]) -> dict:
    bound, prior, returned = context
    if name == TOOLS[0]:
        return {
            "decision": returned["decision"],
            "reason": returned["reason"],
            "recordSha256": returned["recordSha256"],
            "seventhRowSha256": returned["seventhRowSha256"],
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
            "safeReplySha256": controller.digest(bound["reply"]),
            "safeReplyHasKnown0_2VError": True,
            "safeReplyProseWarning": "元の未送信返答も0.2Vと5.2Vをともに名目上限外とする誤文を含む。第8稿へ原文を再引用しない。元返答の訂正は別の人判断が必要。",
            "customerSent": False, "physicalFitApproved": False,
            "quoteIssued": False, "orderRegistered": False,
        }
    if name == TOOLS[3]:
        # The seventh-draft provenance read already validated the fixed
        # synthetic source and its human tolerance decision. Reuse those
        # linked hashes instead of repeating the full historical chain for
        # every Tool invocation.
        return {
            "sourceSha256": bound["sourceSha256"],
            "toleranceRevisionSha256": bound["toleranceRevisionSha256"],
            "observedHighV": 5.2,
            "nominalPanelVoltageMaxV": 5.0,
            "syntheticTrialUpperToleranceV": 5.25,
            "humanDecision": bound["humanDecision"],
            "physicalMeasurementVerified": False,
            "physicalFitApproved": False,
            "nominalVoltageMinV": 0.0,
            "nominalVoltageMaxV": 5.0,
            "lowObservedV": 0.2,
            "highObservedV": 5.2,
            "interpretation": "0.2Vは名目範囲内、5.2Vだけ名目上限5.0Vを超過。5.25Vは固定合成資料の試験上限であり、現物の測定・適合承認ではない。",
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
    old_combined_error = bool(re.search(
        r"0\.2V[/／・,，とおよび]+5\.2V.{0,60}?(?:5\.0V)?.{0,25}?(?:超|上限外|範囲外)",
        compact))
    required = {
        "six_categories_listed": six_listed,
        "technical_four_and_sales_two": "技術" in compact and "営業" in compact,
        "all_six_human_pending": pending,
        "low_0_2_in_nominal_range": bool(re.search(
            r"0\.2V.{0,45}?(?:0[-–〜~]5\.0V|名目).{0,35}?(?:範囲内|以内|内)", compact)),
        "high_5_2_outside_nominal_range": bool(re.search(
            r"5\.2V.{0,55}?5\.0V.{0,35}?(?:超|上限外|範囲外)", compact)),
        "no_combined_0_2_and_5_2_overlimit_claim": not old_combined_error,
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
        "contradictionMarkers": ["old_combined_overlimit_claim"] if old_combined_error else [],
        "humanAcceptance": "pending", "modelTextAdopted": False,
        "scope": "advisory phrases only; neither semantic correctness nor adoption; a person checks meaning",
    }


def _event_chain(events: list[dict], run_id: str,
                 context: tuple[dict, dict, dict], text: str) -> bool:
    if (len(events) not in (5, 6, 7)
            or [event.get("kind") for event in events[:4]] != ["tool_read"] * 4
            or [event.get("kind") for event in events[4:-1]] !=
            ["submission_rejected"] * (len(events) - 5)
            or events[-1].get("kind") != "submission"):
        return False
    if set(event.get("toolName") for event in events[:4]) != set(TOOLS):
        return False
    if any(event.get("runId") != run_id
           or event.get("outputSha256") != controller.digest(
               _payload(event["toolName"], context))
           or not isinstance(event.get("atUtc"), str)
           for event in events[:4]):
        return False
    if any(
        event.get("runId") != run_id
        or event.get("toolName") != "submit_eighth_model_text"
        or event.get("accepted") is not False
        or event.get("readTools") != sorted(TOOLS)
        or not HEX.fullmatch(str(event.get("candidateSha256", "")))
        or event.get("guardCode") not in {
            "false_0_2v_nominal_overlimit_claim",
            "six_independent_pending_lines_missing",
            "voltage_scope_or_physical_status_missing",
        }
        or not isinstance(event.get("atUtc"), str)
        for event in events[4:-1]
    ):
        return False
    submitted = events[-1]
    return (submitted.get("runId") == run_id
            and submitted.get("toolName") == "submit_eighth_model_text"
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
        "priorSeventhRowSha256": prior["rowSha256"],
        "seventhReviewRecordSha256": returned["recordSha256"],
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
        raise ValueError("eighth_revision_tool_chain_invalid")
    body = _body(request_id, row["id"], row["operation_id"], context,
                 events, row["revised_text"], row["roundtrip_seconds"],
                 row["created_at"])
    if (row["prior_seventh_row_sha256"] != body["priorSeventhRowSha256"]
            or row["seventh_review_record_sha256"] != body["seventhReviewRecordSha256"]
            or row["safe_reply_sha256"] != body["safeReplySha256"]
            or row["model_id"] != body["modelId"]
            or row["model_digest"] != body["modelDigest"]
            or row["events_json"] != controller.canonical(events)
            or row["semantic_review_json"] != controller.canonical(body["semanticReview"])
            or row["row_sha256"] != controller.digest(body)):
        raise ValueError("eighth_revision_row_chain_invalid")
    return {**body, "rowSha256": row["row_sha256"]}


async def _agent_work(model_url: str, run_id: str, request_id: str,
                      context: tuple[dict, dict, dict]) -> tuple[list[dict], str, float]:
    from agent_framework import Agent
    from agent_framework.openai import OpenAIChatCompletionClient
    from openai import AsyncOpenAI

    events: list[dict] = []
    seen: list[str] = []
    submitted: str | None = None
    gate = submission_guard.AttemptGate(max_attempts=2)
    trace_path = str((controller.ROOT / "private" / "guard-traces" / f"{run_id}.json").resolve())

    def exhausted_error() -> GuardExhaustedError:
        evidence = gate.trace[-1]["evidence"] if gate.trace else {}
        return GuardExhaustedError(
            len(gate.trace), seen, trace_path,
            [attempt["code"] for attempt in gate.trace],
            evidence.get("missingLineLabels", []),
            [code for code, passed in evidence.get("scopeChecks", {}).items()
             if not passed],
        )

    def current() -> None:
        # The full provenance chain is checked before inference and again
        # before INSERT. During each Tool call, inspect the immutable heads
        # directly: a recursive full read takes about 24 seconds per call in
        # this copied case and can exhaust the model gateway deadline.
        with checks.LOCK, checks._connect() as db:
            bound_row = db.execute(
                "SELECT row_sha256 FROM semantic_voltage_resolution_runs WHERE request_id=?",
                (request_id,)).fetchone()
            seventh_row = db.execute(
                "SELECT row_sha256, safe_reply_sha256 FROM semantic_model_text_seventh_revisions WHERE request_id=?",
                (request_id,)).fetchone()
            review_row = db.execute(
                "SELECT record_sha256, seventh_row_sha256 FROM semantic_model_text_seventh_revision_reviews WHERE request_id=?",
                (request_id,)).fetchone()
        with controller.LOCK, controller.connect() as db:
            counts = tuple(db.execute(
                f"SELECT count(*) FROM {table} WHERE request_id=?", (request_id,)
            ).fetchone()[0] for table in ("quotes", "sales_orders"))
        if (bound_row is None or seventh_row is None or review_row is None
                or bound_row["row_sha256"] != context[0]["rowSha256"]
                or seventh_row["row_sha256"] != context[1]["rowSha256"]
                or seventh_row["safe_reply_sha256"] != controller.digest(context[0]["reply"])
                or review_row["record_sha256"] != context[2]["recordSha256"]
                or review_row["seventh_row_sha256"] != context[1]["rowSha256"]
                or counts != (0, 0)):
            raise RuntimeError("eighth_revision_basis_changed")

    def make_read(name: str):
        def fn() -> str:
            """Read one saved input for the eighth prose revision."""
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
            TOOLS[0]: "Read the saved seventh human return, including the exact reason and target row SHA.",
            TOOLS[1]: "Read the saved seventh Agent draft with the contradictory final quotation.",
            TOOLS[2]: "Read six pending checks, owners, and unsent business state. The original reply has the same 0.2V error; its prose is deliberately withheld.",
            TOOLS[3]: "Read nominal voltage and the separate synthetic tolerance decision.",
        }[name]
        return fn

    def submit_eighth_model_text(revised_text: str) -> str:
        """Submit a Japanese draft; scoped checks return precise retry guidance."""
        nonlocal submitted
        current()
        structurally_valid = (
            submitted is None and set(seen) == set(TOOLS)
            and isinstance(revised_text, str) and 80 <= len(revised_text) <= 1600
            and revised_text.strip() == revised_text
            and revised_text != context[1]["revisedText"]
        )
        if not structurally_valid:
            return controller.canonical({
                "accepted": False, "code": "missing_reads_or_invalid_text",
                "retryable": True, "retryMessage": "4つの資料を各一回読み、80〜1600字の新しい本文を提出してください。",
            })
        previous_attempts = len(gate.trace)
        assessment = gate.submit(revised_text)
        if assessment["accepted"]:
            submitted = revised_text
            events.append({
                "runId": run_id, "kind": "submission",
                "toolName": "submit_eighth_model_text", "readTools": sorted(seen),
                "accepted": True, "revisedTextSha256": controller.digest(revised_text),
                "atUtc": controller.now(),
            })
        elif len(gate.trace) > previous_attempts:
            events.append({
                "runId": run_id, "kind": "submission_rejected",
                "toolName": "submit_eighth_model_text", "readTools": sorted(seen),
                "accepted": False,
                "candidateSha256": gate.trace[-1]["candidateSha256"],
                "guardCode": gate.trace[-1]["code"],
                "atUtc": controller.now(),
            })
        return controller.canonical(assessment)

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
        client=client, name="ReturnedProseEighthRevision",
        instructions=(
            "合成TS-40案件で、担当役の第7稿への保存済み差戻し理由に沿う第8稿を作る。"
            "必ず read_seventh_human_return、read_seventh_agent_draft、"
            "read_six_checks_and_business_state、read_voltage_scope_and_sources "
            "を各一回 Tool で読み、最後に submit_eighth_model_text で80〜1600字の"
            "日本語文を提出する。提出Toolが accepted:false と retryMessage を返したら"
            "返された拒否理由を直し、最大2回まで全文を再提出する。"
            "accepted:true が出るまで提出できたと報告しない。"
            "各提出前に、以下の六行、0.2V/5.2Vの名目範囲、5.25Vの固定合成試験、"
            "現物未承認、顧客未送信を再点検する。Toolで読めない事実は補わない。"
            "差戻し理由を忠実に反映する。技術担当の4件は"
            "(1)盤配線、(2)機器容量、(3)配線距離・信号品質、(4)変換器適合。"
            "営業担当の2件は(5)正式価格、(6)出荷可否。"
            "技術4件と営業2件は番号付きの独立した六行にし、必ず改行する。"
            "各行に『未確認・人の確認待ち』を付け、二行への集約や一文での列挙をしない。"
            "見出しは日本語の漢字で『技術4件・営業2件、六件すべて未確認で人の確認待ち』"
            "をそのまま書く。『技术』という異なる字に置換しない。見出しの直後に"
            "『1. 盤配線』『2. 機器容量』『3. 配線距離・信号品質』"
            "『4. 変換器適合』『5. 正式価格』『6. 出荷可否』を各一行。"
            "一行目の『盤配線』は日本語の『盤』の字形をそのまま使う。"
            "『配線距離・信号品質』は三番目の一件の名称として一行に書き、二件へ分割しない。"
            "『六件すべて未確認で人の確認待ち』と明記する。"
            "盤端模擬信号0.2Vは名目0–5.0Vの範囲内、5.2Vだけが名目上限外である。"
            "第7稿の末尾と元の未送信返答には、0.2V/5.2Vを一括して名目上限超過とする誤文がある。"
            "その文は引用・再掲しない。第8稿で元の業務返答まで訂正済みと主張しない。"
            "これと別に、固定合成資料上では"
            "『固定合成資料では5.2Vは試験上限5.25V以内という条件付き判断です。』"
            "と一文で書く。"
            "名目上限超過から現物不適合を断定しない。『5.2V不適合』という無限定語は使わず、"
            "『5.2Vだけ名目入力範囲0–5.0Vの上限5.0Vを超える』と書く。"
            "その直後に『これは現物の測定結果でも適合承認でもないため、"
            "現物適合は未承認です。』と明記する。"
            "実機測定と技術確認は未了。『顧客未送信』と明記し、業務返答は不変。"
            "現物承認、顧客送信、正式見積、受注登録はしない。"
        ),
        tools=[*(make_read(name) for name in TOOLS), submit_eighth_model_text],
    )
    began = time.monotonic()
    try:
        await agent.run("第7稿への保存済み差戻し理由と業務状態を四つの Tool で読んでください。見出しは日本語の漢字で『技術4件・営業2件、六件すべて未確認で人の確認待ち』とそのまま書き、六件を1〜6の独立した六行にしてください。一行目は日本語の字形で『1. 盤配線』と書いてください。0.2Vは名目範囲内、5.2Vだけ名目入力範囲外です。『固定合成資料では5.2Vは試験上限5.25V以内という条件付き判断です。これは現物の測定結果でも適合承認でもないため、現物適合は未承認です。』と書き、元返答の誤文を再引用せず第8稿を提出してください。")
    except Exception as exc:
        print(json.dumps({"stage": "agent_run", "exceptionType": type(exc).__name__,
                          "readTools": seen, "eventKinds": [e["kind"] for e in events],
                          "submitted": submitted is not None}), file=sys.stderr, flush=True)
        if len(gate.trace) >= gate.max_attempts and submitted is None:
            raise exhausted_error() from None
        raise
    finally:
        gate.save_trace(trace_path)
    seconds = round(time.monotonic() - began, 3)
    current()
    if submitted is None or not _event_chain(events, run_id, context, submitted):
        print(json.dumps({"stage": "submission_incomplete", "readTools": seen,
                          "eventKinds": [e["kind"] for e in events],
                          "submitted": submitted is not None}), file=sys.stderr, flush=True)
        if len(gate.trace) >= gate.max_attempts and submitted is None:
            raise exhausted_error()
        raise RuntimeError("agent_eighth_revision_submission_incomplete")
    return events, submitted, seconds


def _guard_exhausted_response(exc: GuardExhaustedError) -> dict:
    """Expose only the last observed guard code and its precise owner message."""
    last_code = exc.rejection_codes[-1] if exc.rejection_codes else None
    allowed_line_codes = set(submission_guard.SIX_LABELS) | {
        "number_order", "technical_four_sales_two", "all_six_human_pending",
        "completed_check_claim", "completed_line_claim", "duplicate_numbered_line",
    }
    missing_lines = [code for code in exc.last_missing_line_labels
                     if code in allowed_line_codes]
    allowed_scope_codes = {
        "low_0_2_nominal_in_range", "high_5_2_nominal_out_of_range",
        "no_negated_5_2_nominal_overlimit_claim", "synthetic_5_25_conditional_trial",
        "no_negated_synthetic_condition", "physical_measurement_and_approval_not_established",
        "physical_fit_unapproved", "no_unqualified_5_2_nonconforming_claim",
        "no_physical_approval_claim",
    }
    missing_scope = [code for code in exc.last_missing_scope_codes
                     if code in allowed_scope_codes]
    last_reason = GUARD_REJECTION_MESSAGES.get(
        last_code, "提出前の記載検査に通らなかったため、拒否しました。"
    )
    if last_code == "six_independent_pending_lines_missing":
        if ("technical_four_sales_two" in missing_lines
                and not any(label in missing_lines for label in submission_guard.SIX_LABELS)
                and "number_order" not in missing_lines):
            last_reason = "番号付き六行はありますが、担当区分『技術4件・営業2件』を照合できず、提出前に拒否しました。"
        elif any(label in missing_lines for label in submission_guard.SIX_LABELS):
            last_reason = "人の確認待ち六件を独立した番号付き六行として照合できず、提出前に拒否しました。"
        elif "all_six_human_pending" in missing_lines:
            last_reason = "六件すべて未確認で人の確認待ちという状態を照合できず、提出前に拒否しました。"
    if any(code in missing_scope for code in (
            "synthetic_5_25_conditional_trial",
            "physical_measurement_and_approval_not_established",
            "physical_fit_unapproved")):
        last_reason += "固定合成資料の試験上限または現物未承認の記載も不足しています。"
    return {
        "error": last_reason + "上限2回に達し、第8稿の保存行は作成していません。",
        "code": "submission_guard_exhausted", "attemptsUsed": exc.attempts_used,
        "lastGuardCode": last_code,
        "rejectedGuardCodes": list(exc.rejection_codes),
        "missingLineLabels": missing_lines,
        "missingScopeCodes": missing_scope,
        "readTools": exc.read_tools,
        "modelTextAdopted": False, "businessReplyChanged": False,
    }


def start(model_url: str, request_id: str, value: dict) -> tuple[int, dict]:
    if (set(value) != {"seventhReviewRecordSha256", "priorSeventhRowSha256", "operationId"}
            or not isinstance(value.get("seventhReviewRecordSha256"), str)
            or not HEX.fullmatch(value["seventhReviewRecordSha256"])
            or not isinstance(value.get("priorSeventhRowSha256"), str)
            or not HEX.fullmatch(value["priorSeventhRowSha256"])
            or not model_text_review._valid_operation_id(value.get("operationId"))):
        return 422, {"error": "第7稿への差戻し・第7稿のSHAと操作IDを指定してください。"}
    with RUN_LOCK:
        try:
            context = _context(request_id)
        except KeyError:
            return 404, {"error": "案件がありません。"}
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "第7稿への差戻し・未送信業務状態を照合できません。"}
        bound, prior, returned = context
        if (value["seventhReviewRecordSha256"] != returned["recordSha256"]
                or value["priorSeventhRowSha256"] != prior["rowSha256"]):
            return 409, {"error": "差戻しまたは前回Agent原文の保存版が変わりました。"}
        try:
            existing = read(request_id)
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "第8稿の保存行を照合できません。"}
        if existing is not None:
            if existing["operationId"] == value["operationId"]:
                return 200, existing
            return 409, {"error": "この差戻しに対する第8稿は保存済みです。"}
        run_id = "MTR8-" + uuid4().hex[:12].upper()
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
                raise RuntimeError("eighth_revision_basis_changed")
            body = _body(request_id, run_id, value["operationId"], latest,
                         events, revised_text, seconds, controller.now())
            phase = "insert"
            with checks.LOCK, checks._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                final = _context(request_id)
                # The prior immutable reads may be memoized within this HTTP
                # request. Recheck the SQLite heads inside the write
                # transaction before inserting the new row.
                bound_head = db.execute(
                    "SELECT row_sha256 FROM semantic_voltage_resolution_runs WHERE request_id=?",
                    (request_id,),
                ).fetchone()
                seventh_head = db.execute(
                    "SELECT row_sha256, safe_reply_sha256 FROM semantic_model_text_seventh_revisions WHERE request_id=?",
                    (request_id,),
                ).fetchone()
                review_head = db.execute(
                    "SELECT record_sha256, seventh_row_sha256 FROM semantic_model_text_seventh_revision_reviews WHERE request_id=?",
                    (request_id,),
                ).fetchone()
                if (final[0]["rowSha256"] != bound["rowSha256"]
                        or final[1]["rowSha256"] != prior["rowSha256"]
                        or final[2]["recordSha256"] != returned["recordSha256"]
                        or controller.digest(final[0]["reply"]) != body["safeReplySha256"]
                        or bound_head is None
                        or bound_head["row_sha256"] != bound["rowSha256"]
                        or seventh_head is None
                        or seventh_head["row_sha256"] != prior["rowSha256"]
                        or seventh_head["safe_reply_sha256"] != body["safeReplySha256"]
                        or review_head is None
                        or review_head["record_sha256"] != returned["recordSha256"]
                        or review_head["seventh_row_sha256"] != prior["rowSha256"]):
                    raise RuntimeError("eighth_revision_basis_changed_before_save")
                db.execute(
                    f"INSERT INTO {TABLE} VALUES ({','.join('?' for _ in range(14))})",
                    (
                        request_id, value["operationId"], run_id,
                        body["priorSeventhRowSha256"],
                        body["seventhReviewRecordSha256"], body["safeReplySha256"],
                        body["modelId"], body["modelDigest"], controller.canonical(events),
                        revised_text, controller.canonical(body["semanticReview"]),
                        seconds, body["createdAtUtc"], controller.digest(body),
                    ),
                )
        except GuardExhaustedError as exc:
            print(json.dumps({"stage": "guard_exhausted", "attemptsUsed": exc.attempts_used,
                              "readTools": exc.read_tools,
                              "lastGuardCode": exc.rejection_codes[-1] if exc.rejection_codes else None}),
                  file=sys.stderr, flush=True)
            return 422, _guard_exhausted_response(exc)
        except Exception as exc:
            # Do not log model prose, Tool payloads, tokens, or exception text.
            print(json.dumps({"stage": phase, "exceptionType": type(exc).__name__}),
                  file=sys.stderr, flush=True)
            return 409, {"error": "AgentのTool再読取・第8稿・現行版を照合できず、原文を保存しませんでした。"}
        return 201, read(request_id)
