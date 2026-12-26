const IS_IPAD_MODE =
  window.__KOTONOTE_ROLE__ === "ipad" ||
  new URLSearchParams(window.location.search).get("mode") === "ipad" ||
  /iPad|iPhone|Android/i.test(navigator.userAgent);

if (IS_IPAD_MODE) {
  document.body.classList.add("ipad-mode");
}

const TOKEN =
  window.__KOTONOTE_TOKEN__ ||
  new URLSearchParams(window.location.search).get("token") ||
  "";

function authHeaders(extra = {}) {
  const h = { ...extra };
  if (TOKEN) h["X-KotoNote-Token"] = TOKEN;
  return h;
}

async function api(path, options = {}) {
  const opts = { ...options, headers: authHeaders(options.headers || {}) };
  if (opts.body && typeof opts.body === "object" && !(opts.body instanceof FormData)) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
  }
  const resp = await fetch(path, opts);
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try {
      const data = await resp.json();
      msg = data.detail || data.error || msg;
    } catch {}
    throw new Error(msg);
  }
  const ct = resp.headers.get("content-type") || "";
  if (ct.includes("application/json")) return resp.json();
  return resp.text();
}

function postNative(type, payload = {}) {
  try {
    if (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.kotonoteNative) {
      window.webkit.messageHandlers.kotonoteNative.postMessage({ type, ...payload });
      return true;
    }
  } catch {}
  return false;
}

function formatTs(sec) {
  const n = Math.max(0, Math.floor(Number(sec) || 0));
  const h = String(Math.floor(n / 3600)).padStart(2, "0");
  const m = String(Math.floor((n % 3600) / 60)).padStart(2, "0");
  const s = String(n % 60).padStart(2, "0");
  return `${h}:${m}:${s}`;
}

function parseTsToSec(tsStr) {
  const parts = String(tsStr).split(":").map(Number);
  if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
  if (parts.length === 2) return parts[0] * 60 + parts[1];
  return 0;
}

async function copyTextSafe(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {}
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand("copy");
    return true;
  } catch {
    return false;
  } finally {
    ta.remove();
  }
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

const LEGACY_ZH_BOUNDARY = new Set(
  "这那们么为个说讲给没还较换怎词语课页图师错误对应请举变简听读习练题复记笔录频网" +
  "击选择划结总归档传释义续业预书标让吗呢吧啥咱谁哪几虽经刚该发问进产机现样长头种" +
  "从时实动关开的了是把在和与要很都也就才叫到用有会能可每第件项字句"
);

function renderRubyHtml(rubyText, fallbackPlain) {
  const src = rubyText && String(rubyText).trim() ? String(rubyText) : String(fallbackPlain || "");
  if (!src) return "";
  // Match canonical `{漢字|かんじ}` first; also smartly handle legacy `漢字[かんじ]` from older sessions without swallowing preceding Chinese!
  const re = /\{([\u4E00-\u9FFF\u3400-\u4DBF々ヶ]+)\|([ぁ-ゖァ-ヶー]+)\}|([\u4E00-\u9FFF\u3400-\u4DBF々ヶ]+)\[([ぁ-ゖァ-ヶー]+)\]/g;
  let out = "";
  let lastIdx = 0;
  let m;
  while ((m = re.exec(src)) !== null) {
    if (m.index > lastIdx) {
      out += escapeHtml(src.slice(lastIdx, m.index));
    }
    if (m[1] && m[2]) {
      out += `<ruby>${escapeHtml(m[1])}<rt>${escapeHtml(m[2])}</rt></ruby>`;
    } else if (m[3] && m[4]) {
      // Legacy `run[kana]` safeguard: split off any leading Chinese words before the Japanese kanji
      const run = m[3];
      const kana = m[4];
      let cut = 0;
      for (let i = 0; i < run.length; i++) {
        if (LEGACY_ZH_BOUNDARY.has(run[i])) cut = i + 1;
      }
      let prefix = run.slice(0, cut);
      let base = run.slice(cut);
      if (!base) {
        prefix = run.slice(0, -1);
        base = run.slice(-1);
      }
      const maxK = kana.length <= 2 ? 1 : Math.min(4, Math.max(1, Math.ceil(kana.length / 2)));
      if (base.length > maxK) {
        prefix += base.slice(0, base.length - maxK);
        base = base.slice(base.length - maxK);
      }
      if (prefix) out += escapeHtml(prefix);
      out += `<ruby>${escapeHtml(base)}<rt>${escapeHtml(kana)}</rt></ruby>`;
    }
    lastIdx = re.lastIndex;
  }
  if (lastIdx < src.length) {
    out += escapeHtml(src.slice(lastIdx));
  }
  return out;
}

