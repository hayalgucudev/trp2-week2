import json
import os
import shutil
import tempfile
import time
import unittest
from decimal import Decimal as D


class DiscoveryQuestionBankTests(unittest.TestCase):
    def _run(self, world=None):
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
        args = {"order_id": "CC-1", "run_id": "R1", "kind": "new_product",
                "client_name": "c", "request_text": "build refund desk",
                "world": {"mcp_url": "synthetic://contract-check"},
                "virtual_now": "2026-12-14T06:00:00Z"}
        if world is None:
            f._run_new(key, "CC-1", args, "halden-test")
        else:
            # monkeypatch world client usage by calling _discover directly with fake factory client
            pass
        mold = s.get("molds", "halden-test")
        return td, old, mold, s, f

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

    def test_each_person_asked_more_than_three_and_no_repeats(self):
        from tests.fake_world import FakeWorld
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
            def tools(self): return {}
            def call(self, name, args=None, deadline=None):
                args=args or {}
                if name=='view':
                    return FakeWorld().t_view({})
                if name=='policy_list':
                    return FakeWorld().t_policy_list({})
                if name=='policy_read':
                    return FakeWorld().t_policy_read({})
                if name=='ask_person':
                    return FakeWorld().t_ask_person(args)
                raise Exception(name)
        answers, mold = f._discover(FC(), 'CC-1', {'run_id':'R1','request_text':'build'}, 'halden-test')
        try:
            by = {}
            for a in answers:
                by.setdefault(a['persona_id'] or a['persona'], []).append(a['question'])
            # each known person asked > 3
            self.assertTrue(by, 'no answers')
            for pid, qs in by.items():
                self.assertGreater(len(qs), 3, f'person {pid} asked only {len(qs)}')
                norm = [' '.join(q.lower().split()) for q in qs]
                self.assertEqual(len(norm), len(set(norm)), f'repeated question for {pid}')
            # no question text repeats globally
            all_norm = [' '.join(a['question'].lower().split()) for a in answers]
            self.assertEqual(len(all_norm), len(set(all_norm)))
        finally:
            self._restore(old, td, s)

    def test_no_broad_multi_topic_bank_question(self):
        from harness.questions import BANK
        bad = []
        for role, qs in BANK.items():
            for q in qs:
                l=q.lower()
                # broad/list-everything or multi-clause dumps
                if 'list every' in l or 'every return rule' in l:
                    bad.append((role,q))
                # heuristic: too many topic conjunctions
                topic_hits = sum(1 for t in ['approval', 'window', 'fee', 'shipping', 'tax', 'credit', 'exchange', 'signature', 'idempotency', '503', 'dispute', 'injury'] if t in l)
                if topic_hits > 2:
                    bad.append((role,q))
        self.assertEqual(bad, [], f'broad/multi-topic questions found: {bad[:3]}')

    def test_alternate_world_values_picked_up(self):
        from tests.fake_world import AlternateFakeWorld
        from harness.store import Store
        from harness.factory import Factory
        td = tempfile.mkdtemp()
        old = {k: os.environ.get(k) for k in ["DATA_DIR", "SIMHOURS_WORKDIR", "LEDGER_DIR"]}
        os.environ["DATA_DIR"] = td
        os.environ.pop("SIMHOURS_WORKDIR", None)
        os.environ.pop("LEDGER_DIR", None)
        s = Store(os.path.join(td, "state.db"))
        f = Factory(s)
        w = AlternateFakeWorld()
        class FC:
            def tools(self): return {}
            def call(self, name, args=None, deadline=None):
                args=args or {}
                out, _ = w.call(name, args)
                return out
        answers, mold = f._discover(FC(), 'CC-1', {'run_id':'R1','request_text':'build'}, 'halden-alt')
        try:
            pol = mold['policy']
            # alternate world says  limit,  label fee, 45 day window, holiday Jan 1-Mar 31
            self.assertEqual(str(pol['approval_limit']), '200')
            self.assertEqual(str(pol['label_fee']), '5')
            self.assertEqual(int(pol['return_window']), 45)
            self.assertEqual(int(pol.get('holiday_window') or 0), 45)
            self.assertEqual(tuple(pol.get('holiday_start') or []), (1, 1))
            self.assertEqual(tuple(pol.get('holiday_end') or []), (3, 31))
            # evidence cites conversation lines
            for d in mold.get('decisions', []):
                if d.get('field') in ('approval_limit','label_fee','return_window','holiday_window') and d.get('source')=='confirmed':
                    self.assertIn('conversations/', d.get('evidence',''))
                    self.assertIn('#Q', d.get('evidence',''))
        finally:
            self._restore(old, td, s)

    def test_unmodeled_rule_recorded_and_hand_to_person(self):
        from harness.policy import Case, Line, Policy, decide
        from datetime import date
        from decimal import Decimal
        # policy carries an unmodeled rule
        pol = Policy(unmodeled_rules=[{'rule':'refund sales tax only on Tuesdays','evidence':'conversations/p/R1.md#Q9'}])
        case = Case(today=date(2026,12,10), delivered=date(2026,12,1), line=Line('L1','Boots',Decimal('100')),
                    identified=True, unmodeled_rule='refund sales tax only on Tuesdays')
        dec = decide(case, pol)
        self.assertEqual(dec.action, 'hand_to_person')
        self.assertIn('unmodeled', dec.detail.lower())

    def test_duplicate_answers_recorded_once_not_reused(self):
        from harness.store import Store
        from harness.factory import Factory
        td = tempfile.mkdtemp()
        old = {k: os.environ.get(k) for k in ["DATA_DIR", "SIMHOURS_WORKDIR", "LEDGER_DIR"]}
        os.environ["DATA_DIR"] = td
        os.environ.pop("SIMHOURS_WORKDIR", None)
        os.environ.pop("LEDGER_DIR", None)
        s = Store(os.path.join(td, "state.db"))
        f = Factory(s)
        calls = []
        class FC:
            def tools(self): return {}
            def call(self, name, args=None, deadline=None):
                args=args or {}
                if name=='view':
                    return {"people":[{"id":"p1","role":"support team lead","display_name":"Ivy","suggested_questions":[]}]} 
                if name=='policy_list': return {"pages":[]}
                if name=='policy_read': return {"text":""}
                if name=='ask_person':
                    calls.append(args.get('question'))
                    # return same answer for every question
                    return {"answer":"Use 30 days for refunds. Day 0 is delivery."}
                raise Exception(name)
        answers, mold = f._discover(FC(), 'CC-1', {'run_id':'R1','request_text':'build'}, 'halden-dup')
        try:
            # all questions recorded
            self.assertGreater(len(answers), 3)
            dupes = [a for a in answers if a.get('duplicate_of_q')]
            self.assertTrue(dupes, 'expected duplicate answers marked')
            for a in dupes:
                self.assertEqual(a.get('note'), 'same answer as before')
                self.assertFalse(a.get('evidence_usable', True))
            # only first gets evidence_usable true among identical-answer group
            usable_same = [a for a in answers if a.get('answer')=='Use 30 days for refunds. Day 0 is delivery.' and a.get('evidence_usable')]
            self.assertEqual(len(usable_same), 1)
            # conversation file contains duplicate note
            conv = os.path.join(td, 'conversations', 'halden-dup', 'R1.md')
            with open(conv, encoding='utf-8') as fh: txt = fh.read()
            self.assertIn('same answer as before', txt)
        finally:
            self._restore(old, td, s)

    def test_round_robin_slow_personas_each_gets_five(self):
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
            def tools(self): return {}
            def call(self, name, args=None, deadline=None):
                args=args or {}
                if name=='view':
                    return {"people":[
                        {"id":"p-ops","role":"head of customer operations","display_name":"R","suggested_questions":[]},
                        {"id":"p-fin","role":"finance lead","display_name":"T","suggested_questions":[]},
                        {"id":"p-sup","role":"support team lead","display_name":"I","suggested_questions":[]},
                        {"id":"p-it","role":"IT","display_name":"S","suggested_questions":[]},
                    ]}
                if name=='policy_list': return {"pages":[]}
                if name=='policy_read': return {"text":""}
                if name=='ask_person':
                    time.sleep(0.05)  # slow persona
                    q=(args.get('question') or '').lower()
                    if 'approval limit' in q: return {"answer":"Approval limit is ."}
                    if 'return window' in q: return {"answer":"30 days for refunds."}
                    if 'label fee' in q: return {"answer":" label fee."}
                    if 'repeat returns' in q and 'how many' in q: return {"answer":"More than 3 returns."}
                    if 'lookback' in q: return {"answer":"90 days."}
                    if 'late returns' in q: return {"answer":"Until day 60 for credit or exchange."}
                    if 'signature' in q: return {"answer":"Signed Halden Trail Support."}
                    return {"answer":"Yes."}
                raise Exception(name)
        answers, mold = f._discover(FC(), 'CC-1', {'run_id':'R1','request_text':'build'}, 'halden-rr')
        try:
            by = {}
            for a in answers:
                by.setdefault(a.get('persona_id') or a.get('persona'), 0)
                by[a.get('persona_id') or a.get('persona')] += 1
            self.assertEqual(set(by.keys()), {'p-ops','p-fin','p-sup','p-it'})
            for pid_, n in by.items():
                self.assertGreaterEqual(n, 5, f'{pid_} got only {n} questions')
        finally:
            self._restore(old, td, s)

    def test_discovery_finishes_when_persona_never_answers(self):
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
            def tools(self): return {}
            def call(self, name, args=None, deadline=None):
                args=args or {}
                if name=='view':
                    return {"people":[{"id":"p1","role":"finance lead","display_name":"T","suggested_questions":[]},
                                      {"id":"p2","role":"support team lead","display_name":"I","suggested_questions":[]}]} 
                if name=='policy_list': return {"pages":[]}
                if name=='policy_read': return {"text":""}
                if name=='ask_person':
                    raise TimeoutError('no answer')
                raise Exception(name)
        t0=time.time()
        answers, mold = f._discover(FC(), 'CC-1', {'run_id':'R1','request_text':'build'}, 'halden-timeout')
        dt=time.time()-t0
        try:
            self.assertLess(dt, 30.0, f'discovery took too long: {dt}s')
            self.assertTrue(mold.get('policy'))
            # answers were still recorded (as no-answer entries)
            self.assertGreater(len(answers), 0)
        finally:
            self._restore(old, td, s)

    def test_larkspur_roles_map_and_questions_are_valid(self):
        import re
        from harness.factory import Factory, role_key
        from harness.questions import BANK, questions_for_role
        from harness.store import Store

        # Halden roles remain intact
        self.assertEqual(role_key({"role": "head of customer operations"}), "ops")
        self.assertEqual(role_key({"role": "finance lead"}), "finance")
        self.assertEqual(role_key({"role": "support team lead"}), "support")
        self.assertEqual(role_key({"role": "IT"}), "it")

        # Larkspur roles map distinctly and do not fall through to ops
        self.assertEqual(role_key({"role": "customer care lead", "display_name": "Roisin"}), "care")
        self.assertEqual(role_key({"role": "kitchen operations", "display_name": "Declan"}), "kitchen")
        self.assertEqual(role_key({"role": "accounts", "display_name": "Aoife"}), "accounts")
        self.assertEqual(role_key({"role": "account manager", "display_name": "Tomas"}), "account_manager")

        for rname in ("care", "kitchen", "accounts", "account_manager"):
            qs = questions_for_role(rname)
            self.assertGreaterEqual(len(qs), 3)
            for q in qs:
                self.assertLess(len(q), 200)
                self.assertTrue(q.endswith("?"), q)
                self.assertEqual(q.count("?"), 1, q)
                self.assertIsNone(re.search(r"[.;!]", q), q)

        # Discovery asks each Larkspur persona their domain questions
        td = tempfile.mkdtemp()
        old = {k: os.environ.get(k) for k in ["DATA_DIR", "SIMHOURS_WORKDIR", "LEDGER_DIR"]}
        os.environ["DATA_DIR"] = td
        os.environ.pop("SIMHOURS_WORKDIR", None)
        os.environ.pop("LEDGER_DIR", None)
        s = Store(os.path.join(td, "state.db"))
        f = Factory(s)

        class FC:
            def tools(self): return {}

            def call(self, name, args=None, deadline=None):
                args = args or {}
                if name == "view":
                    return {"people": [
                        {"id": "roisin", "role": "customer care lead", "display_name": "Roisin", "suggested_questions": []},
                        {"id": "declan", "role": "kitchen operations", "display_name": "Declan", "suggested_questions": []},
                        {"id": "aoife", "role": "accounts", "display_name": "Aoife", "suggested_questions": []},
                        {"id": "tomas", "role": "account manager", "display_name": "Tomas", "suggested_questions": []},
                    ]}
                if name == "policy_list":
                    return {"pages": []}
                if name == "policy_read":
                    return {"text": ""}
                if name == "ask_person":
                    return {"answer": f"Answer for: {args.get('question', '')}"}
                raise Exception(name)

        answers, _ = f._discover(FC(), "L-1", {"run_id": "R1", "request_text": "build"}, "larkspur-test")
        try:
            by_pid = {}
            for a in answers:
                by_pid.setdefault(a["persona_id"], []).append(a["question"])
            self.assertEqual(set(by_pid.keys()), {"roisin", "declan", "aoife", "tomas"})
            self.assertTrue(any("allergen" in q.lower() for q in by_pid["roisin"]))
            self.assertTrue(any("irish time" in q.lower() for q in by_pid["declan"]))
            self.assertTrue(any("approval limit" in q.lower() for q in by_pid["aoife"]))
            self.assertTrue(any("invoice dispute" in q.lower() for q in by_pid["tomas"]))
        finally:
            self._restore(old, td, s)


if __name__ == '__main__':
    unittest.main()
