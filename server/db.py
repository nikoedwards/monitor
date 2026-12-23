"""SQLite data layer: brand-rooted schema, migrations, and seed data."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Iterator

from .config import DB_PATH
from .util import new_id, utc_now

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  category TEXT NOT NULL,
  tier INTEGER NOT NULL DEFAULT 1,
  vendor TEXT,
  sync_mode TEXT NOT NULL DEFAULT 'scheduled',
  status TEXT NOT NULL DEFAULT 'ready',
  needs_credentials INTEGER NOT NULL DEFAULT 0,
  credential_key TEXT,
  cadence TEXT NOT NULL DEFAULT 'daily',
  last_collect_at TEXT,
  last_status TEXT,
  last_error TEXT,
  item_count INTEGER NOT NULL DEFAULT 0,
  notes TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_brand_runs (
  source_id TEXT NOT NULL,
  brand_id TEXT NOT NULL,
  last_collect_at TEXT NOT NULL,
  last_status TEXT,
  last_error TEXT,
  item_count INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (source_id, brand_id)
);

CREATE TABLE IF NOT EXISTS reddit_collection_schedule (
  brand_id TEXT PRIMARY KEY REFERENCES brands(id) ON DELETE CASCADE,
  provider TEXT NOT NULL DEFAULT 'reddit',
  failures INTEGER NOT NULL DEFAULT 0,
  retry_at TEXT,
  lease_until TEXT
);

CREATE TABLE IF NOT EXISTS sales_review_feed_runs (
  brand_id TEXT NOT NULL,
  host TEXT NOT NULL,
  scope_hash TEXT NOT NULL,
  anchor_json TEXT NOT NULL,
  full_scan_at TEXT NOT NULL,
  PRIMARY KEY(brand_id, host)
);

CREATE TABLE IF NOT EXISTS brands (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  slug TEXT,
  is_competitor INTEGER NOT NULL DEFAULT 0,
  is_primary INTEGER NOT NULL DEFAULT 0,
  official_website TEXT,
  amazon_url TEXT,
  marketplace TEXT,
  asin TEXT,
  category TEXT,
  description TEXT,
  logo_url TEXT,
  social_links_json TEXT,
  ecommerce_links_json TEXT,
  monitoring_keywords_json TEXT,
  headcount_reference_json TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
  id TEXT PRIMARY KEY,
  brand_id TEXT NOT NULL,
  name TEXT NOT NULL,
  sku TEXT,
  category TEXT,
  notes TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Unified monitored links for sales channels and marketing accounts.
CREATE TABLE IF NOT EXISTS links (
  id TEXT PRIMARY KEY,
  brand_id TEXT NOT NULL,
  product_id TEXT,
  dimension TEXT NOT NULL,            -- sales | marketing
  channel TEXT NOT NULL,             -- amazon|dtc|other_ecom|offline|media|social|ads|creators|community
  platform TEXT,
  url TEXT,
  canonical_url TEXT,
  label TEXT,
  region TEXT,
  source_id TEXT,
  cadence TEXT NOT NULL DEFAULT 'daily',
  status TEXT NOT NULL DEFAULT 'active',
  last_collect_at TEXT,
  last_status TEXT,
  last_error TEXT,
  config_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Per-listing registry (the "Listing List"): one row per individual product
-- listing discovered from a configured storefront/shop link. Supports per-listing
-- monitor toggles, product mapping, and change detection.
CREATE TABLE IF NOT EXISTS sales_listings (
  id TEXT PRIMARY KEY,
  brand_id TEXT NOT NULL,
  product_id TEXT,
  link_id TEXT,                       -- parent storefront/shop link in `links`
  channel TEXT NOT NULL,             -- amazon|dtc|other_ecom
  platform TEXT,
  asin TEXT,
  url TEXT,
  canonical_url TEXT,
  marketplace TEXT,
  title TEXT,
  sku TEXT,
  image_url TEXT,
  status TEXT NOT NULL DEFAULT 'active',   -- active | paused
  monitor INTEGER NOT NULL DEFAULT 1,      -- user opt-in to daily snapshots
  first_seen TEXT,
  last_seen TEXT,
  last_hash TEXT,
  last_change_at TEXT,
  last_status TEXT,
  last_error TEXT,
  config_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Time-series sales metrics (online collected or offline manual entry).
CREATE TABLE IF NOT EXISTS sales_metrics (
  id TEXT PRIMARY KEY,
  link_id TEXT,
  brand_id TEXT NOT NULL,
  product_id TEXT,
  snapshot_date TEXT NOT NULL,
  channel TEXT NOT NULL,
  platform TEXT,
  price REAL,
  currency TEXT,
  review_count INTEGER,
  rating REAL,
  rank INTEGER,
  units_est INTEGER,
  revenue_est REAL,
  in_stock INTEGER,
  asin TEXT,
  bsr INTEGER,
  category_rank INTEGER,
  subcategory_rank INTEGER,
  category_name TEXT,
  subcategory_name TEXT,
  title TEXT,
  image_url TEXT,
  estimate_method TEXT,
  estimate_confidence TEXT,
  estimate_period_days REAL,
  change_score REAL,
  changes_json TEXT,
  source TEXT NOT NULL DEFAULT 'manual',
  raw_json TEXT,
  created_at TEXT NOT NULL
);

-- Unified content records (voc, media, social, ads, creators, community).
CREATE TABLE IF NOT EXISTS records (
  id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  brand_id TEXT,
  product_id TEXT,
  link_id TEXT,
  external_id TEXT,
  data_type TEXT NOT NULL,
  dimension TEXT,
  channel TEXT,
  platform TEXT,
  title TEXT,
  author TEXT,
  body TEXT NOT NULL,
  url TEXT,
  region TEXT,
  language TEXT,
  occurred_at TEXT,
  sentiment TEXT,
  sentiment_score REAL,
  intent TEXT,
  topics_json TEXT,
  metrics_json TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ad_entities (
  id TEXT PRIMARY KEY,
  brand_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  ad_external_id TEXT NOT NULL,
  platform TEXT NOT NULL DEFAULT 'meta',
  page_id TEXT,
  page_name TEXT,
  snapshot_url TEXT,
  creative_body TEXT,
  creative_hash TEXT,
  started_at TEXT,
  stopped_at TEXT,
  active_status TEXT NOT NULL DEFAULT 'active',
  publisher_platforms_json TEXT,
  link_urls_json TEXT,
  raw_json TEXT,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (brand_id, source_id, ad_external_id)
);

CREATE TABLE IF NOT EXISTS ad_snapshots (
  id TEXT PRIMARY KEY,
  entity_id TEXT NOT NULL,
  brand_id TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  observed_date TEXT NOT NULL,
  active_status TEXT NOT NULL,
  started_at TEXT,
  stopped_at TEXT,
  creative_body TEXT,
  creative_hash TEXT,
  publisher_platforms_json TEXT,
  metrics_json TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL,
  UNIQUE (entity_id, observed_date)
);

CREATE TABLE IF NOT EXISTS ad_events (
  id TEXT PRIMARY KEY,
  entity_id TEXT NOT NULL,
  brand_id TEXT NOT NULL,
  event_type TEXT NOT NULL,
  event_at TEXT NOT NULL,
  details_json TEXT,
  created_at TEXT NOT NULL
);

-- Daily market-share inputs. Store raw App signals rather than a cohort-bound
-- percentage so any selected brand set can be re-normalized historically.
CREATE TABLE IF NOT EXISTS market_share_snapshots (
  id TEXT PRIMARY KEY,
  snapshot_date TEXT NOT NULL,
  brand_id TEXT NOT NULL,
  country TEXT NOT NULL DEFAULT 'all',
  app_downloads_est INTEGER NOT NULL DEFAULT 0,
  app_downloads_low INTEGER NOT NULL DEFAULT 0,
  app_downloads_high INTEGER NOT NULL DEFAULT 0,
  app_download_basis TEXT NOT NULL DEFAULT 'unavailable',
  app_reviews INTEGER NOT NULL DEFAULT 0,
  app_rating REAL,
  app_store_apps INTEGER NOT NULL DEFAULT 0,
  source_updated_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (snapshot_date, brand_id, country)
);

-- Materialized creator/influencer roster, re-aggregated from creator records.
CREATE TABLE IF NOT EXISTS creators (
  id TEXT PRIMARY KEY,
  brand_id TEXT NOT NULL,
  platform TEXT NOT NULL,
  handle TEXT,
  name TEXT,
  url TEXT,
  avatar_url TEXT,
  follower_count INTEGER NOT NULL DEFAULT 0,
  post_count INTEGER NOT NULL DEFAULT 0,
  collab_count INTEGER NOT NULL DEFAULT 0,
  sponsored_count INTEGER NOT NULL DEFAULT 0,
  total_views INTEGER NOT NULL DEFAULT 0,
  total_engagement INTEGER NOT NULL DEFAULT 0,
  first_seen TEXT,
  last_seen TEXT,
  last_collab_at TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- A creator post can mention or feature more than one product.  Keep the
-- many-to-many attribution separate from records.product_id, which remains the
-- convenient "primary product" pointer used by older screens and imports.
CREATE TABLE IF NOT EXISTS record_product_matches (
  record_id TEXT NOT NULL,
  product_id TEXT NOT NULL,
  brand_id TEXT NOT NULL,
  confidence REAL NOT NULL DEFAULT 0,
  match_type TEXT NOT NULL DEFAULT 'auto',
  evidence_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (record_id, product_id)
);

-- Gladia-style editorial workflow: collected or manually seeded creators first
-- enter a candidate pool, then a reviewer promotes the representative set that
-- is allowed into the curated landscape/map.
CREATE TABLE IF NOT EXISTS creator_candidates (
  id TEXT PRIMARY KEY,
  brand_id TEXT NOT NULL,
  platform TEXT NOT NULL,
  identity_key TEXT NOT NULL,
  handle TEXT,
  name TEXT,
  url TEXT,
  avatar_url TEXT,
  review_status TEXT NOT NULL DEFAULT 'pending', -- pending|approved|priority|rejected
  relationship_status TEXT NOT NULL DEFAULT 'potential', -- potential|contacted|collaborating|past
  discovery_source TEXT NOT NULL DEFAULT 'collected', -- collected|manual|manual+collected
  relevance_score REAL NOT NULL DEFAULT 0,
  follower_count INTEGER NOT NULL DEFAULT 0,
  post_count INTEGER NOT NULL DEFAULT 0,
  collab_count INTEGER NOT NULL DEFAULT 0,
  sponsored_count INTEGER NOT NULL DEFAULT 0,
  total_views INTEGER NOT NULL DEFAULT 0,
  total_engagement INTEGER NOT NULL DEFAULT 0,
  evidence_count INTEGER NOT NULL DEFAULT 0,
  first_seen TEXT,
  last_seen TEXT,
  last_collab_at TEXT,
  notes TEXT,
  reviewed_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (brand_id, platform, identity_key)
);

CREATE TABLE IF NOT EXISTS creator_candidate_evidence (
  id TEXT PRIMARY KEY,
  candidate_id TEXT NOT NULL,
  brand_id TEXT NOT NULL,
  record_id TEXT,
  product_id TEXT NOT NULL DEFAULT '',
  evidence_type TEXT NOT NULL DEFAULT 'record',
  query TEXT,
  title TEXT,
  excerpt TEXT,
  url TEXT,
  confidence REAL NOT NULL DEFAULT 0,
  occurred_at TEXT,
  evidence_json TEXT,
  created_at TEXT NOT NULL,
  UNIQUE (candidate_id, record_id, product_id, evidence_type)
);

CREATE TABLE IF NOT EXISTS creator_map_snapshots (
  id TEXT PRIMARY KEY,
  brand_id TEXT NOT NULL,
  product_id TEXT NOT NULL DEFAULT '',
  platform TEXT NOT NULL DEFAULT 'all',
  snapshot_date TEXT NOT NULL,
  title TEXT,
  points_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE (brand_id, product_id, platform, snapshot_date)
);

CREATE TABLE IF NOT EXISTS web_monitors (
  id TEXT PRIMARY KEY,
  brand_id TEXT,
  product_id TEXT,
  name TEXT NOT NULL,
  url TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'single_page',
  crawl_limit INTEGER NOT NULL DEFAULT 20,
  icon_url TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  cadence TEXT NOT NULL DEFAULT 'daily',
  check_interval_minutes INTEGER NOT NULL DEFAULT 1440,
  snapshot_interval_minutes INTEGER NOT NULL DEFAULT 1440,
  last_check_at TEXT,
  last_snapshot_at TEXT,
  snapshot_retry_count INTEGER NOT NULL DEFAULT 0,
  next_snapshot_retry_at TEXT,
  last_snapshot_attempt_at TEXT,
  last_change_score REAL NOT NULL DEFAULT 0,
  last_change_summary TEXT,
  last_status TEXT,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS web_snapshots (
  id TEXT PRIMARY KEY,
  monitor_id TEXT NOT NULL,
  brand_id TEXT,
  snapshot_date TEXT NOT NULL,
  url TEXT NOT NULL,
  page_key TEXT,
  final_url TEXT,
  title TEXT,
  screenshot_path TEXT,
  html_path TEXT,
  archive_size INTEGER,
  text_hash TEXT,
  text_excerpt TEXT,
  change_score REAL,
  visual_change_score REAL,
  visual_change_ratio REAL,
  visual_regions_json TEXT,
  summary TEXT,
  changes_json TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS web_snapshot_analyses (
  id TEXT PRIMARY KEY,
  brand_id TEXT,
  monitor_id TEXT,
  start_date TEXT NOT NULL,
  end_date TEXT NOT NULL,
  snapshot_ids_json TEXT NOT NULL,
  result_json TEXT NOT NULL,
  model TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS voc_actions (
  id TEXT PRIMARY KEY,
  record_id TEXT,
  brand_id TEXT,
  source_id TEXT,
  title TEXT NOT NULL,
  description TEXT,
  owner_team TEXT,
  priority TEXT NOT NULL DEFAULT 'medium',
  status TEXT NOT NULL DEFAULT 'open',
  product TEXT,
  topic TEXT,
  due_at TEXT,
  closed_at TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_access_keys (
  id TEXT PRIMARY KEY,
  verifier TEXT NOT NULL UNIQUE,
  pair_until INTEGER
);

CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publications (
  domain TEXT PRIMARY KEY,
  name TEXT,
  icon_url TEXT,
  est_monthly_traffic INTEGER NOT NULL DEFAULT 0,
  traffic_lower INTEGER NOT NULL DEFAULT 0,
  traffic_upper INTEGER NOT NULL DEFAULT 0,
  popularity_rank INTEGER,
  traffic_confidence TEXT NOT NULL DEFAULT 'low',
  traffic_as_of TEXT,
  authority INTEGER NOT NULL DEFAULT 0,
  tier TEXT,
  country TEXT,
  language TEXT,
  source TEXT NOT NULL DEFAULT 'heuristic',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capture_jobs (
  id TEXT PRIMARY KEY,
  monitor_id TEXT NOT NULL,
  brand_id TEXT,
  status TEXT NOT NULL DEFAULT 'queued',
  phase TEXT,
  message TEXT,
  current_url TEXT,
  total_pages INTEGER NOT NULL DEFAULT 0,
  completed_pages INTEGER NOT NULL DEFAULT 0,
  progress INTEGER NOT NULL DEFAULT 0,
  snapshot_ids_json TEXT,
  error TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT
);

-- Hiring intelligence: job posting registry (one row per discovered JD).
CREATE TABLE IF NOT EXISTS job_postings (
  id TEXT PRIMARY KEY,
  brand_id TEXT NOT NULL,
  link_id TEXT,                       -- parent hiring source in `links` (dimension='hiring')
  platform TEXT NOT NULL,            -- boss | linkedin
  external_id TEXT,                  -- platform job id when known
  url TEXT,
  canonical_url TEXT,
  title TEXT,
  department TEXT,
  city TEXT,
  jd_text TEXT,
  jd_hash TEXT,
  business_tags_json TEXT,           -- LLM-derived business direction tags
  status TEXT NOT NULL DEFAULT 'open',  -- open | closed
  posted_at TEXT,
  refreshed_at TEXT,
  first_seen TEXT,
  last_seen TEXT,
  closed_at TEXT,
  last_change_at TEXT,
  last_status TEXT,
  last_error TEXT,
  config_json TEXT,                  -- holds fingerprint for change detection
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Hiring time-series: one snapshot per posting per day (open/closed + JD change).
CREATE TABLE IF NOT EXISTS job_snapshots (
  id TEXT PRIMARY KEY,
  posting_id TEXT NOT NULL,
  brand_id TEXT NOT NULL,
  link_id TEXT,
  snapshot_date TEXT NOT NULL,
  platform TEXT,
  status TEXT,                       -- open | closed
  is_open INTEGER,
  title TEXT,
  department TEXT,
  city TEXT,
  posted_at TEXT,
  refreshed_at TEXT,
  applicant_signal TEXT,
  change_score REAL,
  changes_json TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL
);

CREATE VIEW IF NOT EXISTS visible_job_postings AS
SELECT * FROM job_postings WHERE status != 'unverified';

CREATE VIEW IF NOT EXISTS visible_job_snapshots AS
SELECT * FROM job_snapshots WHERE status IS NOT 'blocked';

-- LinkedIn employee roster for a target company (brand).
CREATE TABLE IF NOT EXISTS linkedin_profiles (
  id TEXT PRIMARY KEY,
  brand_id TEXT NOT NULL,
  link_id TEXT,
  source_type TEXT NOT NULL DEFAULT 'company', -- company | manual
  external_id TEXT,
  name TEXT,
  headline TEXT,
  title TEXT,
  notes TEXT,
  profile_url TEXT,
  canonical_url TEXT,
  avatar_url TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  monitor INTEGER NOT NULL DEFAULT 1,
  last_activity_at TEXT,
  last_profile_change_at TEXT,
  company TEXT,
  last_attempt_at TEXT,
  first_seen TEXT,
  last_seen TEXT,
  last_status TEXT,
  last_error TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Daily LinkedIn profile snapshots for monitored/key people.
CREATE TABLE IF NOT EXISTS linkedin_profile_snapshots (
  id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL,
  brand_id TEXT NOT NULL,
  snapshot_date TEXT NOT NULL,
  company TEXT,
  name TEXT,
  headline TEXT,
  title TEXT,
  status TEXT,
  changes_json TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL
);

-- Chinese summaries keyed to the current feedback title/body.
CREATE TABLE IF NOT EXISTS community_post_summaries (
  record_id TEXT PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
  source_hash TEXT NOT NULL,
  summary TEXT NOT NULL,
  headline TEXT,
  created_at TEXT NOT NULL
);

-- Cached results for LLM-generated summaries and analyses.
CREATE TABLE IF NOT EXISTS llm_summary_cache (
  cache_key TEXT PRIMARY KEY,
  result_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

-- LinkedIn employee activity feed (posts / comments / job changes).
CREATE TABLE IF NOT EXISTS linkedin_activities (
  id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL,
  brand_id TEXT NOT NULL,
  external_id TEXT,
  verified INTEGER NOT NULL DEFAULT 1,
  activity_type TEXT NOT NULL DEFAULT 'post',  -- post | comment | reaction | job_change
  text TEXT,
  url TEXT,
  posted_at TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL
);

"""

