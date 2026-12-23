from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

from .furigana import PURE_SIMPLIFIED_ZH, RE_KANA, RE_KANJI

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

NEGATION_PATTERNS = re.compile(
    r"(ませんでした|なかった|ません|じゃない|ではない|ない|ずに|不|没|没有|别|并非|非|未|无)"
)
NUMBER_PATTERNS = re.compile(r"(\d+|第[一二三四五六七八九十百零两]+)")
QUOTE_RE = re.compile(r"(「[^」]+」|『[^』]+』)")
JA_ISLAND_RE = re.compile(
    r"[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF\u3400-\u4DBF々ヶー]+"
)


@dataclass
class GuardResult:
    decision: str  # "noop" | "auto_apply" | "pending_confirm"
    reason: str = ""


def _extract_ja_islands(text: str) -> list[str]:
    """Extract spans that contain Japanese kana (including adjacent kanji) or quoted Japanese."""
    islands: list[str] = []
    for m in JA_ISLAND_RE.finditer(text):
        tok = m.group(0)
        if RE_KANA.search(tok):
            # Strip Simplified-Chinese-only prefix/suffix if glued without punctuation
            cleaned = "".join(ch for ch in tok if ch not in PURE_SIMPLIFIED_ZH)
            if cleaned:
                islands.append(cleaned)
    return islands


def evaluate_refinement_guard(
    orig: str,
    candidate: str,
    *,
    prev_text: str = "",
    next_text: str = "",
) -> GuardResult:
    """Four-layer Japanese classroom safety guard for AI real-time correction.

    Rules:
    1. Teacher deliberate-error cues in current or neighboring sentences -> pending_confirm.
    2. Any modification inside Japanese kana/kanji spans (including homophone kanji swaps like 合う/会う
       or kana/grammar changes like 伺います/参ります) -> pending_confirm.
    3. Any modification to negations or numbers -> pending_confirm.
    4. Edit distance > 30% on Chinese text -> pending_confirm.
    5. Small Chinese-only homophone/typo fix (<= 30% edit distance) -> auto_apply.
    """
    o = (orig or "").strip()
    c = (candidate or "").strip()
    if not o or not c or o == c:
        return GuardResult("noop", "")

    # 1. Deliberate error example protection (quotes + current/neighbor cues)
    combined_ctx = f"{prev_text}\n{o}\n{next_text}"
    if any(cue in combined_ctx for cue in ERROR_EXAMPLE_CUES):
        return GuardResult("pending_confirm", "检测到示错例句信号，已保留原句待确认")

    orig_quotes = QUOTE_RE.findall(o)
    cand_quotes = QUOTE_RE.findall(c)
    if orig_quotes and orig_quotes != cand_quotes:
        return GuardResult("pending_confirm", "涉及引号内例句改动，已保留原句待确认")

    # 2. Negation & number protection
    if NEGATION_PATTERNS.findall(o) != NEGATION_PATTERNS.findall(c):
        return GuardResult("pending_confirm", "涉及否定表达变化，请核对后采纳")
    if NUMBER_PATTERNS.findall(o) != NUMBER_PATTERNS.findall(c):
        return GuardResult("pending_confirm", "涉及数字/课号变化，请核对后采纳")

    # 3. Any Japanese span modification (kana sequence OR kanji inside kana-bearing spans)
    orig_kana = RE_KANA.findall(o)
    cand_kana = RE_KANA.findall(c)
    if orig_kana != cand_kana:
        return GuardResult("pending_confirm", "涉及日语假名或句式改动，请核对后采纳")

    orig_ja = _extract_ja_islands(o)
    cand_ja = _extract_ja_islands(c)
    if orig_ja != cand_ja:
        return GuardResult("pending_confirm", "涉及日语汉字替换（如同音汉字），请核对后采纳")

    # Also check if any changed chunk contains Japanese-distinctive kanji / non-SC chars inside a quote or kana sentence
    if orig_kana:
        # Even if kana didn't change, check whether any changed kanji sits next to kana or inside a pure Japanese sentence
        orig_non_sc = "".join(ch for ch in o if ch not in PURE_SIMPLIFIED_ZH and RE_KANJI.match(ch))
        cand_non_sc = "".join(ch for ch in c if ch not in PURE_SIMPLIFIED_ZH and RE_KANJI.match(ch))
        if orig_non_sc != cand_non_sc:
            # Verify whether the changed characters belong to a Chinese-only segment or Japanese segment
            # Split by punctuation and inspect changed clauses
            o_clauses = re.split(r"[。！？!?；;，,、\s]+", o)
            c_clauses = re.split(r"[。！？!?；;，,、\s]+", c)
            for oc, cc in zip(o_clauses, c_clauses):
                if oc != cc and (RE_KANA.search(oc) or RE_KANA.search(cc)):
                    return GuardResult("pending_confirm", "涉及日语片段汉字改动，请核对后采纳")

    # 4. Edit distance <= 30% on remaining Chinese-only corrections
    ratio = difflib.SequenceMatcher(None, o, c).ratio()
    edit_dist_ratio = 1.0 - ratio
    if edit_dist_ratio > 0.30 or len(c) > max(24, int(len(o) * 1.35)) or len(c) < max(2, int(len(o) * 0.65)):
        return GuardResult("pending_confirm", f"改动幅度较大（约 {int(edit_dist_ratio * 100)}%），请核对后采纳")

    return GuardResult("auto_apply", "中文同音错字微调")
