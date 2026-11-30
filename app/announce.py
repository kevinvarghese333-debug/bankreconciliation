"""One-time announcements: each user sees each one once, as an animated card on their next page after login."""
from __future__ import annotations

import json

from . import db

KEEP_DAYS = 30   # a user who logs in later than this does not get old news


def new_accounts(conn, accounts: list[dict], by: str) -> int | None:
    """Announce newly added bank accounts (branches). One card, however many were added together."""
    accounts = [a for a in accounts if a.get("active", 1)]
    if not accounts:
        return None
    if len(accounts) == 1:
        a = accounts[0]
        name = a.get("branch") or a.get("nickname") or "New account"
        title = f"New branch added: {name}" if a.get("kind") == "collection" else f"New account added: {a.get('nickname')}"
        body = "Ready to reconcile from today: upload its bank statement and bank book like any other branch."
    else:
        title = f"{len(accounts)} new branches added"
        body = ", ".join((a.get("branch") or a.get("nickname") or "")[:30] for a in accounts[:12]) + \
               (f" and {len(accounts) - 12} more" if len(accounts) > 12 else "") + " are ready to reconcile."
    data = [{"nickname": a.get("nickname", ""), "branch": a.get("branch", ""), "bank": a.get("bank", ""),
             "last4": str(a.get("acc_no", ""))[-4:], "kind": a.get("kind", "")} for a in accounts[:12]]
    cur = conn.execute("INSERT INTO announcements (created_at, kind, title, body, data_json, created_by) "
                       "VALUES (?,?,?,?,?,?)", (db.now(), "new_branch", title, body, json.dumps(data), by))
    return cur.lastrowid


def pending(conn, username: str) -> dict | None:
    """The oldest announcement this user has not seen yet (made after their account, within KEEP_DAYS)."""
    u = conn.execute("SELECT created_at FROM users WHERE username=?", (username,)).fetchone()
    since = u["created_at"] if u else ""
    r = conn.execute(
        f"""SELECT * FROM announcements a WHERE a.active=1 AND a.created_at >= ? AND
            a.created_at >= datetime('now', '-{KEEP_DAYS} days', 'localtime') AND NOT EXISTS
            (SELECT 1 FROM announcement_seen s WHERE s.announcement_id=a.id AND s.username=?)
            ORDER BY a.id LIMIT 1""", (since, username)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["items"] = json.loads(d.pop("data_json") or "[]")
    return d


def mark_seen(conn, announcement_id: int, username: str) -> None:
    conn.execute("INSERT OR IGNORE INTO announcement_seen (announcement_id, username, seen_at) VALUES (?,?,?)",
                 (announcement_id, username, db.now()))
