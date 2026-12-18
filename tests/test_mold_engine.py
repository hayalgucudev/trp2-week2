import json
import os
import shutil
import tempfile
import unittest
from datetime import date
from decimal import Decimal as D
from unittest.mock import patch

from harness.desk import Desk
from harness.factory import Factory
from harness.policy import Case, Decision, Line, Policy, decide
from harness.store import Store


class FakeCustomToolWorld:
    def __init__(self, ticket_tool, order_tool, returns_tool, refund_tool, reply_tool, note_tool, status_tool):
        self.calls = []
        self.refunds = []
        self.replies = []
        self.notes = []
        self.statuses = {}
        self.ticket_tool = ticket_tool
        self.order_tool = order_tool
        self.returns_tool = returns_tool
        self.refund_tool = refund_tool
        self.reply_tool = reply_tool
        self.note_tool = note_tool
        self.status_tool = status_tool

    def call(self, tool, args, deadline=None):
        self.calls.append((tool, dict(args)))
        if tool == self.ticket_tool:
            return {"ticket_id": "TK-1", "text": "Refund my rain jacket from O-1, unused.",
                    "ticket": {"id": "TK-1", "email": "u@example.com", "order_id": "O-1"}}
        if tool == self.order_tool:
            return {"order_id": "O-1", "customer": {"email": "u@example.com"}, "delivered_at": "2026-12-01T12:00:00-05:00",
                    "lines": [{"line_id": "L1", "name": "rain jacket", "paid": 10000, "refunded": 0}]}
        if tool == self.returns_tool:
            return {"count": 0}
        if tool == self.refund_tool:
            self.refunds.append(args)
            return {"refund_id": "R1"}
        if tool == self.reply_tool:
            self.replies.append(args)
            return {"ok": True}
        if tool == self.note_tool:
            self.notes.append(args)
            return {"ok": True}
        if tool == self.status_tool:
            self.statuses[args["ticket_id"]] = args["status"]
            return {"ok": True}
        raise AssertionError(f"Unexpected tool name called: {tool}")


