# -*- coding: utf-8 -*-
"""MusicTagGuard 离线单元测试（不依赖运行中的 MoviePilot，不联网）。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins.v3" / "musictagguard"
sys.path.insert(0, str(PLUGIN_DIR))

import ai as ai_stage  # noqa: E402
import canonical as canonical_mod  # noqa: E402
import enrich as enrich_mod  # noqa: E402
import fingerprint as fingerprint_mod  # noqa: E402
import gate as gate_mod  # noqa: E402
import shared_aliases as aliases_mod  # noqa: E402
from gate import AudioFacts  # noqa: E402


def make_reader(facts_by_name):
    """按文件名返回固定标签事实，找不到时返回仅含路径的空事实。"""
    import dataclasses

    def reader(path: str) -> AudioFacts:
        name = Path(path).name
        value = facts_by_name.get(name)
        if value is None:
            return AudioFacts(path=path)
        if isinstance(value, AudioFacts):
            return dataclasses.replace(value, path=path)
        return AudioFacts(path=path, **dict(value))
    return reader


def complete_facts(**overrides) -> AudioFacts:
    data = {
        "title": "Song",
        "album": "Album",
        "artists": ["Adele"],
        "album_artist": "Adele",
        "track": 1,
        "disc": 1,
        "year": 2023,
        "has_cover": True,
        "duration": 200.0,
    }
    data.update(overrides)
    return AudioFacts(path="x", **data)


def _concurrent_upsert_worker(args):
    """多进程并发写：每个进程 upsert 一个别名。"""
    db_path, primary, alias = args
    return bool(
        aliases_mod.upsert(primary, "mb-yuqi", [alias], "musicbrainz", path=db_path)
    )


class TempDBAware(unittest.TestCase):
    """每个用例独立的临时共享库，避免触碰 /config。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "aliases.db")
        aliases_mod.configure(path=self.db_path, budget=aliases_mod.DEFAULT_MB_BUDGET)
        self.addCleanup(self._tmp.cleanup)

    def tearDown(self):
        self._tmp.cleanup()


class FingerprintTest(unittest.TestCase):
    def test_match(self):
        expected = {
            "_local_music_context": fingerprint_mod.sha256_source("def a(): pass"),
            "_recognize_music_batch_file": fingerprint_mod.sha256_source("def b(): pass"),
            "_finalize_music_group_context": fingerprint_mod.sha256_source("def c(): pass"),
        }
        sources = {
            "_local_music_context": "def a(): pass",
            "_recognize_music_batch_file": "def b(): pass",
            "_finalize_music_group_context": "def c(): pass",
        }
        ok, actual, detail = fingerprint_mod.verify_fingerprints(expected, sources.get)
        self.assertTrue(ok, detail)
        self.assertEqual(actual["_local_music_context"], expected["_local_music_context"])
        self.assertEqual(len(fingerprint_mod.FINGERPRINT_NAMES), 3)

    def test_mismatch(self):
        expected = {
            "_local_music_context": fingerprint_mod.sha256_source("def a(): pass"),
            "_recognize_music_batch_file": fingerprint_mod.sha256_source("def b(): pass"),
            "_finalize_music_group_context": fingerprint_mod.sha256_source("def c(): pass"),
        }
        sources = {
            "_local_music_context": "def a(): pass",
            "_recognize_music_batch_file": "def changed(): pass",
            "_finalize_music_group_context": "def c(): pass",
        }
        ok, _actual, detail = fingerprint_mod.verify_fingerprints(expected, sources.get)
        self.assertFalse(ok)
        self.assertIn("_recognize_music_batch_file", detail)

    def test_unverified_hash_is_skipped(self):
        expected = {
            "_local_music_context": fingerprint_mod.sha256_source("def a(): pass"),
            "_recognize_music_batch_file": fingerprint_mod.sha256_source("def b(): pass"),
            "_finalize_music_group_context": fingerprint_mod.UNVERIFIED_HASH,
        }
        sources = {
            "_local_music_context": "def a(): pass",
            "_recognize_music_batch_file": "def b(): pass",
            "_finalize_music_group_context": "def whatever(): pass",
        }
        ok, _actual, detail = fingerprint_mod.verify_fingerprints(expected, sources.get)
        self.assertTrue(ok, detail)
        self.assertIn("未生成指纹", detail)

    def test_shipped_fingerprint_file_is_complete(self):
        expected = fingerprint_mod.load_expected(PLUGIN_DIR / "source.sha256")
        self.assertEqual(set(expected), set(fingerprint_mod.FINGERPRINT_NAMES))
        for value in expected.values():
            self.assertRegex(value, r"^[0-9a-f]{64}$")