# Queries across the API and exports use the same accepted evidence.
SCHEMA += """
CREATE VIEW IF NOT EXISTS visible_linkedin_activities AS
SELECT * FROM linkedin_activities WHERE verified = 1;
"""

# Indexes are created after additive migrations so they can reference
# columns that may have only just been added to a legacy database.
SCHEMA += """
CREATE TABLE IF NOT EXISTS hidden_marketing_ads (
  entity_id TEXT PRIMARY KEY REFERENCES ad_entities(id) ON DELETE CASCADE
);
CREATE VIEW IF NOT EXISTS visible_ad_entities AS
  SELECT * FROM ad_entities a WHERE NOT EXISTS (SELECT 1 FROM hidden_marketing_ads h WHERE h.entity_id=a.id);
CREATE VIEW IF NOT EXISTS visible_ad_events AS
  SELECT * FROM ad_events a WHERE NOT EXISTS (SELECT 1 FROM hidden_marketing_ads h WHERE h.entity_id=a.entity_id);
CREATE VIEW IF NOT EXISTS visible_ad_snapshots AS
  SELECT * FROM ad_snapshots a WHERE NOT EXISTS (SELECT 1 FROM hidden_marketing_ads h WHERE h.entity_id=a.entity_id);
"""

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_records_brand ON records(brand_id);
CREATE INDEX IF NOT EXISTS idx_records_dimension ON records(dimension, channel);
CREATE INDEX IF NOT EXISTS idx_records_occurred ON records(occurred_at);
CREATE INDEX IF NOT EXISTS idx_records_source ON records(source_id);
-- New keys are non-unique so historical duplicates remain readable.
CREATE INDEX IF NOT EXISTS idx_records_dedupe ON records(source_id, external_id)
  WHERE external_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_records_brand_day ON records(brand_id, substr(occurred_at, 1, 10) DESC, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_records_app_history ON records(brand_id, occurred_at)
  WHERE data_type = 'app_metric';
CREATE INDEX IF NOT EXISTS idx_records_reddit_review ON records(brand_id, occurred_at DESC)
  WHERE source_id = 'reddit_search';
CREATE INDEX IF NOT EXISTS idx_records_creator_review ON records(occurred_at DESC, id)
  WHERE channel = 'creators';
CREATE INDEX IF NOT EXISTS idx_ad_entities_brand ON ad_entities(brand_id, platform, last_seen_at);
CREATE INDEX IF NOT EXISTS idx_ad_entities_status ON ad_entities(brand_id, active_status);
CREATE INDEX IF NOT EXISTS idx_ad_snapshots_entity ON ad_snapshots(entity_id, observed_date);
CREATE INDEX IF NOT EXISTS idx_ad_snapshots_brand ON ad_snapshots(brand_id, observed_date);
CREATE INDEX IF NOT EXISTS idx_ad_events_entity ON ad_events(entity_id, event_at);
CREATE INDEX IF NOT EXISTS idx_ad_events_brand ON ad_events(brand_id, event_at);
CREATE INDEX IF NOT EXISTS idx_market_share_snapshots_scope ON market_share_snapshots(country, snapshot_date, brand_id);
CREATE INDEX IF NOT EXISTS idx_source_brand_runs_due ON source_brand_runs(source_id, last_collect_at);
CREATE INDEX IF NOT EXISTS idx_products_brand ON products(brand_id);
CREATE INDEX IF NOT EXISTS idx_links_brand ON links(brand_id, dimension, channel);
CREATE INDEX IF NOT EXISTS idx_sales_metrics_brand ON sales_metrics(brand_id, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_sales_metrics_link ON sales_metrics(link_id, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_sales_listings_brand ON sales_listings(brand_id, channel);
CREATE INDEX IF NOT EXISTS idx_sales_listings_link ON sales_listings(link_id);
CREATE INDEX IF NOT EXISTS idx_web_snapshots_monitor ON web_snapshots(monitor_id, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_web_snapshot_analyses_range ON web_snapshot_analyses(brand_id, monitor_id, start_date, end_date);
CREATE INDEX IF NOT EXISTS idx_voc_actions_status ON voc_actions(status, brand_id);
CREATE INDEX IF NOT EXISTS idx_creators_brand ON creators(brand_id, platform);
CREATE INDEX IF NOT EXISTS idx_record_product_matches_brand ON record_product_matches(brand_id, product_id);
CREATE INDEX IF NOT EXISTS idx_record_product_matches_record ON record_product_matches(record_id);
CREATE INDEX IF NOT EXISTS idx_creator_candidates_brand ON creator_candidates(brand_id, review_status, platform);
CREATE INDEX IF NOT EXISTS idx_creator_candidate_evidence_candidate ON creator_candidate_evidence(candidate_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_creator_candidate_evidence_product ON creator_candidate_evidence(brand_id, product_id);
CREATE INDEX IF NOT EXISTS idx_creator_map_snapshots_scope ON creator_map_snapshots(brand_id, product_id, platform, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_job_postings_brand ON job_postings(brand_id, platform);
CREATE INDEX IF NOT EXISTS idx_job_postings_link ON job_postings(link_id);
CREATE INDEX IF NOT EXISTS idx_job_snapshots_brand ON job_snapshots(brand_id, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_job_snapshots_posting ON job_snapshots(posting_id, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_li_profiles_brand ON linkedin_profiles(brand_id);
CREATE INDEX IF NOT EXISTS idx_li_profile_snapshots_profile ON linkedin_profile_snapshots(profile_id, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_li_profile_snapshots_brand ON linkedin_profile_snapshots(brand_id, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_li_activities_brand ON linkedin_activities(brand_id, posted_at);
CREATE INDEX IF NOT EXISTS idx_li_activities_profile ON linkedin_activities(profile_id, posted_at);
"""


_DB_BUSY_TIMEOUT_MS = max(1_000, int(os.environ.get("MONITOR_DB_BUSY_TIMEOUT_MS", "5_000")))
_DB_LOCK_RETRIES = max(1, int(os.environ.get("MONITOR_DB_LOCK_RETRIES", "6")))


class ResilientConnection(sqlite3.Connection):
    """Retry transient SQLite writer races instead of failing the request."""

    @staticmethod
    def _is_busy(exc: sqlite3.OperationalError) -> bool:
        message = str(exc).lower()
        return any(text in message for text in ("database is locked", "database table is locked", "database is busy"))

    def _retry(self, operation, *args, **kwargs):
        delay = 0.05
        for attempt in range(_DB_LOCK_RETRIES):
            try:
                return operation(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                if not self._is_busy(exc) or attempt >= _DB_LOCK_RETRIES - 1:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 1.0)

    def execute(self, sql, parameters=()):
        return self._retry(super().execute, sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        return self._retry(super().executemany, sql, seq_of_parameters)

    def executescript(self, sql_script):
        return self._retry(super().executescript, sql_script)


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: FastAPI may run a sync dependency's setup and the
    # path operation on different threadpool workers, so a per-request connection
    # can legitimately move across threads (never used concurrently).
    # Keep write transactions short. Collectors perform network and browser
    # work while they hold a connection, so sqlite's default implicit
    # transaction can otherwise keep the database write lock for the entire
    # crawl. Autocommit makes each statement release its lock immediately;
    # callers that need an atomic operation can still use an explicit BEGIN.
    conn = sqlite3.connect(
        DB_PATH,
        timeout=_DB_BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
        factory=ResilientConnection,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(f"PRAGMA busy_timeout={_DB_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA wal_autocheckpoint=1000")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


# Additive migrations for databases created by earlier versions.
MIGRATIONS = [
    ("reddit_collection_schedule", "provider", "TEXT NOT NULL DEFAULT 'reddit'"),
    ("records", "brand_id", "TEXT"),
    ("records", "product_id", "TEXT"),
    ("records", "link_id", "TEXT"),
    ("records", "dimension", "TEXT"),
    ("records", "channel", "TEXT"),
    ("records", "metrics_json", "TEXT"),
    ("web_monitors", "brand_id", "TEXT"),
    ("web_monitors", "product_id", "TEXT"),
    ("web_monitors", "check_interval_minutes", "INTEGER NOT NULL DEFAULT 1440"),
    ("web_monitors", "snapshot_interval_minutes", "INTEGER NOT NULL DEFAULT 1440"),
    ("web_monitors", "last_check_at", "TEXT"),
    ("web_monitors", "snapshot_retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("web_monitors", "next_snapshot_retry_at", "TEXT"),
    ("web_monitors", "last_snapshot_attempt_at", "TEXT"),
    ("web_monitors", "last_change_score", "REAL NOT NULL DEFAULT 0"),
    ("web_monitors", "last_change_summary", "TEXT"),
    ("web_snapshots", "brand_id", "TEXT"),
    ("web_snapshots", "archive_size", "INTEGER"),
    ("web_snapshots", "visual_change_score", "REAL"),
    ("web_snapshots", "visual_change_ratio", "REAL"),
    ("web_snapshots", "visual_regions_json", "TEXT"),
    ("sources", "tier", "INTEGER NOT NULL DEFAULT 1"),
    ("sources", "needs_credentials", "INTEGER NOT NULL DEFAULT 0"),
    ("sources", "credential_key", "TEXT"),
    ("sources", "cadence", "TEXT NOT NULL DEFAULT 'daily'"),
    ("sources", "last_collect_at", "TEXT"),
    ("sources", "last_status", "TEXT"),
    ("sources", "last_error", "TEXT"),
    ("sources", "item_count", "INTEGER NOT NULL DEFAULT 0"),
    ("voc_actions", "brand_id", "TEXT"),
    ("voc_actions", "updated_at", "TEXT"),
    ("community_post_summaries", "headline", "TEXT"),
    ("brands", "is_competitor", "INTEGER NOT NULL DEFAULT 0"),
    ("brands", "is_primary", "INTEGER NOT NULL DEFAULT 0"),
    ("brands", "slug", "TEXT"),
    ("brands", "updated_at", "TEXT"),
    ("brands", "headcount_reference_json", "TEXT"),
    ("sales_metrics", "asin", "TEXT"),
    ("sales_metrics", "bsr", "INTEGER"),
    ("sales_metrics", "category_rank", "INTEGER"),
    ("sales_metrics", "subcategory_rank", "INTEGER"),
    ("sales_metrics", "category_name", "TEXT"),
    ("sales_metrics", "subcategory_name", "TEXT"),
    ("sales_metrics", "title", "TEXT"),
    ("sales_metrics", "image_url", "TEXT"),
    ("sales_metrics", "estimate_method", "TEXT"),
    ("sales_metrics", "estimate_confidence", "TEXT"),
    ("sales_metrics", "estimate_period_days", "REAL"),
    ("sales_metrics", "change_score", "REAL"),
    ("sales_metrics", "changes_json", "TEXT"),
    ("publications", "traffic_lower", "INTEGER NOT NULL DEFAULT 0"),
    ("publications", "traffic_upper", "INTEGER NOT NULL DEFAULT 0"),
    ("publications", "popularity_rank", "INTEGER"),
    ("publications", "traffic_confidence", "TEXT NOT NULL DEFAULT 'low'"),
    ("publications", "traffic_as_of", "TEXT"),
    ("linkedin_profiles", "source_type", "TEXT NOT NULL DEFAULT 'company'"),
    ("linkedin_profiles", "notes", "TEXT"),
    ("linkedin_profiles", "company", "TEXT"),
    ("linkedin_activities", "verified", "INTEGER NOT NULL DEFAULT 1"),
    ("linkedin_profiles", "last_attempt_at", "TEXT"),
    ("linkedin_profile_snapshots", "company", "TEXT"),
    ("linkedin_profiles", "last_profile_change_at", "TEXT"),
    ("market_share_snapshots", "app_rating", "REAL"),
    ("mcp_access_keys", "pair_until", "INTEGER"),
    ("market_share_snapshots", "app_store_apps", "INTEGER NOT NULL DEFAULT 0"),
]


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)
        for table, column, ddl in MIGRATIONS:
            try:
                _ensure_column(conn, table, column, ddl)
            except sqlite3.OperationalError:
                pass
        # Preserve pending retries from versions that reported resource
        # deferrals as capture failures.
        conn.execute("""
            UPDATE web_monitors SET last_status = 'deferred'
            WHERE last_status = 'error' AND next_snapshot_retry_at IS NOT NULL
              AND (last_error LIKE '截图暂缓：%' OR last_error LIKE '截图已结束以保护服务器：%')
        """)
        # Older installations already have sales snapshots, but those rows
        # predate the fallback estimate and explicit category-rank columns.
        # Run the idempotent migration after additive columns exist so the
        # first restart immediately makes the historical data usable.  Keep
        # the import local to avoid a db -> connector import cycle at module
        # load time.
        from .connectors.sales.estimates import backfill_sales_metrics

        try:
            backfill_sales_metrics(conn)
        except Exception:
            # Historical estimate backfill is opportunistic. A malformed or
            # very large legacy row must not prevent the API from starting;
            # the next maintenance run can retry it after the service is up.
            logger.exception("Sales metric backfill failed during startup")
        conn.executescript(INDEXES)
        _backfill_brand_ids(conn)
        _repair_legacy_sentiment_false_positives(conn)
        _cleanup_fake_boss_login_postings(conn)
        conn.execute("BEGIN IMMEDIATE")
        _repair_feedback_context_labels(conn)
        _repair_linkedin_login_postings(conn)
        _repair_linkedin_people(conn)
        from .instagram_accounts import seed_plaud_accounts
        seed_plaud_accounts(conn)
        from .connectors.hiring.ashby import seed_pocket_careers
        seed_pocket_careers(conn)
        from .brand_sources import reconcile_marketing_sources
        reconcile_marketing_sources(conn)
        from .brand_sources import review_legacy_ads
        review_legacy_ads(conn)


def _repair_linkedin_people(conn: sqlite3.Connection) -> None:
    from .connectors.hiring.linkedin import linkedin_login_page
    from .connectors.hiring.people_evidence import login_identity, page_chrome, post_source, profile_key

    key = "migration.linkedin_people_evidence.v1"
    if conn.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone():
        return
    for profile in conn.execute("SELECT * FROM linkedin_profiles").fetchall():
        profile_id = profile["id"]
        history = conn.execute("SELECT * FROM linkedin_profile_snapshots WHERE profile_id = ? "
                               "ORDER BY snapshot_date, created_at", (profile_id,)).fetchall()
        latest = None
        confirmed = {}
        for snap in history:
            try:
                raw = json.loads(snap["raw_json"] or "{}")
            except ValueError:
                raw = {}
            source = raw.get("final_url") if isinstance(raw, dict) else ""
            if linkedin_login_page(source or "", snap["name"]) or any(
                login_identity(snap[field]) for field in ("name", "headline", "title")
            ):
                conn.execute("DELETE FROM linkedin_profile_snapshots WHERE id = ?", (snap["id"],))
                continue
            changes = []
            if latest:
                for field in ("title", "company"):
                    old, new = latest[field], snap[field]
                    if old and new and old.casefold() != new.casefold():
                        changes.append({"field": field, "from": old, "to": new})
            if changes:
                confirmed[snap["snapshot_date"]] = changes
            conn.execute("UPDATE linkedin_profile_snapshots SET changes_json = ? WHERE id = ?",
                         (json.dumps(changes, ensure_ascii=False), snap["id"]))
            latest = snap

        seen = set()
        activities = conn.execute("SELECT * FROM linkedin_activities WHERE profile_id = ? ORDER BY created_at, id",
                                  (profile_id,)).fetchall()
        for row in activities:
            if row["activity_type"] == "profile_change":
                day = (row["posted_at"] or row["created_at"])[:10]
                changes = confirmed.get(day)
                valid = bool(changes and profile_key(row["url"]) and
                             profile_key(row["url"]) == profile_key(profile["profile_url"]))
                if valid:
                    confirmed.pop(day)
                    labels = {"title": "职位", "company": "公司"}
                    body = "；".join(f"{labels[c['field']]}：{c['from']} → {c['to']}" for c in changes)
                    conn.execute("UPDATE linkedin_activities SET text = ?, raw_json = ? WHERE id = ?",
                                 (body, json.dumps({"changes": changes}, ensure_ascii=False), row["id"]))
            elif page_chrome(row["text"]):
                conn.execute("DELETE FROM linkedin_activities WHERE id = ?", (row["id"],))
                continue
            else:
                ext, source = post_source(row["url"])
                valid = bool(ext and row["text"] and ext not in seen)
                if valid:
                    seen.add(ext)
                    conn.execute("UPDATE linkedin_activities SET external_id = ?, url = ? WHERE id = ?",
                                 (ext, source, row["id"]))
            conn.execute("UPDATE linkedin_activities SET verified = ? WHERE id = ?", (int(valid), row["id"]))

        attempt = max(filter(None, [history[-1]["created_at"] if history else None,
                                    profile["last_seen"] if profile["last_status"] else None]), default=None)
        conn.execute("UPDATE linkedin_profiles SET last_attempt_at = ?, "
                     "last_activity_at = (SELECT MAX(created_at) FROM visible_linkedin_activities WHERE profile_id = ?), "
                     "last_profile_change_at = (SELECT MAX(created_at) FROM visible_linkedin_activities "
                     "WHERE profile_id = ? AND activity_type = 'profile_change') WHERE id = ?",
                     (attempt, profile_id, profile_id, profile_id))
        if any(login_identity(profile[field]) for field in ("name", "headline", "title")):
            fields = [latest[field] if latest and latest[field] else
                      (None if login_identity(profile[field]) else profile[field])
                      for field in ("name", "headline", "title")]
            conn.execute("UPDATE linkedin_profiles SET name = ?, headline = ?, title = ?, last_seen = ?, "
                         "last_status = 'blocked', last_error = 'LinkedIn 返回了登录页。' WHERE id = ?",
                         (*fields, latest["created_at"] if latest else None, profile_id))
    conn.execute("INSERT INTO settings (key, value, updated_at) VALUES (?, 'done', ?)", (key, utc_now()))


def _repair_linkedin_login_postings(conn: sqlite3.Connection) -> None:
    """Keep login captures for diagnostics, out of job history and reporting."""
    key = "migration.linkedin_login_postings.v1"
    if conn.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone():
        return
    from .connectors.hiring.linkedin import parse_linkedin_job_title

    for posting in conn.execute("SELECT id, title, jd_text FROM job_postings WHERE platform = 'linkedin'"):
        broken = bool(posting["title"] and not parse_linkedin_job_title(posting["title"])[0])
        history = conn.execute(
            "SELECT id, title, city, status, is_open, changes_json, created_at FROM job_snapshots "
            "WHERE posting_id = ? ORDER BY snapshot_date DESC, created_at DESC",
            (posting["id"],),
        ).fetchall()
        title = city = status = closed_at = last_change = None
        prior_title = prior_city = prior_status = None
        touched = False
        for snap in history:
            name, location = parse_linkedin_job_title(snap["title"])
            try:
                changes = json.loads(snap["changes_json"] or "[]")
            except (TypeError, ValueError):
                changes = []
            if not isinstance(changes, list):
                changes = []
            fields = {c["field"]: c for c in changes if isinstance(c, dict) and isinstance(c.get("field"), str)}
            previous = fields.get("title", {}).get("from")
            previous_title, previous_city = parse_linkedin_job_title(previous if isinstance(previous, str) else "")
            if snap["title"] and not name:
                conn.execute("UPDATE job_snapshots SET status = 'blocked' WHERE id = ?", (snap["id"],))
                touched = True
                # A same-day recapture may have replaced the only good snapshot.
                # Its previous title can still survive in the recorded difference.
                if previous_title and not prior_title:
                    prior_title, prior_city = previous_title, previous_city
                    prior_open = fields.get("is_open", {}).get("from", snap["is_open"])
                    if prior_open in (0, 1):
                        prior_status = "open" if prior_open else "closed"
                continue
            if not title and name:
                title, city = name, snap["city"] or location
                status = snap["status"] or ("closed" if snap["is_open"] == 0 else "open")
                closed_at = snap["created_at"] if status == "closed" else None
            if isinstance(previous, str) and previous.strip() and not previous_title:
                # This comparison used the login page as its baseline.
                conn.execute("UPDATE job_snapshots SET changes_json = '[]', change_score = 0 WHERE id = ?", (snap["id"],))
                touched = True
            elif fields and not last_change:
                last_change = snap["created_at"]
        if broken:
            if not title:
                title, city, status = prior_title, prior_city, prior_status
            jd = posting["jd_text"] or ""
            if (not parse_linkedin_job_title(jd)[0] or any(marker in jd.casefold() for marker in
                    ("by clicking continue to join or sign in", "password (6+ characters)", "log in or sign up"))):
                jd = ""
            conn.execute(
                """UPDATE job_postings SET title = ?, city = COALESCE(NULLIF(?, ''), city),
                   status = ?, closed_at = CASE WHEN ? = 'closed' THEN COALESCE(closed_at, ?) END,
                   jd_text = ?, jd_hash = CASE WHEN ? = '' THEN NULL ELSE jd_hash END,
                   config_json = json_remove(CASE WHEN json_valid(config_json) THEN config_json ELSE '{}' END, '$.fingerprint'),
                   last_change_at = ?, last_status = 'blocked', last_error = 'LinkedIn 返回登录页。', updated_at = ?
                   WHERE id = ?""",
                (title or "", city, status or "unverified", status, closed_at, jd, jd, last_change, utc_now(), posting["id"]),
            )
        elif touched:
            conn.execute("UPDATE job_postings SET last_change_at = ?, updated_at = ? WHERE id = ?",
                         (last_change, utc_now(), posting["id"]))
    conn.execute("INSERT INTO settings (key, value, updated_at) VALUES (?, 'done', ?)", (key, utc_now()))


def _cleanup_fake_boss_login_postings(conn: sqlite3.Connection) -> None:
    """Remove legacy login pages that older Boss fallback logic stored as jobs."""
    rows = conn.execute(
        """
        SELECT id FROM job_postings
        WHERE platform = 'boss'
          AND lower(COALESCE(url, '')) NOT LIKE '%/job_detail/%'
          AND (
            lower(COALESCE(title, '')) LIKE '%boss直聘注册登录%'
            OR lower(COALESCE(title, '')) LIKE '%boss直聘在线注册登录%'
            OR lower(COALESCE(url, '')) LIKE '%/web/user/%'
          )
        """
    ).fetchall()
    for row in rows:
        conn.execute("DELETE FROM job_snapshots WHERE posting_id = ?", (row["id"],))
        conn.execute("DELETE FROM job_postings WHERE id = ?", (row["id"],))


def _repair_legacy_sentiment_false_positives(conn: sqlite3.Connection) -> None:
    """Repair records misclassified by the old substring keyword matcher.

    Before keyword boundaries were enforced, words such as the Spanish
    ``grabadoras`` matched the English negative token ``bad``.  Re-analyse
    only rows that still contain that exact legacy pattern and have no current
    negative evidence, so explicitly supplied genuine negative labels remain
    untouched.
    """
    migration_key = "migration.legacy_sentiment_false_positives.v1"
    if conn.execute("SELECT 1 FROM settings WHERE key = ?", (migration_key,)).fetchone():
        return

    from .nlp import NEGATIVE_TERMS, _term_matches, analyze_text

    rows = conn.execute(
        "SELECT id, title, body, sentiment FROM records WHERE sentiment = 'negative'"
    ).fetchall()
    for row in rows:
        text = f"{row['title'] or ''} {row['body'] or ''}".strip()
        lowered = text.lower()
        # The old implementation ran the full NLP analyzer for every negative
        # record on every startup.  A deployment with a few thousand long
        # records could therefore spend minutes before uvicorn answered health
        # checks.  First do the cheap substring check and only analyze rows
        # that can actually contain a legacy false-positive match.
        legacy_matches = [
            term for term in NEGATIVE_TERMS
            if term in lowered and not _term_matches(lowered, term)
        ]
        if not legacy_matches:
            continue
        try:
            analysis = analyze_text(text)
        except Exception:
            logger.exception("Failed to repair legacy sentiment for record %s", row["id"])
            continue
        explanation = analysis.get("sentiment_explanation") or {}
        if analysis["sentiment"] == "negative" or explanation.get("negative_terms"):
            continue
        conn.execute(
            """
            UPDATE records
            SET sentiment = ?, sentiment_score = ?, intent = ?, topics_json = ?
            WHERE id = ?
            """,
            (
                analysis["sentiment"],
                analysis["sentiment_score"],
                analysis["intent"],
                json.dumps(analysis["topics"], ensure_ascii=False),
                row["id"],
            ),
        )
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (migration_key, "done", utc_now()),
    )


def _repair_feedback_context_labels(conn: sqlite3.Connection) -> None:
    """Refresh collected posts whose stored labels still match the old heuristic."""
    from .nlp import _analyze_signals, feedback_signal_text

    key = "migration.feedback_context_labels.v1"
    if conn.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone():
        return
    rows = conn.execute(
        """SELECT id, title, body, sentiment, sentiment_score, intent FROM records
           WHERE source_id NOT IN ('manual', 'manual_csv') AND
             (title LIKE '%stopped%' OR body LIKE '%stopped%' OR
              (intent = 'request' AND (title LIKE '%need%' OR body LIKE '%need%')))"""
    )
    for row in rows:
        text = f"{row['title'] or ''} {row['body'] or ''}"
        original = text.lower()
        signals = feedback_signal_text(original)
        if signals == original:
            continue
        fields = ("sentiment", "sentiment_score", "intent")
        old = _analyze_signals(text, original)
        if any(row[field] != old[field] for field in fields):
            continue
        new = _analyze_signals(text, signals)
        if any(new[field] != old[field] for field in fields):
            conn.execute(
                "UPDATE records SET sentiment = ?, sentiment_score = ?, intent = ? WHERE id = ?",
                (new["sentiment"], new["sentiment_score"], new["intent"], row["id"]),
            )
    conn.execute("INSERT INTO settings (key, value, updated_at) VALUES (?, 'done', ?)", (key, utc_now()))


def _backfill_brand_ids(conn: sqlite3.Connection) -> None:
    """Link legacy text `brand` values on records to canonical brand rows."""
    has_legacy = {row["name"] for row in conn.execute("PRAGMA table_info(records)")}
    if "brand" not in has_legacy:
        return
    rows = conn.execute(
        "SELECT DISTINCT brand FROM records WHERE brand IS NOT NULL AND brand != '' "
        "AND (brand_id IS NULL OR brand_id = '')"
    ).fetchall()
    for row in rows:
        name = (row["brand"] or "").strip()
        if not name:
            continue
        existing = conn.execute(
            "SELECT id FROM brands WHERE lower(name) = lower(?)", (name,)
        ).fetchone()
        brand_id = existing["id"] if existing else new_id()
        if not existing:
            now = utc_now()
            # Some legacy databases used a stricter brands table with required
            # source/JSON columns. Build the insert from the columns that are
            # actually present so record backfilling works across both schemas.
            brand_columns = {item["name"] for item in conn.execute("PRAGMA table_info(brands)")}
            insert_values = {
                "id": brand_id,
                "name": name,
                "created_at": now,
                "updated_at": now,
                "source_url": "",
                "source_kind": "legacy",
                "monitoring_keywords_json": "[]",
                "raw_json": "{}",
                "social_links_json": "{}",
                "ecommerce_links_json": "{}",
            }
            selected = [column for column in insert_values if column in brand_columns]
            placeholders = ", ".join("?" for _ in selected)
            conn.execute(
                f"INSERT INTO brands ({', '.join(selected)}) VALUES ({placeholders})",
                [insert_values[column] for column in selected],
            )
        conn.execute(
            "UPDATE records SET brand_id = ? WHERE brand = ? AND (brand_id IS NULL OR brand_id = '')",
            (brand_id, name),
        )


def row_to_dict(row: sqlite3.Row | None) -> dict:
    return dict(row) if row is not None else {}
