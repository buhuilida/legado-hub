"""Bounded whole-book TXT parsing. Comparison text never replaces display text."""
from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from dataclasses import dataclass
from collections import defaultdict

from app.services.aggregate_alignment import _normalize_chapter_title, chapter_title_similarity
from app.services.novel_file_cache import looks_like_garbled_text

MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_CHAPTERS = 20000
MAX_CHAPTER_CHARS = 150000
_HEADING = re.compile(r"^\s*(?:正文\s*)?(第\s*[零〇一二两三四五六七八九十百千万\d]+\s*[章节回](?:\s*.*)?|(?:序章|楔子|序言|后记|尾声|番外|完结感言)(?:\s*.*)?)\s*$")
_VOLUME = re.compile(r"^\s*第\s*[零〇一二两三四五六七八九十百千万\d]+\s*[卷部篇](?:\s*.*)?\s*$")
# Special-chapter markers that the `第 N 章` regex never matches. Without them a
# whole-book TXT silently swallows 「后日谈：情人节（一）」 into the previous chapter.
_HEADING_HINTS = ("后日谈", "番外", "尾声", "序章", "楔子", "序言", "后记", "完本", "感言", "预告", "请假", "公告")
# Anchoring against the official TOC: how far ahead to look and how similar a
# line must be before it is treated as that official chapter's heading.
_OFFICIAL_MATCH_MIN = 0.8
_OFFICIAL_MATCH_WINDOW = 12
# Announcement-style chapters are short and exact-matchable; accept them only when
# they sit within this distance of the current official TOC position.
_SHORT_TITLE_MAX = 20
_SHORT_TITLE_WINDOW = 30
_SENTENCE_ENDINGS = ("。", "！", "？", "…", "”", "」")
# 「第四节课是自习。」把「第 X 节」当成了量词，是正文；而「第10章 你是谁？」
# 是货真价实的标题。只有「节/回」后面紧跟量词时才判为正文（章不作量词）。
_LIANGCI_AFTER = re.compile(
    r"^\s*(?:正文\s*)?第\s*[零〇一二两三四五六七八九十百千万\d]+\s*[节回]\s*"
    r"(?:课|次|天|年|月|日|页|条|个|位|名|句|段|周|题|遍|招|拳|脚|步|章)"
)
# 番外标题常以「！」或引号收尾（「月票番外8 智斗！」），不能被句末标点规则误杀；
# 只有真正以番外/后日谈等标记开头的行才豁免。
_EXTRA_OPENING = re.compile(
    r"^\s*(?:(?:月票|白银盟?|盟主|打赏)?\s*番外"
    r"|(?:后日谈|尾声|序章|楔子|序言|后记|完本|感言|预告|请假|公告))"
)
# Release-note suffixes the official TOC keeps but most TXT dumps drop:
# 「（求月票）」「（感谢XX的盟主）」「（月底求票）」「（共一万字大章）」…
# Only volume markers are preserved — 「（上）」「（二）」「（3）」.
_ORDINAL_PAREN = re.compile(r"[（(]\s*(?:[上中下]|[一二三四五六七八九十]+|\d+)\s*[）)]")


# 盗版/整理版 TXT 常把番外写成「月票番外3 男人」「番外一 xxx」「番外（1）xxx」
# 「番外篇 xxx」，而起点目录里番外章只用纯标题（「男人」）。匹配前剥掉这层标记：
# 可选打赏前缀 + 番外/番外篇 + 可选序号（阿拉伯/中文/括号）+ 分隔符。
_EXTRA_PREFIX = re.compile(
    r"^\s*(?:月票|白银盟?|盟主|打赏)?\s*"
    r"番外(?:篇|章)?"
    r"\s*(?:[0-9]+|[零〇一二两三四五六七八九十百]+|[（(][0-9零〇一二两三四五六七八九十百]+[）)])?"
    r"\s*[:：、.．\-—_·]?\s*"
)


@lru_cache(maxsize=4096)
def _title_key(text: str) -> str:
    """Normalised title key with every non-ordinal parenthetical removed."""
    def replace(match: re.Match[str]) -> str:
        return match.group(0) if _ORDINAL_PAREN.fullmatch(match.group(0)) else ""

    stripped = re.sub(r"[（(][^）)]*[）)]", replace, str(text or ""))
    return _normalize_chapter_title(_EXTRA_PREFIX.sub("", stripped))

