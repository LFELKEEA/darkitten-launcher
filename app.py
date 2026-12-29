from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from PySide6.QtCore import QLibraryInfo, QLocale, QProcess, QTimer, Qt, QTranslator, QUrl
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import QApplication

from darkitten import crash_guard, self_heal, supervisor
from darkitten.bridge import BridgeServer
from darkitten.config import APP_NAME, LOG_DIR, Config, ensure_dirs
from darkitten.single_instance import SingleInstanceGuard
from darkitten.ui import icons, theme
from darkitten.ui.animations import SplashScreen
from darkitten.ui.main_window import MainWindow
from darkitten.ui.wheel_guard import install_wheel_guard


_CRASH_DIALOG_OPEN = False
# 被 supervisor 守护时，子进程用这个退出码表示「请重新拉起我」。
RESTART_EXIT_CODE = 71
# 未处理异常弹出说明后，用户长时间不操作就自动重启，避免卡在坏状态。
CRASH_AUTO_RESTART_MS = 20_000
SAFE_BOOT = "--safe-boot"


def _restart_launcher() -> None:
    """崩溃后重启自己。

    被父进程守护时只退出并交回退出码，让 supervisor 统一重启，避免
    同时出现两个启动器；没有被守护（调试、截图或用户禁用了守护）时
    直接拉起新进程。
    """
    app = QApplication.instance()
    if os.environ.get("DKL_SUPERVISED") == "1":
        if app is not None:
            app.exit(RESTART_EXIT_CODE)
        else:
            os._exit(RESTART_EXIT_CODE)
        return
    program = sys.executable
    arguments = sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv
    QProcess.startDetached(program, arguments, str(PROJECT_DIR))
    if app is not None:
        # 应用级退出不能被“关闭到托盘”的选择框拦住，否则崩溃重启会卡死。
        app.setProperty("dkl_force_quit", True)
        app.quit()
    else:
        os._exit(0)


def _open_log_folder() -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(LOG_DIR)))


def _show_crash_dialog(
    summary: str, text: str, log_path, *, auto_restart: bool = True
) -> None:
    """弹出崩溃说明；界面起不来时直接自动重启。

    ``auto_restart=False`` 用于后台线程的偶发错误：只记录并提示，
    不打断正在使用的启动器。
    """
    global _CRASH_DIALOG_OPEN
    app = QApplication.instance()
    if app is None:
        if auto_restart:
            _restart_launcher()
        return
    if _CRASH_DIALOG_OPEN:
        return
    _CRASH_DIALOG_OPEN = True

    def build() -> None:
        global _CRASH_DIALOG_OPEN
        try:
            from darkitten.ui.crash_dialog import LauncherCrashDialog

            dialog = LauncherCrashDialog(
                None,
                summary=summary,
                detail=text,
                log_path=log_path,
                restart=_restart_launcher,
                open_logs=_open_log_folder,
            )
            dialog.finished.connect(lambda _=0: _clear_crash_flag())
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            if auto_restart:
                QTimer.singleShot(
                    CRASH_AUTO_RESTART_MS,
                    lambda: _auto_restart_if_open(dialog),
                )
        except Exception:
            _clear_crash_flag()
            if auto_restart:
                _restart_launcher()

    QTimer.singleShot(0, build)


def _auto_restart_if_open(dialog) -> None:
    """弹窗一直没人处理时自动重启；用户已经关掉就什么都不做。"""
    if not _CRASH_DIALOG_OPEN:
        return
    try:
        visible = bool(dialog.isVisible())
    except RuntimeError:
        visible = False
    if visible:
        _restart_launcher()


def _clear_crash_flag() -> None:
    global _CRASH_DIALOG_OPEN
    _CRASH_DIALOG_OPEN = False


def _install_exception_hook() -> None:
    def handler(exc_type, exc_value, exc_tb):
        text = crash_guard.format_exception_text(exc_type, exc_value, exc_tb)
        path = crash_guard.write_crash_log(
            exc_type, exc_value, exc_tb, LOG_DIR
        )
        try:
            sys.__excepthook__(exc_type, exc_value, exc_tb)
        except Exception:
            pass
        _show_crash_dialog(
            "启动器遇到了一个未处理的问题，已写入日志。",
            text,
            path,
        )

    def thread_handler(args) -> None:
        name = args.thread.name if args.thread is not None else "unknown"
        text = crash_guard.format_exception_text(
            args.exc_type, args.exc_value, args.exc_traceback
        )
        path = crash_guard.write_crash_log(
            args.exc_type,
            args.exc_value,
            args.exc_traceback,
            LOG_DIR,
            thread_name=name,
        )
        try:
            threading.__excepthook__(args)
        except Exception:
            pass
        _show_crash_dialog(
            f"后台线程「{name}」出错，部分功能可能不可用。",
            text,
            path,
            auto_restart=False,
        )

    sys.excepthook = handler
    threading.excepthook = thread_handler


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


