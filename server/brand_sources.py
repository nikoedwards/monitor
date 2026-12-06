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
    from .connectors.collectors import configured_google_advertisers
    key = "migration.advertiser_identity_20261206_v2"
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
        return
    for brand in conn.execute("SELECT id,name FROM brands"):
        brand_id = brand["id"]
        brand_key = profile(dict(brand))
        verified = set(configured_google_advertisers(conn, brand_id))
        ads = []
        for row in conn.execute("SELECT id,source_id,ad_external_id,page_name,creative_body,raw_json,link_urls_json "
                                "FROM ad_entities WHERE brand_id=?", (brand_id,)):
            try:
                raw = json.loads(row["raw_json"] or "{}")
                urls = json.loads(row["link_urls_json"] or "[]")
            except (TypeError, ValueError):
                raw, urls = {}, []
            raw = raw if isinstance(raw, dict) else {}
            advertiser = raw.get("advertiser_id") if row["source_id"] == "google_ads" else None
            relevant = advertiser_relevant(brand_key, row["page_name"], row["creative_body"],
                                           raw, urls if isinstance(urls, list) else [])
            ads.append((row["id"], row["ad_external_id"], advertiser, relevant))
            if advertiser and relevant:
                verified.add(advertiser)
        for entity_id, external_id, advertiser, relevant in ads:
            if advertiser and advertiser in verified and not relevant:
                conn.execute("UPDATE ad_entities SET raw_json=json_set(raw_json,'$.verified_advertiser',json('true')) WHERE id=?",
                             (entity_id,))
                conn.execute("UPDATE records SET raw_json=json_set(raw_json,'$.verified_advertiser',json('true')) "
                             "WHERE brand_id=? AND source_id='google_ads' AND external_id=? AND json_valid(raw_json)",
                             (brand_id, external_id))
                relevant = True
            if relevant:
                conn.execute("DELETE FROM hidden_marketing_ads WHERE entity_id=?", (entity_id,))
            else:
                conn.execute("INSERT OR IGNORE INTO hidden_marketing_ads VALUES (?)", (entity_id,))
    conn.execute("INSERT INTO settings(key,value,updated_at) VALUES (?,'done',?)", (key, utc_now()))
