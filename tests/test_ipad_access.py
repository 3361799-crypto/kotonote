"""P0-8: what an iPad may do, and that no page can freeze without noticing."""
import asyncio
import base64
import json
import os
import time
import unittest

import websockets

from _server import ServerCase

MAC_ONLY = [
    ("GET", "/api/settings", None),
    ("PUT", "/api/settings", {"agy_path": "/tmp/evil"}),
    ("POST", "/api/settings/keychain", {"provider": "x", "secret": "y"}),
    ("POST", "/api/settings/test-llm", {"provider": "agy"}),
    ("POST", "/api/session/start", {}),
    ("POST", "/api/session/stop", {}),
    ("POST", "/api/shutdown", {}),
    ("POST", "/api/lan/toggle", {"enabled": False}),
    ("POST", "/api/sessions/SID/archive-gdrive", {}),
    ("POST", "/api/sessions/SID/clear-local-audio", {"force": True}),
    ("POST", "/api/sessions/SID/open-finder", {}),
    ("GET", "/api/sessions/SID/audio/clip", None),
]


class IpadTest(ServerCase):
    async def test_roles(self):
        b = await self.backend()
        sid = (await b.acall("/api/session/demo", {}))[1]["session"]["id"]
        self.assertEqual((await b.acall("/api/lan/info"))[1]["urls"], [], "no link while access is off")
        info = (await b.acall("/api/lan/toggle", {"enabled": True}))[1]
        self.assertNotIn("mac-token", json.dumps(info))
        pad = info["primary_url"].split("token=")[1].split("&")[0]

        for method, path, body in MAC_ONLY:
            status, _ = await b.acall(path.replace("SID", sid), body, method=method, token=pad)
            self.assertEqual(status, 403, f"{method} {path}")
        self.assertNotEqual((await b.acall("/api/settings"))[1]["settings"]["agy_path"], "/tmp/evil")

        status, boot = await b.acall("/api/bootstrap", token=pad)
        self.assertEqual(status, 200)
        self.assertNotIn("agy_path", boot["settings"])
        status, detail = await b.acall(f"/api/sessions/{sid}", token=pad)
        self.assertEqual((status, len(detail["segments"])), (200, 5))
        seg = detail["segments"][0]["id"]
        status, _ = await b.acall(f"/api/sessions/{sid}/segments/{seg}", {"edited_text": "改"}, method="PATCH", token=pad)
        self.assertEqual(status, 200)

        async with b.ws(token=pad) as ws, b.ws() as mac:
            await ws.recv()
            await b.acall("/api/lan/toggle", {"enabled": False})
            with self.assertRaises(websockets.ConnectionClosed) as closed:
                while True:
                    await asyncio.wait_for(ws.recv(), 3)
            self.assertEqual(closed.exception.rcvd.code, 4403)
            await asyncio.wait_for(mac.recv(), 3)  # the Mac's own page is unaffected
        self.assertEqual((await b.acall("/api/bootstrap", token=pad))[0], 401)

    async def test_ipad_survives_backend_crash_but_not_app_relaunch(self):
        b = await self.backend()
        info = (await b.acall("/api/lan/toggle", {"enabled": True}))[1]
        pad = info["primary_url"].split("token=")[1].split("&")[0]
        b.proc.kill()
        b.proc.wait()
        b2 = await self.backend()
        self.assertEqual((await b2.acall("/api/bootstrap", token=pad))[0], 200)
        b2.proc.kill()
        b2.proc.wait()
        b3 = await self.backend(token="token-of-next-launch")
        self.assertEqual((await b3.acall("/api/bootstrap", token=pad))[0], 401)

    async def test_reconnect_replays_or_asks_for_reload(self):
        b = await self.backend()

        async def connect(**q):
            async with b.ws(**q) as ws:
                got = []
                try:
                    while True:
                        got.append(json.loads(await asyncio.wait_for(ws.recv(), 0.3)))
                except asyncio.TimeoutError:
                    return got

        first = await connect()
        epoch = next(e["epoch"] for e in first if e["type"] == "hello")
        await b.acall("/api/handout", {"text": "0"}, method="PUT")
        seq = max(e.get("seq", 0) for e in await connect(last_seq=1, epoch=epoch))
        for i in range(5):
            await b.acall("/api/handout", {"text": f"n{i}"}, method="PUT")
        got = await connect(last_seq=seq, epoch=epoch)
        texts = [e["handout"]["text"] for e in got if e["type"] == "handout_updated"]
        self.assertEqual(texts, [f"n{i}" for i in range(5)], "each missed event once, in order")
        self.assertNotIn("resync", [e["type"] for e in got])

        self.assertIn("resync", [e["type"] for e in await connect(last_seq=seq, epoch="other")])
        for i in range(0, 420, 20):
            await asyncio.gather(*(b.acall("/api/handout", {"text": f"m{i}"}, method="PUT") for _ in range(20)))
        self.assertIn("resync", [e["type"] for e in await connect(last_seq=seq, epoch=epoch)])

    async def test_page_that_stops_reading_is_disconnected(self):
        b = await self.backend()
        url = f"ws://127.0.0.1:{b.port}/ws?token={b.token}"
        async with websockets.connect(url, proxy=None, max_queue=1, max_size=None, ping_interval=None) as ws:
            await ws.recv()
            big = base64.b64encode(os.urandom(90000)).decode()  # random, or compression hides the backlog
            t = time.monotonic()
            log = self.folder / "data" / "backend.log"
            for _ in range(30):
                await asyncio.gather(*(b.acall("/api/handout", {"text": big}, method="PUT") for _ in range(20)))
                if "stopped reading" in log.read_text():
                    break
            self.assertIn("stopped reading", log.read_text())
            with self.assertRaises(websockets.ConnectionClosed):
                while True:
                    await asyncio.wait_for(ws.recv(), 5)
            print(f"\n  page that stopped reading: socket closed after {time.monotonic() - t:.1f}s")


if __name__ == "__main__":
    unittest.main()
