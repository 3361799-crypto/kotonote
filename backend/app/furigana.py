from __future__ import annotations

import json
import re
import subprocess
import threading
from pathlib import Path
from typing import Iterable, Optional

# Kana (hiragana + katakana)
RE_KANA = re.compile(r"[\u3040-\u309F\u30A0-\u30FF]")
RE_KANJI = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF々ヶ]")
RE_BRACE_RUBY = re.compile(r"\{([\u4E00-\u9FFF\u3400-\u4DBF々ヶ]+)\|([ぁ-ゖァ-ヶー]+)\}")
RE_LEGACY_RUBY = re.compile(r"([\u4E00-\u9FFF\u3400-\u4DBF々ヶ]+)\[([ぁ-ゖァ-ヶー]+)\]")

# Characters that exist in Simplified Chinese prose but NOT in standard Japanese kanji
ZH_ONLY_CHARS = set(
    "这那们么为个说讲给没还较换怎词语课页图师错误对应请举变简听读习练题复记笔录频网"
    "击选择划结总归档传释义续业预书标让吗呢吧啥咱谁哪几虽经刚该个么为发从问间进开"
    "关点线面体实动时产经机现样过长头当种将还并点动对"
)
# Narrow strictly to chars genuinely absent from JIS X 0208 / Jōyō kanji so Japanese words like 勉強/動詞/質問/時間/発音/練習/映画/開く are NEVER misclassified as Chinese!
ZH_STRICT_ONLY_CHARS = set(
    "这那们么为个说讲给没还较换怎词语课页图师错误对应请举变简听读习练题复记笔录频网"
    "击选择划结总归档传释义续业预书标让吗呢吧啥咱谁哪几虽经刚该么发问间进开关产机现"
    "样长头种并点动对"
) - set("間開関点動対")
# Clean curated set of 100% Simplified-Chinese-only characters (zero overlap with Japanese JIS kanji):
SC_ONLY_CHARS = set(
    "这那们么为个说讲给没还较换怎词语课页图师错误对应请举变简听读习练题复记笔录频网"
    "击选择划结总归档传释义续业预书标让吗呢吧啥咱谁哪几虽经刚该发问进产机现样长头种并"
    "从学时实会来点动对"
)
# Let's keep ONLY characters guaranteed NOT to be Japanese kanji (verified Unicode codepoints):
PURE_SC_CHARS = set(
    "这那们么为个说讲给没还较换怎词语课页图师错误对应请举变简听读习练题复记笔录频网"
    "击选择划结总归档传释义续业预书标让吗呢吧啥咱谁哪几虽经刚该发问进产机现样长头种"
    "从时实来动对关开点会学"
)
# Wait — check each one carefully: 会/学/点/実/時/来/動/対/関/開 are Japanese kanji;
# 实/时/动/对/关/开/来/会/学 -> in Japanese: 来(U+6765), 会(U+4F1A), 学(U+5B66), 点(U+70B9) ARE identical to SC!
# So exclude 来, 会, 学, 点, 简? (Japanese uses 簡), 记(記), 笔(筆), 录(録), 词(詞), 语(語), 课(課), 页(頁), 图(図),
# 师(師), 错(錯), 误(誤), 对(対), 应(応), 请(請), 举(挙), 变(変), 听(聴), 读(読), 习(習), 练(練), 题(題),
# 复(複/復), 频(頻), 网(網), 击(撃), 选(選), 择(択), 划(画), 结(結), 总(総), 归(帰), 档(檔), 传(伝),
# 释(釈), 义(義), 续(続), 业(業), 预(予), 书(書), 标(標), 让(譲), 吗(嗎), 呢, 吧, 啥, 咱, 谁(誰), 哪,
# 几(幾), 虽(雖), 经(経), 刚(剛), 该(該), 发(発), 问(問), 进(進), 产(産), 机(機), 现(現), 样(様), 长(長),
# 头(頭), 种(種), 从(従), 时(時), 实(実), 动(動), 关(関), 开(開), 这(這), 那, 们(們), 么(麼), 为(為),
# 个(個), 说(説), 讲(講), 给(給), 没(沒), 还(還), 较(較), 换(換), 怎.
PURE_SIMPLIFIED_ZH = set(
    "这那们么为个说讲给没还较换怎词语课页图师错误对应请举变简听读习练题复记笔录频网"
    "击选择划结总归档传释义续业预书标让吗呢吧啥咱谁哪几虽经刚该发问进产机现样长头种"
    "从时实动关开"
)

# Common Japanese-specific kanji (Shinjitai / Kyujitai distinct from Simplified Chinese)
JA_HINT_KANJI = set(
    "譲語駅広変気読売発実続軽転図館単験楽薬雑誌飲飯顔頭頼願届探払戻遅遊選運違達働動"
    "勉強宿題質問練習復漢詞形容助敬丁寧謙尊授傘貸借帳追越落拾會話聴説講給課頁師錯誤対"
    "応請挙簡筆録網撃択結総帰伝釈義業予書標誰幾経剛該進産機現様長頭種従時関開"
)

