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
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

MEDIA_SOURCE_MUSICBRAINZ = "musicbrainz"


def _convert_script(text: str, target: str) -> str:
    """字形转换：优先宿主 ``app.foundation.text.convert``（容器自带），再退 zhconv。"""
    try:
        from app.foundation.text import convert  # type: ignore

        return str(convert(text, target))
    except Exception:
        pass
    try:
        from zhconv import convert  # type: ignore

        return str(convert(text, target))
    except Exception:
        return text


def _to_simplified(text: str) -> str:
    """繁→简（转换能力不可用时原样返回）；用于跨字形比较，不改显示值。"""
    return _convert_script(text, "zh-hans")


def _to_traditional(text: str) -> str:
    """简→繁，仅用于生成检索变体。"""
    return _convert_script(text, "zh-hant")


def _text_key(value: Any) -> str:
    """整名比较键：先繁→简，再用宿主 ``music_text_key`` 归一。

    MusicBrainz 的规范名常是繁体（如 ``林俊傑``/``偉大的渺小``），而文件标签
    常是简体；只做去标点/大小写会让两者永不相交，导致正确的候选被判
    「艺人归属不匹配」。
    """
    raw = _to_simplified(str(value or ""))
    try:
        from app.domain.music import music_text_key  # type: ignore

        return str(music_text_key(raw) or "")
    except Exception:
        text = unicodedata.normalize("NFKD", raw).casefold()
        return "".join(
            char for char in text if char.isalnum() and not unicodedata.combining(char)
        )


def _name_keys(value: Any) -> Set[str]:
    """整名归一化比较键：完整名称 + 括号内外的各段（禁止子串包含）。"""
    text = str(value or "").strip()
    if not text:
        return set()
    keys = {_text_key(text)}
    for part in re.split(r"[()（）\[\]【】]", text):
        if part.strip():
            keys.add(_text_key(part))
    return {key for key in keys if key}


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
    #: 与目录的匹配分数（0-100）：宿主识别带回的 score，或本地按同口径计算
    score: Optional[float] = None
    #: 候选艺人自带的别名（来自 MusicBrainz 搜索结果）
    aliases: List[str] = field(default_factory=list)


@dataclass
class AlbumTrack:
    """专辑详情中的一条曲目。"""

    title: Optional[str] = None
    artist: Optional[str] = None
    #: 该曲目 MusicBrainz artist id 列表（供宿主规范名层按 ID 直查）
    artist_ids: List[str] = field(default_factory=list)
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
    #: 该发行版 MusicBrainz artist id 列表（供宿主规范名层按 ID 直查）
    artist_ids: List[str] = field(default_factory=list)
    album_artist: Optional[str] = None
    year: Optional[int] = None
    track_count: Optional[int] = None
    duration: Optional[float] = None
    musicbrainz_release_group_id: Optional[str] = None
    tracks: List[AlbumTrack] = field(default_factory=list)
    #: 以下字段供 P2 元数据补全使用（宿主专辑详情有则带出）
    cover_url: Optional[str] = None
    release_date: Optional[str] = None
    total_discs: Optional[int] = None
    musicbrainz_release_id: Optional[str] = None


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
    #: 预校验阶段被淘汰的候选及原因（供日志）
    eliminated: List[str] = field(default_factory=list)
    #: 预校验前的候选总数（用于判定记录展示淘汰过程）
    candidate_total: int = 0
    #: 预校验后剩余候选数
    candidate_valid: int = 0
    #: 首轮 0 候选时 AI 清洗出的专辑名/艺人名；未清洗时为空
    hint_album: str = ""
    hint_artist: str = ""
    #: 本次判定是否调用过 AI 清洗查询词（只要清洗过，最终采用一律记为「AI采集」）
    hinted: bool = False
    #: 检索结果摘要（标题—艺人；最多 5 条），用于判定记录展示
    candidate_titles: str = ""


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
    #: AI 给出的判定依据（应说明命中的别名证据）
    evidence: str = ""
    #: 采用来源（唯一候选直采 / 分数领先直采 / AI 挑选），仅用于展示区分
    adopt_reason: str = ""
    #: 候选统计与 AI 清洗信息，仅用于判定记录展示
    candidate_total: int = 0
    candidate_valid: int = 0
    hint_album: str = ""
    hint_artist: str = ""
    #: 是否调用过 AI 清洗查询词（用于区分「直采」与「AI采集」）
    hinted: bool = False
    #: 检索结果摘要（标题—艺人；最多 5 条），仅用于判定记录展示
    candidate_titles: str = ""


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


