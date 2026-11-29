# -*- coding: utf-8 -*-
"""
MusicTagGuard AI 阶段：候选校验、LLM 决策解析与内存字段落地。

本模块不导入 MoviePilot：LLM 调用、候选收集、专辑详情获取全部由调用方注入，
因此可以完全离线做单元测试。运行时接线见 ``__init__.py``。
"""

from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

MEDIA_SOURCE_MUSICBRAINZ = "musicbrainz"


@dataclass
class Candidate:
    """MusicBrainz 候选（release-group 粒度）。"""

    rgid: str
    title: Optional[str] = None
    artist: Optional[str] = None
    year: Optional[int] = None
    track_count: Optional[int] = None
    duration: Optional[float] = None
    source: str = ""


@dataclass
class AlbumTrack:
    """专辑详情中的一条曲目。"""

    title: Optional[str] = None
    artist: Optional[str] = None
    album_artist: Optional[str] = None
    disc_number: Optional[int] = None
    track_number: Optional[int] = None
    duration: Optional[float] = None
    musicbrainz_release_track_id: Optional[str] = None


@dataclass
class AlbumDetail:
    """AI 选中身份对应的专辑详情。"""

    rgid: str
    title: Optional[str] = None
    artist: Optional[str] = None
    album_artist: Optional[str] = None
    year: Optional[int] = None
    track_count: Optional[int] = None
    duration: Optional[float] = None
    musicbrainz_release_group_id: Optional[str] = None
    tracks: List[AlbumTrack] = field(default_factory=list)


@dataclass
class AIDecision:
    """LLM 返回并经结构校验的决策。"""

    decision: str = "none"
    release_group_id: str = ""
    artist: str = ""
    album_artist: str = ""
    album: str = ""
    year: Optional[int] = None
    confidence: float = 0.0
    reason: str = ""


@dataclass
class AIStageResult:
    """AI 阶段结果：ok=False 时按规格直接放行。"""

    ok: bool
    reason: str
    decision: Optional[AIDecision] = None
    album: Optional[AlbumDetail] = None
    candidate: Optional[Candidate] = None


@dataclass
class Landing:
    """落地结果：C=写入 MB 身份 + 专辑/曲目，A=仅写专辑级字段。"""

    path: str = ""
    applied: bool = False
    reason: str = ""
    updates: Dict[str, Any] = field(default_factory=dict)
    track_matched: bool = False
    confidence: float = 0.0
    target: Dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# LLM 输出解析
# --------------------------------------------------------------------------- #
def parse_llm_decision(text: Any) -> Optional[AIDecision]:
    """从 LLM 文本中提取 JSON 决策；不可解析返回 None。"""
    content = str(text or "").strip()
    if not content:
        return None
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.IGNORECASE | re.DOTALL).strip()
    start, end = content.find("{"), content.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(content[start:end + 1])
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None

    def text_value(key: str) -> str:
        value = payload.get(key)
        return str(value).strip() if value is not None else ""

    decision = text_value("decision").lower()
    if decision not in {"apply", "none"}:
        decision = "none"
    year: Optional[int] = None
    try:
        if payload.get("year") not in (None, "", 0, "0"):
            year = int(str(payload["year"])[:4])
    except (TypeError, ValueError):
        year = None
    try:
        confidence = float(payload.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))
    return AIDecision(
        decision=decision,
        release_group_id=text_value("release_group_id"),
        artist=text_value("artist"),
        album_artist=text_value("album_artist"),
        album=text_value("album"),
        year=year,
        confidence=confidence,
        reason=text_value("reason"),
    )


def build_prompt(
    *,
    directory: str,
    candidates: Sequence[Candidate],
    directory_facts: Dict[str, Any],
) -> str:
    """构造只允许从候选里选择身份的 JSON 输出 Prompt。"""
    candidate_rows = [
        {
            "release_group_id": item.rgid,
            "album": item.title,
            "artist": item.artist,
            "year": item.year,
            "track_count": item.track_count,
        }
        for item in candidates
    ]
    return (
        "你是音乐元数据库校对助手。下面给出一个待整理目录的本地标签事实，"
        "以及从 MusicBrainz 检索到的候选专辑。请判断候选中有没有与该目录完全对应的发行组。\n\n"
        f"目录：{directory}\n"
        f"目录事实：{json.dumps(directory_facts, ensure_ascii=False)}\n"
        f"候选（只能从中选择）：{json.dumps(candidate_rows, ensure_ascii=False)}\n\n"
        "硬性要求：\n"
        "1. 只能输出一个 JSON 对象，不要输出解释、Markdown 或代码块标记。\n"
        "2. release_group_id 只能取候选里的值，不得编造；无法确定时 decision 必须为 none。\n"
        "3. 不要给出候选里没有的专辑或艺人。\n"
        "4. confidence 为 0 到 1 的小数，表示你对所选身份的确信程度。\n\n"
        '输出格式：{"decision":"apply|none","release_group_id":"","artist":"",'
        '"album_artist":"","album":"","year":0,"confidence":0.0,"reason":""}'
    )


