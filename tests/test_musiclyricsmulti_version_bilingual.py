# -*- coding: utf-8 -*-
"""MusicLyricsMulti v1.4.4 版本标记硬淘汰与双语优先的离线单测。

覆盖：
1. 查询 ``LILAC``、候选 ``LILAC (Live)`` → 以「版本不符」淘汰；
2. 查询 ``LILAC (Live)``、候选同带 Live → 正常参与匹配；
3. 双语候选（韩文 + 中文行）在同 quality_rank / 同分同源优先级下胜过单语候选；
4. 纯中文（CJK 100%）与纯韩文都不算双语。

不依赖 MoviePilot 运行时，也不联网。
"""

from __future__ import annotations

import logging
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins.v3" / "musiclyricsmulti"
if str(PLUGIN_DIR.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR.parent))


def _install_host_stubs() -> None:
    """插件 __init__.py 会导入宿主模块，离线测试先装最小占位。"""
    logger = logging.getLogger("musiclyricsmulti")
    for name in (
        "app",
        "app.domain",
        "app.domain.context",
        "app.sdk",
        "app.sdk.logging",
        "app.sdk.plugin",
    ):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["app"].__path__ = []  # type: ignore[attr-defined]
    sys.modules["app.domain"].__path__ = []  # type: ignore[attr-defined]
    sys.modules["app.sdk"].__path__ = []  # type: ignore[attr-defined]

    class MusicLyrics:  # noqa: D401 - 仅占位
        def __init__(self, **kwargs) -> None:
            self.__dict__.update(kwargs)

    class _PluginBase:  # noqa: D401 - 仅占位
        def __init__(self) -> None:
            pass

        def get_data(self, key: str):  # pragma: no cover - 占位
            return None

        def save_data(self, key: str, value) -> None:  # pragma: no cover - 占位
            return None

    sys.modules["app.domain.context"].MusicLyrics = MusicLyrics  # type: ignore[attr-defined]
    sys.modules["app.sdk.logging"].logger = logger  # type: ignore[attr-defined]
    sys.modules["app.sdk.plugin"]._PluginBase = _PluginBase  # type: ignore[attr-defined]


_install_host_stubs()

from musiclyricsmulti import MusicLyricsMulti, music_lyrics_rank_key  # noqa: E402
from musiclyricsmulti.lrc import is_bilingual_lyrics  # noqa: E402
from musiclyricsmulti.match import (  # noqa: E402
    VERSION_MISMATCH_REASON,
    score_candidate,
)
from musiclyricsmulti.models import Candidate, LyricsQuery  # noqa: E402

KOREAN_LYRICS = (
    "[00:01.00]라일락 피면\n"
    "[00:03.00]우리의 계절이 다시\n"
    "[00:05.00]오늘도 너를 기다려"
)
CHINESE_LYRICS = (
    "[00:01.00]丁香花开的时候\n"
    "[00:03.00]我们的季节又回来了\n"
    "[00:05.00]今天也等着你"
)


class VersionMarkerEliminationTest(unittest.TestCase):
    """版本标记硬淘汰与查询自带版本的豁免。"""

    def _candidate(self, title: str) -> Candidate:
        return Candidate(
            title=title,
            artists=("IU",),
            album="LILAC",
            duration=214,
            provider_id="netease",
        )

    def test_live_candidate_eliminated_for_plain_query(self) -> None:
        query = LyricsQuery(
            title="LILAC", artists=("IU",), album="LILAC", duration=214
        )
        scored = score_candidate(query, self._candidate("LILAC (Live)"))
        assert scored.eligible is False
        assert scored.reason == VERSION_MISMATCH_REASON

    def test_live_candidate_kept_when_query_requests_live(self) -> None:
        query = LyricsQuery(
            title="LILAC (Live)", artists=("IU",), album="LILAC", duration=214
        )
        scored = score_candidate(query, self._candidate("LILAC (Live)"))
        assert scored.eligible is True
        assert scored.reason == ""

    def test_chinese_live_marker_eliminated(self) -> None:
        query = LyricsQuery(
            title="LILAC", artists=("IU",), album="LILAC", duration=214
        )
        scored = score_candidate(query, self._candidate("LILAC 现场版"))
        assert scored.eligible is False
        assert scored.reason == VERSION_MISMATCH_REASON


class BilingualDetectionTest(unittest.TestCase):
    """同步歌词的双语判定。"""

    def test_korean_and_chinese_lines_are_bilingual(self) -> None:
        assert is_bilingual_lyrics(f"{KOREAN_LYRICS}\n{CHINESE_LYRICS}") is True

    def test_merged_line_is_bilingual(self) -> None:
        merged = (
            "[00:01.00]라일락 피면  丁香花开的时候\n"
            "[00:03.00]우리의 계절이 다시  我们的季节又回来了"
        )
        assert is_bilingual_lyrics(merged) is True

    def test_pure_chinese_is_not_bilingual(self) -> None:
        assert is_bilingual_lyrics(CHINESE_LYRICS) is False

    def test_pure_korean_is_not_bilingual(self) -> None:
        assert is_bilingual_lyrics(KOREAN_LYRICS) is False


class BilingualRankingTest(unittest.TestCase):
    """同 quality_rank / 同分同源优先级下双语优先。"""

    @staticmethod
    def _lyrics(synced: str, provider: str) -> SimpleNamespace:
        return SimpleNamespace(
            quality_rank=1,
            synced_lyrics=synced,
            match_score=80,
            provider_priority=100,
            provider=provider,
        )

    def test_bilingual_wins_on_identical_score_and_priority(self) -> None:
        mono = self._lyrics(KOREAN_LYRICS, "qqmusic")
        bilingual = self._lyrics(f"{KOREAN_LYRICS}\n{CHINESE_LYRICS}", "qqmusic")
        ranked = sorted(
            [mono, bilingual], key=music_lyrics_rank_key, reverse=True
        )
        assert ranked[0] is bilingual
        assert music_lyrics_rank_key(bilingual) > music_lyrics_rank_key(mono)

    def test_music_lyrics_picks_bilingual(self) -> None:
        mono = self._lyrics(KOREAN_LYRICS, "qqmusic")
        bilingual = self._lyrics(f"{KOREAN_LYRICS}\n{CHINESE_LYRICS}", "qqmusic")
        plugin = object.__new__(MusicLyricsMulti)
        plugin._fingerprint_ok = True
        plugin.music_lyrics_candidates = lambda music: [mono, bilingual]
        assert plugin.music_lyrics(None) is bilingual

    def test_higher_quality_rank_still_wins(self) -> None:
        bilingual = self._lyrics(f"{KOREAN_LYRICS}\n{CHINESE_LYRICS}", "netease")
        mono = self._lyrics(KOREAN_LYRICS, "qqmusic")
        mono.quality_rank = 2
        assert music_lyrics_rank_key(mono) > music_lyrics_rank_key(bilingual)
