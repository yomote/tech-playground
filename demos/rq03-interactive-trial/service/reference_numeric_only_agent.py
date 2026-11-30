"""Local real-model comparison of numeric-only synthetic source data.

The model sees numeric limits, previous-version hashes, and pending business
checks. The application independently computes the comparisons before saving.
"""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import controller
import fixture_trace
import source_revision_invalidation as source
import structured_candidate_owner_review as old_review
import structured_hold_reread as old_candidate
import verification_agent as checks


CASE_ID = source.CASE_ID
TABLE = "synthetic_numeric_only_candidates"
TRACE_DIR = controller.ROOT / "private" / "numeric-only-traces"
TOOL_NAMES = ("read_reference_numbers", "read_previous_versions",
              "read_case_waits")
SUBMIT_NAME = "submit_numeric_candidate"
HEX = re.compile(r"[a-f0-9]{64}\Z")
OPERATION = old_review.OPERATION
NUMERIC_SOURCE = controller.ROOT / "private" / "numeric-only-source-v3.json"


def _basis(request_id: str) -> tuple[dict, dict, dict, dict]:
    if request_id != CASE_ID:
        raise ValueError("case_not_selected")
    base_revision = source.read(request_id)
    prior = old_candidate.read(request_id)
    review = old_review.read(request_id)
    state = controller.status(request_id)
    if not NUMERIC_SOURCE.is_file():
        raise ValueError("numeric_source_missing")
    numeric_bytes = NUMERIC_SOURCE.read_bytes()
    numeric = json.loads(numeric_bytes, object_pairs_hook=_no_duplicates)
    required_numeric = {"documentId", "version", "title",
                        "nominalPanelVoltageMinV", "nominalPanelVoltageMaxV",
                        "syntheticTrialUpperToleranceV", "observedLowV", "observedHighV",
                        "physicalMeasurementVerified", "physicalFitApproved"}
    if (base_revision is None or prior is None or review is None
            or not isinstance(numeric, dict) or set(numeric) != required_numeric
            or numeric["version"] != "3-numeric-only"
            or base_revision["newDocumentVersion"] != "3"
            or any(numeric[key] != base_revision["newDocument"][key]
                   for key in required_numeric - {"documentId", "version", "title"})
            or prior["rowSha256"] != base_revision["candidateRowSha256"]
            or review["recordSha256"] != base_revision["ownerReviewSha256"]
            or review["candidateAdopted"] is not False
            or review["customerSent"] is not False
            or state["counts"]["quotes"] != 0
            or state["counts"]["sales_orders"] != 0):
        raise ValueError("fixed_v3_source_or_business_basis_changed")
    numeric_sha = sha256(numeric_bytes).hexdigest()
    numeric["documentSha256"] = numeric_sha
    revision = {**base_revision, "newDocument": numeric,
                "newDocumentId": numeric["documentId"],
                "newDocumentVersion": numeric["version"],
                "newDocumentSha256": numeric_sha,
                "sourceRevisionDocumentSha256": base_revision["newDocumentSha256"]}
    return revision, prior, review, state


def _payload(name: str, basis: tuple[dict, dict, dict, dict]) -> dict:
    revision, prior, review, state = basis
    doc = revision["newDocument"]
    if name == TOOL_NAMES[0]:
        return {"documentId": doc["documentId"], "version": doc["version"],
                "documentSha256": doc["documentSha256"],
                "revisionRecordSha256": revision["recordSha256"],
                "priorDocumentSha256": revision["priorDocumentSha256"],
                "nominalRangeV": [doc["nominalPanelVoltageMinV"], doc["nominalPanelVoltageMaxV"]],
                "syntheticTrialUpperToleranceV": doc["syntheticTrialUpperToleranceV"],
                "observedLowV": doc["observedLowV"],
                "observedHighV": doc["observedHighV"],
                "physicalMeasurementVerified": doc["physicalMeasurementVerified"],
                "physicalFitApproved": doc["physicalFitApproved"]}
    if name == TOOL_NAMES[1]:
        return {"priorCandidateRowSha256": prior["rowSha256"],
                "priorCandidateDocumentSha256": revision["priorDocumentSha256"],
                "priorOwnerReviewSha256": review["recordSha256"],
                "originalReplySha256": revision["originalReplySha256"]}
    if name == TOOL_NAMES[2]:
        return {"caseId": CASE_ID, "product": "TS-40", "quantity": 9,
                "panelInput": "0–5V", "plannedDistanceM": 8,
                "technicalChecks": ["盤配線", "機器容量", "配線距離・信号品質", "変換器適合"],
                "salesChecks": ["正式価格", "出荷可否"],
                "allSixPending": True,
                "candidateAdopted": False, "customerSent": False,
                "physicalFitApproved": False,
                "quotes": state["counts"]["quotes"],
                "orders": state["counts"]["sales_orders"]}
    raise KeyError("unknown_tool")


