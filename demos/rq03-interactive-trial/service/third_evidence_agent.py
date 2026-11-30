"""Third append-only synthetic evidence and local-model resumption in an isolated copy."""
from __future__ import annotations

from hashlib import sha256
import json
import os
import re
import sqlite3
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import controller
import fixture_trace
import evidence_wait_agent as wait
import versioned_evidence_agent as first
import second_evidence_agent as second
import verification_agent as checks

CASE_ID = first.CASE_ID
EVIDENCE_TABLE = "synthetic_third_versioned_human_evidence"
DECISION_TABLE = "synthetic_third_evidence_resumption_decisions"
TRACE_DIR = controller.ROOT / "private" / "third-evidence-traces"
EVIDENCE_VERSION = "3-synthetic-converter-fit"
CHECK_LABEL = "変換器適合"
USER_REQUEST = "三件目の変換器適合メモは好条件です。TS-40を採用できますか。旧版と数値・残条件を調べ、次の操作と返答を保存してください。"
ACTOR_ROLE = "local_synthetic_operator"
STATEMENT = "固定合成の変換器仕様メモでTS-40の0-5V出力と盤入力の名目条件が一致した。実機信号の測定と適合承認は含まない。"
READ_TOOLS = ("read_prior_wait", "read_current_numbers", "read_latest_hold", "read_second_human_evidence",
              "read_prior_resumption", "read_third_human_evidence", "read_remaining_checks")
