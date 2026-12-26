"""KotoNote Local Stdio MCP Server (JSON-RPC 2.0).

Exposes recorded Japanese lecture transcripts, structured study notes, in-class
highlighted Q&A lookups, whiteboard/PPT OCR snapshots, and timestamped audio
replay links to Open DeepTutor (and any standard MCP client such as Claude
Desktop, Cursor, Antigravity, or Codex) with zero extra dependencies.

Run:
    python -m app.mcp_server
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from .config import DEFAULT_DATA_DIR
from .furigana import strip_ruby
from .storage import SessionIndexDB, SessionStorage, format_ts

# Never write logs to stdout; stdout is strictly reserved for JSON-RPC 2.0 messages.
logging.basicConfig(
    stream=sys.stderr,
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("kotonote.mcp")

SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def _kotonote_base_url() -> str:
    return (os.environ.get("KOTONOTE_BASE_URL") or "http://127.0.0.1:18765").strip().rstrip("/")


def _jump_url(session_id: str, sec: Optional[float] = None) -> str:
    base = _kotonote_base_url()
    if sec is None:
        return f"{base}/?session={quote(session_id)}"
    return f"{base}/?session={quote(session_id)}&t={max(0, int(sec))}"


def _clean_text(text: str) -> str:
    return strip_ruby((text or "").strip())


class KotoNoteMCPService:
    """Pure read-only query engine backing MCP tools and resources."""

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else Path(os.environ.get("KOTONOTE_DATA_DIR") or DEFAULT_DATA_DIR)
        self.index_db = SessionIndexDB(self.data_dir)

    def _open_session(self, session_id: str) -> tuple[dict[str, Any], SessionStorage]:
        sid = (session_id or "").strip()
        if not sid:
            raise ValueError("缺少 session_id，请先调用 list_lessons 获取课程 ID。")
        meta = self.index_db.get_session(sid)
        if not meta:
            # Allow matching by lesson number or title substring if caller passed a friendly identifier
            for cand in self.index_db.list_sessions(limit=200):
                if sid in str(cand.get("title") or "") or (
                    sid.isdigit() and cand.get("lesson_num") == int(sid)
                ):
                    meta = cand
                    break
        if not meta:
            raise ValueError(f"未找到课程：{session_id}")
        sdir = Path(meta["dir_path"])
        if not sdir.exists():
            raise ValueError(f"课程目录不存在：{sdir}")
        return meta, SessionStorage(sdir)

    def list_lessons(self, limit: int = 20, query: str = "") -> dict[str, Any]:
        lim = max(1, min(100, int(limit or 20)))
        q = (query or "").strip().lower()
        sessions = self.index_db.list_sessions(limit=200)
        items: list[dict[str, Any]] = []
        for meta in sessions:
            title = str(meta.get("title") or "")
            topic = str(meta.get("topic") or "")
            if q and q not in title.lower() and q not in topic.lower() and q not in str(meta.get("id") or "").lower():
                continue
            sdir = Path(meta["dir_path"])
            has_summary = (sdir / "summary.md").exists()
            items.append(
                {
                    "session_id": meta["id"],
                    "title": title,
                    "lesson_num": meta.get("lesson_num"),
                    "topic": topic,
                    "created_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(float(meta.get("created_at") or 0))),
                    "duration": format_ts(float(meta.get("duration_sec") or 0)),
                    "segment_count": int(meta.get("segment_count") or 0),
                    "lookup_count": int(meta.get("lookup_count") or 0),
                    "has_summary": has_summary,
                    "replay_url": _jump_url(meta["id"]),
                }
            )
            if len(items) >= lim:
                break
        return {"total": len(items), "lessons": items}

    def search_lectures(
        self,
        query: str,
        session_id: str = "",
        limit: int = 15,
    ) -> dict[str, Any]:
        raw_q = (query or "").strip()
        if not raw_q:
            raise ValueError("query 不能为空，请输入要检索的日语词、语法或中文关键词。")
        lim = max(1, min(50, int(limit or 15)))
        terms = [t.lower() for t in re.split(r"[\s,，、]+", raw_q) if t.strip()]
        if not terms:
            terms = [raw_q.lower()]

        if (session_id or "").strip():
            meta, _ = self._open_session(session_id)
            targets = [meta]
        else:
            targets = self.index_db.list_sessions(limit=200)

        hits: list[dict[str, Any]] = []
        for meta in targets:
            sdir = Path(meta["dir_path"])
            if not (sdir / "session.db").exists():
                continue
            try:
                storage = SessionStorage(sdir)
                segs = storage.get_segments()
            except Exception:
                continue

            sid = meta["id"]
            title = str(meta.get("title") or sid)

            for idx, seg in enumerate(segs):
                display = _clean_text(seg.get("edited_text") or seg.get("text") or "")
                raw = _clean_text(seg.get("raw_text") or "")
                hay = f"{display}\n{raw}".lower()
                if not all(t in hay for t in terms):
                    continue
                t0 = float(seg.get("start_sec") or 0.0)
                ctx_before = [
                    f"[{format_ts(float(s.get('start_sec') or 0))}] {_clean_text(s.get('edited_text') or s.get('text') or '')}"
                    for s in segs[max(0, idx - 2) : idx]
                    if (s.get("edited_text") or s.get("text") or "").strip()
                ]
                ctx_after = [
                    f"[{format_ts(float(s.get('start_sec') or 0))}] {_clean_text(s.get('edited_text') or s.get('text') or '')}"
                    for s in segs[idx + 1 : min(len(segs), idx + 3)]
                    if (s.get("edited_text") or s.get("text") or "").strip()
                ]
                hit: dict[str, Any] = {
                    "kind": "board_snapshot" if seg.get("image_relpath") else "transcript",
                    "session_id": sid,
                    "lesson_title": title,
                    "timestamp": format_ts(t0),
                    "start_sec": round(t0, 1),
                    "text": display,
                    "context_before": ctx_before,
                    "context_after": ctx_after,
                    "replay_url": _jump_url(sid, t0),
                }
                if seg.get("image_relpath"):
                    hit["image_file"] = str(sdir / str(seg["image_relpath"]))
                hits.append(hit)
                if len(hits) >= lim:
                    return {"query": raw_q, "total": len(hits), "hits": hits}

            # Also check lookups in the same lesson
            try:
                for lk in storage.list_lookups():
                    sel = _clean_text(lk.get("selected_text") or "")
                    sent = _clean_text(lk.get("sentence_text") or "")
                    ans = (lk.get("answer_md") or "").strip()
                    hay = f"{sel}\n{sent}\n{lk.get('question') or ''}\n{ans}".lower()
                    if not all(t in hay for t in terms):
                        continue
                    t0 = float(lk.get("timestamp_sec") or 0.0)
                    hits.append(
                        {
                            "kind": "lookup_qa",
                            "session_id": sid,
                            "lesson_title": title,
                            "timestamp": format_ts(t0),
                            "start_sec": round(t0, 1),
                            "selected_text": sel,
                            "sentence_text": sent,
                            "question": (lk.get("question") or lk.get("action") or "").strip(),
                            "answer_excerpt": ans[:500],
                            "replay_url": _jump_url(sid, t0),
                        }
                    )
                    if len(hits) >= lim:
                        return {"query": raw_q, "total": len(hits), "hits": hits}
            except Exception:
                pass

        return {"query": raw_q, "total": len(hits), "hits": hits}

    def get_lesson_summary(self, session_id: str) -> dict[str, Any]:
        meta, storage = self._open_session(session_id)
        summaries = storage.list_summaries()
        latest = next((s for s in summaries if (s.get("markdown") or "").strip()), None)
        handout = storage.get_handout()
        return {
            "session_id": meta["id"],
            "title": meta.get("title") or meta["id"],
            "lesson_num": meta.get("lesson_num"),
            "topic": meta.get("topic") or "",
            "duration": format_ts(float(meta.get("duration_sec") or 0)),
            "replay_url": _jump_url(meta["id"]),
            "summary_md": (latest.get("markdown") or "").strip() if latest else "",
            "handout_text": (handout.get("text") or "").strip(),
            "handout_terms": handout.get("terms") or [],
        }

    def get_lesson_transcript(
        self,
        session_id: str,
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        include_raw: bool = False,
        max_segments: int = 80,
    ) -> dict[str, Any]:
        meta, storage = self._open_session(session_id)
        segs = storage.get_segments()
        s0 = max(0.0, float(start_sec or 0.0))
        s1 = max(0.0, float(end_sec or 0.0))
        cap = max(1, min(300, int(max_segments or 80)))

        filtered: list[dict[str, Any]] = []
        for seg in segs:
            t0 = float(seg.get("start_sec") or 0.0)
            if t0 < s0:
                continue
            if s1 > 0 and t0 > s1:
                continue
            entry: dict[str, Any] = {
                "id": seg["id"],
                "timestamp": format_ts(t0),
                "start_sec": round(t0, 1),
                "text": _clean_text(seg.get("edited_text") or seg.get("text") or ""),
                "replay_url": _jump_url(meta["id"], t0),
            }
            if include_raw and seg.get("raw_text"):
                entry["raw_text"] = _clean_text(seg["raw_text"])
            if seg.get("image_relpath"):
                entry["board_snapshot"] = str(Path(meta["dir_path"]) / str(seg["image_relpath"]))
            filtered.append(entry)
            if len(filtered) >= cap:
                break

        return {
            "session_id": meta["id"],
            "title": meta.get("title") or meta["id"],
            "total_segments_in_lesson": len(segs),
            "returned_count": len(filtered),
            "segments": filtered,
        }

    def get_lesson_lookups(
        self,
        session_id: str = "",
        query: str = "",
        limit: int = 30,
    ) -> dict[str, Any]:
        q = (query or "").strip().lower()
        lim = max(1, min(100, int(limit or 30)))
        if (session_id or "").strip():
            meta, _ = self._open_session(session_id)
            targets = [meta]
        else:
            targets = self.index_db.list_sessions(limit=50)

        results: list[dict[str, Any]] = []
        for meta in targets:
            sdir = Path(meta["dir_path"])
            if not (sdir / "session.db").exists():
                continue
            try:
                storage = SessionStorage(sdir)
                lookups = storage.list_lookups()
            except Exception:
                continue
            sid = meta["id"]
            title = str(meta.get("title") or sid)
            for lk in lookups:
                sel = _clean_text(lk.get("selected_text") or "")
                sent = _clean_text(lk.get("sentence_text") or "")
                ans = (lk.get("answer_md") or "").strip()
                if q and q not in f"{sel}\n{sent}\n{ans}".lower():
                    continue
                t0 = float(lk.get("timestamp_sec") or 0.0)
                results.append(
                    {
                        "session_id": sid,
                        "lesson_title": title,
                        "timestamp": format_ts(t0),
                        "selected_text": sel,
                        "sentence_text": sent,
                        "action": lk.get("action") or "",
                        "question": lk.get("question") or "",
                        "answer_md": ans,
                        "followups": lk.get("followups") or [],
                        "replay_url": _jump_url(sid, t0),
                    }
                )
                if len(results) >= lim:
                    return {"total": len(results), "lookups": results}
        return {"total": len(results), "lookups": results}

    def get_board_snapshots(self, session_id: str) -> dict[str, Any]:
        meta, storage = self._open_session(session_id)
        sdir = Path(meta["dir_path"])
        snaps: list[dict[str, Any]] = []
        for seg in storage.get_segments():
            img = (seg.get("image_relpath") or "").strip()
            if not img:
                continue
            t0 = float(seg.get("start_sec") or 0.0)
            snaps.append(
                {
                    "segment_id": seg["id"],
                    "timestamp": format_ts(t0),
                    "start_sec": round(t0, 1),
                    "ocr_text": _clean_text(seg.get("edited_text") or seg.get("text") or ""),
                    "image_path": str(sdir / img),
                    "replay_url": _jump_url(meta["id"], t0),
                }
            )
        return {
            "session_id": meta["id"],
            "title": meta.get("title") or meta["id"],
            "total": len(snaps),
            "snapshots": snaps,
        }


TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "list_lessons",
        "description": "列出 KotoNote 中已录制的所有日语课（课号、主题、上课日期、时长、转写句数、疑难数及回放链接）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "最多返回课程数（默认 20）", "default": 20},
                "query": {"type": "string", "description": "可选：按课名或主题关键字过滤", "default": ""},
            },
        },
    },
    {
        "name": "search_lectures",
        "description": "跨所有日语课全文检索老师讲解原话、板书 OCR 和划词疑难本，返回命中原句、前后语境和可跳转回听原声的时间戳链接。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要搜索的日语单词、语法或中文关键词（支持空格分隔多词）"},
                "session_id": {"type": "string", "description": "可选：限定在某一节课中检索", "default": ""},
                "limit": {"type": "integer", "description": "最多返回命中数（默认 15）", "default": 15},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_lesson_summary",
        "description": "读取某节日语课的 5 板块结构化课后笔记（课程脉络、生词、语法、疑难回顾、作业与预告）及讲义 OCR。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "课程 ID（也可传课号如 '1' 或课名关键字）"},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "get_lesson_transcript",
        "description": "读取某节日语课带时间戳的逐字稿（支持按 start_sec/end_sec 区间精确截取老师讲解原话）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "课程 ID"},
                "start_sec": {"type": "number", "description": "起始秒数（默认 0）", "default": 0},
                "end_sec": {"type": "number", "description": "结束秒数（0 表示不限）", "default": 0},
                "include_raw": {"type": "boolean", "description": "是否附带未经 AI 改写的本地识别原文", "default": False},
                "max_segments": {"type": "integer", "description": "最多返回句数（默认 80）", "default": 80},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "get_lesson_lookups",
        "description": "读取用户在日语课中划词追问攒下的「疑难词句本」（含原句、提问、AI 讲解和多轮追问），适合出个性化复习题或了解薄弱点。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "可选：限定某一节课；留空则返回近期全部课程疑难", "default": ""},
                "query": {"type": "string", "description": "可选：按关键词筛选疑难", "default": ""},
                "limit": {"type": "integer", "description": "最多返回条数（默认 30）", "default": 30},
            },
        },
    },
    {
        "name": "get_board_snapshots",
        "description": "读取某节日语课通过 iPad/Mac 拍摄的所有板书和 PPT 截图列表，含时间戳、Vision OCR 文字和本地图片路径。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "课程 ID"},
            },
            "required": ["session_id"],
        },
    },
]


class KotoNoteMCPServer:
    """Zero-dependency MCP JSON-RPC 2.0 protocol dispatcher."""

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self.service = KotoNoteMCPService(data_dir=data_dir)

    def handle_message(self, msg: dict[str, Any]) -> Optional[dict[str, Any]]:
        if not isinstance(msg, dict):
            return None
        method = str(msg.get("method") or "")
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Notifications have no id and expect no reply
        if req_id is None:
            return None

        try:
            if method == "initialize":
                req_ver = str(params.get("protocolVersion") or "")
                ver = req_ver if req_ver in SUPPORTED_PROTOCOLS else "2024-11-05"
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": ver,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                        },
                        "serverInfo": {"name": "kotonote", "version": "1.0.0"},
                        "instructions": (
                            "KotoNote 日语课堂 MCP 服务：当用户询问过去上过的日语课内容、老师原话、板书截图、"
                            "课中划词疑难或需要结合课堂记录出题时，优先调用本服务的工具查询，并在回答中保留回放链接。"
                        ),
                    },
                }

            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}

            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SCHEMA}}

            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                return self._dispatch_tool(req_id, tool_name, args)

            if method == "resources/list":
                lessons = self.service.list_lessons(limit=25)["lessons"]
                resources = [
                    {
                        "uri": "kotonote://sessions",
                        "name": "KotoNote 日语课程总览",
                        "description": "所有已录制的日语课目录与统计",
                        "mimeType": "application/json",
                    }
                ]
                for ls in lessons:
                    sid = ls["session_id"]
                    resources.append(
                        {
                            "uri": f"kotonote://session/{sid}/summary",
                            "name": f"{ls['title']} · 课后笔记",
                            "description": f"时长 {ls['duration']}，{ls['segment_count']} 句",
                            "mimeType": "text/markdown",
                        }
                    )
                return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": resources}}

            if method == "resources/read":
                uri = str(params.get("uri") or "")
                return self._read_resource(req_id, uri)

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(e)},
            }

    def _dispatch_tool(self, req_id: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "list_lessons":
                out = self.service.list_lessons(limit=args.get("limit", 20), query=args.get("query", ""))
            elif name == "search_lectures":
                out = self.service.search_lectures(
                    query=args.get("query", ""),
                    session_id=args.get("session_id", ""),
                    limit=args.get("limit", 15),
                )
            elif name == "get_lesson_summary":
                out = self.service.get_lesson_summary(session_id=args.get("session_id", ""))
            elif name == "get_lesson_transcript":
                out = self.service.get_lesson_transcript(
                    session_id=args.get("session_id", ""),
                    start_sec=args.get("start_sec", 0.0),
                    end_sec=args.get("end_sec", 0.0),
                    include_raw=bool(args.get("include_raw", False)),
                    max_segments=args.get("max_segments", 80),
                )
            elif name == "get_lesson_lookups":
                out = self.service.get_lesson_lookups(
                    session_id=args.get("session_id", ""),
                    query=args.get("query", ""),
                    limit=args.get("limit", 30),
                )
            elif name == "get_board_snapshots":
                out = self.service.get_board_snapshots(session_id=args.get("session_id", ""))
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
                        "isError": True,
                    },
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"工具执行失败：{e}"}],
                    "isError": True,
                },
            }

    def _read_resource(self, req_id: Any, uri: str) -> dict[str, Any]:
        if uri == "kotonote://sessions":
            data = self.service.list_lessons(limit=100)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": json.dumps(data, ensure_ascii=False, indent=2),
                        }
                    ]
                },
            }
        m = re.match(r"^kotonote://session/([^/]+)/(summary|transcript)$", uri)
        if m:
            sid, kind = m.group(1), m.group(2)
            if kind == "summary":
                data = self.service.get_lesson_summary(sid)
                text = data.get("summary_md") or json.dumps(data, ensure_ascii=False, indent=2)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": text}]},
                }
            data = self.service.get_lesson_transcript(sid, max_segments=200)
            lines = [f"[{s['timestamp']}] {s['text']}" for s in data["segments"]]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": "\n".join(lines)}]},
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": f"Unsupported resource URI: {uri}"},
        }


def run_stdio_server() -> None:
    server = KotoNoteMCPServer()
    stdin = sys.stdin
    stdout = sys.stdout
    for raw_line in stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = server.handle_message(msg)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    run_stdio_server()
