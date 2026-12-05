"""AI 搜索：把一句中文功能描述变成 Modrinth 检索词，再翻译成推荐理由。

分两步调用模型：

1. 规划：输出 2-4 个英文检索词，避免把整句中文直接丢给 Modrinth；
2. 复排：把候选列表交给模型，返回中文推荐理由和顺序。

任何一步失败都退回本地结果，不让“AI 不可用”把搜索功能一起带走。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .ai_service import AIServiceError, chat, parse_json_reply, text_list


@dataclass
class SearchPlan:
    queries: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    summary: str = ""

    @property
    def note(self) -> str:
        if self.summary:
            return self.summary
        if self.queries:
            return "检索词：" + " / ".join(self.queries)
        return ""


@dataclass
class SearchCandidate:
    hit: dict[str, Any]
    reason: str = ""


PLAN_PROMPT = (
    "你是 Minecraft 模组检索助手。用户会用中文描述想要的功能，你需要把它"
    "转换成适合在 Modrinth 搜索的英文关键词。\n"
    "只输出一个 JSON 对象，不要 Markdown：\n"
    '{"queries":["2-4 个英文检索词，每个 1-5 个单词"],'
    '"keywords":["可选的功能关键词"],"summary":"一句话说明你理解的需求"}\n'
    "规则：\n"
    "1. 检索词描述功能本身，不要带 Minecraft、mod、plugin、Fabric、Forge、"
    "版本号这些词；\n"
    "2. 优先使用 Modrinth 上常见的英文说法，例如 minimap、questing、"
    "performance、storage、backpack、worldgen；\n"
    "3. 用户明确点名某个 Mod 时，把名字放进检索词；\n"
    "4. 不要推荐具体项目，不要编造项目名。"
)

RANK_PROMPT = (
    "你是 Minecraft 模组推荐助手。下面是用户在 Modrinth 的搜索结果。"
    "请根据用户的功能描述挑出最相关的项目，并给每条写一句中文推荐理由。\n"
    "只输出一个 JSON 对象，不要 Markdown：\n"
    '{"picks":[{"index":候选序号,"reason":"中文推荐理由，1-2 句"}]}\n'
    "规则：只从给定候选里选；按相关性从高到低排序；最多 12 条；"
    "不要编造候选以外的项目；理由要说明它如何满足用户需求，不要只复述标题。"
)


def _target_text(kind: str, game_version: str, loader: str) -> str:
    label = {
        "plugin": "服务端插件",
        "server_mod": "服务端 Mod",
        "mod": "客户端 Mod",
    }.get(kind, "Mod")
    parts = [f"目标类型：{label}"]
    if game_version:
        parts.append(f"Minecraft {game_version}")
    if loader:
        parts.append(f"加载器/服务端：{loader}")
    return "；".join(parts)


def build_plan_messages(
    description: str,
    *,
    kind: str,
    game_version: str,
    loader: str,
) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": PLAN_PROMPT},
        {
            "role": "user",
            "content": (
                f"{_target_text(kind, game_version, loader)}。\n"
                f"用户想要的功能：{description.strip()}"
            ),
        },
    ]


def parse_plan(text: str) -> SearchPlan:
    data = parse_json_reply(text)
    queries = text_list(data.get("queries"), limit=4, max_length=60)
    keywords = text_list(data.get("keywords"), limit=8, max_length=40)
    summary = str(data.get("summary") or "").strip()[:300]
    return SearchPlan(queries=queries, keywords=keywords, summary=summary)


def search_candidates(
    plan: SearchPlan,
    *,
    kind: str,
    game_version: str,
    loader: str,
    per_query: int = 8,
    limit: int = 24,
) -> list[SearchCandidate]:
    from . import modrinth

    queries = list(plan.queries)
    if not queries and plan.keywords:
        queries = [" ".join(plan.keywords[:3])]
    if not queries:
        return []
    result: list[SearchCandidate] = []
    seen: set[str] = set()
    for query in queries:
        try:
            if kind == "plugin":
                data = modrinth.search_server_addons(
                    query,
                    server_type=loader,
                    game_version=game_version,
                    limit=per_query,
                )
            else:
                data = modrinth.search_mods(
                    query,
                    loader=loader,
                    game_version=game_version,
                    limit=per_query,
                    project_type="mod",
                )
        except Exception:
            continue
        hits = data.get("hits") if isinstance(data, dict) else None
        if not isinstance(hits, list):
            continue
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            key = str(
                hit.get("project_id") or hit.get("slug") or hit.get("title") or ""
            ).lower()
            if not key or key in seen:
                continue
            seen.add(key)
            result.append(SearchCandidate(hit=dict(hit)))
            if len(result) >= limit:
                return result
    return result


def build_rank_messages(
    description: str,
    candidates: list[SearchCandidate],
    *,
    kind: str,
    game_version: str,
    loader: str,
) -> list[dict[str, str]]:
    lines = [
        _target_text(kind, game_version, loader),
        f"用户需求：{description.strip()}",
        "候选：",
    ]
    for index, candidate in enumerate(candidates[:20], start=1):
        hit = candidate.hit
        title = str(hit.get("title") or hit.get("slug") or "").strip()
        summary = str(hit.get("description") or "").strip().replace("\n", " ")[:220]
        categories = "、".join(
            str(item) for item in (hit.get("categories") or [])[:4] if item
        )
        downloads = hit.get("downloads") or 0
        lines.append(
            f"{index}. {title} | 说明：{summary} | 分类：{categories} | 下载：{downloads}"
        )
    return [
        {"role": "system", "content": RANK_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


def apply_rank(candidates: list[SearchCandidate], text: str) -> list[SearchCandidate]:
    data = parse_json_reply(text)
    picks = data.get("picks")
    if not isinstance(picks, list):
        return candidates
    by_index: dict[int, tuple[str, int]] = {}
    for order, entry in enumerate(picks):
        if not isinstance(entry, dict):
            continue
        try:
            index = int(entry.get("index") or 0)
        except (TypeError, ValueError):
            continue
        if not 1 <= index <= len(candidates):
            continue
        reason = str(entry.get("reason") or "").strip()[:300]
        if index not in by_index:
            by_index[index] = (reason, order)
    if not by_index:
        return candidates
    ordered = sorted(
        by_index.items(), key=lambda item: item[1][1]
    )
    result: list[SearchCandidate] = []
    used: set[int] = set()
    for index, (reason, _order) in ordered:
        candidate = candidates[index - 1]
        candidate.reason = reason
        result.append(candidate)
        used.add(index)
    for index, candidate in enumerate(candidates, start=1):
        if index not in used:
            result.append(candidate)
    return result


def search_with_ai(
    config,
    description: str,
    *,
    kind: str,
    game_version: str,
    loader: str,
) -> tuple[SearchPlan, list[SearchCandidate], list[str]]:
    """返回（检索计划，候选，警告）。模型失败时仍返回本地搜索结果。"""
    warnings: list[str] = []
    plan = SearchPlan(queries=[description.strip()])
    try:
        text = chat(
            config,
            build_plan_messages(
                description,
                kind=kind,
                game_version=game_version,
                loader=loader,
            ),
            max_chars=4000,
        )
        plan = parse_plan(text)
    except Exception as exc:
        warnings.append(f"AI 检索词生成失败，已直接用描述搜索：{exc}")
    if not plan.queries:
        plan = SearchPlan(queries=[description.strip()])

    candidates = search_candidates(
        plan,
        kind=kind,
        game_version=game_version,
        loader=loader,
    )
    if not candidates:
        fallback = SearchPlan(queries=[description.strip()])
        candidates = search_candidates(
            fallback,
            kind=kind,
            game_version=game_version,
            loader=loader,
        )
        if candidates:
            plan = fallback
    if not candidates:
        return plan, [], warnings
    try:
        text = chat(
            config,
            build_rank_messages(
                description,
                candidates,
                kind=kind,
                game_version=game_version,
                loader=loader,
            ),
            max_chars=8000,
        )
        candidates = apply_rank(candidates, text)
    except Exception as exc:
        warnings.append(f"AI 推荐理由生成失败，已按下载量排序：{exc}")
    return plan, candidates, warnings


def search_without_ai(
    description: str,
    *,
    kind: str,
    game_version: str,
    loader: str,
) -> tuple[SearchPlan, list[SearchCandidate]]:
    plan = SearchPlan(queries=[description.strip()])
    return plan, search_candidates(
        plan,
        kind=kind,
        game_version=game_version,
        loader=loader,
    )
