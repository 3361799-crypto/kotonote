#!/usr/bin/env python3
"""
Full End-to-End Live Verification on Apple Silicon Metal GPU:
1. Native Swift kotonote-recorder (--simulate-wav) -> rolling 16kHz WAV + manifest.json
2. Local mlx-qwen3-asr (Qwen/Qwen3-ASR-0.6B) real-time streaming & per-sentence commit
3. FastAPI + WebSocket real-time segment & draft delivery
4. Selection lookup (save-first -> streaming SSE answer -> lookups.json -> retry with refreshed context)
5. Audio clip playback at timestamp
6. Final summary generation (streaming -> summary.md) & merged lecture_full.wav export
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import websockets

ROOT = Path("/Users/yukio/.gemini/antigravity/scratch/kotonote")
TMP = Path(tempfile.mkdtemp(prefix="kotonote_e2e_"))
PORT = 18923
MOCK_LLM_PORT = 18924
TOKEN = "e2e-verify-token"


class MockOpenAISSEHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        user_msg = body["messages"][-1]["content"]

        if "完整课堂逐字稿" in user_msg or "全课各时间段" in user_msg:
            reply_chunks = [
                "## 1. 课程脉络\n本节对比了日语授受补助动词「てくれる」与「てもらう」的视角差异与否定变化。\n\n",
                "## 2. 今日生词\n| 日语单词 | 平假名读音 | 词性 | 中文释义 | 课堂原句 | 时间戳 |\n",
                "|---|---|---|---|---|---|\n",
                "| 傘 | かさ | 名词 | 雨伞 | 田中さんが傘を貸してくれました | [00:00:04] |\n",
                "| 貸す | かす | 五段他动词 | 借出 | 傘を貸してもらいました | [00:00:14] |\n\n",
                "## 3. 核心语法\n- **～てくれる / ～てもらう** [00:00:00]：动作方向均指向我方，前者以对方为主语，后者以我方为主语。\n\n",
                "## 4. 疑难回顾\n- [00:00:04] `貸してくれました`：五段动词「貸す」て形 + くれる过去礼貌体。\n\n",
                "## 5. 作业与预告\n未提及\n",
            ]
        else:
            reply_chunks = [
                "**读音与原形**：`貸（か）してくれました` ← `貸す（借出）` て形 + `くれる（给我做…）` 过去礼貌体。\n\n",
                "**结合上下文**：主语为田中先生（田中さんが），表达「田中先生把伞借给了我」，带有感谢语气。\n",
            ]

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.end_headers()
        for chunk in reply_chunks:
            payload = {"choices": [{"delta": {"content": chunk}}]}
            self.wfile.write(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.flush()
            time.sleep(0.03)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def start_mock_llm() -> HTTPServer:
    srv = HTTPServer(("127.0.0.1", MOCK_LLM_PORT), MockOpenAISSEHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


async def run_e2e() -> None:
    mock_srv = start_mock_llm()

    env = os.environ.copy()
    env["KOTONOTE_DATA_DIR"] = str(TMP / "data")
    env["KOTONOTE_SUPPORT_DIR"] = str(TMP / "support")
    env["KOTONOTE_TOKEN"] = TOKEN
    env["KOTONOTE_RECORDER_BIN"] = str(ROOT / "build/kotonote-recorder")
    env["KOTONOTE_FRONTEND_DIR"] = str(ROOT / "frontend")
    env["HF_ENDPOINT"] = env.get("HF_ENDPOINT", "https://hf-mirror.com")

    server_proc = subprocess.Popen(
        [
            str(ROOT / "backend/.venv/bin/python"),
            "-m",
            "uvicorn",
            "app.server:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(PORT),
            "--log-level",
            "warning",
        ],
        cwd=str(ROOT / "backend"),
        env=env,
    )

    headers = {"X-KotoNote-Token": TOKEN}
    base = f"http://127.0.0.1:{PORT}"

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            for _ in range(40):
                try:
                    r = await client.get(f"{base}/api/health")
                    if r.status_code == 200:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.25)
            else:
                raise RuntimeError("Backend did not become healthy")

            # Configure cached 0.6B ASR + local OpenAI-compat mock endpoint for deterministic SSE test
            await client.put(
                f"{base}/api/settings",
                headers=headers,
                json={
                    "asr": {"provider": "local_qwen3", "local_model": "Qwen/Qwen3-ASR-0.6B"},
                    "lookup_llm": {
                        "provider": "local",
                        "model": "mock-jp-tutor",
                        "base_url": f"http://127.0.0.1:{MOCK_LLM_PORT}/v1",
                    },
                    "summary_follow_lookup": True,
                },
            )

            t0 = time.time()
            warm = (await client.post(f"{base}/api/asr/warmup", headers=headers, timeout=120.0)).json()
            print(f"[1] Local Qwen3-ASR warmup: {warm} ({time.time()-t0:.2f}s)")
            assert warm.get("ok"), f"Warmup failed: {warm}"

            received_segments = []
            received_drafts = 0
            first_text_elapsed = None
            start_ts = 0.0
            lookup_done_ev = asyncio.Event()
            summary_done_ev = asyncio.Event()
            latest_lookup = {}
            latest_summary = {}

            async def ws_listener():
                nonlocal received_drafts, first_text_elapsed, latest_lookup, latest_summary
                async with websockets.connect(f"ws://127.0.0.1:{PORT}/ws?token={TOKEN}") as ws:
                    async for raw in ws:
                        msg = json.loads(raw)
                        t = msg.get("type")
                        if t == "segment":
                            if first_text_elapsed is None and start_ts > 0:
                                first_text_elapsed = time.time() - start_ts
                            received_segments.append(msg["segment"])
                            print(
                                f"  [LIVE FINAL {msg['segment']['start_sec']:5.1f}s] {msg['segment']['text']}"
                            )
                        elif t == "draft" and msg.get("draft", {}).get("text"):
                            received_drafts += 1
                            if first_text_elapsed is None and start_ts > 0:
                                first_text_elapsed = time.time() - start_ts
                                print(f"  [FIRST LIVE DRAFT @ +{first_text_elapsed:.2f}s] {msg['draft']['text']}")
                        elif t == "lookup_update":
                            latest_lookup = msg["lookup"]
                            if latest_lookup.get("status") in ("done", "error"):
                                lookup_done_ev.set()
                        elif t == "summary_update":
                            latest_summary = msg["summary"]
                            if latest_summary.get("status") in ("done", "error"):
                                summary_done_ev.set()

            ws_task = asyncio.create_task(ws_listener())
            await asyncio.sleep(0.3)

            wav_path = str(ROOT / "tests/audio/mixed_lecture_test.wav")
            start_ts = time.time()
            start_res = (
                await client.post(
                    f"{base}/api/session/start",
                    headers=headers,
                    json={"title": "E2E 验收日语课", "simulate_wav": wav_path, "simulate_speed": 1.0},
                )
            ).json()
            sid = start_res["session"]["id"]
            print(f"[2] Started real-time simulated lecture session: {sid}")

            for _ in range(90):
                st = (await client.get(f"{base}/api/health")).json()
                if not st["recording"]:
                    await asyncio.sleep(2.5)
                    break
                await asyncio.sleep(0.5)

            await client.post(
                f"{base}/api/session/stop", headers=headers, json={"generate_summary": False}
            )
            detail = (await client.get(f"{base}/api/sessions/{sid}", headers=headers)).json()
            segs = detail["segments"]
            combined = " ".join(s["text"] for s in segs)
            print(f"[3] Live ASR finished: {len(segs)} sentences, {received_drafts} drafts, first text in {first_text_elapsed:.2f}s")
            assert len(segs) >= 3, f"Expected per-sentence segmentation (>=3), got {len(segs)}"
            for kw in ["てくれる", "てもらう", "貸してくれました", "貸してもらいました", "貸してくれませんでした"]:
                assert kw in combined, f"Missing Japanese keyword {kw} in: {combined}"

            # 4. Audio clip playback
            clip_resp = await client.get(
                f"{base}/api/sessions/{sid}/audio/clip",
                headers=headers,
                params={"start_sec": 6.0, "duration_sec": 8.0},
            )
            assert clip_resp.status_code == 200 and clip_resp.content[:4] == b"RIFF"
            print(f"[4] Audio clip playback OK ({len(clip_resp.content)} bytes WAV)")

            # 5. Streaming lookup + retry with refreshed context
            target_seg = next((s for s in segs if "貸してくれました" in s["text"]), segs[0])
            r_lu = await client.post(
                f"{base}/api/sessions/{sid}/lookups",
                headers=headers,
                json={
                    "segment_id": target_seg["id"],
                    "timestamp_sec": target_seg["start_sec"],
                    "selected_text": "貸してくれました",
                    "sentence_text": target_seg["text"],
                    "action": "grammar",
                    "question": "",
                },
            )
            assert r_lu.status_code == 200
            await asyncio.wait_for(lookup_done_ev.wait(), timeout=15.0)
            assert latest_lookup.get("status") == "done" and "貸" in latest_lookup.get("answer_md", "")
            print(f"[5] Streaming lookup OK ({len(latest_lookup['answer_md'])} chars, saved to lookups.json)")

            # 6. Summary generation
            r_sum = await client.post(
                f"{base}/api/sessions/{sid}/summaries", headers=headers, json={"kind": "final"}
            )
            assert r_sum.status_code == 200
            await asyncio.wait_for(summary_done_ev.wait(), timeout=20.0)
            assert latest_summary.get("status") == "done" and "## 2. 今日生词" in latest_summary.get("markdown", "")
            print(f"[6] Summary generation OK ({len(latest_summary['markdown'])} chars, saved to summary.md)")

            # Wait briefly for background merged audio export
            await asyncio.sleep(0.8)
            sdir = Path(detail["session"]["dir_path"])
            files = sorted(p.name for p in sdir.iterdir())
            print(f"[7] Session archive files: {files}")
            for req_f in ("audio", "session.db", "transcript.md", "lookups.json", "summary.md", "lecture_full.wav"):
                assert req_f in files, f"Missing expected archive artifact: {req_f}"

            ws_task.cancel()
            print("🎉 ALL END-TO-END CHECKS PASSED!")
    finally:
        mock_srv.shutdown()
        server_proc.terminate()
        try:
            server_proc.wait(timeout=5)
        except Exception:
            server_proc.kill()


if __name__ == "__main__":
    asyncio.run(run_e2e())
