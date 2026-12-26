from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional

import httpx

from .config import AppSettings, KeychainStore, LLMTargetSettings, default_base_url, default_model
from .furigana import normalize_ruby_markup
from .storage import format_ts

PROOFREAD_SYSTEM_PROMPT = """你是一位精通中日双语课堂的【实时字幕校对与日语振假名注音助手】。

你的任务是对一批按编号给出的课堂转写行，同时完成三件事：
1. **极度克制的错字微调 + 强制消除日语罗马音（`text`）**：
   - **必须将所有日语罗马音转为地道日语假名/汉字（极重要！）**：语音转写常把夹杂在中文里的日语短词输出为罗马音或拼写走样的拉丁字母（例如 `ano simi masen` → `あの、すみません`、`kore ochimashita yo` → `これ落ちましたよ`、`sakihodo` → `先ほど`、`saki` → `さっき`、`otos` → `落とす`、`tasukete kudasai` → `助けてください`、`domo arigatou gozaimashita` → `どうもありがとうございました`、`taskaru` → `助かる`、`he to` → `人（ひと）`、`Chinokono kada de ska` → `中国の方ですか`）。遇到这类日语罗马音或明显的中文谐音误听日语（如 `阿诺西茨雷`、`オチました`、`o七路`、`私密码CM`），**一律必须改写为标准的日语汉字+平假名/片假名，严禁保留日语罗马音**（仅保留真正英文专有名词/缩写如 `J.C.`、`PPT`、`N2`、`AI`）。
   - 同时修正明显的中文同音错字（如「自签语→自谦语」「绘画→会话」「终极→中级」「祝词→助词」「受受动词→授受动词」「助动词→自动词（结合日语自动词/他动词语境）」）或与本课讲义高度吻合的明显误听词。
   - **严禁篡改老师故意演示的错误语法例句**（如「×私は先生におっしゃいました」「这个说法不对」）、口语停顿、否定词、数字或正常句子；拿不准的非罗马音原话保持原样！
2. **精准日语常用汉字振假名注音（`ruby`）**：
   - `ruby` 去除 `{汉字|平假名}` 标记恢复纯汉字后，必须与 `text` **逐字完全一致**。
   - 必须严格使用**花括号+竖线**格式 `{汉字|平假名}`（明确标出起始与结束边界，防止与前面相邻的中文粘连！）：
     - 例 1：`{田中|たなか}さんが{傘|かさ}を{貸|か}してくれました。`
     - 例 2：`那和这个{追|お}う能够搭在一起，叫{追|お}い{越|こ}す。`
     - 例 3：`在日语当中我们会使用到{手帳|てちょう}这两个汉字，日语里叫「{謙譲語|けんじょうご}」。`
     - 例 4：`它是由动词{出|で}る和{会|あ}う复合在一起的。`
   - 送假名（おくりがな）必须放在花括号外面（写 `{貸|か}して`，不要写 `{貸し|かし}て`）。
   - **绝对不要给简体中文讲解部分加日语假名**（如「今天比较一下」「追赶就叫」「我们会使用到」保持纯中文无标注）。

3. **智能纠断句（可选字段 `merge_with_prev` / `split_texts`）**：
   - 如果当前行明显只是上一行被强行切开的**后半句**（例如上一行停在「...的时候呢。」「...的场景设。」「...相遇。」，本行紧接着「进行的一种寒暄...」「相逢，碰见是带有偶然性的。」），给本行加上 `"merge_with_prev": true`（不要删减或跳过任何 `id`，两行仍各自保留原 `id` 返回，程序会自动把它们合并）。
   - 如果单行里硬塞了 **2 句及以上完全独立的完整句子**（且全行 ≥ 26 字），可额外返回 `"split_texts": ["第一句。", "第二句。"]`（每段文字拼起来须与 `text` 一致，不要改变原意）。
   - 正常句子无需填这两个字段（默认 `merge_with_prev: false`、`split_texts: []`）。

【严格输出格式】
只输出一个合法 JSON 数组，不要任何 Markdown 代码块或额外解释。数组长度、顺序与每项 `id` 必须与输入完全一致：
[{"id": 12, "text": "修正后的纯文本", "ruby": "带日语{漢字|かんじ}注音的文本", "merge_with_prev": false, "split_texts": []}]
"""


