# -*- coding: utf-8 -*-
"""
MusicTagGuard 元数据补全（P2）：封面 / 年份 / 总碟数 / 碟号。

纯逻辑 + 注入式网络，不依赖 MoviePilot：

1. ``score_candidate`` / ``best_candidate`` / ``accepts``：候选打分与裁决；
2. ``cover_url_for``：Cover Art Archive 候选 URL 顺序；
3. ``updates_from_album`` / ``updates_from_douban``：只补空字段的写回映射；
4. :class:`Enricher`：按 MusicBrainz → AI 裁决 → 豆瓣 → TheAudioDB 的顺序补全。

所有网络调用由调用方注入并自带超时/异常保护：任何失败返回 ``None``，
绝不抛异常、不阻塞整理；只生成内存字段更新，不写文件、不下载图片。
"""

from __future__ import annotations

import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:  # 包内导入 / 测试直连插件目录两种方式都支持
    from . import ai as ai_stage
    from .gate import gate_cache_key
except ImportError:  # pragma: no cover - 测试路径
    import ai as ai_stage  # type: ignore
    from gate import gate_cache_key  # type: ignore

_MB_WS_ROOT = "https://musicbrainz.org/ws/2"
_MB_WS_ROOTS = ("https://musicbrainz.org/ws/2", "https://beta.musicbrainz.org/ws/2")
_CAA_ROOT = "https://coverartarchive.org"
_THEAUDIODB_ROOT = "https://theaudiodb.com/api/v1/json/2"

#: 可直接写回 meta/info 的补全字段
ENRICH_FIELDS = ("cover_url", "year", "release_date", "total_tracks", "total_discs")

#: 触发补全的缺失项（gate.missing）
TRIGGER_MISSING = frozenset({"cover", "year（标签）", "total_discs", "disc"})


@dataclass
class EnrichCandidate:
    """MusicBrainz 候选（release-group 粒度，含打分）。"""

    rgid: str
    title: Optional[str] = None
    artist: Optional[str] = None
    year: Optional[int] = None
    track_count: Optional[int] = None
    duration: Optional[float] = None
    score: float = 0.0


@dataclass
class EnrichResult:
    """补全结果；updates 可直接交给 ``ai.apply_updates``（disc_numbers 由调用方展开）。"""

    updates: Dict[str, Any]
    source: str
    evidence: str = ""


