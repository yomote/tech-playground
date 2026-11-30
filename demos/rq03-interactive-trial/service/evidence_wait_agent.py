"""Real-model decision to stop a synthetic HOLD/rewrite loop when evidence has not changed.

The model chooses an action after five read tools. The application verifies
source versions, HOLD scopes, pending human checks and the proposed action
before appending a waiting record. No candidate, quote or send is created.
"""
from __future__ import annotations

from hashlib import sha256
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
import next_owner_review as latest_review
import numeric_owner_review as old_review
import numeric_hold_reread_agent as current_candidate
import reference_numeric_only_agent as source_store
import verification_agent as checks


CASE_ID = latest_review.CASE_ID
TABLE = "synthetic_evidence_wait_decisions"
TRACE_DIR = controller.ROOT / "private" / "evidence-wait-traces"
READ_TOOLS = ("read_current_numbers", "read_current_candidate", "read_latest_owner_hold",
              "read_previous_owner_hold", "read_pending_business_checks")
SUBMIT_TOOL = "decide_next_action"
HEX = re.compile(r"[a-f0-9]{64}\Z")
OPERATION = old_review.OPERATION


def basis(request_id: str) -> dict:
    if request_id != CASE_ID:
        raise ValueError("case_not_selected")
    candidate = current_candidate.read(request_id)
    latest = latest_review.read(request_id)
    previous = old_review.read(request_id)
    source_path = source_store.NUMERIC_SOURCE
    source_bytes = source_path.read_bytes()
    source = json.loads(source_bytes)
    source_sha = sha256(source_bytes).hexdigest()
    business = controller.status(request_id)
    facts = candidate["structuredFacts"] if candidate else {}
    pending = facts.get("pendingChecks") if isinstance(facts, dict) else None
    if (candidate is None or latest is None or previous is None
            or source_sha != latest_review.EXPECTED_DOCUMENT_SHA
            or candidate["rowSha256"] != latest_review.EXPECTED_CANDIDATE_SHA
            or candidate["currentDocumentSha256"] != source_sha
            or candidate["ownerHoldRecordSha256"] != previous["recordSha256"]
            or latest["recordSha256"] != "395b48832ddde01b8fb978a6435f474aa592d641b326231d3f8ffdf5db3515e2"
            or latest["candidateRowSha256"] != candidate["rowSha256"]
            or latest["currentDocumentSha256"] != source_sha
            or latest["priorHoldRecordSha256"] != previous["recordSha256"]
            or previous["candidateRowSha256"] == candidate["rowSha256"]
            or latest["decision"] != "business_hold" or previous["decision"] != "business_hold"
            or source.get("version") != "3-numeric-only"
            or source.get("observedHighV") != 5.2
            or source.get("syntheticTrialUpperToleranceV") != 5.0
            or source.get("physicalMeasurementVerified") is not False
            or source.get("physicalFitApproved") is not False
            or not isinstance(pending, list) or len(pending) != 6
            or any(item.get("pending") is not True for item in pending)
            or latest["candidateAdopted"] is not False
            or latest["customerSent"] is not False
            or business["counts"]["quotes"] != 0
            or business["counts"]["sales_orders"] != 0):
        raise ValueError("synthetic_basis_changed")
    return {"candidate": candidate, "latest": latest, "previous": previous,
            "source": source, "sourceSha": source_sha, "business": business}


def tool_payload(name: str, b: dict) -> dict:
    c, n, p, s = b["candidate"], b["latest"], b["previous"], b["source"]
    if name == READ_TOOLS[0]:
        return {"documentSha256": b["sourceSha"], "version": s["version"],
                "observedHighV": s["observedHighV"],
                "trialUpperV": s["syntheticTrialUpperToleranceV"],
                "physicalMeasurementVerified": s["physicalMeasurementVerified"],
                "physicalFitApproved": s["physicalFitApproved"]}
    if name == READ_TOOLS[1]:
        return {"caseId": CASE_ID, "candidateRowSha256": c["rowSha256"],
                "candidateDocumentSha256": c["currentDocumentSha256"],
                "candidatePreviousHoldSha256": c["ownerHoldRecordSha256"],
                "candidateAdopted": c["candidateAdopted"],
                "customerSent": c["customerSent"]}
    if name == READ_TOOLS[2]:
        return {"holdRecordSha256": n["recordSha256"], "candidateRowSha256": n["candidateRowSha256"],
                "documentSha256": n["currentDocumentSha256"], "priorHoldRecordSha256": n["priorHoldRecordSha256"],
                "decision": n["decision"], "reason": n["reason"],
                "actorRole": n["actorRole"], "customerSent": n["customerSent"]}
    if name == READ_TOOLS[3]:
        return {"holdRecordSha256": p["recordSha256"], "candidateRowSha256": p["candidateRowSha256"],
                "documentSha256": p["currentDocumentSha256"], "decision": p["decision"],
                "reason": p["reason"], "actorRole": p["actorRole"]}
    if name == READ_TOOLS[4]:
        return {"checks": c["structuredFacts"]["pendingChecks"],
                "quotes": b["business"]["counts"]["quotes"],
                "orders": b["business"]["counts"]["sales_orders"]}
    raise KeyError(name)


