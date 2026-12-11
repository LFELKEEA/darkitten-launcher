"""多账号数据层与离线启动名称的回归测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.accounts import (  # noqa: E402
    Account,
    account_key,
    ensure_accounts,
    load_accounts,
    offline_uuid,
    primary_account,
    remove_account,
    set_primary_account,
    upsert_account,
)
from darkitten.config import Config  # noqa: E402
from darkitten.java import JavaInfo  # noqa: E402
from darkitten.launch import prepare_launch  # noqa: E402
from darkitten.versions import ResolvedVersion  # noqa: E402


def legacy_config(**overrides) -> Config:
    cfg = Config()
    cfg.accounts = []
    cfg.primary_account = ""
    cfg.player_name = "Steve"
    cfg.account = {}
    cfg.skin_path = ""
    cfg.skin_variant = "classic"
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


class MigrationTests(unittest.TestCase):
    def test_legacy_offline_player_becomes_primary(self):
        with tempfile.TemporaryDirectory() as tmp:
            skin = Path(tmp, "alex.png")
            skin.write_bytes(b"png")
            cfg = legacy_config(player_name="Alex", skin_path=str(skin))
            accounts = ensure_accounts(cfg)
            self.assertEqual([item.name for item in accounts], ["Alex"])
            self.assertEqual(cfg.primary_account, "offline:alex")
            self.assertEqual(cfg.player_name, "Alex")
            self.assertEqual(cfg.skin_path, str(skin))
            self.assertEqual(accounts[0].skin_path, str(skin))
            self.assertEqual(cfg.accounts[0]["skin_path"], str(skin))

    def test_legacy_online_account_is_preferred(self):
        cfg = legacy_config(
            player_name="Steve",
            account={
                "kind": "msa",
                "name": "Notch",
                "uuid": "069a79f4-44e9-4726-a5be-fca90e38aaf5",
            },
        )
        accounts = ensure_accounts(cfg)
        keys = [account_key(item) for item in accounts]
        self.assertIn("msa:069a79f4-44e9-4726-a5be-fca90e38aaf5", keys)
        self.assertTrue(cfg.primary_account.startswith("msa:"))
        self.assertEqual(primary_account(cfg).name, "Notch")

    def test_reload_keeps_accounts_and_primary(self):
        cfg = legacy_config()
        ensure_accounts(cfg)
        alex = Account.offline("Alex")
        upsert_account(cfg, alex)
        set_primary_account(cfg, alex)
        snapshot = list(cfg.accounts)

        cfg.accounts = snapshot
        ensure_accounts(cfg)
        names = [item.name for item in load_accounts(cfg)]
        self.assertEqual(sorted(names), ["Alex", "Steve"])
        self.assertEqual(cfg.primary_account, "offline:alex")


class AccountOperationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = legacy_config()
        ensure_accounts(self.cfg)

    def test_upsert_other_account_keeps_primary(self):
        self.assertEqual(self.cfg.primary_account, "offline:steve")
        upsert_account(self.cfg, Account.offline("Alex"))
        self.assertEqual(self.cfg.primary_account, "offline:steve")
        self.assertEqual(primary_account(self.cfg).name, "Steve")

    def test_switch_primary_updates_mirror_fields(self):
        alex = Account.offline("Alex")
        alex.skin_path = "C:/skins/alex.png"
        alex.skin_variant = "slim"
        upsert_account(self.cfg, alex)
        set_primary_account(self.cfg, alex)

        self.assertEqual(self.cfg.primary_account, "offline:alex")
        self.assertEqual(self.cfg.player_name, "Alex")
        self.assertEqual(self.cfg.skin_path, "C:/skins/alex.png")
        self.assertEqual(self.cfg.skin_variant, "slim")

    def test_upsert_keeps_existing_skin_binding(self):
        alex = Account.offline("Alex")
        alex.skin_path = "C:/skins/alex.png"
        alex.skin_variant = "slim"
        upsert_account(self.cfg, alex)

        # 启动或刷新令牌只回传身份信息时，不能把已有皮肤丢掉。
        refreshed = Account.offline("Alex")
        upsert_account(self.cfg, refreshed)
        stored = next(
            item for item in load_accounts(self.cfg) if item.name == "Alex"
        )
        self.assertEqual(stored.skin_path, "C:/skins/alex.png")
        self.assertEqual(stored.skin_variant, "slim")

    def test_remove_primary_falls_back_to_remaining_account(self):
        alex = Account.offline("Alex")
        upsert_account(self.cfg, alex)
        set_primary_account(self.cfg, alex)
        fallback = remove_account(self.cfg, alex)

        self.assertEqual(fallback.name, "Steve")
        self.assertEqual(self.cfg.primary_account, "offline:steve")
        self.assertEqual(
            [item.name for item in load_accounts(self.cfg)], ["Steve"]
        )

    def test_offline_key_is_case_insensitive(self):
        self.assertEqual(
            account_key(Account.offline("Alex")),
            account_key(Account.offline("alex")),
        )

    def test_stale_primary_skin_falls_back_to_preview_copy(self):
        """旧版全局路径失效时，主账号要认领遗留的 local-skin.png。"""
        with tempfile.TemporaryDirectory() as tmp:
            preview = Path(tmp, "local-skin.png")
            preview.write_bytes(b"png")
            cfg = legacy_config(player_name="Steve")
            ensure_accounts(cfg)
            cfg.skin_path = str(Path(tmp, "deleted-temp.png"))
            cfg.accounts[0]["skin_path"] = str(Path(tmp, "deleted-temp.png"))
            with mock.patch(
                "darkitten.accounts._local_preview_skin_path",
                return_value=str(preview),
            ):
                ensure_accounts(cfg)

        self.assertEqual(cfg.primary_account, "offline:steve")
        self.assertEqual(cfg.skin_path, str(preview))
        self.assertEqual(cfg.accounts[0]["skin_path"], str(preview))
        self.assertEqual(primary_account(cfg).skin_path, str(preview))

    def test_primary_skin_persists_when_other_account_has_skin(self):
        """其他账户已有皮肤时，主账号也要保留自己的皮肤并写回账户列表。"""
        primary_uuid = "069a79f4-44e9-4726-a5be-fca90e38aaf5"
        with tempfile.TemporaryDirectory() as tmp:
            primary_skin = Path(tmp, "primary.png")
            primary_skin.write_bytes(b"png")
            other_skin = Path(tmp, "other.png")
            other_skin.write_bytes(b"png")
            cfg = legacy_config(
                player_name="Steve",
                account={
                    "kind": "msa",
                    "name": "LFELKEEA",
                    "uuid": primary_uuid,
                },
                primary_account=f"msa:{primary_uuid}",
                skin_path=str(primary_skin),
            )
            cfg.accounts = [
                {
                    "kind": "msa",
                    "name": "LFELKEEA",
                    "uuid": primary_uuid,
                    "skin_path": "",
                    "skin_variant": "classic",
                },
                {
                    "kind": "offline",
                    "name": "Alex",
                    "uuid": offline_uuid("Alex"),
                    "skin_path": str(other_skin),
                    "skin_variant": "classic",
                },
            ]
            ensure_accounts(cfg)

        self.assertEqual(cfg.primary_account, f"msa:{primary_uuid}")
        self.assertEqual(cfg.skin_path, str(primary_skin))
        primary_entry = next(
            item
            for item in cfg.accounts
            if item.get("uuid") == primary_uuid
        )
        self.assertEqual(primary_entry["skin_path"], str(primary_skin))
        self.assertEqual(primary_account(cfg).skin_path, str(primary_skin))

    def test_account_face_uses_own_copy_when_binding_is_missing(self):
        from darkitten import skins

        account = Account.offline("Alex")
        account.skin_path = "C:/definitely-missing/alex.png"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            skins, "SKIN_DIR", Path(tmp)
        ):
            copy = skins.account_skin_copy_path(account)
            copy.write_bytes(b"png")
            self.assertEqual(skins.account_skin_file(account), copy)


class OfflineLaunchNameTests(unittest.TestCase):
    """选择其他离线账户时，启动参数里的用户名必须是该账户自己。"""

    @staticmethod
    def resolved() -> ResolvedVersion:
        item = object.__new__(ResolvedVersion)
        item.id = "1.21.4"
        item.jar_id = "1.21.4"
        item.main_class = "net.minecraft.client.main.Main"
        item.java_major = 17
        item.type = "release"
        item.asset_index_id = "17"
        item.arguments = {
            "jvm": [],
            "game": [
                "--username",
                "${auth_player_name}",
                "--uuid",
                "${auth_uuid}",
            ],
        }
        item.default_user_jvm = []
        item.minecraft_arguments = ""
        item.logging = None
        item.chain = ["1.21.4"]
        item.raw = {}
        return item

    def test_selected_offline_account_uses_its_own_name(self):
        cfg = legacy_config(player_name="Steve")
        ensure_accounts(cfg)
        alex = Account.offline("Alex")
        java = JavaInfo(path="java.exe", version="17", major=17)
        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "darkitten.launch.resolve_version", return_value=self.resolved()
        ), mock.patch(
            "darkitten.launch._check_files", return_value=[]
        ), mock.patch(
            "darkitten.launch.active_library_artifacts", return_value=[]
        ), mock.patch(
            "darkitten.launch.game_guard.clamp_memory", return_value=(2048, "")
        ), mock.patch(
            "darkitten.offline_skin.prepare_offline_runtime", return_value=None
        ):
            plan = prepare_launch(
                Path(tmp), "1.21.4", cfg, java_info=java, account=alex
            )

        command = plan.command
        self.assertEqual(command[command.index("--username") + 1], "Alex")
        self.assertEqual(
            command[command.index("--uuid") + 1], offline_uuid("Alex")
        )
        self.assertNotIn("Steve", command)


if __name__ == "__main__":
    unittest.main()