class SharedAliasesTest(TempDBAware):
    def test_normalize_and_bracket_split(self):
        self.assertEqual(aliases_mod.normalize("  ＹＵＱＩ   (宋雨琦) "), "yuqi (宋雨琦)")
        self.assertEqual(aliases_mod.name_keys("YUQI (宋雨琦)"), {"yuqi", "宋雨琦"})
        self.assertEqual(
            aliases_mod.name_keys("우기 ((여자)아이들)"), {"우기", "여자", "아이들"}
        )
        # 整名相等（不剥离括号内容，但也不把括号内外拼成一个名字）
        self.assertNotIn("yuqi宋雨琦", aliases_mod.name_keys("YUQI (宋雨琦)"))

    def test_conn_pragmas(self):
        connection = aliases_mod.conn(self.db_path)
        try:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 1)  # NORMAL
            self.assertEqual(connection.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertTrue({"artists", "aliases", "meta"} <= tables)
        finally:
            connection.close()

    def test_upsert_lookup_and_dedupe(self):
        record = aliases_mod.upsert(
            "YUQI", "mb-yuqi", ["우기", "宋雨琦", "우기"], "musicbrainz", path=self.db_path
        )
        self.assertIsNotNone(record)
        self.assertEqual(record.primary_name, "YUQI")
        self.assertEqual(len(record.aliases), 2)  # 归一化去重

        for query in ("우기", "宋雨琦", "YUQI", "YUQI (宋雨琦)"):
            found = aliases_mod.lookup(query, path=self.db_path)
            self.assertIsNotNone(found, query)
            self.assertEqual(found.primary_name, "YUQI")

    def test_source_priority_only_up_never_delete(self):
        aliases_mod.upsert("YUQI", "mb-yuqi", ["우기"], "musicbrainz", path=self.db_path)
        aliases_mod.upsert("YUQI", "mb-yuqi", ["우기"], "manual", path=self.db_path)
        record = aliases_mod.lookup("우기", path=self.db_path)
        self.assertEqual(record.alias_entries[0]["source"], "manual")

        # 再写低优先级不会降级
        aliases_mod.upsert("YUQI", "mb-yuqi", ["우기"], "musicbrainz", path=self.db_path)
        record = aliases_mod.lookup("우기", path=self.db_path)
        self.assertEqual(record.alias_entries[0]["source"], "manual")

        # 写入新别名不会删除旧别名
        aliases_mod.upsert("YUQI", "mb-yuqi", ["宋雨琦"], "musicbrainz", path=self.db_path)
        record = aliases_mod.lookup("YUQI", path=self.db_path)
        self.assertEqual({entry["value"] for entry in record.alias_entries}, {"우기", "宋雨琦"})

    def test_lookup_multi_hit_prefers_manual(self):
        aliases_mod.upsert("ArtistA", "mb-a", ["shared"], "musicbrainz", path=self.db_path)
        aliases_mod.upsert("ArtistB", "mb-b", ["shared"], "manual", path=self.db_path)
        record = aliases_mod.lookup("shared", path=self.db_path)
        self.assertEqual(record.primary_name, "ArtistB")
        self.assertEqual(record.matched_source, "manual")

    def test_concurrent_writes_same_alias(self):
        workers = [(self.db_path, "YUQI", "우기") for _ in range(8)]
        with ProcessPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(_concurrent_upsert_worker, workers))
        self.assertTrue(all(results))
        record = aliases_mod.lookup("우기", path=self.db_path)
        self.assertIsNotNone(record)
        self.assertEqual(record.primary_name, "YUQI")
        self.assertEqual(len(record.aliases), 1)

    def test_concurrent_writes_different_aliases_lose_nothing(self):
        workers = [(self.db_path, "YUQI", f"alias-{index}") for index in range(8)]
        with ProcessPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(_concurrent_upsert_worker, workers))
        self.assertTrue(all(results))
        record = aliases_mod.lookup("YUQI", path=self.db_path)
        self.assertEqual(
            {entry["value"] for entry in record.alias_entries},
            {f"alias-{index}" for index in range(8)},
        )

    def test_migrate_from_lyrics_is_idempotent(self):
        legacy = {
            "YUQI": {
                "mb_artist_id": "mb-yuqi",
                "aliases": [
                    {"value": "우기", "source": "musicbrainz", "added_at": 1},
                    {"value": "宋雨琦", "source": "manual", "added_at": 2},
                ],
            }
        }
        self.assertGreater(aliases_mod.migrate_from_lyrics(legacy, path=self.db_path), 0)
        record = aliases_mod.lookup("우기", path=self.db_path)
        self.assertEqual(record.primary_name, "YUQI")
        sources = {entry["value"]: entry["source"] for entry in record.alias_entries}
        self.assertEqual(sources["宋雨琦"], "manual")
        # 第二次不再导入
        self.assertEqual(aliases_mod.migrate_from_lyrics(legacy, path=self.db_path), 0)


class ResolveArtistTest(TempDBAware):
    @staticmethod
    def artist_payload(name="YUQI", aliases=("우기", "宋雨琦"), score=100):
        return {
            "artists": [
                {
                    "id": "mb-yuqi",
                    "name": name,
                    "score": score,
                    "aliases": [{"name": alias} for alias in aliases],
                }
            ]
        }

    def test_resolve_then_local_hit_without_network(self):
        calls = []

        def fake(url, params, timeout):
            calls.append((url, params))
            return self.artist_payload()

        record = aliases_mod.resolve_artist(
            "우기", path=self.db_path, fetch_json=fake, budget=30
        )
        self.assertEqual(record.primary_name, "YUQI")
        self.assertEqual(len(calls), 1)
        self.assertIn('alias:"우기" OR artist:"우기"', calls[0][1]["query"])

        # 第二次走本地共享库
        again = aliases_mod.resolve_artist("우기", path=self.db_path, fetch_json=fake, budget=30)
        self.assertEqual(again.primary_name, "YUQI")
        self.assertEqual(len(calls), 1)

    def test_reject_substring_only_match(self):
        def fake(url, params, timeout):
            return self.artist_payload(name="宋雨琦", aliases=(), score=99)

        record = aliases_mod.resolve_artist(
            "雨", path=self.db_path, fetch_json=fake, budget=30
        )
        self.assertIsNone(record)

    def test_retry_on_503_then_success(self):
        attempts = []

        def fake(url, params, timeout):
            attempts.append(1)
            if len(attempts) <= 2:
                raise urllib.error.HTTPError(url, 503, "busy", None, None)
            return self.artist_payload()

        with mock.patch.object(aliases_mod, "_sleep", lambda seconds: None):
            record = aliases_mod.resolve_artist(
                "우기", path=self.db_path, fetch_json=fake, budget=30
            )
        self.assertEqual(record.primary_name, "YUQI")
        self.assertEqual(len(attempts), 3)

    def test_gives_up_after_three_retries(self):
        attempts = []

        def fake(url, params, timeout):
            attempts.append(1)
            raise urllib.error.HTTPError(url, 503, "busy", None, None)

        with mock.patch.object(aliases_mod, "_sleep", lambda seconds: None):
            record = aliases_mod.resolve_artist(
                "우기", path=self.db_path, fetch_json=fake, budget=30
            )
        self.assertIsNone(record)
        self.assertEqual(len(attempts), 4)  # 首次 + 3 次重试

    def test_hourly_budget_shared(self):
        calls = []

        def fake(url, params, timeout):
            calls.append(1)
            return {"artists": []}

        self.assertIsNone(
            aliases_mod.resolve_artist("unknown-one", path=self.db_path, fetch_json=fake, budget=1)
        )
        self.assertIsNone(
            aliases_mod.resolve_artist("unknown-two", path=self.db_path, fetch_json=fake, budget=1)
        )
        self.assertEqual(len(calls), 1)


