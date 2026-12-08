"""Public postings from the Ashby board embedded on Pocket's careers page."""
from urllib.parse import urlsplit

from ...fetchers import fetch_json
from ...util import canonical_url, new_id, utc_now
from .base import JobRef


CAREERS_URL = "https://heypocket.com/pages/careers"
BOARD_URL = "https://jobs.ashbyhq.com/pocket"


def listed_jobs(link: dict) -> list[JobRef]:
    if canonical_url(link["url"]) != CAREERS_URL:
        raise ValueError("未识别的 Pocket 招聘页地址。")
    board = fetch_json("https://api.ashbyhq.com/posting-api/job-board/pocket")
    if not isinstance(board, dict) or not isinstance(board.get("jobs"), list):
        raise ValueError("招聘板未返回完整职位列表。")
    refs = []
    for row in board["jobs"]:
        if row.get("isListed") is False:
            continue
        url = row.get("jobUrl") or ""
        title = row.get("title") or ""
        jd = row.get("descriptionPlain") or ""
        if (row.get("isListed") is not True or not url.startswith(BOARD_URL + "/")
                or not title.strip() or not jd.strip()):
            raise ValueError("招聘板返回不完整的职位，本次保留上一轮记录。")
        refs.append(JobRef(url=url, external_id=urlsplit(url).path.rsplit("/", 1)[-1],
                           title=title, jd_text=jd, department=row.get("department") or "",
                           city=row.get("location") or "", posted_at=row.get("publishedAt") or "",
                           raw={"jd_text": jd, "apply_url": row.get("applyUrl") or ""}))
    return refs


def seed_pocket_careers(conn):
    brand = conn.execute("SELECT id FROM brands WHERE lower(slug)='heypocket'").fetchone()
    if not brand:
        return
    key = f"migration.pocket_careers.v1.{brand['id']}"
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
        return
    now = utc_now()
    conn.execute("""
        INSERT INTO links(id,brand_id,dimension,channel,platform,url,canonical_url,label,created_at,updated_at)
        SELECT ?,?,'hiring','ashby','ashby',?,?,'Pocket 官网招聘页',?,?
        WHERE NOT EXISTS (SELECT 1 FROM links WHERE brand_id=? AND dimension='hiring'
                          AND platform='ashby' AND rtrim(url,'/')=?)
    """, (new_id(), brand["id"], CAREERS_URL, CAREERS_URL, now, now, brand["id"], CAREERS_URL))
    conn.execute("""
        INSERT INTO web_monitors(id,brand_id,name,url,created_at,updated_at)
        SELECT ?,?,'Pocket 官网招聘页',?,?,?
        WHERE NOT EXISTS (SELECT 1 FROM web_monitors WHERE brand_id=? AND rtrim(url,'/')=?)
    """, (new_id(), brand["id"], CAREERS_URL, now, now, brand["id"], CAREERS_URL))
    conn.execute("INSERT INTO settings(key,value,updated_at) VALUES (?,'done',?)", (key, now))
