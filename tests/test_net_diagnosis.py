"""线路诊断的离线回归测试：不发起任何真实网络请求。"""

from __future__ import annotations

import os
import socket
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import net_diagnosis as net  # noqa: E402


def make_probe(
    family: str,
    *,
    reachable: bool = True,
    throughput: float = 0.0,
    ttfb: int = 0,
    status: int = 200,
    attempts: int = 1,
    rate_limited: bool = False,
    error: str = "",
) -> net.RouteProbe:
    return net.RouteProbe(
        family=family,
        label=family.upper(),
        host=f"{family}.example",
        reachable=reachable,
        status=status,
        ttfb_ms=ttfb,
        throughput_mbps=throughput,
        attempts=attempts,
        rate_limited=rate_limited,
        error=error,
    )


class ReportTextTests(unittest.TestCase):
    def test_text_contains_measurements_without_urls_or_hosts(self) -> None:
        report = net.RouteReport()
        fast = make_probe("bmclapi", throughput=6.5, ttfb=120, attempts=2)
        fast.recommended = True
        report.probes = [
            fast,
            make_probe("mojang", reachable=False, status=503, error="HTTP 503"),
            make_probe("modrinth", status=403),
            make_probe("curseforge", status=429, rate_limited=True),
        ]
        text = report.as_text()
        for token in (
            "可达",
            "首字节 120 ms",
            "6.50 MB/s",
            "重试 1 次",
            "推荐",
            "不可达",
            "HTTP 503",
            "HTTP 403（无法测速）",
            "被限流（429）",
        ):
            self.assertIn(token, text)
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)
        self.assertNotIn(".example", text)

    def test_errors_do_not_leak_full_urls(self) -> None:
        exc = urllib.error.HTTPError(
            "https://example.com/file?token=secret", 404, "Not Found", None, None
        )
        self.assertEqual(net._safe_error(exc), "HTTP 404")
        self.assertEqual(net._safe_error(socket.timeout()), "连接超时")
        self.assertEqual(net._safe_error(socket.gaierror()), "域名解析失败")
        self.assertEqual(net._safe_error(ConnectionResetError()), "连接被重置")
        self.assertEqual(
            net._safe_error(urllib.error.URLError(socket.gaierror())),
            "域名解析失败",
        )
        self.assertEqual(net._safe_error(RuntimeError("boom")), "请求失败")


class SuggestSourceTests(unittest.TestCase):
    def _suggest(self, mojang: net.RouteProbe, bmclapi: net.RouteProbe) -> str:
        report = net.RouteReport(probes=[mojang, bmclapi])
        net._suggest_source(report)
        self.assertTrue(report.source_reason)
        return report.source_suggestion

    def test_faster_side_wins_with_margin(self) -> None:
        self.assertEqual(
            self._suggest(
                make_probe("mojang", throughput=1.0),
                make_probe("bmclapi", throughput=2.0),
            ),
            "bmclapi",
        )
        self.assertEqual(
            self._suggest(
                make_probe("mojang", throughput=2.0),
                make_probe("bmclapi", throughput=1.0),
            ),
            "official",
        )

    def test_close_race_keeps_auto(self) -> None:
        self.assertEqual(
            self._suggest(
                make_probe("mojang", throughput=2.0),
                make_probe("bmclapi", throughput=2.2),
            ),
            "auto",
        )
        self.assertEqual(
            self._suggest(
                make_probe("mojang", ttfb=300),
                make_probe("bmclapi", ttfb=320),
            ),
            "auto",
        )

    def test_single_side_unreachable(self) -> None:
        self.assertEqual(
            self._suggest(
                make_probe("mojang", reachable=False),
                make_probe("bmclapi", ttfb=300),
            ),
            "bmclapi",
        )
        self.assertEqual(
            self._suggest(
                make_probe("mojang", ttfb=300),
                make_probe("bmclapi", reachable=False),
            ),
            "official",
        )
        self.assertEqual(
            self._suggest(
                make_probe("mojang", reachable=False),
                make_probe("bmclapi", reachable=False),
            ),
            "auto",
        )