class AgyPersistentSession:
    """Reusable bidirectional Antigravity CLI (`agy --input-format stream-json`) worker.

    Keeps a warm CLI session alive for up to `max_turns` turns to eliminate cold-start latency,
    and automatically recycles on model/effort change, errors, auth prompts, or turn cap.
    """

    def __init__(self, *, max_turns: int = 24) -> None:
        self.max_turns = max_turns
        self._lock = asyncio.Lock()
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._key: tuple[str, str, str] = ("", "", "")
        self._turns: int = 0
        self._last_cum_usage: dict[str, int] = {}

    @property
    def turns(self) -> int:
        return self._turns

    def is_warm_for(self, exe: str, chosen_model: str, cli_effort: str) -> bool:
        return (
            self._proc is not None
            and self._proc.returncode is None
            and self._key == (exe, chosen_model, cli_effort)
            and 0 < self._turns < self.max_turns
        )

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._turns = 0
        self._last_cum_usage = {}
        if proc and proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    async def _ensure_proc(self, exe: str, chosen_model: str, cli_effort: str, timeout_sec: float) -> asyncio.subprocess.Process:
        key = (exe, chosen_model, cli_effort)
        if (
            self._proc is not None
            and self._proc.returncode is None
            and self._key == key
            and self._turns < self.max_turns
        ):
            return self._proc

        await self.close()
        empty_cwd = "/tmp/kotonote_agy_cwd"
        os.makedirs(empty_cwd, exist_ok=True)
        cmd = [
            exe,
            "-p",
            "",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--sandbox",
            "--print-timeout",
            f"{max(30, int(timeout_sec))}s",
        ]
        if chosen_model:
            cmd.extend(["--model", chosen_model])
        if cli_effort:
            cmd.extend(["--effort", cli_effort])

        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=empty_cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._key = key
        self._turns = 0
        self._last_cum_usage = {}
        return self._proc

    async def stream_turn(
        self,
        *,
        exe: str,
        chosen_model: str,
        cli_effort: str,
        prompt: str,
        timeout_sec: float = 45.0,
        on_usage: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> AsyncIterator[str]:
        async with self._lock:
            t_start = time.time()
            proc = await self._ensure_proc(exe, chosen_model, cli_effort, timeout_sec)
            assert proc.stdin and proc.stdout and proc.stderr
            payload = {
                "event": "user",
                "message": {"content": [{"type": "text", "text": prompt}]},
            }
            try:
                proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                await proc.stdin.drain()
            except Exception as e:
                await self.close()
                raise RuntimeError(f"写入反重力常驻会话失败：{e}")

            self._turns += 1
            emitted_any = False
            step_usage_acc = {
                "input_tokens": 0,
                "output_tokens": 0,
                "thinking_tokens": 0,
                "cache_read_tokens": 0,
                "total_tokens": 0,
            }
            got_step_usage = False
            step_duration = 0.0
            deadline = asyncio.get_running_loop().time() + timeout_sec
            try:
                while True:
                    rem = max(0.5, deadline - asyncio.get_running_loop().time())
                    raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=rem)
                    if not raw_line:
                        # Process exited prematurely -> inspect stderr
                        err_txt = (await proc.stderr.read()).decode("utf-8", errors="ignore").strip()
                        await self.close()
                        if "Authentication required" in err_txt or "Please sign in" in err_txt:
                            raise RuntimeError("Antigravity CLI（agy）登录已过期，请在终端运行 `agy login` 重新登录后重试。")
                        raise RuntimeError(err_txt or "Antigravity CLI 常驻会话意外断开")

                    line = raw_line.decode("utf-8", errors="ignore").strip()
                    if not line:
                        continue
                    if "Authentication required" in line or "Please sign in" in line:
                        await self.close()
                        raise RuntimeError("Antigravity CLI（agy）登录已过期，请在终端运行 `agy login` 重新登录后重试。")
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue

                    ev_name = ev.get("event", "")
                    if ev_name == "step_update":
                        su = ev.get("step_update") or {}
                        if su.get("step_type") == "agent_response":
                            delta = su.get("text_delta") or ""
                            if delta:
                                emitted_any = True
                                yield delta
                        if str(su.get("state", "")).upper() == "DONE" and isinstance(su.get("usage"), dict):
                            u = su["usage"]
                            got_step_usage = True
                            for k in step_usage_acc:
                                step_usage_acc[k] += int(u.get(k) or 0)
                            step_duration += float(su.get("duration_seconds") or 0.0)
                    elif ev_name == "result":
                        res = ev.get("result") or {}
                        status = str(res.get("status", "")).upper()
                        if status and status != "SUCCESS":
                            err_msg = res.get("error") or res.get("message") or str(res)
                            await self.close()
                            raise RuntimeError(f"Antigravity CLI 返回异常（{status}）：{err_msg}")
                        full_resp = res.get("response") or ""
                        if full_resp and not emitted_any:
                            emitted_any = True
                            yield full_resp
                        # Extract exact per-turn usage (step_update DONE is per-turn; result.usage is cumulative)
                        cum = res.get("usage") if isinstance(res.get("usage"), dict) else {}
                        if got_step_usage:
                            turn_usage = dict(step_usage_acc)
                        elif cum:
                            turn_usage = {
                                k: max(0, int(cum.get(k) or 0) - int(self._last_cum_usage.get(k) or 0))
                                for k in step_usage_acc
                            }
                        else:
                            turn_usage = dict(step_usage_acc)
                        if cum:
                            self._last_cum_usage = {k: int(cum.get(k) or 0) for k in step_usage_acc}
                        if on_usage is not None:
                            try:
                                on_usage({
                                    **turn_usage,
                                    "provider": "agy",
                                    "model": chosen_model,
                                    "duration_sec": round(step_duration or (time.time() - t_start), 2),
                                })
                            except Exception:
                                pass
                        break
                    elif ev_name == "error":
                        err_msg = ev.get("message") or ev.get("error") or str(ev)
                        await self.close()
                        raise RuntimeError(f"Antigravity CLI 错误：{err_msg}")
            except asyncio.TimeoutError:
                await self.close()
                raise RuntimeError(f"Antigravity CLI 响应超时（>{int(timeout_sec)}s）")

            if self._turns >= self.max_turns:
                await self.close()

LOOKUP_SYSTEM_PROMPT = """你是一位资深日语老师，正在为一位中文母语学生在日语课上提供即时、高精度的划词答疑。

【核心纠偏原则（极其重要）】
用户输入来自「中日混讲实时语音转写」，可能存在少量同音错字、助词漏听，或者把夹杂在中文里的日语短词识别成了中文谐音。
你在回答前，请先结合【原句】与【前后课堂上下文】以及日语语法逻辑，**自动判断并简要修正可能的转写错字（若原句准确则无需多提）**，再基于老师的真实原话进行讲解。

【输出风格】
- 使用简体中文，排版紧凑清晰，方便上课时扫一眼就看懂，不要寒暄废话。
- 所有日语汉字务必标注平假名读音，例如：`貸（か）してくれました`。
- 严格围绕用户选中的动作（查词标假名 / 语法拆解 / 结合上下文解释 / 整句精讲 / 自由追问）作答，重点突出。
"""

SUMMARY_CHUNK_SYSTEM_PROMPT = """你是一位专业日语教研老师。请对这一时间段的【日语课逐字稿】与对应的【学生划词疑难记录】进行精准提炼，供后续全局合并。

要求：
1. 文本来自中日混讲语音转写，请结合上下文和日语语法智能纠偏明显的同音错字，绝不凭空编造老师没讲过的知识点。
2. 保留每条关键生词与语法点**首次出现的时间戳**（例如 `[01:12:10]`），方便回听原声。
3. 所有日语汉字标注平假名读音。
4. 重点突出学生在该时段划词问过的疑难项。
5. 如果老师提到作业、背诵、小测或下节安排，必须原样摘录并附时间戳；没有提到则明确写「本段未提及作业」。

请按以下结构简明输出（Markdown）：
### 时间段脉络
### 本段生词（汉字 | 假名 | 词性 | 释义 | 原句 | 时间戳）
### 本段核心语法与辨析（接续、用法、例句、易错点、时间戳）
### 本段学生划词疑难
### 作业与预告线索
"""

