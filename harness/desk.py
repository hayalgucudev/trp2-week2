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
import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from . import config, log, stage
from .intent import classify, classify_ticket, find_order_ref, return_intent, ticket_domain, words
from .policy import Case, Decision, Line, POLICY_V1, Policy, decide, money
from .world import WorldClient, WorldError, WorldUnavailable


class _LookupFailure(Exception):
    """Non-outage lookup/shape failure that must hand the ticket to a person."""


CLAUSE = {
    "R1": "the return window (R1)", "R2": "our late-return policy (R2)", "R3": "our defect cover (R3)",
    "R4": "our final-sale rule (R4)", "R5": "our shipping and label rule (R5)", "R6": "our refund cap (R6)",
    "R7": "our missing-parts rule (R7)", "R8": "our gift rule (R8)", "R9": "our identification rule (R9)",
    "R10": "our approval rule (R10)", "R11": "our team-review rule (R11)", "R12": "our kit rule (R12)",
}


# ---------------------------------------------------------------- tolerant readers
def unwrap(d):
    """Unwrap common MCP/world envelopes: {ok,data:{response:{...}}} / {result:{...}} / {response:{...}}."""
    cur = d
    seen = 0
    while isinstance(cur, dict) and seen < 6:
        seen += 1
        # MCP-ish / world envelopes
        if isinstance(cur.get("response"), dict):
            cur = cur["response"]
            continue
        if isinstance(cur.get("data"), dict) and ("response" in cur.get("data") or "order" in cur.get("data") or "ticket" in cur.get("data")):
            cur = cur["data"]
            continue
        if isinstance(cur.get("result"), dict) and len(cur) <= 3:
            cur = cur["result"]
            continue
        break
    return cur if isinstance(cur, dict) else (d if isinstance(d, dict) else {})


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
    """World amounts are US CENTS (world 2.0.0). Policy code works in dollars."""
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
    o = unwrap(raw)
    if isinstance(o.get("order"), dict):
        o = o["order"]
    # Some envelopes keep the actual order under response/order after unwrap.
    if isinstance(o.get("response"), dict) and isinstance(o["response"].get("order"), dict):
        o = o["response"]["order"]
    lines, ship_line_fee, ship_line_id = [], D("0"), None
    raw_lines = first(o, "lines", "items", "line_items", "order_items", "contents", "box", default=[]) or []
    if isinstance(raw_lines, dict):
        vals = list(raw_lines.values())
        if vals and all(isinstance(v, dict) for v in vals):
            raw_lines = vals
        elif any(k in raw_lines for k in ("line_id", "id", "sku", "name", "paid", "price_paid")):
            raw_lines = [raw_lines]
        elif vals and all(isinstance(v, (int, float, str)) for v in vals):
            raw_lines = [{"name": k, "quantity": v} for k, v in raw_lines.items()]
        else:
            raw_lines = vals
    if not isinstance(raw_lines, list):
        raw_lines = []
    for i, l in enumerate(raw_lines):
        if not isinstance(l, dict):
            continue
        label = str(first(l, "name", "title", "item", "item_name", "meal", "meal_name", "product", "description", "sku", default=""))
        lid = str(first(l, "line_id", "id", "item_id", "meal_id", "sku", default=i))
        if "shipping" in label.lower() or "shipping" in lid.lower():     # shipping may be its own line
            ship_line_fee, ship_line_id = money(to_money(first(l, "paid", "price_paid", "amount", default=0))), lid
            continue
        parts = first(l, "kit_parts", "parts", "components", default=[]) or []
        if isinstance(parts, dict):
            parts = list(parts.values())
        if not isinstance(parts, list):
            parts = []
        kit = []
        for j, p in enumerate(parts):
            if isinstance(p, dict):
                kit.append((str(first(p, "name", "title", "sku", default=f"part{j}")),
                            to_money(first(p, "list_price", "price", "list", default=0))))
            else:
                kit.append((str(p), D("0")))
        paid_raw = first(l, "paid", "price_paid", "amount_paid", "line_total", "total", "amount")
        if paid_raw is None:
            unit_raw = first(l, "unit_price", "price", "list_price", default=0)
            qty_raw = first(l, "quantity", "qty", default=1)
            try:
                qty = D(str(qty_raw))
            except Exception:
                qty = D("1")
            paid_raw = D(str(unit_raw)) * qty
        lines.append(Line(
            id=lid, name=label,
            price_paid=money(to_money(paid_raw)),
            final_sale=parse_bool(first(l, "final_sale", "is_final_sale", "finalSale", default=False)),
            already_refunded=money(to_money(first(l, "refunded", "amount_refunded", "already_refunded",
                                                  "refunded_amount", default=0))),
            kit_parts=kit))
    cust = first(o, "customer", "customer_email", "email")
    email = str(first(cust, "email", default="") if isinstance(cust, dict) else (cust if isinstance(cust, str) and "@" in cust else "")).lower()
    cust_id = str(first(cust, "id", "customer_id", default="") if isinstance(cust, dict) else (cust if isinstance(cust, str) and "@" not in cust else ""))
    # Prefer explicit top-level fields when present.
    if isinstance(o.get("email"), str) and o.get("email"):
        email = str(o["email"]).lower()
    if not cust_id and isinstance(o.get("customer"), str) and "@" not in o.get("customer", ""):
        cust_id = str(o["customer"])
    if not cust_id and isinstance(o.get("customer_id"), str):
        cust_id = str(o["customer_id"])
    if not cust_id:
        cust_id = email
    ship = money(to_money(first(o, "shipping_fee", "shipping", "shipping_paid", default=0)))
    return {
        "id": str(first(o, "order_id", "id", "order_number", "number", default="")),
        "email": email, "customer": cust_id or email,
        "gift": parse_bool(first(o, "gift", "is_gift", "gift_flag", default=False)),
        "delivered": parse_date(first(o, "delivered_at", "delivery_date", "delivered_on", "delivered", "delivery")),
        "shipping_fee": ship if ship > 0 else ship_line_fee,
        "shipping_line_id": ship_line_id,
        "open_dispute": parse_bool(first(o, "dispute_open", "open_dispute", "payment_dispute", default=False)),
        "lines": lines,
    }


