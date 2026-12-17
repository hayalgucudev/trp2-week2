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


if __name__ == "__main__":
    unittest.main()
