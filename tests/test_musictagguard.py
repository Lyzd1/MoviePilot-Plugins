# -*- coding: utf-8 -*-
"""MusicTagGuard 离线单元测试（不依赖运行中的 MoviePilot，不联网）。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins.v3" / "musictagguard"
sys.path.insert(0, str(PLUGIN_DIR))

import ai as ai_stage  # noqa: E402
import enrich as enrich_mod  # noqa: E402
import fingerprint as fingerprint_mod  # noqa: E402
import gate as gate_mod  # noqa: E402
import hostlog as hostlog_mod  # noqa: E402
import pending as pending_mod  # noqa: E402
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


class FingerprintTest(unittest.TestCase):
    def test_match(self):
        sources = {
            "_local_music_context": "def a(): pass",
            "_recognize_music_batch_file": "def b(): pass",
            "_finalize_music_group_context": "def c(): pass",
        }
        expected = {
            name: fingerprint_mod.sha256_source(source)
            for name, source in sources.items()
        }
        ok, actual, detail = fingerprint_mod.verify_fingerprints(expected, sources.get)
        self.assertTrue(ok, detail)
        self.assertEqual(actual["_local_music_context"], expected["_local_music_context"])
        self.assertEqual(len(fingerprint_mod.FINGERPRINT_NAMES), 3)
        self.assertIn("_finalize_music_group_context", fingerprint_mod.FINGERPRINT_NAMES)

    def test_mismatch(self):
        sources = {
            "_local_music_context": "def a(): pass",
            "_recognize_music_batch_file": "def changed(): pass",
            "_finalize_music_group_context": "def c(): pass",
        }
        expected = {
            "_local_music_context": fingerprint_mod.sha256_source("def a(): pass"),
            "_recognize_music_batch_file": fingerprint_mod.sha256_source("def b(): pass"),
            "_finalize_music_group_context": fingerprint_mod.sha256_source("def c(): pass"),
        }
        ok, _actual, detail = fingerprint_mod.verify_fingerprints(expected, sources.get)
        self.assertFalse(ok)
        self.assertIn("_recognize_music_batch_file", detail)

    def test_unverified_hash_is_skipped(self):
        expected = {
            "_local_music_context": fingerprint_mod.sha256_source("def a(): pass"),
            "_recognize_music_batch_file": fingerprint_mod.UNVERIFIED_HASH,
            "_finalize_music_group_context": fingerprint_mod.sha256_source("def c(): pass"),
        }
        sources = {
            "_local_music_context": "def a(): pass",
            "_recognize_music_batch_file": "def whatever(): pass",
            "_finalize_music_group_context": "def c(): pass",
        }
        ok, _actual, detail = fingerprint_mod.verify_fingerprints(expected, sources.get)
        self.assertTrue(ok, detail)
        self.assertIn("未生成指纹", detail)

    def test_shipped_fingerprint_file_is_complete(self):
        expected = fingerprint_mod.load_expected(PLUGIN_DIR / "source.sha256")
        self.assertEqual(set(expected), set(fingerprint_mod.FINGERPRINT_NAMES))
        for value in expected.values():
            # 允许字符串或（跨宿主小版本的）字符串数组
            values = value if isinstance(value, list) else [value]
            for item in values:
                self.assertRegex(item, r"^[0-9a-f]{64}$")


class HostFileLogPatchTest(unittest.TestCase):
    """宿主文件日志包装：只丢匹配文案的 INFO，其余透传且可还原。"""

    def setUp(self):
        self.calls = []
        calls = self.calls

        class FakeLoggerManager:
            @classmethod
            def _write_file_log(cls, level, message, logfile, exc_info=None):
                calls.append((level, message, logfile, exc_info))

        self.manager = FakeLoggerManager
        hostlog_mod.restore_file_log_filter(self.manager)

    def tearDown(self):
        hostlog_mod.restore_file_log_filter(self.manager)

    def install(self):
        self.assertTrue(hostlog_mod.install_file_log_filter(self.manager))

    def test_info_marker_is_dropped(self):
        self.install()
        self.manager._write_file_log(
            "INFO", f"{hostlog_mod.HOST_MUSIC_TAG_LOG_MARKER}：01.flac", "/tmp/a.log"
        )
        self.assertEqual(self.calls, [])

    def test_info_other_message_passes_through(self):
        self.install()
        self.manager._write_file_log("INFO", "其它音乐日志", "/tmp/a.log", exc_info=None)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][:3], ("INFO", "其它音乐日志", "/tmp/a.log"))

    def test_debug_marker_passes_through(self):
        self.install()
        marker = hostlog_mod.HOST_MUSIC_TAG_LOG_MARKER
        self.manager._write_file_log("DEBUG", f"{marker}：01.flac", "/tmp/a.log")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], "DEBUG")

    def test_install_is_idempotent(self):
        self.install()
        wrapped = self.manager.__dict__["_write_file_log"].__func__
        self.install()
        self.assertIs(self.manager.__dict__["_write_file_log"].__func__, wrapped)
        marker = hostlog_mod.HOST_MUSIC_TAG_LOG_MARKER
        self.manager._write_file_log("DEBUG", f"{marker}：01.flac", "/tmp/a.log")
        # 只调用一次原始函数，证明没有叠加包装。
        self.assertEqual(len(self.calls), 1)

    def test_restore_returns_original(self):
        self.install()
        self.assertTrue(hostlog_mod.restore_file_log_filter(self.manager))
        self.assertFalse(hostlog_mod.restore_file_log_filter(self.manager))
        marker = hostlog_mod.HOST_MUSIC_TAG_LOG_MARKER
        self.manager._write_file_log("INFO", f"{marker}：01.flac", "/tmp/a.log")
        self.assertEqual(len(self.calls), 1)

    def test_signature_mismatch_is_skipped(self):
        class BadLoggerManager:
            @classmethod
            def _write_file_log(cls, level, msg, path):
                raise AssertionError("不应被包装")

        self.assertFalse(hostlog_mod.install_file_log_filter(BadLoggerManager))
        self.assertNotIn(
            "__musictagguard_file_log__",
            vars(BadLoggerManager.__dict__["_write_file_log"].__func__),
        )


class GateFixture(unittest.TestCase):
    """判定测试的公共临时目录与注入器（不含用例）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        for name in ("01.flac", "02.flac"):
            (self.dir / name).write_bytes(b"fake")

    def tearDown(self):
        self.tmp.cleanup()

    def judge(self, facts_by_name, **kwargs):
        return gate_mod.judge_directory(
            self.dir,
            reader=make_reader(facts_by_name),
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

    def test_fail_when_title_missing(self):
        result = self.judge({
            "01.flac": complete_facts(track=1, title=None),
            "02.flac": complete_facts(track=2),
        })
        self.assertFalse(result.passed)
        self.assertFalse(result.metadata_ok)
        self.assertIn("track_metadata", result.missing)

    def test_fail_when_track_missing(self):
        result = self.judge({
            "01.flac": complete_facts(track=None),
            "02.flac": complete_facts(track=2),
        })
        self.assertFalse(result.passed)
        self.assertFalse(result.metadata_ok)
        self.assertIn("track_metadata", result.missing)

    def test_album_artist_falls_back_to_single_track_artist(self):
        # 宿主 _album_artist() 行为：整目录只有一个曲目艺人时用它充当专辑署名
        result = self.judge({
            "01.flac": complete_facts(track=1, album_artist=None),
            "02.flac": complete_facts(track=2, album_artist=None),
        })
        self.assertTrue(result.passed, result.summary())
        self.assertEqual(result.album_artist, "Adele")

    def test_album_artist_falls_back_to_common_credit(self):
        # 多艺人专辑：每首都由同一位艺人参与时，用这位共同艺人
        result = self.judge({
            "01.flac": complete_facts(track=1, album_artist=None, artists=["Adele"]),
            "02.flac": complete_facts(track=2, album_artist=None, artists=["Adele & Someone"]),
        })
        self.assertTrue(result.passed, result.summary())
        self.assertEqual(result.album_artist, "Adele")

    def test_fail_when_no_common_album_artist(self):
        # 每首艺人完全不同、没有共同艺人 → 仍然判缺失
        result = self.judge({
            "01.flac": complete_facts(track=1, album_artist=None, artists=["Alice"]),
            "02.flac": complete_facts(track=2, album_artist=None, artists=["Bob"]),
        })
        self.assertFalse(result.passed)
        self.assertIn("album_artist", result.missing)

    def test_album_artist_collective_not_used(self):
        # 群星不能被当成专辑艺术家
        result = self.judge({
            "01.flac": complete_facts(track=1, album_artist=None, artists=["群星"]),
            "02.flac": complete_facts(track=2, album_artist=None, artists=["群星"]),
        })
        self.assertFalse(result.passed)
        self.assertIn("album_artist", result.missing)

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
            cover_image_checker=lambda path: False,
        )
        self.assertFalse(result.metadata_ok)
        self.assertEqual(result.directory_year, 2023)

    def test_missing_artist_field_is_metadata_missing_without_mb(self):
        calls = []
        patcher = mock.patch.object(
            gate_mod, "_host_search_music_artist_aliases",
            lambda name: calls.append(name) or [],
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        result = self.judge({
            "01.flac": complete_facts(track=1, artists=[], album_artist=None),
            "02.flac": complete_facts(track=2, artists=[], album_artist=None),
        })
        self.assertFalse(result.passed)
        self.assertIn("artist", result.missing)
        self.assertIn("album_artist", result.missing)
        self.assertEqual(calls, [])

    def test_weird_script_artist_passes_without_querying_musicbrainz(self):
        calls = []
        patcher = mock.patch.object(
            gate_mod, "_host_search_music_artist_aliases",
            lambda name: calls.append(name) or [],
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        result = self.judge({
            "01.flac": complete_facts(track=1, artists=["우기"], album_artist="우기"),
            "02.flac": complete_facts(track=2, artists=["우기"], album_artist="우기"),
        })
        self.assertTrue(result.passed, result.summary())
        self.assertEqual(calls, [])

    def test_pure_kana_artist_passes(self):
        result = self.judge({
            "01.flac": complete_facts(track=1, artists=["あいみょん"], album_artist="あいみょん"),
            "02.flac": complete_facts(track=2, artists=["あいみょん"], album_artist="あいみょん"),
        })
        self.assertTrue(result.passed, result.summary())

    def test_dry_run_never_skips_local(self):
        failed = self.judge({
            "01.flac": complete_facts(track=1, has_cover=False, artists=["우기"], album_artist="우기"),
            "02.flac": complete_facts(track=2, has_cover=False),
        })
        self.assertFalse(failed.passed)
        self.assertEqual(gate_mod.decision_for_gate(failed, dry_run=True), "pass")
        self.assertEqual(gate_mod.decision_for_gate(failed, dry_run=False), "skip_local")


class GateCacheTest(GateFixture):
    def test_cache_key_changes_with_rules_version(self):
        before = gate_mod.gate_cache_key(self.dir)
        self.assertIn("rules=", before)
        self.assertIn(gate_mod.RULES_VERSION, before)
        with mock.patch.object(gate_mod, "RULES_VERSION", "next-rules"):
            after = gate_mod.gate_cache_key(self.dir)
        self.assertNotEqual(before, after)

    def test_cache_key_changes_with_directory_content(self):
        before = gate_mod.gate_cache_key(self.dir)
        (self.dir / "03.flac").write_bytes(b"new")
        self.assertNotEqual(before, gate_mod.gate_cache_key(self.dir))


class AITest(unittest.TestCase):
    def candidates(self):
        # 两个同分候选：预校验都通过、分差为 0，确保走 LLM 裁决路径
        # （单候选会被「唯一候选直接采用」短路，不再调用 AI）。
        return [
            ai_stage.Candidate(
                rgid="rg-1", title="Album", artist="Adele", year=2023,
                track_count=2, duration=400.0, source="test",
            ),
            ai_stage.Candidate(
                rgid="rg-2", title="Album", artist="Adele", year=2023,
                track_count=2, duration=400.0, source="test",
            ),
        ]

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
        self.assertEqual(ai_stage.search_queries("Radio (Dum-Dum)", "Radio", False), ["Radio (Dum-Dum)", "Radio", "Dum-Dum"])
        self.assertEqual(
            ai_stage.search_queries("Radio (Dum-Dum)", "Radio", True),
            ["Radio (Dum-Dum)", "Radio", "Dum-Dum"],
        )
        # 绝不拼接可疑艺人
        for query in ai_stage.search_queries("Radio (Dum-Dum)", "Radio", True):
            self.assertNotIn("우기", query)

    def test_single_candidate_skips_llm(self):
        calls = []
        result = ai_stage.decide_ai(
            directory="/x",
            directory_facts=self.facts(),
            candidates=self.candidates()[:1],
            ask_llm=lambda prompt, timeout: calls.append(prompt) or "{}",
            fetch_album=lambda rgid: self.album(),
        )
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(calls, [])
        self.assertEqual(result.decision.release_group_id, "rg-1")

    def test_leading_candidate_skips_llm(self):
        strong = ai_stage.Candidate(
            rgid="rg-1", title="Album", artist="Adele", year=2023,
            track_count=2, duration=400.0,
        )
        weak = ai_stage.Candidate(
            rgid="rg-2", title="Unrelated", artist="Adele", year=2010,
            track_count=2, duration=400.0,
        )
        calls = []
        result = ai_stage.decide_ai(
            directory="/x",
            directory_facts=self.facts(),
            candidates=[weak, strong],
            ask_llm=lambda prompt, timeout: calls.append(prompt) or "{}",
            fetch_album=lambda rgid: self.album(),
        )
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(calls, [])
        self.assertEqual(result.decision.release_group_id, "rg-1")

    def test_ambiguous_candidates_ask_llm(self):
        calls = []
        result = ai_stage.decide_ai(
            directory="/x",
            directory_facts=self.facts(),
            candidates=self.candidates(),
            ask_llm=lambda prompt, timeout: calls.append(prompt) or (
                '{"decision": "apply", "release_group_id": "rg-1", "confidence": 0.9, "reason": "x"}'
            ),
            fetch_album=lambda rgid: self.album(),
        )
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(len(calls), 1)

    def test_unique_candidate_reason_maps_to_direct_pick(self):
        result = ai_stage.decide_ai(
            directory="/x",
            directory_facts=self.facts(),
            candidates=self.candidates()[:1],
            ask_llm=lambda prompt, timeout: "{}",
            fetch_album=lambda rgid: self.album(),
        )
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(ai_stage.adopt_kind(result.reason), ("直采", "候选直采"))

    def test_unique_candidate_reports_candidate_stats_but_stays_direct_pick(self):
        # 模拟 IU《LILAC》：6 个候选里预校验淘汰 5 个，只剩唯一候选直采
        bad = [
            ai_stage.Candidate(
                rgid=f"bad-{index}", title="Other", artist="Nobody", year=1999,
                track_count=9, duration=1234.0, source="test",
            )
            for index in range(5)
        ]
        result = ai_stage.decide_ai(
            directory="/x",
            directory_facts=self.facts(),
            candidates=bad + self.candidates()[:1],
            ask_llm=lambda prompt, timeout: "{}",
            fetch_album=lambda rgid: self.album(),
        )
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.candidate_total, 6)
        self.assertEqual(result.candidate_valid, 1)
        self.assertEqual(ai_stage.adopt_kind(result.reason), ("直采", "候选直采"))

    def test_detail_shows_ai_cleanup_and_candidate_count(self):
        landing = ai_stage.Landing(
            path="C",
            applied=True,
            reason="写入 MusicBrainz 身份并对齐曲目",
            confidence=1.0,
            adopt_reason="唯一候选，直接采用",
            candidate_total=6,
            candidate_valid=1,
            hint_album="LILAC",
            hint_artist="IU",
        )
        detail = ai_stage.format_landing_detail(landing, "rg-1")
        self.assertIn("唯一候选，直接采用", detail)
        self.assertIn("AI 清洗「LILAC / IU」后检索 6 个，校验后剩 1 个", detail)
        self.assertNotIn("\n", detail)

    def test_detail_without_cleanup_has_no_ai_cleanup_wording(self):
        landing = ai_stage.Landing(
            path="C",
            applied=True,
            reason="写入 MusicBrainz 身份并对齐曲目",
            confidence=1.0,
            adopt_reason="唯一候选，直接采用",
            candidate_total=3,
            candidate_valid=1,
        )
        detail = ai_stage.format_landing_detail(landing, "rg-1")
        self.assertNotIn("AI 清洗", detail)
        self.assertIn("检索 3 个，校验后剩 1 个", detail)

    def test_detail_with_empty_stats_adds_nothing(self):
        landing = ai_stage.Landing(path="C", applied=True, reason="落地", confidence=1.0)
        detail = ai_stage.format_landing_detail(landing, "rg-1")
        self.assertNotIn("AI 清洗", detail)
        self.assertNotIn("检索", detail)
        self.assertNotIn("校验后剩", detail)
        self.assertEqual(ai_stage.format_candidate_trace(candidate_total=0), "")

    def test_leading_candidate_reason_maps_to_direct_pick(self):
        strong = ai_stage.Candidate(
            rgid="rg-1", title="Album", artist="Adele", year=2023,
            track_count=2, duration=400.0,
        )
        weak = ai_stage.Candidate(
            rgid="rg-2", title="Unrelated", artist="Adele", year=2010,
            track_count=2, duration=400.0,
        )
        result = ai_stage.decide_ai(
            directory="/x",
            directory_facts=self.facts(),
            candidates=[weak, strong],
            ask_llm=lambda prompt, timeout: "{}",
            fetch_album=lambda rgid: self.album(),
        )
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(ai_stage.adopt_kind(result.reason), ("直采", "候选直采"))

    def test_llm_reason_maps_to_ai_pick(self):
        result = self.decide(lambda prompt, timeout: self.reply("apply", rgid="rg-1"))
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(ai_stage.adopt_kind(result.reason), ("AI采集", "AI 采集"))

    def test_no_detail_keeps_album_fields_for_landing(self):
        result = ai_stage.decide_ai(
            directory="/x",
            directory_facts=self.facts(),
            candidates=self.candidates()[:1],
            ask_llm=lambda prompt, timeout: "{}",
            fetch_album=lambda rgid: None,
        )
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.decision.album, "Album")
        self.assertEqual(result.decision.artist, "Adele")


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


