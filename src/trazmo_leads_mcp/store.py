"""Drafts and their outcomes, in a local SQLite file outside the repo.

pending -> sending -> sent | failed | unknown      (only the approval command moves a draft past pending)
pending -> rejected | cancelled | superseded | expired
'sending' is committed BEFORE Odoo is called and nothing ever leaves it for pending again, so a crash or a
timeout can never lead to a second send.
"""
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from .content import content_hash

HOURLY_DRAFTS = 20
_IN = "('sending', 'sent', 'unknown')"  # may have reached the lead: counts towards the cap, blocks repeats
_SCHEMA = """CREATE TABLE IF NOT EXISTS drafts (
  id TEXT PRIMARY KEY, company_id INTEGER NOT NULL, lead_id INTEGER NOT NULL, lead_name TEXT NOT NULL,
  subject TEXT NOT NULL, body TEXT NOT NULL, content_hash TEXT NOT NULL, snapshot TEXT NOT NULL,
  status TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  decided_at REAL, decided_by TEXT, odoo_message_id INTEGER, detail TEXT)"""


def default_path() -> str:
    return os.environ.get("LEADS_DB") or os.path.expanduser("~/.config/trazmo-leads-mcp/drafts.sqlite3")


def _positive(name: str, default: int) -> int:
    n = int(os.environ.get(name, default))
    if n < 1:
        raise ValueError(f"{name} must be at least 1")
    return n


class Store:
    def __init__(self, path: str | None = None, now=time.time):
        self.path, self.now = path or default_path(), now
        self.expiry_s = _positive("LEADS_EXPIRY_MIN", 15) * 60
        self.daily_cap = _positive("LEADS_DAILY_CAP", 20)
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, mode=0o700, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        os.chmod(self.path, 0o600)
        with self._tx() as db:
            db.execute(_SCHEMA)

    @contextmanager
    def _tx(self):
        """One immediate (write-locked) transaction; also expires old drafts so no caller sees a stale one."""
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='drafts'").fetchone():
                db.execute("UPDATE drafts SET status='expired' WHERE status='pending' AND expires_at <= ?",
                           (self.now(),))
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def _day_start(self) -> float:
        tz = ZoneInfo(os.environ.get("REPORT_TZ", "Asia/Karachi"))
        return datetime.fromtimestamp(self.now(), tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def create(self, company_id: int, lead_id: int, lead_name: str, subject: str, body: str, snapshot: str) -> dict:
        h, now = content_hash(company_id, lead_id, subject, body), self.now()
        with self._tx() as db:
            if db.execute(f"SELECT 1 FROM drafts WHERE content_hash=? AND status IN {_IN}", (h,)).fetchone():
                raise ValueError("This exact message was already sent (or may have been) to this lead")
            same = db.execute("SELECT * FROM drafts WHERE content_hash=? AND snapshot=? AND status='pending'",
                              (h, snapshot)).fetchone()
            if same:
                return dict(same)
            n = db.execute("SELECT COUNT(*) FROM drafts WHERE created_at > ?", (now - 3600,)).fetchone()[0]
            if n >= HOURLY_DRAFTS:
                raise ValueError(f"Limit reached: {HOURLY_DRAFTS} drafts per hour")
            # One open draft per lead: a rewrite replaces the previous one.
            db.execute("UPDATE drafts SET status='superseded' WHERE company_id=? AND lead_id=? AND status='pending'",
                       (company_id, lead_id))
            did = secrets.token_hex(6)
            db.execute("INSERT INTO drafts (id, company_id, lead_id, lead_name, subject, body, content_hash, snapshot,"
                       " status, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,'pending',?,?)",
                       (did, company_id, lead_id, lead_name, subject, body, h, snapshot, now, now + self.expiry_s))
            return dict(db.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone())

    def get(self, draft_id: str) -> dict | None:
        with self._tx() as db:
            r = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            return dict(r) if r else None

    def recent(self, companies, status: str | None = None, limit: int = 50) -> list[dict]:
        ids = sorted(companies)
        q = f"SELECT * FROM drafts WHERE company_id IN ({','.join('?' * len(ids))})"
        with self._tx() as db:
            rows = db.execute(q + (" AND status=?" if status else "") + " ORDER BY created_at DESC LIMIT ?",
                              (*ids, *([status] if status else []), limit)).fetchall()
            return [dict(r) for r in rows]

    def last_sent(self, company_id: int, lead_id: int) -> float | None:
        with self._tx() as db:
            return db.execute(f"SELECT MAX(decided_at) FROM drafts WHERE company_id=? AND lead_id=? AND status IN {_IN}",
                              (company_id, lead_id)).fetchone()[0]

    def close(self, draft_id: str, status: str, by: str) -> bool:
        """Reject or cancel. Only a pending draft can be closed."""
        assert status in ("rejected", "cancelled")
        with self._tx() as db:
            return db.execute("UPDATE drafts SET status=?, decided_at=?, decided_by=? WHERE id=? AND status='pending'",
                              (status, self.now(), by, draft_id)).rowcount == 1

    def claim(self, draft: dict, approver: str) -> None:
        """Atomically reserve this draft for one send, or raise. `draft` is exactly what the approver was shown."""
        with self._tx() as db:
            r = db.execute("SELECT * FROM drafts WHERE id=?", (draft["id"],)).fetchone()
            if r is None or r["status"] != "pending":
                raise ValueError(f"This draft is no longer pending ({r['status'] if r else 'missing'})")
            if any(r[k] != draft[k] for k in ("company_id", "lead_id", "subject", "body", "snapshot")):
                raise ValueError("This draft changed after it was shown; nothing was sent")
            h = content_hash(r["company_id"], r["lead_id"], r["subject"], r["body"])
            if db.execute(f"SELECT 1 FROM drafts WHERE content_hash=? AND status IN {_IN}", (h,)).fetchone():
                raise ValueError("This exact message was already sent (or may have been) to this lead")
            used = db.execute(f"SELECT COUNT(*) FROM drafts WHERE status IN {_IN} AND decided_at >= ?",
                              (self._day_start(),)).fetchone()[0]
            if used >= self.daily_cap:
                raise ValueError(f"Daily limit reached ({self.daily_cap} emails)")
            db.execute("UPDATE drafts SET status='sending', content_hash=?, decided_at=?, decided_by=? WHERE id=?",
                       (h, self.now(), approver, draft["id"]))

    def finish(self, draft_id: str, status: str, message_id: int | None = None, detail: str | None = None) -> None:
        assert status in ("sent", "failed", "unknown")
        with self._tx() as db:
            db.execute("UPDATE drafts SET status=?, odoo_message_id=?, detail=? WHERE id=? AND status='sending'",
                       (status, message_id, detail, draft_id))
