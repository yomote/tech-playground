"""Loopback-only, fixed-case RQ-03 interaction over an isolated copied database.

This screen is a local prototype. Basic auth is a newly generated local
capability, not the owner's Tailnet identity. The existing RQ-03 guards remain
the authority for synthetic evidence and real-model decision writes.
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
SERVICE = ROOT / "service"
sys.path.insert(0, str(SERVICE))
import controller  # noqa: E402
import third_evidence_agent as third  # noqa: E402


REQUEST = third.USER_REQUEST
AUTH_FILE = ROOT / "private" / "local-ui-capability.txt"
FLOW_DB = ROOT / "interactive.sqlite3"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
MODEL_LOCK = Lock()
MODEL_RUN_LOCK_FILE = ROOT / "private" / "model-run.lock"
DB_LOCK = Lock()
ASSETS = {
    "/": (ROOT / "index.html", "text/html; charset=utf-8"),
    "/app.js": (ROOT / "app.js", "text/javascript; charset=utf-8"),
    "/style.css": (ROOT / "style.css", "text/css; charset=utf-8"),
}

PRESENTATIONS = {
    "local": {
        "eyebrow": "RQ-03 · 隔離ローカル操作デモ",
        "service": "隔離loopback HTTP/SQLite。本人限定Tailnet HTTPSは別途配線・Azure未配備",
        "nextGate": "本人限定TailnetのゲートとServeを接続し、本人端末で初見操作を確かめる。実案件化には原資料・実測・適合判断が必要です。",
        "notice": "この画面は隔離loopbackサービスを操作します。本人限定Tailnet HTTPSには別途ゲートとServeの設定が必要です。実資料・実担当判断・Azure業務配備ではありません。",
    },
    "tailnet_candidate": {
        "eyebrow": "RQ-03 · 本人限定Tailnet接続の候補",
        "service": "独立候補DBとloopback backend・ゲート。Tailnet Serveへの実接続は別途照合。Azure未配備",
        "nextGate": "本人端末で固定依頼→人役→Agent再判断→保存読戻しを初見で確かめる。実案件化には原資料・実測・適合判断が必要です。",
        "notice": "この画面は独立した固定合成候補DBを操作します。Tailnet Serveへの接続と本人IDは実HTTPSで別途確認します。実資料・実担当判断・Azure業務配備ではありません。",
    },
    "tailnet_https_verified": {
        "eyebrow": "RQ-03 · 本人用Tailnet入口（実HTTPS確認済み）",
        "service": "独立した固定合成DBと局所ゲートをTailnet Serveに接続。作業機のTailnet主体で実HTTPSを確認済み。Azure未配備",
        "nextGate": "本人端末で固定依頼→人役→Agent再判断→保存読戻しを初見で確かめる。実案件化には原資料・実測・適合判断が必要です。",
        "notice": "作業機からの実HTTPS接続を確認済みです。本人端末の初見操作と別の実Tailnet利用者の拒否は未確認。固定合成データと合成人役を使い、実資料・実担当判断・Azure業務配備ではありません。",
    },
}


def presentation() -> dict:
    name = os.environ.get("RQ03_INTERACTIVE_PRESENTATION", "local")
    if name not in PRESENTATIONS:
        raise ValueError("unsupported_interactive_presentation")
    return PRESENTATIONS[name]


def local_model_url() -> str:
    value = os.environ.get("RQ03_INTERACTIVE_MODEL_URL", "http://127.0.0.1:11434")
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("local_model_url_invalid") from exc
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}
            or port is None or not 1 <= port <= 65535 or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("local_model_url_must_be_loopback_http_origin")
    return value


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def credential() -> str:
    AUTH_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    AUTH_FILE.parent.chmod(0o700)
    if not AUTH_FILE.exists():
        value = secrets.token_urlsafe(32)
        fd = os.open(AUTH_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(value + "\n")
    details = AUTH_FILE.lstat()
    if not AUTH_FILE.is_file() or AUTH_FILE.is_symlink() or details.st_mode & 0o077:
        raise RuntimeError("local_ui_capability_permissions_invalid")
    value = AUTH_FILE.read_text(encoding="ascii").strip()
    if not 32 <= len(value) <= 128:
        raise RuntimeError("local_ui_capability_invalid")
    return value


def connection() -> sqlite3.Connection:
    db = sqlite3.connect(FLOW_DB, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def acquire_model_run_lock() -> int | None:
    """Serialize reconciliation and inference across local server processes."""
    MODEL_RUN_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(MODEL_RUN_LOCK_FILE, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    details = os.fstat(fd)
    if not stat.S_ISREG(details.st_mode) or details.st_mode & 0o077:
        os.close(fd)
        raise ValueError("model_run_lock_permissions_invalid")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def model_running() -> bool:
    if MODEL_LOCK.locked():
        return True
    fd = acquire_model_run_lock()
    if fd is None:
        return True
    os.close(fd)
    return False


def init_flow() -> None:
    with DB_LOCK, connection() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS fixed_request (
          case_id TEXT PRIMARY KEY, operation_id TEXT UNIQUE NOT NULL,
          request_text TEXT NOT NULL, request_sha TEXT NOT NULL,
          created_at_utc TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS demo_attempt (
          id INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL,
          kind TEXT NOT NULL,
          http_status INTEGER NOT NULL, result_json TEXT NOT NULL,
          created_at_utc TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS fixed_request_no_update BEFORE UPDATE ON fixed_request
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE TRIGGER IF NOT EXISTS fixed_request_no_delete BEFORE DELETE ON fixed_request
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE TRIGGER IF NOT EXISTS demo_attempt_no_update BEFORE UPDATE ON demo_attempt
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE TRIGGER IF NOT EXISTS demo_attempt_no_delete BEFORE DELETE ON demo_attempt
          BEGIN SELECT RAISE(ABORT, 'append_only'); END;
        CREATE UNIQUE INDEX IF NOT EXISTS demo_attempt_one_real_event
          ON demo_attempt(operation_id, kind)
          WHERE kind IN ('new_local_real_model_started', 'new_local_real_model',
                         'new_local_real_model_interrupted');
        """)


