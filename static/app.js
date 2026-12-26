// B站 & 抖音视频下载器前端交互脚本
// 状态通道：优先 SSE（/api/events 实时推送），断连自动降级为轮询；
// 页面隐藏时暂停轮询、恢复可见时立即刷新。

const state = {
  settings: null,
  cookieMode: "none",
  parsedVideo: null,
  selectedQuality: "best",
  selectedQualityLabel: "最高画质（自动优选）",
  tasks: [],
  taskFilter: { text: "", status: "all" },
  taskNodes: new Map(), // id -> { el, signature }，DOM 复用避免轮询全量重建
  speedHistory: new Map(), // id -> [{ speed, pct }]，绘制实时速度曲线
  batchItems: [], // 批量解析面板的链接列表
  playlistEntries: [], // 多P/合集分集勾选列表
  clipboardCandidate: "", // Android 切回前台自动嗅探到的剪贴板文本
  pendingRetryAction: null, // 一键登录导入 Cookie 后自动重试的上次动作
  pollTimer: null,
  slowPollTimer: null,
  sse: null,
  sseActive: false,
  sseRetryTimer: null,
};

const $ = (id) => document.getElementById(id);

const PLATFORM_META = {
  bilibili: { label: "B站", cls: "badge-bili" },
  douyin: { label: "抖音", cls: "badge-douyin" },
  other: { label: "视频链接", cls: "badge-other" },
};

const STATUS_TEXT = {
  queued: "排队准备中...",
  downloading: "正在下载",
  merging: "ffmpeg 正在合并音视频 / 转码...",
  completed: "下载完成",
  failed: "下载失败",
  cancelled: "已取消",
  paused: "已暂停（断点已保留）",
};

// 错误码 → 用户引导（与后端 downloader.py 的 ERR_* 对应）
const ERROR_HINTS = {
  ERR_COOKIE_REQUIRED: { text: "需要配置 Cookie", action: "cookie" },
  ERR_COOKIES_LOCKED: { text: "浏览器 Cookie 被锁定", action: "cookie" },
  ERR_NETWORK: { text: "网络异常", action: "retry" },
  ERR_FORBIDDEN: { text: "访问被拒绝", action: "cookie" },
  ERR_VIDEO_UNAVAILABLE: { text: "视频不可访问", action: null },
  ERR_UNSUPPORTED_URL: { text: "链接格式不支持", action: null },
  ERR_INVALID_INPUT: { text: "输入有误", action: null },
  ERR_QUALITY_UNSUPPORTED: { text: "画质档位不支持", action: null },
  ERR_PARSE_FAILED: { text: "解析失败", action: "retry" },
  ERR_DOWNLOAD_DIR: { text: "下载目录不可用", action: null },
  ERR_INTERRUPTED: { text: "上次未完成", action: "retry" },
};

const ACTIVE_STATUSES = ["queued", "downloading", "merging"];
const SPARK_SAMPLES = 48; // 速度曲线保留的采样点数
const SPARK_W = 132;
const SPARK_H = 30;
const MAX_SPEED_BYTES = 200 * 1024 * 1024; // 曲线纵轴自适应上限（超出按上限截断）

// ---------- 工具函数 ----------

function showToast(message, type = "info") {
  const box = $("toastContainer");
  // 限制同时显示的 Toast 数量，避免批量失败时堆积遮挡
  while (box.children.length >= 5) {
    box.firstChild.remove();
  }
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  box.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transform = "translateY(6px)";
    el.style.transition = "all 0.2s ease";
    setTimeout(() => el.remove(), 220);
  }, 3200);
}

async function apiFetch(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await resp.json().catch(() => ({ ok: false, error: "响应解析失败" }));
  if (!resp.ok || data.ok === false) {
    throw new Error(data.error || `请求失败 (${resp.status})`);
  }
  return data;
}

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let idx = 0;
  let val = bytes;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx++;
  }
  return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
}

function formatSpeed(bps) {
  if (!bps || bps <= 0) return "";
  return `${formatBytes(bps)}/s`;
}

function formatEta(seconds) {
  if (seconds === null || seconds === undefined || seconds < 0) return "";
  if (seconds < 60) return `剩余 ${seconds} 秒`;
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return `剩余 ${m} 分 ${s} 秒`;
}

