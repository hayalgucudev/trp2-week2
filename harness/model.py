"""
model.py - minimal Anthropic-compatible model client for sandbox runs.

Rules:
- Reads base URL/key/budget from env (config). Missing vars => client is disabled,
  but the harness still starts and serves `describe`.
- Counts tokens and USD cost per call; appends a JSON line to ledger/ledger.jsonl.
- Refuses further calls once SIMHOURS_BUDGET_USD is spent (clean stop, no crash).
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


class BudgetExceeded(RuntimeError):
    pass


class ModelDisabled(RuntimeError):
    pass


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    model: str = ""


class ModelClient:
    def __init__(self):
        self._lock = threading.Lock()
        self.spent_usd = 0.0
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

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
        root = config.workdir()
        path = os.path.join(root, "ledger", "ledger.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return path

    def _append_ledger(self, row: dict) -> None:
        row = dict(row)
        row.setdefault("ts", round(time.time(), 3))
        path = self._ledger_path()
        with self._lock:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, default=str) + "\n")

    def _estimate_cost(self, model: str, inp: int, out: int) -> float:
        # Conservative defaults; sandbox accounting is authoritative only when provider
        # returns cost. We record estimate source as "estimated" when used.
        # Prices per 1M tokens (USD). Unknown models fall back to a safe upper-ish estimate.
        table = {
            "claude-haiku-4-5": (1.0, 5.0),
            "claude-sonnet-4-5": (3.0, 15.0),
            "claude-sonnet-4-6": (3.0, 15.0),
            "claude-opus-4-5": (5.0, 25.0),
        }
        inp_rate, out_rate = (3.0, 15.0)
        m = (model or "").lower()
        for k, v in table.items():
            if k in m:
                inp_rate, out_rate = v
                break
        return (inp / 1_000_000) * inp_rate + (out / 1_000_000) * out_rate

    def _check_budget(self, projected: float = 0.0) -> None:
        b = config.budget_usd()
        if b is None:
            return
        with self._lock:
            if self.spent_usd + projected >= b:
                raise BudgetExceeded(
                    f"budget exhausted: spent={self.spent_usd:.4f} projected={projected:.4f} budget={b:.4f}")

    def complete(self, *, system: str, prompt: str, max_tokens: int = 800, model: str | None = None,
                 stage: str = "model", product: str = "", run_id: str = "") -> dict:
        """Call Anthropic-compatible /v1/messages. Returns {text, usage}."""
        if not self.enabled:
            raise ModelDisabled("model env not configured (SIMHOURS_MODEL_ANTHROPIC_BASE_URL / SIMHOURS_MODEL_API_KEY)")
        model = model or config.model_name() or "claude-sonnet-4-5"
        self._check_budget(0.0)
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
            text = e.read().decode("utf-8", "replace")[:500]
            self._append_ledger({
                "product": product, "stage": stage, "run_id": run_id, "model": model,
                "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0,
                "started_at": started, "ended_at": time.time(), "status": "error",
                "error": f"HTTP {e.code}", "input_hash": "", "output_hash": "", "commit": ""})
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            self._append_ledger({
                "product": product, "stage": stage, "run_id": run_id, "model": model,
                "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0,
                "started_at": started, "ended_at": time.time(), "status": "error",
                "error": str(e)[:200], "input_hash": "", "output_hash": "", "commit": ""})
            raise
        usage = raw.get("usage") or {}
        inp = int(usage.get("input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        # Prefer provider-reported cost if present.
        cost = usage.get("cost_usd")
        cost_source = "provider"
        if cost is None:
            cost = self._estimate_cost(model, inp, out)
            cost_source = "estimated"
        cost = float(cost)
        text = ""
        for block in (raw.get("content") or []):
            if isinstance(block, dict) and block.get("type") == "text":
                text += block.get("text", "")
        with self._lock:
            # enforce budget after knowing cost
            b = config.budget_usd()
            if b is not None and self.spent_usd + cost > b:
                # record refusal
                self._append_ledger({
                    "product": product, "stage": stage, "run_id": run_id, "model": model,
                    "tokens_in": inp, "tokens_out": out, "cost_usd": cost,
                    "started_at": started, "ended_at": time.time(), "status": "budget_exceeded",
                    "cost_source": cost_source, "input_hash": "", "output_hash": "", "commit": ""})
                raise BudgetExceeded(
                    f"budget exceeded after call: spent={self.spent_usd:.4f} call={cost:.4f} budget={b:.4f}")
            self.spent_usd += cost
            self.calls += 1
            self.input_tokens += inp
            self.output_tokens += out
        self._append_ledger({
            "product": product, "stage": stage, "run_id": run_id, "model": model,
            "tokens_in": inp, "tokens_out": out, "cost_usd": cost,
            "started_at": started, "ended_at": time.time(), "status": "ok",
            "cost_source": cost_source, "input_hash": "", "output_hash": "", "commit": ""})
        log.capture("model_call", stage=stage, model=model, tokens_in=inp, tokens_out=out,
                    cost_usd=cost, cost_source=cost_source)
        return {"text": text, "usage": Usage(inp, out, cost, model), "raw_id": raw.get("id")}


CLIENT = ModelClient()
