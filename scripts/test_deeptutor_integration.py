#!/usr/bin/env python3
"""End-to-end verification of KotoNote x Open DeepTutor v1.7.7 integration:
1. Lesson Markdown bundle & clean mirror export (no WAV/SQLite)
2. Homework extraction, AI quiz validation & exact 10-column DeepTutor CSV format
3. Real subprocess stdio JSON-RPC 2.0 MCP Server (all 6 tools + resources)
4. Full mock DeepTutor v1.7.7 REST sync (KB, Notebook, Practice Queue, Task Board dedupe, MCP register)
5. KotoNote FastAPI endpoint auth (Mac-only enforcement)
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
_TEST_TMP = tempfile.TemporaryDirectory(prefix="kotonote_dt_test_")
os.environ["KOTONOTE_DATA_DIR"] = _TEST_TMP.name
os.environ["KOTONOTE_SUPPORT_DIR"] = _TEST_TMP.name
sys.path.insert(0, str(ROOT / "backend"))

from app.config import SettingsStore
from app.deeptutor_bridge import (
    PRACTICE_CSV_HEADERS,
    build_lesson_export_bundle,
    build_practice_csv_bytes,
    extract_homework_tasks,
    probe_deeptutor,
    register_kotonote_mcp_in_deeptutor,
    sync_session_to_deeptutor,
    validate_practice_questions,
)
from app.llm_engine import LLMEngine
from app.storage import SessionIndexDB, SessionStorage


def _seed_japanese_lesson(data_dir: Path) -> tuple[dict, SessionStorage]:
    idx = SessionIndexDB(data_dir)
    meta = idx.create_session(lesson_num=1, topic="出会い与授受动词")
    st = SessionStorage(Path(meta["dir_path"]))
    st.save_handout("第1課 会話 「①出会い」 手帳=てちょう", ["出会い", "手帳", "貸す"])
    st.add_segment(
        start_sample=0,
        end_sample=16000 * 6,
        start_sec=0.0,
        end_sec=6.0,
        text="今天我们比较一下「てくれる」和「てもらう」。",
    )
    st.add_segment(
        start_sample=16000 * 6,
        end_sample=16000 * 14,
        start_sec=6.0,
        end_sec=14.0,
        text="田中さんが傘を貸してくれました。",
        ruby_text="{田中|たなか}さんが{傘|かさ}を{貸|か}してくれました。",
    )
    # Add a simulated board snapshot
    snap_dir = Path(meta["dir_path"]) / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "snap_00018_test.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    st.add_segment(
        start_sample=16000 * 18,
        end_sample=16000 * 18 + 1600,
        start_sec=18.0,
        end_sec=18.1,
        text="第1課 会話 出会い あのう、すみません！これが落ちましたよ。",
        image_relpath="snapshots/snap_00018_test.png",
    )
    lk = st.create_lookup(
        segment_id=2,
        timestamp_sec=6.0,
        selected_text="貸してくれました",
        sentence_text="田中さんが傘を貸してくれました。",
        action="grammar",
        question="てくれる和てもらう怎么区分主语？",
        context_before=[{"text": "今天我们比较一下「てくれる」和「てもらう」。", "start_sec": 0.0}],
        context_after=[],
        provider="agy",
        model="gemini-4-hydrogen",
    )
    st.update_lookup(
        lk["id"],
        status="done",
        answer_md="「〜てくれる」主语是动作给予者（田中さん）；「〜てもらう」主语是动作接受者（私）。",
    )
    sm = st.create_summary(
        kind="final",
        start_sec=0.0,
        end_sec=60.0,
        missing_ranges=[],
        provider="agy",
        model="gemini-4-neon",
    )
    st.update_summary(
        sm["id"],
        status="done",
        markdown="""# 第1课 · 出会い与授受动词 课堂笔记

## 1. 课程脉络
本节课对比了授受动词「てくれる」和「てもらう」，并学习了「出会い」对话。

## 2. 今日生词
- 出会い（であい）：相遇
- 手帳（てちょう）：记事本
- 貸す（かす）：借出

## 3. 核心语法
- 「〜てくれる」表示别人为我做某事，主语为对方。

