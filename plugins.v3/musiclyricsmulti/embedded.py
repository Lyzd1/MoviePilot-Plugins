"""
内嵌「逐字歌词」（A2 增强 LRC）判定与标签清理。

本模块只依赖标准库：``mutagen`` 一律在函数内部导入，保证模块导入与纯判定
逻辑可以在没有 mutagen 的宿主机上直接跑单元测试。

判定的两种形态
==============
1. **A2 增强 LRC**：行级时间戳之外，每个字/词前带 ``<mm:ss.xx>``，例如
   ``[00:00.00]<00:00.00>我<00:00.25>不<00:00.47>难<00:00.68>过``；
2. **行内多组方括号时间戳交错**：``[00:01.00]我[00:01.20]不[00:01.40]难``，
   每段文本不超过 3 个字。

普通行级 LRC、行首多时间戳前缀、纯文本里的 ``<...>`` 都**不得**被判为逐字。
"""

from __future__ import annotations

import os
import re
import shutil
import statistics
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence, Tuple

# 尖括号逐字时间戳：<mm:ss> / <mm:ss.xx> / <mm:ss:xx>
_ANGLE_TS_PATTERN = re.compile(r"<\d{1,3}:\d{2}(?:[.:]\d{1,3})?>")
# 方括号行内时间戳：[mm:ss] / [mm:ss.xx] / [mm:ss:xx]
_BRACKET_TS_PATTERN = re.compile(r"\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]")
# LRC 元数据行（不参与有效行统计）
_METADATA_LINE_PATTERN = re.compile(
    r"^\s*\[(?:ti|ar|al|by|offset|length|re|ve|tool)\s*:.*\]\s*$",
    re.IGNORECASE,
)
# 同步歌词记录匹配：括号注释与标点只用于生成匹配键
_IDENTITY_BRACKET_RE = re.compile(r"[\(（\[【][^\)）\]】]*[\)）\]】]")
_IDENTITY_NON_WORD_RE = re.compile(r"[^\w]+", flags=re.UNICODE)
# 记录匹配的时长容差（秒）
_IDENTITY_DURATION_TOLERANCE = 3.0
# 不同标签容器的歌词身份键（归一化后）到字段的映射
_IDENTITY_TAG_FIELDS = {
    "title": "title",
    "tit2": "title",
    "\xa9nam": "title",
    "artist": "artist",
    "tpe1": "artist",
    "\xa9art": "artist",
    "author": "artist",
    "wm/author": "artist",
    "albumartist": "albumartist",
    "album_artist": "albumartist",
    "tpe2": "albumartist",
    "aart": "albumartist",
    "album": "album",
    "talb": "album",
    "\xa9alb": "album",
    "wm/albumtitle": "album",
}

# Vorbis / FLAC 歌词键（去掉空格、下划线并小写后比较）
_WORD_LEVEL_VORBIS_KEYS = frozenset(
    {"lyrics", "unsyncedlyrics", "syncedlyrics", "lyricsfile"}
)
# MP4 歌词键
_MP4_LYRICS_KEYS = frozenset({"\xa9lyr"})
# APEv2 歌词键（小写后比较）
_APE_LYRICS_KEYS = frozenset({"lyrics", "syncedlyrics"})
# ASF 歌词键（小写后比较）
_ASF_LYRICS_KEYS = frozenset({"wm/lyrics", "wm/lyrics_synchronised"})


@dataclass
class CleanupResult:
    """单个音频文件的标签清理结果。"""

    path: str
    changed: bool = False
    lyrics_found: bool = False
    removed: List[str] = field(default_factory=list)
    error: str = ""
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        """没有错误即视为执行成功。"""
        return not self.error


def _valid_lines(text: str) -> List[str]:
    """返回非空且非元数据的有效歌词行。"""
    lines: List[str] = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if _METADATA_LINE_PATTERN.match(line):
            continue
        lines.append(line)
    return lines


def _is_interleaved_short_line(line: str) -> bool:
    """判断一行是否为「多组方括号时间戳交错 + 每段文本≤3字」。

    行首连续多个时间戳前缀（``[00:01][00:05]歌词``）的所有时间戳之间都没有
    文本，不算交错，避免把普通多时间戳行误判为逐字。
    """
    matches = list(_BRACKET_TS_PATTERN.finditer(line))
    if len(matches) < 2:
        return False
    segments: List[str] = []
    interleaved = False
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(line)
        segment = line[start:end].strip()
        if not segment:
            continue
        segments.append(segment)
        if index + 1 < len(matches):
            interleaved = True
    if not interleaved or not segments:
        return False
    return all(len(segment) <= 3 for segment in segments)


