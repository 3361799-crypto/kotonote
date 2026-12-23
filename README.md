# KotoNote · 日语课实时转写与 AI 学习助手（macOS 桌面版）

专为连续 4 小时面授日语课（中日双语混讲）设计的原生 macOS 桌面应用。

## 快速启动
- **双击打开**：`build/KotoNote.app`（可拖至 `/Applications` 或 Dock 固定）。
- 首次启动时会自动申请 macOS 麦克风权限，并在后台预热本地 `Qwen3-ASR` 模型。
- **顶部菜单栏**：常驻显示当前录音计时、转写延迟，支持快捷置顶窗口或打开课程目录。

## 核心架构
1. **原生独立录音守护（`kotonote-recorder`）**：
   - 使用 macOS 原生 `AVAudioEngine` 录制 **16 kHz / 16-bit 单声道 WAV**（每小时约 115 MB，4 小时约 460 MB）。
   - 每 10 分钟自动切片落盘，前端刷新或转写进程重启时录音持续不中断；所有时间戳按音频采样数精确计算。
2. **本地优先实时转写（`mlx-qwen3-asr`）**：
   - 默认运行 Apple Silicon Metal GPU 加速的 `Qwen3-ASR-1.7B`（备有 `0.6B` 低延迟降级），内置轻量 VAD 静音过滤与中日混讲防语言锁死机制。
   - 同步支持在「模型设置」中切换阿里云百炼实时版、OpenAI GPT 或 Google Gemini 转写。
3. **划选文字带语境查 AI（冻结选区不跳动）**：
   - 鼠标在字幕区按下或向上翻看时，立即暂停跟随并冻结选区所在行（连实时浅色预览也可划选）。
   - 松开鼠标弹出「查词 & 标假名」「语法拆解」「结合上下文」「自由追问」；每行悬停亦提供「解这句 / 标假名 / 改错字」快捷按钮。
   - 提问先存入「本节疑难词句本」，自动携带前后各 4 句上下文并内置 ASR 错词纠偏，流式显示回答；后文出现后可一键「结合后文再解释」。
   - 点击任意时间戳（包括总结笔记里的 `[HH:MM:SS]`）可原地回听该处老师原声。
4. **分批课后笔记与课间阶段小结**：
   - 采用两阶段 Map-Reduce（每 30 分钟一块、保留 2 分钟重叠）融合完整逐字稿与疑难词句本，输出 5 大标准板块并支持断点续跑与一键导出 `.md`。

## 每节课本地存档目录
默认保存在 `~/Documents/KotoNote/sessions/YYYY-MM-DD_HHMMSS_<id>/`：
- `audio/part_0000.wav`, `part_0001.wav`, ... + `manifest.json`（停录后自动生成整段 `lecture_full.wav`）
- `session.db`（SQLite 完整逐句、草稿、疑难本与总结记录）
- `transcript.md`（带课内时间戳的完整逐字稿）
- `lookups.json`（本节疑难词句本）
- `summary.md`（课后日语学习笔记）

## 重新编译打包
```bash
/Users/yukio/.gemini/antigravity/scratch/kotonote/scripts/build_app.sh
```
