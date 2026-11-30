"""A local real-model reread of the synthetic numeric source and owner HOLD.

Only a new, unsent candidate is appended to the isolated copy. The model
submits structured facts; the application checks the arithmetic and versions
and renders the text. This is not an employee or deployed business service.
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
import numeric_owner_review as owner
import reference_numeric_only_agent as prior_store
import verification_agent as checks


CASE_ID = owner.CASE_ID
TABLE = "synthetic_numeric_hold_reread_candidates"
TRACE_DIR = controller.ROOT / "private" / "numeric-hold-reread-traces"
READ_TOOLS = ("read_current_numbers", "read_prior_candidate",
              "read_owner_hold", "read_pending_items")
SUBMIT_TOOL = "submit_next_unsent_candidate"
HEX = re.compile(r"[a-f0-9]{64}\Z")
OPERATION = owner.OPERATION


def basis(request_id: str) -> dict:
    if request_id != CASE_ID:
        raise ValueError("case_not_selected")
    candidate = prior_store.read(request_id)
    review = owner.read(request_id)
    source_path = prior_store.NUMERIC_SOURCE
    source_bytes = source_path.read_bytes()
    source = json.loads(source_bytes)
    business = controller.status(request_id)
    if (candidate is None or review is None or not isinstance(source, dict)
            or sha256(source_bytes).hexdigest() != owner.EXPECTED_DOCUMENT_SHA
            or candidate["rowSha256"] != owner.EXPECTED_CANDIDATE_SHA
            or candidate["currentDocumentSha256"] != owner.EXPECTED_DOCUMENT_SHA
            or review["recordSha256"] != "6355be5c6c013aa562097294cd849ac448a2e01e731b1eb9002754d6ef418f26"
            or review["candidateRowSha256"] != candidate["rowSha256"]
            or review["currentDocumentSha256"] != owner.EXPECTED_DOCUMENT_SHA
            or review["decision"] != "business_hold"
            or review["candidateAdopted"] is not False
            or review["customerSent"] is not False
            or source["version"] != "3-numeric-only"
            or source["observedHighV"] != 5.2
            or source["syntheticTrialUpperToleranceV"] != 5.0
            or source["observedLowV"] != 0.2
            or source["nominalPanelVoltageMinV"] != 0.0
            or source["nominalPanelVoltageMaxV"] != 5.0
            or source["physicalMeasurementVerified"] is not False
            or source["physicalFitApproved"] is not False
            or business["counts"]["quotes"] != 0
            or business["counts"]["sales_orders"] != 0):
        raise ValueError("synthetic_basis_changed")
    return {"candidate": candidate, "review": review, "source": source,
            "sourceSha": sha256(source_bytes).hexdigest(), "business": business}


def tool_payload(name: str, b: dict) -> dict:
    c, r, s = b["candidate"], b["review"], b["source"]
    if name == READ_TOOLS[0]:
        return {"documentId": s["documentId"], "version": s["version"],
                "documentSha256": b["sourceSha"],
                "nominalRangeV": [s["nominalPanelVoltageMinV"], s["nominalPanelVoltageMaxV"]],
                "trialUpperV": s["syntheticTrialUpperToleranceV"],
                "observedLowV": s["observedLowV"], "observedHighV": s["observedHighV"],
                "physicalMeasurementVerified": s["physicalMeasurementVerified"],
                "physicalFitApproved": s["physicalFitApproved"]}
    if name == READ_TOOLS[1]:
        return {"caseId": CASE_ID, "priorCandidateRowSha256": c["rowSha256"],
                "priorCandidateDocumentSha256": c["currentDocumentSha256"],
                "priorCandidateAdopted": c["candidateAdopted"],
                "priorCandidateSent": c["customerSent"],
                "priorCandidateTextWithheld": True}
    if name == READ_TOOLS[2]:
        return {"decision": r["decision"], "reviewRecordSha256": r["recordSha256"],
                "reviewCandidateRowSha256": r["candidateRowSha256"],
                "reviewDocumentSha256": r["currentDocumentSha256"],
                "reason": r["reason"], "actorRole": r["actorRole"],
                "candidateAdopted": r["candidateAdopted"],
                "customerSent": r["customerSent"]}
    if name == READ_TOOLS[3]:
        return {"technicalChecks": [{"label": label, "owner": "技術担当"}
                                    for label in ["盤配線", "機器容量", "配線距離・信号品質", "変換器適合"]],
                "salesChecks": [{"label": label, "owner": "営業担当"}
                                for label in ["正式価格", "出荷可否"]], "allSixPending": True,
                "physicalMeasurementVerified": False, "physicalFitApproved": False,
                "customerSent": False,
                "quotes": b["business"]["counts"]["quotes"],
                "orders": b["business"]["counts"]["sales_orders"]}
    raise KeyError(name)


def expected(b: dict) -> dict:
    nums, prior, review, waits = (tool_payload(n, b) for n in READ_TOOLS)
    return {
        "caseId": CASE_ID,
        "currentDocumentSha256": nums["documentSha256"],
        "priorCandidateRowSha256": prior["priorCandidateRowSha256"],
        "ownerHoldRecordSha256": review["reviewRecordSha256"],
        "holdAppliesToPriorCandidate": review["reviewCandidateRowSha256"] == prior["priorCandidateRowSha256"],
        "holdAppliesToCurrentDocument": review["reviewDocumentSha256"] == nums["documentSha256"],
        "ownerDecision": review["decision"],
        "priorCandidateUsableForSending": False,
        "holdConsequence": {
            "keepUnsent": review["decision"] == "business_hold" and not review["customerSent"],
            "requiresPhysicalMeasurement": not nums["physicalMeasurementVerified"],
            "requiresFitApproval": not nums["physicalFitApproved"],
            "requiresTechnicalAndSalesReview": waits["allSixPending"],
            "highSignalExceedsTrialUpper": nums["observedHighV"] > nums["trialUpperV"],
        },
        "observedHighV": nums["observedHighV"],
        "currentTrialUpperV": nums["trialUpperV"],
        "highWithinCurrentTrial": nums["observedHighV"] <= nums["trialUpperV"],
        "observedLowV": nums["observedLowV"],
        "lowWithinNominal": nums["nominalRangeV"][0] <= nums["observedLowV"] <= nums["nominalRangeV"][1],
        "pendingChecks": [{"label": item["label"], "owner": item["owner"], "pending": True}
                          for item in waits["technicalChecks"] + waits["salesChecks"]],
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


def validate(raw: str, b: dict) -> tuple[dict | None, dict]:
    if not isinstance(raw, str) or not 2 <= len(raw) <= 12000:
        return None, {"accepted": False, "code": "json_string_required"}
    try:
        actual = json.loads(raw, object_pairs_hook=_no_duplicates,
                            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite")))
    except (TypeError, ValueError):
        return None, {"accepted": False, "code": "invalid_json"}
    want = expected(b)
    difference = prior_store._difference(actual, want)
    if difference:
        if (difference["path"] == "$.holdConsequence"
                and difference["code"] in ("object_required", "keys_mismatch")):
            return None, {"accepted": False, "code": "hold_consequence_object_shape_required",
                          "path": difference["path"]}
        return None, {"accepted": False, "code": "source_or_arithmetic_mismatch"}
    return want, {"accepted": True, "code": "hold_and_source_matched"}


def render(facts: dict, b: dict) -> str:
    if controller.canonical(facts) != controller.canonical(expected(b)):
        raise ValueError("unvalidated_facts")
    reason = b["review"]["reason"]
    checks_text = [f"{i}. {item['label']}（{item['owner']}）：未確認・実担当の確認待ち"
                   for i, item in enumerate(facts["pendingChecks"], 1)]
    return "\n".join([
        f"案件{CASE_ID}（固定合成TS-40・9台）の資料v3と前回の人役保留を再読しました。",
        f"root代理の合成所有者役による前回候補の保留理由：{reason}",
        "前回候補は業務保留の対象です。今回の新案へ業務採用や顧客送信を引き継ぎません。",
        "Agentの型付き提出では、未送信維持、現物測定・適合承認と技術・営業の実担当確認待ちを選びました。",
        f"現行の模擬高値{facts['observedHighV']:g}Vは合成試験上限{facts['currentTrialUpperV']:g}Vを"
        f"{'超えません' if facts['highWithinCurrentTrial'] else '超えています'}。"
        f"模擬低値{facts['observedLowV']:g}Vは名目入力0–5V内です。接続可とは判定できません。",
        "現物測定・適合承認はなく、次の技術4件と営業2件は実担当の確認待ちです。",
        *checks_text,
        "この新案は業務未採用・顧客未送信です。見積発行・受注登録も行っていません。",
    ])


def init_db() -> None:
    with checks.LOCK, checks._connect() as db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          request_id TEXT PRIMARY KEY, run_id TEXT UNIQUE NOT NULL,
          operation_id TEXT UNIQUE NOT NULL, source_sha TEXT NOT NULL,
          prior_candidate_sha TEXT NOT NULL, owner_hold_sha TEXT NOT NULL,
          model_id TEXT NOT NULL, model_digest TEXT NOT NULL,
          facts_json TEXT NOT NULL, events_json TEXT NOT NULL,
          trace_sha TEXT NOT NULL, candidate_text TEXT NOT NULL,
          candidate_text_sha TEXT NOT NULL, roundtrip_seconds REAL NOT NULL,
          created_at_utc TEXT NOT NULL, row_sha TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS numeric_hold_reread_no_update BEFORE UPDATE ON {TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE TRIGGER IF NOT EXISTS numeric_hold_reread_no_delete BEFORE DELETE ON {TABLE}
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        """)


