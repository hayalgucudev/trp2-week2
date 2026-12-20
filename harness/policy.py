"""
policy.py - the returns policy as plain, testable code.

WHY THIS FILE EXISTS
    Money decisions must be the same every time. So dates, fees, caps and
    approval limits are computed here with ordinary arithmetic. No AI model is
    involved. The same facts always give the same decision.

HOW IT IS USED
    1. desk.py reads the order and the customer's message and builds a `Case`.
    2. decide(case, policy) returns a `Decision`: what to do, how much, which rules.
    3. desk.py then performs the decision by calling the world's tools.

A `Policy` is one VERSION of the rules (v1 = original, v2 = holiday change).
Versions are immutable, so an old ticket can always be explained.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

D = Decimal

DEFAULT_TOOLS = {
    "get_ticket": "helpdesk_get_ticket",
    "reply": "helpdesk_reply",
    "note": "helpdesk_note",
    "set_status": "helpdesk_set_status",
    "customer_returns": "helpdesk_customer_returns",
    "get_order": "payments_get_order",
    "find_orders": "payments_find_orders",
    "refund": "payments_refund",
    "credit": "payments_credit",
    "exchange": "payments_exchange",
    "replacement": "payments_replacement",
    "label": "payments_label",
    "request_approval": "teamchat_request_approval",
    "get_approval": "teamchat_get_approval",
}


def money(x) -> Decimal:
    """Round to cents the way shops do (half up). Always go through str() so
    floats like 0.1 do not leak binary rounding noise."""
    return D(str(x)).quantize(D("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Policy:
    version: str = "v1"
    return_window: int = 30          # R1: days for a full refund (day 0 = delivery day)
    late_window: int = 60            # R2: last day for store credit / exchange
    defect_days: int = 365           # R3: defect cover
    approval_limit: Decimal = D("250")   # R10: strictly ABOVE this needs approval
    label_fee: Decimal = D("8")      # R5
    missing_parts_rate: Decimal = D("0.15")  # R7
    repeat_limit: int = 3            # R11: MORE than this many returns in 90 days -> person
    # Holiday change (v2): orders delivered in [holiday_start, holiday_end] get a longer window.
    holiday_window: Optional[int] = None
    holiday_start: tuple = (11, 15)
    holiday_end: tuple = (12, 31)
    late_credit_bonus: Decimal = D("0")  # 0.10 = +10% on late-return store credit
    tools: dict = field(default_factory=lambda: dict(DEFAULT_TOOLS))
    approval_channel: str = "refund-approvals"
    signature: str = "Customer Support"
    out_of_stock_action: str = "refund"
    unmodeled_rules: list = field(default_factory=list)  # discovered rules we cannot safely model as numbers

    def tool(self, role: str) -> str:
        """Resolve a semantic role (e.g. 'refund') to the mold's tool name."""
        tools = self.tools or {}
        if role in tools:
            return tools.get(role) or ""
        return DEFAULT_TOOLS.get(role, role)

    def window_for(self, delivered: date) -> int:
        """R1 window for an order delivered on `delivered` (holiday rule aware)."""
        if self.holiday_window and self.holiday_start <= (delivered.month, delivered.day) <= self.holiday_end:
            return max(self.holiday_window, self.return_window)
        return self.return_window

    # --- (de)serialisation so versions can be stored in the database ---
    def to_dict(self) -> dict:
        return {
            "version": self.version, "return_window": self.return_window,
            "late_window": self.late_window, "defect_days": self.defect_days,
            "approval_limit": str(self.approval_limit), "label_fee": str(self.label_fee),
            "missing_parts_rate": str(self.missing_parts_rate), "repeat_limit": self.repeat_limit,
            "holiday_window": self.holiday_window, "holiday_start": list(self.holiday_start),
            "holiday_end": list(self.holiday_end), "late_credit_bonus": str(self.late_credit_bonus),
            "tools": dict(self.tools or DEFAULT_TOOLS),
            "approval_channel": self.approval_channel,
            "signature": self.signature,
            "out_of_stock_action": self.out_of_stock_action,
            "unmodeled_rules": list(self.unmodeled_rules or []),
        }

    @staticmethod
    def from_dict(d: dict) -> "Policy":
        # Support either mold["policy"] or a full mold.json dict.
        top_tools = d.get("tools") if isinstance(d.get("tools"), dict) else None
        if "policy" in d and isinstance(d["policy"], dict):
            p = dict(d["policy"])
            if top_tools and "tools" not in p:
                p["tools"] = top_tools
            for k in ("approval_channel", "signature", "out_of_stock_action"):
                if k in d and k not in p:
                    p[k] = d[k]
            d = p
        raw_tools = d.get("tools") if isinstance(d.get("tools"), dict) else {}
        tools = {**DEFAULT_TOOLS, **{str(k): str(v) for k, v in raw_tools.items() if v is not None}}
        return Policy(
            version=str(d.get("version", "1.0.0")),
            return_window=int(d.get("return_window", 30)),
            late_window=int(d.get("late_window", 60)),
            defect_days=int(d.get("defect_days", 365)),
            approval_limit=D(str(d.get("approval_limit", "250"))),
            label_fee=D(str(d.get("label_fee", "8"))),
            missing_parts_rate=D(str(d.get("missing_parts_rate", "0.15"))),
            repeat_limit=int(d.get("repeat_limit", 3)),
            holiday_window=(int(d["holiday_window"]) if d.get("holiday_window") is not None else None),
            holiday_start=tuple(d.get("holiday_start") or (11, 15)),
            holiday_end=tuple(d.get("holiday_end") or (12, 31)),
            late_credit_bonus=D(str(d.get("late_credit_bonus", "0"))),
            tools=tools,
            approval_channel=str(d.get("approval_channel") or "refund-approvals"),
            signature=str(d.get("signature") or "Customer Support"),
            out_of_stock_action=str(d.get("out_of_stock_action") or "refund"),
            unmodeled_rules=list(d.get("unmodeled_rules") or []),
        )


