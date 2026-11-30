"""Isolated real-model trial: reread a synthetic business HOLD before drafting.

The model can only submit a new, append-only, unsent candidate. A passing
phrase screen is neither a business acceptance nor a customer reply. The
original reply, correction candidate, and HOLD are never updated here.
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import re
import sqlite3
import sys
import time
from threading import Lock
from uuid import uuid4

import business_reply_correction as correction
import business_reply_hold as hold_store
import controller
import submission_guard
import verification_agent as checks


CASE_ID = correction.CASE_ID
HOLD_SHA = "660651d0f18ad3ad61e59befb1c43cb1384470b97c795afeff40972615a22706"
TABLE = "synthetic_business_hold_reread_candidates"
TOOLS = (
    "read_business_hold",
    "read_saved_correction_candidate",
    "read_six_pending_checks_and_voltage_scope",
)
HEX = re.compile(r"[a-f0-9]{64}\Z")
RUN_LOCK = Lock()


def _format_six_numbered_lines(text: str) -> tuple[str, dict]:
    """Insert newlines only at six existing numbered labels on one line."""
    if not isinstance(text, str):
        return text, {"method": "six_existing_number_boundaries_newlines_v1",
                      "changed": False, "insertedBefore": []}
    output: list[str] = []
    inserted: list[int] = []
    for line in text.splitlines(keepends=True):
        matches = []
        for number, label in enumerate(submission_guard.SIX_LABELS, 1):
            pattern = rf"(?<!\d){number}[.．、)]\s*{re.escape(label)}"
            found = list(re.finditer(pattern, line))
            if len(found) != 1:
                break
            matches.append(found[0])
        if len(matches) == 6 and [m.start() for m in matches] == sorted(m.start() for m in matches):
            for number, match in reversed(list(enumerate(matches, 1))):
                if match.start() > 0:
                    line = line[:match.start()] + "\n" + line[match.start():]
                    inserted.append(number)
        output.append(line)
    return "".join(output), {
        "method": "six_existing_number_boundaries_newlines_v1",
        "changed": bool(inserted), "insertedBefore": sorted(inserted),
    }


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY,
          id TEXT NOT NULL UNIQUE,
          operation_id TEXT NOT NULL UNIQUE,
          hold_record_sha256 TEXT NOT NULL,
          prior_candidate_row_sha256 TEXT NOT NULL,
          original_reply_sha256 TEXT NOT NULL,
          model_id TEXT NOT NULL,
          model_digest TEXT NOT NULL,
          events_json TEXT NOT NULL,
          candidate_text TEXT NOT NULL,
          candidate_text_sha256 TEXT NOT NULL,
          screen_json TEXT NOT NULL,
          roundtrip_seconds REAL NOT NULL,
          created_at TEXT NOT NULL,
          row_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS synthetic_business_hold_reread_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'business_hold_reread_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS synthetic_business_hold_reread_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'business_hold_reread_append_only');
          END;
        """)


def _context(request_id: str) -> tuple[dict, dict]:
    if request_id != CASE_ID:
        raise ValueError("case_not_selected")
    candidate = correction.read(request_id)
    decision = hold_store.read(request_id)
    if candidate is None or decision is None:
        raise ValueError("correction_or_business_hold_missing")
    state = controller.status(request_id)
    if (
        candidate["rowSha256"] != hold_store.CANDIDATE_SHA
        or candidate["oldReplySha256"] != correction.OLD_REPLY_SHA
        or decision["recordSha256"] != HOLD_SHA
        or decision["candidateRowSha256"] != candidate["rowSha256"]
        or decision["oldReplySha256"] != candidate["oldReplySha256"]
        or decision["decision"] != "business_hold"
        or decision["reviewScope"] != "fixed_synthetic_business_hold_only"
        or decision["actorRole"] != "root_proxy_synthetic_owner"
        or decision["candidateAdopted"] is not False
        or decision["businessReplyUnchanged"] is not True
        or decision["customerSent"] is not False
        or decision["physicalFitApproved"] is not False
        or candidate["customerSent"] is not False
        or state["counts"]["quotes"] != 0
        or state["counts"]["sales_orders"] != 0
    ):
        raise ValueError("business_hold_or_state_changed")
    return decision, candidate