@dataclass(frozen=True)
class TxtChapter:
    title: str
    content: str
    volume: str
    ordinal: int


def decode_txt(raw: bytes, encoding: str = "") -> tuple[str, str]:
    if not raw or len(raw) > MAX_FILE_BYTES:
        raise ValueError("TXT 为空或超过 100 MiB")
    if encoding and encoding not in {"utf-8-sig", "utf-16", "gb18030"}:
        raise ValueError("不支持的文本编码")
    candidates = [encoding] if encoding else (["utf-16"] if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else ["utf-8-sig", "gb18030"])
    for codec in candidates:
        try:
            text = raw.decode(codec)
        except UnicodeError:
            continue
        if "\x00" not in text and "\ufffd" not in text and not looks_like_garbled_text(text):
            return text.replace("\r\n", "\n").replace("\r", "\n"), codec
    raise ValueError("无法可靠解码 TXT，请选择编码或重新保存为 UTF-8")


def parse_txt(raw: bytes, encoding: str = "", official_titles: list[str] | None = None) -> tuple[list[TxtChapter], str]:
    """Split a whole-book TXT into chapters.

    When ``official_titles`` is given, heading detection is anchored on the
    official TOC: a line counts as a heading when it fuzzy-matches the next
    official titles, or carries a known special-chapter marker (后日谈/番外/…).
    The heading text is then replaced by the official title, so downstream
    matching is exact even when the TXT dropped suffixes like（求月票）.
    Without ``official_titles`` the legacy pure-regex behaviour is kept.
    """
    text, codec = decode_txt(raw, encoding)
    if "LEGADOHUB_TRACE_BEGIN" in text or "LEGADOHUB_TRACE_END" in text:
        raise ValueError("TXT 包含内部元数据标记，请提供原始小说文本")
    lines = text.splitlines()
    bounds = _locate_headings(lines, official_titles)
    chapters: list[TxtChapter] = []
    volume = ""
    for i, (pos, title, vol) in enumerate(bounds):
        if vol:
            volume = vol
            continue
        end = len(lines)
        for next_pos, next_title, _ in bounds[i + 1:]:
            if next_title:
                end = next_pos
                break
        body = "\n".join(lines[pos + 1:end]).strip()
        if not title or not body:
            continue
        if len(body) > MAX_CHAPTER_CHARS:
            raise ValueError("单章超过 15 万字符，请检查章节分隔")
        chapters.append(TxtChapter(title, body, volume, len(chapters)))
        if len(chapters) > MAX_CHAPTERS:
            raise ValueError("章节超过 20000 章")
    if not chapters:
        raise ValueError("未识别到带正文的章节，请使用“第 N 章 标题”格式的整本 TXT")
    return chapters, codec