def request_row() -> dict | None:
    with DB_LOCK, connection() as db:
        row = db.execute("SELECT * FROM fixed_request WHERE case_id=?", (third.CASE_ID,)).fetchone()
    if not row:
        return None
    data = dict(row)
    if (data["request_text"] != REQUEST or data["request_sha"] != sha256(REQUEST.encode()).hexdigest()):
        raise ValueError("fixed_request_integrity_invalid")
    return data


def attempts() -> list[dict]:
    with DB_LOCK, connection() as db:
        rows = db.execute("SELECT * FROM demo_attempt ORDER BY rowid").fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["result"] = json.loads(item.pop("result_json"))
        result.append(item)
    return result


def pending_real_starts(history: list[dict]) -> list[dict]:
    terminal = {item["operation_id"] for item in history
                if item["kind"] in {"new_local_real_model", "new_local_real_model_interrupted"}}
    return [item for item in history
            if item["kind"] == "new_local_real_model_started"
            and item["operation_id"] not in terminal]


def record_attempt(operation_id: str, kind: str, code: int, result: dict) -> None:
    safe = {k: v for k, v in result.items() if k not in {"tracePath", "password", "token"}}
    with DB_LOCK, connection() as db:
        db.execute("INSERT INTO demo_attempt (operation_id,kind,http_status,result_json,created_at_utc) VALUES (?,?,?,?,?)",
                   (operation_id, kind, code, canonical(safe), now()))


def preconditions(b: dict, evidence_sha: str) -> dict:
    return {"documentSha256": b["sourceSha"],
            "candidateRowSha256": b["candidate"]["rowSha256"],
            "latestHoldRecordSha256": b["latest"]["recordSha256"],
            "priorWaitRowSha256": b["wait"]["rowSha256"],
            "secondEvidenceRowSha256": b["secondEvidence"]["rowSha256"],
            "priorSecondResumptionRowSha256": b["priorSecondDecision"]["rowSha256"],
            "thirdEvidenceRowSha256": evidence_sha}


