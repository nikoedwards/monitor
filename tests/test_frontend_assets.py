import gzip
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from server.dashboard_compression import DashboardCompression
from server.frontend_assets import FrontendAssets


class FrontendAssetTests(unittest.TestCase):
    def test_brotli_negotiation_and_validator(self):
        with tempfile.TemporaryDirectory() as root:
            for suffix in ("", ".br", ".gz"):
                Path(root, "app.css" + suffix).write_bytes({".gz": b"gzip fixture", ".br": b"brotli fixture", "": b"body{}"}[suffix])
            with TestClient(Starlette(routes=[Mount("/", app=FrontendAssets(directory=root))])) as client:
                def head(accept, **headers):
                    return client.head("/app.css", headers={"Accept-Encoding": accept, **headers})

                br = head("br, gzip")
                self.assertEqual(br.headers["content-encoding"], "br")
                self.assertEqual(br.headers["content-type"], "text/css")
                self.assertEqual(head("br", **{"If-None-Match": br.headers["etag"]}).status_code, 304)
                gzip_response = head("br;q=0.5, gzip", **{"If-None-Match": br.headers["etag"]})
                self.assertEqual(gzip_response.status_code, 200)
                self.assertEqual(gzip_response.headers["content-encoding"], "gzip")
                self.assertNotIn("content-encoding", head("*;q=0").headers)

    def test_dashboard_compression_preserves_payload_and_skips_unrelated_routes(self):
        payload = {"data": ["record"] * 500}
        async def read(request):
            return JSONResponse(payload)

        app = Starlette(routes=[Route("/api/web/snapshots", read), Route("/api/settings", read)])
        app.add_middleware(DashboardCompression)
        with TestClient(app) as client:
            response = client.get("/api/web/snapshots", headers={"Accept-Encoding": "gzip"})
            self.assertEqual(response.json(), payload)
            self.assertEqual(response.headers["content-encoding"], "gzip")
            for path, encodings in [("/api/settings", "gzip"), ("/api/web/snapshots", "gzip;q=0")]:
                response = client.get(path, headers={"Accept-Encoding": encodings})
                self.assertEqual(response.json(), payload)
                self.assertNotIn("content-encoding", response.headers)

    def test_gzip_and_identity_serve_the_same_script(self):
        with tempfile.TemporaryDirectory() as root:
            client = TestClient(Starlette(routes=[Mount("/", app=FrontendAssets(directory=root))]))
            self.addCleanup(client.close)
            script = Path(root, "app.js")
            script.write_bytes(b"export default 123;")
            variant = Path(root, "app.js.gz")
            variant.write_bytes(gzip.compress(script.read_bytes()))
            zipped = client.get("/app.js", headers={"Accept-Encoding": "br, gzip"})
            self.assertEqual(zipped.content, script.read_bytes())
            self.assertEqual(zipped.headers["content-encoding"], "gzip")
            self.assertIn("javascript", zipped.headers["content-type"])
            self.assertIn("Accept-Encoding", zipped.headers["vary"])
            cached = client.get("/app.js", headers={"Accept-Encoding": "gzip", "If-None-Match": zipped.headers["etag"]})
            self.assertEqual(cached.status_code, 304)
            plain = client.get("/app.js", headers={"Accept-Encoding": "*;q=1, gzip;q=0", "If-None-Match": zipped.headers["etag"]})
            self.assertEqual(plain.status_code, 200)
            self.assertEqual(plain.content, zipped.content)
            self.assertNotIn("content-encoding", plain.headers)
            partial = client.get("/app.js", headers={"Accept-Encoding": "gzip", "Range": "bytes=0-5"})
            self.assertEqual(partial.status_code, 206)
            self.assertEqual(partial.content, b"export")
            variant.unlink()
            fallback = client.get("/app.js", headers={"Accept-Encoding": "gzip"})
            self.assertEqual(fallback.content, plain.content)
            self.assertNotIn("content-encoding", fallback.headers)
