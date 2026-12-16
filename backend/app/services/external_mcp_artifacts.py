from __future__ import annotations

import logging
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import unquote, urlsplit

import jwt
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select

from app.config import get_settings
from app.models import ExternalMcpArtifact, ExternalMcpInputFile

logger = logging.getLogger(__name__)
ID_PATTERN = r"^[0-9a-f]{32}$"
SHA256_PATTERN = r"^[0-9a-f]{64}$"
MIME_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9.+_-]*/[a-zA-Z0-9][a-zA-Z0-9.+_-]*$"
MIME_ACCEPT_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9.+_-]*/(\*|[a-zA-Z0-9][a-zA-Z0-9.+_-]*)$"
_MIME_RE = re.compile(MIME_PATTERN)
ArtifactId = Annotated[str, Field(pattern=ID_PATTERN)]
MAX_FILES = 4
MAX_INPUT_FILES = 8
MAX_SIZE = 1024 * 1024 * 1024
STORAGE_QUOTA = 512 * 1024 * 1024
DOWNLOAD_TTL = timedelta(minutes=15)
INPUT_TTL = timedelta(minutes=30)
DOWNLOAD_PATH = "/v1/external-mcp/artifacts/"
DOWNLOAD_AUDIENCE = "external-mcp-download"


def format_size_label(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024 * 1024 and num_bytes % (1024 * 1024 * 1024) == 0:
        return f"{num_bytes // (1024 * 1024 * 1024)} GiB"
    if num_bytes >= 1024 * 1024:
        mb = num_bytes / (1024 * 1024)
        return f"{int(mb)} MiB" if mb.is_integer() else f"{mb:.1f} MiB"
    if num_bytes >= 1024:
        return f"{num_bytes // 1024} KiB"
    return f"{num_bytes} B"


def max_artifact_bytes() -> int:
    return max(1, int(get_settings().external_mcp_max_artifact_bytes))


def max_input_bytes() -> int:
    return max(1, int(get_settings().external_mcp_max_input_bytes))


def max_inline_input_bytes() -> int:
    return max(1, int(get_settings().external_mcp_max_inline_input_bytes))


def storage_quota_bytes() -> int:
    return max(STORAGE_QUOTA, int(get_settings().external_mcp_storage_quota_bytes))


def total_storage_used(db) -> int:
    blob_key = func.coalesce(ExternalMcpArtifact.blob_id, ExternalMcpArtifact.id)
    subq = (
        select(blob_key.label("blob"), func.max(ExternalMcpArtifact.size_bytes).label("size"))
        .group_by(blob_key)
        .subquery()
    )
    artifacts_used = db.scalar(select(func.coalesce(func.sum(subq.c.size), 0))) or 0
    inputs_used = db.scalar(select(func.coalesce(func.sum(ExternalMcpInputFile.size_bytes), 0))) or 0
    return int(artifacts_used) + int(inputs_used)


def sanitize_filename(raw: str | None, fallback: str = "upload.bin") -> str:
    if not raw:
        return fallback
    decoded = unquote(raw).strip()
    decoded = decoded.replace("\\", "/").rsplit("/", 1)[-1].strip()
    cleaned = "".join(char for char in decoded if not unicodedata.category(char).startswith("C")).strip()
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned[:200]


def normalize_content_type(raw: str | None) -> str:
    if not raw:
        return "application/octet-stream"
    base = raw.split(";", 1)[0].strip().lower()
    if _MIME_RE.match(base) and len(base) <= 128:
        return base
    return "application/octet-stream"


def mime_matches(content_type: str, patterns: list[str]) -> bool:
    if not patterns:
        return True
    actual = normalize_content_type(content_type)
    actual_type, _, actual_sub = actual.partition("/")
    for pattern in patterns:
        p = pattern.strip().lower()
        if p == "*/*":
            return True
        p_type, _, p_sub = p.partition("/")
        if p_type == actual_type and (p_sub == "*" or p_sub == actual_sub):
            return True
    return False


class CreateArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dispatch_id: ArtifactId
    filename: str = Field(min_length=1, max_length=200)
    content_type: str = Field(default="application/octet-stream", max_length=128, pattern=MIME_PATTERN)
    size_bytes: int = Field(strict=True, gt=0)
    sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)

    @field_validator("size_bytes")
    @classmethod
    def validate_size(cls, value: int) -> int:
        if value > max_artifact_bytes():
            raise ValueError("Artifact exceeds maximum allowed size")
        return value

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, value: str) -> str:
        if (not value.strip() or value in {".", ".."} or "/" in value or "\\" in value
                or any(unicodedata.category(char).startswith("C") for char in value)):
            raise ValueError("Invalid filename")
        return value


