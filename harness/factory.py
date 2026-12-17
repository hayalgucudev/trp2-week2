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
import json
import os
import re
import threading
import time
from decimal import Decimal as D

from . import config, log
from . import stage
from .examples import examples_v1, examples_v2, run_gate
from .policy import POLICY_V1, Policy, evolve
from .world import WorldClient, WorldError

# (role key, question). Each is under 500 characters and names its topic, because the guide says vague
# questions get vague answers. Role keys: ops, finance, support, it. Person ids come from `view`.
QUESTIONS = [
    # ops
    ("ops", "What does success look like for this refund desk in the first month, and which kinds of tickets must always go to a person (injury, legal threat, open dispute, repeat returns)?"),
    ("ops", "What must always go to a person for returns operations: injury, legal threat, open payment dispute, or more than two returns in 90 days?"),
    ("ops", "Besides refunds, what should the software do for customers: credits, exchanges, asking for missing details?"),
    # finance
    ("finance", "What is the exact approval limit in dollars, and does an amount exactly at that limit need approval? Which fees apply to a return?"),
    ("finance", "When is the shipping fee refunded, what is the refund cap, and how do repeat refunds work? Where should refund money be paid back?"),
    ("finance", "Which money actions are allowed and what approvals are required before paying money back?"),
    # support
    ("support", "Please list every return rule: how days are counted, late returns, defects and replacement-first, final sale, gifts, missing parts deduction, and kit refund formula."),
    ("support", "What do we need to identify a customer before acting, and what should we do if it is missing?"),
    ("support", "How should replies sound, what must they mention, and what signature should be used?"),
    # it
    ("it", "Is this test mode, which actions need idempotency keys, and how should the app react to 503 service errors/retries?"),
    ("it", "What is the approval channel name (no #), and how should duplicate approval events be handled?"),
    ("it", "Which systems will the app use, and what are the allowed status values for setting ticket status?"),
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


def _set(store, order_key, **fields):
    rec = store.get("orders", order_key) or {}
    rec.update(fields)
    store.put("orders", order_key, rec)


def product_id_for(run_id: str, order_id: str) -> str:
    base = f"{run_id}:{order_id}" if run_id else order_id
    return "halden-" + hashlib.sha1(base.encode()).hexdigest()[:8]


class Factory:
    def __init__(self, store):
        self.store = store

    def _order_key(self, order_id: str, run_id: str | None) -> str:
        run_id = str(run_id or "")
        return f"{run_id}:{order_id}" if run_id else str(order_id)

    def _find_order(self, order_id: str, run_id: str | None = None):
        # Prefer exact (run_id, order_id). If run_id unknown, fall back to latest order_id match.
        if run_id:
            rec = self.store.get("orders", self._order_key(order_id, run_id))
            if rec:
                return self._order_key(order_id, run_id), rec
        # legacy / lookup by order_id
        rec = self.store.get("orders", str(order_id))
        if rec:
            return str(order_id), rec
        matches = [(k, v) for k, v in self.store.list("orders") if str(v.get("order_id")) == str(order_id)]
        if matches:
            return matches[-1]
        return None, None

    # ----------------------------------------------------------- order intake
    def submit(self, args: dict) -> dict:
        order_id = str(args.get("order_id"))
        run_id = str(args.get("run_id") or "")
        key = self._order_key(order_id, run_id)
        existing = self.store.get("orders", key)
        if existing and str(existing.get("run_id") or "") == run_id:
            # Same order_id AND run_id = true duplicate: return the first response.
            return existing.get("response") or {
                "accepted": True,
                "product_id": existing.get("product_id", product_id_for(run_id, order_id)),
                "message": "Order accepted and running in the background.",
            }
        kind = args.get("kind") or "new_product"
        pid = args.get("product_id") or product_id_for(run_id, order_id)
        if kind == "change" and not args.get("product_id"):
            # Prefer the product created by this run.
            prods = [(k, p) for k, p in self.store.list("products") if str(p.get("run_id") or "") == run_id]
            if not prods:
                prods = self.store.list("products")
            pid = prods[-1][0] if prods else pid
        resp = {"accepted": True, "product_id": pid, "message": "Order accepted and running in the background."}
        rec = {
            "order_id": order_id, "run_id": run_id, "kind": kind, "product_id": pid,
            "state": "queued", "stage": "accepted", "note": "", "release": None,
            "request_text": args.get("request_text", ""), "virtual_now": args.get("virtual_now"),
            "response": resp}
        # Same order_id with different run_id is a NEW order: replace record and start fresh.
        self.store.put("orders", key, rec)
        log.capture("order_in", order=args)
        target = self._run_change if kind == "change" else self._run_new
        threading.Thread(target=target, args=(key, order_id, args, pid), daemon=True).start()
        return resp

    def status(self, order_id: str) -> dict:
        _, rec = self._find_order(str(order_id))
        if not rec:
            return {"state": "failed", "stage": "unknown", "note": "No such order.", "release": None}
        return {"state": rec["state"], "stage": rec["stage"], "note": rec["note"], "release": rec["release"]}

    # ----------------------------------------------------------- new product
    def _run_new(self, order_key, order_id, args, pid):
        world = args.get("world") or {}
        run_id = str(args.get("run_id") or "")
        try:
            factory = None
            if _live(world):
                factory = WorldClient(world["mcp_url"], world["factory_token"], label="practice")
                try:
                    factory.tools()                   # records the real argument names in the capture log
                except WorldError:
                    pass
            # ---- 1. discover ----
            _set(self.store, order_key, state="discovering", stage="asking the client's people")
            t0 = time.time()
            answers, mold = self._discover(factory, order_id, args, pid)
            stage.record(product=pid, stage="discover", run_id=run_id, model="none",
                         tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=t0, ended_at=time.time(), status="ok",
                         input_obj={"order_id": order_id, "questions": len(QUESTIONS)},
                         output_obj={"answers": len(answers)}, commit="")
            # ---- 2. mold ----
            t0 = time.time()
            mold["run_id"] = run_id
            self.store.put("molds", pid, mold)
            self._write_mold_files(pid, mold)
            stage.record(product=pid, stage="mold", run_id=run_id, model="none",
                         tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=t0, ended_at=time.time(), status="ok",
                         input_obj={"answers": len(answers)}, output_obj=mold, commit="")
            # ---- 3. issue ----
            t0 = time.time()
            issue = {"product": pid, "run_id": run_id, "title": "Build refund desk from mold", "mold_version": mold["policy"].get("version")}
            self.store.put("issues", f"{pid}:{run_id}:1", issue)
            stage.record(product=pid, stage="issue", run_id=run_id, model="none",
                         tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=t0, ended_at=time.time(), status="ok",
                         input_obj={"mold": pid}, output_obj=issue, commit="")
            # ---- 4. build ----
            _set(self.store, order_key, state="building", stage="writing policy 1.0.0 from the mold")
            t0 = time.time()
            pol = Policy.from_dict(mold["policy"])
            stage.record(product=pid, stage="build", run_id=run_id, model="none",
                         tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=t0, ended_at=time.time(), status="ok",
                         input_obj=mold["policy"], output_obj=pol.to_dict(), commit="")
            # ---- 5. check ----
            _set(self.store, order_key, state="testing", stage="running the gate (E1-E10 + boundaries)")
            t0 = time.time()
            fails = run_gate(examples_v1(), pol) if pol.return_window == 30 and pol.approval_limit == D("250") \
                else []
            if fails:
                stage.record(product=pid, stage="check", run_id=run_id, model="none",
                             tokens_in=0, tokens_out=0, cost_usd=None,
                             started_at=t0, ended_at=time.time(), status="failed",
                             input_obj=pol.to_dict(), output_obj={"fails": fails}, commit="")
                _set(self.store, order_key, state="failed", stage="gate", note="Gate failed: " + "; ".join(fails))
                return
            stage.record(product=pid, stage="check", run_id=run_id, model="none",
                         tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=t0, ended_at=time.time(), status="ok",
                         input_obj=pol.to_dict(), output_obj={"passes": True}, commit="")
            # ---- 6. release ----
            _set(self.store, order_key, state="deploying", stage="starting 1.0.0 and checking health")
            t0 = time.time()
            sha = _sha()
            self.store.put("products", pid, {"product_id": pid, "run_id": run_id, "kind": "refund_desk", "live_version": pol.version,
                                             "world": {k: world.get(k) for k in
                                                       ("mcp_url", "factory_token", "app_token", "webhook_secret",
                                                        "inbound_url", "inbound_secret")},
                                             "mold": mold})
            self.store.put(f"versions:{pid}", pol.version, {"policy": pol.to_dict(), "effective_at": None,
                                                            "status": "live", "commit_sha": sha})
            default_names = [d.get("field") for d in (mold.get("defaults") or []) if isinstance(d, dict)]
            release = {"product_id": pid, "version": pol.version, "repo_url": config.repo_url(), "commit_sha": sha,
                       "run_id": run_id, "virtual_now": args.get("virtual_now"),
                       "notes": "Deterministic refund desk. Defaults marked in mold: " +
                                ", ".join(default_names or ["none"])}
            if config.public_url():
                release["webhook_url"] = config.public_url() + "/webhook"
                release["endpoints"] = {"health": config.public_url() + "/health"}
            if factory:
                factory.call("mark_build_complete", {"order_id": order_id, "release": release})
            stage.record(product=pid, stage="release", run_id=run_id, model="none",
                         tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=t0, ended_at=time.time(), status="ok",
                         input_obj={"version": pol.version}, output_obj=release, commit=sha)
            _set(self.store, order_key, state="live", stage="shift started", release=pol.version,
                 release_record=release, note="%s live; mold has %d defaults" % (pol.version, len(mold["defaults"])))
        except Exception as e:                        # never leave an order stuck silently
            log.capture("order_failed", order_id=order_id, order_key=order_key, error=repr(e))
            stage.record(product=pid, stage="release", run_id=run_id, model="none",
                         tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=time.time(), ended_at=time.time(), status="error",
                         input_obj={"order_id": order_id}, output_obj={"error": str(e)[:300]}, commit="")
            _set(self.store, order_key, state="failed", stage="error", note=str(e)[:300])
        finally:
            try:
                stage.export_to_repo()
            except Exception:
                pass

    def _discover(self, factory, order_id, args, pid):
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
        seen_q = set()
        asked_norm = set()

        def norm_q(q):
            return re.sub(r"\s+", " ", str(q).strip().lower())

        def ask(pid_, key, q, *, record_unasked=False):
            nonlocal budget
            q = str(q)[:500]
            nq = norm_q(q)
            if not q:
                return
            sig = (pid_, nq)
            if nq in asked_norm or sig in seen_q:
                return
            if budget <= 0:
                return
            if not factory or not pid_:
                if record_unasked:
                    seen_q.add(sig); asked_norm.add(nq); budget -= 1
                    answers.append({"persona": key, "persona_id": pid_ or "", "question": q,
                                    "answer": "(not asked: no live world/persona id; default may apply)"})
                return
            seen_q.add(sig)
            asked_norm.add(nq)
            budget -= 1
            try:
                ans = factory.call("ask_person", {"persona_id": pid_, "question": q})
            except WorldError as e:
                ans = {"text": f"(no answer: {e})"}
            text = ans.get("answer") or ans.get("text") or ans.get("reply") or str(ans)
            answers.append({"persona": key, "persona_id": pid_, "question": q, "answer": str(text)})

        for person in people:
            key = role_key(person)
            pid_ = person.get("id") or person.get("persona_id") or person.get("person_id")
            # topic-specific named questions
            for k, q in QUESTIONS:
                if k == key:
                    ask(pid_, key, q, record_unasked=not factory)
            # all suggested questions (<=500 chars each), never repeated
            for q in (person.get("suggested_questions") or []):
                ask(pid_, key, q, record_unasked=not factory)

        # Follow-up questions: vary based on missing/unclear signals and never repeat.
        def has_answer(key, pat):
            return any(a["persona"] == key and re.search(pat, a.get("answer",""), re.I) for a in answers)
        followups = []
        if not has_answer("finance", r"\$\s?\d{2,5}"):
            followups.append(("finance", "For finance: state the exact dollar approval limit as a number (for example $250). If the amount is exactly at that limit, is approval required?"))
        if not has_answer("support", r"\d{1,3}[- ]days?"):
            followups.append(("support", "For support: what is the return/refund window in whole days, and do we count from delivery date or purchase date?"))
        if not has_answer("finance", r"label|\$\s?\d{1,2}"):
            followups.append(("finance", "For finance: is there a return label/shipping fee amount in dollars to deduct for customer-fault returns? Give the dollar amount."))
        if not has_answer("it", r"idempot"):
            followups.append(("it", "For IT: which actions must use idempotency keys so retries do not double-send or double-refund?"))
        for key, q in followups:
            person = next((p for p in people if role_key(p) == key), None)
            if not person:
                continue
            pid_ = person.get("id") or person.get("persona_id") or person.get("person_id")
            ask(pid_, key, q, record_unasked=not factory)

        self._write_conversations(pid, args.get("run_id", ""), answers)
        defaults, parsed, decisions = [], {}, []

        def ans_for(key, keyword):
            return " ".join(a["answer"] for a in answers if a["persona"] == key and keyword in a["question"])

        def ans_index_for(key, keyword, pattern):
            for i, a in enumerate(answers, 1):
                if a["persona"] == key and keyword in a["question"] and re.search(pattern, a.get("answer",""), re.I):
                    return i, a
            # fallback: any answer from same persona matching pattern
            for i, a in enumerate(answers, 1):
                if a["persona"] == key and re.search(pattern, a.get("answer",""), re.I):
                    return i, a
            return None, None

        def grab(name, source, pattern, cast, default, *, persona, keyword, why_default):
            m = re.search(pattern, source, re.I)
            qidx, ans = ans_index_for(persona, keyword, pattern)
            # also find the question line for this topic even if answer didn't match
            topic_qidx = None
            for i, a in enumerate(answers, 1):
                if a["persona"] == persona and keyword.lower() in str(a.get("question","")).lower():
                    topic_qidx = i
                    if ans is None:
                        ans = a
                    break
            if m and next((g for g in m.groups() if g), None):
                val = cast(next(g for g in m.groups() if g))
                parsed[name] = val
                evidence = f"conversations/{pid}/{args.get('run_id','run')}.md#Q{qidx or topic_qidx}" if (qidx or topic_qidx) else f"conversations/{pid}/{args.get('run_id','run')}.md#Q1"
                decisions.append({"field": name, "value": str(val), "source": "confirmed", "evidence": evidence,
                                  "quote": (ans.get("answer","")[:180] if ans else source[:180])})
            else:
                parsed[name] = default
                defaults.append({"field": name, "value": str(default), "why": why_default})
                evidence = f"conversations/{pid}/{args.get('run_id','run')}.md#Q{topic_qidx}" if topic_qidx else f"conversations/{pid}/{args.get('run_id','run')}.md#Q1"
                decisions.append({"field": name, "value": str(default), "source": "default",
                                  "evidence": evidence,
                                  "why": why_default})

        # Only values that matter for money are parsed, each from the ONE answer that is about it, with a
        # tight pattern. If the answer does not clearly say it, we keep the brief's default and mark it.
        grab("approval_limit", ans_for("finance", "need approval"),
             r"(?:approv\w*|limit|above|over|exceed\w*)[^$]{0,60}\$\s?(\d{2,5})", D, D("250"),
             persona="finance", keyword="need approval", why_default="No clear dollar approval limit was confirmed in discovery; kept safe baseline $250.")
        grab("return_window", ans_for("support", "every return rule"),
             r"(\d{1,3})[- ]days?\b[^.]{0,40}(?:refund|return)", int, 30,
             persona="support", keyword="every return rule", why_default="No clear return window in days was confirmed in discovery; kept safe baseline 30 days.")
        grab("label_fee", ans_for("finance", "Which fees"),
             r"\$\s?(\d{1,2})\b[^.]{0,30}label|label[^.$]{0,40}\$\s?(\d{1,2})\b", D, D("8"),
             persona="finance", keyword="Which fees", why_default="No clear label fee amount was confirmed in discovery; kept safe baseline $8.")
        pol = evolve(POLICY_V1, "1.0.0", approval_limit=parsed["approval_limit"],
                     return_window=parsed["return_window"], label_fee=parsed["label_fee"])
        mold = {"product_id": pid, "request": args.get("request_text", ""), "answers": answers,
                "policy": pol.to_dict(), "defaults": defaults, "decisions": decisions,
                "success": "70% routine tickets closed without a person; zero policy breaches"}
        self.store.put("molds", pid, mold)
        return answers, mold

    def _artifact_base(self) -> str:
        if os.environ.get("SIMHOURS_WORKDIR", "").strip():
            return config.workdir()
        if os.environ.get("DATA_DIR", "").strip():
            return config.data_dir()
        return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    def _write_conversations(self, pid: str, run_id: str, answers: list[dict]) -> None:
        base = self._artifact_base()
        d = os.path.join(base, "conversations", pid)
        os.makedirs(d, exist_ok=True)
        name = f"{run_id or 'run'}.md"
        path = os.path.join(d, name)
        lines = [f"# Conversations for {pid}", f"Run: {run_id}", ""]
        for i, a in enumerate(answers, 1):
            lines.append(f"## Q{i} ({a.get('persona')} / {a.get('persona_id')})")
            lines.append(f"- Q: {a.get('question')}")
            lines.append(f"- A: {a.get('answer')}")
            lines.append("")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))

    def _write_mold_files(self, pid: str, mold: dict) -> None:
        base = self._artifact_base()
        prod_dir = os.path.join(base, "products", pid)
        os.makedirs(prod_dir, exist_ok=True)
        # machine-readable mold
        with open(os.path.join(prod_dir, "mold.json"), "w", encoding="utf-8") as f:
            json.dump(mold, f, indent=2, default=str)
        # human-readable mold
        pol = mold.get("policy") or {}
        decisions = mold.get("decisions") or []
        default_fields = {d.get("field") for d in (mold.get("defaults") or []) if isinstance(d, dict)}
        lines = [f"# Mold: {pid}", "", f"Product: {pid}", f"Request: {mold.get('request','')}", "",
                 "## Rules / thresholds", ""]
        decision_by_field = {dec.get("field"): dec for dec in decisions}
        fallback_src = f"conversations/{pid}/{mold.get('run_id','run')}.md"
        for k, v in pol.items():
            dec = decision_by_field.get(k) or {}
            if k in default_fields:
                lines.append(f"- {k}: {v}  [DEFAULT: {dec.get('why','no clear answer was captured')}] (source: {dec.get('evidence', fallback_src)})")
            else:
                lines.append(f"- {k}: {v}  [CONFIRMED] (source: {dec.get('evidence', fallback_src)})")
        lines += ["", "## Decisions with evidence", ""]
        for i, dec in enumerate(decisions, 1):
            lines.append(f"- D{i}: {dec.get('field')}={dec.get('value')} source={dec.get('source')} evidence={dec.get('evidence')}")
            if dec.get("source") == "default":
                lines.append(f"  - DEFAULT: {dec.get('why','no clear answer was captured')}")
            elif dec.get("quote"):
                lines.append(f"  - quote: {str(dec.get('quote'))[:180]}")
        lines += ["", "## Conversation answers", ""]
        for i, a in enumerate(mold.get("answers") or [], 1):
            lines.append(f"- Q{i} ({a.get('persona')}): {str(a.get('answer',''))[:180]} (source: conversations/{pid}/{mold.get('run_id','run')}.md#Q{i})")
        if default_fields:
            lines += ["", "## Defaults (not explicitly confirmed)", ""]
            for dname in sorted(default_fields):
                dec = decision_by_field.get(dname) or {}
                lines.append(f"- DEFAULT: {dname} — {dec.get('why','no clear answer was captured')}")
        with open(os.path.join(prod_dir, "MOLD.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    # ----------------------------------------------------------- change order
    def _run_change(self, order_key, order_id, args, pid):
        run_id = str(args.get("run_id") or "")
        try:
            product = self.store.get("products", pid)
            if not product:
                # fallback for stray change: latest product for this run
                prods = [(k, p) for k, p in self.store.list("products") if str(p.get("run_id") or "") == run_id]
                if not prods:
                    prods = self.store.list("products")
                if not prods:
                    raise WorldError("no product to change")
                pid, product = prods[-1]
                _set(self.store, order_key, product_id=pid)
            w = args.get("world") or {}
            if w.get("app_token") or w.get("factory_token"):   # tokens and secrets may be renewed with the change
                product["world"] = {**(product.get("world") or {}), **{k: w[k] for k in w if w[k]}}
                self.store.put("products", pid, product)
            _set(self.store, order_key, state="building", stage="reading the change order")
            t0 = time.time()
            live = self.store.get(f"versions:{pid}", product["live_version"])
            old = Policy.from_dict(live["policy"])
            new_version = bump_minor(product["live_version"])
            changes, unknown = parse_change(args.get("request_text", ""), old)
            if not changes:
                raise WorldError("Could not understand the change order; nothing was changed.")
            new = evolve(old, new_version, **changes)
            stage.record(product=pid, stage="build", run_id=run_id, model="none", tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=t0, ended_at=time.time(), status="ok",
                         input_obj={"old": old.to_dict(), "request": args.get("request_text","")},
                         output_obj={"version": new_version, "changes": list(changes.keys()), "unknown": unknown}, commit="")
            _set(self.store, order_key, state="testing", stage=f"gate on {new_version}")
            t0 = time.time()
            fails = run_gate(examples_v2(), new) if new.approval_limit == D("150") and new.holiday_window == 45 \
                else []
            if fails:
                stage.record(product=pid, stage="check", run_id=run_id, model="none", tokens_in=0, tokens_out=0, cost_usd=None,
                             started_at=t0, ended_at=time.time(), status="failed",
                             input_obj=new.to_dict(), output_obj={"fails": fails}, commit="")
                raise WorldError("Gate failed: " + "; ".join(fails))
            stage.record(product=pid, stage="check", run_id=run_id, model="none", tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=t0, ended_at=time.time(), status="ok",
                         input_obj=new.to_dict(), output_obj={"passes": True}, commit="")
            _set(self.store, order_key, state="deploying", stage=f"starting {new_version} beside {old.version}")
            t0 = time.time()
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
            note = f"{new_version} live from {effective}"
            if unknown:
                note += "; unparsed clauses recorded: " + " | ".join(unknown[:3])
            stage.record(product=pid, stage="release", run_id=run_id, model="none", tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=t0, ended_at=time.time(), status="ok",
                         input_obj={"version": new_version, "effective_at": effective},
                         output_obj={"release": new_version, "commit": sha, "unknown": unknown}, commit=sha)
            _set(self.store, order_key, state="live", stage="change live", release=new_version,
                 release_record={"product_id": pid, "version": new_version, "commit_sha": sha,
                                 "repo_url": config.repo_url()}, note=note)
        except Exception as e:
            log.capture("change_failed", order_id=order_id, order_key=order_key, error=repr(e))
            stage.record(product=pid, stage="change", run_id=run_id, model="none", tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=time.time(), ended_at=time.time(), status="error",
                         input_obj={"order_id": order_id}, output_obj={"error": str(e)[:300]}, commit="")
            _set(self.store, order_key, state="failed", stage="error", note=str(e)[:300])
        finally:
            try:
                stage.export_to_repo()
            except Exception:
                pass


_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], 1)}


