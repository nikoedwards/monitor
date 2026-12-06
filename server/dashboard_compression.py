"""Compress large dashboard reads when serving the application directly."""
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware

from .frontend_assets import preferred_encodings


class DashboardCompression:
    def __init__(self, app):
        self.app = app
        self.compressed = GZipMiddleware(app, minimum_size=2048, compresslevel=3)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "GET":
            path = scope["path"]
            # Only bulk dashboard reads. Media, keys and streamed jobs keep
            # their original transport behavior.
            if path in BULK_READS:
                headers = Headers(scope=scope)
                if "range" not in headers and "gzip" in preferred_encodings(headers.get("accept-encoding", "")):
                    return await self.compressed(scope, receive, send)
        await self.app(scope, receive, send)


BULK_READS = {
    "/api/overview", "/api/compare", "/api/records", "/api/market-share",
    "/api/market-share/trend", "/api/market-share/observations", "/api/market-share/growth",
    "/api/web/monitors", "/api/web/snapshots", "/api/web/summary",
    "/api/marketing/overview", "/api/marketing/summary", "/api/sales/summary", "/api/sales/metrics",
    "/api/sources", "/api/sources/status",
    "/api/hiring/summary", "/api/hiring/postings", "/api/voc/summary",
    "/api/voc/records", "/api/creators/summary", "/api/creators/roster",
}
