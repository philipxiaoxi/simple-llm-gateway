"""用户可控的按需 Skills 披露桥接层。

核心原则：
1. 默认不向 Agent 暴露站内全量 Skills；
2. 只有用户在当前会话显式勾选披露（conversation.enabled_skills）或在单条消息中主动挂载的
   Skills（且当前账号拥有 skills:view 权限），才会出现在系统提示词索引并允许 skill_read / skill_search 访问；
3. 会话级勾选走「渐进式披露」：系统提示词仅列出轻量索引（slug / 名称 / 分类 / 简述 / 文件列表），
   模型按需调用 skill_read 读取 SKILL.md 或附带参考文件；
4. 消息级显式挂载（用户针对本条消息主动点名使用的 Skill）直接注入其 SKILL.md 正文，零额外轮次生效。
"""

from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Skill
from app.services.permission_guard import has_permission
from app.services.skills import list_skill_files, read_skill_file, skill_to_dict

MAX_DISCLOSED_SKILLS = 12
MAX_INLINE_SKILL_CHARS = 6000


def normalize_skill_slugs(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        slug = str(item or "").strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        result.append(slug[:128])
        if len(result) >= MAX_DISCLOSED_SKILLS:
            break
    return result


def parse_enabled_skills(raw_json: str | None) -> list[str]:
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return []
    return normalize_skill_slugs(parsed)


def _analysis_summary(skill: Skill) -> str:
    raw = getattr(skill, "analysis_json", None)
    if not raw:
        return ""
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return ""
        parts = [
            str(data.get("summary") or ""),
            str(data.get("purpose") or ""),
            " ".join(str(x) for x in (data.get("use_cases") or []) if isinstance(x, str)),
        ]
        return " ".join(p for p in parts if p).strip()
    except (TypeError, ValueError):
        return ""


def resolve_disclosed_skills(
    db: Session,
    permissions: set[str],
    slugs: list[str] | set[str],
) -> list[dict[str, Any]]:
    """按用户显式选择的 slug 列表加载 Skill 元信息（严格校验 skills:view 与白名单）。"""
    if not slugs or not has_permission(permissions, "skills:view"):
        return []
    ordered = normalize_skill_slugs(list(slugs))
    if not ordered:
        return []
    rows = db.scalars(select(Skill).where(Skill.slug.in_(ordered))).all()
    by_slug = {row.slug: row for row in rows}
    items: list[dict[str, Any]] = []
    for slug in ordered:
        skill = by_slug.get(slug)
        if skill is None:
            continue
        info = skill_to_dict(skill)
        files = list_skill_files(skill)
        analysis = _analysis_summary(skill)
        desc = (info.get("description") or analysis or "").strip()
        items.append(
            {
                "id": info["id"],
                "slug": info["slug"],
                "name": info["name"],
                "category": info["category"],
                "description": desc[:260],
                "keywords": info.get("keywords") or [],
                "files": [f["path"] for f in files[:20]],
                "analysis_text": analysis[:400],
            }
        )
    return items


def disclosed_skills_prompt_section(skills: list[dict[str, Any]]) -> str:
    """生成系统提示词中的渐进式披露索引（仅含用户本会话勾选的 Skills）。"""
    if not skills:
        return ""
    lines: list[str] = []
    for item in skills:
        file_count = len(item.get("files") or [])
        desc = item.get("description") or "无描述"
        lines.append(
            f"- `{item['slug']}` | {item['name']}（{item['category']}，{file_count} 个文件）：{desc}"
        )
    return (
        "\n## 本会话已由用户按需披露的 Skills（仅以下 Skill 对你可见；需要遵循时请调用 skill_read 读取 SKILL.md 及参考文件）\n"
        + "\n".join(lines)
        + "\n"
    )


def _score_skill(query: str, item: dict[str, Any]) -> int:
    lowered = (query or "").strip().lower()
    if not lowered:
        return 10
    haystack = " ".join(
        [
            str(item.get("slug") or ""),
            str(item.get("name") or ""),
            str(item.get("category") or ""),
            str(item.get("description") or ""),
            " ".join(str(k) for k in (item.get("keywords") or [])),
            str(item.get("analysis_text") or ""),
        ]
    ).lower()
    score = 0
    if lowered in haystack:
        score += 30
    tokens = re.findall(r"[a-z0-9_-]+|[\u4e00-\u9fff]+", lowered)
    for token in tokens:
        if token in haystack:
            score += 10
        elif len(token) >= 2:
            for idx in range(len(token) - 1):
                if token[idx : idx + 2] in haystack:
                    score += 3
    return score


def fuzzy_search_disclosed_skills(
    db: Session,
    permissions: set[str],
    allowed_slugs: set[str],
    query: str,
    *,
    category: str = "",
    limit: int = 8,
) -> list[dict[str, Any]]:
    """仅在用户当前会话已披露的 Skills 白名单内做中英文 2-gram 模糊检索。"""
    if not allowed_slugs:
        return []
    disclosed = resolve_disclosed_skills(db, permissions, sorted(allowed_slugs))
    cat_lower = (category or "").strip().lower()
    scored: list[tuple[int, dict[str, Any]]] = []
    for item in disclosed:
        if cat_lower and str(item.get("category") or "").lower() != cat_lower:
            continue
        score = _score_skill(query, item)
        if score > 0 or not (query or "").strip():
            scored.append((score, item))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
    return [
        {
            "id": item["id"],
            "slug": item["slug"],
            "name": item["name"],
            "category": item["category"],
            "description": item["description"],
            "keywords": item["keywords"],
            "files": item["files"],
        }
        for _score, item in scored[: max(1, min(int(limit or 8), 20))]
    ]


def read_disclosed_skill(
    db: Session,
    permissions: set[str],
    allowed_slugs: set[str],
    *,
    skill_id: int | None = None,
    slug: str = "",
    file_path: str = "",
) -> dict[str, Any]:
    """严格在用户当前会话已披露的白名单内读取 Skill 的 SKILL.md 或参考文件。"""
    if not has_permission(permissions, "skills:view"):
        raise PermissionError("当前账号没有 skills:view 权限")
    if not allowed_slugs:
        raise PermissionError("当前会话未向助手披露任何 Skill，请先在聊天栏选择要披露的 Skill")

    skill: Skill | None = None
    if slug:
        skill = db.scalar(select(Skill).where(Skill.slug == slug))
    elif skill_id:
        skill = db.get(Skill, int(skill_id))
    if skill is None:
        raise ValueError("未找到指定 Skill")
    if skill.slug not in allowed_slugs:
        raise PermissionError(
            f"Skill「{skill.slug}」未在当前会话向助手披露，请先在聊天栏勾选披露后再读取"
        )

    files = list_skill_files(skill)
    target = (file_path or "").strip()
    if not target:
        target = next(
            (item["path"] for item in files if str(item.get("path", "")).lower().endswith("skill.md")),
            files[0]["path"] if files else "",
        )
    if not target:
        raise ValueError("该 Skill 没有可读文件")
    raw_bytes, media_type = read_skill_file(skill, target)
    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        content = f"[二进制文件 {media_type}，共 {len(raw_bytes)} 字节]"
    return {
        "id": skill.id,
        "slug": skill.slug,
        "name": skill.name,
        "category": skill.category,
        "file_path": target,
        "files": [item["path"] for item in files[:25]],
        "content": content,
    }


def render_inline_skills_content(
    db: Session,
    permissions: set[str],
    slugs: list[str],
) -> str:
    """将本条消息用户显式点名挂载的 Skill 正文（SKILL.md）直接注入上下文，零额外轮次生效。"""
    if not slugs or not has_permission(permissions, "skills:view"):
        return ""
    allowed = set(normalize_skill_slugs(slugs))
    blocks: list[str] = []
    for slug in normalize_skill_slugs(slugs)[:3]:
        try:
            data = read_disclosed_skill(db, permissions, allowed, slug=slug)
        except Exception:  # noqa: BLE001
            continue
        content = str(data.get("content") or "")
        if len(content) > MAX_INLINE_SKILL_CHARS:
            content = (
                content[:MAX_INLINE_SKILL_CHARS]
                + f"\n…[正文已截断，完整文件请用 skill_read(slug=\"{slug}\") 读取]"
            )
        file_list = ", ".join(data.get("files") or [])
        blocks.append(
            f"### Skill: {data['name']} (`{slug}`)\n"
            f"附带文件：{file_list}\n"
            f"```markdown\n{content}\n```"
        )
    if not blocks:
        return ""
    return "[本条消息显式挂载的 Skill 指令，请直接遵循]\n\n" + "\n\n".join(blocks)
