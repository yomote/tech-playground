"""Versioned synthetic human evidence intake and real-model partial resume.

This is an isolated demonstration. A root proxy enters one simulated technical
check. The application appends evidence and a separate decision; the previous
wait and all old business rows remain immutable. It cannot send or adopt.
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
import evidence_wait_agent as prior
import verification_agent as checks


CASE_ID = prior.CASE_ID
EVIDENCE_TABLE = "synthetic_versioned_human_evidence"
DECISION_TABLE = "synthetic_evidence_resumption_decisions"
TRACE_DIR = controller.ROOT / "private" / "evidence-resume-traces"
HEX = re.compile(r"[a-f0-9]{64}\Z")
OPERATION = prior.OPERATION
CHECK_LABEL = "盤配線"
HUMAN_ROLE = "root_proxy_synthetic_technical"
EVIDENCE_VERSION = "1-synthetic-panel-wiring"
EVIDENCE_STATEMENT = "固定合成の盤配線図で信号線の接続先を確認した。現物測定と適合承認は含まない。"
READ_TOOLS = ("read_prior_wait", "read_current_numbers", "read_latest_hold",
              "read_new_human_evidence", "read_remaining_checks")
SUBMIT_TOOL = "decide_resumed_action"


def _init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {EVIDENCE_TABLE} (
          request_id TEXT PRIMARY KEY, operation_id TEXT UNIQUE NOT NULL,
          source_sha TEXT NOT NULL, candidate_sha TEXT NOT NULL,
          hold_sha TEXT NOT NULL, prior_wait_sha TEXT NOT NULL,
          version TEXT NOT NULL, check_label TEXT NOT NULL,
          actor_role TEXT NOT NULL, evidence_kind TEXT NOT NULL,
          statement TEXT NOT NULL, created_at_utc TEXT NOT NULL,
          row_sha TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS versioned_evidence_no_update BEFORE UPDATE ON {EVIDENCE_TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE TRIGGER IF NOT EXISTS versioned_evidence_no_delete BEFORE DELETE ON {EVIDENCE_TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE TABLE IF NOT EXISTS {DECISION_TABLE} (
          request_id TEXT PRIMARY KEY, run_id TEXT UNIQUE NOT NULL,
          operation_id TEXT UNIQUE NOT NULL, source_sha TEXT NOT NULL,
          candidate_sha TEXT NOT NULL, hold_sha TEXT NOT NULL,
          prior_wait_sha TEXT NOT NULL, evidence_sha TEXT NOT NULL,
          model_id TEXT NOT NULL, model_digest TEXT NOT NULL,
          facts_json TEXT NOT NULL, events_json TEXT NOT NULL,
          trace_sha TEXT NOT NULL, response_text TEXT NOT NULL,
          response_text_sha TEXT NOT NULL, roundtrip_seconds REAL NOT NULL,
          created_at_utc TEXT NOT NULL, row_sha TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS evidence_resumption_no_update BEFORE UPDATE ON {DECISION_TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE TRIGGER IF NOT EXISTS evidence_resumption_no_delete BEFORE DELETE ON {DECISION_TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        """)


def _base() -> dict:
    b = prior.basis(CASE_ID)
    wait = prior.read(CASE_ID)
    if wait is None or wait["resultKind"] != "wait_for_human_evidence_no_new_candidate":
        raise ValueError("prior_wait_missing")
    if (wait["currentDocumentSha256"] != b["sourceSha"]
            or wait["currentCandidateRowSha256"] != b["candidate"]["rowSha256"]
            or wait["latestHoldRecordSha256"] != b["latest"]["recordSha256"]):
        raise ValueError("prior_wait_basis_mismatch")
    return {**b, "wait": wait}


