from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

import httpx

from .config import AppSettings, DEFAULT_DATA_DIR, DEFAULT_SUPPORT_DIR
from .furigana import strip_ruby
from .llm_engine import LLMEngine
from .storage import SessionStorage, build_archive_folder_name, format_ts, sanitize_filename

log = logging.getLogger("kotonote.deeptutor")

DEEPTUTOR_APP_PATH = Path("/Applications/Open DeepTutor.app")
DEFAULT_DEEPTUTOR_URL = "http://127.0.0.1:18801"
DEFAULT_DEEPTUTOR_WEB_URL = "http://127.0.0.1:18802"

PRACTICE_CSV_HEADERS = [
    "question",
    "question_type",
    "A",
    "B",
    "C",
    "D",
    "correct_answer",
    "explanation",
    "tags",
    "user_answer",
]

QUIZ_SYSTEM_PROMPT = """你是一位资深的日语教学出题老师，擅长根据学生刚上完的一节中日混讲日语课，出高质量、紧扣课堂原话和易错点的复习练习题，用于导入 DeepTutor 刷题复习系统。

严格输出要求：
1. 只输出一个合法的 JSON 数组（不要任何解释性前后缀或额外文字，可以用 ```json ... ``` 包裹）。
2. 每道题必须是包含以下键的对象：
   - "question": 题干（简洁清晰，日语部分保留平假名/汉字，重要生词可用括号标假名如「出会い（であい）」）
   - "question_type": 仅限 "single_choice"（单选题）、"true_false"（判断题）、"short_answer"（简答/翻译/造句题）三种之一
   - "A", "B", "C", "D": 仅 single_choice 填写 4 个选项文本（不要自带 "A. " 前缀）；true_false 与 short_answer 填空字符串 ""
   - "correct_answer":
     * single_choice 必须是 "A" / "B" / "C" / "D" 中的单个大写字母
     * true_false 必须是 "true" 或 "false"
     * short_answer 填标准参考答案（简明完整）
   - "explanation": 中文解析（说明为什么选这个、易错点，尽量引用老师课堂例句）
   - "tags": 逗号分隔的中文/日语标签，例如 "日语,第1课,语法,授受动词"
3. 题目分布建议：约 60% single_choice（考词义、助词、接续、活用、情景辨析），约 20% true_false（考常见误用辨析），约 20% short_answer（考关键句型造句或中日互译）。
4. 优先覆盖学生在课上划词追问过的「疑难词句」以及老师反复强调的核心生词与语法；严禁脱离本课内容胡编生僻知识点。"""


def _normalize_base_url(base_url: str) -> str:
    url = (base_url or DEFAULT_DEEPTUTOR_URL).strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    return url


def _derive_web_url(backend_url: str) -> str:
    url = _normalize_base_url(backend_url)
    if url.endswith(":18801"):
        return url[:-6] + ":18802"
    return DEFAULT_DEEPTUTOR_WEB_URL


def _make_client(timeout: float = 20.0) -> httpx.AsyncClient:
    # trust_env=False guarantees Clash Verge / system proxy never hijacks 127.0.0.1 loopback calls
    return httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=True)


