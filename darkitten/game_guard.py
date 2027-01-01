"""游戏运行守护：启动前预检 + 崩溃后的自动修复。

这里不做新的界面按钮，全部挂在现有流程上：

- 启动前把明显不合理的堆内存夹到本机可用范围内，并在磁盘快满时提示；
- 游戏异常退出后记一次连续崩溃计数，正常退出自动清零；
- 崩溃分析发现“加载器不匹配 / modId 重复 / jar 损坏 / 声明冲突”这类
  可以确定的问题时，自动把对应文件移进修复备份，不需要用户再点确认；
- 同一版本连续崩溃时，下一次启动自动进入安全模式（临时禁用其余 Mod），
  游戏退出后仍按原逻辑自动恢复。

所有文件移动都走 ``mod_repair.apply_repair``，有备份、可还原；找不到
确定原因时只记录日志，不猜、不乱删。
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import APP_DIR

STATE_PATH = APP_DIR / "logs" / "game-crash-state.json"
LOG_PATH = APP_DIR / "logs" / "game-guard.log"

# 运行超过这个时间才退出，视为“玩过一阵”，不把这次异常算进连续崩溃。
STABLE_RUN_SECONDS = 180.0
SAFE_MODE_THRESHOLD = 2
MAX_AUTO_FILES = 6
MIN_FREE_MB = 1024
_MAX_TRACKED_VERSIONS = 50
# 内存不足退出后每次上调一档；自动上调不会超过这个堆上限。
OOM_STEP_MB = 1024
OOM_MAX_MB = 16384
MAX_MANUAL_MEMORY_MB = 32768



@dataclass
class AutoRepairResult:
    files: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    backup_dir: str = ""
    error: str = ""

    @property
    def changed(self) -> bool:
        return bool(self.files)

    def summary(self) -> str:
        if not self.files:
            return ""
        names = "、".join(self.files[:4])
        more = f" 等 {len(self.files)} 个" if len(self.files) > 4 else ""
        return f"已自动停用可疑 Mod：{names}{more}（可在修复备份里还原）"


def _log(message: str) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] {message}\n")
    except Exception:
        pass


def _load_state() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(state: dict) -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        # 只保留最近的一批版本，避免状态文件无限增长。
        if len(state) > _MAX_TRACKED_VERSIONS:
            ordered = sorted(
                state.items(),
                key=lambda item: float(
                    (item[1] or {}).get("when") or 0
                ),
                reverse=True,
            )
            state = dict(ordered[:_MAX_TRACKED_VERSIONS])
        temp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
        temp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temp.replace(STATE_PATH)
    except Exception:
        pass


def crash_count(version_id: str) -> int:
    entry = _load_state().get(str(version_id or "")) or {}
    try:
        return max(0, int(entry.get("count") or 0))
    except (TypeError, ValueError):
        return 0


def record_crash(version_id: str, exit_code: int, runtime_seconds: float) -> int:
    """记录一次异常退出，返回该版本当前的连续崩溃次数。"""
    version_id = str(version_id or "")
    if not version_id:
        return 0
    state = _load_state()
    entry = state.get(version_id) or {}
    try:
        count = max(0, int(entry.get("count") or 0))
    except (TypeError, ValueError):
        count = 0
    if runtime_seconds >= STABLE_RUN_SECONDS:
        # 已经稳定运行过，这次更可能是显卡、内存等偶发问题，
        # 从 1 重新计数，避免长时间游玩后的偶发崩溃触发安全模式。
        count = 0
    count += 1
    state[version_id] = {
        "count": count,
        "exit_code": int(exit_code),
        "runtime": round(float(runtime_seconds), 1),
        "when": time.time(),
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _save_state(state)
    _log(
        f"{version_id} 异常退出 code={exit_code} "
        f"运行 {runtime_seconds:.0f}s，连续第 {count} 次"
    )
    return count


def clear_crashes(version_id: str) -> None:
    version_id = str(version_id or "")
    if not version_id:
        return
    state = _load_state()
    if state.pop(version_id, None) is not None:
        _save_state(state)


def should_use_safe_mode(version_id: str) -> bool:
    return crash_count(version_id) >= SAFE_MODE_THRESHOLD


_UNKNOWN_MEMORY = -1


def _known_mb(value: int | None, probe: str) -> int:
    """返回 MB 数；明确传 0 表示真实为零，探测失败用 -1 表示未知。"""
    if value is not None:
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return _UNKNOWN_MEMORY
    try:
        from . import optimize

        detected = int(getattr(optimize, probe)() or 0)
    except Exception:
        detected = 0
    return detected if detected > 0 else _UNKNOWN_MEMORY


def clamp_memory(
    memory_mb: int,
    *,
    total_mb: int | None = None,
    available_mb: int | None = None,
) -> tuple[int, str]:
    """把堆内存夹到本机实际可用范围内，返回（实际值，提示）。"""
    try:
        requested = max(512, int(memory_mb or 0))
    except (TypeError, ValueError):
        requested = 4096
    total = _known_mb(total_mb, "system_memory_mb")
    available = _known_mb(available_mb, "available_memory_mb")
    # 给系统和其他程序留出余量；超过四分之三的设置很容易把整机拖进交换区。
    ceiling: int | None = None
    if total >= 0:
        ceiling = (
            512
            if total == 0
            else max(2048, int(total * 0.75) // 512 * 512)
        )
    if available >= 0:
        # 当前可用内存已经扣掉了正在运行的程序；这里只允许用到其中的
        # 四分之三，其余留给系统、浏览器与语音，避免游戏一开就进交换区。
        available_ceiling = max(
            512, int(available * 0.75) // 512 * 512
        )
        ceiling = (
            available_ceiling
            if ceiling is None
            else min(ceiling, available_ceiling)
        )
    if ceiling is None:
        return requested, ""
    if requested <= ceiling:
        return requested, ""
    note = (
        f"内存设置 {requested} MB 超出本机可用范围，"
        f"本次已自动调整为 {ceiling} MB"
    )
    _log(note)
    return ceiling, note


def memory_limits(total_mb: int | None = None) -> tuple[int, int]:
    """手动设置内存时的（下限，上限）；上限给系统留 2 GB 余量。"""
    total = _known_mb(total_mb, "system_memory_mb")
    if total <= 0:
        total = 16384
    ceiling = max(4096, min(MAX_MANUAL_MEMORY_MB, total - 2048))
    return 512, ceiling


def jvm_xmx_mb(text: str) -> int | None:
    """读取 JVM 参数字符串里的 -Xmx，和启动时使用同一套解析。"""
    args = _jvm_tokens(text)
    if args is None:
        return None
    try:
        from .launch import _split_memory_flags
    except Exception:
        return None
    try:
        value, _cleaned, _invalid = _split_memory_flags(args)
    except Exception:
        return None
    return value


def _jvm_tokens(text: str) -> list[str] | None:
    text = str(text or "").strip()
    if not text:
        return []
    try:
        return shlex.split(text, posix=True)
    except ValueError:
        return None


def _rewrite_jvm_xmx(text: str, target_mb: int) -> str | None:
    """把参数字符串里的 -Xmx 换成一个新值；无法安全解析时返回 None。"""
    args = _jvm_tokens(text)
    if args is None:
        return None
    try:
        from .launch import _split_memory_flags
    except Exception:
        return None
    try:
        _value, cleaned, _invalid = _split_memory_flags(args)
    except Exception:
        return None
    tokens = [str(token) for token in cleaned if str(token).strip()]
    tokens.append(f"-Xmx{max(512, int(target_mb))}M")
    return " ".join(shlex.quote(token) for token in tokens)


def _strip_jvm_memory_flags(text: str) -> str | None:
    args = _jvm_tokens(text)
    if args is None:
        return None
    try:
        from .launch import _split_memory_flags
    except Exception:
        return None
    try:
        _value, cleaned, _invalid = _split_memory_flags(args)
    except Exception:
        return None
    return " ".join(
        shlex.quote(str(token))
        for token in cleaned
        if str(token).strip()
    )


def set_version_memory(
    config: Any, version_id: str, value_mb: int | None
) -> int:
    """手动设置某个版本的内存；``None`` 表示跟随全局。

    启动时真正生效的堆是「JVM 参数里的 -Xmx > 版本内存 > 全局内存」，
    所以这里在写版本内存的同时把参数里的 -Xmx 一并改掉，避免用户改了
    输入框、启动时却仍被旧参数覆盖。

    返回设置后的实际内存（跟随全局时返回全局值），无法设置时返回 0。
    """
    version_id = str(version_id or "").strip()
    if not version_id or config is None:
        return 0
    if value_mb is None:
        try:
            config.version_memory.pop(version_id, None)
        except Exception:
            pass
        jvm_args = getattr(config, "version_jvm_args", None)
        if isinstance(jvm_args, dict) and version_id in jvm_args:
            stripped = _strip_jvm_memory_flags(str(jvm_args.get(version_id) or ""))
            if stripped is not None:
                if stripped.strip():
                    jvm_args[version_id] = stripped
                else:
                    jvm_args.pop(version_id, None)
        try:
            return int(config.memory_for(version_id) or 0)
        except Exception:
            return 0
    try:
        value = max(512, min(65536, int(value_mb)))
    except (TypeError, ValueError):
        return 0
    try:
        config.version_memory[version_id] = value
    except Exception:
        return 0
    try:
        effective = str(config.jvm_args_for(version_id) or "")
    except Exception:
        effective = ""
    if jvm_xmx_mb(effective) is not None:
        rewritten = _rewrite_jvm_xmx(effective, value)
        if rewritten is not None:
            try:
                config.version_jvm_args[version_id] = rewritten
            except Exception:
                pass
    return value


@dataclass
class MemoryBump:
    old_mb: int = 0
    new_mb: int = 0
    note: str = ""

    @property
    def applied(self) -> bool:
        return self.new_mb > self.old_mb >= 512

    def summary(self) -> str:
        if self.applied:
            return (
                f"检测到内存不足，已把分配内存从 {self.old_mb} MB "
                f"提高到 {self.new_mb} MB，下次启动生效"
            )
        return self.note


def auto_increase_memory(
    config: Any,
    version_id: str,
    *,
    step_mb: int = OOM_STEP_MB,
    total_mb: int | None = None,
    available_mb: int | None = None,
) -> MemoryBump:
    """内存不足退出后，把该版本的内存在原基础上上调一档。

    只改版本级设置，不影响其他版本；JVM 参数里的 -Xmx 会被一并改写，
    避免参数继续覆盖堆大小。已经接近本机上限时不再上调。
    """
    version_id = str(version_id or "").strip()
    if not version_id or config is None:
        return MemoryBump(note="缺少版本信息，无法调整内存")
    try:
        configured = int(config.memory_for(version_id) or 0)
    except Exception:
        configured = 0
    try:
        override = jvm_xmx_mb(str(config.jvm_args_for(version_id) or ""))
    except Exception:
        override = None
    current = override if override else configured
    if current <= 0:
        return MemoryBump(note="无法读取当前内存设置，未自动调整")
    try:
        step = max(512, int(step_mb or OOM_STEP_MB))
    except (TypeError, ValueError):
        step = OOM_STEP_MB
    target = min(OOM_MAX_MB, current + step)
    target, _note = clamp_memory(
        target, total_mb=total_mb, available_mb=available_mb
    )
    if target <= current:
        if current >= OOM_MAX_MB:
            note = f"当前已分配 {current} MB，已达到自动上调上限"
        else:
            note = (
                f"当前已分配 {current} MB，继续上调会超过本机可用内存，"
                "建议关闭其他程序或减少 Mod"
            )
        _log(f"{version_id} 内存不足，但无法继续上调：{note}")
        return MemoryBump(old_mb=current, new_mb=current, note=note)
    if override is not None:
        effective = str(config.jvm_args_for(version_id) or "")
        rewritten = _rewrite_jvm_xmx(effective, target)
        if rewritten is None:
            note = "JVM 参数里的 -Xmx 无法自动改写，请在设置页手动调整内存"
            _log(f"{version_id} 内存不足，{note}")
            return MemoryBump(old_mb=current, new_mb=current, note=note)
        try:
            config.version_jvm_args[version_id] = rewritten
        except Exception:
            pass
    # 同时写入版本内存，界面上看到的值与实际启动一致。
    try:
        config.version_memory[version_id] = target
    except Exception:
        pass
    _log(f"{version_id} 内存不足自动上调 {current} -> {target} MB")
    return MemoryBump(old_mb=current, new_mb=target)


def _is_fresh(path: Path, since: float) -> bool:
    try:
        return path.is_file() and path.stat().st_mtime >= float(since or 0) - 10
    except OSError:
        return False


def out_of_memory_after_crash(
    *,
    session_log: str | Path | None = None,
    game_dir: str | Path | None = None,
    since: float = 0.0,
) -> bool:
    """只查本次运行产生的日志与崩溃报告，避免旧日志里的 OOM 误触发。"""
    try:
        from .game_health import out_of_memory_in_text, read_log_tail
    except Exception:
        return False
    paths: list[Path] = []
    if session_log:
        try:
            path = Path(session_log)
            if path.is_file():
                paths.append(path)
        except (OSError, ValueError):
            pass
    base: Path | None = None
    if game_dir:
        try:
            base = Path(game_dir)
        except (TypeError, ValueError):
            base = None
    if base is not None:
        latest = base / "logs" / "latest.log"
        if _is_fresh(latest, since):
            paths.append(latest)
        try:
            reports = sorted(
                (base / "crash-reports").glob("crash-*.txt"),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )[:2]
        except OSError:
            reports = []
        for report in reports:
            if _is_fresh(report, since) and report not in paths:
                paths.append(report)
    for path in paths:
        if out_of_memory_in_text(read_log_tail(path)):
            return True
    return False


def disk_warning(path: Path) -> str:
    try:
        free_mb = int(shutil.disk_usage(str(path)).free // (1024 * 1024))
    except Exception:
        return ""
    # free_mb 为 0 是磁盘写满的真实状态，不能当成“未知”跳过提示。
    if free_mb < MIN_FREE_MB:
        return f"游戏所在磁盘只剩 {free_mb} MB，可能影响存档和更新"
    return ""


def auto_repair(
    mods_dir: Path, descriptors, loader: str = ""
) -> AutoRepairResult:
    """按现有修复规则自动移出可以确定的问题文件。

    只处理 ``build_repair_plan`` 能给出明确动作的项：jar 损坏、加载器
    不匹配、重复 modId、已声明且版本命中的冲突。缺前置之类需要下载的
    问题留给崩溃对话框处理。
    """
    from .mod_repair import apply_repair, build_repair_plan

    try:
        plan = build_repair_plan(
            Path(mods_dir), list(descriptors or []), loader
        )
    except Exception as exc:  # noqa: BLE001 - 自检失败不能影响界面
        return AutoRepairResult(error=str(exc))
    actions = list(plan.actions)[:MAX_AUTO_FILES]
    if not actions:
        return AutoRepairResult()
    try:
        backup = apply_repair(Path(mods_dir), actions)
    except Exception as exc:  # noqa: BLE001
        _log(f"自动修复失败：{exc}")
        return AutoRepairResult(error=str(exc))
    result = AutoRepairResult(
        files=[item.name for item in backup.files],
        reasons=[item.reason for item in backup.files],
        backup_dir=str(backup.directory),
    )
    _log(
        "自动修复：移出 "
        + "、".join(result.files)
        + (f"（备份 {backup.directory}）" if result.backup_dir else "")
    )
    return result
