"""中文搜索展开：别名表、结果合并与两个搜索后端的接入。"""

from __future__ import annotations

import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import curseforge, modrinth, search_zh  # noqa: E402


class ExpandQueryTests(unittest.TestCase):
    def test_non_chinese_passes_through(self) -> None:
        self.assertEqual(search_zh.expand_query("sodium"), ["sodium"])
        self.assertEqual(search_zh.expand_query("  Create  "), ["Create"])

    def test_empty_query(self) -> None:
        self.assertEqual(search_zh.expand_query(""), [])
        self.assertEqual(search_zh.expand_query("   "), [])

    def test_simple_alias(self) -> None:
        self.assertEqual(search_zh.expand_query("钠", kind="mod"), ["Sodium"])
        self.assertEqual(search_zh.expand_query("机械动力", kind="mod"), ["Create"])

    def test_longer_alias_wins(self) -> None:
        # 「钠扩展」不能被「钠」抢先匹配。
        self.assertEqual(
            search_zh.expand_query("钠扩展", kind="mod"), ["Sodium Extra"]
        )

    def test_traditional_chinese_is_normalized(self) -> None:
        self.assertEqual(
            search_zh.expand_query("機械動力", kind="mod"), ["Create"]
        )

    def test_alias_inside_sentence(self) -> None:
        terms = search_zh.expand_query("有没有钠优化", kind="mod")
        self.assertEqual(terms[0], "Sodium")

    def test_multiple_terms_are_capped(self) -> None:
        terms = search_zh.expand_query("优化", kind="mod")
        self.assertEqual(terms, ["Sodium", "Lithium", "FerriteCore"])
        self.assertEqual(
            search_zh.expand_query("优化", kind="mod", max_terms=2),
            ["Sodium", "Lithium"],
        )

    def test_kind_filters_aliases(self) -> None:
        self.assertEqual(
            search_zh.expand_query("领地", kind="mod"),
            ["Open Parties and Claims", "FTB Chunks"],
        )
        self.assertEqual(
            search_zh.expand_query("领地", kind="plugin"),
            ["GriefPrevention", "Residence"],
        )
        # 手写表没有「经济」的 Mod 候选，词库按译名模糊匹配到经济类 Mod，
        # 比拿中文原文去搜更容易命中。
        terms = search_zh.expand_query("经济", kind="mod")
        self.assertEqual(terms[0], "SimpleEconomy")
        self.assertTrue(all(not search_zh.has_cjk(term) for term in terms))

    def test_unknown_chinese_falls_back_to_original(self) -> None:
        self.assertEqual(
            search_zh.expand_query("完全没见过的东西", kind="mod"),
            ["完全没见过的东西"],
        )

    def test_table_entries_are_well_formed(self) -> None:
        allowed = {"mod", "plugin", "modpack", "resourcepack", "shader"}
        for aliases, terms, kinds in search_zh._ENTRIES:
            self.assertTrue(aliases)
            self.assertTrue(terms)
            self.assertTrue(kinds)
            self.assertTrue(set(kinds) <= allowed, kinds)
            for alias in aliases:
                self.assertTrue(alias.strip(), aliases)
            for term in terms:
                self.assertTrue(term.strip(), terms)


