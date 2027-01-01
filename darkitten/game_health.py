"""从游戏 / 服务端日志里找出真正导致启动失败的原因。

环境检查只看 jar 声明，很多问题（前置被误删、两个 Mod 抢同一个 mixin、
Java 版本不对）只有日志里才写清楚。这里做保守的文本匹配：

- 只认 Minecraft / Fabric / Forge / Paper 常见的那几条报错格式；
- 找到缺失的前置 ID 会返回给调用方，交给 Modrinth 补装；
- 其余问题只生成可读提示，不自动改文件，避免误判。
"""

from __future__ import annotations

import re
from pathlib import Path

from .mod_conflicts import PLATFORM_IDS, ModIssue

_MAX_ISSUES = 24
_TAIL_LINES = 800
_TAIL_BYTES = 768 * 1024

_MISSING_LIST = re.compile(
    r"Missing or unsupported mandatory dependencies?:\s*\[?([^\]\n]+)\]?",
    re.IGNORECASE,
)
_MISSING_FABRIC = re.compile(
    r"Mod ['\"]([^'\"]+)['\"] requires (?:any version of |version [^ ]+ of )?"
    r"mod ['\"]([^'\"]+)['\"], which is missing",
    re.IGNORECASE,
)
_UNKNOWN_DEP = re.compile(
    r"Unknown dependency\s+([A-Za-z0-9_.:-]+)\s+for plugin\s+([A-Za-z0-9_.:-]+)",
    re.IGNORECASE,
)
_DUPLICATE_MOD = re.compile(
    r"Duplicate mod(?: id)?[:\s]+['\"]?([A-Za-z0-9_.-]+)", re.IGNORECASE
)
_PLUGIN_LOAD_FAIL = re.compile(
    r"Could not load ['\"]plugins[/\\]([^'\"]+\.jar)['\"]", re.IGNORECASE
)
_CLASS_VERSION = re.compile(
    r"UnsupportedClassVersionError|class file version\s+(\d+)", re.IGNORECASE
)
_API_VERSION = re.compile(
    r"Unsupported API version|api-version[^\n]*not supported|"
    r"requires (?:Paper|Spigot|Bukkit) API",
    re.IGNORECASE,
)
_JAVA_REQUIRED = re.compile(
    r"(?:requires|needs) (?:at least )?Java\s+(\d+)|"
    r"Minecraft[^\n]*requires Java\s+(\d+)",
    re.IGNORECASE,
)
_CONFLICT = re.compile(
    r"Incompatible mod set|Incompatible mods found|Mixin apply failed|"
    r"InvalidMixinException|MixinTransformerError|Mixin apply for mod|"
    r"mixin[^\n]*failed",
    re.IGNORECASE,
)
_VERSION_MISMATCH = re.compile(
    r"NoSuchMethodError|NoClassDefFoundError|AbstractMethodError|"
    r"ClassNotFoundException",
    re.IGNORECASE,
)
# 游戏自带运行库的类名（LWJGL、JNA、Netty 等）。缺这些类说明版本文件
# 没下全，不是 Mod 与游戏版本不匹配：1.8.5 少了 LWJGL 2 时日志就是这个
# 样子，按 Mod 问题提示会让用户去删 Mod，解决不了任何事。
_MISSING_LIBRARY = re.compile(
    r"(?:NoClassDefFoundError|ClassNotFoundException)\s*:\s*"
    r"(?P<cls>(?:"
    r"org[/.](?:lwjgl|lwjgl3|apache)|"
    r"net[/.](?:minecraft|java|sf)|"
    r"com[/.](?:mojang|google|ibm|paulscode)|"
    r"io[/.]netty|oshi|tv[/.]twitch"
    r")[\w$/.]+)",
    re.IGNORECASE,
)
# 主线程直接抛异常退出：没有命中任何具体规则时至少要把这件事报出来，
# 否则弹窗会写着 “0 个错误”，看起来像启动器什么都没查出来。
_MAIN_CRASH = re.compile(
    r'Exception in thread "(?:main|Minecraft main thread|Render thread|Server thread)"'
    r"[^\n]*"
)
_OUT_OF_MEMORY = re.compile(r"OutOfMemoryError|Java heap space", re.IGNORECASE)


def out_of_memory_in_text(text: str) -> bool:
    """日志里是否出现堆内存耗尽。"""
    return bool(_OUT_OF_MEMORY.search(text or ""))


