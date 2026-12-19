"""
release.py - build world-tool payloads that conform to the factory contract schemas.

Rules (from world tool schemas / factory contract v1):
- mark_build_complete.release: only product_id, version, repo_url, commit_sha,
  image_digest, webhook_url, endpoints, notes. additionalProperties false.
- report_change_live: only order_id, version, commit_sha, endpoints. additionalProperties false.
- Invalid / non-conforming optional values are OMITTED (never sent).
- notes truncated to 1800 chars.
- run_id / virtual_now must NOT be sent to the world (keep in local records only).
- Never put SIMHOURS_GIT_REMOTE value into payload or logs; repo URL comes from config.repo_url().
"""
from __future__ import annotations

import re
from typing import Any

_HTTPS_RE = re.compile(r"^https://[^\s]{1,492}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{7,64}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$")
_ENDPOINT_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")


def _https_or_none(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    return v if _HTTPS_RE.fullmatch(v) else None


def _commit_or_none(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    return v if _COMMIT_RE.fullmatch(v) else None



def _endpoints_or_none(v: Any) -> dict[str, str] | None:
    if not isinstance(v, dict):
        return None
    out: dict[str, str] = {}
    for k, val in v.items():
        if not isinstance(k, str) or not _ENDPOINT_KEY_RE.fullmatch(k):
            continue
        url = _https_or_none(val)
        if url is None:
            continue
        out[k] = url
        if len(out) >= 16:
            break
    return out or None


def _notes_or_none(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    return v[:1800]



def build_release_args(*, product_id: Any = None, version: Any, repo_url: Any = None,
                       commit_sha: Any = None, image_digest: Any = None,
                       webhook_url: Any = None, endpoints: Any = None,
                       notes: Any = None) -> dict:
    """Build a mark_build_complete `release` object with only allowed, valid fields."""
    out: dict[str, Any] = {}
    if isinstance(version, str) and 1 <= len(version) <= 64:
        out["version"] = version

    if isinstance(product_id, str) and len(product_id) <= 100:
        out["product_id"] = product_id


    ru = _https_or_none(repo_url)
    if ru is not None:
        out["repo_url"] = ru

    cs = _commit_or_none(commit_sha)
    if cs is not None:
        out["commit_sha"] = cs

    if isinstance(image_digest, str) and _DIGEST_RE.fullmatch(image_digest):
        out["image_digest"] = image_digest


    wu = _https_or_none(webhook_url)
    if wu is not None:
        out["webhook_url"] = wu

    ep = _endpoints_or_none(endpoints)
    if ep is not None:
        out["endpoints"] = ep

    n = _notes_or_none(notes)
    if n is not None:
        out["notes"] = n
    return out


def build_change_live_args(*, order_id: Any, version: Any, commit_sha: Any = None,
                           endpoints: Any = None) -> dict:
    """Build report_change_live arguments with only allowed, valid fields."""
    out: dict[str, Any] = {}
    if isinstance(order_id, str) and _ORDER_ID_RE.fullmatch(order_id):
        out["order_id"] = order_id
    if isinstance(version, str) and 1 <= len(version) <= 64:
        out["version"] = version

    cs = _commit_or_none(commit_sha)
    if cs is not None:
        out["commit_sha"] = cs
    ep = _endpoints_or_none(endpoints)
    if ep is not None:
        out["endpoints"] = ep
    return out


def _resolve_ref(schema: Any, root_schema: dict) -> Any:
    if not isinstance(schema, dict):
        return schema
    ref = schema.get("$ref")
    if not isinstance(ref, str):
        return schema
    # only local #/$defs/... refs needed
    if ref.startswith("#/"):
        node: Any = root_schema
        for part in ref[2:].split("/"):
            if not isinstance(node, dict):
                return schema
            node = node.get(part)
        if isinstance(node, dict):
            merged = dict(node)
            for k, v in schema.items():
                if k != "$ref":
                    merged.setdefault(k, v)
            return merged
    return schema


def conform_to_schema(value: Any, schema: Any, root_schema: dict | None = None, path: str = "") -> tuple[Any, list[str]]:
    """Return (conformed_value, dropped_paths).

    Drops object keys not in schema.properties when additionalProperties is false.
    Resolves local $ref against root_schema (defaults to schema).
    Recurses into object properties and array items. Never logs values.
    """
    if root_schema is None:
        root_schema = schema if isinstance(schema, dict) else {}
    if not isinstance(schema, dict):
        return value, []
    schema = _resolve_ref(schema, root_schema)
    dropped: list[str] = []

    if isinstance(schema.get("allOf"), list):
        for part in schema["allOf"]:
            part = _resolve_ref(part, root_schema)
            if not isinstance(part, dict):
                continue
            for key in ("properties", "required", "additionalProperties", "patternProperties", "type"):
                if key in part and key not in schema:
                    schema = {**schema, key: part[key]}

    # anyOf: pick first branch that matches after conformance attempt by validating type-ish;

    # we prefer to conform using a branch whose type matches.
    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        # choose branch based on value type / null
        branches = schema["anyOf"]
        chosen = None
        for br in branches:
            brs = _resolve_ref(br, root_schema)
            if not isinstance(brs, dict):
                continue
            t = brs.get("type")
            if value is None and t == "null":
                chosen = brs; break
            if isinstance(value, bool) and t == "boolean":
                chosen = brs; break
            if isinstance(value, (int, float)) and not isinstance(value, bool) and t in ("number", "integer"):
                chosen = brs; break
            if isinstance(value, str) and t == "string":
                chosen = brs; break
            if isinstance(value, list) and t == "array":
                chosen = brs; break
            if isinstance(value, dict) and t == "object":
                chosen = brs; break
        if chosen is None:
            # fall back: try each and take the one that drops least / returns same kind
            best = (value, [])
            for br in branches:
                v2, d2 = conform_to_schema(value, br, root_schema, path)
                if isinstance(v2, type(value)) or (value is None and v2 is None):
                    best = (v2, d2)
                    if not d2:
                        break
            return best
        return conform_to_schema(value, chosen, root_schema, path)

    t = schema.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), t[0] if t else None)
    if isinstance(value, dict) and (t == "object" or (t is None and "properties" in schema)):
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}

        additional = schema.get("additionalProperties", True)
        pattern_props = schema.get("patternProperties") if isinstance(schema.get("patternProperties"), dict) else {}
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_path = f"{path}.{k}" if path else str(k)
            if k in props:
                cv, d = conform_to_schema(v, props[k], root_schema, key_path)
                out[k] = cv
                dropped.extend(d)
                continue
            # patternProperties
            matched = False
            for pat, pschema in pattern_props.items():
                try:
                    if re.fullmatch(pat, k):
                        cv, d = conform_to_schema(v, pschema, root_schema, key_path)
                        out[k] = cv
                        dropped.extend(d)
                        matched = True
                        break
                except re.error:
                    continue
            if matched:
                continue
            if additional is False:
                dropped.append(key_path)
                continue
            # additionalProperties may be schema
            if isinstance(additional, dict):
                cv, d = conform_to_schema(v, additional, root_schema, key_path)
                out[k] = cv
                dropped.extend(d)
            else:
                out[k] = v
        return out, dropped

    if isinstance(value, list) and (t == "array" or (t is None and "items" in schema)):
        items_schema = schema.get("items")
        if isinstance(items_schema, dict):
            out_list = []
            for i, item in enumerate(value):
                cv, d = conform_to_schema(item, items_schema, root_schema, f"{path}[{i}]" if path else f"[{i}]")
                out_list.append(cv)
                dropped.extend(d)
            return out_list, dropped
        if isinstance(items_schema, list):
            out_list = []
            for i, item in enumerate(value):
                item_schema = items_schema[i] if i < len(items_schema) else (schema.get("additionalItems") or {})
                cv, d = conform_to_schema(item, item_schema, root_schema, f"{path}[{i}]" if path else f"[{i}]")
                out_list.append(cv)
                dropped.extend(d)
            return out_list, dropped
        return value, dropped


    # scalar / unknown: leave as-is
    return value, dropped


def conform_args_to_tool_schema(tool: str, args: Any, tool_schema: Any) -> tuple[Any, list[str]]:
    """Conform tool arguments to the tool's JSON schema (top-level object)."""
    if not isinstance(tool_schema, dict) or not isinstance(args, dict):
        return args, []
    # tool schema from tools/list is the input schema itself
    return conform_to_schema(args, tool_schema, tool_schema, "")