class WikiTableTests(unittest.TestCase):
    """内置译名词库（整理自 MC 百科的社区译名）。"""

    def test_common_translation_found(self) -> None:
        self.assertEqual(
            search_zh.expand_query("诡厄巫法", kind="mod"), ["Goety"]
        )
        self.assertEqual(
            search_zh.expand_query("拔刀剑", kind="mod")[0], "SlashBlade"
        )
        self.assertEqual(
            search_zh.expand_query("深渊国度", kind="mod")[0], "AbyssalCraft"
        )

    def test_full_name_beats_prefix_alias(self) -> None:
        # 「机械动力」在手写表里会先命中，但用户输入的是完整项目名，
        # 词库的精确结果必须排在前面。
        self.assertEqual(
            search_zh.expand_query("机械动力：汽鸣铁道", kind="mod"),
            ["Create: Steam 'n' Rails", "Create"],
        )

    def test_traditional_full_name(self) -> None:
        self.assertEqual(
            search_zh.expand_query("機械動力：汽鳴鐵道", kind="mod")[0],
            "Create: Steam 'n' Rails",
        )
        self.assertEqual(
            search_zh.expand_query("詭厄巫法", kind="mod"), ["Goety"]
        )

    def test_slash_aliases_split(self) -> None:
        self.assertEqual(
            search_zh.expand_query("水产业2", kind="mod"), ["Aquaculture 2"]
        )
        self.assertEqual(
            search_zh.expand_query("龙之研究", kind="mod")[0],
            "Draconic Evolution",
        )

    def test_word_inside_sentence_uses_table(self) -> None:
        self.assertEqual(
            search_zh.expand_query("虚无世界的模组", kind="mod"), ["Nevermine"]
        )

    def test_other_kinds_do_not_use_table(self) -> None:
        self.assertEqual(
            search_zh.expand_query("诡厄巫法", kind="shader"), ["诡厄巫法"]
        )

    def test_table_file_is_shipped(self) -> None:
        rows = search_zh._zh_table()
        # 词库随 darkitten 包一起发布，缺文件时这里会退化到 0 条。
        self.assertGreater(len(rows), 10000)
        self.assertIn(("机械动力", "Create"), rows)
        for zh, en in rows:
            self.assertTrue(zh, rows[:5])
            self.assertTrue(en, (zh, en))
            self.assertNotIn("\t", zh)


class MergePagesTests(unittest.TestCase):
    def _hit(self, project_id: str) -> dict:
        return {"project_id": project_id, "name": f"项目{project_id}"}

    def test_round_robin_and_dedupe(self) -> None:
        pages = [
            {"hits": [self._hit("1"), self._hit("2")], "total_hits": 10},
            {"hits": [self._hit("3"), self._hit("1")], "total_hits": 5},
        ]
        merged = search_zh.merge_pages(pages, 0, 20)
        self.assertEqual(
            [hit["project_id"] for hit in merged["hits"]], ["1", "3", "2"]
        )
        # total 取各页之和与实际取回条数的较小值。
        self.assertEqual(merged["total_hits"], 4)

    def test_slicing(self) -> None:
        pages = [
            {"hits": [self._hit("1"), self._hit("2")], "total_hits": 2},
            {"hits": [self._hit("3")], "total_hits": 1},
        ]
        merged = search_zh.merge_pages(pages, 1, 1)
        self.assertEqual([hit["project_id"] for hit in merged["hits"]], ["3"])
        self.assertEqual(merged["offset"], 1)
        self.assertEqual(merged["limit"], 1)

    def test_missing_total_uses_hit_count(self) -> None:
        pages = [{"hits": [self._hit("1")]}]
        merged = search_zh.merge_pages(pages, 0, 20)
        self.assertEqual(merged["total_hits"], 1)

    def test_bad_pages_are_ignored(self) -> None:
        merged = search_zh.merge_pages(
            [{"hits": None}, {}, {"hits": [self._hit("1")], "total_hits": 1}],
            0,
            20,
        )
        self.assertEqual(len(merged["hits"]), 1)


