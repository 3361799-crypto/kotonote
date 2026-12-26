from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Optional


def _default_cli_path(name: str, fallback_rel: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    cand = Path.home() / fallback_rel
    return str(cand)

APP_NAME = "KotoNote"
KEYCHAIN_SERVICE = "com.kotonote.app"

DEFAULT_SUPPORT_DIR = Path(
    os.environ.get(
        "KOTONOTE_SUPPORT_DIR",
        str(Path.home() / "Library" / "Application Support" / "KotoNote"),
    )
)
# Keep live recording WAVs and SQLite WAL out of ~/Documents to avoid iCloud Drive sync lock/corruption
DEFAULT_DATA_DIR = Path(
    os.environ.get("KOTONOTE_DATA_DIR", str(DEFAULT_SUPPORT_DIR))
)

# Ensure local loopback requests never get hijacked by system proxy
os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost,::1")
os.environ.setdefault("no_proxy", "127.0.0.1,localhost,::1")


@dataclass
class ASRSettings:
    provider: str = "local_qwen3"  # local_qwen3 (pure offline local ASR)
    local_model: str = "Qwen/Qwen3-ASR-1.7B"
    fallback_local_model: str = "Qwen/Qwen3-ASR-0.6B"
    cloud_model: str = "qwen3-asr-flash"
    openai_asr_model: str = "gpt-4o-transcribe"
    gemini_asr_model: str = "gemini-3.5-flash"
    dashscope_base_url: str = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
    language_hint: str = "auto"  # auto | zh | ja
    reset_lang_interval_sec: float = 18.0  # avoid getting stuck in zh during zh-ja code-switching
    chunk_interval_sec: float = 2.0
    max_segment_sec: float = 28.0
    vad_rms_threshold: float = 0.008  # lightweight energy VAD to avoid silence hallucinations
    vad_silence_commit_sec: float = 1.1
    capture_source: str = "mic"  # mic | system | system_and_mic
    capture_app_bundle: str = ""  # empty = all system audio (excluding KotoNote itself)
    device_uid: str = ""
    hotwords: str = ""
    enable_cloud_refine: bool = False  # legacy Gemini audio refine flag (disabled in pure agy CLI mode)
    enable_realtime_proofread: bool = True  # real-time batch correction + contextual furigana via agy CLI
    proofread_model: str = "gemini-4-hydrogen"
    proofread_effort: str = "low"
    reproofread_model: str = "gemini-4-neon"
    reproofread_effort: str = "medium"
    proofread_fallback_codex: bool = False  # optional zero-key Codex fallback if agy is unavailable
    enable_furigana: bool = True  # show Japanese kanji + furigana (<ruby>) above Japanese spans


@dataclass
class LLMTargetSettings:
    provider: str = "agy"  # agy (default & unified) | codex (optional zero-key CLI backup)
    model: str = "gemini-4-hydrogen"
    base_url: str = ""
    reasoning_effort: str = "low"  # "" | none | low | medium | high | xhigh


@dataclass
class DeepTutorSettings:
    enabled: bool = True
    base_url: str = "http://127.0.0.1:18801"
    kb_name: str = "日语课堂_KotoNote"
    notebook_name: str = "KotoNote 日语课堂笔记"
    sync_knowledge_base: bool = True
    sync_notebook: bool = True
    sync_practice_quiz: bool = True
    sync_task_board: bool = True
    quiz_count: int = 8
    quiz_target: str = "bank"  # bank | mistakes
    mcp_server_name: str = "kotonote"


@dataclass
class AppSettings:
    asr: ASRSettings = field(default_factory=ASRSettings)
    lookup_llm: LLMTargetSettings = field(
        default_factory=lambda: LLMTargetSettings(
            provider="agy",
            model="gemini-4-hydrogen",
            base_url="",
            reasoning_effort="low",
        )
    )
    summary_follow_lookup: bool = False
    summary_llm: LLMTargetSettings = field(
        default_factory=lambda: LLMTargetSettings(
            provider="agy",
            model="gemini-4-neon",
            base_url="",
            reasoning_effort="medium",
        )
    )
    fallback_llm: LLMTargetSettings = field(
        default_factory=lambda: LLMTargetSettings(
            provider="codex",
            model="",
            base_url="",
            reasoning_effort="low",
        )
    )
    deeptutor: DeepTutorSettings = field(default_factory=DeepTutorSettings)
    enable_fallback_llm: bool = False
    expected_hours: float = 4.0
    context_window_before: int = 12
    context_window_after: int = 6
    codex_path: str = field(default_factory=lambda: _default_cli_path("codex", "bin/codex"))
    agy_path: str = field(default_factory=lambda: _default_cli_path("agy", ".local/bin/agy"))
    google_drive_dir: str = ""  # empty -> auto-detect ~/Library/CloudStorage/GoogleDrive-*/我的云端硬盘/KotoNote 日语课堂
    always_on_top: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AppSettings":
        base = cls()
        if not isinstance(raw, dict):
            return base
        asr_raw = raw.get("asr")
        if isinstance(asr_raw, dict):
            valid = {k: v for k, v in asr_raw.items() if hasattr(base.asr, k)}
            # Pure local ASR + Antigravity CLI mode: migrate any legacy cloud API ASR settings cleanly
            valid["provider"] = "local_qwen3"
            valid["enable_cloud_refine"] = False
            cs = str(valid.get("capture_source", "mic")).strip().lower()
            valid["capture_source"] = cs if cs in ("mic", "system", "system_and_mic") else "mic"
            valid["capture_app_bundle"] = str(valid.get("capture_app_bundle") or "").strip()
            # Clear legacy hardcoded lesson-specific default hotwords so unrelated words don't echo during silence
            if (valid.get("hotwords") or "").strip() in (
                "会話,出会い,てくれる,てもらう,貸す,借りる,あげる,くれる,もらう,敬語,丁寧語",
                "会話,出会い,てくれる,てもらう,貸す,借りる,あげる,くれる,もらう,敬語,丁寧語,謙譲語,尊敬語",
                "てくれる,てもらう,貸す,借りる,あげる,くれる,もらう,敬語,丁寧語,謙譲語,尊敬語",
            ):
                valid["hotwords"] = ""
            base.asr = ASRSettings(**{**asdict(base.asr), **valid})
        for field_name in ("lookup_llm", "summary_llm", "fallback_llm"):
            val = raw.get(field_name)
            if isinstance(val, dict):
                cur = getattr(base, field_name)
                valid = {k: v for k, v in val.items() if hasattr(cur, k)}
                prov = str(valid.get("provider", "")).lower()
                # Migrate legacy cloud API providers (dashscope/gemini/openai/custom) to Antigravity CLI (agy)
                if field_name in ("lookup_llm", "summary_llm") and prov not in ("agy", "codex"):
                    valid["provider"] = "agy"
                    valid["model"] = "gemini-4-neon" if field_name == "summary_llm" else "gemini-4-hydrogen"
                    valid["reasoning_effort"] = "medium" if field_name == "summary_llm" else "low"
                    valid["base_url"] = ""
                setattr(base, field_name, LLMTargetSettings(**{**asdict(cur), **valid}))
        dt_raw = raw.get("deeptutor")
        if isinstance(dt_raw, dict):
            valid_dt = {k: v for k, v in dt_raw.items() if hasattr(base.deeptutor, k)}
            if "base_url" in valid_dt:
                valid_dt["base_url"] = str(valid_dt["base_url"] or "http://127.0.0.1:18801").strip().rstrip("/")
            if "quiz_count" in valid_dt:
                try:
                    valid_dt["quiz_count"] = max(3, min(20, int(valid_dt["quiz_count"])))
                except Exception:
                    valid_dt["quiz_count"] = 8
            if "quiz_target" in valid_dt:
                qt = str(valid_dt["quiz_target"] or "bank").strip().lower()
                valid_dt["quiz_target"] = qt if qt in ("bank", "mistakes") else "bank"
            if "mcp_server_name" in valid_dt:
                mn = re.sub(r"[^a-zA-Z0-9_-]", "", str(valid_dt["mcp_server_name"] or "kotonote"))[:48]
                valid_dt["mcp_server_name"] = mn or "kotonote"
            base.deeptutor = DeepTutorSettings(**{**asdict(base.deeptutor), **valid_dt})
        for scalar in (
            "summary_follow_lookup",
            "enable_fallback_llm",
            "expected_hours",
            "context_window_before",
            "context_window_after",
            "codex_path",
            "agy_path",
            "google_drive_dir",
            "always_on_top",
        ):
            if scalar in raw:
                setattr(base, scalar, raw[scalar])
        return base


class KeychainStore:
    """Reads/writes API keys using macOS Keychain with in-memory cache + env fallback."""

    ENV_MAP = {
        "dashscope": "DASHSCOPE_API_KEY",
        "openai": "OPENAI_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "custom": "CUSTOM_LLM_API_KEY",
        "local": "LOCAL_LLM_API_KEY",
    }

    def __init__(self) -> None:
        self._memory: dict[str, str] = {}

    def get(self, provider: str) -> str:
        provider = provider.strip().lower()
        if provider in self._memory and self._memory[provider]:
            return self._memory[provider]

        # Try macOS Keychain first
        val = self._read_keychain(provider)
        if val:
            self._memory[provider] = val
            return val

        # Env fallback
        env_key = self.ENV_MAP.get(provider)
        if env_key and os.environ.get(env_key):
            return os.environ[env_key].strip()
        return ""

    def set(self, provider: str, secret: str) -> bool:
        provider = provider.strip().lower()
        secret = secret.strip()
        self._memory[provider] = secret
        if not secret:
            self._delete_keychain(provider)
            return True
        return self._write_keychain(provider, secret)

    def has_key(self, provider: str) -> bool:
        return bool(self.get(provider))

    def status_map(self) -> dict[str, bool]:
        return {p: self.has_key(p) for p in self.ENV_MAP}

    def _read_keychain(self, account: str) -> str:
        try:
            proc = subprocess.run(
                [
                    "/usr/bin/security",
                    "find-generic-password",
                    "-s",
                    KEYCHAIN_SERVICE,
                    "-a",
                    account,
                    "-w",
                ],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode == 0:
                return proc.stdout.strip()
        except Exception:
            pass
        return ""

    def _write_keychain(self, account: str, secret: str) -> bool:
        try:
            proc = subprocess.run(
                [
                    "/usr/bin/security",
                    "add-generic-password",
                    "-U",
                    "-s",
                    KEYCHAIN_SERVICE,
                    "-a",
                    account,
                    "-w",
                    secret,
                ],
                capture_output=True,
                text=True,
                timeout=3,
            )
            return proc.returncode == 0
        except Exception:
            return False

    def _delete_keychain(self, account: str) -> None:
        try:
            subprocess.run(
                [
                    "/usr/bin/security",
                    "delete-generic-password",
                    "-s",
                    KEYCHAIN_SERVICE,
                    "-a",
                    account,
                ],
                capture_output=True,
                text=True,
                timeout=3,
            )
        except Exception:
            pass


class SettingsStore:
    def __init__(self, support_dir: Optional[Path] = None) -> None:
        self.support_dir = support_dir or DEFAULT_SUPPORT_DIR
        self.support_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.support_dir / "settings.json"
        self.keychain = KeychainStore()
        self._settings = self._load()

    @staticmethod
    def _is_hf_model_complete(repo_id: str) -> bool:
        hub_dir = Path.home() / ".cache" / "huggingface" / "hub"
        model_dir = hub_dir / f"models--{repo_id.replace('/', '--')}"
        blobs_dir = model_dir / "blobs"
        if blobs_dir.exists() and any(blobs_dir.glob("*.incomplete")):
            return False
        snaps = model_dir / "snapshots"
        if not snaps.exists():
            return False
        for snap in snaps.iterdir():
            if not snap.is_dir():
                continue
            idx_file = snap / "model.safetensors.index.json"
            if idx_file.exists():
                try:
                    wmap = json.loads(idx_file.read_text(encoding="utf-8")).get("weight_map") or {}
                    shards = set(wmap.values())
                    if shards and all((snap / s).exists() for s in shards):
                        return True
                except Exception:
                    continue
            elif (snap / "model.safetensors").exists():
                return True
        return False

    def _load(self) -> AppSettings:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                return AppSettings.from_dict(raw)
            except Exception:
                pass
        s = AppSettings()
        # Prefer fully cached local model on first launch so class starts instantly offline
        has_17b = self._is_hf_model_complete("Qwen/Qwen3-ASR-1.7B")
        has_06b = self._is_hf_model_complete("Qwen/Qwen3-ASR-0.6B")
        if not has_17b and has_06b:
            s.asr.local_model = "Qwen/Qwen3-ASR-0.6B"
        return s

    @property
    def current(self) -> AppSettings:
        return self._settings

    def update(self, patch: dict[str, Any]) -> AppSettings:
        merged = self._settings.to_dict()
        for k, v in patch.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k].update(v)
            else:
                merged[k] = v
        self._settings = AppSettings.from_dict(merged)
        self.save()
        return self._settings

    def save(self) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self._settings.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)


