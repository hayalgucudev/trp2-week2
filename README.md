# Halden Harness (Week 2 Final)

A self-contained software-factory delivery harness implementing Factory contract v1:
HTTPS front door, client discovery into an evidence-backed mold, isolated product repos,
hidden behavioral gate (`checks/`), versioned live delivery routing, approval webhooks + polling,
stage/gate/delivery ledgers, and code-generated evidence records.

## How to Start

### Local (Windows PowerShell / Python 3.12+)
```powershell
py -m unittest discover -s tests -v
$env:PORT = "8080"
$env:DATA_DIR = "$PWD\data"
py -m harness
```

### Sandbox / Container (`linux/amd64`)
Env vars read dynamically via `harness/config.py` (missing vars do not crash startup):
- `SIMHOURS_MODEL_OPENAI_BASE_URL`, `SIMHOURS_MODEL_ANTHROPIC_BASE_URL`, `SIMHOURS_MODEL_API_KEY`, `SIMHOURS_MODEL` (sandbox priority)
- `HARNESS_MODEL_BASE_URL` (or `HARNESS_MODEL_OPENAI_BASE_URL` / `HARNESS_MODEL_ANTHROPIC_BASE_URL`), `HARNESS_MODEL_API_KEY`, `HARNESS_MODEL_FORMAT` (`openai` or `anthropic`), `HARNESS_MODEL` (local machine fallback)
- `SIMHOURS_BUDGET_USD`
- `SIMHOURS_GIT_REMOTE`
- `SIMHOURS_WORKDIR`
- `SIMHOURS_SIGNING_SECRET` / `SIMHOURS_SECRET` (or `data/secret.txt`)
- `PORT` (default `8080`), `PUBLIC_URL`, `POLICY_TZ` (default `America/New_York`), `AMOUNT_UNIT` (default `cents`)

### Model Routing Configuration (`routing.json`)
`routing.json` configures optional model assistance per stage (`discover_questions`, `mold_extract`, `intent_flags`). All stages default to `"enabled": false`, preserving deterministic behavior unless explicitly enabled. Never put API keys in `routing.json` or any committed/artifact file—provide keys only via `SIMHOURS_MODEL_API_KEY` or `HARNESS_MODEL_API_KEY` in the environment:
```powershell
$env:HARNESS_MODEL_BASE_URL = "https://api.example.com/v1"
$env:HARNESS_MODEL_FORMAT = "openai"   # or "anthropic"
$env:HARNESS_MODEL_API_KEY = "<from secret manager / env only>"
```

Build and run container (Docker build not yet verified in this workspace; verify locally before submission):
```powershell
docker buildx build --platform linux/amd64 -t halden-final --load .
docker run -d --name halden -p 8080:8080 -v "${PWD}/data:/app/data" halden-final
curl http://localhost:8080/health
```

Export sandbox artifacts and generate evidence records:
```powershell
py -m harness export
py tools/make_records.py
```

## After a run
After a Sim Hours run (container halden-final running with -v "${PWD}\data:/app/data" and DATA_DIR=/app/data), copy the harness records out of the container and regenerate the evidence files:
`powershell
# 1) Copy ledger/conversations/deliveries/products from the running container into the repo (no secrets/store/capture)
powershell -ExecutionPolicy Bypass -File .\tools\collect_run.ps1
# 2) (collect_run.ps1 runs this) Regenerate RELEASES.md / RESULTS.md / CLAIMS.md from the copied records
py tools/make_records.py
# 3) Review what changed, then commit evidence
git status --short
`
## Registered Harnesses and Models
- **Harnesses** (reported by `describe` in `harness/server.py`):
  - `policy-engine` (`harness/policy.py`, `harness/desk.py`): mold-driven deterministic decision and execution engine
  - `discovery-script` (`harness/factory.py`): persona interview, policy page reader, evidence-linked mold builder
  - `gate` (`checks/gate.py`): hidden rule, regression, red-team, and planted-bug verification suite
  - `model-client` (`harness/model.py`): provider-neutral OpenAI (`/chat/completions`) and Anthropic (`/v1/messages`) client with `routing.json` stage routing, `_redact` error scrubbing, and worst-case budget pre-checks
