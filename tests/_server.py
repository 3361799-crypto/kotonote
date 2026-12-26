"""Runs the real backend and recorder against throwaway folders. No speech model is loaded."""
import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import websockets

import _env
from app.recorder_supervisor import running_recorder_pid


class Backend:
    def __init__(self, folder: Path, port=None, parent=None, launcher=(), host="127.0.0.1", token="mac-token"):
        self.folder, self.token = folder, token
        folder.mkdir(parents=True, exist_ok=True)
        if not (folder / "settings.json").exists():
            asr = {"local_model": "none/none", "fallback_local_model": "none/none", "enable_realtime_proofread": False}
            (folder / "settings.json").write_text(json.dumps({"asr": asr}))
        if port is None:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
        self.port = port
        env = {
            **os.environ,
            "KOTONOTE_TOKEN": self.token,
            "KOTONOTE_PORT": str(port),
            "KOTONOTE_DATA_DIR": str(folder),
            "KOTONOTE_SUPPORT_DIR": str(folder),
            "KOTONOTE_RECORDER_BIN": str(_env.RECORDER),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.pop("KOTONOTE_PARENT_PID", None)
        if parent:
            env["KOTONOTE_PARENT_PID"] = str(parent)
        cmd = [_env.PYTHON, "-m", "uvicorn", "app.server:app", "--host", host, "--port", str(port),
               "--log-level", "warning", "--timeout-graceful-shutdown", "5"]
        self.log = open(folder / "backend.log", "ab")
        self.proc = subprocess.Popen([*launcher, *cmd], cwd=_env.ROOT / "backend", env=env, stdout=self.log, stderr=self.log)

    def call(self, path, body=None, method=None, token=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method=method or ("POST" if data else "GET"),
            headers={"X-KotoNote-Token": token or self.token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, None

    async def acall(self, *a, **k):
        return await asyncio.to_thread(lambda: self.call(*a, **k))

    async def ready(self):
        for _ in range(160):
            try:
                return (await self.acall("/api/health"))[1]
            except OSError:
                await asyncio.sleep(0.1)
        raise AssertionError("backend did not start:\n" + (self.folder / "backend.log").read_text()[-3000:])

    def ws(self, **query):
        query.setdefault("token", self.token)
        q = "&".join(f"{k}={v}" for k, v in query.items())
        return websockets.connect(f"ws://127.0.0.1:{self.port}/ws?{q}", proxy=None, max_queue=None)


async def until(check, timeout, every=0.1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        await asyncio.sleep(every)
    return check()


class ServerCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="kotonote_proc_"))
        self.backends = []
        self.wav = _env.tone(self.folder / "tone.wav", 120)

    def tearDown(self):
        for b in self.backends:
            if b.proc.poll() is None:
                b.proc.kill()
                b.proc.wait()
            b.log.close()
        for d in (self.folder / "data" / "sessions").glob("*"):
            pid = running_recorder_pid(d)
            if pid:
                os.kill(pid, signal.SIGKILL)
        shutil.rmtree(self.folder, ignore_errors=True)

    async def backend(self, **k):
        b = Backend(self.folder / "data", **k)
        self.backends.append(b)
        await b.ready()
        return b

    async def start_class(self, b):
        status, body = await b.acall("/api/session/start", {"simulate_wav": str(self.wav), "topic": "t"})
        self.assertEqual(status, 200)
        d = Path(body["session"]["dir_path"])
        pid = await until(lambda: running_recorder_pid(d), 5)
        self.assertTrue(pid)
        return body["session"]["id"], d, pid

    @staticmethod
    def samples(d):
        try:
            return json.loads((d / "audio" / "manifest.json").read_text())["total_samples"]
        except (OSError, ValueError):
            return 0
