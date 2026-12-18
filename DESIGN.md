# Halden Harness Design

## 1. Front Door (`harness/server.py`)
The front door is a standard-library HTTP server (`ThreadingHTTPServer` on `PORT`, default `8080`) implementing Factory contract v1 over HTTPS (Relay transport is not implemented).
- **Authentication**: Every contract call verifies either Standard Webhooks (`webhook-id`, `webhook-timestamp`, `webhook-signature` with HMAC-SHA256 and `<=300s` replay window) or `Authorization: Bearer <secret>` + `X-SimHours-Signature`. Before a signing secret exists in `SIMHOURS_SIGNING_SECRET`/`SIMHOURS_SECRET`/`data/secret.txt`, only `describe` (and MCP `initialize` / `tools/list`) is allowed so registration health checks pass.
- **Request shapes**: Accepts MCP JSON-RPC (`POST /mcp` or `/`) and plain JSON (`POST /<toolname>` or `/tools/<toolname>`) for the four contract tools: `describe`, `submit_order`, `order_status`, and `deliver`.
- **Idempotent front-door cache**: Repeated `webhook-id` requests with matching body return the cached first HTTP 200 response under a per-key lock.
- **Inbound world webhooks (`POST /webhook`)**: Verifies signatures against each live product's `world.webhook_secret`, deduplicates on `webhook-id`, and dispatches `approval.decided` events to `Desk.deliver`.

## 2. Discovery and the Mold (`harness/factory.py`)
When `submit_order(kind="new_product")` arrives, it returns `accepted: true` immediately and runs asynchronously per `(run_id, order_id)`:
- **Schema and policy inspection**: Calls `view`, `policy_list`, `policy_read`, and `tools/list` on the world's MCP endpoint.
- **Structured interviews**: Maps people by role (`ops`, `finance`, `support`, `it`), asks targeted non-repeating questions plus suggested questions, and sends follow-up questions if key numbers (approval limit, return window, label fee, idempotency) are missing, staying within the 60-question budget.
- **Evidence-linked mold**: Writes `conversations/<product>/<run>.md` and `products/<product>/{mold.json, MOLD.md}`. Every rule decision cites its conversation line (`#Q<n>`); any unconfirmed field falls back to a safe baseline tagged `DEFAULT:` with a written rationale. Tool names discovered from `tools/list` are stored in `mold["tools"]` so no world-specific tool name is hardcoded in the engine.

## 3. Stages, Routing, and Why (`harness/stage.py`, `harness/model.py`, `harness/policy.py`)
- **Stage pipeline**: Orders move through `discover` -> `mold` -> `issue` -> `build` -> `check` -> `release` (and `change` on mid-shift change orders). Each stage appends a row to `ledger/ledger.jsonl` (`kind="stage"`) with timestamps, input/output hashes, status, and commit SHA.
- **Why deterministic policy + model routing**: Money arithmetic must never vary or follow customer prompt injections. Customer messages are mapped to boolean flags only (`harness/intent.py`), while `Policy.from_dict(mold)` evaluates dates (in `POLICY_TZ`), caps, fees, kits, gifts, and approval limits deterministically (`harness/policy.py`). Unrecognized situations safely route to `hand_to_person`.
- **Model client & budget guard (`harness/model.py`)**: Reads `SIMHOURS_MODEL_ANTHROPIC_BASE_URL`, `SIMHOURS_MODEL_API_KEY`, and `SIMHOURS_BUDGET_USD`. Before each call, worst-case cost is computed strictly from `pricing.json`; unknown models or budget overruns raise `BudgetExceeded`. Actual token counts and costs are logged as `kind="model_call"` rows, and `stage_cost()` sums only `model_call` rows to avoid double counting.
- **Product repo build & order guard**: Before building or committing a product repo, `_assert_order_exists` refuses to run unless a Sim Hours order exists in SQLite (`orders` table). Product repos are created under `<workdir>/products/<pid>/` (or temp `DATA_DIR` in tests) with an issue file (`issues/issue-<n>.md`), `mold.json`, `MOLD.md`, `app.py`, and a commit authored by `Halden Harness <harness@halden.local>` formatted as `#<n> run=<run_id>: <summary>`. If repo creation fails, `build` is recorded as `failed` with the exception text, a gap is stored, and the order continues non-fatally.

