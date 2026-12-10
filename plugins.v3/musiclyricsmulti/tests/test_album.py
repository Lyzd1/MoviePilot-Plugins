"""
别名层与专辑层的验收测试。

覆盖：

1. 标题别名（``title_aliases``）参与检索变体；
2. 时长兜底接受艺人别名（YUQI ↔ 宋雨琦），且仍低于真实标题命中；
3. 专辑级对齐：曲序优先、时长复核、同长曲目歧义时放弃；
4. 专辑准入：歌名对不上但曲目数与艺人一致时接受，曲目数不符时拒绝。

测试不依赖 MoviePilot 运行时，可直接 ``python3 -m unittest discover -s tests -q``。
"""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from typing import Any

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

from musiclyricsmulti.album import (  # noqa: E402
    AlbumRef,
    AlbumTrack,
    align_album_track,
    album_candidate_score,
)
from musiclyricsmulti.match import (  # noqa: E402
    ALBUM_ALIGN_REASON,
    MatchDiagnostics,
    rank_candidates,
    score_candidate,
)
from musiclyricsmulti.models import Candidate, LyricsQuery  # noqa: E402


def _tracks() -> tuple[AlbumTrack, ...]:
    """《二十七 (27)》6 首的真实曲序与时长。"""
    return (
        AlbumTrack("快乐", ("宋雨琦",), 1, 1, 253, "n1"),
        AlbumTrack("Chamomile Tea", ("宋雨琦",), 1, 2, 236, "n2"),
        AlbumTrack("I Like You", ("宋雨琦",), 1, 3, 182, "n3"),
        AlbumTrack("Feels Right", ("宋雨琦",), 1, 4, 182, "n4"),
        AlbumTrack("银河之舞", ("宋雨琦",), 1, 5, 171, "n5"),
        AlbumTrack("Stay", ("宋雨琦",), 1, 6, 213, "n6"),
    )


def _query(**overrides: Any) -> LyricsQuery:
    """默认模拟 MusicBrainz 规范后的英文曲目。"""
    base: dict[str, Any] = dict(
        title="Sadness",
        artists=("YUQI",),
        album="27",
        album_artist="YUQI",
        duration=253,
        artist_aliases=("宋雨琦", "Yuqi", "우기"),
        disc_number=1,
        track_number=1,
        total_tracks=6,
    )
    base.update(overrides)
    return LyricsQuery(**base)


class AliasLayerTest(unittest.TestCase):
    """别名层：标题别名 + 时长兜底。"""

    def test_title_aliases_join_variants(self) -> None:
        query = _query(title="Sadness", title_aliases=("快乐",))
        self.assertIn("快乐", query.title_variants)
        self.assertIn("Sadness", query.title_variants)

    def test_duration_fallback_accepts_artist_alias(self) -> None:
        query = _query()
        candidate = Candidate(
            title="快乐",
            artists=("宋雨琦",),
            album="二十七 (27)",
            duration=253,
            provider_id="netease-1",
        )
        scored = score_candidate(query, candidate)
        self.assertTrue(scored.eligible, scored.reason)
        self.assertEqual(scored.score, 75)
        self.assertEqual(scored.reason, "时长兜底")

    def test_duration_fallback_still_rejects_wrong_artist(self) -> None:
        query = _query(artist_aliases=("IU",))
        candidate = Candidate(
            title="快乐",
            artists=("宋雨琦",),
            album="二十七 (27)",
            duration=253,
            provider_id="netease-1",
        )
        scored = score_candidate(query, candidate)
        self.assertFalse(scored.eligible)

    def test_without_aliases_strips_both_sides(self) -> None:
        """L1 严格层：标题别名与艺人别名都必须被剔除。"""
        query = _query(title_aliases=("快乐",))
        strict = query.without_aliases()
        self.assertEqual(strict.title_aliases, ())
        self.assertEqual(strict.artist_aliases, ())
        self.assertNotIn("快乐", strict.title_variants)
        self.assertFalse(
            score_candidate(
                strict,
                Candidate(title="快乐", artists=("宋雨琦",), album="27", duration=253),
            ).eligible
        )

    def test_exact_title_still_ranks_above_alias(self) -> None:
        exact = Candidate(
            title="Sadness", artists=("YUQI",), album="27", duration=253, provider_id="a"
        )
        alias = Candidate(
            title="快乐", artists=("宋雨琦",), album="27", duration=253, provider_id="b"
        )
        query = _query()
        self.assertGreater(
            score_candidate(query, exact).score,
            score_candidate(query, alias).score,
        )


