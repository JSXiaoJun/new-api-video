from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx


os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "test-password")
os.environ.setdefault("SESSION_SECRET", "test-session-secret-with-more-than-32-chars")
os.environ.setdefault("ADAPTER_API_KEY", "test-adapter-key")
os.environ.setdefault("ENCRYPTION_KEY", "IougsRYbjtzQcNSrzLV2O-TQ3k1PDP69XcfdR3Lxp3I=")
TEST_DATA_DIR = tempfile.TemporaryDirectory()
os.environ.setdefault("DATA_DIR", TEST_DATA_DIR.name)

from fastapi.responses import Response

from app import database
from app.channels import mai_token
from app.model_profiles import (
    ResolutionNotAllowedError,
    capabilities_for,
    enforce_resolution,
    suggest_protocol,
)
from app.main import app, normalize_discovered_models
from app.proxy import create_video, fetch_task, stream_content
from app.security import SESSION_COOKIE, create_session, csrf_token
from fastapi.testclient import TestClient


class MaiTokenAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database.initialize()

    def test_base_url_detection_is_isolated(self):
        self.assertTrue(mai_token.is_mai_token_base_url("https://api.mai-token.com"))
        self.assertTrue(mai_token.is_mai_token_base_url("https://api.mai-token.com/v1"))
        self.assertFalse(mai_token.is_mai_token_base_url("https://mai-token.com"))
        self.assertFalse(mai_token.is_mai_token_base_url("https://api.pro666.top"))

    def test_documented_models_map_to_their_resolution_profiles(self):
        # A model nobody hardcoded still routes by its resolution suffix, so a
        # tier published upstream after this adapter shipped keeps working.
        self.assertEqual(mai_token.suggest_route("sd-3.0-720p")["profile"], "mai-token-720p")
        self.assertEqual(mai_token.suggest_route("sd-3.0-1080p")["resolutions"], ["1080p"])
        # A name with no resolution suffix cannot be routed and must be refused
        # rather than guessed at.
        self.assertIsNone(mai_token.suggest_route("sd-3.0"))
        self.assertIsNone(mai_token.suggest_route(""))
        expected = {
            "sd-2.0-1080p": ("mai-token-1080p", "1080p"),
            "sd-2.0-720p": ("mai-token-720p", "720p"),
            "sd-2.0-480p": ("mai-token-480p", "480p"),
            "sd-fast-720p": ("mai-token-720p", "720p"),
            "sd-fast-480p": ("mai-token-480p", "480p"),
            "sd-mini-720p": ("mai-token-720p", "720p"),
            "sd-mini-480p": ("mai-token-480p", "480p"),
        }
        for model, (profile, resolution) in expected.items():
            route = mai_token.suggest_route(model)
            self.assertIsNotNone(route, model)
            self.assertEqual(route["profile"], profile)
            self.assertEqual(route["resolutions"], [resolution])
            self.assertEqual(route["durations"], list(range(4, 16)))

    def test_protocol_detection_stays_strict(self):
        # ``suggest_route`` is intentionally loose, so detection must not use
        # it: another channel's model would otherwise be captured here.
        self.assertTrue(mai_token.is_known_model("sd-2.0-720p"))
        self.assertFalse(mai_token.is_known_model("sd-3.0-720p"))
        self.assertFalse(mai_token.is_known_model("v1-seedance-2.0-720p"))
        self.assertEqual(suggest_protocol("v1-seedance-2.0-720p"), "videos")
        self.assertEqual(suggest_protocol("sd-2.0-720p"), mai_token.PROTOCOL)

    def test_discovered_routes_keep_resolution_isolated_per_model(self):
        routes = normalize_discovered_models(
            list(mai_token.KNOWN_MODELS), mai_token.PROTOCOL
        )
        by_model = {route["upstream_model"]: route for route in routes}
        self.assertEqual(by_model["sd-2.0-1080p"]["protocol"], mai_token.PROTOCOL)
        self.assertEqual(by_model["sd-2.0-1080p"]["resolutions"], ["1080p"])
        self.assertEqual(by_model["sd-2.0-720p"]["resolutions"], ["720p"])
        self.assertEqual(by_model["sd-mini-480p"]["resolutions"], ["480p"])

    def test_model_discovery_probes_the_upstream_and_returns_live_models(self):
        # The catalog must come from the upstream, so a model published after
        # this adapter shipped shows up in the console without a code change.
        captured = []

        class MockAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, url, **kwargs):
                captured.append((url, kwargs.get("headers", {})))
                return httpx.Response(
                    200,
                    request=httpx.Request("GET", url),
                    json={"data": [{"id": "sd-2.0-720p"}, {"id": "sd-4.0-720p"}]},
                )

        client = TestClient(app)
        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        with patch("app.main.httpx.AsyncClient", MockAsyncClient):
            response = client.post(
                "/admin/api/upstreams/models",
                headers={"X-CSRF-Token": csrf_token(session)},
                json={"base_url": "https://api.mai-token.com", "api_key": "mai-key"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual([url for url, _ in captured], ["https://api.mai-token.com/v1/models"])
        # The probe has to carry the channel key, otherwise the upstream
        # answers 401 and the console cannot tell models from an auth failure.
        self.assertEqual(captured[0][1]["Authorization"], "Bearer mai-key")
        models = {item["upstream_model"]: item for item in response.json()["models"]}
        self.assertIn("sd-4.0-720p", models)
        self.assertEqual(models["sd-4.0-720p"]["protocol"], mai_token.PROTOCOL)
        self.assertEqual(models["sd-4.0-720p"]["profile"], "mai-token-720p")

    def test_model_discovery_falls_back_to_documented_models_when_endpoint_is_absent(self):
        # A 404 proves the endpoint does not exist, so the documented catalog is
        # the only source left and discovery must still succeed.
        class MockAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, url, **_kwargs):
                return httpx.Response(404, request=httpx.Request("GET", url), json={"error": "not found"})

        client = TestClient(app)
        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        with patch("app.main.httpx.AsyncClient", MockAsyncClient):
            response = client.post(
                "/admin/api/upstreams/models",
                headers={"X-CSRF-Token": csrf_token(session)},
                json={"base_url": "https://api.mai-token.com", "api_key": "mai-key"},
            )

        self.assertEqual(response.status_code, 200)
        models = {item["upstream_model"] for item in response.json()["models"]}
        self.assertEqual(models, set(mai_token.KNOWN_MODELS))

    def test_model_discovery_surfaces_an_auth_failure_instead_of_a_local_list(self):
        # A 401 is a real failure. Answering it with the local catalog would
        # hide a bad key behind a plausible-looking model list.
        class MockAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, url, **_kwargs):
                return httpx.Response(401, request=httpx.Request("GET", url), json={"error": "bad key"})

        client = TestClient(app)
        session = create_session("admin")
        client.cookies.set(SESSION_COOKIE, session)
        with patch("app.main.httpx.AsyncClient", MockAsyncClient):
            response = client.post(
                "/admin/api/upstreams/models",
                headers={"X-CSRF-Token": csrf_token(session)},
                json={"base_url": "https://api.mai-token.com", "api_key": "wrong-key"},
            )

        self.assertEqual(response.status_code, 502)
        self.assertIn("401", response.json()["detail"])

    def test_capabilities_match_the_documented_limits(self):
        caps = capabilities_for("mai-token-720p")
        self.assertEqual(caps["ratios"], ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"])
        self.assertEqual(caps["durations"], list(range(4, 16)))
        self.assertEqual(caps["maxImages"], 9)
        self.assertEqual(caps["maxAudios"], 3)
        self.assertEqual(caps["maxReferences"], 15)
        self.assertTrue(caps["referenceVideo"])

    def test_text_request_duplicates_prompt_and_sends_the_resolution(self):
        # The upstream requires an explicit ``resolution``; the model suffix is
        # only a fallback for callers that omit it. ``size`` and undeclared
        # client fields are still dropped: the tier travels as ``resolution``.
        payload = mai_token.transform_create_payload({
            "model": "sd-2.0-720p",
            "prompt": "夜晚天台的动作打斗",
            "seconds": "5",
            "ratio": "16:9",
            "generate_audio": True,
            "resolution": "1080p",
            "size": "1920x1080",
            "seed": -1,
            "extra_field": "dropped",
        })
        self.assertEqual(payload, {
            "model": "sd-2.0-720p",
            "prompt": "夜晚天台的动作打斗",
            "content": [{"type": "text", "text": "夜晚天台的动作打斗"}],
            "seconds": "5",
            "resolution": "1080p",
            "ratio": "16:9",
            "generate_audio": True,
            "seed": -1,
        })
        self.assertNotIn("size", payload)
        self.assertNotIn("extra_field", payload)

    def test_the_resolution_is_normalized_and_falls_back_to_the_model_suffix(self):
        from app.channels import mai_token as channel

        def sent(extra: dict) -> dict:
            return channel.transform_create_payload({
                "model": "sdg-2.5-1080p", "prompt": "p", **extra,
            })

        self.assertEqual(sent({})["resolution"], "1080p")
        self.assertEqual(sent({"resolution": "720P"})["resolution"], "720p")
        self.assertEqual(sent({"resolution": "1280x720"})["resolution"], "720p")
        self.assertEqual(sent({"metadata": {"resolution": "480P"}})["resolution"], "480p")
        # A name without a tier cannot invent one; the gateway rejects those
        # routes before this adapter runs.
        self.assertNotIn("resolution", channel.transform_create_payload(
            {"model": "video-900", "prompt": "p"}
        ))

    def test_media_is_split_into_typed_content_items(self):
        payload = mai_token.transform_create_payload({
            "model": "sd-2.0-720p",
            "prompt": "@image1 参考 @video1 与 @audio1",
            "duration": 15,
            "image_urls": [{"url": f"https://cdn.example/img-{index}.png"} for index in range(8)],
            "reference_image_urls": ["https://cdn.example/extra.png"],
            "audio_urls": [f"https://cdn.example/audio-{index}.mp3" for index in range(3)],
            "reference_videos": [f"https://cdn.example/video-{index}.mp4" for index in range(3)],
        })
        content = payload["content"]
        self.assertEqual(content[0], {"type": "text", "text": "@image1 参考 @video1 与 @audio1"})
        images = [item for item in content if item["type"] == "image_url"]
        audios = [item for item in content if item["type"] == "audio_url"]
        videos = [item for item in content if item["type"] == "video_url"]
        # Every supplied item reaches the upstream: nothing is trimmed.
        self.assertEqual(len(images), 9)
        self.assertEqual(len(audios), 3)
        self.assertEqual(len(videos), 3)
        self.assertTrue(all(item["role"] == "reference_image" for item in images))
        self.assertTrue(all(item["role"] == "reference_audio" for item in audios))
        self.assertTrue(all(item["role"] == "reference_video" for item in videos))
        self.assertEqual(payload["seconds"], "15")

    def test_over_the_documented_caps_is_refused_instead_of_trimmed(self):
        # Dropping the extras would bill the caller for reference media that
        # never reaches the upstream, so the create is refused and says why.
        cases = {
            "9 张图片": {"image_urls": [f"https://c/{i}.png" for i in range(10)]},
            "3 段音频": {"audio_urls": [f"https://c/{i}.mp3" for i in range(4)]},
            "3 段视频": {"reference_videos": [f"https://c/{i}.mp4" for i in range(4)]},
        }
        for expected, extra in cases.items():
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(mai_token.MaiTokenRequestError, expected):
                    mai_token.transform_create_payload({"model": "sd-2.0-720p", "prompt": "p", **extra})

    def test_first_and_last_frames_use_roles_and_share_the_image_budget(self):
        payload = mai_token.transform_create_payload({
            "model": "sd-2.0-720p",
            "prompt": "从首帧过渡到尾帧",
            "first_frame_url": "https://cdn.example/first.png",
            "last_frame": {"url": "https://cdn.example/last.png"},
            "image_urls": [f"https://cdn.example/ref-{index}.png" for index in range(7)],
        })
        images = [item for item in payload["content"] if item["type"] == "image_url"]
        self.assertEqual(images[0]["role"], "first_frame")
        self.assertEqual(images[0]["image_url"]["url"], "https://cdn.example/first.png")
        self.assertEqual(images[1]["role"], "last_frame")
        self.assertEqual(images[1]["image_url"]["url"], "https://cdn.example/last.png")
        # 2 frames + 7 references = the documented 9-image budget, all kept.
        self.assertEqual(len(images), mai_token.MAX_IMAGES)
        # A tenth image would exceed it: refused, because the frames count too.
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "9 张图片"):
            mai_token.transform_create_payload({
                "model": "sd-2.0-720p",
                "prompt": "p",
                "first_frame_url": "https://cdn.example/first.png",
                "last_frame": "https://cdn.example/last.png",
                "image_urls": [f"https://cdn.example/ref-{index}.png" for index in range(8)],
            })

    def test_a_length_outside_the_documented_range_is_refused(self):
        for value in (3, 16, "0", 0):
            with self.subTest(value=value):
                with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "4–15 秒"):
                    mai_token.transform_create_payload(
                        {"model": "sd-2.0-720p", "prompt": "p", "duration": value}
                    )
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "必须是整数秒"):
            mai_token.transform_create_payload(
                {"model": "sd-2.0-720p", "prompt": "p", "seconds": "5s"}
            )
        for value in (4, 15, "4", "15", 8.0):
            with self.subTest(value=value):
                self.assertEqual(
                    mai_token.transform_create_payload(
                        {"model": "sd-2.0-720p", "prompt": "p", "seconds": value}
                    )["seconds"],
                    str(int(float(value))),
                )

    def test_request_errors_name_the_model_instead_of_the_upstream(self):
        cases = (
            (
                {"model": "sd-2.0-720p", "prompt": "p", "duration": 19},
                "sd-2.0-720p 模型只支持 4–15 秒",
            ),
            (
                {"model": "sd-2.0-720p", "prompt": "p", "aspect_ratio": "2:1"},
                "sd-2.0-720p 模型只支持画面比例",
            ),
            (
                {"model": "sd-2.0-720p", "prompt": "p", "resolution": "2160p"},
                "sd-2.0-720p 模型只支持分辨率",
            ),
            (
                {
                    "model": "sd-2.0-720p",
                    "prompt": "p",
                    "image_urls": [f"https://cdn.example/ref-{index}.png" for index in range(10)],
                },
                "sd-2.0-720p 模型每个任务最多",
            ),
        )
        for payload, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(mai_token.MaiTokenRequestError) as raised:
                    mai_token.transform_create_payload(payload)
                message = str(raised.exception)
                self.assertIn(expected, message)
                self.assertNotIn("MAI Token", message)

    def test_errors_use_the_public_model_name_not_the_routed_one(self):
        with self.assertRaises(mai_token.MaiTokenRequestError) as raised:
            mai_token.transform_create_payload(
                {"model": "sd-2.0-720p", "prompt": "p", "duration": 19},
                public_model="sd2-903-720p",
            )
        self.assertIn("sd2-903-720p 模型只支持 4–15 秒", str(raised.exception))
        self.assertNotIn("sd-2.0-720p", str(raised.exception))
        # The public name is only a label; the upstream still gets its own name.
        body = mai_token.transform_create_payload(
            {"model": "sd-2.0-720p", "prompt": "p", "seconds": 5},
            public_model="sd2-903-720p",
        )
        self.assertEqual(body["model"], "sd-2.0-720p")

    def test_route_durations_override_the_documented_cap(self):
        # A route that publishes 4–30 must not be refused by the adapter's
        # stale 4–15 default: the published list is the enforced list.
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "4–15 秒"):
            mai_token.transform_create_payload(
                {"model": "sd-2.0-720p", "prompt": "p", "duration": 19},
            )
        body = mai_token.transform_create_payload(
            {"model": "sd-2.0-720p", "prompt": "p", "seconds": 19},
            durations=list(range(4, 31)),
        )
        self.assertEqual(body["seconds"], "19")

    def test_proxy_forwards_a_length_the_route_publishes(self):
        public_model = f"mai-public-{time.time_ns()}"
        database.save_upstream({
            "name": public_model,
            "base_url": "https://api.mai-token.com",
            "api_key": "mai-secret",
            "enabled": True,
            "priority": 1,
            "routes": [{
                "model": public_model,
                "upstream_model": "sd-2.0-720p",
                "protocol": mai_token.PROTOCOL,
                "profile": "mai-token-720p",
                "durations": list(range(4, 31)),
                "resolutions": ["720p"],
                "image_count": 9,
                "supports_image": True,
                "supports_video": True,
                "supports_audio": True,
            }],
        })
        captured: dict = {}

        class MockAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def post(self, url, **kwargs):
                captured["json"] = kwargs["json"]
                return httpx.Response(
                    200,
                    request=httpx.Request("POST", url),
                    json={"id": "task_long", "status": "queued"},
                )

        with patch("app.proxy.httpx.AsyncClient", MockAsyncClient):
            created = asyncio.run(create_video({
                "model": public_model,
                "prompt": "p",
                "duration": 19,
                "resolution": "720p",
            }, None))
        self.assertEqual(created.status_code, 200)
        self.assertEqual(captured["json"]["seconds"], "19")
        self.assertEqual(captured["json"]["model"], "sd-2.0-720p")
        audit = database.get_audit_request(created.headers["X-Oneapi-Request-Id"])
        self.assertEqual(audit["status"], "queued")

    def test_an_unsupported_ratio_or_resolution_is_refused(self):
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "画面比例"):
            mai_token.transform_create_payload(
                {"model": "sd-2.0-720p", "prompt": "p", "aspect_ratio": "2:1"}
            )
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "只支持"):
            mai_token.transform_create_payload(
                {"model": "sd-2.0-720p", "prompt": "p", "resolution": "2160p"}
            )

    def test_ratio_is_derived_from_size_and_task_paths_are_encoded(self):
        payload = mai_token.transform_create_payload({
            "model": "sd-fast-480p",
            "prompt": "海浪",
            "size": "1920x1080",
        })
        self.assertEqual(payload["ratio"], "16:9")
        self.assertNotIn("seconds", payload)
        self.assertEqual(mai_token.task_path("task_abc"), "/v1/videos/task_abc")
        self.assertEqual(mai_token.content_path("task/a"), "/v1/videos/task%2Fa/content")
        self.assertEqual(
            mai_token.extract_create_task_id({"id": "task_1", "task_id": "ignored"}), "task_1"
        )

    def test_task_fields_accept_documented_poll_envelope(self):
        fields = mai_token.extract_task_fields({
            "status": "in_progress",
            "progress": 56,
            "error": None,
        })
        self.assertEqual(fields["status"], "in_progress")
        self.assertEqual(fields["progress"], 56)
        self.assertIsNone(fields["video_url"])
        completed = mai_token.extract_task_fields({
            "status": "completed",
            "progress": 100,
            "video_url": "https://cdn.mai-token.com/video/task_xxx.mp4",
        })
        self.assertEqual(completed["video_url"], "https://cdn.mai-token.com/video/task_xxx.mp4")
        failed = mai_token.extract_task_fields({
            "status": "failed",
            "error": {"code": "generation_failed", "message": "video generation failed"},
        })
        self.assertEqual(failed["error"]["message"], "video generation failed")

    def test_proxy_create_poll_and_download_are_channel_isolated(self):
        public_model = f"mai-token-public-{time.time_ns()}"
        upstream = database.save_upstream({
            "name": public_model,
            "base_url": "https://api.mai-token.com",
            "api_key": "mai-secret",
            "enabled": True,
            "priority": 1,
            "routes": [{
                "model": public_model,
                "upstream_model": "sd-2.0-720p",
                "protocol": mai_token.PROTOCOL,
                "profile": "mai-token-720p",
                "durations": list(range(4, 16)),
                "resolutions": ["720p"],
                "image_count": 9,
                "supports_image": True,
                "supports_video": True,
                "supports_audio": True,
            }],
        })
        self.assertEqual(upstream["routes"][0]["protocol"], mai_token.PROTOCOL)
        captured: dict[str, tuple[str, dict]] = {}
        task_id = f"task_{time.time_ns()}"
        video_url = "https://cdn.mai-token.com/video/result.mp4"

        class MockAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def post(self, url, **kwargs):
                captured["post"] = (url, kwargs)
                return httpx.Response(200, request=httpx.Request("POST", url), json={
                    "id": task_id, "object": "video", "status": "queued", "progress": 0,
                })

            async def get(self, url, **kwargs):
                captured["get"] = (url, kwargs)
                return httpx.Response(200, request=httpx.Request("GET", url), json={
                    "id": task_id, "status": "completed", "progress": 100, "video_url": video_url,
                })

        with patch("app.proxy.httpx.AsyncClient", MockAsyncClient):
            created = asyncio.run(create_video({
                "model": public_model,
                "prompt": "让 @image1 的人物做出武术动作",
                "seconds": "5",
                "ratio": "16:9",
                "resolution": "720p",
                "generate_audio": True,
                "image_urls": ["https://cdn.example/person.jpg"],
            }, None))
            fetched = asyncio.run(fetch_task(task_id))

        self.assertEqual(created.status_code, 200)
        self.assertEqual(json.loads(created.body)["status"], "queued")
        self.assertEqual(captured["post"][0], "https://api.mai-token.com/v1/videos")
        self.assertEqual(captured["post"][1]["headers"]["Authorization"], "Bearer mai-secret")
        self.assertEqual(captured["post"][1]["json"], {
            "model": "sd-2.0-720p",
            "prompt": "让 @image1 的人物做出武术动作",
            "content": [
                {"type": "text", "text": "让 @image1 的人物做出武术动作"},
                {
                    "type": "image_url",
                    "role": "reference_image",
                    "image_url": {"url": "https://cdn.example/person.jpg"},
                },
            ],
            "seconds": "5",
            "resolution": "720p",
            "ratio": "16:9",
            "generate_audio": True,
        })
        self.assertEqual(captured["get"][0], f"https://api.mai-token.com/v1/videos/{task_id}")
        self.assertEqual(json.loads(fetched.body)["status"], "completed")
        self.assertEqual(database.get_task(task_id)["source_video_url"], video_url)

        captured_download: dict[str, object] = {}

        async def mock_stream(source_url, _request, headers=None, **_kwargs):
            captured_download["url"] = source_url
            captured_download["headers"] = headers
            return Response(content=b"video", media_type="video/mp4")

        request = httpx.Request("GET", f"https://media.yyapi.cloud/public/videos/{task_id}/content")
        with patch("app.proxy.stream_upstream_content", new=mock_stream):
            asyncio.run(stream_content(task_id, request))
        self.assertEqual(captured_download["url"], video_url)
        self.assertNotIn("Authorization", captured_download["headers"])

    def test_completed_task_without_video_url_falls_back_to_content_endpoint(self):
        public_model = f"mai-token-download-{time.time_ns()}"
        database.save_upstream({
            "name": public_model,
            "base_url": "https://api.mai-token.com",
            "api_key": "mai-secret",
            "enabled": True,
            "priority": 1,
            "routes": [{
                "model": public_model,
                "upstream_model": "sd-fast-480p",
                "protocol": mai_token.PROTOCOL,
                "profile": "mai-token-480p",
                "durations": [4],
                "resolutions": ["480p"],
                "image_count": 0,
                "supports_image": False,
                "supports_video": False,
                "supports_audio": False,
            }],
        })
        task_id = f"task_{time.time_ns()}"
        database.create_task(task_id, database.select_upstream(public_model)["id"], None, public_model, mai_token.PROTOCOL, "completed")
        database.update_task(task_id, "completed", None, None)

        captured_download: dict[str, object] = {}

        async def mock_stream(source_url, _request, headers=None, **_kwargs):
            captured_download["url"] = source_url
            return Response(content=b"video", media_type="video/mp4")

        class MockAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def get(self, url, **_kwargs):
                return httpx.Response(200, request=httpx.Request("GET", url), json={
                    "id": task_id, "status": "completed", "progress": 100,
                })

        request = httpx.Request("GET", f"https://media.yyapi.cloud/public/videos/{task_id}/content")
        with patch("app.proxy.httpx.AsyncClient", MockAsyncClient), patch(
            "app.proxy.stream_upstream_content", new=mock_stream
        ):
            asyncio.run(stream_content(task_id, request))
        self.assertEqual(
            captured_download["url"],
            f"https://api.mai-token.com/v1/videos/{task_id}/content",
        )


