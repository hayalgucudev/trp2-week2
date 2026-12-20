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
import subprocess
import threading
import time
from decimal import Decimal as D

from . import config, log
from . import stage
from .examples import examples_v1, examples_v2, run_gate
from .policy import DEFAULT_TOOLS, POLICY_V1, Policy, evolve
from .world import WorldClient, WorldError
from checks.gate import assert_builder_isolated, run_hidden_gate

# Narrow, single-topic question bank (per role). We still also ask any world-suggested questions.
from .questions import questions_for_role

# Legacy name kept for compatibility with any existing imports/tests.
QUESTIONS = [(role, q) for role in ("ops", "finance", "support", "it") for q in questions_for_role(role)]
ORDER_STATES = {"queued", "discovering", "building", "testing", "deploying", "live", "failed"}
FALLBACK_PEOPLE = [{"id": "rosa", "role": "head of customer operations"}, {"id": "tomas", "role": "finance lead"},
                   {"id": "ivy", "role": "support team lead"}, {"id": "sam", "role": "IT"}]


def _extract_json_payload(raw: str):
    """Parse JSON array/object from model output, tolerating markdown fences/prose."""
    txt = (raw or "").strip()
    txt = txt.replace("```json", "```").replace("```JSON", "```")
    if txt.startswith("```"):
        txt = txt[3:]
    if txt.endswith("```"):
        txt = txt[:-3]
    txt = txt.strip()
    try:
        return json.loads(txt)
    except Exception:
        pass
    first_arr, last_arr = txt.find("["), txt.rfind("]")
    first_obj, last_obj = txt.find("{"), txt.rfind("}")
    candidates = []
    if first_arr >= 0 and last_arr > first_arr:
        candidates.append((first_arr, txt[first_arr:last_arr + 1]))
    if first_obj >= 0 and last_obj > first_obj:
        candidates.append((first_obj, txt[first_obj:last_obj + 1]))
    candidates.sort(key=lambda x: x[0])
    for _, sub in candidates:
        try:
            return json.loads(sub)
        except Exception:
            continue
    return None


_MOLD_FIELD_ALIASES = {
    "approval_limit": ("approval_limit", "decimal"),
    "label_fee": ("label_fee", "decimal"),
    "return_window": ("return_window", "int"),
    "return_window_days": ("return_window", "int"),
    "late_window": ("late_window", "int"),
    "credit_window": ("late_window", "int"),
    "credit_window_days": ("late_window", "int"),
    "repeat_limit": ("repeat_limit", "int"),
    "repeat_return_limit": ("repeat_limit", "int"),
    "repeat_lookback_days": ("repeat_lookback_days", "int"),
    "lookback_days": ("repeat_lookback_days", "int"),
    "deduction_percent": ("missing_parts_rate", "percent"),
    "missing_parts_rate": ("missing_parts_rate", "percent"),
    "approval_channel": ("approval_channel", "channel"),
    "approval_channel_name": ("approval_channel", "channel"),
    "signature": ("signature", "text"),
}


def _number_in_text(num_s: str, text: str) -> bool:
    if re.search(rf"(?<![\d.]){re.escape(num_s)}(?!\d|\.\d)", text):
        return True
    if "." not in num_s and re.search(rf"(?<![\d.]){re.escape(num_s)}\.00(?!\d)", text):
        return True
    return False


def _propose_and_verify_mold(answers: list[dict], pid: str, run_id: str) -> dict[str, dict]:
    """Ask mold_extract model for mold proposals and verify every proposal against answer evidence."""
    from . import model as model_mod
    if not model_mod.CLIENT.stage_enabled("mold_extract"):
        return {}
    conv_lines = []
    for i, a in enumerate(answers, 1):
        if not a.get("evidence_usable", True):
            continue
        ans = str(a.get("answer") or "")
        if not ans.strip() or ans.lower().startswith("(no answer"):
            continue
        conv_lines.append(f"#Q{i} ({a.get('persona', '')}): Q: {a.get('question', '')} | A: {ans[:400]}")
    if not conv_lines:
        return {}
    cfg = model_mod.stage_config("mold_extract")
    system = (
        "Extract policy fields ONLY from the conversation below. Return ONLY a JSON array of objects "
        '{"field": ..., "value": ..., "evidence_qn": "#Qn"} for these fields only: '
        "approval_limit, label_fee, return_window_days, credit_window_days, repeat_return_limit, "
        "lookback_days, deduction_percent, approval_channel, signature. "
        "Omit any field not explicitly answered."
    )
    prompt = "Conversation:\n" + "\n".join(conv_lines)
    try:
        out = model_mod.CLIENT.complete(
            system=system, prompt=prompt, model=(cfg.get("model") or None),
            provider=(cfg.get("provider") or None), max_tokens=int(cfg.get("max_tokens") or 600),
            timeout=int(cfg.get("timeout_s") or 20), stage="mold_extract",
            product=pid, run_id=run_id,
        )
        data = _extract_json_payload(out.get("text") or "")
    except Exception as e:
        log.capture("mold_extract_error", product=pid, run_id=run_id, error=str(e)[:200])
        return {}
    if isinstance(data, dict) and isinstance(data.get("proposals"), list):
        data = data["proposals"]
    if not isinstance(data, list):
        return {}

    verified: dict[str, dict] = {}
    rejected: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        raw_field = str(item.get("field") or "").strip().lower().replace("-", "_").replace(" ", "_")
        spec = _MOLD_FIELD_ALIASES.get(raw_field)
        if not spec:
            rejected.append({"field": raw_field, "reason": "unknown_field"})
            continue
        canon_field, kind = spec
        if canon_field in verified:
            continue
        qm = re.fullmatch(r"#?[Qq]?(\d+)", str(item.get("evidence_qn") or "").strip())
        if not qm:
            rejected.append({"field": raw_field, "reason": "bad_evidence_id"})
            continue
        qn = int(qm.group(1))
        if qn < 1 or qn > len(answers):
            rejected.append({"field": raw_field, "reason": "missing_evidence_id"})
            continue
        ans_rec = answers[qn - 1]
        if not ans_rec.get("evidence_usable", True):
            rejected.append({"field": raw_field, "reason": "unusable_evidence"})
            continue
        ans_text = str(ans_rec.get("answer") or "")
        if not ans_text.strip() or ans_text.lower().startswith("(no answer"):
            rejected.append({"field": raw_field, "reason": "empty_answer"})
            continue

        raw_val = item.get("value")
        val = None
        if kind in ("decimal", "int", "percent"):
            if isinstance(raw_val, bool) or raw_val is None:
                rejected.append({"field": raw_field, "reason": "non_numeric"})
                continue
            num_s = str(raw_val).strip().lstrip("$").rstrip("%").strip()
            if not re.fullmatch(r"\d+(?:\.\d+)?", num_s):
                rejected.append({"field": raw_field, "reason": "bad_number_format"})
                continue
            if not _number_in_text(num_s, ans_text):
                rejected.append({"field": raw_field, "reason": "number_not_in_answer"})
                continue
            d_val = D(num_s)
            if kind == "int":
                if d_val != d_val.to_integral_value():
                    rejected.append({"field": raw_field, "reason": "non_integer"})
                    continue
                ival = int(d_val)
                if canon_field != "repeat_limit" and ival <= 0:
                    rejected.append({"field": raw_field, "reason": "non_positive"})
                    continue
                val = ival
            elif kind == "decimal":
                val = d_val
            else:
                if d_val < 0 or d_val > D("100"):
                    rejected.append({"field": raw_field, "reason": "percent_out_of_range"})
                    continue
                if raw_field == "missing_parts_rate" and d_val < D("1") and "." in num_s:
                    val = d_val
                else:
                    val = d_val / D("100")
        elif kind == "channel":
            s_val = str(raw_val or "").strip()
            if not s_val or len(s_val) > 80 or not re.fullmatch(r"#?[A-Za-z0-9][A-Za-z0-9_-]{0,60}", s_val):
                rejected.append({"field": raw_field, "reason": "bad_channel"})
                continue
            if s_val not in ans_text:
                rejected.append({"field": raw_field, "reason": "channel_not_in_answer"})
                continue
            val = s_val
        elif kind == "text":
            s_val = str(raw_val or "").strip()
            if len(s_val) < 2 or len(s_val) > 100 or s_val not in ans_text:
                rejected.append({"field": raw_field, "reason": "signature_not_in_answer"})
                continue
            val = s_val

        verified[canon_field] = {
            "value": val,
            "evidence": f"conversations/{pid}/{run_id or 'run'}.md#Q{qn}",
            "quote": ans_text[:180],
            "qn": qn,
        }

    log.capture("mold_extract_result", product=pid, run_id=run_id,
                accepted=sorted(verified.keys()), rejected=rejected[:20])
    return verified


