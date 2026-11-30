"""Isolated structured reread of a saved synthetic business HOLD.

The model reads three immutable tools and submits facts only. The application
validates the complete JSON object, renders Japanese text itself, and appends
one unsent candidate to the copied verification database. No original business
row is updated and no model-authored prose is stored in the candidate table.
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import business_hold_reread_agent as previous
import controller
import fixture_trace
import verification_agent as checks


CASE_ID = previous.CASE_ID
TABLE = "synthetic_structured_business_hold_reread_candidates"
SUBMIT_TOOL = "submit_structured_hold_reread"
MAX_SUBMISSIONS = 4
HEX = re.compile(r"[a-f0-9]{64}\Z")
TRACE_DIR = controller.ROOT / "private" / "structured-hold-traces"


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
          structured_json TEXT NOT NULL,
          structured_sha256 TEXT NOT NULL,
          events_json TEXT NOT NULL,
          trace_sha256 TEXT NOT NULL,
          candidate_text TEXT NOT NULL,
          candidate_text_sha256 TEXT NOT NULL,
          roundtrip_seconds REAL NOT NULL,
          created_at TEXT NOT NULL,
          row_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS structured_hold_reread_no_update
          BEFORE UPDATE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'structured_hold_reread_append_only');
          END;
        CREATE TRIGGER IF NOT EXISTS structured_hold_reread_no_delete
          BEFORE DELETE ON {TABLE} BEGIN
            SELECT RAISE(ABORT, 'structured_hold_reread_append_only');
          END;
        """)


def _context(request_id: str) -> tuple[dict, dict]:
    context = previous._context(request_id)
    if not previous._heads(request_id, context):
        raise ValueError("business_hold_or_original_head_changed")
    return context


def _expected(context: tuple[dict, dict]) -> dict:
    """Build the one allowed JSON value from the three Tool return values."""
    hold, prior = (previous._payload(name, context) for name in previous.TOOLS[:2])
    scope = previous._payload(previous.TOOLS[2], context)
    voltage = scope["requiredPresentation"]["voltageScope"]
    if (hold["decision"] != "business_hold"
            or hold["candidateAdopted"] is not False
            or hold["customerSent"] is not False
            or prior["businessReviewState"] != "business_hold"
            or prior["oldReplyHasKnown0_2VError"] is not True
            or prior["oldReplyTextWithheld"] is not True
            or scope["technicalChecks"] != ["盤配線", "機器容量", "配線距離・信号品質", "変換器適合"]
            or scope["salesChecks"] != ["正式価格", "出荷可否"]
            or scope["nominalInputRangeV"] != [0.0, 5.0]
            or scope["syntheticPanelSignalsV"] != [0.2, 5.2]
            or scope["fixedSyntheticTrialUpperToleranceV"] != 5.25
            or scope["physicalMeasurementVerified"] is not False
            or scope["physicalFitApproved"] is not False
            or scope["customerSent"] is not False
            or scope["quoteIssued"] is not False
            or scope["orderRegistered"] is not False
            or voltage["lowSignal"]["nominalStatus"] != "within_range"
            or voltage["highSignal"]["nominalStatus"] != "over_upper_bound"
            or voltage["fixedSyntheticTrial"]["status"] != "conditional_only"
            or voltage["physicalState"]["measurementVerified"] is not False
            or voltage["physicalState"]["fitApproved"] is not False):
        raise ValueError("fixed_synthetic_tool_scope_changed")
    checks_out = ([{"label": label, "owner": "技術担当", "pending": True}
                   for label in scope["technicalChecks"]]
                  + [{"label": label, "owner": "営業担当", "pending": True}
                     for label in scope["salesChecks"]])
    return {
        "caseId": CASE_ID,
        "holdDecision": hold["decision"],
        "holdRecordSha256": hold["recordSha256"],
        "priorCandidateRowSha256": prior["candidateRowSha256"],
        "originalReplySha256": prior["originalReplySha256"],
        "checks": checks_out,
        "voltage": {
            "nominalRangeV": voltage["nominalInputRangeV"],
            "lowV": voltage["lowSignal"]["valueV"],
            "lowWithinNominal": True,
            "highV": voltage["highSignal"]["valueV"],
            "highAboveNominal": True,
            "syntheticUpperToleranceV": voltage["fixedSyntheticTrial"]["upperToleranceV"],
            "syntheticTrialConditional": True,
            "physicalMeasurementVerified": False,
            "physicalFitApproved": False,
        },
        "candidateAdopted": False,
        "customerSent": False,
    }


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> object:
    raise ValueError("nonfinite_json_number")


