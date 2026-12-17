import base64
import hashlib
import hmac
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.request
from decimal import Decimal as D
from unittest.mock import patch

from harness import desk as deskmod
from harness import server
from harness.desk import Desk
from harness.factory import Factory
from harness.policy import POLICY_V1
from harness.store import Store

CHANGE_TEXT = (
    "Our holiday returns policy starts now. Orders delivered from November 15 to December 31 get 45 "
    "days for a full refund; other orders keep 30. Store credit for late returns gets a 10% bonus on "
    "the credit amount, after the label fee. And finance wants to see more of the refunds: the "
    "approval limit drops to $150. Everything else stays the same."
)


class FakeLiveWorld:
    def __init__(self):
        self.lock = threading.RLock()
        self.refunds = []
        self.replies = []
        self.notes = []
        self.statuses = {}
        self.approvals = []
        self.decisions = {}

    def call(self, tool, args, deadline=None):
        with self.lock:
            if tool == "helpdesk_get_ticket":
                tid = args["ticket_id"]
                return {"ticket_id": tid, "text": f"Refund my jacket from O-{tid}, unused.",
                        "ticket": {"id": tid, "email": "u@x.com", "order_id": f"O-{tid}"}}
            if tool == "payments_get_order":
                oid = args["order_id"]
                paid = 40000 if oid == "O-DECLINE" else 18000
                return {"order_id": oid, "customer": {"email": "u@x.com"},
                        "delivered_at": "2026-12-01T12:00:00-05:00",
                        "lines": [{"line_id": "L1", "name": "jacket", "paid": paid, "refunded": 0}]}
            if tool == "helpdesk_customer_returns":
                return {"count": 0}
            if tool == "payments_refund":
                self.refunds.append(dict(args))
                return {"refund_id": f"R{len(self.refunds)}"}
            if tool == "helpdesk_reply":
                self.replies.append(dict(args))
                return {"ok": True}
            if tool == "helpdesk_note":
                self.notes.append(dict(args))
                return {"ok": True}
            if tool == "helpdesk_set_status":
                self.statuses[args["ticket_id"]] = args["status"]
                return {"ok": True}
            if tool == "teamchat_request_approval":
                aid = f"AP{len(self.approvals) + 1}"
                self.approvals.append({"id": aid, **args})
                return {"approval_id": aid}
            if tool == "teamchat_get_approval":
                aid = args["approval_id"]
                return {"approval_id": aid, "status": self.decisions.get(aid, "pending")}
            return {"ok": True}


class DeploymentRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = {k: os.environ.get(k) for k in ("DATA_DIR", "LEDGER_DIR", "SIMHOURS_WORKDIR", "SIMHOURS_SIGNING_SECRET")}
        os.environ["DATA_DIR"] = self.tmp
        os.environ.pop("LEDGER_DIR", None)
        os.environ.pop("SIMHOURS_WORKDIR", None)
        self.hook_secret = "whsec_" + base64.b64encode(b"world-secret-key-0123456789abcde").decode()
        os.environ["SIMHOURS_SIGNING_SECRET"] = "whsec_" + base64.b64encode(b"front-secret-key-0123456789abcde").decode()

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_concurrent_traffic_during_changeover_and_deliveries_jsonl(self):
        store = Store(os.path.join(self.tmp, "c.db"))
        try:
            pid = "prod-c1"
            run_id = "RUN-C1"
            store.put("products", pid, {
                "product_id": pid, "run_id": run_id, "kind": "refund_desk", "live_version": "1.0.0",
                "world": {"mcp_url": "http://w.local", "factory_token": "F", "app_token": "A",
                          "webhook_secret": self.hook_secret},
            })
            store.put(f"versions:{pid}", "1.0.0", {
                "policy": {**POLICY_V1.to_dict(), "version": "1.0.0"},
                "effective_at": None, "status": "live", "commit_sha": "aaa1111",
            })
            w = FakeLiveWorld()
            desk = Desk(store)
            factory = Factory(store)

            in_gate = threading.Event()
            release_gate = threading.Event()

            def slow_gate(pol, **kw):
                in_gate.set()
                release_gate.wait(timeout=10)
                return {"passed": True, "checks_run": 30, "failed_count": 0, "failures": []}

            with patch.object(deskmod, "WorldClient", return_value=w), \
                 patch("harness.factory.run_hidden_gate", side_effect=slow_gate):
                factory.submit({
                    "order_id": "CHG-1", "run_id": run_id, "kind": "change", "product_id": pid,
                    "request_text": CHANGE_TEXT, "world": {"mcp_url": "synthetic://c"},
                    "virtual_now": "2026-12-14T14:00:00-05:00",
                })
                self.assertTrue(in_gate.wait(timeout=5))

                # While change order is running (before atomic switch), traffic keeps serving on 1.0.0
                r_during = desk.deliver({
                    "product_id": pid, "request_id": "req-during", "kind": "ticket.created",
                    "virtual_now": "2026-12-14T14:30:00-05:00", "payload": {"ticket_id": "T1"},
                })
                self.assertEqual(r_during["served_by_version"], "1.0.0")
                self.assertEqual(r_during["status"], "handled")

                release_gate.set()
                end = time.time() + 10
                while time.time() < end:
                    if factory.status("CHG-1")["state"] in ("live", "failed"):
                        break
                    time.sleep(0.05)
                self.assertEqual(factory.status("CHG-1")["state"], "live")

                # After switch: post-change timestamp uses 1.1.0, pre-change timestamp still routes to 1.0.0
                r_after = desk.deliver({
                    "product_id": pid, "request_id": "req-after", "kind": "ticket.created",
                    "virtual_now": "2026-12-14T15:00:00-05:00", "payload": {"ticket_id": "T2"},
                })
                r_before = desk.deliver({
                    "product_id": pid, "request_id": "req-before", "kind": "ticket.created",
                    "virtual_now": "2026-12-14T13:00:00-05:00", "payload": {"ticket_id": "T3"},
                })
                self.assertEqual(r_after["served_by_version"], "1.1.0")
                self.assertEqual(r_after["status"], "deferred")  # $172 > $150 in 1.1.0
                self.assertEqual(r_before["served_by_version"], "1.0.0")
                self.assertEqual(r_before["status"], "handled")  # $172 <= $250 in 1.0.0

                # Dedupe on request_id returns exact first result without extra work
                r_dup = desk.deliver({
                    "product_id": pid, "request_id": "req-after", "kind": "ticket.created",
                    "virtual_now": "2026-12-14T15:00:00-05:00", "payload": {"ticket_id": "T2"},
                })
                self.assertEqual(r_dup, r_after)

            # Verify deliveries/<run_id>.jsonl was written with required fields
            dpath = os.path.join(self.tmp, "deliveries", f"{run_id}.jsonl")
            self.assertTrue(os.path.exists(dpath))
            with open(dpath, encoding="utf-8") as f:
                rows = [json.loads(line) for line in f]
            self.assertEqual([r["request_id"] for r in rows], ["req-during", "req-after", "req-before"])
            self.assertEqual([r["version"] for r in rows], ["1.0.0", "1.1.0", "1.0.0"])
            self.assertTrue(all("status" in r and "ts" in r for r in rows))
        finally:
            store.db.close()

    def test_approval_hold_approve_once_and_decline_via_webhook_and_poll(self):
        fsrv = None
        store = None
        try:
            fsrv = server.make_server("127.0.0.1", 0)
            store = server.STORE
            threading.Thread(target=fsrv.serve_forever, daemon=True).start()

            pid = "prod-ap"
            run_id = "RUN-AP"
            store.put("products", pid, {
                "product_id": pid, "run_id": run_id, "kind": "refund_desk", "live_version": "1.0.0",
                "world": {"mcp_url": "https://w.local", "factory_token": "F", "app_token": "A",
                          "webhook_secret": self.hook_secret},
            })
            store.put(f"versions:{pid}", "1.0.0", {
                "policy": {**POLICY_V1.to_dict(), "version": "1.0.0", "approval_limit": "150"},
                "effective_at": None, "status": "live", "commit_sha": "bbb2222",
            })
            w = FakeLiveWorld()

            with patch.object(deskmod, "WorldClient", return_value=w):
                # 1. Request approval -> money held (0 refunds)
                r1 = server.DESK.deliver({
                    "product_id": pid, "request_id": "ap-1", "kind": "ticket.created",
                    "virtual_now": "2026-12-14T15:00:00-05:00", "payload": {"ticket_id": "APPROVE"},
                })
                r2 = server.DESK.deliver({
                    "product_id": pid, "request_id": "ap-2", "kind": "ticket.created",
                    "virtual_now": "2026-12-14T15:00:00-05:00", "payload": {"ticket_id": "DECLINE"},
                })
                self.assertEqual(r1["status"], "deferred")
                self.assertEqual(r2["status"], "deferred")
                self.assertEqual(len(w.refunds), 0)

                # 2. Decline AP2 via signed /webhook -> no money moved, status = with_person
                key_bytes = base64.b64decode(self.hook_secret[6:])
                body = json.dumps({
                    "type": "approval.decided", "timestamp": "2026-12-14T15:10:00-05:00",
                    "data": {"approval_id": "AP2", "decision": "rejected"},
                }).encode()
                wid, ts = "wh-dec-1", int(time.time())
                sig = base64.b64encode(hmac.new(key_bytes, f"{wid}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
                req = urllib.request.Request(
                    f"http://127.0.0.1:{fsrv.server_address[1]}/webhook", data=body, method="POST",
                    headers={"Content-Type": "application/json", "webhook-id": wid,
                             "webhook-timestamp": str(ts), "webhook-signature": "v1," + sig},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                self.assertEqual(len(w.refunds), 0)
                self.assertEqual(w.statuses.get("DECLINE"), "with_person")
                self.assertTrue(any("rejected" in n["note"].lower() for n in w.notes))

                # 3. Approve AP1 via polling (and poll again) -> pays ONCE
                w.decisions["AP1"] = "approved"
                server.DESK.poll_once()
                server.DESK.poll_once()
                self.assertEqual(len(w.refunds), 1)
                self.assertEqual(w.refunds[0]["amount"], 17200)
                self.assertEqual(w.statuses.get("APPROVE"), "solved")
        finally:
            if fsrv is not None:
                try:
                    fsrv.shutdown()
                    fsrv.server_close()
                except Exception:
                    pass
            if store is not None:
                try:
                    store.db.close()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
