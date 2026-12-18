import json
import os
import shutil
import tempfile
import unittest


class MoldDiscoveryTests(unittest.TestCase):
    def _run_factory(self):
        from harness.store import Store
        from harness.factory import Factory
        td = tempfile.mkdtemp()
        old = {k: os.environ.get(k) for k in ["DATA_DIR", "SIMHOURS_WORKDIR", "LEDGER_DIR"]}
        os.environ["DATA_DIR"] = td
        os.environ.pop("SIMHOURS_WORKDIR", None)
        os.environ.pop("LEDGER_DIR", None)
        s = Store(os.path.join(td, "state.db"))
        key = "R1:CC-1"
        s.put("orders", key, {"order_id": "CC-1", "run_id": "R1", "kind": "new_product",
                              "product_id": "halden-test", "state": "queued", "stage": "accepted",
                              "note": "", "release": None, "request_text": "build refund desk",
                              "virtual_now": "2026-12-14T06:00:00Z", "response": {}})
        f = Factory(s)
        f._run_new(key, "CC-1", {"order_id": "CC-1", "run_id": "R1", "kind": "new_product",
                                 "client_name": "c", "request_text": "build refund desk",
                                 "world": {"mcp_url": "synthetic://contract-check"},
                                 "virtual_now": "2026-12-14T06:00:00Z"}, "halden-test")
        mold = s.get("molds", "halden-test")
        return td, old, mold, s

    def _restore(self, old, td, s):
        try:
            s.db.close()
        except Exception:
            pass
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(td, ignore_errors=True)

    def test_questions_not_repeated(self):
        td, old, mold, s = self._run_factory()
        try:
            qs = [a["question"] for a in mold["answers"]]
            norm = [" ".join(q.lower().split()) for q in qs]
            self.assertEqual(len(norm), len(set(norm)), "repeated question found")
        finally:
            self._restore(old, td, s)

    def test_every_mold_decision_has_evidence(self):
        td, old, mold, s = self._run_factory()
        try:
            decisions = mold.get("decisions") or []
            self.assertTrue(decisions, "mold has no decisions")
            for d in decisions:
                self.assertTrue(d.get("field"))
                self.assertIn(d.get("source"), ("confirmed", "default"))
                ev = d.get("evidence") or ""
                self.assertTrue(ev, f"decision missing evidence: {d}")
                # evidence must point to a conversation line/file
                self.assertIn("conversations/", ev)
                if d["source"] == "default":
                    self.assertTrue(d.get("why"), f"default missing why: {d}")
            # every default decision is marked DEFAULT in MOLD.md
            with open(os.path.join(td, "products", "halden-test", "MOLD.md"), encoding="utf-8") as f:
                md = f.read()
            for d in decisions:
                if d["source"] == "default":
                    self.assertIn(f"DEFAULT:", md)
                    self.assertIn(d["field"], md)
                    self.assertIn(d["why"], md)
        finally:
            self._restore(old, td, s)

    def test_mold_has_confirmed_and_default_evidence(self):
        td, old, mold, s = self._run_factory()
        try:
            # in synthetic (no live world) our discovery should record defaults with why
            defaults = mold.get("defaults") or []
            self.assertTrue(defaults)
            for d in defaults:
                self.assertEqual(d.keys() & {"field", "value", "why"}, {"field", "value", "why"})
                self.assertTrue(d["why"])
            # conversation file exists
            conv = os.path.join(td, "conversations", "halden-test", "R1.md")
            self.assertTrue(os.path.exists(conv))
            with open(conv, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("## Q1", text)
        finally:
            self._restore(old, td, s)

    def test_world_tools_inventory_grouped_and_unmapped_marked(self):
        from harness.store import Store
        from harness.factory import Factory
        td = tempfile.mkdtemp()
        old = {k: os.environ.get(k) for k in ["DATA_DIR", "SIMHOURS_WORKDIR", "LEDGER_DIR"]}
        os.environ["DATA_DIR"] = td
        os.environ.pop("SIMHOURS_WORKDIR", None)
        os.environ.pop("LEDGER_DIR", None)
        s = Store(os.path.join(td, "state.db"))
        f = Factory(s)

        class FC:
            def tools(self):
                return {
                    "helpdesk_get_ticket": {},
                    "orders_lookup": {},
                    "subscription_skip": {},
                    "payments_refund": {},
                    "teamchat_request_approval": {},
                    "policy_read": {},
                    "kitchen_packing_report": {},
                    "custom_weather_ping": {},
                }

            def call(self, name, args=None, deadline=None):
                if name == "view":
                    return {"people": [{"id": "p1", "role": "customer care lead", "display_name": "Roisin", "suggested_questions": []}]}
                if name == "policy_list":
                    return {"pages": []}
                if name == "policy_read":
                    return {"text": ""}
                if name == "ask_person":
                    return {"answer": "Yes."}
                raise RuntimeError(name)

        _, mold = f._discover(FC(), "L-1", {"run_id": "R1", "request_text": "build"}, "larkspur-tools")
        try:
            wt = mold.get("world_tools") or {}
            for p in ("helpdesk_", "orders_", "subscription_", "payments_", "teamchat_", "policy_", "kitchen_", "other"):
                self.assertIn(p, wt)
            self.assertEqual([e["name"] for e in wt["helpdesk_"]], ["helpdesk_get_ticket"])
            self.assertEqual(wt["helpdesk_"][0]["status"], "mapped")
            self.assertEqual(wt["subscription_"], [{"name": "subscription_skip", "role": "unmapped", "status": "unmapped"}])
            self.assertEqual(wt["kitchen_"], [{"name": "kitchen_packing_report", "role": "unmapped", "status": "unmapped"}])
            self.assertEqual(wt["orders_"], [{"name": "orders_lookup", "role": "unmapped", "status": "unmapped"}])
            self.assertEqual(wt["policy_"], [{"name": "policy_read", "role": "unmapped", "status": "unmapped"}])
            self.assertEqual(wt["other"], [{"name": "custom_weather_ping", "role": "unmapped", "status": "unmapped"}])

            tools_dec = next(d for d in mold["decisions"] if d["field"] == "tools")
            self.assertNotIn("subscription_skip", tools_dec.get("quote", ""))
            self.assertNotIn("kitchen_packing_report", tools_dec.get("quote", ""))

            f._write_mold_files("larkspur-tools", mold)
            with open(os.path.join(td, "products", "larkspur-tools", "MOLD.md"), encoding="utf-8") as mf:
                md = mf.read()
            self.assertIn("## World tools inventory", md)
            self.assertIn("`subscription_skip` -> unmapped (not used)", md)
            self.assertIn("`kitchen_packing_report` -> unmapped (not used)", md)
        finally:
            self._restore(old, td, s)

    def test_larkspur_signature_confirmed_and_neutral_default(self):
        from unittest.mock import patch
        from harness import desk as desk_mod
        from harness.desk import Desk
        from harness.factory import Factory
        from harness.policy import Policy
        from harness.store import Store

        def run_case(sig_answer: str | None, pid: str):
            td = tempfile.mkdtemp()
            old = {k: os.environ.get(k) for k in ["DATA_DIR", "SIMHOURS_WORKDIR", "LEDGER_DIR"]}
            os.environ["DATA_DIR"] = td
            os.environ.pop("SIMHOURS_WORKDIR", None)
            os.environ.pop("LEDGER_DIR", None)
            s = Store(os.path.join(td, "state.db"))
            f = Factory(s)

            class _FC:
                def tools(self): return {}

                def call(self, name, args=None, deadline=None):
                    args = args or {}
                    if name == "view":
                        return {"people": [{"id": "roisin", "role": "customer care lead", "display_name": "Roisin", "suggested_questions": []}]}
                    if name == "policy_list":
                        return {"pages": []}
                    if name == "policy_read":
                        return {"text": ""}
                    if name == "ask_person":
                        q = (args.get("question") or "").lower()
                        if "signed with" in q:
                            return {"answer": sig_answer} if sig_answer is not None else {"answer": "No specific preference."}
                        return {"answer": "Yes."}
                    raise RuntimeError(name)

            _, mold = f._discover(_FC(), "L-1", {"run_id": "R1", "request_text": "meal-kit desk"}, pid)
            try:
                f._write_mold_files(pid, mold)
                with open(os.path.join(td, "products", pid, "MOLD.md"), encoding="utf-8") as mf:
                    mold_md = mf.read()

                pol = Policy.from_dict(mold)
                s.put("products", pid, {
                    "product_id": pid, "run_id": "R1", "live_version": "1.0.0",
                    "world": {"mcp_url": "http://127.0.0.1:9/mcp", "app_token": "tok"},
                    "mold": mold,
                })
                s.put(f"versions:{pid}", "1.0.0", {"policy": pol.to_dict(), "effective_at": None, "status": "live"})

                replies = []

                class _DeskW:
                    def call(self, tool, args=None, deadline=None):
                        args = args or {}
                        if tool == "helpdesk_get_ticket":
                            return {"ticket": {"id": "TK-1", "email": "a@example.com", "order_id": "O-1"},
                                    "text": "Please skip my next box."}
                        if tool == "helpdesk_reply":
                            replies.append(args)
                            return {"ok": True}
                        return {"ok": True}

                with patch.object(desk_mod, "WorldClient", return_value=_DeskW()):
                    Desk(s).deliver({
                        "product_id": pid, "request_id": "req-1", "kind": "ticket.created",
                        "virtual_now": "2026-12-14T10:00:00-05:00", "payload": {"ticket_id": "TK-1"},
                    })
                return mold, mold_md, replies
            finally:
                self._restore(old, td, s)

        mold_c, md_c, rep_c = run_case("Larkspur Pantry Care", "larkspur-confirmed")
        self.assertEqual(mold_c["policy"]["signature"], "Larkspur Pantry Care")
        self.assertTrue(any(d["field"] == "signature" and d["source"] == "confirmed" for d in mold_c["decisions"]))
        self.assertFalse(any(d["field"] == "signature" for d in mold_c["defaults"]))
        self.assertEqual(len(rep_c), 1)
        self.assertTrue(rep_c[0]["message"].endswith("\n\nLarkspur Pantry Care"))
        self.assertNotIn("Halden", rep_c[0]["message"])
        self.assertNotIn("Halden", md_c)

        mold_d, md_d, rep_d = run_case(None, "larkspur-default")
        self.assertEqual(mold_d["policy"]["signature"], "Customer Support")
        self.assertTrue(any(d["field"] == "signature" and d["source"] == "default" for d in mold_d["decisions"]))
        self.assertTrue(any(d["field"] == "signature" and d["value"] == "Customer Support" for d in mold_d["defaults"]))
        self.assertIn("DEFAULT: signature", md_d)
        self.assertEqual(len(rep_d), 1)
        self.assertTrue(rep_d[0]["message"].endswith("\n\nCustomer Support"))
        self.assertNotIn("Halden", rep_d[0]["message"])
        self.assertNotIn("Halden", md_d)


if __name__ == "__main__":
    unittest.main()