## 4. 疑难回顾
- `[00:00:06]` 区分「てくれる」与「てもらう」的主语视角。

## 5. 作业与预告
- 作业：用「てくれる」和「てもらう」各造 3 个日语例句。
- 预习：下节课预习第 2 课课后单词并跟读课文音频。
- 补充：未提及
""",
    )
    idx.update_meta(meta["id"], duration_sec=60.0, segment_count=3, lookup_count=1, status="completed")
    return idx.get_session(meta["id"]), st


def test_parsers_and_export() -> None:
    with tempfile.TemporaryDirectory() as td:
        data_dir = Path(td)
        meta, st = _seed_japanese_lesson(data_dir)
        bundle = build_lesson_export_bundle(meta, st, mirror_root=data_dir / "mirror")
        assert set(bundle["files"].keys()) == {
            "01_课堂笔记.md",
            "02_课堂逐字稿.md",
            "03_疑难词句本.md",
            "04_讲义与板书OCR.md",
        }, bundle["files"].keys()
        assert Path(bundle["mirror_dir"], "01_课堂笔记.md").exists()
        assert "http://127.0.0.1:18765/?session=" in bundle["files"]["02_课堂逐字稿.md"]
        assert "{田中|たなか}" not in bundle["files"]["02_课堂逐字稿.md"]  # ruby stripped cleanly

        tasks = extract_homework_tasks(bundle["summary_md"], bundle["title"])
        assert len(tasks) == 2, tasks
        assert "てくれる" in tasks[0]["title"]
        assert not any("未提及" in t["title"] for t in tasks)

        raw_qs = [
            {
                "question": "「田中さんが傘を貸してくれました」中，动作的发出者是谁？",
                "question_type": "single_choice",
                "A": "A. 我",
                "B": "B. 田中先生",
                "C": "C. 第三方",
                "D": "D. 不确定",
                "correct_answer": "b",
                "explanation": "てくれる的主语是给予动作的一方。",
                "tags": "日语,授受动词",
            },
            {
                "question": "「手帳（てちょう）」的意思是手机。",
                "question_type": "true_false",
                "A": "",
                "B": "",
                "C": "",
                "D": "",
                "correct_answer": "错",
                "explanation": "手帳是记事本。",
                "tags": "日语,生词",
            },
            {
                "question": "请把「田中先生借给了我一把伞」翻译成日语。",
                "question_type": "short_answer",
                "A": "",
                "B": "",
                "C": "",
                "D": "",
                "correct_answer": "田中さんが傘を貸してくれました。",
                "explanation": "使用授受动词てくれる。",
                "tags": "日语,翻译",
            },
            # Invalid choice missing options should be dropped safely
            {
                "question": "bad question",
                "question_type": "single_choice",
                "A": "only one",
                "correct_answer": "A",
            },
        ]
        valid = validate_practice_questions(raw_qs)
        assert len(valid) == 3, valid
        assert valid[0]["A"] == "我" and valid[0]["correct_answer"] == "B"
        assert valid[1]["correct_answer"] == "false"
        csv_bytes = build_practice_csv_bytes(valid)
        rows = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
        assert rows[0] == PRACTICE_CSV_HEADERS
        assert len(rows) == 4
    print("[PASS] Markdown bundle, homework parser, quiz validator & DeepTutor 10-col CSV verified")


def test_real_stdio_mcp_server() -> None:
    with tempfile.TemporaryDirectory() as td:
        data_dir = Path(td)
        meta, _ = _seed_japanese_lesson(data_dir)
        sid = meta["id"]

        env = {
            **os.environ,
            "KOTONOTE_DATA_DIR": str(data_dir),
            "KOTONOTE_SUPPORT_DIR": str(data_dir),
            "KOTONOTE_BASE_URL": "http://127.0.0.1:18765",
            "PYTHONUNBUFFERED": "1",
        }
        proc = subprocess.Popen(
            [sys.executable, "-m", "app.mcp_server"],
            cwd=str(ROOT / "backend"),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin and proc.stdout

        def rpc(method: str, params: dict | None = None, req_id: int | None = 1) -> dict | None:
            msg = {"jsonrpc": "2.0", "method": method}
            if req_id is not None:
                msg["id"] = req_id
            if params is not None:
                msg["params"] = params
            proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            if req_id is None:
                return None
            line = proc.stdout.readline()
            assert line, f"EOF waiting for response to {method}: stderr={proc.stderr.read()}"
            return json.loads(line)

        try:
            init_r = rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}}, 1)
            assert init_r["result"]["protocolVersion"] == "2025-03-26"
            assert init_r["result"]["serverInfo"]["name"] == "kotonote"
            rpc("notifications/initialized", {}, None)

            ping_r = rpc("ping", {}, 2)
            assert ping_r["result"] == {}

            tools_r = rpc("tools/list", {}, 3)
            tool_names = [t["name"] for t in tools_r["result"]["tools"]]
            assert tool_names == [
                "list_lessons",
                "search_lectures",
                "get_lesson_summary",
                "get_lesson_transcript",
                "get_lesson_lookups",
                "get_board_snapshots",
            ], tool_names

            r_list = json.loads(rpc("tools/call", {"name": "list_lessons", "arguments": {}}, 4)["result"]["content"][0]["text"])
            assert r_list["total"] == 1 and r_list["lessons"][0]["session_id"] == sid

            r_search = json.loads(
                rpc("tools/call", {"name": "search_lectures", "arguments": {"query": "傘"}}, 5)["result"]["content"][0]["text"]
            )
            assert r_search["total"] >= 1
            hit = r_search["hits"][0]
            assert hit["timestamp"] == "00:00:06"
            assert f"/?session={sid}&t=6" in hit["replay_url"]
            assert len(hit["context_before"]) == 1

            r_sum = json.loads(
                rpc("tools/call", {"name": "get_lesson_summary", "arguments": {"session_id": sid}}, 6)["result"]["content"][0]["text"]
            )
            assert "今日生词" in r_sum["summary_md"] and "手帳" in r_sum["handout_text"]

            r_tr = json.loads(
                rpc("tools/call", {"name": "get_lesson_transcript", "arguments": {"session_id": sid, "start_sec": 5}}, 7)["result"]["content"][0]["text"]
            )
            assert r_tr["returned_count"] == 2

            r_lk = json.loads(
                rpc("tools/call", {"name": "get_lesson_lookups", "arguments": {"session_id": sid}}, 8)["result"]["content"][0]["text"]
            )
            assert r_lk["total"] == 1 and "貸してくれました" in r_lk["lookups"][0]["selected_text"]

            r_sn = json.loads(
                rpc("tools/call", {"name": "get_board_snapshots", "arguments": {"session_id": sid}}, 9)["result"]["content"][0]["text"]
            )
            assert r_sn["total"] == 1 and "出会い" in r_sn["snapshots"][0]["ocr_text"]

            res_list = rpc("resources/list", {}, 10)["result"]["resources"]
            assert any(r["uri"] == f"kotonote://session/{sid}/summary" for r in res_list)
            res_read = rpc("resources/read", {"uri": f"kotonote://session/{sid}/summary"}, 11)["result"]["contents"][0]
            assert "核心语法" in res_read["text"]
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
    print("[PASS] Real subprocess stdio MCP Server verified (initialize + 6 tools + resources)")


async def _run_mock_deeptutor_flow() -> None:
    with tempfile.TemporaryDirectory() as td:
        data_dir = Path(td)
        meta, st = _seed_japanese_lesson(data_dir)
        settings_store = SettingsStore(support_dir=data_dir)
        llm = LLMEngine(settings_store.keychain)

        # Stateful mock DeepTutor v1.7.7 backend
        state = {
            "kbs": {},
            "notebooks": [],
            "records": [],
            "staged": {},
            "committed": [],
            "cards": [],
            "mcp_servers": {},
        }

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            method = request.method
            if path in ("/health/ready", "/health/live"):
                return httpx.Response(200, json={"status": "ok"})
            if path == "/api/knowledge-bases" and method == "GET":
                return httpx.Response(
                    200,
                    json=[{"name": n, "is_default": False, "statistics": {}, "status": "ready"} for n in state["kbs"]],
                )
            if path == "/api/knowledge-bases" and method == "POST":
                body = request.content.decode("utf-8", errors="ignore")
                kb = "日语课堂_KotoNote"
                state["kbs"].setdefault(kb, []).append(body)
                return httpx.Response(200, json={"success": True, "kb_name": kb})
            if path.startswith("/api/knowledge-bases/") and path.endswith("/upload") and method == "POST":
                state["kbs"].setdefault("日语课堂_KotoNote", []).append("upload")
                return httpx.Response(200, json={"success": True})
            if path == "/api/notebooks" and method == "GET":
                return httpx.Response(200, json={"notebooks": state["notebooks"], "total": len(state["notebooks"])})
            if path == "/api/notebooks" and method == "POST":
                data = json.loads(request.content.decode())
                nb = {"id": f"nb_{len(state['notebooks'])+1}", "name": data["name"], "records": []}
                state["notebooks"].append(nb)
                return httpx.Response(200, json={"success": True, "notebook": nb})
            if path == "/api/notebooks/actions/add-record" and method == "POST":
                data = json.loads(request.content.decode())
                rec = {"id": f"rec_{len(state['records'])+1}", **data}
                state["records"].append(rec)
                return httpx.Response(200, json={"success": True, "record": rec, "added_to_notebooks": data["notebook_ids"]})
            if path == "/api/question-notebook/practice/import/preview" and method == "POST":
                tok = f"tok_{len(state['staged'])+1}"
                state["staged"][tok] = request.content
                return httpx.Response(200, json={"token": tok, "total": 2, "valid": 2, "errors": []})
            if path == "/api/question-notebook/practice/import/commit" and method == "POST":
                data = json.loads(request.content.decode())
                tok = data["token"]
                assert tok in state["staged"]
                state["committed"].append(tok)
                return httpx.Response(200, json={"imported": 2})
            if path == "/api/task-board" and method == "GET":
                return httpx.Response(200, json={"revision": 1, "cards": state["cards"]})
            if path == "/api/task-board/cards" and method == "POST":
                data = json.loads(request.content.decode())
                state["cards"].append({"id": f"c_{len(state['cards'])+1}", **data})
                return httpx.Response(201, json={"revision": 2, "cards": state["cards"]})
            if path == "/api/settings/mcp" and method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "servers": state["mcp_servers"],
                        "status": {k: {"status": "connected", "tools": ["list_lessons"] * 6} for k in state["mcp_servers"]},
                    },
                )
            if path.startswith("/api/settings/mcp/servers/") and method == "PUT":
                name = path.rsplit("/", 1)[-1]
                data = json.loads(request.content.decode())
                state["mcp_servers"][name] = data
                return httpx.Response(
                    200,
                    json={
                        "servers": state["mcp_servers"],
                        "status": {name: {"status": "connected", "tools": ["list_lessons"] * 6}},
                    },
                )
            return httpx.Response(404, json={"detail": f"unhandled {method} {path}"})

        transport = httpx.MockTransport(handler)

        def _mock_client(timeout: float = 20.0) -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=transport, timeout=timeout)

        # Fake LLM quiz response so test runs completely offline
        async def _fake_stream_with_fallback(**kwargs):
            sample = json.dumps(
                [
                    {
                        "question": "「田中さんが傘を貸してくれました」中，谁借出了伞？",
                        "question_type": "single_choice",
                        "A": "我",
                        "B": "田中先生",
                        "C": "老师",
                        "D": "朋友",
                        "correct_answer": "B",
                        "explanation": "てくれる表示别人为我做某事。",
                        "tags": "日语,授受动词",
                    },
                    {
                        "question": "「出会い」的正确读音是であい。",
                        "question_type": "true_false",
                        "A": "",
                        "B": "",
                        "C": "",
                        "D": "",
                        "correct_answer": "true",
                        "explanation": "出会い（であい）意为相遇。",
                        "tags": "日语,生词",
                    },
                ],
                ensure_ascii=False,
            )
            if kwargs.get("on_usage"):
                kwargs["on_usage"]({"input_tokens": 300, "output_tokens": 120, "total_tokens": 420, "model": "gemini-4-neon"})
            yield sample, "agy", "gemini-4-neon"

        with patch("app.deeptutor_bridge._make_client", side_effect=_mock_client), patch.object(
            llm, "stream_with_fallback", side_effect=_fake_stream_with_fallback
        ):
            p1 = await probe_deeptutor("http://127.0.0.1:18801")
            assert p1["online"] is True and p1["mcp_registered"] is False

            reg = await register_kotonote_mcp_in_deeptutor(
                base_url="http://127.0.0.1:18801",
                data_dir=data_dir,
                support_dir=data_dir,
            )
            assert reg["ok"] is True
            assert state["mcp_servers"]["kotonote"]["type"] == "stdio"
            assert state["mcp_servers"]["kotonote"]["args"] == ["-m", "app.mcp_server"]

            p2 = await probe_deeptutor("http://127.0.0.1:18801")
            assert p2["mcp_registered"] is True

            rep1 = await sync_session_to_deeptutor(
                meta=meta,
                storage=st,
                settings=settings_store.current,
                llm_engine=llm,
                mirror_root=data_dir / "mirror",
            )
            assert rep1["ok"] is True, rep1
            assert rep1["results"]["knowledge_base"]["status"] == "ok"
            assert rep1["results"]["notebook"]["status"] == "ok"
            assert rep1["results"]["practice"]["status"] == "ok" and rep1["results"]["practice"]["count"] == 2
            assert rep1["results"]["task_board"]["status"] == "ok" and rep1["results"]["task_board"]["created"] == 2
            assert st.get_ai_usage_summary()["by_task"]["deeptutor_quiz"]["calls"] == 1

            # Sync a second time: task cards should deduplicate, quiz should reuse cache, KB should upload incrementally
            rep2 = await sync_session_to_deeptutor(
                meta=meta,
                storage=st,
                settings=settings_store.current,
                llm_engine=llm,
                mirror_root=data_dir / "mirror",
            )
            assert rep2["results"]["knowledge_base"]["action"] == "增量上传"
            assert rep2["results"]["practice"]["source"] == "cached"
            assert rep2["results"]["task_board"]["created"] == 0
            assert rep2["results"]["task_board"]["skipped_duplicates"] == 2
            assert len(state["cards"]) == 2
    print("[PASS] Full mock DeepTutor v1.7.7 sync, quiz cache, task dedupe & MCP registration verified")


def test_server_mac_only_guard() -> None:
    os.environ["KOTONOTE_TOKEN"] = "mac-secret"
    import app.server as srv

    srv.AUTH_TOKEN = "mac-secret"
    srv.lan_access_enabled = True
    pad_tok = srv.ipad_token
    client = TestClient(srv.app)
    ext = TestClient(srv.app, client=("192.168.1.50", 54321))

    # iPad MUST NOT access DeepTutor host endpoints or receive deeptutor settings in bootstrap
    assert ext.get(f"/api/deeptutor/status?token={pad_tok}").status_code == 403
    assert ext.post(f"/api/deeptutor/register-mcp?token={pad_tok}", json={}).status_code == 403
    boot_pad = ext.get(f"/api/bootstrap?token={pad_tok}").json()
    assert "deeptutor" not in boot_pad["settings"]

    # Mac loopback CAN access DeepTutor status cleanly (returns offline JSON if not running)
    r_mac = client.get("/api/deeptutor/status?base_url=http://127.0.0.1:19999", headers={"X-KotoNote-Token": "mac-secret"})
    assert r_mac.status_code == 200
    assert r_mac.json()["online"] is False
    srv.lan_access_enabled = False
    print("[PASS] Server Mac-only security gate for DeepTutor routes verified")


def main() -> None:
    test_parsers_and_export()
    test_real_stdio_mcp_server()
    asyncio.run(_run_mock_deeptutor_flow())
    test_server_mac_only_guard()
    print("ALL DEEPTUTOR INTEGRATION TESTS PASSED")


if __name__ == "__main__":
    main()
