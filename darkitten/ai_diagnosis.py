"""AI 诊断：把版本 / 服务端的真实状态交给模型，再把方案变成可执行动作。

原则和人工检查一致：

- 上下文只包含游戏版本、Mod/插件清单、最近日志和环境检查结果；
- API Key、账号信息、绝对路径不发给模型（路径只保留目录名）；
- 模型只能返回有限的动作类型，文件名必须真实存在于目标目录；
- 执行前由用户在界面里再次勾选确认，移动文件一律进备份。

这里不依赖 Qt，方便单测。
"""

from __future__ import annotations

import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .ai_service import AIServiceError, parse_json_reply, text_list

ProgressCallback = Callable[[int, str], None]

_MAX_ITEMS = 160
_MAX_LOG_CHARS = 18000
_MAX_ISSUES = 30
_MAX_ACTIONS = 20


@dataclass
class DiagnosisContext:
    kind: str  # game / server_plugin / server_mod
    name: str
    game_version: str
    loader: str
    target_dir: Path
    version_id: str = ""
    exit_code: int | None = None
    runtime_seconds: float = 0.0
    memory_mb: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    logs: list[tuple[str, str]] = field(default_factory=list)
    server_kind: str = ""

    @property
    def is_server(self) -> bool:
        return self.kind.startswith("server")

    @property
    def install_kind(self) -> str:
        return "plugin" if self.kind == "server_plugin" else "mod"

    @property
    def target_label(self) -> str:
        if self.kind == "server_plugin":
            return "服务端插件"
        if self.kind == "server_mod":
            return "服务端 Mod"
        return "游戏版本"

    def display_items(self) -> list[str]:
        lines: list[str] = []
        for item in self.items[:_MAX_ITEMS]:
            name = str(item.get("name") or item.get("filename") or "").strip()
            if not name:
                continue
            version = str(item.get("version") or "").strip()
            enabled = "启用" if item.get("enabled", True) else "已禁用"
            extra = f" {version}" if version else ""
            lines.append(f"- {name}{extra}（{enabled}）")
        if len(self.items) > _MAX_ITEMS:
            lines.append(f"- …另有 {len(self.items) - _MAX_ITEMS} 个")
        return lines


@dataclass
class DiagnosisAction:
    kind: str
    title: str
    detail: str = ""
    target: str = ""
    amount: int = 0

    @property
    def executable(self) -> bool:
        return self.kind in {
            "disable_file",
            "install_dependency",
            "install_plugin",
            "set_memory",
        }

    @property
    def action_label(self) -> str:
        return {
            "disable_file": "移入备份",
            "install_dependency": "补装 Mod / 前置",
            "install_plugin": "补装插件",
            "set_memory": "调整内存",
        }.get(self.kind, "手动处理")


@dataclass
class Diagnosis:
    summary: str
    causes: list[str] = field(default_factory=list)
    actions: list[DiagnosisAction] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)

    @property
    def executable_actions(self) -> list[DiagnosisAction]:
        return [item for item in self.actions if item.executable]


@dataclass
class ActionResult:
    action: DiagnosisAction
    ok: bool
    message: str


# ----------------------------------------------------------------------
# 上下文


def _issue_text(issue) -> str:
    title = str(getattr(issue, "title", "") or "").strip()
    message = str(getattr(issue, "message", "") or "").strip()
    filename = str(getattr(issue, "filename", "") or "").strip()
    severity = {"error": "错误", "warning": "警告", "info": "提示"}.get(
        str(getattr(issue, "severity", "") or ""), "提示"
    )
    text = f"[{severity}] {title}：{message}"
    if filename:
        text += f"（文件：{filename}）"
    return text


def _dedupe(texts: list[str], limit: int = _MAX_ISSUES) -> list[str]:
    result: list[str] = []
    for item in texts:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
        if len(result) >= limit:
            break
    return result


def _log_texts(paths: list[Path], *, max_files: int = 3) -> list[tuple[str, str]]:
    from .game_health import read_log_tail

    result: list[tuple[str, str]] = []
    budget = _MAX_LOG_CHARS
    for path in paths[:max_files]:
        text = read_log_tail(path)
        if not text.strip() or budget <= 0:
            continue
        if len(text) > budget:
            text = text[-budget:]
        result.append((Path(path).name, text))
        budget -= len(text)
    return result