# --------------------------------------------------------------------------- #
# 决策校验
# --------------------------------------------------------------------------- #
def _safe_fetch(fetch_album: Optional[Callable[[str], Optional[AlbumDetail]]], rgid: str) -> Optional[AlbumDetail]:
    """安全获取专辑详情，任何异常都视为失败。"""
    if fetch_album is None:
        return None
    try:
        return fetch_album(rgid)
    except Exception:
        return None


def _album_duration(album: AlbumDetail) -> Optional[float]:
    """专辑总时长：优先详情字段，否则累加曲目时长。"""
    if album.duration:
        return float(album.duration)
    durations = [float(t.duration) for t in album.tracks if t.duration]
    return sum(durations) if durations else None


def _validate_track_or_duration(
    *,
    directory_facts: Dict[str, Any],
    candidate: Candidate,
    album: AlbumDetail,
) -> tuple[bool, str]:
    """曲目数差异 ≤1 或 总时长差 ≤10%。"""
    dir_count = directory_facts.get("track_count")
    dir_duration = directory_facts.get("duration") or 0.0
    cand_count = album.track_count or candidate.track_count
    cand_duration = _album_duration(album) or candidate.duration

    count_ok = (
        isinstance(dir_count, int)
        and isinstance(cand_count, int)
        and abs(cand_count - dir_count) <= 1
    )
    duration_ok = bool(
        dir_duration
        and cand_duration
        and abs(float(cand_duration) - float(dir_duration))
        <= 0.10 * max(float(cand_duration), float(dir_duration))
    )
    if count_ok or duration_ok:
        return True, ""
    if cand_count is None and not cand_duration:
        return False, "候选缺少曲目数/时长，无法校验"
    return False, (
        f"曲目数/时长不匹配（目录 {dir_count} 曲 {round(float(dir_duration))}s，"
        f"候选 {cand_count} 曲 {round(float(cand_duration)) if cand_duration else '未知'}s）"
    )


def decide_ai(
    *,
    directory: str,
    directory_facts: Dict[str, Any],
    candidates: Sequence[Candidate],
    ask_llm: Callable[[str, float], str],
    fetch_album: Optional[Callable[[str], Optional[AlbumDetail]]] = None,
    verify_rgid: Optional[Callable[[str], bool]] = None,
    timeout: float = 30.0,
    min_confidence: float = 0.75,
) -> AIStageResult:
    """
    执行 AI 决策与校验。

    ``ask_llm(prompt, timeout)`` 负责真正调用 MP 的 LLM；超时需抛 TimeoutError。
    """
    candidates = list(candidates or [])
    if not candidates:
        return AIStageResult(False, "没有可用的 MusicBrainz 候选")

    prompt = build_prompt(
        directory=directory,
        candidates=candidates,
        directory_facts=directory_facts,
    )
    try:
        reply = ask_llm(prompt, timeout)
    except TimeoutError:
        return AIStageResult(False, f"AI 超时（>{timeout:g}s）")
    except Exception as error:
        return AIStageResult(False, f"AI 异常：{error.__class__.__name__}: {error}")

    decision = parse_llm_decision(reply)
    if decision is None:
        return AIStageResult(False, "AI 返回不可解析（非 JSON）")
    if decision.decision != "apply":
        return AIStageResult(False, f"AI 无法确定：{decision.reason or 'decision=none'}", decision=decision)
    if decision.confidence < min_confidence:
        return AIStageResult(
            False,
            f"AI 置信度不足（{decision.confidence:.2f} < {min_confidence:.2f}）",
            decision=decision,
        )

    rgid = decision.release_group_id.strip()
    if not rgid:
        return AIStageResult(False, "AI 未给出 release_group_id", decision=decision)
    candidate = next((item for item in candidates if item.rgid == rgid), None)
    album = _safe_fetch(fetch_album, rgid)
    verified = album is not None
    if not verified and verify_rgid is not None:
        try:
            verified = bool(verify_rgid(rgid))
        except Exception:
            verified = False
    if candidate is None and not verified:
        return AIStageResult(False, f"release_group_id 不在候选内且 MusicBrainz 查不到：{rgid}", decision=decision)

    if candidate is None:
        candidate = Candidate(
            rgid=rgid,
            title=album.title if album else decision.album,
            artist=(album.album_artist or album.artist) if album else decision.artist,
            year=(album.year if album else decision.year),
            track_count=album.track_count if album else None,
            duration=_album_duration(album) if album else None,
            source="musicbrainz",
        )
    if album is None:
        return AIStageResult(False, "无法获取所选身份的专辑详情，放弃 C 落地", decision=decision, candidate=candidate)

    ok, mismatch = _validate_track_or_duration(
        directory_facts=directory_facts, candidate=candidate, album=album
    )
    if not ok:
        return AIStageResult(False, f"校验不通过：{mismatch}", decision=decision, album=album, candidate=candidate)
    return AIStageResult(True, "AI 校验通过", decision=decision, album=album, candidate=candidate)


