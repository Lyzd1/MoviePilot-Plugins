"""
多源歌词匹配层与 MP 原生别名表适配层的验收测试。

覆盖：

1-4. 匹配层（带别名命中 / 无别名淘汰 / 同名不同歌手 / 括号拆分）；
5.   ``MpAliasStore`` 只读匹配：全表分组、别名解析、歧义 fail-open；
6.   手工增删改：UUID 校验、规范名/别名键冲突、事务写入；
7.   自动采集已停用：``should_check`` / ``collect_from_mb`` / ``refresh_from_mb``；
8.   宿主不可用时降级为无别名。

测试不依赖 MoviePilot 运行时：宿主 oper 用内存假实现替代，统一用
``unittest``，可直接 ``python3 -m unittest discover -s tests -q``。
"""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

# ---------------------------------------------------------------------------
# 让 ``musiclyricsmulti.*`` 子模块可在脱离宿主时导入
# ---------------------------------------------------------------------------
_PLUGIN_DIR = Path(__file__).resolve().parents[1]
_PACKAGE = "musiclyricsmulti"
if _PACKAGE not in sys.modules:
    _pkg = types.ModuleType(_PACKAGE)
    _pkg.__path__ = [str(_PLUGIN_DIR)]  # type: ignore[attr-defined]
    _pkg.__package__ = _PACKAGE
    sys.modules[_PACKAGE] = _pkg

from musiclyricsmulti.match import normalize_artist, score_candidate  # noqa: E402
from musiclyricsmulti.models import Candidate, LyricsQuery  # noqa: E402
from musiclyricsmulti.mp_aliases import (  # noqa: E402
    MpAliasStore,
    _HostUnavailable,
    _fallback_alias_key,
)

_YUQI_ID = "e7385b1f-6356-45e0-ae5e-f690f19ec508"
_IU_ID = "b9545342-1e6d-4dae-84ac-013374ad8d7c"
_TEST_ID = "11111111-2222-3333-4444-555555555555"

_YUQI_ROWS = [
    (_YUQI_ID, "YUQI", "宋雨琦", None, None, None, None),
    (_YUQI_ID, "YUQI", "Yuqi", None, None, None, None),
    (_YUQI_ID, "YUQI", "우기", None, None, None, None),
    (_YUQI_ID, "YUQI", "YUQI", "en", "Artist name", True, "YUQI 显示名"),
]
_IU_ROWS = [
    (_IU_ID, "IU", "Lee Ji-eun", None, None, None, None),
    (_IU_ID, "IU", "아이유", None, None, None, None),
    (_IU_ID, "IU", "이지은", None, None, None, None),
    (_IU_ID, "IU", "IU", "ko", "Artist name", True, None),
]


def _make_row(
    artist_id: str,
    canonical: str,
    alias: str,
    locale: str | None = None,
    alias_type: str | None = None,
    primary: bool | None = None,
    display_name: str | None = None,
) -> dict:
    """构造一条与宿主 ORM 行同名的 dict。"""
    return {
        "musicbrainz_artist_id": artist_id,
        "canonical_name": canonical,
        "alias_name": alias,
        "alias_key": _fallback_alias_key(alias),
        "alias_locale": locale,
        "alias_type": alias_type,
        "alias_primary": primary,
        "display_name": display_name,
    }


class FakeBridge:
    """内存版宿主桥接：语义对齐 ``MusicArtistAliasOper`` 与 pg 写入。"""

    def __init__(self, rows: list[tuple] | None = None) -> None:
        self.rows = [_make_row(*row) for row in (rows if rows is not None else [])]
        self.write_count = 0

    def alias_key(self, value: object) -> str:
        return _fallback_alias_key(value)

    def all_rows(self) -> list[dict]:
        return list(self.rows)

    def find_by_alias_key(self, alias_key: str) -> list[dict]:
        return [row for row in self.rows if row["alias_key"] == alias_key]

    def find_by_artist_id(self, artist_id: str) -> list[dict]:
        return [row for row in self.rows if row["musicbrainz_artist_id"] == artist_id]

    def insert_alias(self, artist_id, canonical_name, alias_name, alias_key) -> None:
        self.write_count += 1
        for row in self.rows:
            if row["musicbrainz_artist_id"] == artist_id and row["alias_key"] == alias_key:
                row["alias_name"] = alias_name
                row["canonical_name"] = canonical_name
                return
        self.rows.append(_make_row(artist_id, canonical_name, alias_name))

    def update_alias(self, artist_id, old_key, new_alias, new_key) -> int:
        self.write_count += 1
        for row in self.rows:
            if row["musicbrainz_artist_id"] == artist_id and row["alias_key"] == old_key:
                row["alias_name"] = new_alias
                row["alias_key"] = new_key
                return 1
        return 0

    def delete_alias(self, artist_id, alias_key) -> int:
        self.write_count += 1
        before = len(self.rows)
        self.rows = [
            row
            for row in self.rows
            if not (
                row["musicbrainz_artist_id"] == artist_id
                and row["alias_key"] == alias_key
            )
        ]
        return before - len(self.rows)

    def delete_artist(self, artist_id) -> int:
        self.write_count += 1
        before = len(self.rows)
        self.rows = [row for row in self.rows if row["musicbrainz_artist_id"] != artist_id]
        return before - len(self.rows)