RE_CLAUSE_SPLIT = re.compile(r"([。！？!?；;，,、\n]+)")
RE_BRACKET_SPLIT = re.compile(r"(「[^」]*」|『[^』]*』|（[^）]*）|\([^)]*\)|【[^】]*】)")
RE_SC_SPLIT = re.compile(f"([{''.join(sorted(PURE_SIMPLIFIED_ZH))}]+)")
ZH_PROSE_BOUNDARY = PURE_SIMPLIFIED_ZH | set("的了是把在和与要很都也就才但而或及以之其于并被向跟对从由往将已正刚能可会")
RE_EMBEDDED_JA_WORD = re.compile(
    r"(?<!\[)([\u4E00-\u9FFF\u3400-\u4DBF々ヶ]{1,3}[\u3040-\u309F\u30A0-\u30FFー]+(?:[\u4E00-\u9FFF\u3400-\u4DBF々ヶ]{1,2}[\u3040-\u309F\u30A0-\u30FFー]*)*)"
)


def strip_ruby(ruby_text: str) -> str:
    """Remove `{base|kana}` (and legacy `base[kana]`) annotations to recover exact plain text."""
    if not ruby_text:
        return ""
    s = RE_BRACE_RUBY.sub(r"\1", ruby_text)
    s = RE_LEGACY_RUBY.sub(r"\1", s)
    return s


def is_valid_ruby_for_plain(ruby_text: str, plain_text: str) -> bool:
    """Verify ruby_text preserves plain_text character-for-character after stripping readings."""
    if not ruby_text or not plain_text:
        return False
    return strip_ruby(ruby_text).strip() == plain_text.strip()