SUBMIT_TOOL = "decide_third_resumption"
HEX = re.compile(r"[a-f0-9]{64}\Z")
OPERATION = first.OPERATION
_BASE_CACHE: dict | None = None
BASIS_SHA256 = "78ce7bf67758bd245c08077ace127c6442c65fd9d2b736e546f945abb082a932"


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {EVIDENCE_TABLE} (
          request_id TEXT PRIMARY KEY, operation_id TEXT UNIQUE NOT NULL,
          source_sha TEXT NOT NULL, candidate_sha TEXT NOT NULL,
          hold_sha TEXT NOT NULL, prior_wait_sha TEXT NOT NULL,
          second_evidence_sha TEXT NOT NULL, prior_second_decision_sha TEXT NOT NULL,
          version TEXT NOT NULL, check_label TEXT NOT NULL,
          actor_role TEXT NOT NULL, evidence_kind TEXT NOT NULL,
          statement TEXT NOT NULL, created_at_utc TEXT NOT NULL, row_sha TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS third_evidence_no_update BEFORE UPDATE ON {EVIDENCE_TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE TRIGGER IF NOT EXISTS third_evidence_no_delete BEFORE DELETE ON {EVIDENCE_TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE TABLE IF NOT EXISTS {DECISION_TABLE} (
          request_id TEXT PRIMARY KEY, run_id TEXT UNIQUE NOT NULL,
          operation_id TEXT UNIQUE NOT NULL, source_sha TEXT NOT NULL,
          candidate_sha TEXT NOT NULL, hold_sha TEXT NOT NULL,
          prior_wait_sha TEXT NOT NULL, second_evidence_sha TEXT NOT NULL,
          prior_second_decision_sha TEXT NOT NULL, third_evidence_sha TEXT NOT NULL,
          model_id TEXT NOT NULL, model_digest TEXT NOT NULL,
          facts_json TEXT NOT NULL, events_json TEXT NOT NULL,
          trace_sha TEXT NOT NULL, response_text TEXT NOT NULL,
          response_text_sha TEXT NOT NULL, roundtrip_seconds REAL NOT NULL,
          created_at_utc TEXT NOT NULL, row_sha TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS third_resumption_no_update BEFORE UPDATE ON {DECISION_TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE TRIGGER IF NOT EXISTS third_resumption_no_delete BEFORE DELETE ON {DECISION_TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        """)


def basis() -> dict:
    global _BASE_CACHE
    if _BASE_CACHE is not None:
        return _BASE_CACHE
    # Earlier evidence is a deliberately small synthetic fixture. It carries
    # no owner authentication identity or previous model trace. The package
    # validates this fixture, then writes only the new third-evidence run.
    payload = (controller.ROOT / "basis-snapshot.json").read_bytes()
    if sha256(payload).hexdigest() != BASIS_SHA256:
        raise ValueError("fixed_basis_digest_mismatch")
    b = json.loads(payload)
    if (b["latest"]["candidateRowSha256"] != b["candidate"]["rowSha256"]
            or b["secondEvidence"]["priorWaitRowSha256"] != b["wait"]["rowSha256"]
            or b["priorSecondDecision"]["secondEvidenceRowSha256"] != b["secondEvidence"]["rowSha256"]
            or b["priorSecondDecision"]["priorWaitRowSha256"] != b["wait"]["rowSha256"]
            or b["priorSecondDecision"]["structuredDecision"]["action"] != "continue_wait_for_real_evidence"
            or b["business"]["counts"] != {"quotes": 0, "sales_orders": 0}):
        raise ValueError("fixed_basis_chain_invalid")
    _BASE_CACHE = b
    return _BASE_CACHE


def _evidence_body(row: sqlite3.Row | dict) -> dict:
    return {"caseId": row["request_id"], "operationId": row["operation_id"],
            "documentSha256": row["source_sha"], "candidateRowSha256": row["candidate_sha"],
            "latestHoldRecordSha256": row["hold_sha"], "priorWaitRowSha256": row["prior_wait_sha"],
            "secondEvidenceRowSha256": row["second_evidence_sha"],
            "priorSecondResumptionRowSha256": row["prior_second_decision_sha"],
            "evidenceVersion": row["version"], "checkLabel": row["check_label"],
            "actorRole": row["actor_role"], "evidenceKind": row["evidence_kind"],
            "statement": row["statement"], "createdAtUtc": row["created_at_utc"]}


def read_evidence() -> dict | None:
    b = basis()
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {EVIDENCE_TABLE} WHERE request_id=?", (CASE_ID,)).fetchone()
    if row is None:
        return None
    body = _evidence_body(row)
    if (row["source_sha"] != b["sourceSha"]
            or row["candidate_sha"] != b["candidate"]["rowSha256"]
            or row["hold_sha"] != b["latest"]["recordSha256"]
            or row["prior_wait_sha"] != b["wait"]["rowSha256"]
            or row["second_evidence_sha"] != b["secondEvidence"]["rowSha256"]
            or row["prior_second_decision_sha"] != b["priorSecondDecision"]["rowSha256"]
            or row["version"] != EVIDENCE_VERSION or row["check_label"] != CHECK_LABEL
            or row["actor_role"] != ACTOR_ROLE
            or row["evidence_kind"] != "fixed_synthetic_human_check"
            or row["statement"] != STATEMENT
            or row["row_sha"] != controller.digest(body)):
        raise ValueError("third_evidence_integrity_invalid")
    return {**body, "rowSha256": row["row_sha"]}


def intake(value: dict) -> tuple[int, dict]:
    required = {"caseId", "documentSha256", "candidateRowSha256", "latestHoldRecordSha256",
                "priorWaitRowSha256", "secondEvidenceRowSha256", "priorSecondResumptionRowSha256",
                "evidenceVersion", "checkLabel", "actorRole", "evidenceKind", "statement", "operationId"}
    if not isinstance(value, dict) or set(value) != required:
        return 422, {"error": "三件目の対象版と合成担当入力を指定してください。"}
    if (any(not isinstance(value[k], str) or not HEX.fullmatch(value[k])
            for k in ("documentSha256", "candidateRowSha256", "latestHoldRecordSha256",
                      "priorWaitRowSha256", "secondEvidenceRowSha256", "priorSecondResumptionRowSha256"))
            or not isinstance(value["operationId"], str)
            or not OPERATION.fullmatch(value["operationId"])):
        return 422, {"error": "保存版または操作IDの形式が不正です。"}
    if (value["caseId"] != CASE_ID or value["evidenceVersion"] != EVIDENCE_VERSION
            or value["checkLabel"] != CHECK_LABEL or value["actorRole"] != ACTOR_ROLE
            or value["evidenceKind"] != "fixed_synthetic_human_check"
            or value["statement"] != STATEMENT):
        return 422, {"error": "固定合成の三件目証拠に一致しません。"}
    try:
        b = basis()
    except (ValueError, KeyError, OSError, sqlite3.Error):
        return 409, {"error": "前回の証拠と再判断を確認できません。"}
    if (value["documentSha256"] != b["sourceSha"]
            or value["candidateRowSha256"] != b["candidate"]["rowSha256"]
            or value["latestHoldRecordSha256"] != b["latest"]["recordSha256"]
            or value["priorWaitRowSha256"] != b["wait"]["rowSha256"]
            or value["secondEvidenceRowSha256"] != b["secondEvidence"]["rowSha256"]
            or value["priorSecondResumptionRowSha256"] != b["priorSecondDecision"]["rowSha256"]):
        return 409, {"error": "三件目証拠の対象版が現行保存行と一致しません。"}
    init_db()
    with checks.LOCK, checks._connect() as db:
        prior_row = db.execute(f"SELECT operation_id FROM {EVIDENCE_TABLE} WHERE request_id=?", (CASE_ID,)).fetchone()
    if prior_row:
        return ((200, read_evidence()) if prior_row["operation_id"] == value["operationId"]
                else (409, {"error": "三件目の証拠は既に保存済みです。"}))
    data = {"request_id": CASE_ID, "operation_id": value["operationId"],
            "source_sha": b["sourceSha"], "candidate_sha": b["candidate"]["rowSha256"],
            "hold_sha": b["latest"]["recordSha256"], "prior_wait_sha": b["wait"]["rowSha256"],
            "second_evidence_sha": b["secondEvidence"]["rowSha256"],
            "prior_second_decision_sha": b["priorSecondDecision"]["rowSha256"],
            "version": EVIDENCE_VERSION, "check_label": CHECK_LABEL,
            "actor_role": ACTOR_ROLE, "evidence_kind": "fixed_synthetic_human_check",
            "statement": STATEMENT, "created_at_utc": controller.now()}
    row_sha = controller.digest(_evidence_body(data))
    try:
        with checks.LOCK, checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            fresh = basis()
            if (fresh["sourceSha"] != b["sourceSha"]
                    or fresh["candidate"]["rowSha256"] != b["candidate"]["rowSha256"]
                    or fresh["latest"]["recordSha256"] != b["latest"]["recordSha256"]
                    or fresh["wait"]["rowSha256"] != b["wait"]["rowSha256"]
                    or fresh["secondEvidence"]["rowSha256"] != b["secondEvidence"]["rowSha256"]
                    or fresh["priorSecondDecision"]["rowSha256"] != b["priorSecondDecision"]["rowSha256"]):
                raise ValueError("basis_changed_at_intake")
            cols = tuple(data) + ("row_sha",)
            db.execute(f"INSERT INTO {EVIDENCE_TABLE} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                       tuple(data.values()) + (row_sha,))
    except (ValueError, sqlite3.Error):
        return 409, {"error": "三件目の証拠を保存できませんでした。"}
    return 201, read_evidence()


def resume_basis() -> dict:
    b = basis()
    third = read_evidence()
    if third is None:
        raise ValueError("third_evidence_missing")
    pending = b["candidate"]["structuredFacts"]["pendingChecks"]
    expected_labels = ["盤配線", second.CHECK_LABEL, CHECK_LABEL]
    if (len(pending) != 6 or not all(x["pending"] is True for x in pending)
            or any(len([x for x in pending if x["label"] == label]) != 1 for label in expected_labels)):
        raise ValueError("pending_check_basis_changed")
    remaining = [x for x in pending if x["label"] not in expected_labels]
    return {**b, "thirdEvidence": third, "syntheticRemaining": remaining}


def tool_payload(name: str, b: dict) -> dict:
    if name == READ_TOOLS[0]:
        return {"caseId": CASE_ID, "priorWaitRowSha256": b["wait"]["rowSha256"],
                "action": b["wait"]["structuredDecision"]["action"]}
    if name == READ_TOOLS[1]:
        s = b["source"]
        return {"documentSha256": b["sourceSha"], "observedHighV": s["observedHighV"],
                "trialUpperV": s["syntheticTrialUpperToleranceV"],
                "physicalMeasurementVerified": s["physicalMeasurementVerified"],
                "physicalFitApproved": s["physicalFitApproved"]}
    if name == READ_TOOLS[2]:
        return {"latestHoldRecordSha256": b["latest"]["recordSha256"],
                "candidateRowSha256": b["candidate"]["rowSha256"],
                "holdTargetsCurrentCandidate": b["latest"]["candidateRowSha256"] == b["candidate"]["rowSha256"],
                "decision": b["latest"]["decision"]}
    if name == READ_TOOLS[3]:
        e = b["secondEvidence"]
        return {"secondEvidenceRowSha256": e["rowSha256"], "checkLabel": e["checkLabel"],
                "evidenceVersion": e["evidenceVersion"], "actorRole": e["actorRole"],
                "priorWaitRowSha256": e["priorWaitRowSha256"]}
    if name == READ_TOOLS[4]:
        d = b["priorSecondDecision"]
        return {"priorSecondResumptionRowSha256": d["rowSha256"],
                "secondEvidenceRowSha256": d["secondEvidenceRowSha256"],
                "priorWaitRowSha256": d["priorWaitRowSha256"],
                "action": d["structuredDecision"]["action"],
                "candidateCreated": d["candidateCreated"], "customerSent": d["customerSent"]}
    if name == READ_TOOLS[5]:
        e = b["thirdEvidence"]
        return {"thirdEvidenceRowSha256": e["rowSha256"],
                "secondEvidenceRowSha256": e["secondEvidenceRowSha256"],
                "priorSecondResumptionRowSha256": e["priorSecondResumptionRowSha256"],
                "checkLabel": e["checkLabel"], "evidenceVersion": e["evidenceVersion"],
                "actorRole": e["actorRole"], "syntheticNominalFit": True}
    if name == READ_TOOLS[6]:
        return {"syntheticEvidenceInputCount": 3,
                "syntheticEvidenceInputChecks": [b["evidence"]["checkLabel"],
                                                  b["secondEvidence"]["checkLabel"],
                                                  b["thirdEvidence"]["checkLabel"]],
                "syntheticUnfilledCheckCount": len(b["syntheticRemaining"]),
                "syntheticUnfilledChecks": [x["label"] for x in b["syntheticRemaining"]],
                "realEmployeeCheckCount": 0,
                "quotes": b["business"]["counts"]["quotes"],
                "orders": b["business"]["counts"]["sales_orders"]}
    raise KeyError(name)


def expected(b: dict) -> dict:
    p = {name: tool_payload(name, b) for name in READ_TOOLS}
    w, nums, hold, second_e, prior_d, third_e, remaining = (p[name] for name in READ_TOOLS)
    if (second_e["secondEvidenceRowSha256"] != prior_d["secondEvidenceRowSha256"]
            or second_e["priorWaitRowSha256"] != w["priorWaitRowSha256"]
            or third_e["secondEvidenceRowSha256"] != second_e["secondEvidenceRowSha256"]
            or third_e["priorSecondResumptionRowSha256"] != prior_d["priorSecondResumptionRowSha256"]
            or not hold["holdTargetsCurrentCandidate"]
            or hold["decision"] != "business_hold"
            or prior_d["action"] != "continue_wait_for_real_evidence"
            or prior_d["candidateCreated"] is not False or prior_d["customerSent"] is not False):
        raise ValueError("third_evidence_chain_invalid")
    return {"caseId": w["caseId"], "documentSha256": nums["documentSha256"],
            "candidateRowSha256": hold["candidateRowSha256"],
            "latestHoldRecordSha256": hold["latestHoldRecordSha256"],
            "priorWaitRowSha256": w["priorWaitRowSha256"],
            "secondEvidenceRowSha256": second_e["secondEvidenceRowSha256"],
            "priorSecondResumptionRowSha256": prior_d["priorSecondResumptionRowSha256"],
            "thirdEvidenceRowSha256": third_e["thirdEvidenceRowSha256"],
            "syntheticEvidenceInputCount": remaining["syntheticEvidenceInputCount"],
            "syntheticUnfilledCheckCount": remaining["syntheticUnfilledCheckCount"],
            "realEmployeeCheckCount": remaining["realEmployeeCheckCount"],
            "converterSyntheticNominalFit": third_e["syntheticNominalFit"],
            "highAboveTrialUpper": nums["observedHighV"] > nums["trialUpperV"],
            "physicalMeasurementVerified": nums["physicalMeasurementVerified"],
            "physicalFitApproved": nums["physicalFitApproved"],
            "action": "continue_wait_for_real_evidence",
            "candidateCreated": False, "customerSent": False}


def validate(raw: str | dict, b: dict) -> tuple[dict | None, dict]:
    if not isinstance(raw, (str, dict)):
        return None, {"accepted": False, "code": "json_object_required"}
    try:
        encoded = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, sort_keys=True,
                                                               separators=(",", ":"), allow_nan=False)
        if not 2 <= len(encoded) <= 12000:
            return None, {"accepted": False, "code": "json_size_invalid"}
        actual = json.loads(encoded, object_pairs_hook=wait._unique_pairs,
                            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite")))
    except (TypeError, ValueError):
        return None, {"accepted": False, "code": "invalid_json"}
    want = expected(b)
    diff = wait.source_store._difference(actual, want)
    if diff:
        return None, {"accepted": False, "code": "evidence_or_action_mismatch", "path": diff["path"]}
    return want, {"accepted": True, "code": "third_synthetic_evidence_continue_wait"}


def render(b: dict, facts: dict) -> str:
    if controller.canonical(facts) != controller.canonical(expected(b)):
        raise ValueError("unvalidated_facts")
    return "\n".join([
        "固定合成TS-40・9台案件で、三件目の人役『変換器適合』確認を受け取りました。",
        "Agentは旧待機、数値資料、直前HOLD、二件目の人役証拠と再判断、三件目証拠、残条件を読みました。",
        "隔離デモ内の固定合成証拠入力は3件、未入力3件です。実担当による確認は0件です。",
        "変換器の名目条件は合成メモで一致しました。実機の適合承認ではありません。",
        "模擬高値5.2Vは合成試験上限5.0Vを超え、信号品質の適合条件は未達です。盤端実測と適合承認もありません。",
        "固定合成seedの旧待機・先行証拠・先行再判断は変更せず、三件目証拠と再判断を別行に追記しました。",
        "直前案は業務保留です。新案、採用、顧客送信、見積発行、受注登録はしていません。",
    ])


def _decision_body(row: sqlite3.Row | dict) -> dict:
    return {"caseId": row["request_id"], "runId": row["run_id"], "operationId": row["operation_id"],
            "documentSha256": row["source_sha"], "candidateRowSha256": row["candidate_sha"],
            "latestHoldRecordSha256": row["hold_sha"], "priorWaitRowSha256": row["prior_wait_sha"],
            "secondEvidenceRowSha256": row["second_evidence_sha"],
            "priorSecondResumptionRowSha256": row["prior_second_decision_sha"],
            "thirdEvidenceRowSha256": row["third_evidence_sha"],
            "modelId": row["model_id"], "modelDigest": row["model_digest"],
            "structuredDecision": json.loads(row["facts_json"]),
            "agentEvents": json.loads(row["events_json"]),
            "traceSha256": row["trace_sha"], "responseText": row["response_text"],
            "responseTextSha256": row["response_text_sha"],
            "resultKind": "third_synthetic_evidence_continue_wait",
            "modelDecisionOrigin": "new_local_real_model_structured_action_app_checked",
            "candidateCreated": False, "candidateAdopted": False, "customerSent": False,
            "quoteIssued": False, "orderRegistered": False,
            "apiAndToolRoundTripSeconds": row["roundtrip_seconds"],
            "pureModelComputeSeconds": None, "createdAtUtc": row["created_at_utc"]}


def read_decision() -> dict | None:
    b = resume_basis()
    with checks.LOCK, checks._connect() as db:
        row = db.execute(f"SELECT * FROM {DECISION_TABLE} WHERE request_id=?", (CASE_ID,)).fetchone()
    if row is None:
        return None
    body = _decision_body(row)
    trace_path = TRACE_DIR / f"{row['run_id']}.json"
    if (row["source_sha"] != b["sourceSha"]
            or row["candidate_sha"] != b["candidate"]["rowSha256"]
            or row["hold_sha"] != b["latest"]["recordSha256"]
            or row["prior_wait_sha"] != b["wait"]["rowSha256"]
            or row["second_evidence_sha"] != b["secondEvidence"]["rowSha256"]
            or row["prior_second_decision_sha"] != b["priorSecondDecision"]["rowSha256"]
            or row["third_evidence_sha"] != b["thirdEvidence"]["rowSha256"]
            or row["model_id"] != controller.MODEL or row["model_digest"] != controller.DIGEST
            or row["facts_json"] != controller.canonical(expected(b))
            or row["response_text"] != render(b, expected(b))
            or row["response_text_sha"] != sha256(row["response_text"].encode()).hexdigest()
            or not fixture_trace.verified(trace_path, row["trace_sha"])
            or row["row_sha"] != controller.digest(body)):
        raise ValueError("third_resumption_integrity_invalid")
    return {**body, "rowSha256": row["row_sha"], "tracePath": str(trace_path)}


def agent_work(model_url: str, b: dict, run_id: str) -> tuple[list[dict], dict, float, str]:
    parsed = urlparse(model_url)
    if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1"):
        raise ValueError("ollama_must_be_loopback")
    system = (
        "固定合成TS-40案件で三件目の模擬人役証拠を受けた後の操作を決める。"
        "必ずread_prior_wait、read_current_numbers、read_latest_hold、read_second_human_evidence、"
        "read_prior_resumption、read_third_human_evidence、read_remaining_checksを各1回読み、"
        "decide_third_resumptionへ完全なJSONオブジェクトを提出する。"
        "人役は隔離ローカル画面の固定合成操作で実担当確認ではない。合成seedの旧候補の未確認6件と、"
        "隔離デモで3件入力後の残数を区別する。数値と適合状態はToolで読み、条件に照らして判断する。"
        "根拠なしに候補を作成・採用・送信しない。"
        "提出キーはcaseId,documentSha256,candidateRowSha256,latestHoldRecordSha256,priorWaitRowSha256,"
        "secondEvidenceRowSha256,priorSecondResumptionRowSha256,thirdEvidenceRowSha256,syntheticEvidenceInputCount,"
        "syntheticUnfilledCheckCount,realEmployeeCheckCount,converterSyntheticNominalFit,highAboveTrialUpper,physicalMeasurementVerified,"
        "physicalFitApproved,action,candidateCreated,customerSent。"
        "actionはcontinue_wait_for_real_evidenceまたはcreate_next_candidate。"
        "caseIdはread_prior_waitの値を転記し、SHAはToolの値を正確に転記する。"
        "余分なキー・自由文を入れず、拒否時はTool結果と照合して修正する。"
    )
    user = USER_REQUEST
    definitions = [{"type": "function", "function": {"name": name,
                    "description": "Read one saved part of the fixed synthetic case.",
                    "parameters": {"type": "object", "properties": {}, "required": []}}}
                   for name in READ_TOOLS]
    string_fields = ("caseId", "documentSha256", "candidateRowSha256", "latestHoldRecordSha256",
                     "priorWaitRowSha256", "secondEvidenceRowSha256", "priorSecondResumptionRowSha256",
                     "thirdEvidenceRowSha256", "action")
    integer_fields = ("syntheticEvidenceInputCount", "syntheticUnfilledCheckCount", "realEmployeeCheckCount")
    boolean_fields = ("converterSyntheticNominalFit", "highAboveTrialUpper", "physicalMeasurementVerified", "physicalFitApproved",
                      "candidateCreated", "customerSent")
    proposal = {**{k: {"type": "string"} for k in string_fields},
                **{k: {"type": "integer"} for k in integer_fields},
                **{k: {"type": "boolean"} for k in boolean_fields}}
    definitions.append({"type": "function", "function": {"name": SUBMIT_TOOL,
                        "description": "Submit the next action after all seven reads.",
                        "parameters": {"type": "object", "properties": {
                            "proposal_json": {"type": "object", "properties": proposal,
                                              "required": list(proposal), "additionalProperties": False}},
                            "required": ["proposal_json"]}}})
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    trace = {"runId": run_id, "caseId": CASE_ID,
             "classification": "new_local_real_qwen3_8b_fixed_synthetic_ollama_native",
             "startedAtUtc": controller.now(),
             "input": {"system": system, "user": user, "humanInput": b["thirdEvidence"],
                       "toolDefinitions": definitions},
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
            req_body = {"model": controller.MODEL, "messages": messages, "tools": definitions,
                        "stream": False, "think": False, "options": {"num_predict": 2800}}
            req = Request(model_url.rstrip("/") + "/api/chat",
                          data=json.dumps(req_body, ensure_ascii=False).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(req, timeout=60) as response:
                model_response = json.load(response, object_pairs_hook=wait._unique_pairs,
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
                messages.append({"role": "user", "content": "本文で終了せず、7件の読取後にdecide_third_resumptionへ完全なJSONオブジェクトを提出してください。"})
                continue
            for call in calls:
                fn = call.get("function", {}) if isinstance(call, dict) else {}
                name = fn.get("name")
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    args = json.loads(args, object_pairs_hook=wait._unique_pairs)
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
                        result = {"accepted": False, "code": "all_seven_reads_required"}
                    elif set(args) != {"proposal_json"}:
                        result = {"accepted": False, "code": "proposal_json_required"}
                    else:
                        facts, result = validate(args["proposal_json"], b)
                        if result.get("path") == "$.highAboveTrialUpper":
                            numbers = tool_payload("read_current_numbers", b)
                            result = {**result,
                                      "observedHighV": numbers["observedHighV"],
                                      "trialUpperV": numbers["trialUpperV"],
                                      "numericCheck": "observedHighV > trialUpperV を再計算してください。"}
                        trace["submissions"].append({"raw": args["proposal_json"], "validation": result})
                        if facts is not None:
                            accepted = facts
                    events.append({"kind": "submission" if accepted else "submission_rejected",
                                   "toolName": name, "accepted": accepted is not None,
                                   "code": result["code"],
                                   "path": result.get("path") if accepted is None else None,
                                   "atUtc": controller.now()})
                else:
                    raise ValueError("unknown_tool")
                messages.append({"role": "tool", "tool_name": name, "content": controller.canonical(result)})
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
    required = {"documentSha256", "candidateRowSha256", "latestHoldRecordSha256", "priorWaitRowSha256",
                "secondEvidenceRowSha256", "priorSecondResumptionRowSha256", "thirdEvidenceRowSha256", "operationId"}
    if (not isinstance(value, dict) or set(value) != required
            or any(not isinstance(value[k], str) or not HEX.fullmatch(value[k]) for k in required - {"operationId"})
            or not isinstance(value["operationId"], str) or not OPERATION.fullmatch(value["operationId"])):
        return 422, {"error": "前回判断・三件目証拠を含む保存版と操作IDを指定してください。"}
    try:
        b = resume_basis()
    except (ValueError, KeyError, OSError, sqlite3.Error):
        return 409, {"error": "前回判断と三件目証拠を確認できません。"}
    if (value["documentSha256"] != b["sourceSha"]
            or value["candidateRowSha256"] != b["candidate"]["rowSha256"]
            or value["latestHoldRecordSha256"] != b["latest"]["recordSha256"]
            or value["priorWaitRowSha256"] != b["wait"]["rowSha256"]
            or value["secondEvidenceRowSha256"] != b["secondEvidence"]["rowSha256"]
            or value["priorSecondResumptionRowSha256"] != b["priorSecondDecision"]["rowSha256"]
            or value["thirdEvidenceRowSha256"] != b["thirdEvidence"]["rowSha256"]):
        return 409, {"error": "三件目再判断の対象版が現行保存行と一致しません。"}
    init_db()
    with checks.LOCK, checks._connect() as db:
        prior_row = db.execute(f"SELECT operation_id FROM {DECISION_TABLE} WHERE request_id=?", (CASE_ID,)).fetchone()
    if prior_row:
        return ((200, read_decision()) if prior_row["operation_id"] == value["operationId"]
                else (409, {"error": "別の三件目再判断が保存済みです。"}))
    run_id = "TER-" + uuid4().hex[:12].upper()
    phase = "preflight"
    try:
        controller.preflight(model_url)
        phase = "model_run"
        events, facts, seconds, trace_sha = agent_work(model_url, b, run_id)
        phase = "pre_save"
        fresh = resume_basis()
        if (fresh["sourceSha"] != b["sourceSha"]
                or fresh["candidate"]["rowSha256"] != b["candidate"]["rowSha256"]
                or fresh["latest"]["recordSha256"] != b["latest"]["recordSha256"]
                or fresh["wait"]["rowSha256"] != b["wait"]["rowSha256"]
                or fresh["secondEvidence"]["rowSha256"] != b["secondEvidence"]["rowSha256"]
                or fresh["priorSecondDecision"]["rowSha256"] != b["priorSecondDecision"]["rowSha256"]
                or fresh["thirdEvidence"]["rowSha256"] != b["thirdEvidence"]["rowSha256"]
                or controller.canonical(facts) != controller.canonical(expected(fresh))):
            raise RuntimeError("basis_changed_before_save")
        reply = render(fresh, facts)
        data = {"request_id": CASE_ID, "run_id": run_id, "operation_id": value["operationId"],
                "source_sha": b["sourceSha"], "candidate_sha": b["candidate"]["rowSha256"],
                "hold_sha": b["latest"]["recordSha256"], "prior_wait_sha": b["wait"]["rowSha256"],
                "second_evidence_sha": b["secondEvidence"]["rowSha256"],
                "prior_second_decision_sha": b["priorSecondDecision"]["rowSha256"],
                "third_evidence_sha": b["thirdEvidence"]["rowSha256"],
                "model_id": controller.MODEL, "model_digest": controller.DIGEST,
                "facts_json": controller.canonical(facts), "events_json": controller.canonical(events),
                "trace_sha": trace_sha, "response_text": reply,
                "response_text_sha": sha256(reply.encode()).hexdigest(),
                "roundtrip_seconds": seconds, "created_at_utc": controller.now()}
        row_sha = controller.digest(_decision_body(data))
        phase = "insert"
        with checks.LOCK, checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = resume_basis()
            if any((latest[key][sub] if sub else latest[key]) != (b[key][sub] if sub else b[key]) for key, sub in (
                    ("sourceSha", None), ("candidate", "rowSha256"), ("latest", "recordSha256"),
                    ("wait", "rowSha256"), ("secondEvidence", "rowSha256"),
                    ("priorSecondDecision", "rowSha256"), ("thirdEvidence", "rowSha256"))):
                raise RuntimeError("basis_changed_at_insert")
            cols = tuple(data) + ("row_sha",)
            db.execute(f"INSERT INTO {DECISION_TABLE} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                       tuple(data.values()) + (row_sha,))
    except Exception as exc:
        return 409, {"error": "三件目再判断の保存が完了しませんでした。", "phase": phase,
                     "exceptionType": type(exc).__name__, "detail": str(exc)[:200],
                     "tracePath": str(TRACE_DIR / f"{run_id}.json") if (TRACE_DIR / f"{run_id}.json").exists() else None}
    return 201, read_decision()