// Lightweight offline Markdown renderer with table + clickable [HH:MM:SS] support
function renderMarkdown(md) {
  if (!md) return "";
  const lines = String(md).replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let inList = null;
  let inTable = false;
  let tableRows = [];

  const flushList = () => {
    if (inList) {
      out.push(`</${inList}>`);
      inList = null;
    }
  };

  const formatInline = (text) => {
    let s = escapeHtml(text);
    s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\*([^*]+)\*/g, "<em>$1</em>");
    // Turn [01:12:10] or 01:12:10 into clickable audio jump buttons
    s = s.replace(/\[(\d{2}:\d{2}:\d{2})\]/g, (_, ts) => {
      return `<button class="md-ts-link" data-ts="${ts}" title="点击回听此时间原声">▶ ${ts}</button>`;
    });
    return s;
  };

  const flushTable = () => {
    if (!inTable || tableRows.length === 0) return;
    let html = "<table><thead><tr>";
    const headers = tableRows[0];
    headers.forEach((h) => {
      html += `<th>${formatInline(h)}</th>`;
    });
    html += "</tr></thead><tbody>";
    for (let i = 1; i < tableRows.length; i++) {
      html += "<tr>";
      tableRows[i].forEach((cell) => {
        html += `<td>${formatInline(cell)}</td>`;
      });
      html += "</tr>";
    }
    html += "</tbody></table>";
    out.push(html);
    inTable = false;
    tableRows = [];
  };

  for (let i = 0; i < lines.length; i++) {
    const raw = lines[i];
    const trimmed = raw.trim();

    if (trimmed.startsWith("|") && trimmed.endsWith("|")) {
      flushList();
      const cells = trimmed
        .slice(1, -1)
        .split("|")
        .map((c) => c.trim());
      if (cells.every((c) => /^:?-{2,}:?$/.test(c))) {
        inTable = true;
        continue;
      }
      inTable = true;
      tableRows.push(cells);
      continue;
    } else if (inTable) {
      flushTable();
    }

    if (!trimmed) {
      flushList();
      continue;
    }

    const hMatch = trimmed.match(/^(#{1,3})\s+(.*)$/);
    if (hMatch) {
      flushList();
      const lvl = hMatch[1].length;
      out.push(`<h${lvl}>${formatInline(hMatch[2])}</h${lvl}>`);
      continue;
    }

    if (trimmed.startsWith(">")) {
      flushList();
      out.push(`<blockquote>${formatInline(trimmed.replace(/^>\s?/, ""))}</blockquote>`);
      continue;
    }

    const ulMatch = trimmed.match(/^[-*•]\s+(.*)$/);
    if (ulMatch) {
      if (inList !== "ul") {
        flushList();
        inList = "ul";
        out.push("<ul>");
      }
      out.push(`<li>${formatInline(ulMatch[1])}</li>`);
      continue;
    }

    const olMatch = trimmed.match(/^\d+\.\s+(.*)$/);
    if (olMatch) {
      if (inList !== "ol") {
        flushList();
        inList = "ol";
        out.push("<ol>");
      }
      out.push(`<li>${formatInline(olMatch[1])}</li>`);
      continue;
    }

    flushList();
    out.push(`<p>${formatInline(trimmed)}</p>`);
  }

  flushTable();
  flushList();
  return out.join("\n");
}

// --- Application State ---
const MAX_VISIBLE_DOM = 260;

const state = {
  session: null,
  recording: false,
  segments: [],
  events: [],
  renderStartIndex: 0,
  audioLoadedSessionId: null,
  pendingAudioSeekSec: null,
  audioRate: 1.0,
  draft: null,
  lookups: [],
  activeLookupId: null,
  summaries: [],
  activeSummary: null,
  settings: null,
  keychainStatus: {},
  devices: [],
  audioApps: [],
  captureSource: "mic",
  // Selection freeze & scroll follow state
  autoFollow: true,
  isMouseSelecting: false,
  isButtonPressing: false,
  selectionFrozen: false,
  pendingSegments: [],
  pendingUpdatedIds: new Set(),
  pendingDraft: null,
  pendingNewCount: 0,
  // Current popup selection snapshot
  selectionSnapshot: null,
  searchQuery: "",
  alwaysOnTop: false,
  playbackHeadphoneConfirmed: false,
  currentHandoutTerms: [],
  showFurigana: true,
  proofreadStatus: null,
  aiUsage: null,
  lastQuotaData: null,
  reproofreadingIds: new Set(),
  expandedConflictIds: new Set(),
  lastPendingJumpIdx: -1,
  lastSeq: 0,
  epoch: "",
  ws: null,
  lastWsMessageTs: 0,
  lastMenuSyncTs: 0,
};

// DOM references
const el = {
  sessionTitle: document.getElementById("session-title-badge"),
  recDot: document.getElementById("rec-dot"),
  recSourceBadge: document.getElementById("rec-source-badge"),
  recTimer: document.getElementById("rec-timer"),
  levelBar: document.getElementById("level-bar"),
  recSaved: document.getElementById("rec-saved"),
  asrDot: document.getElementById("asr-dot"),
  asrLabel: document.getElementById("asr-label"),
  asrLag: document.getElementById("asr-lag"),
  asrGap: document.getElementById("asr-gap"),
  statusAiLabel: document.getElementById("status-ai-label"),
  btnUsagePanel: document.getElementById("btn-usage-panel"),
  statusTokenText: document.getElementById("status-token-text"),
  diskFree: document.getElementById("disk-free"),
  btnStopOnly: document.getElementById("btn-stop-only"),
  btnStartStop: document.getElementById("btn-start-stop"),
  btnToggleFurigana: document.getElementById("btn-toggle-furigana"),
  btnCheckpoint: document.getElementById("btn-checkpoint"),
  btnArchiveGdrive: document.getElementById("btn-archive-gdrive"),
  btnPin: document.getElementById("btn-pin"),
  btnFinder: document.getElementById("btn-finder"),
  btnSettings: document.getElementById("btn-settings"),
  btnSessions: document.getElementById("btn-sessions"),
  alertBanner: document.getElementById("alert-banner"),
  alertText: document.getElementById("alert-text"),
  alertDismiss: document.getElementById("alert-dismiss"),
  transcriptScroll: document.getElementById("transcript-scroll"),
  transcriptList: document.getElementById("transcript-list"),
  transcriptEmpty: document.getElementById("transcript-empty"),
  transcriptCount: document.getElementById("transcript-count"),
  freezeBadge: document.getElementById("freeze-badge"),
  loadOlderWrap: document.getElementById("load-older-wrap"),
  btnLoadOlder: document.getElementById("btn-load-older"),
  draftRow: document.getElementById("draft-row"),
  draftTsText: document.getElementById("draft-ts-text"),
  draftText: document.getElementById("draft-text"),
  btnBackLive: document.getElementById("btn-back-live"),
  pendingNewCount: document.getElementById("pending-new-count"),
  searchInput: document.getElementById("search-input"),
  audioBar: document.getElementById("audio-bar"),
  audioBarLabel: document.getElementById("audio-bar-label"),
  audioPlayer: document.getElementById("audio-player"),
  btnAudioRate: document.getElementById("btn-audio-rate"),
  btnCloseAudio: document.getElementById("btn-close-audio"),
  popover: document.getElementById("selection-popover"),
  popoverAskRow: document.getElementById("popover-ask-row"),
  popoverAskInput: document.getElementById("popover-ask-input"),
  popoverAskSend: document.getElementById("popover-ask-send"),
  // Right pane
  lookupCountBadge: document.getElementById("lookup-count-badge"),
  aiEmpty: document.getElementById("ai-empty"),
  aiDetail: document.getElementById("ai-detail"),
  aiTsBtn: document.getElementById("ai-ts-btn"),
  aiActionTag: document.getElementById("ai-action-tag"),
  aiModelTag: document.getElementById("ai-model-tag"),
  aiStatusTag: document.getElementById("ai-status-tag"),
  aiSelectedText: document.getElementById("ai-selected-text"),
  aiSentenceText: document.getElementById("ai-sentence-text"),
  btnEditLookupSent: document.getElementById("btn-edit-lookup-sent"),
  aiEditBox: document.getElementById("ai-edit-box"),
  aiEditInput: document.getElementById("ai-edit-input"),
  btnSaveReask: document.getElementById("btn-save-reask"),
  btnCancelReask: document.getElementById("btn-cancel-reask"),
  aiAnswerMd: document.getElementById("ai-answer-md"),
  btnReexplainAfter: document.getElementById("btn-reexplain-after"),
  btnCopyAnswer: document.getElementById("btn-copy-answer"),
  lookupsEmpty: document.getElementById("lookups-empty"),
  lookupsList: document.getElementById("lookups-list"),
  btnGenFinal: document.getElementById("btn-gen-final-summary"),
  btnGenCheckpoint: document.getElementById("btn-gen-checkpoint-summary"),
  btnCopySummary: document.getElementById("btn-copy-summary"),
  btnDownloadSummary: document.getElementById("btn-download-summary"),
  summaryProgress: document.getElementById("summary-progress"),
  summaryEmpty: document.getElementById("summary-empty"),
  summaryBody: document.getElementById("summary-body"),
  // Modals
  sessionsModal: document.getElementById("sessions-modal"),
  sessionsList: document.getElementById("sessions-list"),
  settingsModal: document.getElementById("settings-modal"),
};

function showAlert(msg) {
  el.alertText.textContent = msg;
  el.alertBanner.classList.remove("hidden");
}

function hideAlert() {
  el.alertBanner.classList.add("hidden");
}

function switchTab(tabName) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tabName}`);
  });
  if (tabName === "deeptutor") {
    refreshDeepTutorEmbed(false);
  }
}

// --- Transcript Rendering & Windowed DOM (Supports 4+ Hours Smoothly) ---

function createSegmentNode(seg) {
  const row = document.createElement("div");
  row.className = "segment-row";
  row.dataset.segId = String(seg.id);
  row.dataset.startSec = String(seg.start_sec || 0);

  const displayText = seg.edited_text || seg.text || "";
  const isEdited = Boolean(seg.edited_text && seg.edited_text !== seg.text);
  const isBackfilled = seg.status === "backfilled";
  const isRefined = seg.status === "refined";
  const isSnapshot = Boolean(seg.image_relpath);
  const isConflict = seg.status === "refine_conflict" && Boolean(seg.refined_candidate);
  const isReproof = state.reproofreadingIds.has(seg.id);
  const isBusy = isReproof || Boolean(state.proofreadStatus?.in_flight_ids?.includes(seg.id));
  if (isReproof) row.classList.add("seg-busy");
  const rawTitle = seg.raw_text && seg.raw_text !== displayText ? `识别原文：${seg.raw_text}` : "";
  const rubySource = !isEdited && seg.ruby_text ? seg.ruby_text : (seg.ruby_text || displayText);

  let statusDotHtml = "";
  if (isConflict) {
    const tip = seg.refine_reason ? `待确认：${seg.refine_reason}` : "有改写建议待确认";
    statusDotHtml = `<span class="seg-status-dot dot-pending" title="${escapeHtml(tip)}"></span>`;
  } else if (isRefined) {
    statusDotHtml = `<button class="seg-status-dot btn-quick-revert-tip" title="${escapeHtml(rawTitle || "已由反重力实时纠正（点右侧「看原文」可还原）")}">✨</button>`;
  } else if (isBusy) {
    statusDotHtml = `<span class="seg-status-dot dot-busy" title="反重力实时校对与注音中…">⏱</span>`;
  }

  let snapHtml = "";
  if (isSnapshot && state.session) {
    const fname = seg.image_relpath.split("/").pop();
    const qs = TOKEN ? `?token=${encodeURIComponent(TOKEN)}` : "";
    const imgUrl = `/api/sessions/${state.session.id}/snapshots/${encodeURIComponent(fname)}${qs}`;
    snapHtml = `
      <div class="snapshot-card">
        <img class="snapshot-thumb" src="${imgUrl}" alt="板书截图" />
        <div class="snapshot-info">
          <div class="snapshot-badge">📷 板书 / PPT 截图（已离线 OCR 提取热词）</div>
          <div class="seg-text">${renderRubyHtml(rubySource, displayText)}</div>
        </div>
      </div>
    `;
  }

  row.innerHTML = `
    <div class="seg-ts-col">
      <button class="ts-btn mono" title="点击回听此处原声">${formatTs(seg.start_sec)}</button>
      ${statusDotHtml}
    </div>
    <div class="seg-body">
      ${isSnapshot ? snapHtml : `<div class="seg-text" ${rawTitle ? `title="${escapeHtml(rawTitle)}"` : ""}></div>`}
      ${
        isConflict
          ? `<div class="refine-conflict-box">
               <div class="refine-conflict-head">
                 <span class="refine-conflict-label">🟠 建议纠正</span>
                 <span class="refine-conflict-reason">${escapeHtml(seg.refine_reason || "请核对后采纳")}</span>
               </div>
               <div class="conflict-cand seg-text"></div>
               <div class="refine-conflict-actions">
                 <button class="primary-btn small btn-accept-refine">采纳建议</button>
                 <button class="ghost-btn small btn-keep-raw">保留原句</button>
                 <button class="text-btn small btn-reproofread-refine" ${isReproof ? "disabled" : ""} title="结合最新后文再让反重力重新修改一次">${isReproof ? "🔄 改写中…" : "🔄 再改一次"}</button>
               </div>
             </div>`
          : ""
      }
      <div class="seg-meta-row">
        <div class="seg-tags">
          ${isEdited ? "<span>已校对</span>" : ""}
          ${isRefined ? `<span title="${escapeHtml(rawTitle)}">✨ 已纠正</span>` : ""}
          ${isConflict ? `<span style="color:#b45309">🟠 待确认</span>` : ""}
          ${isBackfilled ? "<span>补转完成</span>" : ""}
        </div>
        <div class="seg-quick-actions">
          <button class="seg-quick-btn" data-quick="sentence">解这句</button>
          <button class="seg-quick-btn" data-quick="vocab">标假名</button>
          ${!isSnapshot ? `<button class="seg-quick-btn" data-quick="reproofread" ${isReproof ? "disabled" : ""} title="带更完整前后文提交反重力重新纠错与注音">${isReproof ? "🔄 改写中…" : "🔄 重改"}</button>` : ""}
          ${!isSnapshot ? `<button class="seg-quick-btn" data-quick="merge-prev" title="将本句合并到上一句末尾">⤴ 合并上句</button>` : ""}
          ${!isSnapshot && displayText.length >= 4 ? `<button class="seg-quick-btn" data-quick="split" title="在指定位置把本句拆分为两句">✂️ 拆分</button>` : ""}
          ${!isSnapshot ? `<button class="seg-quick-btn" data-quick="edit">改错字</button>` : ""}
          ${isRefined && seg.raw_text ? `<button class="seg-quick-btn" data-quick="revert">看原文</button>` : ""}
        </div>
      </div>
    </div>
  `;
  if (!isSnapshot) {
    row.querySelector(".seg-text").innerHTML = renderRubyHtml(rubySource, displayText);
  } else {
    const thumb = row.querySelector(".snapshot-thumb");
    if (thumb) {
      thumb.addEventListener("click", () => {
        document.getElementById("lightbox-img").src = thumb.src;
        document.getElementById("lightbox-caption").textContent = `板书截图 · ${formatTs(seg.start_sec)}`;
        document.getElementById("image-lightbox").classList.remove("hidden");
      });
    }
  }
  if (isConflict) {
    const candEl = row.querySelector(".conflict-cand");
    candEl.innerHTML = renderRubyHtml(seg.refined_ruby_candidate, seg.refined_candidate);
    row.querySelector(".btn-accept-refine").addEventListener("click", (e) => {
      e.stopPropagation();
      resolveRefine(seg.id, "accept", e.currentTarget);
    });
    row.querySelector(".btn-keep-raw").addEventListener("click", (e) => {
      e.stopPropagation();
      resolveRefine(seg.id, "dismiss", e.currentTarget);
    });
    row.querySelector(".btn-reproofread-refine")?.addEventListener("click", (e) => {
      e.stopPropagation();
      reproofreadSegment(seg.id, e.currentTarget);
    });
  }

  row.querySelector(".ts-btn").addEventListener("click", () => {
    playAudioAt(seg.start_sec);
  });

  row.querySelectorAll(".seg-quick-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const act = btn.dataset.quick;
      const curText = seg.edited_text || seg.text || "";
      if (act === "edit") {
        startInlineSegmentEdit(row, seg);
      } else if (act === "reproofread") {
        reproofreadSegment(seg.id, btn);
      } else if (act === "merge-prev") {
        mergeSegmentWithPrev(seg.id);
      } else if (act === "split") {
        startInlineSegmentSplit(row, seg);
      } else if (act === "revert") {
        resolveRefine(seg.id, "revert");
      } else {
        triggerLookup({
          segment_id: seg.id,
          timestamp_sec: seg.start_sec,
          selected_text: curText,
          sentence_text: curText,
          action: act,
          question: "",
        });
      }
    });
  });

  return row;
}

async function resolveRefine(segId, action, btnEl = null) {
  if (!state.session) return;
  const row = el.transcriptList.querySelector(`.segment-row[data-seg-id="${segId}"]`);
  const actionBtns = row ? Array.from(row.querySelectorAll(".refine-conflict-actions button")) : [];
  const oldLabel = btnEl ? btnEl.textContent : "";
  actionBtns.forEach((b) => (b.disabled = true));
  if (btnEl) {
    btnEl.textContent = action === "accept" ? "采纳中…" : action === "dismiss" ? "处理中…" : oldLabel;
  }
  try {
    const updated = await api(`/api/sessions/${state.session.id}/segments/${segId}/refine-action`, {
      method: "POST",
      body: { action },
    });
    state.reproofreadingIds.delete(segId);
    applySegmentUpdate(updated, true);
  } catch (err) {
    actionBtns.forEach((b) => {
      if (b.isConnected) b.disabled = false;
    });
    if (btnEl && btnEl.isConnected) btnEl.textContent = oldLabel;
    showAlert(`操作失败：${err.message}`);
  }
}

function syncRowBusyState(segId) {
  const row = el.transcriptList.querySelector(`.segment-row[data-seg-id="${segId}"]`);
  if (!row) return;
  const seg = state.segments.find((s) => s.id === segId);
  const isReproof = state.reproofreadingIds.has(segId);
  const isBusy = isReproof || Boolean(state.proofreadStatus?.in_flight_ids?.includes(segId));

  row.classList.toggle("seg-busy", isReproof);
  const quickBtn = row.querySelector('.seg-quick-btn[data-quick="reproofread"]');
  if (quickBtn) {
    quickBtn.disabled = isReproof;
    quickBtn.textContent = isReproof ? "🔄 改写中…" : "🔄 重改";
  }
  const conflictBtn = row.querySelector(".btn-reproofread-refine");
  if (conflictBtn) {
    conflictBtn.disabled = isReproof;
    conflictBtn.textContent = isReproof ? "🔄 改写中…" : "🔄 再改一次";
  }

  // Update only the left ⏱ indicator in place without destroying row DOM or hover state
  const tsCol = row.querySelector(".seg-ts-col");
  if (!tsCol || !seg) return;
  const hasFixedDot = seg.status === "refine_conflict" || seg.status === "refined";
  const existingBusyDot = tsCol.querySelector(".seg-status-dot.dot-busy");
  if (isBusy && !hasFixedDot) {
    if (!existingBusyDot) {
      const dot = document.createElement("span");
      dot.className = "seg-status-dot dot-busy";
      dot.title = "反重力实时校对与注音中…";
      dot.textContent = "⏱";
      tsCol.appendChild(dot);
    }
  } else if (existingBusyDot) {
    existingBusyDot.remove();
  }
}

async function reproofreadSegment(segId) {
  if (!state.session) return;
  if (state.reproofreadingIds.has(segId)) return;
  state.reproofreadingIds.add(segId);
  syncRowBusyState(segId);
  try {
    const res = await api(`/api/sessions/${state.session.id}/segments/${segId}/reproofread`, {
      method: "POST",
      body: { hint: "" },
    });
    state.reproofreadingIds.delete(segId);
    if (res.segment) {
      applySegmentUpdate(res.segment, true);
    } else {
      syncRowBusyState(segId);
    }
    if (!res.changed && !res.skipped_due_to_user_action) {
      showAlert("反重力结合完整前后文复核后认为该句基本准确（已同步刷新注音）；如需精准修改可点「改错字」。");
    }
  } catch (err) {
    state.reproofreadingIds.delete(segId);
    syncRowBusyState(segId);
    showAlert(`重新改写失败：${err.message}`);
  }
}

async function mergeSegmentWithPrev(segId) {
  if (!state.session) return;
  try {
    const res = await api(`/api/sessions/${state.session.id}/segments/${segId}/merge-prev`, {
      method: "POST",
    });
    applySegmentMerged(res.kept, res.removed_id, true);
  } catch (err) {
    showAlert(`合并失败：${err.message}`);
  }
}

function defaultSplitPos(txt) {
  const n = txt.length;
  const mid = Math.floor(n / 2);
  let best = -1;
  let bestDist = 9999;
  for (let i = 2; i < n - 1; i++) {
    if ("。！？!?，,、；; ".includes(txt[i - 1])) {
      const d = Math.abs(i - mid);
      if (d < bestDist) {
        bestDist = d;
        best = i;
      }
    }
  }
  return best > 0 ? best : Math.max(1, mid);
}

function startInlineSegmentSplit(row, seg) {
  const existing = row.querySelector(".inline-split-box");
  if (existing) {
    existing.remove();
    return;
  }
  const textEl = row.querySelector(".seg-text");
  const curText = (seg.edited_text || seg.text || "").trim();
  if (curText.length < 2) return;

  const box = document.createElement("div");
  box.className = "inline-split-box";
  box.innerHTML = `
    <div class="inline-split-hint">✂️ 点击文本框内想断开的位置（或用方向键移动光标），实时预览上下两句：</div>
    <input type="text" class="inline-split-input" value="${escapeHtml(curText)}" />
    <div class="inline-split-preview">
      <div><span class="split-tag">上句</span> <span class="split-left"></span></div>
      <div><span class="split-tag">下句</span> <span class="split-right"></span></div>
    </div>
    <div class="inline-split-actions">
      <button class="primary-btn small btn-confirm-split">断开成两句</button>
      <button class="ghost-btn small btn-cancel-split">取消</button>
    </div>
  `;
  textEl.after(box);

  const input = box.querySelector(".inline-split-input");
  const leftEl = box.querySelector(".split-left");
  const rightEl = box.querySelector(".split-right");
  const confirmBtn = box.querySelector(".btn-confirm-split");
  let splitIdx = defaultSplitPos(curText);

  const updatePreview = () => {
    const val = input.value;
    // Allow user to type '|' directly or simply place cursor at split point
    const pipeIdx = val.indexOf("|");
    if (pipeIdx > 0 && pipeIdx < val.length - 1) {
      splitIdx = pipeIdx;
      const cleanLeft = val.slice(0, pipeIdx).trim();
      const cleanRight = val.slice(pipeIdx + 1).trim();
      leftEl.textContent = cleanLeft;
      rightEl.textContent = cleanRight;
      confirmBtn.disabled = !(cleanLeft && cleanRight);
      return;
    }
    const pos = input.selectionStart != null ? input.selectionStart : splitIdx;
    splitIdx = pos;
    const l = curText.slice(0, pos).trim();
    const r = curText.slice(pos).trim();
    leftEl.textContent = l || "（请把光标移到句子中间）";
    rightEl.textContent = r || "（请把光标移到句子中间）";
    confirmBtn.disabled = !(l && r);
  };

  input.focus();
  input.setSelectionRange(splitIdx, splitIdx);
  updatePreview();

  input.addEventListener("click", updatePreview);
  input.addEventListener("keyup", updatePreview);
  input.addEventListener("input", updatePreview);
  input.addEventListener("select", updatePreview);

  const cleanup = () => box.remove();
  box.querySelector(".btn-cancel-split").addEventListener("click", cleanup);

  const submitSplit = async () => {
    if (!state.session) return cleanup();
    let idx = splitIdx;
    const pipeIdx = input.value.indexOf("|");
    if (pipeIdx > 0 && pipeIdx < input.value.length - 1) {
      idx = pipeIdx;
    }
    if (idx <= 0 || idx >= curText.length) return;
    confirmBtn.disabled = true;
    try {
      const res = await api(`/api/sessions/${state.session.id}/segments/${seg.id}/split`, {
        method: "POST",
        body: { split_index: idx },
      });
      cleanup();
      applySegmentSplit(res.original_id, res.segments, true);
    } catch (err) {
      showAlert(`拆分失败：${err.message}`);
      confirmBtn.disabled = false;
    }
  };

  confirmBtn.addEventListener("click", submitSplit);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      submitSplit();
    } else if (e.key === "Escape") {
      cleanup();
    }
  });
}

function startInlineSegmentEdit(row, seg) {
  const textEl = row.querySelector(".seg-text");
  const curText = seg.edited_text || seg.text || "";
  const box = document.createElement("div");
  box.className = "inline-edit-box";
  box.innerHTML = `
    <input type="text" value="${escapeHtml(curText)}" />
    <button class="primary-btn small">保存</button>
    <button class="ghost-btn small">取消</button>
  `;
  textEl.classList.add("hidden");
  textEl.after(box);
  const input = box.querySelector("input");
  input.focus();

  const cleanup = () => {
    box.remove();
    textEl.classList.remove("hidden");
  };

  box.querySelector(".ghost-btn").addEventListener("click", cleanup);
  box.querySelector(".primary-btn").addEventListener("click", async () => {
    const val = input.value.trim();
    if (!val || !state.session) return cleanup();
    try {
      const updated = await api(`/api/sessions/${state.session.id}/segments/${seg.id}`, {
        method: "PATCH",
        body: { edited_text: val },
      });
      seg.edited_text = updated.edited_text;
      seg.ruby_text = updated.ruby_text;
      seg.version = updated.version;
      textEl.innerHTML = renderRubyHtml(updated.ruby_text, updated.edited_text || updated.text);
    } catch (err) {
      showAlert(`修改失败：${err.message}`);
    } finally {
      cleanup();
    }
  });
}

function getFilteredSegments() {
  const q = state.searchQuery.trim().toLowerCase();
  if (!q) return state.segments;
  return state.segments.filter((s) => (s.edited_text || s.text || "").toLowerCase().includes(q));
}

function createEventNode(ev) {
  const row = document.createElement("div");
  row.className = `timeline-event-row kind-${escapeHtml(ev.kind || "info")}`;
  row.dataset.eventId = String(ev.id || "");
  row.dataset.atSec = String(ev.at_sec || 0);
  row.innerHTML = `<span class="timeline-event-pill"><span class="mono">${formatTs(ev.at_sec || 0)}</span><span>${escapeHtml(ev.text || "")}</span></span>`;
  return row;
}

function renderTranscriptFull(scrollToBottom = false) {
  const list = getFilteredSegments();
  el.transcriptCount.textContent = `${state.segments.length} 句`;
  el.transcriptEmpty.classList.toggle("hidden", state.segments.length > 0 || Boolean(state.draft?.text));

  if (state.searchQuery.trim()) {
    state.renderStartIndex = 0;
  } else {
    state.renderStartIndex = Math.max(0, list.length - MAX_VISIBLE_DOM);
  }

  el.loadOlderWrap.classList.toggle("hidden", state.renderStartIndex <= 0);
  el.transcriptList.innerHTML = "";

  const frag = document.createDocumentFragment();
  const visibleEvents = state.searchQuery.trim()
    ? []
    : (state.events || []).slice().sort((a, b) => (a.at_sec || 0) - (b.at_sec || 0));
  const minVisibleSec =
    state.renderStartIndex > 0 && list[state.renderStartIndex]
      ? Number(list[state.renderStartIndex].start_sec || 0)
      : -1;
  let evIdx = 0;
  while (evIdx < visibleEvents.length && Number(visibleEvents[evIdx].at_sec || 0) < minVisibleSec) {
    evIdx += 1;
  }

  for (let i = state.renderStartIndex; i < list.length; i++) {
    const seg = list[i];
    const segSec = Number(seg.start_sec || 0);
    while (evIdx < visibleEvents.length && Number(visibleEvents[evIdx].at_sec || 0) <= segSec) {
      frag.appendChild(createEventNode(visibleEvents[evIdx]));
      evIdx += 1;
    }
    frag.appendChild(createSegmentNode(seg));
  }
  while (evIdx < visibleEvents.length) {
    frag.appendChild(createEventNode(visibleEvents[evIdx]));
    evIdx += 1;
  }
  el.transcriptList.appendChild(frag);
  renderDraftDom();

  if (scrollToBottom && state.autoFollow && !state.selectionFrozen) {
    el.transcriptScroll.scrollTop = el.transcriptScroll.scrollHeight;
  }
}

function appendSegmentLive(seg) {
  // Deduplicate by id in case WebSocket replayed recent events after reconnect
  if (state.segments.some((s) => s.id === seg.id)) {
    applySegmentUpdate(seg);
    return;
  }
  state.segments.push(seg);
  el.transcriptCount.textContent = `${state.segments.length} 句`;
  el.transcriptEmpty.classList.add("hidden");

  // If user is selecting text, pressing a row button, or froze selection, queue DOM update to guarantee zero jump
  if (state.selectionFrozen || state.isMouseSelecting || state.isButtonPressing) {
    state.pendingSegments.push(seg);
    state.pendingNewCount += 1;
    updateBackLiveButton();
    return;
  }

  if (state.searchQuery.trim()) {
    if ((seg.edited_text || seg.text || "").toLowerCase().includes(state.searchQuery.trim().toLowerCase())) {
      el.transcriptList.appendChild(createSegmentNode(seg));
    }
    return;
  }

  el.transcriptList.appendChild(createSegmentNode(seg));
  // Trim top DOM nodes only when auto-following so 4-hour sessions stay light
  if (state.autoFollow && el.transcriptList.children.length > MAX_VISIBLE_DOM) {
    while (el.transcriptList.children.length > MAX_VISIBLE_DOM) {
      el.transcriptList.firstElementChild.remove();
      state.renderStartIndex += 1;
    }
    el.loadOlderWrap.classList.toggle("hidden", state.renderStartIndex <= 0);
  }

  if (state.autoFollow) {
    el.transcriptScroll.scrollTop = el.transcriptScroll.scrollHeight;
  } else {
    state.pendingNewCount += 1;
    updateBackLiveButton();
  }
}

function updateDraftLive(draft) {
  state.draft = draft;
  if (state.selectionFrozen || state.isMouseSelecting || state.isButtonPressing) {
    state.pendingDraft = draft;
    return;
  }
  renderDraftDom();
  if (state.autoFollow) {
    el.transcriptScroll.scrollTop = el.transcriptScroll.scrollHeight;
  }
}

function renderDraftDom() {
  const d = state.draft;
  if (!d || !d.text || !d.text.trim()) {
    el.draftRow.classList.add("hidden");
    return;
  }
  el.transcriptEmpty.classList.add("hidden");
  el.draftRow.classList.remove("hidden");
  el.draftTsText.textContent = formatTs(d.start_sec || 0);
  el.draftRow.dataset.startSec = String(d.start_sec || 0);
  el.draftText.innerHTML = renderRubyHtml(d.ruby_text, d.text);
}

function flushFrozenQueue() {
  if (state.pendingUpdatedIds.size > 0) {
    const ids = Array.from(state.pendingUpdatedIds);
    state.pendingUpdatedIds.clear();
    for (const sid of ids) {
      const seg = state.segments.find((s) => s.id === sid);
      if (seg) applySegmentUpdate(seg, true);
    }
  }
  if (state.pendingSegments.length > 0) {
    const queued = state.pendingSegments.splice(0);
    for (const seg of queued) {
      if (!state.searchQuery.trim() || (seg.edited_text || seg.text || "").toLowerCase().includes(state.searchQuery.trim().toLowerCase())) {
        el.transcriptList.appendChild(createSegmentNode(seg));
      }
    }
  }
  if (state.pendingDraft !== null) {
    state.draft = state.pendingDraft;
    state.pendingDraft = null;
    renderDraftDom();
  }
  if (state.autoFollow) {
    while (el.transcriptList.children.length > MAX_VISIBLE_DOM) {
      el.transcriptList.firstElementChild.remove();
      state.renderStartIndex += 1;
    }
    el.loadOlderWrap.classList.toggle("hidden", state.renderStartIndex <= 0);
    el.transcriptScroll.scrollTop = el.transcriptScroll.scrollHeight;
    state.pendingNewCount = 0;
  }
  updateBackLiveButton();
}

function setSelectionFrozen(frozen) {
  if (state.selectionFrozen === frozen) return;
  state.selectionFrozen = frozen;
  el.freezeBadge.classList.toggle("hidden", !frozen && state.autoFollow);
  if (!frozen) {
    flushFrozenQueue();
  }
}

function updateBackLiveButton() {
  const show = !state.autoFollow || state.selectionFrozen || state.pendingNewCount > 0;
  el.btnBackLive.classList.toggle("hidden", !show);
  el.freezeBadge.classList.toggle("hidden", state.autoFollow && !state.selectionFrozen);
  el.pendingNewCount.textContent = state.pendingNewCount > 0 ? `(+${state.pendingNewCount})` : "";
}

// --- Scroll & Selection Freeze Listeners ---

el.transcriptScroll.addEventListener("scroll", () => {
  const sc = el.transcriptScroll;
  const distFromBottom = sc.scrollHeight - sc.scrollTop - sc.clientHeight;
  const atBottom = distFromBottom < 48;
  if (!atBottom && state.autoFollow) {
    state.autoFollow = false;
    updateBackLiveButton();
  } else if (atBottom && !state.autoFollow && !state.selectionFrozen) {
    state.autoFollow = true;
    state.pendingNewCount = 0;
    updateBackLiveButton();
  }
});

el.transcriptScroll.addEventListener("mousedown", (ev) => {
  // Pause DOM shifts/auto-scroll while clicking a row button so the button never shifts away before mouseup/click!
  if (ev.target && ev.target.closest && ev.target.closest("button, input, a, .refine-conflict-actions, .seg-quick-actions")) {
    state.isButtonPressing = true;
    return;
  }
  state.isMouseSelecting = true;
  setSelectionFrozen(true);
});

document.addEventListener("mouseup", (ev) => {
  if (state.isButtonPressing) {
    state.isButtonPressing = false;
    // Wait until after the synchronous click handler finishes, then flush any queued live updates
    setTimeout(() => {
      if (!state.isButtonPressing && !state.selectionFrozen && !state.isMouseSelecting) {
        flushFrozenQueue();
      }
    }, 60);
  }
  if (!state.isMouseSelecting) return;
  state.isMouseSelecting = false;
  // Wait a tick for browser selection range to settle
  setTimeout(() => handleSelectionEnd(ev), 10);
});

window.addEventListener("blur", () => {
  if (state.isButtonPressing) {
    state.isButtonPressing = false;
    if (!state.selectionFrozen && !state.isMouseSelecting) flushFrozenQueue();
  }
});

// Touch / Apple Pencil selection support for iPad Safari
let touchSelTimer = null;
el.transcriptScroll.addEventListener("touchstart", () => {
  if (touchSelTimer) clearTimeout(touchSelTimer);
}, { passive: true });

document.addEventListener("selectionchange", () => {
  if (!IS_IPAD_MODE && state.isMouseSelecting) return;
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || !sel.toString().trim()) return;
  let node = sel.anchorNode;
  if (node && node.nodeType === Node.TEXT_NODE) node = node.parentElement;
  if (!node || !el.transcriptScroll.contains(node)) return;
  setSelectionFrozen(true);
  if (touchSelTimer) clearTimeout(touchSelTimer);
  touchSelTimer = setTimeout(() => handleSelectionEnd(), 240);
});

document.addEventListener("mousedown", (ev) => {
  if (!el.popover.contains(ev.target) && !el.transcriptScroll.contains(ev.target)) {
    hideSelectionPopover();
    setSelectionFrozen(false);
  }
});

function getPlainSelectionText(sel) {
  if (!sel || sel.rangeCount === 0) return "";
  const frag = sel.getRangeAt(0).cloneContents();
  frag.querySelectorAll("rt, rp").forEach((n) => n.remove());
  return (frag.textContent || "").trim();
}

el.transcriptScroll.addEventListener("copy", (ev) => {
  const sel = window.getSelection();
  const clean = getPlainSelectionText(sel);
  if (clean && ev.clipboardData) {
    ev.clipboardData.setData("text/plain", clean);
    ev.preventDefault();
  }
});

function handleSelectionEnd() {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed) {
    hideSelectionPopover();
    setSelectionFrozen(false);
    return;
  }
  const selectedText = getPlainSelectionText(sel);
  if (!selectedText) {
    hideSelectionPopover();
    setSelectionFrozen(false);
    return;
  }

  let anchorNode = sel.anchorNode;
  if (anchorNode && anchorNode.nodeType === Node.TEXT_NODE) {
    anchorNode = anchorNode.parentElement;
  }
  const segRow = anchorNode && anchorNode.closest ? anchorNode.closest(".segment-row") : null;
  if (!segRow || !el.transcriptScroll.contains(segRow)) {
    hideSelectionPopover();
    setSelectionFrozen(false);
    return;
  }

  const isDraft = segRow.dataset.isDraft === "true";
  const segmentId = isDraft ? null : Number(segRow.dataset.segId);
  const timestampSec = Number(segRow.dataset.startSec || 0);
  let sentenceText = selectedText;
  if (isDraft) {
    sentenceText = (state.draft?.text || selectedText).trim();
  } else {
    const segObj = state.segments.find((s) => s.id === segmentId);
    sentenceText = (segObj?.edited_text || segObj?.text || selectedText).trim();
  }

  state.selectionSnapshot = {
    segment_id: segmentId,
    timestamp_sec: timestampSec,
    selected_text: selectedText,
    sentence_text: sentenceText,
  };

  // Position popover safely near selection rect
  const range = sel.getRangeAt(0);
  const rect = range.getBoundingClientRect();
  el.popoverAskRow.classList.add("hidden");
  el.popoverAskInput.value = "";
  el.popover.classList.remove("hidden");

  const popRect = el.popover.getBoundingClientRect();
  let top = rect.top - popRect.height - 8;
  if (top < 54) top = rect.bottom + 8;
  let left = rect.left + rect.width / 2 - popRect.width / 2;
  left = Math.max(12, Math.min(window.innerWidth - popRect.width - 12, left));
  el.popover.style.top = `${top}px`;
  el.popover.style.left = `${left}px`;
}

function hideSelectionPopover() {
  el.popover.classList.add("hidden");
  el.popoverAskRow.classList.add("hidden");
}

el.btnBackLive.addEventListener("click", () => {
  hideSelectionPopover();
  const sel = window.getSelection();
  if (sel) sel.removeAllRanges();
  state.autoFollow = true;
  state.pendingNewCount = 0;
  setSelectionFrozen(false);
  flushFrozenQueue();
  el.transcriptScroll.scrollTop = el.transcriptScroll.scrollHeight;
  updateBackLiveButton();
});

el.btnLoadOlder.addEventListener("click", () => {
  const list = getFilteredSegments();
  const prevHeight = el.transcriptScroll.scrollHeight;
  const newStart = Math.max(0, state.renderStartIndex - 150);
  const frag = document.createDocumentFragment();
  for (let i = newStart; i < state.renderStartIndex; i++) {
    frag.appendChild(createSegmentNode(list[i]));
  }
  el.transcriptList.prepend(frag);
  state.renderStartIndex = newStart;
  el.loadOlderWrap.classList.toggle("hidden", state.renderStartIndex <= 0);
  el.transcriptScroll.scrollTop += el.transcriptScroll.scrollHeight - prevHeight;
});

el.searchInput.addEventListener("input", () => {
  state.searchQuery = el.searchInput.value;
  renderTranscriptFull(false);
});

// Popover Action Buttons
el.popover.querySelectorAll(".pop-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const action = btn.dataset.action;
    if (!state.selectionSnapshot) return;
    if (action === "ask") {
      el.popoverAskRow.classList.remove("hidden");
      el.popoverAskInput.focus();
      return;
    }
    const snap = { ...state.selectionSnapshot, action, question: "" };
    hideSelectionPopover();
    setSelectionFrozen(false);
    triggerLookup(snap);
  });
});

function submitFreeAsk() {
  const q = el.popoverAskInput.value.trim();
  if (!q || !state.selectionSnapshot) return;
  const snap = { ...state.selectionSnapshot, action: "ask", question: q };
  hideSelectionPopover();
  setSelectionFrozen(false);
  triggerLookup(snap);
}

el.popoverAskSend.addEventListener("click", submitFreeAsk);
el.popoverAskInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") submitFreeAsk();
});

// --- Lookups (AI Explanations & Notebook) ---

const ACTION_NAMES = {
  vocab: "查词 & 标假名",
  grammar: "语法拆解",
  context: "结合上下文",
  sentence: "整句精讲",
  ask: "自由追问",
};

function getContextScope() {
  return document.getElementById("ai-context-scope")?.value || "standard";
}

async function triggerLookup(payload) {
  if (!state.session) {
    showAlert("请先点击「开始上课」或载入示例片段后再查词。");
    return;
  }
  switchTab("ai");
  try {
    const lookup = await api(`/api/sessions/${state.session.id}/lookups`, {
      method: "POST",
      body: { scope: getContextScope(), ...payload },
    });
    upsertLookup(lookup);
    selectLookup(lookup.id);
  } catch (err) {
    showAlert(`发起查词失败：${err.message}`);
  }
}

function upsertLookup(item) {
  const idx = state.lookups.findIndex((x) => x.id === item.id);
  if (idx >= 0) {
    state.lookups[idx] = { ...state.lookups[idx], ...item };
  } else {
    state.lookups.unshift(item);
  }
  renderLookupsList();
  if (state.activeLookupId === item.id) {
    renderActiveLookup();
  }
}

function selectLookup(id) {
  state.activeLookupId = id;
  renderActiveLookup();
}

function renderActiveLookup() {
  const item = state.lookups.find((x) => x.id === state.activeLookupId);
  if (!item) {
    el.aiEmpty.classList.remove("hidden");
    el.aiDetail.classList.add("hidden");
    return;
  }
  el.aiEmpty.classList.add("hidden");
  el.aiDetail.classList.remove("hidden");
  el.aiTsBtn.textContent = `▶ ${formatTs(item.timestamp_sec)}`;
  el.aiTsBtn.onclick = () => playAudioAt(item.timestamp_sec);
  el.aiActionTag.textContent = ACTION_NAMES[item.action] || item.action;
  el.aiModelTag.textContent = item.provider ? `${item.provider}${item.model ? " · " + item.model : ""}` : "";
  el.aiStatusTag.textContent =
    item.status === "streaming"
      ? "生成中…"
      : item.status === "pending"
      ? "等待回复…"
      : item.status === "error"
      ? `出错：${item.error_msg || ""}`
      : "已保存";
  el.aiSelectedText.textContent = item.selected_text;
  el.aiSentenceText.textContent = item.sentence_text;
  el.aiEditInput.value = item.sentence_text;
  const updBadge = document.getElementById("ai-updated-badge");
  if (updBadge) {
    const linkedSeg = item.segment_id != null ? state.segments.find((s) => s.id === item.segment_id) : null;
    const isUpdated = Boolean(linkedSeg && item.segment_version && Number(linkedSeg.version || 1) > Number(item.segment_version));
    updBadge.classList.toggle("hidden", !isUpdated);
  }

  if (item.answer_md) {
    el.aiAnswerMd.innerHTML = renderMarkdown(item.answer_md);
  } else if (item.status === "error") {
    el.aiAnswerMd.innerHTML = `<p style="color:var(--danger)">${escapeHtml(item.error_msg || "请求失败，请检查模型设置或网络连接。已保留在疑难本中，可稍后重试。")}</p>`;
  } else {
    el.aiAnswerMd.innerHTML = `<p class="muted-hint">正在结合课堂前后语境生成讲解…</p>`;
  }
  bindTimestampLinks(el.aiAnswerMd);
}

function renderLookupsList() {
  el.lookupCountBadge.textContent = String(state.lookups.length);
  el.lookupsEmpty.classList.toggle("hidden", state.lookups.length > 0);
  const failedCount = state.lookups.filter((x) => x.status === "error" || x.status === "pending").length;
  const tb = document.getElementById("lookups-toolbar");
  if (tb) {
    tb.classList.toggle("hidden", failedCount === 0);
    const hint = document.getElementById("lookups-failed-hint");
    if (hint) hint.textContent = `有 ${failedCount} 条待补答/出错记录（恢复网络或切换模型后可一键续答）`;
  }
  el.lookupsList.innerHTML = "";
  for (const item of state.lookups) {
    const card = document.createElement("div");
    card.className = "lookup-item";
    const statusBadge = item.status === "error" ? " · 待重试" : item.status === "streaming" ? " · 生成中" : "";
    card.innerHTML = `
      <div class="lookup-item-head">
        <span class="lookup-item-sel">${escapeHtml(item.selected_text)}<small class="muted-tag">${statusBadge}</small></span>
        <button class="ts-btn mono">${formatTs(item.timestamp_sec)}</button>
      </div>
      <div class="lookup-item-preview">${escapeHtml(item.answer_md || item.error_msg || item.sentence_text)}</div>
    `;
    card.querySelector(".ts-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      playAudioAt(item.timestamp_sec);
    });
    card.addEventListener("click", () => {
      selectLookup(item.id);
      switchTab("ai");
    });
    el.lookupsList.appendChild(card);
  }
}

el.btnEditLookupSent.addEventListener("click", () => {
  el.aiEditBox.classList.toggle("hidden");
  el.aiEditInput.focus();
});

el.btnCancelReask.addEventListener("click", () => {
  el.aiEditBox.classList.add("hidden");
});

el.btnSaveReask.addEventListener("click", async () => {
  if (!state.session || !state.activeLookupId) return;
  const fixed = el.aiEditInput.value.trim();
  if (!fixed) return;
  el.aiEditBox.classList.add("hidden");
  try {
    const updated = await api(`/api/sessions/${state.session.id}/lookups/${state.activeLookupId}/retry`, {
      method: "POST",
      body: { sentence_text: fixed, refresh_context: true, scope: getContextScope() },
    });
    upsertLookup(updated);
  } catch (err) {
    showAlert(`重问失败：${err.message}`);
  }
});

el.btnReexplainAfter.addEventListener("click", async () => {
  if (!state.session || !state.activeLookupId) return;
  try {
    const updated = await api(`/api/sessions/${state.session.id}/lookups/${state.activeLookupId}/retry`, {
      method: "POST",
      body: { refresh_context: true, scope: getContextScope() },
    });
    upsertLookup(updated);
  } catch (err) {
    showAlert(`重新解释失败：${err.message}`);
  }
});

async function submitFollowupQuestion() {
  if (!state.session || !state.activeLookupId) return;
  const inp = document.getElementById("ai-followup-input");
  const q = inp.value.trim();
  if (!q) return;
  inp.value = "";
  try {
    const updated = await api(`/api/sessions/${state.session.id}/lookups/${state.activeLookupId}/followup`, {
      method: "POST",
      body: { question: q, scope: getContextScope() },
    });
    upsertLookup(updated);
    el.aiAnswerMd.scrollTop = el.aiAnswerMd.scrollHeight;
  } catch (err) {
    showAlert(`继续追问失败：${err.message}`);
  }
}

document.getElementById("btn-ai-followup-send")?.addEventListener("click", submitFollowupQuestion);
document.getElementById("ai-followup-input")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter") submitFollowupQuestion();
});

function submitWholeClassAsk() {
  const inp = document.getElementById("class-ask-input");
  const q = inp.value.trim();
  if (!q) return;
  if (!state.session) {
    showAlert("请先点击「开始上课」或打开一节历史课程后再提问。");
    return;
  }
  inp.value = "";
  const latestSeg = state.segments[state.segments.length - 1];
  const scopeVal = getContextScope();
  triggerLookup({
    segment_id: latestSeg ? latestSeg.id : null,
    timestamp_sec: latestSeg ? latestSeg.start_sec : 0,
    selected_text: q.length > 24 ? q.slice(0, 24) + "…" : q,
    sentence_text: latestSeg ? (latestSeg.edited_text || latestSeg.text) : "（当前课堂）",
    action: "ask",
    question: q,
    scope: scopeVal === "compact" ? "wide" : scopeVal,
  });
}

document.getElementById("btn-class-ask-send")?.addEventListener("click", submitWholeClassAsk);
document.getElementById("class-ask-input")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter") submitWholeClassAsk();
});

document.getElementById("btn-retry-failed-lookups")?.addEventListener("click", async () => {
  if (!state.session) return;
  try {
    const res = await api(`/api/sessions/${state.session.id}/lookups/retry-failed`, { method: "POST" });
    for (const item of res.lookups || []) upsertLookup(item);
  } catch (err) {
    showAlert(`批量补答失败：${err.message}`);
  }
});

el.btnCopyAnswer.addEventListener("click", async () => {
  const item = state.lookups.find((x) => x.id === state.activeLookupId);
  if (!item || !item.answer_md) return;
  await copyTextSafe(item.answer_md);
  el.btnCopyAnswer.textContent = "已复制";
  setTimeout(() => (el.btnCopyAnswer.textContent = "复制讲解"), 1200);
});

// --- Full-Session Continuous Audio Playback (HTTP Range Seek) ---

const AUDIO_RATES = [1.0, 1.25, 1.5, 2.0, 0.8];

function updateAudioTimeLabel() {
  const cur = Number.isFinite(el.audioPlayer.currentTime) ? el.audioPlayer.currentTime : 0;
  const dur = Number.isFinite(el.audioPlayer.duration) && el.audioPlayer.duration > 0 ? el.audioPlayer.duration : 0;
  el.audioBarLabel.textContent = dur > 0 ? `${formatTs(cur)} / ${formatTs(dur)}` : formatTs(cur);
}

el.audioPlayer.addEventListener("loadedmetadata", () => {
  el.audioPlayer.playbackRate = state.audioRate;
  if (state.pendingAudioSeekSec !== null) {
    const dur = Number.isFinite(el.audioPlayer.duration) ? el.audioPlayer.duration : state.pendingAudioSeekSec;
    const target = Math.max(0, Math.min(state.pendingAudioSeekSec, Math.max(0, dur - 0.05)));
    state.pendingAudioSeekSec = null;
    try {
      el.audioPlayer.currentTime = target;
    } catch {}
    el.audioPlayer.play().catch(() => {});
  }
  updateAudioTimeLabel();
});

el.audioPlayer.addEventListener("timeupdate", updateAudioTimeLabel);
el.audioPlayer.addEventListener("error", () => {
  if (!el.audioBar.classList.contains("hidden")) {
    showAlert("本节课暂无可播放的本地录音（可能尚未开始录音或本地音频已清理释放）。");
  }
});

el.btnAudioRate?.addEventListener("click", () => {
  const idx = AUDIO_RATES.indexOf(state.audioRate);
  state.audioRate = AUDIO_RATES[(idx + 1) % AUDIO_RATES.length];
  el.audioPlayer.playbackRate = state.audioRate;
  el.btnAudioRate.textContent = `${state.audioRate.toFixed(state.audioRate % 1 === 0 ? 1 : 2).replace(/0$/, "")}×`;
});

function playAudioAt(sec) {
  if (!state.session) return;
  if (IS_IPAD_MODE) {
    showAlert("课堂录音只保存在 Mac 上，请在 Mac 端回听。");
    return;
  }
  if (state.recording && state.captureSource !== "system" && !state.playbackHeadphoneConfirmed) {
    const ok = window.confirm(
      "当前正在使用麦克风录课：若未佩戴耳机，扬声器外放会打扰课堂且被麦克风重录进字幕。\n\n请确认已佩戴耳机后再回听？"
    );
    if (!ok) return;
    state.playbackHeadphoneConfirmed = true;
  }
  const s = Math.max(0, Number(sec) || 0);
  const targetSec = Math.max(0, s - 1.2); // 1.2s lead-in so first syllable is never clipped
  el.audioBar.classList.remove("hidden");
  el.audioBarLabel.textContent = formatTs(targetSec);

  const sid = state.session.id;
  const loadedDur = Number.isFinite(el.audioPlayer.duration) ? el.audioPlayer.duration : 0;
  const canSeekInPlace =
    state.audioLoadedSessionId === sid &&
    el.audioPlayer.readyState >= 1 &&
    loadedDur > 0 &&
    (!state.recording || targetSec + 1.0 < loadedDur);

  if (canSeekInPlace) {
    state.pendingAudioSeekSec = null;
    try {
      el.audioPlayer.currentTime = Math.min(targetSec, Math.max(0, loadedDur - 0.05));
    } catch {}
    el.audioPlayer.playbackRate = state.audioRate;
    el.audioPlayer.play().catch(() => {});
    updateAudioTimeLabel();
    return;
  }

  // Load full-session HTTP Range stream (re-fetches updated WAV length during live recording)
  state.audioLoadedSessionId = sid;
  state.pendingAudioSeekSec = targetSec;
  const qs = new URLSearchParams({ v: String(Date.now()) });
  if (TOKEN) qs.set("token", TOKEN);
  el.audioPlayer.src = `/api/sessions/${sid}/audio/stream?${qs.toString()}`;
  el.audioPlayer.load();
}

el.btnCloseAudio.addEventListener("click", () => {
  el.audioPlayer.pause();
  el.audioBar.classList.add("hidden");
});

function bindTimestampLinks(container) {
  container.querySelectorAll(".md-ts-link").forEach((btn) => {
    btn.addEventListener("click", () => {
      playAudioAt(parseTsToSec(btn.dataset.ts));
    });
  });
}

// --- Summaries ---

async function requestSummary(kind) {
  if (!state.session) return;
  switchTab("summary");
  el.summaryProgress.textContent = kind === "checkpoint" ? "正在生成阶段小结…" : "正在补齐尾段并生成完整日语笔记…";
  el.summaryProgress.classList.remove("hidden");
  try {
    const sum = await api(`/api/sessions/${state.session.id}/summaries`, {
      method: "POST",
      body: { kind },
    });
    state.activeSummary = sum;
    renderSummary();
  } catch (err) {
    el.summaryProgress.textContent = `生成失败：${err.message}`;
  }
}

function renderSummary() {
  const sum = state.activeSummary;
  if (!sum) {
    el.summaryEmpty.classList.remove("hidden");
    el.summaryBody.classList.add("hidden");
    el.btnCopySummary.disabled = true;
    el.btnDownloadSummary.disabled = true;
    return;
  }
  const hasMd = Boolean(sum.markdown && sum.markdown.trim());
  el.summaryEmpty.classList.toggle("hidden", hasMd);
  el.summaryBody.classList.toggle("hidden", !hasMd);
  el.btnCopySummary.disabled = !hasMd;
  el.btnDownloadSummary.disabled = !hasMd;
  if (hasMd) {
    el.summaryBody.innerHTML = renderMarkdown(sum.markdown);
    bindTimestampLinks(el.summaryBody);
  }
  if (sum.status === "done") {
    el.summaryProgress.classList.add("hidden");
  } else if (sum.status === "error") {
    el.summaryProgress.textContent = `生成中断：${sum.error_msg || "未知错误"}（已完成的分段已缓存，可重新点击继续）`;
    el.summaryProgress.classList.remove("hidden");
  }
}

el.btnGenFinal.addEventListener("click", () => requestSummary("final"));
el.btnGenCheckpoint.addEventListener("click", () => requestSummary("checkpoint"));
el.btnCheckpoint.addEventListener("click", () => requestSummary("checkpoint"));

el.btnCopySummary.addEventListener("click", async () => {
  if (!state.activeSummary?.markdown) return;
  await copyTextSafe(state.activeSummary.markdown);
  el.btnCopySummary.textContent = "已复制";
  setTimeout(() => (el.btnCopySummary.textContent = "复制 Markdown"), 1200);
});

el.btnDownloadSummary.addEventListener("click", () => {
  if (!state.activeSummary?.markdown) return;
  const filename = `${(state.session?.title || "日语课堂笔记").replace(/[\\/:*?"<>|]/g, "_")}.md`;
  if (postNative("saveMarkdown", { filename, content: state.activeSummary.markdown })) {
    return;
  }
  const blob = new Blob([state.activeSummary.markdown], { type: "text/markdown;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
});

// --- Recording Lifecycle & Lesson Naming ---

let lessonModalMode = "start"; // "start" | "rename"
let lessonRenameTargetId = null;
let lessonCaptureSource = "mic";
let archiveTargetSession = null;
let cachedSessionsList = [];

function formatCaptureSourceBadge(src) {
  if (src === "system") return { text: "🔊 系统内录", isSystem: true };
  if (src === "system_and_mic") return { text: "🎙️+🔊 混录", isSystem: true };
  return { text: "🎙️ 麦克风", isSystem: false };
}

function updateCaptureSourceBadge(src) {
  const norm = src === "system" || src === "system_and_mic" ? src : "mic";
  state.captureSource = norm;
  if (!el.recSourceBadge) return;
  const info = formatCaptureSourceBadge(norm);
  el.recSourceBadge.textContent = info.text;
  el.recSourceBadge.classList.toggle("is-system", info.isSystem);
}

function populateAudioAppSelect(selectEl, apps, selectedBundle) {
  if (!selectEl) return;
  selectEl.innerHTML = `<option value="">全部系统声音（推荐，自动排除 KotoNote 自身）</option>`;
  let foundSelected = !selectedBundle;
  for (const app of apps || []) {
    const opt = document.createElement("option");
    opt.value = app.bundleId;
    opt.textContent = `${app.name}（${app.bundleId}）`;
    if (selectedBundle && app.bundleId === selectedBundle) foundSelected = true;
    selectEl.appendChild(opt);
  }
  if (selectedBundle && !foundSelected) {
    const opt = document.createElement("option");
    opt.value = selectedBundle;
    opt.textContent = `${selectedBundle}（上次指定）`;
    selectEl.appendChild(opt);
  }
  selectEl.value = selectedBundle || "";
}

function setLessonCaptureMode(src) {
  const norm = src === "system" || src === "system_and_mic" ? src : "mic";
  lessonCaptureSource = norm;
  document.querySelectorAll("#lesson-capture-section .capture-mode-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.source === norm);
  });
  const wrap = document.getElementById("lesson-app-wrap");
  if (wrap) wrap.classList.toggle("hidden", norm === "mic");
}

document.querySelectorAll("#lesson-capture-section .capture-mode-btn").forEach((b) => {
  b.addEventListener("click", () => setLessonCaptureMode(b.dataset.source));
});

document.getElementById("btn-refresh-lesson-apps")?.addEventListener("click", async () => {
  const sel = document.getElementById("lesson-capture-app");
  const cur = sel ? sel.value : "";
  try {
    const data = await api("/api/audio/apps");
    state.audioApps = data.apps || [];
    populateAudioAppSelect(sel, state.audioApps, cur);
  } catch (err) {
    showAlert(`刷新应用列表失败：${err.message}`);
  }
});

function updateLessonPreview() {
  const numRaw = document.getElementById("lesson-num-input").value.trim();
  const topic = document.getElementById("lesson-topic-input").value.trim();
  const num = numRaw ? Number(numRaw) : null;
  const dateStr = new Date().toISOString().slice(0, 10);

  let title = "";
  if (num && num > 0) {
    title = topic ? `第${num}课 · ${topic}` : `第${num}课`;
  } else if (topic) {
    title = topic;
  } else {
    title = `日语课 ${dateStr}`;
  }

  const parts = [];
  if (num && num > 0) parts.push(`第${String(num).padStart(3, "0")}课`);
  if (topic) parts.push(topic.replace(/[\\/:*?"<>|\s]+/g, "_"));
  else if (!parts.length) parts.push("日语课");
  parts.push(dateStr);

  document.getElementById("lesson-preview-title").textContent = title;
  document.getElementById("lesson-preview-folder").textContent = parts.join("_");
}

document.getElementById("lesson-num-input")?.addEventListener("input", updateLessonPreview);
document.getElementById("lesson-topic-input")?.addEventListener("input", updateLessonPreview);

async function openStartLessonModal() {
  lessonModalMode = "start";
  lessonRenameTargetId = null;
  document.getElementById("lesson-modal-title").textContent = "开始新课程 · 命名与收音来源（按回车立即开录）";
  document.getElementById("btn-lesson-confirm").textContent = "立即开始上课";
  document.getElementById("lesson-capture-section")?.classList.remove("hidden");
  try {
    const sug = await api("/api/session/next-suggestion");
    document.getElementById("lesson-num-input").value = sug.lesson_num ?? "";
    document.getElementById("lesson-topic-input").value = sug.topic || "";
    state.audioApps = sug.audio_apps || [];
    setLessonCaptureMode(sug.capture_source || state.settings?.asr?.capture_source || "mic");
    populateAudioAppSelect(
      document.getElementById("lesson-capture-app"),
      state.audioApps,
      sug.capture_app_bundle || state.settings?.asr?.capture_app_bundle || ""
    );
  } catch {
    document.getElementById("lesson-num-input").value = "";
    document.getElementById("lesson-topic-input").value = "";
    setLessonCaptureMode(state.settings?.asr?.capture_source || "mic");
  }
  updateLessonPreview();
  document.getElementById("lesson-modal").classList.remove("hidden");
  document.getElementById("lesson-topic-input").focus();
}

function openRenameLessonModal(sessionObj) {
  if (!sessionObj) return;
  lessonModalMode = "rename";
  lessonRenameTargetId = sessionObj.id;
  document.getElementById("lesson-modal-title").textContent = "重命名课程";
  document.getElementById("btn-lesson-confirm").textContent = "保存新名称";
  document.getElementById("lesson-capture-section")?.classList.add("hidden");
  document.getElementById("lesson-num-input").value = sessionObj.lesson_num ?? "";
  document.getElementById("lesson-topic-input").value = sessionObj.topic || "";
  updateLessonPreview();
  document.getElementById("lesson-modal").classList.remove("hidden");
  document.getElementById("lesson-topic-input").focus();
}

async function confirmLessonModal() {
  const numRaw = document.getElementById("lesson-num-input").value.trim();
  const lesson_num = numRaw ? Number(numRaw) : null;
  const topic = document.getElementById("lesson-topic-input").value.trim();
  const btn = document.getElementById("btn-lesson-confirm");
  btn.disabled = true;
  try {
    if (lessonModalMode === "start") {
      const capture_source = lessonCaptureSource || "mic";
      const capture_app_bundle =
        capture_source === "mic" ? "" : (document.getElementById("lesson-capture-app")?.value || "");
      document.getElementById("lesson-modal").classList.add("hidden");
      const res = await api("/api/session/start", {
        method: "POST",
        body: { lesson_num, topic, capture_source, capture_app_bundle },
      });
      await loadSession(res.session.id);
      state.recording = true;
      updateCaptureSourceBadge(capture_source);
      state.playbackHeadphoneConfirmed = false;
      updateRecordingButtons();
    } else if (lessonRenameTargetId) {
      const res = await api(`/api/sessions/${lessonRenameTargetId}`, {
        method: "PATCH",
        body: { lesson_num, topic },
      });
      document.getElementById("lesson-modal").classList.add("hidden");
      if (state.session && state.session.id === lessonRenameTargetId) {
        state.session = res.session;
        el.sessionTitle.textContent = `${state.session.title} ✏️`;
      }
      if (!el.sessionsModal.classList.contains("hidden")) {
        openSessionsModal();
      }
    }
  } catch (err) {
    showAlert(`操作失败：${err.message}`);
  } finally {
    btn.disabled = false;
  }
}

document.getElementById("btn-lesson-confirm")?.addEventListener("click", confirmLessonModal);
document.getElementById("lesson-topic-input")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter") confirmLessonModal();
});
document.getElementById("lesson-num-input")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter") confirmLessonModal();
});

el.sessionTitle.addEventListener("click", () => {
  if (state.session && !IS_IPAD_MODE) openRenameLessonModal(state.session);
});

async function stopRecordingFlow(generateSummary) {
  const next = generateSummary ? "结束后会立即生成课堂总结。" : "结束后不会自动生成总结。";
  if (!window.confirm(`确定要结束本节课的录音吗？\n\n已录制 ${el.recTimer.textContent}。${next}`)) return;
  el.btnStartStop.disabled = true;
  if (el.btnStopOnly) el.btnStopOnly.disabled = true;
  try {
    await api("/api/session/stop", { method: "POST", body: { generate_summary: Boolean(generateSummary) } });
    state.recording = false;
    if (state.session) {
      const refreshed = await api(`/api/sessions/${state.session.id}`);
      state.session = refreshed.session;
      if (refreshed.proofread) renderProofreadBar(refreshed.proofread);
    }
    updateRecordingButtons();
    if (generateSummary) switchTab("summary");
  } catch (err) {
    showAlert(`停止课程失败：${err.message}`);
  } finally {
    el.btnStartStop.disabled = false;
    if (el.btnStopOnly) el.btnStopOnly.disabled = false;
  }
}

el.btnStartStop.addEventListener("click", async () => {
  if (!state.recording) {
    await openStartLessonModal();
    return;
  }
  await stopRecordingFlow(true);
});

el.btnStopOnly?.addEventListener("click", async () => {
  if (!state.recording) return;
  await stopRecordingFlow(false);
});

function updateRecordingButtons() {
  if (state.recording) {
    el.btnStartStop.textContent = "结束课程并总结";
    el.btnStartStop.classList.add("danger");
    el.btnStopOnly?.classList.remove("hidden");
    el.btnCheckpoint.disabled = false;
    el.btnArchiveGdrive.disabled = true;
    el.recDot.className = "dot dot-rec";
  } else {
    el.btnStartStop.textContent = "开始上课";
    el.btnStartStop.classList.remove("danger");
    el.btnStopOnly?.classList.add("hidden");
    el.btnCheckpoint.disabled = !state.session;
    el.btnArchiveGdrive.disabled = !state.session;
    el.recDot.className = "dot dot-idle";
  }
}

// --- Archive to Google Drive & Free Local Audio ---

async function openArchiveModal(sessionObj) {
  const target = sessionObj || state.session;
  if (!target) return;
  archiveTargetSession = target;
  document.getElementById("archive-session-title").textContent = target.title;
  document.getElementById("archive-status-msg").textContent = "";
  const openBtn = document.getElementById("btn-open-cloud-folder");
  openBtn.classList.toggle("hidden", !target.cloud_archive_path);
  const mb = Number(target.audio_size_mb || 0);
  const estM4a = (mb / 5.5).toFixed(1);
  document.getElementById("archive-audio-size").textContent =
    mb > 0
      ? `${mb.toFixed(1)} MB（压缩为 .m4a 后预计仅约 ${estM4a} MB）`
      : target.local_audio_cleared
      ? "本地 WAV 已释放（仅保留文字笔记）"
      : "暂无录音音频（将仅归档文字笔记与讲义）";

  try {
    const sug = await api("/api/session/next-suggestion");
    const root = sug.google_drive_dir || "未检测到 Google Drive 桌面盘（请在模型设置中指定目录）";
    document.getElementById("archive-target-path").textContent = `${root}/${target.archive_folder_name || target.title}`;
  } catch {
    document.getElementById("archive-target-path").textContent = target.archive_folder_name || target.title;
  }
  document.getElementById("archive-modal").classList.remove("hidden");
}

el.btnArchiveGdrive.addEventListener("click", () => openArchiveModal(state.session));

document.getElementById("btn-confirm-archive")?.addEventListener("click", async () => {
  if (!archiveTargetSession) return;
  const btn = document.getElementById("btn-confirm-archive");
  const statusEl = document.getElementById("archive-status-msg");
  const delLocal = document.getElementById("archive-delete-local").checked;
  btn.disabled = true;
  statusEl.textContent = "正在压缩音频（.m4a）并写入 Google Drive 归档目录，请稍候…";
  try {
    const res = await api(`/api/sessions/${archiveTargetSession.id}/archive-gdrive`, {
      method: "POST",
      body: { delete_local_audio: delLocal },
    });
    archiveTargetSession = res.session;
    if (state.session && state.session.id === res.session.id) {
      state.session = res.session;
    }
    const freedNote = res.freed_local_mb > 0 ? `，已释放本地 ${res.freed_local_mb} MB 空间` : "";
    const m4aNote = res.compressed_m4a_mb > 0 ? `（录音已从 ${res.orig_audio_mb} MB 压缩至 ${res.compressed_m4a_mb} MB .m4a）` : "";
    statusEl.textContent = `✅ 已归档 ${res.uploaded_files.length} 个文件至 Google Drive${m4aNote}${freedNote}！Google Drive 客户端将自动同步到云端。`;
    document.getElementById("btn-open-cloud-folder").classList.remove("hidden");
    if (!el.sessionsModal.classList.contains("hidden")) {
      openSessionsModal();
    }
  } catch (err) {
    statusEl.textContent = `❌ 归档失败：${err.message}`;
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("btn-open-cloud-folder")?.addEventListener("click", async () => {
  if (!archiveTargetSession) return;
  if (archiveTargetSession.cloud_archive_path && postNative("openInFinder", { path: archiveTargetSession.cloud_archive_path })) {
    return;
  }
  await api(`/api/sessions/${archiveTargetSession.id}/open-finder?target=cloud`, { method: "POST" }).catch(() => {});
});

// --- Demo Seed ---
document.getElementById("btn-demo-seed").addEventListener("click", async () => {
  try {
    const res = await api("/api/session/demo", { method: "POST" });
    await loadSession(res.session.id);
  } catch (err) {
    showAlert(`载入示例失败：${err.message}`);
  }
});

document.getElementById("btn-open-settings-empty").addEventListener("click", () => openSettingsModal());

// --- Sessions List ---

function renderSessionsList(query = "") {
  const q = query.trim().toLowerCase();
  const filtered = q
    ? cachedSessionsList.filter(
        (s) =>
          (s.title || "").toLowerCase().includes(q) ||
          (s.topic || "").toLowerCase().includes(q) ||
          (s.archive_folder_name || "").toLowerCase().includes(q)
      )
    : cachedSessionsList;

  const totalMb = cachedSessionsList.reduce((acc, s) => acc + Number(s.audio_size_mb || 0), 0);
  const totalEl = document.getElementById("sessions-storage-total");
  if (totalEl) totalEl.textContent = `本机录音合计占用 ${totalMb.toFixed(1)} MB`;

  el.sessionsList.innerHTML = "";
  if (!filtered.length) {
    el.sessionsList.innerHTML = `<div class="empty-state compact"><p>没有匹配的历史课程</p></div>`;
    return;
  }
  for (const s of filtered) {
    const row = document.createElement("div");
    row.className = "session-item";
    const storageTag =
      Number(s.audio_size_mb || 0) > 0
        ? `本地录音 ${s.audio_size_mb} MB`
        : s.cloud_archive_path
        ? "仅留笔记 · ☁️ 已存云盘"
        : "仅文字记录";
    const cloudBadge = s.cloud_archive_path ? " · ☁️ Google Drive" : "";
    row.innerHTML = `
      <div>
        <div class="session-item-title">${escapeHtml(s.title)}</div>
        <div class="session-item-meta">${formatTs(s.duration_sec)} · ${s.segment_count} 句 · ${s.lookup_count} 条疑难 · ${storageTag}${cloudBadge}</div>
      </div>
      <div class="session-item-actions">
        <button class="ghost-btn small btn-ses-rename" title="重命名课程">✏️</button>
        <button class="ghost-btn small btn-ses-cloud" title="压缩归档至 Google Drive">☁️ 传云盘</button>
        ${
          Number(s.audio_size_mb || 0) > 0 && s.status !== "recording"
            ? `<button class="ghost-btn small btn-ses-clean mac-only" title="释放本地大录音（保留文字笔记）">🧹 释放空间</button>`
            : ""
        }
        ${
          s.status !== "recording"
            ? `<button class="ghost-btn small btn-ses-delete mac-only" title="永久删除本机这节课（不影响 Google Drive 已归档副本）">🗑️</button>`
            : ""
        }
      </div>
    `;
    row.querySelector(".btn-ses-rename").addEventListener("click", (e) => {
      e.stopPropagation();
      openRenameLessonModal(s);
    });
    row.querySelector(".btn-ses-cloud").addEventListener("click", (e) => {
      e.stopPropagation();
      openArchiveModal(s);
    });
    const cleanBtn = row.querySelector(".btn-ses-clean");
    if (cleanBtn) {
      cleanBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const hasCloud = Boolean(s.cloud_archive_path);
        const msg = hasCloud
          ? `确认删除「${s.title}」的本地 WAV 录音（约 ${s.audio_size_mb} MB）？\n云端 Google Drive 副本与本地文字笔记均会保留。`
          : `⚠️ 「${s.title}」尚未上传 Google Drive！\n确定仍要直接删除本地 WAV 录音（约 ${s.audio_size_mb} MB）并只保留文字笔记吗？`;
        if (!window.confirm(msg)) return;
        try {
          const res = await api(`/api/sessions/${s.id}/clear-local-audio`, {
            method: "POST",
            body: { force: !hasCloud },
          });
          showAlert(`已释放 ${res.freed_mb} MB 本地空间，文字笔记已完整保留。`);
          openSessionsModal();
        } catch (err) {
          showAlert(`清理失败：${err.message}`);
        }
      });
    }
    const delBtn = row.querySelector(".btn-ses-delete");
    if (delBtn) {
      delBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const hasCloud = Boolean(s.cloud_archive_path);
        const cloudNote = hasCloud
          ? "\n\n（注：已上传到 Google Drive 的云盘归档副本不会被删除。）"
          : "\n\n⚠️ 此操作将删除该课在本机的录音、逐字稿、疑难本、板书截图和课堂笔记，且无法撤销！";
        if (!window.confirm(`确定要删除课程「${s.title}」吗？${cloudNote}`)) return;
        delBtn.disabled = true;
        try {
          const res = await api(`/api/sessions/${s.id}`, { method: "DELETE" });
          const remaining = cachedSessionsList.filter((x) => x.id !== s.id);
          cachedSessionsList = remaining;
          renderSessionsList(document.getElementById("sessions-search")?.value || "");
          if (state.session && state.session.id === s.id) {
            if (remaining.length > 0) {
              await loadSession(remaining[0].id);
            } else {
              clearCurrentSessionView();
            }
          }
          showAlert(
            `已删除课程「${s.title}」${res.freed_mb > 0 ? `（释放 ${res.freed_mb} MB）` : ""}${
              res.cloud_archive_preserved ? "，Google Drive 云盘归档已保留。" : "。"
            }`
          );
        } catch (err) {
          showAlert(`删除课程失败：${err.message}`);
          delBtn.disabled = false;
        }
      });
    }
    row.addEventListener("click", async () => {
      el.sessionsModal.classList.add("hidden");
      await loadSession(s.id);
    });
    el.sessionsList.appendChild(row);
  }
}

