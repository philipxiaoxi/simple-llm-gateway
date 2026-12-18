"""图片 / 视频生成的任务编排。

职责：
- 供应商配置读写（加密存储 API Key）；
- 参考文件上传入库；
- 任务创建与参数校验；
- 后台循环：提交待处理任务、轮询进行中任务、转存生成结果到本地。

所有上游调用都在线程里执行（`asyncio.to_thread`），不阻塞事件循环；数据库写入用
短事务，避免网络等待期间长时间占用 SQLite 写锁（与资讯媒体转存同一思路）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import time
import uuid
from collections import defaultdict
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.config import get_settings
from app.crypto import decrypt_secret, encrypt_secret
from app.db import get_session_factory
from app.generation import catalog, registry, storage
from app.generation.base import (
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    STATUS_VIOLATION,
    GenerationUpdate,
    InputMedia,
    ProviderAdapter,
    ProviderError,
)
from app.info.errors import InfoError
from app.info.media import probe_image_size
from app.info.tokens import make_token
from app.info.urlguard import assert_safe_url
from app.models import GenerationAsset, GenerationProvider, GenerationSettings, GenerationTask

_TERMINAL = {STATUS_SUCCEEDED, STATUS_FAILED, STATUS_VIOLATION}
_MAX_RESULT_REDIRECTS = 3


class GenerationError(Exception):
    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# --------------------------------------------------------------------------- #
# 供应商配置
# --------------------------------------------------------------------------- #


def _provider_row(db: Session, provider: str) -> GenerationProvider | None:
    return db.scalar(select(GenerationProvider).where(GenerationProvider.provider == provider))


def resolve_credentials(db: Session, provider: str) -> tuple[str, str]:
    info = registry.provider_info(provider)
    default_base = info.default_base_url if info else ""
    row = _provider_row(db, provider)
    base_url = (row.base_url if row else "") or default_base
    api_key = ""
    if row and row.api_key_encrypted:
        try:
            api_key = decrypt_secret(row.api_key_encrypted, get_settings().app_secret_key)
        except ValueError:
            api_key = ""
    return base_url.strip().rstrip("/"), api_key.strip()


def _adapter_for(db: Session, provider: str) -> ProviderAdapter:
    base_url, api_key = resolve_credentials(db, provider)
    return registry.build_adapter(provider, base_url=base_url, api_key=api_key)


# --------------------------------------------------------------------------- #
# 模型解析：静态清单（供应商模块声明） + 自定义模型（管理员在配置里手填）
# --------------------------------------------------------------------------- #


def _extra_specs(db: Session, provider: str) -> list[catalog.ModelSpec]:
    """该供应商在配置里手填的额外模型名。

    双类型供应商（图片 + 视频）可用 `模型名:video` 指定类型，否则按默认类型处理。
    """

    info = registry.provider_info(provider)
    if info is None:
        return []
    row = _provider_row(db, provider)
    static_ids = {spec.id for spec in info.models}
    kind = "image" if info.supports("image") else "video"
    return registry.extra_model_specs(
        row.extra_models if row else "",
        static_ids=static_ids,
        default_kind=kind,
        kinds=info.kinds,
    )


def all_extra_specs(db: Session) -> dict[str, list[catalog.ModelSpec]]:
    return {code: _extra_specs(db, code) for code in registry.provider_codes()}


def resolve_spec(db: Session, provider: str, model: str, kind: str = "") -> catalog.ModelSpec | None:
    """按 provider + 模型名查找，先查静态清单再查自定义模型。"""

    for spec in registry.static_models(provider, kind):
        if spec.id == model:
            return spec
    for spec in _extra_specs(db, provider):
        if spec.id == model and (not kind or spec.kind == kind):
            return spec
    return None


def find_provider_in(db: Session, model: str, kind: str = "") -> str:
    """反查模型归属，含管理员手填的自定义模型；同名时取注册顺序最靠前的。

    每个供应商一次查询。供应商只有个位数时无所谓；将来变多可在这里加缓存。
    """

    for code in registry.provider_codes():
        if resolve_spec(db, code, model, kind) is not None:
            return code
    return ""


def resolve_target(db: Session, *, kind: str, model: str, provider: str = "") -> tuple[str, catalog.ModelSpec]:
    """把 (kind, model, provider) 归一成可执行目标。

    没给 provider 时按模型名反查归属（这样就兼容了旧前端只传模型的调用），
    查不到再退回默认供应商；随后校验「供应商支持该类型」且「模型确实属于它」。
    """

    model = (model or "").strip()
    if not model:
        raise GenerationError("请选择模型")
    provider = (provider or "").strip()
    if not provider:
        provider = find_provider_in(db, model, kind) or registry.default_provider(kind)
    info = registry.provider_info(provider)
    if info is None:
        raise GenerationError("供应商不存在")
    if not info.supports(kind):
        label = "图片" if kind == "image" else "视频"
        raise GenerationError(f"{info.label} 不支持{label}生成")
    spec = resolve_spec(db, provider, model, kind)
    if spec is None or spec.kind != kind:
        raise GenerationError("模型不存在或与任务类型不匹配")
    return provider, spec


def _qualified_default(db: Session, stored: str, kind: str) -> str:
    """默认模型统一以 `provider:model` 返回。

    旧配置里存的是裸模型名，这里反查回供应商，所以升级不用改数据。
    """

    provider, model = parse_model_ref(stored)
    if model and not provider:
        provider = find_provider_in(db, model, kind)
    if not provider or not model:
        provider, model = registry.default_provider(kind), registry.default_model(kind)
    if not provider or not model:
        return ""
    return f"{provider}:{model}"


def provider_unavailable_reason(db: Session, provider: str) -> str:
    """供应商不可用的原因；可用时返回空串。"""

    info = registry.provider_info(provider)
    if info is None:
        return "供应商不存在"
    row = _provider_row(db, provider)
    if row is not None and not row.enabled:
        return "供应商已停用"
    base_url, api_key = resolve_credentials(db, provider)
    if not base_url:
        return "未配置 Base URL"
    if not api_key:
        return "未配置 API Key"
    return ""


def is_provider_usable(db: Session, provider: str) -> bool:
    """供应商可接单：已启用且配置了 API Key（Base URL 有默认值兜底）。"""

    return not provider_unavailable_reason(db, provider)


def models_for_provider(db: Session, provider: str, kind: str) -> list[catalog.ModelSpec]:
    """某供应商在指定类型下的全部模型（静态清单 + 自定义），已带 provider 信息。"""

    info = registry.provider_info(provider)
    if info is None or not info.supports(kind):
        return []
    specs = list(info.models_for(kind))
    specs += [spec.with_provider(provider, info.label) for spec in _extra_specs(db, provider) if spec.kind == kind]
    return specs


def usable_models(db: Session, kind: str) -> list[tuple[str, catalog.ModelSpec]]:
    """当前可用的模型：按供应商注册顺序，含自定义模型，且供应商已启用并配置 Key。"""

    items: list[tuple[str, catalog.ModelSpec]] = []
    for code, info in registry.PROVIDERS.items():
        if not info.supports(kind) or not is_provider_usable(db, code):
            continue
        items.extend((code, spec) for spec in models_for_provider(db, code, kind))
    return items


def default_model_ref(db: Session, kind: str) -> str:
    """服务端默认模型（`provider:model`）；未配置时返回空串。"""

    row = _settings_row(db)
    stored = ""
    if row is not None:
        stored = row.default_image_model if kind == "image" else row.default_video_model
    return _qualified_default(db, stored, kind)


def parse_model_ref(value: str) -> tuple[str, str]:
    """拆 `provider:model`；裸模型名返回 ('', model)。

    公开给 MCP 能力层复用：Key 级模型覆盖也可能是这两种写法。
    """

    text = (value or "").strip()
    if not text:
        return "", ""
    head, sep, tail = text.partition(":")
    if sep and head in registry.PROVIDERS:
        return head, tail.strip()
    return "", text


def settings_payload(db: Session) -> dict[str, Any]:
    providers: list[dict[str, Any]] = []
    for code, info in registry.PROVIDERS.items():
        row = _provider_row(db, code)
        base_url, api_key = resolve_credentials(db, code)
        providers.append(
            {
                "provider": code,
                "label": info.label,
                "default_base_url": info.default_base_url,
                "base_url": base_url,
                # 该供应商支持的任务类型：前端拿来显示「支持 图片 / 视频」角标，
                # 模型过滤在后端做（registry.catalog_payload 按 kind 分好组）
                "kinds": list(info.kinds),
                # 管理员手填的额外模型名，回显给配置界面
                "extra_models": row.extra_models if row else "",
                "has_key": bool(api_key),
                "enabled": bool(row.enabled) if row else True,
                "configured": bool(base_url and api_key),
                "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
            }
        )
    settings = _settings_row(db, create=True)
    return {
        "providers": providers,
        "default_image_model": _qualified_default(db, settings.default_image_model, "image"),
        "default_video_model": _qualified_default(db, settings.default_video_model, "video"),
        "prompt_optimize_enabled": bool(settings.prompt_optimize_enabled),
        "prompt_optimize_account_id": settings.prompt_optimize_account_id,
        "prompt_optimize_model": settings.prompt_optimize_model or "",
        "catalog": registry.catalog_payload(all_extra_specs(db)),
    }


def _settings_row(db: Session, *, create: bool = False) -> GenerationSettings:
    row = db.get(GenerationSettings, 1)
    if row is None and create:
        row = GenerationSettings(id=1)
        db.add(row)
        db.flush()
    return row  # type: ignore[return-value]


def update_settings(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    settings = get_settings()
    for entry in payload.get("providers") or []:
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("provider") or "").strip()
        if code not in registry.PROVIDERS:
            continue
        row = _provider_row(db, code)
        if row is None:
            row = GenerationProvider(provider=code)
            db.add(row)
            db.flush()
        if "base_url" in entry:
            cleaned = str(entry.get("base_url") or "").strip()
            if cleaned and not cleaned.startswith(("http://", "https://")):
                raise GenerationError("base_url 必须以 http:// 或 https:// 开头")
            row.base_url = cleaned[:256]
        if entry.get("api_key"):
            row.api_key_encrypted = encrypt_secret(str(entry["api_key"]).strip(), settings.app_secret_key)
        if "extra_models" in entry:
            cleaned = str(entry.get("extra_models") or "").strip()
            if len(cleaned) > 2000:
                raise GenerationError("自定义模型清单过长")
            row.extra_models = cleaned
        if "enabled" in entry:
            row.enabled = bool(entry["enabled"])
        row.updated_at = utcnow()
    row = _settings_row(db, create=True)
    if "default_image_model" in payload:
        _store_default(db, row, "default_image_model", payload.get("default_image_model"), "image")
    if "default_video_model" in payload:
        _store_default(db, row, "default_video_model", payload.get("default_video_model"), "video")
    if "prompt_optimize_enabled" in payload or "prompt_optimize_account_id" in payload or "prompt_optimize_model" in payload:
        _store_prompt_optimize(db, row, payload)
    row.updated_at = utcnow()
    db.flush()
    return settings_payload(db)


def _store_default(db: Session, row: GenerationSettings, field: str, value: Any, kind: str) -> None:
    """把默认模型统一存成 `provider:model`，并顺手挡住写错的模型名。"""

    text = str(value or "").strip()
    if not text:
        setattr(row, field, "")
        return
    provider, model = parse_model_ref(text)
    if not provider:
        provider = find_provider_in(db, model, kind)
    if not provider or resolve_spec(db, provider, model, kind) is None:
        label = "图片" if kind == "image" else "视频"
        raise GenerationError(f"默认{label}模型不可用：{model}")
    setattr(row, field, f"{provider}:{model}"[:128])


def _store_prompt_optimize(db: Session, row: GenerationSettings, payload: dict[str, Any]) -> None:
    from app.capabilities.generation.prompt_optimize import account_model_allowed

    enabled = bool(payload.get("prompt_optimize_enabled", row.prompt_optimize_enabled))
    account_raw = payload.get("prompt_optimize_account_id", row.prompt_optimize_account_id)
    model = str(payload.get("prompt_optimize_model", row.prompt_optimize_model) or "").strip()[:128]
    account_id = int(account_raw) if account_raw not in (None, "", 0, "0") else None
    if enabled and (account_id is None or not account_model_allowed(db, account_id, model)):
        raise GenerationError("优化账号不可用或未选择模型", status_code=409)
    row.prompt_optimize_enabled = enabled
    row.prompt_optimize_account_id = account_id
    row.prompt_optimize_model = model


def clear_provider_key(db: Session, provider: str) -> None:
    row = _provider_row(db, provider)
    if row is None:
        return
    row.api_key_encrypted = None
    row.updated_at = utcnow()
    db.flush()


# --------------------------------------------------------------------------- #
# 参考文件上传
# --------------------------------------------------------------------------- #

_AUDIO_TYPES = {
    "audio/mpeg": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"),
    "audio/wav": (b"RIFF",),
    "audio/ogg": (b"OggS",),
    "audio/flac": (b"fLaC",),
}


def _detect_audio_type(data: bytes) -> str | None:
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[:4] == b"OggS":
        return "audio/ogg"
    if data[:4] == b"fLaC":
        return "audio/flac"
    if data[:3] == b"ID3":
        return "audio/mpeg"
    if len(data) >= 2 and data[0] == 0xFF and data[1] in (0xFB, 0xF3, 0xF2):
        return "audio/mpeg"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "audio/mp4"
    return None


def _detect_input(data: bytes) -> tuple[str, str] | None:
    from app.info.media import detect_upload_type

    image_or_video = detect_upload_type(data)
    if image_or_video is not None:
        kind = "video" if image_or_video.startswith("video/") else "image"
        return kind, image_or_video
    audio = _detect_audio_type(data)
    if audio is not None:
        return "audio", audio
    return None


def create_upload(db: Session, *, filename: str, content_type: str, data: bytes) -> GenerationAsset:
    settings = get_settings()
    if not data:
        raise GenerationError("上传内容为空")
    if len(data) > settings.generation_max_input_bytes:
        raise GenerationError("文件超过大小上限")
    detected = _detect_input(data)
    if detected is None:
        raise GenerationError("不支持的文件类型（图片 jpg/png/webp/gif、视频 mp4/webm/mov、音频 mp3/wav/ogg/m4a/flac）")
    kind, resolved_type = detected
    asset_id = str(uuid.uuid4())
    ext = storage.guess_extension(resolved_type, kind)
    stored_name = f"{asset_id}{ext}"
    folder = storage.pending_dir() / asset_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / stored_name
    path.write_bytes(data)
    width = height = None
    if kind == "image":
        width, height = probe_image_size(path)
    asset = GenerationAsset(
        id=asset_id,
        task_id=None,
        role="input",
        index_no=0,
        kind=kind,
        remote_url="",
        filename=stored_name,
        content_type=resolved_type,
        size_bytes=len(data),
        width=width,
        height=height,
        status="ready",
    )
    db.add(asset)
    db.flush()
    return asset


_MAX_CLONE_INPUTS = 20


def clone_inputs(db: Session, asset_ids: list[str]) -> list[GenerationAsset]:
    """把已有参考文件复制成新的待提交素材，供「复用作品」直接带回参考图。

    源文件可能在任务目录（已提交过）或 pending 目录（尚未提交）。优先硬链接，
    跨文件系统时回退到复制；新旧素材互不影响，删除旧任务不会破坏复用出来的副本。
    """
    unique = list(dict.fromkeys(str(item).strip() for item in asset_ids if str(item).strip()))
    if not unique:
        raise GenerationError("没有可复用的参考文件")
    if len(unique) > _MAX_CLONE_INPUTS:
        raise GenerationError(f"一次最多复用 {_MAX_CLONE_INPUTS} 个参考文件")
    sources: list[tuple[GenerationAsset, Path]] = []
    for asset_id in unique:
        asset = db.get(GenerationAsset, asset_id)
        if asset is None or asset.role != "input" or asset.status != "ready" or not asset.filename:
            raise GenerationError("参考文件不存在或不可复用")
        if asset.task_id:
            source = storage.task_dir(asset.task_id) / asset.filename
        else:
            source = storage.pending_dir() / asset.id / asset.filename
        if not source.is_file():
            raise GenerationError("参考文件已失效，无法复用")
        sources.append((asset, source))

    clones: list[GenerationAsset] = []
    for asset, source in sources:
        new_id = str(uuid.uuid4())
        ext = Path(asset.filename).suffix or storage.guess_extension(asset.content_type, asset.kind)
        stored_name = f"{new_id}{ext}"
        folder = storage.pending_dir() / new_id
        folder.mkdir(parents=True, exist_ok=True)
        destination = folder / stored_name
        try:
            os.link(source, destination)
        except OSError:
            try:
                shutil.copyfile(source, destination)
            except OSError as error:
                raise GenerationError(f"参考文件复制失败：{error}") from error
        clone = GenerationAsset(
            id=new_id,
            task_id=None,
            role="input",
            index_no=0,
            kind=asset.kind,
            remote_url="",
            filename=stored_name,
            content_type=asset.content_type,
            size_bytes=asset.size_bytes,
            width=asset.width,
            height=asset.height,
            status="ready",
        )
        db.add(clone)
        db.flush()
        clones.append(clone)
    return clones


def _attach_inputs(db: Session, task: GenerationTask, asset_ids: list[str], spec: catalog.ModelSpec) -> None:
    assets: list[GenerationAsset] = []
    for asset_id in asset_ids:
        asset = db.get(GenerationAsset, asset_id)
        if asset is None or asset.role != "input" or asset.task_id is not None:
            raise GenerationError("参考文件不存在或已被使用")
        assets.append(asset)
    image_count = sum(1 for asset in assets if asset.kind == "image")
    video_count = sum(1 for asset in assets if asset.kind == "video")
    audio_count = sum(1 for asset in assets if asset.kind == "audio")
    if (image_count or video_count) and not spec.supports_images:
        raise GenerationError("该模型不支持参考图片")
    if image_count + video_count > max(0, spec.max_images):
        raise GenerationError(f"参考图片最多 {spec.max_images} 张")
    if audio_count and not spec.supports_audios:
        raise GenerationError("该模型不支持参考音频")
    if audio_count > max(0, spec.max_audios):
        raise GenerationError(f"参考音频最多 {spec.max_audios} 个")
    for index, asset in enumerate(assets):
        source = storage.pending_dir() / asset.id / asset.filename
        destination = storage.task_dir(task.id) / asset.filename
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            source.replace(destination)
        except OSError as error:
            raise GenerationError(f"参考文件转移失败：{error}") from error
        asset.task_id = task.id
        asset.index_no = index
    db.flush()


# --------------------------------------------------------------------------- #
# 任务创建
# --------------------------------------------------------------------------- #


def _clean_params(spec: catalog.ModelSpec, raw: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for param in spec.params:
        if param.key not in raw:
            continue
        value = raw[param.key]
        if param.type == "number":
            if value is None or value == "":
                continue
            try:
                number = int(value)
            except (TypeError, ValueError) as error:
                raise GenerationError(f"{param.label} 需要是整数") from error
            if param.minimum is not None and number < param.minimum:
                raise GenerationError(f"{param.label} 不能小于 {param.minimum}")
            if param.maximum is not None and number > param.maximum:
                raise GenerationError(f"{param.label} 不能大于 {param.maximum}")
            cleaned[param.key] = number
        else:
            if isinstance(value, bool) and param.key in ("promptSkill", "audio"):
                value = str(value).lower()
            text = str(value or "").strip()
            if text:
                cleaned[param.key] = text
    for param in spec.params:
        if param.required and not cleaned.get(param.key):
            raise GenerationError(f"请填写 {param.label}")
    if spec.provider == "gsai" and spec.id == "minimax-h3":
        if cleaned.get("resolution") == "1080p" and cleaned["duration"] > 10:
            raise GenerationError("minimax-h3 的 1080p 视频最多 10 秒")
        if bool(cleaned.get("firstFrame")) != bool(cleaned.get("lastFrame")):
            raise GenerationError("minimax-h3 必须同时提供首帧和尾帧")
    return cleaned


def create_task(
    db: Session,
    *,
    kind: str,
    model: str,
    prompt: str,
    params: dict[str, Any] | None,
    provider: str = "",
    input_asset_ids: list[str] | None = None,
    mcp_key_id: int | None = None,
) -> GenerationTask:
    if kind not in ("image", "video"):
        raise GenerationError("任务类型只能是 image 或 video")
    # 供应商与模型一起校验：既挡住「供应商不支持该类型」，也挡住「模型不属于该供应商」
    provider, spec = resolve_target(db, kind=kind, model=model, provider=provider)
    prompt = (prompt or "").strip()
    if not prompt:
        raise GenerationError("请输入提示词")
    row = _provider_row(db, provider)
    if row is not None and not row.enabled:
        raise GenerationError("该供应商已停用")
    cleaned = _clean_params(spec, params or {})
    task = GenerationTask(
        id=str(uuid.uuid4()),
        kind=kind,
        provider=provider,
        model=spec.id,
        prompt=prompt,
        params_json=json.dumps(cleaned, ensure_ascii=False),
        status="queued",
        mcp_key_id=mcp_key_id,
    )
    db.add(task)
    db.flush()
    if input_asset_ids:
        _attach_inputs(db, task, input_asset_ids, spec)
    return task


def add_task_input(
    db: Session,
    task: GenerationTask,
    *,
    data: bytes,
    content_type: str = "",
    filename: str = "",
) -> GenerationAsset:
    """给任务直接追加一个本地参考文件（MCP 传入 URL/base64 时用）。"""
    spec = resolve_spec(db, task.provider, task.model, task.kind)
    detected = _detect_input(data)
    if detected is None:
        raise GenerationError("不支持的参考文件类型")
    kind, resolved_type = detected
    if kind == "audio" and (spec is None or not spec.supports_audios):
        raise GenerationError("该模型不支持参考音频")
    if kind != "audio" and (spec is None or not spec.supports_images):
        raise GenerationError("该模型不支持参考图片")
    existing = db.scalars(
        select(GenerationAsset).where(GenerationAsset.task_id == task.id, GenerationAsset.role == "input")
    ).all()
    images = sum(1 for a in existing if a.kind != "audio")
    audios = sum(1 for a in existing if a.kind == "audio")
    if kind == "audio" and audios >= max(0, spec.max_audios if spec else 0):
        raise GenerationError(f"参考音频最多 {spec.max_audios if spec else 0} 个")
    if kind != "audio" and images >= max(0, spec.max_images if spec else 0):
        raise GenerationError(f"参考图片最多 {spec.max_images if spec else 0} 张")
    asset_id = str(uuid.uuid4())
    ext = storage.guess_extension(resolved_type, kind)
    stored_name = f"{asset_id}{ext}"
    path = storage.task_dir(task.id) / stored_name
    path.write_bytes(data)
    width = height = None
    if kind == "image":
        width, height = probe_image_size(path)
    asset = GenerationAsset(
        id=asset_id,
        task_id=task.id,
        role="input",
        index_no=len(existing),
        kind=kind,
        filename=stored_name,
        content_type=resolved_type,
        size_bytes=len(data),
        width=width,
        height=height,
        status="ready",
    )
    db.add(asset)
    db.flush()
    return asset


# --------------------------------------------------------------------------- #
# 后台循环
# --------------------------------------------------------------------------- #


def _input_data_url(task_id: str, asset: GenerationAsset) -> str:
    path = storage.asset_path(task_id, asset.filename)
    raw = path.read_bytes()
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{asset.content_type or 'application/octet-stream'};base64,{encoded}"


def _load_inputs(db: Session, task: GenerationTask) -> tuple[list[InputMedia], list[InputMedia]]:
    assets = db.scalars(
        select(GenerationAsset)
        .where(GenerationAsset.task_id == task.id, GenerationAsset.role == "input")
        .order_by(GenerationAsset.index_no)
    ).all()
    images: list[InputMedia] = []
    audios: list[InputMedia] = []
    for asset in assets:
        try:
            data_url = _input_data_url(task.id, asset)
        except OSError as error:
            raise ProviderError(f"读取参考文件失败：{error}") from error
        if asset.kind == "audio":
            audios.append(InputMedia(kind="audio", data_url=data_url))
        else:
            images.append(InputMedia(kind=asset.kind, data_url=data_url))
    return images, audios


def _record_results(db: Session, task: GenerationTask, urls: list[str]) -> None:
    existing = {
        asset.remote_url
        for asset in db.scalars(
            select(GenerationAsset).where(
                GenerationAsset.task_id == task.id, GenerationAsset.role == "result"
            )
        ).all()
    }
    start = len(existing)
    for offset, url in enumerate(urls):
        if url in existing:
            continue
        db.add(
            GenerationAsset(
                id=str(uuid.uuid4()),
                task_id=task.id,
                role="result",
                index_no=start + offset,
                kind=task.kind,
                remote_url=url[:1024],
                status="pending",
            )
        )
        existing.add(url)


def _apply_update(db: Session, task: GenerationTask, update: GenerationUpdate) -> None:
    task.progress = max(task.progress, update.progress)
    if update.upstream_id:
        task.upstream_id = update.upstream_id[:128]
    if update.terminal:
        task.status = update.status
        task.finished_at = utcnow()
        task.error = (update.error or "")[:2000]
        if update.status == STATUS_SUCCEEDED:
            task.progress = 100
            _record_results(db, task, update.results)
    else:
        task.status = STATUS_RUNNING
        task.error = ""
    task.updated_at = utcnow()


def submit_pending_once(limit: int = 3) -> dict[str, int]:
    factory = get_session_factory()
    settings = get_settings()
    session = factory()
    try:
        task_ids = [
            row
            for row in session.scalars(
                select(GenerationTask.id)
                .where(GenerationTask.status == "queued")
                .order_by(GenerationTask.created_at.asc())
                .limit(max(1, limit))
            ).all()
        ]
    finally:
        session.close()

    submitted = 0
    failed = 0
    for task_id in task_ids:
        result = submit_task_now(factory, settings, task_id)
        if result == "submitted":
            submitted += 1
        elif result == "failed":
            failed += 1
    return {"submitted": submitted, "failed": failed}


def submit_task_now(factory, settings, task_id: str) -> str:
    """提交单个 queued 任务。返回 submitted / retry / failed / skip。

    用条件 UPDATE 原子领取任务，避免后台 worker 与 MCP 内联推进并发重复提交。
    """
    session = factory()
    try:
        claimed = session.execute(
            sa_update(GenerationTask)
            .where(GenerationTask.id == task_id, GenerationTask.status == "queued")
            .values(status="submitting", attempts=GenerationTask.attempts + 1, updated_at=utcnow())
        )
        if claimed.rowcount == 0:
            session.rollback()
            return "skip"
        session.commit()
    finally:
        session.close()

    update: GenerationUpdate | None = None
    error: ProviderError | None = None
    try:
        session = factory()
        try:
            task = session.get(GenerationTask, task_id)
            assert task is not None
            adapter = _adapter_for(session, task.provider)
            spec = resolve_spec(session, task.provider, task.model, task.kind)
            params = json.loads(task.params_json or "{}")
            images, audios = _load_inputs(session, task)
            update = adapter.submit(
                kind=task.kind,
                model=task.model,
                prompt=task.prompt,
                params=params if spec else {},
                images=images,
                audios=audios,
            )
        finally:
            session.close()
    except Exception as caught:  # noqa: BLE001
        error = ProviderError(str(caught))

    session = factory()
    try:
        task = session.get(GenerationTask, task_id)
        if task is None:
            session.rollback()
            return "skip"
        if error is not None:
            if int(task.attempts or 0) >= max(1, settings.generation_max_attempts):
                task.status = STATUS_FAILED
                task.error = error.args[0][:2000] if error.args else "提交失败"
                task.finished_at = utcnow()
                result = "failed"
            else:
                task.status = "queued"
                result = "retry"
            task.updated_at = utcnow()
        else:
            assert update is not None
            if not task.upstream_id and update.upstream_id:
                task.upstream_id = update.upstream_id[:128]
            if not task.upstream_id and not update.terminal:
                # 上游没给 id，无法轮询，按失败处理
                task.status = STATUS_FAILED
                task.error = "上游未返回任务 id"
                task.finished_at = utcnow()
                result = "failed"
            else:
                _apply_update(session, task, update)
                result = "submitted"
        session.commit()
        return result
    except Exception:  # noqa: BLE001
        session.rollback()
        raise
    finally:
        session.close()


def poll_running_once(limit: int = 5) -> dict[str, int]:
    factory = get_session_factory()
    session = factory()
    try:
        task_ids = [
            row
            for row in session.scalars(
                select(GenerationTask.id)
                .where(GenerationTask.status == STATUS_RUNNING, GenerationTask.upstream_id != "")
                # 按最近一次轮询时间轮转，避免高并发时后面的任务一直排不到
                .order_by(GenerationTask.updated_at.asc())
                .limit(max(1, limit))
            ).all()
        ]
    finally:
        session.close()

    polled = 0
    finished = 0
    for task_id in task_ids:
        result = poll_task_now(factory, task_id)
        if result == "polled":
            polled += 1
        elif result == "finished":
            polled += 1
            finished += 1
    return {"polled": polled, "finished": finished}


def poll_task_now(factory, task_id: str) -> str:
    """轮询单个进行中的任务。返回 polled / finished / error / skip。"""
    update: GenerationUpdate | None = None
    error: ProviderError | None = None
    try:
        session = factory()
        try:
            task = session.get(GenerationTask, task_id)
            if task is None:
                return "skip"
            adapter = _adapter_for(session, task.provider)
            upstream_id = task.upstream_id
        finally:
            session.close()
        update = adapter.poll(upstream_id)
    except Exception as caught:  # noqa: BLE001
        error = ProviderError(str(caught))

    session = factory()
    try:
        task = session.get(GenerationTask, task_id)
        if task is None:
            session.rollback()
            return "skip"
        if task.status != STATUS_RUNNING:
            return "skip"
        if error is not None or update is None:
            task.attempts = int(task.attempts or 0) + 1
            task.error = f"轮询失败，正在重试：{error}"[:2000]
            task.updated_at = utcnow()
            result = "error"
        else:
            _apply_update(session, task, update)
            result = "finished" if update.terminal else "polled"
        session.commit()
        return result
    except Exception:  # noqa: BLE001
        session.rollback()
        raise
    finally:
        session.close()


def run_task_inline(task_id: str, wait_seconds: int = 0) -> None:
    """在等待窗口内把单个任务推进到终态（提交 + 轮询）。

    结果转存交给后台 `download_pending_once`，避免把文件传输算进接口耗时。
    """
    factory = get_session_factory()
    settings = get_settings()
    deadline = time.monotonic() + max(0, int(wait_seconds))
    while True:
        session = factory()
        try:
            task = session.get(GenerationTask, task_id)
            status = task.status if task is not None else None
        finally:
            session.close()
        if status is None or status in _TERMINAL:
            break
        if status == "queued":
            submit_task_now(factory, settings, task_id)
        elif status == STATUS_RUNNING:
            poll_task_now(factory, task_id)
        if time.monotonic() >= deadline:
            break
        time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))


def download_task_results(factory, settings, task_id: str) -> int:
    session = factory()
    try:
        asset_ids = [
            row
            for row in session.scalars(
                select(GenerationAsset.id).where(
                    GenerationAsset.task_id == task_id,
                    GenerationAsset.role == "result",
                    GenerationAsset.status == "pending",
                )
            ).all()
        ]
    finally:
        session.close()
    ready = 0
    for asset_id in asset_ids:
        if _download_one(factory, settings, asset_id):
            ready += 1
    return ready


def download_pending_once(limit: int = 3) -> dict[str, int]:
    factory = get_session_factory()
    settings = get_settings()
    session = factory()
    try:
        asset_ids = [
            row
            for row in session.scalars(
                select(GenerationAsset.id)
                .where(
                    GenerationAsset.role == "result",
                    GenerationAsset.status == "pending",
                    GenerationAsset.task_id.is_not(None),
                )
                .order_by(GenerationAsset.created_at.asc())
                .limit(max(1, limit))
            ).all()
        ]
    finally:
        session.close()

    processed = 0
    ready = 0
    for asset_id in asset_ids:
        session = factory()
        try:
            asset = session.get(GenerationAsset, asset_id)
            if asset is None or asset.status != "pending":
                session.rollback()
                continue
        finally:
            session.close()
        processed += 1
        if _download_one(factory, settings, asset_id):
            ready += 1
    return {"processed": processed, "ready": ready}


def _download_one(factory, settings, asset_id: str) -> bool:
    session = factory()
    try:
        asset = session.get(GenerationAsset, asset_id)
        if asset is None or asset.status != "pending" or not asset.task_id:
            session.rollback()
            return False
        task_id = asset.task_id
        remote_url = asset.remote_url
        # 原子领取，避免 worker 与 MCP 内联转存并发下载同一结果
        claimed = session.execute(
            sa_update(GenerationAsset)
            .where(GenerationAsset.id == asset_id, GenerationAsset.status == "pending")
            .values(status="downloading")
        )
        if claimed.rowcount == 0:
            session.rollback()
            return False
        session.commit()
    finally:
        session.close()

    stored: dict[str, Any] | None = None
    failure = ""
    try:
        stored = _download_result(task_id, asset_id, remote_url, settings.generation_result_max_bytes)
    except Exception as caught:  # noqa: BLE001
        failure = str(caught)

    session = factory()
    try:
        asset = session.get(GenerationAsset, asset_id)
        if asset is None:
            session.rollback()
            return False
        if stored is not None:
            asset.filename = stored["filename"]
            asset.content_type = stored["content_type"]
            asset.size_bytes = stored["size"]
            asset.width = stored.get("width")
            asset.height = stored.get("height")
            asset.thumb_filename = stored.get("thumb_filename")
            asset.status = "ready"
            asset.error_message = None
            ok = True
        else:
            asset.attempts = int(asset.attempts or 0) + 1
            asset.error_message = failure[:2000]
            # 未达重试上限时退回 pending 以便下次重试
            asset.status = "failed" if int(asset.attempts or 0) >= max(1, settings.generation_max_attempts) else "pending"
            ok = False
        session.commit()
        return ok
    except Exception:  # noqa: BLE001
        session.rollback()
        raise
    finally:
        session.close()


def _download_result(
    task_id: str, asset_id: str, remote_url: str, max_bytes: int
) -> dict[str, Any]:
    settings = get_settings()
    timeout = httpx.Timeout(max(30, int(settings.generation_http_timeout_seconds)), connect=10)
    stored_name = ""
    content_type = ""
    size = 0
    current = remote_url
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        for _ in range(_MAX_RESULT_REDIRECTS + 1):
            if not current.startswith(("http://", "https://")):
                raise ProviderError("结果地址无效")
            try:
                # 上游返回的结果地址也逐跳校验，避免被重定向到内网
                assert_safe_url(current)
            except InfoError as error:
                host = urlsplit(current).hostname
                raise ProviderError(f"结果地址不安全：{error.message}（{host}，请检查服务器 DNS 解析）") from error
            with client.stream("GET", current) as response:
                if response.is_redirect and response.headers.get("location"):
                    current = urljoin(current, response.headers["location"])
                    continue
                if response.status_code >= 400:
                    raise ProviderError(f"下载结果失败：HTTP {response.status_code}")
                content_type = (response.headers.get("content-type") or "").split(";")[0].strip()
                kind = "video" if content_type.startswith("video/") else "image"
                ext = storage.guess_extension(content_type, kind)
                stored_name = f"{asset_id}{ext}"
                target = storage.task_dir(task_id) / stored_name
                tmp = target.with_suffix(target.suffix + ".part")
                with tmp.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            handle.close()
                            tmp.unlink(missing_ok=True)
                            raise ProviderError("结果文件超过大小上限")
                        handle.write(chunk)
                tmp.replace(target)
                break
        else:
            raise ProviderError("结果地址重定向次数过多")

    width = height = None
    thumb_filename: str | None = None
    if not content_type.startswith("video/"):
        target = storage.task_dir(task_id) / stored_name
        width, height = probe_image_size(target)
        thumb_name = f"{asset_id}-thumb.jpg"
        if storage.make_thumbnail(target, storage.task_dir(task_id) / thumb_name):
            thumb_filename = thumb_name
    return {
        "filename": stored_name,
        "content_type": content_type or "application/octet-stream",
        "size": size,
        "width": width,
        "height": height,
        "thumb_filename": thumb_filename,
    }


def reconcile_stuck(db: Session) -> int:
    """把上次进程中断时卡在 submitting 的任务重新排队。"""
    rows = db.scalars(select(GenerationTask).where(GenerationTask.status == "submitting")).all()
    for task in rows:
        task.status = "queued"
        task.updated_at = utcnow()
    # 中断时卡在「下载中」的结果退回 pending，交给转存循环重试
    stuck_assets = db.scalars(
        select(GenerationAsset).where(GenerationAsset.status == "downloading")
    ).all()
    for asset in stuck_assets:
        asset.status = "pending"
    if rows or stuck_assets:
        db.flush()
    return len(rows)


def backfill_thumbnails(db: Session, limit: int = 20) -> int:
    """给历史已转存但缺缩略图的图片结果补生成缩略图。"""
    rows = db.scalars(
        select(GenerationAsset)
        .where(
            GenerationAsset.role == "result",
            GenerationAsset.status == "ready",
            GenerationAsset.kind == "image",
            GenerationAsset.thumb_filename.is_(None),
            GenerationAsset.filename != "",
        )
        .limit(max(1, limit))
    ).all()
    done = 0
    for asset in rows:
        if not asset.task_id:
            continue
        source = storage.asset_path(asset.task_id, asset.filename)
        if not source.is_file():
            continue
        name = f"{asset.id}-thumb.jpg"
        if storage.make_thumbnail(source, storage.task_dir(asset.task_id) / name):
            asset.thumb_filename = name
            if asset.width is None or asset.height is None:
                asset.width, asset.height = probe_image_size(source)
            done += 1
    if done:
        db.flush()
    return done


async def generation_loop() -> None:
    """提交与轮询循环。保持轻量，避免慢下载拖住任务推进。"""
    interval = max(2, int(get_settings().generation_tick_seconds))
    while True:
        try:
            submit = await asyncio.to_thread(submit_pending_once, 10)
            if submit.get("submitted") or submit.get("failed"):
                print(f"[generation] 提交：成功 {submit.get('submitted')}，失败 {submit.get('failed')}")
            poll = await asyncio.to_thread(poll_running_once, 20)
            if poll.get("finished"):
                print(f"[generation] 轮询：完成 {poll.get('finished')}")
        except Exception as error:  # noqa: BLE001
            print(f"[generation] 循环异常：{error}")
        await asyncio.sleep(interval)


async def generation_download_loop() -> None:
    """结果转存与缩略图补全。独立循环，避免大文件下载阻塞提交/轮询。"""
    interval = max(2, int(get_settings().generation_tick_seconds))
    backfill_counter = 0
    cleanup_counter = 0
    while True:
        try:
            download = await asyncio.to_thread(download_pending_once)
            if download.get("processed"):
                print(f"[generation] 转存：处理 {download.get('processed')}，就绪 {download.get('ready')}")
            backfill_counter += 1
            if backfill_counter >= max(1, 10 // interval):
                backfill_counter = 0
                await asyncio.to_thread(_backfill_thumbnails_once)
            cleanup_counter += 1
            if cleanup_counter >= max(1, 3600 // interval):
                cleanup_counter = 0
                await asyncio.to_thread(_cleanup_inputs_once)
        except Exception as error:  # noqa: BLE001
            print(f"[generation] 转存循环异常：{error}")
        await asyncio.sleep(interval)


def _cleanup_inputs_once() -> int:
    """清理上传后一直未提交任务的参考文件（连带删除落盘文件与数据库记录）。"""
    session = get_session_factory()()
    try:
        removed = cleanup_orphan_inputs(session)
        session.commit()
        return removed
    except Exception:  # noqa: BLE001
        session.rollback()
        raise
    finally:
        session.close()


def _backfill_thumbnails_once() -> int:
    session = get_session_factory()()
    try:
        count = backfill_thumbnails(session)
        session.commit()
        return count
    except Exception:  # noqa: BLE001
        session.rollback()
        raise
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 序列化
# --------------------------------------------------------------------------- #


def _asset_url(asset: GenerationAsset) -> str:
    token = make_token(asset.id, ttl_seconds=get_settings().generation_token_ttl_seconds)
    return f"/api/admin/generation/assets/{asset.id}?token={token}"


def asset_to_dict(asset: GenerationAsset) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": asset.id,
        "role": asset.role,
        "kind": asset.kind,
        "content_type": asset.content_type,
        "size_bytes": asset.size_bytes,
        "width": asset.width,
        "height": asset.height,
        "status": asset.status,
        "error_message": asset.error_message,
    }
    if asset.remote_url:
        # 结果尚未转存完成时，调用方可先用上游地址
        payload["remote_url"] = asset.remote_url
    if asset.status == "ready" and asset.filename:
        url = _asset_url(asset)
        payload["url"] = url
        if asset.thumb_filename:
            payload["thumb_url"] = f"{url}&thumb=1"
    return payload


def task_to_dict(task: GenerationTask, assets: list[GenerationAsset]) -> dict[str, Any]:
    try:
        params = json.loads(task.params_json or "{}")
    except ValueError:
        params = {}
    inputs = [asset_to_dict(a) for a in assets if a.role == "input"]
    results = [asset_to_dict(a) for a in assets if a.role == "result"]
    return {
        "id": task.id,
        "kind": task.kind,
        "provider": task.provider,
        "model": task.model,
        "prompt": task.prompt,
        "params": params,
        "status": task.status,
        "progress": task.progress,
        "error": task.error,
        "attempts": task.attempts,
        "inputs": inputs,
        "results": results,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
    }


def get_task(db: Session, task_id: str) -> GenerationTask | None:
    return db.get(GenerationTask, task_id)


def get_task_for_key(db: Session, task_id: str, mcp_key_id: int) -> GenerationTask | None:
    return db.scalar(
        select(GenerationTask).where(
            GenerationTask.id == task_id, GenerationTask.mcp_key_id == mcp_key_id
        )
    )


def task_assets(db: Session, task_id: str) -> list[GenerationAsset]:
    return list(
        db.scalars(
            select(GenerationAsset)
            .where(GenerationAsset.task_id == task_id)
            .order_by(GenerationAsset.role, GenerationAsset.index_no)
        ).all()
    )


def list_tasks(
    db: Session,
    *,
    kind: str = "",
    status: str = "",
    page: int = 1,
    page_size: int = 20,
    mcp_key_id: int | None = None,
    kinds: set[str] | None = None,
) -> dict[str, Any]:
    filters = []
    if kind:
        filters.append(GenerationTask.kind == kind)
    if kinds is not None:
        # 管理端按登录者的图片/视频权限过滤；空集合表示两者都无权限，直接返回空
        filters.append(GenerationTask.kind.in_(sorted(kinds)))
    if mcp_key_id is not None:
        filters.append(GenerationTask.mcp_key_id == mcp_key_id)
    page = max(1, page)
    page_size = max(1, min(100, page_size))
    counts = dict(db.execute(
        select(GenerationTask.status, func.count()).where(*filters).group_by(GenerationTask.status)
    ).all())
    total = counts.get(status, 0) if status else sum(counts.values())
    if status:
        filters.append(GenerationTask.status == status)
    rows = list(
        db.scalars(
            select(GenerationTask).where(*filters)
            .order_by(GenerationTask.created_at.desc(), GenerationTask.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    assets_by_task: dict[str, list[GenerationAsset]] = defaultdict(list)
    if rows:
        assets = db.scalars(
            select(GenerationAsset)
            .where(GenerationAsset.task_id.in_([task.id for task in rows]))
            .order_by(GenerationAsset.task_id, GenerationAsset.role, GenerationAsset.index_no)
        )
        for asset in assets:
            if asset.task_id is not None:
                assets_by_task[asset.task_id].append(asset)
    items = [task_to_dict(task, assets_by_task[task.id]) for task in rows]
    return {"items": items, "total": total, "page": page, "page_size": page_size, "counts": counts}


def delete_task(db: Session, task_id: str) -> bool:
    task = db.get(GenerationTask, task_id)
    if task is None:
        return False
    db.delete(task)
    db.flush()
    storage.purge_task(task_id)
    return True


def delete_uploaded_input(db: Session, asset_id: str) -> bool:
    asset = db.get(GenerationAsset, asset_id)
    if asset is None or asset.role != "input" or asset.task_id is not None:
        return False
    filename = asset.filename
    folder = storage.pending_dir() / asset.id
    path = folder / filename if filename else None
    if path is not None:
        with suppress(OSError):
            path.unlink(missing_ok=True)
    with suppress(OSError):
        folder.rmdir()
    db.delete(asset)
    db.flush()
    return True


def cleanup_orphan_inputs(db: Session, *, max_age_seconds: int = 24 * 3600) -> int:
    cutoff = time.time() - max_age_seconds
    rows = db.scalars(
        select(GenerationAsset).where(
            GenerationAsset.role == "input",
            GenerationAsset.task_id.is_(None),
        )
    ).all()
    removed = 0
    for asset in rows:
        created = asset.created_at.timestamp() if asset.created_at else 0
        if created and created < cutoff:
            folder = storage.pending_dir() / asset.id
            if asset.filename:
                with suppress(OSError):
                    (folder / asset.filename).unlink(missing_ok=True)
            with suppress(OSError):
                folder.rmdir()
            db.delete(asset)
            removed += 1
    if removed:
        db.flush()
    return removed


__all__ = [
    "GenerationError",
    "add_task_input",
    "asset_to_dict",
    "create_task",
    "create_upload",
    "delete_task",
    "delete_uploaded_input",
    "download_pending_once",
    "download_task_results",
    "generation_download_loop",
    "generation_loop",
    "get_task",
    "get_task_for_key",
    "list_tasks",
    "parse_model_ref",
    "poll_running_once",
    "poll_task_now",
    "reconcile_stuck",
    "resolve_credentials",
    "resolve_spec",
    "resolve_target",
    "run_task_inline",
    "settings_payload",
    "submit_pending_once",
    "submit_task_now",
    "task_assets",
    "task_to_dict",
    "update_settings",
]
