"""下载线路一键诊断（只在本机运行）。

逐一访问各下载主机族的公开小文件，记录可达性、首字节时间、实测吞吐、
重试次数和 429 限流，并给出当前网络下更合适的原版下载源建议。

报告只保留主机名和脱敏后的错误类型，不写入完整 URL、查询参数或任何令牌。
"""

from __future__ import annotations

import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from urllib.parse import urlsplit

MAX_BYTES = 512 * 1024
TIMEOUT = 6.0
MAX_ATTEMPTS = 2
RETRY_DELAY = 0.4
USER_AGENT = "DarkittenLauncher-NetDiagnosis"


@dataclass(frozen=True)
class ProbeTarget:
    family: str
    label: str
    url: str


# 只选公开、无需令牌的小文件；用于测量线路本身，不读取任何账户数据。
PROBES: tuple[ProbeTarget, ...] = (
    ProbeTarget(
        "mojang",
        "Mojang 官方",
        "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json",
    ),
    ProbeTarget(
        "bmclapi",
        "BMCLAPI",
        "https://bmclapi2.bangbang93.com/mc/game/version_manifest_v2.json",
    ),
    ProbeTarget(
        "modrinth",
        "Modrinth API",
        "https://api.modrinth.com/v2/tag/game_version",
    ),
    ProbeTarget(
        "curseforge",
        "CurseForge CDN",
        "https://mediafilez.forgecdn.net/",
    ),
    ProbeTarget(
        "maven",
        "Maven Central",
        "https://repo1.maven.org/maven2/net/fabricmc/fabric-loader/0.16.9/"
        "fabric-loader-0.16.9.pom",
    ),
    ProbeTarget(
        "paper",
        "PaperMC",
        "https://api.papermc.io/v2/projects/paper",
    ),
)


@dataclass
class RouteProbe:
    family: str
    label: str
    host: str
    reachable: bool = False
    status: int = 0
    ttfb_ms: int = 0
    throughput_mbps: float = 0.0
    bytes_read: int = 0
    attempts: int = 1
    rate_limited: bool = False
    error: str = ""
    recommended: bool = False

    @property
    def score(self) -> float:
        if not self.reachable or self.rate_limited:
            return 0.0
        if self.throughput_mbps > 0:
            return self.throughput_mbps
        if self.ttfb_ms > 0:
            return max(0.01, 0.6 / max(0.2, self.ttfb_ms / 1000))
        return 0.05


@dataclass
class RouteReport:
    probes: list[RouteProbe] = field(default_factory=list)
    source_suggestion: str = "auto"
    source_reason: str = ""
    generated_at: float = field(default_factory=time.time)

    def probe(self, family: str) -> RouteProbe | None:
        for item in self.probes:
            if item.family == family:
                return item
        return None

    def as_text(self) -> str:
        lines = ["线路诊断（本机测试，不上传任何数据）"]
        if not self.probes:
            lines.append("没有可用的测试结果。")
            return "\n".join(lines)
        for item in sorted(self.probes, key=lambda row: row.score, reverse=True):
            parts: list[str] = []
            if item.reachable:
                parts.append("可达")
                if item.ttfb_ms:
                    parts.append(f"首字节 {item.ttfb_ms} ms")
                if item.throughput_mbps:
                    parts.append(f"{item.throughput_mbps:.2f} MB/s")
                elif item.status:
                    parts.append(f"HTTP {item.status}（无法测速）")
            else:
                parts.append("不可达")
            if item.attempts > 1:
                parts.append(f"重试 {item.attempts - 1} 次")
            if item.rate_limited:
                parts.append("被限流（429）")
            if item.error:
                parts.append(item.error)
            if item.recommended:
                parts.append("推荐")
            lines.append(f"{item.label}：{' · '.join(parts)}")
        if self.source_reason:
            lines.append("")
            lines.append(self.source_reason)
        return "\n".join(lines)


def _host_of(url: str) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except Exception:
        return ""


def _safe_error(exc: BaseException) -> str:
    """只保留错误类型，避免把带查询参数的完整 URL 带进界面或日志。"""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "连接超时"
    if isinstance(exc, socket.gaierror):
        return "域名解析失败"
    if isinstance(exc, ConnectionResetError):
        return "连接被重置"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return "连接超时"
        if isinstance(reason, socket.gaierror):
            return "域名解析失败"
        return "无法连接"
    if isinstance(exc, ssl_error_types()):
        return "TLS 握手失败"
    return "请求失败"


def ssl_error_types() -> tuple[type[BaseException], ...]:
    try:
        import ssl

        return (ssl.SSLError,)
    except Exception:
        return ()


