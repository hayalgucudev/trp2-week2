import json, os, shutil, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch


class _Handler(BaseHTTPRequestHandler):
    response = {"choices": [{"message": {"content": "[]"}}]}
    seen = []
    def do_POST(self):
        n = int(self.headers.get('Content-Length', '0'))
        body = self.rfile.read(n).decode('utf-8') if n else ''
        self.__class__.seen.append(body)
        data = json.dumps(self.__class__.response).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def log_message(self, fmt, *args):
        pass


def start_server(resp):
    _Handler.response = resp
    _Handler.seen = []
    srv = HTTPServer(('127.0.0.1', 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def enabled_cfg():
    return {"enabled": True, "provider": "openai", "model": "fake-model",
            "max_tokens": 400, "timeout_s": 5}


class DiscoveryModelQuestionsTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.old = {k: os.environ.get(k) for k in [
            'DATA_DIR', 'SIMHOURS_WORKDIR', 'LEDGER_DIR', 'SIMHOURS_MODEL_API_KEY',
            'SIMHOURS_MODEL', 'SIMHOURS_MODEL_OPENAI_BASE_URL', 'SIMHOURS_BUDGET_USD',
            'HARNESS_MODEL_API_KEY', 'HARNESS_MODEL_BASE_URL', 'HARNESS_MODEL_FORMAT', 'HARNESS_MODEL']}
        os.environ['DATA_DIR'] = self.td
        for k in ['SIMHOURS_WORKDIR', 'LEDGER_DIR', 'SIMHOURS_MODEL_API_KEY', 'SIMHOURS_MODEL',
                  'SIMHOURS_MODEL_OPENAI_BASE_URL', 'SIMHOURS_BUDGET_USD', 'HARNESS_MODEL',
                  'HARNESS_MODEL_FORMAT', 'SIMHOURS_BUDGET_USD']:
            os.environ.pop(k, None)
        os.environ['HARNESS_MODEL_API_KEY'] = 'KEY-DISCOVERY'

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, cfg):
        from harness.store import Store
        from harness.factory import Factory
        from harness import model as model_mod
        s = Store(os.path.join(self.td, 'state.db'))
        f = Factory(s)
        class FC:
            def tools(self): return {}
            def call(self, name, args=None, deadline=None):
                args = args or {}
                if name == 'view':
                    return {"people": [{"id": "p1", "role": "finance lead",
                                        "display_name": "T", "suggested_questions": []}]}
                if name == 'policy_list': return {"pages": []}
                if name == 'policy_read': return {"text": ""}
                if name == 'ask_person':
                    q = (args.get('question') or '').lower()
                    if 'approval limit' in q: return {"answer": "Approval limit is $250."}
                    if 'label fee' in q: return {"answer": "$8 label fee."}
                    return {"answer": "Yes."}
                raise Exception(name)
        with patch.object(model_mod, 'stage_config', side_effect=lambda n: cfg if n == 'discover_questions' else {"enabled": False, "provider": "openai", "model": "", "max_tokens": 300, "timeout_s": 5}):
            answers, mold = f._discover(FC(), 'CC-1', {'run_id': 'R1', 'request_text': 'build'}, 'halden-follow')
        s.db.close()
        return answers, mold

    def test_valid_followups_asked_and_marked(self):
        srv = start_server({"choices": [{"message": {"content": json.dumps([
            "What is the refund cap in dollars?",
            "When should store credit be used?"])}}]})
        try:
            os.environ['HARNESS_MODEL_BASE_URL'] = f"http://127.0.0.1:{srv.server_port}"
            os.environ['HARNESS_MODEL_FORMAT'] = 'openai'
            answers, _ = self._run(enabled_cfg())
            model_qs = [a for a in answers if a.get('question_source') == 'model']
            self.assertGreaterEqual(len(model_qs), 2)
            self.assertTrue(any('refund cap' in a['question'].lower() for a in model_qs))
            self.assertTrue(_Handler.seen, 'no model request made')
            with open(os.path.join(self.td, 'conversations', 'halden-follow', 'R1.md'), encoding='utf-8') as f:
                txt = f.read()
            self.assertIn('source: model-proposed, code-validated', txt)
        finally:
            srv.shutdown(); srv.server_close()

    def test_slow_model_does_not_steal_more_than_two_bank_slots_per_person(self):
        import time
        class SlowHandler(_Handler):
            def do_POST(self):
                time.sleep(0.2)
                n = int(self.headers.get('Content-Length', '0'))
                self.__class__.seen.append(self.rfile.read(n).decode('utf-8') if n else '')
                resp = {"choices": [{"message": {"content": json.dumps([
                    "What is the store credit expiry in days?",
                    "What is the price match window in days?"])}}]}
                data = json.dumps(resp).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        srv = HTTPServer(('127.0.0.1', 0), SlowHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            os.environ['HARNESS_MODEL_BASE_URL'] = f"http://127.0.0.1:{srv.server_port}"
            os.environ['HARNESS_MODEL_FORMAT'] = 'openai'
            enabled, _ = self._run(enabled_cfg())
        finally:
            srv.shutdown(); srv.server_close()
        os.environ.pop('HARNESS_MODEL_BASE_URL', None)
        baseline, _ = self._run({"enabled": False, "provider": "openai", "model": "", "max_tokens": 400, "timeout_s": 5})
        b_bank = len([a for a in baseline if a.get('question_source') == 'bank'])
        e_bank = len([a for a in enabled if a.get('question_source') == 'bank'])
        self.assertGreaterEqual(e_bank, b_bank - 2)

    def test_fenced_model_output_parsed(self):
        srv = start_server({"choices": [{"message": {"content":
            "Here you go:\n```json\n[\"What is the refund cap in dollars?\"]\n```\nThanks."}}]})
        try:
            os.environ['HARNESS_MODEL_BASE_URL'] = f"http://127.0.0.1:{srv.server_port}"
            os.environ['HARNESS_MODEL_FORMAT'] = 'openai'
            answers, _ = self._run(enabled_cfg())
            model_qs = [a for a in answers if a.get('question_source') == 'model']
            self.assertTrue(any('refund cap' in a['question'].lower() for a in model_qs))
        finally:
            srv.shutdown(); srv.server_close()

    def test_garbage_model_output_returns_empty(self):
        srv = start_server({"choices": [{"message": {"content": "this is not json and has [ broken"}}]})
        try:
            os.environ['HARNESS_MODEL_BASE_URL'] = f"http://127.0.0.1:{srv.server_port}"
            os.environ['HARNESS_MODEL_FORMAT'] = 'openai'
            answers, _ = self._run(enabled_cfg())
            self.assertFalse([a for a in answers if a.get('question_source') == 'model'])
        finally:
            srv.shutdown(); srv.server_close()

    def test_duplicates_and_broad_questions_dropped(self):
        srv = start_server({"choices": [{"message": {"content": json.dumps([
            "What is the exact approval limit in dollars for a refund or credit? Give a dollar amount.",
            "List all the rules for returns and every rule about refunds.",
            "What is the exact approval limit in dollars for a refund or credit? Give a dollar amount?"])}}]})
        try:
            os.environ['HARNESS_MODEL_BASE_URL'] = f"http://127.0.0.1:{srv.server_port}"
            os.environ['HARNESS_MODEL_FORMAT'] = 'openai'
            answers, _ = self._run(enabled_cfg())
            model_qs = [a for a in answers if a.get('question_source') == 'model']
            self.assertEqual(model_qs, [])
            self.assertTrue(_Handler.seen)
        finally:
            srv.shutdown(); srv.server_close()

    def test_failure_leaves_discovery_unchanged(self):
        # malformed json response
        srv = start_server({"choices": [{"message": {"content": "not json"}}]})
        try:
            os.environ['HARNESS_MODEL_BASE_URL'] = f"http://127.0.0.1:{srv.server_port}"
            os.environ['HARNESS_MODEL_FORMAT'] = 'openai'
            failed, _ = self._run(enabled_cfg())
        finally:
            srv.shutdown(); srv.server_close()
        # deterministic control
        os.environ.pop('HARNESS_MODEL_BASE_URL', None)
        baseline, _ = self._run({"enabled": False, "provider": "openai", "model": "", "max_tokens": 400, "timeout_s": 5})
        self.assertEqual([a['question'] for a in failed], [a['question'] for a in baseline])
        self.assertEqual([a['answer'] for a in failed], [a['answer'] for a in baseline])
        self.assertFalse(any(a.get('question_source') == 'model' for a in failed))



    def test_timed_out_model_attempts_respect_total_and_per_person_caps(self):
        from harness.store import Store
        from harness.factory import Factory
        from harness import model as model_mod
        from unittest.mock import patch
        cfg = {"enabled": True, "provider": "openai", "model": "fake-model",
               "max_tokens": 400, "timeout_s": 1}
        os.environ['HARNESS_MODEL_BASE_URL'] = 'http://127.0.0.1:9'
        os.environ['HARNESS_MODEL_FORMAT'] = 'openai'
        class FC:
            def tools(self): return {}
            def call(self, name, args=None, deadline=None):
                args = args or {}
                if name == "view":
                    return {"people": [
                        {"id": "p1", "role": "finance lead", "display_name": "T", "suggested_questions": []},
                        {"id": "p2", "role": "support team lead", "display_name": "I", "suggested_questions": []},
                        {"id": "p3", "role": "IT", "display_name": "S", "suggested_questions": []},
                        {"id": "p4", "role": "head of customer operations", "display_name": "R", "suggested_questions": []},
                    ]}
                if name == "policy_list": return {"pages": []}
                if name == "policy_read": return {"text": ""}
                if name == "ask_person": return {"answer": "Yes."}
                raise Exception(name)
        with patch.object(model_mod, "stage_config", side_effect=lambda n: cfg if n == "discover_questions" else {"enabled": False, "provider": "openai", "model": "", "max_tokens": 300, "timeout_s": 5}):
            with patch.object(model_mod.CLIENT, "complete", side_effect=TimeoutError("timed out")) as m:
                f = Factory(Store(os.path.join(self.td, "state.db")))
                f._discover(FC(), "CC-1", {"run_id": "R1", "request_text": "build"}, "halden-timeout-caps")
        # Every attempt counts, even when it times out: at most 6 in total, at most 2 per person.
        self.assertGreaterEqual(m.call_count, 1)  # guard: the test must really exercise the model path
        self.assertLessEqual(m.call_count, 6)
        per_role = {}
        for c in m.call_args_list:
            role = str(c.kwargs.get("prompt", "")).split("\n", 1)[0]
            per_role[role] = per_role.get(role, 0) + 1
        for role, n in per_role.items():
            self.assertLessEqual(n, 2, f"{role} had {n} model attempts, capped at 2")

if __name__ == '__main__':
    unittest.main()
