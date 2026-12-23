from __future__ import annotations

import asyncio
import base64
import os
import socket
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import LLMTargetSettings, SettingsStore, detect_google_drive_archive_dir, estimate_cost_info
from .session_manager import SessionManager
from .storage import SessionIndexDB

AUTH_TOKEN = os.environ.get("KOTONOTE_TOKEN", "").strip()
SERVER_PORT = int(os.environ.get("KOTONOTE_PORT", "18765"))
ROOT_DIR = Path(__file__).resolve().parents[2]
FRONTEND_DIR = Path(os.environ.get("KOTONOTE_FRONTEND_DIR", str(ROOT_DIR / "frontend")))
RECORDER_BIN = Path(os.environ.get("KOTONOTE_RECORDER_BIN", str(ROOT_DIR / "build" / "kotonote-recorder")))
OCR_BIN = Path(os.environ.get("KOTONOTE_OCR_BIN", str(ROOT_DIR / "build" / "kotonote-ocr")))
QR_BIN = Path(os.environ.get("KOTONOTE_QR_BIN", str(ROOT_DIR / "build" / "kotonote-qr")))
FURIGANA_BIN = Path(os.environ.get("KOTONOTE_FURIGANA_BIN", str(ROOT_DIR / "build" / "kotonote-furigana")))

# LAN access for iPad companion is OFF by default and toggled explicitly from Mac UI
lan_access_enabled: bool = False

settings_store = SettingsStore()
index_db = SessionIndexDB()
manager = SessionManager(
    settings_store=settings_store,
    index_db=index_db,
    recorder_bin=RECORDER_BIN,
    ocr_bin=OCR_BIN,
    furigana_bin=FURIGANA_BIN,
)


def _is_loopback(host: Optional[str]) -> bool:
    return host in ("127.0.0.1", "::1", "localhost", "testclient", None)


def _is_virtual_proxy_ip(ip: str) -> bool:
    # Filter common VPN / Clash / Surge fake-IP & TUN ranges so iPad gets the real Wi-Fi/USB LAN IP
    return (
        ip.startswith("127.")
        or ip.startswith("169.254.")
        or ip.startswith("198.18.")
        or ip.startswith("198.19.")
        or ip == "172.19.0.1"
    )


def _list_lan_ips() -> list[str]:
    ips: list[str] = []
    # 1. Prefer real macOS physical interfaces first (en0 Wi-Fi, bridge100 Hotspot, en1..en8 USB/iPad)
    # so VPN / Clash Verge TUN interfaces (e.g. 172.19.0.1 / 198.18.x.x) never hijack the QR code!
    for iface in ("en0", "bridge100", "en1", "en2", "en3", "en4", "en5", "en6", "en7", "en8"):
        try:
            proc = subprocess.run(
                ["/usr/sbin/ipconfig", "getifaddr", iface],
                capture_output=True,
                text=True,
                timeout=1,
            )
            ip = proc.stdout.strip()
            if ip and not _is_virtual_proxy_ip(ip) and ip not in ips:
                ips.append(ip)
        except Exception:
            pass
    # 2. Fallback to primary outbound UDP socket IP only if not a virtual proxy/TUN IP
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not _is_virtual_proxy_ip(ip) and ip not in ips:
            ips.append(ip)
    except Exception:
        pass
    return ips