# --------------------------------------------------------------------------- #
# 落地
# --------------------------------------------------------------------------- #
def _normalize_title(text: Optional[str]) -> str:
    """标题归一，用于相似度比较。"""
    value = (text or "").casefold()
    for dash in "‐‑‒–—―−":
        value = value.replace(dash, "-")
    return re.sub(r"[^0-9a-z㐀-䶿一-鿿豈-﫿]", "", value)


def _title_similar(a: Optional[str], b: Optional[str]) -> float:
    """标题相似度（0-1）。"""
    left, right = _normalize_title(a), _normalize_title(b)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    return difflib.SequenceMatcher(None, left, right).ratio()


def match_album_track(album: AlbumDetail, file_facts: Dict[str, Any]) -> Optional[AlbumTrack]:
    """
    把当前文件对到专辑曲目：

    1. 优先 disc + track 精确匹配（disc 缺省 1）；
    2. 缺失时退化为时长 ±3s 且标题相似（完全一致或相似度 ≥0.6）。
    """
    disc = int(file_facts.get("disc") or 1)
    track = file_facts.get("track")
    if isinstance(track, int):
        for item in album.tracks:
            if (int(item.disc_number or 1) == disc) and item.track_number == track:
                return item
    title = file_facts.get("title")
    duration = file_facts.get("duration")
    best: Optional[AlbumTrack] = None
    best_score = 0.0
    for item in album.tracks:
        similarity = _title_similar(title, item.title)
        if similarity < 0.6:
            continue
        if duration and item.duration and abs(float(duration) - float(item.duration)) > 3.0:
            continue
        if similarity > best_score:
            best, best_score = item, similarity
    return best


def build_landing(
    *,
    decision: AIDecision,
    album: Optional[AlbumDetail],
    file_facts: Dict[str, Any],
) -> Landing:
    """
    依据 AI 决策生成内存字段更新。

    - 有专辑详情 → C：写入 MB 身份、专辑与曲目字段；
    - 无专辑详情 → A：只写 AI 回给的 artist/album_artist/album/year。
    两条路径都不覆盖已有的 title/track。
    """
    target = {
        "release_group_id": decision.release_group_id,
        "artist": decision.artist,
        "album": decision.album,
        "year": decision.year,
    }
    if album is None:
        updates: Dict[str, Any] = {}
        for key in ("artist", "album_artist", "album"):
            value = getattr(decision, key)
            if value:
                updates[key] = value
        if decision.year:
            updates["year"] = decision.year
        if not updates:
            return Landing(applied=False, reason="AI 未给出可落地的专辑字段", confidence=decision.confidence, target=target)
        return Landing(
            path="A",
            applied=True,
            reason="AI 仅修正专辑级字段",
            updates=updates,
            confidence=decision.confidence,
            target=target,
        )

    matched = match_album_track(album, file_facts)
    rgid = album.rgid or decision.release_group_id
    updates = {
        "album": album.title or decision.album or None,
        "album_artist": album.album_artist or album.artist or decision.album_artist or None,
        "artist": (matched.artist if matched and matched.artist else None)
        or album.artist
        or decision.artist
        or None,
        "year": album.year or decision.year or None,
        "media_source": MEDIA_SOURCE_MUSICBRAINZ,
        "media_id": rgid,
        "musicbrainz_release_id": rgid,
        "musicbrainz_release_group_id": album.musicbrainz_release_group_id or rgid,
    }
    if matched:
        updates["musicbrainz_release_track_id"] = matched.musicbrainz_release_track_id
        if not (file_facts.get("title") or "").strip() and matched.title:
            # 仅在原文件无曲名时补全；绝不覆盖用户文件里的曲名
            updates["title"] = matched.title
        if file_facts.get("track") is None and matched.track_number is not None:
            updates["track_number"] = matched.track_number
        if matched.disc_number is not None:
            updates["disc_number"] = matched.disc_number
    updates = {key: value for key, value in updates.items() if value not in (None, "")}
    return Landing(
        path="C",
        applied=True,
        reason="AI 写入 MusicBrainz 身份" + ("并对齐曲目" if matched else "（未对齐到具体曲目）"),
        updates=updates,
        track_matched=matched is not None,
        confidence=decision.confidence,
        target=target,
    )


def apply_updates(meta: Any, info: Any, updates: Dict[str, Any]) -> None:
    """把落地字段写入内存 meta / info；单字段失败不影响其它字段。"""
    for key, value in updates.items():
        for target in (meta, info):
            if target is None:
                continue
            try:
                setattr(target, key, value)
            except Exception:
                continue
        # field_sources 标记来源，便于宿主流转与排错
        for target in (meta, info):
            sources = getattr(target, "field_sources", None)
            if isinstance(sources, dict):
                try:
                    sources[key] = "remote"
                except Exception:
                    pass