class ModrinthAliasTests(unittest.TestCase):
    def setUp(self) -> None:
        modrinth.clear_cache()

    def _patch(self, calls: list[dict], payload) -> mock._patch:
        def fake(url: str):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            params = {key: value[0] for key, value in query.items()}
            calls.append(params)
            return payload(params)

        return mock.patch.object(modrinth, "_get_json", side_effect=fake)

    def test_single_alias_is_translated(self) -> None:
        calls: list[dict] = []

        def payload(params):
            return {
                "hits": [{"project_id": "AANobbMI", "name": "Sodium"}],
                "total_hits": 1,
                "offset": int(params["offset"]),
                "limit": int(params["limit"]),
            }

        with self._patch(calls, payload):
            data = modrinth.search_mods(
                "钠", loader="fabric", game_version="1.21.1", limit=20
            )
        self.assertEqual(calls[0]["query"], "Sodium")
        self.assertEqual(calls[0]["limit"], "20")
        self.assertIn("versions:1.21.1", calls[0]["facets"])
        self.assertEqual(data["hits"][0]["name"], "Sodium")

    def test_multiple_aliases_fetch_and_merge(self) -> None:
        calls: list[dict] = []

        def payload(params):
            term = params["query"]
            return {
                "hits": [{"project_id": term, "name": term}],
                "total_hits": 1,
                "offset": 0,
                "limit": int(params["limit"]),
            }

        with self._patch(calls, payload):
            data = modrinth.search_mods("优化", limit=20)
        self.assertEqual(
            [call["query"] for call in calls],
            ["Sodium", "Lithium", "FerriteCore"],
        )
        for call in calls:
            self.assertEqual(call["limit"], str(search_zh.MERGE_FETCH_LIMIT))
            self.assertEqual(call["offset"], "0")
        self.assertEqual(len(data["hits"]), 3)
        self.assertEqual(data["total_hits"], 3)

    def test_translated_empty_result_falls_back(self) -> None:
        calls: list[dict] = []

        def payload(params):
            if params["query"] == "Sodium":
                return {"hits": [], "total_hits": 0, "offset": 0, "limit": 20}
            return {
                "hits": [{"project_id": "zh", "name": "钠"}],
                "total_hits": 1,
                "offset": 0,
                "limit": 20,
            }

        with self._patch(calls, payload):
            data = modrinth.search_mods("钠", limit=20)
        self.assertEqual([call["query"] for call in calls], ["Sodium", "钠"])
        self.assertEqual(data["hits"][0]["name"], "钠")

    def test_unknown_chinese_keeps_original_query(self) -> None:
        calls: list[dict] = []
        with self._patch(
            calls,
            lambda params: {"hits": [], "total_hits": 0, "offset": 0, "limit": 20},
        ):
            modrinth.search_mods("生僻中文词", limit=20)
        self.assertEqual(calls[0]["query"], "生僻中文词")

    def test_project_type_uses_matching_aliases(self) -> None:
        calls: list[dict] = []

        def payload(params):
            term = params["query"]
            return {
                "hits": [{"project_id": term, "name": term}],
                "total_hits": 1,
                "offset": 0,
                "limit": 50,
            }

        with self._patch(calls, payload):
            modrinth.search_mods("光影", project_type="shader", limit=20)
        self.assertEqual(
            [call["query"] for call in calls],
            ["Complementary Reimagined", "BSL Shaders", "Iris Shaders"],
        )
        self.assertIn("project_type:shader", calls[0]["facets"])

    def test_server_plugin_alias(self) -> None:
        calls: list[dict] = []

        def payload(params):
            term = params["query"]
            return {
                "hits": [{"project_id": term, "name": term}],
                "total_hits": 1,
                "offset": 0,
                "limit": 50,
            }

        with self._patch(calls, payload):
            data = modrinth.search_server_addons(
                "领地", server_type="paper", game_version="1.21.1"
            )
        self.assertEqual(
            [call["query"] for call in calls], ["GriefPrevention", "Residence"]
        )
        self.assertIn("project_type:plugin", calls[0]["facets"])
        self.assertEqual(len(data["hits"]), 2)

    def test_server_mod_alias(self) -> None:
        calls: list[dict] = []

        def payload(params):
            term = params["query"]
            return {
                "hits": [{"project_id": term, "name": term}],
                "total_hits": 1,
                "offset": 0,
                "limit": 50,
            }

        with self._patch(calls, payload):
            data = modrinth.search_server_addons("领地", server_type="fabric")
        self.assertEqual(
            [call["query"] for call in calls],
            ["Open Parties and Claims", "FTB Chunks"],
        )
        self.assertIn("project_type:mod", calls[0]["facets"])
        self.assertIn("server_side:required", calls[0]["facets"])
        self.assertEqual(len(data["hits"]), 2)


