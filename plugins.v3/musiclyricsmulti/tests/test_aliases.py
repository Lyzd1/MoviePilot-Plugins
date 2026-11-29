"""
艺人别名库与匹配层的验收测试（共享 SQLite 版）。

覆盖：
1-4. 匹配层（带别名命中 / 无别名淘汰 / 同名不同歌手 / 括号拆分）；
5.   MB 采集落库 + 7 天缓存（假 HTTP，不联网）；
6.   共享库读写（临时 db）、旧 JSON 迁移幂等、add/update/remove/delete；
7.   resolve_by_id 按 MB id 直查、7 天内不重复查 MB。

测试不依赖 MoviePilot 运行时：先注册一个只登记 ``__path__`` 的包占位模块，
避免执行插件的 ``__init__.py``（那里会 import 宿主 ``app.*``）。
可直接 ``python3 tests/test_aliases.py`` 或 ``pytest tests/test_aliases.py`` 运行。
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import time
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Tuple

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

from musiclyricsmulti import shared_aliases as shared  # noqa: E402
from musiclyricsmulti.aliases import (  # noqa: E402
    DATA_KEY,
    AliasStore,
    DEFAULT_MB_BUDGET,
    _reset_mb_budget_for_tests,
)
from musiclyricsmulti.match import normalize_artist, score_candidate  # noqa: E402
from musiclyricsmulti.models import Candidate, LyricsQuery  # noqa: E402

_NOW = 1_764_403_000.0
_DAY = 24 * 3600


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def _temp_db():
    """每个用例独立的临时共享库路径。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "music_artist_aliases.db")
        shared.configure(path=db, budget=DEFAULT_MB_BUDGET)
        try:
            yield db
        finally:
            shared._db_path = shared.DEFAULT_DB_PATH
            _reset_mb_budget_for_tests()


class _FakePluginData:
    """模拟插件 data 的 get_data / save_data 回调（仅用于迁移旧 JSON）。"""

    def __init__(self, legacy: Any = None) -> None:
        self.store: Dict[str, Any] = {}
        if legacy is not None:
            self.store[DATA_KEY] = legacy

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

#: MB 按 id 直查 artist 的响应（单对象，无 artists 列表）
_MB_ARTIST_BY_ID: Dict[str, Any] = {
    "id": "e7385b1f-6356-45e0-ae5e-f690f19ec508",
    "name": "YUQI",
    "aliases": [
        {"name": "宋雨琦", "locale": "zh", "primary": True},
        {"name": "우기", "locale": "ko", "primary": True},
        {"name": "YUQI"},
    ],
}

#: MB recording 搜索响应：artist-credit 里带 YUQI 的 id
_MB_RECORDING_PAYLOAD: Dict[str, Any] = {
    "recordings": [
        {
            "score": 60,
            "title": "Radio",
            "artist-credit": [{"artist": {"id": "other-id", "name": "Someone"}}],
        },
        {
            "score": 100,
            "title": "Radio (Dum-Dum)",
            "artist-credit": [
                {"artist": {"id": "e7385b1f-6356-45e0-ae5e-f690f19ec508", "name": "YUQI"}}
            ],
        },
    ]
}


def _make_store(
    data: _FakePluginData,
    calls: List[Tuple[str, Dict[str, Any]]],
    payload: Any = _MB_PAYLOAD,
    clock: Any = None,
    budget: int = DEFAULT_MB_BUDGET,
) -> AliasStore:
    """构造带假 HTTP 的别名库（所有 URL 返回同一 payload）。"""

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

    _reset_mb_budget_for_tests()
    return AliasStore(
        data.get_data,
        data.save_data,
        budget=budget,
        fetch_json=fake_fetch,
        clock=clock or time.time,
    )


def _make_router_store(
    data: _FakePluginData,
    calls: List[Tuple[str, Dict[str, Any]]],
    handler: Callable[[str, Dict[str, Any]], Any],
    clock: Any = None,
    budget: int = DEFAULT_MB_BUDGET,
) -> AliasStore:
    """构造按 URL 路由、可同时模拟 recording 与 artist 接口的别名库。"""

    def fake_fetch(
        url: str,
        params: Dict[str, Any],
        timeout: float,
        headers: Dict[str, str],
    ) -> Any:
        calls.append((url, params))
        return handler(url, params)

    _reset_mb_budget_for_tests()
    return AliasStore(
        data.get_data,
        data.save_data,
        budget=budget,
        fetch_json=fake_fetch,
        clock=clock or time.time,
    )


