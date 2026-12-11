from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterator, NamedTuple

from .config import DEFAULT_PUBLIC_LINK_BASE_URL, PUBLIC_LINK_BASE_URLS, settings
from .model_profiles import (
    MAX_DURATION_SECONDS,
    capabilities_for,
    effective_media_counts,
    iter_media_references,
    resolve_media_counts,
    route_media_counts,
    suggest_profile,
)
from .security import secret_box


PUBLIC_VIDEO_DOWNLOAD_LIMIT = 50
PUBLIC_VIDEO_DOWNLOAD_LIMIT_MIN = 1
PUBLIC_VIDEO_DOWNLOAD_LIMIT_MAX = 10_000
PUBLIC_VIDEO_LINK_TTL_SECONDS = 24 * 60 * 60

# Both log views page through their history. Ten rows keeps the audit table
# readable without scrolling, and the ceiling bounds how much a single admin
# request can pull out of SQLite.
DEFAULT_LOG_PAGE_SIZE = 10
MAX_LOG_PAGE_SIZE = 200


settings.data_dir.mkdir(parents=True, exist_ok=True)
DB_PATH = settings.data_dir / "adapter.db"


def _ensure_protocol_constraint(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'model_routes'"
    ).fetchone()
    if row is not None and all(
        protocol in (row["sql"] or "")
        for protocol in (
            "ark-v3", "o10-grok", "sub2api-video", "mai-token", "funai", "autodl-comfyui", "rolldek",
            "fuyao", "wangyue", "xingapi",
        )
    ):
        return

    # SQLite 无法原地修改 CHECK，重建表以保留已有路由并扩展协议枚举。
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.executescript(
            """
            ALTER TABLE model_routes RENAME TO model_routes_before_protocol_expand;
            CREATE TABLE model_routes (
                id INTEGER PRIMARY KEY,
                upstream_id INTEGER NOT NULL REFERENCES upstreams(id) ON DELETE CASCADE,
                model TEXT NOT NULL,
                upstream_model TEXT NOT NULL,
                protocol TEXT NOT NULL CHECK(protocol IN ('videos', 'seedance', 'ark-v3', 'o10-grok', 'sub2api-video', 'mai-token', 'funai', 'autodl-comfyui', 'rolldek', 'fuyao', 'wangyue', 'xingapi')),
                profile TEXT NOT NULL DEFAULT 'default',
                duration_override INTEGER,
                durations_json TEXT NOT NULL DEFAULT '[]',
                resolutions_json TEXT NOT NULL DEFAULT '[]',
                supports_image INTEGER NOT NULL DEFAULT 1,
                supports_video INTEGER NOT NULL DEFAULT 1,
                supports_audio INTEGER NOT NULL DEFAULT 1,
                image_count INTEGER,
                video_count INTEGER,
                audio_count INTEGER,
                enabled INTEGER NOT NULL DEFAULT 1,
                forward_resolution INTEGER NOT NULL DEFAULT 1,
                measure_reference_video INTEGER NOT NULL DEFAULT 0,
                UNIQUE(upstream_id, model)
            );
            INSERT INTO model_routes(
                id, upstream_id, model, upstream_model, protocol, profile, duration_override,
                durations_json, resolutions_json, supports_image, supports_video, supports_audio, image_count,
                video_count, audio_count, enabled, forward_resolution, measure_reference_video
            )
            SELECT
                id, upstream_id, model, upstream_model, protocol, profile, duration_override,
                durations_json, resolutions_json, supports_image, supports_video, supports_audio, image_count,
                video_count, audio_count, enabled, forward_resolution, measure_reference_video
            FROM model_routes_before_protocol_expand;
            DROP TABLE model_routes_before_protocol_expand;
            CREATE INDEX idx_model_routes_model ON model_routes(model);
            """
        )
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def _new_relay_request_id(prefix: str = "vrq") -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _encrypt_json(value: Any) -> str:
    return secret_box.encrypt(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _decrypt_json(value: str | None) -> Any:
    if not value:
        return None
    return json.loads(secret_box.decrypt(value))


def _encrypt_text(value: str | None) -> str | None:
    return secret_box.encrypt(value) if value else None


def _decrypt_text(value: str | None) -> str | None:
    return secret_box.decrypt(value) if value else None


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def initialize() -> None:
    with connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS upstreams (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                base_url TEXT NOT NULL,
                api_key_encrypted TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                priority INTEGER NOT NULL DEFAULT 100,
                passthrough_video_url INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                last_used_at INTEGER,
                deleted_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS model_routes (
                id INTEGER PRIMARY KEY,
                upstream_id INTEGER NOT NULL REFERENCES upstreams(id) ON DELETE CASCADE,
                model TEXT NOT NULL,
                upstream_model TEXT NOT NULL,
                protocol TEXT NOT NULL CHECK(protocol IN ('videos', 'seedance', 'ark-v3', 'o10-grok', 'sub2api-video', 'mai-token', 'funai', 'autodl-comfyui', 'rolldek', 'fuyao', 'wangyue', 'xingapi')),
                profile TEXT NOT NULL DEFAULT 'default',
                duration_override INTEGER,
                resolutions_json TEXT NOT NULL DEFAULT '[]',
                enabled INTEGER NOT NULL DEFAULT 1,
                forward_resolution INTEGER NOT NULL DEFAULT 1,
                UNIQUE(upstream_id, model)
            );
            CREATE INDEX IF NOT EXISTS idx_model_routes_model ON model_routes(model);
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                upstream_id INTEGER NOT NULL REFERENCES upstreams(id),
                relay_request_id TEXT,
                model TEXT NOT NULL,
                protocol TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                source_video_url TEXT,
                error TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks(created_at DESC);
            CREATE TABLE IF NOT EXISTS audit_requests (
                relay_request_id TEXT PRIMARY KEY,
                upstream_id INTEGER NOT NULL REFERENCES upstreams(id),
                upstream_task_id TEXT,
                public_task_id TEXT,
                model TEXT NOT NULL,
                protocol TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                request_payload_encrypted TEXT,
                upstream_request_payload_encrypted TEXT,
                source_video_url_encrypted TEXT,
                error TEXT,
                public_download_count INTEGER NOT NULL DEFAULT 0,
                public_download_expires_at INTEGER,
                create_url TEXT,
                idempotency_key TEXT,
                create_state TEXT,
                create_started_at INTEGER,
                create_attempts INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_audit_requests_created_at
                ON audit_requests(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_audit_requests_upstream_task_id
                ON audit_requests(upstream_task_id);
            CREATE INDEX IF NOT EXISTS idx_audit_requests_public_task_id
                ON audit_requests(public_task_id);
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY,
                relay_request_id TEXT NOT NULL REFERENCES audit_requests(relay_request_id) ON DELETE CASCADE,
                phase TEXT NOT NULL,
                http_status INTEGER,
                upstream_body_encrypted TEXT,
                sanitized_body_encrypted TEXT,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_audit_events_request
                ON audit_events(relay_request_id, id DESC);
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            """
        )
        default_public_link_base_url = (
            settings.new_api_public_base_url
            if settings.new_api_public_base_url in PUBLIC_LINK_BASE_URLS
            else DEFAULT_PUBLIC_LINK_BASE_URL
        )
        conn.execute(
            "INSERT OR IGNORE INTO app_settings(key, value, updated_at) VALUES('public_link_base_url', ?, ?)",
            (default_public_link_base_url, int(time.time())),
        )
        conn.execute(
            "INSERT OR IGNORE INTO app_settings(key, value, updated_at) VALUES('public_video_download_limit', ?, ?)",
            (str(PUBLIC_VIDEO_DOWNLOAD_LIMIT), int(time.time())),
        )
        upstream_columns = {row["name"] for row in conn.execute("PRAGMA table_info(upstreams)").fetchall()}
        if "deleted_at" not in upstream_columns:
            conn.execute("ALTER TABLE upstreams ADD COLUMN deleted_at INTEGER")
        if "passthrough_video_url" not in upstream_columns:
            # 有的上游返回官方直链，链接本身不暴露中间层，运营希望原样返回。
            # 默认 0 保持现有的脱敏链接行为，升级后已有上游不受影响。
            conn.execute(
                "ALTER TABLE upstreams ADD COLUMN passthrough_video_url INTEGER NOT NULL DEFAULT 0"
            )
        task_columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "relay_request_id" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN relay_request_id TEXT")
        if "reference_videos_encrypted" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN reference_videos_encrypted TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_relay_request_id ON tasks(relay_request_id)")

        audit_columns = {row["name"] for row in conn.execute("PRAGMA table_info(audit_requests)").fetchall()}
        if "public_download_count" not in audit_columns:
            conn.execute(
                "ALTER TABLE audit_requests ADD COLUMN public_download_count INTEGER NOT NULL DEFAULT 0"
            )
        if "public_download_expires_at" not in audit_columns:
            conn.execute("ALTER TABLE audit_requests ADD COLUMN public_download_expires_at INTEGER")
        if "upstream_request_payload_encrypted" not in audit_columns:
            conn.execute("ALTER TABLE audit_requests ADD COLUMN upstream_request_payload_encrypted TEXT")
        for column, definition in (
            ("create_url", "TEXT"),
            ("idempotency_key", "TEXT"),
            ("create_state", "TEXT"),
            ("create_started_at", "INTEGER"),
            ("create_attempts", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in audit_columns:
                conn.execute(f"ALTER TABLE audit_requests ADD COLUMN {column} {definition}")
        conn.execute(
            """
            UPDATE audit_requests
            SET public_download_expires_at = updated_at + ?
            WHERE public_task_id IS NOT NULL AND public_download_expires_at IS NULL
            """,
            (PUBLIC_VIDEO_LINK_TTL_SECONDS,),
        )

        route_columns = {row["name"] for row in conn.execute("PRAGMA table_info(model_routes)").fetchall()}
        if "upstream_model" not in route_columns:
            conn.execute("ALTER TABLE model_routes ADD COLUMN upstream_model TEXT")
            conn.execute("UPDATE model_routes SET upstream_model = model WHERE upstream_model IS NULL OR upstream_model = ''")
        profile_added = "profile" not in route_columns
        if profile_added:
            conn.execute("ALTER TABLE model_routes ADD COLUMN profile TEXT NOT NULL DEFAULT 'default'")
        if "duration_override" not in route_columns:
            conn.execute("ALTER TABLE model_routes ADD COLUMN duration_override INTEGER")
        if "durations_json" not in route_columns:
            conn.execute("ALTER TABLE model_routes ADD COLUMN durations_json TEXT NOT NULL DEFAULT '[]'")
            legacy_routes = conn.execute(
                "SELECT id, duration_override FROM model_routes WHERE duration_override IS NOT NULL"
            ).fetchall()
            for route in legacy_routes:
                if 1 <= route["duration_override"] <= MAX_DURATION_SECONDS:
                    conn.execute(
                        "UPDATE model_routes SET durations_json = ? WHERE id = ?",
                        (json.dumps([route["duration_override"]]), route["id"]),
                    )
        if "resolutions_json" not in route_columns:
            conn.execute("ALTER TABLE model_routes ADD COLUMN resolutions_json TEXT NOT NULL DEFAULT '[]'")
        for column in ("supports_image", "supports_video", "supports_audio"):
            if column not in route_columns:
                conn.execute(f"ALTER TABLE model_routes ADD COLUMN {column} INTEGER NOT NULL DEFAULT 1")
        if "image_count" not in route_columns:
            conn.execute("ALTER TABLE model_routes ADD COLUMN image_count INTEGER")
        if "video_count" not in route_columns:
            conn.execute("ALTER TABLE model_routes ADD COLUMN video_count INTEGER")
        audio_count_added = "audio_count" not in route_columns
        if audio_count_added:
            conn.execute("ALTER TABLE model_routes ADD COLUMN audio_count INTEGER")
        if "enabled" not in route_columns:
            conn.execute("ALTER TABLE model_routes ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
        if "forward_resolution" not in route_columns:
            conn.execute("ALTER TABLE model_routes ADD COLUMN forward_resolution INTEGER NOT NULL DEFAULT 1")
        if "measure_reference_video" not in route_columns:
            conn.execute("ALTER TABLE model_routes ADD COLUMN measure_reference_video INTEGER NOT NULL DEFAULT 0")
        # One upstream model may back several public names, e.g. the per-
        # resolution routes the console's split button creates
        # (``wan3.0-video-480p`` and ``wan3.0-video-720p`` both call
        # ``wan3.0-video``). Public names stay unique via UNIQUE(upstream_id, model).
        conn.execute("DROP INDEX IF EXISTS idx_model_routes_upstream_model")
        _ensure_protocol_constraint(conn)
        if profile_added:
            for model in (
                "gemini-omni-flash",
                "sora2",
                "veo31-fast",
                "manxue-900",
                "manxue-933",
                "grok-imagine-1.0-video",
                "grok-imagine-video-1.5-fast",
                "grok-imagine-video-1.5-preview",
            ):
                conn.execute(
                    "UPDATE model_routes SET profile = ? WHERE model = ? AND profile = 'default'",
                    (suggest_profile(model, "videos"), model),
                )
        if audio_count_added:
            # 一次性迁移：过去“勾选 + 数量”的两种写法统一换算成明确的媒体数量。
            # 必须回填，否则新规则（留空 = 不支持）会让所有现存路由突然拒收参考
            # 媒体；回填用的是当时对外公布的数字，所以已上线的行为不变。这一步
            # 必须放在 profile 修正之后，否则算出来的是 default 渠道的默认值。
            _backfill_media_counts(conn)
        legacy_tasks = conn.execute(
            """
            SELECT task_id, upstream_id, model, protocol, status, source_video_url, error, created_at, updated_at
            FROM tasks WHERE relay_request_id IS NULL OR relay_request_id = ''
            """
        ).fetchall()
        for task in legacy_tasks:
            relay_request_id = _new_relay_request_id("vrq_legacy")
            conn.execute("UPDATE tasks SET relay_request_id = ? WHERE task_id = ?", (relay_request_id, task["task_id"]))
            conn.execute(
                """
                INSERT OR IGNORE INTO audit_requests(
                    relay_request_id, upstream_id, upstream_task_id, model, protocol, status,
                    source_video_url_encrypted, error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    relay_request_id,
                    task["upstream_id"],
                    task["task_id"],
                    task["model"],
                    task["protocol"],
                    task["status"],
                    _encrypt_text(task["source_video_url"]),
                    task["error"],
                    task["created_at"],
                    task["updated_at"],
                ),
            )


def _route_rows(conn: sqlite3.Connection, upstream_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT model, upstream_model, protocol, profile, duration_override, durations_json,
               resolutions_json, image_count, video_count, audio_count,
               enabled, forward_resolution, measure_reference_video
        FROM model_routes WHERE upstream_id = ? ORDER BY model
        """,
        (upstream_id,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["durations"] = _decode_durations(item.pop("durations_json"), item["duration_override"])
        item["resolutions"] = _decode_resolutions(item.pop("resolutions_json"))
        # 数量是唯一事实来源，留空（NULL）等同于 0 = 不支持；旧版前端还会读这
        # 三个布尔字段，因此按数量推导后一并返回，保持与执行结果一致。
        counts = {f"{kind}_count": value for kind, value in route_media_counts(item).items()}
        item.update(counts)
        item["supports_image"] = item["image_count"] > 0
        item["supports_video"] = item["video_count"] > 0
        item["supports_audio"] = item["audio_count"] > 0
        item["enabled"] = bool(item["enabled"])
        item["forward_resolution"] = bool(item["forward_resolution"])
        item["measure_reference_video"] = bool(item["measure_reference_video"])
        item["mapped_upstream_model"] = "" if item["model"] == item["upstream_model"] else item["upstream_model"]
        result.append(item)
    return result


def _backfill_media_counts(conn: sqlite3.Connection) -> None:
    """把旧路由的“勾选 + 可能为空的数量”换算成明确的媒体数量。"""
    rows = conn.execute(
        """
        SELECT id, profile, image_count, video_count, supports_image, supports_video, supports_audio
        FROM model_routes
        """
    ).fetchall()
    for row in rows:
        counts = resolve_media_counts(
            row["profile"],
            row["image_count"],
            row["video_count"],
            None,
            bool(row["supports_image"]),
            bool(row["supports_video"]),
            bool(row["supports_audio"]),
        )
        conn.execute(
            """
            UPDATE model_routes
            SET image_count = ?, video_count = ?, audio_count = ?,
                supports_image = ?, supports_video = ?, supports_audio = ?
            WHERE id = ?
            """,
            (
                counts["image_count"],
                counts["video_count"],
                counts["audio_count"],
                int(counts["image_count"] > 0),
                int(counts["video_count"] > 0),
                int(counts["audio_count"] > 0),
                row["id"],
            ),
        )


def _decode_durations(value: str | None, legacy_duration: int | None = None) -> list[int]:
    try:
        durations = json.loads(value or "[]")
    except (TypeError, ValueError):
        durations = []
    if not isinstance(durations, list):
        durations = []
    normalized = sorted({duration for duration in durations if isinstance(duration, int) and 1 <= duration <= MAX_DURATION_SECONDS})
    if normalized:
        return normalized
    if isinstance(legacy_duration, int) and 1 <= legacy_duration <= MAX_DURATION_SECONDS:
        return [legacy_duration]
    return []


def _decode_resolutions(value: str | None) -> list[str]:
    try:
        resolutions = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(resolutions, list):
        return []
    normalized: list[str] = []
    for resolution in resolutions:
        if not isinstance(resolution, str):
            continue
        item = resolution.strip()
        if item and item not in normalized:
            normalized.append(item)
    return normalized


def list_upstreams(include_keys: bool = False) -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute("SELECT * FROM upstreams WHERE deleted_at IS NULL ORDER BY priority, id").fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["enabled"] = bool(item["enabled"])
            item["passthrough_video_url"] = bool(item["passthrough_video_url"])
            item["routes"] = _route_rows(conn, item["id"])
            if include_keys:
                item["api_key"] = secret_box.decrypt(item.pop("api_key_encrypted"))
            else:
                item.pop("api_key_encrypted")
                item["api_key_set"] = True
            result.append(item)
        return result


def get_upstream(upstream_id: int, include_key: bool = False) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute("SELECT * FROM upstreams WHERE id = ?", (upstream_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["enabled"] = bool(item["enabled"])
        item["passthrough_video_url"] = bool(item["passthrough_video_url"])
        item["routes"] = _route_rows(conn, upstream_id)
        if include_key:
            item["api_key"] = secret_box.decrypt(item.pop("api_key_encrypted"))
        else:
            item.pop("api_key_encrypted")
        return item


def save_upstream(payload: dict[str, Any], upstream_id: int | None = None) -> dict[str, Any]:
    now = int(time.time())
    routes = payload["routes"]
    prepared_routes = [
        (
            route,
            route.get("durations")
            or ([route["duration_override"]] if isinstance(route.get("duration_override"), int) and 1 <= route["duration_override"] <= MAX_DURATION_SECONDS else []),
            resolve_media_counts(
                route.get("profile", "default"),
                route.get("image_count"),
                route.get("video_count"),
                route.get("audio_count"),
                route.get("supports_image", True),
                route.get("supports_video", True),
                route.get("supports_audio", True),
            ),
        )
        for route in routes
    ]
    with connection() as conn:
        if upstream_id is None:
            cursor = conn.execute(
                """
                INSERT INTO upstreams(
                    name, base_url, api_key_encrypted, enabled, priority,
                    passthrough_video_url, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["name"],
                    payload["base_url"],
                    secret_box.encrypt(payload["api_key"]),
                    int(payload["enabled"]),
                    payload["priority"],
                    int(bool(payload.get("passthrough_video_url", False))),
                    now,
                    now,
                ),
            )
            upstream_id = int(cursor.lastrowid)
        else:
            existing = conn.execute(
                "SELECT api_key_encrypted FROM upstreams WHERE id = ? AND deleted_at IS NULL",
                (upstream_id,),
            ).fetchone()
            if existing is None:
                raise KeyError("upstream_not_found")
            encrypted_key = existing["api_key_encrypted"]
            if payload.get("api_key"):
                encrypted_key = secret_box.encrypt(payload["api_key"])
            conn.execute(
                """
                UPDATE upstreams
                SET name = ?, base_url = ?, api_key_encrypted = ?, enabled = ?, priority = ?,
                    passthrough_video_url = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    payload["name"],
                    payload["base_url"],
                    encrypted_key,
                    int(payload["enabled"]),
                    payload["priority"],
                    int(bool(payload.get("passthrough_video_url", False))),
                    now,
                    upstream_id,
                ),
            )
            conn.execute("DELETE FROM model_routes WHERE upstream_id = ?", (upstream_id,))

        conn.executemany(
            """
            INSERT INTO model_routes(
                upstream_id, model, upstream_model, protocol, profile, duration_override, durations_json,
                resolutions_json, image_count, video_count, audio_count,
                supports_image, supports_video, supports_audio, enabled, forward_resolution,
                measure_reference_video
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    upstream_id,
                    route["model"],
                    route.get("upstream_model") or route["model"],
                    route["protocol"],
                    route.get("profile", "default"),
                    durations[0] if len(durations) == 1 else None,
                    json.dumps(durations),
                    json.dumps(route.get("resolutions", []), ensure_ascii=False),
                    counts["image_count"],
                    counts["video_count"],
                    counts["audio_count"],
                    int(counts["image_count"] > 0),
                    int(counts["video_count"] > 0),
                    int(counts["audio_count"] > 0),
                    int(route.get("enabled", True)),
                    int(route.get("forward_resolution", True)),
                    int(route.get("measure_reference_video", False)),
                )
                for route, durations, counts in prepared_routes
            ],
        )
    item = get_upstream(upstream_id)
    if item is None:
        raise RuntimeError("failed_to_save_upstream")
    return item


def delete_upstream(upstream_id: int) -> None:
    with connection() as conn:
        upstream = conn.execute("SELECT deleted_at FROM upstreams WHERE id = ?", (upstream_id,)).fetchone()
        if upstream is None or upstream["deleted_at"] is not None:
            raise KeyError("upstream_not_found")
        task_count = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM tasks WHERE upstream_id = ?)
                + (SELECT COUNT(*) FROM audit_requests WHERE upstream_id = ?)
            """,
            (upstream_id, upstream_id),
        ).fetchone()[0]
        if task_count:
            now = int(time.time())
            conn.execute(
                "UPDATE upstreams SET enabled = 0, deleted_at = ?, updated_at = ? WHERE id = ?",
                (now, now, upstream_id),
            )
            conn.execute("DELETE FROM model_routes WHERE upstream_id = ?", (upstream_id,))
            return
        cursor = conn.execute("DELETE FROM upstreams WHERE id = ?", (upstream_id,))
        if cursor.rowcount == 0:
            raise KeyError("upstream_not_found")


def select_upstream(model: str) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT u.*, r.protocol, r.profile, r.duration_override, r.upstream_model,
                   r.enabled, r.forward_resolution, r.image_count, r.video_count, r.audio_count,
                   r.durations_json, r.resolutions_json, r.measure_reference_video
            FROM upstreams u
            JOIN model_routes r ON r.upstream_id = u.id
            WHERE u.enabled = 1 AND u.deleted_at IS NULL AND r.enabled = 1 AND r.model = ?
            ORDER BY u.priority ASC, COALESCE(u.last_used_at, 0) ASC, u.id ASC
            LIMIT 1
            """,
            (model,),
        ).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE upstreams SET last_used_at = ? WHERE id = ?", (int(time.time()), row["id"]))
        item = dict(row)
        item["api_key"] = secret_box.decrypt(item.pop("api_key_encrypted"))
        item["durations"] = _decode_durations(item.pop("durations_json"), item["duration_override"])
        item["resolutions"] = _decode_resolutions(item.pop("resolutions_json"))
        item["measure_reference_video"] = bool(item["measure_reference_video"])
        return item