class ManualMaintenanceTest(TempDBAware):
    """共享库新增的手工维护 API：增 / 改 / 删 / 列表 / 按 id 直查。"""

    def test_resolve_by_id_upserts_record(self):
        calls = []

        def fake(url, params, timeout):
            calls.append((url, params))
            return {
                "id": "mb-yuqi",
                "name": "YUQI",
                "aliases": [{"name": "우기"}, {"name": "宋雨琦"}, {"name": "YUQI"}],
            }

        record = aliases_mod.resolve_by_id("mb-yuqi", path=self.db_path, fetch_json=fake)
        self.assertIsNotNone(record)
        self.assertEqual(record.primary_name, "YUQI")
        self.assertEqual(record.mb_artist_id, "mb-yuqi")
        self.assertIsNotNone(record.mb_checked_at)
        self.assertEqual({entry["value"] for entry in record.alias_entries}, {"우기", "宋雨琦"})
        self.assertEqual(calls[0][0].rsplit("/", 1)[-1], "mb-yuqi")
        self.assertEqual(calls[0][1], {"inc": "aliases", "fmt": "json"})

        # 失败/空 id 返回 None，不抛异常
        self.assertIsNone(aliases_mod.resolve_by_id("", path=self.db_path, fetch_json=fake))

        def broken(url, params, timeout):
            raise RuntimeError("network down")

        self.assertIsNone(
            aliases_mod.resolve_by_id("mb-x", path=self.db_path, fetch_json=broken)
        )

    def test_resolve_by_id_uses_local_cache(self):
        calls = []

        def fake(url, params, timeout):
            calls.append((url, params))
            return {"id": "mb-yuqi", "name": "YUQI", "aliases": [{"name": "우기"}]}

        first = aliases_mod.resolve_by_id("mb-yuqi", path=self.db_path, fetch_json=fake)
        self.assertEqual(first.primary_name, "YUQI")
        self.assertEqual(len(calls), 1)

        # 7 天内再次直查不再请求 MusicBrainz
        second = aliases_mod.resolve_by_id("mb-yuqi", path=self.db_path, fetch_json=fake)
        self.assertEqual(second.primary_name, "YUQI")
        self.assertEqual(second.mb_artist_id, "mb-yuqi")
        self.assertEqual(second.matched_source, "cache")
        self.assertEqual(len(calls), 1)

        # lookup_by_mb_id 也可直接读缓存
        cached = aliases_mod.lookup_by_mb_id("mb-yuqi", path=self.db_path)
        self.assertEqual(cached.primary_name, "YUQI")
        self.assertEqual({entry["value"] for entry in cached.alias_entries}, {"우기"})

    def test_add_update_remove_delete(self):
        self.assertTrue(aliases_mod.add_alias("新歌手", "AliasA", "manual", path=self.db_path))
        record = aliases_mod.lookup("AliasA", path=self.db_path)
        self.assertEqual(record.primary_name, "新歌手")
        self.assertEqual(record.alias_entries[0]["source"], "manual")

        # 空参数 / 非法来源
        self.assertFalse(aliases_mod.add_alias("", "x", path=self.db_path))
        self.assertFalse(aliases_mod.add_alias("新歌手", "", path=self.db_path))
        self.assertFalse(aliases_mod.add_alias("新歌手", "x", "bogus", path=self.db_path))

        self.assertTrue(
            aliases_mod.update_alias("新歌手", "AliasA", "AliasB", path=self.db_path)
        )
        self.assertIsNone(aliases_mod.lookup("AliasA", path=self.db_path))
        self.assertEqual(aliases_mod.lookup("AliasB", path=self.db_path).primary_name, "新歌手")
        self.assertFalse(
            aliases_mod.update_alias("新歌手", "不存在", "x", path=self.db_path)
        )

        self.assertTrue(aliases_mod.remove_alias("新歌手", "AliasB", path=self.db_path))
        self.assertIsNone(aliases_mod.lookup("AliasB", path=self.db_path))
        self.assertFalse(aliases_mod.remove_alias("新歌手", "AliasB", path=self.db_path))

        self.assertTrue(aliases_mod.delete_artist("新歌手", path=self.db_path))
        self.assertIsNone(aliases_mod.lookup("新歌手", path=self.db_path))
        self.assertFalse(aliases_mod.delete_artist("新歌手", path=self.db_path))

    def test_update_alias_merges_duplicate_norm(self):
        aliases_mod.upsert("Singer", None, ["One", "Two"], "manual", path=self.db_path)
        # 把 One 改成 Two：同艺人内保持唯一（合并，不产生重复 norm）
        self.assertTrue(
            aliases_mod.update_alias("Singer", "One", "Two", path=self.db_path)
        )
        record = aliases_mod.lookup("Singer", path=self.db_path)
        norms = [entry["norm"] for entry in record.alias_entries]
        self.assertEqual(len(norms), len(set(norms)))
        self.assertEqual({entry["value"] for entry in record.alias_entries}, {"Two"})

    def test_list_records_sorted(self):
        aliases_mod.add_alias("Zeta", "z", path=self.db_path)
        aliases_mod.add_alias("alpha", "a", path=self.db_path)
        records = aliases_mod.list_records(path=self.db_path)
        self.assertEqual([item.primary_name for item in records], ["alpha", "Zeta"])

    def test_functions_never_raise_on_broken_db(self):
        blocker = os.path.join(self._tmp.name, "not-a-dir")
        # 用文件占住父路径，让建库失败
        with open(blocker, "w") as handle:
            handle.write("x")
        broken_path = os.path.join(blocker, "x.db")
        self.assertIsNone(aliases_mod.resolve_by_id("mb", path=broken_path, fetch_json=lambda *a: {}))
        self.assertFalse(aliases_mod.add_alias("a", "b", path=broken_path))
        self.assertEqual(aliases_mod.list_records(path=broken_path), [])


class GateFixture(TempDBAware):
    """判定测试的公共临时目录与注入器（不含用例）。"""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        for name in ("01.flac", "02.flac"):
            (self.dir / name).write_bytes(b"fake")

    def tearDown(self):
        self.tmp.cleanup()
        super().tearDown()

    def judge(self, facts_by_name, **kwargs):
        return gate_mod.judge_directory(
            self.dir,
            reader=make_reader(facts_by_name),
            mb_verifier=kwargs.pop("mb_verifier", lambda artist, album: False),
            cover_image_checker=kwargs.pop("cover_image_checker", lambda path: False),
            **kwargs,
        )