class UnavailableBridge(FakeBridge):
    """所有宿主访问都失败，用于验证 fail-open 降级。"""

    def all_rows(self):
        raise _HostUnavailable("no host")

    def find_by_alias_key(self, alias_key):
        raise _HostUnavailable("no host")

    def find_by_artist_id(self, artist_id):
        raise _HostUnavailable("no host")


def _store(rows: list[tuple] | None = None) -> tuple[MpAliasStore, FakeBridge]:
    bridge = FakeBridge(rows if rows is not None else [*_YUQI_ROWS, *_IU_ROWS])
    return MpAliasStore(bridge=bridge), bridge


# ---------------------------------------------------------------------------
# 匹配层（不依赖数据库）
# ---------------------------------------------------------------------------
class MatchLayerTest(unittest.TestCase):
    """标题 + 艺人别名匹配的既有行为。"""

    @staticmethod
    def _query(aliases: tuple[str, ...]) -> LyricsQuery:
        return LyricsQuery(
            title="快乐 (Sadness)",
            artists=("YUQI",),
            album="二十七 (27)",
            artist_aliases=aliases,
        )

    @staticmethod
    def _netease_candidate() -> Candidate:
        return Candidate(
            title="快乐",
            artists=("宋雨琦",),
            album="二十七 (27)",
            duration=None,
            provider_id="netease-1",
        )

    @staticmethod
    def _kugou_candidate() -> Candidate:
        return Candidate(
            title="快乐",
            artists=("宋雨琦 (YUQI)",),
            album="二十七 (27)",
            duration=None,
            provider_id="kugou-1",
        )

    def test_aliases_match_candidates(self) -> None:
        query = self._query(("宋雨琦", "우기"))
        for candidate in (self._netease_candidate(), self._kugou_candidate()):
            scored = score_candidate(query, candidate)
            self.assertTrue(scored.eligible, scored.reason)
            self.assertEqual(scored.artist_score, 35)
            self.assertGreaterEqual(scored.score, 85)

    def test_strict_without_aliases(self) -> None:
        query = self._query(())
        scored = score_candidate(query, self._netease_candidate())
        self.assertFalse(scored.eligible)

    def test_same_title_other_artist_rejected(self) -> None:
        query = LyricsQuery(
            title="快乐 (Sadness)",
            artists=("IU",),
            album="二十七 (27)",
            artist_aliases=("아이유",),
        )
        scored = score_candidate(query, self._netease_candidate())
        self.assertFalse(scored.eligible)

    def test_normalize_artist_splits_brackets(self) -> None:
        self.assertEqual(normalize_artist("宋雨琦 (YUQI)"), frozenset({"宋雨琦", "yuqi"}))


# ---------------------------------------------------------------------------
# 只读匹配
# ---------------------------------------------------------------------------
class ReadOnlyMatchingTest(unittest.TestCase):
    """``artist_alias_names`` / ``aliases_by_source`` / ``list_records``。"""

    def test_artist_alias_names_includes_canonical(self) -> None:
        store, _ = _store()
        names = store.artist_alias_names("우기")
        self.assertIn("YUQI", names)
        self.assertIn("宋雨琦", names)
        self.assertIn("우기", names)

    def test_alias_ambiguity_fails_open(self) -> None:
        rows = [
            (_YUQI_ID, "YUQI", "Same", None, None, None, None),
            (_IU_ID, "IU", "Same", None, None, None, None),
        ]
        store, _ = _store(rows)
        self.assertEqual(store.artist_alias_names("Same"), ())

    def test_aliases_by_source(self) -> None:
        store, _ = _store()
        grouped = store.aliases_by_source("YUQI")
        self.assertEqual(set(grouped["manual"]), {"宋雨琦", "Yuqi", "우기"})
        self.assertEqual(grouped["musicbrainz"], ["YUQI"])

    def test_list_records_groups_and_serializes(self) -> None:
        store, _ = _store()
        records = store.list_records()
        self.assertEqual([record["artist"] for record in records], ["IU", "YUQI"])
        self.assertEqual(records[0]["mb_artist_id"], _IU_ID)
        self.assertEqual(records[1]["alias_count"], 4)
        entry = next(
            item for item in records[1]["alias_entries"] if item["value"] == "YUQI"
        )
        self.assertEqual(entry["locale"], "en")
        self.assertEqual(entry["type"], "Artist name")
        self.assertTrue(entry["primary"])
        self.assertEqual(entry["display_name"], "YUQI 显示名")
        # 前端沿用键名保持不变
        for key in ("artist", "aliases", "alias_entries", "sources", "updated_at", "stats"):
            self.assertIn(key, records[1])

    def test_get_record_by_alias(self) -> None:
        store, _ = _store()
        record = store.get_record("우기")
        self.assertIsNotNone(record)
        self.assertEqual(record["artist"], "YUQI")

    def test_host_unavailable_fails_open(self) -> None:
        store = MpAliasStore(bridge=UnavailableBridge())
        self.assertEqual(store.artist_alias_names("YUQI"), ())
        self.assertEqual(store.aliases_by_source("YUQI"), {})
        self.assertEqual(store.list_records(), [])
        self.assertIsNone(store.get_record("YUQI"))

    def test_fallback_key_normalizes_case_space_punct(self) -> None:
        self.assertEqual(_fallback_alias_key("  宋 雨 琦 (YUQI) "), "宋雨琦yuqi")


