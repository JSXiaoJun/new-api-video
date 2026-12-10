"""Adapter for the MAI Token Seedance asynchronous video API.

MAI Token is a ``content[]`` multimodal upstream: every request carries the
prompt twice (top-level ``prompt`` plus the leading ``content`` text item) and
reference media as ``image_url`` / ``audio_url`` / ``video_url`` elements.
That shape is incompatible with the flat ``videos`` request body, so this
adapter stays isolated from the other channels and never forwards undeclared
client fields.

Documented contract (https://api.mai-token.com):

* create ``POST /v1/videos``
* poll ``GET /v1/videos/{task_id}``
* download ``GET /v1/videos/{task_id}/content``
* ``seconds`` is a string from ``"4"`` to ``"15"``
* the upstream expects an explicit ``resolution`` (``480p`` / ``720p`` /
  ``1080p``); the model name alone is not enough, so it is always sent
* at most 9 images, 3 audios, and 3 videos; first/last frames share the
  image budget

The newer ``sdj分组`` and ``happywan官方`` groups are served by the same host and
endpoints but publish a different contract: the output tier is a request field
instead of part of the model name, clips run to 15/30/45 seconds, and
``happywan`` adds 50 images / 10 videos / 10 audios plus the edit and extend
tasks. Both groups are described in :data:`MODERN_MODELS` and built by
:func:`_modern_create_payload`; the older suffix models keep the previous path
so their request bodies do not change.
"""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import quote, urlsplit


PROTOCOL = "mai-token"
PROFILE = "mai-token"
CREATE_PATH = "/v1/videos"

MAX_IMAGES = 9
MAX_AUDIOS = 3
MAX_VIDEOS = 3
MIN_SECONDS = 4
MAX_SECONDS = 15

RATIOS = ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]
DURATIONS = list(range(MIN_SECONDS, MAX_SECONDS + 1))

KNOWN_MODELS = (
    "sd-2.0-1080p",
    "sd-2.0-720p",
    "sd-2.0-480p",
    "sd-fast-720p",
    "sd-fast-480p",
    "sd-mini-720p",
    "sd-mini-480p",
    # Newer groups, whose output tier is a request field rather than the name.
    "sdj-2.5",
    "sdj-2.5-flash",
    "sdj-2.0",
    "sdj-2.0-fast",
    "sdj-2.0-mini",
    "happywan",
    "happywan-prime",
)

# The catalog documented by MAI Token. Only used to recognise the channel and
# as the emergency fallback when the upstream model list cannot be read; new
# models are discovered from ``GET /v1/models`` instead of this table.
_MODEL_RESOLUTIONS = {
    "sd-2.0-1080p": "1080p",
    "sd-2.0-720p": "720p",
    "sd-2.0-480p": "480p",
    "sd-fast-720p": "720p",
    "sd-fast-480p": "480p",
    "sd-mini-720p": "720p",
    "sd-mini-480p": "480p",
}

# The upstream names every tier with a trailing resolution suffix and derives
# the output size from the model name alone, so an unrecognised name can still
# be routed by its suffix.
_RESOLUTION_SUFFIXES = (
    ("-1080p", "1080p"),
    ("-720p", "720p"),
    ("-480p", "480p"),
)
_RESOLUTION_SUFFIXES_VALUES = tuple(resolution for _, resolution in _RESOLUTION_SUFFIXES)
_RESOLUTION_LABEL = '、'.join(_RESOLUTION_SUFFIXES_VALUES)

_PROFILE_BY_RESOLUTION = {
    "1080p": "mai-token-1080p",
    "720p": "mai-token-720p",
    "480p": "mai-token-480p",
}

# ``sdj分组`` / ``happywan官方``: one public name covers every tier, so the
# output resolution travels in the request body (``480p`` / ``720p`` / ``1080p``,
# plus ``4k`` for SDJ) instead of being encoded in the model name. Their
# documented durations, ratios, media budgets and edit/extend support differ per
# model, so each is listed below rather than guessed from the name.
SDJ = "sdj"
HAPPYWAN = "happywan"

SDJ_RESOLUTIONS = ("480p", "720p", "1080p", "4k")
SDJ_LITE_RESOLUTIONS = ("480p", "720p")
HAPPYWAN_RESOLUTIONS = ("480p", "720p", "1080p")
# HappyWan documents ``adaptive`` on top of the six fixed ratios, and only with
# a reference video; SDJ accepts the fixed ratios alone and rejects ``adaptive``.
HAPPYWAN_RATIOS = (*RATIOS, "adaptive")

