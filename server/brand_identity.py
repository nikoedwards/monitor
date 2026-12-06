"""Identify the monitored hardware brand in public content, independently of search metadata."""
import re

# Distinctive names, product lines, and account handles verified on the brand sites.
# A bare dictionary word, surname, or model shared with another brand needs context.
PROFILES = {
    "comu": ("comu", r"comulytic|comu[._ ](?:official|global)|comu[.]com|comu (?:note|action) pro", "AI voice recorders Comu Note Pro and Comu Action Pro, formerly Comulytic"),
    "bee": ("bee", r"bee[.]computer|bee__computer|wear-bee|bee pioneer", "Bee personal AI wearable from Amazon"),
    "friend": ("friend", r"friend[.]com|friend (?:ai )?pendant", "Friend AI companion pendant by Avi Schiffmann"),
    "omi": ("omi", r"omidotme|omi[.]me|omi ?glass|based ?hardware", "Omi open-source personal AI wearable by Based Hardware"),
    "pocket ai": ("pocket", r"heypocket(?:ai)?|heypocket[.]com", "Pocket AI personal meeting recorder at heypocket.com"),
    "plaud": ("plaud", r"plaud[.]ai|plaud[_ ](?:official|ai)|plaud ?note(?:pin)?|notepin", "PLAUD Note and NotePin AI voice recorders"),
}
_CONTEXT = re.compile(r"\b(?:wearable|pendant|notetaker|note[- ]taking|voice recorder|recorder|transcription|meeting notes|ai companion|personal ai|ai assistant|schiffmann)\b|录音|轉錄|转录|吊坠|吊墜|智能穿戴|会议纪要", re.I)
_PATTERNS = {key: (re.compile(r"(?<![a-z0-9_])(?:" + alias + r")(?![a-z0-9_])", re.I),
                   re.compile(r"(?<![a-z0-9_])" + token + r"(?![a-z0-9_])", re.I))
             for key, (token, alias, _) in PROFILES.items()}


def profile(brand):
    return (brand.get("name") or "").strip().casefold()


def content_text(record):
    raw = record.get("raw") or {}
    cues = (raw.get("transcript_matches") or []) if isinstance(raw, dict) else []
    return "\n".join(str(x) for x in (record.get("title"), record.get("body"),
        *(c.get("text") for c in cues if isinstance(c, dict))) if x)


def identity_level(key, text):
    """Return explicit, contextual, ambiguous or absent, using source text only."""
    alias, name = _PATTERNS[key]
    if alias.search(text):
        return "explicit"
    hits = list(name.finditer(text))
    for hit in hits:
        if _CONTEXT.search(text[max(0, hit.start()-65):hit.end()+65]):
            return "contextual"
    return "ambiguous" if hits else "absent"


def creator_visible(key, record):
    raw = record.get("raw") or {}
    if raw.get("official_account_brand"):
        return False
    review = raw.get("brand_review_v1") or {}
    if review.get("brand") == key and isinstance(review.get("relevant"), bool):
        return review["relevant"]
    return identity_level(key, content_text(record)) == "explicit"


def advertiser_relevant(key, name, body, raw, urls=()):
    """Use the destination, creative or advertiser identity; ignore the search query."""
    if key not in PROFILES:
        return True
    from urllib.parse import urlsplit
    domain = {"comu": "comu.com", "bee": "bee.computer", "omi": "omi.me", "friend": "friend.com",
              "pocket ai": "heypocket.com", "plaud": "plaud.ai"}[key]
    for url in (*urls, raw.get("landing_url")):
        try:
            host = (urlsplit(str(url or "")).hostname or "").lower()
        except ValueError:
            continue
        if host == domain or host.endswith("." + domain):
            return True
    if identity_level(key, f"{name} {body}") in {"explicit", "contextual"}:
        return True
    if key in {"bee", "friend", "omi", "comu", "pocket ai"} and raw.get("advertiser_id"):
        # A Google image placeholder carries no copy, and a name such as Omi
        # also belongs to other advertisers. Require independently grounded ID.
        return raw.get("verified_advertiser") is True
    legal_name = re.sub(r"(?:[ ,.]+(?:llc|inc|ltd|limited|corp|gmbh)\.?)+$", "", (name or "").strip().casefold())
    return legal_name == key or (key == "omi" and legal_name == "based hardware")


def official_creator_scope(conn, brand_id):
    """Account and post identities from this brand's own social sources."""
    import sqlite3
    from urllib.parse import urlsplit
    handles = set()
    try:
        links = conn.execute("SELECT platform,url FROM links WHERE brand_id=? AND channel='social'", (brand_id,))
        for platform, url in links:
            try:
                parts = urlsplit(url or "").path.strip("/").split("/")
            except ValueError:
                continue
            handle = parts[-1] if platform == "youtube" else parts[0]
            if handle:
                handles.add((platform, handle.lstrip("@").casefold()))
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
    posts = set()
    for platform, url in conn.execute("SELECT platform,url FROM records WHERE brand_id=? AND source_id='social_accounts' "
                                      "AND channel='social' AND url IS NOT NULL", (brand_id,)):
        posts.add((platform, url.rstrip("/")))
    return handles, posts


def is_official_creator(scope, platform, author_handle, author_url, url):
    from urllib.parse import urlsplit
    handles, posts = scope
    if url and (platform, url.rstrip("/")) in posts:
        return True
    handle = (author_handle or "").lstrip("@").casefold()
    if handle and (platform, handle) in handles:
        return True
    if author_url:
        try:
            path = urlsplit(author_url).path.rstrip("/").split("/")[-1]
        except ValueError:
            return False
        return (platform, path.lstrip("@").casefold()) in handles
    return False


def official_record(scope, record):
    import json
    metrics = record.get("metrics") or json.loads(record.get("metrics_json") or "{}")
    return is_official_creator(scope, record.get("platform"), metrics.get("author_handle"),
                               metrics.get("author_url"), record.get("url"))
