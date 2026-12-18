import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tools.make_records import generate_all


class MakeRecordsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _init_product_repo(self, pid: str, version: str = "1.0.0") -> str:
        repo = self.tmp / "products" / pid
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.check_call(["git", "init", "-q", str(repo)])
        (repo / "mold.json").write_text(json.dumps({"product_id": pid, "policy": {"version": version}}), encoding="utf-8")
        subprocess.check_call(["git", "-C", str(repo), "add", "-A"])
        subprocess.check_call([
            "git", "-C", str(repo),
            "-c", "user.name=Halden Harness",
            "-c", "user.email=harness@halden.local",
            "-c", "commit.gpgsign=false",
            "commit", "-m", f"#1 run=RUN-1: initial {version}",
        ], stdout=subprocess.DEVNULL)
        return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    def test_generates_verified_releases_results_and_claims(self):
        sha = self._init_product_repo("prod-1", "1.0.0")
        (self.tmp / "pricing.json").write_text("{}", encoding="utf-8")
        (self.tmp / "checks").mkdir(exist_ok=True)
        (self.tmp / "checks" / "gate.py").write_text("", encoding="utf-8")

        ledger_dir = self.tmp / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        ledger_rows = [
            {"kind": "model_call", "product": "prod-1", "stage": "discover", "run_id": "RUN-1",
             "model": "claude-haiku-4-5", "tokens_in": 1000, "tokens_out": 200, "cost_usd": 0.002,
             "started_at": 100.0, "ended_at": 101.0, "status": "ok", "input_hash": "a", "output_hash": "b", "commit": ""},
            {"kind": "stage", "product": "prod-1", "stage": "discover", "run_id": "RUN-1",
             "model": "none", "tokens_in": 0, "tokens_out": 0, "cost_usd": None,
             "started_at": 100.0, "ended_at": 102.0, "status": "ok", "input_hash": "a", "output_hash": "b", "commit": ""},
            {"kind": "stage", "product": "prod-1", "stage": "release", "run_id": "RUN-1",
             "model": "none", "tokens_in": 0, "tokens_out": 0, "cost_usd": None,
             "started_at": 102.0, "ended_at": 103.5, "status": "ok", "input_hash": "c", "output_hash": "d", "commit": sha},
        ]
        (ledger_dir / "ledger.jsonl").write_text("\n".join(json.dumps(r) for r in ledger_rows) + "\n", encoding="utf-8")
        (ledger_dir / "gate.jsonl").write_text(json.dumps({
            "kind": "gate", "product": "prod-1", "run_id": "RUN-1", "version": "1.0.0", "passed": True, "checks_run": 30
        }) + "\n", encoding="utf-8")

        deliv_dir = self.tmp / "deliveries"
        deliv_dir.mkdir(parents=True, exist_ok=True)
        (deliv_dir / "RUN-1.jsonl").write_text(
            json.dumps({"request_id": "r1", "product_id": "prod-1", "run_id": "RUN-1", "version": "1.0.0",
                        "status": "handled", "virtual_now": "2026-12-14T10:00:00-05:00", "ts": 105.0, "duration_s": 0.12}) + "\n",
            encoding="utf-8",
        )

        generate_all(self.tmp)
        rel = (self.tmp / "RELEASES.md").read_text(encoding="utf-8")
        res = (self.tmp / "RESULTS.md").read_text(encoding="utf-8")
        clm = (self.tmp / "CLAIMS.md").read_text(encoding="utf-8")
        self.assertIn(sha, rel)
        self.assertIn("Verified commits: **1** / **1**", rel)
        self.assertIn("$0.002000", res)
        self.assertIn("Total deliveries recorded: **1**", res)
        self.assertIn("Relay transport", clm)

    def test_missing_commit_fails_loudly(self):
        self._init_product_repo("prod-bad", "1.0.0")
        ledger_dir = self.tmp / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        (ledger_dir / "ledger.jsonl").write_text(json.dumps({
            "kind": "stage", "product": "prod-bad", "stage": "release", "run_id": "RUN-BAD",
            "model": "none", "tokens_in": 0, "tokens_out": 0, "cost_usd": None,
            "started_at": 100.0, "ended_at": 101.0, "status": "ok",
            "input_hash": "a", "output_hash": "b", "commit": "deadbeef" * 5,
        }) + "\n", encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            generate_all(self.tmp)
        self.assertIn("does NOT exist", str(ctx.exception))

    def test_results_reports_model_costs_null_and_routing_effects(self):
        sha = self._init_product_repo("prod-r", "1.0.0")
        ledger_dir = self.tmp / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        ledger_rows = [
            {"kind": "model_call", "product": "prod-r", "stage": "intent_flags", "run_id": "R1",
             "model": "gpt-4o-mini", "tokens_in": 120, "tokens_out": 20, "cost_usd": None,
             "started_at": 100.0, "ended_at": 100.5, "status": "ok", "input_hash": "a", "output_hash": "b", "commit": ""},
            {"kind": "model_call", "product": "prod-r", "stage": "mold_extract", "run_id": "R1",
             "model": "claude-haiku-4-5", "tokens_in": 500, "tokens_out": 100, "cost_usd": 0.001,
             "started_at": 101.0, "ended_at": 102.0, "status": "ok", "input_hash": "c", "output_hash": "d", "commit": ""},
            {"kind": "routing", "product": "prod-r", "stage": "intent_flags", "run_id": "R1",
             "ticket_id": "T-1", "routing": "rules", "calls_avoided": 1, "fallback_used": False, "reason": "clear_rules"},
            {"kind": "routing", "product": "prod-r", "stage": "intent_flags", "run_id": "R1",
             "ticket_id": "T-2", "routing": "rules", "calls_avoided": 0, "fallback_used": True, "reason": "long_message_no_rule_fired:model_error"},
            {"kind": "stage", "product": "prod-r", "stage": "release", "run_id": "R1",
             "model": "none", "tokens_in": 0, "tokens_out": 0, "cost_usd": None,
             "started_at": 102.0, "ended_at": 103.0, "status": "ok", "input_hash": "e", "output_hash": "f", "commit": sha},
        ]
        (ledger_dir / "ledger.jsonl").write_text("\n".join(json.dumps(r) for r in ledger_rows) + "\n", encoding="utf-8")
        generate_all(self.tmp)
        res = (self.tmp / "RESULTS.md").read_text(encoding="utf-8")
        self.assertIn("`intent_flags` | `gpt-4o-mini` | 1 | 120 | 20 | not measured", res)
        self.assertIn("`mold_extract` | `claude-haiku-4-5` | 1 | 500 | 100 | $0.001000", res)
        self.assertIn("model calls avoided: **1**, fallbacks used: **1**", res)
        self.assertIn("clear_rules", res)

    def test_results_without_model_rows_says_not_measured(self):
        generate_all(self.tmp)
        res = (self.tmp / "RESULTS.md").read_text(encoding="utf-8")
        self.assertIn("Model calls/cost: `not measured`", res)
        self.assertIn("Routing effects: `not measured`", res)

    def test_fake_model_call_reaches_ledger_and_results(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from harness.model import ModelClient

        class _H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                if n:
                    self.rfile.read(n)
                data = json.dumps({
                    "id": "m1",
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 10},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, fmt, *args):
                pass

        keys = [
            "DATA_DIR", "LEDGER_DIR", "SIMHOURS_WORKDIR", "HARNESS_MODEL_BASE_URL",
            "HARNESS_MODEL_API_KEY", "HARNESS_MODEL_FORMAT", "HARNESS_MODEL",
            "SIMHOURS_MODEL_API_KEY", "SIMHOURS_MODEL_OPENAI_BASE_URL",
            "SIMHOURS_MODEL_ANTHROPIC_BASE_URL", "SIMHOURS_MODEL", "SIMHOURS_BUDGET_USD",
        ]
        old = {k: os.environ.get(k) for k in keys}
        srv = HTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            for k in keys:
                os.environ.pop(k, None)
            os.environ["DATA_DIR"] = str(self.tmp)
            os.environ["HARNESS_MODEL_BASE_URL"] = f"http://127.0.0.1:{srv.server_port}"
            os.environ["HARNESS_MODEL_API_KEY"] = "KEY-MAKE-RECORDS"
            os.environ["HARNESS_MODEL_FORMAT"] = "openai"

            mc = ModelClient()
            mc.complete(
                system="s", prompt="p", model="claude-haiku-4-5",
                provider="openai", stage="intent_flags", product="p1", run_id="R1",
            )
            ledger_rows = [
                json.loads(l) for l in (self.tmp / "ledger" / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()
            ]
            self.assertTrue(any(r.get("kind") == "model_call" and r.get("stage") == "intent_flags" for r in ledger_rows))

            generate_all(self.tmp)
            res = (self.tmp / "RESULTS.md").read_text(encoding="utf-8")
            self.assertIn("Model calls recorded: **1** (tokens in: 40, tokens out: 10)", res)
            self.assertIn("`intent_flags` | `claude-haiku-4-5` | 1 | 40 | 10 | $0.000090", res)
        finally:
            srv.shutdown()
            srv.server_close()
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