def _evidence_body(row: sqlite3.Row | dict) -> dict:
    return {"caseId": row["request_id"], "operationId": row["operation_id"],
            "documentSha256": row["source_sha"],
            "candidateRowSha256": row["candidate_sha"],
            "latestHoldRecordSha256": row["hold_sha"],
            "priorWaitRowSha256": row["prior_wait_sha"],
            "evidenceVersion": row["version"], "checkLabel": row["check_label"],
            "actorRole": row["actor_role"], "evidenceKind": row["evidence_kind"],
            "statement": row["statement"], "createdAtUtc": row["created_at_utc"]}


def read_evidence() -> dict | None:
    b = _base()
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {EVIDENCE_TABLE} WHERE request_id=?", (CASE_ID,)).fetchone()
    if row is None:
        return None
    body = _evidence_body(row)
    if (row["source_sha"] != b["sourceSha"]
            or row["candidate_sha"] != b["candidate"]["rowSha256"]
            or row["hold_sha"] != b["latest"]["recordSha256"]
            or row["prior_wait_sha"] != b["wait"]["rowSha256"]
            or row["version"] != EVIDENCE_VERSION
            or row["check_label"] != CHECK_LABEL
            or row["actor_role"] != HUMAN_ROLE
            or row["evidence_kind"] != "fixed_synthetic_human_check"
            or row["statement"] != EVIDENCE_STATEMENT
            or row["row_sha"] != controller.digest(body)):
        raise ValueError("evidence_integrity_invalid")
    return {**body, "rowSha256": row["row_sha"]}


def intake(value: dict) -> tuple[int, dict]:
    """Append the root-proxy synthetic check against exact saved versions."""
    required = {"caseId", "documentSha256", "candidateRowSha256",
                "latestHoldRecordSha256", "priorWaitRowSha256", "evidenceVersion",
                "checkLabel", "actorRole", "evidenceKind", "statement", "operationId"}
    if not isinstance(value, dict) or set(value) != required:
        return 422, {"error": "版、確認項目、人役入力、操作IDを指定してください。"}
    if any(not isinstance(value[k], str) or not HEX.fullmatch(value[k])
           for k in ("documentSha256", "candidateRowSha256", "latestHoldRecordSha256", "priorWaitRowSha256")):
        return 422, {"error": "保存版の形式が不正です。"}
    if not isinstance(value["operationId"], str) or not OPERATION.fullmatch(value["operationId"]):
        return 422, {"error": "操作IDの形式が不正です。"}
    if (value["caseId"] != CASE_ID or value["evidenceVersion"] != EVIDENCE_VERSION
            or value["checkLabel"] != CHECK_LABEL or value["actorRole"] != HUMAN_ROLE
            or value["evidenceKind"] != "fixed_synthetic_human_check"
            or value["statement"] != EVIDENCE_STATEMENT):
        return 422, {"error": "この固定合成デモの人役証拠と一致しません。"}
    try:
        b = _base()
    except (ValueError, KeyError, OSError, sqlite3.Error):
        return 409, {"error": "保存済み待機を確認できません。"}
    if (value["documentSha256"] != b["sourceSha"]
            or value["candidateRowSha256"] != b["candidate"]["rowSha256"]
            or value["latestHoldRecordSha256"] != b["latest"]["recordSha256"]
            or value["priorWaitRowSha256"] != b["wait"]["rowSha256"]):
        return 409, {"error": "証拠の対象版が現在の保存状態と一致しません。"}
    _init_db()
    with checks.LOCK, checks._connect() as db:
        previous = db.execute(f"SELECT operation_id FROM {EVIDENCE_TABLE} WHERE request_id=?", (CASE_ID,)).fetchone()
    if previous:
        return ((200, read_evidence()) if previous["operation_id"] == value["operationId"]
                else (409, {"error": "別の版付き証拠が保存済みです。"}))
    data = {"request_id": CASE_ID, "operation_id": value["operationId"],
            "source_sha": b["sourceSha"],
            "candidate_sha": b["candidate"]["rowSha256"],
            "hold_sha": b["latest"]["recordSha256"],
            "prior_wait_sha": b["wait"]["rowSha256"],
            "version": EVIDENCE_VERSION, "check_label": CHECK_LABEL,
            "actor_role": HUMAN_ROLE, "evidence_kind": "fixed_synthetic_human_check",
            "statement": EVIDENCE_STATEMENT, "created_at_utc": controller.now()}
    row_sha = controller.digest(_evidence_body(data))
    try:
        with checks.LOCK, checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            fresh = _base()
            if (fresh["sourceSha"] != b["sourceSha"]
                    or fresh["candidate"]["rowSha256"] != b["candidate"]["rowSha256"]
                    or fresh["latest"]["recordSha256"] != b["latest"]["recordSha256"]
                    or fresh["wait"]["rowSha256"] != b["wait"]["rowSha256"]):
                raise ValueError("basis_changed_at_intake")
            cols = tuple(data) + ("row_sha",)
            vals = tuple(data.values()) + (row_sha,)
            db.execute(f"INSERT INTO {EVIDENCE_TABLE} ({','.join(cols)}) VALUES ({','.join('?' for _ in vals)})", vals)
    except (ValueError, sqlite3.Error):
        return 409, {"error": "人役証拠を保存できませんでした。"}
    return 201, read_evidence()


