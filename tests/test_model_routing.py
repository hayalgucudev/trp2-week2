import json, os, shutil, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

class _Handler(BaseHTTPRequestHandler):
    response = {"ok": True}
    status = 200
    seen = []
    def do_POST(self):
        n = int(self.headers.get('Content-Length','0'))
        body = self.rfile.read(n).decode('utf-8') if n else ''
        self.__class__.seen.append({'path': self.path, 'headers': dict(self.headers), 'body': body})
        data = json.dumps(self.__class__.response).encode('utf-8')
        self.send_response(self.__class__.status)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path == '/v1/models':
            data = json.dumps({'data':[{'id':'fake-model'}]}).encode('utf-8')
        else:
            data = b'{}'
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def log_message(self, fmt, *args):
        pass

def start_server(response, status=200):
    _Handler.response = response
    _Handler.status = status
    _Handler.seen = []
    srv = HTTPServer(('127.0.0.1', 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv

class ModelRoutingTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.old = {k: os.environ.get(k) for k in [
            'DATA_DIR','SIMHOURS_MODEL_OPENAI_BASE_URL','SIMHOURS_MODEL_ANTHROPIC_BASE_URL',
            'SIMHOURS_MODEL_API_KEY','SIMHOURS_MODEL','SIMHOURS_BUDGET_USD',
            'HARNESS_MODEL_BASE_URL','HARNESS_MODEL_API_KEY','HARNESS_MODEL_FORMAT','HARNESS_MODEL']}
        os.environ['DATA_DIR'] = self.td
        for k in ['SIMHOURS_MODEL_OPENAI_BASE_URL','SIMHOURS_MODEL_ANTHROPIC_BASE_URL','SIMHOURS_MODEL','HARNESS_MODEL_BASE_URL','HARNESS_MODEL','HARNESS_MODEL_FORMAT']:
            os.environ.pop(k, None)
        os.environ.pop('SIMHOURS_BUDGET_USD', None)
    def tearDown(self):
        for k,v in self.old.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k]=v
        shutil.rmtree(self.td, ignore_errors=True)

    def _client(self):
        from harness.model import ModelClient
        return ModelClient()

    def _ledger(self):
        p = os.path.join(self.td, 'ledger', 'model.jsonl')
        if not os.path.exists(p): return []
        with open(p, encoding='utf-8') as f:
            return [json.loads(l) for l in f if l.strip()]

    def test_openai_format_parses(self):
        srv = start_server({'id':'x','choices':[{'message':{'content':'hello'}}],'usage':{'prompt_tokens':10,'completion_tokens':5}})
        try:
            os.environ['HARNESS_MODEL_BASE_URL'] = f'http://127.0.0.1:{srv.server_port}'
            os.environ['HARNESS_MODEL_FORMAT'] = 'openai'
            os.environ['HARNESS_MODEL_API_KEY'] = 'SECRET123'
            os.environ.pop('SIMHOURS_MODEL_API_KEY', None)
            os.environ.pop('SIMHOURS_MODEL', None)
            c = self._client()
            res = c.complete(system='s', prompt='p', model='fake-model', stage='test', provider='openai', max_tokens=50, timeout=5)
            self.assertEqual(res['text'], 'hello')
            self.assertEqual(res['usage'].input_tokens, 10)
            self.assertEqual(res['usage'].output_tokens, 5)
            seen = _Handler.seen[0]
            self.assertEqual(seen['path'], '/v1/chat/completions')
            body = json.loads(seen['body'])
            self.assertEqual(body['messages'][0]['role'], 'system')
            self.assertEqual({k.lower():v for k,v in seen['headers'].items()}.get('authorization'), 'Bearer SECRET123')
        finally:
            srv.shutdown(); srv.server_close()

    def test_anthropic_format_parses(self):
        srv = start_server({'id':'x','content':[{'type':'text','text':'hi'}],'usage':{'input_tokens':11,'output_tokens':6}})
        try:
            os.environ['HARNESS_MODEL_BASE_URL'] = f'http://127.0.0.1:{srv.server_port}'
            os.environ['HARNESS_MODEL_FORMAT'] = 'anthropic'
            os.environ['HARNESS_MODEL_API_KEY'] = 'SECRET456'
            os.environ.pop('SIMHOURS_MODEL_API_KEY', None)
            os.environ.pop('SIMHOURS_MODEL', None)
            c = self._client()
            res = c.complete(system='s', prompt='p', model='fake-model', stage='test', provider='anthropic', max_tokens=50, timeout=5)
            self.assertEqual(res['text'], 'hi')
            self.assertEqual(res['usage'].input_tokens, 11)
            seen = _Handler.seen[0]
            self.assertEqual(seen['path'], '/v1/messages')
            self.assertEqual({k.lower():v for k,v in seen['headers'].items()}.get('x-api-key'), 'SECRET456')
        finally:
            srv.shutdown(); srv.server_close()

    def test_budget_refusal(self):
        srv = start_server({'id':'x','choices':[{'message':{'content':'hello'}}],'usage':{'prompt_tokens':10,'completion_tokens':5}})
        try:
            os.environ['HARNESS_MODEL_BASE_URL'] = f'http://127.0.0.1:{srv.server_port}'
            os.environ['HARNESS_MODEL_FORMAT'] = 'openai'
            os.environ['HARNESS_MODEL_API_KEY'] = 'SECRET123'
            os.environ.pop('SIMHOURS_MODEL_API_KEY', None)
            os.environ.pop('SIMHOURS_MODEL', None)
            os.environ['SIMHOURS_BUDGET_USD'] = '0.000001'
            c = self._client()
            from harness.model import BudgetExceeded
            with self.assertRaises(BudgetExceeded):
                c.complete(system='s', prompt='p', model='fake-model', stage='test', provider='openai', max_tokens=50, timeout=5)
            self.assertEqual(_Handler.seen, [])  # no request made
        finally:
            srv.shutdown(); srv.server_close()

    def test_timeout_returns_failure_not_exception_leak_and_redacts_key(self):
        # server that sleeps longer than timeout by not responding fast? easier: use unroutable port
        os.environ['HARNESS_MODEL_BASE_URL'] = 'http://127.0.0.1:1'
        os.environ['HARNESS_MODEL_FORMAT'] = 'openai'
        os.environ['HARNESS_MODEL_API_KEY'] = 'SECRET999'
        os.environ.pop('SIMHOURS_BUDGET_USD', None)
        os.environ.pop('SIMHOURS_MODEL_API_KEY', None)
        os.environ.pop('SIMHOURS_MODEL', None)
        c = self._client()
        with self.assertRaises(Exception):
            c.complete(system='s', prompt='p', model='fake-model', stage='test', provider='openai', max_tokens=50, timeout=1)
        rows = self._ledger()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'error')
        # key must never appear
        blob = json.dumps(rows)
        self.assertNotIn('SECRET999', blob)
        self.assertNotIn('SECRET999', str(rows[0].get('error','')))

    def test_enabled_false_no_request(self):
        # stage disabled by default in routing.json; stage_enabled should be false
        os.environ['HARNESS_MODEL_BASE_URL'] = 'http://127.0.0.1:1'
        os.environ['HARNESS_MODEL_FORMAT'] = 'openai'
        os.environ['HARNESS_MODEL_API_KEY'] = 'SECRET123'
        os.environ.pop('SIMHOURS_MODEL_API_KEY', None)
        os.environ.pop('SIMHOURS_MODEL', None)
        from harness.model import ModelClient, stage_config
        self.assertFalse(stage_config('discover_questions').get('enabled'))
        c = ModelClient()
        self.assertFalse(c.stage_enabled('discover_questions'))
        # and no call attempted
        self.assertEqual(self._ledger(), [])

if __name__ == '__main__':
    unittest.main()