class AlbumSeedTest(unittest.TestCase):
    """候选派生专辑：只把「标题未命中但证据充分」的强候选当作种子。"""

    def _query(self) -> LyricsQuery:
        return LyricsQuery(
            title="seesaw",
            artists=("Crush", "IU"),
            album="seesaw",
            duration=181,
            total_tracks=None,
        )

    def _correct(self) -> Candidate:
        return Candidate(
            title="삐그덕 (Feat. 아이유)",
            artists=("Crush", "IU"),
            album="삐그덕 (Feat. 아이유)",
            duration=181,
            provider_id="3452464624",
        )

    def _henry(self) -> Candidate:
        return Candidate(
            title="How Deep Is Your Love & Love Never Feel So Good (Busking Ver.)",
            artists=("HENRY刘宪华", "Crush"),
            album="",
            duration=181,
            provider_id="1465345969",
        )

    def test_cross_language_candidate_becomes_seed(self) -> None:
        with MatchDiagnostics() as diagnostics:
            diagnostics.set_provider("netease")
            rank_candidates(self._query(), [self._correct()])
        seed = diagnostics.album_seed("netease")
        self.assertIsNotNone(seed)
        self.assertEqual(seed.provider_id, "3452464624")

    def test_candidate_without_album_is_not_seed(self) -> None:
        with MatchDiagnostics() as diagnostics:
            diagnostics.set_provider("netease")
            rank_candidates(self._query(), [self._henry()])
        self.assertIsNone(diagnostics.album_seed("netease"))

    def test_candidate_missing_a_primary_artist_is_not_seed(self) -> None:
        candidate = Candidate(
            title="삐그덕 (Feat. 아이유)",
            artists=("Crush",),
            album="삐그덕 (Feat. 아이유)",
            duration=181,
            provider_id="x",
        )
        with MatchDiagnostics() as diagnostics:
            diagnostics.set_provider("netease")
            rank_candidates(self._query(), [candidate])
        self.assertIsNone(diagnostics.album_seed("netease"))

    def test_version_marker_is_not_seed(self) -> None:
        candidate = Candidate(
            title="Seesaw (Live)",
            artists=("Crush", "IU"),
            album="Live Album",
            duration=181,
            provider_id="x",
        )
        with MatchDiagnostics() as diagnostics:
            diagnostics.set_provider("netease")
            rank_candidates(self._query(), [candidate])
        self.assertIsNone(diagnostics.album_seed("netease"))


class AlbumLayerTest(unittest.TestCase):
    """专辑层：准入、曲序对齐与歧义保护。"""

    def test_album_candidate_accepts_alias_name(self) -> None:
        album = AlbumRef("netease", "402984846", "二十七 (27)", ("宋雨琦",), _tracks())
        self.assertGreater(album_candidate_score(_query(), album), 0)

    def test_album_candidate_rejects_track_count_mismatch(self) -> None:
        album = AlbumRef(
            "netease",
            "x",
            "二十七 (27)",
            ("宋雨琦",),
            _tracks()[:5],
        )
        self.assertEqual(album_candidate_score(_query(), album), 0)

    def test_album_candidate_rejects_other_artist(self) -> None:
        album = AlbumRef("netease", "x", "27", ("IU",), _tracks())
        self.assertEqual(album_candidate_score(_query(), album), 0)

    def test_align_prefers_index_when_durations_tie(self) -> None:
        """03/04 都是 182 秒，只靠时长会错配，必须由曲序决定。"""
        track, reason = align_album_track(_query(track_number=4, duration=182), _tracks())
        self.assertEqual(track.provider_id, "n4")
        self.assertIn("曲序 4", reason)

    def test_align_uses_index_for_sadness(self) -> None:
        track, reason = align_album_track(_query(), _tracks())
        self.assertEqual(track.title, "快乐")
        self.assertIn("曲序 1", reason)

    def test_align_falls_back_to_unique_duration(self) -> None:
        track, reason = align_album_track(
            _query(track_number=None, duration=171), _tracks()
        )
        self.assertEqual(track.title, "银河之舞")
        self.assertIn("时长对齐", reason)

    def test_align_rejects_ambiguous_duration(self) -> None:
        self.assertIsNone(align_album_track(_query(track_number=None, duration=182), _tracks()))

    def test_align_rejects_index_with_wrong_duration(self) -> None:
        """曲序命中但时长差超过 2 秒，说明专辑版本不同，不能贴。"""
        self.assertIsNone(align_album_track(_query(track_number=1, duration=300), _tracks()))

    def test_align_kugou_style_tracks_without_disc(self) -> None:
        tracks = tuple(
            AlbumTrack(t.title, t.artists, None, t.index, t.duration, t.provider_id)
            for t in _tracks()
        )
        track, _ = align_album_track(_query(track_number=6, duration=213), tracks)
        self.assertEqual(track.title, "Stay")


if __name__ == "__main__":
    unittest.main()