def _resume_basis() -> dict:
    b = _base()
    evidence = read_evidence()
    if evidence is None:
        raise ValueError("new_evidence_missing")
    pending = b["candidate"]["structuredFacts"]["pendingChecks"]
    if (len(pending) != 6 or not all(item["pending"] is True for item in pending)
            or len([item for item in pending if item["label"] == CHECK_LABEL]) != 1):
        raise ValueError("pending_check_basis_changed")
    remaining = [item for item in pending if item["label"] != CHECK_LABEL]
    return {**b, "evidence": evidence, "originalPending": pending,
            "syntheticRemaining": remaining}


def _tool_payload(name: str, b: dict) -> dict:
    if name == READ_TOOLS[0]:
        return {"caseId": CASE_ID, "priorWaitRowSha256": b["wait"]["rowSha256"],
                "action": b["wait"]["structuredDecision"]["action"],
                "candidateCreated": b["wait"]["candidateCreated"],
                "customerSent": b["wait"]["customerSent"]}
    if name == READ_TOOLS[1]:
        s = b["source"]
        return {"documentSha256": b["sourceSha"], "version": s["version"],
                "observedHighV": s["observedHighV"],
                "trialUpperV": s["syntheticTrialUpperToleranceV"],
                "physicalMeasurementVerified": s["physicalMeasurementVerified"],
                "physicalFitApproved": s["physicalFitApproved"]}
    if name == READ_TOOLS[2]:
        return {"holdRecordSha256": b["latest"]["recordSha256"],
                "candidateRowSha256": b["candidate"]["rowSha256"],
                "holdTargetsCurrentCandidate":
                    b["latest"]["candidateRowSha256"] == b["candidate"]["rowSha256"],
                "decision": b["latest"]["decision"]}
    if name == READ_TOOLS[3]:
        e = b["evidence"]
        return {"caseId": CASE_ID, "evidenceRowSha256": e["rowSha256"], "evidenceVersion": e["evidenceVersion"],
                "checkLabel": e["checkLabel"], "actorRole": e["actorRole"],
                "evidenceKind": e["evidenceKind"], "statement": e["statement"],
                "documentSha256": e["documentSha256"],
                "candidateRowSha256": e["candidateRowSha256"],
                "latestHoldRecordSha256": e["latestHoldRecordSha256"],
                "priorWaitRowSha256": e["priorWaitRowSha256"]}
    if name == READ_TOOLS[4]:
        return {"originalCandidatePendingChecks": len(b["originalPending"]),
                "syntheticCompletedCheck": CHECK_LABEL,
                "syntheticRemainingChecks": [x["label"] for x in b["syntheticRemaining"]],
                "realEmployeeCheckCount": 0,
                "quotes": b["business"]["counts"]["quotes"],
                "orders": b["business"]["counts"]["sales_orders"]}
    raise KeyError(name)