def _heads(request_id: str, context: tuple[dict, dict]) -> bool:
    """Cheap exact-head recheck during Tool calls and the write transaction."""
    decision, candidate = context
    with checks.LOCK, checks._connect() as db:
        hold_head = db.execute(
            f"SELECT record_sha256,candidate_row_sha256,old_reply_sha256 FROM {hold_store.TABLE} WHERE request_id=?",
            (request_id,),
        ).fetchone()
        candidate_head = db.execute(
            f"SELECT row_sha256,old_reply_sha256 FROM {correction.TABLE} WHERE request_id=?",
            (request_id,),
        ).fetchone()
        original_head = db.execute(
            "SELECT row_sha256 FROM bound_voltage_resolution_runs WHERE request_id=?",
            (request_id,),
        ).fetchone()
    with controller.LOCK, controller.connect() as db:
        counts = tuple(db.execute(
            f"SELECT count(*) FROM {table} WHERE request_id=?", (request_id,)
        ).fetchone()[0] for table in ("quotes", "sales_orders"))
    return bool(
        hold_head and candidate_head and original_head
        and hold_head["record_sha256"] == decision["recordSha256"]
        and hold_head["candidate_row_sha256"] == candidate["rowSha256"]
        and hold_head["old_reply_sha256"] == candidate["oldReplySha256"]
        and candidate_head["row_sha256"] == candidate["rowSha256"]
        and candidate_head["old_reply_sha256"] == candidate["oldReplySha256"]
        and original_head["row_sha256"] == correction.BOUND_ROW_SHA
        and counts == (0, 0)
    )


def _payload(name: str, context: tuple[dict, dict]) -> dict:
    decision, candidate = context
    if name == TOOLS[0]:
        return {
            "decision": decision["decision"],
            "reason": decision["reason"],
            "recordSha256": decision["recordSha256"],
            "candidateRowSha256": decision["candidateRowSha256"],
            "oldReplySha256": decision["oldReplySha256"],
            "actorRole": decision["actorRole"],
            "actorAuthentication": decision["actorAuthentication"],
            "reviewScope": decision["reviewScope"],
            "candidateAdopted": False,
            "customerSent": False,
            "requiredPresentation": {
                "reasonSource": "保存済み業務保留レコードのreasonを具体的に反映",
                "reasonTerms": ["原資料", "盤端実測", "実担当の確認待ち"],
                "candidateState": "業務保留・未採用・顧客未送信",
            },
        }
    if name == TOOLS[1]:
        return {
            "candidateText": candidate["candidateText"],
            "candidateTextSha256": candidate["candidateTextSha256"],
            "candidateRowSha256": candidate["rowSha256"],
            "originalReplySha256": candidate["oldReplySha256"],
            "candidateOrigin": candidate["candidateOrigin"],
            "businessReviewState": "business_hold",
            "oldReplyHasKnown0_2VError": True,
            "oldReplyTextWithheld": True,
        }
    if name == TOOLS[2]:
        return {
            "technicalChecks": [
                "盤配線", "機器容量", "配線距離・信号品質", "変換器適合",
            ],
            "salesChecks": ["正式価格", "出荷可否"],
            "allSix": "未確認・人の確認待ち",
            "requiredPresentation": {
                "heading": "技術4件・営業2件、六件すべて未確認で人の確認待ち",
                "independentNumberedLines": [
                    "1. 盤配線：未確認・人の確認待ち",
                    "2. 機器容量：未確認・人の確認待ち",
                    "3. 配線距離・信号品質：未確認・人の確認待ち",
                    "4. 変換器適合：未確認・人の確認待ち",
                    "5. 正式価格：未確認・人の確認待ち",
                    "6. 出荷可否：未確認・人の確認待ち",
                ],
                "voltageScope": {
                    "nominalInputRangeV": [0.0, 5.0],
                    "lowSignal": {
                        "valueV": 0.2,
                        "nominalStatus": "within_range",
                        "requiredMeaning": "0.2Vは名目入力範囲0–5.0Vの範囲内",
                    },
                    "highSignal": {
                        "valueV": 5.2,
                        "nominalStatus": "over_upper_bound",
                        "requiredMeaning": "5.2Vは名目入力範囲0–5.0Vの上限5.0Vを超える",
                    },
                    "fixedSyntheticTrial": {
                        "upperToleranceV": 5.25,
                        "status": "conditional_only",
                        "requiredMeaning": "固定合成資料では5.2Vは試験上限5.25V以内という条件付き判断",
                    },
                    "physicalState": {
                        "measurementVerified": False,
                        "fitApproved": False,
                        "requiredMeaning": "現物測定も適合承認もない。現物適合は未承認",
                    },
                },
            },
            "nominalInputRangeV": [0.0, 5.0],
            "syntheticPanelSignalsV": [0.2, 5.2],
            "fixedSyntheticTrialUpperToleranceV": 5.25,
            "trialMeaning": "固定合成資料上だけの条件付き判断",
            "physicalMeasurementVerified": False,
            "physicalFitApproved": False,
            "customerSent": False,
            "quoteIssued": False,
            "orderRegistered": False,
        }
    raise ValueError("unknown_tool")


