"""Outages inside 'ok':true envelopes, missing data and repeat returns (R11)."""
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness import desk as deskmod
from harness.desk import Desk, Ctx, parse_returns_count, unwrap
from harness.policy import POLICY_V1
from harness.store import Store
from harness.world import WorldClient, WorldUnavailable

FIX = Path(__file__).parent / 'fixtures'

# Exact outage envelope shape recorded for TK-122 in data/capture.jsonl.
TK122_OUTAGE = {
    "ok": True,
    "data": {"status": "unavailable", "replayed": False,
             "response": {"error": "service_unavailable", "status": 503},
             "tool": "helpdesk_get_ticket"},
    "error": None, "grade": None,
}
TK122_GOOD = {
    "ok": True,
    "data": {"status": "ok", "replayed": False,
             "response": {"text": "Returning the softshell vest from HO-122, unused.",
                          "ticket": {"id": "TK-122", "email": "uma.young@example.com",
                                     "order_id": "HO-122"}},
             "tool": "helpdesk_get_ticket"},
    "error": None, "grade": None,
}


class ScriptWorld(WorldClient):
    """WorldClient with scripted MCP results; no HTTP and no real waiting."""
    def __init__(self, results):
        self.url, self.token, self.label = 'http://x', 't', 'test'
        self._rpc_id, self._schemas, self._initialized = 0, {}, True
        self.results = list(results)
        self.calls = []

    def _rpc(self, method, params=None):
        self.calls.append((method, params))
        if method == 'tools/call':
            return self.results.pop(0)
        return {}


def mcp(payload):
    return {"structuredContent": payload}


