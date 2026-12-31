#!/usr/bin/env bash
# Lead-email MCP, launched by Claude Code / Claude Desktop as a child process. It can draft, never send.
# Uses the same READ-ONLY Odoo key as the reporting server. The sender key is never given to it.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${ODOO_LOGIN:?Set ODOO_LOGIN to the read-only Odoo user}"
: "${LEADS_COMPANIES:?Set LEADS_COMPANIES to the company ids that may email leads, e.g. 1,3}"
export ODOO_URL="${ODOO_URL:-https://trazmo.odoo.com}" ODOO_DB="${ODOO_DB:-trazmo}" PYTHONPATH=src
PY=".venv/bin/python"; [ -x "$PY" ] || PY="python3"
if [ -z "${ODOO_API_KEY:-}" ]; then
  ODOO_API_KEY="$(security find-generic-password -s trazmo-odoo-mcp -a odoo-api-key -w)" || {
    echo "No Odoo key in Keychain (see README)" >&2; exit 1; }
  export ODOO_API_KEY
fi
exec "$PY" -m trazmo_leads_mcp