- **Registered Models** (`routing.json` candidate list; all stages disabled by default, none verified against a live endpoint yet):
  - `claude-haiku-4-5` (`anthropic`): cheap/fast option for `intent_flags` (yes/no flags only) when enabled; priced in `pricing.json` (\$1.00 / \$5.00 per 1M input/output tokens)
  - `claude-sonnet-4-5` (`anthropic`): higher-quality option for `mold_extract` / `discover_questions` proposals when enabled; priced in `pricing.json` (\$3.00 / \$15.00 per 1M; noted retired on provider page)
  - `gpt-4o-mini` (`openai`): cheap OpenAI-format option for `intent_flags` / `discover_questions` when enabled; not in `pricing.json` so cost is `null` (`not measured`)
- **Pricing Table** (`pricing.json`, official Anthropic base input/output rates retrieved 2026-12-17):
  - `claude-haiku-4-5` (\$1.00 / \$5.00 per 1M), `claude-sonnet-4-5` (\$3.00 / \$15.00 per 1M), `claude-sonnet-4-6` (\$3.00 / \$15.00 per 1M), `claude-opus-4-5` (\$5.00 / \$25.00 per 1M)
  - Any unlisted or free model records `cost_usd: null` (`not measured`) and is refused by budget pre-check when `SIMHOURS_BUDGET_USD` is set.

## Repository Layout
| Path | Purpose |
|---|---|
| `harness/server.py` | Front door: Standard Webhooks / HMAC auth, MCP JSON-RPC + plain JSON, `/webhook` |
| `harness/factory.py` | Discovery -> mold -> issue -> product repo build -> hidden gate -> atomic deploy/change |
| `harness/desk.py` | Versioned delivery router, `deliveries/<run_id>.jsonl`, idempotent writes, approval polling |
| `harness/policy.py` | Mold-driven `Policy.from_dict`, deterministic rules `R1`â€“`R12`, safe `hand_to_person` fallback |
| `harness/intent.py` | Customer text -> yes/no flags only (injection text treated as data) |
| `harness/world.py` | MCP world client with retry/backoff, outage envelope detection, argument adapter |
| `harness/store.py` | SQLite WAL store + `atomic_switch` |
| `harness/stage.py` | Append-only `ledger/ledger.jsonl` (`stage` vs `model_call`) and `export` |
| `harness/model.py` | Anthropic-compatible client with `pricing.json` budget guard |
| `checks/gate.py` | Hidden checks (`R1`â€“`R12`, >=3 money inputs, regression, red-team, planted bugs) -> `ledger/gate.jsonl` |
| `tools/make_records.py` | Generates `RELEASES.md`, `RESULTS.md`, `CLAIMS.md` with `git cat-file -e` and total assertions |
| `tools/audit.py`, `tools/replay.py`, `tools/selfcheck.py` | Capture log audit, offline replay, and public endpoint signature check |
| `DESIGN.md`, `CLAIMS.md`, `RELEASES.md`, `RESULTS.md` | Architecture, verified claims/gaps, releases, and measured results |

## Credit and Authorship
- **Reused / Reference Patterns**:
  - Standard Webhooks signature scheme (`webhook-id`, `webhook-timestamp`, `webhook-signature` HMAC-SHA256 verification) and MCP JSON-RPC 2.0 envelope format per Factory contract v1 / Sim Hours specification.
  - Workflow/deterministic-routing pattern inspired by Schluntz & Zhang (2024) ("Building Effective Agents") and the Week 2 brief (idempotency keys, blue-green atomic switch, holdout checks).
  - Official Anthropic model base pricing table copied with URL and retrieval date in `pricing.json`.
- **My Own Implementation**:
  - All Python modules under `harness/`, `checks/`, `tools/`, `tests/` (including `FakeWorld`, `AlternateFakeWorld`, hidden gate + planted-bug suite, atomic version router, ledger accounting, and `make_records.py` record generator) are original code written for this harness.

## Known Limits & Security Rules
- Secrets (`whsec_...`, `SIMHOURS_MODEL_API_KEY`, `HARNESS_MODEL_API_KEY`) live only in env vars or `data/secret.txt` (never put API keys in `routing.json`, code, logs, or committed files; `data/` is gitignored).
- Relay transport is **not** implemented (HTTPS only).
- Check `CLAIMS.md` for the full list of disclosed gaps and unmeasured items.
- Unmodeled discovery rules are recorded in the mold (mold.json/MOLD.md) with conversation evidence, and decide() hands off to a person when Case.unmodeled_rule is set. desk.py now sets Case.unmodeled_rule from ticket text only for the seven keyword domains in ticket_domain (allergen, skip, pause, cancel_subscription, address_change, meal_swap, invoice); other unmodeled rules found in discovery are recorded in the mold only.
