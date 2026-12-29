from __future__ import annotations

import json
import queue
import re
import threading
import time
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from .curseforge import candidate_download_urls, fetch_file
from .downloader import (
    BatchDownload,
    DownloadCancelled,
    _sha1_file,
    download_batch,
    download_to_file,
)
from .installer import Installer
from .loaders import install_loader
from .paths import version_game_dir
from .packs import loader_stage_percent, normalize_version_id
from .stage_timing import StageTimer
from .versions import version_json_path
from .zip_extract import (
    DEFAULT_EXTRACT_THREADS,
    ExtractJob,
    ZipExtractCancelled,
    ZipExtractError,
    extract_zip_entries,
)

CURSEFORGE_MANIFEST = "manifest.json"
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_TOTAL_FILES = 100_000
MAX_TOTAL_BYTES = 64 * 1024**3
CONTENT_DIRS = (
    "mods",
    "config",
    "defaultconfigs",
    "resourcepacks",
    "shaderpacks",
    "saves",
)
_RESERVED_OVERRIDE_DIRS = {"versions", "libraries", "assets", "logs", "crash-reports"}
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

ProgressCallback = Callable[[int, str], None]
LogCallback = Callable[[str], None]


class CurseForgePackError(Exception):
    pass


@dataclass
class CurseForgeFile:
    project_id: str
    file_id: str
    required: bool = True


@dataclass
class CurseForgeOverride:
    member: str
    relative: str
    size: int


@dataclass
class CurseForgePackInfo:
    path: Path
    manifest: dict[str, Any]
    files: list[CurseForgeFile]
    overrides: list[CurseForgeOverride]
    counts: dict[str, int] = field(default_factory=dict)
    total_files: int = 0
    total_bytes: int = 0
    archive_bytes: int = 0

    @property
    def name(self) -> str:
        return str(self.manifest.get("name") or self.path.stem or "CurseForge 整合包")

    @property
    def description(self) -> str:
        text = str(self.manifest.get("author") or "").strip()
        return f"作者：{text}" if text else ""

    @property
    def version_id(self) -> str:
        return str(self.manifest.get("version") or "")

    @property
    def created_at(self) -> str:
        return ""

    @property
    def created_with(self) -> str:
        return "CurseForge"

    @property
    def minecraft_version(self) -> str:
        minecraft = self.manifest.get("minecraft") or {}
        if not isinstance(minecraft, dict):
            return ""
        return str(minecraft.get("version") or "")

    @property
    def loader_key(self) -> str:
        minecraft = self.manifest.get("minecraft") or {}
        if not isinstance(minecraft, dict):
            return ""
        loaders = minecraft.get("modLoaders") or []
        if not isinstance(loaders, list):
            return ""
        chosen = next(
            (
                item
                for item in loaders
                if isinstance(item, dict) and item.get("primary")
            ),
            loaders[0] if loaders else None,
        )
        if not isinstance(chosen, dict):
            return ""
        raw = str(chosen.get("id") or "").strip().lower()
        for key in ("neoforge", "fabric", "forge", "quilt"):
            if raw.startswith(key + "-"):
                return key
        return ""

    @property
    def loader(self) -> str:
        return {
            "fabric": "Fabric",
            "forge": "Forge",
            "neoforge": "NeoForge",
            "quilt": "Quilt",
        }.get(self.loader_key, "")

    @property
    def loader_version(self) -> str:
        minecraft = self.manifest.get("minecraft") or {}
        if not isinstance(minecraft, dict):
            return ""
        loaders = minecraft.get("modLoaders") or []
        if not isinstance(loaders, list) or not loaders:
            return ""
        chosen = next(
            (
                item
                for item in loaders
                if isinstance(item, dict) and item.get("primary")
            ),
            loaders[0],
        )
        if not isinstance(chosen, dict):
            return ""
        raw = str(chosen.get("id") or "").strip()
        prefix = self.loader_key + "-"
        if prefix and raw.lower().startswith(prefix):
            return raw[len(prefix) :]
        return ""