def _generate_qr_base64(text: str) -> str:
    if not QR_BIN.exists():
        return ""
    try:
        proc = subprocess.run(
            [str(QR_BIN), text],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def verify_token(
    request: Request,
    x_kotonote_token: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> None:
    client_host = request.client.host if request.client else None
    if not _is_loopback(client_host) and not lan_access_enabled:
        raise HTTPException(status_code=403, detail="iPad 局域网协作未开启")
    if not AUTH_TOKEN:
        return
    supplied = (x_kotonote_token or token or "").strip()
    if supplied != AUTH_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized local client")


def verify_mac_only(
    request: Request,
    x_kotonote_token: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> None:
    verify_token(request, x_kotonote_token, token)
    client_host = request.client.host if request.client else None
    if not _is_loopback(client_host):
        raise HTTPException(status_code=403, detail="此操作仅限 Mac 主机执行")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    manager.start_background_tasks()
    try:
        yield
    finally:
        await manager.shutdown()


app = FastAPI(title="KotoNote Local Server", lifespan=lifespan)


@app.middleware("http")
async def lan_gate_middleware(request: Request, call_next):
    client_host = request.client.host if request.client else None
    if not _is_loopback(client_host) and not lan_access_enabled:
        return JSONResponse({"detail": "iPad 局域网协作尚未开启，请在 Mac 端点击顶栏「📱 iPad」开启。"}, status_code=403)
    return await call_next(request)


if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


# --- Request Models ---

class StartSessionReq(BaseModel):
    title: Optional[str] = None
    lesson_num: Optional[int] = None
    topic: str = ""
    simulate_wav: Optional[str] = None
    simulate_speed: float = 1.0


class RenameSessionReq(BaseModel):
    lesson_num: Optional[int] = None
    topic: str = ""
    title: Optional[str] = None


class ArchiveGDriveReq(BaseModel):
    delete_local_audio: bool = False


class ClearLocalAudioReq(BaseModel):
    force: bool = False


class StopSessionReq(BaseModel):
    generate_summary: bool = False


class EditSegmentReq(BaseModel):
    edited_text: str


class CreateLookupReq(BaseModel):
    segment_id: Optional[int] = None
    timestamp_sec: float = 0.0
    selected_text: str
    sentence_text: str
    action: str = "vocab"
    question: str = ""
    scope: str = "standard"


class RetryLookupReq(BaseModel):
    sentence_text: Optional[str] = None
    refresh_context: bool = True
    scope: str = "standard"


class FollowupLookupReq(BaseModel):
    question: str
    scope: str = "standard"


class HandoutTextReq(BaseModel):
    text: str


class HandoutTermsReq(BaseModel):
    terms: list[str]


class RefineActionReq(BaseModel):
    action: str  # accept | revert


class HandoutImageB64Req(BaseModel):
    image_base64: str
    filename: str = "slide.png"
    note: str = ""


class LanToggleReq(BaseModel):
    enabled: bool


class SummaryReq(BaseModel):
    kind: str = "final"


class KeychainReq(BaseModel):
    provider: str
    secret: str


class TestLLMReq(BaseModel):
    provider: str
    model: str = ""
    base_url: str = ""
    reasoning_effort: str = ""


# --- Routes ---

@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "recording": manager.is_recording, "asr_state": manager.local_asr.state}


@app.get("/", response_class=HTMLResponse)
async def index_page(request: Request, token: Optional[str] = Query(default=None)):
    client_host = request.client.host if request.client else None
    if not _is_loopback(client_host):
        if not lan_access_enabled:
            return HTMLResponse("<h3>iPad 协作未开启</h3><p>请在 Mac 端 KotoNote 顶栏点击「📱 iPad」开启局域网协作。</p>", status_code=403)
        if AUTH_TOKEN and (token or "").strip() != AUTH_TOKEN:
            return HTMLResponse("<h3>无效访问令牌</h3><p>请重新扫描 Mac 端 KotoNote 显示的二维码。</p>", status_code=401)
    html_path = FRONTEND_DIR / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h3>Frontend missing</h3>", status_code=500)
    html = html_path.read_text(encoding="utf-8")
    if AUTH_TOKEN and token == AUTH_TOKEN:
        inject = f"<script>window.__KOTONOTE_TOKEN__ = {AUTH_TOKEN!r};</script></head>"
        html = html.replace("</head>", inject, 1)
    return HTMLResponse(html)


@app.get("/api/lan/info", dependencies=[Depends(verify_mac_only)])
async def get_lan_info(request: Request) -> dict[str, Any]:
    port = request.url.port or SERVER_PORT
    ips = _list_lan_ips()
    urls = [
        f"http://{ip}:{port}/?token={AUTH_TOKEN}&mode=ipad" if AUTH_TOKEN else f"http://{ip}:{port}/?mode=ipad"
        for ip in ips
    ]
    primary_url = urls[0] if urls else ""
    qr_b64 = _generate_qr_base64(primary_url) if primary_url else ""
    return {
        "enabled": lan_access_enabled,
        "port": port,
        "ips": ips,
        "urls": urls,
        "primary_url": primary_url,
        "qr_base64": qr_b64,
    }


@app.post("/api/lan/toggle", dependencies=[Depends(verify_mac_only)])
async def toggle_lan(req: LanToggleReq, request: Request) -> dict[str, Any]:
    global lan_access_enabled
    lan_access_enabled = bool(req.enabled)
    return await get_lan_info(request)


@app.get("/api/bootstrap", dependencies=[Depends(verify_token)])
async def bootstrap() -> dict[str, Any]:
    sessions = index_db.list_sessions(limit=20)
    latest_id = sessions[0]["id"] if sessions else None
    return {
        "settings": settings_store.current.to_dict(),
        "active_session_id": manager.active_session_id,
        "latest_session_id": latest_id,
        "recording": manager.is_recording,
    }


@app.get("/api/settings", dependencies=[Depends(verify_token)])
async def get_settings() -> dict[str, Any]:
    cur = settings_store.current
    gd = detect_google_drive_archive_dir(cur.google_drive_dir)
    return {
        "settings": cur.to_dict(),
        "keychain": settings_store.keychain.status_map(),
        "devices": manager.list_audio_devices(),
        "cost": estimate_cost_info(cur),
        "google_drive_detected": str(gd) if gd else "",
    }


@app.put("/api/settings", dependencies=[Depends(verify_token)])
async def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
    prev_provider = settings_store.current.asr.provider
    prev_model = settings_store.current.asr.local_model

    # Validate cloud ASR before switching during active recording
    new_asr = patch.get("asr") if isinstance(patch.get("asr"), dict) else {}
    target_provider = new_asr.get("provider", prev_provider)
    if target_provider != prev_provider and target_provider != "local_qwen3":
        from .config import AppSettings
        trial = AppSettings.from_dict({**settings_store.current.to_dict(), **patch})
        ok, msg = await manager.cloud_asr.check_available(trial.asr)
        if not ok:
            raise HTTPException(status_code=400, detail=f"无法切换到 {target_provider}：{msg}（已保留原转写服务）")

    cur = settings_store.update(patch)
    # Reset cloud fallback flag when user updates ASR settings so new config takes effect immediately
    manager._cloud_fallback_active = False
    # Reset local streaming window cleanly if model switched
    if cur.asr.provider == "local_qwen3" and cur.asr.local_model != prev_model:
        manager.local_asr.reset_stream()
        asyncio.create_task(manager.warmup_asr())

    return {
        "settings": cur.to_dict(),
        "cost": estimate_cost_info(cur),
    }


@app.post("/api/settings/keychain", dependencies=[Depends(verify_token)])
async def save_keychain(req: KeychainReq) -> dict[str, Any]:
    saved = settings_store.keychain.set(req.provider, req.secret)
    return {"ok": True, "saved": saved, "provider": req.provider}


@app.post("/api/settings/test-llm", dependencies=[Depends(verify_token)])
async def test_llm(req: TestLLMReq) -> dict[str, Any]:
    target = LLMTargetSettings(
        provider=req.provider,
        model=req.model,
        base_url=req.base_url,
        reasoning_effort=req.reasoning_effort,
    )
    return await manager.llm.test_connection(
        target, settings_store.current.codex_path, settings_store.current.agy_path
    )


@app.post("/api/asr/warmup", dependencies=[Depends(verify_token)])
async def warmup_asr() -> dict[str, Any]:
    return await manager.warmup_asr()


@app.get("/api/session/next-suggestion", dependencies=[Depends(verify_token)])
async def next_lesson_suggestion() -> dict[str, Any]:
    gd = detect_google_drive_archive_dir(settings_store.current.google_drive_dir)
    return {
        **manager.suggest_next_lesson(),
        "google_drive_dir": str(gd) if gd else "",
    }


@app.post("/api/session/start", dependencies=[Depends(verify_token)])
async def start_session(req: StartSessionReq) -> dict[str, Any]:
    meta = await manager.start_recording(
        title=req.title,
        lesson_num=req.lesson_num,
        topic=req.topic,
        simulate_wav=req.simulate_wav,
        simulate_speed=req.simulate_speed,
    )
    return {"session": meta}


@app.post("/api/session/stop", dependencies=[Depends(verify_token)])
async def stop_session(req: StopSessionReq) -> dict[str, Any]:
    return await manager.stop_recording(generate_summary=req.generate_summary)


@app.post("/api/session/demo", dependencies=[Depends(verify_token)])
async def demo_session() -> dict[str, Any]:
    meta = await manager.create_demo_session()
    return {"session": meta}


@app.get("/api/sessions", dependencies=[Depends(verify_token)])
async def list_sessions() -> dict[str, Any]:
    return {"sessions": index_db.list_sessions(limit=100)}


@app.get("/api/sessions/{session_id}", dependencies=[Depends(verify_token)])
async def get_session_detail(session_id: str) -> dict[str, Any]:
    try:
        meta, storage, _ = manager.open_storage(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {
        "session": meta,
        "is_active_recording": manager.is_recording and manager.active_session_id == session_id,
        "segments": storage.get_segments(),
        "draft": storage.get_draft(),
        "lookups": storage.list_lookups(),
        "summaries": storage.list_summaries(),
        "gaps": storage.list_gaps(),
        "handout": storage.get_handout(),
        "proofread": manager.current_proofread_payload(session_id),
    }


@app.get("/api/handout", dependencies=[Depends(verify_token)])
async def get_handout(session_id: Optional[str] = Query(default=None)) -> dict[str, Any]:
    return manager.get_handout(session_id)


@app.put("/api/handout", dependencies=[Depends(verify_token)])
async def put_handout(req: HandoutTextReq, session_id: Optional[str] = Query(default=None)) -> dict[str, Any]:
    return await manager.save_handout_text(session_id, req.text)


@app.put("/api/handout/terms", dependencies=[Depends(verify_token)])
async def put_handout_terms(req: HandoutTermsReq, session_id: Optional[str] = Query(default=None)) -> dict[str, Any]:
    return await manager.update_handout_terms(session_id, req.terms)


@app.post("/api/handout/image", dependencies=[Depends(verify_token)])
async def post_handout_image(
    req: HandoutImageB64Req, session_id: Optional[str] = Query(default=None)
) -> dict[str, Any]:
    b64 = req.image_base64.strip()
    if "," in b64:
        b64 = b64.split(",", 1)[1]
    try:
        img_bytes = base64.b64decode(b64)
    except Exception:
        raise HTTPException(status_code=400, detail="无效的图片 Base64 数据")
    suffix = Path(req.filename or "slide.png").suffix or ".png"
    try:
        return await manager.import_handout_image(session_id, img_bytes, suffix=suffix)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.patch("/api/sessions/{session_id}/segments/{segment_id}", dependencies=[Depends(verify_token)])
async def patch_segment(session_id: str, segment_id: int, req: EditSegmentReq) -> dict[str, Any]:
    try:
        _, storage, _ = manager.open_storage(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    ruby = manager.annotate_text_offline(storage, req.edited_text)
    updated = storage.edit_segment(segment_id, req.edited_text, ruby_text=ruby)
    if not updated:
        raise HTTPException(status_code=404, detail="找不到该字幕行")
    await manager.broadcast({"type": "segment_updated", "session_id": session_id, "segment": updated})
    await manager.broadcast(manager.current_proofread_payload(session_id))
    return updated


@app.post("/api/sessions/{session_id}/segments/{segment_id}/refine-action", dependencies=[Depends(verify_token)])
async def refine_action_segment(session_id: str, segment_id: int, req: RefineActionReq) -> dict[str, Any]:
    try:
        _, storage, _ = manager.open_storage(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    updated = storage.resolve_segment_refinement(
        segment_id,
        req.action,
        furigana_fn=lambda t: manager.annotate_text_offline(storage, t),
    )
    if not updated:
        raise HTTPException(status_code=404, detail="找不到该字幕行")
    await manager.broadcast({"type": "segment_updated", "session_id": session_id, "segment": updated})
    await manager.broadcast(manager.current_proofread_payload(session_id))
    return updated


@app.post("/api/sessions/{session_id}/proofread-pending", dependencies=[Depends(verify_token)])
async def proofread_pending(session_id: str) -> dict[str, Any]:
    try:
        return await manager.proofread_pending_segments(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/sessions/{session_id}/snapshots", dependencies=[Depends(verify_token)])
async def post_board_snapshot(session_id: str, req: HandoutImageB64Req) -> dict[str, Any]:
    b64 = req.image_base64.strip()
    if "," in b64:
        b64 = b64.split(",", 1)[1]
    try:
        img_bytes = base64.b64decode(b64)
    except Exception:
        raise HTTPException(status_code=400, detail="无效的图片数据")
    suffix = Path(req.filename or "board.jpg").suffix or ".jpg"
    try:
        return await manager.add_board_snapshot(session_id, img_bytes, suffix=suffix, note=req.note)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/sessions/{session_id}/snapshots/{filename}", dependencies=[Depends(verify_token)])
async def get_board_snapshot(session_id: str, filename: str):
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    try:
        meta, _, _ = manager.open_storage(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    path = Path(meta["dir_path"]) / "snapshots" / filename
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="图片不存在")
    return FileResponse(str(path))


@app.get("/api/sessions/{session_id}/audio/clip", dependencies=[Depends(verify_token)])
async def audio_clip(
    session_id: str,
    start_sec: float = Query(0.0, ge=0.0),
    duration_sec: float = Query(18.0, ge=1.0, le=120.0),
    pre_roll_sec: float = Query(1.5, ge=0.0, le=10.0),
) -> Response:
    try:
        _, _, audio = manager.open_storage(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    wav_bytes = audio.extract_clip_wav_bytes(
        start_sec=start_sec, duration_sec=duration_sec, pre_roll_sec=pre_roll_sec
    )
    return Response(content=wav_bytes, media_type="audio/wav")


@app.post("/api/sessions/{session_id}/lookups", dependencies=[Depends(verify_token)])
async def create_lookup(session_id: str, req: CreateLookupReq) -> dict[str, Any]:
    try:
        return await manager.create_and_run_lookup(
            session_id,
            segment_id=req.segment_id,
            timestamp_sec=req.timestamp_sec,
            selected_text=req.selected_text,
            sentence_text=req.sentence_text,
            action=req.action,
            question=req.question,
            scope=req.scope,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/sessions/{session_id}/lookups/retry-failed", dependencies=[Depends(verify_token)])
async def retry_failed_lookups(session_id: str) -> dict[str, Any]:
    try:
        items = await manager.retry_all_failed_lookups(session_id)
        return {"count": len(items), "lookups": items}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/sessions/{session_id}/lookups/{lookup_id}/retry", dependencies=[Depends(verify_token)])
async def retry_lookup(session_id: str, lookup_id: str, req: RetryLookupReq) -> dict[str, Any]:
    try:
        return await manager.retry_lookup(
            session_id,
            lookup_id,
            sentence_text=req.sentence_text,
            refresh_context=req.refresh_context,
            scope=req.scope,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/sessions/{session_id}/lookups/{lookup_id}/followup", dependencies=[Depends(verify_token)])
async def followup_lookup(session_id: str, lookup_id: str, req: FollowupLookupReq) -> dict[str, Any]:
    try:
        return await manager.followup_lookup(
            session_id,
            lookup_id,
            question=req.question,
            scope=req.scope,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/sessions/{session_id}/summaries", dependencies=[Depends(verify_token)])
async def create_summary(session_id: str, req: SummaryReq) -> dict[str, Any]:
    try:
        return await manager.start_summary(session_id, kind=req.kind)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.patch("/api/sessions/{session_id}", dependencies=[Depends(verify_token)])
async def rename_session(session_id: str, req: RenameSessionReq) -> dict[str, Any]:
    try:
        meta = manager.rename_session(
            session_id, lesson_num=req.lesson_num, topic=req.topic, title=req.title
        )
        return {"session": meta}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/sessions/{session_id}/archive-gdrive", dependencies=[Depends(verify_token)])
async def archive_session_gdrive(session_id: str, req: ArchiveGDriveReq) -> dict[str, Any]:
    try:
        return await manager.archive_session_to_gdrive(
            session_id, delete_local_audio=req.delete_local_audio
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sessions/{session_id}/clear-local-audio", dependencies=[Depends(verify_token)])
async def clear_session_local_audio(session_id: str, req: ClearLocalAudioReq) -> dict[str, Any]:
    try:
        return manager.clear_session_local_audio(session_id, force=req.force)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sessions/{session_id}/open-finder", dependencies=[Depends(verify_token)])
async def open_in_finder(session_id: str, target: str = Query(default="local")) -> dict[str, Any]:
    meta = index_db.get_session(session_id)
    if not meta:
        raise HTTPException(status_code=404, detail="课程不存在")
    path = meta["cloud_archive_path"] if (target == "cloud" and meta.get("cloud_archive_path")) else meta["dir_path"]
    subprocess.Popen(["/usr/bin/open", path])
    return {"ok": True, "path": path}


@app.post("/api/shutdown", dependencies=[Depends(verify_token)])
async def shutdown_endpoint() -> dict[str, Any]:
    await manager.shutdown()
    return {"ok": True}


@app.websocket("/ws")
async def websocket_endpoint(
    ws: WebSocket,
    token: Optional[str] = Query(default=None),
    last_seq: int = Query(default=0),
):
    client_host = ws.client.host if ws.client else None
    if not _is_loopback(client_host) and not lan_access_enabled:
        await ws.close(code=4403)
        return
    if AUTH_TOKEN and (token or "").strip() != AUTH_TOKEN:
        await ws.close(code=4401)
        return
    await ws.accept()
    q = manager.subscribe()
    try:
        await ws.send_json(manager.current_metrics_payload())
        await ws.send_json(manager.current_proofread_payload())
        if last_seq > 0:
            for missed in manager.replay_events_since(last_seq):
                await ws.send_json(missed)
        while True:
            event = await q.get()
            await ws.send_json(event)
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    finally:
        manager.unsubscribe(q)