# Media budgets per family: (images, videos, audios).
MODERN_MEDIA_LIMITS = {
    SDJ: (9, 3, 3),
    HAPPYWAN: (50, 10, 10),
}
HAPPYWAN_PROMPT_LIMIT = 20000

_TASK_TYPES = ("auto", "reference", "edit", "extend")


def _modern_spec(
    family: str,
    profile: str,
    durations: range,
    resolutions: tuple[str, ...],
    task_types: tuple[str, ...] = (),
    draft: bool = False,
    min_reference_seconds: int | None = None,
) -> dict[str, Any]:
    return {
        "family": family,
        "profile": profile,
        "durations": list(durations),
        "resolutions": list(resolutions),
        "task_types": task_types,
        "draft": draft,
        "min_reference_seconds": min_reference_seconds,
    }


# ``sdj-2.0`` documents that ``omni_reference_task_type`` must not be sent at all
# (the upstream answers HTTP 400), ``sdj-2.5-flash`` only edits, and ``sdj-2.5``
# does every task; the table keeps those differences instead of one shared guess.
MODERN_MODELS: dict[str, dict[str, Any]] = {
    "sdj-2.5": _modern_spec(
        SDJ, "mai-token-sdj-2.5", range(4, 31), SDJ_RESOLUTIONS, _TASK_TYPES, draft=True
    ),
    "sdj-2.5-flash": _modern_spec(
        SDJ, "mai-token-sdj-2.5-flash", range(4, 31), SDJ_LITE_RESOLUTIONS, ("auto", "edit")
    ),
    "sdj-2.0": _modern_spec(SDJ, "mai-token-sdj-2.0", range(4, 16), SDJ_RESOLUTIONS),
    "sdj-2.0-fast": _modern_spec(SDJ, "mai-token-sdj-2.0-lite", range(4, 16), SDJ_LITE_RESOLUTIONS),
    "sdj-2.0-mini": _modern_spec(
        SDJ, "mai-token-sdj-2.0-lite", range(4, 16), SDJ_LITE_RESOLUTIONS, min_reference_seconds=5
    ),
    "happywan": _modern_spec(
        HAPPYWAN, "mai-token-happywan", range(4, 46), HAPPYWAN_RESOLUTIONS, _TASK_TYPES
    ),
    "happywan-prime": _modern_spec(
        HAPPYWAN, "mai-token-happywan", range(4, 46), HAPPYWAN_RESOLUTIONS, _TASK_TYPES
    ),
}

_IMAGE_KEYS = ("image_urls", "images")
_SINGLE_IMAGE_KEYS = ("image_url",)
_REFERENCE_IMAGE_KEYS = ("reference_image_urls", "reference_images")
_AUDIO_KEYS = ("audio_urls", "audios")
_SINGLE_AUDIO_KEYS = ("audio_url",)
_VIDEO_KEYS = ("reference_video_urls", "reference_videos", "video_urls")
_SINGLE_VIDEO_KEYS = ("reference_video", "video_url")

# The newer groups document every spelling callers already use (see the
# "顶层快捷兼容字段" tables), so they are read here instead of being dropped.
# ``image`` is a *first-frame* alias for these models, not a reference image.
_MODERN_IMAGE_KEYS = (
    "reference_images", "referenceImages", "reference_image_urls",
    "image_urls", "imageUrls", "images",
)
_MODERN_SINGLE_IMAGE_KEYS = ("image_url", "imageUrl")
_MODERN_AUDIO_KEYS = (
    "reference_audios", "referenceAudios", "reference_audio_urls",
    "audio_urls", "audioUrls", "audios",
)
_MODERN_SINGLE_AUDIO_KEYS = ("audio_url", "audioUrl")
_MODERN_VIDEO_KEYS = (
    "reference_videos", "referenceVideos", "reference_video_urls",
    "video_urls", "videoUrls", "videos",
)
_MODERN_SINGLE_VIDEO_KEYS = ("reference_video", "video_url", "videoUrl")
_MODERN_FIRST_FRAME_KEYS = (
    "first_image", "first_frame_url", "first_frame_image", "first_frame", "start_frame", "image",
)
_MODERN_LAST_FRAME_KEYS = (
    "last_image", "last_frame_url", "last_frame_image", "last_frame", "end_frame",
)


