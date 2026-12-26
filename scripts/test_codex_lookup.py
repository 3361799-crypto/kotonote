#!/usr/bin/env python3
"""Verify local Codex CLI streaming lookup integration."""
from __future__ import annotations

import asyncio
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.config import KeychainStore, LLMTargetSettings
from app.llm_engine import LLMEngine, LOOKUP_SYSTEM_PROMPT, build_lookup_user_prompt


async def main() -> None:
    eng = LLMEngine(KeychainStore())
    target = LLMTargetSettings(provider="codex", model="", base_url="")
    prompt = build_lookup_user_prompt(
        action="grammar",
        selected_text="貸してくれました",
        sentence_text="田中さんが傘を貸してくれました。",
        timestamp_sec=4330.0,
        question="",
        context_before=[{"start_sec": 4326.0, "text": "今天比较一下「てくれる」和「てもらう」。"}],
        context_after=[{"start_sec": 4334.0, "text": "这里是田中先生把伞借给我。换成我的视角，要怎么说？"}],
    )
    t0 = time.time()
    first = None
    chunks = []
    async for delta in eng.stream_chat(
        target=target,
        system_prompt=LOOKUP_SYSTEM_PROMPT,
        user_prompt=prompt,
        codex_path=shutil.which("codex") or str(Path.home() / "bin" / "codex"),
        timeout_sec=45.0,
    ):
        if first is None:
            first = time.time() - t0
        chunks.append(delta)
    full = "".join(chunks)
    print(f"First chunk: {first:.2f}s | Total: {time.time()-t0:.2f}s | Length: {len(full)} chars")
    print("--- REPLY ---")
    print(full[:800])


if __name__ == "__main__":
    asyncio.run(main())
