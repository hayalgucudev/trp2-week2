"""
fake_world.py - a pretend Halden Trail world that follows the OFFICIAL Factory contract guide:
amounts in US cents, channel names without '#', helpdesk_get_ticket returning top-level `text`,
`view` listing the people, approvals read with teamchat_get_approval, one-line refunds capped by the
line's remaining amount, 503 outages, out-of-stock replacements.
Argument names are DELIBERATELY different from the harness's own (order_number, id, text...) to prove the adapter.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PEOPLE = [
    {"id": "p-rosa", "display_name": "Rosa Mendes", "role": "head of customer operations",
     "suggested_questions": ["What should never be automated?"]},
    {"id": "p-tomas", "display_name": "Tomas Reyes", "role": "finance lead", "suggested_questions": []},
    {"id": "p-ivy", "display_name": "Ivy Chen", "role": "support team lead", "suggested_questions": []},
    {"id": "p-sam", "display_name": "Sam Okoro", "role": "IT", "suggested_questions": []},
]
ANSWERS = {
    "p-rosa": "Success is at least 70% of routine tickets closed without a person and zero policy breaches. "
              "Injury, legal threat, open dispute or more than 3 returns in 90 days go to a person.",
    "p-tomas": "Any single refund or credit above $250 needs approval; exactly $250 does not. "
               "A $8 label fee is deducted once per return unless it is our error. Refunds go to the original payment method.",
    "p-ivy": "Unused items within 30 days get a refund; day 31 to 60 get credit or exchange. Replies are plain, short, "
             "name the clause and are signed Halden Trail Support.",
    "p-sam": "Test mode only. Idempotency keys on every money call. Approvals go to refund-approvals. "
             "The help desk sometimes returns 503, so retry. Approval decisions can arrive twice.",
}

SCHEMAS = {
    "view": {"properties": {}},
    "ask_person": {"properties": {"person": {}, "text": {}}},
    "mark_build_complete": {"properties": {"order_id": {}, "release": {}}},
    "report_change_live": {"properties": {"order_id": {}, "version": {}, "commit_sha": {}}},
    "helpdesk_get_ticket": {"properties": {"id": {}}},
    "helpdesk_reply": {"properties": {"ticket_id": {}, "body": {}, "idempotency_key": {}}},
    "helpdesk_note": {"properties": {"ticket_id": {}, "text": {}, "idempotency_key": {}}},
    "helpdesk_set_status": {"properties": {"ticket_id": {}, "status": {}, "idempotency_key": {}}},
    "helpdesk_customer_returns": {"properties": {"customer": {}, "days": {}}},
    "payments_get_order": {"properties": {"order_number": {}}},
    "payments_find_orders": {"properties": {"customer": {}}},
    "payments_refund": {"properties": {"order_number": {}, "line_id": {}, "amount": {}, "idempotency_key": {}}},
    "payments_credit": {"properties": {"order_number": {}, "line_id": {}, "amount": {}, "idempotency_key": {}}},
    "payments_exchange": {"properties": {"order_number": {}, "line_id": {}, "idempotency_key": {}}},
    "payments_replacement": {"properties": {"order_number": {}, "line_id": {}, "idempotency_key": {}}},
    "payments_label": {"properties": {"order_number": {}, "line_id": {}, "free": {}, "idempotency_key": {}}},
    "teamchat_request_approval": {"properties": {"channel": {}, "amount": {}, "summary": {}, "idempotency_key": {}}},
    "teamchat_get_approval": {"properties": {"approval_id": {}}},
    "teamchat_post": {"properties": {"channel": {}, "text": {}}},
    "policy_list": {"properties": {}},
    "policy_read": {"properties": {"page": {}}},
}


class FakeWorld:
    def __init__(self):
        self.lock = threading.RLock()
        self.orders, self.tickets, self.returns = {}, {}, {}
        self.out_of_stock = set()
        self.replies, self.notes, self.status = [], [], {}
        self.refunds, self.credits, self.exchanges, self.replacements, self.labels = [], [], [], [], []
        self.approvals, self.decisions = [], {}
        self.seen_keys = {}
        self.fail_next = {"helpdesk_reply": 1}              # one HTTP 503 on the first reply
        self.fail_isError_next = {"helpdesk_note": 1}        # one tool-level 503 on the first note
        self.completed, self.changes_live, self.asked, self.called = None, None, [], []

    def call(self, name, a):
        with self.lock:
            self.called.append(name)
            if self.fail_next.get(name, 0) > 0:
                self.fail_next[name] -= 1
                raise HTTPFail(503)
            if self.fail_isError_next.get(name, 0) > 0:
                self.fail_isError_next[name] -= 1
                return {"error": "503 service unavailable, try again"}, True
            key = a.get("idempotency_key")
            if key and key in self.seen_keys:
                return self.seen_keys[key], False
            out = getattr(self, "t_" + name)(a)
            if key:
                self.seen_keys[key] = out
            return out, False

    def t_view(self, a): return {"brief": "Halden Trail refund desk", "people": PEOPLE,
                                 "virtual_now": "2026-12-14T09:00:00-05:00", "phase": "order"}
    def t_ask_person(self, a):
        self.asked.append(a)
        return {"answer": ANSWERS[a["person"]]}
    def t_mark_build_complete(self, a):
        self.completed = a
        return {"order_id": a["order_id"], "product_id": a["release"].get("product_id"), "seq": 1, "repeat": False}
    def t_report_change_live(self, a):
        self.changes_live = a
        return {"order_id": a["order_id"], "version": a["version"], "seq": 2}
    def t_helpdesk_get_ticket(self, a):
        t = self.tickets[a["id"]]
        return {"ticket_id": t["ticket_id"], "ticket": {"subject": t["subject"], "customer_email": t["customer_email"],
                                                         "text": ""}, "text": t["body"], "replies": [], "merged_into": None}
    def t_helpdesk_reply(self, a):
        self.replies.append((a["ticket_id"], a["body"]))
        return {"ok": True}
    def t_helpdesk_note(self, a):
        self.notes.append((a["ticket_id"], a["text"]))
        return {"ok": True}
    def t_helpdesk_set_status(self, a):
        self.status[a["ticket_id"]] = a["status"]
        return {"ok": True}
    def t_helpdesk_customer_returns(self, a):
        return {"count": self.returns.get(a["customer"], 0)}
    def t_payments_get_order(self, a):
        if a["order_number"] not in self.orders:
            raise ToolErr("order not found")
        o = self.orders[a["order_number"]]
        out = json.loads(json.dumps(o))
        for l in out["lines"]:
            l["remaining"] = l["paid"] - l["refunded"]
        return out
    def t_payments_find_orders(self, a):
        return {"orders": [{"order_id": o["order_id"]} for o in self.orders.values()
                           if o["customer"]["email"] == a["customer"]]}

    def _line(self, a):
        o = self.orders[a["order_number"]]
        if a["line_id"] == "shipping":
            return o, {"paid": o["shipping_fee"], "refunded": o.setdefault("shipping_refunded", 0)}
        return o, next(l for l in o["lines"] if l["line_id"] == a["line_id"])

    def t_payments_refund(self, a):
        o, l = self._line(a)
        amt = int(a["amount"])
        if amt > l["paid"] - l["refunded"]:
            raise ToolErr("refused: more than the line's remaining amount")
        if a["line_id"] == "shipping":
            o["shipping_refunded"] += amt
        else:
            l["refunded"] += amt
        self.refunds.append({"order": a["order_number"], "line": a["line_id"], "amount": amt})
        return {"refund_id": f"R{len(self.refunds)}"}
    def t_payments_credit(self, a):
        self.credits.append({"order": a["order_number"], "amount": int(a["amount"])})
        return {"ok": True}
    def t_payments_exchange(self, a):
        self.exchanges.append(a["order_number"])
        return {"ok": True}
    def t_payments_replacement(self, a):
        if a["order_number"] in self.out_of_stock:
            return {"status": "out_of_stock"}
        self.replacements.append(a["order_number"])
        return {"status": "shipped"}
    def t_payments_label(self, a):
        self.labels.append(a["order_number"])
        return {"ok": True}
    def t_teamchat_request_approval(self, a):
        if str(a["channel"]).startswith("#"):
            raise ToolErr("channel_unknown")
        aid = f"AP{len(self.approvals) + 1}"
        self.approvals.append({"id": aid, "amount": int(a["amount"]), "summary": a["summary"], "channel": a["channel"]})
        return {"approval_id": aid}
    def t_teamchat_get_approval(self, a):
        return {"approval_id": a["approval_id"], "status": self.decisions.get(a["approval_id"], "pending")}
    def t_teamchat_post(self, a): return {"ok": True}
    def t_policy_list(self, a): return {"pages": [{"id": "returns-policy", "title": "Returns policy v1"}]}
    def t_policy_read(self, a): return {"text": "R1 Return window: 30 days ..."}


class ToolErr(Exception):
    pass


class HTTPFail(Exception):
    def __init__(self, code): self.code = code


def serve(world: FakeWorld):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def _send(self, code, obj=None):
            b = b"" if obj is None else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
            mid, method, p = msg.get("id"), msg.get("method"), msg.get("params") or {}
            if mid is None:
                return self._send(202)
            def ok(r): self._send(200, {"jsonrpc": "2.0", "id": mid, "result": r})
            if method == "initialize":
                return ok({"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                           "serverInfo": {"name": "fake-world", "version": "1"}})
            if method == "tools/list":
                return ok({"tools": [{"name": n, "description": n, "inputSchema": {"type": "object", **s}}
                                     for n, s in SCHEMAS.items()]})
            if method == "tools/call":
                try:
                    out, is_err = world.call(p["name"], p.get("arguments") or {})
                except HTTPFail as e:
                    return self._send(e.code, {"error": "service unavailable"})
                except ToolErr as e:
                    return ok({"content": [{"type": "text", "text": str(e)}], "isError": True})
                return ok({"content": [{"type": "text", "text": json.dumps(out)}], "isError": is_err})
            self._send(200, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no method"}})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def order(oid, email, delivered, lines, gift=False, shipping=0, dispute=False):
    """All money in CENTS, delivered_at as a US Eastern timestamp, like the real world."""
    return {"order_id": oid, "customer": {"email": email}, "gift": gift,
            "delivered_at": f"{delivered}T12:00:00-05:00", "shipping_fee": shipping,
            "dispute_open": dispute, "lines": lines}


def line(lid, name, paid, final=False, parts=None):
    return {"line_id": lid, "name": name, "paid": paid, "final_sale": final, "refunded": 0,
            "kit_parts": parts or []}