def start_audit_request(upstream_id: int, model: str, protocol: str, request_payload: dict[str, Any]) -> str:
    relay_request_id = _new_relay_request_id()
    now = int(time.time())
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO audit_requests(
                relay_request_id, upstream_id, model, protocol, status,
                request_payload_encrypted, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)
            """,
            (relay_request_id, upstream_id, model, protocol, _encrypt_json(request_payload), now, now),
        )
    return relay_request_id


def record_upstream_request_payload(relay_request_id: str, payload: dict[str, Any]) -> None:
    with connection() as conn:
        conn.execute(
            "UPDATE audit_requests SET upstream_request_payload_encrypted = ?, updated_at = ? WHERE relay_request_id = ?",
            (_encrypt_json(payload), int(time.time()), relay_request_id),
        )


def record_audit_event(
    relay_request_id: str,
    phase: str,
    http_status: int | None,
    upstream_body: str | None,
    sanitized_body: dict[str, Any] | None,
) -> None:
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO audit_events(
                relay_request_id, phase, http_status, upstream_body_encrypted,
                sanitized_body_encrypted, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                relay_request_id,
                phase,
                http_status,
                _encrypt_text(upstream_body),
                _encrypt_json(sanitized_body) if sanitized_body is not None else None,
                int(time.time()),
            ),
        )


def fail_audit_request(relay_request_id: str, error: str) -> None:
    with connection() as conn:
        conn.execute(
            """
            UPDATE audit_requests
            SET status = 'failed', error = ?, create_state = NULL, updated_at = ?,
                public_task_id = CASE WHEN upstream_task_id IS NULL THEN NULL ELSE public_task_id END
            WHERE relay_request_id = ?
            """,
            (error, int(time.time()), relay_request_id),
        )


def reject_audit_request(relay_request_id: str, error: str) -> None:
    """Mark a request the gateway refused before contacting the upstream.

    ``rejected`` stays separate from ``failed`` so 任务审计 can tell a local
    refusal (length, resolution, media budget, ...) from a task that actually
    reached the upstream and then failed. Nothing was sent or billed.
    """
    with connection() as conn:
        conn.execute(
            """
            UPDATE audit_requests
            SET status = 'rejected', error = ?, create_state = NULL, updated_at = ?,
                public_task_id = CASE WHEN upstream_task_id IS NULL THEN NULL ELSE public_task_id END
            WHERE relay_request_id = ?
            """,
            (error, int(time.time()), relay_request_id),
        )


# A create the upstream has not confirmed is tracked in ``create_state``:
# ``submitting`` while a POST is in flight, ``unknown`` once it ended without a
# definite answer. The caller then holds the relay request ID as a provisional
# task ID. ``create_started_at`` is refreshed on every attempt and doubles as a
# lease, so a POST orphaned by a restart is noticed and recovered.
def begin_create_submission(relay_request_id: str, create_url: str, idempotency_key: str | None) -> None:
    now = int(time.time())
    with connection() as conn:
        conn.execute(
            """
            UPDATE audit_requests
            SET create_url = ?, idempotency_key = ?, create_state = 'submitting',
                create_started_at = ?, create_attempts = 0, updated_at = ?
            WHERE relay_request_id = ?
            """,
            (create_url, idempotency_key, now, now, relay_request_id),
        )


def record_create_attempt(relay_request_id: str) -> None:
    with connection() as conn:
        conn.execute(
            """
            UPDATE audit_requests SET create_started_at = ?, create_attempts = create_attempts + 1
            WHERE relay_request_id = ? AND create_state = 'submitting'
            """,
            (int(time.time()), relay_request_id),
        )


def mark_create_unknown(relay_request_id: str, error: str) -> None:
    now = int(time.time())
    with connection() as conn:
        conn.execute(
            """
            UPDATE audit_requests
            SET create_state = 'unknown', error = ?, create_started_at = ?, updated_at = ?
            WHERE relay_request_id = ? AND create_state IS NOT NULL
            """,
            (error, now, now, relay_request_id),
        )


def fail_unconfirmed_create(relay_request_id: str, error: str) -> bool:
    """Fail an unconfirmed create that is not being submitted right now."""
    now = int(time.time())
    with connection() as conn:
        cursor = conn.execute(
            """
            UPDATE audit_requests
            SET status = 'failed', error = ?, create_state = NULL, public_task_id = NULL, updated_at = ?
            WHERE relay_request_id = ? AND create_state = 'unknown' AND upstream_task_id IS NULL
            """,
            (error, now, relay_request_id),
        )
    return cursor.rowcount > 0


def get_create_submission(relay_request_id: str) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT relay_request_id, upstream_id, upstream_task_id, model, protocol, status, error,
                   create_url, idempotency_key, create_state, create_started_at, create_attempts,
                   upstream_request_payload_encrypted, created_at
            FROM audit_requests WHERE relay_request_id = ?
            """,
            (relay_request_id,),
        ).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["upstream_request_payload"] = _decrypt_json(item.pop("upstream_request_payload_encrypted"))
    return item


