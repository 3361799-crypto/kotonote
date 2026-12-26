from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from .furigana import RE_KANA, RE_KANJI
from .pinyin import toneless_pinyin

ERROR_EXAMPLE_CUES = (
    "错误的",
    "错误说法",
    "不能说",
    "不能这样说",
    "不能这么说",
    "不对",
    "错例",
    "病句",
    "误用",
    "说错了",
    "×",
    "✕",
    "✗",
    "間違い",
    "誤り",
    "ダメ",
    "だめ",
    "言えません",
    "不自然",
    "おかしい",
)

NEGATION_RE = re.compile(
    r"(ませんでした|なかった|ません|じゃない|ではない|ない|ずに|[不没無无非未否勿莫毋别別甭])"
)
ZH_NEGATION_RE = re.compile(r"[不没無无非未否勿莫毋别別甭]")
NUMBER_RE = re.compile(r"[0-9０-９零〇一二三四五六七八九十百千万萬亿億两兩半几幾]")
# Matches Japanese romaji-like Latin words even when directly adjacent to Chinese chars (e.g. '叫otos，otos的话')
ROMAJI_WORD_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]*[a-z][A-Za-z]*(?![A-Za-z])")
# The teacher is naming a word rather than using it, so the word may be Japanese even without kana
WORD_MENTION_RE = re.compile(r"(读作|读成|念作|念成|写作|写成|叫做|这个词|单词|汉字|日语|日文)")
QUOTED_RE = re.compile(
    "「[^」]*」?|『[^』]*』?|“[^”]*”?|‘[^’]*’?|\"[^\"]*\"?|《[^》]*》?|【[^】]*】?|（[^）]*）?|\\([^)]*\\)?"
)
PUNCT_RE = re.compile(r"[\s，。、！？；：…·~～,.!?;:—\-]")
CLAUSE_RE = re.compile(r"[^。！？!?；;，,、\s]+")
MAX_CHANGED_RATIO = 0.30


@dataclass
class GuardResult:
    decision: str  # "noop" | "auto_apply" | "pending_confirm"
    reason: str = ""
    text: str = ""  # for auto_apply: the original line with only the approved characters replaced


def _pending(reason: str) -> GuardResult:
    return GuardResult("pending_confirm", reason)


def _is_simplified_chinese(char: str) -> bool:
    """GB2312 holds simplified forms only: 帳, 動 and 詞 are not in it."""
    if not RE_KANJI.match(char):
        return False
    try:
        char.encode("gb2312")
        return True
    except UnicodeEncodeError:
        return False


def _positions(pattern: re.Pattern[str], text: str) -> set[int]:
    return {i for m in pattern.finditer(text) for i in range(*m.span())}


def _term_positions(text: str, terms: Sequence[str]) -> set[int]:
    return {
        i
        for term in terms
        if term
        for m in re.finditer(re.escape(term), text)
        for i in range(*m.span())
    }


