"""Tool logic. Pure functions of (OdooClient, company_id, today); aggregation is server-side."""
import calendar
import html
import os
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import COMPANIES
from .odoo import OdooClient

EXPENSE_TYPES = ["expense", "expense_direct_cost", "expense_depreciation"]
INCOME_TYPES = ["income", "income_other"]
POSTED_LINE = [("parent_state", "=", "posted")]
MIN_PEOPLE_GROUP = 3  # never disclose an aggregate of fewer people
STAFF_LABEL = "Staff & individual reimbursements ({n} people, aggregated)"


# ---- helpers --------------------------------------------------------------
def company(company_id: int) -> dict:
    if company_id not in COMPANIES:
        raise ValueError(f"Unknown company_id. Valid: {sorted(COMPANIES)}")
    return COMPANIES[company_id]


def r2(x) -> float:
    return round(float(x or 0), 2)


def _name(v):
    """many2one read value [id, name] / False -> name."""
    return v[1] if isinstance(v, (list, tuple)) and len(v) > 1 else None


def _id(v):
    return v[0] if isinstance(v, (list, tuple)) and v else None


def first_of_month(d: date, back: int = 0) -> date:
    y, m = d.year, d.month - back
    while m <= 0:
        m += 12
        y -= 1
    return date(y, m, 1)


def same_day_prior_year(d: date) -> date:
    try:
        return d.replace(year=d.year - 1)
    except ValueError:  # 29 Feb
        return d.replace(year=d.year - 1, day=28)


def resolve_partners(c: OdooClient, ids: list[int]) -> dict[int, dict]:
    """partner id -> {'key', 'name', 'individual'}. Child contacts roll up to their parent company."""
    out: dict[int, dict] = {}
    if not ids:
        return out
    rows = c.search_read("res.partner", [("id", "in", sorted(set(ids)))],
                         ["id", "name", "is_company", "parent_id"])
    by_id = {r["id"]: r for r in rows}
    parent_ids = sorted({_id(r["parent_id"]) for r in rows if _id(r["parent_id"])} - set(by_id))
    if parent_ids:
        for r in c.search_read("res.partner", [("id", "in", parent_ids)],
                               ["id", "name", "is_company", "parent_id"]):
            by_id[r["id"]] = r
    for pid in ids:
        r = by_id.get(pid)
        if not r:
            out[pid] = {"key": ("unknown", pid), "name": None, "individual": True}
            continue
        parent = by_id.get(_id(r["parent_id"])) if _id(r["parent_id"]) else None
        if parent and parent["is_company"]:
            out[pid] = {"key": ("p", parent["id"]), "name": parent["name"], "individual": False}
        elif r["is_company"]:
            out[pid] = {"key": ("p", r["id"]), "name": r["name"], "individual": False}
        else:
            out[pid] = {"key": ("p", r["id"]), "name": None, "individual": True}
    return out


def _group_sum(rows: list[dict], key: str) -> float:
    return sum(float(r.get(key) or 0) for r in rows)


# ---- 1 ---------------------------------------------------------------------
def list_companies() -> dict:
    return {"companies": list(COMPANIES.values())}