SUMMARY_REDUCE_SYSTEM_PROMPT = """你是一位专业日语教研老师。请将以下按时间分段提炼的课堂摘要以及全部【学生划词疑难本】进行全局合并、去重和结构化整理，生成一份最终版高质量 Markdown 日语课堂笔记。

严格要求：
1. 必须完整包含以下 5 个一级板块，顺序不变：
   - `## 1. 课程脉络`（主题、讲解顺序与知识点之间的逻辑关系）
   - `## 2. 今日生词`（Markdown 表格：`| 日语单词 | 平假名读音 | 词性 | 中文释义 | 课堂原句 | 时间戳 |`）
   - `## 3. 核心语法`（逐条整理：接续方式、用法辨析、课堂例句[带假名与翻译]、老师强调的易错提醒、首次出现时间戳）
   - `## 4. 疑难回顾`（汇总课上划词提问的问题、核心解释、记忆技巧与对应时间戳）
   - `## 5. 作业与预告`（**只记老师明确说过的内容**，绝不猜测编造；如全课未提及，明确写「未提及」）
2. 相同生词或语法跨时段出现时合并去重，但保留最有代表性的课堂例句与最早时间戳（格式 `[HH:MM:SS]`）。
3. 若输入中列出了「无法补齐的转写缺口时段」，在文档顶部用醒目提示块标出。
4. 全文使用简体中文，所有日语例句和单词里的汉字给出清晰平假名读音。
"""


def build_lookup_user_prompt(
    *,
    action: str,
    selected_text: str,
    sentence_text: str,
    timestamp_sec: float,
    question: str,
    context_before: list[dict[str, Any]],
    context_after: list[dict[str, Any]],
    handout_text: str = "",
) -> str:
    action_labels = {
        "vocab": "查词 & 标假名：给出读音（平假名+常见音调）、原形、词性、当前语境下的准确释义，以及 1 个简短实用例句。",
        "grammar": "语法拆解：逐层拆解动词/形容词变形、助词作用和核心句型接续，指出易混淆点。",
        "context": "结合上下文解释：结合老师前后文补全日语省略的主语和语境，说明老师在这里想强调什么。",
        "sentence": "整句精讲：给出整句假名标注、自然中文翻译、核心词与语法拆解。",
        "ask": f"自由追问：请直接回答学生的问题「{question}」。",
    }
    task_desc = action_labels.get(action, action_labels["context"])

    def fmt_lines(items: list[dict[str, Any]]) -> str:
        if not items:
            return "（暂无）"
        out = []
        for s in items:
            t = (s.get("edited_text") or s.get("text") or "").strip()
            if t:
                out.append(f"[{format_ts(s.get('start_sec', 0))}] {t}")
        return "\n".join(out) if out else "（暂无）"

    handout_part = f"\n【本课讲义参考】\n{handout_text[:1000]}\n" if handout_text.strip() else ""
    return (
        f"【请求类型】{task_desc}\n"
        f"【选中片段】{selected_text}\n"
        f"【所在原句】[{format_ts(timestamp_sec)}] {sentence_text}"
        f"{handout_part}\n\n"
        f"【前文课堂语境（共 {len(context_before)} 句，注意串联前文铺垫的对比语法或例句）】\n{fmt_lines(context_before)}\n\n"
        f"【后文课堂语境（共 {len(context_after)} 句）】\n{fmt_lines(context_after)}\n"
        + (f"\n【学生追问】{question}\n" if question and action != "ask" else "")
    )


def build_followup_user_prompt(
    *,
    selected_text: str,
    sentence_text: str,
    timestamp_sec: float,
    previous_answer: str,
    followup_question: str,
    context_before: list[dict[str, Any]],
    context_after: list[dict[str, Any]],
) -> str:
    def fmt_lines(items: list[dict[str, Any]]) -> str:
        if not items:
            return "（暂无）"
        out = []
        for s in items:
            t = (s.get("edited_text") or s.get("text") or "").strip()
            if t:
                out.append(f"[{format_ts(s.get('start_sec', 0))}] {t}")
        return "\n".join(out) if out else "（暂无）"

    return (
        f"【原始划词/主题】{selected_text}\n"
        f"【所在原句】[{format_ts(timestamp_sec)}] {sentence_text}\n\n"
        f"【相关课堂上下文（前 {len(context_before)} 句 + 后 {len(context_after)} 句）】\n"
        f"{fmt_lines(context_before)}\n---\n{fmt_lines(context_after)}\n\n"
        f"【你刚才已经给出的讲解】\n{previous_answer[:3500]}\n\n"
        f"【学生的新追问】\n{followup_question}\n\n"
        "请直接针对这个新追问作答，不要重复已经讲过的内容，继续保持简洁、带平假名注音的日语教学风格。"
    )