def detect_word_level_text(text: str) -> bool:
    """判断一段歌词文本是否为逐字歌词（A2 增强 LRC 或行内交错短句）。

    判据：

    * A2：尖括号时间戳总数 ≥3，且含尖括号的行占有效行 ≥30%；
    * 行内交错：满足交错短句的行 ≥3，且占有效行 ≥30%。

    :param text: 歌词文本
    :return: 逐字歌词返回 True
    """
    if not text:
        return False
    lines = _valid_lines(text)
    if not lines:
        return False

    angle_total = 0
    angle_lines = 0
    for line in lines:
        count = len(_ANGLE_TS_PATTERN.findall(line))
        if count:
            angle_total += count
            angle_lines += 1
    if angle_total >= 3 and angle_lines / len(lines) >= 0.30:
        return True

    interleaved = sum(1 for line in lines if _is_interleaved_short_line(line))
    return interleaved >= 3 and interleaved / len(lines) >= 0.30


def _entry_time_text(entry: Any) -> Tuple[Optional[float], str]:
    """把 SYLT 条目（元组 / 字典 / 对象）归一为 ``(时间, 文本)``。"""
    time_value: Any = None
    text_value: Any = ""
    if isinstance(entry, (tuple, list)) and len(entry) >= 2:
        # mutagen 的 SYLT 是 (text, timestamp)；也兼容 (timestamp, text)
        first, second = entry[0], entry[1]
        try:
            float(first)
        except (TypeError, ValueError):
            time_value, text_value = second, first
        else:
            time_value, text_value = first, second
    elif isinstance(entry, dict):
        for key in ("time", "timestamp", "start", "offset"):
            if key in entry:
                time_value = entry[key]
                break
        for key in ("text", "content", "value"):
            if key in entry:
                text_value = entry[key]
                break
    else:
        for key in ("time", "timestamp", "start", "offset"):
            if hasattr(entry, key):
                time_value = getattr(entry, key)
                break
        for key in ("text", "content", "value"):
            if hasattr(entry, key):
                text_value = getattr(entry, key)
                break
    try:
        time_number: Optional[float] = float(time_value)
    except (TypeError, ValueError):
        time_number = None
    return time_number, str(text_value or "").strip()


def detect_word_level_sylt(entries: Iterable[Any]) -> bool:
    """判断 SYLT 条目是否为逐字级别。

    判据：有效条目 ≥5、相邻时间戳中位间隔 ≤1000ms、≥70% 的条目文本长度 ≤3。

    :param entries: 形如 ``[(text, time_ms), ...]`` 的可迭代对象
    :return: 逐字级别返回 True
    """
    if not entries:
        return False
    parsed: List[Tuple[float, str]] = []
    for entry in entries:
        timestamp, text = _entry_time_text(entry)
        if timestamp is not None:
            parsed.append((timestamp, text))
    if len(parsed) < 5:
        return False
    parsed.sort(key=lambda item: item[0])
    gaps = [
        parsed[index + 1][0] - parsed[index][0]
        for index in range(len(parsed) - 1)
        if parsed[index + 1][0] >= parsed[index][0]
    ]
    if not gaps or statistics.median(gaps) > 1000:
        return False
    short = sum(1 for _, text in parsed if len(text) <= 3)
    return short / len(parsed) >= 0.70


def find_line_level_sidecar(audio_path: Path) -> Tuple[Optional[Path], str]:
    """按父目录扫描与音频同名（stem 相同）的 ``.lrc`` 旁挂歌词。

    使用 ``os.listdir`` 而不是 glob，避免路径中的 ``[]``、``*`` 被当作
    通配符字符类。先做 stem 精确匹配，再退回大小写不敏感匹配。

    :param audio_path: 音频文件路径
    :return: ``(旁挂路径或 None, 说明)``
    """
    path = Path(audio_path)
    parent = path.parent
    try:
        names = sorted(os.listdir(parent))
    except OSError as error:
        return None, f"无法读取目录（{error.__class__.__name__}: {error}）"

    stem = path.stem
    lrc_names = [
        name
        for name in names
        if os.path.splitext(name)[1].casefold() == ".lrc"
    ]
    for name in lrc_names:
        if os.path.splitext(name)[0] == stem:
            return parent / name, "精确匹配"
    for name in lrc_names:
        if os.path.splitext(name)[0].casefold() == stem.casefold():
            return parent / name, f"大小写不一致（{name}）"
    return None, "同目录未找到行级 .lrc"


