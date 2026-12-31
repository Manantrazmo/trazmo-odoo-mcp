"""Draft -> approve -> email, against a REAL Odoo with a local SMTP sink. No mocks.

Skipped unless LEADS_LIVE_ODOO=http://localhost:<port>/<database> points at a disposable local Odoo (17+) with the
crm app installed and admin/admin as login. Localhost only, so it can never touch staging or production.
"""
import email
import email.policy
import os
import socketserver
import threading
import time
import uuid
import xmlrpc.client

import pytest

from trazmo_leads_mcp import approve
from trazmo_leads_mcp.odoo import LeadReader, LeadSender
from trazmo_leads_mcp.store import Store
from trazmo_odoo_mcp import odoo as base

TARGET = os.environ.get("LEADS_LIVE_ODOO", "")
pytestmark = pytest.mark.skipif(not TARGET, reason="LEADS_LIVE_ODOO not set")


class Sink(socketserver.StreamRequestHandler):
    """Just enough SMTP to accept mail and keep it."""
    def handle(self):
        say = lambda s: self.wfile.write(s.encode() + b"\r\n")  # noqa: E731
        say("220 sink")
        rcpt = []
        while line := self.rfile.readline():
            verb = line.strip().upper()
            if verb.startswith(b"RCPT TO"):
                rcpt.append(line.decode().split("<")[1].split(">")[0])
                say("250 ok")
            elif verb == b"DATA":
                say("354 go")
                data = b""
                while (part := self.rfile.readline()) != b".\r\n":
                    data += part
                self.server.mails.append((rcpt, email.message_from_bytes(data, policy=email.policy.default)))
                rcpt = []
                say("250 ok")
            elif verb == b"QUIT":
                return say("221 bye")
            else:
                say("250 ok")


class Env:
    def __init__(self):
        self.url, self.db = TARGET.rsplit("/", 1)
        assert self.url.split("://")[1].split(":")[0] in ("localhost", "127.0.0.1")
        self.obj = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/object", allow_none=True)
        self.common = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/common", allow_none=True)
        self.uid = self.common.authenticate(self.db, "admin", "admin", {})
        self.tag = uuid.uuid4().hex[:6]
        self.sink = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Sink)
        self.sink.mails, self.sink.daemon_threads = [], True
        threading.Thread(target=self.sink.serve_forever, daemon=True).start()
        self("ir.mail_server", "write", self("ir.mail_server", "search", []), {"active": False})
        self("ir.mail_server", "create", {"name": "sink", "smtp_host": "127.0.0.1",
                                          "smtp_port": self.sink.server_address[1], "smtp_encryption": "none"})
        self.group_field = "group_ids" if "group_ids" in self("res.users", "fields_get", []) else "groups_id"
        g = self("res.groups", "create", {"name": f"CRM read only {self.tag}"})
        for model in ("crm.lead", "crm.stage", "crm.team"):
            mid = self("ir.model", "search", [("model", "=", model)])[0]
            self("ir.model.access", "create", {"name": "ro", "model_id": mid, "group_id": g, "perm_read": True})
        self.ro = self.user("reader", [self.ref("base", "group_user"), g])
        self.rw = self.user("sender", [self.ref("sales_team", "group_sale_salesman_all_leads")])

    def __call__(self, model, method, *args, **kw):
        return self.obj.execute_kw(self.db, self.uid, "admin", model, method, list(args), kw)

    def ref(self, module, name):
        return self("ir.model.data", "search_read", [("module", "=", module), ("name", "=", name)], ["res_id"])[0]["res_id"]

    def user(self, name, groups):
        login = f"{name}.{self.tag}@trazmo.test"
        self("res.users", "create", {"name": f"Trazmo {name}", "login": login, "email": login, "password": "Pw-12345678",
                                     self.group_field: [(6, 0, groups)]})
        return login

    def lead(self, **kw):
        addr = f"lead.{uuid.uuid4().hex[:8]}@customer.test"
        vals = {"name": "Fleet financing", "contact_name": "Sana Tariq", "email_from": addr, "type": "opportunity",
                "company_id": 1, "user_id": False, **kw}
        # Without this context the creator would follow the lead and get a copy too.
        return self("crm.lead", "create", vals, context={"mail_create_nosubscribe": True}), addr


@pytest.fixture(scope="module")
def odoo():
    e = Env()
    yield e
    e.sink.shutdown()


@pytest.fixture
def kit(odoo, tmp_path, monkeypatch):
    # Probe every production model this Odoo has. Install hr_holidays, project, sale, account and mass_mailing too for
    # a realistic check: they decide what an ordinary internal user can write.
    monkeypatch.setattr(base, "MODELS", {m: s for m, s in base.MODELS.items()
                                         if odoo("ir.model", "search_count", [("model", "=", m)])})
    monkeypatch.delenv("ODOO_ALLOW_WRITABLE_USER", raising=False)
    store = Store(str(tmp_path / "d.sqlite3"))
    reader = LeadReader(odoo.url, odoo.db, odoo.ro, "Pw-12345678")
    sender = LeadSender(odoo.url, odoo.db, odoo.rw, "Pw-12345678")
    odoo.sink.mails.clear()

    def draft(lead, subject="Your financing request", body="Hi Sana,\n\nTerms are <b>ready</b> & attached.\nTrazmo"):
        t = reader.target(1, lead)
        return store.create(1, lead, t.lead_name, subject, body, t.snapshot)["id"]

    def review(did, answer=None):
        out = []
        rc = approve.review(store, sender, did, "tester", ask=lambda _: answer or did[-4:], out=out.append)
        return rc, "\n".join(out)

    return store, reader, sender, draft, review


