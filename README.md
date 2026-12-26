# KotoNote · 日语课实时转写与 AI 学习助手（macOS 原生桌面版）

专为**连续 4 小时中日混讲日语面授课与网课**设计的 macOS 原生桌面应用（Apple Silicon 本地 MLX 离线语音转写 + Swift 原生系统内录/麦克风混录 + 日语振假名 + Antigravity CLI 增量改写与划词答疑 + iPad 局域网协同）。

> 课堂录音全程保存在本机硬盘，本地语音转写完全离线运行，不向云端上传任何课堂音频。

---

## 核心特性

### 1. 三种原生收音模式（零第三方虚拟声卡）
- **🎙️ 麦克风（面授教室）**：独立 Swift 守护进程（`kotonote-recorder`），65 秒无锁环形缓冲 + 16 kHz / 16-bit 单声道每 10 分钟切片 WAV + 原子 `manifest.json` 落盘，支持异常断电恢复、设备断开自动回退内置麦与防休眠。
- **🔊 纯系统内录（网课 / 视频 / 会议）**：基于 **macOS 14.2+ 原生 CoreAudio Process Tap**，**无需安装 BlackHole 等虚拟声卡，也不需要全屏录屏权限**（仅需「仅系统音频录制」权限），自动排除 KotoNote 自身回听音轨，支持全局内录或指定单个应用（兼容 Chrome/Safari/Electron 音频子进程）。
- **🎙️+🔊 系统内录 + 麦克风混录（互动网课）**：底层 100 ms 稳态混音器同时录制网课老师声音与自己麦克风发言。
- **智能静音分级**：区分「纯零静音（8 秒即提示检查系统权限/静音）」与「声音偏小（<-60 dB，20 秒温馨提示）」。

### 2. Apple Silicon 本地高精度中日混讲转写
- **自适应高通滤波 VAD + 智能寻静断句**（`backend/app/segmenter.py`）：10 ms 帧 + 120 Hz 高通滤除空调低频嗡鸣与桌面震动；25 秒滑动直方图自动跟踪环境底噪；常规 550 ms 停顿切句，长句超 8 秒收紧至 320 ms；连续讲满 20 秒自动寻找最后 1/3 时段里最安静的 120 ms 点下刀。
- **本地 `mlx-qwen3-asr` 干净定稿管线**：默认运行 `Qwen/Qwen3-ASR-1.7B`（备有 `0.6B` 极速自动降级），预览与定稿彻底解耦避免错字粘连；加载时锁定 Metal GPU 显存常驻（`set_wired_limit`）并预编译管线；内置防罗马音假名引导、热词回声自动清空重转与复读循环尾巴截断。
- **讲义 & 板书离线 OCR 热词注入**：使用 macOS 原生 Vision（`kotonote-ocr`）离线识别拖入/粘贴的 PPT 讲义与板书截图，零停录实时注入日语词表。

### 3. 日语常用汉字振假名（`<ruby>`）与增量实时改写
- **毫秒离线首出 + 语境精校**：通过原生 Swift `CFStringTokenizer` 守护（`kotonote-furigana`）实现严格中日分离的 `{漢字|平假名}` 振假名标注（绝不污染简体中文讲解），顶栏一键切换显示/隐藏。
- **纯增量直推实时改写 & 独立重改双池**（统一通过本机 `agy` Antigravity CLI，免配 API Key）：
  - 实时自动改写默认使用轻快省额度的 `Gemini Helium` / `Hydrogen`（20 轮常驻会话，首轮发规则+讲义，后续仅推新增短句，Prompt Cache 命中率可达 ~85%），自动清除残留罗马音并补全语境读音；
  - 单句遇到硬骨头可点 **「🔄 重改」**，由独立的旗舰模型池（如 `Gemini 4 Neon`）携带前 6 后 4 句完整上下文精修，与实时流互不阻塞；
  - 支持行内 **「⤴ 合并上句」**、**「✂️ 拆分」**（实时预览上下句）与 **「改错字」**。
- **4 层日语教学安全护栏**（`backend/app/proofread_guard.py`）：仅静默自动应用安全中文同音微调与纯粹罗马音转假名；凡涉及原有日语假名变动、否定词、数字或老师故意演示的错句，均以 **🟠 建议纠正** 卡片置顶句下等待核对，且数据库永久留底 `raw_text`（随时可点「看原文」还原）。
- **实时 Token 明细与反重力账号额度面板**：逐轮记录真实 `input / cache_read / output / thinking` Token（按改写 / 重改 / 划词 / 总结分类落库），并直接对接 `agy usage --json` 展示 5 小时与每周剩余额度及本课消耗变化。