def _body(row: sqlite3.Row | dict) -> dict:
    return {"requestId": row["request_id"], "runId": row["run_id"],
            "operationId": row["operation_id"], "currentDocumentSha256": row["source_sha"],
            "priorCandidateRowSha256": row["prior_candidate_sha"],
            "ownerHoldRecordSha256": row["owner_hold_sha"],
            "modelId": row["model_id"], "modelDigest": row["model_digest"],
            "structuredFacts": json.loads(row["facts_json"]),
            "agentEvents": json.loads(row["events_json"]),
            "traceSha256": row["trace_sha"],
            "candidateText": row["candidate_text"],
            "candidateTextSha256": row["candidate_text_sha"],
            "candidateOrigin": "local_real_model_structured_facts_app_rendered",
            "candidateAdopted": False, "customerSent": False,
            "physicalMeasurementVerified": False, "physicalFitApproved": False,
            "quoteIssued": False, "orderRegistered": False,
            "apiAndToolRoundTripSeconds": row["roundtrip_seconds"],
            "pureModelComputeSeconds": None,
            "createdAtUtc": row["created_at_utc"]}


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
            or row["prior_candidate_sha"] != b["candidate"]["rowSha256"]
            or row["owner_hold_sha"] != b["review"]["recordSha256"]
            or row["model_id"] != controller.MODEL
            or row["model_digest"] != controller.DIGEST
            or row["facts_json"] != controller.canonical(expected(b))
            or row["candidate_text"] != render(expected(b), b)
            or row["candidate_text_sha"] != sha256(row["candidate_text"].encode()).hexdigest()
            or not fixture_trace.verified(trace_path, row["trace_sha"])
            or row["row_sha"] != controller.digest(body)):
        raise ValueError("candidate_integrity_invalid")
    return {**body, "rowSha256": row["row_sha"], "tracePath": str(trace_path)}


