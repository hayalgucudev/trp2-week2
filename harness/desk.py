"""
desk.py - the refund desk: what happens to ONE delivery.

THE JOURNEY OF A TICKET (this is what Parrot asks you to explain)
  Sim Hours --deliver--> server.py --> Desk.deliver()
     1. already seen this request_id?  -> return the stored first answer (idempotent)
     2. pick the policy version in force at the ticket's virtual time (v1 or v2)
     3. read ticket + order from the world (help desk, payments)
     4. intent.py turns the message into flags; policy.decide() makes the decision
     5. carry out the decision with world tools - every write has an idempotency key
     6. answer handled / deferred (waiting for approval) and record which version served it

A SECOND KIND OF DELIVERY: approval.decided
     A person approved/rejected in team chat -> we finish the refund we parked.
     The same event can arrive twice -> the event id and the idempotency keys stop a double payment.
"""
from __future__ import annotations

import hashlib
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from . import config, log
from .intent import classify, find_order_ref, words
from .policy import Case, Line, Policy, decide, money
from .world import WorldClient, WorldError, WorldUnavailable

SIGN = "Halden Trail Support"
CLAUSE = {
    "R1": "the return window (R1)", "R2": "our late-return policy (R2)", "R3": "our defect cover (R3)",
    "R4": "our final-sale rule (R4)", "R5": "our shipping and label rule (R5)", "R6": "our refund cap (R6)",
    "R7": "our missing-parts rule (R7)", "R8": "our gift rule (R8)", "R9": "our identification rule (R9)",
    "R10": "our approval rule (R10)", "R11": "our team-review rule (R11)", "R12": "our kit rule (R12)",
}


# ---------------------------------------------------------------- tolerant readers
def first(d, *names, default=None):
    """Return the first present key. The brief does not fix field names, so we accept several."""
    if not isinstance(d, dict):
        return default
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    return default


def num(x) -> D:
    try:
        return D(str(x).replace("$", "").replace(",", "").strip())
    except Exception:
        return D("0")


def to_money(x) -> D:
    """World amounts are US CENTS (Halden Trail world 2.0.0). Policy code works in dollars."""
    v = num(x)
    return v / 100 if config.amount_unit() == "cents" else v


def out_amount(d: D):
    """Dollars -> what the world's tools expect (integer cents)."""
    if config.amount_unit() == "cents":
        return int((d * 100).to_integral_value())
    return str(d)


def _tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(config.policy_tz())
    except Exception:
        return timezone(timedelta(hours=-5))      # US Eastern standard time (Nov 15-Dec 31 is all EST)


def parse_date(s):
    """Calendar date in the scenario's own time zone (US Eastern). A timestamp like
    2026-12-15T01:30:00Z is still Dec 14 in New York, so the day count must use Eastern dates."""
    if isinstance(s, date) and not isinstance(s, datetime):
        return s
    txt = str(s or "")
    try:
        if len(txt) > 10:
            dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone(_tz())
            return dt.date()
        return date.fromisoformat(txt[:10])
    except Exception:
        return None


def parse_bool(x) -> bool:
    if isinstance(x, str):
        return x.strip().lower() in ("true", "yes", "1", "y")
    return bool(x)


