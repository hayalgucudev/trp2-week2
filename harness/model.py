"""
model.py - Anthropic-compatible model client for sandbox runs.

Rules:
- Reads base URL/key/budget from env (config). Missing vars => disabled, but harness still starts.
- Cost comes ONLY from pricing.json (model + per-million input/output + source note).
  If model not listed: cost_usd is None and "not measured" (never guessed).
- Budget checked BEFORE each call: refuse if spent + worst-case estimate for this call would exceed SIMHOURS_BUDGET_USD.
- Counts tokens/cost per call; appends JSON line to ledger JSONL.
- Never writes secrets to disk or logs.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from . import config, log
from . import stage


class BudgetExceeded(RuntimeError):
    pass


class ModelDisabled(RuntimeError):
    pass


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    model: str = ""
    cost_source: str = "not_measured"


def _repo_root() -> str:
    # repo root = parent of harness package
    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def pricing_path() -> str:
    return os.path.join(_repo_root(), "pricing.json")


def load_pricing() -> dict:
    try:
        with open(pricing_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"source_note": "pricing.json missing", "models": {}}


def price_for_model(model: str) -> dict | None:
    pricing = load_pricing()
    models = pricing.get("models") or {}
    m = (model or "").lower()
    # exact or prefix match
    if model in models:
        return models[model]
    for k, v in models.items():
        if k.lower() == m or (m and (m.startswith(k.lower()) or k.lower().startswith(m))):
            return v
    return None


class ModelClient:
    def __init__(self):
        self._lock = threading.Lock()
        self.spent_usd = 0.0
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self._resolved_model: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(config.model_anthropic_base_url() and config.model_api_key())

    def budget_remaining(self):
        b = config.budget_usd()
        if b is None:
            return None
        with self._lock:
            return b - self.spent_usd

    def _ledger_path(self) -> str:
        return stage.ledger_path()

    def _append_ledger(self, row: dict) -> None:
        row = dict(row)
        with self._lock:
            stage.record(
                kind="model_call",
                product=str(row.get("product") or ""),
                stage=str(row.get("stage") or "model"),
                run_id=str(row.get("run_id") or ""),
                model=str(row.get("model") or "none"),
                tokens_in=int(row.get("tokens_in") or 0),
                tokens_out=int(row.get("tokens_out") or 0),
                cost_usd=row.get("cost_usd"),
                started_at=row.get("started_at"),
                ended_at=row.get("ended_at"),
                status=str(row.get("status") or "ok"),
                input_obj={"input_hash": row.get("input_hash", "")},
                output_obj={"output_hash": row.get("output_hash", ""), "error": row.get("error")},
                commit=str(row.get("commit") or ""),
                note=str(row.get("cost_note") or row.get("error") or "")[:500],
                cost_source=str(row.get("cost_source") or ""),
            )

    def _resolve_model(self) -> str:
        # Read model name from /v1/models when available, else env var; no hard-coded model.
        if config.model_name():
            return config.model_name()
        with self._lock:
            if self._resolved_model:
                return self._resolved_model
        base = config.model_anthropic_base_url() or config.model_openai_base_url()
        key = config.model_api_key()
        if base and key:
            try:
                req = urllib.request.Request(base.rstrip("/") + "/v1/models",
                                             headers={"Authorization": f"Bearer {key}",
                                                      "x-api-key": key,
                                                      "anthropic-version": "2023-06-01"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = json.loads(r.read().decode())
                items = data.get("data") or data.get("models") or []
                if items and isinstance(items, list):
                    name = items[0].get("id") or items[0].get("name")
                    if name:
                        with self._lock:
                            self._resolved_model = str(name)
                        return self._resolved_model
            except Exception:
                pass
        # last resort: explicit env only; if absent, caller gets clear error
        return ""

    def _worst_case_cost(self, model: str, max_tokens: int, prompt_chars: int) -> float | None:
        """Worst-case estimate for budget pre-check. Uses pricing.json only.
        Returns None when model is unlisted (cannot estimate => not measured)."""
        p = price_for_model(model)
        if not p:
            return None
        # crude upper bound: prompt chars/4 tokens + max_tokens output
        inp_est = max(1, prompt_chars // 4)
        out_est = max(1, int(max_tokens))
        inp_rate = float(p.get("input_per_million_usd", 0))
        out_rate = float(p.get("output_per_million_usd", 0))
        return (inp_est / 1_000_000) * inp_rate + (out_est / 1_000_000) * out_rate

    def _actual_cost(self, model: str, inp: int, out: int) -> tuple[float | None, str]:
        p = price_for_model(model)
        if not p:
            return None, "not_measured"
        inp_rate = float(p.get("input_per_million_usd", 0))
        out_rate = float(p.get("output_per_million_usd", 0))
        cost = (inp / 1_000_000) * inp_rate + (out / 1_000_000) * out_rate
        return round(cost, 8), "pricing.json"

    def _check_budget(self, projected: float | None) -> None:
        b = config.budget_usd()
        if b is None:
            return
        with self._lock:
            spent = self.spent_usd
        if projected is None:
            # Unknown model price: cannot prove within budget; refuse to avoid unbounded spend.
            raise BudgetExceeded(
                f"budget check refused: model not in pricing.json so cost is not measured; spent={spent:.6f} budget={b:.6f}")
        if spent + projected > b:
            raise BudgetExceeded(
                f"budget would be exceeded: spent={spent:.6f} projected={projected:.6f} budget={b:.6f}")

    def complete(self, *, system: str, prompt: str, max_tokens: int = 800, model: str | None = None,
                 stage: str = "model", product: str = "", run_id: str = "") -> dict:
        """Call Anthropic-compatible /v1/messages. Returns {text, usage}."""
        if not self.enabled:
            raise ModelDisabled("model env not configured (SIMHOURS_MODEL_ANTHROPIC_BASE_URL / SIMHOURS_MODEL_API_KEY)")
        model = model or self._resolve_model()
        if not model:
            raise ModelDisabled("no model name available (set SIMHOURS_MODEL or expose /v1/models)")
        projected = self._worst_case_cost(model, max_tokens, len(system) + len(prompt))
        self._check_budget(projected)
        url = config.model_anthropic_base_url().rstrip("/") + "/v1/messages"
        body = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
        }
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "x-api-key": config.model_api_key(),
                                              "anthropic-version": "2023-06-01"})
        started = time.time()
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", "replace")[:500]
            self._append_ledger({
                "product": product, "stage": stage, "run_id": run_id, "model": model,
                "tokens_in": 0, "tokens_out": 0, "cost_usd": None, "cost_note": "not measured (request failed)",
                "started_at": started, "ended_at": time.time(), "status": "error",
                "error": f"HTTP {e.code}", "input_hash": "", "output_hash": "", "commit": ""})
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            self._append_ledger({
                "product": product, "stage": stage, "run_id": run_id, "model": model,
                "tokens_in": 0, "tokens_out": 0, "cost_usd": None, "cost_note": "not measured (request failed)",
                "started_at": started, "ended_at": time.time(), "status": "error",
                "error": str(e)[:200], "input_hash": "", "output_hash": "", "commit": ""})
            raise
        usage = raw.get("usage") or {}
        inp = int(usage.get("input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        cost, cost_source = self._actual_cost(model, inp, out)
        text = ""
        for block in (raw.get("content") or []):
            if isinstance(block, dict) and block.get("type") == "text":
                text += block.get("text", "")
        with self._lock:
            b = config.budget_usd()
            if b is not None and cost is not None and self.spent_usd + cost > b:
                self._append_ledger({
                    "product": product, "stage": stage, "run_id": run_id, "model": model,
                    "tokens_in": inp, "tokens_out": out, "cost_usd": cost, "cost_source": cost_source,
                    "started_at": started, "ended_at": time.time(), "status": "budget_exceeded",
                    "input_hash": "", "output_hash": "", "commit": ""})
                raise BudgetExceeded(
                    f"budget exceeded after call: spent={self.spent_usd:.6f} call={cost:.6f} budget={b:.6f}")
            if cost is not None:
                self.spent_usd += cost
            self.calls += 1
            self.input_tokens += inp
            self.output_tokens += out
        note = "not measured (model not in pricing.json)" if cost is None else ""
        self._append_ledger({
            "product": product, "stage": stage, "run_id": run_id, "model": model,
            "tokens_in": inp, "tokens_out": out, "cost_usd": cost,
            "cost_source": cost_source, "cost_note": note,
            "started_at": started, "ended_at": time.time(), "status": "ok",
            "input_hash": "", "output_hash": "", "commit": ""})
        log.capture("model_call", stage=stage, model=model, tokens_in=inp, tokens_out=out,
                    cost_usd=cost, cost_source=cost_source)
        return {"text": text, "usage": Usage(inp, out, cost, model, cost_source), "raw_id": raw.get("id")}


CLIENT = ModelClient()
