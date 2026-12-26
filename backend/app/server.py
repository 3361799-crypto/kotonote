from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import signal
import socket
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import LLMTargetSettings, SettingsStore, detect_google_drive_archive_dir, estimate_cost_info
from .deeptutor_bridge import (
    launch_deeptutor_app,
    probe_deeptutor,
    register_kotonote_mcp_in_deeptutor,
    sync_session_to_deeptutor,
)
from .recorder_supervisor import read_json, write_json_atomic
from .runtime import BackendRuntime, exit_when_orphaned
from .session_manager import CLOSE_ACCESS_ENDED, SessionManager
from .storage import SessionIndexDB

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for noisy in ("httpx", "httpcore", "uvicorn.access"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

AUTH_TOKEN = os.environ.get("KOTONOTE_TOKEN", "").strip()
SERVER_PORT = int(os.environ.get("KOTONOTE_PORT", "18765"))
# Set by the app. The backend then follows the app's lifetime instead of outliving it
PARENT_PID = int(os.environ.get("KOTONOTE_PARENT_PID", "0") or 0)
ROOT_DIR = Path(__file__).resolve().parents[2]
FRONTEND_DIR = Path(os.environ.get("KOTONOTE_FRONTEND_DIR", str(ROOT_DIR / "frontend")))
RECORDER_BIN = Path(os.environ.get("KOTONOTE_RECORDER_BIN", str(ROOT_DIR / "build" / "kotonote-recorder")))
OCR_BIN = Path(os.environ.get("KOTONOTE_OCR_BIN", str(ROOT_DIR / "build" / "kotonote-ocr")))
QR_BIN = Path(os.environ.get("KOTONOTE_QR_BIN", str(ROOT_DIR / "build" / "kotonote-qr")))
FURIGANA_BIN = Path(os.environ.get("KOTONOTE_FURIGANA_BIN", str(ROOT_DIR / "build" / "kotonote-furigana")))

# LAN access for iPad companion is OFF by default and toggled explicitly from Mac UI
lan_access_enabled: bool = False
# The iPad never gets the Mac's token. Its own is replaced whenever access is switched off
ipad_token: str = secrets.token_urlsafe(24)

settings_store = SettingsStore()
runtime = BackendRuntime(settings_store.support_dir / "runtime")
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


def client_role(host: Optional[str], supplied: Optional[str]) -> Optional[str]:
    """'mac' or 'ipad', or None if the token is wrong. A Mac token is only valid on the Mac itself."""
    token = (supplied or "").strip()
    if _is_loopback(host) and (not AUTH_TOKEN or hmac.compare_digest(token.encode(), AUTH_TOKEN.encode())):
        return "mac"
    if lan_access_enabled and hmac.compare_digest(token.encode(), ipad_token.encode()):
        return "ipad"
    return None


def verify_token(
    request: Request,
    x_kotonote_token: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> str:
    client_host = request.client.host if request.client else None
    if not _is_loopback(client_host) and not lan_access_enabled:
        raise HTTPException(status_code=403, detail="iPad 局域网协作未开启")
    role = client_role(client_host, x_kotonote_token or token)
    if role is None:
        raise HTTPException(status_code=401, detail="Unauthorized local client")
    return role


def verify_mac_only(role: str = Depends(verify_token)) -> None:
    if role != "mac":
        raise HTTPException(status_code=403, detail="此操作仅限 Mac 主机执行")


def _lan_state_path() -> Path:
    return runtime.dir / "ipad.json"


def _launch_id() -> str:
    return hashlib.sha256(AUTH_TOKEN.encode()).hexdigest()


def _save_lan_state() -> None:
    write_json_atomic(
        _lan_state_path(), {"launch": _launch_id(), "enabled": lan_access_enabled, "token": ipad_token}
    )
    _lan_state_path().chmod(0o600)


def _restore_lan_state() -> None:
    """After a backend crash the iPad stays connected; a new launch of the app starts with access off."""
    global lan_access_enabled, ipad_token
    state = read_json(_lan_state_path())
    if AUTH_TOKEN and state and state.get("launch") == _launch_id() and state.get("enabled") and state.get("token"):
        lan_access_enabled, ipad_token = True, str(state["token"])


@asynccontextmanager
async def lifespan(_app: FastAPI):
    runtime.acquire()
    _restore_lan_state()
    manager.start_background_tasks()
    watcher = (
        asyncio.create_task(
            exit_when_orphaned(PARENT_PID, lambda: manager.is_recording, lambda: manager.shutdown(end_class=True))
        )
        if PARENT_PID
        else None
    )
    try:
        yield
    finally:
        if watcher:
            watcher.cancel()
        # Only a deliberate quit (/api/shutdown) ends the class; any other exit leaves the recorder running
        await manager.shutdown(end_class=False)
        runtime.release()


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
    capture_source: Optional[str] = None
    capture_app_bundle: Optional[str] = None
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


class DeepTutorRegisterMcpReq(BaseModel):
    base_url: Optional[str] = None
    server_name: Optional[str] = None


class DeepTutorSyncReq(BaseModel):
    base_url: Optional[str] = None
    kb_name: Optional[str] = None
    notebook_name: Optional[str] = None
    sync_knowledge_base: Optional[bool] = None
    sync_notebook: Optional[bool] = None
    sync_practice_quiz: Optional[bool] = None
    sync_task_board: Optional[bool] = None
    quiz_count: Optional[int] = None
    quiz_target: Optional[str] = None
    regenerate_quiz: bool = False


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
    action: str  # accept | dismiss | revert


class SplitSegmentReq(BaseModel):
    split_index: int


class ReproofreadReq(BaseModel):
    hint: str = ""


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
    return {
        "ok": True,
        "pid": os.getpid(),
        "recording": manager.is_recording,
        "recorder_problem": manager.recorder.problem,
        "asr_state": manager.local_asr.state,
    }


@app.get("/", response_class=HTMLResponse)
async def index_page(request: Request, token: Optional[str] = Query(default=None)):
    client_host = request.client.host if request.client else None
    role = client_role(client_host, token)
    if not _is_loopback(client_host) and role is None:
        if not lan_access_enabled:
            return HTMLResponse("<h3>iPad 协作未开启</h3><p>请在 Mac 端 KotoNote 顶栏点击「📱 iPad」开启局域网协作。</p>", status_code=403)
        return HTMLResponse("<h3>无效访问令牌</h3><p>请重新扫描 Mac 端 KotoNote 显示的二维码。</p>", status_code=401)
    html_path = FRONTEND_DIR / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h3>Frontend missing</h3>", status_code=500)
    html = html_path.read_text(encoding="utf-8")
    if role and token:
        values = f"window.__KOTONOTE_TOKEN__ = {json.dumps(token)}; window.__KOTONOTE_ROLE__ = {json.dumps(role)};"
        html = html.replace("</head>", f"<script>{values}</script></head>", 1)
    return HTMLResponse(html)


@app.get("/api/lan/info", dependencies=[Depends(verify_mac_only)])
async def get_lan_info(request: Request) -> dict[str, Any]:
    port = request.url.port or SERVER_PORT
    ips = _list_lan_ips()
    urls = [f"http://{ip}:{port}/?token={ipad_token}&mode=ipad" for ip in ips] if lan_access_enabled else []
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
    global lan_access_enabled, ipad_token
    lan_access_enabled = bool(req.enabled)
    if not lan_access_enabled:
        ipad_token = secrets.token_urlsafe(24)
        manager.close_clients(CLOSE_ACCESS_ENDED, role="ipad")
    _save_lan_state()
    return await get_lan_info(request)


@app.get("/api/bootstrap")
async def bootstrap(role: str = Depends(verify_token)) -> dict[str, Any]:
    sessions = index_db.list_sessions(limit=20)
    latest_id = sessions[0]["id"] if sessions else None
    settings = settings_store.current.to_dict()
    if role != "mac":
        for private in ("agy_path", "codex_path", "google_drive_dir", "deeptutor"):
            settings.pop(private, None)
    return {
        "settings": settings,
        "active_session_id": manager.active_session_id,
        "latest_session_id": latest_id,
        "recording": manager.is_recording,
    }


@app.get("/api/audio/apps", dependencies=[Depends(verify_mac_only)])
async def get_audio_apps() -> dict[str, Any]:
    return {"apps": manager.list_audio_apps()}


@app.get("/api/usage/quota", dependencies=[Depends(verify_mac_only)])
async def get_usage_quota(
    session_id: Optional[str] = Query(default=None),
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    return await manager.get_usage_and_quota(session_id=session_id, force_refresh=refresh)


@app.get("/api/settings", dependencies=[Depends(verify_mac_only)])
async def get_settings() -> dict[str, Any]:
    cur = settings_store.current
    gd = detect_google_drive_archive_dir(cur.google_drive_dir)
    return {
        "settings": cur.to_dict(),
        "keychain": settings_store.keychain.status_map(),
        "devices": manager.list_audio_devices(),
        "audio_apps": manager.list_audio_apps(),
        "cost": estimate_cost_info(cur),
        "google_drive_detected": str(gd) if gd else "",
    }


@app.put("/api/settings", dependencies=[Depends(verify_mac_only)])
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

    prev_pr_model = settings_store.current.asr.proofread_model
    prev_pr_effort = settings_store.current.asr.proofread_effort
    cur = settings_store.update(patch)
    if cur.asr.local_model != prev_model:
        # Loading the new model finishes the open window with the old one, so no text is lost
        manager.clear_model_override()
        asyncio.create_task(manager.warmup_asr())
    if cur.asr.enable_realtime_proofread and (
        cur.asr.proofread_model != prev_pr_model or cur.asr.proofread_effort != prev_pr_effort
    ):
        asyncio.create_task(manager.llm.warmup_proofread(cur))

    return {
        "settings": cur.to_dict(),
        "cost": estimate_cost_info(cur),
    }


@app.post("/api/settings/keychain", dependencies=[Depends(verify_mac_only)])
async def save_keychain(req: KeychainReq) -> dict[str, Any]:
    saved = settings_store.keychain.set(req.provider, req.secret)
    return {"ok": True, "saved": saved, "provider": req.provider}


@app.post("/api/settings/test-llm", dependencies=[Depends(verify_mac_only)])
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


@app.post("/api/asr/warmup", dependencies=[Depends(verify_mac_only)])
async def warmup_asr() -> dict[str, Any]:
    return await manager.warmup_asr()


@app.get("/api/session/next-suggestion", dependencies=[Depends(verify_mac_only)])
async def next_lesson_suggestion() -> dict[str, Any]:
    cur = settings_store.current
    gd = detect_google_drive_archive_dir(cur.google_drive_dir)
    return {
        **manager.suggest_next_lesson(),
        "google_drive_dir": str(gd) if gd else "",
        "capture_source": cur.asr.capture_source,
        "capture_app_bundle": cur.asr.capture_app_bundle,
        "audio_apps": manager.list_audio_apps(),
    }


@app.post("/api/session/start", dependencies=[Depends(verify_mac_only)])
async def start_session(req: StartSessionReq) -> dict[str, Any]:
    try:
        meta = await manager.start_recording(
            title=req.title,
            lesson_num=req.lesson_num,
            topic=req.topic,
            capture_source=req.capture_source,
            capture_app_bundle=req.capture_app_bundle,
            simulate_wav=req.simulate_wav,
            simulate_speed=req.simulate_speed,
        )
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"session": meta}


@app.post("/api/session/stop", dependencies=[Depends(verify_mac_only)])
async def stop_session(req: StopSessionReq) -> dict[str, Any]:
    return await manager.stop_recording(generate_summary=req.generate_summary)


@app.post("/api/session/demo", dependencies=[Depends(verify_mac_only)])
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
        "events": storage.list_events(),
        "draft": storage.get_draft(),
        "lookups": storage.list_lookups(),
        "summaries": storage.list_summaries(),
        "gaps": storage.list_gaps(),
        "handout": storage.get_handout(),
        "proofread": manager.current_proofread_payload(session_id),
        "ai_usage": storage.get_ai_usage_summary(),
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


@app.post("/api/sessions/{session_id}/segments/{segment_id}/merge-prev", dependencies=[Depends(verify_token)])
async def merge_segment_prev(session_id: str, segment_id: int) -> dict[str, Any]:
    try:
        return await manager.merge_segment_with_prev(session_id, segment_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sessions/{session_id}/segments/{segment_id}/split", dependencies=[Depends(verify_token)])
async def split_segment_endpoint(session_id: str, segment_id: int, req: SplitSegmentReq) -> dict[str, Any]:
    try:
        return await manager.split_segment_manual(session_id, segment_id, req.split_index)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sessions/{session_id}/segments/{segment_id}/reproofread", dependencies=[Depends(verify_token)])
async def reproofread_segment_endpoint(
    session_id: str, segment_id: int, req: Optional[ReproofreadReq] = None
) -> dict[str, Any]:
    try:
        return await manager.reproofread_segment(
            session_id, segment_id, hint=(req.hint if req else "")
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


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


@app.api_route("/api/sessions/{session_id}/audio/stream", methods=["GET", "HEAD"], dependencies=[Depends(verify_mac_only)])
async def audio_stream(
    session_id: str,
    request: Request,
    range_header: Optional[str] = Header(default=None, alias="range"),
) -> Response:
    """Full-session virtual WAV stream with HTTP 206 Range seeking over rolling 10-minute WAV parts."""
    try:
        _, _, audio = manager.open_storage(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    total_bytes, total_samples, _ = audio.stream_wav_metadata()
    if total_samples <= 0:
        raise HTTPException(status_code=404, detail="本节课暂无本地录音文件")

    base_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }

    if request.method == "HEAD":
        return Response(
            content=b"",
            media_type="audio/wav",
            headers={**base_headers, "Content-Length": str(total_bytes)},
        )

    if range_header and range_header.strip().lower().startswith("bytes="):
        spec = range_header.strip()[6:].split(",")[0].strip()
        start_s, _, end_s = spec.partition("-")
        try:
            if not start_s:
                # Suffix range: bytes=-N
                suffix = int(end_s)
                if suffix <= 0:
                    raise ValueError()
                byte_start = max(0, total_bytes - suffix)
                byte_end = total_bytes - 1
            else:
                byte_start = int(start_s)
                if end_s:
                    byte_end = min(total_bytes - 1, int(end_s))
                else:
                    # Open-ended range: cap chunk to 4 MB (~2 min of 16kHz PCM) for instant scrubbing
                    byte_end = min(total_bytes - 1, byte_start + 4 * 1024 * 1024 - 1)
        except ValueError:
            raise HTTPException(status_code=416, detail="Invalid Range header")

        if byte_start < 0 or byte_start >= total_bytes or byte_end < byte_start:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{total_bytes}"},
            )

        content_len = byte_end - byte_start + 1
        headers = {
            **base_headers,
            "Content-Range": f"bytes {byte_start}-{byte_end}/{total_bytes}",
            "Content-Length": str(content_len),
        }

        if content_len <= 1024 * 1024:
            data = audio.read_virtual_wav_bytes(byte_start, byte_end)
            return Response(content=data, status_code=206, media_type="audio/wav", headers=headers)

        def _range_gen():
            pos = byte_start
            step = 256 * 1024
            while pos <= byte_end:
                end_i = min(byte_end, pos + step - 1)
                chunk = audio.read_virtual_wav_bytes(pos, end_i)
                if not chunk:
                    break
                yield chunk
                pos = end_i + 1

        return StreamingResponse(_range_gen(), status_code=206, media_type="audio/wav", headers=headers)

    def _full_gen():
        pos = 0
        step = 256 * 1024
        while pos < total_bytes:
            end_i = min(total_bytes - 1, pos + step - 1)
            chunk = audio.read_virtual_wav_bytes(pos, end_i)
            if not chunk:
                break
            yield chunk
            pos = end_i + 1

    return StreamingResponse(
        _full_gen(),
        media_type="audio/wav",
        headers={**base_headers, "Content-Length": str(total_bytes)},
    )


@app.get("/api/sessions/{session_id}/audio/clip", dependencies=[Depends(verify_mac_only)])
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


@app.patch("/api/sessions/{session_id}", dependencies=[Depends(verify_mac_only)])
async def rename_session(session_id: str, req: RenameSessionReq) -> dict[str, Any]:
    try:
        meta = manager.rename_session(
            session_id, lesson_num=req.lesson_num, topic=req.topic, title=req.title
        )
        return {"session": meta}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/api/sessions/{session_id}", dependencies=[Depends(verify_mac_only)])
async def delete_session(session_id: str) -> dict[str, Any]:
    try:
        return await manager.delete_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sessions/{session_id}/archive-gdrive", dependencies=[Depends(verify_mac_only)])
async def archive_session_gdrive(session_id: str, req: ArchiveGDriveReq) -> dict[str, Any]:
    try:
        return await manager.archive_session_to_gdrive(
            session_id, delete_local_audio=req.delete_local_audio
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sessions/{session_id}/clear-local-audio", dependencies=[Depends(verify_mac_only)])
async def clear_session_local_audio(session_id: str, req: ClearLocalAudioReq) -> dict[str, Any]:
    try:
        return manager.clear_session_local_audio(session_id, force=req.force)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sessions/{session_id}/open-finder", dependencies=[Depends(verify_mac_only)])
async def open_in_finder(session_id: str, target: str = Query(default="local")) -> dict[str, Any]:
    meta = index_db.get_session(session_id)
    if not meta:
        raise HTTPException(status_code=404, detail="课程不存在")
    path = meta["cloud_archive_path"] if (target == "cloud" and meta.get("cloud_archive_path")) else meta["dir_path"]
    subprocess.Popen(["/usr/bin/open", path])
    return {"ok": True, "path": path}


@app.get("/api/deeptutor/status", dependencies=[Depends(verify_mac_only)])
async def deeptutor_status(base_url: Optional[str] = Query(default=None)) -> dict[str, Any]:
    cfg = settings_store.current.deeptutor
    url = (base_url or cfg.base_url or "http://127.0.0.1:18801").strip()
    info = await probe_deeptutor(url, mcp_server_name=cfg.mcp_server_name)
    info["settings"] = settings_store.current.to_dict().get("deeptutor", {})
    return info


@app.post("/api/deeptutor/launch", dependencies=[Depends(verify_mac_only)])
async def deeptutor_launch() -> dict[str, Any]:
    return launch_deeptutor_app()


@app.post("/api/deeptutor/register-mcp", dependencies=[Depends(verify_mac_only)])
async def deeptutor_register_mcp(req: DeepTutorRegisterMcpReq, request: Request) -> dict[str, Any]:
    cfg = settings_store.current.deeptutor
    url = (req.base_url or cfg.base_url or "http://127.0.0.1:18801").strip()
    sname = (req.server_name or cfg.mcp_server_name or "kotonote").strip()
    port = request.url.port or SERVER_PORT
    res = await register_kotonote_mcp_in_deeptutor(
        base_url=url,
        server_name=sname,
        kotonote_base_url=f"http://127.0.0.1:{port}",
        data_dir=index_db.data_dir,
        support_dir=settings_store.support_dir,
        backend_cwd=ROOT_DIR / "backend",
    )
    if res.get("ok"):
        cur = settings_store.current.to_dict()
        cur.setdefault("deeptutor", {})
        cur["deeptutor"]["base_url"] = url
        cur["deeptutor"]["mcp_server_name"] = res["server_name"]
        settings_store.update(cur)
    return res


@app.post("/api/sessions/{session_id}/sync-deeptutor", dependencies=[Depends(verify_mac_only)])
async def sync_session_deeptutor(
    session_id: str, req: DeepTutorSyncReq, request: Request
) -> dict[str, Any]:
    try:
        meta, storage, _ = manager.open_storage(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))

    # Persist user's latest DeepTutor preferences cleanly
    cur = settings_store.current.to_dict()
    dt = cur.setdefault("deeptutor", {})
    if req.base_url is not None and req.base_url.strip():
        dt["base_url"] = req.base_url.strip().rstrip("/")
    if req.kb_name is not None and req.kb_name.strip():
        dt["kb_name"] = req.kb_name.strip()
    if req.notebook_name is not None and req.notebook_name.strip():
        dt["notebook_name"] = req.notebook_name.strip()
    if req.sync_knowledge_base is not None:
        dt["sync_knowledge_base"] = bool(req.sync_knowledge_base)
    if req.sync_notebook is not None:
        dt["sync_notebook"] = bool(req.sync_notebook)
    if req.sync_practice_quiz is not None:
        dt["sync_practice_quiz"] = bool(req.sync_practice_quiz)
    if req.sync_task_board is not None:
        dt["sync_task_board"] = bool(req.sync_task_board)
    if req.quiz_count is not None:
        dt["quiz_count"] = req.quiz_count
    if req.quiz_target is not None:
        dt["quiz_target"] = req.quiz_target
    updated_settings = settings_store.update(cur)

    port = request.url.port or SERVER_PORT
    loop = asyncio.get_running_loop()

    def _broadcast_usage(usage_summary: dict[str, Any]) -> None:
        loop.create_task(
            manager.broadcast({"type": "ai_usage_updated", "session_id": session_id, "usage": usage_summary})
        )

    return await sync_session_to_deeptutor(
        meta=meta,
        storage=storage,
        settings=updated_settings,
        llm_engine=manager.llm,
        base_url=req.base_url,
        kb_name=req.kb_name,
        notebook_name=req.notebook_name,
        sync_kb=req.sync_knowledge_base,
        sync_notebook=req.sync_notebook,
        sync_practice=req.sync_practice_quiz,
        sync_tasks=req.sync_task_board,
        quiz_count=req.quiz_count,
        quiz_target=req.quiz_target,
        regenerate_quiz=req.regenerate_quiz,
        kotonote_base_url=f"http://127.0.0.1:{port}",
        mirror_root=index_db.data_dir / "deeptutor_mirror",
        on_usage_recorded=_broadcast_usage,
    )


@app.post("/api/shutdown", dependencies=[Depends(verify_mac_only)])
async def shutdown_endpoint() -> dict[str, Any]:
    """The user is quitting: end the class, then let this process go."""
    await manager.shutdown(end_class=True)
    if PARENT_PID:
        asyncio.get_running_loop().call_later(0.2, os.kill, os.getpid(), signal.SIGTERM)
    return {"ok": True}


@app.websocket("/ws")
async def websocket_endpoint(
    ws: WebSocket,
    token: Optional[str] = Query(default=None),
    last_seq: int = Query(default=0),
    epoch: str = Query(default=""),
):
    role = client_role(ws.client.host if ws.client else None, token)
    await ws.accept()  # a refusal before this reaches the page without its reason
    if role is None:
        await ws.close(code=4401 if lan_access_enabled else CLOSE_ACCESS_ENDED)
        return
    client = manager.subscribe(role)

    async def send_events() -> None:
        await ws.send_json({"type": "hello", "epoch": manager.epoch})
        await ws.send_json(manager.current_metrics_payload())
        await ws.send_json(manager.current_proofread_payload())
        sent = 0
        if last_seq > 0:
            missed = manager.replay_events_since(last_seq, epoch)
            if missed is None:
                await ws.send_json({"type": "resync"})
            else:
                for event in missed:
                    await ws.send_json(event)
                    sent = event["seq"]
        while True:
            event = await client.queue.get()
            if event["seq"] > sent:
                await ws.send_json(event)

    async def watch_disconnect() -> None:
        while (await ws.receive())["type"] != "websocket.disconnect":
            pass

    tasks = [asyncio.create_task(c) for c in (send_events(), watch_disconnect(), client.closed.wait())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        manager.unsubscribe(client)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if client.closed.is_set():
        try:
            await asyncio.wait_for(ws.close(code=client.close_code), timeout=1.0)
        except (RuntimeError, WebSocketDisconnect, asyncio.TimeoutError):
            pass
