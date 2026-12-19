"""
world.py - talking to "the world": the client's help desk, payments and team chat.

The world is itself an MCP server. MCP is JSON-RPC over HTTP:
    POST {mcp_url}   {"jsonrpc":"2.0","id":1,"method":"tools/call",
                      "params":{"name":"payments_refund","arguments":{...}}}
with header  Authorization: Bearer <token>.

THREE PROTECTIONS BUILT IN
 1. RETRY: the help desk "sometimes returns 503" (Sam, IT). 503 = try again soon.
    We retry with waiting, until a deadline.
 2. ARGUMENT ADAPTER: the brief does not list exact argument names. The world's
    own `tools/list` does. We read it once and map our names (order_id) to theirs
    (order_number) using ALIASES. If the schema is unknown we send ours unchanged.
 3. CAPTURE LOG: every call and answer is written to data/capture.jsonl.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from . import log


class WorldError(Exception):
    """The world refused or failed in a way retrying will not fix."""


class WorldUnavailable(WorldError):
    """503 / timeout / 'try again' - safe to retry."""


# our semantic argument name -> names the world might use for it
ALIASES = {
    "ticket_id": ["ticket_id", "ticket", "id", "ticketId"],
    "order_id": ["order_id", "order", "order_number", "orderId", "id", "number"],
    "approval_id": ["approval_id", "approvalId", "id"],
    "email": ["email", "customer_email", "customerEmail", "customer", "customer_id", "address"],
    "days": ["days", "window_days", "last_days", "since_days", "n"],
    "line_id": ["line_id", "line", "item_id", "sku", "lineId", "item"],
    "amount": ["amount", "refund_amount", "credit_amount", "value", "total", "sum"],
    "shipping_amount": ["shipping_amount", "shipping", "shipping_refund"],
    "idempotency_key": ["idempotency_key", "idempotencyKey", "key", "request_key"],
    "message": ["message", "body", "text", "content", "reply"],
    "status": ["status", "state"],
    "channel": ["channel", "channel_id", "room"],
    "summary": ["summary", "description", "text", "message", "reason", "subject", "reason"],
    "reason": ["reason", "note", "memo", "why"],
    "subject": ["subject", "summary", "title", "text"],
    "query": ["query", "q", "search", "text"],
    "page": ["page", "page_id", "id", "pageId"],
    "page_id": ["page_id", "page", "id"],
    "note": ["note", "body", "text", "message", "content"],
    "text": ["text", "message", "body", "content"],
    "persona_id": ["persona_id", "person", "persona", "person_id"],
    "question": ["question", "text", "message", "q"],
}

# When a tool name doesn't exist in the world, try these alternates (in order).
TOOL_ALTS = {
    "payments_get_order": ["payments_get", "orders_get"],
    "payments_find_orders": ["orders_search"],
    "helpdesk_customer_returns": [],
    "helpdesk_note": [],
    "payments_credit": ["payments_issue_credit"],
    "payments_label": [],
    "payments_exchange": [],
    "payments_replacement": [],
}

STATUS_MAP = {
    "waiting_on_customer": ["waiting_on_customer", "pending", "open"],
    "with_person": ["with_person", "pending", "open"],
    "solved": ["solved", "closed", "resolved"],
}


def _text_of(result: dict):
    """MCP answers come as structuredContent or as JSON/text inside content[0].text."""
    if not isinstance(result, dict):
        return result
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    parts = result.get("content") or []
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"]
    joined = "\n".join(texts).strip()
    if not joined:
        return {}
    try:
        return json.loads(joined)
    except ValueError:
        return {"text": joined}


def _looks_unavailable(obj, depth: int = 0) -> bool:
    """Detect outage envelopes that may arrive inside an HTTP/MCP 'ok' response.

    The world sometimes answers HTTP 200 / {"ok": true} but the *payload* says
    data.status == "unavailable" or response.status == 503. Such an answer is a
    retryable outage, never a successful tool result (and never a completed write).
    """
    if not isinstance(obj, dict) or depth > 6:
        return False
    status = obj.get("status")
    if status == 503 or str(status).lower() in ("unavailable", "service_unavailable"):
        return True
    err = obj.get("error")
    if isinstance(err, dict):
        if str(err.get("code", "")).lower() in ("unavailable", "service_unavailable", "503"):
            return True
        if str(err.get("message", "")).lower().startswith("503"):
            return True
    elif str(err).lower() in ("unavailable", "service_unavailable", "503"):
        return True
    for key in ("data", "response", "result"):
        child = obj.get(key)
        if isinstance(child, dict) and _looks_unavailable(child, depth + 1):
            return True
    return False


def unwrap(obj):
    """Unwrap common SimHours/world envelopes so callers see the payload."""
    if not isinstance(obj, dict):
        return obj
    # Envelope like {ok, data:{status,response,...}, error, grade}
    if isinstance(obj.get("data"), dict) and any(k in obj["data"] for k in ("response", "status", "tool", "replayed")):
        obj = {**obj["data"], **{k: v for k, v in obj.items() if k not in ("data",)}}
    # Envelope like {status, response:{...}, tool}
    if isinstance(obj.get("response"), dict):
        inner = obj["response"]
        # preserve useful top-level fields if missing inside
        for k in ("text", "ticket_id", "order_id", "id"):
            if k in obj and k not in inner:
                inner = {**inner, k: obj[k]}
        return inner
    if isinstance(obj.get("result"), dict) and "response" not in obj:
        return obj["result"]
    return obj


class WorldClient:
    def __init__(self, mcp_url: str, token: str, label: str = "world"):
        self.url = mcp_url
        self.token = token
        self.label = label
        self._rpc_id = 0
        self._schemas = None   # tool name -> input schema (from tools/list)
        self._session = None
        self._initialized = False

    # ---------------- low level HTTP ----------------
    def _post(self, payload: dict, timeout: float = 30.0):
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Authorization": f"Bearer {self.token}"}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self._session = sid
                raw = resp.read().decode("utf-8", "replace")
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")[:500]
            if e.code in (429, 500, 502, 503, 504):
                raise WorldUnavailable(f"HTTP {e.code}: {text}")
            raise WorldError(f"HTTP {e.code}: {text}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            raise WorldUnavailable(f"network: {e}")
        if not raw.strip():
            return {}
        if "text/event-stream" in ctype or raw.lstrip().startswith(("event:", "data:")):
            last = None
            for line in raw.splitlines():
                if line.startswith("data:"):
                    last = line[5:].strip()
            raw = last or "{}"
        try:
            return json.loads(raw)
        except ValueError:
            raise WorldError(f"not JSON: {raw[:200]}")

    def _rpc(self, method: str, params: dict | None = None):
        self._rpc_id += 1
        msg = {"jsonrpc": "2.0", "id": self._rpc_id, "method": method}
        if params is not None:
            msg["params"] = params
        out = self._post(msg)
        if isinstance(out, dict) and out.get("error"):
            err = out["error"]
            text = json.dumps(err)
            if "503" in text or "unavailable" in text.lower() or "try again" in text.lower():
                raise WorldUnavailable(text)
            raise WorldError(text)
        return out.get("result", {}) if isinstance(out, dict) else out

    def _ensure_init(self):
        if self._initialized:
            return
        try:
            self._rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                     "clientInfo": {"name": "halden-harness", "version": "0.1.0"}})
        except WorldError:
            pass   # stateless servers may not need it
        self._initialized = True

    # ---------------- tool listing and argument adapter ----------------
    def tools(self) -> dict:
        if self._schemas is None:
            self._ensure_init()
            res = self._rpc("tools/list", {})
            self._schemas = {t["name"]: (t.get("inputSchema") or {}) for t in res.get("tools", [])}
            log.capture("world_tools", world=self.label, tools=self._schemas)
        return self._schemas

    def _resolve_name(self, tool: str) -> str:
        names = self.tools()
        if tool in names or not names:
            return tool
        # Only map when the exact requested name is NOT accepted by the world.
        for n in names:                      # allow prefixes like "helpdesk.get_ticket"
            if n.endswith(tool) or n.replace(".", "_").replace("-", "_").endswith(tool):
                return n
        for alt in TOOL_ALTS.get(tool, []):
            if alt in names:
                return alt
            for n in names:
                if n.endswith(alt) or n.replace(".", "_").replace("-", "_").endswith(alt):
                    return n
        return tool

    def _adapt(self, tool: str, args: dict) -> dict:
        schema = self.tools().get(tool) or {}
        props = schema.get("properties")
        if not props:
            # Still apply schema conformance when a schema exists (may use $ref-only/other forms).
            if schema:
                return self._conform_args(tool, args, schema)
            return args
        out = {}
        for k, v in args.items():
            if k in props:
                out[k] = v
                continue
            for cand in ALIASES.get(k, []):
                if cand in props and cand not in out and cand not in args:
                    out[cand] = v
                    break
            else:
                log.capture("arg_dropped", tool=tool, arg=k, path=k, accepted=list(props))
        # Coerce enum values only when the exact value is NOT accepted by schema.
        for k, v in list(out.items()):
            spec = props.get(k) or {}
            enum = spec.get("enum")
            if isinstance(enum, list) and v not in enum:
                for cand in STATUS_MAP.get(str(v), []):
                    if cand in enum:
                        log.capture("arg_coerced", tool=tool, arg=k, from_value=v, to_value=cand, enum=enum)
                        out[k] = cand
                        break
        return self._conform_args(tool, out, schema)

    def _conform_args(self, tool: str, args: dict, schema: dict) -> dict:
        """Conform args recursively to JSON schema; drop unknown keys when additionalProperties is false."""
        try:
            from .release import conform_args_to_tool_schema
            conformed, dropped = conform_args_to_tool_schema(tool, args, schema)
        except Exception:
            return args
        for p in dropped:
            # Log PATH only, never the value.
            log.capture("arg_dropped", tool=tool, arg=p, path=p)
        return conformed if isinstance(conformed, dict) else args

    # ---------------- the one function the rest of the code uses ----------------
    def call(self, tool: str, args: dict, deadline: float | None = None):
        """Call a world tool. Retries 503s with growing waits until `deadline` (unix time)."""
        deadline = deadline or (time.time() + 60)
        wait = 0.5
        attempt = 0
        while True:
            attempt += 1
            try:
                try:
                    self._ensure_init()
                    real = self._resolve_name(tool)
                    send = self._adapt(real, args)
                except WorldUnavailable:
                    raise
                except WorldError:
                    real, send = tool, args
                res = self._rpc("tools/call", {"name": real, "arguments": send})
                out = _text_of(res)
                is_err = bool(isinstance(res, dict) and res.get("isError"))
                if isinstance(out, dict) and out.get("ok") is False:
                    is_err = True
                # Outages may arrive INSIDE an "ok": true envelope. They must be
                # retried, and a mutating call must never be recorded as done.
                if _looks_unavailable(out):
                    log.capture("world_call", world=self.label, tool=real, args=send, attempt=attempt,
                                result=out, is_error=True, unavailable=True)
                    raise WorldUnavailable(json.dumps(out)[:400])
                text = json.dumps(out)[:400].lower()
                log.capture("world_call", world=self.label, tool=real, args=send, attempt=attempt,
                            result=out, is_error=bool(is_err))
                if is_err:
                    if "503" in text or "unavailable" in text or "try again" in text or "temporar" in text:
                        raise WorldUnavailable(text)
                    raise WorldError(f"{tool}: {text}")
                return unwrap(out)
            except WorldUnavailable as e:
                log.capture("world_retry", world=self.label, tool=tool, attempt=attempt, why=str(e)[:200])
                if time.time() + wait > deadline:
                    raise
                time.sleep(wait)
                wait = min(wait * 2, 8)
