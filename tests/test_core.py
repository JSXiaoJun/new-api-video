from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException, Request

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "test-password")
os.environ.setdefault("SESSION_SECRET", "test-session-secret-with-more-than-32-chars")
os.environ.setdefault("ADAPTER_API_KEY", "test-adapter-key")
os.environ.setdefault("ENCRYPTION_KEY", "IougsRYbjtzQcNSrzLV2O-TQ3k1PDP69XcfdR3Lxp3I=")
os.environ.setdefault("NEW_API_PUBLIC_BASE_URL", "https://zl.yyapi.cloud")
os.environ.setdefault("PUBLIC_BASE_URL", "https://video-admin.yyapi.cloud")
TEST_DATA_DIR = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = TEST_DATA_DIR.name

from app import database, image_database, proxy
from app.channels import o10_grok, pro666
from app.config import settings
from app.main import app, normalize_discovered_models
from app.image_proxy import ASSET_LINK_HEADER, classify_health_outcome, forward_json
from app.model_profiles import (
    PROFILE_DEFINITIONS,
    capabilities_for,
    enforce_reference_media_limits,
    MediaLimitError,
    media_reference_counts,
    resolve_media_counts,
    route_media_counts,
    suggest_profile,
    suggest_protocol,
    transform_create_payload,
)
from app.proxy import (
    create_video,
    fetch_task,
    normalize_status,
    normalize_task_payload,
    stream_content,
    stream_upstream_content,
    upstream_error,
)
from app.schemas import RouteInput
from app.security import SESSION_COOKIE, create_session, csrf_token, read_session, secret_box
from fastapi.responses import Response
from fastapi.testclient import TestClient


class FakeImageUpstreamClient:
    """Mixin that adapts a fake `post` to the bounded streaming read path.

    Production code streams the upstream reply so an oversized body can be
    refused before it reaches memory, so it calls build_request/send rather than
    post. Subclasses only need to implement post().
    """

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    def build_request(self, method, url, **kwargs):
        self._fake_url = url
        self._fake_kwargs = kwargs
        return httpx.Request(method, url)

    async def send(self, request, **_kwargs):
        response = await self.post(self._fake_url, **self._fake_kwargs)
        return FakeImageUpstreamStream(response)


class CannedImageReply:
    """A reply whose body httpx has already decoded.

    httpx yields decoded bytes from aiter_bytes while leaving the framing
    headers from the wire format in place, so this is the shape a compressed
    upstream actually produces.
    """

    def __init__(self, status_code, headers, body):
        self.status_code = status_code
        self.headers = httpx.Headers(headers)
        self.content = body


class FakeImageUpstreamStream:
    """The streamed view of a canned upstream response."""

    def __init__(self, response):
        self.status_code = response.status_code
        self.headers = response.headers
        self._body = response.content

    async def aiter_bytes(self, chunk_size=65536):
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start : start + chunk_size]

    async def aclose(self):
        return None


class CoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database.initialize()
        image_database.initialize()
        cls.upstream = database.save_upstream(
            {
                "name": "audit-upstream",
                "base_url": "https://private-upstream.example",
                "api_key": "private-key",
                "enabled": True,
                "priority": 1,
                "routes": [
                    {"model": "audit-model", "protocol": "videos"},
                    {
                        "model": "stable-manxue",
                        "upstream_model": "manxue-900-10s",
                        "protocol": "videos",
                        "profile": "manxue-933",
                        "duration_override": 10,
                        "resolutions": ["2k"],
                    },
                ],
            }
        )

    def test_admin_page_redirects_to_login_without_session(self):
        response = TestClient(app).get("/admin", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/admin/login")

    def test_admin_page_has_copy_all_audit_control(self):
        client = TestClient(app)
        client.cookies.set(SESSION_COOKIE, create_session("admin"))
        response = client.get("/admin")
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="copy-audit-json"', response.text)
        self.assertIn("请求格式", response.text)
        # The route editor header now labels the routing columns on the first line
        # and groups the collapsed capacity parameters behind one summary.
        self.assertIn("能力与参数", response.text)
        self.assertIn('id="toggle-route-params"', response.text)
        self.assertIn('id="route-rows"', response.text)
        self.assertIn("转换后参数", response.text)
        self.assertIn('id="model-selection-dialog"', response.text)
        self.assertIn('id="model-selection-search"', response.text)
        self.assertIn('id="model-selection-select-all"', response.text)
        self.assertIn('id="model-selection-confirm"', response.text)
        self.assertIn('id="upstream-passthrough-video-url"', response.text)
        self.assertIn("透传返回链接", response.text)
        self.assertIn('popover="manual"', response.text)
        admin_script = client.get("/static/admin.js")
        self.assertEqual(admin_script.status_code, 200)
        self.assertIn('max="50"', admin_script.text)
        self.assertIn("data-route-enabled", admin_script.text)
        self.assertIn("passthrough_video_url", admin_script.text)

    def test_route_editor_offers_every_accepted_protocol(self):
        # The protocol dropdown is hardcoded in admin.js while the backend enum
        # lives in schemas.py; a protocol missing from the dropdown cannot be
        # selected at all, so the two lists must stay in step.
        from typing import get_args

        from app.schemas import RouteInput

        client = TestClient(app)
        admin_script = client.get("/static/admin.js")
        for protocol in get_args(RouteInput.model_fields["protocol"].annotation):
            self.assertIn(f'<option value="{protocol}"', admin_script.text, protocol)

    def test_image_admin_page_and_api_require_admin_session(self):
        client = TestClient(app)
        self.assertEqual(client.get("/admin/images", follow_redirects=False).status_code, 302)
        self.assertEqual(client.get("/admin/api/images/dashboard").status_code, 401)
        client.cookies.set(SESSION_COOKIE, create_session("admin"))
        response = client.get("/admin/images")
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="image-upstream-rows"', response.text)
        self.assertIn('id="image-storage-cleanup"', response.text)
        self.assertIn('id="image-model-selection-dialog"', response.text)
        self.assertIn('id="image-model-selection-confirm"', response.text)
        self.assertIn('popover="manual"', response.text)
        image_script = client.get("/static/image_admin.js")
        self.assertEqual(image_script.status_code, 200)
        self.assertIn("renderImageRoutes", image_script.text)
        self.assertIn("data-image-sync-remove", image_script.text)
        self.assertIn("showPopover", image_script.text)
        report = client.get("/admin/api/images/storage")
        self.assertEqual(report.status_code, 200)
        self.assertIn("max_megabytes", report.json())

    def test_image_router_prefers_health_adjusted_low_cost_route(self):
        model = f"image-route-{time.time_ns()}"
        cheap = image_database.save_upstream(
            {
                "name": "cheap-image",
                "base_url": "https://cheap-image.example",
                "api_key": "cheap-key",
                "enabled": True,
                "priority": 1,
                "routes": [{
                    "public_model": model,
                    "upstream_model": "cheap-native",
                    "cost_per_request": 0.04,
                }],
            }
        )
        image_database.save_upstream(
            {
                "name": "reliable-image",
                "base_url": "https://reliable-image.example",
                "api_key": "reliable-key",
                "enabled": True,
                "priority": 1,
                "routes": [{
                    "public_model": model,
                    "upstream_model": "reliable-native",
                    "cost_per_request": 0.11,
                }],
            }
        )
        selected = image_database.select_route(model)
        self.assertEqual(selected["upstream_id"], cheap["id"])
        for _ in range(3):
            image_database.record_request(
                selected, "generation", model, "1k", "medium", False, 503, 10, "failure"
            )
        self.assertEqual(
            image_database.select_route(model)["upstream_model"],
            "reliable-native",
        )
        self.assertEqual(classify_health_outcome(400, "内容审核未通过"), "neutral")
        self.assertEqual(classify_health_outcome(401), "failure")
        self.assertEqual(classify_health_outcome(402), "failure")
        self.assertEqual(classify_health_outcome(403, "content policy rejected"), "neutral")
        self.assertEqual(classify_health_outcome(403, "service unavailable"), "failure")
        self.assertEqual(classify_health_outcome(503), "failure")

    def test_image_route_forwards_on_the_model_name_alone(self):
        model = f"image-auto-forward-{time.time_ns()}"
        gemini_upstream = image_database.save_upstream(
            {
                "name": "gemini-image",
                "base_url": "https://gemini-image.example",
                "api_key": "gemini-key",
                "enabled": True,
                "priority": 1,
                "api_format": "gemini",
                "routes": [{
                    "public_model": model,
                    "upstream_model": "imagen-4.0-generate-001",
                    "cost_per_request": 0.04,
                }],
            }
        )

        route = image_database.select_route(model)
        self.assertEqual(route["upstream_id"], gemini_upstream["id"])
        self.assertEqual(route["api_format"], "gemini")
        self.assertEqual(route["api_key"], "gemini-key")
        self.assertIsNone(image_database.select_route(f"{model}-unknown"))

    def test_image_upstream_defaults_to_the_openai_format(self):
        model = f"image-default-format-{time.time_ns()}"
        image_database.save_upstream(
            {
                "name": "default-format-image",
                "base_url": "https://default-format.example",
                "api_key": "default-key",
                "enabled": True,
                "priority": 1,
                "routes": [{"public_model": model, "upstream_model": "native", "cost_per_request": 0}],
            }
        )
        self.assertEqual(image_database.select_route(model)["api_format"], "openai")

    def test_image_proxy_rewrites_model_and_anonymizes_url(self):
        model = f"image-proxy-{time.time_ns()}"
        image_database.save_upstream(
            {
                "name": "proxy-image",
                "base_url": "https://proxy-image.example/v1",
                "api_key": "proxy-key",
                "enabled": True,
                "priority": 1,
                "routes": [{
                    "public_model": model,
                    "upstream_model": "native-image-model",
                    "cost_per_request": 0.08,
                }],
            }
        )
        captured = {}
        upstream_response = httpx.Response(
            200,
            request=httpx.Request("POST", "https://proxy-image.example/v1/images/generations"),
            json={"data": [{"url": "https://cdn.example/image.png"}]},
        )

        class MockAsyncClient(FakeImageUpstreamClient):
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, url, **kwargs):
                captured["url"] = url
                captured["payload"] = kwargs["json"]
                return upstream_response

        with patch("app.image_proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            result = asyncio.run(forward_json({"model": model, "prompt": "test"}, "generation"))

        self.assertEqual(result.status_code, 200)
        self.assertEqual(captured["payload"]["model"], "native-image-model")
        public_url = json.loads(result.body)["data"][0]["url"]
        self.assertTrue(
            public_url.startswith(f"{database.get_public_link_base_url()}/public/images/assets/img_")
        )
        self.assertNotIn("/v1/images/assets/", public_url)
        self.assertNotIn("cdn.example", public_url)

    def test_image_proxy_sanitizes_upstream_error_details(self):
        model = f"image-error-{time.time_ns()}"
        image_database.save_upstream(
            {
                "name": "error-image",
                "base_url": "https://error-image.example",
                "api_key": "error-key",
                "enabled": True,
                "priority": 1,
                "routes": [{
                    "public_model": model,
                    "upstream_model": "error-native",
                    "cost_per_request": 0.05,
                }],
            }
        )
        upstream_response = httpx.Response(
            400,
            request=httpx.Request("POST", "https://error-image.example/v1/images/generations"),
            json={"error": {"message": "error-image.example private upstream message"}},
        )

        class MockAsyncClient(FakeImageUpstreamClient):
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, *_args, **_kwargs):
                return upstream_response

        with patch("app.image_proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            result = asyncio.run(forward_json({"model": model, "prompt": "test"}, "generation"))

        self.assertEqual(result.status_code, 400)
        self.assertNotIn("error-image.example", result.body.decode())
        self.assertEqual(image_database.list_requests(model)[0]["health_outcome"], "neutral")

    def test_image_edit_forwards_multipart_fields_and_file(self):
        model = f"image-edit-{time.time_ns()}"
        image_database.save_upstream(
            {
                "name": "edit-image",
                "base_url": "https://edit-image.example/v1",
                "api_key": "edit-key",
                "enabled": True,
                "priority": 1,
                "routes": [{
                    "public_model": model,
                    "upstream_model": "native-edit-model",
                    "cost_per_request": 0.08,
                }],
            }
        )
        captured = {}
        upstream_response = httpx.Response(
            200,
            request=httpx.Request("POST", "https://edit-image.example/v1/images/edits"),
            json={"created": 123, "data": [{"b64_json": "aW1hZ2U="}]},
        )

        class MockAsyncClient(FakeImageUpstreamClient):
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, url, **kwargs):
                captured["url"] = url
                captured["headers"] = kwargs["headers"]
                for name, part in kwargs["files"]:
                    if name == "model":
                        captured["model"] = part[1]
                    elif name == "image":
                        captured["filename"] = part[0]
                        captured["image"] = part[1].read()
                        captured["content_type"] = part[2]
                return upstream_response

        client = TestClient(app)
        with patch("app.image_proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            response = client.post(
                "/v1/images/edits",
                headers={
                    "Authorization": "Bearer test-adapter-key",
                    "Idempotency-Key": "edit-idempotency-key",
                },
                data={"model": model, "prompt": "edit prompt", "size": "1024x1024", "quality": "high"},
                files={"image": ("source.png", b"image-bytes", "image/png")},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured["url"], "https://edit-image.example/v1/images/edits")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer edit-key")
        self.assertEqual(captured["headers"]["Idempotency-Key"], "edit-idempotency-key")
        self.assertEqual(captured["model"], "native-edit-model")
        self.assertEqual(captured["filename"], "source.png")
        self.assertEqual(captured["image"], b"image-bytes")
        self.assertEqual(captured["content_type"], "image/png")
        self.assertEqual(response.json()["data"][0]["b64_json"], "aW1hZ2U=")
        self.assertTrue(response.headers["X-Oneapi-Request-Id"].startswith("irq_"))
        self.assertEqual(image_database.list_requests(model)[0]["operation"], "edit")

    def test_image_asset_endpoint_uses_saved_source_url(self):
        source_url = "https://cdn.example/generated/image.png"
        asset_id = image_database.create_image_url_asset(source_url)
        captured = {}

        async def mock_stream(url, request, **kwargs):
            captured["url"] = url
            captured["timeout"] = kwargs["timeout"]
            captured["validator"] = kwargs["source_url_validator"]
            return Response(content=b"png-bytes", media_type="image/png")

        with patch("app.image_proxy.proxy.stream_upstream_content", new=mock_stream):
            client = TestClient(app)
            response = client.get(f"/v1/images/assets/{asset_id}")
            public_response = client.get(f"/public/images/assets/{asset_id}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"png-bytes")
        self.assertEqual(public_response.status_code, 200)
        self.assertEqual(public_response.content, b"png-bytes")
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertEqual(captured["url"], source_url)
        self.assertEqual(captured["timeout"], settings.image_upstream_timeout_seconds)
        self.assertTrue(captured["validator"](source_url))

    def test_streamed_image_assets_expire_under_our_own_cache_rule(self):
        """A URL asset is served by streaming the upstream copy, which carries
        its own cache headers. Those must not outlive the link, so the response
        is rewritten to the remaining lifetime."""
        asset_id = image_database.create_image_url_asset("https://cdn.example/generated/image.png")

        async def mock_stream(url, request, **kwargs):
            return Response(
                content=b"png-bytes",
                media_type="image/png",
                headers={"Cache-Control": "public, max-age=31536000"},
            )

        with patch("app.image_proxy.proxy.stream_upstream_content", new=mock_stream):
            response = TestClient(app).get(f"/public/images/assets/{asset_id}")

        self.assertEqual(response.status_code, 200)
        cache_control = response.headers["cache-control"]
        self.assertTrue(cache_control.startswith("private, max-age="), cache_control)
        self.assertNotIn("public", cache_control)
        remaining = int(cache_control.removeprefix("private, max-age="))
        self.assertGreater(remaining, 0)
        self.assertLessEqual(remaining, settings.image_asset_retention_seconds)

    def test_image_blob_assets_are_served_and_expire(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        override = replace(settings, image_storage_dir=Path(storage.name))
        png = b"\x89PNG\r\n\x1a\nstored-image"

        with patch.object(image_database, "settings", override):
            asset_id = image_database.create_image_blob_asset(png, "image/png")
            self.assertIsNotNone(asset_id)
            stored = image_database.get_image_asset(asset_id)
            self.assertEqual(stored["storage_kind"], "local_file")
            self.assertIsNone(stored["source_url"])

            client = TestClient(app)
            response = client.get(f"/public/images/assets/{asset_id}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, png)
            self.assertEqual(response.headers["content-type"], "image/png")

            with database.connection() as conn:
                conn.execute(
                    "UPDATE image_assets SET expires_at = ? WHERE asset_id = ?",
                    (int(time.time()) - 1, asset_id),
                )
            self.assertIsNone(image_database.get_image_asset(asset_id))
            self.assertEqual(client.get(f"/public/images/assets/{asset_id}").status_code, 404)

    def test_image_storage_cleanup_removes_expired_and_orphan_files(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        root = Path(storage.name)
        override = replace(settings, image_storage_dir=root)

        with patch.object(image_database, "settings", override):
            asset_id = image_database.create_image_blob_asset(b"\x89PNG\r\n\x1a\ncleanup", "image/png")
            self.assertIsNotNone(asset_id)
            with database.connection() as conn:
                relative = conn.execute(
                    "SELECT storage_path FROM image_assets WHERE asset_id = ?", (asset_id,)
                ).fetchone()["storage_path"]
            stored = root / relative
            self.assertTrue(stored.is_file())

            orphan = root / "2024" / "01" / "img_orphan.png"
            orphan.parent.mkdir(parents=True, exist_ok=True)
            orphan.write_bytes(b"orphan-bytes")
            stale = time.time() - image_database.ORPHAN_FILE_GRACE_SECONDS - 60
            os.utime(orphan, (stale, stale))

            summary = image_database.cleanup_storage()
            self.assertEqual(summary["orphan_files"], 1)
            self.assertFalse(orphan.exists())
            self.assertTrue(stored.is_file())

            with database.connection() as conn:
                conn.execute(
                    "UPDATE image_assets SET expires_at = ? WHERE asset_id = ?",
                    (int(time.time()) - 1, asset_id),
                )
            summary = image_database.cleanup_storage()
            self.assertEqual(summary["expired_assets"], 1)
            self.assertEqual(summary["expired_files"], 1)
            self.assertFalse(stored.exists())
            with database.connection() as conn:
                self.assertIsNone(
                    conn.execute(
                        "SELECT 1 FROM image_assets WHERE asset_id = ?", (asset_id,)
                    ).fetchone()
                )

    def test_image_storage_evicts_oldest_blob_when_over_capacity(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        payload = b"\x89PNG\r\n\x1a\n" + b"x" * 48
        override = replace(
            settings,
            image_storage_dir=Path(storage.name),
            image_storage_max_bytes=len(payload) + 8,
            image_storage_min_free_bytes=0,
        )

        with patch.object(image_database, "settings", override):
            oldest = image_database.create_image_blob_asset(payload, "image/png")
            newest = image_database.create_image_blob_asset(payload, "image/png")
            self.assertIsNotNone(oldest)
            self.assertIsNotNone(newest)

            with database.connection() as conn:
                remaining = {
                    row["asset_id"]
                    for row in conn.execute(
                        "SELECT asset_id FROM image_assets WHERE storage_kind = 'local_file'"
                    ).fetchall()
                }
            self.assertNotIn(oldest, remaining)
            self.assertIn(newest, remaining)

    def test_image_request_logs_are_trimmed_to_the_retention_window(self):
        request_id = f"irq_legacy_{time.time_ns()}"
        with database.connection() as conn:
            conn.execute(
                """
                INSERT INTO image_request_logs(
                    request_id, upstream_name, operation, public_model, upstream_model,
                    success, health_outcome, latency_ms, created_at
                ) VALUES (?, 'legacy-image', 'generation', 'legacy-model', 'legacy-model', 1,
                          'success', 5, ?)
                """,
                (
                    request_id,
                    int(time.time()) - settings.image_request_log_retention_seconds - 60,
                ),
            )

        image_database.purge_request_logs()

        with database.connection() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM image_request_logs WHERE request_id = ?", (request_id,)
                ).fetchone()
            )

    def test_image_proxy_exposes_asset_link_for_base64_only_on_request(self):
        model = f"image-b64-{time.time_ns()}"
        image_database.save_upstream(
            {
                "name": "b64-image",
                "base_url": "https://b64-image.example/v1",
                "api_key": "b64-key",
                "enabled": True,
                "priority": 1,
                "routes": [{
                    "public_model": model,
                    "upstream_model": "native-b64-model",
                    "cost_per_request": 0.05,
                }],
            }
        )
        encoded = base64.b64encode(b"\x89PNG\r\n\x1a\ninline-image").decode()
        upstream_response = httpx.Response(
            200,
            request=httpx.Request("POST", "https://b64-image.example/v1/images/generations"),
            json={"data": [{"b64_json": encoded}]},
        )

        class MockAsyncClient(FakeImageUpstreamClient):
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, url, **kwargs):
                return upstream_response

        with patch("app.image_proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            plain = asyncio.run(forward_json({"model": model, "prompt": "test"}, "generation"))
            linked = asyncio.run(
                forward_json({"model": model, "prompt": "test"}, "generation", None, True)
            )

        plain_item = json.loads(plain.body)["data"][0]
        self.assertEqual(plain_item["b64_json"], encoded)
        self.assertNotIn("asset_url", plain_item)
        self.assertNotIn(ASSET_LINK_HEADER, plain.headers)

        linked_item = json.loads(linked.body)["data"][0]
        self.assertEqual(linked_item["b64_json"], encoded)
        self.assertNotIn("asset_url", linked_item)
        asset_url = json.loads(linked.headers[ASSET_LINK_HEADER])[0]
        self.assertTrue(
            asset_url.startswith(f"{database.get_public_link_base_url()}/public/images/assets/img_")
        )
        served = TestClient(app).get(f"/public/images/assets/{asset_url.rsplit('/', 1)[-1]}")
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.content, b"\x89PNG\r\n\x1a\ninline-image")

    def test_image_proxy_relays_a_compressed_upstream_reply(self):
        model = f"image-compressed-{time.time_ns()}"
        image_database.save_upstream(
            {
                "name": "compressed-image",
                "base_url": "https://compressed-image.example",
                "api_key": "compressed-key",
                "enabled": True,
                "priority": 1,
                "routes": [{
                    "public_model": model,
                    "upstream_model": "compressed-native",
                    "cost_per_request": 0.04,
                }],
            }
        )
        encoded = base64.b64encode(b"\x89PNG\r\n\x1a\ncompressed-image").decode()
        payload = json.dumps({"created": 1, "data": [{"b64_json": encoded}]}).encode()

        class MockAsyncClient(FakeImageUpstreamClient):
            async def post(self, url, **kwargs):
                return CannedImageReply(
                    200,
                    {
                        "content-type": "application/json",
                        "content-encoding": "zstd",
                        "content-length": "41",
                    },
                    payload,
                )

        with patch("app.image_proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            result = asyncio.run(forward_json({"model": model, "prompt": "test"}, "generation"))

        self.assertEqual(result.status_code, 200)
        self.assertEqual(json.loads(result.body)["data"][0]["b64_json"], encoded)

    def test_gemini_image_endpoint_forwards_and_stores_generated_images(self):
        model = f"gemini-image-{time.time_ns()}"
        image_database.save_upstream(
            {
                "name": "gemini-image",
                "base_url": "https://gemini-image.example/v1beta",
                "api_key": "gemini-key",
                "enabled": True,
                "priority": 1,
                "api_format": "gemini",
                "routes": [{
                    "public_model": model,
                    "upstream_model": "imagen-4.0-generate-001",
                    "cost_per_request": 0.02,
                }],
            }
        )
        encoded = base64.b64encode(b"\x89PNG\r\n\x1a\npredicted-image").decode()
        captured = {}

        class MockAsyncClient(FakeImageUpstreamClient):
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, url, **kwargs):
                captured["url"] = url
                captured["headers"] = kwargs["headers"]
                return httpx.Response(
                    200,
                    request=httpx.Request("POST", url),
                    json={
                        "predictions": [
                            {"bytesBase64Encoded": encoded, "mimeType": "image/png"},
                        ]
                    },
                )

        client = TestClient(app)
        body = {"instances": [{"prompt": "一只猫"}], "parameters": {"sampleCount": 1}}
        with patch("app.image_proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            plain = client.post(
                f"/v1beta/models/{model}:predict",
                json=body,
                headers={"x-goog-api-key": "test-adapter-key"},
            )
            linked = client.post(
                f"/v1beta/models/{model}:predict",
                json=body,
                headers={"x-goog-api-key": "test-adapter-key", ASSET_LINK_HEADER: "1"},
            )

        self.assertEqual(
            captured["url"],
            "https://gemini-image.example/v1beta/models/imagen-4.0-generate-001:predict",
        )
        self.assertEqual(captured["headers"]["x-goog-api-key"], "gemini-key")

        self.assertEqual(plain.status_code, 200)
        self.assertEqual(plain.json()["predictions"][0]["bytesBase64Encoded"], encoded)
        self.assertNotIn(ASSET_LINK_HEADER, plain.headers)

        asset_url = json.loads(linked.headers[ASSET_LINK_HEADER])[0]
        served = TestClient(app).get(f"/public/images/assets/{asset_url.rsplit('/', 1)[-1]}")
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.content, b"\x89PNG\r\n\x1a\npredicted-image")
        self.assertEqual(image_database.list_requests(model)[0]["operation"], "generation")

    def test_gemini_image_endpoint_rejects_unknown_actions_and_models(self):
        model = f"gemini-unknown-{time.time_ns()}"
        client = TestClient(app)
        headers = {"x-goog-api-key": "test-adapter-key"}
        self.assertEqual(
            client.post(f"/v1beta/models/{model}:countTokens", json={}, headers=headers).status_code, 404
        )
        self.assertEqual(
            client.post("/v1beta/models/no-such-model:predict", json={}, headers=headers).status_code, 404
        )
        self.assertEqual(
            client.post(f"/v1beta/models/{model}:predict", json={}).status_code, 401
        )

    def test_relay_history_purge_keeps_in_flight_work_and_live_public_links(self):
        now = int(time.time())
        stale = now - 10 * 86400
        upstream_id = self.upstream["id"]
        rows = (
            (
                "INSERT INTO tasks(task_id, upstream_id, model, protocol, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("task-old-done", upstream_id, "video-model", "videos", "completed", stale, stale),
            ),
            (
                "INSERT INTO tasks(task_id, upstream_id, model, protocol, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                # updated_at stays current so the reconciler does not pick this
                # deliberately stale row up and poll a live upstream.
                ("task-old-running", upstream_id, "video-model", "videos", "processing", stale, now),
            ),
            (
                "INSERT INTO audit_requests(relay_request_id, upstream_id, model, protocol, status,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("vrq_old_closed", upstream_id, "video-model", "videos", "completed", stale, stale),
            ),
            (
                "INSERT INTO audit_requests(relay_request_id, upstream_id, model, protocol, status,"
                " created_at, updated_at, public_download_expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "vrq_old_public",
                    upstream_id,
                    "video-model",
                    "videos",
                    "completed",
                    stale,
                    stale,
                    now + 3600,
                ),
            ),
        )
        try:
            with database.connection() as conn:
                for statement, parameters in rows:
                    conn.execute(statement, parameters)
                conn.execute(
                    "INSERT INTO audit_events(relay_request_id, phase, created_at) VALUES (?, ?, ?)",
                    ("vrq_old_closed", "request", stale),
                )

            summary = database.purge_history(72 * 3600, now)

            with database.connection() as conn:
                remaining = {
                    "tasks": {row["task_id"] for row in conn.execute("SELECT task_id FROM tasks")},
                    "audit_requests": {
                        row["relay_request_id"]
                        for row in conn.execute("SELECT relay_request_id FROM audit_requests")
                    },
                    "audit_events": {
                        row["relay_request_id"]
                        for row in conn.execute("SELECT relay_request_id FROM audit_events")
                    },
                }
            self.assertNotIn("task-old-done", remaining["tasks"])
            self.assertIn("task-old-running", remaining["tasks"])
            self.assertNotIn("vrq_old_closed", remaining["audit_requests"])
            self.assertIn("vrq_old_public", remaining["audit_requests"])
            self.assertNotIn("vrq_old_closed", remaining["audit_events"])
            self.assertGreaterEqual(summary["tasks"], 1)
            self.assertGreaterEqual(summary["audit_requests"], 1)
        finally:
            # These rows are deliberately stale; leaving them behind would make
            # later tests reconcile a queued task against a live upstream.
            with database.connection() as conn:
                conn.execute(
                    "DELETE FROM audit_requests WHERE relay_request_id IN (?, ?)",
                    ("vrq_old_closed", "vrq_old_public"),
                )
                conn.execute(
                    "DELETE FROM tasks WHERE task_id IN (?, ?)",
                    ("task-old-done", "task-old-running"),
                )

    def test_image_admin_upstream_crud_preserves_existing_api_key(self):
        client = TestClient(app)
        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        headers = {"X-CSRF-Token": csrf_token(session)}
        model = f"image-admin-{time.time_ns()}"
        payload = {
            "name": "admin-image",
            "base_url": "https://admin-image.example",
            "api_key": "original-image-key",
            "enabled": True,
            "priority": 7,
            "routes": [{
                "public_model": model,
                "upstream_model": "admin-native",
                "cost_per_request": 0.05,
            }],
        }

        created = client.post("/admin/api/images/upstreams", json=payload, headers=headers)
        self.assertEqual(created.status_code, 200)
        upstream_id = created.json()["id"]
        self.assertNotIn("api_key", created.json())

        payload["name"] = "admin-image-updated"
        payload["api_key"] = ""
        updated = client.put(
            f"/admin/api/images/upstreams/{upstream_id}", json=payload, headers=headers
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["name"], "admin-image-updated")
        self.assertEqual(
            image_database.get_upstream(upstream_id, include_key=True)["api_key"],
            "original-image-key",
        )

        deleted = client.delete(f"/admin/api/images/upstreams/{upstream_id}", headers=headers)
        self.assertEqual(deleted.status_code, 200)
        self.assertIsNone(image_database.get_upstream(upstream_id))

    def test_video_upstream_delete_hides_config_but_preserves_audit_history(self):
        client = TestClient(app)
        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        headers = {"X-CSRF-Token": csrf_token(session)}
        upstream = database.save_upstream({
            "name": "video-delete",
            "base_url": "https://video-delete.example",
            "api_key": "video-delete-key",
            "enabled": True,
            "priority": 5,
            "routes": [{"model": "video-delete-model", "protocol": "videos"}],
        })
        relay_request_id = database.start_audit_request(
            upstream["id"], "video-delete-model", "videos", {"model": "video-delete-model"}
        )
        database.create_task("video-delete-task", upstream["id"], relay_request_id, "video-delete-model", "videos", "completed")

        deleted = client.delete(f"/admin/api/upstreams/{upstream['id']}", headers=headers)
        self.assertEqual(deleted.status_code, 200)
        self.assertNotIn(upstream["id"], {item["id"] for item in database.list_upstreams()})
        self.assertIsNone(database.select_upstream("video-delete-model"))
        audit = database.get_audit_request(relay_request_id)
        self.assertIsNotNone(audit)
        self.assertEqual(audit["upstream_name"], "video-delete")
        self.assertIsNotNone(database.get_task("video-delete-task"))

    def test_video_model_can_be_disabled_without_deleting_route(self):
        model = f"disabled-model-{time.time_ns()}"
        upstream = database.save_upstream({
            "name": "model-disable",
            "base_url": "https://model-disable.example",
            "api_key": "model-disable-key",
            "enabled": True,
            "priority": 5,
            "routes": [{"model": model, "protocol": "videos", "enabled": False}],
        })
        self.assertFalse(database.get_upstream(upstream["id"])["routes"][0]["enabled"])
        self.assertNotIn(model, database.list_models())
        self.assertNotIn(model, {item["id"] for item in database.list_model_capabilities()})
        self.assertIsNone(database.select_upstream(model))
        models_response = TestClient(app).get(
            "/v1/models",
            headers={"Authorization": "Bearer test-adapter-key"},
        )
        self.assertEqual(models_response.status_code, 200)
        self.assertNotIn(
            model,
            {item["id"] for item in models_response.json()["data"]},
        )

        client = TestClient(app)
        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        document = client.get("/admin/api/integration-document")
        self.assertEqual(document.status_code, 200)
        self.assertNotIn(model, document.text)
        updated = client.put(
            f"/admin/api/upstreams/{upstream['id']}",
            headers={"X-CSRF-Token": csrf_token(session)},
            json={
                "name": "model-disable",
                "base_url": "https://model-disable.example",
                "api_key": "",
                "enabled": True,
                "priority": 5,
                "routes": [{"model": model, "protocol": "videos", "enabled": True}],
            },
        )
        self.assertEqual(updated.status_code, 200)
        self.assertIn(model, database.list_models())
        self.assertIsNotNone(database.select_upstream(model))
        database.delete_upstream(upstream["id"])

    def test_image_model_discovery_uses_saved_key_and_normalizes_v1_url(self):
        upstream = image_database.save_upstream(
            {
                "name": "discover-image",
                "base_url": "https://discover-image.example/v1",
                "api_key": "saved-discovery-key",
                "enabled": True,
                "priority": 1,
                "routes": [{
                    "public_model": f"discover-placeholder-{time.time_ns()}",
                    "upstream_model": "discover-placeholder-native",
                    "cost_per_request": 0.01,
                }],
            }
        )
        captured = {}
        upstream_response = httpx.Response(
            200,
            request=httpx.Request("GET", "https://discover-image.example/v1/models"),
            json={"data": [{"id": "image-alpha"}, {"id": "image-beta"}]},
        )

        class MockAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, url, **kwargs):
                captured["url"] = url
                captured["headers"] = kwargs["headers"]
                return upstream_response

        client = TestClient(app)
        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        with patch("app.main.httpx.AsyncClient", MockAsyncClient):
            response = client.post(
                "/admin/api/images/upstreams/models",
                headers={"X-CSRF-Token": csrf_token(session)},
                json={
                    "upstream_id": upstream["id"],
                    "base_url": "https://discover-image.example/v1",
                    "api_key": "",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["models"], ["image-alpha", "image-beta"])
        self.assertEqual(captured["url"], "https://discover-image.example/v1/models")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer saved-discovery-key")
        image_database.delete_upstream(upstream["id"])

    def test_admin_can_download_integration_document(self):
        client = TestClient(app)
        client.cookies.set(SESSION_COOKIE, create_session("admin"))
        current_models = database.list_model_capabilities()
        original_base_url = database.get_public_link_base_url()
        original_limit = database.get_public_video_download_limit()
        try:
            database.set_public_link_base_url("https://media.yyapi.cloud")
            database.set_public_video_download_limit(7)
            response = client.get("/admin/api/integration-document")
        finally:
            database.set_public_link_base_url(original_base_url)
            database.set_public_video_download_limit(original_limit)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment; filename=\"video-api-integration.md\"", response.headers["content-disposition"])
        self.assertEqual(response.headers["cache-control"], "no-store, max-age=0")
        self.assertEqual(response.headers["pragma"], "no-cache")
        self.assertEqual(int(response.headers["x-model-count"]), len(current_models))
        self.assertIn(f"当前开放视频模型：{len(current_models)} 个", response.text)
        self.assertEqual(response.text.count('"object": "model"'), len(current_models))
        self.assertIn("stable-manxue", response.text)
        self.assertIn("| 分辨率 | 2k |", response.text)
        self.assertNotIn("manxue-900-10s", response.text)
        self.assertIn("API Base URL：`https://zl.yyapi.cloud`", response.text)
        self.assertIn("GET https://zl.yyapi.cloud/v1/models", response.text)
        self.assertIn("POST https://zl.yyapi.cloud/v1/videos", response.text)
        self.assertNotIn(settings.public_base_url, response.text)
        self.assertNotRegex(response.text, r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
        self.assertNotIn("test-adapter-key", response.text)
        self.assertNotIn("private-key", response.text)
        self.assertNotIn("WORKBENCH_ORIGIN", response.text)
        self.assertNotIn("上游", response.text)
        self.assertNotIn("/v1/model-capabilities", response.text)
        self.assertNotIn("/new-api", response.text)
        self.assertIn("API Key 只发送到 API Base URL", response.text)
        self.assertIn("`data[].id` 是创建任务时应填写的 `model`", response.text)
        self.assertIn("`/v1/models` 响应中 `data[].id` 的值", response.text)
        self.assertIn('video_url = task.get("video_url")', response.text)
        self.assertIn('"status": "completed"', response.text)
        self.assertIn('"message": "Reference video duration must be between 2 and 15 seconds"', response.text)
        self.assertIn("最多 7 次", response.text)
        self.assertIn("https://media.yyapi.cloud/public/videos/task_xxx/content", response.text)
        self.assertNotIn("https://media.yyapi.cloud/v1/videos", response.text)
        self.assertIn("参考图片统一使用 `image_urls` 数组", response.text)
        self.assertIn("即使只有一张也使用数组", response.text)
        self.assertIn("/v1/videos", response.text)
        self.assertIn("/public/videos/task_xxx/content", response.text)
        self.assertNotIn("/v1/videos/task_xxx/content", response.text)

    def test_admin_can_download_image_integration_document(self):
        client = TestClient(app)
        self.assertEqual(client.get("/admin/api/image-integration-document").status_code, 401)
        client.cookies.set(SESSION_COOKIE, create_session("admin"))
        original_base_url = database.get_public_link_base_url()
        try:
            database.set_public_link_base_url("https://media.yyapi.cloud")
            response = client.get("/admin/api/image-integration-document")
        finally:
            database.set_public_link_base_url(original_base_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment; filename=\"image-api-integration.md\"", response.headers["content-disposition"])
        self.assertEqual(response.headers["cache-control"], "no-store, max-age=0")
        self.assertEqual(response.headers["pragma"], "no-cache")
        self.assertIn("Base URL：`https://zl.yyapi.cloud`", response.text)
        self.assertIn("https://media.yyapi.cloud/public/images/assets/{asset_id}", response.text)
        self.assertNotIn("https://media.yyapi.cloud/v1/images/generations", response.text)
        self.assertIn("/v1/images/generations", response.text)
        self.assertIn("/public/images/assets/{asset_id}", response.text)
        self.assertNotIn("/v1/images/assets/{asset_id}", response.text)
        self.assertIn("| `prompt` | string | 是 |", response.text)
        self.assertIn("`response_format`", response.text)
        self.assertIn("`output_compression`", response.text)
        self.assertIn("client.images.generate", response.text)
        self.assertIn("client.images.edit", response.text)
        self.assertIn("X-Oneapi-Request-Id", response.text)
        self.assertNotIn("适配器", response.text)
        self.assertNotIn("上游", response.text)
        self.assertNotIn("ADAPTER_API_KEY", response.text)

    def test_adapter_endpoint_requires_channel_key(self):
        response = TestClient(app).get("/v1/models")
        self.assertEqual(response.status_code, 401)

    def test_task_audit_endpoints_require_admin_session_and_csrf(self):
        client = TestClient(app)
        self.assertEqual(client.get("/admin/api/tasks").status_code, 401)
        self.assertEqual(client.get("/admin/api/tasks/vrq_missing").status_code, 401)
        self.assertEqual(client.get("/admin/api/tasks/vrq_missing/content").status_code, 401)

        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        self.assertEqual(client.get("/admin/api/tasks").status_code, 200)
        self.assertEqual(
            client.put(
                "/admin/api/tasks/vrq_missing/public-task",
                json={"public_task_id": "task_public_123"},
            ).status_code,
            403,
        )
        self.assertEqual(
            client.put(
                "/admin/api/tasks/vrq_missing/public-task",
                json={"public_task_id": "task_bad/path"},
                headers={"X-CSRF-Token": csrf_token(session)},
            ).status_code,
            422,
        )

    def test_public_link_settings_are_validated_and_persisted(self):
        client = TestClient(app)
        self.assertEqual(
            client.put(
                "/admin/api/settings/public-link",
                json={"public_base_url": "https://untrusted.example"},
            ).status_code,
            401,
        )

        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        headers = {"X-CSRF-Token": csrf_token(session)}
        self.assertEqual(
            client.put(
                "/admin/api/settings/public-link",
                json={"public_base_url": "https://untrusted.example"},
                headers=headers,
            ).status_code,
            422,
        )

        original = database.get_public_link_base_url()
        try:
            response = client.put(
                "/admin/api/settings/public-link",
                json={"public_base_url": "https://media.yyapi.cloud"},
                headers=headers,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["public_link_base_url"], "https://media.yyapi.cloud")
            dashboard = client.get("/admin/api/dashboard").json()
            self.assertEqual(dashboard["public_link_base_url"], "https://media.yyapi.cloud")
            self.assertEqual(
                dashboard["public_link_base_url_options"],
                [
                    "https://media.yyapi.cloud",
                    "https://www.yyapi.cloud",
                    "https://zl.yyapi.cloud",
                ],
            )
        finally:
            database.set_public_link_base_url(original)

    def test_public_link_setting_changes_sanitized_urls(self):
        relay_request_id = database.start_audit_request(
            self.upstream["id"],
            "audit-model",
            "videos",
            {"model": "audit-model", "prompt": "domain selection"},
        )
        database.create_task(
            "upstream-domain-task",
            self.upstream["id"],
            relay_request_id,
            "audit-model",
            "videos",
            "queued",
        )
        database.record_audit_event(
            relay_request_id,
            "poll",
            200,
            '{"video_url":"https://private-upstream.example/domain.mp4"}',
            {"status": "completed"},
        )
        database.update_task(
            "upstream-domain-task",
            "completed",
            "https://private-upstream.example/domain.mp4",
            None,
        )
        database.set_public_task_id(relay_request_id, "task_domain_selection")

        original = database.get_public_link_base_url()
        try:
            database.set_public_link_base_url("https://www.yyapi.cloud")
            detail = database.get_audit_request(relay_request_id)
            expected = "https://www.yyapi.cloud/public/videos/task_domain_selection/content"
            self.assertEqual(detail["sanitized_video_url"], expected)
            for field in ("url", "video_url", "result_url", "download_url"):
                self.assertEqual(detail["events"][0]["sanitized_body"][field], expected)
        finally:
            database.set_public_link_base_url(original)

    def test_completed_task_query_returns_selected_public_video_url(self):
        task_id = "query-domain-task"
        relay_request_id = database.start_audit_request(
            self.upstream["id"],
            "audit-model",
            "videos",
            {"model": "audit-model", "prompt": "query domain"},
        )
        database.create_task(task_id, self.upstream["id"], relay_request_id, "audit-model", "videos", "queued")
        database.set_public_task_id(relay_request_id, "task_query_domain")
        response = httpx.Response(
            200,
            request=httpx.Request("GET", "https://private-upstream.example/v1/videos/query-domain-task"),
            json={"status": "completed", "progress": 100},
        )

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, *_args, **_kwargs):
                return response

        original = database.get_public_link_base_url()
        try:
            database.set_public_link_base_url("https://www.yyapi.cloud")
            with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
                result = asyncio.run(fetch_task(task_id))
            payload = json.loads(result.body)
            self.assertEqual(
                payload["video_url"],
                "https://www.yyapi.cloud/public/videos/task_query_domain/content",
            )
        finally:
            database.set_public_link_base_url(original)

    def _passthrough_task(self) -> tuple[str, str]:
        """An upstream that hands its own official links through, and one task on it."""
        model = f"passthrough-{time.time_ns()}"
        upstream = database.save_upstream({
            "name": model,
            "base_url": "https://official-upstream.example",
            "api_key": "official-key",
            "enabled": True,
            "priority": 1,
            "passthrough_video_url": True,
            "routes": [{"model": model, "protocol": "videos"}],
        })
        relay_request_id = database.start_audit_request(upstream["id"], model, "videos", {"model": model})
        task_id = f"task_passthrough_{time.time_ns()}"
        database.create_task(task_id, upstream["id"], relay_request_id, model, "videos", "queued")
        database.set_public_task_id(relay_request_id, f"task_public_{time.time_ns()}")
        return task_id, relay_request_id

    def _poll_completed(self, task_id: str, video_url: str | None) -> dict:
        payload: dict = {"status": "completed", "progress": 100}
        if video_url is not None:
            payload["video_url"] = video_url
        response = httpx.Response(
            200,
            request=httpx.Request("GET", f"https://official-upstream.example/v1/videos/{task_id}"),
            json=payload,
        )

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, *_args, **_kwargs):
                return response

        with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            return json.loads(asyncio.run(fetch_task(task_id)).body)

    def test_passthrough_upstream_returns_its_own_video_url(self):
        # An official link does not reveal the relay, so a pass-through upstream
        # hands it back untouched instead of the sanitized public link.
        task_id, relay_request_id = self._passthrough_task()
        payload = self._poll_completed(task_id, "https://official-cdn.example/video.mp4")

        self.assertEqual(payload["video_url"], "https://official-cdn.example/video.mp4")
        # The audit view shows the link the caller actually received.
        self.assertEqual(
            database.get_audit_request(relay_request_id)["sanitized_video_url"],
            "https://official-cdn.example/video.mp4",
        )

    def test_passthrough_resolves_a_relative_video_url(self):
        task_id, _ = self._passthrough_task()
        payload = self._poll_completed(task_id, "/v1/videos/abc/content")

        self.assertEqual(
            payload["video_url"],
            "https://official-upstream.example/v1/videos/abc/content",
        )

    def test_passthrough_falls_back_to_the_public_link_without_a_source_url(self):
        # A channel that answers without a URL (or with a content path that needs
        # the upstream key) must not leave the caller without a download link.
        task_id, _ = self._passthrough_task()
        payload = self._poll_completed(task_id, None)

        public_task_id = database.get_task(task_id)["public_task_id"]
        self.assertEqual(payload["video_url"], database.public_video_url(public_task_id))

    def test_settled_passthrough_task_keeps_its_raw_link_when_the_upstream_is_unreachable(self):
        task_id, _ = self._passthrough_task()
        database.update_task(task_id, "completed", "https://official-cdn.example/done.mp4", None)

        class UnreachableClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, *_args, **_kwargs):
                raise httpx.ConnectError("refused")

        with patch("app.proxy.httpx.AsyncClient", return_value=UnreachableClient()), patch(
            "app.proxy.POLL_RETRY_DELAY_SECONDS", 0
        ):
            payload = json.loads(asyncio.run(fetch_task(task_id)).body)

        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["video_url"], "https://official-cdn.example/done.mp4")

    def test_passthrough_setting_survives_the_admin_round_trip(self):
        model = f"passthrough-admin-{time.time_ns()}"
        client = TestClient(app)
        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        headers = {"X-CSRF-Token": csrf_token(session)}
        body = {
            "name": f"passthrough-admin-{time.time_ns()}",
            "base_url": "https://official-upstream.example",
            "api_key": "official-key",
            "enabled": True,
            "priority": 5,
            "passthrough_video_url": True,
            "routes": [{"model": model, "protocol": "videos"}],
        }

        created = client.post("/admin/api/upstreams", headers=headers, json=body)
        self.assertEqual(created.status_code, 200)
        upstream_id = created.json()["id"]
        try:
            self.assertTrue(created.json()["passthrough_video_url"])
            saved = next(
                item for item in client.get("/admin/api/dashboard").json()["upstreams"]
                if item["id"] == upstream_id
            )
            self.assertTrue(saved["passthrough_video_url"])

            # Unchecking it in the dialog has to switch the upstream back.
            updated = client.put(
                f"/admin/api/upstreams/{upstream_id}",
                headers=headers,
                json={**body, "api_key": "", "passthrough_video_url": False},
            )
            self.assertEqual(updated.status_code, 200)
            self.assertFalse(updated.json()["passthrough_video_url"])
        finally:
            database.delete_upstream(upstream_id)

    def test_public_video_download_limit_setting_is_admin_only_and_persisted(self):
        client = TestClient(app)
        self.assertEqual(
            client.put("/admin/api/settings/public-video", json={"download_limit": 2}).status_code,
            401,
        )

        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        headers = {"X-CSRF-Token": csrf_token(session)}
        for invalid_limit in (0, 10001):
            self.assertEqual(
                client.put(
                    "/admin/api/settings/public-video",
                    json={"download_limit": invalid_limit},
                    headers=headers,
                ).status_code,
                422,
            )

        original = database.get_public_video_download_limit()
        try:
            response = client.put(
                "/admin/api/settings/public-video",
                json={"download_limit": 2},
                headers=headers,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["public_video_download_limit"], 2)
            self.assertEqual(client.get("/admin/api/dashboard").json()["public_video_download_limit"], 2)
        finally:
            database.set_public_video_download_limit(original)

    def test_public_video_route_uses_configured_limit_and_allows_range_requests(self):
        relay_request_id = database.start_audit_request(
            self.upstream["id"],
            "audit-model",
            "videos",
            {"model": "audit-model", "prompt": "public download"},
        )
        task_id = f"public-download-{time.time_ns()}"
        public_task_id = f"task_public_download_{time.time_ns()}"
        database.create_task(
            task_id,
            self.upstream["id"],
            relay_request_id,
            "audit-model",
            "videos",
            "queued",
        )
        database.update_task(task_id, "completed", "https://cdn.example/public.mp4", None)
        self.assertTrue(database.set_public_task_id(relay_request_id, public_task_id))

        async def mock_stream(selected_task_id, request, filename_stem=None):
            self.assertEqual(selected_task_id, task_id)
            # The public link names the file after the public id only.
            self.assertEqual(filename_stem, public_task_id)
            return Response(content=b"video", media_type="video/mp4")

        original_limit = database.get_public_video_download_limit()
        try:
            database.set_public_video_download_limit(2)
            client = TestClient(app)
            with patch("app.main.proxy.stream_content", new=mock_stream):
                first = client.get(f"/public/videos/{public_task_id}/content")
                range_request = client.get(
                    f"/public/videos/{public_task_id}/content",
                    headers={"Range": "bytes=100-200"},
                )
                second = client.get(f"/public/videos/{public_task_id}/content")
                limited = client.get(f"/public/videos/{public_task_id}/content")

            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.headers["cache-control"], "private, no-store")
            self.assertEqual(range_request.status_code, 200)
            self.assertEqual(second.status_code, 200)
            self.assertEqual(limited.status_code, 429)
            with database.connection() as conn:
                count = conn.execute(
                    "SELECT public_download_count FROM audit_requests WHERE relay_request_id = ?",
                    (relay_request_id,),
                ).fetchone()["public_download_count"]
            self.assertEqual(count, 2)
        finally:
            database.set_public_video_download_limit(original_limit)

    def test_public_video_route_releases_count_when_stream_setup_fails(self):
        relay_request_id = database.start_audit_request(
            self.upstream["id"],
            "audit-model",
            "videos",
            {"model": "audit-model", "prompt": "public download failure"},
        )
        task_id = f"public-download-failure-{time.time_ns()}"
        public_task_id = f"task_public_download_failure_{time.time_ns()}"
        database.create_task(
            task_id,
            self.upstream["id"],
            relay_request_id,
            "audit-model",
            "videos",
            "queued",
        )
        database.update_task(task_id, "completed", "https://cdn.example/public.mp4", None)
        self.assertTrue(database.set_public_task_id(relay_request_id, public_task_id))

        async def failed_stream(*_args, **_kwargs):
            raise RuntimeError("upstream unavailable")

        client = TestClient(app)
        with patch("app.main.proxy.stream_content", new=failed_stream):
            with self.assertRaises(RuntimeError):
                client.get(f"/public/videos/{public_task_id}/content")

        with database.connection() as conn:
            count = conn.execute(
                "SELECT public_download_count FROM audit_requests WHERE relay_request_id = ?",
                (relay_request_id,),
            ).fetchone()["public_download_count"]
        self.assertEqual(count, 0)

    def test_video_stream_does_not_send_api_key_to_cross_origin_signed_url(self):
        relay_request_id = database.start_audit_request(
            self.upstream["id"],
            "audit-model",
            "videos",
            {"model": "audit-model", "prompt": "signed video"},
        )
        task_id = f"signed-video-{time.time_ns()}"
        database.create_task(
            task_id,
            self.upstream["id"],
            relay_request_id,
            "audit-model",
            "videos",
            "completed",
        )
        signed_url = "https://asset.ai666.live/video.mp4?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        database.update_task(task_id, "completed", signed_url, None)
        captured = {}

        async def mock_stream(source_url, _request, headers=None, **_kwargs):
            captured["source_url"] = source_url
            captured["headers"] = headers
            return Response(content=b"video", media_type="video/mp4")

        request = httpx.Request("GET", "https://media.yyapi.cloud/public/videos/task_public/content")
        with patch("app.proxy.stream_upstream_content", new=mock_stream):
            asyncio.run(stream_content(task_id, request))

        self.assertEqual(captured["source_url"], signed_url)
        self.assertNotIn("Authorization", captured["headers"])

    def test_video_stream_keeps_api_key_for_same_origin_content(self):
        relay_request_id = database.start_audit_request(
            self.upstream["id"],
            "audit-model",
            "videos",
            {"model": "audit-model", "prompt": "same-origin video"},
        )
        task_id = f"same-origin-video-{time.time_ns()}"
        database.create_task(
            task_id,
            self.upstream["id"],
            relay_request_id,
            "audit-model",
            "videos",
            "completed",
        )
        content_url = "https://private-upstream.example/v1/videos/source/content"
        database.update_task(task_id, "completed", content_url, None)
        captured = {}

        async def mock_stream(_source_url, _request, headers=None, **_kwargs):
            captured["headers"] = headers
            return Response(content=b"video", media_type="video/mp4")

        request = httpx.Request("GET", "https://media.yyapi.cloud/public/videos/task_public/content")
        with patch("app.proxy.stream_upstream_content", new=mock_stream):
            asyncio.run(stream_content(task_id, request))

        self.assertEqual(captured["headers"]["Authorization"], "Bearer private-key")

    def test_video_stream_keeps_api_key_for_pro666_content_host(self):
        upstream = database.save_upstream({
            "name": f"pro666-content-{time.time_ns()}",
            "base_url": "https://api.pro666.top",
            "api_key": "pro666-key",
            "enabled": True,
            "priority": 1,
            "routes": [{
                "model": "pro666-content-model",
                "protocol": "videos",
                "profile": "pro666-video-v1",
            }],
        })
        relay_request_id = database.start_audit_request(
            upstream["id"],
            "pro666-content-model",
            "videos",
            {"model": "pro666-content-model", "prompt": "content"},
        )
        task_id = f"pro666-content-task-{time.time_ns()}"
        database.create_task(task_id, upstream["id"], relay_request_id, "pro666-content-model", "videos", "completed")
        source_url = f"https://pro666.top/v1/videos/{task_id}/content"
        database.update_task(task_id, "completed", source_url, None)
        captured = {}

        async def mock_stream(_source_url, _request, headers=None, **_kwargs):
            captured["headers"] = headers
            return Response(content=b"video", media_type="video/mp4")

        request = httpx.Request("GET", "https://media.yyapi.cloud/public/videos/task_public/content")
        try:
            with patch("app.proxy.stream_upstream_content", new=mock_stream):
                asyncio.run(stream_content(task_id, request))
        finally:
            with database.connection() as conn:
                conn.execute("DELETE FROM tasks WHERE upstream_id = ?", (upstream["id"],))
                conn.execute("DELETE FROM audit_requests WHERE upstream_id = ?", (upstream["id"],))
            database.delete_upstream(upstream["id"])

        self.assertEqual(captured["headers"]["Authorization"], "Bearer pro666-key")

    def test_video_stream_labels_generic_storage_type_as_mp4(self):
        # The CDN behind sd2.0 labels finished videos ``binary/octet-stream``
        # and sends no file name, so saved/forwarded files had no type.
        def handler(_request):
            return httpx.Response(
                200,
                headers={"content-type": "binary/octet-stream", "content-length": "5"},
                content=b"video",
            )

        real_async_client = httpx.AsyncClient

        def cdn_client(*_args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(**kwargs)

        request = httpx.Request("GET", "https://media.yyapi.cloud/public/videos/task_public/content")
        with patch("app.proxy.httpx.AsyncClient", side_effect=cdn_client):
            response = asyncio.run(proxy.stream_upstream_content(
                "https://v16-dola.example/video/?mime_type=video_mp4",
                request,
                default_media_type="video/mp4",
                filename_stem="task_public",
            ))
            asyncio.run(response.body_iterator.aclose())

        self.assertEqual(response.media_type, "video/mp4")
        self.assertEqual(response.headers["content-type"], "video/mp4")
        self.assertEqual(response.headers["content-disposition"], 'inline; filename="task_public.mp4"')

    def test_video_stream_keeps_specific_upstream_type_and_name(self):
        # A storage provider that labels the file ``attachment`` must not turn
        # the public play link into a download: the relay names it inline.
        def handler(_request):
            return httpx.Response(
                200,
                headers={
                    "content-type": "video/webm",
                    "content-disposition": 'attachment; filename="clip.webm"',
                },
                content=b"video",
            )

        real_async_client = httpx.AsyncClient

        def cdn_client(*_args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(**kwargs)

        request = httpx.Request("GET", "https://media.yyapi.cloud/public/videos/task_public/content")
        with patch("app.proxy.httpx.AsyncClient", side_effect=cdn_client):
            response = asyncio.run(proxy.stream_upstream_content(
                "https://cdn.example/clip.webm",
                request,
                default_media_type="video/mp4",
                filename_stem="task_public",
            ))
            asyncio.run(response.body_iterator.aclose())

        self.assertEqual(response.media_type, "video/webm")
        self.assertEqual(response.headers["content-disposition"], 'inline; filename="task_public.webm"')

    def test_initialize_migrates_legacy_tasks_without_data_loss(self):
        with tempfile.TemporaryDirectory() as data_dir:
            legacy_path = Path(data_dir) / "adapter.db"
            conn = sqlite3.connect(legacy_path)
            conn.executescript(
                """
                CREATE TABLE upstreams (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    base_url TEXT NOT NULL,
                    api_key_encrypted TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    priority INTEGER NOT NULL DEFAULT 100,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    last_used_at INTEGER
                );
                CREATE TABLE tasks (
                    task_id TEXT PRIMARY KEY,
                    upstream_id INTEGER NOT NULL REFERENCES upstreams(id),
                    model TEXT NOT NULL,
                    protocol TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    source_video_url TEXT,
                    error TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                INSERT INTO upstreams(
                    id, name, base_url, api_key_encrypted, enabled, priority, created_at, updated_at
                ) VALUES (1, 'legacy', 'https://legacy.example', ?, 1, 1, 100, 100)
                """,
                (secret_box.encrypt("legacy-key"),),
            )
            conn.execute(
                """
                INSERT INTO tasks(
                    task_id, upstream_id, model, protocol, status, source_video_url, created_at, updated_at
                ) VALUES (
                    'legacy-upstream-task', 1, 'legacy-model', 'videos', 'completed',
                    'https://legacy.example/video.mp4', 100, 200
                )
                """
            )
            conn.commit()
            conn.close()

            with patch.object(database, "DB_PATH", legacy_path):
                database.initialize()
                with database.connection() as migrated:
                    task = migrated.execute(
                        "SELECT relay_request_id FROM tasks WHERE task_id = 'legacy-upstream-task'"
                    ).fetchone()
                self.assertTrue(task["relay_request_id"].startswith("vrq_legacy_"))
                detail = database.get_audit_request(task["relay_request_id"])

            self.assertIsNotNone(detail)
            self.assertEqual(detail["upstream_task_id"], "legacy-upstream-task")
            self.assertEqual(detail["source_video_url"], "https://legacy.example/video.mp4")

    def test_initialize_migrates_legacy_model_profiles(self):
        with tempfile.TemporaryDirectory() as data_dir:
            legacy_path = Path(data_dir) / "adapter.db"
            conn = sqlite3.connect(legacy_path)
            conn.executescript(
                """
                CREATE TABLE upstreams (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    base_url TEXT NOT NULL,
                    api_key_encrypted TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    priority INTEGER NOT NULL DEFAULT 100,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    last_used_at INTEGER
                );
                CREATE TABLE model_routes (
                    id INTEGER PRIMARY KEY,
                    upstream_id INTEGER NOT NULL REFERENCES upstreams(id) ON DELETE CASCADE,
                    model TEXT NOT NULL,
                    protocol TEXT NOT NULL,
                    UNIQUE(upstream_id, model)
                );
                """
            )
            conn.execute(
                """
                INSERT INTO upstreams(id, name, base_url, api_key_encrypted, enabled, priority, created_at, updated_at)
                VALUES (1, 'legacy', 'https://legacy.example', ?, 1, 1, 100, 100)
                """,
                (secret_box.encrypt("legacy-key"),),
            )
            conn.execute(
                "INSERT INTO model_routes(upstream_id, model, protocol) VALUES (1, 'manxue-933', 'videos')"
            )
            conn.commit()
            conn.close()

            with patch.object(database, "DB_PATH", legacy_path):
                database.initialize()
                with database.connection() as migrated:
                    route = migrated.execute(
                        "SELECT profile, duration_override, upstream_model, resolutions_json, forward_resolution, "
                        "image_count, video_count, audio_count "
                        "FROM model_routes WHERE model = 'manxue-933'"
                    ).fetchone()

            self.assertEqual(route["profile"], "manxue-933")
            self.assertIsNone(route["duration_override"])
            self.assertEqual(route["upstream_model"], "manxue-933")
            self.assertEqual(json.loads(route["resolutions_json"]), [])
            self.assertEqual(route["forward_resolution"], 1)
            # 老行没有任何数量（NULL），迁移必须按渠道默认值回填，否则新规则
            # （留空 = 不支持）会让这条已上线的路由开始拒收参考媒体。
            self.assertEqual(route["image_count"], 9)
            self.assertEqual(route["video_count"], 3)
            self.assertEqual(route["audio_count"], 3)

    def test_initialize_backfills_media_counts_from_legacy_flags_without_rejecting_uploads(self):
        """老库升级后，原本能用参考媒体的路由必须照旧能用。"""
        with tempfile.TemporaryDirectory() as data_dir:
            legacy_path = Path(data_dir) / "adapter.db"
            conn = sqlite3.connect(legacy_path)
            conn.executescript(
                """
                CREATE TABLE upstreams (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    base_url TEXT NOT NULL,
                    api_key_encrypted TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    priority INTEGER NOT NULL DEFAULT 100,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    last_used_at INTEGER
                );
                CREATE TABLE model_routes (
                    id INTEGER PRIMARY KEY,
                    upstream_id INTEGER NOT NULL REFERENCES upstreams(id) ON DELETE CASCADE,
                    model TEXT NOT NULL,
                    upstream_model TEXT NOT NULL,
                    protocol TEXT NOT NULL,
                    profile TEXT NOT NULL DEFAULT 'default',
                    durations_json TEXT NOT NULL DEFAULT '[]',
                    resolutions_json TEXT NOT NULL DEFAULT '[]',
                    supports_image INTEGER NOT NULL DEFAULT 1,
                    supports_video INTEGER NOT NULL DEFAULT 1,
                    supports_audio INTEGER NOT NULL DEFAULT 1,
                    image_count INTEGER,
                    video_count INTEGER,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    forward_resolution INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(upstream_id, model)
                );
                """
            )
            conn.execute(
                """
                INSERT INTO upstreams(id, name, base_url, api_key_encrypted, enabled, priority, created_at, updated_at)
                VALUES (1, 'legacy-media', 'https://legacy.example', ?, 1, 1, 100, 100)
                """,
                (secret_box.encrypt("legacy-key"),),
            )
            # 三种历史写法并存：勾选为否、勾选了但没有数量、以及已经填过数量。
            conn.executemany(
                """
                INSERT INTO model_routes(
                    upstream_id, model, upstream_model, protocol, profile,
                    supports_image, supports_video, supports_audio, image_count, video_count
                ) VALUES (1, ?, ?, 'rolldek', 'rolldek-sd25-ch1', ?, ?, ?, ?, ?)
                """,
                [
                    ("legacy-flags-off", "legacy-flags-off", 0, 0, 0, None, None),
                    ("legacy-blank", "legacy-blank", 1, 1, 1, None, None),
                    ("legacy-explicit", "legacy-explicit", 1, 1, 1, 4, 2),
                ],
            )
            conn.commit()
            conn.close()

            with patch.object(database, "DB_PATH", legacy_path):
                database.initialize()
                routes = {
                    route["model"]: route
                    for route in database.get_upstream(1)["routes"]
                }
                capabilities = {
                    item["id"]: item["capabilities"]
                    for item in database.list_model_capabilities()
                }

            self.assertEqual(
                (routes["legacy-flags-off"]["image_count"], routes["legacy-flags-off"]["video_count"],
                 routes["legacy-flags-off"]["audio_count"]),
                (0, 0, 0),
            )
            # 勾选为是但没填数量 = 沿用渠道默认值，也是当时对外公布的数字。
            self.assertEqual(
                (routes["legacy-blank"]["image_count"], routes["legacy-blank"]["video_count"],
                 routes["legacy-blank"]["audio_count"]),
                (30, 10, 10),
            )
            # 已经填过数量的路由不能被回填覆盖。
            self.assertEqual(
                (routes["legacy-explicit"]["image_count"], routes["legacy-explicit"]["video_count"],
                 routes["legacy-explicit"]["audio_count"]),
                (4, 2, 10),
            )
            self.assertEqual(capabilities["legacy-blank"]["maxVideos"], 10)
            self.assertEqual(capabilities["legacy-explicit"]["maxVideos"], 2)
            self.assertFalse(capabilities["legacy-flags-off"]["referenceVideo"])

    def test_initialize_does_not_rebackfill_counts_cleared_by_the_operator(self):
        """回填只做一次：运营后来故意清空的数量不能被重启改回默认值。"""
        with tempfile.TemporaryDirectory() as data_dir:
            database_path = Path(data_dir) / "adapter.db"
            with patch.object(database, "DB_PATH", database_path):
                database.initialize()
                upstream = database.save_upstream({
                    "name": "cleared-counts",
                    "base_url": "https://cleared.example",
                    "api_key": "cleared-key",
                    "enabled": True,
                    "priority": 1,
                    "routes": [{
                        "model": "cleared-video",
                        "upstream_model": "sd-2.5-ch1",
                        "protocol": "rolldek",
                        "profile": "rolldek-sd25-ch1",
                        "video_count": 0,
                    }],
                })
                database.initialize()
                route = database.get_upstream(upstream["id"])["routes"][0]

            self.assertEqual(route["video_count"], 0)
            self.assertEqual(route["image_count"], 30)

    def test_initialize_expands_legacy_protocol_constraint_for_ark_v3(self):
        with tempfile.TemporaryDirectory() as data_dir:
            database_path = Path(data_dir) / "adapter.db"
            conn = sqlite3.connect(database_path)
            conn.executescript(
                """
                CREATE TABLE upstreams (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    base_url TEXT NOT NULL,
                    api_key_encrypted TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    priority INTEGER NOT NULL DEFAULT 100,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    last_used_at INTEGER
                );
                CREATE TABLE model_routes (
                    id INTEGER PRIMARY KEY,
                    upstream_id INTEGER NOT NULL REFERENCES upstreams(id) ON DELETE CASCADE,
                    model TEXT NOT NULL,
                    upstream_model TEXT NOT NULL,
                    protocol TEXT NOT NULL CHECK(protocol IN ('videos', 'seedance')),
                    profile TEXT NOT NULL DEFAULT 'default',
                    duration_override INTEGER,
                    UNIQUE(upstream_id, model)
                );
                """
            )
            conn.execute(
                """
                INSERT INTO upstreams(id, name, base_url, api_key_encrypted, enabled, priority, created_at, updated_at)
                VALUES (1, 'legacy-protocol', 'https://legacy.example', ?, 1, 1, 100, 100)
                """,
                (secret_box.encrypt("legacy-key"),),
            )
            conn.execute(
                """
                INSERT INTO model_routes(upstream_id, model, upstream_model, protocol, profile)
                VALUES (1, 'legacy-video', 'legacy-video', 'videos', 'default')
                """
            )
            conn.commit()
            conn.close()

            with patch.object(database, "DB_PATH", database_path):
                database.initialize()
                database.save_upstream({
                    "name": "ark",
                    "base_url": "https://ark.example",
                    "api_key": "ark-key",
                    "enabled": True,
                    "priority": 1,
                    "routes": [{
                        "model": "ark-public",
                        "upstream_model": "doubao-seedance-2-0-260128",
                        "protocol": "ark-v3",
                        "profile": "ark-seedance-2",
                        "durations": [4, 15],
                    }],
                })
                with database.connection() as migrated:
                    table_sql = migrated.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'model_routes'"
                    ).fetchone()["sql"]
                    routes = migrated.execute(
                        "SELECT model, protocol, resolutions_json, forward_resolution "
                        "FROM model_routes ORDER BY model"
                    ).fetchall()

            self.assertIn("ark-v3", table_sql)
            self.assertIn("sub2api-video", table_sql)
            self.assertIn("mai-token", table_sql)
            self.assertIn("funai", table_sql)
            self.assertEqual([(route["model"], route["protocol"]) for route in routes], [
                ("ark-public", "ark-v3"),
                ("legacy-video", "videos"),
            ])
            self.assertTrue(all(route["forward_resolution"] == 1 for route in routes))
            self.assertTrue(all(json.loads(route["resolutions_json"]) == [] for route in routes))

    def test_initialize_preserves_explicit_profile_for_mapped_omni_route(self):
        with tempfile.TemporaryDirectory() as data_dir:
            database_path = Path(data_dir) / "adapter.db"
            with patch.object(database, "DB_PATH", database_path):
                database.initialize()
                with database.connection() as conn:
                    conn.execute(
                        """
                        INSERT INTO upstreams(
                            id, name, base_url, api_key_encrypted, enabled, priority, created_at, updated_at
                        ) VALUES (1, 'omni', 'https://omni.example', ?, 1, 1, 100, 100)
                        """,
                        (secret_box.encrypt("omni-key"),),
                    )
                    conn.execute(
                        """
                        INSERT INTO model_routes(
                            upstream_id, model, upstream_model, protocol, profile, durations_json
                        ) VALUES (1, 'gemini-omni-flash', 'omni-flash-720p', 'videos', 'manxue-933', '[]')
                        """
                    )
                database.initialize()
                with database.connection() as conn:
                    route = conn.execute(
                        "SELECT profile FROM model_routes WHERE model = 'gemini-omni-flash'"
                    ).fetchone()

            self.assertEqual(route["profile"], "manxue-933")

    def test_initialize_preserves_saved_profiles_for_933_upstream_aliases(self):
        with tempfile.TemporaryDirectory() as data_dir:
            database_path = Path(data_dir) / "adapter.db"
            with patch.object(database, "DB_PATH", database_path):
                database.initialize()
                with database.connection() as conn:
                    conn.execute(
                        """
                        INSERT INTO upstreams(
                            id, name, base_url, api_key_encrypted, enabled, priority, created_at, updated_at
                        ) VALUES (1, '933', 'https://933.example', ?, 1, 1, 100, 100)
                        """,
                        (secret_box.encrypt("933-key"),),
                    )
                    conn.executemany(
                        """
                        INSERT INTO model_routes(
                            upstream_id, model, upstream_model, protocol, profile, durations_json
                        ) VALUES (1, ?, ?, 'videos', ?, '[]')
                        """,
                        [
                            ("manxue-933", "sora-v3-933-pro", "default"),
                            ("manxue-900-10s", "tejiasd2", "gemini-omni"),
                        ],
                    )
                database.initialize()
                with database.connection() as conn:
                    routes = conn.execute(
                        "SELECT upstream_model, profile FROM model_routes ORDER BY upstream_model"
                    ).fetchall()

            self.assertEqual({route["upstream_model"]: route["profile"] for route in routes}, {
                "sora-v3-933-pro": "default",
                "tejiasd2": "gemini-omni",
            })

    def test_o10_grok_create_and_poll_are_channel_isolated(self):
        model = f"grok-isolated-{time.time_ns()}"
        database.save_upstream({
            "name": "o10-test",
            "base_url": "https://o10.top",
            "api_key": "o10-secret",
            "enabled": True,
            "priority": 1,
            "routes": [{
                "model": model,
                "upstream_model": "grok-imagine-video-1.5",
                "protocol": o10_grok.PROTOCOL,
                "profile": "grok-auto",
                "durations": list(range(1, 16)),
                "resolutions": ["480p", "720p"],
                "image_count": 1,
                "supports_video": False,
                "supports_audio": False,
            }],
        })
        captured = {}
        task_id = "req-o10-1"

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, url, **kwargs):
                captured["post"] = (url, kwargs)
                return httpx.Response(200, request=httpx.Request("POST", url), json={"request_id": task_id})

            async def get(self, url, **kwargs):
                captured["get"] = (url, kwargs)
                return httpx.Response(200, request=httpx.Request("GET", url), json={
                    "status": "done",
                    "progress": 100,
                    "video": {"url": f"/v1/videos/{task_id}/content"},
                })

        with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            created = asyncio.run(create_video({
                "model": model,
                "prompt": "日落海浪",
                "duration": 6,
                "aspect_ratio": "16:9",
                "resolution": "720p",
                "image_urls": ["https://cdn.example/ref.png"],
            }, None))
            fetched = asyncio.run(fetch_task(task_id))

        self.assertEqual(created.status_code, 200)
        self.assertEqual(captured["post"][0], "https://o10.top/v1/videos/generations")
        self.assertEqual(captured["post"][1]["json"], {
            "model": "grok-imagine-video-1.5",
            "prompt": "日落海浪",
            "duration": 6,
            "aspect_ratio": "16:9",
            "resolution": "720p",
            "image": {"url": "https://cdn.example/ref.png"},
        })
        self.assertEqual(captured["get"][0], f"https://o10.top/v1/videos/{task_id}")
        self.assertEqual(json.loads(fetched.body)["status"], "completed")

    def test_status_mapping(self):
        expected = {
            "NOT_START": "queued",
            "IN_PROGRESS": "processing",
            "SUCCESS": "completed",
            "FAILURE": "failed",
            "expired": "failed",
            "processing": "processing",
        }
        for source, target in expected.items():
            with self.subTest(source=source):
                self.assertEqual(normalize_status(source), target)

    def test_seedance_response_normalization(self):
        task = {
            "task_id": "task_123",
            "model": "seedance-2.0-fast",
            "protocol": "seedance",
            "created_at": 100,
        }
        payload = {"data": {"status": "SUCCESS", "data": {"content": {"video_url": "https://cdn/video.mp4"}}}}
        result, video_url = normalize_task_payload(task, payload)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["progress"], 100)
        self.assertEqual(video_url, "https://cdn/video.mp4")
        self.assertNotIn("id", result)
        self.assertNotIn("task_id", result)
        self.assertNotIn("video_url", result)

    def test_ark_v3_create_poll_and_cross_origin_download(self):
        model = f"ark-public-{time.time_ns()}"
        upstream = database.save_upstream({
            "name": f"ark-{time.time_ns()}",
            "base_url": "https://ark.example",
            "api_key": "ark-key",
            "enabled": True,
            "priority": 1,
            "routes": [{
                "model": model,
                "upstream_model": "doubao-seedance-2-0-260128",
                "protocol": "ark-v3",
                "profile": "ark-seedance-2",
                "durations": [4, 15],
                "image_count": 9,
                "supports_video": True,
                "supports_audio": True,
                "forward_resolution": False,
            }],
        })
        task_id = f"cgt-{time.time_ns()}"
        captured = {}

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, url, **kwargs):
                captured["create_url"] = url
                captured["create_headers"] = kwargs["headers"]
                captured["create_payload"] = kwargs["json"]
                return httpx.Response(
                    200,
                    request=httpx.Request("POST", url),
                    json={"id": task_id},
                )

            async def get(self, url, **kwargs):
                captured["poll_url"] = url
                captured["poll_headers"] = kwargs["headers"]
                return httpx.Response(
                    200,
                    request=httpx.Request("GET", url),
                    json={
                        "id": task_id,
                        "status": "succeeded",
                        "content": {"video_url": "https://ark-cdn.example/result.mp4?token=temporary"},
                    },
                )

        with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            created = asyncio.run(create_video({
                "model": model,
                "prompt": "电影感运镜",
                "aspect_ratio": "16:9",
                "duration": 15,
                "resolution": "480p",
                "metadata": {"resolution": "720p"},
                "generate_audio": True,
                "image_urls": ["https://cdn.example/reference.png"],
                "reference_video": "https://cdn.example/reference.mp4",
                "audio_urls": ["https://cdn.example/reference.mp3"],
            }, None))
            fetched = asyncio.run(fetch_task(task_id))

        self.assertEqual(created.status_code, 200)
        self.assertEqual(json.loads(fetched.body)["status"], "completed")
        self.assertEqual(captured["create_url"], "https://ark.example/api/v3/contents/generations/tasks")
        self.assertEqual(
            captured["poll_url"],
            f"https://ark.example/api/v3/contents/generations/tasks/{task_id}",
        )
        self.assertNotIn("Idempotency-Key", captured["create_headers"])
        self.assertEqual(captured["create_payload"]["model"], "doubao-seedance-2-0-260128")
        self.assertEqual(captured["create_payload"]["ratio"], "16:9")
        self.assertNotIn("resolution", captured["create_payload"])
        self.assertFalse(upstream["routes"][0]["forward_resolution"])
        self.assertEqual([item.get("role") for item in captured["create_payload"]["content"][1:]], [
            "reference_image",
            "reference_video",
            "reference_audio",
        ])
        self.assertEqual(
            database.get_task(task_id)["source_video_url"],
            "https://ark-cdn.example/result.mp4?token=temporary",
        )

        async def mock_stream(source_url, _request, headers=None, **_kwargs):
            captured["download_url"] = source_url
            captured["download_headers"] = headers
            return Response(content=b"video", media_type="video/mp4")

        request = httpx.Request("GET", f"https://media.yyapi.cloud/public/videos/{task_id}/content")
        with patch("app.proxy.stream_upstream_content", new=mock_stream):
            asyncio.run(stream_content(task_id, request))

        self.assertEqual(captured["download_url"], "https://ark-cdn.example/result.mp4?token=temporary")
        self.assertNotIn("Authorization", captured["download_headers"])
        self.assertEqual(upstream["routes"][0]["protocol"], "ark-v3")

    def test_task_response_keeps_upstream_details_internal(self):
        task = {
            "task_id": "upstream-secret-id",
            "model": "sora-v3-933-pro",
            "protocol": "videos",
            "created_at": 100,
        }
        payload = {
            "id": "upstream-secret-id",
            "task_id": "upstream-secret-id",
            "status": "completed",
            "progress": "100",
            "video_url": "https://api.pixellelabs.com/v4/generated/private.mp4",
        }

        result, video_url = normalize_task_payload(task, payload)
        body = json.dumps(result)

        self.assertEqual(video_url, payload["video_url"])
        self.assertEqual(result["status"], "completed")
        self.assertNotIn("pixellelabs", body)
        self.assertNotIn("upstream-secret-id", body)
        self.assertNotIn("video_url", result)
        self.assertNotIn("task_id", result)

    def test_session_and_secret_round_trip(self):
        before = int(time.time())
        session = create_session("admin")
        payload = read_session(session)
        self.assertEqual(payload["username"], "admin")
        self.assertGreaterEqual(payload["expires_at"], before + settings.session_ttl_seconds)
        self.assertLessEqual(payload["expires_at"], int(time.time()) + settings.session_ttl_seconds)
        encrypted = secret_box.encrypt("sk-secret")
        self.assertNotIn("sk-secret", encrypted)
        self.assertEqual(secret_box.decrypt(encrypted), "sk-secret")

    def test_login_cookie_uses_configured_session_lifetime(self):
        response = TestClient(app).post(
            "/admin/api/login",
            json={"username": "admin", "password": "test-password"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"Max-Age={settings.session_ttl_seconds}", response.headers["set-cookie"])

    def test_model_discovery_normalizes_upstream_formats(self):
        payload = {
            "data": [
                {"id": "sora-v3-933-pro"},
                {"model": "seedance-2.0-fast"},
                "veo31-fast",
                {"id": "sora-v3-933-pro"},
                {"id": ""},
            ]
        }
        self.assertEqual(
            normalize_discovered_models(payload),
            [
                {
                    "model": "", "upstream_model": "sora-v3-933-pro", "protocol": "videos",
                    "profile": "manxue-933", "durations": [],
                    "image_count": 9, "video_count": 3, "audio_count": 3,
                },
                {
                    "model": "", "upstream_model": "seedance-2.0-fast", "protocol": "seedance",
                    "profile": "default", "durations": [],
                    "image_count": 5, "video_count": 1, "audio_count": 1,
                },
                {
                    "model": "", "upstream_model": "veo31-fast", "protocol": "videos",
                    "profile": "veo31-fast", "durations": [],
                    "image_count": 2, "video_count": 1, "audio_count": 1,
                },
            ],
        )

    def test_model_discovery_selects_gemini_omni_profile_for_native_alias(self):
        models = normalize_discovered_models({"data": [{"id": "omni-flash-720p"}]})

        self.assertEqual(models[0]["profile"], "gemini-omni")

    def test_model_discovery_falls_back_to_ark_v3_endpoint(self):
        captured = []

        class MockAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, url, **_kwargs):
                captured.append(url)
                if url.endswith("/v1/models"):
                    return httpx.Response(404, request=httpx.Request("GET", url), json={"error": "not found"})
                return httpx.Response(
                    200,
                    request=httpx.Request("GET", url),
                    json={"data": [{"id": "doubao-seedance-2-0-260128"}]},
                )

        client = TestClient(app)
        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        with patch("app.main.httpx.AsyncClient", MockAsyncClient):
            response = client.post(
                "/admin/api/upstreams/models",
                headers={"X-CSRF-Token": csrf_token(session)},
                json={
                    "base_url": "https://ark.example",
                    "api_key": "ark-key",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured, [
            "https://ark.example/v1/models",
            "https://ark.example/api/v3/models",
        ])
        self.assertEqual(response.json()["models"], [{
            "model": "",
            "upstream_model": "doubao-seedance-2-0-260128",
            "protocol": "ark-v3",
            "profile": "ark-seedance-2",
            "durations": [],
            "image_count": 9,
            "video_count": 3,
            "audio_count": 3,
        }])

    def test_model_discovery_selects_933_profile_for_native_aliases(self):
        models = normalize_discovered_models({"data": ["sora-v3-933-pro", "tejiasd2"]})

        self.assertEqual([model["profile"] for model in models], ["manxue-933", "manxue-933"])

    def test_pro666_model_discovery_assigns_channel_profiles_and_limits(self):
        model_names = [
            "firefly-seedance2-1080p",
            "firefly-seedance2-480p",
            "firefly-seedance2-720p",
            "firefly-seedance2-fast-480p",
            "firefly-seedance2-fast-720p",
            "sd2-431-720p-fast",
            "sd2-431-720p-pro",
            "sd2.5-480p",
            "sd2.5-720p",
            "sd2-mini",
            "sd2-5-720p",
            "sd2-5-vref-720p",
            "v1-seedance-2.0-480p",
            "v1-seedance-2.0-720p",
            "v1-seedance-2.0-mini-720p",
            "veo-omni",
            "video-900",
            "video-v1",
            "video-v1-face",
        ]

        discovered = normalize_discovered_models({"data": model_names})
        routes = {route["upstream_model"]: route for route in discovered}

        self.assertEqual(routes["firefly-seedance2-1080p"]["profile"], "pro666-firefly-1080p")
        self.assertEqual(routes["firefly-seedance2-fast-480p"]["profile"], "pro666-firefly-480p")
        self.assertEqual(routes["sd2-431-720p-pro"]["profile"], "pro666-sd2-431")
        self.assertEqual(routes["sd2.5-480p"]["profile"], "pro666-sd2-5-480p")
        self.assertEqual(routes["sd2.5-720p"]["profile"], "pro666-sd2-5")
        self.assertEqual(routes["sd2-mini"]["profile"], "pro666-sd2-mini")
        self.assertEqual(routes["v1-seedance-2.0-480p"]["profile"], "pro666-v1-seedance-480p")
        self.assertEqual(routes["v1-seedance-2.0-720p"]["profile"], "pro666-v1-seedance-720p")
        self.assertEqual(
            routes["v1-seedance-2.0-mini-720p"]["profile"],
            "pro666-v1-seedance-mini-720p",
        )
        self.assertEqual(routes["v1-seedance-2.0-480p"]["protocol"], "videos")
        self.assertEqual(routes["v1-seedance-2.0-720p"]["protocol"], "videos")
        self.assertEqual(routes["v1-seedance-2.0-mini-720p"]["protocol"], "videos")
        self.assertEqual(routes["sd2-5-vref-720p"]["profile"], "pro666-sd2-5")
        self.assertEqual(routes["veo-omni"]["profile"], "pro666-veo-omni")
        self.assertEqual(routes["video-900"]["profile"], "pro666-video-900")
        self.assertEqual(routes["video-v1-face"]["profile"], "pro666-video-v1")
        self.assertEqual(routes["sd2-431-720p-fast"]["image_count"], 4)
        self.assertEqual(routes["sd2.5-480p"]["durations"], list(range(4, 31)))
        self.assertEqual(routes["sd2.5-720p"]["durations"], list(range(4, 31)))
        self.assertEqual(routes["sd2-mini"]["durations"], list(range(4, 16)))
        self.assertEqual(routes["sd2-mini"]["image_count"], 9)
        self.assertEqual(routes["sd2-5-720p"]["image_count"], 30)
        self.assertEqual(routes["sd2-5-vref-720p"]["durations"], list(range(4, 31)))
        self.assertFalse(routes["video-v1"]["supports_video"])
        self.assertFalse(routes["veo-omni"]["supports_audio"])

    def test_public_model_alias_is_used_without_exposing_upstream_name(self):
        client = TestClient(app)
        models = client.get("/v1/models", headers={"Authorization": "Bearer test-adapter-key"})
        model_ids = [item["id"] for item in models.json()["data"]]
        self.assertIn("stable-manxue", model_ids)
        self.assertNotIn("manxue-900-10s", model_ids)

        capabilities = client.get("/v1/model-capabilities").json()["data"]
        stable = next(item for item in capabilities if item["id"] == "stable-manxue")
        self.assertEqual(stable["capabilities"]["durations"], [10])
        self.assertEqual(stable["capabilities"]["resolutions"], ["2k"])

        captured = {}
        response = httpx.Response(
            200,
            request=httpx.Request("POST", "https://private-upstream.example/v1/videos"),
            json={"task_id": "alias-upstream-task", "status": "queued"},
        )

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, *_args, **kwargs):
                captured["payload"] = kwargs["json"]
                return response

        with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            result = asyncio.run(create_video({"model": "stable-manxue", "prompt": "test", "duration": 10}, None))

        self.assertEqual(result.status_code, 200)
        self.assertEqual(captured["payload"]["model"], "manxue-900-10s")
        self.assertEqual(captured["payload"]["seconds"], "10")

    def test_route_supports_multiple_custom_durations(self):
        upstream = database.save_upstream(
            {
                "name": "duration-options",
                "base_url": "https://duration-options.example",
                "api_key": "duration-key",
                "enabled": True,
                "priority": 50,
                "routes": [
                    {
                        "model": "duration-options-model",
                        "upstream_model": "duration-options-upstream",
                        "protocol": "videos",
                        "profile": "default",
                        "durations": [4, 6, 30],
                        "resolutions": ["480p", "720p"],
                    }
                ],
            }
        )
        try:
            route = database.get_upstream(upstream["id"])["routes"][0]
            self.assertEqual(route["durations"], [4, 6, 30])
            self.assertEqual(route["resolutions"], ["480p", "720p"])
            capabilities = next(
                item for item in database.list_model_capabilities() if item["id"] == "duration-options-model"
            )
            self.assertEqual(capabilities["capabilities"]["durations"], [4, 6, 30])
            self.assertEqual(capabilities["capabilities"]["resolutions"], ["480p", "720p"])
        finally:
            database.delete_upstream(upstream["id"])

    def test_upstream_model_rename_preserves_selected_profile(self):
        upstream = database.save_upstream(
            {
                "name": "rename-profile",
                "base_url": "https://rename-profile.example",
                "api_key": "rename-key",
                "enabled": True,
                "priority": 50,
                "routes": [{
                    "model": "stable-public-name",
                    "upstream_model": "old-native-name",
                    "protocol": "videos",
                    "profile": "manxue-933",
                    "durations": [10, 15],
                    "image_count": 7,
                    "supports_video": False,
                    "supports_audio": True,
                    "forward_resolution": False,
                }],
            }
        )
        try:
            updated = database.save_upstream(
                {
                    "name": "rename-profile",
                    "base_url": "https://rename-profile.example",
                    "api_key": "",
                    "enabled": True,
                    "priority": 50,
                    "routes": [{
                        "model": "stable-public-name",
                        "upstream_model": "new-native-name",
                        "protocol": "videos",
                        "profile": "manxue-933",
                        "durations": [10, 15],
                        "image_count": 7,
                        "supports_video": False,
                        "supports_audio": True,
                        "forward_resolution": False,
                    }],
                },
                upstream["id"],
            )

            self.assertEqual(updated["routes"][0]["upstream_model"], "new-native-name")
            self.assertEqual(updated["routes"][0]["profile"], "manxue-933")
            self.assertEqual(updated["routes"][0]["durations"], [10, 15])
            self.assertEqual(updated["routes"][0]["image_count"], 7)
            self.assertFalse(updated["routes"][0]["supports_video"])
            self.assertTrue(updated["routes"][0]["supports_audio"])
            self.assertFalse(updated["routes"][0]["forward_resolution"])

            capabilities = next(
                item for item in database.list_model_capabilities() if item["id"] == "stable-public-name"
            )["capabilities"]
            self.assertEqual(capabilities["durations"], [10, 15])
            self.assertEqual(capabilities["maxImages"], 7)
            self.assertFalse(capabilities["referenceVideo"])
            self.assertEqual(capabilities["maxAudios"], 3)
        finally:
            database.delete_upstream(upstream["id"])

    def test_manxue_profile_transforms_canonical_payload(self):
        payload = transform_create_payload(
            {
                "model": "manxue-900-10s",
                "prompt": "test",
                "aspect_ratio": "16:9",
                "duration": 10,
                "resolution": "720p",
                "generate_audio": True,
                "image_urls": ["https://cdn/main.png", "https://cdn/ref.png"],
                "reference_video": "https://cdn/ref.mp4",
                "audio_urls": ["https://cdn/voice.mp3"],
            },
            "manxue-933",
        )
        self.assertEqual(
            payload,
            {
                "model": "manxue-900-10s",
                "prompt": "test",
                "aspect_ratio": "16:9",
                "seconds": "10",
                "resolution": "720p",
                "generate_audio": True,
                "image_url": "https://cdn/main.png",
                "reference_image_urls": ["https://cdn/ref.png"],
                "reference_videos": ["https://cdn/ref.mp4"],
                "audio_urls": ["https://cdn/voice.mp3"],
            },
        )
        self.assertEqual(capabilities_for("manxue-933", 10)["durations"], [10])

    def test_gemini_omni_profile_uses_images_array_for_single_reference(self):
        payload = transform_create_payload(
            {
                "model": "omni-flash-720p",
                "prompt": "test @图1",
                "aspect_ratio": "16:9",
                "duration": 10,
                "resolution": "720p",
                "generate_audio": True,
                "image_urls": ["https://cdn/reference.png"],
            },
            "gemini-omni",
        )

        self.assertEqual(
            payload,
            {
                "model": "omni-flash-720p",
                "prompt": "test @图1",
                "duration": 5,
                "resolution": "720P",
                "metadata": {"aspect_ratio": "16:9"},
                "images": ["https://cdn/reference.png"],
            },
        )
        self.assertEqual(capabilities_for("gemini-omni")["durations"], [5])
        self.assertEqual(capabilities_for("gemini-omni")["resolutions"], ["720p"])

    def test_gemini_omni_profile_accepts_nested_aspect_ratio(self):
        payload = transform_create_payload(
            {
                "model": "omni-flash-720p",
                "prompt": "test",
                "metadata": {"aspect_ratio": "9:16"},
            },
            "gemini-omni",
        )

        self.assertEqual(payload["metadata"], {"aspect_ratio": "9:16"})

    def test_gemini_omni_profile_accepts_upstream_images_input(self):
        images = ["https://cdn/one.png", "https://cdn/two.png"]

        payload = transform_create_payload(
            {"model": "omni-flash-720p", "prompt": "test", "images": images},
            "gemini-omni",
        )

        self.assertEqual(payload["images"], images)

    def test_pro666_video_v1_profile_uses_top_level_openai_video_fields(self):
        payload = transform_create_payload(
            {
                "model": "video-v1-face",
                "prompt": "test",
                "duration": 10,
                "aspect_ratio": "9:16",
                "resolution": "720p",
                "generate_audio": True,
                "image_urls": ["https://cdn/face.png"],
            },
            "pro666-video-v1",
        )

        self.assertEqual(payload, {
            "model": "video-v1-face",
            "prompt": "test",
            "duration": 10,
            "aspect_ratio": "9:16",
            "images": ["https://cdn/face.png"],
        })

    def test_manxue_933_forwards_every_reference_video(self):
        videos = ["https://cdn/one.mp4", "https://cdn/two.mp4", "https://cdn/three.mp4"]
        payload = transform_create_payload(
            {
                "model": "manxue-933",
                "prompt": "test",
                "reference_videos": videos,
                "video_url": "https://cdn/one.mp4",
            },
            "manxue-933",
        )

        self.assertEqual(payload["reference_videos"], videos)
        # The undocumented aliases must be consumed instead of leaking upstream.
        self.assertNotIn("video_url", payload)
        self.assertNotIn("video_urls", payload)
        self.assertEqual(capabilities_for("manxue-933")["maxVideos"], 3)

    def test_single_video_profiles_keep_one_reference_video(self):
        videos = ["https://cdn/one.mp4", "https://cdn/two.mp4", "https://cdn/three.mp4"]
        payload = transform_create_payload(
            {"model": "sora2", "prompt": "test", "reference_videos": videos},
            "gemini-omni",
        )
        self.assertEqual(payload["reference_video"], "https://cdn/one.mp4")
        self.assertNotIn("reference_videos", payload)
        self.assertEqual(capabilities_for("gemini-omni")["maxVideos"], 1)

    def test_reference_video_plural_array_wins_over_missing_singular(self):
        videos = ["https://cdn/one.mp4", "https://cdn/two.mp4"]
        payload = transform_create_payload(
            {"model": "manxue-933", "prompt": "test", "video_urls": videos},
            "manxue-933",
        )
        self.assertEqual(payload["reference_videos"], videos)

    def test_video_capabilities_report_a_count_for_every_channel(self):
        self.assertEqual(capabilities_for("ark-seedance-2")["maxVideos"], 3)
        self.assertEqual(capabilities_for("pro666-sd2-5")["maxVideos"], 3)
        self.assertEqual(capabilities_for("rolldek-sd25-ch1")["maxVideos"], 10)
        self.assertEqual(capabilities_for("mai-token-720p")["maxVideos"], 3)
        self.assertEqual(capabilities_for("funai-kling")["maxVideos"], 1)
        # 不支持参考视频时必须报 0，否则调用方会以为还能传。
        self.assertEqual(capabilities_for("rolldek-sd2-ch3", max_videos=0)["maxVideos"], 0)
        self.assertEqual(capabilities_for("sora2", max_videos=0)["maxVideos"], 0)

    def test_media_counts_resolve_from_the_legacy_capability_flags(self):
        # 旧前端只提交勾选：勾选为否记 0，勾选为是沿用渠道默认值，这样它保存
        # 出来的路由行为与迁移前完全一致。
        self.assertEqual(
            resolve_media_counts("rolldek-sd25-ch1", None, None, None, True, False, False),
            {"image_count": 30, "video_count": 0, "audio_count": 0},
        )
        # 显式数量永远优先，0 与留空同义（都是不支持）。
        self.assertEqual(
            resolve_media_counts("rolldek-sd25-ch1", 0, 7, 0),
            {"image_count": 0, "video_count": 7, "audio_count": 0},
        )

    def test_route_media_counts_treats_a_blank_count_as_unsupported(self):
        self.assertEqual(
            route_media_counts({"image_count": None, "video_count": None, "audio_count": None}),
            {"image": 0, "video": 0, "audio": 0},
        )
        self.assertEqual(
            route_media_counts({"image_count": 3, "video_count": 0, "audio_count": 2}),
            {"image": 3, "video": 0, "audio": 2},
        )

    def test_reference_media_counts_cover_every_adapter_spelling(self):
        counts = media_reference_counts({
            "image_urls": ["https://cdn/one.png"],
            "reference_images": ["https://cdn/two.png"],
            "first_frame_url": "https://cdn/frame.png",
            "videos": ["https://cdn/one.mp4", "https://cdn/two.mp4"],
            "video_refs": ["https://cdn/three.mp4"],
            "audios": ["https://cdn/voice.mp3"],
            "audio_url": "https://cdn/voice2.mp3",
            # 不是媒体，只是开关：不能算进音频数量里。
            "generate_audio": True,
        })
        self.assertEqual(counts, {"image": 3, "video": 3, "audio": 2})

    def test_reference_media_counts_dedupe_repeats_of_the_same_url(self):
        counts = media_reference_counts({
            "reference_videos": ["https://cdn/one.mp4", "https://cdn/one.mp4"],
            "video_url": "https://cdn/one.mp4",
        })
        self.assertEqual(counts["video"], 1)

    def test_media_limits_reject_instead_of_dropping_references(self):
        payload = {
            "model": "sd-2.5-ch1",
            "prompt": "test",
            "reference_videos": [f"https://cdn/{index}.mp4" for index in range(4)],
        }
        with self.assertRaisesRegex(MediaLimitError, "视频数量超过上限：本次请求 4 个，当前模型最多 3 个"):
            enforce_reference_media_limits(payload, {"image": 9, "video": 3, "audio": 3})

        # 上限内正常放行，且不修改请求内容（旧格式的单个 reference_video 原样透传）。
        legacy = {"model": "sora2", "prompt": "test", "reference_video": "https://cdn/one.mp4"}
        enforce_reference_media_limits(legacy, {"image": 1, "video": 1, "audio": 1})
        self.assertEqual(legacy["reference_video"], "https://cdn/one.mp4")

    def test_unsupported_media_reports_the_reason(self):
        with self.assertRaisesRegex(MediaLimitError, "图片数量超过上限：本次请求 2 张，当前模型不支持图片"):
            enforce_reference_media_limits(
                {"images": ["https://cdn/one.png", "https://cdn/two.png"]},
                {"image": 0, "video": 0, "audio": 0},
            )

    def test_adapter_aliases_cannot_bypass_the_media_limit(self):
        # ``videos`` / ``video_refs`` are adapter-level spellings. If the limit
        # ignored them a caller could evade the operator's budget by renaming
        # the field.
        with self.assertRaises(MediaLimitError):
            enforce_reference_media_limits(
                {
                    "model": "sd-2.5-ch1",
                    "prompt": "test",
                    "videos": ["https://cdn/one.mp4", "https://cdn/two.mp4"],
                },
                {"image": 9, "video": 1, "audio": 3},
            )

    def test_route_video_count_round_trips_and_drives_capabilities(self):
        model = f"video-count-{time.time_ns()}"
        upstream = database.save_upstream({
            "name": f"video-count-{time.time_ns()}",
            "base_url": "https://video-count.example",
            "api_key": "video-count-key",
            "enabled": True,
            "priority": 5,
            "routes": [{
                "model": model,
                "upstream_model": "sd-2.5-ch1",
                "protocol": "rolldek",
                "profile": "rolldek-sd25-ch1",
                "video_count": 2,
            }],
        })
        try:
            route = database.get_upstream(upstream["id"])["routes"][0]
            self.assertEqual(route["video_count"], 2)
            capabilities = next(
                item for item in database.list_model_capabilities() if item["id"] == model
            )["capabilities"]
            # The advertised limit must be the enforced one, not the channel's.
            self.assertEqual(capabilities["maxVideos"], 2)
        finally:
            database.delete_upstream(upstream["id"])

    def test_route_video_count_is_advertised_as_zero_when_disabled(self):
        model = f"video-off-{time.time_ns()}"
        upstream = database.save_upstream({
            "name": f"video-off-{time.time_ns()}",
            "base_url": "https://video-off.example",
            "api_key": "video-off-key",
            "enabled": True,
            "priority": 5,
            "routes": [{
                "model": model,
                "upstream_model": "sd-2.5-ch1",
                "protocol": "rolldek",
                "profile": "rolldek-sd25-ch1",
                "video_count": 0,
            }],
        })
        try:
            capabilities = next(
                item for item in database.list_model_capabilities() if item["id"] == model
            )["capabilities"]
            self.assertEqual(capabilities["maxVideos"], 0)
            self.assertFalse(capabilities["referenceVideo"])
        finally:
            database.delete_upstream(upstream["id"])

    def test_configured_video_count_applies_to_the_relayed_request(self):
        model = f"video-cap-{time.time_ns()}"
        upstream = database.save_upstream({
            "name": f"video-cap-{time.time_ns()}",
            "base_url": "https://video-cap.example",
            "api_key": "video-cap-key",
            "enabled": True,
            "priority": 5,
            "routes": [{
                "model": model,
                "upstream_model": "sd-2.5-ch1",
                "protocol": "rolldek",
                "profile": "rolldek-sd25-ch1",
                "video_count": 1,
            }],
        })
        self.assertEqual(upstream["routes"][0]["video_count"], 1)
        captured = {}

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, url, **kwargs):
                captured["payload"] = kwargs["json"]
                return httpx.Response(
                    200,
                    request=httpx.Request("POST", url),
                    json={"task_id": "video-cap-task", "status": "queued"},
                )

        try:
            with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(create_video({
                        "model": model,
                        "prompt": "test",
                        "reference_videos": [
                            "https://cdn/one.mp4",
                            "https://cdn/two.mp4",
                            "https://cdn/three.mp4",
                        ],
                    }, None))

            # 超过配置数量直接拒绝，并说明是哪种媒体、超了多少；请求不会发出。
            self.assertEqual(raised.exception.status_code, 400)
            self.assertEqual(
                raised.exception.detail,
                "视频数量超过上限：本次请求 3 个，当前模型最多 1 个",
            )
            self.assertEqual(captured, {})

            with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
                result = asyncio.run(create_video({
                    "model": model,
                    "prompt": "test",
                    "reference_videos": ["https://cdn/one.mp4"],
                }, None))

            self.assertEqual(result.status_code, 200)
            self.assertEqual(captured["payload"]["video_urls"], ["https://cdn/one.mp4"])
        finally:
            database.delete_upstream(upstream["id"])

    def test_legacy_single_reference_video_still_reaches_the_upstream(self):
        model = f"video-legacy-{time.time_ns()}"
        upstream = database.save_upstream({
            "name": f"video-legacy-{time.time_ns()}",
            "base_url": "https://video-legacy.example",
            "api_key": "video-legacy-key",
            "enabled": True,
            "priority": 5,
            "routes": [{
                "model": model,
                "upstream_model": "sd-2.5-ch1",
                "protocol": "rolldek",
                "profile": "rolldek-sd25-ch1",
            }],
        })
        captured = {}

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, url, **kwargs):
                captured["payload"] = kwargs["json"]
                return httpx.Response(
                    200,
                    request=httpx.Request("POST", url),
                    json={"task_id": "video-legacy-task", "status": "queued"},
                )

        try:
            with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
                result = asyncio.run(create_video({
                    "model": model,
                    "prompt": "test",
                    "reference_video": "https://cdn/legacy.mp4",
                }, None))

            self.assertEqual(result.status_code, 200)
            self.assertEqual(captured["payload"]["video_urls"], ["https://cdn/legacy.mp4"])
        finally:
            database.delete_upstream(upstream["id"])

    def test_admin_api_round_trips_the_configured_video_count(self):
        # The operator path goes through the admin HTTP API and the Pydantic
        # schema, so the field has to survive validation, persistence, and the
        # dashboard payload the editor reads back.
        model = f"video-admin-{time.time_ns()}"
        client = TestClient(app)
        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        headers = {"X-CSRF-Token": csrf_token(session)}

        created = client.post(
            "/admin/api/upstreams",
            headers=headers,
            json={
                "name": f"video-admin-{time.time_ns()}",
                "base_url": "https://video-admin.example",
                "api_key": "video-admin-key",
                "enabled": True,
                "priority": 5,
                "routes": [{
                    "model": model,
                    "upstream_model": "sd-2.5-ch1",
                    "protocol": "rolldek",
                    "profile": "rolldek-sd25-ch1",
                    "video_count": 4,
                }],
            },
        )
        self.assertEqual(created.status_code, 200)
        upstream_id = created.json()["id"]
        try:
            route = next(
                item for item in created.json()["routes"] if item["model"] == model
            )
            self.assertEqual(route["video_count"], 4)

            # 旧前端只会提交勾选：数量缺失时按勾选换算，勾选为否记 0。
            updated = client.put(
                f"/admin/api/upstreams/{upstream_id}",
                headers=headers,
                json={
                    "name": f"video-admin-{time.time_ns()}",
                    "base_url": "https://video-admin.example",
                    "api_key": "",
                    "enabled": True,
                    "priority": 5,
                    "routes": [{
                        "model": model,
                        "upstream_model": "sd-2.5-ch1",
                        "protocol": "rolldek",
                        "profile": "rolldek-sd25-ch1",
                        "supports_video": False,
                        "supports_audio": False,
                    }],
                },
            )
            self.assertEqual(updated.status_code, 200)
            route = next(
                item for item in updated.json()["routes"] if item["model"] == model
            )
            self.assertEqual(route["video_count"], 0)
            self.assertFalse(route["supports_video"])
            self.assertEqual(route["audio_count"], 0)
            self.assertEqual(route["image_count"], 30)
            self.assertEqual(
                next(
                    item for item in client.get("/v1/model-capabilities").json()["data"]
                    if item["id"] == model
                )["capabilities"]["maxVideos"],
                0,
            )
        finally:
            database.delete_upstream(upstream_id)

    def test_pro666_sd2_profile_normalizes_reference_media(self):
        payload = transform_create_payload(
            {
                "model": "sd2-431-720p-fast",
                "prompt": "test",
                "seconds": 8,
                "metadata": {"aspect_ratio": "21:9", "resolution": "720p"},
                "generate_audio": False,
                "image_url": "https://cdn/main.png",
                "reference_image_urls": ["https://cdn/ref.png"],
                "reference_videos": ["https://cdn/one.mp4", "https://cdn/two.mp4"],
                "audio_urls": ["https://cdn/voice.mp3"],
            },
            "pro666-sd2-431",
        )

        self.assertEqual(payload, {
            "model": "sd2-431-720p-fast",
            "prompt": "test",
            "duration": 8,
            "aspect_ratio": "21:9",
            "generateAudio": False,
            "resolution": "720p",
            "images": ["https://cdn/main.png", "https://cdn/ref.png"],
            "videos": ["https://cdn/one.mp4", "https://cdn/two.mp4"],
            "audios": ["https://cdn/voice.mp3"],
        })
        capabilities = capabilities_for("pro666-sd2-431")
        self.assertEqual(capabilities["durations"], list(range(4, 16)))
        self.assertEqual(capabilities["maxImages"], 4)
        self.assertEqual(capabilities["maxAudios"], 1)

    def test_pro666_sd2_first_last_frame_mode_omits_reference_arrays(self):
        payload = transform_create_payload(
            {
                "model": "sd2-5-vref-720p",
                "prompt": "test",
                "duration": 20,
                "firstFrameUrl": "https://cdn/first.png",
                "last_frame": "https://cdn/last.png",
                "images": ["https://cdn/ignored.png"],
                "videos": ["https://cdn/ignored.mp4"],
                "audios": ["https://cdn/ignored.mp3"],
            },
            "pro666-sd2-5",
        )

        self.assertEqual(payload["first_frame_url"], "https://cdn/first.png")
        self.assertEqual(payload["last_frame_url"], "https://cdn/last.png")
        self.assertNotIn("images", payload)
        self.assertNotIn("videos", payload)
        self.assertNotIn("audios", payload)
        self.assertEqual(capabilities_for("pro666-sd2-5")["maxImages"], 30)

    def test_pro666_sd2_profiles_match_current_public_models(self):
        sd_480p = capabilities_for("pro666-sd2-5-480p")
        sd_720p = capabilities_for("pro666-sd2-5")
        mini = capabilities_for("pro666-sd2-mini")

        self.assertEqual(sd_480p["durations"], list(range(4, 31)))
        self.assertEqual(sd_480p["resolutions"], ["480p"])
        self.assertEqual(sd_480p["maxImages"], 30)
        self.assertEqual(sd_480p["maxAudios"], 10)
        self.assertEqual(sd_720p["durations"], list(range(4, 31)))
        self.assertEqual(sd_720p["resolutions"], ["720p"])
        self.assertEqual(mini["durations"], list(range(4, 16)))
        self.assertEqual(mini["resolutions"], ["720p"])
        self.assertEqual(mini["maxImages"], 9)
        self.assertEqual(mini["maxAudios"], 3)

        v1_480p = capabilities_for("pro666-v1-seedance-480p")
        v1_720p = capabilities_for("pro666-v1-seedance-720p")
        v1_mini = capabilities_for("pro666-v1-seedance-mini-720p")
        for capabilities in (v1_480p, v1_720p, v1_mini):
            self.assertEqual(capabilities["durations"], list(range(4, 16)))
            self.assertEqual(capabilities["maxImages"], 9)
            self.assertEqual(capabilities["maxAudios"], 3)
            self.assertTrue(capabilities["referenceVideo"])
        self.assertEqual(v1_480p["resolutions"], ["480p"])
        self.assertEqual(v1_720p["resolutions"], ["720p"])
        self.assertEqual(v1_mini["resolutions"], ["720p"])

    def test_pro666_v1_seedance_uses_multimodal_video_payload(self):
        payload = transform_create_payload(
            {
                "model": "v1-seedance-2.0-720p",
                "prompt": "参考 @Image1 @Video1 @Audio1",
                "duration": 8,
                "aspect_ratio": "16:9",
                "generate_audio": True,
                "image_urls": ["https://cdn/image.png"],
                "video_urls": ["https://cdn/video.mp4"],
                "audio_urls": ["https://cdn/audio.mp3"],
            },
            "pro666-v1-seedance-720p",
        )

        self.assertEqual(payload["model"], "v1-seedance-2.0-720p")
        self.assertEqual(payload["duration"], 8)
        self.assertEqual(payload["aspect_ratio"], "16:9")
        self.assertTrue(payload["generateAudio"])
        self.assertEqual(payload["images"], ["https://cdn/image.png"])
        self.assertEqual(payload["videos"], ["https://cdn/video.mp4"])
        self.assertEqual(payload["audios"], ["https://cdn/audio.mp3"])

    def test_pro666_wan_family_routes_by_resolution_suffix(self):
        # wan3.0 没有出现在公开文档的模型矩阵里，能力取自价格页说明：
        # 「支持10图5视频5音频参考 原生过真人，可5-30s」。档位按后缀推导，
        # 上游再加 tier（-prime / -turbo 之类）不需要改代码。
        discovered = normalize_discovered_models({
            "data": [
                "wan3.0-480p",
                "wan3.0-720p",
                "wan3.0-1080p-prime",
                "wan3.0-720p-turbo",
            ]
        })
        routes = {route["upstream_model"]: route for route in discovered}

        self.assertEqual(routes["wan3.0-480p"]["profile"], "pro666-wan-480p")
        self.assertEqual(routes["wan3.0-720p"]["profile"], "pro666-wan-720p")
        self.assertEqual(routes["wan3.0-1080p-prime"]["profile"], "pro666-wan-1080p")
        self.assertEqual(routes["wan3.0-720p-turbo"]["profile"], "pro666-wan-720p")
        for route in routes.values():
            # 上游走的是 /v1/videos，请求体沿用全能参考格式（images/videos/audios）。
            self.assertEqual(route["protocol"], "videos")
            self.assertEqual(route["durations"], list(range(5, 31)))
            self.assertEqual(route["image_count"], 10)
            self.assertEqual(route["video_count"], 5)
            self.assertEqual(route["audio_count"], 5)

        self.assertEqual(capabilities_for("pro666-wan-480p")["resolutions"], ["480p"])
        self.assertEqual(capabilities_for("pro666-wan-720p")["resolutions"], ["720p"])
        self.assertEqual(capabilities_for("pro666-wan-1080p")["resolutions"], ["1080p"])
        self.assertEqual(capabilities_for("pro666-wan-720p")["durations"], list(range(5, 31)))

    def test_pro666_wan_does_not_capture_other_model_families(self):
        # 只有 ``wan<版本>-<分辨率>`` 形状的名字属于这个家族，别把别家的
        # wan 名字（或者是别的模型）误判成 pro666 的路由。
        for model in ("wanx-720p", "wan2.6-t2v", "wan-720p", "wan3-t2v-720p", "minimax_h3_lightx2v_no_pic"):
            with self.subTest(model=model):
                self.assertIsNone(pro666.suggest_route(model))
        self.assertEqual(suggest_protocol("wan2.6-t2v"), "videos")
        self.assertEqual(suggest_profile("wan2.6-t2v", "videos"), "default")

    def test_pro666_wan_payload_keeps_every_reference_array(self):
        # wan 用 pro666 文档里的全能参考格式：图片/视频/音频三种数组一起下发，
        # 且不能悄悄截断——数量上限由路由配置决定，越界在代理层就拒绝了。
        payload = transform_create_payload(
            {
                "model": "wan3.0-720p-prime",
                "prompt": "参考 @Image1 @Video1 @Audio1",
                "duration": 12,
                "aspect_ratio": "9:16",
                "generate_audio": True,
                "image_urls": ["https://cdn/a.png", "https://cdn/b.png"],
                "reference_videos": ["https://cdn/1.mp4", "https://cdn/2.mp4"],
                "audio_urls": ["https://cdn/voice.mp3"],
            },
            "pro666-wan-720p",
        )

        self.assertEqual(payload["model"], "wan3.0-720p-prime")
        self.assertEqual(payload["duration"], 12)
        self.assertEqual(payload["aspect_ratio"], "9:16")
        self.assertTrue(payload["generateAudio"])
        self.assertEqual(payload["images"], ["https://cdn/a.png", "https://cdn/b.png"])
        self.assertEqual(payload["videos"], ["https://cdn/1.mp4", "https://cdn/2.mp4"])
        self.assertEqual(payload["audios"], ["https://cdn/voice.mp3"])

        counts = route_media_counts({
            "image_count": 10, "video_count": 5, "audio_count": 5,
        })
        enforce_reference_media_limits(payload, counts)
        with self.assertRaises(MediaLimitError) as context:
            enforce_reference_media_limits(
                {**payload, "reference_videos": [f"https://cdn/{i}.mp4" for i in range(6)]},
                counts,
            )
        self.assertIn("视频数量超过上限", str(context.exception))

    def test_route_schema_accepts_every_registered_profile(self):
        # 后台保存接口过去把 profile 写成写死的枚举清单，新增渠道 profile 时
        # 下拉框里有、保存却 422。这里锁住「渠道登记过的 profile 都能存」，
        # 同时确认瞎写的名字仍被拒绝。
        for profile, definition in PROFILE_DEFINITIONS.items():
            with self.subTest(profile=profile):
                route = RouteInput(model=f"model-{profile}", upstream_model="", profile=profile)
                self.assertEqual(route.profile, profile)
                self.assertIn("request_format", definition)
        with self.assertRaises(ValueError):
            RouteInput(model="model-x", profile="not-a-registered-profile")

    def test_pro666_sd2_accepts_current_first_last_image_fields(self):
        payload = transform_create_payload(
            {
                "model": "sd2.5-480p",
                "prompt": "test",
                "duration": 10,
                "first_image": "https://cdn/first.png",
                "last_image": "https://cdn/last.png",
                "images": ["https://cdn/ignored.png"],
            },
            "pro666-sd2-5-480p",
        )

        self.assertEqual(payload["first_frame_url"], "https://cdn/first.png")
        self.assertEqual(payload["last_frame_url"], "https://cdn/last.png")
        self.assertNotIn("first_image", payload)
        self.assertNotIn("last_image", payload)
        self.assertNotIn("images", payload)

    def test_pro666_firefly_profile_preserves_advanced_options(self):
        payload = transform_create_payload(
            {
                "model": "firefly-seedance2-fast-480p",
                "prompt": "test @Image1 @Video1 @Audio1",
                "duration": 5,
                "aspect_ratio": "16:9",
                "resolution": "1080p",
                "generate_audio": True,
                "negative_prompt": "watermark",
                "auto_face": True,
                "auto_face_mode": "grid-mosaic",
                "images": ["https://cdn/image.png"],
                "reference_video": "https://cdn/video.mp4",
                "audio_urls": ["https://cdn/audio.mp3"],
            },
            "pro666-firefly-480p",
        )

        self.assertEqual(payload["generateAudio"], True)
        self.assertEqual(payload["images"], ["https://cdn/image.png"])
        self.assertEqual(payload["videos"], ["https://cdn/video.mp4"])
        self.assertEqual(payload["audios"], ["https://cdn/audio.mp3"])
        self.assertEqual(payload["negative_prompt"], "watermark")
        self.assertEqual(payload["auto_face_mode"], "grid-mosaic")
        self.assertNotIn("resolution", payload)

    def test_pro666_veo_omni_profile_builds_messages_for_images(self):
        payload = transform_create_payload(
            {
                "model": "veo-omni",
                "prompt": "keep the subject",
                "duration": 10,
                "aspect_ratio": "16:9",
                "resolution": "720p",
                "generate_audio": False,
                "messages": [],
                "reference_mode": "unsupported",
                "extra_body": {"unsupported": True},
                "image_urls": ["https://cdn/one.png", "https://cdn/two.png"],
            },
            "pro666-veo-omni",
        )

        self.assertEqual(payload, {
            "model": "veo-omni",
            "prompt": "keep the subject",
            "seconds": "10",
            "aspect_ratio": "16:9",
            "resolution": "720p",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": "keep the subject"},
                    {"type": "image_url", "image_url": {"url": "https://cdn/one.png", "detail": "high"}},
                    {"type": "image_url", "image_url": {"url": "https://cdn/two.png", "detail": "high"}},
                ],
            }],
        })

    def test_pro666_polling_finds_all_documented_video_url_locations(self):
        task = {"protocol": "videos", "model": "pro666-test", "created_at": 1}
        payloads = [
            ({"status": "completed", "video_url": "https://cdn/video.mp4"}, "https://cdn/video.mp4"),
            ({"status": "completed", "result_url": "https://cdn/result.mp4"}, "https://cdn/result.mp4"),
            ({"status": "completed", "download_url": "https://cdn/download.mp4"}, "https://cdn/download.mp4"),
            ({"status": "completed", "metadata": {"url": "https://cdn/metadata.mp4"}}, "https://cdn/metadata.mp4"),
        ]

        for payload, expected_url in payloads:
            with self.subTest(expected_url=expected_url):
                normalized, video_url = normalize_task_payload(task, payload)
                self.assertEqual(normalized["status"], "completed")
                self.assertEqual(video_url, expected_url)

        self.assertEqual(normalize_status("submitted"), "queued")

    def test_pro666_firefly_route_posts_to_videos_endpoint(self):
        route = normalize_discovered_models({"data": ["firefly-seedance2-fast-720p"]})[0]
        route["model"] = "public-firefly"
        upstream = database.save_upstream({
            "name": f"pro666-{time.time_ns()}",
            "base_url": "https://api.pro666.top",
            "api_key": "pro666-key",
            "enabled": True,
            "priority": 1,
            "routes": [route],
        })
        captured = {}
        response = httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.pro666.top/v1/videos"),
            json={"task_id": "pro666-task", "status": "submitted"},
        )

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, url, **kwargs):
                captured["url"] = url
                captured["payload"] = kwargs["json"]
                return response

        try:
            with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
                result = asyncio.run(create_video({
                    "model": "public-firefly",
                    "prompt": "test @Image1",
                    "duration": 6,
                    "aspect_ratio": "9:16",
                    "generate_audio": True,
                    "image_urls": ["https://cdn/image.png"],
                }, None))
        finally:
            with database.connection() as conn:
                conn.execute("DELETE FROM tasks WHERE upstream_id = ?", (upstream["id"],))
                conn.execute("DELETE FROM audit_requests WHERE upstream_id = ?", (upstream["id"],))
            database.delete_upstream(upstream["id"])

        self.assertEqual(result.status_code, 200)
        self.assertEqual(captured["url"], "https://api.pro666.top/v1/videos")
        self.assertEqual(captured["payload"], {
            "model": "firefly-seedance2-fast-720p",
            "prompt": "test @Image1",
            "duration": 6,
            "aspect_ratio": "9:16",
            "generateAudio": True,
            "images": ["https://cdn/image.png"],
        })

    def test_gemini_omni_route_forwards_images_array_to_upstream(self):
        upstream = database.save_upstream(
            {
                "name": "omni-upstream",
                "base_url": "https://omni.example",
                "api_key": "omni-key",
                "enabled": True,
                "priority": 1,
                "routes": [{
                    "model": "gemini-omni-flash",
                    "upstream_model": "omni-flash-720p",
                    "protocol": "videos",
                    "profile": "gemini-omni",
                }],
            }
        )
        captured = {}
        response = httpx.Response(
            200,
            request=httpx.Request("POST", "https://omni.example/v1/videos"),
            json={"task_id": "omni-task", "status": "queued"},
        )

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, *_args, **kwargs):
                captured["payload"] = kwargs["json"]
                return response

        try:
            with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
                result = asyncio.run(create_video({
                    "model": "gemini-omni-flash",
                    "prompt": "test @图1",
                    "image_urls": ["https://cdn/reference.png"],
                }, None))
            detail = database.get_audit_request(result.headers["X-Oneapi-Request-Id"])
            with database.connection() as conn:
                encrypted_payload = conn.execute(
                    "SELECT upstream_request_payload_encrypted FROM audit_requests WHERE relay_request_id = ?",
                    (result.headers["X-Oneapi-Request-Id"],),
                ).fetchone()["upstream_request_payload_encrypted"]
        finally:
            with database.connection() as conn:
                conn.execute("DELETE FROM tasks WHERE upstream_id = ?", (upstream["id"],))
                conn.execute("DELETE FROM audit_requests WHERE upstream_id = ?", (upstream["id"],))
            database.delete_upstream(upstream["id"])

        self.assertEqual(result.status_code, 200)
        self.assertEqual(captured["payload"]["model"], "omni-flash-720p")
        self.assertEqual(captured["payload"]["images"], ["https://cdn/reference.png"])
        self.assertNotIn("image_url", captured["payload"])
        self.assertEqual(detail["upstream_request_payload"], captured["payload"])
        self.assertNotIn("image_urls", detail["upstream_request_payload"])
        self.assertNotIn("https://cdn/reference.png", encrypted_payload)

    def test_model_capabilities_are_public_for_any_origin(self):
        response = TestClient(app).get(
            "/v1/model-capabilities",
            headers={"Origin": "https://canvas.example"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["access-control-allow-origin"], "*")
        self.assertTrue(any(item["id"] == "audit-model" for item in response.json()["data"]))

    def test_new_api_video_gateway_preserves_user_auth_body_and_response(self):
        captured = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            captured["method"] = request.method
            captured["url"] = str(request.url)
            captured["authorization"] = request.headers.get("authorization")
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                201,
                request=request,
                json={"task_id": "task_public_123", "status": "queued"},
                headers={"X-Oneapi-Request-Id": "req-123"},
            )

        transport = httpx.MockTransport(handler)
        real_async_client = httpx.AsyncClient

        def gateway_client(*args, **kwargs):
            return real_async_client(transport=transport, follow_redirects=False)

        client = TestClient(app)
        with patch("app.new_api_gateway.httpx.AsyncClient", side_effect=gateway_client):
            response = client.post(
                "/new-api/v1/videos",
                headers={
                    "Authorization": "Bearer user-new-api-key",
                    "Origin": "https://image.yyapi.cloud",
                },
                json={"model": "gemini-omni-flash", "prompt": "test"},
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["task_id"], "task_public_123")
        self.assertEqual(response.headers["x-oneapi-request-id"], "req-123")
        self.assertEqual(response.headers["access-control-allow-origin"], "https://image.yyapi.cloud")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["url"], f"{settings.new_api_gateway_base_url}/v1/videos")
        self.assertEqual(captured["authorization"], "Bearer user-new-api-key")
        self.assertEqual(captured["body"]["model"], "gemini-omni-flash")

    def test_new_api_gateway_forwards_upload_presign_request(self):
        captured = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            captured["method"] = request.method
            captured["url"] = str(request.url)
            captured["authorization"] = request.headers.get("authorization")
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                request=request,
                json={
                    "url": "https://tos.example/upload?signature=temporary",
                    "public_url": "https://tos.example/uploads/reference.png",
                    "method": "PUT",
                    "headers": {"Content-Type": "image/png"},
                    "expires_at": 1784682900,
                },
            )

        transport = httpx.MockTransport(handler)
        real_async_client = httpx.AsyncClient

        def gateway_client(*_args, **_kwargs):
            return real_async_client(transport=transport, follow_redirects=False)

        client = TestClient(app)
        with patch("app.new_api_gateway.httpx.AsyncClient", side_effect=gateway_client):
            response = client.post(
                "/new-api/v1/upload/presign",
                headers={"Authorization": "Bearer user-new-api-key"},
                json={"filename": "reference.png", "content_type": "image/png"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["method"], "PUT")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["url"], f"{settings.new_api_gateway_base_url}/v1/upload/presign")
        self.assertEqual(captured["authorization"], "Bearer user-new-api-key")
        self.assertEqual(captured["body"], {"filename": "reference.png", "content_type": "image/png"})

    def test_new_api_video_gateway_preflight_allows_workbench_post(self):
        response = TestClient(app).options(
            "/new-api/v1/videos",
            headers={
                "Origin": "https://image.yyapi.cloud",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["access-control-allow-origin"], "https://image.yyapi.cloud")
        self.assertIn("POST", response.headers["access-control-allow-methods"])

    def test_media_cors_exposes_stream_metadata(self):
        response = TestClient(app).get(
            "/healthz",
            headers={"Origin": "https://image.yyapi.cloud"},
        )
        self.assertEqual(response.status_code, 200)
        exposed = response.headers["access-control-expose-headers"].lower()
        for header in ("content-type", "content-length", "content-disposition", "content-range", "accept-ranges"):
            self.assertIn(header, exposed)

    def test_upstream_error_exposes_only_sanitized_message(self):
        request = httpx.Request("POST", "https://private-upstream.example/v1/videos")
        response = httpx.Response(
            400,
            request=request,
            json={
                "error": {
                    "message": "Reference video duration must be between 2 and 15 seconds\nSee https://private-upstream.example/docs",
                    "internal_url": "https://api.pixellelabs.com/private",
                },
                "request_id": "upstream-secret-id",
            },
        )
        result = upstream_error(response)
        body = json.loads(result.body)
        top_level_result = upstream_error(httpx.Response(
            422,
            request=request,
            json={"error": "invalid_request", "message": "The image count exceeds 9"},
        ))
        self.assertEqual(result.status_code, 400)
        self.assertEqual(
            body["error"]["message"],
            "Reference video duration must be between 2 and 15 seconds See [redacted URL]",
        )
        self.assertNotIn("pixellelabs", json.dumps(body))
        self.assertNotIn("upstream-secret-id", json.dumps(body))
        self.assertEqual(
            json.loads(top_level_result.body)["error"]["message"],
            "The image count exceeds 9",
        )

    def test_upstream_msg_is_forwarded_when_create_returns_no_task_id(self):
        response = httpx.Response(
            200,
            request=httpx.Request("POST", "https://autodl.art/api/v1/comfyui/comfyui_workflow/workflow"),
            json={
                "code": "RequestParameterIsWrong",
                "data": None,
                "msg": "参数：resolution 的值：768p(1:1) 不在 options 列表中",
                "request_id": "autodl-request-id",
            },
        )

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, *_args, **_kwargs):
                return response

        autodl_model = f"autodl-error-{time.time_ns()}"
        database.save_upstream({
            "name": autodl_model,
            "base_url": "https://autodl.art",
            "api_key": "autodl-key",
            "enabled": True,
            "priority": 1,
            "routes": [{
                "model": autodl_model,
                "upstream_model": "minimax_h3_lightx2v_no_pic",
                "protocol": "autodl-comfyui",
                "profile": "autodl-comfyui",
            }],
        })

        with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(create_video({
                    "model": autodl_model,
                    "prompt": "测试",
                    "resolution": "768p",
                    "aspect_ratio": "1:1",
                }, None))

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(
            raised.exception.detail,
            "参数：resolution 的值：768p(1:1) 不在 options 列表中",
        )

    def test_failed_task_exposes_upstream_message_only_on_failure(self):
        task = {
            "task_id": "upstream-task",
            "model": "public-model",
            "protocol": "ark-v3",
            "created_at": 100,
        }
        failed, _ = normalize_task_payload(task, {
            "status": "failed",
            "error": {
                "code": "InvalidParameter",
                "message": "Invalid API key sk-upstreamSecret123 and Bearer private-token",
                "internal": "do not expose",
            },
        })
        processing, _ = normalize_task_payload(task, {
            "status": "running",
            "error": {"message": "transient internal warning"},
        })
        top_level_message, _ = normalize_task_payload(task, {
            "status": "failed",
            "message": "The selected resolution is not supported",
        })

        self.assertEqual(
            failed["error"]["message"],
            "Invalid API key sk-[redacted] and Bearer [redacted]",
        )
        self.assertEqual(failed["error"]["code"], "video_generation_failed")
        self.assertIsNone(processing["error"])
        self.assertEqual(
            top_level_message["error"]["message"],
            "The selected resolution is not supported",
        )

    def test_create_response_exposes_message_when_task_immediately_fails(self):
        response = httpx.Response(
            200,
            request=httpx.Request("POST", "https://private-upstream.example/v1/videos"),
            json={
                "task_id": "immediate-failure-task",
                "status": "failed",
                "error": {"message": "Prompt violates the upstream policy"},
            },
        )

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, *_args, **_kwargs):
                return response

        with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            result = asyncio.run(create_video({"model": "audit-model", "prompt": "test"}, None))

        body = json.loads(result.body)
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["error"], {
            "message": "Prompt violates the upstream policy",
            "code": "video_generation_failed",
        })

    def test_create_response_infers_failure_when_error_omits_status(self):
        response = httpx.Response(
            200,
            request=httpx.Request("POST", "https://private-upstream.example/v1/videos"),
            json={
                "id": "implicit-failure-task",
                "error": {
                    "code": "upstream_error",
                    "message": "temporary account availability issue; please retry shortly",
                    "type": "upstream_error",
                },
            },
        )

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, *_args, **_kwargs):
                return response

        with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            result = asyncio.run(create_video({"model": "audit-model", "prompt": "test"}, None))

        body = json.loads(result.body)
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["progress"], 100)
        self.assertEqual(
            body["error"]["message"],
            "temporary account availability issue; please retry shortly",
        )

    def test_audit_data_is_correlated_and_encrypted(self):
        relay_request_id = database.start_audit_request(
            self.upstream["id"],
            "audit-model",
            "videos",
            {"model": "audit-model", "prompt": "private prompt"},
        )
        database.create_task(
            "upstream-audit-task",
            self.upstream["id"],
            relay_request_id,
            "audit-model",
            "videos",
            "queued",
        )
        database.record_audit_event(
            relay_request_id,
            "poll",
            200,
            '{"video_url":"https://api.pixellelabs.com/private.mp4"}',
            {"status": "completed"},
        )
        database.update_task(
            "upstream-audit-task",
            "completed",
            "https://api.pixellelabs.com/private.mp4",
            None,
        )
        self.assertTrue(database.set_public_task_id(relay_request_id, "task_public_123"))

        detail = database.get_audit_request(relay_request_id)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["request_payload"]["prompt"], "private prompt")
        self.assertEqual(detail["source_video_url"], "https://api.pixellelabs.com/private.mp4")
        self.assertEqual(
            detail["sanitized_video_url"],
            "https://zl.yyapi.cloud/public/videos/task_public_123/content",
        )
        sanitized = detail["events"][0]["sanitized_body"]
        for field in ("url", "video_url", "result_url", "download_url"):
            self.assertEqual(sanitized[field], detail["sanitized_video_url"])
        self.assertIn("pixellelabs", detail["events"][0]["upstream_body"])

        with database.connection() as conn:
            row = conn.execute(
                "SELECT request_payload_encrypted, source_video_url_encrypted FROM audit_requests WHERE relay_request_id = ?",
                (relay_request_id,),
            ).fetchone()
            event = conn.execute(
                "SELECT upstream_body_encrypted FROM audit_events WHERE relay_request_id = ?",
                (relay_request_id,),
            ).fetchone()
        self.assertNotIn("private prompt", row["request_payload_encrypted"])
        self.assertNotIn("pixellelabs", row["source_video_url_encrypted"])
        self.assertNotIn("pixellelabs", event["upstream_body_encrypted"])

    def test_failed_audit_does_not_publish_content_link(self):
        relay_request_id = database.start_audit_request(
            self.upstream["id"],
            "audit-model",
            "videos",
            {"model": "audit-model", "prompt": "failed prompt"},
        )
        database.create_task(
            "upstream-failed-task",
            self.upstream["id"],
            relay_request_id,
            "audit-model",
            "videos",
            "queued",
        )
        database.record_audit_event(
            relay_request_id,
            "poll",
            200,
            '{"status":"failed","video_url":"https://private-upstream.example/content"}',
            {"status": "failed", "error": {"message": "Video generation failed"}},
        )
        database.update_task(
            "upstream-failed-task",
            "failed",
            "https://private-upstream.example/content",
            "Video generation failed",
        )
        self.assertTrue(database.set_public_task_id(relay_request_id, "task_public_failed"))

        detail = database.get_audit_request(relay_request_id)

        self.assertIsNone(detail["sanitized_video_url"])
        self.assertNotIn("video_url", detail["events"][0]["sanitized_body"])

    def test_create_response_sets_new_api_correlation_header(self):
        response = httpx.Response(
            200,
            request=httpx.Request("POST", "https://private-upstream.example/v1/videos"),
            json={
                "id": "upstream-create-task",
                "task_id": "upstream-create-task",
                "status": "queued",
                "video_url": "https://api.pixellelabs.com/private-create.mp4",
            },
        )

        class MockAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def post(self, *_args, **_kwargs):
                return response

        with patch("app.proxy.httpx.AsyncClient", return_value=MockAsyncClient()):
            result = asyncio.run(
                create_video(
                    {"model": "audit-model", "prompt": "test"},
                    None,
                    "task_public_create",
                )
            )

        relay_request_id = result.headers["X-Oneapi-Request-Id"]
        body = result.body.decode()
        self.assertTrue(relay_request_id.startswith("vrq_"))
        self.assertNotIn("task_id", json.loads(body))
        self.assertNotIn("pixellelabs", body)
        detail = database.get_audit_request(relay_request_id)
        self.assertEqual(detail["upstream_task_id"], "upstream-create-task")
        self.assertEqual(detail["public_task_id"], "task_public_create")
        self.assertIsNotNone(detail["public_download_expires_at"])
        self.assertIn("pixellelabs", detail["events"][0]["upstream_body"])

    def test_log_pagination_clamps_page_and_page_size(self):
        page = database.paginate(total=25, page=9, page_size=10)
        self.assertEqual((page.page, page.pages, page.total, page.offset), (3, 3, 25, 20))
        page = database.paginate(total=25, page=0, page_size=10)
        self.assertEqual((page.page, page.pages, page.offset), (1, 3, 0))
        page = database.paginate(total=0, page=4, page_size=10)
        self.assertEqual((page.page, page.pages, page.total, page.offset), (1, 1, 0, 0))
        # A page size beyond the ceiling is clamped rather than rejected.
        page = database.paginate(total=10, page=1, page_size=10_000)
        self.assertEqual(page.page_size, database.MAX_LOG_PAGE_SIZE)
        self.assertEqual(database.DEFAULT_LOG_PAGE_SIZE, 10)

    def test_image_log_endpoint_pages_and_filters(self):
        model = f"image-page-{time.time_ns()}"
        upstream = image_database.save_upstream(
            {
                "name": "page-image",
                "base_url": "https://page-image.example",
                "api_key": "page-key",
                "enabled": True,
                "priority": 1,
                "routes": [{
                    "public_model": model,
                    "upstream_model": model,
                    "cost_per_request": 0.01,
                }],
            }
        )
        route = image_database.select_route(model)
        self.assertIsNotNone(route)
        try:
            for index in range(12):
                image_database.record_request(
                    route,
                    "generation",
                    model,
                    "1024x1024",
                    "high",
                    success=index % 2 == 0,
                    http_status=200 if index % 2 == 0 else 500,
                    latency_ms=100 + index,
                    health_outcome="success" if index % 2 == 0 else "failure",
                )

            client = TestClient(app)
            client.cookies.set(SESSION_COOKIE, create_session("admin"))

            first = client.get("/admin/api/images/requests", params={"q": model}).json()
            self.assertEqual(first["pagination"], {"page": 1, "page_size": 10, "pages": 2, "total": 12})
            self.assertEqual(len(first["requests"]), 10)

            second = client.get(
                "/admin/api/images/requests", params={"q": model, "page": 2}
            ).json()
            self.assertEqual(second["pagination"]["page"], 2)
            self.assertEqual(len(second["requests"]), 2)
            # The two pages never repeat a row.
            first_ids = {item["request_id"] for item in first["requests"]}
            self.assertFalse(first_ids & {item["request_id"] for item in second["requests"]})

            # A page past the end falls back to the last page instead of 404.
            overshoot = client.get(
                "/admin/api/images/requests", params={"q": model, "page": 99}
            ).json()
            self.assertEqual(overshoot["pagination"]["page"], 2)
            self.assertEqual(len(overshoot["requests"]), 2)

            page_size = client.get(
                "/admin/api/images/requests", params={"q": model, "page_size": 50}
            ).json()
            self.assertEqual(page_size["pagination"]["page_size"], 50)
            self.assertEqual(len(page_size["requests"]), 12)

            failures = client.get(
                "/admin/api/images/requests", params={"q": model, "outcome": "failed"}
            ).json()
            self.assertEqual(failures["pagination"]["total"], 6)
            self.assertTrue(all(not item["success"] for item in failures["requests"]))
        finally:
            with database.connection() as conn:
                conn.execute("DELETE FROM image_request_logs WHERE public_model = ?", (model,))
            image_database.delete_upstream(upstream["id"])

    def test_task_log_endpoint_pages(self):
        client = TestClient(app)
        client.cookies.set(SESSION_COOKIE, create_session("admin"))

        first = client.get("/admin/api/tasks", params={"page": 1, "page_size": 10}).json()
        self.assertEqual(first["pagination"]["page"], 1)
        self.assertEqual(first["pagination"]["page_size"], 10)
        self.assertLessEqual(len(first["tasks"]), 10)

        # An empty result set still reports one page so the control can hide cleanly.
        empty = client.get(
            "/admin/api/tasks", params={"q": f"vrq_absent_{time.time_ns()}"}
        ).json()
        self.assertEqual(empty["pagination"], {"page": 1, "page_size": 10, "pages": 1, "total": 0})
        self.assertEqual(empty["tasks"], [])


