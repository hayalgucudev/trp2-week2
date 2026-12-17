import os
import shutil
import tempfile
import time
import unittest
import json
from decimal import Decimal as D

from harness.store import Store
from harness.factory import Factory
from harness.desk import Desk, Ctx
from harness.policy import POLICY_V1


class FakeWorld:
    def __init__(self):
        self.calls = []
        self.refunds = []
        self.replies = []
        self.notes = []
        self.status = {}
        self.ticket = {
            "ok": True, "data": {"status":"ok","replayed":False,"response":{
                "text":"Refund please for HO-1, tags on.",
                "ticket":{"id":"TK-1","customer":"cust-1","email":"a@example.com","order_id":"HO-1","status":"open","created_at":"2026-12-01T10:00:00Z"},
                "ticket_id":"TK-1"}, "tool":"helpdesk_get_ticket"}
        }
        self.order = {
            "ok": True, "data": {"status":"ok","replayed":False,"response":{
                "order":{"id":"HO-1","customer":"cust-1","email":"a@example.com","delivered_on":"2026-11-20","gift":False,"dispute_open":False,
                  "lines":{"L1":{"line_id":"L1","sku":"jacket","name":"Rain jacket","qty":1,"paid":10000,"final_sale":False,"parts":[],"refunded":0}}}},
                "tool":"payments_get_order"}
        }

    def call(self, tool, args, deadline=None):
        self.calls.append((tool, json.loads(json.dumps(args))))
        if tool == "helpdesk_get_ticket":
            return self.ticket
        if tool in ("payments_get_order","payments_get"):
            return self.order
        if tool == "helpdesk_reply":
            self.replies.append(args)
            return {"ok": True}
        if tool == "helpdesk_note":
            self.notes.append(args)
            return {"ok": True}
        if tool == "helpdesk_set_status":
            self.status[args["ticket_id"]] = args["status"]
            return {"ok": True}
        if tool == "payments_refund":
            self.refunds.append(args)
            return {"ok": True, "refund_id": f"R{len(self.refunds)}"}
        if tool == "helpdesk_customer_returns":
            return {"count": 0}
        return {"ok": True}


class RunIsolationTests(unittest.TestCase):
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

    def test_same_order_id_different_runs_are_isolated(self):
        store = Store(os.path.join(self.tmp, "iso.db"))
        try:
            factory = Factory(store)
            # same order_id, different run_id => different product ids and separate records
            r1 = factory.submit({"order_id":"ord-1","run_id":"run-A","kind":"new_product","request_text":"x","world":{}})
            r2 = factory.submit({"order_id":"ord-1","run_id":"run-B","kind":"new_product","request_text":"x","world":{}})
            self.assertNotEqual(r1["product_id"], r2["product_id"])
            recs = store.list("orders")
            self.assertEqual(len(recs), 2)
            run_ids = sorted(v["run_id"] for _, v in recs)
            self.assertEqual(run_ids, ["run-A","run-B"])
            # true duplicate same run/order returns same response
            r1b = factory.submit({"order_id":"ord-1","run_id":"run-A","kind":"new_product","request_text":"x","world":{}})
            self.assertEqual(r1b, r1)
            # Wait for background threads to finish inside temp DATA_DIR before tearDown
            end = time.time() + 10
            while time.time() < end:
                states = [v.get("state") for _, v in store.list("orders")]
                if all(s in ("live", "failed") for s in states):
                    break
                time.sleep(0.05)
        finally:
            store.db.close()

    def test_same_ticket_request_processed_fresh_per_product(self):
        store = Store(':memory:')
        desk = Desk(store)
        # two products (different runs) with independent worlds/tokens in real life; here separate product ids
        store.put("products", "pA", {"product_id":"pA","run_id":"run-A","kind":"refund_desk","live_version":"1.0.0",
                                     "world":{"mcp_url":"http://x","app_token":"tA"}})
        store.put("versions:pA", "1.0.0", {"policy":POLICY_V1.to_dict(),"effective_at":None,"status":"live","commit_sha":"a"})
        store.put("products", "pB", {"product_id":"pB","run_id":"run-B","kind":"refund_desk","live_version":"1.0.0",
                                     "world":{"mcp_url":"http://x","app_token":"tB"}})
        store.put("versions:pB", "1.0.0", {"policy":POLICY_V1.to_dict(),"effective_at":None,"status":"live","commit_sha":"b"})

        fwA, fwB = FakeWorld(), FakeWorld()
        real = desk._ticket
        # monkeypatch by swapping Ctx.world per call
        from harness import desk as deskmod
        orig = deskmod.WorldClient
        class WC:
            def __init__(self, url, token, label="world"):
                self.fw = fwA if token=="tA" else fwB
            def call(self, tool, args, deadline=None):
                return self.fw.call(tool, args, deadline)
            def tools(self):
                return {}
        deskmod.WorldClient = WC
        try:
            args = {"request_id":"req-1","kind":"ticket.created","virtual_now":"2026-12-01T12:00:00Z","payload":{"ticket_id":"TK-1"}}
            outA = desk.deliver({**args, "product_id":"pA"})
            outB = desk.deliver({**args, "product_id":"pB"})
        finally:
            deskmod.WorldClient = orig

        self.assertEqual(outA["status"], "handled")
        self.assertEqual(outB["status"], "handled")
        # both runs should have issued their own reply/refund (no cross-run dedupe)
        self.assertEqual(len(fwA.replies), 1)
        self.assertEqual(len(fwB.replies), 1)
        self.assertEqual(len(fwA.refunds), 1)
        self.assertEqual(len(fwB.refunds), 1)
        # and action/delivery records are scoped
        self.assertIsNotNone(store.get("deliveries", "pA:req-1"))
        self.assertIsNotNone(store.get("deliveries", "pB:req-1"))

if __name__ == '__main__':
    unittest.main()
