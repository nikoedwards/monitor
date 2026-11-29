"""Persistent Reddit cooldown shared by scheduled and manual brand collections."""
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from ..config import CREDENTIALS


def reddit_provider():
    return "reddit" if CREDENTIALS.get("reddit_bearer_token") else "redlisten"


def retry_after(exc, now):
    response = exc.__cause__
    headers = getattr(response, "headers", None)
    value = headers.get("Retry-After") if headers else None
    if not value:
        return None
    try:
        if value.strip().isdigit():
            deadline = now + timedelta(seconds=int(value))
        else:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            deadline = deadline.astimezone(timezone.utc)
        return deadline.isoformat() if deadline > now else None
    except (OverflowError, TypeError, ValueError):
        return None


def next_reddit_collection(conn, brand_id, normal_due, now):
    row = conn.execute("SELECT * FROM reddit_collection_schedule WHERE brand_id = ?", (brand_id,)).fetchone()
    if row:
        if row["provider"] != reddit_provider():
            return datetime.fromisoformat(row["lease_until"]) if row["lease_until"] else now
        due = datetime.fromisoformat(row["retry_at"]) if row["retry_at"] else normal_due
        return datetime.fromisoformat(row["lease_until"]) if row["lease_until"] else due
    # Before cooldowns were tracked a failed link could have a successful brand run.
    legacy_failure = conn.execute(
        """SELECT 1 FROM links WHERE brand_id = ? AND channel = 'community'
           AND lower(platform) = 'reddit' AND status = 'active' AND url != ''
           AND last_status IN ('blocked', 'network', 'error', 'needs_credential') LIMIT 1""",
        (brand_id,),
    ).fetchone()
    return now if legacy_failure else normal_due


def claim_reddit_collection(conn, brand_id, now):
    lease = (now + timedelta(minutes=30)).isoformat()
    claimed = conn.execute(
        """INSERT INTO reddit_collection_schedule (brand_id, provider, lease_until) VALUES (?, ?, ?)
           ON CONFLICT (brand_id) DO UPDATE SET lease_until = excluded.lease_until,
              failures = CASE WHEN provider = excluded.provider THEN failures ELSE 0 END,
              retry_at = NULL, provider = excluded.provider
           WHERE (provider != excluded.provider OR retry_at IS NULL OR retry_at <= ?)
             AND (lease_until IS NULL OR lease_until <= ?)""",
        (brand_id, reddit_provider(), lease, now.isoformat(), now.isoformat()),
    )
    return lease if claimed.rowcount else None


def finish_reddit_collection(conn, brand_id, lease, result, now):
    row = conn.execute(
        "SELECT failures FROM reddit_collection_schedule WHERE brand_id = ? AND lease_until = ?",
        (brand_id, lease),
    ).fetchone()
    if not row:
        return
    failures = 0
    retry_at = None
    if result["status"] in {"error", "partial"}:
        failures = row["failures"] + 1
        hours = (1, 2, 4, 6)[min(failures, 4) - 1]
        retry_at = max((now + timedelta(hours=hours)).isoformat(), result.get("retry_after") or "")
        result["next_retry_at"] = retry_at
    conn.execute(
        """UPDATE reddit_collection_schedule SET failures = ?, retry_at = ?, lease_until = NULL
           WHERE brand_id = ? AND lease_until = ?""",
        (failures, retry_at, brand_id, lease),
    )