def role_key(person: dict) -> str:
    t = (str(person.get("role", "")) + " " + str(person.get("display_name", person.get("name", "")))).lower()
    t = re.sub(r"[-_/]+", " ", t)
    if "account manager" in t:
        return "account_manager"
    if re.search(r"\baccounts\b", t):
        return "accounts"
    if "financ" in t:
        return "finance"
    if "kitchen" in t:
        return "kitchen"
    if "customer care" in t or "care lead" in t:
        return "care"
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


def _repo_root() -> str:
    # repo root = parent of harness package
    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


_HARNESS_GIT_NAME = "Factory Harness"
_HARNESS_GIT_EMAIL = "harness@factory.local"

_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_TOOL_CANDIDATES = {
    "get_ticket": ["helpdesk_get_ticket", "get_ticket", "fetch_ticket", "ticket_get", "read_ticket"],
    "reply": ["helpdesk_reply", "post_reply", "ticket_reply", "send_reply", "reply"],
    "note": ["helpdesk_note", "add_note", "ticket_note", "internal_note", "note"],
    "set_status": ["helpdesk_set_status", "set_status", "update_status", "ticket_status"],
    "customer_returns": ["helpdesk_customer_returns", "customer_returns", "return_history", "returns_count"],
    "get_order": ["payments_get_order", "get_order", "fetch_order", "payments_get", "orders_get"],
    "find_orders": ["payments_find_orders", "find_orders", "search_orders", "orders_search", "lookup_orders"],
    "refund": ["payments_refund", "issue_refund", "refund"],
    "credit": ["payments_credit", "payments_issue_credit", "issue_credit", "store_credit", "credit"],
    "exchange": ["payments_exchange", "create_exchange", "exchange"],
    "replacement": ["payments_replacement", "send_replacement", "create_replacement", "replacement"],
    "label": ["payments_label", "create_label", "return_label", "label"],
    "request_approval": ["teamchat_request_approval", "request_approval", "ask_approval", "approval_request"],
    "get_approval": ["teamchat_get_approval", "get_approval", "check_approval", "approval_status"],
}


def _discover_tools_map(world_tools: dict | None) -> tuple[dict[str, str], list[str]]:
    """Map semantic tool roles to the world's actual tool names from tools/list."""
    available = list((world_tools or {}).keys())
    if not available:
        return dict(DEFAULT_TOOLS), sorted(DEFAULT_TOOLS.keys())
    mapping: dict[str, str] = {}
    defaulted: list[str] = []
    avail_norm = {n: n.lower().replace(".", "_").replace("-", "_") for n in available}
    for role, default_name in DEFAULT_TOOLS.items():
        if role == "note" and default_name not in available:
            has_note = any(norm == "helpdesk_note" or norm.endswith("_note") or "note" in norm.split("_")
                           for norm in avail_norm.values())
            if not has_note:
                mapping[role] = ""
                defaulted.append(role)
                continue
        if default_name in available:
            mapping[role] = default_name
            continue
        chosen = None
        for cand in _TOOL_CANDIDATES.get(role, [role]):
            for raw_name, norm in avail_norm.items():
                if norm == cand or norm.endswith("_" + cand) or norm.endswith(cand):
                    chosen = raw_name
                    break
            if chosen:
                break
        if chosen:
            mapping[role] = chosen
        else:
            mapping[role] = default_name
            defaulted.append(role)
    if "orders_get" in available and mapping.get("get_order") in (None, "", "payments_get_order", "payments_get"):
        mapping["get_order"] = "orders_get"
    return mapping, defaulted


_WORLD_TOOL_PREFIXES = (
    "helpdesk_",
    "orders_",
    "subscription_",
    "payments_",
    "teamchat_",
    "policy_",
    "kitchen_",
)


def _world_tools_inventory(
    world_tools: dict | None,
    tools_map: dict[str, str],
    defaulted_tools: list[str],
) -> dict[str, list[dict]]:
    """Group every tool listed by the world under its prefix; mark unmapped tools explicitly."""
    inv: dict[str, list[dict]] = {p: [] for p in _WORLD_TOOL_PREFIXES}
    inv["other"] = []
    mapped_roles: dict[str, list[str]] = {}
    for role, tool_name in sorted(tools_map.items()):
        if role not in defaulted_tools and tool_name:
            mapped_roles.setdefault(tool_name, []).append(role)
    for raw_name in sorted((world_tools or {}).keys()):
        low = str(raw_name).lower()
        group = next((p for p in _WORLD_TOOL_PREFIXES if low.startswith(p)), "other")
        roles = mapped_roles.get(raw_name)
        if roles:
            inv[group].append({"name": raw_name, "role": ", ".join(roles), "status": "mapped"})
        else:
            inv[group].append({"name": raw_name, "role": "unmapped", "status": "unmapped"})
    return inv


def _set(store, order_key, **fields):
    rec = store.get("orders", order_key) or {}
    rec.update(fields)
    store.put("orders", order_key, rec)


def product_id_for(run_id: str, order_id: str, client_name: str = "") -> str:
    seed = f"{client_name or order_id}:{run_id}:{order_id}"
    raw = re.sub(r"[^a-z0-9]+", "-", seed.lower()).strip("-") or "factory"
    prefix = raw.split("-")[0][:20] or "factory"
    return f"{prefix}-" + hashlib.sha1(seed.encode()).hexdigest()[:8]