def _set_windows_app_id() -> None:
    """让 Windows 把启动器识别为独立应用，任务栏使用自己的图标。

    启动器通过 pythonw.exe 运行，任务栏默认按解释器分组，显示的是
    Python 的文件图标，即使窗口已经 setWindowIcon。给当前进程设置
    显式 AppUserModelID 后，任务栏会改用窗口图标，固定到任务栏也
    会保留启动器图标。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID("LFELKEEA.DarkittenLauncher")
    except Exception:
        # 设置失败只影响任务栏图标，不能影响启动流程。
        pass


def main() -> int:
    _set_windows_app_id()
    # 崩溃守护：正常情况下当前进程变成父进程，真正的界面跑在子进程里。
    # 子进程异常退出（包括 Qt 原生崩溃）会被自动拉起；连续崩溃会切到
    # 安全启动，超过上限则用系统原生弹窗说明情况。
    guarded_code = supervisor.maybe_take_over()
    if guarded_code is not None:
        return guarded_code

    safe_boot = SAFE_BOOT in sys.argv
    if safe_boot:
        # 安全启动：软件渲染 + 跳过在线预热，绕开显卡驱动和缓存问题。
        os.environ.setdefault("QT_OPENGL", "software")
        os.environ.setdefault("QT_QUICK_BACKEND", "software")

    if "--debug" in sys.argv:
        import faulthandler

        faulthandler.dump_traceback_later(25, exit=True)

    os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "1")
    # 先把上次运行留下的坏配置、坏缓存收拾干净，再读取配置。
    heal_report = self_heal.run_startup_heal()
    ensure_dirs()
    _install_exception_hook()
    # 原生崩溃（例如 Qt 访问冲突）不会走 Python 异常钩子，靠它留下线程栈。
    crash_guard.install_faulthandler(LOG_DIR)

    _debug("creating QApplication")
    app = QApplication(sys.argv[:1])
    _install_chinese_translations(app)
    # 主线程心跳：界面卡住超过阈值时自动把线程栈写进 launcher-stall.log。
    watchdog = crash_guard.StallWatchdog(LOG_DIR / "launcher-stall.log")
    watchdog.start()
    heartbeat = QTimer(app)
    heartbeat.setInterval(1000)
    heartbeat.timeout.connect(watchdog.beat)
    heartbeat.start()
    app.aboutToQuit.connect(watchdog.stop)
    app._stall_watchdog = watchdog  # 防止被回收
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
    # 安全启动时连动画也省掉，尽量少碰显卡相关代码。
    use_splash = not shot and "--no-splash" not in sys.argv and not safe_boot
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
    # 安全启动时跳过一切联网预热，先保证界面能起来。
    if (
        not shot
        and not safe_boot
        and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"
    ):
        from darkitten import curseforge, net_tune

        curseforge.warm_up()
        # 后台先测一次网络档位，用户开始下载时就能直接用合适的并发和超时。
        net_tune.prewarm()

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

    def announce_startup_notes() -> None:
        """把自检修复和安全启动的结果用一句话告诉用户。"""
        notes: list[str] = []
        if safe_boot:
            notes.append("已使用安全启动：关闭显卡加速和在线预热")
        heal_text = self_heal.short_text(heal_report)
        if heal_text:
            notes.append(heal_text)
        if notes:
            window.toast("；".join(notes), "info")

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
            QTimer.singleShot(1500, announce_startup_notes)

        splash.finished.connect(reveal)
        # finished 依赖淡出动画收尾，极端情况下可能不再发出，这里兜底。
        QTimer.singleShot(4000, reveal)
    else:
        _debug("showing main window")
        window.show()
        window.raise_()
        window.activateWindow()
        offer_shortcut()
        QTimer.singleShot(1500, announce_startup_notes)
    _debug("window shown")
    if shot:
        page = _arg_value("--page", "home")
        delay = int(_arg_value("--delay", "2200"))
        forced_theme = _arg_value("--theme")
        if forced_theme in ("light", "dark"):
            window.apply_theme(forced_theme)
        if page in ("home", "download", "mods", "skin", "room", "server", "settings"):
            window.switch_page(page)
        section = _arg_value("--settings-section")
        if page == "settings" and section:
            window.settings_page.show_section(section)

        def prepare() -> None:
            _debug("capturing screenshot")
            saved = window.grab().save(shot)
            _debug(f"screenshot saved={saved}")
            # 截图模式是自动化退出，不能触发主窗口的“关闭到托盘”选择框。
            app.setProperty("dkl_force_quit", True)
            app.quit()

        QTimer.singleShot(max(300, delay), prepare)

    _debug("entering event loop")
    code = app.exec()
    _debug(f"event loop exited {code}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
