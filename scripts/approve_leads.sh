#!/usr/bin/env bash
# Review lead emails drafted by Claude, and send or reject them. Run it yourself, in your own terminal.
#   scripts/approve_leads.sh list
#   scripts/approve_leads.sh review <draft id>
# First time: ODOO_SENDER_LOGIN=<sender login> scripts/approve_leads.sh list   (the login is remembered, not the key)
set -euo pipefail
cd "$(dirname "$0")/.."
SAVED="${HOME}/.config/trazmo-leads-mcp/sender_login"
if [ -n "${ODOO_SENDER_LOGIN:-}" ]; then
  mkdir -p "$(dirname "$SAVED")"; chmod 700 "$(dirname "$SAVED")"; printf %s "$ODOO_SENDER_LOGIN" > "$SAVED"
elif [ -s "$SAVED" ]; then
  ODOO_SENDER_LOGIN="$(cat "$SAVED")"
else
  echo "Set ODOO_SENDER_LOGIN to the Odoo sender user (first time only)" >&2; exit 1
fi
export ODOO_SENDER_LOGIN ODOO_URL="${ODOO_URL:-https://trazmo.odoo.com}" ODOO_DB="${ODOO_DB:-trazmo}" PYTHONPATH=src
PY=".venv/bin/python"; [ -x "$PY" ] || PY="python3"
exec "$PY" -m trazmo_leads_mcp.approve "$@"