def _difference(actual: object, expected: object, path: str = "$") -> dict | None:
    """Compare exact JSON shape and values; JSON integer/decimal are one number type."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return {"path": path, "code": "object_required"}
        if set(actual) != set(expected):
            return {"path": path, "code": "keys_mismatch",
                    "missingKeys": sorted(set(expected) - set(actual)),
                    "extraKeys": sorted(set(actual) - set(expected))}
        for key in expected:
            difference = _difference(actual[key], expected[key], path + "." + key)
            if difference:
                return difference
        return None
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return {"path": path, "code": "array_shape_mismatch",
                    "expectedLength": len(expected)}
        for index, (actual_item, expected_item) in enumerate(zip(actual, expected)):
            difference = _difference(actual_item, expected_item, path + f"[{index}]")
            if difference:
                return difference
        return None
    if isinstance(expected, bool):
        same = type(actual) is bool and actual is expected
    elif isinstance(expected, (float, int)):
        same = type(actual) in (float, int) and actual == expected
    else:
        same = type(actual) is type(expected) and actual == expected
    return None if same else {"path": path, "code": "type_or_value_mismatch",
                              "expected": expected}


def validate_submission(raw: object, context: tuple[dict, dict]) -> tuple[dict | None, dict]:
    """Accept only the full literal JSON object; reject prose, duplicate and extra keys."""
    if not isinstance(raw, str) or not 2 <= len(raw) <= 12000:
        return None, {"accepted": False, "code": "json_string_required"}
    try:
        parsed = json.loads(raw, object_pairs_hook=_no_duplicates,
                            parse_constant=_reject_constant)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return None, {"accepted": False, "code": "invalid_json",
                      "detail": str(exc)[:100]}
    expected = _expected(context)
    difference = _difference(parsed, expected)
    if difference:
        return None, {"accepted": False, "code": "schema_or_source_mismatch", **difference}
    return expected, {"accepted": True, "code": "complete_source_matched_structure"}


def render_candidate(proposal: dict, context: tuple[dict, dict]) -> str:
    if _difference(proposal, _expected(context)):
        raise ValueError("unvalidated_structure")
    reason = context[0]["reason"]
    voltage = proposal["voltage"]
    lines = [f"{number}. {item['label']}（{item['owner']}）：未確認・実担当の確認待ち"
             for number, item in enumerate(proposal["checks"], 1)]
    return "\n".join([
        f"案件{proposal['caseId']}の合成担当役は、次の理由で業務保留を保存しました：{reason}",
        "合成担当役による保存であり、実担当の確認と業務採用は済んでいません。",
        f"固定合成の盤端模擬信号{voltage['lowV']:g}Vは名目入力0–5.0V内です。"
        f"{voltage['highV']:g}Vは名目上限5.0Vを超えます。"
        f"固定合成資料では{voltage['highV']:g}Vは試験上限"
        f"{voltage['syntheticUpperToleranceV']:g}V以内という条件付き判断です。"
        "現物測定も適合承認もありません。",
        "技術4件・営業2件はすべて未確認で、人による確認を待っています。",
        *lines,
        "この候補は業務未採用・顧客未送信です。見積発行と受注登録も行っていません。",
    ])


def _trace_path(run_id: str) -> Path:
    return TRACE_DIR / f"{run_id}.json"


def _write_trace(run_id: str, trace: dict) -> str:
    TRACE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _trace_path(run_id)
    encoded = controller.canonical(trace).encode("utf-8")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    return sha256(encoded).hexdigest()


def _body(row: dict | object) -> dict:
    return {
        "requestId": row["request_id"], "runId": row["id"],
        "operationId": row["operation_id"],
        "holdRecordSha256": row["hold_record_sha256"],
        "priorCandidateRowSha256": row["prior_candidate_row_sha256"],
        "originalReplySha256": row["original_reply_sha256"],
        "modelId": row["model_id"], "modelDigest": row["model_digest"],
        "structuredFacts": json.loads(row["structured_json"]),
        "structuredFactsSha256": row["structured_sha256"],
        "agentEvents": json.loads(row["events_json"]),
        "traceSha256": row["trace_sha256"],
        "candidateText": row["candidate_text"],
        "candidateTextSha256": row["candidate_text_sha256"],
        "candidateOrigin": "local_real_model_structured_facts_server_rendered",
        "candidateState": "pending_human_review_unsent",
        "businessHoldUnchanged": True, "priorCandidateUnchanged": True,
        "originalReplyUnchanged": True, "candidateAdopted": False,
        "physicalMeasurementVerified": False, "physicalFitApproved": False,
        "customerSent": False, "quoteIssued": False, "orderRegistered": False,
        "apiAndToolRoundTripSeconds": row["roundtrip_seconds"],
        "pureModelComputeSeconds": None, "costJpy": None,
        "createdAtUtc": row["created_at"],
    }


def _events_valid(events: object, run_id: str, context: tuple[dict, dict],
                  structured_sha: str) -> bool:
    if (not isinstance(events, list) or len(events) < 4 or len(events) > 3 + MAX_SUBMISSIONS
            or [e.get("kind") for e in events[:3]] != ["tool_read"] * 3
            or set(e.get("toolName") for e in events[:3]) != set(previous.TOOLS)
            or events[-1].get("kind") != "submission"
            or any(e.get("kind") != "submission_rejected" for e in events[3:-1])):
        return False
    for event in events[:3]:
        if (event.get("runId") != run_id or event.get("atUtc") is None
                or event.get("outputSha256") != controller.digest(
                    previous._payload(event["toolName"], context))):
            return False
    return bool(all(e.get("runId") == run_id and e.get("accepted") is False
                    and e.get("toolName") == SUBMIT_TOOL for e in events[3:-1])
                and events[-1].get("runId") == run_id
                and events[-1].get("toolName") == SUBMIT_TOOL
                and events[-1].get("accepted") is True
                and events[-1].get("readTools") == sorted(previous.TOOLS)
                and events[-1].get("structuredFactsSha256") == structured_sha)


def read(request_id: str) -> dict | None:
    if request_id != CASE_ID:
        return None
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        return None
    context = _context(request_id)
    expected = _expected(context)
    structured = json.loads(row["structured_json"])
    events = json.loads(row["events_json"])
    trace_path = _trace_path(row["id"])
    body = _body(row)
    if (row["hold_record_sha256"] != context[0]["recordSha256"]
            or row["prior_candidate_row_sha256"] != context[1]["rowSha256"]
            or row["original_reply_sha256"] != context[1]["oldReplySha256"]
            or row["model_id"] != controller.MODEL
            or row["model_digest"] != controller.DIGEST
            or row["structured_json"] != controller.canonical(expected)
            or _difference(structured, expected)
            or row["structured_sha256"] != controller.digest(expected)
            or row["events_json"] != controller.canonical(events)
            or not _events_valid(events, row["id"], context, row["structured_sha256"])
            or not fixture_trace.verified(trace_path, row["trace_sha256"])
            or row["candidate_text"] != render_candidate(expected, context)
            or row["candidate_text_sha256"] != sha256(row["candidate_text"].encode()).hexdigest()
            or row["row_sha256"] != controller.digest(body)):
        raise ValueError("structured_hold_reread_row_integrity_invalid")
    return {**body, "rowSha256": row["row_sha256"], "tracePath": str(trace_path)}


async def _agent_work(model_url: str, request_id: str,
                      context: tuple[dict, dict], run_id: str) -> tuple[list[dict], dict, float, str]:
    parsed_url = urlparse(model_url)
    if parsed_url.scheme != "http" or parsed_url.hostname not in ("127.0.0.1", "localhost"):
        raise ValueError("native_ollama_must_be_loopback_http")
    seen: list[str] = []
    events: list[dict] = []
    trace: dict = {"runId": run_id, "caseId": request_id,
                   "classification": "local_real_ollama_native_think_false_synthetic_immutable_tools",
                   "toolOutputs": [], "submissions": [], "modelTurns": [],
                   "startedAtUtc": controller.now()}
    accepted: dict | None = None
    attempts = 0

    def make_read(name: str):
        def read_tool() -> str:
            """Read one immutable saved synthetic business fact."""
            if not previous._heads(request_id, context) or name in seen:
                raise RuntimeError("business_hold_tool_basis_changed_or_duplicate")
            payload = previous._payload(name, context)
            seen.append(name)
            item = {"runId": run_id, "kind": "tool_read", "toolName": name,
                    "outputSha256": controller.digest(payload), "atUtc": controller.now()}
            events.append(item)
            trace["toolOutputs"].append({**item, "output": payload})
            return controller.canonical(payload)
        read_tool.__name__ = name
        read_tool.__doc__ = {
            previous.TOOLS[0]: "Read the saved synthetic business HOLD, reason and exact decision SHA.",
            previous.TOOLS[1]: "Read the prior unsent candidate and original reply SHA.",
            previous.TOOLS[2]: "Read six pending checks and fixed synthetic voltage/physical scope.",
        }[name]
        return read_tool

    def submit_structured_hold_reread(proposal_json: str) -> str:
        """Submit one complete JSON object of facts; free-form prose is never stored."""
        nonlocal accepted, attempts
        if not previous._heads(request_id, context):
            raise RuntimeError("business_hold_basis_changed")
        if set(seen) != set(previous.TOOLS) or accepted is not None:
            return controller.canonical({"accepted": False,
                                         "code": "required_reads_missing_or_already_accepted"})
        if attempts >= MAX_SUBMISSIONS:
            return controller.canonical({"accepted": False, "code": "attempt_limit_exhausted"})
        attempts += 1
        proposal, verdict = validate_submission(proposal_json, context)
        raw_sha = sha256(str(proposal_json).encode("utf-8")).hexdigest()
        trace["submissions"].append({"attempt": attempts, "raw": proposal_json,
                                      "rawSha256": raw_sha, "verdict": verdict,
                                      "atUtc": controller.now()})
        if proposal is None:
            events.append({"runId": run_id, "kind": "submission_rejected",
                           "toolName": SUBMIT_TOOL, "accepted": False,
                           "rawSha256": raw_sha, "code": verdict["code"],
                           "atUtc": controller.now()})
        else:
            accepted = proposal
            events.append({"runId": run_id, "kind": "submission",
                           "toolName": SUBMIT_TOOL, "accepted": True,
                           "readTools": sorted(seen),
                           "structuredFactsSha256": controller.digest(proposal),
                           "rawSha256": raw_sha, "atUtc": controller.now()})
        return controller.canonical({**verdict, "attemptsRemaining": MAX_SUBMISSIONS - attempts})

    instructions = (
            "保存済みの合成業務HOLDを読み、未送信の次候補に必要な事実だけをJSONで提出する。"
            "最初に read_business_hold、read_saved_correction_candidate、"
            "read_six_pending_checks_and_voltage_scope を各一回Toolで読む。"
            "その後 submit_structured_hold_reread の proposal_json に、説明文やMarkdownを"
            "混ぜずにJSONオブジェクト文字列を渡す。キーは caseId、holdDecision、"
            "holdRecordSha256、priorCandidateRowSha256、originalReplySha256、"
            "checks、voltage、candidateAdopted、customerSent だけ。"
            "checksはTool順の六配列で、各要素のキーはlabel、owner、pendingのみ。"
            "最初の四件のownerは技術担当、最後の二件は営業担当、pendingは全件true。"
            "voltageのキーは nominalRangeV、lowV、lowWithinNominal、highV、"
            "highAboveNominal、syntheticUpperToleranceV、syntheticTrialConditional、"
            "physicalMeasurementVerified、physicalFitApprovedだけ。"
            "値はTool通り0–5、0.2は名目内、5.2は名目超過、5.25は固定合成試験だけの"
            "条件付き上限、現物測定・適合承認はfalse。candidateAdoptedとcustomerSentもfalse。"
            "SHAは読んだToolの値を正確に転記する。余分なキー・本文・数値の推定を入れない。"
            "拒否された場合は返された不一致箇所を直し、最大四回まで再提出する。"
            "Toolがaccepted:trueと返すまで保存成功を主張しない。"
        )
    descriptions = {
        previous.TOOLS[0]: "Read the saved synthetic business HOLD, reason and exact decision SHA.",
        previous.TOOLS[1]: "Read the prior unsent candidate and original reply SHA.",
        previous.TOOLS[2]: "Read six pending checks and fixed synthetic voltage/physical scope.",
    }
    tools = [
        {"type": "function", "function": {"name": name, "description": descriptions[name],
                                        "parameters": {"type": "object", "properties": {},
                                                       "required": []}}}
        for name in previous.TOOLS
    ] + [{"type": "function", "function": {
        "name": SUBMIT_TOOL,
        "description": "Submit one complete JSON object of facts after reading the three sources; no prose.",
        "parameters": {"type": "object", "properties": {
            "proposal_json": {"type": "string", "description": "The complete facts JSON object as a string."}},
            "required": ["proposal_json"]}}}]
    read_functions = {name: make_read(name) for name in previous.TOOLS}
    messages = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": "保存済みの業務HOLD、前候補、六件と電圧条件を各Toolで読み、"
                                    "完全な構造化事実を提出してください。"},
    ]

    def native_request() -> dict:
        body = {"model": controller.MODEL, "messages": messages, "tools": tools,
                "stream": False, "think": False, "options": {"num_predict": 2048}}
        payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request = Request(model_url.rstrip("/") + "/api/chat", data=payload,
                          headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=25) as response:
            value = json.load(response)
        if not isinstance(value, dict) or not isinstance(value.get("message"), dict):
            raise ValueError("invalid_ollama_native_response")
        return value

    async def native_loop() -> None:
        called = 0
        for turn in range(10):
            response = await asyncio.to_thread(native_request)
            assistant = response["message"]
            calls = assistant.get("tool_calls") or []
            if not isinstance(calls, list):
                raise ValueError("invalid_native_tool_calls")
            trace["modelTurns"].append({"turn": turn + 1, "atUtc": controller.now(),
                                         "calledTools": [
                                             call.get("function", {}).get("name")
                                             for call in calls if isinstance(call, dict)],
                                         "promptEvalCount": response.get("prompt_eval_count"),
                                         "evalCount": response.get("eval_count")})
            messages.append(assistant)
            if not calls:
                return
            for call in calls:
                if called >= 12:
                    raise RuntimeError("native_tool_call_limit")
                if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                    raise ValueError("invalid_native_tool_call")
                function = call["function"]
                name = function.get("name")
                arguments = function.get("arguments", {})
                if isinstance(arguments, str):
                    arguments = json.loads(arguments)
                if not isinstance(arguments, dict):
                    raise ValueError("native_tool_arguments_object_required")
                if name in read_functions:
                    if arguments:
                        raise ValueError("read_tool_arguments_not_empty")
                    tool_output = read_functions[name]()
                elif name == SUBMIT_TOOL:
                    if set(arguments) != {"proposal_json"} or not isinstance(arguments["proposal_json"], str):
                        raise ValueError("structured_submission_argument_invalid")
                    tool_output = submit_structured_hold_reread(arguments["proposal_json"])
                else:
                    raise ValueError("unknown_native_tool")
                called += 1
                messages.append({"role": "tool", "tool_name": name,
                                 "content": tool_output})
                if accepted is not None:
                    return
        raise RuntimeError("native_turn_limit")

    began = time.monotonic()
    try:
        await asyncio.wait_for(native_loop(), timeout=120)
    except Exception as exc:
        trace["exceptionType"] = type(exc).__name__
        trace["error"] = str(exc).replace("local-ollama-dummy-key", "[redacted]")[:300]
        raise
    finally:
        trace["endedAtUtc"] = controller.now()
        trace["accepted"] = accepted is not None
        trace_sha = _write_trace(run_id, trace)
    if accepted is None:
        raise RuntimeError("no_valid_structured_submission")
    return events, accepted, time.monotonic() - began, trace_sha


def start(model_url: str, request_id: str, value: dict) -> tuple[int, dict]:
    required = {"holdRecordSha256", "priorCandidateRowSha256",
                "originalReplySha256", "operationId"}
    if (not isinstance(value, dict) or set(value) != required
            or any(not isinstance(value[key], str) for key in required)
            or any(not HEX.fullmatch(value[key]) for key in required - {"operationId"})
            or not re.fullmatch(r"[a-f0-9-]{36}", value["operationId"])):
        return 422, {"error": "保存済みHOLD・前候補・元返答のSHAと操作IDが必要です。"}
    if (value["holdRecordSha256"] != previous.HOLD_SHA
            or value["priorCandidateRowSha256"] != previous.hold_store.CANDIDATE_SHA
            or value["originalReplySha256"] != previous.correction.OLD_REPLY_SHA):
        return 409, {"error": "指定した保存版が一致しません。"}
    with checks.LOCK:
        try:
            context = _context(request_id)
            if (value["holdRecordSha256"] != context[0]["recordSha256"]
                    or value["priorCandidateRowSha256"] != context[1]["rowSha256"]
                    or value["originalReplySha256"] != context[1]["oldReplySha256"]):
                raise ValueError("caller_basis_mismatch")
            _expected(context)
        except (ValueError, KeyError):
            return 409, {"error": "保留対象または合成資料の版が変わりました。"}
        with checks._connect() as db:
            row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
        if row is not None:
            saved = read(request_id)
            if saved and saved["operationId"] == value["operationId"]:
                return 200, saved
            return 409, {"error": "別の構造化候補が既に保存済みです。"}
        run_id = "SHR-" + uuid4().hex[:12].upper()
        phase = "preflight"
        try:
            controller.preflight(model_url)
            phase = "agent_run"
            events, proposal, seconds, trace_sha = asyncio.run(
                _agent_work(model_url, request_id, context, run_id))
            phase = "pre_save"
            current = _context(request_id)
            if (current[0]["recordSha256"] != context[0]["recordSha256"]
                    or current[1]["rowSha256"] != context[1]["rowSha256"]
                    or not previous._heads(request_id, context)
                    or _difference(proposal, _expected(current))):
                raise RuntimeError("hold_basis_changed_before_save")
            candidate_text = render_candidate(proposal, current)
            row_data = {
                "request_id": request_id, "id": run_id,
                "operation_id": value["operationId"],
                "hold_record_sha256": context[0]["recordSha256"],
                "prior_candidate_row_sha256": context[1]["rowSha256"],
                "original_reply_sha256": context[1]["oldReplySha256"],
                "model_id": controller.MODEL, "model_digest": controller.DIGEST,
                "structured_json": controller.canonical(proposal),
                "structured_sha256": controller.digest(proposal),
                "events_json": controller.canonical(events),
                "trace_sha256": trace_sha,
                "candidate_text": candidate_text,
                "candidate_text_sha256": sha256(candidate_text.encode("utf-8")).hexdigest(),
                "roundtrip_seconds": seconds,
                "created_at": controller.now(),
            }
            row_sha = controller.digest(_body(row_data))
            phase = "insert"
            with checks._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if not previous._heads(request_id, context):
                    raise RuntimeError("hold_basis_changed_at_insert")
                columns = tuple(row_data) + ("row_sha256",)
                values = tuple(row_data.values()) + (row_sha,)
                db.execute(f"INSERT INTO {TABLE} ({','.join(columns)}) VALUES "
                           f"({','.join('?' for _ in values)})", values)
        except Exception as exc:
            return 409, {"error": "構造化提出と保存版を照合できず、新候補を保存しませんでした。",
                         "phase": phase, "exceptionType": type(exc).__name__,
                         "tracePath": str(_trace_path(run_id)) if _trace_path(run_id).exists() else None}
        return 201, read(request_id)
