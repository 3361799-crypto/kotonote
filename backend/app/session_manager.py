from __future__ import annotations

import asyncio
import json
import os
import logging
import shutil
import subprocess
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Optional

from .asr_engine import (
    ASRStepError,
    CloudChunkedASREngine,
    LocalQwen3ASREngine,
    extract_handout_terms,
)
from .audio_store import AudioStore
from .config import ASRSettings, SettingsStore, detect_google_drive_archive_dir
from .furigana import FuriganaAnnotator
from .llm_engine import (
    LLMEngine,
    LOOKUP_SYSTEM_PROMPT,
    build_followup_user_prompt,
    build_lookup_user_prompt,
)
from .recorder_supervisor import RecorderSupervisor, running_recorder_pid
from .storage import (
    SessionIndexDB,
    SessionStorage,
    build_archive_folder_name,
    build_lesson_title,
    format_ts,
)

log = logging.getLogger("kotonote.session")

SAMPLE_RATE = 16000
RESUME_WITHIN_SEC = 15 * 60  # after a crash, continue the class only if it was clearly still going on
QUIT_FLUSH_SEC = 6.0
CLOSE_OVERFLOW = 4409
CLOSE_ACCESS_ENDED = 4403


@dataclass(eq=False)
class WSClient:
    """One open page. `closed` ends its socket even when the peer has stopped reading."""

    role: str = "mac"
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=200))
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    close_code: int = 1000

    def close(self, code: int) -> None:
        if not self.closed.is_set():
            self.close_code = code
            self.closed.set()