class UpstreamRangeTests(unittest.TestCase):
    """The browser <video> element needs 206 for Range requests even when the
    provider ignores Range and returns the whole file."""

    BODY = b"0123456789"

    def fetch(self, upstream_status, upstream_headers, request_headers):
        captured = {}

        def handler(request):
            captured["range"] = request.headers.get("range")
            body = self.BODY if upstream_status == 200 else self.BODY[:4]
            return httpx.Response(upstream_status, headers=upstream_headers, content=body)

        real_client = httpx.AsyncClient

        def client_factory(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        test_app = FastAPI()

        @test_app.get("/content")
        async def content(request: Request):
            return await stream_upstream_content("https://cdn.example/video.mp4", request)

        with patch("app.proxy.httpx.AsyncClient", new=client_factory):
            response = TestClient(test_app).get("/content", headers=request_headers)
        return response, captured

    def test_ignored_range_is_served_as_partial_content(self):
        cases = [
            ("bytes=4-", b"456789", "bytes 4-9/10"),
            ("bytes=-3", b"789", "bytes 7-9/10"),
            ("bytes=8-20", b"89", "bytes 8-9/10"),
            ("bytes=0-0", b"0", "bytes 0-0/10"),
        ]
        for range_header, body, content_range in cases:
            with self.subTest(range_header=range_header):
                response, captured = self.fetch(
                    200,
                    {"content-type": "video/mp4", "accept-ranges": "bytes"},
                    {"Range": range_header},
                )
                self.assertEqual(captured["range"], range_header)
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.content, body)
                self.assertEqual(response.headers["content-range"], content_range)
                self.assertEqual(response.headers["content-length"], str(len(body)))
                self.assertEqual(response.headers["accept-ranges"], "bytes")

    def test_tail_range_spanning_many_chunks_returns_exact_bytes(self):
        large_body = bytes(range(256)) * 4096
        start = len(large_body) - 300_000
        original_body = self.BODY
        self.BODY = large_body
        try:
            response, _ = self.fetch(200, {"content-type": "video/mp4"}, {"Range": f"bytes={start}-"})
        finally:
            self.BODY = original_body
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, large_body[start:])
        self.assertEqual(response.headers["content-range"], f"bytes {start}-{len(large_body) - 1}/{len(large_body)}")

    def test_range_beyond_size_is_unsatisfiable(self):
        response, _ = self.fetch(200, {"content-type": "video/mp4"}, {"Range": "bytes=10-"})
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response.headers["content-range"], "bytes */10")

    def test_unservable_range_returns_full_body_without_accept_ranges(self):
        cases = [
            {"Range": "bytes=0-1,4-5"},
            {"Range": "bytes=5-2"},
            {"Range": "items=0-1"},
            {"Range": "bytes=4-", "If-Range": '"etag"'},
        ]
        for request_headers in cases:
            with self.subTest(request_headers=request_headers):
                response, _ = self.fetch(
                    200, {"content-type": "video/mp4", "accept-ranges": "bytes"}, request_headers
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, self.BODY)
                self.assertNotIn("accept-ranges", response.headers)

    def test_upstream_partial_content_passes_through(self):
        response, _ = self.fetch(
            206,
            {"content-type": "video/mp4", "content-range": "bytes 0-3/10", "accept-ranges": "bytes"},
            {"Range": "bytes=0-3"},
        )
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b"0123")
        self.assertEqual(response.headers["content-range"], "bytes 0-3/10")

    def test_request_without_range_is_unchanged(self):
        response, captured = self.fetch(200, {"content-type": "video/mp4", "accept-ranges": "bytes"}, {})
        self.assertIsNone(captured["range"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.BODY)
        self.assertEqual(response.headers["accept-ranges"], "bytes")

    def test_public_video_range_response_is_inline_not_attachment(self):
        """A browser opening the public link must play it, not save it.

        Volcengine's storage links answer with ``content-disposition:
        attachment``; forwarding that left every public video as a download.
        """

        def handler(_request):
            return httpx.Response(
                200,
                headers={
                    "content-type": "video/mp4",
                    "content-length": str(len(self.BODY)),
                    "accept-ranges": "bytes",
                    "content-disposition": 'attachment; filename="021793591545092.mp4"',
                },
                content=self.BODY,
            )

        real_client = httpx.AsyncClient

        def client_factory(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        test_app = FastAPI()

        @test_app.get("/public/videos/{public_task_id}/content")
        async def content(public_task_id: str, request: Request):
            return await stream_upstream_content(
                "https://ark.example/clip.mp4",
                request,
                default_media_type="video/mp4",
                filename_stem=public_task_id,
            )

        with patch("app.proxy.httpx.AsyncClient", new=client_factory):
            response = TestClient(test_app).get(
                "/public/videos/task_abc/content", headers={"Range": "bytes=-4"}
            )
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b"6789")
        self.assertEqual(response.headers["content-range"], "bytes 6-9/10")
        self.assertEqual(response.headers["content-disposition"], 'inline; filename="task_abc.mp4"')


if __name__ == "__main__":
    unittest.main()
