# Halden harness (TRP2 Week 2 interim)

A small **delivery harness**: a web server ("front door") that implements Factory contract v1,
asks the client's people questions, stands up a refund desk, checks it with a gate, serves live
tickets, handles approvals, and ships a change order while traffic continues.

Behind the front door, this week, is a **deterministic policy engine** (plain code, no AI model).
That is allowed on Wednesday ("what sits behind the front door is your choice") and it is the safest
way to get repeatable money decisions. Credit: ideas from the Week 2 brief (idempotency keys, blue-green
switch, holdout checks), Schluntz and Zhang 2024 (workflows for well-defined tasks). The code is mine
to explain; every file has a plain-English header.

## Run it (Windows PowerShell)

```powershell
cd halden-harness
git init; git add .; git commit -m "Halden harness"; git branch -M main
git remote add origin https://github.com/hayalgucudev/trp2-week2.git; git push -u origin main
$sha = git rev-parse HEAD
docker build -t halden-harness .
docker run -d --name halden -p 8080:8080 -e GIT_COMMIT=$sha -e REPO_URL=https://github.com/hayalgucudev/trp2-week2 -e PUBLIC_URL=https://YOUR-TUNNEL-ADDRESS -v "${PWD}/data:/app/data" halden-harness
curl http://localhost:8080/health
```

`PUBLIC_URL` is your tunnel address (below). It becomes the `webhook_url` in the release record so the world can
send approval decisions. Even without it, approvals are still picked up by polling `teamchat_get_approval`.
No Docker? `python -m harness` works too (Python 3.10+).

## Get a public https address (HTTPS transport)

Sim Hours needs a public https hostname on port 443 or 8443 (hostname only, no path):

```powershell
cloudflared tunnel --url http://localhost:8080      # prints https://something.trycloudflare.com  (port 443)
```

Keep that window open. If you restart the tunnel the address changes: update it in Sim Hours and restart the
container with the new `PUBLIC_URL`. (The Relay transport is **not** implemented in this version.)

## Register and pass the checks

1. Sim Hours -> Practice -> My agents -> Endpoints -> New endpoint. Name anything, Transport **HTTPS**, Endpoint URL =
   the tunnel address **without a path**, contract `factory@1.0.0`.
2. Copy the **signing secret** (starts with `whsec_`, shown once). Save it in `data/secret.txt`:
   `Set-Content -NoNewline -Path data\secret.txt -Value "whsec_..."` (read on every call, no restart needed).
   Before it exists only `describe` answers, which is what lets the first health check pass.
3. `python tools/selfcheck.py https://your-address whsec_...` -> signed 200, tampered 401, unsigned 401.
4. Press **Check health**, then **Check contract** (11 rules).
5. Start the **factory-contract-check** run until it ends clean.
6. Start **halden-trail** (you get 3 runs). Read the per-axis debrief, fix, repeat, mark your best run.

## If a run goes wrong: the capture log

`data/capture.jsonl` records every call in (deliveries, orders) and every call out (to the help desk,
payments, team chat), with secrets removed. The brief does not list exact field names for tickets and
orders, so the code reads several likely names and adapts argument names from the world's own tool list.
If a field was guessed wrong, the log shows the real one. Send me the relevant lines and it is a
five-minute fix.

## Files

| File | Job |
|---|---|
| `harness/server.py` | Front door: signature check, MCP + plain JSON, the four tools |
| `harness/factory.py` | Orders: discovery -> mold -> build -> **gate** -> deploy -> go live; change orders |
| `harness/desk.py` | One delivery: read ticket and order, decide, act, reply, ask approval, finish approval |
| `harness/policy.py` | The returns policy as pure code (v1 and holiday v2) |
| `harness/intent.py` | Message -> yes/no flags only. Cannot set amounts. Text is data, not orders |
| `harness/world.py` | Client for the world's services: retries 503, adapts argument names, logs |
| `harness/store.py` | SQLite memory: duplicates, actions done, approvals pending, ledger |
| `harness/examples.py` | The brief's E1-E10 plus boundary cases, used as the gate and tests |
| `tests/` | Unit tests, a fake world, and a full simulated shift |

Run all tests: `python -m unittest discover -s tests -v`

## How one delivery travels (for the interview)

1. Sim Hours calls `deliver`; `server.py` verifies the Standard Webhooks signature and its freshness (a repeated `webhook-id` gets the first result back).
2. `desk.deliver` looks up `product:request_id`. Seen before? Return the stored first answer. Nothing changes.
3. It picks the policy version in force at the ticket's **virtual_now** (v1, or v2 after the change).
4. It reads the ticket and order from the world, `intent.py` makes flags, `policy.decide` makes the decision.
5. Every write goes through `act()` with an idempotency key (`ticket:line:refund`), stored locally and sent to the world.
6. Above the approval limit: it asks in #refund-approvals, parks the details, answers `deferred`.
7. Later `approval.decided` arrives: event id checked (duplicate = ignored), then the refund is paid once,
   the customer is told which rules applied, and the ticket is solved.

## What happened on the change order (for the interview)

`submit_order(kind=change)` returned fast and worked in the background: parse the text into 1.1.0 (45-day
holiday window for Nov 15-Dec 31 deliveries, +10% late credit after the fee, limit $150), run the gate on v2,
start 1.1.0 **beside** 1.0.0, then switch in a single write. Until that write, v1 answered every delivery. After it,
tickets stamped at or after the change time use 1.1.0, earlier tickets and parked approvals keep 1.0.0's amounts.
Then `report_change_live`.

## Known limits (be honest about these in the interview)

- Exact field names inside orders are tolerant guesses (the guide lists them loosely). The capture log shows the real ones.
- The shipping fee is refunded as its own refund (line `shipping`), because one refund cannot exceed one line's remaining.
  If the world has no such line, a note asks a person to add it.
- Dates use US Eastern time (`POLICY_TZ`), amounts are US cents (`AMOUNT_UNIT`).
- Reading what a customer wants uses keyword rules. They are repeatable but crude (e.g. "unsafe" counts as a safety word).
- The gate for a change order only knows the holiday-style change. Other changes pass without a tailored check.
- The gate uses the brief's published examples, which are **not secret**.

## What is missing for Friday (say this in the interview)

1. **Generic building.** Friday's client wants a different app. Right now "build" means "make a policy version".
   Needed: turn a mold into code with coding agents (routed models, ledger with real tokens and cost), in a repo
   per product with issues and commits.
2. **A secret examiner.** Checks written by a different model from the rules, stored where builders cannot read them,
   plus a few deliberately planted bugs to prove the checks catch things (mutation testing).
3. **Smarter discovery.** A question strategy that works for an unknown client, flags defaults for confirmation,
   and spends the 60-question budget well.
4. **Non-ticket work.** `schedule.*` deliveries (scheduled jobs) are accepted but do nothing yet.
5. **Safer switching under load, a budget and a kill switch per run.**
