import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.request
from unittest.mock import patch

from harness.policy import Policy
from harness.store import Store


class _BrokenOrderWorld:
    def __init__(self, *, get_order_ret=None, find_orders_ret=None, err=None, has_order_id=True):
        self.get_order_ret = get_order_ret
        self.find_orders_ret = find_orders_ret
        self.err = err
        self.has_order_id = has_order_id
        self.statuses = []
        self.refunds = []
        self.notes = []

    def call(self, tool, args=None, deadline=None):
        args = args or {}
        if tool == "helpdesk_get_ticket":
            t = {"id": "TK-1", "email": "ada@example.com"}
            if self.has_order_id:
                t["order_id"] = "ORD-1"
            return {"ticket": t, "text": "Please refund my Trail Pack."}
        if tool == "payments_get_order":
            if self.err is not None:
                raise self.err
            return self.get_order_ret
        if tool == "payments_find_orders":
            if self.err is not None:
                raise self.err
            return self.find_orders_ret
        if tool == "payments_refund":
            self.refunds.append(args)
            return {"ok": True}
        if tool == "helpdesk_note":
            self.notes.append(args)
            return {"ok": True}
        if tool == "helpdesk_set_status":
            self.statuses.append(args)
            return {"ok": True}
        if tool == "helpdesk_reply":
            return {"ok": True}
        raise RuntimeError(tool)


class DeskResilienceAndScoutingTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.old = {k: os.environ.get(k) for k in (
            "DATA_DIR", "LEDGER_DIR", "SIMHOURS_WORKDIR",
            "SIMHOURS_SIGNING_SECRET", "SIMHOURS_SECRET",
            "SIMHOURS_MODEL_API_KEY", "HARNESS_MODEL_API_KEY",
        )}
        os.environ["DATA_DIR"] = self.td
        os.environ.pop("LEDGER_DIR", None)
        os.environ.pop("SIMHOURS_WORKDIR", None)

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.td, ignore_errors=True)

    def _setup_desk(self, app_token="tok-app-123456", webhook_secret="whsec_fakewebhooksecret123"):
        from harness.desk import Desk
        s = Store(os.path.join(self.td, "desk.db"))
        s.put("products", "p1", {
            "product_id": "p1", "run_id": "R1", "live_version": "1.0.0",
            "world": {"mcp_url": "http://127.0.0.1:9/mcp", "app_token": app_token, "webhook_secret": webhook_secret},
        })
        s.put("versions:p1", "1.0.0", {"policy": Policy(version="1.0.0").to_dict(), "effective_at": None, "status": "live"})
        return s, Desk(s)

    def test_order_lookup_bad_shapes_and_tool_errors_hand_to_person(self):
        from harness import desk as desk_mod
        from harness.world import WorldError

        scenarios = [
            ("order_garbage", {"get_order_ret": "not-an-order-garbage", "has_order_id": True}),
            ("order_empty_dict", {"get_order_ret": {}, "has_order_id": True}),
            ("order_list", {"get_order_ret": [{"order_id": "ORD-1"}], "has_order_id": True}),
            ("order_tool_error", {"err": WorldError("unknown_tool: payments_get_order"), "has_order_id": True}),
            ("customer_garbage", {"find_orders_ret": "garbage-string", "has_order_id": False}),
            ("customer_empty_dict", {"find_orders_ret": {}, "has_order_id": False}),
            ("customer_list", {"find_orders_ret": [{"order_id": "ORD-1"}], "has_order_id": False}),
            ("customer_tool_error", {"err": RuntimeError("lookup exploded"), "has_order_id": False}),
        ]
        for idx, (label, kw) in enumerate(scenarios, 1):
            with self.subTest(case=label):
                w = _BrokenOrderWorld(**kw)
                s, d = self._setup_desk()
                try:
                    with patch.object(desk_mod, "WorldClient", return_value=w):
                        res = d.deliver({
                            "product_id": "p1", "request_id": f"req-{idx}", "kind": "ticket.created",
                            "virtual_now": "2026-12-14T10:00:00-05:00",
                            "payload": {"ticket_id": f"T-{idx}"},
                        })
                    self.assertEqual(res["status"], "handled")
                    self.assertIn("Handed to a person:", res["summary"])
                    self.assertEqual(w.refunds, [])
                    self.assertEqual(w.statuses[-1]["status"], "with_person")
                finally:
                    s.db.close()

    def test_valid_signed_delivery_with_failing_lookup_never_returns_5xx(self):
        from http.server import HTTPServer
        from harness import desk as desk_mod
        from harness import server as srv_mod
        from harness.world import WorldError

        os.environ["SIMHOURS_SIGNING_SECRET"] = "fake-signing-secret-xyz"
        srv_mod.init_state()
        srv_mod.STORE.put("products", "p1", {
            "product_id": "p1", "run_id": "R1", "live_version": "1.0.0",
            "world": {"mcp_url": "http://127.0.0.1:9/mcp", "app_token": "tok-live-secret-999"},
        })
        srv_mod.STORE.put("versions:p1", "1.0.0", {
            "policy": Policy(version="1.0.0").to_dict(), "effective_at": None, "status": "live",
        })
        w = _BrokenOrderWorld(err=WorldError("order tool failed"), has_order_id=True)
        srv = HTTPServer(("127.0.0.1", 0), srv_mod.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            body = json.dumps({
                "product_id": "p1", "request_id": "signed-fail-1", "kind": "ticket.created",
                "virtual_now": "2026-12-14T10:00:00-05:00", "payload": {"ticket_id": "T-500"},
            }).encode("utf-8")
            headers = {"Content-Type": "application/json", **srv_mod.sign("fake-signing-secret-xyz", body)}
            req = urllib.request.Request(
                f"http://127.0.0.1:{srv.server_address[1]}/deliver", data=body, method="POST", headers=headers,
            )
            with patch.object(desk_mod, "WorldClient", return_value=w):
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    out = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(out["status"], "handled")
            self.assertIn("Handed to a person:", out["summary"])
            self.assertEqual(w.refunds, [])
        finally:
            srv.shutdown()
            srv.server_close()
            try:
                srv_mod.STORE.db.close()
            except Exception:
                pass

    def test_scouting_captures_safe_payload_and_500_char_results_without_env_secrets(self):
        from harness import desk as desk_mod

        fake_sign = "FAKE_ENV_SIGN_SECRET_ABC123"
        fake_model_key = "FAKE_ENV_MODEL_KEY_DEF456"
        fake_app_tok = "FAKE_WORLD_APP_TOKEN_GHI789"
        fake_hook_sec = "whsec_FAKEHOOKSECRETJKL012"
        os.environ["SIMHOURS_SIGNING_SECRET"] = fake_sign
        os.environ["SIMHOURS_MODEL_API_KEY"] = fake_model_key

        long_name = "Trail Pack " + ("X" * 700)

        class _ScoutWorld:
            def call(self, tool, args=None, deadline=None):
                if tool == "helpdesk_get_ticket":
                    return {
                        "ticket": {"id": "TK-9", "order_id": "ORD-9", "email": "ada@example.com"},
                        "text": "Please skip my next box.",
                        "app_token": fake_app_tok,
                    }
                if tool == "helpdesk_note":
                    return {"ok": True, "detail": "Y" * 700 + f" {fake_sign} {fake_model_key}"}
                return {"ok": True}

        s, d = self._setup_desk(app_token=fake_app_tok, webhook_secret=fake_hook_sec)
        try:
            with patch.object(desk_mod, "WorldClient", return_value=_ScoutWorld()):
                res = d.deliver({
                    "product_id": "p1", "request_id": "req-scout-1", "kind": "ticket.created",
                    "virtual_now": "2026-12-14T10:00:00-05:00",
                    "payload": {
                        "ticket_id": "TK-9",
                        "text": f"Please skip my next box {long_name[:60]}",
                        "app_token": fake_app_tok,
                        "webhook_secret": fake_hook_sec,
                        "headers": {"Authorization": f"Bearer {fake_sign}"},
                    },
                })
            self.assertEqual(res["status"], "handled")
        finally:
            s.db.close()

        cap_path = os.path.join(self.td, "capture.jsonl")
        with open(cap_path, encoding="utf-8") as cf:
            raw_cap = cf.read()
        for secret_val in (fake_sign, fake_model_key, fake_app_tok, fake_hook_sec):
            self.assertNotIn(secret_val, raw_cap)

        rows = [json.loads(line) for line in raw_cap.splitlines() if line.strip()]
        scout_rows = [r for r in rows if r.get("event") == "ticket_scout"]
        self.assertEqual(len(scout_rows), 1)
        scout = scout_rows[0]
        self.assertEqual(scout["ticket_id"], "TK-9")
        self.assertIn("helpdesk_get_ticket", scout["tools_called"])
        self.assertNotIn("headers", scout["payload"])
        self.assertNotIn("app_token", scout["payload"])
        self.assertNotIn("webhook_secret", scout["payload"])
        for tr in scout["tool_results"]:
            self.assertLessEqual(len(tr["result"]), 500)

    def test_schedule_packing_report_noop_writes_capture_row(self):
        s, d = self._setup_desk()
        try:
            res = d.deliver({
                "product_id": "p1",
                "request_id": "sched-1",
                "kind": "schedule.packing_report",
                "virtual_now": "2026-12-21T09:00:00+00:00",
                "payload": {"cutoff": "2026-12-20T18:00:00+00:00", "kitchen_window": "mon_am"},
            })
            self.assertEqual(res["status"], "handled")
        finally:
            s.db.close()

        cap_path = os.path.join(self.td, "capture.jsonl")
        with open(cap_path, encoding="utf-8") as cf:
            rows = [json.loads(line) for line in cf if line.strip()]
        sched_rows = [r for r in rows if r.get("event") == "schedule_packing_report"]
        self.assertEqual(len(sched_rows), 1)
        self.assertEqual(sched_rows[0]["kind"], "schedule.packing_report")
        self.assertEqual(sched_rows[0]["payload"]["kitchen_window"], "mon_am")

    def test_unrecognised_request_tickets_hand_to_person_and_never_refund(self):
        from harness import desk as desk_mod

        no_request_tickets = [
            "Can I move my delivery to Thursday?",
            "Please put my account on hold for two weeks",
            "What time does my box arrive?",
            "Please skip next Friday's box",
        ]
        for idx, text in enumerate(no_request_tickets, 1):
            with self.subTest(ticket=text):
                class _W:
                    def __init__(self, body):
                        self.body = body
                        self.refunds = []
                        self.notes = []
                        self.statuses = []

                    def call(self, tool, args=None, deadline=None):
                        args = args or {}
                        if tool == "helpdesk_get_ticket":
                            return {"ticket": {"id": f"NR-{idx}", "email": "a@example.com", "order_id": "O-1"}, "text": self.body}
                        if tool == "payments_get_order":
                            return {"order_id": "O-1", "customer": "c1", "delivered_at": "2026-12-10",
                                    "lines": [{"line_id": "L1", "name": "Meal Box", "paid": 5000}]}
                        if tool == "helpdesk_customer_returns":
                            return {"count": 0}
                        if tool.startswith("payments_"):
                            self.refunds.append((tool, args))
                            return {"ok": True}
                        if tool == "helpdesk_note":
                            self.notes.append(args)
                            return {"ok": True}
                        if tool == "helpdesk_set_status":
                            self.statuses.append(args)
                            return {"ok": True}
                        return {"ok": True}

                w = _W(text)
                s, d = self._setup_desk()
                try:
                    with patch.object(desk_mod, "WorldClient", return_value=w):
                        res = d.deliver({
                            "product_id": "p1", "request_id": f"nr-{idx}", "kind": "ticket.created",
                            "virtual_now": "2026-12-14T10:00:00-05:00", "payload": {"ticket_id": f"NR-{idx}"},
                        })
                    self.assertEqual(res["status"], "handled")
                    self.assertIn("no recognised request", res["summary"])
                    self.assertEqual(w.refunds, [])
                    self.assertEqual(w.statuses[-1]["status"], "with_person")
                    self.assertTrue(any("no recognised request" in n.get("note", "") for n in w.notes))
                finally:
                    s.db.close()

        # Missing broccoli has missing_parts=True -> recognised as R7 missing parts
        class _BroccoliW:
            def __init__(self):
                self.refunds = []
                self.statuses = []

            def call(self, tool, args=None, deadline=None):
                args = args or {}
                if tool == "helpdesk_get_ticket":
                    return {"ticket": {"id": "NR-5", "email": "a@example.com", "order_id": "O-1"},
                            "text": "My broccoli was missing from the box"}
                if tool == "payments_get_order":
                    return {"order_id": "O-1", "customer": "c1", "delivered_at": "2026-12-10",
                            "lines": [{"line_id": "L1", "name": "Meal Box", "paid": 5000}]}
                if tool == "helpdesk_customer_returns":
                    return {"count": 0}
                if tool == "payments_refund":
                    self.refunds.append(args)
                    return {"ok": True}
                if tool == "helpdesk_set_status":
                    self.statuses.append(args)
                    return {"ok": True}
                return {"ok": True}

        bw = _BroccoliW()
        s, d = self._setup_desk()
        try:
            with patch.object(desk_mod, "WorldClient", return_value=bw):
                res = d.deliver({
                    "product_id": "p1", "request_id": "nr-5", "kind": "ticket.created",
                    "virtual_now": "2026-12-14T10:00:00-05:00", "payload": {"ticket_id": "NR-5"},
                })
            self.assertEqual(res["status"], "handled")
            self.assertEqual(bw.statuses[-1]["status"], "solved")
            self.assertEqual(len(bw.refunds), 1)
            self.assertEqual(bw.refunds[0]["amount"], 3450)
        finally:
            s.db.close()

    def test_deliver_last_resort_exception_reports_not_processed_not_handed(self):
        s, d = self._setup_desk()
        try:
            with patch.object(d, "_process", side_effect=RuntimeError("unexpected crash")):
                res = d.deliver({
                    "product_id": "p1", "request_id": "err-last-1", "kind": "ticket.created",
                    "virtual_now": "2026-12-14T10:00:00-05:00", "payload": {"ticket_id": "TE-1"},
                })
            self.assertEqual(res["status"], "handled")
            self.assertEqual(
                res["summary"],
                "Not processed (internal error: RuntimeError). No action was taken; a person needs to look at this ticket.",
            )
            self.assertNotIn("Handed to a person", res["summary"])
        finally:
            s.db.close()

    def test_get_ticket_non_list_replies_ignored_processes_normally(self):
        from harness import desk as desk_mod

        def run_with_replies(replies_val, req_id, ticket_id):
            class _RepW:
                def __init__(self):
                    self.refunds = []
                    self.statuses = []

                def call(self, tool, args=None, deadline=None):
                    args = args or {}
                    if tool == "helpdesk_get_ticket":
                        resp = {
                            "ticket": {"id": ticket_id, "email": "a@example.com", "order_id": "O-1"},
                            "text": "Returning the rain jacket from O-1, unused.",
                        }
                        if replies_val is not None:
                            resp["replies"] = replies_val
                        return {"ok": True, "data": {"status": "ok", "response": resp}}
                    if tool == "payments_get_order":
                        return {"order_id": "O-1", "customer": "c1", "delivered_at": "2026-12-10",
                                "lines": [{"line_id": "L1", "name": "Rain jacket", "paid": 10000}]}
                    if tool == "helpdesk_customer_returns":
                        return {"count": 0}
                    if tool == "payments_refund":
                        self.refunds.append(args)
                        return {"ok": True}
                    if tool == "helpdesk_set_status":
                        self.statuses.append(args)
                        return {"ok": True}
                    return {"ok": True}

            w = _RepW()
            s, d = self._setup_desk()
            try:
                with patch.object(desk_mod, "WorldClient", return_value=w):
                    res = d.deliver({
                        "product_id": "p1", "request_id": req_id, "kind": "ticket.created",
                        "virtual_now": "2026-12-14T10:00:00-05:00", "payload": {"ticket_id": ticket_id},
                    })
                return res, w.refunds, w.statuses
            finally:
                s.db.close()

        base_res, base_ref, base_st = run_with_replies(None, "rep-none", "TK-REP-0")
        for idx, bad_replies in enumerate((3, {"count": 3}, "3"), 1):
            with self.subTest(replies=bad_replies):
                r, ref, st = run_with_replies(bad_replies, f"rep-bad-{idx}", f"TK-REP-{idx}")
                self.assertEqual(r["status"], base_res["status"])
                self.assertEqual(r["summary"], base_res["summary"])
                self.assertEqual(ref[0]["amount"], base_ref[0]["amount"])
                self.assertEqual(st[-1]["status"], base_st[-1]["status"])
                self.assertEqual(st[-1]["status"], "solved")

    def test_return_intent_does_not_alter_classify_and_allows_halden_returns(self):
        from harness.intent import classify, return_intent
        for txt in (
            "Returning the day pack from HO-112, unused.",
            "Can I send back the trucker hat from HO-133? Don't like the colour.",
            "Please exchange this jacket.",
            "Can I get store credit or credit instead?",
        ):
            self.assertTrue(return_intent(txt), txt)
        self.assertIsNone(classify("Returning the day pack from HO-112, unused.")["wants"])
        self.assertFalse(return_intent("Charge my credit card for next week."))
        self.assertFalse(return_intent("Can I move my delivery to Thursday?"))


if __name__ == "__main__":
    unittest.main()