def detect_google_drive_archive_dir(custom_dir: str = "") -> Optional[Path]:
    """Locate mounted Google Drive for Desktop root (supports both 我的云端硬盘 and My Drive)."""
    if custom_dir and custom_dir.strip():
        return Path(custom_dir.strip()).expanduser()
    cs_root = Path.home() / "Library" / "CloudStorage"
    if not cs_root.exists():
        return None
    for entry in sorted(cs_root.iterdir()):
        if not entry.is_dir() or not entry.name.startswith("GoogleDrive"):
            continue
        for sub in ("我的云端硬盘", "My Drive"):
            cand = entry / sub
            if cand.exists() and cand.is_dir():
                return cand / "KotoNote 日语课堂"
    return None


def default_base_url(provider: str) -> str:
    p = provider.lower()
    if p == "dashscope":
        return "https://dashscope.aliyuncs.com/compatible-mode/v1"
    if p == "openai":
        return "https://api.openai.com/v1"
    if p == "gemini":
        return "https://generativelanguage.googleapis.com/v1beta/openai"
    if p == "local":
        return "http://127.0.0.1:11434/v1"
    return ""


def default_model(provider: str) -> str:
    p = provider.lower()
    if p == "dashscope":
        return "qwen-plus"
    if p == "openai":
        return "gpt-4.1-mini"
    if p == "gemini":
        return "gemini-3.5-flash"
    if p == "agy":
        return "gemini-4-hydrogen-low"
    if p == "codex":
        return ""
    if p == "local":
        return "qwen2.5:7b"
    return "deepseek-chat"


