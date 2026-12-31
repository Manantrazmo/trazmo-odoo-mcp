"""Approval command, run by a person in a terminal. The only code that can send.

  approve list            drafts waiting, and recent outcomes
  approve review <id>     show exactly who gets what, then send, reject or leave it
"""
import os
import pwd
import subprocess
import sys
from datetime import datetime

from trazmo_odoo_mcp.config import COMPANIES
from trazmo_odoo_mcp.odoo import OdooError

from .content import printable
from .odoo import LeadSender, NotSent, OutcomeUnknown
from .store import Store

LINE = "-" * 72


def _when(t) -> str:
    return datetime.fromtimestamp(t).strftime("%d %b %H:%M") if t else "never"


def _sender_key() -> str:
    """From the macOS Keychain. The item is created with no trusted apps, so macOS asks the person each time."""
    if os.environ.get("ODOO_SENDER_API_KEY"):
        return os.environ["ODOO_SENDER_API_KEY"]
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", "trazmo-leads-mcp", "-a", "odoo-sender-key", "-w"],
                           capture_output=True, text=True)
    except FileNotFoundError:
        sys.exit("No sender key: set ODOO_SENDER_API_KEY (the Keychain is only available on macOS)")
    if r.returncode != 0 or not r.stdout.strip():
        sys.exit("No access to the sender key in the Keychain (see docs/lead-emails.md)")
    return r.stdout.strip()


def _client() -> LeadSender:
    missing = [k for k in ("ODOO_URL", "ODOO_DB", "ODOO_SENDER_LOGIN") if not os.environ.get(k)]
    if missing:
        sys.exit(f"Missing required env vars: {', '.join(missing)}")
    e = os.environ
    return LeadSender(e["ODOO_URL"].rstrip("/"), e["ODOO_DB"], e["ODOO_SENDER_LOGIN"], _sender_key())


def list_(store: Store, out=print) -> int:
    rows = store.recent(COMPANIES)
    for d in rows:
        note = f"  {d['detail']}" if d["detail"] else ""
        by = f"  by {d['decided_by']}" if d["decided_by"] else ""
        out(f"{d['id']}  {d['status']:<10} {_when(d['created_at'])}  {printable(d['lead_name'])}: {d['subject']}{by}{note}")
    if not rows:
        out("No drafts.")
    return 0


def review(store: Store, odoo, draft_id: str, approver: str, ask=input, out=print) -> int:
    d = store.get(draft_id)
    if d is None or d["status"] != "pending":
        out(f"Nothing to approve: draft is {d['status'] if d else 'not found'}.")
        return 1
    try:
        sender, t = odoo.sender(d["company_id"]), odoo.target(d["company_id"], d["lead_id"])
    except (ValueError, OdooError) as e:
        out(f"Cannot send: {e}")
        return 1
    if t.snapshot != d["snapshot"]:
        out("Cannot send: the lead changed after this was drafted (edited, new follower or new message). "
            "Check it in Odoo, then ask for a fresh draft.")
        return 1

    out(LINE)
    out(f"Company:  {COMPANIES[d['company_id']]['name']}")
    out(f"Lead:     {printable(t.lead_name)} (id {t.lead_id})")
    out(f"From:     {printable(sender)}")
    out(f"To:       {printable(t.contact_name)} <{printable(t.email)}>")
    if t.partner_id is None:
        out("          (new contact: it will be created in Odoo and linked to the lead)")
    out(f"Also notified (colleagues following this lead): {', '.join(map(printable, t.followers)) or 'nobody'}")
    out(f"Last email sent to this lead from here: {_when(store.last_sent(d['company_id'], d['lead_id']))}")
    out(f"Subject:  {d['subject']}")
    out(LINE)
    out(d["body"])
    out(LINE)
    code = d["id"][-4:]
    try:
        answer = ask(f"Type {code} to SEND, 'reject' to reject, or press Enter to leave it pending: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer == "reject":
        ok = store.close(d["id"], "rejected", approver)
        out("Rejected. Nothing was sent." if ok else "It was no longer pending. Nothing was sent.")
        return 0 if ok else 1
    if answer != code:
        out("Left pending. Nothing was sent.")
        return 0

    try:
        if odoo.target(d["company_id"], d["lead_id"]) != t:
            raise ValueError("the lead changed while you were reading. Review it again")
        store.claim(d, approver)
    except (ValueError, OdooError) as e:
        out(f"Not sent: {e}")
        return 1
    try:
        message_id = odoo.send(d["company_id"], t, d["subject"], d["body"])
    except NotSent as e:
        store.finish(d["id"], "failed", detail=str(e))
        out(f"Not sent: {e}")
        return 1
    except BaseException as e:  # includes Ctrl-C mid-request: never assume it did not go out
        detail = "Connection lost while sending; check the lead in Odoo before writing again"
        store.finish(d["id"], "unknown", detail=detail)
        out(detail)
        if isinstance(e, (OutcomeUnknown, KeyboardInterrupt)):
            return 2
        raise
    status = odoo.delivery(d["company_id"], message_id, t.email)
    if status in ("exception", "bounce", "canceled"):
        store.finish(d["id"], "failed", message_id, f"Logged on the lead, but Odoo could not deliver it ({status})")
        out(f"Logged on the lead, but Odoo could not deliver the email ({status}). Check the mail server in Odoo.")
        return 1
    detail = None if status == "sent" else f"Accepted by Odoo; delivery status: {status or 'not available'}"
    store.finish(d["id"], "sent", message_id, detail)
    out("Sent and logged on the lead." if detail is None else detail + ".")
    return 0


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["list"]:
        return list_(Store())
    if len(args) == 2 and args[0] == "review":
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            sys.exit("Approval needs a person at a terminal")
        store = Store()
        d = store.get(args[1])
        if d is None or d["status"] != "pending":  # before asking for the key
            sys.exit(f"Nothing to approve: draft is {d['status'] if d else 'not found'}.")
        return review(store, _client(), args[1], pwd.getpwuid(os.getuid()).pw_name)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
