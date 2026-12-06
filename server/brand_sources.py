"""One-time additions from the official sites. Preserve disabled and removed accounts."""
import json
from urllib.parse import urlsplit
from .util import canonical_url, new_id, utc_now


def reconcile_marketing_sources(conn):
    sources = {
        "bee": ("https://bee.computer", [
            ("instagram", "https://www.instagram.com/bee.computer/"),
            ("linkedin", "https://www.linkedin.com/company/wear-bee/"),
            ("x", "https://x.com/bee__computer")]),
        "omi": ("https://www.omi.me", [("youtube", "https://www.youtube.com/@omidotme")]),
        "comulytic": ("https://www.comu.com", []),
        "heypocket": ("https://heypocket.com", []),
    }
    for slug, (site, accounts) in sources.items():
        brand = conn.execute("SELECT id FROM brands WHERE lower(slug)=?", (slug,)).fetchone()
        if not brand:
            continue
        brand_id = brand["id"]
        key = f"migration.marketing_sources_20261206.{brand_id}"
        if conn.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
            continue
        now = utc_now()
        conn.execute("UPDATE brands SET official_website=?, updated_at=? WHERE id=? AND COALESCE(official_website,'')=''",
                     (site, now, brand_id))
        existing = {(r["platform"], urlsplit(r["url"] or "").path.rstrip("/").lower())
                    for r in conn.execute("SELECT platform,url FROM links WHERE brand_id=? AND channel='social'", (brand_id,))}
        for platform, url in accounts:
            if (platform, urlsplit(url).path.rstrip("/").lower()) in existing:
                continue
            conn.execute("INSERT INTO links(id,brand_id,dimension,channel,platform,url,canonical_url,config_json,created_at,updated_at) "
                         "VALUES (?,?,'marketing','social',?,?,?,?,?,?)",
                         (new_id(), brand_id, platform, url, canonical_url(url), json.dumps({"verification_url": site}), now, now))
        conn.execute("INSERT INTO settings(key,value,updated_at) VALUES (?,'done',?)", (key, now))


def review_legacy_ads(conn):
    from .brand_identity import advertiser_relevant, profile
    key = "migration.advertiser_identity_20261206"
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
        return
    for row in conn.execute("SELECT a.id,b.name,a.page_name,a.creative_body,a.raw_json,a.link_urls_json "
                            "FROM ad_entities a JOIN brands b ON b.id=a.brand_id"):
        try:
            raw = json.loads(row["raw_json"] or "{}")
            urls = json.loads(row["link_urls_json"] or "[]")
        except (TypeError, ValueError):
            raw, urls = {}, []
        if not advertiser_relevant(profile(dict(row)), row["page_name"], row["creative_body"],
                                   raw if isinstance(raw, dict) else {}, urls if isinstance(urls,list) else []):
            conn.execute("INSERT OR IGNORE INTO hidden_marketing_ads VALUES (?)", (row["id"],))
    conn.execute("INSERT INTO settings(key,value,updated_at) VALUES (?,'done',?)", (key, utc_now()))