class AdoptKindTest(unittest.TestCase):
    def test_unique_candidate_reason_is_direct_pick(self):
        self.assertEqual(
            ai_stage.adopt_kind("唯一候选，直接采用"), ("直采", "候选直采")
        )

    def test_leading_score_reason_is_direct_pick(self):
        self.assertEqual(
            ai_stage.adopt_kind("分数领先直接采用（100 vs 70）"),
            ("直采", "候选直采"),
        )

    def test_llm_reason_is_ai_pick(self):
        self.assertEqual(
            ai_stage.adopt_kind("AI 采纳 b3b8..."), ("AI采集", "AI 采集")
        )

    def test_empty_reason_falls_back_to_ai_pick(self):
        self.assertEqual(ai_stage.adopt_kind(""), ("AI采集", "AI 采集"))
        self.assertEqual(ai_stage.adopt_kind("   "), ("AI采集", "AI 采集"))

    def test_hinted_path_is_ai_pick(self):
        # AI 清洗查询词后再检索并采用：即使最终只有唯一候选，也归为 AI采集
        self.assertEqual(
            ai_stage.adopt_kind("唯一候选，直接采用", hinted=True),
            ("AI采集", "AI 采集"),
        )
        self.assertEqual(
            ai_stage.adopt_kind("分数领先直接采用（100 vs 70）", hinted=True),
            ("AI采集", "AI 采集"),
        )

    def test_empty_state_has_ai_pick_count(self):
        # 主模块依赖宿主，离线用 AST 校验 _empty_state 的字典键，防止重启/清除后归零
        import ast

        source = (PLUGIN_DIR / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        func = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_empty_state"
        )
        returns = [node for node in ast.walk(func) if isinstance(node, ast.Return)]
        self.assertTrue(returns, "_empty_state 应有 return")
        dict_node = returns[0].value
        self.assertIsInstance(dict_node, ast.Dict)
        keys = {
            item.value
            for item in dict_node.keys
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        }
        self.assertIn("ai_pick_count", keys)
        self.assertIn("auto_pick_count", keys)
        self.assertIn("ai_failed", keys)

    def test_landing_adopt_reason_defaults_empty(self):
        landing = ai_stage.Landing()
        self.assertEqual(landing.adopt_reason, "")
        # 新增字段不得改变既有默认值
        self.assertEqual(landing.path, "")
        self.assertFalse(landing.applied)
        self.assertEqual(landing.reason, "")
        self.assertEqual(landing.confidence, 0.0)
        self.assertEqual(landing.updates, {})
        self.assertEqual(landing.evidence, "")


