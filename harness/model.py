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


def routing_path() -> str:
    return os.path.join(_repo_root(), "routing.json")


def load_routing() -> dict:
    try:
        with open(routing_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"version": 1, "stages": {}, "registered_models": []}


def price_for_model(model: str) -> dict | None:
    """Backward-compatible helper used by tests/ledger tooling."""
    try:
        with open(pricing_path(), encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    return (data.get("models") or {}).get(model)


def load_pricing() -> dict:
    """Backward-compatible helper used by tests/ledger tooling."""
    try:
        with open(pricing_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def stage_config(name: str) -> dict:
    r = load_routing()
    stages = r.get("stages") or {}
    cfg = dict(stages.get(name) or {})
    cfg.setdefault("enabled", False)
    cfg.setdefault("provider", config.model_format())
    cfg.setdefault("model", "")
    cfg.setdefault("max_tokens", 400)
    cfg.setdefault("timeout_s", 20)
    return cfg


def _redact(text: str) -> str:
    """Remove secrets/base URLs from error text before logging/ledger."""
    out = str(text or "")
    for val in (config.model_api_key(), config.model_openai_base_url(),
                config.model_anthropic_base_url(), config.model_base_url()):
        if val:
            out = out.replace(val, "[REDACTED]")
    return out[:500]


class ModelClient:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.spent_usd = 0.0
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self._pricing: dict | None = None
        self._model: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(config.model_api_key() and (config.model_anthropic_base_url() or config.model_openai_base_url() or config.model_base_url()))

    def _load_pricing(self) -> dict:
        if self._pricing is None:
            with open(pricing_path(), encoding="utf-8") as f:
                self._pricing = json.load(f)
        return self._pricing

    def price_for(self, model: str) -> dict | None:
        return (self._load_pricing().get("models") or {}).get(model)

    def _ledger_path(self) -> str:
        d = os.path.join(config.data_dir(), "ledger")
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, "model.jsonl")

    def _append_ledger(self, row: dict) -> None:
        row = dict(row)
        row.setdefault("kind", "model_call")
        row.setdefault("commit", "")
        # never persist secrets
        if "error" in row and row["error"]:
            row["error"] = _redact(str(row["error"]))
        with self._lock:
            line = json.dumps(row, ensure_ascii=True) + "\n"
            with open(self._ledger_path(), "a", encoding="utf-8") as f:
                f.write(line)
            stage_path = stage.ledger_path()
            if os.path.abspath(stage_path) != os.path.abspath(self._ledger_path()):
                with open(stage_path, "a", encoding="utf-8") as f:
                    f.write(line)

    def spent(self) -> float:
        with self._lock:
            return self.spent_usd

    def budget_remaining(self) -> float | None:
        b = config.budget_usd()
        if b is None:
            return None
        with self._lock:
            return b - self.spent_usd

    def _resolve_model(self, preferred: str | None = None) -> str:
        if preferred:
            return preferred
        if self._model:
            return self._model
        name = config.model_name()
        if name:
            self._model = name
            return name
        # Discover via /v1/models when configured.
        base = config.model_openai_base_url() or config.model_base_url() or config.model_anthropic_base_url()
        key = config.model_api_key()
        if not (base and key):
            return ""
        try:
            req = urllib.request.Request(base.rstrip("/") + "/v1/models",
                                         headers={"Authorization": f"Bearer {key}"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode())
            models = data.get("data") or []
            if models:
                names = [m.get("id") or m.get("name") or "" for m in models]
                names = [n for n in names if n]
                pick = next((n for n in names if "haiku" in n.lower() or "mini" in n.lower()), names[0] if names else "")
                self._model = pick
                log.capture("model_selected", model=pick, source="v1/models")
                return pick
        except Exception as e:
            log.capture("model_discovery_error", error=_redact(str(e)))
        return ""

    def _worst_case_cost(self, model: str, max_tokens: int, prompt_chars: int) -> float | None:
        price = self.price_for(model)
        if not price:
            return None
        est_in = max(1, prompt_chars // 4)
        est_out = max_tokens
        return (est_in / 1_000_000) * float(price["input_per_million_usd"]) + (
            est_out / 1_000_000) * float(price["output_per_million_usd"])

    def _actual_cost(self, model: str, input_tokens: int, output_tokens: int) -> tuple[float | None, str]:
        price = self.price_for(model)
        if not price:
            return None, "not_measured"
        cost = (input_tokens / 1_000_000) * float(price["input_per_million_usd"]) + (
            output_tokens / 1_000_000) * float(price["output_per_million_usd"])
        return cost, price.get("source_url", "pricing.json")

    def _check_budget(self, projected: float | None) -> None:
        b = config.budget_usd()
        if b is None:
            return
        with self._lock:
            spent = self.spent_usd
        if projected is None:
            # Cannot price this model: refuse rather than risk unmeasured spend (existing behavior).
            raise BudgetExceeded(f"budget would be exceeded: model price unknown, budget={b:.6f}")
        if spent + projected > b:
            raise BudgetExceeded(
                f"budget would be exceeded: spent={spent:.6f} projected={projected:.6f} budget={b:.6f}")

    def _post_json(self, url: str, body: dict, headers: dict, timeout: int) -> dict:
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())

    def _call_anthropic(self, *, model: str, system: str, prompt: str, max_tokens: int, timeout: int) -> dict:
        base = config.model_anthropic_base_url() or config.model_base_url()
        url = base.rstrip("/") + "/v1/messages"
        body = {"model": model, "max_tokens": max_tokens, "system": system,
                "messages": [{"role": "user", "content": prompt}]}
        headers = {"Content-Type": "application/json", "x-api-key": config.model_api_key(),
                   "anthropic-version": "2023-06-01"}
        raw = self._post_json(url, body, headers, timeout)
        usage = raw.get("usage") or {}
        inp = int(usage.get("input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        text = ""
        for block in (raw.get("content") or []):
            if isinstance(block, dict) and block.get("type") == "text":
                text += block.get("text", "")
        return {"text": text, "input_tokens": inp, "output_tokens": out, "raw_id": raw.get("id")}

    def _call_openai(self, *, model: str, system: str, prompt: str, max_tokens: int, timeout: int) -> dict:
        base = config.model_openai_base_url() or config.model_base_url()
        url = base.rstrip("/") + "/v1/chat/completions"
        body = {"model": model, "max_tokens": max_tokens,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {config.model_api_key()}"}
        raw = self._post_json(url, body, headers, timeout)
        usage = raw.get("usage") or {}
        inp = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        out = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        text = ""
        for ch in (raw.get("choices") or []):
            msg = (ch or {}).get("message") or {}
            if isinstance(msg.get("content"), str):
                text += msg["content"]
        return {"text": text, "input_tokens": inp, "output_tokens": out, "raw_id": raw.get("id")}

    def stage_enabled(self, name: str) -> bool:
        cfg = stage_config(name)
        return bool(cfg.get("enabled")) and self.enabled

    def complete(self, *, system: str, prompt: str, max_tokens: int = 800, model: str | None = None,
                 stage: str = "model", product: str = "", run_id: str = "", timeout: int | None = None,
                 provider: str | None = None) -> dict:
        """Call a configured model (Anthropic or OpenAI format). Returns {text, usage, raw_id}.
        On failure returns/raises only after recording a redacted ledger row; caller should fall back."""
        scfg = stage_config(stage) if stage else {}
        if model is None:
            model = (scfg.get("model") or None)
        if provider is None:
            provider = (scfg.get("provider") or None)
        if timeout is None:
            timeout = int(scfg.get("timeout_s") or 120)
        if not self.enabled:
            raise ModelDisabled("model env not configured (no base URL + API key)")
        model = self._resolve_model(model)
        if not model:
            raise ModelDisabled("no model name available (set routing.json stage model or SIMHOURS_MODEL/HARNESS_MODEL)")
        provider = (provider or config.model_format() or "openai").lower()
        projected = self._worst_case_cost(model, max_tokens, len(system) + len(prompt))
        self._check_budget(projected)
        started = time.time()
        try:
            if provider == "anthropic":
                out = self._call_anthropic(model=model, system=system, prompt=prompt, max_tokens=max_tokens, timeout=timeout)
            else:
                out = self._call_openai(model=model, system=system, prompt=prompt, max_tokens=max_tokens, timeout=timeout)
        except urllib.error.HTTPError as e:
            self._append_ledger({
                "product": product, "stage": stage, "run_id": run_id, "model": model, "provider": provider,
                "tokens_in": 0, "tokens_out": 0, "cost_usd": None, "cost_note": "not measured (request failed)",
                "started_at": started, "ended_at": time.time(), "status": "error",
                "error": f"HTTP {e.code}", "input_hash": "", "output_hash": "", "commit": ""})
            raise
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as e:
            self._append_ledger({
                "product": product, "stage": stage, "run_id": run_id, "model": model, "provider": provider,
                "tokens_in": 0, "tokens_out": 0, "cost_usd": None, "cost_note": "not measured (request failed)",
                "started_at": started, "ended_at": time.time(), "status": "error",
                "error": _redact(str(e)), "input_hash": "", "output_hash": "", "commit": ""})
            raise
        inp = int(out.get("input_tokens") or 0)
        tok_out = int(out.get("output_tokens") or 0)
        cost, cost_source = self._actual_cost(model, inp, tok_out)
        text = out.get("text") or ""
        with self._lock:
            b = config.budget_usd()
            if b is not None and cost is not None and self.spent_usd + cost > b:
                self._append_ledger({
                    "product": product, "stage": stage, "run_id": run_id, "model": model, "provider": provider,
                    "tokens_in": inp, "tokens_out": tok_out, "cost_usd": cost, "cost_source": cost_source,
                    "started_at": started, "ended_at": time.time(), "status": "budget_exceeded",
                    "input_hash": "", "output_hash": "", "commit": ""})
                raise BudgetExceeded(
                    f"budget exceeded after call: spent={self.spent_usd:.6f} call={cost:.6f} budget={b:.6f}")
            if cost is not None:
                self.spent_usd += cost
            self.calls += 1
            self.input_tokens += inp
            self.output_tokens += tok_out
        note = "not measured (model not in pricing.json)" if cost is None else ""
        self._append_ledger({
            "product": product, "stage": stage, "run_id": run_id, "model": model, "provider": provider,
            "tokens_in": inp, "tokens_out": tok_out, "cost_usd": cost,
            "cost_source": cost_source, "cost_note": note,
            "started_at": started, "ended_at": time.time(), "status": "ok",
            "input_hash": "", "output_hash": "", "commit": ""})
        log.capture("model_call", stage=stage, model=model, provider=provider, tokens_in=inp, tokens_out=tok_out,
                    cost_usd=cost, cost_source=cost_source)
        return {"text": text, "usage": Usage(inp, tok_out, cost, model, cost_source), "raw_id": out.get("raw_id")}


CLIENT = ModelClient()