@dataclass(frozen=True)
class LyricsRecord:
    """本插件刚为某首歌拿到同步歌词时留下的内存记录。"""

    title: str
    artists: Tuple[str, ...] = ()
    album: str = ""
    duration: Optional[float] = None
    created_at: float = 0.0


@dataclass(frozen=True)
class AudioIdentity:
    """从音频文件标签读出的身份信息（未归一化，供匹配使用）。"""

    title: str = ""
    artists: Tuple[str, ...] = ()
    album: str = ""
    duration: Optional[float] = None


def normalize_identity_text(value: Any) -> str:
    """生成同步歌词记录匹配键：去括号注释、casefold、去标点与空白。"""
    text = _IDENTITY_BRACKET_RE.sub("", str(value or "")).strip()
    return _IDENTITY_NON_WORD_RE.sub("", text.casefold())


def _identity_artists(value: Any) -> Tuple[str, ...]:
    """把单值 / 多值艺人字段归一化为去重元组。"""
    if value is None:
        return ()
    if isinstance(value, str):
        raw_items: List[Any] = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw_items = list(value)
    else:
        raw_items = [value]
    names: List[str] = []
    for item in raw_items:
        name = normalize_identity_text(item)
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _coerce_identity_duration(value: Any) -> Optional[float]:
    """把时长安全转成正的浮点秒数；不可用时返回 None。"""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def build_lyrics_record(
    title: Any,
    artists: Any = (),
    album: Any = "",
    duration: Any = None,
    created_at: Optional[float] = None,
) -> LyricsRecord:
    """用宿主查询条件构造一条归一化的同步歌词记录。"""
    return LyricsRecord(
        title=normalize_identity_text(title),
        artists=_identity_artists(artists),
        album=normalize_identity_text(album),
        duration=_coerce_identity_duration(duration),
        created_at=time.time() if created_at is None else float(created_at),
    )


def match_lyrics_record(
    record: Optional[LyricsRecord],
    title: Any,
    artists: Any = (),
    album: Any = "",
    duration: Any = None,
) -> bool:
    """判断音频标签身份是否命中一条同步歌词记录。

    命中条件：标题规范化后相等；专辑双方都有值时相等；时长双方都有值时
    差值不超过 3 秒；艺人双方都有值时至少有一个名字相同。任一侧缺少某项
    信息时该项不参与否决，避免宿主标签缺字段导致永远无法确认。

    :param record: :func:`build_lyrics_record` 构造的记录
    :param title: 音频标签标题
    :param artists: 音频标签艺人（单值或多值）
    :param album: 音频标签专辑
    :param duration: 音频时长（秒）
    :return: 命中返回 True
    """
    if record is None:
        return False
    record_title = normalize_identity_text(record.title)
    if not record_title or record_title != normalize_identity_text(title):
        return False

    record_album = normalize_identity_text(record.album)
    audio_album = normalize_identity_text(album)
    if record_album and audio_album and record_album != audio_album:
        return False

    record_duration = _coerce_identity_duration(record.duration)
    audio_duration = _coerce_identity_duration(duration)
    if record_duration is not None and audio_duration is not None:
        if abs(record_duration - audio_duration) > _IDENTITY_DURATION_TOLERANCE:
            return False

    record_artists = set(_identity_artists(record.artists))
    audio_artists = set(_identity_artists(artists))
    if record_artists and audio_artists and not (record_artists & audio_artists):
        return False
    return True


def _normalize_identity_key(value: Any) -> str:
    """标签键归一化：casefold 并去掉空格、下划线。"""
    return str(value).casefold().replace(" ", "").replace("_", "")


def _identity_tag_texts(value: Any) -> List[str]:
    """把任意标签值（字符串 / 帧 / 多值）拆成非空文本列表。"""
    texts: List[str] = []
    for item in _as_value_list(value):
        inner = getattr(item, "text", None)
        candidates = _as_value_list(inner) if inner is not None else [item]
        for candidate in candidates:
            text = _coerce_text(candidate).strip()
            if text and text not in texts:
                texts.append(text)
    return texts


