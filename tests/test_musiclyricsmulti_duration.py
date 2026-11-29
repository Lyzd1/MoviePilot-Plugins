# -*- coding: utf-8 -*-
"""MusicLyricsMulti v1.4.3 时长兜底与宿主持时时长兜底解析的离线单测。

覆盖：
1. IU《Palette》两首真实候选：英文标题查询按时长兜底命中正确候选，reason=时长兜底；
2. 时长差 3 秒 / 艺人不同 / 专辑不同且差 2 秒均不命中；
3. 正常标题命中不会被兜底压过；
4. 候选无专辑时要求时长差 ≤1 秒；
5. 宿主未提供 duration 时从扩展字段兜底，并只 WARNING 一次（不猜毫秒）。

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

# 插件 __init__.py 会导入宿主模块，离线测试先装最小占位
def _install_host_stubs() -> None:
    logger = logging.getLogger("musiclyricsmulti")
    module_names = [
        "app",
        "app.domain",
        "app.domain.context",
        "app.sdk",
        "app.sdk.logging",
        "app.sdk.plugin",
    ]
    for name in module_names:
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

from musiclyricsmulti.match import (  # noqa: E402
    DURATION_FALLBACK_REASON,
    _DURATION_FALLBACK_SCORE,
    rank_candidates,
    score_candidate,
)
from musiclyricsmulti.models import Candidate, LyricsQuery  # noqa: E402


def _palette_candidates() -> list[Candidate]:
    """网易云/酷狗上 IU《Palette》两首曲目的真实候选形态。"""
    return [
        Candidate(
            title="마침표",
            artists=("IU",),
            album="Palette",
            duration=236,
            provider_id="netease-full-stop",
        ),
        Candidate(
            title="잼잼",
            artists=("IU",),
            album="Palette",
            duration=218,
            provider_id="netease-jam-jam",
        ),
    ]


class DurationFallbackTest(unittest.TestCase):
    """时长兜底命中与拒绝边界。"""

    def _query(self, title: str, duration: int) -> LyricsQuery:
        return LyricsQuery(
            title=title,
            artists=("IU",),
            album="Palette",
            duration=duration,
        )

    def test_full_stop_hits_netease_korean_title(self) -> None:
        ranked = rank_candidates(self._query("Full Stop", 238), _palette_candidates())
        assert len(ranked) == 1
        assert ranked[0].candidate.provider_id == "netease-full-stop"
        assert ranked[0].reason == DURATION_FALLBACK_REASON
        assert ranked[0].title_score == _DURATION_FALLBACK_SCORE
        assert ranked[0].eligible is True

    def test_jam_jam_hits_netease_korean_title(self) -> None:
        ranked = rank_candidates(self._query("Jam Jam", 219), _palette_candidates())
        assert len(ranked) == 1
        assert ranked[0].candidate.provider_id == "netease-jam-jam"
        assert ranked[0].reason == DURATION_FALLBACK_REASON
        assert ranked[0].title_score == _DURATION_FALLBACK_SCORE

    def test_duration_diff_three_seconds_rejected(self) -> None:
        candidate = Candidate(
            title="마침표", artists=("IU",), album="Palette", duration=235
        )
        scored = score_candidate(self._query("Full Stop", 238), candidate)
        assert scored.eligible is False
        assert scored.reason == "标题未命中"

    def test_other_artist_rejected(self) -> None:
        candidate = Candidate(
            title="마침표", artists=("Ailee",), album="Palette", duration=236
        )
        scored = score_candidate(self._query("Full Stop", 238), candidate)
        assert scored.eligible is False

    def test_other_album_with_diff_two_rejected(self) -> None:
        candidate = Candidate(
            title="마침표", artists=("IU",), album="Love poem", duration=236
        )
        scored = score_candidate(self._query("Full Stop", 238), candidate)
        assert scored.eligible is False
        assert scored.reason == "标题未命中"

    def test_missing_query_duration_never_falls_back(self) -> None:
        query = LyricsQuery(title="Full Stop", artists=("IU",), album="Palette")
        candidate = Candidate(
            title="마침표", artists=("IU",), album="Palette", duration=236
        )
        assert score_candidate(query, candidate).eligible is False

    def test_candidate_without_album_needs_diff_at_most_one(self) -> None:
        query = self._query("Full Stop", 238)
        ok = Candidate(title="마침표", artists=("IU",), album="", duration=237)
        bad = Candidate(title="마침표", artists=("IU",), album="", duration=236)
        assert score_candidate(query, ok).reason == DURATION_FALLBACK_REASON
        assert score_candidate(query, bad).eligible is False

    def test_normal_title_hit_not_overridden(self) -> None:
        candidate = Candidate(
            title="Full Stop", artists=("IU",), album="Palette", duration=236
        )
        scored = score_candidate(self._query("Full Stop", 238), candidate)
        assert scored.eligible is True
        assert scored.reason == ""
        assert scored.title_score == 45
        assert scored.score == 100


class HostDurationResolutionTest(unittest.TestCase):
    """宿主未提供 duration 时的兜底解析与一次告警。"""

    def setUp(self) -> None:
        from musiclyricsmulti import MusicLyricsMulti

        self.plugin = object.__new__(MusicLyricsMulti)
        self.plugin._warned_missing_duration = False

    def test_reads_direct_duration(self) -> None:
        music = SimpleNamespace(duration=238)
        assert self.plugin._resolve_duration(music) == 238

    def test_reads_classification_fact_duration(self) -> None:
        music = SimpleNamespace(
            duration=None, classification_facts={"duration": 238}, raw_data={}
        )
        assert self.plugin._resolve_duration(music) == 238

    def test_reads_explicit_raw_duration_seconds(self) -> None:
        music = SimpleNamespace(duration=None, raw_data={"duration_seconds": 237})
        assert self.plugin._resolve_duration(music) == 237

    def test_does_not_guess_milliseconds(self) -> None:
        music = SimpleNamespace(duration=None, raw_data={"duration": 236200})
        with self.assertLogs("musiclyricsmulti", level="WARNING"):
            assert self.plugin._resolve_duration(music) is None

    def test_warns_only_once(self) -> None:
        music = SimpleNamespace(duration=None, title="Full Stop")
        with self.assertLogs("musiclyricsmulti", level="WARNING") as captured:
            assert self.plugin._resolve_duration(music) is None
        assert len(captured.records) == 1
        try:
            with self.assertLogs("musiclyricsmulti", level="WARNING"):
                self.plugin._resolve_duration(music)
        except AssertionError:
            pass
        else:  # pragma: no cover - 说明重复告警
            raise AssertionError("时长缺失告警不应重复打印")