def evaluate_refinement_guard(
    orig: str,
    candidate: str,
    *,
    prev_text: str = "",
    next_text: str = "",
    handout_terms: Sequence[str] = (),
) -> GuardResult:
    """Decide in code, not by prompt, whether an AI correction may touch the transcript unasked.

    Everything waits for the user unless it is provably a Chinese typo of the same sound: every changed
    character is simplified Chinese with the same toneless pinyin, outside quotes, handout terms,
    clauses with kana, numbers, negations, and lines near a deliberately wrong example.
    """
    o = (orig or "").strip()
    c = (candidate or "").strip()
    if not o or not c or o == c:
        return GuardResult("noop")

    # Compare the words only. A change that is nothing but punctuation is not worth a question.
    o_idx = [i for i, ch in enumerate(o) if not PUNCT_RE.match(ch)]
    c_idx = [i for i, ch in enumerate(c) if not PUNCT_RE.match(ch)]
    o_words = "".join(o[i] for i in o_idx)
    c_words = "".join(c[i] for i in c_idx)
    if o_words == c_words:
        return GuardResult("noop")

    if any(cue in f"{prev_text}\n{o}\n{next_text}" for cue in ERROR_EXAMPLE_CUES):
        return _pending("检测到示错例句信号，已保留原句待确认")

    # Safe fast-path: converting ASR-output Japanese Romaji (e.g. 'ano simi masen', 'sakihodo', 'otos')
    # into proper Japanese kana/kanji is always desired by students, provided no numbers/Chinese negations
    # or surrounding Chinese prose were altered.
    orig_romaji = ROMAJI_WORD_RE.findall(o)
    cand_romaji = ROMAJI_WORD_RE.findall(c)
    if (
        orig_romaji
        and len(cand_romaji) < len(orig_romaji)
        and RE_KANA.search(c)
        and not RE_KANA.search(o)
        and NUMBER_RE.findall(o) == NUMBER_RE.findall(c)
        and ZH_NEGATION_RE.findall(o) == ZH_NEGATION_RE.findall(c)
    ):
        # Verify non-Romaji Chinese characters in original remain preserved intact in candidate
        orig_zh = [ch for ch in o if _is_simplified_chinese(ch)]
        cand_zh_str = "".join(ch for ch in c if RE_KANJI.match(ch))
        if not orig_zh:
            # Pure Romaji utterance -> Japanese kana/kanji (e.g. "ano simi masen。" -> "あの、すみません。")
            return GuardResult("auto_apply", "罗马音转日语假名", c)
        # Check every original Simplified Chinese character appears in order in candidate (allowing at most 1 homophone fix)
        pos = 0
        matched = 0
        for ch in orig_zh:
            idx = cand_zh_str.find(ch, pos)
            if idx != -1:
                matched += 1
                pos = idx + 1
        if matched >= len(orig_zh) - 1 and (matched / len(orig_zh)) >= 0.85:
            return GuardResult("auto_apply", "罗马音转日语假名", c)

    if RE_KANA.findall(o) != RE_KANA.findall(c):
        return _pending("涉及日语假名或句式改动，请核对后采纳")
    if NEGATION_RE.findall(o) != NEGATION_RE.findall(c):
        return _pending("涉及否定表达变化，请核对后采纳")
    if NUMBER_RE.findall(o) != NUMBER_RE.findall(c):
        return _pending("涉及数字/课号变化，请核对后采纳")
    if len(o_words) != len(c_words):
        return _pending("字数有增减，请核对后采纳")

    changed = [(i, j) for i, j in zip(o_idx, c_idx) if o[i] != c[j]]
    if len(changed) > MAX_CHANGED_RATIO * len(o_words):
        return _pending(f"改动幅度较大（约 {round(100 * len(changed) / len(o_words))}%），请核对后采纳")

    o_changed = {i for i, _ in changed}
    c_changed = {j for _, j in changed}
    if o_changed & _positions(QUOTED_RE, o) or c_changed & _positions(QUOTED_RE, c):
        return _pending("涉及引号内例句改动，已保留原句待确认")
    if o_changed & _term_positions(o, handout_terms) or c_changed & _term_positions(c, handout_terms):
        return _pending("涉及本课讲义词汇，请核对后采纳")
    for m in CLAUSE_RE.finditer(o):
        if o_changed & set(range(*m.span())) and (RE_KANA.search(m.group()) or WORD_MENTION_RE.search(m.group())):
            return _pending("涉及日语片段汉字改动，请核对后采纳")
    for i, j in changed:
        if not (_is_simplified_chinese(o[i]) and _is_simplified_chinese(c[j])):
            return _pending("涉及日语或繁体汉字改动，请核对后采纳")
        reading = toneless_pinyin(o[i])
        if reading is None or reading != toneless_pinyin(c[j]):
            return _pending("读音不同，不是同音错字，请核对后采纳")

    fixed = list(o)
    for i, j in changed:
        fixed[i] = c[j]
    return GuardResult("auto_apply", "中文同音错字微调", "".join(fixed))