def read_audio_identity(path: Path) -> Optional[AudioIdentity]:
    """用 mutagen 读取音频标签身份；无法识别或读取失败时返回 None。

    ``mutagen`` 只在函数内部导入，保证本模块的纯判定逻辑可在没有 mutagen
    的环境里直接单测。
    """
    try:
        import mutagen  # type: ignore

        try:
            audio = mutagen.File(str(path), easy=True)
        except Exception:
            audio = None
        if audio is None:
            audio = mutagen.File(str(path))
        if audio is None:
            return None

        tags = getattr(audio, "tags", None) or {}
        values: dict = {"title": [], "artist": [], "albumartist": [], "album": []}
        try:
            tag_items = list(tags.items())
        except Exception:
            tag_items = []
        for key, value in tag_items:
            field = _IDENTITY_TAG_FIELDS.get(_normalize_identity_key(key))
            if field is None:
                continue
            for text in _identity_tag_texts(value):
                if text not in values[field]:
                    values[field].append(text)

        artists = values["artist"] or values["albumartist"]
        length = getattr(getattr(audio, "info", None), "length", None)
        return AudioIdentity(
            title=values["title"][0] if values["title"] else "",
            artists=tuple(artists),
            album=values["album"][0] if values["album"] else "",
            duration=_coerce_identity_duration(length),
        )
    except Exception:
        return None


def audio_signature(path: Path) -> Tuple[int, int, int]:
    """返回用于判断文件是否稳定的签名 ``(ino, size, mtime_ns)``。"""
    stat = Path(path).stat()
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _normalize_key(key: Any) -> str:
    """标签键归一化：小写并去掉空格、下划线。"""
    return str(key).casefold().replace(" ", "").replace("_", "")


def _coerce_text(value: Any) -> str:
    """把标签值安全转成文本。"""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="ignore")
    return str(value or "")


def _as_value_list(value: Any) -> List[Any]:
    """把单值/多值标签统一成列表。"""
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _filter_values(
    values: Sequence[Any], result: CleanupResult, label: str
) -> List[Any]:
    """过滤出非逐字的标签值，并把被删的键名记入结果。"""
    kept: List[Any] = []
    for value in values:
        text = _coerce_text(value)
        result.lyrics_found = True
        if detect_word_level_text(text):
            result.removed.append(label)
        else:
            kept.append(value)
    return kept


def _remove_id3_frame(tags: Any, key: Any, frame: Any) -> None:
    """删除单个 ID3 帧。

    mutagen 1.47 的 ``ID3`` 没有 ``remove(frame)`` 方法，这里优先调用未来
    版本可能提供的逐帧 ``remove``，否则按帧自身的 HashKey 删除**这一个**
    帧，绝不使用会连坐同类型全部帧的 ``delall``。
    """
    remover = getattr(tags, "remove", None)
    if callable(remover):
        try:
            remover(frame)
            return
        except Exception:
            pass
    del tags[key]


def _cleanup_vorbis(tags: Any, result: CleanupResult, dry_run: bool) -> None:
    """处理 Vorbis / FLAC 注释：逐键、逐值过滤。"""
    for key in list(tags.keys()):
        if _normalize_key(key) not in _WORD_LEVEL_VORBIS_KEYS:
            continue
        values = _as_value_list(tags[key])
        kept = _filter_values(values, result, str(key))
        if len(kept) == len(values):
            continue
        result.changed = True
        if dry_run:
            continue
        if kept:
            tags[key] = kept
        else:
            del tags[key]


def _cleanup_id3(tags: Any, result: CleanupResult, dry_run: bool) -> None:
    """处理 ID3：USLT / SYLT 逐帧判定、逐帧删除。"""
    from mutagen.id3 import SYLT, USLT  # type: ignore

    for key, frame in list(tags.items()):
        if isinstance(frame, USLT):
            result.lyrics_found = True
            if detect_word_level_text(_coerce_text(getattr(frame, "text", ""))):
                result.changed = True
                result.removed.append(f"{key}")
                if not dry_run:
                    _remove_id3_frame(tags, key, frame)
        elif isinstance(frame, SYLT):
            result.lyrics_found = True
            if detect_word_level_sylt(getattr(frame, "text", None) or []):
                result.changed = True
                result.removed.append(f"{key}")
                if not dry_run:
                    _remove_id3_frame(tags, key, frame)


def _cleanup_mp4(tags: Any, result: CleanupResult, dry_run: bool) -> None:
    """处理 MP4 ``©lyr``：逐值过滤。"""
    for key in list(tags.keys()):
        if str(key).casefold() not in _MP4_LYRICS_KEYS:
            continue
        values = _as_value_list(tags[key])
        kept = _filter_values(values, result, str(key))
        if len(kept) == len(values):
            continue
        result.changed = True
        if dry_run:
            continue
        if kept:
            tags[key] = kept
        else:
            del tags[key]


