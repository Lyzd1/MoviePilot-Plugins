"""
酷狗音乐歌词源。

三步链路：
1. ``songsearch.kugou.com/song_search_v2`` 搜索，拿 ``FileHash``；
2. ``lyrics.kugou.com/search`` 用 hash 换 ``id + accesskey``；
3. ``lyrics.kugou.com/download`` 取 base64 LRC，校验 ``status == 200``。

``lyrics.kugou.com`` 按文档优先 https，失败回退 http。
"""

from __future__ import annotations

import base64
from typing import Any, Optional

from ..album import AlbumRef, AlbumTrack, album_candidate_score, album_search_terms
from ..httpclient import DeadlineExceeded, ProviderError
from ..log import logger
from ..match import rank_candidates, split_artists, to_optional_int
from ..models import Candidate, LyricsQuery, ProviderLyrics
from .base import BaseProvider

_SEARCH_URL = "https://songsearch.kugou.com/song_search_v2"
_ALBUM_SEARCH_URL = "https://mobiles.kugou.com/api/v3/search/album"
_ALBUM_DETAIL_URL = "https://mobiles.kugou.com/api/v3/album/song"
_ALBUM_SEARCH_LIMIT = 5
#: 酷狗专辑接口只认移动端 UA / Referer；mobilecdn、msearchcdn 两个老域名已不可用。
_ALBUM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X)",
    "Referer": "https://m.kugou.com/",
}
_TOKEN_URLS = (
    "https://lyrics.kugou.com/search",
    "http://lyrics.kugou.com/search",
)
_DOWNLOAD_URLS = (
    "https://lyrics.kugou.com/download",
    "http://lyrics.kugou.com/download",
)
_SEARCH_LIMIT = 10
_MAX_ATTEMPTS = 3


def _duration_seconds(value: Any) -> Optional[int]:
    """酷狗搜索返回秒，换票候选返回毫秒；按量级归一为整数秒。"""
    raw = to_optional_int(value)
    if raw is None:
        return None
    return round(raw / 1000) if raw > 1000 else raw


