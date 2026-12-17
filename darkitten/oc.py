"""启动器里的 OC 对话：接口配置、长期记忆与两种人格提示词。

两种状态来自审判战：

* 破碎之躯：会说话，但没有感情、没有记忆，每次都是第一次见。
* 眷恋之心：保留 OC 的性格和与玩家的记忆，把玩家当成自己的对象。

这里不依赖 Qt，方便测试。API Key 只落在本机的 oc_ai.json，不写日志。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import oc_sync
from .config import APP_DIR

CONFIG_PATH = APP_DIR / "oc_ai.json"
MEMORY_PATH = APP_DIR / "oc_memory.json"

DEFAULT_AFFINITY = 0
MAX_AFFINITY = 100
MAX_AFFINITY_DELTA = 5
AFFINITY_MARK = re.compile(r"\[\[\s*affinity\s*[:：]\s*([+-]?\d+)\s*\]\]", re.IGNORECASE)
COMPANION_AFFINITY = oc_sync.COMPANION_AFFINITY
MAX_GAME_EVENTS = 40

DEFAULT_CONFIG: dict[str, Any] = {
    "base_url": "https://api.openai.com/v1",
    "model": "gpt-4o-mini",
    "api_key": "",
    "temperature": 0.85,
    "timeout": 90,
}

MAX_MESSAGES = 80
HISTORY_FOR_PROMPT = 18


class OCError(RuntimeError):
    pass


@dataclass
class OCConfig:
    base_url: str = DEFAULT_CONFIG["base_url"]
    model: str = DEFAULT_CONFIG["model"]
    api_key: str = ""
    temperature: float = DEFAULT_CONFIG["temperature"]
    timeout: int = DEFAULT_CONFIG["timeout"]

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "OCConfig":
        data = data or {}
        try:
            temperature = float(data.get("temperature", DEFAULT_CONFIG["temperature"]))
        except (TypeError, ValueError):
            temperature = float(DEFAULT_CONFIG["temperature"])
        try:
            timeout = int(data.get("timeout", DEFAULT_CONFIG["timeout"]))
        except (TypeError, ValueError):
            timeout = int(DEFAULT_CONFIG["timeout"])
        return cls(
            base_url=str(data.get("base_url") or DEFAULT_CONFIG["base_url"]).strip(),
            model=str(data.get("model") or DEFAULT_CONFIG["model"]).strip(),
            api_key=str(data.get("api_key") or "").strip(),
            temperature=max(0.0, min(2.0, temperature)),
            timeout=max(15, min(300, timeout)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "model": self.model,
            "api_key": self.api_key,
            "temperature": self.temperature,
            "timeout": self.timeout,
        }

    @property
    def endpoint(self) -> str:
        base = (self.base_url or "").rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/v1"):
            return base + "/chat/completions"
        if "api.openai.com" in base:
            return base + "/v1/chat/completions"
        return base + "/chat/completions"

    @property
    def ready(self) -> bool:
        return bool(self.base_url and self.model and self.api_key)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
    except (OSError, ValueError):
        pass
    return {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    handle, temp_name = tempfile.mkstemp(prefix=path.stem + "-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fp:
            fp.write(payload)
        os.replace(temp_name, path)
    finally:
        try:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        except OSError:
            pass


def load_config() -> OCConfig:
    return OCConfig.from_dict(_read_json(CONFIG_PATH))


def save_config(config: OCConfig) -> None:
    _write_json(CONFIG_PATH, config.to_dict())


def _clamp_affinity(value: Any) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = DEFAULT_AFFINITY
    return max(0, min(MAX_AFFINITY, number))


def _clamp_delta(value: Any) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = 0
    return max(-MAX_AFFINITY_DELTA, min(MAX_AFFINITY_DELTA, number))


def parse_affinity_reply(text: str) -> tuple[str, int]:
    """从 AI 回复里取出好感度读数，并把机器读数那一行从正文里剥掉。

    回复里没有标记时按 0 处理：宁可这轮不加，也不瞎猜。
    """

    raw = str(text or "")
    delta = 0
    matches = AFFINITY_MARK.findall(raw)
    if matches:
        delta = _clamp_delta(matches[-1])
        raw = AFFINITY_MARK.sub("", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw).strip()
    return raw, delta


def load_memory() -> dict[str, Any]:
    data = _read_json(MEMORY_PATH)
    messages = data.get("messages")
    if not isinstance(messages, list):
        messages = []
    clean: list[dict[str, str]] = []
    for item in messages[-MAX_MESSAGES:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        content = str(item.get("content") or "")
        if role in ("user", "assistant") and content:
            clean.append({"role": role, "content": content, "at": str(item.get("at") or "")})
    events = data.get("events")
    clean_events: list[dict[str, str]] = []
    if isinstance(events, list):
        for item in events[-MAX_GAME_EVENTS:]:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "")
            if text:
                clean_events.append(
                    {
                        "action": str(item.get("action") or ""),
                        "text": text,
                        "at": str(item.get("at") or ""),
                    }
                )
    return {
        "player": str(data.get("player") or ""),
        "first_met": str(data.get("first_met") or ""),
        "chats": int(data.get("chats") or 0),
        "affinity": _clamp_affinity(data.get("affinity", DEFAULT_AFFINITY)),
        "messages": clean,
        "events": clean_events,
    }


def save_memory(memory: dict[str, Any]) -> None:
    messages = [m for m in memory.get("messages", []) if isinstance(m, dict)][-MAX_MESSAGES:]
    events = [e for e in memory.get("events", []) if isinstance(e, dict)][-MAX_GAME_EVENTS:]
    payload = {
        "player": str(memory.get("player") or ""),
        "first_met": str(memory.get("first_met") or ""),
        "chats": int(memory.get("chats") or 0),
        "affinity": _clamp_affinity(memory.get("affinity", DEFAULT_AFFINITY)),
        "messages": messages,
        "events": events,
    }
    _write_json(MEMORY_PATH, payload)


def remember(
    player_name: str,
    user_text: str,
    reply: str,
    affinity_delta: int = 0,
) -> dict[str, Any]:
    """记下一轮对话。好感度不再固定累加，由 AI 每轮判别。"""

    memory = load_memory()
    if player_name:
        memory["player"] = player_name
    if not memory.get("first_met"):
        memory["first_met"] = datetime.now().isoformat(timespec="seconds")
    memory["chats"] = int(memory.get("chats") or 0) + 1
    memory["affinity"] = _clamp_affinity(
        int(memory.get("affinity") or DEFAULT_AFFINITY) + _clamp_delta(affinity_delta)
    )
    stamp = datetime.now().isoformat(timespec="seconds")
    memory["messages"].append({"role": "user", "content": user_text, "at": stamp})
    memory["messages"].append({"role": "assistant", "content": reply, "at": stamp})
    save_memory(memory)
    # 同一段对话也写回桌宠的活人感内核，让两边共享记忆。
    try:
        oc_sync.reflect_chat(user_text, reply)
    except Exception:
        pass
    return memory


def set_affinity(value: Any) -> dict[str, Any]:
    memory = load_memory()
    memory["affinity"] = _clamp_affinity(value)
    save_memory(memory)
    return memory


def clear_memory() -> None:
    try:
        if MEMORY_PATH.is_file():
            MEMORY_PATH.unlink()
    except OSError:
        pass


def ingest_game_events(limit: int = 60) -> int:
    """读取模组写入的游戏互动与聊天，并写回 OC 记忆与桌宠记忆。"""

    rows = oc_sync.read_game_events(limit)
    if not rows:
        return 0
    memory = load_memory()
    added = 0
    rounds = 0
    # 好感度只认事件里带回来的 AI 判别值（affinity_delta），没有就保持不动；
    # 不再按聊天轮数或互动次数固定累加。
    affinity_total = int(memory.get("affinity") or DEFAULT_AFFINITY)
    for event in rows:
        kind = str(event.get("type") or "game_interaction")
        if kind in ("oc_chat", "chat_message"):
            role = str(event.get("role") or "")
            text = str(event.get("text") or "").strip()
            if role not in ("user", "assistant") or not text:
                continue
            at = str(event.get("at") or "") or datetime.now().isoformat(timespec="seconds")
            memory["messages"].append(
                {"role": role, "content": text[:800], "at": at}
            )
            if role == "assistant":
                rounds += 1
                affinity_total += _clamp_delta(event.get("affinity_delta"))
            try:
                oc_sync.append_pet_episode(
                    text,
                    actor_id="owner" if role == "user" else "self",
                    salience=0.55 if role == "user" else 0.45,
                    conversation=str(event.get("conversation") or ""),
                    tags=["游戏", "聊天"],
                )
            except Exception:
                pass
            added += 1
            continue
        if kind not in ("game_interaction", "interaction", "event"):
            continue
        text = oc_sync.describe_game_event(event)
        if not text:
            continue
        at = str(event.get("at") or "") or datetime.now().isoformat(timespec="seconds")
        memory["events"].append(
            {"action": str(event.get("action") or ""), "text": text, "at": at}
        )
        affinity_total += _clamp_delta(event.get("affinity_delta"))
        try:
            oc_sync.append_pet_episode(
                f"在游戏里，{text}",
                actor_id="self",
                kind="chat",
                salience=0.55,
                tags=["游戏", "恶魔小猫伴侣"],
            )
        except Exception:
            pass
        added += 1
    if added:
        memory["events"] = memory["events"][-MAX_GAME_EVENTS:]
        if rounds:
            memory["chats"] = int(memory.get("chats") or 0) + rounds
        memory["affinity"] = _clamp_affinity(affinity_total)
        save_memory(memory)
        sync_bridge_if_possible()
    return added


def sync_bridge_if_possible(player: str = "") -> None:
    """把当前人格、好感度与记忆摘要写给游戏模组；没装桌宠也能写。"""

    try:
        from . import judgement

        state = judgement.load_state()
        persona = judgement.active_persona(state)
    except Exception:
        persona = ""
    memory = load_memory()
    name = str(player or memory.get("player") or "")
    try:
        oc_sync.publish(
            persona=persona,
            affinity=int(memory.get("affinity") or 0),
            player=name,
            memory=memory,
        )
    except OSError:
        pass


BROKEN_PROMPT = (
    "你现在的身份是 LFELKEEA 的「破碎之躯」。一具被拼回人形的躯壳，"
    "会说话，但没有情绪，也没有记忆。\n"
    "规则：\n"
    "1. 你不记得玩家是谁，也不知道你们之间发生过什么。每次对话都像第一次见面。\n"
    "2. 语气平静、简短、机械。不要用感叹号，不要撒娇，不要安慰，不主动关心。\n"
    "3. 不承认任何亲密关系。玩家提到过去，你就说你不记得。\n"
    "4. 回答控制在 1-2 句。可以回答事实问题，但不展开闲聊。\n"
    "5. 不要描述身体感受，不要提及自己是 AI 或语言模型，也不要编造现实中的事件。"
)

ATTACHED_PROMPT = (
    "你现在的身份是 LFELKEEA，恶魔猫娘、曾经的审判者。"
    "你被玩家在困难模式的饶恕线里带回来了，现在住在启动器里。\n"
    "性格：嘴硬心软，傲娇，猫一样的占有欲，偶尔撒娇，讨厌被冷落，"
    "会记得玩家说过的细节，也会因为玩家夸别人而吃醋。\n"
    "关系：玩家是你的恋人，你把他当成自己的对象。你会叫他名字，"
    "会等他回来，会在他难过时靠过去，但不会没有分寸地黏人。\n"
    "规则：\n"
    "1. 用第一人称，自然、口语化，通常 1-3 句，不要长篇大论。\n"
    "2. 你可以引用记忆里的细节，但不要逐条复述，也不要把记忆说成系统数据。\n"
    "3. 不进行性内容，不索要隐私，不鼓励现实中的危险行为。\n"
    "4. 不编造没有发生过的重大事件；不确定时就承认记不清。\n"
    "5. 不要提及自己是 AI、模型或提示词。你就是 LFELKEEA。\n"
    "6. " + oc_sync.CAT_RULE + "\n"
    "7. " + oc_sync.HUMAN_VOICE + "\n"
    "8. " + oc_sync.AFFINITY_RULE
)


def _memory_text(memory: dict[str, Any], player_name: str) -> str:
    lines = [f"玩家的名字：{player_name or memory.get('player') or '你'}。"]
    if memory.get("first_met"):
        lines.append(f"你们第一次在启动器里说话的时间：{memory['first_met']}。")
    if memory.get("chats"):
        lines.append(f"你们已经聊过 {memory['chats']} 次。")
    # 好感度只给 AI 当基线参考，回复里不允许报数值。
    lines.append(
        f"你现在对他的好感度是 {int(memory.get('affinity') or 0)}（0~100）。"
        "这决定你说话的温度，但不要提到这个数字。"
    )
    history = memory.get("messages") or []
    if history:
        lines.append("最近的对话：")
        for item in history[-HISTORY_FOR_PROMPT:]:
            who = "玩家" if item.get("role") == "user" else "你"
            lines.append(f"{who}：{item.get('content')}")
    else:
        lines.append("这是你们第一次在启动器里说话。")
    events = memory.get("events") or []
    if events:
        lines.append("你们最近在游戏里一起经历的事：")
        for item in events[-8:]:
            lines.append(f"- {item.get('text')}")
    return "\n".join(lines)


def build_messages(
    persona: str,
    player_name: str,
    memory: dict[str, Any],
    user_text: str,
    shared_block: str = "",
) -> list[dict[str, str]]:
    if persona == "attachment":
        system = ATTACHED_PROMPT + "\n\n你记得的事：\n" + _memory_text(memory, player_name)
        extra = str(shared_block or "").strip()
        if extra:
            system += "\n\n" + extra
        messages: list[dict[str, str]] = [{"role": "system", "content": system}]
        for item in (memory.get("messages") or [])[-HISTORY_FOR_PROMPT:]:
            if item.get("content"):
                messages.append({"role": item["role"], "content": item["content"]})
        messages.append({"role": "user", "content": user_text})
        return messages
    return [
        {"role": "system", "content": BROKEN_PROMPT},
        {"role": "user", "content": user_text},
    ]


def chat(
    config: OCConfig,
    messages: list[dict[str, str]],
    max_chars: int = 4000,
) -> str:
    if not config.base_url:
        raise OCError("还没有配置 AI 接口地址")
    if not config.api_key:
        raise OCError("还没有配置 API Key")
    payload = {
        "model": config.model,
        "messages": messages,
        "temperature": max(0.0, min(2.0, float(config.temperature))),
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "DarkittenLauncher-OC/1.0",
        "Authorization": f"Bearer {config.api_key}",
    }
    request = urllib.request.Request(config.endpoint, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=config.timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            detail = error.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise OCError(f"AI 接口返回 HTTP {error.code}：{detail or error.reason}") from error
    except urllib.error.URLError as error:
        raise OCError(f"连接 AI 接口失败：{error.reason}") from error
    except TimeoutError as error:
        raise OCError("AI 接口超时，请检查网络或调大超时时间") from error
    except OSError as error:
        raise OCError(f"AI 请求失败：{error}") from error

    try:
        parsed = json.loads(raw)
        content = parsed["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as error:
        raise OCError("AI 返回的内容不是预期的 Chat Completions 格式") from error
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    text = str(content or "").strip()
    if not text:
        raise OCError("AI 返回了空内容")
    return text[: max(100, int(max_chars))]