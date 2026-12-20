"""
server.py - the FRONT DOOR (brief item 1 and "Factory contract v1").

What it does for every incoming call:
  1. SECURITY: check  Authorization: Bearer <secret>  and the HMAC signature
       X-SimHours-Signature: t=<unix>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">
     and that t is fresh (max 5 minutes old). Anything else gets 401.
  2. Understand the request. Two shapes are accepted:
       a) MCP JSON-RPC at POST /mcp   (initialize, tools/list, tools/call)
       b) plain JSON at POST /<toolname> or /tools/<toolname>  (body = the tool's arguments)
  3. Run one of the four contract tools: describe, submit_order, order_status, deliver.

Zero third-party packages: only Python's standard library, so Docker stays tiny.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config, log
from .desk import Desk
from .factory import Factory
from .model import CLIENT as MODEL
from .store import Store

STORE = None
DESK = None
FACTORY = None

_WID_LOCKS = {}
_WID_GUARD = threading.Lock()


def _wid_lock(wid):
    with _WID_GUARD:
        return _WID_LOCKS.setdefault(wid, threading.Lock())


TOOL_SCHEMAS = {
    "describe": {"type": "object", "properties": {}},
    "submit_order": {"type": "object", "properties": {
        "order_id": {"type": "string"}, "run_id": {"type": "string"},
        "kind": {"type": "string", "enum": ["new_product", "change"]}, "product_id": {"type": "string"},
        "client_name": {"type": "string"}, "request_text": {"type": "string"}, "world": {"type": "object"},
        "virtual_now": {"type": "string"}, "model_gateway": {"type": "object"}},
        "required": ["order_id", "run_id", "kind", "request_text", "world"]},
    "order_status": {"type": "object", "properties": {"order_id": {"type": "string"}},
                     "required": ["order_id"]},
    "deliver": {"type": "object", "properties": {
        "product_id": {"type": "string"}, "request_id": {"type": "string"}, "kind": {"type": "string"},
        "virtual_now": {"type": "string"}, "payload": {"type": "object"}},
        "required": ["product_id", "request_id", "kind", "payload"]},
}
TOOL_DESCRIPTIONS = {
    "describe": "Who this harness is: contract version, name, version, repo, harnesses, models.",
    "submit_order": "Receive a new product request or a change order. Answers fast, works in the background.",
    "order_status": "State of an order: queued, discovering, building, testing, deploying, live, failed.",
    "deliver": "Handle one live request for a product. The same request_id twice returns the first result.",
}


def init_state():
    global STORE, DESK, FACTORY
    STORE = Store(os.path.join(config.data_dir(), "harness.db"))
    DESK = Desk(STORE)
    FACTORY = Factory(STORE)
    DESK.start_poller()          # also reads approval decisions from teamchat_get_approval


# ------------------------------------------------------------------ the four tools
def tool_describe(_args):
    models = []
    if config.model_name():
        models.append(config.model_name())
    elif config.model_anthropic_base_url():
        models.append("anthropic-compatible")
    return {"contract_version": "1", "name": "Factory Harness (deterministic ticket desk)",
            "version": config.harness_version(), "repo_url": config.repo_url(),
            "harnesses": ["policy-engine", "discovery-script", "gate", "model-client"],
            "models": models,
            "sandbox_ready": True,
            "budget_usd": config.budget_usd(),
            "budget_remaining_usd": MODEL.budget_remaining()}


def tool_submit_order(args):
    return FACTORY.submit(args)


def tool_order_status(args):
    return FACTORY.status(args.get("order_id", ""))


def tool_deliver(args):
    return DESK.deliver(args)


TOOLS = {"describe": tool_describe, "submit_order": tool_submit_order,
         "order_status": tool_order_status, "deliver": tool_deliver}


# ------------------------------------------------------------------ security
def _std_webhook_ok(secret: str, headers, raw: bytes, max_age: int) -> bool:
    """'Standard Webhooks' style: headers webhook-id, webhook-timestamp, webhook-signature.
    Signed text is "<id>.<timestamp>.<body>", HMAC-SHA256, base64, header value like "v1,<sig> v1,<sig2>".
    The key may be the raw secret or the base64 part after a "whsec_" prefix, so we try both."""
    import base64
    wid, ts, sig = headers.get("webhook-id", ""), headers.get("webhook-timestamp", ""), headers.get("webhook-signature", "")
    if not (wid and ts and sig):
        return False
    try:
        if abs(time.time() - int(ts)) > max_age:
            return False
    except ValueError:
        return False
    keys = [secret.encode()]
    try:
        keys.append(base64.b64decode(secret[6:] if secret.startswith("whsec_") else secret, validate=True))
    except Exception:
        pass
    msg = f"{wid}.{ts}.".encode() + raw
    for key in keys:
        want = base64.b64encode(hmac.new(key, msg, hashlib.sha256).digest()).decode()
        for part in sig.split():
            got = part.split(",", 1)[-1]
            if hmac.compare_digest(want, got):
                return True
    return False


def verify(secret: str, headers, raw: bytes, max_age: int = 300) -> bool:
    """Accept a call if EITHER signature scheme checks out. A retry re-sends the same webhook-id with a NEW
    timestamp and signature: that is fine here, because we only check freshness + signature; duplicates are
    stopped later by request_id / order_id, which return the first result."""
    if headers.get("webhook-signature"):
        if _std_webhook_ok(secret, headers, raw, max_age):
            return True
    auth = headers.get("Authorization", "")
    sig = headers.get("X-SimHours-Signature", "")
    if not sig:
        return False
    if not hmac.compare_digest(auth.encode(), f"Bearer {secret}".encode()):
        return False
    try:
        parts = dict(p.strip().split("=", 1) for p in sig.split(","))
        t, got = parts["t"], parts["v1"]
        if abs(time.time() - int(t)) > max_age:
            return False
    except (KeyError, ValueError):
        return False
    want = hmac.new(secret.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, got)


def sign(secret: str, raw: bytes, t: int | None = None) -> dict:
    """Used by tests (and handy for curl): make the headers Sim Hours would send."""
    t = int(t or time.time())
    mac = hmac.new(secret.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    return {"Authorization": f"Bearer {secret}", "X-SimHours-Signature": f"t={t},v1={mac}"}


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):          # quiet console; the capture log has what matters
        pass

    def _send(self, code: int, obj=None):
        cache_key = getattr(self, "_cache_key", None)
        if cache_key and code == 200 and obj is not None:
            STORE.put("webhooks", cache_key, obj)
            self._cache_key = None
        body = b"" if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/health", "/healthz"):
            return self._send(200, {"ok": True, "name": "factory-harness", "version": config.harness_version()})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        self._cache_key = None                     # handler objects are reused on keep-alive connections
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            msg = json.loads(raw.decode() or "{}")
        except ValueError:
            return self._send(400, {"error": "body is not JSON"})
        path = self.path.split("?")[0].rstrip("/")
        tool_name = path.split("/")[-1]
        wid = self.headers.get("webhook-id")

        # World -> app webhooks (e.g. approval.decided) are signed with the RUN's webhook secret, not yours.
        if tool_name == "webhook":
            return self._webhook(raw, msg, wid)

        is_rpc = isinstance(msg, dict) and "jsonrpc" in msg
        wanted = (msg.get("params") or {}).get("name") if is_rpc and msg.get("method") == "tools/call" \
            else tool_name if tool_name in TOOLS else None

        secret = config.secret()
        if not config.allow_unsigned():
            if secret:
                if not verify(secret, self.headers, raw):
                    log.capture("auth_rejected", path=path,
                                header_names=sorted(k.lower() for k in self.headers.keys()))
                    return self._send(401, {"error": "bad signature"})
            elif not (wanted == "describe" or (is_rpc and msg.get("method") in ("initialize", "tools/list"))):
                # Before you have a secret, only describe may answer (registration check).
                return self._send(401, {"error": "no secret configured yet"})

        if wid:                                   # a repeated webhook-id gets the FIRST result, nothing re-runs
            cache_key = wid + ":" + hashlib.sha256(raw).hexdigest()
            with _wid_lock(cache_key):
                cached = STORE.get("webhooks", cache_key)
                if cached is not None:
                    return self._send(200, cached)
                self._cache_key = cache_key
                return self._dispatch(is_rpc, msg, tool_name)
        return self._dispatch(is_rpc, msg, tool_name)

    def _dispatch(self, is_rpc, msg, tool_name):
        if is_rpc:
            return self._rpc(msg)
        if tool_name in TOOLS:
            return self._call_plain(tool_name, msg)
        self._send(404, {"error": f"unknown tool {tool_name}"})

    def _webhook(self, raw, msg, wid):
        secrets = [p["world"].get("webhook_secret") for _, p in STORE.list("products")
                   if (p.get("world") or {}).get("webhook_secret")]
        if not config.allow_unsigned() and not any(_std_webhook_ok(sec, self.headers, raw, 300) for sec in secrets):
            log.capture("webhook_rejected", header_names=sorted(k.lower() for k in self.headers.keys()))
            return self._send(401, {"error": "bad signature"})
        if wid and not STORE.put_if_absent("webhooks_in", wid, {"t": time.time()}):
            return self._send(200, {"ok": True, "duplicate": True})
        typ, data = msg.get("type"), msg.get("data") or {}
        log.capture("webhook_in", webhook_id=wid, type=typ, data=data)
        try:
            if typ == "approval.decided":
                aid = str(data.get("approval_id", ""))
                rec = None
                for _, v in STORE.list("approvals"):
                    if str(v.get("aid")) == aid or str(v.get("approval_id")) == aid:
                        rec = v
                        break
                if rec is None:
                    rec = STORE.get("approvals", aid)
                if rec:
                    DESK.deliver({"product_id": rec["pid"], "request_id": wid or uuid.uuid4().hex,
                                  "kind": "approval.decided", "virtual_now": msg.get("timestamp"),
                                  "payload": {**data, "event_id": wid or ""}})
        except Exception as e:
            log.capture("webhook_error", error=repr(e)[:300])
        self._send(200, {"ok": True})

    def _call_plain(self, name, args):
        try:
            self._send(200, TOOLS[name](args if isinstance(args, dict) else {}))
        except Exception as e:                                   # never crash the server
            log.capture("tool_error", tool=name, error=repr(e))
            self._send(500, {"error": str(e)})

    def _rpc(self, msg):
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if mid is None:                                          # a notification: no answer body
            return self._send(202)

        def ok(result):
            self._send(200, {"jsonrpc": "2.0", "id": mid, "result": result})

        if method == "initialize":
            return ok({"protocolVersion": params.get("protocolVersion", "2025-03-26"),
                       "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": "factory-harness", "version": config.harness_version()}})
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": [{"name": n, "description": TOOL_DESCRIPTIONS[n], "inputSchema": TOOL_SCHEMAS[n]}
                                 for n in TOOLS]})
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in TOOLS:
                return self._send(200, {"jsonrpc": "2.0", "id": mid,
                                        "error": {"code": -32602, "message": f"unknown tool {name}"}})
            try:
                out = TOOLS[name](args)
                return ok({"content": [{"type": "text", "text": json.dumps(out)}],
                           "structuredContent": out, "isError": False})
            except Exception as e:
                log.capture("tool_error", tool=name, error=repr(e))
                return ok({"content": [{"type": "text", "text": f"error: {e}"}], "isError": True})
        self._send(200, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method}"}})


def make_server(host="0.0.0.0", port=None):
    init_state()
    return ThreadingHTTPServer((host, port if port is not None else config.port()), Handler)


def main():
    srv = make_server()
    print(f"Factory harness listening on port {srv.server_address[1]} (data in {config.data_dir()})", flush=True)
    srv.serve_forever()
