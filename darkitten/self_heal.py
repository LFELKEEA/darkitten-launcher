"""启动器文件级自检与自愈。

启动器的大部分“打不开”不是代码问题，而是本地文件坏了：配置写到一半
断电、缓存 JSON 被截断、日志目录被安全软件锁住、磁盘满了。这些情况
以前只会静默退回默认配置或者直接报错，用户既不知道发生了什么，也不
知道怎么修。

这里在创建窗口之前做一轮只读 + 可逆的检查：

- 配置 JSON 解析失败时先备份坏文件，再尝试从 ``config.json.bak`` 恢复；
- 已知缓存文件损坏时改名保留并重建，避免版本列表直接消失；
- 检查日志目录是否可写、磁盘剩余空间是否够用。

所有动作都写进 ``logs/self-heal.log``，界面出现后再用一句话告诉用户，
不弹对话框，也不打断正在进行的启动。
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import APP_DIR, CONFIG_PATH, LOG_DIR

MIN_FREE_MB = 500
CACHE_DIR = APP_DIR / "cache"
CACHE_FILES = (
    "version_manifest_v2.json",
    "source_health.json",
)


@dataclass
class HealReport:
    actions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.actions)

    def summary(self) -> str:
        parts = list(self.actions)
        if self.warnings:
            parts.append("注意：" + "；".join(self.warnings))
        return "；".join(parts)


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _backup_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.broken-{_stamp()}")


def _valid_json(path: Path) -> bool:
    try:
        json.loads(Path(path).read_text(encoding="utf-8"))
        return True
    except Exception:
        return False


def heal_config(config_path: Path = CONFIG_PATH) -> list[str]:
    """配置损坏时保留现场，并尝试用上一份备份恢复。"""
    path = Path(config_path)
    if not path.exists() or _valid_json(path):
        return []
    actions: list[str] = []
    broken = _backup_path(path)
    try:
        path.replace(broken)
        actions.append(f"配置文件损坏，已保留为 {broken.name}")
    except Exception:
        return []
    backup = path.with_name(path.name + ".bak")
    if backup.exists() and _valid_json(backup):
        try:
            shutil.copyfile(backup, path)
            actions.append("已从上次备份恢复配置")
        except Exception:
            pass
    return actions


def heal_cache(cache_dir: Path = CACHE_DIR) -> list[str]:
    """只检查已知缓存，不动用户的存档、模组和截图。"""
    actions: list[str] = []
    root = Path(cache_dir)
    for name in CACHE_FILES:
        path = root / name
        if not path.exists() or _valid_json(path):
            continue
        broken = _backup_path(path)
        try:
            path.replace(broken)
            actions.append(f"缓存 {name} 损坏，已重新生成")
        except Exception:
            continue
    return actions


def check_log_dir(log_dir: Path = LOG_DIR) -> list[str]:
    try:
        root = Path(log_dir)
        root.mkdir(parents=True, exist_ok=True)
        probe = root / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return []
    except Exception:
        return ["日志目录不可写，崩溃信息可能无法保存"]


def check_disk(app_dir: Path = APP_DIR) -> list[str]:
    try:
        usage = shutil.disk_usage(str(app_dir))
        free_mb = int(usage.free // (1024 * 1024))
        if free_mb < MIN_FREE_MB:
            return [f"磁盘剩余 {free_mb} MB，安装游戏或整合包可能失败"]
    except Exception:
        pass
    return []


def record(report: HealReport, log_dir: Path = LOG_DIR) -> None:
    if not report.actions and not report.warnings:
        return
    try:
        root = Path(log_dir)
        root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with (root / "self-heal.log").open("a", encoding="utf-8") as handle:
            for item in report.actions:
                handle.write(f"[{stamp}] 修复：{item}\n")
            for item in report.warnings:
                handle.write(f"[{stamp}] 警告：{item}\n")
    except Exception:
        pass


def run_startup_heal(
    *,
    app_dir: Path = APP_DIR,
    config_path: Path = CONFIG_PATH,
    cache_dir: Path = CACHE_DIR,
    log_dir: Path = LOG_DIR,
) -> HealReport:
    """启动前自检；任何一步失败都不能阻止启动器继续打开。"""
    report = HealReport()
    for step in (
        lambda: heal_config(config_path),
        lambda: heal_cache(cache_dir),
    ):
        try:
            report.actions.extend(step())
        except Exception:
            continue
    for step in (
        lambda: check_log_dir(log_dir),
        lambda: check_disk(app_dir),
    ):
        try:
            report.warnings.extend(step())
        except Exception:
            continue
    record(report, log_dir)
    return report


def short_text(report: HealReport) -> str:
    """界面 toast 用的一句话，最多列三条，避免刷屏。"""
    items = list(report.actions) + list(report.warnings)
    if not items:
        return ""
    head = "；".join(items[:3])
    if len(items) > 3:
        head += f" 等 {len(items)} 项"
    return f"启动自检：{head}"