def list_pending_create_ids(lease_expired_before: int, created_before: int, limit: int = 20) -> list[str]:
    """Unconfirmed creates that need action: an orphaned POST or an expired wait.

    Rows that only wait for an operator are left out, so a backlog of them
    can never crowd out the ones the sweep has to move.
    """
    with connection() as conn:
        rows = conn.execute(
            """
            SELECT relay_request_id FROM audit_requests
            WHERE status = 'queued' AND upstream_task_id IS NULL
              AND (
                (create_state = 'submitting' AND create_started_at <= ?)
                OR (create_state IS NOT NULL AND created_at <= ?)
              )
            ORDER BY created_at ASC LIMIT ?
            """,
            (lease_expired_before, created_before, max(1, min(limit, 50))),
        ).fetchall()
    return [str(row["relay_request_id"]) for row in rows]


def bind_upstream_task(relay_request_id: str, upstream_task_id: str) -> None:
    """Attach the upstream task an operator found for an unconfirmed create.

    Raises ``KeyError`` for an unknown request and ``ValueError`` when the
    request already has a task or the task belongs to another request.
    """
    with connection() as conn:
        row = conn.execute(
            """
            SELECT upstream_id, upstream_task_id, model, protocol, status, create_state,
                   request_payload_encrypted
            FROM audit_requests WHERE relay_request_id = ?
            """,
            (relay_request_id,),
        ).fetchone()
        if row is None:
            raise KeyError("task_not_found")
        if row["upstream_task_id"]:
            raise ValueError("task_already_bound")
        # A failed request has already been reported (and refunded) as
        # failed; reviving it would bill a job the caller no longer tracks.
        if row["create_state"] != "unknown" or row["status"] != "queued":
            raise ValueError("create_not_unconfirmed")
        owner = conn.execute("SELECT relay_request_id FROM tasks WHERE task_id = ?", (upstream_task_id,)).fetchone()
        if owner is not None and owner["relay_request_id"] != relay_request_id:
            raise ValueError("upstream_task_in_use")
        route = conn.execute(
            "SELECT measure_reference_video FROM model_routes WHERE upstream_id = ? AND model = ?",
            (row["upstream_id"], row["model"]),
        ).fetchone()
    reference_videos = None
    if route is not None and route["measure_reference_video"]:
        # The bound task is billed by reference-video length like any other
        # task on this route, so its videos are measured from the request.
        urls = list(dict.fromkeys(
            value.strip()
            for value in iter_media_references(_decrypt_json(row["request_payload_encrypted"]) or {}, "video")
            if value.strip()
        ))
        reference_videos = {"urls": urls} if urls else {"urls": [], "seconds": []}
    create_task(
        upstream_task_id, row["upstream_id"], relay_request_id, row["model"], row["protocol"], "queued",
        reference_videos,
    )