def _cleanup_ape(tags: Any, result: CleanupResult, dry_run: bool) -> None:
    """处理 APEv2 ``Lyrics`` / ``SyncedLyrics``：逐值过滤。"""
    for key in list(tags.keys()):
        if str(key).casefold() not in _APE_LYRICS_KEYS:
            continue
        value = tags[key]
        # APETextValue 本身是字符串列表，直接迭代即可
        try:
            values = list(value)
        except TypeError:
            values = [value]
        kept = _filter_values(values, result, str(key))
        if len(kept) == len(values):
            continue
        result.changed = True
        if dry_run:
            continue
        if kept:
            tags[key] = [str(item) for item in kept]
        else:
            del tags[key]


def _cleanup_asf(tags: Any, result: CleanupResult, dry_run: bool) -> None:
    """处理 ASF ``WM/Lyrics`` / ``WM/Lyrics_Synchronised``：逐值过滤。"""
    for key in list(tags.keys()):
        if str(key).casefold() not in _ASF_LYRICS_KEYS:
            continue
        try:
            values = _as_value_list(tags[key])
        except KeyError:
            continue
        kept: List[Any] = []
        for value in values:
            result.lyrics_found = True
            text = _coerce_text(getattr(value, "value", value))
            if detect_word_level_text(text):
                result.removed.append(str(key))
            else:
                kept.append(getattr(value, "value", value))
        if len(kept) == len(values):
            continue
        result.changed = True
        if dry_run:
            continue
        if kept:
            tags[key] = kept
        else:
            del tags[key]


def _apply_cleanup(audio: Any, dry_run: bool) -> CleanupResult:
    """按标签容器类型分派清理逻辑。"""
    result = CleanupResult(path="", dry_run=dry_run)
    tags = getattr(audio, "tags", None)
    if tags is None:
        return result

    from mutagen.apev2 import APEv2  # type: ignore
    from mutagen.asf import ASFTags  # type: ignore
    from mutagen.id3 import ID3  # type: ignore
    from mutagen.mp4 import MP4Tags  # type: ignore

    if isinstance(tags, ID3):
        _cleanup_id3(tags, result, dry_run)
    elif isinstance(tags, MP4Tags):
        _cleanup_mp4(tags, result, dry_run)
    elif isinstance(tags, APEv2):
        _cleanup_ape(tags, result, dry_run)
    elif isinstance(tags, ASFTags):
        _cleanup_asf(tags, result, dry_run)
    else:
        # Vorbis / FLAC / Ogg 等 dict-like 注释
        _cleanup_vorbis(tags, result, dry_run)
    return result


def _copy_for_write(path: Path) -> Path:
    """为硬链接/符号链接准备同目录独立副本（保留权限与时间）。"""
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{path.stem}.", suffix=path.suffix, dir=str(path.parent)
    )
    os.close(descriptor)
    shutil.copy2(path, temp_name)
    return Path(temp_name)


def remove_word_level_tags(path: Path, dry_run: bool = False) -> CleanupResult:
    """删除音频文件中命中逐字判定的歌词标签，保留同键其它值与其它歌词键。

    * 只删命中的那一个值 / 帧，多值标签过滤后写回；
    * ID3 的 ``USLT`` / ``SYLT`` 逐帧删除，不使用 ``delall``；
    * 硬链接或符号链接文件先复制同目录副本，改副本后 ``os.replace`` 回目标，
      避免改动共享 inode 的其它链接；
    * 任何异常都捕获为 ``CleanupResult.error``，绝不向上抛出。

    :param path: 音频文件路径
    :param dry_run: 为 True 时只判定不写盘
    :return: 清理结果
    """
    path = Path(path)
    result = CleanupResult(path=str(path), dry_run=dry_run)
    temp_path: Optional[Path] = None
    try:
        import mutagen  # type: ignore

        need_copy = False
        if not dry_run:
            try:
                need_copy = path.is_symlink() or path.stat().st_nlink > 1
            except OSError as error:
                result.error = f"无法读取文件状态（{error.__class__.__name__}: {error}）"
                return result

        target = path
        if need_copy:
            temp_path = _copy_for_write(path)
            target = temp_path

        audio = mutagen.File(str(target), easy=False)
        if audio is None:
            raise ValueError("mutagen 无法识别该音频容器")
        result = _apply_cleanup(audio, dry_run)
        result.path = str(path)
        result.dry_run = dry_run

        if result.changed and not dry_run:
            audio.save()
            if temp_path is not None:
                os.replace(str(temp_path), str(path))
                temp_path = None
        return result
    except Exception as error:  # 任何异常都只作为失败原因返回
        result.error = f"{error.__class__.__name__}: {error}"
        return result
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass
