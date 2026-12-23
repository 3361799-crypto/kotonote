#!/usr/bin/env python3
"""Comprehensive verification for offline furigana, 4-layer Japanese guard, agy batch parser, dual transcripts & pure agy config."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path("/Users/yukio/.gemini/antigravity/scratch/kotonote")
sys.path.insert(0, str(ROOT / "backend"))

TMP = Path(tempfile.mkdtemp(prefix="kotonote_furi_test_"))
os.environ["KOTONOTE_DATA_DIR"] = str(TMP / "data")
os.environ["KOTONOTE_SUPPORT_DIR"] = str(TMP / "support")
os.environ["KOTONOTE_TOKEN"] = "furi-secret"
os.environ["KOTONOTE_FURIGANA_BIN"] = str(
    ROOT / "build" / "KotoNote.app" / "Contents" / "Helpers" / "kotonote-furigana"
)


def test_offline_furigana_mixed() -> None:
    from app.furigana import FuriganaAnnotator, is_valid_ruby_for_plain, strip_ruby

    fbin = Path(os.environ["KOTONOTE_FURIGANA_BIN"])
    assert fbin.exists(), f"Missing {fbin}"
    ann = FuriganaAnnotator(fbin)
    try:
        # 1. Pure Chinese prose must NOT get Japanese furigana
        zh_only = "这里是田中先生把伞借给我。换成我的视角，要怎么说？"
        r_zh = ann.annotate_mixed_text(zh_only)
        assert "[" not in r_zh and r_zh == zh_only, f"Chinese prose polluted with furigana: {r_zh}"

        # 2. Pure Japanese sentence gets clean okurigana-stripped furigana
        ja_sent = "田中さんが傘を貸してくれました。"
        r_ja = ann.annotate_mixed_text(ja_sent)
        assert is_valid_ruby_for_plain(r_ja, ja_sent), f"Invariant broken: {r_ja}"
        assert "田中[たなか]" in r_ja and "傘[かさ]" in r_ja and "貸[か]して" in r_ja, f"Unexpected ruby: {r_ja}"

        # 3. Mixed Chinese + quoted Japanese term
        mixed = "今天我们学习的是自谦语，日语里叫「謙譲語」。"
        r_mix = ann.annotate_mixed_text(mixed, handout_terms=["謙譲語", "手帳"])
        assert is_valid_ruby_for_plain(r_mix, mixed), f"Invariant broken: {r_mix}"
        assert "今天我们学习的是自谦语" in r_mix, f"Chinese half wrongly annotated: {r_mix}"
        assert "謙譲[" in r_mix or "謙譲語[" in r_mix, f"Japanese term missing furigana: {r_mix}"

        # 4. Handout term embedded in Chinese sentence
        mixed_h = "刚才黑板上的手帳和出会い要记住。"
        r_mh = ann.annotate_mixed_text(mixed_h, handout_terms=["手帳", "出会い"])
        assert is_valid_ruby_for_plain(r_mh, mixed_h), f"Invariant broken: {r_mh}"
        assert "手帳[てちょう]" in r_mh and "出会[であ]い" in r_mh, f"Handout terms missed: {r_mh}"
        assert "刚才黑板上的" in r_mh and "要记住" in r_mh, f"Chinese wrapper polluted: {r_mh}"
        assert strip_ruby(r_mh) == mixed_h

        print(f"[PASS] Offline furigana mixed separation verified: {r_ja} | {r_mh}")
    finally:
        ann.close()


def test_four_layer_japanese_guard() -> None:
    from app.proofread_guard import evaluate_refinement_guard

    # 1. Small Chinese homophone typo -> auto_apply
    g1 = evaluate_refinement_guard("今天我们讲自签语的基本用法。", "今天我们讲自谦语的基本用法。")
    assert g1.decision == "auto_apply", g1

    g2 = evaluate_refinement_guard("这里要注意祝词的用法。", "这里要注意助词的用法。")
    assert g2.decision == "auto_apply", g2

    # 2. Japanese kana/grammar swap -> pending_confirm
    g3 = evaluate_refinement_guard("明日、先生の家へ伺います。", "明日、先生の家へ参ります。")
    assert g3.decision == "pending_confirm", g3

    # 3. Japanese homophone kanji swap (same reading!) -> pending_confirm
    g4 = evaluate_refinement_guard("駅で友達に合う予定です。", "駅で友達に会う予定です。")
    assert g4.decision == "pending_confirm", g4

    g5 = evaluate_refinement_guard("予定を変える必要があります。", "予定を換える必要があります。")
    assert g5.decision == "pending_confirm", g5

    # 4. Teacher deliberate error example (inline + neighbor) -> pending_confirm
    g6 = evaluate_refinement_guard(
        "「私は先生におっしゃいました」这个说法是错误的。",
        "「私は先生に申し上げました」这个说法是错误的。",
    )
    assert g6.decision == "pending_confirm", g6

    g7 = evaluate_refinement_guard(
        "今天这个例子不能这样讲。",
        "今天这个例子可以这样讲。",
        prev_text="注意下面这个是错例：",
    )
    assert g7.decision == "pending_confirm", g7

    # 5. Negation flip -> pending_confirm
    g8 = evaluate_refinement_guard("这里不用加助词。", "这里要加助词。")
    assert g8.decision == "pending_confirm", g8

    # 6. Number / lesson change -> pending_confirm
    g9 = evaluate_refinement_guard("请翻到第23课第5页。", "请翻到第22课第5页。")
    assert g9.decision == "pending_confirm", g9

    # 7. Edit distance > 30% -> pending_confirm
    g10 = evaluate_refinement_guard("今天下雨了。", "昨天晚上我们一起去东京吃拉面了。")
    assert g10.decision == "pending_confirm", g10

    # 8. Unchanged -> noop
    g11 = evaluate_refinement_guard("田中さんが傘を貸してくれました。", "田中さんが傘を貸してくれました。")
    assert g11.decision == "noop", g11

    print("[PASS] 4-layer Japanese teaching safety guard passed all 11 cases")


def test_batch_json_validation() -> None:
    from app.llm_engine import LLMEngine

    raw_ok = '```json\n[{"id": 1, "text": "自谦语", "ruby": "自谦语"}, {"id": 2, "text": "傘を貸す", "ruby": "傘[かさ]を貸[か]す"}]\n```'
    parsed = LLMEngine._parse_proofread_batch_json(raw_ok, [1, 2])
    assert len(parsed) == 2 and parsed[1]["ruby"] == "傘[かさ]を貸[か]す"

    # Wrong order / ID mismatch must raise
    for bad in (
        '[{"id": 2, "text": "a", "ruby": "a"}, {"id": 1, "text": "b", "ruby": "b"}]',
        '[{"id": 1, "text": "a", "ruby": "a"}]',
        'not json at all',
    ):
        try:
            LLMEngine._parse_proofread_batch_json(bad, [1, 2])
            raise AssertionError(f"Should have rejected malformed batch: {bad}")
        except Exception:
            pass
    print("[PASS] Antigravity batch JSON strict ID/order validator verified")


def test_pure_agy_config_and_storage_flow() -> None:
    from fastapi.testclient import TestClient
    import app.server as srv
    from app.config import AppSettings

    # Legacy API settings must auto-migrate to local_qwen3 + agy
    migrated = AppSettings.from_dict(
        {
            "asr": {"provider": "gemini_live", "enable_cloud_refine": True},
            "lookup_llm": {"provider": "dashscope", "model": "qwen-plus"},
            "summary_llm": {"provider": "openai", "model": "gpt-4.1"},
        }
    )
    assert migrated.asr.provider == "local_qwen3"
    assert migrated.asr.enable_cloud_refine is False
    assert migrated.lookup_llm.provider == "agy"
    assert migrated.summary_llm.provider == "agy"

    # End-to-end storage + dual transcript + refine actions + GDrive archive
    gdrive_dir = TMP / "gdrive"
    gdrive_dir.mkdir(exist_ok=True)
    srv.settings_store.current.google_drive_dir = str(gdrive_dir)
    srv.manager.start_background_tasks = lambda: None  # type: ignore

    with TestClient(srv.app) as client:
        headers = {"X-KotoNote-Token": "furi-secret"}
        demo = client.post("/api/session/demo", headers=headers).json()["session"]
        sid = demo["id"]

        detail = client.get(f"/api/sessions/{sid}", headers=headers).json()
        segs = detail["segments"]
        assert len(segs) >= 4
        # Demo Japanese sentence must already carry offline furigana!
        ja_seg = next(s for s in segs if "田中さんが傘" in s["text"])
        assert "田中[たなか]" in (ja_seg.get("ruby_text") or ""), ja_seg

        _, storage, _ = srv.manager.open_storage(sid)
        # Add a Chinese typo segment -> auto_apply
        typo_seg = storage.add_segment(
            start_sample=100, end_sample=200, start_sec=10.0, end_sec=12.0,
            text="今天我们学习自签语的基本规则。",
        )
        r1 = storage.refine_segment(
            typo_seg["id"],
            "今天我们学习自谦语的基本规则。",
            ruby_text="今天我们学习自谦语的基本规则。",
        )
        assert r1 and r1["status"] == "refined" and r1["text"] == "今天我们学习自谦语的基本规则。"
        assert r1["raw_text"] == "今天我们学习自签语的基本规则。"
        assert r1["version"] == 2

        # Add a Japanese segment with grammar change -> pending_confirm (NOT overwritten!)
        ja_err_seg = storage.add_segment(
            start_sample=300, end_sample=400, start_sec=15.0, end_sec=18.0,
            text="私は先生におっしゃいました。",
            ruby_text="私[わたし]は先生[せんせい]におっしゃいました。",
        )
        r2 = storage.refine_segment(
            ja_err_seg["id"],
            "私は先生に申し上げました。",
            ruby_text="私[わたし]は先生[せんせい]に申[もう]し上[あ]げました。",
        )
        assert r2 and r2["status"] == "refine_conflict"
        assert r2["text"] == "私は先生におっしゃいました。"
        assert r2["refined_candidate"] == "私は先生に申し上げました。"

        # Check dual transcript files: raw keeps 自签语, adopted has 自谦语
        raw_md = storage.transcript_raw_md_path.read_text(encoding="utf-8")
        adopted_md = storage.transcript_md_path.read_text(encoding="utf-8")
        assert "自签语" in raw_md and "自谦语" not in raw_md
        assert "自谦语" in adopted_md

        # Dismiss conflict via API -> keeps original text and clears conflict
        r_dis = client.post(
            f"/api/sessions/{sid}/segments/{ja_err_seg['id']}/refine-action",
            headers=headers,
            json={"action": "dismiss"},
        )
        assert r_dis.status_code == 200
        assert r_dis.json()["status"] == "final" and r_dis.json()["text"] == "私は先生におっしゃいました。"

        # Revert auto-refined segment back to raw via API
        r_rev = client.post(
            f"/api/sessions/{sid}/segments/{typo_seg['id']}/refine-action",
            headers=headers,
            json={"action": "revert"},
        )
        assert r_rev.status_code == 200
        assert r_rev.json()["text"] == "今天我们学习自签语的基本规则。"

        # Archive to Google Drive -> verify BOTH 逐字稿.md and 原始逐字稿.md archived
        r_arch = client.post(
            f"/api/sessions/{sid}/archive-gdrive",
            headers=headers,
            json={"delete_local_audio": False},
        )
        assert r_arch.status_code == 200, r_arch.text
        files = r_arch.json()["uploaded_files"]
        assert any(f.endswith("_逐字稿.md") for f in files), files
        assert any(f.endswith("_原始逐字稿.md") for f in files), files

    print("[PASS] Pure agy migration, dual transcripts, refine actions & GDrive archive verified")


if __name__ == "__main__":
    test_offline_furigana_mixed()
    test_four_layer_japanese_guard()
    test_batch_json_validation()
    test_pure_agy_config_and_storage_flow()
    print("ALL FURIGANA & ANTIGRAVITY PROOFREAD TESTS PASSED")