def launch_deeptutor_app() -> dict[str, Any]:
    if not DEEPTUTOR_APP_PATH.exists():
        return {
            "ok": False,
            "error": f"未在 {DEEPTUTOR_APP_PATH} 找到 Open DeepTutor.app，请确认已安装或在设置中填写自定义服务地址。",
        }
    try:
        subprocess.Popen(
            ["/usr/bin/open", "-a", str(DEEPTUTOR_APP_PATH)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"ok": True, "message": "正在启动 Open DeepTutor，约 3–8 秒后服务就绪…"}
    except Exception as e:
        return {"ok": False, "error": f"启动 Open DeepTutor 失败：{e}"}


async def probe_deeptutor(
    base_url: str = DEFAULT_DEEPTUTOR_URL,
    mcp_server_name: str = "kotonote",
) -> dict[str, Any]:
    url = _normalize_base_url(base_url)
    web_url = _derive_web_url(url)
    result: dict[str, Any] = {
        "online": False,
        "base_url": url,
        "web_url": web_url,
        "app_installed": DEEPTUTOR_APP_PATH.exists(),
        "kbs": [],
        "notebooks": [],
        "mcp_registered": False,
        "mcp_server_name": mcp_server_name or "kotonote",
        "mcp_status": {},
        "error": "",
    }
    try:
        async with _make_client(timeout=4.0) as client:
            r = await client.get(f"{url}/health/ready")
            if r.status_code >= 400:
                r = await client.get(f"{url}/health/live")
            if r.status_code >= 400:
                result["error"] = f"健康检查返回 HTTP {r.status_code}"
                return result
            result["online"] = True

            # Fetch existing Knowledge Bases
            try:
                kb_r = await client.get(f"{url}/api/knowledge-bases")
                if kb_r.status_code == 200:
                    kb_data = kb_r.json()
                    if isinstance(kb_data, list):
                        result["kbs"] = [
                            {
                                "name": str(item.get("name") or ""),
                                "is_default": bool(item.get("is_default")),
                                "status": str(item.get("status") or ""),
                                "read_only": bool(item.get("read_only")),
                            }
                            for item in kb_data
                            if isinstance(item, dict) and item.get("name")
                        ]
            except Exception as e:
                log.debug("probe KBs failed: %s", e)

            # Fetch existing Notebooks
            try:
                nb_r = await client.get(f"{url}/api/notebooks")
                if nb_r.status_code == 200:
                    nb_data = nb_r.json()
                    nb_list = nb_data.get("notebooks", []) if isinstance(nb_data, dict) else []
                    result["notebooks"] = [
                        {
                            "id": str(item.get("id") or ""),
                            "name": str(item.get("name") or ""),
                            "record_count": int(item.get("record_count") or len(item.get("records") or [])),
                        }
                        for item in nb_list
                        if isinstance(item, dict) and item.get("id")
                    ]
            except Exception as e:
                log.debug("probe Notebooks failed: %s", e)

            # Check MCP registration status (DeepTutor returns status as a list of {name, status, tools, ...})
            try:
                mcp_r = await client.get(f"{url}/api/settings/mcp")
                if mcp_r.status_code == 200:
                    mcp_data = mcp_r.json()
                    servers = mcp_data.get("servers", {}) if isinstance(mcp_data, dict) else {}
                    statuses = mcp_data.get("status") if isinstance(mcp_data, dict) else None
                    sname = result["mcp_server_name"]
                    if isinstance(servers, dict) and sname in servers:
                        result["mcp_registered"] = True
                    if isinstance(statuses, dict) and sname in statuses:
                        result["mcp_status"] = statuses[sname]
                    elif isinstance(statuses, list):
                        for row in statuses:
                            if isinstance(row, dict) and str(row.get("name") or "") == sname:
                                result["mcp_status"] = row
                                break
            except Exception as e:
                log.debug("probe MCP failed: %s", e)

    except httpx.ConnectError:
        result["error"] = "未检测到运行中的 DeepTutor 服务（可点击下方按钮启动 Open DeepTutor）"
    except httpx.TimeoutException:
        result["error"] = "连接 DeepTutor 超时（服务可能正在冷启动，请稍候重试）"
    except Exception as e:
        result["error"] = str(e)
    return result


def build_lesson_export_bundle(
    meta: dict[str, Any],
    storage: SessionStorage,
    *,
    kotonote_base_url: str = "http://127.0.0.1:18765",
    mirror_root: Optional[Path] = None,
) -> dict[str, Any]:
    """Assemble clean Markdown documents for a KotoNote lesson (no large WAV or SQLite)."""
    sid = str(meta.get("id") or "")
    title = str(meta.get("title") or sid or "日语课")
    folder_name = meta.get("archive_folder_name") or build_archive_folder_name(
        meta.get("lesson_num"),
        str(meta.get("topic") or ""),
        title,
        float(meta.get("created_at") or time.time()),
    )
    created_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(meta.get("created_at") or time.time())))
    duration_str = format_ts(float(meta.get("duration_sec") or 0.0))

    segments = storage.get_segments()
    lookups = storage.list_lookups()
    summaries = storage.list_summaries()
    latest_summary = next((s for s in summaries if (s.get("markdown") or "").strip()), None)
    summary_md = (latest_summary.get("markdown") or "").strip() if latest_summary else ""
    handout = storage.get_handout()
    handout_text = (handout.get("text") or "").strip()

    files: dict[str, str] = {}

    # 1. Structured study summary
    header = (
        f"# {title}\n\n"
        f"- **来源**: KotoNote 日语课堂助手\n"
        f"- **课程 ID**: `{sid}`\n"
        f"- **上课时间**: {created_str} ｜ **时长**: {duration_str}\n"
        f"- **原声回放入口**: {kotonote_base_url}/?session={quote(sid)}\n\n---\n\n"
    )
    if summary_md:
        files["01_课堂笔记.md"] = header + summary_md + "\n"

    # 2. Clean timestamped transcript (plus board snapshot OCR markers)
    transcript_lines: list[str] = [
        f"# {title} · 课堂逐字稿\n",
        f"- 课程 ID：`{sid}` ｜ 共 {len(segments)} 条记录\n",
    ]
    snapshot_ocr_blocks: list[str] = []
    for seg in segments:
        t0 = float(seg.get("start_sec") or 0.0)
        ts = format_ts(t0)
        txt = strip_ruby((seg.get("edited_text") or seg.get("text") or "").strip())
        img_path = (seg.get("image_relpath") or "").strip()
        jump_url = f"{kotonote_base_url}/?session={quote(sid)}&t={int(t0)}"
        if img_path:
            transcript_lines.append(f"\n> 📷 **板书/PPT 截图** [`{ts}`]({jump_url}) (`{img_path}`)\n> {txt or '（未识别到文字）'}\n")
            if txt:
                snapshot_ocr_blocks.append(f"### 板书截图 [{ts}]\n\n{txt}\n")
        elif txt:
            transcript_lines.append(f"- [`{ts}`]({jump_url}) {txt}")
    if len(transcript_lines) > 2:
        files["02_课堂逐字稿.md"] = "\n".join(transcript_lines) + "\n"

    # 3. Lookups / in-class Q&A notebook
    if lookups:
        lookup_lines: list[str] = [f"# {title} · 本节疑难词句本\n"]
        for idx, lk in enumerate(lookups, 1):
            t0 = float(lk.get("timestamp_sec") or 0.0)
            ts = format_ts(t0)
            jump_url = f"{kotonote_base_url}/?session={quote(sid)}&t={int(t0)}"
            sel = strip_ruby((lk.get("selected_text") or "").strip())
            sent = strip_ruby((lk.get("sentence_text") or "").strip())
            q = (lk.get("question") or lk.get("action") or "解释").strip()
            ans = (lk.get("answer_md") or "").strip()
            lookup_lines.append(f"## {idx}. 「{sel or q}」 ([`{ts}`]({jump_url}))\n")
            if sent:
                lookup_lines.append(f"- **课堂原句**：{sent}")
            if q:
                lookup_lines.append(f"- **提问**：{q}")
            if ans:
                lookup_lines.append(f"\n{ans}\n")
            followups = lk.get("followups") or []
            if isinstance(followups, list) and followups:
                for fu in followups:
                    if isinstance(fu, dict):
                        fq = (fu.get("question") or "").strip()
                        fa = (fu.get("answer_md") or "").strip()
                        if fq or fa:
                            lookup_lines.append(f"\n**追问**：{fq}\n\n{fa}\n")
        files["03_疑难词句本.md"] = "\n".join(lookup_lines) + "\n"

    # 4. Handout & board OCR
    if handout_text or snapshot_ocr_blocks:
        ho_parts: list[str] = [f"# {title} · 讲义与板书 OCR\n"]
        if handout_text:
            ho_parts.append("## 课堂讲义 OCR\n\n" + handout_text + "\n")
        if snapshot_ocr_blocks:
            ho_parts.append("## 课中板书截图 OCR\n\n" + "\n".join(snapshot_ocr_blocks))
        files["04_讲义与板书OCR.md"] = "\n".join(ho_parts) + "\n"

    # Write clean Markdown mirror on disk (useful both offline and for DeepTutor link-folder)
    mirror_dir = (mirror_root or (DEFAULT_DATA_DIR / "deeptutor_mirror")) / folder_name
    try:
        mirror_dir.mkdir(parents=True, exist_ok=True)
        for fname, content in files.items():
            (mirror_dir / fname).write_text(content, encoding="utf-8")
    except Exception as e:
        log.warning("Failed to write DeepTutor local mirror %s: %s", mirror_dir, e)

    # Combined notebook document (summary + lookups)
    nb_sections: list[str] = []
    if summary_md:
        nb_sections.append(summary_md)
    elif len(transcript_lines) > 2:
        nb_sections.append("## 课堂内容节选\n\n" + "\n".join(transcript_lines[2:42]))
    if "03_疑难词句本.md" in files:
        nb_sections.append("\n---\n\n" + files["03_疑难词句本.md"])
    nb_sections.append(f"\n---\n> 🎧 在 KotoNote 中回听原声：{kotonote_base_url}/?session={quote(sid)}\n")

    return {
        "session_id": sid,
        "title": title,
        "folder_name": folder_name,
        "files": files,
        "summary_md": summary_md,
        "notebook_output_md": "\n".join(nb_sections).strip(),
        "segment_count": len(segments),
        "lookup_count": len(lookups),
        "mirror_dir": str(mirror_dir),
    }


