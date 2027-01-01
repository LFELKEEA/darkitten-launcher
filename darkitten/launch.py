from __future__ import annotations

import ctypes
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, Signal

from .accounts import Account, offline_uuid, valid_player_name
from .config import APP_DIR, APP_NAME, APP_VERSION, Config
from .java import JavaInfo, detect_java_installs, pick_java
from .paths import version_game_dir
from . import game_guard, game_perf, proc_tune
from .versions import (
    OS_NAME,
    ResolvedVersion,
    active_library_artifacts,
    active_natives,
    asset_index_path,
    assets_dir,
    check_installation,
    client_jar_path,
    features_for,
    libraries_dir,
    natives_dir,
    resolve_version,
    rules_allowed,
)

CREATE_NO_WINDOW = 0x08000000 if OS_NAME == "windows" else 0
SYSTEM_SEPARATOR = ";" if OS_NAME == "windows" else ":"


class LaunchError(Exception):
    pass


class MissingFilesError(LaunchError):
    def __init__(self, missing: list[str]):
        self.missing = missing
        super().__init__("游戏文件不完整：" + "、".join(missing[:5]))


@dataclass
class LaunchPlan:
    command: list[str]
    cwd: str
    java: JavaInfo
    version: ResolvedVersion
    log_file: str = ""
    warnings: list[str] = field(default_factory=list)
    cleanup: Any = None
    # 传给游戏的环境变量（OC 同步桥路径等），不覆盖系统环境。
    env: dict[str, str] = field(default_factory=dict)
    # 游戏窗口出现后自动降优先级，让启动器与前台应用保持响应。
    background_tune: bool = False
    # 游戏自动优化：启动即提升优先级，检测到未响应时临时再提一档。
    auto_optimize: bool = False

    @property
    def command_line(self) -> str:
        return subprocess.list2cmdline(self.command)

    def close(self) -> None:
        """释放启动阶段占用的本地资源（例如离线皮肤服务）。"""
        cleanup = self.cleanup
        self.cleanup = None
        if cleanup is not None:
            try:
                cleanup.close()
            except Exception:
                pass


def redacted_command_line(command: list[str]) -> str:
    """生成可以安全写入日志的命令行，隐藏访问令牌。"""
    result: list[str] = []
    hide_next = False
    secret_flags = {"--accessToken", "--auth_session", "--clientid"}
    for arg in command:
        if hide_next:
            result.append("***")
            hide_next = False
            continue
        result.append(arg)
        if arg in secret_flags:
            hide_next = True
    return subprocess.list2cmdline(result)


