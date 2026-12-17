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


if __name__ == "__main__":
    unittest.main()