class OutageTests(unittest.TestCase):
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

    def test_tk122_outage_envelope_is_retried_then_good_answer_returned(self):
        w = ScriptWorld([mcp(TK122_OUTAGE), mcp(TK122_GOOD)])
        with patch('harness.world.time.sleep'):
            out = w.call('helpdesk_get_ticket', {'ticket_id': 'TK-122'}, time.time() + 30)
        self.assertEqual(out.get('text'), TK122_GOOD['data']['response']['text'])
        calls = [p for m, p in w.calls if m == 'tools/call']
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]['arguments'], {'ticket_id': 'TK-122'})

    def test_mutating_call_outage_is_retried_not_recorded_as_done(self):
        reply_ok = {"ok": True, "data": {"status": "ok", "replayed": False,
                                         "response": {"ok": True, "reply_no": 1},
                                         "tool": "helpdesk_reply"}, "error": None}
        out_envelope = dict(TK122_OUTAGE, tool='helpdesk_reply')
        w = ScriptWorld([mcp(out_envelope), mcp(reply_ok)])
        with patch('harness.world.time.sleep'):
            out = w.call('helpdesk_reply', {'ticket_id': 'TK-122', 'message': 'hi'}, time.time() + 30)
        self.assertEqual(unwrap(out), {'ok': True, 'reply_no': 1})
        self.assertEqual(len([p for m, p in w.calls if m == 'tools/call']), 2)

        # At the desk layer a failed write must never enter the actions table.
        class FailingWorld:
            def call(self, tool, args, deadline=None):
                raise WorldUnavailable(TK122_OUTAGE)

        store = Store(':memory:')
        desk = Desk(store)
        ctx = SimpleNamespace(pid='p1', world=FailingWorld(), deadline=time.time() + 10)
        with self.assertRaises(WorldUnavailable):
            desk.act(ctx, 'helpdesk_reply', {'ticket_id': 'TK-122', 'message': 'hi'}, 'TK-122:reply')
        self.assertIsNone(store.get('actions', 'p1:TK-122:reply'))

        ctx.world = SimpleNamespace(call=lambda tool, args, deadline=None: {'ok': True})
        desk.act(ctx, 'helpdesk_reply', {'ticket_id': 'TK-122', 'message': 'hi'}, 'TK-122:reply')
        self.assertIsNotNone(store.get('actions', 'p1:TK-122:reply'))

    def test_empty_ticket_text_defers_and_logs_missing_data(self):
        class EmptyTicketWorld:
            def call(self, tool, args, deadline=None):
                if tool == 'helpdesk_get_ticket':
                    return {"ok": True, "data": {"status": "ok", "response": {
                        "ticket": {"id": "TK-122"}, "text": ""}}, "error": None}
                return {"ok": True}

        store = Store(':memory:')
        desk = Desk(store)
        self._product(store, 'p1')
        orig = deskmod.WorldClient
        deskmod.WorldClient = lambda url, token, label='world': EmptyTicketWorld()
        try:
            with patch('harness.desk.log.capture') as cap:
                out = desk.deliver({'product_id': 'p1', 'request_id': 'deferred-1',
                                    'kind': 'ticket.created',
                                    'virtual_now': '2026-12-14T15:00:00Z',
                                    'payload': {'ticket_id': 'TK-122'}})
        finally:
            deskmod.WorldClient = orig
        self.assertEqual(out['status'], 'deferred')
        events = [c.args[0] for c in cap.call_args_list]
        self.assertIn('missing_data', events)
        self.assertIn('deliver_failed', events)

    def _product(self, store, pid):
        store.put('products', pid, {'product_id': pid, 'run_id': 'r1', 'kind': 'refund_desk',
                                    'live_version': '1.0.0',
                                    'world': {'mcp_url': 'http://x', 'app_token': 't'}})
        store.put(f'versions:{pid}', '1.0.0', {'policy': POLICY_V1.to_dict(),
                                              'effective_at': None, 'status': 'live', 'commit_sha': 'a'})

    def test_returns_shapes_through_envelope_unwrap(self):
        expected = 4
        for name in ('returns_count.json', 'returns_list.json', 'returns_response_list.json'):
            raw = json.loads((FIX / name).read_text(encoding='utf-8'))
            with self.subTest(fixture=name):
                self.assertEqual(parse_returns_count(unwrap(raw)), expected)
        for bad in (None, {}, {"status": "ok"}, {"count": "many"}):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_returns_count(bad))

    def test_live_path_uses_customer_id_and_repeat_returns_go_to_person(self):
        calls, replies, notes, statuses, payments = [], [], [], {}, []

        class RepeatWorld:
            def call(self, tool, args, deadline=None):
                calls.append((tool, dict(args)))
                if tool == 'helpdesk_get_ticket':
                    return {"ok": True, "data": {"status": "ok", "replayed": False,
                            "response": {"text": "Return the water bottle from HO-110, unused.",
                                         "ticket": {"id": "TK-110", "email": "recipient@example.com",
                                                    "order_id": "HO-110"}}}, "error": None}
                if tool == 'payments_get_order':
                    return {"ok": True, "data": {"status": "ok", "replayed": False,
                            "response": {"order": {"id": "HO-110", "customer": "cust-110",
                                         "email": "cust-110@example.com", "delivered_on": "2026-12-06",
                                         "gift": False, "dispute_open": False,
                                         "lines": {"L1": {"line_id": "L1", "name": "Water bottle",
                                                   "paid": 3500, "list_price": 3500, "refunded": 0}}}},
                            "tool": "payments_get_order"}, "error": None}
                if tool == 'helpdesk_customer_returns':
                    return {"count": 4}
                if tool == 'helpdesk_reply':
                    replies.append(args)
                if tool == 'helpdesk_note':
                    notes.append(args)
                if tool == 'helpdesk_set_status':
                    statuses[args['ticket_id']] = args['status']
                if tool.startswith('payments_'):
                    payments.append(tool)
                return {"ok": True}

        store = Store(':memory:')
        desk = Desk(store)
        self._product(store, 'p2')
        orig = deskmod.WorldClient
        deskmod.WorldClient = lambda url, token, label='world': RepeatWorld()
        try:
            with patch('harness.desk.log.capture') as cap:
                out = desk.deliver({'product_id': 'p2', 'request_id': 'repeat-1',
                                    'kind': 'ticket.created',
                                    'virtual_now': '2026-12-14T15:00:00Z',
                                    'payload': {'ticket_id': 'TK-110'}})
        finally:
            deskmod.WorldClient = orig
        self.assertEqual(out['status'], 'handled')
        rc = [a for t, a in calls if t == 'helpdesk_customer_returns']
        self.assertEqual(len(rc), 1)
        self.assertEqual(rc[0]['customer'], 'cust-110')
        self.assertEqual(rc[0]['days'], 90)
        self.assertEqual(statuses.get('TK-110'), 'with_person')
        self.assertEqual(payments, [])
        self.assertTrue(any('repeat returns' in n.get('note', '') for n in notes))
        self.assertTrue(any('team will look' in r.get('message', '') for r in replies))
        logged = [c for c in cap.call_args_list if c.args[0] == 'customer_returns']
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0].kwargs['raw'], {'count': 4})

    def test_missing_returns_result_defers_instead_of_zero(self):
        class NoReturnsWorld:
            def call(self, tool, args, deadline=None):
                if tool == 'helpdesk_get_ticket':
                    return {"ok": True, "data": {"status": "ok", "response": {
                        "text": "Return the water bottle from HO-110, unused.",
                        "ticket": {"id": "TK-110", "email": "a@example.com", "order_id": "HO-110"}}}}
                if tool == 'payments_get_order':
                    return {"ok": True, "data": {"status": "ok", "response": {"order": {
                        "id": "HO-110", "customer": "cust-110", "email": "cust-110@example.com",
                        "delivered_on": "2026-12-06",
                        "lines": {"L1": {"line_id": "L1", "name": "Water bottle", "paid": 3500}}}}}}
                if tool == 'helpdesk_customer_returns':
                    return {"status": "ok"}      # no count at all
                return {"ok": True}

        store = Store(':memory:')
        desk = Desk(store)
        self._product(store, 'p3')
        orig = deskmod.WorldClient
        deskmod.WorldClient = lambda url, token, label='world': NoReturnsWorld()
        try:
            with patch('harness.desk.log.capture') as cap:
                out = desk.deliver({'product_id': 'p3', 'request_id': 'missing-returns',
                                    'kind': 'ticket.created',
                                    'virtual_now': '2026-12-14T15:00:00Z',
                                    'payload': {'ticket_id': 'TK-110'}})
        finally:
            deskmod.WorldClient = orig
        self.assertEqual(out['status'], 'deferred')
        events = [c.args[0] for c in cap.call_args_list]
        self.assertIn('customer_returns', events)
        self.assertIn('missing_data', events)
        self.assertIn('deliver_failed', events)


if __name__ == '__main__':
    unittest.main()