def _candidate_titles(
    candidates: Sequence[Candidate], limit: int = 5, max_length: int = 160
) -> str:
    """检索结果摘要：``标题—艺人`` 用「；」连接，最多 ``limit`` 条，超长截断。"""
    parts = [f"{item.title or '-'}—{item.artist or '-'}" for item in candidates[:limit]]
    text = "；".join(parts)
    if len(text) > max_length:
        text = text[: max_length - 1] + "…"
    return text


def build_prompt(
    *,
    directory: str,
    candidates: Sequence[Candidate],
    directory_facts: Dict[str, Any],
    screening: Optional[Dict[str, Tuple[str, List[str]]]] = None,
) -> str:
    """构造只允许从候选里选择身份的 JSON 输出 Prompt。

    ``screening`` 是 rgid → (状态, 原因) 的映射；只作为提示随候选带出，
    供 AI 参考，不构成否决依据。
    """
    screening = screening or {}

    def row(item: Candidate) -> Dict[str, Any]:
        status, reasons = screening.get(item.rgid, ("ok", []))
        return {
            "release_group_id": item.rgid,
            "album": item.title,
            "artist": item.artist,
            "year": item.year,
            "track_count": item.track_count,
            "aliases": list(item.aliases or [])[:5],
            "screen_status": status,
            "screen_reasons": list(reasons)[:3],
        }

    candidate_rows = [row(item) for item in candidates]
    return (
        "你是音乐元数据库校对助手。下面给出一个待整理目录的本地标签事实，"
        "以及从 MusicBrainz 检索到的候选专辑。请判断候选中有没有与该目录对应的发行组。\n\n"
        f"目录：{directory}\n"
        f"目录事实：{json.dumps(directory_facts, ensure_ascii=False)}\n"
        f"候选（只能从中选择）：{json.dumps(candidate_rows, ensure_ascii=False)}\n\n"
        "候选附带 screen_status（ok/unknown/reject）与 screen_reasons 是本地预校验提示："
        "unknown 表示候选缺少曲目数/总时长等字段，reject 表示曲目数/时长/艺人与目录明显不符。"
        "它们只是提示，不构成否决；请以目录事实与候选内容为准自行判断。\n\n"
        "硬性要求：\n"
        "1. 只能输出一个 JSON 对象，不要输出解释、Markdown 或代码块标记。\n"
        "2. release_group_id 只能取候选里的值，不得编造；无法确定时 decision 必须为 none。\n"
        "3. 不要给出候选里没有的专辑或艺人。\n"
        "4. confidence 为 0 到 1 的小数，表示你对所选身份的确信程度。\n"
        "5. 本地字段缺失或略有出入（如缺一两首、总时长对不上）属正常，不应据此排除候选。\n"
        "6. 候选附带的 aliases 是艺人别名证据；选中时必须在 reason 中说明命中的别名"
        "（例如「韩文标签艺人 우기 命中候选别名 YUQI」）。\n\n"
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


def build_query_hint_prompt(directory_facts: Dict[str, Any]) -> str:
    """让 LLM 只做「标签清洗」：给出可用于 MusicBrainz 检索的专辑名与艺人名。

    仅当首轮检索 0 候选时使用；AI 不编造 ID、不编造曲目，只做命名规整。
    """
    album = (directory_facts.get("album") or "").strip()
    album_artist = (directory_facts.get("album_artist") or "").strip()
    artists = [str(x).strip() for x in (directory_facts.get("artists") or []) if str(x).strip()]
    files = directory_facts.get("files") or []
    titles = [str(f.get("title")).strip() for f in files if f.get("title")][:12]
    return (
        "你是音乐元数据清洗助手。用户本地文件的专辑名/艺人名可能带有版本前缀、"
        "格式说明或多余修饰，导致在 MusicBrainz 检索不到。\n"
        "请只输出 JSON：{\"album\": \"用于检索的专辑名\", \"artist\": \"用于检索的主艺人名\", "
        "\"reason\": \"简短说明\"}。\n"
        "规则：\n"
        "1. 去掉版本/介质/渠道说明（如 5th Album、Vol.1、Deluxe Edition、16bit 44.1khz、"
        "WEB、FLAC、OST 之外的噪声），保留真正的专辑名；\n"
        "2. 艺人名用该专辑的主艺人（不要拼合多位艺人）；\n"
        "3. 不要翻译、不要音译、不要补全你不确定的信息；无法判断时原样返回；\n"
        "4. 只输出 JSON，不要任何解释性文字。\n\n"
        f"原始专辑名：{album or '(空)'}\n"
        f"原始专辑艺人：{album_artist or '(空)'}\n"
        f"曲目艺人：{' / '.join(artists[:5]) or '(空)'}\n"
        f"曲目样例：{' / '.join(titles) or '(无)'}\n"
    )


def parse_query_hint(text: Any) -> Optional[tuple[str, str]]:
    """解析 LLM 的清洗结果，返回 (album, artist)；无法解析时返回 None。"""
    if not text:
        return None
    raw = str(text).strip()
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    album = str(data.get("album") or "").strip()
    artist = str(data.get("artist") or "").strip()
    if not album:
        return None
    return album, artist


def search_queries(
    album: Optional[str],
    artist: Optional[str] = None,
    title: Optional[str] = None,
    is_single: bool = False,
) -> List[str]:
    """
    候选检索查询词：带艺人时首词是「专辑 + 艺人」，其后为专辑名各变体。

    - 传入 ``artist``（已解析的规范名）时第一个查询词是 ``"{album} {artist}"``，
      避免通用专辑名被同名垃圾占满；
    - 随后是专辑名、括号内外名、繁简变体；
    - 单曲目录再补曲名及变体；
    - 总长上限 5。

    典型资源名形如 ``Message in a Bottle (伟大的渺小)``，而 MusicBrainz 上的
    正式标题可能是 ``偉大的渺小``；只搜原文会命中一堆同名影视原声。
    """
    queries: List[str] = []

    def add(value: Optional[str]) -> None:
        text = str(value or "").strip()
        if not text:
            return
        if text not in queries:
            queries.append(text)

    album_text = str(album or "").strip()
    artist_text = str(artist or "").strip()

    album_forms: List[str] = []
    if album_text:
        album_forms.append(album_text)
        match = re.match(r"^(.*?)\s*[（(]([^()（）]+)[)）]\s*$", album_text)
        if match:
            album_forms.extend([match.group(1), match.group(2)])

    # 带艺人查询词排最前：每个专辑写法都先试「写法 + 规范艺人」，
    # 这样括号里的通用短名（如《二十七 (27)》里的 27）也能带上艺人检索；
    # 宿主搜索与 MB WS 都会先跑这一批，0 个可用候选时再退回纯专辑名。
    if album_text and artist_text:
        for value in album_forms:
            add(f"{value} {artist_text}")
    for value in album_forms:
        add(value)
    # 繁简变体：MB 中文标题常为繁体，标签常为简体（或相反）
    for value in album_forms:
        add(_to_simplified(value))
        add(_to_traditional(value))

    title_text = str(title or "").strip()
    if is_single and title_text and title_text.casefold() != album_text.casefold():
        if artist_text:
            add(f"{title_text} {artist_text}")
        add(title_text)
        add(_to_simplified(title_text))
        add(_to_traditional(title_text))
    return queries[:8]


def _directory_artist_keys(directory_facts: Dict[str, Any]) -> Set[str]:
    """文件标签艺人的整名归一化集合。"""
    keys: Set[str] = set()
    for value in directory_facts.get("artists") or []:
        keys |= _name_keys(value)
    for field_name in ("artist", "album_artist"):
        value = directory_facts.get(field_name)
        if value:
            keys |= _name_keys(value)
    return keys


def _candidate_artist_keys(
    candidate: Candidate,
    album: Optional[AlbumDetail],
    alias_provider: Optional[Callable[[str], Sequence[str]]],
) -> Set[str]:
    """候选主名 + 自带别名 + 外部（MusicBrainz）别名 的整名归一化集合。"""
    keys: Set[str] = set()
    artist_names = [candidate.artist]
    for alias in candidate.aliases or []:
        keys |= _name_keys(alias)
    if album is not None:
        artist_names.extend([album.artist, album.album_artist])
    for name in artist_names:
        if name:
            keys |= _name_keys(name)
    artist = str(candidate.artist or (album.artist if album else "") or "").strip()
    if artist and alias_provider is not None:
        # 候选可能只带展示名；再向调用方注入的 MusicBrainz 别名提供者要一次
        try:
            extra = alias_provider(artist)
        except Exception:
            extra = None
        if extra:
            for value in extra:
                keys |= _name_keys(value)
    return keys


def artist_affiliated(
    *,
    candidate: Candidate,
    album: Optional[AlbumDetail],
    directory_facts: Dict[str, Any],
    alias_provider: Optional[Callable[[str], Sequence[str]]] = None,
) -> bool:
    """
    候选艺人是否归属当前目录：别名集合与标签艺人整名相等有交集。

    只比较 normalize 后的整名，禁止子串包含。
    """
    file_keys = _directory_artist_keys(directory_facts)
    if not file_keys:
        return False
    return bool(_candidate_artist_keys(candidate, album, alias_provider) & file_keys)


def score_candidate(
    *,
    candidate: Candidate,
    directory_facts: Dict[str, Any],
    album: Optional[AlbumDetail] = None,
    alias_provider: Optional[Callable[[str], Sequence[str]]] = None,
) -> float:
    """给候选打分（0-100，与宿主同口径），用于「分数领先直接采用」。

    基础 40 + 专辑名 25 + 艺人 15 + 时长 10 + 曲目数 5 + 年份 5。
    """
    score = 40.0
    dir_album = str(directory_facts.get("album") or "")
    title = (album.title if album is not None and album.title else candidate.title) or ""
    if dir_album and title:
        score += 25.0 * _title_similar(_to_simplified(title), _to_simplified(dir_album))

    if artist_affiliated(
        candidate=candidate,
        album=album,
        directory_facts=directory_facts,
        alias_provider=alias_provider,
    ):
        score += 15.0

    dir_duration = float(directory_facts.get("duration") or 0.0)
    cand_duration = (_album_duration(album) if album is not None else None) or candidate.duration
    if dir_duration and cand_duration:
        ratio = abs(float(cand_duration) - dir_duration) / max(float(cand_duration), dir_duration)
        if ratio <= 0.02:
            score += 10.0
        elif ratio <= 0.10:
            score += 10.0 * (1.0 - (ratio - 0.02) / 0.08)

    dir_count = directory_facts.get("track_count")
    cand_count = (album.track_count if album is not None and album.track_count else None) or candidate.track_count
    try:
        if dir_count is not None and cand_count is not None:
            diff = abs(int(cand_count) - int(dir_count))
            score += 5.0 if diff == 0 else (2.0 if diff == 1 else 0.0)
    except (TypeError, ValueError):
        pass

    dir_year = directory_facts.get("year")
    cand_year = (album.year if album is not None and album.year else None) or candidate.year
    try:
        if dir_year is not None and cand_year is not None and int(dir_year) == int(cand_year):
            score += 5.0
    except (TypeError, ValueError):
        pass
    return round(min(score, 100.0), 1)


def screen_candidate(
    *,
    candidate: Candidate,
    directory_facts: Dict[str, Any],
    album: Optional[AlbumDetail] = None,
    alias_provider: Optional[Callable[[str], Sequence[str]]] = None,
    track_match: str = "strict",
) -> Tuple[str, List[str]]:
    """候选三态筛选：``("ok"|"reject"|"unknown", reasons)``。

    - 硬不符 → reject：曲目数差 >1；单曲目录候选数 !=1；总时长差超限
      （单曲 >3s，专辑 >10%，``track_match`` 为忽略时长时跳过）；艺人归属不匹配；
    - 缺字段 → unknown（前提是没有硬不符）：候选缺曲目数、缺总时长、
      目录缺曲目数；
    - 其余 → ok。

    缺字段不等于不合格：unknown 的候选仍会进入 AI 判断池。
    """
    hard: List[str] = []
    missing: List[str] = []
    dir_count = directory_facts.get("track_count")
    try:
        dir_count_int = int(dir_count) if dir_count is not None else None
    except (TypeError, ValueError):
        dir_count_int = None
    is_single = dir_count_int == 1
    cand_count = album.track_count if album is not None and album.track_count else candidate.track_count

    if not isinstance(dir_count_int, int):
        missing.append("目录缺少曲目数，无法校验")
    elif is_single:
        if cand_count != 1:
            hard.append(f"单曲目录要求候选恰为 1 首（候选 {cand_count}）")
    elif not isinstance(cand_count, int):
        missing.append("候选缺少曲目数")
    elif abs(cand_count - dir_count_int) > 1:
        hard.append(f"曲目数差 {abs(cand_count - dir_count_int)} > 1")

    dir_duration = float(directory_facts.get("duration") or 0.0)
    cand_duration = (_album_duration(album) if album is not None else None) or candidate.duration
    # 宿主配置为「忽略时长」时不再按时长筛选（fallback_ignore_duration 同样视为可接受）
    skip_duration = str(track_match or "").strip().lower() in {
        "ignore_duration",
        "fallback_ignore_duration",
    }
    if skip_duration:
        pass
    elif not dir_duration or not cand_duration:
        missing.append("缺少总时长，无法校验")
    else:
        diff = abs(float(cand_duration) - dir_duration)
        if is_single:
            if diff > 3.0:
                hard.append(f"单曲时长差 {diff:.1f}s > 3s")
        elif diff > 0.10 * max(float(cand_duration), dir_duration):
            hard.append(f"总时长差 {diff:.1f}s > 10%")

    if not artist_affiliated(
        candidate=candidate,
        album=album,
        directory_facts=directory_facts,
        alias_provider=alias_provider,
    ):
        hard.append("艺人归属不匹配（别名集合与标签艺人无整名交集）")

    if hard:
        return "reject", hard + missing
    if missing:
        return "unknown", missing
    return "ok", []


def validate_candidate(
    *,
    candidate: Candidate,
    directory_facts: Dict[str, Any],
    album: Optional[AlbumDetail] = None,
    alias_provider: Optional[Callable[[str], Sequence[str]]] = None,
    track_match: str = "strict",
) -> tuple[bool, List[str]]:
    """旧接口：仅 ``ok`` 视为通过（unknown/reject 均返回 False）。"""
    status, reasons = screen_candidate(
        candidate=candidate,
        directory_facts=directory_facts,
        album=album,
        alias_provider=alias_provider,
        track_match=track_match,
    )
    return status == "ok", reasons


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
    alias_provider: Optional[Callable[[str], Sequence[str]]] = None,
    track_match: str = "strict",
    hint_album: str = "",
    hint_artist: str = "",
    hinted: bool = False,
) -> AIStageResult:
    """
    执行 AI 决策与校验。

    ``ask_llm(prompt, timeout)`` 负责真正调用 MP 的 LLM；超时需抛 TimeoutError。
    ``alias_provider(artist)`` 可选，用于补充候选艺人的 MusicBrainz 别名。
    ``hint_album`` / ``hint_artist`` 是首轮 0 候选时 AI 清洗出的查询词，
    ``hinted`` 表示本次是否调用过 AI 清洗；三者只带入结果供判定记录展示，
    不参与判定。
    """
    candidates = list(candidates or [])
    total = len(candidates)
    candidate_titles = _candidate_titles(candidates)
    if not candidates:
        return AIStageResult(
            False,
            "没有可用的 MusicBrainz 候选",
            hint_album=hint_album,
            hint_artist=hint_artist,
            hinted=hinted,
            candidate_titles=candidate_titles,
        )

    # 三态筛选（ok/unknown/reject）：硬不符只做分组提示，全部候选仍进入 AI 池。
    groups: Dict[str, List[Candidate]] = {"ok": [], "unknown": [], "reject": []}
    screening: Dict[str, Tuple[str, List[str]]] = {}
    eliminated: List[str] = []
    for item in candidates:
        status, reasons = screen_candidate(
            candidate=item,
            directory_facts=directory_facts,
            album=None,
            alias_provider=alias_provider,
            track_match=track_match,
        )
        groups[status].append(item)
        screening[item.rgid] = (status, reasons)
        if status != "ok":
            eliminated.append(
                f"{item.rgid}（{item.title or '-'}）：{status}：{'；'.join(reasons)}"
            )
    valid = groups["ok"]
    unknown = groups["unknown"]
    # 可用候选 = ok + unknown：缺字段不等于不合格，仍会进入 AI 判断池。
    valid_count = len(valid) + len(unknown)

    def _result(ok: bool, reason: str, **kwargs: Any) -> AIStageResult:
        """统一补上候选统计与清洗信息，避免每个返回点重复传参。"""
        kwargs.setdefault("eliminated", eliminated)
        kwargs.setdefault("candidate_titles", candidate_titles)
        return AIStageResult(
            ok,
            reason,
            candidate_total=total,
            candidate_valid=valid_count,
            hint_album=hint_album,
            hint_artist=hint_artist,
            hinted=hinted,
            **kwargs,
        )

    def _accept(item: Candidate, reason: str) -> AIStageResult:
        """直接采用某候选（不再用专辑详情复核否决）。"""
        detail = _safe_fetch(fetch_album, item.rgid)
        decision = AIDecision(
            decision="apply",
            release_group_id=item.rgid,
            confidence=1.0,
            reason=reason,
        )
        if detail is None:
            # 没有详情时也必须把候选自身的专辑/艺人字段带进 decision，
            # 否则 build_landing 的 A 分支拿不到可落地字段（applied=False）。
            decision.album = item.title or ""
            decision.artist = item.artist or ""
            decision.album_artist = item.artist or ""
            decision.year = item.year
            return _result(
                True,
                f"{reason}（无专辑详情，走 A 落地）",
                decision=decision,
                candidate=item,
            )
        return _result(
            True,
            reason,
            decision=decision,
            album=detail,
            candidate=item,
        )

    # 唯一候选且没有 unknown：直接采用，不再调用 LLM（省 token，也不会被超时拖死）。
    # 存在 unknown 时说明检索结果仍有不确定项，交给 AI 判断。
    if len(valid) == 1 and not unknown:
        return _accept(valid[0], "唯一候选，直接采用")

    # ok 组多候选且没有 unknown：最高分明显领先时直接采用，
    # 只在分数接近（真歧义）时交 AI。unknown/reject 不参与直采。
    if not unknown and len(valid) >= 2:
        ranked: List[tuple[float, Candidate]] = []
        for item in valid:
            score = score_candidate(
                candidate=item,
                directory_facts=directory_facts,
                alias_provider=alias_provider,
            )
            ranked.append((float(score), item))
        ranked.sort(key=lambda pair: -pair[0])
        top_score, top_item = ranked[0]
        second_score = ranked[1][0]
        if top_score >= 75.0 and (top_score - second_score) >= 20.0:
            return _accept(
                top_item,
                f"分数领先直接采用（{top_score:g} vs {second_score:g}）",
            )

    # AI 候选池：ok/unknown/reject 三组全部进入（ok 优先），最多 8 条。
    pool = (valid + unknown + groups["reject"])[:8]
    prompt = build_prompt(
        directory=directory,
        candidates=pool,
        directory_facts=directory_facts,
        screening=screening,
    )
    try:
        reply = ask_llm(prompt, timeout)
    except TimeoutError:
        return _result(False, f"AI 超时（>{timeout:g}s）")
    except Exception as error:
        return _result(
            False,
            f"AI 异常：{error.__class__.__name__}: {error}",
        )

    decision = parse_llm_decision(reply)
    if decision is None:
        return _result(False, "AI 返回不可解析（非 JSON）")
    if decision.decision != "apply":
        return _result(
            False,
            f"AI 无法确定：{decision.reason or 'decision=none'}",
            decision=decision,
        )
    if decision.confidence < min_confidence:
        return _result(
            False,
            f"AI 置信度不足（{decision.confidence:.2f} < {min_confidence:.2f}）",
            decision=decision,
        )

    rgid = decision.release_group_id.strip()
    if not rgid:
        return _result(False, "AI 未给出 release_group_id", decision=decision)
    # 只保留「AI 给出的 ID 必须真实存在」这一项护栏：
    # 能在候选池解析到，或 fetch_album / verify_rgid 任一处确认存在即可。
    # 曲目数/时长/艺人不再复核否决——AI 判断为是就采纳。
    candidate = next((item for item in candidates if item.rgid == rgid), None)
    album = _safe_fetch(fetch_album, rgid)
    verified = album is not None
    if not verified and verify_rgid is not None:
        try:
            verified = bool(verify_rgid(rgid))
        except Exception:
            verified = False
    if candidate is None and not verified:
        return _result(
            False,
            f"release_group_id 不在候选内且 MusicBrainz 查不到：{rgid}",
            decision=decision,
        )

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

    return _result(
        True,
        "AI 校验通过" if album is not None else "AI 校验通过（无专辑详情，走 A 落地）",
        decision=decision,
        album=album,
        candidate=candidate,
    )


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