def expected(b: dict) -> dict:
    p = {name: _tool_payload(name, b) for name in READ_TOOLS}
    w, nums, hold, evidence, checks_out = (p[name] for name in READ_TOOLS)
    evidence_matches = (evidence["documentSha256"] == nums["documentSha256"]
                        and evidence["candidateRowSha256"] == hold["candidateRowSha256"]
                        and evidence["latestHoldRecordSha256"] == hold["holdRecordSha256"]
                        and evidence["priorWaitRowSha256"] == w["priorWaitRowSha256"])
    if not evidence_matches or not hold["holdTargetsCurrentCandidate"]:
        raise ValueError("evidence_scope_mismatch")
    return {"caseId": CASE_ID, "documentSha256": nums["documentSha256"],
            "candidateRowSha256": hold["candidateRowSha256"],
            "latestHoldRecordSha256": hold["holdRecordSha256"],
            "priorWaitRowSha256": w["priorWaitRowSha256"],
            "newEvidenceRowSha256": evidence["evidenceRowSha256"],
            "syntheticCompletedCheck": checks_out["syntheticCompletedCheck"],
            "syntheticRemainingCheckCount": len(checks_out["syntheticRemainingChecks"]),
            "realEmployeeCheckCount": checks_out["realEmployeeCheckCount"],
            "highAboveTrialUpper": nums["observedHighV"] > nums["trialUpperV"],
            "physicalMeasurementVerified": nums["physicalMeasurementVerified"],
            "physicalFitApproved": nums["physicalFitApproved"],
            "action": "continue_wait_for_real_evidence",
            "candidateCreated": False, "customerSent": False}


