from __future__ import annotations

import difflib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .config import DEFAULT_DATA_DIR
from .furigana import is_valid_ruby_for_plain
from .proofread_guard import GuardResult, evaluate_refinement_guard

log = logging.getLogger("kotonote.storage")


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", (name or "").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip(" ._")
    return cleaned or "日语课"


def build_lesson_title(
    lesson_num: Optional[int], topic: str, fallback_ts: Optional[float] = None
) -> str:
    t = (topic or "").strip()
    if lesson_num is not None and lesson_num > 0:
        return f"第{lesson_num}课 · {t}" if t else f"第{lesson_num}课"
    if t:
        return t
    ts = fallback_ts or time.time()
    return time.strftime("日语课 %Y-%m-%d %H:%M", time.localtime(ts))


def build_archive_folder_name(
    lesson_num: Optional[int], topic: str, title: str, created_at: float
) -> str:
    date_str = time.strftime("%Y-%m-%d", time.localtime(created_at or time.time()))
    parts: list[str] = []
    if lesson_num is not None and lesson_num > 0:
        parts.append(f"第{lesson_num:03d}课")
    clean_topic = sanitize_filename(topic) if (topic or "").strip() else ""
    if clean_topic:
        parts.append(clean_topic)
    elif not parts:
        parts.append(sanitize_filename(title))
    parts.append(date_str)
    return sanitize_filename("_".join(parts))


def parse_lesson_from_handout(handout_text: str) -> tuple[Optional[int], str]:
    """Extract lesson number & short title from OCR handout text such as '第1課 会話 「①出会い」'."""
    if not handout_text:
        return None, ""
    num: Optional[int] = None
    m = re.search(r"第\s*(\d{1,3})\s*[课課]", handout_text)
    if m:
        num = int(m.group(1))
    topic = ""
    qm = re.search(r"[「『](?:[①②③④⑤⑥⑦⑧⑨⑩\d\.\s]*)([^」』\n]{1,18})[」』]", handout_text)
    if qm:
        topic = qm.group(1).strip()
    return num, topic


def compute_session_audio_bytes(session_dir: Path) -> int:
    total = 0
    audio_dir = session_dir / "audio"
    if audio_dir.exists():
        for p in audio_dir.glob("*.wav"):
            try:
                total += p.stat().st_size
            except Exception:
                pass
    for extra in session_dir.glob("lecture_*.wav"):
        try:
            total += extra.stat().st_size
        except Exception:
            pass
    return total


def format_ts(sec: float) -> str:
    sec = max(0.0, float(sec))
    total = int(sec)
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


class SessionIndexDB:
    """Global index of all recorded class sessions."""

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self.data_dir = data_dir or DEFAULT_DATA_DIR
        self.sessions_root = self.data_dir / "sessions"
        self.sessions_root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "index.db"
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    lesson_num INTEGER DEFAULT NULL,
                    topic TEXT NOT NULL DEFAULT '',
                    dir_path TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    status TEXT NOT NULL,
                    duration_sec REAL DEFAULT 0,
                    segment_count INTEGER DEFAULT 0,
                    lookup_count INTEGER DEFAULT 0,
                    cloud_archive_path TEXT NOT NULL DEFAULT '',
                    local_audio_cleared INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
            migrations = [
                ("lesson_num", "ALTER TABLE sessions ADD COLUMN lesson_num INTEGER DEFAULT NULL"),
                ("topic", "ALTER TABLE sessions ADD COLUMN topic TEXT NOT NULL DEFAULT ''"),
                ("cloud_archive_path", "ALTER TABLE sessions ADD COLUMN cloud_archive_path TEXT NOT NULL DEFAULT ''"),
                ("local_audio_cleared", "ALTER TABLE sessions ADD COLUMN local_audio_cleared INTEGER NOT NULL DEFAULT 0"),
            ]
            for col_name, ddl in migrations:
                if col_name not in cols:
                    conn.execute(ddl)

    def _enrich(self, row: dict[str, Any]) -> dict[str, Any]:
        sdir = Path(row["dir_path"])
        audio_bytes = compute_session_audio_bytes(sdir) if sdir.exists() else 0
        row["audio_size_mb"] = round(audio_bytes / (1024 * 1024), 2)
        row["archive_folder_name"] = build_archive_folder_name(
            row.get("lesson_num"),
            row.get("topic", ""),
            row.get("title", ""),
            float(row.get("created_at") or time.time()),
        )
        return row

    def suggest_next_lesson(self, handout_text: str = "") -> dict[str, Any]:
        h_num, h_topic = parse_lesson_from_handout(handout_text)
        if h_num is not None:
            return {"lesson_num": h_num, "topic": h_topic, "source": "handout"}
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT lesson_num FROM sessions WHERE lesson_num IS NOT NULL ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        next_num = (int(row["lesson_num"]) + 1) if row and row["lesson_num"] else 1
        return {"lesson_num": next_num, "topic": h_topic, "source": "history"}

    def create_session(
        self,
        title: Optional[str] = None,
        *,
        lesson_num: Optional[int] = None,
        topic: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        short_id = uuid.uuid4().hex[:6]
        stamp = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(now))
        session_id = f"{stamp}_{short_id}"
        session_title = (title or "").strip() or build_lesson_title(lesson_num, topic, now)
        session_dir = self.sessions_root / session_id
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "audio").mkdir(parents=True, exist_ok=True)

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (id, title, lesson_num, topic, dir_path, created_at, updated_at, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (session_id, session_title, lesson_num, (topic or "").strip(), str(session_dir), now, now, "recording"),
            )
        return self.get_session(session_id)  # type: ignore

    def get_session(self, session_id: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            return self._enrich(dict(row)) if row else None

    def list_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._enrich(dict(r)) for r in rows]

    def update_meta(
        self,
        session_id: str,
        *,
        title: Optional[str] = None,
        lesson_num: Optional[int] = None,
        set_lesson_num: bool = False,
        topic: Optional[str] = None,
        status: Optional[str] = None,
        duration_sec: Optional[float] = None,
        segment_count: Optional[int] = None,
        lookup_count: Optional[int] = None,
        cloud_archive_path: Optional[str] = None,
        local_audio_cleared: Optional[bool] = None,
    ) -> None:
        fields: list[str] = ["updated_at = ?"]
        vals: list[Any] = [time.time()]
        if title is not None:
            fields.append("title = ?")
            vals.append(title)
        if set_lesson_num or lesson_num is not None:
            fields.append("lesson_num = ?")
            vals.append(lesson_num)
        if topic is not None:
            fields.append("topic = ?")
            vals.append(topic.strip())
        if status is not None:
            fields.append("status = ?")
            vals.append(status)
        if duration_sec is not None:
            fields.append("duration_sec = ?")
            vals.append(float(duration_sec))
        if segment_count is not None:
            fields.append("segment_count = ?")
            vals.append(int(segment_count))
        if lookup_count is not None:
            fields.append("lookup_count = ?")
            vals.append(int(lookup_count))
        if cloud_archive_path is not None:
            fields.append("cloud_archive_path = ?")
            vals.append(cloud_archive_path)
        if local_audio_cleared is not None:
            fields.append("local_audio_cleared = ?")
            vals.append(1 if local_audio_cleared else 0)
        vals.append(session_id)
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE sessions SET {', '.join(fields)} WHERE id = ?", vals)

    def delete_session(self, session_id: str) -> Optional[dict[str, Any]]:
        meta = self.get_session(session_id)
        if not meta:
            return None
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        return meta