def public_decision(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {"rowSha256": row["rowSha256"], "modelId": row["modelId"],
            "structuredDecision": row["structuredDecision"],
            "responseText": row["responseText"],
            "agentEvents": row["agentEvents"],
            "apiAndToolRoundTripSeconds": row["apiAndToolRoundTripSeconds"],
            "createdAtUtc": row["createdAtUtc"]}


def public_real_failure(result: dict) -> dict:
    """Return only a useful failure class; never send a model URL or trace detail."""
    phase = result.get("phase")
    exception = result.get("exceptionType")
    if phase in {"preflight", "model_run"} and exception in {"URLError", "ConnectionRefusedError"}:
        return {"failureCode": "model_connection",
                "error": "局所モデルに接続できず、判断は未保存です。依頼と人役証拠は保存済みです。接続復旧後、同じ画面で再判断してください。"}
    if phase in {"preflight", "model_run"} and exception in {"TimeoutError", "Timeout"}:
        return {"failureCode": "model_timeout",
                "error": "局所モデルが時間内に応答せず、判断は未保存です。依頼と人役証拠は保存済みです。状態を読戻してから再判断してください。"}
    if phase == "preflight" and result.get("detail") == "model_digest_mismatch":
        return {"failureCode": "model_version",
                "error": "指定した局所モデルの版が一致せず、判断は未保存です。モデルの版を確認してください。"}
    if phase in {"preflight", "model_run"}:
        return {"failureCode": "model_failure",
                "error": "局所モデルの実行に失敗し、判断は未保存です。保存状態を読戻してから再判断してください。"}
    return {"failureCode": "save_failure",
            "error": "判断の保存前照合または保存に失敗しました。保存状態を読戻して確認してください。"}


def state() -> dict:
    display = presentation()
    b = third.basis()
    evidence = third.read_evidence()
    decision = third.read_decision() if evidence else None
    a = attempts()
    pending = pending_real_starts(a)
    recovery = ("saved_result_finalizing" if decision and pending and model_running() else
                "saved_result_needs_reconciliation" if decision and pending else
                "saved_result" if decision else
                "running" if pending and model_running() else
                "interrupted_restart_available" if pending else "none")
    business_counts = b["business"]["counts"]
    latest_hold = b["latest"]
    if latest_hold["decision"] != "business_hold":
        raise ValueError("latest_hold_changed")
    return {
        "classification": {"data": "固定合成 TS-40・9台", "human": "この入口の操作者による合成人役（実担当ではない）",
                           "model": "局所実モデル または 固定/mock を画面で区別",
                           "service": display["service"]},
        "presentation": {"eyebrow": display["eyebrow"], "notice": display["notice"]},
        "caseId": third.CASE_ID, "fixedRequest": REQUEST,
        "priorSaved": {"firstAndSecondEvidence": True, "priorWait": True,
                       "priorSecondDecisionSha256": b["priorSecondDecision"]["rowSha256"],
                       "syntheticObservedHighV": b["source"]["observedHighV"],
                       "syntheticTrialUpperV": b["source"]["syntheticTrialUpperToleranceV"]},
        "request": request_row(),
        "thirdEvidence": {"rowSha256": evidence["rowSha256"],
                          "checkLabel": evidence["checkLabel"],
                          "statement": evidence["statement"],
                          "createdAtUtc": evidence["createdAtUtc"]} if evidence else None,
        "realDecision": public_decision(decision), "attempts": a,
        "realRunState": recovery,
        "realModelEnabled": os.environ.get("RQ03_INTERACTIVE_ENABLE_REAL_MODEL") == "1",
        "business": {"syntheticEvidenceInputCount": 3 if evidence else 2,
                     "syntheticUnfilledCheckCount": 3 if evidence else 4,
                     "realEmployeeCheckCount": (decision["structuredDecision"]["realEmployeeCheckCount"] if decision else 0),
                     "candidateAdopted": latest_hold["candidateAdopted"],
                     "customerSent": latest_hold["customerSent"] or (decision["customerSent"] if decision else False),
                     "quoteIssued": business_counts["quotes"] > 0,
                     "orderRegistered": business_counts["sales_orders"] > 0,
                     "observedHighV": b["source"]["observedHighV"],
                     "trialUpperV": b["source"]["syntheticTrialUpperToleranceV"],
                     "physicalMeasurementVerified": False, "physicalFitApproved": False},
        "nextGate": display["nextGate"],
    }


def fixed_request(value: dict) -> tuple[int, dict]:
    if (set(value) != {"requestText", "operationId"} or value.get("requestText") != REQUEST
            or not isinstance(value.get("operationId"), str) or not UUID.fullmatch(value["operationId"])):
        return 422, {"error": "この画面は表示された固定依頼だけを受け付けます。"}
    prior = request_row()
    if prior:
        return ((200, prior) if prior["operation_id"] == value["operationId"]
                else (409, {"error": "この合成案件の依頼は既に開始済みです。"}))
    third.basis()
    with sqlite3.connect(f"file:{SERVICE / 'verification.sqlite3'}?mode=ro", uri=True) as db:
        prior_decisions = db.execute(
            f"SELECT COUNT(*) FROM {third.DECISION_TABLE} WHERE request_id=?", (third.CASE_ID,)
        ).fetchone()[0]
    if third.read_evidence() or prior_decisions:
        return 409, {"error": "三件目の保存行が既にあります。"}
    with DB_LOCK, connection() as db:
        db.execute("INSERT INTO fixed_request VALUES (?,?,?,?,?)",
                   (third.CASE_ID, value["operationId"], REQUEST,
                    sha256(REQUEST.encode()).hexdigest(), now()))
    return 201, request_row()


def human(value: dict) -> tuple[int, dict]:
    if not request_row():
        return 409, {"error": "固定依頼を先に開始してください。"}
    if (set(value) != {"confirmSynthetic", "operationId"}
            or value.get("confirmSynthetic") is not True
            or not isinstance(value.get("operationId"), str) or not UUID.fullmatch(value["operationId"])):
        return 422, {"error": "合成人役の確認と操作IDが必要です。"}
    b = third.basis()
    payload = {"caseId": third.CASE_ID, "documentSha256": b["sourceSha"],
               "candidateRowSha256": b["candidate"]["rowSha256"],
               "latestHoldRecordSha256": b["latest"]["recordSha256"],
               "priorWaitRowSha256": b["wait"]["rowSha256"],
               "secondEvidenceRowSha256": b["secondEvidence"]["rowSha256"],
               "priorSecondResumptionRowSha256": b["priorSecondDecision"]["rowSha256"],
               "evidenceVersion": third.EVIDENCE_VERSION, "checkLabel": third.CHECK_LABEL,
               "actorRole": third.ACTOR_ROLE, "evidenceKind": "fixed_synthetic_human_check",
               "statement": third.STATEMENT, "operationId": value["operationId"]}
    return third.intake(payload)


def agent(value: dict, real: bool) -> tuple[int, dict]:
    if not request_row():
        return 409, {"error": "固定依頼を先に開始してください。"}
    evidence = third.read_evidence()
    if not evidence:
        return 409, {"error": "合成人役の三件目証拠を先に保存してください。"}
    if set(value) != {"operationId", "thirdEvidenceRowSha256"}:
        return 422, {"error": "証拠版と操作IDが必要です。"}
    op = value.get("operationId")
    sha = value.get("thirdEvidenceRowSha256")
    if not isinstance(op, str) or not UUID.fullmatch(op) or not isinstance(sha, str):
        return 422, {"error": "操作IDまたは証拠版が不正です。"}
    if sha != evidence["rowSha256"]:
        return 409, {"error": "証拠版が変わりました。再読込してください。"}
    b = third.resume_basis()
    if real:
        if os.environ.get("RQ03_INTERACTIVE_ENABLE_REAL_MODEL") != "1":
            return 403, {"error": "局所実モデルはこの起動では無効です。"}
        if not MODEL_LOCK.acquire(blocking=False):
            return 409, {"error": "局所実モデルの実行中です。"}
        lease = None
        try:
            lease = acquire_model_run_lock()
            if lease is None:
                return 409, {"error": "別プロセスで局所実モデルの実行中です。"}
            history = attempts()
            saved = third.read_decision()
            if saved:
                if saved["operationId"] != op:
                    return 409, {"error": "別の三件目再判断が保存済みです。"}
                pending = pending_real_starts(history)
                if pending:
                    if len(pending) != 1 or pending[0]["operation_id"] != op:
                        return 409, {"error": "判断行と開始操作の対応を確認できません。"}
                    record_attempt(op, "new_local_real_model", 200,
                                   {"status": 200, "rowSha256": saved["rowSha256"],
                                    "recoveredAfterInterruptedResponse": True})
                return 200, {"classification": "saved_local_real_model_readback",
                             **public_decision(saved), "idempotent": True}
            prior = next((item for item in history if item["operation_id"] == op
                          and item["kind"] in {"new_local_real_model", "new_local_real_model_interrupted"}), None)
            if prior:
                return prior["http_status"], {"classification": "saved_local_real_model_attempt",
                                              **prior["result"], "idempotent": True}
            pending = pending_real_starts(history)
            if any(item["operation_id"] == op for item in pending):
                return 409, {"error": "前回の操作は中断されました。新しい操作IDで再判断してください。"}
            for item in pending:
                record_attempt(item["operation_id"], "new_local_real_model_interrupted", 409,
                               {"status": 409, "failureCode": "process_interrupted",
                                "error": "実行中にプロセスが停止し、判断は未保存です。"})
            started_count = sum(item["kind"] == "new_local_real_model_started" for item in history)
            if started_count >= 3:
                return 429, {"error": "この隔離案件の実モデル再試行上限です。"}
            record_attempt(op, "new_local_real_model_started", 202, {"phase": "started"})
            code, result = third.start(local_model_url(), {**preconditions(b, sha), "operationId": op})
            safe = public_decision(result) if code < 400 else public_real_failure(result)
            record_attempt(op, "new_local_real_model", code, {"status": code,
                            "rowSha256": safe.get("rowSha256"),
                            "error": safe.get("error"), "failureCode": safe.get("failureCode")})
            return code, {"classification": "new_local_real_model", **safe}
        finally:
            if lease is not None:
                os.close(lease)
            MODEL_LOCK.release()
    # A fixed/mock actor follows the same Tool payload and guard contract.
    # It NEVER writes the real model's decision table.
    reads = [{"toolName": name, "result": third.tool_payload(name, b)} for name in third.READ_TOOLS]
    facts = third.expected(b)
    accepted, verdict = third.validate(facts, b)
    if accepted is None:
        return 409, {"error": "固定/mock提出を保存前照合で拒否しました。", "guard": verdict}
    result = {"classification": "fixed_mock_not_model", "toolReads": reads,
              "structuredDecision": accepted, "responseText": third.render(b, accepted),
              "thirdEvidenceRowSha256": sha, "decisionTableWrite": False,
              "guard": verdict}
    record_attempt(op, "fixed_mock_not_model", 200, result)
    return 200, result


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def handler_for(token: str):
    expected_auth = "Basic " + base64.b64encode(("local:" + token).encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "RQ03IsolatedInteractive/1"

        def log_message(self, *_args):
            return

        def send(self, code: int, body: bytes, media: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            if code == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="RQ-03 isolated local"')
            self.end_headers()
            self.wfile.write(body)

        def json(self, code: int, value: dict) -> None:
            self.send(code, canonical(value).encode(), "application/json; charset=utf-8")

        def authorized(self) -> bool:
            if not compare_digest(self.headers.get("Authorization", ""), expected_auth):
                self.json(401, {"error": "隔離ローカル操作資格が必要です。"})
                return False
            return True

        def do_GET(self) -> None:
            if not self.authorized():
                return
            path = urlsplit(self.path).path
            try:
                if path in ASSETS:
                    file, media = ASSETS[path]
                    self.send(200, file.read_bytes(), media)
                elif path == "/api/state":
                    self.json(200, state())
                else:
                    self.json(404, {"error": "対象がありません。"})
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                self.json(409, {"error": "保存状態を読めません。", "detail": str(exc)[:160]})

        def do_POST(self) -> None:
            if not self.authorized():
                return
            path = urlsplit(self.path).path
            if path not in {"/api/request", "/api/human", "/api/agent/mock", "/api/agent/real"}:
                self.json(404, {"error": "対象がありません。"})
                return
            origin = self.headers.get("Origin")
            if origin and origin != f"http://127.0.0.1:{self.server.server_address[1]}":
                self.json(403, {"error": "別の画面からの操作は受け付けません。"})
                return
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self.json(415, {"error": "JSONを指定してください。"})
                return
            try:
                size = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                size = -1
            if not 2 <= size <= 2048:
                self.json(413, {"error": "入力サイズが範囲外です。"})
                return
            try:
                value = json.loads(self.rfile.read(size).decode("utf-8"),
                                   object_pairs_hook=unique_pairs,
                                   parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite")))
                if not isinstance(value, dict):
                    raise ValueError("object_required")
                if path == "/api/request":
                    code, result = fixed_request(value)
                elif path == "/api/human":
                    code, result = human(value)
                else:
                    code, result = agent(value, real=path.endswith("/real"))
                self.json(code, result)
            except (UnicodeError, ValueError, KeyError, sqlite3.Error) as exc:
                self.json(422, {"error": "操作を受け付けられません。", "detail": str(exc)[:160]})

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    local_model_url()
    presentation()
    init_flow()
    third.init_db()
    # Verify the copied two-evidence chain once before accepting a browser.
    # The deep append-only checks cost about 45 s on this workspace; the
    # validated basis is then cached inside this one isolated process.
    third.basis()
    token = credential()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(token))
    server.daemon_threads = True
    print(canonical({"status": "listening", "host": "127.0.0.1",
                     "port": server.server_address[1],
                     "classification": ({"tailnet_candidate": "isolated_tailnet_candidate_backend_not_azure",
                                         "tailnet_https_verified": "isolated_tailnet_https_checked_not_azure"}
                                        .get(os.environ.get("RQ03_INTERACTIVE_PRESENTATION"),
                                             "isolated_local_interactive_not_deployed")),
                     "realModelEnabled": os.environ.get("RQ03_INTERACTIVE_ENABLE_REAL_MODEL") == "1"}),
          flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