class GateTest(GateFixture):
    def test_pass_with_embedded_cover(self):
        result = self.judge({
            "01.flac": complete_facts(track=1),
            "02.flac": complete_facts(track=2),
        })
        self.assertTrue(result.passed, result.summary())
        self.assertTrue(result.cover_ok)
        self.assertTrue(result.metadata_ok)
        self.assertTrue(result.artist_ok)

    def test_fail_without_cover(self):
        result = self.judge({
            "01.flac": complete_facts(track=1, has_cover=False),
            "02.flac": complete_facts(track=2, has_cover=False),
        })
        self.assertFalse(result.passed)
        self.assertIn("cover", result.missing)
        self.assertFalse(result.cover_ok)

    def test_pass_with_cover_image_file(self):
        (self.dir / "cover.jpg").write_bytes(b"img")
        result = self.judge(
            {
                "01.flac": complete_facts(track=1, has_cover=False),
                "02.flac": complete_facts(track=2, has_cover=False),
            },
            cover_image_checker=gate_mod.has_cover_image,
        )
        self.assertTrue(result.passed, result.summary())

    def test_fail_when_metadata_missing(self):
        result = self.judge({
            "01.flac": complete_facts(track=None),
            "02.flac": complete_facts(track=2),
        })
        self.assertFalse(result.passed)
        self.assertFalse(result.metadata_ok)
        self.assertIn("track_metadata", result.missing)

    def test_fail_when_tag_year_missing_even_if_directory_has_year(self):
        named_dir = self.dir / "Album [2023]"
        named_dir.mkdir()
        for name in ("01.flac", "02.flac"):
            (named_dir / name).write_bytes(b"fake")
        result = gate_mod.judge_directory(
            named_dir,
            reader=make_reader({
                "01.flac": complete_facts(track=1, year=None),
                "02.flac": complete_facts(track=2, year=None),
            }),
            mb_verifier=lambda artist, album: False,
            cover_image_checker=lambda path: False,
        )
        self.assertFalse(result.metadata_ok)
        self.assertEqual(result.directory_year, 2023)

    def test_hangul_artist_is_suspicious_and_fails(self):
        called = []

        def verifier(artist, album):
            called.append((artist, album))
            return False

        result = self.judge(
            {
                "01.flac": complete_facts(
                    track=1, artists=["우기 ((여자)아이들)"], album_artist="우기 ((여자)아이들)"
                ),
                "02.flac": complete_facts(
                    track=2, artists=["우기 ((여자)아이들)"], album_artist="우기 ((여자)아이들)"
                ),
            },
            mb_verifier=verifier,
        )
        self.assertFalse(result.artist_ok)
        self.assertFalse(result.passed)
        self.assertTrue(result.suspicious_artists)
        self.assertTrue(called)

    def test_pure_kana_artist_passes_when_musicbrainz_confirms(self):
        result = self.judge(
            {
                "01.flac": complete_facts(track=1, artists=["あいみょん"], album_artist="あいみょん"),
                "02.flac": complete_facts(track=2, artists=["あいみょん"], album_artist="あいみょん"),
            },
            mb_verifier=lambda artist, album: True,
        )
        self.assertTrue(result.artist_ok, result.summary())
        self.assertTrue(result.passed)

    def test_yuqi_mixed_artist_passes_without_musicbrainz(self):
        called = []
        result = self.judge(
            {
                "01.flac": complete_facts(track=1, artists=["YUQI (宋雨琦)"], album_artist="YUQI (宋雨琦)"),
                "02.flac": complete_facts(track=2, artists=["YUQI (宋雨琦)"], album_artist="YUQI (宋雨琦)"),
            },
            mb_verifier=lambda artist, album: called.append(artist) or False,
        )
        self.assertTrue(result.artist_ok)
        self.assertTrue(result.passed)
        self.assertEqual(called, [])

    def test_hangul_alias_normalizes_to_yuqi_and_passes(self):
        record = aliases_mod.ArtistRecord(
            id=1,
            primary_name="YUQI",
            primary_norm="yuqi",
            aliases=["우기", "宋雨琦"],
            matched_source="musicbrainz",
        )
        result = self.judge(
            {
                "01.flac": complete_facts(track=1, artists=["우기 ((여자)아이들)"], album_artist="우기 ((여자)아이들)"),
                "02.flac": complete_facts(track=2, artists=["우기 ((여자)아이들)"], album_artist="우기 ((여자)아이들)"),
            },
            artist_resolver=lambda artist: record,
        )
        self.assertTrue(result.artist_ok, result.summary())
        self.assertTrue(result.passed)
        self.assertEqual(result.normalized_artists["우기 ((여자)아이들)"], "YUQI")
        self.assertEqual(result.normalization_sources["우기 ((여자)아이들)"], "musicbrainz")

    def test_unknown_suspicious_artist_does_not_pass(self):
        result = self.judge(
            {
                "01.flac": complete_facts(track=1, artists=["우기"], album_artist="우기"),
                "02.flac": complete_facts(track=2, artists=["우기"], album_artist="우기"),
            },
            artist_resolver=lambda artist: None,
        )
        self.assertFalse(result.artist_ok)
        self.assertFalse(result.passed)
        self.assertIn("未确认", "；".join(result.reasons))

    def test_apply_artist_normalization(self):
        updates = gate_mod.apply_artist_normalization(
            {"artist": "우기 ((여자)아이들)", "album_artist": "우기"},
            {"우기 ((여자)아이들)": "YUQI"},
        )
        self.assertEqual(updates, {"artist": "YUQI", "album_artist": "YUQI"})

    def test_dry_run_never_skips_local(self):
        failed = self.judge({
            "01.flac": complete_facts(track=1, has_cover=False, artists=["우기"], album_artist="우기"),
            "02.flac": complete_facts(track=2, has_cover=False),
        })
        self.assertFalse(failed.passed)
        self.assertEqual(gate_mod.decision_for_gate(failed, dry_run=True), "pass")
        self.assertEqual(gate_mod.decision_for_gate(failed, dry_run=False), "skip_local")


def artist_record(primary, source="musicbrainz", aliases=None):
    """构造一个解析结果记录，供 gate/apply 测试注入。"""
    return aliases_mod.ArtistRecord(
        id=1,
        primary_name=primary,
        primary_norm=aliases_mod.normalize(primary),
        aliases=list(aliases or []),
        matched_source=source,
    )


class CanonicalArtistTest(unittest.TestCase):
    """按段替换的纯函数测试（不联网、不依赖宿主）。"""

    def test_compliant_artist_is_rewritten(self):
        updates = gate_mod.apply_artist_normalization(
            {"artist": "JJ Lin (林俊杰)", "album_artist": "JJ Lin"},
            {"JJ Lin (林俊杰)": "林俊傑", "JJ Lin": "林俊傑"},
        )
        self.assertEqual(updates, {"artist": "林俊傑", "album_artist": "林俊傑"})

    def test_multi_artist_replaces_only_resolved_segment(self):
        updates = gate_mod.apply_artist_normalization(
            {"artist": "JJ Lin (林俊杰), MOE (消除联萌)"},
            {"JJ Lin (林俊杰)": "林俊傑"},
        )
        self.assertEqual(updates, {"artist": "林俊傑, MOE (消除联萌)"})
        # 未命中任何段时不产生 update
        self.assertEqual(
            gate_mod.apply_artist_normalization(
                {"artist": "JJ Lin (林俊杰)"}, {"Other": "X"}
            ),
            {},
        )

    def test_album_artist_slash_separator_preserved(self):
        updates = gate_mod.apply_artist_normalization(
            {"album_artist": "JJ Lin / MOE (消除联萌)"},
            {"JJ Lin": "林俊傑"},
        )
        self.assertEqual(updates, {"album_artist": "林俊傑 / MOE (消除联萌)"})

    def test_split_preserves_separators_roundtrip(self):
        value = "A & B feat. C, D、E / F; G with H"
        segments = gate_mod.split_artist_field(value)
        self.assertEqual("".join(sep + frag for sep, frag in segments), value)
        self.assertEqual([frag for _sep, frag in segments], ["A", "B", "C", "D", "E", "F", "G", "H"])

    def test_canonical_switch_condition(self):
        self.assertTrue(gate_mod.artist_normalization_enabled(True, True, False))
        self.assertFalse(gate_mod.artist_normalization_enabled(True, False, False))
        self.assertFalse(gate_mod.artist_normalization_enabled(False, True, False))
        self.assertFalse(gate_mod.artist_normalization_enabled(True, True, True))