def format_candidate_trace(
    *,
    hint_album: str = "",
    hint_artist: str = "",
    candidate_total: int = 0,
    candidate_valid: int = 0,
    candidate_titles: str = "",
) -> str:
    """判定记录用的候选过程文案（含前导「；」，无需展示时返回空串）。

    - 有 AI 清洗：写明清洗后的查询词与检索/可用结果；
    - 无清洗但有淘汰：只写检索数与可用数；
    - 始终补充「候选 X 个 / 可用 Y 个」与检索结果摘要（有候选时）。
    """
    total = max(int(candidate_total or 0), 0)
    valid = max(int(candidate_valid or 0), 0)
    album = (hint_album or "").strip()
    artist = (hint_artist or "").strip()
    if total <= 0:
        return ""
    parts: List[str] = []
    if album:
        parts.append(
            f"AI 清洗「{album} / {artist or '-'}」后检索 {total} 个，"
            f"可用 {valid} 个"
        )
    elif total > valid:
        parts.append(f"检索 {total} 个，可用 {valid} 个")
    parts.append(f"候选 {total} 个 / 可用 {valid} 个")
    titles = (candidate_titles or "").strip()
    if titles:
        parts.append(f"候选：{titles}")
    return "；" + "；".join(parts)


def format_landing_detail(landing: "Landing", target: str) -> str:
    """拼装判定记录的详情行（候选过程只在有信息时追加，保持单行）。"""
    adopt = (landing.adopt_reason or "").strip()
    source = f"；{adopt}" if adopt else ""
    trace = format_candidate_trace(
        hint_album=landing.hint_album,
        hint_artist=landing.hint_artist,
        candidate_total=landing.candidate_total,
        candidate_valid=landing.candidate_valid,
        candidate_titles=landing.candidate_titles,
    )
    return (
        f"{landing.path} 路径；置信度 {landing.confidence:.2f}；目标 {target}"
        f"{source}；{landing.reason}{trace}"
    )


