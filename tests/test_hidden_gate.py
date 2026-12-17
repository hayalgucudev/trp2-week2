import json
import os
import shutil
import tempfile
import unittest
from decimal import Decimal as D
from unittest.mock import patch

from checks.gate import assert_builder_isolated, gate_ledger_path, run_hidden_gate, run_planted_bug_suite
from harness.factory import Factory
from harness.policy import POLICY_V1, Policy
from harness.store import Store


class HiddenGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = {k: os.environ.get(k) for k in ("DATA_DIR", "LEDGER_DIR", "SIMHOURS_WORKDIR")}
        os.environ["DATA_DIR"] = self.tmp
        os.environ.pop("LEDGER_DIR", None)
        os.environ.pop("SIMHOURS_WORKDIR", None)

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_hidden_gate_passes_for_halden_and_alternate_molds(self):
        res_h = run_hidden_gate(POLICY_V1, product_id="halden", run_id="r1", version="1.0.0")
        self.assertTrue(res_h["passed"], res_h)
        self.assertGreaterEqual(res_h["checks_run"], 25)

        alt_pol = Policy.from_dict({
            "version": "1.0.0", "return_window": 45, "late_window": 75,
            "approval_limit": "200", "label_fee": "5", "repeat_limit": 2,
            "holiday_window": 45, "holiday_start": [1, 1], "holiday_end": [3, 31],
            "out_of_stock_action": "credit",
            "tools": {"get_ticket": "alt_get_ticket", "customer_returns": "alt_customer_returns",
                      "get_order": "alt_get_order", "refund": "alt_refund", "credit": "alt_credit",
                      "reply": "alt_reply", "note": "alt_note", "set_status": "alt_set_status"},
        })
        res_a = run_hidden_gate(alt_pol, product_id="alt", run_id="r2", version="1.0.0")
        self.assertTrue(res_a["passed"], res_a)

        with open(gate_ledger_path(), encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["kind"] == "gate" and r["passed"] for r in rows))

    def test_planted_bugs_all_caught_and_logged_to_gate_jsonl(self):
        report = run_planted_bug_suite(POLICY_V1)
        self.assertGreaterEqual(len(report), 6)
        for row in report:
            self.assertTrue(row["caught"], f"Planted bug escaped gate: {row}")
            self.assertTrue(len(row["caught_by"]) > 0)

        with open(gate_ledger_path(), encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        planted = [r for r in rows if r.get("kind") == "planted_bug"]
        self.assertEqual(len(planted), len(report))

    def test_gate_failure_blocks_release(self):
        store = Store(os.path.join(self.tmp, "gate_block.db"))
        try:
            f = Factory(store)
            key = "R1:ORD-FAIL"
            args = {"order_id": "ORD-FAIL", "run_id": "R1", "kind": "new_product",
                    "request_text": "refund desk", "world": {"mcp_url": "synthetic://contract-check"}}
            store.put("orders", key, {"order_id": "ORD-FAIL", "run_id": "R1", "kind": "new_product",
                                      "product_id": "p-fail", "state": "queued", "stage": "accepted",
                                      "note": "", "release": None})
            with patch("harness.factory.run_hidden_gate", return_value={
                "passed": False, "checks_run": 10, "failed_count": 1, "failures": ["R10_1: forced gate failure"]
            }):
                f._run_new(key, "ORD-FAIL", args, "p-fail")
            st = f.status("ORD-FAIL")
            self.assertEqual(st["state"], "failed")
            self.assertEqual(st["stage"], "gate")
            self.assertIsNone(store.get("products", "p-fail"))
        finally:
            store.db.close()

    def test_builder_workdir_is_isolated_from_checks(self):
        checks_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "checks"))
        with self.assertRaises(RuntimeError):
            assert_builder_isolated(checks_dir)
        assert_builder_isolated(os.path.join(self.tmp, "products", "p1"))


if __name__ == "__main__":
    unittest.main()
