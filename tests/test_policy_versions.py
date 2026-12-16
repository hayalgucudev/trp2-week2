import unittest
from harness.store import Store
from harness.desk import Desk
from harness.policy import POLICY_V1, evolve
from decimal import Decimal as D

class PolicyVersionTests(unittest.TestCase):
    def test_policy_for_uses_parsed_tz_datetimes(self):
        store = Store(':memory:')
        desk = Desk(store)
        pid='p1'
        store.put('products', pid, {'product_id':pid,'live_version':'1.1.0'})
        store.put(f'versions:{pid}', '1.0.0', {'policy':POLICY_V1.to_dict(),'effective_at':None,'status':'live'})
        v2 = evolve(POLICY_V1, '1.1.0', holiday_window=45, late_credit_bonus=D('0.10'), approval_limit=D('150'))
        # effective at 20:00Z which is 15:00-05:00
        store.put(f'versions:{pid}', '1.1.0', {'policy':v2.to_dict(),'effective_at':'2026-12-14T20:00:00Z','status':'live'})

        # before change in -05:00 form
        pol,_ = desk.policy_for(pid, '2026-12-14T14:59:59-05:00')
        self.assertEqual(pol.version, 'v1')
        # after change in -05:00 form (same instant as 20:00Z)
        pol,_ = desk.policy_for(pid, '2026-12-14T15:00:00-05:00')
        self.assertEqual(pol.version, '1.1.0')
        # naive timestamp interpreted as US Eastern (16:00 naive ET is after 15:00 ET)
        pol,_ = desk.policy_for(pid, '2026-12-14T16:00:00')
        self.assertEqual(pol.version, '1.1.0')
        # Z form before
        pol,_ = desk.policy_for(pid, '2026-12-14T19:59:59Z')
        self.assertEqual(pol.version, 'v1')

if __name__ == '__main__':
    unittest.main()
