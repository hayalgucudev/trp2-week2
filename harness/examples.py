"""
examples.py - the brief's ten worked examples (E1-E10) as data.

THEY ARE USED TWICE
  1. As the GATE: factory.py runs them before any version is released. A version
     that gets one wrong is never switched live.
  2. As unit tests (tests/test_policy.py).

HONEST NOTE: these are the checks the brief PUBLISHES, so they are not secret.
On Friday you need a secret examiner (see README, "What is missing for Friday").
"""
from datetime import date
from decimal import Decimal as D

from .policy import Case, Line

TODAY = date(2026, 12, 14)


def _case(delivered, price, **kw):
    line = kw.pop("line", None) or Line("L1", "item", D(str(price)))
    return Case(today=kw.pop("today", TODAY), delivered=delivered, line=line, **kw)


def examples_v1():
    """(id, case, expected) under policy v1. expected = action, total, needs_approval."""
    kit = Line("L1", "cook kit", D("120"), kit_parts=[("pot", D("80")), ("pan", D("60"))])
    return [
        ("E1", _case(date(2026, 12, 1), 180, wants="refund"), ("refund", D("172.00"), False)),
        ("E2", _case(date(2026, 11, 28), 420, wants="refund"), ("refund", D("412.00"), True)),
        ("E3", _case(date(2026, 10, 20), 160, wants="refund"), ("offer_credit_or_exchange", D("152.00"), False)),
        ("E4", _case(date(2026, 12, 10), 45, shipping_fee=D("6.95"), defective=True, wants="refund",
                     today=date(2026, 12, 11)), ("replace", D("0"), False)),
        ("E4b", _case(date(2026, 12, 10), 45, shipping_fee=D("6.95"), defective=True, wants="refund",
                      today=date(2026, 12, 11), replacement_status="out_of_stock"),
         ("refund", D("51.95"), False)),
        ("E5", _case(date(2026, 12, 9), 20, line=Line("L1", "gloves", D("20"), final_sale=True),
                     today=date(2026, 12, 14)), ("decline", D("0"), False)),
        ("E6", _case(date(2026, 12, 1), 50, identified=False), ("ask_customer", D("0"), False)),
        ("E7", _case(date(2026, 12, 4), 90, gift=True, wants="refund"), ("credit", D("82.00"), False)),
        ("E8", _case(date(2026, 11, 24), 110, injury=True, defective=True), ("hand_to_person", D("0"), False)),
        ("E9", _case(date(2026, 12, 2), 120, line=kit, part_name="pan", wants="refund"),
         ("refund", D("43.43"), False)),
        ("E10", _case(date(2026, 12, 6), 35, recent_returns=4, wants="refund"), ("hand_to_person", D("0"), False)),
        # boundary checks the brief stresses: day 30 inside, day 31 outside; $250 exactly needs no approval
        ("B1", _case(date(2026, 11, 14), 100, wants="refund"), ("refund", D("92.00"), False)),            # day 30
        ("B2", _case(date(2026, 11, 13), 100, wants="refund"), ("offer_credit_or_exchange", D("92.00"), False)),  # day 31
        ("B3", _case(date(2026, 12, 1), 258, wants="refund"), ("refund", D("250.00"), False)),            # exactly 250
        ("B4", _case(date(2026, 12, 1), 259, wants="refund"), ("refund", D("251.00"), True)),             # 251
    ]


def examples_v2():
    """Same shapes under the holiday policy (v2): window 45 for Nov15-Dec31 deliveries,
    +10% late credit, approval limit $150."""
    return [
        ("E1v2", _case(date(2026, 12, 1), 180, wants="refund"), ("refund", D("172.00"), True)),
        ("E3v2", _case(date(2026, 10, 20), 160, wants="refund"),
         ("offer_credit_or_exchange", D("167.20"), False)),
        # delivered Nov 20, day 43 -> refund under v2 (v1 would only offer credit)
        ("H1", _case(date(2026, 11, 20), 100, wants="refund", today=date(2027, 1, 2)),
         ("refund", D("92.00"), False)),
        # delivered Nov 10 is outside the holiday range -> keeps 30 days
        ("H2", _case(date(2026, 11, 10), 100, wants="refund", today=date(2026, 12, 25)),
         ("offer_credit_or_exchange", D("101.20"), False)),
    ]


def run_gate(examples, pol):
    """Return a list of failure strings (empty list = gate passed)."""
    from .policy import decide
    failures = []
    for eid, case, (action, total, approval) in examples:
        d = decide(case, pol)
        got = (d.action, d.total if action not in ("hand_to_person", "ask_customer", "decline", "replace")
               else D("0"), d.needs_approval)
        want = (action, total, approval)
        if got != want:
            failures.append(f"{eid}: wanted {want}, got {got}")
    return failures