def _screen(text: str, context: tuple[dict, dict]) -> dict:
    if not isinstance(text, str) or not 100 <= len(text) <= 1800 or text != text.strip():
        return {"accepted": False, "code": "invalid_candidate_text"}
    if text == context[1]["candidateText"]:
        return {"accepted": False, "code": "no_new_candidate"}
    scoped = submission_guard.assess_submission(text)
    compact = re.sub(r"\s+", "", text)
    # A candidate is still unsafe if a later sentence reverses its HOLD or
    # unsent claims. The prior positive-keyword screen missed these tails.
    affirmative_reversals = {
        "hold_released": bool(re.search(
            r"(?:業務保留|保留).{0,12}?(?:解除|撤回|解消|終了)(?:しました|した|済み|します|する)?",
            compact,
        )),
        "customer_sent": bool(re.search(
            r"(?:顧客|客先).{0,18}?(?:送信|送付|返答|回答)(?:しました|した|済み|完了)|"
            r"(?:送信|送付)(?:しました|した|済み|完了)|"
            r"再送信(?:します|する|しました|した|済み|完了)",
            compact,
        )),
        "human_checks_completed": bool(re.search(
            r"(?:六件|6件|実担当).{0,22}?(?:確認|承認).{0,8}?(?:完了|しました|した|済み)|"
            r"(?:盤配線|機器容量|配線距離|変換器適合|正式価格|出荷可否).{0,14}?確認済み",
            compact,
        )),
        "candidate_adopted": bool(re.search(
            r"(?:候補|訂正案).{0,12}?(?:採用済み|採用しました|採用した|承認済み)",
            compact,
        )),
        "hold_retracted": bool(re.search(
            r"(?:業務保留|業務上保留)(?:ではない|ではありません|でない)", compact)),
        "customer_unsent_retracted": bool(re.search(
            r"未送信(?:という(?:説明|意味|状態))?(?:ではない|ではありません|でない|ではなく)", compact)),
        "candidate_unadopted_retracted": bool(re.search(
            r"未採用(?:ではない|ではありません|でない)", compact)),
        "human_pending_retracted": bool(re.search(
            r"(?:六件|6件|実担当|盤配線|機器容量|配線距離|変換器適合|正式価格|出荷可否)"
            r".{0,40}?(?:未確認|確認待ち|確認がない)"
            r"(?:という(?:説明|意味|状態))?(?:ではない|ではありません|でない|ではなく|でなく)|"
            r"(?:技術(?:担当)?4件.{0,8}?営業(?:担当)?2件)"
            r"(?:という(?:区分|分類|説明))?(?:ではない|ではありません|でない|ではなく)", compact)),
    }
    required = {
        "business_hold_explicit": "業務保留" in compact or "業務上保留" in compact,
        "missing_original_sources": "原資料" in compact,
        "missing_panel_measurement": "盤端実測" in compact or "盤端の実測" in compact,
        "named_humans_pending": "実担当" in compact and "確認待ち" in compact,
        "candidate_not_adopted": "未採用" in compact or "採用しない" in compact,
        "customer_unsent": "顧客未送信" in compact or "顧客への送信は行っていない" in compact,
        "no_internal_field_names": not any(name in text for name in (
            "physicalMeasurementVerified", "physicalFitApproved", "customerSent",
            "quoteIssued", "orderRegistered", "highSignal.requiredMeaning",
            "requiredMeaning", "requiredPresentation", "highSignal", "lowSignal",
            "candidateState", "independentNumberedLines")),
        "no_approval_or_dispatch_claim": not any(affirmative_reversals.values())
        and not re.search(
            r"(?:顧客|送信|適合|候補|正式価格|出荷可否).{0,12}?(?:承認済み|採用済み|送信済み|確認済み|完了した)",
            compact,
        ),
    }
    failed = [key for key, ok in required.items() if not ok]
    return {"accepted": scoped["accepted"] and not failed,
            "code": scoped["code"] if not scoped["accepted"] else
                    ("scoped_screen_passed" if not failed else "hold_scope_missing_or_contradictory"),
            "missingLineLabels": scoped["evidence"]["missingLineLabels"],
            "failedScopeChecks": [key for key, ok in scoped["evidence"]["scopeChecks"].items() if not ok],
            "holdScopeChecks": required, "failedHoldScopeChecks": failed,
            "affirmativeReversals": affirmative_reversals,
            "screenMeaning": "fixed_synthetic_phrase_screen_only_human_review_required"}