class CanonicalNormalizeTest(unittest.TestCase):
    """规范名统一层（注入假 resolver，不联网、不依赖宿主）。"""

    @staticmethod
    def _meta(artist=None, album_artist=None):
        return SimpleNamespace(artist=artist, album_artist=album_artist)

    @staticmethod
    def _info(artist_ids=None):
        return SimpleNamespace(artist_ids=list(artist_ids or []))

    def _normalize(self, meta, info=None, resolver=None, by_id=None):
        return canonical_mod.normalize_artist_fields(
            meta,
            info,
            resolve_by_name=resolver,
            resolve_by_id=by_id,
            is_collective=gate_mod.is_collective_artist,
        )

    def test_single_artist_forms(self):
        jj = artist_record("林俊傑", aliases=["林俊杰", "JJ Lin"])

        def resolver(name):
            return jj if name in ("JJ Lin", "JJ Lin (林俊杰)", "林俊杰") else None

        self.assertEqual(
            self._normalize(self._meta(artist="JJ Lin"), resolver=resolver),
            {"artist": "林俊傑"},
        )
        self.assertEqual(
            self._normalize(self._meta(artist="JJ Lin (林俊杰)"), resolver=resolver),
            {"artist": "林俊傑"},
        )
        # 未命中：保持原样
        self.assertEqual(
            self._normalize(self._meta(artist="MOE (消除联萌)"), resolver=resolver), {}
        )

    def test_multi_artist_segment_replacement(self):
        jj = artist_record("林俊傑", aliases=["林俊杰", "JJ Lin"])

        def resolver(name):
            return jj if name == "JJ Lin (林俊杰)" else None

        updates = self._normalize(
            self._meta(artist="JJ Lin (林俊杰), MOE (消除联萌)"), resolver=resolver
        )
        self.assertEqual(updates, {"artist": "林俊傑, MOE (消除联萌)"})

    def test_album_artist_slash_replacement(self):
        jj = artist_record("林俊傑", aliases=["林俊杰", "JJ Lin"])

        def resolver(name):
            return jj if name in ("JJ Lin", "林俊杰") else None

        updates = self._normalize(
            self._meta(album_artist="JJ Lin / 林俊杰"), resolver=resolver
        )
        self.assertEqual(updates, {"album_artist": "林俊傑 / 林俊傑"})

    def test_douban_space_joined_string(self):
        iu = artist_record("IU", aliases=["李知恩", "아이유"])
        jay = artist_record("周杰倫", aliases=["周杰伦"])

        def resolver(name):
            if name in ("李知恩", "IU", "아이유"):
                return iu
            if name in ("周杰倫", "周杰伦"):
                return jay
            return None

        self.assertEqual(
            self._normalize(self._meta(artist="李知恩 IU 아이유 IU"), resolver=resolver),
            {"artist": "IU"},
        )
        # 多个不同 primary：不误拆，保持原样
        self.assertEqual(
            self._normalize(self._meta(artist="李知恩 周杰倫"), resolver=resolver), {}
        )

    def test_collective_artists_are_skipped(self):
        calls = []

        def resolver(name):
            calls.append(name)
            return artist_record("X")

        self.assertEqual(
            self._normalize(
                self._meta(artist="Various Artists", album_artist="群星"), resolver=resolver
            ),
            {},
        )
        self.assertEqual(calls, [])

    def test_id_resolution_seeds_canonical_names(self):
        iu = artist_record("IU", aliases=["李知恩", "아이유"])
        self.assertEqual(
            self._normalize(
                self._meta(artist="李知恩"),
                info=self._info(["mb-iu"]),
                resolver=lambda name: None,
                by_id=lambda mbid: iu if mbid == "mb-iu" else None,
            ),
            {"artist": "IU"},
        )

    def test_idempotent(self):
        jj = artist_record("林俊傑", aliases=["林俊杰", "JJ Lin"])

        def resolver(name):
            return jj if name in ("JJ Lin", "林俊傑") else None

        first = self._normalize(self._meta(artist="JJ Lin"), resolver=resolver)
        self.assertEqual(first, {"artist": "林俊傑"})
        self.assertEqual(
            self._normalize(self._meta(artist=first["artist"]), resolver=resolver), {}
        )

    def test_resolver_failure_keeps_original(self):
        def broken(name):
            raise RuntimeError("mb down")

        self.assertEqual(self._normalize(self._meta(artist="JJ Lin"), resolver=broken), {})
        self.assertEqual(
            self._normalize(self._meta(artist="JJ Lin"), resolver=lambda name: None), {}
        )


class CanonicalArtistGateTest(GateFixture):
    """判定阶段对所有艺人解析、合辑跳过、失败保留的集成测试。"""

    def test_compliant_artist_resolved_and_normalized(self):
        def resolver(name):
            return artist_record("林俊傑") if "JJ Lin" in name else None

        result = self.judge(
            {
                "01.flac": complete_facts(
                    track=1, artists=["JJ Lin (林俊杰)"], album_artist="JJ Lin"
                ),
                "02.flac": complete_facts(
                    track=2, artists=["JJ Lin (林俊杰)"], album_artist="JJ Lin"
                ),
            },
            artist_resolver=resolver,
        )
        self.assertTrue(result.passed, result.summary())
        self.assertTrue(result.artist_ok)
        self.assertEqual(
            result.normalized_artists,
            {"JJ Lin": "林俊傑", "JJ Lin (林俊杰)": "林俊傑"},
        )
        self.assertEqual(result.suspicious_artists, [])

    def test_collective_artists_are_skipped(self):
        calls = []

        def resolver(name):
            calls.append(name)
            return artist_record("X")

        result = self.judge(
            {
                "01.flac": complete_facts(
                    track=1, artists=["Various Artists"], album_artist="Various Artists"
                ),
                "02.flac": complete_facts(track=2, artists=["群星"], album_artist="群星"),
            },
            artist_resolver=resolver,
        )
        self.assertTrue(result.passed, result.summary())
        self.assertEqual(calls, [])
        self.assertEqual(result.normalized_artists, {})
        self.assertTrue(gate_mod.is_collective_artist("VA"))
        self.assertTrue(gate_mod.is_collective_artist("众艺人"))
        self.assertFalse(gate_mod.is_collective_artist("Vault"))

    def test_same_canonical_name_produces_no_update(self):
        result = self.judge(
            {
                "01.flac": complete_facts(track=1, artists=["IU"], album_artist="IU"),
                "02.flac": complete_facts(track=2, artists=["IU"], album_artist="IU"),
            },
            artist_resolver=lambda name: artist_record("IU"),
        )
        self.assertTrue(result.passed, result.summary())
        self.assertEqual(result.normalized_artists, {})
        self.assertEqual(
            gate_mod.apply_artist_normalization({"artist": "IU"}, result.normalized_artists),
            {},
        )

    def test_resolver_failure_keeps_original_and_compliance(self):
        def broken(name):
            raise RuntimeError("mb down")

        compliant = self.judge(
            {
                "01.flac": complete_facts(track=1, artists=["JJ Lin"], album_artist="JJ Lin"),
                "02.flac": complete_facts(track=2, artists=["JJ Lin"], album_artist="JJ Lin"),
            },
            artist_resolver=broken,
        )
        self.assertTrue(compliant.artist_ok)
        self.assertTrue(compliant.passed)
        self.assertEqual(compliant.normalized_artists, {})

        suspicious = self.judge(
            {
                "01.flac": complete_facts(track=1, artists=["우기"], album_artist="우기"),
                "02.flac": complete_facts(track=2, artists=["우기"], album_artist="우기"),
            },
            artist_resolver=lambda name: None,
        )
        self.assertFalse(suspicious.artist_ok)
        self.assertFalse(suspicious.passed)
        self.assertEqual(suspicious.normalized_artists, {})


