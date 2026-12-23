#!/usr/bin/env python3
"""Tests for iPad LAN companion mode, security gate, board snapshots, OCR/GDrive archiving, and QR helper."""
from __future__ import annotations

import base64
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

TMP = Path(tempfile.mkdtemp(prefix="kotonote_ipad_test_"))
os.environ["KOTONOTE_DATA_DIR"] = str(TMP / "data")
os.environ["KOTONOTE_SUPPORT_DIR"] = str(TMP / "support")
os.environ["KOTONOTE_TOKEN"] = "secret-ipad-token"
os.environ["KOTONOTE_QR_BIN"] = str(ROOT / "build" / "KotoNote.app" / "Contents" / "Helpers" / "kotonote-qr")


def test_qr_binary() -> None:
    qr_bin = ROOT / "build" / "KotoNote.app" / "Contents" / "Helpers" / "kotonote-qr"
    assert qr_bin.exists(), f"Missing {qr_bin}"
    url = "http://192.168.1.10:18765/?token=test123&mode=ipad"
    proc = subprocess.run([str(qr_bin), url], capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, f"kotonote-qr failed: {proc.stderr}"
    b64 = proc.stdout.strip()
    assert len(b64) > 100, f"QR base64 too short: {len(b64)}"
    raw = base64.b64decode(b64)
    assert raw[:8] == b"\x89PNG\r\n\x1a\n", "QR output is not a valid PNG"
    print(f"[PASS] kotonote-qr generated valid PNG ({len(raw)} bytes)")


def test_frontend_dom_and_css() -> None:
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")

    ids_in_html = set(re.findall(r'\bid="([^"]+)"', html))
    ids_in_js = set(re.findall(r'getElementById\("([^"]+)"\)', js))
    missing = sorted(ids_in_js - ids_in_html)
    assert not missing, f"DOM IDs referenced in app.js missing from index.html: {missing}"

    assert css.count("{") == css.count("}"), "Unbalanced braces in styles.css"
    assert not re.search(r",\s*@media\b", css), "Invalid comma before @media in styles.css"
    print(f"[PASS] Frontend DOM IDs ({len(ids_in_js)} checked) and CSS syntax clean")


def test_lan_and_snapshot_api() -> None:
    from fastapi.testclient import TestClient
    import app.server as srv

    gdrive_dir = TMP / "gdrive"
    gdrive_dir.mkdir(exist_ok=True)

    srv.lan_access_enabled = False
    srv.settings_store.current.google_drive_dir = str(gdrive_dir)
    srv.manager.ocr_bin = Path("/nonexistent-ocr-for-sandbox-unit-test")
    srv.manager.start_background_tasks = lambda: None  # type: ignore

    with TestClient(srv.app) as client:
        headers = {"X-KotoNote-Token": "secret-ipad-token"}
        ext_client = TestClient(srv.app, client=("192.168.1.50", 54321))

        # 1. LAN info defaults to OFF
        r = client.get("/api/lan/info", headers=headers)
        assert r.status_code == 200, r.text
        assert r.json()["enabled"] is False

        # 2. External iPad blocked when LAN is OFF
        r_blocked = ext_client.get("/api/bootstrap?token=secret-ipad-token")
        assert r_blocked.status_code == 403, f"Expected 403 when LAN off, got {r_blocked.status_code}"

        # 3. Toggle LAN ON from Mac (loopback)
        r_on = client.post("/api/lan/toggle", headers=headers, json={"enabled": True})
        assert r_on.status_code == 200, r_on.text
        assert r_on.json()["enabled"] is True

        # The QR code carries the iPad's own token, never the Mac's
        pad = srv.ipad_token
        assert pad != "secret-ipad-token"
        assert all(f"token={pad}&" in u for u in r_on.json()["urls"])
        assert ext_client.get("/api/bootstrap?token=secret-ipad-token").status_code == 401

        # 4. External iPad with wrong token -> 401
        r_bad = ext_client.get("/api/bootstrap?token=wrong")
        assert r_bad.status_code == 401, f"Expected 401 on wrong token, got {r_bad.status_code}"

        # 5. External iPad with valid token -> 200 (both HTML page and API)
        r_page = ext_client.get(f"/?token={pad}&mode=ipad")
        assert r_page.status_code == 200 and "__KOTONOTE_TOKEN__" in r_page.text
        r_ok = ext_client.get(f"/api/bootstrap?token={pad}")
        assert r_ok.status_code == 200, f"Expected 200 for iPad, got {r_ok.status_code}: {r_ok.text}"

        # 6. External iPad cannot toggle LAN (Mac-only endpoint) -> 403
        r_mac_only = ext_client.post(
            f"/api/lan/toggle?token={pad}", json={"enabled": False}
        )
        assert r_mac_only.status_code == 403, f"Expected 403 for Mac-only endpoint, got {r_mac_only.status_code}"

        # 7. Create demo session & snap board photo from iPad
        demo_res = client.post("/api/session/demo", headers=headers)
        assert demo_res.status_code == 200, demo_res.text
        sid = demo_res.json()["session"]["id"]

        tiny_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        snap_b64 = "data:image/png;base64," + base64.b64encode(tiny_png).decode("ascii")
        r_snap = ext_client.post(
            f"/api/sessions/{sid}/snapshots?token={pad}",
            json={"image_base64": snap_b64, "filename": "board.png", "note": "第23课板书：授受动词"},
        )
        assert r_snap.status_code == 200, f"Snapshot upload failed: {r_snap.text}"
        snap_data = r_snap.json()
        seg = snap_data["segment"]
        assert seg["image_relpath"].startswith("snapshots/"), seg
        fname = seg["image_relpath"].split("/")[-1]

        # 8. Fetch snapshot image via <img>-style query token URL from iPad
        r_img = ext_client.get(f"/api/sessions/{sid}/snapshots/{fname}?token={pad}")
        assert r_img.status_code == 200, r_img.text
        assert r_img.content == tiny_png

        # 9. Verify transcript.md contains markdown image link
        meta = srv.index_db.get_session(sid)
        assert meta is not None
        tmd = (Path(meta["dir_path"]) / "transcript.md").read_text(encoding="utf-8")
        assert f"({seg['image_relpath']})" in tmd and "![板书" in tmd, f"Image link missing in transcript.md:\n{tmd}"

        # 10. Verify archive to Google Drive includes 板书截图/<fname> and rewrites transcript links
        r_arch = client.post(
            f"/api/sessions/{sid}/archive-gdrive",
            headers=headers,
            json={"delete_local_audio": False},
        )
        assert r_arch.status_code == 200, r_arch.text
        arch = r_arch.json()
        assert f"板书截图/{fname}" in arch["uploaded_files"], arch["uploaded_files"]
        archived_img = Path(arch["archive_dir"]) / "板书截图" / fname
        assert archived_img.exists() and archived_img.read_bytes() == tiny_png
        archived_md = next(Path(arch["archive_dir"]).glob("*_逐字稿.md")).read_text(encoding="utf-8")
        assert f"(板书截图/{fname})" in archived_md, f"Archived markdown link not rewritten:\n{archived_md}"

        # 11. Toggle LAN back OFF and verify iPad immediately blocked again
        r_off = client.post("/api/lan/toggle", headers=headers, json={"enabled": False})
        assert r_off.status_code == 200 and r_off.json()["enabled"] is False
        assert ext_client.get(f"/api/bootstrap?token={pad}").status_code == 403

        # 12. Switching it on again needs a new scan: the old token stays dead
        client.post("/api/lan/toggle", headers=headers, json={"enabled": True})
        assert srv.ipad_token != pad
        assert ext_client.get(f"/api/bootstrap?token={pad}").status_code == 401
        client.post("/api/lan/toggle", headers=headers, json={"enabled": False})

    print("[PASS] LAN security gate, iPad auth, board snapshots & Google Drive snapshot archiving all verified")


def test_desktop_lan_qr_and_ocr() -> None:
    import asyncio
    import app.server as srv

    test_qr_binary()
    ips = srv._list_lan_ips()
    print(f"[PASS] Detected Mac LAN IPs: {ips}")
    assert len(ips) >= 1, "No LAN IP detected"
    qr_b64 = srv._generate_qr_base64(f"http://{ips[0]}:18765/?token=abc&mode=ipad")
    assert len(qr_b64) > 200, "Failed to generate QR base64 via server helper"

    # Real Vision OCR via add_board_snapshot on user's Japanese textbook slide
    slide = Path("/Users/yukio/.gemini/antigravity/brain/b6fe7efa-79b2-4a54-8ada-4e5178ddef2b/.user_uploaded/media_1797874589614_a635a232.jpg")
    if slide.exists():
        srv.manager.ocr_bin = ROOT / "build" / "KotoNote.app" / "Contents" / "Helpers" / "kotonote-ocr"
        meta = srv.index_db.create_session(title="OCR板书测试")
        res = asyncio.run(srv.manager.add_board_snapshot(meta["id"], slide.read_bytes(), suffix=".jpg"))
        assert len(res["terms"]) >= 5, f"Expected >=5 OCR terms, got {res['terms']}"
        print(f"[PASS] Board snapshot Vision OCR extracted {len(res['terms'])} Japanese terms: {res['terms'][:8]}")


if __name__ == "__main__":
    if "--with-desktop" in sys.argv:
        test_desktop_lan_qr_and_ocr()
    elif "--with-qr" in sys.argv:
        test_qr_binary()
    test_frontend_dom_and_css()
    test_lan_and_snapshot_api()
    print("ALL IPAD COLLAB TESTS PASSED")