## 4. Where Checks Live and Builder Isolation (`checks/gate.py`)
- **Separate path**: Hidden checks live in `checks/` at the harness root (copied to `/app/checks` in Docker), strictly outside product repos (`products/<pid>/`) and `SIMHOURS_WORKDIR`. `assert_builder_isolated(repo_path)` verifies the builder directory never overlaps `checks/`. Neither product code nor builder prompts include or reference `checks/`.
- **Coverage**: `run_hidden_gate(pol)` runs checks per rule (`R1`–`R12`) with at least 3 distinct inputs for every money-moving rule, a full `Desk` regression check (`customer_returns` called with customer id and `days=90`, raw response logged, `>repeat_limit` routed to `with_person`), and red-team prompt-injection checks.
- **Planted bugs & release gate**: `run_planted_bug_suite` mutates 6 faulty engine behaviors and verifies each is caught, logging results to `ledger/gate.jsonl`. Any gate failure blocks release (`state="failed", stage="gate"`).

## 5. Deployment, Live Traffic, and Non-Customer Work (`harness/desk.py`, `harness/store.py`)
- **State durability**: All state (`orders`, `products`, `versions:<pid>`, `deliveries`, `actions`, `approvals`, `events`, `claims`, `tickets`) is persisted in SQLite (`harness.db`, WAL mode).
- **Per-version routing & deduplication**: `Desk.policy_for(pid, virtual_now)` evaluates `virtual_now` against each live version's `effective_at` timestamp (Eastern/UTC aware). Requests are deduplicated by `<product_id>:<request_id>`, and every completed or deferred delivery appends a record (`request_id`, `version`, `status`, `virtual_now`, `ts`, `duration_s`) to `deliveries/<run_id>.jsonl`.
- **Safe writes & outages**: Every mutating world call goes through `Desk.act()` with a deterministic `idempotency_key` (`<tid>:<line>:<action>`). `503`/outage envelopes (`WorldUnavailable`) trigger backoff retries and background recovery without marking actions as completed.
- **Approvals (non-customer work)**: Amounts strictly above `pol.approval_limit` park money, request approval in `pol.approval_channel`, and answer `deferred`. Both signed `/webhook` (`approval.decided`) and background polling (`teamchat_get_approval`) converge via atomic `claims` (`put_if_absent`), paying once on approval or closing `with_person` with zero money moved on decline.

## 6. How a Change Order Goes Live
1. `submit_order(kind="change")` parses natural-language policy updates (`parse_change`), builds the next minor version (`1.1.0`), updates the product repo (`issues/issue-<n>.md` + commit), and records unparsed clauses.
2. `versions:<pid>` stores `1.1.0` with `status="staging"` beside `1.0.0` (`status="live"`), so `1.0.0` continues serving all incoming traffic without interruption.
3. The hidden gate (`run_hidden_gate`) and a decision health check run against `1.1.0`.
4. `Store.atomic_switch` promotes `1.1.0` to `status="live"` (with `effective_at=virtual_now`) and updates `products.live_version` in a single SQLite transaction, followed by `report_change_live`. Earlier tickets and parked approvals retain `1.0.0` amounts; tickets at or after `effective_at` route to `1.1.0`.


## Known limits / not measured (explicit)
- **Unmodeled discovery rules (not a live-traffic claim):** unmodeled_rules are recorded in the mold (mold.json/MOLD.md) with conversation evidence, and decide() hands off to a person when Case.unmodeled_rule is set. Nothing in desk.py sets Case.unmodeled_rule from live ticket text yet, so this does **not** protect live traffic (evidence/gap recording only).
