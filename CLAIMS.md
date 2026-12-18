# Claims and Known Gaps

Every claim below cites its backing file in this repository. Anything unmeasured or unimplemented is disclosed explicitly.

## Supported Claims (with backing files)

- **Standard Webhooks & Front Door Contract v1**: verifies `webhook-signature` / `X-SimHours-Signature` + freshness, exposes `describe`, `submit_order`, `order_status`, `deliver`, and `/webhook`. Backing: `harness/server.py`, `tools/selfcheck.py`, `tests/test_e2e.py`.
- **Discovery Evidence & Mold**: interviews client personas via `view`/`ask_person`/`policy_list`/`policy_read`, writes `conversations/<product>/<run>.md` and `products/<product>/{MOLD.md,mold.json}` citing conversation lines and marking unconfirmed fields with `DEFAULT:`. Backing: `harness/factory.py`, `tests/test_mold_discovery.py`.
- **Mold-Driven Policy & Tool Routing**: `Policy.from_dict` loads thresholds, windows, fees, signature, channel, and `tools` map directly from `mold.json`; unrecognized situations route safely to `hand_to_person`. Backing: `harness/policy.py`, `harness/desk.py`, `tests/test_mold_engine.py`, `tests/test_e2e.py` (`AlternateWorldEndToEnd`).
- **Non-Fatal Product Repo Build & Order Guard**: refuses to build/commit before a Sim Hours order exists; commits under harness author identity (`Halden Harness <harness@halden.local>`) with `#<n> run=<run_id>: <summary>`; records `build` stage as `failed` with exception text on error while keeping the order live. Backing: `harness/factory.py`, `tests/test_mold_engine.py`.
- **Hidden Gate & Planted-Bug Mutation Checks** (present): checks live under `checks/` outside product builder workdirs, test every rule (R1-R12) with >=3 inputs on money rules, regression (`helpdesk_customer_returns` `days=90` + `>repeat_limit` -> `with_person`), and red-team prompt injections, plus 6 planted-bug mutants logged to `ledger/gate.jsonl`. Backing: `checks/gate.py`, `tests/test_hidden_gate.py`. Isolation is structural: `harness/factory.py` imports `checks.gate` in-process, `assert_builder_isolated` keeps `checks/` out of each product's working folder, `checks/` is copied into the image (`Dockerfile`), and the build stage is deterministic code, so no model sees or writes code and no model can read the checks.
- **Atomic Version Change-Over & Delivery Logging**: stages new version beside live version, switches via single SQLite transaction (`Store.atomic_switch`), routes deliveries by `virtual_now` vs `effective_at`, deduplicates on `request_id`, logs `deliveries/<run_id>.jsonl`, and handles signed `/webhook` + polling approvals. Backing: `harness/store.py`, `harness/desk.py`, `harness/factory.py`, `tests/test_deployment_routing.py`.
- **Ledger Accounting & Pricing** (present): `ledger/ledger.jsonl` separates `model_call` rows from `stage` rows; `ModelClient` enforces worst-case budget pre-checks from `pricing.json` and records `cost_usd: null` (`not measured`) for unlisted models. Backing: `harness/stage.py`, `harness/model.py`, `pricing.json`, `tests/test_stage_ledger.py`.

## Known Gaps / Not Measured

- **Relay transport**: **not implemented**; only HTTPS transport is supported (`README.md`, `harness/server.py`).
- **Docker image not yet pushed to the Sim Hours registry**: `docker buildx build --platform linux/amd64 -t halden-final --load .` ran successfully on 17 Dec 2026, and the container started with no `SIMHOURS_*` variables set and answered `GET /health` with `ok: true, name: halden-harness, version: 0.1.0` (tested on port 8081). Running inside the Sim Hours sandbox is not yet verified (`Dockerfile`).
- **Pushing product repos to `SIMHOURS_GIT_REMOTE`**: implemented in `harness/factory.py` and covered by local tests with a bare repo (`tests/test_git_remote.py`); not yet exercised against a real Sim Hours remote.
- **Pricing rows with null / unmeasured cost**: `pricing.json` covers base input/output rates for listed Anthropic models (`claude-sonnet-4-5` is marked retired on the provider page). Cache-write, cache-hit, batch, fast-mode, long-context, data-residency, and unlisted-model costs are **not measured** (`cost_usd: null`).
- **LLM coding-agent builder**: the current `build` stage deterministically generates `mold.json`, `MOLD.md`, `app.py`, and `issues/issue-*.md` in code without invoking an external LLM coding agent (`harness/factory.py`).
- **Scheduled jobs (`schedule.*`)**: `Desk._process` accepts non-ticket `schedule.*` deliveries and returns `handled` as a no-op (`harness/desk.py`).
- **Unmodeled discovery rules (not a live-traffic claim)**: unmodeled_rules are recorded in the mold (mold.json/MOLD.md) with conversation evidence, and decide() hands off to a person when Case.unmodeled_rule is set. Nothing in desk.py sets Case.unmodeled_rule from live ticket text yet, so this does **not** protect live traffic (recorded evidence/gap only).
- **Pre-Friday live scenario evidence**: Friday's Sim Hours scenario has not opened yet (opens Fri 18 Dec 06:00 UTC), so `RELEASES.md` and `RESULTS.md` have zero live Friday run entries until a real run completes and `python -m harness export` is run.

## Note to Client: What You Need to Trust This Harness

1. **Every rule is traceable**: inspect `products/<product>/MOLD.md` and `conversations/<product>/<run>.md` to see which answers came from your staff and which fell back to marked `DEFAULT:` baselines.
2. **Money and customer text are separated**: customer text only sets yes/no flags (`harness/intent.py`); amounts come solely from order records and deterministic `Policy` arithmetic (`harness/policy.py`), capped and guarded by idempotency keys (`harness/desk.py`).
3. **Independent gate before release**: `checks/gate.py` is kept outside product builder directories and must pass (including R1-R12, repeat-return regression, and prompt-injection tests) before any version goes live.
4. **Full audit trail**: every external tool call (`data/capture.jsonl`, secrets scrubbed), stage event (`ledger/ledger.jsonl`), gate result (`ledger/gate.jsonl`), and delivery (`deliveries/<run_id>.jsonl`) is recorded for offline replay (`tools/replay.py`) and verification (`tools/make_records.py`).