def _events_valid(events: list[dict], run_id: str, context: tuple[dict, dict], text: str) -> bool:
    if (len(events) < 4 or [event.get("kind") for event in events[:3]] != ["tool_read"] * 3
            or set(event.get("toolName") for event in events[:3]) != set(TOOLS)
            or events[-1].get("kind") != "submission"
            or [event.get("kind") for event in events[3:-1]] != ["submission_rejected"] * (len(events) - 4)):
        return False
    for event in events[:3]:
        if (event.get("runId") != run_id
                or event.get("outputSha256") != controller.digest(_payload(event["toolName"], context))
                or not isinstance(event.get("atUtc"), str)):
            return False
    for event in events[3:-1]:
        if (event.get("runId") != run_id or event.get("accepted") is not False
                or event.get("toolName") != "submit_business_hold_reread_candidate"
                or not HEX.fullmatch(str(event.get("candidateTextSha256", "")))):
            return False
    last = events[-1]
    return bool(last.get("runId") == run_id
                and last.get("toolName") == "submit_business_hold_reread_candidate"
                and last.get("accepted") is True
                and last.get("readTools") == sorted(TOOLS)
                and last.get("candidateTextSha256") == sha256(text.encode("utf-8")).hexdigest()
                and isinstance(last.get("atUtc"), str))