class CurseForgeAliasTests(unittest.TestCase):
    def setUp(self) -> None:
        curseforge.clear_cache()

    def _patch(self, calls: list[dict], payload) -> mock._patch:
        def fake(params, page, size):
            snapshot = dict(params)
            snapshot["_page"] = page
            snapshot["_size"] = size
            calls.append(snapshot)
            return payload(params, page, size)

        return mock.patch.object(curseforge, "_search_pages", side_effect=fake)

    def test_single_alias_is_translated(self) -> None:
        calls: list[dict] = []

        def payload(params, page, size):
            return ([{"project_id": "1", "name": "Sodium"}], 1)

        with self._patch(calls, payload):
            data = curseforge.search_mods(
                "钠", loader="fabric", game_version="1.21.1", limit=20
            )
        self.assertEqual(calls[0]["searchFilter"], "Sodium")
        self.assertEqual(calls[0]["modLoaderType"], 4)
        self.assertEqual(calls[0]["gameVersion"], "1.21.1")
        self.assertEqual(calls[0]["_page"], 0)
        self.assertEqual(calls[0]["_size"], 20)
        self.assertEqual(data["hits"][0]["name"], "Sodium")

    def test_multiple_aliases_fetch_and_merge(self) -> None:
        calls: list[dict] = []

        def payload(params, page, size):
            term = params["searchFilter"]
            return ([{"project_id": term, "name": term}], 1)

        with self._patch(calls, payload):
            data = curseforge.search_mods("优化", limit=20)
        self.assertEqual(
            [call["searchFilter"] for call in calls],
            ["Sodium", "Lithium", "FerriteCore"],
        )
        for call in calls:
            self.assertEqual(call["_page"], 0)
            # 默认每页 20 条时每个候选只取一段，避免镜像多段慢请求。
            self.assertEqual(call["_size"], curseforge._SEGMENT_HITS)
        self.assertEqual(len(data["hits"]), 3)
        self.assertEqual(data["total_hits"], 3)

    def test_empty_query_keeps_downloads_sort(self) -> None:
        calls: list[dict] = []

        def payload(params, page, size):
            return ([{"project_id": "1", "name": "热门"}], 100)

        with self._patch(calls, payload):
            curseforge.search_mods("", limit=20)
        self.assertEqual(calls[0]["sortField"], 2)
        self.assertEqual(calls[0]["sortOrder"], "desc")
        self.assertNotIn("searchFilter", calls[0])

    def test_translated_empty_result_falls_back(self) -> None:
        calls: list[dict] = []

        def payload(params, page, size):
            term = params["searchFilter"]
            if term == "Sodium":
                return ([], 0)
            return ([{"project_id": "zh", "name": "钠"}], 1)

        with self._patch(calls, payload):
            data = curseforge.search_mods("钠", limit=20)
        self.assertEqual(
            [call["searchFilter"] for call in calls], ["Sodium", "钠"]
        )
        self.assertEqual(data["hits"][0]["name"], "钠")

    def test_plugin_search_uses_plugin_class_and_aliases(self) -> None:
        calls: list[dict] = []

        def payload(params, page, size):
            term = params["searchFilter"]
            return ([{"project_id": term, "name": term}], 1)

        with self._patch(calls, payload):
            data = curseforge.search_server_addons(
                "经济", server_type="paper", limit=20
            )
        self.assertEqual(
            [call["searchFilter"] for call in calls],
            ["EssentialsX", "Vault", "CMI"],
        )
        self.assertEqual(calls[0]["classId"], curseforge.CLASS_IDS["plugin"])
        self.assertEqual(len(data["hits"]), 3)


if __name__ == "__main__":
    unittest.main()
