from __future__ import annotations

import asyncio
import base64
import io
import os
import re
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx
import numpy as np

from .audio_store import compute_rms
from .config import ASRSettings, KeychainStore
from .segmenter import AdaptiveSegmenter, SegmenterTuning

# HuggingFace mirror fallback for mainland China if user hasn't set HF_ENDPOINT
if not os.environ.get("HF_ENDPOINT"):
    os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"

SENTENCE_END_CHARS = ("。", "！", "？", "!", "?")
OPEN_QUOTES = ("「", "『", "“", "（", "(")
CLOSE_QUOTES = ("」", "』", "”", "）", ")")
FILLER_ONLY_RE = re.compile(r"^[\s嗯啊哦呃额哈嘛呢呀吧呐、，。,.!?！？…~～]+$")
# Clauses ending with these Chinese/Japanese continuation cues are mid-thought and should NOT trigger early 0.7s commit
INCOMPLETE_CLAUSE_END_RE = re.compile(
    r"(的时候呢|的时候|时候呢|的话呢|的话|当中|里面|里边|来说|就是|比如|例如|但是|可是|不过|而且|并且|因为|所以|如果|虽然|或者|以及|还有|叫做|是指|关于|对于|然后呢|那么呢|呢|啊|的|地|得|把|被|给|让|向|和|与|在|从|叫|像|设|で|て|が|を|に|は|と|も|から|けど|けれど|のに|ので)[。]?$"
)
JP_KANA_TOKEN_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fffー]{1,16}")
HAS_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")
BRACKETED_TERM_RE = re.compile(r"[「『（(]([^」』）)\n]{1,18})[」』）)]")


def extract_handout_terms(text: str, max_terms: int = 30) -> list[str]:
    """Extract high-value Japanese words, kana readings, and quoted terms from handout OCR text."""
    if not text:
        return []
    seen: set[str] = set()
    terms: list[str] = []

    def add(tok: str) -> None:
        t = re.sub(
            r"^[①②③④⑤⑥⑦⑧⑨⑩\d\.\s：:＝=・\-「」『』（）()“”\"'、，,]+|[：:＝=・\-\s。！？!?「」『』（）()“”\"'、，,]+$",
            "",
            tok,
        ).strip()
        if not t or len(t) < 2 or len(t) > 14 or t in seen:
            return
        seen.add(t)
        terms.append(t)

    # 1. Explicit key=reading pairs and bracketed vocabulary
    for line in text.splitlines():
        for seg in re.split(r"[：:＝=；;、,，/／\s「」『』（）()]+", line):
            seg = seg.strip()
            if HAS_KANA_RE.search(seg) and 2 <= len(seg) <= 14:
                add(seg)
        for m in BRACKETED_TERM_RE.findall(line):
            for sub in re.split(r"[＝=：:、,，\s「」『』（）()]+", m):
                sub = sub.strip()
                if 2 <= len(sub) <= 12:
                    add(sub)
        for m in JP_KANA_TOKEN_RE.findall(line):
            if HAS_KANA_RE.search(m) and 2 <= len(m) <= 14:
                add(m)
        if "課" in line or "会話" in line or "単語" in line or "文法" in line:
            for w in ("会話", "文法", "単語", "本文"):
                if w in line:
                    add(w)

    return terms[:max_terms]


def clean_gemini_transcript(raw: str) -> str:
    """Strip any accidental English preamble/meta commentary from multimodal model output."""
    if not raw:
        return ""
    lines = [ln.strip() for ln in raw.replace("\r\n", "\n").split("\n") if ln.strip()]
    kept: list[str] = []
    for ln in lines:
        low = ln.lower()
        if low.startswith(
            (
                "here is",
                "the video",
                "the audio",
                "transcription:",
                "transcript:",
                "note:",
                "```",
            )
        ):
            continue
        kept.append(ln)
    return " ".join(kept).strip()


PROMPT_LEAK_PUNCT_RE = re.compile(r"[\s,，、。\.!?！？;；:：'\"「」『』（）()]+")
DEFAULT_ZH_JA_SCRIPT_HINT = "中文和日语混讲的日语课。日语词汇请用平假名、片假名和日语汉字转写，不要用罗马音。"


def is_prompt_leak(text: str, context: str) -> bool:
    """Filter out Qwen3-ASR silence/tail hallucinations that echo the hotword context prompt."""
    t = (text or "").strip()
    if not t:
        return True
    if any(
        marker in t
        for marker in (
            "这是一节用中文讲解日语的课堂",
            "常见词：",
            "日语课热词：",
            "中文和日语混讲的日语课",
            "不要用罗马音",
            "平假名、片假名和日语汉字转写",
        )
    ):
        return True
    if not context:
        return False

    # 1. Punctuation-stripped substring check (catches exact/partial echo even with trailing '。' or Chinese commas)
    t_norm = PROMPT_LEAK_PUNCT_RE.sub("", t)
    ctx_norm = PROMPT_LEAK_PUNCT_RE.sub("", context)
    if len(t_norm) >= 6 and t_norm in ctx_norm:
        return True

    # 2. Comma/space-separated hotword list echo check (catches reordered or partial hotword dumps)
    ctx_tokens = {tok.strip() for tok in re.split(r"[,，、\s]+", context) if tok.strip()}
    if ctx_tokens:
        raw_tokens = [
            re.sub(r"[。\.!?！？;；:：]+$", "", tok.strip())
            for tok in re.split(r"[,，、\s]+", t)
            if tok.strip()
        ]
        raw_tokens = [tok for tok in raw_tokens if tok]
        if len(raw_tokens) >= 3:
            hit = sum(1 for tok in raw_tokens if tok in ctx_tokens)
            if hit >= 3 and (hit / len(raw_tokens)) >= 0.6:
                return True
    return False


