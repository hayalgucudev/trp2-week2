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
           commit: str = "", note: str = "") -> dict:
    started = float(started_at if started_at is not None else time.time())
    ended = float(ended_at if ended_at is not None else time.time())
    row = {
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
    if note:
        row["note"] = note[:500]
    path = ledger_path()
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, default=str) + "\n")
    return row


def export_to_repo() -> dict:
    """Copy sandbox workdir artifacts into repo-side folders (ledger/, deliveries/ gitignored data stays local).
    This makes evidence available for RESULTS/RELEASES generation."""
    repo = _repo_root()
    src_root = config.workdir()
    copied = {"ledger": 0, "deliveries": 0, "git_log": False}
    # ledger
    src_ledger = os.path.join(src_root, "ledger", "ledger.jsonl")
    dst_ledger = os.path.join(repo, "ledger", "ledger.jsonl")
    if os.path.exists(src_ledger):
        os.makedirs(os.path.dirname(dst_ledger), exist_ok=True)
        rows = []
        if os.path.exists(dst_ledger):
            rows = open(dst_ledger, encoding="utf-8").read().splitlines()
        new = open(src_ledger, encoding="utf-8").read().splitlines()
        # append only unseen lines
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
    if os.path.isdir(src_del):
        os.makedirs(dst_del, exist_ok=True)
        for name in os.listdir(src_del):
            s = os.path.join(src_del, name)
            d = os.path.join(dst_del, name)
            if os.path.isfile(s) and not os.path.exists(d):
                import shutil
                shutil.copy2(s, d)
                copied["deliveries"] += 1
    # git log snapshot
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