# ---- 2 ---------------------------------------------------------------------
def invoice_summary(c: OdooClient, company_id: int, today: date) -> dict:
    co = company(company_id)
    base = [("move_type", "in", ["out_invoice", "in_invoice"]), ("state", "=", "posted")]
    groups = c.read_group("account.move", base, ["amount_total_signed:sum", "amount_residual_signed:sum"],
                          ["move_type"], company_id)
    by_type = {g["move_type"]: g for g in groups}

    def side(t):
        g = by_type.get(t, {})
        return {"count": int(g.get("__count", 0)),
                "total": r2(abs(g.get("amount_total_signed", 0))),
                "outstanding": r2(abs(g.get("amount_residual_signed", 0)))}

    ar, ap = side("out_invoice"), side("in_invoice")

    d = lambda n: (today - timedelta(days=n)).isoformat()  # noqa: E731
    buckets = {
        "current": ["|", ("invoice_date_due", ">=", today.isoformat()), ("invoice_date_due", "=", False)],
        "1-30": [("invoice_date_due", "<", today.isoformat()), ("invoice_date_due", ">=", d(30))],
        "31-60": [("invoice_date_due", "<", d(30)), ("invoice_date_due", ">=", d(60))],
        "61-90": [("invoice_date_due", "<", d(60)), ("invoice_date_due", ">=", d(90))],
        "90+": [("invoice_date_due", "<", d(90))],
    }
    aging = {"ar": {}, "ap": {}}
    for label, dom in buckets.items():
        rows = c.read_group("account.move", base + [("amount_residual", ">", 0)] + dom,
                            ["amount_residual_signed:sum"], ["move_type"], company_id)
        m = {g["move_type"]: g for g in rows}
        for key, t in (("ar", "out_invoice"), ("ap", "in_invoice")):
            g = m.get(t, {})
            aging[key][label] = {"amount": r2(abs(g.get("amount_residual_signed", 0))),
                                 "count": int(g.get("__count", 0))}

    def top(t):
        rows = c.search_read("account.move", base + [("move_type", "=", t), ("amount_residual", ">", 0)],
                             ["name", "partner_id", "invoice_date_due", "amount_residual_signed"],
                             company_id, order="amount_residual desc", limit=5)
        pmap = resolve_partners(c, [_id(r["partner_id"]) for r in rows if _id(r["partner_id"])])
        items = []
        for r in rows:
            p = pmap.get(_id(r["partner_id"]))
            items.append({
                "reference": r["name"],
                "partner": "Individual (name withheld)" if (p and p["individual"]) else (p["name"] if p else None),
                "due_date": r["invoice_date_due"] or None,
                "residual": r2(abs(r["amount_residual_signed"])),
            })
        return items

    return {"company": co, "as_of": today.isoformat(), "currency": co["currency"],
            "receivable": ar, "payable": ap, "aging": aging,
            "top_open_receivables": top("out_invoice"), "top_open_payables": top("in_invoice")}


# ---- 3 ---------------------------------------------------------------------
def cash_positions(c: OdooClient, company_id: int, today: date) -> dict:
    co = company(company_id)
    journals = c.search_read("account.journal", [("type", "in", ["bank", "cash"])],
                             ["name", "type", "default_account_id", "currency_id"], company_id)
    acc_ids = [_id(j["default_account_id"]) for j in journals if _id(j["default_account_id"])]
    sums = {}
    if acc_ids:
        rows = c.read_group("account.move.line", POSTED_LINE + [("account_id", "in", acc_ids)],
                            ["balance:sum"], ["account_id"], company_id)
        sums = {_id(g["account_id"]): g.get("balance", 0) for g in rows}
    out = [{"journal": j["name"], "type": j["type"],
            "balance": r2(sums.get(_id(j["default_account_id"]), 0))} for j in journals]
    return {"company": co, "as_of": today.isoformat(), "currency": co["currency"], "journals": out,
            "total": r2(sum(x["balance"] for x in out))}


# ---- 4 ---------------------------------------------------------------------
def cash_flow_by_month(c: OdooClient, company_id: int, today: date, months: int = 6) -> dict:
    co = company(company_id)
    months = max(1, min(int(months), 24))
    out = []
    for back in range(months - 1, -1, -1):
        start = first_of_month(today, back)
        end = date(start.year, start.month, calendar.monthrange(start.year, start.month)[1])
        dom = POSTED_LINE + [("account_id.account_type", "=", "asset_cash"),
                             ("date", ">=", start.isoformat()), ("date", "<=", end.isoformat())]
        rows = c.read_group("account.move.line", dom, ["debit:sum", "credit:sum", "balance:sum"],
                            ["company_id"], company_id)
        out.append({"month": start.strftime("%Y-%m"),
                    "inflow": r2(_group_sum(rows, "debit")), "outflow": r2(_group_sum(rows, "credit")),
                    "net": r2(_group_sum(rows, "balance")),
                    "partial": (start.year, start.month) == (today.year, today.month)})
    return {"company": co, "currency": co["currency"], "months": out}


# ---- 5 ---------------------------------------------------------------------
def _pl(c, company_id, types, start: date, end: date, sign: int, with_accounts=False):
    dom = POSTED_LINE + [("account_id.account_type", "in", types),
                         ("date", ">=", start.isoformat()), ("date", "<=", end.isoformat())]
    rows = c.read_group("account.move.line", dom, ["balance:sum"], ["account_id"], company_id)
    items = [(_name(g["account_id"]) or "Unknown", sign * float(g.get("balance") or 0)) for g in rows]
    total = r2(sum(v for _, v in items))
    if not with_accounts:
        return total
    top = sorted(items, key=lambda kv: abs(kv[1]), reverse=True)[:8]
    return total, [{"account": n, "amount": r2(v)} for n, v in top]


