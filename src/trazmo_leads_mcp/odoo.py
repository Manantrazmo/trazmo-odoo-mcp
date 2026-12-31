"""Odoo access for lead emails.

LeadReader (used by the MCP server) reads through the same method-checked, read-only transport as the reporting
server, and like it refuses an Odoo user that can write. LeadSender (used only by the approval command) adds the
two writes that sending needs: create the contact if the lead has none, and post the message on the lead.
"""
import hashlib
import json
import re
import xmlrpc.client
from dataclasses import dataclass

from trazmo_odoo_mcp.odoo import OdooClient, OdooError

from .content import to_html

_ADDRESS = re.compile(r"[^\s<>,;\"]+@[^\s<>,;\"]+")
_LEAD = ["name", "partner_id", "contact_name", "email_from", "email_normalized", "is_blacklisted", "active",
         "message_partner_ids", "write_date"]
_PARTNER = ["name", "email", "email_normalized", "is_blacklisted", "partner_share", "active"]
_CONVERSATION = ["comment", "email", "email_outgoing"]
MIN_ODOO = 17


class NotSent(Exception):
    """Odoo refused; nothing was emailed."""


class OutcomeUnknown(Exception):
    """The connection failed while sending: the email may or may not have gone out."""


@dataclass(frozen=True)
class Target:
    """Who would receive a message on this lead right now."""
    lead_id: int
    lead_name: str
    email: str
    contact_name: str
    partner_id: int | None  # None: a contact has to be created
    followers: tuple        # names of colleagues following the lead, whom Odoo also notifies
    snapshot: str           # changes if the recipient, the followers or the lead change, or someone replies


def _one_address(raw, normalized) -> str:
    """Odoo mails every address found in the field, so accept exactly one."""
    found = {a.lower() for a in _ADDRESS.findall(raw or "")}
    if not normalized or found != {normalized}:
        raise ValueError("This lead has no email address" if not found else
                         "This lead's email address is invalid, or there is more than one; fix it in Odoo first")
    return normalized


class LeadReader(OdooClient):
    def _rows(self, model, domain, fields, company_id, limit=100, order="id asc") -> list[dict]:
        ctx = {"allowed_company_ids": [company_id], "active_test": False, "lang": "en_US"}
        return self._transport_call(model, "search_read", [domain],
                                    {"fields": fields, "limit": limit, "order": order, "context": ctx})

    def target(self, company_id: int, lead_id: int) -> Target:
        """Resolve the recipient, or raise ValueError (safe to show to the model: no addresses) if not allowed."""
        rows = self._rows("crm.lead", [("company_id", "=", company_id), ("id", "=", int(lead_id))], _LEAD, company_id, 1)
        if not rows:
            raise ValueError("Lead not found for this company")
        lead = rows[0]
        if not lead["active"]:
            raise ValueError("This lead is lost or archived")

        partner = None
        if lead["partner_id"]:
            found = self._rows("res.partner", [("id", "=", lead["partner_id"][0])], _PARTNER, company_id, 1)
            if not found:
                raise ValueError("This lead's contact cannot be read")
            partner = found[0]
            email = _one_address(partner["email"], partner["email_normalized"])
        else:
            email = _one_address(lead["email_from"], lead["email_normalized"])
            found = self._rows("res.partner", [("email_normalized", "=", email), ("active", "=", True),
                                               ("company_id", "in", [False, company_id])], _PARTNER, company_id, 1)
            if found:
                partner = found[0]
                _one_address(partner["email"], email)
        if lead["is_blacklisted"] or (partner and partner["is_blacklisted"]):
            raise ValueError("This contact is on the Odoo email blacklist (opted out)")
        if partner and not partner["active"]:
            raise ValueError("This lead's contact is archived in Odoo")
        if partner and not partner["partner_share"]:
            raise ValueError("This lead's contact is a colleague (internal Odoo user), not a lead")

        ids = [i for i in lead["message_partner_ids"] if not partner or i != partner["id"]]
        followers = self._rows("res.partner", [("id", "in", ids)], ["name", "partner_share"], company_id,
                               len(ids)) if ids else []
        if len(followers) != len(ids) or any(f["partner_share"] for f in followers):
            raise ValueError("Someone outside the company follows this lead and would also get the message; "
                             "remove that follower in Odoo first")

        last = self._rows("mail.message", [("model", "=", "crm.lead"), ("res_id", "=", lead["id"]),
                                           ("message_type", "in", _CONVERSATION)], ["id"], company_id, 1, "id desc")
        pid = partner["id"] if partner else None
        state = [lead["id"], email, pid, sorted(ids), lead["write_date"], last[0]["id"] if last else None]
        name = partner["name"] if partner else lead["contact_name"]
        return Target(lead["id"], lead["name"], email, name or email, pid,
                      tuple(f["name"] for f in followers), hashlib.sha256(json.dumps(state).encode()).hexdigest())


class LeadSender(LeadReader):
    """Holds the sender credential. Never constructed by the MCP server."""

    def _ensure_read_only_credential(self) -> None:
        return  # this user has to be able to write to CRM

    def sender(self, company_id: int) -> str:
        """Name and address the email will come from. Also checks the login and the Odoo version."""
        try:
            version = str(self._proxy("common").version().get("server_version"))
        except Exception as exc:
            raise OdooError(f"Odoo request failed ({type(exc).__name__})") from None
        major = re.search(r"\d+", version)
        if not major or int(major.group()) < MIN_ODOO:
            raise OdooError(f"Odoo {MIN_ODOO} or later is required")
        users = self._rows("res.users", [("login", "=", self._login)], ["name", "email"], company_id, 1)
        if not users or not users[0]["email"]:
            raise OdooError("The Odoo sender user needs an email address")
        return f"{users[0]['name']} <{users[0]['email']}>"

    def send(self, company_id: int, target: Target, subject: str, body: str) -> int:
        """Post the message on the lead, which emails the contact. Returns the Odoo message id. Never retries."""
        ctx = {"allowed_company_ids": [company_id], "lang": "en_US"}
        pid = target.partner_id
        if pid is None:
            try:
                pid = self._execute("res.partner", "create", [{"name": target.contact_name, "email": target.email,
                                                               "company_id": company_id}], {"context": ctx})
            except Exception as exc:  # nothing has been emailed at this point, whatever went wrong
                raise NotSent(f"Could not create the contact in Odoo ({type(exc).__name__})") from None
        values = {"body": to_html(body), "body_is_html": True, "subject": subject, "message_type": "comment",
                  "subtype_xmlid": "mail.mt_comment", "partner_ids": [pid],
                  "email_add_signature": False,  # the email says what was approved, nothing more
                  "context": ctx}
        try:
            result = self._execute("crm.lead", "message_post", [[target.lead_id]], values)
        except (xmlrpc.client.Fault, OdooError) as exc:  # Odoo rolled the request back
            raise NotSent(f"Odoo refused the message ({type(exc).__name__})") from None
        except Exception as exc:
            raise OutcomeUnknown(type(exc).__name__) from None
        return result[0] if isinstance(result, list) else result

    def delivery(self, company_id: int, message_id: int, partner_id_email: str) -> str | None:
        """Odoo's delivery status for the contact: 'sent', 'exception', 'bounce', 'ready' ... or None if unreadable."""
        try:
            rows = self._rows("mail.notification", [("mail_message_id", "=", message_id),
                                                    ("notification_type", "=", "email"),
                                                    ("res_partner_id.email_normalized", "=", partner_id_email)],
                              ["notification_status"], company_id, 1)
        except OdooError:
            return None
        return rows[0]["notification_status"] if rows else None
