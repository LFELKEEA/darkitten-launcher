from __future__ import annotations

import copy
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from PySide6.QtCore import QObject, Signal

from .config import APP_DIR
from .downloader import DownloadCancelled, cleanup_partial_files, download_to_file
from .fsops import recycle_path
from .images import fetch_image
from .installer import InstallCancelled, Installer, get_manifest
from .java import detect_java_installs
from .launch import LaunchError, MissingFilesError, prepare_launch
from .loaders import install_loader, loader_versions
from .microsoft_auth import (
    MicrosoftAuthCancelled,
    ensure_minecraft_token,
    login_with_browser,
    login_with_device_code,
)
from .packs import (
    PackOptions,
    export_pack,
    import_pack,
    inspect_pack,
)
from .modrinth_pack import import_modrinth_pack
from .curseforge_pack import import_curseforge_pack
from .version_zip import import_version_zip
from .resourcepacks import import_resource_packs
from .local_import import (
    ContainerItem,
    import_container,
    import_version_folder,
    install_local_contents,
)
from .migration import (
    MigrationCancelled,
    MigrationError,
    collect_migration_plan,
    run_migration,
)
from .mods import ModInfo
from .mod_conflicts import scan_mod_issues
from .mod_updates import ModUpdate, apply_mod_updates, check_mod_updates
from .modrinth import (
    download_mod_file,
    fetch_mod_versions,
    fetch_project,
    fetch_projects,
    fetch_server_addon_versions,
    fetch_version,
    primary_file,
    required_dependencies,
    search_mods,
    search_server_addons,
)
from .curseforge import (
    download_mod_file as download_curseforge_mod_file,
    fetch_file as fetch_curseforge_file,
    fetch_mod_versions as fetch_curseforge_mod_versions,
    fetch_project as fetch_curseforge_project,
    fetch_projects as fetch_curseforge_projects,
    fetch_server_addon_versions as fetch_curseforge_server_addon_versions,
    search_mods as search_curseforge_mods,
    search_server_addons as search_curseforge_server_addons,
)
from .servers import ServerInfo, install_server
from .server_pack import (
    ServerPackCancelled,
    export_server,
    import_server_pack,
)
from .easytier import (
    EasyTierCancelled,
    RoomCode,
    create_guest_session,
    create_host_session,
)
from .pet import (
    PetRelease,
    download_pet,
    fetch_pet_release,
    install_pet,
)
from .mod_agent import (
    ModAgentRelease,
    download_mod_agent,
    fetch_mod_agent_release,
    install_mod_agent,
)
from .chat_privacy import (
    ChatAgentRelease,
    download_agent as download_chat_agent,
    fetch_release as fetch_chat_agent_release,
)
from .companion import (
    CompanionRelease,
    InstallPlan,
    TargetVersion,
    build_plan,
    fetch_companion_release,
    install_plan,
)
from .updater import check_for_update, download_update, prepare_update
from .sakura import (
    ROOM_TUNNEL_NAME,
    SakuraClient,
    SakuraNode,
    SakuraTunnel,
    config_server_addr,
    detect_game_lan_ports,
    ensure_frpc,
    room_code_for_address,
    tunnel_public_address,
    write_tunnel_config,
    remove_tunnel_config,
)
from .skins import (
    change_skin,
    fetch_account_skin,
    fetch_player_skin,
    reset_skin,
)
from .littleskin import LittleSkinAccount, fetch_skin, login as littleskin_login
from .world_import import (
    WorldImportCancelled,
    WorldSource,
    import_dimensions_into_server,
    import_into_server,
    import_world,
)


def safe_emit(signal, *args) -> bool:
    """后台任务结束时界面可能已销毁，Qt 会抛 RuntimeError；静默忽略即可。"""
    try:
        signal.emit(*args)
        return True
    except RuntimeError:
        return False


class InstallWorker(QObject):
    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str)

    def __init__(
        self,
        game_dir: Path,
        version_id: str,
        version_url: str = "",
        source: str = "official",
        verify: bool = False,
        threads: int = 8,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.game_dir = Path(game_dir)
        self.version_id = version_id
        self.version_url = version_url
        self.source = source
        self.verify = verify
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()
        self.installer: Installer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self.installer = Installer(
                self.game_dir,
                source=self.source,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
                threads=self.threads,
            )
            self.installer.install(
                self.version_id,
                version_url=self.version_url,
                verify=self.verify,
                check_assets=True,
            )
        except InstallCancelled:
            # 保留断点，下次安装同一版本时由下载器自动续传；
            # 需要腾空间时可在设置页使用“清理下载残余”。
            self.log_line.emit("已暂停安装，断点文件已保留，下次可继续")
            self.finished.emit(False, "下载已取消")
        except Exception as exc:
            self.log_line.emit(str(exc))
            self.finished.emit(False, str(exc))
        else:
            self.finished.emit(True, "安装完成")

    def cancel(self) -> None:
        self.cancel_event.set()


class LaunchWorker(QObject):
    """在后台完成正版验证、文件检查与启动参数构建。"""

    status = Signal(str)
    ready = Signal(object, object)
    missing = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        game_dir: Path,
        version_id: str,
        cfg,
        installs: list,
        account,
        server_address: str = "",
        parent: QObject | None = None,
        instance_id: str = "",
        quick_world: str = "",
    ) -> None:
        super().__init__(parent)
        self.game_dir = Path(game_dir)
        self.version_id = version_id
        self.instance_id = str(instance_id or version_id)
        self.cfg = copy.deepcopy(cfg)
        self.installs = list(installs or [])
        self.account = copy.deepcopy(account)
        self.server_address = str(server_address or "")
        self.quick_world = str(quick_world or "")
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def _ensure_java(self, required_major: int):
        """没有可用 Java 时下载到启动器目录，供启动流程直接使用。"""
        from .java_runtime import ensure_java_runtime

        try:
            info = ensure_java_runtime(
                required_major,
                status_cb=self.status.emit,
                cancel_event=self.cancel_event,
            )
        except DownloadCancelled:
            return None
        except Exception as exc:
            self.status.emit(f"自动下载 Java 失败：{exc}")
            return None
        if info is not None:
            self.installs = [
                item for item in self.installs if item.path != info.path
            ] + [info]
        return info

    def _run(self) -> None:
        try:
            account = self.account
            if account.is_msa:
                self.status.emit("正在验证正版账户…")
                try:
                    account = ensure_minecraft_token(
                        account, self.cfg.microsoft_client_id
                    )
                except Exception as exc:
                    if not self._cancelled():
                        self.failed.emit(f"正版账户验证失败：{exc}")
                    else:
                        self.cancelled.emit()
                    return
                if self._cancelled():
                    self.cancelled.emit()
                    return
            elif account.is_littleskin:
                self.status.emit("正在验证 LittleSkin 账户…")
                try:
                    from .littleskin import refresh as refresh_littleskin

                    account = refresh_littleskin(account)
                except Exception as exc:
                    message = str(exc)
                    if "失效" in message or "401" in message or "403" in message:
                        if not self._cancelled():
                            self.failed.emit(
                                f"LittleSkin 登录已失效，请到皮肤页重新登录：{message}"
                            )
                        else:
                            self.cancelled.emit()
                        return
                    # 网络波动不应该阻止启动，保留原令牌继续尝试。
                    self.status.emit(f"LittleSkin 令牌续期失败，继续使用原令牌：{message}")
                if self._cancelled():
                    self.cancelled.emit()
                    return

            self.status.emit("正在检查游戏文件…")
            plan = prepare_launch(
                self.game_dir,
                self.version_id,
                self.cfg,
                self.installs,
                account=account,
                server_address=self.server_address,
                singleplayer_world=self.quick_world,
                instance_id=self.instance_id,
                status_cb=self.status.emit,
                java_provider=self._ensure_java,
            )
            if self._cancelled():
                close_plan = getattr(plan, "close", None)
                if callable(close_plan):
                    try:
                        close_plan()
                    except Exception:
                        pass
                self.cancelled.emit()
                return
        except MissingFilesError as exc:
            if self._cancelled():
                self.cancelled.emit()
            else:
                self.missing.emit(list(exc.missing))
        except LaunchError as exc:
            if self._cancelled():
                self.cancelled.emit()
            else:
                self.failed.emit(str(exc))
        except Exception as exc:
            if self._cancelled():
                self.cancelled.emit()
            else:
                self.failed.emit(f"启动失败：{exc}")
        else:
            self.ready.emit(plan, account)