class MaiTokenRequestError(Exception):
    """请求超出了 MAI Token 文档写明的范围，不能靠改写请求来迁就。"""


def _model_prefix(model: Any) -> str:
    """User-facing subject for request errors.

    ``model`` must be the public name the caller used, not the mapped
    upstream model: the message has to match the caller's own model list and
    must not reveal the routing table. ``<model> 模型`` mirrors the
    route-level duration error so both layers read the same way.
    """
    name = str(model or "").strip()
    return f"{name} 模型" if name else "当前模型"


def _check_limits(
    images: int,
    audios: int,
    videos: int,
    model_prefix: str,
    limits: tuple[int, int, int] | None = None,
) -> None:
    """超出文档上限就拒绝，而不是截断。

    截断等于把调用方的素材悄悄扔掉：用户传了 12 张参考图、付了整单的钱，却只
    有 9 张进了上游。路由配置的上限（``/v1/model-capabilities`` 公布的
    ``maxImages``）在代理层已经拦过一次，这里是渠道自身的硬上限兜底——运营把
    数量填大时也不会让素材无声消失。

    ``limits`` 按 ``(图片, 音频, 视频)`` 给出模型族自己的上限；省略时用旧版
    Seedance 模型的 9/3/3。
    """
    image_limit, audio_limit, video_limit = limits or (MAX_IMAGES, MAX_AUDIOS, MAX_VIDEOS)
    for count, limit, label, unit in (
        (images, image_limit, '图片', '张'),
        (audios, audio_limit, '音频', '段'),
        (videos, video_limit, '视频', '段'),
    ):
        if count > limit:
            raise MaiTokenRequestError(
                f'{model_prefix}每个任务最多 {limit} {unit}{label}，本次请求 {count} {unit}'
            )


def _capabilities(resolution: str) -> dict[str, Any]:
    return {
        "ratios": list(RATIOS),
        "durations": list(DURATIONS),
        "resolutions": [resolution],
        "maxImages": MAX_IMAGES,
        "referenceVideo": True,
        "maxVideos": MAX_VIDEOS,
        "maxAudios": MAX_AUDIOS,
        "maxReferences": MAX_IMAGES + MAX_AUDIOS + MAX_VIDEOS,
    }


def _modern_capabilities(
    family: str,
    durations: list[int],
    resolutions: tuple[str, ...],
    ratios: tuple[str, ...],
) -> dict[str, Any]:
    images, videos, audios = MODERN_MEDIA_LIMITS[family]
    return {
        "ratios": list(ratios),
        "durations": list(durations),
        "resolutions": list(resolutions),
        "maxImages": images,
        "referenceVideo": True,
        "maxVideos": videos,
        "maxAudios": audios,
        "maxReferences": images + videos + audios,
        "minReferenceVideoDuration": 2,
        "maxReferenceVideoDuration": 45,
    }


PROFILE_DEFINITIONS: dict[str, dict[str, Any]] = {
    "mai-token-1080p": {
        "label": "MAI Token · Seedance 1080p",
        "request_format": PROFILE,
        "capabilities": _capabilities("1080p"),
    },
    "mai-token-720p": {
        "label": "MAI Token · Seedance 720p",
        "request_format": PROFILE,
        "capabilities": _capabilities("720p"),
    },
    "mai-token-480p": {
        "label": "MAI Token · Seedance 480p",
        "request_format": PROFILE,
        "capabilities": _capabilities("480p"),
    },
    "mai-token-sdj-2.0": {
        "label": "MAI Token · SDJ 2.0",
        "request_format": PROFILE,
        "capabilities": _modern_capabilities(
            SDJ, list(range(4, 16)), SDJ_RESOLUTIONS, tuple(RATIOS)
        ),
    },
    "mai-token-sdj-2.0-lite": {
        "label": "MAI Token · SDJ 2.0 Fast / Mini",
        "request_format": PROFILE,
        "capabilities": _modern_capabilities(
            SDJ, list(range(4, 16)), SDJ_LITE_RESOLUTIONS, tuple(RATIOS)
        ),
    },
    "mai-token-sdj-2.5": {
        "label": "MAI Token · SDJ 2.5",
        "request_format": PROFILE,
        "capabilities": _modern_capabilities(
            SDJ, list(range(4, 31)), SDJ_RESOLUTIONS, tuple(RATIOS)
        ),
    },
    "mai-token-sdj-2.5-flash": {
        "label": "MAI Token · SDJ 2.5 Flash",
        "request_format": PROFILE,
        "capabilities": _modern_capabilities(
            SDJ, list(range(4, 31)), SDJ_LITE_RESOLUTIONS, tuple(RATIOS)
        ),
    },
    "mai-token-happywan": {
        "label": "MAI Token · HappyWan (happywan / happywan-prime)",
        "request_format": PROFILE,
        "capabilities": _modern_capabilities(
            HAPPYWAN, list(range(4, 46)), HAPPYWAN_RESOLUTIONS, HAPPYWAN_RATIOS
        ),
    },
}