def _flatten(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            result.extend(_flatten(item))
        return result
    return []


def _substitute(value: str, mapping: dict[str, str]) -> str:
    result = value
    for key, replacement in mapping.items():
        result = result.replace("${" + key + "}", replacement)
    return result


def _unresolved(value: str) -> list[str]:
    import re

    return re.findall(r"\$\{([^}]+)\}", value)


def _split_legacy_args(template: str, mapping: dict[str, str]) -> list[str]:
    """先分词再替换，避免 Windows 路径中的反斜杠被 shlex 当成转义符。"""
    try:
        tokens = shlex.split(template, posix=False)
    except ValueError:
        tokens = template.split()
    result: list[str] = []
    for token in tokens:
        if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
            token = token[1:-1]
        result.append(_substitute(token, mapping))
    return result


def _extract_args(arguments: list[Any], mapping: dict[str, str]) -> list[str]:
    result: list[str] = []
    features = features_for()
    for item in arguments:
        if isinstance(item, str):
            result.append(_substitute(item, mapping))
            continue
        if not isinstance(item, dict):
            continue
        if not rules_allowed(item.get("rules"), features):
            continue
        for value in _flatten(item.get("value")):
            result.append(_substitute(value, mapping))
    return result


def _ignore_client_jar(args: list[str], jar_name: str) -> list[str]:
    """把真实的客户端 jar 补进 Forge/NeoForge 的 ignoreList。

    安装器写入的是 ``-DignoreList=client-extra,${version_name}.jar``，官方
    启动器会把客户端 jar 复制成 ``<版本名>.jar`` 来匹配。我们直接复用父版本
    的 ``1.21.1.jar``，若不补上真实文件名，ModLauncher 会把它和 NeoForge 的
    ``minecraft`` 模块同时加载，导致两个模块导出相同包而启动失败。
    """
    if not jar_name:
        return args
    prefix = "-DignoreList="
    lowered = jar_name.lower()
    result = list(args)
    changed = False
    for index, arg in enumerate(args):
        if not arg.startswith(prefix):
            continue
        values = [item for item in arg[len(prefix) :].split(",") if item]
        if any(item.lower() == lowered for item in values):
            continue
        values.append(jar_name)
        result[index] = prefix + ",".join(values)
        changed = True
    return result if changed else args


def _java_info_for(
    required_major: int,
    cfg: Config,
    installs: list[JavaInfo] | None = None,
    provider: Callable[[int], JavaInfo | None] | None = None,
) -> JavaInfo:
    pool = installs
    if not pool:
        pool = detect_java_installs(cfg.java_path)
    chosen = pick_java(pool, required_major, cfg.java_path) if pool else None
    too_low = bool(
        chosen is not None
        and required_major
        and chosen.major
        and chosen.major < required_major
    )
    if (chosen is None or too_low) and provider is not None:
        # 没有可用的 Java 时让调用方去下载一个（启动器自带的运行时目录）。
        try:
            auto = provider(required_major)
        except Exception:
            auto = None
        if auto is not None and (
            not required_major or not auto.major or auto.major >= required_major
        ):
            return auto
    if chosen is None:
        raise LaunchError(
            "没有找到可用的 Java，自动下载也没有成功。"
            "请到“设置”中选择 java.exe，或手动安装 Java 运行环境。"
            if provider is not None
            else "没有找到可用的 Java。请到“设置”中选择 java.exe，或安装 Java 运行环境。"
        )
    if too_low:
        raise LaunchError(
            f"该版本需要 Java {required_major} 或更高版本，"
            f"当前选择的是 Java {chosen.major}。请到设置中切换 Java。"
        )
    return chosen


def _mc_version_tuple(value: str) -> tuple[int, ...]:
    """把 1.21.4 / 1.20.6 之类的版本号转成可比较的元组。"""
    parts: list[int] = []
    for chunk in str(value or "").split("."):
        match = re.match(r"\d+", chunk.strip())
        if not match:
            break
        parts.append(int(match.group()))
    return tuple(parts)


def _server_launch_args(host: str, port: int, mc_version: str) -> list[str]:
    """1.20+ 用 quickPlay 直接进服；旧版本退回 --server/--port。"""
    host = str(host or "").strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if _mc_version_tuple(mc_version) >= (1, 20):
        address = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        return ["--quickPlayMultiplayer", address]
    return ["--server", host, "--port", str(port)]


def _singleplayer_launch_args(level_id: str, mc_version: str) -> list[str]:
    """1.20+ 支持用 quickPlay 直接进入指定存档。"""
    level = str(level_id or "").strip()
    if not level or _mc_version_tuple(mc_version) < (1, 20):
        return []
    return ["--quickPlaySingleplayer", level]


def _check_files(game_dir: Path, resolved: ResolvedVersion) -> list[str]:
    missing = check_installation(game_dir, resolved, check_assets=False)
    for native in active_natives(resolved):
        if not (libraries_dir(game_dir) / native.artifact.path).exists():
            missing.append(f"运行库 {native.artifact.name}")
    return missing


def memory_args(memory_mb: int) -> list[str]:
    """JVM 堆参数：初始堆从 512M 起步，而不是直接按最大堆预留/提交。"""
    limit = max(256, int(memory_mb))
    return [f"-Xmx{limit}M", f"-Xms{min(512, limit)}M"]


_MEMORY_FLAG_RE = re.compile(r"^-x(mx|ms|mn)(.*)$", re.IGNORECASE)


def _xmx_mb(value: str) -> int | None:
    match = re.fullmatch(r"(\d+)\s*([kmg]?)", str(value or "").strip(), re.I)
    if not match:
        return None
    number = int(match.group(1))
    unit = match.group(2).lower()
    if unit == "k":
        mb = number // 1024
    elif unit == "g":
        mb = number * 1024
    else:
        mb = number
    return mb if mb > 0 else None


def _split_memory_flags(
    args: list[str],
) -> tuple[int | None, list[str], list[str]]:
    """移除 -Xmx/-Xms/-Xmn，返回（最后一个 -Xmx 的 MB，其余参数，无效参数）。

    堆大小只能由启动器统一写入：版本自带参数和用户参数里再出现
    -Xmx/-Xms 会把自动计算的上限覆盖掉。用户显式写的 -Xmx 会作为
    内存请求参与本机可用内存夹取，而不是原样留给 JVM。
    """
    xmx: int | None = None
    cleaned: list[str] = []
    invalid: list[str] = []
    index = 0
    while index < len(args):
        arg = str(args[index])
        match = _MEMORY_FLAG_RE.match(arg)
        if not match:
            cleaned.append(arg)
            index += 1
            continue
        kind = match.group(1).lower()
        value = match.group(2).strip()
        if not value and index + 1 < len(args) and not str(args[index + 1]).startswith("-"):
            value = str(args[index + 1]).strip()
            index += 1
        if kind == "mx":
            parsed = _xmx_mb(value)
            if parsed is None:
                invalid.append(f"-Xmx{value}" if value else "-Xmx")
            else:
                xmx = parsed
        index += 1
    return xmx, cleaned, invalid


def prepare_launch(
    game_dir: Path,
    version_id: str,
    cfg: Config,
    installs: list[JavaInfo] | None = None,
    java_info: JavaInfo | None = None,
    account: Account | None = None,
    server_address: str = "",
    singleplayer_world: str = "",
    instance_id: str = "",
    status_cb: Callable[[str], None] | None = None,
    java_provider: Callable[[int], JavaInfo | None] | None = None,
) -> LaunchPlan:
    game_dir = Path(game_dir)
    # version_id 决定用哪套加载器/依赖启动；instance_id 决定存档、Mod、
    # 材质和光影放在哪个游戏版本目录。分离后同一个加载器可以服务多个实例。
    run_dir = version_game_dir(
        game_dir, instance_id or version_id, cfg.version_isolation
    )
    account = account or Account.offline(cfg.player_name.strip())

    if account.is_msa:
        name = account.name.strip()
        if not name or not account.uuid or not account.mc_access_token:
            raise LaunchError("正版登录状态无效，请重新登录 Microsoft 账户。")
        auth_uuid = account.uuid
        access_token = account.mc_access_token
        auth_xuid = account.xuid
        user_type = "msa"
        client_id = account.client_id or cfg.microsoft_client_id
    elif account.is_littleskin:
        name = account.name.strip()
        if not name or not account.uuid or not account.access_token:
            raise LaunchError("LittleSkin 登录状态无效，请到皮肤页重新登录。")
        if not valid_player_name(name):
            raise LaunchError("LittleSkin 角色名称不是有效的 Minecraft 玩家名。")
        auth_uuid = account.uuid
        access_token = account.access_token
        auth_xuid = ""
        user_type = "mojang"
        client_id = ""
    else:
        # 离线账户使用账户自己的名称启动，不能落回主账号的 player_name，
        # 否则在首页选择其他离线账户时会串成同一个游戏角色。
        name = (account.name or cfg.player_name).strip()
        if not valid_player_name(name):
            raise LaunchError("玩家名称需为 3-16 位字母、数字或下划线。")
        auth_uuid = offline_uuid(name)
        access_token = uuid.uuid4().hex
        auth_xuid = ""
        user_type = "legacy"
        client_id = ""

    resolved = resolve_version(game_dir, version_id)
    if not resolved.main_class:
        raise LaunchError("版本缺少主类信息，无法启动。")

    missing = _check_files(game_dir, resolved)
    if missing:
        raise MissingFilesError(missing)

    java = java_info or _java_info_for(
        resolved.java_major, cfg, installs, java_provider
    )
    early_warnings: list[str] = []
    if resolved.java_major and resolved.java_major <= 8 and java.major > 8:
        early_warnings.append(
            f"该版本较旧，建议使用 Java 8；当前使用 Java {java.major}，可能无法正常启动。"
        )

    client_jar = client_jar_path(game_dir, resolved)
    libs_root = libraries_dir(game_dir)
    entries: list[str] = []
    seen: set[str] = set()
    for art in active_library_artifacts(resolved):
        path = str(libs_root / art.path)
        if path not in seen:
            seen.add(path)
            entries.append(path)
    entries.append(str(client_jar))
    classpath = SYSTEM_SEPARATOR.join(entries)

    native_dir = natives_dir(game_dir, resolved)
    native_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("java", "jna", "lwjgl", "netty"):
        (native_dir / sub).mkdir(parents=True, exist_ok=True)

    assets_root = assets_dir(game_dir)
    index_file = asset_index_path(game_dir, resolved)
    log_config = ""
    client_log = ((resolved.logging or {}).get("client") or {}).get("file") or {}
    if client_log.get("id"):
        candidate = assets_root / "log_configs" / str(client_log["id"])
        if candidate.exists():
            log_config = str(candidate)

    placeholder = {
        "auth_player_name": name,
        "version_name": resolved.id,
        "game_directory": str(run_dir),
        "game_assets": str(assets_root),
        "assets_root": str(assets_root),
        "assets_index_name": resolved.asset_index_id,
        "auth_uuid": auth_uuid,
        "auth_access_token": access_token,
        "auth_session": f"token:{access_token}:{auth_uuid}",
        "clientid": client_id,
        "auth_xuid": auth_xuid,
        "user_type": user_type,
        "version_type": resolved.type or "release",
        "user_properties": "{}",
        "natives_directory": str(native_dir),
        "launcher_name": APP_NAME.replace(" ", ""),
        "launcher_version": APP_VERSION,
        "classpath": classpath,
        "classpath_separator": SYSTEM_SEPARATOR,
        "library_directory": str(libs_root),
        "resolution_width": "854",
        "resolution_height": "480",
        "quickPlayPath": "",
        "quickPlaySingleplayer": "",
        "quickPlayMultiplayer": "",
        "quickPlayRealms": "",
    }

    command: list[str] = [java.path]
    memory_mb = cfg.memory_for(instance_id or version_id)
    jvm_args = cfg.jvm_args_for(instance_id or version_id)
    user_extra: list[str] = []
    override: int | None = None
    if jvm_args.strip():
        try:
            extra = shlex.split(jvm_args, posix=True)
        except ValueError:
            extra = jvm_args.split()
        # 用户可能粘贴了面向新版 Java 的参数；按实际 Java 版本过滤掉
        # 会直接让 JVM 拒绝启动的选项，并把原因带进启动提示。
        try:
            from .optimize import adapt_jvm_args

            adapted = adapt_jvm_args(extra, java.major)
        except Exception:
            adapted = None
        if adapted is not None:
            early_warnings.extend(adapted.notes)
            user_extra = list(adapted.args)
        else:
            user_extra = extra
        override, user_extra, invalid = _split_memory_flags(user_extra)
        for item in invalid:
            early_warnings.append(f"JVM 参数里的 {item} 无法识别，已忽略")
        if override is not None:
            # 用户显式写的 -Xmx 作为内存请求参与夹取，
            # 而不是在自动上限之后再覆盖一次。
            memory_mb = override
    memory_mb, memory_note = game_guard.clamp_memory(memory_mb)
    if memory_note:
        if override is not None:
            memory_note = (
                f"JVM 参数中的 -Xmx{override}M 超出本机可用范围，"
                f"本次已自动调整为 {memory_mb} MB"
            )
        early_warnings.append(memory_note)
    command.extend(memory_args(memory_mb))

    default_jvm = _extract_args(resolved.default_user_jvm, placeholder)
    default_jvm = _ignore_client_jar(default_jvm, client_jar.name)
    _default_xmx, default_jvm, _invalid_default = _split_memory_flags(default_jvm)
    command.extend(default_jvm)

    version_jvm = _extract_args(resolved.arguments.get("jvm", []), placeholder)
    version_jvm = _ignore_client_jar(version_jvm, client_jar.name)
    _version_xmx, version_jvm, _invalid_version = _split_memory_flags(version_jvm)
    command.extend(version_jvm)
    command.extend(user_extra)

    has_cp = False
    has_library_path = False
    for index, arg in enumerate(command):
        if arg == "-cp" or arg == "-classpath":
            has_cp = True
            if index + 1 < len(command):
                command[index + 1] = classpath
        if arg.startswith("-Djava.library.path="):
            has_library_path = True
            command[index] = "-Djava.library.path=" + str(native_dir)
    if not has_cp:
        command.extend(["-cp", classpath])
    if not has_library_path:
        command.append("-Djava.library.path=" + str(native_dir))
    if log_config and not any(a.startswith("-Dlog4j.configurationFile=") for a in command):
        command.append("-Dlog4j.configurationFile=" + log_config)

    # 防止 JVM 参数中的未知占位符漏到命令行
    command = [
        _substitute(arg, placeholder) for arg in command
    ]

    warnings: list[str] = list(early_warnings)
    unresolved = []
    for arg in command:
        unresolved.extend(_unresolved(arg))
    if unresolved:
        warnings.append("存在未解析的启动参数占位符：" + ", ".join(sorted(set(unresolved))))

    game_arguments: list[str]
    if resolved.arguments.get("game"):
        game_arguments = _extract_args(resolved.arguments["game"], placeholder)
    elif resolved.minecraft_arguments:
        game_arguments = _split_legacy_args(
            resolved.minecraft_arguments, placeholder
        )
    else:
        raise LaunchError("版本缺少游戏启动参数。")

    for arg in game_arguments:
        unresolved.extend(_unresolved(arg))
    if any(_unresolved(a) for a in game_arguments):
        warnings.append("游戏参数中存在未解析的占位符。")

    main_index = len(command)
    command.append(resolved.main_class)
    command.extend(game_arguments)

    if str(server_address or "").strip():
        from .sakura import parse_server_address

        server_host, server_port = parse_server_address(server_address)
        command.extend(
            _server_launch_args(server_host, server_port, resolved.game_version)
        )
    elif str(singleplayer_world or "").strip():
        command.extend(
            _singleplayer_launch_args(singleplayer_world, resolved.game_version)
        )

    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "mods").mkdir(parents=True, exist_ok=True)

    offline_runtime = None
    injected_jvm: list[str] = []
    if account.is_littleskin:
        # LittleSkin 使用 authlib-injector 把游戏的验证请求指向 LittleSkin
        # Yggdrasil。皮肤由 LittleSkin 服务器直接提供，不再启动本地皮肤服务。
        try:
            from .littleskin import API_ROOT as LITTLESKIN_API
            from .offline_skin import ensure_authlib_jar

            jar = ensure_authlib_jar(status_cb)
        except Exception as exc:
            raise LaunchError(f"LittleSkin 登录组件准备失败：{exc}") from exc
        injected_jvm.extend(
            [
                f"-javaagent:{jar}={LITTLESKIN_API}",
                "-Dauthlibinjector.side=client",
            ]
        )
        warnings.append(
            f"已启用 LittleSkin 登录：{name} · 皮肤与披风由 LittleSkin 提供"
        )
    elif not account.is_msa:
        try:
            from .offline_skin import prepare_offline_runtime

            offline_runtime = prepare_offline_runtime(
                cfg, name, auth_uuid, status_cb=status_cb
            )
        except Exception as exc:
            warnings.append(f"离线皮肤暂不可用：{exc}")
        if offline_runtime is not None:
            injected_jvm.extend(offline_runtime.jvm_args)
            if offline_runtime.note:
                warnings.append(offline_runtime.note)

    # 聊天组件独立发布、按需下载；启动器只负责版本门控与注入。
    chat_privacy_on = bool(getattr(cfg, "chat_privacy_enabled", False))
    account_unlock_on = bool(getattr(cfg, "account_unlock_enabled", False))
    if chat_privacy_on or account_unlock_on:
        try:
            from . import chat_privacy

            decision = chat_privacy.resolve_for_launch(
                resolved.game_version,
                run_dir / "mods",
                chat_privacy=chat_privacy_on,
                account_unlock=account_unlock_on,
            )
        except Exception as exc:
            warnings.append(f"聊天组件检查失败：{exc}")
        else:
            if decision.path is not None:
                argument = f"-javaagent:{decision.path}"
                if decision.args:
                    argument += "=" + decision.args
                injected_jvm.append(argument)
            if decision.warning:
                warnings.append(decision.warning)
    if injected_jvm:
        command[main_index:main_index] = injected_jvm

    return LaunchPlan(
        command=command,
        cwd=str(run_dir),
        java=java,
        version=resolved,
        log_file=log_config,
        warnings=warnings,
        cleanup=offline_runtime,
        env={
            "DARKITTEN_OC_BRIDGE": str(APP_DIR / "oc_bridge.json"),
            "DARKITTEN_OC_EVENTS": str(APP_DIR / "oc_game_events.jsonl"),
        },
        background_tune=bool(getattr(cfg, "launch_background", False)),
        auto_optimize=bool(getattr(cfg, "game_auto_optimize", True)),
    )


