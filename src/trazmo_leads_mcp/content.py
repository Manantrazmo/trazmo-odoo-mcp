"""Validation and rendering of message text."""
import hashlib
import html
import json
import re
import unicodedata

MAX_SUBJECT = 150
MAX_BODY = 2000
_JOINERS = {"\u200c", "\u200d"}  # legitimate in Urdu/Persian text and emoji


def _hidden(ch: str) -> bool:
    """Control, bidi-override and invisible characters: they can make the approver see something else."""
    return unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cs", "Zl", "Zp") and ch not in _JOINERS


def clean(subject, body) -> tuple[str, str]:
    if not isinstance(subject, str) or not isinstance(body, str):
        raise ValueError("subject and body must be text")
    subject, body = subject.strip(), body.replace("\r\n", "\n").strip()
    if not subject or not body:
        raise ValueError("subject and body are required")
    if len(subject) > MAX_SUBJECT:
        raise ValueError(f"subject is longer than {MAX_SUBJECT} characters")
    if len(body) > MAX_BODY:
        raise ValueError(f"body is longer than {MAX_BODY} characters")
    if any(_hidden(c) for c in subject) or any(_hidden(c) for c in body if c != "\n"):
        raise ValueError("subject and body must be plain text without control or invisible characters")
    return subject, body


def printable(text) -> str:
    """Odoo-supplied text made safe for a terminal (no escape sequences, one line)."""
    return "".join("\ufffd" if _hidden(c) else c for c in str(text or ""))


def content_hash(company_id: int, lead_id: int, subject: str, body: str) -> str:
    return hashlib.sha256(json.dumps([company_id, lead_id, subject, body]).encode()).hexdigest()


def to_html(body: str) -> str:
    """Plain text -> HTML with everything escaped, so no markup in a draft is ever interpreted."""
    paras = [p for p in re.split(r"\n{2,}", body) if p.strip()]
    return "".join("<p>" + html.escape(p).replace("\n", "<br/>") + "</p>" for p in paras)
