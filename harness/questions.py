"""Narrow, single-topic discovery questions keyed by role.

Each question asks about exactly ONE topic. The factory asks them in order,
one at a time, capped per person and overall, and keeps every answer as evidence.
"""
from __future__ import annotations

# Role keys match factory.role_key(): ops, finance, support, it, care, kitchen, accounts, account_manager.
# Keep questions short, specific, and single-topic. No broad "list every..." prompts.

BANK: dict[str, list[str]] = {
    "ops": [
        "What is the single success measure for this refund desk in the first month?",
        "What weekly ticket volume should this refund desk expect?",
        "Must a ticket involving a customer injury always go to a person? Answer yes or no.",
        "Must a ticket involving a legal threat always go to a person? Answer yes or no.",
        "Must a ticket with an open payment dispute always go to a person? Answer yes or no.",
        "For repeat returns, how many returns in the lookback period should force handoff to a person? Give a number.",
        "For repeat returns, what is the lookback period in days? Give a number.",
        "What counts as a safety incident that must go to a person? Give one sentence.",
        "Should cases with unclear or unrecognized policy situations go to a person? Answer yes or no.",
        "Are there any other ticket types that must always go to a person? If none, answer none.",
    ],
    "finance": [
        "What is the exact approval limit in dollars for a refund or credit? Give a dollar amount.",
        "If a refund amount is exactly at the approval limit, is approval required? Answer yes or no.",
        "What is the exact approval channel name for refund approvals? Give the channel name only.",
        "For a normal customer-fault return, is there a return label fee? Give the dollar amount or 0.",
        "When should the return label fee be waived? Give one sentence.",
        "When the company is at fault, should original shipping be refunded? Answer yes or no.",
        "Should sales tax be refunded on approved refunds? Answer yes or no.",
        "Is there a refund cap or maximum refund amount? Give a dollar amount or say no cap.",
        "Where should refund money be paid back: original payment method or store credit? Give one answer.",
        "When should store credit be offered instead of a refund? Give one sentence.",
        "What deduction percentage applies for missing parts? Give a percent number.",
        "For late returns after the refund window, is a credit bonus percentage offered? Give a percent number or 0.",
    ],
    "support": [
        "How many days is the normal return window for a full refund? Give a number.",
        "When counting return days, is delivery day counted as day 0? Answer yes or no.",
        "Is a return on the last day of the return window still inside the window? Answer yes or no.",
        "After the normal return window ends, is store credit allowed? Answer yes or no.",
        "Until what day after delivery can late returns get credit or exchange? Give a number.",
        "For defective items, should we offer replacement first? Answer yes or no.",
        "Are final-sale items returnable when not defective? Answer yes or no.",
        "For gift returns, should the refund go as store credit? Answer yes or no.",
        "If parts are missing from a return, what deduction percentage should apply? Give a percent number.",
        "For a kit or bundle, how should a partial return refund be calculated? Give one sentence.",
        "What information is required to identify a customer before taking action? Give one sentence.",
        "What should the reply signature be? Give the signature text.",
        "What must a customer-facing reply mention? Give one sentence.",
        "What tone should support replies use? Give one sentence.",
    ],
    "it": [
        "Is this environment test mode only? Answer yes or no.",
        "Which money actions require idempotency keys? List the action names.",
        "If a service returns HTTP 503, should the client retry? Answer yes or no.",
        "What are the allowed ticket status values? List them.",
        "What is the approval channel name format: with # or without #? Answer with or without.",
        "How should duplicate approval events be handled? Give one sentence.",
        "Are there scheduled or non-ticket jobs this system must handle? Answer yes or no.",
        "Should duplicate webhook/request events be ignored after first successful handling? Answer yes or no.",
    ],
    "care": [
        "Which routine ticket types may be closed without handing to a person?",
        "Must tickets mentioning an allergen or food safety issue always go to a person?",
        "Must tickets mentioning a legal threat always go to a person?",
        "How many repeat complaints in a lookback period require handing a ticket to a person?",
        "How should a customer be notified of the outcome when a ticket is resolved?",
        "What name should customer replies be signed with?",
    ],
    "kitchen": [
        "What is the packing cutoff day and time in Irish time for skipping or pausing a box?",
        "What is the packing cutoff day and time in Irish time for cancelling a subscription?",
        "What is the packing cutoff day and time in Irish time for an address change or meal swap?",
        "What should happen when a skip, pause, cancel, address change, or swap arrives after cutoff?",
        "How do customer allergens restrict which meals are eligible for a meal swap?",
        "What fields must the Monday morning packing report include?",
        "Who should receive the Monday morning packing report and in which channel?",
    ],
    "accounts": [
        "What is the dollar or euro approval limit above which a refund requires human approval?",
        "For a missing or spoiled item, should the customer receive a refund or store credit?",
        "Within how many days of delivery must a missing or spoiled item be reported?",
        "Is a customer photo required before issuing a refund or credit for a spoiled item?",
        "How should billing or refund requests on small-office invoices be handled?",
        "Which channel name should refund approval requests be sent to?",
    ],
    "account_manager": [
        "How do invoicing rules differ for small-office customers compared with household boxes?",
        "What advance notice period applies to changes or skips for small-office customers?",
        "What minimum order or box quantities apply to small-office accounts?",
        "Who has authority to decide cancellations for small-office customer accounts?",
        "What should the desk do when a small-office customer opens an invoice dispute?",
    ],
}


def questions_for_role(role: str) -> list[str]:
    return list(BANK.get(role, []))
