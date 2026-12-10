"""
歌曲候选归一化、打分与排序。

设计要点：
- 归一化只用于生成匹配键，绝不回写歌词正文或源返回的展示文本。
- 标题必须命中（完全相等或互相包含）；艺人存在时必须至少有一人命中，
  避免同名翻唱 / DJ 版仅靠“包含歌名”蒙混过关。
- 标题对不上时，主艺人命中 + 时长几乎相同 + 专辑一致可按「时长兜底」接受，
  分数低于正常标题命中与跨语言别名命中。
- 时长缺失只降分不淘汰；时长差超过 10 秒直接淘汰。
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

from .log import logger
from .models import Candidate, LyricsQuery

# 方括号 / 圆括号 / 中文书名号内的版本注释，如 (Live)、(原唱 周杰伦)、【伴奏】
_BRACKET_RE = re.compile(r"[\(（\[【][^\)）\]】]*[\)）\]】]")
# 归一化时去掉所有空白和标点，只保留文字、数字与下划线
_NON_WORD_RE = re.compile(r"[^\w]+", flags=re.UNICODE)
# 艺术家字段的常见分隔符
_ARTIST_SPLIT_RE = re.compile(r"[/&,，、;；]|\s+(?:feat\.?|ft\.?)\s+", flags=re.IGNORECASE)

# 时长容差（秒）
_DURATION_ELIMINATE = 10
_DURATION_STRONG = 2
_DURATION_WEAK = 5

# 标题 / 艺人 / 专辑 / 时长权重
_TITLE_EXACT = 45
_TITLE_CONTAINS = 25
# 同一首歌在不同站点可能登记为不同语言的标题（如 MusicBrainz 的英文曲名 vs
# 网易云/酷狗的韩文原名）。标题对不上但「艺人全中 + 时长几乎相同 + 专辑一致」
# 时按别名命中处理，分数低于真实标题命中，避免压过正常结果。
_TITLE_ALIAS = 20
_ALIAS_DURATION = 2
# 时长兜底：标题对不上、但主艺人命中且专辑一致时的最后保障。分数必须低于
# ``_TITLE_ALIAS``，确保它永远压不过正常标题命中与既有跨语言别名命中。
# 专辑一致是硬证据：候选专辑为空时不得仅凭时长接近接受。
_DURATION_FALLBACK_SCORE = 15
_DURATION_FALLBACK_DIFF = 2
# 候选派生专辑的准入：标题对不上、但主艺人全中、时长差极小且候选自带专辑名时，
# 把该候选视为「种子」，用它的专辑名去反查曲目表（插件层要求曲目 id 一致）。
# 只是发现候选，不在这里接受歌词；专辑对齐与 id 复核由插件层完成。
_SEED_DURATION_DIFF = 1
# 接受原因：插件层据此在日志里单独标记
DURATION_FALLBACK_REASON = "时长兜底"
# 专辑级兜底：按站点曲目表对齐后直接取词，分数必须低于单曲/别名命中，
# 保证不会压过真实标题命中的结果。
ALBUM_ALIGN_SCORE = 80
ALBUM_ALIGN_REASON = "专辑对齐"
_ARTIST_HIT = 30
_ARTIST_ALL_BONUS = 5
_ALBUM_HIT = 10
_DURATION_STRONG_BONUS = 15
_DURATION_WEAK_BONUS = 5
# 查询标题未含的版本标记出现在候选标题时直接淘汰，避免选中 Live / Remix /
# 伴奏等版本（查询本身要求该版本时正常参与匹配）。
_VERSION_MARKERS = (
    "live", "remix", "instrumental", "伴奏", "纯音乐", "cover", "翻唱",
    "dj", "demo", "acoustic", "karaoke", "off vocal",
    "现场", "演唱会", "消音",
)
# 接受原因：插件层据此在日志里单独标记
VERSION_MISMATCH_REASON = "版本不符"


def _host_to_simplified(value: str) -> str:
    """优先用宿主的繁简转换能力，其次 zhconv，最后原样返回。"""
    try:  # MoviePilot 宿主
        from app.foundation.text import convert  # type: ignore

        return str(convert(value, "zh-hans"))
    except Exception:
        pass
    try:
        import zhconv  # type: ignore

        return str(zhconv.convert(value, "zh-hans"))
    except Exception:
        return value


def normalize_text(value: object) -> str:
    """
    生成匹配键：去括号注释、去首尾空白、casefold、繁转简，再去标点与空白。

    该函数只服务于匹配，调用方不得把结果用于歌词正文或候选展示文本。

    :param value: 任意待归一化文本
    :return: 归一化后的匹配键
    """
    text = str(value or "")
    text = _BRACKET_RE.sub("", text)
    text = text.strip()
    text = _host_to_simplified(text.casefold())
    return _NON_WORD_RE.sub("", text)


_OPEN_BRACKETS = "(（"
_CLOSE_BRACKETS = ")）"


def _strip_bracket_segments(text: str) -> str:
    """去掉成对的括号注释（支持嵌套），只保留括号外的文本。"""
    parts: list[str] = []
    depth = 0
    for char in text:
        if char in _OPEN_BRACKETS:
            depth += 1
        elif char in _CLOSE_BRACKETS:
            if depth > 0:
                depth -= 1
            else:
                parts.append(char)
        elif depth == 0:
            parts.append(char)
    return "".join(parts)


def _top_level_bracket_contents(text: str) -> list[str]:
    """返回最外层括号内的原始内容（可再包含嵌套括号）。"""
    contents: list[str] = []
    start: Optional[int] = None
    depth = 0
    for index, char in enumerate(text):
        if char in _OPEN_BRACKETS:
            if depth == 0:
                start = index
            depth += 1
        elif char in _CLOSE_BRACKETS:
            if depth == 0:
                continue
            depth -= 1
            if depth == 0 and start is not None:
                contents.append(text[start + 1:index])
                start = None
    return contents


def _artist_key(value: object) -> str:
    """生成艺人名的比较键：casefold + 繁转简 + 去标点空白，但保留括号内内容。"""
    return _NON_WORD_RE.sub("", _host_to_simplified(str(value or "").casefold()))


def normalize_artist(value: object) -> set[str]:
    """
    把艺人名拆成可比较的归一化名称集合。

    与 :func:`normalize_text` 不同，这里**不**丢弃括号内容，而是把括号内的
    写法也当作独立名称：``宋雨琦 (YUQI)`` → ``{"宋雨琦", "yuqi"}``；
    ``우기 ((여자)아이들)`` → ``{"우기", "여자아이들"}``。

    :param value: 任意艺人名字段
    :return: 归一化名称集合；输入为空时返回空集合
    """
    text = str(value or "").strip()
    if not text:
        return set()
    names: set[str] = set()
    outer = _artist_key(_strip_bracket_segments(text))
    if outer:
        names.add(outer)
    for content in _top_level_bracket_contents(text):
        key = _artist_key(content)
        if key:
            names.add(key)
    if not names:
        key = _artist_key(text)
        if key:
            names.add(key)
    return names


def _artist_sets_hit(left: set[str], right: set[str]) -> bool:
    """两个归一化名称集合是否存在相等/互相包含的同名项。"""
    return any(_compatible_text(a, b) for a in left for b in right)


def _name_hits(name: str, candidate_sets: Sequence[set[str]]) -> bool:
    """某个原始艺人名（归一化后）是否命中任一候选艺人集合。"""
    keys = normalize_artist(name)
    return bool(keys) and any(_artist_sets_hit(keys, cand) for cand in candidate_sets)


class MatchDiagnostics:
    """
    线程内的匹配诊断收集器。

    Provider 内部会多次调用 ``rank_candidates``，插件层无法直接拿到候选淘汰
    原因。这里用 thread-local 记录：

    - ``artist_miss``：是否出现过「标题命中但艺人未命中」的候选，供插件决定
      是否触发一次 MusicBrainz 别名采集；
    - ``providers``：按源汇总候选数、合格数与淘汰原因计数，供每首歌结束时
      打一条可观测的未命中明细（只汇总计数，不逐条打印）。
    """

    def __enter__(self) -> "MatchDiagnostics":
        self.artist_miss = False
        self.providers: dict[str, dict[str, object]] = {}
        #: 各源里被淘汰、但仍可作为「候选派生专辑」种子的强候选（每个源保留首条）
        self.album_seeds: dict[str, list[Candidate]] = {}
        self._provider = ""
        self._seen: set[tuple[object, ...]] = set()
        self._previous = getattr(_MATCH_STATE, "current", None)
        _MATCH_STATE.current = self
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        _MATCH_STATE.current = self._previous
        return False

    def set_provider(self, name: str) -> None:
        """标记当前正在诊断的歌词源。"""
        self._provider = str(name or "")
        self._provider_info(self._provider)

    def mark_error(self, name: str) -> None:
        """记录某源请求异常（不逐条打印异常）。"""
        self._provider_info(str(name or ""))["error"] = True

    def _provider_info(self, name: str) -> dict[str, object]:
        return self.providers.setdefault(
            name, {"searched": 0, "eligible": 0, "reasons": {}, "error": False}
        )

    def record(self, result: ScoredCandidate) -> None:
        """记录一条候选的匹配结果；同一候选在多次 rank 中只计一次。"""
        if not self._provider:
            return
        candidate = result.candidate
        if candidate.provider_id:
            key: tuple[object, ...] = (self._provider, candidate.provider_id)
        else:
            key = (
                self._provider,
                normalize_text(candidate.title),
                tuple(
                    sorted(
                        tuple(sorted(normalize_artist(name)))
                        for name in candidate.artists
                    )
                ),
            )
        if key in self._seen:
            return
        self._seen.add(key)
        if _is_album_seed(result):
            self.album_seeds.setdefault(self._provider, []).append(result.candidate)
        info = self._provider_info(self._provider)
        info["searched"] = int(info["searched"]) + 1
        if result.eligible:
            info["eligible"] = int(info["eligible"]) + 1
            return
        reasons = info["reasons"]
        assert isinstance(reasons, dict)
        reasons[result.reason] = int(reasons.get(result.reason, 0)) + 1

    def album_seed(self, name: str) -> Optional[Candidate]:
        """返回某源的首条「候选派生专辑」种子（无则 None）。"""
        seeds = self.album_seeds.get(str(name or ""))
        return seeds[0] if seeds else None


def _record_diagnostic(result: ScoredCandidate) -> None:
    """把单条结果写入当前线程的诊断收集器（无收集器时静默跳过）。"""
    current = getattr(_MATCH_STATE, "current", None)
    if current is not None:
        current.record(result)


_MATCH_STATE = threading.local()


def _mark_artist_miss() -> None:
    """把当前线程正在收集的诊断标记为「出现过艺人未命中」."""
    current = getattr(_MATCH_STATE, "current", None)
    if current is not None:
        current.artist_miss = True


def split_artists(value: object) -> tuple[str, ...]:
    """
    拆分艺术家字段，兼容 ``A/B``、``A & B``、``A、B`` 与 ``A feat. B``。

    :param value: 源返回的艺术家字段，可为字符串或可迭代对象
    :return: 去空后的艺术家名元组
    """
    if value is None:
        return ()
    if isinstance(value, (list, tuple, set, frozenset)):
        raw_items = [str(item) for item in value]
    else:
        raw_items = [str(value)]
    artists: list[str] = []
    for raw in raw_items:
        for part in _ARTIST_SPLIT_RE.split(raw):
            name = part.strip()
            if name:
                artists.append(name)
    return tuple(artists)


_CJK_OR_WORD_RE = re.compile(r"[^0-9a-z\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")


def album_key(value: object) -> str:
    """把专辑名归一为可比较的键：保留括号内容，只去标点与空白。

    ``normalize_text`` 会丢掉括号里的写法（「二十七 (27)」→「二十七」），
    专辑名跨语言时（27 ↔ 二十七 (27)）就会误判，因此专辑比较单独用这套键。
    """
    return _CJK_OR_WORD_RE.sub("", str(value or "").strip().casefold())


def _compatible_text(expected: str, candidate: str) -> bool:
    """判断两个归一化文本是否可视为同一艺人/专辑（相等或互相包含）。"""
    if not expected or not candidate:
        return False
    return expected == candidate or expected in candidate or candidate in expected


@dataclass(frozen=True)
class ScoredCandidate:
    """带匹配分与淘汰原因的候选。

    ``duration_diff`` / ``primary_matched`` / ``all_primary_matched`` /
    ``version_mismatch`` 是打分时的中间证据，供诊断层判断「候选派生专辑」种子。
    """

    candidate: Candidate
    score: int
    title_score: int
    artist_score: int
    album_score: int
    duration_score: int
    eligible: bool
    reason: str = ""
    duration_diff: Optional[int] = None
    primary_matched: bool = False
    all_primary_matched: bool = False
    version_mismatch: bool = False


def _is_album_seed(result: ScoredCandidate) -> bool:
    """是否为「候选派生专辑」的种子。

    条件：标题完全对不上、全部主艺人命中、时长差 ≤1 秒、候选自带专辑名、
    不含查询未要求的版本标记。种子只用于反查曲目表，最终取词还要求
    专辑曲目 id 与种子一致，因此这里只做保守准入。
    """
    candidate = result.candidate
    return (
        not result.eligible
        and result.title_score == 0
        and result.all_primary_matched
        and result.duration_diff is not None
        and result.duration_diff <= _SEED_DURATION_DIFF
        and bool(str(candidate.album or "").strip())
        and bool(candidate.provider_id)
        and not result.version_mismatch
    )


def _contains_marker(text: str, marker: str) -> bool:
    """判断版本标记是否作为独立词出现在标题中，避免 alive 误判为 live。"""
    if not text:
        return False
    if marker.isascii():
        return re.search(rf"(?<![a-z]){re.escape(marker)}(?![a-z])", text) is not None
    return marker in text


def score_candidate(query: LyricsQuery, candidate: Candidate) -> ScoredCandidate:
    """
    按规格给单条候选打分。

    - 标题完全相等 45 / 包含 25；
    - 艺人命中（主名或别名，任一即可）30；主名列表全部命中再 +5；
    - 专辑命中 10；
    - 时长差 ≤2s +15、≤5s +5、>10s 淘汰；时长缺失不淘汰。
    - 标题未命中，或查询有艺人但艺人未命中 → 直接不合适；
      标题未命中但主艺人命中、时长差 ≤2s、且专辑一致时按「时长兜底」接受，
      分数低于正常标题命中；候选专辑为空时无论时长多接近都不接受。
    - 查询标题不含某版本标记而候选标题含有时 → 直接淘汰（查询含同一标记时豁免）。

    :param query: 标准化查询条件
    :param candidate: 源返回的候选
    :return: 打分结果
    """
    expected_title = normalize_text(query.title)
    cand_title = normalize_text(candidate.title)

    # 双语标题（「中文（English）」）只要有一支写法对上就算命中
    expected_variants = {
        normalize_text(variant) for variant in getattr(query, "title_variants", ()) or ()
    }
    expected_variants.discard("")

    title_score = 0
    if expected_variants and cand_title:
        if cand_title in expected_variants:
            title_score = _TITLE_EXACT
        elif any(
            variant in cand_title or cand_title in variant
            for variant in expected_variants
        ):
            title_score = _TITLE_CONTAINS
    elif expected_title and cand_title:
        if expected_title == cand_title:
            title_score = _TITLE_EXACT
        elif expected_title in cand_title or cand_title in expected_title:
            title_score = _TITLE_CONTAINS

    # 艺人比对：主名 + 别名全部纳入候选池，按「名称集合交集」判断命中。
    expected_artist_sets = [
        keys for keys in (normalize_artist(name) for name in query.all_artist_names) if keys
    ]
    cand_artist_sets = [
        keys for keys in (normalize_artist(name) for name in candidate.artists) if keys
    ]
    artist_score = 0
    primary_names = [name for name in query.artists if str(name or "").strip()]
    # 全部主艺人是否都直接命中（不使用别名，别名无法安全归属到具体主艺人）。
    all_primary_matched = bool(primary_names) and all(
        _name_hits(name, cand_artist_sets) for name in primary_names
    )
    if expected_artist_sets:
        hit_any = any(
            _artist_sets_hit(expected, cand)
            for expected in expected_artist_sets
            for cand in cand_artist_sets
        )
        if hit_any:
            artist_score = _ARTIST_HIT
            # 只有单一主艺人时，别名池可无歧义地归属给该艺人（YUQI ↔ 宋雨琦），
            # all-bonus 允许别名参与；多主艺人时别名无法归属——否则 Crush 的
            # 韩文别名会顶替 IU——只认主名直接命中。
            aliases = (
                tuple(alias for alias in query.artist_aliases if str(alias or "").strip())
                if len(primary_names) == 1
                else ()
            )
            if primary_names and all(
                _name_hits(name, cand_artist_sets)
                or any(_name_hits(alias, cand_artist_sets) for alias in aliases)
                for name in primary_names
            ):
                artist_score += _ARTIST_ALL_BONUS

    album_score = 0
    expected_album = normalize_text(query.album)
    expected_album_key = album_key(query.album)
    candidate_album_key = album_key(candidate.album)
    if expected_album and _compatible_text(expected_album, normalize_text(candidate.album)):
        album_score = _ALBUM_HIT
    elif expected_album_key and _compatible_text(expected_album_key, candidate_album_key):
        album_score = _ALBUM_HIT

    duration_score = 0
    duration_eliminated = False
    duration_diff: Optional[int] = None
    if query.duration and candidate.duration:
        diff = abs(int(query.duration) - int(candidate.duration))
        duration_diff = diff
        if diff > _DURATION_ELIMINATE:
            duration_eliminated = True
        elif diff <= _DURATION_STRONG:
            duration_score = _DURATION_STRONG_BONUS
        elif diff <= _DURATION_WEAK:
            duration_score = _DURATION_WEAK_BONUS

    # 跨语言标题别名：曲名写成英文/译文时，CN 站点常只登记原文（韩文/中文）标题。
    # 艺人命中 + 时长几乎相同 + 专辑一致足以认定同一首歌；专辑一致是硬证据，
    # 候选专辑为空或查询本身不带专辑时不再仅凭时长接受。
    alias_album_ok = album_score > 0
    # 只要有主艺人对上即可：曲目常带 feat. 嘉宾，站点侧嘉宾名可能是译名/汉字写法，
    # 要求“艺人全中”会让这类曲目永远进不来。
    # 主艺人是否命中：必须接受别名（YUQI ↔ 宋雨琦），否则「英文曲名 / 中文原名」
    # 这类跨语言场景即使时长与专辑完全一致，时长兜底也永远进不来。
    primary_matched = any(
        _name_hits(name, cand_artist_sets)
        for name in (query.primary_artist, *query.artist_aliases)
        if str(name or "").strip()
    ) and bool(expected_artist_sets)

    # 标题未命中时打印完整证据，便于确认宿主的 duration 是否真的传到了插件。
    if title_score == 0:
        logger.debug(
            "【多源歌词】标题未命中诊断："
            f"expected={query.title!r} album={query.album!r} duration={query.duration}；"
            f"candidate={candidate.title!r} album={candidate.album!r} "
            f"duration={candidate.duration}；"
            f"diff={duration_diff} primary_matched={primary_matched}"
        )

    # 时长兜底（最后保障）：标题对不上、但专辑一致时按它接受，日志可单独标记；
    # 此时分数低于 _TITLE_ALIAS，不会压过真实标题命中。专辑为空是危险信号，
    # 不能因为时长接近（181.2s≈181s）就把无关歌曲当成同一个录音。
    duration_fallback = (
        title_score == 0
        and primary_matched
        and duration_diff is not None
        and duration_diff <= _DURATION_FALLBACK_DIFF
        and alias_album_ok
    )
    if duration_fallback:
        title_score = _DURATION_FALLBACK_SCORE
    elif (
        title_score == 0
        and primary_matched
        and duration_diff is not None
        and alias_album_ok
        and duration_diff <= _ALIAS_DURATION
    ):
        # 跨语言别名层同样必须带专辑一致这个证据。
        title_score = _TITLE_ALIAS

    # 版本判断必须看原始标题：归一化会去掉括号里的 (Live)/(Remix) 标记。
    # 查询未要求、候选却带版本标记 → 硬淘汰（查询本身含同一标记时豁免）。
    raw_cand_title = str(candidate.title or "").casefold()
    raw_expected_title = str(query.title or "").casefold()
    version_mismatch = bool(raw_cand_title) and any(
        _contains_marker(raw_cand_title, marker)
        and not _contains_marker(raw_expected_title, marker)
        for marker in _VERSION_MARKERS
    )

    eligible = True
    reason = DURATION_FALLBACK_REASON if duration_fallback else ""
    if title_score == 0:
        eligible = False
        reason = "标题未命中"
    elif version_mismatch:
        eligible = False
        reason = VERSION_MISMATCH_REASON
    elif expected_artist_sets and artist_score == 0:
        eligible = False
        reason = "艺人未命中"
        _mark_artist_miss()
    elif duration_eliminated:
        eligible = False
        reason = "时长相差超过 10 秒"

    total = title_score + artist_score + album_score + duration_score
    return ScoredCandidate(
        candidate=candidate,
        score=min(100, total),
        title_score=title_score,
        artist_score=artist_score,
        album_score=album_score,
        duration_score=duration_score,
        eligible=eligible,
        reason=reason,
        duration_diff=duration_diff,
        primary_matched=primary_matched,
        all_primary_matched=all_primary_matched,
        version_mismatch=version_mismatch,
    )


def rank_candidates(
    query: LyricsQuery,
    candidates: Iterable[Candidate],
) -> list[ScoredCandidate]:
    """
    过滤不合适候选并按匹配分降序排序；同分时保留源返回顺序。

    :param query: 标准化查询条件
    :param candidates: 源返回候选
    :return: 仅含合适候选的排序结果；没有命中时为空列表
    """
    scored: list[tuple[int, ScoredCandidate]] = []
    for index, candidate in enumerate(candidates):
        result = score_candidate(query, candidate)
        _record_diagnostic(result)
        if result.eligible:
            scored.append((index, result))
    scored.sort(key=lambda pair: (-pair[1].score, pair[0]))
    return [result for _, result in scored]


def pick_best(
    query: LyricsQuery,
    candidates: Iterable[Candidate],
) -> Optional[ScoredCandidate]:
    """返回排序后的第一条合适候选，绝不直接取搜索首条。"""
    ranked = rank_candidates(query, candidates)
    return ranked[0] if ranked else None


def to_optional_int(value: object) -> Optional[int]:
    """
    把来源不一的时长字段安全转成整数秒。

    支持 ``"269"``、``269.0``、``None``；无法解析时返回 None。
    """
    if value in (None, ""):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def iter_artist_ids(value: object) -> tuple[str, ...]:
    """
    把宿主的 artist_ids 字段统一成字符串 id 序列（保留顺序、去空去重）。

    兼容 ``["mbid"]``、对象列表（取 ``.id``）与逗号分隔字符串。
    """
    if value is None:
        return ()
    if isinstance(value, str):
        raw_items: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw_items = list(value)
    else:
        raw_items = (value,)
    ids: list[str] = []
    for item in raw_items:
        text = str(getattr(item, "id", item) or "").strip()
        if text and text not in ids:
            ids.append(text)
    return tuple(ids)


def iter_artist_names(value: object) -> Sequence[str]:
    """把宿主的 artists 字段统一成字符串序列（保留顺序）。"""
    if value is None:
        return ()
    if isinstance(value, (list, tuple, set, frozenset)):
        names: list[str] = []
        for item in value:
            name = getattr(item, "name", item)
            text = str(name or "").strip()
            if text:
                names.append(text)
        return tuple(names)
    text = str(value).strip()
    return (text,) if text else ()
