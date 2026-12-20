import os
import shutil
import tempfile
import time
import unittest
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

from harness.policy import Policy


class LarkspurFixesTests(unittest.TestCase):
    def setUp(self):
        self.stores = []
        self.td = tempfile.mkdtemp()
        self.old = {k: os.environ.get(k) for k in ("DATA_DIR", "LEDGER_DIR", "SIMHOURS_WORKDIR")}
        os.environ["DATA_DIR"] = self.td
        os.environ.pop("LEDGER_DIR", None)
        os.environ.pop("SIMHOURS_WORKDIR", None)

    def tearDown(self):
        for s in self.stores:
            try:
                s.db.close()
            except Exception:
                pass
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.td, ignore_errors=True)

    def _store(self):
        from harness.store import Store
        s = Store(os.path.join(self.td, "state.db"))
        self.stores.append(s)
        return s

    def test_wrapped_personas_drive_sixty_round_robin_questions(self):
        from harness.factory import Factory, role_key
        s = self._store()
        f = Factory(s)
        people = [
            {"id": "roisin", "display_name": "Roisin - Customer care lead", "role": "customer-care-lead", "suggested_questions": []},
            {"id": "declan", "display_name": "Declan - Kitchen operations", "role": "kitchen-operations", "suggested_questions": []},
            {"id": "aoife", "display_name": "Aoife - Accounts", "role": "accounts", "suggested_questions": []},
            {"id": "tomas", "display_name": "Tomas - Account manager", "role": "account-manager", "suggested_questions": []},
        ]
        self.assertEqual(role_key(people[0]), "care")
        self.assertEqual(role_key(people[1]), "kitchen")
        self.assertEqual(role_key(people[2]), "accounts")
        self.assertEqual(role_key(people[3]), "account_manager")
        reply = "I look after our office customers. What would you like to know?"

        class FC:
            def tools(self):
                return {}

            def call(self, name, args=None, deadline=None):
                args = args or {}
                if name == "view":
                    return {"ok": True, "data": {"personas": people}, "error": None, "grade": None}
                if name == "policy_list":
                    return {"pages": []}
                if name == "policy_read":
                    return {"text": ""}
                if name == "ask_person":
                    pid = args.get("persona_id") or args.get("person")
                    return {"ok": True, "data": {"persona_id": pid, "reply": reply}, "error": None, "grade": None}
                raise RuntimeError(name)

        with patch("harness.model.CLIENT.stage_enabled", return_value=False):
            answers, _ = f._discover(FC(), "ORD-1", {"run_id": "RUN-1", "request_text": "build box desk"}, "larkspur-pantry")
        counts = {}
        for a in answers:
            counts[a["persona_id"]] = counts.get(a["persona_id"], 0) + 1
        self.assertEqual(len(answers), 60)
        self.assertEqual(counts, {"roisin": 15, "declan": 15, "aoife": 15, "tomas": 15})
        self.assertNotIn("rosa", counts)
        self.assertNotIn("ivy", counts)
        self.assertEqual(answers[0]["answer"], reply)
        self.assertTrue(all(not a.get("evidence_usable", True) for a in answers))
        self.assertTrue(any("Roisin" in a["question"] for a in answers if a["persona_id"] == "roisin"))

    def test_order_payload_shape_and_real_tool_mapping(self):
        from harness.desk import Desk, parse_order
        from harness.factory import _discover_tools_map
        raw = {
            "order_id": "LKO-1",
            "customer": {"id": "cust-lko-1", "email": "ada@example.com"},
            "items": [{"id": "L1", "meal": "chicken tagine", "quantity": 1, "unit_price": 1250}],
            "delivered_at": "2026-03-07T12:00:00Z",
        }
        parsed = parse_order(raw)
        self.assertEqual(parsed["id"], "LKO-1")
        self.assertEqual(parsed["customer"], "cust-lko-1")
        self.assertEqual(parsed["email"], "ada@example.com")
        self.assertEqual(len(parsed["lines"]), 1)
        self.assertEqual(parsed["lines"][0].name, "chicken tagine")
        self.assertEqual(parsed["lines"][0].price_paid, D("12.50"))

        names = ["orders_get", "payments_get", "helpdesk_get_ticket", "helpdesk_reply", "helpdesk_set_status"]
        tools_map, defaulted = _discover_tools_map({n: {"properties": {}} for n in names})
        self.assertEqual(tools_map.get("get_order"), "orders_get")
        self.assertEqual(tools_map.get("note"), "")
        self.assertIn("note", defaulted)

        class World:
            def __init__(self):
                self.calls = []

            def call(self, tool, args=None, deadline=None):
                self.calls.append((tool, args))
                if tool != "orders_get":
                    raise RuntimeError(tool)
                return raw

        pol = Policy(tools={**Policy().tools, "get_order": "orders_get"})
        ctx = SimpleNamespace(pid="p1", policy=pol, world=World(), deadline=time.time() + 5)
        d = Desk(self._store())
        got = d._get_order(ctx, pol, "LKO-1")
        self.assertEqual(got["id"], "LKO-1")
        self.assertEqual(ctx.world.calls[0][0], "orders_get")

    def test_note_tool_absent_skips_silently(self):
        from harness.desk import Ctx, Desk
        s = self._store()

        class World:
            def __init__(self):
                self.calls = []

            def call(self, tool, args=None, deadline=None):
                self.calls.append(tool)
                raise RuntimeError(tool)

        product = {"product_id": "p1", "world": {"mcp_url": "http://x", "app_token": "tok-app-123456"}}
        w = World()
        ctx = Ctx(product, time.time() + 5)
        ctx.world = w
        ctx.policy = Policy(tools={**Policy().tools, "note": ""})
        res = Desk(s).act(ctx, "helpdesk_note", {"ticket_id": "LK-1", "note": "x"}, "LK-1:note", role="note")
        self.assertEqual(res, {"skipped": True, "reason": "note tool unavailable"})
        self.assertEqual(w.calls, [])

    def test_replay_missing_item_uses_orders_get_and_no_note(self):
        from harness import desk as desk_mod
        from harness.desk import Desk
        s = self._store()
        s.put("products", "p1", {
            "product_id": "p1", "run_id": "R1", "live_version": "1.0.0",
            "world": {"mcp_url": "http://x", "app_token": "tok-app-123456", "webhook_secret": "whsec_fakewebhooksecret123"},
        })
        tools = {**Policy().tools, "get_order": "orders_get", "note": ""}
        pol = Policy(version="1.0.0", tools=tools)
        s.put("versions:p1", "1.0.0", {"policy": pol.to_dict(), "effective_at": None, "status": "live"})

        class World:
            def __init__(self):
                self.calls = []

            def call(self, tool, args=None, deadline=None):
                args = args or {}
                self.calls.append(tool)
                if tool == "helpdesk_get_ticket":
                    return {"ticket_id": "LK-1", "ticket": {"order_id": "LKO-1", "status": "open"},
                            "text": "One meal (the chicken tagine) was missing from my box LKO-1. 12.50 please."}
                if tool == "orders_get":
                    return {"order_id": "LKO-1", "customer": {"id": "cust-lko-1", "email": "ada@example.com"},
                            "items": [{"id": "L1", "meal": "chicken tagine", "quantity": 1, "unit_price": 1250}],
                            "delivered_at": "2026-03-07T12:00:00Z"}
                if tool == "helpdesk_customer_returns":
                    return {"count": 0}
                if tool == "payments_refund":
                    return {"refund_id": "R1"}
                if tool == "helpdesk_reply":
                    return {"ok": True, "reply_no": 1}
                if tool == "helpdesk_set_status":
                    return {"ok": True, "status": args.get("status")}
                raise RuntimeError(tool)

        w = World()
        with patch.object(desk_mod, "WorldClient", return_value=w):
            out = Desk(s).deliver({"product_id": "p1", "request_id": "LK-1", "kind": "ticket.created",
                                   "virtual_now": "2026-03-09T07:31:00Z",
                                   "payload": {"ticket_id": "LK-1", "order_id": "LKO-1"}})
        self.assertNotIn("Handed to a person", out["summary"])
        self.assertIn("orders_get", w.calls)
        self.assertNotIn("helpdesk_note", w.calls)
        self.assertIn("payments_refund", w.calls)

    def test_delivery_cap_and_world_retry_cap(self):
        from harness import config
        from harness.desk import Desk
        from harness.world import WorldClient, WorldUnavailable

        with patch.dict(os.environ, {"DELIVER_BUDGET": "999"}):
            self.assertLessEqual(config.deliver_budget_seconds(), 25.0)

        s = self._store()
        s.put("products", "p1", {"product_id": "p1", "world": {"mcp_url": "http://x", "app_token": "tok-app-123456"}})

        def slow(args, deadline=None):
            time.sleep(0.05)
            return {"request_id": args.get("request_id"), "status": "handled", "served_by_version": "1.0.0", "summary": "late"}

        t0 = time.time()
        with patch.object(config, "deliver_budget_seconds", return_value=0.02), patch.object(Desk, "_process", side_effect=slow):
            out = Desk(s).deliver({"product_id": "p1", "request_id": "cap-1", "kind": "ticket.created", "payload": {}})
        self.assertEqual(out["status"], "deferred")
        self.assertIn("Not processed in time", out["summary"])
        self.assertLess(time.time() - t0, 1.0)
        self.assertEqual(s.get("deliveries", "p1:cap-1")["status"], "deferred")

        wc = WorldClient("http://x", "tok-app-123456", label="fake")
        wc._ensure_init = lambda: None
        wc._resolve_name = lambda tool: tool
        wc._adapt = lambda tool, args: args
        calls = []

        def down(method, payload):
            calls.append(1)
            time.sleep(0.01)
            raise WorldUnavailable("503 always")

        wc._rpc = down
        t0 = time.time()
        with self.assertRaises(WorldUnavailable):
            wc.call("view", {}, time.time() + 2)
        self.assertEqual(len(calls), 3)
        self.assertLess(time.time() - t0, 3.0)

    def test_neutral_product_id_and_preserved_empty_tool_mapping(self):
        from harness.factory import product_id_for
        pid = product_id_for("RUN-1", "LKO-1", "Larkspur Pantry")
        self.assertTrue(pid.startswith("larkspur-"))
        self.assertNotIn("halden", pid.lower())
        self.assertEqual(product_id_for("RUN-1", "LKO-1", "").split("-")[0], "lko")

        pol = Policy.from_dict({"tools": {**Policy().tools, "note": ""}})
        self.assertEqual(pol.tool("note"), "")


if __name__ == '__main__':
    unittest.main()