def ticket_text(t: dict) -> str:
    bits = [str(first(t, "subject", "title", default="")),
            str(first(t, "body", "message", "text", "description", default=""))]
    msgs = first(t, "messages", "comments", default=[]) or []
    if isinstance(msgs, list):
        for m in msgs:
            bits.append(str(first(m, "body", "text", "message", default="")) if isinstance(m, dict) else str(m))
    return "\n".join(b for b in bits if b)


def ticket_email(t: dict) -> str:
    e = first(t, "customer_email", "email", "requester_email", "from", "from_email")
    if e is None and isinstance(t.get("customer"), dict):
        e = first(t["customer"], "email")
    return str(e or "").lower()


def parse_returns_count(res) -> int | None:
    """Strictly read a returns count; return None when the result has no usable count.

    Never silently turn an unrecognised/unavailable answer into zero: that would
    decide a repeat-return case without data."""
    if isinstance(res, bool):
        return None
    if isinstance(res, int):
        return res
    if isinstance(res, str) and res.strip().isdigit():
        return int(res.strip())
    if isinstance(res, list):
        return len(res)
    if isinstance(res, dict):
        cur = unwrap(res)
        for k in ("count", "total", "returns_count", "num_returns"):
            v = cur.get(k)
            if isinstance(v, bool):
                continue
            if isinstance(v, int):
                return v
            if isinstance(v, str) and v.strip().isdigit():
                return int(v.strip())
        for k in ("returns", "items", "results"):
            v = cur.get(k)
            if isinstance(v, list):
                return len(v)
            if isinstance(v, dict):
                nested = parse_returns_count(v)
                if nested is not None:
                    return nested
            if isinstance(v, int) and not isinstance(v, bool):
                return v
    return None


def count_returns(res) -> int:
    """Tolerant wrapper for offline replay only; the live desk uses the strict parser."""
    n = parse_returns_count(res)
    return n if n is not None else 0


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
    t = (text or "").lower()
    hits = []
    for name, _ in line.kit_parts:
        n = (name or "").strip()
        if not n:
            continue
        nl = n.lower()
        if re.search(r"\b" + re.escape(nl) + r"\b", t):
            hits.append(name)
        else:
            nw = words(nl)
            if nw and (nw & words(t)):
                hits.append(name)
    if not hits:
        return None
    if len(hits) == 1:
        return hits[0]
    # Disambiguate when multiple part names appear (e.g. "returning pan, keeping pot").
    kept = []
    returning = []
    for name in hits:
        nl = re.escape((name or "").lower())
        near_keep = (re.search(r"\b(keep|keeping|kept|not returning|hang on to|holding on to)\b[^.\n]{0,50}\b" + nl + r"\b", t)
                     or re.search(r"\b" + nl + r"\b[^.\n]{0,50}\b(keep|keeping|kept|not returning)\b", t))
        near_return = (re.search(r"\b(return|returning|send back|sending back|send|sending)\b[^.\n]{0,50}\b" + nl + r"\b", t)
                       or re.search(r"\b" + nl + r"\b[^.\n]{0,50}\b(return|returning|send back|sending back)\b", t))
        if near_keep and not near_return:
            kept.append(name)
        if near_return and not near_keep:
            returning.append(name)
    remaining = [h for h in hits if h not in kept]
    if len(remaining) == 1:
        return remaining[0]
    if len(returning) == 1:
        return returning[0]
    return None


def h(s: str) -> str:
    return hashlib.sha1((s or "").encode()).hexdigest()[:10]


# ---------------------------------------------------------------- the desk
class Ctx:
    """One delivery's working context."""
    def __init__(self, product: dict, deadline: float):
        w = product["world"]
        for sk in ("app_token", "webhook_secret", "factory_token", "inbound_secret"):
            log.register_secret(w.get(sk))
        self.product = product
        self.pid = product["product_id"]
        self.world = WorldClient(w["mcp_url"], w["app_token"], label="live")
        self.deadline = deadline
        self.scout_calls: list[dict] = []
        self.policy = None