document.getElementById("sessions-search")?.addEventListener("input", (e) => {
  renderSessionsList(e.target.value);
});

async function openSessionsModal() {
  el.sessionsModal.classList.remove("hidden");
  try {
    const data = await api("/api/sessions");
    cachedSessionsList = data.sessions || [];
    renderSessionsList(document.getElementById("sessions-search")?.value || "");
  } catch (err) {
    el.sessionsList.innerHTML = `<p style="padding:12px;color:var(--danger)">${escapeHtml(err.message)}</p>`;
  }
}

el.btnSessions.addEventListener("click", openSessionsModal);

// --- Settings Modal ---

async function openSettingsModal() {
  el.settingsModal.classList.remove("hidden");
  try {
    const data = await api("/api/settings");
    state.settings = data.settings;
    state.keychainStatus = data.keychain || {};
    state.devices = data.devices || [];
    state.audioApps = data.audio_apps || [];
    populateSettingsForm(data.settings, data.keychain || {}, data.devices || [], data.cost, state.audioApps);
  } catch (err) {
    showAlert(`加载设置失败：${err.message}`);
  }
}

const AGY_MODEL_PRESETS = [
  { value: "gemini-helium", label: "Gemini Helium（超快省额度·实时改写推荐）" },
  { value: "gemini-4-hydrogen", label: "Gemini 4 Hydrogen（快·划词推荐）" },
  { value: "gemini-4-carbon", label: "Gemini 4 Carbon（均衡）" },
  { value: "gemini-4-neon", label: "Gemini 4 Neon（旗舰·重改/总结推荐）" },
  { value: "claude-sonnet-5-5", label: "Claude Sonnet 5.5（语法讲解细腻）" },
  { value: "claude-opus-5-5", label: "Claude Opus 5.5（深度旗舰）" },
  { value: "gemini-pro-orchestrator-neon", label: "Orchestrator (Neon)" },
  { value: "gemini-pro-orchestrator", label: "Orchestrator (Carbon)" },
];