class JavaRuntimeWorker(QObject):
    """没有可用 Java 时，把合适的运行环境下载到启动器目录。"""

    status = Signal(str)
    finished = Signal(object, str)

    def __init__(self, required_major: int, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.required_major = int(required_major or 8)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        from .java_runtime import ensure_java_runtime

        try:
            info = ensure_java_runtime(
                self.required_major, status_cb=self.status.emit
            )
        except Exception as exc:
            safe_emit(self.finished, None, str(exc))
            return
        if info is None:
            safe_emit(
                self.finished, None, "没有下载到合适的 Java 运行环境"
            )
        else:
            safe_emit(self.finished, info, "")


class DeleteWorker(QObject):
    finished = Signal(bool, str)

    def __init__(self, path: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.path = Path(path)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            recycle_path(self.path)
        except Exception as exc:
            self.finished.emit(False, str(exc))
        else:
            self.finished.emit(True, "")


class BatchDeleteWorker(QObject):
    """逐个移入回收站，单个失败不打断整批。"""

    finished = Signal(object, object)

    def __init__(self, paths: list[Path], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.paths = [Path(p) for p in paths]

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        done: list[Path] = []
        failed: list[tuple[Path, str]] = []
        for path in self.paths:
            if not path.exists():
                continue
            try:
                recycle_path(path)
            except Exception as exc:
                failed.append((path, str(exc)))
            else:
                done.append(path)
        self.finished.emit(done, failed)


class CleanupWorker(QObject):
    finished = Signal(int, int)

    def __init__(self, root: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.root = Path(root)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            removed, freed = cleanup_partial_files(self.root)
        except Exception:
            removed, freed = 0, 0
        self.finished.emit(removed, freed)


class DiagnosticsWorker(QObject):
    finished = Signal(bool, str, object)

    def __init__(
        self,
        config,
        java_installs,
        version_id: str,
        loader_id: str,
        bundle: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.java_installs = list(java_installs or [])
        self.version_id = version_id
        self.loader_id = loader_id
        self.bundle = bundle

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        from .diagnostics import build_summary, create_bundle

        try:
            if self.bundle:
                path, summary = create_bundle(
                    self.config,
                    self.java_installs,
                    self.version_id,
                    self.loader_id,
                )
                payload = {"path": path, "summary": summary}
            else:
                summary, _info = build_summary(
                    self.config,
                    self.java_installs,
                    self.version_id,
                    self.loader_id,
                )
                payload = {"path": None, "summary": summary}
            self.finished.emit(True, "", payload)
        except Exception as exc:
            self.finished.emit(False, str(exc), None)


class SnapshotCreateWorker(QObject):
    finished = Signal(bool, str, object)

    def __init__(
        self,
        game_path: Path,
        version_id: str,
        note: str = "",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.game_path = Path(game_path)
        self.version_id = version_id
        self.note = note

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        from .snapshots import create_snapshot

        try:
            info = create_snapshot(
                self.game_path, self.version_id, note=self.note
            )
            self.finished.emit(True, "", info)
        except Exception as exc:
            self.finished.emit(False, str(exc), None)


class SnapshotRestoreWorker(QObject):
    finished = Signal(bool, str, int)

    def __init__(
        self,
        archive_path: Path,
        game_path: Path,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.archive_path = Path(archive_path)
        self.game_path = Path(game_path)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        from .snapshots import restore_snapshot

        try:
            count = restore_snapshot(self.archive_path, self.game_path)
            self.finished.emit(True, "", count)
        except Exception as exc:
            self.finished.emit(False, str(exc), 0)


class UpdateCheckWorker(QObject):
    ready = Signal(object, str)

    def __init__(
        self,
        current: str,
        url: str,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.current = str(current)
        self.url = str(url)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            release = check_for_update(self.current, self.url)
        except Exception as exc:
            self.ready.emit(None, str(exc))
        else:
            self.ready.emit(release, "")


class UpdateDownloadWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        release,
        dest_dir: Path,
        threads: int = 4,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.release = release
        self.dest_dir = Path(dest_dir)
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            archive = download_update(
                self.release,
                self.dest_dir,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                cancel_event=self.cancel_event,
                threads=self.threads,
            )
            payload = prepare_update(
                archive, self.dest_dir, self.release.version
            )
        except DownloadCancelled:
            self.finished.emit(False, "更新下载已取消", "")
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "更新下载已取消", "")
            else:
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(True, "更新包已准备就绪", str(payload))


class PetManifestWorker(QObject):
    ready = Signal(object, str)

    def __init__(self, url: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.url = str(url)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            release = fetch_pet_release(self.url)
        except Exception as exc:
            self.ready.emit(None, str(exc))
        else:
            self.ready.emit(release, "")


class PetDownloadWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        release: PetRelease,
        root: Path | None = None,
        threads: int = 4,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.release = release
        self.root = Path(root) if root is not None else None
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            archive = download_pet(
                self.release,
                self.root,
                progress_cb=lambda p, m: self.progress.emit(
                    max(1, int(p * 0.86)), m
                ),
                cancel_event=self.cancel_event,
                threads=self.threads,
            )
            folder = install_pet(
                archive,
                self.release.version,
                self.root,
                progress_cb=lambda p, m: self.progress.emit(
                    86 + min(14, max(0, int(p * 0.14))), m
                ),
                cancel_event=self.cancel_event,
            )
            try:
                archive.unlink()
            except OSError:
                pass
        except DownloadCancelled:
            self.finished.emit(False, "桌宠下载已取消", "")
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "桌宠下载已取消", "")
            else:
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(
                True, f"桌宠 {self.release.version} 已安装", str(folder)
            )


class ModAgentManifestWorker(QObject):
    ready = Signal(object, str)

    def __init__(self, url: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.url = str(url)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            release = fetch_mod_agent_release(self.url)
        except Exception as exc:
            self.ready.emit(None, str(exc))
        else:
            self.ready.emit(release, "")


class ModAgentDownloadWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        release: ModAgentRelease,
        root: Path | None = None,
        threads: int = 4,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.release = release
        self.root = Path(root) if root is not None else None
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            archive = download_mod_agent(
                self.release,
                self.root,
                progress_cb=lambda p, m: self.progress.emit(
                    max(1, int(p * 0.86)), m
                ),
                cancel_event=self.cancel_event,
                threads=self.threads,
            )
            folder = install_mod_agent(
                archive,
                self.release.version,
                self.root,
                progress_cb=lambda p, m: self.progress.emit(
                    86 + min(14, max(0, int(p * 0.14))), m
                ),
                cancel_event=self.cancel_event,
            )
            try:
                archive.unlink()
            except OSError:
                pass
        except DownloadCancelled:
            self.finished.emit(False, "模组工坊下载已取消", "")
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "模组工坊下载已取消", "")
            else:
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(
                True, f"模组工坊 {self.release.version} 已安装", str(folder)
            )


class ChatAgentManifestWorker(QObject):
    ready = Signal(object, str)

    def __init__(self, url: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.url = str(url)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            release = fetch_chat_agent_release(self.url)
        except Exception as exc:
            self.ready.emit(None, str(exc))
        else:
            self.ready.emit(release, "")


class ChatAgentDownloadWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        release: ChatAgentRelease,
        threads: int = 4,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.release = release
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            path = download_chat_agent(
                self.release,
                progress_cb=lambda p, m: self.progress.emit(int(p), m),
                cancel_event=self.cancel_event,
                threads=self.threads,
            )
        except DownloadCancelled:
            self.finished.emit(False, "聊天隐私组件下载已取消", "")
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "聊天隐私组件下载已取消", "")
            else:
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(
                True,
                f"聊天隐私组件 {self.release.version} 已下载",
                str(path),
            )


class PackExportWorker(QObject):
    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        game_dir: Path,
        version_id: str,
        output_path: Path,
        name: str = "",
        description: str = "",
        options: PackOptions | None = None,
        isolated: bool = True,
        base_pack: Path | None = None,
        repair_missing: bool = False,
        source: str = "official",
        threads: int = 8,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.game_dir = Path(game_dir)
        self.version_id = version_id
        self.output_path = Path(output_path)
        self.name = name
        self.description = description
        self.options = options or PackOptions()
        self.isolated = isolated
        self.base_pack = Path(base_pack) if base_pack else None
        self.repair_missing = bool(repair_missing)
        self.source = source
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            if self.repair_missing:
                self.progress.emit(1, "补齐完整离线所需文件…")
                self.log_line.emit(
                    "完整离线检查未通过，先补齐客户端、依赖库和资源文件…"
                )
                installer = Installer(
                    self.game_dir,
                    source=self.source,
                    progress_cb=lambda p, m: self.progress.emit(p, m),
                    log_cb=lambda m: self.log_line.emit(m),
                    cancel_event=self.cancel_event,
                    threads=self.threads,
                )
                installer.install(
                    self.version_id,
                    verify=False,
                    check_assets=True,
                )
            path = export_pack(
                self.game_dir,
                self.version_id,
                self.output_path,
                name=self.name,
                description=self.description,
                options=self.options,
                isolated=self.isolated,
                base_pack=self.base_pack,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "打包已取消", "")
            else:
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(True, f"整合包已保存到 {path}", str(path))


class PackImportWorker(QObject):
    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        pack_path: Path,
        game_dir: Path,
        version_id: str,
        overwrite: bool = False,
        resume: bool = False,
        isolated: bool = True,
        source: str = "official",
        threads: int = 8,
        base_pack: Path | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.pack_path = Path(pack_path)
        self.game_dir = Path(game_dir)
        self.version_id = version_id
        self.overwrite = bool(overwrite)
        self.resume = bool(resume)
        self.isolated = bool(isolated)
        self.source = source
        self.threads = max(1, min(64, int(threads)))
        self.base_pack = Path(base_pack) if base_pack else None
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            result = import_pack(
                self.pack_path,
                self.game_dir,
                self.version_id,
                overwrite=self.overwrite,
                resume=self.resume,
                isolated=self.isolated,
                source=self.source,
                threads=self.threads,
                base_pack=self.base_pack,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "导入已取消", "")
            else:
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(
                True,
                f"已导入 {result.imported_files} 个文件"
                + (
                    f"，跳过 {result.skipped_files} 个已存在文件"
                    if result.skipped_files
                    else ""
                ),
                result.version_id,
            )


class ServerPackExportWorker(QObject):
    """把服务端（世界、玩家、权限、配置）打包成 ZIP 或文件夹。"""

    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        info: ServerInfo,
        output_path: Path,
        as_zip: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.info = info
        self.output_path = Path(output_path)
        self.as_zip = bool(as_zip)
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            path = export_server(
                self.info,
                self.output_path,
                as_zip=self.as_zip,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
            )
        except ServerPackCancelled:
            self.finished.emit(False, "打包已取消", "")
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "打包已取消", "")
            else:
                self.log_line.emit(str(exc))
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(True, f"服务端已打包到 {path}", str(path))


class ServerPackImportWorker(QObject):
    """从 ZIP 或文件夹导入服务端，保留世界、玩家与权限数据。"""

    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        source: Path,
        name: str = "",
        servers_dir: Path | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.source = Path(source)
        self.name = str(name or "")
        self.servers_dir = Path(servers_dir) if servers_dir else None
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            folder = import_server_pack(
                self.source,
                name=self.name,
                servers_dir=self.servers_dir,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
            )
        except ServerPackCancelled:
            self.finished.emit(False, "导入已取消", "")
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "导入已取消", "")
            else:
                self.log_line.emit(str(exc))
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(True, "服务端导入完成", folder)


class ModrinthPackImportWorker(QObject):
    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        pack_path: Path,
        game_dir: Path,
        version_id: str,
        java_path: str = "",
        overwrite: bool = False,
        resume: bool = False,
        isolated: bool = True,
        source: str = "official",
        threads: int = 8,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.pack_path = Path(pack_path)
        self.game_dir = Path(game_dir)
        self.version_id = version_id
        self.java_path = str(java_path or "")
        self.overwrite = bool(overwrite)
        self.resume = bool(resume)
        self.isolated = bool(isolated)
        self.source = source
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            result = import_modrinth_pack(
                self.pack_path,
                self.game_dir,
                self.version_id,
                java_path=self.java_path,
                overwrite=self.overwrite,
                resume=self.resume,
                isolated=self.isolated,
                source=self.source,
                threads=self.threads,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "导入已取消", "")
            else:
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(
                True,
                f"已下载 {result.downloaded_files} 个文件，"
                f"导入 {result.imported_files} 个文件"
                + (
                    f"，复用本地 {result.reused_files} 个文件"
                    if result.reused_files
                    else ""
                )
                + (
                    f"，跳过 {result.skipped_files} 个已存在文件"
                    if result.skipped_files
                    else ""
                ),
                result.version_id,
            )


class CurseForgePackImportWorker(QObject):
    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        pack_path: Path,
        game_dir: Path,
        version_id: str,
        java_path: str = "",
        overwrite: bool = False,
        resume: bool = False,
        isolated: bool = True,
        source: str = "official",
        threads: int = 8,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.pack_path = Path(pack_path)
        self.game_dir = Path(game_dir)
        self.version_id = version_id
        self.java_path = str(java_path or "")
        self.overwrite = bool(overwrite)
        self.resume = bool(resume)
        self.isolated = bool(isolated)
        self.source = source
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            result = import_curseforge_pack(
                self.pack_path,
                self.game_dir,
                self.version_id,
                java_path=self.java_path,
                overwrite=self.overwrite,
                resume=self.resume,
                isolated=self.isolated,
                source=self.source,
                threads=self.threads,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "导入已取消", "")
            else:
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(
                True,
                f"已下载 {result.downloaded_files} 个文件，"
                f"导入 {result.imported_files} 个文件"
                + (
                    f"，跳过 {result.skipped_files} 个已存在文件"
                    if result.skipped_files
                    else ""
                ),
                result.version_id,
            )


class VersionZipImportWorker(QObject):
    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        zip_path: Path,
        game_dir: Path,
        version_id: str,
        candidate_json: str = "",
        overwrite: bool = False,
        resume: bool = False,
        isolated: bool = True,
        complete: bool = True,
        source: str = "official",
        threads: int = 8,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.zip_path = Path(zip_path)
        self.game_dir = Path(game_dir)
        self.version_id = version_id
        self.candidate_json = candidate_json
        self.overwrite = bool(overwrite)
        self.resume = bool(resume)
        self.isolated = bool(isolated)
        self.complete = bool(complete)
        self.source = source
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            result = import_version_zip(
                self.zip_path,
                self.game_dir,
                self.version_id,
                candidate_json=self.candidate_json,
                overwrite=self.overwrite,
                resume=self.resume,
                isolated=self.isolated,
                complete=self.complete,
                source=self.source,
                threads=self.threads,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "导入已取消", "")
            else:
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(
                True,
                f"已导入 {result.imported_files} 个文件"
                + (
                    f"，跳过 {result.skipped_files} 个已存在文件"
                    if result.skipped_files
                    else ""
                ),
                result.version_id,
            )


class ContainerImportWorker(QObject):
    """批量导入一个文件夹里的多个版本文件夹 / 版本 ZIP。"""

    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, object)

    def __init__(
        self,
        items: list[ContainerItem],
        game_dir: Path,
        *,
        complete: bool = True,
        isolated: bool = True,
        source: str = "official",
        threads: int = 8,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.items = list(items)
        self.game_dir = Path(game_dir)
        self.complete = bool(complete)
        self.isolated = bool(isolated)
        self.source = source
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            result = import_container(
                self.items,
                self.game_dir,
                complete=self.complete,
                isolated=self.isolated,
                source=self.source,
                threads=self.threads,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "导入已取消", None)
            else:
                self.finished.emit(False, str(exc), None)
        else:
            message = f"已导入 {len(result.imported)} 个版本"
            if result.errors:
                message += f"，{len(result.errors)} 个失败"
            self.finished.emit(bool(result.imported), message, result)


class LocalContentImportWorker(QObject):
    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, object)

    def __init__(
        self,
        sources: list[Path],
        game_dir: Path,
        version_id: str,
        isolated: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.sources = [Path(item) for item in sources]
        self.game_dir = Path(game_dir)
        self.version_id = version_id
        self.isolated = bool(isolated)
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            result = install_local_contents(
                self.sources,
                self.game_dir,
                self.version_id,
                isolated=self.isolated,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "导入已取消", None)
            else:
                self.finished.emit(False, str(exc), None)
        else:
            self.finished.emit(
                True,
                f"已导入 {result.imported_files} 个文件"
                + (
                    f"，跳过 {result.skipped_files} 个同名文件"
                    if result.skipped_files
                    else ""
                ),
                result,
            )


class ResourcePackImportWorker(QObject):
    progress = Signal(int)
    finished = Signal(bool, str, object)

    def __init__(
        self,
        sources: list[Path],
        dest_dir: Path,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.sources = [Path(item) for item in sources]
        self.dest_dir = Path(dest_dir)
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            imported, errors = import_resource_packs(
                self.sources,
                self.dest_dir,
                progress_cb=lambda done, total: self.progress.emit(
                    int(done * 100 / max(1, total))
                ),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            self.finished.emit(False, str(exc), {"imported": [], "errors": [str(exc)]})
            return
        if self.cancel_event.is_set():
            self.finished.emit(False, "导入已取消", {"imported": imported, "errors": errors})
            return
        if not imported:
            message = errors[0] if errors else "没有导入任何材质包"
            self.finished.emit(False, message, {"imported": [], "errors": errors})
            return
        message = f"已导入 {len(imported)} 个材质包"
        if errors:
            message += f"，{len(errors)} 个失败"
        self.finished.emit(
            True, message, {"imported": imported, "errors": errors}
        )


class VersionFolderImportWorker(QObject):
    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        folder: Path,
        game_dir: Path,
        version_id: str = "",
        candidate_json: str | Path = "",
        complete: bool = True,
        isolated: bool = True,
        source: str = "official",
        threads: int = 8,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.folder = Path(folder)
        self.game_dir = Path(game_dir)
        self.version_id = version_id
        self.candidate_json = str(candidate_json or "")
        self.complete = bool(complete)
        self.isolated = bool(isolated)
        self.source = source
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            result = import_version_folder(
                self.folder,
                self.game_dir,
                self.version_id,
                candidate_json=self.candidate_json,
                complete=self.complete,
                source=self.source,
                threads=self.threads,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "导入已取消", "")
            else:
                self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(
                True,
                f"已直接复制 {result.imported_files} 个文件"
                + (
                    f"，跳过 {result.skipped_files} 个已有依赖文件"
                    if result.skipped_files
                    else ""
                ),
                result.version_id,
            )


class PackFetchWorker(QObject):
    """从链接下载压缩包到缓存目录，随后由对话框读取并确认导入。"""

    progress = Signal(int, str)
    finished = Signal(str, str)

    def __init__(
        self,
        url: str,
        threads: int = 8,
        parent: QObject | None = None,
        inspect_result: bool = True,
        default_suffix: str = ".dklpack",
    ) -> None:
        super().__init__(parent)
        self.url = str(url or "").strip()
        self.threads = max(1, min(64, int(threads)))
        self.inspect_result = bool(inspect_result)
        self.default_suffix = str(default_suffix or ".dklpack")
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        parsed = urlparse(self.url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            self.finished.emit("", "请输入 http:// 或 https:// 开头的下载链接")
            return
        filename = Path(unquote(parsed.path or "")).name
        if not filename.lower().endswith((".dklpack", ".mrpack", ".zip")):
            filename = f"Darkitten-Archive-{int(time.time())}{self.default_suffix}"
        safe_name = "".join(
            ch if ch not in r'<>:"/\|?*' and ord(ch) >= 32 else "-"
            for ch in filename
        ) or f"Darkitten-Archive{self.default_suffix}"
        cache = APP_DIR / "cache" / "packs"
        cache.mkdir(parents=True, exist_ok=True)
        target = cache / f"{uuid.uuid4().hex[:8]}-{safe_name}"
        last = [0]

        def report(done: int, total: int) -> None:
            if self.cancel_event.is_set():
                return
            percent = int(done * 100 / total) if total else min(95, last[0] + 1)
            if percent != last[0]:
                last[0] = percent
                self.progress.emit(
                    percent,
                    f"下载压缩包 {percent}%"
                    + (f" · {done / 1024 / 1024:.1f}/{total / 1024 / 1024:.1f} MB" if total else ""),
                )

        try:
            self.progress.emit(0, "连接下载服务器…")
            download_to_file(
                self.url,
                target,
                cancel_event=self.cancel_event,
                progress_cb=report,
                connections=min(6, max(2, self.threads // 2)),
            )
            if self.cancel_event.is_set():
                self.finished.emit("", "下载已取消")
                return
            if self.inspect_result:
                info = inspect_pack(target)
                label = info.name
            else:
                label = Path(safe_name).stem
        except DownloadCancelled:
            self.finished.emit("", "下载已取消")
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit("", "下载已取消")
            else:
                self.finished.emit("", str(exc))
        else:
            self.progress.emit(100, f"下载完成 · {label}")
            self.finished.emit(str(target), "")


class ManifestWorker(QObject):
    ready = Signal(object, str)

    def __init__(self, source: str = "official", force: bool = False, parent=None) -> None:
        super().__init__(parent)
        self.source = source
        self.force = force

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            data = get_manifest(self.source, force=self.force)
            self.ready.emit(data, "")
        except Exception as exc:
            self.ready.emit(None, str(exc))


class JavaDetectWorker(QObject):
    ready = Signal(object)

    def __init__(self, preferred: str = "", parent=None) -> None:
        super().__init__(parent)
        self.preferred = preferred

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            data = detect_java_installs(self.preferred)
        except Exception:
            data = []
        self.ready.emit(data)


class BrowserLoginWorker(QObject):
    url_ready = Signal(str)
    status = Signal(str)
    finished = Signal(object, str)

    def __init__(
        self, client_id: str, email: str = "", parent=None
    ) -> None:
        super().__init__(parent)
        self.client_id = client_id
        self.email = email
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            account = login_with_browser(
                self.client_id,
                login_hint=self.email,
                on_url=self.url_ready.emit,
                on_status=self.status.emit,
                cancel_event=self.cancel_event,
            )
        except MicrosoftAuthCancelled:
            self.finished.emit(None, "登录已取消")
        except Exception as exc:
            self.finished.emit(None, str(exc))
        else:
            self.finished.emit(account, "")

    def cancel(self) -> None:
        self.cancel_event.set()


class DeviceLoginWorker(QObject):
    code_ready = Signal(object)
    status = Signal(str)
    finished = Signal(object, str)

    def __init__(self, client_id: str, parent=None) -> None:
        super().__init__(parent)
        self.client_id = client_id
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            account = login_with_device_code(
                self.client_id,
                on_code=self.code_ready.emit,
                on_status=self.status.emit,
                cancel_event=self.cancel_event,
            )
        except MicrosoftAuthCancelled:
            self.finished.emit(None, "登录已取消")
        except Exception as exc:
            self.finished.emit(None, str(exc))
        else:
            self.finished.emit(account, "")

    def cancel(self) -> None:
        self.cancel_event.set()


class LoaderVersionsWorker(QObject):
    ready = Signal(object, str)

    def __init__(self, kind: str, mc_version: str, parent=None) -> None:
        super().__init__(parent)
        self.kind = kind
        self.mc_version = mc_version

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            data = loader_versions(self.kind, self.mc_version)
        except Exception as exc:
            self.ready.emit([], str(exc))
        else:
            self.ready.emit(data, "")


class MigrationPlanWorker(QObject):
    """在后台线程统计迁移内容，供预览面板显示。

    迁移预览要遍历源版本的存档、配置和 Mod 目录，版本越大耗时越长。
    放在 UI 线程上会让切换模式、勾选分类时卡住，这里改成后台扫描，
    结果带着 token 回传，过期的结果直接丢弃。
    """

    ready = Signal(int, object, str)

    def __init__(
        self,
        token: int,
        game_dir: Path,
        source_id: str,
        target_id: str,
        categories,
        *,
        isolated: bool = True,
        content_id: str = "",
        config=None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.token = int(token)
        self.game_dir = Path(game_dir)
        self.source_id = str(source_id)
        self.target_id = str(target_id)
        self.categories = list(categories or [])
        self.isolated = bool(isolated)
        self.content_id = str(content_id or "")
        self.config = config

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            plan = collect_migration_plan(
                self.game_dir,
                self.source_id,
                self.target_id,
                self.categories,
                isolated=self.isolated,
                content_id=self.content_id,
                config=self.config,
            )
        except MigrationError as exc:
            # 迁移相关的错误文案本身就是给用户看的，原样带回。
            self._emit(None, str(exc))
        except Exception as exc:
            self._emit(None, f"无法读取迁移内容：{exc}")
        else:
            self._emit(plan, "")

    def _emit(self, plan, error: str) -> None:
        try:
            self.ready.emit(self.token, plan, error)
        except RuntimeError:
            # 对话框已经关掉，信号宿主没了，直接丢弃结果。
            return


class LoaderInstallWorker(QObject):
    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        game_dir: Path,
        mc_version: str,
        kind: str,
        loader_version: str,
        java_path: str = "",
        source: str = "official",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.game_dir = Path(game_dir)
        self.mc_version = mc_version
        self.kind = kind
        self.loader_version = loader_version
        self.java_path = java_path
        self.source = source
        self.cancel_event = threading.Event()
        self._process: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            version_id = install_loader(
                self.game_dir,
                self.mc_version,
                self.kind,
                self.loader_version,
                java_path=self.java_path,
                source=self.source,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
                process_cb=self._set_process,
            )
        except InstallCancelled:
            self.finished.emit(False, "安装已取消", "")
        except Exception as exc:
            self.log_line.emit(str(exc))
            self.finished.emit(False, str(exc), "")
        else:
            self.finished.emit(True, "安装完成", version_id)

    def _set_process(self, proc: subprocess.Popen | None) -> None:
        with self._lock:
            self._process = proc
            cancelled = self.cancel_event.is_set()
        if proc is not None and cancelled:
            try:
                proc.terminate()
            except Exception:
                pass

    def cancel(self) -> None:
        self.cancel_event.set()
        with self._lock:
            proc = self._process
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass


class MigrationWorker(QObject):
    """按需安装目标 MC / 加载器，再把存档/配置/Mod 迁移到目标版本。

    目标有三种：
    - 另一个已安装版本（``target_id``，不安装任何东西）；
    - 指定 MC 版本的原版（``target_mc`` 且不带加载器，必要时安装原版并
      解除该 MC 版本当前绑定的加载器）；
    - 指定 MC 版本上的新加载器（``target_mc`` + ``loader_kind``）。

    加载器只是绑定在原版版本上的 profile，游戏内容永远读原版版本的目录
    （``prepare_launch`` 的 instance_id 取 summary.base_id）。所以换加载器
    不是把内容复制到新加载器目录，而是在对应 MC 目录里就地重配 Mod，并把
    新加载器绑定到该 MC 版本上。
    """

    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str, str, str)

    def __init__(
        self,
        game_dir: Path,
        source_id: str,
        target_id: str = "",
        categories=None,
        match_mods: bool = True,
        copy_unmatched: bool = True,
        overwrite: bool = False,
        isolated: bool = True,
        loader_kind: str = "",
        loader_version: str = "",
        java_path: str = "",
        source: str = "auto",
        threads: int = 8,
        config=None,
        parent: QObject | None = None,
        target_mc: str = "",
    ) -> None:
        super().__init__(parent)
        self.game_dir = Path(game_dir)
        self.source_id = source_id
        self.target_id = target_id
        self.target_mc = str(target_mc or "").strip()
        self.config = config
        self.categories = list(categories or [])
        self.match_mods = bool(match_mods)
        self.copy_unmatched = bool(copy_unmatched)
        self.overwrite = bool(overwrite)
        self.isolated = bool(isolated)
        self.loader_kind = loader_kind
        self.loader_version = loader_version
        self.java_path = java_path
        self.source = source
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()
        self._process: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()
        with self._lock:
            proc = self._process
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    def _set_process(self, proc: subprocess.Popen | None) -> None:
        with self._lock:
            self._process = proc
            cancelled = self.cancel_event.is_set()
        if proc is not None and cancelled:
            try:
                proc.terminate()
            except Exception:
                pass

    def _run(self) -> None:
        target_id = self.target_id
        bound_id = ""
        # 空值让 collect_migration_plan 自己解析目标对应的原版版本目录；
        # 指定 MC 版本或加载器时需要显式给出内容目录。
        content_id = ""
        try:
            source_mc = self._source_mc()
            desired_mc = self.target_mc or source_mc
            change_mode = bool(self.target_mc)
            loader_span = 45 if (self.loader_kind or change_mode) else 0
            base = 0
            if change_mode and desired_mc and not self._version_ready(desired_mc):
                self.progress.emit(1, f"正在安装 Minecraft {desired_mc}…")
                self._install_vanilla(desired_mc, 1, 35)
                base = 35
            if self.loader_kind:
                from .loaders import LOADER_NAMES, install_loader

                name = LOADER_NAMES.get(self.loader_kind, self.loader_kind)
                self.progress.emit(
                    max(1, base), f"正在安装 {name} {self.loader_version}…"
                )
                span = max(1, loader_span - base)
                target_id = install_loader(
                    self.game_dir,
                    desired_mc,
                    self.loader_kind,
                    self.loader_version,
                    java_path=self.java_path,
                    source=self.source,
                    progress_cb=lambda p, m: self.progress.emit(
                        max(base, min(loader_span, base + int(p * span / 100))), m
                    ),
                    log_cb=self.log_line.emit,
                    cancel_event=self.cancel_event,
                    process_cb=self._set_process,
                )
                self.log_line.emit(f"加载器安装完成：{target_id}")
                instance_id = self._instance_for_source(desired_mc)
                if instance_id:
                    # 实例自己是一条游戏版本、只是继承了加载器 profile 时，
                    # 原地改写继承关系即可换加载器，不再新建游戏版本。
                    if not self._replace_instance_loader(instance_id, target_id):
                        raise MigrationError(
                            f"无法替换 {instance_id} 的加载器配置"
                        )
                    content_id = instance_id
                    bound_id = instance_id
                else:
                    # MC 内容全在原版版本目录里，加载器只是换一套启动配置。
                    content_id = (
                        self._content_version(target_id)
                        or desired_mc
                        or self.source_id
                    )
                    bound_id = self._bind_loader(content_id, target_id)
                if bound_id:
                    self.log_line.emit(f"已把 {bound_id} 的加载器切换为 {target_id}")
                self.progress.emit(loader_span, "加载器已就绪，开始重配 Mod…")
            elif change_mode:
                # 切换为原版：必要时安装目标 MC，并解除该版本上的加载器绑定。
                target_id = desired_mc
                instance_id = self._instance_for_source(desired_mc)
                if instance_id:
                    if not self._replace_instance_loader(instance_id, ""):
                        raise MigrationError(
                            f"无法把 {instance_id} 切换回原版配置"
                        )
                    content_id = instance_id
                    bound_id = instance_id
                    self._bind_loader(instance_id, "")
                    if bound_id:
                        self.log_line.emit(f"已把 {bound_id} 切换为原版")
                else:
                    content_id = desired_mc
                    if self.cancel_event.is_set():
                        raise MigrationCancelled()
                    bound_id = self._bind_loader(desired_mc, "")
                    if bound_id:
                        self.log_line.emit(f"已把 {bound_id} 切换为原版")
                self.progress.emit(loader_span, "目标版本已就绪，开始迁移…")

            if self.cancel_event.is_set():
                raise MigrationCancelled()
            plan = collect_migration_plan(
                self.game_dir,
                self.source_id,
                target_id,
                self.categories,
                isolated=self.isolated,
                content_id=content_id,
                config=self.config,
            )
            for key, count in plan.file_counts.items():
                if count:
                    from .migration import CATEGORY_NAMES

                    self.log_line.emit(
                        f"{CATEGORY_NAMES.get(key, key)}：{count} 项"
                    )
            base = loader_span
            span = 100 - base
            report = run_migration(
                plan,
                match_mods=self.match_mods,
                copy_unmatched=self.copy_unmatched,
                overwrite=self.overwrite,
                progress_cb=lambda p, m: self.progress.emit(
                    max(base, min(99, base + int(p * span / 100))), m
                ),
                log_cb=self.log_line.emit,
                cancel_event=self.cancel_event,
                threads=self.threads,
            )
            for warning in report.warnings:
                self.log_line.emit("提醒：" + warning)
            self.progress.emit(100, "迁移完成")
            self.finished.emit(True, report.summary(), target_id, bound_id)
        except MigrationCancelled:
            self.finished.emit(False, "迁移已取消", target_id, bound_id)
        except (MigrationError, Exception) as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "迁移已取消", target_id, bound_id)
            else:
                self.log_line.emit(str(exc))
                self.finished.emit(False, str(exc), target_id, bound_id)

    def _source_mc(self) -> str:
        from .versions import base_version, resolve_version

        resolved = resolve_version(self.game_dir, self.source_id)
        return base_version(resolved)

    def _content_version(self, loader_id: str) -> str:
        """新加载器对应的原版版本 ID，也就是内容所在的目录名。"""
        from .migration import content_version_id
        from .versions import resolve_version

        try:
            resolved = resolve_version(self.game_dir, loader_id)
        except Exception:
            return ""
        return content_version_id(self.game_dir, resolved, loader_id)

    def _instance_for_source(self, desired_mc: str) -> str:
        """源版本是不是「JSON 直接继承加载器 profile」的游戏实例。

        这种实例换加载器时要改写它自己的 ``inheritsFrom``，而不是把新的
        加载器绑到原版版本上；否则用户会看到又冒出一个同名 MC 的新版本。
        """
        from .versions import base_version, instance_loader_profile, resolve_version

        try:
            resolved = resolve_version(self.game_dir, self.source_id)
            if str(desired_mc or "") != base_version(resolved):
                return ""
            return (
                self.source_id
                if instance_loader_profile(self.game_dir, self.source_id)
                else ""
            )
        except Exception:
            return ""

    def _replace_instance_loader(self, instance_id: str, loader_id: str) -> bool:
        from .versions import set_instance_loader

        try:
            return set_instance_loader(self.game_dir, instance_id, loader_id)
        except Exception as exc:
            self.log_line.emit(f"{instance_id}: 替换加载器失败（{exc}）")
            return False

    def _version_ready(self, version_id: str) -> bool:
        """目标原版版本是否已完整安装，避免切换版本时重复下载。"""
        from .versions import check_installation, find_version_json, resolve_version

        try:
            if find_version_json(self.game_dir, version_id) is None:
                return False
            resolved = resolve_version(self.game_dir, version_id)
            return not check_installation(
                self.game_dir, resolved, check_assets=True
            )
        except Exception:
            return False

    def _install_vanilla(self, version_id: str, start: int, end: int) -> None:
        """安装目标 MC 原版；已安装时只做一次轻量检查。"""
        span = max(1, end - start)
        installer = Installer(
            self.game_dir,
            source=self.source,
            progress_cb=lambda p, m: self.progress.emit(
                max(start, min(end, start + int(p * span / 100))), m
            ),
            log_cb=self.log_line.emit,
            cancel_event=self.cancel_event,
            threads=self.threads,
        )
        installer.install(version_id, check_assets=True)

    def _bind_loader(self, game_id: str, loader_id: str) -> str:
        """绑定加载器；``loader_id`` 为空表示切换回原版。"""
        if not game_id:
            return ""
        config = self.config
        try:
            if config is None:
                from .config import Config

                config = Config.load()
            config.bind_loader(game_id, loader_id)
            config.save()
        except Exception as exc:
            self.log_line.emit(f"加载器绑定写入失败（{exc}），请在加载器页面手动选择")
            return ""
        return game_id


class ModSearchWorker(QObject):
    ready = Signal(object, str, int)

    def __init__(
        self,
        query: str,
        loader: str,
        game_version: str,
        offset: int = 0,
        limit: int = 20,
        parent=None,
        source: str = "modrinth",
        content_type: str = "mod",
    ) -> None:
        super().__init__(parent)
        self.query = query
        self.loader = loader
        self.game_version = game_version
        self.offset = offset
        self.limit = limit
        self.source = str(source or "modrinth").lower()
        self.content_type = str(content_type or "mod").lower()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            search = (
                search_curseforge_mods
                if self.source == "curseforge"
                else search_mods
            )
            kwargs = {
                "loader": self.loader,
                "game_version": self.game_version,
                "limit": self.limit,
                "offset": self.offset,
            }
            if self.source == "curseforge":
                kwargs["content_type"] = self.content_type
            else:
                kwargs["project_type"] = self.content_type
            data = search(self.query, **kwargs)
        except Exception as exc:
            self.ready.emit(None, str(exc), self.offset)
        else:
            self.ready.emit(data, "", self.offset)


class ModProjectWorker(QObject):
    ready = Signal(str, object, str)

    def __init__(
        self, project_id: str, parent=None, source: str = "modrinth"
    ) -> None:
        super().__init__(parent)
        self.project_id = project_id
        self.source = str(source or "modrinth").lower()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            fetch = (
                fetch_curseforge_project
                if self.source == "curseforge"
                else fetch_project
            )
            data = fetch(self.project_id)
        except Exception as exc:
            self.ready.emit(self.project_id, None, str(exc))
        else:
            self.ready.emit(self.project_id, data, "")


class ModProjectsWorker(QObject):
    ready = Signal(object, str)

    def __init__(
        self, project_ids: list[str], parent=None, source: str = "modrinth"
    ) -> None:
        super().__init__(parent)
        self.project_ids = list(dict.fromkeys(project_ids))
        self.source = str(source or "modrinth").lower()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            fetch = (
                fetch_curseforge_projects
                if self.source == "curseforge"
                else fetch_projects
            )
            data = fetch(self.project_ids)
        except Exception as exc:
            self.ready.emit({}, str(exc))
        else:
            self.ready.emit(data, "")


class ImageFetchWorker(QObject):
    ready = Signal(str, object)

    def __init__(self, url: str, parent=None) -> None:
        super().__init__(parent)
        self.url = url

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            image = fetch_image(self.url)
        except Exception:
            image = None
        self.ready.emit(self.url, image)


class ModVersionsWorker(QObject):
    ready = Signal(object, str)

    def __init__(
        self,
        project_id: str,
        loader: str,
        game_version: str,
        parent=None,
        source: str = "modrinth",
        content_type: str = "mod",
    ) -> None:
        super().__init__(parent)
        self.project_id = project_id
        self.loader = loader
        self.game_version = game_version
        self.source = str(source or "modrinth").lower()
        self.content_type = str(content_type or "mod").lower()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            fetch = (
                fetch_curseforge_mod_versions
                if self.source == "curseforge"
                else fetch_mod_versions
            )
            data = fetch(
                self.project_id,
                self.loader,
                self.game_version,
                content_type=self.content_type,
            )
        except Exception as exc:
            self.ready.emit([], str(exc))
        else:
            self.ready.emit(data, "")


class ModListScanWorker(QObject):
    """在后台扫描 mods 目录，避免打开模组页时同步读上百个 jar。"""

    finished = Signal(object, object, object, str)  # mods, stamp, mods_dir, error

    def __init__(self, mods_dir: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.mods_dir = Path(mods_dir)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        from .mods import list_mods, mods_dir_signature

        try:
            stamp = mods_dir_signature(self.mods_dir)
            mods = list_mods(self.mods_dir)
        except Exception as exc:
            self.finished.emit([], (), self.mods_dir, str(exc))
        else:
            self.finished.emit(mods, stamp, self.mods_dir, "")


class ModConflictCheckWorker(QObject):
    """扫描 Mod 元数据并解析最近的游戏日志，找出真正导致崩溃的原因。"""

    finished = Signal(object, object, str, object, object, object)

    def __init__(
        self,
        mods_dir: Path,
        target_loader: str = "",
        parent: QObject | None = None,
        game_dir: Path | None = None,
        log_dir: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.mods_dir = Path(mods_dir)
        self.target_loader = str(target_loader or "")
        self.game_dir = Path(game_dir) if game_dir is not None else None
        self.log_dir = Path(log_dir) if log_dir is not None else None

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        from .game_health import client_log_paths, scan_logs

        try:
            issues, descriptors = scan_mod_issues(
                self.mods_dir,
                target_loader=self.target_loader,
            )
        except Exception as exc:
            self.finished.emit([], [], str(exc), [], [], [])
            return
        log_issues: list = []
        missing: list[str] = []
        checked: list[str] = []
        try:
            game_dir = self.game_dir or self.mods_dir.parent
            log_dir = self.log_dir or APP_DIR / "logs"
            log_issues, missing, checked = scan_logs(
                client_log_paths(game_dir, log_dir)
            )
        except Exception:
            pass
        self.finished.emit(issues, descriptors, "", log_issues, missing, checked)


class ServerHealthCheckWorker(QObject):
    """扫描服务端插件/Mod 与最近日志，结果交给服务端检查对话框。"""

    finished = Signal(object)

    def __init__(self, info: ServerInfo, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.info = info

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            from .server_health import check_server_health

            health = check_server_health(self.info)
        except Exception as exc:
            health = exc
        self.finished.emit(health)


class ModUpdateCheckWorker(QObject):
    progress = Signal(int, int, str)
    finished = Signal(object, object)

    def __init__(
        self,
        mods: list[ModInfo],
        game_version: str = "",
        loader: str = "",
        parent: QObject | None = None,
        content_type: str = "mod",
    ) -> None:
        super().__init__(parent)
        self.mods = list(mods)
        self.game_version = str(game_version or "")
        self.loader = str(loader or "")
        self.content_type = str(content_type or "mod").lower()
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            updates, errors = check_mod_updates(
                self.mods,
                self.game_version,
                self.loader,
                content_type=self.content_type,
                progress_cb=lambda done, total, name: self.progress.emit(
                    done, total, name
                ),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            self.finished.emit([], [str(exc)])
        else:
            self.finished.emit(updates, errors)

    def cancel(self) -> None:
        self.cancel_event.set()


class ModUpdateApplyWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        updates: list[ModUpdate],
        mods_dir: Path,
        threads: int = 8,
        parent: QObject | None = None,
        label: str = "Mod",
    ) -> None:
        super().__init__(parent)
        self.updates = list(updates)
        self.mods_dir = Path(mods_dir)
        self.threads = max(1, min(64, int(threads)))
        self.label = str(label or "Mod")
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            paths, errors = apply_mod_updates(
                self.updates,
                self.mods_dir,
                threads=self.threads,
                progress_cb=lambda percent, message: self.progress.emit(
                    percent, message
                ),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            self.finished.emit(False, str(exc), "")
            return
        if errors:
            message = "；".join(errors[:3])
            if len(errors) > 3:
                message += f"；另有 {len(errors) - 3} 个失败"
            self.finished.emit(
                bool(paths),
                f"更新完成 {len(paths)} 个，失败 {len(errors)} 个：{message}",
                paths[-1].name if paths else "",
            )
            return
        self.finished.emit(
            True,
            f"已更新 {len(paths)} 个{self.label}",
            paths[-1].name if paths else "",
        )

    def cancel(self) -> None:
        self.cancel_event.set()


class ModDownloadWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        version: dict[str, Any],
        mods_dir: Path,
        threads: int = 8,
        parent=None,
        source: str = "",
        metadata: dict | None = None,
    ) -> None:
        super().__init__(parent)
        self.version = version
        self.mods_dir = Path(mods_dir)
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()
        self.metadata = dict(metadata or {})
        self.source = str(
            source or version.get("source") or "modrinth"
        ).lower()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            download = (
                download_curseforge_mod_file
                if self.source == "curseforge"
                else download_mod_file
            )
            path = download(
                self.version,
                self.mods_dir,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                cancel_event=self.cancel_event,
                threads=self.threads,
            )
        except DownloadCancelled:
            self.finished.emit(False, "下载已取消", "")
        except Exception as exc:
            self.finished.emit(False, str(exc), "")
        else:
            if self.metadata:
                try:
                    from .mods import remember_downloaded_mod

                    remember_downloaded_mod(self.mods_dir, path, self.metadata)
                except Exception:
                    pass
            self.finished.emit(True, "下载完成", path.name)

    def cancel(self) -> None:
        self.cancel_event.set()


class ModDependencyWorker(QObject):
    """一次性补全缺失的必需前置 Mod。

    只下载真正缺失的项目：已安装或已禁用的会在启动时重新扫描并跳过，
    避免用户点一次补全就多装一份重复 jar。同一个项目只处理一次，
    多个前置互相依赖时也不会重复下载。
    """

    progress = Signal(int, str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        deps: list[dict],
        mods_dir: Path,
        *,
        loader: str = "",
        game_version: str = "",
        source: str = "modrinth",
        threads: int = 8,
        projects: dict[str, dict] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.deps = [dict(dep) for dep in deps if isinstance(dep, dict)]
        self.mods_dir = Path(mods_dir)
        self.loader = str(loader or "")
        self.game_version = str(game_version or "")
        self.source = "curseforge" if str(source).lower() == "curseforge" else "modrinth"
        self.threads = max(1, min(32, int(threads or 8)))
        self.projects = dict(projects or {})
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _project_info(self, project_id: str) -> dict:
        info = self.projects.get(project_id)
        return dict(info) if isinstance(info, dict) else {}

    def _name_for(self, project_id: str, dep: dict) -> str:
        info = self._project_info(project_id)
        name = str(
            info.get("title")
            or info.get("slug")
            or dep.get("file_name")
            or project_id
        ).strip()
        if name.lower().endswith(".jar"):
            name = name[:-4]
        return name or project_id

    def _version_for(self, project_id: str, version_id: str) -> dict:
        if self.source == "curseforge":
            if version_id:
                return fetch_curseforge_file(project_id, version_id)
            versions = fetch_curseforge_mod_versions(
                project_id, self.loader, self.game_version
            )
        else:
            if version_id:
                return fetch_version(version_id)
            versions = fetch_mod_versions(
                project_id, self.loader, self.game_version
            )
        if not versions:
            raise RuntimeError("没有适配当前游戏版本与加载器的文件")
        return versions[0]

    def _metadata(
        self, project_id: str, dep: dict, version: dict
    ) -> tuple[dict, str]:
        from .modrinth import primary_file

        project = self._project_info(project_id)
        file = primary_file(version) or {}
        filename = str(file.get("filename") or "")
        hashes = file.get("hashes") if isinstance(file.get("hashes"), dict) else {}
        metadata = {
            **project,
            "project_id": project_id,
            "title": str(
                project.get("title")
                or project.get("slug")
                or self._name_for(project_id, dep)
            ),
            "source": self.source,
            "source_label": (
                "CurseForge" if self.source == "curseforge" else "Modrinth"
            ),
            "version_id": str(version.get("id") or ""),
            "file_id": str(version.get("id") or ""),
            "file_name": filename,
            "sha1": str(hashes.get("sha1") or ""),
            "content_type": "mod",
            "game_version": self.game_version,
            "loader": self.loader,
        }
        return metadata, filename

    def _run(self) -> None:
        from .mods import dependency_status, remember_downloaded_mod

        try:
            status = dependency_status(self.mods_dir, self.deps)
            pending: list[dict] = []
            seen: set[str] = set()
            disabled: list[str] = []
            for dep in self.deps:
                project_id = str(dep.get("project_id") or "")
                if not project_id or project_id in seen:
                    continue
                seen.add(project_id)
                state = status.get(project_id, "missing")
                if state == "missing":
                    pending.append(dep)
                elif state == "disabled":
                    disabled.append(self._name_for(project_id, dep))
            if not pending:
                if disabled:
                    message = (
                        "前置均已安装，但以下前置处于禁用状态，"
                        "请在 Mod 管理里启用：" + "、".join(disabled)
                    )
                else:
                    message = "前置均已安装，无需补全"
                self.finished.emit(True, message, "")
                return

            download = (
                download_curseforge_mod_file
                if self.source == "curseforge"
                else download_mod_file
            )
            total = len(pending)
            installed: list[str] = []
            errors: list[str] = []
            for index, dep in enumerate(pending):
                if self.cancel_event.is_set():
                    self.finished.emit(False, "已取消补全前置", "")
                    return
                project_id = str(dep.get("project_id") or "")
                version_id = str(dep.get("version_id") or "")
                name = self._name_for(project_id, dep)
                base = index / max(1, total)
                self.progress.emit(
                    int(base * 100), f"解析前置 {name}（{index + 1}/{total}）…"
                )
                try:
                    version = self._version_for(project_id, version_id)
                    metadata, _filename = self._metadata(
                        project_id, dep, version
                    )

                    def on_progress(
                        percent: int,
                        message: str,
                        *,
                        _index=index,
                        _name=name,
                    ) -> None:
                        value = int(
                            ((_index + max(0, min(100, percent)) / 100.0)
                             / max(1, total))
                            * 100
                        )
                        self.progress.emit(
                            max(0, min(100, value)),
                            f"下载前置 {_name}：{message}",
                        )

                    path = download(
                        version,
                        self.mods_dir,
                        progress_cb=on_progress,
                        cancel_event=self.cancel_event,
                        threads=self.threads,
                    )
                    try:
                        remember_downloaded_mod(self.mods_dir, path, metadata)
                    except Exception:
                        pass
                    installed.append(name)
                except DownloadCancelled:
                    self.finished.emit(False, "已取消补全前置", "")
                    return
                except Exception as exc:
                    errors.append(f"{name}：{exc}")

            parts: list[str] = []
            if installed:
                parts.append("已补全：" + "、".join(installed))
            if disabled:
                parts.append("已安装但禁用：" + "、".join(disabled))
            if errors:
                parts.append("失败：" + "；".join(errors))
            success = not errors
            self.progress.emit(100, "前置补全完成" if success else "部分前置未能补全")
            self.finished.emit(
                success, "\n".join(parts) or "没有需要补全的前置", ""
            )
        except Exception as exc:
            self.finished.emit(False, f"补全前置失败：{exc}", "")


def _dependency_report(
    states: dict[str, str], names: dict[str, str]
) -> tuple[str, str]:
    """把前置状态整理成（统计行，逐项明细）。"""
    labels = (
        ("selected", "编入本批"),
        ("installed", "已安装"),
        ("disabled", "已禁用"),
        ("missing", "缺失（自动补全）"),
    )
    counts: list[str] = []
    for state, label in labels:
        value = sum(1 for item in states.values() if item == state)
        if value:
            counts.append(f"{label} {value}")
    detail = {
        "selected": "已选，随本批安装",
        "installed": "已安装",
        "disabled": "已安装但被禁用",
        "missing": "缺失，将自动补全",
    }
    lines = [
        f"{names.get(dep_id, dep_id)}：{detail.get(state, state)}"
        for dep_id, state in states.items()
    ]
    return f"前置 {len(states)} 个：" + " · ".join(counts), "\n".join(lines)


class ModBatchDownloadWorker(QObject):
    """批量下载用户勾选的 Mod。

    流程：批量解析每个项目适配当前加载器/游戏版本的文件 -> 汇总必需前置
    -> 只下载缺失前置（同一批只下一次）-> 并行下载勾选项目。
    已安装且文件哈希一致的项目直接标记为跳过，不占用网络。
    """

    item_changed = Signal(str, str, str, int)
    dependencies_checked = Signal(str, str)
    progress = Signal(int, str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        items: list[dict],
        target_dir: Path,
        *,
        loader: str = "",
        game_version: str = "",
        source: str = "modrinth",
        threads: int = 8,
        projects: dict[str, dict] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        seen: set[str] = set()
        unique: list[dict] = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            project_id = str(item.get("project_id") or "")
            if not project_id or project_id in seen:
                continue
            seen.add(project_id)
            unique.append(dict(item))
        self.items = unique
        self.target_dir = Path(target_dir)
        self.loader = str(loader or "")
        self.game_version = str(game_version or "")
        self.source = (
            "curseforge" if str(source).lower() == "curseforge" else "modrinth"
        )
        self.threads = max(1, min(32, int(threads or 8)))
        self.projects = dict(projects or {})
        self.cancel_event = threading.Event()
        self._emit_lock = threading.Lock()
        self._last_emit: dict[str, tuple[float, int]] = {}

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    # ------------------------------------------------------------------
    # 基础数据

    def _project_info(self, project_id: str, item: dict | None = None) -> dict:
        info = self.projects.get(project_id)
        if isinstance(info, dict) and info:
            return dict(info)
        return dict(item or {})

    def _name_for(self, project_id: str, item: dict | None = None) -> str:
        info = self._project_info(project_id, item)
        return str(
            info.get("title")
            or info.get("slug")
            or item.get("file_name")
            or project_id
        ).strip() or project_id

    def _emit_item(
        self, project_id: str, state: str, message: str, percent: int = 0
    ) -> None:
        self.item_changed.emit(
            str(project_id), str(state), str(message), max(0, min(100, int(percent)))
        )

    def _emit_download_progress(
        self, project_id: str, percent: int, message: str
    ) -> None:
        """下载回调频率很高，按百分比与时间节流后再发到界面。"""
        value = max(0, min(100, int(percent)))
        now = time.monotonic()
        with self._emit_lock:
            last = self._last_emit.get(project_id)
            if last is not None:
                last_time, last_value = last
                if now - last_time < 0.25 and value - last_value < 4:
                    return
            self._last_emit[project_id] = (now, value)
        self._emit_item(project_id, "downloading", message, value)

    def _versions_for(self, project_id: str) -> list[dict]:
        if self.source == "curseforge":
            return fetch_curseforge_mod_versions(
                project_id, self.loader, self.game_version
            )
        return fetch_mod_versions(project_id, self.loader, self.game_version)

    def _version_for(self, project_id: str, version_id: str = "") -> dict:
        if version_id:
            if self.source == "curseforge":
                return fetch_curseforge_file(project_id, version_id)
            return fetch_version(version_id)
        versions = self._versions_for(project_id)
        if not versions:
            raise RuntimeError("没有适配当前游戏版本与加载器的文件")
        return versions[0]

    def _metadata(
        self, project_id: str, item: dict | None, version: dict
    ) -> dict:
        project = self._project_info(project_id, item)
        file = primary_file(version) or {}
        hashes = file.get("hashes") if isinstance(file.get("hashes"), dict) else {}
        return {
            **project,
            "project_id": project_id,
            "title": str(
                project.get("title")
                or project.get("slug")
                or self._name_for(project_id, item)
            ),
            "source": self.source,
            "source_label": (
                "CurseForge" if self.source == "curseforge" else "Modrinth"
            ),
            "version_id": str(version.get("id") or ""),
            "file_id": str(version.get("id") or ""),
            "file_name": str(file.get("filename") or ""),
            "sha1": str(hashes.get("sha1") or ""),
            "content_type": "mod",
            "game_version": self.game_version,
            "loader": self.loader,
        }

    def _download(self, version: dict):
        download = (
            download_curseforge_mod_file
            if self.source == "curseforge"
            else download_mod_file
        )
        return download

    # ------------------------------------------------------------------
    # 跳过判断

    @staticmethod
    def _installed_state(
        infos: list, project_id: str, sha1: str, size: int
    ) -> str:
        """返回 skip/disabled/other 或空字符串。"""
        from .downloader import _sha1_file

        matches = [info for info in infos if info.project_id == project_id]
        if not matches:
            return ""
        for info in matches:
            if not info.enabled:
                continue
            if sha1 and info.sha1 and info.sha1.lower() == sha1.lower():
                try:
                    if _sha1_file(info.path).lower() == sha1.lower():
                        return "skip"
                except OSError:
                    continue
            elif not sha1 and size and info.size == size:
                return "skip"
        if any(not info.enabled for info in matches):
            return "disabled"
        return "other"

    # ------------------------------------------------------------------
    # 主流程

    def _run(self) -> None:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from .mods import (
            dependency_status,
            list_mods,
            remember_downloaded_mod,
        )

        try:
            if not self.items:
                self.finished.emit(True, "没有需要下载的 Mod", "")
                return
            self.target_dir.mkdir(parents=True, exist_ok=True)
            total = len(self.items)
            # 搜索结果里已经带了标题和图标；这里再补一次项目信息，
            # 保证下载后写入 .dkl-meta 的中文简介与详情页一致。
            try:
                ids = [str(item.get("project_id") or "") for item in self.items]
                if self.source == "curseforge":
                    info = fetch_curseforge_projects(ids)
                else:
                    info = fetch_projects(ids)
                if isinstance(info, dict):
                    self.projects.update(info)
            except Exception:
                pass

            installed = []
            try:
                installed = list_mods(self.target_dir)
            except Exception:
                installed = []

            plans: list[tuple[dict, dict]] = []
            failed: dict[str, str] = {}

            def resolve(item: dict) -> tuple[dict, dict]:
                project_id = str(item.get("project_id") or "")
                return item, self._version_for(project_id)

            for item in self.items:
                self._emit_item(
                    str(item.get("project_id") or ""), "resolving", "解析适配文件…"
                )
            done_count = 0
            if total == 1:
                try:
                    item, version = resolve(self.items[0])
                    plans.append((item, version))
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    project_id = str(self.items[0].get("project_id") or "")
                    failed[project_id] = str(exc)
                    self._emit_item(project_id, "failed", str(exc))
                done_count = 1
                self.progress.emit(5, "已解析 1/1")
            else:
                with ThreadPoolExecutor(max_workers=min(4, total)) as pool:
                    futures = {
                        pool.submit(resolve, item): item for item in self.items
                    }
                    for future in as_completed(futures):
                        item = futures[future]
                        project_id = str(item.get("project_id") or "")
                        if self.cancel_event.is_set():
                            self._emit_item(project_id, "cancelled", "已取消")
                            continue
                        try:
                            resolved_item, version = future.result()
                            plans.append((resolved_item, version))
                        except Exception as exc:
                            failed[project_id] = str(exc)
                            self._emit_item(project_id, "failed", str(exc))
                        done_count += 1
                        self.progress.emit(
                            int(5 + done_count / max(1, total) * 20),
                            f"已解析 {done_count}/{total}",
                        )
            if self.cancel_event.is_set():
                for item in self.items:
                    project_id = str(item.get("project_id") or "")
                    if project_id not in failed:
                        self._emit_item(project_id, "cancelled", "已取消")
                self.finished.emit(False, "已取消批量下载", "")
                return

            # 汇总必需前置：勾选项目之间互相依赖时只算一次。
            selected_ids = {str(item.get("project_id") or "") for item in self.items}
            dep_map: dict[str, dict] = {}
            dep_selected: list[str] = []
            for _item, version in plans:
                for dep in required_dependencies(version):
                    dep_id = str(dep.get("project_id") or "")
                    if not dep_id or dep_id in dep_map:
                        continue
                    if dep_id in selected_ids:
                        dep_selected.append(dep_id)
                        continue
                    dep_map[dep_id] = dict(dep)

            dep_pending: list[dict] = []
            dep_disabled: list[str] = []
            dep_states: dict[str, str] = {}
            dep_names: dict[str, str] = {}
            if dep_map:
                try:
                    status = dependency_status(
                        self.target_dir, list(dep_map.values())
                    )
                except Exception:
                    status = {key: "missing" for key in dep_map}
                for dep_id, dep in dep_map.items():
                    state = status.get(dep_id, "missing")
                    dep_states[dep_id] = state
                    dep_names[dep_id] = self._name_for(dep_id, dep)
                    if state == "missing":
                        dep_pending.append(dep)
                    elif state == "disabled":
                        dep_disabled.append(dep_names[dep_id])
                if dep_map:
                    try:
                        dep_ids = [str(dep.get("project_id") or "") for dep in dep_map.values()]
                        info = (
                            fetch_curseforge_projects(dep_ids)
                            if self.source == "curseforge"
                            else fetch_projects(dep_ids)
                        )
                        self.projects.update(info)
                        for dep_id, dep in dep_map.items():
                            dep_names[dep_id] = self._name_for(dep_id, dep)
                    except Exception:
                        pass
            for dep_id in dict.fromkeys(dep_selected):
                dep_states[dep_id] = "selected"
                dep_names[dep_id] = self._name_for(dep_id)

            if not plans:
                self.dependencies_checked.emit("前置检查：没有可解析的 Mod", "")
            elif not dep_states:
                self.dependencies_checked.emit(
                    "前置检查：勾选的 Mod 未声明必需前置", ""
                )
            else:
                summary, detail = _dependency_report(dep_states, dep_names)
                self.dependencies_checked.emit(summary, detail)

            download = self._download(None)
            dep_errors: list[str] = []
            for index, dep in enumerate(dep_pending):
                if self.cancel_event.is_set():
                    break
                dep_id = str(dep.get("project_id") or "")
                name = self._name_for(dep_id, dep)
                self.progress.emit(
                    int(25 + index / max(1, len(dep_pending)) * 15),
                    f"补全前置 {name}（{index + 1}/{len(dep_pending)}）…",
                )
                try:
                    version = self._version_for(
                        dep_id, str(dep.get("version_id") or "")
                    )
                    metadata = self._metadata(dep_id, dep, version)

                    def dep_progress(
                        percent: int, message: str, *, _name=name
                    ) -> None:
                        self.progress.emit(
                            int(25 + index / max(1, len(dep_pending)) * 15),
                            f"前置 {_name}：{message}",
                        )

                    path = download(
                        version,
                        self.target_dir,
                        progress_cb=dep_progress,
                        cancel_event=self.cancel_event,
                        threads=self.threads,
                    )
                    try:
                        remember_downloaded_mod(
                            self.target_dir, path, metadata
                        )
                    except Exception:
                        pass
                except DownloadCancelled:
                    break
                except Exception as exc:
                    dep_errors.append(f"{name}：{exc}")

            # 勾选项目的跳过判断与下载。
            plan_by_id = {
                str(item.get("project_id") or ""): (item, version)
                for item, version in plans
            }
            pending: list[tuple[dict, dict]] = []
            for project_id, (item, version) in plan_by_id.items():
                file = primary_file(version) or {}
                sha1 = str((file.get("hashes") or {}).get("sha1") or "")
                size = int(file.get("size") or 0)
                state = self._installed_state(
                    installed, project_id, sha1, size
                )
                if state == "skip":
                    self._emit_item(project_id, "skipped", "已安装且文件一致", 100)
                elif state == "disabled":
                    self._emit_item(
                        project_id, "skipped", "已安装但被禁用，请先在 Mod 管理启用", 100
                    )
                elif state == "other":
                    self._emit_item(
                        project_id,
                        "skipped",
                        "已安装其他版本，请在详情页升级",
                        100,
                    )
                else:
                    pending.append((item, version))

            if self.cancel_event.is_set():
                for item, _version in pending:
                    self._emit_item(
                        str(item.get("project_id") or ""), "cancelled", "已取消"
                    )
                self.finished.emit(False, "已取消批量下载", "")
                return

            done = 0
            failed_count = 0
            done_total = len(pending)
            for item, _version in pending:
                self._emit_item(
                    str(item.get("project_id") or ""), "queued", "等待下载…"
                )
            lock = threading.Lock()

            def run_one(item: dict, version: dict) -> tuple[str, str, str]:
                project_id = str(item.get("project_id") or "")
                name = self._name_for(project_id, item)
                metadata = self._metadata(project_id, item, version)

                def on_progress(percent: int, message: str) -> None:
                    self._emit_download_progress(project_id, percent, message)

                path = download(
                    version,
                    self.target_dir,
                    progress_cb=on_progress,
                    cancel_event=self.cancel_event,
                    threads=self.threads,
                )
                try:
                    remember_downloaded_mod(self.target_dir, path, metadata)
                except Exception:
                    pass
                return project_id, "done", path.name

            if done_total:
                workers = 1 if done_total == 1 else min(3, done_total)
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = {
                        pool.submit(run_one, item, version): str(
                            item.get("project_id") or ""
                        )
                        for item, version in pending
                    }
                    for future in as_completed(futures):
                        project_id = futures[future]
                        with lock:
                            done += 1
                        try:
                            pid, state, filename = future.result()
                            self._emit_item(pid, state, f"已保存 {filename}", 100)
                        except DownloadCancelled:
                            self._emit_item(
                                project_id, "cancelled", "已取消"
                            )
                        except Exception as exc:
                            failed_count += 1
                            failed[project_id] = str(exc)
                            self._emit_item(
                                project_id, "failed", str(exc)
                            )
                        self.progress.emit(
                            int(
                                40
                                + done / max(1, done_total) * 60
                            ),
                            f"下载中 {done}/{done_total}",
                        )

            skipped = sum(
                1
                for item, _version in plans
                if str(item.get("project_id") or "")
                not in {
                    str(p.get("project_id") or "")
                    for p, _v in pending
                }
            )
            parts: list[str] = []
            completed = max(0, len(plans) - skipped - failed_count)
            if completed:
                parts.append(f"完成 {completed} 个")
            if skipped:
                parts.append(f"跳过 {skipped} 个")
            if dep_pending:
                parts.append(f"补全前置 {len(dep_pending) - len(dep_errors)} 个")
            if dep_disabled:
                parts.append("前置已禁用：" + "、".join(dep_disabled))
            if dep_errors:
                parts.append("前置失败：" + "；".join(dep_errors))
            if failed:
                parts.append(
                    "失败：" + "；".join(
                        f"{self._name_for(pid)}（{message}）"
                        for pid, message in failed.items()
                    )
                )
            success = not failed_count and not dep_errors
            self.progress.emit(100, "批量下载完成" if success else "部分 Mod 未能下载")
            self.finished.emit(
                success, "，".join(parts) or "没有需要下载的内容", ""
            )
        except DownloadCancelled:
            self.finished.emit(False, "已取消批量下载", "")
        except Exception as exc:
            self.finished.emit(False, f"批量下载失败：{exc}", "")


class ServerInstallWorker(QObject):
    progress = Signal(int, str)
    log_line = Signal(str)
    finished = Signal(bool, str)

    def __init__(
        self,
        info: ServerInfo,
        java_path: str = "",
        accept_eula: bool = False,
        source: str = "official",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.info = info
        self.java_path = java_path
        self.accept_eula = accept_eula
        self.source = source
        self.cancel_event = threading.Event()
        self._process: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            install_server(
                self.info,
                java_path=self.java_path,
                accept_eula=self.accept_eula,
                source=self.source,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                log_cb=lambda m: self.log_line.emit(m),
                cancel_event=self.cancel_event,
                process_cb=self._set_process,
            )
        except InstallCancelled:
            self.finished.emit(False, "安装已取消")
        except Exception as exc:
            self.log_line.emit(str(exc))
            self.finished.emit(False, str(exc))
        else:
            self.finished.emit(True, "安装完成")

    def _set_process(self, proc: subprocess.Popen | None) -> None:
        with self._lock:
            self._process = proc
            cancelled = self.cancel_event.is_set()
        if proc is not None and cancelled:
            try:
                proc.terminate()
            except Exception:
                pass

    def cancel(self) -> None:
        self.cancel_event.set()
        with self._lock:
            proc = self._process
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass


class ServerAddonSearchWorker(QObject):
    ready = Signal(object, str, int)

    def __init__(
        self,
        query: str,
        server_type: str,
        game_version: str,
        offset: int = 0,
        limit: int = 20,
        parent=None,
        source: str = "modrinth",
    ) -> None:
        super().__init__(parent)
        self.query = query
        self.server_type = server_type
        self.game_version = game_version
        self.offset = offset
        self.limit = limit
        self.source = str(source or "modrinth").strip().lower()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            if self.source == "curseforge":
                data = search_curseforge_server_addons(
                    self.query,
                    server_type=self.server_type,
                    game_version=self.game_version,
                    limit=self.limit,
                    offset=self.offset,
                )
            else:
                data = search_server_addons(
                    self.query,
                    server_type=self.server_type,
                    game_version=self.game_version,
                    limit=self.limit,
                    offset=self.offset,
                )
        except Exception as exc:
            self.ready.emit(None, str(exc), self.offset)
        else:
            self.ready.emit(data, "", self.offset)


class ServerAddonVersionsWorker(QObject):
    ready = Signal(object, str)

    def __init__(
        self,
        project_id: str,
        server_type: str,
        game_version: str,
        parent=None,
        source: str = "modrinth",
    ) -> None:
        super().__init__(parent)
        self.project_id = project_id
        self.server_type = server_type
        self.game_version = game_version
        self.source = str(source or "modrinth").strip().lower()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            if self.source == "curseforge":
                data = fetch_curseforge_server_addon_versions(
                    self.project_id, self.server_type, self.game_version
                )
            else:
                data = fetch_server_addon_versions(
                    self.project_id, self.server_type, self.game_version
                )
        except Exception as exc:
            self.ready.emit([], str(exc))
        else:
            self.ready.emit(data, "")


class SkinFetchWorker(QObject):
    """验证正版令牌并下载账户当前使用的皮肤。"""

    status = Signal(str)
    finished = Signal(object, object, str)

    def __init__(self, account, client_id: str, parent=None) -> None:
        super().__init__(parent)
        self.account = copy.deepcopy(account)
        self.client_id = client_id

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            self.status.emit("正在验证正版账户…")
            skin, account = fetch_account_skin(self.account, self.client_id)
        except Exception as exc:
            self.finished.emit(None, self.account, str(exc))
        else:
            self.finished.emit(skin, account, "")


class PlayerSkinLookupWorker(QObject):
    """按正版玩家名称查询并下载该玩家当前使用的皮肤。"""

    status = Signal(str)
    finished = Signal(object, str)

    def __init__(self, name: str, parent=None) -> None:
        super().__init__(parent)
        self.name = str(name or "")

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            self.status.emit(f"正在查询玩家「{self.name}」的皮肤…")
            player = fetch_player_skin(self.name)
        except Exception as exc:
            self.finished.emit(None, str(exc))
        else:
            self.finished.emit(player, "")


class SkinUploadWorker(QObject):
    status = Signal(str)
    finished = Signal(bool, str, object)

    def __init__(
        self,
        account,
        client_id: str,
        png_data: bytes,
        variant: str,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.account = copy.deepcopy(account)
        self.client_id = client_id
        self.png_data = png_data
        self.variant = variant

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        account = self.account
        try:
            self.status.emit("正在验证正版账户…")
            account = ensure_minecraft_token(account, self.client_id)
            self.status.emit("正在上传皮肤到 Minecraft…")
            change_skin(account.mc_access_token, self.png_data, self.variant)
        except Exception as exc:
            self.finished.emit(False, str(exc), account)
        else:
            self.finished.emit(True, "皮肤已上传并生效", account)


class SkinResetWorker(QObject):
    status = Signal(str)
    finished = Signal(bool, str, object)

    def __init__(self, account, client_id: str, parent=None) -> None:
        super().__init__(parent)
        self.account = copy.deepcopy(account)
        self.client_id = client_id

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        account = self.account
        try:
            self.status.emit("正在验证正版账户…")
            account = ensure_minecraft_token(account, self.client_id)
            self.status.emit("正在恢复默认皮肤…")
            reset_skin(account.mc_access_token)
        except Exception as exc:
            self.finished.emit(False, str(exc), account)
        else:
            self.finished.emit(True, "已恢复默认皮肤", account)


class LittleSkinLoginWorker(QObject):
    """在后台完成 LittleSkin 登录并下载角色皮肤。"""

    finished = Signal(object, object, str)

    def __init__(
        self,
        username: str,
        password: str,
        client_token: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.username = str(username or "")
        self._password = str(password or "")
        self.client_token = str(client_token or "")

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            account, skin = littleskin_login(
                self.username,
                self._password,
                client_token=self.client_token,
            )
        except Exception as exc:
            self.finished.emit(None, None, str(exc))
        else:
            self.finished.emit(account, skin, "")
        finally:
            self._password = ""


class LittleSkinSyncWorker(QObject):
    """刷新 LittleSkin 角色资料并重新下载皮肤。"""

    finished = Signal(object, object, str)

    def __init__(self, account: LittleSkinAccount, parent=None) -> None:
        super().__init__(parent)
        self.account = copy.deepcopy(account)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            skin = fetch_skin(self.account)
        except Exception as exc:
            self.finished.emit(self.account, None, str(exc))
        else:
            self.finished.emit(self.account, skin, "")


class SakuraLoginWorker(QObject):
    ready = Signal(object, str)

    def __init__(self, token: str, parent=None) -> None:
        super().__init__(parent)
        self._token = str(token or "").strip()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            client = SakuraClient(self._token)
            user = client.user_info()
            nodes = client.nodes()
            tunnels = client.tunnels()
        except Exception as exc:
            self.ready.emit(None, str(exc))
        else:
            self.ready.emit(
                {"user": user, "nodes": nodes, "tunnels": tunnels}, ""
            )


class LanPortWorker(QObject):
    """在后台读取游戏进程监听的端口，避免轮询 netstat 时卡住界面。"""

    ready = Signal(object)

    def __init__(self, pid: int, parent=None) -> None:
        super().__init__(parent)
        self.pid = int(pid or 0)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            ports = detect_game_lan_ports(self.pid)
        except Exception:
            ports = []
        self.ready.emit(ports)


class SakuraRoomWorker(QObject):
    """准备（复用/创建）隧道、下载 frpc 并生成房间号。

    房间页用它生成房间号；服务端页把 ``make_room_code`` 设为 False，
    只返回可以直接填进多人游戏的公网地址。
    """

    progress = Signal(int, str)
    log_line = Signal(str)
    ready = Signal(object, str)
    failed = Signal(str)

    def __init__(
        self,
        token: str,
        local_port: int,
        node_id: int = 0,
        preferred_tunnel_id: int = 0,
        frpc_path: str = "",
        parent=None,
        tunnel_name: str = ROOM_TUNNEL_NAME,
        make_room_code: bool = True,
        avoid_tunnel_id: int = 0,
    ) -> None:
        super().__init__(parent)
        self._token = str(token or "").strip()
        self.local_port = int(local_port)
        self.node_id = int(node_id or 0)
        self.preferred_tunnel_id = int(preferred_tunnel_id or 0)
        self.avoid_tunnel_id = int(avoid_tunnel_id or 0)
        self.frpc_path = str(frpc_path or "").strip()
        self.tunnel_name = str(tunnel_name or ROOM_TUNNEL_NAME).strip()
        self.make_room_code = bool(make_room_code)
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _progress(self, value: int, message: str) -> None:
        if not self.cancel_event.is_set():
            self.progress.emit(max(0, min(100, value)), message)

    def _log(self, message: str) -> None:
        if message and not self.cancel_event.is_set():
            self.log_line.emit(message)

    @staticmethod
    def _usable_tunnel(tunnel: SakuraTunnel) -> bool:
        return str(tunnel.type or "").lower() == "tcp" and tunnel.status != 2

    def _pick_tunnel(
        self, tunnels: list[SakuraTunnel]
    ) -> tuple[SakuraTunnel | None, bool]:
        """优先进入已有隧道，只有一条可用隧道都没有时才新建。"""
        usable = [tunnel for tunnel in tunnels if self._usable_tunnel(tunnel)]
        if self.preferred_tunnel_id:
            for tunnel in usable:
                if tunnel.id == self.preferred_tunnel_id:
                    return tunnel, True

        def rank(tunnel: SakuraTunnel) -> tuple[int, int]:
            name = tunnel.name.lower()
            hint = 0
            if tunnel.local_port == self.local_port:
                hint += 4
            if any(
                word in name
                for word in ("darkitten", "minecraft", "我的世界", "服务器", "server")
            ):
                hint += 3
            if tunnel.online:
                hint += 1
            return hint, tunnel.id

        same_name = [
            tunnel
            for tunnel in usable
            if tunnel.name.startswith(self.tunnel_name)
        ]
        if same_name:
            return max(same_name, key=rank), True
        if not usable:
            return None, False
        # 另一功能（房间/服务端）已经占用的隧道尽量留给它，只有别无选择时才共用。
        pool = [
            tunnel for tunnel in usable if tunnel.id != self.avoid_tunnel_id
        ] or usable
        return max(pool, key=rank), True

    def _pick_node(
        self,
        nodes: dict[int, SakuraNode],
        user,
        tunnel: SakuraTunnel | None,
    ) -> SakuraNode:
        if tunnel and tunnel.node in nodes:
            return nodes[tunnel.node]
        if self.node_id and self.node_id in nodes:
            node = nodes[self.node_id]
            if not node.can_create:
                raise Exception(f"节点“{node.label}”当前已满载，请换一个节点。")
            return node
        level = getattr(user, "group_level", 0)
        candidates = [
            node
            for node in nodes.values()
            if node.selectable and node.vip <= max(0, level)
        ]
        if not candidates:
            candidates = [node for node in nodes.values() if node.selectable]
        if not candidates:
            raise Exception("没有可用节点，请稍后重试或到樱花穿透面板查看节点状态。")
        candidates.sort(key=lambda node: (node.vip, not node.mainland, node.name))
        return candidates[0]

    def _run(self) -> None:
        config_path = None
        try:
            self._progress(3, "正在验证樱花穿透账户…")
            client = SakuraClient(self._token)
            user = client.user_info()
            if self.cancel_event.is_set():
                return
            self._progress(10, "正在读取节点与隧道…")
            nodes = client.nodes()
            tunnels = client.tunnels()

            tunnel, reused = self._pick_tunnel(tunnels)
            if reused and tunnel is not None:
                if tunnel.node not in nodes:
                    raise Exception(
                        f"现有隧道 {tunnel.name}（#{tunnel.id}）所在节点已不存在，"
                        "请到樱花穿透面板迁移或删除该隧道后重试。"
                    )
                node = nodes[tunnel.node]
            else:
                node = self._pick_node(nodes, user, None)
            if not node.online:
                raise Exception(f"节点“{node.label}”当前离线，请换一个节点。")

            if tunnel is not None:
                if str(tunnel.type or "").lower() != "tcp":
                    raise Exception(
                        f"现有隧道 {tunnel.name}（#{tunnel.id}）不是 TCP 类型，"
                        "请到面板改为 TCP。"
                    )
                if tunnel.status == 2:
                    raise Exception(
                        f"现有隧道 {tunnel.name}（#{tunnel.id}）已被封禁，"
                        "请到樱花穿透面板处理。"
                    )
                self._log(
                    f"复用隧道 {tunnel.name}（#{tunnel.id}）· 节点 {node.label}"
                )
                if (
                    tunnel.local_port != self.local_port
                    or tunnel.local_ip not in ("", "127.0.0.1")
                ):
                    self._progress(22, "正在更新隧道本地端口…")
                    client.edit_tunnel(tunnel.id, self.local_port)
                    self._log(f"隧道本地端口已更新为 {self.local_port}")
            else:
                if not node.can_create:
                    raise Exception(f"节点“{node.label}”当前无法创建隧道，请换一个节点。")
                self._progress(20, f"正在创建 {self.tunnel_name} 隧道…")
                created = client.create_tunnel(
                    self.tunnel_name, node.id, self.local_port
                )
                warning = str(created.get("important_warning_for_ai") or "").strip()
                if warning:
                    self._log(warning)
                tunnel_id = int(created.get("id") or 0)
                self._log(f"已创建隧道 #{tunnel_id} · 节点 {node.label}")
                tunnel = SakuraTunnel(
                    id=tunnel_id,
                    name=str(created.get("name") or self.tunnel_name),
                    type="tcp",
                    node=node.id,
                    remote=str(created.get("remote") or ""),
                    local_ip="127.0.0.1",
                    local_port=self.local_port,
                )
                for attempt in range(4):
                    if tunnel.remote_port:
                        break
                    if attempt:
                        threading.Event().wait(0.8)
                    refreshed = client.tunnels()
                    for item in refreshed:
                        if item.id == tunnel_id:
                            tunnel = item
                            break
                if not tunnel.remote_port:
                    raise Exception("隧道已创建，但樱花穿透还没有分配远程端口，请稍后重试。")

            if self.cancel_event.is_set():
                return
            address = tunnel_public_address(node, tunnel)

            self._progress(42, "正在准备内置 frpc…")
            from .config import Config

            shim = Config()
            shim.sakura_frpc_path = self.frpc_path
            frpc = ensure_frpc(
                shim,
                progress_cb=lambda p, m: self._progress(42 + int(p * 0.36), m),
                log_cb=self._log,
            )
            if self.cancel_event.is_set():
                return

            self._progress(82, "正在获取隧道配置…")
            config_text = client.tunnel_config(tunnel.id, frpc.version)
            config_path = write_tunnel_config(config_text, tunnel.id)
            server_addr = config_server_addr(config_text)
            if not server_addr and not node.host:
                raise Exception("隧道配置里没有服务器地址，请稍后重试。")

            room_code = ""
            code_error = ""
            direct_address = address
            if self.make_room_code:
                self._progress(92, "正在生成房间号…")
                try:
                    room_code, direct_address = room_code_for_address(address)
                except Exception as exc:
                    code_error = str(exc)
                    self._log(code_error)
            else:
                self._progress(92, "正在准备公网地址…")

            payload = {
                "room_code": room_code,
                "address": direct_address,
                "share_address": address,
                "code_error": code_error,
                "tunnel_id": tunnel.id,
                "tunnel_name": tunnel.name,
                "node_id": node.id,
                "node_name": node.label,
                "local_port": self.local_port,
                "config_path": str(config_path),
                "frpc_path": str(frpc.path),
                "frpc_version": frpc.version,
                "reused": reused,
                "user": user,
            }
            if self.cancel_event.is_set():
                remove_tunnel_config(config_path)
                return
            self._progress(100, "房间已创建")
            self.ready.emit(payload, "")
        except Exception as exc:
            remove_tunnel_config(config_path)
            self.failed.emit(str(exc))


class PlanWorker(QObject):
    """在后台构建优化方案，硬件探测和目录扫描不阻塞对话框。"""

    finished = Signal(object)
    failed = Signal(str)

    def __init__(self, builder, parent=None) -> None:
        super().__init__(parent)
        self._builder = builder

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            payload = self._builder()
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        self.finished.emit(payload)


class OptimizeWorker(QObject):
    """一键性能优化：写入版本级内存参数并安装优化 Mod。"""

    progress = Signal(int, str)
    finished = Signal(bool, str, object)

    def __init__(
        self,
        plan,
        config,
        *,
        install_mods: bool = True,
        apply_memory: bool = True,
        apply_jvm: bool = True,
        threads: int = 8,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.plan = plan
        self.config = config
        self.install_mods = install_mods
        self.apply_memory = apply_memory
        self.apply_jvm = apply_jvm
        self.threads = threads
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            from .optimize import apply_optimization

            result = apply_optimization(
                self.plan,
                self.config,
                install_mods=self.install_mods,
                apply_memory=self.apply_memory,
                apply_jvm=self.apply_jvm,
                threads=self.threads,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            self.finished.emit(False, str(exc), None)
            return
        message = "性能优化已取消" if result.cancelled else "性能优化完成"
        self.finished.emit(True, message, result)


class GraphicsWorker(QObject):
    """画面一键升级：写入 options.txt，并按需安装 Iris 与光影。"""

    progress = Signal(int, str)
    finished = Signal(bool, str, object)

    def __init__(
        self,
        plan,
        config,
        *,
        apply_options: bool = True,
        install_iris: bool = True,
        install_shader: bool = True,
        threads: int = 8,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.plan = plan
        self.config = config
        self.apply_options = apply_options
        self.install_iris = install_iris
        self.install_shader = install_shader
        self.threads = threads
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            from .optimize import apply_graphics

            result = apply_graphics(
                self.plan,
                self.config,
                apply_options=self.apply_options,
                install_iris=self.install_iris,
                install_shader=self.install_shader,
                threads=self.threads,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            self.finished.emit(False, str(exc), None)
            return
        message = "画面升级已取消" if result.cancelled else "画面升级完成"
        self.finished.emit(True, message, result)


class ServerOptimizeWorker(QObject):
    """服务端一键优化：推荐内存、JVM 参数与服务端优化 Mod。"""

    progress = Signal(int, str)
    finished = Signal(bool, str, object)

    def __init__(
        self,
        plan,
        *,
        install_mods: bool = True,
        apply_memory: bool = True,
        apply_jvm: bool = True,
        threads: int = 8,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.plan = plan
        self.install_mods = install_mods
        self.apply_memory = apply_memory
        self.apply_jvm = apply_jvm
        self.threads = threads
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            from .server_optimize import apply_server_optimization

            result = apply_server_optimization(
                self.plan,
                install_mods=self.install_mods,
                apply_memory=self.apply_memory,
                apply_jvm=self.apply_jvm,
                threads=self.threads,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            self.finished.emit(False, str(exc), None)
            return
        message = "服务端优化已取消" if result.cancelled else "服务端优化完成"
        self.finished.emit(True, message, result)


class RoomInviteWorker(QObject):
    """在后台整理房主 Mod 清单，避免复制邀请卡时卡住界面。"""

    progress = Signal(int, str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        profile,
        room_code: str,
        version_id: str,
        config,
        versions,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.profile = profile
        self.room_code = str(room_code or "")
        self.version_id = str(version_id or "")
        self.config = config
        self.versions = list(versions or [])
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            from .room_sync import build_room_manifest, encode_manifest
            from .social import encode_invite

            manifest = build_room_manifest(
                self.version_id,
                self.config,
                self.versions,
                host_name=self.profile.name,
                lookup_unknown=True,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                cancel_event=self.cancel_event,
            )
            mod_manifest = ""
            if manifest.mods:
                mod_manifest = encode_manifest(manifest)
            text = encode_invite(
                self.profile,
                self.room_code,
                self.version_id,
                mod_manifest=mod_manifest,
            )
        except Exception as exc:
            self.finished.emit(False, str(exc), "")
            return
        count = manifest.mod_count
        message = (
            f"邀请卡已复制，包含 {count} 个 Mod 清单"
            if count
            else "邀请卡已复制"
        )
        self.finished.emit(True, message, text)


class RoomModSyncWorker(QObject):
    """下载房主清单里缺失的 Mod。"""

    progress = Signal(int, str)
    finished = Signal(bool, str, object)

    def __init__(
        self,
        plan,
        *,
        threads: int = 8,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.plan = plan
        self.threads = threads
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            from .room_sync import sync_missing_mods

            result = sync_missing_mods(
                self.plan,
                threads=self.threads,
                max_workers=4,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            self.finished.emit(False, str(exc), None)
            return
        message = "Mod 同步完成" if not result.cancelled else "Mod 同步已取消"
        self.finished.emit(True, message, result)


class EasyTierHostWorker(QObject):
    """准备 EasyTier 组件、房间服务和房主虚拟网络。"""

    progress = Signal(int, str)
    log_line = Signal(str)
    ready = Signal(object, str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        game_port: int,
        player_name: str,
        machine_id: str = "",
        node_ids: list[str] | None = None,
        direct_only: bool = False,
        hide_address: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.game_port = int(game_port)
        self.player_name = str(player_name or "Steve")
        self.machine_id = str(machine_id or "")
        self.node_ids = list(node_ids or [])
        self.direct_only = bool(direct_only)
        self.hide_address = bool(hide_address)
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _progress(self, percent: int, message: str) -> None:
        if not self.cancel_event.is_set():
            self.progress.emit(max(0, min(100, int(percent))), str(message))

    def _log(self, message: str) -> None:
        if message and not self.cancel_event.is_set():
            self.log_line.emit(str(message))

    def _run(self) -> None:
        try:
            session = create_host_session(
                self.game_port,
                self.player_name,
                machine_id=self.machine_id,
                node_ids=self.node_ids,
                direct_only=self.direct_only,
                hide_address=self.hide_address,
                progress=self._progress,
                cancel=self.cancel_event.is_set,
                log=self._log,
            )
        except EasyTierCancelled:
            self.cancelled.emit()
        except Exception as exc:
            if not self.cancel_event.is_set():
                self.failed.emit(str(exc) or "创建 P2P 房间失败。")
        else:
            if self.cancel_event.is_set():
                session.stop()
            else:
                self.ready.emit(session, "")


class EasyTierJoinWorker(QObject):
    """加入房主的 EasyTier 房间并准备好本机端口转发。"""

    progress = Signal(int, str)
    log_line = Signal(str)
    ready = Signal(object, str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        code: RoomCode,
        player_name: str,
        machine_id: str = "",
        node_ids: list[str] | None = None,
        allow_relay: bool = True,
        hide_address: bool = False,
        search_timeout: float = 120.0,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.code = code
        self.player_name = str(player_name or "Steve")
        self.machine_id = str(machine_id or "")
        self.node_ids = list(node_ids or [])
        self.allow_relay = bool(allow_relay)
        self.hide_address = bool(hide_address)
        self.search_timeout = float(search_timeout)
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _progress(self, percent: int, message: str) -> None:
        if not self.cancel_event.is_set():
            self.progress.emit(max(0, min(100, int(percent))), str(message))

    def _log(self, message: str) -> None:
        if message and not self.cancel_event.is_set():
            self.log_line.emit(str(message))

    def _run(self) -> None:
        try:
            session = create_guest_session(
                self.code,
                self.player_name,
                machine_id=self.machine_id,
                node_ids=self.node_ids,
                allow_relay=self.allow_relay,
                hide_address=self.hide_address,
                search_timeout=self.search_timeout,
                progress=self._progress,
                cancel=self.cancel_event.is_set,
                log=self._log,
            )
        except EasyTierCancelled:
            self.cancelled.emit()
        except Exception as exc:
            if not self.cancel_event.is_set():
                self.failed.emit(str(exc) or "加入 P2P 房间失败。")
        else:
            if self.cancel_event.is_set():
                session.stop()
            else:
                self.ready.emit(session, "")


class WorldImportWorker(QObject):
    """在后台把完整世界导入服务端或启动器存档目录。"""

    progress = Signal(int, str)
    finished = Signal(bool, str, object)

    def __init__(
        self,
        source: WorldSource | Path,
        *,
        dest_parent: Path | None = None,
        folder_name: str = "",
        server_info: ServerInfo | None = None,
        dimensions: list[str] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.source = source
        self.dest_parent = Path(dest_parent) if dest_parent is not None else None
        self.folder_name = folder_name
        self.server_info = server_info
        self.dimensions = list(dimensions) if dimensions else None
        self.cancel_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _progress(self, percent: int, message: str) -> None:
        self.progress.emit(max(0, min(100, int(percent))), str(message))

    def _run(self) -> None:
        try:
            if self.server_info is not None:
                if self.dimensions:
                    result = import_dimensions_into_server(
                        self.server_info,
                        self.source,
                        dimensions=self.dimensions,
                        level_name=self.folder_name or "world",
                        progress_cb=self._progress,
                        cancel_event=self.cancel_event,
                    )
                else:
                    result = import_into_server(
                        self.server_info,
                        self.source,
                        level_name=self.folder_name or "world",
                        progress_cb=self._progress,
                        cancel_event=self.cancel_event,
                    )
            else:
                if self.dest_parent is None:
                    raise ValueError("没有指定导入目标")
                result = import_world(
                    self.source,
                    self.dest_parent,
                    folder_name=self.folder_name,
                    progress_cb=self._progress,
                    cancel_event=self.cancel_event,
                )
        except WorldImportCancelled:
            self.finished.emit(False, "导入已取消", None)
        except Exception as exc:
            if self.cancel_event.is_set():
                self.finished.emit(False, "导入已取消", None)
            else:
                self.finished.emit(False, str(exc) or "导入失败", None)
        else:
            if result.dimensions:
                message = f"已导入{result.dimension_text}，来源世界「{result.source.name}」"
            else:
                message = f"已导入「{result.source.name}」"
            self.finished.emit(True, message, result)


class AIDiagnosisWorker(QObject):
    """后台收集上下文并请求 AI 诊断，避免读日志/扫 jar 卡住界面。"""

    finished = Signal(object, object, str)  # diagnosis, context, error

    def __init__(
        self,
        config,
        context_builder,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.ai_config = config
        self.context_builder = context_builder

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        from .ai_diagnosis import diagnose

        try:
            context = self.context_builder()
        except Exception as exc:
            safe_emit(self.finished, None, None, f"收集诊断信息失败：{exc}")
            return
        try:
            diagnosis = diagnose(self.ai_config, context)
        except Exception as exc:
            safe_emit(self.finished, None, context, str(exc))
        else:
            safe_emit(self.finished, diagnosis, context, "")


class AISearchWorker(QObject):
    """AI 规划检索词 + Modrinth 搜索 + AI 复排。"""

    finished = Signal(object, object, object, str)  # plan, candidates, warnings, error

    def __init__(
        self,
        config,
        description: str,
        kind: str,
        game_version: str,
        loader: str,
        use_ai: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.ai_config = config
        self.description = description
        self.kind = kind
        self.game_version = game_version
        self.loader = loader
        self.use_ai = bool(use_ai)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        from .ai_search import search_with_ai, search_without_ai

        try:
            if self.use_ai and getattr(self.ai_config, "ready", False):
                plan, candidates, warnings = search_with_ai(
                    self.ai_config,
                    self.description,
                    kind=self.kind,
                    game_version=self.game_version,
                    loader=self.loader,
                )
            else:
                plan, candidates = search_without_ai(
                    self.description,
                    kind=self.kind,
                    game_version=self.game_version,
                    loader=self.loader,
                )
                warnings = [] if self.use_ai else ["未使用 AI，直接按描述搜索"]
        except Exception as exc:
            safe_emit(self.finished, None, None, [], str(exc))
        else:
            safe_emit(self.finished, plan, candidates, warnings, "")


class AIInstallWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(object, str)  # InstallReport, error

    def __init__(
        self,
        candidates: list,
        kind: str,
        game_version: str,
        loader: str,
        target_dir: Path,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.candidates = list(candidates)
        self.kind = kind
        self.game_version = game_version
        self.loader = loader
        self.target_dir = Path(target_dir)
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        from .mod_install import install_hits

        try:
            report = install_hits(
                [item.hit if hasattr(item, "hit") else item for item in self.candidates],
                kind=self.kind,
                game_version=self.game_version,
                loader=self.loader,
                target_dir=self.target_dir,
                progress_cb=lambda percent, message: safe_emit(
                    self.progress, max(0, min(100, int(percent))), message
                ),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            safe_emit(self.finished, None, str(exc))
        else:
            safe_emit(self.finished, report, "")


class AIDiagnosisApplyWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(object, str)  # list[ActionResult], error

    def __init__(
        self,
        context,
        actions: list,
        config=None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self.actions = list(actions)
        self.config = config
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        from .ai_diagnosis import execute_actions

        try:
            results = execute_actions(
                self.context,
                self.actions,
                config=self.config,
                progress_cb=lambda percent, message: safe_emit(
                    self.progress, max(0, min(100, int(percent))), message
                ),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            safe_emit(self.finished, [], str(exc))
        else:
            safe_emit(self.finished, results, "")


class CompanionManifestWorker(QObject):
    ready = Signal(object, str)

    def __init__(self, url: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.url = str(url)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            release = fetch_companion_release(self.url)
        except Exception as exc:
            safe_emit(self.ready, None, str(exc))
        else:
            safe_emit(self.ready, release, "")


class CompanionPlanWorker(QObject):
    ready = Signal(object, str)

    def __init__(
        self,
        target: TargetVersion,
        release: CompanionRelease | None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.target = target
        self.release = release

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            plan = build_plan(self.target, self.release)
        except Exception as exc:
            safe_emit(self.ready, None, str(exc))
        else:
            safe_emit(self.ready, plan, "")


class CompanionInstallWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(bool, str, str)

    def __init__(
        self,
        plan: InstallPlan,
        threads: int = 8,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.plan = plan
        self.threads = max(1, min(64, int(threads)))
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            report = install_plan(
                self.plan,
                progress_cb=lambda percent, message: safe_emit(
                    self.progress, max(0, min(100, int(percent))), message
                ),
                cancel_event=self.cancel_event,
                threads=self.threads,
            )
        except DownloadCancelled:
            safe_emit(self.finished, False, "伴侣模组安装已取消", "")
        except Exception as exc:
            safe_emit(self.finished, False, str(exc), "")
        else:
            problems: list[str] = []
            try:
                from .companion import verify

                problems = verify(self.plan.target.mods_dir, self.plan.release)
            except Exception:
                problems = []
            detail = "\n".join(problems)
            message = report.message if report.installed or report.errors else "所有项目都已就绪"
            safe_emit(self.finished, report.ok, message, detail)


class RouteDiagnosisWorker(QObject):
    """一键线路诊断，只访问公开测试地址，结果留在本机。"""

    progress = Signal(int, str)
    finished = Signal(object, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.cancel_event = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _run(self) -> None:
        try:
            from .net_diagnosis import diagnose_routes

            report = diagnose_routes(
                progress_cb=lambda percent, message: safe_emit(
                    self.progress, max(0, min(100, int(percent))), message
                ),
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            safe_emit(self.finished, None, str(exc))
        else:
            safe_emit(self.finished, report, "")