class MoldEngineTests(unittest.TestCase):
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

    def test_two_molds_drive_distinct_tool_names_and_numbers(self):
        halden_mold = {
            "product_id": "p-halden",
            "tools": {
                "get_ticket": "h_get_ticket", "get_order": "h_get_order",
                "customer_returns": "h_returns", "refund": "h_refund",
                "reply": "h_reply", "note": "h_note", "set_status": "h_status",
            },
            "policy": {
                "version": "1.0.0", "return_window": 30, "late_window": 60, "defect_days": 365,
                "approval_limit": "250", "label_fee": "8", "missing_parts_rate": "0.15",
                "repeat_limit": 3, "holiday_window": None, "holiday_start": [11, 15], "holiday_end": [12, 31],
                "late_credit_bonus": "0",
            },
        }
        alt_mold = {
            "product_id": "p-alt",
            "tools": {
                "get_ticket": "alt_get_ticket", "get_order": "alt_get_order",
                "customer_returns": "alt_returns", "refund": "alt_refund",
                "reply": "alt_reply", "note": "alt_note", "set_status": "alt_status",
            },
            "policy": {
                "version": "1.0.0", "return_window": 45, "late_window": 75, "defect_days": 365,
                "approval_limit": "200", "label_fee": "5", "missing_parts_rate": "0.15",
                "repeat_limit": 2, "holiday_window": 45, "holiday_start": [1, 1], "holiday_end": [3, 31],
                "late_credit_bonus": "0", "signature": "Alt Support",
            },
        }
        pol_h = Policy.from_dict(halden_mold)
        pol_a = Policy.from_dict(alt_mold)
        self.assertEqual(pol_h.label_fee, D("8"))
        self.assertEqual(pol_a.label_fee, D("5"))
        self.assertEqual(pol_a.holiday_start, (1, 1))
        self.assertEqual(pol_a.holiday_end, (3, 31))

        store = Store(os.path.join(self.tmp, "m.db"))
        try:
            store.put("products", "p-halden", {"product_id": "p-halden", "run_id": "r1", "live_version": "1.0.0",
                                               "world": {"mcp_url": "http://x", "app_token": "tH"}})
            store.put("versions:p-halden", "1.0.0", {"policy": pol_h.to_dict(), "effective_at": None, "status": "live"})
            store.put("products", "p-alt", {"product_id": "p-alt", "run_id": "r2", "live_version": "1.0.0",
                                            "world": {"mcp_url": "http://x", "app_token": "tA"}})
            store.put("versions:p-alt", "1.0.0", {"policy": pol_a.to_dict(), "effective_at": None, "status": "live"})

            w_h = FakeCustomToolWorld("h_get_ticket", "h_get_order", "h_returns", "h_refund", "h_reply", "h_note", "h_status")
            w_a = FakeCustomToolWorld("alt_get_ticket", "alt_get_order", "alt_returns", "alt_refund", "alt_reply", "alt_note", "alt_status")
            desk = Desk(store)
            from harness import desk as deskmod
            orig = deskmod.WorldClient
            deskmod.WorldClient = lambda url, tok, label="w": (w_h if tok == "tH" else w_a)
            try:
                out_h = desk.deliver({"product_id": "p-halden", "request_id": "req-h", "kind": "ticket.created",
                                      "virtual_now": "2026-12-14T10:00:00-05:00", "payload": {"ticket_id": "TK-1"}})
                out_a = desk.deliver({"product_id": "p-alt", "request_id": "req-a", "kind": "ticket.created",
                                      "virtual_now": "2026-12-14T10:00:00-05:00", "payload": {"ticket_id": "TK-1"}})
            finally:
                deskmod.WorldClient = orig

            self.assertEqual(out_h["status"], "handled")
            self.assertEqual(out_a["status"], "handled")
            # Halden deducts $8 -> 9200 cents using h_refund; Alt deducts $5 -> 9500 cents using alt_refund
            self.assertEqual(w_h.refunds[0]["amount"], 9200)
            self.assertEqual(w_a.refunds[0]["amount"], 9500)
            self.assertEqual([t for t, _ in w_h.calls], ["h_get_ticket", "h_get_order", "h_returns", "h_refund", "h_reply", "h_status"])
            self.assertEqual([t for t, _ in w_a.calls], ["alt_get_ticket", "alt_get_order", "alt_returns", "alt_refund", "alt_reply", "alt_status"])
            self.assertIn("Alt Support", w_a.replies[0]["message"])
        finally:
            store.db.close()

    def test_unrecognized_situation_defaults_to_hand_to_person(self):
        pol = Policy.from_dict({"version": "1.0.0"})
        case = Case(today=date(2026, 12, 14), delivered=date(2026, 12, 1),
                    line=Line("L1", "item", D("50")), unknown_situation=True)
        dec = decide(case, pol)
        self.assertEqual(dec.action, "hand_to_person")

        # Unknown action in Desk._finish also safely routes to hand_to_person
        store = Store(os.path.join(self.tmp, "unk.db"))
        try:
            desk = Desk(store)
            w = FakeCustomToolWorld("helpdesk_get_ticket", "payments_get_order", "helpdesk_customer_returns",
                                    "payments_refund", "helpdesk_reply", "helpdesk_note", "helpdesk_set_status")
            ctx = type("Ctx", (), {"pid": "p1", "world": w, "deadline": 9999999999.0})()
            with patch("harness.desk.decide", return_value=Decision("weird_unknown_action", ["R99"])):
                status, summary = desk._finish(ctx, "T-U", "th1", None, pol, {"id": "O-1"},
                                               Line("L1", "x", D("10")), "text", {}, case)
            self.assertEqual(status, "handled")
            self.assertIn("Handed to a person", summary)
            self.assertEqual(w.statuses["T-U"], "with_person")
        finally:
            store.db.close()

    def test_guard_refuses_build_before_order_exists(self):
        store = Store(os.path.join(self.tmp, "guard.db"))
        try:
            f = Factory(store)
            with self.assertRaises(RuntimeError) as ctx:
                f._build_product_repo(
                    order_key="R0:NO-ORD", order_id="NO-ORD", pid="p-x", run_id="R0",
                    mold={"policy": Policy(version="1.0.0").to_dict()}, pol=Policy(version="1.0.0"),
                    issue_title="T", summary="S",
                )
            self.assertIn("before a Sim Hours order exists", str(ctx.exception))
        finally:
            store.db.close()

    def test_non_fatal_build_failure_records_failed_stage_and_keeps_order_live(self):
        store = Store(os.path.join(self.tmp, "nf.db"))
        try:
            f = Factory(store)
            key = "R1:ORD-NF"
            args = {"order_id": "ORD-NF", "run_id": "R1", "kind": "new_product",
                    "request_text": "refund desk", "world": {"mcp_url": "https://invalid.local/mcp", "factory_token": "F"}}
            store.put("orders", key, {"order_id": "ORD-NF", "run_id": "R1", "kind": "new_product",
                                      "product_id": "p-nf", "state": "queued", "stage": "accepted",
                                      "note": "", "release": None})
            with patch.object(f, "_discover", return_value=([], {"product_id": "p-nf", "request": "x", "answers": [],
                                                                   "tools": {}, "policy": Policy(version="1.0.0").to_dict(),
                                                                   "defaults": [], "decisions": []})), \
                 patch.object(f, "_build_product_repo", side_effect=RuntimeError("git failed simulated")), \
                 patch("harness.factory.WorldClient") as wc_cls:
                wc_cls.return_value.tools.return_value = {}
                wc_cls.return_value.call.return_value = {"ok": True}
                f._run_new(key, "ORD-NF", args, "p-nf")

            st = f.status("ORD-NF")
            self.assertEqual(st["state"], "live")
            ledger_file = os.path.join(self.tmp, "ledger", "ledger.jsonl")
            with open(ledger_file, encoding="utf-8") as lf:
                rows = [json.loads(line) for line in lf]
            build_rows = [r for r in rows if r["stage"] == "build" and r["product"] == "p-nf"]
            self.assertEqual(len(build_rows), 1)
            self.assertEqual(build_rows[0]["status"], "failed")
            self.assertIn("git failed simulated", build_rows[0].get("note", ""))
            self.assertIsNotNone(store.get("gaps", "p-nf:R1:build"))
        finally:
            store.db.close()

    def test_customer_returns_uses_mold_repeat_lookback_days(self):
        store = Store(os.path.join(self.tmp, "lb.db"))
        try:
            pol = Policy(version="1.0.0")
            store.put("products", "p-60", {
                "product_id": "p-60", "run_id": "R1", "live_version": "1.0.0",
                "world": {"mcp_url": "http://x", "app_token": "t60"},
                "mold": {"repeat_lookback_days": 60},
            })
            store.put("versions:p-60", "1.0.0", {"policy": pol.to_dict(), "effective_at": None, "status": "live"})
            store.put("products", "p-def", {
                "product_id": "p-def", "run_id": "R1", "live_version": "1.0.0",
                "world": {"mcp_url": "http://x", "app_token": "t90"},
            })
            store.put("versions:p-def", "1.0.0", {"policy": pol.to_dict(), "effective_at": None, "status": "live"})

            w60 = FakeCustomToolWorld("helpdesk_get_ticket", "payments_get_order", "helpdesk_customer_returns",
                                      "payments_refund", "helpdesk_reply", "helpdesk_note", "helpdesk_set_status")
            w90 = FakeCustomToolWorld("helpdesk_get_ticket", "payments_get_order", "helpdesk_customer_returns",
                                      "payments_refund", "helpdesk_reply", "helpdesk_note", "helpdesk_set_status")
            desk = Desk(store)
            from harness import desk as deskmod
            with patch.object(deskmod, "WorldClient", side_effect=lambda url, tok, label="w": (w60 if tok == "t60" else w90)):
                desk.deliver({"product_id": "p-60", "request_id": "req-60", "kind": "ticket.created",
                              "virtual_now": "2026-12-14T10:00:00-05:00", "payload": {"ticket_id": "TK-1"}})
                desk.deliver({"product_id": "p-def", "request_id": "req-90", "kind": "ticket.created",
                              "virtual_now": "2026-12-14T10:00:00-05:00", "payload": {"ticket_id": "TK-1"}})

            ret60 = [args for tool, args in w60.calls if tool == "helpdesk_customer_returns"]
            ret90 = [args for tool, args in w90.calls if tool == "helpdesk_customer_returns"]
            self.assertEqual(len(ret60), 1)
            self.assertEqual(ret60[0]["days"], 60)
            self.assertEqual(len(ret90), 1)
            self.assertEqual(ret90[0]["days"], 90)
        finally:
            store.db.close()


if __name__ == "__main__":
    unittest.main()
