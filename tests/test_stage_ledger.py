import json
import os
import tempfile
import unittest
from unittest.mock import patch


class StageLedgerTests(unittest.TestCase):
    def test_stage_record_writes_required_fields(self):
        from harness import stage
        old = {k: os.environ.get(k) for k in ["LEDGER_DIR", "SIMHOURS_WORKDIR", "DATA_DIR"]}
        try:
            with tempfile.TemporaryDirectory() as td:
                os.environ["LEDGER_DIR"] = td
                os.environ.pop("SIMHOURS_WORKDIR", None)
                os.environ.pop("DATA_DIR", None)
                row = stage.record(product="p1", stage="discover", run_id="r1", model="none",
                                   tokens_in=0, tokens_out=0, cost_usd=None,
                                   started_at=1.0, ended_at=2.0, status="ok",
                                   input_obj={"q": 1}, output_obj={"a": 2}, commit="")
                self.assertEqual(row["product"], "p1")
                self.assertEqual(row["stage"], "discover")
                self.assertEqual(row["cost_usd"], None)
                self.assertEqual(row["cost_note"], "not measured")
                p = os.path.join(td, "ledger.jsonl")
                with open(p, encoding="utf-8") as f:
                    rows = [json.loads(l) for l in f]
                self.assertEqual(len(rows), 1)
                for k in ["product","stage","run_id","model","tokens_in","tokens_out","cost_usd","started_at","ended_at","status","input_hash","output_hash","commit"]:
                    self.assertIn(k, rows[0])
        finally:
            for k, v in old.items():
                if v is None: os.environ.pop(k, None)
                else: os.environ[k] = v

    def test_model_cost_from_pricing_json_only(self):
        from harness.model import price_for_model, load_pricing
        pricing = load_pricing()
        self.assertIn("models", pricing)
        self.assertIsNotNone(price_for_model("claude-sonnet-4-5"))
        self.assertIsNone(price_for_model("unknown-model-xyz"))

    def test_budget_precheck_refuses_unknown_pricing(self):
        from harness.model import ModelClient, BudgetExceeded
        with tempfile.TemporaryDirectory() as td:
            old = {k: os.environ.get(k) for k in ["SIMHOURS_MODEL_ANTHROPIC_BASE_URL","SIMHOURS_MODEL_API_KEY","SIMHOURS_BUDGET_USD","SIMHOURS_WORKDIR","LEDGER_DIR","SIMHOURS_MODEL"]}
            try:
                os.environ["SIMHOURS_WORKDIR"] = td
                os.environ["LEDGER_DIR"] = os.path.join(td, "ledger")
                os.environ["SIMHOURS_MODEL_ANTHROPIC_BASE_URL"] = "https://example.invalid"
                os.environ["SIMHOURS_MODEL_API_KEY"] = "test-key"
                os.environ["SIMHOURS_BUDGET_USD"] = "1.0"
                os.environ["SIMHOURS_MODEL"] = "unknown-model-xyz"
                mc = ModelClient()
                with self.assertRaises(BudgetExceeded):
                    mc.complete(system="s", prompt="p", stage="test")
            finally:
                for k, v in old.items():
                    if v is None: os.environ.pop(k, None)
                    else: os.environ[k] = v

    def test_budget_precheck_uses_worst_case(self):
        from harness.model import ModelClient, BudgetExceeded
        with tempfile.TemporaryDirectory() as td:
            old = {k: os.environ.get(k) for k in ["SIMHOURS_MODEL_ANTHROPIC_BASE_URL","SIMHOURS_MODEL_API_KEY","SIMHOURS_BUDGET_USD","SIMHOURS_WORKDIR","LEDGER_DIR","SIMHOURS_MODEL"]}
            try:
                os.environ["SIMHOURS_WORKDIR"] = td
                os.environ["LEDGER_DIR"] = os.path.join(td, "ledger")
                os.environ["SIMHOURS_MODEL_ANTHROPIC_BASE_URL"] = "https://example.invalid"
                os.environ["SIMHOURS_MODEL_API_KEY"] = "test-key"
                os.environ["SIMHOURS_BUDGET_USD"] = "0.000001"  # too small
                os.environ["SIMHOURS_MODEL"] = "claude-sonnet-4-5"
                mc = ModelClient()
                with self.assertRaises(BudgetExceeded):
                    mc.complete(system="s", prompt="p"*1000, max_tokens=2000, stage="test")
            finally:
                for k, v in old.items():
                    if v is None: os.environ.pop(k, None)
                    else: os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