class AIInfoLandingTest(unittest.TestCase):
    def test_landing_writes_artist_ids(self):
        album = ai_stage.AlbumDetail(
            rgid="rg-yuqi", title="Radio (Dum-Dum)", artist="YUQI", artist_ids=["mb-yuqi"],
            album_artist="YUQI", year=2025, track_count=1, duration=200.0,
            tracks=[ai_stage.AlbumTrack(
                title="Radio", artist="YUQI", artist_ids=["mb-yuqi"],
                disc_number=1, track_number=1, duration=200.0,
            )],
        )
        decision = ai_stage.AIDecision(
            decision="apply", release_group_id="rg-yuqi", artist="YUQI",
            album_artist="YUQI", album="Radio (Dum-Dum)", year=2025, confidence=0.95,
        )
        landing = ai_stage.build_landing(
            decision=decision, album=album,
            file_facts={"title": "Radio", "track": 1, "disc": 1, "duration": 200.0},
        )
        self.assertTrue(landing.applied)
        self.assertEqual(landing.updates["artist_ids"], ["mb-yuqi"])
        self.assertEqual(landing.updates["album_artist"], "YUQI")
        self.assertEqual(landing.updates["artist"], "YUQI")

    def test_land_updates_rebuilds_missing_info(self):
        class Meta:
            album = "Radio (Dum-Dum)"
            album_artist = "우기 ((여자)아이들)"
            artist = "우기"
            artists = ["우기"]
            year = 2025
            media_id = None
            media_source = None

        class Info:
            def __init__(self):
                self.album = "Radio (Dum-Dum)"
                self.album_artist = "우기 ((여자)아이들)"
                self.artist = "우기"
                self.artists = ["우기"]
                self.artist_ids = []
                self.year = 2025
                self.media_id = None
                self.media_source = None
                self.raw_data = {}

        meta = Meta()
        updates = {
            "album": "Radio (Dum-Dum)",
            "album_artist": "YUQI",
            "artist": "YUQI",
            "artist_ids": ["mb-yuqi"],
            "year": 2025,
            "media_source": "musicbrainz",
            "media_id": "rg-yuqi",
        }
        built = []

        def factory(value):
            built.append(value)
            info = Info()
            # 模拟宿主从修正后的 meta 重建 info
            for name in ("album", "album_artist", "artist", "year"):
                setattr(info, name, getattr(value, name))
            return info

        returned_meta, info = ai_stage.land_updates(meta, None, updates, info_factory=factory)
        self.assertIs(returned_meta, meta)
        self.assertEqual(built, [meta])
        self.assertIsNotNone(info)
        self.assertEqual(info.album_artist, "YUQI")
        self.assertEqual(info.artist, "YUQI")
        self.assertEqual(info.artists, ["YUQI"])
        self.assertEqual(info.artist_ids, ["mb-yuqi"])
        self.assertEqual(info.media_id, "rg-yuqi")
        self.assertEqual(info.media_source, "musicbrainz")

    def test_land_updates_keeps_existing_info(self):
        meta = SimpleNamespace(album="A", album_artist="old", artist="old", artists=["old"])
        info = SimpleNamespace(album="A", album_artist="old", artist="old", artists=["old"],
                               artist_ids=[], raw_data={})
        factory = mock.Mock(side_effect=AssertionError("不应重建 info"))
        ai_stage.land_updates(
            meta, info,
            {"artist": "new", "album_artist": "new", "artist_ids": ["id-1"]},
            info_factory=factory,
        )
        factory.assert_not_called()
        self.assertEqual(info.album_artist, "new")
        self.assertEqual(info.artists, ["new"])
        self.assertEqual(info.artist_ids, ["id-1"])