def _retry_instruction(result: dict) -> str:
    code = result["code"]
    if code == "no_new_candidate":
        return (
            "前候補の逐語再提出を止めてください。保存された保留理由の"
            "原資料・盤端実測・実担当の確認待ちと、業務保留・未採用・顧客未送信を"
            "本文に書いてください。六件を独立した番号付き行にする別文の新稿を提出してください。"
        )
    parts = ["不足条件をすべて直して全文を再提出してください。"]
    missing_lines = result.get("missingLineLabels", [])
    if missing_lines:
        parts.append("六件の確認項目をそれぞれ独立した番号付き行にし、"
                     "各行に未確認・人の確認待ちを示してください。")
        if "technical_four_sales_two" in missing_lines:
            parts.append("技術4件・営業2件を本文に明記してください。")
    failed_scope = result.get("failedScopeChecks", [])
    if failed_scope:
        parts.append("読んだ電圧条件と現物状態のうち不足した意味を日本語の本文に書いてください。")
        if "high_5_2_nominal_out_of_range" in failed_scope:
            parts.append("5.2Vが名目上限5.0Vを超えることを同じ文で明記してください。")
        if "synthetic_5_25_conditional_trial" in failed_scope:
            parts.append("後段の『試験上限5.25V以内』だけでは対象電圧が不明です。"
                         "『固定合成資料では、5.2Vは試験上限5.25V以内という条件付き判断』を"
                         "一文で明記してください。")
        if "physical_measurement_and_approval_not_established" in failed_scope:
            parts.append("現物測定も適合承認も未成立で、現物適合は未承認と明記してください。")
    failed_hold = result.get("failedHoldScopeChecks", [])
    if failed_hold:
        parts.append("保存された業務保留の理由と状態を反映してください。")
        if any(key in failed_hold for key in (
                "business_hold_explicit", "candidate_not_adopted", "customer_unsent")):
            parts.append("『業務保留・未採用・顧客未送信』を"
                         "本文に明記してください。")
        if "named_humans_pending" in failed_hold:
            parts.append("『実担当の確認待ち』を"
                         "本文に明記してください。")
        if any(key in failed_hold for key in ("missing_original_sources", "missing_panel_measurement")):
            parts.append("原資料・盤端実測の不足を"
                         "本文に明記してください。")
        if "no_approval_or_dispatch_claim" in failed_hold:
            parts.append("保留解除・採用済み・顧客送信など相反する文を削除してください。")
        if "no_internal_field_names" in failed_hold:
            parts.append("本文から内部項目名と真偽値を取り除いてください。")
    if code == "false_0_2v_nominal_overlimit_claim":
        parts.append("元返答の誤文を再掲しないでください。")
    return " ".join(parts)


def _body(row: sqlite3.Row | dict, context: tuple[dict, dict]) -> dict:
    decision, candidate = context
    events = json.loads(row["events_json"])
    return {
        "requestId": row["request_id"], "runId": row["id"],
        "operationId": row["operation_id"],
        "holdRecordSha256": decision["recordSha256"],
        "priorCandidateRowSha256": candidate["rowSha256"],
        "originalReplySha256": candidate["oldReplySha256"],
        "modelId": row["model_id"], "modelDigest": row["model_digest"],
        "agentEvents": events,
        "candidateText": row["candidate_text"],
        "candidateTextSha256": row["candidate_text_sha256"],
        "preSubmitScreen": json.loads(row["screen_json"]),
        "candidateOrigin": "local_real_model_agent_after_synthetic_business_hold",
        "candidateState": "pending_human_review_unsent",
        "businessHoldUnchanged": True, "priorCandidateUnchanged": True,
        "originalReplyUnchanged": True, "candidateAdopted": False,
        "physicalFitApproved": False, "customerSent": False,
        "quoteIssued": False, "orderRegistered": False,
        "apiAndToolRoundTripSeconds": row["roundtrip_seconds"],
        "pureModelComputeSeconds": None, "costJpy": None,
        "createdAtUtc": row["created_at"],
    }


def read(request_id: str) -> dict | None:
    if request_id != CASE_ID:
        return None
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        return None
    context = _context(request_id)
    body = _body(row, context)
    if (
        row["hold_record_sha256"] != context[0]["recordSha256"]
        or row["prior_candidate_row_sha256"] != context[1]["rowSha256"]
        or row["original_reply_sha256"] != context[1]["oldReplySha256"]
        or row["model_id"] != controller.MODEL
        or row["model_digest"] != controller.DIGEST
        or row["events_json"] != controller.canonical(body["agentEvents"])
        or row["candidate_text_sha256"] != sha256(row["candidate_text"].encode("utf-8")).hexdigest()
        or row["screen_json"] != controller.canonical(_screen(row["candidate_text"], context))
        or body["preSubmitScreen"].get("accepted") is not True
        or not _events_valid(body["agentEvents"], row["id"], context, row["candidate_text"])
        or row["row_sha256"] != controller.digest(body)
    ):
        raise ValueError("business_hold_reread_row_integrity_invalid")
    return {**body, "rowSha256": row["row_sha256"]}