def collect_game_context(
    *,
    mods_dir: Path,
    game_dir: Path,
    log_dir: Path,
    version_id: str,
    game_version: str,
    loader: str,
    memory_mb: int = 0,
    exit_code: int | None = None,
    runtime_seconds: float = 0.0,
) -> DiagnosisContext:
    from .game_health import client_log_paths, scan_logs
    from .mod_conflicts import scan_mod_issues
    from .mods import list_mods

    mods_dir = Path(mods_dir)
    items: list[dict[str, Any]] = []
    issues: list[str] = []
    try:
        for mod in list_mods(mods_dir):
            items.append(
                {
                    "name": mod.name,
                    "filename": mod.filename,
                    "version": mod.version,
                    "enabled": mod.enabled,
                    "loader": mod.loader,
                }
            )
    except Exception as exc:
        issues.append(f"读取 Mod 列表失败：{exc}")

    try:
        found, _descriptors = scan_mod_issues(
            mods_dir, target_loader=loader
        )
        issues.extend(_issue_text(item) for item in found)
    except Exception as exc:
        issues.append(f"扫描 Mod 声明失败：{exc}")

    log_paths = client_log_paths(Path(game_dir), Path(log_dir))
    try:
        log_issues, missing, _checked = scan_logs(log_paths)
        issues.extend(_issue_text(item) for item in log_issues)
        if missing:
            issues.append("日志显示缺少前置：" + "、".join(missing[:20]))
    except Exception:
        pass

    # 本机记录的性能表现能给诊断提供线索（比如峰值内存长期贴着上限）。
    try:
        from . import game_perf

        perf_line = game_perf.stats_line(version_id)
        if perf_line:
            issues.append("最近性能：" + perf_line)
    except Exception:
        pass

    return DiagnosisContext(
        kind="game",
        name=version_id or "当前游戏版本",
        game_version=str(game_version or ""),
        loader=str(loader or ""),
        target_dir=mods_dir,
        version_id=str(version_id or ""),
        exit_code=exit_code,
        runtime_seconds=float(runtime_seconds or 0),
        memory_mb=int(memory_mb or 0),
        items=items,
        issues=_dedupe(issues),
        logs=_log_texts(log_paths),
    )


def collect_server_context(
    info,
    *,
    exit_code: int | None = None,
    runtime_seconds: float = 0.0,
) -> DiagnosisContext:
    from .server_health import check_server_health
    from .servers import addons_dir, list_addons

    directory = addons_dir(info)
    items: list[dict[str, Any]] = []
    try:
        for addon in list_addons(info):
            items.append(
                {
                    "name": addon.name,
                    "filename": addon.filename,
                    "version": addon.version,
                    "enabled": addon.enabled,
                    "loader": addon.loader,
                }
            )
    except Exception:
        pass

    issues: list[str] = []
    logs: list[tuple[str, str]] = []
    try:
        health = check_server_health(info)
        issues.extend(_issue_text(item) for item in health.issues)
        if health.missing_plugins:
            issues.append("缺少前置插件：" + "、".join(health.missing_plugins[:20]))
        if health.missing_mods:
            issues.append("日志显示缺少前置 Mod：" + "、".join(health.missing_mods[:20]))
        from .game_health import server_log_paths

        logs = _log_texts(server_log_paths(info.path))
    except Exception as exc:
        issues.append(f"服务端检查失败：{exc}")

    kind = "server_plugin" if info.is_plugin_server else "server_mod"
    return DiagnosisContext(
        kind=kind,
        name=str(info.name or info.folder),
        game_version=str(info.mc_version or ""),
        loader=str(info.kind or ""),
        target_dir=directory,
        version_id=str(info.folder or ""),
        exit_code=exit_code,
        runtime_seconds=float(runtime_seconds or 0),
        memory_mb=int(getattr(info, "memory_mb", 0) or 0),
        items=items,
        issues=_dedupe(issues),
        logs=logs,
        server_kind=str(info.kind or ""),
    )


# ----------------------------------------------------------------------
# Prompt 与解析


SYSTEM_PROMPT = (
    "你是 Minecraft Java 版启动器内置的故障诊断专家，熟悉 Fabric / Forge / "
    "NeoForge / Paper / Spigot 的加载流程、Mod 前置、Mixin 冲突和 Java 版本问题。\n"
    "请只根据用户提供的清单、日志和环境检查结果判断，不要编造不存在的文件或日志。\n"
    "只输出一个 JSON 对象，不要 Markdown，不要额外解释。结构必须是：\n"
    '{"summary":"一句话结论","causes":[{"title":"原因","detail":"依据","confidence":"high|medium|low"}],'
    '"actions":[{"type":"动作类型","title":"界面显示标题","detail":"为什么做",'
    '"target":"文件名或项目名","value":0}],"manual":["需要用户手动确认的事项"]}\n'
    "允许的动作类型只有：\n"
    "1. disable_file：把冲突/损坏的 jar 移入备份。target 必须是给定文件列表里真实存在的文件名，"
    "不能带路径。\n"
    "2. install_dependency：从 Modrinth 补装缺失的 Mod 或前置。target 填项目 slug、英文名或日志里的 modId。\n"
    "3. install_plugin：从 Modrinth 补装服务端插件。target 填插件项目名或 slug。\n"
    "4. set_memory：提高游戏内存，value 是 1024-32768 之间的整数。\n"
    "无法自动处理的（例如两个 Mod 功能取舍、Java 版本需要安装、服务端配置错误）写进 manual。\n"
    "不要建议删除存档、执行系统命令、下载 Modrinth 以外的文件，也不要建议关闭安全软件。"
)


