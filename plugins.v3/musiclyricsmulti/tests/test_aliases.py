"""
艺人别名库与匹配层的验收测试。

对应 DESIGN_ALIAS.md「验收测试」第 1-5 条：

1. 查询携带别名时，网易/酷狗候选可命中（≥85 分）；
2. 无别名时仍按严格艺人匹配淘汰；
3. 同名不同歌手仍被淘汰；
4. ``normalize_artist`` 能从括号写法拆出多个可匹配名；
5. MusicBrainz 采集落库并命中 7 天缓存（用假 HTTP 响应，不连真实 MB）。

测试不依赖 MoviePilot 运行时：先注册一个只登记 ``__path__`` 的包占位模块，
避免执行插件的 ``__init__.py``（那里会 import 宿主 ``app.*``）。
可直接 ``python tests/test_aliases.py`` 或 ``pytest tests/test_aliases.py`` 运行。
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, Dict, List, Tuple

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

from musiclyricsmulti.aliases import DATA_KEY, AliasStore  # noqa: E402
from musiclyricsmulti.match import normalize_artist, score_candidate  # noqa: E402
from musiclyricsmulti.models import Candidate, LyricsQuery  # noqa: E402

_NOW = 1_764_403_000.0
_DAY = 24 * 3600


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------
class _FakePluginData:
    """模拟插件 data 的 get_data / save_data 回调。"""

    def __init__(self) -> None:
        self.store: Dict[str, Any] = {}

    def get_data(self, key: str) -> Any:
        return self.store.get(key)

    def save_data(self, key: str, value: Any) -> None:
        self.store[key] = value


#: 模拟 MusicBrainz 搜索响应：最高分候选才是 YUQI
_MB_PAYLOAD: Dict[str, Any] = {
    "artists": [
        {
            "id": "e7385b1f-6356-45e0-ae5e-f690f19ec508",
            "name": "YUQI",
            "score": 100,
            "aliases": [
                {"name": "宋雨琦", "locale": "zh", "primary": True},
                {"name": "우기", "locale": "ko", "primary": True},
                {"name": "Yuqi"},
                {"name": "YUQI"},
            ],
        },
        {
            "id": "00000000-0000-0000-0000-000000000000",
            "name": "Yuqi Tian",
            "score": 70,
            "aliases": [{"name": "田雨琪"}],
        },
    ]
}


def _make_store(
    data: _FakePluginData,
    calls: List[Tuple[str, Dict[str, Any]]],
    payload: Any = _MB_PAYLOAD,
    clock: Any = None,
) -> AliasStore:
    """构造带假 HTTP 的别名库。"""

    def fake_fetch(
        url: str,
        params: Dict[str, Any],
        timeout: float,
        headers: Dict[str, str],
    ) -> Any:
        calls.append((url, params))
        if isinstance(payload, Exception):
            raise payload
        return payload

    return AliasStore(
        data.get_data,
        data.save_data,
        budget=30,
        fetch_json=fake_fetch,
        clock=clock or (lambda: _NOW),
    )


def _netease_candidate() -> Candidate:
    """网易云实际返回的候选：艺人登记为中文名「宋雨琦」。"""
    return Candidate(
        title="快乐",
        artists=("宋雨琦",),
        album="二十七 (27)",
        duration=None,
        provider_id="netease-1",
    )


def _kugou_candidate() -> Candidate:
    """酷狗实际返回的候选：艺人带括号英文名「宋雨琦 (YUQI)」。"""
    return Candidate(
        title="快乐",
        artists=("宋雨琦 (YUQI)",),
        album="二十七 (27)",
        duration=None,
        provider_id="kugou-1",
    )


def _alias_query(aliases: Tuple[str, ...]) -> LyricsQuery:
    """YUQI /《快乐 (Sadness)》的查询条件。"""
    return LyricsQuery(
        title="快乐 (Sadness)",
        artists=("YUQI",),
        album="二十七 (27)",
        artist_aliases=aliases,
    )


# ---------------------------------------------------------------------------
# 验收 1：带别名时网易 / 酷狗候选可命中
# ---------------------------------------------------------------------------
def test_acceptance_1_candidates_match_with_aliases() -> None:
    query = _alias_query(("宋雨琦", "우기"))
    for candidate in (_netease_candidate(), _kugou_candidate()):
        scored = score_candidate(query, candidate)
        assert scored.eligible is True, scored.reason
        assert scored.artist_score == 35, scored.artist_score
        assert scored.score >= 85, scored.score


# ---------------------------------------------------------------------------
# 验收 2：无别名时仍严格淘汰
# ---------------------------------------------------------------------------
def test_acceptance_2_strict_without_aliases() -> None:
    # 仅看艺人登记为纯中文名的网易候选；酷狗候选的「宋雨琦 (YUQI)」按验收 4
    # 会从括号拆出 yuqi，即使没有别名库也应命中，这是本次改造的预期行为。
    query = _alias_query(())
    scored = score_candidate(query, _netease_candidate())
    assert scored.eligible is False
    assert scored.reason == "艺人未命中"
    assert scored.artist_score == 0


# ---------------------------------------------------------------------------
# 验收 3：同名不同歌手加入别名后仍淘汰
# ---------------------------------------------------------------------------
def test_acceptance_3_same_title_other_artist_rejected() -> None:
    query = _alias_query(("宋雨琦", "우기"))
    deca_joins = Candidate(
        title="快乐",
        artists=("deca joins",),
        album="",
        duration=None,
        provider_id="netease-deca",
    )
    scored = score_candidate(query, deca_joins)
    assert scored.eligible is False
    assert scored.reason == "艺人未命中"


# ---------------------------------------------------------------------------
# 验收 4：括号写法拆出多个可匹配名
# ---------------------------------------------------------------------------
def test_acceptance_4_normalize_artist_splits_brackets() -> None:
    assert normalize_artist("宋雨琦 (YUQI)") == {"宋雨琦", "yuqi"}
    assert normalize_artist("우기 ((여자)아이들)") == {"우기", "여자아이들"}
    assert normalize_artist("YUQI") == {"yuqi"}
    assert normalize_artist("") == set()


def test_all_artist_names_dedupes_aliases() -> None:
    query = LyricsQuery(
        title="快乐",
        artists=("YUQI",),
        artist_aliases=("Yuqi", "宋雨琦"),
    )
    assert query.all_artist_names == ("YUQI", "宋雨琦")


# ---------------------------------------------------------------------------
# 验收 5：MB 采集落库 + 第二次命中缓存
# ---------------------------------------------------------------------------
def test_acceptance_5_musicbrainz_collect_and_cache() -> None:
    data = _FakePluginData()
    calls: List[Tuple[str, Dict[str, Any]]] = []
    store = _make_store(data, calls)

    aliases = store.collect_from_mb("YUQI")

    assert len(calls) == 1
    assert "宋雨琦" in aliases
    assert "우기" in aliases
    # 与主名相同的别名被去掉，低分候选不被采用
    assert "Yuqi" not in aliases
    assert "田雨琪" not in aliases

    record = data.store[DATA_KEY]["YUQI"]
    assert record["mb_artist_id"] == "e7385b1f-6356-45e0-ae5e-f690f19ec508"
    assert record["mb_checked_at"] == int(_NOW)
    assert {entry["value"] for entry in record["aliases"]} == {"宋雨琦", "우기"}

    # 第二次调用：7 天内缓存，不再发请求
    again = store.collect_from_mb("YUQI")
    assert len(calls) == 1
    assert set(again) == set(aliases)

    # 用别名反查主名记录也应命中
    assert set(store.artist_alias_names("宋雨琦")) == set(aliases)


def test_musicbrainz_uncertain_result_not_stored() -> None:
    data = _FakePluginData()
    calls: List[Tuple[str, Dict[str, Any]]] = []
    unrelated = {
        "artists": [
            {"id": "x", "name": "Somebody Else", "score": 100, "aliases": []}
        ]
    }
    store = _make_store(data, calls, payload=unrelated)
    aliases = store.collect_from_mb("YUQI")
    assert aliases == ()
    assert DATA_KEY not in data.store or "YUQI" not in data.store.get(DATA_KEY, {})


def test_musicbrainz_failure_is_silent() -> None:
    data = _FakePluginData()
    calls: List[Tuple[str, Dict[str, Any]]] = []
    store = _make_store(data, calls, payload=RuntimeError("network down"))
    assert store.collect_from_mb("YUQI") == ()


# ---------------------------------------------------------------------------
# 合并优先级与手工维护
# ---------------------------------------------------------------------------
def test_manual_alias_wins_over_musicbrainz() -> None:
    data = _FakePluginData()
    calls: List[Tuple[str, Dict[str, Any]]] = []
    store = _make_store(data, calls)

    store.collect_from_mb("YUQI")
    store.add_alias("YUQI", "宋雨琦", source="manual")
    store.refresh_from_mb("YUQI")

    record = data.store[DATA_KEY]["YUQI"]
    entries = [
        entry for entry in record["aliases"] if entry["value"] == "宋雨琦"
    ]
    assert len(entries) == 1
    assert entries[0]["source"] == "manual"


def test_add_update_delete_artist() -> None:
    data = _FakePluginData()
    calls: List[Tuple[str, Dict[str, Any]]] = []
    store = _make_store(data, calls)

    assert store.add_alias("新歌手", "AliasA")["success"] is True
    assert store.get_record("新歌手")["aliases"] == ["AliasA"]

    assert store.update_alias("新歌手", "AliasA", "AliasB")["success"] is True
    assert store.get_record("新歌手")["aliases"] == ["AliasB"]

    assert store.delete_alias("新歌手", "AliasB")["success"] is True
    assert store.get_record("新歌手")["aliases"] == []

    assert store.delete_artist("新歌手")["success"] is True
    assert store.get_record("新歌手") is None


def test_stats_accumulate() -> None:
    data = _FakePluginData()
    calls: List[Tuple[str, Dict[str, Any]]] = []
    store = _make_store(data, calls)
    # 统计只累加到已存在的别名记录上
    store.add_alias("YUQI", "宋雨琦")

    store.record_stats("YUQI", hit=True)
    store.record_stats("YUQI", hit=False, miss=True)
    stats = data.store[DATA_KEY]["YUQI"]["stats"]
    assert stats["queries"] == 2
    assert stats["artist_hits"] == 1
    assert stats["artist_misses"] == 1
    assert stats["last_seen_at"] == int(_NOW)


def test_seven_day_cache_expires() -> None:
    data = _FakePluginData()
    calls: List[Tuple[str, Dict[str, Any]]] = []
    clock = {"now": _NOW}
    store = _make_store(data, calls, clock=lambda: clock["now"])

    store.collect_from_mb("YUQI")
    assert len(calls) == 1

    clock["now"] += 6 * _DAY
    store.collect_from_mb("YUQI")
    assert len(calls) == 1

    clock["now"] += 2 * _DAY
    store.collect_from_mb("YUQI")
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# 纯 python 运行器
# ---------------------------------------------------------------------------
def _run() -> int:
    tests = [
        value
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    failed = 0
    for test in tests:
        try:
            test()
        except Exception as error:  # noqa: BLE001 - 测试运行器需要打印全部失败
            import traceback

            failed += 1
            print(f"FAIL {test.__name__}: {error}")
            traceback.print_exc()
        else:
            print(f"PASS {test.__name__}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
