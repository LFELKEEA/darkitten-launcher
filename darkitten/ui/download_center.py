from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

try:  # PySide6 自带 shiboken6；打包异常时退化为直接 emit。
    from shiboken6 import isValid as _qt_is_valid
except Exception:  # pragma: no cover
    def _qt_is_valid(obj) -> bool:
        return True


from .. import content_cache, download_telemetry, host_stats, scheduler
from ..config import APP_DIR
from ..disk_tune import human_bytes
from ..stage_timing import StageEtaTracker, format_duration
from ..workers import ModDownloadWorker
from . import icons
from .dialogs import StyledDialog
from .widgets import badge, colors, repolish, transparent_children

TASK_QUEUED = "queued"
TASK_RUNNING = "running"
TASK_PAUSED = "paused"
TASK_SUCCESS = "success"
TASK_ERROR = "error"
TASK_CANCELLED = "cancelled"


IMPORT_TYPES = {"modpack", "version-import", "local-import"}
INSTALL_TYPES = {"version-install", "loader-install", "server-install"}
PREFETCH_TYPES = {"version-prefetch"}
HEAVY_TYPES = IMPORT_TYPES | INSTALL_TYPES | PREFETCH_TYPES
# 大任务只放一个进门，避免两个整合包互相拖慢；小任务可以并行。
HEAVY_LIMIT = 1
LIGHT_LIMIT = 4
# 前台任务结束并空闲这么久后，才轮到后台预下载；避免刚空下来就抢带宽。
BACKGROUND_IDLE_SECONDS = 8.0
BACKGROUND_LIMIT = 1

# 只持久化能完整重建的任务（单文件 Mod 下载）；批量、整合包任务的
# 闭包没法序列化，重启后不恢复，避免恢复出一个跑不起来的空壳。
RESUME_PATH = APP_DIR / "cache" / "download-resume.json"
RESUME_VERSION = 1


@dataclass
class DownloadTask:
    id: int
    title: str
    content_type: str
    source: str
    target: Path
    pack_mode: bool = False
    progress: int = 0
    message: str = "准备下载…"
    status: str = TASK_RUNNING
    filename: str = ""
    error: str = ""
    metadata: dict = field(default_factory=dict)
    worker: QObject | None = None
    cancel_cb: Callable[[], None] | None = None
    restart: Callable[[], QObject] | None = None
    forward_log: bool = True
    pause_requested: bool = False
    # 后台预下载：只有前台任务空闲时才启动，前台一来就让出。
    background: bool = False
    auto_resume: bool = False
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    queued_at: float = 0.0
    started_at: float = 0.0
    active_seconds: float = 0.0
    # 可跨进程恢复的任务在这里存重建参数；为空表示不支持恢复。
    resume_data: dict | None = None

    @property
    def running(self) -> bool:
        return self.status == TASK_RUNNING

    @property
    def waiting(self) -> bool:
        return self.status in (TASK_QUEUED, TASK_PAUSED)

    @property
    def heavy(self) -> bool:
        return self.content_type in HEAVY_TYPES

    @property
    def action_text(self) -> str:
        if self.content_type in IMPORT_TYPES:
            return "导入中"
        if self.content_type in PREFETCH_TYPES:
            return "预下载中"
        if self.content_type in INSTALL_TYPES:
            return "安装中"
        return "下载中"

    @property
    def status_text(self) -> str:
        return {
            TASK_QUEUED: "排队中",
            TASK_RUNNING: self.action_text,
            TASK_PAUSED: "已暂停",
            TASK_SUCCESS: "已完成",
            TASK_ERROR: "失败",
            TASK_CANCELLED: "已取消",
        }.get(self.status, self.status)

    @property
    def display_name(self) -> str:
        return self.filename or self.title


class _TaskRelay(QObject):
    """把工作线程信号排队回主线程，避免下载过程中直接操作界面数据。"""

    def __init__(
        self,
        center: "DownloadCenter",
        task_id: int,
        finished_adapter: Callable[..., tuple[bool, str, str]] | None = None,
    ) -> None:
        super().__init__(center)
        self.center = center
        self.task_id = task_id
        self.finished_adapter = finished_adapter

    def on_progress(self, percent: int, message: str) -> None:
        self.center._on_progress(self.task_id, percent, message)

    def on_finished(self, *args) -> None:
        try:
            if self.finished_adapter is not None:
                success, message, filename = self.finished_adapter(*args)
            else:
                success = bool(args[0]) if args else False
                message = str(args[1]) if len(args) > 1 else ""
                filename = str(args[2]) if len(args) > 2 else ""
        except Exception as exc:
            success, message, filename = False, str(exc), ""
        self.center._on_finished(self.task_id, success, message, filename)


