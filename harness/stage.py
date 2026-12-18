"""
stage.py - append-only stage ledger (JSONL) for factory builds.

Each stage run appends one JSON line to ledger/ledger.jsonl with:
product, stage, run_id, model, tokens_in, tokens_out, cost_usd,
started_at, ended_at, status, input_hash, output_hash, commit.

Cost comes from the model client / pricing.json only. Never typed by hand.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any

from . import config


def _repo_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def ledger_dir() -> str:
    explicit = os.environ.get("LEDGER_DIR", "").strip()
    if explicit:
        path = explicit
    elif os.environ.get("SIMHOURS_WORKDIR", "").strip():
        # Sandbox: all working files under SIMHOURS_WORKDIR.
        path = os.path.join(config.workdir(), "ledger")
    elif os.environ.get("DATA_DIR", "").strip():
        # Tests/local isolated runs: keep ledger next to DATA_DIR.
        path = os.path.join(config.data_dir(), "ledger")
    else:
        # Default: repo-side ledger/ for evidence.
        path = os.path.join(_repo_root(), "ledger")
    os.makedirs(path, exist_ok=True)
    return path


def ledger_path() -> str:
    return os.path.join(ledger_dir(), "ledger.jsonl")


def sha(obj: Any) -> str:
    try:
        raw = json.dumps(obj, sort_keys=True, default=str, separators=(",", ":")).encode()
    except Exception:
        raw = str(obj).encode()
    return hashlib.sha256(raw).hexdigest()


def record(*, product: str, stage: str, run_id: str = "", model: str = "none",
           tokens_in: int = 0, tokens_out: int = 0, cost_usd=None,
           started_at: float | None = None, ended_at: float | None = None,
           status: str = "ok", input_obj: Any = "", output_obj: Any = "",
           commit: str = "", note: str = "", kind: str = "stage",
           cost_source: str = "") -> dict:
    started = float(started_at if started_at is not None else time.time())
    ended = float(ended_at if ended_at is not None else time.time())
    kind = str(kind or "stage")
    if kind not in ("stage", "model_call"):
        raise ValueError(f"unknown ledger kind: {kind}")
    # Stage rows never carry token/cost accounting; only model_call rows do.
    if kind == "stage":
        tokens_in = 0
        tokens_out = 0
        cost_usd = None
    row = {
        "kind": kind,
        "product": str(product),
        "stage": str(stage),
        "run_id": str(run_id),
        "model": str(model or "none"),
        "tokens_in": int(tokens_in or 0),
        "tokens_out": int(tokens_out or 0),
        "cost_usd": (None if cost_usd is None else float(cost_usd)),
        "started_at": started,
        "ended_at": ended,
        "status": str(status),
        "input_hash": sha(input_obj),
        "output_hash": sha(output_obj),
        "commit": str(commit or ""),
    }
    if row["cost_usd"] is None:
        row["cost_note"] = "not measured"
    if cost_source:
        row["cost_source"] = str(cost_source)
    if note:
        row["note"] = note[:500]
    path = ledger_path()
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, default=str) + "\n")
    return row


def record_routing(*, product: str, run_id: str = "", ticket_id: str = "",
                   routing: str = "rules", calls_avoided: int = 0,
                   fallback_used: bool = False, reason: str = "",
                   stage: str = "intent_flags") -> dict:
    """Append one per-ticket routing row (rules vs model, calls avoided) to ledger/ledger.jsonl."""
    row = {
        "kind": "routing",
        "product": str(product),
        "stage": str(stage),
        "run_id": str(run_id),
        "ticket_id": str(ticket_id),
        "routing": ("model" if routing == "model" else "rules"),
        "calls_avoided": int(calls_avoided or 0),
        "fallback_used": bool(fallback_used),
        "reason": str(reason or "")[:200],
        "ts": time.time(),
    }
    path = ledger_path()
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, default=str) + "\n")
    return row


def stage_cost(rows: list[dict], *, product: str, stage_name: str, run_id: str = "") -> dict:
    """Sum model_call costs for a stage. Stage cost is derived, never stored as money-bearing stage row."""
    total = 0.0
    measured = True
    calls = 0
    for r in rows:
        if r.get("kind") != "model_call":
            continue
        if r.get("product") != product or r.get("stage") != stage_name:
            continue
        if run_id and r.get("run_id") != run_id:
            continue
        calls += 1
        c = r.get("cost_usd")
        if c is None:
            measured = False
        else:
            total += float(c)
    return {"product": product, "stage": stage_name, "run_id": run_id, "model_calls": calls,
            "cost_usd": (round(total, 8) if measured else None),
            "cost_note": (None if measured else "not measured")}


def export_to_repo(*, force: bool = False) -> dict:
    """Copy sandbox workdir artifacts into repo-side folders.
    This makes evidence available for RESULTS/RELEASES generation.
    No-op unless running in sandbox (SIMHOURS_WORKDIR set) or force=True (explicit command)."""
    if not force and not os.environ.get("SIMHOURS_WORKDIR", "").strip():
        return {"skipped": "not_sandbox", "ledger": 0, "deliveries": 0, "git_log": False}
    repo = _repo_root()
    src_root = config.workdir()
    copied = {"ledger": 0, "deliveries": 0, "git_log": False, "source": src_root, "dest": repo}
    # ledger (ledger.jsonl and gate.jsonl)
    for fname in ("ledger.jsonl", "gate.jsonl"):
        src_ledger = os.path.join(src_root, "ledger", fname)
        dst_ledger = os.path.join(repo, "ledger", fname)
        if os.path.exists(src_ledger) and os.path.abspath(src_ledger) != os.path.abspath(dst_ledger):
            os.makedirs(os.path.dirname(dst_ledger), exist_ok=True)
            rows = []
            if os.path.exists(dst_ledger):
                with open(dst_ledger, encoding="utf-8") as f:
                    rows = f.read().splitlines()
            with open(src_ledger, encoding="utf-8") as f:
                new = f.read().splitlines()
            seen = set(rows)
            with open(dst_ledger, "a", encoding="utf-8") as f:
                for line in new:
                    if line and line not in seen:
                        f.write(line + "\n")
                        copied["ledger"] += 1
                        seen.add(line)
    # deliveries
    src_del = os.path.join(src_root, "deliveries")
    dst_del = os.path.join(repo, "deliveries")
    if os.path.isdir(src_del) and os.path.abspath(src_del) != os.path.abspath(dst_del):
        os.makedirs(dst_del, exist_ok=True)
        for name in os.listdir(src_del):
            s = os.path.join(src_del, name)
            d = os.path.join(dst_del, name)
            if os.path.isfile(s) and not os.path.exists(d):
                import shutil
                shutil.copy2(s, d)
                copied["deliveries"] += 1
    # git log snapshot (only when exporting)
    try:
        import subprocess
        out = subprocess.check_output(["git", "log", "--pretty=format:%H %ct %s"], cwd=repo, text=True, timeout=10)
        os.makedirs(os.path.join(repo, "ledger"), exist_ok=True)
        with open(os.path.join(repo, "ledger", "git_log.txt"), "w", encoding="utf-8") as f:
            f.write(out + "\n")
        copied["git_log"] = True
    except Exception:
        copied["git_log"] = False
    return copied