def _locate_headings(lines: list[str], official_titles: list[str] | None) -> list[tuple[int, str, str]]:
    """Return ``(line_index, title, volume)``; volume rows carry an empty title."""
    offic = [str(t).strip() for t in (official_titles or []) if str(t or "").strip()]
    use_official = bool(offic)
    # Announcement-only chapters (「求月票！！！」「新年快乐」) have no `第 N 章` and no
    # special marker, so they need an exact title match to be recognised at all.
    short_titles = {title: i for i, title in enumerate(offic) if len(title) <= _SHORT_TITLE_MAX}
    bounds: list[tuple[int, str, str]] = []
    pointer = 0
    used_official: set[int] = set()
    for index, raw_line in enumerate(lines):
        line = raw_line.strip().lstrip("\ufeff")
        if not line or len(line) > 120:
            continue
        if use_official and line in short_titles:
            hit = short_titles[line]
            # Guard against a stray 「新年快乐」 in body text: only accept it near
            # the current position in the official TOC.
            if abs(hit - pointer) <= _SHORT_TITLE_WINDOW:
                bounds.append((index, offic[hit], ""))
                pointer = max(pointer, hit + 1)
                continue
        if _VOLUME.fullmatch(line):
            bounds.append((index, "", line))
            continue
        is_standard = bool(_HEADING.fullmatch(line))
        # A hint word must own a short, heading-shaped line; prose that merely
        # mentions 「后日谈」 in passing ends with a sentence mark and is ignored.
        has_hint = (
            len(line) <= 40
            and any(hint in line for hint in _HEADING_HINTS)
            and (not line.endswith(_SENTENCE_ENDINGS) or bool(_EXTRA_OPENING.match(line)))
        )
        if not (is_standard or has_hint):
            continue
        if not use_official:
            bounds.append((index, line, ""))
            continue
        if _EXTRA_OPENING.match(line):
            # 番外常被整理到全书末尾，与官方位置完全脱节，不能按 pointer 窗口找。
            hit = _match_official_title_global(line, offic, used_official)
            if hit is not None:
                used_official.add(hit)
                bounds.append((index, offic[hit], ""))
                continue
        hit = _match_official_title(line, offic, pointer)
        if hit is not None:
            used_official.add(hit)
            bounds.append((index, offic[hit], ""))
            pointer = hit + 1
        elif use_official and line.endswith(_SENTENCE_ENDINGS):
            # 带量词的「第 X 节课/回眸…」是正文句子，当标题会把上一章腰斩。
            # 但「第10章 你是谁？」这类标准章节标题必须以标点收尾，不能误杀。
            if _LIANGCI_AFTER.match(line) or not is_standard:
                continue
            bounds.append((index, line, ""))
        else:
            # Keep the raw heading: it may be a reordered chapter, an official
            # chapter whose TXT title drifted past the fuzzy threshold, or a
            # notice the TOC never had. Downstream matching decides its fate;
            # swallowing it here would silently drop chapters on a reordered TXT.
            bounds.append((index, line, ""))
    return bounds


def _match_official_title_global(line: str, offic: list[str], used: set[int]) -> int | None:
    """番外标题的全量匹配：不受 pointer 窗口和顺序约束，只排除已用过的。"""
    key = _title_key(line)
    if not key:
        return None
    for candidate, title in enumerate(offic):
        if candidate not in used and _title_key(title) == key:
            return candidate
    best_index, best_similarity = None, 0.0
    for candidate, title in enumerate(offic):
        if candidate in used:
            continue
        similarity = chapter_title_similarity(key, _title_key(title))
        if similarity > best_similarity:
            best_similarity, best_index = similarity, candidate
    return best_index if best_similarity >= _OFFICIAL_MATCH_MIN else None


def _match_official_title(line: str, offic: list[str], pointer: int) -> int | None:
    key = _title_key(line)
    if not key:
        return None
    end = min(pointer + _OFFICIAL_MATCH_WINDOW, len(offic))
    for candidate in range(pointer, end):
        if _title_key(offic[candidate]) == key:
            return candidate
    best_index, best_similarity = None, 0.0
    for candidate in range(pointer, end):
        similarity = chapter_title_similarity(key, _title_key(offic[candidate]))
        if similarity > best_similarity:
            best_similarity, best_index = similarity, candidate
    return best_index if best_similarity >= _OFFICIAL_MATCH_MIN else None


def toc_revision(rows: list[dict]) -> str:
    import json
    return hashlib.sha256(json.dumps([(r["chapter_id"], r["source_chapter_id"], r["chapter_index"], r["title"]) for r in rows], ensure_ascii=False).encode()).hexdigest()


def match_toc(chapters: list[TxtChapter], official: list[dict]) -> dict[str, list[TxtChapter]]:
    """Index titles first; nearby fuzzy candidates are bounded and still need previews."""
    index: dict[str, list[TxtChapter]] = defaultdict(list)
    for chapter in chapters:
        index[_title_key(chapter.title)].append(chapter)
    matches: dict[str, list[TxtChapter]] = {}
    for position, row in enumerate(official):
        candidates = index.get(_title_key(row["title"]), [])
        if row.get("volume_name") and len(candidates) > 1:
            by_volume = [c for c in candidates if _title_key(c.volume) == _title_key(row["volume_name"])]
            candidates = by_volume or candidates
        if not candidates:
            candidates = [c for c in chapters[max(0, position-8):position+9]
                          if chapter_title_similarity(c.title, row["title"]) >= 0.8]
        if len(candidates) > 8:
            candidates = []  # ambiguous repeated titles, never select by ordinal alone
        matches[row["chapter_id"]] = candidates
    return matches
