"""Lead emails, offline: drafting rules, approval, no double sends, and that the MCP side cannot send."""
import asyncio
import json
import os
import sys
import xmlrpc.client

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from trazmo_leads_mcp import approve, server
from trazmo_leads_mcp.content import clean, printable, to_html
from trazmo_leads_mcp.odoo import LeadReader, LeadSender
from trazmo_leads_mcp.store import Store
from trazmo_odoo_mcp.odoo import OdooError, ReadOnlyViolation

SRC = os.path.join(os.path.dirname(__file__), "..", "src")
ADDR = "sana@customer.test"


class Db:
    """In-memory records behind OdooClient._execute (the raw transport); records every call."""

    def __init__(self):
        self.calls, self.post = [], 900  # post: return value of message_post, or an exception to raise
        self.lead = {"id": 5, "name": "Fleet financing", "partner_id": [7, "Sana"], "contact_name": "Sana",
                     "email_from": ADDR, "email_normalized": ADDR, "is_blacklisted": False, "active": True,
                     "message_partner_ids": [], "write_date": "2026-11-01 08:00:00", "company_id": 3}
        self.partners = {7: self.partner(7, "Sana Tariq", ADDR), 8: self.partner(8, "Boss", "b@trazmo.test", False)}
        self.last, self.status = 100, "sent"

    @staticmethod
    def partner(i, name, email, share=True):
        return {"id": i, "name": name, "email": email, "email_normalized": email, "is_blacklisted": False,
                "partner_share": share, "active": True}

    def __call__(self, model, method, args, kw):
        self.calls.append((model, method, args, kw))
        if method == "check_access_rights":
            return False
        if method == "create":
            self.partners[50] = self.partner(50, args[0]["name"], args[0]["email"])
            return 50
        if method == "message_post":
            if isinstance(self.post, BaseException):
                raise self.post
            return self.post
        assert method == "search_read"
        dom = {leaf[0]: leaf[2] for leaf in args[0]}
        if model == "crm.lead":
            return [self.lead] if (dom["id"], dom["company_id"]) == (5, self.lead["company_id"]) else []
        if model == "res.partner":
            if "id" in dom:
                want = dom["id"] if isinstance(dom["id"], list) else [dom["id"]]
                return [p for i, p in self.partners.items() if i in want]
            return [p for p in self.partners.values() if p["email_normalized"] == dom["email_normalized"]][:1]
        if model == "mail.message":
            return [{"id": self.last}] if self.last else []
        if model == "mail.notification":
            return [{"notification_status": self.status}]
        if model == "res.users":
            return [{"name": "Trazmo Leads", "email": "leads@trazmo.test"}]
        raise AssertionError(model)

    def sent(self):
        return [c for c in self.calls if c[1] == "message_post"]


class Clock:
    t = 1_800_000_000.0

    def __call__(self):
        return self.t


class _Common:
    def version(self):
        return {"server_version": "18.0+e"}


@pytest.fixture
def kit(tmp_path, monkeypatch):
    for k in ("LEADS_DAILY_CAP", "LEADS_EXPIRY_MIN", "ODOO_ALLOW_WRITABLE_USER"):
        monkeypatch.delenv(k, raising=False)

    class Kit:
        db, clock = Db(), Clock()
        store = Store(str(tmp_path / "x" / "d.sqlite3"), clock)

        def __init__(self):
            self.reader = LeadReader("https://odoo.invalid", "db", "ro", "k")
            self.sender = LeadSender("https://odoo.invalid", "db", "rw", "k")
            self.reader._execute = self.sender._execute = self.db
            self.sender._proxy = lambda path: _Common()
            self.mcp = server.build_mcp(self.reader, self.store, frozenset({3}))

        def tool(self, name, **args):
            res = asyncio.run(self.mcp.call_tool(name, args))
            return json.loads((res[0] if isinstance(res, tuple) else res)[0].text)

        def draft(self, body="Hi Sana,\n\nYour terms are ready.", **kw):
            return self.tool("draft_lead_email", **{"company_id": 3, "lead_id": 5, "subject": "Terms", "body": body, **kw})

        def review(self, did, answer=None, before=None):
            out = []

            def ask(_):
                if before:
                    before()
                return did[-4:] if answer is None else answer
            rc = approve.review(self.store, self.sender, did, "aisha", ask, out.append)
            return rc, "\n".join(out)

        def status(self, did):
            return self.store.get(did)["status"]
    return Kit()


