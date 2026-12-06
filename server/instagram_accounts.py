"""Profile identity and the initial catalog of Plaud's official Instagram accounts."""
import json
import re
from urllib.parse import urlsplit

from .util import canonical_url, is_likely_account_link, new_id, utc_now


def profile_handle(url):
    value = (url or "").strip()
    if "://" not in value:
        value = "https://" + value
    parsed = urlsplit(value)
    handle = parsed.path.strip("/").lower()
    if (parsed.hostname in {"instagram.com", "www.instagram.com", "m.instagram.com"}
            and re.fullmatch(r"[a-z0-9._]{1,30}", handle)
            and is_likely_account_link("instagram", value)):
        return handle
    return ""


def account_links(conn, brand_id):
    return conn.execute(
        "SELECT id, url, region, config_json FROM links WHERE brand_id = ? AND dimension = 'marketing' "
        "AND channel = 'social' AND lower(platform) = 'instagram'", (brand_id,)
    ).fetchall()


PLAUD_ACCOUNTS = (
    ("plaud_official", "全球主号", "https://www.plaud.ai/"),
    ("plaud_japan", "日本", "https://prtimes.jp/main/html/rd/p/000000025.000161544.html"),
    ("plaud.korea", "韩国", "https://kr.plaud.ai/"),
    ("plaudtaiwan", "台湾", "https://tw.plaud.ai/"),
    ("plaud_hk", "香港", "https://hk.plaud.ai/"),
    ("plaudsg", "新加坡／东南亚", "https://www.facebook.com/plaud.sg"),
    ("plaudai_india", "印度", "https://in.plaud.ai/"),
    ("plaud_uk", "英国", "https://uk.plaud.ai/"),
    ("plaud_deutschland", "德国", "https://de.plaud.ai/"),
    ("plaud_fr", "法国", "https://fr.plaud.ai/"),
    ("plaud_es", "西班牙", "https://es.plaud.ai/"),
    ("plaud_anz", "澳新", "https://au.plaud.ai/"),
)


def seed_plaud_accounts(conn):
    brand = conn.execute("SELECT id FROM brands WHERE lower(slug) = 'plaud'").fetchone()
    if not brand:
        return
    key = f"migration.plaud_regional_instagram.v1.{brand['id']}"
    correction = f"migration.plaud_instagram_sg_handle.v2.{brand['id']}"
    seeded = conn.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone()
    corrected = conn.execute("SELECT 1 FROM settings WHERE key = ?", (correction,)).fetchone()
    if seeded and corrected:
        return
    existing = {profile_handle(row["url"]): row for row in account_links(conn, brand["id"])}
    now = utc_now()
    if not corrected:
        old = existing.get("plaud_sg")
        if old and "plaudsg" not in existing:
            url = "https://www.instagram.com/plaudsg/"
            config = json.loads(old["config_json"] or "{}")
            config.update(previous_profile_url=old["url"], verification_url="https://www.facebook.com/plaud.sg")
            conn.execute("UPDATE links SET url=?, canonical_url=?, config_json=?, last_collect_at=NULL, "
                         "last_status=NULL, last_error=NULL, updated_at=? WHERE id=?",
                         (url, canonical_url(url), json.dumps(config, ensure_ascii=False), now, old["id"]))
            existing["plaudsg"] = conn.execute("SELECT * FROM links WHERE id=?", (old["id"],)).fetchone()
        conn.execute("INSERT INTO settings(key,value,updated_at) VALUES (?,'done',?)", (correction, now))
    if seeded:
        return
    for handle, region, source in PLAUD_ACCOUNTS:
        row = existing.get(handle)
        if row:
            config = json.loads(row["config_json"] or "{}")
            config.setdefault("verification_url", source)
            conn.execute("UPDATE links SET region = ?, config_json = ?, updated_at = ? WHERE id = ?",
                         (row["region"] or region, json.dumps(config), now, row["id"]))
        else:
            url = f"https://www.instagram.com/{handle}/"
            conn.execute(
                "INSERT INTO links(id, brand_id, dimension, channel, platform, url, canonical_url, region, "
                "config_json, created_at, updated_at) VALUES (?, ?, 'marketing', 'social', 'instagram', ?, ?, ?, ?, ?, ?)",
                (new_id(), brand["id"], url, canonical_url(url), region, json.dumps({"verification_url": source}), now, now),
            )
    conn.execute("INSERT INTO settings(key, value, updated_at) VALUES (?, 'done', ?)", (key, now))