class PendingStoreTest(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.store = pending_mod.PendingStore(
            ttl=600.0, limit=8, clock=lambda: self.now[0], thread_id=lambda: 1,
        )

    def test_take_pops_on_success(self):
        self.store.remember("item", "/music/a/01.flac", {"directory": "/music/a"})
        record = self.store.take("item", "/music/a/01.flac")
        self.assertEqual(record["directory"], "/music/a")
        self.assertIsNone(self.store.take("item", "/music/a/01.flac"))
        self.assertEqual(len(self.store), 0)

    def test_timeout_invalidates(self):
        self.store.remember("item", "/music/a/01.flac", {"directory": "/music/a"})
        self.now[0] += 601
        self.assertIsNone(self.store.take("item", "/music/a/01.flac"))

    def test_not_reused_across_files(self):
        self.store.remember("item", "/music/a/01.flac", {"directory": "/music/a"})
        self.assertIsNone(self.store.take("item", "/music/a/02.flac"))
        # 原记录仍在，仍只供原文件使用
        self.assertIsNotNone(self.store.take("item", "/music/a/01.flac"))

    def test_discard_clears(self):
        self.store.remember("item", "/music/a/01.flac", {"directory": "/music/a"})
        self.store.discard("item", "/music/a/01.flac")
        self.assertIsNone(self.store.take("item", "/music/a/01.flac"))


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


class CoverFillTest(unittest.TestCase):
    """收口补封面纯逻辑：只补空值、只按 MB 身份、纯拼接。"""

    def test_fills_empty_cover_from_release_group_id(self):
        info = SimpleNamespace(
            cover_url=None,
            musicbrainz_release_group_id="rg-1",
            media_source="vb",
            media_id="other",
        )
        url = enrich_mod.fill_cover_url(info)
        self.assertEqual(url, "https://coverartarchive.org/release-group/rg-1/front-500")
        self.assertEqual(info.cover_url, url)

    def test_blank_cover_is_treated_as_empty(self):
        info = SimpleNamespace(
            cover_url="   ",
            musicbrainz_release_group_id="rg-2",
            media_source=None,
            media_id=None,
        )
        self.assertEqual(
            enrich_mod.fill_cover_url(info),
            "https://coverartarchive.org/release-group/rg-2/front-500",
        )

    def test_existing_cover_is_never_overwritten(self):
        info = SimpleNamespace(
            cover_url="https://douban/cover.jpg",
            musicbrainz_release_group_id="rg-1",
            media_source="musicbrainz",
            media_id="rg-1",
        )
        self.assertIsNone(enrich_mod.fill_cover_url(info))
        self.assertEqual(info.cover_url, "https://douban/cover.jpg")

    def test_no_identity_leaves_cover_untouched(self):
        info = SimpleNamespace(
            cover_url=None,
            musicbrainz_release_group_id=None,
            media_source=None,
            media_id=None,
        )
        self.assertIsNone(enrich_mod.fill_cover_url(info))
        self.assertIsNone(info.cover_url)

    def test_media_id_used_when_source_is_musicbrainz_string(self):
        info = SimpleNamespace(
            cover_url=None,
            musicbrainz_release_group_id=None,
            media_source="musicbrainz",
            media_id="rg-str",
        )
        self.assertEqual(
            enrich_mod.fill_cover_url(info),
            "https://coverartarchive.org/release-group/rg-str/front-500",
        )

    def test_media_id_used_when_source_is_musicbrainz_enum(self):
        class FakeMediaSource:
            value = "musicbrainz"
            name = "MusicBrainz"

            def __str__(self):
                return "MediaSource.MusicBrainz"

        info = SimpleNamespace(
            cover_url=None,
            musicbrainz_release_group_id=None,
            media_source=FakeMediaSource(),
            media_id="rg-enum",
        )
        self.assertEqual(
            enrich_mod.fill_cover_url(info),
            "https://coverartarchive.org/release-group/rg-enum/front-500",
        )

    def test_media_id_ignored_for_non_musicbrainz_source(self):
        info = SimpleNamespace(
            cover_url=None,
            musicbrainz_release_group_id=None,
            media_source="doubanmusic",
            media_id="12345",
        )
        self.assertIsNone(enrich_mod.fill_cover_url(info))
        self.assertIsNone(info.cover_url)

    def test_proxy_base_is_respected(self):
        info = SimpleNamespace(
            cover_url=None,
            musicbrainz_release_group_id="rg-3",
            media_source=None,
            media_id=None,
        )
        url = enrich_mod.fill_cover_url(info, "http://proxy.local/covers/")
        self.assertEqual(url, "http://proxy.local/covers/release-group/rg-3/front-500")


class MultiDiscGateTest(unittest.TestCase):
    def _judge(self, directory, facts_by_name):
        return gate_mod.judge_directory(
            directory,
            reader=make_reader(facts_by_name),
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


class EnrichCoverTest(unittest.TestCase):
    def test_pick_cover_returns_first_non_empty_without_probe(self):
        enricher = enrich_mod.Enricher(cache={})
        self.assertEqual(
            enricher._pick_cover(["", "https://cover/a.jpg", "https://cover/b.jpg"]),
            "https://cover/a.jpg",
        )
        self.assertIsNone(enricher._pick_cover([]))
        self.assertIsNone(enricher._pick_cover(["", None]))

    def test_identity_cover_written_without_network(self):
        fetch = mock.Mock(side_effect=AssertionError("不应发起网络请求"))
        enricher = enrich_mod.Enricher(
            fetch_json=fetch,
            fetch_album_detail=lambda rgid: None,
            cache={},
            timeout=1.0,
            mb_interval=0.0,
        )
        gate = enrich_gate(missing=["cover"], cover_ok=False)
        meta = SimpleNamespace(cover_url=None, year=None)
        info = SimpleNamespace(
            musicbrainz_release_group_id="rg-1",
            media_source="musicbrainz",
            cover_url=None,
            year=None,
        )
        result = enricher.enrich(gate, Path("/nonexistent/dir"), meta, info)
        self.assertIsNotNone(result)
        self.assertTrue(
            result.updates["cover_url"].endswith("/release-group/rg-1/front-500")
        )
        fetch.assert_not_called()


class EnrichFailureTest(unittest.TestCase):
    def test_all_fetchers_raise_returns_none(self):
        def boom(*args, **kwargs):
            raise RuntimeError("network down")

        enricher = enrich_mod.Enricher(
            fetch_json=boom,
            fetch_album_detail=boom,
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


# --------------------------------------------------------------------------- #
# 钩子模式（MusicIdentityResolve，B 模式）
# --------------------------------------------------------------------------- #
PLUGIN_PARENT = str(PLUGIN_DIR.parent)
if PLUGIN_PARENT not in sys.path:
    sys.path.insert(0, PLUGIN_PARENT)

VALID_RGID = "8f3a2b1c-4d5e-6f70-8a9b-0c1d2e3f4a5b"


def _install_host_stubs():
    """注入最小宿主模块桩，供离线导入插件主模块（不联网、不起 MP）。

    其它测试文件可能已提前 setdefault 了部分 ``app.*`` 桩，这里按缺失补齐，
    不覆盖已有模块，避免测试顺序影响。
    """
    import logging as _logging
    import types

    def ensure(name):
        module = sys.modules.get(name)
        if module is None:
            module = types.ModuleType(name)
            sys.modules[name] = module
        if not hasattr(module, "__path__"):
            module.__path__ = []
        return module

    for package in ("app", "app.sdk", "app.schemas", "app.chain",
                    "app.chain.transfer"):
        ensure(package)

    sdk_logging = ensure("app.sdk.logging")
    if not hasattr(sdk_logging, "logger"):
        sdk_logging.logger = _logging.getLogger("musictagguard.test")

    sdk_plugin = ensure("app.sdk.plugin")
    if not hasattr(sdk_plugin, "_PluginBase"):
        class _StubPluginBase:
            def __init__(self):
                pass

            def get_data(self, key, default=None):
                return None

            def save_data(self, key, value):
                return None

            def post_message(self, **kwargs):
                return None

        sdk_plugin._PluginBase = _StubPluginBase

    schemas_types = ensure("app.schemas.types")
    if not hasattr(schemas_types, "ChainEventType"):
        class ChainEventType:
            MusicIdentityResolve = "music.identity.resolve"

        schemas_types.ChainEventType = ChainEventType
    if not hasattr(schemas_types, "NotificationType"):
        class NotificationType:
            Plugin = "Plugin"

        schemas_types.NotificationType = NotificationType

    sdk_events = ensure("app.sdk.events")
    if not hasattr(sdk_events, "eventmanager"):
        class Event:
            def __init__(self, event_type=None, event_data=None):
                self.event_type = event_type
                self.event_data = event_data or {}

        class _StubEventManager:
            def __init__(self):
                self.registered = []

            def register(self, etype):
                def decorator(func):
                    self.registered.append((etype, func))
                    return func

                return decorator

            def remove_event_listener(self, etype, func):
                self.registered = [
                    item for item in self.registered if item[1] != func
                ]

        sdk_events.Event = Event
        sdk_events.eventmanager = _StubEventManager()

    music = ensure("app.chain.transfer.music")
    if not hasattr(music, "_musictagguard_active"):
        music._musictagguard_active = None


def load_plugin_module():
    """导入 musictagguard 包（仅第一次真正执行，之后复用缓存）。"""
    _install_host_stubs()
    import musictagguard  # noqa: E402

    return musictagguard


class HookModeHandlerTest(unittest.TestCase):
    """on_music_identity_resolve：只回 ID、失败不改事件。"""

    @classmethod
    def setUpClass(cls):
        cls.plugin = load_plugin_module()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.file = self.directory / "01.flac"
        self.file.write_bytes(b"fake")
        self.guard = self.plugin.MusicTagGuard()
        self.guard._enabled = True
        self.guard._dry_run = False
        self.guard._judge_cached = mock.Mock(return_value=SimpleNamespace(passed=False))
        self.guard._run_ai_landing = mock.Mock()
        self.guard._record = mock.Mock()
        self.guard._log_dir_once = mock.Mock()
        self.data = SimpleNamespace(
            directory=str(self.directory),
            path=str(self.file),
            release_group_id=None,
            release_id=None,
            source="未知插件",
        )
        self.event = SimpleNamespace(event_data=self.data)

    @staticmethod
    def landing(updates=None, confidence=0.9, applied=True):
        updates = updates if updates is not None else {
            "musicbrainz_release_group_id": VALID_RGID,
            "media_id": VALID_RGID,
        }
        return SimpleNamespace(applied=applied, updates=updates, confidence=confidence)

    def test_disabled_returns_without_side_effects(self):
        self.guard._enabled = False
        self.guard.on_music_identity_resolve(self.event)
        self.assertIsNone(self.data.release_group_id)
        self.guard._judge_cached.assert_not_called()
        self.guard._run_ai_landing.assert_not_called()

    def test_missing_directory_returns(self):
        self.data.directory = None
        self.guard.on_music_identity_resolve(self.event)
        self.guard._judge_cached.assert_not_called()
        self.guard._run_ai_landing.assert_not_called()

    def test_missing_event_data_returns(self):
        self.guard.on_music_identity_resolve(SimpleNamespace(event_data=None))
        self.guard._judge_cached.assert_not_called()

    def test_gate_pass_skips_ai(self):
        self.guard._judge_cached.return_value = SimpleNamespace(passed=True)
        self.guard.on_music_identity_resolve(self.event)
        self.guard._run_ai_landing.assert_not_called()
        self.assertIsNone(self.data.release_group_id)

    def test_ai_disabled_skips_ai_stage(self):
        self.guard._ai_enabled = False
        self.guard.on_music_identity_resolve(self.event)
        self.guard._run_ai_landing.assert_not_called()
        self.assertIsNone(self.data.release_group_id)
        self.assertEqual(self.guard._record.call_args.args[1], "钩子未命中")

    def test_valid_rgid_is_written(self):
        self.guard._run_ai_landing.return_value = (self.landing(), "")
        self.guard.on_music_identity_resolve(self.event)
        self.assertEqual(self.data.release_group_id, VALID_RGID)
        self.assertEqual(self.data.source, "musictagguard")
        self.assertIsNone(self.data.release_id)
        self.guard._record.assert_called_once()
        self.assertEqual(self.guard._record.call_args.args[1], "钩子身份")

    def test_valid_rgid_writes_album_mediainfo(self):
        updates = {
            "album": "Album X",
            "album_artist": "Artist A",
            "artist": "Artist A",
            "year": 2024,
            "musicbrainz_release_group_id": VALID_RGID,
            "media_id": VALID_RGID,
            "cover_url": "https://example.com/cover.jpg",
        }
        self.guard._run_ai_landing.return_value = (self.landing(updates), "")
        self.guard.on_music_identity_resolve(self.event)
        info = self.data.mediainfo
        self.assertEqual(info["album"], "Album X")
        self.assertEqual(info["album_artist"], "Artist A")
        self.assertEqual(info["artists"], ["Artist A"])
        self.assertEqual(info["year"], 2024)
        self.assertEqual(info["media_source"], "musicbrainz")
        self.assertEqual(info["media_id"], VALID_RGID)
        self.assertEqual(info["music_type"], "album")
        self.assertEqual(info["musicbrainz_release_group_id"], VALID_RGID)
        self.assertEqual(info["cover_url"], "https://example.com/cover.jpg")

    def test_missing_fields_omitted_from_mediainfo(self):
        self.guard._run_ai_landing.return_value = (self.landing(), "")
        self.guard.on_music_identity_resolve(self.event)
        info = self.data.mediainfo
        self.assertNotIn("album", info)
        self.assertNotIn("album_artist", info)
        self.assertNotIn("artists", info)
        self.assertNotIn("year", info)
        self.assertNotIn("cover_url", info)
        self.assertIsNone(info.get("album"))
        for value in info.values():
            self.assertIsNotNone(value)
        self.assertEqual(info["media_id"], VALID_RGID)
        self.assertEqual(info["media_source"], "musicbrainz")
        self.assertEqual(info["music_type"], "album")

    def test_mediainfo_exception_keeps_rgid(self):
        self.data.mediainfo = None
        self.guard._hook_mediainfo = mock.Mock(side_effect=RuntimeError("boom"))
        self.guard._run_ai_landing.return_value = (self.landing(), "")
        self.guard.on_music_identity_resolve(self.event)  # 不应抛出
        self.assertEqual(self.data.release_group_id, VALID_RGID)
        self.assertIsNone(self.data.mediainfo)
        self.guard._record.assert_called_once()
        self.assertEqual(self.guard._record.call_args.args[1], "钩子身份")

    def test_invalid_rgid_is_not_written(self):
        self.guard._run_ai_landing.return_value = (
            self.landing({"media_id": "not-a-uuid"}), ""
        )
        self.guard.on_music_identity_resolve(self.event)
        self.assertIsNone(self.data.release_group_id)
        self.assertEqual(self.data.source, "未知插件")
        self.assertEqual(self.guard._record.call_args.args[1], "钩子未命中")

    def test_missing_landing_is_not_written(self):
        self.guard._run_ai_landing.return_value = (None, "AI 超时，已放行")
        self.guard.on_music_identity_resolve(self.event)
        self.assertIsNone(self.data.release_group_id)
        self.assertEqual(self.guard._record.call_args.args[1], "钩子未命中")

    def test_ai_exception_is_swallowed(self):
        self.guard._run_ai_landing.side_effect = RuntimeError("boom")
        self.guard.on_music_identity_resolve(self.event)  # 不应抛出
        self.assertIsNone(self.data.release_group_id)
        self.guard._record.assert_not_called()

    def test_ai_decision_cached_per_directory(self):
        """同一目录多文件触发时只调用一次 AI（复用 _ai_cache）。"""
        guard = self.plugin.MusicTagGuard()
        pending = {
            "gate": SimpleNamespace(),
            "directory": self.directory,
            "file_path": str(self.file),
        }
        stage = SimpleNamespace(ok=False, decision=None, reason="无候选", eliminated=[])
        guard._directory_facts = mock.Mock(return_value={})
        guard._collect_candidates = mock.Mock(return_value=([], None))
        with mock.patch.object(
            self.plugin.ai_stage, "decide_ai", return_value=stage
        ) as decide:
            self.assertEqual(guard._run_ai_landing(pending, None, None), (None, "无候选"))
            self.assertEqual(guard._run_ai_landing(pending, None, None), (None, "无候选"))
        decide.assert_called_once()


class HookModeInstallTest(unittest.TestCase):
    """HOOK_MODE 决定 init_plugin 注册钩子还是安装补丁。"""

    @classmethod
    def setUpClass(cls):
        cls.plugin = load_plugin_module()

    def make_guard(self):
        guard = self.plugin.MusicTagGuard()
        guard._install_patch = mock.Mock(return_value=True)
        guard._install_host_log_filter = mock.Mock()
        guard._start_watchdog = mock.Mock()
        return guard

    def test_hook_mode_registers_handler_and_skips_patch(self):
        guard = self.make_guard()
        register = mock.Mock(return_value=lambda func: func)
        eventmanager = mock.Mock()
        eventmanager.register = register
        with mock.patch.object(self.plugin, "HOOK_MODE", True), \
                mock.patch.object(self.plugin, "_MUSIC_IDENTITY_EVENT", "hook-event"), \
                mock.patch.object(self.plugin, "eventmanager", eventmanager):
            guard.init_plugin({"enabled": True})
        guard._install_patch.assert_not_called()
        register.assert_called_once_with("hook-event")
        self.assertTrue(guard._hook_mode)
        self.assertTrue(guard._patch_active)

    def test_no_hook_mode_still_installs_patch(self):
        guard = self.make_guard()
        with mock.patch.object(self.plugin, "HOOK_MODE", False):
            guard.init_plugin({"enabled": True})
        guard._install_patch.assert_called_once_with()
        self.assertFalse(guard._hook_mode)
        self.assertTrue(guard._patch_active)


if __name__ == "__main__":
    unittest.main(verbosity=2)
