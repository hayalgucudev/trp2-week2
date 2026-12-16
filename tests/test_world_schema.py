import unittest
from harness.world import WorldClient

class FakeWorld(WorldClient):
    def __init__(self, schema):
        self.url='http://x'; self.token='t'; self.label='test'; self._tools=None
        self._schema = schema
    def tools(self):
        return self._schema

class WorldSchemaTests(unittest.TestCase):
    def test_no_status_coercion_when_schema_accepts_exact_value(self):
        # Halden world schema accepts waiting_on_customer exactly; must not be coerced.
        w = FakeWorld({
            'helpdesk_set_status': {
                'type':'object',
                'properties':{
                    'ticket_id':{'type':'string'},
                    'status':{'type':'string','enum':['waiting_on_customer','with_person','solved']},
                    'idempotency_key':{'type':'string'}
                },
                'required':['ticket_id','status']
            }
        })
        out = w._adapt('helpdesk_set_status', {'ticket_id':'T1','status':'waiting_on_customer','idempotency_key':'k'})
        self.assertEqual(out['status'], 'waiting_on_customer')

    def test_tool_name_not_remapped_when_exact_exists(self):
        w = FakeWorld({'payments_get_order': {'type':'object','properties':{'order_id':{'type':'string'}},'required':['order_id']},
                       'payments_get': {'type':'object','properties':{'order_number':{'type':'string'}},'required':['order_number']}})
        # exact name exists
        self.assertEqual(w._resolve_name('payments_get_order'), 'payments_get_order')

if __name__ == '__main__':
    unittest.main()