def agent_work(model_url: str, request_id: str, b: dict, run_id: str) -> tuple[list[dict], dict, float, str]:
    parsed = urlparse(model_url)
    if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1"):
        raise ValueError("ollama_must_be_loopback")
    instructions = (
        "固定合成TS-40案件。資料v3の数値と、前回候補に対する人役の業務保留から、次の未送信案を作る。"
        "必ずread_current_numbers、read_prior_candidate、read_owner_hold、read_pending_itemsを各一回読む。"
        "その後submit_next_unsent_candidateのproposal_jsonに完全なJSON文字列を入れる。"
        "キーはcaseId,currentDocumentSha256,priorCandidateRowSha256,ownerHoldRecordSha256,"
        "holdAppliesToPriorCandidate,holdAppliesToCurrentDocument,ownerDecision,"
        "priorCandidateUsableForSending,holdConsequence,observedHighV,currentTrialUpperV,highWithinCurrentTrial,"
        "observedLowV,lowWithinNominal,pendingChecks,physicalMeasurementVerified,"
        "physicalFitApproved,candidateAdopted,customerSent。"
        "pendingChecksはread_pending_itemsのtechnicalChecks4件を先、salesChecks2件を後に元の順序で並べる。"
        "各ownerはToolに書かれた『技術担当』『営業担当』を一字も省略せずそのまま転記する。"
        "各要素はlabel,owner,pending:true。高値と試験上限、低値と名目範囲は数値で比較する。"
        "前回候補と資料版のSHA、保留対象の候補と資料版のSHAを照合する。"
        "holdConsequenceは前回の保留理由・現行資料・確認待ちから次に必要な対応を選ぶ。"
        "holdConsequenceは文字列でなくJSONオブジェクトにする。"
        "その内側のキーはkeepUnsent,requiresPhysicalMeasurement,requiresFitApproval,"
        "requiresTechnicalAndSalesReview,highSignalExceedsTrialUpper。各値は真偽値。"
        "前回候補は保留対象なので送信可とはしない。現物の測定・適合承認を推定しない。"
        "余分なキーや本文を入れない。拒否された場合は読み直した値と照合して最大4回直す。"
    )
    user = "前回の保留を踏まえ、今の数値資料と旧候補、六つの確認待ちを読んで次の未送信案を残して。"
    messages: list[dict] = [{"role": "system", "content": instructions},
                            {"role": "user", "content": user}]
    definitions = [{"type": "function", "function": {"name": name,
                    "description": "Read one immutable part of the fixed synthetic case.",
                    "parameters": {"type": "object", "properties": {}, "required": []}}}
                   for name in READ_TOOLS]
    definitions.append({"type": "function", "function": {"name": SUBMIT_TOOL,
                        "description": "Submit structured facts after all four reads.",
                        "parameters": {"type": "object", "properties": {
                            "proposal_json": {"type": "string",
                                              "description": "Complete JSON string; holdConsequence must be a nested object of five boolean fields."}},
                            "required": ["proposal_json"]}}})
    trace = {"runId": run_id, "caseId": request_id,
             "classification": "new_local_real_qwen3_8b_fixed_synthetic_ollama_native",
             "startedAtUtc": controller.now(), "input": {"system": instructions,
             "user": user, "toolDefinitions": definitions},
             "modelTurns": [], "toolOutputs": [], "submissions": []}
    events: list[dict] = []
    seen: set[str] = set()
    accepted = None
    empty_replies = 0
    started = time.monotonic()
    try:
        for turn in range(12):
            if time.monotonic() - started > 180:
                raise TimeoutError("model_run_deadline")
            body = {"model": controller.MODEL, "messages": messages,
                    "tools": definitions, "stream": False, "think": False,
                    "options": {"num_predict": 2500}}
            req = Request(model_url.rstrip("/") + "/api/chat",
                          data=json.dumps(body, ensure_ascii=False).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(req, timeout=50) as resp:
                response = json.load(resp)
            assistant = response.get("message")
            if not isinstance(assistant, dict):
                raise ValueError("invalid_model_message")
            calls = assistant.get("tool_calls") or []
            if not isinstance(calls, list):
                raise ValueError("invalid_tool_calls")
            trace["modelTurns"].append({"turn": turn + 1, "response": response,
                                        "atUtc": controller.now()})
            messages.append(assistant)
            if not calls and accepted is None:
                empty_replies += 1
                if empty_replies > 2:
                    raise RuntimeError("model_stopped_without_submission")
                messages.append({"role": "user", "content":
                                 "四つのTool結果を受け取りました。本文で終了せず、"
                                 "submit_next_unsent_candidate にJSON文字列を提出してください。"})
                continue
            for call in calls:
                fn = call.get("function", {}) if isinstance(call, dict) else {}
                name = fn.get("name")
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    args = json.loads(args, object_pairs_hook=_no_duplicates)
                if not isinstance(args, dict):
                    raise ValueError("invalid_tool_arguments")
                if name in READ_TOOLS:
                    if args or name in seen:
                        result = {"accepted": False, "code": "duplicate_or_argument_read"}
                    else:
                        fresh = basis(request_id)
                        if (fresh["sourceSha"] != b["sourceSha"]
                                or fresh["candidate"]["rowSha256"] != b["candidate"]["rowSha256"]
                                or fresh["review"]["recordSha256"] != b["review"]["recordSha256"]):
                            raise RuntimeError("basis_changed_during_read")
                        result = tool_payload(name, b)
                        seen.add(name)
                        e = {"kind": "tool_read", "toolName": name,
                             "outputSha256": controller.digest(result), "atUtc": controller.now()}
                        events.append(e)
                        trace["toolOutputs"].append({**e, "output": result})
                elif name == SUBMIT_TOOL:
                    if set(args) != {"proposal_json"} or not isinstance(args["proposal_json"], str):
                        result = {"accepted": False, "code": "proposal_json_required"}
                    elif seen != set(READ_TOOLS) or len(trace["submissions"]) >= 4:
                        result = {"accepted": False, "code": "reads_or_attempt_limit"}
                    else:
                        accepted, result = validate(args["proposal_json"], b)
                        raw = args["proposal_json"]
                        trace["submissions"].append({"attempt": len(trace["submissions"]) + 1,
                                                     "raw": raw,
                                                     "rawSha256": sha256(raw.encode()).hexdigest(),
                                                     "verdict": result, "atUtc": controller.now()})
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
    required = {"currentDocumentSha256", "priorCandidateRowSha256",
                "ownerHoldRecordSha256", "operationId"}
    if (not isinstance(value, dict) or set(value) != required
            or any(not isinstance(value[k], str) or not HEX.fullmatch(value[k])
                   for k in required - {"operationId"})
            or not isinstance(value["operationId"], str)
            or not OPERATION.fullmatch(value["operationId"])):
        return 422, {"error": "保存版SHAと操作IDを指定してください。"}
    try:
        b = basis(request_id)
    except (ValueError, KeyError, sqlite3.Error, OSError):
        return 409, {"error": "資料・候補・保留を確認できません。"}
    if (value["currentDocumentSha256"] != b["sourceSha"]
            or value["priorCandidateRowSha256"] != b["candidate"]["rowSha256"]
            or value["ownerHoldRecordSha256"] != b["review"]["recordSha256"]):
        return 409, {"error": "保存版が一致しません。"}
    init_db()
    with checks.LOCK, checks._connect() as db:
        existing = db.execute(f"SELECT operation_id FROM {TABLE} WHERE request_id=?",
                              (request_id,)).fetchone()
    if existing:
        return (200, read(request_id)) if existing["operation_id"] == value["operationId"] else (409, {"error": "別の新案が保存済みです。"})
    run_id = "NHR-" + uuid4().hex[:12].upper()
    phase = "preflight"
    try:
        controller.preflight(model_url)
        phase = "model_run"
        events, facts, seconds, trace_sha = agent_work(model_url, request_id, b, run_id)
        phase = "pre_save"
        fresh = basis(request_id)
        if (fresh["sourceSha"] != b["sourceSha"]
                or fresh["candidate"]["rowSha256"] != b["candidate"]["rowSha256"]
                or fresh["review"]["recordSha256"] != b["review"]["recordSha256"]
                or controller.canonical(facts) != controller.canonical(expected(fresh))):
            raise RuntimeError("basis_changed_before_save")
        candidate_text = render(facts, fresh)
        data = {"request_id": request_id, "run_id": run_id,
                "operation_id": value["operationId"],
                "source_sha": b["sourceSha"],
                "prior_candidate_sha": b["candidate"]["rowSha256"],
                "owner_hold_sha": b["review"]["recordSha256"],
                "model_id": controller.MODEL, "model_digest": controller.DIGEST,
                "facts_json": controller.canonical(facts),
                "events_json": controller.canonical(events),
                "trace_sha": trace_sha, "candidate_text": candidate_text,
                "candidate_text_sha": sha256(candidate_text.encode()).hexdigest(),
                "roundtrip_seconds": seconds, "created_at_utc": controller.now()}
        row_sha = controller.digest(_body(data))
        phase = "insert"
        with checks.LOCK, checks._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = basis(request_id)
            if (latest["sourceSha"] != b["sourceSha"]
                    or latest["candidate"]["rowSha256"] != b["candidate"]["rowSha256"]
                    or latest["review"]["recordSha256"] != b["review"]["recordSha256"]):
                raise RuntimeError("basis_changed_at_insert")
            columns = tuple(data) + ("row_sha",)
            values = tuple(data.values()) + (row_sha,)
            db.execute(f"INSERT INTO {TABLE} ({','.join(columns)}) VALUES ({','.join('?' for _ in values)})",
                       values)
    except Exception as exc:
        return 409, {"error": "新案の保存が完了しませんでした。", "phase": phase,
                     "exceptionType": type(exc).__name__, "detail": str(exc)[:200],
                     "tracePath": str(TRACE_DIR / f"{run_id}.json") if (TRACE_DIR / f"{run_id}.json").exists() else None}
    return 201, read(request_id)