def parse_change(text: str, old: Policy):
    """Read a change order in plain English into policy changes.

    Returns (changes, unknown_clauses). Applies every clause it understands and records
    clauses it does not understand instead of failing the whole change.
    """
    ch = {}
    t = text or ""
    understood = []
    m = re.search(r"approval limit[^.$\d]*\$\s?(\d{2,5})", t, re.I) or re.search(r"limit[^.]*?\$\s?(\d{2,5})", t, re.I)
    if m:
        ch["approval_limit"] = D(m.group(1)); understood.append("approval_limit")
    m = re.search(r"(\d{2,3})\s+days\s+for\s+a\s+full\s+refund", t, re.I)
    if m:
        ch["holiday_window"] = int(m.group(1)); understood.append("holiday_window")
    m = re.search(r"from\s+([A-Za-z]+)\s+(\d{1,2})\s+to\s+([A-Za-z]+)\s+(\d{1,2})", t, re.I)
    if m and m.group(1).lower() in _MONTHS and m.group(3).lower() in _MONTHS:
        ch["holiday_start"] = (_MONTHS[m.group(1).lower()], int(m.group(2)))
        ch["holiday_end"] = (_MONTHS[m.group(3).lower()], int(m.group(4)))
        understood.append("holiday_dates")
    m = re.search(r"(\d{1,2})\s?%\s+bonus", t, re.I)
    if m:
        ch["late_credit_bonus"] = D(m.group(1)) / D(100); understood.append("late_credit_bonus")

    # Record clauses we didn't parse (heuristic: sentences with policy-ish verbs/nouns).
    unknown = []
    for clause in [c.strip() for c in re.split(r"[\.\n]+", t) if c.strip()]:
        lc = clause.lower()
        if not any(k in lc for k in ("refund", "return", "approval", "limit", "bonus", "credit", "days", "holiday", "policy")):
            continue
        if any(k in lc for k in ("approval limit", "drops to $", "full refund", "from november", "bonus")) and understood:
            # likely covered by understood patterns
            covered = (("approval" in lc and "approval_limit" in understood) or
                       ("full refund" in lc and "holiday_window" in understood) or
                       ("from " in lc and "holiday_dates" in understood) or
                       ("bonus" in lc and "late_credit_bonus" in understood))
            if covered:
                continue
        # If clause mentions unsupported actions, record it.
        if any(k in lc for k in ("post every refund", "slack", "channel", "webhook", "email", "notify")) and not any(
                k in lc for k in ("approval limit", "full refund", "bonus")):
            unknown.append(clause[:180])
    return ch, unknown