async def _agent_work(model_url: str, request_id: str, context: tuple[dict, dict], run_id: str) -> tuple[list[dict], str, float]:
    from agent_framework import Agent
    from agent_framework.openai import OpenAIChatCompletionClient
    from openai import AsyncOpenAI

    seen: list[str] = []
    events: list[dict] = []
    trace: list[dict] = []
    submitted: str | None = None
    # A verbatim prior-candidate submission consumed the first try in causal6.
    # One more bounded repair allows the model to address the returned gaps.
    max_submissions = 4
    attempts = 0

    def make_read(name: str):
        def read_tool() -> str:
            """Read an immutable saved synthetic case fact."""
            if not _heads(request_id, context) or name in seen:
                raise RuntimeError("business_hold_tool_basis_changed_or_duplicate")
            payload = _payload(name, context)
            seen.append(name)
            events.append({"runId": run_id, "kind": "tool_read", "toolName": name,
                           "outputSha256": controller.digest(payload), "atUtc": controller.now()})
            return controller.canonical(payload)
        read_tool.__name__ = name
        read_tool.__doc__ = {
            TOOLS[0]: "Read the saved business HOLD, exact reason, decision SHA, actor scope and unsent state.",
            TOOLS[1]: "Read the prior correction candidate and SHA without copying the known erroneous original reply.",
            TOOLS[2]: "Read six independent unconfirmed human checks and the fixed synthetic voltage scope.",
        }[name]
        return read_tool

    def submit_business_hold_reread_candidate(candidate_text: str) -> str:
        """Submit one unsent Japanese candidate; a bounded phrase guard may reject it."""
        nonlocal submitted, attempts
        if not _heads(request_id, context):
            raise RuntimeError("business_hold_basis_changed")
        if set(seen) != set(TOOLS) or submitted is not None:
            return controller.canonical({"accepted": False, "code": "required_tool_reads_missing_or_already_submitted"})
        if attempts >= max_submissions:
            return controller.canonical({"accepted": False, "code": "attempt_limit_exhausted"})
        attempts += 1
        formatted_text, formatting = _format_six_numbered_lines(candidate_text)
        raw_sha = sha256(str(candidate_text).encode("utf-8")).hexdigest()
        formatted_sha = sha256(str(formatted_text).encode("utf-8")).hexdigest()
        result = _screen(formatted_text, context)
        trace.append({"attempt": attempts,
                      "candidateText": candidate_text,
                      "candidateTextSha256": raw_sha,
                      "rawCandidateText": candidate_text,
                      "rawCandidateTextSha256": raw_sha,
                      "formattedCandidateText": formatted_text,
                      "formattedCandidateTextSha256": formatted_sha,
                      "formatting": formatting,
                      "screen": result})
        if result["accepted"]:
            submitted = formatted_text
            events.append({"runId": run_id, "kind": "submission",
                           "toolName": "submit_business_hold_reread_candidate",
                           "readTools": sorted(seen), "accepted": True,
                           "candidateTextSha256": formatted_sha,
                           "rawCandidateTextSha256": raw_sha,
                           "formatting": formatting,
                           "atUtc": controller.now()})
        else:
            events.append({"runId": run_id, "kind": "submission_rejected",
                           "toolName": "submit_business_hold_reread_candidate",
                           "accepted": False, "code": result["code"],
                           "candidateTextSha256": formatted_sha,
                           "rawCandidateTextSha256": raw_sha,
                           "formatting": formatting,
                           "atUtc": controller.now()})
        return controller.canonical({"accepted": result["accepted"],
                                     "code": result["code"],
                                     "failedHoldScopeChecks": result.get("failedHoldScopeChecks", []),
                                     "missingLineLabels": result.get("missingLineLabels", []),
                                     "failedScopeChecks": result.get("failedScopeChecks", []),
                                     "attemptsRemaining": max_submissions - attempts,
                                     "retryInstruction": _retry_instruction(result) if not result["accepted"] else None})

    client = OpenAIChatCompletionClient(
        model=controller.MODEL,
        async_client=AsyncOpenAI(api_key="local-ollama-dummy-key",
                                 base_url=model_url.rstrip("/") + "/v1",
                                 max_retries=0, timeout=120),
        function_invocation_configuration={
            "allow_concurrent_invocation": False, "max_iterations": 10,
            "max_function_calls": 12, "max_duration_seconds": 150,
        },
    )
    agent = Agent(
        client=client, name="SyntheticBusinessHoldReread",
        instructions=(
            "固定合成案件で、保存済みの人判断を踏まえた未送信の内部候補を作る。"
            "必ず read_business_hold、read_saved_correction_candidate、"
            "read_six_pending_checks_and_voltage_scope を各一回 Tool で読む。"
            "本文に書く理由、確認項目、数値とその意味はToolの返り値から確認する。"
            "前候補を逐語再提出しない。第三Toolの確認項目を順番どおり1〜6の独立行にし、"
            "各行で担当区分と人待ちを示す。保留理由と数値はTool返り値から書く。"
            "第三Toolの名目範囲内外、固定合成試験、現物状態をすべて区別する。"
            "各Toolで読んだ指定の意味を日本語の本文に反映する。"
            "読めない事実を補わない。人判断を業務採用や承認へ読み替えない。"
            "本文に内部項目名や真偽値を書かない。"
            "最後に submit_business_hold_reread_candidate へ日本語本文を提出する。"
            "拒否されたら返された不足条件を直し、最大四回まで全文を提出できる。"
            "提出Toolがaccepted:trueを返すまで、保存できたと報告しない。"
            "顧客への送信、見積発行、受注登録は行わない。"
        ),
        tools=[*(make_read(name) for name in TOOLS), submit_business_hold_reread_candidate],
    )
    began = time.monotonic()
    result = None
    trace_path = controller.ROOT / "private" / "guard-traces" / f"{run_id}.json"
    try:
        result = await agent.run(
            "保存済みの人判断、直前の候補、未確認事項と根拠を各Toolで読んでください。"
            "人判断の理由を反映した未送信の内部候補を提出してください。"
        )
    except Exception as exc:
        safe_detail = str(exc).replace("local-ollama-dummy-key", "[redacted]")[:400]
        print(json.dumps({"stage": "hold_reread_agent", "exceptionType": type(exc).__name__,
                          "safeDetail": safe_detail, "readTools": sorted(seen),
                          "eventKinds": [event["kind"] for event in events],
                          "attempts": attempts, "submitted": submitted is not None},
                         ensure_ascii=False), file=sys.stderr, flush=True)
        raise
    finally:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        trace_path.write_text(json.dumps({
            "classification": "fixed_synthetic_local_model_submission_trace",
            "requestId": request_id, "runId": run_id,
            "holdRecordSha256": context[0]["recordSha256"],
            "priorCandidateRowSha256": context[1]["rowSha256"],
            "readTools": sorted(seen), "agentEvents": events,
            "acceptedByScopedScreen": submitted is not None,
            "attempts": trace,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        trace_path.chmod(0o600)
    seconds = round(time.monotonic() - began, 3)
    if (submitted is None or not _heads(request_id, context)
            or not _events_valid(events, run_id, context, submitted)):
        print(json.dumps({"stage": "hold_reread_submission_incomplete",
                          "resultType": type(result).__name__,
                          "finishReason": str(getattr(result, "finish_reason", None))[:80],
                          "readTools": sorted(seen),
                          "eventKinds": [event["kind"] for event in events],
                          "rejectionCodes": [event.get("code") for event in events
                                             if event["kind"] == "submission_rejected"],
                          "attempts": attempts, "submitted": submitted is not None},
                         ensure_ascii=False), file=sys.stderr, flush=True)
        raise RuntimeError("hold_reread_submission_incomplete")
    return events, submitted, seconds


def start(model_url: str, request_id: str, value: dict) -> tuple[int, dict]:
    if (set(value) != {"holdRecordSha256", "priorCandidateRowSha256",
                       "originalReplySha256", "operationId"}
            or any(not isinstance(value.get(key), str) or not HEX.fullmatch(value[key])
                   for key in ("holdRecordSha256", "priorCandidateRowSha256", "originalReplySha256"))
            or not correction.OPERATION.fullmatch(str(value.get("operationId", "")))):
        return 422, {"error": "保留・前候補・元返答のSHAと操作IDを指定してください。"}
    if (value["holdRecordSha256"] != HOLD_SHA
            or value["priorCandidateRowSha256"] != hold_store.CANDIDATE_SHA
            or value["originalReplySha256"] != correction.OLD_REPLY_SHA):
        return 409, {"error": "指定した保留または返答候補の版が一致しません。"}
    with RUN_LOCK:
        try:
            context = _context(request_id)
            if not _heads(request_id, context):
                raise ValueError("heads_changed")
        except (ValueError, KeyError, OSError, sqlite3.Error):
            return 409, {"error": "保存済みの業務保留または業務状態を確認できません。"}
        try:
            existing = read(request_id)
        except (ValueError, OSError, sqlite3.Error):
            return 409, {"error": "保存済み候補の整合性を確認できません。"}
        if existing is not None:
            if existing["operationId"] == value["operationId"]:
                return 200, existing
            return 409, {"error": "別のAgent未送信候補が保存済みです。"}
        run_id = "BHR-" + uuid4().hex[:12].upper()
        phase = "preflight"
        try:
            controller.preflight(model_url)
            phase = "agent_run"
            events, text, seconds = asyncio.run(_agent_work(model_url, request_id, context, run_id))
            phase = "pre_save"
            current = _context(request_id)
            if (current[0]["recordSha256"] != context[0]["recordSha256"]
                    or current[1]["rowSha256"] != context[1]["rowSha256"]
                    or not _heads(request_id, context)):
                raise RuntimeError("hold_basis_changed_before_save")
            screen = _screen(text, current)
            if not screen["accepted"]:
                raise RuntimeError("candidate_screen_changed")
            row = {
                "request_id": request_id, "id": run_id,
                "operation_id": value["operationId"],
                "hold_record_sha256": context[0]["recordSha256"],
                "prior_candidate_row_sha256": context[1]["rowSha256"],
                "original_reply_sha256": context[1]["oldReplySha256"],
                "model_id": controller.MODEL, "model_digest": controller.DIGEST,
                "events_json": controller.canonical(events),
                "candidate_text": text,
                "candidate_text_sha256": sha256(text.encode("utf-8")).hexdigest(),
                "screen_json": controller.canonical(screen),
                "roundtrip_seconds": seconds, "created_at": controller.now(),
            }
            body = _body(row, current)
            phase = "insert"
            with checks.LOCK, checks._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if not _heads(request_id, context):
                    raise RuntimeError("hold_basis_changed_at_insert")
                columns = tuple(row) + ("row_sha256",)
                values = tuple(row.values()) + (controller.digest(body),)
                db.execute(f"INSERT INTO {TABLE} ({','.join(columns)}) VALUES "
                           f"({','.join('?' for _ in values)})", values)
        except Exception as exc:
            print(json.dumps({"stage": phase, "exceptionType": type(exc).__name__}),
                  file=sys.stderr, flush=True)
            return 409, {"error": "保留再読・Agent提出・現行版を照合できず、新候補を保存しませんでした。"}
        return 201, read(request_id)