def strip_repeated_tail(text: str) -> str:
    """Truncate hallucinated decoding repetition loops at the tail (e.g. 'ああああああ' or 'ですねですね...')."""
    s = (text or "").strip()
    n = len(s)
    if n < 8:
        return s
    for period in range(1, min(18, n // 4) + 1):
        need_reps = 10 if period == 1 else (6 if period <= 4 else 5)
        span = period * need_reps
        if n < span:
            continue
        tail = s[n - span :]
        unit = tail[:period]
        if unit * need_reps == tail:
            # Drop all repeated copies beyond the first occurrence
            return s[: n - period * (need_reps - 1)].strip()
    return s


def split_natural_sentences(
    text: str, start_sample: int, end_sample: int
) -> list[tuple[int, int, str]]:
    """Split a long transcript block into clean, natural sentences with proportional timestamps.

    - Respects Japanese/Chinese quotes so inner punctuation doesn't shatter a quoted example.
    - Merges tiny trailing fillers (e.g. '嗯。', '对吧？') onto the previous sentence.
    """
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return []

    raw_parts: list[str] = []
    buf: list[str] = []
    quote_depth = 0
    n = len(cleaned)
    for i, ch in enumerate(cleaned):
        buf.append(ch)
        if ch in OPEN_QUOTES:
            quote_depth += 1
        elif ch in CLOSE_QUOTES and quote_depth > 0:
            quote_depth -= 1

        if ch in SENTENCE_END_CHARS and quote_depth == 0:
            # Consume trailing closing quote or consecutive punctuation
            if i + 1 < n and cleaned[i + 1] in CLOSE_QUOTES + SENTENCE_END_CHARS:
                continue
            part = "".join(buf).strip()
            if part:
                raw_parts.append(part)
            buf = []

    rem = "".join(buf).strip()
    if rem:
        raw_parts.append(rem)

    # Merge tiny fragments / filler-only bits so lines stay readable and meaningful
    merged: list[str] = []
    for part in raw_parts:
        if not merged:
            merged.append(part)
            continue
        is_tiny = len(part) <= 6 or bool(FILLER_ONLY_RE.match(part))
        prev_too_short = len(merged[-1]) <= 6
        if is_tiny or prev_too_short:
            merged[-1] = (merged[-1] + part).strip()
        else:
            merged.append(part)

    # Compute proportional sample timestamps across sentences
    total_chars = sum(max(1, len(p)) for p in merged)
    span = max(1, end_sample - start_sample)
    results: list[tuple[int, int, str]] = []
    acc_chars = 0
    for idx, part in enumerate(merged):
        s0 = start_sample + int(span * (acc_chars / total_chars))
        acc_chars += max(1, len(part))
        s1 = end_sample if idx == len(merged) - 1 else start_sample + int(span * (acc_chars / total_chars))
        results.append((s0, max(s0 + 1, s1), part))
    return results


def has_speech_activity(audio_f32: np.ndarray, vad_thresh: float, sr: int = 16000) -> tuple[bool, bool]:
    """Frame-based lightweight energy VAD.

    Returns (has_speech_in_chunk, tail_is_quiet_for_700ms).
    Avoids treating a single desk bump or brief 0.3s breathing pause as a hard boundary.
    """
    if audio_f32.size == 0:
        return False, True
    frame_len = max(160, int(0.05 * sr))  # 50 ms frames
    n_frames = audio_f32.size // frame_len
    if n_frames == 0:
        rms = compute_rms(audio_f32)
        return rms >= vad_thresh, rms < vad_thresh

    trimmed = audio_f32[: n_frames * frame_len].reshape(n_frames, frame_len)
    frame_rms = np.sqrt(np.mean(np.square(trimmed, dtype=np.float64), axis=1))
    active_frames = int(np.sum(frame_rms >= vad_thresh))
    # Require at least 3 frames (150ms) of speech energy to avoid single click/knock hallucinations
    has_speech = active_frames >= min(3, n_frames)

    tail_frames = min(n_frames, 14)  # last 0.70s
    tail_active = int(np.sum(frame_rms[-tail_frames:] >= vad_thresh))
    tail_quiet = tail_active <= 1
    return has_speech, tail_quiet


@dataclass
class ASRStepOutput:
    committed_texts: list[tuple[int, int, str]]  # (start_sample, end_sample, text)
    draft_text: str
    draft_start_sample: int
    draft_end_sample: int
    engine_label: str
    elapsed_sec: float
    # Everything before this sample is committed, silent, held in held_tail, or listed in lost_ranges
    open_start_sample: int = 0
    # A recognized half sentence, waiting to be joined with the next window
    held_tail: Optional[tuple[int, int, str]] = None
    # Audio whose text could not be recovered; the caller must record it as a gap
    lost_ranges: list[tuple[int, int]] = field(default_factory=list)
    # Audio ranges judged silent by AdaptiveSegmenter (recorded into coverage table)
    silent_ranges: list[tuple[int, int]] = field(default_factory=list)


class ASRStepError(RuntimeError):
    """A failed step. Carries what is needed to lose nothing: finished text, and where unfinished audio starts."""

    def __init__(
        self,
        message: str,
        salvaged: list[tuple[int, int, str]],
        lost_ranges: list[tuple[int, int]],
        open_start_sample: int,
    ) -> None:
        super().__init__(message)
        self.salvaged = salvaged
        self.lost_ranges = lost_ranges
        self.open_start_sample = open_start_sample


def pcm_float32_to_wav_bytes(audio_f32: np.ndarray, sample_rate: int = 16000) -> bytes:
    clipped = np.clip(audio_f32, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


class LocalQwen3ASREngine:
    """Single-threaded MLX owner for Qwen3-ASR with adaptive 10ms VAD & clean-final decoding."""

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx-asr")
        self._session: Any = None
        self._loaded_model_id: str = ""
        self._sample_rate: int = 16000
        self._segmenter: Optional[AdaptiveSegmenter] = None
        self._audio_buf: np.ndarray = np.zeros(0, dtype=np.float32)
        self._buf_start_sample: int = 0
        self._buf_end_sample: int = 0
        self._last_preview_ts: float = 0.0
        self._last_preview_text: str = ""
        self._last_preview_open_start: int = -1
        self._session_hotwords: list[str] = []
        self._commits_since_cache_clear: int = 0
        # Carry incomplete tail fragment across forced 20s cuts to avoid splitting words like 正|因为
        self._pending_tail: Optional[tuple[int, int, str]] = None
        # Results of a window that had to be finished early because the model was switched
        self._carried_texts: list[tuple[int, int, str]] = []
        self._carried_losses: list[tuple[int, int]] = []
        self.state: str = "idle"  # idle | loading | ready | error
        self.last_error: str = ""

    @property
    def loaded_model_id(self) -> str:
        return self._loaded_model_id

    def set_session_hotwords(self, terms: list[str]) -> None:
        # Cap at 30 high-priority terms to prevent over-biasing / hallucinated hotword insertions
        self._session_hotwords = [t.strip() for t in terms if t and t.strip()][:30]
        # Note: apply cleanly at the next streaming window boundary to avoid invalidating current KV prefix cache

    def _build_context(self, cfg: ASRSettings) -> str:
        # Prioritize current lesson handout terms first, then user global hotwords
        merged: list[str] = []
        seen: set[str] = set()
        for t in self._session_hotwords:
            if t not in seen:
                seen.add(t)
                merged.append(t)
        for raw_t in re.split(r"[,，、\s]+", (cfg.hotwords or "").strip()):
            t = raw_t.strip()
            if t and t not in seen:
                seen.add(t)
                merged.append(t)
        hint = (cfg.language_hint or "auto").strip().lower()
        base = DEFAULT_ZH_JA_SCRIPT_HINT if hint in ("auto", "ja") else ""
        if merged:
            kw = ",".join(merged)[:200]
            return f"{base}关键词：{kw}" if base else kw
        return base

    def _emit_clean_sentences(
        self,
        raw_text: str,
        start_sample: int,
        end_sample: int,
        cfg: ASRSettings,
        *,
        is_forced_cut: bool = False,
        flush_all: bool = False,
    ) -> list[tuple[int, int, str]]:
        ctx = self._build_context(cfg)
        txt = (raw_text or "").strip()
        if is_prompt_leak(txt, ctx):
            txt = ""

        # Stitch any incomplete tail left over from a previous forced window boundary
        if self._pending_tail is not None:
            p0, p1, p_txt = self._pending_tail
            if txt and (start_sample - p1) <= int(4.0 * self._sample_rate):
                txt = (p_txt + txt).strip()
                start_sample = p0
                self._pending_tail = None
            else:
                # Gap too large or flushing silence -> release old tail first
                out_old = [(p0, p1, p_txt)] if not is_prompt_leak(p_txt, ctx) else []
                self._pending_tail = None
                if not txt:
                    return out_old
                return out_old + split_natural_sentences(txt, start_sample, end_sample)

        if not txt:
            return []

        parts = split_natural_sentences(txt, start_sample, end_sample)
        if not parts:
            return []

        # If this commit happened mid-speech due to max window limit and the last sentence has no ending punctuation,
        # hold that trailing incomplete clause briefly to stitch with the very next window!
        if is_forced_cut and not flush_all:
            last_s0, last_s1, last_txt = parts[-1]
            if last_txt and last_txt[-1] not in SENTENCE_END_CHARS + CLOSE_QUOTES and len(last_txt) < 120:
                self._pending_tail = (last_s0, last_s1, last_txt)
                parts = parts[:-1]

        return [p for p in parts if not is_prompt_leak(p[2], ctx)]

    def _resolve_language(self, cfg: ASRSettings) -> Optional[str]:
        hint = (cfg.language_hint or "auto").strip().lower()
        if hint == "ja":
            return "Japanese"
        if hint == "zh":
            return "Chinese"
        return None

    def _load_sync(self, model_id: str) -> dict[str, Any]:
        t0 = time.time()
        if self._session is not None and self._loaded_model_id == model_id:
            self.state = "ready"
            return {"ok": True, "model": model_id, "elapsed_sec": 0.0}

        self._finish_window_before_switch()
        self.state = "loading"
        self.last_error = ""
        prev_offline = os.environ.get("HF_HUB_OFFLINE")
        try:
            import mlx.core as mx
            from mlx_qwen3_asr import Session
            from .config import SettingsStore

            # Cap MLX Metal buffer cache at 1 GB so 4-hour sessions never bloat RAM
            if hasattr(mx, "set_cache_limit"):
                mx.set_cache_limit(1024 * 1024 * 1024)
            elif hasattr(mx, "metal") and hasattr(mx.metal, "set_cache_limit"):
                mx.metal.set_cache_limit(1024 * 1024 * 1024)

            # Keep model weights wired resident in Metal GPU memory through long quiet stretches
            try:
                dev_info = mx.device_info() if hasattr(mx, "device_info") else (
                    mx.metal.device_info() if hasattr(mx, "metal") and hasattr(mx.metal, "device_info") else {}
                )
                cap = int(dev_info.get("max_recommended_working_set_size") or 0)
                if cap > 0 and hasattr(mx, "set_wired_limit"):
                    want = min(int(cap * 0.6), 4_500_000_000)
                    if want > 512 * 1024 * 1024:
                        mx.set_wired_limit(want)
            except Exception:
                pass

            # Avoid network HEAD checks when model is already completely cached locally
            if SettingsStore._is_hf_model_complete(model_id):
                os.environ["HF_HUB_OFFLINE"] = "1"

            self._session = Session(model=model_id, dtype=mx.float16)
            self._loaded_model_id = model_id
            # Pre-compile Metal kernels with a 1.0s gentle sine wave so the teacher's first sentence is instant
            try:
                warm = (0.02 * np.sin(np.arange(self._sample_rate, dtype=np.float32) * 0.05)).astype(np.float32)
                self._session.transcribe((warm, self._sample_rate))
            except Exception:
                pass
            if hasattr(mx, "clear_cache"):
                mx.clear_cache()
            self.state = "ready"
            return {
                "ok": True,
                "model": model_id,
                "elapsed_sec": round(time.time() - t0, 2),
            }
        except Exception as e:
            self.state = "error"
            self.last_error = str(e)
            return {"ok": False, "model": model_id, "error": str(e)}
        finally:
            if prev_offline is None:
                os.environ.pop("HF_HUB_OFFLINE", None)
            else:
                os.environ["HF_HUB_OFFLINE"] = prev_offline

    def _window_is_open(self) -> bool:
        return self._segmenter is not None and self._segmenter.open_range is not None

    def _open_start(self, fallback: int) -> int:
        if self._segmenter is not None and self._segmenter.open_range is not None:
            return self._segmenter.open_range[0]
        return fallback

    def _finish_window_before_switch(self) -> None:
        """The new model cannot continue the old window, so finish it with the old model first."""
        if not self._window_is_open() and self._pending_tail is None:
            return
        end_s = self._buf_end_sample
        try:
            self._carried_texts.extend(self._flush_window(ASRSettings()))
        except ASRStepError as e:
            self._carried_texts.extend(e.salvaged)
            losses = list(e.lost_ranges)
            if end_s > e.open_start_sample:
                losses.append((e.open_start_sample, end_s))
            self._carried_losses.extend(losses)

    def _drain_carried(self, out: ASRStepOutput) -> ASRStepOutput:
        out.committed_texts = self._carried_texts + out.committed_texts
        out.lost_ranges = self._carried_losses + out.lost_ranges
        self._carried_texts, self._carried_losses = [], []
        return out

    def _fail(self, error: Exception, tail: Optional[tuple[int, int, str]], open_start: int) -> ASRStepError:
        self.reset_stream()
        texts, losses = self._carried_texts, self._carried_losses
        self._carried_texts, self._carried_losses = [], []
        return ASRStepError(
            str(error) or type(error).__name__, texts + ([tail] if tail else []), losses, open_start
        )

    async def warmup(self, model_id: str) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._load_sync, model_id)

    def _ensure_segmenter(self, start_sample: int, cfg: ASRSettings) -> AdaptiveSegmenter:
        # Derive conservative min_start_db from manual VAD threshold only if user raised it above default
        min_start_db = -58.0
        min_stay_db = -61.0
        vad_thresh = float(cfg.vad_rms_threshold or 0.008)
        if vad_thresh > 0.012:
            # User explicitly tightened VAD for a very noisy environment
            user_db = max(-58.0, min(-22.0, 20.0 * float(np.log10(vad_thresh))))
            min_start_db = user_db
            min_stay_db = user_db - 3.5

        if self._segmenter is None:
            max_ms = int(max(10.0, min(28.0, float(cfg.max_segment_sec or 20.0))) * 1000)
            tuning = SegmenterTuning(
                max_ms=max_ms,
                min_start_db=min_start_db,
                min_stay_db=min_stay_db,
            )
            self._segmenter = AdaptiveSegmenter(
                start_sample=start_sample,
                sample_rate=self._sample_rate,
                tuning=tuning,
            )
        else:
            self._segmenter.t.min_start_db = min_start_db
            self._segmenter.t.min_stay_db = min_stay_db
        return self._segmenter

    def _slice_audio_buf(self, start_sample: int, end_sample: int) -> np.ndarray:
        if self._audio_buf.size == 0 or end_sample <= start_sample:
            return np.zeros(0, dtype=np.float32)
        s0 = max(0, start_sample - self._buf_start_sample)
        s1 = min(self._audio_buf.size, end_sample - self._buf_start_sample)
        if s1 <= s0:
            return np.zeros(0, dtype=np.float32)
        return self._audio_buf[s0:s1]

    def _trim_audio_buf(self) -> None:
        if self._segmenter is None or self._audio_buf.size == 0:
            return
        keep_from = self._segmenter.tiled_sample
        if self._segmenter.open_range is not None:
            keep_from = min(keep_from, self._segmenter.open_range[0])
        # Keep 0.5s extra lookback margin for lead_ms padding
        keep_from = max(self._buf_start_sample, keep_from - self._sample_rate // 2)
        drop = keep_from - self._buf_start_sample
        if drop > self._sample_rate:
            self._audio_buf = self._audio_buf[drop:].copy()
            self._buf_start_sample = keep_from

    def _transcribe_clean(
        self, audio_f32: np.ndarray, cfg: ASRSettings, *, retry_on_echo: bool = True
    ) -> str:
        """Run a fresh clean Qwen3-ASR pass; auto-retry without context if prompt echoes, and snip repetition loops."""
        if self._session is None or audio_f32.size < int(0.12 * self._sample_rate):
            return ""
        # Official Qwen3-ASR 0.5s floor prevents edge instability on short Japanese interjections (e.g. えっ？)
        pcm = audio_f32
        min_len = self._sample_rate // 2
        if pcm.size < min_len:
            pcm = np.pad(pcm, (0, min_len - pcm.size), mode="constant")

        ctx = self._build_context(cfg)
        lang = self._resolve_language(cfg)
        res = self._session.transcribe((pcm, self._sample_rate), context=ctx, language=lang)
        text = strip_repeated_tail((getattr(res, "text", "") or "").strip())

        # If model recited our hotword instructions instead of speech, re-decode cleanly without context!
        if retry_on_echo and ctx and is_prompt_leak(text, ctx):
            res2 = self._session.transcribe((pcm, self._sample_rate), context="", language=lang)
            text = strip_repeated_tail((getattr(res2, "text", "") or "").strip())
            if is_prompt_leak(text, ctx):
                return ""
        elif is_prompt_leak(text, ctx):
            return ""
        return text

    def _step_sync(
        self,
        audio_f32: np.ndarray,
        start_sample: int,
        end_sample: int,
        cfg: ASRSettings,
    ) -> ASRStepOutput:
        model_id = cfg.local_model or "Qwen/Qwen3-ASR-1.7B"
        load_error = ""
        if self._session is None or self._loaded_model_id != model_id:
            res = self._load_sync(model_id)
            if not res.get("ok"):
                load_error = res.get("error") or "Local ASR model load failed"

        tail = self._pending_tail
        open_start = self._open_start(start_sample)
        try:
            if load_error:
                raise RuntimeError(load_error)
            out = self._decode_step(audio_f32, start_sample, end_sample, cfg, model_id)
        except Exception as e:
            raise self._fail(e, tail, open_start) from e
        out.open_start_sample = self._open_start(end_sample)
        out.held_tail = self._pending_tail
        return self._drain_carried(out)

    def _decode_step(
        self,
        audio_f32: np.ndarray,
        start_sample: int,
        end_sample: int,
        cfg: ASRSettings,
        model_id: str,
    ) -> ASRStepOutput:
        t0 = time.time()
        label = "本地 Qwen3 0.6B" if "0.6B" in model_id else "本地 Qwen3 1.7B"

        # Reset rolling audio buffer & segmenter if audio jumped across a gap or new session started
        if self._segmenter is None or start_sample != self._buf_end_sample:
            self._segmenter = None
            self._audio_buf = audio_f32.astype(np.float32, copy=True)
            self._buf_start_sample = start_sample
            self._buf_end_sample = end_sample
            self._last_preview_text = ""
            self._last_preview_open_start = -1
        else:
            if audio_f32.size > 0:
                self._audio_buf = np.concatenate((self._audio_buf, audio_f32.astype(np.float32, copy=False)))
            self._buf_end_sample = end_sample

        seg = self._ensure_segmenter(start_sample, cfg)
        pieces = seg.push(audio_f32)

        committed: list[tuple[int, int, str]] = []
        silent_ranges: list[tuple[int, int]] = []
        max_samples_cut = int((seg.t.max_ms / 1000.0 - 0.8) * self._sample_rate)

        for piece in pieces:
            if piece.kind == "silence":
                silent_ranges.append((piece.start_sample, piece.end_sample))
                # Release any held incomplete tail if a clear silence stretch followed
                if self._pending_tail is not None and (piece.end_sample - self._pending_tail[1]) > int(2.2 * self._sample_rate):
                    p0, p1, p_txt = self._pending_tail
                    self._pending_tail = None
                    committed.append((p0, p1, p_txt))
                continue

            # Finalized speech utterance -> run a clean, unpoisoned full-utterance decode!
            piece_pcm = self._slice_audio_buf(piece.start_sample, piece.end_sample)
            if piece_pcm.size == 0:
                continue
            final_text = self._transcribe_clean(piece_pcm, cfg, retry_on_echo=True)
            is_forced = (piece.end_sample - piece.start_sample) >= max_samples_cut
            if final_text:
                committed.extend(
                    self._emit_clean_sentences(
                        final_text,
                        piece.start_sample,
                        piece.end_sample,
                        cfg,
                        is_forced_cut=is_forced,
                    )
                )
            else:
                silent_ranges.append((piece.start_sample, piece.end_sample))

            # Clear preview cache once utterance finalized
            self._last_preview_text = ""
            self._last_preview_open_start = -1
            self._commits_since_cache_clear += 1
            if self._commits_since_cache_clear >= 10:
                self._commits_since_cache_clear = 0
                try:
                    import mlx.core as mx
                    if hasattr(mx, "clear_cache"):
                        mx.clear_cache()
                except Exception:
                    pass

        # Force-release any _pending_tail that has waited > 15s (e.g. teacher paused at whiteboard)
        if self._pending_tail is not None and (end_sample - self._pending_tail[1]) > int(15.0 * self._sample_rate):
            p0, p1, p_txt = self._pending_tail
            self._pending_tail = None
            committed.append((p0, p1, p_txt))

        # Live preview for currently open utterance (decoupled from final pass so errors never stick!)
        draft_text = ""
        draft_start = end_sample
        draft_end = end_sample
        open_r = seg.open_range
        if open_r is not None:
            o0, o1 = open_r
            draft_start, draft_end = o0, o1
            open_dur_sec = (o1 - o0) / float(self._sample_rate)
            now_ts = time.time()
            should_refresh = (
                open_dur_sec >= 0.65
                and (
                    self._last_preview_open_start != o0
                    or (now_ts - self._last_preview_ts) >= 1.0
                )
            )
            if should_refresh:
                open_pcm = self._slice_audio_buf(o0, o1)
                if open_pcm.size >= int(0.6 * self._sample_rate):
                    prev_txt = self._transcribe_clean(open_pcm, cfg, retry_on_echo=False)
                    self._last_preview_text = prev_txt
                    self._last_preview_ts = now_ts
                    self._last_preview_open_start = o0
            draft_text = self._last_preview_text if self._last_preview_open_start == o0 else ""

        self._trim_audio_buf()

        display_draft = draft_text
        display_start = draft_start
        if self._pending_tail is not None and display_draft:
            display_draft = self._pending_tail[2] + display_draft
            display_start = self._pending_tail[0]

        return ASRStepOutput(
            committed_texts=committed,
            draft_text=display_draft,
            draft_start_sample=display_start,
            draft_end_sample=draft_end,
            engine_label=label,
            elapsed_sec=time.time() - t0,
            silent_ranges=silent_ranges,
        )

    def _flush_window(self, cfg: ASRSettings) -> list[tuple[int, int, str]]:
        tail, open_start = self._pending_tail, self._open_start(self._buf_end_sample)
        committed: list[tuple[int, int, str]] = []
        try:
            if self._session is not None and self._segmenter is not None:
                pieces = self._segmenter.finish(end_sample=self._buf_end_sample)
                for piece in pieces:
                    if piece.kind != "speech":
                        continue
                    piece_pcm = self._slice_audio_buf(piece.start_sample, piece.end_sample)
                    if piece_pcm.size == 0:
                        continue
                    txt = self._transcribe_clean(piece_pcm, cfg, retry_on_echo=True)
                    if txt:
                        committed.extend(
                            self._emit_clean_sentences(
                                txt,
                                piece.start_sample,
                                piece.end_sample,
                                cfg,
                                flush_all=True,
                            )
                        )
            if self._pending_tail is not None:
                p0, p1, p_txt = self._pending_tail
                self._pending_tail = None
                if not any(c[0] == p0 and c[2] == p_txt for c in committed):
                    committed.insert(0, (p0, p1, p_txt))
        except Exception as e:
            raise self._fail(e, tail, open_start) from e
        self.reset_stream()
        return committed

    def _flush_sync(self, cfg: ASRSettings) -> ASRStepOutput:
        t0 = time.time()
        model_id = self._loaded_model_id or cfg.local_model
        end_s = self._buf_end_sample
        committed = self._flush_window(cfg)
        return self._drain_carried(
            ASRStepOutput(
                committed_texts=committed,
                draft_text="",
                draft_start_sample=end_s,
                draft_end_sample=end_s,
                engine_label="本地 Qwen3 0.6B" if "0.6B" in model_id else "本地 Qwen3 1.7B",
                elapsed_sec=time.time() - t0,
                open_start_sample=end_s,
            )
        )

    def _offline_sync(self, audio_f32: np.ndarray, cfg: ASRSettings) -> str:
        model_id = cfg.local_model or "Qwen/Qwen3-ASR-1.7B"
        if self._session is None or self._loaded_model_id != model_id:
            res = self._load_sync(model_id)
            if not res.get("ok"):
                raise RuntimeError(res.get("error") or "Local ASR model load failed")
        if audio_f32.size == 0:
            return ""
        seg = AdaptiveSegmenter(start_sample=0, sample_rate=self._sample_rate)
        pieces = seg.push(audio_f32) + seg.finish(end_sample=audio_f32.size)
        speech_pieces = [p for p in pieces if p.kind == "speech"]
        if not speech_pieces:
            return ""
        texts: list[str] = []
        for p in speech_pieces:
            sub = audio_f32[p.start_sample : p.end_sample]
            t = self._transcribe_clean(sub, cfg, retry_on_echo=True)
            if t:
                texts.append(t)
        return " ".join(texts).strip()

    async def step(
        self, audio_f32: np.ndarray, start_sample: int, end_sample: int, cfg: ASRSettings
    ) -> ASRStepOutput:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, self._step_sync, audio_f32, start_sample, end_sample, cfg
        )

    async def flush(self, cfg: ASRSettings) -> ASRStepOutput:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._flush_sync, cfg)

    async def transcribe_offline(self, audio_f32: np.ndarray, cfg: ASRSettings) -> str:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._offline_sync, audio_f32, cfg)

    def reset_stream(self) -> None:
        """Forget the open window. Callers must first commit its text or record its audio as a gap."""
        self._segmenter = None
        self._audio_buf = np.zeros(0, dtype=np.float32)
        self._buf_start_sample = 0
        self._buf_end_sample = 0
        self._last_preview_text = ""
        self._last_preview_open_start = -1
        self._pending_tail = None

    async def begin_session(self) -> None:
        """Start clean, after any work still queued for the previous class."""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._begin_session_sync)

    def _begin_session_sync(self) -> None:
        self.reset_stream()
        self._carried_texts, self._carried_losses = [], []


