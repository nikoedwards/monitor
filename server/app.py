"""Monitor Intelligence Hub — FastAPI application entry point.

A brand-rooted, connector-driven brand/competitor intelligence hub.
Run: `python server/app.py` (serves the built SPA from ./dist).
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import os
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import analysis_jobs
from .analysis_timing import ANALYSIS_PATHS, time_analysis_request
from .access_gate import AccessGate
from .config import DIST, HOST, PORT, SCHEDULER_ENABLED, SNAPSHOT_DIR, apply_credential_overrides
from .connectors.registry import sync_to_db
from .db import db, init_db
from .dashboard_compression import DashboardCompression
from .frontend_assets import FrontendAssets
from .domains import brands, content, creators, hiring, insights, integrations, market_share, sales, settings, sources, web
from . import media
from . import remote_mcp
from . import mcp_keys
from .scheduler import start_scheduler
from .snapshot import upgrade_snapshot_archives, upgrade_snapshot_fallback_images


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    with db() as conn:
        sync_to_db(conn)
        stored = {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM settings").fetchall()}
        apply_credential_overrides(stored)
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    # Deployment preflight disables the scheduler and mounts production
    # snapshots read-only. Snapshot migrations are maintenance work and would
    # otherwise scan every archive before the candidate can answer health
    # checks. Run them during normal writable production startup only.
    upgraded_archives = upgrade_snapshot_archives() if SCHEDULER_ENABLED else 0
    migrated_fallbacks = upgrade_snapshot_fallback_images() if SCHEDULER_ENABLED else {}
    if upgraded_archives or migrated_fallbacks:
        root = SNAPSHOT_DIR.resolve()
        with db() as conn:
            for old_name, new_name in migrated_fallbacks.items():
                conn.execute(
                    "UPDATE web_snapshots SET screenshot_path = ? WHERE screenshot_path = ?",
                    (new_name, old_name),
                )
            rows = conn.execute("SELECT id, html_path FROM web_snapshots WHERE html_path IS NOT NULL").fetchall()
            for row in rows:
                path = (SNAPSHOT_DIR / row["html_path"]).resolve()
                if path.parent == root and path.is_file():
                    conn.execute("UPDATE web_snapshots SET archive_size = ? WHERE id = ?", (path.stat().st_size, row["id"]))
    start_scheduler()
    async with remote_mcp.mcp.session_manager.run():
        yield


app = FastAPI(title="Monitor Intelligence Hub", version="1.0.0", lifespan=lifespan)
app.add_middleware(DashboardCompression)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def secure_snapshot_archives(request, call_next):
    """Force archived HTML into an opaque, offline sandbox even when opened directly."""
    response = await (time_analysis_request(request, call_next) if request.url.path.lower() in ANALYSIS_PATHS else call_next(request))
    path = request.url.path.lower()
    snapshot_image = path.startswith("/api/web/snapshots/") and path.endswith(("/comparison", "/preview")) and response.status_code < 400
    if path.startswith("/api/") and not snapshot_image and not path.startswith(("/api/media/thumbnail", "/api/media/cache/", "/api/media/social-cover/")):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    if path.startswith("/snapshots/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    if path.startswith("/snapshots/") and path.endswith(".html"):
        response.headers["Content-Security-Policy"] = (
            "sandbox allow-scripts; default-src 'none'; img-src data: blob:; "
            "style-src 'unsafe-inline' data:; font-src data:; script-src 'unsafe-inline' data: blob:; "
            "media-src data: blob:; connect-src 'none'; frame-src 'none'; form-action 'none'; "
            "base-uri 'none'; object-src 'none'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
    return response


if access_code := os.environ.get("MONITOR_ACCESS_CODE", "").strip():
    app.add_middleware(AccessGate, code=access_code)


for module in (brands, content, creators, sales, web, sources, insights, integrations, market_share, hiring, settings, media):
    app.include_router(module.router)

app.add_route("/mcp", remote_mcp.http_app, methods=["GET", "POST", "DELETE"])
app.include_router(mcp_keys.router)
app.include_router(analysis_jobs.router)


@app.get("/api/health")
def health():
    return {"ok": True}


# Static assets (built SPA) + snapshot files.
#
# The route must be registered before FastAPI starts its lifespan.  On a fresh
# install (or a newly mounted volume) the snapshots directory does not exist at
# import time; creating it only inside ``lifespan`` meant this mount was skipped
# for the entire process, even though captures were written there afterwards.
SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/snapshots", StaticFiles(directory=str(SNAPSHOT_DIR)), name="snapshots")

_ASSETS = DIST / "assets"
if _ASSETS.exists():
    app.mount("/assets", FrontendAssets(directory=str(_ASSETS)), name="assets")


@app.get("/{full_path:path}")
def spa(full_path: str):
    if full_path.startswith("api/"):
        return JSONResponse({"detail": "Not found"}, status_code=404)
    index = DIST / "index.html"
    candidate = DIST / full_path
    if full_path and candidate != index and candidate.is_file():
        return FileResponse(str(candidate))
    if index.is_file():
        return FileResponse(str(index), headers={"Cache-Control": "no-cache, must-revalidate"})
    return JSONResponse(
        {"detail": "Frontend not built. Run `npm run build` first."}, status_code=503
    )


def main() -> None:
    print(f"Monitor Intelligence Hub running at http://{HOST}:{PORT}")
    # Bound concurrent connections so scanner traffic cannot exhaust the
    # process thread budget and starve the background collectors.
    uvicorn.run(
        app,
        host=HOST,
        port=PORT,
        log_level="info",
        limit_concurrency=100,
        timeout_keep_alive=5,
    )


if __name__ == "__main__":
    main()
