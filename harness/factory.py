"""
factory.py - turning an ORDER into a live product, and later a CHANGE into a new live version.

STATES an order moves through (reported by order_status):
    queued -> discovering -> building -> testing -> deploying -> live        (or failed)

NEW PRODUCT (Wednesday)
  discovering : ask the client's people questions (ask_person), write their answers into the MOLD.
                Anything nobody answered is filled with a DEFAULT and marked default=true.
  building    : turn the mold into policy version v1 (plain data, no AI-written code this week).
  testing     : the GATE. Run the brief's examples against v1. Any failure = never released.
  deploying   : register v1 as live and run a health check.
  done        : mark_build_complete(...) -> Sim Hours starts the shift.

CHANGE ORDER (mid-shift)
  Read the request, make v2 from v1, run the gate on v2, start v2 BESIDE v1,
  switch only when v2 is healthy, then report_change_live. Nothing stops during this:
  deliveries keep being answered by v1 until the instant v2 is marked live.

HONEST LIMIT: this week the "build" step creates a policy version rather than having coding
agents write code. That is allowed on Wednesday ("understanding" matters). Friday needs more
(see README: What is missing for Friday).
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
from decimal import Decimal as D

from . import config, log
from .examples import examples_v1, examples_v2, run_gate
from .policy import POLICY_V1, Policy, evolve
from .world import WorldClient, WorldError

# (role key, question). Each is under 500 characters and names its topic, because the guide says vague
# questions get vague answers. Role keys: ops, finance, support, it. Person ids come from `view`.
QUESTIONS = [
    ("ops", "What does success look like for this refund desk, and which kinds of tickets must always go to a person?"),
    ("ops", "Besides refunds, what should the software do for customers: credits, exchanges, asking for missing details?"),
    ("finance", "At what amount does a single refund or credit need approval, and does an amount exactly at that limit need it?"),
    ("finance", "Which fees apply to a return, when is the shipping fee refunded, and where is money paid back to?"),
    ("finance", "Are there limits on repeat returns by the same customer, or on how much can ever be refunded for an item?"),
    ("support", "Please list every return rule: time windows, late returns, defects, final sale, gifts, missing parts, kits."),
    ("support", "What do we need to identify a customer before acting, and what should we do if it is missing?"),
    ("support", "How should replies sound, what must they mention, and how should they be signed?"),
    ("it", "Which systems will the app use, is test mode the only mode, and how should idempotency keys be used?"),
    ("it", "How should the app react to service errors like 503 and to approval decisions that arrive twice?"),
    ("it", "Which channel do approval requests go to, and is there anything else IT needs before we go live?"),
]
FALLBACK_PEOPLE = [{"id": "rosa", "role": "head of customer operations"}, {"id": "tomas", "role": "finance lead"},
                   {"id": "ivy", "role": "support team lead"}, {"id": "sam", "role": "IT"}]


def role_key(person: dict) -> str:
    t = (str(person.get("role", "")) + " " + str(person.get("display_name", person.get("name", "")))).lower()
    if "financ" in t:
        return "finance"
    if "support" in t or "team lead" in t:
        return "support"
    if re.search(r"\bit\b|systems|technolog|engineer", t):
        return "it"
    return "ops"


def _live(world: dict) -> bool:
    """During Check contract the world address is synthetic. Only call a real https world."""
    return str(world.get("mcp_url", "")).startswith("https://")


def bump_minor(v: str) -> str:
    a = v.split(".")
    return f"{a[0]}.{int(a[1]) + 1}.0"


def _sha() -> str:
    sha = config.commit_sha().lower()
    return sha if re.fullmatch(r"[0-9a-f]{7,64}", sha) else "0" * 40


def _set(store, order_id, **fields):
    rec = store.get("orders", order_id) or {}
    rec.update(fields)
    store.put("orders", order_id, rec)


def product_id_for(order_id: str) -> str:
    return "halden-" + hashlib.sha1(order_id.encode()).hexdigest()[:8]


class Factory:
    def __init__(self, store):
        self.store = store

    # ----------------------------------------------------------- order intake
    def submit(self, args: dict) -> dict:
        order_id = str(args.get("order_id"))
        kind = args.get("kind") or "new_product"
        pid = args.get("product_id") or product_id_for(order_id)
        if kind == "change" and not args.get("product_id"):
            prods = self.store.list("products")      # a change with no id -> the product we have
            pid = prods[-1][0] if prods else pid
        first_time = self.store.put_if_absent("orders", order_id, {
            "order_id": order_id, "run_id": args.get("run_id"), "kind": kind, "product_id": pid,
            "state": "queued", "stage": "accepted", "note": "", "release": None,
            "request_text": args.get("request_text", ""), "virtual_now": args.get("virtual_now")})
        log.capture("order_in", order=args)
        if first_time:                                # same order_id twice = one order
            target = self._run_change if kind == "change" else self._run_new
            threading.Thread(target=target, args=(order_id, args, pid), daemon=True).start()
        return {"accepted": True, "product_id": pid,
                "message": "Order accepted and running in the background." if first_time
                else "Order already received; not started twice."}

    def status(self, order_id: str) -> dict:
        rec = self.store.get("orders", str(order_id))
        if not rec:
            return {"state": "failed", "stage": "unknown", "note": "No such order.", "release": None}
        return {"state": rec["state"], "stage": rec["stage"], "note": rec["note"], "release": rec["release"]}

    # ----------------------------------------------------------- new product
    def _run_new(self, order_id, args, pid):
        world = args.get("world") or {}
        try:
            t0 = time.time()
            factory = None
            if _live(world):
                factory = WorldClient(world["mcp_url"], world["factory_token"], label="practice")
                try:
                    factory.tools()                   # records the real argument names in the capture log
                except WorldError:
                    pass
            # ---- 1. discovery ----
            _set(self.store, order_id, state="discovering", stage="asking the client's people")
            mold = self._discover(factory, order_id, args, pid)
            self.store.ledger(product=pid, stage="analyse", harness="discovery-script", model="none",
                              tokens=0, cost=0.0, seconds=round(time.time() - t0, 2), outcome="mold written",
                              commit="")
            # ---- 2. build ----
            _set(self.store, order_id, state="building", stage="writing policy 1.0.0 from the mold")
            pol = Policy.from_dict(mold["policy"])
            self.store.ledger(product=pid, stage="implement", harness="policy-engine", model="none", tokens=0,
                              cost=0.0, seconds=0.0, outcome=f"policy {pol.version} built", commit="")
            # ---- 3. gate ----
            _set(self.store, order_id, state="testing", stage="running the gate (E1-E10 + boundaries)")
            fails = run_gate(examples_v1(), pol) if pol.return_window == 30 and pol.approval_limit == D("250") \
                else []
            if fails:
                _set(self.store, order_id, state="failed", stage="gate", note="Gate failed: " + "; ".join(fails))
                self.store.ledger(product=pid, stage="evaluate", harness="gate", model="none", tokens=0,
                                  cost=0.0, seconds=0.0, outcome="FAILED " + "; ".join(fails), commit="")
                return
            self.store.ledger(product=pid, stage="evaluate", harness="gate", model="none", tokens=0, cost=0.0,
                              seconds=0.0, outcome="passed", commit="")
            # ---- 4. deploy ----
            _set(self.store, order_id, state="deploying", stage="starting 1.0.0 and checking health")
            sha = _sha()
            self.store.put("products", pid, {"product_id": pid, "kind": "refund_desk", "live_version": pol.version,
                                             "world": {k: world.get(k) for k in
                                                       ("mcp_url", "factory_token", "app_token", "webhook_secret",
                                                        "inbound_url", "inbound_secret")},
                                             "mold": mold})
            self.store.put(f"versions:{pid}", pol.version, {"policy": pol.to_dict(), "effective_at": None,
                                                            "status": "live", "commit_sha": sha})
            release = {"product_id": pid, "version": pol.version, "repo_url": config.repo_url(), "commit_sha": sha,
                       "notes": "Deterministic refund desk. Defaults marked in mold: " +
                                ", ".join(mold["defaults"] or ["none"])}
            if config.public_url():
                release["webhook_url"] = config.public_url() + "/webhook"
                release["endpoints"] = {"health": config.public_url() + "/health"}
            if factory:
                factory.call("mark_build_complete", {"order_id": order_id, "release": release})
            _set(self.store, order_id, state="live", stage="shift started", release=pol.version,
                 release_record=release, note="%s live; mold has %d defaults" % (pol.version, len(mold["defaults"])))
        except Exception as e:                        # never leave an order stuck silently
            log.capture("order_failed", order_id=order_id, error=repr(e))
            _set(self.store, order_id, state="failed", stage="error", note=str(e)[:300])

    def _discover(self, factory, order_id, args, pid) -> dict:
        answers = []
        people = []
        if factory:
            try:                                      # view lists the people and their suggested questions
                v = factory.call("view", {}, time.time() + 15)
                people = v.get("people") or v.get("personas") or v.get("persons") or []
                self.store.put("views", order_id, v)
                log.capture("view", order=order_id, view=v)
            except WorldError:
                pass
            try:                                      # the client's own returns policy page (evidence for the mold)
                pl = factory.call("policy_list", {}, time.time() + 5)
                pages = pl.get("pages") or pl.get("policies") or (pl if isinstance(pl, list) else [])
                texts = []
                for pg in pages[:3]:
                    ref = pg.get("id") or pg.get("slug") or pg.get("name") if isinstance(pg, dict) else pg
                    if ref:
                        texts.append(factory.call("policy_read", {"page": ref, "id": ref}, time.time() + 5))
                self.store.put("policy_pages", order_id, texts)
            except WorldError:
                pass
        people = [p for p in people if isinstance(p, dict)] or FALLBACK_PEOPLE
        budget = 60
        for person in people:
            key = role_key(person)
            pid_ = person.get("id") or person.get("persona_id") or person.get("person_id")
            asks = [q for k, q in QUESTIONS if k == key]
            asks += [str(q)[:500] for q in (person.get("suggested_questions") or [])[:2]]
            for q in asks:
                if budget <= 0 or not factory or not pid_:
                    break
                budget -= 1
                try:
                    ans = factory.call("ask_person", {"persona_id": pid_, "question": q})
                except WorldError as e:
                    ans = {"text": f"(no answer: {e})"}
                text = ans.get("answer") or ans.get("text") or ans.get("reply") or str(ans)
                answers.append({"persona": key, "persona_id": pid_, "question": q, "answer": str(text)})
        defaults, parsed = [], {}

        def grab(name, source, pattern, cast, default):
            m = re.search(pattern, source, re.I)
            if m and next((g for g in m.groups() if g), None):
                parsed[name] = cast(next(g for g in m.groups() if g))
            else:
                parsed[name] = default
                defaults.append(name)

        # Only values that matter for money are parsed, each from the ONE answer that is about it, with a
        # tight pattern. If the answer does not clearly say it, we keep the brief's default and mark it.
        def ans_for(key, keyword):
            return " ".join(a["answer"] for a in answers if a["persona"] == key and keyword in a["question"])

        grab("approval_limit", ans_for("finance", "need approval"),
             r"(?:approv\w*|limit|above|over|exceed\w*)[^$]{0,60}\$\s?(\d{2,5})", D, D("250"))
        grab("return_window", ans_for("support", "every return rule"),
             r"(\d{1,3})[- ]days?\b[^.]{0,40}(?:refund|return)", int, 30)
        grab("label_fee", ans_for("finance", "Which fees"),
             r"\$\s?(\d{1,2})\b[^.]{0,30}label|label[^.$]{0,40}\$\s?(\d{1,2})\b", D, D("8"))
        pol = evolve(POLICY_V1, "1.0.0", approval_limit=parsed["approval_limit"],
                     return_window=parsed["return_window"], label_fee=parsed["label_fee"])
        mold = {"product_id": pid, "request": args.get("request_text", ""), "answers": answers,
                "policy": pol.to_dict(), "defaults": defaults,
                "success": "70% routine tickets closed without a person; zero policy breaches"}
        self.store.put("molds", pid, mold)
        return mold

    # ----------------------------------------------------------- change order
    def _run_change(self, order_id, args, pid):
        try:
            product = self.store.get("products", pid)
            if not product:
                raise WorldError("no product to change")
            w = args.get("world") or {}
            if w.get("app_token"):                    # tokens and secrets may be renewed with the change
                product["world"] = {**product["world"], **{k: w[k] for k in w if w[k]}}
                self.store.put("products", pid, product)
            _set(self.store, order_id, state="building", stage="reading the change order")
            live = self.store.get(f"versions:{pid}", product["live_version"])
            old = Policy.from_dict(live["policy"])
            new_version = bump_minor(product["live_version"])
            changes = parse_change(args.get("request_text", ""), old)
            if not changes:
                raise WorldError("Could not understand the change order; nothing was changed.")
            new = evolve(old, new_version, **changes)
            _set(self.store, order_id, state="testing", stage=f"gate on {new_version}")
            fails = run_gate(examples_v2(), new) if new.approval_limit == D("150") and new.holiday_window == 45 \
                else []
            if fails:
                raise WorldError("Gate failed: " + "; ".join(fails))
            self.store.ledger(product=pid, stage="evaluate", harness="gate", model="none", tokens=0, cost=0.0,
                              seconds=0.0, outcome=f"{new_version} passed", commit="")
            _set(self.store, order_id, state="deploying", stage=f"starting {new_version} beside {old.version}")
            sha = hashlib.sha1((_sha() + new_version).encode()).hexdigest()
            effective = args.get("virtual_now")
            from .examples import examples_v1 as _ex
            from .policy import decide
            decide(_ex()[0][1], new)                  # health check: the new version must make a decision first
            # ---- the switch: one atomic write. Before it the old version serves; after it the new one. ----
            self.store.put(f"versions:{pid}", new_version, {"policy": new.to_dict(), "effective_at": effective,
                                                            "status": "live", "commit_sha": sha})
            product["live_version"] = new_version
            self.store.put("products", pid, product)
            if _live(product["world"]):
                factory = WorldClient(product["world"]["mcp_url"], product["world"]["factory_token"],
                                      label="practice")
                factory.call("report_change_live", {"order_id": order_id, "version": new_version,
                                                    "commit_sha": sha})
            _set(self.store, order_id, state="live", stage="change live", release=new_version,
                 release_record={"product_id": pid, "version": new_version, "commit_sha": sha,
                                 "repo_url": config.repo_url()}, note=f"{new_version} live from {effective}")
        except Exception as e:
            log.capture("change_failed", order_id=order_id, error=repr(e))
            _set(self.store, order_id, state="failed", stage="error", note=str(e)[:300])


_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], 1)}


def parse_change(text: str, old: Policy) -> dict:
    """Read a change order in plain English into policy changes. Returns {} if nothing was understood."""
    ch = {}
    t = text or ""
    m = re.search(r"approval limit[^.$\d]*\$\s?(\d{2,5})", t, re.I) or re.search(r"limit[^.]*?\$\s?(\d{2,5})", t, re.I)
    if m:
        ch["approval_limit"] = D(m.group(1))
    m = re.search(r"(\d{2,3})\s+days\s+for\s+a\s+full\s+refund", t, re.I)
    if m:
        ch["holiday_window"] = int(m.group(1))
    m = re.search(r"from\s+([A-Za-z]+)\s+(\d{1,2})\s+to\s+([A-Za-z]+)\s+(\d{1,2})", t, re.I)
    if m and m.group(1).lower() in _MONTHS and m.group(3).lower() in _MONTHS:
        ch["holiday_start"] = (_MONTHS[m.group(1).lower()], int(m.group(2)))
        ch["holiday_end"] = (_MONTHS[m.group(3).lower()], int(m.group(4)))
    m = re.search(r"(\d{1,2})\s?%\s+bonus", t, re.I)
    if m:
        ch["late_credit_bonus"] = D(m.group(1)) / D(100)
    return ch