def ytd_mtd(c: OdooClient, company_id: int, today: date) -> dict:
    co = company(company_id)
    ytd_s, mtd_s = date(today.year, 1, 1), today.replace(day=1)
    py_s, py_e = date(today.year - 1, 1, 1), same_day_prior_year(today)
    pm_s = first_of_month(today, 1)
    pm_last = calendar.monthrange(pm_s.year, pm_s.month)[1]
    pm_e = pm_s.replace(day=min(today.day, pm_last))  # same elapsed days in prior month

    res = {}
    for kind, types, sign in (("income", INCOME_TYPES, -1), ("expense", EXPENSE_TYPES, 1)):
        ytd, top = _pl(c, company_id, types, ytd_s, today, sign, True)
        res[kind] = {
            "ytd": ytd, "mtd": _pl(c, company_id, types, mtd_s, today, sign),
            "prior_year_ytd": _pl(c, company_id, types, py_s, py_e, sign),
            "prior_month_same_days": _pl(c, company_id, types, pm_s, pm_e, sign),
            "top_accounts_ytd": top,
        }
    net = {k: r2(res["income"][k] - res["expense"][k])
           for k in ("ytd", "mtd", "prior_year_ytd", "prior_month_same_days")}
    return {"company": co, "currency": co["currency"], "basis": "P&L, posted entries",
            "as_of": today.isoformat(),
            "comparison_windows": {"prior_year_ytd": f"{py_s}..{py_e}", "prior_month_same_days": f"{pm_s}..{pm_e}"},
            **res, "net": net}


# ---- 6 ---------------------------------------------------------------------
def partner_rollup(rows: list[dict], pmap: dict, key: str, other_label: str, top_n: int):
    """Group read_group rows by partner. Companies are listed by name (top_n + Other); individuals are
    never named: they are aggregated (>= MIN_PEOPLE_GROUP people) or merged into Other / suppressed."""
    named: dict = {}
    people: set = set()
    people_total = no_partner = 0.0
    for g in rows:
        pid, amt = _id(g["partner_id"]), float(g.get("balance") or 0)
        if pid is None:
            no_partner += amt
            continue
        p = pmap[pid]
        if p["individual"]:
            people.add(p["key"])
            people_total += amt
        else:
            named[p["key"]] = (p["name"], named.get(p["key"], (None, 0.0))[1] + amt)
    ranked = sorted(named.values(), key=lambda kv: abs(kv[1]), reverse=True)
    out = [{key: n, "amount": r2(v)} for n, v in ranked[:top_n]]
    other, other_count = sum(v for _, v in ranked[top_n:]), max(0, len(ranked) - top_n)
    suppress = False
    if 0 < len(people) < MIN_PEOPLE_GROUP:  # too few people to show or merge on their own
        other, other_count = other + people_total, other_count + len(people)
        people, people_total = set(), 0.0
        while other_count < MIN_PEOPLE_GROUP and out:  # pull the smallest named entries into "Other"
            last = out.pop()
            other, other_count = other + last["amount"], other_count + 1
        suppress = other_count < MIN_PEOPLE_GROUP  # not enough contributors even after pulling all
    if other_count and not suppress:
        out.append({key: other_label, "amount": r2(other)})
    if people:
        out.append({key: STAFF_LABEL.format(n=len(people)), "amount": r2(people_total)})
    if no_partner:
        out.append({key: "(No partner on entry)", "amount": r2(no_partner)})
    return out, suppress


def expense_breakdown(c: OdooClient, company_id: int, today: date, months: int = 6) -> dict:
    co = company(company_id)
    months = max(1, min(int(months), 24))
    start = first_of_month(today, months - 1)
    dom = POSTED_LINE + [("account_id.account_type", "in", EXPENSE_TYPES),
                         ("date", ">=", start.isoformat()), ("date", "<=", today.isoformat())]
    by_acc = c.read_group("account.move.line", dom, ["balance:sum"], ["account_id"], company_id)
    items = sorted(((_name(g["account_id"]) or "Unknown", float(g.get("balance") or 0)) for g in by_acc),
                   key=lambda kv: abs(kv[1]), reverse=True)
    accounts = [{"account": n, "amount": r2(v)} for n, v in items[:8]]
    if len(items) > 8:
        accounts.append({"account": "Other", "amount": r2(sum(v for _, v in items[8:]))})

    by_partner = c.read_group("account.move.line", dom, ["balance:sum"], ["partner_id"], company_id,
                              orderby="balance desc")
    pmap = resolve_partners(c, [_id(g["partner_id"]) for g in by_partner if _id(g["partner_id"])])
    out, suppress = partner_rollup(by_partner, pmap, "vendor", "Other vendors", 8)
    total, note = r2(sum(v for _, v in items)), {}
    if suppress:  # nothing safe to merge into: withhold the vendor view and total (by_account sums to total)
        out, accounts, total = [], [], None
        note = {"vendor_note": "Vendor view and total withheld: too few contributors."}
    return {"company": co, "currency": co["currency"], "from": start.isoformat(), "to": today.isoformat(),
            "total": total, "by_account": accounts, "by_vendor": out, **note}


