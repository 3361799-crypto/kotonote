# KotoNote · 日语课实时转写与 AI 学习助手：完整技术方案与开发历程（全 9 阶段定版）

> 本文档完整记录了 **KotoNote（macOS 原生桌面版 + iPad 局域网副屏协同）** 从零构想到最终打包交付的全过程，涵盖 9 轮工程迭代、核心架构、真机踩坑排错与 M5 Pro / 24 GB 实测验收数据。

---

## 一、背景、痛点与核心目标

面向 **上海线下连续 4 小时面授日语课**（后续兼容网课），核心挑战在于高频**中日双语混讲**（中文讲解穿插孤立日语假名如 `であ / おう / てちょう` 与完整例句），同时结合教室里 **Mac（专注稳定录课与本地算力）+ iPad（专注看字幕、Apple Pencil 划词与拍板书）** 的双设备协作场景。

核心目标：
1. **实时低延迟出字**：本地目标首字 2–4 秒，每 2 秒滚动更新，支持完全离线运行。
2. **划词查 AI 不打断**：划选或单点查词/语法/多轮追问时字幕零跳动，点击时间戳可回听老师原声。
3. **Mac + iPad 双端协作**：默认关闭局域网，上课时 Mac 一键开协作并离线生成带令牌二维码，iPad 扫码即看、可查词、可一键「拍板书」实时入流并热注入 OCR 热词。
4. **4 小时面授高可靠**：防休眠、防 iCloud 锁库、防 AirPods 抢麦、防显存膨胀、防代理劫持、防白屏、防未戴耳机外放重录。
5. **长期轻量资产管理**：课次自动命名、一键 5.6 倍压缩归档至 Google Drive（含板书原图）、安全释放本地 99.9% 磁盘占用。

---

## 二、开发历程全景（9 轮真实演进）

1. **阶段 1 · 形态决策**：放弃网页版与 Electron/Node/Rust，基于本机自带 Apple Swift 6.4 与 `uv` 直接编译标准原生 macOS `KotoNote.app`（主壳仅约 113 KB，菜单栏计时、窗口置顶、原生 Keychain 与保存弹窗）。
2. **阶段 2 · 独立录音与零竞态音频流**：放弃 48 kHz 每 2 秒碎 WAV（7,200 文件 / 2.8 GB），改为原生 `AVAudioEngine` 16 kHz / 16-bit 单声道每 10 分钟切片 WAV（4 小时仅 24 文件 / ~460 MB）+ 原子 `manifest.json` 采样数游标读取，彻底零竞态。
3. **阶段 3 · 本地 `mlx-qwen3-asr` 真机实测**：解决 Metal 首句冷编译（0.5s 空音预热）、`.incomplete` 残缺缓存误判与流式语言锁死；实测 `1.7B` 加载 3.01s、首字 2.25s、每 2s 推理 0.15–0.32s，6/6 验收日语词全命中。
4. **阶段 4 · 云端转写排错与横评**：修复旧 `gemini-2.5-flash` 404 自动迁至 `gemini-3.5-flash` 并关 `thinkingBudget: 0`（提速至 2.28s）；实测专用 `transcribe` 模型会吞短日语不如多模态 `3.5-flash`；同步升级百炼 `qwen3-asr-flash` 格式。
5. **阶段 5 · 真实课堂踩坑攻关**：针对真实 95 秒课堂录音暴露的词语腰斩（`正｜因为`、`语｜法`）、静音复读提示词与孤立假名听成英文（`であい`→`there`、`てちょう`→`tekiu`）：重做 50ms 帧级 VAD + 引号保护拆句 + 跨窗 `_pending_tail` 缝合；新增原生离线 Vision OCR 一键贴讲义图热注入热词；新增可选「双核精修」（本地 1.7B 秒出 + 后台 Gemini 原声精修 48s 仅 3.87s）。
6. **阶段 6 · 追问升级与多模型路由**：扩大上下文至 4 档（默认前 12 句/3 分钟 + 后 6 句）；新增「直接问课堂」与「继续追问」多轮对话；原生接入本机 Antigravity `agy` CLI（`stream-json` 真逐字流式），全界面改为联动模型下拉 + 独立推理强度映射。
7. **阶段 7 · 架构评审与 11 项 P0 加固**：实时会话迁出 `~/Documents` 避开 iCloud 锁死；双进程 `idleSystemSleepDisabled` 防休眠；默认麦克风 UID 锁定防 AirPods 抢麦；`flock` + `F_FULLFSYNC` + 4 秒数据流动看门狗；`NO_PROXY` + `HF_HUB_OFFLINE=1`；MLX 1.5 GB 缓存封顶与定时清理；WKWebView 白屏自愈；精修保留 `raw_text` 与高差异 `refine_conflict` 保护 + 12 句队列与 3 次熔断；录课回听防外放确认；总结 `[S#]` 证据编号防编造时间戳。
8. **阶段 8 · 课程命名与云盘归档闭环**：开课 1 秒命名（自动 `+1` / 讲义 OCR 自动识别课号）与补零文件夹名（`第023课_授受动词_2026-12-22`）；自动探测挂载的 Google Drive 同步盘，用原生 `afconvert` 48kbps AAC 压缩 5.6 倍（4h 仅 ~80 MB `.m4a`）归档全部笔记与音频，校验完整后一键释放本地 WAV（省 99.9% 本地空间）。
9. **阶段 9 · Mac + iPad 局域网双屏协作与拍板书入流**：新增默认关闭的局域网开关（仅 Mac 本机可控）与原生离线 CoreImage 二维码工具 `kotonote-qr`；IP 探测优先 `en0` 物理 Wi-Fi 并显式过滤 Clash Verge / VPN 虚拟网段（跳过 `172.19.0.1` 精准识别局域网 `192.168.x.x`）；iPad 触控/Pencil 模式支持自动跟随新课、常驻快捷查词与「📷 拍板书」→ 压缩秒传 → 离线 Vision OCR 实时提取热词注入转写 + 时间轴缩略图卡片与灯箱放大 + Google Drive `板书截图/` 归档并自动改写云盘 `逐字稿.md` 图片相对链接。