class ProbeRetryTests(unittest.TestCase):
    def test_retries_until_reachable(self) -> None:
        target = net.ProbeTarget("mojang", "Mojang", "https://example.com/x")
        outcomes = [
            make_probe("mojang", reachable=False, status=503, error="HTTP 503"),
            make_probe("mojang", status=206, ttfb=50),
        ]

        with mock.patch.object(
            net, "_probe_once", side_effect=outcomes
        ) as probe_once, mock.patch.object(net.time, "sleep"):
            result = net._probe(target, None)
        self.assertTrue(result.reachable)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(probe_once.call_count, 2)

    def test_cancel_stops_retry(self) -> None:
        import threading

        target = net.ProbeTarget("mojang", "Mojang", "https://example.com/x")
        cancel = threading.Event()
        cancel.set()
        with mock.patch.object(net, "_probe_once") as probe_once:
            result = net._probe(target, cancel)
        probe_once.assert_not_called()
        self.assertFalse(result.reachable)
        self.assertEqual(result.error, "已取消")


class DiagnoseRoutesTests(unittest.TestCase):
    def test_parallel_run_reports_progress_and_suggestion(self) -> None:
        targets = (
            net.ProbeTarget("mojang", "Mojang", "https://mojang.example/a"),
            net.ProbeTarget("bmclapi", "BMCLAPI", "https://bmcl.example/a"),
            net.ProbeTarget("modrinth", "Modrinth", "https://modrinth.example/a"),
        )

        def fake_probe(target, _cancel):
            if target.family == "mojang":
                return make_probe("mojang", reachable=False, status=503, error="HTTP 503")
            return make_probe(target.family, ttfb=120, throughput=3.0)

        events: list[tuple[int, str]] = []
        with mock.patch.object(net, "PROBES", targets), mock.patch.object(
            net, "_probe", side_effect=fake_probe
        ):
            report = net.diagnose_routes(
                progress_cb=lambda percent, message: events.append((percent, message))
            )
        self.assertEqual(len(report.probes), 3)
        self.assertEqual(report.source_suggestion, "bmclapi")
        self.assertEqual(sum(1 for item in report.probes if item.recommended), 1)
        self.assertEqual(events[0][0], 1)
        self.assertEqual(events[-1], (100, "线路诊断完成"))


class SettingsRouteRowTests(unittest.TestCase):
    """设置页的线路诊断入口要能完整走通一次（伪 Worker，不联网）。"""

    @classmethod
    def setUpClass(cls) -> None:
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_button_runs_worker_and_shows_suggestion(self) -> None:
        from PySide6.QtCore import QObject, Signal

        import darkitten.ui.pages.settings as settings_module
        from darkitten.ui.main_window import MainWindow
        from darkitten.ui.pages.settings import SettingsPage

        class FakeRouteWorker(QObject):
            progress = Signal(int, str)
            finished = Signal(object, str)

            report = None

            def __init__(self, parent=None) -> None:
                super().__init__(parent)

            def start(self) -> None:
                self.progress.emit(50, "已测试 BMCLAPI")
                self.finished.emit(self.report, "")

            def cancel(self) -> None:
                pass

        window = MainWindow()
        try:
            window.switch_page("settings")
            page = window.findChildren(SettingsPage)[0]
            page.show_section("launcher")
            self.assertEqual(page.route_btn.text(), "一键线路诊断")
            self.assertTrue(page.route_hint.isHidden())

            current = str(window.config.download_source or "auto")
            suggestion = "official" if current != "official" else "bmclapi"
            report = net.RouteReport(
                probes=[
                    make_probe("mojang", ttfb=90, throughput=4.0),
                    make_probe("bmclapi", ttfb=400, throughput=0.4),
                ],
                source_suggestion=suggestion,
                source_reason="测试建议",
            )
            FakeRouteWorker.report = report
            with mock.patch.object(
                settings_module, "RouteDiagnosisWorker", FakeRouteWorker
            ):
                page.route_btn.click()
                self.app.processEvents()

            self.assertTrue(page.route_btn.isEnabled())
            self.assertEqual(page.route_btn.text(), "一键线路诊断")
            self.assertIn("线路诊断（本机测试", page.route_hint.text())
            self.assertEqual(page._route_suggestion, suggestion)
            self.assertFalse(page.route_apply_btn.isHidden())
            label = {
                "auto": "智能加速",
                "official": "Mojang 官方源",
                "bmclapi": "BMCLAPI 镜像",
            }[suggestion]
            self.assertEqual(page.route_apply_btn.text(), f"改用{label}")
        finally:
            window.close()


if __name__ == "__main__":
    unittest.main()