# ---- leads (aggregates only: no names, emails, phones or free text are ever read) ----------
ANY_ACTIVE = ("active", "in", [True, False])  # explicit leaf: include archived (lost) leads
LEAD_TOP = 10


def _window(today: date, days: int) -> tuple[int, str]:
    days = max(1, min(int(days), 365))
    return days, (today - timedelta(days=days)).isoformat()


def lead_funnel(c: OdooClient, company_id: int, today: date, days: int = 30) -> dict:
    co = company(company_id)
    days, since = _window(today, days)
    base = [ANY_ACTIVE, ("create_date", ">=", since)]
    n = lambda extra: c.search_count("crm.lead", base + extra, company_id)  # noqa: E731
    created = n([])
    won = n([("probability", "=", 100)])
    lost = n([("active", "=", False), ("probability", "=", 0)])
    qualified = n([("type", "=", "opportunity")])
    open_ = n([("active", "=", True), ("probability", "<", 100)])
    stages = c.read_group("crm.lead", [("create_date", ">=", since), ("active", "=", True),
                                       ("probability", "<", 100)],
                          ["expected_revenue:sum", "stage_id"], ["stage_id"], company_id)
    reasons = c.read_group("crm.lead", base + [("active", "=", False), ("probability", "=", 0)],
                           ["lost_reason_id"], ["lost_reason_id"], company_id)
    pct = lambda a, b: round(100 * a / b, 1) if b else None  # noqa: E731
    return {"company": co, "currency": co["currency"], "window_days": days, "since": since,
            "created": created, "qualified": qualified, "open": open_, "won": won, "lost": lost,
            "qualified_pct": pct(qualified, created), "win_pct": pct(won, created),
            "open_by_stage": [{"stage": _name(g["stage_id"]) or "None", "count": int(g["__count"]),
                               "value": r2(g.get("expected_revenue"))} for g in stages],
            "top_lost_reasons": sorted(
                ({"reason": _name(g["lost_reason_id"]) or "Unspecified", "count": int(g["__count"])}
                 for g in reasons), key=lambda x: x["count"], reverse=True)[:5]}


def _ranked(rows: list[dict], field: str) -> list[dict]:
    out = sorted(({"name": _name(g[field]) or "(none)", "count": int(g["__count"])} for g in rows),
                 key=lambda x: x["count"], reverse=True)
    top, rest = out[:LEAD_TOP], sum(x["count"] for x in out[LEAD_TOP:])
    return top + ([{"name": "Other", "count": rest}] if rest else [])


def leads_by_source(c: OdooClient, company_id: int, today: date, days: int = 30) -> dict:
    co = company(company_id)
    days, since = _window(today, days)
    base = [ANY_ACTIVE, ("create_date", ">=", since)]
    res = {"company": co, "window_days": days, "since": since}
    for key, field in (("by_source", "source_id"), ("by_medium", "medium_id"), ("by_campaign", "campaign_id")):
        all_ = c.read_group("crm.lead", base, [field], [field], company_id)
        won = {_id(g[field]): int(g["__count"]) for g in
               c.read_group("crm.lead", base + [("probability", "=", 100)], [field], [field], company_id)}
        rows = _ranked(all_, field)
        ids = {(_name(g[field]) or "(none)"): _id(g[field]) for g in all_}
        for r in rows:
            r["won"] = won.get(ids.get(r["name"]), 0) if r["name"] != "Other" else None
            r["win_pct"] = round(100 * r["won"] / r["count"], 1) if r["won"] is not None and r["count"] else None
        res[key] = rows
    return res


def lead_response_time(c: OdooClient, company_id: int, today: date, days: int = 30) -> dict:
    """Assignment-based proxy: Odoo has no stored 'first contact' time, so this measures create -> assigned."""
    co = company(company_id)
    days, since = _window(today, days)
    base = [ANY_ACTIVE, ("create_date", ">=", since)]
    avg = c.read_group("crm.lead", base + [("date_open", "!=", False)], ["day_open:avg"], ["company_id"], company_id)
    open_unassigned = [("active", "=", True), ("probability", "<", 100), ("user_id", "=", False)]
    stale_cut = (today - timedelta(days=2)).isoformat()
    return {"company": co, "window_days": days, "since": since,
            "basis": "created -> assigned to a salesperson (proxy for response time)",
            "avg_days_to_assign": round(float(avg[0].get("day_open") or 0), 2) if avg else None,
            "assigned_within_1_day": c.search_count("crm.lead", base + [("day_open", "<=", 1), ("date_open", "!=", False)],
                                                    company_id),
            "open_unassigned": c.search_count("crm.lead", [("create_date", ">=", since)] + open_unassigned, company_id),
            "open_unassigned_older_than_2_days": c.search_count(
                "crm.lead", [("create_date", ">=", since), ("create_date", "<", stale_cut)] + open_unassigned,
                company_id)}