---

## 三、系统架构与目录映射

- `native/App/main.swift` & `Info.plist`：macOS 原生主窗口、菜单栏状态、防休眠、`NO_PROXY`、WKWebView 白屏自愈、托管后端与原生桥接。
- `native/Recorder/main.swift`：独立原生 Swift 录音守护（16 kHz 滚动 WAV、`flock`、设备 UID 锁定、配置变更自动重建、`F_FULLFSYNC`）。
- `native/OCR/main.swift`：离线 macOS Vision 中日文讲义与板书 OCR。
- `native/QR/main.swift`：离线 macOS CoreImage + ImageIO 二维码 Base64 PNG 生成器。
- `backend/app/config.py`：配置、macOS Keychain 凭据、完整缓存校验、Google Drive 路径探测。
- `backend/app/storage.py` & `audio_store.py`：WAL SQLite（含原文/精修冲突/板书图片路径）、跨分片读取、`afconvert` AAC 压缩与本地音频释放。
- `backend/app/asr_engine.py`：MLX Qwen3-ASR（1.5GB 缓存封顶）、50ms 帧级 VAD、自然句拆分与跨窗缝合、热词提炼与云端双核精修。
- `backend/app/llm_engine.py`：统一多模型流式引擎（`agy`、`Codex`、Gemini、百炼、OpenAI、本地/自定义）、推理强度映射、多轮追问与 Map-Reduce 总结。
- `backend/app/session_manager.py` & `server.py`：数据流动看门狗、熔断队列、局域网安全网关与虚拟 IP 过滤、拍板书入流、Google Drive 归档、REST/WebSocket 服务。
- `frontend/index.html` / `styles.css` / `app.js`：窗口化字幕、划词冻结、讲义贴图、大上下文与多轮追问、课程命名与云盘管理、iPad 触控模式与板书灯箱。
- `scripts/test_backend_unit.py` & `scripts/test_ipad_collab.py`：全套端到端自动化验证脚本。

---

## 四、后续演进规划（V2）

1. 多页 PPT / 多次拍板书的近期滚动热词权重窗；
2. 保护日语新字体汉字（`駅 / 広 / 説 / 変 / 気 / 読`）的局部中文繁转简；
3. 基于 `ScreenCaptureKit` 的网课按应用内录；
4. 轻量 Silero VAD 与联动本机 `Anki.app` 一键生成带老师原声切片与板书图的复习卡；
5. `agy --input-format stream-json` 单课常驻复用以进一步压低划词首字延迟。