function proxyImageUrl(url) {
  if (!url) return "";
  return `/api/proxy-image?url=${encodeURIComponent(url)}`;
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// 与后端一致的链接识别（本地即时预览，不阻塞输入）
function detectUrlsInText(rawText) {
  const text = (rawText || "").trim();
  if (!text) return [];
  const urls = (text.match(/https?:\/\/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+/gi) || [])
    .map((u) => u.replace(/[.,;:!?)】）】》」』'"，。！？；：、…]+$/, ""))
    .filter(Boolean);
  if (urls.length) return [...new Set(urls)];
  const bvMatches = text.match(/\bBV[0-9A-Za-z]{10}\b/g) || [];
  if (bvMatches.length) return [...new Set(bvMatches.map((b) => `https://www.bilibili.com/video/${b}`))];
  const avMatches = (text.match(/\bav\d+\b/gi) || []).map((a) => a.toLowerCase());
  if (avMatches.length) return [...new Set(avMatches.map((a) => `https://www.bilibili.com/video/${a}`))];
  return [];
}

function platformOfUrl(url) {
  const low = (url || "").toLowerCase();
  if (low.includes("bilibili.com") || low.includes("b23.tv") || low.includes("b22.top")) return "bilibili";
  if (low.includes("douyin.com") || low.includes("iesdouyin.com")) return "douyin";
  return "other";
}

// 本地即时预览提取（不阻塞用户输入）
function quickExtractPreview(rawText) {
  const text = (rawText || "").trim();
  const previewEl = $("extractedPreview");
  const urls = detectUrlsInText(text);
  hideBatchPanel();
  if (!urls.length) {
    previewEl.classList.add("hidden");
    $("batchActions").classList.add("hidden");
    return;
  }

  const foundUrl = urls[0];
  const meta = PLATFORM_META[platformOfUrl(foundUrl)];
  const badge = $("extractedBadge");
  badge.className = `badge ${meta.cls}`;
  badge.textContent = urls.length > 1 ? `已识别 ${urls.length} 个链接` : `已识别 ${meta.label}`;
  $("extractedUrlText").textContent = urls.length > 1 ? foundUrl + ` 等 ${urls.length} 个链接` : foundUrl;
  $("batchActions").classList.toggle("hidden", urls.length <= 1);
  previewEl.classList.remove("hidden");
}

// ---------- 主题切换 ----------

function initTheme() {
  const saved = localStorage.getItem("vd_theme") || "dark";
  document.documentElement.setAttribute("data-theme", saved);
}

function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme") || "dark";
  const next = current === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("vd_theme", next);
}

// ---------- SSE 实时推送（断连自动降级轮询） ----------

function setConnStatus(mode) {
  // mode: live | polling | offline
  const pill = $("connStatus");
  const text = $("connStatusText");
  pill.className = `conn-pill conn-${mode}`;
  text.textContent = mode === "live" ? "实时连接" : mode === "polling" ? "轮询模式" : "连接中断";
}

function connectSSE() {
  if (state.sse) {
    try { state.sse.close(); } catch { /* ignore */ }
    state.sse = null;
  }
  if (state.sseRetryTimer) {
    clearTimeout(state.sseRetryTimer);
    state.sseRetryTimer = null;
  }
  try {
    const es = new EventSource("/api/events");
    state.sse = es;
    es.onopen = () => {
      state.sseActive = true;
      setConnStatus("live");
      stopPolling();
    };
    es.onmessage = (e) => {
      try {
        const data = JSON.parse(e.data);
        if (Array.isArray(data.tasks)) {
          state.sseActive = true;
          setConnStatus("live");
          renderTasks(data.tasks);
        }
      } catch { /* 忽略坏帧 */ }
    };
    es.onerror = () => {
      // EventSource 会自动重连；若连接彻底断开则关闭并降级轮询
      if (es.readyState === EventSource.CLOSED) {
        es.close();
        state.sse = null;
        state.sseActive = false;
        setConnStatus("polling");
        startSlowPolling();
        // 8 秒后尝试恢复 SSE
        state.sseRetryTimer = setTimeout(connectSSE, 8000);
      } else {
        state.sseActive = false;
        setConnStatus("polling");
      }
    };
  } catch {
    setConnStatus("polling");
    startSlowPolling();
  }
}

// ---------- 设置面板 ----------

function setCookieModeTab(mode) {
  state.cookieMode = mode;
  document.querySelectorAll("#cookieModeTabs .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mode === mode);
  });
  document.querySelectorAll(".cookie-pane").forEach((pane) => {
    pane.classList.toggle("hidden", pane.dataset.pane !== mode);
  });
}

function hasAndroidCookieBridge() {
  return Boolean(window.AndroidBridge && typeof window.AndroidBridge.openCookieLogin === "function");
}

function launchAndroidCookieLogin(platform, retryAction = null) {
  const target = platform === "bilibili" ? "bilibili" : "douyin";
  if (hasAndroidCookieBridge()) {
    state.pendingRetryAction = retryAction;
    window.AndroidBridge.openCookieLogin(target);
    return true;
  }
  return false;
}

window.onAndroidCookieCaptured = async (platform, cookie) => {
  const target = platform === "bilibili" ? "bilibili" : "douyin";
  const payload = { cookie_mode: "raw" };
  if (target === "bilibili") {
    payload.raw_cookie_bilibili = cookie;
  } else {
    payload.raw_cookie_douyin = cookie;
  }
  const pending = state.pendingRetryAction;
  state.pendingRetryAction = null;
  try {
    const data = await apiFetch("/api/settings", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    applySettingsToUI(data.settings);
    hideInlineAlert();
    const label = target === "bilibili" ? "B站" : "抖音";
    if (pending && pending.type === "task" && pending.taskId) {
      const old = state.tasks.find((t) => t.id === pending.taskId);
      if (old) {
        showToast(`已导入${label} Cookie，正在自动重试下载...`, "success");
        await submitDownload({
          text: old.raw_input || old.url,
          quality: old.quality,
          qualityLabel: old.quality_label,
          downloadSubtitles: Boolean(old.download_subtitles),
        });
        return;
      }
    } else if (pending && pending.type === "parse") {
      showToast(`已导入${label} Cookie，正在自动重新解析...`, "success");
      await handleParse(Boolean(pending.includePlaylist));
      return;
    }
    showToast(`已自动导入${label} Cookie，现在可以直接重试下载！`, "success");
  } catch (err) {
    showToast(`导入 Cookie 失败：${err.message}`, "error");
  }
};

// Android 切回前台自动嗅探剪贴板链接
window.onAndroidClipboardDetected = (text) => {
  const raw = String(text || "").trim();
  if (!raw) return;
  const currentInput = ($("urlInput")?.value || "").trim();
  if (raw === currentInput) return;
  const urls = detectUrlsInText(raw);
  if (!urls.length) return;
  state.clipboardCandidate = raw;
  const firstUrl = urls[0];
  const meta = PLATFORM_META[platformOfUrl(firstUrl)] || PLATFORM_META.other;
  const badge = $("clipboardBadge");
  if (badge) {
    badge.className = `badge ${meta.cls}`;
    badge.textContent = urls.length > 1 ? `剪贴板 ${urls.length} 个链接` : `剪贴板 · ${meta.label}`;
  }
  const urlText = $("clipboardUrlText");
  if (urlText) {
    urlText.textContent = urls.length > 1 ? `${firstUrl} 等 ${urls.length} 个链接` : firstUrl;
  }
  $("clipboardBanner")?.classList.remove("hidden");
};

function hideClipboardBanner() {
  state.clipboardCandidate = "";
  $("clipboardBanner")?.classList.add("hidden");
}

function applySettingsToUI(settings) {
  state.settings = settings;
  $("inputDownloadDir").value = settings.download_dir || "";
  $("selectBrowser").value = settings.cookie_browser || "edge";
  $("inputCookieBili").value = settings.raw_cookie_bilibili || "";
  $("inputCookieDouyin").value = settings.raw_cookie_douyin || "";
  if ($("selectMaxConcurrent")) {
    $("selectMaxConcurrent").value = String(settings.max_concurrent || 2);
  }
  if ($("inputProxyUrl")) {
    $("inputProxyUrl").value = settings.proxy_url || "";
  }
  if ($("chkAutoCleanupPrivate")) {
    $("chkAutoCleanupPrivate").checked = settings.auto_cleanup_private_copy !== false;
  }
  setCookieModeTab(settings.cookie_mode || "none");

  const hasCookieActive = settings.cookie_mode && settings.cookie_mode !== "none";
  $("cookieBadgeDot").classList.toggle("hidden", !hasCookieActive);

  $("cookiesFileStatus").textContent = settings.has_cookies_file
    ? "已导入 cookies.txt（可重新上传覆盖）"
    : "尚未导入文件";

  const ffEl = $("ffmpegStatus");
  if (settings.ffmpeg_found) {
    ffEl.textContent = "ffmpeg 已就绪（支持高清合并与转 MP3）";
    ffEl.className = "pill pill-ok";
  } else {
    ffEl.textContent = "未检测到 ffmpeg（仅支持单流下载）";
    ffEl.className = "pill pill-warn";
  }

  const ytdlpPill = $("ytdlpVersionPill");
  if (ytdlpPill && settings.ytdlp_version) {
    ytdlpPill.textContent = settings.ytdlp_override_active
      ? `v${settings.ytdlp_version} (热更新)`
      : `v${settings.ytdlp_version}`;
    ytdlpPill.className = "pill pill-ok";
  }

  // 安卓移动端（Termux / 独立 APK）模式自适应：隐藏桌面专属按钮
  const isTermux = Boolean(settings.is_termux);
  const isAndroidApp = Boolean(settings.is_android_app) || hasAndroidCookieBridge();
  const isMobileHost = isTermux || isAndroidApp;
  $("btnPickFolder")?.classList.toggle("hidden", isMobileHost);
  $("btnOpenDirTop")?.classList.toggle("hidden", isMobileHost);
  $("btnShowShortcuts")?.classList.toggle("hidden", isMobileHost);
  $("termuxDirPresets")?.classList.toggle("hidden", !isTermux);
  $("androidQuickCookieCard")?.classList.toggle("hidden", !isAndroidApp);
  $("androidCleanupRow")?.classList.toggle("hidden", !isAndroidApp);
  $("androidVersionRow")?.classList.toggle("hidden", !isAndroidApp);
  if (isAndroidApp && window.AndroidBridge && typeof window.AndroidBridge.getAppVersion === "function") {
    const verEl = $("androidVersionPill");
    if (verEl) {
      verEl.textContent = `v${window.AndroidBridge.getAppVersion()}`;
    }
  }
  const browserTab = document.querySelector('#cookieModeTabs .seg-btn[data-mode="browser"]');
  if (browserTab) {
    browserTab.classList.toggle("hidden", isMobileHost);
  }
  const rawTip = $("rawCookieDesktopTip");
  if (rawTip && isMobileHost) {
    rawTip.textContent = isAndroidApp
      ? "推荐直接使用上方「一键验证 / 登录」自动获取 Cookie；高级用户也可在此手动粘贴 Cookie 文本。"
      : "手机端可将抓包/浏览器导出的 Cookie 文本直接粘贴到下方保存。";
  }
  const dyBadge = $("androidDouyinBadge");
  if (dyBadge) {
    const hasDy = Boolean(settings.raw_cookie_douyin && settings.raw_cookie_douyin.trim());
    dyBadge.textContent = hasDy ? "已配置" : "未获取";
    dyBadge.classList.toggle("ok", hasDy);
  }
  const biliBadge = $("androidBiliBadge");
  if (biliBadge) {
    const hasBili = Boolean(settings.raw_cookie_bilibili && settings.raw_cookie_bilibili.trim());
    biliBadge.textContent = hasBili ? "已配置" : "未获取";
    biliBadge.classList.toggle("ok", hasBili);
  }
}

async function loadSettings() {
  try {
    const data = await apiFetch("/api/settings");
    applySettingsToUI(data.settings);
  } catch (err) {
    showToast(`加载设置失败：${err.message}`, "error");
  }
}

async function saveSettings(partial) {
  try {
    const data = await apiFetch("/api/settings", {
      method: "POST",
      body: JSON.stringify(partial),
    });
    applySettingsToUI(data.settings);
    showToast("设置已保存", "success");
  } catch (err) {
    showToast(`保存失败：${err.message}`, "error");
  }
}

function renderStorageStats(storage) {
  if (!storage) return;
  const pill = $("storageStatsPill");
  const detail = $("storageStatsDetail");
  const cleanExpBtn = $("btnCleanExported");
  if (pill) {
    pill.textContent = `${formatBytes(storage.total_bytes || 0)} · ${storage.file_count || 0} 个文件`;
    pill.className = "pill pill-muted";
  }
  if (detail) {
    const parts = [];
    if (storage.temp_count > 0) {
      parts.push(`残留临时文件 ${storage.temp_count} 个 (${formatBytes(storage.temp_bytes)})`);
    }
    if (storage.exported_private_count > 0) {
      parts.push(`已存相册的私有副本 ${storage.exported_private_count} 个 (${formatBytes(storage.exported_private_bytes)})`);
    }
    detail.textContent = parts.length ? parts.join(" · ") : "目录干净，暂无可回收临时缓存";
  }
  if (cleanExpBtn) {
    cleanExpBtn.classList.toggle("hidden", !(storage.exported_private_count > 0));
  }
}

async function loadStorageStats() {
  try {
    const data = await apiFetch("/api/storage");
    renderStorageStats(data.storage);
  } catch {
    // 非关键统计静默忽略
  }
}

async function handleCleanupStorage(mode) {
  try {
    const data = await apiFetch("/api/storage/cleanup", {
      method: "POST",
      body: JSON.stringify({ mode }),
    });
    renderStorageStats(data.storage);
    if (data.removed_files > 0) {
      showToast(`已清理 ${data.removed_files} 个文件，释放 ${formatBytes(data.freed_bytes)}`, "success");
      await refreshTasks();
    } else {
      showToast("没有需要清理的缓存文件");
    }
  } catch (err) {
    showToast(`清理失败：${err.message}`, "error");
  }
}

async function handleUpdateYtdlp() {
  const btn = $("btnUpdateYtdlp");
  const hint = $("ytdlpUpdateHint");
  btn.disabled = true;
  btn.textContent = "检查并下载中...";
  try {
    const data = await apiFetch("/api/ytdlp/update", {
      method: "POST",
      body: JSON.stringify({ force: false }),
    });
    if (data.settings) applySettingsToUI(data.settings);
    if (hint) hint.textContent = data.message || "内核检查完成";
    if (data.updated) {
      showToast(data.message || `已下载 yt-dlp ${data.latest_version}`, "success");
      if (
        data.restart_required &&
        window.AndroidBridge &&
        typeof window.AndroidBridge.restartApp === "function"
      ) {
        $("btnRestartApp")?.classList.remove("hidden");
      }
    } else {
      showToast(data.message || "当前已是最新版本", "success");
    }
  } catch (err) {
    if (hint) hint.textContent = err.message;
    showToast(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "检查 / 更新内核";
  }
}

// ---------- 视频解析、合集选集与画质选择 ----------

function renderPlaylistEntries(title, entries) {
  const box = $("playlistBox");
  const list = $("playlistList");
  if (!Array.isArray(entries) || entries.length <= 1) {
    state.playlistEntries = [];
    box?.classList.add("hidden");
    return;
  }
  state.playlistEntries = entries.map((e) => ({ ...e, checked: true }));
  if ($("playlistBoxTitle")) {
    $("playlistBoxTitle").textContent = title ? `合集：${title}` : "合集分集列表";
  }
  list.innerHTML = "";
  state.playlistEntries.forEach((ep, idx) => {
    const row = document.createElement("label");
    row.className = `batch-item ${ep.checked ? "checked" : ""}`;
    row.innerHTML = `
      <input type="checkbox" ${ep.checked ? "checked" : ""} data-ep-idx="${idx}" />
      <span class="playlist-ep-idx">P${ep.index}</span>
      <span class="playlist-ep-title" title="${escapeHtml(ep.title)}">${escapeHtml(ep.title)}</span>
      ${ep.duration_text && ep.duration_text !== "--:--" ? `<span class="playlist-ep-dur">${escapeHtml(ep.duration_text)}</span>` : ""}
    `;
    row.querySelector("input").addEventListener("change", (ev) => {
      state.playlistEntries[idx].checked = ev.target.checked;
      row.classList.toggle("checked", ev.target.checked);
      updatePlaylistCount();
    });
    list.appendChild(row);
  });
  updatePlaylistCount();
  box?.classList.remove("hidden");
}

function updatePlaylistCount() {
  const n = state.playlistEntries.filter((e) => e.checked).length;
  if ($("playlistCount")) $("playlistCount").textContent = `${n}/${state.playlistEntries.length}`;
  if ($("btnPlaylistSubmit")) {
    $("btnPlaylistSubmit").textContent = `下载所选分集 (${n})`;
    $("btnPlaylistSubmit").disabled = n === 0;
  }
}

async function submitPlaylistDownload() {
  const selected = state.playlistEntries.filter((e) => e.checked);
  if (!selected.length) return;
  const wantSubs = Boolean($("chkDownloadSubtitles")?.checked);
  let ok = 0;
  let fail = 0;
  for (const ep of selected) {
    try {
      await apiFetch("/api/download", {
        method: "POST",
        body: JSON.stringify({
          text: ep.url,
          quality: state.selectedQuality,
          quality_label: state.selectedQualityLabel,
          download_subtitles: wantSubs,
          meta: {
            title: `P${ep.index} ${ep.title}`,
            uploader: state.parsedVideo?.uploader || "",
            thumbnail: state.parsedVideo?.thumbnail || "",
            duration_text: ep.duration_text || "--:--",
            url: ep.url,
          },
        }),
      });
      ok++;
    } catch {
      fail++;
    }
  }
  if (fail > 0) {
    showToast(`已提交 ${ok} 个分集，${fail} 个提交失败`, "error");
  } else {
    showToast(`已批量提交 ${ok} 个分集下载任务`, "success");
  }
  await refreshTasks();
}

function renderParsedPreview(video) {
  state.parsedVideo = video;
  const meta = PLATFORM_META[video.platform] || PLATFORM_META.other;
  $("previewPlatform").className = `badge ${meta.cls}`;
  $("previewPlatform").textContent = meta.label;
  $("previewUploader").textContent = video.uploader ? `UP主 / 作者：${video.uploader}` : "";
  $("previewTitle").textContent = video.title;
  $("previewDuration").textContent = video.duration_text || "--:--";

  const img = $("previewThumb");
  const saveCoverBtn = $("btnSaveCover");
  if (video.thumbnail) {
    img.src = proxyImageUrl(video.thumbnail);
    if (saveCoverBtn) {
      saveCoverBtn.href = `/api/proxy-image?url=${encodeURIComponent(video.thumbnail)}&download=1&name=${encodeURIComponent(video.title || "cover")}`;
      saveCoverBtn.classList.remove("hidden");
    }
  } else {
    img.removeAttribute("src");
    saveCoverBtn?.classList.add("hidden");
  }

  const chipsWrap = $("qualityChips");
  chipsWrap.innerHTML = "";
  const qualities = video.qualities || [];
  state.selectedQuality = qualities[0]?.value || "best";
  state.selectedQualityLabel = qualities[0]?.label || "最高画质";

  qualities.forEach((q, idx) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `q-chip ${idx === 0 ? "selected" : ""}`;
    btn.innerHTML = `
      <span>${escapeHtml(q.label)}</span>
      ${q.meta ? `<span class="q-chip-meta">${escapeHtml(q.meta)}</span>` : ""}
    `;
    btn.addEventListener("click", () => {
      chipsWrap.querySelectorAll(".q-chip").forEach((c) => c.classList.remove("selected"));
      btn.classList.add("selected");
      state.selectedQuality = q.value;
      state.selectedQualityLabel = q.label;
    });
    chipsWrap.appendChild(btn);
  });

  const hasPlaylist = Array.isArray(video.playlist_entries) && video.playlist_entries.length > 1;
  renderPlaylistEntries(video.playlist_title || video.title, video.playlist_entries || []);
  const parsePlBtn = $("btnParsePlaylist");
  if (parsePlBtn) {
    const showPlBtn = !hasPlaylist && (video.platform === "bilibili" || /list=|playlist/i.test(video.url || ""));
    parsePlBtn.classList.toggle("hidden", !showPlBtn);
  }

  $("videoPreviewCard").classList.remove("hidden");
  $("videoPreviewCard").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function guessAlertPlatform(message) {
  if (/B站|bilibili|412/i.test(message)) return "bilibili";
  if (/抖音|douyin/i.test(message)) return "douyin";
  const urls = detectUrlsInText($("urlInput")?.value || "");
  if (urls.length) {
    const p = platformOfUrl(urls[0]);
    if (p === "bilibili" || p === "douyin") return p;
  }
  return "douyin";
}

function showInlineAlert(message) {
  const box = $("inlineAlert");
  $("inlineAlertText").textContent = message;
  const isCookieIssue = /cookie|风控|412|登录|验证/i.test(message);
  const quickBtn = $("btnOpenCookieQuick");
  quickBtn.classList.toggle("hidden", !isCookieIssue);
  if (isCookieIssue && hasAndroidCookieBridge()) {
    const p = guessAlertPlatform(message);
    quickBtn.dataset.platform = p;
    quickBtn.textContent = p === "bilibili" ? "一键登录 B站" : "一键验证抖音";
  } else {
    delete quickBtn.dataset.platform;
    quickBtn.textContent = "去配置 Cookie";
  }
  box.classList.remove("hidden");
}

function hideInlineAlert() {
  $("inlineAlert").classList.add("hidden");
}

async function handleParse(includePlaylist = false) {
  hideInlineAlert();
  const raw = $("urlInput").value.trim();
  if (!raw) {
    showToast("请先粘贴视频链接或分享口令", "error");
    $("urlInput").focus();
    return;
  }

  const btn = $("btnParse");
  const label = btn.querySelector(".btn-label");
  btn.disabled = true;
  label.textContent = includePlaylist ? "正在解析合集..." : "正在解析...";

  try {
    const data = await apiFetch("/api/parse", {
      method: "POST",
      body: JSON.stringify({ text: raw, include_playlist: Boolean(includePlaylist) }),
    });
    renderParsedPreview(data.video);
    const epCount = (data.video.playlist_entries || []).length;
    if (epCount > 1) {
      showToast(`已解析出 ${epCount} 个分集，可勾选批量下载`, "success");
    } else if (includePlaylist) {
      showToast("该链接为单个视频（未检测到多P合集）");
    } else {
      showToast("解析成功，请选择画质后下载", "success");
    }
  } catch (err) {
    showInlineAlert(err.message);
    showToast(err.message, "error");
  } finally {
    btn.disabled = false;
    label.textContent = "解析选画质";
  }
}

async function submitDownload({ text, quality, qualityLabel, meta, downloadSubtitles = false }) {
  try {
    await apiFetch("/api/download", {
      method: "POST",
      body: JSON.stringify({
        text,
        quality,
        quality_label: qualityLabel,
        meta: meta || null,
        download_subtitles: Boolean(downloadSubtitles),
      }),
    });
    showToast("已加入下载任务", "success");
    await refreshTasks();
  } catch (err) {
    showToast(err.message, "error");
  }
}

// ---------- 批量解析面板 ----------

function showBatchPanel() {
  const urls = detectUrlsInText($("urlInput").value);
  if (urls.length <= 1) return;
  state.batchItems = urls.map((url) => ({
    url,
    platform: platformOfUrl(url),
    checked: true,
  }));
  renderBatchList();
  $("batchPanel").classList.remove("hidden");
}

function hideBatchPanel() {
  $("batchPanel").classList.add("hidden");
  state.batchItems = [];
}

function renderBatchList() {
  const wrap = $("batchList");
  wrap.innerHTML = "";
  state.batchItems.forEach((item, idx) => {
    const meta = PLATFORM_META[item.platform] || PLATFORM_META.other;
    const row = document.createElement("label");
    row.className = `batch-item ${item.checked ? "checked" : ""}`;
    row.innerHTML = `
      <input type="checkbox" ${item.checked ? "checked" : ""} data-idx="${idx}" />
      <span class="badge ${meta.cls}">${meta.label}</span>
      <span class="batch-item-url" title="${escapeHtml(item.url)}">${escapeHtml(item.url)}</span>
    `;
    row.querySelector("input").addEventListener("change", (e) => {
      state.batchItems[idx].checked = e.target.checked;
      row.classList.toggle("checked", e.target.checked);
      updateBatchCount();
    });
    wrap.appendChild(row);
  });
  updateBatchCount();
}

function updateBatchCount() {
  const n = state.batchItems.filter((i) => i.checked).length;
  $("batchCount").textContent = `${n}/${state.batchItems.length}`;
  $("btnBatchSubmit").textContent = `下载勾选项 (${n})`;
  $("btnBatchSubmit").disabled = n === 0;
}

// 批量下载：全部 / 勾选项，逐条提交（后端并发上限排队）
async function submitBatchDownload() {
  const selected = state.batchItems.filter((i) => i.checked);
  if (!selected.length) return;
  const sel = $("quickQuality");
  const quality = sel.value;
  const qualityLabel = sel.options[sel.selectedIndex]?.textContent || quality;

  let ok = 0;
  let fail = 0;
  for (const item of selected) {
    try {
      await apiFetch("/api/download", {
        method: "POST",
        body: JSON.stringify({
          text: item.url,
          quality,
          quality_label: qualityLabel,
        }),
      });
      ok++;
    } catch {
      fail++;
    }
  }
  if (fail > 0) {
    showToast(`已提交 ${ok} 个任务，${fail} 个提交失败`, "error");
  } else {
    showToast(`已批量提交 ${ok} 个下载任务`, "success");
  }
  hideBatchPanel();
  await refreshTasks();
}

// 兼容旧入口：输入框中识别到的全部链接直接提交
async function handleBatchDownload() {
  const urls = detectUrlsInText($("urlInput").value);
  if (!urls.length) {
    showToast("请先粘贴包含视频链接的内容", "error");
    return;
  }
  state.batchItems = urls.map((url) => ({ url, platform: platformOfUrl(url), checked: true }));
  await submitBatchDownload();
}

// ---------- 任务列表与轮询 ----------

function statusDetailOf(t) {
  const pct = Math.max(0, Math.min(100, Number(t.progress || 0)));
  if (t.status === "downloading") {
    const parts = [`${pct.toFixed(1)}%`];
    if (t.total_bytes > 0) {
      parts.push(`${formatBytes(t.downloaded_bytes)} / ${formatBytes(t.total_bytes)}`);
    } else if (t.downloaded_bytes > 0) {
      parts.push(formatBytes(t.downloaded_bytes));
    }
    const spd = formatSpeed(t.speed);
    if (spd) parts.push(spd);
    const eta = formatEta(t.eta);
    if (eta) parts.push(eta);
    return parts.join(" · ");
  }
  if (t.status === "completed") {
    const sizeStr = t.total_bytes ? ` · ${formatBytes(t.total_bytes)}` : "";
    return `已完成${sizeStr}${t.filename ? ` · ${t.filename}` : ""}`;
  }
  return STATUS_TEXT[t.status] || t.status;
}

function taskSignature(t) {
  return [
    t.id,
    t.status,
    t.file_exists ? 1 : 0,
    t.gallery_uri || "",
    t.private_cleaned ? 1 : 0,
    t.error || "",
    t.error_code || "",
    t.thumbnail ? 1 : 0,
    t.title,
    t.quality_label || t.quality,
    t.uploader || "",
    t.duration_text || "",
    state.settings?.is_termux || state.settings?.is_android_app ? 1 : 0,
  ].join("|");
}

// 速度曲线采样（仅进行中的任务保留；每轮无条件推入，保证曲线及时出现）
function sampleSpeed(t) {
  if (t.status !== "downloading") {
    return;
  }
  const speed = Math.max(0, Number(t.speed) || 0);
  const pct = Math.max(0, Math.min(100, Number(t.progress) || 0));
  let hist = state.speedHistory.get(t.id);
  if (!hist) {
    hist = [];
    state.speedHistory.set(t.id, hist);
  }
  hist.push({ speed, pct });
  if (hist.length > SPARK_SAMPLES) hist.shift();
}

// 绘制/更新内联速度曲线 SVG（进行中任务独有）
function sparklineSvg(hist) {
  if (!hist || hist.length < 2) {
    return `<svg class="speed-spark" data-dyn="spark" viewBox="0 0 ${SPARK_W} ${SPARK_H}" preserveAspectRatio="none" aria-hidden="true"></svg>`;
  }
  const maxSpeed = Math.max(...hist.map((s) => s.speed), 1024, MAX_SPEED_BYTES * 0.02);
  const step = SPARK_W / (SPARK_SAMPLES - 1);
  const points = hist.map((s, i) => {
    const x = i * step;
    const y = SPARK_H - (s.speed / maxSpeed) * (SPARK_H - 4) - 2;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const area = `0,${SPARK_H} ${points.join(" ")} ${SPARK_W},${SPARK_H}`;
  return `
    <svg class="speed-spark" data-dyn="spark" viewBox="0 0 ${SPARK_W} ${SPARK_H}" preserveAspectRatio="none" aria-hidden="true">
      <polygon class="spark-area" points="${area}" />
      <polyline class="spark-line" points="${points.join(" ")}" />
    </svg>
  `;
}

function buildTaskHtml(t) {
  const pMeta = PLATFORM_META[t.platform] || PLATFORM_META.other;
  const pct = Math.max(0, Math.min(100, Number(t.progress || 0)));
  const isRunning = ACTIVE_STATUSES.includes(t.status);
  const thumbHtml = t.thumbnail
    ? `<img src="${proxyImageUrl(t.thumbnail)}" alt="" loading="lazy" />`
    : `<span>${pMeta.label}</span>`;

  let actionsHtml = "";
  if (t.status === "queued") {
    actionsHtml = `
      <button class="btn btn-ghost btn-sm" data-action="pause" data-id="${t.id}">暂停</button>
      <button class="btn btn-danger-ghost btn-sm" data-action="cancel" data-id="${t.id}">取消</button>
    `;
  } else if (t.status === "downloading" || t.status === "merging") {
    actionsHtml = `
      <button class="btn btn-secondary btn-sm" data-action="pause" data-id="${t.id}">暂停</button>
      <button class="btn btn-danger-ghost btn-sm" data-action="cancel" data-id="${t.id}">取消</button>
    `;
  } else if (t.status === "completed") {
    const isMobileHost = Boolean(state.settings?.is_termux || state.settings?.is_android_app);
    const fileUrl = `/api/file/${encodeURIComponent(t.id)}`;
    const galleryBadge = t.gallery_uri
      ? `<span class="gallery-chip" title="${escapeHtml(t.gallery_label || "已存入手机相册")}">已存相册</span>`
      : "";
    let fileActions = "";
    if (t.file_exists) {
      fileActions = isMobileHost
        ? `${galleryBadge}
           <a class="btn btn-primary-soft btn-sm" href="${fileUrl}?inline=1" target="_blank" rel="noopener">在线播放</a>
           <a class="btn btn-secondary btn-sm" href="${fileUrl}" download>保存到手机</a>
           <button class="btn btn-ghost btn-sm" data-action="reveal" data-id="${t.id}">系统打开</button>`
        : `<button class="btn btn-primary-soft btn-sm" data-action="reveal" data-id="${t.id}">打开文件夹</button>
           <a class="btn btn-secondary btn-sm" href="${fileUrl}" download>浏览器保存</a>
           <button class="btn btn-danger-ghost btn-sm" data-action="delete-with-file" data-id="${t.id}">删记录+文件</button>`;
    } else if (t.gallery_uri) {
      fileActions = `${galleryBadge}
        <button class="btn btn-primary-soft btn-sm" data-action="open-gallery" data-uri="${escapeHtml(t.gallery_uri)}" data-id="${t.id}">相册播放</button>`;
    } else {
      fileActions = `<span class="helper-inline">本地文件已移动</span>`;
    }
    actionsHtml = `
      ${fileActions}
      <button class="btn btn-ghost btn-sm" data-action="retry" data-id="${t.id}">重新下载</button>
      <button class="btn btn-ghost btn-sm" data-action="delete" data-id="${t.id}">删除记录</button>
    `;
  } else if (t.status === "paused") {
    actionsHtml = `
      <button class="btn btn-primary-soft btn-sm" data-action="retry" data-id="${t.id}">继续下载</button>
      <button class="btn btn-danger-ghost btn-sm" data-action="cancel" data-id="${t.id}">取消</button>
      <button class="btn btn-ghost btn-sm" data-action="delete" data-id="${t.id}">删除</button>
    `;
  } else {
    // failed / cancelled
    actionsHtml = `
      <button class="btn btn-secondary btn-sm" data-action="retry" data-id="${t.id}">重试</button>
      <button class="btn btn-ghost btn-sm" data-action="delete" data-id="${t.id}">删除</button>
    `;
  }

  // 错误卡片：错误码芯片 + 分类引导
  let errorHtml = "";
  if (t.status === "failed") {
    const hint = ERROR_HINTS[t.error_code];
    let cookieBtnHtml = "";
    if (hint && hint.action === "cookie") {
      if (hasAndroidCookieBridge()) {
        const targetPlatform = t.platform === "bilibili" ? "bilibili" : "douyin";
        const btnText = targetPlatform === "bilibili" ? "一键登录 B站" : "一键验证抖音";
        cookieBtnHtml = `<button class="btn btn-primary btn-sm" data-action="android-cookie-login" data-platform="${targetPlatform}" data-id="${t.id}">${btnText}</button>`;
      } else {
        cookieBtnHtml = `<button class="btn btn-primary-soft btn-sm" data-action="open-cookie" data-id="${t.id}">去配置 Cookie</button>`;
      }
    }
    const hintHtml = hint
      ? `<span class="err-code" title="错误码">${escapeHtml(t.error_code)}</span>
         ${cookieBtnHtml}`
      : "";
    errorHtml = `
      <div class="task-error">
        <span class="task-error-icon" aria-hidden="true">⚠</span>
        <span class="task-error-text">${escapeHtml(t.error || "下载失败，请检查链接与网络后重试")}</span>
        ${hintHtml}
      </div>
    `;
  }

  const sparkHtml =
    t.status === "downloading"
      ? `<span class="spark-wrap" data-dyn="spark-wrap">${sparklineSvg(state.speedHistory.get(t.id))}</span>`
      : "";

  return `
    <div class="task-thumb">${thumbHtml}</div>
    <div class="task-body">
      <div class="task-top">
        <h3 class="task-title" title="${escapeHtml(t.title)}">${escapeHtml(t.title)}</h3>
      </div>
      <div class="task-sub">
        <span class="badge ${pMeta.cls}">${pMeta.label}</span>
        <span>${escapeHtml(t.quality_label || t.quality)}</span>
        ${t.uploader ? `<span>· ${escapeHtml(t.uploader)}</span>` : ""}
        ${t.duration_text && t.duration_text !== "--:--" ? `<span>· ${escapeHtml(t.duration_text)}</span>` : ""}
      </div>
      <div class="progress-row">
        <div class="progress-track">
          <div class="progress-fill ${t.status}" data-dyn="progress" style="width: ${t.status === "completed" ? 100 : pct}%"></div>
        </div>
        ${sparkHtml}
      </div>
      <div class="task-status-row">
        <span data-dyn="detail">${escapeHtml(statusDetailOf(t))}</span>
        <div class="task-actions">${actionsHtml}</div>
      </div>
      ${errorHtml}
    </div>
  `;
}

function filteredTasks() {
  const { text, status } = state.taskFilter;
  const keyword = text.trim().toLowerCase();
  return state.tasks.filter((t) => {
    if (status === "active" && !ACTIVE_STATUSES.includes(t.status)) return false;
    if (status !== "all" && status !== "active" && t.status !== status) return false;
    if (keyword) {
      const hay = `${t.title} ${t.uploader || ""} ${t.url} ${t.filename || ""} ${t.raw_input || ""}`.toLowerCase();
      if (!hay.includes(keyword)) return false;
    }
    return true;
  });
}

function renderTasks(tasks) {
  state.tasks = tasks;
  const container = $("taskList");
  const visible = filteredTasks();
  const filtering = state.taskFilter.text.trim() || state.taskFilter.status !== "all";
  $("taskCountBadge").textContent = filtering ? `${visible.length}/${tasks.length}` : String(tasks.length);

  // 更新进行中任务的曲线采样（不依赖可见性，切回筛选时曲线仍在）
  for (const t of tasks) {
    sampleSpeed(t);
  }

  if (!visible.length) {
    taskNodesClear(container);
    const isSearch = Boolean(state.tasks.length);
    container.innerHTML = `
      <div class="empty-state">
        <div class="empty-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="32" height="32" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${isSearch
            ? '<circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/>'
            : '<rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>'}</svg>
        </div>
        <p>${isSearch ? "没有匹配的任务" : "还没有下载任务"}</p>
        <span>${isSearch ? "换个关键词或切换状态筛选试试" : "在上方粘贴 B站 或 抖音 链接即可开始下载"}</span>
      </div>
    `;
    return;
  }

  // 逐任务 DOM 复用：结构签名变化才重建，推送只更新进度/状态文本/曲线，不打断交互
  const seen = new Set();
  const orderedEls = [];
  for (const t of visible) {
    seen.add(t.id);
    const sig = taskSignature(t);
    let entry = state.taskNodes.get(t.id);
    if (!entry || entry.signature !== sig) {
      const el = document.createElement("article");
      el.className = "task-item";
      el.dataset.id = t.id;
      el.innerHTML = buildTaskHtml(t);
      entry = { el, signature: sig };
      state.taskNodes.set(t.id, entry);
    } else {
      const fill = entry.el.querySelector('[data-dyn="progress"]');
      if (fill) fill.style.width = `${t.status === "completed" ? 100 : Math.max(0, Math.min(100, Number(t.progress || 0)))}%`;
      const detail = entry.el.querySelector('[data-dyn="detail"]');
      if (detail) detail.textContent = statusDetailOf(t);
      const sparkWrap = entry.el.querySelector('[data-dyn="spark-wrap"]');
      if (sparkWrap) {
        const hist = state.speedHistory.get(t.id);
        if (hist && hist.length >= 2) {
          sparkWrap.innerHTML = sparklineSvg(hist);
        }
      }
    }
    orderedEls.push(entry.el);
  }

  // 移除已消失的任务节点与对应的曲线采样
  for (const [id, entry] of [...state.taskNodes]) {
    if (!seen.has(id)) {
      entry.el.remove();
      state.taskNodes.delete(id);
    }
  }
  for (const id of [...state.speedHistory.keys()]) {
    if (!tasks.some((t) => t.id === id)) state.speedHistory.delete(id);
  }

  // 移除残留的空状态占位（从空状态切换到任务列表时）
  container.querySelectorAll(":scope > .empty-state").forEach((e) => e.remove());

  // 仅在顺序错乱或节点未挂载时移动，避免每轮 appendChild 打断过渡动画
  let prev = null;
  for (const el of orderedEls) {
    const misplaced =
      el.parentElement !== container || el.previousElementSibling !== prev;
    if (misplaced) {
      container.insertBefore(el, prev ? prev.nextElementSibling : container.firstElementChild);
    }
    prev = el;
  }
}

function taskNodesClear(container) {
  container.innerHTML = "";
  state.taskNodes.clear();
}

async function refreshTasks() {
  try {
    const data = await apiFetch("/api/tasks");
    renderTasks(data.tasks || []);
    const hasActive = (data.tasks || []).some((t) => ACTIVE_STATUSES.includes(t.status));
    if (!state.sseActive) {
      if (hasActive) {
        startFastPolling();
      } else {
        startSlowPolling();
      }
    }
  } catch {
    // 轮询偶发失败静默忽略；SSE 断连时由连接层处理提示
    if (!state.sseActive) setConnStatus("offline");
  }
}

function stopPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  if (state.slowPollTimer) {
    clearInterval(state.slowPollTimer);
    state.slowPollTimer = null;
  }
}

function startFastPolling() {
  if (state.pollTimer) return;
  if (state.slowPollTimer) {
    clearInterval(state.slowPollTimer);
    state.slowPollTimer = null;
  }
  state.pollTimer = setInterval(refreshTasks, 650);
}

function startSlowPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  // 无活动任务时保持 3 秒低频轮询（SSE 健康时由 SSE 推送承担，轮询仅兜底）
  if (!state.slowPollTimer) {
    state.slowPollTimer = setInterval(refreshTasks, 3000);
  }
}

// 页面可见性：隐藏时停轮询（SSE 推送继续），恢复可见立即刷新
function handleVisibility() {
  if (document.hidden) {
    stopPolling();
  } else {
    refreshTasks();
  }
}

// ---------- 快捷键 ----------

function toggleShortcutModal(show) {
  const modal = $("shortcutModal");
  const target = show === undefined ? modal.classList.contains("hidden") : show;
  modal.classList.toggle("hidden", !target);
}

function handleGlobalKeydown(e) {
  const mod = e.ctrlKey || e.metaKey;
  const key = e.key.toLowerCase();

  if (mod && key === "enter") {
    e.preventDefault();
    $("btnQuickDownload").click();
    return;
  }
  if (mod && key === "p") {
    e.preventDefault();
    handleParse();
    return;
  }
  if (mod && key === "u") {
    e.preventDefault();
    $("urlInput").focus();
    $("urlInput").select();
    return;
  }
  if (mod && key === "f") {
    e.preventDefault();
    $("taskSearch").focus();
    $("taskSearch").select();
    return;
  }
  if (e.key === "Escape") {
    const modal = $("shortcutModal");
    if (!modal.classList.contains("hidden")) {
      toggleShortcutModal(false);
      return;
    }
    if (!$("settingsPanel").classList.contains("hidden")) {
      $("settingsPanel").classList.add("hidden");
      $("btnToggleSettings").setAttribute("aria-expanded", "false");
      return;
    }
    if (!$("videoPreviewCard").classList.contains("hidden")) {
      $("videoPreviewCard").classList.add("hidden");
      return;
    }
    if (!$("batchPanel").classList.contains("hidden")) {
      hideBatchPanel();
    }
    return;
  }
  // ? 键：非输入区域打开帮助
  if (e.key === "?" && !mod) {
    const tag = document.activeElement?.tagName;
    if (tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT") {
      e.preventDefault();
      toggleShortcutModal();
    }
  }
}

// ---------- 事件绑定 ----------

function bindEvents() {
  $("btnTheme").addEventListener("click", toggleTheme);

  $("btnToggleSettings").addEventListener("click", () => {
    const panel = $("settingsPanel");
    const isHidden = panel.classList.toggle("hidden");
    $("btnToggleSettings").setAttribute("aria-expanded", String(!isHidden));
    if (!isHidden) {
      loadStorageStats();
    }
  });

  $("btnOpenDirTop").addEventListener("click", async () => {
    try {
      await apiFetch("/api/open-download-dir", { method: "POST", body: "{}" });
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  $("btnPickFolder").addEventListener("click", async () => {
    try {
      const data = await apiFetch("/api/choose-folder", { method: "POST", body: "{}" });
      if (data.selected) {
        applySettingsToUI(data.settings);
        showToast(`已切换保存目录：${data.selected}`, "success");
      }
    } catch (err) {
      showToast(`选择文件夹失败：${err.message}`, "error");
    }
  });

  $("btnSaveDir").addEventListener("click", () => {
    const dir = $("inputDownloadDir").value.trim();
    if (!dir) {
      showToast("请输入有效的保存路径", "error");
      return;
    }
    saveSettings({ download_dir: dir });
  });

  document.querySelectorAll("#termuxDirPresets [data-dir-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const preset = btn.dataset.dirPreset;
      if (!preset) return;
      $("inputDownloadDir").value = preset;
      saveSettings({ download_dir: preset });
    });
  });

  document.querySelectorAll("#cookieModeTabs .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => setCookieModeTab(btn.dataset.mode));
  });

  $("inputCookiesFile").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const content = await file.text();
      const data = await apiFetch("/api/cookies-file", {
        method: "POST",
        body: JSON.stringify({ content }),
      });
      applySettingsToUI(data.settings);
      showToast(`已导入 ${file.name}`, "success");
    } catch (err) {
      showToast(`导入失败：${err.message}`, "error");
    }
  });

  $("btnSaveSettings").addEventListener("click", () => {
    saveSettings({
      cookie_mode: state.cookieMode,
      cookie_browser: $("selectBrowser").value,
      raw_cookie_bilibili: $("inputCookieBili").value.trim(),
      raw_cookie_douyin: $("inputCookieDouyin").value.trim(),
    });
  });

  $("btnSaveAdvanced")?.addEventListener("click", () => {
    saveSettings({
      max_concurrent: Number($("selectMaxConcurrent")?.value || 2),
      proxy_url: ($("inputProxyUrl")?.value || "").trim(),
      auto_cleanup_private_copy: Boolean($("chkAutoCleanupPrivate")?.checked),
    });
  });

  $("btnUpdateYtdlp")?.addEventListener("click", handleUpdateYtdlp);
  $("btnRestartApp")?.addEventListener("click", () => {
    if (window.AndroidBridge && typeof window.AndroidBridge.restartApp === "function") {
      window.AndroidBridge.restartApp();
    }
  });
  $("btnCleanTemp")?.addEventListener("click", () => handleCleanupStorage("temp"));
  $("btnCleanExported")?.addEventListener("click", () => handleCleanupStorage("exported"));

  // 智能剪贴板浮条
  $("btnClipDownload")?.addEventListener("click", () => {
    const text = state.clipboardCandidate;
    if (!text) return;
    $("urlInput").value = text;
    quickExtractPreview(text);
    hideClipboardBanner();
    const sel = $("quickQuality");
    const quality = sel.value;
    const qualityLabel = sel.options[sel.selectedIndex]?.textContent || quality;
    submitDownload({ text, quality, qualityLabel });
  });

  $("btnClipParse")?.addEventListener("click", () => {
    const text = state.clipboardCandidate;
    if (!text) return;
    $("urlInput").value = text;
    quickExtractPreview(text);
    hideClipboardBanner();
    handleParse(false);
  });

  $("btnClipDismiss")?.addEventListener("click", hideClipboardBanner);

  $("urlInput").addEventListener("input", (e) => {
    quickExtractPreview(e.target.value);
  });

  $("btnPaste").addEventListener("click", async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (!text) {
        showToast("剪贴板里没有文本内容", "error");
        return;
      }
      $("urlInput").value = text;
      quickExtractPreview(text);
      showToast("已粘贴剪贴板内容", "success");
    } catch {
      const isTouch = navigator.maxTouchPoints > 0;
      showToast(
        isTouch
          ? "浏览器限制了自动读取剪贴板，请长按输入框点击「粘贴」"
          : "浏览器限制了自动读取剪贴板，请直接按 Ctrl+V 粘贴",
        "error"
      );
      $("urlInput").focus();
    }
  });

  $("btnClearInput").addEventListener("click", () => {
    $("urlInput").value = "";
    $("extractedPreview").classList.add("hidden");
    $("videoPreviewCard").classList.add("hidden");
    hideInlineAlert();
    hideBatchPanel();
    state.parsedVideo = null;
    $("urlInput").focus();
  });

  $("btnDismissAlert").addEventListener("click", hideInlineAlert);

  $("btnOpenCookieQuick").addEventListener("click", () => {
    const platform = $("btnOpenCookieQuick").dataset.platform;
    if (platform && launchAndroidCookieLogin(platform, { type: "parse", includePlaylist: false })) {
      return;
    }
    const panel = $("settingsPanel");
    panel.classList.remove("hidden");
    $("btnToggleSettings").setAttribute("aria-expanded", "true");
    if (state.cookieMode === "none") {
      setCookieModeTab("raw");
    }
    panel.scrollIntoView({ behavior: "smooth", block: "start" });
  });

  $("btnAndroidLoginDouyin")?.addEventListener("click", () => {
    launchAndroidCookieLogin("douyin");
  });

  $("btnAndroidLoginBili")?.addEventListener("click", () => {
    launchAndroidCookieLogin("bilibili");
  });

  $("btnParse").addEventListener("click", () => handleParse(false));
  $("btnParsePlaylist")?.addEventListener("click", () => handleParse(true));

  $("btnPlaylistSelectAll")?.addEventListener("click", () => {
    state.playlistEntries.forEach((e) => (e.checked = true));
    renderPlaylistEntries(state.parsedVideo?.playlist_title || "", state.playlistEntries);
  });

  $("btnPlaylistInvert")?.addEventListener("click", () => {
    state.playlistEntries.forEach((e) => (e.checked = !e.checked));
    renderPlaylistEntries(state.parsedVideo?.playlist_title || "", state.playlistEntries);
  });

  $("btnPlaylistSubmit")?.addEventListener("click", submitPlaylistDownload);

  $("btnQuickDownload").addEventListener("click", () => {
    const raw = $("urlInput").value.trim();
    if (!raw) {
      showToast("请先粘贴视频链接或分享口令", "error");
      $("urlInput").focus();
      return;
    }
    const sel = $("quickQuality");
    const quality = sel.value;
    const qualityLabel = sel.options[sel.selectedIndex]?.textContent || quality;
    submitDownload({ text: raw, quality, qualityLabel });
  });

  $("btnStartParsedDownload").addEventListener("click", () => {
    if (!state.parsedVideo) return;
    submitDownload({
      text: state.parsedVideo.url,
      quality: state.selectedQuality,
      qualityLabel: state.selectedQualityLabel,
      meta: state.parsedVideo,
      downloadSubtitles: Boolean($("chkDownloadSubtitles")?.checked),
    });
  });

  $("btnClosePreview").addEventListener("click", () => {
    $("videoPreviewCard").classList.add("hidden");
  });

  // 批量面板
  $("btnShowBatchPanel").addEventListener("click", () => {
    const panel = $("batchPanel");
    if (panel.classList.contains("hidden")) {
      showBatchPanel();
    } else {
      hideBatchPanel();
    }
  });
  $("btnBatchSelectAll").addEventListener("click", () => {
    state.batchItems.forEach((i) => (i.checked = true));
    renderBatchList();
  });
  $("btnBatchInvert").addEventListener("click", () => {
    state.batchItems.forEach((i) => (i.checked = !i.checked));
    renderBatchList();
  });
  $("btnBatchSubmit").addEventListener("click", submitBatchDownload);
  $("btnBatchDownload").addEventListener("click", handleBatchDownload);

  // 任务搜索与筛选
  $("taskSearch").addEventListener("input", (e) => {
    state.taskFilter.text = e.target.value;
    renderTasks(state.tasks);
  });

  $("taskStatusFilter").addEventListener("change", (e) => {
    state.taskFilter.status = e.target.value;
    renderTasks(state.tasks);
  });

  $("btnClearFinished").addEventListener("click", async () => {
    try {
      const data = await apiFetch("/api/tasks/clear", { method: "POST", body: "{}" });
      showToast(data.removed ? `已清理 ${data.removed} 条记录` : "没有可清理的已完成记录");
      await refreshTasks();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  $("taskList").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-action]");
    if (!btn) return;
    const action = btn.dataset.action;
    const id = btn.dataset.id;

    try {
      if (action === "cancel") {
        await apiFetch(`/api/tasks/${encodeURIComponent(id)}/cancel`, {
          method: "POST",
          body: "{}",
        });
        showToast("正在取消任务...");
        await refreshTasks();
      } else if (action === "pause") {
        await apiFetch(`/api/tasks/${encodeURIComponent(id)}/pause`, {
          method: "POST",
          body: "{}",
        });
        showToast("任务已暂停，断点已保留");
        await refreshTasks();
      } else if (action === "reveal") {
        await apiFetch(`/api/tasks/${encodeURIComponent(id)}/reveal`, {
          method: "POST",
          body: "{}",
        });
      } else if (action === "open-gallery") {
        const uri = btn.dataset.uri || "";
        if (uri && window.AndroidBridge && typeof window.AndroidBridge.openContentUri === "function") {
          window.AndroidBridge.openContentUri(uri, "");
        } else {
          showToast("请直接在手机相册（Movies/VideoDownloader）中查看");
        }
      } else if (action === "delete" || action === "delete-with-file") {
        const deleteFile = action === "delete-with-file";
        await apiFetch(`/api/tasks/${encodeURIComponent(id)}/delete`, {
          method: "POST",
          body: JSON.stringify({ delete_file: deleteFile }),
        });
        if (deleteFile) {
          showToast("已删除记录与本地文件", "success");
          loadStorageStats();
        }
        await refreshTasks();
      } else if (action === "android-cookie-login") {
        const platform = btn.dataset.platform || "douyin";
        launchAndroidCookieLogin(platform, { type: "task", taskId: id });
      } else if (action === "open-cookie") {
        const panel = $("settingsPanel");
        panel.classList.remove("hidden");
        $("btnToggleSettings").setAttribute("aria-expanded", "true");
        if (state.cookieMode === "none") {
          setCookieModeTab("raw");
        }
        panel.scrollIntoView({ behavior: "smooth", block: "start" });
      } else if (action === "retry") {
        const old = state.tasks.find((t) => t.id === id);
        if (old) {
          await submitDownload({
            text: old.raw_input || old.url,
            quality: old.quality,
            qualityLabel: old.quality_label,
            downloadSubtitles: Boolean(old.download_subtitles),
          });
        }
      }
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // 快捷键与可见性
  document.addEventListener("keydown", handleGlobalKeydown);
  document.addEventListener("visibilitychange", handleVisibility);
  $("btnShowShortcuts").addEventListener("click", () => toggleShortcutModal(true));
  $("btnCloseShortcuts").addEventListener("click", () => toggleShortcutModal(false));
  $("shortcutModal").addEventListener("click", (e) => {
    if (e.target === $("shortcutModal")) toggleShortcutModal(false);
  });
}

// ---------- URL 参数预填（配合安卓 分享 → Termux / APK 直达） ----------

async function handleQueryParams() {
  const params = new URLSearchParams(window.location.search);
  const shared = (params.get("text") || params.get("url") || "").trim();
  if (!shared) return;
  const auto = (params.get("auto") || "").trim().toLowerCase();

  // 立即清理 URL 参数，避免刷新页面时重复触发
  window.history.replaceState({}, "", window.location.pathname);

  $("urlInput").value = shared;
  quickExtractPreview(shared);

  if (auto === "download" || auto === "1") {
    const sel = $("quickQuality");
    const quality = sel.value;
    const qualityLabel = sel.options[sel.selectedIndex]?.textContent || quality;
    await submitDownload({ text: shared, quality, qualityLabel });
  } else if (auto === "parse") {
    await handleParse(false);
  } else {
    showToast("已接收分享链接，点击「立即下载」或「解析选画质」", "success");
  }
}

// ---------- 初始化 ----------

async function init() {
  initTheme();
  bindEvents();
  await loadSettings();
  await refreshTasks();
  connectSSE();
  await handleQueryParams();
}

init();
