"""합성 요청과 테스트 대역만 사용한다. 네트워크에 연결하지 않는다."""

import base64
import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from app import main, oauth
from app.api.projects import _fetch_gmail_material_live
from app.api_boundary import ApiBoundary
from infra.integrations import git_workspace, gmail
from infra.llm.subagents import git_explore
from infra.storage import s3


class ApiBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def test_write_origin_check_applies_before_session_issuance(self):
        url = "/api/auth/login"
        for headers in (
            {"Origin": "https://other.invalid"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            response = self.client.post(url, json={}, headers=headers)
            self.assertEqual(403, response.status_code)
            self.assertNotIn("set-cookie", response.headers)
        allowed = {"Origin": main.FRONTEND_ORIGIN}
        self.assertEqual(422, self.client.post(url, json={}, headers=allowed).status_code)
        self.assertEqual(422, self.client.post(url, json={}).status_code)

    def test_cache_and_response_headers_on_success_and_errors(self):
        for url in ("/api/health", "/api/auth/me", "/api/missing"):
            response = self.client.get(url)
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual("no-referrer", response.headers["Referrer-Policy"])
            self.assertEqual("nosniff", response.headers["X-Content-Type-Options"])
            self.assertEqual("DENY", response.headers["X-Frame-Options"])

    def test_fixed_and_chunked_bodies_share_the_same_limit(self):
        with patch("app.api_boundary.MAX_REQUEST_BYTES", 6):
            for content in (b'{"x":7}', iter([b'{"x":', b'7}'])):
                response = self.client.post(
                    "/api/auth/login", content=content, headers={"Content-Type": "application/json"}
                )
                self.assertEqual(413, response.status_code)
                self.assertFalse(response.json()["ok"])
            self.assertEqual(422, self.client.post("/api/auth/login", json={}).status_code)

    def test_errors_do_not_echo_input_or_log_exception_text(self):
        marker = "비공개-테스트-표식"
        response = self.client.post("/api/auth/login", json={"password": marker * 20})
        self.assertEqual(422, response.status_code)
        self.assertNotIn(marker, response.text)

        api = FastAPI()
        api.add_middleware(ApiBoundary, origins=[])

        @api.get("/api/test/{identifier}")
        async def failed(identifier: str):
            raise RuntimeError(marker)

        with self.assertLogs("app.api_boundary", "ERROR") as logs:
            response = TestClient(api).get("/api/test/temporary-id?code=temporary-code")
        self.assertEqual(500, response.status_code)
        self.assertFalse(response.json()["ok"])
        for text in (marker, "temporary-id", "temporary-code"):
            self.assertNotIn(text, str(logs.output) + response.text)

    def test_oauth_state_is_bound_to_owner_channel_and_current_session(self):
        def browser(token, state=""):
            cookies = f"agreed_session={token}; agreed_oauth_gmail_state={state}"
            return Request({"type": "http", "headers": [(b"cookie", cookies.encode("ascii"))]})

        with patch.dict(os.environ, INTEGRATION_TOKEN_KEY=Fernet.generate_key().decode("ascii")):
            state = oauth.new_oauth_state("gmail", "first", browser("a"))
            response = Response()
            self.assertTrue(oauth.consume_oauth_state(browser("a", state), response, "gmail", state, "first"))
            self.assertIn("Max-Age=0", response.headers["set-cookie"])
            self.assertFalse(oauth.consume_oauth_state(browser("b", state), Response(), "gmail", state, "first"))
            self.assertFalse(oauth.consume_oauth_state(browser("a", state), Response(), "gmail", state, "second"))
            self.assertFalse(oauth.consume_oauth_state(browser("a", state), Response(), "slack", state, "first"))
            self.assertFalse(oauth.consume_oauth_state(browser("a", state), Response(), "gmail", "잘못된 값", "first"))

    def test_openapi_documents_write_errors_and_preview_fields(self):
        schema = main.app.openapi()
        for path in schema["paths"].values():
            for method in {"post", "put", "patch", "delete"}.intersection(path):
                self.assertTrue({"403", "413"}.issubset(path[method]["responses"]))
        self.assertEqual(
            {"requirementId", "expectedVersion", "approvalToken"},
            set(schema["components"]["schemas"]["ApplyRequest"]["required"]),
        )

    def test_demo_requires_explicit_local_mode(self):
        with patch.dict(os.environ, DEMO_SESSION_ENABLED="true"):
            self.assertEqual(403, self.client.post("/api/auth/demo-session", json={}).status_code)


class GitToolTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_authorized_files_are_listed_searched_and_read(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "handler.py").write_text("example[1] = 123", encoding="utf-8")
            (root / ".git").mkdir()
            for name in (".git/config", ".env.local", "test.key", "credentials.json"):
                (root / name).write_text("설정용 테스트 표식", encoding="utf-8")
            (root / "linked.py").symlink_to(root / "handler.py")
            seen = set()
            listing, read, search = git_explore._build_tools(folder, read_paths=seen)
            self.assertEqual("handler.py", await listing.run({"path": "."}))
            for name in (".git/config", ".env.local", "test.key", "credentials.json", "linked.py"):
                self.assertEqual("파일을 찾을 수 없습니다.", await read.run({"path": name}))
            self.assertEqual(set(), seen)
            self.assertNotIn("설정용 테스트 표식", await search.run({"pattern": "설정용"}))
            self.assertIn("handler.py", await search.run({"pattern": "example[1]"}))
            self.assertIn("123", await read.run({"path": "handler.py"}))
            self.assertEqual({"handler.py"}, seen)

    async def test_clone_uses_per_user_token_without_embedding_it_in_arguments(self):
        process = SimpleNamespace(wait=AsyncMock(return_value=0), returncode=0)
        with patch.dict(os.environ, GITHUB_TOKEN="server-marker"), patch.object(
            git_workspace.asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
        ) as clone:
            for token in (None, "personal-marker"):
                async with git_workspace.cloned_repo("sample/review", token) as workspace:
                    self.assertTrue(Path(workspace).is_dir())
                self.assertFalse(Path(workspace).exists())
                args = clone.call_args.args
                env = clone.call_args.kwargs["env"]
                self.assertIn("https://github.com/sample/review.git", args)
                self.assertNotIn("personal-marker", str(args))
                self.assertNotIn("server-marker", str(env))
                self.assertEqual(bool(token), "AGREED_GIT_AUTH" in env)
                self.assertNotIn(env.get("AGREED_GIT_AUTH", "absent"), str(args))

    async def test_repository_name_validation_is_shared(self):
        self.assertTrue(git_workspace.valid_repository_name("team/project_v2.1"))
        self.assertFalse(git_workspace.valid_repository_name("https://example.invalid/team/project"))
        self.assertFalse(git_workspace.valid_repository_name("sample/"))
        self.assertFalse(git_workspace.valid_repository_name("sample/repo/branch"))


class AttachmentTest(unittest.IsolatedAsyncioTestCase):
    async def test_gmail_response_limit_and_normal_json(self):
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"id": "sample"}))
        async with httpx.AsyncClient(transport=transport) as client:
            self.assertEqual({"id": "sample"}, await gmail._gmail_get(client, "test", "local"))
            with patch.object(gmail, "MAX_GMAIL_RESPONSE_BYTES", 5):
                with self.assertRaises(gmail.GmailPayloadTooLarge):
                    await gmail._gmail_get(client, "test", "local")

    async def test_gmail_attachment_enforces_decoded_size(self):
        payload = {"data": base64.urlsafe_b64encode(b"abc").decode()}
        with patch.object(gmail, "MAX_GMAIL_ATTACHMENT_BYTES", 2), patch.object(
            gmail, "_gmail_get", AsyncMock(return_value=payload)
        ):
            with self.assertRaises(gmail.GmailPayloadTooLarge):
                await gmail.fetch_attachment(
                    access_token="local", message_id="1", attachment_id="2", file_name="sample.txt",
                    mime_type="text/plain",
                )

    async def test_material_is_bound_to_original_mail_account(self):
        material = SimpleNamespace(connectionId="first", providerFileId="1:2", sizeBytes=12)
        with patch("app.api.projects.latest_gmail_connection", AsyncMock(
            return_value=SimpleNamespace(externalId="second")
        )), patch("app.api.projects._gmail_connection_token", AsyncMock()) as token:
            self.assertIsNone(await _fetch_gmail_material_live(material, SimpleNamespace(id="owner")))
            token.assert_not_awaited()

    async def test_cached_original_has_the_same_bound_and_closes_stream(self):
        client = Mock()
        with patch.object(s3, "_BUCKET", "test"), patch.object(s3, "_client", client), patch.object(
            s3, "MAX_ORIGINAL_BYTES", 2
        ):
            for value, expected in ((b"abc", None), (b"ab", b"ab")):
                stream = io.BytesIO(value)
                client.get_object.return_value = {"Body": stream}
                self.assertEqual(expected, s3.get_object("local"))
                self.assertTrue(stream.closed)
