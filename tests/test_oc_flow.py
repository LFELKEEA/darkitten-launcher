"""审判战启动 URL 与战果回传的界面流程测试（不真正开浏览器）。"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QUrl  # noqa: E402
from PySide6.QtNetwork import QTcpSocket  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from darkitten import judgement  # noqa: E402
from darkitten.ui import oc_dialog  # noqa: E402


class MainStub(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.opened = []

    def open_oc_chat(self) -> None:
        self.opened.append("chat")

    def open_oc_config(self) -> None:
        self.opened.append("config")


class FlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self._old_state = judgement.STATE_PATH
        self._old_launch = oc_dialog._launch_browser
        self._old_result = oc_dialog.JudgementResultDialog
        judgement.STATE_PATH = Path(self._temp.name) / "judgement.json"
        self.captured: dict = {}

        def fake_launch(url: str) -> bool:
            self.captured["url"] = url
            return True

        class FakeResult:
            def __init__(self, parent, applied) -> None:
                self.chat_requested = False
                self.captured_applied = applied
                captured["applied"] = applied

            def exec(self) -> int:
                return 0

        captured = self.captured
        self._fake_result = FakeResult
        oc_dialog._launch_browser = fake_launch
        oc_dialog.JudgementResultDialog = FakeResult
        self.main = MainStub()

    def tearDown(self) -> None:
        judgement.STATE_PATH = self._old_state
        oc_dialog._launch_browser = self._old_launch
        oc_dialog.JudgementResultDialog = self._old_result
        self.main.close()
        self._temp.cleanup()

    def test_start_url_and_hard_mercy_result(self) -> None:
        dialog = oc_dialog.JudgementDialog(self.main, None)
        dialog._start()
        self.assertTrue(dialog._playing)
        self.assertIn("url", self.captured)

        parsed = QUrl(self.captured["url"])
        # 页面由本地 HTTP 服务提供：file:// 在部分浏览器里会停在开始页。
        self.assertEqual(parsed.scheme(), "http")
        self.assertEqual(parsed.host(), "127.0.0.1")
        self.assertEqual(parsed.path(), "/")
        query = urllib.parse.parse_qs(parsed.query())
        callback = (query.get("cb") or [""])[0]
        token = (query.get("token") or [""])[0]
        self.assertTrue(callback.startswith("http://127.0.0.1:"))
        self.assertTrue(callback.endswith("/result"))
        self.assertEqual(token, dialog._server.token)

        dialog._on_result(
            {
                "route": "mercy",
                "diff": "hard",
                "turns": "50",
                "damage": "11",
                "hits": "6",
            }
        )
        self.assertFalse(dialog._playing)
        self.assertIsNone(dialog._server)
        state = judgement.load_state()
        self.assertEqual(
            judgement.active_persona(state), judgement.REWARD_ATTACHMENT
        )
        self.assertEqual(state["last"]["turns"], 50)
        dialog.close()

    def test_normal_route_does_not_unlock(self) -> None:
        dialog = oc_dialog.JudgementDialog(self.main, None)
        dialog._start()
        dialog._on_result(
            {
                "route": "mercy",
                "diff": "normal",
                "turns": "20",
                "damage": "3",
                "hits": "1",
            }
        )
        self.assertEqual(judgement.load_state()["rewards"], {})
        self.assertEqual(self.captured["applied"]["reward"], "")
        dialog.close()

    def test_stop_session_stops_server(self) -> None:
        dialog = oc_dialog.JudgementDialog(self.main, None)
        dialog._start()
        server = dialog._server
        self.assertTrue(server._server.isListening())
        dialog._stop_session()
        self.assertFalse(server._server.isListening())
        self.assertFalse(dialog._playing)
        self.assertIsNone(dialog._server)
        dialog.close()


class ResultServerHttpTests(unittest.TestCase):
    """本地服务必须能返回页面，否则浏览器会停在开始页。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.server = oc_dialog.ResultServer()
        self.assertTrue(self.server.start())
        self.port = self.server.port

    def tearDown(self) -> None:
        self.server.stop()
        self.server.deleteLater()

    def _request(self, target: str, timeout: float = 5.0) -> bytes:
        sock = QTcpSocket()
        sock.connectToHost("127.0.0.1", self.port)
        deadline = time.time() + timeout
        while time.time() < deadline:
            QApplication.processEvents()
            if sock.state() == QTcpSocket.ConnectedState:
                break
            sock.waitForConnected(50)
        self.assertEqual(sock.state(), QTcpSocket.ConnectedState)
        payload = (
            f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        sock.write(payload)
        chunks = bytearray()
        while time.time() < deadline:
            QApplication.processEvents()
            if sock.bytesAvailable():
                chunks.extend(bytes(sock.readAll()))
            if sock.state() == QTcpSocket.UnconnectedState:
                if sock.bytesAvailable():
                    chunks.extend(bytes(sock.readAll()))
                break
            sock.waitForReadyRead(30)
        sock.abort()
        return bytes(chunks)

    def test_index_serves_html(self) -> None:
        raw = self._request("/")
        head, _, body = raw.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 200"), head[:80])
        self.assertIn(b"text/html", head)
        self.assertIn(b"<", body[:200])

    def test_result_rejects_bad_token(self) -> None:
        raw = self._request("/result?token=wrong")
        self.assertTrue(raw.startswith(b"HTTP/1.1 403"), raw[:80])

    def test_result_accepts_token(self) -> None:
        raw = self._request("/result?token=" + self.server.token + "&route=mercy")
        self.assertTrue(raw.startswith(b"HTTP/1.1 204"), raw[:80])


if __name__ == "__main__":
    unittest.main()