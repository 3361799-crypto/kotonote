"""P0-2, P0-4, P0-7: one recorder, always running, whatever dies around it."""
import asyncio
import json
import os
import signal
import subprocess
import time
import unittest

from _server import Backend, ServerCase, until
from app.recorder_supervisor import running_recorder_pid


async def collect(ws, into):
    try:
        async for raw in ws:
            into.append((time.monotonic(), json.loads(raw)))
    except Exception:
        pass


class RecordingTest(ServerCase):
    async def test_backend_killed_then_adopted(self):
        b = await self.backend()
        sid, d, pid = await self.start_class(b)
        await until(lambda: self.samples(d) > 2 * 16000, 10)
        b.proc.kill()
        b.proc.wait()
        at_kill = self.samples(d)
        await asyncio.sleep(3)
        self.assertGreater(self.samples(d) - at_kill, 2 * 16000, "recording must continue without a backend")
        b2 = await self.backend(port=b.port)
        await until(lambda: b2.call("/api/health")[1]["recording"], 5)
        self.assertEqual(running_recorder_pid(d), pid, "same recorder, not a new one")
        boot = (await b2.acall("/api/bootstrap"))[1]
        self.assertEqual((boot["active_session_id"], boot["recording"]), (sid, True))
        await asyncio.sleep(1.5)
        status, _ = await b2.acall("/api/session/stop", {})
        self.assertEqual(status, 200)
        self.assertIsNone(running_recorder_pid(d))
        detail = (await b2.acall(f"/api/sessions/{sid}"))[1]
        gaps = sorted((g["start_sample"], g["end_sample"]) for g in detail["gaps"])
        self.assertEqual(gaps[0][0], 0)
        self.assertLessEqual(self.samples(d) - gaps[-1][1], 4000)  # under 0.25 s: too short for speech
        self.assertTrue(all(a[1] == c[0] for a, c in zip(gaps, gaps[1:])), gaps)

    async def test_recorder_killed(self):
        b = await self.backend()
        sid, d, pid = await self.start_class(b)
        await until(lambda: self.samples(d) > 3 * 16000, 10)
        events = []
        async with b.ws() as ws:
            reader = asyncio.create_task(collect(ws, events))
            await asyncio.sleep(0.3)
            before, first_part = self.samples(d), (d / "audio/part_0000.wav").read_bytes()[44:]
            t = time.monotonic()
            os.kill(pid, signal.SIGKILL)
            new = await until(lambda: (lambda p: p if p and p != pid else None)(running_recorder_pid(d)), 6)
            self.assertTrue(new, "recorder was not restarted")
            restarted = time.monotonic() - t
            await until(lambda: self.samples(d) > before + 16000, 6)
            await asyncio.sleep(1)
            reader.cancel()
        alerts = [(at - t, e) for at, e in events if e["type"] == "alert"]
        self.assertTrue(alerts and alerts[0][1]["critical"], alerts)
        self.assertLess(alerts[0][0], 2)
        self.assertTrue(any("已恢复" in e["message"] for _, e in alerts), alerts)
        print(f"\n  recorder killed: alert after {alerts[0][0]:.1f}s, running again after {restarted:.1f}s")
        self.assertEqual((d / "audio/part_0000.wav").read_bytes()[44 : 44 + len(first_part)], first_part)
        manifest = json.loads((d / "audio/manifest.json").read_text())
        self.assertEqual(manifest["interruptions"][0]["reason"], "recorder_restarted")
        self.assertEqual((await b.acall("/api/health"))[1]["recorder_problem"], "")

    async def test_two_starts_make_one_recorder(self):
        b = await self.backend()
        body = {"simulate_wav": str(self.wav)}
        results = await asyncio.gather(*(b.acall("/api/session/start", body) for _ in range(5)))
        self.assertEqual(len({r[1]["session"]["id"] for r in results}), 1)
        sessions = list((self.folder / "data/sessions").glob("*"))
        self.assertEqual(len(sessions), 1)
        await until(lambda: running_recorder_pid(sessions[0]), 5)
        # start and stop fired together must not leave a recorder behind
        await asyncio.gather(b.acall("/api/session/stop", {}), b.acall("/api/session/stop", {}))
        found = subprocess.run(["/usr/bin/pgrep", "-f", f"session-dir {self.folder}"], capture_output=True, text=True)
        self.assertEqual(found.stdout, "", "a recorder kept running after Stop")

    async def test_new_app_takes_over_orphan_that_is_recording(self):
        first = Backend(self.folder / "data", launcher=("/bin/sh", "-c", 'KOTONOTE_PARENT_PID=$$ "$@" & sleep 6', "sh"))
        self.backends.append(first)
        old_pid = (await first.ready())["pid"]
        sid, d, rec = await self.start_class(first)
        first.proc.wait()  # the app crashes
        second = await self.backend()
        await until(lambda: second.call("/api/health")[1]["recording"], 5)
        self.assertNotEqual((await second.acall("/api/health"))[1]["pid"], old_pid)
        self.assertNotEqual(subprocess.run(["/bin/ps", "-p", str(old_pid)], capture_output=True).returncode, 0)
        self.assertEqual(running_recorder_pid(d), rec)
        self.assertEqual((await second.acall("/api/bootstrap"))[1]["active_session_id"], sid)


if __name__ == "__main__":
    unittest.main()