class GameProcess(QObject):
    """用守护线程读取游戏输出，关闭启动器也不会杀掉游戏进程。"""

    output = Signal(str)
    started_ok = Signal(int)
    game_finished = Signal(int)

    def __init__(self, plan: LaunchPlan, parent=None) -> None:
        super().__init__(parent)
        self.plan = plan
        self._process: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None
        self._finished = threading.Event()
        self._perf_sampler: game_perf.SessionSampler | None = None
        # 本局性能汇总：窗口出现耗时 / 峰值内存 / 平均 CPU / 样本数。
        self.perf: dict = {}

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        # 不能给游戏进程传 SW_HIDE：Java 8 + LWJGL 2 的窗口会继承这个隐藏
        # 状态，进程在跑、日志也在走，桌面上却看不到游戏。CREATE_NO_WINDOW
        # 已经能压掉 java.exe 的控制台窗口，除此之外不需要再隐藏什么。
        startupinfo = None
        flags = CREATE_NO_WINDOW

        try:
            env = None
            if self.plan.env:
                env = {**os.environ, **self.plan.env}
            self._process = subprocess.Popen(
                self.plan.command,
                cwd=self.plan.cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=flags,
                startupinfo=startupinfo,
            )
        except Exception as exc:
            self.output.emit(f"[启动失败] {exc}")
            self._finish(-1)
            return

        process = self._process
        self.started_ok.emit(process.pid)
        if sys.platform == "win32" and proc_tune.SUPPORTED:
            threading.Thread(
                target=self._ensure_game_window,
                args=(process.pid,),
                daemon=True,
            ).start()
        try:
            self._perf_sampler = game_perf.SessionSampler(
                process.pid,
                window_probe=(
                    proc_tune.window_handle if proc_tune.SUPPORTED else None
                ),
            )
            self._perf_sampler.start()
        except Exception:
            self._perf_sampler = None
        if self.plan.background_tune or self.plan.auto_optimize:
            self._start_process_tune(process.pid)

        # 输出读取必须和进程等待分开：某些子进程（如 Forge 安装器或游戏内
        # 拉起的辅助进程）会继承 stdout 管道，父进程退出后管道仍被占住。
        # 如果在这里同步迭代 stdout，就会永远等不到 EOF，UI 便一直停在
        # “游戏运行中”。wait() 只看游戏主进程本身，能第一时间拿到退出码。
        reader = threading.Thread(
            target=self._pump_output, args=(process,), daemon=True
        )
        reader.start()

        try:
            code = process.wait()
        except Exception as exc:
            self.output.emit(f"[进程错误] {exc}")
            code = -1

        # 采样线程退出前再读一次，拿到进程结束时的峰值工作集。
        sampler = self._perf_sampler
        if sampler is not None:
            try:
                self.perf = sampler.stop()
            except Exception:
                self.perf = {}
            self._perf_sampler = None

        # 给读取线程一点时间把缓冲区里剩余的日志吐完，然后立刻通知界面。
        reader.join(0.25)
        self._finish(code)

    def _ensure_game_window(self, pid: int) -> None:
        """兜底：窗口已经建出来却被系统藏起来时，把它重新显示。

        正常启动时窗口由游戏自己 ShowWindow；少数组合（老版本、被外部
        工具注入的窗口样式）会停在不可见状态，这里最多等一分钟，看到
        Minecraft 主窗口就把它拉出来，找不到就安静退出。
        """
        deadline = time.time() + 60
        while time.time() < deadline:
            if not proc_tune.is_alive(pid):
                return
            if proc_tune.window_handle(pid):
                return
            if proc_tune.reveal_hidden_window(pid):
                self.output.emit("[启动] 检测到游戏窗口被系统隐藏，已恢复显示")
                return
            time.sleep(0.5)

    def _start_process_tune(self, pid: int) -> None:
        """跟随前台状态调整优先级，并在游戏卡住时临时提一档。

        - 自动优化开启：游戏窗口一出现就提到 ABOVE_NORMAL；运行中连续
          观察到窗口未响应时短暂提到 HIGH，最多保持 30 秒，恢复响应后
          自动退回基础档。
        - 后台优化开启：切到后台降到 BELOW_NORMAL + Low IO，切回前台
          立刻恢复。
        - 切到后台时无论后台优化是否开启，都会先离开 HIGH；状态机只
          在确认 CPU 优先级已降下来后才更新状态。
        """
        auto = bool(getattr(self.plan, "auto_optimize", False))
        background_enabled = bool(getattr(self.plan, "background_tune", False))
        policy = proc_tune.PriorityPolicy(
            auto_optimize=auto,
            background_tune=background_enabled,
            apply_above=lambda: proc_tune.set_above_normal(pid),
            apply_normal=lambda: proc_tune.restore_foreground(pid),
            apply_high=lambda: proc_tune.set_high(pid),
            apply_background=lambda: proc_tune.set_background(pid),
        )

        def run() -> None:
            # 先等窗口建出来，避免对着还没起来的 JVM 反复开句柄。
            deadline = time.time() + 300
            window = 0
            while time.time() < deadline:
                window = proc_tune.window_handle(pid)
                if window:
                    break
                if not proc_tune.is_alive(pid):
                    return
                time.sleep(1.0)
            if not window:
                return
            if auto and proc_tune.set_above_normal(pid):
                self.output.emit(
                    "[自动优化] 已提升游戏进程优先级（高于正常），"
                    "运行中检测到卡顿会自动再调整"
                )
            # 状态机自己会等游戏第一次露面前保持不动，避免还没进前台就
            # 降优先级、拖慢加载世界。
            while proc_tune.is_alive(pid):
                current = proc_tune.window_handle(pid)
                if current:
                    window = current
                foreground = proc_tune.is_foreground(pid, window)
                hung = (
                    proc_tune.is_hung(pid, window)
                    if foreground and auto
                    else False
                )
                for message in policy.tick(foreground, hung):
                    self.output.emit(message)
                time.sleep(1.5)

        threading.Thread(target=run, daemon=True).start()

    def _pump_output(self, process: subprocess.Popen[str]) -> None:
        stream = process.stdout
        if stream is None:
            return
        try:
            for line in stream:
                if line:
                    self.output.emit(line.rstrip("\r\n"))
        except Exception:
            pass

    def _finish(self, code: int) -> None:
        if self._finished.is_set():
            return
        self._finished.set()
        close_plan = getattr(self.plan, "close", None)
        if callable(close_plan):
            try:
                close_plan()
            except Exception:
                pass
        # 先通知界面，再尝试关闭管道。TextIOWrapper.close() 会等待读取线程
        # 持有的缓冲区锁；如果子进程还占着管道，这里会一直阻塞。
        self.game_finished.emit(code)
        if self._process and self._process.stdout:
            threading.Thread(target=self._close_stream, daemon=True).start()

    def _close_stream(self) -> None:
        try:
            if self._process and self._process.stdout:
                self._process.stdout.close()
        except Exception:
            pass

    @property
    def running(self) -> bool:
        return bool(self._process and self._process.poll() is None)

    @property
    def pid(self) -> int:
        return self._process.pid if self._process else 0

    def stop(self, graceful: bool = True) -> None:
        process = self._process
        if not process or process.poll() is not None:
            return
        if not graceful or sys.platform != "win32":
            try:
                process.terminate()
            except Exception:
                pass
            return
        threading.Thread(
            target=self._close_gracefully, args=(process,), daemon=True
        ).start()

    def _close_gracefully(self, process: subprocess.Popen) -> None:
        """先向游戏窗口发送 WM_CLOSE，超时后再结束进程。"""
        try:
            user32 = ctypes.windll.user32
            callback_type = ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
            )
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND,
                ctypes.POINTER(wintypes.DWORD),
            ]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.PostMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            user32.PostMessageW.restype = wintypes.BOOL
            user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
            user32.EnumWindows.restype = wintypes.BOOL
            pid = process.pid
            found = [0]

            def enum_window(hwnd, _lparam) -> bool:
                window_pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(
                    hwnd, ctypes.byref(window_pid)
                )
                if window_pid.value == pid and user32.IsWindowVisible(hwnd):
                    found[0] += 1
                    user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
                return True

            callback = callback_type(enum_window)
            user32.EnumWindows(callback, 0)
        except Exception:
            found = [0]

        deadline = time.time() + (12 if found[0] else 5)
        while time.time() < deadline and process.poll() is None:
            time.sleep(0.2)
        if process.poll() is not None:
            return
        try:
            process.terminate()
        except Exception:
            return
        try:
            process.wait(timeout=4)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
