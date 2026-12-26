#!/usr/bin/env python3
"""Comprehensive verification for offline furigana, 4-layer Japanese guard, agy batch parser, dual transcripts & pure agy config."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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

        # 2. Pure Japanese sentence gets clean okurigana-stripped `{base|kana}` furigana
        ja_sent = "田中さんが傘を貸してくれました。"
        r_ja = ann.annotate_mixed_text(ja_sent)
        assert is_valid_ruby_for_plain(r_ja, ja_sent), f"Invariant broken: {r_ja}"
        assert "{田中|たなか}" in r_ja and "{傘|かさ}" in r_ja and "{貸|か}して" in r_ja, f"Unexpected ruby: {r_ja}"

        # 3. Mixed Chinese + quoted Japanese term
        mixed = "今天我们学习的是自谦语，日语里叫「謙譲語」。"
        r_mix = ann.annotate_mixed_text(mixed, handout_terms=["謙譲語", "手帳"])
        assert is_valid_ruby_for_plain(r_mix, mixed), f"Invariant broken: {r_mix}"
        assert "今天我们学习的是自谦语" in r_mix, f"Chinese half wrongly annotated: {r_mix}"
        assert "{謙譲|" in r_mix or "{謙譲語|" in r_mix, f"Japanese term missing furigana: {r_mix}"

        # 4. Handout term embedded in Chinese sentence
        mixed_h = "刚才黑板上的手帳和出会い要记住。"
        r_mh = ann.annotate_mixed_text(mixed_h, handout_terms=["手帳", "出会い"])
        assert is_valid_ruby_for_plain(r_mh, mixed_h), f"Invariant broken: {r_mh}"
        assert "{手帳|てちょう}" in r_mh and "{出会|であ}い" in r_mh, f"Handout terms missed: {r_mh}"
        assert "刚才黑板上的" in r_mh and "要记住" in r_mh, f"Chinese wrapper polluted: {r_mh}"
        assert strip_ruby(r_mh) == mixed_h

        # 5. Legacy `base[kana]` normalization must NEVER swallow preceding Chinese words
        from app.furigana import normalize_ruby_markup
        assert normalize_ruby_markup("第一种情况，追赶就叫追[お]いかける。") == "第一种情况，追赶就叫{追|お}いかける。"
        assert normalize_ruby_markup("我们会使用到手帳[てちょう]这两个汉字") == "我们会使用到{手帳|てちょう}这两个汉字"
        assert normalize_ruby_markup("那出[で]会[あ]い是名词") == "那{出|で}{会|あ}い是名词"
        assert normalize_ruby_markup("它是由动词出[で]る和会[あ]う复合") == "它是由动词{出|で}る和{会|あ}う复合"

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

    # 9. Pure ASR Romaji -> Japanese kana/kanji auto-applies cleanly
    g12 = evaluate_refinement_guard("ano simi masen。", "あの、すみません。")
    assert g12.decision == "auto_apply" and g12.text == "あの、すみません。", g12

    # 10. Mixed Chinese + embedded Romaji -> auto-applies while preserving surrounding Chinese
    g13 = evaluate_refinement_guard(
        "他动词叫otos，otos的话呢，它是强调的是人为的把什么弄掉。",
        "他动词叫落とす，落とす的话呢，它是强调的是人为的把什么弄掉。",
    )
    assert g13.decision == "auto_apply" and "落とす" in g13.text, g13

    # 11. Romaji inside a deliberate teacher error example -> STILL blocked to pending_confirm!
    g14 = evaluate_refinement_guard(
        "这句话是不对的，不能说 watashi wa sensei ni osshaimashita。",
        "这句话是不对的，不能说私は先生におっしゃいました。",
    )
    assert g14.decision == "pending_confirm", g14

    print("[PASS] 4-layer Japanese teaching safety guard passed all 14 cases")


def test_prompt_leak_filter() -> None:
    from app.asr_engine import DEFAULT_ZH_JA_SCRIPT_HINT, is_prompt_leak

    ctx = f"{DEFAULT_ZH_JA_SCRIPT_HINT}关键词：会話,出会い,てくれる,てもらう,貸す,借りる,あげる,くれる,もらう,敬語,丁寧語,謙譲語,尊敬語"
    # Base script hint echo must be filtered cleanly
    assert is_prompt_leak(DEFAULT_ZH_JA_SCRIPT_HINT, ctx)
    assert is_prompt_leak("日语词汇请用平假名、片假名和日语汉字转写，不要用罗马音。", ctx)
    # Exact leak observed at 01:10 with trailing '。'
    assert is_prompt_leak("てくれる,てもらう,貸す,借りる,あげる,くれる,もらう,敬語,丁寧語,謙譲語,尊敬語。", ctx)
    # Reordered / Chinese-comma hotword dump
    assert is_prompt_leak("敬語，丁寧語，謙譲語，尊敬語。", ctx)
    # Real classroom sentences mentioning hotwords must NOT be falsely filtered!
    assert not is_prompt_leak("今天比较一下「てくれる」和「てもらう」。", ctx)
    assert not is_prompt_leak("田中さんが傘を貸してくれました。", ctx)
    assert not is_prompt_leak("今天我们学习敬语和谦让语。", ctx)
    print("[PASS] Prompt-leak hallucination filter verified (blocks echoes, preserves real speech)")


def test_batch_json_validation() -> None:
    from app.llm_engine import LLMEngine

    raw_ok = '```json\n[{"id": 1, "text": "自谦语", "ruby": "自谦语", "merge_with_prev": false, "split_texts": []}, {"id": 2, "text": "傘を貸す", "ruby": "{傘|かさ}を{貸|か}す", "merge_with_prev": true}]\n```'
    parsed = LLMEngine._parse_proofread_batch_json(raw_ok, [1, 2])
    assert len(parsed) == 2 and parsed[1]["ruby"] == "{傘|かさ}を{貸|か}す" and parsed[1]["merge_with_prev"] is True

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
        assert "{田中|たなか}" in (ja_seg.get("ruby_text") or ""), ja_seg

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
        arch_dir = Path(r_arch.json()["archive_dir"])
        files = r_arch.json()["uploaded_files"]
        assert any(f.endswith("_逐字稿.md") for f in files), files
        assert any(f.endswith("_原始逐字稿.md") for f in files), files

        # Manual merge-prev + manual split API verification
        m1 = storage.add_segment(
            start_sample=1000, end_sample=2000, start_sec=100.0, end_sec=104.0,
            text="它通常都是与人见面或者分别的时候呢。",
        )
        m2 = storage.add_segment(
            start_sample=2000, end_sample=3200, start_sec=104.0, end_sec=109.0,
            text="进行的一种寒暄，打招呼。",
        )
        r_merge = client.post(f"/api/sessions/{sid}/segments/{m2['id']}/merge-prev", headers=headers)
        assert r_merge.status_code == 200, r_merge.text
        kept = r_merge.json()["kept"]
        assert kept["id"] == m1["id"]
        assert "的时候呢，进行的一种寒暄" in kept["text"], kept["text"]
        assert kept["end_sec"] == 109.0

        # Split a combined Japanese+Chinese sentence in two
        long_seg = storage.add_segment(
            start_sample=4000, end_sample=8000, start_sec=120.0, end_sec=128.0,
            text="田中さんが傘を貸してくれました。私は傘を借りました。",
        )
        split_idx = long_seg["text"].index("。") + 1
        r_split = client.post(
            f"/api/sessions/{sid}/segments/{long_seg['id']}/split",
            headers=headers,
            json={"split_index": split_idx},
        )
        assert r_split.status_code == 200, r_split.text
        parts = r_split.json()["segments"]
        assert len(parts) == 2
        assert parts[0]["text"] == "田中さんが傘を貸してくれました。"
        assert parts[1]["text"] == "私は傘を借りました。"
        assert "{田中|たなか}" in (parts[0]["ruby_text"] or "")
        assert "{傘|かさ}" in (parts[1]["ruby_text"] or "")
        assert parts[0]["start_sample"] < parts[1]["start_sample"]

        # Verify local ASR incomplete clause guard catches mid-thought endings
        from app.asr_engine import INCOMPLETE_CLAUSE_END_RE
        assert INCOMPLETE_CLAUSE_END_RE.search("它通常都是与人见面或者分别的时候呢。")
        assert INCOMPLETE_CLAUSE_END_RE.search("今天的会话场景设。")
        assert not INCOMPLETE_CLAUSE_END_RE.search("田中さんが傘を貸してくれました。")

        # Verify on-demand single-segment reproofread endpoint (even on previously user_locked segment)
        async def _mock_proofread_batch(**kwargs):
            items = kwargs["batch_items"]
            assert kwargs.get("force_deep") is True
            return (
                [
                    {
                        "id": items[0]["id"],
                        "text": "挨拶这个单词，在正式场合下的一种致辞。",
                        "ruby": "{挨拶|あいさつ}这个单词，在正式场合下的一种致辞。",
                        "merge_with_prev": False,
                        "split_texts": [],
                    }
                ],
                "反重力 agy",
            )

        orig_pb = srv.manager.llm.proofread_batch
        srv.manager.llm.proofread_batch = _mock_proofread_batch  # type: ignore
        try:
            garbled = storage.add_segment(
                start_sample=9000, end_sample=9800, start_sec=130.0, end_sec=134.0,
                text="阿伊萨茨这个单词，在正式场合下的一种字词。",
            )
            r_re = client.post(
                f"/api/sessions/{sid}/segments/{garbled['id']}/reproofread",
                headers=headers,
                json={"hint": ""},
            )
            assert r_re.status_code == 200, r_re.text
            re_data = r_re.json()
            assert re_data["ok"] is True and re_data["changed"] is True
            assert re_data["segment"]["status"] == "refine_conflict"
            assert "挨拶" in (re_data["segment"]["refined_candidate"] or "")
            assert "{挨拶|あいさつ}" in (re_data["segment"]["refined_ruby_candidate"] or "")

            # Also verify accepting a suggestion on an already-edited segment clears edited_text!
            storage.edit_segment(garbled["id"], "手动改过的旧文字")
            r_re2 = client.post(
                f"/api/sessions/{sid}/segments/{garbled['id']}/reproofread",
                headers=headers,
                json={"hint": ""},
            )
            assert r_re2.status_code == 200 and r_re2.json()["segment"]["status"] == "refine_conflict"
            r_acc2 = client.post(
                f"/api/sessions/{sid}/segments/{garbled['id']}/refine-action",
                headers=headers,
                json={"action": "accept"},
            )
            assert r_acc2.status_code == 200, r_acc2.text
            acc2 = r_acc2.json()
            assert acc2["status"] == "refined"
            assert acc2["edited_text"] is None
            assert "挨拶" in acc2["text"]
        finally:
            srv.manager.llm.proofread_batch = orig_pb  # type: ignore

        # Delete local session -> removes index + local dir, preserves Google Drive archive!
        local_dir = Path(demo["dir_path"])
        assert local_dir.exists()
        r_del = client.delete(f"/api/sessions/{sid}", headers=headers)
        assert r_del.status_code == 200, r_del.text
        assert r_del.json()["ok"] is True
        assert r_del.json()["cloud_archive_preserved"] is True
        assert not local_dir.exists(), "Local session dir should be removed"
        assert arch_dir.exists(), "Google Drive archive must NOT be deleted!"
        assert client.get(f"/api/sessions/{sid}", headers=headers).status_code == 404

        # Verify capture_source / capture_app_bundle settings & audio apps endpoint
        r_apps = client.get("/api/audio/apps", headers=headers)
        assert r_apps.status_code == 200, r_apps.text
        assert isinstance(r_apps.json().get("apps"), list)

        r_set = client.put(
            "/api/settings",
            headers=headers,
            json={"asr": {"capture_source": "system_and_mic", "capture_app_bundle": "us.zoom.xos"}},
        )
        assert r_set.status_code == 200, r_set.text
        assert r_set.json()["settings"]["asr"]["capture_source"] == "system_and_mic"
        assert r_set.json()["settings"]["asr"]["capture_app_bundle"] == "us.zoom.xos"
        assert "混录" in r_set.json()["cost"]["audio_destination"]

        r_sug = client.get("/api/session/next-suggestion", headers=headers)
        assert r_sug.status_code == 200, r_sug.text
        assert r_sug.json()["capture_source"] == "system_and_mic"
        assert r_sug.json()["capture_app_bundle"] == "us.zoom.xos"
        assert isinstance(r_sug.json().get("audio_apps"), list)

        # Invalid capture_source sanitizes back to mic
        r_bad = client.put("/api/settings", headers=headers, json={"asr": {"capture_source": "invalid_mode"}})
        assert r_bad.status_code == 200
        assert r_bad.json()["settings"]["asr"]["capture_source"] == "mic"

        # Verify AdaptiveSegmenter (120Hz HPF + adaptive floor + pause split + 20s quietest-valley cut)
        import numpy as np
        from app.segmenter import AdaptiveSegmenter
        from app.asr_engine import strip_repeated_tail

        sr = 16000
        seg = AdaptiveSegmenter(start_sample=0, sample_rate=sr)
        # 1.5s quiet room tone + 1.5s 600Hz speech + 0.8s silence + 1.5s speech + 0.8s silence
        rng = np.random.default_rng(42)
        t_sil = rng.normal(0.0, 0.0004, int(1.5 * sr)).astype(np.float32)
        t_sp = (0.12 * np.sin(2 * np.pi * 600.0 * np.arange(int(1.5 * sr)) / sr)).astype(np.float32)
        t_gap = rng.normal(0.0, 0.0004, int(0.8 * sr)).astype(np.float32)
        wave_arr = np.concatenate([t_sil, t_sp, t_gap, t_sp, t_gap])
        pieces = seg.push(wave_arr) + seg.finish(end_sample=wave_arr.size)
        speech_pieces = [p for p in pieces if p.kind == "speech"]
        assert len(speech_pieces) == 2, f"Expected 2 speech utterances, got {pieces}"
        assert 1.1 <= speech_pieces[0].duration_sec <= 2.3
        assert 1.1 <= speech_pieces[1].duration_sec <= 2.3

        # Continuous 21s speech with a quiet 200ms dip at 16.0s -> cuts near 16.0s!
        seg2 = AdaptiveSegmenter(start_sample=0, sample_rate=sr)
        long_t = np.arange(int(21.5 * sr), dtype=np.float64) / sr
        long_sp = (0.10 * np.sin(2 * np.pi * 500.0 * long_t)).astype(np.float32)
        long_sp[int(16.0 * sr) : int(16.22 * sr)] *= 0.02  # quiet breath at 16.0s
        p2 = seg2.push(long_sp) + seg2.finish(end_sample=long_sp.size)
        sp2 = [p for p in p2 if p.kind == "speech"]
        assert len(sp2) >= 2 and 15.3 <= (sp2[0].end_sample / sr) <= 16.6, f"Expected quiet-cut near 16s, got {sp2}"

        # Verify repetition tail guard
        assert strip_repeated_tail("田中さんが傘を貸してくれました。ああああああああああ") == "田中さんが傘を貸してくれました。あ"
        assert strip_repeated_tail("ですねですねですねですねですねですね") == "ですね"
        assert strip_repeated_tail("田中さんが傘を貸してくれました。") == "田中さんが傘を貸してくれました。"

        # Verify timeline events + HTTP 206 full-session audio stream endpoint
        r_demo2 = client.post("/api/session/demo", headers=headers)
        assert r_demo2.status_code == 200
        sid2 = r_demo2.json()["session"]["id"]
        _, st2, _ = srv.manager.open_storage(sid2)
        ev = st2.add_event(12.5, "device", "麦克风已切换至内置麦克风")
        assert ev["kind"] == "device"
        r_det2 = client.get(f"/api/sessions/{sid2}", headers=headers)
        assert r_det2.status_code == 200
        assert any(e["text"] == "麦克风已切换至内置麦克风" for e in r_det2.json()["events"])

        # Seed a small rolling WAV part inside sid2 to test HTTP 206 Range streaming
        import json as _json
        import wave as _wave
        s2_audio_dir = Path(r_demo2.json()["session"]["dir_path"]) / "audio"
        s2_audio_dir.mkdir(parents=True, exist_ok=True)
        pcm_demo = (0.1 * np.sin(2 * np.pi * 440.0 * np.arange(32000) / 16000.0) * 32767.0).astype("<i2")
        with _wave.open(str(s2_audio_dir / "part_0000.wav"), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(pcm_demo.tobytes())
        (s2_audio_dir / "manifest.json").write_text(
            _json.dumps({
                "sample_rate": 16000,
                "channels": 1,
                "bits_per_sample": 16,
                "total_samples": 32000,
                "parts": [{"index": 0, "filename": "part_0000.wav", "start_sample": 0, "num_samples": 32000}],
            }),
            encoding="utf-8",
        )
        r_head = client.head(f"/api/sessions/{sid2}/audio/stream", headers=headers)
        assert r_head.status_code == 200
        assert r_head.headers.get("accept-ranges") == "bytes"
        assert int(r_head.headers.get("content-length")) == 44 + 32000 * 2
        r_206 = client.get(
            f"/api/sessions/{sid2}/audio/stream",
            headers={**headers, "Range": "bytes=0-1043"},
        )
        assert r_206.status_code == 206, r_206.text
        assert r_206.content[:4] == b"RIFF" and len(r_206.content) == 1044
        assert r_206.headers.get("content-range") == f"bytes 0-1043/{44 + 32000 * 2}"

        # Verify AI Token Usage persistence & per-task aggregation + agy effort mapping
        st2.record_ai_usage(
            task="proofread", provider="agy", model="gemini-4-hydrogen-low",
            input_tokens=2200, output_tokens=120, thinking_tokens=24, cache_read_tokens=12800,
            total_tokens=2320, duration_sec=2.1,
        )
        st2.record_ai_usage(
            task="summary", provider="agy", model="gemini-4-neon-medium",
            input_tokens=6000, output_tokens=1800, thinking_tokens=400, cache_read_tokens=4000,
            total_tokens=7800, duration_sec=11.5,
        )
        r_det3 = client.get(f"/api/sessions/{sid2}", headers=headers)
        assert r_det3.status_code == 200
        usage_obj = r_det3.json()["ai_usage"]
        assert usage_obj["totals"]["calls"] == 2
        assert usage_obj["totals"]["input_tokens"] == 8200
        assert usage_obj["totals"]["cache_read_tokens"] == 16800
        assert usage_obj["totals"]["output_tokens"] == 1920
        assert usage_obj["totals"]["cache_hit_rate"] == round(16800 / (8200 + 16800) * 100.0, 1)
        assert usage_obj["by_task"]["proofread"]["calls"] == 1
        assert usage_obj["by_task"]["summary"]["last_model"] == "gemini-4-neon-medium"
        assert srv.manager.llm._resolve_agy_model_and_effort("gemini-4-hydrogen", "none") == (
            "gemini-4-hydrogen-low", "low"
        )
        client.delete(f"/api/sessions/{sid2}", headers=headers)

    print("[PASS] Pure agy migration, dual transcripts, refine actions, GDrive archive, deletion, adaptive VAD & HTTP 206 stream verified")


if __name__ == "__main__":
    test_offline_furigana_mixed()
    test_four_layer_japanese_guard()
    test_prompt_leak_filter()
    test_batch_json_validation()
    test_pure_agy_config_and_storage_flow()
    print("ALL FURIGANA & ANTIGRAVITY PROOFREAD TESTS PASSED")
