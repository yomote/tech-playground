"""Focused fixed-synthetic checks for a crash between model start and result.

These tests never contact a model. One test inserts a verified synthetic test
decision to exercise the saved-before-attempt-terminal reconciliation path.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bootstrap


class CrashRecoveryTests(unittest.TestCase):
    def run_in_fresh_instance(self, code: str) -> None:
        with tempfile.TemporaryDirectory(prefix="rq03-recovery-test-") as temporary:
            instance = Path(temporary) / "instance"
            bootstrap.create(instance)
            env = os.environ.copy()
            env["RQ03_INTERACTIVE_ENABLE_REAL_MODEL"] = "1"
            env["PYTHONPATH"] = os.pathsep.join((str(instance), str(instance / "service")))
            result = subprocess.run(
                [sys.executable, "-c", textwrap.dedent(code)],
                cwd=instance, env=env, text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_started_only_is_closed_before_new_operation(self) -> None:
        self.run_in_fresh_instance("""
            import sqlite3, subprocess, sys
            from uuid import uuid4
            import interactive as i

            i.init_flow(); i.third.init_db()
            assert i.fixed_request({'requestText': i.REQUEST, 'operationId': str(uuid4())})[0] == 201
            assert i.human({'confirmSynthetic': True, 'operationId': str(uuid4())})[0] == 201
            old_op, new_op = str(uuid4()), str(uuid4())
            evidence_sha = i.third.read_evidence()['rowSha256']
            i.record_attempt(old_op, 'new_local_real_model_started', 202, {'phase': 'started'})

            holder = subprocess.Popen(
                [sys.executable, '-c', "import interactive as i, sys; fd=i.acquire_model_run_lock(); print('locked', flush=True); sys.stdin.read()"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                assert holder.stdout.readline().strip() == 'locked'
                assert i.state()['realRunState'] == 'running'
                assert i.agent({'operationId': new_op, 'thirdEvidenceRowSha256': evidence_sha}, True)[0] == 409
                assert len(i.attempts()) == 1
            finally:
                holder.stdin.close()
                holder.wait(timeout=3)
            assert i.state()['realRunState'] == 'interrupted_restart_available'

            calls = []
            def unavailable(url, value):
                calls.append(value['operationId'])
                return 409, {'phase': 'preflight', 'exceptionType': 'URLError'}
            i.third.start = unavailable
            code, result = i.agent({'operationId': new_op, 'thirdEvidenceRowSha256': evidence_sha}, True)
            assert code == 409 and result['failureCode'] == 'model_connection'
            assert calls == [new_op]
            rows = i.attempts()
            assert [(r['operation_id'], r['kind']) for r in rows] == [
                (old_op, 'new_local_real_model_started'),
                (old_op, 'new_local_real_model_interrupted'),
                (new_op, 'new_local_real_model_started'),
                (new_op, 'new_local_real_model')]
            assert i.state()['realRunState'] == 'none'
            assert i.agent({'operationId': old_op, 'thirdEvidenceRowSha256': evidence_sha}, True)[0] == 409
            assert i.agent({'operationId': new_op, 'thirdEvidenceRowSha256': evidence_sha}, True)[0] == 409
            assert len(i.attempts()) == 4 and calls == [new_op]
            with sqlite3.connect(i.SERVICE / 'verification.sqlite3') as db:
                assert db.execute(f'SELECT COUNT(*) FROM {i.third.DECISION_TABLE}').fetchone()[0] == 0
        """)

    def test_saved_decision_is_read_back_without_reinference(self) -> None:
        self.run_in_fresh_instance("""
            import os, sqlite3
            from hashlib import sha256
            from uuid import uuid4
            import interactive as i

            i.init_flow(); i.third.init_db()
            assert i.fixed_request({'requestText': i.REQUEST, 'operationId': str(uuid4())})[0] == 201
            assert i.human({'confirmSynthetic': True, 'operationId': str(uuid4())})[0] == 201
            op = str(uuid4())
            evidence_sha = i.third.read_evidence()['rowSha256']
            i.record_attempt(op, 'new_local_real_model_started', 202, {'phase': 'started'})
            b = i.third.resume_basis()
            facts = i.third.expected(b)
            reply = i.third.render(b, facts)
            run_id = 'TER-TESTRECON01'
            trace_bytes = i.controller.canonical({'fixedTest': True}).encode()
            i.third.TRACE_DIR.mkdir(parents=True, exist_ok=True)
            (i.third.TRACE_DIR / f'{run_id}.json').write_bytes(trace_bytes)
            data = {'request_id': i.third.CASE_ID, 'run_id': run_id, 'operation_id': op,
                    'source_sha': b['sourceSha'], 'candidate_sha': b['candidate']['rowSha256'],
                    'hold_sha': b['latest']['recordSha256'], 'prior_wait_sha': b['wait']['rowSha256'],
                    'second_evidence_sha': b['secondEvidence']['rowSha256'],
                    'prior_second_decision_sha': b['priorSecondDecision']['rowSha256'],
                    'third_evidence_sha': evidence_sha, 'model_id': i.controller.MODEL,
                    'model_digest': i.controller.DIGEST, 'facts_json': i.controller.canonical(facts),
                    'events_json': i.controller.canonical([]),
                    'trace_sha': sha256(trace_bytes).hexdigest(), 'response_text': reply,
                    'response_text_sha': sha256(reply.encode()).hexdigest(),
                    'roundtrip_seconds': 1.0, 'created_at_utc': i.controller.now()}
            row_sha = i.controller.digest(i.third._decision_body(data))
            with sqlite3.connect(i.SERVICE / 'verification.sqlite3') as db:
                cols = tuple(data) + ('row_sha',)
                db.execute(f"INSERT INTO {i.third.DECISION_TABLE} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                           tuple(data.values()) + (row_sha,))
            assert i.state()['realRunState'] == 'saved_result_needs_reconciliation'
            i.third.start = lambda *_: (_ for _ in ()).throw(AssertionError('model was rerun'))
            code, result = i.agent({'operationId': op, 'thirdEvidenceRowSha256': evidence_sha}, True)
            assert code == 200 and result['rowSha256'] == row_sha and result['idempotent'] is True
            assert i.state()['realRunState'] == 'saved_result'
            assert i.agent({'operationId': op, 'thirdEvidenceRowSha256': evidence_sha}, True)[0] == 200
            assert i.agent({'operationId': str(uuid4()), 'thirdEvidenceRowSha256': evidence_sha}, True)[0] == 409
            assert [r['kind'] for r in i.attempts()] == ['new_local_real_model_started', 'new_local_real_model']
            with sqlite3.connect(i.SERVICE / 'verification.sqlite3') as db:
                assert db.execute(f'SELECT COUNT(*) FROM {i.third.DECISION_TABLE}').fetchone()[0] == 1
        """)

    def test_success_response_excludes_private_trace_path(self) -> None:
        self.run_in_fresh_instance("""
            from uuid import uuid4
            import interactive as i

            i.init_flow(); i.third.init_db()
            assert i.fixed_request({'requestText': i.REQUEST, 'operationId': str(uuid4())})[0] == 201
            assert i.human({'confirmSynthetic': True, 'operationId': str(uuid4())})[0] == 201
            evidence_sha = i.third.read_evidence()['rowSha256']
            i.third.start = lambda *_: (201, {
                'rowSha256': 'a' * 64, 'modelId': i.controller.MODEL,
                'structuredDecision': {}, 'responseText': '固定テスト', 'agentEvents': [],
                'apiAndToolRoundTripSeconds': 1.0, 'createdAtUtc': i.controller.now(),
                'tracePath': '/private/trace.json', 'token': 'must-not-leak'})
            code, result = i.agent({'operationId': str(uuid4()),
                                    'thirdEvidenceRowSha256': evidence_sha}, True)
            assert code == 201
            assert 'tracePath' not in result and 'token' not in result
            assert '/private/trace.json' not in i.canonical(i.attempts()[-1])
        """)


if __name__ == "__main__":
    unittest.main()