# ---------------------------------------------------------------------------
# 手工维护
# ---------------------------------------------------------------------------
class ManualWriteTest(unittest.TestCase):
    """页面手工新增 / 修改 / 删除的校验与落库。"""

    def test_add_new_artist_requires_uuid(self) -> None:
        store, bridge = _store()
        missing = store.add_alias("测试艺人", "测试别名")
        self.assertFalse(missing["success"])
        self.assertIn("36 位", missing["message"])
        invalid = store.add_alias("测试艺人", "测试别名", mb_artist_id="not-a-uuid")
        self.assertFalse(invalid["success"])
        self.assertIn("UUID", invalid["message"])
        self.assertEqual(bridge.write_count, 0)

    def test_add_new_artist_and_delete(self) -> None:
        store, bridge = _store()
        result = store.add_alias("测试艺人", "测试别名", mb_artist_id=_TEST_ID)
        self.assertTrue(result["success"], result)
        self.assertEqual(len(bridge.find_by_artist_id(_TEST_ID)), 1)

        duplicate = store.add_alias("测试艺人", "测试别名", mb_artist_id=_TEST_ID)
        self.assertTrue(duplicate["success"], duplicate)
        self.assertEqual(len(bridge.find_by_artist_id(_TEST_ID)), 1)

        deleted = store.delete_alias("测试艺人", "测试别名")
        self.assertTrue(deleted["success"], deleted)
        self.assertEqual(bridge.find_by_artist_id(_TEST_ID), [])

    def test_add_rejects_alias_key_owned_by_other_artist(self) -> None:
        store, bridge = _store()
        result = store.add_alias("测试艺人", "아이유", mb_artist_id=_TEST_ID)
        self.assertFalse(result["success"])
        self.assertIn("占用", result["message"])
        self.assertEqual(bridge.write_count, 0)

    def test_add_existing_artist_with_mismatched_id_rejected(self) -> None:
        store, _ = _store()
        result = store.add_alias("YUQI", "新别名", mb_artist_id=_TEST_ID)
        self.assertFalse(result["success"])
        self.assertIn("不一致", result["message"])

    def test_add_existing_artist_uses_stored_id(self) -> None:
        store, bridge = _store()
        result = store.add_alias("YUQI", "新别名")
        self.assertTrue(result["success"], result)
        self.assertEqual(len(bridge.find_by_artist_id(_YUQI_ID)), len(_YUQI_ROWS) + 1)

    def test_update_alias_and_conflict(self) -> None:
        store, _ = _store()
        updated = store.update_alias("YUQI", "Yuqi", "Yuqi Y")
        self.assertTrue(updated["success"], updated)
        self.assertIn("Yuqi Y", store.artist_alias_names("YUQI"))

        conflict = store.update_alias("YUQI", "Yuqi Y", "宋雨琦")
        self.assertFalse(conflict["success"])
        self.assertIn("已存在", conflict["message"])

        cross = store.update_alias("YUQI", "Yuqi Y", "아이유")
        self.assertFalse(cross["success"])
        self.assertIn("占用", cross["message"])

    def test_delete_artist_removes_all_rows(self) -> None:
        store, bridge = _store()
        result = store.delete_artist("IU")
        self.assertTrue(result["success"], result)
        self.assertEqual(bridge.find_by_artist_id(_IU_ID), [])
        self.assertEqual(len(bridge.find_by_artist_id(_YUQI_ID)), len(_YUQI_ROWS))

    def test_delete_missing_alias(self) -> None:
        store, _ = _store()
        result = store.delete_alias("YUQI", "不存在")
        self.assertFalse(result["success"])


# ---------------------------------------------------------------------------
# 自动采集停用
# ---------------------------------------------------------------------------
class AutoCollectionDisabledTest(unittest.TestCase):
    """插件绝不能自动向 MB 采集或写统计。"""

    def test_flags(self) -> None:
        store, _ = _store()
        self.assertFalse(store.should_check("YUQI"))
        self.assertEqual(store.collect_from_mb("YUQI", force=True), ())
        result = store.refresh_from_mb("YUQI")
        self.assertFalse(result["success"])
        self.assertIn("不再自动", result["message"])
        store.set_budget(30)
        self.assertIsNone(store.record_stats("YUQI", hit=True))

    def test_collect_for_music_is_read_only(self) -> None:
        store, bridge = _store()
        music = SimpleNamespace(artists=["우기"], album_artist=None, title="快乐")
        before = bridge.write_count
        names = store.collect_for_music(music)
        self.assertIn("YUQI", names)
        self.assertEqual(bridge.write_count, before)


if __name__ == "__main__":
    unittest.main()