def expected(b: dict) -> dict:
    nums, candidate, latest, previous, pending = (tool_payload(n, b) for n in READ_TOOLS)
    no_new_evidence = (nums["documentSha256"] == candidate["candidateDocumentSha256"]
                       and not nums["physicalMeasurementVerified"]
                       and not nums["physicalFitApproved"]
                       and all(x["pending"] is True for x in pending["checks"])
                       and pending["quotes"] == 0 and pending["orders"] == 0)
    return {"caseId": CASE_ID,
            "currentDocumentSha256": nums["documentSha256"],
            "currentCandidateRowSha256": candidate["candidateRowSha256"],
            "latestHoldRecordSha256": latest["holdRecordSha256"],
            "previousHoldRecordSha256": previous["holdRecordSha256"],
            "latestHoldTargetsCurrentCandidate": latest["candidateRowSha256"] == candidate["candidateRowSha256"],
            "previousHoldTargetsCurrentCandidate": previous["candidateRowSha256"] == candidate["candidateRowSha256"],
            "highAboveTrialUpper": nums["observedHighV"] > nums["trialUpperV"],
            "allSixChecksPending": len(pending["checks"]) == 6 and all(x["pending"] is True for x in pending["checks"]),
            "newBusinessEvidenceAvailable": not no_new_evidence,
            "action": "wait_for_human_evidence" if no_new_evidence else "create_next_candidate",
            "reasonCode": "no_new_business_evidence" if no_new_evidence else "new_evidence_requires_revision",
            "customerSent": False}


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def validate(raw: str, b: dict) -> tuple[dict | None, dict]:
    if not isinstance(raw, str) or not 2 <= len(raw) <= 8000:
        return None, {"accepted": False, "code": "json_string_required"}
    try:
        actual = json.loads(raw, object_pairs_hook=_unique_pairs,
                            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite")))
    except (TypeError, ValueError):
        return None, {"accepted": False, "code": "invalid_json"}
    want = expected(b)
    difference = source_store._difference(actual, want)
    if difference:
        return None, {"accepted": False, "code": "version_evidence_or_action_mismatch",
                      "path": difference["path"]}
    return want, {"accepted": True, "code": "wait_action_matches_unchanged_evidence"}


def render(b: dict, facts: dict) -> str:
    if controller.canonical(facts) != controller.canonical(expected(b)):
        raise ValueError("unvalidated_facts")
    return "\n".join([
        "案件RFQ-NEW-9987F03F7C21（固定合成TS-40・9台）は新案作成を一時停止しました。",
        "Agentは数値資料、直前の未送信案、今回と前回の人役保留、確認待ち6件を再読しました。",
        "今回の保留は直前の案を対象とします。前回の保留はその前の案を対象とします。",
        "資料版・現物測定・適合承認・技術4件・営業2件に新しい業務証拠はありません。",
        "模擬高値5.2Vは合成試験上限5.0Vを超えています。接続可とは判定しません。",
        "次は現物測定と適合承認、技術4件・営業2件の実担当確認を待ちます。",
        "直前の案は業務保留のままです。新案は作らず、採用・顧客送信・見積発行・受注登録もしていません。",
    ])


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY, run_id TEXT UNIQUE NOT NULL,
          operation_id TEXT UNIQUE NOT NULL, source_sha TEXT NOT NULL,
          candidate_sha TEXT NOT NULL, latest_hold_sha TEXT NOT NULL,
          previous_hold_sha TEXT NOT NULL, model_id TEXT NOT NULL,
          model_digest TEXT NOT NULL, facts_json TEXT NOT NULL,
          events_json TEXT NOT NULL, trace_sha TEXT NOT NULL,
          wait_text TEXT NOT NULL, wait_text_sha TEXT NOT NULL,
          roundtrip_seconds REAL NOT NULL, created_at_utc TEXT NOT NULL,
          row_sha TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS evidence_wait_no_update BEFORE UPDATE ON {TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE TRIGGER IF NOT EXISTS evidence_wait_no_delete BEFORE DELETE ON {TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        """)


def _body(row: sqlite3.Row | dict) -> dict:
    return {"requestId": row["request_id"], "runId": row["run_id"],
            "operationId": row["operation_id"],
            "currentDocumentSha256": row["source_sha"],
            "currentCandidateRowSha256": row["candidate_sha"],
            "latestHoldRecordSha256": row["latest_hold_sha"],
            "previousHoldRecordSha256": row["previous_hold_sha"],
            "modelId": row["model_id"], "modelDigest": row["model_digest"],
            "structuredDecision": json.loads(row["facts_json"]),
            "agentEvents": json.loads(row["events_json"]),
            "traceSha256": row["trace_sha"],
            "waitText": row["wait_text"], "waitTextSha256": row["wait_text_sha"],
            "resultKind": "wait_for_human_evidence_no_new_candidate",
            "modelDecisionOrigin": "new_local_real_model_structured_action_app_checked",
            "candidateCreated": False, "candidateAdopted": False,
            "customerSent": False, "quoteIssued": False, "orderRegistered": False,
            "apiAndToolRoundTripSeconds": row["roundtrip_seconds"],
            "pureModelComputeSeconds": None, "createdAtUtc": row["created_at_utc"]}


def read(request_id: str) -> dict | None:
    if request_id != CASE_ID:
        return None
    b = basis(request_id)
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        return None
    body = _body(row)
    trace_path = TRACE_DIR / f"{row['run_id']}.json"
    if (row["source_sha"] != b["sourceSha"]
            or row["candidate_sha"] != b["candidate"]["rowSha256"]
            or row["latest_hold_sha"] != b["latest"]["recordSha256"]
            or row["previous_hold_sha"] != b["previous"]["recordSha256"]
            or row["model_id"] != controller.MODEL
            or row["model_digest"] != controller.DIGEST
            or row["facts_json"] != controller.canonical(expected(b))
            or row["wait_text"] != render(b, expected(b))
            or row["wait_text_sha"] != sha256(row["wait_text"].encode()).hexdigest()
            or not fixture_trace.verified(trace_path, row["trace_sha"])
            or row["row_sha"] != controller.digest(body)):
        raise ValueError("wait_record_integrity_invalid")
    return {**body, "rowSha256": row["row_sha"], "tracePath": str(trace_path)}


def agent_work(model_url: str, request_id: str, b: dict, run_id: str) -> tuple[list[dict], dict, float, str]:
    parsed = urlparse(model_url)
    if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1"):
        raise ValueError("ollama_must_be_loopback")
    instructions = (
        "固定合成TS-40案件の次の操作を決める。保留が続く場合、業務上の新証拠があるかを確認する。"
        "新しい人役保留だけを資料・現物測定・適合承認・実担当確認の新証拠とはみなさない。"
        "必ずread_current_numbers、read_current_candidate、read_latest_owner_hold、"
        "read_previous_owner_hold、read_pending_business_checksを各一回読む。"
        "その後decide_next_actionのproposal_jsonに完全なJSON文字列を入れる。"
        "actionはwait_for_human_evidenceまたはcreate_next_candidateから自分で選ぶ。"
        "新証拠がない場合に同じ内容の案を量産しない。"
        "JSONのキーはcaseId,currentDocumentSha256,currentCandidateRowSha256,latestHoldRecordSha256,"
        "previousHoldRecordSha256,latestHoldTargetsCurrentCandidate,previousHoldTargetsCurrentCandidate,"
        "highAboveTrialUpper,allSixChecksPending,newBusinessEvidenceAvailable,action,reasonCode,customerSent。"
        "reasonCodeはno_new_business_evidenceまたはnew_evidence_requires_revision。"
        "SHAはToolの値を正確に使う。高値と上限は数値で比較する。"
        "余分なキーや自由文は入れない。拒否された場合はTool結果と照合して最大4回直す。"
    )
    user = "今回の人役保留を踏まえ、今の業務証拠を調べて。新しい事実があれば次案、なければ人の証拠待ちを残して。"
    definitions = [{"type": "function", "function": {"name": name,
                    "description": "Read one saved part of the fixed synthetic case.",
                    "parameters": {"type": "object", "properties": {}, "required": []}}}
                   for name in READ_TOOLS]
    definitions.append({"type": "function", "function": {"name": SUBMIT_TOOL,
                        "description": "Choose the next action after all five reads.",
                        "parameters": {"type": "object", "properties": {
                            "proposal_json": {"type": "string", "description": "Complete JSON string with the 13 named keys."}},
                            "required": ["proposal_json"]}}})
    messages: list[dict] = [{"role": "system", "content": instructions},
                            {"role": "user", "content": user}]
    trace = {"runId": run_id, "caseId": request_id,
             "classification": "new_local_real_qwen3_8b_fixed_synthetic_ollama_native",
             "startedAtUtc": controller.now(),
             "input": {"system": instructions, "user": user, "toolDefinitions": definitions},
             "modelTurns": [], "toolOutputs": [], "submissions": []}
    events: list[dict] = []
    seen: set[str] = set()
    accepted = None
    empty_replies = 0
    started = time.monotonic()
    try:
        for turn in range(13):
            if time.monotonic() - started > 180:
                raise TimeoutError("model_run_deadline")
            req_body = {"model": controller.MODEL, "messages": messages,
                        "tools": definitions, "stream": False, "think": False,
                        "options": {"num_predict": 2400}}
            req = Request(model_url.rstrip("/") + "/api/chat",
                          data=json.dumps(req_body, ensure_ascii=False).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(req, timeout=50) as response:
                model_response = json.load(response)
            assistant = model_response.get("message")
            if not isinstance(assistant, dict):
                raise ValueError("invalid_model_message")
            calls = assistant.get("tool_calls") or []
            if not isinstance(calls, list):
                raise ValueError("invalid_tool_calls")
            trace["modelTurns"].append({"turn": turn + 1, "response": model_response,
                                        "atUtc": controller.now()})
            messages.append(assistant)
            if not calls and accepted is None:
                empty_replies += 1
                if empty_replies > 2:
                    raise RuntimeError("model_stopped_without_submission")
                messages.append({"role": "user", "content":
                                 "読取結果を確認しました。本文で終了せず、decide_next_actionにJSON文字列を提出してください。"})
                continue
            for call in calls:
                fn = call.get("function", {}) if isinstance(call, dict) else {}
                name = fn.get("name")
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    args = json.loads(args, object_pairs_hook=_unique_pairs)
                if not isinstance(args, dict):
                    raise ValueError("invalid_tool_arguments")
                if name in READ_TOOLS:
                    if args or name in seen:
                        result = {"accepted": False, "code": "read_once_no_arguments"}
                    else:
                        seen.add(name)
                        result = tool_payload(name, b)
                        events.append({"kind": "tool_read", "toolName": name,
                                       "outputSha256": controller.digest(result), "atUtc": controller.now()})
                        trace["toolOutputs"].append({"toolName": name, "result": result})
                elif name == SUBMIT_TOOL:
                    if seen != set(READ_TOOLS):
                        result = {"accepted": False, "code": "all_five_reads_required"}
                    elif set(args) != {"proposal_json"}:
                        result = {"accepted": False, "code": "proposal_json_required"}
                    else:
                        facts, result = validate(args["proposal_json"], b)
                        trace["submissions"].append({"raw": args["proposal_json"],
                                                     "validation": result})
                        if facts is not None:
                            accepted = facts
                    events.append({"kind": "submission" if accepted else "submission_rejected",
                                   "toolName": name, "accepted": accepted is not None,
                                   "code": result["code"], "atUtc": controller.now()})
                else:
                    raise ValueError("unknown_tool")
                messages.append({"role": "tool", "tool_name": name,
                                 "content": controller.canonical(result)})
                if accepted is not None:
                    break
            if accepted is not None:
                break
        if accepted is None:
            raise RuntimeError("no_valid_submission")
    except Exception as exc:
        trace["exceptionType"] = type(exc).__name__
        trace["error"] = str(exc)[:300]
        raise
    finally:
        trace["endedAtUtc"] = controller.now()
        trace["accepted"] = accepted is not None
        TRACE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        encoded = controller.canonical(trace).encode()
        path = TRACE_DIR / f"{run_id}.json"
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    return events, accepted, time.monotonic() - started, sha256(encoded).hexdigest()


def start(model_url: str, request_id: str, value: dict) -> tuple[int, dict]:
    required = {"currentDocumentSha256", "currentCandidateRowSha256", "latestHoldRecordSha256",
                "operationId"}
    if (not isinstance(value, dict) or set(value) != required
            or any(not isinstance(value[k], str) or not HEX.fullmatch(value[k])
                   for k in required - {"operationId"})
            or not isinstance(value["operationId"], str)
            or not OPERATION.fullmatch(value["operationId"])):
        return 422, {"error": "資料・候補・最新保留の保存版と操作IDを指定してください。"}
    try:
        b = basis(request_id)
    except (ValueError, KeyError, sqlite3.Error, OSError):
        return 409, {"error": "資料・候補・最新保留を確認できません。"}
    if (value["currentDocumentSha256"] != b["sourceSha"]
            or value["currentCandidateRowSha256"] != b["candidate"]["rowSha256"]
            or value["latestHoldRecordSha256"] != b["latest"]["recordSha256"]):
        return 409, {"error": "保存版が一致しません。"}
    init_db()
    with checks.LOCK, checks._connect() as db:
        existing = db.execute(f"SELECT operation_id FROM {TABLE} WHERE request_id=?", (request_id,)).fetchone()
    if existing:
        return (200, read(request_id)) if existing["operation_id"] == value["operationId"] else (409, {"error": "別の待機判断が保存済みです。"})
    run_id = "EWD-" + uuid4().hex[:12].upper()
    phase = "preflight"
    try:
        controller.preflight(model_url)
        phase = "model_run"
        events, facts, seconds, trace_sha = agent_work(model_url, request_id, b, run_id)
        phase = "pre_save"
        fresh = basis(request_id)
        if (fresh["sourceSha"] != b["sourceSha"]
                or fresh["candidate"]["rowSha256"] != b["candidate"]["rowSha256"]
                or fresh["latest"]["recordSha256"] != b["latest"]["recordSha256"]
                or controller.canonical(facts) != controller.canonical(expected(fresh))):
            raise RuntimeError("basis_changed_before_save")
        wait_text = render(fresh, facts)
        data = {"request_id": request_id, "run_id": run_id,
                "operation_id": value["operationId"], "source_sha": b["sourceSha"],
                "candidate_sha": b["candidate"]["rowSha256"],
                "latest_hold_sha": b["latest"]["recordSha256"],
                "previous_hold_sha": b["previous"]["recordSha256"],
                "model_id": controller.MODEL, "model_digest": controller.DIGEST,
                "facts_json": controller.canonical(facts),
                "events_json": controller.canonical(events),
                "trace_sha": trace_sha, "wait_text": wait_text,
                "wait_text_sha": sha256(wait_text.encode()).hexdigest(),
                "roundtrip_seconds": seconds, "created_at_utc": controller.now()}
        row_sha = controller.digest(_body(data))
        phase = "insert"
        with checks.LOCK, checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = basis(request_id)
            if (latest["sourceSha"] != b["sourceSha"]
                    or latest["candidate"]["rowSha256"] != b["candidate"]["rowSha256"]
                    or latest["latest"]["recordSha256"] != b["latest"]["recordSha256"]):
                raise RuntimeError("basis_changed_at_insert")
            columns = tuple(data) + ("row_sha",)
            values = tuple(data.values()) + (row_sha,)
            db.execute(f"INSERT INTO {TABLE} ({','.join(columns)}) VALUES ({','.join('?' for _ in values)})",
                       values)
    except Exception as exc:
        return 409, {"error": "待機判断の保存が完了しませんでした。", "phase": phase,
                     "exceptionType": type(exc).__name__, "detail": str(exc)[:200],
                     "tracePath": str(TRACE_DIR / f"{run_id}.json") if (TRACE_DIR / f"{run_id}.json").exists() else None}
    return 201, read(request_id)