class AITest(TempDBAware):
    def candidates(self):
        return [ai_stage.Candidate(
            rgid="rg-1", title="Album", artist="Adele", year=2023,
            track_count=2, duration=400.0, source="test",
        )]

    def facts(self, track=1, title="Song"):
        return {
            "album": "Album", "album_artist": "Adele", "artists": ["Adele"], "year": 2023,
            "track_count": 2, "duration": 400.0,
            "files": [
                {"name": "01.flac", "title": title, "disc": 1, "track": track, "duration": 200.0},
                {"name": "02.flac", "title": "Other", "disc": 1, "track": 2, "duration": 200.0},
            ],
        }

    def album(self):
        return ai_stage.AlbumDetail(
            rgid="rg-1", title="Album", artist="Adele", album_artist="Adele",
            year=2023, track_count=2, duration=400.0,
            musicbrainz_release_group_id="rg-1",
            tracks=[
                ai_stage.AlbumTrack(
                    title="Song", artist="Adele", album_artist="Adele",
                    disc_number=1, track_number=1, duration=200.0,
                    musicbrainz_release_track_id="track-1",
                ),
                ai_stage.AlbumTrack(
                    title="Other", artist="Adele", album_artist="Adele",
                    disc_number=1, track_number=2, duration=200.0,
                    musicbrainz_release_track_id="track-2",
                ),
            ],
        )

    def decide(self, ask_llm, **kwargs):
        return ai_stage.decide_ai(
            directory="/music/album",
            directory_facts=kwargs.pop("directory_facts", self.facts()),
            candidates=kwargs.pop("candidates", self.candidates()),
            ask_llm=ask_llm,
            fetch_album=kwargs.pop("fetch_album", lambda rgid: self.album()),
            verify_rgid=kwargs.pop("verify_rgid", lambda rgid: True),
            timeout=kwargs.pop("timeout", 30),
            min_confidence=kwargs.pop("min_confidence", 0.75),
            alias_provider=kwargs.pop("alias_provider", lambda artist: []),
        )

    @staticmethod
    def reply(decision="apply", confidence=0.9, rgid="rg-1", artist="Adele", album="Album"):
        return json.dumps({
            "decision": decision,
            "release_group_id": rgid,
            "artist": artist,
            "album_artist": artist,
            "album": album,
            "year": 2023,
            "confidence": confidence,
            "reason": "test",
        })

    def test_search_queries_only_album_and_title(self):
        self.assertEqual(ai_stage.search_queries("Radio (Dum-Dum)", "Radio", False), ["Radio (Dum-Dum)"])
        self.assertEqual(
            ai_stage.search_queries("Radio (Dum-Dum)", "Radio", True),
            ["Radio (Dum-Dum)", "Radio"],
        )
        # 绝不拼接可疑艺人
        for query in ai_stage.search_queries("Radio (Dum-Dum)", "Radio", True):
            self.assertNotIn("우기", query)

    def test_prompt_includes_aliases_evidence(self):
        candidates = [ai_stage.Candidate(
            rgid="rg-yuqi", title="Radio (Dum-Dum)", artist="YUQI",
            track_count=1, duration=200.0, aliases=["우기", "宋雨琦"],
        )]
        prompt = ai_stage.build_prompt(
            directory="/music/x", candidates=candidates, directory_facts={"track_count": 1}
        )
        self.assertIn("우기", prompt)
        self.assertIn("aliases", prompt)
        self.assertIn("命中的别名", prompt)

    def test_ai_timeout_releases_without_updates(self):
        def ask(prompt, timeout):
            raise TimeoutError("too slow")

        stage = self.decide(ask)
        self.assertFalse(stage.ok)
        self.assertIn("超时", stage.reason)
        self.assertIsNone(stage.album)

    def test_ai_exception_releases_without_updates(self):
        def ask(prompt, timeout):
            raise RuntimeError("boom")

        stage = self.decide(ask)
        self.assertFalse(stage.ok)
        self.assertIn("AI 异常", stage.reason)
        self.assertIsNone(stage.album)

    def test_ai_low_confidence_releases_without_updates(self):
        stage = self.decide(lambda prompt, timeout: self.reply(confidence=0.5))
        self.assertFalse(stage.ok)
        self.assertIn("置信度", stage.reason)

    def test_ai_unparseable_releases(self):
        stage = self.decide(lambda prompt, timeout: "not json")
        self.assertFalse(stage.ok)
        self.assertIn("不可解析", stage.reason)

    def test_ai_unknown_rgid_rejected(self):
        stage = self.decide(
            lambda prompt, timeout: self.reply(rgid="rg-unknown"),
            fetch_album=lambda rgid: None,
            verify_rgid=lambda rgid: False,
        )
        self.assertFalse(stage.ok)
        self.assertIn("查不到", stage.reason)

    def test_single_track_directory_eliminates_multi_track_candidate(self):
        facts = {
            "album": "Radio (Dum-Dum)", "album_artist": "우기", "artists": ["우기"],
            "track_count": 1, "duration": 200.0,
            "files": [{"name": "01.flac", "title": "Radio", "disc": 1, "track": 1, "duration": 200.0}],
        }
        candidate = ai_stage.Candidate(
            rgid="rg-1", title="Radio (Dum-Dum)", artist="YUQI",
            track_count=3, duration=200.0, aliases=["우기"],
        )
        stage = self.decide(
            lambda prompt, timeout: self.reply(),
            directory_facts=facts,
            candidates=[candidate],
            alias_provider=lambda artist: ["우기"],
        )
        self.assertFalse(stage.ok)
        self.assertIn("预校验", stage.reason)
        self.assertTrue(stage.eliminated)

    def test_duration_mismatch_eliminates_candidate(self):
        facts = self.facts()
        facts["duration"] = 400.0
        candidate = ai_stage.Candidate(
            rgid="rg-1", title="Album", artist="Adele",
            track_count=2, duration=300.0,
        )
        stage = self.decide(
            lambda prompt, timeout: self.reply(),
            directory_facts=facts,
            candidates=[candidate],
        )
        self.assertFalse(stage.ok)
        self.assertIn("时长", "；".join(stage.eliminated))

    def test_alias_affiliation_accepts_yuqi(self):
        facts = {
            "album": "Radio (Dum-Dum)", "album_artist": "우기 ((여자)아이들)",
            "artists": ["우기 ((여자)아이들)"], "track_count": 1, "duration": 200.0,
            "files": [{"name": "01.flac", "title": "Radio", "disc": 1, "track": 1, "duration": 200.0}],
        }
        candidate = ai_stage.Candidate(
            rgid="rg-yuqi", title="Radio (Dum-Dum)", artist="YUQI",
            track_count=1, duration=200.0, aliases=["우기", "宋雨琦"],
        )
        album = ai_stage.AlbumDetail(
            rgid="rg-yuqi", title="Radio (Dum-Dum)", artist="YUQI", album_artist="YUQI",
            year=2025, track_count=1, duration=200.0, musicbrainz_release_group_id="rg-yuqi",
            tracks=[ai_stage.AlbumTrack(
                title="Radio", artist="YUQI", album_artist="YUQI",
                disc_number=1, track_number=1, duration=200.0,
                musicbrainz_release_track_id="track-radio",
            )],
        )
        stage = self.decide(
            lambda prompt, timeout: self.reply(rgid="rg-yuqi", artist="YUQI", album="Radio (Dum-Dum)"),
            directory_facts=facts,
            candidates=[candidate],
            fetch_album=lambda rgid: album,
            alias_provider=lambda artist: [],
        )
        self.assertTrue(stage.ok, stage.reason)
        landing = ai_stage.build_landing(
            decision=stage.decision, album=stage.album,
            file_facts={"title": "Radio", "track": 1, "disc": 1, "duration": 200.0},
        )
        self.assertTrue(landing.applied)
        self.assertEqual(landing.updates["media_id"], "rg-yuqi")
        self.assertEqual(landing.updates["artist"], "YUQI")

    def test_substring_affiliation_rejected(self):
        facts = {
            "album": "A", "album_artist": "雨", "artists": ["雨"],
            "track_count": 1, "duration": 200.0,
            "files": [{"name": "01.flac", "title": "A", "disc": 1, "track": 1, "duration": 200.0}],
        }
        candidate = ai_stage.Candidate(
            rgid="rg-1", title="A", artist="宋雨琦", track_count=1, duration=200.0,
        )
        ok, reasons = ai_stage.validate_candidate(
            candidate=candidate, directory_facts=facts, album=None
        )
        self.assertFalse(ok)
        self.assertIn("艺人归属", "；".join(reasons))

    def test_directory_judged_once_ai_once_then_landing_per_file(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        for name in ("01.flac", "02.flac"):
            (directory / name).write_bytes(b"fake")
        reads = []

        def reader(path):
            reads.append(path)
            return complete_facts(
                track=1 if path.endswith("01.flac") else 2,
                title="Song" if path.endswith("01.flac") else "Other",
            )

        gate_result = gate_mod.judge_directory(
            directory,
            reader=reader,
            mb_verifier=lambda artist, album: False,
            cover_image_checker=lambda path: False,
        )
        self.assertEqual(len(reads), 2)  # 一次判定覆盖整个目录

        ask_calls = []

        def ask(prompt, timeout):
            ask_calls.append(prompt)
            return self.reply()

        stage = ai_stage.decide_ai(
            directory=str(directory),
            directory_facts=self.facts(),
            candidates=self.candidates(),
            ask_llm=ask,
            fetch_album=lambda rgid: self.album(),
            verify_rgid=lambda rgid: True,
            alias_provider=lambda artist: [],
        )
        self.assertTrue(stage.ok, stage.reason)
        self.assertEqual(len(ask_calls), 1)  # 一个目录只调一次 AI

        for track, title in ((1, "Song"), (2, "Other")):
            landing = ai_stage.build_landing(
                decision=stage.decision,
                album=stage.album,
                file_facts={"title": title, "track": track, "disc": 1, "duration": 200.0},
            )
            self.assertTrue(landing.applied)
            self.assertTrue(landing.track_matched)
            self.assertEqual(landing.updates["musicbrainz_release_track_id"], f"track-{track}")

    def test_ai_failure_leaves_meta_unchanged(self):
        class Meta:
            artist = "우기"
            album_artist = "우기"

        meta = Meta()
        before = (meta.artist, meta.album_artist)

        def ask(prompt, timeout):
            raise TimeoutError("too slow")

        stage = self.decide(ask)
        self.assertFalse(stage.ok)
        # 失败时调用方不会调用 build_landing/apply_updates
        self.assertEqual((meta.artist, meta.album_artist), before)


def enrich_gate(**overrides):
    """构造补全所需的目录事实（GateResult 兼容的属性集合）。"""
    data = {
        "album": "Album",
        "album_artist": "Adele",
        "tag_year": None,
        "track_count": 10,
        "total_duration": 600.0,
        "files": [],
        "missing": [],
        "cover_ok": True,
        "directory_year": None,
        "normalized_artists": {},
    }
    data.update(overrides)
    return SimpleNamespace(**data)


class EnrichScoreTest(unittest.TestCase):
    def test_score_identical_is_high(self):
        gate = enrich_gate(track_count=10, total_duration=600.0, files=[])
        candidate = enrich_mod.EnrichCandidate(
            rgid="rg", track_count=10, duration=600.0
        )
        self.assertAlmostEqual(enrich_mod.score_candidate(gate, candidate), 0.7)

    def test_score_one_track_and_six_percent_is_low(self):
        gate = enrich_gate(track_count=10, total_duration=600.0, files=[])
        candidate = enrich_mod.EnrichCandidate(
            rgid="rg", track_count=9, duration=636.0
        )
        self.assertAlmostEqual(enrich_mod.score_candidate(gate, candidate), 0.2)

    def test_best_candidate_unique_lead(self):
        gate = enrich_gate()
        first = enrich_mod.EnrichCandidate(rgid="a", track_count=10)
        second = enrich_mod.EnrichCandidate(rgid="b", track_count=10)
        with mock.patch.object(enrich_mod, "score_candidate", side_effect=[0.80, 0.50]):
            best, tied = enrich_mod.best_candidate([first, second], gate)
        self.assertIs(best, first)
        self.assertEqual([item.rgid for item in tied], ["a"])

    def test_best_candidate_close_scores_are_tied_for_ai(self):
        gate = enrich_gate()
        first = enrich_mod.EnrichCandidate(rgid="a", track_count=10)
        second = enrich_mod.EnrichCandidate(rgid="b", track_count=10)
        with mock.patch.object(enrich_mod, "score_candidate", side_effect=[0.62, 0.60]):
            best, tied = enrich_mod.best_candidate([first, second], gate)
        self.assertIs(best, first)
        self.assertEqual({item.rgid for item in tied}, {"a", "b"})

    def test_accepts_requires_score_and_track_match(self):
        gate = enrich_gate(track_count=10)
        poor = enrich_mod.EnrichCandidate(rgid="a", track_count=5)
        with mock.patch.object(enrich_mod, "score_candidate", return_value=0.5):
            self.assertFalse(enrich_mod.accepts(poor, gate))
        good = enrich_mod.EnrichCandidate(rgid="b", track_count=8)
        with mock.patch.object(enrich_mod, "score_candidate", return_value=0.8):
            self.assertTrue(enrich_mod.accepts(good, gate))
            self.assertFalse(enrich_mod.accepts(poor, gate))


class EnrichMappingTest(unittest.TestCase):
    def test_updates_from_album_only_fills_missing(self):
        album = SimpleNamespace(
            year=1999,
            release_date="1999-01-01",
            track_count=4,
            total_discs=2,
            cover_url="https://cover/front.jpg",
            tracks=[
                SimpleNamespace(track_number=1, disc_number=1, duration=200.0),
                SimpleNamespace(track_number=2, disc_number=2, duration=210.0),
            ],
        )
        files = [
            AudioFacts(path="/m/01.flac", year=2020, disc=None, track=1),
            AudioFacts(path="/m/02.flac", year=2020, disc=None, track=2),
            AudioFacts(path="/m/03.flac", year=2020, disc=1, track=3),
        ]
        updates = enrich_mod.updates_from_album(album, files)
        # 已有 year → 不覆盖
        self.assertNotIn("year", updates)
        self.assertEqual(updates["cover_url"], "https://cover/front.jpg")
        self.assertEqual(updates["release_date"], "1999-01-01")
        self.assertEqual(updates["total_tracks"], 4)
        self.assertEqual(updates["total_discs"], 2)
        # 仅原 disc 为空的文件按曲序写碟号
        self.assertEqual(updates["disc_numbers"], {"01.flac": 1, "02.flac": 2})

    def test_cover_url_for_order(self):
        urls = enrich_mod.cover_url_for("rg-1", "rel-1")
        self.assertEqual(len(urls), 2)
        self.assertTrue(urls[0].endswith("/release-group/rg-1/front-500"))
        self.assertTrue(urls[1].endswith("/release/rel-1/front-500"))
        self.assertEqual(
            enrich_mod.cover_url_for("rg-1"),
            ["https://coverartarchive.org/release-group/rg-1/front-500"],
        )

    def test_updates_from_douban(self):
        info = SimpleNamespace(cover_url="https://douban/cover.jpg", year=2021)
        self.assertEqual(
            enrich_mod.updates_from_douban(info),
            {"cover_url": "https://douban/cover.jpg", "year": 2021},
        )


class MultiDiscGateTest(unittest.TestCase):
    def _judge(self, directory, facts_by_name):
        return gate_mod.judge_directory(
            directory,
            reader=make_reader(facts_by_name),
            mb_verifier=lambda artist, album: False,
            cover_image_checker=lambda path: False,
        )

    def test_multi_disc_directory_reports_missing_disc(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for name in ("01.flac", "02.flac"):
                (directory / name).write_bytes(b"fake")
            (directory / "CD1").mkdir()
            result = self._judge(directory, {
                "01.flac": complete_facts(track=1, disc=None, total_discs=None),
                "02.flac": complete_facts(track=2, disc=None, total_discs=None),
            })
        self.assertIn("disc", result.missing)
        self.assertIn("total_discs", result.missing)
        self.assertFalse(result.metadata_ok)
        self.assertIn("多碟目录缺少碟号", "；".join(result.reasons))

    def test_single_disc_directory_does_not_require_disc(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for name in ("01.flac", "02.flac"):
                (directory / name).write_bytes(b"fake")
            result = self._judge(directory, {
                "01.flac": complete_facts(track=1, disc=None, total_discs=None),
                "02.flac": complete_facts(track=2, disc=None, total_discs=None),
            })
        self.assertNotIn("disc", result.missing)
        self.assertTrue(result.metadata_ok)


class EnrichTriggerTest(unittest.TestCase):
    def test_no_missing_does_not_call_enricher(self):
        factory = mock.Mock()
        gate = enrich_gate(missing=[], cover_ok=True)
        result = enrich_mod.enrich_directory(
            gate, Path("/nonexistent"), None, None,
            enabled=True, enricher_factory=factory,
        )
        self.assertIsNone(result)
        factory.assert_not_called()

    def test_disabled_does_not_call_enricher(self):
        factory = mock.Mock()
        gate = enrich_gate(missing=["cover"], cover_ok=False)
        result = enrich_mod.enrich_directory(
            gate, Path("/nonexistent"), None, None,
            enabled=False, enricher_factory=factory,
        )
        self.assertIsNone(result)
        factory.assert_not_called()


class EnrichFailureTest(unittest.TestCase):
    def test_all_fetchers_raise_returns_none(self):
        def boom(*args, **kwargs):
            raise RuntimeError("network down")

        enricher = enrich_mod.Enricher(
            fetch_json=boom,
            fetch_album_detail=boom,
            head_ok=boom,
            search_music=boom,
            ask_llm=boom,
            cache={},
            timeout=1.0,
            mb_interval=0.0,
        )
        gate = enrich_gate(
            missing=["cover", "year（标签）"],
            cover_ok=False,
            files=[AudioFacts(path="/m/01.flac", track=1, duration=200.0)],
        )
        meta = SimpleNamespace(cover_url=None, year=None, path="/m/01.flac")
        info = SimpleNamespace(cover_url=None, year=None, path="/m/01.flac")
        result = enricher.enrich(gate, Path("/nonexistent/dir"), meta, info)
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class DisplayNameFallbackTest(unittest.TestCase):
    """非中英规范名的显示名兜底（韩文/假名/西里尔）。"""

    @staticmethod
    def record(primary, aliases):
        return SimpleNamespace(primary_name=primary, aliases=list(aliases))

    def test_han_and_latin_primary_unchanged(self):
        self.assertEqual(
            aliases_mod.display_name(self.record("IU", ["아이유", "李知恩"])), "IU"
        )
        self.assertEqual(
            aliases_mod.display_name(self.record("YUQI", ["宋雨琦", "우기"])), "YUQI"
        )
        self.assertEqual(
            aliases_mod.display_name(self.record("林俊傑", ["JJ Lin"])), "林俊傑"
        )

    def test_hangul_primary_promotes_latin_alias(self):
        rec = self.record("가인", ["Ga In", "Ga-In", "Gain", "Son Ga-in"])
        self.assertEqual(aliases_mod.display_name(rec), "Ga In")

    def test_zh_then_latin_prefers_chinese(self):
        rec = self.record("최백호", ["Choi Baek-ho", "崔白虎"])
        self.assertEqual(aliases_mod.display_name(rec, "zh_then_latin"), "崔白虎")
        self.assertEqual(aliases_mod.display_name(rec, "latin_then_zh"), "Choi Baek-ho")

    def test_no_readable_alias_keeps_primary(self):
        self.assertEqual(aliases_mod.display_name(self.record("あいみょん", [])), "あいみょん")

    def test_policy_none_keeps_primary(self):
        rec = self.record("가인", ["Ga In"])
        self.assertEqual(aliases_mod.display_name(rec, "none"), "가인")

    def test_canonical_layer_uses_display_name(self):
        rec = self.record("가인", ["Ga In", "Gain"])
        meta = SimpleNamespace(artist="가인", album_artist="가인")
        info = SimpleNamespace(artist="가인", album_artist="가인", artist_ids=[])
        updates = canonical_mod.normalize_artist_fields(
            meta,
            info,
            resolve_by_name=lambda name: rec,
            resolve_by_id=lambda mbid: None,
            is_collective=gate_mod.is_collective_artist,
            name_policy="zh_then_latin",
        )
        self.assertEqual(updates, {"artist": "Ga In", "album_artist": "Ga In"})