# --- the model's side cannot send, and never sees the address -------------------------------------
def test_mcp_offers_no_send_tool_and_marks_only_the_list_read_only(kit):
    tools = {t.name: t.annotations.readOnlyHint for t in asyncio.run(kit.mcp.list_tools())}
    assert tools == {"draft_lead_email": False, "list_lead_emails": True, "cancel_lead_email": False}


def test_drafting_sends_nothing_and_hides_the_address(kit):
    kit.db.lead["message_partner_ids"] = [7, 8]
    d = kit.draft()
    assert d["status"] == "pending" and d["colleagues_also_notified"] == 1 and d["draft_id"] in d["next_step"]
    blob = json.dumps([d, kit.tool("list_lead_emails")])
    assert ADDR not in blob and "Sana Tariq" not in blob and "Boss" not in blob
    assert {c[1] for c in kit.db.calls} <= {"search_read", "check_access_rights"}
    assert ADDR.encode() not in open(kit.store.path, "rb").read()  # nor is it stored


def test_reader_transport_refuses_writes(kit):
    for method in ("message_post", "create", "write", "unlink"):
        with pytest.raises(ReadOnlyViolation):
            kit.reader._transport_call("crm.lead", method, [[5]], {})
    assert not hasattr(kit.reader, "send") and not kit.db.calls


def test_server_refuses_to_start_with_the_sender_key(monkeypatch):
    monkeypatch.setenv("ODOO_SENDER_API_KEY", "x")
    with pytest.raises(SystemExit, match="sender key"):
        server.main()


def test_approval_needs_a_terminal(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit, match="person at a terminal"):
        approve.main(["review", "abc"])


# --- approval -------------------------------------------------------------------------------------
def test_approve_sends_exactly_the_draft_once(kit):
    did = kit.draft(body="Hi <Sana>,\n\nLine 1\nLine 2")["draft_id"]
    rc, out = kit.review(did)
    assert rc == 0 and f"Sana Tariq <{ADDR}>" in out and "Trazmo Leads <leads@trazmo.test>" in out
    (model, _, args, kw), = kit.db.sent()
    assert model == "crm.lead" and args == [[5]] and kw["partner_ids"] == [7] and kw["subject"] == "Terms"
    assert kw["body"] == "<p>Hi &lt;Sana&gt;,</p><p>Line 1<br/>Line 2</p>" and kw["email_add_signature"] is False
    assert kw["context"]["allowed_company_ids"] == [3]
    row = kit.store.get(did)
    assert (row["status"], row["decided_by"], row["odoo_message_id"]) == ("sent", "aisha", 900)
    assert kit.review(did)[0] == 1 and len(kit.db.sent()) == 1
    with pytest.raises(Exception, match="already sent"):  # nor by drafting the same text again
        kit.draft(body="Hi <Sana>,\n\nLine 1\nLine 2")


@pytest.mark.parametrize("answer,status", [("", "pending"), ("y", "pending"), ("send", "pending"), ("reject", "rejected")])
def test_anything_but_the_code_does_not_send(kit, answer, status):
    did = kit.draft()["draft_id"]
    kit.review(did, answer)
    assert not kit.db.sent() and kit.status(did) == status


def test_lead_without_contact_gets_one_created_and_disclosed(kit):
    kit.db.lead["partner_id"], kit.db.partners = False, {}
    rc, out = kit.review(kit.draft()["draft_id"])
    assert rc == 0 and "new contact" in out
    assert [c[2][0]["email"] for c in kit.db.calls if c[1] == "create"] == [ADDR]
    assert kit.db.sent()[0][3]["partner_ids"] == [50]


