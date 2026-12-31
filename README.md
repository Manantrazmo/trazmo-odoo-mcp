# trazmo-odoo-mcp

Read-only MCP server (Python 3.12, official MCP SDK `FastMCP`, streamable HTTP, stateless, `/mcp`) over Trazmo's Odoo, for Cloud Run.
Replaces an Odoo API key pasted into a scheduled-task prompt: the prompt holds no credentials.

## Security model
- **Auth:** `Authorization: Bearer <token>` on `/mcp` (header only; a token in the URL is ignored). Each login has its own token; only SHA-256 hashes are stored (secret `MCP_PRINCIPALS`). Constant-time compare against every login. Missing/wrong/revoked → `401`, empty body. `/healthz` returns `ok` only.
- **Per-login access:** each login lists the tools (or groups) and the company ids it may use. `tools/list` shows only permitted tools; calls outside the login's tools or companies are refused (`Not permitted`) and audited with the login's name. Rate limits are per login.
- **Write protection, three layers:** (1) `OdooClient.call()` accepts only four read methods; (2) `_transport_call` independently refuses any other method before anything is sent; (3) on first use the server asks Odoo (`check_access_rights`, a permission query that changes nothing) whether the Odoo user can write to any allowlisted model (except `mail.message`, `hr.leave` and `project.task`, which Odoo lets every internal user write), and **refuses to serve** if it can, unless `ODOO_ALLOW_WRITABLE_USER=1` explicitly acknowledges it. The server never writes in either case; this stops a powerful credential (e.g. an administrator's key) being used by accident.
- **Read-only by construction:** no `execute_kw` passthrough. `OdooClient.call()` accepts only `search_read`, `read_group`, `search_count`, `fields_get`, against a model + field allowlist (`src/trazmo_odoo_mcp/odoo.py`). Domains, `fields`, `groupby`, `order` are all validated; caller-supplied `context` is rejected; hard limit 500 rows; every query is scoped to `company_id`.
- **Privacy:** individuals (non-company partners) are never returned next to an amount. Expense vendors roll up to `Staff & individual reimbursements (N people, aggregated)`; invoice top items show `Individual (name withheld)`.
- **Logging:** one JSON audit line per call (tool, company_id, row_count, ok, duration, timestamp, error class). No tokens, keys, arguments or results. Uvicorn access log is off.
- **Ops:** Cloud Run min 0 / max 2, dedicated service account with `secretAccessor` on the two secrets only, fixed-window rate limit per instance (`RATE_LIMIT_PER_MIN`, default 300 → 429; each tool call costs ~3 HTTP requests in stateless mode).
- Real security boundary for Odoo data is the **Odoo user's own access rights**. Make it a dedicated read-only user (no write ACLs on anything) and grant it all three companies.

## Tools (all take `company_id`: 1 Trazmo Pvt Ltd PKR, 2 Trazmo Holdings USD, 3 Tamkeen Financial PKR)
`list_companies`, `get_invoice_summary`, `get_cash_positions`, `get_cash_flow_by_month(months=6)`, `get_ytd_mtd`, `get_expense_breakdown(months=6)`, `get_crm_summary`, `get_sales_summary`, `get_hr_summary`, `get_project_summary`, `get_loan_summary`, `get_mailings`, `get_social`, `get_lead_funnel`, `get_leads_by_source`, `get_lead_response_time` (no contact details are ever read; response time is created→assigned, since Odoo stores no first-contact time). `get_mailings`/`get_social` are group-wide, so only logins with all companies can call them.
`mailing.mailing` and `social.post` have no company field in Odoo, so those two are group level (`company_scoped: false`). Dates use `REPORT_TZ` (default Asia/Karachi). Results include `"truncated": true` if any query hit the 500-row cap.

### Transactions (`ledger` group, row-level)
`search_transactions` (posted journal items, newest first, max 100 per call, `offset` paging, date span <= 366 days, filters: account type, journal type, account code/name, company counterparty, amount range) and `get_transaction_totals` (debit/credit/net by account, partner or journal). Never returned: memos/labels, narrations, bank account numbers, attachments. Individuals appear as "Individual (name withheld)" and cannot be searched by name; partner totals use the same small-group suppression as expenses. `tools: "*"` does **not** include `ledger` or `hr`; name them (e.g. `["*", "ledger"]`). Partner totals only accept whole-month windows, income/expense, and no account search.

### Deals (`deals` group, row-level)
`list_deals(company_id, stage=None, include_lost=False, limit=200)`: one row per open `crm.lead` (leads and opportunities; won excluded): id, title, account (company name only: an individual partner rolls up to its company or the lead's company-name field, else "Individual (name withheld)"), stage, expected revenue, probability, currency, salesperson, team, expected close, create/last-stage-change/last-write dates, last conversation date (latest `mail.message` of type comment/email, notifications excluded), next scheduled activity (date + summary), and server-computed `days_in_stage` and `days_since_last_activity` (from creation when a deal has no messages; `last_activity_basis` says which). Queried least recently written first and returned stalest first, max 500 (`has_more`). `stage` matches the stage name; `include_lost` adds lost deals with `lost`/`lost_reason`.
`get_deal(company_id, deal_id)`: the same fields for one deal (open, won or lost) plus its last 5 conversation messages that have text (some sent emails keep no body), as plain text, truncated to 300 characters, with emails and phone numbers redacted. Never read: `email_from`, `phone`, `mobile`, `contact_name`, message authors. `mail.message` queries are pinned to `model = crm.lead` and to deal ids from a company-scoped read. `tools: "*"` does **not** include `deals`; name it (e.g. `["*", "deals"]`).

### Using an administrator key for a local test
The write-access guard will refuse an admin key. To test anyway, acknowledge it explicitly for that run only, e.g. `ODOO_ALLOW_WRITABLE_USER=1 PORT=8777 ODOO_LOGIN=<login> scripts/run_local.sh`. For anything shared or deployed, use a dedicated Odoo user with read-only access rights instead.

## Lead emails (separate server)
`trazmo_leads_mcp` is a second, local-only MCP that lets Claude draft an email to a CRM lead. A person approves each one in a terminal and only then is it sent. This read-only server is unchanged, and the cloud image does not contain the sending code. Setup and controls: [docs/lead-emails.md](docs/lead-emails.md).

## Develop & test
```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```
Run locally and poke it with the MCP inspector (dummy Odoo is fine for `tools/list`):
```bash
export ODOO_URL=https://trazmo.odoo.com ODOO_DB=trazmo ODOO_LOGIN=... ODOO_API_KEY=... PORT=18765
export MCP_BEARER_TOKEN="$(openssl rand -base64 48)"
export MCP_PRINCIPALS="[{\"name\":\"me\",\"token_sha256\":\"$(printf %s "$MCP_BEARER_TOKEN" | shasum -a 256 | cut -d' ' -f1)\",\"tools\":\"*\",\"companies\":\"*\"}]"
PYTHONPATH=src .venv/bin/python -m trazmo_odoo_mcp &
npx @modelcontextprotocol/inspector --cli http://localhost:18765/mcp --transport http --method tools/list --header "Authorization: Bearer $MCP_BEARER_TOKEN"
```

## Run locally (this Mac only; nothing is exposed online)
1. Create the dedicated read-only Odoo user and an API key. Store the key in the Keychain (you type it at the prompt; it is not echoed):
```bash
security add-generic-password -U -s trazmo-odoo-mcp -a odoo-api-key -w
```
2. Start the server (binds 127.0.0.1 only). The first run creates a `local` login whose token goes into the Keychain; logins live in `~/.config/trazmo-odoo-mcp/principals.json` (hashes only, outside the repo):
```bash
ODOO_LOGIN=<readonly-user-login> scripts/run_local.sh
```
3. In a second terminal, test every tool for all three companies against your real Odoo:
```bash
.venv/bin/python scripts/local_check.py
```
A `FAIL ... Odoo request failed (Fault)` line means a field or model name differs in your Odoo version.
4. Connect Claude Code (the token is copied from the Keychain; Claude Code stores the header in its own config):
```bash
claude mcp add --transport http trazmo-odoo http://127.0.0.1:8765/mcp --header "Authorization: Bearer $(security find-generic-password -s trazmo-odoo-mcp -a local-token -w)"
```
claude.ai custom connectors are called from Anthropic's cloud, so they cannot reach `127.0.0.1`; use Claude Code / the desktop app with a local server, or deploy (below). Directors on other machines also cannot reach a local server.

### On-demand (recommended locally): stdio
The client starts the server only when a session uses it and it exits with the session, so nothing runs in the background and no port or token is involved. Needs the Keychain key and the logins file (run `scripts/run_local.sh` once to create it).
```bash
claude mcp add trazmo-odoo -e ODOO_LOGIN=<login> -- "$(pwd)/scripts/run_stdio.sh"
```
If the project is inside Downloads, Documents or Desktop, apps cannot run files there. Quit Claude, then run `ODOO_LOGIN=<login> scripts/add_to_claude_desktop.sh`, which copies the server to `~/.local/share/trazmo-odoo-mcp` and points Desktop at it.
Claude Desktop: add to `claude_desktop_config.json`:
```json
{"mcpServers": {"trazmo-odoo": {"command": "/absolute/path/to/scripts/run_stdio.sh", "env": {"ODOO_LOGIN": "<login>"}}}}
```
The stdio server uses the `local` login (override with `MCP_STDIO_PRINCIPAL`). Audit lines go to stderr.

### Start automatically at login (macOS)
`ODOO_LOGIN=<login> scripts/install_launch_agent.sh` installs a launch agent (add `ODOO_ALLOW_WRITABLE_USER=1` only for an admin key you acknowledge). It starts at login and restarts if it stops; secrets are read from the Keychain, not stored in the plist. Remove with `scripts/uninstall_launch_agent.sh`. Log: `~/Library/Logs/trazmo-odoo-mcp.log`.

## Deploy
1. In Odoo create the dedicated read-only user and an API key for it.
2. Store the key without echoing it, then run the deploy script:
```bash
gcloud config set project <PROJECT_ID>
read -rs ODOO_KEY && printf %s "$ODOO_KEY" | gcloud secrets create ODOO_API_KEY --data-file=- ; unset ODOO_KEY
ODOO_LOGIN=<readonly-user-login> ./deploy.sh
```
`deploy.sh` enables APIs, creates the service account, bootstraps a minimal smoke-test login (token held in a variable, never printed), grants per-secret access, deploys, then smoke-tests healthz / 401 / 200 / tools count / write rejection.

## Logins (scheduled task, leadership, directors, HR)
`"*"` = every tool except `ledger`, `hr` and `deals`, which must be named. Tool groups: `finance`, `crm`, `leads`, `deals`, `ledger`, `hr`, `ops` (or individual tool names, or `*`). Companies: ids or `*`.
```bash
PYTHONPATH=src python3 -m trazmo_odoo_mcp.principals_cli add scheduled-task --tools finance,crm,ops --companies '*' --project <PROJECT_ID>
PYTHONPATH=src python3 -m trazmo_odoo_mcp.principals_cli add director-tamkeen --tools finance --companies 3 --project <PROJECT_ID>
PYTHONPATH=src python3 -m trazmo_odoo_mcp.principals_cli add leadership --tools '*' --companies '*' --project <PROJECT_ID>
PYTHONPATH=src python3 -m trazmo_odoo_mcp.principals_cli revoke director-tamkeen --project <PROJECT_ID>
```
`add` prints the new token once (give it to its owner; it cannot be recovered, only reissued). Changes apply to new instances: deploy a new revision (`gcloud run services update trazmo-odoo-mcp --region <r> --update-env-vars PRINCIPALS_REV=$(date +%s)`).
HR data is only exposed to logins that include the `hr` group. All logins share one Odoo user, so for stricter separation give HR its own deployment and Odoo user.

## Add to claude.ai
Settings → Connectors → **Add custom connector** → URL `<cloud-run-url>/mcp` → Request headers: name `Authorization`, value `Bearer <that person's token>`.
