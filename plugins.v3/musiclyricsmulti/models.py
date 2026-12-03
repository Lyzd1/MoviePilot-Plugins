"""
多源歌词插件的数据模型。

只放纯数据结构，不依赖 MoviePilot 运行时，便于离线单测直接导入。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any, Optional

_BRACKET_RE = re.compile(r"[\(（\[【]([^\)）\]】]*)[\)）\]】]")
_INNER_BRACKET_RE = re.compile(r"[\(（]([^\)）]+)[\)）]")


def _title_forms(value: object) -> list[str]:
    """把单个名称展开为检索变体：原串、括号内写法、去掉括号的主体。"""
    text = str(value or "").strip()
    if not text:
        return []
    forms: list[str] = [text]
    for inner in _INNER_BRACKET_RE.findall(text):
        inner = inner.strip()
        if inner and len(inner) > 1:
            forms.append(inner)
    outer = re.sub(r"\s+", " ", _INNER_BRACKET_RE.sub(" ", text)).strip()
    if outer and outer != text:
        forms.append(outer)
    return forms


@dataclass(frozen=True)
class LyricsQuery:
    """
    一次歌词检索的标准化查询条件（来自 MetaMusic / MusicInfo）。

    :param title: 歌名（原始文本，不做繁简或去括号改写）
    :param artists: 歌曲艺术家列表，已去空
    :param album: 专辑名，未知时为空串
    :param album_artist: 专辑艺术家，未知时为空串
    :param duration: 时长（整数秒），未知时为 None
    :param artist_aliases: 艺人的其它合法写法（来自别名库与宿主 enrich），未知时为空
    :param artist_ids: 艺人外部 id（MusicBrainz artist id），未知时为空
    :param title_aliases: 同一曲目的其它标题写法（MusicBrainz 录音别名等）
    :param album_aliases: 专辑的其它标题写法（发行组别名等）
    :param disc_number: 曲目所属碟号，未知时为 None
    :param track_number: 曲目在所属碟中的序号，未知时为 None
    :param total_tracks: 所属发行版本的曲目总数，未知时为 None
    """

    title: str
    artists: tuple[str, ...] = ()
    album: str = ""
    album_artist: str = ""
    duration: Optional[int] = None
    artist_aliases: tuple[str, ...] = ()
    artist_ids: tuple[str, ...] = ()
    title_aliases: tuple[str, ...] = ()
    album_aliases: tuple[str, ...] = ()
    disc_number: Optional[int] = None
    track_number: Optional[int] = None
    total_tracks: Optional[int] = None

    @property
    def title_variants(self) -> tuple[str, ...]:
        """返回检索用的歌名变体。

        MusicBrainz 会把曲名规范成「中文（English）」这类双语形式，而歌词站点通常只
        登记其中一种写法。这里同时给出原串、括号内别名、去掉括号的主体名与宿主
        提供的标题别名（录音别名），由各源逐个尝试，避免整首因名称写法不一致而查不到。
        """
        variants: list[str] = []
        for raw in (self.title, *self.title_aliases):
            variants.extend(_title_forms(raw))
        return tuple(dict.fromkeys(variants))

    @property
    def album_variants(self) -> tuple[str, ...]:
        """返回专辑级检索使用的名称变体（本体 + 专辑别名 + 括号拆分）。"""
        variants: list[str] = []
        for raw in (self.album, *self.album_aliases):
            variants.extend(_title_forms(raw))
        return tuple(dict.fromkeys(variants))

    def without_aliases(self) -> "LyricsQuery":
        """返回剔除全部别名后的查询：用于严格单曲层（标题只拆括号、艺人只用主名）。"""
        return replace(self, title_aliases=(), artist_aliases=())

    @property
    def primary_artist(self) -> str:
        """返回搜索时优先使用的艺术家名。"""
        if self.artists:
            return self.artists[0]
        return self.album_artist

    @property
    def album_artists(self) -> tuple[str, ...]:
        """返回专辑级检索使用的艺人候选：专辑艺人优先，其次曲目艺人。"""
        names: list[str] = []
        for raw in (self.album_artist, *self.artists):
            text = str(raw or "").strip()
            if text and text not in names:
                names.append(text)
        return tuple(names)

    @property
    def all_artist_names(self) -> tuple[str, ...]:
        """返回主名 + 别名的合并列表，按归一化去重，主名在前。

        去重键使用 ``match.normalize_artist`` 产生的集合：只有归一化结果完全
        是已出现名称子集时才算重复，从而保留「宋雨琦 (YUQI)」这类含多个写法
        的原始条目。
        """
        from .match import normalize_artist

        names: list[str] = []
        seen: list[set[str]] = []
        for raw in (*self.artists, *self.artist_aliases):
            text = str(raw or "").strip()
            if not text:
                continue
            normalized = normalize_artist(text)
            if not normalized:
                continue
            if any(normalized <= keys for keys in seen):
                continue
            seen.append(normalized)
            names.append(text)
        return tuple(names)


@dataclass
class Candidate:
    """
    单个歌词源搜索返回的一条曲目候选。

    :param title: 源返回的歌名
    :param artists: 源返回的艺术家（可能已按分隔符拆开）
    :param album: 源返回的专辑名
    :param duration: 源返回的时长（整数秒），未知时为 None
    :param provider_id: 该源内的曲目标识（数字 ID / songmid / hash）
    :param extra: 该源取词所需的附加字段，由各 Provider 自行解释
    """

    title: str
    artists: tuple[str, ...] = ()
    album: str = ""
    duration: Optional[int] = None
    provider_id: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class LyricPayload:
    """
    某源成功取得的歌词原文与翻译轨。

    :param provider: 源名称（netease / qqmusic / kugou）
    :param provider_id: 该源内的曲目标识
    :param title: 命中候选的歌名，仅用于日志
    :param original_lrc: 原文歌词，可能是带时间轴 LRC，也可能是纯文本
    :param translation_lrc: 独立翻译轨，源未提供时为 None
    """

    provider: str
    provider_id: str
    title: str
    original_lrc: str
    translation_lrc: Optional[str] = None


@dataclass
class ProviderLyrics:
    """
    Provider 返回给插件层的最终结果，附带本曲匹配分。

    :param payload: 歌词内容
    :param match_score: 0-100 的整数匹配分
    :param provider_priority: 源优先级，数值越大越优先（宿主取最大值）
    :param match_reason: 命中依据（如「时长兜底」「专辑对齐」），正常标题命中时为空
    """

    payload: LyricPayload
    match_score: int
    provider_priority: int
    match_reason: str = ""
