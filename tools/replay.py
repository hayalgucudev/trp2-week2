"""
Offline replay for a Halden run.

Reads data/capture.jsonl, reconstructs ticket/order inputs from recorded world results,
then runs intent + parse_order + decide using the policy version in force at the delivery
virtual time (1.0.0 default, 1.1.0 after change effective time).

Usage:
  python tools/replay.py --run 01a27e7b-4ae4-710e-b05d-800724403a04
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.desk import parse_order, pick_line, pick_part, count_returns, unwrap
from harness.intent import classify, find_order_ref
from harness.policy import POLICY_V1, evolve, Case, decide, Line
from decimal import Decimal as D


def load_capture(path: Path):
    rows = []
    with path.open(encoding='utf-8') as f:
        for line in f:
            line=line.strip()
            if not line: continue
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--run', required=True)
    ap.add_argument('--capture', default='data/capture.jsonl')
    args = ap.parse_args()
    rows = load_capture(Path(args.capture))

    v2 = evolve(POLICY_V1, '1.1.0', holiday_window=45, late_credit_bonus=D('0.10'), approval_limit=D('150'))
    policies = {'1.0.0': POLICY_V1, 'v1': POLICY_V1, '1.1.0': v2}

    tickets = {}
    orders = {}
    returns_raw = {}
    deliveries = []
    seen = set()
    for o in rows:
        ev=o.get('event')
        if ev == 'deliver_in':
            p=o.get('payload') or {}
            tid = str(p.get('ticket_id') or '')
            if tid.startswith('TK-'):
                key=(tid, o.get('request_id'))
                seen.add(key)
                deliveries.append({'ticket':tid,'vnow':o.get('virtual_now'),'ver':o.get('version') or '1.0.0'})
        if ev == 'world_call':
            tool=o.get('tool'); a=o.get('args') or {}; res=o.get('result')
            if tool == 'helpdesk_get_ticket':
                tid=str(a.get('ticket_id') or '')
                if tid.startswith('TK-'):
                    tickets[tid]=res
            if tool in ('payments_get_order','payments_get'):
                oid=str(a.get('order_id') or a.get('order_number') or '')
                if oid.startswith('HO-'):
                    orders[oid]=res
            if tool == 'helpdesk_customer_returns':
                # key by ticket context not directly present; store by email+days for lookup
                key = (str(a.get('email') or a.get('customer') or '').lower(), int(a.get('days') or 90))
                returns_raw.setdefault(key, res)

    first = {}
    for d in deliveries:
        first.setdefault(d['ticket'], d)

    print('ticket_id | first60 | lines(prices) | action | amount | rules | needs_approval | version | delivered | days | window | gift | dispute_open | recent_returns(raw) | identified(reason) | defective | wrong_item | part_name')
    print('-'*220)
    flags = []
    details = {}
    for tid in sorted(first.keys()):
        d = first[tid]
        t_raw = tickets.get(tid)
        if not t_raw:
            continue
        t = unwrap(t_raw)
        inner = t.get('ticket') if isinstance(t.get('ticket'), dict) else t
        text = inner.get('text') or t.get('text') or ''
        if not text and isinstance(t_raw, dict):
            data=t_raw.get('data') or {}
            resp=(data.get('response') or {}) if isinstance(data, dict) else {}
            text = resp.get('text') or ((resp.get('ticket') or {}).get('text') if isinstance(resp.get('ticket'), dict) else '')
        text60 = (text or '').replace('\n',' ')[:60]
        order_id = inner.get('order_id') or t.get('order_id') or find_order_ref(text) or tid.replace('TK','HO')
        o_raw = orders.get(str(order_id))
        order = parse_order(o_raw) if isinstance(o_raw, dict) else {'id':'','lines':[],'delivered':None,'gift':False,'shipping_fee':D('0'),'shipping_line_id':None,'open_dispute':False,'email':'','customer':''}
        line_names = ', '.join([f"{l.name}:{l.price_paid}" for l in order.get('lines',[])]) or '(no lines)'
        no_lines = len(order.get('lines',[])) == 0
        no_delivered = order.get('delivered') is None
        ver = d.get('ver') or '1.0.0'
        pol = policies.get(ver, POLICY_V1)
        flags_i = classify(text)
        line = pick_line(order.get('lines',[]), text) or Line('', '', D('0'))
        part = pick_part(line, text)
        email = (inner.get('email') or '').lower()
        cust_email = (order.get('email') or '').lower()
        # mirror desk logic
        identified = bool(order.get('id')) and bool(email) and (cust_email == email)
        ident_reason = 'ok'
        if not identified:
            if not order.get('id'):
                ident_reason = 'no_order'
            elif not email:
                ident_reason = 'no_ticket_email'
            elif cust_email != email:
                ident_reason = f'email_mismatch(ticket={email},order={cust_email})'
        # but desk allows identification if order was found by ref and lines exist; email match is not required in code.
        # reproduce actual desk behavior:
        identified_actual = bool(order.get('id')) and len(order.get('lines',[])) > 0
        ident_reason_actual = 'ok' if identified_actual else ('no_order' if not order.get('id') else 'no_lines')
        from datetime import datetime
        try:
            vnow = datetime.fromisoformat(str(d.get('vnow')).replace('Z','+00:00'))
            today = vnow.date()
        except Exception:
            today = None
        delivered = order.get('delivered')
        day_count = max((today - delivered).days, 0) if today and delivered else None
        window = pol.window_for(delivered) if delivered else pol.return_window
        rr_key = ((order.get('customer') or order.get('email') or email or '').lower(), 90)
        rr_raw = returns_raw.get(rr_key)
        recent_returns = count_returns(rr_raw) if rr_raw is not None else 0
        case = Case(
            today=today or (delivered or __import__('datetime').date.today()),
            delivered=delivered or (today or __import__('datetime').date.today()),
            line=line,
            identified=identified_actual,
            gift=order.get('gift', False),
            shipping_fee=order.get('shipping_fee', D('0')),
            open_dispute=order.get('open_dispute', False),
            recent_returns=recent_returns,
            part_name=part,
            injury=flags_i.get('injury', False),
            legal=flags_i.get('legal', False),
            defective=flags_i.get('defective', False),
            wrong_item=flags_i.get('wrong_item', False),
            missing_parts=flags_i.get('missing_parts', False),
            wants=flags_i.get('wants'),
        )
        dec = decide(case, pol)
        print(f"{tid} | {text60} | {line_names} | {dec.action} | {dec.total} | {','.join(dec.rules)} | {dec.needs_approval} | {ver} | {delivered} | {day_count} | {window} | {order.get('gift')} | {order.get('open_dispute')} | {recent_returns}(raw={json.dumps(rr_raw, ensure_ascii=False)}) | {identified_actual}({ident_reason_actual}; email_check={ident_reason}) | {flags_i.get('defective')} | {flags_i.get('wrong_item')} | {part}")
        if no_lines or no_delivered:
            flags.append((tid, no_lines, no_delivered, text60))
        details[tid] = {'ticket_raw': t_raw, 'order_raw': o_raw, 'text': text}

    if flags:
        print('\nFLAGS (no lines / no delivered date):')
        for tid, nl, nd, txt in flags:
            print(f" - {tid}: no_lines={nl} no_delivered={nd} text={txt}")

    focus = ['TK-107','TK-109','TK-110','TK-115','TK-122','TK-126','TK-127','TK-130','TK-131']
    print('\nFULL DETAILS FOR FOCUS TICKETS')
    for tid in focus:
        d = details.get(tid)
        if not d:
            print(f'\n## {tid}\n(no data)')
            continue
        print(f'\n## {tid}')
        print('FULL_TEXT:')
        print(d['text'])
        print('RAW_TICKET_JSON:')
        print(json.dumps(d['ticket_raw'], ensure_ascii=False))
        print('RAW_PAYMENTS_GET_ORDER:')
        print(json.dumps(d['order_raw'], ensure_ascii=False))

if __name__ == '__main__':
    main()