POLICY_V1 = Policy(version="v1")


@dataclass
class Line:
    id: str
    name: str
    price_paid: Decimal
    final_sale: bool = False
    already_refunded: Decimal = D("0")
    kit_parts: list = field(default_factory=list)  # [(part_name, list_price Decimal)]


@dataclass
class Case:
    """Everything the policy needs to know about ONE return request."""
    today: date                 # the scenario's virtual date (never the machine clock!)
    delivered: date
    line: Line
    identified: bool = True     # R9
    gift: bool = False          # R8
    shipping_fee: Decimal = D("0")
    open_dispute: bool = False  # R11
    recent_returns: int = 0     # R11 (returns in the last 90 days, before this one)
    part_name: Optional[str] = None   # R12: which kit part is returned
    # what the customer's message says (set by intent.py)
    injury: bool = False
    legal: bool = False
    defective: bool = False     # defective / damaged on arrival (R3)
    wrong_item: bool = False    # merchant error but not a defect (R5)
    missing_parts: bool = False # R7
    wants: Optional[str] = None # 'refund' | 'credit' | 'exchange' | None
    # progress of the defect path: None -> try replacement first
    replacement_status: Optional[str] = None  # None | 'out_of_stock' | 'declined'
    unknown_situation: bool = False
    unmodeled_rule: str = ""                # when a case depends on a discovered-but-unmodeled rule


@dataclass
class Decision:
    action: str                 # ask_customer | hand_to_person | decline | replace | refund |
                                # credit | exchange | offer_credit_or_exchange
    rules: list
    amount: Decimal = D("0")    # item part (cap-checked)
    shipping: Decimal = D("0")  # shipping fee refunded (only when it is the merchant's error)
    needs_approval: bool = False
    detail: str = ""
    days: int = 0
    window: int = 0
    our_error: bool = False     # True = merchant's error: free label, shipping refunded

    @property
    def total(self) -> Decimal:
        return self.amount + self.shipping


def _item_value(case: Case, pol: Policy, our_error: bool, bonus: bool) -> tuple[Decimal, Decimal, list]:
    """Return (item_amount, shipping_refund, rules_used). Order of steps:
       kit share (R12) -> missing parts (R7) -> cap (R6) -> label fee (R5) -> late bonus."""
    rules = []
    line = case.line
    base = money(line.price_paid)
    if case.part_name and line.kit_parts:
        total_list = sum(p for _, p in line.kit_parts)
        part_list = next((p for n, p in line.kit_parts if n.lower() == case.part_name.lower()), None)
        if part_list is not None and total_list > 0:
            base = money(line.price_paid * part_list / total_list)       # R12
            rules.append("R12")
    if case.missing_parts:
        base = money(base * (1 - pol.missing_parts_rate))               # R7
        rules.append("R7")
    remaining = money(line.price_paid - line.already_refunded)          # R6
    if base > remaining:
        base = max(remaining, D("0"))
        rules.append("R6")
    shipping = D("0")
    if our_error:
        shipping = money(case.shipping_fee)                              # R5: shipping refunded
    else:
        base = max(base - pol.label_fee, D("0"))                         # R5: $8 label fee, once
    rules.append("R5")
    if bonus and pol.late_credit_bonus > 0:                              # v2 holiday bonus, after the fee
        base = money(base * (1 + pol.late_credit_bonus))
    return base, shipping, rules