class ArtifactResult(dict):
    """Trusted file metadata kept separate from the worker's schema-validated JSON."""

    def __init__(self, value: dict, artifacts: list[dict]):
        super().__init__(value)
        self.artifacts = artifacts

    def envelope(self) -> dict:
        return {"result": dict(self), "artifacts": self.artifacts}


def public_base() -> str:
    base = get_settings().app_base_url.rstrip("/")
    url = urlsplit(base)
    if (not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment
            or (url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}))):
        raise ValueError("APP_BASE_URL must be a public HTTPS base URL (loopback HTTP allowed for development)")
    return base


def file_path(artifact_id: str, *, partial: bool = False) -> Path:
    return get_settings().data_dir / "external_mcp_artifacts" / (artifact_id + (".part" if partial else ""))


def artifact_blob_path(artifact: ExternalMcpArtifact) -> Path:
    return file_path(artifact.blob_id or artifact.id)


def input_file_path(file_id: str, *, partial: bool = False) -> Path:
    return get_settings().data_dir / "external_mcp_inputs" / (file_id + (".part" if partial else ""))


def input_metadata(row: ExternalMcpInputFile) -> dict:
    expires = row.expires_at.replace(tzinfo=UTC)
    return {
        "file_id": row.id,
        "filename": row.filename,
        "content_type": row.content_type,
        "size_bytes": row.size_bytes,
        "expires_at": expires.isoformat(),
    }


def delivery_metadata(artifact: ExternalMcpArtifact, base: str) -> dict:
    expires = artifact.expires_at.replace(tzinfo=UTC)
    token = jwt.encode({"aud": DOWNLOAD_AUDIENCE, "sub": artifact.id, "exp": expires},
                       get_settings().app_secret_key, algorithm="HS256")
    return {"artifact_id": artifact.id, "filename": artifact.filename, "content_type": artifact.content_type,
            "size_bytes": artifact.size_bytes, "expires_at": expires.isoformat(),
            "download_url": f"{base}{DOWNLOAD_PATH}{artifact.id}/download?token={token}"}


def valid_download_token(artifact_id: str, token: str) -> bool:
    try:
        claims = jwt.decode(token, get_settings().app_secret_key, algorithms=["HS256"], audience=DOWNLOAD_AUDIENCE,
                            options={"require": ["sub", "exp"]})
        return claims["sub"] == artifact_id
    except jwt.PyJWTError:
        return False


def cleanup_expired(db, now: datetime) -> None:
    expired = db.scalars(select(ExternalMcpArtifact).where(ExternalMcpArtifact.expires_at <= now).limit(256)).all()
    expired_ids = {artifact.id for artifact in expired}
    for artifact in expired:
        blob = artifact.blob_id or artifact.id
        still_referenced = db.scalar(
            select(ExternalMcpArtifact.id)
            .where(
                ExternalMcpArtifact.id.notin_(expired_ids),
                or_(ExternalMcpArtifact.blob_id == blob, ExternalMcpArtifact.id == blob),
            )
            .limit(1)
        )
        try:
            file_path(artifact.id, partial=True).unlink(missing_ok=True)
            if still_referenced is None:
                file_path(blob).unlink(missing_ok=True)
        except OSError:
            logger.exception("Could not remove expired external MCP artifact %s", artifact.id)
        else:
            db.delete(artifact)
    expired_inputs = db.scalars(
        select(ExternalMcpInputFile).where(ExternalMcpInputFile.expires_at <= now).limit(256)
    ).all()
    for item in expired_inputs:
        try:
            input_file_path(item.id).unlink(missing_ok=True)
            input_file_path(item.id, partial=True).unlink(missing_ok=True)
        except OSError:
            logger.exception("Could not remove expired external MCP input file %s", item.id)
        else:
            db.delete(item)