class DownloadCenter(QObject):
    """启动器级下载任务中心：窗口关闭后任务继续，由顶栏接管显示。"""

    task_progress = Signal(int, int, str)
    task_finished = Signal(object)
    tasks_changed = Signal()

    def __init__(self, main, *, state_path: Path | None = None) -> None:
        super().__init__(main)
        self.main = main
        self._tasks: dict[int, DownloadTask] = {}
        self._order: list[int] = []
        self._queue: list[int] = []
        self._relays: dict[int, _TaskRelay] = {}
        self._stint_started: dict[int, float] = {}
        self._next_id = 1
        self._pumping = False
        self._state_path = (
            Path(state_path) if state_path is not None else RESUME_PATH
        )
        self._restored = False
        self._persist_progress: dict[int, int] = {}
        # 每个任务独立记录阶段进度，用来估算校验/解压等阶段的剩余时间。
        self._stage_trackers: dict[int, StageEtaTracker] = {}
        # 后台预下载要等前台任务空下来一段时间再开始。
        self._background_ready_at = 0.0
        self._background_timer = QTimer(self)
        self._background_timer.setSingleShot(True)
        self._background_timer.timeout.connect(self._pump)
        # 进度信号每 0.12 秒一次。如果每次都通知全局，顶栏 chip、下载窗口
        # 和底栏导入状态会一直重排重绘，启动器明显发卡。行内进度仍走
        # task_progress 实时更新，这里只节流全局刷新。
        self._last_notified = 0.0

    # ------------------------------------------------------------------
    # 任务生命周期

    def start_mod_download(
        self,
        version: dict,
        target_dir: Path,
        *,
        threads: int,
        title: str,
        content_type: str,
        source: str,
        metadata: dict | None = None,
        pack_mode: bool = False,
    ) -> DownloadTask:
        task_id = self._next_id
        self._next_id += 1
        target = Path(target_dir)
        task = DownloadTask(
            id=task_id,
            title=str(title or "下载内容"),
            content_type=str(content_type or "mod"),
            source=str(source or "modrinth"),
            target=target,
            pack_mode=bool(pack_mode),
            metadata=dict(metadata or {}),
        )
        version_data = dict(version)
        mod_metadata = task.metadata if task.content_type == "mod" else None

        make_worker = self._mod_worker_factory(
            version_data,
            target,
            int(threads),
            str(source),
            mod_metadata,
        )
        task.restart = make_worker
        task.resume_data = {
            "kind": "mod",
            "version": version_data,
            "target": str(target),
            "threads": int(threads),
            "title": task.title,
            "content_type": task.content_type,
            "source": task.source,
            "metadata": dict(task.metadata),
            "pack_mode": task.pack_mode,
        }
        self._register_task(task)
        self._save_resume_tasks()
        self._attach_worker(task, make_worker())
        self._admit(task)
        return task

    def _mod_worker_factory(
        self,
        version_data: dict,
        target: Path,
        threads: int,
        source: str,
        metadata: dict | None,
    ) -> Callable[[], QObject]:
        def make_worker() -> ModDownloadWorker:
            # 暂停后继续时重新建一个 worker，下载器会接着 .part 分片走。
            return ModDownloadWorker(
                version_data,
                target,
                threads=threads,
                parent=None,
                source=source,
                metadata=metadata,
            )

        return make_worker

    def _register_task(self, task: DownloadTask) -> None:
        self._tasks[task.id] = task
        self._order.append(task.id)
        self._relays[task.id] = _TaskRelay(self, task.id)

    def start_worker(
        self,
        worker: QObject,
        *,
        title: str,
        content_type: str,
        target: Path,
        source: str = "",
        pack_mode: bool = False,
        metadata: dict | None = None,
        finished_adapter: Callable[..., tuple[bool, str, str]] | None = None,
        cancel_cb: Callable[[], None] | None = None,
        restart: Callable[[], QObject] | None = None,
        forward_log: bool = True,
        background: bool = False,
    ) -> DownloadTask:
        """接管任意带 progress/finished/cancel 的工作线程。

        finished_adapter 负责把不同 worker 的 finished 参数归一成
        (success, message, filename)。worker 会改由下载中心持有，
        因此发起它的对话框关闭后任务仍会继续。

        restart 是可选的续传工厂：提供后任务会进入队列，可以暂停、
        继续和调整顺序；不提供的旧任务保持立即启动的行为。
        """
        task_id = self._next_id
        self._next_id += 1
        target_path = Path(target)
        task = DownloadTask(
            id=task_id,
            title=str(title or "后台任务"),
            content_type=str(content_type or "download"),
            source=str(source or ""),
            target=target_path,
            pack_mode=bool(pack_mode),
            metadata=dict(metadata or {}),
            cancel_cb=cancel_cb,
            restart=restart,
            forward_log=forward_log,
            background=bool(background),
        )
        self._tasks[task_id] = task
        self._order.append(task_id)
        relay = _TaskRelay(self, task_id, finished_adapter)
        self._relays[task_id] = relay
        self._attach_worker(task, worker)
        self._admit(task)
        return task

    # ------------------------------------------------------------------
    # 跨进程恢复

    def restore_resume_tasks(self) -> int:
        """把上次退出时未完成的单文件 Mod 下载恢复为暂停任务。

        不自动开始下载：启动器刚起来时网络和磁盘都忙，交给用户点“继续”。
        返回恢复数量。
        """
        if self._restored:
            return 0
        self._restored = True
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return 0
        if not isinstance(data, dict):
            return 0
        try:
            version = int(data.get("version") or 0)
        except (TypeError, ValueError):
            version = 0
        if version != RESUME_VERSION:
            return 0
        entries = data.get("tasks")
        if not isinstance(entries, list):
            return 0
        restored = 0
        # 完整恢复，不设人为上限：截断会让后面的任务在下次保存时
        # 被当成“已完成”而永久丢失，用户也看不到还有未完成项。
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            try:
                task = self._restore_mod_task(entry)
            except Exception:
                task = None
            if task is not None:
                restored += 1
        if restored:
            QTimer.singleShot(0, self.tasks_changed.emit)
        return restored

    def _restore_mod_task(self, entry: dict) -> DownloadTask | None:
        if str(entry.get("kind") or "") != "mod":
            return None
        version_data = entry.get("version")
        target_text = str(entry.get("target") or "").strip()
        if not isinstance(version_data, dict) or not target_text:
            return None
        target = Path(target_text)
        # 实例目录被删掉时不再恢复，避免往空目录里下载。
        if not target.is_dir():
            return None
        try:
            threads = max(1, min(32, int(entry.get("threads") or 8)))
        except (TypeError, ValueError):
            threads = 8
        metadata = entry.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        source = str(entry.get("source") or "modrinth")
        content_type = str(entry.get("content_type") or "mod")
        task_id = self._next_id
        self._next_id += 1
        task = DownloadTask(
            id=task_id,
            title=str(entry.get("title") or "Mod 下载"),
            content_type=content_type,
            source=source,
            target=target,
            pack_mode=bool(entry.get("pack_mode")),
            metadata=dict(metadata),
        )
        task.restart = self._mod_worker_factory(
            dict(version_data), target, threads, source, metadata
        )
        task.resume_data = {
            "kind": "mod",
            "version": dict(version_data),
            "target": str(target),
            "threads": threads,
            "title": task.title,
            "content_type": task.content_type,
            "source": task.source,
            "metadata": dict(metadata),
            "pack_mode": task.pack_mode,
        }
        try:
            task.progress = max(0, min(100, int(entry.get("progress") or 0)))
        except (TypeError, ValueError):
            task.progress = 0
        task.status = TASK_PAUSED
        task.message = "上次退出时未完成，点击继续"
        self._register_task(task)
        return task

    def _save_resume_tasks(self) -> None:
        """原子写回未完成的可恢复任务；没有条目时删掉旧文件。"""
        entries: list[dict] = []
        for task_id in self._order:
            task = self._tasks.get(task_id)
            if task is None or not task.resume_data:
                continue
            if task.status in (TASK_SUCCESS, TASK_ERROR, TASK_CANCELLED):
                continue
            entry = dict(task.resume_data)
            entry["progress"] = max(0, min(100, int(task.progress)))
            entry["saved_at"] = time.time()
            try:
                json.dumps(entry, ensure_ascii=False)
            except (TypeError, ValueError):
                # 元数据里有不可序列化的对象：这条不持久化，不拖累其它任务。
                continue
            entries.append(entry)
        path = self._state_path
        try:
            if not entries:
                path.unlink(missing_ok=True)
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_name(path.name + ".tmp")
            temp.write_text(
                json.dumps(
                    {"version": RESUME_VERSION, "tasks": entries},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            temp.replace(path)
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 队列与调度

    def _attach_worker(self, task: DownloadTask, worker: QObject) -> None:
        worker.setParent(self)
        task.worker = worker
        relay = self._relays.get(task.id)
        if relay is not None:
            progress = getattr(worker, "progress", None)
            if progress is not None:
                progress.connect(relay.on_progress)
            finished = getattr(worker, "finished", None)
            if finished is not None:
                finished.connect(relay.on_finished)
        if task.forward_log:
            log_line = getattr(worker, "log_line", None)
            if log_line is not None:
                log_line.connect(self.main.log)

    def _admit(self, task: DownloadTask) -> None:
        if task.background:
            task.status = TASK_QUEUED
            task.message = "后台预下载：等待前台任务结束并空闲"
            task.queued_at = time.monotonic()
            self._queue.append(task.id)
            self._background_ready_at = max(
                self._background_ready_at,
                time.monotonic() + BACKGROUND_IDLE_SECONDS,
            )
            self.tasks_changed.emit()
            self._pump()
            return
        # 没有续传工厂的任务无法安全重启，保持旧行为立即运行。
        if task.restart is None:
            self._yield_background()
            task.status = TASK_RUNNING
            self.tasks_changed.emit()
            self._launch(task)
            return
        self._yield_background()
        task.status = TASK_QUEUED
        task.message = "已加入下载队列"
        task.queued_at = time.monotonic()
        self._queue.append(task.id)
        self.tasks_changed.emit()
        self._pump()

    def _launch(self, task: DownloadTask) -> bool:
        worker = task.worker
        if worker is None:
            if task.restart is None:
                return False
            try:
                worker = task.restart()
            except Exception as exc:
                self._fail_to_start(task, f"无法继续任务：{exc}")
                return False
            if worker is None:
                self._fail_to_start(task, "无法继续任务：没有可用的下载器")
                return False
            self._attach_worker(task, worker)
        launch_at = time.monotonic()
        if not task.started_at:
            task.started_at = launch_at
        self._stint_started[task.id] = launch_at
        if task.queued_at and launch_at - task.queued_at >= 1.0:
            self.main.log(
                f"开始任务：{task.title} · 排队 "
                f"{format_duration(launch_at - task.queued_at)}"
            )
        task.status = TASK_RUNNING
        task.pause_requested = False
        task.auto_resume = False
        task.error = ""
        if task.background:
            task.message = "后台预下载中（前台有任务时会自动让路）"
        else:
            task.message = (
                "准备开始…"
                if task.progress <= 0
                else f"继续任务（{task.progress}%）"
            )
        self.tasks_changed.emit()
        try:
            worker.start()
        except Exception as exc:
            # 启动失败时任务已被标记为 RUNNING 并离开队列。如果不收尾，
            # 它会永久占着并发槽位，后面的任务和后台预下载都被堵住。
            self._fail_to_start(task, f"无法启动任务：{exc}")
            return False
        return True

    def _fail_to_start(self, task: DownloadTask, message: str) -> None:
        self._stint_started.pop(task.id, 0.0)
        self._stage_trackers.pop(task.id, None)
        self._drop_worker(task)
        task.status = TASK_ERROR
        task.error = message
        task.message = message
        task.finished_at = time.time()
        self._save_resume_tasks()
        self.task_finished.emit(task)
        self.tasks_changed.emit()

    @staticmethod
    def _heavy_split(tasks: list[DownloadTask]) -> tuple[int, int]:
        heavy = sum(1 for task in tasks if task.heavy)
        return heavy, len(tasks) - heavy

    def _has_slot(self, task: DownloadTask) -> bool:
        running = [item for item in self._tasks.values() if item.running]
        heavy, light = self._heavy_split(running)
        return heavy < HEAVY_LIMIT if task.heavy else light < LIGHT_LIMIT

    def _foreground_state(self) -> tuple[bool, bool]:
        running = any(
            item.running and not item.background for item in self._tasks.values()
        )
        waiting = any(
            item.status == TASK_QUEUED and not item.background
            for item in self._tasks.values()
        )
        return running, waiting

    def _schedule_background_pump(self) -> None:
        delay = max(0.1, self._background_ready_at - time.monotonic())
        self._background_timer.start(int(delay * 1000) + 50)

    def _yield_background(self) -> None:
        """前台任务到来时让后台预下载暂停，空闲后再自动接上。"""
        self._background_ready_at = max(
            self._background_ready_at,
            time.monotonic() + BACKGROUND_IDLE_SECONDS,
        )
        for task in list(self._tasks.values()):
            if not task.background or not task.running or task.pause_requested:
                continue
            if task.restart is None:
                continue
            self.pause(task.id, auto_resume=True)

    def _pump(self) -> None:
        if self._pumping:
            return
        self._pumping = True
        try:
            foreground_running, foreground_waiting = self._foreground_state()
            if foreground_running or foreground_waiting:
                self._background_ready_at = max(
                    self._background_ready_at,
                    time.monotonic() + BACKGROUND_IDLE_SECONDS,
                )
            elif time.monotonic() >= self._background_ready_at:
                # 前台已经空闲：把因让路而暂停的后台任务重新排队。
                for task in self._tasks.values():
                    if (
                        task.background
                        and task.status == TASK_PAUSED
                        and task.auto_resume
                    ):
                        task.status = TASK_QUEUED
                        task.message = "空闲，继续后台预下载"
                        if task.id not in self._queue:
                            self._queue.append(task.id)
            elif any(
                task.background
                and task.status == TASK_PAUSED
                and task.auto_resume
                for task in self._tasks.values()
            ):
                # 前台刚结束、空闲窗口还没到。暂停的后台任务不在队列里，
                # 不会再触发 _pump，必须自己挂一个定时器把它接回来。
                self._schedule_background_pump()
            while True:
                running = [item for item in self._tasks.values() if item.running]
                heavy, light = self._heavy_split(running)
                foreground_running, foreground_waiting = self._foreground_state()
                background_running = sum(
                    1 for item in running if item.background
                )
                chosen: DownloadTask | None = None
                for task_id in list(self._queue):
                    task = self._tasks.get(task_id)
                    if task is None or task.status != TASK_QUEUED:
                        try:
                            self._queue.remove(task_id)
                        except ValueError:
                            pass
                        continue
                    if task.background:
                        if foreground_running or foreground_waiting:
                            continue
                        if background_running >= BACKGROUND_LIMIT:
                            continue
                        if time.monotonic() < self._background_ready_at:
                            self._schedule_background_pump()
                            continue
                    if task.heavy and heavy >= HEAVY_LIMIT:
                        continue
                    if not task.heavy and light >= LIGHT_LIMIT:
                        continue
                    chosen = task
                    break
                if chosen is None:
                    break
                try:
                    self._queue.remove(chosen.id)
                except ValueError:
                    pass
                self._launch(chosen)
        finally:
            self._pumping = False

    def pause(self, task_id: int, *, auto_resume: bool = False) -> None:
        task = self._tasks.get(int(task_id))
        if task is None or not task.running or task.restart is None:
            return
        if task.pause_requested:
            return
        task.pause_requested = True
        task.auto_resume = bool(auto_resume)
        task.message = (
            "前台任务优先，正在暂停后台预下载…"
            if auto_resume
            else "正在暂停，已下载的数据会保留…"
        )
        cancel = getattr(task.worker, "cancel", None) if task.worker else None
        if callable(cancel):
            cancel()
        self.tasks_changed.emit()

    def resume(self, task_id: int) -> None:
        task = self._tasks.get(int(task_id))
        if task is None or task.status != TASK_PAUSED:
            return
        task.status = TASK_QUEUED
        task.pause_requested = False
        task.auto_resume = False
        task.message = (
            "等待空闲后继续后台预下载…"
            if task.background
            else "等待继续…"
        )
        if task.id in self._queue:
            self._queue.remove(task.id)
        self._queue.insert(0, task.id)
        if task.background:
            self._background_ready_at = max(
                self._background_ready_at,
                time.monotonic() + BACKGROUND_IDLE_SECONDS,
            )
        self.tasks_changed.emit()
        self._pump()

    def promote(self, task_id: int) -> None:
        task = self._tasks.get(int(task_id))
        if task is None:
            return
        if task.status == TASK_PAUSED:
            self.resume(task.id)
        if task.status != TASK_QUEUED:
            return
        if task.id in self._queue:
            self._queue.remove(task.id)
        self._queue.insert(0, task.id)
        # 用户点“置顶”时如果槽位被占，暂停一个可以续传的任务让路。
        if not self._has_slot(task):
            for other in list(self._tasks.values()):
                if other.id == task.id or not other.running:
                    continue
                if other.restart is None or other.pause_requested:
                    continue
                self.pause(other.id)
                break
        self.tasks_changed.emit()
        self._pump()

    def move_up(self, task_id: int) -> None:
        task = self._tasks.get(int(task_id))
        if task is None or task.status != TASK_QUEUED:
            return
        try:
            index = self._queue.index(task.id)
        except ValueError:
            return
        if index <= 0:
            return
        self._queue[index - 1], self._queue[index] = (
            self._queue[index],
            self._queue[index - 1],
        )
        self.tasks_changed.emit()

    def queue_index(self, task_id: int) -> int:
        try:
            return self._queue.index(int(task_id))
        except ValueError:
            return -1

    def task(self, task_id: int) -> DownloadTask | None:
        return self._tasks.get(int(task_id))

    def active_tasks(self) -> list[DownloadTask]:
        return [
            self._tasks[task_id]
            for task_id in self._order
            if self._tasks[task_id].running
        ]

    def waiting_tasks(self) -> list[DownloadTask]:
        return [
            self._tasks[task_id]
            for task_id in self._order
            if self._tasks[task_id].waiting
        ]

    def latest_task(self) -> DownloadTask | None:
        for task_id in reversed(self._order):
            task = self._tasks.get(task_id)
            if task is not None:
                return task
        return None

    def recent_tasks(self, limit: int = 12) -> list[DownloadTask]:
        result: list[DownloadTask] = []
        for task_id in reversed(self._order):
            task = self._tasks.get(task_id)
            if task is not None:
                result.append(task)
            if len(result) >= max(1, int(limit)):
                break
        return result

    def has_running(self) -> bool:
        return any(task.running for task in self._tasks.values())

    def cancel(self, task_id: int) -> None:
        task = self._tasks.get(int(task_id))
        if task is None:
            return
        if task.status in (TASK_QUEUED, TASK_PAUSED):
            if task.id in self._queue:
                self._queue.remove(task.id)
            self._stint_started.pop(task.id, 0.0)
            self._drop_worker(task)
            task.pause_requested = False
            task.auto_resume = False
            task.status = TASK_CANCELLED
            task.message = "任务已取消"
            task.finished_at = time.time()
            self._save_resume_tasks()
            self.task_finished.emit(task)
            self.tasks_changed.emit()
            self._pump()
            return
        if not task.running:
            return
        task.pause_requested = False
        task.auto_resume = False
        task.message = "正在取消，请稍候…"
        cancel = task.cancel_cb
        if cancel is None and task.worker is not None:
            cancel = getattr(task.worker, "cancel", None)
        if callable(cancel):
            cancel()
        self.tasks_changed.emit()

    def _drop_worker(self, task: DownloadTask) -> None:
        worker = task.worker
        task.worker = None
        if worker is not None:
            try:
                worker.deleteLater()
            except RuntimeError:
                pass

    def clear_finished(self) -> None:
        for task_id in list(self._order):
            task = self._tasks.get(task_id)
            if task is None or task.status not in (
                TASK_SUCCESS,
                TASK_ERROR,
                TASK_CANCELLED,
            ):
                continue
            self._stint_started.pop(task_id, 0.0)
            self._stage_trackers.pop(task_id, None)
            self._drop_worker(task)
            self._tasks.pop(task_id, None)
            self._order.remove(task_id)
            relay = self._relays.pop(task_id, None)
            if relay is not None:
                relay.deleteLater()
        self.tasks_changed.emit()

    # ------------------------------------------------------------------
    # 信号转发

    def _on_progress(self, task_id: int, percent: int, message: str) -> None:
        task = self._tasks.get(task_id)
        if task is None or not task.running:
            return
        text = str(message or "")
        tracker = self._stage_trackers.get(task.id)
        if tracker is None:
            tracker = StageEtaTracker()
            self._stage_trackers[task.id] = tracker
        note = tracker.describe(text)
        task.progress = max(0, min(100, int(percent)))
        task.message = f"{text} · {note}" if note else text
        self.task_progress.emit(task.id, task.progress, task.message)
        if task.resume_data:
            # 每跨 10% 写一次，重启后能显示大致进度；不必每个百分点都落盘。
            bucket = task.progress // 10
            if self._persist_progress.get(task.id) != bucket:
                self._persist_progress[task.id] = bucket
                self._save_resume_tasks()
        now = time.monotonic()
        if now - self._last_notified < 0.4:
            return
        self._last_notified = now
        self.tasks_changed.emit()

    def _on_finished(
        self, task_id: int, success: bool, message: str, filename: str
    ) -> None:
        task = self._tasks.get(task_id)
        if task is None:
            return
        stint = self._stint_started.pop(task.id, 0.0)
        if stint:
            task.active_seconds += max(0.0, time.monotonic() - stint)
        self._drop_worker(task)
        self._stage_trackers.pop(task.id, None)
        if task.pause_requested and not success:
            # 暂停走的是 worker.cancel，但数据留在 .part 和版本目录里。
            task.pause_requested = False
            task.status = TASK_PAUSED
            task.message = (
                "前台任务优先，后台预下载已暂停，空闲后自动继续"
                if task.auto_resume
                else "已暂停，已下载的数据会保留，可继续"
            )
            self.tasks_changed.emit()
            self._pump()
            return
        task.filename = str(filename or "")
        task.finished_at = time.time()
        if not task.background:
            self._background_ready_at = max(
                self._background_ready_at,
                time.monotonic() + BACKGROUND_IDLE_SECONDS,
            )
        if success:
            task.auto_resume = False
            task.status = TASK_SUCCESS
            task.progress = 100
            if task.content_type in IMPORT_TYPES:
                task.message = "导入完成"
            elif task.content_type in PREFETCH_TYPES:
                task.message = "后台预下载完成"
            elif task.content_type in INSTALL_TYPES:
                task.message = "安装完成"
            else:
                task.message = "下载完成"
            queue_wait = (
                max(0.0, task.started_at - task.queued_at)
                if task.started_at and task.queued_at
                else 0.0
            )
            self.main.log(
                f"任务完成：{task.title} · 执行 "
                f"{format_duration(task.active_seconds)}"
                + (f" · 排队 {format_duration(queue_wait)}" if queue_wait >= 1.0 else "")
            )
        elif "取消" in str(message):
            task.auto_resume = False
            task.status = TASK_CANCELLED
            task.message = "任务已取消"
        else:
            task.auto_resume = False
            task.status = TASK_ERROR
            task.error = str(message or "任务失败")
            task.message = task.error
        if task.pause_requested:
            task.pause_requested = False
        self._save_resume_tasks()
        self.task_finished.emit(task)
        self.tasks_changed.emit()
        self._pump()


class _ChipLabel(QLabel):
    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._full_text = str(text or "")
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def setText(self, text: str) -> None:
        self._full_text = str(text or "")
        self._refresh()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refresh()

    def _refresh(self) -> None:
        width = self.contentsRect().width()
        if width <= 0:
            QLabel.setText(self, self._full_text)
            return
        QLabel.setText(
            self,
            self.fontMetrics().elidedText(self._full_text, Qt.ElideRight, width),
        )


class DownloadTaskRow(QFrame):
    cancel_requested = Signal(int)
    pause_requested = Signal(int)
    resume_requested = Signal(int)
    promote_requested = Signal(int)
    up_requested = Signal(int)
    import_requested = Signal(object)
    folder_requested = Signal(str)
    export_requested = Signal(str)

    def __init__(self, task: DownloadTask, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.task = task
        self.setObjectName("SelectRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setMinimumHeight(72)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(9)

        icon_box = QLabel()
        icon_box.setFixedSize(34, 34)
        icon_box.setAlignment(Qt.AlignCenter)
        icon_box.setPixmap(icons.pixmap("download", colors()["accent"], 18))
        icon_box.setStyleSheet(
            f"background: {colors()['accent_soft']}; border-radius: 9px;"
        )
        self.icon_box = icon_box
        layout.addWidget(icon_box, 0, Qt.AlignTop)

        info = QVBoxLayout()
        info.setSpacing(2)
        top = QHBoxLayout()
        top.setSpacing(6)
        self.title_label = QLabel(task.title)
        self.title_label.setStyleSheet("font-weight: 700; font-size: 12px;")
        self.title_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        top.addWidget(self.title_label, 1)
        if task.background:
            self.background_badge = badge("后台", "purple")
            self.background_badge.setToolTip(
                "后台预下载：前台任务优先，空闲时自动继续"
            )
            top.addWidget(self.background_badge)
        self.status_badge = badge("下载中", "blue")
        top.addWidget(self.status_badge)
        self.percent_label = QLabel("0%")
        self.percent_label.setObjectName("Tiny")
        top.addWidget(self.percent_label)
        info.addLayout(top)

        self.message_label = QLabel("")
        self.message_label.setObjectName("Tiny")
        self.message_label.setWordWrap(True)
        info.addWidget(self.message_label)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(5)
        info.addWidget(self.progress)

        target = _ChipLabel(str(task.target))
        target.setObjectName("Tiny")
        target.setToolTip(str(task.target))
        info.addWidget(target)
        layout.addLayout(info, 1)

        actions = QVBoxLayout()
        actions.setSpacing(3)
        queue_row = QHBoxLayout()
        queue_row.setSpacing(4)
        self.up_btn = QPushButton("上移")
        self.up_btn.setObjectName("Ghost")
        self.up_btn.setCursor(Qt.PointingHandCursor)
        self.up_btn.clicked.connect(lambda _=False: self.up_requested.emit(self.task.id))
        self.promote_btn = QPushButton("置顶")
        self.promote_btn.setObjectName("Ghost")
        self.promote_btn.setCursor(Qt.PointingHandCursor)
        self.promote_btn.clicked.connect(
            lambda _=False: self.promote_requested.emit(self.task.id)
        )
        queue_row.addWidget(self.up_btn)
        queue_row.addWidget(self.promote_btn)
        actions.addLayout(queue_row)
        self.pause_btn = QPushButton("暂停")
        self.pause_btn.setObjectName("Ghost")
        self.pause_btn.setCursor(Qt.PointingHandCursor)
        self.pause_btn.clicked.connect(lambda _=False: self.pause_requested.emit(self.task.id))
        self.resume_btn = QPushButton("继续")
        self.resume_btn.setObjectName("Secondary")
        self.resume_btn.setCursor(Qt.PointingHandCursor)
        self.resume_btn.clicked.connect(
            lambda _=False: self.resume_requested.emit(self.task.id)
        )
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setObjectName("Ghost")
        self.cancel_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_btn.clicked.connect(lambda _=False: self.cancel_requested.emit(self.task.id))
        self.folder_btn = QPushButton("打开文件夹")
        self.folder_btn.setObjectName("Ghost")
        self.folder_btn.setCursor(Qt.PointingHandCursor)
        self.folder_btn.clicked.connect(
            lambda _=False: self.folder_requested.emit(str(self.task.target))
        )
        self.import_btn = QPushButton("导入")
        self.import_btn.setObjectName("Primary")
        self.import_btn.setCursor(Qt.PointingHandCursor)
        self.import_btn.clicked.connect(lambda _=False: self.import_requested.emit(self.task))
        self.export_btn = QPushButton("打包带走")
        self.export_btn.setObjectName("Soft")
        self.export_btn.setCursor(Qt.PointingHandCursor)
        self.export_btn.clicked.connect(
            lambda _=False: self.export_requested.emit(self.task.filename)
        )
        actions.addWidget(self.pause_btn)
        actions.addWidget(self.resume_btn)
        actions.addWidget(self.cancel_btn)
        actions.addWidget(self.import_btn)
        actions.addWidget(self.export_btn)
        actions.addWidget(self.folder_btn)
        layout.addLayout(actions)
        transparent_children(self)
        for button in (
            self.up_btn,
            self.promote_btn,
            self.pause_btn,
            self.resume_btn,
            self.cancel_btn,
            self.folder_btn,
            self.import_btn,
            self.export_btn,
        ):
            button.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        self._status_drawn = ""
        self.update_task(task)

    def update_task(self, task: DownloadTask) -> None:
        self.task = task
        self.title_label.setText(task.title)
        self.title_label.setToolTip(task.display_name)
        self.message_label.setText(task.message or task.display_name)
        self.progress.setValue(task.progress)
        self.percent_label.setText(f"{task.progress}%")
        # 进度每 0.1 秒就来一次，状态徽章、图标和按钮显隐只跟任务状态
        # 有关。状态没变就跳过 setStyleSheet 和图标重建，否则整个下载
        # 列表会一直重绘，启动器明显发卡。
        if task.status == self._status_drawn:
            return
        self._status_drawn = task.status
        color = {
            TASK_QUEUED: "gray",
            TASK_RUNNING: "blue",
            TASK_PAUSED: "orange",
            TASK_SUCCESS: "green",
            TASK_ERROR: "red",
            TASK_CANCELLED: "gray",
        }.get(task.status, "gray")
        self.status_badge.setText(task.status_text)
        self.status_badge.setProperty("badge", color)
        repolish(self.status_badge)
        running = task.running
        queued = task.status == TASK_QUEUED
        paused = task.status == TASK_PAUSED
        self.pause_btn.setVisible(running and task.restart is not None)
        self.resume_btn.setVisible(paused)
        self.up_btn.setVisible(queued)
        self.promote_btn.setVisible(queued)
        self.cancel_btn.setVisible(running or queued or paused)
        self.import_btn.setVisible(
            task.status == TASK_SUCCESS and task.pack_mode and bool(task.filename)
        )
        self.export_btn.setVisible(
            task.status == TASK_SUCCESS
            and task.content_type == "modpack"
            and bool(task.metadata.get("pack_import"))
            and bool(task.filename)
        )
        self.folder_btn.setVisible(task.status == TASK_SUCCESS)
        if task.status == TASK_SUCCESS:
            self.icon_box.setPixmap(icons.pixmap("check", colors()["green"], 18))
            self.icon_box.setStyleSheet(
                f"background: {colors()['green_soft']}; border-radius: 9px;"
            )
        elif task.status in (TASK_ERROR, TASK_CANCELLED, TASK_PAUSED):
            self.icon_box.setPixmap(icons.pixmap("warning", colors()["orange"], 18))
            self.icon_box.setStyleSheet(
                f"background: {colors()['orange_soft']}; border-radius: 9px;"
            )
        elif task.worker is not None:
            self.icon_box.setPixmap(icons.pixmap("download", colors()["accent"], 18))


class DownloadTasksDialog(StyledDialog):
    cache_stats_ready = Signal(object)

    def __init__(self, main) -> None:
        super().__init__(main, "下载任务", "download", icon_color="#3FB3AA", width=640)
        self.main = main
        self.center = main.download_center
        self.body.setSpacing(8)
        self.summary = QLabel("")
        self.summary.setObjectName("Tiny")
        self.summary.setWordWrap(True)
        self.body.addWidget(self.summary)

        # 实时预算与本次运行流量；缓存目录可能很大，占用统计放到后台
        # 线程，避免打开窗口时逐个文件 stat 卡住界面。
        self.stats = QLabel("")
        self.stats.setObjectName("Tiny")
        self.stats.setWordWrap(True)
        self.stats.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.body.addWidget(self.stats)
        self._cache_stats: dict | None = None
        self._cache_stats_at = 0.0
        self._cache_pending = False
        self.cache_stats_ready.connect(self._apply_cache_stats)
        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(1500)
        self._stats_timer.timeout.connect(self._refresh_stats)
        self._stats_timer.start()

        card = QFrame()
        card.setObjectName("SoftCard")
        card.setAttribute(Qt.WA_StyledBackground, True)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(8, 8, 8, 8)
        card_layout.setSpacing(4)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setMinimumHeight(260)
        self.scroll.setMaximumHeight(460)
        self.holder = QWidget()
        self.list_layout = QVBoxLayout(self.holder)
        self.list_layout.setContentsMargins(0, 0, 4, 0)
        self.list_layout.setSpacing(4)
        self.list_layout.addStretch(1)
        self.scroll.setWidget(self.holder)
        card_layout.addWidget(self.scroll, 1)
        self.empty = QLabel(
            "暂时没有下载、导入或安装任务。关闭下载、整合包、版本导入、"
            "加载器或服务端安装窗口后，任务会继续并显示在这里。"
        )
        self.empty.setObjectName("Muted")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        card_layout.addWidget(self.empty)
        self.body.addWidget(card, 1)

        self.clear_btn = self.add_button("清空已完成", "Secondary", self.center.clear_finished)
        self.add_button("关闭", "Secondary", self.reject)

        self._rows: dict[int, DownloadTaskRow] = {}
        self.center.tasks_changed.connect(self.refresh)
        self.center.task_progress.connect(self._on_progress)
        self.finished.connect(self._on_closed)
        self.refresh()
        self._refresh_stats()

    def _on_closed(self, _result: int = 0) -> None:
        self._stats_timer.stop()
        try:
            self.center.tasks_changed.disconnect(self.refresh)
            self.center.task_progress.disconnect(self._on_progress)
        except (RuntimeError, TypeError):
            pass

    def _refresh_stats(self) -> None:
        now = time.monotonic()
        if self._cache_stats is None or now - self._cache_stats_at > 15.0:
            self._request_cache_stats()
        usage = scheduler.stats()
        describe = scheduler.describe()
        telemetry = download_telemetry.snapshot()
        lines = [
            f"{describe.get('mode_label', '自动')} · 连接 "
            f"{usage['connections_active']}/{usage['connections_budget']}"
            f"（等待 {usage['connections_waiting']}） · 任务 "
            f"{usage['tasks_active']}/{usage['tasks_budget']}"
            f"（等待 {usage['tasks_waiting']}） · "
            f"单文件最多 {scheduler.max_file_connections()} 条"
        ]
        cache_line = "缓存占用检查中…"
        if self._cache_stats is not None:
            used = int(self._cache_stats.get("bytes") or 0)
            limit = int(self._cache_stats.get("limit_bytes") or 0)
            files = int(self._cache_stats.get("files") or 0)
            cache_line = f"缓存 {human_bytes(used)}"
            if limit:
                cache_line += f" / {human_bytes(limit)}"
            cache_line += f" · {files} 个文件"
        lines.append(cache_line)
        traffic = self._traffic_text(telemetry)
        if traffic:
            lines.append(traffic)
        routes = host_stats.summary_text()
        if routes and routes != "暂无主机实测数据":
            lines.append(f"线路：{routes}")
        self.stats.setText("\n".join(lines))

    @staticmethod
    def _traffic_text(telemetry: dict) -> str:
        download = int(telemetry.get("download_bytes") or 0)
        files = int(telemetry.get("download_files") or 0)
        cached = int(telemetry.get("cache_bytes") or 0)
        lan = int(telemetry.get("lan_bytes") or 0)
        local = int(telemetry.get("local_bytes") or 0)
        retries = int(telemetry.get("retries") or 0)
        if not any((download, cached, lan, local, retries)):
            return "本次运行还没有联网下载或缓存命中。"
        parts = [f"本次下载 {human_bytes(download)}"]
        if files:
            parts[0] += f"（{files} 个文件）"
        if cached:
            parts.append(f"缓存复用 {human_bytes(cached)}")
        if lan:
            parts.append(f"局域网复用 {human_bytes(lan)}")
        if local:
            parts.append(f"本地已有 {human_bytes(local)}")
        rate = telemetry.get("hit_rate")
        if rate is not None:
            parts.append(f"节省比例 {rate * 100:.0f}%")
        hit_rate = telemetry.get("cache_hit_rate")
        if hit_rate is not None:
            parts.append(f"命中率 {hit_rate * 100:.0f}%")
        if retries:
            parts.append(f"重试 {retries} 次")
        return " · ".join(parts)

    def _request_cache_stats(self) -> None:
        if self._cache_pending:
            return
        self._cache_pending = True

        def work() -> None:
            try:
                stats = content_cache.stats()
            except Exception:
                stats = {}
            if not _qt_is_valid(self):
                # 窗口已销毁时后台统计才结束，直接丢弃结果。
                return
            try:
                self.cache_stats_ready.emit(stats)
            except RuntimeError:
                pass

        threading.Thread(
            target=work, name="dkl-cache-stats", daemon=True
        ).start()

    def _apply_cache_stats(self, stats: object) -> None:
        self._cache_pending = False
        self._cache_stats = stats if isinstance(stats, dict) else {}
        self._cache_stats_at = time.monotonic()
        self._refresh_stats()

    def refresh(self) -> None:
        tasks = self.center.recent_tasks(12)
        active = self.center.active_tasks()
        waiting = self.center.waiting_tasks()
        if active or waiting:
            parts = []
            if active:
                parts.append(f"{len(active)} 个任务正在进行")
            if waiting:
                parts.append(f"{len(waiting)} 个在队列或暂停")
            self.summary.setText(
                "，".join(parts) + "。关闭此窗口不会中断，可暂停或调整顺序。"
            )
        else:
            self.summary.setText(
                "下载、导入和安装任务会在启动器顶栏显示进度，关闭原窗口不会取消任务。"
            )
        if not tasks:
            self._clear_rows()
            self.empty.setVisible(True)
            self.scroll.setVisible(False)
            self.clear_btn.setEnabled(False)
            return
        self.empty.setVisible(False)
        self.scroll.setVisible(True)
        self.clear_btn.setEnabled(
            any(
                item.status in (TASK_SUCCESS, TASK_ERROR, TASK_CANCELLED)
                for item in tasks
            )
        )
        existing = set()
        for index, task in enumerate(tasks):
            existing.add(task.id)
            row = self._rows.get(task.id)
            if row is None:
                row = DownloadTaskRow(task, self.holder)
                row.cancel_requested.connect(self.center.cancel)
                row.pause_requested.connect(self.center.pause)
                row.resume_requested.connect(self.center.resume)
                row.promote_requested.connect(self.center.promote)
                row.up_requested.connect(self.center.move_up)
                row.import_requested.connect(self._import_pack)
                row.folder_requested.connect(self.main.open_path)
                row.export_requested.connect(self._export_pack)
                self._rows[task.id] = row
            else:
                row.update_task(task)
            if self.list_layout.indexOf(row) != index:
                self.list_layout.removeWidget(row)
                self.list_layout.insertWidget(index, row)
        for task_id, row in list(self._rows.items()):
            if task_id not in existing:
                row.setParent(None)
                row.deleteLater()
                self._rows.pop(task_id, None)
        self.list_layout.activate()

    def _clear_rows(self) -> None:
        for row in self._rows.values():
            row.setParent(None)
            row.deleteLater()
        self._rows.clear()

    def _on_progress(self, task_id: int, percent: int, message: str) -> None:
        row = self._rows.get(int(task_id))
        task = self.center.task(task_id)
        if row is not None and task is not None:
            row.update_task(task)

    def _import_pack(self, task: DownloadTask) -> None:
        path = task.target / task.filename
        if not path.is_file():
            self.main.toast("文件没有保存成功，请重新下载", "error")
            return
        self.main.open_local_import(path)
        self.refresh()

    def _export_pack(self, version_id: str) -> None:
        if not version_id:
            self.main.toast("找不到刚导入的版本名称", "error")
            return
        self.main.export_version(version_id)
        self.refresh()


class TopDownloadChip(QFrame):
    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DownloadChip")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(38)
        self.setMinimumWidth(38)
        self.setMaximumWidth(196)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self._task: DownloadTask | None = None
        self._final_task_id = 0
        self._compact = False
        self._icon_only: bool | None = None
        # 下面三个缓存记录已经画上去的状态，避免每次进度刷新都重设
        # 样式、重建图标和改宽度（都会触发重绘或重排）。
        self._drawn_state = ""
        self._drawn_icon = ""
        self._drawn_limits = (-1, -1)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(8000)
        self._hide_timer.timeout.connect(self._apply_idle)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(7, 4, 9, 4)
        outer.setSpacing(7)
        self._outer = outer

        self.icon_box = QLabel()
        self.icon_box.setFixedSize(24, 24)
        self.icon_box.setAlignment(Qt.AlignCenter)
        self.icon_box.setPixmap(icons.pixmap("download", colors()["accent"], 14))
        self.icon_box.setStyleSheet(
            f"background: {colors()['accent_soft']}; border-radius: 7px;"
        )
        outer.addWidget(self.icon_box)

        text_box = QVBoxLayout()
        text_box.setSpacing(0)
        top = QHBoxLayout()
        top.setSpacing(4)
        self.status_label = QLabel("下载中")
        self.status_label.setStyleSheet("font-size: 10px; font-weight: 700;")
        self.percent_label = QLabel("0%")
        self.percent_label.setObjectName("Tiny")
        top.addWidget(self.status_label)
        top.addStretch(1)
        top.addWidget(self.percent_label)
        text_box.addLayout(top)
        self.message_label = _ChipLabel("")
        self.message_label.setObjectName("Tiny")
        text_box.addWidget(self.message_label)
        self.progress = QProgressBar()
        self.progress.setObjectName("ChipProgress")
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(3)
        text_box.addWidget(self.progress)
        outer.addLayout(text_box, 1)
        transparent_children(self)
        self._apply_idle()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        compact = self.width() < 104
        self.message_label.setVisible(not compact)
        self.percent_label.setVisible(self.width() >= 72)
        self.status_label.setVisible(self.width() >= 84)
        self.progress.setVisible(not compact)
        self._sync_icon_margins(compact)

    def _sync_icon_margins(self, icon_only: bool) -> None:
        """只显示图标时取消右侧留白，否则图标会偏左约 6px。"""
        if icon_only == self._icon_only:
            return
        self._icon_only = icon_only
        if icon_only:
            self._outer.setContentsMargins(12, 4, 12, 4)
            self._outer.setSpacing(0)
        else:
            self._outer.setContentsMargins(7, 4, 9, 4)
            self._outer.setSpacing(7)

    def _set_limits(self, minimum: int, maximum: int) -> None:
        """宽度没变化就不重设，setMinimum/MaximumWidth 会触发几何刷新。"""
        if (minimum, maximum) == self._drawn_limits:
            return
        self._drawn_limits = (minimum, maximum)
        self.setMinimumWidth(minimum)
        self.setMaximumWidth(maximum)
        self.updateGeometry()

    def _set_state(self, state: str) -> None:
        if state == self._drawn_state:
            return
        self._drawn_state = state
        self.setProperty("state", state)
        repolish(self)

    def _set_icon(self, name: str, tint: str, soft: str) -> None:
        tint_color = colors()[tint]
        soft_color = colors()[soft]
        key = f"{name}|{tint_color}|{soft_color}"
        if key == self._drawn_icon:
            return
        self._drawn_icon = key
        self.icon_box.setPixmap(icons.pixmap(name, tint_color, 14))
        self.icon_box.setStyleSheet(
            f"background: {soft_color}; border-radius: 7px;"
        )

    def set_compact(self, compact: bool) -> None:
        """窄窗口固定为图标大小，任务运行时也不再横向撑开顶栏。"""
        compact = bool(compact)
        if compact == self._compact:
            return
        self._compact = compact
        if compact:
            self._set_limits(48, 48)
        else:
            active = self._task is not None and self._task.running
            self._set_limits(120 if active else 48, 196)

    def sync(self, center: DownloadCenter) -> None:
        active = center.active_tasks()
        if active:
            task = active[-1]
            self._hide_timer.stop()
            self._final_task_id = 0
            self._apply(task, running_count=len(active))
            return
        latest = center.latest_task()
        if latest is None:
            self._apply_idle()
            return
        self._apply(latest, running_count=0, final=True)
        if self._final_task_id != latest.id:
            self._final_task_id = latest.id
            self._hide_timer.start()

    def _apply_idle(self) -> None:
        self._task = None
        self._hide_timer.stop()
        self._set_state("idle")
        self._set_limits(48, 48)
        self.status_label.setText("下载中心")
        self.percent_label.setText("")
        self.message_label.setText("没有进行中的任务")
        self.progress.setValue(0)
        self._set_icon("download", "accent", "accent_soft")
        self.setToolTip("下载中心\n没有进行中的任务\n点击查看下载与导入记录")
        self.show()

    def _apply(
        self, task: DownloadTask, running_count: int, final: bool = False
    ) -> None:
        self._task = task
        if self._compact:
            self._set_limits(48, 48)
        elif final:
            self._set_limits(48, 196)
        else:
            self._set_limits(120, 196)
        self._set_state(task.status)
        self.status_label.setText(
            f"{task.action_text} · {running_count} 项"
            if running_count > 1
            else (task.action_text if task.running else task.status_text)
        )
        self.percent_label.setText(f"{task.progress}%")
        self.message_label.setText(task.message or task.display_name)
        self.progress.setValue(task.progress)
        self.setToolTip(
            f"{task.title}\n{task.message}\n目标：{task.target}\n点击查看下载任务"
        )
        if task.status == TASK_SUCCESS:
            self._set_icon("check", "green", "green_soft")
        elif task.status in (TASK_ERROR, TASK_CANCELLED, TASK_PAUSED):
            self._set_icon("warning", "orange", "orange_soft")
        else:
            self._set_icon("download", "accent", "accent_soft")
        self.show()
        self.updateGeometry()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)
