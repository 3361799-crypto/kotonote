"""One backend per data folder, and no backend left behind when the app is gone."""
from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .recorder_supervisor import read_json, write_json_atomic

log = logging.getLogger("kotonote.runtime")

ORPHAN_IDLE_GRACE_SEC = 10.0
ORPHAN_RECORDING_LIMIT_SEC = 3600.0


class BackendAlreadyRunning(RuntimeError):
    pass


class BackendRuntime:
    def __init__(self, runtime_dir: Path) -> None:
        self.dir = Path(runtime_dir)
        self.lock_path = self.dir / "backend.lock"
        self.info_path = self.dir / "backend.json"
        self._fd: Optional[int] = None

    def acquire(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        if not self._try_lock(fd):
            pid = int((read_json(self.info_path) or {}).get("pid") or 0)
            if not self._is_orphaned_backend(pid):
                os.close(fd)
                raise BackendAlreadyRunning(f"另一个 KotoNote 后台正在使用同一数据目录（pid {pid}）")
            log.warning("replacing backend %s left behind by a closed app", pid)
            if not self._replace(pid, fd):
                os.close(fd)
                raise BackendAlreadyRunning(f"无法结束遗留的 KotoNote 后台（pid {pid}）")
        self._fd = fd
        write_json_atomic(self.info_path, {"pid": os.getpid(), "started_ts": time.time()})

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    @staticmethod
    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _replace(self, pid: int, fd: int) -> bool:
        for sig, wait in ((signal.SIGTERM, 4.0), (signal.SIGKILL, 3.0)):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if self._try_lock(fd):
                    return True
                time.sleep(0.1)
        return False

    @staticmethod
    def _is_orphaned_backend(pid: int) -> bool:
        """Only ever replace a process that is our server and whose app has gone (parent is launchd)."""
        if pid <= 1:
            return False
        out = subprocess.run(
            ["/bin/ps", "-o", "ppid=,command=", "-p", str(pid)], capture_output=True, text=True
        ).stdout.strip()
        ppid, _, command = out.partition(" ")
        return ppid == "1" and "app.server:app" in command


async def exit_when_orphaned(parent_pid: int, is_recording: Callable[[], bool], stop: Callable[[], Any]) -> None:
    """If the app dies, keep an ongoing class going for a while; otherwise free the memory promptly."""
    gone_since: Optional[float] = None
    while True:
        await asyncio.sleep(2.0)
        if os.getppid() == parent_pid:
            continue
        now = time.monotonic()
        if gone_since is None:
            gone_since = now
            log.warning("app process is gone (recording=%s)", is_recording())
        limit = ORPHAN_RECORDING_LIMIT_SEC if is_recording() else ORPHAN_IDLE_GRACE_SEC
        if now - gone_since >= limit:
            await stop()
            os.kill(os.getpid(), signal.SIGTERM)
            return
