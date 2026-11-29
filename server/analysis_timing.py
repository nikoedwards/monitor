"""HTTP timings for user-facing model analysis requests."""
import logging
import time
import uuid

from .ai import analysis_trace

ANALYSIS_PATHS = {
    "/api/brands/ai-draft", "/api/compare/summary", "/api/creators/report", "/api/hiring/analyze",
    "/api/hiring/org-estimate", "/api/hiring/strategic-signals", "/api/insights/summary",
    "/api/marketing/overview/summary", "/api/overview/summary", "/api/records/community-summaries",
    "/api/sales/listings/automap", "/api/voc/record-summaries", "/api/web/analyze",
}
_analysis_log = logging.getLogger("uvicorn.error.monitor.analysis_http")


async def time_analysis_request(request, call_next):
    path = request.url.path
    trace_id = uuid.uuid4().hex
    token = analysis_trace.set(trace_id)
    started = time.monotonic()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        elapsed = (time.monotonic() - started) * 1000
        response.headers["Server-Timing"] = f'analysis;dur={elapsed:.1f};desc="{trace_id}"'
        return response
    finally:
        kind = next((flag for flag in ("cached_only", "poll", "refresh")
                     if request.query_params.get(flag) == "true"), "request")
        _analysis_log.info("AI HTTP trace=%s endpoint=%s kind=%s status=%d elapsed_ms=%.1f",
                           trace_id, path, kind, status, (time.monotonic() - started) * 1000)
        analysis_trace.reset(token)
