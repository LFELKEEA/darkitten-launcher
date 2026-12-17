"""启动器 OC 与桌宠、游戏之间的同步桥。

* 桌宠的活人感内核（alive_core 插件）会把人格与长期记忆导出到
  ``pet/<ID>/data/plugins/.state/lfelkeea.alive_core/export/``，这里读取
  它们，附加到「眷恋之心」的人格提示词里，两个端的她就是同一个人。
* 启动器里的对话按 alive_core 的收件箱格式写进 ``inbox.jsonl``，桌宠
  会把它们当成真实经历记住，并在自己的成长段里沉淀。
* 同时把当前人格、好感度、人格与记忆摘要写进 ``oc_bridge.json``，供
  游戏内的「恶魔小猫伴侣」模组读取；模组把游戏互动追加到
  ``oc_game_events.jsonl``，启动器读取后写回 OC 记忆。
* 找不到桌宠或模组时全部安静降级，不影响原有 OC 对话。

所有文件都只在本机读写，不做任何网络上传。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import APP_DIR

BRIDGE_PATH = APP_DIR / "oc_bridge.json"
GAME_EVENTS_PATH = APP_DIR / "oc_game_events.jsonl"
GAME_CURSOR_PATH = APP_DIR / "oc_game_events.cursor.json"
PET_STATE_GLOB = "*/data/plugins/.state/lfelkeea.alive_core"
COMPANION_AFFINITY = 80

# 启动器 OC、桌宠、游戏模组共用的一套说话规则。桌宠的活人感内核导出了
# 自己的 voice/rules 就用它的，没有导出或没有装桌宠时用下面这份兜底。
CAT_RULE = (
    "你是猫娘，说话带猫的口癖：每次回复至少自然地带一个「喵」，一般放在句尾，"
    "不要连成一串「喵喵喵」，也不要把每句都硬塞一个。"
)
HUMAN_VOICE = (
    "像真人一样说话：日常一两句，长短不齐；不总结对方的话，不列点，不写小标题，"
    "不用「首先/其次/总之/希望对你有帮助」。不客服腔：不说「我理解你的感受」"
    "「听起来你……」「真的很不容易」「有什么可以帮你」。不主动声明自己是 AI、模型或程序，"
    "也不解释自己怎么想、怎么记。可以停顿、省略、改口，但别每句都加「嗯」「呢」「啦」；"
    "少用感叹号。记得的事像顺口提起，别写「根据我的记忆」「你之前说过（原话）」。"
)
# 好感度由 AI 判别：回复最后带一行机器读数，三端统一解析。
# 启动器、桌宠、模组都从共享规则里拿到这一条，格式保持一致。
AFFINITY_RULE = (
    "好感度：读完玩家这句话，判断它让你更亲近还是更疏远，然后在回复的最后单独一行写"
    "[[affinity:+N]]（N 是 0 到 5 的整数）。正常闲聊 +1~+2，让你开心 +3~+5，"
    "被冒犯或冷落写负数 -3~-5，没感觉写 0。这一行是给系统读的，"
    "不要在正文里提到它，也不要向玩家解释或报出具体数值。"
)
STYLE_FALLBACK = [CAT_RULE, HUMAN_VOICE]

GAME_ACTIONS = {
    "spawn": "来到主人身边",
    "pat": "和主人贴贴",
    "hug": "抱住主人",
    "chat": "和主人聊天",
    "protect": "保护了主人",
    "gift": "送给主人小礼物",
    "feed": "给主人投喂",
    "follow": "跟着主人",
    "respawn": "重新回到主人身边",
    "sleep": "在主人旁边睡着",
}

_CHINESE_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")
_WORD_RUN = re.compile(r"[a-zA-Z0-9_]{3,}")


def _read_json(path: Path, default: Any) -> Any:
    try:
        if path.is_file():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            return loaded
    except (OSError, ValueError):
        pass
    return default


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    handle, temp_name = tempfile.mkstemp(
        prefix=path.stem + "-", suffix=".json", dir=str(path.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fp:
            fp.write(text)
        os.replace(temp_name, path)
    finally:
        try:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        except OSError:
            pass


def pet_state_dir() -> Path | None:
    """找到桌宠活人感内核的状态目录；没装就返回 None。"""

    override = os.environ.get("DARKITTEN_PET_STATE", "").strip()
    if override:
        path = Path(override)
        if path.is_dir():
            return path
    try:
        candidates = sorted((APP_DIR / "pet").glob(PET_STATE_GLOB))
    except OSError:
        return None
    for path in candidates:
        if path.is_dir():
            return path
    return None


def pet_available() -> bool:
    return pet_state_dir() is not None


# ----------------------------------------------------------------------
# 桌宠 -> 启动器：人格与记忆


def _clip(text: str, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def load_personality() -> dict[str, str]:
    state = pet_state_dir()
    if state is None:
        return {}
    data = _read_json(state / "export" / "context.json", {})
    personality: dict[str, str] = {}
    if isinstance(data, dict):
        personality = {
            "name": _clip(data.get("name") or "", 40),
            "core": _clip(data.get("core") or "", 1600),
            "growth": _clip(data.get("growth") or "", 1000),
        }
        affect = data.get("state")
        if isinstance(affect, dict):
            personality["mood"] = _clip(affect.get("label") or "", 40)
    if not personality.get("core"):
        for name in ("core.md", "persona.md"):
            try:
                text = (state / name).read_text(encoding="utf-8")
            except OSError:
                continue
            if text.strip():
                personality["core"] = _clip(text, 1600)
                break
    return {key: value for key, value in personality.items() if value}


def load_memories(limit: int = 24) -> list[dict[str, Any]]:
    state = pet_state_dir()
    if state is None:
        return []
    data = _read_json(state / "export" / "memories.json", {})
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text = _clip(item.get("text") or "", 240)
        if not text:
            continue
        try:
            confidence = max(0.0, min(1.0, float(item.get("confidence") or 0.5)))
        except (TypeError, ValueError):
            confidence = 0.5
        try:
            weight = max(0.0, float(item.get("weight") or 0.0))
        except (TypeError, ValueError):
            weight = 0.0
        rows.append(
            {
                "text": text,
                "kind": str(item.get("kind") or ""),
                "confidence": confidence,
                "weight": weight,
                "updated_at": item.get("updated_at") or 0,
            }
        )
    rows.sort(
        key=lambda row: (row["weight"] * max(0.2, row["confidence"]), row["updated_at"]),
        reverse=True,
    )
    return rows[: max(1, int(limit))]


def load_style() -> dict[str, list[str]]:
    """读取桌宠活人感内核导出的说话规则。"""

    state = pet_state_dir()
    if state is None:
        return {}
    data = _read_json(state / "export" / "context.json", {})
    style: dict[str, list[str]] = {}
    if isinstance(data, dict):
        for key in ("voice", "rules"):
            raw = data.get(key)
            if not isinstance(raw, list):
                continue
            items = [_clip(item, 240) for item in raw if str(item or "").strip()]
            if items:
                style[key] = items[:12]
    return style


def shared_style() -> dict[str, list[str]]:
    """返回三端共用的一套说话规则；喵口癖永远在里面。"""

    style = load_style()
    voice = list(style.get("voice") or [])
    rules = list(style.get("rules") or [])
    joined = "\n".join(voice + rules)
    if "喵" not in joined:
        voice.insert(0, CAT_RULE)
    if "像真人" not in joined and "客服腔" not in joined:
        voice.append(HUMAN_VOICE)
    if "[[affinity:" not in joined:
        rules.append(AFFINITY_RULE)
    return {"voice": voice, "rules": rules}


def load_pet_recent(limit: int = 8) -> list[dict[str, str]]:
    """桌宠自己那边最近的对话（source=pet），用来和启动器对齐上下文。"""

    state = pet_state_dir()
    if state is None:
        return []
    data = _read_json(state / "export" / "context.json", {})
    working = data.get("working") if isinstance(data, dict) else None
    rows = working.get("turns") if isinstance(working, dict) else None
    if not isinstance(rows, list):
        return []
    recent: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("source") or "") != "pet":
            continue
        role = str(row.get("role") or "")
        text = _clip(row.get("text") or "", 180)
        if role in ("user", "assistant") and text:
            recent.append(
                {"role": role, "text": text, "at": str(row.get("at") or "")}
            )
    return recent[-max(1, int(limit)):]


def _tokens(text: str) -> set[str]:
    value = str(text or "")
    tokens: set[str] = set()
    for run in _CHINESE_RUN.findall(value):
        if len(run) <= 2:
            tokens.add(run)
        else:
            tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    for word in _WORD_RUN.findall(value.lower()):
        tokens.add(word)
    return tokens


def _memory_score(row: dict[str, Any], query: str) -> float:
    base = float(row.get("weight") or 0.0) * max(0.2, float(row.get("confidence") or 0.5))
    wanted = _tokens(query)
    if not wanted:
        return base
    have = _tokens(row.get("text") or "")
    if not have:
        return base
    overlap = len(wanted & have) / max(1, len(wanted))
    return base * (1.0 + overlap * 2.0)


def prompt_block(persona: str, query: str = "") -> str:
    """给「眷恋之心」的人格提示词追加共享人格与记忆。

    破碎之躯按设定没有记忆，这里直接返回空串。
    """

    if persona != "attachment":
        return ""
    personality = load_personality()
    memories = load_memories()
    style = shared_style()
    recent = load_pet_recent()
    if not personality and not memories and not recent:
        return ""

    lines = ["【桌宠那边共享的人格与记忆】"]
    name = personality.get("name") or ""
    lines.append(
        "桌面上的桌宠和你就是同一个人。"
        + (f"她在桌宠里的名字是「{name}」。" if name else "")
        + "你们共享同一份人格、记忆和说话方式。"
    )
    if personality.get("core"):
        lines.append("你现在的人格核心：\n" + personality["core"])
    if personality.get("growth"):
        lines.append("你最近长出来的自我认识：\n" + personality["growth"])
    if personality.get("mood"):
        lines.append(f"桌宠那边的你现在的心情：{personality['mood']}。")

    if style.get("voice") or style.get("rules"):
        lines.append("【你一直以来的说话方式，和桌宠共用同一套】")
        for item in style.get("voice", []):
            lines.append(f"- {item}")
        for item in style.get("rules", []):
            lines.append(f"- {item}")

    if recent:
        lines.append("【你们在桌宠那边刚聊过】")
        for row in recent:
            who = "主人" if row["role"] == "user" else "你"
            lines.append(f"- {who}：{row['text']}")
        lines.append("接着这些话继续，不要装作没听过；但不要逐条复述。")

    if memories:
        ranked = sorted(memories, key=lambda row: _memory_score(row, query), reverse=True)[:10]
        lines.append("桌宠那边记得的事（顺口用，不要逐条复述，也不要说成系统数据）：")
        for row in ranked:
            lines.append(f"- {row['text']}")
    lines.append("这些记忆和桌宠是同一份。没记录的事就说记不清，不要编造。")

    block = "\n".join(lines)
    return block if len(block) <= 4800 else block[:4799].rstrip() + "…"


# ----------------------------------------------------------------------
# 启动器 -> 桌宠：把对话写进活人感收件箱


def append_pet_episode(
    text: str,
    *,
    actor_id: str = "owner",
    kind: str = "chat",
    salience: float = 0.5,
    conversation: str = "",
    tags: list[str] | None = None,
) -> bool:
    state = pet_state_dir()
    if state is None:
        return False
    body = _clip(text, 600)
    if not body:
        return False
    inbox = state / "inbox.jsonl"
    try:
        if inbox.is_file() and inbox.stat().st_size > 2 * 1024 * 1024:
            return False
        row = {
            "type": "episode",
            "text": body,
            "kind": kind,
            "actor_id": actor_id,
            "subject_id": "self",
            "visibility": "private",
            "source": "launcher-oc",
            "conversation": conversation,
            "salience": max(0.1, min(0.9, salience)),
            "at": time.time(),
            "message_id": f"launcher-oc-{uuid.uuid4().hex}",
            "source_level": "statement",
            "tags": list(tags or ["启动器"]),
        }
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with open(inbox, "a", encoding="utf-8") as fp:
            fp.write(line)
        return True
    except OSError:
        return False


def reflect_chat(user_text: str, reply: str) -> None:
    """把启动器里的一问一答写回桌宠记忆。"""

    conversation = f"launcher-oc-{uuid.uuid4().hex[:12]}"
    append_pet_episode(
        user_text, actor_id="owner", salience=0.6, conversation=conversation
    )
    append_pet_episode(
        reply, actor_id="self", salience=0.45, conversation=conversation
    )


# ----------------------------------------------------------------------
# 启动器 -> 模组：共享桥文件


def publish(
    *,
    persona: str,
    affinity: int,
    player: str,
    memory: dict[str, Any],
) -> dict[str, Any]:
    """把 OC 的当前状态写给游戏模组，供实体生成和人格同步使用。"""

    personality = load_personality()
    memories = load_memories(20)
    recent: list[dict[str, str]] = []
    for item in (memory.get("messages") or [])[-12:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        content = _clip(item.get("content") or "", 300)
        if role in ("user", "assistant") and content:
            recent.append({"role": role, "text": content})

    try:
        value = max(0, min(100, int(affinity)))
    except (TypeError, ValueError):
        value = 0
    payload = {
        "version": 2,
        "source": "darkitten-launcher",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "player": str(player or memory.get("player") or ""),
        "persona": str(persona or ""),
        "affinity": value,
        "companion_unlocked": value > COMPANION_AFFINITY,
        "personality": personality,
        "style": shared_style(),
        "memories": [
            {
                "text": row["text"],
                "kind": row["kind"],
                "confidence": round(row["confidence"], 3),
            }
            for row in memories
        ],
        "recent": recent,
        "pet_recent": load_pet_recent(10),
        "events_file": GAME_EVENTS_PATH.name,
        # 模组的聊天消息按这个 type 追加到 events_file，启动器会把它当对话摄入。
        "chat_event_type": "oc_chat",
    }
    _atomic_write_json(BRIDGE_PATH, payload)
    return payload


# ----------------------------------------------------------------------
# 模组 -> 启动器：游戏互动记录


def describe_game_event(event: dict[str, Any]) -> str:
    text = _clip(event.get("text") or "", 200)
    if text:
        return text
    action = str(event.get("action") or "").strip()
    if not action:
        return "在游戏里和主人互动"
    return GAME_ACTIONS.get(action, action)


def read_game_events(limit: int = 60) -> list[dict[str, Any]]:
    try:
        size = GAME_EVENTS_PATH.stat().st_size
    except OSError:
        return []
    cursor = _read_json(GAME_CURSOR_PATH, {})
    offset = 0
    if isinstance(cursor, dict):
        try:
            offset = int(cursor.get("offset") or 0)
        except (TypeError, ValueError):
            offset = 0
    if offset < 0 or offset > size:
        offset = 0
    try:
        with open(GAME_EVENTS_PATH, "rb") as fp:
            fp.seek(offset)
            chunk = fp.read(256 * 1024)
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    consumed = 0
    for raw_line in chunk.splitlines(keepends=True):
        if not raw_line.endswith(b"\n"):
            break
        consumed += len(raw_line)
        text = raw_line.decode("utf-8", "replace").strip()
        if not text:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict):
            rows.append(data)
            if len(rows) >= max(1, int(limit)):
                break
    if consumed:
        _atomic_write_json(
            GAME_CURSOR_PATH, {"offset": offset + consumed, "updated_at": time.time()}
        )
    return rows
