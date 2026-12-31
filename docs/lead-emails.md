# Lead emails

Claude drafts, a person approves, Odoo sends and logs the email on the lead.

## How it is split
| | MCP server (Claude talks to it) | Approval command (a person runs it) |
|---|---|---|
| Start | `scripts/run_leads_stdio.sh` | `scripts/approve_leads.sh` |
| Odoo key | a read-only key | the sender key |
| Can send | no: no tool, and Odoo refuses the key | yes, one approved draft at a time |

Tools: `draft_lead_email(company_id, lead_id, subject, body)`, `list_lead_emails(status=None)`, `cancel_lead_email(draft_id)`. Lead ids come from `list_deals` in the reporting server. Claude never sees the recipient's address.

## Set up (once, on the Mac)
**The read-only user (what Claude uses).** Do not use your own login: a user who can edit leads, contacts, accounting, sales, employees or marketing is refused.

- In Odoo, turn on developer mode. In Settings > Users & Companies > Groups, create the group `Claude Read Only`. On its Access Rights tab add one line: model `Lead` (`crm.lead`), Read ticked, everything else unticked.
- Create a user such as `Claude Reader` with the basic User role, no app access, and only the companies that may email leads. Add it on the group's Users tab.
- Log in as that user and create an API key (My Profile > Security). Odoo makes a basic user's key expire, after 90 days at most by default, so set a reminder.
- Store the key. The reporting server keeps its own login and key:
```bash
security add-generic-password -U -s trazmo-leads-mcp -a odoo-read-key -w
```
Without this entry, the reporting server's key is used, and `ODOO_LOGIN` below must be that server's login.

**The sender user and the server.**

1. In Odoo, create a sender user. Its name and email are what leads see. Access: **Sales: All Documents**, nothing in Accounting or HR, only the companies that may email leads. Create an API key for it.
2. Store that key so macOS asks you each time it is used (`-T ""` means no app is trusted). You type it at the prompt:
```bash
security add-generic-password -T "" -s trazmo-leads-mcp -a odoo-sender-key -w
```
When macOS asks for access, choose **Allow**, never **Always Allow**. This prompt is what stops an assistant with terminal access from approving its own draft.
3. From the repo folder, install the local copy. It gives the scripts one fixed location, whichever folder you run the next commands from:
```bash
scripts/install_local_copy.sh
```
4. Add the server to Claude Code (company ids: 1 Trazmo Pvt Ltd, 2 Trazmo Holdings, 3 Tamkeen Financial):
```bash
claude mcp add trazmo-leads --scope user -e ODOO_LOGIN=<read-only login> -e LEADS_COMPANIES=1,3 -- "$HOME/.local/share/trazmo-odoo-mcp/scripts/run_leads_stdio.sh"
```
5. Tell the approval command which user sends:
```bash
ODOO_SENDER_LOGIN=<sender login> ~/.local/share/trazmo-odoo-mcp/scripts/approve_leads.sh list
```
If `claude mcp list` says `ENOENT: no such file or directory`, the server was added with a wrong path. Run `claude mcp remove trazmo-leads` in the folder where you added it, then repeat steps 3 and 4.

Try it on a staging database first by setting `ODOO_URL` and `ODOO_DB` for both the server and the approval command.

For Claude Desktop, run `scripts/install_local_copy.sh`, then add an entry like `trazmo-odoo` in the README with the command `~/.local/share/trazmo-odoo-mcp/scripts/run_leads_stdio.sh` (full path) and both variables in `env`.

## Use
Ask Claude for a draft. It replies with a command to run:
```bash
scripts/approve_leads.sh review <draft id>
```
You see the company, lead, sender, recipient, any colleagues who are also notified, and the full text. Type the code shown to send, `reject` to reject, or Enter to leave it.

## Controls
- **Exactly what was shown:** the text on screen is what is sent, as plain text, with no added signature.
- **Stale drafts:** a draft expires after 15 minutes (`LEADS_EXPIRY_MIN`). It is refused if the recipient, followers or lead changed, or a message was added, since drafting. This is checked again after you type the code.
- **No double sends:** a draft is marked `sending` before Odoo is called and can never be sent again. If the connection drops, the status is `unknown`: check the lead in Odoo. The same text to the same lead is refused.
- **Limits:** 20 emails a day (`LEADS_DAILY_CAP`, Karachi time), 20 drafts an hour, one lead per email.
- **Refused:** blacklisted, lost or archived leads, contacts with no address or several, colleagues, and leads that someone outside the company follows (Odoo would copy them).
- **Record:** drafts, outcomes and the approver are kept in `~/.config/trazmo-leads-mcp/drafts.sqlite3` (readable only by you, message text included, addresses not). The email itself is on the lead in Odoo.

## Know before use
- Opt-outs are checked against Odoo's **blacklist**. Someone who only left one mailing list, without being blacklisted, is not blocked.
- Odoo also emails or notifies colleagues who follow the lead. The review screen lists them.
- If the lead has no contact, sending creates one and Odoo links it to every open lead with that address.
- "Sent" means the mail server accepted it, not that it reached the inbox.
- Needs Odoo 17 or later.
- `ODOO_ALLOW_WRITABLE_USER=1` also applies here. Avoid it: it lets the server Claude talks to run on a key that could write.

## Tests
`tests/test_leads.py` runs offline. `tests/test_leads_live_odoo.py` runs the whole flow against a disposable local Odoo and a local mail sink. It is skipped unless `LEADS_LIVE_ODOO=http://localhost:<port>/<database>` is set, and accepts localhost only.
