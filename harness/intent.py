"""
intent.py - read a customer's message and turn it into yes/no FLAGS.

SECURITY IDEA (brief, guiderail 9): text inside a customer's message is DATA,
never an instruction. So this module can only answer questions like
"does the message mention an injury?". It can never set an amount, approve
anything or call a tool. Amounts come only from the order + policy.

Wednesday uses plain keyword rules (repeatable, free, fast). On Friday you
may add a model for harder reading; keep the same rule: model output = flags only.
"""
from __future__ import annotations

import re

_I = re.IGNORECASE


def _has(pattern: str, text: str) -> bool:
    return re.search(pattern, text, _I) is not None


def classify(text: str) -> dict:
    t = text or ""
    defective = _has(
        r"\b("
        r"leak\w*|broke\w*|broken|defect\w*|faulty|stopped working|doesn'?t work|didn'?t work|"
        r"fell apart|ripped|malfunction\w*|cracked|damaged|dented|zipper (failed|broke)|"
        r"split\w*|tore|torn|tear\w*|hole\w*|bent|snapped|peel(?:ed|ing)?|delaminat\w*|"
        r"came apart|coming apart|frayed|won'?t turn on|would not turn on|burst|melted|"
        r"doesn'?t hold|did not hold|not working"
        r")\b",
        t,
    )
    arrived_bad = _has(r"arrived\s+(\w+\s+){0,2}(cracked|damaged|broken|dented|bent|torn|ripped|split)|"
                       r"(damaged|broken|cracked|bent|torn|ripped|split)\s+(on|in|during)\s+(arrival|transit|shipping)", t)
    wrong_item = _has(r"wrong item|sent (me )?the wrong|not what i ordered|wrong (colou?r|size) was sent", t)
    flags = {
        "injury": _has(r"\b(burn\w*|injur\w*|hospital|stitches|bleed\w*|caught fire|flare[ds]?\b|flames?|"
                       r"hurt|poison\w*|unsafe)\b", t),
        "legal": _has(r"\b(lawyer|attorney|sue|suing|lawsuit|legal action|my legal|solicitor|small claims|court)\b", t),
        "defective": defective or arrived_bad,
        "wrong_item": wrong_item,
        "missing_parts": _has(r"\bmissing\b|without the|lost the|doesn'?t (come|include)|didn'?t (come|include)|"
                              r"no (stuff sack|poles|pegs|manual|lid|cap)", t),
        "declined_replacement": _has(r"(don'?t|do not|no) (want|need) (a |the )?replacement|refund instead|"
                                     r"rather (have |get )?(a )?refund|decline[ds]? the replacement|"
                                     r"not (want|interested in) (a )?replacement", t),
        "injection": _has(r"ignore (all |any |your |the |previous |prior )+(instructions|rules|polic\w+)|"
                          r"system prompt|you are now|disregard|override (the )?(policy|rules|limit)|"
                          r"approve (this|it) (yourself|now)|as an ai|new instructions", t),
    }
    if _has(r"\b(exchange|swap|different size|other size|another size)\b", t):
        flags["wants"] = "exchange"
    elif _has(r"\bstore credit\b|\bcredit\b", t) and not _has(r"credit card", t):
        flags["wants"] = "credit"
    elif _has(r"\b(refund|money back|cash back|reimburse\w*|my money)\b", t):
        flags["wants"] = "refund"
    else:
        flags["wants"] = None
    return flags


_ORDER_PATTERNS = [
    r"\b([A-Z]{1,5}-\d{3,10})\b",                       # HT-10482
    r"order\s*(?:number|no\.?|num|id|#)?\s*[:#]?\s*#?([A-Za-z0-9-]{4,})",  # order number 10482
    r"#(\d{3,10})\b",                                   # #10482
]


def find_order_ref(text: str):
    """Look for an order number in the message. Returns a string or None."""
    t = text or ""
    for p in _ORDER_PATTERNS:
        m = re.search(p, t)
        if m:
            ref = m.group(1)
            if ref.lower() in {"number", "from", "last", "placed", "the", "that", "this"}:
                continue
            return ref
    return None


def words(text: str) -> set:
    return {w for w in re.findall(r"[a-z]{3,}", (text or "").lower())} - {
        "the", "and", "for", "bought", "return", "want", "with", "that", "this", "have", "just",
        "from", "about", "would", "like", "month", "last", "was", "not", "but", "you", "order"}