def read_log_tail(path: Path) -> str:
    """只读日志末尾，避免几 MB 的旧日志把检查拖慢。"""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > _TAIL_BYTES:
                handle.seek(-_TAIL_BYTES, 2)
            raw = handle.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        return "\n".join(lines[-_TAIL_LINES:])
    except Exception:
        return ""


def _clean_id(value: str) -> str:
    return str(value or "").strip().strip("'\"[](),;: ")


def _split_ids(raw: str) -> list[str]:
    raw = raw.replace(" and ", ",")
    result: list[str] = []
    for item in re.split(r"[,;\s]+", raw):
        item = _clean_id(item)
        if not item or item.lower() in PLATFORM_IDS:
            continue
        # 版本范围 / 说明词不当作 modId。
        if item.lower() in (
            "any",
            "version",
            "of",
            "mod",
            "which",
            "is",
            "missing",
            "required",
            "unsupported",
            "mandatory",
            "dependencies",
            "dependency",
        ):
            continue
        if not re.match(r"^[A-Za-z0-9_.:-]+$", item):
            continue
        if item not in result:
            result.append(item)
    return result


def analyze_log_text(
    text: str, source: str = ""
) -> tuple[list[ModIssue], list[str]]:
    """解析一段日志，返回（问题列表，日志里缺的前置 ID）。"""
    issues: list[ModIssue] = []
    missing: list[str] = []
    seen: set[tuple[str, str]] = set()

    def add(severity: str, title: str, message: str, filename: str = "") -> None:
        key = (severity, title + "\n" + message)
        if key in seen or len(issues) >= _MAX_ISSUES:
            return
        seen.add(key)
        issues.append(
            ModIssue(
                severity=severity,
                title=title,
                message=message,
                filename=source or filename,
            )
        )

    def add_missing(ids: list[str], owner: str = "") -> None:
        if not ids:
            return
        for item in ids:
            if item not in missing:
                missing.append(item)
        names = "、".join(ids[:8])
        more = f" 等 {len(ids)} 个" if len(ids) > 8 else ""
        add(
            "error",
            "日志显示缺少前置",
            f"{owner + ' ' if owner else ''}缺少：{names}{more}。"
            "一键解决会按当前游戏版本和加载器去 Modrinth 找匹配文件补装。",
        )

    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue

        match = _MISSING_LIST.search(line)
        if match:
            add_missing(_split_ids(match.group(1)))
        match = _MISSING_FABRIC.search(line)
        if match:
            add_missing([_clean_id(match.group(2))], f"「{match.group(1)}」")
        match = _UNKNOWN_DEP.search(line)
        if match:
            add_missing([_clean_id(match.group(1))], f"插件「{match.group(2)}」")
        match = _DUPLICATE_MOD.search(line)
        if match:
            modid = _clean_id(match.group(1))
            if modid and not modid.isdigit():
                add(
                    "error",
                    "Mod ID 重复",
                    f"日志里出现重复的 modId「{modid}」。"
                    "通常是同一个 Mod 放了两个不同版本的文件，"
                    "一键解决会保留较新的一个，其余移入备份。",
                )
        match = _PLUGIN_LOAD_FAIL.search(line)
        if match:
            add(
                "warning",
                "插件加载失败",
                f"服务端无法加载「{match.group(1)}」。"
                "常见原因是缺少前置插件、API 版本不匹配或 jar 损坏，"
                "请结合下面的检查结果一起处理。",
            )
        if _CLASS_VERSION.search(line):
            number = _CLASS_VERSION.search(line)
            version = ""
            if number:
                version = next(
                    (group for group in number.groups() if group), ""
                )
            add(
                "error",
                "Java 版本不匹配",
                "日志出现 UnsupportedClassVersionError，说明当前 Java 版本低于"
                "游戏或 Mod 要求的版本"
                + (f"（需要 Java {version} 编译的类）" if version else "")
                + "。请在设置页或服务端设置里换用更高的 Java。",
            )
        if _API_VERSION.search(line):
            add(
                "warning",
                "插件 API 版本不兼容",
                "服务端提示插件 API 版本不受支持。"
                "请把服务端升级到与插件一致的大版本，或换用适配当前服务端的插件版本。",
            )
        match = _JAVA_REQUIRED.search(line)
        if match:
            version = next((group for group in match.groups() if group), "")
            add(
                "error",
                "需要更高版本的 Java",
                f"游戏要求 Java {version or '更高版本'}。"
                "请在设置页切换 Java，或安装对应版本后重新检测。",
            )
        if _CONFLICT.search(line):
            add(
                "error",
                "Mod 冲突或 Mixin 注入失败",
                "日志显示两个 Mod 同时修改了同一处游戏代码，或其中一个版本"
                "与当前加载器不匹配。建议先禁用最近安装的 Mod；"
                "也可以在 Mod 页面用配置方案逐个排除。",
            )
        if _VERSION_MISMATCH.search(line):
            library = _MISSING_LIBRARY.search(line)
            if library:
                class_name = library.group("cls").replace("/", ".")
                add(
                    "error",
                    "游戏运行库缺失",
                    f"日志找不到「{class_name}」。这是游戏自带的运行库"
                    "（LWJGL、JNA 之类），通常是这个版本的文件没有下载完整，"
                    "与 Mod 无关。下次启动时启动器会自动补全；也可以在"
                    "「游戏版本 → 下载」里点「补全 / 校验文件」。",
                )
            else:
                add(
                    "warning",
                    "Mod / 插件版本与游戏不匹配",
                    "日志出现缺类或方法不存在，通常是 Mod 不是为当前游戏版本编译的。"
                    "请检查更新，或换用适配当前版本的构建。",
                )
        if _OUT_OF_MEMORY.search(line):
            add(
                "warning",
                "内存不足",
                "日志出现 OutOfMemoryError。请在设置页提高游戏内存，"
                "或减少同时启用的 Mod / 插件。",
            )
    if not any(item.severity == "error" for item in issues):
        crash = _MAIN_CRASH.search(str(text or ""))
        if crash:
            excerpt = crash.group(0).strip()
            if len(excerpt) > 160:
                excerpt = excerpt[:157] + "…"
            add(
                "error",
                "启动时抛出未处理异常",
                f"日志里出现「{excerpt}」。游戏还没进入主界面就退出了，"
                "请结合紧随其后的 Caused by 行排查：版本文件是否完整、"
                "Java 版本是否合适、Mod 是否适配当前游戏版本。",
            )
    return issues, missing