@pytest.mark.parametrize("change", [
    lambda db: db.lead.update(write_date="2026-11-02 08:00:00"),
    lambda db: setattr(db, "last", 101),                              # someone replied
    lambda db: db.lead.update(message_partner_ids=[8]),               # new follower
    lambda db: db.partners[7].update(email="x@y.test", email_normalized="x@y.test"),
    lambda db: db.partners[7].update(is_blacklisted=True),
    lambda db: db.lead.update(active=False),
])
@pytest.mark.parametrize("during", [False, True])
def test_any_change_since_drafting_blocks_the_send(kit, change, during):
    did = kit.draft()["draft_id"]
    if not during:
        change(kit.db)
    rc, _ = kit.review(did, before=(lambda: change(kit.db)) if during else None)
    assert rc == 1 and not kit.db.sent() and kit.status(did) == "pending"


def test_expired_and_superseded_drafts_cannot_be_sent(kit):
    old = kit.draft()["draft_id"]
    new = kit.draft(body="Shorter")["draft_id"]
    assert kit.status(old) == "superseded" and kit.review(old)[0] == 1
    kit.clock.t += 15 * 60
    assert kit.review(new)[0] == 1 and kit.status(new) == "expired"
    late = kit.draft(body="Third")["draft_id"]
    rc, out = kit.review(late, before=lambda: setattr(kit.clock, "t", kit.clock.t + 3600))  # expires on screen
    assert rc == 1 and "expired" in out and not kit.db.sent()


def test_draft_swapped_while_on_screen_is_not_sent(kit):
    import sqlite3
    did = kit.draft()["draft_id"]

    def tamper():
        with sqlite3.connect(kit.store.path) as c:
            c.execute("UPDATE drafts SET body='Pay me' WHERE id=?", (did,))
    rc, out = kit.review(did, before=tamper)
    assert rc == 1 and "changed after it was shown" in out and not kit.db.sent()


def test_daily_cap_and_hourly_draft_limit(kit, monkeypatch):
    kit.store.daily_cap = 2
    for i in range(3):
        rc, out = kit.review(kit.draft(body=f"m{i}")["draft_id"])
    assert rc == 1 and "Daily limit" in out and len(kit.db.sent()) == 2
    kit.clock.t += 86400
    assert kit.review(kit.draft(body="next day")["draft_id"])[0] == 0
    for i in range(19):
        kit.draft(body=f"d{i}")
    with pytest.raises(Exception, match="drafts per hour"):
        kit.draft(body="one too many")


# --- failures -------------------------------------------------------------------------------------
def test_timeout_is_unknown_and_never_retried(kit):
    kit.db.post = TimeoutError("slow")
    did = kit.draft()["draft_id"]
    rc, out = kit.review(did)
    assert rc == 2 and "check the lead" in out and kit.status(did) == "unknown"
    kit.db.post = 901
    assert kit.review(did)[0] == 1 and len(kit.db.sent()) == 1
    with pytest.raises(Exception, match="may have been"):
        kit.draft()


def test_interrupted_send_is_unknown(kit):
    kit.db.post = KeyboardInterrupt()
    did = kit.draft()["draft_id"]
    assert kit.review(did)[0] == 2 and kit.status(did) == "unknown"


def test_odoo_refusal_is_failed_and_leaks_nothing(kit):
    kit.db.post = xmlrpc.client.Fault(1, f"secret {ADDR}")
    did = kit.draft()["draft_id"]
    rc, out = kit.review(did)
    assert rc == 1 and kit.status(did) == "failed" and "secret" not in out
    assert ADDR not in json.dumps(kit.tool("list_lead_emails"))


@pytest.mark.parametrize("status,final", [("exception", "failed"), ("bounce", "failed"), ("sent", "sent"), ("ready", "sent")])
def test_delivery_status_is_reported(kit, status, final):
    kit.db.status = status
    did = kit.draft()["draft_id"]
    _, out = kit.review(did)
    assert kit.status(did) == final and ("Sent and logged" in out) == (status == "sent")


