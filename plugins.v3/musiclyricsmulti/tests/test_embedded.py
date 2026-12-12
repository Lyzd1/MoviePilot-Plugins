"""
内嵌逐字歌词判定与旁挂查找的验收测试。

覆盖：

1. A2 增强 LRC（``<mm:ss.xx>`` 字前时间戳）判为逐字；
2. 普通行级 LRC、行首多时间戳前缀、纯文本 ``<...>`` 判为非逐字；
3. 行内多组方括号时间戳交错 + 每段文本≤3 字判为逐字；
4. SYLT：条目数、相邻间隔、文本长度三项判据；
5. 旁挂 ``.lrc`` 查找：stem 精确优先、大小写不敏感兜底、路径含 ``[]``；
6. 文件签名返回 ``(ino, size, mtime_ns)``。

测试不依赖 MoviePilot 运行时与 mutagen，可直接
``python3 -m unittest discover -s tests -q``。
"""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path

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

from musiclyricsmulti.embedded import (  # noqa: E402
    audio_signature,
    build_lyrics_record,
    detect_word_level_sylt,
    detect_word_level_text,
    find_line_level_sidecar,
    match_lyrics_record,
)

_A2_SAMPLE = """[ti:我不难过]
[ar:李荣浩]
[al:单曲]
[00:00.00]<00:00.00>我<00:00.25>不<00:00.47>难<00:00.68>过
[00:01.58]<00:01.58>词：<00:01.81>杨<00:02.03>明<00:02.24>学
[00:02.45]<00:02.45>曲：<00:02.65>李<00:02.85>偲<00:03.06>菘
[00:18.15]<00:18.15>又<00:18.59>站<00:18.95>在<00:19.33>你<00:19.75>家<00:20.23>门<00:20.58>口
"""

_LINE_LEVEL_SAMPLE = """[ti:普通歌词]
[00:01.00]你好
[00:02.00]世界
[00:03.00]再见
[00:04.00]这是一句完整的一行歌词
"""

_MULTI_PREFIX_SAMPLE = """[00:01.00][00:05.00]同一句歌词
[00:02.00][00:06.00]另一句歌词
[00:03.00][00:07.00]再来一句歌词
"""

_PLAIN_TEXT_SAMPLE = """<h1>标题</h1>
artist <unknown>
compare a < b
没有时间戳的纯文本
"""

_INTERLEAVED_SAMPLE = """[00:01.00]我[00:01.20]不[00:01.40]难[00:01.60]过
[00:02.00]你[00:02.30]好[00:02.60]吗
[00:03.00]再[00:03.20]见[00:03.40]啦
"""


class DetectWordLevelTextTest(unittest.TestCase):
    """``detect_word_level_text`` 正反例。"""

    def test_a2_enhanced_lrc_is_word_level(self) -> None:
        self.assertTrue(detect_word_level_text(_A2_SAMPLE))

    def test_plain_line_level_lrc_is_not_word_level(self) -> None:
        self.assertFalse(detect_word_level_text(_LINE_LEVEL_SAMPLE))

    def test_multi_timestamp_prefix_is_not_word_level(self) -> None:
        self.assertFalse(detect_word_level_text(_MULTI_PREFIX_SAMPLE))

    def test_plain_text_angle_brackets_is_not_word_level(self) -> None:
        self.assertFalse(detect_word_level_text(_PLAIN_TEXT_SAMPLE))

    def test_interleaved_short_segments_is_word_level(self) -> None:
        self.assertTrue(detect_word_level_text(_INTERLEAVED_SAMPLE))

    def test_single_a2_line_among_many_lines_is_not_word_level(self) -> None:
        text = "[00:00.00]<00:00.00>我<00:00.25>不<00:00.47>难\n" + "\n".join(
            f"[00:{index:02d}.00]这是一句完整的普通歌词" for index in range(1, 12)
        )
        self.assertFalse(detect_word_level_text(text))

    def test_metadata_only_is_not_word_level(self) -> None:
        self.assertFalse(
            detect_word_level_text("[ti:只有标题]\n[ar:只有艺人]\n[offset:0]\n")
        )

    def test_empty_is_not_word_level(self) -> None:
        self.assertFalse(detect_word_level_text(""))
        self.assertFalse(detect_word_level_text("   \n\n  "))