class CloudChunkedASREngine:
    """Cloud ASR adapters (DashScope / OpenAI / Gemini) with utterance buffering & VAD commit."""

    def __init__(self, keychain: KeychainStore) -> None:
        self.keychain = keychain
        self._buf: list[np.ndarray] = []
        self._buf_start_sample: int = 0
        self._buf_end_sample: int = 0
        self._silence_samples: int = 0
        self._sample_rate: int = 16000
        self._session_hotwords: list[str] = []
        self._session_handout_text: str = ""

    def set_session_handout(self, text: str, terms: list[str]) -> None:
        self._session_handout_text = (text or "").strip()[:1200]
        self._session_hotwords = [t.strip() for t in terms if t and t.strip()]

    def _merged_hotwords_str(self, cfg: ASRSettings) -> str:
        items = list(self._session_hotwords)
        for t in re.split(r"[,，、\s]+", (cfg.hotwords or "").strip()):
            if t and t not in items:
                items.append(t)
        return ",".join(items[:50])

    async def check_available(self, cfg: ASRSettings) -> tuple[bool, str]:
        p = cfg.provider
        if p == "dashscope_rt":
            if not self.keychain.get("dashscope"):
                return False, "未在 macOS 钥匙串中配置阿里云百炼 API Key"
            return True, "百炼实时转写"
        if p == "openai_rt":
            if not self.keychain.get("openai"):
                return False, "未在 macOS 钥匙串中配置 OpenAI API Key"
            return True, "GPT 实时转写"
        if p == "gemini_live":
            if not self.keychain.get("gemini"):
                return False, "未在 macOS 钥匙串中配置 Google Gemini API Key"
            return True, "Gemini 实时转写"
        return False, f"未知云端转写服务：{p}"

    async def step(
        self, audio_f32: np.ndarray, start_sample: int, end_sample: int, cfg: ASRSettings
    ) -> ASRStepOutput:
        t0 = time.time()
        rms = compute_rms(audio_f32)
        vad_thresh = max(0.0005, float(cfg.vad_rms_threshold or 0.008))
        is_speech = rms >= vad_thresh
        label_map = {
            "dashscope_rt": "百炼转写",
            "openai_rt": "GPT 转写",
            "gemini_live": "Gemini 转写",
        }
        label = label_map.get(cfg.provider, cfg.provider)

        if not self._buf and not is_speech:
            return ASRStepOutput([], "", end_sample, end_sample, label, time.time() - t0)

        if not self._buf:
            self._buf_start_sample = start_sample
        self._buf.append(audio_f32)
        self._buf_end_sample = end_sample

        if is_speech:
            self._silence_samples = 0
        else:
            self._silence_samples += audio_f32.size

        total_audio = np.concatenate(self._buf)
        dur = total_audio.size / float(self._sample_rate)
        sil = self._silence_samples / float(self._sample_rate)
        tail_n = min(audio_f32.size, int(0.45 * self._sample_rate))
        tail_quiet = (compute_rms(audio_f32[-tail_n:]) < vad_thresh) if tail_n > 0 else False

        text = await self._call_cloud(total_audio, cfg)
        committed: list[tuple[int, int, str]] = []
        draft_text = text

        ends_sent = bool(text) and text[-1] in ("。", "！", "？", ".", "!", "?")
        if (
            sil >= float(cfg.vad_silence_commit_sec or 1.2)
            or (ends_sent and tail_quiet and dur >= 3.5 and len(text) >= 10)
            or dur >= float(cfg.max_segment_sec or 24.0)
        ):
            if text.strip():
                committed.extend(
                    split_natural_sentences(text.strip(), self._buf_start_sample, self._buf_end_sample)
                )
            self._buf.clear()
            self._silence_samples = 0
            draft_text = ""

        return ASRStepOutput(
            committed_texts=committed,
            draft_text=draft_text,
            draft_start_sample=self._buf_start_sample,
            draft_end_sample=self._buf_end_sample,
            engine_label=label,
            elapsed_sec=time.time() - t0,
        )

    async def flush(self, cfg: ASRSettings) -> ASRStepOutput:
        t0 = time.time()
        if not self._buf:
            return ASRStepOutput([], "", self._buf_end_sample, self._buf_end_sample, cfg.provider, 0.0)
        total_audio = np.concatenate(self._buf)
        s0, s1 = self._buf_start_sample, self._buf_end_sample
        self._buf.clear()
        self._silence_samples = 0
        text = await self._call_cloud(total_audio, cfg)
        committed = [(s0, s1, text.strip())] if text.strip() else []
        return ASRStepOutput(committed, "", s1, s1, cfg.provider, time.time() - t0)

    async def _call_cloud(self, audio_f32: np.ndarray, cfg: ASRSettings) -> str:
        wav_bytes = pcm_float32_to_wav_bytes(audio_f32, self._sample_rate)
        if cfg.provider == "openai_rt":
            return await self._call_openai_asr(wav_bytes, cfg)
        if cfg.provider == "gemini_live":
            return await self._call_gemini_asr(wav_bytes, cfg)
        if cfg.provider == "dashscope_rt":
            return await self._call_dashscope_asr(wav_bytes, cfg)
        raise RuntimeError(f"Unsupported cloud ASR provider: {cfg.provider}")

    async def _call_openai_asr(self, wav_bytes: bytes, cfg: ASRSettings) -> str:
        key = self.keychain.get("openai")
        if not key:
            raise RuntimeError("缺少 OpenAI API Key")
        prompt = f"日语课中日混讲转写。常见日语词：{cfg.hotwords}"
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {key}"},
                data={"model": cfg.openai_asr_model or "gpt-4o-transcribe", "prompt": prompt},
                files={"file": ("chunk.wav", wav_bytes, "audio/wav")},
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"OpenAI ASR HTTP {resp.status_code}: {resp.text[:240]}")
            return (resp.json().get("text") or "").strip()

    async def refine_audio_with_gemini(
        self, audio_f32: np.ndarray, cfg: ASRSettings, rough_draft: str = ""
    ) -> str:
        """High-precision background refinement over a finalized utterance using Gemini + lesson handout."""
        wav_bytes = pcm_float32_to_wav_bytes(audio_f32, self._sample_rate)
        return await self._call_gemini_asr(wav_bytes, cfg, rough_draft=rough_draft)

    async def _call_gemini_asr(
        self, wav_bytes: bytes, cfg: ASRSettings, rough_draft: str = ""
    ) -> str:
        key = self.keychain.get("gemini")
        if not key:
            raise RuntimeError("缺少 Gemini API Key")
        model = cfg.gemini_asr_model or "gemini-3.5-flash"
        if model == "gemini-2.5-flash":
            model = "gemini-3.5-flash"
        b64 = base64.b64encode(wav_bytes).decode("ascii")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"

        hotwords_str = self._merged_hotwords_str(cfg)
        handout_block = (
            f"\n【本课讲义原文参考】\n{self._session_handout_text[:900]}\n"
            if self._session_handout_text
            else ""
        )
        draft_block = (
            f"\n【本地初稿参考（可能把日语短词误听为英文或中文谐音，请以真实录音为准纠正）】\n{rough_draft}\n"
            if rough_draft
            else ""
        )

        system_text = (
            "你是一个精准的【中日双语日语课】语音逐字转写引擎。\n"
            "严格遵守：\n"
            "1. 只输出纯净的课堂逐字稿正文，绝不输出任何开场白、说明、英文解释或 Markdown 标记。\n"
            "2. 老师用简体中文讲课，夹杂的日语单词、假名读音与例句必须写成规范日语汉字/平假名（如 出会い、であい、出る、会う、手帳、てちょう、追う、おう、追いかける）。\n"
            "3. 严禁把日语读音误转成英文单词（如 there、tekiu、borrow）或中文谐音（如 阿五、欧伊科斯）。\n"
            "4. 【极其重要】严格忠实于原声，完整保留老师的口误、故意举出的错误语法示例（例如『不能说×貸してもらいました』）和不完整句，绝不要擅自替老师修正语法错误或脑补未说过的内容。\n"
            "5. 若音频仅为静音或杂音，只输出空字符串。"
        )
        user_text = (
            f"请逐字转写这段日语课录音。本课重点词表：{hotwords_str}"
            f"{handout_block}{draft_block}"
        )

        payload = {
            "systemInstruction": {"parts": [{"text": system_text}]},
            "contents": [
                {
                    "parts": [
                        {"text": user_text},
                        {"inline_data": {"mime_type": "audio/wav", "data": b64}},
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0.0,
                "thinkingConfig": {"thinkingBudget": 0},
            },
        }
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code >= 400:
                raise RuntimeError(f"Gemini ASR HTTP {resp.status_code}: {resp.text[:240]}")
            cands = resp.json().get("candidates") or []
            if not cands:
                return ""
            parts = cands[0].get("content", {}).get("parts") or []
            raw = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
            return clean_gemini_transcript(raw)

    async def _call_dashscope_asr(self, wav_bytes: bytes, cfg: ASRSettings) -> str:
        key = self.keychain.get("dashscope")
        if not key:
            raise RuntimeError("缺少阿里云百炼 API Key")
        b64 = base64.b64encode(wav_bytes).decode("ascii")
        url = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
        model = cfg.cloud_model or "qwen3-asr-flash"
        if "realtime" in model:
            model = "qwen3-asr-flash"
        hotwords_str = self._merged_hotwords_str(cfg)
        messages: list[dict[str, Any]] = []
        if hotwords_str:
            messages.append(
                {
                    "role": "system",
                    "content": [{"type": "text", "text": f"日语课堂中日混讲。本课热词：{hotwords_str}"}],
                }
            )
        messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {"data": f"data:audio/wav;base64,{b64}"},
                    }
                ],
            }
        )
        payload = {"model": model, "messages": messages}
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=payload,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"百炼 ASR HTTP {resp.status_code}: {resp.text[:240]}")
            choices = resp.json().get("choices") or []
            if not choices:
                return ""
            return (choices[0].get("message", {}).get("content") or "").strip()