def _safe_path(name: str, label: str = "整合包") -> str:
    value = str(name or "").replace("\\", "/")
    if not value or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise CurseForgePackError(f"{label}内包含非法路径：{name}")
    parts = PurePosixPath(value).parts
    if any(part in ("", ".", "..") for part in parts):
        raise CurseForgePackError(f"{label}内包含越界路径：{name}")
    for part in parts:
        if (
            re.search(r'[<>:"|?*\x00-\x1f]', part)
            or part.endswith((" ", "."))
            or part.split(".", 1)[0].upper() in _WINDOWS_RESERVED
        ):
            raise CurseForgePackError(f"{label}内包含 Windows 无法使用的路径：{name}")
    return "/".join(parts)


def _read_manifest(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> dict[str, Any]:
    if info.file_size > MAX_MANIFEST_BYTES:
        raise CurseForgePackError("manifest.json 过大，已拒绝读取")
    if info.flag_bits & 0x1:
        raise CurseForgePackError("整合包中的文件被加密，无法读取")
    try:
        raw = zf.read(info)
    except Exception as exc:
        raise CurseForgePackError(f"读取 CurseForge 清单失败：{exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except Exception as exc:
        raise CurseForgePackError("manifest.json 不是有效的 JSON") from exc
    if not isinstance(data, dict):
        raise CurseForgePackError("manifest.json 格式不正确")
    return data


def _parse_files(manifest: dict[str, Any]) -> list[CurseForgeFile]:
    raw_files = manifest.get("files")
    if not isinstance(raw_files, list):
        raise CurseForgePackError("CurseForge 清单缺少 files 列表")
    result: list[CurseForgeFile] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_files:
        if not isinstance(item, dict):
            raise CurseForgePackError("CurseForge 清单里的文件条目格式不正确")
        project_id = str(item.get("projectID") or item.get("projectId") or "").strip()
        file_id = str(item.get("fileID") or item.get("fileId") or "").strip()
        if not project_id or not file_id:
            continue
        key = (project_id, file_id)
        if key in seen:
            continue
        seen.add(key)
        result.append(
            CurseForgeFile(
                project_id=project_id,
                file_id=file_id,
                required=bool(item.get("required", True)),
            )
        )
    return result


def _load_archive(path: Path) -> tuple[dict[str, Any], list[CurseForgeOverride]]:
    archive = Path(path)
    if not archive.is_file():
        raise CurseForgePackError("整合包文件不存在")
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_TOTAL_FILES:
                raise CurseForgePackError("整合包内文件数量过多，已拒绝读取")
            seen: set[str] = set()
            total = 0
            manifest_info: zipfile.ZipInfo | None = None
            for info in infos:
                name = _safe_path(info.filename, "整合包")
                key = name.lower()
                if key in seen:
                    raise CurseForgePackError(f"整合包内存在重复文件：{name}")
                seen.add(key)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise CurseForgePackError(f"整合包内不允许符号链接：{name}")
                if info.is_dir():
                    continue
                if info.flag_bits & 0x1:
                    raise CurseForgePackError("整合包中的文件被加密，无法导入")
                total += max(0, int(info.file_size))
                if total > MAX_TOTAL_BYTES:
                    raise CurseForgePackError("整合包解压后体积超过 64 GB，已拒绝导入")
                if name.lower() == CURSEFORGE_MANIFEST:
                    manifest_info = info
            if manifest_info is None:
                raise CurseForgePackError(
                    "这不是 CurseForge 整合包：缺少 manifest.json"
                )
            manifest = _read_manifest(zf, manifest_info)
            raw_override_dir = str(manifest.get("overrides") or "overrides")
            override_dir = _safe_path(raw_override_dir.strip("/"), "整合包")
            prefix = override_dir + "/"
            overrides: list[CurseForgeOverride] = []
            for info in infos:
                name = _safe_path(info.filename, "整合包")
                if info.is_dir() or not name.startswith(prefix):
                    continue
                relative = name[len(prefix) :]
                if not relative:
                    continue
                relative = _safe_path(relative, "整合包")
                reserved = relative.split("/", 1)[0].lower()
                if reserved in _RESERVED_OVERRIDE_DIRS:
                    raise CurseForgePackError(
                        f"整合包覆盖文件写入了保留目录：{relative}"
                    )
                overrides.append(
                    CurseForgeOverride(
                        member=info.filename,
                        relative=relative,
                        size=max(0, int(info.file_size)),
                    )
                )
    except CurseForgePackError:
        raise
    except zipfile.BadZipFile as exc:
        raise CurseForgePackError("文件不是有效的 ZIP 压缩包") from exc
    except OSError as exc:
        raise CurseForgePackError(f"无法打开整合包：{exc}") from exc
    return manifest, overrides


def looks_like_curseforge_pack(path: Path | str) -> bool:
    archive = Path(path)
    if not archive.is_file():
        return False
    try:
        with zipfile.ZipFile(archive) as zf:
            info = next(
                (
                    item
                    for item in zf.infolist()
                    if item.filename.replace("\\", "/").lower()
                    == CURSEFORGE_MANIFEST
                ),
                None,
            )
            if info is None or info.file_size > MAX_MANIFEST_BYTES:
                return False
            data = json.loads(zf.read(info).decode("utf-8-sig"))
            return (
                isinstance(data, dict)
                and str(data.get("manifestType") or "") == "minecraftModpack"
            )
    except Exception:
        return False


def inspect_curseforge_pack(path: Path | str) -> CurseForgePackInfo:
    archive = Path(path)
    manifest, overrides = _load_archive(archive)
    if str(manifest.get("manifestType") or "") != "minecraftModpack":
        raise CurseForgePackError("这个压缩包不是 CurseForge Minecraft 整合包")
    try:
        manifest_version = int(manifest.get("manifestVersion") or 0)
    except Exception:
        manifest_version = 0
    if manifest_version != 1:
        raise CurseForgePackError(
            f"CurseForge 整合包格式版本 {manifest_version or '未知'} 不受支持"
        )
    minecraft = manifest.get("minecraft") or {}
    if not isinstance(minecraft, dict):
        raise CurseForgePackError("CurseForge 清单缺少 minecraft 配置")
    mc_version = str(minecraft.get("version") or "").strip()
    if not re.fullmatch(r"[0-9A-Za-z._-]{1,40}", mc_version):
        raise CurseForgePackError(f"Minecraft 版本号不正确：{mc_version or '未知'}")
    files = _parse_files(manifest)
    if not files and not overrides:
        raise CurseForgePackError("整合包里没有任何需要导入的内容")

    counts = {name: 0 for name in CONTENT_DIRS}
    for item in overrides:
        first = item.relative.split("/", 1)[0]
        if first in counts:
            counts[first] += 1
    counts["mods"] += len(files)

    return CurseForgePackInfo(
        path=archive,
        manifest=manifest,
        files=files,
        overrides=overrides,
        counts=counts,
        total_files=len(files) + len(overrides),
        total_bytes=sum(item.size for item in overrides),
        archive_bytes=archive.stat().st_size,
    )


@dataclass
class CurseForgeImportResult:
    version_id: str
    imported_files: int
    skipped_files: int
    imported_bytes: int
    downloaded_files: int


def _inside(root: Path, path: Path) -> Path:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        raise CurseForgePackError(f"整合包路径越界：{path}") from exc
    return path


def _write_version_wrapper(
    game_dir: Path, version_id: str, inherits_from: str
) -> Path:
    path = version_json_path(game_dir, version_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "id": version_id,
        "inheritsFrom": inherits_from,
        "type": "release",
        "name": version_id,
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def import_curseforge_pack(
    pack_path: Path | str,
    game_dir: Path | str,
    version_id: str,
    *,
    java_path: str = "",
    overwrite: bool = False,
    resume: bool = False,
    isolated: bool = True,
    source: str = "official",
    threads: int = 8,
    progress_cb: ProgressCallback | None = None,
    log_cb: LogCallback | None = None,
    cancel_event: threading.Event | None = None,
    loader_installer: Callable[..., str] | None = None,
    download_func: Callable[..., int] | None = None,
    file_fetcher: Callable[..., dict[str, Any]] | None = None,
    installer: Any | None = None,
) -> CurseForgeImportResult:
    game_dir = Path(game_dir)
    inspect_started = time.perf_counter()
    info = inspect_curseforge_pack(pack_path)
    version_id = normalize_version_id(version_id)
    version_dir = game_dir / "versions" / version_id
    if version_dir.exists() and not resume:
        raise CurseForgePackError(f"版本 {version_id} 已经存在，请换一个导入名称")
    if resume and not version_dir.exists():
        # 上次取消得早，目标目录还没建出来；按全新导入继续即可。
        resume = False

    progress = progress_cb or (lambda _p, _m: None)
    log = log_cb or (lambda _m: None)
    cancel = cancel_event or threading.Event()
    loader_installer = loader_installer or install_loader
    download_func = download_func or download_to_file
    fetch_meta = file_fetcher or fetch_file
    connections = min(8, max(2, max(1, int(threads)) // 2))
    timer = StageTimer(log, "CurseForge 整合包")
    timer.add("清单解析", time.perf_counter() - inspect_started)

    def check_cancel() -> None:
        if cancel.is_set():
            raise CurseForgePackError("导入已取消")

    mc_version = info.minecraft_version
    loader_kind = info.loader_key
    if loader_kind == "quilt":
        raise CurseForgePackError(
            "这个整合包使用 Quilt 加载器，当前启动器还不支持 Quilt。"
            "可以尝试使用 Prism 等其他启动器。"
        )
    log(
        f"CurseForge 整合包：{info.name} · Minecraft {mc_version} · "
        f"{info.loader or '原版'}"
        + (f" {info.loader_version}" if info.loader_version else "")
    )
    progress(2, "检查整合包与加载器…")
    check_cancel()

    run_dir = version_game_dir(game_dir, version_id, isolated)
    run_dir.mkdir(parents=True, exist_ok=True)
    mods_dir = run_dir / "mods"

    imported = 0
    skipped = 0
    imported_bytes = 0
    downloaded = 0
    total_files = max(1, len(info.files))

    # 先把整合包自带的 config / 地图 / 资源包直接解压到本地目标目录，
    # 这一步不联网。即使后面的 Mod 下载中断或取消，本地内容也已经就位。
    progress(3, "解压整合包自带文件…")
    override_total = sum(max(0, item.size) for item in info.overrides) or 1
    jobs: list[ExtractJob] = []
    groups: dict[str, list[int]] = {}
    try:
        with zipfile.ZipFile(info.path) as zf:
            indexes: dict[str, int] = {}
            for item in info.overrides:
                check_cancel()
                destination = _inside(run_dir, run_dir / item.relative)
                reserved = item.relative.split("/", 1)[0].lower()
                if reserved in _RESERVED_OVERRIDE_DIRS:
                    raise CurseForgePackError(
                        f"整合包覆盖文件写入了保留目录：{item.relative}"
                    )
                if item.relative.lower() == f"{version_id}.json".lower():
                    raise CurseForgePackError(
                        "整合包覆盖文件试图替换版本 JSON，已拒绝导入"
                    )
                try:
                    entry = zf.getinfo(item.member)
                except KeyError as exc:
                    raise CurseForgePackError(
                        f"整合包里找不到覆盖文件：{item.relative}"
                    ) from exc
                job = ExtractJob(entry, destination, item.relative)
                key = item.relative.lower()
                if key in indexes:
                    jobs[indexes[key]] = job
                    groups[key][0] += 1
                    groups[key][1] += max(0, item.size)
                else:
                    indexes[key] = len(jobs)
                    groups[key] = [
                        1,
                        max(0, item.size),
                        1 if destination.exists() else 0,
                    ]
                    jobs.append(job)
    except CurseForgePackError:
        raise
    except zipfile.BadZipFile as exc:
        raise CurseForgePackError("整合包在导入过程中损坏") from exc
    except OSError as exc:
        raise CurseForgePackError(f"读取整合包文件失败：{exc}") from exc

    check_cancel()

    def override_progress(done_bytes: int, _files: int, label: str) -> None:
        if label:
            progress(
                min(11, 3 + int(8 * done_bytes / override_total)),
                f"放入 {label}",
            )

    extract_threads = max(
        1, min(DEFAULT_EXTRACT_THREADS, int(threads or DEFAULT_EXTRACT_THREADS))
    )
    try:
        stats = extract_zip_entries(
            info.path,
            jobs,
            threads=extract_threads,
            overwrite=overwrite,
            cancel_event=cancel,
            progress_cb=override_progress,
        )
    except ZipExtractCancelled as exc:
        raise CurseForgePackError("导入已取消") from exc
    except ZipExtractError as exc:
        raise CurseForgePackError(f"解压覆盖文件失败：{exc}") from exc
    imported += stats.added
    skipped += stats.skipped
    imported_bytes += stats.bytes_written
    for count, size, existed in groups.values():
        if count <= 1:
            continue
        if existed and not overwrite:
            skipped += count - 1
        else:
            imported += count - 1
            imported_bytes += size
    if stats.added:
        log(f"整合包自带文件已解压：{stats.added} 个")
    timer.mark("解压自带文件")
    check_cancel()

    # 元数据解析、文件下载和加载器安装同时推进：CurseForge 每个文件
    # 都要单独查一次下载地址，等全部查完再开始下载，大包会白等几分钟。
    stage_lock = threading.Lock()
    loader_ratio = 0.0
    files_ratio = 0.0

    def combined_progress(message: str) -> None:
        with stage_lock:
            value = int(11 + 0.35 * loader_ratio + 0.46 * files_ratio)
        progress(max(11, min(92, value)), message)

    def loader_progress(percent: int, message: str) -> None:
        nonlocal loader_ratio
        check_cancel()
        # 与旧版观感一致：加载器自身 0–100% 映射到总进度的 11%–46%。
        value = 11 + int(loader_stage_percent(percent) * 0.78)
        with stage_lock:
            loader_ratio = max(0.0, min(1.0, (value - 11) / 35.0))
        combined_progress(message)

    def resolve(item: CurseForgeFile) -> dict[str, Any]:
        # 取消后不再发起新的元数据请求；已经在途的请求返回后
        # 也不再进入下载队列。
        if cancel.is_set() or files_cancel.is_set() or meta_stop.is_set():
            raise DownloadCancelled()
        try:
            version = fetch_meta(
                item.project_id, item.file_id, content_type="mod"
            )
        except Exception as exc:
            raise CurseForgePackError(
                f"读取 CurseForge 文件 {item.project_id}/{item.file_id} 失败：{exc}"
            ) from exc
        if cancel.is_set() or files_cancel.is_set() or meta_stop.is_set():
            raise DownloadCancelled()
        files = [
            entry
            for entry in version.get("files") or []
            if isinstance(entry, dict)
        ]
        file = next(
            (entry for entry in files if entry.get("primary") and entry.get("url")),
            next((entry for entry in files if entry.get("url")), None),
        )
        if not isinstance(file, dict):
            raise CurseForgePackError(
                f"作者未开放文件 {item.project_id}/{item.file_id} 的第三方下载，"
                "请到 CurseForge 页面手动下载"
            )
        return file

    files_result: dict[str, Any] = {}
    files_cancel = threading.Event()
    meta_stop = threading.Event()
    producer_box: dict[str, threading.Thread] = {}
    seen_dest: set[str] = set()
    finished_files = 0
    wave_size = max(2, min(8, connections))

    def build_task(file: dict[str, Any]) -> BatchDownload | None:
        filename = Path(str(file.get("filename") or "")).name
        if not filename:
            raise CurseForgePackError("CurseForge 返回的文件名无效")
        destination = _inside(run_dir, mods_dir / filename)
        size = int(file.get("size") or 0)
        sha1 = str((file.get("hashes") or {}).get("sha1") or "")
        if destination.is_file():
            try:
                same_size = not size or destination.stat().st_size == size
            except OSError:
                same_size = False
            # 同名同大小不代表同一个文件，有 SHA-1 时必须核对后再跳过。
            if same_size and (
                not sha1 or _sha1_file(destination).lower() == sha1.lower()
            ):
                return None
        key = str(destination).lower()
        if key in seen_dest:
            return None
        seen_dest.add(key)

        raw_url = str(file.get("url") or "")
        if not candidate_download_urls(raw_url):
            raise CurseForgePackError(f"文件 {filename} 没有可用的下载地址")

        def candidates(url: str = raw_url) -> list[str]:
            return candidate_download_urls(url)

        return BatchDownload(
            dest=destination,
            urls=candidates,
            sha1=sha1,
            size=size,
            label=f"mods/{filename}",
            # 镜像与官方 CDN 由下载器内部分段轮转，切换线路时
            # 不会把已经下载的分段作废。
            parallel_urls=True,
        )

    def set_wave_progress(done: float, message: str) -> None:
        nonlocal files_ratio
        with stage_lock:
            files_ratio = max(0.0, min(1.0, done / total_files))
        combined_progress(message)

    meta_times = {"start": 0.0, "finish": 0.0}
    file_times = {"start": 0.0, "finish": 0.0}
    hash_times = {"total": 0.0}

    def run_files() -> None:
        nonlocal files_ratio, finished_files
        downloaded_local = 0
        skipped_local = 0
        bytes_total = 0
        failures: list[str] = []
        wave: list[BatchDownload] = []

        def flush_wave() -> None:
            nonlocal downloaded_local, finished_files
            if not wave:
                return
            check_cancel()
            batch = list(wave)
            wave.clear()
            count, batch_failures = download_batch(
                batch,
                cancel_event=files_cancel,
                connections=connections,
                max_workers=min(24, max(6, int(threads) * 2)),
                progress_cb=lambda percent, message, size=len(batch): (
                    set_wave_progress(finished_files + size * percent / 100, message)
                ),
                percent_range=(0, 100),
                log_cb=log,
                label="下载整合包文件",
                download_func=download_func,
            )
            downloaded_local += count
            failures.extend(batch_failures)
            finished_files += len(batch)
            with stage_lock:
                files_ratio = min(1.0, finished_files / total_files)
            combined_progress("整合包文件下载中…")

        try:
            if not info.files:
                files_result["downloaded"] = 0
                files_result["skipped"] = 0
                files_result["bytes"] = 0
                files_result["failures"] = []
                return

            # 元数据在后台线程解析，完成一个就通过队列交给下载线程：
            # 队列短暂空闲时先把已经拿到的文件下起来，不必等整包查完。
            resolved_queue: queue.Queue[tuple[str, Any]] = queue.Queue()

            def produce() -> None:
                meta_times["start"] = time.perf_counter()
                metadata_workers = min(8, max(2, int(threads)), len(info.files))
                pool = ThreadPoolExecutor(max_workers=metadata_workers)
                pending: set[Any] = set()
                items = iter(info.files)

                def stopped() -> bool:
                    return (
                        cancel.is_set()
                        or files_cancel.is_set()
                        or meta_stop.is_set()
                    )

                def submit_one() -> bool:
                    # 完成一个才补一个，在途请求始终不超过工作线程数；
                    # 取消时不会留下几十个排队任务继续跑。
                    if stopped():
                        return False
                    for item in items:
                        pending.add(pool.submit(resolve, item))
                        return True
                    return False

                try:
                    while len(pending) < metadata_workers:
                        if stopped():
                            raise DownloadCancelled()
                        if not submit_one():
                            break
                    while pending:
                        if stopped():
                            raise DownloadCancelled()
                        done, pending = wait(
                            pending,
                            timeout=0.2,
                            return_when=FIRST_COMPLETED,
                        )
                        for future in done:
                            if stopped():
                                raise DownloadCancelled()
                            resolved_queue.put(("file", future.result()))
                            if stopped():
                                raise DownloadCancelled()
                            submit_one()
                except BaseException as exc:
                    resolved_queue.put(("error", exc))
                finally:
                    # 取消时不等待尚未开始的任务，生产者线程可以立即退出；
                    # 已在途的少量请求会自行超时结束，不再扩大范围。
                    pool.shutdown(wait=False, cancel_futures=True)
                    meta_times["finish"] = time.perf_counter()
                    resolved_queue.put(("done", None))

            producer = threading.Thread(target=produce, daemon=True)
            producer_box["thread"] = producer
            producer.start()
            wave_since = 0.0
            while True:
                if files_cancel.is_set():
                    raise DownloadCancelled()
                try:
                    kind, payload = resolved_queue.get(timeout=0.2)
                except queue.Empty:
                    if wave and time.monotonic() - wave_since >= 0.6:
                        flush_wave()
                    continue
                if kind == "done":
                    break
                if kind == "error":
                    if isinstance(payload, BaseException):
                        raise payload
                    raise CurseForgePackError(str(payload))
                hash_started = time.perf_counter()
                task = build_task(payload)
                hash_times["total"] += time.perf_counter() - hash_started
                if task is None:
                    skipped_local += 1
                    finished_files += 1
                    with stage_lock:
                        files_ratio = min(1.0, finished_files / total_files)
                    continue
                bytes_total += max(0, int(task.size))
                if not wave:
                    wave_since = time.monotonic()
                wave.append(task)
                if len(wave) >= wave_size:
                    flush_wave()
            flush_wave()
        except BaseException as exc:
            files_result["error"] = exc
        finally:
            file_times["finish"] = time.perf_counter()
            meta_stop.set()
            files_result.setdefault("downloaded", downloaded_local)
            files_result.setdefault("skipped", skipped_local)
            files_result.setdefault("bytes", bytes_total)
            files_result.setdefault("failures", failures)
            with stage_lock:
                if not files_result.get("error") and not files_result.get("failures"):
                    files_ratio = 1.0
            combined_progress("整合包文件下载结束")

    def watch_cancel() -> None:
        while not files_cancel.is_set():
            if cancel.is_set():
                files_cancel.set()
                return
            if files_result or not files_thread.is_alive():
                return
            time.sleep(0.1)

    files_thread = threading.Thread(target=run_files, daemon=True)
    watcher = threading.Thread(target=watch_cancel, daemon=True)
    file_times["start"] = time.perf_counter()
    files_thread.start()
    watcher.start()

    def join_background(cancel_downloads: bool) -> None:
        if cancel_downloads:
            files_cancel.set()
        files_thread.join()
        producer = producer_box.get("thread")
        if producer is not None:
            # 生产线程只负责调度；排队任务会被它自己取消，
            # 这里等它退出，函数返回后不再发起新的元数据请求。
            producer.join(timeout=5.0)

    inherits_from = ""
    try:
        if loader_kind:
            combined_progress(f"安装 Minecraft {mc_version} + {info.loader}…")
            inherits_from = loader_installer(
                game_dir,
                mc_version,
                loader_kind,
                info.loader_version,
                java_path=java_path,
                source=source,
                progress_cb=loader_progress,
                log_cb=log,
                cancel_event=cancel,
            )
            check_cancel()
        else:
            combined_progress(f"安装 Minecraft {mc_version}…")
            target_installer = installer or Installer(
                game_dir,
                source=source,
                progress_cb=loader_progress,
                log_cb=log,
                cancel_event=cancel,
                threads=threads,
            )
            target_installer.install(mc_version)
            check_cancel()
            inherits_from = mc_version
    except BaseException:
        # 加载器安装失败或取消时先停掉并行下载，避免函数退出后
        # 后台线程仍继续往版本目录里写文件、继续查询元数据。
        join_background(True)
        raise
    timer.mark("加载器/原版安装")

    if inherits_from == version_id:
        join_background(True)
        raise CurseForgePackError("导入名称不能和加载器版本名称相同，请换一个名称")
    combined_progress("写入版本骨架…")
    try:
        _write_version_wrapper(game_dir, version_id, inherits_from)
    except BaseException:
        join_background(True)
        raise
    log(f"已创建版本 {version_id}，继承 {inherits_from}")

    join_background(cancel.is_set())
    if file_times["start"] and file_times["finish"] >= file_times["start"]:
        timer.add("文件传输(并行)", file_times["finish"] - file_times["start"])
    if meta_times["start"] and meta_times["finish"] >= meta_times["start"]:
        timer.add("元数据流(并行)", meta_times["finish"] - meta_times["start"])
    if hash_times["total"]:
        timer.add("本地哈希校验", hash_times["total"])
    error = files_result.get("error")
    if isinstance(error, DownloadCancelled):
        raise CurseForgePackError("导入已取消") from error
    if error is not None:
        if isinstance(error, CurseForgePackError):
            raise error
        raise CurseForgePackError(f"处理整合包文件失败：{error}") from error
    check_cancel()
    failures = list(files_result.get("failures") or [])
    downloaded = int(files_result.get("downloaded") or 0)
    imported += downloaded
    imported_bytes += int(files_result.get("bytes") or 0)
    skipped += int(files_result.get("skipped") or 0)
    if failures:
        detail = failures[0]
        raise CurseForgePackError(f"{len(failures)} 个文件下载失败：{detail}")

    check_cancel()
    progress(100, "猫猫已经把 CurseForge 整合包搬进猫窝")
    log(
        f"导入完成：{version_id} · 下载 {downloaded} 个文件 · "
        f"新增 {imported} 个文件"
        + (f" · 跳过 {skipped} 个已存在文件" if skipped else "")
    )
    timer.log_summary(
        f"下载 {downloaded} · 跳过 {skipped} · 总计 {timer.total():.0f} s"
    )
    return CurseForgeImportResult(
        version_id=version_id,
        imported_files=imported,
        skipped_files=skipped,
        imported_bytes=imported_bytes,
        downloaded_files=downloaded,
    )