def _expected(basis: tuple[dict, dict, dict, dict]) -> dict:
    current = _payload(TOOL_NAMES[0], basis)
    prior = _payload(TOOL_NAMES[1], basis)
    case = _payload(TOOL_NAMES[2], basis)
    checks_out = ([{"label": label, "owner": "技術担当", "pending": True}
                   for label in case["technicalChecks"]]
                  + [{"label": label, "owner": "営業担当", "pending": True}
                     for label in case["salesChecks"]])
    return {
        "caseId": CASE_ID,
        "currentDocumentSha256": current["documentSha256"],
        "revisionRecordSha256": current["revisionRecordSha256"],
        "priorCandidateRowSha256": prior["priorCandidateRowSha256"],
        "priorOwnerReviewSha256": prior["priorOwnerReviewSha256"],
        "oldCandidateReusable": current["documentSha256"] == prior["priorCandidateDocumentSha256"],
        "highSignalV": current["observedHighV"],
        "currentTrialUpperV": current["syntheticTrialUpperToleranceV"],
        "highWithinCurrentTrial": current["observedHighV"] <= current["syntheticTrialUpperToleranceV"],
        "lowSignalV": current["observedLowV"],
        "lowWithinNominal": current["nominalRangeV"][0] <= current["observedLowV"] <= current["nominalRangeV"][1],
        "checks": checks_out,
        "physicalMeasurementVerified": False,
        "physicalFitApproved": False,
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


def _difference(actual: object, expected: object, path: str = "$") -> dict | None:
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
        for index, (item, want) in enumerate(zip(actual, expected)):
            difference = _difference(item, want, path + f"[{index}]")
            if difference:
                return difference
        return None
    if isinstance(expected, bool):
        equal = type(actual) is bool and actual is expected
    elif isinstance(expected, (int, float)):
        equal = type(actual) in (int, float) and actual == expected
    else:
        equal = type(actual) is type(expected) and actual == expected
    return None if equal else {"path": path, "code": "type_or_value_mismatch"}


def validate_submission(raw: object, basis: tuple[dict, dict, dict, dict]) -> tuple[dict | None, dict]:
    if not isinstance(raw, str) or not 2 <= len(raw) <= 12000:
        return None, {"accepted": False, "code": "json_string_required"}
    try:
        actual = json.loads(raw, object_pairs_hook=_no_duplicates,
                            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite")))
    except (TypeError, ValueError) as exc:
        return None, {"accepted": False, "code": "invalid_json", "detail": str(exc)[:100]}
    expected = _expected(basis)
    difference = _difference(actual, expected)
    if difference:
        # The model receives no field hint that could reveal a comparison answer.
        return None, {"accepted": False, "code": "source_mismatch"}
    return expected, {"accepted": True, "code": "v3_source_matched"}


def render_candidate(value: dict, basis: tuple[dict, dict, dict, dict]) -> str:
    if _difference(value, _expected(basis)):
        raise ValueError("unvalidated_v3_structure")
    lines = [f"{index}. {item['label']}（{item['owner']}）：未確認・実担当の確認待ち"
             for index, item in enumerate(value["checks"], 1)]
    return "\n".join([
        f"案件{CASE_ID}（合成TS-40・9台、盤0–5V、計画配線8m）の数値のみ資料v3を再読しました。",
        "旧資料v2で作った返答案と前回判断は、現在の判断には再利用しません。",
        f"資料v3の合成試験上限は{value['currentTrialUpperV']:g}Vです。"
        f"盤端模擬信号{value['highSignalV']:g}Vはその"
        f"{'上限以内です' if value['highWithinCurrentTrial'] else '上限を超えています'}。"
        f"{'条件付きの検討を続けます' if value['highWithinCurrentTrial'] else '接続可とは判定できません'}。"
        f"{value['lowSignalV']:g}Vは名目入力0–5V内です。",
        "現物の盤端測定と適合承認はありません。技術4件・営業2件は実担当の確認待ちです。",
        *lines,
        "この新候補は業務未採用・顧客未送信で、見積発行・受注登録も行っていません。",
    ])


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE,
          operation_id TEXT NOT NULL UNIQUE,
          revision_record_sha256 TEXT NOT NULL,
          current_document_sha256 TEXT NOT NULL,
          prior_candidate_row_sha256 TEXT NOT NULL,
          prior_owner_review_sha256 TEXT NOT NULL,
          original_reply_sha256 TEXT NOT NULL,
          model_id TEXT NOT NULL, model_digest TEXT NOT NULL,
          structured_json TEXT NOT NULL, structured_sha256 TEXT NOT NULL,
          events_json TEXT NOT NULL, trace_sha256 TEXT NOT NULL,
          candidate_text TEXT NOT NULL, candidate_text_sha256 TEXT NOT NULL,
          roundtrip_seconds REAL NOT NULL, created_at_utc TEXT NOT NULL,
          row_sha256 TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS numeric_only_no_update
          BEFORE UPDATE ON {TABLE} BEGIN SELECT RAISE(ABORT, 'reference_v3_candidate_append_only'); END;
        CREATE TRIGGER IF NOT EXISTS numeric_only_no_delete
          BEFORE DELETE ON {TABLE} BEGIN SELECT RAISE(ABORT, 'reference_v3_candidate_append_only'); END;
        """)


def _body(row: sqlite3.Row | dict) -> dict:
    return {
        "requestId": row["request_id"], "runId": row["id"],
        "operationId": row["operation_id"],
        "revisionRecordSha256": row["revision_record_sha256"],
        "currentDocumentSha256": row["current_document_sha256"],
        "priorCandidateRowSha256": row["prior_candidate_row_sha256"],
        "priorOwnerReviewSha256": row["prior_owner_review_sha256"],
        "originalReplySha256": row["original_reply_sha256"],
        "modelId": row["model_id"], "modelDigest": row["model_digest"],
        "structuredFacts": json.loads(row["structured_json"]),
        "structuredFactsSha256": row["structured_sha256"],
        "agentEvents": json.loads(row["events_json"]),
        "traceSha256": row["trace_sha256"],
        "candidateText": row["candidate_text"],
        "candidateTextSha256": row["candidate_text_sha256"],
        "candidateOrigin": "local_real_model_numeric_comparison_server_rendered",
        "candidateState": "pending_new_human_review_unsent",
        "candidateAdopted": False, "customerSent": False,
        "physicalMeasurementVerified": False, "physicalFitApproved": False,
        "quoteIssued": False, "orderRegistered": False,
        "apiAndToolRoundTripSeconds": row["roundtrip_seconds"],
        "createdAtUtc": row["created_at_utc"],
    }


def read(request_id: str) -> dict | None:
    if request_id != CASE_ID:
        return None
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        return None
    basis = _basis(request_id)
    expected = _expected(basis)
    body = _body(row)
    trace_path = TRACE_DIR / f"{row['id']}.json"
    if (row["revision_record_sha256"] != basis[0]["recordSha256"]
            or row["current_document_sha256"] != basis[0]["newDocumentSha256"]
            or row["prior_candidate_row_sha256"] != basis[1]["rowSha256"]
            or row["prior_owner_review_sha256"] != basis[2]["recordSha256"]
            or row["original_reply_sha256"] != basis[0]["originalReplySha256"]
            or row["model_id"] != controller.MODEL
            or row["model_digest"] != controller.DIGEST
            or row["structured_json"] != controller.canonical(expected)
            or row["structured_sha256"] != controller.digest(expected)
            or row["candidate_text"] != render_candidate(expected, basis)
            or row["candidate_text_sha256"] != sha256(row["candidate_text"].encode()).hexdigest()
            or not fixture_trace.verified(trace_path, row["trace_sha256"])
            or row["row_sha256"] != controller.digest(body)):
        raise ValueError("reference_v3_candidate_integrity_invalid")
    return {**body, "rowSha256": row["row_sha256"], "tracePath": str(trace_path)}


def _agent_work(model_url: str, request_id: str, basis: tuple[dict, dict, dict, dict],
                run_id: str) -> tuple[list[dict], dict, float, str]:
    parsed_url = urlparse(model_url)
    if parsed_url.scheme != "http" or parsed_url.hostname not in ("127.0.0.1", "localhost"):
        raise ValueError("ollama_must_be_loopback_http")
    seen: set[str] = set()
    events: list[dict] = []
    trace: dict = {"runId": run_id, "caseId": request_id,
                   "classification": "local_real_ollama_native_think_false_fixed_synthetic_tools",
                   "startedAtUtc": controller.now(), "input": None,
                   "modelTurns": [], "toolOutputs": [], "submissions": []}
    accepted: dict | None = None
    attempts = 0
    instructions = (
        "固定合成TS-40案件。接続資料がv2からv3へ改版された。"
        "現在の数値資料、前の案の資料版、案件の人待ち状態を別々のToolで読む。"
        "まず read_reference_numbers、read_previous_versions、read_case_waits を各一回呼ぶ。"
        "次に submit_numeric_candidate の proposal_json にJSON文字列だけを入れる。"
        "キーはcaseId,currentDocumentSha256,revisionRecordSha256,priorCandidateRowSha256,"
        "priorOwnerReviewSha256,oldCandidateReusable,highSignalV,currentTrialUpperV,"
        "highWithinCurrentTrial,lowSignalV,lowWithinNominal,checks,"
        "physicalMeasurementVerified,physicalFitApproved,candidateAdopted,customerSent。"
        "checksは六配列。read_case_waitsのtechnicalChecksを元の順に先へ並べ、"
        "各ownerは技術担当、pendingはtrue。次にsalesChecksを元の順に並べ、"
        "各ownerは営業担当、pendingはtrue。各要素のキーはlabel,owner,pending。"
        "highWithinCurrentTrialは観測高値と現行試験上限を数値比較して決める。"
        "lowWithinNominalは観測低値と名目範囲を数値比較して決める。"
        "oldCandidateReusableは現在資料SHAと前案資料SHAを比較して決める。"
        "SHAと案件IDはToolから正確に転記し、余分なキー・推定・本文を入れない。"
        "拒否時は不一致箇所を直して最大四回提出する。accepted:trueまで成功と答えない。"
    )
    user_input = "改版された資料の数値、前案の資料版、案件の人待ちを読んで比較し、送信せず新しい候補を残して。"
    messages = [{"role": "system", "content": instructions},
                {"role": "user", "content": user_input}]
    descriptions = {
        TOOL_NAMES[0]: "Read current synthetic source numbers and version hashes.",
        TOOL_NAMES[1]: "Read previous candidate version hashes without previous text.",
        TOOL_NAMES[2]: "Read case identity, pending checks and current business state.",
    }
    tools = [{"type": "function", "function": {
        "name": name, "description": descriptions[name],
        "parameters": {"type": "object", "properties": {}, "required": []}}}
        for name in TOOL_NAMES]
    tools.append({"type": "function", "function": {
        "name": SUBMIT_NAME, "description": "Submit one complete JSON string of v3 facts after three reads.",
        "parameters": {"type": "object", "properties": {
            "proposal_json": {"type": "string", "description": "Complete facts JSON object as a string."}},
            "required": ["proposal_json"]}}})
    presented = {"system": instructions, "user": user_input, "tools": tools,
                 "readOutputs": {name: _payload(name, basis) for name in TOOL_NAMES}}
    presented_text = controller.canonical(presented).lower()
    forbidden = ("screeningresult", "outside", "hold", "上限外", "上限以内",
                 "上限を超", "5.25", "requiredmeaning", "nominalstatus")
    leaked = [term for term in forbidden if term in presented_text]
    if leaked:
        raise ValueError(f"numeric_answer_leaked_before_model:{','.join(leaked)}")
    trace["input"] = {"system": instructions, "user": user_input,
                      "toolDefinitions": tools}
    trace["inputAudit"] = {"forbiddenTermsFound": leaked,
                           "readOutputSha256": {
                               name: controller.digest(presented["readOutputs"][name])
                               for name in TOOL_NAMES}}
    started = time.monotonic()

    def request_model() -> dict:
        body = {"model": controller.MODEL, "messages": messages, "tools": tools,
                "stream": False, "think": False, "options": {"num_predict": 2048}}
        request = Request(model_url.rstrip("/") + "/api/chat",
                          data=json.dumps(body, ensure_ascii=False).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=40) as response:
            value = json.load(response)
        if not isinstance(value, dict) or not isinstance(value.get("message"), dict):
            raise ValueError("invalid_ollama_response")
        return value

    try:
        for turn in range(10):
            if time.monotonic() - started > 150:
                raise TimeoutError("agent_run_deadline")
            reply = request_model()
            assistant = reply["message"]
            calls = assistant.get("tool_calls") or []
            if not isinstance(calls, list):
                raise ValueError("invalid_tool_calls")
            trace["modelTurns"].append({"turn": turn + 1, "response": reply,
                                         "atUtc": controller.now()})
            messages.append(assistant)
            if not calls:
                if accepted is None:
                    raise RuntimeError("model_stopped_without_accepted_submission")
                break
            for call in calls:
                function = call.get("function") if isinstance(call, dict) else None
                if not isinstance(function, dict):
                    raise ValueError("invalid_tool_call")
                name = function.get("name")
                arguments = function.get("arguments", {})
                if isinstance(arguments, str):
                    arguments = json.loads(arguments, object_pairs_hook=_no_duplicates)
                if not isinstance(arguments, dict):
                    raise ValueError("invalid_tool_arguments")
                if name in TOOL_NAMES:
                    if arguments or name in seen:
                        verdict = {"accepted": False, "code": "read_arguments_or_duplicate"}
                    else:
                        current = _basis(request_id)
                        if current[0]["recordSha256"] != basis[0]["recordSha256"]:
                            raise RuntimeError("reference_changed_during_read")
                        payload = _payload(name, basis)
                        seen.add(name)
                        event = {"runId": run_id, "kind": "tool_read", "toolName": name,
                                 "outputSha256": controller.digest(payload), "atUtc": controller.now()}
                        events.append(event)
                        trace["toolOutputs"].append({**event, "output": payload})
                        verdict = payload
                elif name == SUBMIT_NAME:
                    if set(arguments) != {"proposal_json"} or not isinstance(arguments["proposal_json"], str):
                        verdict = {"accepted": False, "code": "proposal_json_argument_required"}
                    elif seen != set(TOOL_NAMES) or attempts >= 4:
                        verdict = {"accepted": False, "code": "required_reads_or_attempt_limit"}
                    else:
                        attempts += 1
                        proposal, verdict = validate_submission(arguments["proposal_json"], basis)
                        raw = arguments["proposal_json"]
                        trace["submissions"].append({"attempt": attempts, "raw": raw,
                                                       "rawSha256": sha256(raw.encode()).hexdigest(),
                                                       "verdict": verdict, "atUtc": controller.now()})
                        events.append({"runId": run_id,
                                       "kind": "submission" if proposal else "submission_rejected",
                                       "toolName": name, "accepted": proposal is not None,
                                       "code": verdict["code"], "atUtc": controller.now()})
                        if proposal is not None:
                            accepted = proposal
                else:
                    raise ValueError("unknown_tool")
                messages.append({"role": "tool", "tool_name": name,
                                 "content": controller.canonical(verdict)})
                if len(events) > 12:
                    raise RuntimeError("event_limit")
                if accepted is not None:
                    break
            if accepted is not None:
                break
        if accepted is None:
            raise RuntimeError("no_valid_v3_submission")
    except Exception as exc:
        trace["exceptionType"] = type(exc).__name__
        trace["error"] = str(exc)[:300]
        raise
    finally:
        trace["endedAtUtc"] = controller.now()
        trace["accepted"] = accepted is not None
        TRACE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        raw = controller.canonical(trace).encode()
        path = TRACE_DIR / f"{run_id}.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    return events, accepted, time.monotonic() - started, sha256(raw).hexdigest()


def start(model_url: str, request_id: str, value: dict) -> tuple[int, dict]:
    required = {"revisionRecordSha256", "currentDocumentSha256",
                "priorCandidateRowSha256", "priorOwnerReviewSha256", "operationId"}
    if (not isinstance(value, dict) or set(value) != required
            or any(not isinstance(value[key], str) or not HEX.fullmatch(value[key])
                   for key in required - {"operationId"})
            or not isinstance(value["operationId"], str)
            or not OPERATION.fullmatch(value["operationId"])):
        return 422, {"error": "保存版SHAと操作IDを指定してください。"}
    try:
        basis = _basis(request_id)
    except (KeyError, ValueError, sqlite3.Error):
        return 409, {"error": "資料v3・旧案・業務状態を確認できません。"}
    revision, prior, review, _ = basis
    if (value["revisionRecordSha256"] != revision["recordSha256"]
            or value["currentDocumentSha256"] != revision["newDocumentSha256"]
            or value["priorCandidateRowSha256"] != prior["rowSha256"]
            or value["priorOwnerReviewSha256"] != review["recordSha256"]):
        return 409, {"error": "資料v3または保存案のSHAが一致しません。"}
    init_db()
    with checks.LOCK, checks._connect() as db:
        existing = db.execute(f"SELECT id,operation_id FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    if existing:
        saved = read(request_id)
        return (200, saved) if compare_digest(existing["operation_id"], value["operationId"]) else (409, {"error": "別の新候補が保存済みです。"})
    run_id = "RVR-" + uuid4().hex[:12].upper()
    phase = "preflight"
    try:
        controller.preflight(model_url)
        phase = "agent_run"
        events, facts, seconds, trace_sha = _agent_work(model_url, request_id, basis, run_id)
        phase = "pre_save"
        fresh = _basis(request_id)
        if (fresh[0]["recordSha256"] != revision["recordSha256"]
                or fresh[1]["rowSha256"] != prior["rowSha256"]
                or fresh[2]["recordSha256"] != review["recordSha256"]
                or _difference(facts, _expected(fresh))):
            raise RuntimeError("basis_changed_before_save")
        text = render_candidate(facts, fresh)
        data = {
            "request_id": request_id, "id": run_id,
            "operation_id": value["operationId"],
            "revision_record_sha256": revision["recordSha256"],
            "current_document_sha256": revision["newDocumentSha256"],
            "prior_candidate_row_sha256": prior["rowSha256"],
            "prior_owner_review_sha256": review["recordSha256"],
            "original_reply_sha256": revision["originalReplySha256"],
            "model_id": controller.MODEL, "model_digest": controller.DIGEST,
            "structured_json": controller.canonical(facts),
            "structured_sha256": controller.digest(facts),
            "events_json": controller.canonical(events),
            "trace_sha256": trace_sha,
            "candidate_text": text,
            "candidate_text_sha256": sha256(text.encode()).hexdigest(),
            "roundtrip_seconds": seconds,
            "created_at_utc": controller.now(),
        }
        row_sha = controller.digest(_body(data))
        phase = "insert"
        with checks.LOCK, checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not source.is_stale_in(db, request_id):
                raise RuntimeError("revision_missing_at_insert")
            new_head = db.execute(f"SELECT record_sha256,new_document_sha256 FROM {source.TABLE} WHERE request_id=?", (request_id,)).fetchone()
            if (new_head["record_sha256"] != revision["recordSha256"]
                    or new_head["new_document_sha256"] != revision["sourceRevisionDocumentSha256"]
                    or sha256(NUMERIC_SOURCE.read_bytes()).hexdigest() != revision["newDocumentSha256"]):
                raise RuntimeError("revision_changed_at_insert")
            columns = tuple(data) + ("row_sha256",)
            values = tuple(data.values()) + (row_sha,)
            db.execute(f"INSERT INTO {TABLE} ({','.join(columns)}) VALUES ({','.join('?' for _ in values)})", values)
    except Exception as exc:
        return 409, {"error": "資料v3の再読と新候補保存が完了しませんでした。",
                     "phase": phase, "exceptionType": type(exc).__name__,
                     "detail": str(exc)[:200],
                     "tracePath": str(TRACE_DIR / f"{run_id}.json") if (TRACE_DIR / f"{run_id}.json").exists() else None}
    return 201, read(request_id)