class SessionStorage:
    """Per-session SQLite + human-readable Markdown/JSON mirror in session directory."""

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = Path(session_dir)
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.session_dir / "session.db"
        self.transcript_md_path = self.session_dir / "transcript.md"
        self.transcript_raw_md_path = self.session_dir / "transcript_raw.md"
        self.lookups_json_path = self.session_dir / "lookups.json"
        self.summary_md_path = self.session_dir / "summary.md"
        self.handout_txt_path = self.session_dir / "handout.txt"
        self.handout_terms_path = self.session_dir / "handout_terms.json"
        self._lock = threading.Lock()
        self._export_lock = threading.Lock()
        self._export_timer: Optional[threading.Timer] = None
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS segments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    start_sample INTEGER NOT NULL,
                    end_sample INTEGER NOT NULL,
                    start_sec REAL NOT NULL,
                    end_sec REAL NOT NULL,
                    text TEXT NOT NULL,
                    raw_text TEXT DEFAULT NULL,
                    ruby_text TEXT DEFAULT NULL,
                    refined_candidate TEXT DEFAULT NULL,
                    refined_ruby_candidate TEXT DEFAULT NULL,
                    refine_reason TEXT DEFAULT NULL,
                    edited_text TEXT DEFAULT NULL,
                    image_relpath TEXT DEFAULT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'final',
                    engine TEXT NOT NULL DEFAULT 'local_qwen3',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_segments_start ON segments(start_sample);

                CREATE TABLE IF NOT EXISTS draft_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    text TEXT NOT NULL DEFAULT '',
                    start_sample INTEGER NOT NULL DEFAULT 0,
                    end_sample INTEGER NOT NULL DEFAULT 0,
                    start_sec REAL NOT NULL DEFAULT 0,
                    end_sec REAL NOT NULL DEFAULT 0,
                    processed_sample INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0
                );
                INSERT OR IGNORE INTO draft_state (id) VALUES (1);

                CREATE TABLE IF NOT EXISTS gaps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    start_sample INTEGER NOT NULL,
                    end_sample INTEGER NOT NULL,
                    start_sec REAL NOT NULL,
                    end_sec REAL NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS coverage (
                    start_sample INTEGER PRIMARY KEY,
                    end_sample INTEGER NOT NULL,
                    outcome TEXT NOT NULL DEFAULT 'text',
                    segment_id INTEGER DEFAULT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at_sec REAL NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_at ON events(at_sec);

                CREATE TABLE IF NOT EXISTS ai_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT 'agy',
                    model TEXT NOT NULL DEFAULT '',
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    thinking_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    duration_sec REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ai_usage_task ON ai_usage(task);

                CREATE TABLE IF NOT EXISTS lookups (
                    id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    segment_id INTEGER DEFAULT NULL,
                    timestamp_sec REAL NOT NULL,
                    selected_text TEXT NOT NULL,
                    sentence_text TEXT NOT NULL,
                    action TEXT NOT NULL,
                    question TEXT NOT NULL,
                    context_before TEXT NOT NULL DEFAULT '[]',
                    context_after TEXT NOT NULL DEFAULT '[]',
                    answer_md TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    provider TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    error_msg TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS summaries (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    start_sec REAL NOT NULL,
                    end_sec REAL NOT NULL,
                    markdown TEXT NOT NULL DEFAULT '',
                    missing_ranges_json TEXT NOT NULL DEFAULT '[]',
                    chunk_cache_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'running',
                    provider TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    error_msg TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            # Safe schema migration for existing sessions
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(segments)").fetchall()}
            if "raw_text" not in cols:
                conn.execute("ALTER TABLE segments ADD COLUMN raw_text TEXT DEFAULT NULL")
            if "ruby_text" not in cols:
                conn.execute("ALTER TABLE segments ADD COLUMN ruby_text TEXT DEFAULT NULL")
            if "refined_candidate" not in cols:
                conn.execute("ALTER TABLE segments ADD COLUMN refined_candidate TEXT DEFAULT NULL")
            if "refined_ruby_candidate" not in cols:
                conn.execute("ALTER TABLE segments ADD COLUMN refined_ruby_candidate TEXT DEFAULT NULL")
            if "refine_reason" not in cols:
                conn.execute("ALTER TABLE segments ADD COLUMN refine_reason TEXT DEFAULT NULL")
            if "image_relpath" not in cols:
                conn.execute("ALTER TABLE segments ADD COLUMN image_relpath TEXT DEFAULT NULL")
            if "version" not in cols:
                conn.execute("ALTER TABLE segments ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
            if "user_locked" not in cols:
                conn.execute("ALTER TABLE segments ADD COLUMN user_locked INTEGER NOT NULL DEFAULT 0")
            dcols = {r["name"] for r in conn.execute("PRAGMA table_info(draft_state)").fetchall()}
            if "resume_sample" not in dcols:
                conn.execute("ALTER TABLE draft_state ADD COLUMN resume_sample INTEGER NOT NULL DEFAULT 0")
            if "held_tail" not in dcols:
                conn.execute("ALTER TABLE draft_state ADD COLUMN held_tail TEXT NOT NULL DEFAULT ''")
            lcols = {r["name"] for r in conn.execute("PRAGMA table_info(lookups)").fetchall()}
            if "segment_version" not in lcols:
                conn.execute("ALTER TABLE lookups ADD COLUMN segment_version INTEGER NOT NULL DEFAULT 1")

    # --- Segments ---

    def add_segment(
        self,
        *,
        start_sample: int,
        end_sample: int,
        start_sec: float,
        end_sec: float,
        text: str,
        ruby_text: Optional[str] = None,
        engine: str = "local_qwen3",
        status: str = "final",
        image_relpath: Optional[str] = None,
    ) -> dict[str, Any]:
        now = time.time()
        valid_ruby = ruby_text if (ruby_text and is_valid_ruby_for_plain(ruby_text, text)) else None
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO segments (
                    start_sample, end_sample, start_sec, end_sec, text, raw_text, ruby_text,
                    image_relpath, version, status, engine, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (start_sample, end_sample, start_sec, end_sec, text, text, valid_ruby, image_relpath, status, engine, now),
            )
            seg_id = cur.lastrowid
            if end_sample > start_sample and not image_relpath:
                conn.execute(
                    "INSERT OR REPLACE INTO coverage (start_sample, end_sample, outcome, segment_id) VALUES (?, ?, 'text', ?)",
                    (start_sample, end_sample, seg_id),
                )
            row = conn.execute("SELECT * FROM segments WHERE id = ?", (seg_id,)).fetchone()
            seg = dict(row)
        try:
            self.schedule_sync_transcript_md()
        except OSError:
            # The line is safe in the database; an error here would make the caller add it twice
            log.exception("could not update transcript.md")
        return seg

    def record_silence_coverage(self, start_sample: int, end_sample: int) -> None:
        if end_sample <= start_sample:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO coverage (start_sample, end_sample, outcome, segment_id) VALUES (?, ?, 'silence', NULL)",
                (int(start_sample), int(end_sample)),
            )

    def add_event(self, at_sec: float, kind: str, text: str) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO events (at_sec, kind, text, created_at) VALUES (?, ?, ?, ?)",
                (max(0.0, float(at_sec)), str(kind), str(text).strip(), now),
            )
            row = conn.execute("SELECT * FROM events WHERE id = ?", (cur.lastrowid,)).fetchone()
            ev = dict(row)
        try:
            self.schedule_sync_transcript_md()
        except OSError:
            pass
        return ev

    def list_events(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY at_sec ASC, id ASC").fetchall()
            return [dict(r) for r in rows]

    def record_ai_usage(
        self,
        *,
        task: str,
        provider: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        thinking_tokens: int = 0,
        cache_read_tokens: int = 0,
        total_tokens: int = 0,
        duration_sec: float = 0.0,
    ) -> dict[str, Any]:
        in_t = max(0, int(input_tokens))
        out_t = max(0, int(output_tokens))
        think_t = max(0, int(thinking_tokens))
        cache_t = max(0, int(cache_read_tokens))
        tot_t = max(in_t + out_t, int(total_tokens))
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ai_usage (
                    task, provider, model, input_tokens, output_tokens, thinking_tokens,
                    cache_read_tokens, total_tokens, duration_sec, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(task),
                    str(provider or "agy"),
                    str(model or ""),
                    in_t,
                    out_t,
                    think_t,
                    cache_t,
                    tot_t,
                    max(0.0, float(duration_sec)),
                    now,
                ),
            )
        return self.get_ai_usage_summary()

    def get_ai_usage_summary(self) -> dict[str, Any]:
        tasks = ("proofread", "reproofread", "lookup", "summary")
        by_task: dict[str, dict[str, Any]] = {
            t: {
                "calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "thinking_tokens": 0,
                "cache_read_tokens": 0,
                "total_tokens": 0,
                "duration_sec": 0.0,
                "last_model": "",
            }
            for t in tasks
        }
        totals = {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "cache_read_tokens": 0,
            "total_tokens": 0,
            "duration_sec": 0.0,
        }
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT task, COUNT(*) AS calls,
                       SUM(input_tokens) AS in_t,
                       SUM(output_tokens) AS out_t,
                       SUM(thinking_tokens) AS think_t,
                       SUM(cache_read_tokens) AS cache_t,
                       SUM(total_tokens) AS tot_t,
                       SUM(duration_sec) AS dur_s
                FROM ai_usage
                GROUP BY task
                """
            ).fetchall()
            last_models = conn.execute(
                """
                SELECT u.task, u.model
                FROM ai_usage u
                INNER JOIN (SELECT task, MAX(id) AS max_id FROM ai_usage GROUP BY task) m
                ON u.id = m.max_id
                """
            ).fetchall()
        lm_map = {str(r["task"]): str(r["model"] or "") for r in last_models}
        for r in rows:
            t = str(r["task"])
            slot = by_task.setdefault(
                t,
                {
                    "calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "thinking_tokens": 0,
                    "cache_read_tokens": 0,
                    "total_tokens": 0,
                    "duration_sec": 0.0,
                    "last_model": "",
                },
            )
            c = int(r["calls"] or 0)
            in_t = int(r["in_t"] or 0)
            out_t = int(r["out_t"] or 0)
            think_t = int(r["think_t"] or 0)
            cache_t = int(r["cache_t"] or 0)
            tot_t = int(r["tot_t"] or 0)
            dur_s = round(float(r["dur_s"] or 0.0), 2)
            slot.update(
                {
                    "calls": c,
                    "input_tokens": in_t,
                    "output_tokens": out_t,
                    "thinking_tokens": think_t,
                    "cache_read_tokens": cache_t,
                    "total_tokens": tot_t,
                    "duration_sec": dur_s,
                    "last_model": lm_map.get(t, ""),
                }
            )
            totals["calls"] += c
            totals["input_tokens"] += in_t
            totals["output_tokens"] += out_t
            totals["thinking_tokens"] += think_t
            totals["cache_read_tokens"] += cache_t
            totals["total_tokens"] += tot_t
            totals["duration_sec"] = round(totals["duration_sec"] + dur_s, 2)

        denom = totals["input_tokens"] + totals["cache_read_tokens"]
        cache_hit_rate = round((totals["cache_read_tokens"] / denom) * 100.0, 1) if denom > 0 else 0.0
        return {
            "totals": {**totals, "cache_hit_rate": cache_hit_rate},
            "by_task": by_task,
        }

    def edit_segment(
        self,
        segment_id: int,
        edited_text: str,
        ruby_text: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        cleaned = edited_text.strip()
        valid_ruby = ruby_text if (ruby_text and is_valid_ruby_for_plain(ruby_text, cleaned)) else None
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE segments
                SET edited_text = ?, ruby_text = ?, refined_candidate = NULL,
                    refined_ruby_candidate = NULL, refine_reason = NULL, user_locked = 1,
                    version = COALESCE(version, 1) + 1,
                    status = CASE WHEN status = 'refine_conflict' THEN 'final' ELSE status END
                WHERE id = ?
                """,
                (cleaned, valid_ruby, segment_id),
            )
            row = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
            seg = dict(row) if row else None
        if seg:
            self.schedule_sync_transcript_md()
        return seg

    def refine_segment(
        self,
        segment_id: int,
        refined_text: str,
        *,
        ruby_text: Optional[str] = None,
        prev_text: str = "",
        next_text: str = "",
        handout_terms: Sequence[str] = (),
        furigana_fn: Optional[Callable[[str], str]] = None,
        allow_locked: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Apply AI batch correction + contextual furigana under the 4-layer Japanese safety guard."""
        cleaned = (refined_text or "").strip()
        if not cleaned:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
            if not row:
                return None
            if not allow_locked and row["edited_text"]:
                # Manual student edits always win during automatic background proofreading
                return None
            if not allow_locked and row["user_locked"]:
                # The user already decided on this wording; only its furigana may still improve
                orig = (row["text"] or "").strip()
                if cleaned != orig:
                    return None
                guard = GuardResult("noop")
            else:
                orig = (row["edited_text"] or row["text"] or "").strip() if allow_locked else (row["raw_text"] or row["text"] or "").strip()
                guard = evaluate_refinement_guard(
                    orig, cleaned, prev_text=prev_text, next_text=next_text, handout_terms=handout_terms
                )
                # When user explicitly clicked re-proofread on an already-locked/edited line, show as pending confirmation instead of overwriting silently
                if allow_locked and (row["edited_text"] or row["user_locked"]) and guard.decision == "auto_apply":
                    guard = GuardResult("pending_confirm", "手动重改建议，请确认是否采纳")

            if guard.decision == "noop":
                # Text unchanged — still upgrade contextual furigana if valid for orig!
                if ruby_text and is_valid_ruby_for_plain(ruby_text, orig) and ruby_text != (row["ruby_text"] or ""):
                    conn.execute(
                        "UPDATE segments SET ruby_text = ? WHERE id = ?",
                        (ruby_text, segment_id),
                    )
                    updated = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
                    return dict(updated) if updated else None
                return None

            if guard.decision == "pending_confirm":
                cand_ruby = ruby_text if (ruby_text and is_valid_ruby_for_plain(ruby_text, cleaned)) else None
                if not cand_ruby and furigana_fn:
                    cand_ruby = furigana_fn(cleaned)
                conn.execute(
                    """
                    UPDATE segments
                    SET raw_text = COALESCE(raw_text, ?), refined_candidate = ?, refined_ruby_candidate = ?,
                        refine_reason = ?, status = 'refine_conflict'
                    WHERE id = ?
                    """,
                    (orig, cleaned, cand_ruby, guard.reason, segment_id),
                )
            else:
                # auto_apply: same-sounding Chinese typo fix, applied to the original line
                cleaned = guard.text or cleaned
                new_ruby = ruby_text if (ruby_text and is_valid_ruby_for_plain(ruby_text, cleaned)) else None
                if not new_ruby and furigana_fn:
                    new_ruby = furigana_fn(cleaned)
                conn.execute(
                    """
                    UPDATE segments
                    SET raw_text = COALESCE(raw_text, ?), text = ?, ruby_text = ?, refined_candidate = NULL,
                        refined_ruby_candidate = NULL, refine_reason = ?,
                        version = COALESCE(version, 1) + 1, status = 'refined'
                    WHERE id = ?
                    """,
                    (orig, cleaned, new_ruby, guard.reason, segment_id),
                )
            updated = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
            seg = dict(updated) if updated else None
        if seg and seg.get("status") == "refined":
            self.schedule_sync_transcript_md()
        return seg

    def resolve_segment_refinement(
        self,
        segment_id: int,
        action: str,
        *,
        furigana_fn: Optional[Callable[[str], str]] = None,
    ) -> Optional[dict[str, Any]]:
        """Allow user to 'accept' a pending suggestion, 'dismiss' it, or 'revert' back to raw local ASR text."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
            if not row:
                return None
            if action == "accept" and row["refined_candidate"]:
                cand = row["refined_candidate"]
                cand_ruby = row["refined_ruby_candidate"]
                if not (cand_ruby and is_valid_ruby_for_plain(cand_ruby, cand)):
                    cand_ruby = furigana_fn(cand) if furigana_fn else None
                conn.execute(
                    """
                    UPDATE segments
                    SET text = ?, ruby_text = ?, edited_text = NULL, refined_candidate = NULL,
                        refined_ruby_candidate = NULL, refine_reason = NULL,
                        version = COALESCE(version, 1) + 1, status = 'refined', user_locked = 1
                    WHERE id = ?
                    """,
                    (cand, cand_ruby, segment_id),
                )
            elif action == "dismiss":
                conn.execute(
                    """
                    UPDATE segments
                    SET refined_candidate = NULL, refined_ruby_candidate = NULL,
                        refine_reason = NULL, status = 'final', user_locked = 1
                    WHERE id = ?
                    """,
                    (segment_id,),
                )
            elif action == "revert":
                raw = row["raw_text"] or row["text"]
                raw_ruby = furigana_fn(raw) if furigana_fn else None
                conn.execute(
                    """
                    UPDATE segments
                    SET text = ?, ruby_text = ?, refined_candidate = NULL,
                        refined_ruby_candidate = NULL, refine_reason = NULL,
                        edited_text = NULL, version = COALESCE(version, 1) + 1, status = 'final',
                        user_locked = 1
                    WHERE id = ?
                    """,
                    (raw, raw_ruby, segment_id),
                )
            updated = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
            seg = dict(updated) if updated else None
        if seg:
            self.schedule_sync_transcript_md()
        return seg

    def get_proofread_counts(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            auto_n = conn.execute("SELECT COUNT(*) FROM segments WHERE status = 'refined'").fetchone()[0]
            pend_n = conn.execute("SELECT COUNT(*) FROM segments WHERE status = 'refine_conflict'").fetchone()[0]
            return {"auto_applied": int(auto_n), "pending_confirm": int(pend_n)}

    def get_segment(self, segment_id: int) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _join_sentence_texts(prev_text: str, cur_text: str) -> str:
        a = (prev_text or "").strip()
        b = (cur_text or "").strip()
        if not a:
            return b
        if not b:
            return a
        # Convert an awkward mid-thought period (e.g. "...的时候呢。") into a comma when joining
        if re.search(
            r"(的时候呢|的时候|时候呢|的话呢|的话|当中|里面|来说|就是|比如|例如|但是|可是|而且|并且|因为|如果|虽然|或者|呢|啊|的|叫|像|设)。$",
            a,
        ):
            a = a[:-1] + "，"
        elif a.endswith("。") and len(a) <= 18 and not b[0] in ("「", "『", "“"):
            a = a[:-1] + "，"
        return (a + b).strip()

    def merge_segments(
        self,
        prev_id: int,
        cur_id: int,
        *,
        merged_text: Optional[str] = None,
        merged_ruby: Optional[str] = None,
        is_manual: bool = False,
        furigana_fn: Optional[Callable[[str], str]] = None,
    ) -> Optional[dict[str, Any]]:
        """Merge two adjacent text segments into `prev_id`, extending timestamps and migrating lookups."""
        if prev_id == cur_id:
            return None
        with self._lock, self._connect() as conn:
            prev_row = conn.execute("SELECT * FROM segments WHERE id = ?", (prev_id,)).fetchone()
            cur_row = conn.execute("SELECT * FROM segments WHERE id = ?", (cur_id,)).fetchone()
            if not prev_row or not cur_row:
                return None
            if prev_row["image_relpath"] or cur_row["image_relpath"]:
                return None

            prev_txt = (prev_row["edited_text"] or prev_row["text"] or "").strip()
            cur_txt = (cur_row["edited_text"] or cur_row["text"] or "").strip()
            final_txt = (merged_text or "").strip() or self._join_sentence_texts(prev_txt, cur_txt)
            raw_joined = ((prev_row["raw_text"] or prev_row["text"] or "").strip() + (cur_row["raw_text"] or cur_row["text"] or "").strip()).strip()

            valid_ruby = merged_ruby if (merged_ruby and is_valid_ruby_for_plain(merged_ruby, final_txt)) else None
            if not valid_ruby and furigana_fn:
                valid_ruby = furigana_fn(final_txt)

            new_end_sample = max(int(prev_row["end_sample"]), int(cur_row["end_sample"]))
            new_end_sec = max(float(prev_row["end_sec"]), float(cur_row["end_sec"]))
            new_edited = final_txt if (is_manual or prev_row["edited_text"] or cur_row["edited_text"]) else None
            new_status = "final" if is_manual else ("refined" if prev_row["status"] == "refined" or cur_row["status"] == "refined" else prev_row["status"])

            conn.execute(
                """
                UPDATE segments
                SET end_sample = ?, end_sec = ?, text = ?, raw_text = ?, ruby_text = ?,
                    edited_text = ?, refined_candidate = NULL, refined_ruby_candidate = NULL,
                    refine_reason = NULL, user_locked = CASE WHEN ? THEN 1 ELSE COALESCE(user_locked, 0) END,
                    version = COALESCE(version, 1) + 1, status = ?
                WHERE id = ?
                """,
                (
                    new_end_sample,
                    new_end_sec,
                    final_txt,
                    raw_joined,
                    valid_ruby,
                    new_edited,
                    1 if is_manual else 0,
                    new_status,
                    prev_id,
                ),
            )
            # Migrate any lookups pointing to removed cur_id so references stay intact
            conn.execute("UPDATE lookups SET segment_id = ? WHERE segment_id = ?", (prev_id, cur_id))
            conn.execute("DELETE FROM segments WHERE id = ?", (cur_id,))
            updated = conn.execute("SELECT * FROM segments WHERE id = ?", (prev_id,)).fetchone()
            kept = dict(updated) if updated else None
        if kept:
            self.schedule_sync_transcript_md()
        return kept

    def split_segment(
        self,
        segment_id: int,
        *,
        split_index: Optional[int] = None,
        explicit_parts: Optional[list[str]] = None,
        is_manual: bool = False,
        furigana_fn: Optional[Callable[[str], str]] = None,
    ) -> Optional[list[dict[str, Any]]]:
        """Split one text segment into 2+ natural sentences with proportional timestamps."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
            if not row or row["image_relpath"]:
                return None
            cur_txt = (row["edited_text"] or row["text"] or "").strip()
            if len(cur_txt) < 2:
                return None

            parts: list[str] = []
            if explicit_parts and len(explicit_parts) >= 2:
                parts = [p.strip() for p in explicit_parts if p and p.strip()]
            elif split_index is not None:
                idx = int(split_index)
                if idx <= 0 or idx >= len(cur_txt):
                    return None
                left = cur_txt[:idx].strip()
                right = cur_txt[idx:].strip()
                if left and right:
                    parts = [left, right]
            if len(parts) < 2:
                return None

            s_start = int(row["start_sample"])
            s_end = max(s_start + len(parts), int(row["end_sample"]))
            t_start = float(row["start_sec"])
            t_end = max(t_start + 0.1, float(row["end_sec"]))
            total_chars = sum(max(1, len(p)) for p in parts)
            span_s = s_end - s_start
            span_t = t_end - t_start

            created_rows: list[dict[str, Any]] = []
            acc = 0
            now = time.time()
            for i, part_txt in enumerate(parts):
                p_s0 = s_start + int(span_s * (acc / total_chars))
                p_t0 = t_start + span_t * (acc / total_chars)
                acc += max(1, len(part_txt))
                p_s1 = s_end if i == len(parts) - 1 else max(p_s0 + 1, s_start + int(span_s * (acc / total_chars)))
                p_t1 = t_end if i == len(parts) - 1 else max(p_t0 + 0.05, t_start + span_t * (acc / total_chars))
                # Ensure strictly monotonic start_sample across split pieces so ORDER BY start_sample ASC keeps exact order
                if i > 0 and p_s0 <= int(created_rows[-1]["start_sample"]):
                    p_s0 = int(created_rows[-1]["start_sample"]) + 1
                    p_s1 = max(p_s1, p_s0 + 1)

                ruby = furigana_fn(part_txt) if furigana_fn else None
                valid_ruby = ruby if (ruby and is_valid_ruby_for_plain(ruby, part_txt)) else None
                edited_val = part_txt if (is_manual or row["edited_text"]) else None

                if i == 0:
                    conn.execute(
                        """
                        UPDATE segments
                        SET end_sample = ?, end_sec = ?, text = ?, raw_text = ?, ruby_text = ?,
                            edited_text = ?, refined_candidate = NULL, refined_ruby_candidate = NULL,
                            refine_reason = NULL, user_locked = CASE WHEN ? THEN 1 ELSE COALESCE(user_locked, 0) END,
                            version = COALESCE(version, 1) + 1, status = ?
                        WHERE id = ?
                        """,
                        (
                            p_s1,
                            p_t1,
                            part_txt,
                            part_txt,
                            valid_ruby,
                            edited_val,
                            1 if is_manual else 0,
                            "final" if is_manual else row["status"],
                            segment_id,
                        ),
                    )
                    r0 = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
                    created_rows.append(dict(r0))
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO segments (
                            start_sample, end_sample, start_sec, end_sec, text, raw_text, ruby_text,
                            edited_text, image_relpath, user_locked, version, status, engine, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 1, ?, ?, ?)
                        """,
                        (
                            p_s0,
                            p_s1,
                            p_t0,
                            p_t1,
                            part_txt,
                            part_txt,
                            valid_ruby,
                            edited_val,
                            1 if is_manual else 0,
                            "final" if is_manual else row["status"],
                            row["engine"],
                            now,
                        ),
                    )
                    rn = conn.execute("SELECT * FROM segments WHERE id = ?", (cur.lastrowid,)).fetchone()
                    created_rows.append(dict(rn))
        self.schedule_sync_transcript_md()
        return created_rows

    def get_handout(self) -> dict[str, Any]:
        text = ""
        terms: list[str] = []
        if self.handout_txt_path.exists():
            try:
                text = self.handout_txt_path.read_text(encoding="utf-8")
            except Exception:
                pass
        if self.handout_terms_path.exists():
            try:
                terms = json.loads(self.handout_terms_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"text": text, "terms": terms}

    def save_handout(self, text: str, terms: list[str]) -> dict[str, Any]:
        tmp_t = self.handout_txt_path.with_suffix(".txt.tmp")
        tmp_t.write_text(text.strip(), encoding="utf-8")
        os.replace(tmp_t, self.handout_txt_path)
        tmp_j = self.handout_terms_path.with_suffix(".json.tmp")
        tmp_j.write_text(json.dumps(terms, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_j, self.handout_terms_path)
        return {"text": text.strip(), "terms": terms}

    def get_segments(self, offset: int = 0, limit: int = 20000) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM segments ORDER BY start_sample ASC, id ASC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_segment_count(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM segments").fetchone()
            return int(row["c"]) if row else 0

    def get_context_around(
        self,
        *,
        segment_id: Optional[int],
        timestamp_sec: float,
        before: int = 12,
        after: int = 6,
        scope: str = "standard",
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        segs = self.get_segments()
        if not segs:
            return [], []

        scope = (scope or "standard").strip().lower()
        if scope == "all":
            # Full lecture up to a safe character budget (~10000 chars, favoring recent/surrounding context)
            budget = 10000
            picked: list[dict[str, Any]] = []
            total_c = 0
            for s in reversed(segs):
                t = s.get("edited_text") or s.get("text") or ""
                if total_c + len(t) > budget and picked:
                    break
                picked.append(s)
                total_c += len(t)
            picked.reverse()
            return picked, []

        idx = -1
        if segment_id is not None:
            for i, s in enumerate(segs):
                if s["id"] == segment_id:
                    idx = i
                    break
        if idx < 0:
            best_i = len(segs) - 1
            best_diff = 1e18
            for i, s in enumerate(segs):
                d = abs(float(s["start_sec"]) - float(timestamp_sec))
                if d < best_diff:
                    best_diff = d
                    best_i = i
            idx = best_i

        anchor_sec = float(segs[idx].get("start_sec", timestamp_sec))
        if scope == "compact":
            n_before, n_after, min_before_sec, max_chars = 5, 4, 60.0, 1200
        elif scope == "wide":
            n_before, n_after, min_before_sec, max_chars = 30, 12, 360.0, 5000
        else:  # standard
            n_before, n_after, min_before_sec, max_chars = max(12, before), max(6, after), 180.0, 2800

        # Gather before-context: satisfy at least n_before sentences OR min_before_sec time span within char budget
        ctx_before: list[dict[str, Any]] = []
        used_chars = 0
        for i in range(idx - 1, -1, -1):
            s = segs[i]
            t = s.get("edited_text") or s.get("text") or ""
            age_sec = anchor_sec - float(s.get("start_sec", 0.0))
            if len(ctx_before) >= n_before and age_sec > min_before_sec:
                break
            if used_chars + len(t) > max_chars and len(ctx_before) >= 4:
                break
            ctx_before.append(s)
            used_chars += len(t)
        ctx_before.reverse()

        ctx_after: list[dict[str, Any]] = []
        after_chars = 0
        for i in range(idx + 1, min(len(segs), idx + 1 + n_after)):
            s = segs[i]
            t = s.get("edited_text") or s.get("text") or ""
            if after_chars + len(t) > max_chars // 2 and ctx_after:
                break
            ctx_after.append(s)
            after_chars += len(t)

        return ctx_before, ctx_after

    def schedule_sync_transcript_md(self, delay_sec: float = 2.5) -> None:
        """Debounced Markdown mirror sync: instant for small sessions, 2.5s coalesced for long 4-hour lectures."""
        if self.get_segment_count() <= 80:
            self.sync_transcript_md()
            return
        with self._export_lock:
            if self._export_timer is not None and self._export_timer.is_alive():
                return

            def _run() -> None:
                try:
                    self.sync_transcript_md()
                except Exception:
                    log.exception("debounced transcript.md export failed")

            t = threading.Timer(delay_sec, _run)
            t.daemon = True
            self._export_timer = t
            t.start()

    def sync_transcript_md(self) -> None:
        with self._export_lock:
            if self._export_timer is not None:
                self._export_timer.cancel()
                self._export_timer = None
        segs = self.get_segments()
        events = self.list_events()
        timeline: list[tuple[float, int, str, str]] = []
        for s in segs:
            txt = (s.get("edited_text") or s.get("text") or "").strip()
            raw_txt = (s.get("raw_text") or s.get("text") or "").strip()
            img_rel = s.get("image_relpath")
            ts = format_ts(s["start_sec"])
            if img_rel:
                a_line = f"- `{ts}` 📷 **板书/PPT 截图**：{txt or '（已附原图）'}\n  ![板书 {ts}]({img_rel})"
                r_line = f"- `{ts}` 📷 **板书/PPT 截图**：{raw_txt or '（已附原图）'}"
                timeline.append((float(s["start_sec"]), 0, a_line, r_line))
                continue
            tag = " *(补转)*" if s.get("status") == "backfilled" else ""
            a_line = f"- `{ts}` {txt}{tag}" if txt else ""
            r_line = f"- `{ts}` {raw_txt}{tag}" if raw_txt else ""
            if a_line or r_line:
                timeline.append((float(s["start_sec"]), 0, a_line, r_line))
        for ev in events:
            ts = format_ts(ev["at_sec"])
            line = f"- `{ts}` —— {ev['text']} ——"
            timeline.append((float(ev["at_sec"]), 1, line, line))
        timeline.sort(key=lambda x: (x[0], x[1]))

        adopted_lines = ["# 日语课堂实时逐字稿（当前采用版）\n"]
        raw_lines = ["# 日语课堂原始逐字稿（本地识别原文留底）\n"]
        for _, _, a_line, r_line in timeline:
            if a_line:
                adopted_lines.append(a_line)
            if r_line:
                raw_lines.append(r_line)
        tmp = self.transcript_md_path.with_suffix(".md.tmp")
        tmp.write_text("\n".join(adopted_lines) + "\n", encoding="utf-8")
        os.replace(tmp, self.transcript_md_path)

        tmp_raw = self.transcript_raw_md_path.with_suffix(".md.tmp")
        tmp_raw.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
        os.replace(tmp_raw, self.transcript_raw_md_path)

    # --- Draft & Cursor ---

    def set_draft(
        self,
        *,
        text: str,
        start_sample: int,
        end_sample: int,
        start_sec: float,
        end_sec: float,
        processed_sample: int,
        resume_sample: Optional[int] = None,
        held_tail: Optional[tuple[int, int, str]] = None,
    ) -> None:
        """After a crash, commit held_tail and continue at resume_sample: nothing is lost or repeated."""
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE draft_state
                SET text = ?, start_sample = ?, end_sample = ?, start_sec = ?, end_sec = ?,
                    processed_sample = ?, resume_sample = ?, held_tail = ?, updated_at = ?
                WHERE id = 1
                """,
                (
                    text, start_sample, end_sample, start_sec, end_sec, processed_sample,
                    processed_sample if resume_sample is None else resume_sample,
                    json.dumps(held_tail, ensure_ascii=False) if held_tail else "", time.time(),
                ),
            )

    def get_resume_point(self) -> tuple[int, Optional[tuple[int, int, str]]]:
        draft = self.get_draft()
        tail = json.loads(draft["held_tail"]) if draft.get("held_tail") else None
        return int(draft.get("resume_sample") or 0), tuple(tail) if tail else None

    def get_draft(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM draft_state WHERE id = 1").fetchone()
            return dict(row) if row else {}

    # --- Gaps (for ASR crash recovery & backfill) ---

    def add_gap(self, start_sample: int, end_sample: int, start_sec: float, end_sec: float, reason: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO gaps (start_sample, end_sample, start_sec, end_sec, reason, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (start_sample, end_sample, start_sec, end_sec, reason, time.time()),
            )
            row = conn.execute("SELECT * FROM gaps WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def list_gaps(self, only_pending: bool = False) -> list[dict[str, Any]]:
        q = "SELECT * FROM gaps"
        if only_pending:
            q += " WHERE status = 'pending'"
        q += " ORDER BY start_sample ASC"
        with self._lock, self._connect() as conn:
            return [dict(r) for r in conn.execute(q).fetchall()]

    def shrink_gap(self, gap_id: int, start_sample: int, start_sec: float) -> None:
        """Record progress, so an interrupted backfill neither repeats nor loses text."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE gaps SET start_sample = ?, start_sec = ? WHERE id = ?", (start_sample, start_sec, gap_id)
            )

    def mark_gap(self, gap_id: int, status: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE gaps SET status = ? WHERE id = ?", (status, gap_id))

    # --- Lookups (疑难词句本) ---

    def create_lookup(
        self,
        *,
        segment_id: Optional[int],
        timestamp_sec: float,
        selected_text: str,
        sentence_text: str,
        action: str,
        question: str,
        context_before: list[dict[str, Any]],
        context_after: list[dict[str, Any]],
        provider: str,
        model: str,
    ) -> dict[str, Any]:
        lookup_id = uuid.uuid4().hex[:12]
        now = time.time()
        with self._lock, self._connect() as conn:
            seg_ver = 1
            if segment_id is not None:
                srow = conn.execute("SELECT version FROM segments WHERE id = ?", (segment_id,)).fetchone()
                if srow and srow["version"]:
                    seg_ver = int(srow["version"])
            conn.execute(
                """
                INSERT INTO lookups (
                    id, created_at, segment_id, segment_version, timestamp_sec, selected_text, sentence_text,
                    action, question, context_before, context_after, answer_md, status, provider, model
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'pending', ?, ?)
                """,
                (
                    lookup_id,
                    now,
                    segment_id,
                    seg_ver,
                    timestamp_sec,
                    selected_text,
                    sentence_text,
                    action,
                    question,
                    json.dumps(context_before, ensure_ascii=False),
                    json.dumps(context_after, ensure_ascii=False),
                    provider,
                    model,
                ),
            )
            row = conn.execute("SELECT * FROM lookups WHERE id = ?", (lookup_id,)).fetchone()
            item = self._decode_lookup(dict(row))
        self.sync_lookups_json()
        return item

    def update_lookup(
        self,
        lookup_id: str,
        *,
        answer_md: Optional[str] = None,
        status: Optional[str] = None,
        error_msg: Optional[str] = None,
        sentence_text: Optional[str] = None,
        context_before: Optional[list[dict[str, Any]]] = None,
        context_after: Optional[list[dict[str, Any]]] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        fields: list[str] = []
        vals: list[Any] = []
        if answer_md is not None:
            fields.append("answer_md = ?")
            vals.append(answer_md)
        if status is not None:
            fields.append("status = ?")
            vals.append(status)
        if error_msg is not None:
            fields.append("error_msg = ?")
            vals.append(error_msg)
        if sentence_text is not None:
            fields.append("sentence_text = ?")
            vals.append(sentence_text)
        if context_before is not None:
            fields.append("context_before = ?")
            vals.append(json.dumps(context_before, ensure_ascii=False))
        if context_after is not None:
            fields.append("context_after = ?")
            vals.append(json.dumps(context_after, ensure_ascii=False))
        if provider is not None:
            fields.append("provider = ?")
            vals.append(provider)
        if model is not None:
            fields.append("model = ?")
            vals.append(model)
        if not fields:
            return self.get_lookup(lookup_id)
        vals.append(lookup_id)
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE lookups SET {', '.join(fields)} WHERE id = ?", vals)
            row = conn.execute("SELECT * FROM lookups WHERE id = ?", (lookup_id,)).fetchone()
            item = self._decode_lookup(dict(row)) if row else None
        if status in ("done", "error") or sentence_text is not None:
            self.sync_lookups_json()
        return item

    def get_lookup(self, lookup_id: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM lookups WHERE id = ?", (lookup_id,)).fetchone()
            return self._decode_lookup(dict(row)) if row else None

    def list_lookups(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM lookups ORDER BY created_at DESC").fetchall()
            return [self._decode_lookup(dict(r)) for r in rows]

    @staticmethod
    def _decode_lookup(row: dict[str, Any]) -> dict[str, Any]:
        for k in ("context_before", "context_after"):
            try:
                row[k] = json.loads(row.get(k) or "[]")
            except Exception:
                row[k] = []
        return row

    def sync_lookups_json(self) -> None:
        items = self.list_lookups()
        tmp = self.lookups_json_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.lookups_json_path)

    # --- Summaries ---

    def create_summary(
        self,
        *,
        kind: str,
        start_sec: float,
        end_sec: float,
        missing_ranges: list[dict[str, Any]],
        provider: str,
        model: str,
    ) -> dict[str, Any]:
        sid = uuid.uuid4().hex[:12]
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO summaries (
                    id, kind, start_sec, end_sec, markdown, missing_ranges_json,
                    chunk_cache_json, status, provider, model, created_at, updated_at
                ) VALUES (?, ?, ?, ?, '', ?, '{}', 'running', ?, ?, ?, ?)
                """,
                (
                    sid,
                    kind,
                    start_sec,
                    end_sec,
                    json.dumps(missing_ranges, ensure_ascii=False),
                    provider,
                    model,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM summaries WHERE id = ?", (sid,)).fetchone()
            return self._decode_summary(dict(row))

    def update_summary(
        self,
        summary_id: str,
        *,
        markdown: Optional[str] = None,
        status: Optional[str] = None,
        error_msg: Optional[str] = None,
        chunk_cache: Optional[dict[str, str]] = None,
    ) -> Optional[dict[str, Any]]:
        fields = ["updated_at = ?"]
        vals: list[Any] = [time.time()]
        if markdown is not None:
            fields.append("markdown = ?")
            vals.append(markdown)
        if status is not None:
            fields.append("status = ?")
            vals.append(status)
        if error_msg is not None:
            fields.append("error_msg = ?")
            vals.append(error_msg)
        if chunk_cache is not None:
            fields.append("chunk_cache_json = ?")
            vals.append(json.dumps(chunk_cache, ensure_ascii=False))
        vals.append(summary_id)
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE summaries SET {', '.join(fields)} WHERE id = ?", vals)
            row = conn.execute("SELECT * FROM summaries WHERE id = ?", (summary_id,)).fetchone()
            item = self._decode_summary(dict(row)) if row else None
        if item and markdown and status == "done":
            tmp = self.summary_md_path.with_suffix(".md.tmp")
            tmp.write_text(markdown, encoding="utf-8")
            os.replace(tmp, self.summary_md_path)
        return item

    def list_summaries(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM summaries ORDER BY created_at DESC").fetchall()
            return [self._decode_summary(dict(r)) for r in rows]

    def get_summary(self, summary_id: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM summaries WHERE id = ?", (summary_id,)).fetchone()
            return self._decode_summary(dict(row)) if row else None

    @staticmethod
    def _decode_summary(row: dict[str, Any]) -> dict[str, Any]:
        try:
            row["missing_ranges"] = json.loads(row.get("missing_ranges_json") or "[]")
        except Exception:
            row["missing_ranges"] = []
        try:
            row["chunk_cache"] = json.loads(row.get("chunk_cache_json") or "{}")
        except Exception:
            row["chunk_cache"] = {}
        return row