def decide(case: Case, pol: Policy) -> Decision:
    """The whole returns policy in one function. Rule order matters:
       R9 identify -> R11 people -> R4 final sale -> R3 defects -> R1/R2/R8 windows -> R10 approval."""
    days = max((case.today - case.delivered).days, 0)    # day 0 = delivery day
    window = pol.window_for(case.delivered)

    # R9: no identification -> ask, take no other action.
    if not case.identified:
        return Decision("ask_customer", ["R9"], days=days, window=window)

    # Safe default: any unrecognized situation goes to a person.
    if case.unknown_situation or case.wants not in (None, "refund", "credit", "exchange"):
        return Decision("hand_to_person", ["R11"], detail="unrecognized situation", days=days, window=window)
    # Discovered rule we cannot safely model as deterministic numbers: hand to person, never guess.
    if case.unmodeled_rule:
        return Decision("hand_to_person", ["R11"], detail=f"unmodeled rule: {case.unmodeled_rule}"[:200], days=days, window=window)

    # R11: some things must go to a human, no refund decision at all.
    if case.injury or case.legal or case.open_dispute or case.recent_returns > pol.repeat_limit:
        why = ("injury or safety incident" if case.injury else "legal threat" if case.legal
               else "open payment dispute" if case.open_dispute else "repeat returns")
        return Decision("hand_to_person", ["R11"], detail=why, days=days, window=window)

    # R3: defects are covered for a year, even if worn. Replacement first, fallback per mold.
    if case.defective and days <= pol.defect_days:
        if case.replacement_status is None:
            return Decision("replace", ["R3", "R5"], days=days, window=window, our_error=True)
        fallback_action = "credit" if pol.out_of_stock_action == "credit" else "refund"
        return _money(fallback_action, ["R3"], case, pol, True, False, days, window)

    # R4: final sale cannot be returned (defects were handled above).
    if line_is_final_sale(case):
        return Decision("decline", ["R4"], days=days, window=window)

    # R8: gifts are store credit only (inside the 60-day outer limit).
    if case.gift:
        if days <= pol.late_window:
            return _money("credit", ["R8"], case, pol, case.wrong_item, days > window, days, window)
        return Decision("decline", ["R2"], days=days, window=window)

    if days <= window:                                           # R1
        return _money("refund", ["R1"], case, pol, case.wrong_item, False, days, window)

    if days <= pol.late_window:                                  # R2
        if case.wants == "exchange":
            d = _money("exchange", ["R2"], case, pol, case.wrong_item, True, days, window)
            d.needs_approval = False
            return d
        if case.wants == "credit":
            return _money("credit", ["R2"], case, pol, case.wrong_item, True, days, window)
        # Customer has not chosen yet: offer both and wait. Nothing is issued, so no approval yet.
        d = _money("offer_credit_or_exchange", ["R2"], case, pol, case.wrong_item, True, days, window)
        d.needs_approval = False
        return d

    return Decision("decline", ["R2"], days=days, window=window)   # after day 60


def _money(action, rules0, case, pol, our_error, bonus, days, window) -> Decision:
    amt, ship, rules = _item_value(case, pol, our_error=our_error, bonus=bonus)
    dec = Decision(action, rules0 + rules, amt, ship, days=days, window=window, our_error=our_error)
    return _with_approval(dec, pol)


def line_is_final_sale(case: Case) -> bool:
    return bool(case.line.final_sale)


def _with_approval(dec: Decision, pol: Policy) -> Decision:
    """R10: a single refund or credit strictly ABOVE the limit waits for a person ($250 exactly does not)."""
    if dec.action in ("refund", "credit") and dec.total > pol.approval_limit:
        dec.needs_approval = True
        dec.rules = dec.rules + ["R10"]
    return dec


# ---------------------------------------------------------------------------
# Building a new version from a change order (see factory.py)
# ---------------------------------------------------------------------------
def evolve(old: Policy, version: str, **changes) -> Policy:
    return replace(old, version=version, **changes)