class SessionManager:
    """Orchestrates independent native recorder process, streaming ASR loop, lookups, and summaries."""

    def __init__(
        self,
        settings_store: SettingsStore,
        index_db: SessionIndexDB,
        recorder_bin: Path,
        ocr_bin: Optional[Path] = None,
        furigana_bin: Optional[Path] = None,
    ) -> None:
        self.settings_store = settings_store
        self.index_db = index_db
        self.recorder_bin = Path(recorder_bin)
        self.ocr_bin = Path(ocr_bin) if ocr_bin else self.recorder_bin.parent / "kotonote-ocr"
        self.furigana_bin = Path(furigana_bin) if furigana_bin else self.recorder_bin.parent / "kotonote-furigana"
        self.furigana = FuriganaAnnotator(self.furigana_bin)
        self.local_asr = LocalQwen3ASREngine()
        self.cloud_asr = CloudChunkedASREngine(settings_store.keychain)
        self.llm = LLMEngine(settings_store.keychain)

        self.recorder = RecorderSupervisor(
            self.recorder_bin,
            settings_store.support_dir / "runtime",
            on_event=self._on_recorder_event,
            on_alert=self._on_recorder_alert,
        )
        # Start, stop and crash recovery must never overlap
        self._lifecycle = asyncio.Lock()
        self._finalized_session_id: Optional[str] = None

        self.epoch: str = uuid.uuid4().hex  # tells pages that event numbers restarted
        self._ws_clients: set[WSClient] = set()
        self._event_seq: int = 0
        self._event_ring: deque[dict[str, Any]] = deque()
        self._ring_evicted_seq: int = 0
        self._active_session_id: Optional[str] = None
        self._active_storage: Optional[SessionStorage] = None
        self._active_audio: Optional[AudioStore] = None
        self._storage_cache: dict[str, SessionStorage] = {}
        self._session_quota_baselines: dict[str, dict[str, float]] = {}
        self._staged_handout_text: str = ""
        self._staged_handout_terms: list[str] = []
        # Batch real-time proofread & contextual furigana state (Antigravity CLI)
        self._proofread_queue: list[tuple[str, int, float]] = []
        self._proofread_in_flight_ids: set[int] = set()
        self._proofread_deferred_ids: dict[str, set[int]] = {}
        self._proofread_task: Optional[asyncio.Task] = None
        self._proofread_engine_label: str = "反重力 agy"
        self._proofread_paused_reason: str = ""
        self._proofread_skip_agy: bool = False
        self._refine_sem = asyncio.Semaphore(1)
        self._reproofread_sem = asyncio.Semaphore(2)
        self._refine_pending: int = 0
        self._refine_fail_streak: int = 0
        self._refine_circuit_until: float = 0.0
        self._asr_loop_task: Optional[asyncio.Task] = None
        self._metrics_task: Optional[asyncio.Task] = None
        self._recovery_task: Optional[asyncio.Task] = None

        self._processed_sample: int = 0
        self._last_recorder_event: dict[str, Any] = {}
        self._consecutive_asr_failures: int = 0
        self._lag_over_limit_count: int = 0
        self._silence_alert_sent: bool = False
        self._zero_alert_sent: bool = False
        self._low_rms_since: Optional[float] = None
        self._last_disk_alert_ts: float = 0.0
        self._asr_engine_label: str = "本地 Qwen3 1.7B"
        self._active_capture_source: str = settings_store.current.asr.capture_source
        self._active_capture_app: str = settings_store.current.asr.capture_app_bundle
        self._stopping: bool = False
        # Audio before this is committed or recorded as a gap, except for the half sentence in _held_tail
        self._open_start_sample: int = 0
        self._held_tail: Optional[tuple[int, int, str]] = None
        # Results not yet on disk. A failed write is retried; recognized text is never thrown away
        self._unsaved_texts: deque[tuple[int, int, str, str]] = deque()
        self._unsaved_gaps: deque[tuple[int, int, str]] = deque()
        self._model_override: str = ""  # automatic downgrade, for the current class only
        self._last_loop_alert_ts: float = 0.0
        self._gap_failures: dict[tuple[str, int], int] = {}

    # --- WebSocket PubSub ---

    def subscribe(self, role: str = "mac") -> WSClient:
        client = WSClient(role=role)
        self._ws_clients.add(client)
        return client

    def unsubscribe(self, client: WSClient) -> None:
        self._ws_clients.discard(client)

    def close_clients(self, code: int, role: Optional[str] = None) -> None:
        for client in list(self._ws_clients):
            if role is None or client.role == role:
                client.close(code)
                self._ws_clients.discard(client)

    async def broadcast(self, event: dict[str, Any], *, transient: bool = False) -> None:
        """Transient events are superseded by a later one, so they are not kept for replay."""
        self._event_seq += 1
        ev = {**event, "seq": self._event_seq}
        if not transient:
            self._event_ring.append(ev)
            while len(self._event_ring) > 400:
                self._ring_evicted_seq = self._event_ring.popleft()["seq"]
        for client in list(self._ws_clients):
            try:
                client.queue.put_nowait(ev)
            except asyncio.QueueFull:
                # Closing makes the page reconnect and catch up; just dropping it would freeze it silently
                log.warning("closing a %s page that stopped reading", client.role)
                client.close(CLOSE_OVERFLOW)
                self._ws_clients.discard(client)

    async def alert(self, message: str, *, critical: bool = False) -> None:
        log.log(logging.ERROR if critical else logging.WARNING, "alert: %s", message)
        await self.broadcast({"type": "alert", "message": message, "critical": critical})

    def replay_events_since(self, last_seq: int, epoch: str) -> Optional[list[dict[str, Any]]]:
        """Missed events, or None when they are no longer complete and the page must reload its session."""
        if epoch != self.epoch or last_seq < self._ring_evicted_seq or last_seq > self._event_seq:
            return None
        return [ev for ev in self._event_ring if ev["seq"] > last_seq]

    def annotate_text_offline(self, storage: Optional[SessionStorage], text: str) -> str:
        if not self.settings_store.current.asr.enable_furigana:
            return text
        terms = storage.get_handout().get("terms", []) if storage else self._staged_handout_terms
        return self.furigana.annotate_mixed_text(text, terms)

    def current_proofread_payload(self, session_id: Optional[str] = None) -> dict[str, Any]:
        sid = session_id or self._active_session_id
        counts = {"auto_applied": 0, "pending_confirm": 0}
        if sid:
            try:
                _, storage, _ = self.open_storage(sid)
                counts = storage.get_proofread_counts()
            except Exception:
                pass
        queued_for_sid = sum(1 for qsid, _, _ in self._proofread_queue if qsid == sid)
        deferred_n = len(self._proofread_deferred_ids.get(sid or "", set()))
        return {
            "type": "proofread_status",
            "session_id": sid,
            "enabled": bool(self.settings_store.current.asr.enable_realtime_proofread),
            "engine_label": self._proofread_engine_label,
            "in_flight": len(self._proofread_in_flight_ids),
            "in_flight_ids": sorted(self._proofread_in_flight_ids),
            "queued": queued_for_sid,
            "deferred": deferred_n,
            "auto_applied": counts["auto_applied"],
            "pending_confirm": counts["pending_confirm"],
            "paused_reason": self._proofread_paused_reason,
        }

    # --- Device Listing & Warmup ---

    def list_audio_devices(self) -> list[dict[str, Any]]:
        if not self.recorder_bin.exists():
            return []
        try:
            proc = subprocess.run(
                [str(self.recorder_bin), "--list-devices"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return json.loads(proc.stdout.strip())
        except Exception:
            pass
        return []

    def list_audio_apps(self) -> list[dict[str, Any]]:
        if not self.recorder_bin.exists():
            return []
        try:
            proc = subprocess.run(
                [str(self.recorder_bin), "--list-audio-apps"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return json.loads(proc.stdout.strip())
        except Exception:
            pass
        return []

    async def warmup_asr(self) -> dict[str, Any]:
        cfg = self.settings_store.current.asr
        if cfg.provider == "local_qwen3":
            self._asr_engine_label = (
                "本地 Qwen3 0.6B" if "0.6B" in cfg.local_model else "本地 Qwen3 1.7B"
            )
            await self.broadcast(self.current_metrics_payload(), transient=True)
            res = await self.local_asr.warmup(cfg.local_model)
            await self.broadcast(self.current_metrics_payload(), transient=True)
            return res
        ok, msg = await self.cloud_asr.check_available(cfg)
        return {"ok": ok, "model": cfg.provider, "elapsed_sec": 0.0, "error": "" if ok else msg}

    def start_background_tasks(self) -> None:
        if self._metrics_task is None or self._metrics_task.done():
            self._metrics_task = asyncio.create_task(self._metrics_loop())
        if self._proofread_task is None or self._proofread_task.done():
            self._proofread_task = asyncio.create_task(self._proofread_worker_loop())
        if self._recovery_task is None or self._recovery_task.done():
            self._recovery_task = asyncio.create_task(self._recover_after_restart())
        # Pre-warm persistent agy proofread session so first live batch has zero cold-start delay
        if self.settings_store.current.asr.enable_realtime_proofread:
            asyncio.create_task(self.llm.warmup_proofread(self.settings_store.current))
        # Pre-warm local Qwen3-ASR in background at startup
        if self.settings_store.current.asr.provider == "local_qwen3":
            asyncio.create_task(self.warmup_asr())

    # --- Session Lifecycle ---

    @property
    def active_session_id(self) -> Optional[str]:
        return self._active_session_id

    @property
    def is_recording(self) -> bool:
        """The user wants to record. During an outage this stays true while the recorder is restarted."""
        return self.recorder.wanted

    def open_storage(self, session_id: str) -> tuple[dict[str, Any], SessionStorage, AudioStore]:
        meta = self.index_db.get_session(session_id)
        if not meta:
            raise KeyError(f"课程不存在：{session_id}")
        sdir = Path(meta["dir_path"])
        storage = self._storage_cache.get(session_id)
        if storage is None or storage.session_dir != sdir:
            storage = SessionStorage(sdir)
            self._storage_cache[session_id] = storage
            if len(self._storage_cache) > 16:
                for old_sid in list(self._storage_cache.keys()):
                    if old_sid != session_id and old_sid != self._active_session_id:
                        self._storage_cache.pop(old_sid, None)
                        break
        return meta, storage, AudioStore(sdir)

    async def record_session_event(
        self, session_id: Optional[str], kind: str, text: str, *, at_sec: Optional[float] = None
    ) -> Optional[dict[str, Any]]:
        sid = session_id or self._active_session_id
        if not sid:
            return None
        try:
            _, storage, audio = self.open_storage(sid)
            sec = float(at_sec) if at_sec is not None else (audio.total_samples() / float(SAMPLE_RATE))
            ev = storage.add_event(sec, kind, text)
            await self.broadcast({"type": "session_event", "session_id": sid, "event": ev})
            return ev
        except Exception:
            return None

    def _make_usage_callback(self, session_id: str, storage: SessionStorage, task: str):
        def _cb(u: dict[str, Any]) -> None:
            try:
                summary = storage.record_ai_usage(
                    task=task,
                    provider=str(u.get("provider") or "agy"),
                    model=str(u.get("model") or ""),
                    input_tokens=int(u.get("input_tokens") or 0),
                    output_tokens=int(u.get("output_tokens") or 0),
                    thinking_tokens=int(u.get("thinking_tokens") or 0),
                    cache_read_tokens=int(u.get("cache_read_tokens") or 0),
                    total_tokens=int(u.get("total_tokens") or 0),
                    duration_sec=float(u.get("duration_sec") or 0.0),
                )
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(
                        self.broadcast({"type": "ai_usage", "session_id": session_id, "usage": summary})
                    )
                except RuntimeError:
                    pass
            except Exception:
                log.exception("failed to record ai usage")
        return _cb

    async def _capture_quota_baseline(self, session_id: str) -> None:
        try:
            q = await self.llm.fetch_agy_quota(self.settings_store.current.agy_path, force_refresh=True)
            if q.get("ok"):
                base: dict[str, float] = {}
                for g in q.get("groups") or []:
                    for b in g.get("buckets") or []:
                        if b.get("id"):
                            base[str(b["id"])] = float(b.get("remaining_pct") or 0.0)
                if base:
                    self._session_quota_baselines[session_id] = base
        except Exception:
            pass

    async def get_usage_and_quota(
        self, session_id: Optional[str] = None, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        sid = session_id or self._active_session_id
        session_usage: Optional[dict[str, Any]] = None
        if sid:
            try:
                _, storage, _ = self.open_storage(sid)
                session_usage = storage.get_ai_usage_summary()
            except Exception:
                session_usage = None
        quota = await self.llm.fetch_agy_quota(
            self.settings_store.current.agy_path, force_refresh=force_refresh
        )
        baseline = self._session_quota_baselines.get(sid or "", {})
        deltas: dict[str, float] = {}
        if quota.get("ok") and baseline:
            for g in quota.get("groups") or []:
                for b in g.get("buckets") or []:
                    bid = str(b.get("id") or "")
                    if bid in baseline:
                        # Positive consumed_pct means quota dropped since lesson start
                        used_pct = round(baseline[bid] - float(b.get("remaining_pct") or 0.0), 2)
                        if used_pct >= 0:
                            deltas[bid] = used_pct
        return {
            "session_id": sid,
            "ai_usage": session_usage,
            "quota": quota,
            "lesson_quota_deltas": deltas,
        }

    async def start_recording(
        self,
        *,
        title: Optional[str] = None,
        lesson_num: Optional[int] = None,
        topic: str = "",
        capture_source: Optional[str] = None,
        capture_app_bundle: Optional[str] = None,
        simulate_wav: Optional[str] = None,
        simulate_speed: float = 1.0,
    ) -> dict[str, Any]:
        async with self._lifecycle:
            if self.is_recording:
                return self.index_db.get_session(self._active_session_id)  # type: ignore

            # Resolve capture source (persist user's choice from Start Lesson modal as default for next time)
            cfg_asr = self.settings_store.current.asr
            src = (capture_source or cfg_asr.capture_source or "mic").strip().lower()
            if src not in ("mic", "system", "system_and_mic"):
                src = "mic"
            app_bundle = (
                capture_app_bundle.strip()
                if capture_app_bundle is not None
                else (cfg_asr.capture_app_bundle or "").strip()
            )
            if not simulate_wav and (capture_source is not None or capture_app_bundle is not None):
                self.settings_store.update(
                    {"asr": {"capture_source": src, "capture_app_bundle": app_bundle}}
                )

            meta = self.index_db.create_session(title=title, lesson_num=lesson_num, topic=topic)
            sdir = Path(meta["dir_path"])
            self._activate_session(meta, start_sample=0)
            self._active_capture_source = src
            self._active_capture_app = app_bundle if src != "mic" else ""
            assert self._active_storage is not None

            # Carry over any pre-loaded handout imported before pressing Start Class
            if self._staged_handout_text or self._staged_handout_terms:
                self._active_storage.save_handout(self._staged_handout_text, self._staged_handout_terms)
                self._apply_handout_to_asr(self._staged_handout_text, self._staged_handout_terms)
            else:
                self._apply_handout_to_asr("", [])
            self._check_disk_space_warning(sdir)

            args = ["--segment-seconds", "600", "--sample-rate", str(SAMPLE_RATE)]
            dev_uid = self.settings_store.current.asr.device_uid
            if simulate_wav:
                args += ["--simulate-wav", simulate_wav, "--speed", str(simulate_speed)]
            else:
                args += ["--capture-source", src]
                if src in ("mic", "system_and_mic") and dev_uid:
                    args += ["--device-uid", dev_uid]
                if src in ("system", "system_and_mic") and app_bundle:
                    args += ["--app-bundle", app_bundle]
            try:
                await self.recorder.start(meta["id"], sdir, args, simulated=bool(simulate_wav))
            except OSError as e:
                self.index_db.update_meta(meta["id"], status="error")
                self._active_session_id = self._active_storage = self._active_audio = None
                raise RuntimeError(f"录音程序无法启动：{e}") from e
            self._asr_loop_task = asyncio.create_task(self._asr_processing_loop())
        if not simulate_wav:
            asyncio.create_task(self._capture_quota_baseline(meta["id"]))
        await self.broadcast({"type": "session_started", "session": meta})
        await self.broadcast(self.current_metrics_payload(), transient=True)
        return meta

    def _activate_session(
        self, meta: dict[str, Any], *, start_sample: int, held_tail: Optional[tuple[int, int, str]] = None
    ) -> None:
        sdir = Path(meta["dir_path"])
        self._active_session_id = meta["id"]
        storage = self._storage_cache.get(meta["id"])
        if storage is None or storage.session_dir != sdir:
            storage = SessionStorage(sdir)
            self._storage_cache[meta["id"]] = storage
        self._active_storage = storage
        self._active_audio = AudioStore(sdir)
        self._finalized_session_id = None
        self._processed_sample = self._open_start_sample = start_sample
        self._held_tail = None
        self._unsaved_texts.clear()
        self._unsaved_gaps.clear()
        if held_tail:
            self._queue_results([held_tail], self._asr_engine_label, [], "")
        self._last_recorder_event = {}
        self._consecutive_asr_failures = 0
        self._lag_over_limit_count = 0
        self._model_override = ""
        self._low_rms_since = None
        self._silence_alert_sent = False
        self._zero_alert_sent = False
        self._refine_fail_streak = 0
        self._refine_circuit_until = 0.0
        self._proofread_skip_agy = False
        self._proofread_paused_reason = ""
        self._proofread_engine_label = "反重力 agy"
        self._proofread_queue = []
        self._proofread_in_flight_ids.clear()
        self._stopping = False

    async def stop_recording(self, generate_summary: bool = False, *, quitting: bool = False) -> dict[str, Any]:
        """Quitting saves what is needed to finish the transcript at the next launch instead of waiting for it."""
        sid = self._active_session_id
        async with self._lifecycle:
            storage, audio = self._active_storage, self._active_audio
            finish = bool(sid and storage and audio) and sid not in (None, self._finalized_session_id)
            if finish and sid == self._active_session_id:
                assert sid and storage and audio
                self._stopping = True
                await self.recorder.stop()
                try:
                    await self._finish_transcription(sid, storage, audio, timeout=QUIT_FLUSH_SEC if quitting else 25.0)
                    if not quitting:
                        await self._backfill_pending_gaps(sid, storage, audio)
                except Exception as e:
                    log.exception("could not finish the transcript")
                    await self.alert(f"录音已保存，但字幕收尾失败：{e}", critical=True)
                try:
                    storage.sync_transcript_md()
                except Exception:
                    pass
                self.index_db.update_meta(
                    sid,
                    status="completed",
                    duration_sec=audio.total_samples() / float(audio.sample_rate()),
                    segment_count=storage.get_segment_count(),
                    lookup_count=len(storage.list_lookups()),
                )
                self._finalized_session_id = sid

        await self.broadcast(self.current_metrics_payload(), transient=True)
        if quitting or not sid or not storage:
            return {"session_id": sid, "summary": None}

        # Wait up to 28s for the final real-time proofread batch to settle before the summary
        if finish and self.settings_store.current.asr.enable_realtime_proofread:
            deadline = time.time() + 28.0
            while time.time() < deadline:
                has_pending = any(qsid == sid for qsid, _, _ in self._proofread_queue)
                if not has_pending and not self._proofread_in_flight_ids:
                    break
                await asyncio.sleep(0.35)
        await self.broadcast(self.current_proofread_payload(sid), transient=True)

        summary_obj = None
        if generate_summary:
            # A second click must not start a second summary
            latest = next((x for x in storage.list_summaries() if x.get("kind") == "final"), None)
            if not finish and latest and latest.get("status") in ("running", "done"):
                summary_obj = latest
            else:
                summary_obj = await self.start_summary(sid, kind="final")
        return {"session_id": sid, "summary": summary_obj}

    async def _finish_transcription(
        self, sid: str, storage: SessionStorage, audio: AudioStore, *, timeout: float
    ) -> None:
        """Let the live loop finish. Whatever it cannot finish in time becomes a gap, never a silent loss."""
        task, self._asr_loop_task = self._asr_loop_task, None
        if task and not task.done():
            done, _ = await asyncio.wait({task}, timeout=timeout)
            if not done:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self._held_tail:
            self._queue_results([self._held_tail], self._asr_engine_label, [], "")
            self._held_tail = None
        await self._save_results(sid, storage)
        self._add_gap(storage, self._open_start_sample, audio.total_samples(), "课程结束时尚未转写")
        self._processed_sample = self._open_start_sample = audio.total_samples()
        self._save_resume_point(storage)

    # --- Crash Recovery ---

    async def _recover_after_restart(self) -> None:
        """Continue a class interrupted by a crash, and close or finish older ones."""
        try:
            async with self._lifecycle:
                if self.is_recording:
                    return
                wish = self.recorder.load_wish()
                if wish and not await self._resume_class(wish):
                    self.recorder.forget_wish()
                for meta in self.index_db.list_sessions(limit=50):
                    if meta["status"] == "recording" and meta["id"] != self._active_session_id:
                        self._close_interrupted(meta)
            await self._backfill_older_sessions()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("recovery after restart failed")

    async def _resume_class(self, wish: dict[str, Any]) -> bool:
        meta = self.index_db.get_session(wish["session_id"])
        if not meta or not Path(meta["dir_path"]).is_dir():
            return False
        audio = AudioStore(Path(meta["dir_path"]))
        last_saved = float((audio.read_manifest() or {}).get("last_saved_ts") or wish.get("started_ts") or 0)
        still_capturing = running_recorder_pid(Path(meta["dir_path"])) is not None
        if not still_capturing and (wish.get("simulated") or time.time() - last_saved > RESUME_WITHIN_SEC):
            return False

        storage = SessionStorage(Path(meta["dir_path"]))
        start, tail = storage.get_resume_point()
        self._activate_session(meta, start_sample=start, held_tail=tail)
        # Recover active capture mode from saved recorder args
        wargs = wish.get("args") or []
        if "--capture-source" in wargs:
            idx = wargs.index("--capture-source")
            if idx + 1 < len(wargs):
                self._active_capture_source = str(wargs[idx + 1])
        if "--app-bundle" in wargs:
            idx = wargs.index("--app-bundle")
            if idx + 1 < len(wargs):
                self._active_capture_app = str(wargs[idx + 1])
        handout = storage.get_handout()
        self._apply_handout_to_asr(handout["text"], handout["terms"])
        adopted = await self.recorder.resume(wish)
        self.index_db.update_meta(meta["id"], status="recording")
        self._asr_loop_task = asyncio.create_task(self._asr_processing_loop())
        await self.broadcast({"type": "session_started", "session": meta})
        msg = (
            "后台服务刚刚重启，录音一直在继续，字幕正在补齐。"
            if adopted
            else f"上次录课意外中断，已在原课程继续录音（中断约 {max(1, round(time.time() - last_saved))} 秒）。"
        )
        await self.record_session_event(meta["id"], "resumed", msg)
        await self.alert(msg)
        return True

    def _close_interrupted(self, meta: dict[str, Any]) -> None:
        sdir = Path(meta["dir_path"])
        if not (sdir / "session.db").exists() or running_recorder_pid(sdir) is not None:
            return
        storage, audio = SessionStorage(sdir), AudioStore(sdir)
        total = audio.total_samples()
        start, tail = storage.get_resume_point()
        if tail:
            s0, s1, text = tail
            storage.add_segment(
                start_sample=s0, end_sample=s1, start_sec=s0 / SAMPLE_RATE, end_sec=s1 / SAMPLE_RATE,
                text=text, ruby_text=self.annotate_text_offline(storage, text), engine="recovered",
            )
        if start == 0:  # written before resume points existed
            start = max((int(x["end_sample"]) for x in storage.get_segments() if not x.get("image_relpath")), default=0)
        self._add_gap(storage, start, total, "上次录课意外中断")
        storage.set_draft(
            text="", start_sample=total, end_sample=total, start_sec=total / SAMPLE_RATE,
            end_sec=total / SAMPLE_RATE, processed_sample=total,
        )
        self.index_db.update_meta(
            meta["id"],
            status="completed",
            duration_sec=total / float(SAMPLE_RATE),
            segment_count=storage.get_segment_count(),
        )
        log.info("closed interrupted session %s", meta["id"])

    async def _backfill_older_sessions(self) -> None:
        for meta in self.index_db.list_sessions(limit=10):
            sdir = Path(meta["dir_path"])
            if meta["status"] != "completed" or not (sdir / "session.db").exists():
                continue
            storage, audio = SessionStorage(sdir), AudioStore(sdir)
            while storage.list_gaps(only_pending=True) and audio.total_samples() > 0:
                if self.is_recording or self._lifecycle.locked():
                    await asyncio.sleep(5.0)  # the live class always comes first
                    continue
                if not await self._backfill_one_slice(meta["id"], storage, audio):
                    await asyncio.sleep(1.0)
            self.index_db.update_meta(meta["id"], segment_count=storage.get_segment_count())

    def suggest_next_lesson(self) -> dict[str, Any]:
        return self.index_db.suggest_next_lesson(self._staged_handout_text)

    def rename_session(
        self,
        session_id: str,
        *,
        lesson_num: Optional[int],
        topic: str = "",
        title: Optional[str] = None,
    ) -> dict[str, Any]:
        meta = self.index_db.get_session(session_id)
        if not meta:
            raise KeyError(f"课程不存在：{session_id}")
        new_title = (title or "").strip() or build_lesson_title(
            lesson_num, topic, float(meta.get("created_at") or time.time())
        )
        new_folder_name = build_archive_folder_name(
            lesson_num, topic, new_title, float(meta.get("created_at") or time.time())
        )
        new_cloud_path = meta.get("cloud_archive_path") or ""
        if new_cloud_path:
            old_p = Path(new_cloud_path)
            if old_p.exists() and old_p.is_dir():
                target_p = old_p.parent / new_folder_name
                if target_p != old_p and not target_p.exists():
                    try:
                        old_p.rename(target_p)
                        new_cloud_path = str(target_p)
                    except Exception:
                        pass
        self.index_db.update_meta(
            session_id,
            title=new_title,
            lesson_num=lesson_num,
            set_lesson_num=True,
            topic=topic,
            cloud_archive_path=new_cloud_path,
        )
        return self.index_db.get_session(session_id)  # type: ignore

    async def archive_session_to_gdrive(
        self, session_id: str, *, delete_local_audio: bool = False
    ) -> dict[str, Any]:
        if self.is_recording and self._active_session_id == session_id:
            raise RuntimeError("请先点击「结束课程」停录后再归档上传至 Google Drive。")
        meta, storage, audio = self.open_storage(session_id)
        gdrive_root = detect_google_drive_archive_dir(self.settings_store.current.google_drive_dir)
        if gdrive_root is None:
            raise RuntimeError(
                "未检测到 Google Drive 桌面盘（~/Library/CloudStorage/GoogleDrive-*），请确认已启动 Google Drive.app 或在「模型设置」中指定云盘归档目录。"
            )

        folder_name = meta["archive_folder_name"]
        target_dir = gdrive_root / folder_name
        target_dir.mkdir(parents=True, exist_ok=True)

        # Ensure latest text mirrors exist
        storage.sync_transcript_md()
        storage.sync_lookups_json()

        uploaded_files: list[str] = []
        file_map = [
            (storage.summary_md_path, f"{folder_name}_课堂笔记.md"),
            (storage.transcript_md_path, f"{folder_name}_逐字稿.md"),
            (storage.transcript_raw_md_path, f"{folder_name}_原始逐字稿.md"),
            (storage.lookups_json_path, f"{folder_name}_疑难词句本.json"),
            (storage.handout_txt_path, f"{folder_name}_讲义.txt"),
        ]
        for src, dst_name in file_map:
            if src.exists() and src.stat().st_size > 0:
                dst_path = target_dir / dst_name
                if src == storage.transcript_md_path:
                    md_txt = src.read_text(encoding="utf-8").replace("](snapshots/", "](板书截图/")
                    dst_path.write_text(md_txt, encoding="utf-8")
                else:
                    shutil.copy2(str(src), str(dst_path))
                uploaded_files.append(dst_name)

        # Copy board/PPT snapshots if present
        snap_dir = Path(meta["dir_path"]) / "snapshots"
        if snap_dir.exists():
            snaps = sorted(p for p in snap_dir.iterdir() if p.is_file())
            if snaps:
                dst_snap_dir = target_dir / "板书截图"
                dst_snap_dir.mkdir(parents=True, exist_ok=True)
                for sp in snaps:
                    shutil.copy2(str(sp), str(dst_snap_dir / sp.name))
                    uploaded_files.append(f"板书截图/{sp.name}")

        # Compress local 16kHz WAV to compact 48kbps AAC .m4a (~5.6x smaller) directly into Drive folder
        m4a_size_mb = 0.0
        orig_audio_mb = meta.get("audio_size_mb", 0.0)
        m4a_target = target_dir / f"{folder_name}_录音.m4a"
        if audio.total_samples() > 0:
            out_m4a = await asyncio.to_thread(audio.export_compressed_m4a, m4a_target)
            if out_m4a is None or not out_m4a.exists() or out_m4a.stat().st_size < 512:
                raise RuntimeError("音频压缩归档校验失败，未删除本地录音。")
            m4a_size_mb = round(out_m4a.stat().st_size / (1024 * 1024), 2)
            uploaded_files.append(out_m4a.name)

        freed_mb = 0.0
        cleared = bool(meta.get("local_audio_cleared"))
        if delete_local_audio and (m4a_size_mb > 0 or audio.total_samples() == 0):
            freed_mb = audio.clear_local_audio()
            cleared = True

        self.index_db.update_meta(
            session_id,
            cloud_archive_path=str(target_dir),
            local_audio_cleared=cleared,
        )
        updated_meta = self.index_db.get_session(session_id)
        return {
            "ok": True,
            "session": updated_meta,
            "archive_dir": str(target_dir),
            "uploaded_files": uploaded_files,
            "orig_audio_mb": orig_audio_mb,
            "compressed_m4a_mb": m4a_size_mb,
            "freed_local_mb": freed_mb,
        }

    def clear_session_local_audio(self, session_id: str, *, force: bool = False) -> dict[str, Any]:
        if self.is_recording and self._active_session_id == session_id:
            raise RuntimeError("课程正在录制中，不能清理本地录音。")
        meta, _, audio = self.open_storage(session_id)
        if not force and not meta.get("cloud_archive_path"):
            raise RuntimeError("该课尚未归档至 Google Drive，建议先上传后再释放本地录音。")
        freed_mb = audio.clear_local_audio()
        self.index_db.update_meta(session_id, local_audio_cleared=True)
        return {
            "ok": True,
            "freed_mb": freed_mb,
            "session": self.index_db.get_session(session_id),
        }

    async def delete_session(self, session_id: str) -> dict[str, Any]:
        meta = self.index_db.get_session(session_id)
        if not meta:
            raise KeyError(f"课程不存在：{session_id}")
        sdir = Path(meta["dir_path"])
        if (self.is_recording and self._active_session_id == session_id) or running_recorder_pid(sdir) is not None:
            raise RuntimeError("该课程正在录制中，请先停止录课后再删除。")

        # Remove any pending/deferred proofread items for this session
        self._proofread_queue = [it for it in self._proofread_queue if it[0] != session_id]
        self._proofread_deferred_ids.pop(session_id, None)
        self._storage_cache.pop(session_id, None)

        if self._active_session_id == session_id:
            self._active_session_id = None
            self._active_storage = None
            self._active_audio = None

        freed_bytes = 0
        try:
            if sdir.exists():
                for p in sdir.rglob("*"):
                    if p.is_file():
                        try:
                            freed_bytes += p.stat().st_size
                        except OSError:
                            pass
        except Exception:
            pass

        self.index_db.delete_session(session_id)

        # Only delete directories strictly inside sessions_root (never touch Google Drive archive!)
        try:
            root_resolved = self.index_db.sessions_root.resolve()
            sdir_resolved = sdir.resolve()
            if sdir_resolved.exists() and root_resolved in sdir_resolved.parents:
                shutil.rmtree(str(sdir_resolved), ignore_errors=True)
        except Exception:
            pass

        await self.broadcast({"type": "session_deleted", "session_id": session_id})
        return {
            "ok": True,
            "deleted_id": session_id,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
            "cloud_archive_preserved": bool(meta.get("cloud_archive_path")),
        }

    async def create_demo_session(self) -> dict[str, Any]:
        meta = self.index_db.create_session(title="示例日语课 · 授受动词精讲")
        storage = SessionStorage(Path(meta["dir_path"]))
        samples = [
            (4326.0, 4329.5, "今天比较一下「てくれる」和「てもらう」。"),
            (4330.0, 4333.5, "田中さんが傘を貸してくれました。"),
            (4334.0, 4338.0, "这里是田中先生把伞借给我。换成我的视角，要怎么说？"),
            (4339.0, 4342.5, "私は田中さんに傘を貸してもらいました。"),
            (4343.0, 4347.5, "如果是否定形式，注意句尾变化：田中さんは傘を貸してくれませんでした。"),
        ]
        for s0, s1, txt in samples:
            ruby = self.annotate_text_offline(storage, txt)
            storage.add_segment(
                start_sample=int(s0 * 16000),
                end_sample=int(s1 * 16000),
                start_sec=s0,
                end_sec=s1,
                text=txt,
                ruby_text=ruby,
                engine="demo",
            )
        self.index_db.update_meta(
            meta["id"], status="completed", duration_sec=4348.0, segment_count=len(samples)
        )
        return self.index_db.get_session(meta["id"])  # type: ignore

    # --- Recorder Telemetry ---

    async def _on_recorder_event(self, ev: dict[str, Any]) -> None:
        kind = ev.get("type")
        if kind == "progress":
            self._last_recorder_event = {**ev, "received_ts": time.time()}
            await self._check_level(
                float(ev.get("rms", 0.0)),
                quiet_sec=float(ev.get("quiet_sec") or 0.0),
                zero_signal_sec=float(ev.get("zero_signal_sec") or 0.0),
            )
        elif kind == "error":
            msg = f"录音异常：{ev.get('message', '')}"
            await self.record_session_event(self._active_session_id, "audio_gap", msg)
            await self.alert(msg, critical=True)
        elif kind == "warn" and ev.get("code") == "mic_fallback":
            msg = "所选麦克风已断开，已改用 Mac 内置麦克风继续录音；重新连接后会自动切回。"
            await self.record_session_event(self._active_session_id, "device", msg)
            await self.alert(msg, critical=True)
        elif kind == "warn" and ev.get("code") == "app_fallback":
            msg = str(ev.get("message") or "所选应用暂无声音，已临时回退至全局系统内录。")
            await self.record_session_event(self._active_session_id, "device", msg)
            await self.alert(msg)
        elif kind == "warn" and ev.get("code") == "buffer_overflow":
            msg = str(ev.get("message") or "磁盘写入缓慢，环形缓冲丢弃了少量音频。")
            await self.record_session_event(self._active_session_id, "audio_gap", msg)
            await self.alert(msg, critical=True)
        elif kind == "awaiting_permission":
            await self.alert("请在系统弹窗中允许 KotoNote 使用麦克风，允许后才会开始录音。", critical=True)

    async def _on_recorder_alert(self, message: str, critical: bool) -> None:
        await self.alert(message, critical=critical)

    def _telemetry(self) -> dict[str, Any]:
        """Live events when connected to the recorder; the file it keeps on disk after adopting one."""
        ev = self._last_recorder_event
        if self.is_recording and time.time() - float(ev.get("received_ts") or 0) > 1.0:
            return self.recorder.manifest or ev
        return ev or self.recorder.manifest

    async def _check_level(
        self, rms: float, *, quiet_sec: float = 0.0, zero_signal_sec: float = 0.0
    ) -> None:
        now = time.time()
        # 1. Pure digital zeros (peak == 0): rapid 8s alert specifically pointing to permission / mute
        if zero_signal_sec < 1.0:
            self._zero_alert_sent = False
        elif zero_signal_sec >= 8.0 and not self._zero_alert_sent:
            self._zero_alert_sent = True
            self._silence_alert_sent = True
            if self._active_capture_source == "system":
                await self.alert(
                    "收到纯零静音（无音频流）：请确认网课/视频正在播放，并检查「系统设置 → 隐私与安全性 → 录屏与系统录音 → 仅系统音频录制」已打开 KotoNote。",
                    critical=True,
                )
            elif self._active_capture_source == "system_and_mic":
                await self.alert(
                    "混录收到纯零静音：请确认麦克风及「系统设置 → 隐私与安全性 → 录屏与系统录音 → 仅系统音频录制」均已允许 KotoNote。",
                    critical=True,
                )
            else:
                await self.alert(
                    "麦克风持续收到纯零静音：请检查系统麦克风权限是否已开启，或外接麦克风是否被物理静音。",
                    critical=True,
                )
            return

        # 2. Very quiet audio (not pure zeros, just low level <-60 dB for 20s)
        if rms >= 0.0008 and quiet_sec < 2.0:
            self._low_rms_since = None
            self._silence_alert_sent = False
        elif self._low_rms_since is None:
            self._low_rms_since = now
        elif (quiet_sec >= 20.0 or now - self._low_rms_since >= 20.0) and not self._silence_alert_sent:
            self._silence_alert_sent = True
            if self._active_capture_source == "system":
                await self.alert("系统内录声音非常小（低于 -60 dB），请确认播放源未暂停或调高播放音量。")
            else:
                await self.alert("收音音量非常小（低于 -60 dB），建议将 Mac 稍微靠近讲台或在设置中核对输入麦克风。")

    # --- Streaming ASR Worker Loop ---

    def _asr_config(self) -> ASRSettings:
        cfg = self.settings_store.current.asr
        return replace(cfg, local_model=self._model_override) if self._model_override else cfg

    def clear_model_override(self) -> None:
        """The user picked a model, which outranks an automatic downgrade."""
        self._model_override = ""
        self._lag_over_limit_count = 0
        self._consecutive_asr_failures = 0

    def _add_gap(self, storage: SessionStorage, start: int, end: int, reason: str) -> None:
        if end - start >= SAMPLE_RATE // 4:
            storage.add_gap(start, end, start / SAMPLE_RATE, end / SAMPLE_RATE, reason)

    def _save_resume_point(self, storage: SessionStorage, text: str = "", start: Optional[int] = None) -> None:
        end = self._processed_sample
        begin = end if start is None else start
        storage.set_draft(
            text=text,
            start_sample=begin,
            end_sample=end,
            start_sec=begin / SAMPLE_RATE,
            end_sec=end / SAMPLE_RATE,
            processed_sample=end,
            resume_sample=self._open_start_sample,
            held_tail=self._held_tail,
        )

    async def _asr_processing_loop(self) -> None:
        sid = self._active_session_id
        storage = self._active_storage
        audio = self._active_audio
        if not sid or not storage or not audio:
            return
        await self.local_asr.begin_session()
        while True:
            try:
                if await self._asr_loop_turn(sid, storage, audio):
                    return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # E.g. a full disk. Keep trying: the audio is safe and nothing has been marked as done
                log.exception("transcription loop error")
                if time.time() - self._last_loop_alert_ts > 30:
                    self._last_loop_alert_ts = time.time()
                    await self.alert(f"转写循环异常，正在重试（录音不受影响）：{e}", critical=True)
                if self._stopping:
                    return  # _finish_transcription records the rest as a gap
                await asyncio.sleep(1.0)

    async def _asr_loop_turn(self, sid: str, storage: SessionStorage, audio: AudioStore) -> bool:
        """One round of live transcription. True once the recording has ended and everything is flushed."""
        await self._save_results(sid, storage)
        # Feed 1.0s audio increments into AdaptiveSegmenter for crisp <1s pause commits and fast live previews
        chunk = int(min(1.0, max(0.5, float(self._asr_config().chunk_interval_sec or 1.0))) * SAMPLE_RATE)
        ending = self._stopping or not self.is_recording  # before reading the total, or the last words are missed
        avail = audio.total_samples()
        pending = avail - self._processed_sample

        if pending < chunk:
            if not ending:
                await asyncio.sleep(0.25)
                return False
            if pending > int(0.25 * SAMPLE_RATE):
                await self._run_asr_step(sid, storage, audio, avail)
            await self._flush_active_asr(sid, storage)
            return True

        # If falling behind badly (> 35s), mark middle range as gap for later backfill and jump near live!
        lag_sec = pending / float(SAMPLE_RATE)
        if lag_sec > 35.0 and not self._stopping:
            await self._flush_active_asr(sid, storage)
            jump_to = avail - chunk
            self._add_gap(storage, self._processed_sample, jump_to, "转写暂时落后，优先保实时字幕")
            self._processed_sample = self._open_start_sample = jump_to
            self._save_resume_point(storage)
            await self.alert(f"转写一度落后 {lag_sec:.0f}s，已优先恢复最新字幕，旧缺口已记入「待补转」。")

        await self._run_asr_step(sid, storage, audio, min(avail, self._processed_sample + chunk))

        # Update session duration periodically
        self.index_db.update_meta(
            sid,
            duration_sec=avail / float(SAMPLE_RATE),
            segment_count=storage.get_segment_count(),
        )
        # If caught up and there is a pending backfill gap, gently backfill one small piece
        if audio.total_samples() - self._processed_sample < chunk and not self._stopping:
            await self._backfill_one_slice(sid, storage, audio, slice_sec=12)
        return False

    async def _add_line(
        self, sid: str, storage: SessionStorage, s0: int, s1: int, text: str, engine: str, status: str = "final"
    ) -> dict[str, Any]:
        seg = storage.add_segment(
            start_sample=s0,
            end_sample=s1,
            start_sec=s0 / float(SAMPLE_RATE),
            end_sec=s1 / float(SAMPLE_RATE),
            text=text,
            ruby_text=self.annotate_text_offline(storage, text),
            engine=engine,
            status=status,
        )
        await self.broadcast({"type": "segment", "session_id": sid, "segment": seg})
        return seg

    async def _save_results(self, sid: str, storage: SessionStorage) -> None:
        while self._unsaved_texts:
            seg = await self._add_line(sid, storage, *self._unsaved_texts[0])
            self._unsaved_texts.popleft()
            if self._asr_config().enable_realtime_proofread:
                await self._enqueue_proofread(sid, int(seg["id"]))
        while self._unsaved_gaps:
            self._add_gap(storage, *self._unsaved_gaps[0])
            self._unsaved_gaps.popleft()

    def _queue_results(
        self, texts: list[tuple[int, int, str]], engine: str, losses: list[tuple[int, int]], reason: str
    ) -> None:
        self._unsaved_texts.extend((s0, s1, text, engine) for s0, s1, text in texts)
        self._unsaved_gaps.extend((start, end, reason) for start, end in losses)

    async def _run_asr_step(self, sid: str, storage: SessionStorage, audio: AudioStore, end_sample: int) -> None:
        cfg = self._asr_config()
        start_sample = self._processed_sample
        pcm = audio.read_float32_range(start_sample, end_sample)
        try:
            out = await self.local_asr.step(pcm, start_sample, end_sample, cfg)
        except ASRStepError as e:
            await self._handle_step_failure(sid, storage, e, end_sample, cfg)
            return

        self._asr_engine_label = out.engine_label
        self._consecutive_asr_failures = 0
        for s0, s1 in out.silent_ranges:
            storage.record_silence_coverage(s0, s1)
        self._queue_results(out.committed_texts, out.engine_label, out.lost_ranges, "切换模型时未能完成转写")
        self._processed_sample = end_sample
        self._open_start_sample = out.open_start_sample
        self._held_tail = out.held_tail
        await self._save_results(sid, storage)
        self._save_resume_point(storage, out.draft_text, out.draft_start_sample)
        draft_ruby = self.annotate_text_offline(storage, out.draft_text) if out.draft_text else ""
        await self.broadcast(
            {
                "type": "draft",
                "session_id": sid,
                "draft": {
                    "text": out.draft_text,
                    "ruby_text": draft_ruby,
                    "start_sample": out.draft_start_sample,
                    "end_sample": out.draft_end_sample,
                    "start_sec": out.draft_start_sample / float(SAMPLE_RATE),
                    "end_sec": out.draft_end_sample / float(SAMPLE_RATE),
                    "processed_sample": end_sample,
                },
            },
            transient=True,
        )

        # Auto downgrade 1.7B -> 0.6B if consistently slower than real-time chunk
        if "1.7B" in cfg.local_model and out.elapsed_sec > cfg.chunk_interval_sec * 1.45:
            self._lag_over_limit_count += 1
            if self._lag_over_limit_count >= 5:
                self._lag_over_limit_count = 0
                await self._downgrade_model(cfg, "1.7B 连续落后于语速")
        else:
            self._lag_over_limit_count = 0

    async def _handle_step_failure(
        self, sid: str, storage: SessionStorage, error: ASRStepError, end_sample: int, cfg: ASRSettings
    ) -> None:
        log.error("recognition step failed: %s", error, exc_info=error.__cause__)
        losses = [*error.lost_ranges, (error.open_start_sample, end_sample)]
        self._queue_results(error.salvaged, self._asr_engine_label, losses, str(error)[:200])
        self._processed_sample = self._open_start_sample = end_sample
        self._held_tail = None
        await self._save_results(sid, storage)
        self._save_resume_point(storage)

        self._consecutive_asr_failures += 1
        # Downgrade after 2 consecutive local crashes so live class never stalls
        if self._consecutive_asr_failures >= 2 and await self._downgrade_model(cfg, "本地 1.7B 连续出错"):
            self._consecutive_asr_failures = 0
        elif self._consecutive_asr_failures in (1, 10) or self._consecutive_asr_failures % 60 == 0:
            await self.alert(f"本地转写片段出错（已标待补转，录音不受影响）：{error}")

    async def _downgrade_model(self, cfg: ASRSettings, reason: str) -> bool:
        """For this class only: the next one starts on the model the user chose."""
        fallback = cfg.fallback_local_model
        if "1.7B" not in cfg.local_model or not SettingsStore._is_hf_model_complete(fallback):
            return False
        self._model_override = fallback
        msg = f"{reason}，本节课已临时切换至备用 {fallback}，下节课恢复原设置。"
        await self.record_session_event(self._active_session_id, "engine", msg)
        await self.alert(msg)
        return True

    async def _flush_active_asr(self, sid: str, storage: SessionStorage) -> None:
        end = self._processed_sample
        try:
            out = await self.local_asr.flush(self._asr_config())
            texts, losses, label = out.committed_texts, out.lost_ranges, out.engine_label
        except ASRStepError as e:
            log.error("final window failed: %s", e, exc_info=e.__cause__)
            texts, losses, label = e.salvaged, [*e.lost_ranges, (e.open_start_sample, end)], self._asr_engine_label
        self._queue_results(texts, label, losses, "窗口收尾转写失败")
        self._open_start_sample = end
        self._held_tail = None
        await self._save_results(sid, storage)
        self._save_resume_point(storage)
        await self.broadcast({"type": "draft", "session_id": sid, "draft": {"text": ""}}, transient=True)

    async def _backfill_pending_gaps(self, sid: str, storage: SessionStorage, audio: AudioStore) -> None:
        while await self._backfill_one_slice(sid, storage, audio):
            pass

    async def _backfill_one_slice(
        self, sid: str, storage: SessionStorage, audio: AudioStore, slice_sec: int = 25
    ) -> bool:
        """Transcribe one short piece of the oldest gap, so live captions are never held up for long."""
        gap = next(iter(storage.list_gaps(only_pending=True)), None)
        if gap is None:
            return False
        start, end = int(gap["start_sample"]), int(gap["end_sample"])
        cut = min(end, start + slice_sec * SAMPLE_RATE)
        if end - cut < 2 * SAMPLE_RATE:
            cut = end
        key = (sid, int(gap["id"]))
        try:
            pcm = audio.read_float32_range(start, cut)
            text = await self.local_asr.transcribe_offline(pcm, self._asr_config()) if pcm.size else ""
        except Exception as e:
            self._gap_failures[key] = self._gap_failures.get(key, 0) + 1
            log.error("backfill failed (%s): %s", self._gap_failures[key], e)
            if self._gap_failures[key] >= 3:
                storage.mark_gap(gap["id"], "failed")
            return True
        if text:
            await self._add_line(sid, storage, start, cut, text, "backfill", status="backfilled")
        if cut >= end:
            storage.mark_gap(gap["id"], "done")
        else:
            storage.shrink_gap(gap["id"], cut, cut / SAMPLE_RATE)
        return True

    def _apply_handout_to_asr(self, text: str, terms: list[str]) -> None:
        self.local_asr.set_session_hotwords(terms)
        self.cloud_asr.set_session_handout(text, terms)

    def get_handout(self, session_id: Optional[str]) -> dict[str, Any]:
        if session_id:
            _, storage, _ = self.open_storage(session_id)
            return storage.get_handout()
        return {"text": self._staged_handout_text, "terms": self._staged_handout_terms}

    async def save_handout_text(self, session_id: Optional[str], text: str) -> dict[str, Any]:
        terms = extract_handout_terms(text)
        if session_id:
            _, storage, _ = self.open_storage(session_id)
            res = storage.save_handout(text, terms)
            if session_id == self._active_session_id or not self.is_recording:
                self._apply_handout_to_asr(res["text"], res["terms"])
        else:
            self._staged_handout_text = text.strip()
            self._staged_handout_terms = terms
            self._apply_handout_to_asr(self._staged_handout_text, self._staged_handout_terms)
            res = {"text": self._staged_handout_text, "terms": self._staged_handout_terms}
        await self.broadcast({"type": "handout_updated", "session_id": session_id, "handout": res})
        return res

    async def import_handout_image(
        self, session_id: Optional[str], image_bytes: bytes, suffix: str = ".png"
    ) -> dict[str, Any]:
        import tempfile

        if not self.ocr_bin.exists():
            raise RuntimeError(f"未找到本地 OCR 工具：{self.ocr_bin}")
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
            tf.write(image_bytes)
            tmp_path = tf.name
        try:
            proc = await asyncio.create_subprocess_exec(
                str(self.ocr_bin),
                tmp_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=25.0)
        finally:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass

        raw = out_b.decode("utf-8", errors="ignore").strip()
        try:
            ocr_res = json.loads(raw)
        except Exception:
            raise RuntimeError(f"OCR 识别失败：{err_b.decode('utf-8', errors='ignore')[:200] or raw[:200]}")
        if not ocr_res.get("ok"):
            raise RuntimeError(f"OCR 识别出错：{ocr_res.get('error', '未知错误')}")

        ocr_text = (ocr_res.get("text") or "").strip()
        existing = self.get_handout(session_id).get("text", "").strip()
        combined = f"{existing}\n\n---\n{ocr_text}".strip() if existing and ocr_text else (ocr_text or existing)
        saved = await self.save_handout_text(session_id, combined)
        return {**saved, "ocr_excerpt": ocr_text}

    async def add_board_snapshot(
        self, session_id: str, image_bytes: bytes, suffix: str = ".jpg", note: str = ""
    ) -> dict[str, Any]:
        """Save a board/PPT photo snapped from iPad or Mac, OCR it into live hotwords, and pin it into the timeline."""
        import uuid

        meta, storage, audio = self.open_storage(session_id)
        sdir = Path(meta["dir_path"])
        snap_dir = sdir / "snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)

        sr = audio.sample_rate()
        if self.is_recording and self._active_session_id == session_id:
            cur_sample = audio.total_samples()
            cur_sec = cur_sample / float(sr)
        else:
            segs = storage.get_segments()
            cur_sec = max((float(s.get("end_sec", 0.0)) for s in segs), default=0.0)
            cur_sample = int(cur_sec * sr)

        clean_suffix = suffix.lower() if suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".heic") else ".jpg"
        fname = f"snap_{int(cur_sec):05d}_{uuid.uuid4().hex[:6]}{clean_suffix}"
        abs_path = snap_dir / fname
        abs_path.write_bytes(image_bytes)
        rel_path = f"snapshots/{fname}"

        # Run offline Vision OCR to extract Japanese terms and inject into live ASR + handout
        ocr_text = ""
        new_terms: list[str] = []
        if self.ocr_bin.exists():
            try:
                proc = await asyncio.create_subprocess_exec(
                    str(self.ocr_bin),
                    str(abs_path),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=25.0)
                parsed = json.loads(out_b.decode("utf-8", errors="ignore").strip() or "{}")
                if parsed.get("ok"):
                    ocr_text = (parsed.get("text") or "").strip()
            except Exception:
                pass

        if ocr_text:
            existing = storage.get_handout().get("text", "").strip()
            combined = f"{existing}\n\n---\n[{format_ts(cur_sec)} 板书]\n{ocr_text}".strip() if existing else ocr_text
            handout_res = await self.save_handout_text(session_id, combined)
            new_terms = handout_res.get("terms") or []

        preview_lines = [ln.strip() for ln in ocr_text.splitlines() if ln.strip()]
        summary_txt = note.strip() or (" / ".join(preview_lines[:4])[:140] if preview_lines else "板书 / PPT 截图")
        seg = storage.add_segment(
            start_sample=cur_sample,
            end_sample=cur_sample + 1,
            start_sec=cur_sec,
            end_sec=cur_sec,
            text=summary_txt,
            engine="snapshot",
            status="snapshot",
            image_relpath=rel_path,
        )
        self.index_db.update_meta(session_id, segment_count=storage.get_segment_count())
        await self.broadcast({"type": "segment", "session_id": session_id, "segment": seg})
        return {
            "ok": True,
            "segment": seg,
            "ocr_text": ocr_text,
            "terms": new_terms,
        }

    async def update_handout_terms(self, session_id: Optional[str], terms: list[str]) -> dict[str, Any]:
        cleaned = [t.strip() for t in terms if t and t.strip()][:30]
        cur = self.get_handout(session_id)
        text = cur.get("text", "")
        if session_id:
            _, storage, _ = self.open_storage(session_id)
            res = storage.save_handout(text, cleaned)
            if session_id == self._active_session_id or not self.is_recording:
                self._apply_handout_to_asr(res["text"], res["terms"])
        else:
            self._staged_handout_terms = cleaned
            self._apply_handout_to_asr(self._staged_handout_text, cleaned)
            res = {"text": self._staged_handout_text, "terms": cleaned}
        await self.broadcast({"type": "handout_updated", "session_id": session_id, "handout": res})
        return res

    async def _enqueue_proofread(self, sid: str, seg_id: int) -> None:
        # Bounded queue of 24 segments; drop oldest into deferred set so live tail stays fresh
        while len(self._proofread_queue) >= 24:
            old_sid, old_id, _ = self._proofread_queue.pop(0)
            self._proofread_deferred_ids.setdefault(old_sid, set()).add(old_id)
        self._proofread_queue.append((sid, seg_id, time.time()))
        await self.broadcast(self.current_proofread_payload(sid), transient=True)

    async def _proofread_worker_loop(self) -> None:
        """Incremental real-time proofread + contextual furigana worker powered by persistent Antigravity CLI.

        Dispatches immediately after a 0.25s micro-coalesce window (zero 1.8s idle wait) so new sentences
        stream incrementally into the warm agy session and reuse Prompt Cache (>85% cache hit).
        """
        while True:
            try:
                if not self._proofread_queue:
                    await asyncio.sleep(0.12)
                    continue

                cfg = self.settings_store.current.asr
                if not cfg.enable_realtime_proofread:
                    self._proofread_queue.clear()
                    await asyncio.sleep(0.5)
                    continue

                now = time.time()
                if now < self._refine_circuit_until:
                    rem = int(self._refine_circuit_until - now)
                    self._proofread_paused_reason = f"冷却中（约 {rem}s 后自动恢复）"
                    await asyncio.sleep(1.5)
                    continue
                elif self._proofread_paused_reason.startswith("冷却中"):
                    self._proofread_paused_reason = ""

                # Micro-coalesce 0.25s in case multi-sentence split emitted 2 lines together, then push immediately!
                oldest_age = now - self._proofread_queue[0][2]
                ready = len(self._proofread_queue) >= 2 or oldest_age >= 0.25 or self._stopping
                if not ready:
                    await asyncio.sleep(0.1)
                    continue

                # Take up to 4 contiguous segments belonging to the same session for snappy incremental turnaround
                target_sid = self._proofread_queue[0][0]
                batch_ids: list[int] = []
                remaining: list[tuple[str, int, float]] = []
                for item in self._proofread_queue:
                    if item[0] == target_sid and len(batch_ids) < 4:
                        batch_ids.append(item[1])
                    else:
                        remaining.append(item)
                self._proofread_queue = remaining

                if not batch_ids:
                    continue
                await self._run_proofread_batch(target_sid, batch_ids)
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(1.0)

    async def _run_proofread_batch(self, sid: str, batch_ids: list[int]) -> dict[str, Any]:
        try:
            _, storage, _ = self.open_storage(sid)
        except KeyError:
            return {"ok": False, "updated": 0}

        all_segs = storage.get_segments()
        id_to_idx = {int(s["id"]): idx for idx, s in enumerate(all_segs)}
        batch_segs = [all_segs[id_to_idx[i]] for i in batch_ids if i in id_to_idx]
        # Skip snapshots or already manually edited lines
        batch_segs = [
            s for s in batch_segs
            if not s.get("image_relpath")
            and not s.get("edited_text")
            and not s.get("user_locked")
            and (s.get("text") or "").strip()
        ]
        if not batch_segs:
            await self.broadcast(self.current_proofread_payload(sid), transient=True)
            return {"ok": True, "updated": 0}

        first_idx = id_to_idx[int(batch_segs[0]["id"])]
        last_idx = id_to_idx[int(batch_segs[-1]["id"])]
        ctx_before = [
            (s.get("edited_text") or s.get("text") or "").strip()
            for s in all_segs[max(0, first_idx - 4) : first_idx]
            if not s.get("image_relpath")
        ]
        ctx_after = [
            (s.get("edited_text") or s.get("text") or "").strip()
            for s in all_segs[last_idx + 1 : min(len(all_segs), last_idx + 2)]
            if not s.get("image_relpath")
        ]
        handout = storage.get_handout()

        self._proofread_in_flight_ids.update(int(s["id"]) for s in batch_segs)
        await self.broadcast(self.current_proofread_payload(sid), transient=True)

        updated_count = 0
        try:
            async with self._refine_sem:
                results, engine_label = await self.llm.proofread_batch(
                    settings=self.settings_store.current,
                    batch_items=[{"id": int(s["id"]), "text": s["text"]} for s in batch_segs],
                    context_before=ctx_before,
                    context_after=ctx_after,
                    handout_terms=handout.get("terms") or [],
                    handout_excerpt=handout.get("text") or "",
                    skip_agy=self._proofread_skip_agy,
                    session_id=sid,
                    on_usage=self._make_usage_callback(sid, storage, "proofread"),
                )
            self._proofread_engine_label = engine_label
            self._refine_fail_streak = 0
            self._proofread_paused_reason = ""

            # Refresh segments list for accurate neighbor error-cue checks
            latest_segs = storage.get_segments()
            latest_idx = {int(s["id"]): idx for idx, s in enumerate(latest_segs)}

            def furigana_cb(t: str) -> str:
                return self.annotate_text_offline(storage, t)

            for item in results:
                seg_id = int(item["id"])
                pos = latest_idx.get(seg_id)
                prev_t = ""
                next_t = ""
                if pos is not None:
                    if pos > 0:
                        prev_t = (latest_segs[pos - 1].get("edited_text") or latest_segs[pos - 1].get("text") or "")
                    if pos + 1 < len(latest_segs):
                        next_t = (latest_segs[pos + 1].get("edited_text") or latest_segs[pos + 1].get("text") or "")
                updated = storage.refine_segment(
                    seg_id,
                    item["text"],
                    ruby_text=item.get("ruby") or None,
                    prev_text=prev_t,
                    next_text=next_t,
                    handout_terms=handout.get("terms") or [],
                    furigana_fn=furigana_cb,
                )
                if updated:
                    updated_count += 1
                    await self.broadcast({"type": "segment_updated", "session_id": sid, "segment": updated})
                self._proofread_deferred_ids.get(sid, set()).discard(seg_id)

            # Second pass: apply safe automatic boundary corrections (merge_with_prev / split_texts)
            import difflib
            for item in results:
                seg_id = int(item["id"])
                if item.get("merge_with_prev"):
                    cur_segs = storage.get_segments()
                    pos_map = {int(s["id"]): i for i, s in enumerate(cur_segs)}
                    pos = pos_map.get(seg_id)
                    if pos is not None and pos > 0:
                        prev_s = cur_segs[pos - 1]
                        cur_s = cur_segs[pos]
                        gap_sec = float(cur_s["start_sec"]) - float(prev_s["end_sec"])
                        prev_txt = (prev_s.get("edited_text") or prev_s.get("text") or "").strip()
                        cur_txt = (cur_s.get("edited_text") or cur_s.get("text") or "").strip()
                        can_merge = (
                            not prev_s.get("image_relpath")
                            and not cur_s.get("image_relpath")
                            and not prev_s.get("edited_text")
                            and not cur_s.get("edited_text")
                            and not prev_s.get("user_locked")
                            and not cur_s.get("user_locked")
                            and prev_s.get("status") != "refine_conflict"
                            and cur_s.get("status") != "refine_conflict"
                            and gap_sec <= 4.0
                            and (len(prev_txt) + len(cur_txt)) <= 140
                        )
                        if can_merge:
                            kept = storage.merge_segments(
                                int(prev_s["id"]),
                                seg_id,
                                is_manual=False,
                                furigana_fn=furigana_cb,
                            )
                            if kept:
                                updated_count += 1
                                self.index_db.update_meta(sid, segment_count=storage.get_segment_count())
                                await self.broadcast(
                                    {
                                        "type": "segment_merged",
                                        "session_id": sid,
                                        "kept": kept,
                                        "removed_id": seg_id,
                                    }
                                )
                                continue

                split_texts = item.get("split_texts") or []
                if len(split_texts) >= 2:
                    cur_s = storage.get_segment(seg_id)
                    if (
                        cur_s
                        and not cur_s.get("image_relpath")
                        and not cur_s.get("edited_text")
                        and not cur_s.get("user_locked")
                        and cur_s.get("status") != "refine_conflict"
                    ):
                        base_txt = (cur_s.get("text") or "").strip()
                        joined_split = "".join(split_texts).strip()
                        sim = difflib.SequenceMatcher(None, base_txt, joined_split).ratio() if base_txt else 0.0
                        if len(base_txt) >= 22 and sim >= 0.92:
                            created = storage.split_segment(
                                seg_id,
                                explicit_parts=split_texts,
                                is_manual=False,
                                furigana_fn=furigana_cb,
                            )
                            if created and len(created) >= 2:
                                updated_count += 1
                                self.index_db.update_meta(sid, segment_count=storage.get_segment_count())
                                await self.broadcast(
                                    {
                                        "type": "segment_split",
                                        "session_id": sid,
                                        "original_id": seg_id,
                                        "segments": created,
                                    }
                                )
            return {"ok": True, "updated": updated_count, "engine": engine_label}
        except Exception as e:
            err_str = str(e)
            self._refine_fail_streak += 1
            for s in batch_segs:
                self._proofread_deferred_ids.setdefault(sid, set()).add(int(s["id"]))
            if "region" in err_str.lower() or "登录已过期" in err_str or "authentication" in err_str.lower():
                self._proofread_paused_reason = err_str[:60]
                if self.settings_store.current.asr.proofread_fallback_codex:
                    self._proofread_skip_agy = True
                else:
                    self._refine_circuit_until = time.time() + 180.0
                    await self.broadcast(
                        {
                            "type": "alert",
                            "message": f"反重力实时改写暂时不可用（{err_str[:90]}），本地转写与离线振假名继续正常运行。",
                        }
                    )
            elif self._refine_fail_streak >= 3:
                self._refine_circuit_until = time.time() + 180.0
                self._refine_fail_streak = 0
                self._proofread_paused_reason = "连续 3 次异常，已冷却 3 分钟"
                await self.broadcast(
                    {
                        "type": "alert",
                        "message": f"后台反重力实时改写连续 3 次异常（{err_str[:80]}），已暂停 3 分钟，本地字幕与录音不受影响。",
                    }
                )
            return {"ok": False, "error": err_str, "updated": 0}
        finally:
            for s in batch_segs:
                self._proofread_in_flight_ids.discard(int(s["id"]))
            await self.broadcast(self.current_proofread_payload(sid), transient=True)

    async def proofread_pending_segments(self, sid: str) -> dict[str, Any]:
        """Post-class batch trigger: run agy proofread + contextual furigana on all unprocessed/deferred lines."""
        _, storage, _ = self.open_storage(sid)
        segs = storage.get_segments()
        deferred = self._proofread_deferred_ids.get(sid, set())
        target_ids = [
            int(s["id"])
            for s in segs
            if not s.get("image_relpath")
            and not s.get("edited_text")
            and not s.get("user_locked")
            and (int(s["id"]) in deferred or s.get("status") in ("final", "backfilled"))
        ]
        if not target_ids:
            return {"ok": True, "processed": 0, "updated": 0}
        self._refine_circuit_until = 0.0
        self._proofread_paused_reason = ""
        total_updated = 0
        for i in range(0, len(target_ids), 8):
            chunk = target_ids[i : i + 8]
            res = await self._run_proofread_batch(sid, chunk)
            total_updated += int(res.get("updated", 0))
            if not res.get("ok"):
                return {"ok": False, "processed": i, "updated": total_updated, "error": res.get("error", "")}
        return {"ok": True, "processed": len(target_ids), "updated": total_updated}

    async def merge_segment_with_prev(self, session_id: str, segment_id: int) -> dict[str, Any]:
        _, storage, _ = self.open_storage(session_id)
        segs = storage.get_segments()
        pos = next((i for i, s in enumerate(segs) if int(s["id"]) == int(segment_id)), None)
        if pos is None:
            raise KeyError("找不到该字幕行")
        if pos == 0:
            raise RuntimeError("这是第一句，没有上一句可以合并。")
        prev_seg = segs[pos - 1]
        cur_seg = segs[pos]
        if prev_seg.get("image_relpath") or cur_seg.get("image_relpath"):
            raise RuntimeError("板书截图卡片不能与普通字幕合并。")

        kept = storage.merge_segments(
            int(prev_seg["id"]),
            int(cur_seg["id"]),
            is_manual=True,
            furigana_fn=lambda t: self.annotate_text_offline(storage, t),
        )
        if not kept:
            raise RuntimeError("合并失败，请重试。")
        self.index_db.update_meta(session_id, segment_count=storage.get_segment_count())
        await self.broadcast(
            {"type": "segment_merged", "session_id": session_id, "kept": kept, "removed_id": int(cur_seg["id"])}
        )
        await self.broadcast(self.current_proofread_payload(session_id), transient=True)
        return {"ok": True, "kept": kept, "removed_id": int(cur_seg["id"])}

    async def split_segment_manual(
        self, session_id: str, segment_id: int, split_index: int
    ) -> dict[str, Any]:
        _, storage, _ = self.open_storage(session_id)
        created = storage.split_segment(
            int(segment_id),
            split_index=int(split_index),
            is_manual=True,
            furigana_fn=lambda t: self.annotate_text_offline(storage, t),
        )
        if not created or len(created) < 2:
            raise RuntimeError("拆分位置无效，请将光标放在句子中间后重试。")
        self.index_db.update_meta(session_id, segment_count=storage.get_segment_count())
        await self.broadcast(
            {
                "type": "segment_split",
                "session_id": session_id,
                "original_id": int(segment_id),
                "segments": created,
            }
        )
        await self.broadcast(self.current_proofread_payload(session_id), transient=True)
        return {"ok": True, "original_id": int(segment_id), "segments": created}

    async def reproofread_segment(
        self, session_id: str, segment_id: int, *, hint: str = ""
    ) -> dict[str, Any]:
        """On-demand deep re-proofread for a single segment with full surrounding before+after context."""
        _, storage, _ = self.open_storage(session_id)
        all_segs = storage.get_segments()
        pos = next((i for i, s in enumerate(all_segs) if int(s["id"]) == int(segment_id)), None)
        if pos is None:
            raise KeyError("找不到该字幕行")
        seg = all_segs[pos]
        if seg.get("image_relpath"):
            raise RuntimeError("板书截图卡片不支持文字重改。")

        cur_text = (seg.get("edited_text") or seg.get("text") or "").strip()
        if not cur_text:
            raise RuntimeError("该句为空，无法重改。")
        start_version = int(seg.get("version") or 1)

        ctx_before = [
            (s.get("edited_text") or s.get("text") or "").strip()
            for s in all_segs[max(0, pos - 6) : pos]
            if not s.get("image_relpath")
        ]
        ctx_after = [
            (s.get("edited_text") or s.get("text") or "").strip()
            for s in all_segs[pos + 1 : min(len(all_segs), pos + 5)]
            if not s.get("image_relpath")
        ]
        handout = storage.get_handout()

        # Reset circuit breaker on explicit user request so manual retry always runs
        self._refine_circuit_until = 0.0
        self._proofread_paused_reason = ""
        self._proofread_in_flight_ids.add(int(segment_id))
        await self.broadcast(self.current_proofread_payload(session_id), transient=True)
        try:
            async with self._reproofread_sem:
                results, engine_label = await self.llm.proofread_batch(
                    settings=self.settings_store.current,
                    batch_items=[{"id": int(segment_id), "text": cur_text}],
                    context_before=ctx_before,
                    context_after=ctx_after,
                    handout_terms=handout.get("terms") or [],
                    handout_excerpt=handout.get("text") or "",
                    skip_agy=self._proofread_skip_agy,
                    force_deep=True,
                    user_hint=hint,
                    session_id=session_id,
                    on_usage=self._make_usage_callback(session_id, storage, "reproofread"),
                )
            self._proofread_engine_label = engine_label
            self._refine_fail_streak = 0
            item = results[0]
            prev_t = ctx_before[-1] if ctx_before else ""
            next_t = ctx_after[0] if ctx_after else ""

            def furigana_cb(t: str) -> str:
                return self.annotate_text_offline(storage, t)

            # If the user already accepted/dismissed/edited this sentence while AI was running, respect their decision!
            latest_before_write = storage.get_segment(int(segment_id))
            if not latest_before_write or int(latest_before_write.get("version") or 1) != start_version:
                return {
                    "ok": True,
                    "changed": False,
                    "skipped_due_to_user_action": True,
                    "segment": latest_before_write or seg,
                    "engine": engine_label,
                }

            updated = storage.refine_segment(
                int(segment_id),
                item["text"],
                ruby_text=item.get("ruby") or None,
                prev_text=prev_t,
                next_text=next_t,
                handout_terms=handout.get("terms") or [],
                furigana_fn=furigana_cb,
                allow_locked=True,
            )
            self._proofread_deferred_ids.get(session_id, set()).discard(int(segment_id))
            if updated:
                await self.broadcast({"type": "segment_updated", "session_id": session_id, "segment": updated})
                changed = (
                    updated.get("status") == "refine_conflict"
                    or (updated.get("text") or "").strip() != cur_text
                )
                return {"ok": True, "changed": changed, "segment": updated, "engine": engine_label}
            latest = storage.get_segment(int(segment_id)) or seg
            return {"ok": True, "changed": False, "segment": latest, "engine": engine_label}
        finally:
            self._proofread_in_flight_ids.discard(int(segment_id))
            await self.broadcast(self.current_proofread_payload(session_id), transient=True)

    # --- Metrics Broadcast ---

    def current_metrics_payload(self) -> dict[str, Any]:
        ev = self._telemetry()
        dur = float(ev.get("duration_sec", 0.0))
        total_s = int(ev.get("total_samples", 0))
        sr = 16000
        lag = max(0.0, (total_s - self._processed_sample) / float(sr)) if self.is_recording else 0.0
        last_saved_ts = ev.get("last_saved_ts")
        ago = max(0.0, time.time() - float(last_saved_ts)) if last_saved_ts else None

        pending_gap_sec = 0.0
        if self._active_storage:
            for g in self._active_storage.list_gaps():
                if g["status"] == "done":
                    continue
                pending_gap_sec += max(0.0, float(g["end_sec"]) - float(g["start_sec"]))

        return {
            "type": "metrics",
            "recording": self.is_recording,
            "recorder_problem": self.recorder.problem,
            "session_id": self._active_session_id,
            "capture_source": self._active_capture_source if self.is_recording else self.settings_store.current.asr.capture_source,
            "capture_app_bundle": self._active_capture_app if self.is_recording else self.settings_store.current.asr.capture_app_bundle,
            "duration_sec": dur,
            "rms": float(ev.get("rms", 0.0)) if self.is_recording else 0.0,
            "last_saved_ago_sec": ago,
            "disk_free_gb": ev.get("disk_free_gb"),
            "asr_state": self.local_asr.state if self.settings_store.current.asr.provider == "local_qwen3" else "ready",
            "asr_engine_label": self._asr_engine_label,
            "asr_lag_sec": round(lag, 1),
            "pending_gap_sec": round(pending_gap_sec, 1),
        }

    async def _metrics_loop(self) -> None:
        while True:
            try:
                payload = self.current_metrics_payload()
                await self.broadcast(payload, transient=True)
                if self.is_recording and self.recorder.manifest is self._telemetry():
                    ev = self._telemetry()
                    await self._check_level(
                        float(payload["rms"]),
                        quiet_sec=float(ev.get("quiet_sec") or 0.0),
                        zero_signal_sec=float(ev.get("zero_signal_sec") or 0.0),
                    )
                # Warn if disk space drops below 1.5 GB during recording
                free_gb = payload.get("disk_free_gb")
                if self.is_recording and free_gb is not None and 0 <= free_gb < 1.5:
                    if time.time() - self._last_disk_alert_ts > 120:
                        self._last_disk_alert_ts = time.time()
                        await self.alert(
                            f"磁盘剩余空间仅 {free_gb:.2f} GB，请注意及时清理以免长课录音中断。", critical=True
                        )
            except Exception:
                log.exception("metrics loop error")
            await asyncio.sleep(0.5)

    def _check_disk_space_warning(self, path: Path) -> None:
        try:
            st = os.statvfs(str(path))
            free_gb = (st.f_bavail * st.f_frsize) / (1024**3)
            need_gb = (self.settings_store.current.expected_hours * 115.0 * 2.0) / 1024.0
            if free_gb < max(1.0, need_gb):
                asyncio.create_task(
                    self.broadcast(
                        {
                            "type": "alert",
                            "message": f"磁盘可用空间 {free_gb:.1f} GB，建议保留至少 {max(1.5, need_gb):.1f} GB 以完整容纳 4 小时录音与副本。",
                        }
                    )
                )
        except Exception:
            pass

    # --- Lookups (Save First, Stream Answer Immediately) ---

    async def create_and_run_lookup(
        self,
        session_id: str,
        *,
        segment_id: Optional[int],
        timestamp_sec: float,
        selected_text: str,
        sentence_text: str,
        action: str,
        question: str,
        scope: str = "standard",
    ) -> dict[str, Any]:
        _, storage, _ = self.open_storage(session_id)
        settings = self.settings_store.current
        ctx_before, ctx_after = storage.get_context_around(
            segment_id=segment_id,
            timestamp_sec=timestamp_sec,
            before=settings.context_window_before,
            after=settings.context_window_after,
            scope=scope,
        )
        target = self.llm.resolve_target(settings, "lookup")
        item = storage.create_lookup(
            segment_id=segment_id,
            timestamp_sec=timestamp_sec,
            selected_text=selected_text,
            sentence_text=sentence_text,
            action=action,
            question=question,
            context_before=ctx_before,
            context_after=ctx_after,
            provider=target.provider,
            model=target.model,
        )
        self.index_db.update_meta(session_id, lookup_count=len(storage.list_lookups()))
        await self.broadcast({"type": "lookup_update", "session_id": session_id, "lookup": item})
        asyncio.create_task(self._stream_lookup_task(session_id, storage, item["id"]))
        return item

    async def retry_lookup(
        self,
        session_id: str,
        lookup_id: str,
        *,
        sentence_text: Optional[str] = None,
        refresh_context: bool = True,
        scope: str = "standard",
    ) -> dict[str, Any]:
        _, storage, _ = self.open_storage(session_id)
        item = storage.get_lookup(lookup_id)
        if not item:
            raise KeyError("找不到该条疑难记录")
        settings = self.settings_store.current
        ctx_b = item["context_before"]
        ctx_a = item["context_after"]
        if refresh_context:
            ctx_b, ctx_a = storage.get_context_around(
                segment_id=item.get("segment_id"),
                timestamp_sec=float(item.get("timestamp_sec", 0)),
                before=settings.context_window_before,
                after=settings.context_window_after,
                scope=scope,
            )
        target = self.llm.resolve_target(settings, "lookup")
        updated = storage.update_lookup(
            lookup_id,
            sentence_text=sentence_text if sentence_text else item["sentence_text"],
            context_before=ctx_b,
            context_after=ctx_a,
            answer_md="",
            status="pending",
            error_msg="",
            provider=target.provider,
            model=target.model,
        )
        assert updated is not None
        asyncio.create_task(self._stream_lookup_task(session_id, storage, lookup_id))
        return updated

    async def followup_lookup(
        self,
        session_id: str,
        lookup_id: str,
        *,
        question: str,
        scope: str = "standard",
    ) -> dict[str, Any]:
        _, storage, _ = self.open_storage(session_id)
        item = storage.get_lookup(lookup_id)
        if not item:
            raise KeyError("找不到该条疑难记录")
        settings = self.settings_store.current
        ctx_b, ctx_a = storage.get_context_around(
            segment_id=item.get("segment_id"),
            timestamp_sec=float(item.get("timestamp_sec", 0)),
            before=settings.context_window_before,
            after=settings.context_window_after,
            scope=scope,
        )
        target = self.llm.resolve_target(settings, "lookup")
        prev_md = (item.get("answer_md") or "").rstrip()
        prefix_md = f"{prev_md}\n\n---\n\n**追问：** {question.strip()}\n\n" if prev_md else f"**追问：** {question.strip()}\n\n"
        updated = storage.update_lookup(
            lookup_id,
            context_before=ctx_b,
            context_after=ctx_a,
            answer_md=prefix_md,
            status="streaming",
            error_msg="",
            provider=target.provider,
            model=target.model,
        )
        assert updated is not None
        asyncio.create_task(
            self._stream_followup_task(session_id, storage, lookup_id, prev_md, prefix_md, question.strip())
        )
        return updated

    async def _stream_followup_task(
        self,
        session_id: str,
        storage: SessionStorage,
        lookup_id: str,
        prev_md: str,
        prefix_md: str,
        followup_question: str,
    ) -> None:
        item = storage.get_lookup(lookup_id)
        if not item:
            return
        settings = self.settings_store.current
        user_prompt = build_followup_user_prompt(
            selected_text=item["selected_text"],
            sentence_text=item["sentence_text"],
            timestamp_sec=float(item["timestamp_sec"]),
            previous_answer=prev_md,
            followup_question=followup_question,
            context_before=item.get("context_before", []),
            context_after=item.get("context_after", []),
        )
        acc: list[str] = []
        last_push = 0.0
        used_prov = item.get("provider", "")
        used_model = item.get("model", "")
        try:
            async for delta, prov, mod in self.llm.stream_with_fallback(
                settings=settings,
                purpose="lookup",
                system_prompt=LOOKUP_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                on_usage=self._make_usage_callback(session_id, storage, "lookup"),
            ):
                used_prov, used_model = prov, mod
                acc.append(delta)
                now = time.time()
                if now - last_push >= 0.08:
                    last_push = now
                    combined = prefix_md + "".join(acc)
                    updated = storage.update_lookup(
                        lookup_id, answer_md=combined, status="streaming", provider=used_prov, model=used_model
                    )
                    if updated:
                        await self.broadcast(
                            {"type": "lookup_update", "session_id": session_id, "lookup": updated}, transient=True
                        )
            done_item = storage.update_lookup(
                lookup_id,
                answer_md=prefix_md + "".join(acc).strip(),
                status="done",
                provider=used_prov,
                model=used_model,
            )
            if done_item:
                await self.broadcast(
                    {"type": "lookup_update", "session_id": session_id, "lookup": done_item}
                )
        except Exception as e:
            err_item = storage.update_lookup(
                lookup_id,
                answer_md=prefix_md + "".join(acc),
                status="error",
                error_msg=str(e),
                provider=used_prov,
                model=used_model,
            )
            if err_item:
                await self.broadcast(
                    {"type": "lookup_update", "session_id": session_id, "lookup": err_item}
                )

    async def retry_all_failed_lookups(self, session_id: str) -> list[dict[str, Any]]:
        _, storage, _ = self.open_storage(session_id)
        items = [x for x in storage.list_lookups() if x.get("status") in ("error", "pending")]
        restarted = []
        for item in items:
            upd = await self.retry_lookup(session_id, item["id"], refresh_context=True)
            restarted.append(upd)
        return restarted

    async def _stream_lookup_task(
        self, session_id: str, storage: SessionStorage, lookup_id: str
    ) -> None:
        item = storage.get_lookup(lookup_id)
        if not item:
            return
        settings = self.settings_store.current
        user_prompt = build_lookup_user_prompt(
            action=item["action"],
            selected_text=item["selected_text"],
            sentence_text=item["sentence_text"],
            timestamp_sec=float(item["timestamp_sec"]),
            question=item.get("question", ""),
            context_before=item.get("context_before", []),
            context_after=item.get("context_after", []),
            handout_text=storage.get_handout().get("text", ""),
        )
        acc: list[str] = []
        last_push = 0.0
        used_prov = item.get("provider", "")
        used_model = item.get("model", "")
        try:
            storage.update_lookup(lookup_id, status="streaming")
            async for delta, prov, mod in self.llm.stream_with_fallback(
                settings=settings,
                purpose="lookup",
                system_prompt=LOOKUP_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                on_usage=self._make_usage_callback(session_id, storage, "lookup"),
            ):
                used_prov, used_model = prov, mod
                acc.append(delta)
                now = time.time()
                if now - last_push >= 0.08:
                    last_push = now
                    text = "".join(acc)
                    updated = storage.update_lookup(
                        lookup_id, answer_md=text, status="streaming", provider=used_prov, model=used_model
                    )
                    if updated:
                        await self.broadcast(
                            {"type": "lookup_update", "session_id": session_id, "lookup": updated}, transient=True
                        )

            final_text = "".join(acc).strip()
            done_item = storage.update_lookup(
                lookup_id, answer_md=final_text, status="done", provider=used_prov, model=used_model
            )
            if done_item:
                await self.broadcast(
                    {"type": "lookup_update", "session_id": session_id, "lookup": done_item}
                )
        except Exception as e:
            err_item = storage.update_lookup(
                lookup_id,
                answer_md="".join(acc),
                status="error",
                error_msg=str(e),
                provider=used_prov,
                model=used_model,
            )
            if err_item:
                await self.broadcast(
                    {"type": "lookup_update", "session_id": session_id, "lookup": err_item}
                )

    # --- Summaries (Checkpoint & Final Resumable Map-Reduce) ---

    async def start_summary(self, session_id: str, kind: str = "final") -> dict[str, Any]:
        _, storage, _ = self.open_storage(session_id)
        settings = self.settings_store.current
        segs = storage.get_segments()
        end_sec = max((float(s.get("end_sec", 0)) for s in segs), default=0.0)
        missing = [g for g in storage.list_gaps() if g.get("status") != "done"]
        target = self.llm.resolve_target(settings, "summary")

        # Reuse previous failed summary's chunk cache if resuming
        prev_cache: dict[str, str] = {}
        existing = storage.list_summaries()
        if existing and existing[0].get("status") == "error" and existing[0].get("kind") == kind:
            prev_cache = existing[0].get("chunk_cache") or {}

        summary = storage.create_summary(
            kind=kind,
            start_sec=0.0,
            end_sec=end_sec,
            missing_ranges=missing,
            provider=target.provider,
            model=target.model,
        )
        asyncio.create_task(
            self._run_summary_task(session_id, storage, summary["id"], missing, prev_cache)
        )
        return summary

    async def _run_summary_task(
        self,
        session_id: str,
        storage: SessionStorage,
        summary_id: str,
        missing_ranges: list[dict[str, Any]],
        prev_cache: dict[str, str],
    ) -> None:
        settings = self.settings_store.current
        segs = storage.get_segments()
        lookups = storage.list_lookups()
        last_push = 0.0

        async def on_progress(stage: str, md: Optional[str], chunk_cache: Optional[dict[str, str]] = None) -> None:
            nonlocal last_push
            if chunk_cache is not None:
                storage.update_summary(summary_id, chunk_cache=chunk_cache)
            now = time.time()
            if md is None or (now - last_push) >= 0.12:
                last_push = now
                await self.broadcast(
                    {
                        "type": "summary_progress",
                        "session_id": session_id,
                        "summary_id": summary_id,
                        "stage": stage,
                        "markdown": md,
                    },
                    transient=True,
                )

        try:
            final_md, cache, prov, mod = await self.llm.generate_summary(
                settings=settings,
                segments=segs,
                lookups=lookups,
                missing_ranges=missing_ranges,
                existing_chunk_cache=prev_cache,
                on_progress=on_progress,
                on_usage=self._make_usage_callback(session_id, storage, "summary"),
            )
            done = storage.update_summary(
                summary_id, markdown=final_md, status="done", chunk_cache=cache
            )
            if done:
                done["provider"] = prov
                done["model"] = mod
                await self.broadcast(
                    {"type": "summary_update", "session_id": session_id, "summary": done}
                )
        except Exception as e:
            err = storage.update_summary(summary_id, status="error", error_msg=str(e))
            if err:
                await self.broadcast(
                    {"type": "summary_update", "session_id": session_id, "summary": err}
                )

    async def shutdown(self, *, end_class: bool) -> None:
        """end_class: the user is quitting. Otherwise leave the recorder running for the next backend."""
        tasks = [self._recovery_task]
        if self._recovery_task:
            self._recovery_task.cancel()
        if end_class and not self.is_recording:
            await self.recorder.stop_leftover()
        if self.is_recording:
            if end_class:
                await self.stop_recording(quitting=True)
            else:
                log.warning("backend stopping during a class; the recorder keeps running")
                await self.recorder.detach()
                tasks.append(self._asr_loop_task)
        tasks += [self._proofread_task, self._metrics_task]
        self.close_clients(1001)  # pages waiting for events would otherwise block the server's exit
        live = [t for t in tasks if t and not t.done()]
        for t in live:
            t.cancel()
        await asyncio.gather(*live, return_exceptions=True)
        for st in list(self._storage_cache.values()):
            try:
                st.sync_transcript_md()
            except Exception:
                pass
        self.furigana.close()
        await self.llm.close()