def _probe_once(target: ProbeTarget) -> RouteProbe:
    probe = RouteProbe(
        family=target.family,
        label=target.label,
        host=_host_of(target.url),
    )
    request = urllib.request.Request(
        target.url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Range": f"bytes=0-{MAX_BYTES - 1}",
        },
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            probe.ttfb_ms = max(0, int((time.perf_counter() - started) * 1000))
            probe.status = int(getattr(response, "status", 0) or 0)
            probe.reachable = True
            body = response.read(MAX_BYTES)
            elapsed = max(0.001, time.perf_counter() - started)
    except urllib.error.HTTPError as exc:
        probe.ttfb_ms = max(0, int((time.perf_counter() - started) * 1000))
        probe.status = int(exc.code or 0)
        # 403/404 也说明线路可达，只是这个地址不给下载。
        probe.reachable = probe.status < 500
        probe.rate_limited = probe.status == 429
        probe.error = _safe_error(exc)
        return probe
    except Exception as exc:
        probe.error = _safe_error(exc)
        return probe
    probe.bytes_read = len(body)
    if probe.bytes_read >= 64 * 1024 and elapsed > 0:
        probe.throughput_mbps = probe.bytes_read / elapsed / 1024 / 1024
    return probe


def _probe(target: ProbeTarget, cancel_event: threading.Event | None) -> RouteProbe:
    last: RouteProbe | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if cancel_event is not None and cancel_event.is_set():
            break
        result = _probe_once(target)
        result.attempts = attempt
        last = result
        if result.reachable and not result.rate_limited:
            return result
        if attempt < MAX_ATTEMPTS:
            time.sleep(RETRY_DELAY)
    return last or RouteProbe(
        family=target.family,
        label=target.label,
        host=_host_of(target.url),
        error="已取消",
    )


def _suggest_source(report: RouteReport) -> None:
    mojang = report.probe("mojang")
    bmclapi = report.probe("bmclapi")
    if mojang is None or bmclapi is None:
        report.source_suggestion = "auto"
        report.source_reason = "缺少原版线路数据，建议保持智能加速。"
        return
    if not mojang.reachable and bmclapi.reachable:
        report.source_suggestion = "bmclapi"
        report.source_reason = "Mojang 官方不可达，建议使用 BMCLAPI 镜像。"
        return
    if not bmclapi.reachable and mojang.reachable:
        report.source_suggestion = "official"
        report.source_reason = "BMCLAPI 不可达，建议使用 Mojang 官方源。"
        return
    if not mojang.reachable and not bmclapi.reachable:
        report.source_suggestion = "auto"
        report.source_reason = "两条原版线路都不可达，建议检查网络或代理后再试。"
        return
    if bmclapi.score > mojang.score * 1.25:
        report.source_suggestion = "bmclapi"
        report.source_reason = "BMCLAPI 实测更快，建议使用 BMCLAPI 镜像。"
    elif mojang.score > bmclapi.score * 1.25:
        report.source_suggestion = "official"
        report.source_reason = "Mojang 官方实测更快，建议使用 Mojang 官方源。"
    else:
        report.source_suggestion = "auto"
        report.source_reason = "两条原版线路接近，建议保持智能加速自动选择。"


def diagnose_routes(
    progress_cb=None,
    cancel_event: threading.Event | None = None,
    workers: int = 6,
) -> RouteReport:
    """并行探测所有线路；progress_cb(percent, message) 只报告主机名。"""
    progress = progress_cb or (lambda _p, _m: None)
    report = RouteReport()
    total = len(PROBES)
    done = 0
    progress(1, "正在准备线路诊断…")
    with ThreadPoolExecutor(max_workers=max(1, min(int(workers), total))) as pool:
        futures = {
            pool.submit(_probe, target, cancel_event): target for target in PROBES
        }
        for future in as_completed(futures):
            if cancel_event is not None and cancel_event.is_set():
                break
            target = futures[future]
            try:
                result = future.result()
            except Exception:
                result = RouteProbe(
                    family=target.family,
                    label=target.label,
                    host=_host_of(target.url),
                    error="请求失败",
                )
            report.probes.append(result)
            done += 1
            progress(
                max(2, int(done * 96 / max(1, total))),
                f"已测试 {result.label}",
            )
    report.probes.sort(key=lambda item: item.score, reverse=True)
    if report.probes and not (cancel_event is not None and cancel_event.is_set()):
        report.probes[0].recommended = True
    _suggest_source(report)
    progress(100, "线路诊断完成")
    return report