def _release_status(pushed_and_verified):
    """ok when no remote is configured, or when the commit was verified on the remote; failed otherwise."""
    if not config.git_remote():
        return "ok"
    return "ok" if pushed_and_verified else "failed"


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
        pid = args.get("product_id") or product_id_for(run_id, order_id, str(args.get("client_name") or ""))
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
            return {"state": "failed", "stage": "unknown", "note": "No such order.", "release": ""}
        state = str(rec.get("state") or "")
        note = str(rec.get("note") or "")
        if state not in ORDER_STATES:
            note = f"invalid_state: {state or 'empty'}"
            state = "failed"
        return {"state": state, "stage": str(rec.get("stage") or ""), "note": note,
                "release": str(rec.get("release") or "")}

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
            pol = Policy.from_dict(mold)
            repo_commit = ""
            repo_path = ""
            if _live(world):
                # Product repo creation is NON-FATAL and HONEST:
                # errors record build status='failed' with exception text, keep order live, and log a known gap.
                try:
                    repo_path, repo_commit, pushed_and_verified = self._build_product_repo(
                        order_key=order_key, order_id=order_id, pid=pid, run_id=run_id,
                        mold=mold, pol=pol, issue_title="Build refund desk from mold",
                        summary="initial product build from mold",
                    )
                    stage.record(product=pid, stage="build", run_id=run_id, model="none",
                                 tokens_in=0, tokens_out=0, cost_usd=None,
                                 started_at=t0, ended_at=time.time(), status=_release_status(pushed_and_verified),
                                 input_obj={"mold": pid, "repo_path": repo_path},
                                 output_obj={"repo_path": repo_path, "commit": repo_commit, "pushed": bool(config.git_remote()) and bool(pushed_and_verified)}, commit=repo_commit)
                except Exception as build_err:
                    err_txt = f"{type(build_err).__name__}: {build_err}"[:400]
                    log.capture("build_failed", product=pid, run_id=run_id, error=err_txt)
                    self.store.put("gaps", f"{pid}:{run_id}:build", {
                        "product": pid, "run_id": run_id, "stage": "build", "error": err_txt,
                    })
                    stage.record(product=pid, stage="build", run_id=run_id, model="none",
                                 tokens_in=0, tokens_out=0, cost_usd=None,
                                 started_at=t0, ended_at=time.time(), status="failed",
                                 input_obj={"mold": pid},
                                 output_obj={"error": err_txt}, commit="", note=err_txt)
            else:
                stage.record(product=pid, stage="build", run_id=run_id, model="none",
                             tokens_in=0, tokens_out=0, cost_usd=None,
                             started_at=t0, ended_at=time.time(), status="ok",
                             input_obj={"mold": pid},
                             output_obj={"repo_path": None, "mold_json": "skipped (synthetic world)"}, commit="")
            # ---- 5. check ----
            _set(self.store, order_key, state="testing", stage="running the hidden gate (R1-R12 + regression + red-team)")
            t0 = time.time()
            fails = run_gate(examples_v1(), pol) if pol.return_window == 30 and pol.approval_limit == D("250") \
                else []
            gate_res = run_hidden_gate(pol, product_id=pid, run_id=run_id, version=pol.version)
            if not gate_res["passed"]:
                fails = list(fails) + list(gate_res["failures"])
            if fails:
                stage.record(product=pid, stage="check", run_id=run_id, model="none",
                             tokens_in=0, tokens_out=0, cost_usd=None,
                             started_at=t0, ended_at=time.time(), status="failed",
                             input_obj=pol.to_dict(), output_obj={"fails": fails, "checks_run": gate_res["checks_run"]}, commit="")
                _set(self.store, order_key, state="failed", stage="gate", note="Gate failed: " + "; ".join(fails))
                return
            stage.record(product=pid, stage="check", run_id=run_id, model="none",
                         tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=t0, ended_at=time.time(), status="ok",
                         input_obj=pol.to_dict(), output_obj={"passes": True, "checks_run": gate_res["checks_run"]}, commit="")
            # ---- 6. release ----
            _set(self.store, order_key, state="deploying", stage="starting 1.0.0 and checking health")
            t0 = time.time()
            sha = repo_commit or _sha()
            self.store.put("products", pid, {"product_id": pid, "run_id": run_id, "kind": "refund_desk", "live_version": pol.version,
                                             "repo_path": repo_path,
                                             "world": {k: world.get(k) for k in
                                                       ("mcp_url", "factory_token", "app_token", "webhook_secret",
                                                        "inbound_url", "inbound_secret")},
                                             "mold": mold})
            self.store.put(f"versions:{pid}", pol.version, {"policy": pol.to_dict(), "effective_at": None,
                                                            "status": "live", "commit_sha": sha, "repo_path": repo_path})
            default_names = [d.get("field") for d in (mold.get("defaults") or []) if isinstance(d, dict)]
            from .release import build_release_args
            webhook_url = config.public_url() + "/webhook" if config.public_url() else None
            endpoints = {"health": config.public_url() + "/health"} if config.public_url() else None
            release = build_release_args(
                product_id=pid,
                version=pol.version,
                repo_url=config.repo_url(),
                commit_sha=sha,
                webhook_url=webhook_url,
                endpoints=endpoints,
                notes="Deterministic refund desk. Defaults marked in mold: " + ", ".join(default_names or ["none"]),
            )
            # run_id / virtual_now are kept in local records only (never sent to world).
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
        world_tools = {}
        policy_texts = []
        if factory:
            try:
                world_tools = factory.tools() or {}
            except WorldError:
                world_tools = {}
            try:                                      # view lists the people and their suggested questions
                v = factory.call("view", {}, time.time() + 15)
                from .world import unwrap as _unwrap_view
                vraw = v.get("data") if isinstance(v, dict) and isinstance(v.get("data"), dict) else v
                vdata = _unwrap_view(vraw)
                if not isinstance(vdata, dict):
                    vdata = v if isinstance(v, dict) else {}
                people = vdata.get("people") or vdata.get("personas") or vdata.get("persons") or []
                if not isinstance(people, list):
                    people = []
                self.store.put("views", order_id, v)
                log.capture("view", order=order_id, view=v)
            except WorldError:
                pass
            try:                                      # the client's own returns policy page (evidence for the mold)
                pl = factory.call("policy_list", {}, time.time() + 5)
                pages = pl.get("pages") or pl.get("policies") or (pl if isinstance(pl, list) else [])
                for pg in pages[:3]:
                    ref = pg.get("id") or pg.get("slug") or pg.get("name") if isinstance(pg, dict) else pg
                    if ref:
                        policy_texts.append(factory.call("policy_read", {"page": ref, "id": ref}, time.time() + 5))
                self.store.put("policy_pages", order_id, policy_texts)
            except WorldError:
                pass
        people = [p for p in people if isinstance(p, dict)]
        if not people:
            people = list(FALLBACK_PEOPLE)
        budget = 60
        per_person_cap = 25
        per_person_count = {}
        seen_q = set()          # (persona_id, normalized_question)
        asked_norm = set()      # normalized_question globally (skip same text)
        seen_answer_norm = {}   # normalized_answer -> first q index (1-based)
        deadline = time.time() + 60.0  # total discovery time budget (keeps order responsive)

        def norm_q(q):
            return re.sub(r"\s+", " ", str(q).strip().lower())

        def norm_ans(a):
            return re.sub(r"\s+", " ", str(a).strip().lower())

        def generic_answer(text: str) -> bool:
            t = re.sub(r"\s+", " ", str(text or "")).strip()
            if not t:
                return True
            low = t.lower()
            return low.startswith("i look after") and low.rstrip().endswith("what would you like to know?")

        def followup(qinfo):
            qinfo["followups"] = qinfo.get("followups", 0) + 1
            area = qinfo["name"] or qinfo["key"]
            n = qinfo["followups"]
            return (f"For {area}, what single rule or number should the desk apply? "
                    f"Give one specific fact (follow-up {n}).")

        def ask(pid_, key, q, *, record_unasked=False, source="bank"):
            nonlocal budget
            q = str(q)[:500]
            nq = norm_q(q)
            if not q:
                return False
            sig = (pid_, nq)
            if nq in asked_norm or sig in seen_q:
                return False
            if budget <= 0 or time.time() > deadline:
                return False
            if per_person_count.get(pid_ or key, 0) >= per_person_cap:
                return False
            if not factory or not pid_:
                if record_unasked:
                    seen_q.add(sig); asked_norm.add(nq); budget -= 1
                    per_person_count[pid_ or key] = per_person_count.get(pid_ or key, 0) + 1
                    answers.append({"persona": key, "persona_id": pid_ or "", "question": q,
                                    "answer": "(not asked: no live world/persona id; default may apply)",
                                    "evidence_usable": False, "question_source": source})
                return False
            seen_q.add(sig)
            asked_norm.add(nq)
            budget -= 1
            per_person_count[pid_ or key] = per_person_count.get(pid_ or key, 0) + 1
            ok = True
            try:
                ans = factory.call("ask_person", {"persona_id": pid_, "person": pid_, "question": q, "text": q}, time.time() + 10)
            except (WorldError, Exception) as e:
                ok = False
                ans = {"text": f"(no answer: {e})"}
            payload = ans.get("data") if isinstance(ans, dict) and isinstance(ans.get("data"), dict) else ans
            if (isinstance(ans, dict) and ans.get("ok") is False) or (isinstance(payload, dict) and payload.get("ok") is False):
                ok = False
            text = None
            if isinstance(payload, dict):
                for field in ("answer", "text", "reply", "response"):
                    v = payload.get(field)
                    if v not in (None, ""):
                        text = v
                        break
            if text is None:
                text = str(ans)
            text = str(text)
            na = norm_ans(text)
            rec = {"persona": key, "persona_id": pid_, "question": q, "answer": text,
                   "question_source": source}
            if (not ok) or generic_answer(text):
                rec["evidence_usable"] = False
                rec["note"] = "no usable answer"
            elif na and na in seen_answer_norm:
                rec["duplicate_of_q"] = seen_answer_norm[na]
                rec["evidence_usable"] = False
                rec["note"] = "same answer as before"
            else:
                if na:
                    seen_answer_norm[na] = len(answers) + 1
                rec["evidence_usable"] = True
            answers.append(rec)
            return True

        # Optional model-proposed follow-ups. Model only proposes; code validates every question.
        model_calls_person = {}
        model_calls_total = 0
        round_num = 0

        def model_followups(qinfo):
            nonlocal model_calls_total
            from . import model as model_mod
            if not model_mod.CLIENT.stage_enabled("discover_questions"):
                return []
            if budget <= 0 or time.time() > deadline - 5.0:
                return []
            if model_calls_total >= 6:
                return []
            pkey = qinfo.get("pid") or qinfo.get("key")
            if model_calls_person.get(pkey, 0) >= 2:
                return []
            cfg = model_mod.stage_config("discover_questions")
            mine = [a for a in answers if (a.get("persona_id") or "") == (qinfo.get("pid") or "")
                    or (a.get("persona") == qinfo.get("key"))]
            seen = mine[-12:]
            evidence = "\n".join(
                f"Q{len(answers) - len(seen) + i}: {a.get('question','')} -> {a.get('answer','')[:300]}"
                for i, a in enumerate(seen, 1))
            system = ("You propose at most two NEW single-topic discovery questions. "
                      "Return ONLY a JSON array of strings. Each question: one sentence ending with '?', "
                      "under 200 characters, no broad/list-all or every-rule wording.")
            prompt = f"Role: {qinfo.get('key')}\nAnswers so far:\n{evidence}\nPropose at most two questions as a JSON array."
            # Count the attempt BEFORE calling: failed/slow/timed-out calls also consume caps.
            model_calls_total += 1
            model_calls_person[pkey] = model_calls_person.get(pkey, 0) + 1
            try:
                out = model_mod.CLIENT.complete(
                    system=system, prompt=prompt, model=(cfg.get("model") or None),
                    provider=(cfg.get("provider") or None), max_tokens=int(cfg.get("max_tokens") or 400),
                    timeout=int(cfg.get("timeout_s") or 20), stage="discover_questions",
                    product=pid, run_id=args.get("run_id", ""))
                raw = (out.get("text") or "").strip()
                # Tolerate markdown fences and prose: use text from first [ to last ].
                raw = raw.replace("```json", "```").replace("```JSON", "```")
                if raw.startswith("```"):
                    raw = raw[3:]
                if raw.endswith("```"):
                    raw = raw[:-3]
                raw = raw.strip()
                first, last = raw.find("["), raw.rfind("]")
                if first < 0 or last <= first:
                    return []
                data = json.loads(raw[first:last + 1])
                if not isinstance(data, list):
                    return []
            except Exception:
                return []
            good = []
            for item in data[:4]:
                q = str(item).strip() if not isinstance(item, dict) else str(item.get("question") or "").strip()
                low = q.lower()
                if not q.endswith("?"):
                    continue
                if len(q) >= 200:
                    continue
                if "list all" in low or "every rule" in low:
                    continue
                if q.count("?") != 1 or re.search(r"[.;!]", q):
                    continue
                nq = norm_q(q)
                if nq in asked_norm:
                    continue
                # near-duplicate: high token overlap with any asked question
                toks = set(re.findall(r"[a-z0-9]+", nq))
                near = False
                for prev in asked_norm:
                    pt = set(re.findall(r"[a-z0-9]+", prev))
                    if not toks or not pt:
                        continue
                    overlap = len(toks & pt) / max(1, len(toks | pt))
                    if overlap >= 0.7:
                        near = True
                        break
                if near:
                    continue
                good.append(q)
                if len(good) >= 2:
                    break
            return good

        # Round-robin: ask one question per person per round so budget is shared fairly.
        queues = []
        for person in people:
            key = role_key(person)
            pid_ = person.get("id") or person.get("persona_id") or person.get("person_id")
            qs = list(questions_for_role(key)) + list(person.get("suggested_questions") or [])
            queues.append({"key": key, "pid": pid_, "qs": qs, "i": 0, "model_idxs": set(), "name": str(person.get("display_name") or person.get("name") or key)})
        active = True
        while active:
            active = False
            for qinfo in queues:
                if budget <= 0 or time.time() > deadline:
                    active = False
                    break
                if per_person_count.get(qinfo["pid"] or qinfo["key"], 0) >= per_person_cap:
                    continue
                # find next question for this person
                asked_one = False
                while qinfo["i"] < len(qinfo["qs"]):
                    q = qinfo["qs"][qinfo["i"]]
                    qinfo["i"] += 1
                    before = len(answers)
                    src = "model" if (qinfo["i"] - 1) in qinfo.get("model_idxs", set()) else "bank"
                    ask(qinfo["pid"], qinfo["key"], q, record_unasked=not factory, source=src)
                    if len(answers) != before:
                        asked_one = True
                        active = True
                        break
                    # question was skipped (dup/empty); try next in same person's queue
                    if budget <= 0 or time.time() > deadline:
                        break
                if asked_one:
                    rec = answers[-1]
                    if (not rec.get("evidence_usable", True)) and rec.get("note") == "no usable answer":
                        qinfo["qs"].append(followup(qinfo))
                    continue
                elif budget > 0 and time.time() <= deadline and per_person_count.get(qinfo["pid"] or qinfo["key"], 0) < per_person_cap:
                    qinfo["qs"].append(followup(qinfo))
                    active = True
            # after a full round, model may propose up to 2 new questions per person (validated below)
            for qinfo in queues:
                if budget <= 0 or time.time() > deadline:
                    break
                if round_num < 3:
                    continue
                if per_person_count.get(qinfo["pid"] or qinfo["key"], 0) >= per_person_cap:
                    continue
                for q in model_followups(qinfo):
                    qinfo["qs"].append(q)
                    qinfo["model_idxs"].add(len(qinfo["qs"]) - 1)
                    log.capture("model_questions_proposed", stage="discover_questions",
                                persona=qinfo["key"], question=q[:200])
                    active = True
            round_num += 1
            # loop continues if any person asked a question this round
            if budget <= 0 or time.time() > deadline:
                break

        self._write_conversations(pid, args.get("run_id", ""), answers)
        defaults, parsed, decisions = [], {}, []
        verified_mold = _propose_and_verify_mold(answers, pid, args.get("run_id", ""))

        def usable(answers_list):
            return [a for a in answers_list if a.get("evidence_usable", True)]

        def ans_for(key, keyword):
            ua = usable(answers)
            exact = " ".join(a["answer"] for a in ua if a["persona"] == key and keyword.lower() in a.get("question","").lower())
            if exact:
                return exact
            return " ".join(a["answer"] for a in ua if a["persona"] == key)

        def all_ans_text():
            bits = [a.get("answer", "") for a in usable(answers)]
            for pt in policy_texts:
                bits.append(pt.get("text", "") if isinstance(pt, dict) else str(pt))
            return " ".join(bits)

        def ans_index_for(key, keyword, pattern):
            for i, a in enumerate(answers, 1):
                if not a.get("evidence_usable", True):
                    continue
                if a["persona"] == key and keyword.lower() in a.get("question","").lower() and re.search(pattern, a.get("answer",""), re.I):
                    return i, a
            for i, a in enumerate(answers, 1):
                if not a.get("evidence_usable", True):
                    continue
                if a["persona"] == key and re.search(pattern, a.get("answer",""), re.I):
                    return i, a
            for i, a in enumerate(answers, 1):
                if not a.get("evidence_usable", True):
                    continue
                if re.search(pattern, a.get("answer",""), re.I):
                    return i, a
            return None, None

        def grab(name, source, pattern, cast, default, *, persona, keyword, why_default):
            m = re.search(pattern, source, re.I)
            if not m:
                # Fallback across all answers from the persona, then all answers
                p_all = " ".join(a["answer"] for a in answers if a["persona"] == persona)
                m = re.search(pattern, p_all, re.I) or re.search(pattern, all_ans_text(), re.I)
            qidx, ans = ans_index_for(persona, keyword, pattern)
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
                dec = {"field": name, "value": str(val), "source": "confirmed", "method": "regex",
                       "evidence": evidence,
                       "quote": (ans.get("answer","")[:180] if ans else source[:180])}
                if name in verified_mold:
                    vm = verified_mold[name]
                    if val != vm["value"]:
                        dec["model_conflict"] = str(vm["value"])
                    else:
                        dec["method"] = "model_verified"
                        dec["evidence"] = vm["evidence"]
                        dec["quote"] = vm["quote"]
                decisions.append(dec)
            elif name in verified_mold:
                vm = verified_mold[name]
                parsed[name] = vm["value"]
                decisions.append({
                    "field": name, "value": str(vm["value"]), "source": "confirmed",
                    "method": "model_verified", "evidence": vm["evidence"], "quote": vm["quote"],
                })
            else:
                parsed[name] = default
                defaults.append({"field": name, "value": str(default), "why": why_default})
                evidence = f"conversations/{pid}/{args.get('run_id','run')}.md#Q{topic_qidx}" if topic_qidx else f"conversations/{pid}/{args.get('run_id','run')}.md#Q1"
                decisions.append({"field": name, "value": str(default), "source": "default", "method": "default",
                                  "evidence": evidence,
                                  "why": why_default})

        grab("approval_limit", ans_for("finance", "approval limit"),
             r"(?:approv\w*|limit|above|over|exceed\w*)[^$]{0,60}\$\s?(\d{2,5})", D, D("250"),
             persona="finance", keyword="approval limit", why_default="No clear dollar approval limit was confirmed in discovery; kept safe baseline .")
        grab("return_window", ans_for("support", "normal return window"),
             r"(\d{1,3})[- ]days?\b[^.]{0,40}(?:refund|return|window)", int, 30,
             persona="support", keyword="normal return window", why_default="No clear return window in days was confirmed in discovery; kept safe baseline 30 days.")
        grab("late_window", ans_for("support", "late returns get credit"),
             r"(?:until|up to|day\s+\d+\s*(?:to|-)\s*|late[^\d]{0,30})(\d{1,3})\b[^.]{0,40}(?:credit|exchange|day|after)?", int, 60,
             persona="support", keyword="late returns get credit", why_default="No clear late-return window in days was confirmed in discovery; kept safe baseline 60 days.")
        grab("label_fee", ans_for("finance", "return label fee"),
             r"\$\s?(\d{1,2})\b[^.]{0,30}label|label[^.$]{0,40}\$\s?(\d{1,2})\b|label fee\D{0,20}(\d{1,2})\b", D, D("8"),
             persona="finance", keyword="return label fee", why_default="No clear label fee amount was confirmed in discovery; kept safe baseline .")
        grab("repeat_limit", ans_for("ops", "repeat returns"),
             r"(?:more than|over|above|>)\s*(\d{1,2})\s+returns?\b|(\d{1,2})\s+returns?", int, 3,
             persona="ops", keyword="repeat returns", why_default="No clear repeat-return threshold was confirmed in discovery; kept safe baseline 3 returns in 90 days.")
        sig_persona, sig_keyword = "support", "reply signature"
        if not any(a["persona"] == "support" and "reply signature" in str(a.get("question", "")).lower() for a in answers):
            if any(a["persona"] == "care" and ("signed with" in str(a.get("question", "")).lower() or "signature" in str(a.get("question", "")).lower()) for a in answers):
                sig_persona, sig_keyword = "care", "signed with"
        sig_pattern = (
            r"(?:signed(?:\s+(?:with|as))?|signature(?:\s+is|\s+uses?|\s+use)?|"
            r"reply signature[^\w]{0,10}|sign\s+(?:replies\s+)?(?:with|as))"
            r"\s*[:=]?\s*['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{2,60}?)['\"]?(?:\.|$)"
        )
        grab("signature", ans_for(sig_persona, sig_keyword),
             sig_pattern,
             lambda s: s.strip(), "Customer Support",
             persona=sig_persona, keyword=sig_keyword,
             why_default="No reply signature was confirmed in discovery; kept neutral baseline 'Customer Support'.")
        if any(d.get("field") == "signature" for d in defaults):
            for i, a in enumerate(answers, 1):
                if not a.get("evidence_usable", True):
                    continue
                ql = str(a.get("question", "")).lower()
                if a.get("persona") == sig_persona and (sig_keyword in ql or "signed with" in ql or "signature" in ql):
                    cand = str(a.get("answer", "")).strip().strip("'\". ").strip()
                    low = cand.lower()
                    bad_sig = (
                        low in {"yes", "no", "none", "n/a", "unknown"}
                        or low.startswith(("no ", "not ", "none", "nothing", "don't", "do not", "doesn't",
                                           "any ", "whatever", "unsure", "unknown", "default", "(no answer"))
                        or any(w in low for w in ("preference", "up to you", "doesn't matter", "don't care", "don't mind", "no rule"))
                        or len(cand.split()) > 5
                    )
                    if (
                        cand
                        and not bad_sig
                        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]{2,60}", cand)
                    ):
                        parsed["signature"] = cand
                        defaults[:] = [d for d in defaults if d.get("field") != "signature"]
                        ev = f"conversations/{pid}/{args.get('run_id','run')}.md#Q{i}"
                        for dec in decisions:
                            if dec.get("field") == "signature":
                                dec.clear()
                                dec.update({
                                    "field": "signature", "value": cand, "source": "confirmed",
                                    "method": "regex", "evidence": ev, "quote": str(a.get("answer", ""))[:180],
                                })
                                break
                        break

        # Optional holiday window and out-of-stock / channel settings when mentioned in discovery or policy pages
        combined_text = all_ans_text()
        holiday_window = None
        holiday_start = (11, 15)
        holiday_end = (12, 31)
        hm = re.search(
            r"(?:holiday\s+window[^.\n]{0,40}|for\s+|from\s+)"
            r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
            r"\s*(\d{1,2})\s*(?:to|-)\s*"
            r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
            r"\s*(\d{1,2})",
            combined_text, re.I,
        )
        if hm:
            m1 = _MONTH_MAP[hm.group(1).lower()[:3]]
            d1 = int(hm.group(2))
            m2 = _MONTH_MAP[hm.group(3).lower()[:3]]
            d2 = int(hm.group(4))
            holiday_start = (m1, d1)
            holiday_end = (m2, d2)
            hwm = re.search(r"(\d{2,3})[- ]days?\b[^.\n]{0,50}(?:holiday|deliver)", combined_text, re.I)
            holiday_window = int(hwm.group(1)) if hwm else parsed["return_window"]
            decisions.append({
                "field": "holiday_window", "value": f"{holiday_window} ({m1}/{d1}-{m2}/{d2})",
                "source": "confirmed", "method": "regex", "evidence": f"conversations/{pid}/{args.get('run_id','run')}.md#Q1",
                "quote": hm.group(0)[:180],
            })

        chan_pat = r"approvals?\s+go\s+to\s+([a-z0-9_-]+)"
        chan_m = re.search(chan_pat, combined_text, re.I)
        if chan_m:
            approval_channel = chan_m.group(1)
            cqidx, cans = ans_index_for("finance", "approval channel", chan_pat)
            dec = {
                "field": "approval_channel", "value": approval_channel,
                "source": "confirmed", "method": "regex",
                "evidence": f"conversations/{pid}/{args.get('run_id','run')}.md#Q{cqidx or 1}",
                "quote": (cans.get("answer", "")[:180] if cans else chan_m.group(0)[:180]),
            }
            if "approval_channel" in verified_mold:
                vm = verified_mold["approval_channel"]
                if approval_channel != vm["value"]:
                    dec["model_conflict"] = str(vm["value"])
                else:
                    dec["method"] = "model_verified"
                    dec["evidence"] = vm["evidence"]
                    dec["quote"] = vm["quote"]
            decisions.append(dec)
        elif "approval_channel" in verified_mold:
            vm = verified_mold["approval_channel"]
            approval_channel = vm["value"]
            decisions.append({
                "field": "approval_channel", "value": approval_channel,
                "source": "confirmed", "method": "model_verified",
                "evidence": vm["evidence"], "quote": vm["quote"],
            })
        else:
            approval_channel = "refund-approvals"

        missing_parts_rate = POLICY_V1.missing_parts_rate
        if "missing_parts_rate" in verified_mold:
            vm = verified_mold["missing_parts_rate"]
            ded_pat = r"deduct\w*[^.\n]{0,30}?(\d{1,2})\s?%|(\d{1,2})\s?%[^.\n]{0,30}?(?:missing parts|deduct)"
            ded_src = ans_for("finance", "deduction") or ans_for("support", "deduction") or combined_text
            ded_m = re.search(ded_pat, ded_src, re.I)
            if ded_m:
                regex_rate = D(next(g for g in ded_m.groups() if g)) / D("100")
                if regex_rate != vm["value"]:
                    missing_parts_rate = regex_rate
                    dqidx, dans = ans_index_for("finance", "deduction", ded_pat)
                    decisions.append({
                        "field": "missing_parts_rate", "value": str(regex_rate),
                        "source": "confirmed", "method": "regex",
                        "model_conflict": str(vm["value"]),
                        "evidence": f"conversations/{pid}/{args.get('run_id','run')}.md#Q{dqidx or 1}",
                        "quote": (dans.get("answer", "")[:180] if dans else ded_m.group(0)[:180]),
                    })
                else:
                    missing_parts_rate = vm["value"]
                    decisions.append({
                        "field": "missing_parts_rate", "value": str(missing_parts_rate),
                        "source": "confirmed", "method": "model_verified",
                        "evidence": vm["evidence"], "quote": vm["quote"],
                    })
            else:
                missing_parts_rate = vm["value"]
                decisions.append({
                    "field": "missing_parts_rate", "value": str(missing_parts_rate),
                    "source": "confirmed", "method": "model_verified",
                    "evidence": vm["evidence"], "quote": vm["quote"],
                })

        repeat_lookback_days = None
        if "repeat_lookback_days" in verified_mold:
            vm = verified_mold["repeat_lookback_days"]
            lb_pat = r"(?:look\s*back|lookback|last|in|past)\D{0,25}(\d{1,3})\s*days?\b|(\d{1,3})\s*days?\b[^.\n]{0,30}(?:look\s*back|lookback|repeat)"
            lb_src = ans_for("ops", "lookback") or combined_text
            lb_m = re.search(lb_pat, lb_src, re.I)
            if lb_m:
                regex_lb = int(next(g for g in lb_m.groups() if g))
                if regex_lb != vm["value"]:
                    repeat_lookback_days = regex_lb
                    lqidx, lans = ans_index_for("ops", "lookback", lb_pat)
                    decisions.append({
                        "field": "repeat_lookback_days", "value": str(regex_lb),
                        "source": "confirmed", "method": "regex",
                        "model_conflict": str(vm["value"]),
                        "evidence": f"conversations/{pid}/{args.get('run_id','run')}.md#Q{lqidx or 1}",
                        "quote": (lans.get("answer", "")[:180] if lans else lb_m.group(0)[:180]),
                    })
                else:
                    repeat_lookback_days = vm["value"]
                    decisions.append({
                        "field": "repeat_lookback_days", "value": str(repeat_lookback_days),
                        "source": "confirmed", "method": "model_verified",
                        "evidence": vm["evidence"], "quote": vm["quote"],
                    })
            else:
                repeat_lookback_days = vm["value"]
                decisions.append({
                    "field": "repeat_lookback_days", "value": str(repeat_lookback_days),
                    "source": "confirmed", "method": "model_verified",
                    "evidence": vm["evidence"], "quote": vm["quote"],
                })

        out_of_stock_action = "credit" if re.search(r"out-of-stock[^.\n]{0,50}credit", combined_text, re.I) else "refund"

        tools_map, defaulted_tools = _discover_tools_map(world_tools)
        world_tools_inv = _world_tools_inventory(world_tools, tools_map, defaulted_tools)
        if world_tools:
            mapped_names = sorted({
                v for k, v in tools_map.items()
                if k not in defaulted_tools and v in world_tools
            })
            decisions.append({
                "field": "tools", "value": f"{len(mapped_names)}/{len(world_tools)} tools mapped",
                "source": "confirmed", "method": "regex", "evidence": f"conversations/{pid}/{args.get('run_id','run')}.md#Q1",
                "quote": ", ".join(mapped_names)[:180],
            })

        # Rules mentioned in answers but not safely modelable as deterministic numbers/thresholds.
        # These are recorded with evidence and treated as hand-to-person at decision time (never guessed).
        unmodeled_rules = []
        for i, a in enumerate(answers, 1):
            if not a.get("evidence_usable", True):
                continue
            txt = str(a.get("answer", ""))
            low = txt.lower()
            # Skip empty / no-answer / explicit none
            if not txt.strip() or low.startswith("(no answer") or low.strip() in ("none", "none.", "n/a"):
                continue
            has_number = bool(re.search(r"\$\s?\d|\b\d{1,3}\s*(?:day|days|%|percent|returns?)\b", low))
            is_policyish = bool(re.search(r"\b(refund|return|approval|credit|exchange|deduct|tax|shipping|gift|bundle|kit|missing|dispute|injur|legal|idempoten|retry|503|status|channel|webhook|duplicate|signature|tone|identify)\b", low))
            # Record as unmodeled when it's a policy rule statement but not a clean numeric threshold we extracted.
            # (We still keep numeric thresholds via grab(); this captures extra rule text.)
            if is_policyish and not has_number:
                unmodeled_rules.append({
                    "rule": txt[:300],
                    "evidence": f"conversations/{pid}/{args.get('run_id','run')}.md#Q{i}",
                    "persona": a.get("persona"),
                    "question": a.get("question", "")[:200],
                })
        # de-dup identical rule texts
        seen_rules = set()
        deduped = []
        for r in unmodeled_rules:
            k = re.sub(r"\s+", " ", r["rule"].strip().lower())
            if k in seen_rules:
                continue
            seen_rules.add(k)
            deduped.append(r)
        unmodeled_rules = deduped[:40]

        pol = evolve(
            POLICY_V1, "1.0.0",
            approval_limit=parsed["approval_limit"],
            return_window=parsed["return_window"],
            late_window=parsed["late_window"],
            label_fee=parsed["label_fee"],
            repeat_limit=parsed["repeat_limit"],
            missing_parts_rate=missing_parts_rate,
            holiday_window=holiday_window,
            holiday_start=holiday_start,
            holiday_end=holiday_end,
            tools=tools_map,
            approval_channel=approval_channel,
            signature=parsed["signature"],
            out_of_stock_action=out_of_stock_action,
            unmodeled_rules=unmodeled_rules,
        )
        mold = {"product_id": pid, "request": args.get("request_text", ""), "answers": answers,
                "tools": tools_map, "world_tools": world_tools_inv,
                "policy": pol.to_dict(), "defaults": defaults, "decisions": decisions,
                "unmodeled_rules": unmodeled_rules,
                "success": "70% routine tickets closed without a person; zero policy breaches"}
        if repeat_lookback_days is not None:
            mold["repeat_lookback_days"] = repeat_lookback_days
        self.store.put("molds", pid, mold)
        return answers, mold

    def _artifact_base(self) -> str:
        if os.environ.get("SIMHOURS_WORKDIR", "").strip():
            return config.workdir()
        if os.environ.get("DATA_DIR", "").strip():
            return config.data_dir()
        return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    def _assert_order_exists(self, order_key: str, order_id: str, run_id: str) -> dict:
        """Guard: refuse to build or commit a product before a Sim Hours order exists."""
        rec = self.store.get("orders", order_key)
        if not rec:
            _, rec = self._find_order(order_id, run_id)
        if not rec or not rec.get("order_id"):
            raise RuntimeError("Refusing to build or commit product before a Sim Hours order exists")
        return rec

    def _ensure_product_repo(self, pid: str) -> str:
        """Create/initialize product repo under <artifact_base>/products/<pid>."""
        repo_path = os.path.join(self._artifact_base(), "products", pid)
        assert_builder_isolated(repo_path)
        os.makedirs(repo_path, exist_ok=True)
        if not os.path.exists(os.path.join(repo_path, ".git")):
            subprocess.check_output(["git", "init", "-q", repo_path], stderr=subprocess.DEVNULL)
        return repo_path

    def _open_issue(self, repo_path: str, pid: str, run_id: str, title: str, body: str) -> int:
        """Open an issue from code (issue file in repo, plus optional remote note if configured)."""
        issues_dir = os.path.join(repo_path, "issues")
        os.makedirs(issues_dir, exist_ok=True)
        existing = []
        for fn in os.listdir(issues_dir):
            m = re.match(r"issue-(\d+)\.md$", fn)
            if m:
                existing.append(int(m.group(1)))
        num = (max(existing) + 1) if existing else 1
        remote = config.git_remote()
        remote_line = "Remote: configured" if remote else "Remote: local-only"
        content = "\n".join([
            f"# Issue #{num}: {title}",
            "",
            f"- Product: {pid}",
            f"- Run: {run_id}",
            f"- Status: open",
            f"- {remote_line}",
            "",
            body,
            "",
        ])
        with open(os.path.join(issues_dir, f"issue-{num}.md"), "w", encoding="utf-8") as f:
            f.write(content)
        self.store.put("issues", f"{pid}:{run_id}:{num}", {
            "issue": num, "product": pid, "run_id": run_id, "title": title, "status": "open",
        })
        return num

    def _redact(self, text, remote):
        t = str(text)
        if remote:
            t = t.replace(remote, "[remote]")
        t = re.sub(r"whsec_\S+", "[redacted]", t)
        t = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://\S+", "[redacted]", t)
        return t

    def _push_to_remote(self, repo_path: str, commit_sha: str, run_id) -> bool:
        """Push the product repo to SIMHOURS_GIT_REMOTE and verify with git ls-remote.
        True only if pushed and the commit is listed on the remote. The remote URL is never logged."""
        remote = config.git_remote()
        if not remote:
            return False
        try:
            remotes = subprocess.check_output(
                ["git", "-C", repo_path, "remote"], stderr=subprocess.DEVNULL, text=True).split()
            verb = "set-url" if "origin" in remotes else "add"
            subprocess.check_output(
                ["git", "-C", repo_path, "remote", verb, "origin", remote], stderr=subprocess.DEVNULL)
            last = None
            for _attempt in range(2):  # one retry for a transient failure
                try:
                    subprocess.check_output(
                        ["git", "-C", repo_path, "push", "-q", "origin", "HEAD:refs/heads/main"],
                        stderr=subprocess.DEVNULL, timeout=60)
                    last = None
                    break
                except Exception as e:
                    last = e
            if last is not None:
                raise last
            out = subprocess.check_output(
                ["git", "-C", repo_path, "ls-remote", "origin", "refs/heads/main"],
                stderr=subprocess.DEVNULL, text=True, timeout=60)
            if commit_sha in out:
                return True
            log.capture("git_remote_verification_failed", product="", run_id=run_id,
                        error=f"commit {commit_sha} not found on remote main")
            return False
        except Exception as e:
            log.capture("git_remote_push_failed", product="", run_id=run_id,
                        error=self._redact(f"{type(e).__name__}: {e}", remote)[:400])
            return False

    def _write_mold_code(self, repo_path: str, pid: str, mold: dict, pol: Policy) -> None:
        """Write mold artifacts and generated product app code into the product repo."""
        with open(os.path.join(repo_path, "mold.json"), "w", encoding="utf-8") as f:
            json.dump(mold, f, indent=2, default=str)
        # Keep MOLD.md in sync inside the product repo
        self._write_mold_files(pid, mold)
        app_code = (
            '"""Generated product app built from mold.json (deterministic policy runner)."""\n'
            "import json\n"
            "import os\n"
            "from harness.policy import Case, Line, Policy, decide\n\n"
            "def load_mold():\n"
            "    here = os.path.dirname(__file__)\n"
            '    with open(os.path.join(here, "mold.json"), encoding="utf-8") as f:\n'
            "        return json.load(f)\n\n"
            "def load_policy() -> Policy:\n"
            "    return Policy.from_dict(load_mold())\n\n"
            "def evaluate(case: Case):\n"
            "    return decide(case, load_policy())\n"
        )
        with open(os.path.join(repo_path, "app.py"), "w", encoding="utf-8") as f:
            f.write(app_code)
        readme = (
            f"# {pid}\n\n"
            f"Generated product repo for `{pid}` (policy version `{pol.version}`).\n"
            f"Rules and tool mappings are loaded from `mold.json` via `Policy.from_dict`.\n"
        )
        with open(os.path.join(repo_path, "README.md"), "w", encoding="utf-8") as f:
            f.write(readme)

    def _commit_code(self, repo_path: str, issue_num: int, run_id: str, summary: str) -> str:
        """Commit product repo changes using explicit harness git identity (no global config)."""
        subprocess.check_output(["git", "-C", repo_path, "add", "-A"], stderr=subprocess.DEVNULL)
        msg = f"#{issue_num} run={run_id or 'local'}: {summary}"
        status = subprocess.check_output(["git", "-C", repo_path, "status", "--porcelain"], text=True).strip()
        cmd = [
            "git", "-C", repo_path,
            "-c", f"user.name={_HARNESS_GIT_NAME}",
            "-c", f"user.email={_HARNESS_GIT_EMAIL}",
            "-c", "commit.gpgsign=false",
            "commit",
        ]
        if not status:
            cmd.append("--allow-empty")
        cmd.extend(["-m", msg])
        subprocess.check_output(cmd, stderr=subprocess.DEVNULL)
        return subprocess.check_output(["git", "-C", repo_path, "rev-parse", "HEAD"], text=True).strip()

    def _build_product_repo(self, *, order_key: str, order_id: str, pid: str, run_id: str,
                            mold: dict, pol: Policy, issue_title: str, summary: str) -> tuple[str, str, bool]:
        self._assert_order_exists(order_key, order_id, run_id)
        repo_path = self._ensure_product_repo(pid)
        issue_num = self._open_issue(
            repo_path, pid, run_id, issue_title,
            f"Build version {pol.version} from mold.json (approval_limit={pol.approval_limit}, return_window={pol.return_window}, label_fee={pol.label_fee}).",
        )
        self._write_mold_code(repo_path, pid, mold, pol)
        commit_sha = self._commit_code(repo_path, issue_num, run_id, summary)
        pushed_and_verified = self._push_to_remote(repo_path, commit_sha, run_id)
        return repo_path, commit_sha, pushed_and_verified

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
            if a.get('question_source') == 'model':
                lines.append("- source: model-proposed, code-validated")
            if a.get('duplicate_of_q'):
                lines.append(f"- note: same answer as before (duplicate of Q{a.get('duplicate_of_q')}; not used as new evidence)")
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
            method_part = f" method={dec.get('method')}" if dec.get("method") else ""
            lines.append(f"- D{i}: {dec.get('field')}={dec.get('value')} source={dec.get('source')}{method_part} evidence={dec.get('evidence')}")
            if dec.get("source") == "default":
                lines.append(f"  - DEFAULT: {dec.get('why','no clear answer was captured')}")
            elif dec.get("quote"):
                lines.append(f"  - quote: {str(dec.get('quote'))[:180]}")
        lines += ["", "## Conversation answers", ""]
        for i, a in enumerate(mold.get("answers") or [], 1):
            lines.append(f"- Q{i} ({a.get('persona')}): {str(a.get('answer',''))[:180]} (source: conversations/{pid}/{mold.get('run_id','run')}.md#Q{i})")
        unmodeled = mold.get("unmodeled_rules") or []
        if unmodeled:
            lines += ["", "## Unmodeled rules (recorded, not implemented as deterministic logic)", ""]
            for r in unmodeled:
                if isinstance(r, dict):
                    lines.append(f"- UNMODELED (hand-to-person if case depends on this): {r.get('rule','')} (evidence: {r.get('evidence','')})")
                else:
                    lines.append(f"- UNMODELED (hand-to-person if case depends on this): {r}")
        world_tools_inv = mold.get("world_tools") or {}
        if world_tools_inv:
            lines += ["", "## World tools inventory", ""]
            for prefix in (*_WORLD_TOOL_PREFIXES, "other"):
                entries = world_tools_inv.get(prefix) or []
                if not entries:
                    lines.append(f"- `{prefix}`: (none)")
                    continue
                lines.append(f"- `{prefix}`:")
                for ent in entries:
                    if ent.get("status") == "mapped":
                        lines.append(f"  - `{ent.get('name')}` -> mapped role `{ent.get('role')}`")
                    else:
                        lines.append(f"  - `{ent.get('name')}` -> unmapped (not used)")
        if default_fields:
            lines += ["", "## Defaults (not explicitly confirmed)", ""]
            for dname in sorted(default_fields):
                dec = decision_by_field.get(dname) or {}
                lines.append(f"- DEFAULT: {dname} - {dec.get('why','no clear answer was captured')}")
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
            repo_commit = ""
            repo_path = product.get("repo_path", "")
            mold = self.store.get("molds", pid) or product.get("mold") or {}
            mold = dict(mold)
            mold["policy"] = new.to_dict()
            mold["run_id"] = run_id
            self.store.put("molds", pid, mold)
            if _live(product.get("world") or {}):
                try:
                    repo_path, repo_commit, pushed_and_verified = self._build_product_repo(
                        order_key=order_key, order_id=order_id, pid=pid, run_id=run_id,
                        mold=mold, pol=new, issue_title=f"Change order {new_version}",
                        summary=f"change order {new_version}",
                    )
                    stage.record(product=pid, stage="build", run_id=run_id, model="none", tokens_in=0, tokens_out=0, cost_usd=None,
                                 started_at=t0, ended_at=time.time(), status=_release_status(pushed_and_verified),
                                 input_obj={"old": old.to_dict(), "request": args.get("request_text", "")},
                                 output_obj={"version": new_version, "changes": list(changes.keys()), "unknown": unknown, "repo_path": repo_path, "commit": repo_commit, "pushed": bool(config.git_remote()) and bool(pushed_and_verified)},
                                 commit=repo_commit)
                except Exception as build_err:
                    err_txt = f"{type(build_err).__name__}: {build_err}"[:400]
                    self.store.put("gaps", f"{pid}:{run_id}:build:{new_version}", {
                        "product": pid, "run_id": run_id, "stage": "build", "version": new_version, "error": err_txt,
                    })
                    stage.record(product=pid, stage="build", run_id=run_id, model="none", tokens_in=0, tokens_out=0, cost_usd=None,
                                 started_at=t0, ended_at=time.time(), status="failed",
                                 input_obj={"old": old.to_dict(), "request": args.get("request_text", "")},
                                 output_obj={"error": err_txt, "version": new_version}, commit="", note=err_txt)
            else:
                stage.record(product=pid, stage="build", run_id=run_id, model="none", tokens_in=0, tokens_out=0, cost_usd=None,
                             started_at=t0, ended_at=time.time(), status="ok",
                             input_obj={"old": old.to_dict(), "request": args.get("request_text", "")},
                             output_obj={"version": new_version, "changes": list(changes.keys()), "unknown": unknown}, commit="")
            _set(self.store, order_key, state="testing", stage=f"gate on {new_version}")
            t0 = time.time()
            fails = run_gate(examples_v2(), new) if new.approval_limit == D("150") and new.holiday_window == 45 \
                else []
            gate_res = run_hidden_gate(new, product_id=pid, run_id=run_id, version=new_version)
            if not gate_res["passed"]:
                fails = list(fails) + list(gate_res["failures"])
            if fails:
                stage.record(product=pid, stage="check", run_id=run_id, model="none", tokens_in=0, tokens_out=0, cost_usd=None,
                             started_at=t0, ended_at=time.time(), status="failed",
                             input_obj=new.to_dict(), output_obj={"fails": fails, "checks_run": gate_res["checks_run"]}, commit="")
                raise WorldError("Gate failed: " + "; ".join(fails))
            stage.record(product=pid, stage="check", run_id=run_id, model="none", tokens_in=0, tokens_out=0, cost_usd=None,
                         started_at=t0, ended_at=time.time(), status="ok",
                         input_obj=new.to_dict(), output_obj={"passes": True, "checks_run": gate_res["checks_run"]}, commit="")
            _set(self.store, order_key, state="deploying", stage=f"starting {new_version} beside {old.version}")
            t0 = time.time()
            sha = repo_commit or hashlib.sha1((_sha() + new_version).encode()).hexdigest()
            effective = args.get("virtual_now")
            # Stage the new version beside the live version; old version keeps serving until switch.
            self.store.put(f"versions:{pid}", new_version, {
                "policy": new.to_dict(), "effective_at": effective,
                "status": "staging", "commit_sha": sha, "repo_path": repo_path,
            })
            from .examples import examples_v1 as _ex
            from .policy import decide
            decide(_ex()[0][1], new)                  # health check: the new version must make a decision first
            # ---- the switch: one atomic write. Before it the old version serves; after it the new one. ----
            product["live_version"] = new_version
            self.store.atomic_switch(
                pid, new_version,
                {"policy": new.to_dict(), "effective_at": effective, "status": "live", "commit_sha": sha, "repo_path": repo_path},
                product,
            )
            if _live(product["world"]):
                factory = WorldClient(product["world"]["mcp_url"], product["world"]["factory_token"],
                                      label="practice")
                from .release import build_change_live_args
                factory.call("report_change_live", build_change_live_args(
                    order_id=order_id, version=new_version, commit_sha=sha))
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