def _make_artist_router(calls: List[Tuple[str, Dict[str, Any]]]) -> Callable:
    """搜索走 _MB_PAYLOAD，按 id 直查走 _MB_ARTIST_BY_ID。"""

    def handler(url: str, params: Dict[str, Any]) -> Any:
        if "/ws/2/artist/" in url:
            return _MB_ARTIST_BY_ID
        return _MB_PAYLOAD

    return handler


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


def _expire_mb_cache(db_path: str, days: int = 8) -> None:
    """把共享库中所有记录的 mb_checked_at 改到 7 天窗口之前。"""
    connection = shared.conn(db_path)
    try:
        connection.execute(
            "UPDATE artists SET mb_checked_at=?", (int(time.time()) - days * _DAY,)
        )
    finally:
        connection.close()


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
# 验收 5：MB 采集落库（写共享库）+ 第二次命中缓存
# ---------------------------------------------------------------------------
def test_acceptance_5_musicbrainz_collect_and_cache() -> None:
    with _temp_db() as db:
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_store(data, calls)

        aliases = store.collect_from_mb("YUQI")

        assert len(calls) == 1
        assert "宋雨琦" in aliases
        assert "우기" in aliases
        assert "Yuqi" not in aliases
        assert "田雨琪" not in aliases

        record = shared.lookup("YUQI", path=db)
        assert record is not None
        assert record.mb_artist_id == "e7385b1f-6356-45e0-ae5e-f690f19ec508"
        assert record.mb_checked_at is not None
        assert {entry["value"] for entry in record.alias_entries} == {"宋雨琦", "우기"}
        # 旧 JSON 数据不再被写入
        assert DATA_KEY not in data.store

        # 第二次调用：7 天内缓存，不再发请求
        again = store.collect_from_mb("YUQI")
        assert len(calls) == 1
        assert set(again) == set(aliases)

        # 用别名反查主名记录也应命中
        assert set(store.artist_alias_names("宋雨琦")) == set(aliases)


def test_musicbrainz_uncertain_result_not_stored() -> None:
    with _temp_db() as db:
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
        assert shared.lookup("YUQI", path=db) is None


def test_musicbrainz_failure_is_silent() -> None:
    with _temp_db():
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_store(data, calls, payload=RuntimeError("network down"))
        assert store.collect_from_mb("YUQI") == ()


# ---------------------------------------------------------------------------
# 共享库手工维护与迁移
# ---------------------------------------------------------------------------
def test_manual_alias_wins_over_musicbrainz() -> None:
    with _temp_db() as db:
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_router_store(data, calls, _make_artist_router(calls))

        store.collect_from_mb("YUQI")
        store.add_alias("YUQI", "宋雨琦", source="manual")
        store.refresh_from_mb("YUQI")

        record = shared.lookup("YUQI", path=db)
        entries = [
            entry for entry in record.alias_entries if entry["value"] == "宋雨琦"
        ]
        assert len(entries) == 1
        assert entries[0]["source"] == "manual"


def test_add_update_delete_artist() -> None:
    with _temp_db() as db:
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_store(data, calls)

        assert store.add_alias("新歌手", "AliasA")["success"] is True
        assert store.get_record("新歌手")["aliases"] == ["AliasA"]
        assert shared.lookup("AliasA", path=db).primary_name == "新歌手"

        assert store.update_alias("新歌手", "AliasA", "AliasB")["success"] is True
        assert store.get_record("新歌手")["aliases"] == ["AliasB"]
        # 旧值已不再属于该艺人
        assert shared.lookup("AliasA", path=db) is None

        assert store.delete_alias("新歌手", "AliasB")["success"] is True
        assert store.get_record("新歌手")["aliases"] == []

        assert store.delete_artist("新歌手")["success"] is True
        assert store.get_record("新歌手") is None
        assert shared.lookup("新歌手", path=db) is None


def test_migrate_legacy_json_is_idempotent() -> None:
    legacy = {
        "YUQI": {
            "mb_artist_id": "mb-yuqi",
            "aliases": [
                {"value": "우기", "source": "musicbrainz", "added_at": 1},
                {"value": "宋雨琦", "source": "manual", "added_at": 2},
            ],
            "stats": {"queries": 9, "artist_hits": 3},
        }
    }
    with _temp_db() as db:
        data = _FakePluginData(legacy)
        store = AliasStore(data.get_data, data.save_data)

        record = shared.lookup("우기", path=db)
        assert record is not None
        assert record.primary_name == "YUQI"
        sources = {entry["value"]: entry["source"] for entry in record.alias_entries}
        assert sources == {"우기": "musicbrainz", "宋雨琦": "manual"}

        # 第二个实例再次迁移：标记已写，不重复导入
        AliasStore(data.get_data, data.save_data)
        record = shared.lookup("YUQI", path=db)
        assert len(record.alias_entries) == 2
        assert store.get_record("YUQI")["alias_count"] == 2