def is_mai_token_base_url(base_url: str) -> bool:
    """Return whether the known MAI Token endpoint is configured."""
    try:
        hostname = (urlsplit(base_url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return hostname == "api.mai-token.com"


def suggest_route(model: str) -> dict[str, Any] | None:
    spec = MODERN_MODELS.get(str(model or "").strip().lower())
    if spec is not None:
        images, videos, audios = MODERN_MEDIA_LIMITS[spec["family"]]
        return {
            "profile": spec["profile"],
            "durations": list(spec["durations"]),
            "resolutions": list(spec["resolutions"]),
            "image_count": images,
            "video_count": videos,
            "audio_count": audios,
            "supports_image": True,
            "supports_video": True,
            "supports_audio": True,
        }
    resolution = resolve_resolution(model)
    if resolution is None:
        return None
    return {
        "profile": _PROFILE_BY_RESOLUTION[resolution],
        "durations": list(DURATIONS),
        "resolutions": [resolution],
        "image_count": MAX_IMAGES,
        "supports_image": True,
        "supports_video": True,
        "supports_audio": True,
    }


def family_for_model(model: str) -> str | None:
    """Return the documented family of a newer MAI Token model, if any."""
    spec = MODERN_MODELS.get(str(model or "").strip().lower())
    return spec["family"] if spec is not None else None


def resolve_resolution(model: str) -> str | None:
    """Map a model name to its output tier, or ``None`` for a foreign name.

    Known names resolve through the documented table. Anything else must still
    resolve by suffix: the upstream derives the output size from the model name,
    so a newly published tier such as ``sd-3.0-720p`` has to keep routing to
    ``mai-token-720p`` without a code change. ``None`` means the name is not an
    MAI Token video model at all.
    """
    normalized = model.strip().lower()
    if not normalized:
        return None
    known = _MODEL_RESOLUTIONS.get(normalized)
    if known is not None:
        return known
    for suffix, resolution in _RESOLUTION_SUFFIXES:
        if normalized.endswith(suffix):
            return resolution
    return None


def is_known_model(model: str) -> bool:
    """Return whether the name is one this channel documents.

    Protocol detection must stay strict and use this rather than
    ``suggest_route``: the suffix rule is deliberately loose, so feeding it to
    detection would let another channel's model -- ``v1-seedance-2.0-720p``
    also ends in ``-720p`` -- be mistaken for a MAI Token one. The newer groups
    are recognised by their exact published names, never by shape.
    """
    normalized = model.strip().lower()
    return normalized in MODERN_MODELS or normalized in _MODEL_RESOLUTIONS


def transform_create_payload(
    payload: dict[str, Any],
    public_model: str | None = None,
    durations: list[int] | None = None,
) -> dict[str, Any]:
    """Build the documented ``content[]`` request body.

    ``public_model`` is the name the caller used, when it differs from the
    routed upstream model. It is only used in error messages, never in the
    request body. ``durations`` is the route's published length list; when
    given, it overrides the documented 4–15 default so a route that really
    serves longer clips is not refused by a second, stale copy of the rule.

    Only declared MAI Token fields are emitted. ``resolution`` is always sent:
    the upstream requires an explicit tier and does not reliably infer it from
    the model name, so dropping it made every request fall back to the upstream
    default (a 1080p route silently produced 720p). The route-level check in
    ``proxy.create_video`` has already rejected a tier the model does not
    publish; here the value is normalized to the documented spelling and, when
    the caller omitted it, derived from the model suffix.
    """
    spec = MODERN_MODELS.get(str(payload.get("model") or "").strip().lower())
    if spec is not None:
        return _modern_create_payload(payload, spec, public_model, durations)
    prompt = str(payload.get("prompt") or "").strip()
    content: list[dict[str, Any]] = []
    if prompt:
        content.append({"type": "text", "text": prompt})

    frames = [
        (role, url)
        for role, url in (
            (
                "first_frame",
                _first_url(
                    payload, "first_image", "first_frame_url", "first_frame_image", "first_frame"
                ),
            ),
            (
                "last_frame",
                _first_url(
                    payload, "last_image", "last_frame_url", "last_frame_image", "last_frame"
                ),
            ),
        )
        if url
    ]
    images = _media_urls(payload, _IMAGE_KEYS, _SINGLE_IMAGE_KEYS)
    references = _media_urls(payload, _REFERENCE_IMAGE_KEYS, ())
    audios = _media_urls(payload, _AUDIO_KEYS, _SINGLE_AUDIO_KEYS)
    videos = _media_urls(payload, _VIDEO_KEYS, _SINGLE_VIDEO_KEYS)
    # The documented budget covers first_frame and last_frame too, so the frame
    # URLs are counted before the media is trimmed or rejected.
    ordered_images = _dedupe([url for _, url in frames] + images + references)
    model_prefix = _model_prefix(public_model or payload.get("model"))
    _check_limits(len(ordered_images), len(audios), len(videos), model_prefix)

    role_by_url = {url: role for role, url in frames}
    for url in ordered_images:
        content.append(_image_item(role_by_url.get(url, "reference_image"), url))

    for url in audios:
        content.append({"type": "audio_url", "role": "reference_audio", "audio_url": {"url": url}})

    for url in videos:
        content.append({"type": "video_url", "role": "reference_video", "video_url": {"url": url}})

    result: dict[str, Any] = {
        "model": payload.get("model"),
        "prompt": payload.get("prompt"),
        "content": content,
    }
    seconds = _seconds(payload, model_prefix, durations)
    if seconds:
        result["seconds"] = seconds
    resolution = _resolution(payload)
    if resolution:
        if resolution not in _RESOLUTION_SUFFIXES_VALUES:
            raise MaiTokenRequestError(
                f'{model_prefix}只支持分辨率 {_RESOLUTION_LABEL}，收到 {resolution}'
            )
        result["resolution"] = resolution
    ratio = _ratio(payload)
    if ratio:
        if ratio not in RATIOS:
            raise MaiTokenRequestError(f'{model_prefix}只支持画面比例 {"、".join(RATIOS)}，收到 {ratio}')
        result["ratio"] = ratio
    if payload.get("generate_audio") is not None:
        result["generate_audio"] = payload["generate_audio"]
    elif payload.get("generateAudio") is not None:
        result["generate_audio"] = payload["generateAudio"]
    if payload.get("seed") is not None:
        result["seed"] = payload["seed"]
    return result


def _modern_create_payload(
    payload: dict[str, Any],
    spec: dict[str, Any],
    public_model: str | None,
    durations: list[int] | None,
) -> dict[str, Any]:
    """Build the documented ``content[]`` body for the newer MAI Token groups.

    These models take the output tier as a request field and publish their own
    duration/ratio/media limits, so every rule the two documents state is
    enforced here; a request that breaks one is refused instead of being
    trimmed into a different task than the caller paid for.
    """
    family = spec["family"]
    model_prefix = _model_prefix(public_model or payload.get("model"))
    image_limit, video_limit, audio_limit = MODERN_MEDIA_LIMITS[family]

    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise MaiTokenRequestError(f"{model_prefix}必须提供 prompt")
    if family == HAPPYWAN and len(prompt) > HAPPYWAN_PROMPT_LIMIT:
        raise MaiTokenRequestError(
            f"{model_prefix}的提示词最多 {HAPPYWAN_PROMPT_LIMIT} 字符，本次 {len(prompt)} 字符"
        )

    first_frame = _first_url(payload, *_MODERN_FIRST_FRAME_KEYS)
    last_frame = _first_url(payload, *_MODERN_LAST_FRAME_KEYS)
    if last_frame and not first_frame:
        raise MaiTokenRequestError(f"{model_prefix}的尾帧（last_frame）必须同时提供首帧（first_frame）")
    frames = [(role, url) for role, url in (("first_frame", first_frame), ("last_frame", last_frame)) if url]

    images = _media_urls(payload, _MODERN_IMAGE_KEYS, _MODERN_SINGLE_IMAGE_KEYS)
    references = _media_urls(payload, _REFERENCE_IMAGE_KEYS, ())
    audios = _media_urls(payload, _MODERN_AUDIO_KEYS, _MODERN_SINGLE_AUDIO_KEYS)
    videos = _media_urls(payload, _MODERN_VIDEO_KEYS, _MODERN_SINGLE_VIDEO_KEYS)
    ordered_images = _dedupe([url for _, url in frames] + images + references)
    _check_limits(
        len(ordered_images),
        len(audios),
        len(videos),
        model_prefix,
        (image_limit, audio_limit, video_limit),
    )

    if frames and (images or references or videos or audios):
        raise MaiTokenRequestError(
            f"{model_prefix}的首帧/尾帧模式不能与参考图片、参考视频或参考音频混用"
        )
    if family == HAPPYWAN and audios and not (ordered_images or videos):
        raise MaiTokenRequestError(
            f"{model_prefix}的参考音频不能单独使用，必须同时提供参考图片或参考视频"
        )

    task_type = _declared_task_type(payload)
    if task_type is not None and task_type not in _TASK_TYPES:
        raise MaiTokenRequestError("omni_reference_task_type 只能是 auto、reference、edit 或 extend")
    if task_type is not None:
        if not spec["task_types"]:
            raise MaiTokenRequestError(
                f"{model_prefix}不支持视频编辑/延长（传入 omni_reference_task_type 会返回 400）："
                "视频编辑请改用 sdj-2.5-flash 或 sdj-2.5，视频延长请改用 sdj-2.5"
            )
        if task_type not in spec["task_types"]:
            raise MaiTokenRequestError(
                f"{model_prefix}不支持任务类型 {task_type}，只支持 {'、'.join(spec['task_types'])}"
            )
        if task_type in {"edit", "extend"} and not videos:
            raise MaiTokenRequestError(
                f"{model_prefix}的视频编辑/延长必须提供参考视频（待处理的视频）"
            )

    if not spec["draft"] and (
        payload.get("draft") not in (None, False) or payload.get("draft_task_id")
    ):
        raise MaiTokenRequestError(f"{model_prefix}不支持样片模式（draft / draft_task_id）")

    ratio = _ratio(payload)
    normalized_ratio: str | None = None
    if ratio:
        normalized_ratio = "adaptive" if ratio.strip().lower() in {"adaptive", "auto"} else ratio.strip()
        allowed_ratios = HAPPYWAN_RATIOS if family == HAPPYWAN else RATIOS
        if normalized_ratio not in allowed_ratios:
            raise MaiTokenRequestError(
                f'{model_prefix}只支持画面比例 {"、".join(allowed_ratios)}，收到 {ratio}'
            )
        if normalized_ratio == "adaptive":
            # Only HappyWan lists ``adaptive``; SDJ already failed the check
            # above with the fixed-ratio list.
            if frames:
                raise MaiTokenRequestError(
                    f"{model_prefix}的首帧/尾帧模式不支持 adaptive，请传入固定比例"
                )
            if not videos:
                raise MaiTokenRequestError(f"{model_prefix}的 adaptive 比例仅在有参考视频时可用")
    elif frames and family == SDJ:
        raise MaiTokenRequestError(f"{model_prefix}使用首帧/首尾帧时必须明确传入 ratio")

    seconds = _modern_seconds(payload, model_prefix, spec, durations)
    if (
        spec["min_reference_seconds"] is not None
        and videos
        and seconds is not None
        and seconds < spec["min_reference_seconds"]
    ):
        # ``sdj-2.0-mini`` documents a longer floor once a reference video is
        # part of the request; anything shorter is refused upstream.
        raise MaiTokenRequestError(
            f"{model_prefix}带参考视频时至少 {spec['min_reference_seconds']} 秒，收到 {seconds} 秒"
        )
    resolution = _modern_resolution(payload, model_prefix, spec)

    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    role_by_url = {url: role for role, url in frames}
    for url in ordered_images:
        content.append(_image_item(role_by_url.get(url, "reference_image"), url))
    for url in audios:
        content.append({"type": "audio_url", "role": "reference_audio", "audio_url": {"url": url}})
    for url in videos:
        content.append({"type": "video_url", "role": "reference_video", "video_url": {"url": url}})

    result: dict[str, Any] = {"model": payload.get("model"), "prompt": prompt, "content": content}
    if seconds is not None:
        result["seconds"] = seconds
    if resolution:
        result["resolution"] = resolution
    if normalized_ratio:
        result["ratio"] = normalized_ratio
    if task_type and spec["task_types"]:
        result["omni_reference_task_type"] = task_type
    audio = payload.get("generate_audio")
    if audio is None:
        audio = payload.get("generateAudio")
    if audio is not None:
        result["generate_audio"] = audio
    for key in ("seed", "watermark", "return_last_frame"):
        if payload.get(key) is not None:
            result[key] = payload[key]
    if spec["draft"]:
        if payload.get("draft") is not None:
            result["draft"] = payload["draft"]
        if payload.get("draft_task_id"):
            result["draft_task_id"] = payload["draft_task_id"]
    return result


def _declared_task_type(payload: dict[str, Any]) -> str | None:
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    parameters = metadata.get("parameters") if isinstance(metadata.get("parameters"), dict) else {}
    for source in (payload, parameters):
        for key in ("omni_reference_task_type", "reference_task_type"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
    return None


def _modern_seconds(
    payload: dict[str, Any],
    model_prefix: str,
    spec: dict[str, Any],
    durations: list[int] | None,
) -> int | None:
    """Documented integer seconds; ``-1`` is refused because these models don't take it."""
    value = payload.get("duration")
    if value is None or value == "":
        value = payload.get("seconds")
    if value is None or value == "":
        return None
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        raise MaiTokenRequestError(f'时长必须是整数秒，收到 {value!r}') from None
    allowed = [int(item) for item in durations] if durations else spec["durations"]
    low, high = min(allowed), max(allowed)
    if seconds == -1:
        raise MaiTokenRequestError(
            f"{model_prefix}不支持 -1（自动时长），请传入 {low}–{high} 的整数秒"
        )
    if seconds not in allowed:
        raise MaiTokenRequestError(f"{model_prefix}只支持 {low}–{high} 秒的整数，收到 {seconds} 秒")
    return seconds


def _modern_resolution(
    payload: dict[str, Any], model_prefix: str, spec: dict[str, Any]
) -> str | None:
    """The output tier to send upstream, normalized to the documented spelling."""
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    parameters = metadata.get("parameters") if isinstance(metadata.get("parameters"), dict) else {}
    fields = (
        ("resolution", payload.get("resolution")),
        ("metadata.resolution", metadata.get("resolution")),
        ("metadata.parameters.resolution", parameters.get("resolution")),
        ("size", payload.get("size")),
        ("metadata.size", metadata.get("size")),
    )
    for field, value in fields:
        if not isinstance(value, str) or not value.strip():
            continue
        normalized = _normalize_resolution(value)
        if normalized in spec["resolutions"]:
            return normalized
        if field == "size":
            # ``size`` may describe the frame rather than a tier; the ratio
            # reader still gets what it needs from it.
            continue
        raise MaiTokenRequestError(
            f'{model_prefix}只支持分辨率 {"、".join(spec["resolutions"])}，收到 {value}'
        )
    return None


def extract_create_task_id(payload: dict[str, Any]) -> str:
    return str(payload.get("id") or payload.get("task_id") or "").strip()


def extract_task_fields(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": payload.get("status"),
        "video_url": payload.get("video_url") or payload.get("url"),
        "error": payload.get("error"),
        "progress": payload.get("progress"),
    }


def task_path(task_id: str) -> str:
    return f"{CREATE_PATH}/{quote(task_id, safe='')}"


def content_path(task_id: str) -> str:
    return f"{task_path(task_id)}/content"


def _image_item(role: str, url: str) -> dict[str, Any]:
    return {"type": "image_url", "role": role, "image_url": {"url": url}}


def _seconds(
    payload: dict[str, Any], model_prefix: str, durations: list[int] | None = None
) -> str | None:
    """Return the documented ``seconds`` string, refusing a length out of range.

    The documented upstream range is 4–15 seconds; sending anything else either
    fails the create or gets replaced by the default length, and a replaced
    length is billed as a different task than the caller asked for. A route may
    publish a wider list (for example 4–30 on a newer tier): that list is
    already enforced by ``proxy.enforce_duration`` and wins here, so the
    gateway never advertises a length it then refuses itself.
    """
    value = payload.get("duration")
    if value is None:
        value = payload.get("seconds")
    if value is None or value == "":
        return None
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        raise MaiTokenRequestError(f'时长必须是整数秒，收到 {value!r}') from None
    if durations:
        return str(seconds)
    if not MIN_SECONDS <= seconds <= MAX_SECONDS:
        raise MaiTokenRequestError(
            f'{model_prefix}只支持 {MIN_SECONDS}–{MAX_SECONDS} 秒，收到 {seconds} 秒'
        )
    return str(seconds)


def _resolution(payload: dict[str, Any]) -> str | None:
    """Return the tier to send upstream, falling back to the model suffix.

    The upstream wants an explicit ``resolution``. When the caller omitted it
    the model name still encodes the tier (``sdg-2.5-1080p``), so the request
    stays correct for that route instead of letting the upstream choose.
    ``quality`` only counts when it is written like a tier: ``high`` is a
    quality word for other channels and must not turn into a resolution here.
    """
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    parameters = metadata.get("parameters") if isinstance(metadata.get("parameters"), dict) else {}
    fields = (
        ("resolution", payload.get("resolution")),
        ("metadata.resolution", metadata.get("resolution")),
        ("metadata.parameters.resolution", parameters.get("resolution")),
        ("quality", payload.get("quality")),
    )
    for field, value in fields:
        if not isinstance(value, str) or not value.strip():
            continue
        normalized = _normalize_resolution(value)
        if normalized in _RESOLUTION_SUFFIXES_VALUES:
            return normalized
        if field != "quality":
            # The field is meant to hold a tier; report the value as given and
            # let the caller's error name what the upstream accepts.
            return normalized
    return resolve_resolution(str(payload.get("model") or ""))


def _normalize_resolution(value: str) -> str:
    """``720P`` / ``1280x720`` / ``2160p`` → ``720p`` / ``4k``.

    SDJ publishes ``4k`` as the request spelling while callers may write
    ``4K`` or a pixel size, so both forms collapse onto the documented value.
    """
    normalized = value.strip().lower()
    if normalized in {"4k", "2160p"}:
        return "4k"
    match = re.fullmatch(r"(\d{3,4})p", normalized)
    if match is not None:
        return f"{match.group(1)}p"
    size = re.fullmatch(r"(\d{2,5})\s*[x*×]\s*(\d{2,5})", normalized)
    if size is not None:
        short = min(int(size.group(1)), int(size.group(2)))
        return "4k" if short == 2160 else f"{short}p"
    return normalized


def _ratio(payload: dict[str, Any]) -> str | None:
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    for value in (
        payload.get("aspect_ratio"),
        payload.get("aspectRatio"),
        payload.get("ratio"),
        metadata.get("aspect_ratio"),
        metadata.get("ratio"),
    ):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return _ratio_from_size(payload.get("size") or metadata.get("size"))


def _ratio_from_size(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized.count(":") == 1:
        left, right = normalized.split(":", 1)
    elif "x" in normalized:
        left, right = normalized.split("x", 1)
    else:
        return None
    left, right = left.strip(), right.strip()
    if not left.isdigit() or not right.isdigit() or int(left) <= 0 or int(right) <= 0:
        return None
    divisor = math.gcd(int(left), int(right))
    return f"{int(left) // divisor}:{int(right) // divisor}"


def _media_urls(
    payload: dict[str, Any],
    list_keys: tuple[str, ...],
    single_keys: tuple[str, ...],
) -> list[str]:
    result: list[str] = []
    for key in single_keys:
        url = _as_url(payload.get(key))
        if url:
            result.append(url)
    for key in list_keys:
        value = payload.get(key)
        if not isinstance(value, list):
            continue
        for item in value:
            url = _as_url(item)
            if url:
                result.append(url)
        if result:
            break
    return _dedupe(result)


def _first_url(payload: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        url = _as_url(payload.get(key))
        if url:
            return url
    return None


def _as_url(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if not isinstance(value, dict):
        return None
    for key in ("url", "uri", "href"):
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    nested = value.get("image_url")
    if isinstance(nested, str) and nested.strip():
        return nested.strip()
    if isinstance(nested, dict) and isinstance(nested.get("url"), str) and nested["url"].strip():
        return nested["url"].strip()
    return None


def _dedupe(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value not in result:
            result.append(value)
    return result