class LLMEngine:
    def __init__(self, keychain: KeychainStore) -> None:
        self.keychain = keychain
        self._lookup_agy = AgyPersistentSession(max_turns=16)
        # Keep proofread session alive for 20 incremental turns to maximize Prompt Cache (>85% cache hits!)
        self._proofread_agy = AgyPersistentSession(max_turns=20)
        self._proofread_session_sig: tuple[str, str, str, str] = ("", "", "", "")
        # Dedicated pool for manual deep re-proofread so flagship model never interrupts fast live proofread
        self._reproofread_agy = AgyPersistentSession(max_turns=12)
        self._quota_cache: Optional[dict[str, Any]] = None
        self._quota_cache_ts: float = 0.0

    async def fetch_agy_quota(self, agy_path: str, *, force_refresh: bool = False) -> dict[str, Any]:
        """Read real Antigravity account quota buckets via `agy usage --json` (30s cache)."""
        now = time.time()
        if not force_refresh and self._quota_cache is not None and (now - self._quota_cache_ts) < 30.0:
            return self._quota_cache
        exe = agy_path if os.path.exists(agy_path) else (shutil.which("agy") or agy_path)
        if not os.path.exists(exe):
            return {"ok": False, "error": f"未找到 Antigravity CLI（agy）：{exe}", "groups": [], "fetched_at": now}
        try:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "usage",
                "--json",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=25.0)
            out_txt = stdout_b.decode("utf-8", errors="ignore").strip()
            err_txt = stderr_b.decode("utf-8", errors="ignore").strip()
            if proc.returncode != 0 or not out_txt:
                return {
                    "ok": False,
                    "error": err_txt or out_txt or f"agy usage 返回码 {proc.returncode}",
                    "groups": [],
                    "fetched_at": time.time(),
                }
            # Extract JSON object cleanly in case of any leading spinner bytes
            lb = out_txt.find("{")
            payload = json.loads(out_txt[lb:] if lb >= 0 else out_txt)
            cmd_data = (payload.get("command") or {}).get("data") or {}
            groups = []
            for g in cmd_data.get("groups") or []:
                buckets = []
                for b in g.get("buckets") or []:
                    frac = float(b.get("remaining_fraction") or 0.0)
                    buckets.append({
                        "id": str(b.get("id") or ""),
                        "name": str(b.get("name") or ""),
                        "window": str(b.get("window") or ""),
                        "remaining_fraction": frac,
                        "remaining_pct": round(frac * 100.0, 1),
                        "reset_time": str(b.get("reset_time") or ""),
                        "description": str(b.get("description") or ""),
                    })
                groups.append({
                    "name": str(g.get("name") or ""),
                    "description": str(g.get("description") or ""),
                    "buckets": buckets,
                })
            res = {
                "ok": True,
                "description": str(cmd_data.get("description") or ""),
                "groups": groups,
                "fetched_at": time.time(),
            }
            self._quota_cache = res
            self._quota_cache_ts = time.time()
            return res
        except Exception as e:
            return {"ok": False, "error": str(e), "groups": [], "fetched_at": time.time()}

    async def warmup_proofread(self, settings: AppSettings) -> None:
        """Pre-spawn the persistent agy proofread process so the first live batch has zero cold-start delay."""
        if not settings.asr.enable_realtime_proofread:
            return
        exe = settings.agy_path if os.path.exists(settings.agy_path) else (shutil.which("agy") or "")
        if not exe or not os.path.exists(exe):
            return
        chosen_model, cli_effort = self._resolve_agy_model_and_effort(
            settings.asr.proofread_model or "gemini-4-hydrogen",
            settings.asr.proofread_effort or "low",
        )
        try:
            async with self._proofread_agy._lock:
                await self._proofread_agy._ensure_proc(exe, chosen_model, cli_effort, 40.0)
        except Exception:
            pass

    async def close(self) -> None:
        await self._lookup_agy.close()
        await self._proofread_agy.close()
        self._proofread_session_sig = ("", "", "", "")
        await self._reproofread_agy.close()

    def resolve_target(self, settings: AppSettings, purpose: str) -> LLMTargetSettings:
        if purpose == "summary" and not settings.summary_follow_lookup:
            return settings.summary_llm
        return settings.lookup_llm

    async def test_connection(
        self,
        target: LLMTargetSettings,
        codex_path: str = "",
        agy_path: str = "",
    ) -> dict[str, Any]:
        chunks: list[str] = []
        try:
            async for delta in self.stream_chat(
                target=target,
                system_prompt="你是一个测试助手。请只回复两个字：正常",
                user_prompt="请回复：正常",
                codex_path=codex_path,
                agy_path=agy_path,
                timeout_sec=35.0,
            ):
                chunks.append(delta)
                if len("".join(chunks)) >= 12:
                    break
            text = "".join(chunks).strip()
            return {"ok": True, "reply": text or "已连通"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    async def stream_with_fallback(
        self,
        *,
        settings: AppSettings,
        purpose: str,
        system_prompt: str,
        user_prompt: str,
        timeout_sec: float = 90.0,
        on_usage: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> AsyncIterator[tuple[str, str, str]]:
        """Yields (delta_text, active_provider, active_model). Falls back if configured."""
        primary = self.resolve_target(settings, purpose)
        emitted = False
        try:
            async for delta in self.stream_chat(
                target=primary,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                codex_path=settings.codex_path,
                agy_path=settings.agy_path,
                timeout_sec=timeout_sec,
                on_usage=on_usage,
            ):
                emitted = True
                yield delta, primary.provider, primary.model or default_model(primary.provider)
            return
        except Exception as primary_err:
            if emitted or not settings.enable_fallback_llm:
                raise primary_err
            fb = settings.fallback_llm
            yield f"\n> 主模型（{primary.provider}）连接失败：{primary_err}，已自动切换至保底模型（{fb.provider}）…\n\n", fb.provider, fb.model
            async for delta in self.stream_chat(
                target=fb,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                codex_path=settings.codex_path,
                agy_path=settings.agy_path,
                timeout_sec=timeout_sec,
                on_usage=on_usage,
            ):
                yield delta, fb.provider, fb.model or default_model(fb.provider)

    async def stream_chat(
        self,
        *,
        target: LLMTargetSettings,
        system_prompt: str,
        user_prompt: str,
        codex_path: str = "",
        agy_path: str = "",
        timeout_sec: float = 90.0,
        on_usage: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> AsyncIterator[str]:
        codex_path = codex_path or shutil.which("codex") or str(Path.home() / "bin" / "codex")
        agy_path = agy_path or shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
        provider = (target.provider or "dashscope").lower()
        effort = (getattr(target, "reasoning_effort", "") or "").strip().lower()
        if provider == "agy":
            async for delta in self._stream_agy(
                agy_path=agy_path,
                model=target.model,
                reasoning_effort=effort,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                timeout_sec=timeout_sec,
                on_usage=on_usage,
            ):
                yield delta
            return
        if provider == "codex":
            async for delta in self._stream_codex(
                codex_path=codex_path,
                model=target.model,
                reasoning_effort=effort,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                timeout_sec=timeout_sec,
            ):
                yield delta
            return

        base_url = (target.base_url or default_base_url(provider)).rstrip("/")
        model = (target.model or default_model(provider)).strip()
        if not base_url:
            raise RuntimeError(f"模型服务 {provider} 尚未配置 API 地址（Base URL）")

        api_key = self.keychain.get(provider)
        if provider != "local" and not api_key:
            raise RuntimeError(f"未配置 {provider} 的 API Key，请在右上角「模型设置」中填写（将加密保存至 macOS 钥匙串）")
        if provider == "local" and not api_key:
            api_key = "ollama"

        async for delta in self._stream_openai_compat(
            base_url=base_url,
            api_key=api_key,
            model=model,
            provider=provider,
            reasoning_effort=effort,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            timeout_sec=timeout_sec,
        ):
            yield delta

    async def _stream_openai_compat(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        provider: str,
        reasoning_effort: str,
        system_prompt: str,
        user_prompt: str,
        timeout_sec: float,
    ) -> AsyncIterator[str]:
        url = f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        base_payload: dict[str, Any] = {
            "model": model,
            "stream": True,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        # Attach reasoning_effort for providers that support it; fallback cleanly if model rejects the parameter
        payload_attempts: list[dict[str, Any]] = []
        if reasoning_effort and provider in ("openai", "gemini"):
            mapped = "high" if reasoning_effort == "xhigh" else reasoning_effort
            if mapped in ("none", "low", "medium", "high"):
                p_with_effort = dict(base_payload)
                p_with_effort["reasoning_effort"] = mapped
                payload_attempts.append(p_with_effort)
        payload_attempts.append(base_payload)

        timeout = httpx.Timeout(connect=15.0, read=timeout_sec, write=30.0, pool=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt_idx, payload in enumerate(payload_attempts):
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code >= 400:
                        body = await resp.aread()
                        detail = body.decode("utf-8", errors="ignore")[:400]
                        if (
                            resp.status_code == 400
                            and "reasoning_effort" in payload
                            and attempt_idx + 1 < len(payload_attempts)
                        ):
                            continue
                        raise RuntimeError(f"HTTP {resp.status_code}: {detail}")
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            obj = json.loads(data_str)
                        except Exception:
                            continue
                        choices = obj.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        content = delta.get("content")
                        if content:
                            yield content
                    return

    async def _stream_codex(
        self,
        *,
        codex_path: str,
        model: str,
        reasoning_effort: str,
        system_prompt: str,
        user_prompt: str,
        timeout_sec: float,
    ) -> AsyncIterator[str]:
        exe = codex_path if os.path.exists(codex_path) else (shutil.which("codex") or codex_path)
        if not os.path.exists(exe):
            raise RuntimeError(f"未找到 codex 可执行文件：{exe}")

        combined_prompt = (
            f"{system_prompt}\n\n"
            "【执行约束】你现在处于纯文本答疑模式，绝对不要执行任何 shell 命令、不要读写任何本地文件、不要调用工具，直接输出最终回答内容。\n\n"
            f"{user_prompt}"
        )
        cmd = [
            exe,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--no-subagents",
            "--json",
        ]
        if model and model.strip():
            cmd.extend(["-m", model.strip()])
        if reasoning_effort in ("low", "medium", "high", "xhigh"):
            cmd.extend(["-c", f"model_reasoning_effort={reasoning_effort}"])
        cmd.append("-")

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdin and proc.stdout and proc.stderr
        proc.stdin.write(combined_prompt.encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()

        emitted_any = False
        last_full_text = ""

        try:
            while True:
                raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout_sec)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue

                ev_type = ev.get("type", "")
                # Handle delta events if Codex emits them
                if "delta" in ev and isinstance(ev["delta"], str):
                    emitted_any = True
                    yield ev["delta"]
                    continue

                item = ev.get("item") if isinstance(ev.get("item"), dict) else None
                if item and item.get("type") == "agent_message":
                    text = item.get("text") or ""
                    if text and len(text) > len(last_full_text):
                        diff = text[len(last_full_text) :]
                        last_full_text = text
                        emitted_any = True
                        yield diff
                elif ev_type == "error":
                    msg = str(ev.get("message") or ev.get("error") or ev)
                    if "usage limit" in msg.lower() or "rate limit" in msg.lower():
                        raise RuntimeError(
                            f"Codex 额度已达上限（问题已保存在疑难本，可切换其他模型或恢复后重试）。原始信息：{msg}"
                        )
                    raise RuntimeError(f"Codex 错误: {msg}")
        finally:
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    proc.kill()

        if not emitted_any:
            err_text = (await proc.stderr.read()).decode("utf-8", errors="ignore").strip()
            raise RuntimeError(err_text or f"Codex 未返回有效回复（退出码 {proc.returncode}）")

    @staticmethod
    def _resolve_agy_model_and_effort(model: str, reasoning_effort: str) -> tuple[str, str]:
        """Map base agy model family + desired reasoning effort to a valid agy CLI model ID & --effort flag."""
        families: dict[str, tuple[str, ...]] = {
            "gemini-4-hydrogen": ("low", "medium", "high", "xhigh"),
            "gemini-4-neon": ("low", "medium", "high", "xhigh"),
            "gemini-4-carbon": ("low", "medium", "high"),
            "gemini-helium": ("low", "medium", "high", "xhigh"),
            "claude-sonnet-5-5": ("low", "medium", "high"),
            "claude-opus-5-5": ("low", "medium", "high"),
        }
        raw_model = (model or "gemini-4-hydrogen").strip()
        eff = (reasoning_effort or "").strip().lower()

        # Strip existing suffix if user picked an effort level explicitly
        base = raw_model
        embedded_eff = ""
        for fam, allowed in families.items():
            if raw_model == fam:
                base = fam
                break
            for lv in allowed:
                if raw_model == f"{fam}-{lv}":
                    base = fam
                    embedded_eff = lv
                    break

        if base in families:
            allowed = families[base]
            desired = eff or embedded_eff or "low"
            if desired == "none":
                # gemini-4-* and claude-5-5 do not accept --effort none; map safely to lightest valid effort ("low")
                mapped_suffix = allowed[0]
                cli_effort = allowed[0]
            elif desired in allowed:
                mapped_suffix = desired
                cli_effort = desired
            elif desired == "xhigh" and "high" in allowed:
                mapped_suffix = "high"
                cli_effort = "high"
            else:
                mapped_suffix = allowed[0]
                cli_effort = allowed[0]
            return f"{base}-{mapped_suffix}", cli_effort

        return raw_model, eff if eff in ("low", "medium", "high", "xhigh") else ""

    async def _stream_agy(
        self,
        *,
        agy_path: str,
        model: str,
        reasoning_effort: str,
        system_prompt: str,
        user_prompt: str,
        timeout_sec: float,
        pool: str = "lookup",
        persistent_prompt_override: Optional[str] = None,
        on_usage: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> AsyncIterator[str]:
        exe = agy_path if os.path.exists(agy_path) else (shutil.which("agy") or agy_path)
        if not os.path.exists(exe):
            raise RuntimeError(f"未找到 Antigravity CLI（agy）：{exe}")

        combined_prompt = (
            f"{system_prompt}\n\n"
            "【执行约束】你现在处于纯文本日语课答疑/校对/笔记模式：严禁调用任何工具、严禁读写本地文件或执行命令，直接输出最终结果。\n\n"
            f"{user_prompt}"
        )
        chosen_model, cli_effort = self._resolve_agy_model_and_effort(model, reasoning_effort)

        # Try persistent bidirectional stream-json session first for lower warm-turn latency & Prompt Cache hits;
        # fall back to clean single-shot `agy -p` with full combined_prompt if persistent pipe hits a protocol error.
        if pool == "proofread":
            sess = self._proofread_agy
        elif pool == "reproofread":
            sess = self._reproofread_agy
        else:
            sess = self._lookup_agy
        emitted_persistent = False
        try:
            async for delta in sess.stream_turn(
                exe=exe,
                chosen_model=chosen_model,
                cli_effort=cli_effort,
                prompt=persistent_prompt_override if persistent_prompt_override is not None else combined_prompt,
                timeout_sec=timeout_sec,
                on_usage=on_usage,
            ):
                emitted_persistent = True
                yield delta
            return
        except Exception as persist_err:
            err_lower = str(persist_err).lower()
            if emitted_persistent or "登录已过期" in str(persist_err) or "authentication" in err_lower or "region" in err_lower:
                raise persist_err
            # Single-shot fallback always uses the full combined_prompt
            pass

        t_start = time.time()
        cmd = [
            exe,
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--sandbox",
            "--print-timeout",
            f"{max(30, int(timeout_sec))}s",
        ]
        if chosen_model:
            cmd.extend(["--model", chosen_model])
        if cli_effort:
            cmd.extend(["--effort", cli_effort])
        cmd.extend(["-p", combined_prompt])

        # Run in an isolated empty dir so agy doesn't spend time scanning workspace files
        empty_cwd = "/tmp/kotonote_agy_cwd"
        os.makedirs(empty_cwd, exist_ok=True)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=empty_cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdout and proc.stderr

        emitted_any = False
        collected_len = 0

        try:
            while True:
                raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout_sec)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                if "Authentication required" in line or "Please sign in" in line:
                    raise RuntimeError("Antigravity CLI（agy）未登录，请先在终端运行 `agy login` 登录后重试。")
                try:
                    ev = json.loads(line)
                except Exception:
                    continue

                ev_name = ev.get("event", "")
                if ev_name == "step_update":
                    su = ev.get("step_update") or {}
                    if su.get("step_type") == "agent_response":
                        delta = su.get("text_delta") or ""
                        if delta:
                            emitted_any = True
                            collected_len += len(delta)
                            yield delta
                elif ev_name == "result":
                    res = ev.get("result") or {}
                    status = str(res.get("status", "")).upper()
                    if status and status != "SUCCESS":
                        err_msg = res.get("error") or res.get("message") or str(res)
                        raise RuntimeError(f"Antigravity CLI 返回异常（{status}）：{err_msg}")
                    full_resp = res.get("response") or ""
                    if full_resp and not emitted_any:
                        emitted_any = True
                        yield full_resp
                    if on_usage is not None and isinstance(res.get("usage"), dict):
                        u = res["usage"]
                        try:
                            on_usage({
                                "input_tokens": int(u.get("input_tokens") or 0),
                                "output_tokens": int(u.get("output_tokens") or 0),
                                "thinking_tokens": int(u.get("thinking_tokens") or 0),
                                "cache_read_tokens": int(u.get("cache_read_tokens") or 0),
                                "total_tokens": int(u.get("total_tokens") or 0),
                                "provider": "agy",
                                "model": chosen_model,
                                "duration_sec": round(float(res.get("duration_seconds") or (time.time() - t_start)), 2),
                            })
                        except Exception:
                            pass
                elif ev_name == "error":
                    err_msg = ev.get("message") or ev.get("error") or str(ev)
                    raise RuntimeError(f"Antigravity CLI 错误：{err_msg}")
        finally:
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    proc.kill()

        if not emitted_any:
            err_text = (await proc.stderr.read()).decode("utf-8", errors="ignore").strip()
            raise RuntimeError(err_text or f"Antigravity CLI 未返回有效回复（退出码 {proc.returncode}）")

    # --- Batch Real-Time Proofread + Contextual Furigana via Antigravity CLI ---

    @staticmethod
    def _parse_proofread_batch_json(raw: str, expected_ids: list[int]) -> list[dict[str, Any]]:
        """Strictly validate returned JSON batch: exact count, IDs, and order must match or discard entire batch."""
        cleaned = (raw or "").strip()
        # Strip accidental markdown code fences
        fence = re.search(r"```(?:json)?\s*(\[[\s\S]*?\])\s*```", cleaned)
        if fence:
            cleaned = fence.group(1)
        else:
            lb = cleaned.find("[")
            rb = cleaned.rfind("]")
            if lb != -1 and rb > lb:
                cleaned = cleaned[lb : rb + 1]
        data = json.loads(cleaned)
        if not isinstance(data, list) or len(data) != len(expected_ids):
            raise ValueError(f"批改返回行数不匹配（预期 {len(expected_ids)}，实得 {len(data) if isinstance(data, list) else '非数组'}）")

        out: list[dict[str, Any]] = []
        for idx, item in enumerate(data):
            if not isinstance(item, dict):
                raise ValueError("批改返回项非对象")
            try:
                got_id = int(item.get("id"))
            except Exception:
                raise ValueError("批改返回缺少合法 id")
            if got_id != expected_ids[idx]:
                raise ValueError(f"批改返回行号/顺序错位（第 {idx} 项预期 {expected_ids[idx]}，实得 {got_id}）")
            txt = str(item.get("text") or "").strip()
            ruby = normalize_ruby_markup(str(item.get("ruby") or ""))
            if not txt:
                raise ValueError(f"第 {got_id} 行返回空文本")
            merge_prev = bool(item.get("merge_with_prev", False))
            raw_splits = item.get("split_texts")
            split_texts: list[str] = []
            if isinstance(raw_splits, list):
                split_texts = [str(x).strip() for x in raw_splits if str(x).strip()]
            out.append(
                {
                    "id": got_id,
                    "text": txt,
                    "ruby": ruby,
                    "merge_with_prev": merge_prev,
                    "split_texts": split_texts,
                }
            )
        return out

    async def proofread_batch(
        self,
        *,
        settings: AppSettings,
        batch_items: list[dict[str, Any]],
        context_before: list[str],
        context_after: list[str],
        handout_terms: list[str],
        handout_excerpt: str = "",
        skip_agy: bool = False,
        force_deep: bool = False,
        user_hint: str = "",
        session_id: str = "",
        on_usage: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> tuple[list[dict[str, Any]], str]:
        """Run incremental real-time correction + contextual furigana via persistent Antigravity CLI."""
        expected_ids = [int(it["id"]) for it in batch_items]
        max_b = 6 if force_deep else 4
        max_a = 4 if force_deep else 2
        ctx_b = "\n".join(f"- {x}" for x in context_before[-max_b:] if x.strip()) or "（无）"
        ctx_a = "\n".join(f"- {x}" for x in context_after[:max_a] if x.strip()) or "（无）"
        terms_line = "、".join(handout_terms[:30]) if handout_terms else "（无）"
        excerpt_block = f"\n【本课讲义节选】\n{handout_excerpt[:500]}\n" if handout_excerpt.strip() else ""
        deep_note = ""
        if force_deep:
            hint_part = f" 学生补充提示：{user_hint.strip()}" if user_hint.strip() else ""
            deep_note = (
                "\n【重点重改模式】学生明确指出下方句子仍存在语音识别错词、中文谐音误听日语（如「阿伊萨茨→挨拶」「开开→開会」「挨啥子思路→挨拶する」「招待面→初対面」「带阿五→出会う」）"
                "或断句/标点不合理。请结合完整前后文与日语发音规律大胆还原老师最可能说的原话，并给所有日语汉字标注精确 `{汉字|平假名}`。"
                f"{hint_part}\n"
            )
        input_json = json.dumps(
            [{"id": int(it["id"]), "text": str(it["text"])} for it in batch_items],
            ensure_ascii=False,
        )
        user_prompt = (
            f"【本课重点日语词表】{terms_line}{excerpt_block}{deep_note}\n"
            f"【前文参考（最多 {max_b} 行，无需输出）】\n{ctx_b}\n\n"
            f"【后文参考（最多 {max_a} 行，无需输出）】\n{ctx_a}\n\n"
            f"【待处理字幕批次（请严格按 id 顺序返回等长 JSON 数组）】\n{input_json}"
        )

        asr_cfg = settings.asr
        if force_deep:
            pr_model = asr_cfg.reproofread_model or "gemini-4-neon"
            pr_effort = asr_cfg.reproofread_effort or "medium"
            agy_pool = "reproofread"
        else:
            pr_model = asr_cfg.proofread_model or "gemini-4-hydrogen"
            pr_effort = asr_cfg.proofread_effort or "low"
            agy_pool = "proofread"
        # Allow slightly longer timeout when user chose flagship/thinking models so batches don't silently drop
        is_heavy = any(k in pr_model for k in ("neon", "opus", "orchestrator")) or pr_effort in ("medium", "high", "xhigh")
        timeout_sec = 48.0 if (is_heavy or force_deep) else 26.0

        # True incremental mode for live proofread: Turn 1 sends system rules + handout;
        # Turns 2..20 in the same warm session send ONLY the tiny new JSON lines (reusing KV/Prompt Cache!).
        incremental_prompt: Optional[str] = None
        if not force_deep and not skip_agy:
            exe = settings.agy_path if os.path.exists(settings.agy_path) else (shutil.which("agy") or settings.agy_path)
            chosen_m, cli_eff = self._resolve_agy_model_and_effort(pr_model, pr_effort)
            handout_sig = hashlib.sha1(f"{terms_line}|{handout_excerpt[:500]}".encode("utf-8")).hexdigest()[:12]
            cur_sig = (session_id or "", chosen_m, cli_eff, handout_sig)
            if self._proofread_agy.is_warm_for(exe, chosen_m, cli_eff) and self._proofread_session_sig == cur_sig:
                after_hint = f"\n后文参考：{ctx_a}" if ctx_a != "（无）" else ""
                incremental_prompt = (
                    f"新增字幕（严格沿用首轮规则，将日语罗马音全部转为假名/汉字并标振假名，只返回等长 JSON 数组）：{after_hint}\n{input_json}"
                )
            else:
                if self._proofread_session_sig != cur_sig and self._proofread_agy.turns > 0:
                    await self._proofread_agy.close()
                self._proofread_session_sig = cur_sig

        if not skip_agy:
            try:
                acc: list[str] = []
                async for delta in self._stream_agy(
                    agy_path=settings.agy_path,
                    model=pr_model,
                    reasoning_effort=pr_effort,
                    system_prompt=PROOFREAD_SYSTEM_PROMPT,
                    user_prompt=user_prompt,
                    timeout_sec=timeout_sec,
                    pool=agy_pool,
                    persistent_prompt_override=incremental_prompt,
                    on_usage=on_usage,
                ):
                    acc.append(delta)
                parsed = self._parse_proofread_batch_json("".join(acc), expected_ids)
                return parsed, "反重力 agy（增量直推）" if incremental_prompt else "反重力 agy"
            except Exception as agy_err:
                if not force_deep:
                    self._proofread_session_sig = ("", "", "", "")
                if not asr_cfg.proofread_fallback_codex:
                    raise agy_err
                # Optional zero-key Codex CLI fallback if explicitly enabled
                acc_fb: list[str] = []
                async for delta in self._stream_codex(
                    codex_path=settings.codex_path,
                    model="",
                    reasoning_effort="low",
                    system_prompt=PROOFREAD_SYSTEM_PROMPT,
                    user_prompt=user_prompt,
                    timeout_sec=24.0,
                ):
                    acc_fb.append(delta)
                parsed = self._parse_proofread_batch_json("".join(acc_fb), expected_ids)
                return parsed, "反重力 → Codex"
        else:
            if not asr_cfg.proofread_fallback_codex:
                raise RuntimeError("反重力实时改写已暂停")
            acc_fb = []
            async for delta in self._stream_codex(
                codex_path=settings.codex_path,
                model="",
                reasoning_effort="low",
                system_prompt=PROOFREAD_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                timeout_sec=24.0,
            ):
                acc_fb.append(delta)
            parsed = self._parse_proofread_batch_json("".join(acc_fb), expected_ids)
            return parsed, "Codex 兜底"

    # --- Two-Stage Map-Reduce Summary ---

    async def generate_summary(
        self,
        *,
        settings: AppSettings,
        segments: list[dict[str, Any]],
        lookups: list[dict[str, Any]],
        missing_ranges: list[dict[str, Any]],
        existing_chunk_cache: dict[str, str],
        on_progress: Any,
        on_usage: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> tuple[str, dict[str, str], str, str]:
        """Map-Reduce summarization in 30-min chunks with 2-min overlap & checkpoint resume."""
        chunk_window_sec = 1800.0  # 30 minutes
        overlap_sec = 120.0  # 2 minutes

        valid_segs = [
            s for s in segments if (s.get("edited_text") or s.get("text") or "").strip()
        ]
        if not valid_segs and not lookups:
            raise RuntimeError("当前课程尚无转写内容或疑难记录，无法生成笔记。")

        end_sec = max((float(s.get("end_sec", 0)) for s in valid_segs), default=0.0)
        chunk_cache = dict(existing_chunk_cache)

        # Build time blocks
        blocks: list[tuple[str, float, float]] = []
        if end_sec <= chunk_window_sec + 300.0:
            blocks.append(("0", 0.0, max(end_sec, 1.0)))
        else:
            start = 0.0
            idx = 0
            while start < end_sec:
                blk_end = min(end_sec, start + chunk_window_sec)
                blocks.append((str(idx), start, blk_end))
                if blk_end >= end_sec:
                    break
                start = max(start + 60.0, blk_end - overlap_sec)
                idx += 1

        used_provider = self.resolve_target(settings, "summary").provider
        used_model = self.resolve_target(settings, "summary").model

        # Single short block -> direct final synthesis!
        if len(blocks) == 1:
            await on_progress("正在整理完整课堂笔记…", "")
            prompt = self._build_single_pass_prompt(valid_segs, lookups, missing_ranges)
            acc: list[str] = []
            async for delta, prov, mod in self.stream_with_fallback(
                settings=settings,
                purpose="summary",
                system_prompt=SUMMARY_REDUCE_SYSTEM_PROMPT,
                user_prompt=prompt,
                timeout_sec=150.0,
                on_usage=on_usage,
            ):
                used_provider, used_model = prov, mod
                acc.append(delta)
                await on_progress("正在生成课堂笔记…", self._resolve_segment_refs("".join(acc), valid_segs))
            return self._resolve_segment_refs("".join(acc), valid_segs), chunk_cache, used_provider, used_model

        # Multi-block Map stage (resumable via chunk_cache)
        for i, (key, b_start, b_end) in enumerate(blocks):
            if key in chunk_cache and chunk_cache[key].strip():
                continue
            blk_segs = [
                s for s in valid_segs if b_start <= float(s["start_sec"]) <= b_end
            ]
            blk_lookups = [
                l for l in lookups if b_start <= float(l.get("timestamp_sec", 0)) <= b_end
            ]
            if not blk_segs and not blk_lookups:
                chunk_cache[key] = f"（时段 {format_ts(b_start)}–{format_ts(b_end)} 无有效讲话内容）"
                continue

            await on_progress(
                f"正在分批提炼第 {i + 1}/{len(blocks)} 段（{format_ts(b_start)}–{format_ts(b_end)}）…",
                None,
                chunk_cache=chunk_cache,
            )
            prompt = self._build_chunk_prompt(b_start, b_end, blk_segs, blk_lookups)
            acc_blk: list[str] = []
            async for delta, prov, mod in self.stream_with_fallback(
                settings=settings,
                purpose="summary",
                system_prompt=SUMMARY_CHUNK_SYSTEM_PROMPT,
                user_prompt=prompt,
                timeout_sec=120.0,
                on_usage=on_usage,
            ):
                used_provider, used_model = prov, mod
                acc_blk.append(delta)
            chunk_cache[key] = "".join(acc_blk).strip()
            await on_progress(
                f"已完成第 {i + 1}/{len(blocks)} 段提炼",
                None,
                chunk_cache=chunk_cache,
            )

        # Reduce stage
        await on_progress("正在全局合并去重、生成最终日语课堂笔记…", "")
        reduce_prompt = self._build_reduce_prompt(blocks, chunk_cache, lookups, missing_ranges)
        final_acc: list[str] = []
        async for delta, prov, mod in self.stream_with_fallback(
            settings=settings,
            purpose="summary",
            system_prompt=SUMMARY_REDUCE_SYSTEM_PROMPT,
            user_prompt=reduce_prompt,
            timeout_sec=180.0,
            on_usage=on_usage,
        ):
            used_provider, used_model = prov, mod
            final_acc.append(delta)
            await on_progress("正在输出最终笔记…", self._resolve_segment_refs("".join(final_acc), valid_segs))

        return self._resolve_segment_refs("".join(final_acc), valid_segs), chunk_cache, used_provider, used_model

    @staticmethod
    def _resolve_segment_refs(md: str, segs: list[dict[str, Any]]) -> str:
        """Replace verified [S123] citations with exact [HH:MM:SS] timestamps; drop hallucinated IDs."""
        id_to_ts = {int(s["id"]): format_ts(s.get("start_sec", 0.0)) for s in segs if "id" in s}

        def repl(m: re.Match[str]) -> str:
            sid = int(m.group(1))
            ts = id_to_ts.get(sid)
            return f"[{ts}]" if ts else ""

        return re.sub(r"\[S(\d+)\]", repl, md)

    @staticmethod
    def _format_segments(segs: list[dict[str, Any]]) -> str:
        lines = []
        for s in segs:
            txt = (s.get("edited_text") or s.get("text") or "").strip()
            if txt:
                sid = s.get("id")
                prefix = f"[S{sid}] [{format_ts(s['start_sec'])}]" if sid is not None else f"[{format_ts(s['start_sec'])}]"
                lines.append(f"{prefix} {txt}")
        return "\n".join(lines) or "（无）"

    @staticmethod
    def _format_lookups(lookups: list[dict[str, Any]]) -> str:
        if not lookups:
            return "（课上未记录划词疑难）"
        lines = []
        for l in lookups:
            ts = format_ts(l.get("timestamp_sec", 0))
            sel = l.get("selected_text", "")
            sent = l.get("sentence_text", "")
            q = l.get("question", "")
            ans = (l.get("answer_md") or "").strip()
            lines.append(
                f"- [{ts}] 选中：「{sel}」 | 原句：「{sent}」 | 问题：{q or l.get('action')}\n  已得解释摘要：{ans[:350]}"
            )
        return "\n".join(lines)

    @staticmethod
    def _format_missing(missing_ranges: list[dict[str, Any]]) -> str:
        if not missing_ranges:
            return "（无转写缺口，全课音频已覆盖）"
        return "\n".join(
            f"- {format_ts(m['start_sec'])} – {format_ts(m['end_sec'])}（原因：{m.get('reason', '待补转')}）"
            for m in missing_ranges
        )

    def _build_single_pass_prompt(
        self,
        segs: list[dict[str, Any]],
        lookups: list[dict[str, Any]],
        missing_ranges: list[dict[str, Any]],
    ) -> str:
        return (
            f"【转写缺口时段】\n{self._format_missing(missing_ranges)}\n\n"
            f"【完整课堂逐字稿】\n{self._format_segments(segs)}\n\n"
            f"【本节学生划词疑难本】\n{self._format_lookups(lookups)}\n"
        )

    def _build_chunk_prompt(
        self,
        b_start: float,
        b_end: float,
        segs: list[dict[str, Any]],
        lookups: list[dict[str, Any]],
    ) -> str:
        return (
            f"【本段时间范围】{format_ts(b_start)} – {format_ts(b_end)}\n\n"
            f"【本段逐字稿】\n{self._format_segments(segs)}\n\n"
            f"【本段划词疑难】\n{self._format_lookups(lookups)}\n"
        )

    def _build_reduce_prompt(
        self,
        blocks: list[tuple[str, float, float]],
        chunk_cache: dict[str, str],
        lookups: list[dict[str, Any]],
        missing_ranges: list[dict[str, Any]],
    ) -> str:
        parts = []
        for key, b_start, b_end in blocks:
            parts.append(
                f"=== 分段 {format_ts(b_start)} – {format_ts(b_end)} ===\n{chunk_cache.get(key, '')}"
            )
        return (
            f"【未能补齐的转写缺口时段】\n{self._format_missing(missing_ranges)}\n\n"
            f"【全课各时间段提炼结果】\n" + "\n\n".join(parts) + "\n\n"
            f"【全部课上划词疑难本】\n{self._format_lookups(lookups)}\n"
        )
