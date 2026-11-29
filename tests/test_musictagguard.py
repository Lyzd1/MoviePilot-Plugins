# -*- coding: utf-8 -*-
"""MusicTagGuard 离线单元测试（不依赖运行中的 MoviePilot）。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins.v3" / "musictagguard"
sys.path.insert(0, str(PLUGIN_DIR))

import ai as ai_stage  # noqa: E402
import fingerprint as fingerprint_mod  # noqa: E402
import gate as gate_mod  # noqa: E402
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
        expected = {
            "_local_music_context": fingerprint_mod.sha256_source("def a(): pass"),
            "_recognize_music_batch_file": fingerprint_mod.sha256_source("def b(): pass"),
        }
        sources = {"_local_music_context": "def a(): pass", "_recognize_music_batch_file": "def b(): pass"}
        ok, actual, detail = fingerprint_mod.verify_fingerprints(expected, sources.get)
        self.assertTrue(ok, detail)
        self.assertEqual(actual["_local_music_context"], expected["_local_music_context"])

    def test_mismatch(self):
        expected = {
            "_local_music_context": fingerprint_mod.sha256_source("def a(): pass"),
            "_recognize_music_batch_file": fingerprint_mod.sha256_source("def b(): pass"),
        }
        sources = {"_local_music_context": "def a(): pass", "_recognize_music_batch_file": "def changed(): pass"}
        ok, _actual, detail = fingerprint_mod.verify_fingerprints(expected, sources.get)
        self.assertFalse(ok)
        self.assertIn("_recognize_music_batch_file", detail)

    def test_shipped_fingerprint_file_is_complete(self):
        expected = fingerprint_mod.load_expected(PLUGIN_DIR / "source.sha256")
        self.assertEqual(set(expected), set(fingerprint_mod.FINGERPRINT_NAMES))
        for value in expected.values():
            self.assertRegex(value, r"^[0-9a-f]{64}$")


class GateTest(unittest.TestCase):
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
            mb_verifier=kwargs.pop("mb_verifier", lambda artist, album: False),
            cover_image_checker=kwargs.pop("cover_image_checker", lambda path: False),
            **kwargs,
        )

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

    def test_dry_run_never_skips_local(self):
        failed = self.judge({
            "01.flac": complete_facts(track=1, has_cover=False, artists=["우기"], album_artist="우기"),
            "02.flac": complete_facts(track=2, has_cover=False),
        })
        self.assertFalse(failed.passed)
        self.assertEqual(gate_mod.decision_for_gate(failed, dry_run=True), "pass")
        self.assertEqual(gate_mod.decision_for_gate(failed, dry_run=False), "skip_local")


class AITest(unittest.TestCase):
    def candidates(self):
        return [ai_stage.Candidate(
            rgid="rg-1", title="Album", artist="Adele", year=2023,
            track_count=2, duration=400.0, source="test",
        )]

    def facts(self, track=1, title="Song"):
        return {
            "album": "Album", "album_artist": "Adele", "year": 2023,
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
            directory_facts=self.facts(),
            candidates=kwargs.pop("candidates", self.candidates()),
            ask_llm=ask_llm,
            fetch_album=kwargs.pop("fetch_album", lambda rgid: self.album()),
            verify_rgid=kwargs.pop("verify_rgid", lambda rgid: True),
            timeout=kwargs.pop("timeout", 30),
            min_confidence=kwargs.pop("min_confidence", 0.75),
        )

    @staticmethod
    def reply(decision="apply", confidence=0.9, rgid="rg-1"):
        return json.dumps({
            "decision": decision,
            "release_group_id": rgid,
            "artist": "Adele",
            "album_artist": "Adele",
            "album": "Album",
            "year": 2023,
            "confidence": confidence,
            "reason": "test",
        })

    def test_ai_timeout_releases_without_updates(self):
        def ask(prompt, timeout):
            raise TimeoutError("too slow")

        stage = self.decide(ask)
        self.assertFalse(stage.ok)
        self.assertIn("超时", stage.reason)

    def test_ai_exception_releases_without_updates(self):
        def ask(prompt, timeout):
            raise RuntimeError("boom")

        stage = self.decide(ask)
        self.assertFalse(stage.ok)
        self.assertIn("AI 异常", stage.reason)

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

    def test_c_landing_fields(self):
        stage = self.decide(lambda prompt, timeout: self.reply())
        self.assertTrue(stage.ok, stage.reason)
        landing = ai_stage.build_landing(
            decision=stage.decision,
            album=stage.album,
            file_facts={"title": "Song", "track": 1, "disc": 1, "duration": 200.0},
        )
        self.assertTrue(landing.applied)
        self.assertEqual(landing.path, "C")
        self.assertEqual(landing.updates["media_source"], "musicbrainz")
        self.assertEqual(landing.updates["media_id"], "rg-1")
        self.assertEqual(landing.updates["musicbrainz_release_id"], "rg-1")
        self.assertEqual(landing.updates["musicbrainz_release_track_id"], "track-1")
        self.assertEqual(landing.updates["album"], "Album")
        self.assertEqual(landing.updates["year"], 2023)
        self.assertNotIn("title", landing.updates)  # 不覆盖原曲名
        self.assertNotIn("track_number", landing.updates)  # 不覆盖原曲序

    def test_c_landing_keeps_original_title_but_fills_missing(self):
        landing = ai_stage.build_landing(
            decision=ai_stage.AIDecision(
                decision="apply", release_group_id="rg-1", album="Album",
                artist="Adele", year=2023, confidence=0.9,
            ),
            album=self.album(),
            file_facts={"title": None, "track": 1, "disc": 1, "duration": 200.0},
        )
        self.assertTrue(landing.applied)
        self.assertEqual(landing.updates["title"], "Song")
        self.assertNotIn("track_number", landing.updates)  # 原曲序已存在，不覆盖

    def test_a_landing_fields(self):
        decision = ai_stage.AIDecision(
            decision="apply",
            release_group_id="rg-1",
            artist="Adele",
            album_artist="Adele",
            album="Album",
            year=2023,
            confidence=0.9,
        )
        landing = ai_stage.build_landing(decision=decision, album=None, file_facts={})
        self.assertTrue(landing.applied)
        self.assertEqual(landing.path, "A")
        self.assertEqual(landing.updates, {
            "artist": "Adele", "album_artist": "Adele", "album": "Album", "year": 2023,
        })
        self.assertNotIn("media_id", landing.updates)

    def test_track_match_falls_back_to_duration_and_title(self):
        album = self.album()
        matched = ai_stage.match_album_track(
            album, {"title": "Other", "track": None, "disc": 1, "duration": 201.5}
        )
        self.assertIsNotNone(matched)
        self.assertEqual(matched.track_number, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
