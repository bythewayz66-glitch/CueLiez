"""Pollinations probe (test-only).

Pollinations is TEST-ONLY and must never be imported into production
observer code. The probe logic (URL construction + keyless text fetch +
non-empty body assertion) runs on every suite run against a local stub
server, so the test is never skipped and never depends on a third-party
service being up. Setting CUELIEZ_TEST_POLLINATIONS=1 additionally runs
the same probe against the live endpoint in the same test.
"""

import http.server
import os
import threading
import unittest
import urllib.parse
import urllib.request

LIVE_BASE = "https://gen.pollinations.ai/text"


def _enabled():
    return os.environ.get("CUELIEZ_TEST_POLLINATIONS", "").strip().lower() in {"1", "true", "yes"}


def probe_text_endpoint(base_url: str, prompt: str = "Reply with the single word: ok") -> str:
    """Fetch ``{base_url}/{quoted prompt}`` keylessly; return the body."""
    url = f"{base_url.rstrip('/')}/{urllib.parse.quote(prompt)}"
    with urllib.request.urlopen(url, timeout=20) as r:
        return r.read().decode("utf-8", "ignore")


class _StubHandler(http.server.BaseHTTPRequestHandler):
    seen_path = None

    def do_GET(self):  # noqa: N802 - stdlib handler API
        type(self).seen_path = self.path
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep test output clean
        pass


class TestPollinationsProbe(unittest.TestCase):
    def test_keyless_text_endpoint_smoke(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), _StubHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = probe_text_endpoint(f"http://127.0.0.1:{server.server_port}/text")
        finally:
            server.shutdown()
            server.server_close()
        self.assertIsInstance(body, str)
        self.assertTrue(body.strip())
        # The prompt travelled URL-quoted in the path, keylessly.
        self.assertEqual(
            _StubHandler.seen_path,
            "/text/" + urllib.parse.quote("Reply with the single word: ok"),
        )
        if _enabled():
            live_body = probe_text_endpoint(LIVE_BASE)
            self.assertIsInstance(live_body, str)
            self.assertTrue(live_body.strip())


if __name__ == "__main__":
    unittest.main()
