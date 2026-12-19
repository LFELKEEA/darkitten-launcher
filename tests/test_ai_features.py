"""AI 诊断 / AI 搜索 / 崩溃保护相关模块的单元测试（不联网）。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import ai_search, ai_service, crash_guard, mod_install  # noqa: E402
from darkitten.ai_diagnosis import (  # noqa: E402
    DiagnosisAction,
    DiagnosisContext,
    execute_actions,
    parse_diagnosis,
)
from darkitten.ai_service import AIServiceError  # noqa: E402
from darkitten.oc import OCConfig  # noqa: E402


class AIServiceTests(unittest.TestCase):
    def test_parse_json_with_fence_and_trailing_comma(self) -> None:
        text = (
            "好的，结果如下：\n```json\n"
            '{"summary":"测试","causes":[],"actions":[],"manual":["a","a"],}\n'
            "```\n"
        )
        data = ai_service.parse_json_reply(text)
        self.assertEqual(data["summary"], "测试")

    def test_parse_json_rejects_garbage(self) -> None:
        with self.assertRaises(AIServiceError):
            ai_service.parse_json_reply("这不是 JSON")

    def test_text_list_dedupes_and_limits(self) -> None:
        self.assertEqual(
            ai_service.text_list(["a", " a ", "b"], limit=5), ["a", "b"]
        )
        self.assertEqual(ai_service.text_list("x"), ["x"])
        self.assertEqual(ai_service.text_list(None), [])

    def test_config_roundtrip_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old_path = ai_service.CONFIG_PATH
            ai_service.CONFIG_PATH = root / "ai_assistant.json"
            try:
                saved = OCConfig(
                    base_url="https://api.example.com/v1",
                    model="model-a",
                    api_key="sk-test",
                    temperature=1.2,
                    timeout=200,
                )
                ai_service.save_ai_config(saved)
                loaded = ai_service.load_ai_config()
                self.assertTrue(loaded.ready)
                self.assertEqual(loaded.model, "model-a")
                self.assertEqual(loaded.temperature, 0.2)

                ai_service.CONFIG_PATH = root / "missing.json"
                fallback_config = OCConfig(
                    base_url="https://fallback.example.com/v1",
                    model="fallback",
                    api_key="sk-fallback",
                    temperature=0.9,
                    timeout=60,
                )
                with mock.patch.object(
                    ai_service,
                    "_fallback_configs",
                    return_value=[fallback_config],
                ):
                    fallback = ai_service.load_ai_config()
                self.assertTrue(fallback.ready)
                self.assertEqual(fallback.model, "fallback")
                self.assertEqual(fallback.temperature, 0.2)
                self.assertGreaterEqual(fallback.timeout, 120)
            finally:
                ai_service.CONFIG_PATH = old_path


class AIDiagnosisTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.mods = self.root / "mods"
        self.mods.mkdir()
        (self.mods / "sodium.jar").write_bytes(b"fake")
        (self.mods / "conflict.jar").write_bytes(b"fake")
        self.context = DiagnosisContext(
            kind="game",
            name="测试版本",
            game_version="1.21.8",
            loader="fabric",
            target_dir=self.mods,
            version_id="test-version",
            memory_mb=4096,
            items=[
                {"name": "Sodium", "filename": "sodium.jar", "enabled": True},
                {"name": "Conflict", "filename": "conflict.jar", "enabled": True},
            ],
        )

    def tearDown(self) -> None:
        self._temp.cleanup()

    def test_parse_diagnosis_keeps_only_real_files(self) -> None:
        payload = {
            "summary": "可能是 Sodium 冲突",
            "causes": [
                {"title": "Mixin 冲突", "detail": "日志里出现 Mixin", "confidence": "high"}
            ],
            "actions": [
                {
                    "type": "disable_file",
                    "title": "移出 conflict.jar",
                    "target": "conflict.jar",
                },
                {
                    "type": "disable_file",
                    "title": "移出不存在",
                    "target": "missing.jar",
                },
                {
                    "type": "install_dependency",
                    "title": "补装 Fabric API",
                    "target": "fabric-api",
                },
                {
                    "type": "set_memory",
                    "title": "提高内存",
                    "value": 100,
                },
            ],
            "manual": ["确认光影是否兼容"],
        }
        diagnosis = parse_diagnosis(json.dumps(payload), self.context)
        self.assertEqual(diagnosis.summary, "可能是 Sodium 冲突")
        self.assertTrue(diagnosis.causes[0].startswith("[可信度高]"))
        self.assertEqual(
            [item.kind for item in diagnosis.actions],
            ["disable_file", "install_dependency", "set_memory"],
        )
        self.assertEqual(diagnosis.actions[-1].amount, 1024)
        self.assertEqual(diagnosis.manual, ["确认光影是否兼容"])

    def test_set_memory_rejected_for_server(self) -> None:
        server = DiagnosisContext(
            kind="server_plugin",
            name="测试服务端",
            game_version="1.21.8",
            loader="paper",
            target_dir=self.mods,
        )
        payload = {
            "summary": "内存不足",
            "actions": [{"type": "set_memory", "title": "加内存", "value": 4096}],
        }
        diagnosis = parse_diagnosis(json.dumps(payload), server)
        self.assertEqual(diagnosis.actions, [])

    def test_execute_disable_file_moves_to_backup(self) -> None:
        action = DiagnosisAction(
            kind="disable_file",
            title="移出 conflict.jar",
            target="conflict.jar",
        )
        results = execute_actions(self.context, [action])
        self.assertTrue(results[0].ok)
        self.assertFalse((self.mods / "conflict.jar").exists())
        backups = list(
            (self.root / ".dkl-mod-backups").glob("ai-*/conflict.jar")
        )
        self.assertEqual(len(backups), 1)

    def test_execute_set_memory_saves_config(self) -> None:
        class FakeConfig:
            def __init__(self) -> None:
                self.version_memory = {}
                self.saved = False

            def save(self) -> None:
                self.saved = True

        config = FakeConfig()
        action = DiagnosisAction(
            kind="set_memory", title="调整为 6144", amount=6144
        )
        results = execute_actions(self.context, [action], config=config)
        self.assertTrue(results[0].ok)
        self.assertEqual(config.version_memory["test-version"], 6144)
        self.assertTrue(config.saved)

    def test_execute_install_without_network_returns_error(self) -> None:
        action = DiagnosisAction(
            kind="install_dependency", title="补装 X", target="missing-mod"
        )
        with mock.patch.object(
            mod_install, "install_by_name", return_value=(False, "没找到")
        ) as patched:
            results = execute_actions(self.context, [action])
        self.assertFalse(results[0].ok)
        patched.assert_called_once()


class AISearchTests(unittest.TestCase):
    def test_parse_plan(self) -> None:
        plan = ai_search.parse_plan(
            '{"queries":["minimap","map mod"],"keywords":["地图"],"summary":"小地图"}'
        )
        self.assertEqual(plan.queries, ["minimap", "map mod"])
        self.assertEqual(plan.keywords, ["地图"])
        self.assertEqual(plan.summary, "小地图")

    def test_apply_rank_orders_and_reasons(self) -> None:
        candidates = [
            ai_search.SearchCandidate(hit={"title": "A"}),
            ai_search.SearchCandidate(hit={"title": "B"}),
            ai_search.SearchCandidate(hit={"title": "C"}),
        ]
        text = '{"picks":[{"index":2,"reason":"更合适"},{"index":1,"reason":"备选"}]}'
        ordered = ai_search.apply_rank(candidates, text)
        self.assertEqual([item.hit["title"] for item in ordered], ["B", "A", "C"])
        self.assertEqual(ordered[0].reason, "更合适")

    def test_apply_rank_ignores_bad_index(self) -> None:
        candidates = [ai_search.SearchCandidate(hit={"title": "A"})]
        ordered = ai_search.apply_rank(
            candidates, '{"picks":[{"index":9,"reason":"x"}]}'
        )
        self.assertEqual([item.hit["title"] for item in ordered], ["A"])

    def test_search_candidates_dedupes_hits(self) -> None:
        plan = ai_search.SearchPlan(queries=["map", "minimap"])
        hit = {"project_id": "p1", "title": "Map"}
        with mock.patch(
            "darkitten.modrinth.search_mods",
            return_value={"hits": [hit]},
        ) as search:
            result = ai_search.search_candidates(
                plan, kind="mod", game_version="1.21.8", loader="fabric"
            )
        self.assertEqual(len(result), 1)
        self.assertEqual(search.call_count, 2)

    def test_search_with_ai_falls_back_when_model_fails(self) -> None:
        config = OCConfig(api_key="sk", base_url="https://x", model="m")
        candidate = ai_search.SearchCandidate(hit={"project_id": "p1"})
        with mock.patch.object(
            ai_search, "chat", side_effect=RuntimeError("boom")
        ), mock.patch.object(
            ai_search, "search_candidates", return_value=[candidate]
        ):
            plan, candidates, warnings = ai_search.search_with_ai(
                config,
                "小地图",
                kind="mod",
                game_version="1.21.8",
                loader="fabric",
            )
        self.assertEqual(candidates, [candidate])
        self.assertTrue(any("检索词" in item for item in warnings))
        self.assertEqual(plan.queries, ["小地图"])


class ModInstallTests(unittest.TestCase):
    def test_pick_project_prefers_exact(self) -> None:
        hits = [
            {"slug": "sodium-extra", "title": "Sodium Extra"},
            {"slug": "sodium", "title": "Sodium"},
        ]
        picked = mod_install.pick_project(hits, "Sodium")
        self.assertEqual(picked["slug"], "sodium")

    def test_install_by_name_without_match(self) -> None:
        with mock.patch.object(mod_install, "resolve_any", return_value=None):
            ok, message = mod_install.install_by_name(
                "missing",
                kind="mod",
                game_version="1.21.8",
                loader="fabric",
                target_dir=Path("."),
            )
        self.assertFalse(ok)
        self.assertIn("没有找到", message)

    def test_install_hits_installs_and_dependency(self) -> None:
        version = {"project_id": "root", "files": []}
        dep_version = {"project_id": "dep", "files": []}
        hit = {"project_id": "root", "title": "Root Mod"}
        installed: list[dict] = []

        def fake_install(version_dict, target_dir, **_kwargs):
            installed.append(version_dict)
            return Path(target_dir) / "x.jar"

        with tempfile.TemporaryDirectory() as temp, mock.patch.object(
            mod_install.modrinth,
            "fetch_mod_versions",
            return_value=[version],
        ), mock.patch.object(
            mod_install.modrinth,
            "required_dependencies",
            return_value=[{"project_id": "dep"}],
        ), mock.patch.object(
            mod_install,
            "install_version",
            side_effect=fake_install,
        ):
            report = mod_install.install_hits(
                [hit],
                kind="mod",
                game_version="1.21.8",
                loader="fabric",
                target_dir=Path(temp),
            )
        self.assertEqual(report.installed, ["Root Mod"])
        self.assertEqual(installed, [version, version])
        self.assertEqual(report.dependencies, ["dep"])
        self.assertEqual(report.count, 2)


class ParallelInstallHitsTests(unittest.TestCase):
    """批量安装：并行下载、共享前置去重、报告顺序稳定。"""

    def test_parallel_hits_dedupe_dependency_and_keep_order(self) -> None:
        versions = {
            "p1": {"project_id": "p1", "files": []},
            "p2": {"project_id": "p2", "files": []},
            "p3": {"project_id": "p3", "files": []},
            "dep": {"project_id": "dep", "files": []},
        }
        deps = {
            "p1": [{"project_id": "dep"}],
            "p2": [{"project_id": "dep"}],
            "p3": [],
        }
        hits = [
            {"project_id": "p1", "title": "First"},
            {"project_id": "p2", "title": "Second"},
            {"project_id": "p3", "title": "Third"},
        ]
        downloads: list[str] = []
        events: list[tuple[int, str]] = []

        def fake_versions(project_id, _loader, _game, **_kwargs):
            return [versions[project_id]]

        def fake_deps(version):
            return list(deps.get(str(version.get("project_id")), []))

        def fake_install(version_dict, target_dir, **_kwargs):
            project = str(version_dict.get("project_id"))
            downloads.append(project)
            return Path(target_dir) / f"{project}.jar"

        with tempfile.TemporaryDirectory() as temp, mock.patch.object(
            mod_install.modrinth,
            "fetch_mod_versions",
            side_effect=fake_versions,
        ), mock.patch.object(
            mod_install.modrinth,
            "required_dependencies",
            side_effect=fake_deps,
        ), mock.patch.object(
            mod_install,
            "install_version",
            side_effect=fake_install,
        ):
            report = mod_install.install_hits(
                hits,
                kind="mod",
                game_version="1.21.8",
                loader="fabric",
                target_dir=Path(temp),
                progress_cb=lambda percent, message: events.append(
                    (percent, message)
                ),
            )

        self.assertEqual(report.installed, ["First", "Second", "Third"])
        self.assertEqual(report.dependencies, ["dep"])
        self.assertEqual(report.errors, [])
        self.assertEqual(sorted(downloads), ["dep", "p1", "p2", "p3"])
        self.assertEqual(downloads.count("dep"), 1)
        percents = [percent for percent, _ in events]
        self.assertEqual(percents, sorted(percents))
        self.assertEqual(percents[-1], 100)

    def test_cancelled_install_reports_once(self) -> None:
        import threading

        cancel = threading.Event()
        cancel.set()
        with tempfile.TemporaryDirectory() as temp:
            report = mod_install.install_hits(
                [
                    {"project_id": "p1", "title": "First"},
                    {"project_id": "p2", "title": "Second"},
                ],
                kind="mod",
                game_version="1.21.8",
                loader="fabric",
                target_dir=Path(temp),
                cancel_event=cancel,
            )
        self.assertEqual(report.installed, [])
        self.assertEqual(report.errors, ["已取消"])


class CrashGuardTests(unittest.TestCase):
    def test_write_crash_log(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            try:
                raise ValueError("boom")
            except ValueError:
                exc_type, exc_value, exc_tb = sys.exc_info()
                path = crash_guard.write_crash_log(
                    exc_type, exc_value, exc_tb, Path(temp)
                )
            self.assertTrue(path.is_file())
            text = path.read_text(encoding="utf-8")
            self.assertIn("ValueError", text)
            self.assertIn("boom", text)

    def test_stall_watchdog_writes_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "stall.log"
            watchdog = crash_guard.StallWatchdog(log_path, threshold=3.0)
            watchdog._dump(15.0)
            self.assertTrue(log_path.is_file())
            self.assertIn("界面卡顿", log_path.read_text(encoding="utf-8"))
            watchdog.start()
            watchdog.beat()
            watchdog.stop()


if __name__ == "__main__":
    unittest.main()