def test_stats_accumulate() -> None:
    with _temp_db():
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_store(data, calls)
        # 统计只累加到已存在的别名记录上
        store.add_alias("YUQI", "宋雨琦")

        store.record_stats("YUQI", hit=True)
        store.record_stats("YUQI", hit=False, miss=True)
        stats = store.get_record("YUQI")["stats"]
        assert stats["queries"] == 2
        assert stats["artist_hits"] == 1
        assert stats["artist_misses"] == 1
        assert stats["last_seen_at"] is not None


def test_seven_day_cache_expires() -> None:
    with _temp_db() as db:
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_router_store(data, calls, _make_artist_router(calls))

        store.collect_from_mb("YUQI")
        assert len(calls) == 1

        # 6 天后仍在缓存内
        connection = shared.conn(db)
        try:
            connection.execute(
                "UPDATE artists SET mb_checked_at=?",
                (int(time.time()) - 6 * _DAY,),
            )
        finally:
            connection.close()
        store.collect_from_mb("YUQI")
        assert len(calls) == 1

        # 超过 7 天后重新查询
        _expire_mb_cache(db)
        store.collect_from_mb("YUQI")
        assert len(calls) == 2


# ---------------------------------------------------------------------------
# collect_for_music：ID 优先、名字兜底
# ---------------------------------------------------------------------------
def test_collect_for_music_uses_artist_ids_directly() -> None:
    with _temp_db() as db:
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []

        def handler(url: str, params: Dict[str, Any]) -> Any:
            assert url.endswith("/artist/e7385b1f-6356-45e0-ae5e-f690f19ec508")
            assert params == {"inc": "aliases", "fmt": "json"}
            return _MB_ARTIST_BY_ID

        store = _make_router_store(data, calls, handler)
        music = SimpleNamespace(
            title="Radio (Dum-Dum)",
            artists=("宋雨琦",),
            artist_ids=("e7385b1f-6356-45e0-ae5e-f690f19ec508",),
            album_artist="",
        )

        aliases = store.collect_for_music(music)

        assert len(calls) == 1, calls
        assert "宋雨琦" in aliases and "우기" in aliases
        record = shared.lookup("YUQI", path=db)
        assert record.mb_artist_id == "e7385b1f-6356-45e0-ae5e-f690f19ec508"
        assert {entry["value"] for entry in record.alias_entries} == {"宋雨琦", "우기"}


def test_collect_for_music_resolves_id_by_recording_anchor() -> None:
    with _temp_db() as db:
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []

        def handler(url: str, params: Dict[str, Any]) -> Any:
            if url.endswith("/ws/2/recording"):
                assert params["query"] == 'recording:"Radio (Dum-Dum)" AND artist:"YUQI"'
                return _MB_RECORDING_PAYLOAD
            if "/ws/2/artist/" in url:
                return _MB_ARTIST_BY_ID
            if url.endswith("/ws/2/artist"):
                return {"artists": []}  # 名字查询不命中
            raise AssertionError(url)

        store = _make_router_store(data, calls, handler)
        music = SimpleNamespace(
            title="Radio (Dum-Dum)",
            artists=("YUQI",),
            artist_ids=(),
            album_artist="",
        )

        aliases = store.collect_for_music(music)

        assert [url.rsplit("/", 1)[-1] for url, _ in calls] == [
            "artist",
            "recording",
            "e7385b1f-6356-45e0-ae5e-f690f19ec508",
        ]
        assert "宋雨琦" in aliases
        record = shared.lookup("YUQI", path=db)
        assert record.mb_artist_id == "e7385b1f-6356-45e0-ae5e-f690f19ec508"


def test_collect_for_music_falls_back_to_artist_or_alias_query() -> None:
    with _temp_db() as db:
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []

        def handler(url: str, params: Dict[str, Any]) -> Any:
            if url.endswith("/ws/2/recording"):
                return {"recordings": []}  # 锚点反查失败
            if url.endswith("/ws/2/artist"):
                return _MB_PAYLOAD  # 名字兜底命中
            raise AssertionError(url)

        store = _make_router_store(data, calls, handler)
        music = SimpleNamespace(
            title="Radio (Dum-Dum)",
            artists=("우기",),
            artist_ids=(),
            album_artist="",
        )

        aliases = store.collect_for_music(music)

        name_queries = [
            params["query"]
            for url, params in calls
            if url.endswith("/ws/2/artist")
        ]
        assert name_queries == ['alias:"우기" OR artist:"우기"']
        assert "宋雨琦" in aliases
        # alias 命中后以 MB 主名 YUQI 落库
        assert shared.lookup("YUQI", path=db) is not None


