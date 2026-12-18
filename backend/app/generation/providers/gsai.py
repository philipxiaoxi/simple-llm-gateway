"""gsai（Grsai）供应商：适配器 + 模型清单。

对接两个接口：
- 生成：`POST {base}/v1/api/generate`（replyType=async 时立即返回任务 id）
- 查询：`GET {base}/v1/api/result?id=`

请求/响应字段与文档一致，状态取值 running / violation / succeeded / failed。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import httpx

from app.config import get_settings
from app.generation.base import (
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    STATUS_VIOLATION,
    GenerationUpdate,
    InputMedia,
    ProviderError,
)
from app.generation.catalog import (
    BACKGROUND_PARAM,
    GPT_RATIO_SIZES,
    IMAGE_RATIOS,
    IMAGE_RATIOS_EXTENDED,
    IMAGE_SIZE_PARAM,
    MASK_PARAM,
    PIXEL_SIZES,
    ModelSpec,
    ParamSpec,
    labelled_opts,
    opts,
)

PROVIDER = "gsai"
LABEL = "Grsai（gsai）"
DEFAULT_BASE_URL = "https://grsaiapi.com"
KINDS = ("image", "video")
# 保持 gsai 为默认供应商（ORDER 越小越靠前），避免升级后默认值漂移
ORDER = 0


def _parse(response: httpx.Response, *, submitting: bool = False) -> GenerationUpdate:
    code = response.status_code
    try:
        payload = response.json()
    except ValueError as exc:
        raise ProviderError(f"gsai HTTP {code}：返回了非 JSON 响应，请检查节点地址") from exc
    if not isinstance(payload, dict):
        raise ProviderError(f"gsai HTTP {code}：返回结构异常")
    status = str(payload.get("status") or "").strip().lower()
    task_id = str(payload.get("id") or "").strip()
    message = str(payload.get("error") or payload.get("message") or "").strip()
    if code in (408, 429) or code >= 500:
        raise ProviderError(f"gsai HTTP {code}：{message or '请求暂时失败'}")
    if status in (STATUS_FAILED, STATUS_VIOLATION):
        return GenerationUpdate(status=status, upstream_id=task_id, error=message or f"gsai {status}")
    if 400 <= code < 500:
        return GenerationUpdate(status=STATUS_FAILED, error=f"gsai HTTP {code}：{message or '请求被拒绝'}")
    if code == 200 and not status and message:
        return GenerationUpdate(status=STATUS_FAILED, error=message)
    if submitting and code == 200 and task_id and not status:
        status = STATUS_RUNNING
    if code != 200 or status not in (STATUS_RUNNING, STATUS_SUCCEEDED):
        raise ProviderError(f"gsai HTTP {code}：{message or '任务状态异常'}")
    if submitting and status == STATUS_RUNNING and not task_id:
        return GenerationUpdate(status=STATUS_FAILED, error=message or "gsai 未返回任务 id")
    results: list[str] = []
    entries = payload.get("results")
    for entry in entries if isinstance(entries, list) else []:
        url = (
            str(entry.get("url") or "").strip()
            if isinstance(entry, dict)
            else str(entry or "").strip()
        )
        if url.startswith(("https://", "http://")):
            results.append(url)
    if status == STATUS_SUCCEEDED and not results:
        return GenerationUpdate(status=STATUS_FAILED, upstream_id=task_id, error=message or "gsai 未返回有效结果链接")
    try:
        progress = int(payload.get("progress") or 0)
    except (TypeError, ValueError):
        progress = 0
    return GenerationUpdate(
        status=status,
        upstream_id=task_id if submitting else "",
        progress=max(0, min(100, progress)),
        results=results,
    )


class GsaiAdapter:
    provider = PROVIDER

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        for suffix in ("/v1/api/generate", "/v1/api/result", "/v1/api", "/v1"):
            if self.base_url.endswith(suffix):
                self.base_url = self.base_url.removesuffix(suffix)
                break
        self.api_key = (api_key or "").strip()
        if self.api_key.lower().startswith("bearer "):
            self.api_key = self.api_key[7:].strip()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _timeout(self) -> httpx.Timeout:
        seconds = max(5, int(get_settings().generation_http_timeout_seconds))
        return httpx.Timeout(seconds, connect=min(10, seconds))

    def submit(
        self,
        *,
        kind: str,
        model: str,
        prompt: str,
        params: dict[str, object],
        images: list[InputMedia],
        audios: list[InputMedia],
    ) -> GenerationUpdate:
        if not self.base_url or not self.api_key:
            raise ProviderError("gsai 未配置 base_url 或 API Key")
        body: dict[str, Any] = {"model": model, "prompt": prompt, "replyType": "async"}
        for key, value in params.items():
            if value is None or value == "":
                continue
            if key in ("promptSkill", "audio"):
                value = str(value).lower() == "true"
            body[key] = value
        if body.get("firstFrame") or body.get("lastFrame"):
            if images or audios:
                return GenerationUpdate(status=STATUS_FAILED, error="首尾帧与参考素材不能同时使用")
            if model == "minimax-h3" and not (body.get("firstFrame") and body.get("lastFrame")):
                return GenerationUpdate(status=STATUS_FAILED, error="minimax-h3 必须同时提供首帧和尾帧")
        pictures = [media.data_url for media in images if media.kind == "image"]
        videos = [media.data_url for media in images if media.kind == "video"]
        if pictures:
            body["images"] = pictures
        if videos:
            limit = {"agnes-video-2.5": 5, "wan-3.0": 5, "happywan": 10}.get(model, 0)
            if not limit:
                return GenerationUpdate(status=STATUS_FAILED, error=f"{model} 不支持参考视频")
            if len(videos) > limit or any(not url.startswith("data:video/mp4;") for url in videos):
                return GenerationUpdate(status=STATUS_FAILED, error=f"{model} 最多支持 {limit} 个 MP4 参考视频")
            body["videos"] = [{"url": url} for url in videos]
            if model == "agnes-video-2.5":
                for video in body["videos"]:
                    video["requireAudio"] = "false"
        if audios:
            body["audios"] = [media.data_url for media in audios]
        url = f"{self.base_url}/v1/api/generate"
        try:
            with httpx.Client(timeout=self._timeout()) as client:
                response = client.post(url, headers=self._headers(), json=body)
        except httpx.HTTPError as error:
            raise ProviderError(f"请求 gsai 生成接口失败：{error}") from error
        return _parse(response, submitting=True)

    def poll(self, upstream_id: str) -> GenerationUpdate:
        if not self.base_url or not self.api_key:
            raise ProviderError("gsai 未配置 base_url 或 API Key")
        url = f"{self.base_url}/v1/api/result"
        try:
            with httpx.Client(timeout=self._timeout()) as client:
                response = client.get(url, headers=self._headers(), params={"id": upstream_id})
        except httpx.HTTPError as error:
            raise ProviderError(f"查询 gsai 结果失败：{error}") from error
        return _parse(response)


# --------------------------------------------------------------------------- #
# 模型清单
# --------------------------------------------------------------------------- #

_NANO_MODELS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("nano-banana", IMAGE_RATIOS),
    ("nano-banana-fast", IMAGE_RATIOS),
    ("nano-banana-2", IMAGE_RATIOS_EXTENDED),
    ("nano-banana-2.1", IMAGE_RATIOS_EXTENDED),
    ("nano-banana-3", IMAGE_RATIOS_EXTENDED),
    ("nano-banana-2-cl", IMAGE_RATIOS),
    ("nano-banana-2-2k-cl", IMAGE_RATIOS),
    ("nano-banana-2-4k-cl", IMAGE_RATIOS),
    ("nano-banana-pro", IMAGE_RATIOS),
    ("nano-banana-pro-vt", IMAGE_RATIOS),
    ("nano-banana-pro-cl", IMAGE_RATIOS),
    ("nano-banana-pro-vip", IMAGE_RATIOS),
    ("nano-banana-pro-4k-vip", IMAGE_RATIOS),
)


def _nano(model_id: str, ratios: tuple[str, ...]) -> ModelSpec:
    return ModelSpec(
        id=model_id,
        label=model_id,
        kind="image",
        params=(
            ParamSpec("aspectRatio", "画面比例", "select", opts(ratios), "1:1"),
            replace(IMAGE_SIZE_PARAM, required=False),
        ),
        supports_images=True,
        max_images=9,
    )


def _gpt(model_id: str, *, sizes: tuple[str, ...], quality: tuple[str, ...], quality_default: str) -> ModelSpec:
    extra = MASK_PARAM
    if model_id.startswith("gpt-image-2.6"):
        formats = ("png", "gif", "svg") if model_id == "gpt-image-2.6" else ("png", "gif")
        extra = ParamSpec("outputFormat", "图片格式", "select", opts(formats), "png")
    return ModelSpec(
        id=model_id,
        label=model_id,
        kind="image",
        params=(
            ParamSpec(
                "aspectRatio",
                "画面比例 / 尺寸",
                "select",
                opts(sizes),
                sizes[1] if len(sizes) > 1 else "auto",
            ),
            ParamSpec("quality", "质量", "select", opts(quality), quality_default),
            BACKGROUND_PARAM,
            extra,
        ),
        supports_images=True,
        max_images=9,
    )


_QUALITY = ("auto", "low", "medium", "high")
_FRAMES = (
    ParamSpec("firstFrame", "首帧图片地址", "text", help="与参考素材互斥"),
    ParamSpec("lastFrame", "尾帧图片地址", "text", help="与参考素材互斥"),
)
_SWITCH = labelled_opts((("true", "开启"), ("false", "关闭")))


def _video(model: str, *, minimum: int, maximum: int, images: int, audios: int) -> ModelSpec:
    wan = model in ("wan-3.0", "happywan")
    ratios = ("16:9", "9:16", "21:9", "4:3", "1:1", "3:4")
    resolutions = ("480p", "720p", "1080p") if wan else ("720p", "1080p", "2k")
    audio = (ParamSpec("audio", "生成音频", "select", _SWITCH, "true"),) if wan else ()
    return ModelSpec(
        id=model, label=model, kind="video",
        params=(
            ParamSpec("aspectRatio", "画面比例", "select", opts(ratios + (("adaptive",) if wan else ())), "16:9", required=True),
            ParamSpec("resolution", "分辨率", "select", opts(resolutions), "720p", required=True),
            ParamSpec("duration", "时长（秒）", "number", default=5, minimum=minimum, maximum=maximum, required=True),
            ParamSpec("seed", "随机种子", "number", minimum=0),
            *_FRAMES,
            *audio,
        ),
        supports_images=True, max_images=images, supports_audios=True, max_audios=audios,
    )


MODELS: tuple[ModelSpec, ...] = (
    # ---- nano-banana 系列 ----
    *(_nano(model_id, ratios) for model_id, ratios in _NANO_MODELS),
    # ---- gpt-image-2 系列（比例）----
    _gpt("gpt-image-2", sizes=GPT_RATIO_SIZES, quality=("auto",), quality_default="auto"),
    _gpt("gpt-image-2.5", sizes=GPT_RATIO_SIZES, quality=("auto",), quality_default="auto"),
    _gpt("gpt-image-2.6", sizes=GPT_RATIO_SIZES, quality=("auto",), quality_default="auto"),
    # ---- gpt-image-2 系列（像素尺寸）----
    _gpt("gpt-image-2-vip", sizes=PIXEL_SIZES, quality=_QUALITY, quality_default="medium"),
    _gpt("gpt-image-2.5-flare", sizes=PIXEL_SIZES, quality=_QUALITY, quality_default="medium"),
    _gpt("gpt-image-2.6-flare", sizes=PIXEL_SIZES, quality=_QUALITY, quality_default="medium"),
    _gpt("gpt-image-2.6-sunburst", sizes=PIXEL_SIZES, quality=_QUALITY, quality_default="high"),
    _gpt(
        "gpt-image-2.5-sunburst",
        sizes=PIXEL_SIZES,
        quality=_QUALITY + ("xhigh", "max"),
        quality_default="high",
    ),
    # ---- 视频 minimax-h3 ----
    ModelSpec(
        id="minimax-h3",
        label="minimax-h3",
        kind="video",
        params=(
            ParamSpec(
                "aspectRatio",
                "画面方向",
                "select",
                labelled_opts((("portrait", "竖屏 portrait"), ("landscape", "横屏 landscape"))),
                "portrait",
                required=True,
            ),
            ParamSpec(
                "resolution",
                "分辨率",
                "select",
                opts(("480p", "768p", "1080p")),
                "480p",
                required=True,
                help="1080p 最多 10 秒",
            ),
            ParamSpec("duration", "时长（秒）", "number", default=5, minimum=1, maximum=15, required=True),
            ParamSpec("seed", "随机种子", "number", default=None, minimum=0, help="可选，固定后更可复现"),
            ParamSpec("promptSkill", "提示词优化", "select", _SWITCH, "true"),
            *_FRAMES,
        ),
        supports_images=True,
        max_images=9,
        supports_audios=True,
        max_audios=3,
    ),
    _video("agnes-video-2.5", minimum=4, maximum=12, images=5, audios=3),
    _video("wan-3.0", minimum=2, maximum=30, images=10, audios=5),
    _video("happywan", minimum=2, maximum=45, images=50, audios=10),
)

ADAPTER = GsaiAdapter