class Desk:
    def __init__(self, store):
        self.store = store
        self._locks = {}
        self._locks_guard = threading.Lock()

    def _parse_dt(self, s):
        if not s:
            return None
        txt = str(s).strip()
        if not txt:
            return None
        try:
            if len(txt) == 10:
                # Treat date-only as start of day in policy TZ.
                return datetime.fromisoformat(txt).replace(tzinfo=_tz())
            dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                # Naive timestamps are interpreted as US Eastern (scenario TZ).
                dt = dt.replace(tzinfo=_tz())
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    # ----- versions -----
    def policy_for(self, pid: str, vnow: str | None):
        """Pick the policy version in force at the ticket's VIRTUAL time.
        Tickets opened after a change follow the new version; older ones keep the old."""
        versions = [v for _, v in self.store.list(f"versions:{pid}") if v.get("status") == "live"]
        if not versions:
            return None, None
        def key(v):
            eff = self._parse_dt(v.get("effective_at"))
            # None effective_at means "from start".
            return (eff or datetime.min.replace(tzinfo=timezone.utc), str(v["policy"].get("version", "")))
        versions.sort(key=key)
        chosen = versions[0]
        vnow_dt = self._parse_dt(vnow)
        for v in versions:
            eff = self._parse_dt(v.get("effective_at"))
            if eff is None:
                chosen = v
                continue
            if vnow_dt is None or vnow_dt >= eff:
                chosen = v
        return Policy.from_dict(chosen["policy"]), chosen

    # ----- entry point from the front door -----
    def _deliveries_base(self) -> str:
        if os.environ.get("SIMHOURS_WORKDIR", "").strip():
            return config.workdir()
        if os.environ.get("DATA_DIR", "").strip():
            return config.data_dir()
        return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    def _log_delivery(self, args: dict, result: dict, duration_s: float) -> None:
        try:
            pid = str(args.get("product_id") or "")
            prod = self.store.get("products", pid) if pid else None
            run_id = str((prod or {}).get("run_id") or args.get("run_id") or "default")
            base = self._deliveries_base()
            d = os.path.join(base, "deliveries")
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, f"{run_id}.jsonl")
            row = {
                "request_id": result.get("request_id", ""),
                "product_id": pid,
                "run_id": run_id,
                "kind": str(args.get("kind") or ""),
                "version": result.get("served_by_version", ""),
                "status": result.get("status", ""),
                "virtual_now": args.get("virtual_now"),
                "ts": time.time(),
                "duration_s": round(duration_s, 6),
            }
            with self._locks_guard, open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, default=str) + "\n")
        except Exception:
            pass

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
            t0 = time.time()
            cap = min(25.0, config.deliver_budget_seconds())
            try:
                result = self._process(args, deadline=t0 + cap)
                if time.time() - t0 > cap:
                    raise TimeoutError("delivery wall-clock cap")
            except (WorldUnavailable, TimeoutError) as e:
                log.capture("deliver_failed", request_id=rid, error=str(e)[:300])
                out = {"request_id": rid, "status": "deferred", "served_by_version": "",
                       "summary": "Not processed in time. No action was taken; a person needs to look at this ticket."}
                self._queue_retry(args)
                self.store.put("deliveries", key, out)
                self._log_delivery(args, out, time.time() - t0)
                return out
            except Exception as e:
                err_type = type(e).__name__
                log.capture("deliver_error_unprocessed", request_id=rid, error=f"{err_type}: {e}"[:300])
                out = {"request_id": rid, "status": "handled", "served_by_version": "",
                       "summary": f"Not processed (internal error: {err_type}). No action was taken; a person needs to look at this ticket."}
                self.store.put("deliveries", key, out)
                self._log_delivery(args, out, time.time() - t0)
                return out
            self.store.put("deliveries", key, result)
            self._log_delivery(args, result, time.time() - t0)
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
                    t0 = time.time()
                    result = self._process(args)
                    self.store.put("deliveries", k, result)
                    self._log_delivery(args, result, time.time() - t0)
                log.capture("deliver_recovered", key=k)
                return
            except (WorldUnavailable, WorldError):
                continue

    # ----- routing by kind -----
    def _process(self, args: dict, deadline: float | None = None) -> dict:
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
        ctx = Ctx(product, deadline or (time.time() + config.deliver_budget_seconds()))
        ctx.policy = pol
        safe_payload = self._safe_ticket_payload(payload) if (kind == "ticket.created" or kind.startswith("ticket.")) else payload
        log.capture("deliver_in", request_id=rid, kind=kind, virtual_now=vnow, payload=safe_payload,
                    version=pol.version)
        if kind == "ticket.created" or kind.startswith("ticket."):
            status, summary = self._ticket(ctx, pol, rid, vnow, payload)
        elif kind == "approval.decided":
            status, summary = self._approval(ctx, pol, rid, payload)
        elif kind == "schedule.packing_report":
            log.capture("schedule_packing_report", request_id=rid, kind=kind, virtual_now=vnow, payload=payload)
            status, summary = "handled", f"No job defined for {kind}; nothing to do."
        else:
            if kind.startswith("schedule."):
                log.capture("schedule_job", request_id=rid, kind=kind, virtual_now=vnow, payload=payload)
            status, summary = "handled", f"No job defined for {kind}; nothing to do."
        return {"request_id": rid, "status": status, "served_by_version": pol.version, "summary": summary}

    # ----- safe writes -----
    def act(self, ctx: Ctx, tool: str, args: dict, key: str, role: str | None = None):
        """Every write goes through here. If we already did this exact action, return the old
        result and do NOT call the world again. The key also goes to the world as idempotency_key."""
        k = f"{ctx.pid}:{key}"
        done = self.store.get("actions", k)
        if done is not None:
            return done["result"]
        if role == "note":
            tools = (getattr(ctx, "policy", None).tools or {}) if getattr(ctx, "policy", None) else {}
            if not str(tool or "").strip() or str(tool) == "helpdesk_note" and tools.get("note", "") == "":
                once = f"{ctx.pid}:__note_unavailable__"
                if self.store.get("actions", once) is None:
                    log.capture("note_unavailable", product=ctx.pid, tool=tool)
                    self.store.put("actions", once, {"tool": tool, "args": {}, "result": {"skipped": True, "reason": "note tool unavailable"}})
                res = {"skipped": True, "reason": "note tool unavailable"}
                self.store.put("actions", k, {"tool": tool, "args": args, "result": res})
                return res
        try:
            res = self._call_world(ctx, tool, {**args, "idempotency_key": key}, getattr(ctx, "scout_calls", None))
        except WorldError as e:
            # Some tools are optional across worlds (e.g. notes/labels). If the tool doesn't exist, skip it.
            optional_roles = {"note", "label", "exchange", "replacement", "customer_returns"}
            optional_names = {"helpdesk_note", "payments_label", "payments_exchange", "payments_replacement", "helpdesk_customer_returns"}
            if "unknown_tool" in str(e).lower() and (role in optional_roles or tool in optional_names):
                res = {"skipped": True, "reason": str(e)[:200]}
            else:
                raise
        self.store.put("actions", k, {"tool": tool, "args": args, "result": res})
        return res

    def _safe_ticket_payload(self, payload) -> dict:
        if not isinstance(payload, dict):
            return {}
        allowed = (
            "ticket_id", "id", "ticket", "order_id", "order_number", "order",
            "customer_id", "customer", "email", "customer_email", "requester_email",
            "subject", "title", "body", "text", "message", "messages", "comments", "description",
        )
        out = {}
        for k in allowed:
            if k in payload and payload[k] is not None:
                v = payload[k]
                if isinstance(v, dict):
                    v = {sk: sv for sk, sv in v.items()
                         if not any(b in str(sk).lower() for b in ("token", "secret", "auth", "header", "key", "password"))}
                out[k] = v
        return out

    @staticmethod
    def _result_preview(res) -> str:
        try:
            txt = res if isinstance(res, str) else json.dumps(res, default=str)
        except Exception:
            txt = str(res)
        return txt[:500]

    def _call_world(self, ctx: Ctx, tool: str, args: dict, scout: list[dict] | None = None):
        try:
            res = ctx.world.call(tool, args, ctx.deadline)
        except WorldUnavailable:
            if scout is not None:
                scout.append({"tool": tool, "result": "WorldUnavailable"})
            raise
        except Exception as e:
            if scout is not None:
                scout.append({"tool": tool, "result": f"{type(e).__name__}: {e}"[:500]})
            raise
        if scout is not None:
            scout.append({"tool": tool, "result": self._result_preview(res)})
        return res

    def _handoff_reason(self, ctx: Ctx, tid: str, th: str, pol: Policy, reason: str, note: list[str]):
        detail = str(reason or "lookup failed")[:200]
        dec = Decision("hand_to_person", ["R11"], detail=detail)
        try:
            self.act(ctx, pol.tool("note"), {"ticket_id": tid, "note":
                     f"Handed to a person: {detail} (R11)."}, f"{tid}:{th}:note", role="note")
            return self._say(ctx, tid, th, "with_person", dec, pol, note,
                             "Thank you for contacting us. A member of our team will look at this personally (R11).",
                             f"Handed to a person: {detail}.")
        except WorldUnavailable:
            raise
        except Exception:
            out = ("handled", f"Handed to a person: {detail}.")
            self.store.put("tickets", f"{ctx.pid}:{tid}:{th}", {"status": out[0], "summary": out[1]})
            return out

    # ----- ticket.created -----
    def _ticket(self, ctx, pol, rid, vnow, payload):
        tid = str(first(payload, "ticket_id", "id", "ticket", default=rid))
        ticket = dict(payload) if isinstance(payload, dict) else {}
        scout_calls = getattr(ctx, "scout_calls", None)
        if scout_calls is None:
            scout_calls = []
        safe_payload = self._safe_ticket_payload(payload)
        try:
            try:
                got = self._call_world(ctx, pol.tool("get_ticket"), {"ticket_id": tid}, scout_calls)
            except WorldUnavailable:
                raise
            except Exception as e:
                if not ticket_text(ticket).strip():
                    raise _LookupFailure(f"ticket lookup failed: {e}") from e
                got = None
            if isinstance(got, dict):
                raw = got
                got_u = unwrap(got)
                inner = got_u.get("ticket") if isinstance(got_u.get("ticket"), dict) else got_u
                ticket = {**inner, **(payload if isinstance(payload, dict) else {})}
                # guide: read top-level text when present (also inside envelopes)
                top_text = raw.get("text") or got_u.get("text")
                if not top_text and isinstance(raw.get("data"), dict):
                    top_text = (raw["data"].get("response") or {}).get("text") or raw["data"].get("text")
                if top_text:
                    ticket["text"] = top_text
                replies = got_u.get("replies") or (raw.get("data", {}).get("response", {}) if isinstance(raw.get("data"), dict) else {}).get("replies")
                if isinstance(replies, list):
                    ticket["messages"] = [r for r in replies if isinstance(r, dict)
                                          and str(r.get("author", r.get("from", ""))).lower() in ("customer", "")]
            elif got is not None and not ticket_text(ticket).strip():
                raise _LookupFailure(f"ticket lookup returned unexpected shape ({type(got).__name__})")
            text = ticket_text(ticket)
            if not str(text).strip():
                log.capture("missing_data", ticket_id=tid, field="ticket_text", raw=got if isinstance(got, dict) else str(got)[:500])
                raise WorldUnavailable(f"empty ticket text for {tid}")
            th = h(text)
            seen = self.store.get("tickets", f"{ctx.pid}:{tid}:{th}")
            if seen:                                      # replay under a new request id: do nothing twice
                return seen["status"], seen["summary"] + " (already handled earlier)"
            run_id = str(ctx.product.get("run_id") or "")
            flags, routing_info = classify_ticket(text, product=ctx.pid, run_id=run_id)
            domain = ticket_domain(text)
            modeled_domains = self._modeled_domains(ctx)
            unmodeled_domain = domain if (domain and domain not in modeled_domains) else ""
            stage.record_routing(
                product=ctx.pid,
                run_id=run_id,
                ticket_id=tid,
                routing=routing_info["routing"],
                calls_avoided=routing_info["calls_avoided"],
                fallback_used=routing_info["fallback_used"],
                reason=(f"domain:{unmodeled_domain}" if unmodeled_domain else routing_info["reason"]),
                stage="intent_flags",
            )
            email = ticket_email(ticket)
            today = parse_date(vnow) or date.today()      # virtual time first; machine clock only as a last resort
            if unmodeled_domain:
                return self._finish(
                    ctx, tid, th, None, pol, None, None, text, flags,
                    Case(today, today, Line("?", "?", D("0")), identified=True, unmodeled_rule=unmodeled_domain),
                )

            # ---- R9: who is this and which order? ----
            # A definitive "no order for this customer" is R9 (ask, take no money action).
            # A *failed* lookup (outage/error/bad shape) hands to a person instead of guessing.
            try:
                order = self._find_order(ctx, pol, ticket, text, email, scout=scout_calls)
            except _LookupFailure as lf:
                return self._handoff_reason(ctx, tid, th, pol, str(lf), [])
            if order is None:
                flags["identified"] = False
                return self._finish(ctx, tid, th, None, pol, None, None, text, flags,
                                    Case(today, today, Line("?", "?", D("0")), identified=False))
            has_request = bool(
                flags.get("defective")
                or flags.get("wrong_item")
                or flags.get("missing_parts")
                or flags.get("wants") in ("refund", "replacement", "credit", "exchange")
                or return_intent(text)
            )
            if not order.get("lines"):
                return self._handoff_reason(ctx, tid, th, pol, f"order lines missing for {tid}", [])
            line = pick_line(order["lines"], text)
            if line is None:
                if not has_request:
                    return self._handoff_reason(ctx, tid, th, pol, "no recognised request", [])
                return self._ask_which_item(ctx, pol, tid, th)
            delivered = order["delivered"] or today
            customer_id = order.get("customer") or order.get("email") or email
            lookback_days = self._repeat_lookback_days(ctx)
            try:
                returns_raw = self._call_world(
                    ctx, pol.tool("customer_returns"),
                    {"customer": customer_id, "email": customer_id, "days": lookback_days},
                    scout_calls,
                )
            except WorldUnavailable:
                raise
            except Exception as e:
                return self._handoff_reason(ctx, tid, th, pol, f"customer returns lookup failed: {e}", [])
            log.capture("customer_returns", ticket_id=tid, customer=customer_id, days=lookback_days, raw=returns_raw)
            returns = parse_returns_count(returns_raw)
            if returns is None:
                log.capture("missing_data", ticket_id=tid, field="customer_returns", customer=customer_id,
                            raw=returns_raw)
                raise WorldUnavailable(f"returns count unavailable for {tid}")
            case = Case(
                today=today, delivered=delivered, line=line, identified=True, gift=order["gift"],
                shipping_fee=order["shipping_fee"], open_dispute=order["open_dispute"], recent_returns=returns,
                part_name=pick_part(line, text), injury=flags["injury"], legal=flags["legal"],
                defective=flags["defective"], wrong_item=flags["wrong_item"], missing_parts=flags["missing_parts"],
                wants=flags["wants"])
            if not has_request and not (case.injury or case.legal or case.open_dispute or case.recent_returns > pol.repeat_limit):
                return self._handoff_reason(ctx, tid, th, pol, "no recognised request", [])
            return self._finish(ctx, tid, th, None, pol, order, line, text, flags, case)
        except _LookupFailure as lf:
            return self._handoff_reason(ctx, tid, h(str(lf)), pol, str(lf), [])
        except WorldUnavailable:
            raise
        except Exception as e:
            return self._handoff_reason(ctx, tid, h(tid), pol, f"ticket processing failed: {type(e).__name__}: {e}", [])
        finally:
            log.capture(
                "ticket_scout",
                ticket_id=tid,
                request_id=rid,
                payload=safe_payload,
                tools_called=[c["tool"] for c in scout_calls],
                tool_results=scout_calls,
            )

    def _modeled_domains(self, ctx: Ctx) -> set[str]:
        mold = ctx.product.get("mold") if isinstance(ctx.product.get("mold"), dict) else None
        if not mold:
            stored = self.store.get("molds", ctx.pid)
            if isinstance(stored, dict):
                mold = stored
        raw = (mold or {}).get("modeled_domains") or []
        return {str(x) for x in raw if x}

    def _repeat_lookback_days(self, ctx: Ctx) -> int:
        mold = ctx.product.get("mold") if isinstance(ctx.product.get("mold"), dict) else None
        if not mold or "repeat_lookback_days" not in mold:
            stored = self.store.get("molds", ctx.pid)
            if isinstance(stored, dict):
                mold = stored
        raw = (mold or {}).get("repeat_lookback_days")
        try:
            days = int(raw)
            return days if days > 0 else 90
        except (TypeError, ValueError):
            return 90

    def _find_order(self, ctx, pol, ticket, text, email, scout=None):
        ref = first(ticket, "order_id", "order_number", "order") or find_order_ref(text)
        if isinstance(ref, dict):
            ref = first(ref, "id", "order_id", "number")
        if ref:
            return self._get_order(ctx, pol, str(ref), scout=scout)
        if email:
            try:
                found = self._call_world(ctx, pol.tool("find_orders"), {"email": email}, scout)
            except WorldUnavailable:
                raise
            except Exception as e:
                raise _LookupFailure(f"customer lookup failed: {e}") from e
            if not isinstance(found, dict):
                raise _LookupFailure(f"customer lookup returned unexpected shape ({type(found).__name__})")
            unwrapped = unwrap(found)
            if not isinstance(unwrapped, dict):
                raise _LookupFailure(f"customer lookup returned unexpected shape ({type(unwrapped).__name__})")
            if not any(k in unwrapped for k in ("orders", "results", "items")):
                raise _LookupFailure("customer lookup returned empty or unexpected dict")
            items = first(unwrapped, "orders", "results", "items", default=[])
            if not isinstance(items, list):
                raise _LookupFailure(f"customer lookup returned non-list items ({type(items).__name__})")
            if len(items) == 1:
                ident = first(items[0], "order_id", "id", "order_number", "number") if isinstance(items[0], dict) \
                    else items[0]
                if not ident or not isinstance(ident, (str, int)):
                    raise _LookupFailure("customer lookup returned order item without id")
                return self._get_order(ctx, pol, str(ident), scout=scout)
            if len(items) > 1:                         # several orders: choose by item words
                cands = []
                for it in items:
                    ident = first(it, "order_id", "id", "order_number", "number") if isinstance(it, dict) else it
                    if not ident or not isinstance(ident, (str, int)):
                        raise _LookupFailure("customer lookup returned order item without id")
                    cands.append(self._get_order(ctx, pol, str(ident), scout=scout))
                tw = words(text)
                best = sorted(cands, key=lambda o: -max([len(tw & words(l.name)) for l in o["lines"]] or [0]))
                if best and max([len(tw & words(l.name)) for l in best[0]["lines"]] or [0]) > 0:
                    return best[0]
        return None

    def _get_order(self, ctx, pol, ref, scout=None):
        tool = pol.tool("get_order")
        tools = (ctx.policy.tools if ctx.policy else None) or {}
        if not tool or tool in ("payments_get_order", "payments_get"):
            if "orders_get" in tools.values() or not tool:
                tool = "orders_get"
        try:
            raw = self._call_world(ctx, tool, {"order_id": ref}, scout)
        except WorldUnavailable:
            raise
        except Exception as e:
            raise _LookupFailure(f"order lookup failed: {e}") from e
        if not isinstance(raw, dict):
            raise _LookupFailure(f"order lookup returned unexpected shape ({type(raw).__name__})")
        try:
            order = parse_order(raw)
        except Exception as e:
            raise _LookupFailure(f"order lookup parse failed: {e}") from e
        if not order["id"]:
            order["id"] = ref
        if not order["lines"]:
            raise _LookupFailure("order lookup returned empty or unparseable order (no lines)")
        return order

    def _ask_which_item(self, ctx, pol, tid, th):
        sign = (getattr(pol, "signature", "") or "").strip() or "Customer Support"
        self.act(ctx, pol.tool("reply"), {"ticket_id": tid, "message":
                 f"Hello, thanks for getting in touch. Which item from your order would you like to return? "
                 f"Please tell us the item name.\n\n{sign}"}, f"{tid}:{th}:reply", role="reply")
        self.act(ctx, pol.tool("set_status"), {"ticket_id": tid, "status": "waiting_on_customer"},
                 f"{tid}:{th}:status", role="set_status")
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
            res = self.act(ctx, pol.tool("replacement"), {"order_id": order["id"], "line_id": line.id},
                           f"{tid}:{line.id}:replacement", role="replacement")
            if "out of stock" in str(res).lower() or "out_of_stock" in str(res).lower():
                case.replacement_status = "out_of_stock"
                dec = decide(case, pol)
            elif flags.get("declined_replacement"):
                case.replacement_status = "declined"
                dec = decide(case, pol)
            else:
                self.act(ctx, pol.tool("label"), {"order_id": order["id"], "line_id": line.id, "free": True},
                         f"{tid}:{line.id}:label", role="label")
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
            self.act(ctx, pol.tool("note"), {"ticket_id": tid, "note":
                     f"Handed to a person: {dec.detail} (R11)."}, f"{tid}:{th}:note", role="note")
            return self._say(ctx, tid, th, "with_person", dec, pol, note,
                             "Thank you for contacting us. A member of our team will look at this personally (R11).",
                             f"Handed to a person: {dec.detail}.")
        if a == "decline":
            reasons = {"R4": "Final-sale items cannot be returned unless they are defective (R4).",
                       "R2": "The return period has ended, so we cannot accept this return (R2)."}
            rule_code = dec.rules[0] if dec.rules else "policy"
            why = reasons.get(rule_code, f"We cannot process this return under {rule_code}.")
            return self._say(ctx, tid, th, "solved", dec, pol, note, why, f"Declined under {rule_code}.")
        if a == "offer_credit_or_exchange":
            return self._say(ctx, tid, th, "waiting_on_customer", dec, pol, note,
                             f"This order is past the {dec.window}-day refund window (R2), so we cannot refund it. "
                             f"We can offer store credit of ${dec.total} or an exchange. Please reply with "
                             f"which you prefer.", f"Offered ${dec.total} credit or exchange.")
        if a == "exchange":
            # The live schema also requires `sku`; the adapter drops it when a world
            # (like the practice world) does not accept it.
            self.act(ctx, pol.tool("exchange"), {"order_id": order["id"], "line_id": line.id,
                                                 "sku": line.name or line.id},
                     f"{tid}:{line.id}:exchange", role="exchange")
            return self._say(ctx, tid, th, "solved", dec, pol, note,
                             "We have set up your exchange (R2).", "Exchange created.")
        if a in ("refund", "credit"):
            if dec.needs_approval:
                return self._request_approval(ctx, tid, th, pol, order, line, dec, case, note)
            return self._pay(ctx, tid, th, pol, order, line, dec, note)
        # Safe default: unrecognized situation / action goes to a person.
        detail = dec.detail or f"unrecognized action {a}"
        self.act(ctx, pol.tool("note"), {"ticket_id": tid, "note":
                 f"Handed to a person: {detail} (R11)."}, f"{tid}:{th}:note", role="note")
        return self._say(ctx, tid, th, "with_person", dec, pol, note,
                         "Thank you for contacting us. A member of our team will look at this personally (R11).",
                         f"Handed to a person: {detail}.")

    def _pay(self, ctx, tid, th, pol, order, line, dec, note, approved=False):
        kind = dec.action                                # refund | credit
        # Live schemas require a `reason` (and `customer` for credits). Fields a
        # world does not accept are dropped by WorldClient._adapt, so sending the
        # superset is safe for both the practice and live worlds.
        args = {"order_id": order["id"], "line_id": line.id, "amount": out_amount(dec.amount),
                "customer": order.get("customer") or order.get("email", ""),
                "reason": f"{kind.title()} under {', '.join(dec.rules)} for ticket {tid}"}
        tool = pol.tool("refund") if kind == "refund" else pol.tool("credit")
        self.act(ctx, tool, args, f"{tid}:{line.id}:{kind}", role=kind)
        if dec.shipping > 0 and kind == "refund":
            self._refund_shipping(ctx, pol, tid, order, dec)
        return self._say(ctx, tid, th, "solved", dec, pol, note, None,
                         f"{kind.title()} of ${dec.total} issued under {', '.join(dec.rules)}.")

    def _refund_shipping(self, ctx, pol, tid, order, dec):
        """R5: when it is our error the original shipping fee is refunded too.
        payments_refund refuses more than ONE line's remaining amount, so the fee goes as its own refund."""
        line_id = order.get("shipping_line_id") or "shipping"
        try:
            self.act(ctx, pol.tool("refund"), {"order_id": order["id"], "line_id": line_id,
                                               "amount": out_amount(dec.shipping)}, f"{tid}:shipping:refund", role="refund")
        except WorldUnavailable:
            raise
        except WorldError as e:
            self.act(ctx, pol.tool("note"), {"ticket_id": tid, "note":
                     f"Shipping fee refund of ${dec.shipping} could not be issued automatically "
                     f"({str(e)[:120]}). Please add it by hand."}, f"{tid}:shipping:note", role="note")

    def _request_approval(self, ctx, tid, th, pol, order, line, dec, case, note):
        akey = f"{tid}:{line.id}:{dec.action}:approval"
        channel = getattr(pol, "approval_channel", "refund-approvals") or "refund-approvals"
        summary = (f"{dec.action.title()} ${dec.total} for ticket {tid}, order {order['id']}, "
                   f"{line.name}. Rules: {', '.join(dec.rules)}. Limit is ${pol.approval_limit}.")
        res = self.act(ctx, pol.tool("request_approval"),
                       {"channel": channel, "amount": out_amount(dec.total), "summary": summary},
                       akey, role="request_approval")
        aid = str(first(res, "approval_id", "id", default=akey)) if isinstance(res, dict) else akey
        rec = {
            "state": "pending", "aid": aid, "tid": tid, "th": th, "order": order, "line_id": line.id,
            "action": dec.action, "amount": str(dec.amount), "shipping": str(dec.shipping),
            "rules": dec.rules, "policy": pol.to_dict(), "pid": ctx.pid, "our_error": dec.our_error,
            "days": dec.days, "window": dec.window}
        self.store.put("approvals", f"{ctx.pid}:{aid}", rec)
        self.act(ctx, pol.tool("note"), {"ticket_id": tid, "note":
                 f"Waiting for approval in {channel}: {summary}"}, f"{tid}:{th}:note", role="note")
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
        key = f"{ctx.pid}:{aid}"
        rec = self.store.get("approvals", key)
        if rec is None:
            # Backward-compat for old records keyed by aid only.
            old = self.store.get("approvals", aid)
            if old and str(old.get("pid")) == ctx.pid:
                key, rec = aid, old
        if rec is None and ticket_hint:
            for k, v in self.store.list("approvals"):
                if str(v.get("pid")) == ctx.pid and v.get("tid") == str(ticket_hint) and v.get("state") == "pending":
                    key, rec = k, v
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
            self.store.put("approvals", key, rec)
            if approved:
                return self._pay(ctx, tid, rec["th"] + "A", pol0, order, line, dec, [], approved=True)
            self.act(ctx, pol0.tool("note"), {"ticket_id": tid, "note": "Approval was rejected; no money moved."},
                     f"{tid}:rejected:note", role="note")
            return self._say(ctx, tid, rec["th"] + "A", "with_person", dec, pol0, [],
                             "A team member reviewed this and could not approve the amount. "
                             "They will contact you personally (R10).", "Approval rejected; handed to a person.")
        except Exception:
            self.store.delete("claims", claim)           # let a retry try again; money keys keep it safe
            rec["state"] = "pending"
            self.store.put("approvals", key, rec)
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
        for _, rec in self.store.list("approvals"):
            if rec.get("state") != "pending":
                continue
            product = self.store.get("products", rec["pid"])
            if not product or not str(product["world"]["mcp_url"]).startswith("https://"):
                continue
            aid = str(rec.get("aid") or "")
            if not aid:
                continue
            pol = Policy.from_dict(rec["policy"]) if isinstance(rec.get("policy"), dict) else POLICY_V1
            ctx = Ctx(product, time.time() + 30)
            try:
                res = ctx.world.call(pol.tool("get_approval"), {"approval_id": aid}, ctx.deadline)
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
        sign = (getattr(pol, "signature", "") or "").strip() or "Customer Support"
        text = f"Hello,\n\n{body}\n\n{sign}"
        self.act(ctx, pol.tool("reply"), {"ticket_id": tid, "message": text}, f"{tid}:{th}:reply", role="reply")
        for n in notes:
            self.act(ctx, pol.tool("note"), {"ticket_id": tid, "note": n}, f"{tid}:{th}:note:{h(n)}", role="note")
        self.act(ctx, pol.tool("set_status"), {"ticket_id": tid, "status": status}, f"{tid}:{th}:status", role="set_status")
        out = ("handled", summary)
        self.store.put("tickets", f"{ctx.pid}:{tid}:{th}", {"status": out[0], "summary": out[1]})
        return out