def test_collect_for_music_respects_budget() -> None:
    with _temp_db():
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_router_store(
            data,
            calls,
            lambda url, params: _MB_ARTIST_BY_ID,
            budget=0,
        )
        music = SimpleNamespace(
            title="Radio",
            artists=("YUQI",),
            artist_ids=("e7385b1f-6356-45e0-ae5e-f690f19ec508",),
            album_artist="",
        )

        assert store.collect_for_music(music) == ()
        assert calls == []


def test_collect_for_music_seven_day_cache_by_artist_id() -> None:
    with _temp_db() as db:
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_router_store(
            data, calls, lambda url, params: _MB_ARTIST_BY_ID
        )
        music = SimpleNamespace(
            title="Radio",
            artists=("YUQI",),
            artist_ids=("e7385b1f-6356-45e0-ae5e-f690f19ec508",),
            album_artist="",
        )

        store.collect_for_music(music)
        assert len(calls) == 1

        store.collect_for_music(music)
        assert len(calls) == 1  # 7 天内不重复查 MB

        _expire_mb_cache(db)
        store.collect_for_music(music)
        assert len(calls) == 2


def test_list_records_returns_all_sorted() -> None:
    with _temp_db():
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_store(data, calls)
        store.add_alias("Zeta", "z")
        store.add_alias("alpha", "a")

        records = store.list_records()
        assert [item["artist"] for item in records] == ["alpha", "Zeta"]
        assert records[0]["alias_count"] == 1
        assert records[0]["alias_entries"][0]["source"] == "manual"


# ---------------------------------------------------------------------------
# refresh_from_mb：手动新增不被 MB 阻塞
# ---------------------------------------------------------------------------
_MB_BUSY_PAYLOAD: Dict[str, Any] = {
    "error": "The MusicBrainz web server is currently busy. Please try again later."
}


@contextlib.contextmanager
def _fast_retry():
    """重试测试跳过真实退避等待。"""
    original = shared._sleep
    shared._sleep = lambda seconds: None
    try:
        yield
    finally:
        shared._sleep = original


def test_refresh_from_mb_succeeds_even_when_mb_always_busy() -> None:
    with _temp_db() as db, _fast_retry():
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_store(data, calls, payload=_MB_BUSY_PAYLOAD)

        result = store.refresh_from_mb("藤井风")

        assert result["success"] is True, result
        assert result["collected"] == 0, result
        assert "已创建艺人「藤井风」" in result["message"]
        assert "MusicBrainz 暂时不可用" in result["message"]
        assert result["record"]["artist"] == "藤井风"
        # 200+error 走完 1 次初始 + 3 次重试
        assert len(calls) == 4, calls
        # 库里已经建档
        record = shared.lookup("藤井风", path=db)
        assert record is not None
        assert record.primary_name == "藤井风"


def test_refresh_from_mb_collects_aliases_on_success() -> None:
    with _temp_db() as db:
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_router_store(data, calls, _make_artist_router(calls))

        result = store.refresh_from_mb("YUQI")

        assert result["success"] is True, result
        assert result["collected"] == 2, result
        assert result["message"] == "已采集 2 个别名"
        record = shared.lookup("YUQI", path=db)
        assert record is not None
        assert {entry["value"] for entry in record.alias_entries} == {"宋雨琦", "우기"}


def test_fetch_with_retry_retries_busy_payload_then_succeeds() -> None:
    with _temp_db(), _fast_retry():
        attempts: List[int] = []

        def flaky_fetch(url: str, params: Dict[str, Any], timeout: float) -> Any:
            attempts.append(1)
            if len(attempts) < 3:
                return _MB_BUSY_PAYLOAD
            return _MB_PAYLOAD

        payload, error = shared._fetch_with_retry(
            "https://musicbrainz.org/ws/2/artist", {}, 1.0, flaky_fetch
        )

        assert payload is _MB_PAYLOAD, error
        assert error == ""
        assert len(attempts) == 3


def test_refresh_from_mb_budget_exhausted_message() -> None:
    with _temp_db() as db:
        data = _FakePluginData()
        calls: List[Tuple[str, Dict[str, Any]]] = []
        store = _make_store(data, calls, budget=0)

        result = store.refresh_from_mb("藤井风")

        assert result["success"] is True, result
        assert result["collected"] == 0
        assert "已达每小时上限" in result["message"]
        assert calls == []  # 预算为 0，不联网
        assert shared.lookup("藤井风", path=db) is not None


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
