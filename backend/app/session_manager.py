from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

from .asr_engine import CloudChunkedASREngine, LocalQwen3ASREngine, extract_handout_terms
from .audio_store import AudioStore
from .config import SettingsStore, detect_google_drive_archive_dir
from .furigana import FuriganaAnnotator
from .llm_engine import (
    LLMEngine,
    LOOKUP_SYSTEM_PROMPT,
    build_followup_user_prompt,
    build_lookup_user_prompt,
)
from .storage import (
    SessionIndexDB,
    SessionStorage,
    build_archive_folder_name,
    build_lesson_title,
    format_ts,
)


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

        self._ws_clients: set[asyncio.Queue] = set()
        self._event_seq: int = 0
        self._event_ring: deque[dict[str, Any]] = deque(maxlen=400)
        self._active_session_id: Optional[str] = None
        self._active_storage: Optional[SessionStorage] = None
        self._active_audio: Optional[AudioStore] = None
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
        self._refine_pending: int = 0
        self._refine_fail_streak: int = 0
        self._refine_circuit_until: float = 0.0
        self._last_watchdog_samples: int = -1
        self._last_watchdog_ts: float = 0.0
        self._stall_alert_sent: bool = False
        self._recorder_proc: Optional[asyncio.subprocess.Process] = None
        self._recorder_reader_task: Optional[asyncio.Task] = None
        self._asr_loop_task: Optional[asyncio.Task] = None
        self._metrics_task: Optional[asyncio.Task] = None

        self._processed_sample: int = 0
        self._last_recorder_event: dict[str, Any] = {}
        self._consecutive_asr_failures: int = 0
        self._lag_over_limit_count: int = 0
        self._silence_alert_sent: bool = False
        self._low_rms_since: Optional[float] = None
        self._last_disk_alert_ts: float = 0.0
        self._asr_engine_label: str = "本地 Qwen3 1.7B"
        self._cloud_fallback_active: bool = False
        self._stopping: bool = False

    # --- WebSocket PubSub ---

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._ws_clients.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._ws_clients.discard(q)

    async def broadcast(self, event: dict[str, Any]) -> None:
        self._event_seq += 1
        ev = {**event, "seq": self._event_seq}
        if ev.get("type") not in ("metrics", "draft"):
            self._event_ring.append(ev)
        dead = []
        for q in list(self._ws_clients):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self._ws_clients.discard(q)

    def replay_events_since(self, last_seq: int) -> list[dict[str, Any]]:
        if last_seq <= 0:
            return []
        return [ev for ev in self._event_ring if int(ev.get("seq", 0)) > last_seq]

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

    async def warmup_asr(self) -> dict[str, Any]:
        cfg = self.settings_store.current.asr
        if cfg.provider == "local_qwen3":
            self._asr_engine_label = (
                "本地 Qwen3 0.6B" if "0.6B" in cfg.local_model else "本地 Qwen3 1.7B"
            )
            await self.broadcast(self.current_metrics_payload())
            res = await self.local_asr.warmup(cfg.local_model)
            await self.broadcast(self.current_metrics_payload())
            return res
        ok, msg = await self.cloud_asr.check_available(cfg)
        return {"ok": ok, "model": cfg.provider, "elapsed_sec": 0.0, "error": "" if ok else msg}

    def start_background_tasks(self) -> None:
        if self._metrics_task is None or self._metrics_task.done():
            self._metrics_task = asyncio.create_task(self._metrics_loop())
        if self._proofread_task is None or self._proofread_task.done():
            self._proofread_task = asyncio.create_task(self._proofread_worker_loop())
        # Pre-warm local Qwen3-ASR in background at startup
        if self.settings_store.current.asr.provider == "local_qwen3":
            asyncio.create_task(self.warmup_asr())

    # --- Session Lifecycle ---

    @property
    def active_session_id(self) -> Optional[str]:
        return self._active_session_id

    @property
    def is_recording(self) -> bool:
        return self._recorder_proc is not None and self._recorder_proc.returncode is None

    def open_storage(self, session_id: str) -> tuple[dict[str, Any], SessionStorage, AudioStore]:
        meta = self.index_db.get_session(session_id)
        if not meta:
            raise KeyError(f"课程不存在：{session_id}")
        sdir = Path(meta["dir_path"])
        return meta, SessionStorage(sdir), AudioStore(sdir)

    async def start_recording(
        self,
        *,
        title: Optional[str] = None,
        lesson_num: Optional[int] = None,
        topic: str = "",
        simulate_wav: Optional[str] = None,
        simulate_speed: float = 1.0,
    ) -> dict[str, Any]:
        if self.is_recording:
            return self.index_db.get_session(self._active_session_id)  # type: ignore

        meta = self.index_db.create_session(title=title, lesson_num=lesson_num, topic=topic)
        sdir = Path(meta["dir_path"])
        self._active_session_id = meta["id"]
        self._active_storage = SessionStorage(sdir)
        self._active_audio = AudioStore(sdir)
        self._processed_sample = 0
        self._consecutive_asr_failures = 0
        self._lag_over_limit_count = 0
        self._cloud_fallback_active = False
        self._low_rms_since = None
        self._silence_alert_sent = False
        self._last_watchdog_samples = 0
        self._last_watchdog_ts = time.time()
        self._stall_alert_sent = False
        self._refine_fail_streak = 0
        self._refine_circuit_until = 0.0
        self._proofread_skip_agy = False
        self._proofread_paused_reason = ""
        self._proofread_engine_label = "反重力 agy"
        self._proofread_queue = []
        self._proofread_in_flight_ids.clear()
        self._stopping = False
        self.local_asr.reset_stream()

        # Carry over any pre-loaded handout imported before pressing Start Class
        if self._staged_handout_text or self._staged_handout_terms:
            self._active_storage.save_handout(self._staged_handout_text, self._staged_handout_terms)
            self._apply_handout_to_asr(self._staged_handout_text, self._staged_handout_terms)
        else:
            self._apply_handout_to_asr("", [])

        # Check disk space before starting
        self._check_disk_space_warning(sdir)

        cmd = [
            str(self.recorder_bin),
            "--session-dir",
            str(sdir),
            "--segment-seconds",
            "600",
            "--sample-rate",
            "16000",
        ]
        dev_uid = self.settings_store.current.asr.device_uid
        if dev_uid and not simulate_wav:
            cmd.extend(["--device-uid", dev_uid])
        if simulate_wav:
            cmd.extend(["--simulate-wav", simulate_wav, "--speed", str(simulate_speed)])

        # Spawn recorder in its own process group so UI refresh / ASR crash never kills capture
        self._recorder_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self._recorder_reader_task = asyncio.create_task(self._read_recorder_stdout())
        self._asr_loop_task = asyncio.create_task(self._asr_processing_loop())
        await self.broadcast({"type": "session_started", "session": meta})
        await self.broadcast(self.current_metrics_payload())
        return meta

    async def stop_recording(self, generate_summary: bool = False) -> dict[str, Any]:
        self._stopping = True
        sid = self._active_session_id
        if self._recorder_proc and self._recorder_proc.returncode is None:
            try:
                self._recorder_proc.send_signal(signal.SIGTERM)
                await asyncio.wait_for(self._recorder_proc.wait(), timeout=5.0)
            except Exception:
                try:
                    self._recorder_proc.kill()
                except Exception:
                    pass
        self._recorder_proc = None

        if self._asr_loop_task and not self._asr_loop_task.done():
            try:
                await asyncio.wait_for(self._asr_loop_task, timeout=25.0)
            except asyncio.TimeoutError:
                self._asr_loop_task.cancel()

        # Backfill any pending gaps before summarizing
        if sid and self._active_storage and self._active_audio:
            await self._backfill_pending_gaps(sid, self._active_storage, self._active_audio)
            # Wait up to 28s for final real-time proofread batch to settle before summary
            if self.settings_store.current.asr.enable_realtime_proofread:
                deadline = time.time() + 28.0
                while time.time() < deadline:
                    has_pending = any(qsid == sid for qsid, _, _ in self._proofread_queue)
                    if not has_pending and not self._proofread_in_flight_ids:
                        break
                    await asyncio.sleep(0.35)
            dur = self._active_audio.total_samples() / float(self._active_audio.sample_rate())
            self.index_db.update_meta(
                sid,
                status="completed",
                duration_sec=dur,
                segment_count=self._active_storage.get_segment_count(),
                lookup_count=len(self._active_storage.list_lookups()),
            )

        await self.broadcast(self.current_metrics_payload())
        if sid:
            await self.broadcast(self.current_proofread_payload(sid))

        summary_obj = None
        if generate_summary and sid:
            summary_obj = await self.start_summary(sid, kind="final")
        return {"session_id": sid, "summary": summary_obj}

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

    # --- Recorder Stdout Telemetry ---

    async def _read_recorder_stdout(self) -> None:
        proc = self._recorder_proc
        if not proc or not proc.stdout:
            return
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                ev_type = ev.get("type")
                if ev_type == "progress":
                    self._last_recorder_event = ev
                    rms = float(ev.get("rms", 0.0))
                    now = time.time()
                    if rms < 0.0008:
                        if self._low_rms_since is None:
                            self._low_rms_since = now
                        elif (now - self._low_rms_since) >= 18.0 and not self._silence_alert_sent:
                            self._silence_alert_sent = True
                            await self.broadcast(
                                {
                                    "type": "alert",
                                    "message": "麦克风音量持续接近零，请检查系统麦克风权限或是否选对了输入设备。",
                                }
                            )
                    else:
                        self._low_rms_since = None
                        self._silence_alert_sent = False
                elif ev_type == "error":
                    await self.broadcast(
                        {"type": "alert", "message": f"录音异常：{ev.get('message', '')}"}
                    )
        except asyncio.CancelledError:
            pass

    # --- Streaming ASR Worker Loop ---

    async def _asr_processing_loop(self) -> None:
        sid = self._active_session_id
        storage = self._active_storage
        audio = self._active_audio
        if not sid or not storage or not audio:
            return

        sr = 16000
        try:
            while True:
                cfg = self.settings_store.current.asr
                chunk_samples = int(max(1.0, float(cfg.chunk_interval_sec or 2.0)) * sr)
                avail = audio.total_samples()
                pending = avail - self._processed_sample

                if pending < chunk_samples:
                    if self._stopping or not self.is_recording:
                        # Process final tail and flush
                        if pending > int(0.25 * sr):
                            tail_pcm = audio.read_float32_range(self._processed_sample, avail)
                            await self._run_asr_step(sid, storage, tail_pcm, self._processed_sample, avail)
                            self._processed_sample = avail
                        await self._flush_active_asr(sid, storage)
                        break
                    await asyncio.sleep(0.25)
                    continue

                # If falling behind badly (> 35s), mark middle range as gap for later backfill and jump near live!
                lag_sec = pending / float(sr)
                if lag_sec > 35.0 and not self._stopping:
                    jump_to = avail - chunk_samples
                    storage.add_gap(
                        self._processed_sample,
                        jump_to,
                        self._processed_sample / float(sr),
                        jump_to / float(sr),
                        reason="转写暂时落后，优先保实时字幕",
                    )
                    self._processed_sample = jump_to
                    self.local_asr.reset_stream()
                    await self.broadcast(
                        {
                            "type": "alert",
                            "message": f"转写一度落后 {lag_sec:.0f}s，已优先恢复最新字幕，旧缺口已记入「待补转」。",
                        }
                    )

                end_s = min(avail, self._processed_sample + chunk_samples)
                pcm = audio.read_float32_range(self._processed_sample, end_s)
                if pcm.size == 0:
                    await asyncio.sleep(0.2)
                    continue

                await self._run_asr_step(sid, storage, pcm, self._processed_sample, end_s)
                self._processed_sample = end_s

                # Update session duration periodically
                self.index_db.update_meta(
                    sid,
                    duration_sec=avail / float(sr),
                    segment_count=storage.get_segment_count(),
                )

                # If caught up and there is a pending backfill gap, gently backfill one small piece
                if (avail - self._processed_sample) < chunk_samples and not self._stopping:
                    await self._backfill_one_gap_if_idle(sid, storage, audio)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            await self.broadcast({"type": "alert", "message": f"转写循环异常：{e}"})

    async def _run_asr_step(
        self,
        sid: str,
        storage: SessionStorage,
        pcm: np.ndarray,
        start_sample: int,
        end_sample: int,
    ) -> None:
        cfg = self.settings_store.current.asr
        sr = 16000
        use_local = cfg.provider == "local_qwen3" or self._cloud_fallback_active

        try:
            if use_local:
                out = await self.local_asr.step(pcm, start_sample, end_sample, cfg)
            else:
                out = await self.cloud_asr.step(pcm, start_sample, end_sample, cfg)

            self._asr_engine_label = out.engine_label
            self._consecutive_asr_failures = 0

            # Auto downgrade 1.7B -> 0.6B if consistently slower than real-time chunk
            if use_local and "1.7B" in cfg.local_model and out.elapsed_sec > (cfg.chunk_interval_sec * 1.45):
                self._lag_over_limit_count += 1
                if self._lag_over_limit_count >= 5:
                    self._lag_over_limit_count = 0
                    self.settings_store.update({"asr": {"local_model": cfg.fallback_local_model}})
                    await self.broadcast(
                        {
                            "type": "alert",
                            "message": f"1.7B 连续落后于语速，已自动切换至备用 {cfg.fallback_local_model} 以保持实时低延迟。",
                        }
                    )
            else:
                self._lag_over_limit_count = 0

            for s0, s1, text in out.committed_texts:
                ruby = self.annotate_text_offline(storage, text)
                seg = storage.add_segment(
                    start_sample=s0,
                    end_sample=s1,
                    start_sec=s0 / float(sr),
                    end_sec=s1 / float(sr),
                    text=text,
                    ruby_text=ruby,
                    engine=out.engine_label,
                )
                await self.broadcast({"type": "segment", "session_id": sid, "segment": seg})
                if cfg.enable_realtime_proofread:
                    await self._enqueue_proofread(sid, int(seg["id"]))

            draft_ruby = self.annotate_text_offline(storage, out.draft_text) if out.draft_text else ""
            draft_obj = {
                "text": out.draft_text,
                "ruby_text": draft_ruby,
                "start_sample": out.draft_start_sample,
                "end_sample": out.draft_end_sample,
                "start_sec": out.draft_start_sample / float(sr),
                "end_sec": out.draft_end_sample / float(sr),
                "processed_sample": end_sample,
            }
            storage.set_draft(**{k: v for k, v in draft_obj.items() if k != "ruby_text"})
            await self.broadcast({"type": "draft", "session_id": sid, "draft": draft_obj})

        except Exception as e:
            self._consecutive_asr_failures += 1
            if not use_local:
                # Cloud failed -> fall back to local model seamlessly without ping-ponging
                self._cloud_fallback_active = True
                self.local_asr.reset_stream()
                await self.broadcast(
                    {
                        "type": "alert",
                        "message": f"云端转写异常（{e}），已切换至本地 {cfg.fallback_local_model} 继续保底转写。",
                    }
                )
                try:
                    fb_cfg = self.settings_store.current.asr
                    fb_cfg.local_model = fb_cfg.fallback_local_model
                    out = await self.local_asr.step(pcm, start_sample, end_sample, fb_cfg)
                    for s0, s1, text in out.committed_texts:
                        seg = storage.add_segment(
                            start_sample=s0,
                            end_sample=s1,
                            start_sec=s0 / float(sr),
                            end_sec=s1 / float(sr),
                            text=text,
                            engine=out.engine_label,
                        )
                        await self.broadcast({"type": "segment", "session_id": sid, "segment": seg})
                except Exception:
                    storage.add_gap(start_sample, end_sample, start_sample / float(sr), end_sample / float(sr), str(e))
            else:
                storage.add_gap(start_sample, end_sample, start_sample / float(sr), end_sample / float(sr), str(e))
                self.local_asr.reset_stream()
                # Auto-downgrade 1.7B -> 0.6B after 2 consecutive local crashes so live class never stalls
                if "1.7B" in cfg.local_model and self._consecutive_asr_failures >= 2:
                    self._consecutive_asr_failures = 0
                    self.settings_store.update({"asr": {"local_model": cfg.fallback_local_model}})
                    await self.broadcast(
                        {
                            "type": "alert",
                            "message": f"本地 1.7B 连续出错，已自动切换至备用 {cfg.fallback_local_model} 保底继续转写。",
                        }
                    )
                else:
                    await self.broadcast(
                        {"type": "alert", "message": f"本地转写片段出错（已标待补转）：{e}"}
                    )

    async def _flush_active_asr(self, sid: str, storage: SessionStorage) -> None:
        cfg = self.settings_store.current.asr
        sr = 16000
        use_local = cfg.provider == "local_qwen3" or self._cloud_fallback_active
        try:
            if use_local:
                out = await self.local_asr.flush(cfg)
            else:
                out = await self.cloud_asr.flush(cfg)
            for s0, s1, text in out.committed_texts:
                ruby = self.annotate_text_offline(storage, text)
                seg = storage.add_segment(
                    start_sample=s0,
                    end_sample=s1,
                    start_sec=s0 / float(sr),
                    end_sec=s1 / float(sr),
                    text=text,
                    ruby_text=ruby,
                    engine=out.engine_label,
                )
                await self.broadcast({"type": "segment", "session_id": sid, "segment": seg})
                if cfg.enable_realtime_proofread:
                    await self._enqueue_proofread(sid, int(seg["id"]))
            storage.set_draft(
                text="",
                start_sample=self._processed_sample,
                end_sample=self._processed_sample,
                start_sec=self._processed_sample / float(sr),
                end_sec=self._processed_sample / float(sr),
                processed_sample=self._processed_sample,
            )
            await self.broadcast({"type": "draft", "session_id": sid, "draft": {"text": ""}})
        except Exception:
            pass

    async def _backfill_one_gap_if_idle(
        self, sid: str, storage: SessionStorage, audio: AudioStore
    ) -> None:
        gaps = storage.list_gaps(only_pending=True)
        if not gaps:
            return
        g = gaps[0]
        await self._process_single_gap(sid, storage, audio, g)

    async def _backfill_pending_gaps(
        self, sid: str, storage: SessionStorage, audio: AudioStore
    ) -> None:
        for g in storage.list_gaps(only_pending=True):
            await self._process_single_gap(sid, storage, audio, g)

    async def _process_single_gap(
        self, sid: str, storage: SessionStorage, audio: AudioStore, gap: dict[str, Any]
    ) -> None:
        cfg = self.settings_store.current.asr
        sr = audio.sample_rate()
        s0, s1 = int(gap["start_sample"]), int(gap["end_sample"])
        # Process in at most 25s slices
        pos = s0
        try:
            while pos < s1:
                nxt = min(s1, pos + 25 * sr)
                pcm = audio.read_float32_range(pos, nxt)
                if pcm.size > 0:
                    text = await self.local_asr.transcribe_offline(pcm, cfg)
                    if text:
                        seg = storage.add_segment(
                            start_sample=pos,
                            end_sample=nxt,
                            start_sec=pos / float(sr),
                            end_sec=nxt / float(sr),
                            text=text,
                            engine="backfill",
                            status="backfilled",
                        )
                        await self.broadcast({"type": "segment", "session_id": sid, "segment": seg})
                pos = nxt
            storage.mark_gap(gap["id"], "done")
        except Exception:
            storage.mark_gap(gap["id"], "failed")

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
        await self.broadcast(self.current_proofread_payload(sid))

    async def _proofread_worker_loop(self) -> None:
        """Batch real-time proofread + contextual furigana worker powered by Antigravity CLI (agy).

        Triggers when >= 3 segments queued, earliest queued waited >= 4.0s, or recording is stopping.
        Processes up to 8 segments per batch with 4 preceding + 1 following context lines.
        """
        while True:
            try:
                if not self._proofread_queue:
                    await asyncio.sleep(0.4)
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

                oldest_age = now - self._proofread_queue[0][2]
                ready = len(self._proofread_queue) >= 3 or oldest_age >= 4.0 or self._stopping
                if not ready:
                    await asyncio.sleep(0.35)
                    continue

                # Take up to 8 contiguous segments belonging to the same session
                target_sid = self._proofread_queue[0][0]
                batch_ids: list[int] = []
                remaining: list[tuple[str, int, float]] = []
                for item in self._proofread_queue:
                    if item[0] == target_sid and len(batch_ids) < 8:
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
            if not s.get("image_relpath") and not s.get("edited_text") and (s.get("text") or "").strip()
        ]
        if not batch_segs:
            await self.broadcast(self.current_proofread_payload(sid))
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
        await self.broadcast(self.current_proofread_payload(sid))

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
                    furigana_fn=furigana_cb,
                )
                if updated:
                    updated_count += 1
                    await self.broadcast({"type": "segment_updated", "session_id": sid, "segment": updated})
                self._proofread_deferred_ids.get(sid, set()).discard(seg_id)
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
            await self.broadcast(self.current_proofread_payload(sid))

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
            and (int(s["id"]) in deferred or s.get("status") == "final")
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

    # --- Metrics Broadcast ---

    def current_metrics_payload(self) -> dict[str, Any]:
        ev = self._last_recorder_event
        dur = float(ev.get("duration_sec", 0.0))
        total_s = int(ev.get("total_samples", 0))
        sr = 16000
        lag = max(0.0, (total_s - self._processed_sample) / float(sr)) if self.is_recording else 0.0
        last_saved_ts = ev.get("last_saved_ts")
        ago = max(0.0, time.time() - float(last_saved_ts)) if last_saved_ts else None

        pending_gap_sec = 0.0
        if self._active_storage:
            for g in self._active_storage.list_gaps(only_pending=True):
                pending_gap_sec += max(0.0, float(g["end_sec"]) - float(g["start_sec"]))

        return {
            "type": "metrics",
            "recording": self.is_recording,
            "session_id": self._active_session_id,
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
                await self.broadcast(payload)
                # Data-flow watchdog: alert if total_samples stops advancing for >= 4s while recording
                if self.is_recording and self._active_audio is not None:
                    cur_samples = self._active_audio.total_samples()
                    now = time.time()
                    if cur_samples != self._last_watchdog_samples:
                        self._last_watchdog_samples = cur_samples
                        self._last_watchdog_ts = now
                        self._stall_alert_sent = False
                    elif self._last_watchdog_ts > 0 and (now - self._last_watchdog_ts) >= 4.0 and not self._stall_alert_sent:
                        self._stall_alert_sent = True
                        await self.broadcast(
                            {
                                "type": "alert",
                                "message": "⚠️ 检测到录音采样已连续 4 秒未增长，请立即检查麦克风权限或音频设备连接！",
                            }
                        )
                # Warn if disk space drops below 1.5 GB during recording
                free_gb = payload.get("disk_free_gb")
                if self.is_recording and free_gb is not None and 0 <= free_gb < 1.5:
                    if time.time() - self._last_disk_alert_ts > 120:
                        self._last_disk_alert_ts = time.time()
                        await self.broadcast(
                            {
                                "type": "alert",
                                "message": f"磁盘剩余空间仅 {free_gb:.2f} GB，请注意及时清理以免长课录音中断。",
                            }
                        )
            except Exception:
                pass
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
                            {"type": "lookup_update", "session_id": session_id, "lookup": updated}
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
                            {"type": "lookup_update", "session_id": session_id, "lookup": updated}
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
                    }
                )

        try:
            final_md, cache, prov, mod = await self.llm.generate_summary(
                settings=settings,
                segments=segs,
                lookups=lookups,
                missing_ranges=missing_ranges,
                existing_chunk_cache=prev_cache,
                on_progress=on_progress,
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

    async def shutdown(self) -> None:
        if self.is_recording:
            await self.stop_recording(generate_summary=False)
        if self._proofread_task and not self._proofread_task.done():
            self._proofread_task.cancel()
        if self._metrics_task and not self._metrics_task.done():
            self._metrics_task.cancel()
        self.furigana.close()
        await self.llm.close()
