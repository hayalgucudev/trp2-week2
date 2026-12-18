"""
log.py - the capture log.

Every call that comes IN (deliveries, orders) and every call that goes OUT to
the client's services is appended to data/capture.jsonl. Secrets are removed.

WHY: the brief does not show the exact field names of ticket and order data.
After your first practice run, this file shows the real shapes, so any
mismatch can be fixed in minutes instead of guessed. It is also your evidence
when Parrot asks "what happened in your harness?".
"""
import json
import os
import re
import threading
import time

from . import config

_lock = threading.Lock()
_SECRET_KEYS = {
    "factory_token", "app_token", "authorization", "secret", "token", "api_key", "key",
    "webhook_secret", "inbound_secret", "x-simhours-signature",
}
_SECRET_ENV_VARS = (
    "SIMHOURS_SIGNING_SECRET",
    "SIMHOURS_SECRET",
    "SIMHOURS_MODEL_API_KEY",
    "HARNESS_MODEL_API_KEY",
    "SIMHOURS_GIT_REMOTE",
)
_RUNTIME_SECRETS: set[str] = set()


def register_secret(val: str | None) -> None:
    s = str(val or "").strip()
    if len(s) >= 6:
        _RUNTIME_SECRETS.add(s)


def _scrub_str(s: str) -> str:
    out = re.sub(r"whsec_\S+", "[REDACTED]", s)
    out = re.sub(r"(?i)bearer\s+\S+", "Bearer [REDACTED]", out)
    secrets = [os.environ.get(k, "").strip() for k in _SECRET_ENV_VARS]
    sec_file = config.secret()
    if sec_file:
        secrets.append(sec_file)
    secrets.extend(_RUNTIME_SECRETS)
    for val in secrets:
        if val and len(val) >= 6:
            out = out.replace(val, "[REDACTED]")
    if len(out) > 4000:
        return out[:4000] + "...[cut]"
    return out


def _scrub(o):
    if isinstance(o, dict):
        return {k: ("***" if str(k).lower() in _SECRET_KEYS else _scrub(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [_scrub(v) for v in o]
    if isinstance(o, str):
        return _scrub_str(o)
    return o


def capture(_event: str, **data) -> None:
    try:
        path = os.path.join(config.data_dir(), "capture.jsonl")
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        line = json.dumps({"t": round(time.time(), 3), "event": _event, **_scrub(data)}, default=str)
        with _lock, open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass  # logging must never break a delivery