# --------------------------------------------------------------------------- #
# 通用读取
# --------------------------------------------------------------------------- #
def _get(obj: Any, name: str, default: Any = None) -> Any:
    """同时支持对象属性与 dict 的字段读取。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _as_int(value: Any) -> Optional[int]:
    try:
        if value in (None, "", 0, "0"):
            return None
        return int(str(value)[:4]) if isinstance(value, str) and len(str(value)) > 4 else int(value)
    except (TypeError, ValueError):
        return None


def _norm_title(text: Any) -> str:
    """标题归一（仅保留字母数字与汉字），用于专辑名匹配。"""
    import re
    import unicodedata

    value = unicodedata.normalize("NFKC", str(text or ""))
    for dash in "‐‑‒–—―−":
        value = value.replace(dash, "-")
    return re.sub(r"[^0-9a-z㐀-䶿一-鿿豈-﫿]", "", value.casefold())


def _title_compatible(left: Any, right: Any) -> bool:
    """归一后完全相等或互相包含。"""
    a, b = _norm_title(left), _norm_title(right)
    if not a or not b:
        return False
    return a == b or a in b or b in a


def _track_duration(track: Any) -> Optional[float]:
    value = _get(track, "duration")
    try:
        return float(value) if value else None
    except (TypeError, ValueError):
        return None


def _album_duration(album: Any) -> Optional[float]:
    if album is None:
        return None
    direct = _get(album, "duration")
    if direct:
        try:
            return float(direct)
        except (TypeError, ValueError):
            pass
    durations = [_track_duration(item) for item in (_get(album, "tracks") or [])]
    durations = [item for item in durations if item]
    return sum(durations) if durations else None


# --------------------------------------------------------------------------- #
# 纯函数：打分 / 裁决 / 接受
# --------------------------------------------------------------------------- #
def _track_sort_key(facts: Any) -> Tuple[int, int, str]:
    disc = _get(facts, "disc")
    track = _get(facts, "track")
    return (int(disc or 1), int(track or 0), str(_get(facts, "path") or ""))


def score_candidate(
    gate_facts: Any,
    candidate: EnrichCandidate,
    album_tracks: Optional[Sequence[Any]] = None,
) -> float:
    """
    候选打分（0-1）：

    - 曲目数差 0 → +0.4；差 1 → +0.2；
    - 总时长相对误差 <2% → +0.3；<5% → +0.15；
    - 提供专辑曲目时：按曲序比较时长，差 ≤3s 的比例 × 0.3。
    """
    score = 0.0
    dir_count = _get(gate_facts, "track_count")
    cand_count = candidate.track_count
    if isinstance(dir_count, int) and isinstance(cand_count, int):
        diff = abs(dir_count - cand_count)
        if diff == 0:
            score += 0.4
        elif diff == 1:
            score += 0.2

    dir_duration = _get(gate_facts, "total_duration") or 0.0
    cand_duration = candidate.duration
    try:
        dir_duration = float(dir_duration)
        cand_duration = float(cand_duration) if cand_duration else None
    except (TypeError, ValueError):
        dir_duration, cand_duration = 0.0, None
    if dir_duration > 0 and cand_duration:
        relative = abs(cand_duration - dir_duration) / max(cand_duration, dir_duration)
        if relative < 0.02:
            score += 0.3
        elif relative < 0.05:
            score += 0.15

    tracks = list(album_tracks or [])
    if tracks:
        file_durations = [
            _track_duration(item)
            for item in sorted(_get(gate_facts, "files") or [], key=_track_sort_key)
        ]
        file_durations = [item for item in file_durations if item]
        track_durations = [_track_duration(item) for item in tracks]
        track_durations = [item for item in track_durations if item]
        pairs = min(len(file_durations), len(track_durations))
        if pairs:
            matched = sum(
                1 for left, right in zip(file_durations, track_durations)
                if abs(left - right) <= 3.0
            )
            score += (matched / pairs) * 0.3

    return round(min(score, 1.0), 4)


def best_candidate(
    candidates: Sequence[EnrichCandidate],
    gate_facts: Any,
) -> Tuple[Optional[EnrichCandidate], List[EnrichCandidate]]:
    """返回最高分候选，以及与其差距 <0.1 的并列候选（含最高分本身）。"""
    scored: List[Tuple[float, EnrichCandidate]] = []
    for item in candidates or []:
        score = score_candidate(gate_facts, item)
        item.score = score
        scored.append((score, item))
    if not scored:
        return None, []
    best_score = max(score for score, _ in scored)
    best = next(item for score, item in scored if score == best_score)
    tied = [item for score, item in scored if best_score - score < 0.1]
    tied.sort(key=lambda item: item.score, reverse=True)
    return best, tied


def track_match_ratio(gate_facts: Any, candidate: EnrichCandidate) -> float:
    """候选曲目数与目录曲目数的匹配比例（0-1）。"""
    dir_count = _get(gate_facts, "track_count")
    cand_count = candidate.track_count
    if not isinstance(dir_count, int) or not isinstance(cand_count, int) or dir_count <= 0:
        return 0.0
    return max(0.0, 1.0 - abs(dir_count - cand_count) / max(dir_count, cand_count))


def accepts(
    candidate: EnrichCandidate,
    gate_facts: Any,
    min_score: float = 0.55,
    min_track_match: float = 0.7,
) -> bool:
    """候选是否达到采纳门槛（分数 + 曲目匹配比例）。"""
    score = score_candidate(gate_facts, candidate)
    return score >= min_score and track_match_ratio(gate_facts, candidate) >= min_track_match


# --------------------------------------------------------------------------- #
# 纯函数：封面 URL / 字段映射
# --------------------------------------------------------------------------- #
def cover_url_for(rgid: str, release_id: Optional[str] = None) -> List[str]:
    """Cover Art Archive 候选 URL 顺序：release-group front-500 → release front-500。"""
    urls: List[str] = []
    if rgid:
        urls.append(f"{_CAA_ROOT}/release-group/{urllib.parse.quote(str(rgid))}/front-500")
    if release_id:
        urls.append(f"{_CAA_ROOT}/release/{urllib.parse.quote(str(release_id))}/front-500")
    return urls


def is_musicbrainz_source(source: Any) -> bool:
    """判断 media_source 是否表示 MusicBrainz（兼容枚举、枚举 .value 与字符串）。"""
    if source is None:
        return False
    if isinstance(source, str):
        return source.strip().casefold() == "musicbrainz"
    value = getattr(source, "value", None)
    if isinstance(value, str) and value.strip().casefold() == "musicbrainz":
        return True
    name = getattr(source, "name", None)
    if isinstance(name, str) and name.strip().casefold() == "musicbrainz":
        return True
    return str(source).strip().casefold() in {"musicbrainz", "mediasource.musicbrainz"}


def musicbrainz_rgid(info: Any) -> Optional[str]:
    """从 info 取可拼封面的 MusicBrainz release-group id；没有则返回 None。"""
    rgid = _get(info, "musicbrainz_release_group_id")
    if rgid is not None and str(rgid).strip():
        return str(rgid).strip()
    if is_musicbrainz_source(_get(info, "media_source")):
        media_id = _get(info, "media_id")
        if media_id is not None and str(media_id).strip():
            return str(media_id).strip()
    return None


def cover_url_for_rgid(rgid: Any, base: Optional[str] = None) -> Optional[str]:
    """纯字符串拼接 release-group front-500 地址；不发网络请求。"""
    text = str(rgid or "").strip()
    if not text:
        return None
    root = str(base or _CAA_ROOT).rstrip("/")
    return f"{root}/release-group/{urllib.parse.quote(text)}/front-500"


def fill_cover_url(info: Any, base: Optional[str] = None) -> Optional[str]:
    """
    若 info.cover_url 为空，按 MusicBrainz 身份补一个 CAA 封面 URL。

    - 绝不覆盖已有非空值；无 rgid / 非 MB 来源不动；
    - 纯字符串拼接，不发起网络请求、不探测、不下载；
    - 返回写入的 URL；未写入返回 None。
    """
    if info is None:
        return None
    current = _get(info, "cover_url")
    if current is not None and str(current).strip():
        return None
    url = cover_url_for_rgid(musicbrainz_rgid(info), base)
    if not url:
        return None
    try:
        setattr(info, "cover_url", url)
    except Exception:
        return None
    return url


def _disc_map(album: Any, gate_files: Sequence[Any]) -> Dict[str, int]:
    """按曲序为缺碟号的文件匹配 disc_number（碟号唯一时才采用）。"""
    tracks = list(_get(album, "tracks") or [])
    if not tracks:
        return {}
    mapping: Dict[str, int] = {}
    for facts in gate_files or []:
        if _get(facts, "disc") is not None:
            continue
        track = _get(facts, "track")
        if track is None:
            continue
        matches = [
            item for item in tracks if _get(item, "track_number") == track
        ]
        if len(matches) > 1:
            # 多碟时曲号会重排：再用时长（±3s）缩小到唯一一张碟。
            duration = _track_duration(facts)
            if duration:
                narrowed = [
                    item for item in matches
                    if _track_duration(item) is not None
                    and abs((_track_duration(item) or 0.0) - duration) <= 3.0
                ]
                if narrowed:
                    matches = narrowed
        discs = {
            _get(item, "disc_number") for item in matches if _get(item, "disc_number")
        }
        if len(discs) == 1:
            name = Path(str(_get(facts, "path") or "")).name
            if name:
                mapping[name] = int(next(iter(discs)))
    return mapping


def updates_from_album(album: Any, gate_files: Sequence[Any]) -> Dict[str, Any]:
    """
    从专辑详情生成写回字段（只补空）：

    - ``cover_url`` / ``year`` / ``release_date`` / ``total_tracks`` / ``total_discs``；
    - ``disc_numbers``：{文件名: 碟号}，仅针对原 disc 为空的文件，由调用方展开。
    """
    updates: Dict[str, Any] = {}
    if album is None:
        return updates

    cover = _get(album, "cover_url")
    if cover:
        updates["cover_url"] = cover

    gate_files = list(gate_files or [])
    has_year = any(_get(facts, "year") for facts in gate_files)
    year = _as_int(_get(album, "year")) if not has_year else None
    if year:
        updates["year"] = year

    release_date = _get(album, "release_date")
    if release_date:
        updates["release_date"] = str(release_date)

    total_tracks = _as_int(_get(album, "track_count") or _get(album, "total_tracks"))
    if total_tracks:
        updates["total_tracks"] = total_tracks

    if all(_get(facts, "total_discs") is None for facts in gate_files):
        total_discs = _as_int(_get(album, "total_discs"))
        if total_discs:
            updates["total_discs"] = total_discs

    disc_numbers = _disc_map(album, gate_files)
    if disc_numbers:
        updates["disc_numbers"] = disc_numbers
    return updates


def updates_from_douban(info: Any) -> Dict[str, Any]:
    """豆瓣音乐结果 → 写回字段（cover_url / year）。"""
    updates: Dict[str, Any] = {}
    cover = _get(info, "cover_url") or _get(info, "cover")
    if cover:
        updates["cover_url"] = str(cover)
    year = _as_int(_get(info, "year"))
    if year:
        updates["year"] = year
    return updates


def select_updates(
    updates: Dict[str, Any],
    meta: Any,
    info: Any,
    *,
    file_name: Optional[str] = None,
    file_facts: Any = None,
    cover_ok: bool = False,
) -> Dict[str, Any]:
    """过滤出目标 meta/info 仍为空的字段，并把 disc_numbers 展开为当前文件的 disc_number。"""
    result: Dict[str, Any] = {}
    for key in ENRICH_FIELDS:
        value = updates.get(key)
        if value in (None, ""):
            continue
        if key == "cover_url" and cover_ok:
            continue
        existing = _get(meta, key) or _get(info, key)
        if existing not in (None, "", 0):
            continue
        result[key] = value

    disc_map = updates.get("disc_numbers")
    if file_name and isinstance(disc_map, dict):
        disc = disc_map.get(file_name)
        if disc is not None and _get(file_facts, "disc") is None:
            result["disc_number"] = disc
    return result


# --------------------------------------------------------------------------- #
# 触发判定 / 编排（离线可测）
# --------------------------------------------------------------------------- #
def needs_enrichment(gate: Any, enabled: bool = True) -> bool:
    """是否需要补全：开关开启，且存在触发的缺失项或封面不可用。"""
    if not enabled:
        return False
    if not _get(gate, "cover_ok", False):
        return True
    missing = {str(item) for item in (_get(gate, "missing") or [])}
    return bool(missing & TRIGGER_MISSING)


def _directory_facts(gate: Any) -> Dict[str, Any]:
    """构造给 AI 裁决使用的目录事实。"""
    files = list(_get(gate, "files") or [])
    artists: List[str] = []
    for item in files:
        for artist in ([_get(item, "album_artist")] if _get(item, "album_artist") else []) + list(
            _get(item, "artists") or []
        ):
            text = str(artist or "").strip()
            if text and text not in artists:
                artists.append(text)
    return {
        "album": _get(gate, "album"),
        "album_artist": _get(gate, "album_artist"),
        "artists": artists,
        "year": _get(gate, "tag_year") or _get(gate, "directory_year"),
        "track_count": _get(gate, "track_count"),
        "duration": round(float(_get(gate, "total_duration") or 0.0), 1),
        "files": [
            {
                "name": Path(str(_get(item, "path") or "")).name,
                "title": _get(item, "title"),
                "disc": _get(item, "disc"),
                "track": _get(item, "track"),
                "duration": round(float(_get(item, "duration") or 0.0), 1)
                if _get(item, "duration")
                else None,
            }
            for item in files
        ],
    }


def enrich_directory(
    gate: Any,
    directory: Any,
    meta: Any,
    info: Any,
    *,
    enabled: bool,
    enricher_factory: Callable[[], Any],
) -> Optional[EnrichResult]:
    """
    触发判定通过后调用 Enricher；否则完全不构造 Enricher（不做任何网络）。

    供插件与单元测试复用：测试可注入假 factory 断言未被调用。
    """
    if not needs_enrichment(gate, enabled):
        return None
    try:
        enricher = enricher_factory()
    except Exception:
        return None
    if enricher is None:
        return None
    try:
        return enricher.enrich(gate, directory, meta, info)
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# 网络层：注入式
# --------------------------------------------------------------------------- #
class Enricher:
    """按 MusicBrainz → AI → 豆瓣 → TheAudioDB 的顺序补全缺失元数据。"""

    def __init__(
        self,
        *,
        fetch_json: Optional[Callable[[str], Any]] = None,
        fetch_album_detail: Optional[Callable[[str], Any]] = None,
        search_music: Optional[Callable[[str], Sequence[Any]]] = None,
        ask_llm: Optional[Callable[[str, float], str]] = None,
        aliases: Optional[Callable[[str], Sequence[str]]] = None,
        cache: Optional[Dict[str, Optional[EnrichResult]]] = None,
        timeout: float = 12.0,
        min_track_match: float = 0.7,
        ai_min_confidence: float = 0.5,
        sources: Optional[Sequence[str]] = None,
        mb_interval: float = 1.0,
    ) -> None:
        self.fetch_json = fetch_json
        self.fetch_album_detail = fetch_album_detail
        self.search_music = search_music
        self.ask_llm = ask_llm
        self.aliases = aliases
        self.cache = cache
        self.timeout = float(timeout or 12.0)
        self.min_track_match = float(min_track_match)
        self.ai_min_confidence = float(ai_min_confidence)
        self.sources = [str(item).strip().casefold() for item in (sources or ("musicbrainz", "doubanmusic")) if str(item).strip()]
        self._mb_interval = max(0.0, float(mb_interval))
        self._mb_lock = threading.Lock()
        self._mb_last = 0.0

    # -- 入口 ----------------------------------------------------------- #
    def enrich(self, gate: Any, directory: Any, meta: Any, info: Any) -> Optional[EnrichResult]:
        key: Optional[str] = None
        if self.cache is not None:
            try:
                key = gate_cache_key(directory)
            except Exception:
                key = str(directory)
            if key in self.cache:
                return self.cache[key]
        try:
            result = self._enrich(gate, directory, meta, info)
        except Exception:
            result = None
        if self.cache is not None and key is not None:
            if len(self.cache) >= 256:
                self.cache.clear()
            self.cache[key] = result
        return result

    # -- 主流程 --------------------------------------------------------- #
    def _enrich(self, gate: Any, directory: Any, meta: Any, info: Any) -> Optional[EnrichResult]:
        updates: Dict[str, Any] = {}
        evidence: List[str] = []
        sources_used: List[str] = []

        need_cover = self._need_cover(gate, meta, info)
        need_year = _get(gate, "tag_year") is None
        album: Any = None
        candidate: Optional[EnrichCandidate] = None
        rgid = self._identity_rgid(info)

        if "musicbrainz" in self.sources:
            if rgid:
                album = self._detail(rgid)
                if album is not None:
                    self._merge(updates, updates_from_album(album, _get(gate, "files") or []))
                evidence.append(f"身份 {rgid}")
            elif str(_get(gate, "album") or "").strip():
                album, candidate = self._mb_search(gate, directory)
                if album is not None:
                    self._merge(updates, updates_from_album(album, _get(gate, "files") or []))
                    rgid = _get(album, "rgid") or (candidate.rgid if candidate else None)
                elif candidate is not None:
                    self._merge(updates, self._candidate_updates(candidate, need_year))
                    rgid = candidate.rgid
                if rgid:
                    evidence.append(f"MusicBrainz 匹配 {rgid}")

            if need_cover and not updates.get("cover_url") and rgid:
                release_id = _get(album, "musicbrainz_release_id") if album is not None else None
                cover = self._pick_cover(cover_url_for(rgid, release_id))
                if cover:
                    updates["cover_url"] = cover
                    evidence.append("CAA 封面")
            if updates:
                sources_used.append("musicbrainz")

        if "doubanmusic" in self.sources:
            still_cover = need_cover and not updates.get("cover_url")
            still_year = need_year and not updates.get("year")
            if not sources_used or still_cover or still_year:
                extra = self._douban(gate)
                if self._merge(updates, extra) or extra:
                    sources_used.append("doubanmusic")
                    evidence.append("豆瓣兜底")

        if "theaudiodb" in self.sources and need_cover and not updates.get("cover_url"):
            extra = self._theaudiodb(gate)
            if self._merge(updates, extra) or extra:
                sources_used.append("theaudiodb")
                evidence.append("TheAudioDB 兜底")

        updates = {
            key: value for key, value in updates.items()
            if value not in (None, "", {})
        }
        # year/cover 只在确实缺失时采用（updates_from_album 已处理，这里兜底过滤）
        if not need_year:
            updates.pop("year", None)
        if not need_cover:
            updates.pop("cover_url", None)
        if not updates:
            return None

        source = sources_used[0] if sources_used else "musicbrainz"
        return EnrichResult(
            updates=updates,
            source=source,
            evidence="；".join(evidence),
        )

    # -- MusicBrainz ---------------------------------------------------- #
    def _identity_rgid(self, info: Any) -> Optional[str]:
        for name in ("musicbrainz_release_group_id", "musicbrainz_release_id"):
            value = _get(info, name)
            if value:
                return str(value)
        # media_id 只有在来源确为 MusicBrainz 时才是 MB 身份；
        # 豆瓣等来源的 media_id 是它自己的数字 ID，不能拼进 CAA 地址。
        source = str(_get(info, "media_source") or "").casefold()
        if source == "musicbrainz":
            value = _get(info, "media_id")
            if value:
                return str(value)
        return None

    def _mb_search(
        self,
        gate: Any,
        directory: Any,
    ) -> Tuple[Any, Optional[EnrichCandidate]]:
        album_name = str(_get(gate, "album") or "").strip()
        artist = self._artist_for(gate)
        candidates = self._mb_ws_candidates(album_name, artist)
        if not candidates:
            return None, None

        dir_count = _get(gate, "track_count")
        details: Dict[str, Any] = {}
        for item in candidates:
            if len(details) >= 3:
                break
            if not isinstance(dir_count, int):
                break
            if isinstance(item.track_count, int) and abs(item.track_count - dir_count) > 1:
                continue
            detail = self._detail(item.rgid)
            if detail is not None:
                details[item.rgid] = detail
                item.duration = _album_duration(detail)
                item.track_count = _get(detail, "track_count") or item.track_count

        best, tied = best_candidate(candidates, gate)
        if best is None:
            return None, None

        scores = sorted((item.score for item in candidates), reverse=True)
        unique_lead = len(scores) < 2 or (scores[0] - scores[1]) >= 0.15
        if unique_lead and accepts(best, gate, min_track_match=self.min_track_match):
            detail = details.get(best.rgid) or self._detail(best.rgid)
            return detail, best

        if len(tied) >= 2 and self.ask_llm is not None:
            chosen = self._decide_with_ai(gate, directory, tied, details)
            if chosen is not None:
                return chosen
        return None, None

    def _mb_ws_candidates(self, album: str, artist: Optional[str]) -> List[EnrichCandidate]:
        if not album or self.fetch_json is None:
            return []
        escaped_album = album.replace("\\", "\\\\").replace('"', '\\"')
        query = f'releasegroup:"{escaped_album}"'
        if artist:
            escaped_artist = artist.replace("\\", "\\\\").replace('"', '\\"')
            query += f' AND artist:"{escaped_artist}"'
        url = f"{_MB_WS_ROOT}/release-group?" + urllib.parse.urlencode({
            "query": query,
            "fmt": "json",
            "limit": "8",
        })
        payload = self._mb_json(url)
        if not isinstance(payload, dict):
            return []
        result: List[EnrichCandidate] = []
        for group in payload.get("release-groups") or []:
            if not isinstance(group, dict):
                continue
            rgid = group.get("id")
            if not rgid:
                continue
            credits = group.get("artist-credit") or []
            credit_artist = None
            if credits and isinstance(credits[0], dict):
                credit_artist = (
                    credits[0].get("name")
                    or (credits[0].get("artist") or {}).get("name")
                )
            track_count = None
            releases = group.get("releases") or []
            if releases and isinstance(releases[0], dict):
                track_count = _as_int(releases[0].get("track-count"))
            year = _as_int(str(group.get("first-release-date") or "")[:4])
            result.append(EnrichCandidate(
                rgid=str(rgid),
                title=group.get("title"),
                artist=credit_artist,
                year=year,
                track_count=track_count,
            ))
        return result[:5]

    def _decide_with_ai(
        self,
        gate: Any,
        directory: Any,
        tied: Sequence[EnrichCandidate],
        details: Dict[str, Any],
    ) -> Optional[Tuple[Any, EnrichCandidate]]:
        ai_candidates = [
            ai_stage.Candidate(
                rgid=item.rgid,
                title=item.title,
                artist=item.artist,
                year=item.year,
                track_count=item.track_count,
                duration=item.duration,
                source="MusicBrainzWS",
                aliases=list(self._aliases(item.artist)),
            )
            for item in tied
        ]
        stage = ai_stage.decide_ai(
            directory=str(directory),
            directory_facts=_directory_facts(gate),
            candidates=ai_candidates,
            ask_llm=self.ask_llm,
            fetch_album=lambda rgid: details.get(rgid) or self._detail(rgid),
            verify_rgid=None,
            timeout=self.timeout,
            min_confidence=self.ai_min_confidence,
            alias_provider=self.aliases,
        )
        if not stage.ok:
            return None
        album = stage.album or (details.get(stage.candidate.rgid) if stage.candidate else None)
        candidate = stage.candidate
        if candidate is None and album is not None:
            candidate = EnrichCandidate(
                rgid=_get(album, "rgid") or _get(album, "musicbrainz_release_group_id") or "",
                title=_get(album, "title"),
                artist=_get(album, "artist"),
                year=_get(album, "year"),
                track_count=_get(album, "track_count"),
                duration=_album_duration(album),
            )
        if candidate is None:
            return None
        return album, candidate

    def _mb_json(self, url: str) -> Any:
        """MusicBrainz WS 请求，遵守最小间隔（默认 1 req/s）。"""
        if self.fetch_json is None:
            return None
        with self._mb_lock:
            wait = self._mb_interval - (time.monotonic() - self._mb_last)
            if wait > 0:
                time.sleep(wait)
            self._mb_last = time.monotonic()
            for root in _MB_WS_ROOTS:
                try:
                    payload = self.fetch_json(url.replace(_MB_WS_ROOT, root, 1))
                except Exception:
                    payload = None
                if payload:
                    return payload
            return None

    # -- 豆瓣 / TheAudioDB --------------------------------------------- #
    def _douban(self, gate: Any) -> Dict[str, Any]:
        album = str(_get(gate, "album") or "").strip()
        if not album or self.search_music is None:
            return {}
        artist = self._artist_for(gate)
        query = " ".join(part for part in (album, artist or "") if part).strip()
        try:
            infos = self.search_music(query) or []
        except Exception:
            return {}
        for item in infos:
            title = _get(item, "album") or _get(item, "title")
            if not _title_compatible(album, title):
                continue
            total = _as_int(_get(item, "total_tracks"))
            if total and total != _get(gate, "track_count"):
                continue
            return {key: value for key, value in updates_from_douban(item).items()}
        return {}

    def _theaudiodb(self, gate: Any) -> Dict[str, Any]:
        album = str(_get(gate, "album") or "").strip()
        artist = self._artist_for(gate)
        if not album or not artist or self.fetch_json is None:
            return {}
        url = f"{_THEAUDIODB_ROOT}/searchalbum.php?" + urllib.parse.urlencode({
            "s": artist,
            "a": album,
        })
        try:
            payload = self.fetch_json(url)
        except Exception:
            return {}
        if not isinstance(payload, dict):
            return {}
        for item in payload.get("album") or []:
            if not isinstance(item, dict):
                continue
            if not _title_compatible(album, item.get("strAlbum")):
                continue
            updates: Dict[str, Any] = {}
            if item.get("strAlbumThumb"):
                updates["cover_url"] = str(item["strAlbumThumb"])
            year = _as_int(item.get("intYearReleased"))
            if year:
                updates["year"] = year
            return updates
        return {}

    # -- 工具 ----------------------------------------------------------- #
    def _detail(self, rgid: Optional[str]) -> Any:
        if not rgid or self.fetch_album_detail is None:
            return None
        try:
            return self.fetch_album_detail(str(rgid))
        except Exception:
            return None

    def _pick_cover(self, urls: Sequence[str]) -> Optional[str]:
        """直接取第一个非空 URL，不做任何网络探测。

        宿主对 ``/front-500`` 自带 ``/front`` 404 回退与代理，下载失败也只影响
        封面本身；插件先写 ``cover_url``，是否可下载交给宿主判断。
        """
        for url in urls or []:
            if url:
                return str(url)
        return None

    def _artist_for(self, gate: Any) -> Optional[str]:
        artist = str(_get(gate, "album_artist") or "").strip()
        if not artist:
            files = list(_get(gate, "files") or [])
            for item in files:
                value = str(_get(item, "album_artist") or "").strip()
                if value:
                    artist = value
                    break
        return artist or None

    def _aliases(self, artist: Optional[str]) -> Sequence[str]:
        if not artist or self.aliases is None:
            return []
        try:
            return list(self.aliases(artist) or [])
        except Exception:
            return []

    @staticmethod
    def _candidate_updates(candidate: EnrichCandidate, need_year: bool) -> Dict[str, Any]:
        updates: Dict[str, Any] = {}
        if need_year and candidate.year:
            updates["year"] = candidate.year
        if isinstance(candidate.track_count, int):
            updates["total_tracks"] = candidate.track_count
        return updates

    @staticmethod
    def _merge(target: Dict[str, Any], extra: Dict[str, Any]) -> bool:
        """只补 target 中尚为空的键。返回是否有新增。"""
        added = False
        for key, value in (extra or {}).items():
            if value in (None, "", {}):
                continue
            if target.get(key) not in (None, "", {}):
                continue
            target[key] = value
            added = True
        return added

    def _need_cover(self, gate: Any, meta: Any, info: Any) -> bool:
        if _get(gate, "cover_ok", False):
            return False
        return not (_get(meta, "cover_url") or _get(info, "cover_url"))
