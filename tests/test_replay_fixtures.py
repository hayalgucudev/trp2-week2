import json
import unittest
from pathlib import Path
from decimal import Decimal as D

from harness.desk import parse_order, unwrap
from harness.intent import classify
from harness.policy import POLICY_V1, evolve, Case, decide

FIX = Path(__file__).parent / 'fixtures'

class ReplayFixtureTests(unittest.TestCase):
    def test_parse_real_ticket_and_order_envelopes(self):
        ticket = json.loads((FIX/'ticket_tk120.json').read_text())
        order = json.loads((FIX/'order_ho120.json').read_text())
        t = unwrap(ticket)
        inner = t.get('ticket') if isinstance(t.get('ticket'), dict) else t
        text = inner.get('text') or t.get('text') or ((ticket.get('data') or {}).get('response') or {}).get('text')
        self.assertIn('HO-120', text)
        parsed = parse_order(order)
        self.assertEqual(parsed['id'], 'HO-120')
        self.assertEqual(str(parsed['delivered']), '2026-12-01')
        self.assertEqual(len(parsed['lines']), 1)
        self.assertEqual(parsed['lines'][0].name, 'Rain jacket')
        self.assertEqual(parsed['lines'][0].price_paid, D('180.00'))

    def test_replay_decision_changes_with_version_after_change_time(self):
        ticket = json.loads((FIX/'ticket_tk124.json').read_text())
        order = json.loads((FIX/'order_ho124.json').read_text())
        t = unwrap(ticket)
        inner = t.get('ticket') if isinstance(t.get('ticket'), dict) else t
        text = inner.get('text') or t.get('text')
        flags = classify(text)
        o = parse_order(order)
        line = o['lines'][0]
        case = Case(
            delivered=o['delivered'], today=__import__('datetime').date(2026,12,15),
            line=line,
            identified=True,
            gift=o['gift'],
            shipping_fee=o['shipping_fee'],
            open_dispute=o['open_dispute'],
            recent_returns=0,
            injury=flags.get('injury', False),
            legal=flags.get('legal', False),
            defective=flags.get('defective', False),
            wrong_item=flags.get('wrong_item', False),
            missing_parts=flags.get('missing_parts', False),
            wants=flags.get('wants','refund'),
        )
        v1 = POLICY_V1
        v11 = evolve(POLICY_V1, '1.1.0', holiday_window=45, late_credit_bonus=D('0.10'), approval_limit=D('150'))
        d1 = decide(case, v1)
        d2 = decide(case, v11)
        # both should be a refund action (within window) but approval limit differs
        self.assertEqual(d1.action, 'refund')
        self.assertEqual(d2.action, 'refund')
        #  >  so v1.1 requires approval
        self.assertFalse(d1.needs_approval)
        self.assertTrue(d2.needs_approval)

if __name__ == '__main__':
    unittest.main()