function normalizeAgyModelAndEffort(model, effort) {
  const m = String(model || "").trim();
  let eff = String(effort || "").trim().toLowerCase();
  const match = m.match(/^(gemini-4-hydrogen|gemini-4-neon|gemini-4-carbon|gemini-helium|claude-sonnet-5-5|claude-opus-5-5)-(low|medium|high|xhigh)$/);
  if (match) {
    return { baseModel: match[1], effort: eff || match[2] };
  }
  return { baseModel: m, effort: eff };
}

function populateAgySelect(selectId, effortId, savedModel, savedEffort, fallbackModel, fallbackEffort) {
  const sel = document.getElementById(selectId);
  const effSel = document.getElementById(effortId);
  const norm = normalizeAgyModelAndEffort(savedModel || fallbackModel, savedEffort || fallbackEffort);
  if (sel) {
    sel.innerHTML = "";
    for (const p of AGY_MODEL_PRESETS) {
      const opt = document.createElement("option");
      opt.value = p.value;
      opt.textContent = p.label;
      sel.appendChild(opt);
    }
    const val = AGY_MODEL_PRESETS.some((p) => p.value === norm.baseModel) ? norm.baseModel : fallbackModel;
    sel.value = val;
  }
  if (effSel) {
    effSel.value = norm.effort || fallbackEffort;
  }
}

