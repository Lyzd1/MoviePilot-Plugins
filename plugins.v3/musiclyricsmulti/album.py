"""
专辑级兜底：整张曲目表的准入、命名比对与本地曲目对齐。

设计边界：

- 只做「纯计算」，不发网络请求；各 Provider 负责把站点专辑与曲目表取回来。
- 曲目对齐以「碟号 + 曲序」为主键，时长只做校验与无曲序时的唯一命中判据。
  同一专辑出现两首时长完全相同的曲目（如 182s / 182s）时，时长单独无法区分，
  必须让曲序决定；两者都不成立时宁可放弃，也不贴错歌词。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from .match import album_key, normalize_artist
from .models import LyricsQuery

#: 时长校验容差（秒）：超过该值视为不同版本/不同曲目
ALBUM_DURATION_TOLERANCE = 2

#: 专辑命中依据
ALBUM_REASON_TRACK = "曲序对齐"
ALBUM_REASON_DURATION = "时长对齐"

def _compatible(left: str, right: str) -> bool:
    """两个归一化专辑名是否相等或互相包含。"""
    if not left or not right:
        return False
    return left == right or left in right or right in left


def album_name_matches(query: LyricsQuery, album_title: str) -> bool:
    """专辑名是否与查询的本体/别名任一写法兼容（允许 27 ↔ 二十七 (27)）。"""
    candidate = album_key(album_title)
    if not candidate:
        return False
    return any(
        _compatible(album_key(variant), candidate)
        for variant in query.album_variants
        if album_key(variant)
    )


def artist_matches(query: LyricsQuery, album_artists: Sequence[str]) -> bool:
    """专辑艺人是否与查询的主名或别名命中（任一写法相同/包含即可）。"""
    expected: list[set[str]] = []
    for name in (*query.album_artists, *query.artist_aliases):
        keys = normalize_artist(name)
        if keys and keys not in expected:
            expected.append(keys)
    candidate: list[set[str]] = []
    for name in album_artists:
        keys = normalize_artist(name)
        if keys:
            candidate.append(keys)
    if not expected or not candidate:
        return False
    return any(
        any(_compatible(a, b) for a in left for b in right)
        for left in expected
        for right in candidate
    )


@dataclass(frozen=True)
class AlbumTrack:
    """
    站点专辑中的一首曲目。

    :param title: 曲名
    :param artists: 曲目艺人（源未提供时为空）
    :param disc: 碟号；源未提供时为 None
    :param index: 曲序（碟内序号）；源未提供时为 None
    :param duration: 时长（整数秒）；源未提供时为 None
    :param provider_id: 该源内的曲目标识，用于直接取词
    :param extra: 取词所需的附加字段
    """

    title: str
    artists: tuple[str, ...] = ()
    disc: Optional[int] = None
    index: Optional[int] = None
    duration: Optional[int] = None
    provider_id: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AlbumRef:
    """
    某个源上认定为同一张专辑的曲目表。

    :param provider: 源名称
    :param album_id: 该源内的专辑标识
    :param title: 专辑名
    :param artists: 专辑艺人
    :param tracks: 按站点返回顺序排列的曲目表
    :param declared_count: 站点声明的曲目数（曲目表尚未拉取时使用）
    """

    provider: str
    album_id: str
    title: str
    artists: tuple[str, ...]
    tracks: tuple[AlbumTrack, ...] = ()
    declared_count: Optional[int] = None

    @property
    def track_count(self) -> int:
        """曲目总数：优先取实际曲目表长度，其次取站点声明值。"""
        if self.tracks:
            return len(self.tracks)
        return int(self.declared_count or 0)


def album_search_terms(query: LyricsQuery, artist_limit: int = 2, limit: int = 6) -> list[str]:
    """
    构造专辑检索词：专辑名变体 + 艺人（主名与别名都试），最后退化到只搜专辑名。

    站点对「英文艺人 + 中文专辑」的组合经常零结果（酷狗「27 YUQI」查不到、
    「27 宋雨琦」能查到），因此别名必须参与检索词，而不只是参与打分。
    """
    artists: list[str] = []
    for raw in (*query.album_artists, *query.artist_aliases):
        text = str(raw or "").strip()
        if text and text not in artists:
            artists.append(text)
    artists = artists[:artist_limit]

    terms: list[str] = []
    for variant in query.album_variants:
        for artist in artists:
            terms.append(f"{variant} {artist}")
        terms.append(variant)
    return list(dict.fromkeys(term for term in terms if term.strip()))[:limit]


def album_candidate_score(query: LyricsQuery, album: AlbumRef) -> int:
    """
    给一张站点专辑打分；返回 0 表示不可用（艺人未命中或曲目数明显不符）。

    - 艺人命中是硬门槛；
    - 宿主给了 total_tracks 时，曲目数必须完全相等；
    - 专辑名兼容与曲目数精确各加分；两者都不成立时拒绝（避免同艺人其它专辑）。
    """
    if not artist_matches(query, album.artists):
        return 0
    name_hit = album_name_matches(query, album.title)
    count_hit = query.total_tracks is not None and album.track_count == query.total_tracks
    if query.total_tracks is not None and not count_hit:
        return 0
    if not name_hit and not count_hit:
        return 0
    return 40 + (30 if count_hit else 0) + (20 if name_hit else 0)


def _duration_compatible(expected: Optional[int], actual: Optional[int]) -> bool:
    """时长是否在容差内；任一侧未知时不做否定判断。"""
    if expected is None or actual is None:
        return True
    return abs(int(expected) - int(actual)) <= ALBUM_DURATION_TOLERANCE


def align_album_track(
    query: LyricsQuery,
    tracks: Sequence[AlbumTrack],
) -> Optional[tuple[AlbumTrack, str]]:
    """
    在站点曲目表中定位当前本地曲目。

    对齐顺序：

    1. 曲序（碟号一致时更严格）→ 若曲序命中多条，再用时长收敛；
    2. 无曲序或曲序未命中时，用时长唯一命中；
    3. 仍不唯一则返回 None（宁缺勿错）。

    :param query: 当前曲目的查询条件
    :param tracks: 站点曲目表
    :return: ``(曲目, 命中依据)``；无法确定时返回 None
    """
    if not tracks:
        return None

    if query.track_number is not None:
        indexed = [
            track
            for track in tracks
            if track.index == query.track_number
            and (
                query.disc_number is None
                or track.disc is None
                or track.disc == query.disc_number
            )
        ]
        if len(indexed) > 1:
            indexed = [
                track for track in indexed if _duration_compatible(query.duration, track.duration)
            ]
        if len(indexed) == 1:
            track = indexed[0]
            if not _duration_compatible(query.duration, track.duration):
                return None
            evidence = f"曲序 {track.index}"
            if query.duration and track.duration:
                evidence += f"｜{query.duration}s={track.duration}s"
            return track, f"{ALBUM_REASON_TRACK}（{evidence}）"

    if query.duration:
        matched = [
            track
            for track in tracks
            if _duration_compatible(query.duration, track.duration)
            and track.duration is not None
        ]
        if len(matched) == 1:
            track = matched[0]
            return track, f"{ALBUM_REASON_DURATION}（{query.duration}s={track.duration}s）"

    return None