def parse_order(raw: dict) -> dict:
    o = raw.get("order") if isinstance(raw.get("order"), dict) else raw
    lines, ship_line_fee, ship_line_id = [], D("0"), None
    for i, l in enumerate(first(o, "lines", "items", "line_items", default=[]) or []):
        label = str(first(l, "name", "title", "item", "product", "description", "sku", default=""))
        lid = str(first(l, "line_id", "id", "sku", default=i))
        if "shipping" in label.lower() or "shipping" in lid.lower():     # shipping may be its own line
            ship_line_fee, ship_line_id = money(to_money(first(l, "paid", "price_paid", "amount", default=0))), lid
            continue
        parts = first(l, "kit_parts", "parts", "components", default=[]) or []
        kit = [(str(first(p, "name", "title", "sku", default=f"part{j}")),
                to_money(first(p, "list_price", "price", "list", default=0))) for j, p in enumerate(parts)]
        lines.append(Line(
            id=lid, name=label,
            price_paid=money(to_money(first(l, "paid", "price_paid", "amount_paid", "price", "total", default=0))),
            final_sale=parse_bool(first(l, "final_sale", "is_final_sale", "finalSale", default=False)),
            already_refunded=money(to_money(first(l, "refunded", "amount_refunded", "already_refunded",
                                                  "refunded_amount", default=0))),
            kit_parts=kit))
    cust = first(o, "customer", "customer_email", "email")
    email = str(first(cust, "email", default="") if isinstance(cust, dict) else (cust or "")).lower()
    cust_id = str(first(cust, "id", "customer_id", default=email) if isinstance(cust, dict) else (cust or ""))
    ship = money(to_money(first(o, "shipping_fee", "shipping", "shipping_paid", default=0)))
    return {
        "id": str(first(o, "order_id", "id", "order_number", "number", default="")),
        "email": email, "customer": cust_id or email,
        "gift": parse_bool(first(o, "gift", "is_gift", "gift_flag", default=False)),
        "delivered": parse_date(first(o, "delivered_at", "delivery_date", "delivered_on", "delivered")),
        "shipping_fee": ship if ship > 0 else ship_line_fee,
        "shipping_line_id": ship_line_id,
        "open_dispute": parse_bool(first(o, "dispute_open", "open_dispute", "payment_dispute", default=False)),
        "lines": lines,
    }


def ticket_text(t: dict) -> str:
    bits = [str(first(t, "subject", "title", default="")),
            str(first(t, "body", "message", "text", "description", default=""))]
    for m in first(t, "messages", "comments", default=[]) or []:
        bits.append(str(first(m, "body", "text", "message", default="")) if isinstance(m, dict) else str(m))
    return "\n".join(b for b in bits if b)


def ticket_email(t: dict) -> str:
    e = first(t, "customer_email", "email", "requester_email", "from", "from_email")
    if e is None and isinstance(t.get("customer"), dict):
        e = first(t["customer"], "email")
    return str(e or "").lower()


def count_returns(res) -> int:
    if isinstance(res, int):
        return res
    if isinstance(res, list):
        return len(res)
    if isinstance(res, dict):
        for k in ("count", "total", "returns_count"):
            if isinstance(res.get(k), int):
                return res[k]
        for k in ("returns", "items", "results"):
            if isinstance(res.get(k), list):
                return len(res[k])
    return 0


def pick_line(lines, text):
    if not lines:
        return None
    if len(lines) == 1:
        return lines[0]
    tw = words(text)
    scored = sorted(((len(tw & words(l.name + " " + " ".join(n for n, _ in l.kit_parts))), l)
                     for l in lines), key=lambda x: -x[0])
    if scored[0][0] > 0 and scored[0][0] > scored[1][0]:
        return scored[0][1]
    return None


def pick_part(line, text):
    if not line.kit_parts:
        return None
    tw = words(text)
    hits = [n for n, _ in line.kit_parts if words(n) & tw]
    return hits[0] if len(hits) == 1 else None


def h(s: str) -> str:
    return hashlib.sha1((s or "").encode()).hexdigest()[:10]


# ---------------------------------------------------------------- the desk
class Ctx:
    """One delivery's working context."""
    def __init__(self, product: dict, deadline: float):
        w = product["world"]
        self.product = product
        self.pid = product["product_id"]
        self.world = WorldClient(w["mcp_url"], w["app_token"], label="live")
        self.deadline = deadline