class MaiTokenModernModelsTests(unittest.TestCase):
    """The seven models documented for ``sdj分组`` and ``happywan官方``."""

    SDJ_FIVE = ("sdj-2.5", "sdj-2.5-flash", "sdj-2.0", "sdj-2.0-fast", "sdj-2.0-mini")

    @classmethod
    def setUpClass(cls):
        database.initialize()

    def test_all_seven_are_recognised_as_this_channel(self):
        for model in (*self.SDJ_FIVE, "happywan", "happywan-prime"):
            with self.subTest(model=model):
                self.assertTrue(mai_token.is_known_model(model))
                self.assertEqual(suggest_protocol(model), mai_token.PROTOCOL)
                self.assertIsNotNone(mai_token.suggest_route(model))
        # A name that merely ends in a tier is still not proof enough.
        self.assertFalse(mai_token.is_known_model("v1-seedance-2.0-720p"))

    def test_route_hints_follow_the_document_tables(self):
        expected = {
            # model: (profile, durations, resolutions, (images, videos, audios))
            "sdj-2.5": ("mai-token-sdj-2.5", range(4, 31), ["480p", "720p", "1080p", "4k"], (9, 3, 3)),
            "sdj-2.5-flash": ("mai-token-sdj-2.5-flash", range(4, 31), ["480p", "720p"], (9, 3, 3)),
            "sdj-2.0": ("mai-token-sdj-2.0", range(4, 16), ["480p", "720p", "1080p", "4k"], (9, 3, 3)),
            "sdj-2.0-fast": ("mai-token-sdj-2.0-lite", range(4, 16), ["480p", "720p"], (9, 3, 3)),
            "sdj-2.0-mini": ("mai-token-sdj-2.0-lite", range(4, 16), ["480p", "720p"], (9, 3, 3)),
            "happywan": ("mai-token-happywan", range(4, 46), ["480p", "720p", "1080p"], (50, 10, 10)),
            "happywan-prime": ("mai-token-happywan", range(4, 46), ["480p", "720p", "1080p"], (50, 10, 10)),
        }
        for model, (profile, durations, resolutions, counts) in expected.items():
            with self.subTest(model=model):
                route = mai_token.suggest_route(model)
                self.assertEqual(route["profile"], profile)
                self.assertEqual(route["durations"], list(durations))
                self.assertEqual(route["resolutions"], resolutions)
                self.assertEqual(
                    (route["image_count"], route["video_count"], route["audio_count"]), counts
                )
                self.assertIn(profile, mai_token.PROFILE_DEFINITIONS)

    def test_published_capabilities_match_the_documents(self):
        sdj = capabilities_for("mai-token-sdj-2.5")
        self.assertEqual(sdj["maxImages"], 9)
        self.assertEqual(sdj["maxVideos"], 3)
        self.assertEqual(sdj["maxAudios"], 3)
        self.assertEqual(sdj["durations"], list(range(4, 31)))
        self.assertIn("4k", sdj["resolutions"])
        self.assertNotIn("adaptive", sdj["ratios"])
        happy = capabilities_for("mai-token-happywan")
        self.assertEqual((happy["maxImages"], happy["maxVideos"], happy["maxAudios"]), (50, 10, 10))
        self.assertEqual(happy["maxReferences"], 70)
        self.assertEqual(happy["durations"], list(range(4, 46)))
        self.assertIn("adaptive", happy["ratios"])

    def test_sdj_sends_the_tier_as_a_request_field(self):
        body = mai_token.transform_create_payload({
            "model": "sdj-2.0",
            "prompt": "雪山日出",
            "resolution": "4K",
            "ratio": "16:9",
            "duration": 5,
            "generate_audio": True,
            "return_last_frame": True,
        })
        self.assertEqual(body["resolution"], "4k")
        self.assertEqual(body["ratio"], "16:9")
        # The document types ``duration`` as an integer; ``seconds`` is the
        # documented alias, so the value goes out as one number, not a string.
        self.assertEqual(body["seconds"], 5)
        self.assertEqual(body["generate_audio"], True)
        self.assertEqual(body["return_last_frame"], True)
        self.assertEqual(body["content"], [{"type": "text", "text": "雪山日出"}])

    def test_sdj_first_and_last_frames_need_an_explicit_ratio(self):
        body = mai_token.transform_create_payload({
            "model": "sdj-2.5",
            "prompt": "过渡",
            "ratio": "9:16",
            "duration": 6,
            "first_frame": "https://cdn.example/first.png",
            "last_frame_url": "https://cdn.example/last.png",
        })
        self.assertEqual(body["content"][1:], [
            {"type": "image_url", "role": "first_frame",
             "image_url": {"url": "https://cdn.example/first.png"}},
            {"type": "image_url", "role": "last_frame",
             "image_url": {"url": "https://cdn.example/last.png"}},
        ])
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "必须明确传入 ratio"):
            mai_token.transform_create_payload({
                "model": "sdj-2.5",
                "prompt": "过渡",
                "duration": 6,
                "first_frame": "https://cdn.example/first.png",
            })

    def test_sdj_refuses_what_its_document_forbids(self):
        cases = (
            ({"duration": 16}, "4–15 秒"),
            ({"duration": "-1"}, "不支持 -1"),
            ({"ratio": "adaptive"}, "只支持画面比例"),
            ({"omni_reference_task_type": "edit"}, "不支持视频编辑/延长"),
            ({"images": [f"https://cdn.example/{index}.png" for index in range(10)]}, "最多 9 张图片"),
            ({"last_frame": "https://cdn.example/last.png"}, "必须同时提供首帧"),
            (
                {
                    "first_frame": "https://cdn.example/first.png",
                    "images": ["https://cdn.example/ref.png"],
                    "ratio": "16:9",
                },
                "不能与参考图片",
            ),
        )
        for extra, expected in cases:
            with self.subTest(expected=expected):
                payload = {"model": "sdj-2.0", "prompt": "p", **extra}
                with self.assertRaises(mai_token.MaiTokenRequestError) as raised:
                    mai_token.transform_create_payload(payload)
                self.assertIn(expected, str(raised.exception))

    def test_sdj_25_forwards_the_task_type_and_refuses_it_elsewhere(self):
        body = mai_token.transform_create_payload({
            "model": "sdj-2.5",
            "prompt": "把外套换成红色",
            "duration": 8,
            "omni_reference_task_type": "edit",
            "videos": ["https://cdn.example/source.mp4"],
        })
        self.assertEqual(body["omni_reference_task_type"], "edit")
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "必须提供参考视频"):
            mai_token.transform_create_payload({
                "model": "sdj-2.5",
                "prompt": "延长",
                "duration": 8,
                "omni_reference_task_type": "extend",
            })
        # Flash only edits, so extending has to be refused instead of trimmed.
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "只支持 auto、edit"):
            mai_token.transform_create_payload({
                "model": "sdj-2.5-flash",
                "prompt": "延长",
                "duration": 8,
                "omni_reference_task_type": "extend",
                "videos": ["https://cdn.example/source.mp4"],
            })

    def test_only_sdj_25_accepts_the_draft_mode(self):
        body = mai_token.transform_create_payload({
            "model": "sdj-2.5",
            "prompt": "草稿",
            "duration": 5,
            "draft": True,
        })
        self.assertTrue(body["draft"])
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "不支持样片模式"):
            mai_token.transform_create_payload({
                "model": "sdj-2.0",
                "prompt": "草稿",
                "duration": 5,
                "draft": True,
            })

    def test_route_publishing_4k_accepts_the_pixel_spelling(self):
        allowed = ["480p", "720p", "1080p", "4k"]
        enforce_resolution({"resolution": "4K"}, allowed)
        enforce_resolution({"resolution": "3840x2160"}, allowed)
        enforce_resolution({"resolution": "4k"}, allowed)
        with self.assertRaises(ResolutionNotAllowedError):
            enforce_resolution({"resolution": "1440p"}, allowed)

    def test_sdj_mini_needs_five_seconds_once_a_reference_video_is_used(self):
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "至少 5 秒"):
            mai_token.transform_create_payload({
                "model": "sdj-2.0-mini",
                "prompt": "p",
                "duration": 4,
                "videos": ["https://cdn.example/source.mp4"],
            })
        # Without a reference video four seconds is still inside the table.
        self.assertEqual(
            mai_token.transform_create_payload(
                {"model": "sdj-2.0-mini", "prompt": "p", "duration": 4}
            )["seconds"],
            4,
        )

    def test_happywan_supports_forty_five_seconds_and_seventy_references(self):
        body = mai_token.transform_create_payload({
            "model": "happywan-prime",
            "prompt": "宣传片",
            "duration": 45,
            "resolution": "1080p",
            "referenceImages": [f"https://cdn.example/{index}.png" for index in range(50)],
            "referenceVideos": [f"https://cdn.example/{index}.mp4" for index in range(10)],
            "referenceAudios": [f"https://cdn.example/{index}.mp3" for index in range(10)],
        })
        self.assertEqual(body["seconds"], 45)
        types = [item["type"] for item in body["content"]]
        self.assertEqual(types.count("image_url"), 50)
        self.assertEqual(types.count("video_url"), 10)
        self.assertEqual(types.count("audio_url"), 10)
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "4–45 秒"):
            mai_token.transform_create_payload(
                {"model": "happywan", "prompt": "p", "duration": 46}
            )
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "最多 10 段视频"):
            mai_token.transform_create_payload({
                "model": "happywan",
                "prompt": "p",
                "videos": [f"https://cdn.example/{index}.mp4" for index in range(11)],
            })

    def test_happywan_adaptive_ratio_needs_a_reference_video(self):
        body = mai_token.transform_create_payload({
            "model": "happywan",
            "prompt": "p",
            "duration": 10,
            "ratio": "adaptive",
            "videos": ["https://cdn.example/source.mp4"],
        })
        self.assertEqual(body["ratio"], "adaptive")
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "仅在有参考视频时可用"):
            mai_token.transform_create_payload({
                "model": "happywan",
                "prompt": "p",
                "duration": 10,
                "ratio": "adaptive",
            })
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "参考音频不能单独使用"):
            mai_token.transform_create_payload({
                "model": "happywan",
                "prompt": "p",
                "duration": 10,
                "audios": ["https://cdn.example/bgm.mp3"],
            })
        with self.assertRaisesRegex(mai_token.MaiTokenRequestError, "提示词最多"):
            mai_token.transform_create_payload(
                {"model": "happywan", "prompt": "x" * 20001, "duration": 10}
            )

    def test_legacy_suffix_models_keep_their_request_body(self):
        body = mai_token.transform_create_payload(
            {"model": "sd-2.0-720p", "prompt": "p", "seconds": 5}
        )
        self.assertEqual(body["seconds"], "5")
        self.assertEqual(body["resolution"], "720p")
        self.assertNotIn("ratio", body)
        self.assertEqual(
            mai_token.suggest_route("sd-2.0-720p")["profile"], "mai-token-720p"
        )

    def test_discovery_suggests_the_documented_profiles(self):
        models = normalize_discovered_models(
            [{"id": model} for model in (*self.SDJ_FIVE, "happywan", "happywan-prime")],
            mai_token.PROTOCOL,
        )
        by_model = {item["upstream_model"]: item for item in models}
        self.assertEqual(
            set(by_model), set(self.SDJ_FIVE) | {"happywan", "happywan-prime"}
        )
        self.assertEqual(by_model["sdj-2.5"]["profile"], "mai-token-sdj-2.5")
        self.assertEqual(by_model["happywan"]["profile"], "mai-token-happywan")

    def test_create_forwards_the_documented_body(self):
        public_model = f"mai-public-{time.time_ns()}"
        upstream = database.save_upstream({
            "name": public_model,
            "base_url": "https://api.mai-token.com",
            "api_key": "mai-secret",
            "enabled": True,
            "priority": 1,
            "routes": [{
                "model": public_model,
                "upstream_model": "happywan",
                "protocol": mai_token.PROTOCOL,
                "profile": "mai-token-happywan",
                "durations": list(range(4, 46)),
                "resolutions": ["480p", "720p", "1080p"],
                "image_count": 50,
                "video_count": 10,
                "audio_count": 10,
            }],
        })
        task_id = f"task_{time.time_ns()}"
        captured: dict = {}

        class MockAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def post(self, url, **kwargs):
                captured["post"] = (url, kwargs)
                return httpx.Response(
                    200,
                    request=httpx.Request("POST", url),
                    json={"id": task_id, "task_id": task_id, "status": "queued", "progress": 0},
                )

        try:
            with patch("app.proxy.httpx.AsyncClient", MockAsyncClient):
                created = asyncio.run(create_video({
                    "model": public_model,
                    "prompt": "海边日落",
                    "duration": 40,
                    "resolution": "1080p",
                    "ratio": "16:9",
                    "first_frame": "https://cdn.example/first.png",
                }, None))
            self.assertEqual(json.loads(created.body)["status"], "queued")
            url, kwargs = captured["post"]
            self.assertEqual(url, "https://api.mai-token.com/v1/videos")
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer mai-secret")
            body = kwargs["json"]
            self.assertEqual(body["model"], "happywan")
            self.assertEqual(body["seconds"], 40)
            self.assertEqual(body["resolution"], "1080p")
            self.assertEqual(body["ratio"], "16:9")
            self.assertEqual(body["content"][1]["role"], "first_frame")
        finally:
            database.delete_upstream(upstream["id"])


if __name__ == "__main__":
    unittest.main()
