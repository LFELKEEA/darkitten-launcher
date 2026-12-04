from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from PySide6.QtCore import QLibraryInfo, QLocale, QTimer, Qt, QTranslator
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from darkitten.bridge import BridgeServer
from darkitten.config import APP_NAME, LOG_DIR, Config, ensure_dirs
from darkitten.single_instance import SingleInstanceGuard
from darkitten.ui import icons, theme
from darkitten.ui.animations import SplashScreen
from darkitten.ui.main_window import MainWindow
from darkitten.ui.wheel_guard import install_wheel_guard


def _install_exception_hook() -> None:
    def handler(exc_type, exc_value, exc_tb):
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            (LOG_DIR / "crash.log").write_text(text, encoding="utf-8")
        except Exception:
            pass
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = handler


_TRANSLATORS: list[QTranslator] = []


def _install_chinese_translations(app: QApplication) -> None:
    """让 QColorDialog 等 Qt 标准对话框也显示中文。

    启动器自己的文案早就是中文，之前右键取色器里出现“Basic colors /
    Pick Screen Color / OK / Cancel”，是因为 Qt 自带的翻译没有加载。
    """
    path = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    for name in ("qtbase_zh_CN", "qt_zh_CN"):
        translator = QTranslator(app)
        if translator.load(name, path):
            app.installTranslator(translator)
            _TRANSLATORS.append(translator)
    try:
        QLocale.setDefault(QLocale(QLocale.Language.Chinese, QLocale.Country.China))
    except Exception:
        pass


def _custom_theme_colors(config) -> dict[str, str]:
    if not bool(getattr(config, "custom_theme_enabled", False)):
        return {}
    return {
        key: str(getattr(config, f"custom_{key}", "") or "")
        for key in ("bg", "card", "text")
    }


def _arg_value(name: str, default: str = "") -> str:
    try:
        index = sys.argv.index(name)
        return sys.argv[index + 1]
    except (ValueError, IndexError):
        return default


def _debug(message: str) -> None:
    if "--debug" in sys.argv:
        print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def main() -> int:
    if "--debug" in sys.argv:
        import faulthandler

        faulthandler.dump_traceback_later(25, exit=True)

    os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "1")
    ensure_dirs()
    _install_exception_hook()

    _debug("creating QApplication")
    app = QApplication(sys.argv[:1])
    _install_chinese_translations(app)
    # 全面禁止滚轮改值：滚轮只滚动页面，不再误改下拉框、滑杆和数字框。
    install_wheel_guard(app)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setOrganizationName("DarkittenLauncher")
    app.setWindowIcon(icons.app_icon())
    app.setFont(QFont("Microsoft YaHei UI", 9))
    app.setQuitOnLastWindowClosed(True)

    # 截图/QA 模式必须能并行运行；正常启动则只允许一个常驻实例。
    single_instance: SingleInstanceGuard | None = None
    if "--screenshot" not in sys.argv:
        single_instance = SingleInstanceGuard()
        if not single_instance.acquire():
            _debug("another launcher instance is running; activation sent")
            return 0

    config = Config.load()
    custom_colors = _custom_theme_colors(config)
    theme.set_current(
        config.theme,
        config.theme_palette,
        str(getattr(config, "theme_accent", "") or ""),
        custom_colors,
    )
    app.setStyleSheet(
        theme.stylesheet(
            config.theme,
            config.theme_palette,
            str(getattr(config, "theme_accent", "") or ""),
            int(getattr(config, "surface_opacity", 100) or 100),
            custom_colors,
        )
    )

    shot = _arg_value("--screenshot")
    use_splash = not shot and "--no-splash" not in sys.argv
    if use_splash:
        # splash 是启动阶段唯一的可见窗口，先关闭自动退出，避免它收尾时
        # 触发 quitOnLastWindowClosed 把整个启动器带走。
        app.setQuitOnLastWindowClosed(False)
    splash: SplashScreen | None = None
    if use_splash:
        _debug("showing splash")
        splash = SplashScreen()
        splash.start()
        app.processEvents()

    _debug("building main window")
    window = MainWindow(config)

    # 后台提前握手 CurseForge 镜像：镜像 TLS 握手要 1.5-2 秒，先把连接
    # 放进连接池，用户点开 Mod 搜索时就不用再等这一步。
    if not shot and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
        from darkitten import curseforge

        curseforge.warm_up()

    # 工坊联动桥：只在正常运行时启动，截图/离屏模式不写 bridge.json。
    bridge: BridgeServer | None = None
    if "--no-bridge" not in sys.argv and "QT_QPA_PLATFORM" not in os.environ:
        try:
            bridge = BridgeServer(config)
            bridge.signals.activate.connect(window.show_from_tray)
            bridge.signals.launch.connect(window.launch_version)
            bridge.start()
            _debug(f"bridge listening on {bridge.base_url}")
            app.aboutToQuit.connect(bridge.stop)
        except Exception as exc:  # noqa: BLE001 - 联动失败不能影响启动器本体
            _debug(f"bridge start failed: {exc}")
            bridge = None

    if single_instance is not None:
        single_instance.activated.connect(window.show_from_tray)
        single_instance.flush_pending_activation()
        app.aboutToQuit.connect(single_instance.close)

    def offer_shortcut() -> None:
        if shot or os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return
        QTimer.singleShot(900, window.offer_shortcut_once)

    if use_splash and splash is not None:
        revealed = False

        def reveal() -> None:
            nonlocal revealed
            if revealed:
                return
            revealed = True
            _debug("showing main window")
            window.show()
            window.raise_()
            window.activateWindow()
            # 先隐藏 splash 再销毁，等主窗口真正显示后再恢复“最后一个窗口
            # 关闭即退出”，避免 splash 收尾时把整个启动器带走。
            splash.hide()
            QTimer.singleShot(0, splash.deleteLater)
            # 后台运行时窗口只是隐藏，不能让“最后一个窗口关闭”把进程带走。
            app.setQuitOnLastWindowClosed(not window.background_active())
            offer_shortcut()

        splash.finished.connect(reveal)
        # finished 依赖淡出动画收尾，极端情况下可能不再发出，这里兜底。
        QTimer.singleShot(4000, reveal)
    else:
        _debug("showing main window")
        window.show()
        window.raise_()
        window.activateWindow()
        offer_shortcut()
    _debug("window shown")
    if shot:
        page = _arg_value("--page", "home")
        delay = int(_arg_value("--delay", "2200"))
        forced_theme = _arg_value("--theme")
        if forced_theme in ("light", "dark"):
            window.apply_theme(forced_theme)
        if page in ("home", "download", "mods", "skin", "room", "server", "settings"):
            window.switch_page(page)

        def prepare() -> None:
            _debug("capturing screenshot")
            saved = window.grab().save(shot)
            _debug(f"screenshot saved={saved}")
            app.quit()

        QTimer.singleShot(max(300, delay), prepare)

    _debug("entering event loop")
    code = app.exec()
    _debug(f"event loop exited {code}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
