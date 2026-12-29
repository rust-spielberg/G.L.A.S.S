import asyncio
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

import agent as agent_module
import server as server_module


async def _asgi_request(
    method: str,
    raw_target: str,
    body: bytes = b"",
    headers: dict | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Minimal ASGI caller that mirrors uvicorn percent-decoding of the URL path."""
    parts = urlsplit(raw_target)
    decoded_path = unquote(parts.path)
    raw_path = parts.path.encode("latin-1")
    query_string = parts.query.encode("latin-1")

    req_headers = []
    if headers:
        for k, v in headers.items():
            req_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    if body and not any(k == b"content-length" for k, _ in req_headers):
        req_headers.append((b"content-length", str(len(body)).encode("latin-1")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": decoded_path,
        "raw_path": raw_path,
        "query_string": query_string,
        "headers": req_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
            for k, v in message.get("headers", []):
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await server_module.app(scope, receive, send)
    return status_code, resp_headers, b"".join(chunks)


def asgi_request(
    method: str,
    raw_target: str,
    body: bytes = b"",
    headers: dict | None = None,
) -> tuple[int, dict[str, str], bytes]:
    return asyncio.run(_asgi_request(method, raw_target, body=body, headers=headers))


class PathTraversalSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.fake_root = Path(self.tmp_dir.name).resolve()
        self.fake_workspaces = self.fake_root / "workspaces"
        self.fake_workspaces.mkdir(parents=True, exist_ok=True)

        # Dummy secrets strictly inside the temp directory
        self.fake_env = self.fake_root / ".env"
        self.fake_env.write_text("FAKE_API_KEY=dummy_test_value_not_real\n", encoding="utf-8")

        self.outside_file = self.fake_root / "outside_secret.txt"
        self.outside_file.write_text("DUMMY_OUTSIDE_SECRET", encoding="utf-8")

        # Dummy session directories
        self.session_a = self.fake_workspaces / "session_a"
        (self.session_a / "src").mkdir(parents=True, exist_ok=True)
        (self.session_a / "index.html").write_text("<h1>Hello Session A</h1>", encoding="utf-8")
        (self.session_a / "src" / "app.js").write_text("console.log('ok');", encoding="utf-8")

        self.session_b = self.fake_workspaces / "session_b"
        self.session_b.mkdir(parents=True, exist_ok=True)
        (self.session_b / "private.txt").write_text("SESSION_B_PRIVATE", encoding="utf-8")

        # Patch WORKSPACES_DIR on both agent and server modules
        self._orig_agent_ws = agent_module.WORKSPACES_DIR
        self._orig_server_ws = getattr(server_module, "WORKSPACES_DIR", None)
        agent_module.WORKSPACES_DIR = self.fake_workspaces
        if hasattr(server_module, "WORKSPACES_DIR"):
            server_module.WORKSPACES_DIR = self.fake_workspaces

    def tearDown(self):
        agent_module.WORKSPACES_DIR = self._orig_agent_ws
        if self._orig_server_ws is not None:
            server_module.WORKSPACES_DIR = self._orig_server_ws
        self.tmp_dir.cleanup()

    def test_read_url_encoded_traversal_blocked(self):
        status, _, body = asgi_request(
            "GET",
            "/api/workspace/file/%2e%2e/%2e%2e/.env?session_id=session_a",
        )
        text = body.decode("utf-8", errors="ignore")
        self.assertIn(status, (400, 403), f"Expected 400/403, got {status}: {text}")
        self.assertNotIn("dummy_test_value_not_real", text)

    def test_read_absolute_path_blocked(self):
        # Double leading slash because self.outside_file starts with '/'
        status, _, body = asgi_request(
            "GET",
            f"/api/workspace/file/{self.outside_file}?session_id=session_a",
        )
        text = body.decode("utf-8", errors="ignore")
        self.assertIn(status, (400, 403), f"Expected 400/403, got {status}: {text}")
        self.assertNotIn("DUMMY_OUTSIDE_SECRET", text)

    def test_read_invalid_session_id_blocked(self):
        for bad_session in ("..", str(self.fake_root)):
            status, _, body = asgi_request(
                "GET",
                f"/api/workspace/file/.env?session_id={bad_session}",
            )
            text = body.decode("utf-8", errors="ignore")
            self.assertIn(
                status,
                (400, 403),
                f"Expected 400/403 for session_id={bad_session!r}, got {status}: {text}",
            )
            self.assertNotIn("dummy_test_value_not_real", text)

    def test_read_cross_session_fallback_blocked(self):
        status, _, body = asgi_request(
            "GET",
            "/api/workspace/file/session_b/private.txt?session_id=session_a",
        )
        text = body.decode("utf-8", errors="ignore")
        self.assertIn(status, (403, 404), f"Expected 403/404, got {status}: {text}")
        self.assertNotIn("SESSION_B_PRIVATE", text)

    def test_download_traversal_blocked(self):
        for payload in ("%2e%2e", "%2e"):
            status, _, body = asgi_request("GET", f"/api/workspace/download/{payload}")
            self.assertIn(
                status,
                (400, 403),
                f"Expected 400/403 for download payload={payload!r}, got {status} (body len={len(body)})",
            )
            if status == 200 and body[:2] == b"PK":
                with zipfile.ZipFile(io.BytesIO(body)) as zf:
                    names = zf.namelist()
                self.fail(f"Traversal download succeeded for {payload!r} with entries: {names[:10]}")

    def test_write_file_traversal_blocked(self):
        ws = agent_module.WorkspaceManager("session_a")
        attempts = [
            ("../../pwned.txt", self.fake_root / "pwned.txt"),
            (str(self.fake_root / "abs_pwned.txt"), self.fake_root / "abs_pwned.txt"),
            ("..\\..\\win_pwned.txt", self.session_a / "..\\..\\win_pwned.txt"),
        ]
        for rel_path, target_path in attempts:
            with self.subTest(rel_path=rel_path):
                with self.assertRaises(ValueError):
                    ws.write_file(rel_path, "x")
                self.assertFalse(target_path.exists(), f"File escaped workspace: {target_path}")
        self.assertFalse((self.fake_root / "pwned.txt").exists())

    def test_workspace_init_invalid_session_id_blocked(self):
        escaped_rel = self.fake_root / "escaped_dir"
        escaped_abs = self.fake_root / "abs_escaped_dir"
        for bad_session in ("../escaped_dir", "..", str(escaped_abs), ""):
            with self.subTest(session_id=bad_session):
                with self.assertRaises(ValueError):
                    agent_module.WorkspaceManager(bad_session)
        self.assertFalse(escaped_rel.exists(), "Relative traversal directory was created")
        self.assertFalse(escaped_abs.exists(), "Absolute path directory was created")

    def test_run_agent_invalid_session_id_and_filename_blocked(self):
        orig_execute_stream = agent_module.GlassAgent.execute_stream
        agent_module.GlassAgent.execute_stream = lambda self, *args, **kwargs: iter([])
        try:
            payload_bad_session = json.dumps(
                {"prompt": "hi", "session_id": "../escaped_post"}
            ).encode("utf-8")
            status, _, body = asgi_request(
                "POST",
                "/api/agent/run",
                body=payload_bad_session,
                headers={"content-type": "application/json"},
            )
            self.assertIn(status, (400, 403), f"Expected 400/403, got {status}: {body!r}")
            self.assertFalse((self.fake_root / "escaped_post").exists())

            payload_bad_filename = json.dumps(
                {"prompt": "hi", "session_id": "session_a", "file_name": "../../evil.py"}
            ).encode("utf-8")
            status2, _, body2 = asgi_request(
                "POST",
                "/api/agent/run",
                body=payload_bad_filename,
                headers={"content-type": "application/json"},
            )
            self.assertIn(status2, (400, 403), f"Expected 400/403, got {status2}: {body2!r}")
        finally:
            agent_module.GlassAgent.execute_stream = orig_execute_stream

    def test_symlink_escape_blocked(self):
        link_path = self.session_a / "escape_link.txt"
        os.symlink(self.outside_file, link_path)

        status, _, body = asgi_request(
            "GET",
            "/api/workspace/file/escape_link.txt?session_id=session_a",
        )
        text = body.decode("utf-8", errors="ignore")
        self.assertEqual(status, 403, f"Expected 403 on symlink read, got {status}: {text}")
        self.assertNotIn("DUMMY_OUTSIDE_SECRET", text)

        ws = agent_module.WorkspaceManager("session_a")
        with self.assertRaises(ValueError):
            ws.write_file("escape_link.txt", "overwrite")
        self.assertEqual(self.outside_file.read_text(encoding="utf-8"), "DUMMY_OUTSIDE_SECRET")

        dl_status, _, dl_body = asgi_request("GET", "/api/workspace/download/session_a")
        self.assertEqual(dl_status, 403, f"Expected 403 on symlink download, got {dl_status}")
        if dl_status == 200 and dl_body[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(dl_body)) as zf:
                self.assertNotIn("escape_link.txt", zf.namelist())

    def test_normal_workspace_operations_succeed(self):
        ws = agent_module.WorkspaceManager("session_a")
        msg = ws.write_file("nested/hello.txt", "hello world")
        self.assertIn("nested/hello.txt", msg)
        self.assertTrue((self.session_a / "nested" / "hello.txt").exists())

        for rel_path, expected in [
            ("index.html", "<h1>Hello Session A</h1>"),
            ("src/app.js", "console.log('ok');"),
            ("nested/hello.txt", "hello world"),
        ]:
            with self.subTest(rel_path=rel_path):
                status, _, body = asgi_request(
                    "GET",
                    f"/api/workspace/file/{rel_path}?session_id=session_a",
                )
                self.assertEqual(status, 200, f"Expected 200 for {rel_path}, got {status}: {body!r}")
                data = json.loads(body.decode("utf-8"))
                self.assertEqual(data["content"], expected)

        dl_status, dl_headers, dl_body = asgi_request("GET", "/api/workspace/download/session_a")
        self.assertEqual(dl_status, 200, f"Expected 200 for download, got {dl_status}: {dl_body!r}")
        self.assertIn("application/zip", dl_headers.get("content-type", ""))
        with zipfile.ZipFile(io.BytesIO(dl_body)) as zf:
            names = set(zf.namelist())
        self.assertTrue({"index.html", "src/app.js", "nested/hello.txt"}.issubset(names))
        self.assertFalse(any(".env" in n for n in names))


if __name__ == "__main__":
    unittest.main()