def extract_homework_tasks(summary_md: str, lesson_title: str) -> list[dict[str, str]]:
    """Extract actionable homework & preview items from Section 5 of summary.md."""
    if not summary_md:
        return []
    m = re.search(
        r"(?:^|\n)#{1,4}\s*(?:\d+[\.\、\s]*)?(?:作业与预告|课后作业|作业|宿題)[^\n]*\n(.*?)(?=\n#{1,4}\s|\Z)",
        summary_md,
        flags=re.S,
    )
    if not m:
        return []
    section = m.group(1).strip()
    if not section:
        return []

    skip_re = re.compile(r"^(?:未提及|暂无|无|没有|未布置|略|N/A|none)[。！!.、\s]*$", re.I)
    tasks: list[dict[str, str]] = []
    for raw_line in section.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line = re.sub(r"^[-*•\d\.\)\(、\s\[\]xX✅🔲]+", "", line).strip()
        # Strip leading markdown bold label like **作业**：
        clean = re.sub(r"\*\*([^*]+)\*\*", r"\1", line).strip()
        clean_val = re.sub(r"^(?:作业|课后作业|预习|下节预告|预告)\s*[：:]\s*", "", clean).strip()
        if not clean_val or len(clean_val) < 3 or skip_re.match(clean_val) or "未提及" in clean_val[:8]:
            continue
        card_title = f"[{lesson_title}] {clean}"
        if len(card_title) > 120:
            card_title = card_title[:117] + "…"
        tasks.append(
            {
                "title": card_title,
                "note": f"来自 KotoNote 课程「{lesson_title}」课后总结第 5 板块（作业与预告）。\n原文：{clean}",
            }
        )
    return tasks[:10]