def mails(odoo, n):
    for _ in range(50):
        if len(odoo.sink.mails) >= n:
            break
        time.sleep(0.1)
    time.sleep(0.3)  # would reveal an extra one
    return odoo.sink.mails


def test_new_lead_gets_exactly_the_approved_email_once(odoo, kit):
    store, _, _, draft, review = kit
    lead, addr = odoo.lead()
    did = draft(lead)
    assert not odoo.sink.mails  # drafting sends nothing
    rc, out = review(did)
    print(out)
    assert rc == 0 and addr in out and "Sent and logged" in out
    got = mails(odoo, 1)
    assert [r for r, _ in got] == [[addr]]
    msg = got[0][1]
    assert msg["Subject"] == "Your financing request" and odoo.rw in msg["From"]
    text = msg.get_body(("html",)).get_content()
    print(msg["From"], msg["Reply-To"], text)
    assert "&lt;b&gt;ready&lt;/b&gt; &amp; attached" in text  # shown literally, never interpreted
    row = store.get(did)
    assert row["status"] == "sent" and row["decided_by"] == "tester"
    m = odoo("mail.message", "read", [row["odoo_message_id"]], ["model", "res_id"])[0]
    assert (m["model"], m["res_id"]) == ("crm.lead", lead)
    assert odoo("crm.lead", "read", [lead], ["partner_id"])[0]["partner_id"]  # contact created and linked
    assert review(did)[0] == 1 and len(mails(odoo, 1)) == 1  # approving again does nothing


def test_colleague_followers_are_shown_and_existing_contact_is_used(odoo, kit):
    _, _, _, draft, review = kit
    lead, addr = odoo.lead()
    pid = odoo("res.partner", "create", {"name": "Sana T", "email": addr})
    boss = odoo("res.users", "search_read", [("login", "=", odoo.ro)], ["partner_id"])[0]["partner_id"][0]
    odoo("crm.lead", "message_subscribe", [lead], [boss])
    rc, out = review(draft(lead))
    assert rc == 0 and "Trazmo reader" in out and "new contact" not in out
    assert sorted(r[0] for r, _ in mails(odoo, 2)) == sorted([addr, odoo.ro])
    assert odoo("crm.lead", "read", [lead], ["partner_id"])[0]["partner_id"][0] == pid


def test_blacklisted_outside_follower_and_lost_are_refused(odoo, kit):
    _, reader, _, _, _ = kit
    lead, addr = odoo.lead()
    odoo("mail.blacklist", "create", {"email": addr})
    with pytest.raises(ValueError, match="blacklist"):
        reader.target(1, lead)
    lead, _ = odoo.lead()
    out = odoo("res.partner", "create", {"name": "Rival", "email": "rival@else.test"})
    odoo("crm.lead", "message_subscribe", [lead], [out])
    with pytest.raises(ValueError, match="outside the company"):
        reader.target(1, lead)
    lead, _ = odoo.lead(active=False)
    with pytest.raises(ValueError, match="lost"):
        reader.target(1, lead)


def test_blacklisted_after_drafting_or_new_reply_blocks_the_send(odoo, kit):
    _, _, _, draft, review = kit
    lead, addr = odoo.lead()
    did = draft(lead)
    odoo("mail.blacklist", "create", {"email": addr})
    rc, out = review(did)
    assert rc == 1 and "blacklist" in out
    lead, _ = odoo.lead()
    did = draft(lead)
    odoo("crm.lead", "message_post", [lead], body="They replied", message_type="comment")
    rc, out = review(did)
    assert rc == 1 and "lead changed" in out and not odoo.sink.mails


def test_dead_mail_server_is_reported_as_failed(odoo, kit):
    store, _, _, draft, review = kit
    lead, _ = odoo.lead()
    did = draft(lead)
    sid = odoo("ir.mail_server", "search", [])
    port = odoo("ir.mail_server", "read", sid, ["smtp_port"])[0]["smtp_port"]
    odoo("ir.mail_server", "write", sid, {"smtp_port": 1})
    try:
        rc, out = review(did)
    finally:
        odoo("ir.mail_server", "write", sid, {"smtp_port": port})
    print(out)
    assert rc == 1 and store.get(did)["status"] == "failed"


def test_reader_credential_cannot_send_and_writable_credential_is_refused(odoo, kit):
    lead, _ = odoo.lead()
    ro = LeadReader(odoo.url, odoo.db, odoo.ro, "Pw-12345678")
    with pytest.raises(xmlrpc.client.Fault):  # Odoo itself refuses, whatever the code does
        ro._execute("crm.lead", "message_post", [[lead]], {"body": "x"})
    with pytest.raises(base.OdooError, match="can write"):
        LeadReader(odoo.url, odoo.db, odoo.rw, "Pw-12345678").target(1, lead)