def validate(raw: str | dict, b: dict) -> tuple[dict | None, dict]:
    if not isinstance(raw, (str, dict)):
        return None, {"accepted": False, "code": "json_object_required"}
    try:
        encoded = (raw if isinstance(raw, str) else
                   json.dumps(raw, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":"), allow_nan=False))
        if not 2 <= len(encoded) <= 10000:
            return None, {"accepted": False, "code": "json_size_invalid"}
        actual = json.loads(encoded, object_pairs_hook=prior._unique_pairs,
                            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite")))
    except (TypeError, ValueError):
        return None, {"accepted": False, "code": "invalid_json"}
    want = expected(b)
    difference = prior.source_store._difference(actual, want)
    if difference:
        return None, {"accepted": False, "code": "evidence_or_action_mismatch",
                      "path": difference["path"]}
    return want, {"accepted": True, "code": "versioned_partial_evidence_wait_updated"}


def _render(b: dict, facts: dict) -> str:
    if controller.canonical(facts) != controller.canonical(expected(b)):
        raise ValueError("unvalidated_facts")
    return "\n".join([
        "固定合成TS-40・9台案件で、版付きの人役『盤配線』確認を受け取りました。",
        "Agentは前回の待機、数値資料、直前のHOLD、新しい証拠、残る確認項目を読みました。",
        "隔離デモ内の模擬確認は6件から1件進み、残り5件です。実担当による確認は0件です。",
        "模擬高値5.2Vは合成試験上限5.0Vを超え、現物測定と適合承認もありません。",
        "前回の待機はそのまま保存し、版付き証拠と再判断を別行へ追記しました。",
        "直前案は業務保留のままです。新案、採用、顧客送信、見積発行、受注登録はしていません。",
    ])


def _decision_body(row: sqlite3.Row | dict) -> dict:
    return {"caseId": row["request_id"], "runId": row["run_id"],
            "operationId": row["operation_id"],
            "documentSha256": row["source_sha"],
            "candidateRowSha256": row["candidate_sha"],
            "latestHoldRecordSha256": row["hold_sha"],
            "priorWaitRowSha256": row["prior_wait_sha"],
            "newEvidenceRowSha256": row["evidence_sha"],
            "modelId": row["model_id"], "modelDigest": row["model_digest"],
            "structuredDecision": json.loads(row["facts_json"]),
            "agentEvents": json.loads(row["events_json"]),
            "traceSha256": row["trace_sha"],
            "responseText": row["response_text"],
            "responseTextSha256": row["response_text_sha"],
            "resultKind": "partial_synthetic_evidence_recorded_continue_wait",
            "modelDecisionOrigin": "new_local_real_model_structured_action_app_checked",
            "candidateCreated": False, "candidateAdopted": False,
            "customerSent": False, "quoteIssued": False, "orderRegistered": False,
            "apiAndToolRoundTripSeconds": row["roundtrip_seconds"],
            "pureModelComputeSeconds": None, "createdAtUtc": row["created_at_utc"]}


def read_decision() -> dict | None:
    b = _resume_basis()
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {DECISION_TABLE} WHERE request_id=?", (CASE_ID,)).fetchone()
    if row is None:
        return None
    body = _decision_body(row)
    path = TRACE_DIR / f"{row['run_id']}.json"
    if (row["source_sha"] != b["sourceSha"]
            or row["candidate_sha"] != b["candidate"]["rowSha256"]
            or row["hold_sha"] != b["latest"]["recordSha256"]
            or row["prior_wait_sha"] != b["wait"]["rowSha256"]
            or row["evidence_sha"] != b["evidence"]["rowSha256"]
            or row["model_id"] != controller.MODEL
            or row["model_digest"] != controller.DIGEST
            or row["facts_json"] != controller.canonical(expected(b))
            or row["response_text"] != _render(b, expected(b))
            or row["response_text_sha"] != sha256(row["response_text"].encode()).hexdigest()
            or not fixture_trace.verified(path, row["trace_sha"])
            or row["row_sha"] != controller.digest(body)):
        raise ValueError("resumption_record_integrity_invalid")
    return {**body, "rowSha256": row["row_sha"], "tracePath": str(path)}


def _agent_work(model_url: str, b: dict, run_id: str) -> tuple[list[dict], dict, float, str]:
    parsed = urlparse(model_url)
    if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1"):
        raise ValueError("ollama_must_be_loopback")
    instructions = (
        "固定合成TS-40案件で、版付きの模擬人役証拠1件を受け取った後の操作を決める。"
        "必ずread_prior_wait、read_current_numbers、read_latest_hold、"
        "read_new_human_evidence、read_remaining_checksを各1回読み、decide_resumed_actionへ完全なJSONオブジェクトを提出する。"
        "人役はroot代理の固定合成であり、実担当確認ではない。旧候補の履歴上の未確認6件と、"
        "隔離デモで1件入力後の残5件を区別する。高値5.2Vが試験上限5.0Vを超えることと"
        "現物測定・適合承認なしを見て、待機更新か新候補かを判断する。"
        "根拠なしに候補を作成・採用・送信しない。"
        "提出キーはcaseId,documentSha256,candidateRowSha256,latestHoldRecordSha256,"
        "priorWaitRowSha256,newEvidenceRowSha256,syntheticCompletedCheck,"
        "syntheticRemainingCheckCount,realEmployeeCheckCount,highAboveTrialUpper,"
        "physicalMeasurementVerified,physicalFitApproved,action,candidateCreated,customerSent。"
        "actionはcontinue_wait_for_real_evidenceまたはcreate_next_candidate。"
        "caseIdはread_prior_waitのcaseIdを正確に転記する。TS-40は製品名で案件IDではない。"
        "SHAはToolの値を正確に転記し、真偽値と数値をJSON型で入れる。"
        "余分なキーや自由文を入れない。拒否されたらTool結果と照合して修正する。"
    )
    user = (
        "前回の証拠待ちの後、盤配線の模擬確認を版付きで受け付けました。"
        "新しい証拠の対象版と残る条件を調べ、次の操作と返答を保存してください。"
    )
    definitions = [{"type": "function", "function": {"name": name,
                    "description": "Read one saved part of the fixed synthetic case.",
                    "parameters": {"type": "object", "properties": {}, "required": []}}}
                   for name in READ_TOOLS]
    proposal_properties = {
        **{key: {"type": "string"} for key in (
            "caseId", "documentSha256", "candidateRowSha256", "latestHoldRecordSha256",
            "priorWaitRowSha256", "newEvidenceRowSha256", "syntheticCompletedCheck", "action")},
        **{key: {"type": "integer"} for key in (
            "syntheticRemainingCheckCount", "realEmployeeCheckCount")},
        **{key: {"type": "boolean"} for key in (
            "highAboveTrialUpper", "physicalMeasurementVerified", "physicalFitApproved",
            "candidateCreated", "customerSent")},
    }
    definitions.append({"type": "function", "function": {"name": SUBMIT_TOOL,
                        "description": "Submit the next action after all five reads.",
                        "parameters": {"type": "object", "properties": {
                            "proposal_json": {"type": "object", "properties": proposal_properties,
                                              "required": list(proposal_properties),
                                              "additionalProperties": False}},
                            "required": ["proposal_json"]}}})
    messages: list[dict] = [{"role": "system", "content": instructions},
                            {"role": "user", "content": user}]
    trace = {"runId": run_id, "caseId": CASE_ID,
             "classification": "new_local_real_qwen3_8b_fixed_synthetic_ollama_native",
             "startedAtUtc": controller.now(),
             "input": {"system": instructions, "user": user,
                       "humanInput": b["evidence"], "toolDefinitions": definitions},
             "modelTurns": [], "toolOutputs": [], "submissions": []}
    events: list[dict] = []
    seen: set[str] = set()
    accepted = None
    empty_replies = 0
    started = time.monotonic()
    try:
        for turn in range(16):
            if time.monotonic() - started > 210:
                raise TimeoutError("model_run_deadline")
            req_body = {"model": controller.MODEL, "messages": messages,
                        "tools": definitions, "stream": False, "think": False,
                        "options": {"num_predict": 2800}}
            req = Request(model_url.rstrip("/") + "/api/chat",
                          data=json.dumps(req_body, ensure_ascii=False).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(req, timeout=60) as response:
                model_response = json.load(response, object_pairs_hook=prior._unique_pairs,
                                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite")))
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
                                 "本文で終了せず、5件の読取後にdecide_resumed_actionへ完全なJSONオブジェクトを提出してください。"})
                continue
            for call in calls:
                fn = call.get("function", {}) if isinstance(call, dict) else {}
                name = fn.get("name")
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    args = json.loads(args, object_pairs_hook=prior._unique_pairs)
                if not isinstance(args, dict):
                    raise ValueError("invalid_tool_arguments")
                if name in READ_TOOLS:
                    if args or name in seen:
                        result = {"accepted": False, "code": "read_once_no_arguments"}
                    else:
                        seen.add(name)
                        result = _tool_payload(name, b)
                        events.append({"kind": "tool_read", "toolName": name,
                                       "outputSha256": controller.digest(result),
                                       "atUtc": controller.now()})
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


def start(model_url: str, value: dict) -> tuple[int, dict]:
    required = {"documentSha256", "candidateRowSha256", "latestHoldRecordSha256",
                "priorWaitRowSha256", "newEvidenceRowSha256", "operationId"}
    if (not isinstance(value, dict) or set(value) != required
            or any(not isinstance(value[k], str) or not HEX.fullmatch(value[k])
                   for k in required - {"operationId"})
            or not isinstance(value["operationId"], str)
            or not OPERATION.fullmatch(value["operationId"])):
        return 422, {"error": "資料・候補・保留・待機・証拠の保存版と操作IDを指定してください。"}
    try:
        b = _resume_basis()
    except (ValueError, KeyError, sqlite3.Error, OSError):
        return 409, {"error": "版付き証拠と前回待機を確認できません。"}
    if (value["documentSha256"] != b["sourceSha"]
            or value["candidateRowSha256"] != b["candidate"]["rowSha256"]
            or value["latestHoldRecordSha256"] != b["latest"]["recordSha256"]
            or value["priorWaitRowSha256"] != b["wait"]["rowSha256"]
            or value["newEvidenceRowSha256"] != b["evidence"]["rowSha256"]):
        return 409, {"error": "再開の対象版が現在の保存状態と一致しません。"}
    _init_db()
    with checks.LOCK, checks._connect() as db:
        previous = db.execute(f"SELECT operation_id FROM {DECISION_TABLE} WHERE request_id=?", (CASE_ID,)).fetchone()
    if previous:
        return ((200, read_decision()) if previous["operation_id"] == value["operationId"]
                else (409, {"error": "別の再判断が保存済みです。"}))
    run_id = "ERV-" + uuid4().hex[:12].upper()
    phase = "preflight"
    try:
        controller.preflight(model_url)
        phase = "model_run"
        events, facts, seconds, trace_sha = _agent_work(model_url, b, run_id)
        phase = "pre_save"
        fresh = _resume_basis()
        if (fresh["sourceSha"] != b["sourceSha"]
                or fresh["candidate"]["rowSha256"] != b["candidate"]["rowSha256"]
                or fresh["latest"]["recordSha256"] != b["latest"]["recordSha256"]
                or fresh["wait"]["rowSha256"] != b["wait"]["rowSha256"]
                or fresh["evidence"]["rowSha256"] != b["evidence"]["rowSha256"]
                or controller.canonical(facts) != controller.canonical(expected(fresh))):
            raise RuntimeError("basis_changed_before_save")
        reply = _render(fresh, facts)
        data = {"request_id": CASE_ID, "run_id": run_id,
                "operation_id": value["operationId"], "source_sha": b["sourceSha"],
                "candidate_sha": b["candidate"]["rowSha256"],
                "hold_sha": b["latest"]["recordSha256"],
                "prior_wait_sha": b["wait"]["rowSha256"],
                "evidence_sha": b["evidence"]["rowSha256"],
                "model_id": controller.MODEL, "model_digest": controller.DIGEST,
                "facts_json": controller.canonical(facts),
                "events_json": controller.canonical(events),
                "trace_sha": trace_sha, "response_text": reply,
                "response_text_sha": sha256(reply.encode()).hexdigest(),
                "roundtrip_seconds": seconds, "created_at_utc": controller.now()}
        row_sha = controller.digest(_decision_body(data))
        phase = "insert"
        with checks.LOCK, checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = _resume_basis()
            if (latest["sourceSha"] != b["sourceSha"]
                    or latest["candidate"]["rowSha256"] != b["candidate"]["rowSha256"]
                    or latest["latest"]["recordSha256"] != b["latest"]["recordSha256"]
                    or latest["wait"]["rowSha256"] != b["wait"]["rowSha256"]
                    or latest["evidence"]["rowSha256"] != b["evidence"]["rowSha256"]):
                raise RuntimeError("basis_changed_at_insert")
            cols = tuple(data) + ("row_sha",)
            vals = tuple(data.values()) + (row_sha,)
            db.execute(f"INSERT INTO {DECISION_TABLE} ({','.join(cols)}) VALUES ({','.join('?' for _ in vals)})", vals)
    except Exception as exc:
        return 409, {"error": "再判断の保存が完了しませんでした。", "phase": phase,
                     "exceptionType": type(exc).__name__, "detail": str(exc)[:200],
                     "tracePath": str(TRACE_DIR / f"{run_id}.json") if (TRACE_DIR / f"{run_id}.json").exists() else None}
    return 201, read_decision()
