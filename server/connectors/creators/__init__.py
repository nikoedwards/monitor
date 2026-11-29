"""Creator provider registry for API and logged-out public-web collection."""
from __future__ import annotations

import sqlite3

from ...config import CREDENTIALS
from .base import PLATFORM_LABELS, PLATFORMS, CreatorPost, CreatorProvider, detect_collaboration
__all__ = [
    "PLATFORMS",
    "PLATFORM_LABELS",
    "CreatorPost",
    "CreatorProvider",
    "detect_collaboration",
    "pick_provider",
    "creator_credential",
]

def creator_credential(conn: sqlite3.Connection, key: str) -> str:
    """Settings-table override wins over the env-provided credential."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row and (row["value"] or "").strip():
        return row["value"].strip()
    return (CREDENTIALS.get(key) or "").strip()


def pick_provider(platform: str, conn: sqlite3.Connection) -> CreatorProvider | None:
    if platform == "youtube":
        from .youtube import YouTubeProvider, YouTubePublicProvider

        key = creator_credential(conn, "youtube_api_key")
        return YouTubeProvider(key) if key else YouTubePublicProvider()
    if platform in {"instagram", "tiktok"}:
        from .index_search import IndexedCreatorProvider

        ensemble_token = creator_credential(conn, "ensembledata_token")
        if ensemble_token:
            from .thirdparty import ThirdPartyCreatorProvider

            provider = ThirdPartyCreatorProvider(platform, ensemble_token)
            if platform == "tiktok":
                return provider
        else:
            from .public_search import PublicSearchCreatorProvider

            provider = PublicSearchCreatorProvider(platform)
        return IndexedCreatorProvider(platform, provider)
    if platform == "x":
        bearer_token = creator_credential(conn, "x_bearer_token")
        if bearer_token:
            from .x_api import XApiCreatorProvider

            return XApiCreatorProvider(bearer_token)
        from .index_search import IndexedCreatorProvider

        return IndexedCreatorProvider("x")
    return None