### 4. 不跳动划词答疑、全课连续回放与 5 板块课后笔记
- **冻结选区划词查 AI**：鼠标在字幕区按下或上翻回看时自动暂停跟随、锁定当前选区（连实时浅色预览也可划选）；弹出「查词 & 标假名」「语法拆解」「结合上下文」「自由追问」，支持多轮继续追问与「直接问课堂」。
- **全课连续原声回放（HTTP `206` Range 流式跳转）**：点击任意时间戳（字幕、疑难本或笔记中的 `[HH:MM:SS]`）即从前 1.2 秒起连续播放整节课原声，支持整课进度条任意拖拽与 **`1.0× / 1.25× / 1.5× / 2.0× / 0.8×`** 倍速切换。
- **课后 5 板块结构化笔记**：按 30 分钟 Map-Reduce 分批提炼并去重（课程脉络、今日生词、核心语法、疑难回顾、作业与预告），支持断点续跑与一键复制/导出 `.md`。

### 5. iPad 局域网无线协同、Open DeepTutor 双向联动 & Google Drive 归档
- **🎓 Open DeepTutor 双向联动**：内置「🎓 DeepTutor 联动中心」，原生对接本机 [Open DeepTutor](https://github.com/HKUDS/DeepTutor)（默认 `http://127.0.0.1:18801`）：
  - **课后一键四路同步**：自动将本课 5 板块笔记、逐字稿、讲义/板书 OCR 增量上传至 DeepTutor **知识库（Knowledge Base）**（并同步维护不含大 WAV 的纯净本地 Markdown 镜像）；写入 **笔记本（Notebooks）**；由 AI 按本课生词/语法/疑难本自动生成日语单选、判断与造句题并导入 **刷题队列（Practice Bank / Mistakes）**；提取第 5 板块作业自动去重创建 **任务板（Task Board）** 卡片。
  - **双向 MCP 反查（`backend/app/mcp_server.py`）**：零依赖标准 JSON-RPC 2.0 stdio MCP Server，支持一键注册到 DeepTutor（也兼容 Claude Desktop / Cursor / Antigravity），提供 `list_lessons`、`search_lectures`、`get_lesson_summary`、`get_lesson_transcript`、`get_lesson_lookups`、`get_board_snapshots` 6 个工具；在 DeepTutor 对话中检索历史课原话时自动附带 `/?session=<id>&t=<sec>` 时间戳链接，点击即跳回 KotoNote 定位原句并播放老师原声。
- **iPad 双屏协同**：默认关闭局域网访问；开启后通过原生离线 CoreImage（`kotonote-qr`）生成带随机独立令牌的二维码（自动优先物理 Wi-Fi `en0` 并跳过 VPN/Clash 虚拟网段）。iPad Safari 扫码即可跟看字幕、触控/Pencil 划词查 AI、调用摄像头 **「📷 拍板书」** 自动按时间戳钉入时间轴并同步提取 OCR 热词。
- **课程命名与 Google Drive 压缩归档**：自动递增课次或从讲义提取课名；支持调用 macOS 原生 `afconvert` 将 16 kHz WAV 压缩约 5.6 倍为 48 kbps AAC `.m4a`（4 小时约 80 MB），连同双版本逐字稿、笔记、疑难本与 `板书截图/` 归档至 Google Drive 桌面盘，校验完整后可安全释放本地 WAV。

---

## 环境要求

- **硬件与系统**：Apple Silicon Mac（M1/M2/M3/M4/M5，推荐 16 GB+ 内存），**macOS 14.2+**（系统内录所需）。
- **编译与运行依赖**：
  - Xcode Command Line Tools（`swiftc`）
  - Python 3.10+（推荐通过 [`uv`](https://docs.astral.sh/uv/) 管理虚拟环境）
  - [Antigravity CLI (`agy`)](https://antigravity.google)（已登录本机账号，用于实时改写、划词答疑与课后总结；可选本机 `codex` CLI 兜底）

---

## 快速安装与构建

### 1. 克隆仓库并安装 Python 后端依赖
```bash
git clone https://github.com/3361799-crypto/kotonote.git
cd kotonote

# 创建后端虚拟环境并安装锁定依赖
python3 -m venv backend/.venv
./backend/.venv/bin/pip install --upgrade pip
./backend/.venv/bin/pip install -r backend/requirements.lock
```

> 首次启动或点击「设置 → 预热本地转写模型」时会自动从 HuggingFace（中国大陆默认自动启用 `hf-mirror.com` 镜像）下载 `Qwen/Qwen3-ASR-1.7B` 到 `~/.cache/huggingface`。

### 2. 编译打包原生 macOS 应用
```bash
bash scripts/build_app.sh
```
编译完成后会在 `build/KotoNote.app` 生成包含 4 个原生 Swift Helper（`kotonote-recorder`、`kotonote-ocr`、`kotonote-qr`、`kotonote-furigana`）的完整桌面应用，并自动执行本地 ad-hoc 签名以持久保存 macOS 权限。

### 3. 启动与权限说明
- 双击打开 `build/KotoNote.app`（或拖入 `/Applications`）。
- **麦克风模式**：首次开录时允许 macOS 麦克风权限。
- **系统内录 / 混录模式**：首次开录时允许 macOS **「仅系统音频录制（System Audio Recording Only）」** 权限（若静音，可在 `系统设置 → 隐私与安全性 → 录屏与系统录音 → 仅系统音频录制` 中确认已打开 **KotoNote**）。

---

## 运行自动化测试

```bash
# 1. 原生录音器滚动分片、跨分片流式读取、SQLite 与基础 API
./backend/.venv/bin/python scripts/test_backend_unit.py

# 2. 前端 DOM/CSS 校验、iPad 局域网安全网关、拍板书与云盘归档
./backend/.venv/bin/python scripts/test_ipad_collab.py

# 3. 离线振假名、4 层安全护栏（含罗马音转假名）、自适应 VAD、HTTP 206 回放与 Token 统计
./backend/.venv/bin/python scripts/test_furigana_and_proofread.py

# 4. Open DeepTutor 双向联动（Markdown 镜像、AI 出题 CSV、stdio MCP Server 与权限网关）
./backend/.venv/bin/python scripts/test_deeptutor_integration.py
```

---

## 项目目录结构

```text
kotonote/
├── native/
│   ├── App/           # macOS 原生 AppKit + WKWebView 主壳、菜单栏状态与崩溃自愈
│   ├── Recorder/      # 独立 Swift 录音守护（65s 无锁环形缓冲 + CoreAudio Process Tap 系统内录/混录）
│   ├── Furigana/      # 离线 macOS CFStringTokenizer 日语振假名标注服务
│   ├── OCR/           # 离线 macOS Vision 中日文讲义与板书识别
│   └── QR/            # 离线 macOS CoreImage 二维码生成器
├── backend/
│   ├── app/
│   │   ├── segmenter.py         # 10ms 帧 120Hz 高通自适应底噪 VAD + 寻静切句
│   │   ├── asr_engine.py        # MLX Qwen3-ASR 干净定稿、防罗马音提示、回声重试与显存常驻
│   │   ├── llm_engine.py        # Antigravity CLI 增量常驻双池、Token 统计与账号额度读取
│   │   ├── proofread_guard.py   # 4 层日语教学安全护栏（含罗马音安全放行）
│   │   ├── furigana.py          # 中日混排振假名隔离引擎
│   │   ├── audio_store.py       # 跨分片零竞态音频读取、虚拟全课 WAV 流与 AAC 压缩
│   │   ├── storage.py           # WAL SQLite、防抖双逐字稿、覆盖区间表与时间轴事件
│   │   ├── recorder_supervisor.py # 录音进程托管与崩溃无缝接管
│   │   ├── session_manager.py   # 课程全生命周期、增量改写调度与事件广播
│   │   ├── deeptutor_bridge.py  # Open DeepTutor 四路同步、AI 日语出题与 MCP 一键注册
│   │   ├── mcp_server.py        # 零依赖 JSON-RPC 2.0 stdio MCP Server（6 个课堂反查工具）
│   │   └── server.py            # FastAPI + WebSocket + HTTP 206 流式回放 + 局域网安全网关
│   └── requirements.lock
├── frontend/          # 无构建纯原生 HTML/CSS/ES Module 界面（兼顾 macOS 桌面与 iPad 触控）
├── scripts/           # 打包脚本与端到端回归测试套件
├── tests/             # 录音可靠性、守护接管、关机保护等深度集成测试
└── docs/              # 完整技术方案与架构评审记录
```

## 数据存放位置

为避免 iCloud Drive 同步锁定 SQLite 数据库，所有本地课程数据默认保存在：
```text
~/Library/Application Support/KotoNote/sessions/YYYY-MM-DD_HHMMSS_<id>/
```
每个目录独立包含：
- `audio/part_0000.wav, ...` + `manifest.json`
- `session.db`（逐字稿、原文留底、事件、覆盖区间、疑难本、笔记、Token 统计）
- `transcript.md`（当前采用版逐字稿）与 `transcript_raw.md`（本地识别原文留底）
- `lookups.json`、`summary.md`、`handout.txt`、`snapshots/`

## License

[MIT](LICENSE)