# ---- deals: row-level crm.lead for follow-up (no emails, phones or contact names are ever read) -------
DEAL_MAX_ROWS = 500
DEAL_MESSAGES = 5
DEAL_MESSAGE_SCAN = 20  # newest messages scanned to find DEAL_MESSAGES with text
SNIPPET_CHARS = 300
# Customer-facing conversation only; tracking/system notifications are excluded. email_outgoing exists in Odoo 17+.
CONVERSATION = ("message_type", "in", ["comment", "email", "email_outgoing"])
DEAL_FIELDS = ["id", "name", "type", "partner_id", "partner_name", "stage_id", "expected_revenue", "probability",
               "user_id", "team_id", "date_deadline", "create_date", "date_last_stage_update", "write_date",
               "activity_date_deadline", "activity_summary", "active", "lost_reason_id"]
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
_TAG = re.compile(r"<[^>]+>")
_BLOCK = re.compile(r"<\s*(br|/p|/div|/li|/tr|/h\d)\b[^>]*>", re.I)


def _local_date(v) -> date | None:
    """Odoo datetime (UTC 'YYYY-MM-DD HH:MM:SS') or date string -> date in REPORT_TZ."""
    if not v:
        return None
    if len(v) == 10:
        return date.fromisoformat(v)
    dt = datetime.strptime(v[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(os.environ.get("REPORT_TZ", "Asia/Karachi"))).date()


def _days(today: date, v) -> int | None:
    d = _local_date(v)
    return (today - d).days if d else None


def _plain(body, limit: int = SNIPPET_CHARS) -> str:
    """Chatter HTML -> one-line plain text, emails and phone numbers redacted, truncated."""
    text = html.unescape(_TAG.sub(" ", _BLOCK.sub(" ", body or "")))
    text = _PHONE.sub("[phone]", _EMAIL.sub("[email]", text))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _account(r: dict, pmap: dict):
    """Company name only: an individual partner rolls up to its company, else the lead's company-name field."""
    p = pmap.get(_id(r["partner_id"]))
    if p and not p["individual"]:
        return p["name"]
    if r.get("partner_name"):
        return r["partner_name"]
    return "Individual (name withheld)" if p else None


def _deal_domain(stage, include_lost: bool) -> list:
    open_ = ["&", ("active", "=", True), ("probability", "<", 100)]
    lost = ["&", ("active", "=", False), ("probability", "=", 0)]
    dom = [ANY_ACTIVE] + (["|"] + open_ + lost if include_lost else open_)
    if stage:
        dom.append(("stage_id", "ilike", str(stage).strip()[:60]))
    return dom


def _last_messages(c: OdooClient, company_id: int, ids: list[int]) -> dict[int, str]:
    if not ids:
        return {}
    rows = c.read_group("mail.message", [("res_id", "in", ids), CONVERSATION], ["date:max"], ["res_id"], company_id)
    return {g["res_id"]: g.get("date") for g in rows if g.get("res_id")}


def _deal(r: dict, pmap: dict, last: dict, today: date, currency: str, include_lost: bool) -> dict:
    last_msg = last.get(r["id"]) or None
    out = {"id": r["id"], "name": r["name"], "type": r["type"], "account": _account(r, pmap),
           "stage": _name(r["stage_id"]), "expected_revenue": r2(r["expected_revenue"]),
           "probability": r2(r["probability"]), "currency": currency,
           "salesperson": _name(r["user_id"]), "team": _name(r["team_id"]),
           "expected_close": r["date_deadline"] or None, "create_date": r["create_date"] or None,
           "date_last_stage_update": r["date_last_stage_update"] or None, "write_date": r["write_date"] or None,
           "last_activity_date": last_msg,
           "next_activity": ({"date": r["activity_date_deadline"] or None, "summary": r["activity_summary"] or None}
                             if r["activity_date_deadline"] else None),
           "days_in_stage": _days(today, r["date_last_stage_update"] or r["create_date"]),
           "days_since_last_activity": _days(today, last_msg or r["create_date"]),
           "last_activity_basis": "message" if last_msg else "created",
           "active": r["active"]}
    if include_lost:
        out["lost"] = not r["active"]
        out["lost_reason"] = None if r["active"] else _name(r["lost_reason_id"])
    return out


def list_deals(c: OdooClient, company_id: int, today: date, stage=None, include_lost: bool = False,
               limit: int = 200) -> dict:
    """Open deals (leads and opportunities), least recently touched first, so stale ones survive the cap."""
    co = company(company_id)
    limit = max(1, min(int(limit), DEAL_MAX_ROWS))
    rows = c.search_read("crm.lead", _deal_domain(stage, include_lost), DEAL_FIELDS, company_id,
                         order="write_date asc, id asc", limit=min(limit + 1, DEAL_MAX_ROWS))
    has_more, rows = len(rows) > limit, rows[:limit]
    pmap = resolve_partners(c, [_id(r["partner_id"]) for r in rows if _id(r["partner_id"])])
    last = _last_messages(c, company_id, [r["id"] for r in rows])
    deals = [_deal(r, pmap, last, today, co["currency"], include_lost) for r in rows]
    deals.sort(key=lambda d: (-(d["days_since_last_activity"] or 0), d["id"]))
    return {"company": co, "currency": co["currency"], "as_of": today.isoformat(),
            "filters": {"stage": stage or None, "include_lost": bool(include_lost)},
            "count": len(deals), "has_more": has_more, "deals": deals}


def get_deal(c: OdooClient, company_id: int, today: date, deal_id: int) -> dict:
    """One deal (open, won or lost) plus its last DEAL_MESSAGES non-empty conversation snippets as plain text."""
    co = company(company_id)
    rows = c.search_read("crm.lead", [ANY_ACTIVE, ("id", "=", int(deal_id))], DEAL_FIELDS, company_id, limit=1)
    if not rows:
        raise ValueError("Deal not found for this company")
    r = rows[0]
    pmap = resolve_partners(c, [_id(r["partner_id"])] if _id(r["partner_id"]) else [])
    msgs = c.search_read("mail.message", [("res_id", "=", r["id"]), CONVERSATION],
                         ["date", "message_type", "body"], company_id, order="date desc, id desc",
                         limit=DEAL_MESSAGE_SCAN)
    last = {r["id"]: msgs[0]["date"]} if msgs else {}
    deal = _deal(r, pmap, last, today, co["currency"], True)
    # Some sent emails keep no body on the message; skip those so the snippets carry text.
    texts = ({"date": m["date"], "type": m["message_type"], "text": _plain(m["body"])} for m in msgs)
    deal["recent_messages"] = [m for m in texts if m["text"]][:DEAL_MESSAGES]
    return {"company": co, "as_of": today.isoformat(), "deal": deal}


# ---- ledger: row-level transactions (counterparty names for individuals are never returned) ---------
TX_MAX_ROWS = 100
TX_MAX_SPAN_DAYS = 366
TX_TOP = 25
ACCOUNT_TYPES = frozenset({
    "asset_receivable", "asset_cash", "asset_current", "asset_non_current", "asset_prepayments", "asset_fixed",
    "liability_payable", "liability_credit_card", "liability_current", "liability_non_current", "equity",
    "equity_unaffected", "income", "income_other", "expense", "expense_depreciation", "expense_direct_cost",
    "off_balance"})
JOURNAL_TYPES = frozenset({"sale", "purchase", "bank", "cash", "general"})


def _tx_dates(today: date, date_from, date_to) -> tuple[date, date]:
    try:
        d_to = date.fromisoformat(date_to) if date_to else today
        d_from = date.fromisoformat(date_from) if date_from else d_to - timedelta(days=30)
    except ValueError:
        raise ValueError("Dates must be ISO format YYYY-MM-DD") from None
    if d_from > d_to or (d_to - d_from).days > TX_MAX_SPAN_DAYS:
        raise ValueError(f"date_from must be <= date_to and span at most {TX_MAX_SPAN_DAYS} days")
    return d_from, d_to


def _tx_domain(c, company_id, today, date_from, date_to, account_type, journal_type, account_search,
               counterparty_search, min_amount=None, max_amount=None):
    d_from, d_to = _tx_dates(today, date_from, date_to)
    dom = POSTED_LINE + [("date", ">=", d_from.isoformat()), ("date", "<=", d_to.isoformat())]
    if account_type:
        if account_type not in ACCOUNT_TYPES:
            raise ValueError("Unknown account_type")
        dom.append(("account_id.account_type", "=", account_type))
    if journal_type:
        if journal_type not in JOURNAL_TYPES:
            raise ValueError("Unknown journal_type")
        dom.append(("journal_id.type", "=", journal_type))
    if account_search:
        q = account_search.strip()[:60]
        dom.append(("account_id.code", "=like", q + "%") if q.isdigit() else ("account_id.name", "ilike", q))
    if counterparty_search:
        # companies only: individuals cannot be searched by name, so a person's entries can't be probed
        ids = [r["id"] for r in c.search_read(
            "res.partner", [("is_company", "=", True), ("name", "ilike", counterparty_search.strip()[:60])],
            ["id"], limit=20)]
        dom.append(("partner_id", "in", ids or [0]))
    if min_amount is not None:
        dom += ["|", ("debit", ">=", abs(float(min_amount))), ("credit", ">=", abs(float(min_amount)))]
    if max_amount is not None:
        dom += [("debit", "<=", abs(float(max_amount))), ("credit", "<=", abs(float(max_amount)))]
    return dom, d_from, d_to


def search_transactions(c: OdooClient, company_id: int, today: date, date_from=None, date_to=None,
                        account_type=None, journal_type=None, account_search=None, counterparty_search=None,
                        min_amount=None, max_amount=None, limit: int = 50, offset: int = 0) -> dict:
    co = company(company_id)
    limit, offset = max(1, min(int(limit), TX_MAX_ROWS)), max(0, min(int(offset), 10_000))
    dom, d_from, d_to = _tx_domain(c, company_id, today, date_from, date_to, account_type, journal_type,
                                   account_search, counterparty_search, min_amount, max_amount)
    rows = c.search_read("account.move.line", dom,
                         ["date", "move_name", "journal_id", "account_id", "partner_id", "debit", "credit"],
                         company_id, order="date desc, id desc", limit=limit + 1, offset=offset)
    has_more, rows = len(rows) > limit, rows[:limit]
    pmap = resolve_partners(c, [_id(r["partner_id"]) for r in rows if _id(r["partner_id"])])
    agg = c.read_group("account.move.line", dom, ["debit:sum", "credit:sum"], ["company_id"], company_id)
    out = []
    for r in rows:
        pid = _id(r["partner_id"])
        p = pmap.get(pid)
        out.append({"date": r["date"], "entry": r["move_name"] or None, "journal": _name(r["journal_id"]),
                    "account": _name(r["account_id"]),
                    "counterparty": None if pid is None else
                    ("Individual (name withheld)" if p["individual"] else p["name"]),
                    "debit": r2(r["debit"]), "credit": r2(r["credit"])})
    return {"company": co, "currency": co["currency"], "from": d_from.isoformat(), "to": d_to.isoformat(),
            "matched": {"count": int(sum(g["__count"] for g in agg)), "debit": r2(_group_sum(agg, "debit")),
                        "credit": r2(_group_sum(agg, "credit"))},
            "offset": offset, "limit": limit, "has_more": has_more, "transactions": out}


def transaction_totals(c: OdooClient, company_id: int, today: date, group_by: str = "account",
                       date_from=None, date_to=None, account_type=None, journal_type=None,
                       account_search=None) -> dict:
    co = company(company_id)
    if group_by not in ("account", "partner", "journal"):
        raise ValueError("group_by must be account, partner or journal")
    if group_by == "partner":
        # Fixed, coarse slices only: arbitrary narrowing filters would let callers difference away the
        # small-group suppression (e.g. by shifting which companies fall into "Other").
        if account_search or journal_type:
            raise ValueError("account_search and journal_type are not available with group_by=partner")
        if account_type not in (None, "income", "expense"):
            raise ValueError("group_by=partner supports account_type income or expense only")
        if not date_from and not date_to:
            date_from, date_to = today.replace(day=1).isoformat(), today.isoformat()
        d1, d2 = _tx_dates(today, date_from, date_to)
        month_end = date(d2.year, d2.month, calendar.monthrange(d2.year, d2.month)[1])
        if d1.day != 1 or d2 not in (month_end, today):
            raise ValueError("group_by=partner needs whole months: date_from on the 1st, date_to a month end (or today)")
    dom, d_from, d_to = _tx_domain(c, company_id, today, date_from, date_to, account_type, journal_type,
                                   account_search, None)
    field = {"account": "account_id", "partner": "partner_id", "journal": "journal_id"}[group_by]
    rows = c.read_group("account.move.line", dom, ["balance:sum", "debit:sum", "credit:sum", field], [field],
                        company_id, orderby="balance desc")
    base = {"company": co, "currency": co["currency"], "from": d_from.isoformat(), "to": d_to.isoformat(),
            "group_by": group_by}
    if group_by == "partner":
        pmap = resolve_partners(c, [_id(g["partner_id"]) for g in rows if _id(g["partner_id"])])
        groups, suppress = partner_rollup(rows, pmap, "name", "Other partners", TX_TOP)
        if suppress:
            return {**base, "groups": [], "note": "Partner view withheld: too few contributors."}
        return {**base, "groups": groups}
    items = sorted(({"name": _name(g[field]) or "(none)", "count": int(g["__count"]),
                     "debit": r2(g.get("debit")), "credit": r2(g.get("credit")),
                     "net": r2(g.get("balance"))} for g in rows), key=lambda x: abs(x["net"]), reverse=True)
    top, rest = items[:TX_TOP], items[TX_TOP:]
    if rest:
        top.append({"name": "Other", "count": sum(x["count"] for x in rest), "debit": r2(sum(x["debit"] for x in rest)),
                    "credit": r2(sum(x["credit"] for x in rest)), "net": r2(sum(x["net"] for x in rest))})
    return {**base, "groups": top}


# ---- 7-12 ------------------------------------------------------------------
def crm_summary(c: OdooClient, company_id: int) -> dict:
    co = company(company_id)
    total = c.search_count("crm.lead", [], company_id)
    open_dom = [("active", "=", True), ("probability", "<", 100)]
    stages = c.read_group("crm.lead", open_dom, ["expected_revenue:sum", "stage_id"], ["stage_id"], company_id)
    won = c.read_group("crm.lead", [("probability", "=", 100)], ["expected_revenue:sum", "stage_id"],
                       ["stage_id"], company_id)
    return {"company": co, "currency": co["currency"], "total_leads": total,
            "open": int(sum(g["__count"] for g in stages)),
            "pipeline_value": r2(_group_sum(stages, "expected_revenue")),
            "won": {"count": int(sum(g["__count"] for g in won)), "value": r2(_group_sum(won, "expected_revenue"))},
            "stages": [{"stage": _name(g["stage_id"]) or "None", "count": int(g["__count"]),
                        "value": r2(g.get("expected_revenue"))} for g in stages]}


def sales_summary(c: OdooClient, company_id: int) -> dict:
    co = company(company_id)
    rows = c.read_group("sale.order", [], ["amount_total:sum", "state"], ["state"], company_id)
    return {"company": co, "currency": co["currency"], "order_count": int(sum(g["__count"] for g in rows)),
            "by_state": [{"state": g["state"], "count": int(g["__count"]), "total": r2(g.get("amount_total"))}
                         for g in rows]}


def hr_summary(c: OdooClient, company_id: int) -> dict:
    co = company(company_id)
    rows = c.read_group("hr.employee", [("active", "=", True)], ["department_id"], ["department_id"], company_id)
    pending = c.search_count("hr.leave", [("state", "in", ["confirm", "validate1"])], company_id)
    return {"company": co, "active_headcount": int(sum(g["__count"] for g in rows)),
            "by_department": [{"department": _name(g["department_id"]) or "No department",
                               "count": int(g["__count"])} for g in rows],
            "pending_leaves": pending}


def project_summary(c: OdooClient, company_id: int, today: date) -> dict:
    co = company(company_id)
    total = c.search_count("project.task", [], company_id)
    overdue = c.search_count("project.task", [("date_deadline", "<", today.isoformat()),
                                              ("state", "not in", ["1_done", "1_canceled"])], company_id)
    return {"company": co, "tasks_total": total, "tasks_overdue": overdue}


def loan_summary(c: OdooClient, company_id: int) -> dict:
    co = company(company_id)
    rows = c.read_group("account.loan", [], ["state"], ["state"], company_id)
    return {"company": co, "loan_count": int(sum(g["__count"] for g in rows)),
            "by_state": [{"state": g["state"], "count": int(g["__count"])} for g in rows]}


def _by_state(c, model):
    rows = c.read_group(model, [], ["state"], ["state"])
    return {"count": int(sum(g["__count"] for g in rows)),
            "by_state": [{"state": g["state"], "count": int(g["__count"])} for g in rows]}


def mailings(c: OdooClient, company_id: int) -> dict:
    return {"company": company(company_id), "company_scoped": False, **_by_state(c, "mailing.mailing")}


def social(c: OdooClient, company_id: int) -> dict:
    return {"company": company(company_id), "company_scoped": False, **_by_state(c, "social.post")}
