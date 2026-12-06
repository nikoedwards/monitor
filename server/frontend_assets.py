"""Serve the compressed variants emitted by the frontend build."""
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException


def preferred_encodings(value: str) -> list[str]:
    qualities = {}
    for entry in value.lower().split(","):
        encoding, _, params = entry.partition(";")
        try:
            qualities[encoding.strip()] = float(params.strip().removeprefix("q=")) if params else 1.0
        except ValueError:
            continue
    def quality(encoding):
        return qualities.get(encoding, qualities.get("*", 0))

    return sorted((name for name in ("br", "gzip") if quality(name) > 0), key=quality, reverse=True)


class FrontendAssets(StaticFiles):
    async def get_response(self, path, scope):
        if not path.endswith((".js", ".css")):
            return await super().get_response(path, scope)
        headers = Headers(scope=scope)
        encodings = [] if "range" in headers else preferred_encodings(headers.get("accept-encoding", ""))
        for encoding in encodings:
            extension = ".br" if encoding == "br" else ".gz"
            try:
                response = await super().get_response(path + extension, scope)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
            else:
                response.headers["Content-Encoding"] = encoding
                if response.status_code != 304:
                    response.headers["Content-Type"] = "text/javascript" if path.endswith(".js") else "text/css"
                response.headers.add_vary_header("Accept-Encoding")
                return response
        response = await super().get_response(path, scope)
        response.headers.add_vary_header("Accept-Encoding")
        return response