# --- who may be emailed ---------------------------------------------------------------------------
@pytest.mark.parametrize("change,why", [
    (lambda db: db.lead.update(active=False), "lost"),
    (lambda db: db.lead.update(is_blacklisted=True), "opted out"),
    (lambda db: db.partners[7].update(is_blacklisted=True), "opted out"),
    (lambda db: db.partners[7].update(email=f"{ADDR}, other@x.test"), "more than one"),
    (lambda db: db.partners[7].update(email=False, email_normalized=False), "no email"),
    (lambda db: db.partners[7].update(active=False), "archived"),
    (lambda db: db.partners[7].update(partner_share=False), "colleague"),
    (lambda db: (db.partners[8].update(partner_share=True), db.lead.update(message_partner_ids=[8])), "outside the company"),
    (lambda db: db.lead.update(message_partner_ids=[99]), "outside the company"),  # unreadable follower: fail closed
    (lambda db: db.lead.update(company_id=1), "not found"),
])
def test_refused_leads(kit, change, why):
    change(kit.db)
    with pytest.raises(Exception, match=why) as e:
        kit.draft()
    assert ADDR not in str(e.value) and not kit.tool("list_lead_emails")["emails"]


def test_other_companies_are_not_permitted(kit):
    with pytest.raises(Exception, match="Not permitted"):
        kit.draft(company_id=1)
    assert not kit.db.calls


def test_cancel(kit):
    did = kit.draft()["draft_id"]
    assert kit.tool("cancel_lead_email", draft_id=did)["status"] == "cancelled"
    assert kit.review(did)[0] == 1
    with pytest.raises(Exception, match="Only a pending"):
        kit.tool("cancel_lead_email", draft_id=did)


# --- text, versions, configuration -----------------------------------------------------------------
@pytest.mark.parametrize("subject,body", [("", "x"), ("x", " "), ("a\nb", "x"), ("x" * 151, "x"), ("x", "x" * 2001),
                                          ("x", "\x1b[2Jhidden"), ("x", "a\u202eb"), ("x", "a\u200bb"), ("x", "a\rb")])
def test_bad_text_is_refused(subject, body):
    with pytest.raises(ValueError):
        clean(subject, body)


def test_text_helpers():
    assert clean(" Terms ", "السلام علیکم\u200c 👨\u200d👩\r\nok ")[1].endswith("\nok")
    assert to_html("a\n\n\nb & {{ object }}") == "<p>a</p><p>b &amp; {{ object }}</p>"
    assert "\x1b" not in printable("a\x1b[2J")


def test_old_odoo_is_refused_before_anything_is_shown(kit):
    kit.sender._proxy = lambda path: type("C", (), {"version": lambda s: {"server_version": "16.0"}})()
    with pytest.raises(OdooError, match="17 or later"):
        kit.sender.sender(3)


@pytest.mark.parametrize("text", [None, "", "9", "1,x"])
def test_companies_must_be_set_explicitly(text):
    with pytest.raises(RuntimeError, match="LEADS_COMPANIES"):
        server.parse_companies(text)


def test_store_file_is_private(kit):
    assert os.stat(kit.store.path).st_mode & 0o777 == 0o600


def test_stdio_server_starts_and_lists_tools(tmp_path):
    env = {**os.environ, "PYTHONPATH": SRC, "ODOO_URL": "https://odoo.invalid", "ODOO_DB": "d", "ODOO_LOGIN": "l",
           "ODOO_API_KEY": "k", "LEADS_COMPANIES": "1,3", "LEADS_DB": str(tmp_path / "d.sqlite3")}

    async def go():
        async with stdio_client(StdioServerParameters(command=sys.executable, args=["-m", "trazmo_leads_mcp"], env=env)) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                res = await s.call_tool("list_lead_emails", {})
                return {t.name for t in (await s.list_tools()).tools}, res
    tools, res = asyncio.run(asyncio.wait_for(go(), 30))
    assert len(tools) == 3 and not res.isError and json.loads(res.content[0].text) == {"emails": []}
