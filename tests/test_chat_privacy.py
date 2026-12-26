"""聊天隐私组件接入逻辑的单元测试（不联网）。"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import chat_privacy, mods  # noqa: E402
from darkitten.accounts import Account  # noqa: E402
from darkitten.config import Config  # noqa: E402
from darkitten.java import JavaInfo  # noqa: E402
from darkitten.launch import prepare_launch  # noqa: E402


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_fabric_jar(path: Path, mod_id: str, version: str = "1.0.0") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"id": mod_id, "version": version}).encode("utf-8")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fabric.mod.json", payload)


def _release(**overrides) -> chat_privacy.ChatAgentRelease:
    data = dict(
        version="1.0.0",
        agent_api=1,
        min_launcher_version="1.29.0",
        min_minecraft="1.19.1",
        download_url="https://example.com/darkitten-chat-agent-1.0.0.jar",
        sha256=_sha(b"agent"),
        size=5,
    )
    data.update(overrides)
    return chat_privacy.ChatAgentRelease(**data)


class ManifestTestCase(unittest.TestCase):
    def test_manifest_url_from_update_manifest(self):
        self.assertEqual(
            chat_privacy.manifest_url("https://example.com/update.json"),
            "https://example.com/chat_agent_release.json",
        )
        self.assertEqual(
            chat_privacy.manifest_url("https://example.com/site/"),
            "https://example.com/site/chat_agent_release.json",
        )

    def test_parse_release_reads_nested_minecraft(self):
        release = chat_privacy.parse_release(
            {
                "version": "v1.0.0",
                "agent_api": 1,
                "min_launcher_version": "1.29.0",
                "minecraft": {"min": "1.19.1"},
                "download_url": "agent.jar",
                "sha256": "AB" * 32,
                "size": 191470,
                "features": ["chat_privacy", "account_unlock"],
                "notes": ["说明一", "- 说明二"],
            },
            "https://example.com/chat_agent_release.json",
        )
        self.assertIsNotNone(release)
        self.assertEqual(release.version, "1.0.0")
        self.assertEqual(release.min_minecraft, "1.19.1")
        self.assertEqual(release.sha256, "ab" * 32)
        self.assertEqual(
            release.download_url, "https://example.com/agent.jar"
        )
        self.assertEqual(release.features, ["chat_privacy", "account_unlock"])
        self.assertEqual(release.notes, ["说明一", "说明二"])

    def test_release_problem_blocks_incompatible_api(self):
        self.assertIn("Agent API", chat_privacy.release_problem(_release(agent_api=2)))
        self.assertEqual(chat_privacy.release_problem(_release()), "")
        self.assertIn(
            "缺少 SHA-256",
            chat_privacy.release_problem(_release(sha256="")),
        )
        self.assertIn(
            "需要启动器",
            chat_privacy.release_problem(
                _release(min_launcher_version="99.0.0")
            ),
        )


class MinecraftGateTestCase(unittest.TestCase):
    def test_version_floor(self):
        self.assertFalse(chat_privacy.supports_minecraft("1.19"))
        self.assertFalse(chat_privacy.supports_minecraft("1.18.2"))
        self.assertTrue(chat_privacy.supports_minecraft("1.19.1"))
        self.assertTrue(chat_privacy.supports_minecraft("1.19.2"))
        self.assertTrue(chat_privacy.supports_minecraft("1.21.11"))
        # 快照无法按数字比较，交给组件自身的结构匹配处理。
        self.assertTrue(chat_privacy.supports_minecraft("25w31a"))


class CacheTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _put_agent(self, data: bytes = b"agent", version: str = "1.0.0") -> Path:
        path = self.root / f"darkitten-chat-agent-{version}.jar"
        path.write_bytes(data)
        state = {
            "version": version,
            "agent_api": 1,
            "min_minecraft": "1.19.1",
            "features": ["chat_privacy", "account_unlock"],
            "sha256": _sha(data),
            "size": len(data),
            "filename": path.name,
        }
        (self.root / chat_privacy.STATE_FILE).write_text(
            json.dumps(state), encoding="utf-8"
        )
        return path

    def test_cached_agent_accepts_valid_file(self):
        self._put_agent()
        agent = chat_privacy.cached_agent(self.root)
        self.assertIsNotNone(agent)
        self.assertEqual(agent.version, "1.0.0")
        self.assertEqual(
            agent.features, ["chat_privacy", "account_unlock"]
        )

    def test_legacy_manifest_without_features_supports_chat_only(self):
        self.assertTrue(
            chat_privacy.feature_supported([], chat_privacy.FEATURE_CHAT_PRIVACY)
        )
        self.assertFalse(
            chat_privacy.feature_supported(
                [], chat_privacy.FEATURE_ACCOUNT_UNLOCK
            )
        )

    def test_cached_agent_rejects_corrupt_file(self):
        path = self._put_agent()
        path.write_bytes(b"broken")
        self.assertIsNone(chat_privacy.cached_agent(self.root))

    def test_state_cannot_point_outside_cache(self):
        outside = self.root.parent / "outside-agent.jar"
        outside.write_bytes(b"agent")
        state = {
            "version": "1.0.0",
            "agent_api": 1,
            "sha256": _sha(b"agent"),
            "filename": "../outside-agent.jar",
        }
        (self.root / chat_privacy.STATE_FILE).write_text(
            json.dumps(state), encoding="utf-8"
        )
        try:
            self.assertIsNone(chat_privacy.cached_agent(self.root))
        finally:
            outside.unlink(missing_ok=True)

    def test_download_writes_state_and_verifies_hash(self):
        data = b"agent-payload"
        release = _release(sha256=_sha(data), size=len(data))

        def fake_download(url, dest, **kwargs):
            dest.write_bytes(data)
            verify = kwargs.get("verify")
            if verify is not None:
                self.assertTrue(verify(dest))
            return len(data)

        with mock.patch.object(
            chat_privacy, "download_with_mirrors", side_effect=fake_download
        ):
            path = chat_privacy.download_agent(
                release, self.root, threads=2
            )
        self.assertTrue(path.is_file())
        agent = chat_privacy.cached_agent(self.root)
        self.assertIsNotNone(agent)
        self.assertEqual(agent.sha256, release.sha256)

    def test_download_rejects_wrong_hash(self):
        release = _release(sha256="0" * 64, size=4)

        def fake_download(url, dest, **kwargs):
            dest.write_bytes(b"nope")
            return 4

        with mock.patch.object(
            chat_privacy, "download_with_mirrors", side_effect=fake_download
        ):
            with self.assertRaises(chat_privacy.ChatAgentError):
                chat_privacy.download_agent(release, self.root)
        self.assertIsNone(chat_privacy.cached_agent(self.root))


class ModDetectTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.mods_dir = Path(self._temp.name) / "mods"
        self.mods_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def test_detects_no_chat_reports(self):
        _write_fabric_jar(self.mods_dir / "NoChatReports-FABRIC.jar", "nochatreports")
        self.assertTrue(mods.has_mod_id(self.mods_dir, chat_privacy.NCR_MOD_ID))
        self.assertTrue(chat_privacy.ncr_installed(self.mods_dir))

    def test_ignores_other_and_disabled_mods(self):
        _write_fabric_jar(self.mods_dir / "appleskin.jar", "appleskin")
        _write_fabric_jar(
            self.mods_dir / "NoChatReports.jar.disabled", "nochatreports"
        )
        self.assertFalse(mods.has_mod_id(self.mods_dir, chat_privacy.NCR_MOD_ID))
        self.assertFalse(chat_privacy.ncr_installed(self.mods_dir))


class ResolveForLaunchTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.agent = self.root / "agent.jar"
        self.agent.write_bytes(b"agent")

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _cached(self, features=None) -> chat_privacy.CachedAgent:
        return chat_privacy.CachedAgent(
            version="1.1.0",
            path=self.agent,
            agent_api=1,
            features=features
            if features is not None
            else ["chat_privacy", "account_unlock"],
        )

    def test_injects_supported_version(self):
        with mock.patch.object(
            chat_privacy, "cached_agent_ready", return_value=self._cached()
        ), mock.patch.object(chat_privacy, "ncr_installed", return_value=False):
            decision = chat_privacy.resolve_for_launch("1.19.2", self.root)
        self.assertEqual(decision.path, self.agent)
        self.assertEqual(decision.args, "chat_privacy")
        self.assertEqual(decision.warning, "")

    def test_account_unlock_alone_injects_only_unlock(self):
        with mock.patch.object(
            chat_privacy, "cached_agent_ready", return_value=self._cached()
        ), mock.patch.object(chat_privacy, "ncr_installed", return_value=False):
            decision = chat_privacy.resolve_for_launch(
                "1.21.11", self.root, chat_privacy=False, account_unlock=True
            )
        self.assertEqual(decision.path, self.agent)
        self.assertEqual(decision.args, "account_unlock")
        self.assertEqual(decision.warning, "")

    def test_both_features_are_passed_to_agent(self):
        with mock.patch.object(
            chat_privacy, "cached_agent_ready", return_value=self._cached()
        ), mock.patch.object(chat_privacy, "ncr_installed", return_value=False):
            decision = chat_privacy.resolve_for_launch(
                "1.21.11", self.root, chat_privacy=True, account_unlock=True
            )
        self.assertEqual(decision.args, "chat_privacy,account_unlock")

    def test_account_unlock_requires_agent_feature(self):
        old = self._cached(features=[])
        with mock.patch.object(
            chat_privacy, "cached_agent_ready", return_value=old
        ), mock.patch.object(chat_privacy, "ncr_installed", return_value=False):
            decision = chat_privacy.resolve_for_launch(
                "1.21.11", self.root, chat_privacy=False, account_unlock=True
            )
        self.assertIsNone(decision.path)
        self.assertIn("不支持账号限制解锁", decision.warning)

    def test_account_unlock_still_works_with_ncr(self):
        with mock.patch.object(
            chat_privacy, "cached_agent_ready", return_value=self._cached()
        ), mock.patch.object(chat_privacy, "ncr_installed", return_value=True):
            decision = chat_privacy.resolve_for_launch(
                "1.21.11", self.root, chat_privacy=True, account_unlock=True
            )
        self.assertEqual(decision.path, self.agent)
        self.assertEqual(decision.args, "account_unlock")
        self.assertIn("No Chat Reports", decision.warning)

    def test_skips_old_version(self):
        with mock.patch.object(
            chat_privacy, "cached_agent_ready", return_value=self._cached()
        ), mock.patch.object(chat_privacy, "ncr_installed", return_value=False):
            decision = chat_privacy.resolve_for_launch("1.18.2", self.root)
        self.assertIsNone(decision.path)
        self.assertIn("1.19.1", decision.warning)

    def test_skips_when_ncr_installed(self):
        with mock.patch.object(
            chat_privacy, "cached_agent_ready", return_value=self._cached()
        ), mock.patch.object(chat_privacy, "ncr_installed", return_value=True):
            decision = chat_privacy.resolve_for_launch("1.21.11", self.root)
        self.assertIsNone(decision.path)
        self.assertIn("No Chat Reports", decision.warning)

    def test_warns_when_missing(self):
        with mock.patch.object(
            chat_privacy, "cached_agent_ready", return_value=None
        ), mock.patch.object(chat_privacy, "cached_agent", return_value=None):
            decision = chat_privacy.resolve_for_launch("1.21.11", self.root)
        self.assertIsNone(decision.path)
        self.assertIn("未下载", decision.warning)


class LaunchInjectionTestCase(unittest.TestCase):
    def _resolved(self):
        return SimpleNamespace(
            id="1.21.4",
            game_version="1.21.4",
            jar_id="1.21.4",
            main_class="net.minecraft.client.main.Main",
            java_major=17,
            type="release",
            asset_index_id="17",
            arguments={
                "jvm": [],
                "game": [
                    "--username",
                    "${auth_player_name}",
                    "--uuid",
                    "${auth_uuid}",
                ],
            },
            default_user_jvm=[],
            minecraft_arguments="",
            logging=None,
            chain=["1.21.4"],
            raw={},
        )

    def _prepare(self, cfg, agent_path: Path, args: str = "chat_privacy"):
        java = JavaInfo(path="java.exe", version="17", major=17)
        runtime = SimpleNamespace(
            jvm_args=["-javaagent:skin.jar", "-Dauthlibinjector.side=client"],
            note="",
        )
        decision = chat_privacy.LaunchDecision(
            path=agent_path, version="1.1.0", args=args
        )
        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "darkitten.launch.resolve_version", return_value=self._resolved()
        ), mock.patch(
            "darkitten.launch._check_files", return_value=[]
        ), mock.patch(
            "darkitten.launch.active_library_artifacts", return_value=[]
        ), mock.patch(
            "darkitten.launch.game_guard.clamp_memory", return_value=(2048, "")
        ), mock.patch(
            "darkitten.offline_skin.prepare_offline_runtime", return_value=runtime
        ), mock.patch(
            "darkitten.chat_privacy.resolve_for_launch", return_value=decision
        ):
            return prepare_launch(
                Path(tmp),
                "1.21.4",
                cfg,
                java_info=java,
                account=Account.offline("Alex"),
            )

    def test_chat_agent_does_not_overwrite_skin_agent(self):
        cfg = Config(player_name="Alex", chat_privacy_enabled=True)
        agent = Path("C:/cache/chat_agent/agent.jar")
        plan = self._prepare(cfg, agent)
        self.assertIn("-javaagent:skin.jar", plan.command)
        self.assertIn(f"-javaagent:{agent}=chat_privacy", plan.command)
        self.assertLess(
            plan.command.index(f"-javaagent:{agent}=chat_privacy"),
            plan.command.index("net.minecraft.client.main.Main"),
        )

    def test_account_unlock_passes_both_features(self):
        cfg = Config(
            player_name="Alex",
            chat_privacy_enabled=True,
            account_unlock_enabled=True,
        )
        agent = Path("C:/cache/chat_agent/agent.jar")
        plan = self._prepare(cfg, agent, args="chat_privacy,account_unlock")
        self.assertIn(
            f"-javaagent:{agent}=chat_privacy,account_unlock", plan.command
        )

    def test_disabled_does_not_inject_chat_agent(self):
        cfg = Config(player_name="Alex", chat_privacy_enabled=False)
        plan = self._prepare(cfg, Path("C:/cache/chat_agent/agent.jar"))
        self.assertFalse(
            any(
                str(arg).startswith("-javaagent:") and "chat_agent" in str(arg)
                for arg in plan.command
            )
        )


class ConfigCoercionTestCase(unittest.TestCase):
    def test_chat_privacy_flag_is_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {"chat_privacy_enabled": 1, "account_unlock_enabled": 1}
                ),
                encoding="utf-8",
            )
            with mock.patch("darkitten.config.CONFIG_PATH", path):
                cfg = Config.load()
        self.assertIs(cfg.chat_privacy_enabled, True)
        self.assertIs(cfg.account_unlock_enabled, True)


if __name__ == "__main__":
    unittest.main()