class DetectWordLevelSyltTest(unittest.TestCase):
    """``detect_word_level_sylt`` 判据。"""

    def test_short_entries_with_dense_timestamps(self) -> None:
        entries = [
            (0, "我"),
            (400, "不"),
            (800, "难"),
            (1200, "过"),
            (1600, "啊"),
            (2000, "呀"),
        ]
        self.assertTrue(detect_word_level_sylt(entries))

    def test_too_few_entries(self) -> None:
        self.assertFalse(detect_word_level_sylt([(0, "我"), (1, "不"), (2, "难")]))

    def test_long_line_entries(self) -> None:
        entries = [
            (index * 500, "这是一句完整的歌词内容")
            for index in range(8)
        ]
        self.assertFalse(detect_word_level_sylt(entries))

    def test_sparse_timestamps(self) -> None:
        entries = [
            (index * 2000, "我")
            for index in range(8)
        ]
        self.assertFalse(detect_word_level_sylt(entries))

    def test_mutagen_text_time_order(self) -> None:
        # mutagen 的 SYLT.text 是 (text, timestamp)
        entries = [
            ("我", 0),
            ("不", 300),
            ("难", 600),
            ("过", 900),
            ("啊", 1200),
            ("呀", 1500),
        ]
        self.assertTrue(detect_word_level_sylt(entries))

    def test_dict_entries(self) -> None:
        entries = [
            {"time": index * 300, "text": text}
            for index, text in enumerate(["我", "不", "难", "过", "啊", "呀"])
        ]
        self.assertTrue(detect_word_level_sylt(entries))


class FindSidecarTest(unittest.TestCase):
    """``find_line_level_sidecar`` 查找规则。"""

    def test_exact_stem_match_with_brackets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            audio = root / "01.李荣浩 - 我不难过 [24Bit].flac"
            audio.write_bytes(b"audio")
            sidecar = root / "01.李荣浩 - 我不难过 [24Bit].lrc"
            sidecar.write_text("[00:01.00]你好", encoding="utf-8")
            found, note = find_line_level_sidecar(audio)
            self.assertEqual(found, sidecar)
            self.assertIn("精确", note)

    def test_case_insensitive_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            audio = root / "song.flac"
            audio.write_bytes(b"audio")
            sidecar = root / "Song.LRC"
            sidecar.write_text("[00:01.00]你好", encoding="utf-8")
            found, note = find_line_level_sidecar(audio)
            self.assertEqual(found, sidecar)
            self.assertIn("大小写", note)

    def test_missing_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            audio = root / "song.flac"
            audio.write_bytes(b"audio")
            found, note = find_line_level_sidecar(audio)
            self.assertIsNone(found)
            self.assertIn("未找到", note)


class LyricsRecordMatchTest(unittest.TestCase):
    """``match_lyrics_record`` 同步歌词记录正反例。"""

    def setUp(self) -> None:
        self.record = build_lyrics_record(
            "我不难过",
            ["李荣浩"],
            "单曲",
            260,
            created_at=1000.0,
        )

    def test_exact_identity_matches(self) -> None:
        self.assertTrue(
            match_lyrics_record(self.record, "我不难过", ["李荣浩"], "单曲", 260)
        )

    def test_title_brackets_and_case_are_normalized(self) -> None:
        self.assertTrue(
            match_lyrics_record(
                self.record, "我不难过 (Remastered)", ["李荣浩"], "单曲", 260
            )
        )

    def test_artist_alias_any_hit_matches(self) -> None:
        record = build_lyrics_record(
            "我不难过", ["李荣浩", "Ronghao Li"], "单曲", 260
        )
        self.assertTrue(
            match_lyrics_record(record, "我不难过", ["Ronghao Li"], "单曲", 260)
        )

    def test_duration_within_three_seconds_matches(self) -> None:
        self.assertTrue(
            match_lyrics_record(self.record, "我不难过", ["李荣浩"], "单曲", 263)
        )
        self.assertTrue(
            match_lyrics_record(self.record, "我不难过", ["李荣浩"], "单曲", 257)
        )

    def test_duration_over_three_seconds_rejects(self) -> None:
        self.assertFalse(
            match_lyrics_record(self.record, "我不难过", ["李荣浩"], "单曲", 264)
        )

    def test_artist_mismatch_rejects(self) -> None:
        self.assertFalse(
            match_lyrics_record(self.record, "我不难过", ["陈奕迅"], "单曲", 260)
        )

    def test_album_mismatch_rejects(self) -> None:
        self.assertFalse(
            match_lyrics_record(self.record, "我不难过", ["李荣浩"], "模特", 260)
        )

    def test_missing_album_or_duration_does_not_reject(self) -> None:
        self.assertTrue(match_lyrics_record(self.record, "我不难过", ["李荣浩"], "", 260))
        self.assertTrue(
            match_lyrics_record(self.record, "我不难过", ["李荣浩"], "单曲", None)
        )

    def test_title_mismatch_rejects(self) -> None:
        self.assertFalse(
            match_lyrics_record(self.record, "模特", ["李荣浩"], "单曲", 260)
        )

    def test_none_record_rejects(self) -> None:
        self.assertFalse(match_lyrics_record(None, "我不难过", ["李荣浩"], "单曲", 260))


class AudioSignatureTest(unittest.TestCase):
    """``audio_signature`` 返回三项稳定签名。"""

    def test_signature_shape(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "a.flac"
            path.write_bytes(b"1234")
            signature = audio_signature(path)
            self.assertEqual(len(signature), 3)
            self.assertIsInstance(signature[0], int)
            self.assertEqual(signature[1], 4)
            self.assertIsInstance(signature[2], int)


if __name__ == "__main__":
    unittest.main()