function syncSettingsCaptureAppVisibility() {
  const srcSel = document.getElementById("set-asr-capture-source");
  const appField = document.getElementById("set-asr-app-field");
  if (srcSel && appField) {
    appField.classList.toggle("hidden", srcSel.value === "mic");
  }
}

document.getElementById("set-asr-capture-source")?.addEventListener("change", syncSettingsCaptureAppVisibility);

function populateSettingsForm(s, _kc, devices, cost, audioApps = []) {
  const devSel = document.getElementById("set-asr-device");
  devSel.innerHTML = `<option value="">系统默认麦克风</option>`;
  for (const d of devices) {
    const opt = document.createElement("option");
    opt.value = d.uid;
    opt.textContent = d.is_default ? `${d.name}（默认）` : d.name;
    devSel.appendChild(opt);
  }

  const csSel = document.getElementById("set-asr-capture-source");
  if (csSel) csSel.value = s.asr.capture_source || "mic";
  populateAudioAppSelect(
    document.getElementById("set-asr-capture-app"),
    audioApps,
    s.asr.capture_app_bundle || ""
  );
  syncSettingsCaptureAppVisibility();

  document.getElementById("set-asr-local-model").value = s.asr.local_model;
  devSel.value = s.asr.device_uid || "";
  document.getElementById("set-asr-lang").value = s.asr.language_hint || "auto";
  document.getElementById("set-asr-reset-sec").value = s.asr.reset_lang_interval_sec ?? 18;
  document.getElementById("set-asr-vad").value = s.asr.vad_rms_threshold ?? 0.008;
  document.getElementById("set-asr-hotwords").value = s.asr.hotwords || "";

  document.getElementById("set-asr-furigana").checked = s.asr.enable_furigana !== false;
  document.getElementById("set-asr-proofread").checked = s.asr.enable_realtime_proofread !== false;
  document.getElementById("set-proofread-fallback-codex").checked = Boolean(s.asr.proofread_fallback_codex);

  populateAgySelect("set-proofread-model-select", "set-proofread-effort", s.asr.proofread_model, s.asr.proofread_effort, "gemini-4-hydrogen", "low");
  populateAgySelect("set-reproofread-model-select", "set-reproofread-effort", s.asr.reproofread_model, s.asr.reproofread_effort, "gemini-4-neon", "medium");
  populateAgySelect("set-lookup-model-select", "set-lookup-effort", s.lookup_llm.model, s.lookup_llm.reasoning_effort, "gemini-4-hydrogen", "low");

  const followChk = document.getElementById("set-summary-follow");
  followChk.checked = Boolean(s.summary_follow_lookup);
  document.getElementById("summary-custom-fields").classList.toggle("hidden", followChk.checked);
  populateAgySelect("set-summary-model-select", "set-summary-effort", s.summary_llm.model, s.summary_llm.reasoning_effort, "gemini-4-neon", "medium");

  document.getElementById("set-expected-hours").value = s.expected_hours || 4;
  document.getElementById("set-gdrive-dir").value = s.google_drive_dir || "";
  renderCostInfo(cost);
}

function renderCostInfo(cost) {
  if (!cost) return;
  const ul = document.getElementById("cost-summary-list");
  ul.innerHTML = `
    <li><strong>预计录音空间（16kHz 单声道）：</strong>约 ${cost.estimated_audio_disk_mb} MB / ${cost.expected_hours} 小时</li>
    <li><strong>本机转写与振假名：</strong>${escapeHtml(cost.asr_cost)}</li>
    <li><strong>音频去向：</strong>${escapeHtml(cost.audio_destination)}</li>
    <li><strong>实时改写与注音：</strong>${escapeHtml(cost.proofread_destination || "反重力 CLI")}</li>
    <li><strong>划词问答去向：</strong>${escapeHtml(cost.lookup_destination)}</li>
    <li><strong>课后总结去向：</strong>${escapeHtml(cost.summary_destination)}</li>
  `;
}

function collectSettingsPatch() {
  const codexFb = document.getElementById("set-proofread-fallback-codex").checked;
  return {
    asr: {
      provider: "local_qwen3",
      capture_source: document.getElementById("set-asr-capture-source")?.value || "mic",
      capture_app_bundle: document.getElementById("set-asr-capture-app")?.value || "",
      local_model: document.getElementById("set-asr-local-model").value,
      device_uid: document.getElementById("set-asr-device").value,
      language_hint: document.getElementById("set-asr-lang").value,
      reset_lang_interval_sec: Number(document.getElementById("set-asr-reset-sec").value || 18),
      vad_rms_threshold: Number(document.getElementById("set-asr-vad").value || 0.008),
      hotwords: document.getElementById("set-asr-hotwords").value.trim(),
      enable_cloud_refine: false,
      enable_furigana: document.getElementById("set-asr-furigana").checked,
      enable_realtime_proofread: document.getElementById("set-asr-proofread").checked,
      proofread_model: document.getElementById("set-proofread-model-select").value,
      proofread_effort: document.getElementById("set-proofread-effort").value,
      reproofread_model: document.getElementById("set-reproofread-model-select").value,
      reproofread_effort: document.getElementById("set-reproofread-effort").value,
      proofread_fallback_codex: codexFb,
    },
    lookup_llm: {
      provider: "agy",
      model: document.getElementById("set-lookup-model-select").value,
      reasoning_effort: document.getElementById("set-lookup-effort").value,
      base_url: "",
    },
    summary_follow_lookup: document.getElementById("set-summary-follow").checked,
    summary_llm: {
      provider: "agy",
      model: document.getElementById("set-summary-model-select").value,
      reasoning_effort: document.getElementById("set-summary-effort").value,
      base_url: "",
    },
    enable_fallback_llm: codexFb,
    fallback_llm: {
      provider: "codex",
      model: "",
      reasoning_effort: "low",
      base_url: "",
    },
    expected_hours: Number(document.getElementById("set-expected-hours").value || 4),
    google_drive_dir: document.getElementById("set-gdrive-dir").value.trim(),
  };
}

document.getElementById("set-summary-follow").addEventListener("change", (e) => {
  document.getElementById("summary-custom-fields").classList.toggle("hidden", e.target.checked);
});

document.getElementById("btn-test-lookup").addEventListener("click", async () => {
  const out = document.getElementById("lookup-test-result");
  out.textContent = "正在测试反重力 CLI 连接…";
  try {
    const patch = collectSettingsPatch();
    const res = await api("/api/settings/test-llm", {
      method: "POST",
      body: patch.lookup_llm,
    });
    out.textContent = res.ok ? `✅ 反重力已连通（回复：${res.reply}）` : `❌ 失败：${res.error}`;
  } catch (err) {
    out.textContent = `❌ ${err.message}`;
  }
});

document.getElementById("btn-warmup-asr").addEventListener("click", async () => {
  const out = document.getElementById("asr-test-result");
  out.textContent = "正在预热/检查本地转写模型…";
  try {
    const patch = collectSettingsPatch();
    await api("/api/settings", { method: "PUT", body: patch });
    const res = await api("/api/asr/warmup", { method: "POST" });
    out.textContent = res.ok ? `✅ 已就绪：${res.model}（耗时 ${res.elapsed_sec}s）` : `❌ ${res.error}`;
  } catch (err) {
    out.textContent = `❌ ${err.message}`;
  }
});

document.getElementById("btn-save-settings").addEventListener("click", async () => {
  try {
    const patch = collectSettingsPatch();
    const res = await api("/api/settings", { method: "PUT", body: patch });
    state.settings = res.settings;
    renderCostInfo(res.cost);
    el.asrLabel.textContent = shortAsrName(res.settings.asr);
    updateCaptureSourceBadge(res.settings.asr?.capture_source || "mic");
    updateStatusBarAiLabel(res.settings);
    applyFuriganaVisibility(res.settings.asr.enable_furigana !== false);
    el.settingsModal.classList.add("hidden");
  } catch (err) {
    showAlert(`保存设置失败：${err.message}`);
  }
});

function formatTokensShort(n) {
  const v = Math.max(0, Number(n) || 0);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 1000) return `${(v / 1000).toFixed(1)}k`;
  return String(Math.round(v));
}

function formatResetTime(isoStr) {
  if (!isoStr) return "";
  try {
    const dt = new Date(isoStr);
    if (Number.isNaN(dt.getTime())) return isoStr;
    const diffMs = dt.getTime() - Date.now();
    if (diffMs <= 0) return "即将刷新";
    const mins = Math.round(diffMs / 60000);
    const days = Math.floor(mins / 1440);
    const hrs = Math.floor((mins % 1440) / 60);
    const remM = mins % 60;
    if (days > 0) return `${days} 天 ${hrs} 小时后重置`;
    if (hrs > 0) return `${hrs} 小时 ${remM} 分钟后重置`;
    return `${remM} 分钟后重置`;
  } catch {
    return isoStr;
  }
}

const USAGE_TASK_META = [
  { key: "proofread", label: "✨ 实时改写（增量）" },
  { key: "reproofread", label: "🔄 手动重改" },
  { key: "lookup", label: "🔍 划词与追问" },
  { key: "summary", label: "📝 课后总结" },
  { key: "deeptutor_quiz", label: "🎓 DeepTutor 出题" },
];

function renderAiUsageUI(usage) {
  state.aiUsage = usage || null;
  const totals = usage?.totals || {
    calls: 0,
    input_tokens: 0,
    output_tokens: 0,
    thinking_tokens: 0,
    cache_read_tokens: 0,
    total_tokens: 0,
    cache_hit_rate: 0,
  };
  const byTask = usage?.by_task || {};

  // Update bottom status bar pill immediately
  if (el.statusTokenText) {
    const totalShown = totals.total_tokens || 0;
    const hitRate = totals.cache_hit_rate || 0;
    el.statusTokenText.textContent =
      totalShown > 0
        ? `Token ${formatTokensShort(totalShown)}${hitRate > 0 ? ` · 缓存 ${hitRate}%` : ""}`
        : "Token 0 · 查额度";
  }
  if (el.btnUsagePanel) {
    const tipParts = USAGE_TASK_META.map((m) => {
      const s = byTask[m.key] || {};
      return `${m.label.replace(/^[^\s]+\s*/, "")}: ${formatTokensShort(s.total_tokens || 0)} (${s.calls || 0}次)`;
    });
    el.btnUsagePanel.title = `本课 AI 消耗｜${tipParts.join(" ｜ ")}（点击查看详情与反重力账号额度）`;
  }

  // Update modal table if elements exist
  const kCalls = document.getElementById("usage-kpi-calls");
  if (kCalls) kCalls.textContent = String(totals.calls || 0);
  const kIn = document.getElementById("usage-kpi-input");
  if (kIn) kIn.textContent = formatTokensShort(totals.input_tokens || 0);
  const kCache = document.getElementById("usage-kpi-cache");
  if (kCache) kCache.textContent = formatTokensShort(totals.cache_read_tokens || 0);
  const kOut = document.getElementById("usage-kpi-output");
  if (kOut) {
    kOut.textContent = `${formatTokensShort(totals.output_tokens || 0)} / ${formatTokensShort(totals.thinking_tokens || 0)}`;
  }
  const cPill = document.getElementById("usage-cache-pill");
  if (cPill) cPill.textContent = `缓存命中率 ${totals.cache_hit_rate || 0}%`;

  const tbody = document.getElementById("usage-task-tbody");
  if (tbody) {
    tbody.innerHTML = USAGE_TASK_META.map((m) => {
      const s = byTask[m.key] || {};
      const outTxt = `${formatTokensShort(s.output_tokens || 0)}${s.thinking_tokens ? `（思 ${formatTokensShort(s.thinking_tokens)}）` : ""}`;
      return `
        <tr>
          <td><strong>${escapeHtml(m.label)}</strong></td>
          <td class="mono">${s.calls || 0}</td>
          <td class="mono">${formatTokensShort(s.input_tokens || 0)}</td>
          <td class="mono">${formatTokensShort(s.cache_read_tokens || 0)}</td>
          <td class="mono">${outTxt}</td>
          <td class="mono">${Number(s.duration_sec || 0).toFixed(1)}s</td>
          <td class="mono muted-hint">${escapeHtml(s.last_model || "--")}</td>
        </tr>
      `;
    }).join("");
  }
}

function renderQuotaModalData(data) {
  state.lastQuotaData = data;
  if (data.ai_usage) renderAiUsageUI(data.ai_usage);
  const statusEl = document.getElementById("usage-quota-status");
  const groupsEl = document.getElementById("usage-quota-groups");
  if (!statusEl || !groupsEl) return;

  const q = data.quota || {};
  const deltas = data.lesson_quota_deltas || {};
  if (!q.ok) {
    statusEl.textContent = `暂无法读取反重力账号额度：${q.error || "请确认本机 agy 已登录"}`;
    groupsEl.innerHTML = "";
    return;
  }
  const tsStr = q.fetched_at ? new Date(q.fetched_at * 1000).toLocaleTimeString() : "";
  statusEl.textContent = `最近刷新：${tsStr}（每组模型共享 5 小时与每周额度，Token 越精简、缓存命中越高越省额度）`;
  groupsEl.innerHTML = (q.groups || [])
    .map((g) => {
      const titleZh =
        g.name === "Gemini Models"
          ? "Gemini 系列（Hydrogen / Neon / Carbon）"
          : g.name === "Claude and GPT models"
          ? "Claude & GPT 系列"
          : g.name;
      const bucketsHtml = (g.buckets || [])
        .map((b) => {
          const pct = Math.max(0, Math.min(100, Number(b.remaining_pct || 0)));
          const winZh = b.window === "5h" ? "5 小时剩余额度" : b.window === "weekly" ? "每周剩余额度" : b.name;
          const barCls = pct <= 15 ? "is-critical" : pct <= 35 ? "is-low" : "";
          const resetZh = formatResetTime(b.reset_time);
          const d = deltas[b.id];
          const deltaTag = d != null && d > 0 ? `<span class="quota-delta-tag">本课 -${d.toFixed(1)}%</span>` : "";
          return `
            <div class="quota-bucket">
              <div class="quota-bucket-head">
                <span>${escapeHtml(winZh)}${deltaTag}</span>
                <strong class="mono">${pct.toFixed(1)}%</strong>
              </div>
              <div class="quota-bar-track">
                <div class="quota-bar-fill ${barCls}" style="width:${pct}%"></div>
              </div>
              <div class="quota-reset-hint">${escapeHtml(resetZh || "当前满额")}</div>
            </div>
          `;
        })
        .join("");
      return `
        <div class="quota-group-card">
          <div class="quota-group-title">${escapeHtml(titleZh)}</div>
          ${bucketsHtml}
        </div>
      `;
    })
    .join("");
}

async function openUsageModal(forceRefresh = false) {
  document.getElementById("usage-modal")?.classList.remove("hidden");
  renderAiUsageUI(state.aiUsage);
  const statusEl = document.getElementById("usage-quota-status");
  if (statusEl) statusEl.textContent = forceRefresh ? "正在从反重力 CLI 刷新最新额度…" : "正在读取反重力账号额度…";
  try {
    const qs = new URLSearchParams();
    if (state.session?.id) qs.set("session_id", state.session.id);
    if (forceRefresh) qs.set("refresh", "1");
    const data = await api(`/api/usage/quota?${qs.toString()}`);
    renderQuotaModalData(data);
  } catch (err) {
    if (statusEl) statusEl.textContent = `读取额度失败：${err.message}`;
  }
}

el.btnUsagePanel?.addEventListener("click", () => openUsageModal(false));
document.getElementById("btn-refresh-quota")?.addEventListener("click", () => openUsageModal(true));

function shortAgyModel(m) {
  return String(m || "")
    .replace(/^gemini-4-/, "")
    .replace(/^gemini-pro-/, "")
    .replace(/^gemini-/, "");
}

function updateStatusBarAiLabel(s) {
  if (!el.statusAiLabel || !s) return;
  const prM = shortAgyModel(s.asr?.proofread_model || "gemini-helium");
  const prE = s.asr?.proofread_effort || "low";
  const lkM = shortAgyModel(s.lookup_llm?.model || "gemini-4-hydrogen");
  const lkE = s.lookup_llm?.reasoning_effort || "low";
  const reM = shortAgyModel(s.asr?.reproofread_model || "gemini-4-neon");
  const sumM = s.summary_follow_lookup ? lkM : shortAgyModel(s.summary_llm?.model || "gemini-4-neon");
  el.statusAiLabel.textContent = s.asr?.enable_realtime_proofread === false
    ? `划词 ${lkM}`
    : `改写 ${prM}(${prE}) · 划词 ${lkM}`;
  el.statusAiLabel.title = `实时改写：${prM}(${prE}) ｜ 手动重改：${reM} ｜ 划词追问：${lkM}(${lkE}) ｜ 课后总结：${sumM}`;
}

function applyFuriganaVisibility(show) {
  state.showFurigana = Boolean(show);
  document.body.classList.toggle("hide-furigana", !state.showFurigana);
  if (el.btnToggleFurigana) {
    el.btnToggleFurigana.classList.toggle("active", state.showFurigana);
    el.btnToggleFurigana.textContent = state.showFurigana ? "振假名 开" : "振假名 关";
  }
}

el.btnToggleFurigana?.addEventListener("click", () => {
  applyFuriganaVisibility(!state.showFurigana);
});

function renderProofreadBar(status) {
  if (!status) return;
  state.proofreadStatus = status;
  const engEl = document.getElementById("proofread-engine");
  const progEl = document.getElementById("proofread-progress");
  const autoEl = document.getElementById("proofread-auto-count");
  const pendBtn = document.getElementById("btn-jump-pending");
  const pendCnt = document.getElementById("proofread-pending-count");
  const batchBtn = document.getElementById("btn-run-pending-proofread");

  if (engEl) {
    engEl.textContent = status.enabled
      ? `实时改写与注音 · ${status.engine_label || "反重力 agy"}`
      : "实时改写已关闭（仅本地离线振假名）";
  }
  if (progEl) {
    if (!status.enabled) {
      progEl.textContent = "";
    } else if (status.paused_reason) {
      progEl.textContent = `· ${status.paused_reason}`;
    } else if (status.in_flight > 0) {
      progEl.textContent = `· ${status.in_flight} 句处理中${status.queued > 0 ? `（排队 ${status.queued}）` : ""}`;
    } else if (status.queued > 0) {
      progEl.textContent = `· 攒批等待中（${status.queued}/2 句）`;
    } else {
      progEl.textContent = "· 就绪";
    }
  }
  if (autoEl) autoEl.textContent = `已纠正 ${status.auto_applied || 0}`;
  const pendN = Number(status.pending_confirm || 0);
  if (pendCnt) pendCnt.textContent = String(pendN);
  if (pendBtn) pendBtn.classList.toggle("hidden", pendN <= 0);
  if (batchBtn) {
    const canRun = Boolean(state.session && !state.recording && state.segments.length > 0 && status.in_flight === 0);
    batchBtn.classList.toggle("hidden", !canRun);
  }
}

document.getElementById("btn-jump-pending")?.addEventListener("click", () => {
  const conflicts = state.segments.filter((s) => s.status === "refine_conflict" && s.refined_candidate);
  if (!conflicts.length) return;
  state.lastPendingJumpIdx = (state.lastPendingJumpIdx + 1) % conflicts.length;
  const target = conflicts[state.lastPendingJumpIdx];
  state.expandedConflictIds.add(target.id);
  let row = el.transcriptList.querySelector(`.segment-row[data-seg-id="${target.id}"]`);
  if (!row) {
    state.renderStartIndex = 0;
    renderTranscriptFull(false);
    row = el.transcriptList.querySelector(`.segment-row[data-seg-id="${target.id}"]`);
  } else {
    const fresh = createSegmentNode(target);
    row.replaceWith(fresh);
    row = fresh;
  }
  if (row) {
    state.autoFollow = false;
    updateBackLiveButton();
    row.scrollIntoView({ behavior: "smooth", block: "center" });
    row.classList.add("seg-row-flash");
    setTimeout(() => row.classList.remove("seg-row-flash"), 1200);
  }
});