def _newest(directory: Path, pattern: str) -> Path | None:
    try:
        files = [
            item
            for item in directory.glob(pattern)
            if item.is_file()
        ]
        if not files:
            return None
        return max(files, key=lambda item: item.stat().st_mtime)
    except Exception:
        return None


def server_log_paths(server_path: Path) -> list[Path]:
    server_path = Path(server_path)
    result: list[Path] = []
    latest = server_path / "logs" / "latest.log"
    if latest.is_file():
        result.append(latest)
    crash = _newest(server_path / "crash-reports", "*.txt")
    if crash is not None:
        result.append(crash)
    return result


def client_log_paths(game_dir: Path, launcher_log_dir: Path) -> list[Path]:
    """最近的游戏日志：游戏目录 latest.log、启动器单独保存的日志、崩溃报告。"""
    game_dir = Path(game_dir)
    result: list[Path] = []
    latest = game_dir / "logs" / "latest.log"
    if latest.is_file():
        result.append(latest)
    try:
        game_logs = sorted(
            Path(launcher_log_dir).glob("game-*.log"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
    except Exception:
        game_logs = []
    result.extend(game_logs[:2])
    crash = _newest(game_dir / "crash-reports", "*.txt")
    if crash is not None:
        result.append(crash)
    seen: set[str] = set()
    unique: list[Path] = []
    for path in result:
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def scan_logs(paths: list[Path]) -> tuple[list[ModIssue], list[str], list[str]]:
    """返回（问题，缺失前置，实际读取的日志文件名）。"""
    issues: list[ModIssue] = []
    missing: list[str] = []
    checked: list[str] = []
    for path in paths:
        text = read_log_tail(path)
        if not text.strip():
            continue
        checked.append(Path(path).name)
        found, missing_ids = analyze_log_text(text, Path(path).name)
        for issue in found:
            # 崩溃后会连读两份会话日志，同一次启动的报错会出现两遍；
            # 文案完全相同的只保留一条，其余日志名挂到 related 里。
            same = next(
                (
                    item
                    for item in issues
                    if (item.severity, item.title, item.message)
                    == (issue.severity, issue.title, issue.message)
                ),
                None,
            )
            if same is not None:
                if issue.filename and issue.filename not in same.related:
                    same.related.append(issue.filename)
                continue
            issues.append(issue)
        for item in missing_ids:
            if item not in missing:
                missing.append(item)
    return issues[:_MAX_ISSUES], missing, checked