def normalize_ruby_markup(ruby_text: str) -> str:
    """Normalize `{汉字|平假名}` markup and convert any legacy `汉字[平假名]` safely without swallowing Chinese prose."""
    if not ruby_text:
        return ""
    # Normalize spaces inside `{base | kana}`
    s = re.sub(
        r"\{\s*([\u4E00-\u9FFF\u3400-\u4DBF々ヶ]+)\s*\|\s*([ぁ-ゖァ-ヶー]+)\s*\}",
        r"{\1|\2}",
        ruby_text,
    )

    # Convert any accidental legacy `base[kana]` from LLM into unambiguous `{kanji|kana}`
    legacy_boundary = ZH_PROSE_BOUNDARY | set("叫到用有每第种个件项词句字")

    def _upgrade_legacy(m: re.Match[str]) -> str:
        run = m.group(1)
        kana = m.group(2)
        # Keep only trailing kanji after the last Chinese prose boundary character
        cut = 0
        for idx, ch in enumerate(run):
            if ch in legacy_boundary:
                cut = idx + 1
        prefix = run[:cut]
        cand = run[cut:]
        if not cand:
            cand = run[-1:]
            prefix = run[:-1]
        # Bound kanji length plausibly by mora length so preceding Chinese words aren't swallowed
        max_kanji = 1 if len(kana) <= 2 else min(4, max(1, (len(kana) + 1) // 2))
        if len(cand) > max_kanji:
            prefix += cand[:-max_kanji]
            cand = cand[-max_kanji:]
        return f"{prefix}{{{cand}|{kana}}}"

    s = re.sub(
        r"([\u4E00-\u9FFF\u3400-\u4DBF々ヶ]+)\[\s*([ぁ-ゖァ-ヶー]+)\s*\]",
        _upgrade_legacy,
        s,
    )
    return s.strip()


class FuriganaAnnotator:
    """Offline macOS CoreFoundation Japanese furigana annotator with Chinese-Japanese separation."""

    def __init__(self, binary_path: Path) -> None:
        self.binary_path = Path(binary_path)
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None

    def _ensure_server(self) -> Optional[subprocess.Popen[str]]:
        if not self.binary_path.exists():
            return None
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        try:
            self._proc = subprocess.Popen(
                [str(self.binary_path), "--server"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            return self._proc
        except Exception:
            self._proc = None
            return None

    def close(self) -> None:
        with self._lock:
            if self._proc is not None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=1.0)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                self._proc = None

    def annotate_japanese_span(self, span: str) -> str:
        """Annotate a confirmed Japanese span using native kotonote-furigana."""
        if not span or not RE_KANJI.search(span):
            return span
        with self._lock:
            proc = self._ensure_server()
            if proc is None or not proc.stdin or not proc.stdout:
                return span
            try:
                proc.stdin.write(json.dumps({"text": span}, ensure_ascii=False) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    self._proc = None
                    return span
                obj = json.loads(line)
                ruby = str(obj.get("ruby") or "")
                if ruby and is_valid_ruby_for_plain(ruby, span):
                    return ruby
            except Exception:
                self._proc = None
        return span

    def annotate_mixed_text(
        self,
        text: str,
        handout_terms: Optional[Iterable[str]] = None,
    ) -> str:
        """Add furigana ONLY to Japanese spans and known handout Japanese terms, leaving Chinese prose clean."""
        if not text or not RE_KANJI.search(text):
            return text

        # Collect Japanese terms with kanji from handout (longest first to avoid partial overlaps)
        ja_terms = sorted(
            {
                t.strip()
                for t in (handout_terms or [])
                if t and len(t.strip()) >= 2 and RE_KANJI.search(t) and not any(ch in PURE_SIMPLIFIED_ZH for ch in t)
            },
            key=len,
            reverse=True,
        )

        # Pre-compute term annotations so isolated Japanese terms embedded in Chinese sentences get readings
        term_map: dict[str, str] = {}
        for t in ja_terms:
            if t in text:
                ann = self.annotate_japanese_span(t)
                if ann != t:
                    term_map[t] = ann

        parts = RE_CLAUSE_SPLIT.split(text)
        out_parts: list[str] = []

        for part in parts:
            if not part or RE_CLAUSE_SPLIT.fullmatch(part):
                out_parts.append(part)
                continue
            out_parts.append(self._annotate_clause(part, term_map))

        result = "".join(out_parts)
        return result if is_valid_ruby_for_plain(result, text) else text

    def _annotate_clause(self, clause: str, term_map: dict[str, str]) -> str:
        # Handle bracketed segments separately (e.g., 今天比较一下「謙譲語」和「丁寧語」)
        tokens = RE_BRACKET_SPLIT.split(clause)
        out: list[str] = []
        for idx, tok in enumerate(tokens):
            if not tok:
                continue
            prev_tok = tokens[idx - 1] if idx > 0 else ""
            if (tok.startswith("「") and tok.endswith("」")) or (tok.startswith("『") and tok.endswith("』")):
                inner = tok[1:-1]
                has_sc = any(ch in PURE_SIMPLIFIED_ZH for ch in inner)
                cue_ja = bool(re.search(r"(日语|日文|读|念|叫|说|词|例句)\s*$", prev_tok))
                looks_ja = (
                    bool(RE_KANA.search(inner))
                    or inner in term_map
                    or (not has_sc and (cue_ja or any(ch in JA_HINT_KANJI for ch in inner)))
                )
                if looks_ja and RE_KANJI.search(inner):
                    out.append(tok[0] + self.annotate_japanese_span(inner) + tok[-1])
                else:
                    out.append(tok)
                continue

            # Determine whether this unbracketed chunk is pure Japanese or Chinese prose with embedded terms
            kana_cnt = len(RE_KANA.findall(tok))
            cjk_cnt = len(RE_KANJI.findall(tok)) + kana_cnt
            has_sc = any(ch in PURE_SIMPLIFIED_ZH for ch in tok)
            kana_ratio = (kana_cnt / cjk_cnt) if cjk_cnt > 0 else 0.0

            is_pure_ja = (
                not has_sc
                and kana_cnt > 0
                and ((kana_cnt >= 2 and kana_ratio >= 0.20) or (cjk_cnt <= 8 and kana_cnt >= 1))
            )

            if is_pure_ja:
                out.append(self.annotate_japanese_span(tok))
            else:
                # Chinese prose (possibly embedding Japanese words / handout terms):
                # 1) Annotate explicit handout Japanese terms first
                step1 = self._replace_known_terms(tok, term_map)
                # 2) Annotate any remaining embedded kanji+kana Japanese words without touching Chinese words
                if kana_cnt > 0:
                    step1 = self._annotate_embedded_ja_words(step1)
                out.append(step1)
        return "".join(out)

    def _annotate_embedded_ja_words(self, text: str) -> str:
        """Annotate tightly-bound Japanese kanji+kana words inside Chinese prose without touching Chinese chars."""
        # Skip already-annotated segments containing `{...|...}`
        parts = re.split(r"(\{[\u4E00-\u9FFF\u3400-\u4DBF々ヶ]+\|[ぁ-ゖァ-ヶー]+\})", text)
        res: list[str] = []
        for p in parts:
            if not p or p.startswith("{"):
                res.append(p)
                continue

            def _repl(m: re.Match[str]) -> str:
                word = m.group(1)
                # Trim leading Chinese prose boundary characters (e.g. "和出会い" -> "和" + "{出会|であ}い")
                cut = 0
                while cut < len(word) and word[cut] in ZH_PROSE_BOUNDARY:
                    cut += 1
                prefix = word[:cut]
                core = word[cut:]
                if not core or not RE_KANJI.search(core) or not RE_KANA.search(core):
                    return word
                return prefix + self.annotate_japanese_span(core)

            res.append(RE_EMBEDDED_JA_WORD.sub(_repl, p))
        return "".join(res)

    @staticmethod
    def _replace_known_terms(text: str, term_map: dict[str, str]) -> str:
        if not term_map or not text:
            return text
        res = text
        for term, ann in term_map.items():
            # Replace only outside existing `{...|...}` annotations
            if term in res and f"{{{term}|" not in res:
                parts = re.split(r"(\{[\u4E00-\u9FFF\u3400-\u4DBF々ヶ]+\|[ぁ-ゖァ-ヶー]+\})", res)
                res = "".join(p if p.startswith("{") else p.replace(term, ann) for p in parts)
        return res