document.getElementById("btn-run-pending-proofread")?.addEventListener("click", async () => {
  if (!state.session) return;
  const btn = document.getElementById("btn-run-pending-proofread");
  btn.disabled = true;
  btn.textContent = "校对中…";
  try {
    const res = await api(`/api/sessions/${state.session.id}/proofread-pending`, { method: "POST" });
    if (res.ok) {
      showAlert(`✅ 反重力批量校对完成（处理 ${res.processed} 句，更新 ${res.updated} 处）。`);
    } else {
      showAlert(`批量校对中断：${res.error || "未知错误"}`);
    }
  } catch (err) {
    showAlert(`批量校对失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "批量校对";
  }
});

function shortAsrName(asr) {
  if (!asr) return "本地 Qwen3 1.7B";
  return (asr.local_model || "").includes("0.6B") ? "本地 Qwen3 0.6B" : "本地 Qwen3 1.7B";
}

// --- Native Controls & UI Wiring ---

el.btnSettings.addEventListener("click", openSettingsModal);
el.alertDismiss.addEventListener("click", hideAlert);

el.btnPin.addEventListener("click", () => {
  state.alwaysOnTop = !state.alwaysOnTop;
  el.btnPin.classList.toggle("active", state.alwaysOnTop);
  postNative("setAlwaysOnTop", { enabled: state.alwaysOnTop });
});

el.btnFinder.addEventListener("click", async () => {
  if (!state.session) return;
  if (!postNative("openInFinder", { path: state.session.dir_path })) {
    await api(`/api/sessions/${state.session.id}/open-finder`, { method: "POST" }).catch(() => {});
  }
});

document.querySelectorAll(".tab-btn").forEach((b) => {
  b.addEventListener("click", () => switchTab(b.dataset.tab));
});

document.querySelectorAll(".close-modal").forEach((b) => {
  b.addEventListener("click", () => {
    document.getElementById(b.dataset.close).classList.add("hidden");
  });
});

// Resizer between transcript & right panel
(() => {
  const resizer = document.getElementById("pane-resizer");
  const leftPane = document.querySelector(".pane-transcript");
  const rightPane = document.querySelector(".pane-right");
  let dragging = false;
  resizer.addEventListener("mousedown", () => (dragging = true));
  document.addEventListener("mouseup", () => (dragging = false));
  document.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const total = window.innerWidth;
    const leftRatio = Math.max(0.32, Math.min(0.72, e.clientX / total));
    leftPane.style.flex = `${leftRatio}`;
    rightPane.style.flex = `${1 - leftRatio}`;
  });
})();

// --- WebSocket Real-Time Channel ---

function connectWS() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const qs = new URLSearchParams();
  if (TOKEN) qs.set("token", TOKEN);
  if (state.lastSeq > 0) {
    qs.set("last_seq", String(state.lastSeq));
    qs.set("epoch", state.epoch);
  }
  const qStr = qs.toString();
  const ws = new WebSocket(`${proto}//${location.host}/ws${qStr ? `?${qStr}` : ""}`);
  state.ws = ws;
  state.lastWsMessageTs = Date.now();

  ws.onmessage = (ev) => {
    if (state.ws !== ws) return;
    state.lastWsMessageTs = Date.now();
    let msg;
    try {
      msg = JSON.parse(ev.data);
    } catch {
      return;
    }
    if (msg.seq && Number(msg.seq) > state.lastSeq) {
      state.lastSeq = Number(msg.seq);
    }
    handleEvent(msg);
  };

  ws.onclose = (ev) => {
    if (state.ws !== ws) return; // already replaced
    if (ev.code === 4401 || ev.code === 4403) {
      showAlert("与 Mac 的连接已失效。请在 Mac 端开启 iPad 协作，并重新扫描二维码。");
      setTimeout(connectWS, 10000);
      return;
    }
    setTimeout(connectWS, 1500);
  };
}

// The Mac sends something every 0.5 s. Silence means a dead connection that never reported closing,
// which is common after an iPad wakes up.
function reconnectIfSilent() {
  if (!state.ws || state.ws.readyState > WebSocket.OPEN) return;
  if (Date.now() - state.lastWsMessageTs < 6000) return;
  const stale = state.ws;
  connectWS();
  stale.close();
}
setInterval(reconnectIfSilent, 2000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) reconnectIfSilent();
});

// Some events are gone for good (long sleep, restarted backend): fetch the session again.
// Rows are merged in, so a selection the user is making stays where it is.
async function resyncSession() {
  try {
    const boot = await api("/api/bootstrap");
    const target = (boot.recording && boot.active_session_id) || state.session?.id || boot.latest_session_id;
    if (!target) return;
    if (!state.session || state.session.id !== target) {
      await loadSession(target);
      return;
    }
    const data = await api(`/api/sessions/${target}`);
    const known = new Map(state.segments.map((s) => [s.id, s]));
    for (const seg of data.segments || []) {
      const old = known.get(seg.id);
      const same = old && ["version", "status", "text", "edited_text", "ruby_text", "refined_candidate"].every((k) => old[k] === seg[k]);
      if (!same) appendSegmentLive(seg);
    }
    state.session = data.session;
    state.recording = Boolean(data.is_active_recording);
    state.events = data.events || [];
    state.lookups = data.lookups || [];
    state.summaries = data.summaries || [];
    state.activeSummary = state.summaries[0] || state.activeSummary;
    renderHandoutUI(data.handout || { text: "", terms: [] });
    if (data.proofread) renderProofreadBar(data.proofread);
    if (data.ai_usage) renderAiUsageUI(data.ai_usage);
    updateRecordingButtons();
    renderLookupsList();
    renderActiveLookup();
    renderSummary();
  } catch (err) {
    showAlert(`重新同步失败，稍后自动重试：${err.message}`);
    setTimeout(resyncSession, 3000);
  }
}

function handleEvent(msg) {
  switch (msg.type) {
    case "hello":
      if (state.epoch !== msg.epoch) {
        state.epoch = msg.epoch;
        state.lastSeq = 0; // numbering restarted with the backend
      }
      break;

    case "resync":
      resyncSession();
      break;

    case "metrics": {
      if (state.session && msg.session_id === state.session.id && state.recording !== Boolean(msg.recording)) {
        state.recording = Boolean(msg.recording);
        updateRecordingButtons();
      }
      if (msg.capture_source) {
        updateCaptureSourceBadge(msg.capture_source);
      }
      el.recTimer.textContent = formatTs(msg.duration_sec || 0);
      const pct = Math.min(100, Math.max(4, Math.round((msg.rms || 0) * 600)));
      el.levelBar.style.width = `${pct}%`;
      if (msg.recording) {
        el.recDot.className = msg.recorder_problem ? "dot dot-warn" : "dot dot-rec";
        el.recSaved.textContent = msg.recorder_problem
          ? "⚠️ 录音中断，恢复中"
          : msg.last_saved_ago_sec != null ? `${Math.round(msg.last_saved_ago_sec)}s 前落盘` : "录制中";
        if (
          IS_IPAD_MODE &&
          msg.session_id &&
          (!state.session || state.session.id !== msg.session_id) &&
          !state._autoSwitchingSession
        ) {
          state._autoSwitchingSession = true;
          loadSession(msg.session_id).finally(() => {
            state._autoSwitchingSession = false;
          });
        }
      } else {
        el.recDot.className = "dot dot-idle";
        el.recSaved.textContent = state.session ? "已停录" : "未开录";
      }
      if (msg.disk_free_gb != null && msg.disk_free_gb >= 0) {
        el.diskFree.textContent = `${msg.disk_free_gb.toFixed(1)} GB`;
      }
      el.asrLabel.textContent = msg.asr_engine_label || el.asrLabel.textContent;
      if (msg.asr_state === "loading") {
        el.asrDot.className = "dot dot-warn";
        el.asrLag.textContent = "模型预热中…";
      } else if (msg.asr_state === "ready" || msg.asr_state === "running") {
        el.asrDot.className = "dot dot-ok";
        const lag = Number(msg.asr_lag_sec || 0);
        el.asrLag.textContent = msg.recording ? `落后 ${lag.toFixed(1)}s` : "已就绪";
      } else if (msg.asr_state === "error") {
        el.asrDot.className = "dot dot-warn";
        el.asrLag.textContent = "异常重启中";
      }
      const gapSec = Number(msg.pending_gap_sec || 0);
      el.asrGap.classList.toggle("hidden", gapSec < 1);
      el.asrGap.textContent = `待补 ${Math.round(gapSec)}s`;

      // Sync lightweight telemetry to macOS menu bar every ~1s
      const now = Date.now();
      if (now - state.lastMenuSyncTs > 900) {
        state.lastMenuSyncTs = now;
        postNative("menuStatus", {
          recording: Boolean(msg.recording),
          timer: formatTs(msg.duration_sec || 0),
          lag: Number(msg.asr_lag_sec || 0).toFixed(1),
          asrLabel: msg.asr_engine_label || "",
        });
      }
      break;
    }

    case "session_started":
      if (msg.session && (!state.session || state.session.id !== msg.session.id)) {
        state._autoSwitchingSession = true;
        loadSession(msg.session.id).finally(() => {
          state._autoSwitchingSession = false;
        });
      }
      break;

    case "session_deleted":
      if (msg.session_id) {
        cachedSessionsList = cachedSessionsList.filter((x) => x.id !== msg.session_id);
        if (!el.sessionsModal.classList.contains("hidden")) {
          renderSessionsList(document.getElementById("sessions-search")?.value || "");
        }
        if (state.session && state.session.id === msg.session_id) {
          clearCurrentSessionView();
        }
      }
      break;

    case "segment":
      if (state.session && msg.session_id === state.session.id) {
        appendSegmentLive(msg.segment);
      }
      break;

    case "session_event":
      if (state.session && msg.session_id === state.session.id && msg.event) {
        if (!state.events.some((e) => e.id === msg.event.id)) {
          state.events.push(msg.event);
          if (!state.searchQuery.trim() && !state.selectionFrozen && !state.isMouseSelecting && !state.isButtonPressing) {
            el.transcriptList.appendChild(createEventNode(msg.event));
            if (state.autoFollow) {
              el.transcriptScroll.scrollTop = el.transcriptScroll.scrollHeight;
            }
          }
        }
      }
      break;

    case "proofread_status":
      if (!msg.session_id || (state.session && msg.session_id === state.session.id)) {
        const prevBusy = new Set(state.proofreadStatus?.in_flight_ids || []);
        const nextBusy = new Set(msg.in_flight_ids || []);
        renderProofreadBar(msg);
        // Patch busy indicator in place so active clicks/buttons/inline editors are never wiped out
        for (const sid of new Set([...prevBusy, ...nextBusy])) {
          if (prevBusy.has(sid) !== nextBusy.has(sid)) {
            syncRowBusyState(sid);
          }
        }
      }
      break;

    case "segment_updated":
      if (state.session && msg.session_id === state.session.id && msg.segment) {
        applySegmentUpdate(msg.segment);
        if (state.activeLookupId) renderActiveLookup();
      }
      break;

    case "segment_merged":
      if (state.session && msg.session_id === state.session.id && msg.kept) {
        applySegmentMerged(msg.kept, msg.removed_id, false);
        if (state.activeLookupId) renderActiveLookup();
      }
      break;

    case "segment_split":
      if (state.session && msg.session_id === state.session.id && Array.isArray(msg.segments)) {
        applySegmentSplit(msg.original_id, msg.segments, false);
        if (state.activeLookupId) renderActiveLookup();
      }
      break;

    case "handout_updated":
      if (!msg.session_id || (state.session && msg.session_id === state.session.id)) {
        renderHandoutUI(msg.handout);
      }
      break;

    case "draft":
      if (state.session && msg.session_id === state.session.id) {
        updateDraftLive(msg.draft);
      }
      break;

    case "lookup_update":
      if (state.session && msg.session_id === state.session.id) {
        upsertLookup(msg.lookup);
      }
      break;

    case "summary_progress":
      if (state.session && msg.session_id === state.session.id) {
        el.summaryProgress.textContent = msg.stage || "正在整理课堂笔记…";
        el.summaryProgress.classList.remove("hidden");
        if (msg.markdown != null) {
          state.activeSummary = { ...(state.activeSummary || {}), markdown: msg.markdown, status: "running" };
          renderSummary();
        }
      }
      break;

    case "summary_update":
      if (state.session && msg.session_id === state.session.id) {
        state.activeSummary = msg.summary;
        renderSummary();
      }
      break;

    case "ai_usage":
      if (!msg.session_id || (state.session && msg.session_id === state.session.id)) {
        renderAiUsageUI(msg.usage);
      }
      break;

    case "alert":
      if (msg.message) showAlert(msg.message);
      break;
  }
}

function applySegmentUpdate(seg, force = false) {
  const idx = state.segments.findIndex((s) => s.id === seg.id);
  if (idx >= 0) {
    state.segments[idx] = { ...state.segments[idx], ...seg };
  }
  if (!force && (state.selectionFrozen || state.isMouseSelecting || state.isButtonPressing)) {
    state.pendingUpdatedIds.add(seg.id);
    return;
  }
  state.pendingUpdatedIds.delete(seg.id);
  const row = el.transcriptList.querySelector(`.segment-row[data-seg-id="${seg.id}"]`);
  if (row) {
    const sc = el.transcriptScroll;
    const scrollTopBefore = sc.scrollTop;
    const rowRect = row.getBoundingClientRect();
    const scRect = sc.getBoundingClientRect();
    const isAboveView = !state.autoFollow && rowRect.bottom <= scRect.top + 8;
    const oldH = row.offsetHeight;

    const fresh = createSegmentNode(state.segments[idx] || seg);
    row.replaceWith(fresh);

    // Keep the currently viewed rows anchored when a sentence above expands/collapses
    if (isAboveView) {
      const delta = fresh.offsetHeight - oldH;
      if (delta !== 0) sc.scrollTop = Math.max(0, scrollTopBefore + delta);
    }
  }
}

function applySegmentMerged(keptSeg, removedId, force = false) {
  const remIdx = state.segments.findIndex((s) => s.id === removedId);
  if (remIdx >= 0) {
    state.segments.splice(remIdx, 1);
  }
  const keptIdx = state.segments.findIndex((s) => s.id === keptSeg.id);
  if (keptIdx >= 0) {
    state.segments[keptIdx] = { ...state.segments[keptIdx], ...keptSeg };
  }
  el.transcriptCount.textContent = `${state.segments.length} 句`;
  if (!force && (state.selectionFrozen || state.isMouseSelecting)) return;
  const remRow = el.transcriptList.querySelector(`.segment-row[data-seg-id="${removedId}"]`);
  if (remRow) remRow.remove();
  const keptRow = el.transcriptList.querySelector(`.segment-row[data-seg-id="${keptSeg.id}"]`);
  if (keptRow) {
    const fresh = createSegmentNode(state.segments[keptIdx] || keptSeg);
    keptRow.replaceWith(fresh);
  }
}

function applySegmentSplit(originalId, newSegments, force = false) {
  if (!Array.isArray(newSegments) || newSegments.length < 2) return;
  const idx = state.segments.findIndex((s) => s.id === originalId);
  if (idx >= 0) {
    // Avoid duplicating if already split
    const nextAlreadyExists = state.segments.some((s) => s.id === newSegments[1].id);
    if (nextAlreadyExists) {
      state.segments[idx] = { ...state.segments[idx], ...newSegments[0] };
    } else {
      state.segments.splice(idx, 1, ...newSegments);
    }
  }
  el.transcriptCount.textContent = `${state.segments.length} 句`;
  if (!force && (state.selectionFrozen || state.isMouseSelecting)) return;
  const origRow = el.transcriptList.querySelector(`.segment-row[data-seg-id="${originalId}"]`);
  if (origRow) {
    const firstNode = createSegmentNode(newSegments[0]);
    origRow.replaceWith(firstNode);
    let anchor = firstNode;
    for (let i = 1; i < newSegments.length; i++) {
      const existing = el.transcriptList.querySelector(`.segment-row[data-seg-id="${newSegments[i].id}"]`);
      if (existing) {
        const repl = createSegmentNode(newSegments[i]);
        existing.replaceWith(repl);
        anchor = repl;
      } else {
        const node = createSegmentNode(newSegments[i]);
        anchor.after(node);
        anchor = node;
      }
    }
  }
}

// --- Handout OCR & Live Hotword Injection ---

function renderHandoutUI(handout) {
  const text = handout?.text || "";
  const terms = handout?.terms || [];
  state.currentHandoutTerms = [...terms];
  const badge = document.getElementById("handout-count-badge");
  if (badge) badge.textContent = `${terms.length}词`;
  const ta = document.getElementById("handout-textarea");
  if (ta) ta.value = text;
  const wrap = document.getElementById("handout-terms-wrap");
  if (wrap) {
    if (!terms.length) {
      wrap.innerHTML = `<span class="muted-hint">尚未提取热词——粘贴或拖入讲义截图后自动识别（上限 30 词，点 × 可移除）</span>`;
    } else {
      wrap.innerHTML = "";
      terms.forEach((t, i) => {
        const chip = document.createElement("span");
        chip.className = "term-chip";
        chip.innerHTML = `<span>${escapeHtml(t)}</span><button class="term-chip-del" title="移除此热词">×</button>`;
        chip.querySelector(".term-chip-del").addEventListener("click", async () => {
          const next = state.currentHandoutTerms.filter((_, idx) => idx !== i);
          const qs = state.session ? `?session_id=${encodeURIComponent(state.session.id)}` : "";
          try {
            const res = await api(`/api/handout/terms${qs}`, { method: "PUT", body: { terms: next } });
            renderHandoutUI(res);
          } catch (err) {
            showAlert(`更新热词失败：${err.message}`);
          }
        });
        wrap.appendChild(chip);
      });
    }
  }
}

async function openHandoutModal() {
  document.getElementById("handout-modal").classList.remove("hidden");
  document.getElementById("handout-ocr-status").textContent = "";
  try {
    const qs = state.session ? `?session_id=${encodeURIComponent(state.session.id)}` : "";
    const data = await api(`/api/handout${qs}`);
    renderHandoutUI(data);
  } catch (err) {
    showAlert(`加载讲义失败：${err.message}`);
  }
}

async function uploadHandoutImageFile(file) {
  const statusEl = document.getElementById("handout-ocr-status");
  statusEl.textContent = `正在离线 OCR 识别「${file.name || "截图"}」…`;
  try {
    const b64 = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(new Error("读取图片失败"));
      reader.readAsDataURL(file);
    });
    const qs = state.session ? `?session_id=${encodeURIComponent(state.session.id)}` : "";
    const res = await api(`/api/handout/image${qs}`, {
      method: "POST",
      body: { image_base64: b64, filename: file.name || "slide.png" },
    });
    renderHandoutUI(res);
    statusEl.textContent = `✅ 识别成功，已提取 ${res.terms?.length || 0} 个本课热词并实时注入转写！`;
  } catch (err) {
    statusEl.textContent = `❌ ${err.message}`;
  }
}

document.getElementById("btn-handout")?.addEventListener("click", openHandoutModal);
document.getElementById("btn-pick-handout-img")?.addEventListener("click", () => {
  document.getElementById("handout-file-input")?.click();
});
document.getElementById("handout-file-input")?.addEventListener("change", async (e) => {
  const files = Array.from(e.target.files || []);
  for (const f of files) {
    await uploadHandoutImageFile(f);
  }
  e.target.value = "";
});

(() => {
  const dz = document.getElementById("handout-dropzone");
  if (!dz) return;
  dz.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("dragover");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", async (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    const files = Array.from(e.dataTransfer?.files || []).filter((f) => f.type.startsWith("image/"));
    for (const f of files) {
      await uploadHandoutImageFile(f);
    }
  });
})();

// Support Cmd+V pasting screenshots directly when Handout modal is open
document.addEventListener("paste", async (e) => {
  const modal = document.getElementById("handout-modal");
  if (!modal || modal.classList.contains("hidden")) return;
  const items = Array.from(e.clipboardData?.items || []);
  const imgItem = items.find((it) => it.type && it.type.startsWith("image/"));
  if (!imgItem) return;
  e.preventDefault();
  const file = imgItem.getAsFile();
  if (file) await uploadHandoutImageFile(file);
});

document.getElementById("btn-save-handout")?.addEventListener("click", async () => {
  const text = document.getElementById("handout-textarea").value;
  const qs = state.session ? `?session_id=${encodeURIComponent(state.session.id)}` : "";
  try {
    const res = await api(`/api/handout${qs}`, { method: "PUT", body: { text } });
    renderHandoutUI(res);
    document.getElementById("handout-ocr-status").textContent = `✅ 已保存并热注入 ${res.terms?.length || 0} 个词汇！`;
  } catch (err) {
    showAlert(`保存讲义失败：${err.message}`);
  }
});

document.getElementById("btn-clear-handout")?.addEventListener("click", async () => {
  const qs = state.session ? `?session_id=${encodeURIComponent(state.session.id)}` : "";
  try {
    const res = await api(`/api/handout${qs}`, { method: "PUT", body: { text: "" } });
    renderHandoutUI(res);
    document.getElementById("handout-ocr-status").textContent = "已清空本课讲义";
  } catch (err) {
    showAlert(`清空失败：${err.message}`);
  }
});

// --- iPad LAN Companion & Snap-Board-to-Timeline ---

async function compressImageToDataUrl(file, maxSide = 1600, quality = 0.85) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    const reader = new FileReader();
    reader.onload = () => {
      img.onload = () => {
        let w = img.width;
        let h = img.height;
        if (Math.max(w, h) > maxSide) {
          const ratio = maxSide / Math.max(w, h);
          w = Math.round(w * ratio);
          h = Math.round(h * ratio);
        }
        const canvas = document.createElement("canvas");
        canvas.width = w;
        canvas.height = h;
        const ctx = canvas.getContext("2d");
        ctx.drawImage(img, 0, 0, w, h);
        resolve(canvas.toDataURL("image/jpeg", quality));
      };
      img.onerror = () => resolve(String(reader.result || ""));
      img.src = String(reader.result || "");
    };
    reader.onerror = () => reject(new Error("读取图片失败"));
    reader.readAsDataURL(file);
  });
}

document.getElementById("btn-snap-board")?.addEventListener("click", () => {
  if (!state.session) {
    showAlert("请先点击「开始上课」或打开一节课后再拍板书。");
    return;
  }
  document.getElementById("board-snap-input")?.click();
});

