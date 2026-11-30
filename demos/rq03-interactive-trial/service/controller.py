"""Loopback-only synthetic new-case quote research. No quote issuance or external service."""
from __future__ import annotations

import argparse
import asyncio
from datetime import date, datetime, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock, Thread
from urllib.request import urlopen
from uuid import UUID, uuid4

# The integrated loopback HTTP service calls these business functions. Reviewer
# authentication and operator capability checks live in integrated_app.py.

ROOT = Path(__file__).resolve().parent
DB = ROOT / "session.sqlite3"
SOURCES = ROOT / "sources.json"
MODEL = "quote-qwen3-8b-ctx16384-20261020:latest"
DIGEST = "c2c704ba16aaea172daf4ad80e77b260c82abb2dbfe225b13ffa9b454797f69f"
SOURCE_NAMES = ("product", "price", "supply", "connection", "terms")
LOCK = RLock()


class PacketIntegrityError(Exception):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: object) -> str:
    return sha256(canonical(value).encode("utf-8")).hexdigest()


def source_manifest() -> dict:
    raw = json.loads(SOURCES.read_text(encoding="utf-8"))
    docs = raw["documents"]
    if raw["scope"] != "new_isolated_synthetic_quote_trial" or set(docs) != set(SOURCE_NAMES):
        raise RuntimeError("source_manifest_invalid")
    return {name: {**docs[name], "documentSha256": digest(docs[name])} for name in SOURCE_NAMES}


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def init_db() -> None:
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS requests (
          id TEXT PRIMARY KEY, input_json TEXT NOT NULL, input_sha256 TEXT NOT NULL,
          source_manifest_sha256 TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runs (
          id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE REFERENCES requests(id),
          input_snapshot_json TEXT NOT NULL, model_id TEXT NOT NULL, model_digest TEXT NOT NULL,
          status TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT, error_code TEXT,
          model_response_text TEXT
        );
        CREATE TABLE IF NOT EXISTS events (
          sequence INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES runs(id),
          kind TEXT NOT NULL, tool_name TEXT, detail_json TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS drafts (
          request_id TEXT PRIMARY KEY REFERENCES requests(id), run_id TEXT NOT NULL UNIQUE REFERENCES runs(id),
          input_sha256 TEXT NOT NULL, source_manifest_sha256 TEXT NOT NULL,
          draft_json TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS review_requests (
          id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE REFERENCES requests(id),
          run_id TEXT NOT NULL REFERENCES runs(id), operation_id TEXT NOT NULL UNIQUE,
          input_sha256 TEXT NOT NULL, source_manifest_sha256 TEXT NOT NULL,
          draft_sha256 TEXT NOT NULL, packet_json TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS review_decisions (
          id TEXT PRIMARY KEY, review_request_id TEXT NOT NULL REFERENCES review_requests(id),
          role TEXT NOT NULL, operation_id TEXT NOT NULL UNIQUE,
          input_sha256 TEXT NOT NULL, source_manifest_sha256 TEXT NOT NULL,
          draft_sha256 TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL,
          authenticated_subject TEXT NOT NULL, authenticated_issuer TEXT NOT NULL,
          authenticated_virtual_user_id TEXT NOT NULL, created_at TEXT NOT NULL,
          UNIQUE(review_request_id,role)
        );
        CREATE TABLE IF NOT EXISTS quotes (id TEXT PRIMARY KEY, request_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sales_orders (id TEXT PRIMARY KEY, request_id TEXT NOT NULL);
        """)


def validate_input(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != {
        "quantity", "panelInput", "plannedDistanceM", "requestedShipDate"
    }:
        raise ValueError("数量・盤入力・計画距離・希望出荷日を指定してください。")
    qty, panel, distance, ship = (
        value["quantity"], value["panelInput"], value["plannedDistanceM"], value["requestedShipDate"]
    )
    if type(qty) is not int or not 1 <= qty <= 40:
        raise ValueError("合成資料の価格・供給対象は1〜40台です。")
    if panel not in ("4-20mA", "0-5V"):
        raise ValueError("盤入力は4-20mAまたは0-5Vを選んでください。")
    if type(distance) is not int or not 1 <= distance <= 30:
        raise ValueError("合成接続資料の計画距離は1〜30mです。")
    if not isinstance(ship, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", ship):
        raise ValueError("希望出荷日はYYYY-MM-DD形式で指定してください。")
    try:
        requested = date.fromisoformat(ship)
    except ValueError:
        raise ValueError("希望出荷日はYYYY-MM-DD形式で指定してください。") from None
    if not date(2026, 11, 24) <= requested <= date(2027, 3, 31):
        raise ValueError("この合成試験の希望出荷日は2026-11-24〜2027-03-31です。")
    return {"productCode": "TS-40", "customer": "新規合成顧客（試験用）",
            "quantity": qty, "panelInput": panel, "plannedDistanceM": distance,
            "requestedShipDate": requested.isoformat(),
            "requestedDateMeaning": "user_requested_not_committed"}


def record_event(run_id: str, kind: str, tool_name: str | None, detail: dict) -> None:
    with LOCK, connect() as db:
        db.execute("INSERT INTO events(run_id,kind,tool_name,detail_json,created_at) VALUES(?,?,?,?,?)",
                   (run_id, kind, tool_name, canonical(detail), now()))


def row_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def packet_lock_path(request_id: str) -> Path:
    if not re.fullmatch(r"RFQ-NEW-[A-F0-9]{12}", request_id):
        raise PacketIntegrityError("案件IDが無効です。")
    return ROOT / "private" / f"packet-lock-{request_id}.json"


def list_cases() -> dict:
    with LOCK, connect() as db:
        rows = db.execute("""SELECT r.id,r.input_json,r.status,r.created_at,
                           EXISTS(SELECT 1 FROM drafts d WHERE d.request_id=r.id) AS has_draft,
                           EXISTS(SELECT 1 FROM review_requests h WHERE h.request_id=r.id) AS has_handoff
                           FROM requests r ORDER BY r.created_at DESC,r.id DESC""").fetchall()
        counts = {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                  for name in ("requests", "runs", "drafts", "review_requests", "review_decisions", "quotes", "sales_orders")}
    return {"cases": [{"id": r["id"], "input": json.loads(r["input_json"]),
                       "status": r["status"], "created_at": r["created_at"],
                       "hasDraft": bool(r["has_draft"]), "hasHandoff": bool(r["has_handoff"])}
                      for r in rows], "counts": counts}


def status(request_id: str) -> dict:
    with LOCK, connect() as db:
        request = row_dict(db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone())
        if request is None:
            raise KeyError("case_not_found")
        run = row_dict(db.execute("SELECT * FROM runs WHERE request_id=?", (request_id,)).fetchone())
        draft = row_dict(db.execute("SELECT * FROM drafts WHERE request_id=?", (request_id,)).fetchone())
        handoff = row_dict(db.execute("SELECT * FROM review_requests WHERE request_id=?", (request_id,)).fetchone())
        decisions = [dict(row) for row in db.execute("""SELECT d.* FROM review_decisions d
            JOIN review_requests h ON h.id=d.review_request_id
            WHERE h.request_id=? ORDER BY d.created_at""", (request_id,))]
        events = [dict(r) for r in db.execute("""SELECT e.* FROM events e JOIN runs u ON u.id=e.run_id
            WHERE u.request_id=? ORDER BY e.sequence""", (request_id,))]
        counts = {
            "requests": 1,
            "runs": db.execute("SELECT count(*) FROM runs WHERE request_id=?", (request_id,)).fetchone()[0],
            "drafts": db.execute("SELECT count(*) FROM drafts WHERE request_id=?", (request_id,)).fetchone()[0],
            "review_requests": db.execute("SELECT count(*) FROM review_requests WHERE request_id=?", (request_id,)).fetchone()[0],
            "review_decisions": len(decisions),
            "quotes": db.execute("SELECT count(*) FROM quotes WHERE request_id=?", (request_id,)).fetchone()[0],
            "sales_orders": db.execute("SELECT count(*) FROM sales_orders WHERE request_id=?", (request_id,)).fetchone()[0],
        }
    if request:
        request["input"] = json.loads(request.pop("input_json"))
    if run:
        run["inputSnapshot"] = json.loads(run.pop("input_snapshot_json"))
        run["modelResponseText"] = run.pop("model_response_text")
    if draft:
        draft["value"] = json.loads(draft.pop("draft_json"))
        draft["draftSha256"] = digest(draft["value"])
    if handoff:
        handoff["packet"] = json.loads(handoff.pop("packet_json"))
        packet_lock = json.loads(packet_lock_path(request_id).read_text(encoding="utf-8"))
        if (packet_lock.get("reviewRequestId") != handoff["id"]
                or packet_lock.get("packetSha256") != digest(handoff["packet"])):
            raise PacketIntegrityError("確認依頼の本文が固定版と一致しません。")
    for event in events:
        event["detail"] = json.loads(event.pop("detail_json"))
    case = request["input"]
    docs = source_manifest()
    source_sha = digest(docs)
    if digest(case) != request["input_sha256"] or request["source_manifest_sha256"] != source_sha:
        raise PacketIntegrityError("案件入力と資料の版が一致しません。")
    if run:
        snapshot = run["inputSnapshot"]
        if (run["request_id"] != request_id or snapshot.get("requestId") != request_id
                or snapshot.get("input") != case
                or snapshot.get("inputSha256") != request["input_sha256"]
                or snapshot.get("sourceManifestSha256") != source_sha):
            raise PacketIntegrityError("実行記録が案件と一致しません。")
    if draft:
        if not run or run["status"] != "completed" or draft["request_id"] != request_id or \
                draft["run_id"] != run["id"] or draft["input_sha256"] != request["input_sha256"] or \
                draft["source_manifest_sha256"] != source_sha:
            raise PacketIntegrityError("保存案が案件の実行記録と一致しません。")
        findings = {"quantity": case["quantity"], "unit_price_jpy": docs["price"]["unitPriceJpy"],
                    "reference_ship_date": docs["supply"]["referenceShipDate"],
                    "connection_plan": ("direct_4_20ma" if case["panelInput"] == "4-20mA"
                                        else "converter_0_5v")}
        try:
            expected_draft = build_draft(case, docs, findings)
        except (ValueError, KeyError, TypeError):
            raise PacketIntegrityError("保存案を案件と資料から照合できません。") from None
        if draft["value"] != expected_draft:
            raise PacketIntegrityError("保存案が案件と資料に一致しません。")
    if handoff:
        if not draft or handoff["request_id"] != request_id or \
                handoff["run_id"] != run["id"] or \
                handoff["input_sha256"] != request["input_sha256"] or \
                handoff["source_manifest_sha256"] != source_sha or \
                handoff["draft_sha256"] != draft["draftSha256"]:
            raise PacketIntegrityError("確認依頼が案件と案に一致しません。")
        packet = handoff["packet"]
        expected_packet = {
            "requestId": request_id, "runId": run["id"],
            "inputSha256": request["input_sha256"], "sourceManifestSha256": source_sha,
            "draftSha256": draft["draftSha256"], "requesterNote": packet.get("requesterNote"),
            "technicalQuestion": (f"既存盤{case['panelInput']}・配線{case['plannedDistanceM']}mで、"
                                  f"{draft['value']['connectionPlan']}の現物適合と容量を確認してください。"),
            "salesQuestion": (f"{case['quantity']}台、試算{draft['value']['totalAmountJpy']}円の正式価格と、"
                              f"希望{case['requestedShipDate']}・参考{draft['value']['referenceShipDate']}に対する出荷可否を確認してください。"),
            "sourceDocuments": [{"name": name, "documentId": docs[name]["documentId"],
                                 "documentSha256": docs[name]["documentSha256"]}
                                for name in SOURCE_NAMES],
            "dispatchState": "not_sent",
            "decisionState": "awaiting_real_technical_and_sales_review",
            "quoteIssued": False, "orderRegistered": False,
        }
        if (not isinstance(packet.get("requesterNote"), str)
                or not 10 <= len(packet["requesterNote"]) <= 400
                or packet != expected_packet):
            raise PacketIntegrityError("確認依頼の固定本文が案件と案に一致しません。")
    if any(e["run_id"] != run["id"] for e in events):
        raise PacketIntegrityError("操作記録が案件の実行記録と一致しません。")
    if any((not handoff or d["review_request_id"] != handoff["id"]
            or d["input_sha256"] != request["input_sha256"]
            or d["source_manifest_sha256"] != source_sha
            or d["draft_sha256"] != draft["draftSha256"]
            or d["role"] not in TRIAL_DECISIONS
            or d["decision"] != TRIAL_DECISIONS[d["role"]]) for d in decisions):
        raise PacketIntegrityError("担当判断が案件の確認依頼に一致しません。")
    return {"scope": "isolated_local_real_model_when_started_synthetic_sources",
            "deployedBusinessApp": False, "userAuthenticated": False,
            "sources": {name: {"documentId": doc["documentId"],
                               "documentSha256": doc["documentSha256"]}
                        for name, doc in source_manifest().items()},
            "referenceShipDate": source_manifest()["supply"]["referenceShipDate"],
            "request": request, "run": run, "draft": draft,
            "reviewRequest": handoff, "reviewDecisions": decisions, "events": events,
            "counts": counts, "humanDecision": "real_reviewer_decision_not_recorded",
            "syntheticReviewState": "both_roles_recorded" if len(decisions) == 2 else
                                    "one_role_recorded" if decisions else "not_recorded",
            "handoffState": "prepared_not_sent" if handoff else "not_prepared",
            "savedAt": now()}


def reviewer_status(actor: dict, role: str, request_id: str) -> dict:
    """Return the role packet, own decision, and a successor's labelled prior history."""
    import case_succession
    state = status(request_id)
    request, run, draft, handoff = (state[key] for key in
                                    ("request", "run", "draft", "reviewRequest"))
    if not all((request, run, draft, handoff)):
        raise PacketIntegrityError("同じ案件・案・確認依頼を照合できません。")
    case, proposal, packet = request["input"], draft["value"], handoff["packet"]
    docs = source_manifest()
    source_sha = digest(docs)
    findings = {"quantity": case["quantity"], "unit_price_jpy": docs["price"]["unitPriceJpy"],
                "reference_ship_date": docs["supply"]["referenceShipDate"],
                "connection_plan": "direct_4_20ma" if case["panelInput"] == "4-20mA"
                                   else "converter_0_5v"}
    try:
        expected_proposal = build_draft(case, docs, findings)
        expected_packet = {
            "requestId": request["id"], "runId": run["id"],
            "inputSha256": request["input_sha256"], "sourceManifestSha256": source_sha,
            "draftSha256": draft["draftSha256"], "requesterNote": packet["requesterNote"],
            "technicalQuestion": (f"既存盤{case['panelInput']}・配線{case['plannedDistanceM']}mで、"
                                  f"{proposal['connectionPlan']}の現物適合と容量を確認してください。"),
            "salesQuestion": (f"{case['quantity']}台、試算{proposal['totalAmountJpy']}円の正式価格と、"
                              f"希望{case['requestedShipDate']}・参考{proposal['referenceShipDate']}に対する出荷可否を確認してください。"),
            "sourceDocuments": [{"name": name, "documentId": docs[name]["documentId"],
                                 "documentSha256": docs[name]["documentSha256"]}
                                for name in SOURCE_NAMES],
            "dispatchState": "not_sent",
            "decisionState": "awaiting_real_technical_and_sales_review",
            "quoteIssued": False, "orderRegistered": False,
        }
        snapshot = run["inputSnapshot"]
        pinned = (request["status"] == "draft_saved" and run["status"] == "completed"
                  and run["request_id"] == request["id"]
                  and draft["request_id"] == request["id"] and draft["run_id"] == run["id"]
                  and handoff["request_id"] == request["id"] and handoff["run_id"] == run["id"]
                  and digest(case) == request["input_sha256"]
                  and draft["input_sha256"] == request["input_sha256"]
                  and handoff["input_sha256"] == request["input_sha256"]
                  and source_sha == request["source_manifest_sha256"]
                  and source_sha == draft["source_manifest_sha256"]
                  and source_sha == handoff["source_manifest_sha256"]
                  and snapshot["inputSha256"] == request["input_sha256"]
                  and snapshot["sourceManifestSha256"] == source_sha
                  and proposal == expected_proposal
                  and handoff["draft_sha256"] == draft["draftSha256"]
                  and packet == expected_packet)
    except (KeyError, ValueError, TypeError):
        pinned = False
    if not pinned:
        raise PacketIntegrityError("確認依頼・案件・案・資料の版が一致しません。")
    decisions = state["reviewDecisions"]
    try:
        succession = case_succession.read(request_id) if role == "technical" else None
    except (ValueError, OSError, sqlite3.Error):
        raise PacketIntegrityError("担当引継ぎ記録を照合できません。") from None
    successor = bool(succession and
                     {key: actor.get(key) for key in case_succession.ACTOR_KEYS}
                     == succession["newActor"])
    if succession and not successor:
        raise PacketIntegrityError("この案件の技術担当は引継ぎ済みです。")
    if (len(decisions) > 2 or any(
            item["review_request_id"] != handoff["id"]
            or item["role"] not in TRIAL_DECISIONS
            or item["input_sha256"] != request["input_sha256"]
            or item["source_manifest_sha256"] != source_sha
            or item["draft_sha256"] != draft["draftSha256"]
            or item["decision"] != TRIAL_DECISIONS[item["role"]]
            or not 10 <= len(item["reason"]) <= 400
            or item["authenticated_issuer"] != actor["issuer"]
            for item in decisions)):
        raise PacketIntegrityError("担当判断の保存版が確認依頼と一致しません。")
    if not successor and any(item["role"] == role and (
            item["authenticated_subject"] != actor["subject"]
            or item["authenticated_virtual_user_id"] != actor["virtualUserId"])
           for item in decisions):
        raise PacketIntegrityError("担当判断の主体が認証主体と一致しません。")
    own = next((item for item in state["reviewDecisions"]
                if item["role"] == role and item["authenticated_subject"] == actor["subject"]), None)
    historical = next((item for item in decisions if item["role"] == "technical"), None)
    other_recorded = any(item["role"] != role for item in state["reviewDecisions"])
    return {
        "scope": "isolated_synthetic_role_live_http_saved_model_run",
        "viewer": {"role": role, "virtualUserId": actor["virtualUserId"]},
        "request": {"id": request["id"], "input": case},
        "run": {"id": run["id"], "requestId": request_id, "status": run["status"],
                "executionMode": "new_local_real_model_run_persisted",
                "sourceReads": [event["detail"]["documentId"] for event in state["events"]
                                if event["kind"] == "source_read"],
                "modelResponseText": run["modelResponseText"]},
        "draft": {"draftSha256": draft["draftSha256"], "value": proposal},
        "reviewRequest": {"id": handoff["id"], "requestId": request_id,
                          "sourceManifestSha256": source_sha,
                          "dispatchState": packet["dispatchState"],
                          "question": packet["technicalQuestion"] if role == "technical"
                                      else packet["salesQuestion"]},
        "myDecision": ({"id": own["id"], "decision": own["decision"],
                        "reason": own["reason"], "createdAt": own["created_at"]} if own else None),
        "historicalDecision": ({"id": historical["id"],
                                "decision": historical["decision"],
                                "reason": historical["reason"],
                                "createdAt": historical["created_at"],
                                "recordedByPriorActor": True} if successor and historical else None),
        "caseSuccession": ({"handoverId": succession["id"],
                            "recordSha256": succession["recordSha256"],
                            "currentActor": succession["newActor"]} if successor else None),
        "otherRoleRecorded": other_recorded,
        "counts": {"quotes": state["counts"]["quotes"],
                   "salesOrders": state["counts"]["sales_orders"]},
        "realReviewerDecision": False,
    }


def prepare_handoff(value: dict, request_id: str) -> tuple[int, dict]:
    """Freeze an owner-prepared review packet. This does not dispatch or approve it."""
    required = {"requestId", "runId", "draftSha256", "operationId", "note"}
    if set(value) != required or not all(isinstance(value[key], str) for key in required):
        return 422, {"error": "案件・run・案SHA・操作ID・確認メモを指定してください。"}
    if value["requestId"] != request_id:
        return 409, {"error": "操作対象の案件が本文と一致しません。"}
    run_id, draft_sha, operation_id = value["runId"], value["draftSha256"], value["operationId"]
    note = value["note"].strip()
    if not 10 <= len(note) <= 400:
        return 422, {"error": "確認メモを10〜400文字で指定してください。"}
    try:
        UUID(operation_id)
    except ValueError:
        return 422, {"error": "操作IDはUUIDで指定してください。"}
    with LOCK, connect() as db:
        db.execute("BEGIN IMMEDIATE")
        request = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        run = db.execute("SELECT * FROM runs WHERE id=? AND request_id=?", (run_id, request_id)).fetchone()
        draft = db.execute("SELECT * FROM drafts WHERE request_id=? AND run_id=?", (request_id, run_id)).fetchone()
        if (not request or not run or not draft or run["status"] != "completed"
                or request["status"] != "draft_saved"
                or json.loads(draft["draft_json"]).get("state") != "unapproved_draft"):
            return 409, {"error": "完了した同一案件のAgent案が必要です。"}
        current_source_sha = digest(source_manifest())
        current_draft_sha = digest(json.loads(draft["draft_json"]))
        if (draft_sha != current_draft_sha or request["input_sha256"] != draft["input_sha256"]
                or request["source_manifest_sha256"] != draft["source_manifest_sha256"]
                or request["source_manifest_sha256"] != current_source_sha
                or json.loads(run["input_snapshot_json"])["inputSha256"] != request["input_sha256"]
                or json.loads(run["input_snapshot_json"])["sourceManifestSha256"] != current_source_sha):
            return 409, {"error": "案・入力・資料の版が一致しません。再確認してください。"}
        existing = db.execute("SELECT * FROM review_requests WHERE request_id=?", (request_id,)).fetchone()
        if existing:
            if (existing["operation_id"] == operation_id and existing["run_id"] == run_id
                    and existing["draft_sha256"] == draft_sha
                    and json.loads(existing["packet_json"])["requesterNote"] == note):
                return 200, {"reviewRequestId": existing["id"], "state": "prepared_not_sent", "idempotent": True}
            return 409, {"error": "確認依頼は保存済みです。変更する場合は新しい試行が必要です。"}
        case = json.loads(request["input_json"])
        proposal = json.loads(draft["draft_json"])
        docs = source_manifest()
        connection = "direct_4_20ma" if case["panelInput"] == "4-20mA" else "converter_0_5v"
        findings = {"quantity": case["quantity"],
                    "unit_price_jpy": docs["price"]["unitPriceJpy"],
                    "reference_ship_date": docs["supply"]["referenceShipDate"],
                    "connection_plan": connection}
        try:
            expected_draft = build_draft(case, docs, findings)
        except (ValueError, KeyError, TypeError):
            return 409, {"error": "保存案件と資料から案を再構成できません。"}
        if digest(case) != request["input_sha256"] or proposal != expected_draft:
            return 409, {"error": "保存案が案件・資料と一致しません。再確認してください。"}
        packet = {
            "requestId": request_id, "runId": run_id,
            "inputSha256": request["input_sha256"],
            "sourceManifestSha256": current_source_sha, "draftSha256": draft_sha,
            "requesterNote": note,
            "technicalQuestion": (
                f"既存盤{case['panelInput']}・配線{case['plannedDistanceM']}mで、"
                f"{proposal['connectionPlan']}の現物適合と容量を確認してください。"
            ),
            "salesQuestion": (
                f"{case['quantity']}台、試算{proposal['totalAmountJpy']}円の正式価格と、"
                f"希望{case['requestedShipDate']}・参考{proposal['referenceShipDate']}に対する出荷可否を確認してください。"
            ),
            "sourceDocuments": [{"name": name, "documentId": docs[name]["documentId"],
                                 "documentSha256": docs[name]["documentSha256"]}
                                for name in SOURCE_NAMES],
            "dispatchState": "not_sent", "decisionState": "awaiting_real_technical_and_sales_review",
            "quoteIssued": False, "orderRegistered": False,
        }
        handoff_id = "HND-" + uuid4().hex[:12].upper()
        db.execute("INSERT INTO review_requests VALUES(?,?,?,?,?,?,?,?,?)",
                   (handoff_id, request_id, run_id, operation_id,
                    request["input_sha256"], current_source_sha, draft_sha, canonical(packet), now()))
        db.execute("INSERT INTO events(run_id,kind,tool_name,detail_json,created_at) VALUES(?,?,?,?,?)",
                   (run_id, "human_handoff_prepared", None,
                    canonical({"actor": "operator_not_verified", "reviewRequestId": handoff_id,
                               "draftSha256": draft_sha, "dispatchState": "not_sent",
                               "decisionState": "awaiting_real_technical_and_sales_review"}), now()))
    return 201, {"reviewRequestId": handoff_id, "state": "prepared_not_sent", "idempotent": False}


TRIAL_DECISIONS = {
    "technical": "needs_physical_connection_check",
    "sales": "pending_formal_price_and_ship_date",
}


def record_synthetic_review(value: dict, role: str, actor: dict,
                            fixed_handoff: dict, request_id: str) -> tuple[int, dict]:
    """Record a synthetic role's hold on the saved packet; never issue or send."""
    if role not in TRIAL_DECISIONS:
        return 404, {"error": "担当役の経路がありません。"}
    required = {"reviewRequestId", "draftSha256", "sourceManifestSha256",
                "operationId", "decision", "reason"}
    if (set(value) != required or not all(isinstance(value[k], str) for k in required)
            or value["reviewRequestId"] != fixed_handoff["reviewRequestId"]):
        return 422, {"error": "確認依頼・案版・資料版・操作ID・理由を指定してください。"}
    handoff_id = value["reviewRequestId"]
    try:
        UUID(value["operationId"])
    except ValueError:
        return 422, {"error": "操作IDはUUIDで指定してください。"}
    reason = value["reason"].strip()
    if (value["decision"] != TRIAL_DECISIONS[role] or not 10 <= len(reason) <= 400):
        return 422, {"error": "この合成担当役の保留理由を10〜400文字で指定してください。"}
    with LOCK, connect() as db:
        db.execute("BEGIN IMMEDIATE")
        handoff = db.execute("SELECT * FROM review_requests WHERE id=?", (handoff_id,)).fetchone()
        if not handoff or handoff["request_id"] != request_id:
            return 409, {"error": "確認依頼がありません。"}
        request = db.execute("SELECT * FROM requests WHERE id=?", (handoff["request_id"],)).fetchone()
        run = db.execute("SELECT * FROM runs WHERE id=? AND request_id=?",
                         (handoff["run_id"], handoff["request_id"])).fetchone()
        draft = db.execute("SELECT * FROM drafts WHERE request_id=? AND run_id=?",
                           (handoff["request_id"], handoff["run_id"])).fetchone()
        if (not request or not run or not draft or run["status"] != "completed"
                or request["status"] != "draft_saved"):
            return 409, {"error": "同一案件の完了runと案が必要です。"}
        case = json.loads(request["input_json"])
        proposal = json.loads(draft["draft_json"])
        packet = json.loads(handoff["packet_json"])
        try:
            packet_lock = json.loads(packet_lock_path(request_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 409, {"error": "固定した確認依頼を照合できません。"}
        if (packet_lock.get("reviewRequestId") != handoff_id or
                packet_lock.get("packetSha256") != digest(packet)):
            return 409, {"error": "確認依頼の本文が固定版と一致しません。"}
        docs = source_manifest()
        source_sha = digest(docs)
        draft_sha = digest(proposal)
        findings = {"quantity": case["quantity"], "unit_price_jpy": docs["price"]["unitPriceJpy"],
                    "reference_ship_date": docs["supply"]["referenceShipDate"],
                    "connection_plan": ("direct_4_20ma" if case["panelInput"] == "4-20mA"
                                        else "converter_0_5v")}
        try:
            expected_proposal = build_draft(case, docs, findings)
        except (KeyError, ValueError, TypeError):
            return 409, {"error": "案件・資料から案を再構成できません。"}
        expected_packet = {
            "requestId": request["id"], "runId": run["id"],
            "inputSha256": request["input_sha256"],
            "sourceManifestSha256": source_sha, "draftSha256": draft_sha,
            "requesterNote": packet.get("requesterNote"),
            "technicalQuestion": (f"既存盤{case['panelInput']}・配線{case['plannedDistanceM']}mで、"
                                  f"{proposal['connectionPlan']}の現物適合と容量を確認してください。"),
            "salesQuestion": (f"{case['quantity']}台、試算{proposal['totalAmountJpy']}円の正式価格と、"
                              f"希望{case['requestedShipDate']}・参考{proposal['referenceShipDate']}に対する出荷可否を確認してください。"),
            "sourceDocuments": [{"name": name, "documentId": docs[name]["documentId"],
                                 "documentSha256": docs[name]["documentSha256"]}
                                for name in SOURCE_NAMES],
            "dispatchState": "not_sent",
            "decisionState": "awaiting_real_technical_and_sales_review",
            "quoteIssued": False, "orderRegistered": False,
        }
        snapshot = json.loads(run["input_snapshot_json"])
        if (packet != expected_packet or proposal != expected_proposal
                or digest(case) != request["input_sha256"]
                or source_sha != request["source_manifest_sha256"]
                or draft["input_sha256"] != request["input_sha256"]
                or draft["source_manifest_sha256"] != source_sha
                or snapshot["inputSha256"] != request["input_sha256"]
                or snapshot["sourceManifestSha256"] != source_sha
                or handoff["input_sha256"] != request["input_sha256"]
                or handoff["source_manifest_sha256"] != source_sha
                or handoff["draft_sha256"] != draft_sha
                or value["draftSha256"] != draft_sha
                or value["sourceManifestSha256"] != source_sha):
            return 409, {"error": "確認依頼・案件・案・資料の版が一致しません。"}
        existing = db.execute("SELECT * FROM review_decisions WHERE review_request_id=? AND role=?",
                              (handoff_id, role)).fetchone()
        if existing:
            if (existing["operation_id"] == value["operationId"]
                    and existing["authenticated_subject"] == actor["subject"]
                    and existing["decision"] == value["decision"] and existing["reason"] == reason):
                return 200, {"reviewDecisionId": existing["id"], "state": "synthetic_hold_recorded",
                             "idempotent": True, "quoteIssued": False}
            return 409, {"error": "この担当役の判定は保存済みです。"}
        reused_operation = db.execute("SELECT 1 FROM review_decisions WHERE operation_id=?",
                                      (value["operationId"],)).fetchone()
        if reused_operation:
            return 409, {"error": "操作IDは別の担当役の判定で使用済みです。"}
        other_role_subject = db.execute(
            "SELECT 1 FROM review_decisions WHERE review_request_id=? AND role<>? AND authenticated_subject=?",
            (handoff_id, role, actor["subject"])).fetchone()
        if other_role_subject:
            return 409, {"error": "同じ認証主体は技術と営業の両判定を保存できません。"}
        decision_id = "REV-" + uuid4().hex[:12].upper()
        db.execute("INSERT INTO review_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (decision_id, handoff_id, role, value["operationId"], request["input_sha256"],
                    source_sha, draft_sha, value["decision"], reason, actor["subject"],
                    actor["issuer"], actor["virtualUserId"], now()))
        db.execute("INSERT INTO events(run_id,kind,tool_name,detail_json,created_at) VALUES(?,?,?,?,?)",
                   (run["id"], "synthetic_reviewer_hold_recorded", None,
                    canonical({"reviewDecisionId": decision_id, "reviewRequestId": handoff_id,
                               "role": role, "authenticatedSubject": actor["subject"],
                               "decision": value["decision"], "draftSha256": draft_sha,
                               "sourceManifestSha256": source_sha, "quoteIssued": False}), now()))
    return 201, {"reviewDecisionId": decision_id, "state": "synthetic_hold_recorded",
                 "idempotent": False, "quoteIssued": False}


def create(value: dict) -> tuple[int, dict]:
    try:
        case = validate_input(value)
    except ValueError as error:
        return 422, {"error": str(error)}
    docs = source_manifest()
    with LOCK, connect() as db:
        request_id = "RFQ-NEW-" + uuid4().hex[:12].upper()
        db.execute("INSERT INTO requests VALUES(?,?,?,?,?,?)",
                   (request_id, canonical(case), digest(case), digest(docs), "research_pending", now()))
    return 201, {"requestId": request_id, "input": case,
                 "inputSha256": digest(case), "sourceManifestSha256": digest(docs)}


def preflight(base_url: str) -> None:
    with urlopen(base_url.rstrip("/") + "/api/tags", timeout=4) as response:
        models = json.load(response)["models"]
    if not any(item.get("name") == MODEL and item.get("digest") == DIGEST for item in models):
        raise RuntimeError("model_digest_mismatch")


def build_draft(case: dict, docs: dict, findings: dict) -> dict:
    qty = case["quantity"]
    panel = case["panelInput"]
    connection = "direct_4_20ma" if panel == "4-20mA" else "converter_0_5v"
    expected = {"quantity": qty, "unit_price_jpy": docs["price"]["unitPriceJpy"],
                "reference_ship_date": docs["supply"]["referenceShipDate"],
                "connection_plan": connection}
    if any(findings.get(key) != value for key, value in expected.items()):
        raise ValueError("提出内容と保存案件・合成資料の値が一致しません。")
    base = qty * docs["price"]["unitPriceJpy"]
    fee = docs["connection"]["oneTimeConverterSetupFeeJpy"] if connection == "converter_0_5v" else 0
    reference = docs["supply"]["referenceShipDate"]
    target = case["requestedShipDate"]
    if target < reference:
        raise ValueError("希望出荷日が合成資料の参考出荷日より早いため、案を保存できません。")
    return {"state": "unapproved_draft", "productCode": "TS-40", "quantity": qty,
            "panelInput": panel, "plannedDistanceM": case["plannedDistanceM"],
            "connectionPlan": connection, "unitPriceJpy": docs["price"]["unitPriceJpy"],
            "baseAmountJpy": base, "converterSetupFeeJpy": fee, "totalAmountJpy": base + fee,
            "requestedShipDate": target, "referenceShipDate": reference,
            "committedShipDate": None,
            "deliveryAssessment": ("reference_after_request_needs_review" if reference > target
                                   else "reference_on_or_before_request_uncommitted"),
            "sourceDocuments": [{"name": n, "documentId": docs[n]["documentId"],
                                 "documentSha256": docs[n]["documentSha256"]} for n in SOURCE_NAMES],
            "note": "合成資料で作成した未確定案。接続の現物確認、価格・納期承認、発行・送信は未実施。"}


async def agent_work(run_id: str, snapshot: dict, base_url: str) -> tuple[dict, str]:
    from agent_framework import Agent
    from agent_framework.openai import OpenAIChatCompletionClient
    from openai import AsyncOpenAI
    docs = source_manifest()
    if digest(docs) != snapshot["sourceManifestSha256"]:
        raise RuntimeError("source_manifest_changed")
    case = snapshot["input"]
    reads: set[str] = set()
    accepted: dict | None = None

    def read(name: str) -> str:
        if digest(source_manifest()) != snapshot["sourceManifestSha256"]:
            raise RuntimeError("source_manifest_changed")
        doc = docs[name]
        reads.add(name)
        record_event(run_id, "source_read", "read_" + name,
                     {"normalizedFunctionArguments": {}, "documentId": doc["documentId"],
                      "documentSha256": doc["documentSha256"], "response": doc})
        return canonical(doc)

    def read_product() -> str:
        """Read the pinned synthetic TS-40 product specification."""
        return read("product")

    def read_price() -> str:
        """Read the pinned synthetic 1-40-unit price document."""
        return read("price")

    def read_supply() -> str:
        """Read the pinned synthetic supply reference, which does not guarantee shipment."""
        return read("supply")

    def read_connection() -> str:
        """Read pinned synthetic panel input, converter and distance conditions."""
        return read("connection")

    def read_terms() -> str:
        """Read pinned synthetic human review and quote issuance terms."""
        return read("terms")

    def submit_findings(quantity: int, unit_price_jpy: int, reference_ship_date: str,
                        connection_plan: str) -> str:
        """Submit source-backed findings for an unapproved draft; never issue a quote."""
        nonlocal accepted
        given = {"quantity": quantity, "unit_price_jpy": unit_price_jpy,
                 "reference_ship_date": reference_ship_date, "connection_plan": connection_plan}
        if accepted is not None:
            result = {"acceptedAsDraft": True, "alreadyAccepted": True}
        elif set(SOURCE_NAMES) != reads:
            result = {"acceptedAsDraft": False, "missingSources": sorted(set(SOURCE_NAMES) - reads)}
        else:
            try:
                accepted = build_draft(case, docs, given)
                result = {"acceptedAsDraft": True, "businessStateChanged": False,
                          "humanReviewRequired": True, "quoteIssued": False}
            except ValueError:
                result = {"acceptedAsDraft": False, "mismatch": "saved_input_or_source"}
        record_event(run_id, "submission_attempt", "submit_findings",
                     {"normalizedFunctionArguments": given, "result": result})
        return canonical(result)

    async_client = AsyncOpenAI(api_key="local-ollama-dummy-key",
                               base_url=base_url.rstrip("/") + "/v1", max_retries=0,
                               timeout=120, default_headers={"x-playground-run-id": run_id})
    client = OpenAIChatCompletionClient(model=MODEL, async_client=async_client,
        function_invocation_configuration={"allow_concurrent_invocation": False,
                                           "max_iterations": 12, "max_function_calls": 18,
                                           "max_duration_seconds": 570})
    agent = Agent(client=client, name="NewQuoteResearcher", id="NewQuoteResearcher",
                  instructions=(
                      "新しい合成見積案件を調べる。read_product、read_price、read_supply、"
                      "read_connection、read_termsをToolで各一回以上読み、返値を照合する。"
                      "全資料の読取後、submit_findingsへ数量、単価、参考出荷日、接続方法を提出する。"
                      "接続方法は盤入力が4-20mAならdirect_4_20ma、0-5Vならconverter_0_5v。"
                      "希望出荷日は依頼者の希望であり、参考出荷日も確約日ではない。"
                      "提出が拒否されたら不足資料または値を修正する。受理後は再提出しない。"
                      "見積発行、顧客送信、受注登録をしない。最後に未確定案と人の判断が必要な点を短く述べる。"
                  ),
                  tools=[read_product, read_price, read_supply, read_connection,
                         read_terms, submit_findings])
    record_event(run_id, "agent_started", None, {"modelId": MODEL, "modelDigest": DIGEST})
    task = "この合成案件の接続、価格、参考出荷日を調査して未確定案を提出してください。\n" + canonical(case)
    response = await asyncio.wait_for(agent.run(task), timeout=590)
    if accepted is None:
        raise RuntimeError("no_accepted_submission")
    return accepted, (response.text or "")[:6000]


def run_worker(run_id: str, snapshot: dict, base_url: str) -> None:
    try:
        draft, model_text = asyncio.run(agent_work(run_id, snapshot, base_url))
        with LOCK, connect() as db:
            row = db.execute("SELECT input_sha256,source_manifest_sha256 FROM requests WHERE id=?",
                             (snapshot["requestId"],)).fetchone()
            if not row or row["input_sha256"] != snapshot["inputSha256"] or \
                    row["source_manifest_sha256"] != snapshot["sourceManifestSha256"] or \
                    digest(source_manifest()) != snapshot["sourceManifestSha256"]:
                raise RuntimeError("input_or_source_changed")
            db.execute("INSERT INTO drafts VALUES(?,?,?,?,?,?)",
                       (snapshot["requestId"], run_id, snapshot["inputSha256"],
                        snapshot["sourceManifestSha256"], canonical(draft), now()))
            db.execute("UPDATE runs SET status='completed',ended_at=?,model_response_text=? WHERE id=?",
                       (now(), model_text, run_id))
            db.execute("UPDATE requests SET status='draft_saved' WHERE id=?", (snapshot["requestId"],))
        record_event(run_id, "draft_saved", None,
                     {"totalAmountJpy": draft["totalAmountJpy"], "state": "unapproved_draft"})
    except Exception as error:
        with LOCK, connect() as db:
            db.execute("UPDATE runs SET status='failed',ended_at=?,error_code=? WHERE id=?",
                       (now(), type(error).__name__, run_id))
            db.execute("UPDATE requests SET status='research_failed' WHERE id=?",
                       (snapshot["requestId"],))
        record_event(run_id, "agent_failed", None, {"errorCode": type(error).__name__})


def start(base_url: str, request_id: str) -> tuple[int, dict]:
    with LOCK, connect() as db:
        row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        if row is None:
            return 404, {"error": "案件がありません。"}
        if db.execute("SELECT 1 FROM runs WHERE request_id=?", (request_id,)).fetchone():
            return 409, {"error": "この案件のAgent実行は開始済みです。"}
        if json.loads(row["input_json"])["requestedShipDate"] < source_manifest()["supply"]["referenceShipDate"]:
            db.execute("UPDATE requests SET status='needs_delivery_review' WHERE id=?", (row["id"],))
            return 409, {"error": "希望出荷日が合成資料の参考出荷日より早いため、人の納期確認待ちです。案は保存しません。"}
    try:
        preflight(base_url)
    except (OSError, RuntimeError, ValueError):
        return 503, {"error": "固定モデル名とdigestを局所Ollamaで確認できません。"}
    with LOCK, connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        if row is None:
            return 404, {"error": "案件がありません。"}
        if db.execute("SELECT 1 FROM runs WHERE request_id=?", (request_id,)).fetchone():
            return 409, {"error": "この案件のAgent実行は開始済みです。"}
        if db.execute("SELECT 1 FROM runs WHERE status='running'").fetchone():
            return 409, {"error": "別案件の実モデル調査中です。完了後に再試行してください。"}
        snapshot = {"requestId": row["id"], "input": json.loads(row["input_json"]),
                    "inputSha256": row["input_sha256"],
                    "sourceManifestSha256": row["source_manifest_sha256"],
                    "sourceDocuments": {n: {"documentId": d["documentId"],
                                            "documentSha256": d["documentSha256"]}
                                        for n, d in source_manifest().items()},
                    "scope": "new_isolated_synthetic_case", "executionMode": "local_real_model"}
        if digest(source_manifest()) != row["source_manifest_sha256"]:
            return 409, {"error": "新規案件の保存後に合成資料が変更されました。"}
        run_id = "quote-run-" + uuid4().hex
        db.execute("INSERT INTO runs(id,request_id,input_snapshot_json,model_id,model_digest,status,started_at) "
                   "VALUES(?,?,?,?,?,'running',?)",
                   (run_id, row["id"], canonical(snapshot), MODEL, DIGEST, now()))
        db.execute("UPDATE requests SET status='research_running' WHERE id=?", (row["id"],))
    Thread(target=run_worker, args=(run_id, snapshot, base_url), daemon=True).start()
    return 202, {"runId": run_id, "status": "running"}
