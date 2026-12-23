"""Keeps one native recorder running for as long as the user wants to record.

The wish to record is stored on disk, so it outlives a backend crash. The next backend finds it and
adopts the recorder that is still capturing, or starts a new one in the same session.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import signal
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("kotonote.recorder")

BACKOFF_SEC = (0.5, 1.0, 2.0, 5.0)
POLL_SEC = 0.5
STALL_ALERT_SEC = 4.0
WEDGED_SEC = 20.0  # alive but no new audio for this long: replace the process
HEARTBEAT_TIMEOUT_SEC = 3600  # a recorder nobody comes back for stops itself after this
MAX_LOG_BYTES = 2_000_000


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def running_recorder_pid(session_dir: Path) -> Optional[int]:
    """PID of the recorder holding this session's lock. The lock, unlike a PID, cannot be stale."""
    try:
        fd = os.open(session_dir / "recorder.lock", os.O_RDWR)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return None
    except OSError:
        try:
            return int((session_dir / "recorder.pid").read_text().strip())
        except (OSError, ValueError):
            return None
    finally:
        os.close(fd)


class RecorderSupervisor:
    def __init__(
        self,
        recorder_bin: Path,
        runtime_dir: Path,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        on_alert: Callable[[str, bool], Awaitable[None]],
    ) -> None:
        self.recorder_bin = Path(recorder_bin)
        self.wish_path = Path(runtime_dir) / "recording.json"
        self.heartbeat_path = Path(runtime_dir) / "heartbeat"
        self.log_path = Path(runtime_dir) / "recorder.log"
        self._on_event = on_event
        self._on_alert = on_alert

        self.wish: Optional[dict[str, Any]] = None
        self.manifest: dict[str, Any] = {}
        self.problem: str = ""  # non-empty while audio is not being captured
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._adopted_pid: Optional[int] = None
        self._task: Optional[asyncio.Task] = None
        self._reader: Optional[asyncio.Task] = None
        self._spawning: Optional[asyncio.Task] = None
        self._awaiting_permission = False
        self._last_error = ""
        self._last_total = -1
        self._last_flow = 0.0
        self._outage_started: Optional[float] = None
        self._last_alert = 0.0

    # --- What the user wants ---

    @property
    def wanted(self) -> bool:
        return self.wish is not None

    def load_wish(self) -> Optional[dict[str, Any]]:
        wish = read_json(self.wish_path)
        return wish if wish and wish.get("session_id") and wish.get("session_dir") else None

    def forget_wish(self) -> None:
        self.wish = None
        self.wish_path.unlink(missing_ok=True)

    # --- Lifecycle ---

    async def start(self, session_id: str, session_dir: Path, args: list[str], *, simulated: bool = False) -> None:
        self.wish_path.parent.mkdir(parents=True, exist_ok=True)
        wish = {
            "session_id": session_id,
            "session_dir": str(session_dir),
            "args": args,
            "simulated": simulated,
            "started_ts": time.time(),
        }
        write_json_atomic(self.wish_path, wish)
        self._begin(wish)
        try:
            await self._spawn_shielded()
        except OSError:
            self.forget_wish()
            raise
        self._task = asyncio.create_task(self._supervise())

    async def resume(self, wish: dict[str, Any]) -> bool:
        """Continue a recording left by an earlier backend. True if its recorder was still capturing."""
        self._begin(wish)
        pid = running_recorder_pid(Path(wish["session_dir"]))
        if pid is not None:
            self._adopted_pid = pid
            log.info("adopted running recorder pid=%s", pid)
        else:
            await self._spawn_shielded()
        self._task = asyncio.create_task(self._supervise())
        return pid is not None

    async def stop(self) -> None:
        self.forget_wish()  # first, so nothing restarts the recorder behind our back
        await self._cancel(self._task)
        await self._settle_spawn()
        self._task = None
        await self._terminate(grace=5.0)
        self._set_flowing()

    async def stop_leftover(self) -> None:
        """The user quit before an earlier recording could be picked up again: end it."""
        wish = self.load_wish()
        if wish:
            self._adopted_pid = running_recorder_pid(Path(wish["session_dir"]))
            self.forget_wish()
            await self._terminate(grace=5.0)

    async def detach(self) -> None:
        """Leave the recorder and the wish in place for the next backend."""
        await self._cancel(self._task)
        await self._settle_spawn()
        await self._cancel(self._reader)
        self._task = self._reader = None

    # --- Internals ---

    def _begin(self, wish: dict[str, Any]) -> None:
        self.wish = wish
        self.manifest = {}
        self.problem = ""
        self._last_total = -1
        self._last_flow = time.monotonic()
        self._outage_started = None
        self._last_alert = 0.0
        self._awaiting_permission = False
        self._last_error = ""
        self._touch_heartbeat()

    @staticmethod
    async def _cancel(task: Optional[asyncio.Task]) -> None:
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _settle_spawn(self) -> None:
        """A cancelled supervisor may leave a recorder half started; wait so it can be stopped too."""
        if self._spawning and not self._spawning.done():
            await asyncio.gather(self._spawning, return_exceptions=True)

    async def _spawn_shielded(self) -> None:
        self._spawning = asyncio.create_task(self._spawn())
        await asyncio.shield(self._spawning)

    def _session_dir(self) -> Path:
        assert self.wish is not None
        return Path(self.wish["session_dir"])

    def _touch_heartbeat(self) -> None:
        try:
            self.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            self.heartbeat_path.touch()
        except OSError as e:
            log.warning("heartbeat failed: %s", e)

    async def _spawn(self) -> None:
        wish = self.wish
        assert wish is not None
        cmd = [
            str(self.recorder_bin),
            "--session-dir", wish["session_dir"],
            *wish["args"],
            "--heartbeat-file", str(self.heartbeat_path),
            "--heartbeat-timeout-sec", str(HEARTBEAT_TIMEOUT_SEC),
        ]
        self._adopted_pid = None
        self._awaiting_permission = False
        try:
            fresh = self.log_path.stat().st_size > MAX_LOG_BYTES
        except OSError:
            fresh = False
        # stderr goes to a file: a pipe nobody drains can fill up and block the recorder
        with open(self.log_path, "wb" if fresh else "ab") as err:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=err,
                start_new_session=True,
            )
        self._last_flow = time.monotonic()
        self._reader = asyncio.create_task(self._read_events(self._proc))
        log.info("recorder started pid=%s session=%s", self._proc.pid, wish["session_id"])

    async def _read_events(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        while True:
            try:
                raw = await proc.stdout.readline()
            except ValueError:  # over-long line
                continue
            if not raw:
                return
            try:
                event = json.loads(raw)
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "awaiting_permission":
                    self._awaiting_permission = True
                elif kind == "started":
                    self._awaiting_permission = False
                    self._last_error = ""
                elif kind == "error":
                    self._last_error = str(event.get("message", ""))
                    log.error("recorder: %s", self._last_error)
                await self._on_event(event)
            except ValueError:
                continue
            except Exception:
                log.exception("recorder event handler failed")

    def _alive(self) -> bool:
        if self._proc is not None:
            return self._proc.returncode is None
        return self._adopted_pid is not None and running_recorder_pid(self._session_dir()) is not None

    async def _terminate(self, grace: float) -> None:
        pid = self._proc.pid if self._proc and self._proc.returncode is None else self._adopted_pid
        if pid is not None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    break
                if await self._wait_gone(pid, grace):
                    break
        self._proc = None
        self._adopted_pid = None

    async def _wait_gone(self, pid: int, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc is not None:
                if self._proc.returncode is not None:
                    return True
            else:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return True
            await asyncio.sleep(0.05)
        return False

    def _refresh_manifest(self) -> None:
        if self.wish is not None:
            path = self._session_dir() / "audio" / "manifest.json"
            self.manifest = read_json(path) or self.manifest

    async def _supervise(self) -> None:
        failures = 0
        wedged_limit = WEDGED_SEC
        while self.wish is not None:
            started = time.monotonic()
            try:
                exited = await self._watch(wedged_limit)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("supervisor check failed")
                await asyncio.sleep(POLL_SEC)
                continue
            if self.wish is None:
                return
            code = self._proc.returncode if self._proc else None
            if exited and code == 0 and self.wish.get("simulated"):
                log.info("simulated recording finished")
                self.forget_wish()
                return

            if exited:
                log.error("recorder exited unexpectedly (code=%s)", code)
                await self._report("录音程序意外退出，正在自动重启…")
            else:
                log.error("recorder alive but silent for %.0fs, replacing it", wedged_limit)
                await self._terminate(grace=2.0)
                wedged_limit = min(120.0, wedged_limit * 2)

            failures = 1 if time.monotonic() - started > 30 else failures + 1
            while self.wish is not None:
                self._touch_heartbeat()
                await asyncio.sleep(BACKOFF_SEC[min(failures, len(BACKOFF_SEC)) - 1])
                try:
                    await self._spawn_shielded()
                    break
                except OSError as e:
                    failures += 1
                    self._last_error = str(e)
                    await self._report("录音程序无法启动，仍在重试…")

    async def _watch(self, wedged_limit: float) -> bool:
        """Return True once the recorder has exited, False if it is running but stuck."""
        ticks = 0
        while self.wish is not None:
            if ticks % 10 == 0:
                self._touch_heartbeat()
            ticks += 1
            self._refresh_manifest()
            total = int(self.manifest.get("total_samples") or 0)
            now = time.monotonic()  # does not advance while the Mac sleeps
            if total != self._last_total:
                grew = self._last_total >= 0 and total > self._last_total
                self._last_total = total
                self._last_flow = now
                if grew:
                    await self._report_recovery()
            if not self._alive():
                return True
            quiet = now - self._last_flow
            if quiet >= STALL_ALERT_SEC and not self._awaiting_permission:
                await self._report("录音没有收到新的声音，正在自动恢复。请检查麦克风权限和连接。")
                if quiet >= wedged_limit:
                    return False
            await asyncio.sleep(POLL_SEC)
        return True

    async def _report(self, message: str) -> None:
        now = time.monotonic()
        if self._outage_started is None:
            self._outage_started = self._last_flow
        self.problem = message
        if self._last_alert == 0.0 or now - self._last_alert >= 30:
            self._last_alert = now
            detail = f"（{self._last_error}）" if self._last_error else ""
            await self._on_alert(f"⚠️ {message}{detail}", True)

    async def _report_recovery(self) -> None:
        if self._outage_started is None:
            return
        lost = time.monotonic() - self._outage_started
        self._set_flowing()
        log.info("recording recovered after %.1fs", lost)
        await self._on_alert(f"录音已恢复，中断约 {max(1, round(lost))} 秒。此前的录音已保留。", False)

    def _set_flowing(self) -> None:
        self.problem = ""
        self._outage_started = None
        self._last_alert = 0.0
