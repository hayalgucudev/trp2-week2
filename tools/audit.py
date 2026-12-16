"""Audit data/capture.jsonl: tool outcomes and redacted example results.

Usage:
  py tools/audit.py --capture data/capture.jsonl
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.world import _looks_unavailable  # noqa: E402

FOCUS = [
    "helpdesk_reply", "helpdesk_note", "helpdesk_set_status",
    "payments_refund", "payments_credit", "payments_replacement",
    "payments_label", "payments_exchange",
    "teamchat_request_approval", "teamchat_get_approval",
    "approval.decided", "mark_build_complete", "report_change_live",
]
SECRET_KEYS = {"token", "secret", "webhook_secret", "authorization", "api_key", "factory_token", "app_token", "key"}
EMAIL = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+)")


def load(path: Path):
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    return rows


def redact(obj, depth=0):
    if depth > 8:
        return "...[depth]"
    if isinstance(obj, dict):
        return {k: ("***" if str(k).lower() in SECRET_KEYS else redact(v, depth + 1))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v, depth + 1) for v in obj[:8]]
    if isinstance(obj, str):
        s = EMAIL.sub(lambda m: "***@" + m.group(2), obj)
        return s[:260] + ("...[cut]" if len(s) > 260 else "")
    return obj


def classify(row):
    """Return the outcome flags for one world_call row."""
    res = row.get("result")
    unavailable = bool(row.get("unavailable")) or _looks_unavailable(res)
    err = res.get("error") if isinstance(res, dict) else None
    code = str(err.get("code", "")) if isinstance(err, dict) else str(err)
    msg = str(err.get("message", "")) if isinstance(err, dict) else ""
    error = bool(row.get("is_error")) or (isinstance(res, dict) and res.get("ok") is False) or bool(err)
    unknown_tool = "unknown_tool" in (code + msg).lower()
    invalid_args = "invalid_args" in (code + msg).lower()
    replayed = False
    if isinstance(res, dict):
        replayed = bool(res.get("replayed"))
        data = res.get("data")
        if isinstance(data, dict):
            replayed = replayed or bool(data.get("replayed"))
    ok = (not error and not unavailable and not unknown_tool and not invalid_args)
    return {"ok": ok, "error": error, "unavailable": unavailable,
            "unknown_tool": unknown_tool, "invalid_args": invalid_args, "replayed": replayed}


def first_good(rows, tool):
    bad_first = None
    for row in rows:
        if row.get("event") != "world_call" or str(row.get("tool")) != tool:
            continue
        flags = classify(row)
        if flags["ok"] or flags["replayed"]:
            return row
        if bad_first is None:
            bad_first = row
    return bad_first


def check_approval_id(rows):
    for row in rows:
        if row.get("event") == "world_call" and row.get("tool") == "teamchat_request_approval":
            res = row.get("result") or {}
            data = res.get("data") if isinstance(res, dict) else {}
            resp = data.get("response") if isinstance(data, dict) else {}
            payload = resp if isinstance(resp, dict) else (data if isinstance(data, dict) else res)
            aid = payload.get("approval_id") or payload.get("id")
            return aid is not None, aid
    return None, "not present in capture"


def check_status_values(rows):
    seen = set()
    for row in rows:
        if row.get("event") == "world_call" and row.get("tool") == "helpdesk_set_status":
            a = row.get("args") or {}
            seen.add(str(a.get("status", "")))
    allowed = {"waiting_on_customer", "with_person", "solved", "pending", "open", "closed", "resolved"}
    return seen, seen <= allowed


def check_approval_decided(rows):
    for row in rows:
        if row.get("event") == "deliver_in" and str(row.get("kind")) == "approval.decided":
            p = row.get("payload") or {}
            return True, {k: p.get(k) for k in ("approval_id", "id", "decision", "status", "approved", "event_id")}
    for row in rows:
        if row.get("event") == "webhook_in" and "approval" in str(row.get("type")):
            return True, {"type": row.get("type"), "data": row.get("data")}
    return False, "not present in capture"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--capture', default='data/capture.jsonl')
    args = ap.parse_args()
    rows = load(Path(args.capture))
    cols = ["calls", "ok", "error", "unavailable", "unknown_tool", "invalid_args", "replayed"]
    stats = defaultdict(lambda: dict.fromkeys(cols, 0))
    for row in rows:
        if row.get("event") != "world_call":
            continue
        tool = str(row.get("tool") or "(none)")
        flags = classify(row)
        stats[tool]["calls"] += 1
        for k in cols[1:]:
            stats[tool][k] += int(flags[k])

    print(f"capture: {args.capture}  ({len(rows)} events)")
    print("tool | calls | ok | error | unavailable | unknown_tool | invalid_args | replayed")
    print("-" * 100)
    for tool in sorted(stats):
        s = stats[tool]
        print(" | ".join([tool] + [str(s[c]) for c in cols]))

    print("\nREDACTED EXAMPLE RESULT (one per requested item)")
    print("-" * 100)
    for tool in FOCUS:
        row = first_good(rows, tool)
        if row is None:
            print(f"\n## {tool}\n(not present in capture)")
            continue
        print(f"\n## {tool}")
        print("args: " + json.dumps(redact(row.get("args")), ensure_ascii=False))
        print("result: " + json.dumps(redact(row.get("result")), ensure_ascii=False))
        if tool == "teamchat_request_approval":
            ok, aid = check_approval_id(rows)
            print(f"parsed approval_id: {aid!r} -> {'OK' if ok else 'MISMATCH'}")
        if tool == "helpdesk_set_status":
            seen, ok = check_status_values(rows)
            print(f"parsed status values: {sorted(seen)} -> {'OK' if ok else 'MISMATCH'}")
        if tool == "approval.decided":
            ok, parsed = check_approval_decided(rows)
            print(f"parsed approval decision: {json.dumps(redact(parsed), ensure_ascii=False)} -> "
                  f"{'OK' if ok else 'NOT PRESENT'}")

    print("\nPARSING CHECKS")
    print("-" * 100)
    replayed_total = sum(s["replayed"] for s in stats.values())
    print(f"replayed:true results counted as success: {replayed_total} "
          f"({'OK' if replayed_total == 0 else 'see rows above; classify() treats replayed as ok'})")
    ok, aid = check_approval_id(rows)
    print(f"approval id extracted: {aid!r} -> {'OK' if ok else 'MISMATCH / not present'}")
    seen, status_ok = check_status_values(rows)
    print(f"status values: {sorted(seen)} -> {'OK' if status_ok else 'MISMATCH'}")
    present, parsed = check_approval_decided(rows)
    print(f"approval.decided delivery/webhook: {json.dumps(redact(parsed), ensure_ascii=False)} -> "
          f"{'OK' if present else 'NOT PRESENT IN CAPTURE'}")


if __name__ == '__main__':
    main()
