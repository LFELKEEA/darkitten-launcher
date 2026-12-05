"""新的 AI 能力（诊断 / 搜索）共用的接口配置与 JSON 解析。

启动器原本有两套 AI 配置：OC 对话用 oc_ai.json，指令助手用
assistant.json 的 ai 段。诊断和搜索需要更低的温度、更长的超时，因此单独
保存到 ai_assistant.json；没有配置时自动复用已经填好的任意一套，用户不必
重新输入 Key。

API Key 只写本机，不写日志，也不随诊断上下文发送。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .config import APP_DIR
from .oc import OCConfig, OCError, chat as oc_chat, load_config as load_oc_config

CONFIG_PATH = APP_DIR / "ai_assistant.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "base_url": "https://api.openai.com/v1",
    "model": "gpt-4o-mini",
    "api_key": "",
    "temperature": 0.2,
    "timeout": 120,
}


class AIServiceError(OCError):
    pass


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
    handle, temp_name = tempfile.mkstemp(
        prefix=path.stem + "-", suffix=".json", dir=str(path.parent)
    )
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


def _from_dict(data: dict[str, Any] | None) -> OCConfig:
    merged = dict(DEFAULT_CONFIG)
    if isinstance(data, dict):
        merged.update({k: v for k, v in data.items() if k in DEFAULT_CONFIG})
    return OCConfig.from_dict(merged)


def _fallback_configs() -> list[OCConfig]:
    result: list[OCConfig] = []
    try:
        result.append(load_oc_config())
    except Exception:
        pass
    try:
        from .game_assistant import load_assistant_settings

        settings = load_assistant_settings()
        ai = settings.get("ai")
        if isinstance(ai, dict):
            result.append(_from_dict(ai))
    except Exception:
        pass
    return result


def load_ai_config() -> OCConfig:
    """读取诊断/搜索专用配置，未配置时复用已有接口。"""
    data = _read_json(CONFIG_PATH)
    local = _from_dict(data)
    if str(data.get("api_key") or "").strip():
        return local
    for candidate in _fallback_configs():
        if candidate.ready:
            return OCConfig(
                base_url=candidate.base_url,
                model=candidate.model,
                api_key=candidate.api_key,
                temperature=float(DEFAULT_CONFIG["temperature"]),
                timeout=max(int(DEFAULT_CONFIG["timeout"]), int(candidate.timeout)),
            )
    return local


def save_ai_config(config: OCConfig) -> None:
    _write_json(
        CONFIG_PATH,
        {
            "base_url": config.base_url,
            "model": config.model,
            "api_key": config.api_key,
            "temperature": 0.2,
            "timeout": max(30, min(300, int(config.timeout))),
        },
    )


def ai_ready(config: OCConfig | None = None) -> bool:
    return bool((config or load_ai_config()).ready)


def chat(
    config: OCConfig,
    messages: list[dict[str, str]],
    *,
    max_chars: int = 16000,
) -> str:
    return oc_chat(config, messages, max_chars=max_chars)


def _strip_fence(text: str) -> str:
    raw = str(text or "").strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    return raw


def _loads_object(raw: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    # 有些模型会在 JSON 前后加一句“好的，以下是结果”。
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    snippet = raw[start : end + 1]
    try:
        value = json.loads(snippet)
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    # 容忍尾逗号，这是模型最常见的小毛病。
    cleaned = _remove_trailing_commas(snippet)
    try:
        value = json.loads(cleaned)
        if isinstance(value, dict):
            return value
    except ValueError:
        return None
    return None


def _remove_trailing_commas(text: str) -> str:
    out: list[str] = []
    in_string = False
    escape = False
    index = 0
    while index < len(text):
        char = text[index]
        if in_string:
            out.append(char)
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if char == ",":
            look = index + 1
            while look < len(text) and text[look] in " \t\r\n":
                look += 1
            if look < len(text) and text[look] in "}]":
                index += 1
                continue
        out.append(char)
        index += 1
    return "".join(out)


def parse_json_reply(text: str) -> dict[str, Any]:
    raw = _strip_fence(text)
    result = _loads_object(raw)
    if result is None:
        raise AIServiceError(
            "AI 返回的不是可解析的 JSON，请重试或换一个模型。"
            f"（前 200 字：{raw[:200]}）"
        )
    return result


def text_list(value: Any, *, limit: int = 20, max_length: int = 120) -> list[str]:
    """把模型给的字符串/列表整理成去重、限长的列表。"""
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, list):
        items = value
    else:
        return []
    result: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        text = " ".join(text.split())[:max_length]
        if text not in result:
            result.append(text)
        if len(result) >= max(1, int(limit)):
            break
    return result