def _extract_json_array(raw_text: str) -> list[dict[str, Any]]:
    txt = (raw_text or "").strip()
    if not txt:
        return []
    fence = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", txt, flags=re.S | re.I)
    if fence:
        txt = fence.group(1).strip()
    else:
        s = txt.find("[")
        e = txt.rfind("]")
        if s >= 0 and e > s:
            txt = txt[s : e + 1]
    try:
        parsed = json.loads(txt)
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
    except Exception:
        pass
    return []


def validate_practice_questions(
    items: list[dict[str, Any]],
    default_tags: str = "日语,KotoNote",
) -> list[dict[str, str]]:
    """Normalize & strictly validate quiz items against DeepTutor's practice CSV contract."""
    valid: list[dict[str, str]] = []
    seen_q: set[str] = set()
    for item in items:
        q = str(item.get("question") or "").strip()
        if not q or len(q) < 4:
            continue
        q_key = re.sub(r"\s+", "", q)
        if q_key in seen_q:
            continue

        qtype = str(item.get("question_type") or "single_choice").strip().lower()
        if qtype not in ("single_choice", "multi_choice", "true_false", "short_answer"):
            qtype = "short_answer"

        a = str(item.get("A") or "").strip()
        b = str(item.get("B") or "").strip()
        c = str(item.get("C") or "").strip()
        d = str(item.get("D") or "").strip()
        # Strip accidental "A. " prefixes if model added them
        a = re.sub(r"^[AＡ][\.\、\)\s]+", "", a).strip()
        b = re.sub(r"^[BＢ][\.\、\)\s]+", "", b).strip()
        c = re.sub(r"^[CＣ][\.\、\)\s]+", "", c).strip()
        d = re.sub(r"^[DＤ][\.\、\)\s]+", "", d).strip()

        ans = str(item.get("correct_answer") or "").strip()
        expl = str(item.get("explanation") or "").strip()
        tags = str(item.get("tags") or default_tags).strip() or default_tags
        if "KotoNote" not in tags:
            tags = f"{tags},KotoNote"

        if qtype == "single_choice":
            m_ans = re.search(r"[A-D]", ans.upper())
            if not m_ans or not (a and b and c and d):
                continue
            ans = m_ans.group(0)
        elif qtype == "multi_choice":
            letters = sorted(set(re.findall(r"[A-D]", ans.upper())))
            if not letters or not (a and b and c and d):
                continue
            ans = ",".join(letters)
        elif qtype == "true_false":
            low = ans.lower()
            if low in ("true", "t", "1", "对", "正确", "是", "○", "yes"):
                ans = "true"
            elif low in ("false", "f", "0", "错", "错误", "否", "×", "no"):
                ans = "false"
            else:
                continue
            a = b = c = d = ""
        else:
            if not ans:
                continue
            a = b = c = d = ""

        seen_q.add(q_key)
        valid.append(
            {
                "question": q,
                "question_type": qtype,
                "A": a,
                "B": b,
                "C": c,
                "D": d,
                "correct_answer": ans,
                "explanation": expl,
                "tags": tags,
                "user_answer": "",
            }
        )
    return valid


def build_fallback_questions(
    meta: dict[str, Any],
    storage: SessionStorage,
    max_count: int = 8,
) -> list[dict[str, str]]:
    """Deterministic fallback quiz builder from lookups & vocab table if LLM output is unavailable."""
    title = str(meta.get("title") or "日语课")
    tags = f"日语,{sanitize_filename(title)},KotoNote"
    out: list[dict[str, str]] = []
    for lk in storage.list_lookups():
        if len(out) >= max_count:
            break
        sel = strip_ruby((lk.get("selected_text") or "").strip())
        sent = strip_ruby((lk.get("sentence_text") or "").strip())
        ans = (lk.get("answer_md") or "").strip()
        if not sel or not ans:
            continue
        short_ans = re.sub(r"\s+", " ", ans)[:240]
        q_txt = f"请解释日语课堂中出现的「{sel}」的意思与用法。"
        if sent:
            q_txt += f"\n课堂原句：{sent}"
        out.append(
            {
                "question": q_txt,
                "question_type": "short_answer",
                "A": "",
                "B": "",
                "C": "",
                "D": "",
                "correct_answer": short_ans,
                "explanation": f"来源：课堂疑难词句本（{format_ts(float(lk.get('timestamp_sec') or 0.0))}）",
                "tags": tags,
                "user_answer": "",
            }
        )
    return out