def estimate_cost_info(settings: AppSettings) -> dict[str, Any]:
    hours = max(0.25, float(settings.expected_hours or 4.0))
    disk_mb = int(hours * 115)  # 16 kHz 16-bit mono WAV ~115 MB/h
    lookup_m = settings.lookup_llm.model or "gemini-4-hydrogen"
    summary_m = (
        lookup_m
        if settings.summary_follow_lookup
        else (settings.summary_llm.model or "gemini-4-neon")
    )
    pr_on = bool(settings.asr.enable_realtime_proofread)
    pr_m = settings.asr.proofread_model or "gemini-4-hydrogen"
    repr_m = settings.asr.reproofread_model or "gemini-4-neon"
    cs_map = {
        "mic": "麦克风（面授课堂）",
        "system": "纯系统内录（网课/视频，自动排除 KotoNote 自身）",
        "system_and_mic": "系统内录 + 麦克风混录（互动网课）",
    }
    cs_label = cs_map.get(settings.asr.capture_source, "麦克风")
    return {
        "expected_hours": hours,
        "estimated_audio_disk_mb": disk_mb,
        "capture_source_label": cs_label,
        "asr_cost": "¥0（本机 MLX 离线转写 + 原生离线振假名）",
        "audio_destination": f"收音：{cs_label} ｜ 仅保留在本机硬盘（全程不上传任何课堂音频）",
        "proofread_destination": (
            f"实时自动改写：{pr_m} ｜ 手动「🔄 重改」：{repr_m}（均走反重力 CLI，不发音频）"
            if pr_on
            else f"实时自动改写已关闭 ｜ 手动「🔄 重改」：{repr_m}"
        ),
        "lookup_destination": f"仅发送选中片段与前后语境至反重力 CLI（{lookup_m}）",
        "summary_destination": f"发送完整逐字稿与疑难本至反重力 CLI（{summary_m}）",
    }