def adopt_kind(adopt_reason: str, hinted: bool = False) -> tuple:
    """按「是否调用过 LLM」把采用结果归为两类：直采 / AI采集。

    - ``hinted=True``：AI 清洗过查询词后检索并采用 → AI采集；
    - 唯一候选 / 分数领先直采（未调用 LLM）→ 直采；
    - 其余（多候选交给 LLM 挑选）→ AI采集。

    :return: (记录动作, 展示用词)，如 ("直采", "候选直采") / ("AI采集", "AI 采集")
    """
    if hinted:
        return ("AI采集", "AI 采集")
    text = (adopt_reason or "").strip()
    auto = text.startswith("唯一候选") or text.startswith("分数领先")
    return ("直采", "候选直采") if auto else ("AI采集", "AI 采集")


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
            reason="仅修正专辑级字段",
            updates=updates,
            confidence=decision.confidence,
            target=target,
            evidence=decision.reason,
        )

    matched = match_album_track(album, file_facts)
    rgid = album.rgid or decision.release_group_id
    artist_ids = (
        list(matched.artist_ids or []) if matched else []
    ) or list(album.artist_ids or [])
    updates = {
        "album": album.title or decision.album or None,
        "album_artist": album.album_artist or album.artist or decision.album_artist or None,
        "artist": (matched.artist if matched and matched.artist else None)
        or album.artist
        or decision.artist
        or None,
        "artist_ids": artist_ids,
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
    updates = {
        key: value
        for key, value in updates.items()
        if value not in (None, "") and value != []
    }
    return Landing(
        path="C",
        applied=True,
        reason="写入 MusicBrainz 身份" + ("并对齐曲目" if matched else "（未对齐到具体曲目）"),
        updates=updates,
        track_matched=matched is not None,
        confidence=decision.confidence,
        target=target,
        evidence=decision.reason,
    )


def apply_updates(meta: Any, info: Any, updates: Dict[str, Any]) -> None:
    """把落地字段写入内存 meta / info；单字段失败不影响其它字段。"""
    # ``artist`` 是单值字段，宿主命名与规范名层还看 ``artists`` 列表；
    # 同时写入，避免只改 ``artist`` 时目标路径仍用旧艺人。
    payload: List[Tuple[str, Any]] = []
    for key, value in updates.items():
        payload.append((key, value))
        if key == "artist" and isinstance(value, str) and value.strip():
            payload.append(("artists", [value.strip()]))
    for key, value in payload:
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


def land_updates(
    meta: Any,
    info: Any,
    updates: Dict[str, Any],
    *,
    info_factory: Optional[Callable[[Any], Any]] = None,
) -> Tuple[Any, Any]:
    """
    把落地字段写入 meta / info，``info`` 缺失时用 ``info_factory(meta)`` 重建。

    宿主在 ``discard_shared_identity=False``（单曲预览/重试）时只返回 meta、
    不返回 MusicInfo；若仍沿用原始 local_tags 的 info，AI 修正不会进入命名。
    """
    if info is None and info_factory is not None:
        try:
            info = info_factory(meta)
        except Exception:
            info = None
    apply_updates(meta, info, updates)
    return meta, info