def create_task(
    task_id: str,
    upstream_id: int,
    relay_request_id: str,
    model: str,
    protocol: str,
    status: str,
    reference_videos: dict[str, Any] | None = None,
) -> None:
    now = int(time.time())
    reference_videos_encrypted = None if reference_videos is None else _encrypt_json(reference_videos)
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO tasks(
                task_id, upstream_id, relay_request_id, model, protocol, status,
                reference_videos_encrypted, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                upstream_id = excluded.upstream_id,
                relay_request_id = excluded.relay_request_id,
                model = excluded.model,
                protocol = excluded.protocol,
                status = excluded.status,
                reference_videos_encrypted = excluded.reference_videos_encrypted,
                updated_at = excluded.updated_at
            """,
            (task_id, upstream_id, relay_request_id, model, protocol, status, reference_videos_encrypted, now, now),
        )
        conn.execute(
            """
            UPDATE audit_requests
            SET upstream_task_id = ?, status = ?, create_state = NULL, error = NULL, updated_at = ?
            WHERE relay_request_id = ?
            """,
            (task_id, status, now, relay_request_id),
        )


def get_task(task_id: str) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT t.*, a.public_task_id, u.name AS upstream_name, u.base_url,
                   u.api_key_encrypted, u.passthrough_video_url
            FROM tasks t JOIN upstreams u ON u.id = t.upstream_id
            LEFT JOIN audit_requests a ON a.relay_request_id = t.relay_request_id
            WHERE t.task_id = ?
            """,
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["api_key"] = secret_box.decrypt(item.pop("api_key_encrypted"))
        encrypted_videos = item.pop("reference_videos_encrypted", None)
        item["reference_videos"] = _decrypt_json(encrypted_videos) if encrypted_videos else None
        return item


def set_reference_video_seconds(task_id: str, seconds: list[float | None]) -> None:
    """Record measured reference-video lengths; None marks an unmeasurable video."""
    with connection() as conn:
        row = conn.execute(
            "SELECT reference_videos_encrypted FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row is None or not row["reference_videos_encrypted"]:
            return
        videos = _decrypt_json(row["reference_videos_encrypted"])
        videos["seconds"] = seconds
        conn.execute(
            "UPDATE tasks SET reference_videos_encrypted = ? WHERE task_id = ?",
            (_encrypt_json(videos), task_id),
        )


def list_pending_task_ids(stale_before: int, limit: int = 20) -> list[str]:
    with connection() as conn:
        rows = conn.execute(
            """
            SELECT task_id FROM tasks
            WHERE status IN ('queued', 'processing') AND updated_at <= ?
            ORDER BY updated_at ASC LIMIT ?
            """,
            (stale_before, max(1, min(limit, 50))),
        ).fetchall()
    return [str(row["task_id"]) for row in rows]


def touch_task(task_id: str) -> None:
    now = int(time.time())
    with connection() as conn:
        conn.execute("UPDATE tasks SET updated_at = ? WHERE task_id = ?", (now, task_id))
        conn.execute(
            """
            UPDATE audit_requests SET updated_at = ?
            WHERE relay_request_id = (SELECT relay_request_id FROM tasks WHERE task_id = ?)
            """,
            (now, task_id),
        )


def update_task(task_id: str, status: str, source_video_url: str | None, error: str | None) -> None:
    with connection() as conn:
        conn.execute(
            """
            UPDATE tasks SET status = ?, source_video_url = COALESCE(?, source_video_url),
                error = ?, updated_at = ? WHERE task_id = ?
            """,
            (status, source_video_url, error, int(time.time()), task_id),
        )
        task = conn.execute("SELECT relay_request_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if task is not None and task["relay_request_id"]:
            conn.execute(
                """
                UPDATE audit_requests
                SET status = ?, source_video_url_encrypted = COALESCE(?, source_video_url_encrypted),
                    error = ?, updated_at = ?
                WHERE relay_request_id = ?
                """,
                (
                    status,
                    _encrypt_text(source_video_url),
                    error,
                    int(time.time()),
                    task["relay_request_id"],
                ),
            )


class Page(NamedTuple):
    """A clamped slice of a paginated log view.

    The page number is clamped to the available range so a stale browser tab
    that asks for page 9 of 2 pages gets the last page instead of an empty
    table, and `offset` is what the SQL query actually needs.
    """

    page: int
    page_size: int
    pages: int
    total: int
    offset: int

    def as_dict(self) -> dict[str, int]:
        return {
            "page": self.page,
            "page_size": self.page_size,
            "pages": self.pages,
            "total": self.total,
        }


def paginate(total: int, page: int, page_size: int) -> Page:
    size = max(1, min(int(page_size or DEFAULT_LOG_PAGE_SIZE), MAX_LOG_PAGE_SIZE))
    pages = max(1, -(-max(0, int(total)) // size))
    number = max(1, min(int(page or 1), pages))
    return Page(number, size, pages, max(0, int(total)), (number - 1) * size)


def _audit_request_filter(query: str, status: str) -> tuple[str, list[Any]]:
    """Build the WHERE clause shared by the count and the page query."""
    clauses = []
    params: list[Any] = []
    if query:
        pattern = f"%{query}%"
        clauses.append(
            "(a.relay_request_id LIKE ? OR a.upstream_task_id LIKE ? OR a.public_task_id LIKE ? OR a.model LIKE ?)"
        )
        params.extend([pattern, pattern, pattern, pattern])
    if status:
        clauses.append("a.status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params


def count_audit_requests(query: str = "", status: str = "") -> int:
    where, params = _audit_request_filter(query, status)
    with connection() as conn:
        return conn.execute(
            f"SELECT COUNT(*) FROM audit_requests a {where}", params
        ).fetchone()[0]


def list_audit_requests(
    query: str = "", status: str = "", limit: int = DEFAULT_LOG_PAGE_SIZE, offset: int = 0
) -> list[dict[str, Any]]:
    where, params = _audit_request_filter(query, status)
    params.extend([max(1, min(limit, MAX_LOG_PAGE_SIZE)), max(0, offset)])
    with connection() as conn:
        rows = conn.execute(
            f"""
            SELECT a.relay_request_id, a.upstream_task_id, a.public_task_id, a.model, a.protocol,
                   a.status, a.error, a.create_state, a.created_at, a.updated_at, u.name AS upstream_name
            FROM audit_requests a JOIN upstreams u ON u.id = a.upstream_id
            {where}
            ORDER BY a.created_at DESC, a.relay_request_id DESC LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def audit_task_page(
    query: str = "",
    status: str = "",
    page: int = 1,
    page_size: int = DEFAULT_LOG_PAGE_SIZE,
) -> dict[str, Any]:
    page_info = paginate(count_audit_requests(query, status), page, page_size)
    return {
        "tasks": list_audit_requests(query, status, page_info.page_size, page_info.offset),
        "pagination": page_info.as_dict(),
    }


def _caller_video_url(result: dict[str, Any]) -> str | None:
    """The video link the caller received for a completed task.

    A pass-through upstream hands back its own official link, so the audit view
    must show that link rather than a sanitized one it never returned.
    """
    if result["status"] != "completed":
        return None
    if result.get("passthrough_video_url") and result.get("source_video_url"):
        return result["source_video_url"]
    if result.get("public_task_id"):
        return public_video_url(result["public_task_id"])
    return None


def get_audit_request(relay_request_id: str) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT a.*, u.name AS upstream_name, u.base_url, u.passthrough_video_url
            FROM audit_requests a JOIN upstreams u ON u.id = a.upstream_id
            WHERE a.relay_request_id = ?
            """,
            (relay_request_id,),
        ).fetchone()
        if row is None:
            return None
        events = conn.execute(
            """
            SELECT id, phase, http_status, upstream_body_encrypted,
                   sanitized_body_encrypted, created_at
            FROM audit_events WHERE relay_request_id = ? ORDER BY id DESC
            """,
            (relay_request_id,),
        ).fetchall()

    result = dict(row)
    result["request_payload"] = _decrypt_json(result.pop("request_payload_encrypted"))
    result["upstream_request_payload"] = _decrypt_json(result.pop("upstream_request_payload_encrypted"))
    result["source_video_url"] = _decrypt_text(result.pop("source_video_url_encrypted"))
    result["sanitized_video_url"] = _caller_video_url(result)
    result["events"] = []
    for event_row in events:
        event = dict(event_row)
        event["upstream_body"] = _decrypt_text(event.pop("upstream_body_encrypted"))
        event["sanitized_body"] = _decrypt_json(event.pop("sanitized_body_encrypted"))
        if (
            result["sanitized_video_url"]
            and isinstance(event["sanitized_body"], dict)
            and event["sanitized_body"].get("status") == "completed"
        ):
            event["sanitized_body"].update(
                {
                    "url": result["sanitized_video_url"],
                    "video_url": result["sanitized_video_url"],
                    "result_url": result["sanitized_video_url"],
                    "download_url": result["sanitized_video_url"],
                }
            )
        result["events"].append(event)
    return result


def set_public_task_id(relay_request_id: str, public_task_id: str) -> bool:
    normalized_public_task_id = public_task_id or None
    now = int(time.time())
    with connection() as conn:
        existing = conn.execute(
            "SELECT public_task_id FROM audit_requests WHERE relay_request_id = ?",
            (relay_request_id,),
        ).fetchone()
        if existing is None:
            return False
        if normalized_public_task_id:
            conflict = conn.execute(
                """
                SELECT relay_request_id FROM audit_requests
                WHERE public_task_id = ? AND relay_request_id != ?
                """,
                (normalized_public_task_id, relay_request_id),
            ).fetchone()
            if conflict is not None:
                raise ValueError("public_task_id_in_use")
        cursor = conn.execute(
            """
            UPDATE audit_requests
            SET public_task_id = ?, public_download_count = 0,
                public_download_expires_at = ?, updated_at = ?
            WHERE relay_request_id = ?
            """,
            (
                normalized_public_task_id,
                now + PUBLIC_VIDEO_LINK_TTL_SECONDS if normalized_public_task_id else None,
                now,
                relay_request_id,
            ),
        )
    return cursor.rowcount > 0


def get_public_link_base_url() -> str:
    with connection() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'public_link_base_url'",
        ).fetchone()
    if row is None or row["value"] not in PUBLIC_LINK_BASE_URLS:
        return DEFAULT_PUBLIC_LINK_BASE_URL
    return row["value"]


def public_video_url(task_id: str) -> str:
    return f"{get_public_link_base_url()}/public/videos/{task_id}/content"


def get_public_video_download_limit() -> int:
    with connection() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'public_video_download_limit'",
        ).fetchone()
    if row is None:
        return PUBLIC_VIDEO_DOWNLOAD_LIMIT
    try:
        value = int(row["value"])
    except (TypeError, ValueError):
        return PUBLIC_VIDEO_DOWNLOAD_LIMIT
    if not PUBLIC_VIDEO_DOWNLOAD_LIMIT_MIN <= value <= PUBLIC_VIDEO_DOWNLOAD_LIMIT_MAX:
        return PUBLIC_VIDEO_DOWNLOAD_LIMIT
    return value


def set_public_video_download_limit(value: int) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not PUBLIC_VIDEO_DOWNLOAD_LIMIT_MIN <= value <= PUBLIC_VIDEO_DOWNLOAD_LIMIT_MAX
    ):
        raise ValueError("public_video_download_limit_out_of_range")
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO app_settings(key, value, updated_at) VALUES('public_video_download_limit', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (str(value), int(time.time())),
        )
    return value


def purge_history(retention_seconds: int, now: int | None = None) -> dict[str, int]:
    """Drop video task and audit history older than the retention window.

    These three tables grow with every relayed task and are never trimmed
    otherwise. Only settled work is removed: a task that is still queued or
    processing is kept so an in-flight poll can resolve, and a request whose
    public video link is still alive is kept until that link expires.
    """
    current = int(time.time()) if now is None else now
    cutoff = current - retention_seconds
    with connection() as conn:
        requests = conn.execute(
            """
            DELETE FROM audit_requests
            WHERE created_at < ?
              AND (public_download_expires_at IS NULL OR public_download_expires_at <= ?)
            """,
            (cutoff, current),
        ).rowcount
        # audit_events cascade from audit_requests; the sweep only catches rows
        # orphaned before that relationship existed.
        events = conn.execute(
            "DELETE FROM audit_events WHERE relay_request_id NOT IN "
            "(SELECT relay_request_id FROM audit_requests)"
        ).rowcount
        tasks = conn.execute(
            "DELETE FROM tasks WHERE created_at < ? AND status NOT IN ('queued', 'processing')",
            (cutoff,),
        ).rowcount
    return {
        "audit_events": max(0, events or 0),
        "audit_requests": max(0, requests or 0),
        "tasks": max(0, tasks or 0),
    }


def get_task_by_public_task_id(public_task_id: str) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT t.task_id
            FROM tasks t
            JOIN audit_requests a ON a.relay_request_id = t.relay_request_id
            WHERE a.public_task_id = ?
              AND a.status = 'completed'
              AND t.status = 'completed'
            LIMIT 1
            """,
            (public_task_id,),
        ).fetchone()
    if row is None:
        return None
    return get_task(row["task_id"])


def reserve_public_video_download(public_task_id: str, now: int | None = None) -> str:
    current_time = int(time.time()) if now is None else now
    with connection() as conn:
        setting = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'public_video_download_limit'",
        ).fetchone()
        try:
            download_limit = int(setting["value"]) if setting is not None else PUBLIC_VIDEO_DOWNLOAD_LIMIT
        except (TypeError, ValueError):
            download_limit = PUBLIC_VIDEO_DOWNLOAD_LIMIT
        if not PUBLIC_VIDEO_DOWNLOAD_LIMIT_MIN <= download_limit <= PUBLIC_VIDEO_DOWNLOAD_LIMIT_MAX:
            download_limit = PUBLIC_VIDEO_DOWNLOAD_LIMIT
        cursor = conn.execute(
            """
            UPDATE audit_requests
            SET public_download_count = public_download_count + 1
            WHERE public_task_id = ?
              AND status = 'completed'
              AND public_download_expires_at > ?
              AND public_download_count < ?
            """,
            (public_task_id, current_time, download_limit),
        )
        if cursor.rowcount > 0:
            return "reserved"
        row = conn.execute(
            """
            SELECT status, public_download_expires_at, public_download_count
            FROM audit_requests WHERE public_task_id = ?
            """,
            (public_task_id,),
        ).fetchone()
    if row is None:
        return "not_found"
    if row["status"] != "completed":
        return "not_completed"
    if row["public_download_expires_at"] is None or row["public_download_expires_at"] <= current_time:
        return "expired"
    if row["public_download_count"] >= download_limit:
        return "limit_reached"
    return "unavailable"


def release_public_video_download(public_task_id: str) -> None:
    with connection() as conn:
        conn.execute(
            """
            UPDATE audit_requests
            SET public_download_count = public_download_count - 1
            WHERE public_task_id = ? AND public_download_count > 0
            """,
            (public_task_id,),
        )


def set_public_link_base_url(value: str) -> str:
    if value not in PUBLIC_LINK_BASE_URLS:
        raise ValueError("Unsupported public link base URL")
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO app_settings(key, value, updated_at) VALUES('public_link_base_url', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (value, int(time.time())),
        )
    return value


def get_task_by_relay_request_id(relay_request_id: str) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute("SELECT task_id FROM tasks WHERE relay_request_id = ?", (relay_request_id,)).fetchone()
    if row is None:
        return None
    return get_task(row["task_id"])


def dashboard_data() -> dict[str, Any]:
    with connection() as conn:
        upstreams = conn.execute("SELECT COUNT(*) FROM upstreams WHERE deleted_at IS NULL").fetchone()[0]
        enabled = conn.execute("SELECT COUNT(*) FROM upstreams WHERE deleted_at IS NULL AND enabled = 1").fetchone()[0]
        models = conn.execute(
            """
            SELECT COUNT(DISTINCT r.model)
            FROM model_routes r JOIN upstreams u ON u.id = r.upstream_id
            WHERE u.deleted_at IS NULL AND r.enabled = 1
            """
        ).fetchone()[0]
        tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    return {
        "stats": {"upstreams": upstreams, "enabled": enabled, "models": models, "tasks": tasks},
        "upstreams": list_upstreams(),
        **audit_task_page(),
    }


def list_models() -> list[str]:
    with connection() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT r.model FROM model_routes r
            JOIN upstreams u ON u.id = r.upstream_id
            WHERE u.enabled = 1 AND u.deleted_at IS NULL AND r.enabled = 1 ORDER BY r.model
            """
        ).fetchall()
    return [row["model"] for row in rows]


def list_model_capabilities() -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """
            SELECT r.model, r.profile, r.duration_override, r.durations_json,
                   r.resolutions_json, r.image_count, r.video_count, r.audio_count, r.enabled
            FROM model_routes r
            JOIN upstreams u ON u.id = r.upstream_id
            WHERE u.enabled = 1 AND u.deleted_at IS NULL AND r.enabled = 1
            ORDER BY r.model, u.priority, u.id
            """
        ).fetchall()
    result = []
    seen = set()
    for row in rows:
        if row["model"] in seen:
            continue
        seen.add(row["model"])
        # 没配置的数量沿用请求格式的默认值，与代理执行的上限同源。
        counts = effective_media_counts(row)
        result.append({
            "id": row["model"],
            "capabilities": capabilities_for(
                row["profile"],
                _decode_durations(row["durations_json"], row["duration_override"]),
                counts["image"],
                counts["video"],
                counts["audio"],
                _decode_resolutions(row["resolutions_json"]),
            ),
        })
    return result