class KugouProvider(BaseProvider):
    """酷狗音乐（kugou）。"""

    name = "kugou"
    priority = 10

    def fetch(self, query: LyricsQuery, deadline: float) -> Optional[ProviderLyrics]:
        """搜索候选，逐个尝试换票下载。"""
        candidates = self._search(query, deadline)
        ranked = rank_candidates(query, candidates)

        for scored in ranked[:_MAX_ATTEMPTS]:
            cached = self._cached(scored)
            if cached:
                return cached
            original = self._fetch_lyric(scored.candidate, query, deadline)
            if original is None:
                continue
            result = self._finish(scored, original, None)
            if result:
                return result
        if not ranked:
            logger.debug(f"【多源歌词】kugou 无合适候选：{query.title}")
        return None

    # ------------------------------------------------------------------ #
    # 搜索
    # ------------------------------------------------------------------ #
    def _search(self, query: LyricsQuery, deadline: float) -> list[Candidate]:
        """调用 song_search_v2 并转换为候选；零结果时退回只搜歌名。

        新歌/中文歌手的「歌名 + 歌手」组合常搜不到，单独歌名反而能命中。
        """
        terms = []
        for variant in query.title_variants:
            if query.primary_artist:
                terms.append(f"{variant} {query.primary_artist}")
            terms.append(variant)
        merged: list[Candidate] = []
        seen: set[str] = set()
        for term in dict.fromkeys(terms):
            for candidate in self._search_term(term, deadline):
                if candidate.provider_id in seen:
                    continue
                seen.add(candidate.provider_id)
                merged.append(candidate)
            if merged and rank_candidates(query, merged):
                break
        return merged

    def _search_term(self, term: str, deadline: float) -> list[Candidate]:
        """用单个检索词调用 song_search_v2 并转换为候选。"""
        try:
            payload = self.http.get_json(
                _SEARCH_URL,
                params={
                    "filter": 2,
                    "platform": "WebFilter",
                    "keyword": term,
                    "pagesize": _SEARCH_LIMIT,
                    "page": 1,
                },
                deadline=deadline,
            )
        except DeadlineExceeded:
            raise
        except ProviderError as error:
            logger.warning(f"【多源歌词】kugou 搜索失败：{error}")
            return []
        if not isinstance(payload, dict):
            logger.warning("【多源歌词】kugou 搜索响应结构异常")
            return []
        if payload.get("error_code") not in (0, None):
            logger.warning(
                f"【多源歌词】kugou 搜索失败：error_code={payload.get('error_code')}"
            )
            return []

        lists = ((payload.get("data") or {}).get("lists")) or []
        candidates: list[Candidate] = []
        seen: set[str] = set()
        for item in lists:
            if not isinstance(item, dict):
                continue
            file_hash = str(item.get("FileHash") or "").strip()
            if not file_hash or file_hash in seen:
                continue
            seen.add(file_hash)
            file_name = str(item.get("FileName") or "").strip()
            title = file_name
            artist_hint = ""
            if " - " in file_name:
                artist_hint, _, title = file_name.partition(" - ")
            title = title.strip()
            if not title:
                continue
            artists = split_artists(item.get("SingerName")) or split_artists(artist_hint)
            candidates.append(
                Candidate(
                    title=title,
                    artists=artists,
                    album=str(item.get("AlbumName") or "").strip(),
                    duration=_duration_seconds(item.get("Duration")),
                    provider_id=file_hash,
                    extra={"file_hash": file_hash},
                )
            )
        logger.debug(f"【多源歌词】kugou 搜索 {term!r} 返回 {len(candidates)} 条")
        return candidates

    # ------------------------------------------------------------------ #
    # 换票 + 下载
    # ------------------------------------------------------------------ #
    def _fetch_lyric(
        self,
        candidate: Candidate,
        query: LyricsQuery,
        deadline: float,
    ) -> Optional[str]:
        """用搜索候选的 FileHash 换票并下载 LRC。"""
        file_hash = str(candidate.extra.get("file_hash") or candidate.provider_id)
        token_payload = self._get_json_with_fallback(
            _TOKEN_URLS,
            {
                "ver": 1,
                "man": "yes",
                "client": "mobi",
                "hash": file_hash,
            },
            deadline,
            label="换票",
        )
        if token_payload is None:
            return None
        token_candidate = self._pick_token_candidate(token_payload, query)
        if token_candidate is None:
            logger.debug(f"【多源歌词】kugou 换票无候选 hash={file_hash}")
            return None

        lyric_id = str(token_candidate.provider_id)
        accesskey = str(token_candidate.extra.get("accesskey") or "")
        download_payload = self._get_json_with_fallback(
            _DOWNLOAD_URLS,
            {
                "ver": 1,
                "client": "iphone",
                "fmt": "lrc",
                "charset": "utf8",
                "id": lyric_id,
                "accesskey": accesskey,
            },
            deadline,
            label="下载",
        )
        if not isinstance(download_payload, dict):
            return None
        status = download_payload.get("status")
        if str(status) != "200":
            logger.warning(
                f"【多源歌词】kugou 下载失败 hash={file_hash} id={lyric_id}：status={status}"
            )
            return None
        content = download_payload.get("content") or ""
        if not str(content).strip():
            logger.debug(f"【多源歌词】kugou 下载内容为空 id={lyric_id}")
            return None
        try:
            decoded = base64.b64decode(str(content), validate=False).decode(
                "utf-8", errors="ignore"
            )
        except (ValueError, TypeError) as error:
            logger.warning(f"【多源歌词】kugou base64 解码失败 id={lyric_id}：{error}")
            return None
        if not decoded.strip():
            return None
        logger.debug(
            f"【多源歌词】kugou 下载成功 hash={file_hash} id={lyric_id} "
            f"长度={len(decoded)}"
        )
        return decoded

    def _get_json_with_fallback(
        self,
        urls: tuple[str, ...],
        params: dict[str, Any],
        deadline: float,
        label: str,
    ) -> Optional[Any]:
        """按顺序尝试 https/http，全部失败时记 warning 并返回 None。"""
        last_error: Optional[ProviderError] = None
        for index, url in enumerate(urls):
            try:
                return self.http.get_json(url, params=params, deadline=deadline)
            except DeadlineExceeded:
                raise
            except ProviderError as error:
                last_error = error
                logger.debug(
                    f"【多源歌词】kugou {label} {url} 失败（{index + 1}/{len(urls)}）：{error}"
                )
        if last_error is not None:
            logger.warning(f"【多源歌词】kugou {label}全部失败：{last_error}")
        return None

    @staticmethod
    def _pick_token_candidate(payload: Any, query: LyricsQuery) -> Optional[Candidate]:
        """从换票结果中挑选与查询最匹配的候选；没有更好依据时取第一条。"""
        if not isinstance(payload, dict) or str(payload.get("status")) != "200":
            return None
        raw_candidates = payload.get("candidates") or []
        token_candidates: list[Candidate] = []
        for item in raw_candidates:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            token_candidates.append(
                Candidate(
                    title=str(item.get("song") or "").strip(),
                    artists=split_artists(item.get("singer")),
                    album="",
                    duration=_duration_seconds(item.get("duration")),
                    provider_id=str(item.get("id")),
                    extra={
                        "accesskey": str(item.get("accesskey") or ""),
                        "hash": str(item.get("hash") or ""),
                    },
                )
            )
        if not token_candidates:
            return None
        ranked = rank_candidates(query, token_candidates)
        if ranked:
            return ranked[0].candidate
        # 多个换票候选但都无法与查询对齐时不做“取第一条”的猜测；
        # 只有一个候选时不存在歧义，可以继续尝试下载。
        if len(token_candidates) == 1:
            return token_candidates[0]
        logger.debug(f"【多源歌词】kugou 换票候选均未通过匹配：{query.title}")
        return None

    # ------------------------------------------------------------------ #
    # 专辑兜底
    # ------------------------------------------------------------------ #
    def resolve_album(self, query: LyricsQuery, deadline: float) -> Optional[AlbumRef]:
        """按专辑名 + 艺人搜索酷狗专辑，并拉取曲目表。"""
        if not query.album:
            return None
        best: Optional[AlbumRef] = None
        best_score = 0
        try:
            for term in self._album_terms(query):
                payload = self.http.get_json(
                    _ALBUM_SEARCH_URL,
                    params={
                        "keyword": term,
                        "page": 1,
                        "pagesize": _ALBUM_SEARCH_LIMIT,
                        "format": "json",
                    },
                    headers=_ALBUM_HEADERS,
                    deadline=deadline,
                )
                albums = ((payload or {}).get("data") or {}).get("info") or []
                for item in albums:
                    ref = self._album_from_search(item)
                    if ref is None:
                        continue
                    score = album_candidate_score(query, ref)
                    if score <= best_score:
                        continue
                    best, best_score = ref, score
                if best is not None:
                    break
        except DeadlineExceeded:
            raise
        except ProviderError as error:
            logger.debug(f"【多源歌词】kugou 专辑搜索失败：{error}")
            return None
        if best is None:
            logger.debug(f"【多源歌词】kugou 无可用专辑：{query.album}")
            return None
        tracks = self._album_tracks(best.album_id, deadline)
        if not tracks:
            return None
        return AlbumRef(
            provider=self.name,
            album_id=best.album_id,
            title=best.title,
            artists=best.artists,
            tracks=tuple(tracks),
        )

    def fetch_album_track(self, track: AlbumTrack, deadline: float) -> Optional[ProviderLyrics]:
        """按专辑曲目的 FileHash 换票并下载 LRC。"""
        candidate = Candidate(
            title=track.title,
            artists=tuple(track.artists or ()),
            album="",
            duration=track.duration,
            provider_id=track.provider_id,
            extra=dict(track.extra or {}),
        )
        query = LyricsQuery(
            title=track.title,
            artists=tuple(track.artists or ()),
            duration=track.duration,
        )
        original = self._fetch_lyric(candidate, query, deadline)
        if not original:
            return None
        return self._album_finish(track, original, None)

    @staticmethod
    def _album_terms(query: LyricsQuery) -> list[str]:
        """专辑检索词：专辑名变体 + 主名/别名艺人（含退化到只搜专辑名）。"""
        return album_search_terms(query)

    @staticmethod
    def _album_from_search(item: Any) -> Optional[AlbumRef]:
        """把酷狗专辑搜索结果投影为待补曲目表的 AlbumRef。"""
        if not isinstance(item, dict) or not item.get("albumid"):
            return None
        name = str(item.get("albumname") or "").strip()
        if not name:
            return None
        return AlbumRef(
            provider="kugou",
            album_id=str(item.get("albumid")),
            title=name,
            artists=split_artists(item.get("singername")),
            declared_count=to_optional_int(item.get("songcount")),
        )

    def _album_tracks(self, album_id: str, deadline: float) -> list[AlbumTrack]:
        """拉取酷狗专辑曲目表。

        酷狗专辑接口不返回碟号/曲序，只能把返回顺序当作曲序；这也是对齐时必须
        用时长复核的原因。
        """
        try:
            payload = self.http.get_json(
                _ALBUM_DETAIL_URL,
                params={
                    "albumid": album_id,
                    "page": 1,
                    "pagesize": -1,
                    "format": "json",
                },
                headers=_ALBUM_HEADERS,
                deadline=deadline,
            )
        except DeadlineExceeded:
            raise
        except ProviderError as error:
            logger.debug(f"【多源歌词】kugou 专辑详情失败 id={album_id}：{error}")
            return []
        songs = ((payload or {}).get("data") or {}).get("info") or []
        tracks: list[AlbumTrack] = []
        for index, song in enumerate(songs, start=1):
            if not isinstance(song, dict):
                continue
            file_hash = str(song.get("hash") or "").strip()
            if not file_hash:
                continue
            file_name = str(song.get("filename") or "").strip()
            artist_hint = ""
            title = file_name
            if " - " in file_name:
                artist_hint, _, title = file_name.partition(" - ")
            title = title.strip()
            if not title:
                continue
            tracks.append(
                AlbumTrack(
                    title=title,
                    artists=split_artists(artist_hint),
                    disc=None,
                    index=index,
                    duration=_duration_seconds(song.get("duration")),
                    provider_id=file_hash,
                    extra={"file_hash": file_hash},
                )
            )
        logger.debug(
            f"【多源歌词】kugou 专辑 {album_id} 曲目 {len(tracks)} 首"
        )
        return tracks