def build_diagnosis_messages(context: DiagnosisContext) -> list[dict[str, str]]:
    lines = [
        f"诊断对象：{context.target_label}「{context.name}」",
        f"Minecraft 版本：{context.game_version or '未知'}",
        f"加载器 / 服务端类型：{context.loader or '原版'}",
    ]
    if context.exit_code is not None:
        lines.append(f"最近一次退出代码：{context.exit_code}")
    if context.runtime_seconds:
        lines.append(f"本次运行时长：{context.runtime_seconds:.0f} 秒")
    if context.memory_mb:
        lines.append(f"当前分配内存：{context.memory_mb} MB")
    lines.append(f"目标目录：{context.target_dir.name}")
    lines.append("")
    lines.append(f"已安装内容（{len(context.items)} 个）：")
    lines.extend(context.display_items() or ["- 无"])
    lines.append("")
    lines.append("环境检查与日志分析结果：")
    lines.extend(f"- {item}" for item in (context.issues or ["没有发现明确问题"]))
    if context.logs:
        lines.append("")
        lines.append("最近日志（尾部）：")
        for name, text in context.logs:
            lines.append(f"--- {name} ---")
            lines.append(text)
    lines.append("")
    lines.append(
        "请判断最可能的故障原因，并给出可以直接执行的处理方案。"
        "如果日志不足以定位，明确说明还需要什么信息，不要硬猜。"
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _allowed_kinds(context: DiagnosisContext) -> set[str]:
    if context.kind == "server_plugin":
        return {"disable_file", "install_plugin"}
    return {"disable_file", "install_dependency"}


def _find_file(target_dir: Path, name: str) -> Path | None:
    raw = str(name or "").strip().strip("'\"")
    if not raw or "\n" in raw or "\r" in raw:
        return None
    base = Path(raw).name
    if not base:
        return None
    target = Path(target_dir)
    try:
        for path in target.iterdir():
            if path.is_file() and path.name.lower() == base.lower():
                return path
    except OSError:
        return None
    return None


def _clean_action(
    raw: Any, context: DiagnosisContext
) -> DiagnosisAction | None:
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("type") or raw.get("action") or "").strip().lower()
    target = str(
        raw.get("target")
        or raw.get("file")
        or raw.get("name")
        or raw.get("modid")
        or ""
    ).strip()
    title = str(raw.get("title") or raw.get("summary") or "").strip()
    detail = str(raw.get("detail") or raw.get("reason") or "").strip()
    try:
        amount = int(raw.get("value") or raw.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0

    if kind == "disable_file":
        path = _find_file(context.target_dir, target)
        if path is None:
            return None
        if not title:
            title = f"把 {path.name} 移入备份"
        return DiagnosisAction(
            kind=kind,
            title=title[:80],
            detail=detail[:400],
            target=path.name,
        )

    if kind in ("install_dependency", "install_plugin"):
        if context.kind == "server_plugin" and kind == "install_dependency":
            kind = "install_plugin"
        if context.kind != "server_plugin" and kind == "install_plugin":
            kind = "install_dependency"
        if kind not in _allowed_kinds(context) or not target:
            return None
        if len(target) > 80:
            target = target[:80]
        if not title:
            title = f"补装 {target}"
        return DiagnosisAction(
            kind=kind,
            title=title[:80],
            detail=detail[:400],
            target=target,
        )

    if kind == "set_memory":
        if context.kind != "game" or amount <= 0:
            return None
        amount = max(1024, min(32768, amount))
        if not title:
            title = f"把游戏内存调整为 {amount} MB"
        return DiagnosisAction(
            kind=kind,
            title=title[:80],
            detail=detail[:400],
            amount=amount,
        )
    return None


def parse_diagnosis(
    text: str, context: DiagnosisContext
) -> Diagnosis:
    data = parse_json_reply(text)
    summary = str(data.get("summary") or "").strip()
    if not summary:
        summary = "AI 没有给出结论摘要。"

    causes: list[str] = []
    for entry in data.get("causes") or []:
        if isinstance(entry, dict):
            title = str(entry.get("title") or "").strip()
            detail = str(entry.get("detail") or "").strip()
            confidence = str(entry.get("confidence") or "").strip()
            label = {"high": "高", "medium": "中", "low": "低"}.get(
                confidence, confidence
            )
            text_value = "：".join(item for item in (title, detail) if item)
            if label:
                text_value = f"[可信度{label}] {text_value}"
            if text_value.strip():
                causes.append(text_value)
        else:
            value = str(entry or "").strip()
            if value:
                causes.append(value)

    actions: list[DiagnosisAction] = []
    for entry in data.get("actions") or []:
        action = _clean_action(entry, context)
        if action is not None and action not in actions:
            actions.append(action)
        if len(actions) >= _MAX_ACTIONS:
            break

    manual = text_list(data.get("manual"), limit=20, max_length=400)
    return Diagnosis(
        summary=summary,
        causes=causes[:12],
        actions=actions,
        manual=manual,
    )


def diagnose(
    config,
    context: DiagnosisContext,
    *,
    max_chars: int = 16000,
) -> Diagnosis:
    from .ai_service import chat

    text = chat(
        config,
        build_diagnosis_messages(context),
        max_chars=max_chars,
    )
    return parse_diagnosis(text, context)


# ----------------------------------------------------------------------
# 执行


def _backup_dir(context: DiagnosisContext) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if context.kind == "game":
        return context.target_dir.parent / ".dkl-mod-backups" / f"ai-{stamp}"
    return context.target_dir / ".dkl-server-backups" / f"ai-{stamp}"


def _disable_file(context: DiagnosisContext, action: DiagnosisAction) -> ActionResult:
    path = _find_file(context.target_dir, action.target)
    if path is None:
        return ActionResult(action, False, f"文件不存在：{action.target}")
    backup = _backup_dir(context)
    try:
        backup.mkdir(parents=True, exist_ok=True)
        dest = backup / path.name
        if dest.exists():
            dest = backup / f"{path.stem}-{int(time.time() * 1000)}{path.suffix}"
        shutil.move(str(path), str(dest))
    except Exception as exc:
        return ActionResult(action, False, f"移入备份失败：{exc}")
    return ActionResult(action, True, f"{path.name} 已移入 {backup.name}")


def execute_actions(
    context: DiagnosisContext,
    actions: list[DiagnosisAction],
    *,
    config=None,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> list[ActionResult]:
    from .mod_install import install_by_name

    progress = progress_cb or (lambda percent, message: None)
    results: list[ActionResult] = []
    pending = [item for item in actions if item.executable]
    total = max(1, len(pending))
    for index, action in enumerate(pending):
        if cancel_event is not None and cancel_event.is_set():
            results.append(ActionResult(action, False, "已取消"))
            break
        progress(int(index * 100 / total), action.title)
        if action.kind == "disable_file":
            results.append(_disable_file(context, action))
            continue
        if action.kind in ("install_dependency", "install_plugin"):
            ok, message = install_by_name(
                action.target,
                kind=context.install_kind,
                game_version=context.game_version,
                loader=context.loader,
                target_dir=context.target_dir,
                progress_cb=lambda percent, message: progress(
                    int((index + max(0, min(100, percent)) / 100) * 100 / total),
                    message,
                ),
                cancel_event=cancel_event,
            )
            results.append(ActionResult(action, ok, message))
            continue
        if action.kind == "set_memory":
            if config is None or not context.version_id:
                results.append(
                    ActionResult(action, False, "当前界面无法保存内存设置")
                )
                continue
            try:
                config.version_memory[context.version_id] = int(action.amount)
                config.save()
            except Exception as exc:
                results.append(
                    ActionResult(action, False, f"保存内存设置失败：{exc}")
                )
                continue
            results.append(
                ActionResult(
                    action, True, f"已把 {context.version_id} 的内存改为 {action.amount} MB"
                )
            )
            continue
        results.append(ActionResult(action, False, "不支持的动作"))
    progress(100, "处理完成")
    return results


def diagnosis_text(diagnosis: Diagnosis) -> str:
    """复制到剪贴板的纯文本版本。"""
    lines = [diagnosis.summary]
    if diagnosis.causes:
        lines.append("")
        lines.append("可能原因：")
        lines.extend(f"· {item}" for item in diagnosis.causes)
    if diagnosis.actions:
        lines.append("")
        lines.append("处理方案：")
        lines.extend(
            f"· [{item.action_label}] {item.title}" for item in diagnosis.actions
        )
    if diagnosis.manual:
        lines.append("")
        lines.append("需要手动确认：")
        lines.extend(f"· {item}" for item in diagnosis.manual)
    return "\n".join(lines)