def build_practice_csv_bytes(questions: list[dict[str, str]]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(PRACTICE_CSV_HEADERS)
    for q in questions:
        writer.writerow([q.get(col, "") for col in PRACTICE_CSV_HEADERS])
    return buf.getvalue().encode("utf-8-sig")


async def generate_practice_questions(
    meta: dict[str, Any],
    storage: SessionStorage,
    settings: AppSettings,
    llm_engine: LLMEngine,
    *,
    count: int = 8,
    regenerate: bool = False,
    on_usage_recorded: Optional[Callable[[dict[str, Any]], None]] = None,
) -> tuple[list[dict[str, str]], str]:
    """Generate (or load cached) structured Japanese practice questions for DeepTutor."""
    sid = str(meta.get("id") or "")
    title = str(meta.get("title") or sid or "日语课")
    count = max(3, min(20, int(count or 8)))
    cache_path = Path(meta["dir_path"]) / "deeptutor_quiz.json"
    default_tags = f"日语,{sanitize_filename(title)},KotoNote"

    if not regenerate and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and isinstance(cached.get("questions"), list) and cached["questions"]:
                cleaned = validate_practice_questions(cached["questions"], default_tags=default_tags)
                if cleaned:
                    return cleaned[:count], "cached"
        except Exception:
            pass

    summaries = storage.list_summaries()
    latest_summary = next((s for s in summaries if (s.get("markdown") or "").strip()), None)
    summary_md = (latest_summary.get("markdown") or "").strip() if latest_summary else ""
    lookups = storage.list_lookups()
    segments = storage.get_segments()

    context_parts: list[str] = [f"课程名称：{title}\n目标题目数量：{count} 道\n"]
    if summary_md:
        context_parts.append("## 课后结构化笔记\n" + summary_md[:6000])
    if lookups:
        lk_lines = []
        for lk in lookups[:20]:
            sel = strip_ruby((lk.get("selected_text") or "").strip())
            sent = strip_ruby((lk.get("sentence_text") or "").strip())
            ans = (lk.get("answer_md") or "").strip()[:300]
            lk_lines.append(f"- 疑难「{sel}」｜原句：{sent}｜解释：{ans}")
        context_parts.append("## 学生课中划词疑难本（请重点优先出题）\n" + "\n".join(lk_lines))
    if not summary_md and segments:
        excerpt = [
            f"[{format_ts(float(s.get('start_sec') or 0.0))}] {strip_ruby((s.get('edited_text') or s.get('text') or '').strip())}"
            for s in segments[:80]
            if (s.get("edited_text") or s.get("text") or "").strip()
        ]
        context_parts.append("## 课堂逐字稿\n" + "\n".join(excerpt)[:5000])

    if len(context_parts) <= 1:
        return [], "empty"

    user_prompt = (
        "\n\n".join(context_parts)
        + f"\n\n请严格按照系统提示的 JSON 数组格式，生成 {count} 道高质量日语复习题。"
    )

    target = settings.lookup_llm if settings.summary_follow_lookup else settings.summary_llm
    t0 = time.time()
    usage_holder: dict[str, Any] = {}

    def _on_usage(u: dict[str, Any]) -> None:
        usage_holder.update(u)

    chunks: list[str] = []
    source = "ai"
    try:
        async for delta, _prov, _model in llm_engine.stream_with_fallback(
            primary=target,
            settings=settings,
            system_prompt=QUIZ_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            timeout_sec=120.0,
            on_usage=_on_usage,
        ):
            chunks.append(delta)
    except Exception as e:
        log.warning("AI quiz generation failed (%s); falling back to deterministic extractor", e)
        source = "fallback"

    if usage_holder:
        try:
            summary_usage = storage.record_ai_usage(
                task="deeptutor_quiz",
                provider=target.provider,
                model=str(usage_holder.get("model") or target.model or ""),
                input_tokens=int(usage_holder.get("input_tokens") or 0),
                output_tokens=int(usage_holder.get("output_tokens") or 0),
                thinking_tokens=int(usage_holder.get("thinking_tokens") or 0),
                cache_read_tokens=int(usage_holder.get("cache_read_tokens") or 0),
                total_tokens=int(usage_holder.get("total_tokens") or 0),
                duration_sec=time.time() - t0,
            )
            if on_usage_recorded:
                on_usage_recorded(summary_usage)
        except Exception:
            pass

    raw_items = _extract_json_array("".join(chunks))
    questions = validate_practice_questions(raw_items, default_tags=default_tags)
    if not questions:
        questions = build_fallback_questions(meta, storage, max_count=count)
        source = "fallback" if questions else "empty"

    if questions:
        try:
            cache_path.write_text(
                json.dumps(
                    {
                        "session_id": sid,
                        "title": title,
                        "generated_at": time.time(),
                        "source": source,
                        "questions": questions,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as e:
            log.warning("Failed to save quiz cache: %s", e)

    return questions[:count], source


async def register_kotonote_mcp_in_deeptutor(
    *,
    base_url: str = DEFAULT_DEEPTUTOR_URL,
    server_name: str = "kotonote",
    kotonote_base_url: str = "http://127.0.0.1:18765",
    data_dir: Optional[Path] = None,
    support_dir: Optional[Path] = None,
    backend_cwd: Optional[Path] = None,
    python_exe: Optional[str] = None,
) -> dict[str, Any]:
    """Register KotoNote's local stdio MCP Server inside Open DeepTutor via PUT /api/settings/mcp/servers/{name}."""
    url = _normalize_base_url(base_url)
    clean_name = re.sub(r"[^a-zA-Z0-9_-]", "", (server_name or "kotonote").strip())[:48] or "kotonote"
    root_backend = backend_cwd or Path(__file__).resolve().parents[1]
    py_bin = python_exe or sys.executable
    payload = {
        "type": "stdio",
        "command": str(py_bin),
        "args": ["-m", "app.mcp_server"],
        "cwd": str(root_backend),
        "env": {
            "KOTONOTE_DATA_DIR": str(data_dir or DEFAULT_DATA_DIR),
            "KOTONOTE_SUPPORT_DIR": str(support_dir or DEFAULT_SUPPORT_DIR),
            "KOTONOTE_BASE_URL": kotonote_base_url.rstrip("/"),
            "PYTHONUNBUFFERED": "1",
        },
        "tool_timeout": 30,
        "enabled_tools": ["*"],
        "disabled_tools": [],
        "enabled": True,
    }
    try:
        async with _make_client(timeout=30.0) as client:
            r = await client.put(f"{url}/api/settings/mcp/servers/{quote(clean_name)}", json=payload)
            if r.status_code >= 400:
                detail = r.text
                try:
                    detail = json.dumps(r.json(), ensure_ascii=False)
                except Exception:
                    pass
                return {"ok": False, "server_name": clean_name, "error": f"DeepTutor 返回 HTTP {r.status_code}: {detail[:300]}"}
            data = r.json() if r.content else {}
            status_raw = data.get("status") if isinstance(data, dict) else None
            srv_status: dict[str, Any] = {}
            if isinstance(status_raw, dict) and clean_name in status_raw:
                srv_status = status_raw[clean_name]
            elif isinstance(status_raw, list):
                for row in status_raw:
                    if isinstance(row, dict) and str(row.get("name") or "") == clean_name:
                        srv_status = row
                        break
            return {
                "ok": True,
                "server_name": clean_name,
                "status": srv_status,
                "config": payload,
                "message": f"已将 KotoNote MCP Server ({clean_name}) 注册到 DeepTutor 并热重载生效",
            }
    except httpx.ConnectError:
        return {"ok": False, "server_name": clean_name, "error": f"无法连接 DeepTutor ({url})，请先启动 Open DeepTutor。"}
    except Exception as e:
        return {"ok": False, "server_name": clean_name, "error": str(e)}


async def sync_session_to_deeptutor(
    *,
    meta: dict[str, Any],
    storage: SessionStorage,
    settings: AppSettings,
    llm_engine: LLMEngine,
    base_url: Optional[str] = None,
    kb_name: Optional[str] = None,
    notebook_name: Optional[str] = None,
    sync_kb: Optional[bool] = None,
    sync_notebook: Optional[bool] = None,
    sync_practice: Optional[bool] = None,
    sync_tasks: Optional[bool] = None,
    quiz_count: Optional[int] = None,
    quiz_target: Optional[str] = None,
    regenerate_quiz: bool = False,
    kotonote_base_url: str = "http://127.0.0.1:18765",
    mirror_root: Optional[Path] = None,
    on_usage_recorded: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """Push a finished KotoNote lesson to Open DeepTutor (KB, Notebook, Practice Queue, Task Board)."""
    dt_cfg = settings.deeptutor
    url = _normalize_base_url(base_url or dt_cfg.base_url)
    target_kb = (kb_name if kb_name is not None else dt_cfg.kb_name).strip() or "日语课堂_KotoNote"
    target_nb = (notebook_name if notebook_name is not None else dt_cfg.notebook_name).strip() or "KotoNote 日语课堂笔记"
    do_kb = dt_cfg.sync_knowledge_base if sync_kb is None else bool(sync_kb)
    do_nb = dt_cfg.sync_notebook if sync_notebook is None else bool(sync_notebook)
    do_quiz = dt_cfg.sync_practice_quiz if sync_practice is None else bool(sync_practice)
    do_tasks = dt_cfg.sync_task_board if sync_tasks is None else bool(sync_tasks)
    q_count = max(3, min(20, int(quiz_count if quiz_count is not None else dt_cfg.quiz_count)))
    q_target = (quiz_target or dt_cfg.quiz_target or "bank").strip().lower()
    if q_target not in ("bank", "mistakes"):
        q_target = "bank"

    bundle = build_lesson_export_bundle(
        meta,
        storage,
        kotonote_base_url=kotonote_base_url,
        mirror_root=mirror_root,
    )

    report: dict[str, Any] = {
        "ok": True,
        "base_url": url,
        "web_url": _derive_web_url(url),
        "session_id": bundle["session_id"],
        "title": bundle["title"],
        "folder_name": bundle["folder_name"],
        "mirror_dir": bundle["mirror_dir"],
        "exported_files": sorted(bundle["files"].keys()),
        "results": {
            "knowledge_base": {"status": "skipped"},
            "notebook": {"status": "skipped"},
            "practice": {"status": "skipped"},
            "task_board": {"status": "skipped"},
        },
    }

    if not bundle["files"]:
        report["ok"] = False
        report["error"] = "当前课程还没有逐字稿、笔记或疑难本内容，无法同步。"
        return report

    # Verify DeepTutor is reachable before attempting HTTP pushes
    try:
        async with _make_client(timeout=5.0) as ping_client:
            hr = await ping_client.get(f"{url}/health/ready")
            if hr.status_code >= 400:
                hr = await ping_client.get(f"{url}/health/live")
            if hr.status_code >= 400:
                raise RuntimeError(f"HTTP {hr.status_code}")
    except Exception as e:
        report["ok"] = False
        report["error"] = f"无法连接 DeepTutor ({url})：{e}。已先将干净 Markdown 导出到本机镜像目录：{bundle['mirror_dir']}"
        return report

    async with _make_client(timeout=60.0) as client:
        # 1. Knowledge Base upload
        if do_kb:
            try:
                existing_kbs: set[str] = set()
                r_list = await client.get(f"{url}/api/knowledge-bases")
                if r_list.status_code == 200 and isinstance(r_list.json(), list):
                    existing_kbs = {str(x.get("name") or "") for x in r_list.json() if isinstance(x, dict)}

                folder = bundle["folder_name"]
                multipart_files = [
                    ("files", (fname, content.encode("utf-8"), "text/markdown; charset=utf-8"))
                    for fname, content in bundle["files"].items()
                ]
                if target_kb in existing_kbs:
                    up_r = await client.post(
                        f"{url}/api/knowledge-bases/{quote(target_kb, safe='')}/upload",
                        files=multipart_files,
                        data={"dest_subdir": folder},
                    )
                    action_label = "增量上传"
                else:
                    rel_data = {
                        "name": target_kb,
                        "rel_paths": [f"{folder}/{fname}" for fname in bundle["files"].keys()],
                    }
                    up_r = await client.post(
                        f"{url}/api/knowledge-bases",
                        files=multipart_files,
                        data=rel_data,
                    )
                    action_label = "新建并上传"

                if up_r.status_code < 400:
                    report["results"]["knowledge_base"] = {
                        "status": "ok",
                        "kb_name": target_kb,
                        "action": action_label,
                        "file_count": len(bundle["files"]),
                        "subdir": folder,
                        "message": f"已{action_label} {len(bundle['files'])} 份文档至知识库「{target_kb}/{folder}」",
                    }
                else:
                    err_txt = up_r.text[:260]
                    try:
                        j = up_r.json()
                        err_txt = str(j.get("detail") or err_txt)
                    except Exception:
                        pass
                    hint = ""
                    if "embedding" in err_txt.lower() or "model" in err_txt.lower():
                        hint = "（提示：请先在 DeepTutor 设置中配置 Embedding/语言模型后再建知识库索引）"
                    report["results"]["knowledge_base"] = {
                        "status": "error",
                        "kb_name": target_kb,
                        "error": f"HTTP {up_r.status_code}: {err_txt}{hint}",
                    }
            except Exception as e:
                report["results"]["knowledge_base"] = {"status": "error", "kb_name": target_kb, "error": str(e)}

        # 2. Notebook record
        if do_nb:
            try:
                nb_id = ""
                r_nb = await client.get(f"{url}/api/notebooks")
                if r_nb.status_code == 200:
                    nb_items = (r_nb.json() or {}).get("notebooks", [])
                    for item in nb_items:
                        if isinstance(item, dict) and str(item.get("name") or "").strip() == target_nb:
                            nb_id = str(item.get("id") or "")
                            break
                if not nb_id:
                    c_nb = await client.post(
                        f"{url}/api/notebooks",
                        json={
                            "name": target_nb,
                            "description": "由 KotoNote 日语课堂助手自动同步的课堂笔记与疑难本",
                            "color": "#2563EB",
                            "icon": "book",
                        },
                    )
                    if c_nb.status_code < 400:
                        nb_obj = (c_nb.json() or {}).get("notebook") or {}
                        nb_id = str(nb_obj.get("id") or "")
                    else:
                        raise RuntimeError(f"创建笔记本失败 HTTP {c_nb.status_code}: {c_nb.text[:200]}")

                if not nb_id:
                    raise RuntimeError("未能获取 DeepTutor 笔记本 ID")

                short_summary = (
                    f"KotoNote 同步｜共 {bundle['segment_count']} 句转写、{bundle['lookup_count']} 条课中疑难"
                )
                add_r = await client.post(
                    f"{url}/api/notebooks/actions/add-record",
                    json={
                        "notebook_ids": [nb_id],
                        "record_type": "reading",
                        "title": bundle["title"],
                        "summary": short_summary,
                        "user_query": f"KotoNote 日语课堂笔记同步：{bundle['title']}",
                        "output": bundle["notebook_output_md"],
                        "metadata": {
                            "source": "kotonote",
                            "session_id": bundle["session_id"],
                            "lesson_num": meta.get("lesson_num"),
                            "kotonote_url": f"{kotonote_base_url}/?session={quote(bundle['session_id'])}",
                        },
                        "kb_name": target_kb if report["results"]["knowledge_base"].get("status") == "ok" else None,
                    },
                )
                if add_r.status_code < 400:
                    rec = (add_r.json() or {}).get("record") or {}
                    report["results"]["notebook"] = {
                        "status": "ok",
                        "notebook_id": nb_id,
                        "notebook_name": target_nb,
                        "record_id": str(rec.get("id") or ""),
                        "message": f"已写入笔记本「{target_nb}」",
                    }
                else:
                    report["results"]["notebook"] = {
                        "status": "error",
                        "notebook_name": target_nb,
                        "error": f"HTTP {add_r.status_code}: {add_r.text[:240]}",
                    }
            except Exception as e:
                report["results"]["notebook"] = {"status": "error", "notebook_name": target_nb, "error": str(e)}

        # 3. Practice Queue / Question Bank (AI quiz generation -> CSV preview -> commit)
        if do_quiz:
            try:
                questions, q_source = await generate_practice_questions(
                    meta=meta,
                    storage=storage,
                    settings=settings,
                    llm_engine=llm_engine,
                    count=q_count,
                    regenerate=regenerate_quiz,
                    on_usage_recorded=on_usage_recorded,
                )
                if not questions:
                    report["results"]["practice"] = {
                        "status": "skipped",
                        "message": "本课内容不足以生成练习题，已跳过",
                    }
                else:
                    csv_bytes = build_practice_csv_bytes(questions)
                    fname = f"kotonote_{bundle['session_id']}.csv"
                    prev_r = await client.post(
                        f"{url}/api/question-notebook/practice/import/preview",
                        files={"file": (fname, csv_bytes, "text/csv")},
                        data={"target": q_target},
                    )
                    if prev_r.status_code >= 400:
                        raise RuntimeError(f"题库预检失败 HTTP {prev_r.status_code}: {prev_r.text[:240]}")
                    prev_data = prev_r.json() or {}
                    token = prev_data.get("token")
                    if not token:
                        raise RuntimeError(f"题库预检未返回导入令牌：{prev_data.get('errors') or prev_data}")

                    comm_r = await client.post(
                        f"{url}/api/question-notebook/practice/import/commit",
                        json={"token": token},
                    )
                    if comm_r.status_code >= 400:
                        raise RuntimeError(f"题库提交失败 HTTP {comm_r.status_code}: {comm_r.text[:240]}")
                    comm_data = comm_r.json() or {}
                    report["results"]["practice"] = {
                        "status": "ok",
                        "count": len(questions),
                        "source": q_source,
                        "target": q_target,
                        "commit_result": comm_data,
                        "sample_questions": [
                            {"question": q["question"], "type": q["question_type"], "answer": q["correct_answer"]}
                            for q in questions[:5]
                        ],
                        "message": f"已生成并导入 {len(questions)} 道日语练习题至 DeepTutor {'错题本' if q_target == 'mistakes' else '刷题题库'}",
                    }
            except Exception as e:
                report["results"]["practice"] = {"status": "error", "error": str(e)}

        # 4. Task Board homework cards (with title deduplication)
        if do_tasks:
            try:
                tasks = extract_homework_tasks(bundle["summary_md"], bundle["title"])
                if not tasks:
                    report["results"]["task_board"] = {
                        "status": "skipped",
                        "created": 0,
                        "message": "课后笔记未检测到明确作业/预告条目，已跳过",
                    }
                else:
                    existing_titles: set[str] = set()
                    tb_r = await client.get(f"{url}/api/task-board")
                    if tb_r.status_code == 200:
                        tb_data = tb_r.json() or {}
                        for card in tb_data.get("cards", []):
                            if isinstance(card, dict) and card.get("title"):
                                existing_titles.add(str(card["title"]).strip())

                    created_titles: list[str] = []
                    skipped_dup = 0
                    for item in tasks:
                        if item["title"] in existing_titles:
                            skipped_dup += 1
                            continue
                        cr = await client.post(
                            f"{url}/api/task-board/cards",
                            json={"title": item["title"], "note": item["note"]},
                        )
                        if cr.status_code < 400:
                            created_titles.append(item["title"])
                            existing_titles.add(item["title"])
                        else:
                            log.warning("DeepTutor task card failed: HTTP %s %s", cr.status_code, cr.text[:160])

                    report["results"]["task_board"] = {
                        "status": "ok",
                        "created": len(created_titles),
                        "skipped_duplicates": skipped_dup,
                        "titles": created_titles,
                        "message": (
                            f"已添加 {len(created_titles)} 张作业卡片到任务板"
                            + (f"（跳过 {skipped_dup} 条已存在）" if skipped_dup else "")
                        ),
                    }
            except Exception as e:
                report["results"]["task_board"] = {"status": "error", "error": str(e)}

    # Overall ok if at least one requested target succeeded (or all were cleanly skipped)
    statuses = [v.get("status") for v in report["results"].values()]
    report["ok"] = ("ok" in statuses) or ("error" not in statuses)
    return report