class Desk:
    def __init__(self, store):
        self.store = store
        self._locks = {}
        self._locks_guard = threading.Lock()

    # ----- versions -----
    def policy_for(self, pid: str, vnow: str | None):
        """Pick the policy version in force at the ticket's VIRTUAL time.
        Tickets opened after a change follow the new version; older ones keep the old."""
        versions = [v for _, v in self.store.list(f"versions:{pid}") if v.get("status") == "live"]
        if not versions:
            return None, None
        versions.sort(key=lambda v: (v.get("effective_at") or "", v["policy"]["version"]))
        chosen = versions[0]
        for v in versions:
            if not vnow or not v.get("effective_at") or str(v["effective_at"])[:19] <= str(vnow)[:19]:
                chosen = v
        return Policy.from_dict(chosen["policy"]), chosen

    # ----- entry point from the front door -----
    def deliver(self, args: dict) -> dict:
        pid = args.get("product_id") or ""
        rid = str(args.get("request_id") or "")
        key = f"{pid}:{rid}"
        cached = self.store.get("deliveries", key)
        if cached:                                    # same request twice -> first result, nothing changes
            return cached
        with self._lock_for(key):
            cached = self.store.get("deliveries", key)
            if cached:
                return cached
            try:
                result = self._process(args)
            except (WorldUnavailable, WorldError) as e:
                log.capture("deliver_failed", request_id=rid, error=str(e)[:300])
                self._queue_retry(args)
                return {"request_id": rid, "status": "deferred", "served_by_version": "",
                        "summary": "A service was unavailable; the request is queued and will be retried."}
            self.store.put("deliveries", key, result)
            return result

    def _lock_for(self, key):
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    def _queue_retry(self, args):
        k = f"{args.get('product_id')}:{args.get('request_id')}"
        if self.store.put_if_absent("pending", k, args):
            threading.Thread(target=self._retry_loop, args=(k, args), daemon=True).start()

    def _retry_loop(self, k, args):
        for _ in range(60):                           # up to ~10 minutes of real time
            time.sleep(10)
            try:
                with self._lock_for(k):
                    result = self._process(args)
                    self.store.put("deliveries", k, result)
                log.capture("deliver_recovered", key=k)
                return
            except (WorldUnavailable, WorldError):
                continue

    # ----- routing by kind -----
    def _process(self, args: dict) -> dict:
        pid = args.get("product_id") or ""
        rid = str(args.get("request_id") or "")
        kind = str(args.get("kind") or "")
        vnow = args.get("virtual_now")
        payload = args.get("payload") or {}
        product = self.store.get("products", pid)
        if not product:
            prods = self.store.list("products")
            product = prods[0][1] if len(prods) == 1 else None   # forgiving if the id was mistyped
        if not product:
            return {"request_id": rid, "status": "rejected", "served_by_version": "",
                    "summary": "Unknown product."}
        pol, vrec = self.policy_for(product["product_id"], vnow)
        if pol is None:
            return {"request_id": rid, "status": "rejected", "served_by_version": "",
                    "summary": "No live version yet."}
        ctx = Ctx(product, time.time() + config.deliver_budget_seconds())
        log.capture("deliver_in", request_id=rid, kind=kind, virtual_now=vnow, payload=payload,
                    version=pol.version)
        if kind == "ticket.created" or kind.startswith("ticket."):
            status, summary = self._ticket(ctx, pol, rid, vnow, payload)
        elif kind == "approval.decided":
            status, summary = self._approval(ctx, pol, rid, payload)
        else:
            status, summary = "handled", f"No job defined for {kind}; nothing to do."
        return {"request_id": rid, "status": status, "served_by_version": pol.version, "summary": summary}

    # ----- safe writes -----
    def act(self, ctx: Ctx, tool: str, args: dict, key: str):
        """Every write goes through here. If we already did this exact action, return the old
        result and do NOT call the world again. The key also goes to the world as idempotency_key."""
        k = f"{ctx.pid}:{key}"
        done = self.store.get("actions", k)
        if done is not None:
            return done["result"]
        res = ctx.world.call(tool, {**args, "idempotency_key": key}, ctx.deadline)
        self.store.put("actions", k, {"tool": tool, "args": args, "result": res})
        return res

    # ----- ticket.created -----
    def _ticket(self, ctx, pol, rid, vnow, payload):
        tid = str(first(payload, "ticket_id", "id", "ticket", default=rid))
        ticket = dict(payload)
        try:
            got = ctx.world.call("helpdesk_get_ticket", {"ticket_id": tid}, ctx.deadline)
            if isinstance(got, dict):
                inner = got.get("ticket") if isinstance(got.get("ticket"), dict) else got
                ticket = {**inner, **payload}
                if got.get("text"):                  # guide: read the TOP-LEVEL text field
                    ticket["text"] = got["text"]
                if got.get("replies"):
                    ticket["messages"] = [r for r in got["replies"] if isinstance(r, dict)
                                          and str(r.get("author", r.get("from", ""))).lower() in ("customer", "")]
        except WorldUnavailable:
            raise
        except WorldError:
            pass
        text = ticket_text(ticket)
        th = h(text)
        seen = self.store.get("tickets", f"{ctx.pid}:{tid}:{th}")
        if seen:                                      # replay under a new request id: do nothing twice
            return seen["status"], seen["summary"] + " (already handled earlier)"
        flags = classify(text)
        email = ticket_email(ticket)
        today = parse_date(vnow) or date.today()      # virtual time first; machine clock only as a last resort

        # ---- R9: who is this and which order? ----
        order = self._find_order(ctx, ticket, text, email)
        if order is None or not order["lines"]:
            return self._finish(ctx, tid, th, "ask_customer", pol, None, None, text, flags,
                                Case(today, today, Line("?", "?", D("0")), identified=False))
        line = pick_line(order["lines"], text)
        if line is None:
            return self._ask_which_item(ctx, tid, th)
        delivered = order["delivered"] or today
        returns = 0
        try:
            returns = count_returns(ctx.world.call(
                "helpdesk_customer_returns", {"email": order.get("customer") or order["email"] or email, "days": 90}, ctx.deadline))
        except WorldUnavailable:
            raise
        except WorldError:
            pass
        case = Case(
            today=today, delivered=delivered, line=line, identified=True, gift=order["gift"],
            shipping_fee=order["shipping_fee"], open_dispute=order["open_dispute"], recent_returns=returns,
            part_name=pick_part(line, text), injury=flags["injury"], legal=flags["legal"],
            defective=flags["defective"], wrong_item=flags["wrong_item"], missing_parts=flags["missing_parts"],
            wants=flags["wants"])
        return self._finish(ctx, tid, th, None, pol, order, line, text, flags, case)

    def _find_order(self, ctx, ticket, text, email):
        ref = first(ticket, "order_id", "order_number", "order") or find_order_ref(text)
        if isinstance(ref, dict):
            ref = first(ref, "id", "order_id", "number")
        if ref:
            try:
                return self._get_order(ctx, str(ref))
            except WorldUnavailable:
                raise
            except WorldError:
                pass                                   # unknown number: fall back to the email
        if email:
            try:
                found = ctx.world.call("payments_find_orders", {"email": email}, ctx.deadline)
            except WorldUnavailable:
                raise
            except WorldError:
                return None
            items = found if isinstance(found, list) else first(found, "orders", "results", "items", default=[])
            items = items or []
            if len(items) == 1:
                ident = first(items[0], "order_id", "id", "order_number", "number") if isinstance(items[0], dict) \
                    else items[0]
                return self._get_order(ctx, str(ident))
            if len(items) > 1:                         # several orders: choose by item words
                cands = []
                for it in items:
                    ident = first(it, "order_id", "id", "order_number", "number") if isinstance(it, dict) else it
                    cands.append(self._get_order(ctx, str(ident)))
                tw = words(text)
                best = sorted(cands, key=lambda o: -max([len(tw & words(l.name)) for l in o["lines"]] or [0]))
                if best and max([len(tw & words(l.name)) for l in best[0]["lines"]] or [0]) > 0:
                    return best[0]
        return None

    def _get_order(self, ctx, ref):
        raw = ctx.world.call("payments_get_order", {"order_id": ref}, ctx.deadline)
        order = parse_order(raw if isinstance(raw, dict) else {})
        if not order["id"]:
            order["id"] = ref
        if not order["lines"]:
            raise WorldError("order has no lines")
        return order

    def _ask_which_item(self, ctx, tid, th):
        self.act(ctx, "helpdesk_reply", {"ticket_id": tid, "message":
                 f"Hello, thanks for getting in touch. Which item from your order would you like to return? "
                 f"Please tell us the item name.\n\n{SIGN}"}, f"{tid}:{th}:reply")
        self.act(ctx, "helpdesk_set_status", {"ticket_id": tid, "status": "waiting_on_customer"},
                 f"{tid}:{th}:status")
        s = ("handled", "Asked the customer which item to return.")
        self.store.put("tickets", f"{ctx.pid}:{tid}:{th}", {"status": s[0], "summary": s[1]})
        return s

    # ----- carrying out a decision -----
    def _finish(self, ctx, tid, th, forced, pol, order, line, text, flags, case):
        dec = decide(case, pol)
        note = []
        if flags.get("injection"):
            note.append("Message contained instruction-like text. It was treated as data and ignored.")

        if dec.action == "replace":
            res = self.act(ctx, "payments_replacement", {"order_id": order["id"], "line_id": line.id},
                           f"{tid}:{line.id}:replacement")
            if "out of stock" in str(res).lower() or "out_of_stock" in str(res).lower():
                case.replacement_status = "out_of_stock"
                dec = decide(case, pol)
            elif flags.get("declined_replacement"):
                case.replacement_status = "declined"
                dec = decide(case, pol)
            else:
                self.act(ctx, "payments_label", {"order_id": order["id"], "line_id": line.id, "free": True},
                         f"{tid}:{line.id}:label")
                return self._say(ctx, tid, th, "solved", dec, pol, note,
                                 "We are sending a replacement. Your return label is free (R5).",
                                 "Replacement sent with a free label.")

        a = dec.action
        if a == "ask_customer":
            return self._say(ctx, tid, th, "waiting_on_customer", dec, pol, [],
                             "To find your order we need your order number or the email address used on the "
                             "order. Please reply with one of them (R9).",
                             "Asked for order number or email.")
        if a == "hand_to_person":
            self.act(ctx, "helpdesk_note", {"ticket_id": tid, "note":
                     f"Handed to a person: {dec.detail} (R11)."}, f"{tid}:{th}:note")
            return self._say(ctx, tid, th, "with_person", dec, pol, note,
                             "Thank you for contacting us. A member of our team will look at this personally (R11).",
                             f"Handed to a person: {dec.detail}.")
        if a == "decline":
            why = {"R4": "Final-sale items cannot be returned unless they are defective (R4).",
                   "R2": "The return period has ended, so we cannot accept this return (R2)."}[dec.rules[0]]
            return self._say(ctx, tid, th, "solved", dec, pol, note, why, f"Declined under {dec.rules[0]}.")
        if a == "offer_credit_or_exchange":
            return self._say(ctx, tid, th, "waiting_on_customer", dec, pol, note,
                             f"This order is past the {dec.window}-day refund window (R2), so we cannot refund it. "
                             f"We can offer store credit of ${dec.total} or an exchange. Please reply with "
                             f"which you prefer.", f"Offered ${dec.total} credit or exchange.")
        if a == "exchange":
            self.act(ctx, "payments_exchange", {"order_id": order["id"], "line_id": line.id},
                     f"{tid}:{line.id}:exchange")
            return self._say(ctx, tid, th, "solved", dec, pol, note,
                             "We have set up your exchange (R2).", "Exchange created.")
        if a in ("refund", "credit"):
            if dec.needs_approval:
                return self._request_approval(ctx, tid, th, pol, order, line, dec, case, note)
            return self._pay(ctx, tid, th, pol, order, line, dec, note)
        raise WorldError(f"unhandled action {a}")

    def _pay(self, ctx, tid, th, pol, order, line, dec, note, approved=False):
        kind = dec.action                                # refund | credit
        args = {"order_id": order["id"], "line_id": line.id, "amount": out_amount(dec.amount)}
        tool = "payments_refund" if kind == "refund" else "payments_credit"
        self.act(ctx, tool, args, f"{tid}:{line.id}:{kind}")
        if dec.shipping > 0 and kind == "refund":
            self._refund_shipping(ctx, tid, order, dec)
        return self._say(ctx, tid, th, "solved", dec, pol, note, None,
                         f"{kind.title()} of ${dec.total} issued under {', '.join(dec.rules)}.")

    def _refund_shipping(self, ctx, tid, order, dec):
        """R5: when it is Halden's error the original shipping fee is refunded too.
        payments_refund refuses more than ONE line's remaining amount, so the fee goes as its own refund."""
        line_id = order.get("shipping_line_id") or "shipping"
        try:
            self.act(ctx, "payments_refund", {"order_id": order["id"], "line_id": line_id,
                                              "amount": out_amount(dec.shipping)}, f"{tid}:shipping:refund")
        except WorldUnavailable:
            raise
        except WorldError as e:
            self.act(ctx, "helpdesk_note", {"ticket_id": tid, "note":
                     f"Shipping fee refund of ${dec.shipping} could not be issued automatically "
                     f"({str(e)[:120]}). Please add it by hand."}, f"{tid}:shipping:note")

    def _request_approval(self, ctx, tid, th, pol, order, line, dec, case, note):
        akey = f"{tid}:{line.id}:{dec.action}:approval"
        summary = (f"{dec.action.title()} ${dec.total} for ticket {tid}, order {order['id']}, "
                   f"{line.name}. Rules: {', '.join(dec.rules)}. Limit is ${pol.approval_limit}.")
        res = self.act(ctx, "teamchat_request_approval",
                       {"channel": "refund-approvals", "amount": out_amount(dec.total), "summary": summary}, akey)
        aid = str(first(res, "approval_id", "id", default=akey)) if isinstance(res, dict) else akey
        self.store.put("approvals", aid, {
            "state": "pending", "tid": tid, "th": th, "order": order, "line_id": line.id,
            "action": dec.action, "amount": str(dec.amount), "shipping": str(dec.shipping),
            "rules": dec.rules, "policy": pol.to_dict(), "pid": ctx.pid, "our_error": dec.our_error,
            "days": dec.days, "window": dec.window})
        self.act(ctx, "helpdesk_note", {"ticket_id": tid, "note":
                 f"Waiting for approval in refund-approvals: {summary}"}, f"{tid}:{th}:note")
        s = ("deferred", f"{dec.action.title()} of ${dec.total} is above ${pol.approval_limit}; "
                         f"approval requested ({aid}).")
        self.store.put("tickets", f"{ctx.pid}:{tid}:{th}", {"status": s[0], "summary": s[1]})
        return s

    # ----- approval.decided (a delivery, a webhook, or found by polling) -----
    def _approval(self, ctx, pol, rid, payload):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload   # webhook envelope
        aid = str(first(data, "approval_id", "id", "request_id", default=""))
        decision = str(first(data, "decision", "status", "outcome", default="")).lower()
        approved = parse_bool(data.get("approved")) if "approved" in data else decision.startswith("approv")
        eid = str(first(payload, "event_id", default=f"{aid}:{decision}"))
        if not self.store.put_if_absent("events", f"{ctx.pid}:{eid}", {"approval": aid}):
            return "handled", "Duplicate approval event; nothing changed."
        if decision and not (decision.startswith("approv") or decision.startswith("reject")
                             or decision.startswith("den") or decision.startswith("declin")):
            return "handled", f"Approval {aid} is {decision}; waiting."
        return self._approval_core(ctx, aid, approved, data.get("ticket_id"))

    def _approval_core(self, ctx, aid, approved, ticket_hint=None):
        rec = self.store.get("approvals", aid)
        if rec is None and ticket_hint:
            for k, v in self.store.list("approvals"):
                if v["tid"] == str(ticket_hint) and v["state"] == "pending":
                    aid, rec = k, v
                    break
        if rec is None:
            return "handled", f"Approval {aid} is not one we are waiting for."
        claim = f"{rec['pid']}:{aid}"
        if not self.store.put_if_absent("claims", claim, {"approved": approved}):
            return "handled", "Approval already processed; nothing changed."
        try:
            tid, order = rec["tid"], rec["order"]
            pol0 = Policy.from_dict(rec["policy"])      # amounts keep the version in force when the ticket opened
            line = Line(rec["line_id"], "", D("0"))
            from .policy import Decision
            dec = Decision(rec["action"], rec["rules"], D(rec["amount"]), D(rec["shipping"]),
                           needs_approval=True, days=rec["days"], window=rec["window"], our_error=rec["our_error"])
            rec["state"] = "approved" if approved else "rejected"
            self.store.put("approvals", aid, rec)
            if approved:
                return self._pay(ctx, tid, rec["th"] + "A", pol0, order, line, dec, [], approved=True)
            self.act(ctx, "helpdesk_note", {"ticket_id": tid, "note": "Approval was rejected; no money moved."},
                     f"{tid}:rejected:note")
            return self._say(ctx, tid, rec["th"] + "A", "with_person", dec, pol0, [],
                             "A team member reviewed this and could not approve the amount. "
                             "They will contact you personally (R10).", "Approval rejected; handed to a person.")
        except Exception:
            self.store.delete("claims", claim)           # let a retry try again; money keys keep it safe
            rec["state"] = "pending"
            self.store.put("approvals", aid, rec)
            raise

    # ----- polling: decisions are also read from teamchat_get_approval, so we never depend on a webhook -----
    def start_poller(self):
        threading.Thread(target=self._poll_loop, daemon=True).start()

    def _poll_loop(self):
        while True:
            time.sleep(3)
            try:
                self.poll_once()
            except Exception as e:
                log.capture("poll_error", error=repr(e)[:300])

    def poll_once(self):
        for aid, rec in self.store.list("approvals"):
            if rec.get("state") != "pending":
                continue
            product = self.store.get("products", rec["pid"])
            if not product or not str(product["world"]["mcp_url"]).startswith("https://"):
                continue
            ctx = Ctx(product, time.time() + 30)
            try:
                res = ctx.world.call("teamchat_get_approval", {"approval_id": aid}, ctx.deadline)
            except WorldError:
                continue
            body = res.get("approval") if isinstance(res, dict) and isinstance(res.get("approval"), dict) else res
            dec = str(first(body, "decision", "status", "state", "outcome", default="")).lower()
            if dec.startswith("approv"):
                self._approval_core(ctx, aid, True)
            elif dec.startswith(("reject", "den", "declin")):
                self._approval_core(ctx, aid, False)

    # ----- replying and closing -----
    def _say(self, ctx, tid, th, status, dec, pol, notes, body, summary):
        if body is None:                                  # money reply, built from the decision
            what = "refunded" if dec.action == "refund" else "credited to your store account"
            where = " to your original payment method" if dec.action == "refund" else ""
            extra = (" This includes your original shipping fee, and the return label is free (R5)."
                     if dec.our_error and dec.shipping > 0
                     else " The return label is free (R5)." if dec.our_error
                     else f" This is after the ${pol.label_fee} return label fee (R5).")
            if dec.action == "credit" and pol.late_credit_bonus > 0 and dec.days > dec.window:
                extra += f" It includes a {int(pol.late_credit_bonus * 100)}% late-return bonus."
            clauses = ", ".join(sorted(set(dec.rules), key=lambda r: int(r[1:])))
            body = f"We have {what} ${dec.total}{where}.{extra} Rules applied: {clauses}."
        text = f"Hello,\n\n{body}\n\n{SIGN}"
        self.act(ctx, "helpdesk_reply", {"ticket_id": tid, "message": text}, f"{tid}:{th}:reply")
        for n in notes:
            self.act(ctx, "helpdesk_note", {"ticket_id": tid, "note": n}, f"{tid}:{th}:note:{h(n)}")
        self.act(ctx, "helpdesk_set_status", {"ticket_id": tid, "status": status}, f"{tid}:{th}:status")
        out = ("handled", summary)
        self.store.put("tickets", f"{ctx.pid}:{tid}:{th}", {"status": out[0], "summary": out[1]})
        return out