document.getElementById("board-snap-input")?.addEventListener("change", async (e) => {
  const file = e.target.files?.[0];
  e.target.value = "";
  if (!file || !state.session) return;
  const btn = document.getElementById("btn-snap-board");
  const oldText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "📷 上传识别中…";
  try {
    const b64 = await compressImageToDataUrl(file, 1600, 0.85);
    const res = await api(`/api/sessions/${state.session.id}/snapshots`, {
      method: "POST",
      body: { image_base64: b64, filename: "board.jpg" },
    });
    const termCount = (res.terms || []).length;
    showAlert(
      termCount > 0
        ? `📷 板书已按当前时间戳钉入字幕流，并提取 ${termCount} 个热词注入转写！`
        : "📷 板书已按当前时间戳钉入字幕流！"
    );
  } catch (err) {
    showAlert(`拍板书上传失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = oldText;
  }
});

function renderIpadLanInfo(info) {
  const chk = document.getElementById("ipad-lan-toggle");
  const box = document.getElementById("ipad-qr-box");
  if (chk) chk.checked = Boolean(info.enabled);
  const btnSync = document.getElementById("btn-ipad-sync");
  if (btnSync) btnSync.classList.toggle("active", Boolean(info.enabled));
  if (!box) return;
  box.classList.toggle("hidden", !info.enabled);
  if (info.enabled) {
    const qrImg = document.getElementById("ipad-qr-img");
    if (qrImg && info.qr_base64) {
      qrImg.src = `data:image/png;base64,${info.qr_base64}`;
    }
    const urlEl = document.getElementById("ipad-primary-url");
    if (urlEl) urlEl.textContent = info.primary_url || "未检测到局域网 IP（请确认已连 Wi-Fi 或手机热点）";
    const altEl = document.getElementById("ipad-alt-urls");
    if (altEl) {
      if ((info.urls || []).length > 1) {
        altEl.textContent = `其他备选地址：${info.urls.slice(1).join("  |  ")}`;
      } else {
        altEl.textContent = "提示：若教室公共 Wi-Fi 开启了设备隔离，可连同一手机热点或用 Type-C 线直连 Mac 后点「刷新网络地址」。";
      }
    }
  }
}

async function openIpadModal() {
  document.getElementById("ipad-modal").classList.remove("hidden");
  try {
    const info = await api("/api/lan/info");
    renderIpadLanInfo(info);
  } catch (err) {
    showAlert(`获取局域网信息失败：${err.message}`);
  }
}

document.getElementById("btn-ipad-sync")?.addEventListener("click", openIpadModal);

document.getElementById("ipad-lan-toggle")?.addEventListener("change", async (e) => {
  try {
    const info = await api("/api/lan/toggle", {
      method: "POST",
      body: { enabled: e.target.checked },
    });
    renderIpadLanInfo(info);
  } catch (err) {
    showAlert(`切换 iPad 协作失败：${err.message}`);
  }
});

document.getElementById("btn-refresh-ipad-qr")?.addEventListener("click", async () => {
  try {
    const info = await api("/api/lan/info");
    renderIpadLanInfo(info);
  } catch (err) {
    showAlert(`刷新网络地址失败：${err.message}`);
  }
});

document.getElementById("btn-copy-ipad-url")?.addEventListener("click", async () => {
  const txt = document.getElementById("ipad-primary-url")?.textContent || "";
  if (!txt.startsWith("http")) return;
  await copyTextSafe(txt);
  const b = document.getElementById("btn-copy-ipad-url");
  b.textContent = "已复制";
  setTimeout(() => (b.textContent = "复制链接"), 1200);
});

// --- DeepTutor Integration Hub ---

let dtLastProbe = null;
let dtEmbedLoadedUrl = "";

function openDeepTutorNativeWindow() {
  if (!postNative("openDeepTutorApp")) {
    api("/api/deeptutor/launch", { method: "POST" }).catch(() => {});
  }
}

async function refreshDeepTutorEmbed(forceReload = false) {
  const dot = document.getElementById("dt-embed-dot");
  const stText = document.getElementById("dt-embed-status-text");
  const offlineBox = document.getElementById("dt-embed-offline");
  const frame = document.getElementById("dt-embed-frame");
  const hint = document.getElementById("dt-embed-launch-hint");
  if (!frame || !offlineBox) return;

  if (stText) stText.textContent = "正在检测本机 Open DeepTutor…";
  try {
    const dtCfg = state.settings?.deeptutor || {};
    const qs = dtCfg.base_url ? `?base_url=${encodeURIComponent(dtCfg.base_url)}` : "";
    const info = await api(`/api/deeptutor/status${qs}`);
    dtLastProbe = info;
    if (info.online) {
      const targetUrl = info.web_url || "http://127.0.0.1:18802";
      if (dot) dot.className = "dot dot-ok";
      if (stText) stText.textContent = `Open DeepTutor 已连接（${targetUrl}）`;
      offlineBox.classList.add("hidden");
      frame.classList.remove("hidden");
      if (forceReload || dtEmbedLoadedUrl !== targetUrl) {
        dtEmbedLoadedUrl = targetUrl;
        frame.src = targetUrl;
      }
      if (hint) hint.textContent = "";
    } else {
      if (dot) dot.className = "dot dot-warn";
      if (stText) stText.textContent = "Open DeepTutor 当前未运行";
      frame.classList.add("hidden");
      offlineBox.classList.remove("hidden");
      if (hint) hint.textContent = info.error || "";
    }
  } catch (err) {
    if (dot) dot.className = "dot dot-warn";
    if (stText) stText.textContent = "检测 DeepTutor 失败";
    frame.classList.add("hidden");
    offlineBox.classList.remove("hidden");
    if (hint) hint.textContent = err.message;
  }
}

document.getElementById("btn-dt-embed-sync")?.addEventListener("click", openDeepTutorModal);
document.getElementById("btn-dt-embed-reload")?.addEventListener("click", () => refreshDeepTutorEmbed(true));
document.getElementById("btn-dt-embed-retry")?.addEventListener("click", () => refreshDeepTutorEmbed(true));
document.getElementById("btn-dt-embed-open-app")?.addEventListener("click", openDeepTutorNativeWindow);

document.getElementById("btn-dt-embed-launch")?.addEventListener("click", async () => {
  const btn = document.getElementById("btn-dt-embed-launch");
  const hint = document.getElementById("dt-embed-launch-hint");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/deeptutor/launch", { method: "POST" });
    if (!res.ok) {
      if (hint) hint.textContent = res.error || "启动 Open DeepTutor 失败";
      return;
    }
    if (hint) hint.textContent = "正在启动 Open DeepTutor，等待本地服务就绪（约 5–12 秒）…";
    for (let i = 0; i < 15; i++) {
      await new Promise((r) => setTimeout(r, 2000));
      const dtCfg = state.settings?.deeptutor || {};
      const qs = dtCfg.base_url ? `?base_url=${encodeURIComponent(dtCfg.base_url)}` : "";
      const info = await api(`/api/deeptutor/status${qs}`);
      if (info.online) {
        await refreshDeepTutorEmbed(true);
        return;
      }
    }
    if (hint) hint.textContent = "启动耗时较长，若 Open DeepTutor 已打开请点右侧「🔄 重新检测」。";
  } catch (err) {
    if (hint) hint.textContent = `启动失败：${err.message}`;
  } finally {
    if (btn) btn.disabled = false;
  }
});

document.getElementById("btn-dt-open-web")?.addEventListener("click", (e) => {
  const href = e.currentTarget?.getAttribute("href") || "http://127.0.0.1:18802";
  if (postNative("openExternalURL", { url: href })) {
    e.preventDefault();
  }
});

function renderDeepTutorStatus(info) {
  dtLastProbe = info || null;
  const dot = document.getElementById("dt-status-dot");
  const text = document.getElementById("dt-status-text");
  const btnLaunch = document.getElementById("btn-dt-launch");
  const btnOpenWeb = document.getElementById("btn-dt-open-web");
  const mcpBadge = document.getElementById("dt-mcp-badge");
  const mcpDetail = document.getElementById("dt-mcp-detail");
  const btnMcp = document.getElementById("btn-dt-register-mcp");
  const kbList = document.getElementById("dt-kb-list");
  const nbList = document.getElementById("dt-notebook-list");

  if (!info) return;
  if (info.online) {
    if (dot) dot.className = "dot dot-ok";
    if (text) text.textContent = `DeepTutor 已在线（${info.base_url}）`;
    btnLaunch?.classList.add("hidden");
    if (btnOpenWeb) {
      btnOpenWeb.href = info.web_url || "http://127.0.0.1:18802";
      btnOpenWeb.classList.remove("hidden");
    }
  } else {
    if (dot) dot.className = "dot dot-warn";
    if (text) text.textContent = info.error || "DeepTutor 当前未运行";
    btnLaunch?.classList.toggle("hidden", !info.app_installed);
    btnOpenWeb?.classList.add("hidden");
  }

  // Populate datalists from live DeepTutor KBs & Notebooks
  if (kbList) {
    kbList.innerHTML = (info.kbs || [])
      .filter((k) => !k.read_only)
      .map((k) => `<option value="${escapeHtml(k.name)}"></option>`)
      .join("");
  }
  if (nbList) {
    nbList.innerHTML = (info.notebooks || [])
      .map((n) => `<option value="${escapeHtml(n.name)}"></option>`)
      .join("");
  }

  // MCP status badge
  if (mcpBadge && mcpDetail) {
    if (!info.online) {
      mcpBadge.textContent = "等待服务上线";
      if (btnMcp) btnMcp.disabled = true;
    } else if (info.mcp_registered) {
      const st = info.mcp_status || {};
      const toolsCount = Array.isArray(st.tools) ? st.tools.length : Number(st.tool_count || 0);
      const stateStr = String(st.status || st.state || "connected");
      mcpBadge.textContent = toolsCount > 0 ? `已接入 · ${toolsCount} 个工具` : `已注册 (${stateStr})`;
      mcpDetail.textContent = `KotoNote MCP Server (${info.mcp_server_name || "kotonote"}) 已接入 DeepTutor。在 DeepTutor 对话里直接问「老师哪节课讲过…」即可反查历史原话与板书！`;
      if (btnMcp) {
        btnMcp.disabled = false;
        btnMcp.textContent = "🔄 重新注册 / 刷新 MCP";
      }
    } else {
      mcpBadge.textContent = "未接入";
      mcpDetail.textContent = "点击右侧按钮一键把 KotoNote 本地 MCP Server 写入 DeepTutor，无需手改配置，立即支持在 DeepTutor 对话中检索所有日语课原话与时间戳。";
      if (btnMcp) {
        btnMcp.disabled = false;
        btnMcp.textContent = "🔌 一键接入 MCP";
      }
    }
  }
}

async function refreshDeepTutorStatus() {
  const urlInput = document.getElementById("dt-base-url");
  const baseUrl = (urlInput?.value || "").trim();
  const text = document.getElementById("dt-status-text");
  if (text) text.textContent = "正在检测本机 Open DeepTutor…";
  try {
    const qs = baseUrl ? `?base_url=${encodeURIComponent(baseUrl)}` : "";
    const info = await api(`/api/deeptutor/status${qs}`);
    renderDeepTutorStatus(info);
  } catch (err) {
    renderDeepTutorStatus({ online: false, error: `检测失败：${err.message}` });
  }
}

async function openDeepTutorModal() {
  const modal = document.getElementById("deeptutor-modal");
  if (!modal) return;
  modal.classList.remove("hidden");

  const dtCfg = state.settings?.deeptutor || {};
  const setVal = (id, val) => {
    const node = document.getElementById(id);
    if (node && val !== undefined && val !== null) node.value = String(val);
  };
  const setChk = (id, val) => {
    const node = document.getElementById(id);
    if (node) node.checked = Boolean(val);
  };
  setVal("dt-base-url", dtCfg.base_url || "http://127.0.0.1:18801");
  setVal("dt-kb-name", dtCfg.kb_name || "日语课堂_KotoNote");
  setVal("dt-notebook-name", dtCfg.notebook_name || "KotoNote 日语课堂笔记");
  setChk("dt-sync-kb", dtCfg.sync_knowledge_base !== false);
  setChk("dt-sync-notebook", dtCfg.sync_notebook !== false);
  setChk("dt-sync-practice", dtCfg.sync_practice_quiz !== false);
  setChk("dt-sync-tasks", dtCfg.sync_task_board !== false);
  setVal("dt-quiz-count", dtCfg.quiz_count || 8);
  setVal("dt-quiz-target", dtCfg.quiz_target || "bank");
  setChk("dt-regen-quiz", false);

  const titleEl = document.getElementById("dt-lesson-title");
  const btnSync = document.getElementById("btn-dt-sync-now");
  if (state.session) {
    if (titleEl) titleEl.textContent = `当前课程：${state.session.title}（${state.segments.length} 句 / ${state.lookups.length} 疑难）`;
    if (btnSync) btnSync.disabled = false;
  } else {
    if (titleEl) titleEl.textContent = "尚未选中课程（请先在「📚 课程」打开或录制一节课）";
    if (btnSync) btnSync.disabled = true;
  }
  const resBox = document.getElementById("dt-sync-results");
  if (resBox) {
    resBox.classList.add("hidden");
    resBox.innerHTML = "";
  }
  await refreshDeepTutorStatus();
}

document.getElementById("btn-deeptutor")?.addEventListener("click", openDeepTutorModal);
document.getElementById("btn-summary-deeptutor")?.addEventListener("click", openDeepTutorModal);
document.getElementById("btn-dt-refresh")?.addEventListener("click", refreshDeepTutorStatus);

document.getElementById("btn-dt-launch")?.addEventListener("click", async () => {
  const btn = document.getElementById("btn-dt-launch");
  const text = document.getElementById("dt-status-text");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/deeptutor/launch", { method: "POST" });
    if (!res.ok) {
      showAlert(res.error || "启动 Open DeepTutor 失败");
      return;
    }
    if (text) text.textContent = res.message || "正在启动 Open DeepTutor，等待服务就绪…";
    for (let i = 0; i < 12; i++) {
      await new Promise((r) => setTimeout(r, 2000));
      const baseUrl = (document.getElementById("dt-base-url")?.value || "").trim();
      const qs = baseUrl ? `?base_url=${encodeURIComponent(baseUrl)}` : "";
      const info = await api(`/api/deeptutor/status${qs}`);
      if (info.online) {
        renderDeepTutorStatus(info);
        break;
      }
    }
  } catch (err) {
    showAlert(`启动 DeepTutor 失败：${err.message}`);
  } finally {
    if (btn) btn.disabled = false;
  }
});

document.getElementById("btn-dt-register-mcp")?.addEventListener("click", async () => {
  const btn = document.getElementById("btn-dt-register-mcp");
  const old = btn?.textContent || "🔌 一键接入 MCP";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "接入中…";
  }
  try {
    const baseUrl = (document.getElementById("dt-base-url")?.value || "").trim();
    const res = await api("/api/deeptutor/register-mcp", {
      method: "POST",
      body: { base_url: baseUrl || undefined },
    });
    if (!res.ok) {
      showAlert(`MCP 接入失败：${res.error || "未知错误"}`);
    } else {
      showAlert(`🔌 ${res.message || "KotoNote MCP Server 已接入 DeepTutor！"}`);
      await refreshDeepTutorStatus();
    }
  } catch (err) {
    showAlert(`MCP 接入失败：${err.message}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      if (btn.textContent === "接入中…") btn.textContent = old;
    }
  }
});

document.getElementById("btn-dt-sync-now")?.addEventListener("click", async () => {
  if (!state.session) return;
  const btn = document.getElementById("btn-dt-sync-now");
  const resBox = document.getElementById("dt-sync-results");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "同步与出题中（可能需要 10–30 秒）…";
  }
  if (resBox) {
    resBox.classList.remove("hidden");
    resBox.innerHTML = `<div class="dt-result-row is-skipped">⏳ 正在整理本课 Markdown、上传知识库、写入笔记本并生成日语练习题，请稍候…</div>`;
  }
  try {
    const body = {
      base_url: (document.getElementById("dt-base-url")?.value || "").trim() || undefined,
      kb_name: (document.getElementById("dt-kb-name")?.value || "").trim() || undefined,
      notebook_name: (document.getElementById("dt-notebook-name")?.value || "").trim() || undefined,
      sync_knowledge_base: Boolean(document.getElementById("dt-sync-kb")?.checked),
      sync_notebook: Boolean(document.getElementById("dt-sync-notebook")?.checked),
      sync_practice_quiz: Boolean(document.getElementById("dt-sync-practice")?.checked),
      sync_task_board: Boolean(document.getElementById("dt-sync-tasks")?.checked),
      quiz_count: Number(document.getElementById("dt-quiz-count")?.value || 8),
      quiz_target: document.getElementById("dt-quiz-target")?.value || "bank",
      regenerate_quiz: Boolean(document.getElementById("dt-regen-quiz")?.checked),
    };
    const data = await api(`/api/sessions/${state.session.id}/sync-deeptutor`, {
      method: "POST",
      body,
    });
    if (state.settings) {
      state.settings.deeptutor = { ...(state.settings.deeptutor || {}), ...body };
    }
    const labels = [
      ["knowledge_base", "📚 知识库"],
      ["notebook", "📒 笔记本"],
      ["practice", "✍️ 刷题队列"],
      ["task_board", "✅ 任务板"],
    ];
    const rows = [];
    if (data.error) {
      rows.push(`<div class="dt-result-row is-error">❌ ${escapeHtml(data.error)}</div>`);
    }
    for (const [key, title] of labels) {
      const item = (data.results || {})[key] || { status: "skipped" };
      const st = item.status || "skipped";
      const icon = st === "ok" ? "✅" : st === "error" ? "⚠️" : "⏭️";
      const cls = st === "ok" ? "is-ok" : st === "error" ? "is-error" : "is-skipped";
      const msg = item.message || item.error || "已跳过";
      rows.push(`<div class="dt-result-row ${cls}"><span>${icon}</span><span><strong>${title}：</strong>${escapeHtml(msg)}</span></div>`);
    }
    const samples = data.results?.practice?.sample_questions || [];
    if (samples.length > 0) {
      const listHtml = samples
        .map((q) => `<li>${escapeHtml(q.question)} <span class="muted-hint">（${escapeHtml(q.type)} · 答案：${escapeHtml(q.answer)}）</span></li>`)
        .join("");
      rows.push(`<div class="dt-quiz-preview"><strong>已导入练习题预览（前 ${samples.length} 题）：</strong><ol>${listHtml}</ol></div>`);
    }
    if (data.mirror_dir) {
      rows.push(`<div class="muted-hint" style="font-size:11.5px;margin-top:4px;">📁 本地纯净镜像已更新：<code>${escapeHtml(data.mirror_dir)}</code></div>`);
    }
    if (resBox) resBox.innerHTML = rows.join("");
    await refreshDeepTutorStatus();
  } catch (err) {
    if (resBox) {
      resBox.innerHTML = `<div class="dt-result-row is-error">❌ 同步失败：${escapeHtml(err.message)}</div>`;
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🚀 同步本课到 DeepTutor";
    }
  }
});

// --- Bootstrap ---

function clearCurrentSessionView() {
  state.session = null;
  state.recording = false;
  state.segments = [];
  state.events = [];
  state.audioLoadedSessionId = null;
  state.pendingAudioSeekSec = null;
  el.audioPlayer.pause();
  el.audioPlayer.removeAttribute("src");
  el.audioBar.classList.add("hidden");
  state.draft = null;
  state.lookups = [];
  state.summaries = [];
  state.activeSummary = null;
  state.activeLookupId = null;
  state.pendingSegments = [];
  state.pendingUpdatedIds.clear();
  state.pendingNewCount = 0;
  state.reproofreadingIds.clear();
  el.sessionTitle.textContent = "准备就绪 ✏️";
  renderHandoutUI({ text: "", terms: [] });
  renderAiUsageUI(null);
  updateRecordingButtons();
  renderTranscriptFull(false);
  renderLookupsList();
  renderActiveLookup();
  renderSummary();
}

async function loadSession(sessionId) {
  const data = await api(`/api/sessions/${sessionId}`);
  if (state.audioLoadedSessionId && state.audioLoadedSessionId !== sessionId) {
    el.audioPlayer.pause();
    el.audioPlayer.removeAttribute("src");
    el.audioBar.classList.add("hidden");
    state.audioLoadedSessionId = null;
    state.pendingAudioSeekSec = null;
  }
  state.session = data.session;
  state.recording = Boolean(data.is_active_recording);
  state.segments = data.segments || [];
  state.events = data.events || [];
  state.draft = data.draft || null;
  state.lookups = data.lookups || [];
  state.summaries = data.summaries || [];
  state.activeSummary = state.summaries[0] || null;
  state.activeLookupId = state.lookups[0]?.id || null;
  state.autoFollow = true;
  state.pendingSegments = [];
  state.pendingUpdatedIds.clear();
  state.pendingNewCount = 0;
  state.reproofreadingIds.clear();

  el.sessionTitle.textContent = `${state.session.title} ✏️`;
  renderHandoutUI(data.handout || { text: "", terms: [] });
  if (data.proofread) renderProofreadBar(data.proofread);
  renderAiUsageUI(data.ai_usage || null);
  updateRecordingButtons();
  renderTranscriptFull(true);
  renderLookupsList();
  renderActiveLookup();
  renderSummary();
}

async function init() {
  connectWS();
  try {
    const boot = await api("/api/bootstrap");
    state.settings = boot.settings;
    el.asrLabel.textContent = shortAsrName(boot.settings.asr);
    updateCaptureSourceBadge(boot.settings.asr?.capture_source || "mic");
    updateStatusBarAiLabel(boot.settings);
    applyFuriganaVisibility(boot.settings.asr?.enable_furigana !== false);

    // Support deep links from DeepTutor MCP citations: /?session=<id>&t=<sec>
    const params = new URLSearchParams(window.location.search);
    const jumpSid = (params.get("session") || "").trim();
    const jumpSecRaw = params.get("t");
    const targetSid = jumpSid || boot.active_session_id || boot.latest_session_id;
    if (targetSid) {
      await loadSession(targetSid);
      if (jumpSecRaw !== null && jumpSecRaw !== "") {
        const targetSec = Math.max(0, Number(jumpSecRaw) || 0);
        // Find closest segment and highlight it
        let closest = null;
        let bestDiff = Infinity;
        for (const seg of state.segments) {
          const d = Math.abs(Number(seg.start_sec || 0) - targetSec);
          if (d < bestDiff) {
            bestDiff = d;
            closest = seg;
          }
        }
        if (closest) {
          state.autoFollow = false;
          const row = el.transcriptList.querySelector(`.segment-row[data-seg-id="${closest.id}"]`);
          if (row) {
            row.scrollIntoView({ behavior: "smooth", block: "center" });
            row.classList.add("seg-jump-highlight");
            setTimeout(() => row.classList.remove("seg-jump-highlight"), 3500);
          }
        }
        if (!IS_IPAD_MODE) {
          playAudioAt(targetSec);
        }
      }
    }
  } catch (err) {
    showAlert(`初始化失败：${err.message}`);
  }
}

init();
